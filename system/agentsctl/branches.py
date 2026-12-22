"""Local ``agent/**`` branch census and provable-safe prune.

Born from the 2026-11-28 branch pile: the org root carried 841 local
``agent/**`` refs while ``origin`` held 22 heads, and ``agentsctl status``
showed only 315 of them because that listing is a PR-triage subset (it skips
branches with an open/merged PR, branches younger than a day and branches
checked out in a worktree). Nothing was wrong with git; the debt was simply
never counted, and deleting 800-odd refs by hand invites a mistake.

This module counts and classifies every ref from git objects alone. Each
verdict answers one question: "does this ref carry content the base lacks?"

``ancestor``          ``git rev-list --count base..ref`` is 0 -- the tip is in
                      the base's history.
``behind-only``       ``git diff base...ref`` is empty: the ref changed nothing
                      relative to its merge-base (revert-of-a-revert, empty
                      commits, or a tip that only predates the base).
``patch-equivalent``  every commit unique to the ref already exists in the base
                      by patch id (``git cherry`` prints no ``+``). This is the
                      normal shape after a rebase or a cherry-pick.
``content-present``   every path the ref adds already exists in the base tree
                      with the identical blob. Squash merges change the commit
                      but not the file bytes, so the file lands here while
                      ``git cherry`` still prints ``+``.
``unique``            at least one commit or blob is not in the base. Never
                      deleted automatically: it needs an owner verdict.

A ref registered to a worktree is reported ``held`` regardless of verdict,
because git refuses to delete a checked-out branch and the worktree may be in
use. ``prune`` therefore only ever deletes ``safe`` refs that are unheld.
"""

from __future__ import annotations

import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

REF_PATTERN = "refs/heads/agent"
PROTECTED = frozenset({"main", "master"})
SAFE_VERDICTS = ("ancestor", "behind-only", "patch-equivalent", "content-present")
VERDICTS = (*SAFE_VERDICTS, "unique")
DEFAULT_BASE = "main"
DEFAULT_WORKERS = 8


class BranchError(RuntimeError):
    """Raised when the census cannot run (missing repo or base)."""


@dataclass
class Verdict:
    ref: str
    sha: str
    verdict: str
    ahead: int = 0
    added: int = 0
    added_present: int = 0
    worktree: str | None = None
    worktree_live: bool = False

    @property
    def role(self) -> str:
        parts = self.ref.split("/")
        return parts[1] if len(parts) > 2 else "?"

    @property
    def held(self) -> bool:
        return self.worktree is not None

    @property
    def safe(self) -> bool:
        return self.verdict in SAFE_VERDICTS

    def as_dict(self) -> dict:
        return {
            "ref": self.ref,
            "sha": self.sha,
            "role": self.role,
            "verdict": self.verdict,
            "ahead": self.ahead,
            "added": self.added,
            "added_present": self.added_present,
            "worktree": self.worktree,
            "worktree_live": self.worktree_live,
            "held": self.held,
            "safe": self.safe,
        }


@dataclass
class Census:
    repo: Path
    base: str
    base_sha: str
    refs: list[Verdict] = field(default_factory=list)

    @property
    def counts(self) -> dict:
        counts = {name: 0 for name in VERDICTS}
        for row in self.refs:
            counts[row.verdict] += 1
        return counts

    def select(self, roles=(), safe_only: bool = False, held: bool | None = None) -> list[Verdict]:
        wanted = {role.strip() for role in roles if role.strip()}
        rows = []
        for row in self.refs:
            if wanted and row.role not in wanted:
                continue
            if safe_only and not row.safe:
                continue
            if held is not None and row.held is not held:
                continue
            rows.append(row)
        return rows

    def summary(self, roles=(), held: bool | None = None) -> dict:
        rows = self.select(roles, held=held)
        by_verdict = {name: 0 for name in VERDICTS}
        by_role: dict[str, dict] = {}
        for row in rows:
            by_verdict[row.verdict] += 1
            bucket = by_role.setdefault(
                row.role, {"verdicts": {name: 0 for name in VERDICTS}, "held": 0}
            )
            bucket["verdicts"][row.verdict] += 1
            if row.held:
                bucket["held"] += 1
        return {
            "total": len(rows),
            "by_verdict": by_verdict,
            "by_role": by_role,
            "held": sum(1 for row in rows if row.held),
            "safe_unheld": sum(1 for row in rows if row.safe and not row.held),
        }

    def as_dict(self, roles=(), held: bool | None = None) -> dict:
        rows = self.select(roles, held=held)
        return {
            "repo": str(self.repo),
            "base": self.base,
            "base_sha": self.base_sha,
            "summary": self.summary(roles, held),
            "safe": [row.as_dict() for row in rows if row.safe and not row.held],
            "held": [row.as_dict() for row in rows if row.held],
            "unique": [row.as_dict() for row in rows if row.verdict == "unique"],
        }


def _git(repo: Path, args: list[str], timeout: int = 300) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _stdout(repo: Path, args: list[str], timeout: int = 300) -> str | None:
    try:
        completed = _git(repo, args, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    return completed.stdout if completed.returncode == 0 else None


def resolve_base(repo: Path, base: str) -> str:
    sha = _stdout(repo, ["rev-parse", "--verify", f"{base}^{{commit}}"])
    if not sha:
        raise BranchError(f"{base!r} is not a commit in {repo}")
    return sha.strip()


def list_agent_refs(repo: Path, pattern: str = REF_PATTERN) -> list[tuple[str, str]]:
    """``(short name, tip sha)`` for every ref matching ``pattern``."""
    out = _stdout(repo, ["for-each-ref", "--format=%(refname:short)%09%(objectname)", pattern])
    if out is None:
        raise BranchError(f"git for-each-ref failed in {repo}")
    refs = []
    for line in out.splitlines():
        name, _, sha = line.partition("\t")
        name = name.strip()
        if name and sha.strip():
            refs.append((name, sha.strip()))
    return refs


def worktree_holders(repo: Path) -> dict[str, dict]:
    """Branch -> worktree record for every registered worktree.

    A registration blocks ``git branch -d`` even when the directory is gone, so
    both live and missing paths are reported; ``live`` says which.
    """
    out = _stdout(repo, ["worktree", "list", "--porcelain"])
    if out is None:
        return {}
    holders: dict[str, dict] = {}
    path = None
    for line in out.splitlines():
        if line.startswith("worktree "):
            path = line.split(" ", 1)[1].strip()
        elif line.startswith("branch ") and path:
            branch = line.split(" ", 1)[1].strip()
            if branch.startswith("refs/heads/"):
                branch = branch[len("refs/heads/"):]
            holders[branch] = {"path": path, "live": Path(path).is_dir()}
    return holders


def _base_blobs(repo: Path, base: str) -> set[str]:
    out = _stdout(repo, ["ls-tree", "-r", base])
    if out is None:
        return set()
    blobs = set()
    for line in out.splitlines():
        meta, _, path = line.partition("\t")
        parts = meta.split()
        if len(parts) >= 3 and path:
            blobs.add(parts[2])
    return blobs


def _classify(repo: Path, base: str, ref: str, sha: str, holders: dict, blobs: set[str]) -> Verdict:
    ahead_raw = _stdout(repo, ["rev-list", "--count", f"{base}..{ref}"])
    ahead = int(ahead_raw.strip()) if ahead_raw and ahead_raw.strip().isdigit() else 0
    holder = holders.get(ref)
    row = Verdict(
        ref=ref,
        sha=sha,
        verdict="ancestor" if ahead == 0 else "unique",
        ahead=ahead,
        worktree=holder["path"] if holder else None,
        worktree_live=bool(holder and holder["live"]),
    )
    if ahead == 0:
        return row
    if _git(repo, ["diff", "--quiet", f"{base}...{ref}"]).returncode == 0:
        row.verdict = "behind-only"
        return row
    cherry = _stdout(repo, ["cherry", base, ref])
    if cherry is not None and not any(line.startswith("+") for line in cherry.splitlines()):
        row.verdict = "patch-equivalent"
        return row
    added_raw = _stdout(repo, ["diff", "--name-only", "--diff-filter=A", f"{base}...{ref}"]) or ""
    added = [path for path in added_raw.splitlines() if path]
    row.added = len(added)
    if added and blobs:
        present = 0
        for path in added:
            tip = _stdout(repo, ["rev-parse", f"{ref}:{path}"])
            if tip and tip.strip() in blobs:
                present += 1
        row.added_present = present
        if present == len(added):
            row.verdict = "content-present"
    return row


def census(
    repo: Path,
    base: str = DEFAULT_BASE,
    *,
    pattern: str = REF_PATTERN,
    workers: int = DEFAULT_WORKERS,
) -> Census:
    """Classify every local ref under ``pattern`` against ``base``."""
    repo = Path(repo)
    if not repo.is_dir():
        raise BranchError(f"repository path does not exist: {repo}")
    base_sha = resolve_base(repo, base)
    refs = [(name, sha) for name, sha in list_agent_refs(repo, pattern) if name not in PROTECTED]
    holders = worktree_holders(repo)
    blobs = _base_blobs(repo, base)
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        rows = list(
            pool.map(lambda item: _classify(repo, base, item[0], item[1], holders, blobs), refs)
        )
    rows.sort(key=lambda row: (row.role, row.ref))
    return Census(repo=repo, base=base, base_sha=base_sha, refs=rows)


def prune(repo: Path, rows: list[Verdict], *, apply: bool = False) -> dict:
    """Delete ``safe``, unheld refs. Refuses anything else by construction."""
    repo = Path(repo)
    deleted: list[dict] = []
    refused: list[dict] = []
    for row in rows:
        if row.ref in PROTECTED or not row.safe or row.held:
            refused.append({**row.as_dict(), "reason": "not safe and unheld"})
            continue
        if not apply:
            deleted.append({**row.as_dict(), "deleted": False})
            continue
        current = _stdout(repo, ["rev-parse", "--verify", "--quiet", f"refs/heads/{row.ref}"])
        if not current or current.strip() != row.sha:
            refused.append({**row.as_dict(), "reason": "tip moved after the census"})
            continue
        # ``-d`` refuses a squash-landed ref that is not an ancestor; the
        # verdict above is the proof that makes ``-D`` safe here.
        flag = "-d" if row.verdict == "ancestor" else "-D"
        completed = _git(repo, ["branch", flag, row.ref])
        if completed.returncode != 0:
            failed = _git(repo, ["branch", "-D", row.ref])
            if failed.returncode != 0:
                refused.append(
                    {
                        **row.as_dict(),
                        "reason": (failed.stderr or completed.stderr or "git branch failed").strip(),
                    }
                )
                continue
        still_there = _git(repo, ["rev-parse", "--verify", "--quiet", f"refs/heads/{row.ref}"])
        if still_there.returncode == 0:
            refused.append({**row.as_dict(), "reason": "ref still exists after delete"})
            continue
        deleted.append({**row.as_dict(), "deleted": True, "flag": flag})
    return {
        "repo": str(repo),
        "applied": apply,
        "deleted": deleted,
        "refused": refused,
    }
