"""Refuse to start a run loop from a shared checkout that drifted off ``main``.

A scheduled run inherits whatever ``HEAD`` the shared checkout is on. A leftover
agent branch therefore makes every run execute old code: on 2026-11-21 the root
checkout was parked on ``agent/ops/si-029-prompt-cache`` (10 commits behind
main) and the ``agentsctl update`` timer could not repair it, because that
command refuses to run off ``main``. The failure was silent until someone read
``git status``.

The guard runs at supervisor bootstrap (``run_once`` and ``run_forever`` both call
it) and raises :class:`CheckoutDriftError` with the exact remediation. A home that
is not a git checkout (unit tests, packaged installs) is skipped.

:func:`recover` is the safe half of that remediation: when the tree holds no
uncommitted code changes it switches the shared checkout back to ``main`` and
fast-forwards it. The supervisor calls it only after the guard raises, so a
restart that found a leftover agent branch heals instead of crash-looping under
systemd. Work is never discarded: a dirty code tree, a merge conflict or local
commits on ``main`` are reported and left for the operator. The host-side
``agentsctl watchdog`` repeats this repair when bootstrap itself is the crash:
a crash loop never reaches the supervisor's own self-check. Uncommitted
bookkeeping edits (agent memory, the backlog doc) are carried across the
fast-forward with git's autostash, because merged PRs edit those same files.

``AGENTS_BOOTSTRAP_CHECKOUT_GUARD=0`` disables the guard;
``AGENTS_BOOTSTRAP_CHECKOUT_REPAIR=0`` disables the bootstrap repair;
``AGENTS_CHECKOUT_FETCH=0`` skips the best-effort ``git fetch`` that keeps the
behind check current.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from .config import Settings

# The tracked registry ``agentsctl workspace add`` mutates in place.
REGISTRY_REL = "system/config/org.json"

# Paths whose edits are bookkeeping, not the code a restart must import. Shared
# with ``selfcheck`` so the guard and the health probe agree on what is fatal.
BOOKKEEPING_PREFIXES = (
    "agents/",
    "shared/",
    "runtime/",
    "org/",
    "notes/",
    "outbox/",
    # Delivered mail attachments (<home>/inbox/attachments/<message-id>/). Untracked
    # runtime data: leaving one should not make ``health`` report code dirt and so
    # fail a deploy gate on a host that received an attachment.
    "inbox/",
    ".worktrees/",
    "worktrees/",
    # Root-level QA/output artifacts. Deliverables belong under
    # ``agents/<agent>/artifacts/`` or ``runtime/artifacts/``, but an agent run on
    # 2026-12-21 left ``artifacts/towerrpg-a5-step1/qa/*.png`` at the checkout
    # root; on 2026-12-28 that untracked directory made ``recover()`` refuse and
    # systemd crash-looped until StartLimitBurst. ``.gitignore`` ignores it too;
    # this predicate is the safety net for an older checkout or a dirty tree.
    "artifacts/",
)

# Known checkout-root output paths that are tolerated by ``recover()`` but are
# still misplaced deliverables: the health/doctor stray-output probe flags them
# so agents move outputs under ``agents/<agent>/artifacts/`` or ``runtime/artifacts/``.
ROOT_OUTPUT_DIRS = ("artifacts",)
STRAY_OUTPUT_REMEDY = (
    "move outputs under agents/<agent>/artifacts/ or runtime/artifacts/, "
    "never the checkout root"
)


# Snapshots the supervisor writes beside the registry (``_snapshot_before_shrink``)
# are recovery copies, not code. Leaving one untracked must not block the
# bootstrap repair: on 2026-11-23 two ``org.json.pre-shrink-*`` files made
# ``recover`` refuse to fast-forward, and systemd crash-looped for six hours.
GENERATED_SNAPSHOT_MARKERS = (".pre-shrink-",)

# Log files are runtime output, not the code a restart imports. On 2026-12-11
# three empty replay_pid*.log files at the checkout root were counted as
# uncommitted code, so recover() refused to fast-forward and the watchdog
# escalated instead of healing a drift crash loop.
BOOKKEEPING_SUFFIXES = (".log",)


def is_bookkeeping_path(path: str) -> bool:
    if path.startswith(BOOKKEEPING_PREFIXES):
        return True
    name = path.rsplit("/", 1)[-1]
    if name.endswith(BOOKKEEPING_SUFFIXES):
        return True
    return any(marker in name for marker in GENERATED_SNAPSHOT_MARKERS)


class CheckoutDriftError(RuntimeError):
    """The shared checkout is off ``main`` or behind ``origin/main``."""


def _git(home: Path, *args: str, timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(home), *args], capture_output=True, text=True, timeout=timeout
    )


def inspect(home: Path, *, fetch: bool = True) -> dict | None:
    """Return the checkout's branch/HEAD/origin-main state.

    ``None`` means ``home`` is not a git checkout and the guard does not apply.
    ``fetch`` failures are reported in ``warnings`` and never raise: an offline
    host must still start.
    """
    try:
        top = _git(home, "rev-parse", "--show-toplevel", timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    if top.returncode != 0:
        return None
    branch = _git(home, "rev-parse", "--abbrev-ref", "HEAD", timeout=30).stdout.strip()
    head = _git(home, "rev-parse", "HEAD", timeout=30).stdout.strip()
    report: dict = {
        "branch": branch,
        "head": head,
        "origin_main": None,
        "behind": 0,
        "ahead": 0,
        "warnings": [],
    }
    if fetch:
        try:
            fetched = _git(home, "fetch", "--quiet", "origin", "main", timeout=30)
            if fetched.returncode != 0:
                detail = (fetched.stderr or fetched.stdout).strip().splitlines()
                report["warnings"].append(
                    f"could not fetch origin/main ({detail[-1] if detail else 'failed'}); "
                    "checked against the last known origin/main"
                )
        except (OSError, subprocess.SubprocessError) as exc:
            report["warnings"].append(f"could not fetch origin/main ({exc}); using last known")
    origin = _git(home, "rev-parse", "--verify", "--quiet", "origin/main", timeout=30)
    if origin.returncode != 0:
        return report
    report["origin_main"] = origin.stdout.strip()
    counts = _git(home, "rev-list", "--left-right", "--count", "HEAD...origin/main", timeout=30)
    if counts.returncode == 0:
        parts = counts.stdout.split()
        if len(parts) == 2:
            report["ahead"], report["behind"] = int(parts[0]), int(parts[1])
    return report


def behind_warning(report: dict | None, *, path: Path | None = None) -> str | None:
    """Describe a checkout that is behind origin/main, or ``None`` when current."""
    if not report or not report.get("behind") or not report.get("origin_main"):
        return None
    where = f"{path} is" if path is not None else "checkout is"
    return (
        f"{where} {report['behind']} commit(s) behind origin/main "
        f"({report['head'][:7]}..{report['origin_main'][:7]})"
    )


def inspect_policy(
    home: Path, *, fetch: bool = True, config_rel: str = "system/config/org.json"
) -> dict | None:
    """Read-only staleness check for the org config that ``pr status`` evaluates.

    ``pr status`` reads project policy from the checkout it runs in. When that
    checkout is behind ``origin/main`` (or carries a divergent ``org.json``) the
    verdicts silently describe an old policy. This never raises and never writes:
    callers print ``warnings`` and keep going.
    """
    report = inspect(home, fetch=fetch)
    if report is None:
        return None
    report["config_differs"] = False
    if report["origin_main"]:
        diff = _git(home, "diff", "--quiet", "HEAD", "origin/main", "--", config_rel, timeout=30)
        report["config_differs"] = diff.returncode == 1
    warnings = list(report["warnings"])
    if report["config_differs"]:
        warnings.append(
            f"{config_rel} differs from origin/main: policy below is read from "
            f"{report['branch']!r} ({report['head'][:7]}), not main. "
            "Fix: git merge --ff-only origin/main (or ./agentsctl update)"
        )
    elif report["behind"]:
        warning = behind_warning(report)
        if warning:
            warnings.append(warning)
    report["warnings"] = warnings
    return report


def assert_on_main(settings: Settings, *, fetch: bool = True) -> dict | None:
    """Raise :class:`CheckoutDriftError` unless HEAD is ``main`` at/after origin/main.

    Returns the :func:`inspect` report (or ``None`` when the guard does not apply).
    """
    if not settings.get_bool("AGENTS_BOOTSTRAP_CHECKOUT_GUARD", True):
        return None
    report = inspect(settings.home, fetch=fetch and settings.get_bool("AGENTS_CHECKOUT_FETCH", True))
    if report is None:
        return None
    for warning in report["warnings"]:
        print(f"[checkout] warning: {warning}", file=sys.stderr)
    branch = report["branch"]
    if branch != "main":
        raise CheckoutDriftError(
            f"shared checkout {settings.home} is on {branch!r}, not 'main'. "
            "Scheduled runs would execute that branch's code instead of merged main. "
            "Fix: git switch main && git merge --ff-only origin/main "
            f"(branch is preserved; inspect it with git log --oneline origin/main..{branch})."
        )
    origin_main = report["origin_main"]
    if origin_main and report["behind"]:
        raise CheckoutDriftError(
            f"shared checkout {settings.home} is {report['behind']} commit(s) behind "
            f"origin/main ({report['head'][:7]}..{origin_main[:7]}). "
            "Fix: git merge --ff-only origin/main (or ./agentsctl update). "
            "Set AGENTS_BOOTSTRAP_CHECKOUT_GUARD=0 to start anyway."
        )
    return report


def _porcelain(home: Path) -> list[str]:
    completed = _git(home, "status", "--porcelain", timeout=60)
    if completed.returncode != 0:
        return []
    return [line for line in completed.stdout.splitlines() if line.strip()]


def _read_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _show_json(home: Path, rev_path: str) -> dict | None:
    shown = _git(home, "show", rev_path, timeout=30)
    if shown.returncode != 0:
        return None
    try:
        data = json.loads(shown.stdout)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def registry_edit_is_redundant(home: Path, *, config_rel: str = REGISTRY_REL) -> bool:
    """Whether a dirty registry edit adds nothing that ``origin/main`` lacks.

    ``agentsctl workspace add`` mutates the tracked registry in place, so a
    grant leaves the shared checkout with an uncommitted ``org.json``. A
    fast-forward then refuses, and git's autostash cannot re-apply the edit
    cleanly when the merged commits grant the same directory (both sides add
    the same lines). On 2026-12-12 that left the checkout two commits behind
    main, so ``pr status --project delve`` kept answering "unknown project"
    even though delve was registered upstream.

    True only when HEAD, the working tree and ``origin/main`` all parse and the
    working tree differs from HEAD solely by extra ``workspace.extra_dirs``
    entries that ``origin/main`` already lists. Entries are compared by
    resolved path: ``workspace add`` writes the absolute path while committed
    grants stay site-neutral (relative to the org root), and both name the
    same directory. Anything else - a grant not yet merged, a project edit, a
    revoked directory - stays dirty and blocks the move, so no unmerged grant
    is discarded.
    """
    work = _read_json(home / config_rel)
    head = _show_json(home, f"HEAD:{config_rel}")
    origin = _show_json(home, f"origin/main:{config_rel}")
    if work is None or head is None or origin is None:
        return False
    if work == head or work == origin:
        return True
    work_rest, head_rest = dict(work), dict(head)
    work_ws = work_rest.pop("workspace", None) or {}
    head_ws = head_rest.pop("workspace", None) or {}
    if not isinstance(work_ws, dict) or not isinstance(head_ws, dict):
        return False
    if work_rest != head_rest:
        return False
    work_dirs = work_ws.pop("extra_dirs", None) or []
    head_dirs = head_ws.pop("extra_dirs", None) or []
    if work_ws != head_ws:
        return False
    origin_dirs = (origin.get("workspace") or {}).get("extra_dirs") or []
    if not all(isinstance(item, list) for item in (work_dirs, head_dirs, origin_dirs)):
        return False
    work_set = _resolved_extra_dirs(work_dirs, home)
    head_set = _resolved_extra_dirs(head_dirs, home)
    origin_set = _resolved_extra_dirs(origin_dirs, home)
    if work_set is None or head_set is None or origin_set is None:
        return False
    return head_set <= work_set <= origin_set


def _resolved_extra_dirs(entries: list, home: Path) -> set[str] | None:
    """Resolve ``workspace.extra_dirs`` entries the way runs grant them."""
    resolved: set[str] = set()
    for item in entries:
        if not isinstance(item, str) or not item.strip():
            return None
        path = Path(item).expanduser()
        if not path.is_absolute():
            path = home / path
        resolved.add(str(path.resolve()))
    return resolved


def _unmerged(home: Path) -> list[str]:
    completed = _git(home, "diff", "--name-only", "--diff-filter=U", timeout=60)
    if completed.returncode != 0:
        return []
    return [line for line in completed.stdout.splitlines() if line.strip()]


def _blocked_reason(home: Path) -> str | None:
    """Why the shared checkout cannot be moved without risking lost work."""
    conflicts = _unmerged(home)
    if conflicts:
        return f"merge conflict in {', '.join(conflicts[:3])}; resolve or abort the merge by hand"
    porcelain = _porcelain(home)
    code = [
        line[3:].strip()
        for line in porcelain
        if not is_bookkeeping_path(line[3:].strip())
    ]
    if code:
        untracked = any(
            line.startswith("??") and not is_bookkeeping_path(line[3:].strip())
            for line in porcelain
        )
        hint = f"; if this is stray output, {STRAY_OUTPUT_REMEDY}" if untracked else ""
        return (
            f"{len(code)} uncommitted code path(s): {', '.join(code[:3])}; "
            f"refusing to move the checkout{hint}"
        )
    return None


def root_strays(home: Path) -> list[str] | None:
    """Untracked checkout-root entries that are not known bookkeeping paths.

    Returns ``None`` when ``home`` is not itself a git checkout root. Reports
    the paths that would make :func:`recover` refuse, plus known root output
    directories such as ``artifacts/`` (ignored and tolerated by :func:`recover`
    but still misplaced agent output the probe should surface). A probe error
    returns ``[]``.
    """
    try:
        top = _git(home, "rev-parse", "--show-toplevel", timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    if top.returncode != 0:
        return None
    try:
        if Path(top.stdout.strip()).resolve() != home.resolve():
            return None
    except OSError:
        return None
    try:
        listed = _git(
            home, "ls-files", "--others", "--exclude-standard", "--directory", timeout=60
        )
    except (OSError, subprocess.SubprocessError):
        return []
    strays: set[str] = set()
    if listed.returncode == 0:
        for line in listed.stdout.splitlines():
            entry = line.strip()
            if not entry or is_bookkeeping_path(entry):
                continue
            strays.add(entry)
    for name in ROOT_OUTPUT_DIRS:
        candidate = home / name
        if not candidate.is_dir():
            continue
        tracked = _git(home, "ls-files", "--error-unmatch", name, timeout=30)
        if tracked.returncode != 0:
            strays.add(name + "/")
    return sorted(strays)


def recover(settings: Settings, *, fetch: bool = True) -> dict:
    """Move a drifted shared checkout back to ``main`` without losing work.

    Called by the supervisor after :func:`assert_on_main` raises. Handles the two
    states a leftover branch produces: HEAD on another branch, and ``main``
    behind ``origin/main``. Both are safe only while the tree holds no
    uncommitted code, no conflicted index and no local ``main`` commits; any of
    those returns ``recovered: False`` with a reason instead of acting. The one
    exception is a registry edit that only re-adds ``workspace.extra_dirs``
    entries ``origin/main`` already grants (see
    :func:`registry_edit_is_redundant`): it carries no work, and git's
    autostash cannot re-apply it when the merge adds the same lines.

    Returns ``{"recovered": bool, "actions": [str], "reason": str | None}``.
    """
    if not settings.get_bool("AGENTS_BOOTSTRAP_CHECKOUT_REPAIR", True):
        return {"recovered": False, "actions": [], "reason": "disabled by AGENTS_BOOTSTRAP_CHECKOUT_REPAIR=0"}
    report = inspect(settings.home, fetch=fetch and settings.get_bool("AGENTS_CHECKOUT_FETCH", True))
    if report is None:
        return {"recovered": False, "actions": [], "reason": "not a git checkout"}

    actions: list[str] = []
    branch = report["branch"]
    if branch != "main":
        reason = _blocked_reason(settings.home)
        if reason:
            return {"recovered": False, "actions": actions, "reason": f"on {branch!r}: {reason}"}
        moved = _git(settings.home, "checkout", "main", timeout=120)
        if moved.returncode != 0:
            detail = (moved.stderr or moved.stdout).strip().splitlines()
            return {
                "recovered": False,
                "actions": actions,
                "reason": f"git checkout main failed: {detail[-1] if detail else 'unknown error'}",
            }
        actions.append(f"checked out 'main' from {branch!r} (branch preserved)")
        report = inspect(settings.home, fetch=False) or report

    origin_main = report.get("origin_main")
    if origin_main and report.get("behind"):
        if report.get("ahead"):
            return {
                "recovered": bool(actions),
                "actions": actions,
                "reason": (
                    f"local main is {report['ahead']} commit(s) ahead and {report['behind']} "
                    "behind origin/main; reconcile manually"
                ),
            }
        reason = _blocked_reason(settings.home)
        registry_reset = False
        if reason and registry_edit_is_redundant(settings.home):
            # A workspace grant dirties the tracked registry, and the merged
            # commits may grant the same directory. Resetting the redundant
            # edit lets the fast-forward write the authoritative copy; the
            # autostash cannot re-apply it without conflict markers.
            restored = _git(settings.home, "restore", "--worktree", "--", REGISTRY_REL)
            if restored.returncode == 0:
                registry_reset = True
                reason = _blocked_reason(settings.home)
        if reason:
            return {"recovered": bool(actions), "actions": actions, "reason": reason}
        # Bookkeeping paths are routinely dirty in the shared checkout (agents
        # append memory and flip backlog rows), and the same files are edited by
        # merged PRs. A plain ``--ff-only`` refuses then: on 2026-11-24 a dirty
        # org/SELF-IMPROVEMENT.md and PR #568 collided and systemd restarted for
        # six hours. Autostash carries those edits across the fast-forward.
        merged = _git(
            settings.home, "merge", "--ff-only", "--autostash", "origin/main", timeout=120
        )
        output = (merged.stdout + merged.stderr).strip()
        if merged.returncode != 0:
            detail = output.splitlines()
            return {
                "recovered": bool(actions),
                "actions": actions,
                "reason": f"git merge --ff-only failed: {detail[-1] if detail else 'unknown error'}",
            }
        if registry_reset:
            actions.append(
                f"discarded a redundant {REGISTRY_REL} edit already granted on origin/main"
            )
        actions.append(
            f"fast-forwarded main {report['head'][:7]}..{origin_main[:7]}"
        )
        if "Applied autostash" in output:
            actions.append("bookkeeping edits re-applied after the fast-forward")
        elif "autostash" in output.lower() and "conflict" in output.lower():
            # The checkout moved (the loop can start), but the edits are in the
            # stash; surface that instead of reporting a clean repair.
            actions.append("bookkeeping edits left in the autostash after a conflict; resolve by hand")

    return {"recovered": bool(actions), "actions": actions, "reason": None}
