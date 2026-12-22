"""Read-only tail/follow over a configured log file for the web panel.

Backs ``GET /api/logs/tail`` and ``GET /api/logs/stream``: the office-side
equivalent of ``scripts/logs.sh -f prod`` in the UpstreamApp checkout — a bounded
scrollback followed by live appended lines. Files are only ever opened ``rb``;
nothing here writes, rotates or truncates them.

Memory stays bounded: the scrollback search walks backwards in windows, each
poll reads at most ``read_chunk`` bytes, and a consumer that falls further
behind than ``max_lag_bytes`` skips ahead with a ``gap`` marker instead of
buffering the backlog.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_SOURCES = {"upstream-app-prod": "/home/user/production/shared/logs/app.log"}
MAX_SCROLLBACK = 5000
READ_CHUNK = 64 * 1024
MAX_LINE_BYTES = 32 * 1024
MAX_LAG_BYTES = 1024 * 1024


class LogSourceError(LookupError):
    """Unknown or unreadable configured log source."""


@dataclass
class Batch:
    lines: list[str] = field(default_factory=list)
    offset: int = 0
    reset: bool = False
    dropped: int = 0


def sources(settings) -> dict[str, Path]:
    """Configured sources: built-in default plus ``AGENTS_LOG_SOURCES`` JSON overrides."""
    raw = settings.get("AGENTS_LOG_SOURCES")
    table: dict[str, str] = dict(DEFAULT_SOURCES)
    if raw and str(raw).strip():
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            raise ValueError("AGENTS_LOG_SOURCES must be a JSON object of name -> path")
        table.update({str(k): str(v) for k, v in parsed.items()})
    return {name: Path(os.path.expanduser(str(path))) for name, path in table.items()}


def resolve(settings, name: str | None) -> tuple[str, Path]:
    table = sources(settings)
    key = name or next(iter(table))
    if key not in table:
        raise LogSourceError(f"unknown log source {key!r}")
    return key, table[key]


def describe(path: Path) -> dict:
    try:
        st = path.stat()
    except OSError:
        return {"path": str(path), "exists": False, "size": 0, "mtime": None}
    return {
        "path": str(path),
        "exists": True,
        "size": st.st_size,
        "mtime": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(st.st_mtime)),
    }


def _clean(raw: bytes) -> str:
    return raw[:MAX_LINE_BYTES].decode("utf-8", "replace").rstrip("\r")


def tail(path: Path, last: int = 200) -> tuple[list[str], int]:
    """Return the last ``last`` complete lines and the byte offset after them."""
    last = max(1, min(int(last), MAX_SCROLLBACK))
    try:
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            window = min(size, max(READ_CHUNK // 2, 4096))
            while True:
                start = size - window
                fh.seek(start)
                parts = fh.read(window).split(b"\n")
                if start > 0:
                    parts = parts[1:]  # first piece is a partial line
                if len(parts) >= last + 1 or start == 0:
                    break
                window = min(size, window * 4)
            if parts and parts[-1] == b"":
                parts.pop()
            return [_clean(part) for part in parts[-last:]], size
    except OSError as exc:
        raise LogSourceError(f"cannot read log source {path}: {exc.strerror or exc}") from exc


class Follower:
    """Line follower that survives rotation/truncation and never reads unbounded."""

    def __init__(
        self,
        path: Path,
        *,
        offset: int | None = None,
        max_lines: int = MAX_SCROLLBACK,
        read_chunk: int = READ_CHUNK,
        max_lag_bytes: int = MAX_LAG_BYTES,
    ) -> None:
        self.path = Path(path)
        self.max_lines = max(1, min(int(max_lines), MAX_SCROLLBACK))
        self.read_chunk = max(1024, int(read_chunk))
        self.max_lag_bytes = max(1024, int(max_lag_bytes))
        self._fh = None
        self._inode = None
        self._rest = b""
        self.offset = 0
        self.open(offset)

    def open(self, offset: int | None) -> None:
        self.close()
        try:
            self._fh = self.path.open("rb")
            st = os.fstat(self._fh.fileno())
        except OSError as exc:
            raise LogSourceError(
                f"cannot read log source {self.path}: {exc.strerror or exc}"
            ) from exc
        self._inode = st.st_ino
        start = st.st_size if offset is None else max(0, min(int(offset), st.st_size))
        self._fh.seek(start)
        self.offset = start
        self._rest = b""

    def close(self) -> None:
        if self._fh is not None:
            try:
                self._fh.close()
            finally:
                self._fh = None

    def poll(self) -> Batch:
        try:
            st = self.path.stat()
        except OSError:
            return Batch([], self.offset)
        if st.st_ino != self._inode or st.st_size < self.offset:
            # Rotated or truncated: re-read the new file from the top.
            self.open(0)
            return Batch([], self.offset, reset=True)
        if st.st_size <= self.offset:
            return Batch([], self.offset)
        dropped = 0
        backlog = st.st_size - self.offset
        if backlog > self.max_lag_bytes:
            dropped = backlog - self.max_lag_bytes
            self._fh.seek(st.st_size - self.max_lag_bytes)
            self.offset = self._fh.tell()
            self._rest = b""
        try:
            data = self._fh.read(self.read_chunk)
        except OSError:
            return Batch([], self.offset)
        if not data:
            return Batch([], self.offset)
        self.offset = self._fh.tell()
        parts = (self._rest + data).split(b"\n")
        self._rest = parts.pop()  # trailing piece may be a partial line
        if len(self._rest) > MAX_LINE_BYTES:
            parts.append(self._rest)
            self._rest = b""
        lines = [_clean(part) for part in parts if part]
        if len(lines) > self.max_lines:
            dropped += len(lines) - self.max_lines
            lines = lines[-self.max_lines:]
        return Batch(lines, self.offset, dropped=dropped)
