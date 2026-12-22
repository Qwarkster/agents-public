"""WIP checkpoint commits (SI-098).

A run whose edits land in a private worktree can be killed (SIGTERM, provider
error) between tool calls and leave its file work uncommitted. With
``limits.wip_checkpoints`` on (or ``AGENTS_WIP_CHECKPOINTS=1``), the runner
commits the private worktree after each successful write/edit::

    wip(<run_id>): <n> files

The commit is local only -- nothing here pushes or touches a remote -- and its
hash is written to ``events.jsonl`` as a ``wip.checkpoint`` line so
``agentsctl runs explain <id>`` can surface it. The flag is off by default, and
when off the tracker makes no git call and writes no trace line.

Only a private worktree (``agents/<agent>/worktrees/<task>``) is committed to;
the shared org checkout, project checkouts and project worktrees are never
touched.
"""

from __future__ import annotations

from pathlib import Path

from . import hooks as hooks_store, worktree

ENV_FLAG = "AGENTS_WIP_CHECKPOINTS"
LIMITS_KEY = "wip_checkpoints"


def enabled(settings, limits: dict | None) -> bool:
    """The checkpoint flag: env override wins, else ``limits.wip_checkpoints``."""
    raw = settings.get(ENV_FLAG) if settings is not None else None
    if raw is not None and str(raw).strip() != "":
        return settings.get_bool(ENV_FLAG, False)
    try:
        return int((limits or {}).get(LIMITS_KEY) or 0) > 0
    except (TypeError, ValueError):
        return False


class Checkpoints:
    """Turn successful write/edit completions into local WIP commits.

    Disabled instances do nothing and never touch git or the trace. A failure
    anywhere in the checkpoint path is swallowed: a checkpoint must never break
    the run.
    """

    def __init__(self, settings, limits: dict | None, run_id: str, cwd: Path, trace=None) -> None:
        self.enabled = enabled(settings, limits)
        self.settings = settings
        self.run_id = str(run_id)
        self.cwd = Path(cwd)
        self.trace = trace
        self.pending: dict[str, dict] = {}

    # -- event intake ----------------------------------------------------
    def observe_start(self, event: dict, tool_names: dict[str, str]) -> None:
        """Remember an edit call's target until its completion event."""
        if not self.enabled:
            return
        data = event.get("data") if isinstance(event, dict) else None
        if not isinstance(data, dict):
            return
        call_id = data.get("toolCallId") or data.get("tool_call_id")
        if not call_id:
            return
        target = self._target(data, tool_names)
        if target is None:
            self.pending.pop(str(call_id), None)
            return
        self.pending[str(call_id)] = target

    def observe_complete(self, event: dict, tool_names: dict[str, str]) -> dict | None:
        """Commit the worktree an edit touched; ``None`` when nothing ran."""
        if not self.enabled:
            return None
        data = event.get("data") if isinstance(event, dict) else None
        if not isinstance(data, dict):
            return None
        call_id = data.get("toolCallId") or data.get("tool_call_id")
        target = self.pending.pop(str(call_id), None) if call_id else None
        if target is None:
            target = self._target(data, tool_names)
        if target is None or hooks_store.tool_call_failed(event):
            return None
        return self._commit(target.get("path"))

    # -- internals -------------------------------------------------------
    def _target(self, data: dict, tool_names: dict[str, str]) -> dict | None:
        call_id = data.get("toolCallId") or data.get("tool_call_id")
        tool = (tool_names or {}).get(str(call_id)) if call_id else None
        tool = str(tool or data.get("toolName") or data.get("name") or "")
        arguments = data.get("arguments") or data.get("rawInput") or data.get("raw_input")
        target = hooks_store.edit_target(tool, arguments, source_only=False)
        if target is not None:
            return target
        # A patch-style edit carries no path; the run's cwd is its worktree.
        if tool in hooks_store.EDIT_TOOL_NAMES:
            return {"path": None, "operation": "edit"}
        return None

    def _commit(self, path: str | None) -> dict | None:
        try:
            target = Path(path).expanduser() if path else self.cwd
            if not target.is_absolute():
                target = self.cwd / target
            root = worktree.private_checkout(self.settings, target)
            if root is None:
                return None
            branch = f"agent/{root.parent.parent.name}/{root.name}"
            result = worktree.checkpoint(root, self.run_id, branch=branch)
            if result is None:
                return None
            if self.trace is not None:
                self.trace.record_wip(result)
            return result
        except Exception:
            # A checkpoint is best-effort; the tool call and the run continue.
            return None
