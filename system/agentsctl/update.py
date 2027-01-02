"""In-repo self-update: fast-forward ``main``, refresh deps, verify, queue a restart.

This is the only supported updater for an install. It replaces site-local
scripts (for example a ``~/.local/bin/agents-update`` wrapper) so every host
follows the same rules:

* fast-forward only — never reset, force, merge a divergent history, or push;
* tolerate the churn the supervisor writes under ``agents/*/memory/``,
  ``agents/*/journal/`` and ``shared/memory/`` (``--strict`` refuses it too);
* refresh dependencies only when the incoming diff touches a manifest;
* run ``init``/``doctor``/``status``/``metrics`` as a smoke test;
* build the merged commit into a release and activate it before queueing the
  restart, so the supervisor imports the new code instead of a stale release
  (a fast-forward alone only moves the checkout);
* queue a supervisor restart instead of restarting from inside a run.

The command never opens a pull request and never merges: it moves a checkout
forward along an already-published history.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

try:
    import tomllib
except ImportError:  # pragma: no cover - Python 3.10
    tomllib = None  # type: ignore[assignment]

from . import canary_slot
from . import deploy as deploy_mod
from . import restart as restart_mod
from .checkout_guard import (
    REGISTRY_REL,
    is_bookkeeping_path,
    registry_edit_is_redundant,
)
from .config import Settings

MEMORY_PATTERNS = ("agents/*/memory", "agents/*/memory/*", "agents/*/journal", "agents/*/journal/*", "shared/memory", "shared/memory/*")
CHECK_COMMANDS = (
    ("init", ["init"]),
    ("doctor", ["doctor"]),
    # --no-prs keeps the smoke check local: a slow GitHub API must not time
    # out the hourly update tick.
    ("status", ["status", "--no-prs"]),
    ("metrics", ["metrics", "--days", "1"]),
)
RESTART_HINT = "systemctl --user show agentsctl.service -p ActiveEnterTimestamp"
#: Gate-day canary slot guard: an update must not start when it could cross a
#: guarded quarter-hour window (fast-forward + release build/activate + restart
#: queue). 120s is the observed apply envelope with headroom.
GATE_UPDATE_SPAN_SECONDS = 120.0

# Copilot CLI release watch (ops): the pinned CLI is the request builder for the
# provider 400s we cannot fix in-repo, so a newer stable is the only real fix.
CLI_DIST_TAGS_URL = "https://registry.npmjs.org/-/package/@github/copilot/dist-tags"
CLI_RELEASE_TIMEOUT = 3.0


def pinned_cli_version(home: Path) -> str | None:
    """The checkout's ``system/config/copilot-version.txt`` value, if valid."""
    try:
        value = (home / "system" / "config" / "copilot-version.txt").read_text(
            encoding="utf-8"
        ).strip()
    except OSError:
        return None
    return value if _version_tuple(value) else None


def _version_tuple(text: str | None) -> tuple[int, ...] | None:
    match = re.match(r"^(\d+)\.(\d+)\.(\d+)$", (text or "").strip())
    return tuple(int(part) for part in match.groups()) if match else None


def _fetch_dist_tags(url: str = CLI_DIST_TAGS_URL, timeout: float = CLI_RELEASE_TIMEOUT) -> dict:
    with urllib.request.urlopen(url, timeout=timeout) as response:
        data = json.loads(response.read().decode("utf-8"))
    return data if isinstance(data, dict) else {}


def cli_release_report(pinned: str | None, *, fetch=None) -> dict:
    """Compare the pinned Copilot CLI with the newest published stable release.

    Best effort: the update tick must not fail offline, so an unreachable
    registry reports ``checked: false`` with the reason instead of raising.
    """
    report: dict = {
        "checked": False,
        "pinned": pinned,
        "latest": None,
        "prerelease": None,
        "update_available": False,
    }
    try:
        tags = (fetch or _fetch_dist_tags)()
    except Exception as exc:  # network, DNS, TLS, bad JSON
        report["reason"] = f"{type(exc).__name__}: {exc}"
        return report
    latest = tags.get("latest") if isinstance(tags.get("latest"), str) else None
    prerelease = tags.get("prerelease") if isinstance(tags.get("prerelease"), str) else None
    report.update({"checked": True, "latest": latest, "prerelease": prerelease})
    current, newest = _version_tuple(pinned), _version_tuple(latest)
    report["update_available"] = bool(current and newest and newest > current)
    return report


class UpdateError(RuntimeError):
    """A refused or failed update. ``exit_code`` is the CLI status to use."""

    def __init__(self, message: str, exit_code: int = 2, paths: list[str] | None = None):
        super().__init__(message)
        self.exit_code = exit_code
        self.paths = paths or []


def _git(home: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    try:
        completed = subprocess.run(
            ["git", "-C", str(home), *args], capture_output=True, text=True, timeout=120
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise UpdateError(f"cannot run git: {exc}") from exc
    if check and completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip()
        raise UpdateError(f"git {' '.join(args)} failed: {detail}")
    return completed


def _git_path(home: Path, name: str) -> Path | None:
    location = _git(home, "rev-parse", "--git-path", name).stdout.strip()
    return home / location if location else None


def _unmerged_paths(home: Path) -> list[str]:
    """Index paths with unmerged entries; empty when the index has no conflict."""
    completed = _git(home, "diff", "--name-only", "--diff-filter=U", check=False)
    return [line for line in completed.stdout.splitlines() if line.strip()]


def _sha(home: Path, rev: str) -> str:
    return _git(home, "rev-parse", rev).stdout.strip()


def _is_memory_path(path: str) -> bool:
    return any(fnmatch.fnmatchcase(path, pattern) for pattern in MEMORY_PATTERNS)


def _is_dependency_file(path: str) -> bool:
    name = Path(path).name
    if path == "system/pyproject.toml":
        return True
    if name == "setup.py":
        return True
    if fnmatch.fnmatchcase(name, "requirements*.txt"):
        return True
    return name.endswith(".lock")


def _dirty_paths(home: Path) -> list[str]:
    output = _git(home, "status", "--porcelain", "--untracked-files=no").stdout
    paths: list[str] = []
    for line in output.splitlines():
        entry = line[3:]
        if " -> " in entry:  # rename: judge the destination path
            entry = entry.split(" -> ", 1)[1]
        paths.append(entry.strip().strip('"'))
    return paths


def _dirty_paths_matching(home: Path, paths: list[str], rev: str) -> list[str]:
    """Dirty paths whose worktree bytes already match ``rev``.

    Local config writers re-serialize whole files (``workspace add`` and project
    registration rewrite ``system/config/org.json`` through
    ``update_json_atomic``), so a path can read as modified while holding a
    superseded copy of what ``rev`` already stores. Those carry no local work.
    """
    matched: list[str] = []
    for path in paths:
        if _git(home, "cat-file", "-e", f"{rev}:{path}", check=False).returncode != 0:
            continue
        if _git(home, "diff", "--quiet", rev, "--", path, check=False).returncode == 0:
            matched.append(path)
    return matched


def _untracked_paths(home: Path) -> list[str]:
    output = _git(home, "ls-files", "--others", "--exclude-standard").stdout
    return [line.strip() for line in output.splitlines() if line.strip()]


def _project_dependencies(settings: Settings) -> list[str]:
    """Dependencies declared by the system package's ``[project]`` table."""
    manifest = settings.home / "system" / "pyproject.toml"
    if not manifest.is_file():
        return []
    if tomllib is None:
        raise UpdateError(
            "Python 3.11+ is required to read system/pyproject.toml dependencies; "
            f"inspect {manifest} and install them manually",
            exit_code=1,
        )
    try:
        data = tomllib.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise UpdateError(f"cannot read {manifest}: {exc}", exit_code=1) from exc
    return [str(item) for item in (data.get("project", {}).get("dependencies") or [])]


def _refresh_deps(settings: Settings, dependencies: list[str]) -> bool:
    """``pip install -e <home>/system`` from ``AGENTS_VENV``; returns True when run."""
    venv = (os.environ.get("AGENTS_VENV") or "").strip()
    if not venv:
        raise UpdateError(
            "dependencies changed but AGENTS_VENV is unset; set it to the virtualenv "
            "that runs the supervisor (e.g. AGENTS_VENV=$HOME/.venvs/agents)"
        )
    pip = Path(venv).expanduser() / "bin" / "pip"
    if not pip.is_file():
        raise UpdateError(f"AGENTS_VENV has no pip at {pip}")
    try:
        completed = subprocess.run(
            [str(pip), "install", "-e", str(settings.home / "system")],
            capture_output=True,
            text=True,
            timeout=900,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise UpdateError(f"pip install failed: {exc}") from exc
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip().splitlines()
        raise UpdateError(f"pip install -e {settings.home / 'system'} failed: {detail[-1] if detail else 'unknown'}")
    return True


def _check_argv(settings: Settings, extra: list[str]) -> list[str]:
    entry = settings.home / "agentsctl"
    if os.access(entry, os.X_OK):
        return [str(entry), "--home", str(settings.home), *extra]
    # installed without an executable wrapper: run the package directly
    env_path = str(settings.home / "system")
    os.environ["PYTHONPATH"] = env_path + (
        os.pathsep + os.environ["PYTHONPATH"] if os.environ.get("PYTHONPATH") else ""
    )
    return [sys.executable, "-m", "agentsctl.cli", "--home", str(settings.home), *extra]


def _run_checks(settings: Settings, emit) -> list[str]:
    """Run init, doctor, status and metrics through the repo wrapper.

    Returns non-critical warnings (currently doctor's) so they land in the
    JSON report instead of aborting the update.
    """
    warnings: list[str] = []
    for label, extra in CHECK_COMMANDS:
        argv = _check_argv(settings, [*extra, "--json"] if label == "doctor" else extra)
        if label == "metrics":
            # the metrics line must stay one line even though the JSON is multiline
            try:
                completed = subprocess.run(argv, capture_output=True, text=True, timeout=300)
            except (OSError, subprocess.SubprocessError) as exc:
                raise UpdateError(f"{label} failed: {exc}", exit_code=1) from exc
            if completed.returncode != 0:
                detail = (completed.stderr or completed.stdout).strip().splitlines()
                raise UpdateError(
                    f"{label} failed (exit {completed.returncode}): {detail[-1] if detail else ''}",
                    exit_code=1,
                )
            emit(f"check: {label} --days 1 ok")
            continue
        try:
            completed = subprocess.run(argv, capture_output=True, text=True, timeout=300)
        except (OSError, subprocess.SubprocessError) as exc:
            raise UpdateError(f"{label} failed: {exc}", exit_code=1) from exc
        if completed.returncode != 0:
            detail = (completed.stderr or completed.stdout).strip().splitlines()
            raise UpdateError(
                f"{label} failed (exit {completed.returncode}): {detail[-1] if detail else ''}",
                exit_code=1,
            )
        if label == "doctor":
            try:
                payload = json.loads(completed.stdout)
            except json.JSONDecodeError:
                payload = {}
            for warning in payload.get("warnings") or []:
                warnings.append(str(warning))
                emit(f"warn: {warning}")
        emit(f"check: {label} ok")
    return warnings


UI_PATH_MARKERS = (
    "system/agentsctl/static/",
    "system/agentsctl/web.py",
    "templates/",
    "showcase/",
)


def touches_ui(paths) -> bool:
    """True when a merged diff can change what the panel serves."""
    return any(any(marker in path for marker in UI_PATH_MARKERS) for path in paths)


def _release_step(settings: Settings, say, *, restart: bool, label: str = "") -> dict:
    """Build HEAD into a release and make it the activated one.

    A fast-forward only moves the checkout. The supervisor imports the
    activated release (``runtime/releases/current``), so without this step it
    keeps running old code until a human runs ``deploy apply``: exactly the
    stale-release crashloop this step closes. Stage 0/1 hosts have no release
    unit (the live unit ExecStarts the checkout), so the step is a no-op there.
    """
    home = settings.home
    head = _sha(home, "HEAD")
    if not deploy_mod.stage2_ready(settings):
        say("release: skipped (no Stage 2 release unit; systemd runs the checkout)")
        return {"state": "skipped:stage2", "head": head}
    active = deploy_mod.active_release(settings)
    if active and head.startswith(active):
        say(f"release: current ({active[:12]})")
        return {"state": "current", "release": active, "head": head}
    released = deploy_mod.create_release(settings, head)
    if not released.get("ok"):
        raise UpdateError(
            f"release build failed: {released.get('error') or 'unknown error'}", exit_code=1
        )
    name = released["release"]
    say(f"release: built {name[:12]} for {head[:12]}")
    if not restart:
        say("release: built but not activated (--no-restart); `deploy status` shows the drift")
        return {"state": "built", "release": name, "head": head}
    reason = (
        f"{label} (deploy activate {name[:12]})"
        if label
        else f"deploy activate {name[:12]}"
    )
    activated = deploy_mod.activate(
        settings, name, reason=reason, by="agentsctl update" if label else "deploy"
    )
    if not activated.get("ok"):
        raise UpdateError(
            f"release activate failed: {activated.get('error') or 'unknown error'}", exit_code=1
        )
    say(f"release: activated {name[:12]}")
    return {"state": "activated", "release": name, "head": head,
            "restart": activated.get("restart_requested")}


def _release_state(settings: Settings) -> dict:
    """Activated release vs checkout, read-only; the drift the updater repairs."""
    head = _sha(settings.home, "HEAD")
    active = deploy_mod.active_release(settings)
    current = bool(active) and head.startswith(active)
    return {"head": head, "activated": active, "current": current,
            "stage2_ready": deploy_mod.stage2_ready(settings)}


def update(
    settings: Settings,
    *,
    strict: bool = False,
    restart: bool = True,
    emit=None,
    now=None,
    gate_slot_guard: bool = True,
) -> dict:
    """Bring ``settings.home`` to ``origin/main`` and return the report dict.

    Raises :class:`UpdateError` when the update is refused or a check fails.
    Nothing is written to the remote and no commit is created: only a
    fast-forward merge of the local branch.
    """
    steps: list[str] = []
    emit = emit or (lambda line: None)

    def say(line: str) -> None:
        steps.append(line)
        emit(line)

    home = settings.home
    if not (home / "agentsctl").is_file():
        raise UpdateError(f"{home} has no agentsctl wrapper; not an org checkout")
    branch = _git(home, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    if branch != "main":
        raise UpdateError(f"refusing to update {branch!r}: switch to main first")
    if gate_slot_guard:
        overlap = canary_slot.operation_overlap(now, span_seconds=GATE_UPDATE_SPAN_SECONDS)
        if overlap is not None:
            head = _sha(home, "HEAD")
            warning = (
                "guard: gate-day canary slot guard deferred this update"
                f" (window {canary_slot.iso(overlap[0])}..{canary_slot.iso(overlap[1])},"
                f" gate pre-close until {canary_slot.CANARY_WINDOW_END});"
                " no fetch, release activation or restart queued"
            )
            say(warning)
            return {
                "from": head,
                "to": head,
                "changed": 0,
                "deps": False,
                "restart": "deferred:canary-slot",
                "web": "deferred:canary-slot",
                "release": {"state": "deferred:canary-slot", "head": head},
                "warnings": [warning],
                "deferred": "canary-slot",
                "steps": steps,
            }
    # Only real operation state blocks an update. Rebase state that git itself
    # reports is a directory; merge/cherry-pick/revert leave a marker *and*
    # unmerged index entries. A bare REBASE_HEAD survives an aborted rebase
    # (`git status` reports nothing), so it is stale: warn and leave it in
    # place for the operator instead of deleting or renaming it.
    for marker in ("rebase-merge", "rebase-apply"):
        path = _git_path(home, marker)
        if path and path.is_dir():
            raise UpdateError("repository is mid-operation (rebase in progress); finish or abort it first")
    unmerged = _unmerged_paths(home)
    for marker, label in (
        ("MERGE_HEAD", "merge"),
        ("CHERRY_PICK_HEAD", "cherry-pick"),
        ("REVERT_HEAD", "revert"),
    ):
        path = _git_path(home, marker)
        if path and path.exists() and unmerged:
            raise UpdateError(f"repository is mid-operation ({label} in progress); finish or abort it first")
    preflight_warnings: list[str] = []

    def resolve_autostash_conflict(paths: list[str], *, context: str) -> None:
        # Upstream wins: the fast-forwarded commits carry the authoritative
        # copy, and the displaced edits stay recoverable in the stash. A path
        # can be unmerged because upstream deleted it (2026-12-21:
        # ``git checkout HEAD -- agents/ops/artifacts/provider-400-*.md`` asked
        # for a file HEAD no longer tracks and failed the tick with "pathspec
        # ... did not match any file(s) known to git"). Index paths are not
        # pathspecs: reset them to HEAD (index + worktree) when upstream still
        # has them and remove them when upstream dropped them.
        for path in paths:
            if _git(home, "cat-file", "-e", f"HEAD:{path}", check=False).returncode == 0:
                _git(home, "reset", "-q", "HEAD", "--", path)
                _git(home, "checkout", "HEAD", "--", path)
            else:
                _git(home, "rm", "-q", "--ignore-unmatch", "--cached", "--", path)
                _git(home, "clean", "-q", "-f", "--", path)
        warning = (
            f"{context} in {len(paths)} path(s) "
            f"({', '.join(paths[:3])}): upstream won, local edits remain in the stash"
        )
        say(f"merge: {warning}")
        preflight_warnings.append(warning)

    if unmerged:
        # A previous autostash conflict can leave unmerged index entries with
        # no operation marker (2026-12-21: UU org/SELF-IMPROVEMENT.md stayed
        # across ticks and every merge failed with "Merging is not possible
        # because you have unmerged files"). Clear bookkeeping conflicts
        # upstream-wins so the shared checkout never stays conflicted; an
        # unmerged code path still refuses loudly.
        code_paths = [path for path in unmerged if not is_bookkeeping_path(path)]
        if code_paths:
            raise UpdateError(
                "unresolved conflict in code path(s) "
                f"{', '.join(code_paths[:3])}; resolve and commit (or restore "
                "from origin/main) before updating",
                paths=code_paths,
            )
        resolve_autostash_conflict(unmerged, context="cleared leftover conflict")
        unmerged = []

    rebase_head = _git_path(home, "REBASE_HEAD")
    if rebase_head and rebase_head.exists():
        warning = "stale REBASE_HEAD from an aborted rebase; ignoring and leaving it in place"
        say(warning)
        preflight_warnings.append(warning)
    say("preflight: on main, no merge/rebase in progress")

    _git(home, "fetch", "--prune", "origin", "main")
    old = _sha(home, "HEAD")
    new = _sha(home, "origin/main")
    say(f"fetch: origin/main {new[:7]}")

    if old == new:
        say("up to date")
        builds = restart_mod.running_builds(settings)
        release = _release_step(
            settings, say, restart=restart, label=f"agentsctl update {old[:7]} -> {new[:7]}"
        )
        if restart and (builds["stale"] or release["state"] == "activated"):
            for name in builds["stale"]:
                say(f"stale: {name} runs build {builds[name]} but HEAD is {builds['head']}")
            if release["state"] == "activated":
                restart_state = f"queued:release {release['release'][:12]}"
                say(f"restart: queued by release activation; verify with `{RESTART_HINT}`")
                web_state = _web_outcome(settings, old, new, say)
            else:
                reason = f"stale build {', '.join(builds['stale'])} -> {new[:7]}"
                restart_mod.request(settings, reason, by="agentsctl update")
                restart_mod.request_web(settings, reason)
                say("restart: queued (checkout already at origin/main, running build is stale)")
                say("web: restart queued (stale build)")
                restart_state = "queued:stale-build"
                web_state = "queued:stale-build"
            report = {
                "from": old,
                "to": new,
                "changed": 0,
                "deps": False,
                "restart": restart_state,
                "web": web_state,
                "release": release,
                "stale": builds["stale"],
                "warnings": preflight_warnings,
            }
            return {**report, "steps": steps}
        say("restart: skipped (nothing changed)")
        say("web: skipped:up_to_date")
        report = {
            "from": old,
            "to": new,
            "changed": 0,
            "deps": False,
            "restart": "skipped",
            "web": "skipped:up_to_date",
            "release": release,
            "warnings": preflight_warnings,
        }
        return {**report, "steps": steps}

    ancestor = _git(home, "merge-base", "--is-ancestor", "HEAD", "origin/main", check=False)
    if ancestor.returncode != 0:
        raise UpdateError("diverged, reconcile manually", paths=[])
    say(f"history: {old[:7]} is behind {new[:7]}")

    dirty = _dirty_paths(home)
    incoming = {path for path in _git(home, "diff", "--name-only", old, new).stdout.splitlines() if path.strip()}
    # Judge with the same predicate the bootstrap guard and selfcheck use, so a
    # checkout ``selfcheck`` calls healthy is one ``update`` can repair.
    refused = [path for path in dirty if strict or not is_bookkeeping_path(path)]
    if refused and not strict:
        # A dirty path whose bytes already equal origin/main holds no local work:
        # the fast-forward writes exactly those bytes. Restore it so the merge
        # cannot trip over its own result. Reflowed config rewrites used to block
        # every tick until someone diffed against origin/main and restored by hand.
        redundant = [
            path for path in _dirty_paths_matching(home, refused, new) if path in incoming
        ]
        if (
            REGISTRY_REL in refused
            and REGISTRY_REL in incoming
            and REGISTRY_REL not in redundant
            and registry_edit_is_redundant(home)
        ):
            # ``workspace add`` leaves a grant in the tracked registry. When the
            # incoming commits already grant it, the local edit holds no work.
            redundant.append(REGISTRY_REL)
        for path in redundant:
            say(f"dirty: {path} already matches {new[:7]}; restoring before merge")
            _git(home, "restore", "--worktree", "--", path)
        refused = [path for path in refused if path not in redundant]
        dirty = [path for path in dirty if path not in redundant]
    if refused:
        for path in refused:
            say(f"dirty: {path}")
        stale = sorted(path for path in refused if path in incoming)
        if stale:
            say(
                f"dirty: {', '.join(stale)} also changed in the incoming commits; "
                f"diff against origin/main (`git diff origin/main -- <path>`) before discarding"
            )
        raise UpdateError(
            "refusing to update with uncommitted code changes; commit, stash or discard them first "
            "(bookkeeping paths such as agent memory, org/, runtime/ and notes/ are ignored unless --strict)",
            paths=refused,
        )
    if dirty:
        say(f"dirty: ignoring {len(dirty)} bookkeeping path(s)")

    # Memory files are live runtime state that the supervisor keeps rewriting;
    # the committed copy is only a snapshot. When an incoming commit also
    # touches one of them, a plain ff merge refuses ("local changes would be
    # overwritten"). Move the live copies aside for the duration of the merge
    # and put them back afterwards: local state stays authoritative, and the
    # upstream snapshot remains readable in git history.
    untracked_memory = [path for path in _untracked_paths(home) if _is_memory_path(path)]
    collided = sorted(
        path for path in {*dirty, *untracked_memory} if path in incoming and _is_memory_path(path)
    )
    live_copies: dict[str, bytes] = {}
    tracked_collided: list[str] = []
    if collided:
        stash_dir = Path(tempfile.mkdtemp(prefix="agentsctl-update-memory-"))
        for path in collided:
            source = home / path
            if source.is_file():
                content = source.read_bytes()
                live_copies[path] = content
                backup = stash_dir / path
                backup.parent.mkdir(parents=True, exist_ok=True)
                backup.write_bytes(content)
        tracked_collided = [path for path in collided if path in set(dirty)]
        if tracked_collided:
            _git(home, "checkout", "--", *tracked_collided)
        for path in collided:
            if path not in set(dirty) and path in set(untracked_memory):
                (home / path).unlink(missing_ok=True)
        say(
            f"memory: {len(collided)} live path(s) also changed in the incoming commits; "
            f"preserving local copies (backup {stash_dir})"
        )

    try:
        merged = _git(home, "merge", "--ff-only", "--autostash", "origin/main", check=False)
        output = (merged.stdout + merged.stderr).strip()
        if merged.returncode != 0:
            leftover = _unmerged_paths(home)
            if leftover and _sha(home, "HEAD") == new:
                # The fast-forward landed and only re-applying the autostash
                # conflicted: clear it upstream-wins instead of failing with
                # the checkout left unmerged for the next tick.
                resolve_autostash_conflict(leftover, context="autostash conflict")
            else:
                raise UpdateError(
                    f"git merge --ff-only --autostash origin/main failed: {output}",
                    paths=leftover,
                )
        if merged.returncode == 0 and "autostash" in output.lower() and "conflict" in output.lower():
            # The fast-forward landed but git could not re-apply the stashed
            # bookkeeping edits. Upstream wins: the merged commits carry the
            # authoritative copy and restoring the live snapshot would quietly
            # overwrite a merged change. The local edits stay in the stash.
            conflicted = _unmerged_paths(home)
            if conflicted:
                resolve_autostash_conflict(conflicted, context="autostash conflict")
            warning = (
                f"autostash conflict in {len(conflicted)} path(s) "
                f"({', '.join(conflicted) or 'none'}): upstream won, local edits left in the stash"
            )
            say(f"merge: {warning}")
            preflight_warnings.append(warning)
    finally:
        for path, content in live_copies.items():
            target = home / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
    say(f"merge: fast-forwarded to {new[:7]}")
    if live_copies:
        say(
            f"memory: restored {len(live_copies)} local memory path(s); "
            f"upstream versions remain at {new[:7]}"
        )

    changed = int(_git(home, "rev-list", "--count", f"{old}..{new}").stdout.strip() or 0)
    touched = _git(home, "diff", "--name-only", old, new).stdout.splitlines()
    if touches_ui(touched):
        say("ui: merged commits touch the panel; a web restart is required to serve them")
    manifest_changed = any(_is_dependency_file(path) for path in touched)
    deps_installed = False
    if not manifest_changed:
        say("deps: no manifest change, skipped")
    else:
        dependencies = _project_dependencies(settings)
        if not dependencies:
            say("deps: manifest changed but project.dependencies is empty, skipped")
        else:
            deps_installed = _refresh_deps(settings, dependencies)
            say(f"deps: installed {len(dependencies)} requirement(s) from {home / 'system'}")

    warnings = preflight_warnings + (_run_checks(settings, say) or [])

    restart_state = "skipped"
    web_state = "skipped:no_restart"
    release = _release_step(
        settings, say, restart=restart, label=f"agentsctl update {old[:7]} -> {new[:7]}"
    )
    if restart:
        if release["state"] == "activated":
            restart_state = f"queued:release {release['release'][:12]}"
            say(f"restart: queued by release activation; verify with `{RESTART_HINT}`")
            web_state = _web_outcome(settings, old, new, say)
        else:
            path = restart_mod.request(settings, f"agentsctl update {old[:7]} -> {new[:7]}", by="agentsctl update")
            restart_state = "queued"
            say(f"restart: queued ({path}); verify with `{RESTART_HINT}`")
            web_state = _web_outcome(settings, old, new, say)
    else:
        say("restart: skipped (--no-restart)")

    report = {
        "from": old,
        "to": new,
        "changed": changed,
        "deps": deps_installed,
        "restart": restart_state,
        "web": web_state,
        "release": release,
        "warnings": warnings,
    }
    return {**report, "steps": steps}


def _web_outcome(settings: Settings, old: str, new: str, say) -> str:
    """Queue or record the panel restart that makes the new build visible.

    Under systemd the queued supervisor restart also restarts
    ``agentsctl-web.service``. Otherwise the request is queued unconditionally:
    the supervisor's ``ensure_web`` starts a stopped panel or restarts a stale
    one. Skipping the request when the panel merely *looked* stopped was how a
    panel running without ``web.json`` kept serving old UI for days.
    """
    supervisor = restart_mod.describe(settings)
    # The supervisor, not update, is the process that can restart the panel unit
    # in its own scope, so queue for both backends. Claiming "restarted" here
    # (the old systemd shortcut) was unchecked: `systemctl restart` succeeds
    # without the MainPID moving, and the panel kept serving the old build while
    # update reported success. Only the panel's /api/health build is proof, and
    # that check now lives in restart_web.
    path = restart_mod.request_web(settings, f"agentsctl update {old[:7]} -> {new[:7]}")
    say(f"web: restart queued ({path}); the supervisor restarts the panel between runs")
    return "queued:systemd" if supervisor["systemd"] else "queued:process backend"


def print_report(report: dict, *, json_output: bool = False) -> None:
    """Print step lines (unless JSON mode) and the final one-line report."""
    keys = ("from", "to", "changed", "deps", "restart", "web", "release", "warnings", "copilot_cli")
    if json_output:
        print(json.dumps({key: report[key] for key in keys if key in report}))
        return
    for line in report.get("steps", []):
        print(line)
    cli = report.get("copilot_cli")
    if cli:
        if not cli.get("checked"):
            print(f"copilot cli: check failed ({cli.get('reason') or 'unknown'})")
        elif not cli.get("latest"):
            print(f"copilot cli: check failed (registry has no latest tag), pinned {cli.get('pinned')}")
        else:
            state = "UPDATE AVAILABLE" if cli.get("update_available") else "up to date"
            line = f"copilot cli: pinned {cli.get('pinned')}, latest {cli.get('latest')} ({state})"
            if cli.get("prerelease"):
                line += f", prerelease {cli['prerelease']}"
            print(line)
    print(json.dumps({key: report.get(key) for key in ("from", "to", "changed", "deps", "restart", "warnings")}))
