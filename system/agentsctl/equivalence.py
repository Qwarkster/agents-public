"""Detect a PR whose content is already present in the base branch history.

``agentsctl pr status`` reports a PR as *already-merged-equivalent* when the
patch-id of ``base...head`` matches the patch-id of a commit already reachable
from the base branch. That is the duplicate-cherry-pick case: UpstreamApp#140
replayed the change #139 had merged, but the merged PR still read ``ready=true``
until a human read the tick prompt (the close and the merge raced).

Patch-id (``git patch-id --stable``) is whitespace-insensitive and ignores line
numbers, so a rebased or cherry-picked copy of a commit compares equal to the
original. We compare against the newest :data:`BASE_HISTORY_WINDOW` non-merge
commits on the base branch. The window is bounded because ``pr status`` runs on
every tick: it covers months of a normal project branch while keeping the extra
git work off the hot path. An older duplicate outside the window is reported as
``new`` (the pre-existing behavior), never as a false equivalence.

Every helper degrades to ``unknown`` instead of raising: a non-git checkout, a
missing base ref or a PR head that was never fetched must not break
``pr status`` or change readiness for genuinely new content.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

# Newest non-merge commits on the base branch whose patch-ids are indexed.
BASE_HISTORY_WINDOW = 400

STATE_EQUIVALENT = "already-merged-equivalent"
STATE_NEW = "new"
STATE_UNKNOWN = "unknown"

_GIT_TIMEOUT = 30


def _run(args: list[str], *, cwd: Path | None = None, stdin: str | None = None,
         timeout: int = _GIT_TIMEOUT) -> subprocess.CompletedProcess:
    # A diff or log of a repo with binary or non-UTF-8 files is not valid text;
    # decode with replacement so patch-id comparison never crashes pr status.
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd) if cwd is not None else None,
        input=stdin,
        capture_output=True,
        text=True,
        errors="replace",
        timeout=timeout,
    )


def repo_root(path: Path) -> Path | None:
    """Toplevel of ``path`` when it is a git work tree, else None."""
    try:
        completed = _run(["rev-parse", "--show-toplevel"], cwd=path)
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    root = completed.stdout.strip()
    return Path(root) if root else None


def resolve_commit(repo: Path, refs) -> str | None:
    """First ref in ``refs`` that names a local commit, as a full sha."""
    for ref in refs:
        if not ref:
            continue
        try:
            completed = _run(
                ["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], cwd=repo
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if completed.returncode == 0:
            sha = completed.stdout.strip()
            if sha:
                return sha
    return None


def diff_patch_id(repo: Path, base: str, head: str) -> str | None:
    """Patch-id of ``base...head`` (the PR's own changes), or None for no diff."""
    try:
        diff = _run(["diff", f"{base}...{head}"], cwd=repo)
    except (OSError, subprocess.SubprocessError):
        return None
    if diff.returncode != 0 or not diff.stdout.strip():
        return None
    try:
        identified = _run(["patch-id", "--stable"], stdin=diff.stdout)
    except (OSError, subprocess.SubprocessError):
        return None
    if identified.returncode != 0:
        return None
    line = identified.stdout.strip().splitlines()
    if not line:
        return None
    # With no "commit <sha>" header git emits just the patch-id.
    return line[0].split()[0] or None


def history_patch_ids(
    repo: Path, base: str, window: int = BASE_HISTORY_WINDOW
) -> dict[str, list[str]]:
    """Map patch-id -> newest-first commit shas in the last ``window`` commits.

    ``git log -p`` emits ``commit <sha>`` headers, which ``git patch-id`` turns
    into ``<patch-id> <sha>`` pairs in one pass. Merge commits are skipped: a
    merge has no single patch-id, and the cherry-pick target is a normal commit.
    """
    try:
        log = _run(
            ["log", "--no-merges", "-p", f"-{window}", "--format=commit %H", base],
            cwd=repo,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    if log.returncode != 0 or not log.stdout.strip():
        return {}
    try:
        identified = _run(["patch-id", "--stable"], stdin=log.stdout)
    except (OSError, subprocess.SubprocessError):
        return {}
    if identified.returncode != 0:
        return {}
    history: dict[str, list[str]] = {}
    for line in identified.stdout.splitlines():
        fields = line.split()
        if len(fields) >= 2:
            history.setdefault(fields[0], []).append(fields[1])
    return history


def state_for_pr(
    repo: Path,
    *,
    base_refs,
    head_refs,
    window: int = BASE_HISTORY_WINDOW,
    history_cache: dict | None = None,
) -> tuple[str, list[str]]:
    """``(state, equivalent_of)`` for one PR.

    ``state`` is :data:`STATE_EQUIVALENT` with the matching base shas,
    :data:`STATE_NEW` when the patch is not in the window (or the diff is
    empty), or :data:`STATE_UNKNOWN` when the checkout or a ref is unavailable.
    """
    root = repo_root(repo)
    if root is None:
        return STATE_UNKNOWN, []
    base = resolve_commit(root, base_refs)
    head = resolve_commit(root, head_refs)
    if not base or not head:
        return STATE_UNKNOWN, []

    cache = history_cache if history_cache is not None else {}
    key = (str(root), base, window)
    if key not in cache:
        cache[key] = history_patch_ids(root, base, window)
    history = cache[key]

    patch = diff_patch_id(root, base, head)
    if patch is None:
        return STATE_NEW, []
    matches = history.get(patch)
    if not matches:
        return STATE_NEW, []
    return STATE_EQUIVALENT, list(matches)
