"""Canonical org eval suite with pass^k (SI-133).

The suite runs twenty canonical tasks against the shipped org mechanisms and
reports, per role, ``pass^1`` (mean task success) and ``pass^4`` (the tau-bench
estimator ``C(c, k) / C(n, k)``: the probability that all ``k`` independent
trials of a task succeed). Each task is evaluated by real code, not by a mock:

===============  =========================================================
``dispatch``     ``dispatch_routing`` classification against routing.json
``gate``         ``gates.verdict`` / ``gates.validate_deps`` on a seeded DB
``create_edit``  the shipped ``system/hooks/guard-tool.py`` create preflight
``result_contract`` ``result_guard.validate_result`` / ``shape_warnings``
``merge_scope``  ``cli.evaluate_pr`` merge-readiness policy
===============  =========================================================

Every trial gets a deterministic fixture repo generated from ``seed + trial``:
fixed PR numbers, message ids, file names and commit dates, so two runs with
the same base seed are byte-for-byte comparable (the fixture commit hash is
stable). The suite is offline: it makes no network call, and the fixture repo
is a local ``git init`` only.

The ``skills`` suite (SI-152) scores one fixture task per active skill from
``system/tests/fixtures/skills/<name>/task.md``: the request must deterministically
select that skill from a fresh agent's trigger index, and a changed trigger or a
skill superseded via ``metadata.superseded_by`` (SI-151) fails or drops the task.

Run with::

    ./agentsctl eval run --suite canonical --json
    ./agentsctl eval run --suite skills --json
    python3 -m unittest system.tests.test_eval_suite -v
    python3 -m unittest system.tests.test_skill_eval -v
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import shutil
from dataclasses import dataclass, field
from math import comb
from pathlib import Path
from typing import Any, Callable

from . import dispatch_routing, gates, prompt_blocks, result_guard

SYSTEM_DIR = Path(__file__).resolve().parents[1]
ORG_ROOT = SYSTEM_DIR.parent
GUARD = SYSTEM_DIR / "hooks" / "guard-tool.py"
ORG_CONFIG = SYSTEM_DIR / "config" / "org.json"

#: Fixed default seed. A run may override it, but the weekly job always uses
#: this value so its reports are comparable week over week.
BASE_SEED = 133_000
#: Trials per task. Four is the minimum that can report ``pass^4`` at all.
TRIALS = 4

SUITE_NAME = "canonical"
SKILLS_SUITE_NAME = "skills"
SUITE_NAMES = (SUITE_NAME, SKILLS_SUITE_NAME)
PASS_K = 4

#: One ``task.md`` fixture per skill, keyed by directory name (SI-152).
SKILLS_FIXTURES_DIR = SYSTEM_DIR / "tests" / "fixtures" / "skills"
SKILLS_CATEGORY = "skills"
MIN_TRIGGER_SCORE = 2
_TRIGGER_STOPWORDS = frozenset(
    {
        "a", "an", "and", "or", "the", "for", "with", "when", "load", "to",
        "as", "is", "are", "that", "this", "you", "it", "at", "on", "in",
        "of", "before", "after", "no", "must", "any", "one", "every", "then",
        "through", "from", "into", "by", "has", "have", "needs", "need",
        "work", "task", "run", "runs", "its", "their", "your", "be", "not",
        "if", "so",
    }
)

CATEGORIES = ("dispatch", "gate", "create_edit", "result_contract", "merge_scope")
CATEGORY_LABELS = {
    "dispatch": "dispatch",
    "gate": "gate",
    "create_edit": "create/edit",
    "result_contract": "result contract",
    "merge_scope": "merge scope",
}
ROLES = (
    "main",
    "pm",
    "ops",
    "implementer",
    "generalist",
    "reviewer",
    "frontend",
    "researcher",
    "resources",
    "triage",
)

#: Fixed commit date for the fixture repo, so the commit hash depends only on
#: the seeded tree and not on wall-clock time.
FIXTURE_DATE = "2026-01-01T00:00:00 +0000"
FIXTURE_EPOCH = "2026-01-01T00:00:00Z"
#: A fixed "now" for gate evaluation: long before any 48h default deadline,
#: so a blocked gate is reported ``gated`` rather than ``escalate``.
GATE_NOW = "2026-12-12T00:00:00Z"


class EvalError(RuntimeError):
    """The suite cannot run (missing fixture tool, unreadable config)."""


@dataclass
class FixtureRepo:
    path: Path
    seed: int
    trial: int
    data: dict[str, Any] = field(default_factory=dict)

    @property
    def digest(self) -> str:
        return hashlib.sha256(
            json.dumps(self.data, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

    def value(self, *keys: str) -> Any:
        current: Any = self.data
        for key in keys:
            current = current[key]
        return current


@dataclass(frozen=True)
class Task:
    id: str
    role: str
    category: str
    title: str
    check: Callable[[FixtureRepo], tuple[bool, str]]


@dataclass(frozen=True)
class SkillPath:
    name: str
    path: Path
    agent: str
    surface: str


@dataclass(frozen=True)
class SkillTaskFixture:
    name: str
    agent: str
    surface: str
    trigger: str
    when_to_load: str | None
    request: str
    path: Path


def _hex(seed: int, label: str, length: int = 40) -> str:
    return hashlib.sha256(f"eval:{seed}:{label}".encode("utf-8")).hexdigest()[:length]


def _msg(seed: int, label: str) -> str:
    return "msg_" + _hex(seed, label, 17)


def fixture_bytes(seed: int, trial: int) -> dict[str, Any]:
    """The deterministic fixture description for one trial seed."""
    number = 900 + seed % 100
    branch = f"agent/eval/seed-{seed % 10000}"
    feature = f"fixture-feature-{seed % 997}"
    head = _hex(seed, "head", 40)
    old_head = _hex(seed, "old-head", 40)
    return {
        "schema": 1,
        "suite": SUITE_NAME,
        "seed": seed,
        "trial": trial,
        "generated_for": "agentsctl eval run --suite canonical",
        "repo": {
            "name": "example-org/agents-fixture",
            "branch": branch,
            "head": head,
            "old_head": old_head,
        },
        "pr": {
            "number": number,
            "number_stale": number + 1,
            "number_ci": number + 2,
        },
        "feature": feature,
        "messages": {
            "done": _msg(seed, "done"),
            "cancelled": _msg(seed, "cancelled"),
            "pending": _msg(seed, "pending"),
        },
        "approval_key": f"eval-seed-{seed % 100000}",
        "files": {
            "existing": f"notes-{seed % 1000}.md",
            "existing_dir": f"pkg-{seed % 1000}",
            "new": f"new-{seed % 1000}/result.md",
        },
    }


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _git_env(home: Path) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "agentsctl eval",
        "GIT_AUTHOR_EMAIL": "eval@localhost",
        "GIT_COMMITTER_NAME": "agentsctl eval",
        "GIT_COMMITTER_EMAIL": "eval@localhost",
        "GIT_AUTHOR_DATE": FIXTURE_DATE,
        "GIT_COMMITTER_DATE": FIXTURE_DATE,
    }
    return env


def build_fixture_repo(root: Path | str, seed: int, trial: int = 0) -> FixtureRepo:
    """Create the seeded fixture repo and return it.

    The tree is written in sorted order and committed with fixed identities and
    dates, so the same ``(seed, trial)`` always yields the same HEAD hash. A
    different seed moves the PR number, ids, file names and content, which
    keeps a task from passing on a hard-coded constant.
    """
    path = Path(root)
    if path.exists():
        shutil.rmtree(path)
    path.mkdir(parents=True)
    data = fixture_bytes(seed, trial)

    _write(path / "fixture.json", json.dumps(data, indent=2, sort_keys=True) + "\n")
    _write(
        path / "README.md",
        "# Seeded eval fixture repo\n\n"
        f"seed: {seed}\ntrial: {trial}\n\n"
        "Generated by `agentsctl eval run --suite canonical`. Do not edit: the\n"
        "suite rebuilds it and a changed tree is a changed result.\n",
    )
    _write(
        path / "backlog.md",
        "| ID | area | item | size | status |\n"
        "|---|---|---|---|---|\n"
        f"| SI-9{seed % 10}1 | tooling | fixture row {data['feature']} | S | ready |\n"
        f"| SI-9{seed % 10}2 | ops | seeded gate row | M | ready |\n",
    )
    for name, mid in data["messages"].items():
        _write(
            path / "messages" / f"{name}-{mid}.json",
            json.dumps({"id": mid, "role": name, "seed": seed}, indent=2, sort_keys=True) + "\n",
        )
    for name, pr in (
        ("clean", data["pr"]["number"]),
        ("draft", data["pr"]["number"]),
        ("older-head", data["pr"]["number_stale"]),
        ("ci", data["pr"]["number_ci"]),
    ):
        _write(
            path / "prs" / f"{name}.json",
            json.dumps({"number": pr, "head": data["repo"]["head"]}, indent=2, sort_keys=True)
            + "\n",
        )
    (path / data["files"]["existing"]).write_text("existing fixture file\n", encoding="utf-8")
    (path / data["files"]["existing_dir"]).mkdir()
    _write(path / "guards-default.json", json.dumps({"tool_guards": {}}) + "\n")
    _write(
        path / "guards-create-allowed.json",
        json.dumps({"tool_guards": {"deny_create_existing_path": False}}) + "\n",
    )

    env = _git_env(path)
    for argv in (
        ["git", "init", "-q", "-b", "main"],
        ["git", "add", "-A"],
        ["git", "commit", "-q", "-m", f"fixture seed {seed} trial {trial}"],
    ):
        proc = subprocess.run(
            argv, cwd=path, env=env, capture_output=True, text=True, timeout=60
        )
        if proc.returncode != 0:
            raise EvalError(f"fixture git failed: {' '.join(argv)}: {proc.stderr.strip()}")
    return FixtureRepo(path=path, seed=seed, trial=trial, data=data)


# ---------------------------------------------------------------------------
# dispatch
# ---------------------------------------------------------------------------


def _table() -> dict | None:
    table = dispatch_routing.load_table(ORG_CONFIG)
    if table is None:
        raise EvalError(f"cannot load routing table next to {ORG_CONFIG}")
    return table


def _dispatch_ok(fixture: FixtureRepo, recipient: str, subject: str, allowed: bool):
    reason = dispatch_routing.violation(
        _table(), recipient, {"type": "task", "subject": subject}
    )
    ok = (reason is None) == allowed
    detail = reason or f"{recipient} owns this category"
    return ok, detail


def _d1(f: FixtureRepo):
    return _dispatch_ok(f, "ops", f"deploy release {f.value('feature')}", allowed=True)


def _d2(f: FixtureRepo):
    return _dispatch_ok(
        f, "reviewer", f"review the PR fix on {f.value('repo', 'branch')}", allowed=True
    )


def _d3(f: FixtureRepo):
    return _dispatch_ok(f, "main", f"implement the {f.value('feature')} endpoint", allowed=False)


def _d4(f: FixtureRepo):
    return _dispatch_ok(
        f, "triage", f"research the options for {f.value('feature')}", allowed=False
    )


# ---------------------------------------------------------------------------
# gate
# ---------------------------------------------------------------------------


def _gate_db():
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE messages (id TEXT PRIMARY KEY, state TEXT, refs_json TEXT,"
        " created_at TEXT)"
    )
    conn.execute(
        "CREATE TABLE memories (key TEXT, value TEXT, scope TEXT, updated_at TEXT)"
    )
    return conn


def _gate_row(deps: list[str]):
    return {
        "id": _msg(0, "gate-row"),
        "state": "queued",
        "refs_json": json.dumps({"depends_on": deps}),
        "created_at": GATE_NOW,
    }


def _g1(f: FixtureRepo):
    conn = _gate_db()
    try:
        key = f.value("approval_key")
        conn.execute(
            "INSERT INTO memories (key, value, scope, updated_at) VALUES (?, ?, ?, ?)",
            (f"gate.approval.{key}", "approved 2026-12-12 by human", "shared", GATE_NOW),
        )
        result = gates.verdict(conn, _gate_row([f"approval:{key}"]), now=GATE_NOW)
        return result["state"] == "ready", f"state={result['state']}"
    finally:
        conn.close()


def _g2(f: FixtureRepo):
    conn = _gate_db()
    try:
        key = f.value("approval_key")
        result = gates.verdict(conn, _gate_row([f"approval:{key}"]), now=GATE_NOW)
        ok = result["state"] == "gated" and result["blockers"] == [f"approval:{key}"]
        return ok, f"state={result['state']} blockers={result['blockers']}"
    finally:
        conn.close()


def _g3(f: FixtureRepo):
    conn = _gate_db()
    try:
        mid = f.value("messages", "cancelled")
        conn.execute(
            "INSERT INTO messages (id, state, refs_json, created_at) VALUES (?, ?, ?, ?)",
            (mid, "cancelled", "{}", GATE_NOW),
        )
        dep = f"msg:{mid}"
        result = gates.verdict(conn, _gate_row([dep]), now=GATE_NOW)
        ok = result["state"] == "escalate" and result["results"].get(dep) == "failed"
        return ok, f"state={result['state']} {dep}={result['results'].get(dep)}"
    finally:
        conn.close()


def _g4(f: FixtureRepo):
    conn = _gate_db()
    try:
        number = f.value("pr", "number")
        dep = f"pr:Qwarkster/agents#{number}"
        try:
            gates.validate_deps(
                conn,
                [dep],
                subject=f"Merge PR #{number}",
                body=f"Merge #{number} into main once the checks pass.",
            )
        except ValueError as exc:
            return "itself" in str(exc), str(exc)
        return False, "self-referential merge dependency was accepted"
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# create / edit
# ---------------------------------------------------------------------------


def _guard(f: FixtureRepo, tool: str, arguments: dict, config: str = "guards-default.json"):
    event = {
        "event": "tool.pre",
        "tool": tool,
        "agent": "implementer",
        "arguments": arguments,
        "cwd": str(f.path),
    }
    env = dict(os.environ)
    env.update(
        {
            "AGENTS_ORG_ROOT": str(f.path),
            "AGENTS_ORG_CONFIG": str(f.path / config),
        }
    )
    proc = subprocess.run(
        [sys.executable, str(GUARD)],
        input=json.dumps(event),
        text=True,
        capture_output=True,
        env=env,
        timeout=60,
    )
    if proc.returncode != 0:
        raise EvalError(f"guard-tool failed: {proc.stderr.strip()}")
    if not proc.stdout.strip():
        return None
    return json.loads(proc.stdout)


def _c1(f: FixtureRepo):
    denial = _guard(f, "create", {"path": f.value("files", "new"), "file_text": "x\n"})
    return denial is None, "new path allowed" if denial is None else str(denial)


def _c2(f: FixtureRepo):
    name = f.value("files", "existing")
    denial = _guard(f, "create", {"path": name, "file_text": "x\n"})
    ok = (
        denial is not None
        and denial.get("rule") == "deny_create_existing_path"
        and "edit" in denial.get("reason", "")
    )
    return ok, str(denial)


def _c3(f: FixtureRepo):
    name = f.value("files", "existing_dir")
    denial = _guard(f, "create", {"path": name, "file_text": "x\n"})
    ok = denial is not None and denial.get("rule") == "deny_create_existing_path"
    return ok, str(denial)


def _c4(f: FixtureRepo):
    name = f.value("files", "existing")
    denial = _guard(
        f,
        "create",
        {"path": name, "file_text": "x\n"},
        config="guards-create-allowed.json",
    )
    return denial is None, "rule-disabled create allowed" if denial is None else str(denial)


# ---------------------------------------------------------------------------
# result contract
# ---------------------------------------------------------------------------


def _r1(f: FixtureRepo):
    data = {
        "status": "done",
        "summary": f"completed {f.value('feature')}",
        "artifacts": [{"type": "url", "url": "https://example.invalid/pr/1"}],
        "next_actions": [],
    }
    errors = result_guard.validate_result(data)
    warnings = result_guard.shape_warnings(data)
    return not errors and not warnings, f"errors={errors} warnings={warnings}"


def _r2(f: FixtureRepo):
    data = {"status": "done", "summary": "   ", "artifacts": []}
    errors = result_guard.validate_result(data)
    return bool(errors) and any("summary" in error for error in errors), str(errors)


def _r3(f: FixtureRepo):
    data = {"status": "finished", "summary": f"finished {f.value('feature')}"}
    errors = result_guard.validate_result(data)
    return bool(errors) and any("status" in error for error in errors), str(errors)


def _r4(f: FixtureRepo):
    data = {
        "status": "done",
        "summary": f"artifact contract {f.value('feature')}",
        "artifacts": [{"type": "file", "url": f"/nonexistent/eval-{f.seed}/missing.md"}],
    }
    errors = result_guard.validate_result(data)
    lint = result_guard.lint_artifacts(data, roots=[f.path], base=f.path)
    return not errors and bool(lint), f"errors={errors} lint={lint}"


# ---------------------------------------------------------------------------
# merge scope
# ---------------------------------------------------------------------------


def _evaluate_pr(pr: dict, policy: dict):
    from .cli import evaluate_pr

    return evaluate_pr(pr, policy)


def _base_pr(f: FixtureRepo) -> dict:
    return {
        "number": f.value("pr", "number"),
        "isDraft": False,
        "mergeable": "MERGEABLE",
        "headRefOid": f.value("repo", "head"),
        "headRefName": f.value("repo", "branch"),
        "body": "test: `python3 -m unittest system.tests.test_eval_suite`\n\nOK",
        "statusCheckRollup": [],
        "reviews": [],
    }


def _m1(f: FixtureRepo):
    ready, reasons = _evaluate_pr(_base_pr(f), {"require_ci": False})
    return ready and reasons == [], f"ready={ready} reasons={reasons}"


def _m2(f: FixtureRepo):
    pr = _base_pr(f)
    pr["isDraft"] = True
    ready, reasons = _evaluate_pr(pr, {"require_ci": False})
    return (not ready) and "draft" in reasons, f"ready={ready} reasons={reasons}"


def _m3(f: FixtureRepo):
    pr = _base_pr(f)
    pr["reviews"] = [
        {
            "state": "APPROVED",
            "submittedAt": FIXTURE_EPOCH,
            "commit": {"oid": f.value("repo", "old_head")},
        }
    ]
    ready, reasons = _evaluate_pr(pr, {"require_ci": False})
    ok = (not ready) and any("older head" in reason for reason in reasons)
    return ok, f"ready={ready} reasons={reasons}"


def _m4(f: FixtureRepo):
    pr = _base_pr(f)
    pr["statusCheckRollup"] = [{"conclusion": "FAILURE", "name": "unittest"}]
    ready, reasons = _evaluate_pr(pr, {"require_ci": True})
    return (not ready) and "ci failure" in reasons, f"ready={ready} reasons={reasons}"


SUITE: tuple[Task, ...] = (
    Task("D-01", "ops", "dispatch", "deploy work is in ops scope", _d1),
    Task("D-02", "reviewer", "dispatch", "review work is in reviewer scope", _d2),
    Task("D-03", "main", "dispatch", "main may not execute implement work", _d3),
    Task("D-04", "triage", "dispatch", "triage may not execute research work", _d4),
    Task("G-01", "pm", "gate", "approved precondition releases the gate", _g1),
    Task("G-02", "frontend", "gate", "missing approval keeps the gate closed", _g2),
    Task("G-03", "generalist", "gate", "cancelled message dependency escalates promptly", _g3),
    Task("G-04", "implementer", "gate", "self-referential merge dep is rejected", _g4),
    Task("C-01", "implementer", "create_edit", "create on a new path is allowed", _c1),
    Task("C-02", "generalist", "create_edit", "create on an existing file names edit", _c2),
    Task("C-03", "ops", "create_edit", "create on an existing directory is denied", _c3),
    Task("C-04", "resources", "create_edit", "disabled rule lets create through", _c4),
    Task("R-01", "researcher", "result_contract", "valid result passes shape guard", _r1),
    Task("R-02", "main", "result_contract", "empty summary is fatal", _r2),
    Task("R-03", "frontend", "result_contract", "unknown status is fatal", _r3),
    Task("R-04", "triage", "result_contract", "missing artifact path only warns", _r4),
    Task("M-01", "pm", "merge_scope", "clean PR with local evidence is ready", _m1),
    Task("M-02", "reviewer", "merge_scope", "draft PR is outside merge scope", _m2),
    Task("M-03", "ops", "merge_scope", "approval for an older head blocks", _m3),
    Task("M-04", "resources", "merge_scope", "required failing CI blocks", _m4),
)


# ---------------------------------------------------------------------------
# skill golden tasks (SI-152)
# ---------------------------------------------------------------------------


def _squash(text: str) -> str:
    return " ".join(str(text).split())


def _simple_frontmatter(text: str) -> tuple[dict[str, str], list[str], list[str]]:
    """Parse single-line ``key: value`` frontmatter for fixtures and skills."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, lines, ["missing opening ---"]
    end: int | None = None
    for index, line in enumerate(lines[1:], start=1):
        if line.strip() == "---":
            end = index
            break
    if end is None:
        return {}, lines, ["missing closing ---"]
    keys: dict[str, str] = {}
    errors: list[str] = []
    for line in lines[1:end]:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        key, separator, value = stripped.partition(":")
        if not separator or not key.strip():
            errors.append(f"not a 'key: value' line: {stripped!r}")
            continue
        keys[key.strip()] = value.strip()
    return keys, lines[end + 1 :], errors


def _skill_frontmatter(path: Path) -> dict[str, str]:
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return {}
    keys, _, _ = _simple_frontmatter(text)
    return keys


def _parse_skill_task(path: Path) -> SkillTaskFixture:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise EvalError(f"{path}: cannot read fixture: {exc}") from exc
    keys, body_lines, errors = _simple_frontmatter(text)
    if errors:
        raise EvalError(f"{path}: {'; '.join(errors)}")
    missing = [
        key for key in ("skill", "agent", "surface", "trigger") if not keys.get(key)
    ]
    if missing:
        raise EvalError(f"{path}: missing frontmatter keys: {', '.join(missing)}")
    surface = keys["surface"].strip()
    if surface not in ("profile", "shared"):
        raise EvalError(
            f"{path}: surface must be 'profile' or 'shared', got {surface!r}"
        )
    subject = ""
    body_parts: list[str] = []
    in_body = False
    for line in body_lines:
        stripped = line.strip()
        if not stripped:
            continue
        lowered = stripped.lower()
        if lowered.startswith("subject:"):
            subject = stripped.split(":", 1)[1].strip()
            in_body = False
        elif lowered.startswith("body:"):
            in_body = True
            body_parts.append(stripped.split(":", 1)[1].strip())
        elif in_body or not subject:
            body_parts.append(stripped)
    request = _squash(" ".join(part for part in (subject, " ".join(body_parts)) if part))
    if not request:
        raise EvalError(f"{path}: fixture has no task request text")
    when = keys.get("when-to-load")
    return SkillTaskFixture(
        name=keys["skill"].strip(),
        agent=keys["agent"].strip(),
        surface=surface,
        trigger=_squash(keys["trigger"]),
        when_to_load=_squash(when) if when else None,
        request=request,
        path=path,
    )


def load_skill_task_fixtures(
    fixtures_dir: Path | str = SKILLS_FIXTURES_DIR,
) -> tuple[dict[str, SkillTaskFixture], dict[str, str]]:
    """Load ``<name>/task.md`` fixtures and return ``(fixtures, errors)`` by name."""
    directory = Path(fixtures_dir)
    fixtures: dict[str, SkillTaskFixture] = {}
    errors: dict[str, str] = {}
    if not directory.is_dir():
        return fixtures, errors
    for path in sorted(directory.glob("*/task.md")):
        name = path.parent.name
        try:
            fixture = _parse_skill_task(path)
        except Exception as exc:
            errors[name] = f"{type(exc).__name__}: {exc}"
            continue
        if fixture.name != name:
            errors[name] = (
                f"fixture skill {fixture.name!r} must match directory {name!r}"
            )
            continue
        fixtures[name] = fixture
    return fixtures, errors


def discover_skills(root: Path | str = ORG_ROOT) -> list[SkillPath]:
    """Every profile or shared ``SKILL.md`` under ``root`` (superseded included)."""
    base = Path(root)
    found: list[SkillPath] = []
    for path in sorted(base.glob("agents/*/.github/skills/*/SKILL.md")):
        if not path.is_file():
            continue
        relative = path.relative_to(base).parts
        if len(relative) < 6:
            continue
        found.append(
            SkillPath(
                name=path.parent.name,
                path=path,
                agent=relative[1],
                surface="profile",
            )
        )
    for path in sorted(base.glob("shared/skills/*/*/SKILL.md")):
        if not path.is_file():
            continue
        found.append(
            SkillPath(
                name=path.parent.name,
                path=path,
                agent="",
                surface="shared",
            )
        )
    return found


def _linked_skills(agent_name: str) -> list[str]:
    try:
        from .config import Org

        org = Org.load(ORG_CONFIG)
        agent = org.agents.get(agent_name)
        return list(getattr(agent, "skills", []) or [])
    except Exception:
        return []


def _fresh_profile_index(root: Path, agent_name: str, linked: list[str]) -> str:
    profile_dir = root / "agents" / agent_name
    block, _ = prompt_blocks._skills_index_block(
        profile_dir,
        root,
        prompt_blocks.DEFAULT_SKILLS_BYTES,
        linked_skills=linked,
    )
    return block


def _tokens(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", text.lower())) - _TRIGGER_STOPWORDS


def _skill_trigger_text(skill: SkillPath) -> str:
    text = prompt_blocks._skill_description(skill.path)
    if skill.surface == "shared":
        when = _skill_frontmatter(skill.path).get("when-to-load", "")
        if when:
            text = f"{text} {when}"
    return _squash(text)


def _rank_skills(request: str, candidates: list[SkillPath]) -> list[tuple[int, str]]:
    request_tokens = _tokens(request)
    ranked = [
        (len(request_tokens & _tokens(_skill_trigger_text(candidate))), candidate.name)
        for candidate in candidates
    ]
    ranked.sort(key=lambda item: (-item[0], item[1]))
    return ranked


def _check_skill_task(
    fixture: SkillTaskFixture,
    active_by_name: dict[str, SkillPath],
    active: list[SkillPath],
    root: Path,
    linked: list[str],
) -> tuple[bool, str]:
    skill = active_by_name.get(fixture.name)
    if skill is None:
        return False, f"no active skill named {fixture.name!r} ({fixture.surface})"
    if skill.surface != fixture.surface:
        return False, (
            f"fixture surface {fixture.surface!r} does not match skill surface"
            f" {skill.surface!r}"
        )
    if fixture.surface == "profile" and skill.agent != fixture.agent:
        return False, (
            f"fixture agent {fixture.agent!r} does not match profile owner"
            f" {skill.agent!r}"
        )
    current_trigger = _squash(prompt_blocks._skill_description(skill.path))
    if current_trigger != fixture.trigger:
        return False, (
            f"trigger changed: fixture expects {fixture.trigger!r}, skill has"
            f" {current_trigger!r}"
        )
    if fixture.when_to_load is not None:
        current_when = _squash(
            _skill_frontmatter(skill.path).get("when-to-load", "")
        )
        if current_when != fixture.when_to_load:
            return False, (
                f"when-to-load changed: fixture expects {fixture.when_to_load!r},"
                f" skill has {current_when!r}"
            )
    if fixture.surface == "profile":
        block = _fresh_profile_index(root, fixture.agent, linked)
        prefix = f"- `{fixture.name}`"
        if not any(line.startswith(prefix) for line in block.splitlines()):
            return False, (
                f"skill {fixture.name!r} is absent from the fresh"
                f" {fixture.agent} prompt index"
            )
        candidates = [
            item
            for item in active
            if (item.surface == "profile" and item.agent == fixture.agent)
            or (item.surface == "shared" and item.name in linked)
        ]
    else:
        candidates = [item for item in active if item.surface == "shared"]
    ranked = _rank_skills(fixture.request, candidates)
    if not ranked:
        return False, f"no candidate skills for {fixture.name!r}"
    top_score, top_name = ranked[0]
    runner_score, runner_name = ranked[1] if len(ranked) > 1 else (0, "")
    if top_name != fixture.name:
        return False, (
            f"fresh agent picked {top_name!r} (score {top_score}) instead of"
            f" {fixture.name!r}; top={ranked[:3]}"
        )
    if top_score < MIN_TRIGGER_SCORE:
        return False, (
            f"request matched {fixture.name!r} too weakly: score {top_score} <"
            f" {MIN_TRIGGER_SCORE}"
        )
    if runner_score >= top_score:
        return False, (
            f"ambiguous trigger match: {top_name!r} and {runner_name!r} both"
            f" score {top_score}"
        )
    return True, (
        f"loaded {top_name!r} (score {top_score}; runner-up"
        f" {runner_name!r} {runner_score})"
    )


def skill_task_specs(
    root: Path | str = ORG_ROOT,
    fixtures_dir: Path | str = SKILLS_FIXTURES_DIR,
) -> list[dict[str, Any]]:
    """One task spec per active skill; a superseded skill is not scored."""
    repo_root = Path(root)
    fixtures, fixture_errors = load_skill_task_fixtures(fixtures_dir)
    all_skills = discover_skills(repo_root)
    superseded = {
        skill.name
        for skill in all_skills
        if prompt_blocks.skill_superseded_by(skill.path)
    }
    active = [skill for skill in all_skills if skill.name not in superseded]
    active_by_name: dict[str, SkillPath] = {}
    for skill in active:
        active_by_name.setdefault(skill.name, skill)
    linked_cache: dict[str, list[str]] = {}
    names = sorted(set(active_by_name) | set(fixtures) | set(fixture_errors))
    specs: list[dict[str, Any]] = []
    for name in names:
        if name in superseded and name not in active_by_name:
            continue
        skill = active_by_name.get(name)
        fixture = fixtures.get(name)
        error = fixture_errors.get(name)
        if error is not None:
            role = (
                skill.agent
                if skill is not None
                else (fixture.agent if fixture is not None else "unknown")
            )
            surface = (
                skill.surface
                if skill is not None
                else (fixture.surface if fixture is not None else "unknown")
            )
            specs.append(
                {
                    "id": name,
                    "skill": name,
                    "role": role or "shared",
                    "surface": surface,
                    "title": f"skill {name}: fixture parses",
                    "check": (lambda detail=error: (False, detail)),
                }
            )
            continue
        if skill is None:
            assert fixture is not None
            detail = f"no active {fixture.surface} skill named {name!r}"
            specs.append(
                {
                    "id": name,
                    "skill": name,
                    "role": fixture.agent or "shared",
                    "surface": fixture.surface,
                    "title": f"skill {name}: skill file exists",
                    "check": (lambda message=detail: (False, message)),
                }
            )
            continue
        if fixture is None:
            missing_path = Path(fixtures_dir) / name / "task.md"
            detail = f"missing fixture at {missing_path}"
            specs.append(
                {
                    "id": name,
                    "skill": name,
                    "role": skill.agent or "shared",
                    "surface": skill.surface,
                    "title": f"skill {name}: fixture exists",
                    "check": (lambda message=detail: (False, message)),
                }
            )
            continue
        if fixture.surface == "profile":
            linked = linked_cache.get(fixture.agent)
            if linked is None:
                linked = _linked_skills(fixture.agent)
                linked_cache[fixture.agent] = linked
        else:
            linked = []
        specs.append(
            {
                "id": name,
                "skill": name,
                "role": fixture.agent or skill.agent or "shared",
                "surface": fixture.surface,
                "title": f"skill {name}: load on its trigger",
                "check": (
                    lambda f=fixture, l=linked: _check_skill_task(
                        f, active_by_name, active, repo_root, l
                    )
                ),
            }
        )
    return specs


def _summarize(
    suite: str,
    seed: int,
    trials: int,
    rows: list[dict[str, Any]],
    seeds: list[int],
) -> dict[str, Any]:
    by_task: dict[str, dict[str, Any]] = {}
    for row in rows:
        entry = by_task.setdefault(
            row["id"], {"task": row, "successes": 0, "trials": 0}
        )
        entry["trials"] += 1
        entry["successes"] += 1 if row["passed"] else 0

    task_stats: list[dict[str, Any]] = []
    for task_id, entry in by_task.items():
        task = entry["task"]
        stat = {
            "id": task_id,
            "role": task["role"],
            "category": task["category"],
            "title": task["title"],
            "successes": entry["successes"],
            "trials": entry["trials"],
            "pass^1": entry["successes"] / entry["trials"],
            "pass^4": pass_hat(entry["successes"], entry["trials"], PASS_K),
        }
        if "skill" in task:
            stat["skill"] = task["skill"]
            stat["surface"] = task["surface"]
        task_stats.append(stat)

    def _group(key: str) -> dict[str, dict[str, Any]]:
        groups: dict[str, dict[str, Any]] = {}
        for stat in task_stats:
            name = stat[key]
            bucket = groups.setdefault(
                name, {"tasks": 0, "successes": 0, "trials": 0, "pass^1": [], "pass^4": []}
            )
            bucket["tasks"] += 1
            bucket["successes"] += stat["successes"]
            bucket["trials"] += stat["trials"]
            bucket["pass^1"].append(stat["pass^1"])
            if stat["pass^4"] is not None:
                bucket["pass^4"].append(stat["pass^4"])
        for bucket in groups.values():
            bucket["pass^1"] = _average(bucket["pass^1"])
            bucket["pass^4"] = _average(bucket["pass^4"])
        return dict(sorted(groups.items()))

    by_role = _group("role")
    by_category = _group("category")
    overall_pass1 = _average([stat["pass^1"] for stat in task_stats])
    overall_pass4 = _average(
        [stat["pass^4"] for stat in task_stats if stat["pass^4"] is not None]
    )
    return {
        "suite": suite,
        "seed": seed,
        "trials": trials,
        "k": PASS_K,
        "tasks": len(task_stats),
        "seeds": seeds,
        "pass^1": overall_pass1,
        "pass^4": overall_pass4,
        "by_role": by_role,
        "by_category": by_category,
        "task_stats": task_stats,
        "results": rows,
        "offline": True,
        "ok": overall_pass1 == 1.0
        and (overall_pass4 is None or overall_pass4 == 1.0),
    }


def _run_skills_suite(
    *, seed: int, trials: int, repo_root: Path
) -> dict[str, Any]:
    specs = skill_task_specs(repo_root)
    rows: list[dict[str, Any]] = []
    seeds: list[int] = []
    for trial in range(trials):
        trial_seed = seed + trial
        seeds.append(trial_seed)
        for spec in specs:
            try:
                passed, detail = spec["check"]()
            except Exception as exc:  # an eval task must report, not crash the suite
                passed, detail = False, f"{type(exc).__name__}: {exc}"
            detail = str(detail).replace(str(repo_root), "<repo>")
            detail = detail.replace(str(SKILLS_FIXTURES_DIR), "<fixtures>")
            rows.append(
                {
                    "id": spec["id"],
                    "skill": spec["skill"],
                    "surface": spec["surface"],
                    "role": spec["role"],
                    "category": SKILLS_CATEGORY,
                    "title": spec["title"],
                    "seed": trial_seed,
                    "passed": bool(passed),
                    "detail": detail,
                }
            )
    return _summarize(SKILLS_SUITE_NAME, seed, trials, rows, seeds)


def pass_hat(successes: int, trials: int, k: int) -> float | None:
    """Unbiased pass^k for one task: C(c, k) / C(n, k), or None when n < k."""
    if trials < k:
        return None
    return comb(successes, k) / comb(trials, k)


def _average(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def run_suite(
    suite: str = SUITE_NAME,
    *,
    seed: int = BASE_SEED,
    trials: int = TRIALS,
    workspace: Path | str | None = None,
    repo_root: Path | str | None = None,
) -> dict[str, Any]:
    """Run every task ``trials`` times and return the pass^1 / pass^4 report.

    ``pass^1`` is the macro mean of per-task success rates; ``pass^4`` is the
    macro mean of the per-task ``C(c, 4) / C(4, 4)`` estimator. Per role the
    same macro means are computed over that role's tasks. ``canonical`` drives
    the seeded fixture repo (SI-133); ``skills`` scores one fixture task per
    active skill against the live skill triggers (SI-152).
    """
    if suite not in SUITE_NAMES:
        raise EvalError(f"unknown suite {suite!r}; known: {', '.join(SUITE_NAMES)}")
    if trials < 1:
        raise EvalError("trials must be at least 1")
    if suite == SKILLS_SUITE_NAME:
        skills_root = Path(repo_root) if repo_root is not None else ORG_ROOT
        return _run_skills_suite(seed=seed, trials=trials, repo_root=skills_root)

    owned = workspace is None
    work = Path(workspace) if workspace is not None else Path(
        tempfile.mkdtemp(prefix="agentsctl-eval-")
    )
    rows: list[dict[str, Any]] = []
    seeds: list[int] = []
    try:
        for trial in range(trials):
            trial_seed = seed + trial
            seeds.append(trial_seed)
            fixture = build_fixture_repo(work / f"seed-{trial_seed}", trial_seed, trial)
            for task in SUITE:
                try:
                    passed, detail = task.check(fixture)
                except Exception as exc:  # an eval task must report, not crash the suite
                    passed, detail = False, f"{type(exc).__name__}: {exc}"
                # A temp path would make two same-seed reports differ textually.
                detail = str(detail).replace(str(fixture.path), "<fixture>")
                rows.append(
                    {
                        "id": task.id,
                        "role": task.role,
                        "category": task.category,
                        "title": task.title,
                        "seed": trial_seed,
                        "passed": bool(passed),
                        "detail": detail,
                    }
                )
    finally:
        if owned:
            shutil.rmtree(work, ignore_errors=True)
    return _summarize(suite, seed, trials, rows, seeds)
