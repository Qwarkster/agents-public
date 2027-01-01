"""Bootstrap a new project from a stack template.

``agentsctl project new`` performs steps 2-5 of the "New project from scratch"
workflow in ``org/WORKFLOWS.md``:

2. GitHub remote — ``gh repo create <owner>/<slug> --private`` runs **first**, with no
   ``--source`` and no push. If it fails the plan aborts before any scaffold,
   ``org.json`` registration or workspace work: a missing remote is a blocker;
3. scaffold — ``mkdir -p``, ``git init -b main``, attach the existing remote
   (``git remote add origin``), seed the template, first commit,
   ``git push -u origin main``, then branch protection on ``main``;
4. permissions — register the project in ``system/config/org.json``;
5. sandbox — grant the project path in ``workspace.extra_dirs`` when needed.

Every step is idempotent: a second run reports ``skip`` for work already done and
changes nothing. The command is a dry run unless ``apply`` is true.

Stack templates live under ``shared/templates/project/``: ``python``, ``node``,
``static``, ``godot`` and ``rust``. ``godot`` ships ``tools/verify.sh`` for
headless verification; run it as ``bash tools/verify.sh`` because seeding
writes files with mode 0644. ``rust`` is a Cargo workspace with a pure
``core`` crate and a ``server`` crate; its gate is ``cargo test --workspace``.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from . import location, worktree as worktree_store
from .config import ConfigError, Org, Settings, update_json_atomic

TEMPLATES = ("python", "node", "static", "godot", "rust")
DEFAULT_TEMPLATE = "python"
DEFAULT_OWNER = "example-org"
DEFAULT_LEAD = "pm"
DEFAULT_CONTRIBUTORS = ("main", "implementer", "reviewer", "generalist")
# Shell rules match the command plus first-level subcommand only (e.g. "git
# push"), so a flag-level force-push deny cannot be expressed. Force-push
# protection is applied by branch protection (see ``PROTECTION``).
DEFAULT_DENY = ("write(copilot.env)",)
DEFAULT_PURPOSE = "New project scaffolded by the agent org."
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}[a-z0-9]$")
PLACEHOLDER_RE = re.compile(r"\{\{(\w+)\}\}")

# Branch protection: no force-push and no deletion. Direct pushes stay possible
# for anyone with write access, so keeping agents off main is process, not this rule.
# ``enforce_admins`` stays off so the lead can still merge through the API.
# No required CI checks: Actions is advisory until formal releases exist, and a
# dispatch-only workflow would otherwise block every merge.
PROTECTION = {
    "required_status_checks": None,
    "enforce_admins": False,
    "required_pull_request_reviews": None,
    "restrictions": None,
    "allow_force_pushes": False,
    "allow_deletions": False,
}


# GitHub only offers branch protection on private repositories for paid plans.
# On a free account the API answers 403 with this message; the step is then
# reported as ``warn`` instead of failing the whole bootstrap.
PROTECTION_UNAVAILABLE = "Upgrade to GitHub Pro or make this repository public"


class ProjectError(RuntimeError):
    """Raised when a bootstrap step cannot be completed."""


@dataclass
class Step:
    name: str
    status: str  # "create" | "skip" | "update" | "warn"
    detail: str
    command: list[str] | None = None

    def as_dict(self) -> dict:
        return {"step": self.name, "status": self.status, "detail": self.detail, "command": self.command}


@dataclass
class Plan:
    slug: str
    template: str
    repo: str
    path: Path
    private: bool
    purpose: str
    steps: list[Step] = field(default_factory=list)
    files: list[str] = field(default_factory=list)
    org_entry: dict = field(default_factory=dict)
    verification: list[str] = field(default_factory=list)

    @property
    def changes(self) -> list[Step]:
        return [step for step in self.steps if step.status != "skip"]

    def as_dict(self) -> dict:
        return {
            "slug": self.slug,
            "template": self.template,
            "repo": self.repo,
            "path": str(self.path),
            "private": self.private,
            "purpose": self.purpose,
            "steps": [step.as_dict() for step in self.steps],
            "files": self.files,
            "org_entry": self.org_entry,
            "verification": self.verification,
        }


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def templates_root(settings: Settings) -> Path:
    override = settings.get("AGENTS_TEMPLATES_DIR")
    if override:
        return Path(override).expanduser().resolve()
    return settings.home / "shared" / "templates" / "project"


def validate_slug(slug: str) -> str:
    slug = (slug or "").strip().lower()
    if not SLUG_RE.match(slug):
        raise ConfigError(
            f"invalid slug {slug!r}: use 2-64 lowercase letters, digits and hyphens, "
            "starting and ending with a letter or digit"
        )
    return slug


def module_name(slug: str) -> str:
    return slug.replace("-", "_")


def render(text: str, values: dict[str, str]) -> str:
    def replace(match: re.Match) -> str:
        key = match.group(1)
        if key not in values:
            raise ProjectError(f"template placeholder {{{{{key}}}}} has no value")
        return values[key]

    return PLACEHOLDER_RE.sub(replace, text)


def template_files(root: Path) -> list[Path]:
    if not root.is_dir():
        raise ProjectError(f"template directory not found: {root}")
    return sorted(path for path in root.rglob("*") if path.is_file())


def _git(path: Path, args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(path), *args], capture_output=True, text=True, timeout=120
    )


def _gh(
    args: list[str], cwd: Path | None = None, input_text: str | None = None
) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["gh", *args],
        cwd=str(cwd) if cwd else None,
        input=input_text,
        capture_output=True,
        text=True,
        timeout=180,
    )


def _repo_exists(repo: str) -> bool:
    completed = _gh(["repo", "view", repo, "--json", "name"])
    return completed.returncode == 0


def _remote_has_main(repo: str) -> bool:
    completed = _gh(["api", f"repos/{repo}/branches/main"])
    return completed.returncode == 0


def _origin_url(path: Path) -> str | None:
    if not path.is_dir():
        return None
    completed = _git(path, ["remote", "get-url", "origin"])
    if completed.returncode != 0:
        return None
    url = (completed.stdout or "").strip()
    return url or None


def _same_remote(url: str | None, repo: str) -> bool:
    if not url:
        return False
    cleaned = url.strip().rstrip("/")
    if cleaned.endswith(".git"):
        cleaned = cleaned[:-4]
    return cleaned.endswith(repo)


def _remote_url(repo: str) -> str:
    return f"https://github.com/{repo}.git"


def _protection_exists(repo: str) -> bool:
    completed = _gh(["api", f"repos/{repo}/branches/main/protection"])
    return completed.returncode == 0


def _protection_unavailable(completed: subprocess.CompletedProcess) -> bool:
    return completed.returncode != 0 and PROTECTION_UNAVAILABLE in (completed.stderr or "")


def _workspace_granted(org: Org, path: Path) -> bool:
    for raw in org.extra_dirs:
        granted = Path(raw).expanduser()
        if not granted.is_absolute():
            granted = org.source.parents[2] / granted
        granted = granted.resolve()
        if path == granted or granted in path.parents:
            return True
    return False


def _org_entry(slug: str, repo: str, path: Path, site: str) -> dict:
    return {
        "repo": repo,
        "path": str(path),
        "site": site,
        "lead": DEFAULT_LEAD,
        "contributors": list(DEFAULT_CONTRIBUTORS),
        "merge_policy": {"require_ci": False, "require_lead_approval": False},
        "allow": ["all"],
        "deny": list(DEFAULT_DENY),
    }


def _verification(slug: str) -> list[str]:
    return [
        f"./agentsctl pr status --project {slug} --json",
        f"./agentsctl worktree ensure --project {slug}",
    ]


# ---------------------------------------------------------------------------
# plan
# ---------------------------------------------------------------------------


def build_plan(
    settings: Settings,
    org: Org,
    slug: str,
    template: str = DEFAULT_TEMPLATE,
    private: bool = True,
    purpose: str | None = None,
    owner: str = DEFAULT_OWNER,
    projects_dir: Path | None = None,
) -> Plan:
    slug = validate_slug(slug)
    template = (template or DEFAULT_TEMPLATE).lower()
    if template not in TEMPLATES:
        raise ConfigError(f"unknown template {template!r}; choose from {', '.join(TEMPLATES)}")
    root = templates_root(settings) / template
    if not root.is_dir():
        raise ProjectError(f"template {template!r} not found under {templates_root(settings)}")

    base = Path(projects_dir).expanduser().resolve() if projects_dir else settings.home.parent
    path = base / slug
    repo = f"{owner}/{slug}"
    purpose = (purpose or DEFAULT_PURPOSE).strip()
    try:
        site = location.load(settings).name
    except location.LocationError:
        site = location.DEFAULT_LOCATION
    plan = Plan(
        slug=slug,
        template=template,
        repo=repo,
        path=path,
        private=private,
        purpose=purpose,
        org_entry=_org_entry(slug, repo, path, site),
        verification=_verification(slug),
    )

    # 2. GitHub remote — the first executed step. Creating the empty remote here
    # means apply_plan() aborts before scaffold, org.json or workspace work when
    # ``gh repo create`` fails. No ``--source``/``--push``: the push is its own
    # step once the local commit exists.
    exists = _repo_exists(repo)
    plan.steps.append(
        Step(
            "github",
            "skip" if exists else "create",
            f"{repo} exists (remote created first)"
            if exists
            else f"gh repo create {repo} --{'private' if private else 'public'} (empty remote, no push yet)",
            None
            if exists
            else [
                "gh",
                "repo",
                "create",
                repo,
                "--private" if private else "--public",
                "--description",
                purpose,
            ],
        )
    )

    # 3. scaffold
    if path.exists() and not path.is_dir():
        raise ProjectError(f"{path} exists and is not a directory")
    if path.is_dir() and any(path.iterdir()) and worktree_store.repo_root(path) is None:
        raise ProjectError(f"{path} exists, is not empty and is not a git repository")
    plan.steps.append(
        Step(
            "scaffold",
            "skip" if path.is_dir() else "create",
            f"{path} exists" if path.is_dir() else f"mkdir -p {path}",
        )
    )
    is_repo = path.is_dir() and worktree_store.repo_root(path) is not None
    plan.steps.append(
        Step(
            "git-init",
            "skip" if is_repo else "create",
            "git repository present" if is_repo else "git init -b main",
            None if is_repo else ["git", "init", "-b", "main", str(path)],
        )
    )

    values = {
        "slug": slug,
        "module": module_name(slug),
        "purpose": purpose,
        "repo": repo,
        "visibility": "private" if private else "public",
    }
    for source in template_files(root):
        relative = source.relative_to(root)
        target = path / render(str(relative), values)
        plan.files.append(str(target.relative_to(path)))
    has_commits = is_repo and worktree_store.has_commits(path)
    plan.steps.append(
        Step(
            "seed",
            "skip" if has_commits else "create",
            f"{len(plan.files)} file(s) from template {template}"
            + (" (already committed)" if has_commits else ""),
        )
    )
    plan.steps.append(
        Step(
            "commit",
            "skip" if has_commits else "create",
            "bootstrap commit already on main"
            if has_commits
            else "first commit on main (the only allowed direct-to-main commit)",
        )
    )

    # 3. attach the remote created above, then publish main before protection.
    origin = _origin_url(path)
    if origin and _same_remote(origin, repo):
        remote_step = Step("remote", "skip", f"origin already points at {repo}")
    elif origin:
        remote_step = Step(
            "remote",
            "update",
            f"origin points elsewhere ({origin}); repoint at {repo}",
            ["git", "remote", "set-url", "origin", _remote_url(repo)],
        )
    else:
        remote_step = Step(
            "remote",
            "create",
            f"git remote add origin {_remote_url(repo)}",
            ["git", "remote", "add", "origin", _remote_url(repo)],
        )
    plan.steps.append(remote_step)

    published = has_commits and exists and _remote_has_main(repo)
    plan.steps.append(
        Step(
            "push",
            "skip" if published else "create",
            "main already published to origin" if published else "git push -u origin main",
            None if published else ["git", "push", "-u", "origin", "main"],
        )
    )

    # 3. branch protection on the now-published main.
    protected = exists and _protection_exists(repo)
    if protected:
        protection = Step("protection", "skip", "branch protection on main present")
    else:
        protection = Step("protection", "create", "branch protection on main (no force-push, no deletion)")
    plan.steps.append(protection)

    # 4. permissions
    current = org.projects.get(slug)
    if current is None:
        plan.steps.append(Step("org-json", "create", f"register project {slug!r} in org.json"))
    elif current.repo == repo and current.path == str(path):
        plan.steps.append(Step("org-json", "skip", f"project {slug!r} already registered"))
    else:
        plan.steps.append(
            Step("org-json", "update", f"project {slug!r} registered with a different repo/path")
        )

    # 5. sandbox
    granted = _workspace_granted(org, path)
    plan.steps.append(
        Step(
            "workspace",
            "skip" if granted else "create",
            "parent directory already granted" if granted else f"workspace add {path}",
            None if granted else ["./agentsctl", "workspace", "add", str(path)],
        )
    )
    return plan


# ---------------------------------------------------------------------------
# apply
# ---------------------------------------------------------------------------


def _write_org_entry(org: Org, slug: str, entry: dict) -> None:
    def mutate(data: dict) -> None:
        data.setdefault("projects", {})[slug] = entry

    update_json_atomic(org.source, mutate)
    # Fail fast if the entry would make org.json unloadable.
    Org.load(org.source)


def _grant_workspace(org: Org, path: Path) -> None:
    def mutate(data: dict) -> None:
        workspace = data.setdefault("workspace", {})
        dirs = [str(item) for item in (workspace.get("extra_dirs") or [])]
        if str(path) not in dirs:
            dirs.append(str(path))
        workspace["extra_dirs"] = dirs

    update_json_atomic(org.source, mutate)


def _commit(plan: Plan, executed: list[Step]) -> None:
    _git(plan.path, ["add", "-A"])
    completed = _git(
        plan.path,
        [
            "-c",
            "user.name=agentsctl",
            "-c",
            "user.email=agentsctl@localhost",
            "commit",
            "-m",
            f"Bootstrap {plan.slug} from the {plan.template} template",
        ],
    )
    if completed.returncode != 0:
        raise ProjectError(f"bootstrap commit failed: {completed.stderr.strip()}")
    executed.append(Step("commit", "create", "bootstrap commit on main"))


def apply_plan(settings: Settings, org: Org, plan: Plan) -> list[Step]:
    """Execute the plan's non-skip steps in order and return the executed steps."""
    executed: list[Step] = []
    status = {step.name: step.status for step in plan.steps}

    # 2. remote first: a failed/absent remote stops the plan before any scaffold,
    # org.json or workspace work.
    if status["github"] == "create":
        completed = _gh(
            [
                "repo",
                "create",
                plan.repo,
                "--private" if plan.private else "--public",
                "--description",
                plan.purpose,
            ]
        )
        if completed.returncode != 0:
            raise ProjectError(f"gh repo create failed: {completed.stderr.strip()}")
        executed.append(Step("github", "create", f"created empty remote {plan.repo}"))

    # 3. scaffold
    if status["scaffold"] == "create":
        plan.path.mkdir(parents=True, exist_ok=True)
        executed.append(Step("scaffold", "create", f"created {plan.path}"))

    if status["git-init"] == "create":
        completed = subprocess.run(
            ["git", "init", "-b", "main", str(plan.path)], capture_output=True, text=True, timeout=120
        )
        if completed.returncode != 0:
            raise ProjectError(f"git init failed: {completed.stderr.strip()}")
        executed.append(Step("git-init", "create", "git init -b main"))

    # A fresh project repo has no git identity; set a repo-local default when
    # git has none configured so later plain ``git commit`` calls succeed.
    if plan.path.is_dir() and worktree_store.repo_root(plan.path) is not None:
        worktree_store.ensure_git_identity(plan.path)

    if status["seed"] == "create":
        # A previous run may have written the files but died before committing;
        # re-seeding would overwrite them, so only fill in what is missing.
        root = templates_root(settings) / plan.template
        values = {
            "slug": plan.slug,
            "module": module_name(plan.slug),
            "purpose": plan.purpose,
            "repo": plan.repo,
            "visibility": "private" if plan.private else "public",
        }
        written = 0
        for source in template_files(root):
            relative = render(str(source.relative_to(root)), values)
            target = plan.path / relative
            if target.exists():
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(render(source.read_text(encoding="utf-8"), values), encoding="utf-8")
            written += 1
        executed.append(Step("seed", "create", f"wrote {written} file(s)"))

    if status["commit"] == "create":
        if _git(plan.path, ["status", "--porcelain"]).stdout.strip() == "":
            executed.append(Step("commit", "skip", "nothing to commit"))
        else:
            _commit(plan, executed)

    if status["remote"] in {"create", "update"}:
        origin = _origin_url(plan.path)
        args = (
            ["remote", "set-url", "origin", _remote_url(plan.repo)]
            if origin
            else ["remote", "add", "origin", _remote_url(plan.repo)]
        )
        completed = _git(plan.path, args)
        if completed.returncode != 0:
            action = "set-url" if origin else "add"
            raise ProjectError(f"git remote {action} failed: {completed.stderr.strip()}")
        executed.append(Step("remote", status["remote"], f"origin -> {plan.repo}"))

    if status["push"] == "create":
        completed = _git(plan.path, ["push", "-u", "origin", "main"])
        if completed.returncode != 0:
            raise ProjectError(f"git push failed: {completed.stderr.strip()}")
        executed.append(Step("push", "create", "pushed main to origin"))

    if status["protection"] == "create":
        completed = _gh(
            ["api", "--method", "PUT", f"repos/{plan.repo}/branches/main/protection", "--input", "-"],
            input_text=json.dumps(PROTECTION),
        )
        if _protection_unavailable(completed):
            executed.append(
                Step(
                    "protection",
                    "warn",
                    "branch protection unavailable on a private repo (GitHub Pro required); "
                    "relying on the org merge policy instead",
                )
            )
        elif completed.returncode != 0:
            raise ProjectError(f"branch protection failed: {completed.stderr.strip()}")
        else:
            executed.append(Step("protection", "create", "branch protection on main"))

    if status["org-json"] in {"create", "update"}:
        _write_org_entry(org, plan.slug, plan.org_entry)
        executed.append(Step("org-json", status["org-json"], f"registered {plan.slug!r}"))

    if status["workspace"] == "create":
        _grant_workspace(org, plan.path)
        executed.append(Step("workspace", "create", f"granted {plan.path}"))

    return executed


def format_plan(plan: Plan, apply: bool) -> str:
    lines = [
        f"project:  {plan.slug} (template {plan.template}, {'private' if plan.private else 'public'})",
        f"repo:     {plan.repo}",
        f"path:     {plan.path}",
        f"mode:     {'apply' if apply else 'dry run (pass --apply to execute)'}",
        "order:    GitHub remote first (step 2), then scaffold + push (step 3), "
        "org.json (4), workspace (5)",
        "",
    ]
    for index, step in enumerate(plan.steps, start=1):
        lines.append(f"  {index:>2}. {step.status:<7} {step.name:<11} {step.detail}")
    lines.append("")
    lines.append(f"files ({len(plan.files)}):")
    lines.extend(f"  {name}" for name in plan.files)
    lines.append("")
    lines.append("org.json entry:")
    lines.append(json.dumps({plan.slug: plan.org_entry}, indent=2))
    lines.append("")
    lines.append("verify after apply:")
    lines.extend(f"  {command}" for command in plan.verification)
    return "\n".join(lines)


def gh_available() -> bool:
    return shutil.which("gh") is not None
