"""Zero-dependency web panel.

Serves a single-page dashboard plus a small JSON API and an SSE stream of a
run's events. Binds to localhost by default; set ``AGENTS_WEB_TOKEN`` to require
a shared token (``?token=…`` or ``X-Agents-Token``) from *non-loopback* peers.
Loopback peers are trusted implicitly: a token on the same host is not a
meaningful boundary, and requiring one locked the human out of their own panel.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import mimetypes
import os
import re
import socket
import subprocess
import sys
import threading
import time
import traceback
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, quote, unquote, urlsplit, urlparse

from . import (artifacts, attribution, backlog, db, deploy as deploy_mod,
               docs as project_docs, email_intake, fileview, help_center, inbox, ingress,
               location, logs, logstream, low_power, metrics, metrics_router, metrics_shared, notes, outbox, panel_router,
               pause, plans, preflight, pr_events, project_services, providers, restart as restart_mod, routing, routines, runner,
               run_telemetry, tailscale, tools_inventory, untrusted)
from .config import Org, Settings
from .inbox import Mailbox
from .models import PRIORITIES, Envelope, ValidationError, normalize_answer
from .subject import reply_subject
from .supervisor import Supervisor

STATIC_DIR = Path(__file__).with_name("static")
INDEX_HTML = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
_PROCESS_BUILDS: dict[str, str] = {}
_PROCESS_BUILDS_LOCK = threading.Lock()

# The panel polls /api/state and /api/metrics every few seconds from every open
# tab. Both rebuild the same payload from durable rows, so serve a short-lived
# copy instead of recomputing per request (metrics especially scans the events
# table). Keyed by (home, days, org-identity) and cleared whenever the cache
# grows; a config change or restart invalidates it naturally.
_RESPONSE_CACHE: dict[tuple, tuple[float, object]] = {}
_RESPONSE_CACHE_LOCK = threading.Lock()
_METRICS_CACHE_TTL_S = 20.0
# How long a computed metrics payload may still be served (while a background
# refresh runs) before it counts as cold.
_METRICS_STALE_TTL_S = 600.0
# A cold first request does not block on the scan: it starts the coalesced
# background refresh and waits at most this long (so small/test DBs still get a
# complete snapshot) before answering with a bounded partial payload.
_METRICS_COLD_WAIT_S = 0.5
# Last-good payloads persist here across restarts, keyed by home/days/org path.
_METRICS_DISK_DIR = "metrics-cache"
_METRICS_DISK_VERSION = 1
# Every window the panel's selector offers (METRICS_WINDOWS in panel-core.js /
# index.html), default 7d first; warmed sequentially at service start so a
# window switch does not wait on a cold events scan.
_METRICS_WARM_DAYS = (7, 1, 3, 30, 90)
# One in-flight background refresh per cache key, used to coalesce requests.
_METRICS_REFRESHING: dict[tuple, threading.Event] = {}
# Refresh failures log once per window per interval (with the suppressed count
# on the next report) instead of once per request; a success clears the streak.
_METRICS_REFRESH_LOG_INTERVAL_S = 60.0
_METRICS_REFRESH_ERRORS: dict[tuple, tuple[float, int]] = {}
_METRICS_REFRESH_ERRORS_LOCK = threading.Lock()


_CACHE_MISS = object()


def _cache_get(key: tuple, ttl: float) -> object | None:
    with _RESPONSE_CACHE_LOCK:
        hit = _RESPONSE_CACHE.get(key)
    if hit is None or time.monotonic() - hit[0] >= ttl:
        return _CACHE_MISS
    return hit[1]


def _cache_seed(key: tuple, value: object, age: float) -> None:
    """Insert a persisted value as if it were cached ``age`` seconds ago."""
    with _RESPONSE_CACHE_LOCK:
        _RESPONSE_CACHE[key] = (time.monotonic() - max(0.0, age), value)


def _metrics_key(settings: Settings, days: int, org) -> tuple:
    return ("metrics", str(settings.home), days, getattr(org, "config_path", None))


def _metrics_disk_path(settings: Settings, days: int, org) -> Path:
    config_path = str(getattr(org, "config_path", "") or "")
    digest = hashlib.sha256(
        f"{settings.home}\0{days}\0{config_path}".encode("utf-8")
    ).hexdigest()[:24]
    return settings.runtime_dir / _METRICS_DISK_DIR / f"metrics-{days}-{digest}.json"


def _org_config_stamp(org) -> list[int] | None:
    config_path = getattr(org, "config_path", None)
    if not config_path:
        return None
    try:
        stat = Path(config_path).stat()
    except OSError:
        return None
    return [int(stat.st_mtime_ns), int(stat.st_size)]


def _save_metrics_disk(settings: Settings, days: int, org, payload: dict) -> None:
    path = _metrics_disk_path(settings, days, org)
    record = {
        "version": _METRICS_DISK_VERSION,
        "saved_at": time.time(),
        "org_stamp": _org_config_stamp(org),
        "payload": payload,
    }
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(record, default=str), encoding="utf-8")
        os.replace(tmp, path)
    except (OSError, TypeError, ValueError):
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def _load_metrics_disk(settings: Settings, days: int, org) -> tuple[float, dict] | None:
    path = _metrics_disk_path(settings, days, org)
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict) or record.get("version") != _METRICS_DISK_VERSION:
        return None
    if record.get("org_stamp") != _org_config_stamp(org):
        return None
    payload = record.get("payload")
    saved_at = record.get("saved_at")
    if not isinstance(payload, dict) or not isinstance(saved_at, (int, float)):
        return None
    age = max(0.0, time.time() - float(saved_at))
    if age >= _METRICS_STALE_TTL_S:
        return None
    return age, payload


def warm_metrics_async(handler_cls) -> threading.Thread:
    """Precompute the default metrics windows through the coalesced refresh path.

    Windows are warmed one at a time so startup never runs two large events
    scans concurrently (GIL/DB contention). Daemon + best-effort: warming must
    never delay or break service startup.
    """
    def warm() -> None:
        handler = object.__new__(handler_cls)
        for days in _METRICS_WARM_DAYS:
            try:
                handler._metrics(days)
                org = handler._org()
                key = _metrics_key(handler.settings, days, org)
                with _RESPONSE_CACHE_LOCK:
                    event = _METRICS_REFRESHING.get(key)
                if event is not None:
                    event.wait()
            except Exception:  # noqa: BLE001 - best-effort warmup
                pass

    thread = threading.Thread(target=warm, daemon=True, name="web-metrics-warm")
    thread.start()
    return thread


def _cold_metrics_payload(days: int) -> dict:
    """Bounded placeholder while the first snapshot scans a large DB."""
    now = db.utcnow()
    zero_tokens = {
        key: 0
        for key in ("input", "output", "cache_read", "cache_write", "reasoning",
                    "input_cache_miss", "total")
    }
    zero_duration = {"runs": 0, "p50_seconds": None, "p90_seconds": None}
    return {
        "generated_at": db.iso(now),
        "window_days": days,
        "since": db.iso(now - timedelta(days=days)),
        "warming": True,
        "messages": {},
        "queued": 0,
        "running": 0,
        "oldest_queued_seconds": None,
        "runs": {"total": 0, "by_status": {}},
        "failures": {
            "total": 0,
            "entries": [],
            "by_class": {},
            "tool_total": 0,
            "by_tool": {},
            "tool_by_class": {},
        },
        "tokens": zero_tokens,
        "models": [],
        "models_coverage": {},
        "cost": {},
        "context": {"bytes": 0, "omitted_bytes": 0, "truncated_bytes": 0},
        "tool_output": {"bytes": 0, "omitted_bytes": 0, "truncated_bytes": 0},
        "concise": {},
        "nano_aiu": 0,
        "cancellations": {"total": 0, "by_reason": {}, "by_code": {}},
        "agents": [],
        "daily": [],
        "series": [],
        "projects": [],
        "tasks": [],
        "tasks_total": 0,
        "durations": {"overall": zero_duration, "by_agent": {}},
        "deliverables": {},
        "deferred_by_window": {"runs": 0, "by_schedule": {}},
        "skills": {},
    }


def _cache_put(key: tuple, value: object, ttl: float) -> None:
    now = time.monotonic()
    with _RESPONSE_CACHE_LOCK:
        if len(_RESPONSE_CACHE) > 32:
            for old in [k for k, (t, _) in _RESPONSE_CACHE.items() if now - t >= ttl]:
                _RESPONSE_CACHE.pop(old, None)
            if len(_RESPONSE_CACHE) > 32:
                _RESPONSE_CACHE.clear()
        _RESPONSE_CACHE[key] = (now, value)


def clear_response_cache() -> None:
    with _RESPONSE_CACHE_LOCK:
        _RESPONSE_CACHE.clear()
    with _METRICS_REFRESH_ERRORS_LOCK:
        _METRICS_REFRESH_ERRORS.clear()


def _metrics_refresh_ok(key: tuple) -> None:
    with _METRICS_REFRESH_ERRORS_LOCK:
        _METRICS_REFRESH_ERRORS.pop(key, None)


def _metrics_refresh_failed(key: tuple, days: int, exc: BaseException, tb: str) -> None:
    """Report a failed metrics refresh, suppressed to one line per interval."""
    now = time.monotonic()
    with _METRICS_REFRESH_ERRORS_LOCK:
        last, suppressed = _METRICS_REFRESH_ERRORS.get(key, (None, 0))
        if last is not None and now - last < _METRICS_REFRESH_LOG_INTERVAL_S:
            _METRICS_REFRESH_ERRORS[key] = (last, suppressed + 1)
            return
        _METRICS_REFRESH_ERRORS[key] = (now, 0)
    note = f" ({suppressed} more suppressed)" if suppressed else ""
    print(
        f"web panel: metrics refresh failed for days={days}: "
        f"{type(exc).__name__}: {exc}{note}\n{tb}",
        file=sys.stderr,
        flush=True,
    )
ID_PATTERN = r"[A-Za-z0-9_\-]+"
ARTIFACT_ID_PATTERN = r"art-\d{8}-[0-9a-f]{6}"
# Panel-attached History references travel in refs.referenced_messages and are
# stored on the message's refs_json so the receiving agent's prompt renders the
# ids (and can read each with ./agentsctl show <id>). Bounded like email
# attachments: validated msg_ ids, deduped in click order, capped.
REFERENCED_MESSAGES_KEY = "referenced_messages"
REFERENCED_MESSAGES_MAX = 20
MESSAGE_REF_PATTERN = re.compile(r"^msg_[A-Za-z0-9_-]{1,120}$")
# LAN browsers get the token via ?token=… once; the cookie lets subresource
# requests (the split panel's <script>/<link> assets) authenticate too.
PANEL_COOKIE = "agents_panel_token"
PANEL_COOKIE_MAX_AGE = 30 * 24 * 60 * 60

# ``/api/messages?q=…`` searches the same text a reader sees: subject, body,
# message id, the agents on either end and the refs blob. Every whitespace-
# separated term must appear, so "PR #1234" finds a row whose refs hold
# ``"pr": 1234`` (or whose subject reads "PR #1234"); "#1234" and "msg_…" do too.
_MESSAGE_SEARCH_HAYSTACK = (
    "COALESCE(subject, '') || ' ' || COALESCE(body, '') || ' ' || id || ' '"
    " || COALESCE(recipient, '') || ' ' || COALESCE(sender, '') || ' '"
    " || COALESCE(refs_json, '')"
)
# Completion time: what the history panel orders and date-filters on. Rows that
# predate completed_at fall back to the update/creation stamp.
_MESSAGE_WHEN = "COALESCE(completed_at, updated_at, created_at)"
_MESSAGE_MAX_Q = 200
# Editing a queued panel/human message before dispatch: same subject cap as the
# ingress envelope, generous body cap, and no edit to untrusted provenance.
EDIT_SUBJECT_MAX = 200
EDIT_BODY_MAX = 100_000
# The inbox is an active-work list: /api/overview's compact messages slice
# carries these actionable states only, so cold loads and 3s polls never pull
# completed history (that lives in History via /api/messages?state=done).
OVERVIEW_MESSAGE_STATES = (
    "queued", "claimed", "running", "paused",
    "needs_input", "user_review", "user_answer",
)


def message_editable(row, agents=None) -> bool:
    """True for a queued panel/human-origin message that has not started.

    Provenance follows the existing inbox rule (operator marker or human/web
    sender/category); untrusted peer/external rows stay read-only so a panel
    edit can never launder untrusted data into trusted-looking content.
    """
    if str(row["state"] or "") != "queued":
        return False
    refs = db.loads(row["refs_json"], {})
    if untrusted.is_untrusted(refs):
        return False
    return inbox.human_origin_row(row, agents)


def normalize_referenced_messages(raw) -> list[str]:
    """Validate, dedupe and cap panel-attached History references."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValidationError("'refs.referenced_messages' must be a list of message ids")
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            raise ValidationError(
                "'refs.referenced_messages' entries must be message id strings"
            )
        ident = item.strip()
        if not ident or not MESSAGE_REF_PATTERN.match(ident):
            raise ValidationError(
                f"'refs.referenced_messages' entry {item!r} is not a msg_ id"
            )
        if ident in out:
            continue
        if len(out) < REFERENCED_MESSAGES_MAX:
            out.append(ident)
    return out


def _like_all(text: str) -> str:
    """A case-insensitive substring pattern with LIKE metacharacters escaped."""
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _message_search(q: str) -> tuple[str, list]:
    """WHERE fragment plus params for one history search term.

    Every whitespace-separated term must match somewhere in the haystack; a
    leading '#' is dropped so "#1234" and "1234" mean the same thing, which is
    what makes a PR ref reachable without its prefix.
    """
    terms = []
    for term in q.strip()[:_MESSAGE_MAX_Q].split():
        term = term.lstrip("#")
        if term and term not in terms:
            terms.append(term)
    terms = terms[:8]
    if not terms:
        return "1", []
    clauses = [f"{_MESSAGE_SEARCH_HAYSTACK} LIKE ? ESCAPE '\\'" for _ in terms]
    return "(" + " AND ".join(clauses) + ")", [_like_all(term) for term in terms]


def _checkout_head(home: Path) -> str:
    """Short git SHA of the checkout right now; ``unknown`` when it cannot be read."""
    try:
        completed = subprocess.run(
            ["git", "-C", str(home), "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    if completed.returncode != 0:
        return "unknown"
    return completed.stdout.strip() or "unknown"


def build_stamp(home: Path) -> str:
    """Short git SHA the checkout serves *now*.

    Deliberately uncached: the panel reads static assets from disk per request,
    so moving the checkout under a running process changes what is served.
    Caching this per process made ``/api/health`` report the commit the panel
    started from and look like "the fix was not deployed" (see #387).
    """
    return _checkout_head(home)


def process_build(home: Path) -> str:
    """Short git SHA this process *started* from, for restart/staleness proof."""
    key = str(home)
    stamp = _PROCESS_BUILDS.get(key)
    if stamp is None:
        with _PROCESS_BUILDS_LOCK:
            stamp = _PROCESS_BUILDS.get(key)
            if stamp is None:
                stamp = _PROCESS_BUILDS[key] = _checkout_head(home)
    return stamp


def ip_is_loopback(peer: str | None) -> bool:
    """True for loopback peers, including IPv4-mapped IPv6 (``::ffff:127.0.0.1``)."""
    if not peer:
        return False
    try:
        addr = ipaddress.ip_address(str(peer).split("%", 1)[0])
    except ValueError:
        return False
    mapped = getattr(addr, "ipv4_mapped", None)
    if mapped is not None:
        addr = mapped
    return addr.is_loopback


def panel_token_required(peer: str | None, token: str | None) -> bool:
    """The panel token gates LAN peers only; loopback needs no token."""
    return bool(token) and not ip_is_loopback(peer)


def health_payload(home: Path) -> dict:
    """``/api/health`` body: what the checkout serves vs what this process loaded."""
    served = build_stamp(home)
    process = process_build(home)
    return {
        "ok": True,
        "ts": db.iso(),
        "pid": os.getpid(),
        "build": served,
        "process_build": process,
        "served_from": str(home),
        "served_source": "working-tree",
        "stale": served != process and "unknown" not in (served, process),
    }


def index_html(home: Path) -> str:
    """Current ``index.html`` with a build stamp, so a browser never keeps an old panel."""
    try:
        text = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    except OSError:
        text = INDEX_HTML
    if 'name="agents-build"' in text:
        return text
    stamp = build_stamp(home)
    meta = f'  <meta name="agents-build" content="{stamp}">\n'
    return text.replace("</head>", meta + "</head>", 1) if "</head>" in text else text


def _run_duration_seconds(started_at, ended_at) -> float | None:
    """Wall-clock seconds for one run; None when missing, malformed or negative."""
    if not started_at or not ended_at:
        return None
    try:
        start = datetime.fromisoformat(str(started_at).strip().replace("Z", "+00:00"))
        end = datetime.fromisoformat(str(ended_at).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    if end.tzinfo is None:
        end = end.replace(tzinfo=timezone.utc)
    seconds = (end - start).total_seconds()
    return seconds if seconds >= 0 else None


def _run_timing_from_rows(rows) -> dict | None:
    """Newest run id/timestamps and its own wall-clock seconds."""
    latest = None
    latest_key = None
    for row in rows:
        key = (str(row["started_at"] or ""), str(row["id"] or ""))
        if latest_key is None or key >= latest_key:
            latest = row
            latest_key = key
    if latest is None:
        return None
    seconds = _run_duration_seconds(latest["started_at"], latest["ended_at"])
    return {
        "run_id": latest["id"],
        "run_started_at": latest["started_at"],
        "run_ended_at": latest["ended_at"],
        "duration_seconds": round(seconds, 3) if seconds is not None else None,
    }


def run_timings(conn, message_ids: list[str]) -> dict[str, dict]:
    """Map each message id to its additive History run timing fields."""
    if not message_ids:
        return {}
    marks = ",".join("?" for _ in message_ids)
    grouped: dict[str, list] = {}
    for row in conn.execute(
        f"SELECT id, message_id, started_at, ended_at FROM runs"
        f" WHERE message_id IN ({marks}) ORDER BY COALESCE(started_at, '') ASC, id ASC",
        message_ids,
    ):
        grouped.setdefault(row["message_id"], []).append(row)
    out: dict[str, dict] = {}
    for message_id, rows in grouped.items():
        timing = _run_timing_from_rows(rows)
        if timing is not None:
            out[message_id] = timing
    return out


def latest_answers(conn, message_ids: list[str]) -> dict[str, dict]:
    """Map message id -> dedicated ``answer`` from its latest run result."""
    if not message_ids:
        return {}
    marks = ",".join("?" for _ in message_ids)
    latest: dict[str, tuple[str, str, dict | None]] = {}
    for row in conn.execute(
        f"SELECT message_id, id, started_at, result_json FROM runs"
        f" WHERE message_id IN ({marks}) AND result_json IS NOT NULL",
        list(message_ids),
    ):
        key = (str(row["started_at"] or ""), str(row["id"] or ""))
        prior = latest.get(row["message_id"])
        if prior is not None and prior[:2] > key:
            continue
        data = db.loads(row["result_json"], {})
        if not isinstance(data, dict):
            continue
        answer, _warnings = normalize_answer(data.get("answer"))
        latest[row["message_id"]] = (key[0], key[1], answer)
    return {
        message_id: answer
        for message_id, (_started, _rid, answer) in latest.items()
        if answer
    }


def message_is_answer(conn, row) -> bool:
    """True when this message carries a dedicated answer (pending or read)."""
    if row["state"] == "user_answer":
        return True
    if str(row["type"] or "").strip().lower() == "question":
        return True
    if row["state"] == "done" and row["id"] in latest_answers(conn, [row["id"]]):
        return True
    return False


def queue_snapshot(conn, agents, capacity: int, limit: int = 20) -> dict:
    """Per-agent queue view in one grouped query per table, never per-agent scans."""
    counts: dict[str, dict[str, int]] = {}
    for row in conn.execute(
        "SELECT recipient, state, COUNT(*) AS n FROM messages GROUP BY recipient, state"
    ):
        counts.setdefault(row["recipient"], {})[row["state"]] = int(row["n"])
    current = {row["name"]: row["state"] for row in conn.execute("SELECT name, state FROM agents")}
    items: dict[str, list] = {}
    rows = conn.execute(
        """
        SELECT * FROM (
            SELECT id, recipient, subject, state, type, priority, project, created_at,
                   not_before, refs_json, sender, category,
                   ROW_NUMBER() OVER (
                       PARTITION BY recipient ORDER BY created_at ASC, id ASC
                   ) AS rn
            FROM messages
            WHERE state IN ('queued', 'paused', 'needs_input', 'user_review', 'user_answer', 'running', 'waiting', 'dead')
        )
        WHERE rn <= ?
        ORDER BY recipient ASC, created_at ASC, id ASC
        """,
        (limit,),
    ).fetchall()
    timings = run_timings(conn, [row["id"] for row in rows])
    answers = latest_answers(conn, [row["id"] for row in rows])
    now = db.iso()
    agent_names = [name for name, _ in agents]
    for row in rows:
        not_before = row["not_before"]
        deferred_until = not_before if not_before and str(not_before) > now else None
        refs = db.loads(row["refs_json"], {})
        defer_reason = inbox.defer_reason(refs) if deferred_until else None
        timing = timings.get(row["id"]) or {}
        item = {
            "id": row["id"],
            "subject": row["subject"],
            "state": row["state"],
            "type": row["type"],
            "priority": row["priority"],
            "project": row["project"],
            "created_at": row["created_at"],
            "deferrable": row["state"] == "queued",
            "deferred": deferred_until is not None,
            "deferred_until": deferred_until,
            "defer_reason": defer_reason,
            "editable": message_editable(row, agent_names),
            "paused": row["state"] == "paused",
            "run_id": timing.get("run_id"),
            "run_started_at": timing.get("run_started_at"),
            "run_ended_at": timing.get("run_ended_at"),
            "duration_seconds": timing.get("duration_seconds"),
        }
        if answers.get(row["id"]):
            item["answer"] = answers[row["id"]]
        items.setdefault(row["recipient"], []).append(item)
    out = []
    for name, role in agents:
        states = counts.get(name, {})
        out.append(
            {
                "name": name,
                "role": role,
                "state": current.get(name, "unknown"),
                "limit": 1,
                "running": int(states.get("running", 0)),
                "paused": int(states.get("paused", 0)),
                "queued": int(states.get("queued", 0)),
                "needs_input": int(states.get("needs_input", 0)),
                "user_review": int(states.get("user_review", 0)),
                "user_answer": int(states.get("user_answer", 0)),
                "dead": int(states.get("dead", 0)),
                "items": items.get(name, []),
            }
        )
    return {
        "ts": db.iso(),
        "capacity": capacity,
        "defer": True,
        "capabilities": {"defer": True, "pause_resume": True, "cancel_queued": True},
        "agents": out,
    }


BACKLOG_SCHEDULE = "sched_self_improvement"
_RUN_TICK_STATES = {"completed": "ok", "failed": "failed", "running": "running"}


def backlog_snapshot(home, conn, schedule: str = BACKLOG_SCHEDULE) -> dict:
    """Self-improvement state for the dashboard: backlog rows, counts, last tick.

    Rows always come from ``org/SELF-IMPROVEMENT.md`` through
    :func:`backlog.parse`; nothing is hardcoded. A missing or unreadable file
    yields empty rows plus an ``error`` string instead of raising, and a tick
    that never ran yields ``last_tick: None`` (the panel prints "no tick
    recorded").
    """
    path = backlog.path_for(home)
    items: list[dict] = []
    error: str | None = None
    try:
        items = backlog.parse(path.read_text(encoding="utf-8"))
    except Exception as exc:  # missing file, unreadable file, odd encoding
        error = f"{type(exc).__name__}: {exc}"

    # Order by the tick *message* first, then its latest run: a tick that is
    # queued or whose run is still starting has no run row yet, and ordering
    # by ``runs.started_at`` alone would silently pin the badge to an older
    # completed tick (the 2026-11-26 "6d ago" SI-015 report). Each message's
    # newest run wins so retries do not resurrect an earlier failure.
    row = conn.execute(
        """
        SELECT m.created_at AS queued_at,
               r.id AS run_id, r.status, r.started_at, r.ended_at,
               r.result_json, r.error
        FROM messages m
        LEFT JOIN runs r ON r.id = (
            SELECT r2.id FROM runs r2
            WHERE r2.message_id = m.id
            ORDER BY COALESCE(r2.started_at, '') DESC, r2.id DESC
            LIMIT 1
        )
        WHERE instr(m.idempotency_key, ':') > 0
          AND substr(m.idempotency_key, 1, instr(m.idempotency_key, ':') - 1) = ?
        ORDER BY COALESCE(r.started_at, m.created_at) DESC,
                 m.created_at DESC, m.id DESC
        LIMIT 1
        """,
        (schedule,),
    ).fetchone()

    last_tick = None
    if row is not None:
        result = db.loads(row["result_json"], {}) or {}
        at = row["started_at"] or row["queued_at"]
        last_tick = {
            "run_id": row["run_id"],
            "state": _RUN_TICK_STATES.get(row["status"], row["status"] or "queued"),
            "started_at": at,
            "ended_at": row["ended_at"] or at,
            "summary": (result.get("summary") or row["error"] or "").strip(),
        }

    # Guard skips create no run, only an audit row; surface the newer one.
    skip = conn.execute(
        "SELECT ts, detail_json FROM audit WHERE action = 'schedule.skipped' AND target = ? "
        "ORDER BY ts DESC, id DESC LIMIT 1",
        (schedule,),
    ).fetchone()
    if skip is not None and (last_tick is None or skip["ts"] > (last_tick["started_at"] or "")):
        detail = db.loads(skip["detail_json"], {}) or {}
        reason = detail.get("reason") or detail.get("guard") or detail.get("detail") or ""
        last_tick = {
            "run_id": None,
            "state": "skipped",
            "started_at": skip["ts"],
            "ended_at": skip["ts"],
            "summary": str(reason),
        }

    return {
        "ts": db.iso(),
        "schedule": schedule,
        "file": str(backlog.BACKLOG_RELPATH),
        "counts": backlog.counts(items),
        "items": backlog.newest_first(items),
        "last_tick": last_tick,
        "error": error,
    }


# -- PR panel -------------------------------------------------------------
# The panel polls every 60s; one aggregate cache keeps repeated polls from
# shelling out to ``gh`` per project per request.
PR_PANEL_TTL_SECONDS = 60
_PR_PANEL_CACHE: dict = {"at": None, "payload": None}
_PR_PANEL_LOCK = threading.Lock()


def reset_pr_panel_cache() -> None:
    with _PR_PANEL_LOCK:
        _PR_PANEL_CACHE.update({"at": None, "payload": None})


def _project_label(slug: str) -> str:
    """Human name derived from the slug; org.json carries no separate label."""
    return " ".join(part.capitalize() for part in re.split(r"[-_]+", slug) if part) or slug


def _age_hours(created_at: str, now: datetime) -> float:
    if not created_at:
        return 0.0
    try:
        parsed = datetime.fromisoformat(str(created_at).replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return round(max(0.0, (now - parsed).total_seconds() / 3600.0), 2)


def _pr_state(entry: dict) -> tuple[str, str | None]:
    """Map the policy verdict onto the panel's four-state contract."""
    reasons = [str(reason) for reason in entry.get("reasons") or []]
    if entry.get("draft"):
        return "draft", ", ".join(reasons) or "draft"
    if any(reason.startswith("mergeable=conflicting") for reason in reasons):
        return "conflict", ", ".join(reasons)
    if entry.get("ready"):
        return "ready", None
    return "blocked", ", ".join(reasons) or None


def _default_pr_fetch(repo: str) -> list[dict]:
    """Open PRs for one repo, reusing ``pr status`` internals (no shelling per request)."""
    from . import cli

    args = SimpleNamespace(limit=50, state="open", base=None, search=None)
    prs, _ = cli.fetch_prs(repo, args)
    return prs


def _project_prs(project, fetch, evaluate) -> dict:
    item = {
        "project": project.slug,
        "label": _project_label(project.slug),
        "repo": project.repo,
        "open": [],
        "error": None,
    }
    if not project.repo:
        item["error"] = "no repo configured"
        return item
    try:
        prs = fetch(project.repo)
    except Exception as exc:  # one bad repo must not blank the whole panel
        item["error"] = str(exc) or type(exc).__name__
        return item
    now = datetime.now(timezone.utc)
    rows = []
    for pr in prs or []:
        if not isinstance(pr, dict):
            continue
        ready, reasons = evaluate(pr, project.merge_policy or {})
        entry = {
            "number": pr.get("number"),
            "title": pr.get("title") or "",
            "author": (pr.get("author") or {}).get("login") or "?",
            "url": pr.get("url") or "",
            "created_at": pr.get("createdAt") or "",
            "age_hours": _age_hours(pr.get("createdAt") or "", now),
            "draft": bool(pr.get("isDraft")),
            "ready": ready,
            "reasons": reasons,
        }
        state, reason = _pr_state(entry)
        rows.append(
            {
                "number": entry["number"],
                "title": entry["title"],
                "author": entry["author"],
                "url": entry["url"],
                "created_at": entry["created_at"],
                "age_hours": entry["age_hours"],
                "state": state,
                "reason": reason,
            }
        )
    rows.sort(key=lambda row: row["number"] if isinstance(row["number"], int) else 0)
    item["open"] = rows
    return item


def pr_panel_payload(settings, org, project=None, *, fetch=None, clock=time.monotonic) -> dict:
    """Aggregate open PRs for every configured project, cached for 60s.

    CI stays advisory through ``evaluate_pr``: with ``require_ci`` false a PR
    without Actions runs is judged on local test evidence, never on the run.
    """
    fetch = fetch or _default_pr_fetch
    from . import cli

    with _PR_PANEL_LOCK:
        cached = _PR_PANEL_CACHE.get("payload")
        at = _PR_PANEL_CACHE.get("at")
        fresh = cached is not None and at is not None and (clock() - at) < PR_PANEL_TTL_SECONDS
        if not fresh:
            cached = {
                "updated_at": db.iso(),
                "projects": [
                    _project_prs(config, fetch, cli.evaluate_pr)
                    for _, config in sorted(org.projects.items())
                ],
            }
            _PR_PANEL_CACHE.update({"at": clock(), "payload": cached})
    if project:
        return {
            "updated_at": cached["updated_at"],
            "projects": [item for item in cached["projects"] if item["project"] == project],
        }
    return cached


def _supervisor_pid(settings: Settings) -> int | None:
    return restart_mod.supervisor_pid(settings)


class Handler(BaseHTTPRequestHandler):
    server_version = "agentsctl"
    protocol_version = "HTTP/1.0"

    settings: Settings
    org: Org
    # Tests inject a fetcher so route tests never call ``gh``.
    pr_fetcher = None
    # Tests inject an argv-only systemctl runner so route tests never touch
    # host units.  None means the real ``subprocess.run`` argv runner.
    project_service_runner = None
    # Tests may pin GET /api/routines to a fixed clock; None uses db.utcnow().
    routines_now = None

    # -- plumbing --------------------------------------------------------
    def log_message(self, fmt, *args):  # keep the console clean
        pass

    def handle_one_request(self) -> None:  # noqa: N802
        # A tab that was closed or suspended mid-response is normal traffic,
        # not a server error: drop the connection without printing a traceback
        # (the panel used to log hundreds of BrokenPipeError stacks).
        try:
            super().handle_one_request()
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except OSError as exc:
            if getattr(exc, "errno", None) in (32, 104, 110):
                self.close_connection = True
            else:
                raise

    def _conn(self):
        return db.connect(self.settings.db_path)

    def _org(self) -> Org:
        """Re-read org.json per request so new agents/projects show up live."""
        try:
            return Org.load(self.settings.org_config_path)
        except Exception:
            return self.org

    def _peer_loopback(self) -> bool:
        peer = self.client_address[0] if self.client_address else None
        return ip_is_loopback(peer)

    def _panel_provided(self, query) -> str:
        provided = self.headers.get("X-Agents-Token") or (query.get("token") or [""])[0]
        if not provided:
            scheme, _, value = (self.headers.get("Authorization") or "").partition(" ")
            if scheme.lower() == "bearer":
                provided = value.strip()
        return str(provided) if provided else ""

    def _panel_cookie_token(self) -> str:
        for part in (self.headers.get("Cookie") or "").split(";"):
            name, sep, value = part.strip().partition("=")
            if sep and name == PANEL_COOKIE:
                return unquote(value.strip())
        return ""

    def _panel_ok(self, query) -> bool:
        expected = self.settings.get("AGENTS_WEB_TOKEN")
        if not expected or self._peer_loopback():
            return True
        provided = self._panel_provided(query) or self._panel_cookie_token()
        return bool(provided) and hmac.compare_digest(str(provided), str(expected))

    def _panel_cookie_header(self, query) -> str | None:
        expected = self.settings.get("AGENTS_WEB_TOKEN")
        if not expected or self._peer_loopback():
            return None
        provided = self._panel_provided(query)
        if not provided or not hmac.compare_digest(provided, str(expected)):
            return None
        if provided == self._panel_cookie_token():
            return None
        return (
            f"{PANEL_COOKIE}={quote(provided, safe='')}; Path=/; "
            f"Max-Age={PANEL_COOKIE_MAX_AGE}; HttpOnly; SameSite=Lax"
        )

    def _authorized(self, query) -> bool:
        if self._panel_ok(query):
            return True
        self._json({"error": "unauthorized"}, 401)
        return False

    def _caller(self, query) -> ingress.Caller | None:
        """Resolve an external caller from its headers, or answer 401 and return None.

        Caller identity comes only from the presented `X-Agents-Caller` id plus its
        matching per-caller secret; the panel token is never accepted in its place.
        """
        caller_id = (self.headers.get("X-Agents-Caller") or "").strip()
        secret = self.headers.get("X-Agents-Caller-Secret")
        try:
            caller = ingress.caller_from_registry(self._org(), caller_id)
            ingress.authenticate(self.settings, caller, secret)
        except ingress.CallerError as exc:
            self._json(exc.to_dict(), exc.status)
            return None
        return caller

    def _json(self, payload, status: int = 200) -> None:
        body = json.dumps(payload, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _html(self, text: str | bytes, headers: dict[str, str] | None = None) -> None:
        body = text.encode("utf-8") if isinstance(text, str) else text
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _text(self, text: str, content_type: str = "text/plain; charset=utf-8") -> None:
        body = text.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _bytes(self, body: bytes, content_type: str, *, filename: str | None = None) -> None:
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if filename:
            safe = filename.replace('"', "").replace("\\", "").replace("\r", "").replace("\n", "")
            self.send_header("Content-Disposition", f'attachment; filename="{safe}"')
        self.end_headers()
        self.wfile.write(body)

    def _error(self, status: int, message: str) -> None:
        self._json({"error": message}, status)

    def _same_origin(self) -> bool:
        """True unless the browser labels this write as cross-origin.

        The panel emits no ``Access-Control-Allow-*`` headers, so a browser
        preflight for ``PUT`` with a JSON body already fails; this rejects the
        non-preflighted case (a simple ``text/plain`` request from another
        page) before it can mutate host state. Requests without an ``Origin``
        header -- curl, tests, the supervisor -- are unaffected.
        """
        origin = (self.headers.get("Origin") or "").strip()
        if not origin:
            return True
        host = (self.headers.get("Host") or "").strip().lower()
        if not host:
            return False
        parts = urlsplit(origin)
        return parts.scheme in ("http", "https") and parts.netloc.lower() == host

    # -- GET -------------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        caller = None
        if not self._panel_ok(query):
            service_poll = parsed.path == "/api/messages" or re.fullmatch(
                rf"/api/messages/({ID_PATTERN})", parsed.path
            )
            if not service_poll:
                return self._error(401, "unauthorized")
            caller = self._caller(query)
            if caller is None:
                return
        try:
            if panel_router.uses_split_assets():
                if parsed.path in ("/", "/index.html"):
                    cookie = self._panel_cookie_header(query)
                    return self._html(
                        panel_router.shell_html(build_stamp(self.settings.home)),
                        {"Set-Cookie": cookie} if cookie else None,
                    )
                if parsed.path.startswith("/static/panel/"):
                    name = parsed.path.removeprefix("/static/panel/")
                    path = panel_router.asset_path(name)
                    if path is None:
                        return self._error(404, f"unknown panel asset: {name}")
                    try:
                        raw = path.read_bytes()
                    except OSError:
                        return self._error(404, f"unknown panel asset: {name}")
                    return self._bytes(raw, panel_router.content_type(name))
            else:
                if parsed.path in ("/", "/index.html"):
                    cookie = self._panel_cookie_header(query)
                    return self._html(
                        index_html(self.settings.home),
                        {"Set-Cookie": cookie} if cookie else None,
                    )
                if parsed.path == "/static/index.html":
                    # Raw asset, byte-identical to static/index.html, so staleness probes
                    # can compare served bytes and size against the checkout.
                    try:
                        raw = (STATIC_DIR / "index.html").read_bytes()
                    except OSError:
                        raw = INDEX_HTML.encode("utf-8")
                    return self._html(raw)
            if parsed.path == "/api/health":
                return self._json(health_payload(self.settings.home))
            if parsed.path == "/api/providers":
                return self._json(providers.status(self.settings))
            if parsed.path == "/api/help":
                return self._json(help_center.help_payload(self.settings.home))
            if parsed.path == "/api/help/section":
                slug = (query.get("slug") or [""])[0]
                return self._json(help_center.section_payload(self.settings.home, slug))
            if parsed.path in ("/api/tools", "/api/capabilities"):
                area = (query.get("area") or [""])[0]
                return self._json(tools_inventory.inventory_payload(self.settings.home, area))
            if parsed.path == routines.ENDPOINT:
                return self._json(self._routines())
            if parsed.path == "/api/email":
                return self._json(self._email())
            if parsed.path == "/api/low-power":
                return self._json(self._low_power_status())
            if parsed.path == "/api/metrics":
                days = int((query.get("days") or ["7"])[0])
                return self._json(self._metrics(days))
            if parsed.path == "/metrics":
                days = int((query.get("days") or ["7"])[0])
                return self._text(metrics_shared.render_prometheus(self._metrics(days)))
            if parsed.path == "/api/state":
                return self._json(self._state())
            if parsed.path == "/api/queue":
                return self._json(self._queue(query))
            if parsed.path == notes.ENDPOINT:
                return self._json(notes.load(self.settings))
            if parsed.path == "/api/logs/tail":
                if not self._logs_ok():
                    return self._error(401, "unauthorized")
                return self._json(self._log_tail(query))
            if parsed.path == "/api/logs/stream":
                return self._file_log_stream(query)
            if parsed.path == "/api/artifacts":
                return self._json(self._artifacts(query))
            match = re.fullmatch(
                rf"/api/artifacts/({ARTIFACT_ID_PATTERN})/(download|thumbnail)", parsed.path
            )
            if match:
                return self._artifact_file(match.group(1), match.group(2))
            if parsed.path == fileview.ENDPOINT:
                return self._view_file(query)
            if parsed.path == fileview.RESOLVE_ENDPOINT:
                return self._resolve_files(query)
            if parsed.path == "/api/logs/sources":
                if not self._logs_ok():
                    return self._error(401, "unauthorized")
                return self._json(self._log_sources())
            match = re.fullmatch(rf"/api/logs/({ID_PATTERN})/stream", parsed.path)
            if match:
                return self._log_stream(match.group(1), query)
            match = re.fullmatch(rf"/api/logs/({ID_PATTERN})", parsed.path)
            if match:
                return self._json(self._log_lines(match.group(1), query))
            if parsed.path == "/api/backlog":
                return self._json(self._backlog())
            if parsed.path == "/api/overview":
                return self._json(self._overview())
            if parsed.path == "/api/outbox":
                return self._json(self._outbox(query))
            match = re.fullmatch(r"/api/outbox/([^/]+)", parsed.path)
            if match:
                item = self._outbox_item(match.group(1))
                if item is None:
                    return self._error(404, "not found")
                return self._json({"item": item})
            if parsed.path == "/api/projects":
                return self._json(self._projects())
            if parsed.path == "/api/projects/services":
                return self._json(self._project_services(query))
            if parsed.path in ("/api/projects/plans", "/api/plans"):
                return self._json(self._plans(query))
            if parsed.path == "/api/prs":
                return self._json(self._prs(query))
            if parsed.path == "/api/project-doc":
                return self._json(self._project_doc(query))
            if parsed.path == "/api/messages":
                return self._json(self._messages(query, caller=caller))
            match = re.fullmatch(rf"/api/messages/({ID_PATTERN})", parsed.path)
            if match:
                return self._json(self._message(match.group(1), caller=caller))
            match = re.fullmatch(rf"/api/runs/({ID_PATTERN})/events", parsed.path)
            if match:
                after = int((query.get("after") or ["0"])[0])
                return self._json(self._events(match.group(1), after))
            match = re.fullmatch(rf"/api/runs/({ID_PATTERN})/usage", parsed.path)
            if match:
                return self._json(self._run_usage(match.group(1)))
            match = re.fullmatch(rf"/api/runs/({ID_PATTERN})/timing", parsed.path)
            if match:
                return self._json(self._run_timing(match.group(1)))
            match = re.fullmatch(rf"/api/runs/({ID_PATTERN})/stream", parsed.path)
            if match:
                after = int((query.get("after") or ["0"])[0])
                return self._stream(match.group(1), after)
            match = re.fullmatch(rf"/api/runs/({ID_PATTERN})", parsed.path)
            if match:
                return self._json(self._run(match.group(1)))
            return self._error(404, f"no route for {parsed.path}")
        except (project_docs.DocError, help_center.HelpError) as exc:
            return self._error(exc.status, str(exc))
        except project_services.ServiceError as exc:
            return self._json(exc.payload, exc.status)
        except plans.PlanError as exc:
            return self._json(exc.payload, exc.status)
        except notes.NotesError as exc:
            return self._json(exc.payload, exc.status)
        except logs.LogError as exc:
            return self._error(exc.status, str(exc))
        except LookupError as exc:
            return self._error(404, str(exc))
        except (ValueError, ValidationError) as exc:
            return self._error(400, str(exc))
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except Exception as exc:  # pragma: no cover - defensive
            return self._error(500, f"{type(exc).__name__}: {exc}")

    # -- POST ------------------------------------------------------------
    def _peer_post(self, path: str) -> None:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return self._error(400, "invalid Content-Length")
        if length > tailscale.MAX_BODY_BYTES:
            return self._error(413, "body too large")
        raw = self.rfile.read(length) if length else b""
        conn = self._conn()
        try:
            status, payload = tailscale.handle_post(
                self.settings,
                self._org(),
                path,
                self.headers,
                raw,
                conn=conn,
                remote=(self.client_address[0] if self.client_address else ""),
            )
        finally:
            conn.close()
        return self._json(payload, status)

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        if tailscale.is_peer_path(parsed.path):
            # Tailnet peer traffic authenticates with its own per-peer secret,
            # never with the human panel token or the external-caller secret.
            return self._peer_post(parsed.path)
        caller = None
        pr_event_route = parsed.path in pr_events.ENDPOINTS
        if not pr_event_route and not self._panel_ok(query):
            # Caller identity is enough for the ingress: submit (contract F15) and
            # cancel. Every other POST route stays panel-token only.
            service_cancel = re.fullmatch(rf"/api/runs/({ID_PATTERN})/cancel", parsed.path)
            if parsed.path != "/api/messages" and not service_cancel:
                return self._error(401, "unauthorized")
            caller = self._caller(query)
            if caller is None:
                return
        edit_route = re.fullmatch(rf"/api/messages/({ID_PATTERN})/edit", parsed.path)
        writes_same_origin_only = (
            parsed.path == "/api/projects/services/action"
            or parsed.path == "/api/projects/plans/state"
            or edit_route
        )
        if writes_same_origin_only and not self._same_origin():
            return self._error(403, "cross-origin write refused")
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        if pr_event_route:
            try:
                event_payload = json.loads(raw or b"{}")
            except json.JSONDecodeError:
                return self._error(400, "invalid JSON body")
            if not isinstance(event_payload, dict):
                return self._error(400, "JSON body must be an object")
            return self._pr_event(raw, event_payload, query)
        ingest = re.fullmatch(rf"/api/logs/({ID_PATTERN})/ingest", parsed.path)
        if ingest:
            try:
                return self._log_ingest(ingest.group(1), raw)
            except logs.LogError as exc:
                return self._error(exc.status, str(exc))
        try:
            payload = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            return self._error(400, "invalid JSON body")
        if not isinstance(payload, dict):
            return self._error(400, "JSON body must be an object")
        try:
            if parsed.path.startswith("/api/providers"):
                if not self._same_origin():
                    return self._error(403, "cross-origin write refused")
            if parsed.path == "/api/projects/services/action":
                return self._json(self._project_service_action(payload))
            if parsed.path in ("/api/projects/plans/state", "/api/plans/state"):
                return self._json(self._plan_state(payload))
            if parsed.path == "/api/providers/services":
                return self._json(self._provider_save(payload))
            match = re.fullmatch(rf"/api/providers/services/({ID_PATTERN})/delete", parsed.path)
            if match:
                return self._json(self._provider_delete(match.group(1)))
            match = re.fullmatch(rf"/api/providers/services/({ID_PATTERN})/test", parsed.path)
            if match:
                return self._json(self._provider_test(match.group(1)))
            match = re.fullmatch(rf"/api/providers/services/({ID_PATTERN})", parsed.path)
            if match:
                return self._json(self._provider_save(payload, match.group(1)))
            if parsed.path == "/api/providers/activate":
                return self._json(self._provider_activate(payload))
            if parsed.path == "/api/providers/rollback":
                return self._json(self._provider_rollback(payload))
            if parsed.path == "/api/messages":
                created = self._create_message(payload)
                if isinstance(created, tuple):
                    return self._json(created[0], created[1])
                return self._json(created, 201)
            match = re.fullmatch(rf"/api/messages/({ID_PATTERN})/answer/read", parsed.path)
            if match:
                return self._json(self._read_answer(match.group(1), payload))
            match = re.fullmatch(rf"/api/messages/({ID_PATTERN})/answer", parsed.path)
            if match:
                return self._json(self._answer(match.group(1), payload), 201)
            match = re.fullmatch(rf"/api/messages/({ID_PATTERN})/retry", parsed.path)
            if match:
                return self._json(self._retry(match.group(1), payload))
            match = re.fullmatch(rf"/api/messages/({ID_PATTERN})/dismiss", parsed.path)
            if match:
                return self._json(self._dismiss(match.group(1), payload))
            match = re.fullmatch(rf"/api/messages/({ID_PATTERN})/review", parsed.path)
            if match:
                return self._json(self._acknowledge(match.group(1), payload))
            match = re.fullmatch(rf"/api/messages/({ID_PATTERN})/edit", parsed.path)
            if match:
                return self._json(self._edit_message(match.group(1), payload))
            match = re.fullmatch(rf"/api/messages/({ID_PATTERN})/cancel", parsed.path)
            if match:
                return self._json(self._cancel_message(match.group(1), payload))
            match = re.fullmatch(rf"/api/runs/({ID_PATTERN})/cancel", parsed.path)
            if match:
                return self._json(self._cancel(match.group(1), payload, caller=caller))
            match = re.fullmatch(rf"/api/runs/({ID_PATTERN})/pause", parsed.path)
            if match:
                return self._json(self._pause_run(match.group(1), payload))
            match = re.fullmatch(rf"/api/runs/({ID_PATTERN})/resume", parsed.path)
            if match:
                return self._json(self._resume_run(match.group(1), payload))
            match = re.fullmatch(rf"/api/runs/({ID_PATTERN})/steer", parsed.path)
            if match:
                return self._json(self._steer(match.group(1), payload), 202)
            match = re.fullmatch(rf"/api/logs/({ID_PATTERN})/pause", parsed.path)
            if match:
                return self._json(self._log_pause(match.group(1), payload))
            match = re.fullmatch(rf"/api/artifacts/({ARTIFACT_ID_PATTERN})/archive", parsed.path)
            if match:
                return self._json(self._artifact_archive(match.group(1), payload))
            if parsed.path == "/api/low-power":
                result = self._low_power(payload)
                # The cap is embedded in the cached /api/metrics payload.
                clear_response_cache()
                return self._json(result)
            match = re.fullmatch(rf"/api/queue/({ID_PATTERN})/defer", parsed.path)
            if match:
                return self._json(self._queue_defer(match.group(1), payload))
            if parsed.path == "/api/tick":
                return self._json(self._tick(), 202)
            if parsed.path == "/api/restart":
                return self._json(self._restart(payload), 202)
            return self._error(404, f"no route for {parsed.path}")
        except ingress.CallerError as exc:
            return self._json(exc.to_dict(), exc.status)
        except project_services.ServiceError as exc:
            return self._json(exc.payload, exc.status)
        except plans.PlanError as exc:
            return self._json(exc.payload, exc.status)
        except logs.LogError as exc:
            return self._error(exc.status, str(exc))
        except PermissionError as exc:
            return self._error(403, str(exc))
        except (ValidationError, ValueError) as exc:
            return self._error(400, str(exc))
        except LookupError as exc:
            return self._error(404, str(exc))
        except RuntimeError as exc:
            return self._error(409, str(exc))
        except Exception as exc:  # pragma: no cover - defensive
            return self._error(500, f"{type(exc).__name__}: {exc}")

    # -- PUT -------------------------------------------------------------
    def do_PUT(self) -> None:  # noqa: N802
        """Replace the host's notes document or edit a queued message."""
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        if not self._panel_ok(query):
            return self._error(401, "unauthorized")
        if not self._same_origin():
            return self._error(403, "cross-origin write refused")
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            payload = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            return self._error(400, "invalid JSON body")
        if not isinstance(payload, dict):
            return self._error(400, "JSON body must be an object")
        try:
            if parsed.path == notes.ENDPOINT:
                return self._json(notes.save(self.settings, payload))
            match = re.fullmatch(rf"/api/messages/({ID_PATTERN})", parsed.path)
            if match:
                return self._json(self._edit_message(match.group(1), payload))
            return self._error(404, f"no route for {parsed.path}")
        except notes.NotesError as exc:
            return self._json(exc.payload, exc.status)
        except PermissionError as exc:
            return self._error(403, str(exc))
        except (ValidationError, ValueError) as exc:
            return self._error(400, str(exc))
        except LookupError as exc:
            return self._error(404, str(exc))
        except RuntimeError as exc:
            return self._error(409, str(exc))
        except Exception as exc:  # pragma: no cover - defensive
            return self._error(500, f"{type(exc).__name__}: {exc}")

    # -- handlers --------------------------------------------------------
    def _email(self) -> dict:
        conn = self._conn()
        try:
            return email_intake.summary(conn, self.settings)
        finally:
            conn.close()

    def _metrics_snapshot(self, days: int, org) -> dict:
        conn = self._conn()
        try:
            # spend.peak_window is authoritative: configure it per request so
            # the panel never falls back to the built-in hours while the
            # config is valid.
            metrics_shared.configure_peak_window(getattr(org, "peak_window", None))
            payload = metrics_router.snapshot(
                conn, days=days, home=self.settings.home
            )
            if low_power.enabled(org):
                payload.setdefault("cost", {})["low_power"] = low_power.status(
                    self.settings,
                    getattr(org, "peak_window", None),
                    enabled=low_power.enabled(org),
                    default_percentage=low_power.default_percentage(org),
                    default_agents=low_power.default_agents(
                        org, self.settings.max_parallel
                    ),
                )
            return payload
        finally:
            conn.close()

    def _with_low_power(self, payload, org) -> dict:
        """Overlay the live cap block so cached/persisted payloads stay current."""
        if not isinstance(payload, dict):
            return payload
        enabled = low_power.enabled(org)
        cost = payload.get("cost")
        has_block = isinstance(cost, dict) and "low_power" in cost
        if not enabled and not has_block:
            return payload
        result = dict(payload)
        new_cost = dict(cost) if isinstance(cost, dict) else {}
        if enabled:
            new_cost["low_power"] = low_power.status(
                self.settings,
                getattr(org, "peak_window", None),
                enabled=True,
                default_percentage=low_power.default_percentage(org),
                default_agents=low_power.default_agents(
                    org, self.settings.max_parallel
                ),
            )
        else:
            new_cost.pop("low_power", None)
        result["cost"] = new_cost
        return result

    def _metrics(self, days: int) -> dict:
        org = self._org()
        key = _metrics_key(self.settings, days, org)
        cached = _cache_get(key, _METRICS_CACHE_TTL_S)
        if cached is not _CACHE_MISS:
            return self._with_low_power(cached, org)
        # Cross-restart last-good: seed from the payload the previous process
        # persisted so a restart never blocks the first panel poll on the scan.
        if _cache_get(key, _METRICS_STALE_TTL_S) is _CACHE_MISS:
            disk = _load_metrics_disk(self.settings, days, org)
            if disk is not None:
                age, persisted = disk
                _cache_seed(key, persisted, age)
        cached = _cache_get(key, _METRICS_CACHE_TTL_S)
        if cached is not _CACHE_MISS:
            return self._with_low_power(cached, org)
        # Stale-while-revalidate: a metrics snapshot scans a large slice of the
        # events table (seconds of CPU when cold), so a browser request must
        # never block on it. Keep the last good payload and refresh it in one
        # coalesced background thread per key.
        last = _cache_get(key, _METRICS_STALE_TTL_S)
        if last is not _CACHE_MISS:
            self._refresh_metrics_async(key, days, org)
            return self._with_low_power(last, org)
        # Cold: start the coalesced refresh and wait a bounded moment so small
        # DBs still answer complete, then fall back to a bounded partial payload
        # while the refresh fills the cache for the next poll.
        event = self._refresh_metrics_async(key, days, org)
        if event is not None:
            event.wait(_METRICS_COLD_WAIT_S)
        fresh = _cache_get(key, _METRICS_CACHE_TTL_S)
        if fresh is not _CACHE_MISS:
            return self._with_low_power(fresh, org)
        return self._with_low_power(_cold_metrics_payload(days), org)

    def _refresh_metrics_async(self, key: tuple, days: int, org) -> threading.Event:
        with _RESPONSE_CACHE_LOCK:
            event = _METRICS_REFRESHING.get(key)
            if event is not None:
                return event
            event = threading.Event()
            _METRICS_REFRESHING[key] = event

        def run() -> None:
            try:
                payload = self._metrics_snapshot(days, org)
                _cache_put(key, payload, _METRICS_CACHE_TTL_S)
                _save_metrics_disk(self.settings, days, org, payload)
                _metrics_refresh_ok(key)
            except Exception as exc:  # noqa: BLE001 - keep serving the last good value
                _metrics_refresh_failed(key, days, exc, traceback.format_exc())
            finally:
                with _RESPONSE_CACHE_LOCK:
                    if _METRICS_REFRESHING.get(key) is event:
                        _METRICS_REFRESHING.pop(key, None)
                event.set()

        threading.Thread(target=run, daemon=True, name="web-metrics-refresh").start()
        return event

    def _overview(self) -> dict:
        conn = self._conn()
        try:
            org = self._org()
            # One grouped read per axis instead of a query per agent: the
            # cold path stays a handful of cheap statements on a large DB.
            agent_states = {
                row["name"]: row["state"]
                for row in conn.execute("SELECT name, state FROM agents")
            }
            recipient_states: dict[str, dict[str, int]] = {}
            for row in conn.execute(
                "SELECT recipient, state, COUNT(*) AS n FROM messages GROUP BY recipient, state"
            ):
                recipient_states.setdefault(row["recipient"], {})[row["state"]] = int(row["n"])
            agents = []
            for agent in org.agents.values():
                states = recipient_states.get(agent.name, {})
                agents.append(
                    {
                        "name": agent.name,
                        "role": agent.role,
                        "state": agent_states.get(agent.name, "unknown"),
                        "queued": states.get("queued", 0),
                        "needs_input": states.get("needs_input", 0),
                        "dead": states.get("dead", 0),
                    }
                )
            # Resolve the allowlisted roots once and memoise link_base per
            # (workdir, project): resolving every row separately dominated the
            # overview request on a populated checkout set.
            roots = fileview.cached_allowlisted_roots(self.settings, org)
            link_bases: dict[tuple[str, str], str] = {}

            def link_base(workdir, project) -> str:
                key = (str(workdir or ""), str(project or ""))
                if key not in link_bases:
                    if not key[0] and not key[1]:
                        link_bases[key] = ""
                    else:
                        link_bases[key] = fileview.surface_base(
                            self.settings, org,
                            workdir=workdir, project=project, roots=roots,
                        )
                return link_bases[key]

            active = []
            for row in conn.execute(
                """
                SELECT r.id AS run_id, r.agent, r.message_id, r.started_at, r.session_id,
                       r.heartbeat_at, r.paused_at, m.subject, r.status, r.mode,
                       r.tokens_json, m.state AS message_state, r.workdir,
                       m.project, m.worktree
                FROM runs r JOIN messages m ON m.id = r.message_id
                WHERE r.status = 'running'
                   OR (r.status = 'paused' AND m.state = 'paused')
                ORDER BY r.started_at DESC
                """
            ).fetchall():
                entry = dict(row)
                message_state = entry.pop("message_state", None)
                run = {
                    "id": entry["run_id"],
                    "status": entry.pop("status", "running"),
                    "mode": entry.pop("mode", None),
                    "tokens_json": entry.pop("tokens_json", None),
                }
                entry.update(run_telemetry.for_run(conn, self.settings, run))
                entry["status"] = run["status"]
                entry["paused"] = run["status"] == "paused"
                entry["pausing"] = bool(
                    run["status"] == "running"
                    and pause.requested_intent(conn, entry["message_id"]) is not None
                )
                entry["paused_at"] = entry.get("paused_at")
                entry["message_state"] = message_state
                entry["resumable"] = bool(
                    run["status"] == "paused" and message_state == "paused"
                )
                entry["link_base"] = link_base(
                    entry.get("workdir") or entry.get("worktree"),
                    entry.get("project"),
                )
                active.append(entry)
            messages = []
            placeholders = ",".join("?" for _ in OVERVIEW_MESSAGE_STATES)
            for row in conn.execute(
                f"""
                SELECT id, state, category, recipient, type, subject, priority, created_at,
                       attempts, max_attempts, project, worktree
                FROM messages WHERE state IN ({placeholders})
                ORDER BY created_at DESC LIMIT 150
                """,
                OVERVIEW_MESSAGE_STATES,
            ):
                item = dict(row)
                item["link_base"] = link_base(item.get("worktree"), item.get("project"))
                messages.append(item)
            categories = [
                dict(row)
                for row in conn.execute(
                    """
                    SELECT COALESCE(category, 'other') AS category, state, COUNT(*) AS n
                    FROM messages GROUP BY category, state
                    """
                )
            ]
            # The category GROUP BY already covers every message row, so the
            # per-state counts fall out of it without a second full scan.
            counts: dict[str, int] = {}
            for row in categories:
                counts[row["state"]] = counts.get(row["state"], 0) + int(row["n"])
            schedules = [
                dict(row)
                for row in conn.execute(
                    "SELECT id, agent, next_run, enabled FROM schedules WHERE enabled = 1 ORDER BY next_run"
                )
            ]
            return {
                "ts": db.iso(),
                "agents": agents,
                "active": active,
                "paused": [entry for entry in active if entry.get("paused")],
                # Same cutoff as runner.reap_stale_runs: a "running" row whose
                # heartbeat is older than this has lost its worker and is only
                # waiting to be reaped. The panel marks it stale instead of
                # silently counting it as live work.
                "stale_after": db.iso(
                    db.utcnow() - timedelta(seconds=max(self.settings.lease_seconds * 2, 120))
                ),
                "messages": messages,
                "categories": categories,
                "counts": counts,
                "schedules": schedules,
                "supervisor": {"pid": _supervisor_pid(self.settings)},
            }
        finally:
            conn.close()

    # -- file viewer (read-only; allowlisted roots only) ------------------
    def _resolve_files(self, query) -> None:
        try:
            result = fileview.resolve_batch(self.settings, query, org=self._org())
        except fileview.ViewError as exc:
            return self._json(exc.payload(), exc.status)
        return self._json(result)

    def _view_file(self, query) -> None:
        try:
            result = fileview.read(self.settings, query, org=self._org())
        except fileview.ViewError as exc:
            return self._json(exc.payload(), exc.status)
        body_bytes = result["body"]
        filename = (
            str(result.get("filename") or "file")
            .replace('"', "").replace("\\", "").replace("\r", "").replace("\n", "")
        )
        disposition = "attachment" if result.get("download") else "inline"
        self.send_response(200)
        self.send_header("Content-Type", result["content_type"])
        self.send_header("Content-Length", str(len(body_bytes)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Disposition", f'{disposition}; filename="{filename}"')
        self.end_headers()
        self.wfile.write(body_bytes)

    # -- artifacts (read-only; no directory listing beyond the store) -----
    def _artifacts(self, query) -> dict:
        def one(key: str, default: str | None = None) -> str | None:
            return (query.get(key) or [default])[0]

        try:
            limit = int(one("limit", "24") or "24")
        except ValueError as exc:
            raise ValueError("limit must be an integer") from exc
        archived = str(one("archived", "") or "").strip().lower()
        return artifacts.list_artifacts(
            self.settings.home,
            limit=limit,
            cursor=one("cursor"),
            artifact_type=one("type"),
            query=one("q"),
            archived=archived in ("1", "true", "yes"),
        )

    def _artifact_archive(self, artifact_id: str, payload: dict) -> dict:
        """Panel-scoped presentation flag; no scheduler or run state involved."""
        archived = payload.get("archived", True)
        if not isinstance(archived, bool):
            raise ValueError("archived must be a boolean")
        try:
            meta = artifacts.set_archived(self.settings.home, artifact_id, archived)
        except artifacts.ArtifactError as exc:
            return self._error(404, str(exc))
        return {
            "id": meta.get("id"),
            "archived": bool(meta.get("archived")),
            "archived_at": meta.get("archived_at"),
        }

    def _artifact_file(self, artifact_id: str, kind: str) -> None:
        home = self.settings.home
        meta = artifacts.find(home, artifact_id)
        if meta is None:
            return self._error(404, f"unknown artifact: {artifact_id}")
        if artifacts.is_expired(meta):
            return self._error(410, f"artifact expired: {artifact_id}")
        if kind == "thumbnail":
            path = artifacts.thumbnail_file(meta)
            if path is None:
                original = artifacts.primary_file(meta)
                mime = str(meta.get("mime") or "")
                if (
                    original is not None
                    and mime.startswith("image/")
                    and original.stat().st_size <= artifacts.THUMBNAIL_SERVE_BYTES
                ):
                    path = original
            if path is None:
                return self._error(404, f"no thumbnail for {artifact_id}")
            # The served bytes are the thumbnail image, never the artifact itself
            # (a document artifact's meta mime must not blank the panel preview).
            mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            return self._bytes(path.read_bytes(), mime)
        path = artifacts.primary_file(meta)
        if path is None:
            return self._error(404, f"artifact file missing: {artifact_id}")
        return self._bytes(
            path.read_bytes(),
            str(meta.get("mime") or "application/octet-stream"),
            filename=path.name,
        )

    # -- log sources (read-only) -----------------------------------------
    def _logs_ok(self) -> bool:
        """Header-only panel token: log bodies never ride in a URL (loopback exempt)."""
        expected = self.settings.get("AGENTS_WEB_TOKEN")
        if not expected or self._peer_loopback():
            return True
        provided = self.headers.get("X-Agents-Token")
        if not provided:
            scheme, _, value = (self.headers.get("Authorization") or "").partition(" ")
            if scheme.lower() == "bearer":
                provided = value.strip()
        return bool(provided) and hmac.compare_digest(str(provided), str(expected))

    def _log_sources(self) -> dict:
        """Frozen ``sources[]`` contract, plus explicit ``AGENTS_LOG_SOURCES`` files.

        The built-in default log is omitted so the frozen list only reports
        configured sources; ``/api/logs/tail`` and ``/api/logs/stream`` still
        resolve it by name for existing :8787 clients.
        """
        payload = logs.registry(self.settings.home).sources_payload()
        known = {row.get("id") for row in payload["sources"]}
        raw = self.settings.get("AGENTS_LOG_SOURCES")
        if raw and str(raw).strip():
            for name, path in sorted(logstream.sources(self.settings).items()):
                if name in known:
                    continue
                described = logstream.describe(path)
                payload["sources"].append({
                    "name": name,
                    "id": name,
                    "label": name,
                    "site": self.settings.get("AGENTS_SITE") or "",
                    "transport": "file",
                    "state": "ok" if described.get("exists") else "error",
                    "error": None,
                    "paused": False,
                    "drops": 0,
                    "name": name,
                    **described,
                })
        return payload

    def _log_tail(self, query) -> dict:
        """One-shot scrollback; ``offset`` resumes after a previous response.

        Without ``offset`` this returns the last ``last`` lines. With ``offset``
        it returns the complete lines appended since that byte offset, so a
        polling ``http-tail`` reader can use the same resume token as the stream.
        """
        name, path = logstream.resolve(self.settings, (query.get("source") or [None])[0])
        last = max(1, int((query.get("last") or ["200"])[0]))
        raw_offset = (query.get("offset") or [None])[0]
        if raw_offset in (None, ""):
            lines, offset = logstream.tail(path, last)
            return {"source": name, "path": str(path), "offset": offset, "lines": lines}
        follower = logstream.Follower(path, offset=max(0, int(raw_offset)))
        try:
            batch = follower.poll()
        finally:
            follower.close()
        return {
            "source": name,
            "path": str(path),
            "offset": batch.offset,
            "lines": batch.lines[-last:],
            "reset": batch.reset,
            "dropped": batch.dropped,
        }

    def _sse(self, payload: dict, *, event: str | None = None) -> None:
        chunk = f"event: {event}\n" if event else ""
        chunk += f"data: {json.dumps(payload, default=str)}\n\n"
        self.wfile.write(chunk.encode("utf-8"))
        self.wfile.flush()

    def _file_log_stream(self, query) -> None:
        if not self._logs_ok():
            return self._error(401, "unauthorized")
        name, path = logstream.resolve(self.settings, (query.get("source") or [None])[0])
        last = max(1, int((query.get("last") or ["200"])[0]))
        raw_offset = (query.get("offset") or [None])[0]
        offset = None if raw_offset in (None, "") else max(0, int(raw_offset))
        # A slow consumer blocks on write; the socket timeout bounds it and drops
        # the stream instead of queueing the file in memory.
        self.connection.settimeout(
            float(self.settings.get("AGENTS_LOG_SEND_TIMEOUT") or 15)
        )
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        deadline = time.monotonic() + float(
            self.settings.get("AGENTS_LOG_STREAM_SECONDS") or 1800
        )
        follower = None
        try:
            if offset is None:
                lines, size = logstream.tail(path, last)
                self._sse(
                    {"source": name, "path": str(path), "offset": size, "lines": lines},
                    event="scrollback",
                )
                offset = size
            follower = logstream.Follower(path, offset=offset)
            idle = 0.0
            while time.monotonic() < deadline:
                batch = follower.poll()
                if batch.reset:
                    self._sse(
                        {"source": name, "reason": "rotated", "offset": batch.offset},
                        event="reset",
                    )
                if batch.dropped:
                    self._sse(
                        {"source": name, "dropped": batch.dropped, "offset": batch.offset},
                        event="gap",
                    )
                if batch.lines:
                    idle = 0.0
                    self._sse(
                        {"source": name, "offset": batch.offset, "lines": batch.lines}
                    )
                else:
                    idle += 0.5
                    if idle >= 15:
                        idle = 0.0
                        self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
                time.sleep(0.5)
        except (BrokenPipeError, ConnectionResetError, socket.timeout, OSError):
            pass
        finally:
            if follower is not None:
                follower.close()
            try:
                self.wfile.write(b"event: end\ndata: {}\n\n")
                self.wfile.flush()
            except OSError:
                pass

    def _state(self) -> dict:
        """Read-only panel state for the header restart and deploy chips."""
        try:
            deploy_state = deploy_mod.panel_state(self.settings)
        except Exception:  # noqa: BLE001 - header state must never 500
            deploy_state = None
        active = []
        conn = None
        try:
            conn = self._conn()
            for row in conn.execute(
                "SELECT r.id, r.agent, r.status, r.mode, r.tokens_json, r.started_at,"
                " r.paused_at, r.message_id, m.state AS message_state"
                " FROM runs r JOIN messages m ON m.id = r.message_id"
                " WHERE r.status = 'running'"
                "    OR (r.status = 'paused' AND m.state = 'paused')"
                " ORDER BY r.started_at DESC"
            ).fetchall():
                entry = {
                    "run_id": row["id"],
                    "agent": row["agent"],
                    "status": row["status"],
                    "message_id": row["message_id"],
                    "message_state": row["message_state"],
                    "paused": row["status"] == "paused",
                    "pausing": bool(
                        row["status"] == "running"
                        and pause.requested_intent(conn, row["message_id"]) is not None
                    ),
                    "paused_at": row["paused_at"],
                    "resumable": bool(
                        row["status"] == "paused" and row["message_state"] == "paused"
                    ),
                }
                entry.update(run_telemetry.for_run(conn, self.settings, {
                    "id": row["id"],
                    "status": row["status"],
                    "mode": row["mode"],
                    "tokens_json": row["tokens_json"],
                }))
                active.append(entry)
        except Exception:  # noqa: BLE001 - header state must never 500
            active = []
        finally:
            if conn is not None:
                conn.close()
        return {"ts": db.iso(),
                "restart_pending": restart_mod.pending_state(self.settings),
                "deploy": deploy_state,
                "active": active}

    def _prs(self, query) -> dict:
        project = (query.get("project") or [""])[0].strip() or None
        # Read the class attribute directly: an injected plain function must not
        # be rebound as a bound method.
        return pr_panel_payload(
            self.settings, self._org(), project=project, fetch=type(self).pr_fetcher
        )

    def _queue(self, query) -> dict:
        limit = max(1, min(int((query.get("limit") or ["20"])[0]), 100))
        conn = self._conn()
        try:
            org = self._org()
            agents = [(agent.name, agent.role) for agent in org.agents.values()]
            try:
                capacity = low_power.effective_cap(
                    self.settings,
                    getattr(org, "peak_window", None),
                    enabled=low_power.enabled(org),
                    default_percentage=low_power.default_percentage(org),
                    default_agents=low_power.default_agents(
                        org, self.settings.max_parallel
                    ),
                )
            except Exception:  # pragma: no cover - never fail the panel on state I/O
                capacity = self.settings.max_parallel
            return queue_snapshot(conn, agents, capacity, limit)
        finally:
            conn.close()

    def _audit_provider(self, event: str, detail: dict) -> None:
        conn = self._conn()
        try:
            db.audit(conn, "web", event, None, detail)
        finally:
            conn.close()

    def _provider_save(self, payload: dict, service_id: str | None = None) -> dict:
        result = providers.save_service(self.settings, payload, service_id)
        service = result.get("service") or {}
        self._audit_provider(
            "provider.service.saved",
            {"id": service.get("id"), "name": service.get("name"),
             "provider_type": service.get("provider_type")},
        )
        return result

    def _provider_delete(self, service_id: str) -> dict:
        result = providers.delete_service(self.settings, service_id)
        self._audit_provider("provider.service.deleted", {"id": service_id})
        return result

    def _provider_activate(self, payload: dict) -> dict:
        result = providers.activate(self.settings, payload)
        active = result.get("active") or {}
        self._audit_provider(
            "provider.activated",
            {"service_id": active.get("id"), "model": active.get("model")},
        )
        return result

    def _provider_rollback(self, payload: dict) -> dict:
        result = providers.rollback(self.settings, payload)
        backup = result.get("backup") or {}
        self._audit_provider("provider.rolled_back", {"backup_id": backup.get("id")})
        return result

    def _provider_test(self, service_id: str) -> dict:
        result = providers.test_service(self.settings, service_id)
        self._audit_provider(
            "provider.tested",
            {"service_id": service_id, "ok": result.get("ok"),
             "status": result.get("status")},
        )
        return result

    def _low_power_status(self) -> dict:
        """Read-only low-power block for the Send work slider.

        Same ``low_power`` object the metrics payload embeds under
        ``cost.low_power``, without pulling the full metrics snapshot on a
        cold page load.
        """
        org = self._org()
        if not low_power.enabled(org):
            return {}
        return {
            "low_power": low_power.status(
                self.settings,
                getattr(org, "peak_window", None),
                enabled=True,
                default_percentage=low_power.default_percentage(org),
                default_agents=low_power.default_agents(
                    org, self.settings.max_parallel
                ),
            )
        }

    def _low_power(self, payload: dict) -> dict:
        """Set the manual cap: ``{"agents": N}`` with N in ``0..max_agents``.

        Legacy ``{"percentage": 100|50|25}`` and a numeric ``mode`` field
        (``"50"``/``"50%"``) are accepted as aliases and mapped to absolute
        agent counts at the current normal cap; the removed ``auto``/``on``/
        ``off`` words are rejected with 400.
        """
        org = self._org()
        kwargs = {
            "enabled": low_power.enabled(org),
            "default_percentage": low_power.default_percentage(org),
            "default_agents": low_power.default_agents(
                org, self.settings.max_parallel
            ),
        }
        if "agents" in payload:
            return low_power.set_agents(
                self.settings, payload["agents"],
                getattr(org, "peak_window", None), **kwargs
            )
        if "percentage" in payload:
            return low_power.set_percentage(
                self.settings, payload["percentage"],
                getattr(org, "peak_window", None), **kwargs
            )
        if "mode" in payload:
            return low_power.set_percentage(
                self.settings, payload["mode"],
                getattr(org, "peak_window", None), **kwargs
            )
        normal_cap = max(1, int(self.settings.max_parallel))
        raise ValueError(f"agents must be an integer between 0 and {normal_cap}")

    def _queue_defer(self, message_id: str, payload: dict) -> dict:
        deferred = payload.get("deferred")
        if not isinstance(deferred, bool):
            raise ValueError("deferred must be a boolean")
        row = self._conn_row(message_id)
        if row is None:
            raise LookupError(f"no message {message_id}")
        if row["state"] != "queued":
            raise RuntimeError(f"message {message_id} is {row['state']}, not queued")
        window = getattr(self._org(), "peak_window", None)
        now = db.utcnow()
        until = db.iso(low_power._window(window).next_off_peak(now)) if deferred else None
        reason = payload.get("reason")
        reason = " ".join(str(reason).split())[:200] if isinstance(reason, str) else None
        conn = self._conn()
        try:
            with db.transaction(conn):
                row = conn.execute(
                    "SELECT refs_json FROM messages WHERE id = ? AND state = 'queued'",
                    (message_id,),
                ).fetchone()
                if row is None:
                    raise RuntimeError(f"message {message_id} is no longer queued")
                refs = db.loads(row["refs_json"], {})
                refs = refs if isinstance(refs, dict) else {}
                if deferred:
                    refs["defer"] = {"requested_at": db.iso(now), "reason": reason or "user"}
                else:
                    refs.pop("defer", None)
                conn.execute(
                    "UPDATE messages SET not_before = ?, refs_json = ?, updated_at = ? WHERE id = ?",
                    (until, db.dumps(refs), db.iso(now), message_id),
                )
        finally:
            conn.close()
        return {
            "id": message_id,
            "deferred": deferred,
            "deferred_until": until,
            "defer_reason": (reason or "user") if deferred else None,
        }

    def _conn_row(self, message_id: str):
        conn = self._conn()
        try:
            return conn.execute(
                "SELECT id, state FROM messages WHERE id = ?", (message_id,)
            ).fetchone()
        finally:
            conn.close()

    def _backlog(self) -> dict:
        conn = self._conn()
        try:
            return backlog_snapshot(self.settings.home, conn)
        finally:
            conn.close()

    def _projects(self) -> dict:
        return project_docs.projects_payload(self.settings.home, self._org())

    def _routines(self) -> dict:
        return routines.payload(self._org(), self.settings, now=type(self).routines_now)

    def _project_services(self, query) -> dict:
        project = (query.get("project") or [""])[0].strip() or None
        return project_services.status_payload(
            self._org(),
            self.settings,
            project=project,
            runner=type(self).project_service_runner,
        )

    def _project_service_action(self, payload: dict) -> dict:
        result = project_services.action_payload(
            self._org(),
            self.settings,
            payload,
            runner=type(self).project_service_runner,
        )
        service = result.get("service") or {}
        status = result.get("status") or {}
        conn = self._conn()
        try:
            db.audit(
                conn,
                "web",
                "project.service.action",
                result.get("project"),
                {
                    "project": result.get("project"),
                    "service_id": service.get("id"),
                    "unit": service.get("unit"),
                    "action": result.get("action"),
                    "status": status.get("status"),
                    "site": result.get("site"),
                },
            )
            conn.commit()
        finally:
            conn.close()
        return result

    def _plans(self, query) -> dict:
        project = (query.get("project") or [""])[0].strip() or None
        return plans.list_payload(self._org(), self.settings, project=project)

    def _plan_state(self, payload: dict) -> dict:
        result = plans.set_state_payload(
            self._org(), self.settings, payload, updated_by="web"
        )
        plan = result.get("plan") or {}
        conn = self._conn()
        try:
            db.audit(
                conn,
                "web",
                "plan.state.set",
                plan.get("id"),
                {
                    "plan": plan.get("id"),
                    "project": plan.get("project"),
                    "path": plan.get("path"),
                    "state": plan.get("state"),
                    "previous_state": result.get("previous_state"),
                    "updated_by": "web",
                },
            )
            conn.commit()
        finally:
            conn.close()
        return result

    def _project_doc(self, query) -> dict:
        project = (query.get("project") or [""])[0]
        path = (query.get("path") or [""])[0]
        return project_docs.doc_payload(self.settings.home, self._org(), project, path)

    def _outbox(self, query) -> dict:
        """Read-only view of the delivery table (acks included).

        The message rows only carry agent mail; delivery-only status acks live
        in ``outbox`` with kind ``ack`` and had no read route until this one.
        """
        limit = max(1, min(int((query.get("limit") or ["50"])[0]), 200))
        status = (query.get("status") or [""])[0]
        conn = self._conn()
        try:
            items = outbox.list_items(conn, status=status or None, limit=limit)
        finally:
            conn.close()
        return {
            "items": [
                {
                    "id": item.id,
                    "kind": item.kind,
                    "agent": item.agent,
                    "subject": item.subject,
                    "status": item.status,
                    "created_at": item.created_at,
                    "agent_message_id": item.agent_message_id,
                    **(
                        {"transport": item.transport}
                        if item.transport != "email"
                        else {}
                    ),
                }
                for item in items
            ]
        }

    def _outbox_item(self, item_id: str) -> dict | None:
        """Full read-only detail for one outbox row, including its body."""
        conn = self._conn()
        try:
            item = outbox.get_item(conn, item_id)
        finally:
            conn.close()
        if item is None:
            return None
        return {
            "id": item.id,
            "kind": item.kind,
            "agent": item.agent,
            "sender": item.sender,
            "recipients": list(item.recipients),
            "subject": item.subject,
            "body": item.body,
            "status": item.status,
            "created_at": item.created_at,
            "sent_at": item.sent_at,
            "agent_message_id": item.agent_message_id,
            "message_id": item.message_id,
            "root_id": item.root_id,
            "error": item.error,
            "attempts": item.attempts,
            "attachments": list(item.attachments),
            **(
                {"transport": item.transport}
                if item.transport != "email"
                else {}
            ),
        }

    def _messages(self, query, caller: ingress.Caller | None = None) -> dict:
        """List messages; the history panel's read-only browse path.

        Additive params over the original agent/state/category/limit:

        ``q``              case-insensitive terms over subject, body, id, the
                           sender/recipient and refs ("PR #1234", "#1234", "msg_…")
        ``from`` / ``to``  ISO timestamps bounding the completion time
        ``offset``         rows to skip, so a client can page a stable order
        ``order=history``  completion order (``id`` breaks ties) instead of the
                           default creation order
        ``project``        one slug or a comma list; untagged rows are excluded
        ``facets=1``       include the distinct recipients of the current scope
        ``facets=1&by=project`` (or ``projects=1``)
                           include each project of the current scope with its
                           count as ``{"project", "count"}``, most-used first

        Responses also carry the filtered ``total`` plus the limit/offset they
        describe, so the panel can say "showing N of TOTAL". Every original
        param and the caller's ownership filter behave as before.
        """
        limit = max(0, min(int((query.get("limit") or ["50"])[0]), 200))
        offset = max(0, int((query.get("offset") or ["0"])[0]))
        clauses = []
        params: list = []
        state = (query.get("state") or [""])[0]
        if state:
            states = [item for item in state.split(",") if item]
            clauses.append(f"state IN ({','.join('?' for _ in states)})")
            params.extend(states)
        category = (query.get("category") or [""])[0]
        if category:
            categories = [item for item in category.split(",") if item]
            clauses.append(f"category IN ({','.join('?' for _ in categories)})")
            params.extend(categories)
        # The agent and project facets are scoped by state/category, never by
        # their own filter: a narrowed dropdown must still offer the other
        # agents/projects.
        scope_clauses, scope_params = list(clauses), list(params)
        project = [item.strip() for item in (query.get("project") or [""])[0].split(",")
                   if item.strip()]
        if project:
            clauses.append(f"TRIM(project) IN ({','.join('?' for _ in project)})")
            params.extend(project)
        agent = (query.get("agent") or [""])[0]
        if agent:
            clauses.append("recipient = ?")
            params.append(agent)
        q = (query.get("q") or [""])[0].strip()
        if q:
            clause, search_params = _message_search(q)
            clauses.append(clause)
            params.extend(search_params)
        frm = (query.get("from") or [""])[0].strip()
        to = (query.get("to") or [""])[0].strip()
        if frm:
            clauses.append(f"datetime({_MESSAGE_WHEN}) >= datetime(?)")
            params.append(frm)
        if to:
            clauses.append(f"datetime({_MESSAGE_WHEN}) <= datetime(?)")
            params.append(to)
        if caller is not None:
            # Ownership stays a hard SQL filter: exact offsets and totals, and
            # no other caller's rows are ever read into the response.
            clauses.append("json_extract(refs_json, '$.caller.id') = ?")
            params.append(caller.id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        scope_where = f"WHERE {' AND '.join(scope_clauses)}" if scope_clauses else ""
        order = ("COALESCE(completed_at, updated_at, created_at) DESC, id DESC"
                 if (query.get("order") or [""])[0] == "history"
                 else "created_at DESC, id DESC")
        conn = self._conn()
        try:
            for value in (frm, to):
                if value and conn.execute("SELECT datetime(?)", (value,)).fetchone()[0] is None:
                    raise ValueError(f"invalid ISO timestamp: {value}")
            rows = conn.execute(
                f"SELECT * FROM messages {where} ORDER BY {order} LIMIT ? OFFSET ?",
                (*params, limit, offset),
            ).fetchall()
            total = conn.execute(f"SELECT COUNT(*) FROM messages {where}", params).fetchone()[0]
            timings = run_timings(conn, [row["id"] for row in rows])
            answers = latest_answers(conn, [row["id"] for row in rows])
            org = self._org()
            payload = {
                "messages": [
                    self._message_row(
                        row, timings.get(row["id"]), answers.get(row["id"]), org=org
                    )
                    for row in rows
                ],
                "total": total,
                "limit": limit,
                "offset": offset,
            }
            if caller is not None:
                payload["caller"] = caller.id
            else:
                facets_on = (query.get("facets") or [""])[0] == "1"
                if facets_on:
                    payload["agents"] = [
                        row[0]
                        for row in conn.execute(
                            f"SELECT DISTINCT recipient FROM messages {scope_where}"
                            " ORDER BY recipient",
                            scope_params,
                        )
                    ]
                by_project = (query.get("by") or [""])[0].strip().lower() == "project"
                if (facets_on and by_project) or (query.get("projects") or [""])[0] == "1":
                    payload["projects"] = [
                        {"project": row[0], "count": row[1]}
                        for row in conn.execute(
                            "SELECT TRIM(project) AS project, COUNT(*) AS n"
                            f" FROM messages {scope_where}"
                            + (" AND " if scope_where else " WHERE ")
                            + "project IS NOT NULL AND TRIM(project) NOT IN ('', '-')"
                            " GROUP BY TRIM(project) ORDER BY n DESC, project ASC",
                            scope_params,
                        )
                    ]
            return payload
        finally:
            conn.close()

    def _message(self, message_id: str, caller: ingress.Caller | None = None) -> dict:
        conn = self._conn()
        try:
            row = conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
            if row is None:
                raise LookupError(f"message not found: {message_id}")
            if caller is not None:
                refs = db.loads(row["refs_json"], {})
                # A caller can only read its own tasks; hide anything else as missing.
                if (refs.get("caller") or {}).get("id") != caller.id:
                    raise LookupError(f"message not found: {message_id}")
            runs = []
            for run_row in conn.execute(
                "SELECT * FROM runs WHERE message_id = ? ORDER BY started_at", (message_id,)
            ).fetchall():
                run = db.row_to_dict(run_row)
                run["result"] = db.loads(run.pop("result_json", None), None)
                run["tokens"] = db.loads(run.pop("tokens_json", None), {})
                # History/Result payloads already sum per-run values; keep this
                # run's own increment so a resumed task is not double counted.
                run.update(run_telemetry.for_run(
                    conn, self.settings, run, seed_tokens=False
                ))
                run = self._annotate_run_pause(conn, run, row["state"])
                runs.append(run)
            timing = _run_timing_from_rows(runs)
            org = self._org()
            message = self._message_row(
                row, timing, latest_answers(conn, [message_id]).get(message_id), org=org
            )
            message["editable"] = message_editable(row, org.agents)
            return {"message": message, "runs": runs}
        finally:
            conn.close()

    def _edit_message(self, message_id: str, payload: dict) -> dict:
        """Edit subject/body of a queued panel/human message before dispatch.

        The transaction serialises against ``inbox.claim`` (both BEGIN
        IMMEDIATE): if the supervisor claims the row first, the state/runs
        guard fails cleanly with 409 instead of overwriting a started run.
        ``refs_json``/project/attribution are never rewritten, so provenance
        and dispatch attribution survive the edit.
        """
        updates: dict[str, str] = {}
        if "subject" in payload:
            subject = payload.get("subject")
            if not isinstance(subject, str):
                raise ValidationError("subject must be a string")
            subject = subject.strip()
            if not subject:
                raise ValidationError("subject is required")
            if len(subject) > EDIT_SUBJECT_MAX:
                raise ValidationError(
                    f"subject must be <= {EDIT_SUBJECT_MAX} characters"
                )
            if "\n" in subject or "\r" in subject:
                raise ValidationError("subject must be a single line")
            updates["subject"] = subject
        if "body" in payload:
            body = payload.get("body")
            if not isinstance(body, str):
                raise ValidationError("body must be a string")
            if len(body) > EDIT_BODY_MAX:
                raise ValidationError(f"body must be <= {EDIT_BODY_MAX} characters")
            updates["body"] = body
        if not updates:
            raise ValidationError("subject or body is required")
        org = self._org()
        conn = self._conn()
        try:
            with db.transaction(conn):
                row = conn.execute(
                    "SELECT * FROM messages WHERE id = ?", (message_id,)
                ).fetchone()
                if row is None:
                    raise LookupError(f"message not found: {message_id}")
                state = str(row["state"] or "")
                if state != "queued":
                    raise RuntimeError(
                        f"{message_id} is {state}; only queued messages can be edited"
                    )
                if not message_editable(row, org.agents):
                    raise PermissionError(
                        f"{message_id} is not an editable panel/human queued message"
                    )
                new_subject = updates.get("subject", row["subject"])
                new_body = updates.get("body", row["body"])
                changed = [
                    field for field, value in (
                        ("subject", new_subject), ("body", new_body),
                    ) if value != row[field]
                ]
                cursor = conn.execute(
                    "UPDATE messages SET subject = ?, body = ?, updated_at = ?"
                    " WHERE id = ? AND state = 'queued'"
                    " AND NOT EXISTS (SELECT 1 FROM runs WHERE message_id = messages.id)",
                    (new_subject, new_body, db.iso(), message_id),
                )
                if cursor.rowcount != 1:
                    raise RuntimeError(
                        f"{message_id} was claimed before the edit could be saved"
                    )
                db.audit(
                    conn, "web", "message.edited", message_id,
                    {"fields": changed, "state": "queued"},
                )
            updated = conn.execute(
                "SELECT * FROM messages WHERE id = ?", (message_id,)
            ).fetchone()
            message = self._message_row(updated, org=org)
            message["editable"] = message_editable(updated, org.agents)
            return {"id": message_id, "message": message}
        finally:
            conn.close()

    def _message_row(
        self, row, timing: dict | None = None, answer: dict | None = None, org=None
    ) -> dict:
        payload = db.row_to_dict(row)
        payload["cc"] = db.loads(payload.pop("cc_json", "[]"), [])
        payload["refs"] = db.loads(payload.pop("refs_json", "{}"), {})
        payload["run_id"] = timing.get("run_id") if timing else None
        payload["run_started_at"] = timing.get("run_started_at") if timing else None
        payload["run_ended_at"] = timing.get("run_ended_at") if timing else None
        payload["duration_seconds"] = timing.get("duration_seconds") if timing else None
        payload["paused"] = payload.get("state") == "paused"
        payload["link_base"] = fileview.surface_base(
            self.settings, org if org is not None else self._org(),
            workdir=payload.get("worktree"), project=payload.get("project"),
        )
        if answer:
            payload["answer"] = answer
        return payload

    def _events(self, run_id: str, after: int) -> dict:
        conn = self._conn()
        try:
            run_row = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
            if run_row is None:
                raise LookupError(f"run not found: {run_id}")
            rows = conn.execute(
                "SELECT * FROM events WHERE run_id = ? AND seq > ? ORDER BY seq LIMIT 1000",
                (run_id, after),
            ).fetchall()
            run = db.row_to_dict(run_row)
            run["result"] = db.loads(run.pop("result_json", None), None)
            run["tokens"] = db.loads(run.pop("tokens_json", None), {})
            run.update(run_telemetry.for_run(conn, self.settings, run))
            run = self._annotate_run_pause(conn, run)
            run["link_base"] = fileview.surface_base(
                self.settings, self._org(),
                workdir=run.get("workdir"), project=run.get("project"),
            )
            events = [self._event_row(row) for row in rows]
            events = run_telemetry.enrich_events(conn, self.settings, run, events)
            return {"run": run, "events": events, "timing": run.get("timing")}
        finally:
            conn.close()

    def _run(self, run_id: str) -> dict:
        """One run payload with the additive turn/usage/timing telemetry."""
        conn = self._conn()
        try:
            run_row = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
            if run_row is None:
                raise LookupError(f"run not found: {run_id}")
            run = db.row_to_dict(run_row)
            run["result"] = db.loads(run.pop("result_json", None), None)
            run["tokens"] = db.loads(run.pop("tokens_json", None), {})
            run.update(run_telemetry.for_run(conn, self.settings, run))
            run = self._annotate_run_pause(conn, run)
            run["link_base"] = fileview.surface_base(
                self.settings, self._org(),
                workdir=run.get("workdir"), project=run.get("project"),
            )
            return {"run": run}
        finally:
            conn.close()

    def _run_timing(self, run_id: str) -> dict:
        """Compact timing summary for one run (phases, turns, tool stats)."""
        conn = self._conn()
        try:
            run_row = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
            if run_row is None:
                raise LookupError(f"run not found: {run_id}")
            run = {
                "id": run_row["id"],
                "status": run_row["status"],
                "mode": run_row["mode"],
                "started_at": run_row["started_at"],
                "ended_at": run_row["ended_at"],
                "tokens": db.loads(run_row["tokens_json"], {}),
            }
            telemetry = run_telemetry.for_run(conn, self.settings, run)
            return {
                "run_id": run_row["id"],
                "status": run_row["status"],
                "duration_ms": telemetry.get("duration_ms"),
                "timing": telemetry.get("timing"),
            }
        finally:
            conn.close()

    def _run_usage(self, run_id: str) -> dict:
        """Safe usage snapshot for one run (live file or stored tokens)."""
        conn = self._conn()
        try:
            run_row = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
            if run_row is None:
                raise LookupError(f"run not found: {run_id}")
            telemetry = run_telemetry.for_run(conn, self.settings, {
                "id": run_row["id"],
                "status": run_row["status"],
                "mode": run_row["mode"],
                "tokens": db.loads(run_row["tokens_json"], {}),
            })
            return telemetry["usage"]
        finally:
            conn.close()

    def _event_row(self, row) -> dict:
        event = db.loads(row["payload"], {}) or {}
        event.setdefault("type", row["type"])
        event["seq"] = row["seq"]
        event["ts"] = row["ts"]
        if row["agent_id"]:
            event["subagent"] = row["agent_id"]
        if event.get("type") == "result" and not isinstance(event.get("data"), dict):
            # The CLI (and the runner's synthetic terminal row) carry exitCode
            # and usage at the top level; the panel reads ev.data.
            event["data"] = {
                key: event[key]
                for key in ("exitCode", "exit_code", "usage", "sessionId", "timestamp")
                if key in event
            }
        return event

    # -- log follower ----------------------------------------------------
    def _log_lines(self, source_id: str, query) -> dict:
        source = logs.registry(self.settings.home).get(source_id)
        raw_cursor = (query.get("cursor") or [None])[0]
        cursor = None if raw_cursor in (None, "") else int(raw_cursor)
        raw_limit = (query.get("limit") or [None])[0]
        limit = None if raw_limit in (None, "") else max(1, int(raw_limit))
        return source.snapshot(cursor, limit)

    def _log_pause(self, source_id: str, payload: dict) -> dict:
        paused = payload.get("paused", True)
        if not isinstance(paused, bool):
            raise ValueError("paused must be a boolean")
        return logs.registry(self.settings.home).get(source_id).set_paused(paused)

    def _log_ingest(self, source_id: str, raw) -> None:
        source = logs.registry(self.settings.home).get(source_id)
        text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
        lines = [line for line in text.splitlines() if line.strip()]
        return self._json(source.ingest(lines), 202)

    def _pr_event(self, raw, payload: dict, query) -> None:
        """Accept a GitHub pull_request delivery (HMAC) or a local panel call."""
        signature = self.headers.get(pr_events.SIGNATURE_HEADER)
        if signature:
            if not pr_events.verify_signature(self.settings, raw, signature):
                return self._json(
                    {
                        "error": {
                            "code": "invalid_signature",
                            "message": "webhook signature is invalid",
                        }
                    },
                    401,
                )
        elif not self._panel_ok(query):
            return self._json(
                {
                    "error": {
                        "code": "unauthenticated",
                        "message": "panel token or a valid webhook signature is required",
                    }
                },
                401,
            )
        event_name = (self.headers.get(pr_events.EVENT_HEADER) or "").strip() or None
        delivery_id = (self.headers.get(pr_events.DELIVERY_HEADER) or "").strip() or None
        conn = self._conn()
        try:
            result = pr_events.handle_event(
                conn,
                self.settings,
                self._org(),
                payload,
                mailbox=Mailbox(self.settings.mail_dir),
                event=event_name,
                delivery_id=delivery_id,
            )
        except (ValidationError, ValueError) as exc:
            return self._error(400, str(exc))
        except Exception as exc:  # pragma: no cover - defensive
            return self._error(500, f"{type(exc).__name__}: {exc}")
        finally:
            conn.close()
        return self._json(result, 202 if result.get("dispatched") else 200)

    def _log_stream(self, source_id: str, query) -> None:
        source = logs.registry(self.settings.home).get(source_id)
        header = (self.headers.get("Last-Event-ID") or "").strip()
        raw_cursor = header or (query.get("cursor") or [""])[0]
        try:
            cursor = int(raw_cursor) if raw_cursor else 0
        except ValueError:
            cursor = 0
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

        def emit(event: str, data: dict, event_id: int | None = None) -> None:
            prefix = f"id: {event_id}\n" if event_id is not None else ""
            self.wfile.write(
                f"{prefix}event: {event}\ndata: {json.dumps(data, default=str)}\n\n".encode("utf-8")
            )
            self.wfile.flush()

        deadline = time.monotonic() + float(self.settings.get("AGENTS_WEB_STREAM_SECONDS") or 1800)
        last_state: tuple[str, str] | None = None
        idle = 0.0
        try:
            self.wfile.write(b"retry: 1000\n\n")
            self.wfile.flush()
            if cursor <= 0:
                for line in source.buffer.last(source.backlog_lines):
                    cursor = line.seq
                    emit("line", line.to_dict(), line.seq)
            while time.monotonic() < deadline:
                lines, _ = source.buffer.since(cursor, logs.SEQ_LIMIT)
                for line in lines:
                    cursor = line.seq
                    emit("line", line.to_dict(), line.seq)
                current = (source.state, source.error)
                if current != last_state:
                    last_state = current
                    emit("state", {"id": source.id, "state": source.state,
                                   "error": source.error, "paused": source.paused})
                    if source.state == logs.ERROR:
                        emit("error", {"id": source.id, "error": source.error})
                if not lines:
                    idle += 0.25
                    if idle >= 15:
                        idle = 0.0
                        self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
                else:
                    idle = 0.0
                time.sleep(0.25)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            try:
                self.wfile.write(b"event: end\ndata: {}\n\n")
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

    def _stream(self, run_id: str, after: int) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        conn = self._conn()
        stream_seconds = max(
            0.1, float(self.settings.get("AGENTS_WEB_STREAM_SECONDS") or 1800)
        )
        deadline = time.monotonic() + stream_seconds
        idle = 0.0
        last_usage = None
        try:
            while True:
                rows = conn.execute(
                    "SELECT * FROM events WHERE run_id = ? AND seq > ? ORDER BY seq LIMIT 500",
                    (run_id, after),
                ).fetchall()
                batch = [self._event_row(row) for row in rows]
                if batch:
                    batch = run_telemetry.enrich_events(
                        conn, self.settings, {"id": run_id}, batch
                    )
                    after = batch[-1]["seq"]
                    idle = 0.0
                    self.wfile.write(f"data: {json.dumps(batch, default=str)}\n\n".encode("utf-8"))
                    self.wfile.flush()
                else:
                    idle += 0.75
                    if idle >= 15:
                        idle = 0.0
                        self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
                run = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
                if run is None:
                    break
                # The header updates from this named frame without reloading the
                # run or replaying the whole event history. A plain EventSource
                # onmessage handler ignores it, so existing clients are unchanged.
                telemetry = run_telemetry.for_run(conn, self.settings, {
                    "id": run_id,
                    "status": run["status"],
                    "mode": run["mode"],
                    "tokens": db.loads(run["tokens_json"], {}),
                })
                frame = json.dumps({
                    "run_id": run_id,
                    "status": run["status"],
                    "turns": telemetry["turns"],
                    "turn_limit": telemetry.get("turn_limit", 0),
                    "turn_seed": telemetry.get("turn_seed", 0),
                    "subagent_turns": telemetry.get("subagent_turns", 0),
                    "turn_id": telemetry["turn_id"],
                    "usage": telemetry["usage"],
                    "timing": telemetry.get("timing"),
                }, default=str, sort_keys=True)
                if frame != last_usage:
                    last_usage = frame
                    self.wfile.write(f"event: usage\ndata: {frame}\n\n".encode("utf-8"))
                    self.wfile.flush()
                if run["status"] != "running" and not batch:
                    break
                # A live run can outlast the stream deadline. Roll the window
                # and emit a named keepalive instead of ending the stream, so
                # a still-running follow does not drop and resync mid-run.
                now = time.monotonic()
                if run["status"] == "running" and now >= deadline:
                    keepalive = json.dumps(
                        {"run_id": run_id, "status": run["status"]}, sort_keys=True
                    )
                    self.wfile.write(
                        f"event: keepalive\ndata: {keepalive}\n\n".encode("utf-8")
                    )
                    self.wfile.flush()
                    deadline = now + stream_seconds
                time.sleep(0.75)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            conn.close()
            try:
                self.wfile.write(b"event: end\ndata: {}\n\n")
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

    def _create_message(self, payload: dict):
        caller = payload.get("caller") or self.headers.get("X-Agents-Caller")
        if caller:
            # ``ingress.submit`` reads the caller from the envelope; a caller sent
            # in the header (contract F15) must be lifted into it, or every
            # header-authenticated request falls through as "unknown caller".
            if not payload.get("caller"):
                payload = dict(payload, caller=caller)
            conn = self._conn()
            try:
                return ingress.submit(
                    conn,
                    self.settings,
                    self._org(),
                    payload,
                    Mailbox(self.settings.mail_dir),
                    presented_secret=self.headers.get("X-Agents-Caller-Secret"),
                    remote=(self.client_address[0] if self.client_address else ""),
                )
            finally:
                conn.close()
        to = str(payload.get("to") or "").strip()
        org = self._org()
        if to not in org.agents:
            raise ValidationError(f"unknown recipient {to!r}; known: {', '.join(sorted(org.agents))}")
        subject = payload.get("subject") or "(no subject)"
        body = payload.get("body") or ""
        # The panel form may leave the project empty; the subject/body paths
        # name it deterministically, and ambiguous evidence names nothing.
        project = str(payload.get("project") or "").strip() or None
        raw_refs = payload.get("refs")
        if raw_refs is not None and not isinstance(raw_refs, dict):
            raise ValidationError("'refs' must be an object")
        referenced = normalize_referenced_messages(
            raw_refs.get(REFERENCED_MESSAGES_KEY) if isinstance(raw_refs, dict) else None
        )
        # Attached message ids are not project evidence; keep the attribution
        # resolver on the caller's other refs keys as before.
        attr_refs = (
            {key: value for key, value in raw_refs.items() if key != REFERENCED_MESSAGES_KEY}
            if isinstance(raw_refs, dict) else None
        )
        refs: dict = {}
        if not project:
            found = attribution.Resolver(org, self.settings.home).resolve(
                subject=subject, body=body, refs=attr_refs
            )
            if found.project:
                project = found.project
                refs[attribution.SOURCE_KEY] = attribution.SOURCE_INFERRED
        if referenced:
            refs[REFERENCED_MESSAGES_KEY] = referenced
        envelope = Envelope.from_dict(
            {
                "to": to,
                "from": "web",
                "type": payload.get("type") or "task",
                "subject": subject,
                "body": body,
                "project": project,
                "priority": payload.get("priority") or "normal",
                "reply_to": payload.get("reply_to") or None,
                "max_attempts": int(payload.get("max_attempts") or self.settings.max_attempts),
                "expects_reply": bool(payload.get("expects_reply", False)),
                "notify_email": payload.get("notify_email") or "inherited",
                "refs": refs,
            }
        )
        route = routing.classify(
            org,
            project_slug=project,
            subject=envelope.subject,
            body=envelope.body or "",
            site=location.load(self.settings).name,
        )
        if route.redirect:
            return (
                {
                    "error": f"{route.project or project} work is owned by {route.owner}",
                    "reason": "office_window",
                    "project": route.project,
                    "owner": route.owner,
                },
                409,
            )
        conn = self._conn()
        try:
            if not payload.get("force"):
                rejection = preflight.check(
                    conn, to, envelope.subject, envelope.body or ""
                )
                if rejection is not None:
                    return (
                        {
                            "error": rejection["detail"],
                            "reason": rejection["reason"],
                            "id": rejection.get("conflict"),
                        },
                        409,
                    )
            message_id = inbox.enqueue(
                conn, envelope, Mailbox(self.settings.mail_dir), list(org.agents), org=org
            )
        finally:
            conn.close()
        return {"id": message_id, "message": envelope.to_dict()}

    def _answer(self, message_id: str, payload: dict) -> dict:
        """Answer a needs_input/dead/failed message from the panel.

        Mirrors the inbound-email reply path: a human-origin message is enqueued
        into the existing thread with ``reply_to``/``session_id`` set, so the
        agent resumes the same session instead of starting over. The answered
        message is closed to ``done`` so the panel stops offering an answer.
        """
        body = str(payload.get("body") or "").strip()
        if not body:
            raise ValidationError("answer body is required")
        org = self._org()
        conn = self._conn()
        try:
            row = conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
            if row is None:
                raise LookupError(f"message not found: {message_id}")
            if row["state"] not in {"needs_input", "dead", "failed"}:
                raise RuntimeError(
                    f"{message_id} is {row['state']}; only needs_input/dead/failed can be answered"
                )
            to = str(payload.get("to") or "").strip() or row["recipient"]
            if to not in org.agents:
                raise ValidationError(
                    f"unknown recipient {to!r}; known: {', '.join(sorted(org.agents))}"
                )
            priority = next(
                (name for name, value in PRIORITIES.items() if value == row["priority"]), "normal"
            )
            envelope = Envelope.from_dict(
                {
                    "to": to,
                    "from": "human",
                    "type": "answer",
                    "subject": reply_subject("ANSWER", message_id, row["subject"]),
                    "body": body,
                    "project": row["project"],
                    "priority": priority,
                    "idempotency_key": f"panel-answer:{message_id}",
                    "refs": {
                        "panel_answer": {"message_id": message_id},
                        untrusted.OPERATOR_KEY: untrusted.operator_marker(source="panel"),
                    },
                    "root_id": row["root_id"],
                    "reply_to": row["id"],
                    "session_id": row["session_id"],
                    "expects_reply": False,
                    "max_attempts": row["max_attempts"] or self.settings.max_attempts,
                    "notify_email": payload.get("notify_email") or "inherited",
                }
            )
            answer_id = inbox.enqueue(
                conn, envelope, Mailbox(self.settings.mail_dir), list(org.agents), org=org
            )
            inbox.set_state(
                conn,
                message_id,
                "done",
                mailbox=Mailbox(self.settings.mail_dir),
                actor="web",
                reason="answered from panel",
            )
            db.audit(conn, "web", "message.answered", message_id, {"answer": answer_id, "to": to})
            conn.commit()
        finally:
            conn.close()
        return {"id": message_id, "state": "done", "answer_id": answer_id, "to": to}

    def _retry(self, message_id: str, payload: dict) -> dict:
        conn = self._conn()
        try:
            if not inbox.requeue(conn, message_id, fresh_session=bool(payload.get("fresh"))):
                raise LookupError(f"message not found: {message_id}")
            db.audit(conn, "web", "message.requeued", message_id, {"fresh": bool(payload.get("fresh"))})
        finally:
            conn.close()
        return {"id": message_id, "state": "queued"}

    def _acknowledge(self, message_id: str, payload: dict) -> dict:
        """Acknowledge a ``user_review`` report: review -> done.

        Idempotent: acknowledging an already-done message is a no-op success,
        so a double panel click or a retried request is harmless. No reply text
        is accepted or stored; this is not the needs_input answer path. A
        dedicated answer (state ``user_answer``) is cleared by
        ``POST /api/messages/<id>/answer/read`` instead.
        """
        conn = self._conn()
        try:
            row = conn.execute("SELECT state FROM messages WHERE id = ?", (message_id,)).fetchone()
            if row is None:
                raise LookupError(f"message not found: {message_id}")
            state = row["state"]
            if state == "user_review":
                inbox.set_state(
                    conn, message_id, "done", mailbox=Mailbox(self.settings.mail_dir),
                    actor="web", reason="reviewed",
                )
                db.audit(conn, "web", "message.reviewed", message_id, {"from": "user_review"})
                conn.commit()
                state = "done"
            elif state != "done":
                raise RuntimeError(
                    f"{message_id} is {state}; only user_review can be acknowledged"
                )
        finally:
            conn.close()
        return {"id": message_id, "state": "done", "acknowledged": True}

    def _read_answer(self, message_id: str, payload: dict) -> dict:
        """Mark a dedicated answer read: user_answer -> done (idempotent).

        No reply text is accepted or stored. Only an answer row can be marked
        read; a report review or queued work is refused with 409. Repeating the
        call on an already-read (done) answer is a no-op with no second audit.
        """
        conn = self._conn()
        try:
            row = conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
            if row is None:
                raise LookupError(f"message not found: {message_id}")
            state = row["state"]
            if state == "user_answer":
                inbox.set_state(
                    conn, message_id, "done", mailbox=Mailbox(self.settings.mail_dir),
                    actor="web", reason="answer read",
                )
                db.audit(
                    conn, "web", "message.answer_read", message_id,
                    {"from": "user_answer"},
                )
                conn.commit()
                return {
                    "id": message_id, "state": "done", "read": True, "acknowledged": True,
                }
            if state == "done" and message_is_answer(conn, row):
                return {
                    "id": message_id, "state": "done", "read": True, "acknowledged": True,
                }
            raise RuntimeError(
                f"{message_id} is not a dedicated answer (state {state})"
            )
        finally:
            conn.close()

    def _dismiss(self, message_id: str, payload: dict) -> dict:
        conn = self._conn()
        try:
            row = conn.execute("SELECT state FROM messages WHERE id = ?", (message_id,)).fetchone()
            if row is None:
                raise LookupError(f"message not found: {message_id}")
            if row["state"] not in {"needs_input", "dead", "failed"}:
                raise RuntimeError(f"{message_id} is {row['state']}; only needs_input/dead/failed can be dismissed")
            reason = payload.get("reason") or "dismissed"
            try:
                code = inbox.validate_cancel_code(payload.get("reason_code") or "answered")
            except ValueError as exc:
                raise RuntimeError(str(exc)) from exc
            inbox.set_state(
                conn, message_id, "cancelled", mailbox=Mailbox(self.settings.mail_dir),
                actor="web", reason=reason, code=code,
            )
            db.audit(conn, "web", "message.dismissed", message_id, {"reason": reason, "code": code})
            conn.commit()
        finally:
            conn.close()
        return {"id": message_id, "state": "cancelled"}

    def _tick(self) -> dict:
        """Run the queue once in the background, unless a daemon owns the lock."""
        org = self._org()
        probe = Supervisor(self.settings, org)
        try:
            with probe.lock() as acquired:
                if not acquired:
                    raise RuntimeError("a supervisor is running; it will pick up the queue")
        finally:
            probe.close()

        def run() -> None:
            supervisor = Supervisor(self.settings, org)
            try:
                with supervisor.lock() as acquired:
                    if acquired:
                        supervisor.run_once()
            finally:
                supervisor.close()

        threading.Thread(target=run, daemon=True, name="web-tick").start()
        return {"started": True}

    def _restart(self, payload: dict) -> dict:
        """Queue a supervisor restart; the daemon performs it between runs."""
        reason = str(payload.get("reason") or "web panel")
        path = restart_mod.request(self.settings, reason, by="web panel")
        conn = self._conn()
        try:
            db.audit(conn, "web", "supervisor.restart.requested", None, {"reason": reason})
        finally:
            conn.close()
        return {"requested": True, "path": str(path), "supervisor": restart_mod.describe(self.settings)}

    def _pause_run(self, run_id: str, payload: dict | None = None) -> dict:
        conn = self._conn()
        try:
            return pause.request(
                conn,
                run_id=run_id,
                reason=str((payload or {}).get("reason") or pause.PAUSE_REASON),
                actor="web",
            )
        finally:
            conn.close()

    def _resume_run(self, run_id: str, payload: dict | None = None) -> dict:
        conn = self._conn()
        try:
            return pause.resume(
                conn,
                self.settings,
                run_id=run_id,
                actor="web",
                reason=str((payload or {}).get("reason") or ""),
            )
        finally:
            conn.close()

    def _cancel_message(self, message_id: str, payload: dict | None = None) -> dict:
        """Cancel a queued (unstarted) message; reject claimed/running/terminal rows.

        Deferred messages stay ``state='queued'`` with a future ``not_before``,
        so they are cancellable here too; the pending defer is cleared. The read
        and transition share one BEGIN IMMEDIATE transaction, so a concurrent
        supervisor ``inbox.claim`` either wins (seen as ``claimed`` -> 409) or
        never sees the row (cancelled -> not claimable). Repeating the cancel on
        an already-cancelled message is idempotent.
        """
        reason = (
            " ".join(str((payload or {}).get("reason") or "cancelled from panel").split())[:500]
            or "cancelled from panel"
        )
        try:
            code = inbox.validate_cancel_code((payload or {}).get("reason_code") or "operator")
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc
        conn = self._conn()
        try:
            with db.transaction(conn):
                row = conn.execute(
                    "SELECT * FROM messages WHERE id = ?", (message_id,)
                ).fetchone()
                if row is None:
                    raise LookupError(f"message not found: {message_id}")
                detail = db.loads(row["cancel_detail"], {}) or {}
                if row["state"] == "cancelled":
                    latest = conn.execute(
                        "SELECT id FROM runs WHERE message_id = ?"
                        " ORDER BY COALESCE(started_at, '') DESC, id DESC LIMIT 1",
                        (message_id,),
                    ).fetchone()
                    return {
                        "id": message_id,
                        "state": "cancelled",
                        "already": True,
                        "cancel_reason": row["cancel_reason"],
                        "reason_code": detail.get("code"),
                        "recipient": row["recipient"],
                        "subject": row["subject"],
                        "run_id": latest["id"] if latest is not None else None,
                    }
                if row["state"] != "queued":
                    raise RuntimeError(
                        f"message {message_id} is {row['state']}, not queued"
                    )
                inbox.set_state(
                    conn,
                    message_id,
                    "cancelled",
                    mailbox=Mailbox(self.settings.mail_dir),
                    actor="web",
                    reason=reason,
                    code=code,
                    detail={"source": "panel", "route": "POST /api/messages/<id>/cancel"},
                )
                conn.execute(
                    "UPDATE messages SET not_before = NULL WHERE id = ?", (message_id,)
                )
                db.audit(
                    conn,
                    "web",
                    "message.queued_cancelled",
                    message_id,
                    {"reason": reason, "code": code, "state_before": "queued"},
                )
                return {
                    "id": message_id,
                    "state": "cancelled",
                    "already": False,
                    "cancel_reason": reason,
                    "reason_code": code,
                    "recipient": row["recipient"],
                    "subject": row["subject"],
                    "run_id": None,
                }
        finally:
            conn.close()

    def _annotate_run_pause(self, conn, run: dict, message_state: str | None = None) -> dict:
        """Additive paused/pausing fields for run payloads."""
        status = str(run.get("status") or "")
        message_id = run.get("message_id")
        if message_state is None and message_id:
            row = conn.execute(
                "SELECT state FROM messages WHERE id = ?", (message_id,)
            ).fetchone()
            message_state = row["state"] if row is not None else None
        pausing = False
        if status == "running" and message_id:
            intent = pause.requested_intent(conn, message_id)
            pausing = bool(
                intent is not None
                and (intent.get("run_id") in (None, run.get("id")))
            )
        paused = status == "paused"
        run["paused"] = paused
        run["pausing"] = pausing
        run["paused_at"] = run.get("paused_at")
        if message_state is not None:
            run["message_state"] = message_state
        run["resumable"] = bool(paused and message_state == "paused")
        return run

    def _cancel(self, run_id: str, payload: dict | None = None, *, caller=None) -> dict:
        conn = self._conn()
        try:
            row = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
            if row is None:
                raise LookupError(f"run not found: {run_id}")
            if caller is not None:
                msg = conn.execute(
                    "SELECT refs_json FROM messages WHERE id = ?", (row["message_id"],)
                ).fetchone()
                refs = db.loads(msg["refs_json"], {}) if msg is not None else {}
                if (refs.get("caller") or {}).get("id") != caller.id:
                    raise LookupError(f"run not found: {run_id}")
            if row["status"] != "running":
                raise RuntimeError(f"run is {row['status']}, not running")
            pid = row["pid"]
            if not pid:
                raise RuntimeError("no pid recorded for this run")
            try:
                runner.terminate_process(int(pid))
            except OSError as exc:
                raise RuntimeError(f"cannot signal pid {pid}: {exc}") from exc
            conn.execute(
                "UPDATE steering SET state = 'dropped' WHERE run_id = ? AND state IN ('pending', 'delivering')",
                (run_id,),
            )
            reason = str((payload or {}).get("reason") or "operator-api")
            try:
                code = inbox.validate_cancel_code((payload or {}).get("reason_code") or "operator")
            except ValueError as exc:
                raise RuntimeError(str(exc)) from exc
            inbox.set_state(
                conn, row["message_id"], "cancelled", mailbox=Mailbox(self.settings.mail_dir),
                actor="web", reason=reason, code=code,
            )
            db.audit(conn, "web", "run.cancelled", run_id, {"pid": int(pid), "reason": reason, "code": code})
            conn.commit()
            return {"id": run_id, "pid": int(pid), "state": "cancelling", "reason": reason}
        finally:
            conn.close()

    def _steer(self, run_id: str, payload: dict) -> dict:
        """Queue a mid-turn steering prompt for a running ACP session.

        The run thread claims the row and sends it as the next ``session/prompt``;
        ACP cancels the in-flight turn and processes the steer immediately.
        """
        text = str(payload.get("text") or "").strip()
        if not text:
            raise ValidationError("steer text is required")
        if not self.settings.get_bool("AGENTS_ACP_POOL", True):
            raise RuntimeError("steering needs the warm ACP pool (AGENTS_ACP_POOL=off)")
        conn = self._conn()
        try:
            row = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
            if row is None:
                raise LookupError(f"run not found: {run_id}")
            if row["status"] != "running":
                raise RuntimeError(f"run is {row['status']}, not running")
            if row["mode"] != "acp":
                raise RuntimeError("steering is only supported for acp runs")
            cursor = conn.execute(
                """
                INSERT INTO steering(run_id, message_id, actor, text, state, created_at)
                SELECT ?, ?, 'web', ?, 'pending', ?
                WHERE EXISTS (
                    SELECT 1 FROM runs WHERE id = ? AND status = 'running' AND mode = 'acp'
                )
                """,
                (run_id, row["message_id"], text[:8000], db.iso(), run_id),
            )
            if not cursor.rowcount:
                raise RuntimeError(f"run finished before the steer was queued: {run_id}")
            steer_id = cursor.lastrowid
            db.audit(conn, "web", "run.steer_requested", run_id, {"steer": steer_id})
            return {"id": steer_id, "run_id": run_id, "state": "pending"}
        finally:
            conn.close()


def serve(settings: Settings, org: Org, host: str = "127.0.0.1", port: int = 8787) -> int:
    # F19 service ingress shares this listener, so a non-loopback bind exposes it
    # to the LAN. The opt-in drop-in is an operator decision; warn, never rewrite it.
    if host not in ("127.0.0.1", "::1", "localhost"):
        print(
            f"web panel: WARNING binding {host}:{port} — the external service ingress "
            "is only contracted to be reachable on loopback (set web.host to 127.0.0.1)",
            file=sys.stderr,
        )
    bound = type("BoundHandler", (Handler,), {"settings": settings, "org": org})
    httpd = ThreadingHTTPServer((host, port), bound)
    httpd.daemon_threads = True
    token_note = " (token required for LAN peers)" if settings.get("AGENTS_WEB_TOKEN") else ""
    print(f"web panel: http://{host}:{port}/{token_note}", file=sys.stderr)
    peer_httpd = None
    if tailscale.enabled(settings):
        try:
            peer_httpd = tailscale.start_server(settings, org)
            print(
                f"peer transport: http://{peer_httpd.server_address[0]}:"
                f"{peer_httpd.server_address[1]}/api/peer/messages",
                file=sys.stderr,
            )
        except Exception as exc:  # a peer bind failure must not take down the panel
            print(f"peer transport: not started: {exc}", file=sys.stderr)
    settings.ensure_dirs()
    # Warm the default metrics windows before the first browser poll so a cold
    # panel does not wait on the events scan; the same coalesced refresh path
    # persists the payload for the next restart.
    warm_metrics_async(bound)
    lock_path = settings.runtime_dir / restart_mod.WEB_LOCK
    state_path = settings.runtime_dir / restart_mod.WEB_STATE
    lock_handle = lock_path.open("a+", encoding="utf-8")
    # Only the instance that wins the lock may own runtime/web.json. A probe or
    # sandboxed panel on another port used to overwrite the authoritative state
    # with a pid the supervisor cannot signal, silently no-opping web restarts.
    owns_state = True
    try:
        import fcntl

        try:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            owns_state = False
    except ImportError:  # pragma: no cover - non-POSIX: no lock to contest
        pass
    if not owns_state:
        print(
            f"web panel: {lock_path.name} is held by another instance; "
            f"serving on {host}:{port} without writing {state_path.name}",
            file=sys.stderr,
        )
    try:
        if owns_state:
            state_path.write_text(
                json.dumps(
                    {
                        "pid": os.getpid(),
                        "host": host,
                        "port": port,
                        "build": process_build(settings.home),
                        "started_at": db.iso(),
                    }
                ),
                encoding="utf-8",
            )
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if owns_state:
            try:
                if json.loads(state_path.read_text(encoding="utf-8")).get("pid") == os.getpid():
                    state_path.unlink()
            except (OSError, ValueError):
                pass
        if peer_httpd is not None:
            peer_httpd.shutdown()
            peer_httpd.server_close()
        httpd.server_close()
        lock_handle.close()
    return 0
