"""Host-side worktree cleanup queue: agents clean up, the host executes.

Copilot's OS sandbox keeps a repository's ``.git/worktrees`` read-only apart
from the worktree the run is working in, and no sandbox setting lifts that, so
``git worktree remove``, ``git worktree add`` and ``git worktree prune`` cannot
run inside an agent run. Agents therefore *request* cleanup: the request lands
in ``runtime/worktree-queue/<key>.json`` and the supervisor -- the always-on
host process, outside the sandbox -- performs it between runs. That is the same
shape as ``agentsctl restart request``, and it keeps the sandbox policy intact.

Removals wait until no run is active (:func:`running_runs`). The Copilot CLI
1.0.129 preToolUse hook starts inside the CLI's bwrap sandbox, which mounts git
worktree metadata for the repository; removing a registered worktree while a
run is live leaves the sandbox with a missing mount source and bwrap fails
before the hook runs. CLI treats a failed preToolUse hook as a deny, so the
drain is deferred to a gap between runs instead of racing an active one.

Refusals are deliberate and sticky: a dirty worktree, an unregistered path or a
branch that moved since it was verified is recorded with status ``refused`` and
is not retried, so a bad request cannot spin the queue. Requesting the same
path again re-arms it.

A requester who explicitly passes ``discard_dirty`` opts out of the dirty
refusal: the supervisor writes a 0600 patch of the worktree (tracked diff plus
any untracked files) under ``runtime/worktree-discarded/`` before forcing the
removal, so the discard stays reversible.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import time
from pathlib import Path

from . import db
from . import worktree as worktree_store
from .config import Settings, write_json_atomic

QUEUE_DIRNAME = "worktree-queue"
DISCARD_DIRNAME = "worktree-discarded"
VERSION = 1
MAX_PER_TICK = 4
STATUSES = ("queued", "done", "refused", "failed")

# Git/sandbox errors that mean "this cannot be done inside the run sandbox".
SANDBOX_MARKERS = worktree_store.SANDBOX_MARKERS


def sandbox_blocked(text: str | None) -> bool:
    """True when ``text`` is the sandbox refusing a worktree operation."""
    return worktree_store.sandbox_blocked(text)


def queue_dir(settings: Settings) -> Path:
    return settings.runtime_dir / QUEUE_DIRNAME


def _key(path: Path | str, branch: str | None) -> str:
    raw = f"{Path(path).resolve()}\n{branch or ''}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def _path_for(settings: Settings, key: str) -> Path:
    return queue_dir(settings) / f"{key}.json"


def _read(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    data["request_file"] = str(path)
    return data


def _payload(item: dict) -> dict:
    return {key: value for key, value in item.items() if key != "request_file"}


def _write(item: dict) -> None:
    write_json_atomic(Path(item["request_file"]), _payload(item))


def request(
    settings: Settings,
    path: Path | str,
    *,
    repo: Path | str | None = None,
    branch: str | None = None,
    delete_branch: bool = False,
    expect_tip: str | None = None,
    message_id: str | None = None,
    by: str | None = None,
    reason: str = "",
    discard_dirty: bool = False,
) -> dict:
    """Queue one removal request; a queued request for the same key is reused.

    ``expect_tip`` is the only way to authorise ``git branch -D``: the host
    compares it with the branch tip and keeps the branch when it moved.
    ``discard_dirty`` lets the host force-remove a dirty worktree after saving
    a patch of its uncommitted changes; without it a dirty worktree is refused.
    """
    target = _path_for(settings, _key(path, branch))
    existing = _read(target)
    now = db.iso()
    requester = (by or os.environ.get("AGENTS_AGENT") or "unknown").strip() or "unknown"
    if existing is not None and existing.get("status") == "queued":
        return existing
    history = list(existing.get("history", [])) if existing else []
    if existing:
        history = history[-4:] + [
            {
                "status": existing.get("status"),
                "finished_at": existing.get("finished_at"),
                "detail": existing.get("detail"),
            }
        ]
        expect_tip = expect_tip or existing.get("expect_tip")
    item = {
        "version": VERSION,
        "path": str(Path(path)),
        "repo": str(Path(repo)) if repo else (existing or {}).get("repo"),
        "branch": branch or (existing or {}).get("branch"),
        "delete_branch": bool(delete_branch or (existing or {}).get("delete_branch")),
        "expect_tip": expect_tip,
        "discard_dirty": bool(discard_dirty or (existing or {}).get("discard_dirty")),
        "patch": (existing or {}).get("patch"),
        "message_id": message_id or (existing or {}).get("message_id"),
        "reason": reason or (existing or {}).get("reason", ""),
        "requested_at": now,
        "requested_by": requester,
        "status": "queued",
        "finished_at": None,
        "detail": "",
        "attempts": int((existing or {}).get("attempts", 0)),
        "history": history,
        "request_file": str(target),
    }
    _write(item)
    return item


def load(settings: Settings) -> list[dict]:
    """Every request in the queue, oldest first."""
    items: list[dict] = []
    try:
        paths = sorted(queue_dir(settings).glob("*.json"))
    except OSError:
        return items
    for path in paths:
        data = _read(path)
        if data is not None:
            items.append(data)
    items.sort(key=lambda item: item.get("requested_at") or "")
    return items


def pending(settings: Settings) -> list[dict]:
    return [item for item in load(settings) if item.get("status") == "queued"]


def running_runs(conn) -> int:
    """Count runs marked running; worktree removals wait for zero."""
    if conn is None:
        return 0
    try:
        row = conn.execute(
            "SELECT COUNT(*) FROM runs WHERE status = 'running'"
        ).fetchone()
    except Exception:
        return 0
    try:
        return int(row[0]) if row is not None else 0
    except (TypeError, ValueError):
        return 0


def _finish(item: dict, status: str, detail: str, conn=None, **extra) -> dict:
    item.update({"status": status, "finished_at": db.iso(), "detail": detail, **extra})
    item["attempts"] = int(item.get("attempts", 0)) + 1
    _write(item)
    if conn is not None:
        db.audit(
            conn,
            "supervisor",
            f"worktree.request.{status}",
            item.get("path"),
            {
                "branch": item.get("branch"),
                "detail": detail,
                "requested_by": item.get("requested_by"),
                "discard_dirty": bool(item.get("discard_dirty")),
                **({"patch": item["patch"]} if item.get("patch") else {}),
            },
        )
    return item


def _merged(repo: Path, branch: str) -> bool:
    base = worktree_store.default_branch(repo) or "main"
    completed = worktree_store.git(repo, ["merge-base", "--is-ancestor", branch, base])
    return completed.returncode == 0


def _drop_branch(item: dict, repo: Path) -> str:
    """Delete the requested branch if it is safe, returning a note for the detail."""
    branch = item.get("branch")
    if not item.get("delete_branch") or not branch:
        return ""
    if not worktree_store.branch_exists(repo, branch):
        return "branch already gone"
    expect_tip = item.get("expect_tip")
    if expect_tip:
        head = worktree_store.git(repo, ["rev-parse", branch])
        actual = head.stdout.strip() if head.returncode == 0 else ""
        if actual != expect_tip:
            return f"branch kept: tip moved ({actual[:8]} != verified {expect_tip[:8]})"
        completed = worktree_store.git(repo, ["branch", "-D", branch])
        if completed.returncode != 0:
            return "branch kept: " + (completed.stderr.strip() or "branch -D failed")
        return "branch deleted"
    if not _merged(repo, branch):
        return "branch kept: not merged into the default branch"
    completed = worktree_store.git(repo, ["branch", "-d", branch])
    if completed.returncode != 0:
        return "branch kept: " + (completed.stderr.strip() or "branch -d failed")
    return "branch deleted"


def _discard_patch(settings: Settings, item: dict, path: Path) -> tuple[Path | None, str]:
    """Write a 0600 patch of a dirty worktree before it is force-removed.

    Returns ``(patch_path, "")`` on success or ``(None, reason)``. The patch
    holds the porcelain status, a ``git diff HEAD --binary`` of tracked work
    and a ``--no-index`` diff for each untracked file, so the discard can be
    reversed outside the sandbox.
    """
    status = worktree_store.git(path, ["status", "--porcelain", "--untracked-files=normal"])
    diff = worktree_store.git(path, ["diff", "HEAD", "--binary", "--no-color", "--no-ext-diff"])
    if status.returncode != 0 or diff.returncode != 0:
        return None, "git diff failed"
    parts = [
        f"# discarded worktree: {path}",
        f"# branch: {item.get('branch') or '-'}",
        f"# generated: {db.iso()}",
        f"# reason: {item.get('reason') or '-'}",
        "# tracked changes follow as a git diff; untracked files follow as no-index diffs",
        status.stdout,
        diff.stdout,
    ]
    others = worktree_store.git(path, ["ls-files", "--others", "--exclude-standard", "-z"])
    if others.returncode == 0:
        for name in others.stdout.split("\0"):
            if not name:
                continue
            extra = worktree_store.git(
                path, ["diff", "--no-index", "--binary", "--no-color", "/dev/null", name]
            )
            if extra.returncode in (0, 1):
                parts.append(extra.stdout)
    patch = settings.runtime_dir / DISCARD_DIRNAME / (
        f"{_key(path, item.get('branch'))}-{int(time.time())}.patch"
    )
    patch.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(patch, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write("\n".join(parts))
    return patch, ""


def apply_one(settings: Settings, item: dict, conn=None) -> dict:
    """Perform one request on the host. Never raises; records the outcome."""
    path = Path(item["path"]).expanduser()
    repo = Path(item["repo"]) if item.get("repo") else None
    if repo is None:
        return _finish(item, "refused", "no repository recorded; re-request with --repo", conn)
    repo = worktree_store.repo_root(repo)
    if repo is None:
        return _finish(item, "refused", f"not a git repository: {item['repo']}", conn)
    path = (repo / path).resolve() if not path.is_absolute() else path.resolve()
    if path == repo:
        return _finish(item, "refused", "refusing to remove the repository's main working tree", conn)

    registered = {
        Path(entry["path"]).resolve() for entry in worktree_store.list_worktrees(repo)
    }
    if not path.exists():
        notes = ["worktree already absent"]
        worktree_store.git(repo, ["worktree", "prune"])
    elif path in registered:
        clean, why = worktree_store.is_clean(path)
        if not clean and not item.get("discard_dirty"):
            return _finish(item, "refused", f"dirty worktree: {why}", conn)
        command = ["worktree", "remove", str(path)]
        if clean:
            notes = ["worktree removed"]
        else:
            patch, problem = _discard_patch(settings, item, path)
            if patch is None:
                return _finish(item, "refused", f"dirty worktree: {why}; patch failed: {problem}", conn)
            item["patch"] = str(patch)
            command.append("--force")
            notes = [f"worktree removed; dirty patch saved to {patch}"]
        completed = worktree_store.git(repo, command)
        if completed.returncode != 0:
            detail = completed.stderr.strip() or f"git worktree remove exit {completed.returncode}"
            status = "failed" if sandbox_blocked(detail) else "refused"
            return _finish(item, status, detail, conn)
    elif worktree_store.standalone_clone(path):
        clean, why = worktree_store.is_clean(path)
        if not clean and not item.get("discard_dirty"):
            return _finish(item, "refused", f"dirty worktree: {why}", conn)
        notes = []
        preserve = ""
        if not item.get("delete_branch"):
            requested = item.get("branch")
            if requested and worktree_store.branch_exists(path, requested):
                preserve = requested
            else:
                current = worktree_store.git(path, ["branch", "--show-current"])
                name = current.stdout.strip() if current.returncode == 0 else ""
                if name and worktree_store.branch_exists(path, name):
                    preserve = name
        if preserve and not worktree_store.branch_exists(repo, preserve):
            fetched = worktree_store.git(
                repo,
                ["fetch", "--no-tags", str(path), f"refs/heads/{preserve}:refs/heads/{preserve}"],
            )
            if fetched.returncode != 0:
                detail = fetched.stderr.strip() or "git fetch failed"
                return _finish(
                    item, "refused", f"clone branch not preserved: {detail[:200]}", conn
                )
            notes.append("branch preserved in repository")
        if clean:
            shutil.rmtree(path)
            notes.insert(0, "clone removed")
        else:
            patch, problem = _discard_patch(settings, item, path)
            if patch is None:
                return _finish(item, "refused", f"dirty worktree: {why}; patch failed: {problem}", conn)
            item["patch"] = str(patch)
            shutil.rmtree(path)
            notes.insert(0, f"clone removed; dirty patch saved to {patch}")
    else:
        return _finish(item, "refused", "path is not a registered worktree of this repository", conn)

    note = _drop_branch(item, repo)
    if note:
        notes.append(note)
    detail = "; ".join(notes)
    if conn is not None and item.get("message_id"):
        conn.execute(
            "UPDATE messages SET worktree = NULL, branch = NULL, updated_at = ? WHERE id = ?",
            (db.iso(), item["message_id"]),
        )
    return _finish(item, "done", detail, conn)


def drain(
    settings: Settings,
    conn=None,
    limit: int = MAX_PER_TICK,
    *,
    defer_while_running: bool = True,
) -> dict:
    """Apply up to ``limit`` queued requests; the supervisor calls this per tick.

    With a database connection and any run still marked ``running`` the whole
    drain is deferred: removing a registered worktree mid-run makes the CLI's
    bwrap sandbox fail to start the next preToolUse hook, which CLI 1.0.129
    turns into a deny. The queue keeps every request queued and is drained on
    the next idle tick.
    """
    queued = pending(settings)
    active = running_runs(conn) if defer_while_running else 0
    if active:
        return {
            "pending_before": len(queued),
            "processed": 0,
            "done": 0,
            "refused": 0,
            "failed": 0,
            "deferred_active_runs": active,
            "items": [],
        }
    processed: list[dict] = []
    for item in queued[: max(1, limit)]:
        try:
            processed.append(apply_one(settings, item, conn=conn))
        except Exception as exc:  # a bad request must never stop the tick
            processed.append(_finish(item, "failed", f"{type(exc).__name__}: {exc}", conn))
    counts: dict[str, int] = {}
    for item in processed:
        counts[item["status"]] = counts.get(item["status"], 0) + 1
    return {
        "pending_before": len(queued),
        "processed": len(processed),
        "done": counts.get("done", 0),
        "refused": counts.get("refused", 0),
        "failed": counts.get("failed", 0),
        "deferred_active_runs": 0,
        "items": [
            {"path": item["path"], "status": item["status"], "detail": item["detail"]}
            for item in processed
        ],
    }
