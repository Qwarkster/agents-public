"""Remote ``agent/*`` branch hygiene: audit origin heads and delete only proven-safe refs.

The branch census in ``branches.py`` classifies *local* refs against ``main`` and
prunes only proven-safe local copies. This module is its remote counterpart: it
audits ``origin`` heads for one repository (the org repo), attaches an evidence
class to every head, and deletes only ``agent/*`` refs whose evidence proves the
content is already represented on the default branch.

Every remote head gets exactly one evidence class and one action:

``keep-protected``          ``main``/``master``; never deleted.
``out-of-scope``            a non-``agent/*`` ref (``feat/*``, ``harness/*``);
                            retained unless a caller explicitly widens scope.
``keep-open-pr``            the head of an OPEN PR (also the base of an OPEN PR's
                            stack, so a stacked child PR cannot be closed by
                            deleting its parent).
``keep-base``               the head is the ``baseRefName`` of an open PR.
``keep-unique``             unmerged commits with no PR, or a CLOSED PR whose
                            content is not proven contained.
``keep-closed-retained``    a CLOSED PR whose closure comment asks to keep the
                            branch for history.
``delete-pr-merged``        PR MERGED and the branch head matches (or is contained
                            in) the PR's merged head.
``delete-merged-pr-contained`` a historical MERGED PR plus uncontained lookalike
                            commits (squash/rebase); closed with the same content
                            on main. Rarely needed because squash merges land on
                            the default branch and classify as ``contained``.
``delete-contained``        unmerged commits, but every added path is byte-identical
                            in the default branch (squash-merge shape).
``delete-patch-equivalent`` every commit's patch already exists in the default
                            branch (``git cherry`` prints no ``+``).
``delete-superseded``       PR CLOSED and superseded by another merged PR (or
                            out-of-scope closure) with content contained in main.

``audit`` is read-only: it lists every remote head with its evidence class and
action. ``hygiene`` deletes only ``delete-*`` refs with
``git push origin --delete`` (never a force-push, never a history rewrite) and
returns the deleted/retained lists. ``run`` is the zero-LLM scheduler entry
point: it runs the audit, deletes safe refs, journals evidence to
``runtime/branch-hygiene/<date>.json`` and audits a compact summary row.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
import json
import re
import subprocess

from . import db

JOB_NAME = "branch-hygiene"
AUDIT_ACTION = "branch.hygiene"
REF_PREFIX = "refs/heads/agent"
PROTECTED = frozenset({"main", "master"})
DEFAULT_BASE = "main"
DEFAULT_REMOTE = "origin"
DEFAULT_REPO = "Qwarkster/agents"

DELETE_ACTIONS = frozenset(
    {
        "delete-pr-merged",
        "delete-merged-pr-contained",
        "delete-contained",
        "delete-patch-equivalent",
        "delete-superseded",
    }
)
KEEP_ACTIONS = frozenset(
    {
        "keep-protected",
        "out-of-scope",
        "keep-open-pr",
        "keep-base",
        "keep-unique",
        "keep-closed-retained",
    }
)

# Closure notes that explicitly ask for a branch to stay for history. The
# cleanup report (agents/ops/artifacts/2026-12-24-branch-cleanup-report.md)
# recorded this as the reason to retain minecraft-labyrinth-report.
KEEP_FOR_HISTORY = re.compile(r"keep (?:the )?branch for history|branch kept for history", re.IGNORECASE)
SUPERSEDED = re.compile(
    r"supersed|duplicate of|replaced by|rebased|restack|out-of-scope|out of scope|^n/?a\b",
    re.IGNORECASE,
)
SCRUBBED_PATHS = re.compile(r"(^|/)(agents/[^/]+/(notes|artifacts)|docs/(deploy|reports))(/|$)")


class HygieneError(RuntimeError):
    """Raised when the remote audit cannot run (missing repo or unreadable remote)."""


@dataclass
class Head:
    ref: str
    sha: str
    evidence: str
    action: str
    prs: list[dict] = field(default_factory=list)
    detail: str = ""

    @property
    def role(self) -> str:
        parts = self.ref.split("/")
        return parts[1] if len(parts) > 2 else "?"

    @property
    def delete(self) -> bool:
        return self.action in DELETE_ACTIONS

    def as_dict(self) -> dict:
        return {
            "ref": self.ref,
            "sha": self.sha,
            "role": self.role,
            "evidence": self.evidence,
            "action": self.action,
            "delete": self.delete,
            "detail": self.detail,
            "prs": self.prs,
        }


@dataclass
class Audit:
    repo: Path
    remote: str
    base: str
    base_sha: str
    heads: list[Head] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def select(self, actions=(), roles=()):
        wanted_actions = {a for a in actions if a}
        wanted_roles = {r.strip() for r in roles if r.strip()}
        rows = []
        for head in self.heads:
            if wanted_actions and head.action not in wanted_actions:
                continue
            if wanted_roles and head.role not in wanted_roles:
                continue
            rows.append(head)
        return rows

    @property
    def to_delete(self) -> list[Head]:
        return [head for head in self.heads if head.delete]

    @property
    def retained(self) -> list[Head]:
        return [head for head in self.heads if not head.delete]

    def summary(self) -> dict:
        by_action: dict[str, int] = {}
        for head in self.heads:
            by_action[head.action] = by_action.get(head.action, 0) + 1
        return {
            "heads": len(self.heads),
            "to_delete": len(self.to_delete),
            "retained": len(self.retained),
            "by_action": by_action,
        }

    def as_dict(self, *, include_prs: bool = True) -> dict:
        return {
            "repo": str(self.repo),
            "remote": self.remote,
            "base": self.base,
            "base_sha": self.base_sha,
            "summary": self.summary(),
            "heads": [head.as_dict() for head in self.heads],
            "notes": list(self.notes),
        }


def _git(repo: Path, args: list[str], timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _stdout(repo: Path, args: list[str], timeout: int = 120) -> str | None:
    try:
        completed = _git(repo, args, timeout=timeout)
    except (OSError, subprocess.SubprocessError, FileNotFoundError):
        return None
    return completed.stdout if completed.returncode == 0 else None


def _run(repo: Path, args: list[str], timeout: int = 180) -> tuple[int, str, str]:
    try:
        completed = _git(repo, args, timeout=timeout)
    except (OSError, subprocess.SubprocessError, FileNotFoundError) as exc:
        return 127, "", str(exc)
    return completed.returncode, completed.stdout, completed.stderr


def _load_json(raw: str | None) -> object | None:
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return None


def remote_heads(repo: Path, remote: str = DEFAULT_REMOTE, pattern: str = "agent/*") -> list[tuple[str, str]]:
    """``(short name, tip sha)`` for every head on ``remote``.

    Lists every head so non-``agent/*`` refs (``main``, ``feat/*``, ``harness/*``)
    are reported with their own evidence class and retained; ``pattern`` is kept
    for API compatibility and bounds nothing when it is the default.
    """
    result = _stdout(repo, ["ls-remote", "--heads", remote])
    if result is None:
        raise HygieneError(f"git ls-remote --heads {remote} failed in {repo}")
    heads = []
    for line in result.splitlines():
        sha, _, ref = line.partition("\t")
        if not sha or not ref or not ref.startswith("refs/heads/"):
            continue
        heads.append((ref[len("refs/heads/"):], sha.strip()))
    heads.sort(key=lambda item: item[0])
    return heads


def fetch_remote(repo: Path, remote: str = DEFAULT_REMOTE, timeout: int = 300) -> bool:
    """Refresh ``origin`` heads so local git objects back every API lookup."""
    code, _, _ = _run(
        repo,
        ["fetch", "--prune", "--no-tags", remote, "+refs/heads/*:refs/remotes/" + remote + "/*"],
        timeout=timeout,
    )
    return code == 0


def remote_branch_url(repo: str, ref: str) -> str:
    return f"https://github.com/{repo}/tree/{ref}"


def _gh_pr_list(repo_slug: str, state: str, timeout: int = 120) -> list[dict] | None:
    try:
        completed = subprocess.run(
            [
                "gh", "pr", "list", "-R", repo_slug, "--state", state,
                "--limit", "500",
                "--json", "number,state,mergedAt,headRefName,headRefOid,baseRefName,url,title",
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError, FileNotFoundError):
        return None
    if completed.returncode != 0:
        return None
    data = _load_json(completed.stdout or "[]")
    return data if isinstance(data, list) else None


def _pr_states(repo_slug: str) -> list[dict] | None:
    """Every PR in the repo (all states), or None when gh cannot answer."""
    rows: list[dict] = []
    for state in ("OPEN", "MERGED", "CLOSED"):
        chunk = _gh_pr_list(repo_slug, state)
        if chunk is None:
            return None
        rows.extend(chunk)
    return rows


def _pr_by_head(states: list[dict]) -> dict[str, list[dict]]:
    grouped: dict[str, list[dict]] = {}
    for pr in states:
        head = pr.get("headRefName")
        if head:
            grouped.setdefault(str(head), []).append(pr)
    for prs in grouped.values():
        prs.sort(key=lambda item: int(item.get("number") or 0), reverse=True)
    return grouped


def _open_pr_heads_and_bases(states: list[dict]) -> tuple[set[str], set[str]]:
    heads: set[str] = set()
    bases: set[str] = set()
    for pr in states:
        if str(pr.get("state") or "").upper() != "OPEN":
            continue
        head = pr.get("headRefName")
        base = pr.get("baseRefName")
        if head:
            heads.add(str(head))
        if base:
            bases.add(str(base))
    return heads, bases


def _pr_is_merged(pr: dict) -> bool:
    return str(pr.get("state") or "").upper() == "MERGED" and bool(pr.get("mergedAt"))


def _is_contained(repo: Path, base: str, sha: str) -> bool:
    """True when ``sha`` is an ancestor of ``base`` in the local object store."""
    if not sha or not base:
        return False
    completed = _git(repo, ["merge-base", "--is-ancestor", sha, base])
    return completed.returncode == 0


def _ahead_files(repo: Path, base: str, ref: str) -> list[str] | None:
    raw = _stdout(repo, ["diff", "--name-only", "--diff-filter=A", f"{base}...{ref}"])
    if raw is None:
        return None
    return [path for path in raw.splitlines() if path]


def _branch_added_files(repo: Path, base: str, ref: str) -> list[str] | None:
    """Paths the branch itself added: unique commits' changes, excluding base drift.

    ``base...ref`` compares the merge-base tree with the tip, so commits that
    landed on ``base`` after the branch forked appear as removals. A
    squash-landed branch needs the branch's own added paths regardless of that
    drift, so collect ``A`` paths from each commit unique to the branch.
    """
    commits = _stdout(repo, ["rev-list", f"{base}..{ref}"])
    if commits is None:
        return None
    added: list[str] = []
    seen: set[str] = set()
    for commit in commits.splitlines():
        commit = commit.strip()
        if not commit:
            continue
        raw = _stdout(repo, ["diff-tree", "--no-commit-id", "--name-only", "-r", "--root", "--diff-filter=A", commit])
        if raw is None:
            return None
        for path in raw.splitlines():
            if path and path not in seen:
                seen.add(path)
                added.append(path)
    return added


def _removed_files(repo: Path, base: str, ref: str) -> list[str] | None:
    raw = _stdout(repo, ["diff", "--name-only", "--diff-filter=D", f"{base}...{ref}"])
    if raw is None:
        return None
    return [path for path in raw.splitlines() if path]


def _base_blobs(repo: Path, base: str) -> set[str]:
    out = _stdout(repo, ["ls-tree", "-r", base])
    if out is None:
        return set()
    blobs: set[str] = set()
    for line in out.splitlines():
        meta, _, path = line.partition("\t")
        parts = meta.split()
        if len(parts) >= 3 and path:
            blobs.add(parts[2])
    return blobs


def _patch_equivalent(repo: Path, base: str, ref: str) -> bool:
    cherry = _stdout(repo, ["cherry", base, ref])
    if cherry is None:
        return False
    return not any(line.startswith("+") for line in cherry.splitlines())


def _added_content_present(repo: Path, base: str, ref: str, blobs: set[str]) -> tuple[bool, list[str]]:
    """Every path the ref adds exists in ``base`` with an identical blob.

    A path main removed later (the #1533 privacy scrub removed notes/artifacts
    and docs/deploy/reports) counts as scrubbed evidence when it matches
    ``SCRUBBED_PATHS`` and main no longer carries it.
    """
    added = _branch_added_files(repo, base, ref)
    if not added:
        added = _ahead_files(repo, base, ref) or []
    if not added:
        return False, []
    missing: list[str] = []
    scrubbed: list[str] = []
    for path in added:
        tip = _stdout(repo, ["rev-parse", f"{ref}:{path}"])
        blob = tip.strip() if tip else ""
        if blob and blob in blobs:
            continue
        if SCRUBBED_PATHS.search(path) and _stdout(repo, ["rev-parse", "--verify", "--quiet", f"{base}:{path}"]) in (None, ""):
            scrubbed.append(path)
            continue
        missing.append(path)
    return not missing, scrubbed


def _closure_note(repo_slug: str, number: int) -> str:
    try:
        completed = subprocess.run(
            [
                "gh", "pr", "view", str(number), "-R", repo_slug,
                "--json", "state,closedAt,body,comments",
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError, FileNotFoundError):
        return ""
    if completed.returncode != 0:
        return ""
    data = _load_json(completed.stdout)
    if not isinstance(data, dict):
        return ""
    chunks: list[str] = []
    for comment in data.get("comments") or []:
        if isinstance(comment, dict):
            chunks.append(str(comment.get("body") or ""))
    return "\n".join(chunks) + "\n" + str(data.get("body") or "")


def _other_merged_prs(prs: list[dict], exclude: int) -> list[dict]:
    return [
        pr for pr in prs
        if _pr_is_merged(pr) and int(pr.get("number") or 0) != exclude
    ]


def _classify(
    repo: Path,
    head: tuple[str, str],
    base: str,
    base_sha: str,
    states: list[dict],
    open_heads: set[str],
    open_bases: set[str],
    blobs: set[str],
    repo_slug: str = DEFAULT_REPO,
) -> Head:
    ref, sha = head
    short = ref
    if short in PROTECTED:
        return Head(short, sha, "protected", "keep-protected", detail="protected default branch")
    if not short.startswith("agent/"):
        return Head(short, sha, "non-agent", "out-of-scope", detail="non-agent/* ref retained unless in scope")

    prs = [p for p in states if str(p.get("headRefName") or "") == short]
    result = Head(short, sha, "unknown", "keep-unique", prs=[_brief(p) for p in prs])

    if short in open_heads:
        result.evidence = "pr-open"
        result.action = "keep-open-pr"
        result.detail = "head of an open PR"
        return result
    if short in open_bases:
        result.evidence = "pr-base"
        result.action = "keep-base"
        result.detail = "base of an open PR (stacked child protection)"
        return result

    merged = [pr for pr in prs if _pr_is_merged(pr)]
    closed = [
        pr for pr in prs
        if str(pr.get("state") or "").upper() == "CLOSED" and not pr.get("mergedAt")
    ]

    if merged:
        # PR MERGED with head match or containment.
        newest = max(merged, key=lambda item: int(item.get("number") or 0))
        head_oid = str(newest.get("headRefOid") or "")
        if head_oid and (head_oid == sha or _is_contained(repo, base, head_oid)):
            result.evidence = "pr-merged-head-match"
            result.action = "delete-pr-merged"
            result.detail = f"PR #{newest.get('number')} MERGED; head {head_oid[:7]} {'==' if head_oid == sha else 'contained in'} branch tip {sha[:7]}"
            return result
        if _is_contained(repo, base, sha):
            result.evidence = "pr-merged-contained"
            result.action = "delete-pr-merged"
            result.detail = f"PR #{newest.get('number')} MERGED; branch tip {sha[:7]} is an ancestor of {base}"
            return result
    if _is_contained(repo, base, sha):
        result.evidence = "ancestor"
        result.action = "delete-contained"
        result.detail = f"branch tip {sha[:7]} is an ancestor of {base} ({base_sha[:7]})"
        return result

    ahead = _stdout(repo, ["rev-list", "--count", f"{base}..{ref}"])
    ahead_count: int | None = None
    if ahead:
        try:
            ahead_count = int(ahead.strip())
        except ValueError:
            ahead_count = None

    if not prs:
        # Content-level proofs do not need a PR: squash-merged and rebased
        # heads leave lookalike commits whose bytes are already on main.
        if ahead_count == 0:
            result.evidence = "ancestor"
            result.action = "delete-contained"
            result.detail = f"no commits ahead of {base}"
            return result
        if not _is_contained(repo, base, sha):
            present, scrubbed = _added_content_present(repo, base, ref, blobs)
            if present:
                result.evidence = "content-present" + ("-scrubbed" if scrubbed else "")
                result.action = "delete-contained"
                result.detail = "every added path is byte-identical in main" + (
                    f"; scrubbed evidence: {', '.join(scrubbed[:5])}" if scrubbed else ""
                )
                return result
            if _patch_equivalent(repo, base, ref):
                result.evidence = "patch-equivalent"
                result.action = "delete-patch-equivalent"
                result.detail = f"every commit's patch already exists in {base}"
                return result
        result.evidence = "no-pr"
        result.action = "keep-unique"
        result.detail = f"{ahead_count if ahead_count is not None else '?'} unmerged commit(s), no PR; needs an owner verdict"
        return result

    # A merged historical PR plus remaining commits (squash/rebase lookalikes).
    if merged:
        if _patch_equivalent(repo, base, ref):
            result.evidence = "patch-equivalent"
            result.action = "delete-patch-equivalent"
            result.detail = f"PR #{max(merged, key=lambda item: int(item.get('number') or 0)).get('number')} MERGED; every commit's patch exists in {base}"
            return result
        present, scrubbed = _added_content_present(repo, base, ref, blobs)
        if present:
            result.evidence = "content-present" + ("-scrubbed" if scrubbed else "")
            result.action = "delete-contained"
            result.detail = "PR MERGED; every added path is byte-identical in main" + (
                f"; scrubbed evidence: {', '.join(scrubbed[:5])}" if scrubbed else ""
            )
            return result

    if closed:
        newest = max(closed, key=lambda item: int(item.get("number") or 0))
        number = int(newest.get("number") or 0)
        others = _other_merged_prs(prs, number)
        note = _closure_note(repo_slug, number) if number else ""
        if KEEP_FOR_HISTORY.search(note):
            result.evidence = "pr-closed-retained"
            result.action = "keep-closed-retained"
            result.detail = f"PR #{number} CLOSED; closure asks to keep the branch for history"
            return result
        contained = _is_contained(repo, base, sha)
        patch_eq = _patch_equivalent(repo, base, ref)
        present, scrubbed = _added_content_present(repo, base, ref, blobs)
        superseded = bool(SUPERSEDED.search(note)) or bool(others)
        if contained:
            result.evidence = "closed-superseded-contained" if superseded else "closed-contained"
            result.action = "delete-superseded"
            result.detail = f"PR #{number} CLOSED; branch tip is an ancestor of {base}"
            return result
        if present:
            result.evidence = ("closed-superseded-content-present" if superseded else "closed-content-present") + ("-scrubbed" if scrubbed else "")
            result.action = "delete-superseded"
            result.detail = f"PR #{number} CLOSED; every added path is byte-identical in main" + (
                f"; scrubbed evidence: {', '.join(scrubbed[:5])}" if scrubbed else ""
            )
            return result
        if patch_eq:
            result.evidence = "closed-superseded-patch-equivalent" if superseded else "closed-patch-equivalent"
            result.action = "delete-superseded"
            result.detail = f"PR #{number} CLOSED; patches already exist in {base}"
            return result
        if superseded:
            result.evidence = "closed-superseded-unproven"
            result.action = "keep-unique"
            result.detail = f"PR #{number} CLOSED superseded, but content is not proven contained in {base}"
            return result
        result.evidence = "pr-closed-unproven"
        result.action = "keep-unique"
        result.detail = f"PR #{number} CLOSED; content is not proven contained in {base}"
        return result

    result.evidence = "unknown"
    result.action = "keep-unique"
    result.detail = "no evidence class matched; retained"
    return result


def repo_slug_for(repo: Path) -> str:
    """Derive ``owner/name`` from the repo's origin URL, or the org default."""
    url = _stdout(repo, ["config", "--get", "remote.origin.url"])
    if url:
        text = url.strip()
        match = re.search(r"github\.com[:/]([^/]+/[^/.]+)(?:\.git)?$", text)
        if match:
            return match.group(1)
    return DEFAULT_REPO


def _brief(pr: dict) -> dict:
    return {
        "number": pr.get("number"),
        "state": pr.get("state"),
        "mergedAt": pr.get("mergedAt"),
        "headRefOid": pr.get("headRefOid"),
        "baseRefName": pr.get("baseRefName"),
        "url": pr.get("url"),
        "title": pr.get("title"),
    }


def audit(
    repo: Path,
    *,
    remote: str = DEFAULT_REMOTE,
    base: str = DEFAULT_BASE,
    repo_slug: str | None = None,
) -> Audit:
    """Classify every remote head with an evidence class; read-only."""
    repo = Path(repo)
    if not repo.is_dir():
        raise HygieneError(f"repository path does not exist: {repo}")
    base_sha = _stdout(repo, ["rev-parse", "--verify", f"{remote}/{base}^{{commit}}"])
    if not base_sha:
        base_sha = _stdout(repo, ["rev-parse", "--verify", f"{base}^{{commit}}"])
    if not base_sha:
        raise HygieneError(f"{remote}/{base} is not a commit in {repo}")
    base_sha = base_sha.strip()
    fetch_remote(repo, remote)
    heads = remote_heads(repo, remote)
    # Always include main even if the pattern missed it so it is listed retained.
    if not any(name == base for name, _ in heads):
        main_sha = _stdout(repo, ["rev-parse", "--verify", f"{remote}/{base}"])
        if main_sha:
            heads.insert(0, (base, main_sha.strip()))
    slug = repo_slug or repo_slug_for(repo)
    states = _pr_states(slug)
    notes: list[str] = []
    if states is None:
        notes.append("gh unavailable: PR state is unknown, so nothing was marked safe to delete")
        states = []
    open_heads, open_bases = _open_pr_heads_and_bases(states)
    blobs = _base_blobs(repo, base_sha)
    rows = [
        _classify(repo, head, base_sha, base_sha, states, open_heads, open_bases, blobs, slug)
        for head in heads
    ]
    rows.sort(key=lambda row: (row.role, row.ref))
    return Audit(repo=repo, remote=remote, base=base, base_sha=base_sha, heads=rows, notes=notes)


def delete_remote_refs(
    repo: Path,
    audit_result: Audit,
    rows: list[Head] | None = None,
    *,
    apply: bool = False,
    remote: str | None = None,
) -> dict:
    """Delete safe remote refs one push at a time; never a force-push."""
    repo = Path(repo)
    remote = remote or audit_result.remote
    selected = rows if rows is not None else audit_result.to_delete
    deleted: list[dict] = []
    refused: list[dict] = []
    for head in selected:
        if not head.delete or head.ref in PROTECTED or not head.ref.startswith("agent/"):
            refused.append({**head.as_dict(), "reason": "not a safe agent/* ref"})
            continue
        if not apply:
            deleted.append({**head.as_dict(), "deleted": False, "dry_run": True})
            continue
        # Re-check the tip right before deleting: a push that landed after the
        # audit must not be silently deleted.
        current = _stdout(repo, ["ls-remote", "--heads", remote, head.ref])
        live_sha = ""
        if current:
            first = current.strip().splitlines()[0] if current.strip() else ""
            live_sha = first.split("\t", 1)[0].strip()
        if live_sha and live_sha != head.sha:
            refused.append({**head.as_dict(), "reason": f"tip moved: audited {head.sha[:7]} now {live_sha[:7]}"})
            continue
        code, _, stderr = _run(repo, ["push", remote, "--delete", f"refs/heads/{head.ref}"])
        if code != 0:
            refused.append({**head.as_dict(), "reason": (stderr or f"git push exit {code}").strip()})
            continue
        after = _stdout(repo, ["ls-remote", "--heads", remote, head.ref])
        if after and after.strip():
            refused.append({**head.as_dict(), "reason": "ref still exists after delete"})
            continue
        deleted.append({**head.as_dict(), "deleted": True})
    return {
        "repo": str(repo),
        "remote": remote,
        "applied": apply,
        "deleted": deleted,
        "refused": refused,
    }


def hygiene(
    repo: Path,
    *,
    remote: str = DEFAULT_REMOTE,
    base: str = DEFAULT_BASE,
    repo_slug: str | None = None,
    apply: bool = False,
) -> dict:
    """Audit and delete only proven-safe remote ``agent/*`` heads."""
    result = audit(repo, remote=remote, base=base, repo_slug=repo_slug)
    deletion = delete_remote_refs(Path(repo), result, apply=apply)
    return {
        **result.as_dict(),
        "applied": apply,
        "dry_run": not apply,
        "deleted": deletion["deleted"],
        "refused": deletion["refused"],
        "plan_count": len(result.to_delete),
    }


def _message(
    conn,
    org,
    settings,
    result: dict,
    journal_path: Path,
    now: datetime | None = None,
) -> str | None:
    """Queue the deleted/retained report to ``main`` when this run deleted refs.

    No-op runs finish silently with the audit row and journal alone.
    """
    if not any(row.get("deleted") for row in result["deleted"]):
        return None
    from .inbox import Mailbox, enqueue
    from .models import Envelope

    deleted = [row["ref"] for row in result["deleted"] if row.get("deleted")]
    retained = [
        {"ref": row["ref"], "action": row["action"], "detail": row["detail"]}
        for row in result["heads"]
        if not row.get("delete")
    ]
    body = (
        "Weekly branch hygiene on Qwarkster/agents deleted only proven-safe agent/* heads.\n"
        f"Deleted ({len(deleted)}):\n"
        + "".join(f"- {ref}\n" for ref in deleted)
        + f"Retained ({len(result['retained'])}):\n"
        + "".join(f"- {row['ref']}: {row['action']} ({row['detail']})\n" for row in retained)
        + f"Evidence journal: {journal_path}\n"
        + "No force-push or history rewrite; main, open-PR heads and stacked bases were retained."
    )
    envelope = Envelope.from_dict(
        {
            "to": "main",
            "from": "ops",
            "type": "report",
            "subject": f"Branch hygiene: deleted {len(deleted)} stale agent/* branch(es) on Qwarkster/agents",
            "body": body,
            "priority": "low",
        }
    )
    return enqueue(
        conn,
        envelope,
        Mailbox(settings.mail_dir),
        agents=list(org.agents),
        org=org,
    )


def run(conn, org, settings, now: datetime | None = None) -> dict:
    """Scheduler entry point for the ``branch-hygiene`` zero-LLM job."""
    home = Path(settings.home)
    result = hygiene(home, apply=True)
    stamp = (now or db.utcnow()).strftime("%Y-%m-%d")
    out_dir = home / "runtime" / "branch-hygiene"
    out_dir.mkdir(parents=True, exist_ok=True)
    journal_path = out_dir / f"{stamp}.json"
    journal_path.write_text(
        json.dumps(
            {
                "ts": db.iso(now or db.utcnow()),
                **result,
            },
            indent=2,
            sort_keys=True,
        ) + "\n",
        encoding="utf-8",
    )
    deleted = [row["ref"] for row in result["deleted"] if row.get("deleted")]
    kept = [row["ref"] for row in result["heads"] if not row.get("delete")]
    message_id = _message(conn, org, settings, result, journal_path, now=now)
    summary = {
        "job": JOB_NAME,
        "heads": result["summary"]["heads"],
        "to_delete": result["summary"]["to_delete"],
        "deleted": deleted,
        "retained": kept,
        "refused": len(result["refused"]),
        "journal": str(journal_path),
        "applied": True,
        "nothing_to_delete": not deleted,
        "message_id": message_id,
    }
    db.audit(conn, JOB_NAME, AUDIT_ACTION, None, summary)
    return summary
