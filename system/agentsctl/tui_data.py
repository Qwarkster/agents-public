"""Read-only data adapter for the terminal TUI (T1).

Normalizes the existing read-only JSON surfaces into a small view model the
curses front end (T2) can render without touching the CLI, the control plane
or the network:

* ``agentsctl status|ls|waits|report status|runs|metrics|backlog --json``
  (started with ``python3 -m agentsctl.cli``; no new CLI verb)
* read-only web JSON at ``127.0.0.1:8787`` (``/api/queue``, ``/api/backlog``,
  ``/api/metrics``, ``/api/health``)

Every surface is optional. A missing binary, a refused web port, an empty
queue or a malformed JSON document is represented as a named state on the
``Snapshot`` instead of raising. Nothing here writes: no file, no DB row, no
subprocess with side effects.

Run with:  python3 -m unittest system.tests.test_tui_data -v
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

# ---------------------------------------------------------------------------
# states
# ---------------------------------------------------------------------------

OK = "ok"
CLI_UNAVAILABLE = "cli_unavailable"
WEB_UNAVAILABLE = "web_unavailable"
EMPTY = "empty"
MALFORMED = "malformed_json"

PANELS = ("queue", "agents", "runs", "status", "backlog")

DEFAULT_WEB_BASE = "http://127.0.0.1:8787"
DEFAULT_TIMEOUT = 20.0


class MalformedJson(ValueError):
    """A surface answered with bytes that are not JSON (or the wrong shape)."""


@dataclass(frozen=True)
class Cause:
    state: str
    detail: str = ""

    def as_dict(self) -> dict:
        return {"state": self.state, "detail": self.detail}


@dataclass
class Surface:
    """One panel's normalized data plus the state that produced it."""

    state: str
    detail: str = ""
    data: dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.state in (OK, EMPTY)

    def as_dict(self) -> dict:
        return {"state": self.state, "detail": self.detail, "data": self.data}


@dataclass
class Snapshot:
    """All panels in one read-only pass; never raises on surface failure."""

    panels: dict[str, Surface] = field(default_factory=dict)
    fetched_at: str = ""

    def get(self, name: str) -> Surface:
        return self.panels.get(name) or Surface(MALFORMED, "unknown panel")

    def degraded(self) -> list[Cause]:
        return [Cause(s.state, s.detail) for s in self.panels.values() if s.state not in (OK, EMPTY)]

    def as_dict(self) -> dict:
        return {
            "fetched_at": self.fetched_at,
            "panels": {name: surface.as_dict() for name, surface in self.panels.items()},
        }


# ---------------------------------------------------------------------------
# process / HTTP transports (injectable for tests)
# ---------------------------------------------------------------------------


@dataclass
class Result:
    """Outcome of one transport call before JSON decoding."""

    state: str  # OK, CLI_UNAVAILABLE, WEB_UNAVAILABLE
    stdout: str = ""
    detail: str = ""


def run_cli(
    args: list[str],
    *,
    home: str | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
) -> Result:
    """Run ``python3 -m agentsctl.cli ... --json`` read-only, decode nothing yet.

    The CLI itself is started as a module (``python3 -m agentsctl.cli``) so no
    new agentsctl verb is needed. A missing interpreter, a missing CLI or a
    timeout is ``cli_unavailable``; a non-zero exit with no stdout is too.
    """
    system_dir = str(Path(__file__).resolve().parents[1])
    base = [sys.executable, "-m", "agentsctl.cli"]
    if home:
        base += ["--home", str(home)]
    # metrics already defaults to JSON via --format json; appending --json would
    # make argparse reject the call, so only plain verbs get the flag.
    wants_json = "--json" not in args and "-m" not in args and not (
        args and args[0] == "metrics" and "--format" in args
    )
    full = [*base, *args, "--json"] if wants_json else [*base, *args]
    run_env = dict(os.environ if env is None else env)
    run_env["PYTHONPATH"] = system_dir + (os.pathsep + run_env["PYTHONPATH"] if run_env.get("PYTHONPATH") else "")
    try:
        completed = subprocess.run(
            full,
            capture_output=True,
            text=True,
            timeout=timeout,
            cwd=cwd or str(Path(__file__).resolve().parents[2]),
            env=run_env,
        )
    except FileNotFoundError as exc:
        return Result(CLI_UNAVAILABLE, detail=f"python/agentsctl not found: {exc}")
    except (OSError, subprocess.SubprocessError) as exc:
        return Result(CLI_UNAVAILABLE, detail=f"{type(exc).__name__}: {exc}")
    if completed.returncode != 0:
        err = (completed.stderr or "").strip().splitlines()
        tail = err[-1] if err else f"exit {completed.returncode}"
        return Result(CLI_UNAVAILABLE, stdout=completed.stdout, detail=tail[:300])
    return Result(OK, stdout=completed.stdout)


def fetch_web(base: str, path: str, *, timeout: float = 5.0) -> Result:
    """GET one read-only web JSON document; only GET is ever issued."""
    url = base.rstrip("/") + path
    try:
        request = urllib.request.Request(url, method="GET", headers={"Accept": "application/json"})
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - loopback JSON
            body = response.read().decode("utf-8", "replace")
    except (urllib.error.URLError, OSError, TimeoutError, ValueError) as exc:
        return Result(WEB_UNAVAILABLE, detail=f"{type(exc).__name__}: {exc}"[:300])
    return Result(OK, body)


# ---------------------------------------------------------------------------
# decoding + normalization
# ---------------------------------------------------------------------------


def decode_json(text: str) -> tuple[Any | None, str]:
    """Return (value, "") or (None, detail) for an empty or malformed answer."""
    if text is None or not text.strip():
        return None, "empty body"
    try:
        return json.loads(text), ""
    except (ValueError, TypeError) as exc:
        return None, f"{type(exc).__name__}: {exc}"[:200]


def _as_dict(value: Any, name: str) -> dict:
    if not isinstance(value, dict):
        raise MalformedJson(f"{name}: expected object, got {type(value).__name__}")
    return value


def _as_list(value: Any, name: str) -> list:
    if value is None:
        return []
    if not isinstance(value, list):
        raise MalformedJson(f"{name}: expected array, got {type(value).__name__}")
    return value


def _str(value: Any, default: str = "") -> str:
    if value is None:
        return default
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, default=str)
    return str(value)


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def normalize_queue(payload: Any, *, source: str = "web") -> Surface:
    """``/api/queue`` (or the status/agents view) -> queue rows per agent."""
    try:
        data = _as_dict(payload, "queue")
        agents = _as_list(data.get("agents"), "queue.agents")
        rows = []
        for raw in agents:
            agent = _as_dict(raw, "queue.agents[]")
            name = _str(agent.get("name"))
            if not name:
                raise MalformedJson("queue.agents[]: missing name")
            items = []
            for item in _as_list(agent.get("items"), "queue.agents[].items"):
                entry = _as_dict(item, "queue.agents[].items[]")
                items.append(
                    {
                        "id": _str(entry.get("id")),
                        "subject": _str(entry.get("subject")),
                        "state": _str(entry.get("state")),
                        "type": _str(entry.get("type")),
                        "project": _str(entry.get("project"), "-") or "-",
                        "priority": _int(entry.get("priority"), 1),
                        "created_at": _str(entry.get("created_at")),
                        "deferred": bool(entry.get("deferred")),
                        "deferred_until": _str(entry.get("deferred_until")) or None,
                    }
                )
            rows.append(
                {
                    "name": name,
                    "role": _str(agent.get("role"), "-") or "-",
                    "state": _str(agent.get("state"), "unknown") or "unknown",
                    "queued": _int(agent.get("queued")),
                    "running": _int(agent.get("running")),
                    "needs_input": _int(agent.get("needs_input")),
                    "user_review": _int(agent.get("user_review")),
                    "dead": _int(agent.get("dead")),
                    "items": items,
                }
            )
    except MalformedJson as exc:
        return Surface(MALFORMED, str(exc))
    surface = {"source": source, "capacity": data.get("capacity"), "agents": rows}
    if not rows:
        return Surface(EMPTY, "no agents in queue snapshot", surface)
    has_work = any(r["queued"] or r["running"] or r["needs_input"] or r["user_review"] or r["dead"] for r in rows)
    if not has_work and not any(r["items"] for r in rows):
        return Surface(EMPTY, "queues are empty", surface)
    return Surface(OK, "", surface)


def normalize_agents(payload: Any) -> Surface:
    """``status --json`` agents array -> one row per agent."""
    try:
        data = _as_dict(payload, "status")
        agents = data.get("agents")
        if not isinstance(agents, list):
            raise MalformedJson("status.agents: expected array")
        rows = []
        for raw in agents:
            if isinstance(raw, list):
                cells = [_str(cell) for cell in raw]
                while len(cells) < 8:
                    cells.append("0")
                name, role, state, queued, running, needs, dead = cells[:7]
                rows.append(
                    {
                        "name": name,
                        "role": role,
                        "state": state or "unknown",
                        "queued": _int(queued),
                        "running": _int(running),
                        "needs_input": _int(needs),
                        "dead": _int(dead),
                    }
                )
            elif isinstance(raw, dict):
                name = _str(raw.get("name"))
                if not name:
                    raise MalformedJson("status.agents[]: missing name")
                rows.append(
                    {
                        "name": name,
                        "role": _str(raw.get("role"), "-") or "-",
                        "state": _str(raw.get("state"), "unknown") or "unknown",
                        "queued": _int(raw.get("queued")),
                        "running": _int(raw.get("running")),
                        "needs_input": _int(raw.get("needs_input")),
                        "dead": _int(raw.get("dead")),
                    }
                )
            else:
                raise MalformedJson("status.agents[]: expected array or object")
        counts = data.get("agent_message_counts") if isinstance(data.get("agent_message_counts"), dict) else {}
    except MalformedJson as exc:
        return Surface(MALFORMED, str(exc))
    surface = {"agents": rows, "message_counts": counts if isinstance(counts, dict) else {}}
    if not rows:
        return Surface(EMPTY, "no agents registered", surface)
    return Surface(OK, "", surface)


def normalize_runs(payload: Any) -> Surface:
    """``runs --json`` array -> recent run rows (newest first as given)."""
    try:
        rows_raw = _as_list(payload, "runs")
        rows = []
        for raw in rows_raw:
            run = _as_dict(raw, "runs[]")
            run_id = _str(run.get("id"))
            if not run_id:
                raise MalformedJson("runs[]: missing id")
            error = _str(run.get("error"))
            rows.append(
                {
                    "id": run_id,
                    "agent": _str(run.get("agent"), "-") or "-",
                    "status": _str(run.get("status"), "unknown") or "unknown",
                    "exit_code": run.get("exit_code"),
                    "stop_cause": _str(run.get("stop_cause")) or None,
                    "error_class": _str(run.get("error_class"), "unknown") or "unknown",
                    "error": error if len(error) <= 200 else error[:199] + "…",
                    "started_at": _str(run.get("started_at")),
                }
            )
    except MalformedJson as exc:
        return Surface(MALFORMED, str(exc))
    surface = {"runs": rows}
    if not rows:
        return Surface(EMPTY, "no runs recorded", surface)
    return Surface(OK, "", surface)


def normalize_status(payload: Any) -> Surface:
    """``status --json`` totals -> header counters for the Status panel."""
    try:
        data = _as_dict(payload, "status")
        message_counts = data.get("message_counts")
        if message_counts is None:
            message_counts = {}
        if not isinstance(message_counts, dict):
            raise MalformedJson("status.message_counts: expected object")
        today = data.get("today") if isinstance(data.get("today"), dict) else {}
        runs = data.get("runs") if isinstance(data.get("runs"), list) else []
        location = data.get("location") if isinstance(data.get("location"), dict) else {}
        deviations = data.get("deviations") if isinstance(data.get("deviations"), dict) else {}
        schedules = data.get("schedules") if isinstance(data.get("schedules"), list) else []
        stale_branches = data.get("stale_branches") if isinstance(data.get("stale_branches"), dict) else {}
        surface = {
            "message_counts": {k: _int(v) for k, v in message_counts.items()},
            "today": {
                "input_tokens": _int(today.get("input_tokens")),
                "output_tokens": _int(today.get("output_tokens")),
            },
            "runs": [
                {
                    "id": _str(r.get("id")),
                    "agent": _str(r.get("agent"), "-") or "-",
                    "status": _str(r.get("status"), "unknown") or "unknown",
                    "exit_code": r.get("exit_code"),
                    "tokens": _str(r.get("tokens"), "0/0") or "0/0",
                    "started_at": _str(r.get("started_at")),
                }
                for r in runs
                if isinstance(r, dict)
            ],
            "location": {
                "name": _str(location.get("name"), "-") or "-",
                "open": bool(location.get("open")),
                "parked": _int(location.get("parked")),
            },
            "deviations": {
                "open": _int(deviations.get("open")),
                "review_owed": _int(deviations.get("review_owed")),
                "fix_pending": _int(deviations.get("fix_pending")),
                "flag": bool(deviations.get("flag")),
            },
            "schedules": len(schedules),
            "stale_branches": stale_branches,
            "stale_loopback": _as_list(data.get("stale_loopback"), "status.stale_loopback"),
            "gated": _as_list(data.get("gated"), "status.gated"),
            "deferred_count": _int(data.get("deferred_count")),
        }
    except MalformedJson as exc:
        return Surface(MALFORMED, str(exc))
    if not surface["message_counts"] and not surface["runs"] and not surface["schedules"]:
        return Surface(EMPTY, "no status counters yet", surface)
    return Surface(OK, "", surface)


def normalize_backlog(payload: Any) -> Surface:
    """``backlog --json`` or ``/api/backlog`` -> counts + items."""
    try:
        data = _as_dict(payload, "backlog")
        counts_raw = data.get("counts")
        if counts_raw is None:
            counts_raw = {}
        if not isinstance(counts_raw, dict):
            raise MalformedJson("backlog.counts: expected object")
        raw_items = data.get("items")
        if raw_items is None:
            raw_items = data.get("rows")
        items = []
        for raw in _as_list(raw_items, "backlog.items"):
            item = _as_dict(raw, "backlog.items[]")
            item_id = _str(item.get("id"))
            if not item_id:
                raise MalformedJson("backlog.items[]: missing id")
            items.append(
                {
                    "id": item_id,
                    "area": _str(item.get("area"), "-") or "-",
                    "item": _str(item.get("item")),
                    "size": _str(item.get("size"), "-") or "-",
                    "state": _str(item.get("state") or item.get("status") or "?", "?") or "?",
                    "notes": _str(item.get("notes")),
                }
            )
        next_ready = data.get("next_ready") if isinstance(data.get("next_ready"), dict) else None
    except MalformedJson as exc:
        return Surface(MALFORMED, str(exc))
    surface = {
        "path": _str(data.get("path")) or _str(data.get("file")),
        "counts": {k: _int(v) for k, v in counts_raw.items()},
        "items": items,
        "next_ready": _str((next_ready or {}).get("id")) or None,
        "error": _str(data.get("error")) or None,
    }
    if surface["error"] and not items:
        return Surface(MALFORMED, surface["error"], surface)
    if not items and not surface["counts"]:
        return Surface(EMPTY, "backlog is empty", surface)
    return Surface(OK, "", surface)


def normalize_metrics(payload: Any) -> Surface:
    """``metrics --format json`` or ``/api/metrics`` -> the Status/header numbers."""
    try:
        data = _as_dict(payload, "metrics")
        if not data:
            return Surface(EMPTY, "no metrics yet")
        tokens = data.get("tokens") if isinstance(data.get("tokens"), dict) else {}
        cost = data.get("cost") if isinstance(data.get("cost"), dict) else {}
        runs = data.get("runs") if isinstance(data.get("runs"), dict) else {}
        failures = data.get("failures") if isinstance(data.get("failures"), dict) else {}
        by_status = runs.get("by_status") if isinstance(runs.get("by_status"), dict) else {}
        by_class = failures.get("by_class") if isinstance(failures.get("by_class"), dict) else {}
        surface = {
            "generated_at": _str(data.get("generated_at")),
            "window_days": _int(data.get("window_days"), 7),
            "queued": _int(data.get("queued")),
            "running": _int(data.get("running")),
            "runs_total": _int(runs.get("total")),
            "runs_completed": _int(by_status.get("completed")),
            "runs_failed": _int(by_status.get("failed")),
            "failures_total": _int(failures.get("total")),
            "failures_by_class": {k: _int(v) for k, v in by_class.items() if _int(v)},
            "tokens_in": _int(tokens.get("input")),
            "tokens_out": _int(tokens.get("output")),
            "est_usd": cost.get("est_usd"),
        }
    except MalformedJson as exc:
        return Surface(MALFORMED, str(exc))
    return Surface(OK, "", surface)


def normalize_health(payload: Any) -> Surface:
    """``/api/health`` -> ok/ts/build chips; used by the Status panel."""
    try:
        data = _as_dict(payload, "health")
        ok = data.get("ok")
        if not isinstance(ok, bool):
            raise MalformedJson("health.ok: expected boolean")
        surface = {
            "ok": ok,
            "ts": _str(data.get("ts")),
            "build": _str(data.get("build")) or _str(data.get("process_build")),
            "stale": bool(data.get("stale")),
        }
    except MalformedJson as exc:
        return Surface(MALFORMED, str(exc))
    return Surface(OK, "", surface)


def _decode_result(result: Result, name: str, normalizer: Callable[[Any], Surface]) -> Surface:
    if not isinstance(result, Result):
        return Surface(MALFORMED, f"{name}: transport returned {type(result).__name__}")
    if result.state != OK:
        return Surface(result.state, result.detail)
    value, detail = decode_json(result.stdout)
    if detail:
        return Surface(MALFORMED, f"{name}: {detail}")
    try:
        return normalizer(value)
    except Exception as exc:  # noqa: BLE001 - a normalizer bug must not crash the TUI
        return Surface(MALFORMED, f"{name}: {type(exc).__name__}: {exc}"[:200])


# ---------------------------------------------------------------------------
# snapshot: one read-only pass over all surfaces
# ---------------------------------------------------------------------------


def _now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Collector:
    """Fetch each panel from its cheapest read-only surface.

    Queue/Agents/Status prefer the web JSON (one GET each) and fall back to
    ``agentsctl status --json --no-prs`` / ``agentsctl ls --json`` when the web
    port is unavailable. Runs and Backlog read the CLI; Status also reads
    ``metrics --format json``. No surface writes and none raises.
    """

    def __init__(
        self,
        *,
        home: str | None = None,
        web_base: str | None = None,
        cli_runner: Callable[..., Result] = run_cli,
        web_fetcher: Callable[..., Result] = fetch_web,
        timeout: float = DEFAULT_TIMEOUT,
        web_timeout: float = 5.0,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
    ) -> None:
        self.home = home
        self.web_base = web_base if web_base is not None else os.environ.get("AGENTS_TUI_WEB_BASE", DEFAULT_WEB_BASE)
        self.cli_runner = cli_runner
        self.web_fetcher = web_fetcher
        self.timeout = timeout
        self.web_timeout = web_timeout
        self.cwd = cwd
        self.env = env
        if web_fetcher is fetch_web and web_base is None:
            # Only the real HTTP transport must hit the loopback port through the
            # sandbox proxy; injected fetchers are in-memory and untouched.
            self.env = dict(self.env or os.environ)
            loopback = self.web_base.split("://", 1)[-1].split("/", 1)[0]
            no_proxy = self.env.get("NO_PROXY") or self.env.get("no_proxy") or ""
            entries = [item.strip() for item in no_proxy.split(",") if item.strip()]
            for entry in ("127.0.0.1", "localhost", loopback):
                if entry and entry not in entries:
                    entries.append(entry)
            self.env["NO_PROXY"] = self.env["no_proxy"] = ",".join(entries)
            self.env.pop("HTTP_PROXY", None)
            self.env.pop("HTTPS_PROXY", None)
            self.env.pop("http_proxy", None)
            self.env.pop("https_proxy", None)

    def _cli(self, args: list[str]) -> Result:
        try:
            return self.cli_runner(args, home=self.home, timeout=self.timeout, cwd=self.cwd, env=self.env)
        except Exception as exc:  # noqa: BLE001 - a transport must never crash the TUI
            return Result(CLI_UNAVAILABLE, detail=f"{type(exc).__name__}: {exc}"[:300])

    def _web(self, path: str) -> Result:
        try:
            return self.web_fetcher(self.web_base, path, timeout=self.web_timeout)
        except Exception as exc:  # noqa: BLE001
            return Result(WEB_UNAVAILABLE, detail=f"{type(exc).__name__}: {exc}"[:300])

    def _cli_surface(self, args: list[str], name: str, normalizer: Callable[[Any], Surface]) -> Surface:
        return _decode_result(self._cli(args), name, normalizer)

    def _web_surface(self, path: str, name: str, normalizer: Callable[[Any], Surface]) -> Surface:
        return _decode_result(self._web(path), name, normalizer)

    def queue(self) -> Surface:
        surface = self._web_surface("/api/queue?limit=50", "queue", normalize_queue)
        if surface.state in (WEB_UNAVAILABLE, MALFORMED):
            status = self._cli_surface(["status", "--no-prs"], "status", lambda v: normalize_queue_from_status(v))
            if status.ok or status.state == EMPTY:
                return status
            return Surface(surface.state, surface.detail or status.detail)
        return surface

    def agents(self) -> Surface:
        surface = self._cli_surface(["status", "--no-prs"], "status", normalize_agents)
        return surface

    def runs(self) -> Surface:
        return self._cli_surface(["runs", "--limit", "50"], "runs", normalize_runs)

    def status(self) -> Surface:
        surface = self._cli_surface(["status", "--no-prs"], "status", normalize_status)
        if surface.state == MALFORMED or surface.state == EMPTY or not surface.ok:
            return surface
        metrics = self._cli_surface(["metrics", "--format", "json"], "metrics", normalize_metrics)
        surface.data["metrics"] = metrics.data if metrics.ok else {}
        surface.data["metrics_state"] = metrics.state
        return surface

    def backlog(self) -> Surface:
        return self._cli_surface(["backlog"], "backlog", normalize_backlog)

    def snapshot(self) -> Snapshot:
        return Snapshot(
            panels={
                "queue": self.queue(),
                "agents": self.agents(),
                "runs": self.runs(),
                "status": self.status(),
                "backlog": self.backlog(),
            },
            fetched_at=_now(),
        )


def normalize_queue_from_status(payload: Any) -> Surface:
    """Build the queue view from ``status --json`` when the web port is down."""
    try:
        data = _as_dict(payload, "status")
        raw_agents = data.get("agents")
        if not isinstance(raw_agents, list):
            raise MalformedJson("status.agents: expected array")
        rows = []
        for raw in raw_agents:
            if not isinstance(raw, list) or len(raw) < 8:
                raise MalformedJson("status.agents[]: expected 8 cells")
            cells = [_str(cell) for cell in raw]
            rows.append(
                {
                    "name": cells[0],
                    "role": cells[1],
                    "state": cells[2] or "unknown",
                    "queued": _int(cells[3]),
                    "running": _int(cells[4]),
                    "needs_input": _int(cells[5]),
                    "dead": _int(cells[6]),
                    "user_review": 0,
                    "items": [],
                }
            )
    except MalformedJson as exc:
        return Surface(MALFORMED, str(exc))
    surface = {"source": "cli-status", "capacity": None, "agents": rows}
    if not rows:
        return Surface(EMPTY, "no agents in status snapshot", surface)
    if not any(r["queued"] or r["running"] or r["needs_input"] or r["dead"] for r in rows):
        return Surface(EMPTY, "queues are empty", surface)
    return Surface(OK, "", surface)


def collect(
    *,
    home: str | None = None,
    web_base: str | None = None,
    cli_runner: Callable[..., Result] = run_cli,
    web_fetcher: Callable[..., Result] = fetch_web,
    timeout: float = DEFAULT_TIMEOUT,
    web_timeout: float = 5.0,
) -> Snapshot:
    """One read-only pass over every panel; never raises."""
    collector = Collector(
        home=home,
        web_base=web_base,
        cli_runner=cli_runner,
        web_fetcher=web_fetcher,
        timeout=timeout,
        web_timeout=web_timeout,
    )
    return collector.snapshot()


def state_label(state: str) -> str:
    """Human label for a panel state, used by the TUI and the help overlay."""
    return {
        OK: "ok",
        EMPTY: "empty",
        CLI_UNAVAILABLE: "cli unavailable",
        WEB_UNAVAILABLE: "web unavailable",
        MALFORMED: "malformed json",
    }.get(state, state)
