"""Per-call and per-run ceilings on the tool output the supervisor keeps.

The Copilot CLI owns its own context window, so the ceilings the supervisor can
enforce are over the tool output it records and replays. Two limits apply, in
order (SI-030 then SI-015):

* a per-call cap (default 20 KB, ``limits.context_max_bytes_per_tool`` in
  org.json or ``agents.<role>.context_max_bytes_per_tool``) keeps the head and
  the tail of one oversized result and elides the middle;
* a run ceiling (``context_max_bytes``) still bounds the whole run, because the
  first large result would otherwise starve every later call.

Elision is recoverable: omitted bytes are written to
``<runs>/<run_id>/tool-<n>.log`` and the marker points at that file
(``[elided N bytes at PATH]``) instead of discarding them. The per-call marker
still names the kept/total bytes, the elided byte range and the elided line
range, and lines that look like failures or a summary are rescued from the
elided middle and re-appended. Without a spill directory the markers keep their
old lossy wording.
SI-119 changes what the run ceiling does when it is reached: instead of
truncating the result that just arrived, ``ContextBudget(evict_oldest=True)``
drops the oldest admitted result (spilling its full bytes and rewriting it to a
stub) so the newest output - usually the one the next turn needs - stays whole.
The same policy is available for a replayed history through
:func:`budget_history`, applied after :func:`compact_history` so the injected
copy is bounded end to end. The host can restore newest-first truncation with
``AGENTS_CONTEXT_EVICT_OLDEST=off`` without losing the spill files.
SI-144 deletes a finished run's spill files at run end unless a citation or
artifact still references them, and records the freed bytes as
``spills_reclaimed_bytes`` for :func:`agentsctl.metrics.context_report`.
SI-183 adds a digest line to every spilled per-call elision: the spill's type,
line count, first/last lines, a ready ``view_range``/``ctx digest`` command
and the run spill index. The digest's own bytes are recorded as
``spill_digest_bytes``.

SI-178 normalizes each result before budgeting and injection: harness footers
(``[cost: ...]`` and the shell completion line) are stripped and runs of
identical lines at least 20 characters long collapse to one line plus a
``[collapsed N repeated lines]`` note. The exact original bytes are spilled
first, and ``normalized_bytes`` records the bytes removed.

Identical repeats are deduped to a one-line stub naming the earlier call
(SI-036). The dedupe key is ``(tool, args_digest, content_hash)`` scoped to one
run: the content hash is over the raw result bytes, so a call whose output
changed by even one byte is never stubbed, and the same bytes from a different
tool or with different arguments are still sent in full.

SI-180 keys read-like tool calls (view/read and sed -n/grep/cat/head/tail) on
the absolute file path plus the file's mtime, size and content hash. A later
read of a file that has not changed since an earlier admitted call becomes a
one-line stub naming the earlier call and line range, even when the tool or
arguments differ; changing a single byte or the mtime disables the stub, and
the identity map is scoped to one run.

A repeat of the same normalized command whose output changed emits only a line
delta plus changed/unchanged counts and a pointer to the full result spilled in
the run directory (SI-175). ``--full-output`` (``AGENTS_CONTEXT_FULL_OUTPUT=1``)
skips the delta and reinjects the full result. The delta key is scoped to one
run, and a normal-sized repeat compares against the latest output of that
command.

Nothing is silent: :meth:`ContextBudget.stats` reports seen/kept/omitted bytes,
truncations, duplicates and ``deduped_bytes`` (net bytes not reinjected), and the
runner records a ``context.truncated`` event and stores the same figures in the
run's ``tokens_json``.

:func:`compact_history` is the mid-run counterpart (SI-037): when a caller
replays earlier turns into a prompt, tool-result payloads older than the last
K turns become one-line stubs while the first user message and the last K
turns stay byte-identical. ``limits.context_compact_after_turns`` sets K
(``0`` disables it). SI-181 compacts read-only results (view/grep/read-only
bash verbs) after one turn while edit/create/test results keep K, and reports
saved bytes per class (``history_saved_bytes.by_class``). SI-182 adds a byte
trigger: once replayed tool results exceed 8 KB (or 4 KB after turn 2), older
payloads are stubbed before the K-turn window is reached, and ``stats`` records
``trigger`` (``bytes``, ``turns`` or ``none``) and ``saved_bytes``. Only the
injected copy is rewritten; the on-disk transcript is never touched, so
nothing is lost. The behaviour is gated: SI-035 owns the bounded handoff
contract that decides when a replay is injected at all, and this compactor must
not land ahead of it.
"""

from __future__ import annotations

import copy
import difflib
import hashlib
import json
import os
import re
import shlex
import tempfile
from pathlib import Path

from . import expansion_profile

DEFAULT_TOOL = "tool"
DEFAULT_PER_TOOL_BYTES = 20_000
# SI-173: cap the aggregate of every tool result in one assistant turn. The
# org.json ``limits.context_max_bytes_per_turn`` (default 24 KB) keeps a
# head/tail slice of a 2nd..Nth result that would push the turn over the cap
# (the full output is spilled) instead of stubbing it; 0 disables the cap.
DEFAULT_PER_TURN_BYTES = 24_000
# Below this size a repeat is cheap enough to send again; the stub would cost
# about as much as the payload.
DEDUPE_MIN_BYTES = 64
# SI-171: bash read verbs get a tighter per-verb cap than the uniform 20 KB
# per-call cap, because sed/grep/tail/head/cat are the largest measured
# source of oversized tool results. ``limits.context_max_bytes_by_verb`` in
# org.json overrides individual entries; 0 disables one verb.
DEFAULT_VERB_BYTES = 4_000
DEFAULT_VERB_LIMITS = {
    "sed -n": DEFAULT_VERB_BYTES,
    "sed": DEFAULT_VERB_BYTES,
    "grep": DEFAULT_VERB_BYTES,
    "egrep": DEFAULT_VERB_BYTES,
    "fgrep": DEFAULT_VERB_BYTES,
    "rg": DEFAULT_VERB_BYTES,
    "git grep": DEFAULT_VERB_BYTES,
    "tail": DEFAULT_VERB_BYTES,
    "head": DEFAULT_VERB_BYTES,
    "cat": DEFAULT_VERB_BYTES,
}
# SI-174: cap the bytes admitted for one absolute path across every read of it
# in a run (view/sed/grep/cat). Once a path has had its budget, later reads
# become a stub naming the earlier calls and the unread line ranges plus the
# spill pointer. 0 disables the cap. ``context_max_bytes_per_path`` in
# org.json overrides the default.
DEFAULT_PATH_BYTES = 16_000
# Structural lines kept out of the elided middle (FAILED/ERROR/traceback/summary)
# so a truncation never hides the reason a command failed.
CRITICAL_LINE = re.compile(
    r"(?i)(\bfailed\b|\bfailure\b|\berror\b|\btraceback\b|\bexception\b|\bsummary\b|\bassert\w*\b)"
)
MAX_RESCUED_LINES = 40
# SI-183: the ready slice a spill digest command returns when it is run unchanged.
SPILL_DIGEST_SLICE_LINES = 20
SPILL_DIGEST_LINE_CHARS = 80


def _preview_line(line: str, limit: int = SPILL_DIGEST_LINE_CHARS) -> str:
    """One clipped, single-line preview for a spill digest field."""
    text = line.rstrip("\r\n")
    text = "".join(char if char >= " " or char == "\t" else " " for char in text)
    if len(text) > limit:
        return text[:limit] + "…"
    return text


def spill_digest_marker(
    *,
    spill_path: str,
    elided: str,
    result_type: str,
    spill_index: int,
    spill_total: int,
    slice_lines: int = SPILL_DIGEST_SLICE_LINES,
) -> tuple[str, int]:
    """Digest line for a spilled elided middle, plus its byte size (SI-183).

    Names the result type, line count and first/last lines of the spill, a ready
    ``ctx digest --view-range`` command that prints only that slice, and the
    spill's index among the run's spills.
    """
    lines = elided.splitlines()
    line_count = len(lines)
    first = _preview_line(lines[0]) if lines else ""
    last = _preview_line(lines[-1]) if lines else ""
    range_end = min(max(1, line_count), max(1, int(slice_lines)))
    command = (
        f"./agentsctl ctx digest --path {shlex.quote(str(spill_path))}"
        f" --view-range 1-{range_end}"
    )
    digest = (
        f"\n[spill digest: type={result_type}; lines={line_count};"
        f" first={json.dumps(first, ensure_ascii=False)};"
        f" last={json.dumps(last, ensure_ascii=False)};"
        f" view_range=[1, {range_end}];"
        f" command={json.dumps(command, ensure_ascii=False)};"
        f" spill_index={spill_index}/{spill_total}]\n"
    )
    return digest, len(digest.encode("utf-8"))


def marker(
    omitted: int, tool: str | None = None, spill_path: str | None = None
) -> str:
    """Visible stand-in for bytes the run ceiling removed (SI-015 text)."""
    if spill_path:
        note = f"\n[elided {omitted} bytes at {spill_path}]"
        return note + (f" (tool {tool})" if tool else "")
    if tool:
        return f"\n[truncated: {omitted} bytes omitted from tool {tool}]"
    return f"\n[truncated: {omitted} bytes omitted]"


def elided_marker(
    *,
    omitted: int,
    kept: int,
    total: int,
    tool: str | None,
    first_byte: int,
    last_byte: int,
    first_line: int,
    last_line: int,
    spill_path: str | None = None,
) -> str:
    """Marker for a per-call head/tail elision naming tool, bytes and lines."""
    if spill_path:
        return (
            f"\n[elided {omitted} bytes at {spill_path}]"
            f" (kept {kept}/{total} bytes;"
            f" bytes {first_byte}-{last_byte}; lines {first_line}-{last_line})"
        )
    name = tool or DEFAULT_TOOL
    return (
        f"\n[truncated: {omitted} bytes omitted from tool {name};"
        f" kept {kept}/{total} bytes;"
        f" bytes {first_byte}-{last_byte}; lines {first_line}-{last_line}]"
    )


def dedupe_marker(first_call: int) -> str:
    """One-line stand-in for an unchanged repeat (SI-036)."""
    return f"[same output as call {first_call}, unchanged]"


def file_identity_marker(first_call: int, first_line: int, last_line: int) -> str:
    """One-line stand-in for an unchanged re-read of a file (SI-180)."""
    return (
        f"[same file as call {first_call}, unchanged;"
        f" lines {first_line}-{last_line}]"
    )


def file_identity(path: str | None) -> tuple[int, int, str] | None:
    """Identity of a file on disk for unchanged re-read stubs (SI-180).

    ``(mtime_ns, size, content_hash)`` for an existing regular file, or
    ``None`` when the path is not a readable file. A changed mtime, size or
    content byte changes the identity and disables the stub.
    """
    if not path:
        return None
    try:
        if not os.path.isfile(path):
            return None
        info = os.stat(path)
        digest = hashlib.blake2b(digest_size=16)
        with open(path, "rb") as handle:
            for chunk in iter(lambda: handle.read(65536), b""):
                digest.update(chunk)
    except OSError:
        return None
    return (info.st_mtime_ns, info.st_size, digest.hexdigest())


def delta_marker(
    first_call: int, added: int, removed: int, changed: int, unchanged: int
) -> str:
    """Header for a changed repeat of the same normalized command (SI-175)."""
    return (
        f"[delta vs call {first_call}: +{added} -{removed}"
        f" ({changed} changed line(s), {unchanged} unchanged)]"
    )


def delta_footer(size: int, spill_path: str | None) -> str:
    """Spill pointer carrying the full result of a delta repeat (SI-175)."""
    if spill_path:
        return f"[full result {size} bytes at {spill_path}]"
    return f"[full result {size} bytes; spill unavailable]"


PATH_READ_VERBS = (
    "sed -n",
    "sed",
    "grep",
    "egrep",
    "fgrep",
    "rg",
    "cat",
    "head",
    "tail",
)
PATH_TOOLS = ("view", "read")


def _arguments_dict(arguments) -> dict | None:
    """Decode a tool call's arguments whether dict or JSON string."""
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except (TypeError, ValueError):
            return None
    return arguments if isinstance(arguments, dict) else None


def path_from_arguments(tool: str | None, arguments) -> str | None:
    """Absolute file path a read-like tool call names, or None (SI-174).

    Reads are ``view``/``read`` with a ``path`` and bash-like commands whose
    segments are ``sed -n``/``grep``/``cat``/``head``/``tail`` reads of one
    path. A command that also edits or pipes (``cat /x | jq``) is not a read of
    that path and returns None. The path is normalized so ``./a`` and ``a``
    cannot be mistaken for different files.
    """
    name = str(tool or "").strip().lower()
    args = _arguments_dict(arguments)
    if args is None:
        return None
    if name in PATH_TOOLS:
        path = args.get("path") or args.get("file_path") or args.get("file")
        if isinstance(path, str) and os.path.isabs(path.strip()):
            return os.path.normpath(path.strip())
        return None
    if name not in ("bash", "exec", "shell", "run", "shell_command"):
        return None
    command = args.get("command")
    if command is None:
        command = args.get("cmd")
    if not isinstance(command, str) or not command.strip():
        return None
    paths: set[str] = set()
    for segment in _command_segments(command):
        if "|" in segment or ">" in segment:
            return None
        _program, rest = _segment_program(segment)
        if bash_verb(segment) not in PATH_READ_VERBS:
            return None
        found = [token for token in rest if token.startswith("/")]
        if len(set(found)) != 1:
            return None
        paths.add(os.path.normpath(found[0]))
    if len(paths) != 1:
        return None
    return next(iter(paths))


def read_line_range(tool: str | None, arguments, text: str) -> tuple[int, int]:
    """1-based ``(first, last)`` line range a read covers out of ``text``.

    ``view`` with ``view_range`` uses that range; ``sed -n '1,40p'`` uses its
    address; ``head``/``tail`` use their count. Anything else reads the whole
    result. ``last`` is clamped to the last real line the result text can
    cover (``first + result_lines - 1``), not to the slice length, so a slice
    starting at line 101 reports real file line numbers.
    """
    total = text.count("\n") + (0 if text.endswith("\n") else 1)
    total = max(1, total)
    name = str(tool or "").strip().lower()
    args = _arguments_dict(arguments) or {}
    first, last = 1, total
    if name in PATH_TOOLS:
        span = args.get("view_range")
        if (
            isinstance(span, (list, tuple))
            and len(span) == 2
            and all(isinstance(value, int) for value in span)
        ):
            first, last = max(1, span[0]), max(1, span[1])
    else:
        command = args.get("command")
        if command is None:
            command = args.get("cmd")
        verb = bash_verb(command) if isinstance(command, str) else ""
        if verb.startswith("sed"):
            match = re.search(r"-n\s+'?(\d+)\s*,\s*(\d+)", str(command))
            if match:
                first, last = int(match.group(1)), int(match.group(2))
        elif verb in ("head", "tail"):
            match = re.search(r"-n\s*(\d+)|-(\d+)\b", str(command))
            if match:
                last = int(match.group(1) or match.group(2))
    cap = first + total - 1
    return first, max(first, min(last, cap))


def path_stub_marker(
    path: str,
    admitted: int,
    limit: int,
    *,
    earlier_calls: list[int] | None = None,
    unread_lines: list[tuple[int, int]] | None = None,
    spill_path: str | None = None,
) -> str:
    """Stub for a read of ``path`` past its per-path budget (SI-174).

    Names the earlier calls that spent the budget, the unread line ranges the
    caller has not seen and the spill pointer holding this read's bytes.
    """
    calls = ", ".join(str(call) for call in (earlier_calls or []))
    ranges = ", ".join(f"{first}-{last}" for first, last in (unread_lines or []))
    parts = [
        f"[same path as call {calls or '?'}: {path} budget used"
        f" {admitted}/{limit} bytes]",
    ]
    if ranges:
        parts.append(f"unread lines {ranges}")
    if spill_path:
        parts.append(f"full {spill_path}")
    else:
        parts.append("spill unavailable")
    return "\n" + "; ".join(parts)


def _merge_line_ranges(ranges) -> list[tuple[int, int]]:
    """Merge overlapping/adjacent 1-based line ranges."""
    ordered = sorted((int(first), int(last)) for first, last in ranges)
    merged: list[tuple[int, int]] = []
    for first, last in ordered:
        if merged and first <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], last))
        else:
            merged.append((first, last))
    return merged


def unread_ranges(seen: list[tuple[int, int]], total_lines: int) -> list[tuple[int, int]]:
    """Line ranges of ``1..total_lines`` not covered by the earlier ``seen`` ranges."""
    covered = sorted(seen)
    gaps: list[tuple[int, int]] = []
    cursor = 1
    for first, last in covered:
        if last < cursor:
            continue
        if first > cursor:
            gaps.append((cursor, first - 1))
        cursor = max(cursor, last + 1)
    if cursor <= total_lines:
        gaps.append((cursor, total_lines))
    return gaps


# SI-178: harness footers appended to every bash result and repeated identical
# lines >= 20 chars are normalized out before budgeting; the original bytes are
# spilled so normalization is recoverable.
FOOTER_LINE = re.compile(
    r"^(?:"
    r"\s*\[cost:[^\]]*\]"
    r"|<shellId:\s*\d+\b[^>]*>"
    r"|\[shellId:\s*\d+\b[^\]]*\]"
    r")\s*$"
)
REPEAT_MIN_CHARS = 20


def normalize_result(text: str) -> tuple[str, int]:
    """Strip harness footers and collapse repeated identical lines (SI-178).

    Returns ``(normalized_text, bytes_saved)``. A result without a footer or a
    run of identical lines at least 20 chars long is returned byte-for-byte
    unchanged.
    """
    if not isinstance(text, str) or not text:
        return text, 0
    original = text
    lines = text.splitlines(keepends=True)
    kept: list[str] = []
    removed_footer = False
    for line in lines:
        if FOOTER_LINE.match(line.rstrip("\r\n")):
            removed_footer = True
            continue
        kept.append(line)
    text = "".join(kept)
    if removed_footer and text.endswith("\n\n"):
        # The footer is appended after a blank separator; drop that separator
        # with it so ordinary trailing text stays intact.
        text = text[:-1]

    lines = text.splitlines(keepends=True)
    collapsed: list[str] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        body = line.rstrip("\r\n")
        end = index + 1
        if len(body) >= REPEAT_MIN_CHARS:
            while end < len(lines) and lines[end] == line:
                end += 1
        count = end - index
        if count > 1:
            ending = "\n" if line.endswith("\n") else ""
            note = f"[collapsed {count - 1} repeated lines]{ending}"
            # Only collapse when the note actually saves bytes; two short lines
            # can be smaller than the note itself.
            if count * len(line) > len(line) + len(note):
                collapsed.append(line)
                collapsed.append(note)
                index = end
                continue
        collapsed.append(line)
        index += 1
    text = "".join(collapsed)
    saved = max(0, len(original.encode("utf-8")) - len(text.encode("utf-8")))
    if text == original or saved <= 0:
        return original, 0
    return text, saved


def turn_omitted_marker(
    size: int,
    spill_path: str | None,
    tool: str | None = None,
    call_id: str | None = None,
    kept: int | None = None,
) -> str:
    """Spill-backed marker for a result sliced by the per-turn cap (SI-173).

    Names the retained slice size, the spill path holding the full result and
    the ``agentsctl ctx digest`` command that reads it back.
    """
    label = f"tool {tool or DEFAULT_TOOL}"
    if call_id:
        label += f" call {call_id}"
    kept_text = f"kept {kept}/{size} bytes" if kept is not None else f"{size} bytes"
    if spill_path:
        return (
            f"[per-turn cap: {kept_text} at {spill_path} ({label});"
            f" run ./agentsctl ctx digest --path {spill_path}]"
        )
    return f"[per-turn cap: {kept_text}; spill unavailable] ({label})"


def evicted_marker(
    size: int,
    spill_path: str | None,
    tool: str | None = None,
    call_id: str | None = None,
) -> str:
    """Stand-in for a whole tool result evicted to make room (SI-119).

    Unlike :func:`marker`, this replaces the *entire* payload: the run budget
    keeps the newest results and drops the oldest, so a stub that names the
    spill file (and the bytes it held) is the only trace in the injected copy.
    """
    label = f"tool {tool or DEFAULT_TOOL}"
    if call_id:
        label += f" call {call_id}"
    if spill_path:
        return f"[tool result evicted: {size} bytes at {spill_path} ({label})]"
    return f"[tool result evicted: {size} bytes ({label})]"


def args_digest(arguments) -> str:
    """Short, stable digest of a tool call's arguments."""
    try:
        blob = json.dumps(arguments, sort_keys=True, ensure_ascii=False, default=str)
    except Exception:
        blob = repr(arguments)
    return "sha256:" + hashlib.sha256(blob.encode("utf-8", "replace")).hexdigest()[:16]


def normalized_command(arguments) -> str:
    """Whitespace-normalized command text of a bash-like tool call (SI-175)."""
    args = arguments
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except (TypeError, ValueError):
            args = None
    if not isinstance(args, dict):
        return ""
    command = args.get("command")
    if command is None:
        command = args.get("cmd")
    if not isinstance(command, str):
        return ""
    return " ".join(command.split())


def line_delta(previous: str, current: str) -> tuple[int, int, int, int, list[str]]:
    """Return ``(added, removed, changed, unchanged, lines)`` for two results."""
    old_lines = previous.splitlines()
    new_lines = current.splitlines()
    matcher = difflib.SequenceMatcher(a=old_lines, b=new_lines, autojunk=False)
    added = removed = changed = unchanged = 0
    lines: list[str] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            unchanged += i2 - i1
            continue
        old_part = old_lines[i1:i2]
        new_part = new_lines[j1:j2]
        removed += len(old_part)
        added += len(new_part)
        changed += max(len(old_part), len(new_part))
        if tag in ("replace", "delete"):
            lines.extend(f"-{line}" for line in old_part)
        if tag in ("replace", "insert"):
            lines.extend(f"+{line}" for line in new_part)
    return added, removed, changed, unchanged, lines


def _command_segments(command: str) -> list[str]:
    """Split a shell command into top-level simple commands (best effort)."""
    segments: list[str] = []
    current: list[str] = []
    quote: str | None = None
    escaped = False
    index = 0
    text = command or ""
    while index < len(text):
        char = text[index]
        if escaped:
            current.append(char)
            escaped = False
            index += 1
            continue
        if char == "\\" and quote != "'":
            current.append(char)
            escaped = True
            index += 1
            continue
        if quote:
            current.append(char)
            if char == quote:
                quote = None
            index += 1
            continue
        if char in ("'", '"'):
            current.append(char)
            quote = char
            index += 1
            continue
        pair = text[index : index + 2]
        if pair in ("&&", "||"):
            segments.append("".join(current).strip())
            current = []
            index += 2
            continue
        if char in (";", "\n"):
            segments.append("".join(current).strip())
            current = []
            index += 1
            continue
        current.append(char)
        index += 1
    segments.append("".join(current).strip())
    return [segment for segment in segments if segment]


def _segment_program(segment: str) -> tuple[str, list[str]]:
    try:
        tokens = shlex.split(segment, posix=True)
    except ValueError:
        tokens = segment.split()
    if not tokens:
        return "", []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if "=" in token and not token.startswith("-") and token.split("=", 1)[0].isidentifier():
            index += 1
            continue
        break
    if index < len(tokens) and tokens[index] in ("env", "command", "builtin"):
        index += 1
        while index < len(tokens) and tokens[index].startswith("-"):
            index += 1
    if index >= len(tokens):
        return "", []
    program = os.path.basename(tokens[index]) or tokens[index]
    return program, tokens[index + 1 :]


def bash_verb(command: object) -> str:
    """Return the checked-in verb label for a bash command (for example ``sed -n``)."""
    text = str(command or "").strip()
    if not text:
        return ""
    parsed = [
        (*_segment_program(segment), segment)
        for segment in _command_segments(text)
    ]
    parsed = [item for item in parsed if item[0]]
    if not parsed:
        return ""
    chosen = next((item for item in parsed if item[0] != "cd"), parsed[0])
    program, rest, _segment = chosen
    if program == "sed":
        quiet = False
        for token in rest:
            if token in ("--quiet", "--silent"):
                quiet = True
                break
            if token.startswith("-") and not token.startswith("--") and "n" in token[1:]:
                quiet = True
                break
        return "sed -n" if quiet else "sed"
    if program == "git":
        subcommand = next((token for token in rest if not token.startswith("-")), "")
        return f"git {subcommand}" if subcommand else "git"
    if program in ("grep", "egrep", "fgrep", "rg"):
        return program
    return program


def tool_verb(tool: str | None, arguments: object) -> str:
    """Stable tool/verb label used by ``tool_output.by_verb``."""
    name = str(tool or DEFAULT_TOOL).strip() or DEFAULT_TOOL
    args = arguments
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except (TypeError, ValueError):
            args = None
    if isinstance(args, dict):
        command = args.get("command")
        if command is None:
            command = args.get("cmd")
        if command is not None:
            verb = bash_verb(command)
            return f"{name} {verb}".strip() if verb else name
    return name


def remember_tool(
    event: dict,
    names: dict[str, str],
    arg_digests: dict[str, str] | None = None,
    verbs: dict[str, str] | None = None,
    commands: dict[str, str] | None = None,
    paths: dict[str, str] | None = None,
    arg_values: dict[str, object] | None = None,
) -> None:
    """Index ``toolCallId -> toolName`` (and args digest/verb/command/path).

    ``arg_values`` keeps the raw arguments dict for the result pass so
    ``read_line_range`` can honour ``view_range``/sed/head/tail spans.
    """
    if event.get("type") != "tool.execution_start":
        return
    data = event.get("data")
    if not isinstance(data, dict):
        return
    call_id = data.get("toolCallId")
    if not call_id:
        return
    name = data.get("toolName") or data.get("tool") or data.get("name")
    if isinstance(name, str) and name:
        names[str(call_id)] = name
    if arg_values is not None:
        arg_values[str(call_id)] = data.get("arguments")
    if arg_digests is not None:
        arg_digests[str(call_id)] = args_digest(data.get("arguments"))
    if verbs is not None:
        verbs[str(call_id)] = tool_verb(name, data.get("arguments"))
    if paths is not None:
        path = path_from_arguments(name, data.get("arguments"))
        if path:
            paths[str(call_id)] = path
    if commands is not None:
        command = normalized_command(data.get("arguments"))
        if command:
            commands[str(call_id)] = command


def _line_span(text: str, upto: int) -> int:
    """1-based line number of the last character in ``text[:upto]``."""
    return text.count("\n", 0, max(0, upto)) + 1


def _rescue_critical(elided: str, room: int) -> tuple[str, int]:
    """Return the structural lines from ``elided`` that must survive.

    Only lines matching :data:`CRITICAL_LINE` are kept, capped at
    :data:`MAX_RESCUED_LINES` and ``room`` bytes.
    """
    picked: list[str] = []
    used = 0
    for line in elided.splitlines():
        if not CRITICAL_LINE.search(line):
            continue
        size = len(line.encode("utf-8")) + 1
        if used + size > room:
            break
        picked.append(line)
        used += size
        if len(picked) >= MAX_RESCUED_LINES:
            break
    return "\n".join(picked), len(picked)


def truncate_tool_event(
    event: dict,
    budget: "ContextBudget",
    names: dict[str, str],
    arg_digests: dict[str, str] | None = None,
    verbs: dict[str, str] | None = None,
    commands: dict[str, str] | None = None,
    paths: dict[str, str] | None = None,
    arg_values: dict[str, object] | None = None,
) -> dict | None:
    """Apply ``budget`` to one tool result event; return its audit event or None.

    Shared by the ACP and job runners so both paths truncate identically. Only
    ``tool.execution_complete`` carries replayable tool output.
    """
    budget.observe_event(event)
    if event.get("type") != "tool.execution_complete":
        return None
    data = event.get("data")
    if not isinstance(data, dict):
        return None
    result_block = data.get("result") if isinstance(data.get("result"), dict) else None
    holder = result_block if result_block is not None else data
    content = holder.get("content")
    if not isinstance(content, str) or not content:
        return None
    call_id = data.get("toolCallId")
    tool = names.get(str(call_id)) or None
    digest = (arg_digests or {}).get(str(call_id)) if call_id else None
    verb = (verbs or {}).get(str(call_id)) if call_id else None
    command = (commands or {}).get(str(call_id)) if call_id else None
    path = (paths or {}).get(str(call_id)) if call_id else None
    raw_args = (arg_values or {}).get(str(call_id)) if call_id else None
    seen_before = budget.seen_bytes
    duplicates_before = budget.duplicates
    spills_before = len(budget.spill_files)
    evictions_before = len(budget.evictions)
    verb_label = str(verb or tool or DEFAULT_TOOL)
    verb_limit = budget.verb_limit_for(verb_label)
    delta_before = budget.delta_repeats
    normalized_before = budget.normalized_bytes
    path_omitted_before = budget.path_omitted_bytes
    path_blocks_before = budget.path_blocks
    spill_digest_before = budget.spill_digest_bytes
    kept, omitted = budget.feed(
        content,
        tool=tool,
        call_id=call_id,
        args_digest=digest,
        verb=verb,
        command=command,
        path=path,
        args=raw_args,
    )
    path_omitted = max(0, budget.path_omitted_bytes - path_omitted_before)
    path_blocked = budget.path_blocks > path_blocks_before
    holder["content"] = kept
    deduped = budget.duplicates > duplicates_before
    delta_repeat = budget.delta_repeats > delta_before
    normalized_bytes = max(0, budget.normalized_bytes - normalized_before)
    spill_digest_bytes = max(0, budget.spill_digest_bytes - spill_digest_before)
    if not deduped:
        budget.admit(holder, kept, tool=tool, call_id=call_id)
    evicted = budget.evictions[evictions_before:]
    evicted_bytes = sum(int(item.get("bytes", 0) or 0) for item in evicted)
    if (
        not omitted
        and not evicted
        and not deduped
        and not delta_repeat
        and not normalized_bytes
        and not path_omitted
        and not path_blocked
    ):
        return None
    # One call can trip both the per-call cap and the run ceiling, producing
    # one spill file per cut. Keep the full list for the audit trail and
    # ``spill_path`` (the last cut) for existing consumers.
    spill_paths = budget.spill_files[spills_before:]
    spill_path = spill_paths[-1] if spill_paths else None
    return {
        "type": "context.truncated",
        "data": {
            "toolCallId": call_id,
            "tool": tool or DEFAULT_TOOL,
            "verb": verb_label,
            "verb_limit": verb_limit,
            "bytes": len(content.encode("utf-8")),
            "seen_bytes": budget.seen_bytes,
            "kept_bytes": budget.kept_bytes,
            "omitted_bytes": omitted,
            "run_seen_before": seen_before,
            "limit": budget.limit,
            "per_tool_limit": budget.per_tool_limit,
            "per_turn_limit": budget.per_turn_limit,
            "turn_kept_bytes": budget.turn_kept_bytes,
            "turn_omitted_bytes": budget.turn_omitted_bytes,
            "deduped": deduped,
            "deduped_bytes": budget.deduped_bytes,
            "normalized_bytes": normalized_bytes,
            "spill_digest_bytes": spill_digest_bytes,
            "path": path,
            "path_omitted_bytes": path_omitted,
            "path_blocked": path_blocked,
            "delta_repeat": delta_repeat,
            "delta_saved_bytes": budget.delta_saved_bytes,
            "evicted": evicted,
            "evicted_bytes": evicted_bytes,
            "spill_path": spill_path,
            "spill_paths": spill_paths,
            "kept_this_call": len(kept.encode("utf-8")),
        },
    }


def _int_or(value, default):
    return default if value is None else max(0, int(value))


def _atomic_spill(directory: Path | None, name: str, payload: bytes) -> str | None:
    """Write ``payload`` to ``directory/name``; return the path or ``None``.

    Best-effort like :meth:`ContextBudget._spill`: a full disk or unwritable
    directory must not abort the run. The temporary file plus ``os.replace``
    keeps a failed write from leaving a partial spill behind.
    """
    if directory is None or not payload:
        return None
    path = directory / name
    tmp_path: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=f"{path.name}.", suffix=".tmp", dir=path.parent
        )
        tmp_path = Path(tmp_name)
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
        os.replace(tmp_path, path)
    except OSError:
        if tmp_path is not None:
            try:
                tmp_path.unlink()
            except OSError:
                pass
        return None
    return str(path)


def budget_for(
    settings,
    agent,
    limits: dict | None = None,
    spill_dir: str | Path | None = None,
    evict_oldest: bool | None = None,
    full_output: bool | None = None,
) -> "ContextBudget":
    """Build the run's budget from org.json then env defaults.

    Precedence for the per-call cap: ``agents.<role>.context_max_bytes_per_tool``
    wins over ``limits.context_max_bytes_per_tool``, which wins over the
    ``AGENTS_CONTEXT_MAX_BYTES_PER_TOOL`` env default. The run ceiling keeps its
    SI-015 precedence (agent ``context_max_bytes`` over env). ``0`` disables
    either ceiling. SI-119 makes the run ceiling evict the oldest result by
    default; ``AGENTS_CONTEXT_EVICT_OLDEST=off`` restores newest-first
    truncation for one host without touching the spill behaviour. SI-175's
    ``--full-output`` escape (``AGENTS_CONTEXT_FULL_OUTPUT=1``) turns off the
    delta-only repeated command output.
    """
    override = getattr(agent, "context_max_bytes", None)
    limit = settings.context_max_bytes if override is None else max(0, int(override))
    if evict_oldest is None:
        evict_oldest = bool(getattr(settings, "context_evict_oldest", False))
    if full_output is None:
        full_output = bool(getattr(settings, "context_full_output", False))

    per_tool_override = getattr(agent, "context_max_bytes_per_tool", None)
    org_limit = (limits or {}).get("context_max_bytes_per_tool")
    env_limit = getattr(settings, "context_max_bytes_per_tool", DEFAULT_PER_TOOL_BYTES)
    per_tool = _int_or(org_limit, _int_or(env_limit, DEFAULT_PER_TOOL_BYTES))
    if per_tool_override is not None:
        per_tool = max(0, int(per_tool_override))
    per_tool = expansion_profile.effective_per_tool(per_tool)
    per_turn_override = getattr(agent, "context_max_bytes_per_turn", None)
    per_turn_org = (limits or {}).get("context_max_bytes_per_turn")
    per_turn_env = getattr(
        settings, "context_max_bytes_per_turn", DEFAULT_PER_TURN_BYTES
    )
    per_turn = _int_or(per_turn_org, _int_or(per_turn_env, DEFAULT_PER_TURN_BYTES))
    if per_turn_override is not None:
        per_turn = max(0, int(per_turn_override))
    path_override = getattr(agent, "context_max_bytes_per_path", None)
    path_org = (limits or {}).get("context_max_bytes_per_path")
    path_env = getattr(settings, "context_max_bytes_per_path", DEFAULT_PATH_BYTES)
    path_limit = _int_or(path_org, _int_or(path_env, DEFAULT_PATH_BYTES))
    if path_override is not None:
        path_limit = max(0, int(path_override))
    verb_limits = dict(DEFAULT_VERB_LIMITS)
    configured_verbs = (limits or {}).get("context_max_bytes_by_verb")
    if isinstance(configured_verbs, dict):
        for key, value in configured_verbs.items():
            if isinstance(key, str) and key.strip():
                verb_limits[key.strip()] = max(0, int(value))
    verb_limits = expansion_profile.effective_verb_limits(verb_limits)
    return ContextBudget(
        limit,
        per_tool_limit=per_tool,
        spill_dir=spill_dir,
        evict_oldest=bool(evict_oldest),
        verb_limits=verb_limits,
        per_turn_limit=per_turn,
        full_output=bool(full_output),
        path_limit=path_limit,
    )


def _blank_tool_bucket() -> dict:
    return {
        "calls": 0,
        "bytes": 0,
        "seen_bytes": 0,
        "truncations": 0,
        "deduped_bytes": 0,
        "json_bytes": 0,
        "json_calls": 0,
        "evicted_bytes": 0,
        "evicted_calls": 0,
    }


def _finish_tool_bucket(item: dict) -> dict:
    result = dict(item)
    result["dup_bytes"] = result["deduped_bytes"]
    result["json_share"] = (
        round(result["json_bytes"] / result["bytes"], 4) if result["bytes"] else 0.0
    )
    return result


def _looks_like_json(text: str) -> bool:
    stripped = (text or "").strip()
    if not stripped:
        return False
    try:
        parsed = json.loads(stripped)
    except (TypeError, ValueError):
        parsed = None
    else:
        return isinstance(parsed, (dict, list))
    lines = [line.strip() for line in stripped.splitlines() if line.strip()]
    if len(lines) < 2:
        return False
    try:
        for line in lines:
            if not isinstance(json.loads(line), (dict, list)):
                return False
    except (TypeError, ValueError):
        return False
    return True


class ContextBudget:
    """Accumulate tool-output bytes for one run and truncate past the ceilings.

    ``limit <= 0`` disables the run ceiling; ``per_tool_limit <= 0`` disables the
    per-call cap. Bytes are still counted when disabled so metrics stay
    comparable. ``dedupe`` turns identical repeats into a stub.
    """

    def __init__(
        self,
        limit: int = 0,
        per_tool_limit: int = 0,
        dedupe: bool = True,
        spill_dir: str | Path | None = None,
        evict_oldest: bool = False,
        verb_limits: dict[str, int] | None = None,
        per_turn_limit: int = 0,
        full_output: bool = False,
        path_limit: int = DEFAULT_PATH_BYTES,
    ) -> None:
        self.limit = max(0, int(limit or 0))
        self.per_tool_limit = max(0, int(per_tool_limit or 0))
        self.per_turn_limit = max(0, int(per_turn_limit or 0))
        self.full_output = bool(full_output)
        # SI-174: cumulative bytes admitted per absolute path in this run.
        self.path_limit = max(0, int(path_limit or 0))
        self.path_omitted_bytes = 0
        self.path_admitted_bytes = 0
        self.path_blocks = 0
        self.by_path: dict[str, dict] = {}
        # SI-180: per-run file identity seen on earlier admitted reads.
        self._file_identities: dict[str, dict] = {}
        self.file_identity_stubs = 0
        self.file_identity_bytes = 0
        self.turn_kept_bytes = 0
        self.turn_omitted_bytes = 0
        self._turn_start_seen = False
        self.verb_limits = {
            str(key).strip(): max(0, int(value))
            for key, value in (verb_limits or {}).items()
            if str(key).strip()
        }
        self.dedupe = bool(dedupe)
        # SI-119: when the run ceiling is reached, drop the oldest admitted
        # result and keep the new one, instead of truncating the new one.
        self.evict_oldest = bool(evict_oldest)
        # Omitted bytes land here as ``tool-<n>.log`` so the cut is recoverable
        # without re-running the tool. ``None`` keeps the old lossy markers.
        self.spill_dir = Path(spill_dir).resolve() if spill_dir else None
        self.spill_files: list[str] = []
        self.last_spill_path: str | None = None
        self._spill_seq = 0
        # SI-183: bytes added by the spill digest lines.
        self.spill_digest_bytes = 0
        self.seen_bytes = 0
        self.kept_bytes = 0
        self.omitted_bytes = 0
        self.truncations = 0
        self.duplicates = 0
        self.deduped_bytes = 0
        self.delta_repeats = 0
        self.delta_saved_bytes = 0
        self.evicted_calls = 0
        self.evicted_bytes = 0
        self.evictions: list[dict] = []
        # SI-178: bytes removed by footer/repeated-line normalization.
        self.normalized_bytes = 0
        self.normalized_calls = 0
        # SI-184: per-tool and per-verb telemetry over every fed result.
        self.by_tool: dict[str, dict] = {}
        self.by_verb: dict[str, dict] = {}
        self._feed_freed = 0
        self._last_buckets: tuple[dict, ...] = ()
        self._last_json = False
        self._seen: dict[tuple[str, str, str], int] = {}
        self._delta_seen: dict[tuple[str, str], dict] = {}
        self._calls = 0
        # Admitted results kept as ``(holder, size, tool, call_id)`` so the run
        # ceiling can rewrite the oldest in place. Only tracked in evict mode.
        self._admitted: list[dict] = []

    @property
    def enabled(self) -> bool:
        return self.limit > 0

    @property
    def per_tool_enabled(self) -> bool:
        return self.per_tool_limit > 0

    @property
    def per_turn_enabled(self) -> bool:
        return self.per_turn_limit > 0

    @property
    def path_enabled(self) -> bool:
        return self.path_limit > 0

    def path_bucket(self, path: str) -> dict:
        """Per-path ledger for one absolute path, created on first read."""
        bucket = self.by_path.setdefault(
            path,
            {
                "calls": 0,
                "call_numbers": [],
                "bytes": 0,
                "admitted_bytes": 0,
                "omitted_bytes": 0,
                "stubs": 0,
                "stub_bytes": 0,
                "lines": [],
                "last_line": 0,
            },
        )
        return bucket

    def start_turn(self) -> None:
        """Reset the SI-173 per-turn aggregate at an assistant turn boundary."""
        self.turn_kept_bytes = 0

    def observe_event(self, event: dict) -> None:
        """Track assistant turn boundaries for the SI-173 per-turn cap.

        A turn starts at ``assistant.turn_start``; when a CLI build emits no
        turn boundary, each completed ``assistant.message`` starts the next one,
        matching :class:`agentsctl.stop_policy.TurnBudget`.
        """
        kind = str((event or {}).get("type") or "")
        if kind == "assistant.turn_start":
            self._turn_start_seen = True
            self.start_turn()
        elif kind == "assistant.message" and not self._turn_start_seen:
            self.start_turn()

    def verb_limit_for(self, verb: str | None) -> int:
        """Configured SI-171 cap for one tool/verb label, or 0 when unset."""
        label = str(verb or "").strip()
        if not label or not self.verb_limits:
            return 0
        candidates = [label]
        if " " in label:
            candidates.append(label.split(" ", 1)[1])
        for candidate in candidates:
            if candidate in self.verb_limits:
                return self.verb_limits[candidate]
        return 0

    def remaining(self) -> int:
        return max(0, self.limit - self.kept_bytes) if self.limit > 0 else 0

    def _spill(self, payload: bytes) -> str | None:
        """Write omitted bytes to ``spill_dir/tool-<n>.log``; return the path.

        Spilling is best-effort: a full disk or unwritable run directory must
        not abort the run, so an ``OSError`` returns ``None`` and the caller
        falls back to the historical lossy marker. The payload goes through a
        temporary file in the same directory and ``os.replace`` so a failed or
        interrupted write never leaves a partial ``tool-<n>.log`` behind.
        """
        if self.spill_dir is None or not payload:
            return None
        self._spill_seq += 1
        path = _atomic_spill(self.spill_dir, f"tool-{self._spill_seq}.log", payload)
        if path is None:
            return None
        self.last_spill_path = path
        self.spill_files.append(self.last_spill_path)
        return self.last_spill_path

    def _spill_suffix(self, spill_path: str | None, tail: bytes) -> None:
        """Append bytes we went on to elide to the spill already holding ours."""
        if not spill_path or not tail:
            return
        try:
            with open(spill_path, "ab") as handle:
                handle.write(tail)
        except OSError:
            pass

    def _discard_spill(self, spill_path: str | None) -> None:
        """Remove a spill written for a transform that was not used."""
        if not spill_path:
            return
        try:
            Path(spill_path).unlink()
        except OSError:
            pass
        if self.spill_files and self.spill_files[-1] == spill_path:
            self.spill_files.pop()
            self.last_spill_path = self.spill_files[-1] if self.spill_files else None

    def _spill_digest(
        self, spill_path: str, elided: str, result_type: str
    ) -> tuple[str, int]:
        """Build and record the SI-183 digest for one spill."""
        index = len(self.spill_files) or self._spill_seq
        text, size = spill_digest_marker(
            spill_path=spill_path,
            elided=elided,
            result_type=result_type,
            spill_index=index,
            spill_total=len(self.spill_files) or index,
        )
        self.spill_digest_bytes += size
        return text, size

    def admit(
        self,
        holder: dict,
        text: str,
        tool: str | None = None,
        call_id: str | None = None,
        buckets: tuple[dict, ...] | None = None,
        json_flag: bool | None = None,
    ) -> None:
        """Track a kept result so the run ceiling can evict it later (SI-119)."""
        if not self.evict_oldest or self.limit <= 0 or not isinstance(holder, dict):
            return
        if not isinstance(text, str) or not text:
            return
        self._admitted.append(
            {
                "holder": holder,
                "size": len(text.encode("utf-8")),
                "tool": tool,
                "call_id": call_id,
                "buckets": self._last_buckets if buckets is None else buckets,
                "json": self._last_json if json_flag is None else bool(json_flag),
            }
        )

    def _evict_record(self, record: dict) -> int:
        """Replace one admitted result with a spill-backed stub; return freed bytes."""
        holder = record.get("holder")
        content = holder.get("content") if isinstance(holder, dict) else None
        if not isinstance(content, str) or not content:
            return 0
        raw = content.encode("utf-8")
        spill_path = self._spill(raw)
        stub = evicted_marker(len(raw), spill_path, record.get("tool"), record.get("call_id"))
        stub_size = len(stub.encode("utf-8"))
        if stub_size >= len(raw):
            # A stub can be larger than a tiny payload; replacing it would not
            # free space (and could raise the total), so leave it in place and
            # discard the spill that was written for a replacement that never
            # happened.
            if spill_path:
                try:
                    Path(spill_path).unlink()
                except OSError:
                    pass
                if self.spill_files and self.spill_files[-1] == spill_path:
                    self.spill_files.pop()
                    self.last_spill_path = self.spill_files[-1] if self.spill_files else None
            return 0
        holder["content"] = stub
        freed = len(raw) - stub_size
        self.kept_bytes = max(0, self.kept_bytes - freed)
        self.omitted_bytes += freed
        self.evicted_bytes += len(raw)
        self.evicted_calls += 1
        self._feed_freed += freed
        for bucket in record.get("buckets") or ():
            bucket["bytes"] = max(0, bucket["bytes"] - freed)
            if record.get("json"):
                bucket["json_bytes"] = max(0, bucket["json_bytes"] - freed)
            bucket["evicted_bytes"] += len(raw)
            bucket["evicted_calls"] += 1
        self.evictions.append(
            {
                "tool": record.get("tool"),
                "callId": record.get("call_id"),
                "bytes": len(raw),
                "spill_path": spill_path,
            }
        )
        return freed

    def _make_room(self, size: int) -> None:
        """Evict oldest results until ``size`` more bytes fit (SI-119)."""
        while self._admitted and self.kept_bytes + size > self.limit:
            self._evict_record(self._admitted.pop(0))

    def _elide(
        self,
        text: str,
        tool: str | None,
        limit: int | None = None,
        result_type: str | None = None,
    ) -> tuple[str, int]:
        """Head/tail cut for one result; returns ``(text, omitted_bytes)``."""
        total = len(text.encode("utf-8"))
        if limit is None:
            limit = self.per_tool_limit
        head_bytes = max(1, int(limit * 0.6))
        tail_bytes = max(1, limit - head_bytes)
        encoded = text.encode("utf-8")
        head = encoded[:head_bytes].decode("utf-8", "ignore")
        tail = encoded[-tail_bytes:].decode("utf-8", "ignore")
        # Decoding drops partial characters at the cut, so measure the kept
        # text back in bytes: the same cut must feed the spill file and the
        # marker, or a mid-character cut overstates the elided count.
        head_end = len(head.encode("utf-8"))
        tail_start = total - len(tail.encode("utf-8"))
        cut = encoded[head_end:tail_start]
        elided = cut.decode("utf-8", "ignore")
        first_line = _line_span(text, head_end)
        last_byte = tail_start
        last_line = _line_span(text, last_byte)
        if cut.endswith(b"\n"):
            # The final elided byte ends ``last_line``; the next line is not
            # part of the elided range.
            last_line -= 1
        rescue, rescued = _rescue_critical(elided, max(0, limit // 4))
        omitted = len(cut)
        spill_path = self._spill(cut)
        marker_text = elided_marker(
            omitted=omitted,
            kept=total - omitted,
            total=total,
            tool=tool,
            first_byte=head_end,
            last_byte=tail_start,
            first_line=first_line,
            last_line=last_line,
            spill_path=spill_path,
        )
        if rescued:
            marker_text += f"\n[kept {rescued} structural line(s)]\n{rescue}"
        if spill_path:
            digest_text, _ = self._spill_digest(
                spill_path, elided, result_type or "text"
            )
            marker_text += digest_text
        return head + marker_text + tail, omitted

    def _turn_allowance(self) -> int:
        """Bytes this call may keep under the per-turn cap (SI-173).

        The first result in a turn may use the whole cap; each later result
        takes at most half of what is left, so 2nd..Nth parallel calls keep a
        useful head/tail slice instead of being replaced by a bare marker and
        the turn total stays within ``per_turn_limit``.
        """
        if self.per_turn_limit <= 0:
            return 0
        remaining = self.per_turn_limit - self.turn_kept_bytes
        if remaining <= 0:
            return 0
        if self.turn_kept_bytes <= 0:
            return remaining
        return max(1, remaining // 2)

    def _turn_slice(
        self, text: str, tool: str | None, call_id: str | None
    ) -> tuple[str, int]:
        """Head/tail slice for one result over the per-turn cap; spill full."""
        size = len(text.encode("utf-8"))
        allowance = self._turn_allowance()
        if allowance <= 0 or size <= allowance:
            return text, 0
        raw = text.encode("utf-8")
        spill_path = self._spill(raw)
        marker_len = len(
            turn_omitted_marker(
                size, spill_path, tool=tool, call_id=call_id, kept=size
            ).encode("utf-8")
        )
        budget = allowance - marker_len
        if budget < 16:
            marker = turn_omitted_marker(
                size, spill_path, tool=tool, call_id=call_id, kept=0
            )
            return marker, size
        head_bytes = max(1, int(budget * 0.6))
        tail_bytes = max(1, budget - head_bytes)
        head = raw[:head_bytes].decode("utf-8", "ignore")
        tail = raw[-tail_bytes:].decode("utf-8", "ignore")
        kept_bytes = len(head.encode("utf-8")) + len(tail.encode("utf-8"))
        marker = turn_omitted_marker(
            size, spill_path, tool=tool, call_id=call_id, kept=kept_bytes
        )
        return head + marker + tail, size - kept_bytes

    def feed(
        self,
        text: str,
        tool: str | None = None,
        call_id: str | None = None,
        args_digest: str | None = None,
        verb: str | None = None,
        command: str | None = None,
        full_output: bool | None = None,
        path: str | None = None,
        args: object = None,
    ) -> tuple[str, int]:
        """Return ``(text_to_keep, omitted_bytes)`` for one tool result.

        Order: strip harness footers and collapse repeated identical lines
        (SI-178, spilling the original first), dedupe identical repeats, emit a
        line delta for a changed repeat of the same normalized command (SI-175),
        cut one oversized call at the per-call cap (head + elided middle + tail,
        structural lines rescued), then apply the cumulative run ceiling to
        whatever remains. The dedupe key is ``(tool, args_digest, content hash)``
        over the normalized result, so changed output is always reinjected.
        ``full_output`` (or the budget-wide flag) skips the SI-175 delta as
        ``--full-output``. SI-174: reads of an absolute ``path`` (given here,
        or derived from ``args``) share one cumulative budget across every
        command in the run; once it is spent, the read becomes a stub naming
        the earlier calls, the unread line ranges and the spill pointer.
        SI-180: an unchanged file read after an earlier admitted read of the
        same absolute path becomes a stub naming the earlier call and lines,
        even across view/sed/cat with different args.
        """
        if not isinstance(text, str):
            return text, 0
        tool_name = str(tool or DEFAULT_TOOL)
        verb_label = str(verb or tool_name)
        tool_bucket = self.by_tool.setdefault(
            tool_name, _blank_tool_bucket()
        )
        verb_bucket = self.by_verb.setdefault(
            verb_label, _blank_tool_bucket()
        )
        buckets = (tool_bucket, verb_bucket)
        if path is None and args is not None:
            path = path_from_arguments(tool, args)
        path_bucket = None
        if self.path_limit > 0 and path:
            path_bucket = self.path_bucket(str(path))
        raw_text = text
        raw_size = len(raw_text.encode("utf-8"))
        normalized_text, normalized_saved = normalize_result(raw_text)
        if normalized_saved > 0:
            # Keep the exact original bytes before any normalization; if the
            # spill cannot be written, leave the result unchanged.
            if self._spill(raw_text.encode("utf-8")):
                self.normalized_bytes += normalized_saved
                self.normalized_calls += 1
                text = normalized_text
        is_json = _looks_like_json(text)
        size = len(text.encode("utf-8"))
        self.seen_bytes += raw_size
        self._calls += 1
        call_number = self._calls
        self._feed_freed = 0
        self._last_buckets = buckets
        self._last_json = is_json
        for bucket in buckets:
            bucket["calls"] += 1
            bucket["seen_bytes"] += raw_size
            if is_json:
                bucket["json_calls"] += 1
        kept_before = self.kept_bytes
        truncations_before = self.truncations
        deduped_before = self.deduped_bytes

        def finish(kept_text: str, omitted: int = 0, admitted: int | None = None) -> tuple[str, int]:
            kept_size = len(kept_text.encode("utf-8"))
            if path_bucket is not None and admitted is None:
                admitted = 0 if kept_text.startswith("\n[same path as call ") else kept_size
            if path_bucket is not None:
                path_bucket["admitted_bytes"] += admitted
                self.path_admitted_bytes += admitted
            self.turn_kept_bytes += kept_size
            contribution = max(0, self.kept_bytes - kept_before) + self._feed_freed
            truncations_delta = self.truncations - truncations_before
            deduped_delta = max(0, self.deduped_bytes - deduped_before)
            for bucket in buckets:
                bucket["bytes"] += contribution
                bucket["truncations"] += truncations_delta
                bucket["deduped_bytes"] += deduped_delta
                if is_json:
                    bucket["json_bytes"] += contribution
            return kept_text, omitted

        use_delta = not (self.full_output if full_output is None else bool(full_output))
        identity = file_identity(path) if use_delta else None
        file_changed = False
        if identity is not None:
            earlier_file = self._file_identities.get(str(path))
            if earlier_file is not None and earlier_file["identity"] == identity:
                range_args = args
                if range_args is None and command:
                    range_args = {"command": command}
                try:
                    seen_lines = read_line_range(tool, range_args, text)
                except Exception:
                    seen_lines = (1, max(1, text.count("\n")))
                stub = file_identity_marker(
                    int(earlier_file["call"]), seen_lines[0], seen_lines[1]
                )
                stub_size = len(stub.encode("utf-8"))
                self.kept_bytes += stub_size
                self.omitted_bytes += size
                self.file_identity_bytes += size
                self.file_identity_stubs += 1
                return finish(stub, size, admitted=0)
            file_changed = earlier_file is not None

        # SI-174: a read of a path that already spent its budget becomes a
        # stub instead of being admitted, before any dedupe or per-call cut.
        if path_bucket is not None:
            path_bucket["calls"] += 1
            path_bucket["call_numbers"].append(call_number)
            total_lines = max(1, text.count("\n"))
            range_args = args
            if range_args is None and command:
                range_args = {"command": command}
            try:
                seen_lines = read_line_range(tool, range_args, text)
            except Exception:
                seen_lines = (1, total_lines)
            total_lines = max(
                total_lines,
                seen_lines[1],
                max(
                    (last for _first, last in path_bucket.get("seen_lines") or []),
                    default=1,
                ),
            )
            if path_bucket["admitted_bytes"] >= self.path_limit:
                path_bucket["unread_lines"] = unread_ranges(
                    _merge_line_ranges(path_bucket.get("seen_lines") or ()),
                    total_lines,
                )
                raw_text_path = text.encode("utf-8")
                spill_path = self._spill(raw_text_path)
                stub = path_stub_marker(
                    str(path),
                    path_bucket["admitted_bytes"],
                    self.path_limit,
                    earlier_calls=path_bucket["call_numbers"][:-1],
                    unread_lines=path_bucket["unread_lines"],
                    spill_path=spill_path,
                )
                stub_size = len(stub.encode("utf-8"))
                self.kept_bytes += stub_size
                self.omitted_bytes += size
                self.path_omitted_bytes += size
                self.path_blocks += 1
                path_bucket["omitted_bytes"] += size
                path_bucket["stubs"] += 1
                path_bucket["stub_bytes"] += stub_size
                path_bucket["spill"] = spill_path
                return finish(stub, size)
            path_bucket["bytes"] += size
            path_bucket["seen_lines"] = path_bucket.get("seen_lines", [])
            path_bucket["seen_lines"].append(list(seen_lines))

        if identity is not None:
            self._file_identities[str(path)] = {
                "identity": identity,
                "call": call_number,
            }

        digest = hashlib.blake2b(text.encode("utf-8"), digest_size=16).hexdigest()
        key = (tool or "", args_digest or "", digest)
        if (
            self.dedupe
            and not file_changed
            and size >= DEDUPE_MIN_BYTES
            and key in self._seen
        ):
            stub = dedupe_marker(self._seen[key])
            kept_size = len(stub.encode("utf-8"))
            self.kept_bytes += kept_size
            self.omitted_bytes += size
            self.deduped_bytes += max(0, size - kept_size)
            self.duplicates += 1
            omitted = size
            return finish(stub, omitted)
        self._seen[key] = call_number

        delta_key = None
        delta_previous = None
        delta_label = " ".join(str(command).split()) if command else ""
        if not delta_label and args_digest:
            delta_label = str(args_digest)
        if delta_label:
            delta_key = (tool_name, delta_label)
            delta_previous = self._delta_seen.get(delta_key)
        if delta_key is not None:
            self._delta_seen[delta_key] = {"call": call_number, "text": text}
        if (
            use_delta
            and delta_previous is not None
            and delta_previous.get("text") != text
            and size >= DEDUPE_MIN_BYTES
        ):
            added, removed, changed, unchanged, diff_lines = line_delta(
                str(delta_previous.get("text") or ""), text
            )
            body = "\n".join(diff_lines)
            if changed > 0 and len(body.encode("utf-8")) + 200 < size:
                raw = text.encode("utf-8")
                spill_path = self._spill(raw)
                if spill_path:
                    header = delta_marker(
                        int(delta_previous.get("call") or 0),
                        added,
                        removed,
                        changed,
                        unchanged,
                    )
                    delta_text = "\n".join(
                        [header, body, delta_footer(len(raw), spill_path)]
                    )
                    kept_size = len(delta_text.encode("utf-8"))
                    if kept_size < size:
                        saved = max(0, size - kept_size)
                        self.kept_bytes += kept_size
                        self.omitted_bytes += saved
                        self.delta_saved_bytes += saved
                        self.delta_repeats += 1
                        omitted = saved
                        return finish(delta_text)
                    self._discard_spill(spill_path)

        total_omitted = 0
        cut_limit = self.per_tool_limit
        verb_limit = self.verb_limit_for(verb_label)
        if verb_limit > 0 and (cut_limit <= 0 or verb_limit < cut_limit):
            cut_limit = verb_limit
        if cut_limit > 0 and size > cut_limit:
            full_bytes = text.encode("utf-8")
            spills_before_cut = len(self.spill_files)
            result_type = "json" if is_json else ("binary" if "\x00" in text else "text")
            text, omitted = self._elide(
                text, tool, cut_limit, result_type=result_type
            )
            total_omitted += omitted
            self.truncations += 1
            size = len(text.encode("utf-8"))
            if path_bucket is not None:
                # The head/tail cut keeps the text, but the path budget counts
                # the whole result and records it as read, so the run ceiling
                # cannot truncate it a second time. The cutoff is the last
                # line the path bucket marks as seen.
                total = max(1, full_bytes.count(b"\n"))
                path_bucket["bytes"] += len(full_bytes)
                path_bucket["lines"].append((1, total))
                if len(self.spill_files) > spills_before_cut and self.last_spill_path:
                    # The spill file holds only the elided middle; append the
                    # tail the cut also dropped so the path stub's "full"
                    # pointer resolves to this read's complete bytes.
                    raw = text.encode("utf-8")
                    marker_at = raw.find(b"[elided ")
                    if marker_at != -1:
                        marker_end = raw.find(b"]\n", marker_at)
                        if marker_end != -1:
                            tail_start = marker_end + 2
                            self._spill_suffix(
                                self.last_spill_path, raw[tail_start:]
                            )

        if self.per_turn_limit > 0:
            sliced, turn_omitted = self._turn_slice(text, tool, call_id)
            if turn_omitted:
                text = sliced
                total_omitted += turn_omitted
                self.turn_omitted_bytes += turn_omitted
                self.truncations += 1
                size = len(text.encode("utf-8"))
        if self.limit > 0:
            if self.evict_oldest:
                # Make room by dropping the oldest admitted results first, so
                # the result that just arrived is the one kept in full.
                self._make_room(size)
            remaining = self.remaining()
            if size > remaining:
                raw = text.encode("utf-8")
                kept = raw[:remaining].decode("utf-8", "ignore")
                kept_size = len(kept.encode("utf-8"))
                omitted = size - kept_size
                self.kept_bytes += kept_size
                self.omitted_bytes += omitted + total_omitted
                self.truncations += 1
                spill_path = self._spill(raw[kept_size:])
                omitted = omitted + total_omitted
                return finish(kept + marker(omitted, tool, spill_path), omitted)
        self.kept_bytes += size
        self.omitted_bytes += total_omitted
        omitted = total_omitted
        return finish(text, omitted)

    def stats(self) -> dict:
        return {
            "limit": self.limit,
            "per_tool_limit": self.per_tool_limit,
            "per_turn_limit": self.per_turn_limit,
            "path_limit": self.path_limit,
            "file_identity_stubs": self.file_identity_stubs,
            "file_identity_bytes": self.file_identity_bytes,
            "path_omitted_bytes": self.path_omitted_bytes,
            "path_admitted_bytes": self.path_admitted_bytes,
            "path_blocks": self.path_blocks,
            "seen_bytes": self.seen_bytes,
            "kept_bytes": self.kept_bytes,
            "omitted_bytes": self.omitted_bytes,
            "truncations": self.truncations,
            "duplicates": self.duplicates,
            "deduped_bytes": self.deduped_bytes,
            "delta_repeats": self.delta_repeats,
            "delta_saved_bytes": self.delta_saved_bytes,
            "full_output": self.full_output,
            "evict_oldest": self.evict_oldest,
            "evicted_calls": self.evicted_calls,
            "evicted_bytes": self.evicted_bytes,
            "normalized_calls": self.normalized_calls,
            "normalized_bytes": self.normalized_bytes,
            "spill_digest_bytes": self.spill_digest_bytes,
            "turn_kept_bytes": self.turn_kept_bytes,
            "turn_omitted_bytes": self.turn_omitted_bytes,
            "spill_files": len(self.spill_files),
            "by_tool": {
                key: _finish_tool_bucket(bucket)
                for key, bucket in sorted(self.by_tool.items())
            },
            "by_verb": {
                key: _finish_tool_bucket(bucket)
                for key, bucket in sorted(self.by_verb.items())
            },
            "by_path": {
                key: {
                    **bucket,
                    "lines": [list(span) for span in bucket.get("lines") or []],
                }
                for key, bucket in sorted(self.by_path.items())
            },
        }


# --- mid-run history compaction (SI-037) -------------------------------------

# Default replay window: ten turns, so a >=20-turn run has half its turns
# compactable. 0 disables the feature entirely.
DEFAULT_COMPACT_AFTER_TURNS = 10
# A payload smaller than this costs about as much as its stub; keep it.
COMPACT_MIN_BYTES = 64
# SI-182: byte-triggered compaction. More than 8 KB of replayed tool-result
# bytes compacts old payloads immediately; after turn 2 a lower 4 KB threshold
# fires as well. The newest turn stays byte-identical so the next turn always
# has the latest result.
BYTE_TRIGGER_BYTES = 8_000
BYTE_TRIGGER_EARLY_BYTES = 4_000
BYTE_TRIGGER_EARLY_TURNS = 2
BYTE_KEEP_TURNS = 1


def history_tool_bytes(events: list[dict]) -> int:
    """Total UTF-8 bytes of tool-result content in a replayed history (SI-182)."""
    total = 0
    for event in events or []:
        if event.get("type") != "tool.execution_complete":
            continue
        data = event.get("data")
        if not isinstance(data, dict):
            continue
        result = data.get("result") if isinstance(data.get("result"), dict) else None
        holder = result if result is not None else data
        content = holder.get("content")
        if isinstance(content, str) and content:
            total += len(content.encode("utf-8"))
    return total


def history_stub(tool: str | None, call_id: str | None, size: int) -> str:
    """One-line stand-in for a tool result older than the replay window."""
    return (
        f"[tool result elided: {tool or DEFAULT_TOOL} call {call_id or '?'},"
        f" {size} bytes; full transcript on disk]"
    )


def compact_after_turns(settings, limits: dict | None = None) -> int:
    """Turn window K from org.json ``limits`` then the env default.

    ``0`` disables compaction, which is the safest way to back the feature out
    without touching a caller.
    """
    org_limit = (limits or {}).get("context_compact_after_turns")
    if org_limit is None:
        org_limit = getattr(
            settings, "context_compact_after_turns", DEFAULT_COMPACT_AFTER_TURNS
        )
    try:
        return max(0, int(org_limit))
    except (TypeError, ValueError):
        return DEFAULT_COMPACT_AFTER_TURNS


def _turn_marker() -> str:
    """Turn boundary event: one assistant message per turn."""
    return "assistant.message"


# SI-181: read-only results (view/grep/read-only bash verbs) compact after
# one turn, while edit/create/test results keep the full K-turn window.
READ_ONLY_KEEP_TURNS = 1
READ_ONLY_TOOLS = frozenset(
    {"view", "read", "grep", "glob", "ls", "find", "read_bash", "search"}
)
BASH_LIKE_TOOLS = frozenset({"bash", "exec", "shell", "run", "shell_command"})
EDIT_TOOLS = frozenset(
    {
        "edit",
        "create",
        "write",
        "apply_patch",
        "patch",
        "multi_edit",
        "delete",
        "mkdir",
        "str_replace_editor",
        "str_replace_based_edit_tool",
    }
)
READ_ONLY_BASH_VERBS = frozenset(
    set(PATH_READ_VERBS)
    | {
        "ls",
        "find",
        "nl",
        "wc",
        "stat",
        "du",
        "file",
        "tree",
        "cut",
        "sort",
        "uniq",
        "diff",
        "cmp",
        "comm",
        "pwd",
        "basename",
        "dirname",
        "realpath",
        "readlink",
        "which",
        "jq",
        "git status",
        "git diff",
        "git log",
        "git show",
        "git blame",
        "git ls-files",
    }
)
TEST_COMMANDS = frozenset(
    {"pytest", "py.test", "jest", "vitest", "mocha", "nose2", "unittest"}
)


def _segment_is_read_only(segment: str) -> bool:
    program, rest = _segment_program(segment)
    if not program:
        return False
    if program in ("cd", "true", ":"):
        return True
    if program == "sed" and any(
        token in ("-i", "--in-place")
        or (
            token.startswith("-")
            and not token.startswith("--")
            and "i" in token[1:]
        )
        for token in rest
    ):
        return False
    if program == "find" and any(
        token in ("-delete", "-exec", "-execdir", "-ok")
        or token.startswith("-exec")
        for token in rest
    ):
        return False
    return bash_verb(segment) in READ_ONLY_BASH_VERBS


def is_read_only_bash(command: object) -> bool:
    """True when every command segment only reads (SI-181)."""
    text = str(command or "").strip()
    if not text or ">" in text:
        return False
    segments = _command_segments(text)
    if not segments:
        return False
    for segment in segments:
        for part in segment.split("|"):
            if not _segment_is_read_only(part.strip()):
                return False
    return True


def _is_test_bash(command: object) -> bool:
    text = str(command or "").strip()
    if not text:
        return False
    for segment in _command_segments(text):
        program, rest = _segment_program(segment)
        verb = bash_verb(segment)
        if verb in TEST_COMMANDS or verb.endswith(" test"):
            return True
        if (
            program in ("python", "python3")
            and "-m" in rest
            and any(token in TEST_COMMANDS for token in rest)
        ):
            return True
        if program in ("node", "npm", "yarn", "pnpm", "bun") and "test" in rest:
            return True
    return False


def history_tool_class(tool: str | None, arguments: object = None) -> str:
    """Classify a tool result as ``read``, ``edit``, ``test`` or ``other``."""
    name = str(tool or "").strip().lower()
    args = _arguments_dict(arguments) or {}
    if name in READ_ONLY_TOOLS:
        return "read"
    if name in BASH_LIKE_TOOLS:
        command = args.get("command")
        if command is None:
            command = args.get("cmd")
        if is_read_only_bash(command):
            return "read"
        if _is_test_bash(command):
            return "test"
        return "other"
    if name in EDIT_TOOLS or any(
        token in name for token in ("edit", "write", "create", "patch")
    ):
        return "edit"
    if "test" in name:
        return "test"
    return "other"


def compact_history(
    events: list[dict],
    *,
    keep_turns: int = DEFAULT_COMPACT_AFTER_TURNS,
    names: dict[str, str] | None = None,
    pre_hook=None,
    post_hook=None,
) -> tuple[list[dict], dict]:
    """Replace old tool payloads by stubs (SI-037/SI-181/SI-182).

    Returns ``(events, stats)``. The input is never mutated: the result is a
    deep copy whose kept tail is byte-identical to the input, so the system
    prompt, first user message and last K turns survive unchanged. Only
    ``tool.execution_complete`` content is rewritten, so no message text,
    reasoning or tool arguments are ever lost from the injected history.

    Read-only results (view/grep/read-only bash verbs) stub after
    :data:`READ_ONLY_KEEP_TURNS` turn; edit/create/test and other results keep
    the full ``keep_turns`` window (K). ``saved_bytes_by_class`` and
    ``history_saved_bytes.by_class`` report saved bytes per class.

    SI-182 also compacts when accumulated tool-result bytes exceed
    :data:`BYTE_TRIGGER_BYTES` (or :data:`BYTE_TRIGGER_EARLY_BYTES` after
    :data:`BYTE_TRIGGER_EARLY_TURNS` turns). Once the replay is at least K
    turns long the last K turns stay byte-identical; a shorter replay keeps
    the newest turn intact and stubs older payloads. ``stats["trigger"]``
    records ``bytes``, ``turns`` or ``none``.

    ``stats`` reports the turn count, compacted stub count, original bytes and
    ``saved_bytes`` for the run metrics/trace.

    ``pre_hook`` (SI-097) is called at most once per invocation, after the cut
    is known and before anything is rewritten, and only when at least one
    payload will actually be stubbed. It receives one dict with ``turns``,
    ``keep_turns``, ``turns_compacted``, ``cut_index``, ``events`` (the replayed
    copy) and ``names``; an exception is recorded in ``stats`` and never
    aborts compaction. ``stats["pre_hook_calls"]`` reports whether it fired.

    ``post_hook`` (SI-219) is called at most once per invocation, after the
    stubs have replaced the old payloads, and only when at least one payload
    was actually stubbed. It receives one dict with ``turns``, ``keep_turns``,
    ``turns_compacted``, ``compacted``, ``before_bytes``, ``after_bytes``,
    ``cut_index``, ``events`` (the replayed copy) and ``names``; an exception
    is recorded in ``stats`` and never aborts compaction.
    ``stats["post_hook_calls"]`` reports whether it fired.
    """
    kept_events = copy.deepcopy(list(events or []))
    stats = {
        "keep_turns": max(0, int(keep_turns or 0)),
        "turns": 0,
        "turns_compacted": 0,
        "read_keep_turns": 0,
        "compacted": 0,
        "compacted_bytes": 0,
        "stub_bytes": 0,
        "saved_bytes": 0,
        "saved_bytes_by_class": {},
        "history_saved_bytes": {"total": 0, "by_class": {}},
        "trigger": "none",
        "tool_bytes": 0,
        "pre_hook_calls": 0,
        "post_hook_calls": 0,
    }
    if not kept_events or stats["keep_turns"] <= 0:
        return kept_events, stats

    marker = _turn_marker()
    turns = [index for index, event in enumerate(kept_events) if event.get("type") == marker]
    stats["turns"] = len(turns)
    stats["tool_bytes"] = history_tool_bytes(kept_events)
    bytes_trigger = stats["tool_bytes"] > BYTE_TRIGGER_BYTES or (
        len(turns) > BYTE_TRIGGER_EARLY_TURNS
        and stats["tool_bytes"] > BYTE_TRIGGER_EARLY_BYTES
    )
    read_keep = min(READ_ONLY_KEEP_TURNS, stats["keep_turns"])
    stats["read_keep_turns"] = read_keep
    if len(turns) > stats["keep_turns"]:
        slow_cut = turns[len(turns) - stats["keep_turns"]]
        stats["turns_compacted"] = len(turns) - stats["keep_turns"]
    elif len(turns) == stats["keep_turns"]:
        slow_cut = 0
    elif bytes_trigger and len(turns) > BYTE_KEEP_TURNS:
        # Shorter than K: there is no complete K-turn window to protect, so
        # the byte trigger compacts old payloads now while keeping the newest
        # turn intact for the next step.
        early_keep = min(BYTE_KEEP_TURNS, len(turns) - 1)
        slow_cut = turns[len(turns) - early_keep]
        stats["turns_compacted"] = len(turns) - early_keep
    else:
        slow_cut = 0
    if len(turns) > read_keep:
        read_cut = turns[len(turns) - read_keep]
    else:
        read_cut = 0
    if read_cut <= 0 and slow_cut <= 0:
        return kept_events, stats

    tool_names = dict(names or {})
    call_arguments: dict[str, object] = {}
    for event in kept_events[: max(read_cut, slow_cut)]:
        remember_tool(event, tool_names)
        if event.get("type") == "tool.execution_start":
            data = event.get("data")
            if isinstance(data, dict):
                call_id = data.get("toolCallId")
                if call_id:
                    call_arguments[str(call_id)] = data.get("arguments")

    # Collect the stubs first so the pre-hook fires only when context is really
    # about to be lost, and exactly once per invocation (SI-097).
    candidates = []
    for index, event in enumerate(kept_events):
        if event.get("type") != "tool.execution_complete":
            continue
        data = event.get("data")
        if not isinstance(data, dict):
            continue
        result = data.get("result") if isinstance(data.get("result"), dict) else None
        holder = result if result is not None else data
        content = holder.get("content")
        if not isinstance(content, str) or not content:
            continue
        call_id = data.get("toolCallId")
        tool = tool_names.get(str(call_id)) or data.get("toolName")
        arguments = call_arguments.get(str(call_id))
        if arguments is None:
            arguments = data.get("arguments") or data.get("args")
        cls = history_tool_class(tool, arguments)
        cut = read_cut if cls == "read" else slow_cut
        if index >= cut:
            continue
        size = len(content.encode("utf-8"))
        if size < COMPACT_MIN_BYTES:
            continue
        candidates.append((holder, tool, call_id, size, cls))
    if not candidates:
        return kept_events, stats
    stats["trigger"] = "bytes" if bytes_trigger else "turns"

    if pre_hook is not None:
        payload = {
            "turns": stats["turns"],
            "keep_turns": stats["keep_turns"],
            "turns_compacted": stats["turns_compacted"],
            "cut_index": min(cut for cut in (read_cut, slow_cut) if cut > 0),
            "events": kept_events,
            "names": tool_names,
        }
        try:
            pre_hook(payload)
        except Exception as exc:  # a handoff must never abort compaction
            stats["pre_hook_error"] = f"{type(exc).__name__}: {exc}"[:200]
        stats["pre_hook_calls"] = 1

    by_class: dict[str, int] = {}
    for holder, tool, call_id, size, cls in candidates:
        stub = history_stub(tool, call_id, size)
        holder["content"] = stub
        stub_size = len(stub.encode("utf-8"))
        saved = max(0, size - stub_size)
        stats["compacted"] += 1
        stats["compacted_bytes"] += size
        stats["stub_bytes"] += stub_size
        stats["saved_bytes"] += saved
        by_class[cls] = by_class.get(cls, 0) + saved
    by_class_sorted = {key: by_class[key] for key in sorted(by_class)}
    stats["saved_bytes_by_class"] = by_class_sorted
    stats["history_saved_bytes"] = {
        "total": stats["saved_bytes"],
        "by_class": dict(by_class_sorted),
    }
    if post_hook is not None:
        payload = {
            "turns": stats["turns"],
            "keep_turns": stats["keep_turns"],
            "turns_compacted": stats["turns_compacted"],
            "compacted": stats["compacted"],
            "before_bytes": stats["tool_bytes"],
            "after_bytes": history_tool_bytes(kept_events),
            "cut_index": min(cut for cut in (read_cut, slow_cut) if cut > 0),
            "events": kept_events,
            "names": tool_names,
        }
        try:
            post_hook(payload)
        except Exception as exc:  # a post hook must never abort compaction
            stats["post_hook_error"] = f"{type(exc).__name__}: {exc}"[:200]
        stats["post_hook_calls"] = 1
    return kept_events, stats


def budget_history(
    events: list[dict],
    *,
    max_bytes: int,
    spill_dir: str | Path | None = None,
    names: dict[str, str] | None = None,
) -> tuple[list[dict], dict]:
    """Cap total tool-result bytes in a replayed history, evicting oldest first.

    SI-119 is the run-level counterpart to the per-call cap and to
    :func:`compact_history`. Compaction drops tool payloads older than the last
    K turns; this budget applies to what is left, so one giant result early in
    the replay cannot starve every later one. The newest results are kept in
    full and the oldest are replaced by a stub naming a spill file, which means
    the injected copy stays bounded while the answer-bearing tail survives.

    Returns ``(events, stats)``. The input is never mutated and the caller's
    on-disk transcript is untouched, so nothing is lost. ``max_bytes <= 0``
    disables the cap. A failed spill still evicts (the cap must hold) but the
    stub then names no path and ``stats["unresolved_spills"]`` counts it.
    """
    kept_events = copy.deepcopy(list(events or []))
    limit = max(0, int(max_bytes or 0))
    stats = {
        "limit": limit,
        "tool_results": 0,
        "kept_bytes": 0,
        "evicted": 0,
        "evicted_bytes": 0,
        "spill_files": 0,
        "unresolved_spills": 0,
        "spills": [],
    }
    if not kept_events:
        return kept_events, stats
    directory = Path(spill_dir).resolve() if spill_dir else None
    tool_names = dict(names or {})
    for event in kept_events:
        remember_tool(event, tool_names)

    records: list[dict] = []
    total = 0
    for event in kept_events:
        if event.get("type") != "tool.execution_complete":
            continue
        data = event.get("data")
        if not isinstance(data, dict):
            continue
        result = data.get("result") if isinstance(data.get("result"), dict) else None
        holder = result if result is not None else data
        content = holder.get("content")
        if not isinstance(content, str) or not content:
            continue
        size = len(content.encode("utf-8"))
        call_id = data.get("toolCallId")
        tool = tool_names.get(str(call_id)) or data.get("toolName")
        records.append(
            {"holder": holder, "size": size, "tool": tool, "call_id": call_id}
        )
        total += size
    stats["tool_results"] = len(records)
    if limit <= 0 or total <= limit:
        stats["kept_bytes"] = total
        return kept_events, stats

    seq = 0
    for record in records:
        if total <= limit:
            break
        raw = record["holder"]["content"].encode("utf-8")
        seq += 1
        path = _atomic_spill(directory, f"history-{seq}.log", raw)
        stub = evicted_marker(len(raw), path, record["tool"], record["call_id"])
        record["holder"]["content"] = stub
        stub_size = len(stub.encode("utf-8"))
        total -= max(0, len(raw) - stub_size)
        stats["evicted"] += 1
        stats["evicted_bytes"] += len(raw)
        if path:
            stats["spill_files"] += 1
        else:
            stats["unresolved_spills"] += 1
        stats["spills"].append(
            {
                "tool": record["tool"],
                "callId": record["call_id"],
                "bytes": len(raw),
                "spill_path": path,
            }
        )
    stats["kept_bytes"] = total
    return kept_events, stats
