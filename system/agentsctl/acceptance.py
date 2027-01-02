"""SI-084: optional executed acceptance check for a done result.

A task may carry ``acceptance_command`` in its refs (the scheduler copies it
from a schedule spec). When it is unset callers skip this module entirely, so
the run stays byte-identical: no subprocess, no audit row, no result key.

SI-127 also reuses :func:`run` for the agent-supplied ``result.verify``, and
SI-187 reuses it for the one feedback rerun after a failed verify. Both
commands execute under bash when it is installed (``bash -c``) and fall back
to POSIX ``/bin/sh`` otherwise, so bash syntax such as process substitution
does not fail a valid result on hosts that have bash.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import time
from typing import Any

DEFAULT_TIMEOUT = 600
TAIL_LIMIT = 2000


def shell_path() -> str | None:
    """Return bash's absolute path when available, else None (POSIX sh)."""
    for candidate in ("/bin/bash", "/usr/bin/bash"):
        if os.access(candidate, os.X_OK):
            return candidate
    return shutil.which("bash")


def command_from(refs: Any) -> str | None:
    """Return the configured command, or None when unset/blank."""
    if not isinstance(refs, dict):
        return None
    value = refs.get("acceptance_command")
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value or None


def run(command: str, cwd: Any, timeout: int = DEFAULT_TIMEOUT) -> dict:
    """Run ``command`` in ``cwd`` and describe the outcome.

    A timeout or a spawn failure is reported as a non-zero exit code so the
    caller has one uniform failure shape.
    """
    started = time.monotonic()
    timed_out = False
    try:
        proc = subprocess.run(
            command,
            shell=True,
            executable=shell_path(),
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        exit_code = proc.returncode
        output = (proc.stdout or "") + (proc.stderr or "")
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        exit_code = 124
        stdout = exc.stdout if isinstance(exc.stdout, str) else ""
        stderr = exc.stderr if isinstance(exc.stderr, str) else ""
        output = stdout + stderr
    except OSError as exc:
        exit_code = 127
        output = str(exc)
    return {
        "command": command,
        "exit_code": exit_code,
        "timed_out": timed_out,
        "duration_ms": int((time.monotonic() - started) * 1000),
        "output_tail": output[-TAIL_LIMIT:],
    }


def feedback_prompt(command: str, outcome: dict) -> str:
    """One turn's prompt naming the failed command, its exit code and output."""
    tail = (outcome.get("output_tail") or "").strip()
    return (
        "The acceptance command for this task failed, so the done result was "
        "not accepted.\n"
        f"command: {command}\n"
        f"exit code: {outcome.get('exit_code')}\n"
        "output (tail):\n"
        f"{tail or '(no output)'}\n\n"
        "Fix the cause now. Keep working in the same worktree, make the "
        "acceptance command pass, and write result.json again. You get one "
        "feedback turn; a second failure ends the run as failed."
    )


def verify_feedback_prompt(command: str, outcome: dict) -> str:
    """One turn's prompt for a failed result.verify command (SI-187)."""
    tail = (outcome.get("output_tail") or "").strip()
    return (
        "The verify command for this run failed, so the done result was "
        "not accepted.\n"
        f"command: {command}\n"
        f"exit code: {outcome.get('exit_code')}\n"
        "output (tail):\n"
        f"{tail or '(no output)'}\n\n"
        "Note: verify runs in a sanitized environment without agent-shell "
        "variables such as AGENTS_CONCISE, so agentsctl read verbs print "
        "their detailed (non-concise) format unless --json, --concise or "
        "--full is passed; use --json for state assertions.\n\n"
        "Fix the cause now. Keep working in the same worktree, make the "
        "verify command pass, and write result.json again with the fixed "
        "verify command. You get one feedback turn; a second failure ends "
        "the run as failed."
    )


def record(outcome: dict) -> dict:
    """The stable subset stored in result.json."""
    record = {
        "command": outcome.get("command"),
        "exit_code": outcome.get("exit_code"),
        "attempts": outcome.get("attempts", 1),
        "duration_ms": outcome.get("duration_ms"),
        "timed_out": bool(outcome.get("timed_out")),
    }
    if outcome.get("first_exit_code") is not None:
        record["first_exit_code"] = outcome["first_exit_code"]
    return record
