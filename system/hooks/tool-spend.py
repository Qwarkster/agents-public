#!/usr/bin/env python3
"""Local-only tool spend telemetry for the tool.pre/tool.post hooks.

Reads one hook event as JSON on stdin. ``tool.pre`` stores a start marker keyed
by run and call id; ``tool.post`` writes one JSONL row with duration and
removes the marker. Rows land in ``runtime/spend/YYYY-MM-DD.jsonl`` (override
with ``AGENTS_SPEND_DIR``). No network calls and no third-party upload.

Retention: daily row files older than ``AGENTS_SPEND_RETENTION_DAYS`` (default
14) are deleted on write. A failure exits 0 so a hook can never break a run.
"""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

DEFAULT_RETENTION_DAYS = 14


def _spend_dir() -> Path:
    configured = (os.environ.get("AGENTS_SPEND_DIR") or "").strip()
    if configured:
        return Path(configured).expanduser()
    return Path(__file__).resolve().parents[2] / "runtime" / "spend"


def _utc_day() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _cleanup(directory: Path) -> None:
    try:
        days = int(os.environ.get("AGENTS_SPEND_RETENTION_DAYS") or DEFAULT_RETENTION_DAYS)
    except ValueError:
        days = DEFAULT_RETENTION_DAYS
    cutoff = date.today() - timedelta(days=days)
    for path in directory.glob("*.jsonl"):
        try:
            if date.fromisoformat(path.stem) < cutoff:
                path.unlink()
        except (OSError, ValueError):
            pass
    starts = directory / ".starts"
    if not starts.is_dir():
        return
    oldest = time.time() - 86_400
    for path in starts.glob("*.json"):
        try:
            if path.stat().st_mtime < oldest:
                path.unlink()
        except OSError:
            pass


def _marker(directory: Path, event: dict) -> Path:
    run_id = str(event.get("run_id") or "run")
    call_id = str(event.get("call_id") or "call")
    safe = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in f"{run_id}-{call_id}")
    return directory / ".starts" / f"{safe}.json"


def main() -> None:
    try:
        event = json.loads(sys.stdin.read() or "{}")
    except json.JSONDecodeError:
        return
    directory = _spend_dir()
    starts = directory / ".starts"
    try:
        starts.mkdir(parents=True, exist_ok=True)
    except OSError:
        return
    _cleanup(directory)
    marker = _marker(directory, event)
    phase = event.get("phase") or str(event.get("event") or "").rsplit(".", 1)[-1]
    if phase == "start":
        try:
            marker.write_text(json.dumps({"started": time.time()}), encoding="utf-8")
        except OSError:
            pass
        return
    duration_ms = None
    try:
        started = float(json.loads(marker.read_text(encoding="utf-8"))["started"])
        duration_ms = round((time.time() - started) * 1000, 1)
        marker.unlink()
    except (OSError, ValueError, KeyError, TypeError):
        pass
    row = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "event": "tool.post",
        "run_id": event.get("run_id"),
        "message_id": event.get("message_id"),
        "agent": event.get("agent"),
        "tool": event.get("tool"),
        "call_id": event.get("call_id"),
        "status": event.get("status"),
        "duration_ms": duration_ms,
    }
    try:
        with (directory / f"{_utc_day()}.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, separators=(",", ":")) + "\n")
    except OSError:
        pass


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
    raise SystemExit(0)
