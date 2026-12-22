#!/usr/bin/env python3
"""Reclaim a finished run's worktree when the run ends (2026-12-19).

Wired as a ``run.end`` lifecycle hook in ``system/config/org.json``. The hook
receives one JSON event on stdin (``{event, ts, run_id, message_id, ...}``) and
only acts when the message reached a terminal state (``done``, ``needs_input``,
``failed``, ``dead``, ``cancelled`` or ``user_review``).

The work is the same guarded lifecycle the supervisor's periodic sweep runs:

* purge the worktree's ignored build output (``target/``) immediately, even if
  the tree must stay;
* queue the worktree removal through the cleanup queue for the supervisor,
  which holds ``.git/worktrees`` and performs the removal outside the sandbox;
* never remove a tree that still has an active message or running run;
* never drop an unmerged branch: only a landed tip (ancestor of the default
  branch or a merged PR head) gets ``--delete-branch`` with ``--expect-tip``;
* never discard a dirty worktree here; the supervisor's queue keeps the safe
  default (a dirty worktree is refused unless ``discard_dirty`` was requested,
  and then a 0600 patch is saved first).

The removal is queued with ``linger_seconds=0``: the run is over, and the
supervisor re-checks that no run is active before it removes anything.

Failures are swallowed: a hook must never abort the run that fired it.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

CODE_ROOT = Path(__file__).resolve().parents[2]
if str(CODE_ROOT / "system") not in sys.path:
    sys.path.insert(0, str(CODE_ROOT / "system"))
ROOT = Path(os.environ.get("AGENTS_HOME") or CODE_ROOT).expanduser()

ACTOR = "hook:worktree-reclaim"


def _reclaim(payload: dict) -> dict:
    message_id = str(payload.get("message_id") or "")
    run_id = str(payload.get("run_id") or "")
    if payload.get("event") != "run.end":
        return {"action": "noop", "reason": "not run.end"}
    if not message_id:
        return {"action": "noop", "reason": "missing message id"}

    from agentsctl import db, worktree
    from agentsctl.config import Settings

    settings = Settings.load(ROOT)
    conn = db.connect(settings.db_path)
    try:
        db.init_db(conn, fast=True)
        row = conn.execute(
            "SELECT id, state, worktree, branch FROM messages WHERE id = ?", (message_id,)
        ).fetchone()
        if row is None or not row["worktree"]:
            return {"action": "noop", "reason": "no worktree on message"}
        path = Path(row["worktree"])
        if not path.exists():
            return {"action": "noop", "reason": "worktree already absent"}
        live = worktree._live_worktree_paths(conn)
        if str(path.resolve()) in live:
            return {"action": "noop", "reason": "worktree still active"}
        if row["state"] not in worktree.LIFECYCLE_DONE_STATES:
            return {"action": "noop", "reason": f"message is {row['state']}"}
        reclaimed, note = worktree.purge_build(path)
        detail = {"reclaimed_bytes": reclaimed, "state": row["state"], "branch": row["branch"] or ""}
        if note:
            detail["note"] = note
        if db is not None:
            db.audit(conn, ACTOR, "worktree.build_purged", row["id"], detail)
        report = worktree.sweep_completed(
            conn,
            settings,
            None,
            linger_seconds=0,
            limit=1,
            discard_dirty=False,
        )
        items = report.get("items") or []
        if items:
            detail["action"] = items[0].get("action")
            detail["queued"] = report.get("queued", 0)
        db.audit(conn, ACTOR, "worktree.reclaim", row["id"], detail)
        return detail
    finally:
        conn.close()


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except (json.JSONDecodeError, OSError) as exc:
        print(f"worktree-reclaim: unreadable payload: {exc}", file=sys.stderr)
        return 0
    try:
        outcome = _reclaim(payload)
    except Exception as exc:  # a hook must never abort the run that fired it
        print(f"worktree-reclaim: {exc}", file=sys.stderr)
        return 0
    print(json.dumps(outcome))
    return 0


if __name__ == "__main__":
    sys.exit(main())
