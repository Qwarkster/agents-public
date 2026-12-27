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

The same tick also retires stale per-ticket Cargo target directories left
beside a project's shared ``build_cache.dir``. Before the shared cache existed,
runs picked their own ``CARGO_TARGET_DIR`` (``~/.cache/delve-review-target``,
``delve-s6-target``, ...), and a stale documented env var can still create one.
A sibling directory in the shared cache's parent is retired only when its name
shares the active dir's prefix and ``-target`` suffix, it carries Cargo's
``CACHEDIR.TAG``, and its newest file is older than ``stale_hours``. The active
shared dir itself is never removed.
"""

from __future__ import annotations

import os
import shutil
from datetime import datetime, timezone
from pathlib import Path

from . import db, diskhygiene, worktree

JOB_NAME = "worktree-lifecycle"
STALE_CACHE_HOURS = 168
CACHE_MARKER = "CACHEDIR.TAG"


def _newest_mtime(root: Path) -> float:
    """Newest mtime anywhere under ``root`` (symlinks are not followed)."""
    newest = root.lstat().st_mtime
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        if entry.is_symlink():
                            continue
                        info = entry.stat(follow_symlinks=False)
                        newest = max(newest, info.st_mtime)
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                    except OSError:
                        continue
        except OSError:
            continue
    return newest


def _stale_target_siblings(active: Path) -> list[Path]:
    """Sibling Cargo target dirs named for the same project as ``active``."""
    if not active.name.endswith("-target"):
        return []
    prefix = active.name[: -len("-target")]
    if not prefix or not active.parent.is_dir():
        return []
    found: list[Path] = []
    try:
        for entry in sorted(active.parent.iterdir()):
            if entry.name == active.name or entry.is_symlink() or not entry.is_dir():
                continue
            if not (entry.name.startswith(prefix + "-") and entry.name.endswith("-target")):
                continue
            if not (entry / CACHE_MARKER).is_file():
                continue
            found.append(entry)
    except OSError:
        return []
    return found


def prune_stale_build_caches(
    org,
    *,
    now: datetime | None = None,
    stale_hours: int = STALE_CACHE_HOURS,
    dry_run: bool = False,
) -> dict:
    """Remove idle per-ticket sibling target dirs beside shared build caches."""
    now = now or db.utcnow()
    report: dict = {
        "dry_run": dry_run,
        "checked": 0,
        "kept": 0,
        "removed": [],
        "reclaimed_bytes": 0,
        "errors": [],
    }
    if stale_hours <= 0:
        return report
    projects = getattr(org, "projects", None) or {}
    values = projects.values() if isinstance(projects, dict) else projects
    cutoff = now.timestamp() - stale_hours * 3600
    for project in values:
        cache = getattr(project, "build_cache", None) or {}
        directory = str(cache.get("dir") or "")
        if not directory:
            continue
        active = Path(directory).expanduser()
        for sibling in _stale_target_siblings(active):
            report["checked"] += 1
            newest = _newest_mtime(sibling)
            if newest > cutoff:
                report["kept"] += 1
                continue
            size = diskhygiene.tree_bytes(sibling)
            item = {
                "path": str(sibling),
                "bytes": size,
                "last_used": datetime.fromtimestamp(newest, tz=timezone.utc).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                ),
            }
            if dry_run:
                report["removed"].append(item)
                report["reclaimed_bytes"] += size
                continue
            try:
                shutil.rmtree(sibling)
            except OSError as exc:
                report["errors"].append(f"{sibling}: {exc}")
                continue
            report["removed"].append(item)
            report["reclaimed_bytes"] += size
    return report


def run(conn, org, settings, now: datetime | None = None) -> dict:
    """Sweep terminal messages and audit one compact summary."""
    linger = settings.get_int("AGENTS_WORKTREE_LINGER_SECONDS", worktree.DEFAULT_LINGER_SECONDS)
    discard_dirty = settings.get_bool("AGENTS_WORKTREE_DISCARD_DIRTY", False)
    stale_hours = settings.get_int("AGENTS_BUILD_CACHE_STALE_HOURS", STALE_CACHE_HOURS)
    report = worktree.sweep_completed(
        conn,
        settings,
        org,
        now=now,
        linger_seconds=linger,
        discard_dirty=discard_dirty,
    )
    stale_caches = prune_stale_build_caches(org, now=now, stale_hours=stale_hours)
    summary = {
        "job": JOB_NAME,
        "considered": report["considered"],
        "queued": report["queued"],
        "purged": report["purged"],
        "purged_bytes": report["purged_bytes"],
        "dirty_kept": report["dirty_kept"],
        "unlanded_kept": report.get("unlanded_kept", 0),
        "live_skipped": report["live_skipped"],
        "lingered": report["lingered"],
        "stale_caches_removed": len(stale_caches["removed"]),
        "stale_cache_bytes": stale_caches["reclaimed_bytes"],
    }
    db.audit(conn, "worktree-lifecycle", "worktree.lifecycle.sweep", None, summary)
    return {**summary, "report": report, "stale_caches": stale_caches}
