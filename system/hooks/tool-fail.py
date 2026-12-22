#!/usr/bin/env python3
"""tool.fail hook (P7): one classified JSONL row per failed tool call.

Reads one hook event as JSON on stdin. SI-094's runner payload already carries
``error_class`` from ``hooks.tool_failure_class``; this hook keeps the class as
the runner computed it, adds the run/agent/tool identity and appends exactly one
row to ``runtime/hooks/YYYY-MM-DD.jsonl`` (override with ``AGENTS_HOOK_DIR``).
The raw error text never reaches the row: only the class, attempt ordinal,
digest and byte length.

Local only, exits 0 on every failure so a hook can never break a run.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

CODE_ROOT = Path(__file__).resolve().parents[2]
# Data root: same resolution as run-start.py, so an AGENTS_HOME override keeps
# both hooks' runtime dir aligned with the runner's.
ROOT = Path(os.environ.get("AGENTS_HOME") or CODE_ROOT).expanduser()
DEFAULT_RETENTION_DAYS = 14


def _hook_dir() -> Path:
    configured = (os.environ.get("AGENTS_HOOK_DIR") or "").strip()
    if configured:
        return Path(configured).expanduser()
    return ROOT / "runtime" / "hooks"


def _cleanup(directory: Path) -> None:
    try:
        days = int(os.environ.get("AGENTS_HOOK_RETENTION_DAYS") or DEFAULT_RETENTION_DAYS)
    except ValueError:
        days = DEFAULT_RETENTION_DAYS
    cutoff = date.today() - timedelta(days=days)
    for path in directory.glob("*.jsonl"):
        try:
            if date.fromisoformat(path.stem) < cutoff:
                path.unlink()
        except (OSError, ValueError):
            pass


def main() -> None:
    try:
        event = json.loads(sys.stdin.read() or "{}")
    except json.JSONDecodeError:
        return
    if not isinstance(event, dict):
        return
    directory = _hook_dir()
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError:
        return
    _cleanup(directory)
    error_class = str(event.get("error_class") or "unknown")
    row = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "event": "tool.fail",
        "run_id": event.get("run_id"),
        "message_id": event.get("message_id"),
        "project": event.get("project"),
        "agent": event.get("agent"),
        "tool": event.get("tool"),
        "call_id": event.get("call_id"),
        "error_class": error_class,
        "attempt": event.get("attempt"),
        "error_digest": event.get("error_digest"),
        "error_bytes": event.get("error_bytes"),
    }
    try:
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        with (directory / f"{day}.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, separators=(",", ":")) + "\n")
    except OSError:
        return
    print(f"tool.fail agent={event.get('agent')} tool={event.get('tool')} class={error_class}")


if __name__ == "__main__":
    try:
        main()
    except Exception:  # noqa: BLE001
        pass
    raise SystemExit(0)
