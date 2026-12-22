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


class TurnBudget:
    """Count model turns and ask the run to wrap up before it is killed.

    A turn starts at ``assistant.turn_start``; when a CLI build emits no turn
    boundary, each completed ``assistant.message`` counts instead. At ``N-2``
    turns the run is told to finish and write a partial result; at ``N`` it is
    stopped with ``stop_cause=turn_budget`` so a result still lands.
    """

    def __init__(self, turns: int) -> None:
        self.limit = max(0, int(turns or 0))
        self.count = 0
        self._turn_start_seen = False

    @property
    def enabled(self) -> bool:
        return self.limit > 0

    @property
    def warn_at(self) -> int:
        return max(1, self.limit - 2)

    def wrap_up_text(self) -> str:
        return (
            f"Turn budget: this run has used {self.count} of {self.limit} model turns. "
            "Stop starting new work and wrap up now: finish the current step, then "
            "write result.json (status, summary, artifacts, next_actions) and end the "
            "run. Unfinished work will be picked up by the next tick."
        )

    def observe(self, event: dict) -> str | None:
        """Count one model turn; return ``warn`` at N-2, ``stop`` at N, else None."""
        if not self.enabled:
            return None
        kind = str(event.get("type") or "")
        if kind == "assistant.turn_start":
            self._turn_start_seen = True
        elif kind == "assistant.message" and not self._turn_start_seen:
            pass
        else:
            return None
        self.count += 1
        if self.count >= self.limit:
            return "stop"
        if self.count >= self.warn_at:
            return "warn"
        return None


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
) -> dict[int, str]:
    """Run the one-SIGTERM / grace / SIGKILL ladder over ``procs``.

    Returns ``{pid: stop_cause}`` for every process signalled. ``signal_fn`` is
    injected (``runner.terminate_process`` in production) so the ladder can be
    tested without real processes. The grace window is bounded on the wall
    clock and is never allowed to exceed the caller's (lease-clamped) value.
    """
    procs = list(procs)
    causes: dict[int, str] = {}
    for proc in procs:
        signal_fn(proc.pid, signal.SIGTERM)
        causes[proc.pid] = EXTERNAL_SIGTERM
    deadline = clock() + max(0, int(grace_seconds))
    while procs and any(proc.poll() is None for proc in procs):
        remaining = deadline - clock()
        if remaining <= 0:
            break
        sleep(min(0.1, remaining))
    for proc in procs:
        if proc.poll() is None:
            signal_fn(proc.pid, signal.SIGKILL)
            causes[proc.pid] = EXTERNAL_SIGKILL
    return causes
