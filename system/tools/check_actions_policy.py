#!/usr/bin/env python3
"""Guard: GitHub Actions is banned outright, with one project-specific exception.

Policy (human directive 2026-12-02, superseding the release-only policy in
shared memory ``shared.ci-release-only-supersedes-require-ci-scope``): no
GitHub Actions trigger of any kind may exist. Not release, not
``workflow_dispatch``, not tag pushes: every workflow file is a violation.

Exception (human decision 2026-12-28, ``msg_17984219134962cfa3c``; scope
amendment ``agents/pm/artifacts/towerrpg/towerrpg-phase1-scope-amendment-2026-12-28.md``):
the public home-site repository ``Qwarkster/towerrpg`` may use GitHub Actions
as required. The exemption is the explicit ``ACTIONS_EXEMPT_PROJECTS`` slug set
(``towerrpg`` only) and covers workflow files, enabled Actions, ``require_ci:
true`` and required status checks. Every other project stays under the ban, and
local test evidence remains the towerrpg merge gate unless it later sets
``require_ci: true``.

Checks, every project in the org registry (``AGENTS_ORG_CONFIG`` when set, else
``system/config/org.json``):

1. ``merge_policy.require_ci`` is false. A CI gate cannot be satisfied when
   Actions is banned, so the flag is a violation in its own right.
2. Every project checkout outside ``ACTIONS_EXEMPT_PROJECTS`` has an empty
   ``.github/workflows/``. A workflow file present at all is reported with the
   events it declares, whatever they are (``pull_request``, ``push``,
   ``schedule``, ``release``, ``workflow_dispatch``, ``workflow_call``, ...).
3. With ``--remote``: the same check against the GitHub default branch, repo
   settings must report ``actions/permissions.enabled == false``, and ``main``
   must carry no required status checks. A workflow the registry still lists
   whose file reads 404 is a stale entry (Actions disabled keeps it from being
   deleted by ``DELETE /actions/workflows/{id}``); nothing can trigger it, so it
   is inert and not a violation. One exception, from the 2026-12-02
   human decision (option B): the org repo's ``main`` may require
   ``guard/org-tooling-cap``, the status posted only by a passing
   ``agentsctl guard merge``. Any other required check, or any required check on
   another project, is a violation.

Merge readiness is therefore non-draft + non-conflicting + local test evidence.

Usage:
    python3 system/tools/check_actions_policy.py [--remote]

Exit code 1 means the policy is violated; 0 means clean. Local checks skip
projects whose checkout is absent on this host.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CONFIG = ROOT / "system" / "config" / "org.json"
WORKFLOW_DIR = Path(".github") / "workflows"
#: The one required check the org accepts, and the only project allowed to carry
#: it. The 2026-12-02 human decision (msg_179618524576850d2bb, option B) makes
#: ``guard/org-tooling-cap`` required on the org repo's ``main``; it is posted
#: only by a passing ``agentsctl guard merge``. Every other required check — and
#: any required check on another project — stays a violation.
ORG_PROJECT_SLUG = "agents"
ALLOWED_REQUIRED_CHECKS = frozenset({"guard/org-tooling-cap"})
#: Project slugs with a project-specific human exception to the Actions ban.
#: The 2026-12-28 human decision (``msg_17984219134962cfa3c``) permits the
#: public home-site ``Qwarkster/towerrpg`` to use Actions as required. Keyed by
#: slug so the scrubbed ``example-org/towerrpg`` registry placeholder matches;
#: no other project is exempt.
ACTIONS_EXEMPT_PROJECTS = frozenset({"towerrpg"})
#: Per-probe subprocess timeout. A contended or cold disk used to stall the
#: self-check git ls-tree/show calls for minutes (10m39s at 2026-12-26 16:19Z).
GIT_TIMEOUT_SECONDS = 30.0


def _probe_timeout() -> float:
    raw = os.environ.get("AGENTS_ACTIONS_POLICY_GIT_TIMEOUT")
    if raw:
        try:
            return max(0.1, float(raw))
        except ValueError:
            pass
    return GIT_TIMEOUT_SECONDS


def triggers(text: str) -> list[str]:
    """Return the event names declared in a workflow's top-level ``on:`` block."""
    lines = text.splitlines()
    out: list[str] = []
    for i, line in enumerate(lines):
        if line.strip() == "on:" and line == line.lstrip():
            base = None
            for nxt in lines[i + 1 :]:
                if nxt and not nxt.startswith((" ", "\t", "#")):
                    break
                stripped = nxt.strip().lstrip("-").strip()
                if not stripped or stripped.startswith("#"):
                    continue
                indent = len(nxt) - len(nxt.lstrip())
                base = indent if base is None else base
                if indent != base:  # nested option, not an event name
                    continue
                name = stripped.split(":")[0].strip().strip("'\"")
                if name and name not in out:
                    out.append(name)
            break
        if line.startswith("on:") and "[" in line:  # inline list, e.g. on: [push]
            body = line.split("[", 1)[1].rstrip("]")
            return [p.strip().strip("'\"") for p in body.split(",") if p.strip()]
    return out


def workflow_violations(workflows: dict[str, str]) -> list[str]:
    """Map workflow filename -> text; every workflow is a violation."""
    problems = []
    for name, text in sorted(workflows.items()):
        events = triggers(text)
        declared = ", ".join(events) if events else "no parseable trigger"
        problems.append(
            f"{name}: workflow present ({declared}); GitHub Actions is banned"
        )
    return problems


def _exempt(slug: str) -> bool:
    return slug in ACTIONS_EXEMPT_PROJECTS


def registry_violations(config: dict) -> list[str]:
    """``require_ci`` is illegal under the release-only policy.

    No CI may run, so no project can satisfy a CI gate: flag the flag itself,
    independently of the repo's triggers (``local_violations`` reports those).
    Projects in ``ACTIONS_EXEMPT_PROJECTS`` may set it when they opt in to CI.
    """
    problems = []
    for slug, entry in config.get("projects", {}).items():
        if _exempt(slug):
            continue
        if entry.get("merge_policy", {}).get("require_ci") is not True:
            continue
        problems.append(
            f"{slug}: merge_policy.require_ci must be false "
            "(GitHub Actions is banned; no CI can gate merges)"
        )
    return problems


def registry_path() -> Path:
    """Registry this check audits: a site's ``AGENTS_ORG_CONFIG``, else the shipped one."""
    override = os.environ.get("AGENTS_ORG_CONFIG")
    if override:
        return Path(override).expanduser()
    return CONFIG


def _local_workflow_texts(path: Path) -> dict[str, str]:
    wfdir = path / WORKFLOW_DIR
    if not wfdir.is_dir():
        return {}
    return {
        f.name: f.read_text(encoding="utf-8", errors="replace")
        for f in sorted(wfdir.iterdir())
        if f.suffix in (".yml", ".yaml")
    }


def _workflow_texts(path: Path) -> dict[str, str]:
    """Workflow files as merged on origin/main, falling back to the checkout.

    Every git probe is time-bounded: on a cold or contended disk an unbounded
    ``git ls-tree``/``show`` stalled the supervisor self-check for 10m39s.
    """
    if not (path / ".git").exists():
        # Not a checkout root: running git here could resolve an outer repository
        # (e.g. a temp fixture under the org checkout) and report its tree.
        return _local_workflow_texts(path)
    git = ["git", "-C", str(path)]
    timeout = _probe_timeout()
    try:
        listing = subprocess.run(
            [*git, "ls-tree", "-r", "--name-only", "origin/main", f"{WORKFLOW_DIR.as_posix()}/"],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        listing = None
    if listing is not None and listing.returncode == 0:
        files: dict[str, str] = {}
        for rel in listing.stdout.split():
            try:
                shown = subprocess.run(
                    [*git, "show", f"origin/main:{rel}"],
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                )
            except subprocess.TimeoutExpired:
                shown = None
            if shown is not None and shown.returncode == 0:
                files[Path(rel).name] = shown.stdout
                continue
            # A timed-out or failed show falls back to the local checkout copy so
            # a real workflow file is not silently missed.
            local = path / rel
            try:
                if local.is_file():
                    files[Path(rel).name] = local.read_text(
                        encoding="utf-8", errors="replace"
                    )
            except OSError:
                pass
        return files
    return _local_workflow_texts(path)


def local_violations(config: dict) -> list[str]:
    """No-workflow check for every non-exempt project."""
    problems = []
    for slug, entry in config.get("projects", {}).items():
        if _exempt(slug):
            continue
        path = Path(entry.get("path", ""))
        if not entry.get("path") or not path.is_dir():
            continue
        problems.extend(
            f"{slug}/{p}" for p in workflow_violations(_workflow_texts(path))
        )
    return problems


def _gh(*args: str) -> subprocess.CompletedProcess:
    timeout = _probe_timeout()
    try:
        return subprocess.run(
            ["gh", *args], capture_output=True, text=True, timeout=timeout
        )
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(
            ["gh", *args], 124, "", f"gh timed out after {timeout:g}s"
        )


def _content_absent(result: subprocess.CompletedProcess) -> bool:
    """True when a contents read failed because the path does not exist."""
    output = f"{result.stdout or ''}{result.stderr or ''}"
    return "HTTP 404" in output or '"status": "404"' in output


def remote_violations(config: dict) -> list[str]:
    problems = []
    for slug, entry in config.get("projects", {}).items():
        if _exempt(slug):
            # Exempt before touching ``repo``: the shipped registry carries the
            # ``example-org/towerrpg`` placeholder, which the host repo map
            # resolves only inside ``Org.load``, not in this raw-JSON audit.
            continue
        repo = entry.get("repo")
        if not repo:
            continue
        listing = _gh("api", f"repos/{repo}/actions/workflows")
        if listing.returncode:
            problems.append(f"{slug}: cannot list workflows ({listing.stderr.strip()[:80]})")
            continue
        for wf in json.loads(listing.stdout).get("workflows", []):
            name = wf.get("path", "").rsplit("/", 1)[-1]
            content = _gh("api", f"repos/{repo}/contents/{wf.get('path')}")
            if content.returncode:
                if _content_absent(content):
                    continue  # stale registry entry; nothing can trigger it
                problems.append(f"{slug}/{name}: cannot read workflow")
                continue
            text = base64.b64decode(json.loads(content.stdout)["content"]).decode("utf-8", "replace")
            problems.extend(f"{slug}/{p}" for p in workflow_violations({name: text}))
        perms = _gh("api", f"repos/{repo}/actions/permissions")
        if perms.returncode == 0 and json.loads(perms.stdout).get("enabled"):
            problems.append(
                f"{slug}: Actions is enabled in repo settings "
                "(set actions/permissions enabled=false)"
            )
        prot = _gh("api", f"repos/{repo}/branches/main/protection")
        if prot.returncode == 0:
            checks = json.loads(prot.stdout).get("required_status_checks") or {}
            contexts = set(checks.get("contexts") or [])
            extra = contexts
            if slug == ORG_PROJECT_SLUG:
                extra = contexts - ALLOWED_REQUIRED_CHECKS
            if extra:
                problems.append(f"{slug}: main requires status checks {sorted(extra)}")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--remote", action="store_true", help="also audit GitHub")
    args = parser.parse_args(argv)
    config = json.loads(registry_path().read_text(encoding="utf-8"))
    problems = registry_violations(config) + local_violations(config)
    if args.remote:
        problems += remote_violations(config)
    if problems:
        print("GitHub Actions ban VIOLATED:")
        for problem in problems:
            print(f"  - {problem}")
        return 1
    exempt = sorted(
        slug for slug in config.get("projects", {}) if _exempt(slug)
    )
    suffix = f"; Actions exempt: {', '.join(exempt)}" if exempt else ""
    print(f"GitHub Actions ban: clean (no workflows, Actions disabled{suffix})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
