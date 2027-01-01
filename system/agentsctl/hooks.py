"""Configured lifecycle hooks (SI-016).

``system/config/org.json`` may declare a top-level ``hooks`` object mapping a
lifecycle event to one or more shell commands::

    "hooks": {
      "message.start": ["/usr/local/bin/notify-start"],
      "tool.pre": ["/usr/local/bin/audit-tool-start"],
      "tool.post": ["/usr/local/bin/audit-tool"],
      "tool.fail": ["/usr/local/bin/audit-tool-failure"],
      "compact.pre": ["/usr/local/bin/handoff"],
      "compact.post": ["/usr/local/bin/audit-compaction"],
      "result.pre": ["/usr/local/bin/result-guard"],
      "run.end": ["/usr/local/bin/report-run"]
    }

Each command receives one JSON event object on stdin and runs with the org root
as cwd. stdout/stderr are captured into the run trace, never into the agent
prompt. A hook is killed after ``HOOK_TIMEOUT_SECONDS`` (5s) by default; an
object entry may set its own ``timeout`` in seconds (1-600), used for that
process and recorded as the effective timeout on the result and trace. A
timeout, non-zero exit or spawn failure is recorded but never aborts the run.

One opt-in exception (SI-101): with ``hooks.message_start_context`` enabled, the
exit-0 stdout of ``message.start`` hooks is appended to the *tail* of that run's
prompt, after the stable prefix, so run-start facts cost no model turn. The
feature is off by default; the block is capped at
``MESSAGE_START_CONTEXT_DEFAULT_BYTES`` (600) unless ``max_bytes`` says
otherwise, control characters are stripped, and the trace records only whether
it was injected, its byte count and a digest. A non-zero exit, timeout or spawn
failure contributes nothing and the run proceeds without context.

An exit-0 ``message.start`` hook may also block the run before it starts
(SI-218) by printing a JSON object to stdout::

    {"decision": "block", "reason": "the task is malformed"}

The runner stops the message before prompt build or spawn, marks it cancelled
with that reason and records an audit ``run.message_start_blocked`` row. An
empty stdout, a non-block decision or a failed hook leaves the run unchanged.

One more opt-in exception (SI-169): with ``hooks.tool_post_context`` enabled,
an exit-0 ``tool.post`` hook may print a JSON object with
``{"additionalContext": "..."}`` (or Claude Code's ``hookSpecificOutput``
shape) and the sanitised, capped text is handed to the agent once, next to that
tool result. It is off by default, capped at
``TOOL_POST_CONTEXT_DEFAULT_BYTES`` (600) unless ``max_bytes`` says otherwise,
and the trace records only bytes, digest and truncation - never the text. A
non-zero exit, timeout, spawn failure or unparsable output contributes nothing.

The same opt-in exception for failed calls (SI-188): with
``hooks.tool_fail_context`` enabled, an exit-0 ``tool.fail`` hook may print a
JSON object with ``{"additionalContext": "..."}`` (or Claude Code's
``hookSpecificOutput`` shape with ``PostToolUseFailure``) and the sanitised,
capped text is handed to the agent once next to the failed tool result. It is off
by default, capped at ``TOOL_FAIL_CONTEXT_DEFAULT_BYTES`` (600) unless
``max_bytes`` says otherwise, and the trace records only bytes, digest and
truncation - never the text. A non-zero exit, timeout, spawn failure or
unparsable output contributes nothing.

``tool.fail`` (SI-094) fires once per *failed* tool call, after its
``tool.post``. Its payload carries ``tool``, ``error_class``, ``attempt`` (the
1-based ordinal of that tool's failures in the run) and ``error_digest`` (a
SHA-256 prefix of the error message; the message itself never leaves the run).
The class is one of the fixed run taxonomy in ``metrics.ERROR_CLASSES`` when a
pattern fits, else one of ``denied``/``timeout``/``exit_code``/``is_error``.

An exit-0 ``result.pre`` hook (SI-200) fires before the run's result is
finalized. It may print a JSON object to stdout::

    {"continue": true, "reason": "add the missing verify command"}

The runner turns the first such decision into exactly one bounded repair turn
of the same run with the reason injected, then fires ``result.pre`` again. Any
later ``continue`` decision is ignored and recorded (hard cap of one
continuation per run). An exit-0 hook with no decision, a non-zero exit, a
timeout or unparsable output leaves the result unchanged. A ``continue`` from
an async hook is never acted on, like the other hook decisions.

``compact.pre`` (SI-097) fires once, immediately before replayed history is
compacted (SI-037), and only when at least one tool payload will actually be
stubbed. The payload carries ``agent``, ``message_id``, ``root_id``,
``keep_turns``, ``turns``, ``turns_compacted``, ``handoff_path`` and
``handoff`` (the composed goal/decisions/next step/files-touched text). A hook
that prints non-empty stdout on exit 0 replaces that text; the supervisor
still writes the file and re-injects it on the next prompt build.

``compact.post`` (SI-219) fires once immediately after replayed history is
compacted (SI-037), and only when at least one tool payload was actually
stubbed. The payload carries ``agent``, ``message_id``, ``root_id``,
``keep_turns``, ``turns``, ``turns_compacted``, ``before_bytes`` and
``after_bytes`` (tool-result bytes before and after compaction). Its stdout is
never interpreted and never alters the prompt; the hook's trace line and audit
row carry those compaction counters. With no ``compact.post`` hook configured
nothing runs, so the prompt and trace bytes stay unchanged.

A ``tool.pre`` hook may also deny a call (SI-085) by printing exactly one JSON
object to stdout and exiting 0::

    {"deny": true, "rule": "deny_force_push", "reason": "force-push is forbidden"}

The runner turns that into a ``tool.denied`` trace event and hands ``reason``
back to the agent as the tool error, so the model learns why the call was
blocked. ``rule`` is optional and carried as-is for the metrics grouping
(SI-099).

An exit-0 ``tool.pre`` hook may also return a capped-route decision (SI-186)
with no truthy ``deny``::

    {"deny": false, "rule": "guard_routed", "routed": true,
     "route": "capped", "verb": "sed -n", "cap": 4000}

The call is allowed to run and the runner records a ``guard.routed`` event
(rule ``guard_routed``) in the trace and events table; metrics groups it
separately from denials.

An exit-0 ``tool.pre`` hook may also rewrite a call's arguments (SI-192) by
returning ``updatedInput``, either in Claude Code's nested shape or top-level::

    {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                             "updatedInput": {"command": "sed -n '1,40p' f"}}}

A truthy ``deny`` from any hook still wins and no rewrite runs; a malformed or
non-object ``updatedInput`` is ignored fail-open, so the call keeps its original
arguments. A rewrite records only the rule, the byte size and a digest of the
new arguments in a ``guard.rewritten`` trace event - never the arguments
themselves.

By default only an exit-0 hook can deny; a timeout, spawn failure, non-zero exit
or unparsable stdout is an error and never blocks a tool call (a crashed guard
must not silently stop the org). A hook entry may opt into fail-closed with
``on_failure: "block"`` (SI-165), either as ``{"command": "...",
"on_failure": "block"}`` or a single such object::

    "hooks": {
      "tool.pre": [
        "python3 system/hooks/tool-spend.py",
        {"command": "python3 system/hooks/guard-tool.py", "on_failure": "block"}
      ]
    }

With ``on_failure: "block"`` a crash, timeout or unparsable stdout denies the
call with a reason naming the hook error; plain string entries stay fail-open.

A ``tool.*`` hook entry can be filtered (SI-170) with either or both::

    "hooks": {
      "tool.pre": [
        {"command": "python3 system/hooks/guard-tool.py",
         "match": ["bash", "edit*"],
         "if": "git\\s+push"},
        "python3 system/hooks/tool-spend.py"
      ]
    }

``match`` is a tool-name pattern or list of patterns: ``fnmatch`` globs matched
case-insensitively against the event's ``tool`` (``*`` matches all). ``if`` is a
regular expression (case-insensitive) or list of expressions searched in the tool
``arguments`` serialised as JSON; for a string argument the string itself is
searched. Both filters must match when present. A plain string hook entry has no
filter and spawns on every event. A non-matching hook is skipped completely: it
is not spawned and leaves no trace or audit row.

A hook entry can run asynchronously (SI-193)::

    "hooks": {
      "tool.pre": [
        {"command": "python3 system/hooks/audit-tool.py", "async": true}
      ]
    }

The process starts in the background and ``fire()`` returns without waiting for
it. Its completion, exit code and duration are written to the trace and audit
row once it finishes. Stdout from an async hook is never interpreted: a
``deny``, ``routed`` or ``additionalContext`` decision is ignored, so it cannot
block, route or feed context back into the run. ``on_failure: "block"`` is
rejected at config load with ``async: true``, because a failure that cannot
block is meaningless.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import signal
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from . import db, trace as trace_store

HOOK_EVENTS = (
    "message.start",
    "tool.pre",
    "tool.post",
    "tool.fail",
    "compact.pre",
    "compact.post",
    "result.pre",
    "run.end",
    "session.skill_load_fail",
)
HOOK_TIMEOUT_SECONDS = 5.0
HOOK_TIMEOUT_MIN_SECONDS = 1.0
HOOK_TIMEOUT_MAX_SECONDS = 600.0
OUTPUT_LIMIT = 2000
HOOK_ON_FAILURE_ALLOW = "allow"
HOOK_ON_FAILURE_BLOCK = "block"
HOOK_ON_FAILURE_VALUES = (HOOK_ON_FAILURE_ALLOW, HOOK_ON_FAILURE_BLOCK)
HOOK_FAILURE_REASON_LIMIT = 300
# SI-220/SI-243: where one configured hook came from, recorded on the trace
# line. Project hooks also record their project slug.
HOOK_SOURCE_ORG = "org"
HOOK_SOURCE_AGENT = "agent"
HOOK_SOURCE_PROJECT = "project"
HOOK_SOURCE_VALUES = (HOOK_SOURCE_ORG, HOOK_SOURCE_AGENT, HOOK_SOURCE_PROJECT)

# SI-094: tool-specific error classes, used only when the run-level taxonomy in
# ``metrics.classify_error`` does not match the tool error message.
TOOL_FAIL_CLASSES = ("denied", "timeout", "exit_code", "is_error")
ERROR_DIGEST_CHARS = 12
ERROR_MESSAGE_LIMIT = 4000

# SI-091: optional post-edit lint feedback. ``hooks.post_edit_lint`` is not a
# lifecycle event; it configures one fast linter invoked after a write/edit tool
# call on a source file. Absent by default, so today's prompt bytes are unchanged.
POST_EDIT_LINT_KEY = "post_edit_lint"

# SI-101: opt-in prompt-tail context from ``message.start`` hook stdout. Off
# unless configured; the cap can never exceed OUTPUT_LIMIT, so the text that
# reaches the prompt is always still present in the hook's trace line.
MESSAGE_START_CONTEXT_KEY = "message_start_context"
MESSAGE_START_CONTEXT_DEFAULT_BYTES = 600
MESSAGE_START_CONTEXT_MAX_BYTES = OUTPUT_LIMIT
MESSAGE_START_CONTEXT_HEADING = "\n# Run-start context\n"
MESSAGE_START_CONTEXT_MARKER = "\n[truncated]"

# SI-169: opt-in, capped additionalContext from exit-0 ``tool.post`` hook
# JSON output. Off unless configured; the trace keeps bytes/digest only.
TOOL_POST_CONTEXT_KEY = "tool_post_context"
TOOL_POST_CONTEXT_DEFAULT_BYTES = 600
TOOL_POST_CONTEXT_MAX_BYTES = OUTPUT_LIMIT
TOOL_POST_CONTEXT_MARKER = "\n[truncated]"

# SI-188: opt-in, capped additionalContext from exit-0 ``tool.fail`` hook
# JSON output. Off unless configured; the trace keeps bytes/digest only.
TOOL_FAIL_CONTEXT_KEY = "tool_fail_context"
TOOL_FAIL_CONTEXT_DEFAULT_BYTES = 600
TOOL_FAIL_CONTEXT_MAX_BYTES = OUTPUT_LIMIT
TOOL_FAIL_CONTEXT_MARKER = "\n[truncated]"
POST_EDIT_LINT_MAX_LINES = 20
POST_EDIT_LINT_DEFAULT_TIMEOUT = 5.0
FEEDBACK_TOTAL_LIMIT = 4000
FEEDBACK_LINE_LIMIT = 400

EDIT_TOOL_NAMES = frozenset(
    {
        "edit",
        "write",
        "create",
        "apply_patch",
        "edit_file",
        "write_file",
        "str_replace",
        "multi_edit",
        "str_replace_editor",
    }
)
SOURCE_SUFFIXES = frozenset(
    {
        ".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".go", ".rs",
        ".rb", ".java", ".kt", ".c", ".h", ".cc", ".cpp", ".hpp", ".cs",
        ".php", ".swift", ".sh", ".bash", ".sql", ".css", ".scss", ".html",
        ".vue", ".svelte",
    }
)
SKIP_PATH_PARTS = frozenset(
    {
        ".git", "node_modules", "__pycache__", ".venv", "venv", "runtime",
        ".worktrees", "worktrees", "dist", "build", "vendor",
    }
)
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


class Hook(str):
    """One configured hook command, its filters and failure policy (SI-165/170).

    Subclasses ``str`` so existing code and configs that treat a hook as its
    command string keep working. ``on_failure`` defaults to fail-open.
    ``match`` is a tuple of tool-name globs and ``if_patterns`` a tuple of
    compiled argument regexes; ``None`` means unfiltered. ``timeout`` is the
    per-hook process timeout in seconds (SI-217, default 5). ``source`` is
    ``"org"`` for shared org hooks, ``"agent"`` for agent-scoped hooks
    merged into one agent's runs (SI-220) or ``"project"`` for project-scoped
    hooks (SI-243), so the trace names where it came from. Project hooks also
    carry their ``project`` slug.
    """

    on_failure: str
    match: tuple[str, ...] | None
    if_patterns: tuple[re.Pattern[str], ...] | None
    async_mode: bool
    timeout: float
    timeout_explicit: bool
    source: str
    project: str | None

    def __new__(
        cls,
        command: str,
        on_failure: str = HOOK_ON_FAILURE_ALLOW,
        *,
        match: tuple[str, ...] | None = None,
        if_patterns: tuple[re.Pattern[str], ...] | None = None,
        async_mode: bool = False,
        timeout: float | None = None,
        source: str = HOOK_SOURCE_ORG,
        project: str | None = None,
    ) -> "Hook":
        if on_failure not in HOOK_ON_FAILURE_VALUES:
            raise ValueError("'on_failure' must be \"allow\" or \"block\"")
        if source not in HOOK_SOURCE_VALUES:
            raise ValueError(
                "'source' must be \"org\", \"agent\" or \"project\""
            )
        if source == HOOK_SOURCE_PROJECT and (
            not isinstance(project, str) or not project.strip()
        ):
            raise ValueError("'project' is required for project hooks")
        if not isinstance(async_mode, bool):
            raise ValueError("'async' must be true or false")
        if async_mode and on_failure == HOOK_ON_FAILURE_BLOCK:
            raise ValueError("'on_failure' \"block\" cannot be used with \"async\": true")
        hook = super().__new__(cls, command)
        hook.on_failure = on_failure
        hook.match = match
        hook.if_patterns = if_patterns
        hook.async_mode = async_mode
        hook.timeout_explicit = timeout is not None
        hook.timeout = (
            HOOK_TIMEOUT_SECONDS if timeout is None else _validate_hook_timeout(timeout)
        )
        hook.source = source
        hook.project = project.strip() if isinstance(project, str) else None
        return hook


def _validate_hook_timeout(value) -> float:
    """Per-hook timeout seconds: a finite number between 1 and 600 (SI-217)."""
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not HOOK_TIMEOUT_MIN_SECONDS <= float(value) <= HOOK_TIMEOUT_MAX_SECONDS
    ):
        raise ValueError("'timeout' must be a number of seconds between 1 and 600")
    return float(value)


def _parse_hook_filter(raw: dict, key: str) -> tuple[str, ...] | None:
    if key not in raw:
        return None
    value = raw[key]
    items = [value] if isinstance(value, str) else value
    if not isinstance(items, list) or not items:
        raise ValueError(f"'{key}' must be a string or a non-empty list of strings")
    patterns: list[str] = []
    for item in items:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"'{key}' must contain non-empty strings")
        patterns.append(item.strip())
    return tuple(patterns)


def _parse_hook_if(raw: dict) -> tuple[re.Pattern[str], ...] | None:
    patterns = _parse_hook_filter(raw, "if")
    if patterns is None:
        return None
    compiled: list[re.Pattern[str]] = []
    for pattern in patterns:
        try:
            compiled.append(re.compile(pattern, re.IGNORECASE))
        except re.error as exc:
            raise ValueError(f"invalid 'if' regex {pattern!r}: {exc}") from exc
    return tuple(compiled)


def _parse_hook_entry(
    raw, *, source: str = HOOK_SOURCE_ORG, project: str | None = None
) -> Hook:
    if isinstance(raw, Hook):
        return raw
    if isinstance(raw, str):
        return Hook(raw, source=source, project=project)
    if isinstance(raw, dict):
        unknown = sorted(set(raw) - {"command", "on_failure", "match", "if", "async", "timeout"})
        if unknown:
            raise ValueError(f"unknown hook key(s): {', '.join(unknown)}")
        command = raw.get("command")
        if not isinstance(command, str) or not command.strip():
            raise ValueError("hook needs a non-empty string 'command'")
        on_failure = raw.get("on_failure", HOOK_ON_FAILURE_ALLOW)
        if not isinstance(on_failure, str) or on_failure not in HOOK_ON_FAILURE_VALUES:
            raise ValueError("'on_failure' must be \"allow\" or \"block\"")
        async_mode = raw.get("async", False)
        if not isinstance(async_mode, bool):
            raise ValueError("'async' must be true or false")
        if async_mode and on_failure == HOOK_ON_FAILURE_BLOCK:
            raise ValueError("'on_failure' \"block\" cannot be used with \"async\": true")
        timeout = _validate_hook_timeout(raw["timeout"]) if "timeout" in raw else None
        return Hook(
            command.strip(),
            on_failure,
            match=_parse_hook_filter(raw, "match"),
            if_patterns=_parse_hook_if(raw),
            async_mode=async_mode,
            timeout=timeout,
            source=source,
            project=project,
        )
    raise ValueError("must be a command string or an object with 'command'")


def parse_hook_commands(
    raw, *, source: str = HOOK_SOURCE_ORG, project: str | None = None
) -> list[Hook]:
    """Parse one event's hook value: string, object or list of either."""
    if raw is None:
        return []
    if isinstance(raw, list):
        return [_parse_hook_entry(item, source=source, project=project) for item in raw]
    return [_parse_hook_entry(raw, source=source, project=project)]


def merge_hooks(
    org_hooks: dict[str, list] | None,
    agent_hooks: dict[str, list] | None = None,
    project_hooks: dict[str, list] | None = None,
    project: str | None = None,
) -> dict[str, list[Hook]]:
    """Org hooks plus one agent's and one project's hooks, per event (SI-220/243).

    Hook objects keep their own ``source`` and project; plain command strings
    are tagged with the block they came from. Org hooks always run first, then
    agent hooks, then project hooks; both scoped blocks are additive and
    cannot remove org hooks. No scoped hooks returns the org block unchanged,
    so runs without them behave exactly as before.
    """
    merged: dict[str, list[Hook]] = {}
    blocks = (
        (HOOK_SOURCE_ORG, org_hooks, None),
        (HOOK_SOURCE_AGENT, agent_hooks, None),
        (HOOK_SOURCE_PROJECT, project_hooks, project),
    )
    for source, block, slug in blocks:
        for name, commands in (block or {}).items():
            if name not in HOOK_EVENTS or not commands:
                continue
            parsed = parse_hook_commands(commands, source=source, project=slug)
            if parsed:
                merged.setdefault(name, []).extend(parsed)
    return merged


@dataclass(frozen=True)
class PostEditLint:
    """One fast linter run after a write/edit on a source file."""

    command: str
    max_lines: int = POST_EDIT_LINT_MAX_LINES
    timeout: float = POST_EDIT_LINT_DEFAULT_TIMEOUT


def parse_post_edit_lint(raw) -> "PostEditLint | None":
    """Parse ``hooks.post_edit_lint``. ``None``/empty means disabled.

    Raises ``ValueError`` with a short reason on a bad shape; the caller turns
    that into a ``ConfigError`` naming the config path.
    """
    if raw in (None, "", {}):
        return None
    if isinstance(raw, str):
        command, max_lines, timeout = raw.strip(), POST_EDIT_LINT_MAX_LINES, POST_EDIT_LINT_DEFAULT_TIMEOUT
    elif isinstance(raw, dict):
        command = raw.get("command")
        max_lines = raw.get("max_lines", POST_EDIT_LINT_MAX_LINES)
        timeout = raw.get("timeout", POST_EDIT_LINT_DEFAULT_TIMEOUT)
    else:
        raise ValueError("must be a command string or an object")
    if not isinstance(command, str) or not command.strip():
        raise ValueError("needs a non-empty 'command'")
    if not isinstance(max_lines, int) or isinstance(max_lines, bool) or not 1 <= max_lines <= 200:
        raise ValueError("'max_lines' must be an integer between 1 and 200")
    if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or not 0 < float(timeout) <= 60:
        raise ValueError("'timeout' must be a number of seconds between 0 and 60")
    return PostEditLint(command=command.strip(), max_lines=max_lines, timeout=float(timeout))


@dataclass(frozen=True)
class MessageStartContext:
    """Opt-in prompt-tail context from exit-0 ``message.start`` hook stdout."""

    max_bytes: int = MESSAGE_START_CONTEXT_DEFAULT_BYTES


def parse_message_start_context(raw) -> "MessageStartContext | None":
    """Parse ``hooks.message_start_context``. Absent or false means disabled.

    Accepts ``true`` (default 600-byte cap) or ``{"enabled": bool,
    "max_bytes": int}``. Raises ``ValueError`` with a short reason on a bad
    shape; the caller turns that into a ``ConfigError`` naming the config path.
    """
    if raw is None or raw is False or raw == "" or raw == {}:
        return None
    if raw is True:
        return MessageStartContext()
    if not isinstance(raw, dict):
        raise ValueError("must be true or an object")
    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ValueError("'enabled' must be true or false")
    if not enabled:
        return None
    max_bytes = raw.get("max_bytes", MESSAGE_START_CONTEXT_DEFAULT_BYTES)
    if (
        not isinstance(max_bytes, int)
        or isinstance(max_bytes, bool)
        or not 1 <= max_bytes <= MESSAGE_START_CONTEXT_MAX_BYTES
    ):
        raise ValueError(
            f"'max_bytes' must be an integer between 1 and {MESSAGE_START_CONTEXT_MAX_BYTES}"
        )
    return MessageStartContext(max_bytes=max_bytes)


def message_start_context_tail(results, config: MessageStartContext | None) -> tuple[str, dict]:
    """Capped prompt-tail block from exit-0 ``message.start`` hook output (SI-101).

    Returns ``(tail, meta)``. ``tail`` is empty when disabled, when no hook ran,
    or when nothing printable was printed; only exit-0 (``status == "ok"``)
    results contribute. ``meta`` carries injection flag, byte count, digest and
    the hook's failure count for the trace - never the text itself.
    """
    meta: dict = {"message_start_context": 0, "message_start_context_bytes": 0}
    if config is None:
        return "", meta
    parts: list[str] = []
    failed = 0
    ok = 0
    for result in results or []:
        if not isinstance(result, dict) or result.get("async"):
            continue
        if result.get("status") != "ok":
            failed += 1
            continue
        ok += 1
        text = _context_text(result.get("stdout"))
        if text:
            parts.append(text)
    meta["message_start_context_hooks"] = ok
    meta["message_start_context_errors"] = failed
    body = "\n".join(parts)
    if not body:
        return "", meta
    block = f"{MESSAGE_START_CONTEXT_HEADING}{body}\n"
    data = block.encode("utf-8")
    if len(data) > config.max_bytes:
        meta["message_start_context_truncated"] = 1
        marker = MESSAGE_START_CONTEXT_MARKER.encode("utf-8")
        if config.max_bytes > len(marker):
            data = data[: config.max_bytes - len(marker)]
            block = data.decode("utf-8", "ignore") + MESSAGE_START_CONTEXT_MARKER
        else:
            block = data[: config.max_bytes].decode("utf-8", "ignore")
    meta["message_start_context"] = 1
    meta["message_start_context_bytes"] = len(block.encode("utf-8"))
    meta["message_start_context_digest"] = (
        "sha256:" + hashlib.sha256(block.encode("utf-8")).hexdigest()[:16]
    )
    return block, meta


def _context_text(stdout) -> str:
    """Printable single-block text: ANSI and control bytes stripped."""
    value = _ANSI_RE.sub("", str(stdout or ""))
    value = _CONTROL_RE.sub("", value)
    return "\n".join(line.rstrip() for line in value.strip().splitlines() if line.strip())


@dataclass(frozen=True)
class ToolPostContext:
    """Opt-in context from exit-0 ``tool.post`` hook output."""

    max_bytes: int = TOOL_POST_CONTEXT_DEFAULT_BYTES


def _parse_tool_context(raw, cls, *, default_bytes: int, max_bytes_cap: int):
    if raw is None or raw is False or raw == "" or raw == {}:
        return None
    if raw is True:
        return cls()
    if not isinstance(raw, dict):
        raise ValueError("must be true or an object")
    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ValueError("'enabled' must be true or false")
    if not enabled:
        return None
    max_bytes = raw.get("max_bytes", default_bytes)
    if (
        not isinstance(max_bytes, int)
        or isinstance(max_bytes, bool)
        or not 1 <= max_bytes <= max_bytes_cap
    ):
        raise ValueError(
            f"'max_bytes' must be an integer between 1 and {max_bytes_cap}"
        )
    return cls(max_bytes=max_bytes)


def parse_tool_post_context(raw) -> "ToolPostContext | None":
    """Parse ``hooks.tool_post_context``. Absent or false means disabled.

    Accepts ``true`` (default 600-byte cap) or ``{"enabled": bool,
    "max_bytes": int}``. Raises ``ValueError`` with a short reason on a bad
    shape; the caller turns that into a ``ConfigError`` naming the config path.
    """
    return _parse_tool_context(
        raw,
        ToolPostContext,
        default_bytes=TOOL_POST_CONTEXT_DEFAULT_BYTES,
        max_bytes_cap=TOOL_POST_CONTEXT_MAX_BYTES,
    )


@dataclass(frozen=True)
class ToolFailContext:
    """Opt-in context from exit-0 ``tool.fail`` hook output (SI-188)."""

    max_bytes: int = TOOL_FAIL_CONTEXT_DEFAULT_BYTES


def parse_tool_fail_context(raw) -> "ToolFailContext | None":
    """Parse ``hooks.tool_fail_context``. Absent or false means disabled."""
    return _parse_tool_context(
        raw,
        ToolFailContext,
        default_bytes=TOOL_FAIL_CONTEXT_DEFAULT_BYTES,
        max_bytes_cap=TOOL_FAIL_CONTEXT_MAX_BYTES,
    )


def _additional_context_value(stdout, event_names=("PostToolUse", "tool.post")) -> str:
    """Extract ``additionalContext`` from one hook's stdout JSON, if any."""
    raw = str(stdout or "").strip()
    if not raw:
        return ""
    data = None
    try:
        data = json.loads(raw)
    except ValueError:
        for line in reversed(raw.splitlines()):
            if not line.strip():
                continue
            try:
                data = json.loads(line)
                break
            except ValueError:
                continue
    if data is None:
        start, end = raw.find("{"), raw.rfind("}")
        if start != -1 and end > start:
            try:
                data = json.loads(raw[start : end + 1])
            except ValueError:
                data = None
    if not isinstance(data, dict):
        return ""
    value = data.get("additionalContext")
    if value is None:
        specific = data.get("hookSpecificOutput")
        if isinstance(specific, dict):
            event_name = specific.get("hookEventName")
            if event_name in (None, "", *event_names):
                value = specific.get("additionalContext")
    if not isinstance(value, str):
        return ""
    return _context_text(value)


def _capped_hook_context(results, config, *, prefix: str, marker: str, event_names) -> tuple[str, dict]:
    meta: dict = {prefix: 0, f"{prefix}_bytes": 0}
    if config is None:
        return "", meta
    parts: list[str] = []
    failed = 0
    ok = 0
    for result in results or []:
        if not isinstance(result, dict) or result.get("async"):
            continue
        if result.get("status") != "ok":
            failed += 1
            continue
        ok += 1
        text = _additional_context_value(result.get("stdout"), event_names)
        if text:
            parts.append(text)
    meta[f"{prefix}_hooks"] = ok
    meta[f"{prefix}_errors"] = failed
    body = "\n".join(parts)
    if not body:
        return "", meta
    data = body.encode("utf-8")
    if len(data) > config.max_bytes:
        meta[f"{prefix}_truncated"] = 1
        marker_bytes = marker.encode("utf-8")
        if config.max_bytes > len(marker_bytes):
            data = data[: config.max_bytes - len(marker_bytes)]
            body = data.decode("utf-8", "ignore") + marker
        else:
            body = data[: config.max_bytes].decode("utf-8", "ignore")
    meta[prefix] = 1
    meta[f"{prefix}_bytes"] = len(body.encode("utf-8"))
    meta[f"{prefix}_digest"] = (
        "sha256:" + hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]
    )
    return body, meta


def tool_post_context(results, config: ToolPostContext | None) -> tuple[str, dict]:
    """Capped context from exit-0 ``tool.post`` hook output (SI-169).

    Returns ``(text, meta)``. ``text`` is empty when disabled, when no hook
    ran, or when no hook printed ``additionalContext``; only exit-0
    (``status == "ok"``) results contribute. ``meta`` carries injection flag,
    byte count, digest, truncation and hook counts for the trace - never the
    text itself.
    """
    return _capped_hook_context(
        results,
        config,
        prefix="tool_post_context",
        marker=TOOL_POST_CONTEXT_MARKER,
        event_names=("PostToolUse", "tool.post"),
    )


def tool_fail_context(results, config: ToolFailContext | None) -> tuple[str, dict]:
    """Capped context from exit-0 ``tool.fail`` hook output (SI-188).

    Same contract as ``tool_post_context`` but for failed tool calls; accepts
    ``PostToolUseFailure`` in Claude Code's ``hookSpecificOutput`` shape.
    """
    return _capped_hook_context(
        results,
        config,
        prefix="tool_fail_context",
        marker=TOOL_FAIL_CONTEXT_MARKER,
        event_names=("PostToolUseFailure", "tool.fail"),
    )


def is_source_path(path) -> bool:
    """Whether ``path`` looks like a tracked source file rather than data/docs."""
    text = str(path or "").strip()
    if not text:
        return False
    parts = Path(text).parts
    if any(part in SKIP_PATH_PARTS for part in parts):
        return False
    return Path(text).suffix.lower() in SOURCE_SUFFIXES


def edit_target(tool: str, arguments=None, *, source_only: bool = True) -> dict | None:
    """The ``{path, operation}`` an edit-like call touches, or None.

    ``source_only`` keeps the SI-091 linter tail (source files only); callers
    that only need the touched path pass ``False`` (SI-098 WIP checkpoints).
    """
    if str(tool or "") not in EDIT_TOOL_NAMES:
        return None
    path = None
    if isinstance(arguments, dict):
        for key in ("file_path", "filePath", "path", "target_file", "filename", "file"):
            value = arguments.get(key)
            if isinstance(value, str) and value.strip():
                path = value.strip()
                break
    if not path or (source_only and not is_source_path(path)):
        return None
    operation = "write" if str(tool) in {"write", "create", "write_file"} else "edit"
    return {"path": path, "operation": operation}


def remember_edit_target(event: dict, tool_names: dict[str, str], pending: dict[str, dict]) -> None:
    """Remember an edit call's target until its completion event arrives."""
    if event.get("type") != "tool.execution_start":
        return
    data = event.get("data")
    if not isinstance(data, dict):
        return
    call_id = data.get("toolCallId") or data.get("tool_call_id")
    if not call_id:
        return
    tool = tool_names.get(str(call_id)) or data.get("toolName") or data.get("name")
    target = edit_target(str(tool or ""), data.get("arguments") or data.get("rawInput"))
    if target is None:
        pending.pop(str(call_id), None)
        return
    pending[str(call_id)] = {"tool": str(tool), **target}


def pop_edit_target(event: dict, pending: dict[str, dict], tool_names: dict[str, str] | None = None) -> dict | None:
    """Pop the target recorded for this completion event, if it was an edit."""
    if event.get("type") != "tool.execution_complete":
        return None
    data = event.get("data")
    if not isinstance(data, dict):
        return None
    call_id = data.get("toolCallId") or data.get("tool_call_id")
    if not call_id:
        return None
    target = pending.pop(str(call_id), None)
    if target is not None:
        return target
    tool = (tool_names or {}).get(str(call_id)) or data.get("toolName") or data.get("name")
    # Some streams omit the start event: fall back to the complete event's data.
    return edit_target(str(tool or ""), data.get("arguments") or data.get("rawInput"))


def tool_failure_class(code: str, message: str, data: dict) -> str:
    """Closed-set class for one failed tool call (SI-111).

    This is the tool-error taxonomy, not the run taxonomy: a failed call can
    recover the run, and its vocabulary names the provider or shell layer. The
    message/exit-code matcher lives in ``metrics.classify_tool_error`` so stored
    completions are reclassified with exactly the same rules.
    """
    from . import metrics_shared  # local: keeps the hooks import used by config light

    return metrics_shared.classify_tool_error(
        str(message or "")[:ERROR_MESSAGE_LIMIT],
        code=code,
        exit_code=metrics_shared.tool_exit_code(data),
    )


def error_digest(message: str) -> str:
    """Stable, PII-free fingerprint of an error message."""
    return hashlib.sha256(str(message or "").encode("utf-8")).hexdigest()[:ERROR_DIGEST_CHARS]


def tool_call_failed(event: dict) -> bool:
    """True when a ``tool.execution_complete`` reports a failed call."""
    if not isinstance(event, dict) or event.get("type") != "tool.execution_complete":
        return False
    data = event.get("data")
    if not isinstance(data, dict):
        data = {}
    return data.get("success") is False or ("success" not in data and bool(data.get("error")))


def tool_fail_payload(
    event: dict,
    tool_names: dict[str, str],
    agent=None,
    attempts: dict[str, int] | None = None,
) -> dict | None:
    """``tool.fail`` payload for a failed completion, or None on success.

    ``attempts`` is a per-run ``{tool: failures}`` counter, so a retry inside
    one run shows up as attempt 2, 3, ... The payload never carries the error
    text, only its class, a digest and its byte length.
    """
    if not tool_call_failed(event):
        return None
    data = event.get("data")
    if not isinstance(data, dict):
        data = {}
    call_id = data.get("toolCallId") or data.get("tool_call_id")
    tool = (tool_names or {}).get(str(call_id)) if call_id else None
    tool = str(tool or data.get("toolName") or data.get("name") or "tool")
    from . import metrics_shared  # local: the tool-error extractor lives with the taxonomy

    code, message = metrics_shared.tool_error(data)
    attempt = 1
    if attempts is not None:
        attempt = int(attempts.get(tool, 0)) + 1
        attempts[tool] = attempt
    return {
        "agent": getattr(agent, "name", None),
        "tool": tool,
        "call_id": str(call_id) if call_id else None,
        "phase": "fail",
        "status": "error",
        "error_class": tool_failure_class(code, message, data),
        "attempt": attempt,
        "error_digest": error_digest(message),
        "error_bytes": len(message.encode("utf-8")),
    }


MEMORY_SEARCH_TOOL = "memory_search"
_MEMORY_SEARCH_LINE_RE = re.compile(r"^\[([^\]]+)\]\s+([^:\n]+):")


def _tool_result_texts(event: dict) -> list[str]:
    """Text blocks from a completed tool result event, never their values."""
    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    result = data.get("result")
    if isinstance(result, dict):
        holder = result
    else:
        holder = data
    content = holder.get("content")
    texts: list[str] = []
    if isinstance(content, str):
        texts.append(content)
    elif isinstance(content, list):
        for part in content:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                texts.append(part["text"])
    return texts


def memory_search_keys(
    event: dict, tool_names: dict[str, str] | None = None, *, limit: int = 50
) -> list[tuple[str, str]]:
    """``(scope, key)`` pairs recalled by a memory_search tool result (SI-249).

    Parses only the ``[scope] key:`` line prefix of the ``memory_search`` text
    output; values, queries and message bodies are never returned.
    """
    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    call_id = data.get("toolCallId") or data.get("tool_call_id")
    tool = (tool_names or {}).get(str(call_id)) if call_id else None
    tool = str(tool or data.get("toolName") or data.get("name") or "")
    if tool != MEMORY_SEARCH_TOOL:
        return []
    pairs: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for text in _tool_result_texts(event):
        for raw in text.splitlines():
            match = _MEMORY_SEARCH_LINE_RE.match(raw.strip())
            if not match:
                continue
            scope = match.group(1).strip() or "shared"
            key = match.group(2).strip()
            if not key or (scope, key) in seen:
                continue
            seen.add((scope, key))
            pairs.append((scope, key))
            if len(pairs) >= limit:
                return pairs
    return pairs


def _sanitize_line(text: str) -> str:
    cleaned = _ANSI_RE.sub("", str(text or ""))
    cleaned = _CONTROL_RE.sub("", cleaned).replace("\t", "    ").rstrip()
    if len(cleaned) > FEEDBACK_LINE_LIMIT:
        cleaned = cleaned[: FEEDBACK_LINE_LIMIT - 3] + "..."
    return cleaned


def lint_feedback(results: list[dict], max_lines: int = POST_EDIT_LINT_MAX_LINES) -> list[str]:
    """Capped, sanitised diagnostic lines from successful lint runs.

    Only exit-0 hooks contribute: a crash, non-zero exit or timeout stays in the
    trace and never reaches the prompt.
    """
    lines: list[str] = []
    total = 0
    truncated = False
    for result in results or []:
        if (result or {}).get("status") != "ok":
            continue
        for raw in str(result.get("stdout") or "").splitlines():
            line = _sanitize_line(raw)
            if not line.strip():
                continue
            if len(lines) >= max_lines or total + len(line) > FEEDBACK_TOTAL_LIMIT:
                truncated = True
                break
            lines.append(line)
            total += len(line) + 1
        if truncated:
            break
    if truncated:
        lines.append(f"... (lint output truncated at {max_lines} lines)")
    return lines


def lint_text(target: dict, lines: list[str]) -> str:
    """The tool-feedback text handed to the agent for one edit."""
    where = target.get("path") or "file"
    tool = target.get("tool") or "edit"
    body = "\n".join(lines)
    return (
        f"Lint feedback after {tool} on {where} "
        f"(not the tool result; the call already completed):\n{body}"
    )


class HookRunner:
    """Best-effort dispatcher for one run's configured hooks."""

    def __init__(
        self,
        hooks: dict[str, list[str]] | None,
        run_trace: trace_store.RunTrace,
        *,
        timeout: float = HOOK_TIMEOUT_SECONDS,
        cwd: str | Path | None = None,
        on_result=None,
        post_edit_lint: PostEditLint | None = None,
        tool_post_context: ToolPostContext | None = None,
        tool_fail_context: ToolFailContext | None = None,
    ) -> None:
        self.hooks: dict[str, list[Hook]] = {}
        for name, commands in (hooks or {}).items():
            if name not in HOOK_EVENTS or not commands:
                continue
            parsed = parse_hook_commands(commands)
            if parsed:
                self.hooks[name] = parsed
        self.run_trace = run_trace
        self.timeout = timeout
        self.cwd = str(cwd) if cwd is not None else None
        self.on_result = on_result
        self.post_edit_lint = post_edit_lint
        self.tool_post_context = tool_post_context
        self.tool_fail_context = tool_fail_context
        self._tool_arguments: dict[str, object] = {}
        self._async_threads: list[threading.Thread] = []
        self._async_lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        return (
            any(self.hooks.values())
            or self.post_edit_lint is not None
            or self.tool_post_context is not None
            or self.tool_fail_context is not None
        )

    def wants(self, event_name: str) -> bool:
        """Whether any hook is configured for ``event_name``.

        Lets the runner skip payload work when a hot-path event is unconfigured.
        """
        return bool(self.hooks.get(event_name))

    def fire(self, event_name: str, payload: dict | None = None) -> list[dict]:
        """Run every matching hook for ``event_name``. Never raises."""
        payload = payload or {}
        self._remember_tool_arguments(payload)
        results: list[dict] = []
        for hook in self.hooks.get(event_name, []):
            if not self._matches(hook, event_name, payload):
                continue
            command = str(hook)
            if getattr(hook, "async_mode", False):
                self._fire_async(event_name, hook, payload)
                continue
            timeout = self._hook_timeout(hook)
            explicit = bool(getattr(hook, "timeout_explicit", False))
            try:
                result = self._run(
                    event_name, hook, payload, timeout=timeout,
                    record_timeout=explicit,
                )
            except Exception as exc:  # defensive: a hook must not break the run
                result = {
                    "event": event_name,
                    "command": command,
                    "status": "error",
                    "exit_code": None,
                    "duration_ms": 0.0,
                    "stdout": "",
                    "stderr": f"hook dispatch failed: {exc}",
                    "ts": db.iso(),
                }
                if explicit:
                    result["timeout"] = float(timeout)
            if getattr(hook, "on_failure", HOOK_ON_FAILURE_ALLOW) == HOOK_ON_FAILURE_BLOCK:
                result["on_failure"] = HOOK_ON_FAILURE_BLOCK
            result["source"] = getattr(hook, "source", HOOK_SOURCE_ORG)
            project_slug = getattr(hook, "project", None)
            if result["source"] == HOOK_SOURCE_PROJECT and project_slug:
                result["project"] = project_slug
            results.append(result)
        if event_name == "tool.post" and self.tool_post_context is not None and results:
            _, meta = tool_post_context(results, self.tool_post_context)
            if meta.get("tool_post_context"):
                for result in results:
                    result.update(meta)
        if event_name == "tool.fail" and self.tool_fail_context is not None and results:
            _, meta = tool_fail_context(results, self.tool_fail_context)
            if meta.get("tool_fail_context"):
                for result in results:
                    result.update(meta)
        for result in results:
            self._record(result)
        return results

    def _remember_tool_arguments(self, payload: dict) -> None:
        if not isinstance(payload, dict) or "arguments" not in payload:
            return
        call_id = payload.get("call_id")
        if not call_id:
            return
        if len(self._tool_arguments) >= 1024:
            self._tool_arguments.clear()
        self._tool_arguments[str(call_id)] = payload["arguments"]

    def _matches(self, hook: Hook, event_name: str, payload: dict) -> bool:
        """Whether a hook's SI-170 tool-name/argument filters match the event."""
        if not event_name.startswith("tool."):
            return True
        match = getattr(hook, "match", None)
        if match is not None:
            tool = payload.get("tool") or payload.get("toolName") or ""
            tool = str(tool).lower()
            if not tool or not any(
                fnmatch.fnmatchcase(tool, pattern.lower()) for pattern in match
            ):
                return False
        if_patterns = getattr(hook, "if_patterns", None)
        if if_patterns is not None:
            arguments = payload.get("arguments")
            if arguments is None:
                call_id = payload.get("call_id")
                if call_id:
                    arguments = self._tool_arguments.get(str(call_id))
            text = _hook_arguments_text(arguments)
            if not any(pattern.search(text) for pattern in if_patterns):
                return False
        return True

    def fire_post_edit_lint(self, payload: dict) -> list[dict]:
        """Run the configured post-edit linter once. Never raises."""
        if self.post_edit_lint is None:
            return []
        try:
            result = self._run(
                "tool.post.lint",
                self.post_edit_lint.command,
                payload or {},
                timeout=self.post_edit_lint.timeout,
            )
        except Exception as exc:  # defensive: a linter must not break the run
            result = {
                "event": "tool.post.lint",
                "command": self.post_edit_lint.command,
                "status": "error",
                "exit_code": None,
                "duration_ms": 0.0,
                "stdout": "",
                "stderr": f"hook dispatch failed: {exc}",
                "ts": db.iso(),
            }
        self._record(result)
        return [result]

    def _hook_timeout(self, hook: Hook) -> float:
        """Per-hook timeout when configured, else the runner default (SI-217)."""
        if getattr(hook, "timeout_explicit", False):
            return hook.timeout
        return self.timeout

    def _fire_async(self, event_name: str, hook: Hook, payload: dict) -> None:
        """Start one async hook in the background; never blocks or raises."""
        command = str(hook)
        timeout = self._hook_timeout(hook)
        explicit = bool(getattr(hook, "timeout_explicit", False))
        source = getattr(hook, "source", HOOK_SOURCE_ORG)
        project_slug = getattr(hook, "project", None)
        try:
            proc, body, started, error = self._spawn(event_name, command, payload)
        except Exception as exc:  # defensive: spawn must not break the run
            error = {
                "event": event_name,
                "command": command,
                "status": "error",
                "exit_code": None,
                "duration_ms": 0.0,
                "stdout": "",
                "stderr": f"hook dispatch failed: {exc}",
                "ts": db.iso(),
            }
            proc = None
        if proc is None:
            error["async"] = True
            error["source"] = source
            if source == HOOK_SOURCE_PROJECT and project_slug:
                error["project"] = project_slug
            if explicit:
                error["timeout"] = float(timeout)
            self._record(error)
            return
        thread = threading.Thread(
            target=self._finish_async,
            args=(
                event_name, command, proc, body, started, payload,
                timeout, explicit, source, project_slug,
            ),
            name=f"hook-{event_name}",
            daemon=True,
        )
        with self._async_lock:
            self._async_threads = [
                active for active in self._async_threads if active.is_alive()
            ]
            self._async_threads.append(thread)
        thread.start()

    def _finish_async(
        self,
        event_name: str,
        command: str,
        proc: subprocess.Popen,
        body: dict,
        started: float,
        extra: dict,
        timeout: float | None = None,
        record_timeout: bool = False,
        source: str = HOOK_SOURCE_ORG,
        project: str | None = None,
    ) -> None:
        try:
            result = self._finish_process(
                event_name, command, proc, body, started, extra,
                timeout=timeout, record_timeout=record_timeout,
            )
            result["async"] = True
            result["source"] = source
            if source == HOOK_SOURCE_PROJECT and project:
                result["project"] = project
            self._record(result)
        except Exception:
            pass

    def wait_async(self, timeout: float | None = None) -> None:
        """Join background async hooks, bounded when ``timeout`` is given."""
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._async_lock:
            threads = list(self._async_threads)
        for thread in threads:
            remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
            thread.join(remaining)

    def _run(
        self,
        event_name: str,
        command: str,
        extra: dict,
        *,
        timeout: float | None = None,
        record_timeout: bool = False,
    ) -> dict:
        effective = self.timeout if timeout is None else timeout
        proc, body, started, error = self._spawn(event_name, command, extra)
        if error is not None:
            if record_timeout and event_name in HOOK_EVENTS:
                error["timeout"] = float(effective)
            return error
        return self._finish_process(
            event_name, command, proc, body, started, extra,
            timeout=effective, record_timeout=record_timeout,
        )

    def _spawn(self, event_name: str, command: str, extra: dict):
        body = {
            "event": event_name,
            "ts": db.iso(),
            "run_id": self.run_trace.run_id,
            "message_id": self.run_trace.message_id,
        }
        body.update({key: value for key, value in extra.items() if key not in body})
        started = time.monotonic()
        try:
            proc = subprocess.Popen(
                command,
                shell=True,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                cwd=self.cwd,
                start_new_session=True,
            )
        except Exception as exc:
            return None, body, started, {
                "event": event_name,
                "command": str(command),
                "status": "error",
                "exit_code": None,
                "duration_ms": round((time.monotonic() - started) * 1000, 1),
                "stdout": "",
                "stderr": f"spawn failed: {exc}",
                "ts": body["ts"],
            }
        return proc, body, started, None

    def _finish_process(
        self,
        event_name: str,
        command: str,
        proc: subprocess.Popen,
        body: dict,
        started: float,
        extra: dict,
        *,
        timeout: float | None = None,
        record_timeout: bool = False,
    ) -> dict:
        stdout = ""
        stderr = ""
        exit_code: int | None = None
        status = "ok"
        effective = self.timeout if timeout is None else timeout
        try:
            stdout, stderr = proc.communicate(
                json.dumps(body, ensure_ascii=False), timeout=effective
            )
        except subprocess.TimeoutExpired:
            status = "timeout"
            stderr = f"hook exceeded {effective:g}s timeout"
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            try:
                stdout, extra_err = proc.communicate(timeout=2)
                if extra_err:
                    stderr = f"{stderr}\n{extra_err}"
            except Exception:
                pass
            exit_code = None
        else:
            exit_code = proc.returncode
            if exit_code not in (0, None):
                status = "error"
        result = {
            "event": event_name,
            "command": str(command),
            "status": status,
            "exit_code": exit_code,
            "duration_ms": round((time.monotonic() - started) * 1000, 1),
            "stdout": _clip(stdout),
            "stderr": _clip(stderr),
            "ts": body["ts"],
        }
        if record_timeout and event_name in HOOK_EVENTS:
            result["timeout"] = float(effective)
        if event_name == "tool.fail":
            # SI-106: the audit row is the durable failed-call ledger; carry the
            # pairing key so it can be unioned with the DB event pairing.
            # SI-111: keep the class too, so it survives the event window.
            for key in ("tool", "call_id", "error_class"):
                value = extra.get(key)
                if value not in (None, ""):
                    result[key] = value
        if event_name == "compact.post":
            # SI-219: carry the compaction counters on the result so the trace
            # line and audit row can join them without touching the prompt.
            for key in (
                "before_bytes", "after_bytes", "turns", "keep_turns",
                "turns_compacted",
            ):
                value = extra.get(key)
                if value is not None:
                    result[key] = value
        return result

    def _record(self, result: dict) -> None:
        try:
            self.run_trace.record_hook(result)
        except Exception:
            pass
        if self.on_result is not None:
            try:
                self.on_result(result)
            except Exception:
                pass


def _hook_arguments_text(arguments) -> str:
    """Text an ``if`` regex searches: the argument string or compact JSON."""
    if arguments is None:
        return ""
    if isinstance(arguments, str):
        return arguments
    try:
        return json.dumps(arguments, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        return str(arguments)


def _hook_failure_reason(result: dict, *, unparsable: bool = False) -> str:
    """Reason for a failed ``on_failure: "block"`` tool.pre hook (SI-165)."""
    status = str(result.get("status") or "error")
    stderr = " ".join(str(result.get("stderr") or "").split())
    exit_code = result.get("exit_code")
    if unparsable:
        shown = " ".join(str(result.get("stdout") or "").split())
        reason = "tool.pre hook returned unparsable stdout"
        if shown:
            reason += f": {shown}"
    elif status == "timeout":
        reason = "tool.pre hook timed out"
        reason += f": {stderr}" if stderr else ""
    elif exit_code is not None:
        reason = f"tool.pre hook failed with exit code {exit_code}"
        reason += f": {stderr}" if stderr else ""
    else:
        reason = "tool.pre hook failed"
        reason += f": {stderr}" if stderr else ""
    if len(reason) > HOOK_FAILURE_REASON_LIMIT:
        reason = reason[: HOOK_FAILURE_REASON_LIMIT - 3] + "..."
    return reason


def parse_denial(result: dict) -> dict | None:
    """The ``{"deny": true, "reason": ...}`` decision a hook returned, or None.

    Only an exit-0 hook can deny unless the entry opted into ``on_failure:
    "block"`` (SI-165): then a crash, timeout or unparsable stdout denies with
    a reason naming the hook error. A plain string hook stays fail-open, so a
    broken guard never silently blocks a call by default.
    """
    result = result or {}
    if result.get("async"):
        # SI-193: decisions from background hooks are never acted on.
        return None
    block = result.get("on_failure") == HOOK_ON_FAILURE_BLOCK
    if result.get("status") != "ok":
        if block:
            return {
                "hook": result.get("command"),
                "reason": _hook_failure_reason(result),
            }
        return None
    raw = str(result.get("stdout") or "").strip()
    if not raw:
        return None
    try:
        data = json.loads(raw.splitlines()[-1])
    except (ValueError, IndexError):
        if block:
            return {
                "hook": result.get("command"),
                "reason": _hook_failure_reason(result, unparsable=True),
            }
        return None
    if not isinstance(data, dict):
        if block:
            return {
                "hook": result.get("command"),
                "reason": _hook_failure_reason(result, unparsable=True),
            }
        return None
    if not data.get("deny"):
        return None
    reason = data.get("reason")
    reason = str(reason).strip() if reason not in (None, "") else "denied by tool.pre hook"
    rule = data.get("rule")
    rule = str(rule).strip() if rule not in (None, "") else ""
    denial = {"hook": result.get("command"), "reason": reason}
    # SI-099: the guard's stable rule id rides along so metrics can group
    # denials without parsing the reason. A hook that emits no rule stays valid.
    if rule:
        denial["rule"] = rule
    # SI-248: a shadowed-program denial also carries the resolved program path
    # for the trace; env values are never included.
    resolved_path = data.get("resolved_path")
    if isinstance(resolved_path, str) and resolved_path.strip():
        denial["resolved_path"] = resolved_path.strip()
    return denial


def parse_route(result: dict) -> dict | None:
    """The capped-route decision a hook returned, or None (SI-186).

    A routed decision is an exit-0 JSON object with ``routed: true`` (or
    ``rule: "guard_routed"``) and no truthy ``deny``. It lets a safe bash read
    run under the SI-171 per-verb cap while the trace and metrics record the
    route instead of turning it into a ``tool.denied``.
    """
    result = result or {}
    if result.get("async"):
        return None
    if result.get("status") != "ok":
        return None
    raw = str(result.get("stdout") or "").strip()
    if not raw:
        return None
    try:
        data = json.loads(raw.splitlines()[-1])
    except (ValueError, IndexError):
        return None
    if not isinstance(data, dict) or data.get("deny"):
        return None
    rule = str(data.get("rule") or "").strip()
    if not data.get("routed") and not data.get("guard_routed") and rule != "guard_routed":
        return None
    route = {
        "hook": result.get("command"),
        "rule": rule or "guard_routed",
        "route": str(data.get("route") or "capped"),
    }
    for key in ("verb", "cap", "reason", "resolved_path"):
        value = data.get(key)
        if value not in (None, ""):
            route[key] = value
    if data.get("warning"):
        route["warning"] = True
    return route


def parse_approved(result: dict) -> dict | None:
    """The one-shot-approval decision a hook returned, or None (SI-245).

    An exit-0 JSON object with ``guard_approved: true`` (or ``approved:
    true``, or ``rule: "guard_approved"``) and no truthy ``deny`` means the
    guard consumed a matching operator approval token and let the retried call
    run. Anything else is not an approval decision.
    """
    result = result or {}
    if result.get("async"):
        return None
    if result.get("status") != "ok":
        return None
    raw = str(result.get("stdout") or "").strip()
    if not raw:
        return None
    try:
        data = json.loads(raw.splitlines()[-1])
    except (ValueError, IndexError):
        return None
    if not isinstance(data, dict) or data.get("deny"):
        return None
    rule = str(data.get("rule") or "").strip()
    if (
        not data.get("approved")
        and not data.get("guard_approved")
        and rule != "guard_approved"
    ):
        return None
    approved = {
        "hook": result.get("command"),
        "rule": rule or "guard_approved",
    }
    for key in ("approval_rule", "message_id", "reason"):
        value = data.get(key)
        if value not in (None, ""):
            approved[key] = value
    return approved


def parse_continue(result: dict) -> dict | None:
    """The ``{"continue": true, "reason": ...}`` decision a hook returned (SI-200).

    Only an exit-0, non-async hook can continue. An empty stdout, a malformed
    payload, a non-object JSON value or ``continue`` false is no decision and
    leaves the result unchanged.
    """
    result = result or {}
    if result.get("async"):
        return None
    if result.get("status") != "ok":
        return None
    raw = str(result.get("stdout") or "").strip()
    if not raw:
        return None
    try:
        data = json.loads(raw.splitlines()[-1])
    except (ValueError, IndexError):
        return None
    if not isinstance(data, dict) or not data.get("continue"):
        return None
    reason = data.get("reason")
    reason = (
        str(reason).strip()
        if reason not in (None, "")
        else "result.pre hook requested another turn"
    )
    decision = {"hook": result.get("command"), "reason": reason}
    rule = data.get("rule")
    rule = str(rule).strip() if rule not in (None, "") else ""
    if rule:
        decision["rule"] = rule
    return decision


def parse_block(result: dict) -> dict | None:
    """The ``{"decision": "block", "reason": ...}`` decision a hook returned.

    SI-218: only an exit-0, non-async ``message.start`` hook can block. An
    empty stdout, malformed payload, non-object JSON or another decision is no
    decision and leaves the run unchanged.
    """
    result = result or {}
    if result.get("async"):
        return None
    if result.get("status") != "ok":
        return None
    raw = str(result.get("stdout") or "").strip()
    if not raw:
        return None
    try:
        data = json.loads(raw.splitlines()[-1])
    except (ValueError, IndexError):
        return None
    if not isinstance(data, dict):
        return None
    if str(data.get("decision") or "").strip().lower() != "block":
        return None
    reason = data.get("reason")
    reason = (
        str(reason).strip()
        if reason not in (None, "")
        else "blocked by message.start hook"
    )
    return {"hook": result.get("command"), "reason": reason}


def parse_rewrite(result: dict) -> dict | None:
    """The ``updatedInput`` rewrite a hook returned, or None (SI-192).

    Only an exit-0 hook can rewrite. ``updatedInput`` is accepted in Claude
    Code's ``hookSpecificOutput`` shape (``hookEventName`` ``"PreToolUse"`` or
    absent) or as a top-level key. A malformed JSON, a non-object value, or a
    missing/empty object is ignored fail-open so the original call proceeds; a
    truthy ``deny`` in the same payload is not a rewrite.
    """
    result = result or {}
    if result.get("status") != "ok":
        return None
    raw = str(result.get("stdout") or "").strip()
    if not raw:
        return None
    try:
        data = json.loads(raw.splitlines()[-1])
    except (ValueError, IndexError):
        return None
    if not isinstance(data, dict) or data.get("deny"):
        return None
    value = data.get("updatedInput")
    rule = data.get("rule")
    specific = data.get("hookSpecificOutput")
    if value is None and isinstance(specific, dict):
        event_name = specific.get("hookEventName")
        if event_name in (None, "", "PreToolUse"):
            value = specific.get("updatedInput")
            if rule in (None, ""):
                rule = specific.get("rule")
    if not isinstance(value, dict):
        return None
    rule = str(rule).strip() if rule not in (None, "") else ""
    return {
        "hook": result.get("command"),
        "rule": rule or "guard_rewritten",
        "arguments": value,
    }


def first_denial(results: list[dict]) -> dict | None:
    """First denial among ``fire()`` results, in hook order."""
    for result in results or []:
        denial = parse_denial(result)
        if denial is not None:
            return denial
    return None


def first_rewrite(results: list[dict]) -> dict | None:
    """First ``updatedInput`` rewrite among ``fire()`` results, in hook order."""
    for result in results or []:
        rewrite = parse_rewrite(result)
        if rewrite is not None:
            return rewrite
    return None


def first_route(results: list[dict]) -> dict | None:
    """First capped-route decision among ``fire()`` results, in hook order."""
    for result in results or []:
        route = parse_route(result)
        if route is not None:
            return route
    return None


def first_approved(results: list[dict]) -> dict | None:
    """First one-shot-approval decision among ``fire()`` results, in hook order."""
    for result in results or []:
        approved = parse_approved(result)
        if approved is not None:
            return approved
    return None


def first_continue(results: list[dict]) -> dict | None:
    """First ``continue`` decision among ``fire()`` results, in hook order."""
    for result in results or []:
        decision = parse_continue(result)
        if decision is not None:
            return decision
    return None


def first_block(results: list[dict]) -> dict | None:
    """First ``decision: block`` among ``fire()`` results, in hook order."""
    for result in results or []:
        decision = parse_block(result)
        if decision is not None:
            return decision
    return None


def _clip(text) -> str:
    value = str(text or "")
    if len(value) > OUTPUT_LIMIT:
        return value[-OUTPUT_LIMIT:]
    return value


def output_preview(result: dict, limit: int = 200) -> str:
    """One-line stdout/stderr preview for ``agentsctl show --trace``."""
    parts = []
    for key in ("stdout", "stderr"):
        value = str(result.get(key) or "").strip()
        if value:
            parts.append(f"{key}={value}")
    text = " ".join(parts).replace("\n", " ⏎ ")
    return text[:limit] + ("..." if len(text) > limit else "")
