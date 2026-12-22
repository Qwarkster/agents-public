"""Zero-LLM recurring worktree lifecycle job (2026-12-19).

The run.end hook ``system/hooks/worktree-reclaim.py`` reclaims a worktree the
moment its message finishes. This job is the recurring backstop: every
``every: 30m`` tick it sweeps terminal messages that still hold a worktree
(a hook that failed, a pre-hook worktree, or a message finished by another
actor), purging ignored build output and queueing removal through the cleanup
queue for the supervisor.

It runs on the host, outside the run sandbox, but still only *queues*
removals: the cleanup queue re-checks the requirements (never a running tree,
dirty worktrees refused unless a patch is explicitly allowed, branches only
deleted when their tip is landed and unchanged) before anything is removed.
"""

from __future__ import annotations

from datetime import datetime

from . import db, worktree

JOB_NAME = "worktree-lifecycle"


def run(conn, org, settings, now: datetime | None = None) -> dict:
    """Sweep terminal messages and audit one compact summary."""
    linger = settings.get_int("AGENTS_WORKTREE_LINGER_SECONDS", worktree.DEFAULT_LINGER_SECONDS)
    discard_dirty = settings.get_bool("AGENTS_WORKTREE_DISCARD_DIRTY", False)
    report = worktree.sweep_completed(
        conn,
        settings,
        org,
        now=now,
        linger_seconds=linger,
        discard_dirty=discard_dirty,
    )
    summary = {
        "job": JOB_NAME,
        "considered": report["considered"],
        "queued": report["queued"],
        "purged": report["purged"],
        "purged_bytes": report["purged_bytes"],
        "dirty_kept": report["dirty_kept"],
        "live_skipped": report["live_skipped"],
        "lingered": report["lingered"],
    }
    db.audit(conn, "worktree-lifecycle", "worktree.lifecycle.sweep", None, summary)
    return {**summary, "report": report}
