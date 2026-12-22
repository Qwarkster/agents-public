"""Configurable log sources for the supervisor panel.

One follower thread per source, each with its own bounded ring buffer and state
machine, so an unreachable source only ever shows its own ``error``. Sources come
from ``system/config/log-sources.json`` and are added or re-pointed by config
alone; the registry rescans that file on every request and restarts only the
sources whose spec changed.

The accepted config shape is the canonical ``sources[]`` contract in
``docs/log-sources.md``: ``name``/``endpoint``/``transport``/``auth{token_ref,header,
scheme}``/``scrollback_lines``/``latency_budget_ms``/``fallback``. The #578 names
(``id``/``url``/``transport: pull``/``auth{type,token_env}``/``backlog_lines``) are
reader aliases and are still emitted for older panel clients.

Transports: ``sse`` (live event stream, the default), ``http-tail`` (one-shot
scrollback polling), ``pull`` (alias for ``sse``), ``file`` (local filesystem tail,
read-only) and ``push`` (bounded ingest queue for an office-side shipper). Upstream
files are opened ``rb`` and sought forward, never written, truncated or renamed.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from dataclasses import dataclass
from pathlib import Path

DEFAULTS = {
    "transport": "sse",
    "format": "text",
    "site": "home",
    "poll_ms": 1000,
    "timeout_ms": 4000,
    "scrollback_lines": 200,
    "max_lines": 5000,
    "latency_budget_ms": 2000,
    "backoff_ms": [500, 1000, 2000, 5000],
    "ingest_queue_lines": 10000,
    "ingest_max_batch": 1000,
}
SEQ_LIMIT = 500
MAX_SCROLLBACK_LINES = 5000
# Log sources are direct endpoints (office LAN). A caller's HTTP proxy env must not
# be consulted: it turns local/office fetches into 502s and is not the panel's proxy.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
TRANSPORTS = ("sse", "http-tail", "pull", "file", "push")
REMOTE_TRANSPORTS = ("sse", "http-tail", "pull")
STATES = ("connecting", "ok", "error", "paused")

CONNECTING, OK, ERROR, PAUSED = STATES


class LogError(Exception):
    """Base for API-visible log errors; ``status`` maps to the HTTP code."""

    status = 400


class UnknownSource(LookupError, LogError):
    status = 404


class NotPushSource(LogError):
    status = 409


class BatchTooLarge(LogError):
    status = 413


class ConfigError(LogError):
    status = 500


def config_path(home: Path) -> Path:
    return Path(home) / "system" / "config" / "log-sources.json"


def _int(value, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _transport(value) -> str:
    """Canonical transport; #578's ``pull`` means "stream the endpoint" (``sse``)."""
    transport = str(value or "").lower()
    return "sse" if transport == "pull" else transport


def _with_param(url: str, **params) -> str:
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}{urllib.parse.urlencode(params)}"


def _default_fallback(endpoint: str, name: str) -> dict:
    """``…/api/logs/stream?source=x`` → ``…/api/logs/tail?source=x``."""
    parts = urllib.parse.urlsplit(endpoint)
    path = parts.path
    if path.endswith("/stream"):
        path = f"{path[: -len('/stream')]}/tail"
    query = urllib.parse.parse_qs(parts.query, keep_blank_values=True)
    query.setdefault("source", [name])
    return {
        "transport": "http-tail",
        "endpoint": urllib.parse.urlunsplit(
            (parts.scheme, parts.netloc, path, urllib.parse.urlencode(query, doseq=True), "")
        ),
    }


def normalize(spec: dict) -> dict:
    """Validate one source spec against the canonical ``sources[]`` contract.

    Canonical keys win over their #578 aliases; bad specs raise ``ConfigError``.
    """
    if not isinstance(spec, dict):
        raise ConfigError("source entry must be an object")
    name = str(spec.get("name") or spec.get("id") or "").strip()
    if not name or not ID_RE.fullmatch(name):
        raise ConfigError(f"invalid source name {name!r}")
    out = {**DEFAULTS, **{k: v for k, v in spec.items() if v is not None}}
    out["name"] = name
    out["id"] = name  # additive alias: the panel and #578 clients address sources by id
    out["label"] = str(out.get("label") or name)
    out["site"] = str(out.get("site") or DEFAULTS["site"])
    out["scope"] = str(out.get("scope") or "").strip().lower()
    out["transport"] = _transport(out.get("transport"))
    if out["transport"] not in TRANSPORTS:
        raise ConfigError(f"{name}: unknown transport {out['transport']!r}")
    out["format"] = str(out.get("format") or DEFAULTS["format"]).lower()
    if out["format"] not in ("text", "jsonl"):
        raise ConfigError(f"{name}: unknown format {out['format']!r}")
    endpoint = str(spec.get("endpoint") or spec.get("url") or "")
    if out["transport"] in REMOTE_TRANSPORTS:
        if not endpoint.startswith(("http://", "https://")):
            raise ConfigError(f"{name}: {out['transport']} source needs an http(s) endpoint")
    if endpoint:
        out["endpoint"] = endpoint
        out["url"] = endpoint  # additive alias
    if out["transport"] == "file":
        if not str(out.get("path") or ""):
            raise ConfigError(f"{name}: file source needs a path")
        out["path"] = str(out["path"])
    auth = out.get("auth") or {}
    if not isinstance(auth, dict):
        raise ConfigError(f"{name}: auth must be an object")
    scheme = str(auth.get("scheme") or "").lower()
    if scheme not in ("header", "bearer"):
        # #578's auth.type: bearer is an alias for scheme: bearer.
        scheme = "bearer" if str(auth.get("type") or "").lower() == "bearer" else "header"
    token_ref = str(auth.get("token_ref") or auth.get("token_env") or "")
    header = str(auth.get("header") or "")
    if not header:
        header = "Authorization" if scheme == "bearer" else "X-Agents-Token"
    out["auth"] = {"token_ref": token_ref, "header": header, "scheme": scheme}
    out["token_env"] = token_ref  # additive alias
    out["token_header"] = header
    out["poll_ms"] = max(20, _int(out.get("poll_ms"), DEFAULTS["poll_ms"]))
    out["timeout_ms"] = max(100, _int(out.get("timeout_ms"), DEFAULTS["timeout_ms"]))
    out["max_lines"] = max(1, _int(out.get("max_lines"), DEFAULTS["max_lines"]))
    scrollback = _int(spec.get("scrollback_lines", spec.get("backlog_lines")),
                      DEFAULTS["scrollback_lines"])
    out["scrollback_lines"] = max(0, min(scrollback, out["max_lines"], MAX_SCROLLBACK_LINES))
    out["backlog_lines"] = out["scrollback_lines"]  # additive alias
    out["latency_budget_ms"] = max(0, _int(out.get("latency_budget_ms"),
                                           DEFAULTS["latency_budget_ms"]))
    fallback = spec.get("fallback")
    if isinstance(fallback, dict) and str(fallback.get("endpoint") or ""):
        out["fallback"] = {
            "transport": str(fallback.get("transport") or "http-tail"),
            "endpoint": str(fallback["endpoint"]),
        }
    elif endpoint:
        out["fallback"] = _default_fallback(endpoint, name)
    else:
        out["fallback"] = None
    backoff = out.get("backoff_ms")
    if not isinstance(backoff, list) or not backoff:
        backoff = DEFAULTS["backoff_ms"]
    out["backoff_ms"] = [max(50, _int(item, 500)) for item in backoff]
    out["ingest_queue_lines"] = max(1, _int(out.get("ingest_queue_lines"), DEFAULTS["ingest_queue_lines"]))
    out["ingest_max_batch"] = max(1, _int(out.get("ingest_max_batch"), DEFAULTS["ingest_max_batch"]))
    return out


def reading_site() -> str:
    """Site this checkout reads as: ``AGENTS_SITE``, then ``AGENTS_LOCATION``."""
    return (os.environ.get("AGENTS_SITE") or os.environ.get("AGENTS_LOCATION")
            or DEFAULTS["site"]).strip().lower()


def _load_entries(home: Path) -> list[dict]:
    """Every normalized spec in the config file; absent/legacy file means none."""
    path = config_path(home)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc
    if not isinstance(raw, dict) or raw.get("sources") is None:
        return []
    entries = raw.get("sources")
    if not isinstance(entries, list):
        raise ConfigError("sources must be a list")
    specs, seen = [], set()
    for entry in entries:
        spec = normalize(entry)
        if spec["id"] in seen:
            raise ConfigError(f"duplicate source id {spec['id']!r}")
        seen.add(spec["id"])
        specs.append(spec)
    return specs


def _owned_here(spec: dict, reader: str) -> bool:
    """A ``"scope": "site"`` entry is served only at its owning ``site``."""
    return spec["scope"] != "site" or spec["site"].strip().lower() == reader


def load_sources(home: Path, site: str | None = None) -> list[dict]:
    """Sources this reader serves; absent/legacy file means an empty panel.

    Entries marked ``"scope": "site"`` are returned only to the reader at the
    owning ``site``; every other reader keeps them out of the follower table, so
    no source or follower thread exists, it never probes, retries or reports an
    error, and the rest of the file still loads. Those entries stay visible as
    display-only placeholders (``load_scoped_elsewhere``) so the panel can say
    why the source is unreadable here instead of showing an empty list.
    """
    reader = (reading_site() if site is None else site).strip().lower()
    return [spec for spec in _load_entries(home) if _owned_here(spec, reader)]


def load_scoped_elsewhere(home: Path, site: str | None = None) -> list[dict]:
    """``"scope": "site"`` entries owned by a site other than this reader."""
    reader = (reading_site() if site is None else site).strip().lower()
    return [spec for spec in _load_entries(home) if not _owned_here(spec, reader)]


def scoped_placeholder(spec: dict) -> dict:
    """Display-only ``sources[]`` row for a source that lives at another site.

    ``state: "error"`` is what this reader honestly sees (it cannot read the
    source); ``available_at`` names the owning site so the panel can explain
    itself. Nothing is probed: there is no ``Source`` and no follower thread.
    """
    owner = spec["site"]
    return {
        "name": spec["id"],
        "id": spec["id"],
        "label": spec["label"],
        "site": owner,
        "scope": "site",
        "transport": spec["transport"],
        "endpoint": spec.get("endpoint") or "",
        "auth": dict(spec["auth"]),
        "scrollback_lines": spec["scrollback_lines"],
        "latency_budget_ms": spec["latency_budget_ms"],
        "fallback": spec["fallback"],
        "state": ERROR,
        "error": f"only available at site {owner}",
        "paused": False,
        "drops": 0,
        "backlog_lines": spec["scrollback_lines"],
        "last_line_at": None,
        "last_line_age_s": None,
        "last_line": None,
        "available_at": owner,
        "remote": True,
    }


@dataclass(frozen=True)
class Line:
    seq: int
    ts: float
    text: str

    def to_dict(self) -> dict:
        return {"seq": self.seq, "ts": self.ts, "text": self.text}


class RingBuffer:
    """Bounded per-source buffer with monotonic ``seq`` and a drop counter."""

    def __init__(self, max_lines: int):
        self.max_lines = max(1, int(max_lines))
        self._lines: deque[Line] = deque(maxlen=self.max_lines)
        self._lock = threading.Lock()
        self._seq = 0
        self.drops = 0

    @property
    def last_seq(self) -> int:
        with self._lock:
            return self._seq

    def append(self, text: str, ts: float | None = None) -> Line:
        with self._lock:
            if len(self._lines) == self.max_lines:
                self.drops += 1
            self._seq += 1
            line = Line(self._seq, time.time() if ts is None else float(ts), str(text))
            self._lines.append(line)
            return line

    def last(self, n: int) -> list[Line]:
        with self._lock:
            if n <= 0:
                return []
            return list(self._lines)[-n:]

    def since(self, cursor: int, limit: int = SEQ_LIMIT) -> tuple[list[Line], bool]:
        """Lines with ``seq > cursor``; truncated when the buffer no longer reaches cursor."""
        with self._lock:
            if not self._lines:
                return [], False
            first = self._lines[0].seq
            truncated = cursor + 1 < first
            lines = [line for line in self._lines if line.seq > cursor][: max(1, limit)]
            return lines, truncated


class Source:
    """One configured log source: follower thread, buffer and state machine."""

    def __init__(self, spec: dict, home: Path, *, sleep=time.sleep):
        self.spec = normalize(spec)
        self.home = Path(home)
        self.sleep = sleep
        self.id = self.spec["name"]
        self.label = self.spec["label"]
        self.site = self.spec["site"]
        self.transport = self.spec["transport"]
        self.format = self.spec["format"]
        self.buffer = RingBuffer(self.spec["max_lines"])
        self.backlog_lines = self.spec["scrollback_lines"]
        self._state = CONNECTING
        self._error = ""
        self._paused = False
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._ingest: deque[str] = deque()
        self._ingest_drops = 0
        self._file_path = self._resolve(self.spec.get("path") or "")
        self._file_offset = 0
        self._pending = ""
        self._last_offset = 0
        self._sse_started = False
        self._last_texts: deque[str] = deque(maxlen=50)
        self._last_seq = 0
        self._failures = 0

    def _resolve(self, path: str) -> Path:
        candidate = Path(path)
        return candidate if candidate.is_absolute() else (self.home / candidate)

    # -- lifecycle -------------------------------------------------------
    def start(self) -> None:
        if self.transport == "push":
            self._set_state(OK)
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run, name=f"log-source-{self.id}", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout)

    # -- state -----------------------------------------------------------
    @property
    def state(self) -> str:
        with self._lock:
            return self._state

    @property
    def error(self) -> str:
        with self._lock:
            return self._error

    @property
    def paused(self) -> bool:
        with self._lock:
            return self._paused

    @property
    def drops(self) -> int:
        with self._lock:
            return self.buffer.drops + self._ingest_drops

    def _set_state(self, state: str, error: str = "") -> None:
        with self._lock:
            self._state = state
            self._error = error

    def set_paused(self, paused: bool) -> dict:
        with self._lock:
            self._paused = bool(paused)
        if paused:
            self._set_state(PAUSED)
        else:
            self._set_state(CONNECTING)
            self._wake.set()
            if self.transport == "push":
                self._set_state(OK)
        return self.public()

    def public(self) -> dict:
        """Canonical ``sources[]`` row plus the additive ``id``/``label`` aliases.

        ``last_line_at``/``last_line_age_s`` make staleness observable: a source
        can be ``ok`` (stream open) while the producer logs in bursts, so "no new
        line for a while" is data, not a panel failure.
        """
        recent = self.buffer.last(1)
        last = recent[0] if recent else None
        return {
            "name": self.id,
            "id": self.id,
            "label": self.label,
            "site": self.site,
            "transport": self.transport,
            "endpoint": self.spec.get("endpoint") or "",
            "auth": dict(self.spec["auth"]),
            "scrollback_lines": self.backlog_lines,
            "latency_budget_ms": self.spec["latency_budget_ms"],
            "fallback": self.spec["fallback"],
            "state": self.state,
            "error": self.error,
            "paused": self.paused,
            "drops": self.drops,
            "backlog_lines": self.backlog_lines,
            "last_line_at": (
                time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(last.ts)) if last else None
            ),
            "last_line_age_s": (
                round(max(0.0, time.time() - last.ts), 3) if last else None
            ),
            "last_line": last.text if last else None,
        }

    def snapshot(self, cursor: int | None, limit: int | None) -> dict:
        """``GET /api/logs/<id>`` body; cursor absent means the last backlog_lines."""
        if cursor is None:
            lines = self.buffer.last(limit if limit is not None else self.backlog_lines)
            truncated = False
        else:
            lines, truncated = self.buffer.since(cursor, limit or SEQ_LIMIT)
            # A cursor at or below the buffer start means we cannot prove continuity.
            truncated = truncated or (cursor < 0)
        return {
            "id": self.id,
            "lines": [line.to_dict() for line in lines],
            "cursor": lines[-1].seq if lines else (cursor or 0),
            "truncated": bool(truncated),
            "state": self.state,
            "error": self.error,
            "paused": self.paused,
            "drops": self.drops,
        }

    # -- push ingest -----------------------------------------------------
    def ingest(self, lines: list[str]) -> dict:
        if self.transport != "push":
            raise NotPushSource(f"{self.id} is not a push source")
        if len(lines) > self.spec["ingest_max_batch"]:
            raise BatchTooLarge(
                f"batch of {len(lines)} exceeds ingest_max_batch={self.spec['ingest_max_batch']}"
            )
        with self._lock:
            capacity = max(0, self.spec["ingest_queue_lines"] - len(self._ingest))
            accepted = min(len(lines), capacity)
            self._ingest.extend(lines[:accepted])
            dropped = len(lines) - accepted
            self._ingest_drops += dropped
        self._wake.set()
        return {"accepted": accepted, "dropped": dropped}

    # -- follower thread -------------------------------------------------
    def _run(self) -> None:
        while not self._stop.is_set():
            if self._paused:
                self._set_state(PAUSED)
                self._stop.wait(0.2)
                continue
            try:
                if self.transport == "push":
                    self._pump_ingest()
                elif self.transport == "file":
                    self._poll_file()
                elif self.transport == "sse":
                    self._poll_sse()
                elif self.transport == "http-tail":
                    self._poll_http_tail()
                self._failures = 0
                self._set_state(OK)
            except Exception as exc:  # per-source isolation, never fatal
                delay = self.spec["backoff_ms"][min(self._failures, len(self.spec["backoff_ms"]) - 1)]
                self._failures += 1
                self._set_state(ERROR, f"{type(exc).__name__}: {exc}")
                self._stop.wait(delay / 1000.0)
                continue
            delay_ms = 50 if self.transport in ("push", "sse") else self.spec["poll_ms"]
            self._stop.wait(delay_ms / 1000.0)

    def _append(self, text: str, ts: float | None = None) -> None:
        self.buffer.append(text, ts)
        self._last_texts.append(str(text))

    def _pump_ingest(self) -> None:
        with self._lock:
            batch = list(self._ingest)
            self._ingest.clear()
        for text in batch:
            self._append(text)

    def _poll_file(self) -> None:
        path = self._file_path
        size = path.stat().st_size  # raises when missing: that is this source's error
        if size < self._file_offset:  # rotation/shrink: re-read, never write
            self._file_offset = 0
            self._pending = ""
        if size == self._file_offset:
            return
        with path.open("rb") as fh:  # read-only tail
            fh.seek(self._file_offset)
            data = fh.read(max(0, size - self._file_offset))
        self._file_offset += len(data)
        text = self._pending + data.decode("utf-8", "replace")
        parts = text.split("\n")
        self._pending = parts.pop() if parts else ""
        for raw in parts:
            if raw.strip():
                self._append(raw.rstrip("\r"))

    def _auth_headers(self) -> dict[str, str]:
        token_ref = self.spec["token_env"]
        token = os.environ.get(token_ref) if token_ref else None
        if token_ref and not token:
            raise ConfigError(f"missing token env {token_ref}")
        if not token:
            return {}
        if self.spec["auth"]["scheme"] == "bearer":
            return {"Authorization": f"Bearer {token}"}
        return {self.spec["auth"]["header"]: token}

    def _poll_sse(self) -> None:
        try:
            self._follow_sse()
        except Exception:
            fallback = self.spec.get("fallback")
            if not fallback or not fallback.get("endpoint"):
                raise
            self._poll_http_tail(fallback["endpoint"])
            self._stop.wait(self.spec["poll_ms"] / 1000.0)

    def _follow_sse(self) -> None:
        url = self.spec["endpoint"]
        if self._last_offset:
            url = _with_param(url, offset=self._last_offset)
        request = urllib.request.Request(
            url,
            headers={
                "Accept": "text/event-stream",
                "Cache-Control": "no-cache",
                **self._auth_headers(),
            },
        )
        # Office pings every 15 s when idle; never time out faster than that.
        timeout = max(self.spec["timeout_ms"] / 1000.0, 40.0)
        with _OPENER.open(request, timeout=timeout) as response:
            # A live follow never returns, so the post-transport OK in _run() would
            # leave a healthy stream stuck in "connecting" until it disconnects.
            if str(response.headers.get("Content-Type") or "").lower().startswith(
                "text/event-stream"
            ):
                self._set_state(OK)
            event, data = None, []
            for raw in response:
                if self._stop.is_set():
                    return
                line = raw.decode("utf-8", "replace").rstrip("\r\n")
                if not line or line.startswith(":"):
                    if data:
                        self._sse_event(event, "\n".join(data))
                    event, data = None, []
                    continue
                field, _, value = line.partition(":")
                value = value[1:] if value.startswith(" ") else value
                if field == "event":
                    event = value.strip()
                elif field == "data":
                    data.append(value)
            if data:
                self._sse_event(event, "\n".join(data))

    def _sse_event(self, event: str | None, payload: str) -> None:
        event = (event or "message").strip()
        if event == "end":
            return
        try:
            body = json.loads(payload) if payload.strip() else {}
        except json.JSONDecodeError:
            body = {"lines": [payload]}
        if not isinstance(body, dict):
            body = {"lines": body if isinstance(body, list) else [str(body)]}
        if event == "reset":
            self._last_offset = 0
            self._sse_started = False
            return
        if event == "gap":
            dropped = _int(body.get("dropped"), 0)
            if dropped:
                self._append(f"… {dropped} bytes skipped upstream …")
            return
        offset = _int(body.get("offset"), None)
        if offset is not None:
            self._last_offset = offset
        entries = [(str(line), None, None) for line in body.get("lines") or []]
        if event == "scrollback":
            if self._sse_started:
                entries = self._dedupe(entries)
            else:
                self._sse_started = True
        for text, _, _ in entries:
            self._append(text)

    def _poll_http_tail(self, endpoint: str | None = None) -> None:
        url = endpoint or self.spec["endpoint"]
        if self._last_offset:
            url = _with_param(url, offset=self._last_offset)
        else:
            url = _with_param(url, last=self.backlog_lines)
        request = urllib.request.Request(
            url,
            headers={"Accept": "application/json, text/plain;q=0.9", **self._auth_headers()},
        )
        with _OPENER.open(request, timeout=self.spec["timeout_ms"] / 1000.0) as response:
            body = response.read().decode("utf-8", "replace")
        lines, offset = self._parse_tail(body)
        for line in lines:
            self._append(line)
        if offset is not None:
            self._last_offset = offset

    def _parse_tail(self, text: str) -> tuple[list[str], int | None]:
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            return [line for line in text.splitlines() if line.strip()], None
        if isinstance(payload, dict) and isinstance(payload.get("lines"), list):
            return [str(line) for line in payload["lines"]], _int(payload.get("offset"), None)
        if isinstance(payload, list):
            return [str(item) for item in payload], None
        return ([text] if text.strip() else []), None

    def _dedupe(self, entries: list[tuple[str, int | None, float | None]]):
        """Drop lines already buffered: by ``seq`` when present, else tail overlap."""
        texts = [entry[0] for entry in entries]
        start = 0
        if any(entry[1] is not None for entry in entries):
            kept = [entry for entry in entries if entry[1] is None or entry[1] > self._last_seq]
            for entry in kept:
                if entry[1] is not None:
                    self._last_seq = max(self._last_seq, entry[1])
            return kept
        tail = list(self._last_texts)
        overlap = 0
        for size in range(min(len(texts), len(tail)), 0, -1):
            if tail[-size:] == texts[:size]:
                overlap = size
                break
        start = overlap
        return entries[start:]


class LogRegistry:
    """Sources for one org home; rescans config on demand and diffs the specs."""

    def __init__(self, home: Path):
        self.home = Path(home)
        self._sources: dict[str, Source] = {}
        self._specs: dict[str, dict] = {}
        # Specs owned by another site: listed, never probed (``scoped_placeholder``).
        self._scoped: dict[str, dict] = {}
        self._stamp: tuple[int, int] | None = None
        self._lock = threading.Lock()
        self._loaded = False

    def sync(self) -> None:
        path = config_path(self.home)
        try:
            stat = path.stat()
            stamp: tuple[int, int] | None = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            stamp = None
        with self._lock:
            if self._loaded and stamp == self._stamp:
                return
            try:
                reader = reading_site()
                entries = _load_entries(self.home)
            except ConfigError:
                # Keep serving what works; a broken file must not blank the panel.
                self._stamp = stamp
                self._loaded = True
                return
            specs = {spec["id"]: spec for spec in entries if _owned_here(spec, reader)}
            scoped = {spec["id"]: spec for spec in entries if not _owned_here(spec, reader)}
            for sid in list(self._sources):
                if sid not in specs:
                    self._sources.pop(sid).stop()
                    self._specs.pop(sid, None)
            for sid, spec in specs.items():
                current = self._sources.get(sid)
                if current is not None and self._specs.get(sid) == spec:
                    continue
                if current is not None:
                    current.stop()
                source = Source(spec, self.home)
                source.start()
                self._sources[sid] = source
                self._specs[sid] = spec
            self._scoped = scoped
            self._stamp = stamp
            self._loaded = True

    def all(self) -> list[Source]:
        self.sync()
        with self._lock:
            return [self._sources[sid] for sid in sorted(self._sources)]

    def get(self, sid: str) -> Source:
        self.sync()
        with self._lock:
            source = self._sources.get(sid)
            owner = (self._scoped.get(sid) or {}).get("site")
        if source is None:
            if owner:
                raise UnknownSource(
                    f"{sid!r} is only available at site {owner}"
                    f" (this reader is site {reading_site()})")
            raise UnknownSource(f"unknown log source {sid!r}")
        return source

    def stop_all(self) -> None:
        with self._lock:
            for source in self._sources.values():
                source.stop()
            self._sources.clear()
            self._specs.clear()
            self._scoped.clear()
            self._loaded = False
            self._stamp = None

    def sources_payload(self) -> dict:
        rows = [source.public() for source in self.all()]
        with self._lock:
            rows.extend(scoped_placeholder(spec) for spec in self._scoped.values())
        return {"sources": sorted(rows, key=lambda row: row["id"])}


_REGISTRIES: dict[str, LogRegistry] = {}
_REGISTRY_LOCK = threading.Lock()


def registry(home: Path) -> LogRegistry:
    key = str(Path(home).resolve())
    with _REGISTRY_LOCK:
        existing = _REGISTRIES.get(key)
        if existing is None:
            existing = _REGISTRIES[key] = LogRegistry(Path(home))
        return existing


def reset_registry(home: Path | None = None) -> None:
    """Test hook: drop and stop cached registries."""
    with _REGISTRY_LOCK:
        keys = [key for key in _REGISTRIES if home is None or key == str(Path(home).resolve())]
        for key in keys:
            _REGISTRIES.pop(key).stop_all()
