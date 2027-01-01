"""Early in-run notice when result.json is ``done`` without a ``verify``.

In enforce mode the supervisor rejects a ``done`` repo-work result with no
top-level ``verify`` command and reopens the session for a repair turn. The
file is already on disk after the write, so this observer reads it after each
completed tool call and queues one nudge through the existing in-band notice
path. The agent can add the command in the same turn instead of backtracking
after the supervisor rejects the result.

The observer emits at most one hint per run and only when the write changed
the file; a checkpoint, a non-``done`` status or a result that already carries
a verify command is ignored.
"""

from __future__ import annotations

import json
from pathlib import Path

from . import result_guard

NUDGE = (
    'result.json: status is "done" but it has no top-level "verify" command. '
    "The supervisor rejects a done result without one and reopens the session "
    'for a repair turn. Add `"verify": "<runnable shell command>"` now (or rerun '
    "`./agentsctl finish --status done --summary ... --verify '<cmd>'`). Any run "
    "whose cwd is inside a git checkout or worktree - the org root included - "
    "counts as repo work, so reports and standalone runs need it too."
)


class VerifyNudge:
    """One-shot observer for a ``done`` result missing ``verify``."""

    def __init__(self, result_path, *, enabled: bool = True):
        self.result_path = Path(result_path)
        self.enabled = bool(enabled)
        self.hints = 0
        self._signature: tuple[int, int] | None = None

    def observe_complete(self, event) -> str | None:
        """Return the nudge once a changed result.json is done without verify."""
        if not self.enabled or self.hints:
            return None
        if not isinstance(event, dict) or event.get("type") != "tool.execution_complete":
            return None
        try:
            stat = self.result_path.stat()
        except OSError:
            return None
        signature = (stat.st_mtime_ns, stat.st_size)
        if signature == self._signature:
            return None
        self._signature = signature
        try:
            data = json.loads(self.result_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict) or data.get("checkpoint"):
            return None
        if not result_guard.missing_verify_for_done(data):
            return None
        self.hints += 1
        return NUDGE
