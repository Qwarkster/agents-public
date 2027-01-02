"""Graceful-stop policy (SI-071).

A supervisor stop is a ladder, not a single signal: send **one** SIGTERM per
run, wait a grace window that is strictly shorter than the message lease, then
SIGKILL whatever survived. Every death caused by that ladder -- or observed as
a fatal signal on a child -- is attributed to one fixed ``stop_cause``:

===================  ========================================================
``supervisor_timeout``  the run deadline fired (watchdog / ACP turn timeout)
``loop_guard``          the loop or event-cap guard stopped the run
``external_sigterm``    a SIGTERM (or SIGINT) killed the process
``external_sigkill``    a SIGKILL (or another fatal signal) killed it
``oom``                 the kernel OOM killer took the process
===================  ========================================================

Fatal signals surface as shell exit ``128 + N`` (bash: ``Exit Status``), and
a Python child reports the negated signal number (``-15``). The classification
below handles both so no failure is left as a bare ``128+N`` bucket. Ordinary
agent-reported non-zero exits (for example exit 1 from the agent itself) have
no stop cause; ``classify_exit`` returns ``None`` for them rather than
mislabeling them as signals.

The grace window is configuration, never a constant: ``stop_policy
.grace_seconds`` in ``system/config/org.json``, or ``AGENTS_STOP_GRACE_SECONDS``
as an environment override, clamped to ``[0, lease - 1]`` so the window can
never outlive the lease that keeps the message row alive.
"""

from __future__ import annotations

import json
import os
import re
import signal
import time
from dataclasses import dataclass
from pathlib import Path

SUPERVISOR_TIMEOUT = "supervisor_timeout"
LOOP_GUARD = "loop_guard"
TURN_BUDGET = "turn_budget"
TASK_BUDGET = "task_budget"
EXTERNAL_SIGTERM = "external_sigterm"
EXTERNAL_SIGKILL = "external_sigkill"
OOM = "oom"
#: Not a signal death: the run was suspended or stopped for a queued supervisor
#: restart and resumes in the same session. Stored in ``runs.stop_cause`` and
#: ``result.json`` for restart-interrupted runs so they are not read as failures.
RESTART = "restart"

STOP_CAUSES: tuple[str, ...] = (
    SUPERVISOR_TIMEOUT,
    LOOP_GUARD,
    TURN_BUDGET,
    TASK_BUDGET,
    EXTERNAL_SIGTERM,
    EXTERNAL_SIGKILL,
    OOM,
)

DEFAULT_GRACE_SECONDS = 30
DEFAULT_LEASE_SECONDS = 180
#: Model turns after which a run is warned (N-2) and then stopped (N).
#: 0 or unset disables the budget: no counting, no prompt bytes, no new events.
DEFAULT_TURN_BUDGET = 0
#: Whether the prompt states the caps that can stop the run (turn budget and
#: loop guard). Off by default so an unconfigured org's prompt bytes do not
#: change; a job-mode child cannot be steered after its prompt is written, so
#: the prompt is the only notice such a run can receive.
DEFAULT_NOTICE_IN_PROMPT = False
#: Whether job-mode mid-run notices are queued for the CLI postToolUse hook
#: (``system/cli_plugin``), which returns them to the model as
#: ``additionalContext`` at the next completed tool call. Off by default; with
#: it off those notices stay ``delivery="trace_only"``.
DEFAULT_IN_BAND_NOTICES = False
#: Seconds a queued supervisor restart waits for active runs to checkpoint and
#: end their turn before the graceful SIGTERM ladder takes over. Bounded so a
#: long run can never hold a restart indefinitely. 120s was too short for
#: job-mode runs: the in-band notice only lands at the next postToolUse hook,
#: and observed p90 silence between events is ~164s, so every hourly restart
#: force-stopped active runs at the deadline (33/53 interrupted runs, 18 with
#: only a fallback checkpoint on 2027-01-01). 300s leaves room for one long
#: tool call while still bounding the drain.
DEFAULT_RESTART_GRACE_SECONDS = 300
#: Extra seconds allowed after every active run has checkpointed for its turn
#: to end cleanly before the restart proceeds anyway.
DEFAULT_RESTART_FINISH_GRACE_SECONDS = 15

#: The kernel logs "Out of memory: Killed process ..." (and Chromium/node tend
#: to surface "JavaScript heap out of memory"). Any of these on the run's log
#: outranks the raw 137 exit, which is otherwise indistinguishable from a
#: deliberate SIGKILL.
_OOM_PATTERN = re.compile(
    r"out of memory|oom[-_ ]?kill|killed process .*memory|memoryerror|"
    r"cannot allocate memory|allocation failed",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class StopPolicyConfig:
    """Resolved ladder settings. ``grace_seconds`` is always < ``lease_seconds``."""

    grace_seconds: int = DEFAULT_GRACE_SECONDS
    lease_seconds: int = DEFAULT_LEASE_SECONDS

    def __post_init__(self) -> None:
        try:
            lease = int(self.lease_seconds)
        except (TypeError, ValueError):
            lease = DEFAULT_LEASE_SECONDS
        if lease <= 0:
            lease = DEFAULT_LEASE_SECONDS
        try:
            grace = int(self.grace_seconds)
        except (TypeError, ValueError):
            grace = DEFAULT_GRACE_SECONDS
        # Strictly shorter than the lease: a row must never be reaped by the
        # lease reaper while the supervisor is still inside its grace window.
        grace = max(0, min(grace, lease - 1))
        object.__setattr__(self, "lease_seconds", lease)
        object.__setattr__(self, "grace_seconds", grace)


def _read_block(path: Path | str | None) -> dict:
    if path is None:
        return {}
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    block = data.get("stop_policy") if isinstance(data, dict) else None
    return block if isinstance(block, dict) else {}


def _positive_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return None
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def config_for(settings) -> StopPolicyConfig:
    """Resolve the ladder for a runner/supervisor ``Settings``.

    Precedence: ``stop_policy.grace_seconds`` in the org config, then the
    ``AGENTS_STOP_GRACE_SECONDS`` environment override, then the default.
    ``Settings.org_config_path`` honours ``AGENTS_ORG_CONFIG`` so the policy
    and the runner always read the same registry.
    """
    block = _read_block(getattr(settings, "org_config_path", None))
    grace = _positive_int(block.get("grace_seconds"))
    if grace is None:
        grace = _positive_int(os.environ.get("AGENTS_STOP_GRACE_SECONDS"))
    if grace is None:
        grace = DEFAULT_GRACE_SECONDS
    try:
        lease = int(getattr(settings, "lease_seconds", DEFAULT_LEASE_SECONDS))
    except (TypeError, ValueError):
        lease = DEFAULT_LEASE_SECONDS
    return StopPolicyConfig(grace_seconds=grace, lease_seconds=lease)


def turn_budget_for(settings) -> int:
    """Resolve the model-turn cap for a runner/supervisor ``Settings``.

    Precedence: ``stop_policy.turn_budget`` in the org config, then
    ``AGENTS_TURN_BUDGET``, then disabled (0). A non-positive value means the
    budget is off, which is the default and leaves every run unchanged.
    """
    block = _read_block(getattr(settings, "org_config_path", None))
    turns = _positive_int(block.get("turn_budget"))
    if turns is None:
        turns = _positive_int(os.environ.get("AGENTS_TURN_BUDGET"))
    return turns or DEFAULT_TURN_BUDGET


def _policy_number(settings, key: str, env_key: str, default: int) -> int:
    block = _read_block(getattr(settings, "org_config_path", None))
    value = _positive_int(block.get(key))
    if value is None:
        value = _positive_int(os.environ.get(env_key))
    return default if value is None else value


def restart_grace_seconds(settings) -> int:
    """Bound on waiting for active runs before a queued restart escalates.

    Precedence: ``stop_policy.restart_grace_seconds`` in the org config, then
    ``AGENTS_RESTART_GRACE_SECONDS``, then
    :data:`DEFAULT_RESTART_GRACE_SECONDS`.
    """
    return _policy_number(
        settings,
        "restart_grace_seconds",
        "AGENTS_RESTART_GRACE_SECONDS",
        DEFAULT_RESTART_GRACE_SECONDS,
    )


def restart_finish_grace_seconds(settings) -> int:
    """Extra wait once every active run has checkpointed before restarting."""
    return _policy_number(
        settings,
        "restart_finish_grace_seconds",
        "AGENTS_RESTART_FINISH_GRACE_SECONDS",
        DEFAULT_RESTART_FINISH_GRACE_SECONDS,
    )


def _read_document(path: Path | str | None) -> dict | None:
    if path is None:
        return None
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _doc_turn_budget(doc: object, depth: int = 0) -> int | None:
    """Read one turn-budget number from a process/tick self-report."""
    if not isinstance(doc, dict) or depth > 3:
        return None
    for key in ("turn_budget", "loaded_turn_budget", "limits_turn_budget"):
        turns = _positive_int(doc.get(key))
        if turns is not None:
            return turns
    for key in ("stop_policy", "loaded", "limits", "config", "turn_budget"):
        nested = doc.get(key)
        if not isinstance(nested, dict):
            continue
        turns = _doc_turn_budget(nested, depth + 1)
        if turns is not None:
            return turns
    return None


def _process_env_turn_budget(pid: object) -> int | None:
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return None
    try:
        raw = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return None
    for entry in raw.split(b"\0"):
        if entry.startswith(b"AGENTS_TURN_BUDGET="):
            try:
                value = entry.split(b"=", 1)[1].decode("utf-8", "replace")
            except Exception:
                return None
            return _positive_int(value)
    return None


def loaded_turn_budget(settings) -> dict | None:
    """The turn budget a running process reports holding, or None.

    ``runtime/process.json`` is written at supervisor startup and
    ``runtime/tick.json`` each completed tick. Older files predate the field;
    a missing value means "unknown", never a mismatch. A live pid's
    ``AGENTS_TURN_BUDGET`` and the fixture environment are last-resort
    fallbacks, so an older process holding only an env override is still seen.
    """
    runtime = getattr(settings, "runtime_dir", None)
    state: dict | None = None
    if runtime is not None:
        for name in ("process.json", "tick.json"):
            doc = _read_document(Path(runtime) / name)
            if name == "process.json":
                state = doc
            turns = _doc_turn_budget(doc)
            if turns is not None:
                pid = doc.get("pid") if isinstance(doc, dict) else None
                return {"turn_budget": turns, "source": name, "pid": pid}
    if isinstance(state, dict):
        turns = _process_env_turn_budget(state.get("pid"))
        if turns is not None:
            return {"turn_budget": turns, "source": "process env", "pid": state.get("pid")}
    getter = getattr(settings, "get", None)
    if callable(getter):
        turns = _positive_int(getter("AGENTS_TURN_BUDGET"))
        if turns is not None:
            return {"turn_budget": turns, "source": "environment"}
    return None


def turn_budget_drift(settings) -> dict | None:
    """Return the loaded/config turn-budget mismatch, or None when in sync.

    Read-only: it never writes the registry or the process state. Only an
    explicit ``stop_policy.turn_budget`` in the org config can drift because
    an unset value leaves the budget disabled.
    """
    block = _read_block(getattr(settings, "org_config_path", None))
    configured = _positive_int(block.get("turn_budget"))
    if configured is None:
        return None
    loaded = loaded_turn_budget(settings)
    if loaded is None or loaded["turn_budget"] == configured:
        return None
    return {
        "loaded": loaded["turn_budget"],
        "configured": configured,
        "source": loaded.get("source"),
        "pid": loaded.get("pid"),
    }


def notice_in_prompt(settings) -> bool:
    """Whether ``prompts.build_prompt`` states the run's caps (default off).

    The default job-mode child reads one prompt on stdin and the runner closes
    the pipe, so the mid-run ``session.warning`` events for the turn budget and
    the loop guard are trace evidence, not delivered notices. With this on the
    prompt carries a short ``# Limits`` block naming both caps, which is the
    only notice such a run actually receives. Precedence:
    ``stop_policy.notice_in_prompt`` in the org config, then
    ``AGENTS_STOP_NOTICE_IN_PROMPT``, then off. Only ``1`` and ``true`` enable
    it, so a typo cannot switch it on silently.
    """
    block = _read_block(getattr(settings, "org_config_path", None))
    value = block.get("notice_in_prompt")
    if value is None:
        value = os.environ.get("AGENTS_STOP_NOTICE_IN_PROMPT")
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true"}


def in_band_notices(settings) -> bool:
    """Whether job-mode notices ride the CLI plugin hook (default off).

    A job-mode child cannot be steered through its closed stdin, so the runner
    queues each mid-run notice under ``runtime/out/<run_id>/notices`` and the
    repo-owned plugin loaded with ``--plugin-dir`` returns it to the model as
    ``additionalContext`` on the next ``postToolUse``/``postToolUseFailure``.
    With this on the job path marks those notices ``delivery="steer"`` and
    records each actual hand-off as a ``session.steer`` event; with it off the
    previous ``trace_only`` behaviour is byte-identical. Precedence:
    ``stop_policy.in_band_notices`` in the org config, then
    ``AGENTS_STOP_IN_BAND_NOTICES``, then off. Only ``1`` and ``true`` enable.
    """
    block = _read_block(getattr(settings, "org_config_path", None))
    value = block.get("in_band_notices")
    if value is None:
        value = os.environ.get("AGENTS_STOP_IN_BAND_NOTICES")
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true"}


SUBAGENT_LIFECYCLE_TYPES = frozenset(
    {
        "subagent.started",
        "subagent.completed",
        "subagent.failed",
        "subagent.cancelled",
        "subagent.stopped",
    }
)


def event_agent_id(event: dict) -> str | None:
    """The subagent id an event belongs to, or None for the main agent.

    The CLI's event envelope carries ``agentId`` at the top level for subagent
    events; older or normalized payloads may put the same field in
    ``data.agentId``. ``agentId == ""`` is treated as main.
    """
    if not isinstance(event, dict):
        return None
    candidates = [event.get("agentId")]
    data = event.get("data")
    if isinstance(data, dict):
        candidates.append(data.get("agentId"))
    for value in candidates:
        if value is not None and str(value).strip():
            return str(value).strip()
    return None


def is_subagent_event(event: dict) -> bool:
    """True when an event describes a spawned subagent rather than the main agent.

    A subagent turn carries ``parentToolCallId`` in its data even when the
    agent id is only on the envelope; either marker is enough to keep child
    turns out of the parent's budget.
    """
    if not isinstance(event, dict):
        return False
    if str(event.get("type") or "") in SUBAGENT_LIFECYCLE_TYPES:
        return True
    if event_agent_id(event) is not None:
        return True
    data = event.get("data")
    return isinstance(data, dict) and bool(str(data.get("parentToolCallId") or "").strip())


class TurnBudget:
    """Count model turns and ask the run to wrap up before it is killed.

    A turn starts at ``assistant.turn_start``; when a CLI build emits no turn
    boundary, each completed ``assistant.message`` counts instead. At ``N-2``
    turns the run is told to finish and write a partial result; at ``N`` it is
    stopped with ``stop_cause=turn_budget`` so a result still lands.

    Only the main agent's turns count against ``limit``. A CLI session can
    spawn general-purpose subagents whose event stream interleaves with the
    parent's: their events carry ``agentId`` (and turn events also
    ``parentToolCallId``), ``assistant.message`` from a child never means a
    main turn, and child turnIds restart at 0 per worker. Subagent turns are
    tracked separately (``subagent_turns`` and ``subagent_turns_by_agent``)
    so telemetry and the audit row stay honest without charging the parent's
    limit.

    The budget also tracks in-flight subagents, turns and tool calls so a
    ``turn_budget`` stop can emit terminal closure for everything that was
    still running instead of leaving a tool spinner open.

    ``seed`` (plus the subagent seed fields) lets a resumed run continue the
    cumulative count of a task that a supervisor restart or operator pause
    suspended; see :func:`prior_resumed_turns`. A normal run seeds nothing and
    behaves exactly as before. A seeded budget's wrap-up notice also discloses
    the carried-over share so a resumed run can see how much of its cumulative
    turns came from the interrupted attempt.
    """

    def __init__(
        self,
        turns: int,
        seed: int = 0,
        *,
        seed_subagent_turns: int = 0,
        seed_subagent_turns_by_agent: dict[str, int] | None = None,
    ) -> None:
        self.limit = max(0, int(turns or 0))
        self.seed = max(0, int(seed or 0))
        self.count = self.seed
        self.subagent_turns = max(0, int(seed_subagent_turns or 0))
        self.subagent_turns_by_agent: dict[str, int] = {}
        for agent_key, value in (seed_subagent_turns_by_agent or {}).items():
            try:
                number = int(value or 0)
            except (TypeError, ValueError):
                number = 0
            if number > 0:
                self.subagent_turns_by_agent[str(agent_key)] = number
        self._turn_start_seen = False
        self._open_subagents: dict[str, dict] = {}
        self._open_turns: list[dict] = []
        self._open_tools: dict[str, dict] = {}

    @property
    def enabled(self) -> bool:
        return self.limit > 0

    @property
    def warn_at(self) -> int:
        return max(1, self.limit - 2)

    def wrap_up_text(self) -> str:
        if self.seed > 0:
            attempt_turns = max(0, self.count - self.seed)
            return (
                f"Turn budget: this run has used {self.count} of {self.limit} model turns "
                f"({self.seed} carried over from a prior interrupted attempt; "
                f"{attempt_turns} this attempt). "
                "Stop starting new work and wrap up now: write result.json via "
                "`./agentsctl finish` BEFORE finishing the current step, then end the "
                "run. Unfinished work will be picked up by the next tick."
            )
        return (
            f"Turn budget: this run has used {self.count} of {self.limit} model turns. "
            "Stop starting new work and wrap up now: finish the current step, then "
            "write result.json (status, summary, artifacts, next_actions) and end the "
            "run. Unfinished work will be picked up by the next tick."
        )

    def active_subagents(self) -> list[dict]:
        """Subagents whose ``subagent.started`` has no terminal event yet."""
        return [dict(item) for item in self._open_subagents.values()]

    def _agent_key(self, event: dict) -> str | None:
        agent_id = event_agent_id(event)
        if agent_id is not None:
            return agent_id
        if not is_subagent_event(event):
            return None
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        parent_call = data.get("parentToolCallId")
        return f"parent:{parent_call}" if parent_call else "unknown"

    def _remember_subagent(self, event: dict, kind: str) -> None:
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        agent_key = self._agent_key(event)
        if agent_key is None:
            return
        if kind == "subagent.started":
            call_id = data.get("toolCallId") or data.get("tool_call_id")
            self._open_subagents[agent_key] = {
                "agent_id": agent_key,
                "tool_call_id": call_id,
                "name": data.get("agentName") or data.get("agentType") or "subagent",
                "display_name": data.get("agentDisplayName") or data.get("name"),
            }
        elif kind in {"subagent.completed", "subagent.failed", "subagent.cancelled", "subagent.stopped"}:
            self._open_subagents.pop(agent_key, None)
            call_id = data.get("toolCallId") or data.get("tool_call_id")
            if call_id:
                for key, item in list(self._open_subagents.items()):
                    if item.get("tool_call_id") == call_id:
                        self._open_subagents.pop(key, None)

    def _track_closure_state(self, event: dict, kind: str) -> None:
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        subagent_id = event_agent_id(event)
        if kind in SUBAGENT_LIFECYCLE_TYPES:
            self._remember_subagent(event, kind)
            return
        if kind == "assistant.turn_start":
            turn_id = data.get("turnId")
            self._open_turns.append(
                {
                    "agent_id": subagent_id,
                    "turn_id": None if turn_id is None else str(turn_id),
                    "parent_tool_call_id": data.get("parentToolCallId"),
                }
            )
        elif kind == "assistant.turn_end":
            turn_id = data.get("turnId")
            turn_key = None if turn_id is None else str(turn_id)
            for index in range(len(self._open_turns) - 1, -1, -1):
                item = self._open_turns[index]
                if item.get("agent_id") != subagent_id:
                    continue
                if turn_key is not None and item.get("turn_id") != turn_key:
                    continue
                self._open_turns.pop(index)
                break
        elif kind == "tool.execution_start":
            call_id = data.get("toolCallId") or data.get("tool_call_id")
            if call_id is not None and str(call_id).strip():
                call_key = str(call_id)
                self._open_tools[call_key] = {
                    "tool_call_id": call_key,
                    "tool_name": data.get("toolName") or data.get("tool") or "tool",
                    "agent_id": subagent_id,
                }
        elif kind == "tool.execution_complete":
            call_id = data.get("toolCallId") or data.get("tool_call_id")
            if call_id is not None:
                self._open_tools.pop(str(call_id), None)

    def closure_events(self, reason: str = TURN_BUDGET) -> list[dict]:
        """Terminal events for subagents, turns and tools still open at a stop.

        Emitted before the child is killed so no tool row or subagent is left
        spinning. Each event is marked ``cancelled`` with ``stop_cause``;
        events are drained, so a second call returns an empty list.
        """
        events: list[dict] = []
        label = f"Stopped at {reason}: tool did not complete"

        open_tools = list(self._open_tools.values())
        self._open_tools.clear()
        for tool in open_tools:
            data = {
                "toolCallId": tool["tool_call_id"],
                "toolName": tool["tool_name"],
                "success": False,
                "cancelled": True,
                "stop_cause": reason,
                "result": {"content": label},
            }
            event: dict = {"type": "tool.execution_complete", "data": data}
            if tool.get("agent_id"):
                event["agentId"] = tool["agent_id"]
            events.append(event)

        open_turns = list(self._open_turns)
        self._open_turns.clear()
        for turn in open_turns:
            data = {
                "turnId": turn.get("turn_id"),
                "cancelled": True,
                "stop_cause": reason,
            }
            if turn.get("parent_tool_call_id"):
                data["parentToolCallId"] = turn["parent_tool_call_id"]
            event = {"type": "assistant.turn_end", "data": data}
            if turn.get("agent_id"):
                event["agentId"] = turn["agent_id"]
            events.append(event)

        open_subagents = list(self._open_subagents.values())
        self._open_subagents.clear()
        for subagent in open_subagents:
            data = {
                "toolCallId": subagent.get("tool_call_id"),
                "agentName": subagent.get("name"),
                "agentDisplayName": subagent.get("display_name"),
                "cancelled": True,
                "stop_cause": reason,
            }
            event = {"type": "subagent.completed", "data": data}
            agent_key = subagent.get("agent_id")
            if agent_key and not str(agent_key).startswith(("parent:", "unknown")):
                event["agentId"] = agent_key
            events.append(event)
        return events

    def observe(self, event: dict) -> str | None:
        """Count one model turn; return ``warn`` at N-2, ``stop`` at N, else None.

        Subagent turns are counted separately and never return ``warn``/``stop``.
        """
        if not self.enabled:
            return None
        kind = str(event.get("type") or "")
        self._track_closure_state(event, kind)
        if kind in SUBAGENT_LIFECYCLE_TYPES:
            return None
        if kind not in ("assistant.turn_start", "assistant.message"):
            return None
        agent_key = self._agent_key(event)
        if agent_key is not None:
            if kind == "assistant.turn_start":
                self.subagent_turns += 1
                self.subagent_turns_by_agent[agent_key] = (
                    self.subagent_turns_by_agent.get(agent_key, 0) + 1
                )
            return None
        if kind == "assistant.turn_start":
            self._turn_start_seen = True
        elif not self._turn_start_seen:
            pass
        else:
            return None
        self.count += 1
        if self.count >= self.limit:
            return "stop"
        if self.count >= self.warn_at:
            return "warn"
        return None

    def detail(self) -> dict:
        """Audit/result fields: the main turns, the limit, and any subagent turns."""
        payload: dict = {"turns": self.count, "limit": self.limit}
        if self.subagent_turns:
            payload["subagent_turns"] = self.subagent_turns
            payload["subagent_turns_by_agent"] = dict(self.subagent_turns_by_agent)
        return payload


#: Run statuses whose observed turns carry into a resumed run of the same
#: message. ``restarted`` is the supervisor-restart contract and ``paused`` is
#: the operator pause/resume path; both resume the same task/session.
RESUMED_TURN_STATUSES: tuple[str, ...] = ("restarted", "paused")


def prior_resumed_run_ids(
    conn, message_id: str, excluding_run_id: str | None
) -> list[str]:
    """Ids of restarted/paused runs of a task before the current attempt.

    Shared by turn seeding and token-telemetry seeding so both resume checks
    use one definition of a resumed task.
    """
    if conn is None or not message_id:
        return []
    sql = "SELECT id FROM runs WHERE message_id = ? AND status IN (?, ?)"
    params: list[object] = [str(message_id), *RESUMED_TURN_STATUSES]
    if excluding_run_id:
        sql += " AND id != ?"
        params.append(str(excluding_run_id))
    sql += " ORDER BY started_at, id"
    try:
        rows = conn.execute(sql, tuple(params)).fetchall()
    except Exception:
        return []
    run_ids: list[str] = []
    for row in rows:
        try:
            value = row[0]
        except Exception:
            continue
        if value:
            run_ids.append(str(value))
    return run_ids


#: Backwards-compatible alias for callers/tests using the old private name.
_prior_resumed_run_ids = prior_resumed_run_ids


def _stored_turn_event(row_type: str, payload, agent_id) -> dict:
    event: object = None
    if payload:
        try:
            event = json.loads(payload)
        except (TypeError, ValueError):
            event = None
    if not isinstance(event, dict):
        event = {}
    event["type"] = str(row_type or "")
    if agent_id and event_agent_id(event) is None:
        event = {**event, "agentId": str(agent_id)}
    return event


def prior_resumed_turns(
    conn, message_id: str, *, excluding_run_id: str | None = None
) -> dict:
    """Cumulative turns already observed by restarted/paused runs of a task.

    Seeds the resumed run's :class:`TurnBudget` from durable ``events`` rows of
    earlier suspended runs of the same message, never from in-memory state, so
    the count survives the supervisor process restart itself. Each prior run is
    folded with the same ``observe`` rules as a live run: only main-agent turns
    count, subagent turns stay separate, and a CLI build without turn
    boundaries keeps the ``assistant.message`` fallback. Scoped to one message,
    so normal runs (no prior restarted/paused run) and child tasks are no-ops.

    Returns ``{"turns", "subagent_turns", "subagent_turns_by_agent"}``; a
    database read error counts as zero and never fails a run.
    """
    seed: dict = {"turns": 0, "subagent_turns": 0, "subagent_turns_by_agent": {}}
    for prior_run_id in prior_resumed_run_ids(conn, message_id, excluding_run_id):
        try:
            rows = conn.execute(
                "SELECT type, payload, agent_id FROM events"
                " WHERE run_id = ? AND type IN ('assistant.turn_start', 'assistant.message')"
                " ORDER BY seq",
                (prior_run_id,),
            ).fetchall()
        except Exception:
            continue
        counter = TurnBudget(1_000_000_000)
        for row in rows:
            try:
                row_type = str(row[0] or "")
                payload = row[1]
                agent_id = row[2]
            except Exception:
                continue
            counter.observe(_stored_turn_event(row_type, payload, agent_id))
        seed["turns"] += counter.count
        seed["subagent_turns"] += counter.subagent_turns
        by_agent = seed["subagent_turns_by_agent"]
        for agent_key, value in counter.subagent_turns_by_agent.items():
            by_agent[agent_key] = by_agent.get(agent_key, 0) + value
    return seed


def signal_signum(exit_code: int | None) -> int | None:
    """Return the fatal signal behind an exit code, or None for a plain exit.

    Accepts both shell convention (``128 + N``) and Python's wait status
    (``-N``), because a job backend reports the former and an ACP child the
    latter.
    """
    if exit_code is None:
        return None
    try:
        code = int(exit_code)
    except (TypeError, ValueError):
        return None
    if code < 0:
        return -code
    if code > 128:
        return code - 128
    return None


def _cause_for_signum(signum: int) -> str:
    if signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        return EXTERNAL_SIGTERM
    # SIGKILL and every other fatal signal (SIGSEGV, SIGABRT, ...) are an
    # ungraceful stop; the enum has no finer bucket for them.
    return EXTERNAL_SIGKILL


def classify_exit(
    exit_code: int | None,
    *,
    timed_out: bool = False,
    loop_guard: bool = False,
    turn_budget: bool = False,
    task_budget: bool = False,
    log_text: str = "",
) -> str | None:
    """Attribute one run death to a ``stop_cause`` (or None for a plain exit).

    The explicit causes win over the raw code: a timeout or guard stop that
    happened to end in SIGKILL is still ``supervisor_timeout``/``loop_guard``.
    OOM evidence wins over SIGKILL because the kernel's kill *is* a SIGKILL.
    """
    if timed_out:
        return SUPERVISOR_TIMEOUT
    if loop_guard:
        return LOOP_GUARD
    if turn_budget:
        return TURN_BUDGET
    if task_budget:
        return TASK_BUDGET
    signum = signal_signum(exit_code)
    if signum is None:
        return None
    if _OOM_PATTERN.search(log_text or ""):
        return OOM
    return _cause_for_signum(signum)


def graceful_stop(
    procs,
    grace_seconds: int,
    *,
    signal_fn,
    sleep=time.sleep,
    clock=time.monotonic,
    alive_fn=None,
    kill_wait_seconds: float = 5.0,
) -> dict[int, str]:
    """Run the one-SIGTERM / grace / SIGKILL ladder over ``procs``.

    Returns ``{pid: stop_cause}`` for every process signalled. ``signal_fn`` is
    injected (``runner.terminate_process`` in production) so the ladder can be
    tested without real processes. The grace window is bounded on the wall
    clock and is never allowed to exceed the caller's (lease-clamped) value.

    ``alive_fn`` lets the caller include surviving process-group members (the
    node wrapper can exit before its native child). After SIGKILL the ladder
    waits a bounded ``kill_wait_seconds`` for those members to die, so a
    supervisor restart cannot resume the same session while the old Copilot
    child still holds its lock.
    """
    procs = list(procs)
    alive = alive_fn if alive_fn is not None else (lambda proc: proc.poll() is None)
    causes: dict[int, str] = {}
    for proc in procs:
        signal_fn(proc.pid, signal.SIGTERM)
        causes[proc.pid] = EXTERNAL_SIGTERM
    deadline = clock() + max(0, int(grace_seconds))
    while procs and any(alive(proc) for proc in procs):
        remaining = deadline - clock()
        if remaining <= 0:
            break
        sleep(min(0.1, remaining))
    for proc in procs:
        if alive(proc):
            signal_fn(proc.pid, signal.SIGKILL)
            causes[proc.pid] = EXTERNAL_SIGKILL
    wait = max(0.0, float(kill_wait_seconds or 0.0))
    if wait:
        kill_deadline = clock() + wait
        while procs and any(alive(proc) for proc in procs):
            remaining = kill_deadline - clock()
            if remaining <= 0:
                break
            sleep(min(0.1, remaining))
    return causes
