"""Warm ACP process pool.

Starting ``copilot --acp`` costs a couple of seconds (process spawn plus the
initialize handshake). ACP sessions are cheap to open and the protocol lets one
process serve sequential sessions in different working directories, so the
supervisor keeps one process per agent and hands it to each run.

The pool is deliberately small: at most one process per agent (a run holds the
agent busy), an idle TTL, and a hard cap for agents whose policy changes leave a
stale argv behind.

Only the supervisor process owns a pool. CLI ``tick`` runs create one too and
close it when the process exits, so nothing outlives a one-shot run.
"""

from __future__ import annotations

import atexit
import hashlib
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import acp
from .config import Settings

# Variables that define which provider/model a warm session is bound to. They
# are inherited from the process environment unless code overrides them, so a
# session must not be reused when any of them changes (key rotation, base_url
# or model change, lane enable/disable) even though argv stays identical.
PROVIDER_ENV_PREFIX = "COPILOT_PROVIDER_"
PROVIDER_ENV_EXTRA = ("COPILOT_MODEL",)


def provider_env_fingerprint(env: dict[str, str] | None) -> str:
    """Opaque digest of the provider-affecting environment, or ``""``.

    The API key is hashed, never stored or logged, so rotation still changes
    the identity without exposing the credential.
    """
    if not env:
        return ""
    items = sorted(
        (str(name), str(value))
        for name, value in env.items()
        if name.startswith(PROVIDER_ENV_PREFIX) or name in PROVIDER_ENV_EXTRA
    )
    if not items:
        return ""
    digest = hashlib.sha256()
    for name, value in items:
        digest.update(name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(value.encode("utf-8"))
        digest.update(b"\0")
    return digest.hexdigest()[:16]


@dataclass
class PoolEntry:
    agent: str
    argv: tuple[str, ...]
    cwd: Path
    log_path: Path
    session: object | None = None
    started_at: float = 0.0
    last_used: float = 0.0
    busy: bool = False
    run_id: str | None = None
    session_id: str | None = None
    runs: int = 0
    provider_fingerprint: str = ""
    lock: threading.Lock = field(default_factory=threading.Lock)


class AcpPool:
    """Reuse ``copilot --acp`` processes across runs, one per agent."""

    def __init__(
        self,
        settings: Settings,
        *,
        session_factory: Callable[..., object] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.settings = settings
        self.enabled = settings.get_bool("AGENTS_ACP_POOL", True)
        self.idle_seconds = max(30, settings.get_int("AGENTS_ACP_POOL_IDLE", 600))
        self.max_size = max(1, settings.get_int("AGENTS_ACP_POOL_MAX", 8))
        self._factory = session_factory or acp.AcpSession
        self._clock = clock
        self._entries: dict[str, PoolEntry] = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._reaper: threading.Thread | None = None
        if self.enabled:
            self._reaper = threading.Thread(target=self._reap_loop, daemon=True, name="acp-pool-reaper")
            self._reaper.start()
            atexit.register(self.close)

    # -- lifecycle -------------------------------------------------------
    def close(self) -> None:
        self._stop.set()
        self.enabled = False
        with self._lock:
            entries = list(self._entries.values())
        for entry in entries:
            with entry.lock:
                self._close_locked(entry)
        if self._reaper is not None and self._reaper.is_alive():
            self._reaper.join(timeout=2)

    def _reap_loop(self) -> None:
        while not self._stop.wait(30):
            try:
                self.reap()
            except Exception:
                pass

    # -- inspection ------------------------------------------------------
    def size(self) -> int:
        with self._lock:
            return len(self._entries)

    def snapshot(self) -> list[dict]:
        now = self._clock()
        with self._lock:
            entries = list(self._entries.values())
        return [
            {
                "agent": entry.agent,
                "pid": getattr(getattr(entry.session, "proc", None), "pid", None),
                "run_id": entry.run_id,
                "runs": entry.runs,
                "busy": entry.busy,
                "idle_seconds": None if entry.busy else round(max(0.0, now - entry.last_used), 1),
                "alive": entry.session is not None and self._alive(entry.session),
            }
            for entry in entries
        ]

    # -- acquire / release -----------------------------------------------
    def acquire(
        self,
        agent: str,
        *,
        argv: list[str],
        cwd: Path,
        env: dict[str, str],
        log_path: Path,
        on_event: Callable[[dict], None],
        permission: str = "allow",
    ) -> PoolEntry:
        if not self.enabled:
            raise RuntimeError("warm ACP pool is disabled")
        argv_key = tuple(argv)
        env_fingerprint = provider_env_fingerprint(env)
        with self._lock:
            entry = self._entries.get(agent)
            if entry is None:
                entry = PoolEntry(
                    agent=agent,
                    argv=argv_key,
                    cwd=Path(cwd),
                    log_path=Path(log_path),
                    provider_fingerprint=env_fingerprint,
                )
                self._entries[agent] = entry
        with entry.lock:
            if entry.busy:
                raise RuntimeError(f"agent {agent} already holds a warm ACP session")
            if entry.session is not None and (
                entry.argv != argv_key
                or entry.provider_fingerprint != env_fingerprint
                or not self._alive(entry.session)
            ):
                # A provider change arrives through the environment, not argv:
                # retire the session now instead of serving stale credentials
                # or a stale model until the idle reaper fires.
                self._close_session_locked(entry)
            if entry.session is None:
                session = self._factory(
                    argv=list(argv),
                    cwd=Path(cwd),
                    env=env,
                    log_path=Path(log_path),
                    on_event=on_event,
                    permission=permission,
                    append_log=True,
                )
                session.start()
                try:
                    session.initialize()
                except Exception:
                    try:
                        session.close()
                    except Exception:
                        pass
                    self._drop_locked(entry)
                    raise
                entry.session = session
                entry.started_at = self._clock()
                entry.argv = argv_key
                entry.provider_fingerprint = env_fingerprint
                entry.cwd = Path(cwd)
                entry.log_path = Path(log_path)
            entry.session.on_event = on_event
            entry.busy = True
            entry.run_id = None
            entry.session_id = None
            entry.runs += 1
            entry.last_used = self._clock()
            return entry

    def release(self, entry: PoolEntry, *, broken: bool = False) -> None:
        with entry.lock:
            discard = getattr(entry.session, "discard_pending_events", None)
            if callable(discard):
                try:
                    discard()
                except Exception:
                    pass
            entry.busy = False
            entry.run_id = None
            entry.session_id = None
            entry.last_used = self._clock()
            if broken:
                self._close_locked(entry)

    def bind(self, entry: PoolEntry, *, run_id: str, session_id: str) -> None:
        with entry.lock:
            entry.run_id = run_id
            entry.session_id = session_id

    # -- reaping ---------------------------------------------------------
    def reap(self) -> int:
        now = self._clock()
        with self._lock:
            entries = list(self._entries.values())
        closed = 0
        for entry in entries:
            with entry.lock:
                if entry.busy or entry.session is None:
                    continue
                if not self._alive(entry.session) or now - entry.last_used >= self.idle_seconds:
                    self._close_locked(entry)
                    closed += 1
        with self._lock:
            entries = list(self._entries.values())
        if len(entries) > self.max_size:
            idle = sorted((e for e in entries if not e.busy), key=lambda e: e.last_used)
            for entry in idle[: len(entries) - self.max_size]:
                with entry.lock:
                    if not entry.busy:
                        self._close_locked(entry)
                        closed += 1
        return closed

    # -- internals -------------------------------------------------------
    @staticmethod
    def _alive(session: object) -> bool:
        check = getattr(session, "is_alive", None)
        if callable(check):
            try:
                return bool(check())
            except Exception:
                return False
        proc = getattr(session, "proc", None)
        return proc is not None and proc.poll() is None

    def _drop_locked(self, entry: PoolEntry) -> None:
        with self._lock:
            if self._entries.get(entry.agent) is entry:
                del self._entries[entry.agent]

    def _close_locked(self, entry: PoolEntry) -> None:
        """Close and forget an entry. Caller holds ``entry.lock``."""
        self._drop_locked(entry)
        self._close_session_locked(entry)

    @staticmethod
    def _close_session_locked(entry: PoolEntry) -> None:
        """Close the session but keep the entry. Caller holds ``entry.lock``."""
        session = entry.session
        entry.session = None
        if session is not None:
            try:
                session.close()
            except Exception:
                pass
