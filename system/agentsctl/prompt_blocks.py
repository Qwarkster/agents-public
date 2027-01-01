"""Shared prompt block constants and rendering helpers (Track 4 Step 1a pre-split).

Moved verbatim from :mod:`agentsctl.prompts` so prompt builder v2, the prompt
router, runner, eval suite, self-check and project report share the prompt
block producers without importing the legacy composer. ``prompts.py``
re-exports every name, so existing callers and the legacy builder stay
byte-identical until the retirement PR deletes the legacy composition.
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
from pathlib import Path

from . import expansion_profile
from .config import Org, ProjectConfig, Settings

# Marks the end of the cacheable prefix. Everything before it must be
# byte-identical for every message to the same agent on the same host, so a
# provider prefix cache can hit across runs; everything after it is per-run.
CACHE_BREAKPOINT = "<!-- agents:prompt-cache-breakpoint -->"

# Shared by the legacy Output path block and prompt_builder_v2.render_output_path
# so the two builders stay byte-identical.
OUTPUT_PATH_FINISH_NOTE = (
    'Finish call: `./agentsctl finish --status done --summary "..." --verify "<cmd>"\n'
    '[--verify-cwd <dir>] [--verify-only] [--artifact ...] [--next-action ...]\n'
    '[--memory key=value] [--question ...] [--journal ...] [--outbox ...]` validates the\n'
    'done-result `verify` rule — any run inside a git checkout (including\nthe org root) counts as repo work, so a done result needs `--verify` (a refusal exits 2).\n'
    'Long text: `--summary-file`, `--next-action-file`, `--from-json`/`--result-file`;\n'
    'omitting `--summary` preserves the existing summary.'
)

DEFAULT_JOURNAL_LIMIT = 3


def split_cache_breakpoint(prompt: str) -> tuple[str, str]:
    """Return ``(static_prefix, volatile_tail)`` around the cache breakpoint."""
    head, sep, tail = prompt.partition(CACHE_BREAKPOINT)
    if not sep:
        return prompt, ""
    return head, tail


def _memory_segment_bytes(prompt: str) -> int:
    """Bytes of the prompt's ``memory`` segment, matching metrics.prompt_segments."""
    _head, _sep, tail = (prompt or "").partition(CACHE_BREAKPOINT)
    memory_start = tail.find("\n# Memory")
    if memory_start < 0:
        return 0
    output_start = tail.find("\n# Output path", memory_start + 1)
    memory = tail[memory_start:output_start] if output_start >= 0 else tail[memory_start:]
    return len(memory.encode("utf-8"))


def _normal(text: object) -> str:
    return " ".join(str(text or "").lower().split())


def _context_journal_limit(org: Org | None) -> int:
    raw = getattr(org, "prompt", None) or {}
    value = raw.get("journal_limit", DEFAULT_JOURNAL_LIMIT) if hasattr(raw, "get") else DEFAULT_JOURNAL_LIMIT
    try:
        limit = int(value)
    except (TypeError, ValueError):
        limit = DEFAULT_JOURNAL_LIMIT
    return expansion_profile.effective_journal_limit(max(0, limit))


# Deliberate prompt budgets (R8): memory_values defaults to 2 (hard max 10),
# the full-value block to 4,000 chars, and the key index to 600 chars / 60
# items. Raising any of these needs a fresh section 2 measurement in
# docs/reports/memory-system-context-cost-2026-11-29.md first.
DEFAULT_MEMORY_VALUES = 2
MAX_MEMORY_VALUES = 10
MEMORY_CHAR_LIMIT = 4000
INDEX_CHAR_LIMIT = 600
INDEX_ITEM_LIMIT = 60
# In index mode a fact is an excerpt, not the whole value: the full text stays
# one `agentsctl memory page` away, so the prompt only pays for a preview.
VALUE_EXCERPT_CHARS = 300
JOURNAL_EXCERPT_CHARS = 200


def _memory_value_limit(org: Org | None) -> int:
    raw = getattr(org, "prompt", None) or {}
    value = raw.get("memory_values", DEFAULT_MEMORY_VALUES) if hasattr(raw, "get") else DEFAULT_MEMORY_VALUES
    try:
        limit = int(value)
    except (TypeError, ValueError):
        limit = DEFAULT_MEMORY_VALUES
    return expansion_profile.effective_memory_values(
        max(0, min(MAX_MEMORY_VALUES, limit))
    )


def _facts_cache_state(stats: dict) -> str:
    """One telemetry word for the parsed facts.md mirror (R6)."""
    files = int(stats.get("markdown_files", 0) or 0)
    parsed = int(stats.get("markdown_parsed", 0) or 0)
    cached = int(stats.get("markdown_cached", 0) or 0)
    if files == 0:
        return "none"
    if parsed == 0 and cached:
        return "hit"
    if cached == 0:
        return "miss"
    return "mixed"


DEFAULT_PROJECT_NOTES_BYTES = 2000
NOTES_INDEX_NAME = "README.md"
# P3: the volatile preflight block is a fixed dispatch snapshot plus a <=10-line
# CLI recipe cheat-sheet; prompt.preflight_bytes caps it (1200 B default).
DEFAULT_PREFLIGHT_BYTES = 1200


def _preflight_limit(org: Org | None) -> int:
    raw = getattr(org, "prompt", None) or {}
    value = (
        raw.get("preflight_bytes", DEFAULT_PREFLIGHT_BYTES)
        if hasattr(raw, "get")
        else DEFAULT_PREFLIGHT_BYTES
    )
    try:
        limit = int(value)
    except (TypeError, ValueError):
        return DEFAULT_PREFLIGHT_BYTES
    return max(0, limit)


def _preflight_cheat_sheet() -> list[str]:
    """Commands for the preflight cheat-sheet, read from the tool catalog."""
    try:
        from . import tools as tools_store

        return tools_store.cheat_sheet(tools_store.load_recipes())
    except Exception:
        return []


def _preflight_context_block(
    *,
    project: ProjectConfig | None,
    worktree,
    home: Path,
    conn,
    settings: Settings | None,
    org: Org,
) -> tuple[str, dict]:
    """Bounded local dispatch context and CLI cheat-sheet, or ``("", meta)``.

    No network call: queue counts come from the run's read-only DB connection,
    the PR open/ready line comes from the local ``runtime/pr-status.json``
    snapshot written by ``pr status`` (omitted when absent), and the
    cheat-sheet comes from the checked-in ``tool_recipes.json`` catalog.
    """
    cap = _preflight_limit(org)
    meta = {"preflight_bytes": 0, "preflight_cap": cap}
    if cap <= 0:
        return "", meta
    checkout_path = None
    if project is not None:
        configured = project.workdir(home)
        if configured is not None:
            checkout_path = str(configured)
        elif project.path:
            checkout_path = str(project.path)
    worktree_path = str(worktree.path) if worktree is not None else None
    queue_counts = None
    if conn is not None:
        try:
            rows = conn.execute(
                "SELECT state, COUNT(*) FROM messages"
                " WHERE state IN ('needs_input', 'dead', 'queued') GROUP BY state"
            ).fetchall()
            queue_counts = {str(row[0]): int(row[1]) for row in rows}
        except Exception:
            queue_counts = None
    pr_summary = None
    if project is not None:
        try:
            from . import pr_cache

            snapshot = pr_cache.read_snapshot(home, settings)
            pr_summary = pr_cache.project_summary(snapshot, project.slug)
        except Exception:
            pr_summary = None
    from . import prompt_builder_v2

    text = prompt_builder_v2.render_preflight_context(
        project_slug=project.slug if project is not None else None,
        checkout_path=checkout_path,
        worktree_path=worktree_path,
        queue_counts=queue_counts,
        pr_summary=pr_summary,
        cheat_sheet=_preflight_cheat_sheet(),
        cap=cap,
    )
    meta["preflight_bytes"] = len(text.encode("utf-8"))
    return text, meta

# SI-090/SI-109: a skill is a procedure too long for the fixed prompt. The
# prompt carries one index line per skill; the body is read from disk only on
# demand. Skills live where the CLI loads them (SI-062):
# ``<profile>/.github/skills/<name>/SKILL.md``. An agent can also link a
# catalogued skill by name (``agents.<name>.skills``); the loader resolves it
# under ``shared/skills/<category>/<name>/SKILL.md`` and only indexes it.
DEFAULT_SKILLS_BYTES = 2000
# SI-148: the body is metered separately from the index. A body over the
# budget still loads on demand (never inlined); doctor flags it so the owner
# trims it.
DEFAULT_SKILL_BODY_BYTES = 4000
SKILLS_DIR_PARTS = (".github", "skills")
SHARED_SKILLS_DIR_PARTS = ("shared", "skills")
SKILL_FILE_NAME = "SKILL.md"
SKILL_DESCRIPTION_CHARS = 160
SKILL_FILE_READ_BYTES = 65536
# SI-215: a loaded skill body lists the filenames under these dirs (never their
# contents) so progressive disclosure is navigable without inlining them.
SKILL_RESOURCE_DIRS = ("references", "scripts", "assets")
SKILL_RESOURCE_LIMIT = 20
SKILL_RESOURCE_MAX_DEPTH = 4
SKILL_RESOURCE_HEADING = "Resources (read only when needed):"
# SI-216: an optional SKILL.md ``context_command`` runs once when its body
# loads; stdout is capped and appended after the body. Absent means off.
SKILL_CONTEXT_TIMEOUT = 5.0
SKILL_CONTEXT_BYTES = 1024


def _project_notes_limit(org: Org | None) -> int:
    raw = getattr(org, "prompt", None) or {}
    value = (
        raw.get("project_notes_bytes", DEFAULT_PROJECT_NOTES_BYTES)
        if hasattr(raw, "get")
        else DEFAULT_PROJECT_NOTES_BYTES
    )
    try:
        limit = int(value)
    except (TypeError, ValueError):
        return DEFAULT_PROJECT_NOTES_BYTES
    return max(0, limit)


def _notes_index_file(notes_dir: Path) -> Path | None:
    """``README.md`` when present, else the first ``*.md`` in name order."""
    readme = notes_dir / NOTES_INDEX_NAME
    if readme.is_file():
        return readme
    try:
        candidates = sorted(path for path in notes_dir.glob("*.md") if path.is_file())
    except OSError:
        return None
    return candidates[0] if candidates else None


def _project_notes_block(project: ProjectConfig | None, home: Path, cap: int) -> str:
    """Capped project notes index, for the volatile tail only (SI-086).

    A missing project, notes dir or readable index, or a zero cap, yields ``""``
    so the prompt gains no heading and no bytes.
    """
    if project is None or cap <= 0:
        return ""
    workdir = project.workdir(home)
    if workdir is None:
        return ""
    notes_dir = workdir / "notes"
    if not notes_dir.is_dir():
        return ""
    index = _notes_index_file(notes_dir)
    if index is None:
        return ""
    try:
        raw = index.read_bytes()
    except OSError:
        return ""
    text = raw[:cap].decode("utf-8", errors="ignore").rstrip()
    if not text:
        return ""
    marker = ""
    if len(raw) > cap:
        marker = f"\n[truncated: {len(raw) - cap} bytes; full file at {index}]"
    return (
        "\n# Project notes (index)\n"
        f"Source: {index}\n"
        "Only the leading bytes are inlined; read the file for the rest.\n\n"
        f"{text}{marker}\n"
    )


def _skills_limit(org: Org | None) -> int:
    raw = getattr(org, "prompt", None) or {}
    value = (
        raw.get("skills_bytes", DEFAULT_SKILLS_BYTES)
        if hasattr(raw, "get")
        else DEFAULT_SKILLS_BYTES
    )
    try:
        limit = int(value)
    except (TypeError, ValueError):
        return DEFAULT_SKILLS_BYTES
    return max(0, limit)


def _skill_body_limit(org: Org | None) -> int:
    raw = getattr(org, "prompt", None) or {}
    value = (
        raw.get("skill_bytes", DEFAULT_SKILL_BODY_BYTES)
        if hasattr(raw, "get")
        else DEFAULT_SKILL_BODY_BYTES
    )
    try:
        limit = int(value)
    except (TypeError, ValueError):
        return DEFAULT_SKILL_BODY_BYTES
    return max(0, limit)


def oversized_skill_bodies(profile_dirs: list[Path], cap: int) -> list[tuple[Path, int]]:
    """``(path, bytes)`` for each skill body over ``cap``, largest first (SI-148).

    The body is never inlined, so an oversized skill still loads only by an
    explicit read; this walk just names it for ``doctor``. A zero cap flags
    nothing.
    """
    if cap <= 0:
        return []
    found: list[tuple[Path, int]] = []
    seen: set[Path] = set()
    for profile_dir in profile_dirs:
        skills_dir = Path(profile_dir).joinpath(*SKILLS_DIR_PARTS)
        try:
            files = sorted(skills_dir.glob(f"*/{SKILL_FILE_NAME}"))
        except OSError:
            continue
        for path in files:
            try:
                if not path.is_file():
                    continue
                resolved = path.resolve()
                size = path.stat().st_size
            except OSError:
                continue
            if resolved in seen:
                continue
            seen.add(resolved)
            if size > cap:
                found.append((path, size))
    found.sort(key=lambda item: (-item[1], str(item[0])))
    return found


# SI-146: the CLI skill tool injects the SKILL.md body on invocation. A run
# records the bytes of each body it loads and warns once when one body is over
# ``prompt.skill_bytes`` (default 4000); the index cap alone only bounded the
# cheap part. Advisory first: the warning never blocks the load or the run.
SKILL_TOOL_NAMES = frozenset({"skill", "skill_load", "load_skill"})
SKILL_READ_TOOL_NAMES = frozenset({"view", "read", "read_file", "open"})
SKILL_PATH_KEYS = ("path", "file_path", "filePath", "file", "fileName", "file_name")
SKILL_NAME_KEYS = ("skill", "skillName", "skill_name", "name")


def _skill_arguments(arguments) -> tuple[dict, str]:
    """Return ``(mapping, raw_text)`` for a tool call's arguments."""
    if isinstance(arguments, dict):
        return arguments, ""
    if isinstance(arguments, str):
        text = arguments.strip()
        if not text:
            return {}, ""
        try:
            parsed = json.loads(text)
        except ValueError:
            return {}, text
        return (parsed, "") if isinstance(parsed, dict) else ({}, text)
    return {}, ""


def _skill_name_from_value(value: str) -> str:
    raw = (value or "").strip().strip("`").strip()
    if not raw:
        return ""
    path = Path(raw)
    if path.name == SKILL_FILE_NAME:
        return path.parent.name or raw
    return raw


# SI-213: a skill tool call with arguments fills ``$ARGUMENTS`` and ``$0``..``$N``
# in the loaded SKILL.md body, or appends ``ARGUMENTS: ...`` when the body has
# no placeholder. No arguments leaves the body byte-identical.
SKILL_ARGUMENTS_KEYS = ("arguments", "args", "input", "skill_args", "skillArguments")
SKILL_ARGUMENTS_PLACEHOLDER = "$ARGUMENTS"
SKILL_ARGUMENT_INDEX_RE = re.compile(r"\$(\d+)")
SKILL_ARGUMENTS_APPEND = "\n\nARGUMENTS: {arguments}\n"


def _skill_arguments_text(arguments, name: str = "") -> str:
    """The caller's arguments text for ``$ARGUMENTS`` (SI-213), else ``""``.

    ``skill`` tool arguments may carry an ``arguments`` string or a list of
    strings (joined with spaces); a raw non-JSON argument string is the skill
    name unless it differs from ``name``. The skill name is never an argument.
    """
    mapping, raw_text = _skill_arguments(arguments)
    for key in SKILL_ARGUMENTS_KEYS:
        value = mapping.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, list) and value and all(
            isinstance(item, (str, int, float)) for item in value
        ):
            parts = [str(item).strip() for item in value if str(item).strip()]
            if parts:
                return " ".join(parts)
    if raw_text and raw_text.strip() == str(name or "").strip():
        return ""
    return raw_text.strip()


def _skill_arguments_substitute(body: str, arguments: str) -> str:
    """Substitute ``$ARGUMENTS`` and ``$N`` in a skill body (SI-213).

    ``$ARGUMENTS`` is the whole arguments text; ``$0``..``$N`` are the
    whitespace-separated tokens. A body with no placeholder keeps its bytes and
    gains ``ARGUMENTS: ...`` after it. No arguments returns the body unchanged,
    so a skill called without arguments loads byte-identically.
    """
    if not arguments:
        return body
    tokens = arguments.split()

    def token(match: re.Match) -> str:
        index = int(match.group(1))
        return tokens[index] if index < len(tokens) else ""

    replaced = SKILL_ARGUMENT_INDEX_RE.sub(token, body)
    replaced = replaced.replace(SKILL_ARGUMENTS_PLACEHOLDER, arguments)
    if (
        SKILL_ARGUMENTS_PLACEHOLDER in body
        or SKILL_ARGUMENT_INDEX_RE.search(body)
    ):
        return replaced
    return body.rstrip("\n") + SKILL_ARGUMENTS_APPEND.format(arguments=arguments)


def _skill_slash_arguments(text: str, name: str) -> str:
    """Text after ``/name`` on the same line in a task body (SI-213)."""
    if not name:
        return ""
    pattern = re.compile(
        r"(?<![A-Za-z0-9_./:@])/" + re.escape(name) + r"(?![A-Za-z0-9_.-])([^\n]*)"
    )
    for match in pattern.finditer(text or ""):
        arguments = match.group(1).strip()
        if arguments:
            return arguments
    return ""


def skill_load_request(tool: str, arguments) -> tuple[str, str] | None:
    """Return ``(name, value)`` when a tool call targets a skill body (SI-147).

    ``None`` when the tool is not a skill-body load, or when a ``view``/``read``
    targets something other than a ``SKILL.md``. A ``skill`` tool call with no
    name still returns an empty name so the failed load can be reported.
    """
    lowered = str(tool or "").strip().lower()
    mapping, raw_text = _skill_arguments(arguments)
    if lowered in SKILL_TOOL_NAMES:
        value = ""
        for key in SKILL_NAME_KEYS:
            candidate = mapping.get(key)
            if isinstance(candidate, str) and candidate.strip():
                value = candidate
                break
        if not value and raw_text:
            value = raw_text
        if not value:
            for key in SKILL_PATH_KEYS:
                candidate = mapping.get(key)
                if isinstance(candidate, str) and candidate.strip():
                    value = candidate
                    break
        return _skill_name_from_value(value), value
    if lowered in SKILL_READ_TOOL_NAMES:
        value = ""
        for key in SKILL_PATH_KEYS:
            candidate = mapping.get(key)
            if isinstance(candidate, str) and candidate.strip():
                value = candidate
                break
        if not value or not value.strip().strip("`").endswith(SKILL_FILE_NAME):
            return None
        return _skill_name_from_value(value), value
    return None


def skill_body_resolution(
    profile_dir: Path,
    home: Path,
    name: str,
    linked_skills: list[str] | None = None,
    cwd: Path | None = None,
) -> tuple[tuple[str, Path] | None, str | None]:
    """Resolve a skill body and return ``(target, failure_reason)`` (SI-147).

    Profile skills win, then a project skill under ``<cwd>/.github/skills``, then a
    linked shared skill, matching the index order in :func:`_skills_index_block`.
    A path that already names a ``SKILL.md`` is accepted relative to ``cwd`` or
    ``home``. On failure the reason is one of ``missing_name``, ``not_found`` or
    ``unreadable``.
    """
    raw = (name or "").strip().strip("`").strip()
    if not raw:
        return None, "missing_name"
    unreadable = False
    base = Path(raw).expanduser()
    if base.name == SKILL_FILE_NAME:
        candidates = [base] if base.is_absolute() else [
            Path(cwd or home) / base,
            Path(home) / base,
            Path(profile_dir) / base,
        ]
        for candidate in candidates:
            try:
                if candidate.is_file():
                    return (candidate.parent.name, candidate), None
            except OSError:
                unreadable = True
                continue
        return None, ("unreadable" if unreadable else "not_found")
    profile_skill = Path(profile_dir).joinpath(*SKILLS_DIR_PARTS, raw, SKILL_FILE_NAME)
    try:
        if profile_skill.is_file():
            return (raw, profile_skill), None
    except OSError:
        unreadable = True
    project_skill = Path(cwd or home).joinpath(*SKILLS_DIR_PARTS, raw, SKILL_FILE_NAME)
    try:
        if project_skill.is_file():
            return (raw, project_skill), None
    except OSError:
        unreadable = True
    if linked_skills and raw in linked_skills:
        shared_dir = Path(home).joinpath(*SHARED_SKILLS_DIR_PARTS)
        try:
            matches = sorted(
                path
                for path in shared_dir.glob(f"*/{raw}/{SKILL_FILE_NAME}")
                if path.is_file()
            )
        except OSError:
            unreadable = True
            matches = []
        if matches:
            return (raw, matches[0]), None
    return None, ("unreadable" if unreadable else "not_found")


def skill_body_path(
    profile_dir: Path,
    home: Path,
    name: str,
    linked_skills: list[str] | None = None,
    cwd: Path | None = None,
) -> tuple[str, Path] | None:
    """Resolve a skill name or ``SKILL.md`` path to ``(name, path)`` (SI-146).

    Profile skills win, then a linked shared skill, matching the index order in
    :func:`_skills_index_block`. A path that already names a ``SKILL.md`` is
    accepted relative to ``cwd`` or ``home``. Missing or unreadable files yield
    ``None``.
    """
    target, _ = skill_body_resolution(
        profile_dir, home, name, linked_skills, cwd
    )
    return target


def skill_load_target(
    tool: str,
    arguments,
    profile_dir: Path,
    home: Path,
    linked_skills: list[str] | None = None,
    cwd: Path | None = None,
) -> tuple[str, Path] | None:
    """The ``(name, path)`` a tool call loads, or ``None`` when it is not a load.

    The CLI ``skill`` tool takes the skill name; an explicit ``view``/``read`` of
    a ``SKILL.md`` path is the same body load, so both are metered.
    """
    request = skill_load_request(tool, arguments)
    if request is None:
        return None
    _, value = request
    return skill_body_path(profile_dir, home, value, linked_skills, cwd)


def skill_body_warning_text(warning: dict) -> str:
    """One-line advisory for an over-budget skill body load (SI-146)."""
    return (
        f"Skill `{warning.get('skill')}` loaded {warning.get('bytes')} B,"
        f" over the {warning.get('cap')} B skill_bytes budget (warn only)."
    )


def skill_load_fail_text(failure: dict) -> str:
    """One-line telemetry message for a failed skill body load (SI-147)."""
    text = (
        f"Skill `{failure.get('skill') or '(unknown)'}` failed to load"
        f" ({failure.get('reason') or 'unknown'})."
    )
    detail = str(failure.get("detail") or "").strip()
    if detail:
        text += f" {detail}"
    return text


def skill_deprecation_warning_text(warning: dict) -> str:
    """One-line advisory for a deprecated skill load (SI-151)."""
    return (
        f"Skill `{warning.get('skill')}` is deprecated;"
        f" superseded by `{warning.get('superseded_by')}`."
    )


class SkillBodyLoads:
    """Meter skill bodies a run loads, warns over the cap, records failures.

    ``observe_start`` remembers the skill a tool call targets; ``observe_complete``
    records its body bytes only when the call succeeded. A failed load emits one
    ``fail`` record with the skill name and reason instead of a ``load`` (SI-147),
    counted once per tool call. An over-cap body yields one warning per skill per
    run.
    """

    def __init__(
        self,
        profile_dir: Path,
        home: Path,
        cap: int,
        linked_skills: list[str] | None = None,
        cwd: Path | None = None,
        preloaded: list[dict] | None = None,
    ) -> None:
        self.profile_dir = Path(profile_dir)
        self.home = Path(home)
        self.cap = max(0, int(cap))
        self.linked_skills = list(linked_skills or [])
        self.cwd = Path(cwd) if cwd is not None else self.home
        self.bytes = 0
        self.loads = 0
        self.warnings = 0
        self.deprecated_warnings = 0
        self.failures = 0
        self.names: list[str] = []
        self.warned: set[str] = set()
        self.deprecated_warned: set[str] = set()
        self.failed: list[dict] = []
        self.pending: dict[str, dict] = {}
        self.completed_calls: set[str] = set()
        self._pending_failures: list[dict] = []
        self.triggered: list[dict] = []
        self.triggered_names: set[str] = set()
        self.trigger_candidates = triggered_skill_entries(
            self.profile_dir, self.home, self.linked_skills, self.cwd
        )
        for item in preloaded or []:
            if not isinstance(item, dict):
                continue
            name = str(item.get("skill") or "").strip()
            if not name or name in self.triggered_names:
                continue
            size = max(0, int(item.get("bytes") or 0))
            kind = str(item.get("trigger_kind") or "keyword")
            result = {
                "skill": name,
                "trigger": str(item.get("trigger") or ""),
                "trigger_kind": kind,
                "matched": str(item.get("matched") or item.get("trigger") or ""),
                "path": str(item.get("path") or ""),
                "bytes": size,
                "cap": self.cap,
                "truncated": bool(item.get("truncated")),
                "source": str(
                    item.get("source")
                    or ("explicit" if kind == "explicit" else "model")
                ),
            }
            if item.get("context_bytes"):
                result["context_bytes"] = int(item.get("context_bytes") or 0)
            if item.get("resources"):
                result["resources"] = list(item["resources"])
            if item.get("resources_truncated"):
                result["resources_truncated"] = True
            self.triggered.append(result)
            self.triggered_names.add(name)
            self.bytes += size
            self.loads += 1
            self.names.append(name)

    def observe_trigger(
        self, event: dict, tool_names: dict[str, str] | None = None
    ) -> list[dict]:
        """Inject the body of a path-triggered skill on a matching read/edit.

        Returns one ``{"trigger": ..., "text": ...}`` entry per newly triggered
        skill (one per run), or ``[]`` when nothing matches. A skill already
        loaded by a keyword or earlier path trigger is never injected again.
        """
        if self.cap <= 0 or not isinstance(event, dict):
            return []
        if event.get("type") != "tool.execution_start":
            return []
        if not self.trigger_candidates:
            return []
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        call_id = data.get("toolCallId") or data.get("tool_call_id")
        tool = self._tool(data, tool_names)
        arguments = self._arguments(data)
        target = skill_tool_path(tool, arguments)
        if not target:
            return []
        for entry in self.trigger_candidates:
            name = str(entry.get("skill") or "")
            if not name or name in self.triggered_names:
                continue
            for pattern in entry.get("paths") or []:
                if not skill_path_matches(pattern, target, self.cwd):
                    continue
                body, size, truncated, context_bytes = _skill_body_load(
                    entry["path"], self.cap
                )
                resource_block, resources, resources_truncated = (
                    _skill_resources_block(entry["path"])
                )
                try:
                    display = Path(entry["path"]).relative_to(self.home)
                except ValueError:
                    display = Path(entry["path"])
                result = {
                    "skill": name,
                    "trigger": str(pattern),
                    "trigger_kind": "paths",
                    "matched": str(target),
                    "path": str(entry["path"]),
                    "bytes": size,
                    "cap": self.cap,
                    "truncated": truncated,
                    "source": "model",
                    "text": (
                        f"\n## `{name}` (trigger: paths `{pattern}`)\n"
                        f"Path: `{display}` (matched `{target}`)\n\n"
                        f"{body}{resource_block}\n"
                    ),
                }
                if context_bytes:
                    result["context_bytes"] = context_bytes
                if resources or resources_truncated:
                    result["resources"] = resources
                    if resources_truncated:
                        result["resources_truncated"] = True
                self.triggered.append(
                    {key: value for key, value in result.items() if key != "text"}
                )
                self.triggered_names.add(name)
                self.bytes += size
                self.loads += 1
                self.names.append(name)
                return [result]
        return []

    def _tool(self, data: dict, tool_names: dict[str, str] | None) -> str:
        call_id = data.get("toolCallId") or data.get("tool_call_id")
        tool = (tool_names or {}).get(str(call_id)) if call_id else None
        return str(tool or data.get("toolName") or data.get("name") or "")

    def _arguments(self, data: dict):
        return data.get("arguments") or data.get("rawInput") or data.get("raw_input")

    def _resolve(self, data: dict, tool_names: dict[str, str] | None) -> dict | None:
        request = skill_load_request(self._tool(data, tool_names), self._arguments(data))
        if request is None:
            return None
        name, value = request
        target, reason = skill_body_resolution(
            self.profile_dir,
            self.home,
            value,
            self.linked_skills,
            self.cwd,
        )
        if target is not None:
            return {
                "name": target[0],
                "path": target[1],
                "reason": None,
                "arguments": _skill_arguments_text(self._arguments(data), value),
            }
        return {
            "name": name or "(unknown)",
            "path": None,
            "reason": reason or "not_found",
        }

    def observe_start(self, event: dict, tool_names: dict[str, str] | None = None) -> None:
        if not isinstance(event, dict) or event.get("type") != "tool.execution_start":
            return
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        call_id = data.get("toolCallId") or data.get("tool_call_id")
        if not call_id:
            return
        info = self._resolve(data, tool_names)
        if info is None:
            self.pending.pop(str(call_id), None)
            return
        info["call_id"] = str(call_id)
        self.pending[str(call_id)] = info

    def observe_complete(
        self, event: dict, tool_names: dict[str, str] | None = None
    ) -> dict | None:
        if not isinstance(event, dict) or event.get("type") != "tool.execution_complete":
            return None
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        call_id = data.get("toolCallId") or data.get("tool_call_id")
        normalized = str(call_id) if call_id else ""
        if normalized and normalized in self.completed_calls:
            return None
        info = self.pending.pop(normalized, None) if normalized else None
        if info is None:
            info = self._resolve(data, tool_names)
        if info is None:
            return None
        if normalized:
            self.completed_calls.add(normalized)
        name = str(info.get("name") or "(unknown)")
        if data.get("success") is False:
            detail = ""
            error = data.get("error")
            if isinstance(error, dict):
                detail = str(error.get("message") or "").strip()
            elif isinstance(error, str):
                detail = error.strip()
            self.record_failure(
                name,
                "tool_failed",
                detail=detail,
                call_id=normalized or None,
            )
            return None
        reason = info.get("reason")
        path = info.get("path")
        if reason or path is None:
            self.record_failure(
                name,
                str(reason or "not_found"),
                call_id=normalized or None,
            )
            return None
        try:
            size = path.stat().st_size
        except OSError:
            self.record_failure(
                name,
                "unreadable",
                call_id=normalized or None,
            )
            return None
        arguments = str(info.get("arguments") or "")
        context_command = skill_context_command(path)
        if arguments or context_command:
            if arguments:
                _body, size, truncated, context_bytes = _skill_body_load(
                    path, self.cap, arguments
                )
            else:
                _context_text, context_bytes = _skill_context_output(path)
                size += context_bytes
                truncated = False
            outcome = self.record(
                name, size, path, context_bytes=context_bytes
            )
            if arguments:
                outcome["load"]["arguments"] = arguments
                if truncated:
                    outcome["load"]["truncated"] = True
            return outcome
        return self.record(name, size, path)

    def record_failure(
        self,
        name: str,
        reason: str,
        *,
        detail: str = "",
        call_id: str | None = None,
    ) -> dict:
        """Record one failed load and return its name+reason entry."""
        entry = {
            "skill": str(name or "").strip() or "(unknown)",
            "reason": str(reason or "").strip() or "unknown",
        }
        if detail:
            entry["detail"] = detail
        if call_id:
            entry["call_id"] = str(call_id)
        self.failures += 1
        self.failed.append(entry)
        self._pending_failures.append(entry)
        return entry

    def drain_failures(self) -> list[dict]:
        """Return failures recorded since the last drain, then clear the queue."""
        pending = self._pending_failures
        self._pending_failures = []
        return pending

    def record(
        self,
        name: str,
        size: int,
        path: Path | None = None,
        context_bytes: int = 0,
    ) -> dict:
        """Record one loaded body; return its load line and optional warnings."""
        size = max(0, int(size))
        self.bytes += size
        self.loads += 1
        self.names.append(name)
        superseded_by = skill_superseded_by(path) if path is not None else None
        over = self.cap > 0 and size > self.cap
        load = {
            "skill": name,
            "bytes": size,
            "total_bytes": self.bytes,
            "cap": self.cap,
            "over_cap": over,
            "loads": self.loads,
            "source": "explicit",
        }
        if context_bytes:
            load["context_bytes"] = int(context_bytes)
        if superseded_by:
            load["superseded_by"] = superseded_by
            load["deprecated"] = True
        if path is not None:
            resources, resources_truncated = skill_resources(path)
            if resources or resources_truncated:
                load["resources"] = resources
                if resources_truncated:
                    load["resources_truncated"] = True
        warning = None
        if over and name not in self.warned:
            self.warned.add(name)
            self.warnings += 1
            warning = {
                "skill": name,
                "bytes": size,
                "total_bytes": self.bytes,
                "cap": self.cap,
            }
        deprecation = None
        if superseded_by and name not in self.deprecated_warned:
            self.deprecated_warned.add(name)
            self.deprecated_warnings += 1
            self.warnings += 1
            deprecation = {
                "skill": name,
                "superseded_by": superseded_by,
            }
        return {
            "load": load,
            "warning": warning,
            "deprecation": deprecation,
        }

    def summary(self) -> dict:
        return {
            "bytes": self.bytes,
            "loads": self.loads,
            "cap": self.cap,
            "warnings": self.warnings,
            "deprecation_warnings": self.deprecated_warnings,
            "failures": self.failures,
            "failed": list(self.failed),
            "skills": list(self.names),
            "warned": sorted(self.warned),
            "deprecated": sorted(self.deprecated_warned),
            "triggered": list(self.triggered),
            "triggered_loads": len(self.triggered),
        }


def _read_skill_head(path: Path) -> bytes:
    """Read the trigger bytes without marking the skill as just read.

    Index assembly runs every prompt and reads every skill head; a plain read
    would bump every atime and erase the last-body-read order (SI-153).
    ``O_NOATIME`` needs ownership and is Linux-only, so fall back to a normal
    read when it is unavailable or denied.
    """
    noatime = getattr(os, "O_NOATIME", 0)
    if noatime:
        try:
            fd = os.open(path, os.O_RDONLY | noatime)
        except OSError:
            pass
        else:
            try:
                with os.fdopen(fd, "rb") as handle:
                    return handle.read(SKILL_FILE_READ_BYTES)
            except OSError:
                return b""
    try:
        with path.open("rb") as handle:
            return handle.read(SKILL_FILE_READ_BYTES)
    except OSError:
        return b""


def _yaml_scalar(value: str) -> str:
    value = value.strip()
    if not value:
        return ""
    if value[0] in "\"'":
        quote = value[0]
        end = value.find(quote, 1)
        if end != -1:
            value = value[1:end]
    else:
        for marker in (" #", "\t#"):
            index = value.find(marker)
            if index != -1:
                value = value[:index]
                break
    return " ".join(value.split())


def _flow_metadata_value(text: str, key: str) -> str:
    inner = text.strip()
    for marker in (" #", "\t#"):
        index = inner.find(marker)
        if index != -1:
            inner = inner[:index].strip()
    if not inner.startswith("{") or not inner.endswith("}"):
        return ""
    for part in inner[1:-1].split(","):
        name, separator, value = part.partition(":")
        if separator and name.strip().strip("\"'").lower() == key:
            return _yaml_scalar(value)
    return ""


def _superseded_by_from_frontmatter(text: str) -> str | None:
    text = text.lstrip("\ufeff")
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None
    end = None
    for index, line in enumerate(lines[1:], start=1):
        if line.strip() == "---":
            end = index
            break
    if end is None:
        return None
    front = lines[1:end]
    index = 0
    while index < len(front):
        raw = front[index]
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            index += 1
            continue
        key, separator, value = raw.partition(":")
        if not separator or key.strip().lower() != "metadata":
            index += 1
            continue
        inline = value.strip()
        if inline:
            if inline.startswith("{"):
                parts = [inline]
                while "}" not in parts[-1] and index + 1 < len(front):
                    index += 1
                    parts.append(front[index].strip())
                successor = _flow_metadata_value(" ".join(parts), "superseded_by")
            else:
                successor = _flow_metadata_value(inline, "superseded_by")
            if successor:
                return successor
            index += 1
            continue
        base_indent = len(raw) - len(raw.lstrip(" \t"))
        cursor = index + 1
        while cursor < len(front):
            sub = front[cursor]
            sub_stripped = sub.strip()
            if not sub_stripped or sub_stripped.startswith("#"):
                cursor += 1
                continue
            indent = len(sub) - len(sub.lstrip(" \t"))
            if indent <= base_indent:
                break
            sub_key, sub_sep, sub_value = sub.partition(":")
            if sub_sep and sub_key.strip().strip("\"'").lower() == "superseded_by":
                successor = _yaml_scalar(sub_value)
                if successor:
                    return successor
            cursor += 1
        index = cursor
    return None


def skill_superseded_by(path: Path) -> str | None:
    """The ``metadata.superseded_by`` successor in a SKILL.md, if any (SI-151).

    Follows the skills spec's ``metadata`` key-value map: a block mapping under
    ``metadata:`` or an inline mapping. Missing or malformed frontmatter yields
    ``None`` so an unreadable skill is treated as active.
    """
    try:
        text = _read_skill_head(Path(path)).decode("utf-8", errors="ignore")
    except OSError:
        return None
    return _superseded_by_from_frontmatter(text)


def skill_model_invocation_disabled(path: Path) -> bool:
    """True when a SKILL.md sets top-level ``disable-model-invocation: true``.

    Follows the skills spec's ``disable-model-invocation`` flag (SI-212): such a
    skill stays out of the prompt index and trigger matching, while an explicit
    ``/skill-name`` in the task body or the skill tool still loads its body.
    """
    try:
        text = _read_skill_head(Path(path)).decode("utf-8", errors="ignore")
    except OSError:
        return False
    text = text.lstrip("\ufeff")
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return False
    for line in lines[1:]:
        if line.strip() == "---":
            break
        if line[:1] in (" ", "\t") or line.lstrip().startswith("-"):
            continue
        key, separator, value = line.partition(":")
        if not separator:
            continue
        name = key.strip().lower().replace("_", "-")
        if name == "disable-model-invocation":
            value = _yaml_scalar(value).lower()
            return value in ("true", "yes", "on", "1")
    return False


def _skill_description(path: Path) -> str:
    """The trigger line of a skill: front-matter ``description:`` else first prose line."""
    text = _read_skill_head(path).decode("utf-8", errors="ignore")
    if not text:
        return ""
    text = text.lstrip("\ufeff")
    lines = text.splitlines()
    if lines and lines[0].strip() == "---":
        for line in lines[1:]:
            if line.strip() == "---":
                break
            key, sep, value = line.partition(":")
            if sep and key.strip().lower() == "description":
                return " ".join(value.strip().split())
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and stripped != "---":
            return " ".join(stripped.split())
    return ""


SKILL_TRIGGER_KEYS = ("triggers", "trigger", "paths", "path")
SKILL_EDIT_TOOLS = frozenset(
    {
        "edit",
        "write",
        "create",
        "apply_patch",
        "edit_file",
        "write_file",
        "str_replace",
        "multi_edit",
        "delete",
        "mkdir",
        "str_replace_editor",
        "str_replace_based_edit_tool",
        "patch",
    }
)
SKILL_READ_TOOLS = frozenset({"view", "read", "read_file", "open"})
SKILL_PATH_ARG_KEYS = (
    "path",
    "file_path",
    "filePath",
    "file",
    "fileName",
    "file_name",
    "target_file",
    "filename",
    "notebook_path",
)
SKILL_TRIGGER_HEADING = "\n# Triggered skills (auto-loaded)\n"
SKILL_SLASH_RE = re.compile(
    r"(?<![A-Za-z0-9_./:@])/([A-Za-z0-9][A-Za-z0-9_.-]*)"
)


def _skill_frontmatter_lines(path: Path) -> list[str]:
    """Raw lines inside a SKILL.md frontmatter block, or ``[]`` when absent."""
    text = _read_skill_head(Path(path)).decode("utf-8", errors="ignore")
    text = text.lstrip("\ufeff")
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return []
    for index, line in enumerate(lines[1:], start=1):
        if line.strip() == "---":
            return lines[1:index]
    return []


def _trigger_items(value: str) -> list[str]:
    """Split one frontmatter trigger value into clean items."""
    text = str(value or "").strip()
    if not text:
        return []
    if text.startswith("[") and text.endswith("]"):
        parts = [part.strip() for part in text[1:-1].split(",")]
    elif "," in text:
        parts = [part.strip() for part in text.split(",")]
    else:
        parts = [text]
    items: list[str] = []
    for part in parts:
        item = _yaml_scalar(part)
        if item and item not in items:
            items.append(item)
    return items


def skill_triggers(path: Path) -> dict:
    """Optional keyword/command and path triggers from a SKILL.md (SI-189).

    Reads the structured ``triggers:`` mapping (``keywords:``/``commands:``),
    bare ``triggers:`` items and top-level ``paths:`` list or inline globs.
    A skill without triggers returns empty lists.
    """
    keywords: list[str] = []
    commands: list[str] = []
    paths: list[str] = []

    def add(target: list[str], value: str) -> None:
        for item in _trigger_items(value):
            if item not in target:
                target.append(item)

    lines = _skill_frontmatter_lines(Path(path))
    index = 0
    while index < len(lines):
        raw = lines[index]
        stripped = raw.strip()
        if not stripped or stripped.startswith("#") or stripped.startswith("-"):
            index += 1
            continue
        indent = len(raw) - len(raw.lstrip(" \t"))
        key, sep, value = raw.partition(":")
        name = key.strip().lower()
        if not sep or indent != 0:
            index += 1
            continue
        if name in ("triggers", "trigger"):
            inline = value.strip()
            if inline:
                if inline.startswith("{"):
                    inner = inline.strip("{}")
                    for part in inner.split(","):
                        sub_key, sub_sep, sub_value = part.partition(":")
                        if sub_sep:
                            label = sub_key.strip().lower()
                            if label in ("keywords", "keyword"):
                                add(keywords, sub_value)
                            elif label in ("commands", "command"):
                                add(commands, sub_value)
                            elif label in ("paths", "path"):
                                add(paths, sub_value)
                else:
                    add(keywords, inline)
            current = "keywords"
            cursor = index + 1
            while cursor < len(lines):
                sub = lines[cursor]
                sub_stripped = sub.strip()
                if not sub_stripped or sub_stripped.startswith("#"):
                    cursor += 1
                    continue
                sub_indent = len(sub) - len(sub.lstrip(" \t"))
                if sub_indent <= indent:
                    break
                if sub_stripped.startswith("-"):
                    item = _yaml_scalar(sub_stripped[1:])
                    target = commands if current == "commands" else (
                        paths if current == "paths" else keywords
                    )
                    if item and item not in target:
                        target.append(item)
                else:
                    sub_key, sub_sep, sub_value = sub_stripped.partition(":")
                    if sub_sep:
                        label = sub_key.strip().lower()
                        if label in ("keywords", "keyword"):
                            current = "keywords"
                            add(keywords, sub_value)
                        elif label in ("commands", "command"):
                            current = "commands"
                            add(commands, sub_value)
                        elif label in ("paths", "path"):
                            current = "paths"
                            add(paths, sub_value)
                cursor += 1
            index = cursor
            continue
        if name in ("keywords", "keyword"):
            add(keywords, value)
            index += 1
            continue
        if name in ("commands", "command"):
            add(commands, value)
            index += 1
            continue
        if name in ("paths", "path"):
            if value.strip():
                add(paths, value)
            cursor = index + 1
            while cursor < len(lines):
                sub = lines[cursor]
                sub_stripped = sub.strip()
                if not sub_stripped or sub_stripped.startswith("#"):
                    cursor += 1
                    continue
                sub_indent = len(sub) - len(sub.lstrip(" \t"))
                if sub_indent <= indent:
                    break
                if sub_stripped.startswith("-"):
                    item = _yaml_scalar(sub_stripped[1:])
                    if item and item not in paths:
                        paths.append(item)
                else:
                    sub_key, sub_sep, sub_value = sub_stripped.partition(":")
                    if sub_sep and sub_key.strip().lower() in ("paths", "path"):
                        add(paths, sub_value)
                cursor += 1
            index = cursor
            continue
        index += 1
    return {"keywords": keywords, "commands": commands, "paths": paths}


def _skill_trigger_roots(home: Path, cwd: Path | None) -> list[Path]:
    home = Path(home)
    roots: list[Path] = []
    for candidate in (
        home.joinpath(*SHARED_SKILLS_DIR_PARTS),
        home.parent.joinpath(*SHARED_SKILLS_DIR_PARTS)
        if home.parent != home
        else None,
        Path(cwd).joinpath(*SHARED_SKILLS_DIR_PARTS) if cwd is not None else None,
    ):
        if candidate is not None and candidate not in roots:
            roots.append(candidate)
    return roots


def _skill_entry_files(
    profile_dir: Path,
    home: Path,
    linked_skills: list[str] | None = None,
    cwd: Path | None = None,
) -> list[Path]:
    """Skill files in profile -> project -> shared order, one per name."""
    files: list[Path] = []
    seen_paths: set[Path] = set()
    seen_names: set[str] = set()

    def collect(directory: Path, pattern: str) -> None:
        if not directory.is_dir():
            return
        try:
            found = sorted(
                (path for path in directory.glob(pattern) if path.is_file()),
                key=lambda path: path.parent.name,
            )
        except OSError:
            return
        for path in found:
            try:
                resolved = path.resolve()
            except OSError:
                resolved = path
            name = path.parent.name
            if resolved in seen_paths or name in seen_names:
                continue
            seen_paths.add(resolved)
            seen_names.add(name)
            files.append(path)

    collect(Path(profile_dir).joinpath(*SKILLS_DIR_PARTS), f"*/{SKILL_FILE_NAME}")
    if cwd is not None:
        project_dir = Path(cwd).joinpath(*SKILLS_DIR_PARTS)
        if project_dir != Path(profile_dir).joinpath(*SKILLS_DIR_PARTS):
            collect(project_dir, f"*/{SKILL_FILE_NAME}")
    for root in _skill_trigger_roots(home, cwd):
        collect(root, f"*/*/{SKILL_FILE_NAME}")
    return files


def triggered_skill_entries(
    profile_dir: Path,
    home: Path,
    linked_skills: list[str] | None = None,
    cwd: Path | None = None,
) -> list[dict]:
    """Skills that declare triggers, in profile -> project -> shared order."""
    entries: list[dict] = []
    for path in _skill_entry_files(profile_dir, home, linked_skills, cwd):
        if skill_superseded_by(path) or skill_model_invocation_disabled(path):
            continue
        triggers = skill_triggers(path)
        if not triggers["keywords"] and not triggers["commands"] and not triggers["paths"]:
            continue
        entries.append(
            {
                "skill": path.parent.name,
                "path": path,
                **triggers,
            }
        )
    return entries


def match_keyword_triggers(entries: list[dict], text: str) -> list[dict]:
    """First skill whose keyword/command trigger appears in ``text`` (SI-189)."""
    normalized = _normal(text)
    if not normalized:
        return []
    for entry in entries:
        for kind in ("keywords", "commands"):
            for trigger in entry.get(kind) or []:
                needle = _normal(trigger)
                if needle and needle in normalized:
                    return [
                        {
                            "skill": entry["skill"],
                            "path": entry["path"],
                            "trigger": str(trigger),
                            "trigger_kind": "keyword" if kind == "keywords" else "command",
                            "matched": str(trigger),
                            "source": "model",
                        }
                    ]
    return []


def explicit_skill_entries(
    profile_dir: Path,
    home: Path,
    text: str,
    linked_skills: list[str] | None = None,
    cwd: Path | None = None,
) -> list[dict]:
    """Manual-only skills named explicitly as ``/skill-name`` in the task text.

    Explicit invocation loads the body of a SKILL.md with
    ``disable-model-invocation: true``; the result records the load source as
    ``explicit`` for the trace. A skill without the flag keeps its current
    index and trigger output.
    """
    names: list[str] = []
    for match in SKILL_SLASH_RE.finditer(text or ""):
        name = match.group(1)
        if name and name not in names:
            names.append(name)
    if not names:
        return []
    by_name = {
        path.parent.name: path
        for path in _skill_entry_files(profile_dir, home, linked_skills, cwd)
    }
    matches: list[dict] = []
    for name in names:
        path = by_name.get(name)
        if path is None or not skill_model_invocation_disabled(path):
            continue
        matches.append(
            {
                "skill": name,
                "path": path,
                "trigger": f"/{name}",
                "trigger_kind": "explicit",
                "matched": f"/{name}",
                "source": "explicit",
                "arguments": _skill_slash_arguments(text, name),
            }
        )
    return matches


def _trigger_glob_regex(pattern: str) -> str:
    text = str(pattern or "").strip().strip("`").replace("\\", "/")
    if text.startswith("./"):
        text = text[2:]
    out = ["^"]
    index = 0
    while index < len(text):
        char = text[index]
        if char == "*":
            if index + 1 < len(text) and text[index + 1] == "*":
                index += 2
                if index < len(text) and text[index] == "/":
                    index += 1
                    out.append("(?:.*/)?")
                else:
                    out.append(".*")
                continue
            out.append("[^/]*")
        elif char == "?":
            out.append("[^/]")
        elif char == "[":
            end = text.find("]", index + 1)
            if end != -1:
                out.append(text[index : end + 1])
                index = end
            else:
                out.append(re.escape(char))
        else:
            out.append(re.escape(char))
        index += 1
    out.append("$")
    return "".join(out)


def skill_path_matches(pattern: str, path: str, cwd: Path | None = None) -> bool:
    """Whether ``path`` matches one ``paths`` glob trigger (SI-189)."""
    raw = str(path or "").strip().strip("`").strip()
    if not raw or not str(pattern or "").strip():
        return False
    base = Path(cwd) if cwd is not None else None
    candidate = Path(raw).expanduser()
    if not candidate.is_absolute() and base is not None:
        candidate = base / candidate
    values: list[str] = []
    for item in (raw, str(candidate)):
        text = Path(item).as_posix()
        while text.startswith("./"):
            text = text[2:]
        if text:
            values.append(text)
    if base is not None:
        try:
            values.append(candidate.resolve().relative_to(base.resolve()).as_posix())
        except Exception:
            pass
        try:
            values.append(candidate.resolve().as_posix())
        except Exception:
            pass
    regex = _trigger_glob_regex(pattern)
    return any(re.match(regex, value) for value in values if value)


def skill_tool_path(tool: str, arguments) -> str | None:
    """The file path a read/edit/create tool call names, or ``None``."""
    lowered = str(tool or "").strip().lower()
    if lowered not in SKILL_READ_TOOLS and lowered not in SKILL_EDIT_TOOLS:
        return None
    mapping, _ = _skill_arguments(arguments)
    for key in SKILL_PATH_ARG_KEYS:
        candidate = mapping.get(key)
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip().strip("`").strip()
    return None


def _yaml_command(value: str) -> str:
    """A frontmatter command scalar, preserving spaces inside the command."""
    value = value.strip()
    if not value:
        return ""
    if value[0] in "\"'":
        quote = value[0]
        end = value.find(quote, 1)
        if end != -1:
            return value[1:end]
    for marker in (" #", "\t#"):
        index = value.find(marker)
        if index != -1:
            value = value[:index]
            break
    return value.strip()


def skill_context_command(path: Path) -> str:
    """Optional top-level ``context_command`` from a SKILL.md (SI-216).

    Missing, empty or malformed frontmatter yields ``""`` (command off).
    """
    for line in _skill_frontmatter_lines(Path(path)):
        if line[:1] in (" ", "\t") or line.lstrip().startswith("-"):
            continue
        key, separator, value = line.partition(":")
        if not separator:
            continue
        name = key.strip().lower().replace("_", "-")
        if name == "context-command":
            return _yaml_command(value)
    return ""


def _skill_context_output(path: Path) -> tuple[str, int]:
    """Run a skill's ``context_command`` with timeout and output cap (SI-216).

    Returns ``(text, bytes)``; a missing command, non-zero exit, spawn error
    or timeout yields ``("", 0)`` so the body stays unchanged.
    """
    command = skill_context_command(Path(path))
    if not command:
        return "", 0
    process = None
    try:
        process = subprocess.Popen(
            command,
            shell=True,
            cwd=str(Path(path).parent),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        try:
            stdout, _stderr = process.communicate(timeout=SKILL_CONTEXT_TIMEOUT)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except OSError:
                try:
                    process.kill()
                except OSError:
                    pass
            try:
                process.communicate(timeout=1)
            except Exception:
                pass
            return "", 0
        if process.returncode != 0:
            return "", 0
    except (OSError, subprocess.SubprocessError, ValueError):
        if process is not None and process.poll() is None:
            try:
                process.kill()
            except OSError:
                pass
        return "", 0
    raw = stdout or b""
    if len(raw) > SKILL_CONTEXT_BYTES:
        raw = raw[:SKILL_CONTEXT_BYTES]
    text = raw.decode("utf-8", errors="ignore")
    return text, len(text.encode("utf-8"))


def _skill_body_load(
    path: Path, cap: int, arguments: str = ""
) -> tuple[str, int, bool, int]:
    """Read a skill body and append its context output (SI-146/SI-213/SI-216).

    Returns ``(text, bytes, truncated, context_bytes)`` where ``bytes`` includes
    any appended stdout and ``context_bytes`` is only its share.
    """
    if cap <= 0:
        return "", 0, False, 0
    try:
        raw = Path(path).read_bytes()
    except OSError:
        return "", 0, False, 0
    if not arguments:
        truncated = len(raw) > cap
        data = raw[:cap] if truncated else raw
        text = data.decode("utf-8", errors="ignore")
    else:
        text = raw.decode("utf-8", errors="ignore")
        text = _skill_arguments_substitute(text, arguments)
        data = text.encode("utf-8")
        truncated = len(data) > cap
        if truncated:
            text = data[:cap].decode("utf-8", errors="ignore")
    context_text, context_bytes = _skill_context_output(Path(path))
    if context_text:
        if text and not text.endswith("\n"):
            text += "\n"
        text += context_text
    return text, len(text.encode("utf-8")), truncated, context_bytes


def _skill_body_text(
    path: Path, cap: int, arguments: str = ""
) -> tuple[str, int, bool]:
    """Read a SKILL.md body for a load (SI-146, SI-213).

    ``arguments`` (the skill tool call's argument text) fills ``$ARGUMENTS`` and
    ``$N`` in the body, or appends ``ARGUMENTS: ...`` when the body has no
    placeholder; the result is capped at ``cap`` bytes after substitution. No
    arguments leaves the body byte-identical to the file. An optional
    ``context_command`` stdout is appended after the body (SI-216).
    """
    text, size, truncated, _context_bytes = _skill_body_load(path, cap, arguments)
    return text, size, truncated


def skill_resources(
    path: Path, limit: int = SKILL_RESOURCE_LIMIT
) -> tuple[list[str], bool]:
    """Filenames under a skill's references/, scripts/ and assets/ (SI-215).

    Returns ``(names, truncated)`` with at most ``limit`` relative POSIX paths
    in deterministic order. Only directory entries are read; file contents are
    never opened. Symlinks are skipped and subdirectories past
    ``SKILL_RESOURCE_MAX_DEPTH`` or entries over the cap set ``truncated``.
    """
    limit = max(0, int(limit))
    if limit <= 0:
        return [], False
    skill_dir = Path(path).parent
    names: list[str] = []
    truncated = False
    for resource_dir in SKILL_RESOURCE_DIRS:
        root = skill_dir / resource_dir
        try:
            if root.is_symlink() or not root.is_dir():
                continue
        except OSError:
            continue
        pending: list[tuple[Path, int]] = [(root, 1)]
        while pending and not truncated:
            directory, depth = pending.pop(0)
            try:
                entries = sorted(directory.iterdir(), key=lambda item: item.name)
            except OSError:
                continue
            subdirs: list[Path] = []
            for entry in entries:
                try:
                    if entry.is_symlink():
                        continue
                    if entry.is_dir():
                        if depth >= SKILL_RESOURCE_MAX_DEPTH:
                            truncated = True
                            break
                        subdirs.append(entry)
                        continue
                    if not entry.is_file():
                        continue
                except OSError:
                    continue
                if len(names) >= limit:
                    truncated = True
                    break
                try:
                    names.append(entry.relative_to(skill_dir).as_posix())
                except ValueError:
                    continue
            if truncated:
                break
            pending[0:0] = [(subdir, depth + 1) for subdir in subdirs]
    return names, truncated


def _skill_resources_block(path: Path) -> tuple[str, list[str], bool]:
    """Resource listing appended to a loaded skill body (SI-215).

    Empty when the skill has no resource dirs/files, so a plain skill keeps its
    current output byte-for-byte.
    """
    names, truncated = skill_resources(path)
    if not names and not truncated:
        return "", [], False
    lines = [f"\n{SKILL_RESOURCE_HEADING}"]
    lines.extend(f"- `{name}`" for name in names)
    if truncated:
        lines.append(
            f"- ... (more files not listed; cap {SKILL_RESOURCE_LIMIT} files)"
        )
    return "\n".join(lines) + "\n", names, truncated


def _triggered_skills_block(
    profile_dir: Path,
    home: Path,
    message_text: str,
    cap: int,
    linked_skills: list[str] | None = None,
    cwd: Path | None = None,
    skip_names: set[str] | None = None,
) -> tuple[str, list[dict]]:
    """Body block for skills triggered by the task text (SI-189, SI-212).

    Each matched skill's body is injected once, capped at ``skill_bytes``; a
    skill without triggers contributes nothing. A manual-only skill is excluded
    from trigger matching but still loads when named as ``/skill-name``.
    """
    if cap <= 0:
        return "", []
    entries = triggered_skill_entries(profile_dir, home, linked_skills, cwd)
    matches = explicit_skill_entries(
        profile_dir, home, message_text, linked_skills, cwd
    )
    seen = {match["skill"] for match in matches}
    for match in match_keyword_triggers(entries, message_text):
        if match["skill"] not in seen:
            matches.append(match)
            seen.add(match["skill"])
    if skip_names:
        matches = [match for match in matches if match["skill"] not in skip_names]
    if not matches:
        return "", []
    parts: list[str] = [SKILL_TRIGGER_HEADING]
    results: list[dict] = []
    for match in matches:
        arguments = str(match.get("arguments") or "")
        if not arguments:
            arguments = _skill_slash_arguments(message_text, match["skill"])
        body, size, truncated, context_bytes = _skill_body_load(
            match["path"], cap, arguments
        )
        resource_block, resources, resources_truncated = _skill_resources_block(
            match["path"]
        )
        try:
            display = Path(match["path"]).relative_to(home)
        except ValueError:
            display = Path(match["path"])
        parts.append(
            f"\n## `{match['skill']}` (trigger: {match['trigger_kind']}"
            f" `{match['trigger']}`)\n"
            f"Path: `{display}`\n\n{body}{resource_block}\n"
        )
        item = {
            "skill": match["skill"],
            "trigger": match["trigger"],
            "trigger_kind": match["trigger_kind"],
            "matched": match["matched"],
            "path": str(match["path"]),
            "bytes": size,
            "cap": cap,
            "truncated": truncated,
            "source": str(match.get("source") or "model"),
        }
        if context_bytes:
            item["context_bytes"] = context_bytes
        if resources or resources_truncated:
            item["resources"] = resources
            if resources_truncated:
                item["resources_truncated"] = True
        results.append(item)
    return "".join(parts), results


def _skills_index_block(
    profile_dir: Path,
    home: Path,
    cap: int,
    linked_skills: list[str] | None = None,
    cwd: Path | None = None,
) -> tuple[str, int]:
    """One index line per profile, project and linked shared skill.

    Profile skills come from ``.github/skills/<name>/SKILL.md`` (SI-090/SI-109);
    project skills come from ``<cwd>/.github/skills/<name>/SKILL.md`` when the
    run has a project checkout; a linked shared skill is resolved by name under
    ``shared/skills/<category>/<name>/SKILL.md``. This is the layout the CLI
    loads through the profile ``--add-dir``, so the index and the skill files
    cannot drift apart. A skill with ``metadata.superseded_by`` is hidden
    (SI-151). A missing or empty skills dir, no linked skill, or a zero cap
    yields ``("", 0)`` so the prompt gains no heading and no bytes.
    """
    if cap <= 0:
        return "", 0
    skills_dir = profile_dir.joinpath(*SKILLS_DIR_PARTS)
    files: list[Path] = []
    seen_names: set[str] = set()
    if skills_dir.is_dir():
        try:
            files = [
                path
                for path in sorted(
                    (path for path in skills_dir.glob(f"*/{SKILL_FILE_NAME}") if path.is_file()),
                    key=lambda path: path.parent.name,
                )
            ]
        except OSError:
            files = []
    for path in files:
        seen_names.add(path.parent.name)
    project_dir = Path(cwd).joinpath(*SKILLS_DIR_PARTS) if cwd is not None else None
    if project_dir is not None and project_dir != skills_dir and project_dir.is_dir():
        try:
            project_files = sorted(
                (path for path in project_dir.glob(f"*/{SKILL_FILE_NAME}") if path.is_file()),
                key=lambda path: path.parent.name,
            )
        except OSError:
            project_files = []
        for path in project_files:
            name = path.parent.name
            if name in seen_names:
                continue
            files.append(path)
            seen_names.add(name)
    shared_dir = home.joinpath(*SHARED_SKILLS_DIR_PARTS)
    if linked_skills and shared_dir.is_dir():
        for name in linked_skills:
            if not name or name in seen_names:
                continue
            try:
                matches = sorted(
                    path
                    for path in shared_dir.glob(f"*/{name}/{SKILL_FILE_NAME}")
                    if path.is_file()
                )
            except OSError:
                matches = []
            if not matches:
                continue
            files.append(matches[0])
            seen_names.add(name)
    # SI-151: a skill with metadata.superseded_by is retired from the index
    # but remains loadable by name, where the loader warns once. SI-212: a
    # manual-only skill (disable-model-invocation: true) is hidden from the
    # index but still loads on an explicit /skill-name.
    active: list[Path] = []
    for path in files:
        if skill_superseded_by(path) or skill_model_invocation_disabled(path):
            continue
        active.append(path)
    files = active
    if not files:
        return "", 0
    try:
        entries = [(path, path.stat().st_atime_ns) for path in files]
    except OSError:
        return "", 0
    # SI-153: keep the skills a run read most recently when the cap cuts the
    # list. Stat before any head read, and break ties by directory name as
    # before, so an unread tree keeps the SI-109 alphabetical order.
    entries.sort(key=lambda item: (-item[1], item[0].parent.name))
    files = [path for path, _ in entries]
    heading = (
        "\n# Agent skills (index)\n"
        "Load a triggered skill with the `skill` tool (it injects the SKILL.md body);"
        " never read a skill file before its trigger applies.\n\n"
    )
    lines: list[str] = []
    for path in files:
        try:
            display = path.relative_to(home)
        except ValueError:
            display = path
        raw_description = _skill_description(path)
        description = raw_description[:SKILL_DESCRIPTION_CHARS].strip()
        if len(raw_description) > SKILL_DESCRIPTION_CHARS:
            description = description.rstrip(" ,.;") + "…"
        suffix = f" — {description}" if description else ""
        lines.append(
            f"- `{path.parent.name}`{suffix}"
            f" (loaded via the `skill` tool; if not loaded, read `{display}`)"
        )
    kept: list[str] = []
    truncated = 0
    used = len(heading.encode("utf-8"))
    for line in lines:
        cost = len(line.encode("utf-8")) + 1
        if kept and used + cost > cap:
            truncated = len(lines) - len(kept)
            break
        kept.append(line)
        used += cost
    marker = ""
    if truncated:
        if skills_dir.is_dir():
            anchor = skills_dir
        elif project_dir is not None and project_dir.is_dir():
            anchor = project_dir
        else:
            anchor = shared_dir
        marker = f"\n[skills index truncated: {truncated} more in {anchor}]"
    block = heading + "\n".join(kept) + marker + "\n"
    return block, len(kept)


# SI-092: a coding run knows the project path but usually not its structure.
# The prompt carries a capped symbol outline (paths plus top-level defs, never
# bodies) so the run does not spend tool calls rediscovering the layout. The
# checkout changes between runs, so the block lives in the volatile tail.
DEFAULT_REPO_MAP_BYTES = 0
REPO_MAP_MAX_FILES = 600
REPO_MAP_SYMBOLS_PER_FILE = 40
REPO_MAP_FILE_READ_BYTES = 131072
REPO_MAP_SYMBOL_CHARS = 160
REPO_MAP_SKIP_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".tox",
        "node_modules",
        "bower_components",
        "vendor",
        "site-packages",
        ".venv",
        "venv",
        "env",
        "dist",
        "build",
        "target",
        ".next",
        ".nuxt",
        ".idea",
        ".vscode",
    }
)
# Roles that edit source. Matched against the configured role string.
CODING_ROLES = frozenset(
    {
        "software engineer",
        "ui/design engineer",
        "org infrastructure engineer",
        "general-purpose contributor",
    }
)

_SOURCE_KINDS = {
    ".py": "python",
    ".pyi": "python",
    ".ts": "js",
    ".tsx": "js",
    ".js": "js",
    ".jsx": "js",
    ".mjs": "js",
    ".cjs": "js",
    ".go": "go",
    ".rs": "rust",
    ".rb": "ruby",
    ".java": "java",
    ".kt": "java",
    ".c": "c",
    ".h": "c",
    ".cc": "c",
    ".cpp": "c",
    ".hpp": "c",
    ".cs": "c",
    ".php": "php",
    ".swift": "c",
    ".sh": "shell",
    ".bash": "shell",
}

_SYMBOL_PATTERNS = {
    "python": re.compile(r"^(?:async\s+)?(?:def|class)\s+([A-Za-z_]\w*)"),
    "js": re.compile(
        r"^(?:export\s+)?(?:default\s+)?(?:declare\s+)?(?:async\s+)?"
        r"(?:function|class|interface|type|enum)\s+([A-Za-z_$][\w$]*)"
    ),
    "binding": re.compile(r"^(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)"),
    "go": re.compile(r"^(?:func\s+(?:\([^)]*\)\s*)?|type\s+)([A-Za-z_]\w*)"),
    "rust": re.compile(
        r"^(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:unsafe\s+)?"
        r"(?:fn|struct|enum|trait|mod|const|static|type)\s+([A-Za-z_]\w*)"
    ),
    "ruby": re.compile(r"^(?:def\s+(?:self\.)?|class\s+|module\s+)([A-Za-z_]\w*[?!]?)"),
    "java": re.compile(
        r"^(?:(?:public|private|protected|internal|static|final|abstract|open|data)\s+)*"
        r"(?:class|interface|enum|record|object|fun)\s+([A-Za-z_]\w*)"
    ),
    "c": re.compile(r"^(?:typedef\s+)?(?:struct|class|enum|namespace)\s+([A-Za-z_]\w*)"),
    "php": re.compile(
        r"^(?:(?:abstract|final|public|private|protected|static)\s+)*"
        r"(?:class|interface|trait|function)\s+([A-Za-z_]\w*)"
    ),
    "shell": re.compile(r"^(?:function\s+)?([A-Za-z_][\w-]*)\s*\(\)"),
}


def _repo_map_limit(org: Org | None) -> int:
    raw = getattr(org, "prompt", None) or {}
    value = (
        raw.get("repo_map_bytes", DEFAULT_REPO_MAP_BYTES)
        if hasattr(raw, "get")
        else DEFAULT_REPO_MAP_BYTES
    )
    try:
        limit = int(value)
    except (TypeError, ValueError):
        return DEFAULT_REPO_MAP_BYTES
    return max(0, limit)
