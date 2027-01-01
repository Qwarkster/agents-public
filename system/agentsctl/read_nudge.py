"""SI-126: post-tool nudges from repeated bash file reads to ``view``/``grep``.

Agents often answer a question with a cluster of bash reads
(``sed -n`` -> ``grep`` -> ``sed -n``) where one ``view`` call on the same
file would do. This module counts *consecutive* bash read calls and returns a
hint on the second one; a non-read tool (``view``, an edit, a test command)
resets the count, so a one-off read never produces a hint.

A single one-shot hint was ignored most of the time, so the observer allows a
few hints per run (``max_hints=3``) with a turn cooldown (``cooldown_turns=1``
when the stream carries ``turnId``): at most one hint per turn, and the read
cluster resets after each hint. The hint is advisory and injected after a tool
completes. Detection is deliberately narrow: only bash commands whose first
meaningful verb reads a file count, and an in-place ``sed``/``perl`` or a write
redirect never does.
"""

from __future__ import annotations

import json
import re

#: Hint text; points at the ``view`` slice tool and the native ``grep`` tool.
NUDGE = (
    "Read cluster: repeated bash file reads in a row. Prefer the `view` tool "
    "with `view_range` for `view(path, view_range)` slices, or the `grep` tool "
    "for searches: one call returns the file with line numbers and saves steps."
)

#: Verbs that read rather than mutate. ``sed``/``grep`` are the observed case;
#: ``cat``/``head``/``tail`` are the same habit in a different spelling.
READ_VERBS = frozenset(
    {"sed", "grep", "egrep", "fgrep", "rg", "ripgrep", "ag", "ack", "cat", "head", "tail", "nl", "less", "more"}
)

#: Segments that only locate the command and never count as the read itself.
SKIP_LEAD = frozenset({"cd", "export", "set", "true", "source", "."})

_WRITE_REDIRECT = re.compile(r"(?<![0-9&])>{1,2}(?!&)")
_MUTATING = re.compile(r"(?:^|\s)(?:tee|cp|mv|rm|install|dd)(?:\s|$)")
_ENV_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def command_from(arguments) -> str:
    """The shell command carried by a tool call's arguments, or ``""``."""
    if isinstance(arguments, str):
        text = arguments.strip()
        if not text:
            return ""
        try:
            parsed = json.loads(text)
        except ValueError:
            return text
        return command_from(parsed)
    if isinstance(arguments, dict):
        for key in ("command", "cmd"):
            value = arguments.get(key)
            if isinstance(value, str):
                return value.strip()
    return ""


def _first_segment(command: str) -> list[str]:
    """Tokens of the first meaningful segment of a chained command."""
    for segment in re.split(r"&&|\|\||[;|]", command):
        tokens = segment.strip().split()
        while tokens:
            if _ENV_ASSIGN.match(tokens[0]):
                tokens.pop(0)
            elif tokens[0] == "cd":
                tokens = tokens[2:]
            elif tokens[0] in SKIP_LEAD:
                tokens.pop(0)
            else:
                break
        if tokens:
            return tokens
    return []


def is_read_command(command: str) -> bool:
    """Whether ``command`` is a bash file read rather than a write or a run."""
    text = (command or "").strip()
    if not text:
        return False
    if _WRITE_REDIRECT.search(text) or _MUTATING.search(text):
        return False
    tokens = _first_segment(text)
    if not tokens:
        return False
    verb = tokens[0].rsplit("/", 1)[-1]
    if verb not in READ_VERBS:
        return False
    if verb == "sed" and any(
        token == "--in-place"
        or (token.startswith("-") and not token.startswith("--") and "i" in token)
        for token in tokens[1:]
    ):
        return False
    return True


class ReadNudge:
    """Count consecutive bash reads and emit bounded, cooldown-spaced hints."""

    def __init__(
        self,
        threshold: int = 2,
        max_hints: int = 3,
        cooldown_turns: int = 1,
    ) -> None:
        self.threshold = max(2, int(threshold))
        self.max_hints = max(0, int(max_hints))
        self.cooldown_turns = max(0, int(cooldown_turns))
        self.consecutive = 0
        self.hints = 0
        self.turns_seen = 0
        self._turn_key: object | None = None
        self._last_hint_turn: int | None = None

    def _note_turn(self, data: dict) -> None:
        """Track distinct turns so a hint cannot repeat within one turn."""
        key = data.get("turnId")
        if key is None:
            key = data.get("turn")
        if key is None or key == "":
            return
        if self._turn_key is None:
            self._turn_key = key
            self.turns_seen = 1
        elif key != self._turn_key:
            self._turn_key = key
            self.turns_seen += 1

    def _cooldown_ready(self) -> bool:
        if self._last_hint_turn is None:
            return True
        if self._turn_key is None:
            return True
        return self.turns_seen - self._last_hint_turn >= self.cooldown_turns

    def observe_start(self, event: dict, tool_names: dict[str, str], pending: dict[str, bool]) -> None:
        """Remember whether a starting tool call is a bash file read."""
        if not isinstance(event, dict) or event.get("type") != "tool.execution_start":
            return
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        self._note_turn(data)
        call_id = data.get("toolCallId") or data.get("tool_call_id")
        if not call_id:
            return
        tool = tool_names.get(str(call_id)) or data.get("toolName") or data.get("name")
        command = command_from(data.get("arguments") or data.get("rawInput"))
        if str(tool or "") == "bash" and is_read_command(command):
            pending[str(call_id)] = True
        else:
            pending.pop(str(call_id), None)

    def observe_complete(
        self, event: dict, tool_names: dict[str, str], pending: dict[str, bool]
    ) -> str | None:
        """Return the nudge once the threshold is reached, else None."""
        if not isinstance(event, dict) or event.get("type") != "tool.execution_complete":
            return None
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        self._note_turn(data)
        call_id = data.get("toolCallId") or data.get("tool_call_id")
        is_read = pending.pop(str(call_id), False) if call_id else False
        if not is_read and call_id:
            # Some streams omit the start event: fall back to the completion args.
            tool = tool_names.get(str(call_id)) or data.get("toolName") or data.get("name")
            command = command_from(data.get("arguments") or data.get("rawInput"))
            is_read = str(tool or "") == "bash" and is_read_command(command)
        if not is_read:
            self.consecutive = 0
            return None
        self.consecutive += 1
        if (
            self.consecutive >= self.threshold
            and self.hints < self.max_hints
            and self._cooldown_ready()
        ):
            self.hints += 1
            self._last_hint_turn = (
                self.turns_seen if self._turn_key is not None else None
            )
            self.consecutive = 0
            return NUDGE
        return None
