"""Per-task git worktrees.

A task thread gets its own checkout and branch so several agents can work in one
repository without fighting over a working tree. Worktrees are created before the
agent starts and reused by follow-up messages on the same thread.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .config import ProjectConfig, Settings

DEFAULT_BRANCH = "agent/{agent}/{task}"
DEFAULT_MAX_PER_AGENT = 20
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
# Private worktrees live at agents/<agent>/worktrees/<task> inside the org repo.
PRIVATE_PATH_RE = re.compile(r"^agents/(?P<agent>[^/]+)/worktrees/(?P<task>[^/]+)$")
AGE_RE = re.compile(r"^(?P<value>\d+)(?P<unit>[hdw])$")
PROTECTED_BRANCHES = frozenset({"main", "master"})
CHECKPOINT_COMMIT_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
# Git/sandbox errors that mean "this cannot be done inside the run sandbox".
SANDBOX_MARKERS = (
    "Read-only file system",
    "Device or resource busy",
    "could not create directory of '.git/worktrees",
    "failed to delete '.git/worktrees",
)
# git refuses ``clone --reference`` when the reference repo is itself shallow:
# "fatal: reference repository '<path>' is shallow". The org clone on home is
# shallow, so that case needs a plain clone instead (SI-103).
SHALLOW_REFERENCE_MARKERS = ("reference repository", "is shallow")


class WorktreeError(RuntimeError):
    """Raised when a worktree cannot be created or removed."""


@dataclass
class Worktree:
    repo: Path
    path: Path
    branch: str
    created: bool
    # "worktree" is a git worktree of the shared repo; "clone" is the clone
    # fallback used when .git/worktrees is read-only.
    mode: str = "worktree"
    # For mode="clone": "reference" shares objects with the org repo, "plain" is
    # the --no-hardlinks clone used when the org repo is shallow (SI-103).
    clone_kind: str = ""


def sandbox_blocked(text: str | None) -> bool:
    """True when ``text`` is the sandbox refusing a worktree operation."""
    blob = text or ""
    return any(marker in blob for marker in SANDBOX_MARKERS)


def fallback_allowed(completed: subprocess.CompletedProcess) -> bool:
    """True when a failed ``git worktree add`` was the sandbox, not a bad ref.

    Factored out so the decision is testable without a read-only ``.git``.
    """
    return completed.returncode != 0 and sandbox_blocked(completed.stderr)


def shallow_reference(text: str | None) -> bool:
    """True when git refused ``--reference`` because the reference repo is shallow."""
    blob = (text or "").lower()
    return all(marker in blob for marker in SHALLOW_REFERENCE_MARKERS)


def git(repo: Path, args: list[str], timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def repo_root(path: Path) -> Path | None:
    try:
        completed = git(path, ["rev-parse", "--show-toplevel"])
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    return Path(completed.stdout.strip()).resolve()


#: Repo-local identity for a project/worktree that has none configured, so a
#: plain ``git commit`` does not fail with ``Author identity unknown``.
DEFAULT_GIT_NAME = "agentsctl"
DEFAULT_GIT_EMAIL = "agentsctl@localhost"


def ensure_git_identity(path: Path, *, name: str = DEFAULT_GIT_NAME, email: str = DEFAULT_GIT_EMAIL) -> bool:
    """Set repo-local ``user.name`` / ``user.email`` only when git has none.

    An existing configured identity (repo-local or global) is preserved; a
    repo without one gets the defaults. Returns True when a key was written.
    """
    changed = False
    for key, value in (("user.name", name), ("user.email", email)):
        current = git(path, ["config", "--get", key])
        if current.returncode == 0 and current.stdout.strip():
            continue
        updated = git(path, ["config", "--local", key, value])
        if updated.returncode == 0:
            changed = True
    return changed


def has_commits(repo: Path) -> bool:
    return git(repo, ["rev-parse", "--verify", "HEAD"]).returncode == 0


def branch_exists(repo: Path, branch: str) -> bool:
    return git(repo, ["show-ref", "--verify", "--quiet", f"refs/heads/{branch}"]).returncode == 0


def slug_for(message) -> str:
    return str(message["id"]).replace("_", "-").lower()


def branch_for(project: ProjectConfig | None, agent: str, message) -> str:
    template = (project.branch_prefix if project and project.branch_prefix else DEFAULT_BRANCH)
    try:
        return template.format(agent=agent, task=slug_for(message))
    except (KeyError, IndexError, ValueError) as exc:
        raise WorktreeError(f"invalid branch_prefix {template!r}: {exc}") from exc


def root_dir(settings: Settings, project: ProjectConfig | None, repo: Path) -> Path:
    if project is not None and project.worktrees:
        path = Path(project.worktrees).expanduser()
        return path if path.is_absolute() else (settings.home / path).resolve()
    return repo.parent / f"{repo.name}.worktrees"


def _registered(repo: Path, path: Path) -> bool:
    completed = git(repo, ["worktree", "list", "--porcelain"])
    if completed.returncode != 0:
        return False
    wanted = str(path.resolve())
    for line in completed.stdout.splitlines():
        if line.startswith("worktree ") and line[len("worktree ") :] == wanted:
            return True
    return False


def ensure(settings: Settings, project: ProjectConfig | None, agent: str, message) -> Worktree | None:
    """Return the worktree for this message, creating it if needed.

    Returns ``None`` when the project has no repository path; raises when a
    repository is configured but the worktree cannot be prepared, because running
    two agents in one checkout is the failure mode this exists to prevent.
    """
    if project is None or not project.path:
        return None
    configured = project.workdir(settings.home)
    if configured is None or not configured.exists():
        return None
    repo = repo_root(configured)
    if repo is None:
        return None
    if not has_commits(repo):
        raise WorktreeError(f"repository has no commits yet: {repo}")

    keys = message.keys() if hasattr(message, "keys") else []
    stored_path = message["worktree"] if "worktree" in keys else None
    stored_branch = message["branch"] if "branch" in keys else None
    branch = stored_branch or branch_for(project, agent, message)
    path = Path(stored_path) if stored_path else root_dir(settings, project, repo) / slug_for(message)

    if path.is_dir():
        if _registered(repo, path):
            ensure_git_identity(path)
            return Worktree(repo=repo, path=path, branch=branch, created=False)
        raise WorktreeError(f"path exists but is not a worktree of {repo}: {path}")

    path.parent.mkdir(parents=True, exist_ok=True)
    if branch_exists(repo, branch):
        completed = git(repo, ["worktree", "add", str(path), branch])
    else:
        base = project.worktree_base or "HEAD"
        if git(repo, ["rev-parse", "--verify", base]).returncode != 0:
            raise WorktreeError(f"worktree base ref does not exist: {base}")
        completed = git(repo, ["worktree", "add", "-b", branch, str(path), base])
    if completed.returncode != 0:
        raise WorktreeError(completed.stderr.strip() or f"git worktree add failed ({completed.returncode})")
    ensure_git_identity(path)
    return Worktree(repo=repo, path=path, branch=branch, created=True)


def private_path(settings: Settings, agent: str, task: str) -> Path:
    return (settings.home / "agents" / agent / "worktrees" / task).resolve()


def _clone_branch(path: Path) -> str | None:
    """Current branch when ``path`` is a standalone clone, ``None`` otherwise."""
    if not (path / ".git").exists():
        return None
    completed = git(path, ["rev-parse", "--show-toplevel"])
    if completed.returncode != 0:
        return None
    if Path(completed.stdout.strip()).resolve() != path.resolve():
        return None
    current = git(path, ["branch", "--show-current"])
    return current.stdout.strip() if current.returncode == 0 else ""


def standalone_clone(path: Path) -> bool:
    """True when ``path`` is a standalone clone root, not a linked worktree."""
    if not (path / ".git").is_dir():
        return False
    completed = git(path, ["rev-parse", "--show-toplevel"])
    if completed.returncode != 0:
        return False
    try:
        return Path(completed.stdout.strip()).resolve() == Path(path).resolve()
    except OSError:
        return False


def clone_source(repo: Path, base: str) -> tuple[str, str]:
    """Return ``(source, ref)`` for cloning ``base``.

    ``origin/main`` clones the remote URL so the checkout starts at the published
    tip; a local ref (``main``) clones the repo itself.
    """
    remote, _, rest = base.partition("/")
    if rest and remote in {"origin", "upstream"}:
        url = git(repo, ["remote", "get-url", remote])
        if url.returncode == 0 and url.stdout.strip():
            return url.stdout.strip(), rest
    return str(repo), base


def reference_clone(repo: Path, path: Path, branch: str, base: str) -> Worktree:
    """Private checkout that writes no ``.git/worktrees``.

    Used when the run sandbox mounts the org repo's ``.git/worktrees`` read-only.
    The clone shares objects with ``repo`` via ``--reference``; git refuses that
    when ``repo`` is shallow, so that failure retries as a plain
    ``--no-hardlinks`` clone and ``clone_kind`` reports which one ran. Raises
    with a copy-pasteable command when neither clone can be made.
    """
    source, ref = clone_source(repo, base)
    command = [
        "clone", "--reference", str(repo), "--single-branch",
        "-b", ref, source, str(path),
    ]
    clone_kind = "reference"
    completed = git(repo, command, timeout=600)
    if completed.returncode != 0 and shallow_reference(completed.stderr):
        shutil.rmtree(path, ignore_errors=True)
        command = ["clone", "--no-hardlinks", "--single-branch", "-b", ref, source, str(path)]
        clone_kind = "plain"
        completed = git(repo, command, timeout=600)
    if completed.returncode != 0:
        shutil.rmtree(path, ignore_errors=True)
        raise WorktreeError(
            f"{completed.stderr.strip() or 'git clone failed'}; "
            f"run by hand: {shlex.join(['git', *command])}"
        )

    if branch_exists(repo, branch):
        fetched = git(path, ["fetch", str(repo), f"refs/heads/{branch}"])
        if fetched.returncode != 0:
            shutil.rmtree(path, ignore_errors=True)
            raise WorktreeError(fetched.stderr.strip() or f"could not fetch {branch}")
        checkout = git(path, ["checkout", "-B", branch, "FETCH_HEAD"])
    else:
        checkout = git(path, ["checkout", "-b", branch])
    if checkout.returncode != 0:
        shutil.rmtree(path, ignore_errors=True)
        raise WorktreeError(checkout.stderr.strip() or f"could not check out {branch}")
    ensure_git_identity(path)
    return Worktree(repo=path, path=path, branch=branch, created=True, mode="clone", clone_kind=clone_kind)


def clone_kind(path: Path) -> str:
    """How a standalone clone shares objects: ``reference`` or ``plain``."""
    alternates = path / ".git" / "objects" / "info" / "alternates"
    return "reference" if alternates.exists() else "plain"


def _private_guard(info: Worktree) -> Worktree:
    """Refuse a private checkout that is not on its own ``agent/<agent>/<task>`` branch.

    A run that cannot get a private checkout must fail loudly: handing back the
    shared checkout (or a clone parked on ``main``) is how a commit reaches main
    (SI-103).
    """
    if info.branch in PROTECTED_BRANCHES:
        raise WorktreeError(f"refusing a private checkout on protected branch {info.branch}")
    current = git(info.path, ["branch", "--show-current"])
    name = current.stdout.strip() if current.returncode == 0 else ""
    if name != info.branch:
        raise WorktreeError(
            f"private checkout {info.path} is on {name or '(detached HEAD)'}, "
            f"expected {info.branch}; refusing to hand it back"
        )
    ensure_git_identity(info.path)
    return info


def private(settings: Settings, agent: str, task: str, base: str = "origin/main") -> Worktree:
    """Create or reuse a checkout owned by one run: ``agents/<agent>/worktrees/<task>``.

    Org-repo work has no project worktree, so runs otherwise commit in the shared
    root whose branch HEAD other runs switch underneath them. When the run sandbox
    makes the shared repo's ``.git/worktrees`` read-only, the checkout is a
    clone of ``base`` instead (sharing objects with the org repo unless that repo
    is shallow) and the returned ``mode``/``clone_kind`` say so. Every return
    path is guarded: a checkout not on ``agent/<agent>/<task>`` raises rather
    than letting the run commit into a shared branch.
    """
    for label, value in (("agent", agent), ("task", task)):
        if not isinstance(value, str) or not SLUG_RE.match(value):
            raise WorktreeError(
                f"invalid {label} slug {value!r}; use lower-case letters, digits and dashes"
            )
    repo = repo_root(settings.home)
    if repo is None:
        raise WorktreeError(f"{settings.home} is not a git repository")
    branch = f"agent/{agent}/{task}"
    path = private_path(settings, agent, task)
    if path.is_dir():
        if _registered(repo, path):
            return _private_guard(Worktree(repo=repo, path=path, branch=branch, created=False))
        cloned = _clone_branch(path)
        if cloned is not None:
            if not cloned:
                checkout = git(path, ["checkout", "-b", branch])
                if checkout.returncode != 0:
                    raise WorktreeError(checkout.stderr.strip() or f"clone at {path} has a detached HEAD")
                cloned = branch
            if cloned != branch:
                raise WorktreeError(f"clone at {path} is on {cloned}, expected {branch}")
            return _private_guard(
                Worktree(
                    repo=path,
                    path=path,
                    branch=branch,
                    created=False,
                    mode="clone",
                    clone_kind=clone_kind(path),
                )
            )
        raise WorktreeError(f"path exists but is not a worktree of {repo}: {path}")
    cap = max_per_agent(settings)
    usage = agent_usage(repo, agent)
    if usage["count"] >= cap:
        raise WorktreeError(
            f"worktree cap reached for {agent}: {usage['count']} existing "
            f"({usage['bytes']} bytes) >= max_per_agent={cap}; "
            "prune or remove a worktree under agents/<agent>/worktrees first"
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    branch_was_new = not branch_exists(repo, branch)
    if branch_was_new:
        if git(repo, ["rev-parse", "--verify", base]).returncode != 0:
            raise WorktreeError(f"worktree base ref does not exist: {base}")
        completed = git(repo, ["worktree", "add", "-b", branch, str(path), base])
    else:
        completed = git(repo, ["worktree", "add", str(path), branch])
    if completed.returncode == 0:
        return _private_guard(Worktree(repo=repo, path=path, branch=branch, created=True))
    if not fallback_allowed(completed):
        raise WorktreeError(completed.stderr.strip() or "git worktree add failed")

    # The failed add may already have created the branch ref; a clone creates it.
    if branch_was_new and branch_exists(repo, branch):
        git(repo, ["branch", "-D", branch])
    return _private_guard(reference_clone(repo, path, branch, base))


def record_active_run(conn, agent: str, path: Path, branch: str) -> dict | None:
    """Record a private worktree on the active run's message refs.

    An untagged org-repo task has no message worktree, so the agent works in
    ``agents/<agent>/worktrees/<task>`` while the run cwd stays the shared
    checkout. Recording the path lets the supervisor run a cwd-less ``verify``
    there, including on a retried run (the refs are row-durable). Returns
    ``{"run_id", "message_id", "path"}`` on success, ``None`` outside a run.
    """
    from . import db

    if not agent:
        return None
    row = conn.execute(
        "SELECT id, message_id FROM runs WHERE agent = ? AND status = 'running'"
        " ORDER BY started_at DESC, id DESC LIMIT 1",
        (agent,),
    ).fetchone()
    if row is None or not row["message_id"]:
        return None
    message = conn.execute(
        "SELECT refs_json FROM messages WHERE id = ?", (row["message_id"],)
    ).fetchone()
    if message is None:
        return None
    refs = db.loads(message["refs_json"], {})
    if not isinstance(refs, dict):
        refs = {}
    recorded = str(Path(path).expanduser().resolve())
    if refs.get("private_worktree") == recorded and refs.get("private_worktree_branch") == branch:
        return {"run_id": row["id"], "message_id": row["message_id"], "path": recorded}
    refs["private_worktree"] = recorded
    refs["private_worktree_branch"] = branch
    conn.execute(
        "UPDATE messages SET refs_json = ? WHERE id = ?",
        (db.dumps(refs), row["message_id"]),
    )
    db.audit(
        conn,
        agent,
        "worktree.private",
        row["id"],
        {"path": recorded, "branch": branch, "message_id": row["message_id"]},
    )
    return {"run_id": row["id"], "message_id": row["message_id"], "path": recorded}


def remove(repo: Path, path: Path, branch: str | None = None, delete_branch: bool = False) -> None:
    completed = git(repo, ["worktree", "remove", "--force", str(path)])
    if completed.returncode != 0 and path.exists():
        raise WorktreeError(completed.stderr.strip() or "git worktree remove failed")
    if delete_branch and branch and branch_exists(repo, branch):
        git(repo, ["branch", "-D", branch])


def list_worktrees(repo: Path) -> list[dict]:
    completed = git(repo, ["worktree", "list", "--porcelain"])
    if completed.returncode != 0:
        return []
    entries: list[dict] = []
    current: dict = {}
    for line in completed.stdout.splitlines():
        if not line.strip():
            if current:
                entries.append(current)
            current = {}
            continue
        key, _, value = line.partition(" ")
        if key == "worktree":
            current = {"path": value, "branch": "", "head": ""}
        elif key == "HEAD":
            current["head"] = value
        elif key == "branch":
            current["branch"] = value.removeprefix("refs/heads/")
        elif key == "bare":
            current["bare"] = True
    if current:
        entries.append(current)
    return entries


# ---------------------------------------------------------------------------
# checkout inventory (registered worktrees + standalone clones)
# ---------------------------------------------------------------------------


def default_inventory_roots(repo: Path) -> list[Path]:
    """Directories that hold per-task checkouts for ``repo``.

    Covers the private worktrees (``agents/<agent>/worktrees``) and the shared
    task-worktree root (``<repo>.worktrees``), including clones the read-only
    ``.git/worktrees`` fallback created. Clones are not registered references, so
    ``git worktree list`` alone undercounts the checkouts that exist.
    """
    roots: list[Path] = []
    agents = repo / "agents"
    if agents.is_dir():
        roots.extend(sorted(path for path in agents.glob("*/worktrees") if path.is_dir()))
    shared = repo.parent / f"{repo.name}.worktrees"
    if shared.is_dir():
        roots.append(shared)
    return roots


def shared_root(repo: Path) -> Path:
    """The shared standalone-clone root ``<repo>.worktrees`` (may not exist)."""
    return repo.parent / f"{repo.name}.worktrees"


def owner_roots(repo: Path, agent: str) -> list[Path]:
    """Checkout roots one agent may drain: only its own private worktrees.

    The shared ``<repo>.worktrees`` root holds other agents' standalone clones, so
    it is *not* part of the default scope. The CLI opts in with ``--shared`` (which
    appends :func:`shared_root`) or ``--root`` (which replaces the scope entirely);
    ``--all-agents`` uses :func:`default_inventory_roots`, which includes it
    explicitly.
    """
    root = repo / "agents" / agent / "worktrees"
    return [root] if root.is_dir() else []


def _dirty_count(path: Path) -> int:
    completed = git(path, ["status", "--porcelain"])
    if completed.returncode != 0:
        return 0
    return sum(1 for line in completed.stdout.splitlines() if line.strip())


def _stash_count(path: Path) -> int:
    completed = git(path, ["stash", "list"])
    if completed.returncode != 0:
        return 0
    return sum(1 for line in completed.stdout.splitlines() if line.strip())


def checkout_info(path: Path, matches: Iterable[str] = ()) -> dict | None:
    """Describe ``path`` when it is a checkout root, otherwise ``None``."""
    top = repo_root(path)
    if top is None or top != path.resolve():
        return None
    branch = git(path, ["branch", "--show-current"])
    head = git(path, ["rev-parse", "--short", "HEAD"])
    found: list[str] = []
    for pattern in matches:
        for item in sorted(path.glob(pattern)):
            if not item.is_file():
                continue
            relative = str(item.relative_to(path))
            if relative not in found:
                found.append(relative)
    return {
        "path": str(path),
        "branch": branch.stdout.strip() if branch.returncode == 0 else "",
        "head": head.stdout.strip() if head.returncode == 0 else "",
        "dirty": _dirty_count(path),
        "stashes": _stash_count(path),
        "matches": sorted(found),
    }


def inventory(repo: Path, roots: Iterable[Path] = (), matches: Iterable[str] = ()) -> dict:
    """Enumerate every checkout of ``repo``: registered worktrees and standalone clones.

    Walking ``roots`` catches the private reference clones that ``git worktree list``
    omits; ``matches`` globs (relative to each checkout) report audit-relevant files.
    """
    registered = {str(Path(entry["path"]).resolve()): entry for entry in list_worktrees(repo)}
    root_list = [Path(root) for root in roots]
    candidates: dict[str, Path] = {}
    for root in root_list:
        if not root.is_dir():
            continue
        for child in sorted(root.iterdir()):
            if child.is_dir() and child.name != ".git":
                candidates.setdefault(str(child.resolve()), child)
    for key in registered:
        candidates.setdefault(key, Path(key))

    entries: list[dict] = []
    for key in sorted(candidates):
        info = checkout_info(candidates[key], matches)
        if info is None:
            continue
        info["kind"] = "worktree" if key in registered else "clone"
        entries.append(info)

    return {
        "repo": str(repo),
        "roots": [str(root) for root in root_list],
        "entries": entries,
        "summary": {
            "total": len(entries),
            "worktrees": sum(1 for entry in entries if entry["kind"] == "worktree"),
            "clones": sum(1 for entry in entries if entry["kind"] == "clone"),
            "dirty": sum(1 for entry in entries if entry["dirty"]),
            "with_matches": sum(1 for entry in entries if entry["matches"]),
        },
    }


# ---------------------------------------------------------------------------
# per-agent cap and dry-run sweep report (2026-12-23, Track 1 deliverable 4)
# ---------------------------------------------------------------------------


def _under(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except (OSError, ValueError):
        return False
    return True


def max_per_agent(settings: Settings) -> int:
    """Configured concurrent private-worktree cap for one agent."""
    from . import gc

    policy = gc.load_policy(settings)
    return int(policy["worktrees"].get("max_per_agent", DEFAULT_MAX_PER_AGENT))


def agent_usage(repo: Path, agent: str) -> dict:
    """Count and bytes of the checkouts under ``agents/<agent>/worktrees``."""
    repo = Path(repo).resolve()
    root = repo / "agents" / agent / "worktrees"
    if not root.is_dir():
        return {"agent": agent, "count": 0, "bytes": 0, "roots": []}
    report = inventory(repo, [root])
    entries = [
        entry
        for entry in report["entries"]
        if _under(Path(entry["path"]), root)
    ]
    total = sum(_tree_bytes(Path(entry["path"])) for entry in entries)
    return {"agent": agent, "count": len(entries), "bytes": total, "roots": [str(root)]}


AGE_BUCKETS = (
    ("0-1d", 1.0),
    ("1-3d", 3.0),
    ("3-7d", 7.0),
    ("7-14d", 14.0),
    ("14d+", None),
)


def age_bucket(age_days: float) -> str:
    for label, limit in AGE_BUCKETS:
        if limit is None or age_days < limit:
            return label
    return AGE_BUCKETS[-1][0]


def _message_worktree_map(conn) -> dict[str, dict]:
    if conn is None:
        return {}
    try:
        rows = conn.execute(
            "SELECT worktree, recipient, project, state FROM messages "
            "WHERE worktree IS NOT NULL AND worktree != '' ORDER BY updated_at"
        ).fetchall()
    except Exception:
        return {}
    out: dict[str, dict] = {}
    for row in rows:
        try:
            key = str(Path(row["worktree"]).resolve())
        except (OSError, ValueError):
            key = str(row["worktree"])
        current = out.get(key)
        if current is None or current.get("state") in LIFECYCLE_DONE_STATES:
            out[key] = {
                "recipient": row["recipient"] or "",
                "project": row["project"] or "",
                "state": row["state"] or "",
            }
    return out


def sweep_report(
    settings: Settings,
    org=None,
    *,
    repo: Path | None = None,
    conn=None,
    now: datetime | None = None,
) -> dict:
    """Dry-run sweep report over private and project worktrees.

    Walks ``agents/<agent>/worktrees`` and every configured project's worktree
    root, reusing the inventory/list/age helpers. Reports each checkout's age
    bucket and bytes, totals by age bucket and per agent, and marks live paths
    from the lifecycle helper. Read-only: never purges, removes or queues
    anything.
    """
    repo = Path(repo).resolve() if repo else repo_root(settings.home)
    if repo is None:
        raise WorktreeError(f"{settings.home} is not a git repository")
    now = now or datetime.now(tz=timezone.utc)
    live = _live_worktree_paths(conn) if conn is not None else set()
    message_map = _message_worktree_map(conn)
    candidates: dict[str, dict] = {}

    def collect(scan_repo: Path, roots: list[Path], scope: str, project_slug: str) -> None:
        scan_repo = scan_repo.resolve()
        root_list: list[Path] = []
        for root in roots:
            resolved = Path(root).resolve()
            if resolved.is_dir() and resolved not in root_list:
                root_list.append(resolved)
        report = inventory(scan_repo, root_list)
        for entry in report["entries"]:
            path = Path(entry["path"]).resolve()
            if path == scan_repo or str(path) in candidates:
                continue
            if scope == "project" and not any(_under(path, root) for root in root_list):
                if entry.get("kind") != "worktree":
                    continue
            candidates[str(path)] = {
                "path": path,
                "repo": scan_repo,
                "scope": scope,
                "project_slug": project_slug,
                "info": entry,
            }

    collect(repo, default_inventory_roots(repo), "private", "")
    if org is not None:
        for slug, project in sorted(getattr(org, "projects", {}).items()):
            if not project.path:
                continue
            project_repo = repo_root(project.workdir(settings.home) or settings.home)
            if project_repo is None:
                continue
            collect(project_repo, [root_dir(settings, project, project_repo)], "project", slug)

    entries: list[dict] = []
    for key, item in candidates.items():
        path = item["path"]
        scan_repo = item["repo"]
        info = item["info"]
        project_slug = item["project_slug"]
        match = None
        try:
            relative = path.relative_to(repo).as_posix()
        except ValueError:
            relative = ""
        if relative:
            match = PRIVATE_PATH_RE.match(relative)
        agent = match.group("agent") if match else ""
        scope = "private" if match else item["scope"]
        message = message_map.get(key, {})
        if not agent:
            agent = message.get("recipient") or "(unassigned)"
        project = message.get("project") or project_slug or ""
        branch = info.get("branch") or ""
        committed = commit_time(scan_repo, branch) if branch else None
        if committed is not None:
            age_seconds = max(0.0, (now - committed).total_seconds())
        else:
            try:
                modified = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
                age_seconds = max(0.0, (now - modified).total_seconds())
            except OSError:
                age_seconds = 0.0
        age_days = age_seconds / 86400
        entries.append(
            {
                "path": str(path),
                "name": path.name,
                "repo": str(scan_repo),
                "scope": scope,
                "agent": agent,
                "project": project,
                "branch": branch,
                "head": info.get("head") or "",
                "age_days": round(age_days, 1),
                "age_bucket": age_bucket(age_days),
                "bytes": _tree_bytes(path),
                "build_bytes": build_bytes(path),
                "dirty": info.get("dirty", 0),
                "live": key in live,
                "state": message.get("state") or "",
            }
        )

    entries.sort(key=lambda item: item["path"])
    by_age = {label: {"count": 0, "bytes": 0} for label, _ in AGE_BUCKETS}
    by_agent: dict[str, dict] = {}
    for entry in entries:
        bucket = by_age[entry["age_bucket"]]
        bucket["count"] += 1
        bucket["bytes"] += entry["bytes"]
        agent_row = by_agent.setdefault(
            entry["agent"], {"count": 0, "bytes": 0, "live": 0}
        )
        agent_row["count"] += 1
        agent_row["bytes"] += entry["bytes"]
        if entry["live"]:
            agent_row["live"] += 1
    return {
        "dry_run": True,
        "generated_at": now.isoformat().replace("+00:00", "Z"),
        "repo": str(repo),
        "entries": entries,
        "by_age": by_age,
        "by_agent": by_agent,
        "summary": {
            "worktrees": len(entries),
            "bytes": sum(entry["bytes"] for entry in entries),
            "build_bytes": sum(entry["build_bytes"] for entry in entries),
            "live": sum(1 for entry in entries if entry["live"]),
            "private": sum(1 for entry in entries if entry["scope"] == "private"),
            "project": sum(1 for entry in entries if entry["scope"] == "project"),
            "shared": sum(1 for entry in entries if entry["scope"] == "shared"),
            "dirty": sum(1 for entry in entries if entry["dirty"]),
        },
    }


# ---------------------------------------------------------------------------
# clone scrub (drain standalone reference clones without losing work)
# ---------------------------------------------------------------------------


def probe_clean(path: Path) -> tuple[bool, int, int, str]:
    """Fail-closed cleanliness probe.

    Returns ``(ok, dirty, stashes, reason)``. ``ok`` is false when ``git status``
    or ``git stash list`` fails: an unreadable index must never be read as clean,
    so the caller keeps the path instead of removing it.
    """
    status = git(path, ["status", "--porcelain", "--untracked-files=normal"])
    if status.returncode != 0:
        return False, 0, 0, f"git status failed: {(status.stderr or status.stdout).strip()[:200]}"
    stash = git(path, ["stash", "list"])
    if stash.returncode != 0:
        return False, 0, 0, f"git stash list failed: {(stash.stderr or stash.stdout).strip()[:200]}"
    dirty = sum(1 for line in status.stdout.splitlines() if line.strip())
    stashes = sum(1 for line in stash.stdout.splitlines() if line.strip())
    return True, dirty, stashes, ""


def origin_url(path: Path) -> str:
    """``remote.origin.url`` for ``path``, or ``""`` when unset/unreadable."""
    completed = git(path, ["remote", "get-url", "origin"])
    return completed.stdout.strip() if completed.returncode == 0 else ""


def expected_origins(repo: Path) -> list[str]:
    """URLs a clone must point at to count as a checkout of ``repo``.

    A repo with an ``origin`` identifies itself by that URL. A repo without one
    (a purely local checkout) is identified by its own path, which is what
    ``git clone <repo>`` records as the clone's origin, so the guard stays on
    instead of silently accepting any remote.
    """
    remote = origin_url(repo)
    if remote:
        return [remote]
    paths = [str(repo), str(repo.resolve())]
    return list(dict.fromkeys(paths))


def drain(path: Path) -> str:
    """Remove ``path``; return ``""`` on success or the failure text."""
    try:
        shutil.rmtree(path)
    except OSError as exc:
        return str(exc)
    return ""


def bundle_path(bundles_dir: Path, path: Path) -> Path:
    """Collision-free bundle name: basename plus a short hash of the whole path."""
    digest = hashlib.sha256(str(path.resolve()).encode("utf-8")).hexdigest()[:10]
    return bundles_dir / f"{path.name}-{digest}.bundle"


def append_manifest(bundles_dir: Path, row: dict, status: str = "removed") -> None:
    """Durably record a bundle before the clone is removed.

    Writes one fsynced JSON line (``MANIFEST.jsonl``) and one fsynced Markdown
    table row (``MANIFEST.md``), so the tip, sha256, size and original path survive
    even when the command's stdout is not captured. A failed drain appends a second
    row with ``status="drain-failed"``: the row is always written before ``rm -rf``
    (durability first), and the correction means a surviving path is never left
    looking removed.
    """
    recorded = datetime.now(timezone.utc).isoformat()
    payload = {
        "removed_at": recorded,
        "status": status,
        "tip": row.get("tip") or row["head"],
        "sha256": row["sha256"],
        "size": row["size"],
        "original_path": row["path"],
        "bundle": row["bundle"],
    }
    jsonl = bundles_dir / "MANIFEST.jsonl"
    with open(jsonl, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, sort_keys=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    manifest = bundles_dir / "MANIFEST.md"
    fresh = not manifest.exists()
    with open(manifest, "a", encoding="utf-8") as handle:
        if fresh:
            handle.write("# Clone scrub manifest\n\n")
            handle.write("| removed_at | status | tip | sha256 | size | original_path | bundle |\n")
            handle.write("| --- | --- | --- | --- | --- | --- | --- |\n")
        handle.write(
            f"| {recorded} | {payload['status']} | {payload['tip']} | {payload['sha256']} "
            f"| {payload['size']} | {payload['original_path']} | {payload['bundle']} |\n"
        )
        handle.flush()
        os.fsync(handle.fileno())
    dir_fd = os.open(bundles_dir, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _live_ref_rank(ref: str) -> tuple[int, str]:
    """Prefer heads, then pull refs, then tags when several point at one sha."""
    if ref.startswith("refs/heads/"):
        return (0, ref)
    if ref.startswith("refs/pull/"):
        return (1, ref)
    return (2, ref)


def live_remote_refs(repo: Path) -> dict[str, str]:
    """Map commit sha to a ref name advertised by the live ``origin``.

    Local ``refs/remotes/origin/*`` go stale between fetches, so a tip that looks
    local-only may already be published. ``ls-remote`` is the authoritative check
    and lists every ref origin advertises, including the ``refs/pull/<n>/head``
    refs GitHub keeps for PRs: a tip published only there is reachable, not a
    ``bundle``. Peeled ``^{}`` tag lines and the symbolic ``HEAD`` line are
    ignored. A failed or empty listing returns no refs (conservative: bundle).
    """
    completed = git(repo, ["ls-remote", "origin"], timeout=60)
    live: dict[str, str] = {}
    if completed.returncode != 0:
        return live
    for line in completed.stdout.splitlines():
        sha, _, ref = line.partition("\t")
        sha, ref = sha.strip(), ref.strip()
        if not sha or ref.endswith("^{}"):
            continue
        if not ref.startswith(("refs/heads/", "refs/pull/", "refs/tags/")):
            continue
        current = live.get(sha)
        if current is None or _live_ref_rank(ref) < _live_ref_rank(current):
            live[sha] = ref
    return live


def containing_refs(repo: Path, sha: str) -> list[str]:
    """Local refs that contain ``sha`` (heads, remotes and tags)."""
    completed = git(
        repo,
        ["for-each-ref", "--contains", sha, "--format=%(refname)", "refs/heads", "refs/remotes", "refs/tags"],
        timeout=60,
    )
    if completed.returncode != 0:
        return []
    return [line.strip() for line in completed.stdout.splitlines() if line.strip()]


def scrub_clones(
    repo: Path,
    roots: Iterable[Path] = (),
    quarantine: Path | None = None,
    apply: bool = False,
    remote: bool = True,
) -> dict:
    """Drain standalone clone checkouts; every verdict is reversible.

    Per clone: a failed cleanliness probe -> ``skip-error`` (kept); dirty or with
    stashes -> ``skip-dirty`` (never cleaned, stashed or removed); an origin that
    differ from ``repo`` (or is missing) -> ``skip-error`` (kept); tip reachable
    from a local ref or any ref the live ``origin`` advertises (branch heads,
    ``refs/pull/<n>/head``, tags) -> ``reachable``; otherwise -> ``bundle`` -
    ``git bundle create --all`` under ``quarantine/clones``, ``git bundle verify``,
    mode 0600, a durable MANIFEST row, and only then ``rm -rf``. If the removal
    fails the path is kept and a ``drain-failed`` MANIFEST row records that it
    survived. Nothing is removed unless ``apply`` is true, and bundles are never
    pushed to origin.
    """
    quarantine_root = Path(quarantine) if quarantine else repo.parent / f".{repo.name}-clone-quarantine"
    bundles_dir = quarantine_root / "clones"
    live_refs = live_remote_refs(repo) if remote else {}
    repo_origin = origin_url(repo)
    origins = expected_origins(repo)
    rows: list[dict] = []
    for entry in inventory(repo, roots)["entries"]:
        if entry["kind"] != "clone":
            continue
        path = Path(entry["path"])
        row = {"path": str(path), "name": path.name, "head": entry["head"]}
        ok, dirty, stashes, reason = probe_clean(path)
        row.update(dirty=dirty, stashes=stashes)
        if not ok:
            row["verdict"] = "skip-error"
            row["reason"] = reason
            rows.append(row)
            continue
        if dirty or stashes:
            row["verdict"] = "skip-dirty"
            row["reason"] = f"{dirty} change(s), {stashes} stash(es)"
            rows.append(row)
            continue
        origin = origin_url(path)
        row["origin"] = origin
        if origin not in origins:
            row["verdict"] = "skip-error"
            row["reason"] = (
                "clone has no origin" if not origin else f"origin {origin!r} does not match {origins}"
            )
            rows.append(row)
            continue
        sha = git(path, ["rev-parse", "HEAD"]).stdout.strip()
        if not sha:
            row["verdict"] = "skip-error"
            row["reason"] = "cannot resolve HEAD"
            rows.append(row)
            continue
        row["tip"] = sha
        refs = containing_refs(repo, sha)
        origin_ref = live_refs.get(sha)
        if refs or origin_ref:
            row.update(verdict="reachable", refs=refs, origin_ref=origin_ref or "")
            if apply:
                failure = drain(path)
                if failure:
                    row["verdict"] = "remove-failed"
                    row["reason"] = failure
                else:
                    row["action"] = "removed"
            rows.append(row)
            continue
        row.update(verdict="bundle", refs=[])
        if not apply:
            rows.append(row)
            continue
        bundles_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(bundles_dir, 0o700)
        bundle = bundle_path(bundles_dir, path)
        if bundle.exists():
            row["verdict"] = "bundle-failed"
            row["reason"] = f"bundle path already exists: {bundle}"
            rows.append(row)
            continue
        old_umask = os.umask(0o077)
        try:
            created = git(path, ["bundle", "create", str(bundle), "--all"], timeout=300)
        finally:
            os.umask(old_umask)
        if created.returncode != 0:
            if bundle.exists():
                bundle.unlink()
            row["verdict"] = "bundle-failed"
            row["reason"] = (created.stderr or created.stdout).strip()[:300]
            rows.append(row)
            continue
        verified = git(path, ["bundle", "verify", str(bundle)], timeout=300)
        if verified.returncode != 0:
            if bundle.exists():
                bundle.unlink()
            row["verdict"] = "bundle-failed"
            row["reason"] = (verified.stderr or verified.stdout).strip()[:300]
            rows.append(row)
            continue
        os.chmod(bundle, 0o600)
        digest = hashlib.sha256(bundle.read_bytes()).hexdigest()
        size = bundle.stat().st_size
        row.update(bundle=str(bundle), sha256=digest, size=size, verified=True)
        append_manifest(bundles_dir, row)
        failure = drain(path)
        if failure:
            row["verdict"] = "remove-failed"
            row["reason"] = f"bundle kept; drain failed: {failure}"
            append_manifest(bundles_dir, row, status="drain-failed")
        else:
            row["action"] = "removed"
        rows.append(row)
    return {
        "repo": str(repo),
        "quarantine": str(quarantine_root),
        "apply": apply,
        "origin_guard": {"repo_origin": repo_origin, "expected": origins},
        "rows": rows,
        "summary": {
            "scanned": len(rows),
            "reachable": sum(1 for row in rows if row["verdict"] == "reachable"),
            "bundled": sum(1 for row in rows if row["verdict"] == "bundle"),
            "skipped_dirty": sum(1 for row in rows if row["verdict"] == "skip-dirty"),
            "failed": sum(1 for row in rows if row["verdict"].endswith("failed") or row["verdict"] == "skip-error"),
            "removed": sum(1 for row in rows if row.get("action") == "removed"),
        },
    }


# ---------------------------------------------------------------------------
# garbage collection for private worktrees (SI-076)
# ---------------------------------------------------------------------------

AGE_UNITS = {"h": 1, "d": 24, "w": 24 * 7}


def parse_age(text: str) -> timedelta:
    """Parse an age like ``3d``, ``12h`` or ``2w`` into a timedelta."""
    match = AGE_RE.match(str(text).strip().lower())
    if not match:
        raise WorktreeError(f"invalid age {text!r}; use <n>h, <n>d or <n>w (for example 3d)")
    return timedelta(hours=int(match.group("value")) * AGE_UNITS[match.group("unit")])


def format_age(delta: timedelta) -> str:
    seconds = int(delta.total_seconds())
    for unit, hours in (("w", 24 * 7), ("d", 24), ("h", 1)):
        if seconds and seconds % (hours * 3600) == 0:
            return f"{seconds // (hours * 3600)}{unit}"
    return f"{seconds}s"


def commit_time(repo: Path, ref: str) -> datetime | None:
    completed = git(repo, ["log", "-1", "--format=%ct", ref])
    if completed.returncode != 0:
        return None
    try:
        return datetime.fromtimestamp(int(completed.stdout.strip()), tz=timezone.utc)
    except ValueError:
        return None


def default_branch(repo: Path) -> str:
    completed = git(repo, ["symbolic-ref", "--short", "refs/remotes/origin/HEAD"])
    if completed.returncode == 0 and completed.stdout.strip():
        return completed.stdout.strip().rsplit("/", 1)[-1]
    return "main"


def is_clean(path: Path) -> tuple[bool, str]:
    """True when the worktree has no staged, unstaged or untracked changes."""
    completed = git(path, ["status", "--porcelain", "--untracked-files=normal"])
    if completed.returncode != 0:
        return False, "git status failed"
    changes = [line for line in completed.stdout.splitlines() if line.strip()]
    if changes:
        return False, f"dirty worktree ({len(changes)} change{'s' if len(changes) > 1 else ''})"
    return True, ""


# ---------------------------------------------------------------------------
# build output reclaim (shared-cache rollout, 2026-12-19)
# ---------------------------------------------------------------------------

# Build output that is always ignored by git and is what makes a finished
# worktree 5-6 GB: every debug build writes its own ``target/``.
BUILD_ARTIFACT_NAMES = ("target",)
# Never walk or delete below these when purging build output.
_PURGE_SKIP = frozenset({".git", "..", "."})


def _tree_bytes(path: Path) -> int:
    total = 0
    for dirpath, dirnames, filenames in os.walk(path, followlinks=False):
        dirnames[:] = [
            name for name in dirnames if not os.path.islink(os.path.join(dirpath, name))
        ]
        for name in filenames:
            try:
                total += os.lstat(os.path.join(dirpath, name)).st_size
            except OSError:
                continue
    return total


def _build_artifacts(path: Path) -> list[Path]:
    """Top-level ignored build directories holding a worktree's heavy output."""
    found: list[Path] = []
    for name in BUILD_ARTIFACT_NAMES:
        candidate = path / name
        if candidate.is_dir() and not candidate.is_symlink():
            found.append(candidate)
    return found


def build_bytes(path: Path) -> int:
    """Bytes held by a worktree's reclaimable build output."""
    return sum(_tree_bytes(item) for item in _build_artifacts(path))


def purge_build(path: Path) -> tuple[int, str]:
    """Delete the worktree's reclaimable build output; return (bytes, note).

    Only top-level ignored build directories are removed: every tracked or
    untracked source file is untouched, and ``git status`` stays exactly as it
    was, so an active run never loses work and a dirty worktree keeps its
    changes. Returns ``(0, note)`` when nothing was there to reclaim.
    """
    reclaimed = 0
    notes: list[str] = []
    for item in _build_artifacts(path):
        size = _tree_bytes(item)
        try:
            shutil.rmtree(item)
        except OSError as exc:
            notes.append(f"build output not removable: {exc}")
            continue
        reclaimed += size
    return reclaimed, "; ".join(notes)


def has_build_output(path: Path) -> bool:
    return any(_tree_bytes(item) > 0 for item in _build_artifacts(path))


def private_checkout(settings: Settings, path: Path | str | None) -> Path | None:
    """The private-worktree root that owns ``path``, or ``None``.

    A private worktree is ``agents/<agent>/worktrees/<task>`` under the org
    root (see :func:`private`). Anything else -- the shared org checkout, a
    project checkout or a project worktree -- is not ours to commit to, so the
    caller must skip it (SI-098).
    """
    if path in (None, ""):
        return None
    try:
        candidate = Path(path).expanduser()
        if not candidate.is_absolute():
            return None
        resolved = candidate.resolve()
        relative = resolved.relative_to(settings.home.resolve())
    except (OSError, ValueError):
        return None
    parts = relative.parts
    if len(parts) < 4 or parts[0] != "agents" or parts[2] != "worktrees":
        return None
    if not SLUG_RE.match(parts[1]) or not SLUG_RE.match(parts[3]):
        return None
    root = settings.home.resolve().joinpath(*parts[:4])
    return root if root.is_dir() else None


# ---------------------------------------------------------------------------
# worktree lifecycle (2026-12-19): finished runs must not leave their tree
# ---------------------------------------------------------------------------

# Paths that are always active work and never candidates for automatic
# removal, whatever the message row says.
ACTIVE_STATES = ("queued", "claimed", "running")
# A message state that is terminal for lifecycle purposes: user_review is a
# finished report waiting only for acknowledgement and must not hold disk.
LIFECYCLE_DONE_STATES = ("done", "user_review", "user_answer", "needs_input", "failed", "dead", "cancelled")
DEFAULT_LINGER_SECONDS = 1800
DEFAULT_WORKTREE_SCAN_SECONDS = 600


def main_repo_for(path: Path) -> Path | None:
    """The main working tree of the repository that owns ``path``.

    ``repo_root`` returns the path itself for a linked worktree, which the
    cleanup queue would refuse as "the repository's main working tree".
    ``git worktree list --porcelain`` names the main tree first.
    """
    completed = git(path, ["worktree", "list", "--porcelain"])
    if completed.returncode == 0:
        for line in completed.stdout.splitlines():
            if line.startswith("worktree "):
                candidate = Path(line[len("worktree ") :]).resolve()
                if candidate.is_dir() and repo_root(candidate) is not None:
                    return candidate
                break
    return repo_root(path)


def _repo_for_path(settings: Settings, path: Path) -> Path | None:
    """The main git repo that owns ``path`` (a registered worktree or a clone)."""
    repo = main_repo_for(path)
    if repo is not None:
        return repo
    return repo_root(settings.home)


def _removal_repo(settings: Settings, path: Path) -> Path | None:
    """Owner repository recorded on a cleanup request for ``path``.

    A standalone clone's own ``git worktree list`` names the clone itself, so
    resolving through :func:`_repo_for_path` would make the queue refuse it as
    the repository's main working tree. Private clones belong to the org repo.
    """
    if standalone_clone(path):
        repo = repo_root(settings.home)
        if repo is not None:
            return repo
    return _repo_for_path(settings, path)


def _live_worktree_paths(conn) -> set[str]:
    """Paths that are active right now and must never be touched.

    A path stays live while any non-terminal message is mapped to it, any
    running run still holds it, or a message/run records it as its active
    private checkout in refs, independent of the message row's own state.
    That is what keeps a follow-up retry, a queued wait and a cancelling run
    from losing its tree.
    """
    from . import db

    live: set[str] = set()
    placeholders = ",".join("?" * len(ACTIVE_STATES))
    rows = conn.execute(
        f"SELECT worktree FROM messages WHERE worktree IS NOT NULL AND worktree != '' "
        f"AND state IN ({placeholders})",
        ACTIVE_STATES,
    ).fetchall()
    live.update(str(Path(row["worktree"]).resolve()) for row in rows)
    running = conn.execute(
        "SELECT m.worktree AS worktree FROM runs r JOIN messages m ON m.id = r.message_id "
        "WHERE r.status = 'running' AND m.worktree IS NOT NULL AND m.worktree != ''"
    ).fetchall()
    live.update(str(Path(row["worktree"]).resolve()) for row in running)

    def add_private_refs(ref_rows) -> None:
        for ref_row in ref_rows:
            refs = db.loads(ref_row["refs_json"], {})
            if not isinstance(refs, dict):
                continue
            raw = refs.get("private_worktree")
            if not raw:
                continue
            try:
                live.add(str(Path(raw).resolve()))
            except (OSError, ValueError):
                continue

    active_refs = conn.execute(
        f"SELECT refs_json FROM messages WHERE refs_json LIKE '%private_worktree%' "
        f"AND state IN ({placeholders})",
        ACTIVE_STATES,
    ).fetchall()
    add_private_refs(active_refs)
    running_refs = conn.execute(
        "SELECT m.refs_json AS refs_json FROM runs r JOIN messages m ON m.id = r.message_id "
        "WHERE r.status = 'running' AND m.refs_json LIKE '%private_worktree%'"
    ).fetchall()
    add_private_refs(running_refs)
    return live


def _private_audit_map(conn) -> dict[str, dict]:
    """Latest ``worktree.private`` audit entry per private checkout path."""
    if conn is None:
        return {}
    from . import db

    try:
        rows = conn.execute(
            "SELECT id, ts, actor, target, detail_json FROM audit "
            "WHERE action = 'worktree.private' ORDER BY id"
        ).fetchall()
    except Exception:
        return {}
    out: dict[str, dict] = {}
    for row in rows:
        detail = db.loads(row["detail_json"], {})
        if not isinstance(detail, dict):
            continue
        raw = detail.get("path")
        if not raw:
            continue
        try:
            key = str(Path(raw).resolve())
        except (OSError, ValueError):
            key = str(raw)
        out[key] = {
            "path": str(raw),
            "branch": detail.get("branch") or "",
            "message_id": detail.get("message_id") or "",
            "actor": row["actor"] or "",
            "ts": row["ts"],
        }
    return out


def sweep_completed(
    conn,
    settings: Settings,
    org,
    *,
    now: datetime | None = None,
    linger_seconds: int | None = None,
    limit: int = 0,
    dry_run: bool = False,
    discard_dirty: bool = False,
    keep_branches: bool = False,
    project: str | None = None,
) -> dict:
    """Reclaim every terminal message's worktree: purge build output, then remove.

    A terminal message (``done`` and the other finished states) has no further
    run in flight, so its checkout is only disk. The sweep is conservative:

    * a path with an active message or running run is never touched;
    * every message row that still maps to the path is checked, not only the
      newest row of the thread (an older done row on a re-used path must not
      lose its mapping; the live guard above is the veto);
    * a worktree is pruned after ``linger_seconds`` (default 1800 s, so a
      same-thread follow-up or verify still finds it), unless a session is
      mid-cancel;
    * a dirty worktree is not discarded unless ``discard_dirty`` is set; the
      supervisor-style patch preservation then sits with the cleanup request,
      so default sweeps keep unmerged patches in place;
    * a branch is only deleted when its tip is an ancestor of the default
      branch (or the remote main) or a merged PR head; otherwise it stays so
      no unmerged commit is dropped;
    * build output (``target/``) is purged even when the tree must stay, so a
      dirty or protected tree never keeps 5 GB of debug artifacts.

    Removal is queued through the cleanup queue: the run sandbox cannot write
    ``.git/worktrees``, and the supervisor performs the removal and the
    branch deletion with the same guards. Returns a compact report.
    """
    from . import cleanup as cleanup_store, db

    now = now or db.utcnow()
    linger = DEFAULT_LINGER_SECONDS if linger_seconds is None else max(0, int(linger_seconds))
    live = _live_worktree_paths(conn)
    report = {
        "generated_at": now.isoformat().replace("+00:00", "Z"),
        "considered": 0,
        "live_skipped": 0,
        "lingered": 0,
        "purged": 0,
        "purged_bytes": 0,
        "queued": 0,
        "dirty_kept": 0,
        "unlanded_kept": 0,
        "protected_kept": 0,
        "items": [],
    }
    query = (
        "SELECT id, recipient, project, state, worktree, branch, updated_at, completed_at "
        "FROM messages WHERE worktree IS NOT NULL AND worktree != ''"
    )
    params: list[str] = []
    if project:
        query += " AND project = ?"
        params.append(project)
    rows = conn.execute(query + " ORDER BY updated_at", params).fetchall()
    # One decision per path: an absent path holds no disk and only needs its
    # stale mappings cleared, while a present path with an active row anywhere
    # is live (checked again below against the live set).
    by_path: dict[str, list] = {}
    for row in rows:
        by_path.setdefault(str(row["worktree"]), []).append(row)
    # Private clones created by ``./agentsctl worktree private`` are recorded
    # on the message refs and the ``worktree.private`` audit row, not in
    # ``messages.worktree``. Key them on the audit row's message_id so a
    # terminal run's clone is reclaimed exactly like a task worktree.
    extra_rows: list[dict] = []
    for key, entry in _private_audit_map(conn).items():
        if key in by_path:
            continue
        path = Path(entry["path"])
        if not path.exists():
            continue
        message_id = entry["message_id"]
        if not message_id:
            continue
        message = conn.execute(
            "SELECT id, recipient, project, state, worktree, branch, updated_at, completed_at "
            "FROM messages WHERE id = ?",
            (message_id,),
        ).fetchone()
        if message is None:
            continue
        synthetic = dict(message)
        synthetic["worktree"] = str(path)
        synthetic["branch"] = entry["branch"] or message["branch"] or ""
        extra_rows.append(synthetic)
        by_path[str(path)] = [synthetic]
    rows = [*rows, *extra_rows]
    handled: set[str] = set()
    for row in rows:
        raw_path = str(row["worktree"])
        if raw_path in handled:
            continue
        handled.add(raw_path)
        group = by_path.get(raw_path, [row])
        path = Path(raw_path)
        if any(item["state"] not in LIFECYCLE_DONE_STATES for item in group):
            report["live_skipped"] += 1
            continue
        resolved = str(path.resolve()) if path.exists() else str(path)
        if resolved in live:
            report["live_skipped"] += 1
            continue
        report["considered"] += 1
        if not path.exists():
            # A terminal message pointing at an already-gone path holds no
            # disk and no work; clear the stale mapping so sweeps stay bounded.
            if not dry_run:
                for item in group:
                    conn.execute(
                        "UPDATE messages SET worktree = NULL, branch = NULL, updated_at = ? "
                        "WHERE id = ? AND worktree = ?",
                        (db.iso(now), item["id"], item["worktree"]),
                    )
            continue
        finished = row["completed_at"] or row["updated_at"]
        try:
            age = (now - db.parse_iso(finished)).total_seconds()
        except ValueError:
            age = 0.0
        if age < linger:
            report["lingered"] += 1
            continue
        item = {
            "message": row["id"],
            "recipient": row["recipient"],
            "state": row["state"],
            "path": str(path),
            "branch": row["branch"] or "",
        }
        if dry_run:
            item["action"] = "would purge build output"
        else:
            reclaimed, note = purge_build(path)
            if reclaimed:
                report["purged"] += 1
                report["purged_bytes"] += reclaimed
            item["reclaimed_bytes"] = reclaimed
            if note:
                item["note"] = note
        repo = _removal_repo(settings, path)
        clean, why = is_clean(path) if path.exists() else (True, "")
        if not clean and not discard_dirty:
            report["dirty_kept"] += 1
            item["action"] = "dirty kept (build output purged)" if item.get("reclaimed_bytes") else "dirty kept"
            report["items"].append(item)
            continue
        branch = row["branch"] or ""
        is_clone = standalone_clone(path)
        landed_tip = ""
        if branch and repo is not None:
            landed_tip = (
                _landed_tip_for(repo, path, branch) if is_clone else _landed_tip(repo, branch)
            )
        if is_clone and branch and clean and not landed_tip:
            # A standalone clone's branch lives only inside the clone. Removing
            # the clone would drop unlanded commits, so keep it for a later
            # explicit discard or landing; build output was already purged.
            report["unlanded_kept"] += 1
            item["delete_branch"] = False
            item["action"] = (
                "unlanded branch kept (build output purged)"
                if item.get("reclaimed_bytes")
                else "unlanded branch kept"
            )
            report["items"].append(item)
            continue
        delete_branch = bool(landed_tip) and not keep_branches
        expect_tip = landed_tip if delete_branch else ""
        item["delete_branch"] = delete_branch
        if dry_run:
            item["action"] = "would queue removal"
            report["queue_preview"] = report.get("queue_preview", 0) + 1
        else:
            cleanup_store.request(
                settings,
                path,
                repo=repo,
                branch=branch if delete_branch else None,
                delete_branch=delete_branch,
                expect_tip=expect_tip or None,
                message_id=row["id"],
                by="ops",
                reason="terminal worktree lifecycle sweep",
                discard_dirty=discard_dirty,
            )
            # Hand the message row to the cleanup queue: the queue's own
            # ``apply_one`` does this only with a message_id, and once the
            # mapping is cleared no later sweep can find the request.
            conn.execute(
                "UPDATE messages SET worktree = NULL, branch = NULL, updated_at = ? "
                "WHERE id = ? AND worktree = ?",
                (db.iso(now), row["id"], row["worktree"]),
            )
            report["queued"] += 1
            item["action"] = "queued for removal"
        report["items"].append(item)
        if limit and report["queued"] >= limit:
            break
    return report


def _landed_tip(repo: Path, branch: str) -> str:
    """The branch tip when it is provably landed, else ``""``.

    Landed means an ancestor of the repo's default branch (``main`` or
    ``origin/main``), which is what makes ``git branch -d``/``-D`` safe: no
    unique unmerged commit is dropped. A merged PR head is accepted too.
    """
    head = git(repo, ["rev-parse", branch])
    tip = head.stdout.strip() if head.returncode == 0 else ""
    if not tip:
        return ""
    base = default_branch(repo)
    for candidate in (base, f"origin/{base}", f"refs/remotes/origin/{base}"):
        if git(repo, ["rev-parse", "--verify", "--quiet", candidate]).returncode != 0:
            continue
        if git(repo, ["merge-base", "--is-ancestor", tip, candidate]).returncode == 0:
            return tip
    state = gh_pr_for(repo, branch)
    if state:
        merge = state.get("mergeCommit")
        merged_sha = merge.get("oid") if isinstance(merge, dict) else None
        pr_state = str(state.get("state") or "").upper()
        pr_head = state.get("headRefOid")
        if pr_state == "MERGED" and (pr_head == tip or merged_sha and tip == merged_sha):
            return tip
    return ""


def _landed_tip_for(repo: Path, path: Path, branch: str) -> str:
    """Landed branch tip for a private checkout, including standalone clones.

    A standalone clone's branch lives only in the clone, so the owner repo
    branch check alone is not enough: fall back to the clone's HEAD, its own
    base ancestry, and a merged PR whose head matches the clone tip.
    """
    if branch_exists(repo, branch):
        tip = _landed_tip(repo, branch)
        if tip:
            return tip
    if not standalone_clone(path):
        return ""
    head = git(path, ["rev-parse", "--verify", "--quiet", branch])
    tip = head.stdout.strip() if head.returncode == 0 else ""
    if not tip:
        head = git(path, ["rev-parse", "--verify", "--quiet", "HEAD"])
        tip = head.stdout.strip() if head.returncode == 0 else ""
    if not tip:
        return ""
    base = default_branch(repo)
    if git(repo, ["cat-file", "-e", tip]).returncode == 0:
        for candidate in (base, f"origin/{base}", f"refs/remotes/origin/{base}"):
            if git(repo, ["rev-parse", "--verify", "--quiet", candidate]).returncode != 0:
                continue
            if git(repo, ["merge-base", "--is-ancestor", tip, candidate]).returncode == 0:
                return tip
    for candidate in (base, f"origin/{base}"):
        if git(path, ["rev-parse", "--verify", "--quiet", candidate]).returncode != 0:
            continue
        if git(path, ["merge-base", "--is-ancestor", tip, candidate]).returncode == 0:
            return tip
    state = gh_pr_for(repo, branch)
    if state:
        merge = state.get("mergeCommit")
        merged_sha = merge.get("oid") if isinstance(merge, dict) else None
        pr_state = str(state.get("state") or "").upper()
        pr_head = state.get("headRefOid")
        if pr_state == "MERGED" and (pr_head == tip or merged_sha and tip == merged_sha):
            return tip
    return ""


def _unmerged(line: str) -> bool:
    code = line[:2]
    return "U" in code or code in ("AA", "DD")


def checkpoint(path: Path, run_id: str, branch: str | None = None) -> dict | None:
    """Commit the private worktree's working tree as one WIP checkpoint.

    Returns ``{"commit", "files", "branch"}`` for the commit, or ``None`` when
    there is nothing to commit or the checkout is not writable/owned as
    expected. Never pushes: only ``add`` and ``commit`` run here (SI-098).
    """
    root = git(path, ["rev-parse", "--show-toplevel"])
    if root.returncode != 0:
        return None
    if Path(root.stdout.strip()).resolve() != Path(path).resolve():
        return None
    current = git(path, ["branch", "--show-current"]).stdout.strip()
    if not current or current in PROTECTED_BRANCHES:
        return None
    if branch and current != branch:
        return None
    status = git(path, ["status", "--porcelain", "--untracked-files=normal"])
    if status.returncode != 0:
        return None
    changes = [line for line in status.stdout.splitlines() if line.strip()]
    if not changes or any(_unmerged(line) for line in changes):
        return None
    added = git(path, ["add", "-A"])
    if added.returncode != 0:
        return None
    subject = f"wip({run_id}): {len(changes)} files"
    identity: list[str] = []
    if not git(path, ["config", "user.name"]).stdout.strip():
        identity += ["-c", "user.name=agents"]
    if not git(path, ["config", "user.email"]).stdout.strip():
        identity += ["-c", "user.email=agents@localhost"]
    committed = git(
        path, [*identity, "-c", "commit.gpgsign=false", "commit", "--no-verify", "-m", subject]
    )
    if committed.returncode != 0:
        return None
    head = git(path, ["rev-parse", "HEAD"])
    if head.returncode != 0:
        return None
    return {"commit": head.stdout.strip(), "files": len(changes), "branch": current}


def restore_checkpoint(
    path: Path, commit: str, file_path: str | None = None, *, apply: bool = False
) -> dict:
    """Show or apply the changes needed to restore a WIP checkpoint (SI-166).

    ``file_path`` is relative to the private worktree; ``None`` restores every
    path. The returned ``diff`` is oriented from the current worktree to the
    checkpoint, so it is exactly what ``apply`` writes. Never commits or pushes.
    """
    raw = str(commit or "").strip()
    if not CHECKPOINT_COMMIT_RE.match(raw):
        raise WorktreeError(f"invalid checkpoint commit: {commit!r}")
    verified = git(path, ["rev-parse", "--verify", "--quiet", f"{raw}^{{commit}}"])
    if verified.returncode != 0:
        raise WorktreeError(f"checkpoint commit not found in {path}: {raw}")
    resolved = verified.stdout.strip()
    pathspec = [file_path] if file_path else ["."]
    diff = git(path, ["diff", "--no-color", "--no-ext-diff", "-R", resolved, "--", *pathspec])
    if diff.returncode != 0:
        raise WorktreeError(
            f"diff from checkpoint failed: {diff.stderr.strip() or 'git diff failed'}"
        )
    result = {"commit": resolved, "diff": diff.stdout, "applied": False}
    if apply:
        restored = git(path, ["checkout", resolved, "--", *pathspec])
        if restored.returncode != 0:
            raise WorktreeError(
                f"restore from checkpoint failed: {restored.stderr.strip() or 'git checkout failed'}"
            )
        result["applied"] = True
    return result


def gh_pr_for(repo: Path, branch: str) -> dict | None:
    """Best PR for ``branch``; ``{}`` when there is none, ``None`` if lookup failed."""
    completed = subprocess.run(
        [
            "gh", "pr", "list", "--head", branch, "--state", "all", "--limit", "10",
            "--json", "number,state,mergeCommit,headRefOid,url",
        ],
        cwd=str(repo),
        capture_output=True,
        text=True,
        timeout=90,
    )
    if completed.returncode != 0:
        return None
    try:
        data = json.loads(completed.stdout or "[]")
    except json.JSONDecodeError:
        return None
    if not isinstance(data, list) or not data:
        return {}
    priority = {"MERGED": 0, "OPEN": 1}
    return sorted(data, key=lambda item: priority.get(str(item.get("state") or "").upper(), 2))[0]


@dataclass
class PruneCandidate:
    path: Path
    branch: str
    agent: str
    task: str
    age_seconds: float
    head: str = ""
    pr: int | None = None
    merge_sha: str | None = None
    status: str = "skip"  # skip | prune | pruned
    reason: str = ""

    def as_dict(self) -> dict:
        return {
            "path": str(self.path),
            "branch": self.branch,
            "agent": self.agent,
            "task": self.task,
            "age_days": round(self.age_seconds / 86400, 1),
            "head": self.head,
            "pr": self.pr,
            "merge_sha": self.merge_sha,
            "status": self.status,
            "reason": self.reason,
        }


def scan_private(
    repo: Path,
    older_than: timedelta,
    *,
    agent: str | None = None,
    now: datetime | None = None,
    pr_lookup=None,
) -> list[PruneCandidate]:
    """Evaluate every private worktree in ``repo`` for pruning.

    A worktree is prunable only when it is clean, older than ``older_than`` and
    its branch belongs to a merged PR (and has not moved since that merge).
    Everything else is reported with a reason, never silently dropped.
    """
    repo = Path(repo).resolve()
    now = now or datetime.now(tz=timezone.utc)
    lookup = pr_lookup or gh_pr_for
    protected = set(PROTECTED_BRANCHES) | {default_branch(repo)}
    candidates: list[PruneCandidate] = []

    for entry in list_worktrees(repo):
        path = Path(entry["path"]).resolve()
        try:
            relative = path.relative_to(repo).as_posix()
        except ValueError:
            continue
        match = PRIVATE_PATH_RE.match(relative)
        if not match:
            continue
        owner = match.group("agent")
        if agent and owner != agent:
            continue
        branch = entry.get("branch") or ""
        head = entry.get("head") or ""
        candidate = PruneCandidate(
            path=path, branch=branch, agent=owner, task=match.group("task"), age_seconds=0.0, head=head
        )

        if not branch:
            candidate.reason = "detached HEAD"
        elif branch in protected:
            candidate.reason = f"protected branch {branch}"
        else:
            committed = commit_time(repo, branch)
            if committed is None:
                candidate.reason = "branch has no commit"
            else:
                candidate.age_seconds = (now - committed).total_seconds()
                if candidate.age_seconds < older_than.total_seconds():
                    candidate.reason = f"younger than {format_age(older_than)}"
                else:
                    clean, reason = is_clean(path)
                    if not clean:
                        candidate.reason = reason
                    else:
                        state = lookup(repo, branch)
                        if state is None:
                            candidate.reason = "PR lookup failed"
                        elif not state:
                            candidate.reason = "no PR for branch"
                        else:
                            candidate.pr = state.get("number")
                            pr_state = str(state.get("state") or "").upper()
                            merge = state.get("mergeCommit")
                            candidate.merge_sha = merge.get("oid") if isinstance(merge, dict) else None
                            tip = state.get("headRefOid")
                            if pr_state != "MERGED":
                                candidate.reason = f"PR #{candidate.pr} is {pr_state.lower() or 'unknown'}"
                            elif tip and head and tip != head:
                                candidate.reason = f"branch moved after PR #{candidate.pr} merged"
                            else:
                                candidate.status = "prune"
                                candidate.reason = f"PR #{candidate.pr} merged"
        candidates.append(candidate)
    return candidates


def prune_private(
    repo: Path,
    older_than: timedelta,
    *,
    apply: bool = False,
    agent: str | None = None,
    now: datetime | None = None,
    pr_lookup=None,
) -> dict:
    """Scan (and with ``apply`` remove) merged private worktrees and their branches.

    Dry-run is the default: nothing is deleted unless ``apply`` is true, and
    ``git worktree remove`` still refuses a worktree that changed after the
    clean check because it runs without ``--force``.
    """
    repo = Path(repo).resolve()
    candidates = scan_private(repo, older_than, agent=agent, now=now, pr_lookup=pr_lookup)
    for candidate in candidates:
        if candidate.status != "prune" or not apply:
            continue
        completed = git(repo, ["worktree", "remove", str(candidate.path)])
        if completed.returncode != 0:
            candidate.status = "skip"
            candidate.reason = "worktree remove failed: " + (
                completed.stderr.strip() or f"exit {completed.returncode}"
            )
            continue
        candidate.status = "pruned"
        if candidate.branch and branch_exists(repo, candidate.branch):
            deleted = git(repo, ["branch", "-D", candidate.branch])
            if deleted.returncode != 0:
                candidate.reason += "; branch delete failed: " + (
                    deleted.stderr.strip() or f"exit {deleted.returncode}"
                )
    payload = [candidate.as_dict() for candidate in candidates]
    return {
        "repo": str(repo),
        "older_than_seconds": int(older_than.total_seconds()),
        "apply": bool(apply),
        "candidates": payload,
        "pruned": [item for item in payload if item["status"] == "pruned"],
        "prunable": [item for item in payload if item["status"] == "prune"],
        "skipped": [item for item in payload if item["status"] == "skip"],
    }
