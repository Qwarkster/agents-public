#!/usr/bin/env python3
"""message.start hook (P7): one JSONL row per run with its starting budget.

Reads one hook event as JSON on stdin (the runner's ``message.start`` payload:
agent, project, mode, session_id, cwd, run_id, message_id, root_id,
schedule_id, credit_cap, lease_seconds) and appends one row to
``runtime/hooks/YYYY-MM-DD.jsonl`` (override with ``AGENTS_HOOK_DIR``). When the
run came from a schedule whose ``guard`` names ``--max-tokens``, the row carries
the schedule's remaining token headroom for that window, read from the same
``metrics.budget_check`` the guard uses.

Local only: no network, no writes outside the hook directory, exits 0 on every
failure so a hook can never break a run.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

CODE_ROOT = Path(__file__).resolve().parents[2]
# Data root: the org checkout that owns system/config/org.json and runtime/db.
ROOT = Path(os.environ.get("AGENTS_HOME") or CODE_ROOT).expanduser()
DEFAULT_RETENTION_DAYS = 14
MAX_TOKENS_RE = re.compile(r"--max-tokens\s+(\d+)")
DAYS_RE = re.compile(r"--days\s+(\d+)")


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


def _schedules(org_path: Path) -> list[dict]:
    """Schedule specs from the sibling store, else the legacy inline block."""
    override = (os.environ.get("AGENTS_SCHEDULES_CONFIG") or "").strip()
    store = Path(override).expanduser() if override else org_path.with_name("schedules.json")
    for path in (store, org_path):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if path == store:
            if isinstance(data, list):
                return [item for item in data if isinstance(item, dict)]
            if isinstance(data, dict) and isinstance(data.get("schedules"), list):
                return [item for item in data["schedules"] if isinstance(item, dict)]
            continue
        if isinstance(data, dict) and isinstance(data.get("schedules"), list):
            return [item for item in data["schedules"] if isinstance(item, dict)]
    return []


def _schedule_headroom(schedule_id: str | None) -> dict | None:
    """Remaining token headroom for the schedule that fired this run.

    Reads the schedule store next to ``org.json`` (legacy inline fallback).
    """
    if not schedule_id:
        return None
    try:
        org_path = ROOT / "system" / "config" / "org.json"
        spec = next(
            (item for item in _schedules(org_path) if item.get("id") == schedule_id),
            None,
        )
        if not spec:
            return None
        guard = str(spec.get("guard") or "")
        cap_match = MAX_TOKENS_RE.search(guard)
        if not cap_match:
            # No token cap in the guard: the schedule has no measured headroom.
            return {"schedule": schedule_id, "cap": None, "remaining": None}
        cap = int(cap_match.group(1))
        days_match = DAYS_RE.search(guard)
        days = int(days_match.group(1)) if days_match else 7
        db_path = ROOT / "runtime" / "db" / "agents.sqlite"
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            sys.path.insert(0, str(CODE_ROOT / "system"))
            from agentsctl import metrics_shared  # noqa: PLC0415 - only needed here

            result = metrics_shared.budget_check(conn, schedule=schedule_id, max_tokens=cap, days=days)
        finally:
            conn.close()
        return {
            key: result.get(key)
            for key in ("schedule", "band", "used", "cap", "remaining", "pct", "reset_at")
        }
    except Exception:  # noqa: BLE001 - a hook must never break the run
        return None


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
    headroom = _schedule_headroom(event.get("schedule_id"))
    row = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "event": "run.start",
        "run_id": event.get("run_id"),
        "message_id": event.get("message_id"),
        "root_id": event.get("root_id"),
        "agent": event.get("agent"),
        "project": event.get("project"),
        "mode": event.get("mode"),
        "schedule_id": event.get("schedule_id"),
        "credit_cap": event.get("credit_cap"),
        "lease_seconds": event.get("lease_seconds"),
        "schedule_headroom": headroom,
    }
    try:
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        with (directory / f"{day}.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, separators=(",", ":")) + "\n")
    except OSError:
        return
    headroom_text = (
        f"headroom={headroom.get('remaining')}/{headroom.get('cap')}"
        if headroom and headroom.get("cap") is not None
        else "headroom=n/a"
    )
    print(
        f"run.start agent={event.get('agent')} credit_cap={event.get('credit_cap')} "
        f"lease={event.get('lease_seconds')}s schedule={event.get('schedule_id') or '-'} "
        f"{headroom_text}"
    )


if __name__ == "__main__":
    try:
        main()
    except Exception:  # noqa: BLE001
        pass
    raise SystemExit(0)
