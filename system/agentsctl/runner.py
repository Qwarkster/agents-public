"""Run one inbox message as a headless Copilot CLI job.

Responsibilities: build the argv, stream and persist events, enforce the timeout,
recover the structured result, update memory/journal, delegate follow-ups, notify.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import queue
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import acceptance, acp, cli_notices, codex_runner, chain_guard, context_budget, db, delegation_budget, deviation, dispatch_routing, expansion_profile, routing, gates, handoff_caps, join, hooks as hooks_store, inbox, location, metrics_shared, notifier, outbox, pause, project_scope, project_setup, proctitle, read_nudge as read_nudge_store, replay as replay_store, result_guard, runlog, shadow, skills as skills_store, stop_loss, stop_policy, task_budget, tiers, trace as trace_store, untrusted, verify_nudge as verify_nudge_store, version_pin, wip as wip_store, worktree as worktree_store, restart as restart_mod, restart_resume
from .subject import reply_subject, subject_title
from . import runner_router
from . import memory as memory_store
from .config import AgentConfig, ConfigError, Org, ProjectConfig, ProviderOverride, Settings
from .models import AgentResult, Envelope, ValidationError
from . import prompt_blocks
from .prompts import build_prompt

EVENT_PAYLOAD_LIMIT = db.EVENT_PAYLOAD_LIMIT
# The single result repair attempt is a short rewrite, never a second full run.
RESULT_REPAIR_TIMEOUT = 300
DEFAULT_SECRETS = "COPILOT_PROVIDER_API_KEY,AGENTS_SMTP_PASSWORD,AGENTS_IMAP_PASSWORD"
# Providers that reject a replayed conversation without its thinking blocks (DeepSeek
# via the Anthropic-compatible endpoint) surface this on session resume.
REPLAY_ERROR_MARKERS = (
    "content[].thinking",
    "must be passed back",
    "thinking mode",
    # A run that was force-killed can leave the native session disposed; resuming
    # it fails immediately and the retry must start a fresh conversation instead.
    "after disposal",
    "disposal has started",
    "native session",
    "epipe",
)

# Copilot CLI reports this when --resume names a session it no longer has.
MISSING_SESSION_MARKERS = (
    "no session, task, or name matched",
    "no session matched",
    "no such session",
    "session not found",
    "could not find session",
)

# Copilot CLI refuses to attach a second process to a session that is still
# live. The fix is a fresh session under the same message, not a hard failure.
# The session word is required so agent prose ("port already in use") in the
# log tail cannot trigger a reset.
_SESSION_IN_USE_RE = re.compile(
    r"sessioninusee|session\b[^\n]{0,60}\b(?:is\s+)?(?:already\s+)?in\s+use",
    re.I,
)
SESSION_IN_USE_CAUSE = "session already in use; starting fresh"
SESSION_IN_USE_ACTION = "run.session_in_use"
#: Config override for SI-116: an operator can stop SIGTERM requeue/resume.
SIGTERM_RESUME_ENV = "AGENTS_SIGTERM_RESUME"
SIGTERM_RESUME_REASON = "external_sigterm"
#: Seconds a pause request waits for a graceful child exit before SIGKILL.
PAUSE_KILL_GRACE_SECONDS = 10.0



@dataclass
class RunOutcome:
    run_id: str
    status: str
    message_state: str
    result: AgentResult
    exit_code: int | None
    error: str | None
    transcript_path: Path


# ---------------------------------------------------------------------------
# Command construction
# ---------------------------------------------------------------------------


def is_replay_error(text: str | None) -> bool:
    haystack = (text or "").lower()
    return any(marker in haystack for marker in REPLAY_ERROR_MARKERS)


def is_missing_session_error(text: str | None) -> bool:
    haystack = (text or "").lower()
    return any(marker in haystack for marker in MISSING_SESSION_MARKERS)


def is_session_in_use(text: str | None) -> bool:
    """Whether ``text`` carries the CLI's live-session rejection."""
    return bool(_SESSION_IN_USE_RE.search(text or ""))


# Narrower than REPLAY_ERROR_MARKERS: only the provider rejecting replayed
# thinking blocks. Dropping the session is the fix, so a retry must not resume.
THINKING_400_MARKERS = ("content[].thinking", "must be passed back")
# The reset names the cause in the message error; the raw tail moves to the
# session.reset audit detail, capped so one failure cannot bloat the row.
THINKING_400_CAUSE = "provider 400: thinking blocks were not passed back"
THINKING_400_TAIL_CHARS = 2_000
# One recorded 400 payload buys one fresh-session recovery attempt per message;
# a second identical rejection is not retried again.
THINKING_RECOVERY_ACTION = "run.thinking_recovery"
THINKING_RECOVERY_EXHAUSTED_ACTION = "run.thinking_recovery_exhausted"
THINKING_RECOVERY_PAYLOAD_CHARS = 600
LOG_TAIL_BYTES = 65_536


def is_thinking_400(text: str | None) -> bool:
    haystack = (text or "").lower()
    return any(marker in haystack for marker in THINKING_400_MARKERS)


def thinking_recovery_attempts(conn, message_id: str) -> int:
    """How many fresh-session recoveries a message has already been granted."""
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM audit WHERE action = ?"
        " AND json_extract(detail_json, '$.message_id') = ?",
        (THINKING_RECOVERY_ACTION, message_id),
    ).fetchone()
    return int(row["n"]) if row is not None else 0


def session_in_use_recovery_attempts(conn, message_id: str) -> int:
    """How many live-session recoveries a message has already been granted."""
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM audit WHERE action = ?"
        " AND json_extract(detail_json, '$.message_id') = ?",
        (SESSION_IN_USE_ACTION, message_id),
    ).fetchone()
    return int(row["n"]) if row is not None else 0


def thinking_400_payload(conn, message_id: str) -> str | None:
    """Newest recorded text that carries the thinking-block 400.

    The 400 reaches the transcript's ``session.error`` event, never the exit-1
    error (a truncated log tail), so the event payload is captured for the
    ``run.thinking_recovery`` audit row.
    """
    run = conn.execute(
        "SELECT id, error FROM runs WHERE message_id = ?"
        " ORDER BY started_at DESC LIMIT 1",
        (message_id,),
    ).fetchone()
    if run is None:
        return None
    for event in conn.execute(
        "SELECT payload FROM events WHERE run_id = ? AND type = 'session.error'"
        " ORDER BY seq DESC LIMIT 20",
        (run["id"],),
    ):
        if is_thinking_400(event["payload"]):
            return (event["payload"] or "")[:THINKING_RECOVERY_PAYLOAD_CHARS]
    if is_thinking_400(run["error"]):
        return (run["error"] or "")[:THINKING_RECOVERY_PAYLOAD_CHARS]
    return None


# A failed run's ``runs.error`` is a truncated stdout mirror, so the provider
# message lives only in these events. Store it as an ``runs.error`` suffix to
# make a dead row self-explaining and a provider-failure rate one query.
PROVIDER_FAILURE_EVENT_TYPES = ("session.error", "model.call_failure")
PROVIDER_FAILURE_MAX_CHARS = 400


def _provider_failure_message(event_type: str, payload: str | None) -> str | None:
    """One-line provider failure text from a stored event payload."""
    try:
        event = json.loads(payload or "{}")
    except (TypeError, ValueError):
        return None
    data = event.get("data") if isinstance(event, dict) else None
    if not isinstance(data, dict):
        return None
    message = data.get("message") or data.get("errorMessage")
    if isinstance(message, str):
        # model.call_failure carries the provider body as a JSON string.
        try:
            inner = json.loads(message)
        except (TypeError, ValueError):
            inner = None
        if isinstance(inner, dict) and isinstance(inner.get("message"), str):
            message = inner["message"]
    status = data.get("statusCode")
    if not isinstance(message, str) or not message.strip():
        if status is None:
            return None
        message = "request rejected"
    text = " ".join(message.split())
    if status is not None and str(status) not in text:
        text = f"{status} {text}"
    return f"{event_type}: {text}"[:PROVIDER_FAILURE_MAX_CHARS]


def session_failure_detail(
    conn, run_id: str, *, after_id: int | None = None
) -> str | None:
    """Last terminal provider failure for ``run_id`` from its stored events.

    ``session.error`` ends the session, so it wins over a ``model.call_failure``
    the CLI may have retried past. Neither event carries the agent: only the
    ``runs`` row does, which is why this text belongs in ``runs.error``.
    ``after_id`` restricts the lookup to events inserted after a fallback
    attempt started, so an earlier failure cannot be misread as its verdict.
    """
    if not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'events'"
    ).fetchone():
        return None
    for event_type in PROVIDER_FAILURE_EVENT_TYPES:
        if after_id is None:
            row = conn.execute(
                "SELECT payload FROM events WHERE run_id = ? AND type = ?"
                " ORDER BY id DESC LIMIT 1",
                (run_id, event_type),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT payload FROM events WHERE run_id = ? AND type = ? AND id > ?"
                " ORDER BY id DESC LIMIT 1",
                (run_id, event_type, after_id),
            ).fetchone()
        if row is not None:
            detail = _provider_failure_message(event_type, row["payload"])
            if detail:
                return detail
    return None


def error_with_session_failure(conn, run_id: str, error: str | None) -> str | None:
    """Append the last provider failure to a failed run's error text.

    The original text stays the prefix so the exit reason is unchanged, and a
    detail already present is not repeated.
    """
    detail = session_failure_detail(conn, run_id)
    if not detail or (error and detail in error):
        return error
    base = (error or "").strip()
    return f"{base} | {detail}" if base else detail


TRANSCRIPT_CAUSE_TAIL_BYTES = 256_000


def transcript_session_error(path: Path | str | None) -> str | None:
    """Newest ``session.error`` message in a run transcript, or None.

    Only the tail is read: ``session.error`` ends the session and sits near the
    end of the stream, so the CLI listing does not scan a whole transcript.
    """
    if not path:
        return None
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            handle.seek(max(0, handle.tell() - TRANSCRIPT_CAUSE_TAIL_BYTES))
            data = handle.read().decode("utf-8", errors="replace")
    except OSError:
        return None
    for line in reversed(data.splitlines()):
        if "session.error" not in line:
            continue
        try:
            event = json.loads(line)
        except (TypeError, ValueError):
            event = None
        if isinstance(event, dict):
            if event.get("type") != "session.error":
                continue
            detail = _provider_failure_message("session.error", line)
            if detail:
                return detail
            continue
        # A tail can begin mid-line; keep the marker match as the fallback.
        if is_thinking_400(line):
            return f"session.error: {line.strip()[:PROVIDER_FAILURE_MAX_CHARS]}"
    return None


def run_session_error(
    conn, run_id: str, transcript_path: Path | str | None = None
) -> str | None:
    """Last ``session.error`` cause for a run: stored event first, then transcript."""
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'events'"
    ).fetchone():
        row = conn.execute(
            "SELECT payload FROM events WHERE run_id = ? AND type = 'session.error'"
            " ORDER BY id DESC LIMIT 1",
            (run_id,),
        ).fetchone()
        if row is not None:
            detail = _provider_failure_message("session.error", row["payload"])
            if detail:
                return detail
    return transcript_session_error(transcript_path)


def _log_tail(path: str | None, limit: int = LOG_TAIL_BYTES) -> str:
    if not path:
        return ""
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            handle.seek(max(0, handle.tell() - limit))
            return handle.read().decode("utf-8", "replace")
    except OSError:
        return ""


def last_attempt_thinking_400(conn, message_id: str) -> bool:
    """Whether the newest attempt on ``message_id`` died on the thinking-block 400.

    The stored ``messages.last_error`` and ``runs.error`` are truncated log tails
    that usually omit the provider message, so the run's structured
    ``session.error`` events and finally its log tail are checked too. Only the
    newest run counts: an older rejection says nothing about the session a retry
    would reuse.
    """
    run = conn.execute(
        "SELECT id, error, log_path FROM runs WHERE message_id = ?"
        " ORDER BY started_at DESC LIMIT 1",
        (message_id,),
    ).fetchone()
    if run is None:
        row = conn.execute("SELECT last_error FROM messages WHERE id = ?", (message_id,)).fetchone()
        return row is not None and is_thinking_400(row["last_error"])
    texts = [run["error"]]
    texts.extend(
        event["payload"]
        for event in conn.execute(
            "SELECT payload FROM events WHERE run_id = ? AND type = 'session.error'"
            " ORDER BY seq DESC LIMIT 20",
            (run["id"],),
        )
    )
    if any(is_thinking_400(text) for text in texts):
        return True
    return is_thinking_400(_log_tail(run["log_path"]))


def last_attempt_session_in_use(conn, message_id: str, error: str | None = None) -> bool:
    """Whether the newest attempt on ``message_id`` hit a live session.

    Detection order mirrors ``last_attempt_thinking_400``: the caller's current
    error, the stored ``session.error`` events and the log tail. The error may
    also be a resume-missing message, which is a different recovery path.
    """
    if is_session_in_use(error):
        return True
    run = conn.execute(
        "SELECT id, error, log_path FROM runs WHERE message_id = ?"
        " ORDER BY started_at DESC LIMIT 1",
        (message_id,),
    ).fetchone()
    if run is None:
        row = conn.execute("SELECT last_error FROM messages WHERE id = ?", (message_id,)).fetchone()
        return row is not None and is_session_in_use(row["last_error"])
    texts = [run["error"]]
    texts.extend(
        event["payload"]
        for event in conn.execute(
            "SELECT payload FROM events WHERE run_id = ? AND type = 'session.error'"
            " ORDER BY seq DESC LIMIT 20",
            (run["id"],),
        )
    )
    if any(is_session_in_use(text) for text in texts):
        return True
    return is_session_in_use(_log_tail(run["log_path"]))


def thinking_400_reset_detail(conn, message_id: str, error: str | None) -> dict:
    """Audit detail for a session reset caused by the thinking-block 400.

    The message error names the cause, so the discarded attempt's raw error tail
    and cost are kept here: the tail is the only remaining trace of what the
    provider answered, and the duration makes the retry tax measurable per tick.
    """
    detail: dict = {"reason": THINKING_400_CAUSE}
    run = conn.execute(
        "SELECT id, started_at, ended_at FROM runs WHERE message_id = ?"
        " ORDER BY started_at DESC LIMIT 1",
        (message_id,),
    ).fetchone()
    if run is not None:
        detail["run_id"] = run["id"]
        detail["started_at"] = run["started_at"]
        try:
            elapsed = db.parse_iso(run["ended_at"]) - db.parse_iso(run["started_at"])
        except (TypeError, ValueError):
            pass
        else:
            detail["duration_ms"] = int(elapsed.total_seconds() * 1000)
    tail = (error or "").strip()
    if tail:
        detail["tail"] = tail[-THINKING_400_TAIL_CHARS:]
    return detail


def sigterm_resume_enabled(settings: Settings) -> bool:
    """Whether an external SIGTERM requeues with the same session (SI-116).

    ``AGENTS_SIGTERM_RESUME`` defaults to ``auto``: resume unless the operator
    has already opted out of session continuity with ``AGENTS_RETRY_RESUME``.
    An explicit ``off``/``never`` opts out completely; an explicit ``on`` wins.
    """
    mode = str(settings.get(SIGTERM_RESUME_ENV) or "auto").strip().lower()
    if mode in {"0", "false", "off", "no", "never"}:
        return False
    if mode in {"1", "true", "on", "yes", "always"}:
        return True
    retry = str(settings.get("AGENTS_RETRY_RESUME") or "auto").strip().lower()
    return retry not in {"0", "false", "off", "no", "never"}


def resume_after_failure(execution, settings, *, thinking_400: bool = False) -> bool:
    """Whether a failed attempt should be continued on its native session.

    Retrying on the same session preserves the provider's cached prefix; a
    replay/disposal error or a timeout while the process was still running
    makes the resume itself unsafe, so those keep the fresh fallback.
    ``AGENTS_RETRY_RESUME`` accepts ``auto`` (default), ``always`` and ``never``.

    ``thinking_400`` carries the run's own verdict that the provider rejected
    replayed thinking blocks. That 400 only reaches the transcript's
    ``session.error`` event, never ``execution.error`` (a truncated log tail),
    so the marker check cannot see it; passing the event-based detection here
    keeps every in-run retry, including the cheap-tier fallback, off the
    session the provider just rejected. An explicit ``always`` still wins.
    """
    mode = str(settings.get("AGENTS_RETRY_RESUME") or "auto").strip().lower()
    if mode in {"0", "false", "off", "no", "never"}:
        return False
    if mode in {"1", "true", "on", "yes", "always"}:
        return True
    if thinking_400:
        return False
    if getattr(execution, "timed_out", False) or getattr(execution, "spawn_failed", False):
        return False
    return not is_replay_error(getattr(execution, "error", None))


# Copilot validates --name itself and rejects quotes; keep this conservative so a
# subject can never break argument validation or shell interpolation.
SESSION_NAME_MAX = 80
_SESSION_NAME_UNSAFE = re.compile(r"[^A-Za-z0-9 ._#-]+")


def session_name(agent: AgentConfig, message, limit: int = SESSION_NAME_MAX) -> str:
    """A copilot-safe session name built from agent, project and subject."""
    project = str(message["project"] or "org")
    prefix = _SESSION_NAME_UNSAFE.sub("-", f"{agent.name}-{project}").strip(" .-")
    subject = " ".join(str(message["subject"] or "").split())
    subject = _SESSION_NAME_UNSAFE.sub("-", subject)
    subject = re.sub(r"-{2,}", "-", subject).strip(" .-")
    budget = max(0, limit - len(prefix) - 1)
    if subject and budget:
        name = f"{prefix}-{subject[:budget]}"
    else:
        name = prefix
    return name[:limit].strip(" .-") or agent.name


def session_plan(message, settings: Settings) -> tuple[str, bool]:
    """Choose the session id and whether to resume.

    ``AGENTS_SESSION_RESUME=never`` disables continuity for providers that cannot
    replay thinking blocks; memory and the prompt still carry context forward.
    """
    stored = message["session_id"]
    mode = str(settings.get("AGENTS_SESSION_RESUME") or "auto").strip().lower()
    if mode == "never":
        return str(uuid.uuid4()), False
    if stored:
        return stored, True
    return str(uuid.uuid4()), False


def session_cwd_matches(conn, session_id: str, cwd) -> bool:
    """Whether a stored session was last run from ``cwd``.

    The CLI folds the working directory into its environment context, which sits
    before the provider cache breakpoint. Resuming a session from a different
    worktree therefore invalidated the whole cached prefix (SI-118); with no
    prior run on record there is nothing to compare, so resume is allowed.
    """
    row = conn.execute(
        """
        SELECT workdir FROM runs
        WHERE session_id = ? AND workdir IS NOT NULL AND workdir != ''
        ORDER BY started_at DESC LIMIT 1
        """,
        (session_id,),
    ).fetchone()
    if row is None or not row[0]:
        return True
    try:
        return Path(row[0]).resolve() == Path(cwd).resolve()
    except OSError:
        return True


def plan_session(
    message, settings: Settings, *, conn=None, cwd=None
) -> tuple[str, bool, str | None]:
    """``session_plan`` plus the working-directory guard.

    Returns ``(session_id, resume, reset_reason)``. A session whose last run used
    a different cwd is started fresh under a new id: resuming it would trade a
    replayed history for a guaranteed full cache miss, since the environment
    context is part of the cacheable prefix.
    """
    session_id, resume = session_plan(message, settings)
    if resume and conn is not None and cwd is not None:
        if not session_cwd_matches(conn, session_id, cwd):
            return str(uuid.uuid4()), False, "cwd_changed"
    return session_id, resume, None


class AnswerError(ValueError):
    """``runs answer`` refused: unknown run id, or the run is not paused."""


ANSWER_HEADING = "[answer to your question]"


def copilot_home() -> Path:
    override = os.environ.get("COPILOT_HOME")
    return Path(override) if override else Path.home() / ".copilot"


def native_session_available(session_id: str | None, home: Path | None = None) -> bool:
    """Whether the Copilot CLI still has the native session on disk.

    ``--resume`` on a pruned or disposed session fails immediately, so the
    answer path checks first instead of spending a run on the error.
    """
    if not session_id:
        return False
    return ((home or copilot_home()) / "session-state" / session_id).is_dir()


def answer_run(conn, run_id: str, text: str, *, home: Path | None = None) -> dict:
    """Requeue a ``needs_input`` run with the human's answer.

    A live stored session is resumed so the paused conversation keeps its
    context. When that session is gone, a fresh run is enqueued instead and the
    fallback reason is recorded on the audit row and in the summary.
    """
    answer = (text or "").strip()
    if not answer:
        raise AnswerError("an answer needs --text")
    run = conn.execute(
        "SELECT * FROM runs WHERE id = ? OR id LIKE ? ORDER BY started_at DESC LIMIT 1",
        (run_id, run_id + "%"),
    ).fetchone()
    if run is None:
        raise AnswerError(f"no run found for {run_id}")
    message = conn.execute(
        "SELECT * FROM messages WHERE id = ?", (run["message_id"],)
    ).fetchone()
    if message is None:
        raise AnswerError(f"run {run['id']} has no message row")
    if message["state"] != "needs_input":
        raise AnswerError(
            f"{message['id']} is {message['state']}; only a needs_input run can be answered"
        )
    session_id = run["session_id"] or message["session_id"]
    answer_plan = runner_router.answer_session_plan(
        session_id=session_id,
        native_available=native_session_available(session_id, home),
        home=home,
        agent=message["recipient"],
        run_id=run["id"],
    )
    resumed = answer_plan.resumable
    fallback = answer_plan.fallback
    conn.execute(
        "UPDATE messages SET body = ?, updated_at = ? WHERE id = ?",
        (f"{message['body'] or ''}\n\n{ANSWER_HEADING}\n{answer}", db.iso(), message["id"]),
    )
    inbox.requeue(conn, message["id"], fresh_session=not resumed)
    if resumed:
        detail = f"resuming session {session_id}"
    else:
        detail = f"fresh run, fallback: {fallback}"
    payload = {
        "run": run["id"],
        "message": message["id"],
        "recipient": message["recipient"],
        "path": "resume" if resumed else "fresh",
        "resume": resumed,
        "session": session_id if resumed else None,
        "fallback": fallback,
        "summary": f"answered {run['id']}: requeued {message['id']} -> {message['recipient']} ({detail})",
    }
    db.audit(conn, "human", "run.answered", run["id"], payload)
    return payload


def sandbox_available() -> bool:
    """Best-effort host probe for Copilot CLI's MXC sandbox."""
    if sys.platform == "darwin":
        return shutil.which("sandbox-exec") is not None
    if not sys.platform.startswith("linux"):
        return False
    required = ("bwrap", "slirp4netns", "iptables", "ip6tables", "unshare", "nsenter")
    if any(shutil.which(binary) is None for binary in required):
        return False
    return Path("/dev/net/tun").exists()


def resolve_sandbox(agent: AgentConfig, project: ProjectConfig | None, settings: Settings) -> bool:
    explicit = project.sandbox if project is not None and project.sandbox is not None else agent.sandbox
    if explicit is not None:
        if explicit and not sandbox_available():
            print(
                f"warning: sandbox requested for {agent.name} but this host lacks prerequisites; "
                "running unsandboxed",
                file=sys.stderr,
            )
            return False
        return explicit
    mode = str(settings.get("AGENTS_SANDBOX") or "auto").strip().lower()
    if mode in {"1", "true", "on", "yes"}:
        return sandbox_available()
    if mode in {"0", "false", "off", "no"}:
        return False
    return sandbox_available()


def _credit_limit(agent: AgentConfig, project: ProjectConfig | None, settings: Settings) -> int | None:
    if agent.max_credits:
        return agent.max_credits
    if project is not None and project.max_credits:
        return project.max_credits
    configured = settings.get_int("AGENTS_MAX_CREDITS", 0)
    return configured or None


def _working_dir(agent: AgentConfig, project: ProjectConfig | None, settings: Settings) -> Path:
    if project is not None:
        path = project.workdir(settings.home)
        if path is not None and path.is_dir():
            return path
    return settings.home


BWRAP_CHDIR_RE = re.compile(
    rb"bwrap: Can't chdir to ([^:\n]+): No such file or directory"
)


def bwrap_chdir_path(text: str | bytes | None) -> str | None:
    """The missing path named by a ``bwrap: Can't chdir`` tool failure (P5)."""
    if not text:
        return None
    raw = text.encode("utf-8", "replace") if isinstance(text, str) else text
    match = BWRAP_CHDIR_RE.search(raw)
    if not match:
        return None
    return match.group(1).decode("utf-8", "replace").strip()


def ensure_run_workdir(
    cwd: Path, fallback: Path
) -> tuple[Path, dict | None]:
    """Recreate a missing assigned workdir before spawn so bwrap can chdir (P5).

    Returns ``(path, audit_detail)``. An existing directory is untouched
    (``None`` detail). A vanished directory is recreated when its parent exists;
    otherwise (or on failure) the run starts in the project checkout/home and
    the detail records the fallback, audit action ``run.workdir_missing``.
    """
    path = Path(cwd)
    if path.is_dir():
        return path, None
    detail = {"path": str(path), "message_id": None}
    try:
        path.mkdir(parents=True, exist_ok=True)
        if path.is_dir():
            detail.update(action="recreated")
            return path, detail
    except OSError as exc:
        detail["error"] = str(exc)
    detail.update(action="fallback", fallback=str(fallback))
    return Path(fallback), detail


def preflight_project_checkout(
    project: ProjectConfig | None, settings: Settings
) -> str | None:
    """Report the project path when repo work has no usable checkout.

    SI-205: fail before dispatch/spawn with the configured path so a missing
    checkout is a visible configuration gap, not a run the agent discovers.
    """
    if project is None:
        return None
    configured = project.workdir(settings.home)
    if configured is not None and configured.is_dir():
        return None
    path = str(configured) if configured is not None else "(no path configured)"
    return (
        f"project {project.slug} has no checkout or worktree;"
        f" configured path: {path}; configure projects.{project.slug}.path"
        " or enqueue with refs.worktree before running repo work"
    )


def _project_dir(project: ProjectConfig | None, settings: Settings) -> Path | None:
    """The project checkout, even when it is not the run's cwd.

    A missing checkout must not silently fall back to the org root: the agent would
    then work in the wrong repository. The prompt states the path and the run fails
    visibly instead.
    """
    if project is None:
        return None
    path = project.workdir(settings.home)
    return path if path is not None and path.is_dir() else None


def _repo_work(worktree_info, message, cwd: Path) -> bool:
    """Whether this run writes a repository (SI-127).

    A project worktree, a message that already carries one, or a cwd inside a
    git work tree all count. A plain scratch/home directory does not, so
    non-repo runs are untouched.
    """
    if worktree_info is not None:
        return True
    keys = message.keys() if hasattr(message, "keys") else []
    if "worktree" in keys and message["worktree"]:
        return True
    return worktree_store.repo_root(Path(cwd)) is not None


def _existing_dir(value) -> Path | None:
    if not value:
        return None
    path = Path(str(value)).expanduser()
    return path.resolve() if path.is_dir() else None


def _message_worktree(conn, message, refs) -> Path | None:
    """An existing worktree recorded on the message or its thread."""
    keys = message.keys() if hasattr(message, "keys") else []
    candidates = []
    if "worktree" in keys:
        candidates.append(message["worktree"])
    if isinstance(refs, dict):
        candidates.append(refs.get("worktree"))
    message_id = message["id"] if "id" in keys else None
    if message_id and conn is not None:
        row = conn.execute(
            "SELECT worktree FROM messages WHERE id = ?", (message_id,)
        ).fetchone()
        if row is not None and row["worktree"]:
            candidates.append(row["worktree"])
    root_id = (message["root_id"] if "root_id" in keys else None) or message_id
    if root_id and conn is not None:
        rows = conn.execute(
            "SELECT worktree FROM messages WHERE root_id = ?"
            " AND worktree IS NOT NULL AND worktree != ''"
            " ORDER BY updated_at DESC",
            (root_id,),
        ).fetchall()
        candidates.extend(row["worktree"] for row in rows)
    for value in candidates:
        path = _existing_dir(value)
        if path is not None:
            return path
    return None


def _message_private_worktree(conn, message, refs, settings: Settings) -> Path | None:
    """The private worktree recorded for this message, when it still exists."""
    candidates = []
    if isinstance(refs, dict):
        candidates.append(refs.get("private_worktree"))
    message_id = message["id"] if "id" in message.keys() else None
    if message_id and conn is not None:
        row = conn.execute(
            "SELECT refs_json FROM messages WHERE id = ?", (message_id,)
        ).fetchone()
        if row is not None:
            stored = db.loads(row["refs_json"], {})
            if isinstance(stored, dict):
                candidates.append(stored.get("private_worktree"))
    for value in candidates:
        root = worktree_store.private_checkout(settings, value)
        if root is not None:
            return root
    return None


def _verify_cwd(
    explicit,
    refs,
    cwd: Path,
    *,
    private_worktree: Path | None = None,
    org_root: Path | None = None,
    command: str = "",
) -> tuple[Path, str | None]:
    """Resolve the cwd for verify.

    Order: explicit result/refs cwd; else a private worktree recorded for this
    message when the run cwd is the shared org checkout and the command does not
    already cd into that worktree; else the run cwd.
    """
    wanted = explicit
    if not wanted and isinstance(refs, dict):
        wanted = refs.get("verify_cwd")
    if not wanted:
        if private_worktree is not None and org_root is not None:
            private = Path(private_worktree).resolve()
            root = Path(org_root).resolve()
            if Path(cwd).resolve() == root:
                relative = None
                try:
                    relative = private.relative_to(root).as_posix()
                except ValueError:
                    pass
                names_tree = str(private) in command or (
                    relative is not None and relative in command
                )
                if not names_tree:
                    return private, None
        return cwd, None
    path = Path(str(wanted)).expanduser()
    if not path.is_absolute():
        path = cwd / path
    path = path.resolve()
    if not path.is_dir():
        return path, f"verify cwd does not exist: {wanted}"
    return path, None


def resolve_extra_dirs(settings: Settings, org: Org) -> list[Path]:
    """Directories outside the org root that every sandboxed run may access.

    Copilot's sandbox otherwise exposes only the cwd and the profile/out dirs.
    ``workspace.extra_dirs`` in org.json is the committed grant; the
    ``AGENTS_EXTRA_DIRS`` environment variable (path-separator separated) is the
    host-local override. Missing paths are ignored so a config can be moved
    between hosts without breaking every run.
    """
    entries = list(org.extra_dirs)
    try:
        # Pick up ``agentsctl workspace add/remove`` without restarting the
        # supervisor; fall back to the in-memory config if the file is mid-edit.
        entries = list(Org.load(org.source).extra_dirs)
    except ConfigError:
        pass
    env_value = settings.get("AGENTS_EXTRA_DIRS") or ""
    entries.extend(part for part in env_value.split(os.pathsep) if part.strip())
    dirs: list[Path] = []
    for raw in entries:
        path = Path(raw).expanduser()
        if not path.is_absolute():
            path = settings.home / path
        path = path.resolve()
        if path.is_dir() and path not in dirs:
            dirs.append(path)
    # Inbound email attachments live under the org home, which is outside a
    # project cwd. Every sandboxed run may read them without a manual grant.
    inbox = (settings.home / "inbox" / "attachments").resolve()
    if inbox.is_dir() and inbox not in dirs:
        dirs.append(inbox)
    return dirs


SHARE_ENV = "AGENTS_SHARE_ON_FAILURE"
SHARE_FILENAME = "transcript.md"


def share_on_failure_path(out_dir: Path) -> Path | None:
    """Return the local transcript path when failure-only archiving is enabled.

    Item 6: ``--share PATH`` writes locally; the gist upload is never used. The
    flag is default-off because its presence on the pinned build is unverified.
    """
    import os

    mode = os.environ.get(SHARE_ENV, "").strip().lower()
    if mode not in {"1", "on", "true", "always"}:
        return None
    return out_dir / SHARE_FILENAME


def discard_share_on_success(path: Path, exit_code: int | None) -> None:
    """Keep the shared transcript only for failed runs."""
    if exit_code == 0:
        try:
            path.unlink()
        except FileNotFoundError:
            pass


def cli_add_dir_root(settings: Settings) -> Path:
    """Stable output root handed to the CLI as ``--add-dir``.

    The per-run out dir changes on every attempt, and the CLI folds every
    ``--add-dir`` into its environment context, which precedes the provider
    cache breakpoint. Handing it the stable parent keeps that context
    byte-identical across retries and resumed messages while the per-run result
    path stays inside it (SI-118).
    """
    return settings.out_dir


def build_argv(
    *,
    settings: Settings,
    agent: AgentConfig,
    project: ProjectConfig | None,
    message,
    profile_dir: Path,
    out_dir: Path,
    session_id: str,
    resume: bool,
    sandbox: bool,
    extra_dirs: list[Path] | None = None,
) -> list[str]:
    argv = [cli_bin(settings, agent)]
    if stop_policy.in_band_notices(settings):
        plugin = cli_notices.plugin_dir(settings)
        if plugin.is_dir():
            argv += ["--plugin-dir", str(plugin)]
    argv += [
        "--no-auto-update",
        "--agent",
        agent.agent_name,
        "--add-dir",
        str(profile_dir),
        "--add-dir",
        str(cli_add_dir_root(settings)),
        "--output-format",
        "json",
        "--log-dir",
        str(settings.logs_dir),
        "--usage-output-file",
        str(out_dir / "usage.json"),
    ]
    if not resume:
        # --name is rejected by the CLI when resuming an existing session.
        argv += ["--name", session_name(agent, message)]
    model = effective_model(settings, agent)
    if model:
        argv += ["--model", model]
    credits = _credit_limit(agent, project, settings)
    if credits:
        argv += ["--max-ai-credits", str(credits)]
    if sandbox:
        argv.append("--sandbox")
    if agent.enable_memory:
        argv.append("--enable-memory")
    if agent.reasoning_effort:
        argv += ["--reasoning-effort", agent.reasoning_effort]
    if resume:
        argv += ["--resume", session_id]
    else:
        argv += ["--session-id", session_id]
    argv += _mcp_args(agent, settings)
    project_dir = _project_dir(project, settings)
    if project_dir is not None:
        argv += ["--add-dir", str(project_dir)]
    for directory in extra_dirs or []:
        argv += ["--add-dir", str(directory)]

    argv += _permission_args(agent, project)
    argv += _secret_args(settings)
    argv += _tool_scope_args(agent)
    share_path = share_on_failure_path(out_dir)
    if share_path is not None:
        argv += ["--share", str(share_path)]
    argv += list(agent.extra_args)
    return argv


def _instruction_dirs(settings: Settings, profile_dir: Path) -> dict[str, str]:
    dirs = [str(profile_dir), str(settings.home / "shared")]
    existing = os.environ.get("COPILOT_CUSTOM_INSTRUCTIONS_DIRS") or settings.file_env.get(
        "COPILOT_CUSTOM_INSTRUCTIONS_DIRS"
    )
    if existing:
        dirs.extend(part for part in existing.split(os.pathsep) if part)
    ordered = list(dict.fromkeys(dirs))
    return {"COPILOT_CUSTOM_INSTRUCTIONS_DIRS": os.pathsep.join(ordered)}


# Token limits in ``copilot.env`` describe the global provider; a lane that
# names its own model must not inherit them.
PROVIDER_TOKEN_ENV = ("COPILOT_PROVIDER_MAX_PROMPT_TOKENS", "COPILOT_PROVIDER_MAX_OUTPUT_TOKENS")


def resolve_provider(settings: Settings, agent: AgentConfig) -> ProviderOverride | None:
    """The agent's provider override, or ``None`` when the lane is off.

    A configured lane whose ``api_key_env`` is not set counts as off: the run
    then falls back to the default provider instead of spawning with an empty
    credential.
    """
    override = agent.provider
    if override is None or not override.is_active(settings):
        return None
    return override


def provider_env(settings: Settings, agent: AgentConfig) -> dict[str, str]:
    """Provider variables for ``agent``; empty when the lane is off."""
    override = resolve_provider(settings, agent)
    if override is None:
        return {}
    key = (settings.get(override.api_key_env) or "").strip()
    env = {
        "COPILOT_PROVIDER_TYPE": override.type,
        "COPILOT_PROVIDER_BASE_URL": override.base_url,
        "COPILOT_PROVIDER_API_KEY": key,
        "COPILOT_MODEL": override.model,
    }
    if override.max_prompt_tokens:
        env["COPILOT_PROVIDER_MAX_PROMPT_TOKENS"] = str(override.max_prompt_tokens)
    if override.max_output_tokens:
        env["COPILOT_PROVIDER_MAX_OUTPUT_TOKENS"] = str(override.max_output_tokens)
    return env


def effective_model(settings: Settings, agent: AgentConfig) -> str | None:
    """The model the child runs: the override's, else the agent's."""
    return provider_env(settings, agent).get("COPILOT_MODEL") or agent.model


# SI-194: opt-in fallback model chain. Only provider overload/server failures
# after the child's own retries are eligible; rate-limit, auth and transport
# errors keep their existing recovery path and never switch models.
PROVIDER_FALLBACK_REASON = "provider overload/server error"
MAX_FALLBACK_MODELS = 3
_FALLBACK_OVERLOAD_RE = re.compile(
    r"overloaded|overload|temporarily at capacity|\bat capacity\b|over capacity|"
    r"capacity (?:exceeded|reached)|server error|server_error|"
    r"internal server error|service unavailable|service_unavailable|"
    r"bad gateway|gateway time-?out|upstream (?:error|unavailable)|"
    r"backend error|"
    r"\b(?:http|status|statuscode|code)\s*[:=]?\s*"
    r"(?:500|502|503|504|529)\b|"
    r"\b(?:500|502|503|504|529)\b",
    re.I,
)
_FALLBACK_EXCLUDE_RE = re.compile(
    r"rate[- ]?limit|rate_limit|too many requests|quota|resource[ _]exhausted|"
    r"throttl|"
    r"\b(?:http|status|statuscode|code)\s*[:=]?\s*(?:401|403|429)\b|"
    r"\b(?:401|403|429)\b|"
    r"unauthori[sz]ed|forbidden|authentication|invalid api key|"
    r"api key|permission denied|access denied|"
    r"connection (?:reset|refused|error|closed|aborted|timed out)|"
    r"econnreset|econnrefused|econnaborted|enotfound|etimedout|epipe|"
    r"fetch failed|socket hang up|network error|error sending request|"
    r"\bdns\b|transport error|transport_error|tls handshake|"
    r"content\[\]\.thinking|must be passed back|thinking mode",
    re.I,
)


def is_provider_fallback_error(text: str | None) -> bool:
    """Whether ``text`` is a provider overload/server error eligible to switch."""
    raw = (text or "").strip()
    if not raw:
        return False
    if _FALLBACK_EXCLUDE_RE.search(raw):
        return False
    return bool(_FALLBACK_OVERLOAD_RE.search(raw))


def fallback_chain(org: Org | None, agent: AgentConfig) -> list[str]:
    """Configured fallback models for one run (SI-194), per-agent over org.

    Empty means primary-only. Both config layers validate at most three
    models; the slice keeps programmatic AgentConfig fixtures bounded too.
    """
    models = agent.fallback_models or (
        getattr(org, "fallback_models", None) or []
    )
    return [str(model) for model in models if str(model).strip()][:MAX_FALLBACK_MODELS]


def _model_fallback_agent(agent: AgentConfig, model: str) -> AgentConfig:
    """A copy of ``agent`` that asks the CLI for ``model`` (lane base stays)."""
    provider = agent.provider
    if provider is not None:
        provider = replace(provider, model=model)
    return replace(agent, model=model, provider=provider)


def _verify_feedback_model(org: Org | None, agent: AgentConfig) -> str | None:
    """Configured SI-229 feedback model, or None when it keeps the run model."""
    policies = getattr(org, "policies", None)
    if not isinstance(policies, dict):
        return None
    configured = policies.get("result_verify")
    if not isinstance(configured, dict):
        return None
    model = configured.get("feedback_model")
    if isinstance(model, str) and model.strip():
        return model.strip()
    return None


def _record_verify_feedback_shadow(
    org: Org | None,
    settings: Settings,
    agent: AgentConfig,
    message,
    *,
    current_model: str | None,
) -> None:
    """SI-229: log the proposed verify-feedback model choice, keys only."""
    if org is None:
        return
    try:
        if not org.shadow_stage(shadow.STAGE_VERIFY_FEEDBACK):
            return
    except Exception:
        return
    proposed = _verify_feedback_model(org, agent) or current_model
    shadow.record_verify_feedback(
        settings.home,
        agent=agent.name,
        session=str(message.get("root_id") or message.get("id") or ""),
        message_id=str(message.get("id") or ""),
        current_model=current_model,
        proposed_model=proposed,
    )


def _record_memory_search_trace(
    org: Org | None,
    settings: Settings,
    agent: AgentConfig,
    message,
    event: dict,
    tool_names: dict[str, str],
) -> None:
    """SI-249: log keys returned by a memory_search tool call, never values."""
    if org is None:
        return
    try:
        if not any(org.shadow_stage(name) for name in shadow.MEMORY_STAGES):
            return
    except Exception:
        return
    pairs = hooks_store.memory_search_keys(event, tool_names)
    if not pairs:
        return
    shadow.record_memory_search(
        settings.home,
        agent.name,
        [{"scope": scope, "key": key} for scope, key in pairs],
        session=str(message.get("root_id") or message.get("id") or ""),
        message_id=str(message.get("id") or ""),
        source="memory_search",
    )


def _last_event_id(conn, run_id: str) -> int:
    if not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'events'"
    ).fetchone():
        return 0
    row = conn.execute(
        "SELECT COALESCE(MAX(id), 0) AS n FROM events WHERE run_id = ?", (run_id,)
    ).fetchone()
    return int(row["n"]) if row is not None else 0


def _execution_failure_text(
    conn,
    run_id: str,
    execution,
    result_path: Path,
    log_path: Path,
    *,
    event_after_id: int | None = None,
) -> str:
    """Failure text for an attempt, or "" when the attempt succeeded.

    The exit error is a truncated log tail, so the stored provider events and
    the result summary are joined to classify the failure; that is the same
    evidence ``_finish_run`` uses when it names a provider failure.
    """
    if execution.spawn_failed:
        return ""
    data = _read_result_json(result_path)
    result_failed = (
        isinstance(data, dict) and str(data.get("status") or "") == "failed"
    )
    if (
        not execution.timed_out
        and execution.exit_code in (0, None)
        and not execution.error
        and not result_failed
    ):
        return ""
    parts = [
        execution.error or "",
        execution.stderr_tail or "",
        session_failure_detail(conn, run_id, after_id=event_after_id) or "",
        _tail(log_path, 4000),
    ]
    if isinstance(data, dict):
        parts.append(str(data.get("summary") or ""))
    return " ".join(part for part in parts if part)


def project_build_env(project: ProjectConfig | None) -> dict[str, str]:
    """Shared build-cache variables for a project's runs, or ``{}``.

    A Rust project points ``build_cache`` at one CARGO_TARGET_DIR under
    ~/.cache, so every worktree reuses the same dependency build instead of
    duplicating 5-6 GB of debug artifacts per tree. ``env`` carries the host
    sysroot variables (C_INCLUDE_PATH, LIBRARY_PATH) the cargo fingerprint
    compares, so an env-less invocation does not re-run the bundled C build.
    An explicit value the operator already exported wins over the config: a
    run may override the cache dir on purpose.
    """
    if project is None:
        return {}
    cache = getattr(project, "build_cache", None) or {}
    out: dict[str, str] = {}
    for name, value in (cache.get("env") or {}).items():
        out[str(name)] = os.pathsep.join(
            os.path.expanduser(part) if part.startswith("~") else part
            for part in str(value).split(os.pathsep)
        )
    directory = cache.get("dir") or ""
    if directory:
        out["CARGO_TARGET_DIR"] = str(Path(directory).expanduser())
    return out


def _with_project_build_env(env: dict[str, str], project: ProjectConfig | None) -> dict[str, str]:
    """Apply a project's build cache defaults without replacing what the run has."""
    for name, value in project_build_env(project).items():
        env.setdefault(name, value)
    return env


def run_env(
    settings: Settings,
    agent: AgentConfig,
    profile_dir: Path,
    project: ProjectConfig | None = None,
) -> dict[str, str]:
    """Environment for the Copilot process and everything it shells out to.

    ``AGENTS_AGENT`` is what makes ``./agentsctl memory write`` scope to the agent
    that ran it instead of defaulting to ``main``.
    """
    env = settings.subprocess_env(_instruction_dirs(settings, profile_dir))
    _with_project_build_env(env, project)
    provider = provider_env(settings, agent)
    if provider:
        for name in PROVIDER_TOKEN_ENV:
            env.pop(name, None)
        env.update(provider)
    env["AGENTS_AGENT"] = agent.name
    # SI-176: agent-invoked read verbs default to concise output; --full or an
    # explicit non-concise --format restores the detailed bytes. Human CLI
    # invocations do not get this variable and keep their existing default.
    env["AGENTS_CONCISE"] = "1"
    # Normalized so a shell without AGENTS_LOCATION still reports the same site
    # the prompt named, and an invalid value fails loudly instead of silently.
    env["AGENTS_LOCATION"] = location.load(settings).name
    # Host-visible temp dir: the guard hook runs on the host and inspects body
    # files the shell wrote inside the sandbox; /tmp in the mount namespace is
    # a different tree, so point TMPDIR at a granted runtime path (P4).
    try:
        tmp_dir = Path(settings.runtime_dir) / "tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        env["TMPDIR"] = str(tmp_dir)
    except OSError:
        pass
    return env


# ---------------------------------------------------------------------------
# Event persistence
# ---------------------------------------------------------------------------


def _parse_line(line: str) -> dict:
    raw = line.strip()
    if not raw:
        return {"type": "raw", "data": {}}
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return {"type": "raw", "data": {"text": raw[:EVENT_PAYLOAD_LIMIT]}}
    if not isinstance(payload, dict):
        return {"type": "raw", "data": {"text": str(payload)[:EVENT_PAYLOAD_LIMIT]}}
    payload.setdefault("type", "unknown")
    return payload


class ResultEventGate:
    """Hold per-attempt ``result`` events until the run's outcome is final.

    The CLI emits a ``result`` event when each attempt exits, and the dashboard
    paints any ``result`` event as a terminal ``done · exit N`` row. A run can
    run another attempt after that event (shape-check repair, result.pre
    continuation, verify/acceptance feedback, model fallback), so streaming the
    attempt's event immediately showed a premature done followed by the repair
    prompt. While the gate holds it, the attempt still writes the raw event to
    the transcript; the runner releases one terminal ``result`` event once the
    validated outcome is final.
    """

    def __init__(self) -> None:
        self.held: dict | None = None

    def hold(self, event: dict) -> None:
        self.held = dict(event)

    def has_pending(self) -> bool:
        return self.held is not None

    def take(self) -> dict | None:
        event, self.held = self.held, None
        return event


def _flush_events(conn, run_id: str, batch: list[tuple[int, dict]]) -> None:
    if not batch:
        return
    # Side events (guards, hooks, warnings) are appended with a higher seq than
    # the main event that triggered them. Insert in seq order: a concurrent
    # web._stream reader advances its cursor to max(seq), so a higher seq must
    # never be visible before a lower one.
    items = [
        (int(seq), event)
        for seq, event in sorted(batch, key=lambda item: item[0])
        if not db.is_ephemeral_event(event)
    ]
    if not items:
        return
    sql = "INSERT INTO events(run_id, seq, ts, type, agent_id, payload) VALUES (?, ?, ?, ?, ?, ?)"

    def write() -> None:
        # Allocate against the run's stored maximum inside the write
        # transaction. A phase that failed to seed its counter from the run
        # (or a retry reusing the same run id) must never duplicate a stored
        # seq: bump past the floor while keeping the batch order.
        row = conn.execute(
            "SELECT COALESCE(MAX(seq), 0) AS max_seq FROM events WHERE run_id = ?",
            (str(run_id),),
        ).fetchone()
        floor = int(row["max_seq"] or 0)
        rows = []
        for seq, event in items:
            if seq <= floor:
                seq = floor + 1
            floor = seq
            agent_id = stop_policy.event_agent_id(event)
            payload = db.event_payload(event)
            rows.append(
                (
                    run_id,
                    seq,
                    str(event.get("timestamp") or db.iso()),
                    str(event.get("type") or "unknown"),
                    agent_id,
                    payload,
                )
            )
        conn.executemany(sql, rows)

    # Connections are autocommit (isolation_level=None): one transaction per
    # batch stops a reader from observing a partial batch and serialises the
    # MAX(seq) allocation across writers.
    if conn.in_transaction:
        write()
    else:
        with db.transaction(conn):
            write()


def _emit_skill_adoption_warning(
    conn,
    run_id: str,
    *,
    agent: AgentConfig | None,
    index_items: int,
) -> dict | None:
    """Record one SI-150 session.warning when a repo task read no skill body.

    The warning is emitted once per run: a repeated call or a retried attempt
    sees the existing event and records nothing. A run with no skills index
    (``index_items <= 0``) never warns.
    """
    count = max(0, int(index_items or 0))
    if count <= 0:
        return None
    try:
        existing = conn.execute(
            "SELECT 1 FROM events WHERE run_id = ? AND type = 'session.warning'"
            " AND payload LIKE ?",
            (run_id, '%"skill_adoption"%'),
        ).fetchone()
        if existing is not None:
            return None
        row = conn.execute(
            "SELECT COALESCE(MAX(seq), 0) AS max_seq FROM events WHERE run_id = ?",
            (run_id,),
        ).fetchone()
        seq = int(row["max_seq"] or 0) + 1
    except sqlite3.Error:
        return None
    event = {
        "type": "session.warning",
        "data": {
            "message": metrics_shared.SKILL_ADOPTION_WARNING,
            "skill_adoption": {
                "agent": agent.name if agent is not None else None,
                "skills_index_items": count,
                "skill_body_reads": 0,
            },
        },
    }
    try:
        _flush_events(conn, run_id, [(seq, event)])
    except sqlite3.Error:
        return None
    return event


def _hook_runner(
    hooks: dict[str, list[str]] | None,
    *,
    settings: Settings,
    run_id: str,
    message,
    agent: AgentConfig | None = None,
    project: ProjectConfig | None = None,
    conn=None,
    run_trace=None,
    post_edit_lint=None,
    tool_post_context=None,
    tool_fail_context=None,
) -> hooks_store.HookRunner:
    """Build one run's hook dispatcher; results also land in the audit table.

    SI-220/SI-243: this agent's hooks and the message project's hooks are
    merged after the shared org hooks for their runs only; other agents,
    projects and untagged runs keep the org block unchanged. Each result
    carries ``source`` (org, agent or project), and project hooks also carry
    the project slug.
    """
    trace = run_trace or trace_store.RunTrace(settings.runtime_dir, run_id, message["id"])
    actor = agent.name if agent is not None else "supervisor"
    effective_hooks = hooks_store.merge_hooks(
        hooks,
        agent.hooks if agent is not None else None,
        project.hooks if project is not None else None,
        project.slug if project is not None else None,
    )

    def on_result(result: dict) -> None:
        if conn is None:
            return
        detail = {
            key: result[key]
            for key in (
                "event", "command", "status", "exit_code", "duration_ms",
                "stdout", "stderr", "tool", "call_id", "error_class", "async",
                "timeout", "source", "project", "before_bytes", "after_bytes",
                "turns", "keep_turns", "turns_compacted",
            )
            if result.get(key) not in (None, "")
        }
        db.audit(conn, actor, f"hook.{result.get('event') or 'unknown'}", run_id, detail)

    return hooks_store.HookRunner(
        effective_hooks,
        trace,
        cwd=settings.home,
        on_result=on_result,
        post_edit_lint=post_edit_lint,
        tool_post_context=tool_post_context,
        tool_fail_context=tool_fail_context,
    )


def _tool_pre_payload(
    event: dict,
    tool_names: dict[str, str],
    agent: AgentConfig | None = None,
    cwd: str | None = None,
    result_path: Path | str | None = None,
) -> dict:
    return _tool_event_payload(
        event, tool_names, agent, "start", cwd=cwd, result_path=result_path
    )


def _tool_post_payload(event: dict, tool_names: dict[str, str], agent: AgentConfig | None = None) -> dict:
    return _tool_event_payload(event, tool_names, agent, "post")


def _tool_event_payload(
    event: dict,
    tool_names: dict[str, str],
    agent: AgentConfig | None,
    phase: str,
    cwd: str | None = None,
    result_path: Path | str | None = None,
) -> dict:
    data = event.get("data")
    if not isinstance(data, dict):
        data = {}
    call_id = data.get("toolCallId") or data.get("tool_call_id")
    tool = tool_names.get(str(call_id)) if call_id else None
    tool = tool or data.get("toolName") or data.get("name") or "tool"
    payload = {
        "agent": agent.name if agent is not None else None,
        "tool": tool,
        "call_id": str(call_id) if call_id else None,
        "phase": phase,
    }
    if phase == "start":
        # tool.pre guards (SI-085) need the command text, not just the tool name.
        arguments = data.get("arguments") or data.get("rawInput")
        if isinstance(arguments, (dict, list, str)):
            payload["arguments"] = arguments
        if cwd:
            payload["cwd"] = str(cwd)
        if result_path:
            # SI-197: lets the create guard name the run's own checkpoint.
            payload["result_path"] = str(result_path)
    if phase != "start":
        payload["status"] = "ok" if data.get("success", True) else "error"
    return payload


def _tool_arguments_fingerprint(arguments) -> tuple[int, str]:
    """(byte length, digest) of rewritten tool arguments; never the arguments."""
    try:
        blob = json.dumps(
            arguments, sort_keys=True, ensure_ascii=False, default=str
        )
    except (TypeError, ValueError):
        blob = repr(arguments)
    data = blob.encode("utf-8", "replace")
    return len(data), "sha256:" + hashlib.sha256(data).hexdigest()[:16]


def _apply_tool_rewrite(event: dict, arguments: dict) -> bool:
    """Replace a ``tool.execution_start`` event's arguments with a rewrite."""
    data = event.get("data")
    if not isinstance(data, dict) or not isinstance(arguments, dict):
        return False
    if "arguments" in data or "rawInput" not in data:
        data["arguments"] = arguments
    if "rawInput" in data:
        data["rawInput"] = arguments
    return True


def _tool_pre_guard(
    hook_runner: hooks_store.HookRunner,
    event: dict,
    tool_names: dict[str, str],
    agent: AgentConfig | None,
    *,
    cwd: str | None,
    db_path,
    run_id: str,
    result_path: Path | str | None = None,
    routed_out: list[dict] | None = None,
    rewritten_out: list[dict] | None = None,
    approved_out: list[dict] | None = None,
    notice_dir=None,
) -> dict | None:
    """Fire ``tool.pre`` hooks and turn a denial into agent-visible state.

    Returns the denial (tool, call_id, reason, hook) or None. A denial never
    aborts the run: it is traced as ``tool.denied`` and delivered to the model
    as the tool error through the steering queue and no rewrite runs. A
    capped-route decision (SI-186) allows the call and is appended to
    ``routed_out``; when no list is supplied it is recorded on the hook
    runner's trace directly. A truthy ``updatedInput`` rewrite (SI-192) replaces
    the event's arguments in place and is appended to ``rewritten_out`` (or
    traced directly); its trace record carries only rule, bytes and digest.
    A consumed one-shot approval (SI-245) allows the call and is appended to
    ``approved_out`` (or traced directly as ``guard.approved``).
    """
    payload = _tool_pre_payload(
        event, tool_names, agent, cwd=cwd, result_path=result_path
    )
    results = hook_runner.fire("tool.pre", payload)
    denial = hooks_store.first_denial(results)
    if denial is None:
        rewrite = hooks_store.first_rewrite(results)
        if rewrite is not None:
            updated = rewrite.get("arguments")
            if _apply_tool_rewrite(event, updated):
                size, digest = _tool_arguments_fingerprint(updated)
                rewrite = dict(
                    rewrite,
                    tool=payload.get("tool") or "tool",
                    call_id=payload.get("call_id"),
                    bytes=size,
                    digest=digest,
                )
                rewrite.pop("arguments", None)
                if rewritten_out is not None:
                    rewritten_out.append(rewrite)
                else:
                    try:
                        hook_runner.run_trace.record(
                            _guard_rewritten_event(rewrite)
                        )
                    except Exception:
                        pass
        route = hooks_store.first_route(results)
        if route is not None:
            route = dict(
                route,
                tool=payload.get("tool") or "tool",
                call_id=payload.get("call_id"),
            )
            if routed_out is not None:
                routed_out.append(route)
            else:
                try:
                    hook_runner.run_trace.record(_guard_routed_event(route))
                except Exception:
                    pass
        approved = hooks_store.first_approved(results)
        if approved is not None:
            approved = dict(
                approved,
                tool=payload.get("tool") or "tool",
                call_id=payload.get("call_id"),
            )
            if approved_out is not None:
                approved_out.append(approved)
            else:
                try:
                    hook_runner.run_trace.record(_guard_approved_event(approved))
                except Exception:
                    pass
        return None
    denial = dict(
        denial, tool=payload.get("tool") or "tool", call_id=payload.get("call_id")
    )
    if db_path is not None or notice_dir is not None:
        _queue_tool_denial(db_path, run_id, denial, notice_dir=notice_dir)
    return denial


def _tool_denied_event(denial: dict) -> dict:
    """Synthetic stream event so the panel shows the blocked call."""
    data = {
        "toolName": denial.get("tool") or "tool",
        "toolCallId": denial.get("call_id"),
        "reason": denial.get("reason"),
        "hook": denial.get("hook"),
        # SI-099: stable guard-rule id; ``agentsctl metrics denials`` groups
        # on it. Absent for denials from hooks that emit no rule.
        "rule": denial.get("rule"),
        "success": False,
    }
    # SI-248: trace the rule and resolved program path only, never env values.
    if denial.get("resolved_path"):
        data["resolved_path"] = denial["resolved_path"]
    return {"type": "tool.denied", "data": data}


def _guard_routed_event(route: dict) -> dict:
    """Trace/events row for a capped bash-read route (SI-186)."""
    data = {
        "toolName": route.get("tool") or "tool",
        "toolCallId": route.get("call_id"),
        "rule": route.get("rule") or "guard_routed",
        "route": route.get("route") or "capped",
        "verb": route.get("verb"),
        "cap": route.get("cap"),
        "reason": route.get("reason"),
        "hook": route.get("hook"),
        "success": True,
    }
    # SI-248: warning-audit route records rule and resolved path only.
    if route.get("resolved_path"):
        data["resolved_path"] = route["resolved_path"]
    if route.get("warning"):
        data["warning"] = True
    return {"type": "guard.routed", "data": data}


def _guard_approved_event(approved: dict) -> dict:
    """Trace/events row for a consumed one-shot approval token (SI-245)."""
    return {
        "type": "guard.approved",
        "data": {
            "toolName": approved.get("tool") or "tool",
            "toolCallId": approved.get("call_id"),
            "rule": approved.get("rule") or "guard_approved",
            "approval_rule": approved.get("approval_rule"),
            "message_id": approved.get("message_id"),
            "reason": approved.get("reason"),
            "hook": approved.get("hook"),
            "success": True,
        },
    }


def _guard_rewritten_event(rewrite: dict) -> dict:
    """Trace/events row for an ``updatedInput`` rewrite (SI-192).

    Only the rule, byte size and digest of the rewritten arguments are
    recorded; the arguments themselves never reach the trace or events table.
    """
    return {
        "type": "guard.rewritten",
        "data": {
            "toolName": rewrite.get("tool") or "tool",
            "toolCallId": rewrite.get("call_id"),
            "rule": rewrite.get("rule") or "guard_rewritten",
            "bytes": int(rewrite.get("bytes") or 0),
            "digest": rewrite.get("digest"),
            "hook": rewrite.get("hook"),
            "success": True,
        },
    }


def _usage_delta(conn, settings: Settings, run_id: str, started_at: str, usage: dict, tokens: dict) -> dict:
    """Convert a resumed job's cumulative usage into this run's usage.

    Copilot's usage file reports the whole session on resume, so a 1-minute retry
    can appear to spend hundreds of millions of tokens. Subtract the previous run
    in the same session when its usage file is still present.
    """
    row = conn.execute("SELECT session_id FROM runs WHERE id = ?", (run_id,)).fetchone()
    session_id = row["session_id"] if row is not None else None
    if not session_id:
        return tokens
    session_start = str((usage or {}).get("sessionStartTime") or "")
    if session_start and session_start[:19] >= str(started_at)[:19]:
        return tokens  # fresh session; the usage file is not cumulative
    previous_run = conn.execute(
        """
        SELECT id FROM runs
        WHERE session_id = ? AND id != ? AND started_at < ?
        ORDER BY started_at DESC LIMIT 1
        """,
        (session_id, run_id, started_at),
    ).fetchone()
    if previous_run is None:
        return tokens
    try:
        previous = _summarise_usage(
            json.loads((settings.out_dir / previous_run["id"] / "usage.json").read_text(encoding="utf-8"))
        )
    except (OSError, json.JSONDecodeError):
        return tokens
    delta = dict(tokens)
    for key, value in list(delta.items()):
        prior = previous.get(key)
        if isinstance(value, (int, float)) and isinstance(prior, (int, float)):
            delta[key] = max(0, value - prior)
    # ``models`` and ``agents`` are dicts of dicts, so the numeric loop above
    # skips them; without this the per-model/per-agent rows stay cumulative
    # while the run totals are deltas, and metrics counted the previous run's
    # tokens a second time.
    for key in ("models", "agents"):
        _subtract_usage_maps(delta.get(key), previous.get(key))
    return delta


def _subtract_usage_maps(current, prior) -> None:
    """Subtract ``prior``'s numeric leaves from ``current`` in place."""
    if not isinstance(current, dict) or not isinstance(prior, dict):
        return
    for name, totals in current.items():
        before = prior.get(name)
        if isinstance(totals, dict) and isinstance(before, dict):
            _subtract_usage_maps(totals, before)
            continue
        if isinstance(totals, (int, float)) and not isinstance(totals, bool) \
                and isinstance(before, (int, float)):
            current[name] = max(0, totals - before)


def _usage_totals(block: dict, tier: str | None = None) -> tuple[dict, dict]:
    totals = {"inputTokens": 0, "outputTokens": 0, "cacheReadTokens": 0, "cacheWriteTokens": 0, "reasoningTokens": 0}
    models = block.get("modelMetrics") if isinstance(block, dict) else None
    per_model: dict[str, dict] = {}
    if isinstance(models, dict):
        for name, metrics in models.items():
            model_usage = (metrics or {}).get("usage") or {}
            model_totals = {}
            for key in totals:
                value = model_usage.get(key)
                if isinstance(value, (int, float)):
                    model_totals[key] = int(value)
                    totals[key] += int(value)
            if tier:
                model_totals["tier"] = tier
            per_model[str(name)] = model_totals
    totals["totalNanoAiu"] = block.get("totalNanoAiu") if isinstance(block, dict) else None
    return totals, per_model


def _summarise_usage(usage: dict, tier: str | None = None) -> dict:
    totals, per_model = _usage_totals(usage or {}, tier=tier)
    if per_model:
        # Kept per model so `metrics --json` can attribute runs and tokens
        # (SI-031). Older run rows simply lack this key.
        totals["models"] = per_model
    totals["premiumRequests"] = usage.get("totalPremiumRequestCost") if isinstance(usage, dict) else None
    # SI-124: ``agentMetrics`` partitions the same session by conversation, so
    # a parent that spawns a subagent can be reported under the child as well
    # as the parent instead of folding every child token into one total.
    agent_metrics = usage.get("agentMetrics") if isinstance(usage, dict) else None
    if isinstance(agent_metrics, dict) and agent_metrics:
        per_agent: dict[str, dict] = {}
        for name, block in agent_metrics.items():
            agent_totals, _ = _usage_totals(block or {}, tier=tier)
            per_agent[str(name)] = agent_totals
        totals["agents"] = per_agent
    return totals


def _finished_run_tokens(
    conn, settings: Settings, run_id: str, usage: dict, tokens: dict
) -> dict:
    """Per-run tokens for a suspended job run.

    The Copilot usage file is session-cumulative on resume, so a pause/restart
    suspension must store this run's delta like a normal completion. Otherwise
    ``tokens_json`` rows for a restart chain repeat earlier runs' tokens and
    metrics/history/task totals double count them.
    """
    try:
        row = conn.execute(
            "SELECT mode, started_at FROM runs WHERE id = ?", (run_id,)
        ).fetchone()
    except Exception:
        row = None
    if row is None:
        return tokens
    mode = row["mode"] if hasattr(row, "keys") else row[0]
    started_at = row["started_at"] if hasattr(row, "keys") else row[1]
    if str(mode or "") != "job":
        return tokens
    return _usage_delta(
        conn, settings, run_id, str(started_at or ""), usage or {}, tokens
    )


def _read_usage(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}


def _tail(path: Path, limit: int = 500) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""
    if not text:
        return ""
    return " ".join(text.splitlines())[-limit:]


# ---------------------------------------------------------------------------
# Memory and journal
# ---------------------------------------------------------------------------


def _persist_memories(conn, settings: Settings, agent: AgentConfig, message, run_id: str, result: AgentResult) -> None:
    profile_dir = agent.profile_dir(settings.home)
    for item in result.memories:
        shape_error = memory_store.fact_shape_error(item.get("key"), item.get("value"))
        if shape_error:
            db.audit(
                conn,
                "memory-writer",
                "memory.invalid",
                message["id"],
                {
                    "key": item.get("key"),
                    "reason": shape_error,
                    "run": run_id,
                },
            )
            continue
        scope, owner = memory_store.normalize_scope(item.get("scope"), agent.name)
        # A time-scoped fact may carry expires_at in the result contract; an
        # unparseable value is ignored rather than failing the run's side effects.
        try:
            expires_at = memory_store.default_expires_at(
                item["key"], item.get("expires_at")
            )
        except ValueError:
            try:
                expires_at = memory_store.default_expires_at(item["key"])
            except ValueError:
                expires_at = None
        memory_store.upsert(
            conn,
            scope=scope,
            owner=owner,
            key=item["key"],
            value=item["value"],
            confidence=float(item.get("confidence", 0.7)),
            source_message=message["id"],
            source_run=run_id,
            expires_at=expires_at,
        )
        memory_store.append_fact(
            settings.home,
            scope,
            profile_dir,
            item["key"],
            item["value"],
            source=message["id"],
        )


SPILL_PATTERNS = ("tool-*.log", "history-*.log")


def spill_paths(settings: Settings, run_id: str) -> list[Path]:
    """Spill files a run left under its trace directory (SI-144).

    The context budget writes omitted tool bytes to ``tool-<n>.log`` and
    replayed-history bytes to ``history-<n>.log``. Only those are spill files:
    ``events.jsonl`` and anything else in the run directory is left alone.
    """
    directory = trace_store.runs_dir(settings.runtime_dir) / str(run_id)
    if not directory.is_dir():
        return []
    found: dict[Path, None] = {}
    for pattern in SPILL_PATTERNS:
        try:
            for path in directory.glob(pattern):
                if path.is_file():
                    found[path] = None
        except OSError:
            continue
    return sorted(found, key=lambda path: path.name)


def _spill_candidates(path: Path, settings: Settings) -> list[str]:
    """Every form in which a citation may name a spill file."""
    candidates = [str(path)]
    try:
        resolved = str(path.resolve())
        if resolved not in candidates:
            candidates.append(resolved)
    except OSError:
        pass
    try:
        rel = str(path.relative_to(settings.home))
        if rel not in candidates:
            candidates.append(rel)
    except ValueError:
        pass
    return candidates


def _spill_cited_elsewhere(conn, candidates: list[str]) -> bool:
    """True when any durable message, outbox body or artifact names the path."""
    for table, columns in (
        ("outbox", ("subject", "body", "attachments")),
        ("messages", ("subject", "body")),
    ):
        clauses = [
            f"instr(COALESCE({column}, ''), ?) > 0"
            for column in columns
            for _ in candidates
        ]
        params = tuple(
            candidate for _ in columns for candidate in candidates
        )
        try:
            row = conn.execute(
                f"SELECT 1 FROM {table} WHERE {' OR '.join(clauses)} LIMIT 1",
                params,
            ).fetchone()
        except sqlite3.Error:
            continue
        if row is not None:
            return True
    try:
        rows = conn.execute("SELECT path FROM artifacts").fetchall()
    except sqlite3.Error:
        rows = []
    for row in rows:
        value = str(row[0] or "")
        if not value:
            continue
        for candidate in candidates:
            try:
                if Path(value).resolve() == Path(candidate).resolve():
                    return True
            except OSError:
                if value == candidate:
                    return True
    return False


def _spill_references_dir(path: Path, settings: Settings, result: AgentResult) -> bool:
    """True when an artifact cites a directory that contains the spill file."""
    for item in (result.artifacts or []) if result is not None else []:
        url = str((item or {}).get("url") or "").strip()
        if not url:
            continue
        if url.startswith("file://"):
            url = url[7:]
        candidate = Path(url)
        if not candidate.is_absolute():
            candidate = settings.home / candidate
        try:
            if candidate.is_dir() and path.resolve().is_relative_to(candidate.resolve()):
                return True
        except (OSError, ValueError):
            continue
    return False


def _record_reclaimed_spills(
    conn, run_id: str, paths: list[str], reclaimed_bytes: int
) -> None:
    """Store reclaimed spill paths/bytes on the run's context meta for report."""
    row = conn.execute(
        "SELECT tokens_json FROM runs WHERE id = ?", (run_id,)
    ).fetchone()
    tokens = db.loads(row["tokens_json"], {}) if row is not None else {}
    if not isinstance(tokens, dict):
        tokens = {}
    context = tokens.get("context") if isinstance(tokens.get("context"), dict) else {}
    context = dict(context)
    context["spills_reclaimed_bytes"] = int(
        context.get("spills_reclaimed_bytes", 0) or 0
    ) + int(reclaimed_bytes)
    context["spills_reclaimed_paths"] = list(
        dict.fromkeys(
            [*(context.get("spills_reclaimed_paths") or []), *paths]
        )
    )
    tokens["context"] = context
    conn.execute(
        "UPDATE runs SET tokens_json = ? WHERE id = ?", (db.dumps(tokens), run_id)
    )


def reclaim_spills(
    conn,
    settings: Settings,
    run_id: str,
    *,
    result: AgentResult | None = None,
) -> dict:
    """Delete a finished run's spill files unless a citation or artifact references them.

    SI-144: the spill files are the recoverable copy of tool bytes elided from
    the prompt, and once the run has produced its result, journal and outbox
    they are only kept when something durable still points at them: the run's
    result (summary, questions, artifacts, next actions, memories), a message
    or outbox body citing the path, an artifact path, or an artifact directory
    containing the file. Removal is best-effort and never fails the run; the
    bytes removed are recorded on the run's ``tokens_json.context`` as
    ``spills_reclaimed_bytes`` so ``context report`` can show them.
    """
    spills = spill_paths(settings, run_id)
    if not spills:
        return {"reclaimed_bytes": 0, "deleted": [], "kept": []}
    try:
        reference = json.dumps(
            result.to_dict() if result is not None else {},
            ensure_ascii=False,
            default=str,
        )
    except Exception:
        reference = str(getattr(result, "summary", "") or "")
    deleted: list[str] = []
    kept: list[str] = []
    reclaimed_bytes = 0
    for path in spills:
        text = str(path)
        candidates = _spill_candidates(path, settings)
        if (
            any(candidate in reference for candidate in candidates)
            or _spill_cited_elsewhere(conn, candidates)
            or _spill_references_dir(path, settings, result)
        ):
            kept.append(text)
            continue
        try:
            size = path.stat().st_size
            path.unlink()
        except OSError:
            kept.append(text)
            continue
        reclaimed_bytes += size
        deleted.append(text)
    if deleted:
        _record_reclaimed_spills(conn, run_id, deleted, reclaimed_bytes)
        db.audit(
            conn,
            "supervisor",
            "context.spills_reclaimed",
            run_id,
            {
                "bytes": reclaimed_bytes,
                "paths": deleted,
                "kept": kept,
            },
        )
    return {"reclaimed_bytes": reclaimed_bytes, "deleted": deleted, "kept": kept}


def _cap_handoff(
    conn,
    message,
    run_id: str | None,
    result: AgentResult,
    *,
    out_dir: Path,
    rewrite: bool = False,
) -> list[dict]:
    """Cap summary/action bodies and spill the full text under the run dir.

    Capping happens here, not in the child, so the enqueued message (and every
    prompt that carries it) is bounded while the full text stays retrievable.
    """
    records = handoff_caps.cap_result(result, out_dir)
    if not records:
        return records
    db.audit(
        conn,
        "supervisor",
        "handoff.capped",
        message["id"],
        {"run": run_id, "caps": records},
    )
    if rewrite:
        path = Path(out_dir) / "result.json"
        if path.is_file():
            try:
                path.write_text(json.dumps(result.to_dict(), indent=2) + "\n", encoding="utf-8")
            except OSError:
                pass
    return records


def _handoff(conn, settings: Settings, org: Org, agent: AgentConfig, message, run_id: str, result: AgentResult, mailbox) -> list[str]:
    """Apply a partial result written mid-run, so delegation is not hostage to the run.

    A lead that delegates and then keeps working (or dies) must not leave the
    delegated work queued behind it. The agent writes ``result.json`` with
    ``next_actions`` and ``status: "handoff"``; this enqueues those actions
    immediately. The final result is still read at the end of the run but the
    final ``result.json`` usually repeats the handoff actions verbatim, so
    enqueue identity is scoped to the run and derived from the action content:
    a repeated action is suppressed, while a new action is still enqueued.
    Memories and the journal entry are left to the end of the run, which reads
    the final result.

    Returns the ids of the messages created. An empty list means the handoff
    carried nothing usable (no valid ``next_actions``), so the caller should
    keep watching for a later handoff write.
    """
    handoff_failures: list[dict] = []
    _cap_handoff(conn, message, run_id, result, out_dir=settings.out_dir / run_id)
    created = _enqueue_actions(
        conn, org, agent, message, result, mailbox, run_id=run_id,
        failures=handoff_failures, site=location.load(settings).name,
    )
    for item in handoff_failures:
        print(
            f"warning: handoff action not enqueued for {message['id']} "
            f"({item['to']}: {item['subject']}): {item['error']}",
            file=sys.stderr,
            flush=True,
        )
    db.audit(
        conn,
        agent.name,
        "run.handoff",
        message["id"],
        {
            "run": run_id,
            "actions": created,
            "failures": handoff_failures,
            "summary": result.summary[:500],
        },
    )
    if handoff_failures:
        db.audit(
            conn,
            agent.name,
            "run.handoff_delegation_failed",
            message["id"],
            {"run": run_id, "failures": handoff_failures},
        )
    return created


def _read_handoff(path: Path) -> AgentResult | None:
    """Return the partial result when the agent has written a handoff, else None."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or str(data.get("status") or "").strip().lower() != "handoff":
        return None
    try:
        partial = AgentResult.from_dict(data)
    except ValidationError:
        return None
    # from_dict coerces unknown statuses; keep the marker so the caller can tell.
    partial.status = "handoff"
    return partial


def _journal(settings: Settings, agent: AgentConfig, message, run_id: str, result: AgentResult, exit_code) -> None:
    lines = [
        f"## {db.iso()} — {message['subject']}",
        "",
        f"- message: `{message['id']}` ({message['type']} from {message['sender']})",
        f"- run: `{run_id}`, status **{result.status}**, exit {exit_code}",
        f"- summary: {result.summary or '(none)'}",
    ]
    if result.artifacts:
        lines.append(
            "- artifacts: "
            + ", ".join(
                f"{a.get('type')}:{a.get('url')}"
                for a in result.artifacts
                if a.get("url") or a.get("description")
            )
        )
    if result.questions:
        lines.append("- questions: " + "; ".join(result.questions))
    if result.next_actions:
        lines.append("- delegated: " + "; ".join(f"{a['to']}: {a['subject']}" for a in result.next_actions))
    lines.append("")
    memory_store.journal_append(agent.profile_dir(settings.home), "\n".join(lines), source=run_id)


def _was_registered_agent(conn, name: str) -> bool:
    """True when ``name`` is in the agents table, i.e. it was once in the roster."""
    row = conn.execute("SELECT 1 FROM agents WHERE name = ?", (name,)).fetchone()
    return row is not None


def _note_delegation_failures(summary: str, failures: list[dict]) -> str:
    """Append dropped-delegation warnings so a lead cannot report silent success."""
    lines = [
        f"{item['to']}: {item['subject']} ({item['error']}"
        + (f", reason={item['reason']}" if item.get("reason") else "")
        + (
            f", risks={','.join(item['risks'])}"
            if item.get("risks")
            else ""
        )
        + ")"
        for item in failures
    ]
    note = "FAILED DELEGATIONS (not enqueued): " + "; ".join(lines)
    return f"{summary}\n\n{note}" if summary else note


def _persist_delegation_outcome(
    conn,
    result_path: Path,
    run_id: str,
    result: AgentResult,
    *,
    stop_cause: str | None,
    missing_result: bool,
    execution,
    checkpoint_recovery,
) -> None:
    """Rewrite result.json and the run row after refusal notes mutate a result.

    The first final write predates ``_enqueue_actions``; without this second
    write a dropped delegation only existed in memory and the stored result
    still read as a clean done.
    """
    _write_final_result(
        result_path,
        result,
        stop_cause,
        loop_guard=execution.loop_guard,
        cause="missing-result" if missing_result else None,
        turns=execution.turns,
        task_budget=execution.task_budget,
        checkpoint_recovery=checkpoint_recovery,
    )
    conn.execute(
        "UPDATE runs SET result_json = ? WHERE id = ?",
        (db.dumps(result.to_dict()), run_id),
    )


def _note_routing_warnings(summary: str, warnings: list[dict]) -> str:
    """Append warn-only routing mismatches so the summary shows them (P5)."""
    lines = [
        f"{item['to']}: {item['subject']} ({item['detail']}, reason=routing)"
        for item in warnings
    ]
    note = "ROUTING WARNINGS (still enqueued; warn-only this release): " + "; ".join(lines)
    return f"{summary}\n\n{note}" if summary else note


def _action_project(action: dict, message) -> str | None:
    """Resolve the project tag for one dispatched ``next_action``.

    The top-level ``project`` field wins. Older dispatchers parked it in
    ``inputs.project`` because the output contract omitted the field; the
    parent message's project is the final fallback.
    """
    explicit = str(action.get("project") or "").strip()
    if explicit:
        return explicit
    inputs = action.get("inputs")
    if isinstance(inputs, dict):
        nested = inputs.get("project")
        if isinstance(nested, str) and nested.strip():
            return nested.strip()
    try:
        parent = message["project"]
    except (KeyError, IndexError, TypeError):
        return None
    return parent if parent else None


def _action_gate(
    conn, action: dict, previous_id: str | None, project: str | None = None
) -> tuple[list[str], str | None, str | None]:
    """Resolve one action's chain declaration to ``(deps, deadline, error)``.

    ``depends_on_previous`` names the id of the action created immediately
    before this one in the same ``next_actions`` list; the caller passes None
    when that predecessor was dropped, which refuses this action. Explicit
    preconditions are validated here, so a typo drops only this action.
    """
    invalid = action.get("invalid_gate")
    if invalid:
        return [], None, f"invalid chain declaration: {invalid}"
    deps = gates.normalize_deps(action.get("depends_on"))
    if action.get("depends_on_previous"):
        if previous_id is None:
            return [], None, (
                "depends_on_previous: the preceding next_action was not created "
                "(unknown recipient, budget rejection or rejected chain)"
            )
        deps.insert(0, f"msg:{previous_id}")
    try:
        deps = gates.validate_deps(
            conn,
            deps,
            subject=str(action.get("subject") or ""),
            body=str(action.get("body") or ""),
            project=project,
        ) if deps else []
        deadline = action.get("gate_deadline")
        if deadline:
            deadline = gates.validate_deadline(deadline)
    except ValueError as exc:
        return [], None, str(exc)
    return deps, deadline, None


def _enqueue_actions(
    conn,
    org: Org,
    agent: AgentConfig,
    message,
    result: AgentResult,
    mailbox,
    run_id: str | None = None,
    failures: list[dict] | None = None,
    warnings: list[dict] | None = None,
    site: str | None = None,
    now: datetime | None = None,
) -> list[str]:
    created: list[str] = []
    budget_policy = delegation_budget.policy(org)
    now = now or datetime.now(timezone.utc)
    chain_policy = chain_guard.policy(org)
    # Older callers (and tests) pass a partial message row; a missing type is a
    # plain task, never a report.
    try:
        parent_type = message["type"] if "type" in message.keys() else ""
    except (AttributeError, KeyError, IndexError):
        parent_type = ""
    parent_root = chain_guard.thread_root(conn, message)
    report_tasks = 0
    routing_table = dispatch_routing.load_table(getattr(org, "source", None))
    # The action created immediately before the current one. Reset each
    # iteration: a dropped predecessor must refuse depends_on_previous rather
    # than silently gate on an older, unrelated link.
    previous_action_id: str | None = None
    previous_action_created = False
    for index, action in enumerate(result.next_actions):
        resolved_previous = previous_action_id if previous_action_created else None
        previous_action_id = None
        previous_action_created = False
        if action["to"] not in org.agents:
            if not _was_registered_agent(conn, action["to"]):
                db.audit(
                    conn, agent.name, "action.unknown_agent", message["id"], {"to": action["to"]}
                )
                if failures is not None:
                    failures.append(
                        {"to": action["to"], "subject": action["subject"], "error": "unknown agent"}
                    )
                continue
            # The registry shrank: this agent was registered before, so the
            # delegation is queued rather than dropped. Restoring the registry
            # then delivers the work instead of silently losing it.
            db.audit(
                conn,
                agent.name,
                "action.kept_for_removed_agent",
                message["id"],
                {"to": action["to"]},
            )
        action_project = _action_project(action, message)
        route = routing.classify(
            org,
            project_slug=action_project,
            subject=str(action["subject"] or ""),
            body=str(action["body"] or ""),
            site=site,
            now=now,
        )
        if route.redirect and site is not None:
            db.audit(
                conn,
                agent.name,
                "action.redirected",
                message["id"],
                {
                    "run": run_id,
                    "index": index,
                    "to": action["to"],
                    "subject": action["subject"],
                    "project": route.project,
                    "owner": route.owner,
                    "reason": route.reason,
                },
            )
            if failures is not None:
                failures.append(
                    {
                        "to": action["to"],
                        "subject": action["subject"],
                        "error": f"redirected to {route.owner}: {route.reason}",
                        "reason": "office_window",
                    }
                )
            print(
                f"warning: action redirected for {message['id']} "
                f"(index {index}, owner={route.owner}): {action['subject']}",
                file=sys.stderr,
                flush=True,
            )
            continue
        # P5 (warn-only): a category the recipient does not own is recorded in
        # the summary and the audit log, but the action is still dispatched.
        routing_reason = dispatch_routing.violation(routing_table, action["to"], action)
        if routing_reason:
            routing_category = dispatch_routing.category_for(
                action,
                allowed=dispatch_routing.allowed_for(routing_table, action["to"]),
            )
            db.audit(
                conn,
                agent.name,
                "action.routing_warn",
                message["id"],
                {
                    "run": run_id,
                    "index": index,
                    "to": action["to"],
                    "subject": action["subject"],
                    "category": routing_category,
                    "reason": "routing",
                    "detail": routing_reason,
                },
            )
            if warnings is not None:
                warnings.append(
                    {
                        "to": action["to"],
                        "subject": action["subject"],
                        "category": routing_category,
                        "detail": routing_reason,
                    }
                )
        # SI-055: estimate the child run and refuse it before any row exists.
        # A rejected delegation writes no message and no run row; the parent
        # gets a machine-readable reason to act on.
        action_estimate = delegation_budget.estimate(conn, action["to"], action["body"])
        judgement = delegation_budget.verdict(conn, agent.name, action_estimate, budget_policy)
        action["estimate"] = {**action_estimate, **{
            "allowed": judgement["allowed"],
            "reason": judgement["reason"],
            "enforced": judgement["enforced"],
        }}
        if not judgement["allowed"]:
            db.audit(
                conn,
                agent.name,
                "action.rejected_budget",
                message["id"],
                {
                    "run": run_id,
                    "index": index,
                    "to": action["to"],
                    "subject": action["subject"],
                    "reason": judgement["reason"],
                    "detail": judgement["detail"],
                    "estimate": action_estimate,
                    "parent_remaining_tokens": judgement["parent_remaining_tokens"],
                },
            )
            if failures is not None:
                failures.append(
                    {
                        "to": action["to"],
                        "subject": action["subject"],
                        "error": f"rejected: {judgement['detail']}",
                        "reason": judgement["reason"],
                        "estimate": action_estimate,
                    }
                )
            print(
                f"warning: delegation rejected for {message['id']} "
                f"(reason={judgement['reason']}, index {index}): {action['subject']}",
                file=sys.stderr,
                flush=True,
            )
            continue
        # 2026-12-02 (#1100 cascade): a thread that has become a chain of
        # reports about reports is refused before it writes a row. Replying to
        # the thread root resets the depth, which is the convergence move.
        chain_check = chain_guard.verdict(
            conn,
            sender=agent.name,
            msg_type=action["type"],
            reply_to=message["id"],
            chain_policy=chain_policy,
        )
        chain_reason = "" if chain_check["allowed"] else chain_check["reason"]
        chain_detail = "" if chain_check["allowed"] else chain_check["detail"]
        # A chain_depth refusal is auto-recovered by re-rooting the reply at the
        # thread root (depth 1, WORKFLOWS rule 11) instead of silently dropping
        # the delegation. The root id and the delegating parent stay in refs.
        reroot = None
        reroot_attempt = None
        root_exists = False
        if (
            chain_reason == chain_guard.REASON_DEPTH
            and parent_root
            and parent_root != message["id"]
        ):
            root_exists = bool(
                conn.execute(
                    "SELECT 1 FROM messages WHERE id = ?", (parent_root,)
                ).fetchone()
            )
        if root_exists:
            reroot_check = chain_guard.verdict(
                conn,
                sender=agent.name,
                msg_type=action["type"],
                reply_to=parent_root,
                chain_policy=chain_policy,
            )
            reroot_attempt = {
                "root_id": parent_root,
                "depth": reroot_check["depth"],
                "allowed": bool(reroot_check["allowed"]),
            }
            if reroot_check["allowed"]:
                reroot = {
                    "from": message["id"],
                    "from_depth": chain_check["depth"],
                    "cap": int(chain_policy.get("max_depth") or chain_guard.DEFAULT_MAX_DEPTH),
                    "root_id": parent_root,
                }
                chain_reason = ""
                chain_detail = ""
        if (
            not chain_reason
            and chain_check["enforced"]
            and parent_type == "report"
            and action["type"] == "task"
            and report_tasks >= int(chain_policy.get("max_tasks_from_report") or 0)
        ):
            chain_reason = chain_guard.REASON_FANOUT
            chain_detail = (
                f"a report may spawn at most {chain_policy.get('max_tasks_from_report')} "
                "task(s); answer in-channel or fold the work into the reported artifact"
            )
        if parent_type == "report" and action["type"] == "task":
            report_tasks += 1
        if chain_reason:
            rejected_detail = {
                "run": run_id,
                "index": index,
                "to": action["to"],
                "subject": action["subject"],
                "reason": chain_reason,
                "depth": chain_check["depth"],
                "detail": chain_detail,
            }
            if reroot_attempt is not None:
                rejected_detail["reroot"] = reroot_attempt
            db.audit(
                conn,
                agent.name,
                "action.rejected_chain",
                message["id"],
                rejected_detail,
            )
            if failures is not None:
                failures.append(
                    {
                        "to": action["to"],
                        "subject": action["subject"],
                        "error": f"rejected: {chain_detail}",
                        "reason": chain_reason,
                    }
                )
            print(
                f"warning: chained action rejected for {message['id']} "
                f"(reason={chain_reason}, depth={chain_check['depth']}, index {index}): "
                f"{action['subject']}",
                file=sys.stderr,
                flush=True,
            )
            continue
        if reroot is not None:
            db.audit(
                conn,
                agent.name,
                "action.chain_rerooted",
                message["id"],
                {
                    "run": run_id,
                    "index": index,
                    "to": action["to"],
                    "subject": action["subject"],
                    "reason": chain_guard.REASON_DEPTH,
                    "depth": chain_check["depth"],
                    "cap": reroot["cap"],
                    "root_id": reroot["root_id"],
                    "reply_to": reroot["root_id"],
                    "parent": message["id"],
                },
            )
            print(
                f"notice: chain_depth rerooted for {message['id']} "
                f"(depth={chain_check['depth']}, cap={reroot['cap']}, "
                f"reply_to={reroot['root_id']}, index {index}): {action['subject']}",
                file=sys.stderr,
                flush=True,
            )
        # SI-221: optional typed inputs on a next_action. Invalid or oversized
        # inputs refuse only this action; omitted keeps the pre-inputs payload.
        if "invalid_inputs" in action:
            inputs_problem = str(action["invalid_inputs"])
            db.audit(
                conn,
                agent.name,
                "action.invalid_inputs",
                message["id"],
                {
                    "run": run_id,
                    "index": index,
                    "to": action["to"],
                    "subject": action["subject"],
                    "error": inputs_problem,
                },
            )
            if failures is not None:
                failures.append(
                    {
                        "to": action["to"],
                        "subject": action["subject"],
                        "error": f"rejected: {inputs_problem}",
                        "reason": "inputs",
                    }
                )
            print(
                f"warning: inputs action rejected for {message['id']} "
                f"(index {index}): {action['subject']}: {inputs_problem}",
                file=sys.stderr,
                flush=True,
            )
            continue
        # Chain declaration (docs/gating.md): validated before any row exists.
        # A malformed precondition or a missing predecessor refuses only this
        # action, through the same failures path as an unknown recipient.
        gate_deps, gate_deadline, gate_error = _action_gate(
            conn, action, resolved_previous, project=action_project
        )
        if gate_error:
            db.audit(
                conn,
                agent.name,
                "action.invalid_gate",
                message["id"],
                {
                    "run": run_id,
                    "index": index,
                    "to": action["to"],
                    "subject": action["subject"],
                    "error": gate_error,
                },
            )
            if failures is not None:
                failures.append(
                    {
                        "to": action["to"],
                        "subject": action["subject"],
                        "error": f"rejected: {gate_error}",
                        "reason": "gate",
                    }
                )
            print(
                f"warning: gated action rejected for {message['id']} "
                f"(index {index}): {action['subject']}: {gate_error}",
                file=sys.stderr,
                flush=True,
            )
            continue
        # and additionally per exact content, and per intent. The mid-run
        # handoff and the final result of one run are two separate writes: the
        # agent may reword the body between them, so identity cannot rest on the
        # body. A recurring scheduler tick is a new source message every run, so
        # identity cannot rest on the source message either: the intent key
        # (recipient + normalised subject, no body, no source id) is what
        # collapses identical ticks into the task already in flight.
        # An explicit key supplied by the caller stays the stored, authoritative
        # idempotency key, but it is not a scope/content/intent key. Compute
        # those as well and check the explicit key first: the handoff may carry
        # an explicit key while the final result of the same run does not, and
        # the row must still be discoverable by the keys the final dispatch
        # derives (2026-11-21: explicit-key handoffs duplicated the final task).
        explicit_key = str(action.get("idempotency_key") or "").strip() or None
        dedupe_key = inbox.dispatch_idempotency_key(
            action["to"], action["subject"], action["body"], message["root_id"]
        )
        scope_key = inbox.dispatch_scope_key(
            agent.name, message["id"], action["to"], action["subject"]
        )
        intent_key = inbox.dispatch_intent_key(action["to"], action["subject"])
        source_key = inbox.dispatch_source_key(agent.name, message["id"], action["to"])
        alias_keys = [scope_key, dedupe_key, intent_key, source_key]
        if explicit_key:
            alias_keys.append(explicit_key)
        lookup_keys = ([explicit_key] if explicit_key else []) + [
            scope_key,
            dedupe_key,
            intent_key,
        ]
        idempotency_key = explicit_key or inbox.new_dispatch_key(intent_key)
        # Built before the duplicate check so a suppressed subject variant can
        # fold its rewritten body into the stored task as a coalesced note.
        refs = {"root_message": message["id"], "estimate": action.get("estimate")}
        if reroot is not None:
            refs["chain_rerooted"] = {
                "from_message": reroot["from"],
                "from_depth": reroot["from_depth"],
                "cap": reroot["cap"],
                "reply_to": reroot["root_id"],
            }
        if gate_deps:
            refs["depends_on"] = gate_deps
        if gate_deadline:
            refs["gate_deadline"] = gate_deadline
        # SI-221: typed handoff inputs travel in refs.inputs so the child
        # prompt renders them; absent means no key and byte-identical payload.
        if isinstance(action.get("inputs"), dict) and action["inputs"]:
            refs["inputs"] = dict(action["inputs"])
        try:
            envelope = Envelope.from_dict(
                {
                    "to": action["to"],
                    "from": agent.name,
                    "type": action["type"],
                    "subject": action["subject"],
                    "body": action["body"],
                    "project": action_project,
                    "priority": action.get("priority", "normal"),
                    "root_id": (reroot["root_id"] if reroot else message["root_id"]),
                    "reply_to": (reroot["root_id"] if reroot else message["id"]),
                    "expects_reply": action["type"] in {"task", "question", "review_request"},
                    "idempotency_key": idempotency_key,
                    "refs": refs,
                }
            )
        except ValidationError as exc:
            db.audit(conn, agent.name, "action.invalid", message["id"], {"error": str(exc)})
            if failures is not None:
                failures.append(
                    {"to": action["to"], "subject": action["subject"], "error": str(exc)}
                )
            continue
        # The id names a coalesced note when this action turns out to be a
        # reworded variant of one already queued; finalize() is idempotent.
        envelope.finalize()
        duplicate = None
        matched_key = None
        for lookup_key in lookup_keys:
            duplicate = inbox.find_dispatch_duplicate(conn, lookup_key)
            if duplicate is not None:
                matched_key = lookup_key
                break
        if duplicate is None:
            # A handoff and its final result are two writes of one delegation
            # and the agent may reword the *subject* between them; the exact
            # subject keys above cannot see that. Same source message, same
            # recipient, closely overlapping task scope: one task.
            duplicate = inbox.find_reworded_dispatch_duplicate(
                conn,
                agent.name,
                message["id"],
                action["to"],
                action["subject"],
                action["body"],
                message_type=action.get("type") or "task",
            )
            if duplicate is not None:
                matched_key = source_key
        if duplicate is not None:
            # A match on the explicit key alone says nothing about this action's
            # scope/content/intent: reusing a key for other work is misuse, and
            # recording the incoming aliases would let a later dispatch of that
            # other work collapse into a row that never carried it (2026-12-01
            # review 6143524 on #1087; same defect as the enqueue backfill).
            # Backfill from the matched row instead, as inbox.enqueue does.
            backfilled_from_row = matched_key == explicit_key
            recorded_keys = alias_keys
            if backfilled_from_row:
                stored = conn.execute(
                    "SELECT recipient, subject, body, root_id FROM messages WHERE id = ?",
                    (duplicate["id"],),
                ).fetchone()
                recorded_keys = [
                    inbox.dispatch_idempotency_key(
                        stored["recipient"], stored["subject"], stored["body"], stored["root_id"]
                    ),
                    inbox.dispatch_intent_key(stored["recipient"], stored["subject"]),
                ]
            inbox.record_dispatch_keys(conn, duplicate["id"], recorded_keys)
            if matched_key == source_key:
                # The rewritten body may carry detail the first wording did not
                # (file:line findings, a reversed directive). Fold it into the
                # stored task as a coalesced note instead of dropping it.
                inbox.merge_coalesced_note(
                    conn,
                    envelope,
                    duplicate["id"],
                    {"kind": "subject", "ref": action["subject"], "intent": "reword"},
                )
            created.append(duplicate["id"])
            previous_action_id = duplicate["id"]
            previous_action_created = True
            db.audit(
                conn,
                agent.name,
                "message.deduplicated",
                message["id"],
                {
                    "run": run_id,
                    "index": index,
                    "to": action["to"],
                    "subject": action["subject"],
                    "message": duplicate["id"],
                    "state": duplicate["state"],
                    "key": matched_key,
                    "match": "subject_variant" if matched_key == source_key else "exact_key",
                    "scope_key": scope_key,
                    "content_key": dedupe_key,
                    "intent_key": intent_key,
                    "aliases": "stored_row" if backfilled_from_row else "incoming_action",
                },
            )
            print(
                f"warning: duplicate next_action suppressed for {message['id']} "
                f"(run {run_id or 'run'}, index {index}) -> existing {duplicate['id']}: {action['subject']}",
                file=sys.stderr,
                flush=True,
            )
            continue
        cancellation: dict = {}
        created_id = inbox.enqueue(
            conn, envelope, mailbox, list(org.agents), org=org, cancelled=cancellation
        )
        if cancellation:
            # SI-209: a review dispatch cancelled by the review-targeting rule
            # is a delegation that never happened. Report it in the parent
            # summary and the delegation-failed audit instead of letting the
            # parent believe a reviewer is on the way.
            risks = cancellation.get("risks") or []
            error = (
                "not queued: dispatch cancelled (code=review_trigger: "
                + str(cancellation.get("reason") or "no trigger cited")
                + ")"
            )
            db.audit(
                conn,
                agent.name,
                "action.delegation_cancelled",
                message["id"],
                {
                    "run": run_id,
                    "index": index,
                    "to": action["to"],
                    "subject": action["subject"],
                    "message": created_id,
                    "code": cancellation.get("code") or "review_trigger",
                    "reason": cancellation.get("reason") or "",
                    "risks": list(risks),
                    "error": error,
                },
            )
            if failures is not None:
                failures.append(
                    {
                        "to": action["to"],
                        "subject": action["subject"],
                        "error": error,
                        "reason": cancellation.get("code") or "review_trigger",
                        "risks": list(risks),
                    }
                )
            print(
                f"warning: next_action cancelled for {message['id']} "
                f"(run {run_id or 'run'}, index {index}, code="
                f"{cancellation.get('code') or 'review_trigger'}): {action['subject']}",
                file=sys.stderr,
                flush=True,
            )
            previous_action_id = None
            previous_action_created = False
            continue
        inbox.record_dispatch_keys(conn, created_id, alias_keys)
        created.append(created_id)
        previous_action_id = created_id
        previous_action_created = True
        if gate_deps or gate_deadline:
            db.audit(
                conn,
                agent.name,
                "action.gated",
                created_id,
                {
                    "run": run_id,
                    "index": index,
                    "parent": message["id"],
                    "to": action["to"],
                    "deps": gate_deps,
                    "gate_deadline": gate_deadline,
                    "depends_on_previous": bool(action.get("depends_on_previous")),
                },
            )
    return created


# ---------------------------------------------------------------------------
# Result checkpointing (SI-070)
# ---------------------------------------------------------------------------

#: Longest assistant text kept in a checkpoint summary (the usual result cap).
CHECKPOINT_SUMMARY_CAP = 500
#: Marker key: a checkpoint is supervisor-written, not an agent result.
CHECKPOINT_FLAG = "checkpoint"

#: run_id -> {"path": result.json, "text": str, "get": callable}
_CHECKPOINTS: dict[str, dict] = {}


def _read_result_json(path: Path) -> dict | None:
    """Return the parsed object at ``path``, or None when absent/unreadable."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _gh_pr_deploy_fact(repo: str, number: int) -> dict | None:
    """Live merge facts for one PR artifact, or None when gh cannot read it.

    Offline, an unauthenticated gh, a missing binary and a deleted PR all
    collapse to None: an unreadable PR must not invent a deploy miss.
    """
    try:
        completed = subprocess.run(
            [
                "gh", "pr", "view", str(number), "--repo", repo,
                "--json", "state,baseRefName,mergeCommit",
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    try:
        data = json.loads(completed.stdout or "{}")
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    merge = data.get("mergeCommit")
    return {
        "repo": repo,
        "number": number,
        "state": str(data.get("state") or ""),
        "base": str(data.get("baseRefName") or ""),
        "sha": (merge.get("oid") if isinstance(merge, dict) else None) or "",
    }


def _deploy_lint(conn, org, data: dict) -> tuple[list[str], list[dict]]:
    """Deploy-ask closure check for one finished result: (reasons, misses).

    Only projects with a configured ``deploy_branch`` and only PR artifacts of
    their repo are read; a merged PR into that branch needs an ask naming the
    post-merge sha. Unreadable PRs are skipped, never guessed. Projects that
    share a repo and branch collapse into one target, and a standing deploy
    approval on any of them covers the target.
    """
    if str(data.get("status") or "").lower() != "done":
        return [], []
    by_key: dict[tuple[str, str], dict] = {}
    for project in org.projects.values():
        if not project.repo or not project.deploy_branch:
            continue
        key = (project.repo.lower(), project.deploy_branch)
        row = by_key.setdefault(
            key,
            {
                "slug": project.slug,
                "repo": project.repo,
                "branch": project.deploy_branch,
                "standing_approval": bool(project.deploy_standing_approval),
            },
        )
        if project.deploy_standing_approval:
            row["standing_approval"] = True
    targets = list(by_key.values())
    if not targets:
        return [], []
    repos = {target["repo"].lower() for target in targets}
    facts: list[dict] = []
    for ref in result_guard.pr_artifact_refs(data):
        if ref["repo"].lower() not in repos:
            continue
        fact = _gh_pr_deploy_fact(ref["repo"], ref["number"])
        if fact is not None:
            facts.append(fact)
    if not facts:
        return [], []
    human_ids = [
        row["id"]
        for row in conn.execute("SELECT id FROM messages WHERE sender = 'human'").fetchall()
    ]
    missing = result_guard.missing_deploy_asks(
        data, deploy_targets=targets, pr_facts=facts, human_ids=human_ids
    )
    return [result_guard.deploy_ask_reason(row) for row in missing], missing


def _sibling_result_path(conn, message_id: str, run_id: str, out_dir: Path) -> Path | None:
    """Return another run's usable result.json for the same message, if any.

    A retried run can write its result to the predecessor's output path,
    leaving its own result.json at the empty default. Citing the sibling path
    makes that failure visible instead of looking like a missing deliverable.

    ``out_dir`` is the per-run directory (``settings.out_dir / run_id``), so the
    sibling lives in its parent.
    """
    try:
        rows = conn.execute(
            "SELECT id FROM runs WHERE message_id = ? AND id != ? ORDER BY rowid DESC LIMIT 5",
            (message_id, run_id),
        ).fetchall()
    except Exception:
        return None
    for row in rows:
        candidate = out_dir.parent / str(row[0]) / "result.json"
        data = _read_result_json(candidate)
        if data and not result_is_checkpoint(data) and (data.get("summary") or "").strip():
            return candidate
    return None


#: Transcript events that decide whether the last turn finished. A run killed
#: mid-turn leaves a start with no matching end.
_TURN_EVENT_MARKERS = (
    "assistant.turn_start",
    "assistant.turn_end",
    "tool.execution_start",
    "tool.execution_complete",
)


def transcript_truncation(path: Path | str | None) -> str | None:
    """Name how a transcript stops mid-turn, or None when the last turn finished.

    A run killed mid-turn leaves an ``assistant.turn_start`` with no matching
    ``assistant.turn_end``, or a ``tool.execution_start`` with no
    ``tool.execution_complete``. Whatever text such a transcript yields is the
    pre-tool preamble of that turn, not the run's answer, so it must not be
    finalized as done.
    """
    if not path:
        return None
    open_turns = 0
    in_flight: dict[str, str] = {}
    try:
        stream = open(path, "r", encoding="utf-8", errors="replace")
    except OSError:
        return None
    with stream:
        for line in stream:
            if not any(marker in line for marker in _TURN_EVENT_MARKERS):
                continue
            try:
                event = json.loads(line)
            except (TypeError, ValueError):
                continue
            if not isinstance(event, dict):
                continue
            event_type = event.get("type")
            data = event.get("data") if isinstance(event.get("data"), dict) else {}
            if event_type == "assistant.turn_start":
                open_turns += 1
            elif event_type == "assistant.turn_end":
                open_turns = max(0, open_turns - 1)
            elif event_type == "tool.execution_start":
                key = str(data.get("toolCallId") or f"anon-{len(in_flight)}")
                in_flight[key] = str(data.get("toolName") or "tool")
            elif event_type == "tool.execution_complete":
                call_id = data.get("toolCallId")
                if call_id is None:
                    # No id on the completion: retire one id-less start.
                    for key in list(in_flight):
                        if key.startswith("anon-"):
                            in_flight.pop(key)
                            break
                else:
                    in_flight.pop(str(call_id), None)
    reasons: list[str] = []
    if open_turns:
        reasons.append(f"assistant.turn_start with no assistant.turn_end ({open_turns})")
    if in_flight:
        names = ", ".join(sorted(set(in_flight.values())))
        reasons.append(f"tool.execution_start with no tool.execution_complete ({names})")
    return "; ".join(reasons) or None


LAST_ACTIVITY_ERROR_CAP = 300


def _activity_cap(value, limit: int) -> str:
    text = " ".join(str(value or "").split())
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "\u2026"
    return text


def transcript_last_activity(path: Path | str | None) -> dict | None:
    """Last turn, tool and error seen in a run transcript, or None.

    A failed run can keep its stop_cause yet lose its summary when the final
    message was empty. The transcript still names the last turn, the tool in
    flight and the provider/tool error; retaining that bounded activity keeps
    the failure readable without storing raw stream text.
    """
    if not path:
        return None
    activity: dict = {}
    tracked = {
        "assistant.turn_start",
        "assistant.turn_end",
        "model.call_start",
        "model.call_finished",
        "model.call_failure",
        "tool.execution_start",
        "tool.execution_complete",
        "session.error",
        "agent.interrupted",
    }
    try:
        stream = open(path, "r", encoding="utf-8", errors="replace")
    except OSError:
        return None
    with stream:
        for line in stream:
            try:
                event = json.loads(line)
            except (TypeError, ValueError):
                continue
            if not isinstance(event, dict):
                continue
            etype = event.get("type")
            if etype not in tracked:
                continue
            data = event.get("data") if isinstance(event.get("data"), dict) else {}
            stamp = event.get("timestamp")
            activity["event"] = _activity_cap(etype, 80)
            if isinstance(stamp, str) and stamp:
                activity["at"] = _activity_cap(stamp, 40)
            turn = data.get("turnId") if data.get("turnId") is not None else data.get("turn")
            if turn is not None and str(turn).strip():
                activity["turn"] = _activity_cap(turn, 40)
            if etype == "tool.execution_start":
                name = data.get("toolName")
                if name:
                    activity["tool"] = _activity_cap(name, 80)
                call_id = data.get("toolCallId")
                if call_id:
                    activity["tool_call_id"] = _activity_cap(call_id, 80)
                activity["tool_in_flight"] = True
            elif etype == "tool.execution_complete":
                activity["tool_in_flight"] = False
                if data.get("success") is False:
                    message = data.get("error") or data.get("message")
                    if message:
                        activity["error"] = _activity_cap(message, LAST_ACTIVITY_ERROR_CAP)
            elif etype == "session.error":
                message = data.get("message") or data.get("error")
                if message:
                    activity["error"] = _activity_cap(message, LAST_ACTIVITY_ERROR_CAP)
            elif etype == "model.call_failure":
                message = data.get("errorMessage") or data.get("message") or data.get("error")
                if message:
                    activity["error"] = _activity_cap(message, LAST_ACTIVITY_ERROR_CAP)
    return activity or None


def last_activity_text(activity: dict | None) -> str:
    """One-line readable form of a transcript activity record."""
    if not isinstance(activity, dict) or not activity:
        return ""
    parts: list[str] = []
    if activity.get("turn"):
        parts.append(f"turn {activity['turn']}")
    if activity.get("tool"):
        suffix = " (in flight)" if activity.get("tool_in_flight") else ""
        parts.append(f"tool {activity['tool']}{suffix}")
    if activity.get("event"):
        parts.append(f"last event {activity['event']}")
    if activity.get("at"):
        parts.append(f"at {activity['at']}")
    if activity.get("error"):
        parts.append(f"error: {activity['error']}")
    return "; ".join(parts)


def annotate_failed_result(result, path: Path | str | None):
    """Keep a failed run's last transcript activity on its result."""
    if result.status != "failed":
        return result
    activity = transcript_last_activity(path)
    if not activity:
        return result
    result.last_activity = activity
    summary = (result.summary or "").strip()
    if "no recoverable summary" in summary:
        detail = last_activity_text(activity)
        if detail:
            result.summary = f"{summary}; last activity: {detail}"
    return result


def _classify_missing_result(
    result, conn, message_id: str, run_id: str, out_dir: Path,
    truncation: str | None = None,
) -> bool:
    """Turn a default-done with no usable content into an explicit failure.

    Two shapes cannot be done: a result with no usable content, and a result
    recovered from a transcript that ends mid-turn (``truncation``), whose
    surviving text is a pre-tool preamble rather than an answer. Reporting
    either as done lets the deviation guard misread the real cause
    (missing/placed result, truncated run) as a D3 shape defect.
    """
    if str(getattr(result, "status", "") or "").strip().lower() != "done":
        return False
    if truncation:
        detail = (
            "incomplete run (truncated-turn): the transcript ends without a "
            f"finished turn ({truncation}), so the recovered text is a mid-turn "
            "preamble rather than a result"
        )
        recovered = (getattr(result, "summary", "") or "").strip()
        if recovered:
            detail += f"; recovered text began: {recovered[:200]}"
        result.status = "failed"
        result.summary = detail
        return True
    if (getattr(result, "summary", "") or "").strip():
        return False
    if getattr(result, "artifacts", None) or getattr(result, "next_actions", None):
        return False
    detail = (
        "incomplete run (missing-result): result.json holds the default done "
        "with an empty summary, so the final message carried no parseable result"
    )
    sibling = _sibling_result_path(conn, message_id, run_id, out_dir)
    if sibling is not None:
        detail += f"; the same message produced {sibling}"
    result.status = "failed"
    result.summary = detail
    return True


def result_is_checkpoint(data: object) -> bool:
    """True for a supervisor checkpoint rather than an agent result."""
    return isinstance(data, dict) and data.get(CHECKPOINT_FLAG) is True


def _write_json_atomic(path: Path, payload: dict) -> bool:
    """Write ``payload`` so a reader never sees a partial file."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
        return True
    except OSError:
        return False


def _checkpoint_result(
    path: Path, *, cause: str, summary: str = "", stop_cause: str | None = None,
    status: str = "failed", loop_guard: dict | None = None, turns: int | None = None,
    task_budget: dict | None = None,
) -> bool:
    """Write a minimal valid ``result.json`` describing an unfinished run.

    Fired at run start and after every tool call so a run killed without a final
    message still leaves a parseable outcome. An agent-written result (a valid
    result or a mid-run ``handoff``) is never clobbered: whatever the agent said
    is a better outcome than "incomplete".
    """
    existing = _read_result_json(path)
    if existing is not None and not result_is_checkpoint(existing):
        if not result_guard.validate_result(existing):
            return False
    text = (summary or "").strip()
    if len(text) > CHECKPOINT_SUMMARY_CAP:
        # Truncate the head: the last words before the kill describe the run,
        # its opening words do not.
        text = "\u2026" + text[-(CHECKPOINT_SUMMARY_CAP - 1) :].lstrip()
    label = (cause or "incomplete_run").strip() or "incomplete_run"
    detail = f"incomplete run ({label}): no final message written"
    if stop_cause:
        detail = f"incomplete run ({label}, {stop_cause}): no final message written"
    payload = {
        "status": status,
        "summary": text or detail,
        "cause": label,
        CHECKPOINT_FLAG: True,
        "summary_source": "assistant" if text else "placeholder",
        "stop_cause": stop_cause,
        "artifacts": [],
        "questions": [],
        "next_actions": [],
        "memories": [],
    }
    if loop_guard:
        payload["loop_guard"] = loop_guard
    if turns is not None:
        payload["turns"] = turns
    if task_budget:
        payload["task_budget"] = task_budget
    return _write_json_atomic(path, payload)


def _turn_budget_for_run(conn, settings, message, run_id: str) -> stop_policy.TurnBudget:
    """Turn budget for one run attempt, seeded from suspended runs of this task.

    A supervisor restart or operator pause resumes the same message/session in a
    new supervisor process with a new run id; its prior turns live in durable
    ``events`` rows, so seed the counter from them instead of starting at 0.
    With the budget disabled (or no prior restarted/paused run) this is the
    plain fresh ``TurnBudget``.
    """
    limit = stop_policy.turn_budget_for(settings)
    if limit <= 0:
        return stop_policy.TurnBudget(limit)
    message_id = None
    try:
        message_id = message["id"]
    except (KeyError, TypeError, IndexError):
        message_id = None
    seed = stop_policy.prior_resumed_turns(
        conn, message_id, excluding_run_id=run_id
    )
    return stop_policy.TurnBudget(
        limit,
        seed=seed["turns"],
        seed_subagent_turns=seed["subagent_turns"],
        seed_subagent_turns_by_agent=seed["subagent_turns_by_agent"],
    )


def _record_turn_budget_stop(conn, run_id: str, message, detail: dict) -> None:
    """Record the resolved limit on every turn_budget stop audit row (SI-202)."""
    payload = {
        "stop_cause": stop_policy.TURN_BUDGET,
        "turns": detail.get("turns"),
        "limit": detail.get("limit"),
    }
    for key in ("subagent_turns", "subagent_turns_by_agent"):
        if detail.get(key):
            payload[key] = detail[key]
    if message is not None:
        try:
            payload["message_id"] = message["id"]
        except (KeyError, TypeError, IndexError):
            pass
    db.audit(conn, "supervisor", "run.turn_budget", run_id, payload)


def _turn_budget_detail(settings, execution, error: str | None) -> dict | None:
    """Resolve ``{turns, limit}`` for a turn_budget stop.

    Prefer the executor's resolved pair; fall back to the error text, then the
    current registry for a fixture executor that only sets stop_cause.
    """
    detail = dict(getattr(execution, "turn_budget", None) or {})
    if "turns" not in detail or detail.get("turns") is None:
        detail["turns"] = getattr(execution, "turns", None)
    if detail["turns"] is None:
        match = re.search(r"(\d+)\s+turns", error or "")
        if match:
            detail["turns"] = int(match.group(1))
    if "limit" not in detail or not detail.get("limit"):
        match = re.search(r"limit\s+(\d+)", error or "")
        if match:
            detail["limit"] = int(match.group(1))
        else:
            detail["limit"] = stop_policy.turn_budget_for(settings)
    return detail


def _write_final_result(
    path: Path, result: AgentResult, stop_cause: str | None = None,
    loop_guard: dict | None = None, cause: str | None = None,
    turns: int | None = None, task_budget: dict | None = None,
    checkpoint_recovery: dict | None = None,
) -> bool:
    """Overwrite a checkpoint with the real agent result on normal exit."""
    data = result.to_dict()
    data.pop(CHECKPOINT_FLAG, None)
    data.pop("cause", None)
    if cause:
        # A result-less run names its cause even though the run exited normally.
        data["cause"] = cause
    if stop_cause:
        # A run that died on a signal still names the cause in its result.json.
        data["stop_cause"] = stop_cause
    if loop_guard:
        data["loop_guard"] = loop_guard
    if turns is not None:
        data["turns"] = turns
    if task_budget:
        data["task_budget"] = task_budget
    if checkpoint_recovery:
        # SI-204: a recovered message is a progress summary, kept beside the
        # result as checkpoint.recovered rather than discarded as a failure.
        data[CHECKPOINT_FLAG] = checkpoint_recovery
    return _write_json_atomic(path, data)


class _AssistantText:
    """Whole-run assistant text plus the current (last) assistant message.

    ACP streams deltas without an explicit message boundary, so a completed tool
    call ends the message that requested it: the deltas after it start the next
    message. The checkpoint summary is the current message, not the run's
    opening words.
    """

    def __init__(self) -> None:
        self._whole: list[str] = []
        self._current: list[str] = []

    def delta(self, text: str) -> None:
        if text:
            self._whole.append(text)
            self._current.append(text)

    def boundary(self) -> None:
        self._current.clear()

    def whole(self) -> str:
        return "".join(self._whole).strip()

    def summary(self) -> str:
        return "".join(self._current).strip() or self.whole()


class _DeltaTail:
    """The assistant message currently streaming, rebuilt from deltas.

    Newer CLI builds send ``assistant.message`` with empty ``content`` and
    carry the text only in ``assistant.message_delta`` events. Without this
    the recovery path sees no final message and reports an empty result.
    """

    def __init__(self) -> None:
        self._parts: list[str] = []
        self.committed = ""

    def delta(self, text: str) -> None:
        if text:
            self._parts.append(text)

    def reset(self) -> None:
        self._parts.clear()

    def pending(self) -> str:
        return "".join(self._parts).strip()

    def commit(self, full: str | None = None) -> str:
        """End the current message and return the best text for it."""
        text = (full or "").strip() if isinstance(full, str) else ""
        if not text:
            text = self.pending()
        self._parts.clear()
        if text:
            self.committed = text
        return self.committed


def _checkpoint_summary_text(data: dict | None) -> str:
    """The assistant text a supervisor checkpoint kept, if any.

    A checkpoint written before any assistant text carries its own placeholder
    detail as summary; that placeholder is not recovered prose.
    """
    if not result_is_checkpoint(data):
        return ""
    if data.get("summary_source") == "placeholder":
        return ""
    text = str(data.get("summary") or "").strip()
    if not text:
        return ""
    if (
        data.get("summary_source") is None
        and text.startswith("incomplete run (")
        and "no final message written" in text
    ):
        return ""
    return text


def recovered_result(
    last_text: str, *, checkpoint_text: str = "", clean_stop: bool = True
) -> AgentResult:
    """Result for a run that left no agent-written ``result.json``.

    Prefer the recovered final message, then text kept by the supervisor
    checkpoint. The recovered message is a progress summary: a clean stop keeps
    the parsed status (``done`` by default), while an unclean stop is ``failed``.
    Never report ``done`` with an empty summary: a silent success hides lost
    output from the deviation guard and from the humans reading the result.
    """
    text = (last_text or "").strip() or (checkpoint_text or "").strip()
    if not text:
        return AgentResult(
            status="failed",
            summary=(
                "incomplete run (recovered from final message): the final message "
                "carried no recoverable summary or artifacts"
            ),
        )
    result = AgentResult.from_text(text, status="done")
    if not (result.summary or "").strip():
        result = AgentResult(status="done", summary=text)
    if not clean_stop:
        result.status = "failed"
    elif result.status == "failed":
        result.status = "done"
    return result


def _register_checkpoint(run_id: str, path: Path) -> None:    _CHECKPOINTS[run_id] = {"path": path, "text": ""}


def _unregister_checkpoint(run_id: str) -> None:
    _CHECKPOINTS.pop(run_id, None)


def _note_checkpoint_text(run_id: str, text: str) -> None:
    entry = _CHECKPOINTS.get(run_id)
    if entry is not None and text:
        entry["text"] = text


def record_stop_result(
    run_id: str, run_dir: Path | str, stop_cause: str, cause: str = "supervisor_stop",
    status: str = "failed",
) -> bool:
    """Write a result.json naming ``stop_cause`` and ``status`` for one killed run.

    Uses the in-process checkpoint (so the agent's last message is preserved)
    when available, and the conventional ``<out_dir>/<run_id>/result.json``
    path otherwise. Never clobbers a real agent result.
    """
    entry = _CHECKPOINTS.get(run_id)
    path = Path(entry["path"]) if entry else Path(run_dir) / "result.json"
    text = ""
    if entry is not None:
        try:
            text = entry["get"]() if entry.get("get") else entry.get("text", "")
        except Exception:
            text = ""
    return _checkpoint_result(
        path, cause=cause, summary=text, stop_cause=stop_cause, status=status
    )


def checkpoint_active_runs(
    cause: str = "stop_signal", stop_cause: str | None = None, status: str = "failed"
) -> int:
    """Checkpoint every in-flight run (called from the SIGTERM stop path)."""
    written = 0
    for entry in list(_CHECKPOINTS.values()):
        try:
            text = entry["get"]() if entry.get("get") else entry.get("text", "")
        except Exception:
            text = ""
        if _checkpoint_result(
            entry["path"], cause=cause, summary=text, stop_cause=stop_cause, status=status
        ):
            written += 1
    return written


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------


@dataclass
class ExecResult:
    exit_code: int | None
    last_text: str
    usage: dict
    timed_out: bool
    error: str | None
    spawn_failed: bool = False
    context: dict | None = None
    stop_cause: str | None = None
    #: SI-146: skill body loads metered for this run; None when no agent.
    skill: dict | None = None
    loop_guard: dict | None = None
    #: Model turns counted for SI-088; None when the turn budget is unset so a
    #: disabled budget adds no bytes to result.json or the run row.
    turns: int | None = None
    #: SI-202 resolved turn-budget limit when the budget stopped the run.
    turn_budget: dict | None = None
    #: Turns counted for spawned subagents; never charged to ``turns``/the limit.
    subagent_turns: int | None = None
    subagent_turns_by_agent: dict | None = None
    #: SI-168 root-task token budget detail when the budget stopped the run.
    task_budget: dict | None = None
    #: Child stderr only. The run log also mirrors stdout, which is agent prose
    #: and must not feed stop-cause or missing-session detection.
    stderr_tail: str = ""


def terminate_process(pid: int, sig: int = signal.SIGTERM) -> None:
    """Signal a run's whole process group when it has its own session.

    Copilot runs under a node wrapper that spawns the native binary as a child.
    Killing only the wrapper leaves the child running (reparented), so prefer
    the process group. Runs started with ``start_new_session=True`` have their
    own group; older runs may share the supervisor's group, in which case fall
    back to the single PID rather than killing the supervisor.
    """
    try:
        pgid = os.getpgid(pid)
    except OSError:
        pgid = None
    try:
        own = os.getpgid(0)
    except OSError:
        own = None
    if pgid is not None:
        try:
            if pgid != own:
                os.killpg(pgid, sig)
                return
        except OSError:
            pass
    elif pid != own:
        # The wrapper was already reaped; if it led its own session the group
        # id is its pid and the native child may still be running.
        try:
            os.killpg(pid, sig)
            return
        except OSError:
            pass
    try:
        os.kill(pid, sig)
    except OSError:
        pass


def _process_group_alive(pid: int) -> bool:
    """True when ``pid`` still leads a live process group (start_new_session)."""
    try:
        own = os.getpgid(0)
    except OSError:
        return False
    if pid is None or int(pid) == own:
        return False
    try:
        os.killpg(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return True


def _ensure_child_stopped(proc: subprocess.Popen, kill_grace: float = 10.0) -> None:
    """Make sure a finished or unwound run's process group is gone.

    An exception escaping the run loop used to leave the Copilot child alive
    and its watchdog heartbeating; the next attempt then resumed a session the
    orphan still held (SessionInUseError). On unwind, and for any surviving
    group member, terminate the tree and wait for it before returning.
    """
    if proc is None:
        return
    if proc.poll() is not None and not _process_group_alive(proc.pid):
        return
    terminate_process(proc.pid, signal.SIGTERM)
    deadline = time.monotonic() + max(0.0, float(kill_grace or 0.0))
    while time.monotonic() < deadline:
        if proc.poll() is not None and not _process_group_alive(proc.pid):
            return
        time.sleep(0.05)
    terminate_process(proc.pid, signal.SIGKILL)
    try:
        proc.wait(timeout=5)
    except (subprocess.TimeoutExpired, OSError):
        pass
    settle = time.monotonic() + 2.0
    while _process_group_alive(proc.pid) and time.monotonic() < settle:
        time.sleep(0.05)


_EDIT_TOOLS = frozenset(
    {
        "edit",
        "write",
        "apply_patch",
        "edit_file",
        "write_file",
        "create",
        "create_file",
        "replace_string_in_file",
        "multi_replace_string_in_file",
    }
)
_EDIT_PATH_KEYS = (
    "path",
    "file_path",
    "filePath",
    "file",
    "filename",
    "file_name",
    "target_file",
    "targetFile",
    "notebook_path",
)
_READ_TOOLS = frozenset({"view", "read"})
_READ_BASH_TOOLS = frozenset({"read_bash"})
_PATCH_FILE_RE = re.compile(r"^\*\*\* (?:Add|Update|Delete) File: (.+)$", re.MULTILINE)


@dataclass(frozen=True)
class LoopHit:
    """One loop-guard decision: a single warning, then a bounded handoff."""

    action: str  # "warn" | "handoff"
    message: str
    tool: str
    signature: str
    repeat_count: int
    kind: str = "repeat"  # "repeat" | "similar" | "no_progress" | "tool_cap"
    # Distinct signatures seen in a no-progress window; 0 for the other kinds.
    distinct_calls: int = 0

    def payload(self) -> dict:
        """The recorded shape: kind, offending tool, normalized-arg hash, repeats."""
        return {
            "action": self.action,
            "kind": self.kind,
            "tool": self.tool,
            "signature": self.signature,
            "repeat_count": self.repeat_count,
            "distinct_calls": self.distinct_calls,
            "message": self.message,
        }


class _LoopScope:
    """Repeat/similar state for one agent's tool calls within a run.

    A CLI session interleaves the main agent with any number of parallel
    subagents; each gets its own counts, clusters and warned signatures so
    siblings that happen to read the same file once do not add up to a loop.
    """

    __slots__ = ("counts", "clusters", "edit_clusters", "warned")

    def __init__(self) -> None:
        self.counts: dict[tuple, int] = {}
        # Per tool: ``[representative signature, match count]`` clusters, bounded
        # to ``max_signatures`` so each similarity check stays cheap.
        self.clusters: dict[str, list[list]] = {}
        # Per edit target path: ``[content digest, match count]``. A changed digest
        # resets the count, so iterating on one file never looks like a loop.
        self.edit_clusters: dict[str, list] = {}
        # SI-072: signatures that already received their one corrective notice.
        self.warned: set[str] = set()


class LoopGuard:
    """Detect a model that keeps issuing the same or near-identical tool call.

    A degenerate provider/tool loop looks like dozens of identical
    ``tool.execution_start`` events with no useful assistant text. Exact matches
    are caught after a few repeats and a full-argument similarity match catches
    loops that vary only a token. The no-progress cap catches the remaining shape:
    a plateau of calls that all reuse signatures the run has already exercised, so
    the work cannot be advancing. It deliberately does *not* count calls that add
    a signature the run has not used before: a long investigation with hundreds of
    distinct reads is progress even when the model emits no interstitial text.

    Edit-style tools (``edit``/``write``/``apply_patch`` and friends) are clustered
    per target path instead of per argument text, and the cluster count resets
    whenever the edit's content digest changes: successive rewrites of one hot file
    are progress, not a loop. Identical edits still hit the exact-repeat counter.

    Repeat counts, similarity clusters and warned signatures are scoped per agent:
    the main agent and each subagent (``agentId``/``parentToolCallId``, the same
    predicate ``TurnBudget`` uses) do not aggregate, so parallel subagents that
    each read the same file once are not a loop. The no-progress plateau and the
    total tool-call cap stay run-wide. ``read_bash`` waits cluster by ``shellId``
    (changing the delay on one shell is the same wait; another shell is other work).
    """

    def __init__(
        self,
        limit: int,
        *,
        max_calls: int = 0,
        max_no_progress: int = 0,
        similarity: float = 0.95,
        max_signatures: int = 64,
    ):
        self.limit = max(0, int(limit or 0))
        # Similar calls are allowed to repeat more often than exact ones, but not
        # indefinitely. ``0`` disables the check (matching ``limit=0``).
        self.similar_limit = self.limit * 2 if self.limit else 0
        self.max_calls = max(0, int(max_calls or 0))
        self.max_no_progress = max(0, int(max_no_progress or 0))
        self.similarity = min(1.0, max(0.0, float(similarity)))
        self.max_signatures = max(1, int(max_signatures or 0))
        self._main_scope = _LoopScope()
        # Per-subagent scopes keyed by agent id (bounded like clusters: an
        # evicted scope only makes the guard more forgiving for that agent).
        self._agent_scopes: dict[str, _LoopScope] = {}
        self.tool_calls = 0
        self.no_progress = 0
        # Signatures exercised since the last substantive assistant message,
        # oldest first. A call whose key is already here repeats work this run has
        # already done; a key that is not here is progress and resets
        # ``no_progress``. Bounded so a long, genuinely varied run cannot grow it
        # without limit; a signature that returns after eviction reads as new.
        self.window_signatures: dict[str, None] = {}

    @property
    def counts(self) -> dict[tuple, int]:
        """Exact-repeat counts for the main agent."""
        return self._main_scope.counts

    @property
    def clusters(self) -> dict[str, list[list]]:
        """Similarity clusters for the main agent."""
        return self._main_scope.clusters

    @property
    def edit_clusters(self) -> dict[str, list]:
        """Edit-content clusters for the main agent."""
        return self._main_scope.edit_clusters

    @property
    def warned(self) -> set[str]:
        """Signatures already warned in the main agent's scope."""
        return self._main_scope.warned

    def _scope_for(self, event: dict) -> _LoopScope:
        """The repeat/similar scope for the agent whose call ``event`` is.

        Main-agent events (no ``agentId``/``parentToolCallId``) use the shared
        primary scope. Subagent events carry their own scope, matching the
        ``TurnBudget`` predicate (``stop_policy.event_agent_id`` /
        ``is_subagent_event``): a subagent event without an id falls back to
        its ``parentToolCallId`` so it can never charge the main agent.
        """
        if not stop_policy.is_subagent_event(event):
            return self._main_scope
        agent_id = stop_policy.event_agent_id(event)
        if agent_id is None:
            data = event.get("data")
            parent = ""
            if isinstance(data, dict):
                parent = str(data.get("parentToolCallId") or "").strip()
            agent_id = f"parent:{parent}" if parent else "<subagent>"
        scope = self._agent_scopes.get(agent_id)
        if scope is None:
            scope = _LoopScope()
            self._agent_scopes[agent_id] = scope
            if len(self._agent_scopes) > self.max_signatures:
                del self._agent_scopes[next(iter(self._agent_scopes))]
        return scope

    def observe(self, event: dict) -> str | None:
        hit = self.observe_hit(event)
        return hit.message if hit is not None else None

    def observe_hit(self, event: dict) -> LoopHit | None:
        event_type = event.get("type")
        if event_type == "assistant.message":
            data = event.get("data") or {}
            content = data.get("content")
            if isinstance(content, str) and len(content.strip()) >= 20:
                self.no_progress = 0
                self.window_signatures.clear()
            return None
        if event_type != "tool.execution_start":
            return None

        data = event.get("data") or {}
        arguments = data.get("arguments")
        tool_name = data.get("toolName") or "tool"
        self.tool_calls += 1
        self._observe_plateau(tool_name, arguments)

        if self.max_calls and self.tool_calls >= self.max_calls:
            return self._hit(
                "handoff", tool_name, arguments, self.tool_calls,
                f"tool call cap reached ({self.tool_calls})",
                kind="tool_cap",
            )
        if self.max_no_progress and self.no_progress >= self.max_no_progress:
            distinct = len(self.window_signatures)
            return self._hit(
                "handoff", tool_name, arguments, self.no_progress,
                f"tool call loop without progress: {self.no_progress} consecutive "
                f"calls added no new signature ({distinct} distinct in the window); "
                f"last call {tool_name}: {self._signature_detail(arguments)}",
                kind="no_progress",
                signature="",
                distinct_calls=distinct,
            )

        try:
            key = (tool_name, json.dumps(arguments, sort_keys=True, ensure_ascii=False))
        except (TypeError, ValueError):
            key = (tool_name, str(arguments))
        scope = self._scope_for(event)
        count = scope.counts.get(key, 0) + 1
        scope.counts[key] = count

        if self.limit and count >= self.limit:
            return self._loop_hit(
                scope, tool_name, arguments, count,
                f"repeated tool call loop: {tool_name} "
                f"x{count}: {self._signature_detail(arguments)}",
            )

        if self.similar_limit and tool_name in _EDIT_TOOLS:
            target = self._edit_target(arguments)
            if target is not None:
                similar_count = self._observe_edit(scope, target, arguments)
                if similar_count >= self.similar_limit:
                    return self._loop_hit(
                        scope, tool_name, arguments, similar_count,
                        f"repeated similar tool call loop: {tool_name} "
                        f"x{similar_count} on {target}: {self._signature_detail(arguments)}",
                        kind="similar",
                    )
                return None

        if self.similar_limit:
            similar_count = self._observe_similar(scope, tool_name, arguments)
            if similar_count >= self.similar_limit:
                return self._loop_hit(
                    scope, tool_name, arguments, similar_count,
                    f"repeated similar tool call loop: {tool_name} "
                    f"x{similar_count}: {self._signature_detail(arguments)}",
                    kind="similar",
                )
        return None

    def _loop_hit(
        self,
        scope: _LoopScope,
        tool: str,
        arguments: object,
        count: int,
        message: str,
        *,
        kind: str = "repeat",
    ) -> LoopHit:
        """Warn once per signature; a repeat of it forces the bounded handoff."""
        signature = self.signature_of(tool, arguments)
        if signature in scope.warned:
            return LoopHit(
                "handoff",
                f"loop guard handoff: {message} "
                f"(signature {signature}, repeats {count}); "
                "stop retrying and hand off with a result naming the blocker",
                tool,
                signature,
                count,
                kind,
            )
        scope.warned.add(signature)
        return LoopHit(
            "warn",
            f"{message} (signature {signature}, repeats {count}); "
            "stop repeating this call and hand off with a result naming the blocker",
            tool,
            signature,
            count,
            kind,
        )

    def _observe_plateau(self, tool_name: str, arguments: object) -> None:
        """Grow ``no_progress`` only when this call adds no new signature.

        A new signature (including a new content digest for an edit of a path the
        run has already touched) is progress and restarts the count, so the cap
        measures a closed set of re-used calls rather than silence. Old entries
        fall out of the window at ``max_signatures``; if a signature returns after
        that it reads as new, which only makes the guard more forgiving.
        """
        if not self.max_no_progress:
            return
        key = self._plateau_key(tool_name, arguments)
        if key in self.window_signatures:
            self.no_progress += 1
            return
        self.no_progress = 0
        self.window_signatures[key] = None
        if len(self.window_signatures) > self.max_signatures:
            del self.window_signatures[next(iter(self.window_signatures))]

    def _plateau_key(self, tool_name: str, arguments: object) -> str:
        """Signature of the work a call performs; edits key on their new content."""
        if tool_name in _EDIT_TOOLS:
            target = self._edit_target(arguments)
            if target is not None:
                return f"{tool_name}\x00{target}\x00{self._content_digest(arguments)}"
        try:
            raw = json.dumps(arguments, sort_keys=True, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            raw = str(arguments)
        digest = hashlib.sha256(" ".join(raw.split()).encode("utf-8")).hexdigest()[:16]
        return f"{tool_name}\x00{digest}"

    def _hit(
        self,
        action: str,
        tool: str,
        arguments: object,
        count: int,
        message: str,
        *,
        kind: str = "tool_cap",
        signature: str | None = None,
        distinct_calls: int = 0,
    ) -> LoopHit:
        if signature is None:
            signature = self.signature_of(tool, arguments)
        # A no-progress hit reports a whole call window, not one offending
        # signature, so it carries no signature suffix.
        suffix = (
            "" if kind == "no_progress"
            else f" (signature {signature}, repeats {count})"
        )
        if action == "handoff":
            message = (
                f"loop guard handoff: {message}{suffix}; "
                "stop and hand off with a result naming the blocker"
            )
        return LoopHit(action, message, tool, signature, count, kind, distinct_calls)

    @classmethod
    def signature_of(cls, tool: str, arguments: object) -> str:
        """Stable ``tool#sha256:<normalized args digest>`` for triage."""
        digest = hashlib.sha256(cls._signature(arguments).encode("utf-8")).hexdigest()[:16]
        return f"{tool}#sha256:{digest}"

    def _observe_edit(self, scope: _LoopScope, path: str, arguments: object) -> int:
        """Count untouched repeats of one file; a new digest restarts the count.

        Distinct edits to the same path are progress, and identical arguments are
        already caught by ``counts``, so alternation between two digests cannot
        run forever either: each digest still accumulates in ``counts``.
        """
        digest = self._content_digest(arguments)
        cluster = scope.edit_clusters.get(path)
        if cluster is None or cluster[0] != digest:
            scope.edit_clusters[path] = [digest, 1]
            if len(scope.edit_clusters) > self.max_signatures:
                # Forget the oldest target; its count was already spent.
                del scope.edit_clusters[next(iter(scope.edit_clusters))]
            return 1
        cluster[1] += 1
        return cluster[1]

    @staticmethod
    def _edit_target(arguments: object) -> str | None:
        """Target path of an edit-style call, or ``None`` when it is unkeyable."""
        if not isinstance(arguments, dict):
            found = _PATCH_FILE_RE.search(str(arguments))
            return found.group(1).strip() if found else None
        for key in _EDIT_PATH_KEYS:
            value = arguments.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        for value in arguments.values():
            if isinstance(value, str):
                found = _PATCH_FILE_RE.search(value)
                if found:
                    return found.group(1).strip()
        return None

    @staticmethod
    def _content_digest(arguments: object) -> str:
        """Digest of everything but the target path, i.e. the edit's new content."""
        if isinstance(arguments, dict):
            body = {k: v for k, v in arguments.items() if k not in _EDIT_PATH_KEYS}
            raw = json.dumps(body, sort_keys=True, ensure_ascii=False, default=str)
        else:
            raw = str(arguments)
        return hashlib.sha256(" ".join(raw.split()).encode("utf-8")).hexdigest()[:16]

    def _observe_similar(
        self, scope: _LoopScope, tool_name: str, arguments: object
    ) -> int:
        """Count this call against the nearest known call for the same tool."""
        signature = self._signature(arguments)
        if tool_name in _READ_TOOLS or tool_name in _READ_BASH_TOOLS:
            key = (
                self._read_cluster_key(arguments)
                if tool_name in _READ_TOOLS
                else self._read_bash_cluster_key(arguments)
            )
            if key is not None:
                return self._count_cluster(scope, tool_name, key)
        clusters = scope.clusters.setdefault(tool_name, [])
        for cluster in clusters:
            if self._is_similar(cluster[0], signature):
                cluster[1] += 1
                return cluster[1]
        clusters.append([signature, 1])
        if len(clusters) > self.max_signatures:
            # Forget the oldest distinct call; its count was already spent.
            del clusters[0]
        return 1

    def _count_cluster(self, scope: _LoopScope, tool_name: str, key: str) -> int:
        """Increment the cluster matching ``key`` (or start it)."""
        clusters = scope.clusters.setdefault(tool_name, [])
        for cluster in clusters:
            if cluster[0] == key:
                cluster[1] += 1
                return cluster[1]
        clusters.append([key, 1])
        if len(clusters) > self.max_signatures:
            del clusters[0]
        return 1

    @staticmethod
    def _read_cluster_key(arguments: object) -> str | None:
        """Cluster key for a path-read call: path plus requested line span.

        Distinct slices of one file (e.g. ``view_range`` [1, 20] then [21, 40])
        are progress, not similar repeats, so they must not share a cluster.
        """
        if not isinstance(arguments, dict):
            return None
        path = None
        for key in _EDIT_PATH_KEYS:
            value = arguments.get(key)
            if isinstance(value, str) and value.strip():
                path = value.strip()
                break
        if path is None:
            return None
        span = arguments.get("view_range")
        if (
            isinstance(span, (list, tuple))
            and len(span) == 2
            and all(
                isinstance(value, int) and not isinstance(value, bool)
                for value in span
            )
        ):
            first, last = max(1, span[0]), max(1, span[1])
            range_key = f"{first}-{max(first, last)}"
        else:
            range_key = "all"
        return f"{path}\x00{range_key}"

    @staticmethod
    def _read_bash_cluster_key(arguments: object) -> str | None:
        """Cluster key for a ``read_bash`` wait: the shell being polled.

        A changed ``delay`` on the same shell is the same wait, and different
        shells are distinct background work, so they must not share a cluster
        (the same pattern as the view read-slice key).
        """
        if not isinstance(arguments, dict):
            return None
        shell_id = arguments.get("shellId")
        if shell_id is None or isinstance(shell_id, bool):
            return None
        value = str(shell_id).strip()
        if not value:
            return None
        return f"shell:{value}"

    def _is_similar(self, left: str, right: str) -> bool:
        if left == right:
            return True
        matcher = difflib.SequenceMatcher(None, left, right, autojunk=False)
        if matcher.quick_ratio() < self.similarity:
            return False
        return matcher.ratio() >= self.similarity

    @staticmethod
    def _signature(arguments: object) -> str:
        """Cheap full-argument signature that keeps long tails visible.

        Keying on the path alone (the old 120-char prefix) made six progressive
        edits to one file look like a loop, and every worktree heredoc shared a
        ``cd ... && python3 - <<'PY'`` preamble. The signature keeps the whole
        normalized string up to 240 chars and first+last 120 plus a length
        bucket beyond that, so genuinely identical payloads still compare equal.
        """
        if isinstance(arguments, dict):
            if arguments.get("command"):
                raw = str(arguments["command"])
            else:
                raw = json.dumps(arguments, sort_keys=True, ensure_ascii=False)
        else:
            raw = str(arguments)
        raw = " ".join(raw.split())
        if len(raw) <= 240:
            return raw
        return f"{raw[:120]}\u2026{raw[-120:]}#{len(raw) // 120}"

    def _signature_detail(self, arguments: object, limit: int = 160) -> str:
        """Short digest of the offending call so triage can tell loop from edit."""
        signature = self._signature(arguments)
        digest = hashlib.sha256(signature.encode("utf-8")).hexdigest()[:8]
        if len(signature) <= limit:
            return f"{signature} [{digest}]"
        return f"{signature[:limit]}\u2026 [{digest}]"


def is_external_sender(org: Org, message) -> bool:
    """True when a message came from a human, not an agent or the scheduler.

    Completion mail is only useful for human-originated work; notifying on every
    scheduled tick or agent-to-agent task would flood the inbox.
    """
    sender = str(message["sender"] or "").strip().lower()
    if not sender:
        return False
    if sender in {name.lower() for name in org.agents}:
        return False
    try:
        notify_email = str(message["notify_email"] or "").strip().lower()
    except (IndexError, KeyError):
        notify_email = ""
    if notify_email == "all":
        # Explicit opt-in from the composer: mail every terminal transition
        # even though the sender (web/cli) is not a person. Agent-to-agent
        # mail stays silent.
        return True
    return sender not in {"scheduler", "supervisor", "system", "web", "cli"}


def _already_notified(conn, message, event: str) -> bool:
    """True when this thread already produced a notification of ``event``."""
    row = conn.execute(
        """
        SELECT 1 FROM outbox
        WHERE root_id = ? AND kind = 'notification' AND idempotency_key LIKE ?
          AND status != 'cancelled'
        LIMIT 1
        """,
        (message["root_id"], f"%:{event}"),
    ).fetchone()
    return row is not None


def _question_already_asked(conn, message) -> bool:
    """True when this thread already produced a needs_input notification."""
    return _already_notified(conn, message, "needs_input")


def _enqueue_notification(
    conn,
    settings: Settings,
    agent: AgentConfig,
    message,
    *,
    event: str,
    subject: str,
    body: str,
) -> None:
    config = notifier.load_email_config(settings)
    if config is None or event not in config.events:
        return
    outbox.enqueue(
        conn,
        settings,
        kind="notification",
        agent=agent.name,
        subject=subject,
        body=body,
        agent_message_id=message["id"],
        root_id=message["root_id"],
        idempotency_key=f"notify:{message['id']}:{event}",
    )


def queue_dead_notification(conn, settings: Settings, org: Org, message, error: str | None = None) -> None:
    """Email a human when retries are exhausted without a worker finishing.

    The lease reaper can dead-letter a message that never reached ``_queue_email``
    (worker lost, supervisor restart), so this path must notify too.
    """
    if not is_external_sender(org, message):
        return
    agent = org.agents.get(message["recipient"])
    if agent is None:
        return
    body = notifier.run_report(
        agent=agent.name,
        status="failed",
        subject=message["subject"],
        summary=error or message["last_error"] or "worker lost; retries exhausted",
        message_id=message["id"],
        action="Retry with `agentsctl retry {id}`",
    )
    _enqueue_notification(
        conn,
        settings,
        agent,
        message,
        event="failed",
        subject=f"{agent.name}: failed — {subject_title(message['subject'])}",
        body=body,
    )


def _queue_email(conn, settings: Settings, org: Org, agent: AgentConfig, message, result, message_state, error, run_id) -> None:
    """Queue the run's outbound email. The supervisor delivers it from the host.

    Agents have no network, so nothing is sent here; the outbox is the single
    path for outbound mail and the supervisor drains it each loop.
    """
    question_asked = False
    if result.status in {"needs_input", "blocked"} and result.questions:
        # The human answers a question once. A retry, a standup that re-asks,
        # or a follow-up in the same thread must not mail the same question again.
        question_asked = _question_already_asked(conn, message)
    event = runner_router.question_event(
        result_status=result.status,
        has_questions=bool(result.questions),
        message_state=message_state,
        message_type=message["type"],
        external_sender=is_external_sender(org, message),
        question_asked=question_asked,
        review_notified=_already_notified(conn, message, "user_review"),
        answer_notified=_already_notified(conn, message, "user_answer"),
        home=settings.home,
        agent=agent.name,
        run_id=run_id,
    )
    if not event:
        return
    if event == "needs_input":
        subject = f"{agent.name}: {result.status} — {subject_title(message['subject'])}"
        body = notifier.run_report(
            agent=agent.name,
            status=result.status,
            subject=message["subject"],
            summary=result.summary,
            questions=result.questions,
            recommendation=result.recommendation,
            artifacts=result.artifacts,
            message_id=message["id"],
            action=(
                "Reply to this email with the decision; it is routed back to the agent."
            ),
        )
    elif event == "user_answer":
        answer_body = (result.answer or {}).get("body") or ""
        summary = result.summary
        if answer_body:
            summary = f"{summary}\n\nAnswer:\n{answer_body}".strip()
        subject = reply_subject("ANSWER", message["id"], message["subject"])
        body = notifier.run_report(
            agent=agent.name,
            status="user_answer",
            subject=message["subject"],
            summary=summary,
            artifacts=result.artifacts,
            message_id=message["id"],
            action=(
                "Answer ready; no reply needed. Mark it read in the panel or run "
                "`agentsctl acknowledge {id}` to mark it read."
            ),
        )
    elif event == "user_review":
        subject = reply_subject("REVIEW", message["id"], message["subject"])
        if result.status in {"needs_input", "blocked"}:
            # Nothing was asked, so nothing can be answered: prompting for a
            # reply here is what manufactures an empty [ANSWER] in the thread.
            # Mail it for review instead; the message state stays needs_input
            # so a retry or a follow-up can still surface real questions.
            body = notifier.run_report(
                agent=agent.name,
                status=result.status,
                subject=message["subject"],
                summary=result.summary,
                recommendation=result.recommendation,
                artifacts=result.artifacts,
                message_id=message["id"],
                action=(
                    "Review it with `agentsctl show {id}`; no reply is needed. "
                    "Retry with `agentsctl retry {id}` once the blocker is cleared."
                ),
            )
        else:
            # Distinct from a plain completion: no reply expected, one email
            # per thread, and the done notification must not also fire.
            body = notifier.run_report(
                agent=agent.name,
                status="user_review",
                subject=message["subject"],
                summary=result.summary,
                questions=result.questions,
                recommendation=result.recommendation,
                artifacts=result.artifacts,
                message_id=message["id"],
                action=(
                    "Review only; no reply needed. Press Done in the panel or run "
                    "`agentsctl acknowledge {id}` to acknowledge it."
                ),
            )
    elif event == "failed":
        subject = f"{agent.name}: failed — {subject_title(message['subject'])}"
        body = notifier.run_report(
            agent=agent.name,
            status="failed",
            subject=message["subject"],
            summary=error or result.summary,
            artifacts=result.artifacts,
            message_id=message["id"],
            action="Retry with `agentsctl retry {id}`",
        )
    elif event in {"report", "escalation"}:
        subject = f"{agent.name}: {message['type']} — {subject_title(message['subject'])}"
        body = notifier.run_report(
            agent=agent.name,
            status=result.status,
            subject=message["subject"],
            summary=result.summary,
            questions=result.questions,
            recommendation=result.recommendation,
            artifacts=result.artifacts,
            message_id=message["id"],
        )
    elif event == "done":
        subject = reply_subject("DONE", message["id"], message["subject"])
        body = notifier.run_report(
            agent=agent.name,
            status="done",
            subject=message["subject"],
            summary=result.summary,
            questions=result.questions,
            recommendation=result.recommendation,
            artifacts=result.artifacts,
            message_id=message["id"],
            action="No action needed. Ticket {id} is complete.",
        )
    else:
        return
    _enqueue_notification(
        conn,
        settings,
        agent,
        message,
        event=event,
        subject=subject,
        body=body,
    )


def _audit_tier_fallback(conn, agent: AgentConfig, target: str | None) -> None:
    """Leave one audit row when a run used the default tier by substitution.

    An unset or unknown ``tier`` must never fail a run (SI-031); this is the
    only trace that the configured value was not what ran.
    """
    reason = agent.tier_fallback_reason
    if not reason:
        return
    db.audit(
        conn,
        agent.name,
        "run.tier_fallback",
        target,
        {"requested": agent.tier_requested, "tier": agent.tier, "reason": reason},
    )


def _audit_tier_override(conn, agent: AgentConfig, target: str | None, requested: object) -> None:
    """One audit row per run that used a per-task ``refs.tier`` override."""
    if requested is None or not str(requested).strip():
        return
    db.audit(
        conn,
        agent.name,
        "run.tier_override",
        target,
        {
            "requested": str(requested),
            "tier": agent.tier,
            "fallback_reason": agent.tier_fallback_reason,
        },
    )


def _tier_agent(agent: AgentConfig, tier: str) -> AgentConfig:
    """A copy of the agent that runs on ``tier`` (used for the default retry)."""
    return replace(agent, tier=tier, tier_fallback=False, tier_fallback_reason=None)


def _cheap_failure(agent: AgentConfig, execution, guard_errors: list[str] | None) -> str | None:
    """Why a cheap-tier attempt is unusable, or None when it succeeded.

    Covers the three acceptance cases: model error, timeout, and output that
    cannot be parsed into a result.
    """
    if agent.tier != tiers.CHEAP_TIER or execution.spawn_failed:
        return None
    if execution.timed_out:
        return "cheap tier timed out"
    if execution.error:
        return f"cheap tier error: {execution.error}"
    if execution.exit_code not in (0, None):
        return f"cheap tier exited with code {execution.exit_code}"
    if guard_errors:
        return "cheap tier returned unparseable output: " + "; ".join(guard_errors)
    return None


def _run_tier_fallback(agent: AgentConfig, execution, guard_errors, execute_fallback, result_path=None):
    """Run ``execute_fallback`` once when the cheap attempt failed.

    Returns ``(reason, fallback_execution)``; both are None when no fallback is
    needed. The failed result file is removed first so a retry that writes
    nothing cannot inherit the unparseable output from the cheap attempt.
    """
    reason = _cheap_failure(agent, execution, guard_errors)
    if reason is None:
        return None, None
    if result_path is not None:
        try:
            result_path.unlink()
        except OSError:
            pass
    return reason, execute_fallback()


def _record_tier_fallback(conn, agent: AgentConfig, target: str | None, tokens: dict, *, reason: str, failed_model, model) -> dict:
    """Record one cheap-to-default substitution for ``metrics.models``.

    The record names the model that actually ran, its tier and why the cheap
    attempt was abandoned, so a silent cheap-tier failure is impossible.
    """
    record = {
        "from": tiers.CHEAP_TIER,
        "to": tiers.DEFAULT_TIER,
        "model": model or "default",
        "failed_model": failed_model or "default",
        "reason": reason,
    }
    tokens["tier_fallback"] = record
    db.audit(conn, agent.name, "run.tier_fallback_applied", target, record)
    return record


def _merge_usage(tokens: dict, extra: dict) -> dict:
    """Add a second attempt's token totals (and per-model tiers) into ``tokens``."""
    for key, value in extra.items():
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            tokens[key] = tokens.get(key, 0) + value
        elif key == "models" and isinstance(value, dict):
            merged = tokens.setdefault("models", {})
            for name, model_totals in value.items():
                bucket = merged.setdefault(name, {})
                for metric, amount in model_totals.items():
                    if metric == "tier":
                        bucket.setdefault("tier", amount)
                    else:
                        bucket[metric] = bucket.get(metric, 0) + amount
    return tokens


def _escalate_cheap_failure(conn, org: Org, agent: AgentConfig, message, *, reason: str, outcome: str, mailbox=None) -> str | None:
    """Surface a clerk cheap-tier failure to main instead of letting it pass.

    Clerk handles ambiguous mail, so a degraded clerk is a routing risk: main
    gets one parent-linked escalation per failed cheap attempt, whether or not
    the default-tier retry then succeeded.
    """
    target = "main" if "main" in org.agents else str(message["sender"] or "")
    if target not in org.agents:
        return None
    envelope = Envelope.from_dict(
        {
            "to": target,
            "from": agent.name,
            "type": "escalation",
            "subject": f"cheap-tier failure: {subject_title(message['subject'])}",
            "body": (
                f"{agent.name} ran on the cheap tier and the attempt failed: {reason}.\n"
                f"Outcome after the default-tier fallback: {outcome}.\n"
                f"Message: {message['id']}. The fallback is recorded in metrics.models."
            ),
            "project": message["project"],
            "priority": "normal",
            "root_id": message["root_id"],
            "reply_to": message["id"],
            "expects_reply": False,
            "idempotency_key": f"{message['id']}:cheap-tier-failure",
            "refs": {"root_message": message["id"]},
        }
    )
    return inbox.enqueue(conn, envelope, mailbox, list(org.agents), org=org)


def _permission_args(agent: AgentConfig, project: ProjectConfig | None) -> list[str]:
    allow = list(project.allow) if project is not None and project.allow is not None else list(agent.allow)
    deny = list(
        dict.fromkeys(
            list(agent.deny)
            + (list(project.deny) if project is not None else [])
            + tiers.deny_rules(agent.tier)
        )
    )
    args: list[str] = []
    if "all" in allow:
        args.append("--allow-all")
    else:
        for rule in allow:
            args += ["--allow-tool", rule]
    for rule in deny:
        args += ["--deny-tool", rule]
    return args


def _mcp_args(agent: AgentConfig, settings: Settings) -> list[str]:
    if not agent.mcp_config:
        return []
    mcp_path = Path(agent.mcp_config).expanduser()
    if not mcp_path.is_absolute():
        mcp_path = (settings.home / mcp_path).resolve()
    return ["--additional-mcp-config", f"@{mcp_path}"]


def _tool_scope_args(agent: AgentConfig) -> list[str]:
    """Tool presence/asking flags, all opt-in so an unset config is a no-op."""
    args: list[str] = []
    if agent.available_tools:
        args += ["--available-tools", ",".join(agent.available_tools)]
    if agent.excluded_tools:
        args += ["--excluded-tools", ",".join(agent.excluded_tools)]
    if not agent.ask_user:
        args.append("--no-ask-user")
    return args


def _secret_args(settings: Settings) -> list[str]:
    secrets = (settings.get("AGENTS_SECRET_ENV_VARS") or DEFAULT_SECRETS).strip()
    return ["--secret-env-vars", secrets] if secrets else []


def cli_trace_fields(launcher: str) -> dict:
    """Per-run trace fields naming the payload and the launcher label.

    ``session.start`` records the launcher label, which can lag the payload that
    executes (2026-12-04: a 1.0.119 shim ran the 1.0.120 build), so the run
    trace carries both.
    """
    identity = version_pin.cli_identity(launcher)
    return {
        "cli": str(launcher),
        "cli_effective": identity.get("effective"),
        "cli_label": identity.get("label"),
    }


def cli_bin(settings: Settings, agent: AgentConfig) -> str:
    """Launcher for ``agent``: its per-lane version, else the host launcher.

    A lane-level override exists so one bounded trial can run a different build
    while every other lane keeps ``Settings.copilot_bin`` (``AGENTS_COPILOT_BIN``
    or ``copilot`` on ``PATH``). ``system/config/copilot-version.txt`` is
    asserted by health and CI, not used to pick a binary. The versioned path is
    returned even when the install is missing: the spawn then fails naming the
    exact path instead of silently measuring the wrong build.
    """
    if not agent.cli_version:
        return settings.copilot_bin
    return str(
        version_pin.versioned_launcher(
            settings.home,
            agent.cli_version,
            settings.get(version_pin.VERSIONS_DIR_ENV),
        )
    )


class BinaryPreflightError(ConfigError):
    """Typed config failure: the CLI launcher cannot be executed.

    ``code`` is the stable prefix written to ``runs.error`` and matched by
    ``metrics.classify_error``; the message always names the requested path.
    """

    code = "binary_missing"


def resolve_cli_binary(launcher: str, *, path_env: str | None = None) -> str:
    """Resolve ``launcher`` to an executable path before a run starts (SI-114).

    A bare name is resolved through ``PATH``; a path is checked in place (a
    per-lane versioned launcher is intentionally returned even when missing, so
    the failure names exactly what was expected). ``path_env`` is a test seam
    and defaults to the process ``PATH``.
    """
    requested = str(launcher or "").strip()
    if not requested:
        raise BinaryPreflightError("binary_missing: copilot launcher is empty")
    has_sep = os.sep in requested or (os.altsep is not None and os.altsep in requested)
    if has_sep or Path(requested).expanduser().is_absolute():
        path = Path(requested).expanduser()
        if not path.is_file() or not os.access(path, os.X_OK):
            raise BinaryPreflightError(
                f"binary_missing: copilot binary not found or not executable: {requested}"
            )
        return str(path)
    found = shutil.which(requested, path=path_env)
    if not found:
        raise BinaryPreflightError(
            f"binary_missing: copilot binary not found on PATH: {requested}"
        )
    return found


def preflight_cli_binary(settings: Settings, agent: AgentConfig) -> str:
    """Resolve the exact launcher ``agent`` will exec, or raise typed (SI-114)."""
    return resolve_cli_binary(cli_bin(settings, agent))


def build_acp_argv(
    *,
    settings: Settings,
    agent: AgentConfig,
    project: ProjectConfig | None,
    profile_dir: Path,
    out_dir: Path,
    extra_dirs: list[Path] | None = None,
) -> list[str]:
    argv = [
        cli_bin(settings, agent),
        "--no-auto-update",
        "--acp",
        "--agent",
        agent.agent_name,
        "--add-dir",
        str(profile_dir),
        "--add-dir",
        str(cli_add_dir_root(settings)),
        "--log-dir",
        str(settings.logs_dir),
    ]
    model = effective_model(settings, agent)
    if model:
        argv += ["--model", model]
    credits = _credit_limit(agent, project, settings)
    if credits:
        argv += ["--max-ai-credits", str(credits)]
    if resolve_sandbox(agent, project, settings):
        argv.append("--sandbox")
    if agent.reasoning_effort:
        argv += ["--reasoning-effort", agent.reasoning_effort]
    argv += _mcp_args(agent, settings)
    project_dir = _project_dir(project, settings)
    if project_dir is not None:
        argv += ["--add-dir", str(project_dir)]
    for directory in extra_dirs or []:
        argv += ["--add-dir", str(directory)]
    argv += _permission_args(agent, project)
    argv += _secret_args(settings)
    argv += _tool_scope_args(agent)
    argv += list(agent.extra_args)
    return argv


def _acp_usage(usage: dict) -> dict:
    return {
        "modelMetrics": {
            "acp": {
                "usage": {
                    "inputTokens": int(usage.get("inputTokens") or 0),
                    "outputTokens": int(usage.get("outputTokens") or 0),
                    "cacheReadTokens": int(usage.get("cachedReadTokens") or 0),
                    "cacheWriteTokens": int(usage.get("cachedWriteTokens") or 0),
                    "reasoningTokens": int(usage.get("thoughtTokens") or 0),
                }
            }
        },
        "totalNanoAiu": usage.get("totalNanoAiu"),
    }


def _heartbeat_stopped(conn, run_id: str) -> bool:
    """Whether this run must stop heartbeating: it or its message is already terminal.

    A worker orphaned by a supervisor restart, cancel or dead-letter used to keep
    writing heartbeats, which hid the run from ``reap_stale_runs`` forever even
    after the message was done/dead/cancelled.
    """
    row = conn.execute(
        """
        SELECT r.status AS run_status, m.state AS message_state
        FROM runs r LEFT JOIN messages m ON m.id = r.message_id
        WHERE r.id = ?
        """,
        (run_id,),
    ).fetchone()
    if row is None:
        return True
    return row["run_status"] != "running" or row["message_state"] in inbox.TERMINAL_STATES


def _lease_keeper_loop(
    settings: Settings, run_id: str, message_id: str, stop: threading.Event
) -> None:
    """Renew the message lease and run heartbeat until the run is finalized.

    Covers the acceptance verify and the final result write, which happen after
    the worker's own heartbeat stops. Without this, a verify longer than
    ``AGENTS_LEASE_SECONDS`` let the supervisor reap a live run as dead.
    """
    interval = max(
        1, min(settings.heartbeat_seconds, max(1, settings.lease_seconds // 3))
    )
    heartbeat_conn = None
    try:
        while not stop.wait(interval):
            try:
                if heartbeat_conn is None:
                    heartbeat_conn = db.connect(settings.db_path)
                row = heartbeat_conn.execute(
                    "SELECT state FROM messages WHERE id = ?", (message_id,)
                ).fetchone()
                if row is None or row["state"] not in ("claimed", "running"):
                    return
                heartbeat_conn.execute(
                    "UPDATE runs SET heartbeat_at = ? WHERE id = ? AND status = 'running'",
                    (db.iso(), run_id),
                )
                inbox.renew(heartbeat_conn, message_id, settings.lease_seconds)
            except Exception:
                # A locked database must not kill the keeper: retry next tick.
                if heartbeat_conn is not None:
                    try:
                        heartbeat_conn.close()
                    except Exception:
                        pass
                    heartbeat_conn = None
    finally:
        if heartbeat_conn is not None:
            try:
                heartbeat_conn.close()
            except Exception:
                pass


def _heartbeat_loop(settings: Settings, run_id: str, message_id: str, stop: threading.Event) -> None:
    heartbeat_conn = None
    try:
        while not stop.wait(settings.heartbeat_seconds):
            try:
                if heartbeat_conn is None:
                    heartbeat_conn = db.connect(settings.db_path)
                if _heartbeat_stopped(heartbeat_conn, run_id):
                    return
                heartbeat_conn.execute("UPDATE runs SET heartbeat_at = ? WHERE id = ?", (db.iso(), run_id))
                inbox.renew(heartbeat_conn, message_id, settings.lease_seconds)
            except Exception:
                # A locked database must not kill the heartbeat thread: drop the
                # connection and retry on the next tick.
                if heartbeat_conn is not None:
                    try:
                        heartbeat_conn.close()
                    except Exception:
                        pass
                    heartbeat_conn = None
    finally:
        if heartbeat_conn is not None:
            try:
                heartbeat_conn.close()
            except Exception:
                pass


def _loop_notice(hit: LoopHit) -> str:
    """The corrective notice for a loop hit: steered on ACP, trace-only in job mode."""
    wording = "similar arguments" if hit.kind == "similar" else "the same arguments"
    return (
        f"You are repeating {hit.tool} with {wording} "
        f"(signature {hit.signature}, repeats {hit.repeat_count}). "
        "Do not retry it again; stop and hand off with a result naming the blocker."
    )


def _tool_denial_text(denial: dict) -> str:
    """The tool error handed back to the agent when a ``tool.pre`` hook denies."""
    return (
        f"Tool error: {denial.get('tool') or 'tool'} was blocked before it ran"
        f" (guard: {denial.get('hook') or 'tool.pre'}). Reason: {denial.get('reason')}."
        " The call did not execute; do not retry it unchanged."
    )


def _post_edit_feedback(
    hook_runner: hooks_store.HookRunner,
    event: dict,
    tool_names: dict[str, str],
    agent: AgentConfig | None,
    pending: dict[str, dict],
    *,
    cwd: str,
    db_path,
    run_id: str,
    notice_dir=None,
    delivery: str = "steer",
) -> dict | None:
    """Run the optional post-edit linter and return agent-visible feedback.

    ``None`` when the knob is unset, the call was not an edit of a source file,
    or the linter failed: the tool result status never changes either way.
    """
    config = hook_runner.post_edit_lint
    if config is None:
        return None
    target = hooks_store.pop_edit_target(event, pending, tool_names)
    if target is None:
        return None
    data = event.get("data")
    data = data if isinstance(data, dict) else {}
    call_id = data.get("toolCallId") or data.get("tool_call_id")
    payload = {
        "agent": agent.name if agent is not None else None,
        "tool": target.get("tool"),
        "call_id": str(call_id) if call_id else None,
        "phase": "post",
        "status": "ok" if data.get("success", True) else "error",
        "path": target.get("path"),
        "operation": target.get("operation"),
        "cwd": str(cwd),
    }
    lines = hooks_store.lint_feedback(
        hook_runner.fire_post_edit_lint(payload), max_lines=config.max_lines
    )
    if not lines:
        return None
    text = hooks_store.lint_text(target, lines)
    if db_path is not None or notice_dir is not None:
        _queue_steer(
            db_path, run_id, text, actor="post_edit_lint", notice_dir=notice_dir
        )
    return {
        "type": "session.warning",
        "data": {
            "message": text,
            "delivery": delivery,
            "post_edit_lint": {
                "path": target.get("path"),
                "tool": target.get("tool"),
                "lines": len(lines),
            },
        },
    }


def _tool_post_context_event(
    hook_runner: hooks_store.HookRunner,
    results: list[dict],
    event: dict,
    tool_names: dict[str, str],
    *,
    db_path,
    run_id: str,
    delivery: str = "steer",
    notice_dir=None,
) -> dict | None:
    """One agent-visible context event from exit-0 ``tool.post`` hooks (SI-169).

    ``None`` when disabled, when no hook printed ``additionalContext``, or when
    the hook failed/timed out. The text rides through steering once and the
    event carries only its byte count and digest, never the text twice.
    """
    config = getattr(hook_runner, "tool_post_context", None)
    text, meta = hooks_store.tool_post_context(results, config)
    if not text:
        return None
    data = event.get("data")
    data = data if isinstance(data, dict) else {}
    call_id = data.get("toolCallId") or data.get("tool_call_id")
    tool = (tool_names or {}).get(str(call_id)) if call_id else None
    tool = str(tool or data.get("toolName") or data.get("name") or "tool")
    call = str(call_id) if call_id else None
    if db_path is not None or notice_dir is not None:
        _queue_steer(
            db_path, run_id, text, actor="tool_post_context", notice_dir=notice_dir
        )
    payload = {
        "tool": tool,
        "call_id": call,
        "bytes": meta.get("tool_post_context_bytes", 0),
        "digest": meta.get("tool_post_context_digest"),
        "truncated": bool(meta.get("tool_post_context_truncated")),
        **{
            key: meta[key]
            for key in (
                "tool_post_context",
                "tool_post_context_bytes",
                "tool_post_context_digest",
                "tool_post_context_hooks",
                "tool_post_context_errors",
                "tool_post_context_truncated",
            )
            if key in meta
        },
    }
    return {
        "type": "session.warning",
        "data": {
            "message": text,
            "delivery": delivery,
            "tool": tool,
            "call_id": call,
            "tool_post_context": payload,
        },
    }


def _skill_trigger_event(
    result: dict,
    *,
    db_path,
    run_id: str,
    delivery: str = "steer",
    notice_dir=None,
) -> dict:
    """One agent-visible event for a path-triggered skill (SI-189).

    In ACP the capped body rides through steering once; in job mode it rides
    through the CLI hook notice queue when ``notice_dir`` is set, else the
    event is trace-only but still carries the capped body for the transcript.
    The trace line records the trigger.
    """
    text = str(result.get("text") or "")
    if notice_dir is not None or (db_path is not None and delivery == "steer"):
        _queue_steer(
            db_path, run_id, text, actor="skill_trigger", notice_dir=notice_dir
        )
    payload = {
        key: value for key, value in result.items() if key != "text"
    }
    payload["delivery"] = delivery
    return {
        "type": "session.skill_triggered",
        "data": {
            **payload,
            "message": text,
            "text": text,
        },
    }


def _record_tool_post_context(run_trace, context_event: dict | None) -> None:
    if context_event is None:
        return
    payload = context_event.get("data", {}).get("tool_post_context")
    if isinstance(payload, dict):
        run_trace.record_tool_context(payload)


def _tool_fail_context_event(
    hook_runner: hooks_store.HookRunner,
    results: list[dict],
    event: dict,
    tool_names: dict[str, str],
    *,
    db_path,
    run_id: str,
    delivery: str = "steer",
    notice_dir=None,
) -> dict | None:
    """One agent-visible context event from exit-0 ``tool.fail`` hooks (SI-188).

    Mirror of ``_tool_post_context_event`` for failed tool calls: ``None`` when
    disabled, when no hook printed ``additionalContext``, or when the hook
    failed/timed out.
    """
    config = getattr(hook_runner, "tool_fail_context", None)
    text, meta = hooks_store.tool_fail_context(results, config)
    if not text:
        return None
    data = event.get("data")
    data = data if isinstance(data, dict) else {}
    call_id = data.get("toolCallId") or data.get("tool_call_id")
    tool = (tool_names or {}).get(str(call_id)) if call_id else None
    tool = str(tool or data.get("toolName") or data.get("name") or "tool")
    call = str(call_id) if call_id else None
    if db_path is not None or notice_dir is not None:
        _queue_steer(
            db_path, run_id, text, actor="tool_fail_context", notice_dir=notice_dir
        )
    payload = {
        "tool": tool,
        "call_id": call,
        "bytes": meta.get("tool_fail_context_bytes", 0),
        "digest": meta.get("tool_fail_context_digest"),
        "truncated": bool(meta.get("tool_fail_context_truncated")),
        **{
            key: meta[key]
            for key in (
                "tool_fail_context",
                "tool_fail_context_bytes",
                "tool_fail_context_digest",
                "tool_fail_context_hooks",
                "tool_fail_context_errors",
                "tool_fail_context_truncated",
            )
            if key in meta
        },
    }
    return {
        "type": "session.warning",
        "data": {
            "message": text,
            "delivery": delivery,
            "tool": tool,
            "call_id": call,
            "tool_fail_context": payload,
        },
    }


def _record_tool_fail_context(run_trace, context_event: dict | None) -> None:
    if context_event is None:
        return
    payload = context_event.get("data", {}).get("tool_fail_context")
    if isinstance(payload, dict):
        run_trace.record_tool_fail_context(payload)


def _queue_tool_denial(
    db_path: Path | str, run_id: str, denial: dict, *, notice_dir=None
) -> bool:
    """Deliver a denial reason to the agent (SI-085).

    ACP runs claim a steering row; job runs with ``notice_dir`` set queue the
    reason for the CLI postToolUse hook instead.
    """
    return _queue_steer(
        db_path,
        run_id,
        _tool_denial_text(denial),
        actor="tool_guard",
        notice_dir=notice_dir,
    )


def _native_cli_guard_active(settings, notice_dir) -> bool:
    """True when the job-mode CLI plugin runs guard-tool as preToolUse."""
    if notice_dir is None:
        return False
    try:
        plugin = cli_notices.plugin_dir(settings)
        return (plugin / "guard_hook.py").is_file()
    except Exception:
        return False


def _drop_native_guard_tool_pre(hook_runner) -> None:
    """Drop the org guard-tool ``tool.pre`` entry the native hook replaces.

    The CLI preToolUse hook runs ``system/hooks/guard-tool.py`` before dispatch
    and reports denials through its spool; firing the same entry again from the
    runner after ``tool.execution_start`` would evaluate the guard twice and
    double-consume one-shot approvals. Other ``tool.pre`` hooks still run.
    """
    hooks = hook_runner.hooks.get("tool.pre")
    if not hooks:
        return
    kept = [hook for hook in hooks if "guard-tool.py" not in str(hook)]
    if kept:
        hook_runner.hooks["tool.pre"] = kept
    else:
        hook_runner.hooks.pop("tool.pre", None)


def _emit_terminal_closure(
    conn, run_id: str, turn_budget, *, reason: str = stop_policy.TURN_BUDGET,
    sink=None,
) -> list[dict]:
    """Persist closure events for subagents/turns/tools still open at a stop.

    ACP path: the events go through the run's EventSink so they land in the
    events table and trace in order. Job mode appends the same closure list to
    its pending batch (see ``record_stop_closure``) and flushes once.
    """
    if turn_budget is None:
        return []
    events = turn_budget.closure_events(reason)
    if sink is not None:
        for event in events:
            sink.push(event)
        return events
    if conn is None:
        return events
    for event in events:
        try:
            row = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS max_seq FROM events WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            seq = int(row["max_seq"] or 0) + 1
            _flush_events(conn, run_id, [(seq, event)])
        except sqlite3.Error:
            break
    return events


def _terminate_after_stop(proc, kill_grace: float) -> None:
    """Escalate SIGTERM to SIGKILL within ``kill_grace`` for a budget stop."""
    if proc.poll() is not None:
        return
    terminate_process(proc.pid)
    deadline = time.monotonic() + max(0.0, float(kill_grace or 0.0))
    while proc.poll() is None and time.monotonic() < deadline:
        time.sleep(0.05)
    if proc.poll() is None:
        terminate_process(proc.pid, signal.SIGKILL)


def _notice_event(kind: str, message: str, payload: dict, *, delivery: str) -> dict:
    """One ``session.warning`` event, naming whether the model can see it.

    ``delivery`` is ``"steer"`` when the notice is queued for in-band delivery
    (ACP steering on the ACP path, the CLI postToolUse hook on a job run with
    ``stop_policy.in_band_notices``) and ``"trace_only"`` when it is recorded
    only (job path without the flag: stdin is closed after the prompt). Triage
    must be able to tell the two apart: a delivered notice also has a
    ``session.steer`` event from the channel that carried it.
    """
    return {
        "type": "session.warning",
        "data": {"message": message, kind: payload, "delivery": delivery},
    }


def _read_nudge_event(
    nudge: read_nudge_store.ReadNudge,
    event: dict,
    tool_names: dict[str, str],
    pending: dict[str, bool],
    *,
    db_path,
    run_id: str,
    notice_dir=None,
    delivery: str = "steer",
) -> dict | None:
    """One ``session.warning`` when a bash read cluster earns the SI-126 hint."""
    hint = nudge.observe_complete(event, tool_names, pending)
    if not hint:
        return None
    if db_path is not None or notice_dir is not None:
        _queue_steer(
            db_path, run_id, hint, actor="read_nudge", notice_dir=notice_dir
        )
    return {
        "type": "session.warning",
        "data": {
            "message": hint,
            "delivery": delivery,
            "read_nudge": {"consecutive": nudge.consecutive, "hints": nudge.hints},
        },
    }


def _verify_nudge_enabled(org, message, cwd: Path) -> bool:
    """Whether a done-without-verify early notice applies to this run."""
    policy = result_guard.verify_policy(org)
    if not (policy.get("enabled") and policy.get("mode") == "enforce"):
        return False
    return _repo_work(None, message, Path(cwd))


def _verify_nudge_event(
    nudge,
    event: dict,
    *,
    db_path,
    run_id: str,
    delivery: str = "steer",
    notice_dir=None,
) -> dict | None:
    """One ``session.warning`` when a done result.json lacks ``verify``."""
    hint = nudge.observe_complete(event)
    if not hint:
        return None
    if db_path is not None or notice_dir is not None:
        _queue_steer(
            db_path, run_id, hint, actor="verify_nudge", notice_dir=notice_dir
        )
    return {
        "type": "session.warning",
        "data": {
            "message": hint,
            "delivery": delivery,
            "verify_nudge": {"hints": nudge.hints},
        },
    }


def _queue_loop_notice(
    db_path: Path | str, run_id: str, text: str, *, notice_dir=None
) -> bool:
    """Deliver the loop notice through in-band steering (ACP or CLI hook)."""
    return _queue_steer(
        db_path, run_id, text, actor="loop_guard", notice_dir=notice_dir
    )


def _queue_steer(
    db_path: Path | str, run_id: str, text: str, *, actor: str, notice_dir=None
) -> bool:
    """Queue one notice for in-band delivery.

    With ``notice_dir`` set (job path) this writes a notice file claimed by the
    CLI hook; otherwise it inserts a pending steering row for the ACP runner
    (own connection, no locks).
    """
    if notice_dir is not None:
        return cli_notices.enqueue(notice_dir, actor=actor, text=text, kind=actor)
    if db_path is None:
        return False
    try:
        steer_conn = db.connect(db_path)
    except Exception:
        return False
    try:
        steer_conn.execute(
            "INSERT INTO steering (run_id, message_id, actor, text, state, created_at)"
            " VALUES (?, NULL, ?, ?, 'pending', ?)",
            (run_id, actor, text, db.iso()),
        )
        steer_conn.commit()
        return True
    except Exception:
        return False
    finally:
        try:
            steer_conn.close()
        except Exception:
            pass


def _observe_restart(
    conn,
    settings: Settings,
    message,
    run_id: str,
    *,
    session_id: str | None,
    result_path: Path,
    out_dir: Path,
    fallback_text: str = "",
    deliver: str = "steer",
    notice_dir=None,
) -> tuple[bool, dict | None, dict | None]:
    """Observe a queued supervisor restart for one live run.

    Returns ``(notified_now, intent, notice_event)``. The model is told once per
    restart cycle (through steering or the CLI hook notice queue when
    ``deliver == "steer"``); an agent-written checkpoint is attached as soon as
    it appears. Non-restart runs see no event, no steer and no checkpoint file.
    """
    pending = restart_mod.pending(settings)
    intent = restart_resume.get_intent(conn, message["id"])
    if pending is None and (
        not restart_resume.is_active(intent) or intent.get("kind") == "pause"
    ):
        return False, intent, None
    if not session_id:
        row = conn.execute(
            "SELECT session_id FROM messages WHERE id = ?", (message["id"],)
        ).fetchone()
        session_id = row["session_id"] if row is not None else None
    reason = (pending or {}).get("reason") or (intent or {}).get("reason") or ""
    requested_at = (pending or {}).get("requested_at") or (intent or {}).get("requested_at")
    checkpoint_path = restart_resume.checkpoint_path_for(out_dir)
    notified_now = False
    notice = None
    if pending is not None:
        first, intent = restart_resume.mark_notified(
            conn,
            message_id=message["id"],
            run_id=run_id,
            agent=message["recipient"],
            session_id=session_id,
            reason=reason,
            requested_at=requested_at,
        )
        if first:
            notified_now = True
            text = restart_resume.notice_text(reason, checkpoint_path)
            if deliver == "steer":
                _queue_steer(
                    settings.db_path,
                    run_id,
                    text,
                    actor="restart",
                    notice_dir=notice_dir,
                )
            notice = _notice_event(
                "restart",
                text,
                {
                    "reason": reason,
                    "requested_at": requested_at,
                    "checkpoint_path": str(checkpoint_path),
                    "session_id": session_id,
                },
                delivery=deliver,
            )
            db.audit(
                conn,
                "supervisor",
                "run.restart_notified",
                run_id,
                {
                    "message_id": message["id"],
                    "session_id": session_id,
                    "reason": reason,
                    "delivery": deliver,
                    "checkpoint_path": str(checkpoint_path),
                },
            )
    if restart_resume.is_active(intent):
        detected = restart_resume.detect_agent_checkpoint(
            result_path,
            out_dir,
            run_id=run_id,
            session_id=session_id,
            fallback_text=fallback_text,
        )
        if detected is not None:
            checkpoint, path = detected
            changed, intent = restart_resume.record_checkpoint(
                conn,
                message_id=message["id"],
                run_id=run_id,
                agent=message["recipient"],
                session_id=session_id,
                checkpoint=checkpoint,
                checkpoint_path=path,
                agent_written=True,
                reason=reason,
                requested_at=requested_at,
            )
            if changed:
                db.audit(
                    conn,
                    "supervisor",
                    "run.restart_checkpoint",
                    run_id,
                    {
                        "message_id": message["id"],
                        "session_id": session_id,
                        "checkpoint_path": path,
                        "checkpoint_state": checkpoint.get("state"),
                        "source": checkpoint.get("source"),
                        "bytes": len(json.dumps(checkpoint, sort_keys=True)),
                    },
                )
    return notified_now, intent, notice


def _live_checkpoint_text(run_id: str) -> str:
    """Last assistant text kept by the in-process run checkpoint."""
    entry = _CHECKPOINTS.get(run_id)
    if entry is None:
        return ""
    try:
        return entry["get"]() if entry.get("get") else entry.get("text", "")
    except Exception:
        return ""


def live_checkpoint_text(run_id: str) -> str:
    """Public accessor for the in-process run checkpoint text."""
    return _live_checkpoint_text(run_id)


def _pause_watch_loop(
    settings: Settings,
    run_id: str,
    message_id: str,
    proc_holder: dict,
    stop: threading.Event,
    grace_seconds: float = PAUSE_KILL_GRACE_SECONDS,
) -> None:
    """Stop the child of a run whose pause was requested while it is executing.

    Runs on its own DB connection so the web panel (a separate process) only has
    to write the pause intent; the runner polls it and sends SIGTERM (escalating
    to SIGKILL after ``grace_seconds``) to the child process group. A pause
    cancelled by resume before SIGTERM is sent leaves the run untouched.
    """
    conn = None
    pid: int | None = None
    signalled_at: float | None = None
    killed = False
    try:
        while not stop.wait(0.3):
            try:
                if conn is None:
                    conn = db.connect(settings.db_path)
                if pause.requested_intent(conn, message_id) is None:
                    pid = None
                    signalled_at = None
                    killed = False
                    continue
                proc = proc_holder.get("proc")
                if proc is not None and proc.poll() is not None:
                    continue
                current_pid = proc.pid if proc is not None else None
                if current_pid is None:
                    row = conn.execute(
                        "SELECT pid FROM runs WHERE id = ?", (run_id,)
                    ).fetchone()
                    current_pid = row["pid"] if row is not None else None
                if not current_pid:
                    continue
                if pid != current_pid or signalled_at is None:
                    pid = int(current_pid)
                    signalled_at = time.monotonic()
                    killed = False
                    terminate_process(pid, signal.SIGTERM)
                elif (
                    not killed
                    and grace_seconds is not None
                    and time.monotonic() - signalled_at >= grace_seconds
                ):
                    killed = True
                    terminate_process(pid, signal.SIGKILL)
            except Exception:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                    conn = None
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _finished_cleanly_for_pause(execution: ExecResult, result_path: Path) -> bool:
    """True when the run produced a real non-failed result before pause landed."""
    if execution.spawn_failed or execution.timed_out or execution.error:
        return False
    if execution.exit_code not in (0, None):
        return False
    if getattr(execution, "stop_cause", None):
        return False
    data = _read_result_json(result_path)
    if not isinstance(data, dict) or result_is_checkpoint(data):
        return False
    try:
        result = AgentResult.from_dict(data)
    except Exception:
        return False
    return result.status != "failed"


def _suspend_for_pause(
    conn,
    settings: Settings,
    message,
    agent: AgentConfig,
    run_id: str,
    execution: ExecResult,
    *,
    result_path: Path,
    out_dir: Path,
    transcript_path: Path,
    hook_runner,
    release_result=None,
):
    """Park a paused run instead of completing/failing it.

    Returns None when no pause is pending (or the run already finished cleanly
    before the pause took effect, in which case the pause intent is superseded
    and normal finalization continues).
    """
    intent = pause.requested_intent(conn, message["id"])
    if intent is None:
        return None
    if _finished_cleanly_for_pause(execution, result_path):
        pause.supersede(
            conn,
            message_id=message["id"],
            run_id=run_id,
            reason="run finished cleanly before pause took effect",
        )
        return None
    row = conn.execute(
        "SELECT session_id FROM messages WHERE id = ?", (message["id"],)
    ).fetchone()
    session_id = (row["session_id"] if row is not None else None) or intent.get(
        "session_id"
    )
    fallback_text = (
        (execution.last_text or "").strip()
        or _live_checkpoint_text(run_id)
        or pause.RESUME_DEFAULT_TEXT
    )
    checkpoint, _agent_written, path = restart_resume.capture_checkpoint(
        settings,
        result_path=result_path,
        out_dir=out_dir,
        run_id=run_id,
        session_id=session_id,
        fallback_text=fallback_text,
    )
    tokens = _summarise_usage(execution.usage or {}, tier=agent.tier)
    tokens = _finished_run_tokens(
        conn, settings, run_id, execution.usage or {}, tokens
    )
    credits = tokens.get("totalNanoAiu")
    summary = str(checkpoint.get("summary") or "").strip() or (
        "paused; resume continues in the same session"
    )
    parked = pause.park(
        conn,
        message_id=message["id"],
        run_id=run_id,
        agent=agent.name,
        session_id=session_id,
        checkpoint=checkpoint,
        checkpoint_path=path,
        reason=intent.get("reason") or pause.PAUSE_REASON,
        requested_at=intent.get("requested_at"),
        summary=summary,
        tokens=tokens,
        exit_code=execution.exit_code,
        credits=credits,
    )
    if parked is None:
        return None
    if release_result is not None:
        release_result()
    try:
        hook_runner.fire(
            "run.end",
            {
                "agent": agent.name,
                "status": "handoff",
                "run_status": "paused",
                "paused": True,
                "exit_code": execution.exit_code,
                "error": None,
                "summary": summary,
            },
        )
    except Exception:
        pass
    return RunOutcome(
        run_id,
        "paused",
        "paused",
        AgentResult(status="handoff", summary=summary),
        execution.exit_code,
        None,
        transcript_path,
    )


def _suspend_for_restart(
    conn,
    settings: Settings,
    message,
    agent: AgentConfig,
    run_id: str,
    execution: ExecResult,
    *,
    result_path: Path,
    out_dir: Path,
    transcript_path: Path,
    hook_runner,
    release_result=None,
):
    """Park a finishing run for the queued restart instead of completing/failing.

    The message returns to the queue with its session id and attempt count
    intact and its checkpoint persisted, so the new supervisor resumes the same
    task in the same session. Returns None when no restart applies.
    """
    intent = restart_resume.should_suspend(conn, settings, message["id"])
    if intent is None:
        return None
    pending = restart_mod.pending(settings) or {}
    requested_at = pending.get("requested_at") or intent.get("requested_at")
    reason = pending.get("reason") or intent.get("reason") or "restart requested"
    row = conn.execute(
        "SELECT session_id FROM messages WHERE id = ?", (message["id"],)
    ).fetchone()
    session_id = row["session_id"] if row is not None else None
    if not session_id:
        try:
            session_id = message["session_id"]
        except (KeyError, IndexError, TypeError):
            session_id = None
    fallback_text = (execution.last_text or "").strip() or _live_checkpoint_text(run_id)
    checkpoint, _agent_written, path = restart_resume.capture_checkpoint(
        settings,
        result_path=result_path,
        out_dir=out_dir,
        run_id=run_id,
        session_id=session_id,
        fallback_text=fallback_text,
    )
    restart_resume.record_checkpoint(
        conn,
        message_id=message["id"],
        run_id=run_id,
        agent=agent.name,
        session_id=session_id,
        checkpoint=checkpoint,
        checkpoint_path=path,
        agent_written=True,
        reason=reason,
        requested_at=requested_at,
    )
    requeued = restart_resume.requeue_for_restart(
        conn,
        message_id=message["id"],
        session_id=session_id,
        reason=reason,
        checkpoint_path=path,
        run_id=run_id,
        agent=agent.name,
        requested_at=requested_at,
    )
    if not requeued:
        current = conn.execute(
            "SELECT state FROM messages WHERE id = ?", (message["id"],)
        ).fetchone()
        if current is None or current["state"] != "queued":
            return None
    tokens = _summarise_usage(execution.usage or {}, tier=agent.tier)
    tokens = _finished_run_tokens(
        conn, settings, run_id, execution.usage or {}, tokens
    )
    credits = tokens.get("totalNanoAiu")
    stop_cause = stop_policy.RESTART
    summary = str(checkpoint.get("summary") or "").strip() or (
        "checkpoint saved; task resumes after the supervisor restart"
    )
    _checkpoint_result(
        result_path,
        cause="restart_suspend",
        summary=summary,
        stop_cause=stop_policy.RESTART,
        status="restarted",
    )
    run_status = "restarted"
    result = AgentResult(status="restarted", summary=summary)
    if release_result is not None:
        release_result()
    _finish_run(
        conn,
        settings,
        run_id,
        run_status,
        execution.exit_code,
        credits,
        tokens,
        execution.error,
        agent,
        result,
        stop_cause=stop_cause,
    )
    db.audit(
        conn,
        "supervisor",
        "run.restart_suspended",
        run_id,
        {
            "message_id": message["id"],
            "session_id": session_id,
            "checkpoint_path": path,
            "checkpoint_source": checkpoint.get("source"),
            "exit_code": execution.exit_code,
            "execution_stop_cause": execution.stop_cause,
            "run_status": run_status,
            "reason": reason,
        },
    )
    try:
        hook_runner.fire(
            "run.end",
            {
                "agent": agent.name,
                "status": "handoff",
                "run_status": run_status,
                "exit_code": execution.exit_code,
                "error": execution.error,
                "summary": summary,
            },
        )
    except Exception:
        pass
    return RunOutcome(
        run_id,
        "restarted",
        "queued",
        result,
        execution.exit_code,
        execution.error,
        transcript_path,
    )


def _missing_session(result) -> bool:
    """Whether a finished attempt failed because its stored session is gone."""
    if result.spawn_failed or result.timed_out:
        return False
    return is_missing_session_error(result.error) or is_missing_session_error(result.stderr_tail)


class RunLog:
    """Per-run log file fed by the child's stdout *and* stderr.

    Copilot writes its events to stdout (the transcript) and only diagnostics to
    stderr, so redirecting stderr alone left nearly every ``runtime/logs`` file
    empty. Both streams are mirrored here; ``stderr_tail`` keeps a bounded copy
    of stderr alone for stop-cause and missing-session detection.

    ``mirror_limit_bytes`` caps the stdout copy only, because the transcript
    already holds that stream in full (see ``runlog.StdoutMirror``).
    """

    def __init__(
        self,
        path: Path,
        tail_limit: int = 4000,
        mirror_limit_bytes: int = 0,
        transcript_path: Path | None = None,
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._stream = path.open("w", encoding="utf-8")
        self._lock = threading.Lock()
        self._tail_limit = tail_limit
        self._mirror = runlog.StdoutMirror(mirror_limit_bytes)
        self._mirror.transcript = str(transcript_path) if transcript_path else None
        self._stderr: list[str] = []
        self._stderr_chars = 0

    def __enter__(self) -> "RunLog":
        return self

    def __exit__(self, *exc_info) -> None:
        with self._lock:
            for line in self._mirror.closing_lines():
                self._write(line)
            self._stream.close()

    def _write(self, line: str) -> None:
        if not line.endswith("\n"):
            line += "\n"
        self._stream.write(line)
        self._stream.flush()

    def stdout(self, line: str) -> None:
        with self._lock:
            write_it, marker = self._mirror.admit(line)
            if write_it:
                self._write(line)
            elif marker:
                self._write(marker)

    def stderr(self, line: str) -> None:
        with self._lock:
            self._write(line)
            self._stderr.append(line)
            self._stderr_chars += len(line)
            while self._stderr_chars > self._tail_limit and len(self._stderr) > 1:
                self._stderr_chars -= len(self._stderr.pop(0))

    def stderr_tail(self) -> str:
        with self._lock:
            text = "".join(self._stderr)
        return " ".join(text.splitlines())[-self._tail_limit :]


def _execute_job(
    *,
    conn,
    settings: Settings,
    argv: list[str],
    prompt: str,
    cwd: Path,
    env: dict[str, str],
    log_path: Path,
    transcript_path: Path,
    usage_path: Path,
    run_id: str,
    message,
    timeout: int,
    on_start,
    result_path: Path,
    on_handoff=None,
    kill_grace: float = 10.0,
    budget: context_budget.ContextBudget | None = None,
    agent: AgentConfig | None = None,
    hook_runner: hooks_store.HookRunner | None = None,
    wip_limits: dict | None = None,
    org: Org | None = None,
    task_budget_guard: task_budget.TaskBudget | None = None,
    preloaded_skills: list[dict] | None = None,
    notice_dir: Path | None = None,
    result_gate: ResultEventGate | None = None,
) -> ExecResult:
    deadline = time.monotonic() + timeout
    delivery_label = "steer" if notice_dir is not None else "trace_only"
    if notice_dir is not None:
        # Mirror the plugin hook into user hooks too: CLI 1.0.129 drops
        # --plugin-dir hooks when resuming a session with a custom agent.
        cli_notices.ensure_user_hook(settings, env=env)
    state = {
        "timed_out": False, "overflow": False, "loop": None, "loop_guard": None,
        "turn_budget": False, "turn_budget_detail": None,
        "task_budget": False, "task_budget_detail": None,
    }
    event_limit = settings.max_events
    turn_budget = _turn_budget_for_run(conn, settings, message, run_id)
    if task_budget_guard is None:
        task_budget_guard = task_budget.TaskBudget(0)
    live_usage = {"tokens": 0}

    def current_live_tokens() -> int:
        data = _read_usage(usage_path)
        tokens = 0
        if data:
            try:
                tokens = task_budget.tokens_used(_summarise_usage(data))
            except Exception:
                tokens = 0
        return max(live_usage["tokens"], tokens)
    guard = LoopGuard(
        settings.max_repeat_calls,
        max_calls=settings.max_tool_calls,
        max_no_progress=settings.max_tool_calls_without_progress,
        similarity=settings.loop_similarity,
    )
    last_text = ""
    tail = _DeltaTail()
    exit_code: int | None = None
    error: str | None = None
    run_trace = trace_store.RunTrace(settings.runtime_dir, run_id, message["id"])
    if agent is not None:
        override = resolve_provider(settings, agent)
        run_trace.record_run(
            model=override.model if override else agent.model,
            tier=agent.tier,
            extra=cli_trace_fields(argv[0]),
        )
    if hook_runner is None:
        hook_runner = hooks_store.HookRunner({}, run_trace)
    native_guard = _native_cli_guard_active(settings, notice_dir)
    if native_guard:
        _drop_native_guard_tool_pre(hook_runner)
        try:
            cli_notices.guard_events_path(Path(notice_dir).parent).unlink()
        except OSError:
            pass
    wip = wip_store.Checkpoints(settings, wip_limits, run_id, cwd, run_trace)
    if budget is None:
        budget = context_budget.ContextBudget(0)
    tool_names: dict[str, str] = {}
    tool_args: dict[str, str] = {}
    tool_arg_values: dict[str, object] = {}
    tool_verbs: dict[str, str] = {}
    tool_commands: dict[str, str] = {}
    tool_paths: dict[str, str] = {}
    tool_attempts: dict[str, int] = {}
    skill_loads = None
    if agent is not None:
        skill_loads = prompt_blocks.SkillBodyLoads(
            agent.profile_dir(settings.home),
            settings.home,
            prompt_blocks._skill_body_limit(org),
            linked_skills=getattr(agent, "skills", None),
            cwd=cwd,
            preloaded=preloaded_skills,
        )

    with RunLog(
        log_path,
        mirror_limit_bytes=settings.run_log_mirror_kib * 1024,
        transcript_path=transcript_path,
    ) as run_log, transcript_path.open("w", encoding="utf-8") as transcript:
        try:
            proc = subprocess.Popen(
                argv,
                cwd=str(cwd),
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                start_new_session=True,
            )
        except FileNotFoundError:
            return ExecResult(
                exit_code=None,
                last_text="",
                usage={},
                timed_out=False,
                error=f"copilot binary not found: {argv[0]}",
                spawn_failed=True,
            )

        def drain_stderr() -> None:
            assert proc.stderr is not None
            try:
                for line in proc.stderr:
                    run_log.stderr(line)
            finally:
                proc.stderr.close()

        stderr_reader = threading.Thread(target=drain_stderr, daemon=True)
        stderr_reader.start()

        stop = threading.Event()

        def watchdog() -> None:
            heartbeat_conn = None
            try:
                last_heartbeat = time.monotonic()
                while not stop.wait(1.0):
                    moment = time.monotonic()
                    if moment - last_heartbeat >= settings.heartbeat_seconds:
                        last_heartbeat = moment
                        try:
                            if heartbeat_conn is None:
                                heartbeat_conn = db.connect(settings.db_path)
                            # Skip (do not return): the deadline check below must
                            # still stop a worker whose run was already reaped.
                            if not _heartbeat_stopped(heartbeat_conn, run_id):
                                heartbeat_conn.execute(
                                    "UPDATE runs SET heartbeat_at = ? WHERE id = ?", (db.iso(), run_id)
                                )
                                inbox.renew(heartbeat_conn, message["id"], settings.lease_seconds)
                        except Exception:
                            # Never let a locked database kill the watchdog: the
                            # deadline check below must still run.
                            if heartbeat_conn is not None:
                                try:
                                    heartbeat_conn.close()
                                except Exception:
                                    pass
                                heartbeat_conn = None
                    if moment > deadline and not state["timed_out"]:
                        state["timed_out"] = True
                        terminate_process(proc.pid)
                        grace = time.monotonic() + kill_grace
                        while proc.poll() is None and time.monotonic() < grace:
                            time.sleep(0.5)
                        if proc.poll() is None:
                            terminate_process(proc.pid, signal.SIGKILL)
                        return
            finally:
                if heartbeat_conn is not None:
                    try:
                        heartbeat_conn.close()
                    except Exception:
                        pass

        watcher = threading.Thread(target=watchdog, daemon=True)
        watcher.start()
        child_reaped = False
        try:
            _record_worker_pid(conn, run_id, proc.pid)
            if on_start is not None:
                on_start(proc)

            def feed_stdin() -> None:
                try:
                    if proc.stdin is not None:
                        proc.stdin.write(prompt)
                        proc.stdin.close()
                except (BrokenPipeError, OSError):
                    pass

            threading.Thread(target=feed_stdin, daemon=True).start()

            # Repair/retry/fallback phases reuse this run_id and its events
            # table: continue the run's seq instead of restarting at 1.
            seq = db.next_event_seq(conn, run_id) - 1
            result_seen = False
            bwrap_recovered = False
            meaningful = 0
            edit_pending: dict[str, dict] = {}
            read_pending: dict[str, bool] = {}
            read_nudge = read_nudge_store.ReadNudge()
            verify_nudge = verify_nudge_store.VerifyNudge(
                result_path,
                enabled=_verify_nudge_enabled(org, message, cwd),
            )
            batch: list[tuple[int, dict]] = []
            handoff_seen = False
            delivery_tail = (
                cli_notices.DeliveryTail(notice_dir) if notice_dir is not None else None
            )
            guard_tail = (
                cli_notices.GuardEventTail(Path(notice_dir).parent)
                if notice_dir is not None
                else None
            )
            pending_guard_events: dict[str, list[dict]] = {}
            started_tool_calls: set[str] = set()

            def emit_guard_record(record: dict) -> None:
                nonlocal seq
                kind = str(record.get("kind") or "")
                if kind == "denied":
                    payload = _tool_denied_event(
                        {
                            "tool": record.get("tool"),
                            "call_id": record.get("call_id"),
                            "reason": record.get("reason"),
                            "hook": record.get("hook"),
                            "rule": record.get("rule"),
                            "resolved_path": record.get("resolved_path"),
                            "warning": record.get("warning"),
                        }
                    )
                elif kind == "routed":
                    payload = _guard_routed_event(record)
                elif kind == "approved":
                    payload = _guard_approved_event(record)
                else:
                    return
                seq += 1
                run_trace.record(payload, seq)
                batch.append((seq, payload))

            def drain_guard_events() -> None:
                if guard_tail is None:
                    return
                for item in guard_tail.poll():
                    call_id = str(item.get("call_id") or "")
                    if not call_id or call_id in started_tool_calls:
                        emit_guard_record(item)
                    else:
                        pending_guard_events.setdefault(call_id, []).append(item)

            def drain_delivered() -> None:
                nonlocal seq
                if delivery_tail is None:
                    return
                for item in delivery_tail.poll():
                    seq += 1
                    actor = str(item.get("actor") or "runner")
                    text = str(item.get("text") or "")
                    steer_event = {
                        "type": "session.steer",
                        "data": {
                            "text": text,
                            "channel": "cli_hook",
                            "actor": actor,
                            "kind": item.get("kind"),
                        },
                    }
                    run_trace.record(steer_event, seq)
                    batch.append((seq, steer_event))
                    try:
                        conn.execute(
                            "INSERT INTO steering (run_id, message_id, actor, text,"
                            " state, created_at, delivered_at)"
                            " VALUES (?, ?, ?, ?, 'delivered', ?, ?)",
                            (
                                run_id,
                                message["id"],
                                actor,
                                text,
                                str(item.get("ts") or db.iso()),
                                db.iso(),
                            ),
                        )
                    except sqlite3.Error:
                        pass

            def record_stop_closure() -> None:
                nonlocal seq
                for closure in turn_budget.closure_events(stop_policy.TURN_BUDGET):
                    seq += 1
                    closure.setdefault("timestamp", db.iso())
                    try:
                        transcript.write(json.dumps(closure, ensure_ascii=False) + "\n")
                    except (OSError, ValueError):
                        pass
                    run_trace.record(closure, seq)
                    batch.append((seq, closure))
                try:
                    transcript.flush()
                except (OSError, ValueError):
                    pass

            last_restart_watch = 0.0
            assert proc.stdout is not None
            line_queue: queue.Queue = queue.Queue()

            def pump_stdout() -> None:
                try:
                    for raw_line in proc.stdout:
                        line_queue.put(raw_line)
                except (OSError, ValueError):
                    pass
                finally:
                    try:
                        proc.stdout.close()
                    except (OSError, ValueError, AttributeError):
                        pass
                    line_queue.put(None)

            threading.Thread(target=pump_stdout, daemon=True, name="job-stdout").start()

            def watch_restart() -> None:
                nonlocal seq, last_restart_watch
                moment = time.monotonic()
                if moment - last_restart_watch < 1.0:
                    return
                # Job-mode stdin is closed after the prompt, so the restart
                # notice is trace evidence (or a notice file for the CLI hook);
                # poll on idle too because a silent model turn or a long tool
                # call emits no stdout for minutes.
                last_restart_watch = moment
                try:
                    _notified, _intent, notice = _observe_restart(
                        conn,
                        settings,
                        message,
                        run_id,
                        session_id=None,
                        result_path=result_path,
                        out_dir=result_path.parent,
                        fallback_text=last_text,
                        deliver=delivery_label,
                        notice_dir=notice_dir,
                    )
                except Exception as exc:
                    notice = None
                    print(f"restart watch error: {exc}", file=sys.stderr)
                if notice is not None:
                    seq += 1
                    run_trace.record(notice, seq)
                    batch.append((seq, notice))

            def lines():
                # A long tool call emits nothing on stdout for minutes: flush
                # the pending batch on idle so its events stay live and survive
                # a hard kill instead of waiting for the child to exit.
                while True:
                    try:
                        item = line_queue.get(timeout=0.5)
                    except queue.Empty:
                        drain_delivered()
                        drain_guard_events()
                        watch_restart()
                        if batch:
                            _flush_events(conn, run_id, batch)
                            batch.clear()
                        continue
                    if item is None:
                        return
                    yield item

            for line in lines():
                transcript.write(line)
                transcript.flush()
                run_log.stdout(line)
                event = _parse_line(line)
                if event.get("type") == "result":
                    result_seen = True
                drain_delivered()
                drain_guard_events()
                watch_restart()
                seq += 1
                event_seq = seq
                guard_denial = None
                guard_routes: list[dict] = []
                guard_rewrites: list[dict] = []
                guard_approvals: list[dict] = []
                if event.get("type") == "tool.execution_start":
                    guard_denial = _tool_pre_guard(
                        hook_runner,
                        event,
                        tool_names,
                        agent,
                        cwd=str(cwd),
                        db_path=settings.db_path,
                        run_id=run_id,
                        result_path=result_path,
                        routed_out=guard_routes,
                        rewritten_out=guard_rewrites,
                        approved_out=guard_approvals,
                        notice_dir=notice_dir,
                    )
                context_budget.remember_tool(
                    event, tool_names, tool_args, tool_verbs, tool_commands,
                    tool_paths, tool_arg_values,
                )
                audit = context_budget.truncate_tool_event(
                    event, budget, tool_names, tool_args, tool_verbs, tool_commands,
                    tool_paths, tool_arg_values,
                )
                if audit is not None:
                    seq += 1
                    run_trace.record(audit, seq)
                    batch.append((seq, audit))
                run_trace.record(event, event_seq)
                turn_action = turn_budget.observe(event)
                if turn_action == "warn":
                    seq += 1
                    wrap_text = turn_budget.wrap_up_text()
                    if notice_dir is not None:
                        _queue_steer(
                            settings.db_path,
                            run_id,
                            wrap_text,
                            actor="turn_budget",
                            notice_dir=notice_dir,
                        )
                    wrap = _notice_event(
                        "turn_budget",
                        wrap_text,
                        {"turns": turn_budget.count, "limit": turn_budget.limit},
                        delivery=delivery_label,
                    )
                    run_trace.record(wrap, seq)
                    batch.append((seq, wrap))
                elif turn_action == "stop":
                    state["turn_budget"] = True
                    state["turn_budget_detail"] = turn_budget.detail()
                    batch.append((event_seq, event))
                    _checkpoint_result(
                        result_path,
                        cause="turn_budget",
                        summary=last_text,
                        stop_cause=stop_policy.TURN_BUDGET,
                        turns=turn_budget.count,
                    )
                    record_stop_closure()
                    _terminate_after_stop(proc, kill_grace)
                    break
                live_usage["tokens"] = max(
                    live_usage["tokens"], task_budget.event_usage_tokens(event)
                )
                if event.get("type") == "tool.execution_start":
                    if task_budget_guard.observe(
                        event, extra_tokens=current_live_tokens()
                    ) == "stop":
                        state["task_budget"] = True
                        detail = task_budget_guard.detail(
                            extra_tokens=current_live_tokens()
                        )
                        state["task_budget_detail"] = detail
                        _checkpoint_result(
                            result_path,
                            cause="task_budget",
                            summary=last_text,
                            stop_cause=stop_policy.TASK_BUDGET,
                            task_budget=detail,
                        )
                        terminate_process(proc.pid)
                        break
                    if hook_runner.post_edit_lint is not None:
                        hooks_store.remember_edit_target(event, tool_names, edit_pending)
                    wip.observe_start(event, tool_names)
                    read_nudge.observe_start(event, tool_names, read_pending)
                    if skill_loads is not None:
                        skill_loads.observe_start(event, tool_names)
                        for trigger in skill_loads.observe_trigger(event, tool_names):
                            run_trace.record_skill_trigger(trigger)
                            trigger_event = _skill_trigger_event(
                                trigger,
                                db_path=settings.db_path,
                                run_id=run_id,
                                delivery=delivery_label,
                                notice_dir=notice_dir,
                            )
                            seq += 1
                            batch.append((seq, trigger_event))
                    for rewrite in guard_rewrites:
                        seq += 1
                        rewritten_event = _guard_rewritten_event(rewrite)
                        run_trace.record(rewritten_event, seq)
                        batch.append((seq, rewritten_event))
                    for route in guard_routes:
                        seq += 1
                        routed_event = _guard_routed_event(route)
                        run_trace.record(routed_event, seq)
                        batch.append((seq, routed_event))
                    for approved in guard_approvals:
                        seq += 1
                        approved_event = _guard_approved_event(approved)
                        run_trace.record(approved_event, seq)
                        batch.append((seq, approved_event))
                    if guard_denial is not None:
                        seq += 1
                        denied = _tool_denied_event(guard_denial)
                        run_trace.record(denied, seq)
                        batch.append((seq, denied))
                    start_data = (
                        event.get("data") if isinstance(event.get("data"), dict) else {}
                    )
                    start_call_id = str(
                        start_data.get("toolCallId")
                        or start_data.get("tool_call_id")
                        or ""
                    )
                    if start_call_id:
                        started_tool_calls.add(start_call_id)
                        for record in pending_guard_events.pop(start_call_id, []):
                            emit_guard_record(record)
                if event.get("type") == "tool.execution_complete":
                    # Fires once per completed tool call and must never break the run.
                    if not bwrap_recovered:
                        missing = bwrap_chdir_path(
                            json.dumps(event.get("data") or {}, ensure_ascii=False)
                        )
                        if missing:
                            bwrap_recovered = True
                            action = "recreated"
                            try:
                                Path(missing).mkdir(parents=True, exist_ok=True)
                            except OSError as exc:
                                action = f"failed: {exc}"
                            db.audit(
                                conn,
                                "supervisor",
                                "run.workdir_missing",
                                run_id,
                                {
                                    "action": action,
                                    "path": missing,
                                    "phase": "tool_failure",
                                    "message_id": message["id"],
                                },
                            )
                    post_results = hook_runner.fire(
                        "tool.post", _tool_post_payload(event, tool_names, agent)
                    )
                    _record_memory_search_trace(
                        org, settings, agent, message, event, tool_names
                    )
                    context_event = _tool_post_context_event(
                        hook_runner,
                        post_results,
                        event,
                        tool_names,
                        db_path=settings.db_path,
                        run_id=run_id,
                        delivery=delivery_label,
                        notice_dir=notice_dir,
                    )
                    if context_event is not None:
                        _record_tool_post_context(run_trace, context_event)
                        seq += 1
                        batch.append((seq, context_event))
                    if hook_runner.wants("tool.fail"):
                        failure = hooks_store.tool_fail_payload(
                            event, tool_names, agent, tool_attempts
                        )
                        if failure is not None:
                            fail_results = hook_runner.fire(
                                "tool.fail",
                                {**failure, "run_id": run_id, "message_id": message["id"],
                                 "project": dict(message).get("project")},
                            )
                            fail_context_event = _tool_fail_context_event(
                                hook_runner,
                                fail_results,
                                event,
                                tool_names,
                                db_path=settings.db_path,
                                run_id=run_id,
                                delivery=delivery_label,
                                notice_dir=notice_dir,
                            )
                            if fail_context_event is not None:
                                _record_tool_fail_context(run_trace, fail_context_event)
                                seq += 1
                                batch.append((seq, fail_context_event))
                    lint_event = _post_edit_feedback(
                        hook_runner,
                        event,
                        tool_names,
                        agent,
                        edit_pending,
                        cwd=str(cwd),
                        db_path=settings.db_path,
                        run_id=run_id,
                        notice_dir=notice_dir,
                        delivery=delivery_label,
                    )
                    if lint_event is not None:
                        seq += 1
                        run_trace.record(lint_event, seq)
                        batch.append((seq, lint_event))
                    nudge_event = _read_nudge_event(
                        read_nudge,
                        event,
                        tool_names,
                        read_pending,
                        db_path=settings.db_path,
                        run_id=run_id,
                        notice_dir=notice_dir,
                        delivery=delivery_label,
                    )
                    if nudge_event is not None:
                        seq += 1
                        run_trace.record(nudge_event, seq)
                        batch.append((seq, nudge_event))
                    verify_nudge_event = _verify_nudge_event(
                        verify_nudge,
                        event,
                        db_path=settings.db_path,
                        run_id=run_id,
                        notice_dir=notice_dir,
                        delivery=delivery_label,
                    )
                    if verify_nudge_event is not None:
                        seq += 1
                        run_trace.record(verify_nudge_event, seq)
                        batch.append((seq, verify_nudge_event))
                    wip.observe_complete(event, tool_names)
                    if skill_loads is not None:
                        outcome = skill_loads.observe_complete(event, tool_names)
                        if outcome is not None:
                            run_trace.record_skill(outcome["load"])
                            warning = outcome.get("warning")
                            if warning is not None:
                                seq += 1
                                warning_event = {
                                    "type": "session.warning",
                                    "data": {
                                        "message": prompt_blocks.skill_body_warning_text(warning),
                                        "skill_body": warning,
                                    },
                                }
                                run_trace.record(warning_event, seq)
                                batch.append((seq, warning_event))
                            deprecation = outcome.get("deprecation")
                            if deprecation is not None:
                                seq += 1
                                deprecation_event = {
                                    "type": "session.warning",
                                    "data": {
                                        "message": prompt_blocks.skill_deprecation_warning_text(deprecation),
                                        "skill_deprecation": deprecation,
                                    },
                                }
                                run_trace.record(deprecation_event, seq)
                                batch.append((seq, deprecation_event))
                        for failure in skill_loads.drain_failures():
                            seq += 1
                            failure_data = {
                                "skill": failure.get("skill"),
                                "reason": failure.get("reason"),
                                "message": prompt_blocks.skill_load_fail_text(failure),
                            }
                            if failure.get("detail"):
                                failure_data["detail"] = failure["detail"]
                            if failure.get("call_id"):
                                failure_data["call_id"] = failure["call_id"]
                            failure_event = {
                                "type": "session.skill_load_fail",
                                "data": failure_data,
                            }
                            run_trace.record(failure_event, seq)
                            batch.append((seq, failure_event))
                            hook_runner.fire(
                                "session.skill_load_fail",
                                {
                                    **failure_data,
                                    "run_id": run_id,
                                    "message_id": message["id"],
                                    "project": dict(message).get("project"),
                                },
                            )
                    # SI-070: a kill between tool calls must still leave a result.
                    _checkpoint_result(result_path, cause="incomplete_run", summary=last_text)
                if not db.is_ephemeral_event(event):
                    meaningful += 1
                if result_gate is not None and event.get("type") == "result":
                    result_gate.hold(event)
                else:
                    batch.append((event_seq, event))
                if len(batch) >= 20:
                    _flush_events(conn, run_id, batch)
                    batch.clear()
                if event.get("type") == "assistant.message_delta":
                    data = event.get("data")
                    if isinstance(data, dict):
                        delta = data.get("deltaContent")
                        if isinstance(delta, str):
                            tail.delta(delta)
                elif event.get("type") in ("assistant.turn_start", "tool.execution_start"):
                    # A tool call or a new turn ends the message being streamed.
                    tail.reset()
                if event.get("type") == "assistant.message":
                    data = event.get("data")
                    content = data.get("content") if isinstance(data, dict) else None
                    # Some CLI builds send ``assistant.message`` with empty content
                    # and stream the text only as deltas; fall back to those.
                    text = tail.commit(content if isinstance(content, str) else None)
                    if text:
                        last_text = text
                        _note_checkpoint_text(run_id, text)
                    if on_handoff is not None and not handoff_seen:
                        partial = _read_handoff(result_path)
                        if partial is not None and on_handoff(partial):
                            handoff_seen = True
                loop_hit = guard.observe_hit(event)
                if loop_hit is not None and not state["loop"]:
                    state["loop_guard"] = loop_hit.payload()
                    if loop_hit.action == "warn":
                        # SI-072: one corrective notice before any kill. Job-mode
                        # stdin is closed after the prompt: queue it for the CLI
                        # postToolUse hook when in-band notices are enabled, else
                        # it stays trace-only and the rule is stated up front in
                        # the prompt's # Limits block.
                        seq += 1
                        notice = _loop_notice(loop_hit)
                        if notice_dir is not None:
                            _queue_loop_notice(
                                settings.db_path,
                                run_id,
                                notice,
                                notice_dir=notice_dir,
                            )
                        warning = _notice_event(
                            "loop_guard",
                            notice,
                            loop_hit.payload(),
                            delivery=delivery_label,
                        )
                        run_trace.record(warning, seq)
                        batch.append((seq, warning))
                        continue
                    state["loop"] = loop_hit.message
                    _write_json_atomic(result_path.parent / "loop-guard.json", loop_hit.payload())
                    _checkpoint_result(
                        result_path,
                        cause="loop_guard",
                        summary=last_text,
                        stop_cause=stop_policy.LOOP_GUARD,
                        loop_guard=loop_hit.payload(),
                    )
                    terminate_process(proc.pid)
                    break
                if event_limit and meaningful > event_limit and not state["overflow"]:
                    state["overflow"] = True
                    terminate_process(proc.pid)
                    break
            drain_delivered()
            drain_guard_events()
            for records in list(pending_guard_events.values()):
                for record in records:
                    emit_guard_record(record)
            pending_guard_events.clear()
            _flush_events(conn, run_id, batch)
            batch.clear()
            # A kill mid-message leaves no ``assistant.message`` terminator: keep
            # the pending deltas, the last words describe the run.
            last_text = tail.commit() or last_text
            exit_code = proc.wait()
            child_reaped = True
            stderr_reader.join(timeout=5)
            stderr_tail = run_log.stderr_tail()
            discard_share_on_success(usage_path.parent / SHARE_FILENAME, exit_code)
            if state["overflow"]:
                error = f"event cap exceeded ({meaningful} events, limit {event_limit})"
            elif state["turn_budget"]:
                error = f"turn budget reached ({turn_budget.count} turns, limit {turn_budget.limit})"
            elif state["task_budget"]:
                detail = state["task_budget_detail"] or {}
                error = (
                    f"task budget reached ({detail.get('spent', 0)} tokens, "
                    f"limit {detail.get('limit', 0)})"
                )
            elif state["loop"]:
                error = state["loop"]
                if exit_code in (0, None):
                    exit_code = 1
            if not result_seen:
                # The CLI can exit (or be killed) without writing its closing
                # result event. Persist one so the transcript ends with the
                # terminal exit code instead of a mid-work tail.
                seq += 1
                result_event = {
                    "type": "result",
                    "timestamp": db.iso(),
                    "exitCode": exit_code,
                    "synthetic": True,
                }
                run_trace.record(result_event, seq)
                try:
                    transcript.write(json.dumps(result_event, ensure_ascii=False) + "\n")
                    transcript.flush()
                except (OSError, ValueError):
                    pass
                if result_gate is not None:
                    result_gate.hold(result_event)
                else:
                    batch.append((seq, result_event))
                    _flush_events(conn, run_id, batch)
                    batch.clear()
        finally:
            if batch:
                try:
                    _flush_events(conn, run_id, batch)
                    batch.clear()
                except Exception:
                    pass
            stop.set()
            watcher.join(timeout=15)
            if not child_reaped:
                try:
                    _ensure_child_stopped(proc, kill_grace)
                except Exception:
                    pass
            stderr_reader.join(timeout=5)

    turn_budget_detail = None
    if state["turn_budget"]:
        turn_budget_detail = state["turn_budget_detail"] or turn_budget.detail()
        _record_turn_budget_stop(conn, run_id, message, turn_budget_detail)

    return ExecResult(
        exit_code=exit_code,
        last_text=last_text,
        usage=_read_usage(usage_path),
        timed_out=state["timed_out"],
        error=error,
        context=budget.stats(),
        stop_cause=stop_policy.classify_exit(
            exit_code,
            timed_out=state["timed_out"],
            loop_guard=bool(state["loop"] or state["overflow"]),
            turn_budget=state["turn_budget"],
            task_budget=state["task_budget"],
            log_text=stderr_tail,
        ),
        loop_guard=state["loop_guard"],
        turns=turn_budget.count if turn_budget.enabled else None,
        turn_budget=turn_budget_detail,
        subagent_turns=(
            turn_budget.subagent_turns if turn_budget.enabled and turn_budget.subagent_turns else None
        ),
        subagent_turns_by_agent=(
            dict(turn_budget.subagent_turns_by_agent)
            if turn_budget.enabled and turn_budget.subagent_turns_by_agent
            else None
        ),
        task_budget=state["task_budget_detail"] if state["task_budget"] else None,
        stderr_tail=stderr_tail,
        skill=skill_loads.summary() if skill_loads is not None else None,
    )


_ACP_USAGE_KEYS = ("inputTokens", "outputTokens", "cachedReadTokens", "cachedWriteTokens", "thoughtTokens")
_ACP_STOP_REASONS = {"end_turn", "max_tokens", "max_turn_requests", "refusal"}


def _sum_acp_usage(responses: list[dict]) -> dict:
    total = {key: 0 for key in _ACP_USAGE_KEYS}
    nano = 0
    for response in responses:
        usage = response.get("usage") or {}
        for key in _ACP_USAGE_KEYS:
            total[key] += int(usage.get(key) or 0)
        nano += int(usage.get("totalNanoAiu") or 0)
    if nano:
        total["totalNanoAiu"] = nano
    return total


def _claim_steer(conn, run_id: str):
    """Claim one pending steering row for delivery. Returns the row or None."""
    row = conn.execute(
        "SELECT * FROM steering WHERE run_id = ? AND state = 'pending' ORDER BY id LIMIT 1",
        (run_id,),
    ).fetchone()
    if row is None:
        return None
    claimed = conn.execute(
        "UPDATE steering SET state = 'delivering', delivered_at = ? WHERE id = ? AND state = 'pending'",
        (db.iso(), row["id"]),
    )
    return row if claimed.rowcount else None


def _finish_steer(conn, steer_id: int, state: str, error: str | None = None) -> None:
    conn.execute(
        "UPDATE steering SET state = ?, error = ?, delivered_at = COALESCE(delivered_at, ?) WHERE id = ?",
        (state, error, db.iso(), steer_id),
    )


def _drop_pending_steers(conn, run_id: str) -> None:
    conn.execute("UPDATE steering SET state = 'dropped' WHERE run_id = ? AND state = 'pending'", (run_id,))


def _run_acp_turn(
    conn,
    session: acp.AcpSession,
    session_id: str,
    prompt: str,
    timeout: int,
    run_id: str,
    on_event,
    watch=None,
) -> tuple[dict, list[dict], bool]:
    """Send the task prompt and deliver mid-turn steering requests.

    ACP has no queue: a ``session/prompt`` sent while a turn is running cancels
    that turn and is processed immediately. That is exactly the steering
    semantics we want, so the task prompt runs on a worker thread and this loop
    injects steers as they arrive.
    """
    box: dict = {}
    steers: list[dict] = []

    def worker() -> None:
        try:
            box["response"] = session.prompt(session_id, prompt, timeout=timeout)
        except BaseException as exc:  # handed back to the run thread
            box["error"] = exc

    thread = threading.Thread(target=worker, daemon=True, name="acp-prompt")
    thread.start()
    deadline = time.monotonic() + timeout
    timed_out = False
    try:
        while True:
            if watch is not None:
                try:
                    watch()
                except Exception as exc:  # never let the watcher kill a run
                    print(f"restart watch error: {exc}", file=sys.stderr)
            steer = _claim_steer(conn, run_id)
            if steer is not None:
                on_event(
                    {
                        "type": "session.steer",
                        "data": {"text": steer["text"], "request": steer["id"]},
                    }
                )
                remaining = max(1.0, deadline - time.monotonic())
                try:
                    response = session.prompt(session_id, steer["text"], timeout=remaining)
                except acp.AcpTimeout:
                    timed_out = True
                    _finish_steer(conn, steer["id"], "failed", "steer timed out")
                    session.cancel(session_id)
                    break
                except Exception as exc:
                    _finish_steer(conn, steer["id"], "failed", str(exc))
                    on_event({"type": "session.warning", "data": {"message": f"steer failed: {exc}"}})
                else:
                    steers.append(response)
                    _finish_steer(conn, steer["id"], "delivered")
                continue
            if not thread.is_alive():
                break
            if time.monotonic() >= deadline:
                timed_out = True
                session.cancel(session_id)
                break
            thread.join(timeout=0.5)
    finally:
        if thread.is_alive():
            thread.join(timeout=10)
        if thread.is_alive() and "error" not in box:
            box["error"] = acp.AcpTimeout("agent did not stop after cancellation")
    return box, steers, timed_out


def _execute_codex(
    *,
    conn,
    settings: Settings,
    agent: AgentConfig,
    message,
    prompt: str,
    cwd: Path,
    env: dict[str, str],
    out_dir: Path,
    log_path: Path,
    transcript_path: Path,
    usage_path: Path,
    run_id: str,
    session_id: str,
    resume: bool,
    sandbox: bool,
    extra_dirs: list[Path] | None,
    timeout: int,
    result_path: Path,
    hook_runner: hooks_store.HookRunner,
    on_start=None,
    org: Org | None = None,
    result_gate: ResultEventGate | None = None,
) -> ExecResult:
    """Run one pilot attempt through ``codex exec --json`` on OpenScale.

    Codex speaks OpenScale's OpenAI *Responses* API natively, so no local wire
    adapter is needed. Events are translated to the Copilot shapes the runner
    already records, and lifecycle hooks fire at the same points (hook parity).
    """
    run_trace = trace_store.RunTrace(settings.runtime_dir, run_id, message["id"])
    provider = codex_runner.provider_config(settings)
    home = codex_runner.codex_home(settings, agent)
    codex_runner.write_config(home, provider)
    try:
        argv = codex_runner.build_argv(
            settings=settings,
            agent=agent,
            cwd=cwd,
            out_dir=out_dir,
            session_id=session_id,
            resume=resume,
            sandbox=sandbox,
            extra_dirs=extra_dirs or [],
        )
    except codex_runner.CodexUnavailable as exc:
        return ExecResult(
            exit_code=None, last_text="", usage={}, timed_out=False,
            error=str(exc), spawn_failed=True,
        )
    child = codex_runner.child_env(settings, agent, env, provider, home)
    events: list[dict] = []
    tool_names: dict[str, str] = {}
    tool_args: dict[str, str] = {}
    last_text = {"text": ""}
    batch: list[tuple[int, dict]] = []
    seq = db.next_event_seq(conn, run_id) - 1
    last_restart_watch = [0.0]

    with RunLog(
        log_path,
        mirror_limit_bytes=settings.run_log_mirror_kib * 1024,
        transcript_path=transcript_path,
    ) as run_log, transcript_path.open("w", encoding="utf-8") as transcript:
        def on_line(line: str) -> None:
            transcript.write(line)
            run_log.stdout(line)

        def on_event(event: dict) -> None:
            nonlocal seq
            moment = time.monotonic()
            if moment - last_restart_watch[0] >= 1.0:
                last_restart_watch[0] = moment
                try:
                    _notified, _intent, notice = _observe_restart(
                        conn,
                        settings,
                        message,
                        run_id,
                        session_id=None,
                        result_path=result_path,
                        out_dir=out_dir,
                        fallback_text=last_text["text"],
                        deliver="trace_only",
                    )
                except Exception as exc:
                    notice = None
                    print(f"restart watch error: {exc}", file=sys.stderr)
                if notice is not None:
                    seq += 1
                    run_trace.record(notice, seq)
                    batch.append((seq, notice))
            seq += 1
            event_seq = seq
            kind = event.get("type")
            data = event.get("data") if isinstance(event.get("data"), dict) else {}
            guard_denial = None
            guard_routes: list[dict] = []
            guard_rewrites: list[dict] = []
            guard_approvals: list[dict] = []
            if kind == "tool.execution_start":
                call_id = str(data.get("toolCallId") or "")
                if call_id:
                    tool_names[call_id] = str(data.get("toolName") or "tool")
                guard_denial = _tool_pre_guard(
                    hook_runner, event, tool_names, agent,
                    cwd=str(cwd), db_path=settings.db_path, run_id=run_id,
                    result_path=result_path,
                    routed_out=guard_routes, rewritten_out=guard_rewrites,
                    approved_out=guard_approvals,
                )
                if call_id:
                    tool_args[call_id] = json.dumps(
                        data.get("arguments"), ensure_ascii=False
                    )
            events.append(event)
            run_trace.record(event, event_seq)
            if result_gate is not None and kind == "result":
                result_gate.hold(event)
            else:
                batch.append((event_seq, event))
            if kind == "session.start" and data.get("sessionId"):
                try:
                    conn.execute(
                        "UPDATE messages SET session_id = ? WHERE id = ?",
                        (str(data["sessionId"]), message["id"]),
                    )
                    inbox.set_session(conn, message["id"], str(data["sessionId"]))
                except Exception:
                    pass
            if kind == "tool.execution_start":
                for rewrite in guard_rewrites:
                    seq += 1
                    rewritten_event = _guard_rewritten_event(rewrite)
                    events.append(rewritten_event)
                    run_trace.record(rewritten_event, seq)
                    batch.append((seq, rewritten_event))
                for route in guard_routes:
                    seq += 1
                    routed_event = _guard_routed_event(route)
                    events.append(routed_event)
                    run_trace.record(routed_event, seq)
                    batch.append((seq, routed_event))
                for approved in guard_approvals:
                    seq += 1
                    approved_event = _guard_approved_event(approved)
                    events.append(approved_event)
                    run_trace.record(approved_event, seq)
                    batch.append((seq, approved_event))
            elif kind == "tool.execution_complete":
                call_id = str(data.get("toolCallId") or "")
                if call_id and data.get("toolName"):
                    tool_names[call_id] = str(data["toolName"])
                post_results = hook_runner.fire(
                    "tool.post", _tool_post_payload(event, tool_names, agent)
                )
                _record_memory_search_trace(
                    org, settings, agent, message, event, tool_names
                )
                context_event = _tool_post_context_event(
                    hook_runner,
                    post_results,
                    event,
                    tool_names,
                    db_path=settings.db_path,
                    run_id=run_id,
                    delivery="trace_only",
                )
                if context_event is not None:
                    _record_tool_post_context(run_trace, context_event)
                    seq += 1
                    batch.append((seq, context_event))
                if not data.get("success", True) and hook_runner.wants("tool.fail"):
                    failure = hooks_store.tool_fail_payload(
                        event, tool_names, agent, {}
                    )
                    if failure is not None:
                        fail_results = hook_runner.fire(
                            "tool.fail",
                            {**failure, "run_id": run_id, "message_id": message["id"],
                             "project": dict(message).get("project")},
                        )
                        fail_context_event = _tool_fail_context_event(
                            hook_runner,
                            fail_results,
                            event,
                            tool_names,
                            db_path=settings.db_path,
                            run_id=run_id,
                            delivery="trace_only",
                        )
                        if fail_context_event is not None:
                            _record_tool_fail_context(run_trace, fail_context_event)
                            seq += 1
                            batch.append((seq, fail_context_event))
            elif kind == "assistant.message":
                if isinstance(data.get("content"), str):
                    last_text["text"] = data["content"]
            if len(batch) >= 20:
                _flush_events(conn, run_id, batch)
                batch.clear()

        def codex_started(proc) -> None:
            _record_worker_pid(conn, run_id, proc.pid)
            if on_start is not None:
                on_start(proc)

        session = codex_runner.CodexSession(
            argv, cwd=cwd, env=child, timeout=timeout,
            on_line=on_line, on_event=on_event,
            on_start=codex_started,
        )
        try:
            session.run(prompt)
        except codex_runner.CodexUnavailable as exc:
            return ExecResult(
                exit_code=None, last_text="", usage={}, timed_out=False,
                error=str(exc), spawn_failed=True,
            )
        _flush_events(conn, run_id, batch)
        batch.clear()

    usage_payload = codex_runner.usage_payload(session, provider["model"])
    try:
        usage_path.write_text(json.dumps(usage_payload, indent=1), encoding="utf-8")
    except OSError:
        pass
    errors = [str((e.get("data") or {}).get("message") or "") for e in events
              if e.get("type") == "session.error"]
    error = None
    if session.timed_out:
        error = f"timed out after {timeout}s"
    elif errors:
        error = "; ".join(item for item in errors if item)[:1000]
    elif session.exit_code not in (0, None):
        error = f"codex exited with code {session.exit_code}"
        if session.stderr_tail:
            error += f": {session.stderr_tail[-500:]}"
    if not any(str(item.get("type")) == "result" for item in events):
        seq += 1
        result_event = {
            "type": "result",
            "timestamp": db.iso(),
            "exitCode": session.exit_code,
            "synthetic": True,
        }
        run_trace.record(result_event, seq)
        if result_gate is not None:
            result_gate.hold(result_event)
        else:
            _flush_events(conn, run_id, [(seq, result_event)])
    return ExecResult(
        exit_code=session.exit_code,
        last_text=session.last_text or last_text["text"],
        usage=usage_payload,
        timed_out=session.timed_out,
        error=error,
        stop_cause=stop_policy.classify_exit(
            session.exit_code,
            timed_out=session.timed_out,
            log_text=session.stderr_tail,
        ),
        skill=None,
    )


def _execute_acp(
    *,
    conn,
    settings: Settings,
    agent: AgentConfig,
    project: ProjectConfig | None,
    message,
    prompt: str,
    cwd: Path,
    env: dict[str, str],
    profile_dir: Path,
    out_dir: Path,
    log_path: Path,
    transcript_path: Path,
    run_id: str,
    session_id: str,
    resume: bool,
    timeout: int,
    on_start,
    pool=None,
    extra_dirs: list[Path] | None = None,
    result_path: Path,
    on_handoff=None,
    hook_runner: hooks_store.HookRunner | None = None,
    budget: context_budget.ContextBudget | None = None,
    wip_limits: dict | None = None,
    org: Org | None = None,
    task_budget_guard: task_budget.TaskBudget | None = None,
    preloaded_skills: list[dict] | None = None,
    result_gate: ResultEventGate | None = None,
) -> ExecResult:
    sink = acp.EventSink(
        settings.db_path, run_id, transcript_path, result_gate=result_gate
    )
    run_trace = trace_store.RunTrace(settings.runtime_dir, run_id, message["id"])
    run_trace.record_run(
        model=effective_model(settings, agent),
        tier=agent.tier,
        extra=cli_trace_fields(cli_bin(settings, agent)),
    )
    if hook_runner is None:
        hook_runner = hooks_store.HookRunner({}, run_trace)
    wip = wip_store.Checkpoints(settings, wip_limits, run_id, cwd, run_trace)
    trace_seq = {"n": 0}
    text_tracker = _AssistantText()
    active = {"open": True}
    result_seen = {"v": False}
    event_count = {"n": 0}
    overflow = {"hit": False}
    loop = {"hit": False, "error": None, "guard": None}
    handoff = {"seen": False}
    turn_budget_state = {"hit": False, "detail": None}
    task_budget_state = {"hit": False, "detail": None}
    turn_budget = _turn_budget_for_run(conn, settings, message, run_id)
    if task_budget_guard is None:
        task_budget_guard = task_budget.TaskBudget(0)
    event_limit = settings.max_events
    guard = LoopGuard(
        settings.max_repeat_calls,
        max_calls=settings.max_tool_calls,
        max_no_progress=settings.max_tool_calls_without_progress,
        similarity=settings.loop_similarity,
    )

    budget = budget or context_budget.budget_for(
        settings,
        agent,
        getattr(org, "limits", None),
        spill_dir=trace_store.runs_dir(settings.runtime_dir) / str(run_id),
    )
    tool_names: dict[str, str] = {}
    tool_args: dict[str, str] = {}
    tool_arg_values: dict[str, object] = {}
    tool_verbs: dict[str, str] = {}
    tool_commands: dict[str, str] = {}
    tool_paths: dict[str, str] = {}
    edit_pending: dict[str, dict] = {}
    read_pending: dict[str, bool] = {}
    read_nudge = read_nudge_store.ReadNudge()
    verify_nudge = verify_nudge_store.VerifyNudge(
        result_path,
        enabled=_verify_nudge_enabled(org, message, cwd),
    )
    tool_attempts: dict[str, int] = {}
    skill_loads = prompt_blocks.SkillBodyLoads(
        profile_dir,
        settings.home,
        prompt_blocks._skill_body_limit(org),
        linked_skills=getattr(agent, "skills", None),
        cwd=cwd,
        preloaded=preloaded_skills,
    )

    def on_event(event: dict) -> None:
        if not active["open"]:  # late event after the run released the process
            return
        if event.get("type") == "result":
            result_seen["v"] = True
        if (
            event.get("type") == "tool.execution_start"
            and not task_budget_state["hit"]
            and task_budget_guard.observe(event) == "stop"
        ):
            task_budget_state["hit"] = True
            detail = task_budget_guard.detail()
            task_budget_state["detail"] = detail
            _checkpoint_result(
                result_path,
                cause="task_budget",
                summary=text_tracker.summary(),
                stop_cause=stop_policy.TASK_BUDGET,
                task_budget=detail,
            )
            try:
                if run_state["session"] is not None and run_state["current"]:
                    run_state["session"].cancel(run_state["current"])
            except Exception:
                pass
            return
        guard_denial = None
        guard_routes: list[dict] = []
        guard_rewrites: list[dict] = []
        guard_approvals: list[dict] = []
        if event.get("type") == "tool.execution_start":
            guard_denial = _tool_pre_guard(
                hook_runner,
                event,
                tool_names,
                agent,
                cwd=str(cwd),
                db_path=settings.db_path,
                run_id=run_id,
                result_path=result_path,
                routed_out=guard_routes,
                rewritten_out=guard_rewrites,
                approved_out=guard_approvals,
            )
        context_budget.remember_tool(
            event, tool_names, tool_args, tool_verbs, tool_commands,
            tool_paths, tool_arg_values,
        )
        audit = context_budget.truncate_tool_event(
            event, budget, tool_names, tool_args, tool_verbs, tool_commands,
            tool_paths, tool_arg_values,
        )
        if audit is not None:
            trace_seq["n"] += 1
            run_trace.record(audit, trace_seq["n"])
            sink.push(audit)
        if not db.is_ephemeral_event(event):
            event_count["n"] += 1
            trace_seq["n"] += 1
            run_trace.record(event, trace_seq["n"])
        if event.get("type") == "assistant.message_delta":
            text_tracker.delta(str((event.get("data") or {}).get("content") or ""))
            _CHECKPOINTS.setdefault(run_id, {"path": result_path, "text": ""})
            _CHECKPOINTS[run_id]["get"] = text_tracker.summary
        sink.push(event)
        if event.get("type") == "tool.execution_start":
            if hook_runner.post_edit_lint is not None:
                hooks_store.remember_edit_target(event, tool_names, edit_pending)
            wip.observe_start(event, tool_names)
            read_nudge.observe_start(event, tool_names, read_pending)
            skill_loads.observe_start(event, tool_names)
            for trigger in skill_loads.observe_trigger(event, tool_names):
                run_trace.record_skill_trigger(trigger)
                trigger_event = _skill_trigger_event(
                    trigger,
                    db_path=settings.db_path,
                    run_id=run_id,
                    delivery="steer",
                )
                trace_seq["n"] += 1
                run_trace.record(trigger_event, trace_seq["n"])
                sink.push(trigger_event)
            for rewrite in guard_rewrites:
                rewritten_event = _guard_rewritten_event(rewrite)
                trace_seq["n"] += 1
                run_trace.record(rewritten_event, trace_seq["n"])
                sink.push(rewritten_event)
            for route in guard_routes:
                routed_event = _guard_routed_event(route)
                trace_seq["n"] += 1
                run_trace.record(routed_event, trace_seq["n"])
                sink.push(routed_event)
            for approved in guard_approvals:
                approved_event = _guard_approved_event(approved)
                trace_seq["n"] += 1
                run_trace.record(approved_event, trace_seq["n"])
                sink.push(approved_event)
            if guard_denial is not None:
                denied = _tool_denied_event(guard_denial)
                trace_seq["n"] += 1
                run_trace.record(denied, trace_seq["n"])
                sink.push(denied)
                sink.push(
                    {
                        "type": "session.warning",
                        "data": {
                            "message": _tool_denial_text(guard_denial),
                            "tool_denied": guard_denial,
                        },
                    }
                )
        if event.get("type") == "tool.execution_complete":
            post_results = hook_runner.fire(
                "tool.post", _tool_post_payload(event, tool_names, agent)
            )
            _record_memory_search_trace(
                org, settings, agent, message, event, tool_names
            )
            context_event = _tool_post_context_event(
                hook_runner,
                post_results,
                event,
                tool_names,
                db_path=settings.db_path,
                run_id=run_id,
                delivery="steer",
            )
            if context_event is not None:
                _record_tool_post_context(run_trace, context_event)
                trace_seq["n"] += 1
                run_trace.record(context_event, trace_seq["n"])
                sink.push(context_event)
            if hook_runner.wants("tool.fail"):
                failure = hooks_store.tool_fail_payload(
                    event, tool_names, agent, tool_attempts
                )
                if failure is not None:
                    fail_results = hook_runner.fire(
                        "tool.fail",
                        {**failure, "run_id": run_id, "message_id": message["id"],
                         "project": dict(message).get("project")},
                    )
                    fail_context_event = _tool_fail_context_event(
                        hook_runner,
                        fail_results,
                        event,
                        tool_names,
                        db_path=settings.db_path,
                        run_id=run_id,
                        delivery="steer",
                    )
                    if fail_context_event is not None:
                        _record_tool_fail_context(run_trace, fail_context_event)
                        trace_seq["n"] += 1
                        run_trace.record(fail_context_event, trace_seq["n"])
                        sink.push(fail_context_event)
            lint_event = _post_edit_feedback(
                hook_runner,
                event,
                tool_names,
                agent,
                edit_pending,
                cwd=str(cwd),
                db_path=settings.db_path,
                run_id=run_id,
            )
            if lint_event is not None:
                trace_seq["n"] += 1
                run_trace.record(lint_event, trace_seq["n"])
                sink.push(lint_event)
            nudge_event = _read_nudge_event(
                read_nudge,
                event,
                tool_names,
                read_pending,
                db_path=settings.db_path,
                run_id=run_id,
            )
            if nudge_event is not None:
                trace_seq["n"] += 1
                run_trace.record(nudge_event, trace_seq["n"])
                sink.push(nudge_event)
            verify_nudge_event = _verify_nudge_event(
                verify_nudge,
                event,
                db_path=settings.db_path,
                run_id=run_id,
                delivery="steer",
            )
            if verify_nudge_event is not None:
                trace_seq["n"] += 1
                run_trace.record(verify_nudge_event, trace_seq["n"])
                sink.push(verify_nudge_event)
            wip.observe_complete(event, tool_names)
            outcome = skill_loads.observe_complete(event, tool_names)
            if outcome is not None:
                run_trace.record_skill(outcome["load"])
                warning = outcome.get("warning")
                if warning is not None:
                    warning_event = {
                        "type": "session.warning",
                        "data": {
                            "message": prompt_blocks.skill_body_warning_text(warning),
                            "skill_body": warning,
                        },
                    }
                    trace_seq["n"] += 1
                    run_trace.record(warning_event, trace_seq["n"])
                    sink.push(warning_event)
                deprecation = outcome.get("deprecation")
                if deprecation is not None:
                    deprecation_event = {
                        "type": "session.warning",
                        "data": {
                            "message": prompt_blocks.skill_deprecation_warning_text(deprecation),
                            "skill_deprecation": deprecation,
                        },
                    }
                    trace_seq["n"] += 1
                    run_trace.record(deprecation_event, trace_seq["n"])
                    sink.push(deprecation_event)
            for failure in skill_loads.drain_failures():
                failure_data = {
                    "skill": failure.get("skill"),
                    "reason": failure.get("reason"),
                    "message": prompt_blocks.skill_load_fail_text(failure),
                }
                if failure.get("detail"):
                    failure_data["detail"] = failure["detail"]
                if failure.get("call_id"):
                    failure_data["call_id"] = failure["call_id"]
                failure_event = {
                    "type": "session.skill_load_fail",
                    "data": failure_data,
                }
                trace_seq["n"] += 1
                run_trace.record(failure_event, trace_seq["n"])
                sink.push(failure_event)
                hook_runner.fire(
                    "session.skill_load_fail",
                    {
                        **failure_data,
                        "run_id": run_id,
                        "message_id": message["id"],
                        "project": dict(message).get("project"),
                    },
                )
            # SI-070: a kill between tool calls must still leave a result.
            _checkpoint_result(result_path, cause="incomplete_run", summary=text_tracker.summary())
            # The message that requested this tool is complete; later deltas
            # belong to the next assistant message.
            text_tracker.boundary()
        if on_handoff is not None and not handoff["seen"] and event.get("type") == "assistant.message":
            partial = _read_handoff(result_path)
            if partial is not None and on_handoff(partial):
                handoff["seen"] = True
        loop_hit = guard.observe_hit(event)
        if loop_hit is not None and not loop["hit"]:
            loop["guard"] = loop_hit.payload()
            if loop_hit.action == "warn":
                # SI-072: deliver one corrective notice through ACP steering;
                # cancel only if the same signature trips again.
                notice = _loop_notice(loop_hit)
                _queue_loop_notice(settings.db_path, run_id, notice)
                sink.push(
                    _notice_event(
                        "loop_guard", notice, loop_hit.payload(), delivery="steer"
                    )
                )
                return
            loop["hit"] = True
            loop["error"] = loop_hit.message
            _write_json_atomic(result_path.parent / "loop-guard.json", loop_hit.payload())
            _checkpoint_result(
                result_path,
                cause="loop_guard",
                summary=text_tracker.summary(),
                stop_cause=stop_policy.LOOP_GUARD,
                loop_guard=loop_hit.payload(),
            )
            try:
                if run_state["session"] is not None and run_state["current"]:
                    run_state["session"].cancel(run_state["current"])
            except Exception:
                pass
            return
        turn_action = turn_budget.observe(event)
        if turn_action == "warn":
            notice = turn_budget.wrap_up_text()
            _queue_steer(settings.db_path, run_id, notice, actor="turn_budget")
            sink.push(
                _notice_event(
                    "turn_budget",
                    notice,
                    {"turns": turn_budget.count, "limit": turn_budget.limit},
                    delivery="steer",
                )
            )
        elif turn_action == "stop":
            turn_budget_state["hit"] = True
            turn_budget_state["detail"] = turn_budget.detail()
            _checkpoint_result(
                result_path,
                cause="turn_budget",
                summary=text_tracker.summary(),
                stop_cause=stop_policy.TURN_BUDGET,
                turns=turn_budget.count,
            )
            _emit_terminal_closure(
                None, run_id, turn_budget, reason=stop_policy.TURN_BUDGET, sink=sink
            )
            try:
                if run_state["session"] is not None and run_state["current"]:
                    run_state["session"].cancel(run_state["current"])
            except Exception:
                pass
            return
        if event_limit and event_count["n"] > event_limit and not overflow["hit"]:
            overflow["hit"] = True
            try:
                if run_state["session"] is not None and run_state["current"]:
                    run_state["session"].cancel(run_state["current"])
            except Exception:
                pass

    pooled = pool is not None and bool(getattr(pool, "enabled", False))
    if pooled:
        # Stable per-agent add-dir: a per-run directory would change the argv on
        # every run and defeat reuse. Result paths stay per-run under runtime/out.
        acp_out_dir = settings.out_dir / "acp" / agent.name
        acp_out_dir.mkdir(parents=True, exist_ok=True)
    else:
        acp_out_dir = out_dir
    argv = build_acp_argv(
        settings=settings,
        agent=agent,
        project=project,
        profile_dir=profile_dir,
        out_dir=acp_out_dir,
        extra_dirs=extra_dirs,
    )

    entry = None
    session: acp.AcpSession | None = None
    run_state = {"session": None, "current": None}
    stop = threading.Event()
    heartbeat = threading.Thread(
        target=_heartbeat_loop, args=(settings, run_id, message["id"], stop), daemon=True
    )
    heartbeat.start()

    usage: dict = {}
    error: str | None = None
    exit_code: int | None = None
    timed_out = False
    broken = False
    current_session = session_id
    try:
        if pooled:
            entry = pool.acquire(
                agent.name,
                argv=argv,
                cwd=settings.home,
                env=env,
                log_path=settings.logs_dir / f"acp-{agent.name}.log",
                on_event=on_event,
                permission="allow",
            )
            session = entry.session
            run_state["session"] = session
            if hasattr(session, "reset_stderr_tail"):
                session.reset_stderr_tail()
            if on_start is not None and getattr(session, "proc", None) is not None:
                on_start(session.proc)
                _record_worker_pid(conn, run_id, session.proc.pid)
        else:
            session = acp.AcpSession(
                argv,
                cwd=cwd,
                env=env,
                log_path=log_path,
                on_event=on_event,
                permission="allow",
                mirror_limit_bytes=settings.run_log_mirror_kib * 1024,
            )
            session.start()
            run_state["session"] = session
            if on_start is not None and session.proc is not None:
                on_start(session.proc)
                _record_worker_pid(conn, run_id, session.proc.pid)
            session.initialize()

        try:
            current_session = session.load_session(session_id, cwd) if resume else session.new_session(cwd)
        except acp.AcpError as exc:
            on_event(
                {
                    "type": "session.warning",
                    "data": {"message": f"session load failed ({exc}); starting a fresh session"},
                }
            )
            current_session = session.new_session(cwd)
        conn.execute(
            "UPDATE messages SET session_id = ?, updated_at = ? WHERE id = ?",
            (current_session, db.iso(), message["id"]),
        )
        run_state["current"] = current_session
        if entry is not None:
            pool.bind(entry, run_id=run_id, session_id=current_session)

        def watch_restart() -> None:
            notified_now, _intent, notice = _observe_restart(
                conn,
                settings,
                message,
                run_id,
                session_id=current_session,
                result_path=result_path,
                out_dir=out_dir,
                fallback_text=text_tracker.summary(),
                deliver="steer",
            )
            if notice is not None:
                on_event(notice)

        box, steers, timed_out = _run_acp_turn(
            conn,
            session,
            current_session,
            prompt,
            timeout,
            run_id,
            on_event,
            watch=watch_restart,
        )
        if "error" in box:
            raise box["error"]
        responses = ([box["response"]] if box.get("response") is not None else []) + steers
        response = responses[-1] if responses else {}
        usage = _acp_usage(_sum_acp_usage(responses))
        stop_reason = str(response.get("stopReason") or "")
        if timed_out:
            error = f"timed out after {timeout}s"
        elif loop["hit"]:
            error = loop["error"]
            exit_code = 1
        elif overflow["hit"]:
            error = f"event cap exceeded ({event_count['n']} events, limit {event_limit})"
            exit_code = 1
        elif turn_budget_state["hit"]:
            error = f"turn budget reached ({turn_budget.count} turns, limit {turn_budget.limit})"
            exit_code = 1
        elif task_budget_state["hit"]:
            detail = task_budget_state["detail"] or {}
            error = (
                f"task budget reached ({detail.get('spent', 0)} tokens, "
                f"limit {detail.get('limit', 0)})"
            )
            exit_code = 1
        elif stop_reason and stop_reason not in _ACP_STOP_REASONS:
            error = f"acp stopReason={stop_reason}"
        exit_code = 0 if not (
            overflow["hit"] or loop["hit"] or turn_budget_state["hit"]
            or task_budget_state["hit"]
        ) else 1
    except acp.AcpTimeout as exc:
        timed_out = True
        error = str(exc)
        if session is not None:
            session.cancel(current_session)
    except acp.AcpError as exc:
        error = str(exc)
        exit_code = 1
        broken = True
    except Exception as exc:  # pragma: no cover - defensive
        error = f"{type(exc).__name__}: {exc}"
        exit_code = 1
        broken = True
    finally:
        stop.set()
        heartbeat.join(timeout=5)
        active["open"] = False
        if entry is not None:
            alive = getattr(session, "is_alive", None) if session is not None else None
            try:
                if callable(alive) and not alive():
                    broken = True
            except Exception:
                broken = True
            if turn_budget_state["hit"]:
                broken = True
            pool.release(entry, broken=broken)
        elif session is not None:
            session.close()

    _drop_pending_steers(conn, run_id)
    last_text = text_tracker.whole()
    if last_text:
        sink.push({"type": "assistant.message", "data": {"content": last_text[-8000:]}})
    if not result_seen["v"]:
        sink.push(
            {
                "type": "result",
                "timestamp": db.iso(),
                "exitCode": exit_code,
                "synthetic": True,
            }
        )
    sink.close()

    turn_budget_detail = None
    if turn_budget_state["hit"]:
        turn_budget_detail = turn_budget_state["detail"] or turn_budget.detail()
        _record_turn_budget_stop(conn, run_id, message, turn_budget_detail)

    return ExecResult(
        exit_code=exit_code,
        last_text=last_text,
        usage=usage,
        timed_out=timed_out,
        error=error,
        context=budget.stats(),
        stop_cause=stop_policy.classify_exit(
            exit_code,
            timed_out=timed_out,
            loop_guard=bool(loop["hit"] or overflow["hit"]),
            turn_budget=turn_budget_state["hit"],
            task_budget=task_budget_state["hit"],
            log_text=session.stderr_text() if session is not None else "",
        ),
        loop_guard=loop["guard"],
        turns=turn_budget.count if turn_budget.enabled else None,
        turn_budget=turn_budget_detail,
        subagent_turns=(
            turn_budget.subagent_turns if turn_budget.enabled and turn_budget.subagent_turns else None
        ),
        subagent_turns_by_agent=(
            dict(turn_budget.subagent_turns_by_agent)
            if turn_budget.enabled and turn_budget.subagent_turns_by_agent
            else None
        ),
        task_budget=task_budget_state["detail"] if task_budget_state["hit"] else None,
        skill=skill_loads.summary(),
    )


def _apply_stop_loss(
    settings: Settings,
    run_id: str,
    tokens: dict,
    result: AgentResult,
    error: str | None,
) -> tuple[str | None, bool]:
    """Observe a finished run's fresh input; returns ``(error, stopped)``.

    Disabled configs skip observation entirely, so the unconfigured org writes
    nothing for any usage. A stop never drops an existing timeout/exit error or
    summary: it fills in whichever is missing and appends the stop reason.
    """
    config = stop_loss.config_for(settings)
    if not config.enabled:
        return error, False
    decision = stop_loss.StopLoss(
        config,
        run_id,
        log=stop_loss.file_logger(
            Path(settings.out_dir) / run_id / stop_loss.ADVISORY_FILE, run_id
        ),
    ).observe(tokens)
    if decision.action != stop_loss.STOP:
        return error, False
    result.status = "failed"
    result.summary = (
        f"{result.summary}; {decision.error}" if result.summary else decision.error
    )
    return (error or decision.error), True


def run_message(
    *,
    conn,
    settings: Settings,
    org: Org,
    message,
    mailbox=None,
    on_start=None,
    acp_pool=None,
) -> RunOutcome:
    """Run one claimed message while holding its lease through finalization."""
    stop = threading.Event()
    keeper: dict = {}

    def start_keeper(run_id: str, message_id: str) -> None:
        thread = threading.Thread(
            target=_lease_keeper_loop,
            args=(settings, run_id, message_id, stop),
            daemon=True,
        )
        keeper["thread"] = thread
        thread.start()

    try:
        return _run_message(
            conn=conn,
            settings=settings,
            org=org,
            message=message,
            mailbox=mailbox,
            on_start=on_start,
            acp_pool=acp_pool,
            on_run_started=start_keeper,
        )
    finally:
        try:
            pause.resolve_if_terminal(conn, message["id"])
        except Exception:
            pass
        stop.set()
        thread = keeper.get("thread")
        if thread is not None:
            thread.join(timeout=5)


def _run_message(
    *,
    conn,
    settings: Settings,
    org: Org,
    message,
    mailbox=None,
    on_start=None,
    acp_pool=None,
    on_run_started=None,
) -> RunOutcome:
    agent = org.agent(message["recipient"])
    refs = db.loads(message["refs_json"], {}) or {}
    # SI-239: an optional refs.result_schema declares the result fields this
    # task requires; absent or malformed keeps the status/summary-only guard.
    result_schema = result_guard.result_schema_from_refs(refs)
    requested_tier = refs.get("tier") if isinstance(refs, dict) else None
    if requested_tier:
        # A mixed role (pm) can ask for the strong tier on one merge/conflict
        # task without changing its configured read-only tier.
        agent, _override_reason = tiers.override(agent, requested_tier)
    project = org.project(message["project"])
    # SI-243: project hooks follow the message's own project tag, not the
    # inferred project used for checkout/ownership of an untagged message.
    message_project = project
    inferred_project = bool(
        isinstance(refs, dict) and refs.get("project_source") == "inferred"
    )
    if project is None:
        inferred_slug = project_scope.infer_project(
            org, message["subject"], message["body"], refs
        )
        if inferred_slug:
            project = org.project(inferred_slug)
            inferred_project = project is not None
    if project is not None and inferred_project:
        # An inferred tag is a hint, not a dispatch contract: never attach the
        # org repo itself to org-tooling mail, and never fail-fast a heuristic
        # tag on a missing checkout (the run falls back to the org root).
        if project_scope.is_org_repo(org, project) or (
            preflight_project_checkout(project, settings) is not None
        ):
            project = None
    profile_dir = agent.profile_dir(settings.home)

    run_id = db.new_id("run")
    _audit_tier_override(conn, agent, message["id"], requested_tier)
    run_trace = trace_store.RunTrace(settings.runtime_dir, run_id, message["id"])
    run_trace.record_run(
        model=effective_model(settings, agent),
        tier=agent.tier,
        extra=cli_trace_fields(cli_bin(settings, agent)),
    )
    _audit_tier_fallback(conn, agent, message["id"])
    hook_runner = _hook_runner(
        org.hooks,
        settings=settings,
        run_id=run_id,
        message=message,
        agent=agent,
        project=message_project,
        conn=conn,
        run_trace=run_trace,
        post_edit_lint=org.post_edit_lint,
        tool_post_context=org.tool_post_context,
        tool_fail_context=org.tool_fail_context,
    )
    out_dir = settings.out_dir / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    result_path = out_dir / "result.json"
    result_gate = ResultEventGate()

    def emit_phase_event(event_type: str, data: dict) -> None:
        """Record a non-terminal status event while an attempt result is held."""
        if not result_gate.has_pending():
            return
        seq = db.next_event_seq(conn, run_id)
        event = {"type": event_type, "timestamp": db.iso(), "data": data}
        _flush_events(conn, run_id, [(seq, event)])

    def release_result_event() -> None:
        """Emit the single terminal ``result`` event once the outcome is final."""
        event = result_gate.take()
        if event is None:
            return
        seq = db.next_event_seq(conn, run_id)
        _flush_events(conn, run_id, [(seq, event)])
    usage_path = out_dir / "usage.json"
    # At the start of a run the outcome is not known yet: leave a parseable
    # checkpoint so even a hard kill cannot leave the directory empty.
    _checkpoint_result(result_path, cause="incomplete_run", summary="")
    _register_checkpoint(run_id, result_path)
    transcript_path = settings.transcripts_dir / f"{run_id}.jsonl"
    log_path = settings.logs_dir / f"{run_id}.log"

    requested_runner = refs.get("runner") if isinstance(refs, dict) else None
    codex_pilot = codex_runner.pilot_enabled(settings, agent)
    turn_execution = runner_router.select_turn_runner(
        requested_runner=requested_runner,
        agent_runner=agent.runner,
        codex_pilot=codex_pilot,
        home=settings.home,
        agent=agent.name,
        run_id=run_id,
    )
    runner_mode = turn_execution.mode

    # SI-114: resolve the exact executable before a worktree or prompt is built.
    # A missing launcher is a typed host-config failure, not a burned attempt
    # discovered only when the child spawn fails.
    try:
        if codex_pilot:
            codex_runner.resolve_codex_binary(settings)
            codex_runner.provider_config(settings)
        else:
            preflight_cli_binary(settings, agent)
    except (BinaryPreflightError, codex_runner.CodexUnavailable) as exc:
        return _fail_fast(
            conn,
            settings,
            message,
            agent,
            run_id,
            str(exc),
            transcript_path,
            mailbox,
            mode=runner_mode,
            hook_runner=hook_runner,
        )

    if untrusted.is_untrusted(refs):
        hit = untrusted.scan_message(message["subject"] or "", message["body"] or "")
        if hit is not None:
            # Deterministic park: do not hand a directive-bearing external body
            # to a model. Name the matched span for the human instead.
            return _park_untrusted(
                conn,
                settings,
                message,
                agent,
                run_id,
                hit,
                refs,
                transcript_path,
                mailbox,
                mode=runner_mode,
                hook_runner=hook_runner,
            )

    worktree_info = None
    try:
        worktree_info = worktree_store.ensure(settings, project, agent.name, message)
    except worktree_store.WorktreeError as exc:
        return _fail_fast(
            conn,
            settings,
            message,
            agent,
            run_id,
            f"worktree setup failed: {exc}",
            transcript_path,
            mailbox,
            mode=runner_mode,
            hook_runner=hook_runner,
        )
    stored_worktree = _message_worktree(conn, message, refs)
    if worktree_info is not None:
        cwd = worktree_info.path
    elif stored_worktree is not None:
        cwd = stored_worktree
    else:
        cwd = _working_dir(agent, project, settings)
    # Fail before agent spend when project-repo work has no usable checkout or
    # worktree: the agent would work elsewhere and verify would run in the org
    # root, producing a false failure.
    if project is not None and worktree_info is None and stored_worktree is None:
        checkout_error = preflight_project_checkout(project, settings)
        if checkout_error is not None:
            configured = project.workdir(settings.home)
            return _fail_fast(
                conn,
                settings,
                message,
                agent,
                run_id,
                checkout_error,
                transcript_path,
                mailbox,
                mode=runner_mode,
                hook_runner=hook_runner,
                retryable=True,
                audit_action="run.checkout_missing",
                audit_detail={
                    "project": project.slug,
                    "path": str(configured) if configured is not None else None,
                    "message_id": message["id"],
                },
            )
    cwd_fallback = _working_dir(agent, project, settings)
    cwd, workdir_recovery = ensure_run_workdir(cwd, cwd_fallback)
    if workdir_recovery is not None:
        db.audit(
            conn,
            "supervisor",
            "run.workdir_missing",
            run_id,
            {**workdir_recovery, "message_id": message["id"]},
        )
    repo_work = _repo_work(worktree_info, message, cwd)
    verify_policy = result_guard.verify_policy(org)
    verify_enforced = bool(verify_policy.get("enabled") and verify_policy.get("mode") == "enforce")

    # SI-096: per-project setup runs once per checkout before the agent starts.
    # No configured commands means no subprocess, no stamp and no trace line.
    if project_setup.commands_for(project):
        configured = project.workdir(settings.home) if project is not None else None
        if worktree_info is None and (configured is None or not configured.is_dir()):
            return _fail_fast(
                conn,
                settings,
                message,
                agent,
                run_id,
                f"project setup cannot run for {message['project']}:"
                f" checkout not found: {configured or '(no path configured)'}",
                transcript_path,
                mailbox,
                mode=runner_mode,
                hook_runner=hook_runner,
            )
        setup_result = project_setup.run_setup(settings, project, cwd)
        run_trace.record_setup(setup_result.as_dict())
        if setup_result.failed:
            return _fail_fast(
                conn,
                settings,
                message,
                agent,
                run_id,
                setup_result.error or f"project setup failed for {message['project']}",
                transcript_path,
                mailbox,
                mode=runner_mode,
                hook_runner=hook_runner,
            )

    try:
        # Resolved before the run starts so a bad AGENTS_LOCATION is a config
        # error, not a failed attempt that burns the message's retries.
        location.load(settings)
    except location.LocationError as exc:
        return _fail_fast(
            conn,
            settings,
            message,
            agent,
            run_id,
            f"invalid location configuration: {exc}",
            transcript_path,
            mailbox,
            mode=runner_mode,
            hook_runner=hook_runner,
        )

    resume_intent = restart_resume.get_intent(conn, message["id"])
    if (
        restart_resume.is_active(resume_intent)
        and resume_intent.get("session_id")
        and not message["session_id"]
    ):
        conn.execute(
            "UPDATE messages SET session_id = ?, updated_at = ? WHERE id = ?",
            (resume_intent["session_id"], db.iso(), message["id"]),
        )
        fresh_message = conn.execute(
            "SELECT * FROM messages WHERE id = ?", (message["id"],)
        ).fetchone()
        if fresh_message is not None:
            message = fresh_message
    session_id, resume, session_reset = plan_session(
        message, settings, conn=conn, cwd=cwd
    )
    if session_reset:
        db.audit(
            conn,
            "supervisor",
            "session.cwd_changed",
            run_id,
            {
                "session": message["session_id"],
                "cwd": str(cwd),
                "action": "fresh session",
            },
        )
    sandbox = resolve_sandbox(agent, project, settings)
    extra_dirs = resolve_extra_dirs(settings, org)
    # P1: linked shared skills are exposed to the CLI skill tool through a
    # run-visible overlay add-dir; profile skills keep precedence (added first).
    skills_overlay = skills_store.materialize_linked_skills(
        settings.home, agent.name, getattr(agent, "skills", None), settings.runtime_dir
    )
    if skills_overlay is not None and skills_overlay not in extra_dirs:
        extra_dirs.append(skills_overlay)
    try:
        tmp_dir = (Path(settings.runtime_dir) / "tmp").resolve()
        tmp_dir.mkdir(parents=True, exist_ok=True)
        if tmp_dir not in extra_dirs:
            extra_dirs.append(tmp_dir)
    except OSError:
        pass
    timeout = agent.timeout or settings.run_timeout

    if runner_mode == "job":
        argv = build_argv(
            settings=settings,
            agent=agent,
            project=project,
            message=message,
            profile_dir=profile_dir,
            out_dir=out_dir,
            session_id=session_id,
            resume=resume,
            sandbox=sandbox,
            extra_dirs=extra_dirs,
        )
    # Before the first agent turn: one message.start per run. Fired ahead of the
    # prompt build so an exit-0 hook's capped stdout can ride its tail (SI-101);
    # with that feature off the prompt bytes are unchanged and the hook still
    # fires exactly once per run.
    message_start_results = hook_runner.fire(
        "message.start",
        {
            "agent": agent.name,
            "project": message["project"],
            "mode": runner_mode,
            "session_id": session_id,
            "cwd": str(cwd),
            "run_id": run_id,
            "message_id": message["id"],
            "root_id": message["root_id"],
            "schedule_id": (refs or {}).get("schedule_id"),
            "credit_cap": _credit_limit(agent, project, settings),
            "lease_seconds": settings.lease_seconds,
        },
    )
    # SI-218: an exit-0 message.start hook decision {"decision": "block"}
    # stops the run before the prompt is built or a process is spawned.
    start_block = hooks_store.first_block(message_start_results)
    if start_block is not None:
        return _block_at_run_start(
            conn,
            settings,
            message,
            agent,
            run_id,
            start_block,
            transcript_path,
            mailbox,
            mode=runner_mode,
            hook_runner=hook_runner,
        )
    prompt_tail = ""
    context_meta: dict = {}
    if org.message_start_context is not None:
        prompt_tail, context_meta = hooks_store.message_start_context_tail(
            message_start_results, org.message_start_context
        )

    # SI-037: a fresh session has no native conversation to continue, so the
    # thread's stored turns are replayed and compacted before injection. A
    # resumed session already carries them and must not pay for a second copy.
    replayed = []
    if not resume and settings.replay_history:
        replayed = replay_store.history_for(
            conn,
            message["id"],
            exclude_run_id=run_id,
            max_events=settings.replay_max_events,
        )

    prompt_meta: dict = {}
    prompt_assembly_started = time.monotonic()
    prompt = build_prompt(
        agent=agent,
        project=project,
        message=message,
        org=org,
        home=settings.home,
        result_path=result_path,
        cwd=cwd,
        worktree=worktree_info,
        conn=conn,
        extra_dirs=extra_dirs,
        settings=settings,
        meta=prompt_meta,
        history=replayed,
        hook_runner=hook_runner,
        prompt_tail=prompt_tail,
        spill_dir=trace_store.runs_dir(settings.runtime_dir) / str(run_id),
    )
    turn_position = restart_resume.resume_turn_position(
        conn, message["id"], run_id=run_id, settings=settings
    )
    restart_block = restart_resume.prompt_block(
        conn, message["id"], position=turn_position
    )
    if restart_block:
        prompt = prompt + restart_block
        prompt_meta["restart_resume"] = True
    pending_restart = restart_mod.pending(settings)
    if pending_restart is not None:
        prompt = prompt + restart_resume.pending_prompt_notice(
            str(pending_restart.get("reason") or ""),
            restart_resume.checkpoint_path_for(out_dir),
            turn_position=turn_position,
        )
        prompt_meta["restart_queued"] = True
    prompt_meta.update(context_meta)
    prompt_meta["duration_ms"] = round((time.monotonic() - prompt_assembly_started) * 1000.0, 1)
    run_trace.record_prompt(prompt_meta)
    preloaded_skills = list(prompt_meta.get("skill_triggers") or [])
    for item in preloaded_skills:
        run_trace.record_skill_trigger(item)
    task_budget_guard = task_budget.TaskBudget(
        task_budget.limit_for(settings, org),
        task_budget.root_tokens(conn, message["root_id"] or message["id"]),
    )

    started_at = db.iso()
    conn.execute(
        """
        INSERT INTO runs(id, message_id, agent, project, mode, session_id, status, transcript_path, workdir, log_path, started_at, heartbeat_at)
        VALUES (?, ?, ?, ?, ?, ?, 'running', ?, ?, ?, ?, ?)
        """,
        (
            run_id,
            message["id"],
            agent.name,
            message["project"],
            runner_mode,
            session_id,
            str(transcript_path),
            str(cwd),
            str(log_path),
            started_at,
            started_at,
        ),
    )
    if worktree_info is not None:
        conn.execute(
            "UPDATE messages SET worktree = ?, branch = ?, updated_at = ? WHERE id = ?",
            (str(worktree_info.path), worktree_info.branch, db.iso(), message["id"]),
        )
    inbox.set_state(conn, message["id"], "running")
    # set_state clears the lease; restore it so a crashed worker is still reaped.
    inbox.renew(conn, message["id"], settings.lease_seconds)
    if on_run_started is not None:
        on_run_started(run_id, message["id"])
    conn.execute("UPDATE agents SET state = 'running', last_seen_at = ? WHERE name = ?", (db.iso(), agent.name))
    db.audit(
        conn,
        "supervisor",
        "run.started",
        run_id,
        {"message": message["id"], "agent": agent.name, "session": session_id, "sandbox": sandbox, "cwd": str(cwd)},
    )
    if restart_resume.is_active(restart_resume.get_intent(conn, message["id"])):
        restart_resume.mark_resumed(
            conn,
            message_id=message["id"],
            run_id=run_id,
            session_id=session_id,
            resumed=resume,
        )

    env = run_env(settings, agent, profile_dir, project=project)
    env["AGENTS_RUN_ID"] = run_id
    env["AGENTS_MESSAGE_ID"] = message["id"]
    if worktree_info is not None:
        env["AGENTS_WORKTREE"] = str(worktree_info.path)
        env["AGENTS_BRANCH"] = worktree_info.branch
    # Job-mode notices ride the repo-owned CLI plugin hook when enabled; the
    # ACP path already steers through the DB and needs no notice directory.
    notice_dir = None
    if (
        runner_mode == "job"
        and not codex_pilot
        and stop_policy.in_band_notices(settings)
        and cli_notices.plugin_dir(settings).is_dir()
    ):
        candidate = cli_notices.notices_dir(out_dir)
        try:
            candidate.mkdir(parents=True, exist_ok=True)
        except OSError:
            candidate = None
        notice_dir = candidate
    if notice_dir is not None:
        env["AGENTS_NOTICE_DIR"] = str(notice_dir)
    proctitle.apply(settings, env)

    handoff = {"done": False}
    session_persisted = {"done": False}
    child_proc = {"proc": None}

    def on_spawn(proc) -> None:
        # The session id only belongs to the message once a child actually
        # started. Persisting it before the spawn leaves a never-created id that
        # the retry would try to resume.
        child_proc["proc"] = proc
        if not session_persisted["done"]:
            session_persisted["done"] = True
            inbox.set_session(conn, message["id"], session_id)
        if on_start is not None:
            on_start(proc)

    def on_handoff(partial: AgentResult) -> bool:
        # Enqueue delegations the moment the agent writes them, so a lead that
        # dies mid-run does not strand the work it handed off. Return True only
        # when the handoff actually enqueued something, so an empty handoff does
        # not consume the one-shot and a later write is still picked up.
        if handoff["done"]:
            return True
        if not partial.next_actions:
            # An empty handoff is not a handoff: keep watching so the real one
            # later in the run is still applied.
            return False
        try:
            created = _handoff(conn, settings, org, agent, message, run_id, partial, mailbox)
        except Exception as exc:  # never let bookkeeping kill the run
            db.audit(conn, agent.name, "run.handoff_failed", message["id"], {"error": str(exc)})
            return False
        if not created:
            return False
        handoff["done"] = True
        return True

    def _execute_once(
        prompt_text: str,
        *,
        resume_flag: bool,
        result_file: Path,
        usage_file: Path,
        log_file: Path,
        transcript_file: Path,
        on_handoff_cb,
        attempt_timeout: int,
        exec_agent: AgentConfig | None = None,
    ) -> ExecResult:
        run_agent = exec_agent or agent
        attempt_env = env
        if exec_agent is not None:
            # A substituted agent (tier or model fallback) may carry a different
            # provider model, so rebuild the provider variables for it while
            # keeping the worktree vars this run already exported.
            attempt_env = run_env(settings, run_agent, profile_dir, project=project)
            attempt_env["AGENTS_RUN_ID"] = run_id
            attempt_env["AGENTS_MESSAGE_ID"] = message["id"]
            if worktree_info is not None:
                attempt_env["AGENTS_WORKTREE"] = str(worktree_info.path)
                attempt_env["AGENTS_BRANCH"] = worktree_info.branch
            if notice_dir is not None:
                attempt_env["AGENTS_NOTICE_DIR"] = str(notice_dir)
        if codex_pilot:
            return _execute_codex(
                conn=conn,
                settings=settings,
                agent=run_agent,
                message=message,
                prompt=prompt_text,
                cwd=cwd,
                env=attempt_env,
                out_dir=out_dir,
                log_path=log_file,
                transcript_path=transcript_file,
                usage_path=usage_file,
                run_id=run_id,
                session_id=session_id,
                resume=resume_flag,
                sandbox=sandbox,
                extra_dirs=extra_dirs,
                timeout=attempt_timeout,
                result_path=result_file,
                hook_runner=hook_runner,
                on_start=on_spawn if resume_flag == resume else None,
                org=org,
                result_gate=result_gate,
            )
        if runner_mode == "acp":
            return _execute_acp(
                conn=conn,
                settings=settings,
                agent=run_agent,
                project=project,
                message=message,
                prompt=prompt_text,
                cwd=cwd,
                env=attempt_env,
                profile_dir=profile_dir,
                out_dir=out_dir,
                log_path=log_file,
                transcript_path=transcript_file,
                run_id=run_id,
                session_id=session_id,
                resume=resume_flag,
                timeout=attempt_timeout,
                on_start=on_spawn if resume_flag == resume else None,
                pool=acp_pool,
                extra_dirs=extra_dirs,
                result_path=result_file,
                on_handoff=on_handoff_cb,
                hook_runner=hook_runner,
                budget=context_budget.budget_for(
                    settings,
                    run_agent,
                    getattr(org, "limits", None),
                    spill_dir=trace_store.runs_dir(settings.runtime_dir) / str(run_id),
                ),
                wip_limits=getattr(org, "limits", None),
                org=org,
                task_budget_guard=task_budget_guard,
                preloaded_skills=preloaded_skills,
                result_gate=result_gate,
            )
        attempt_argv = argv
        if exec_agent is not None or resume_flag != resume:
            attempt_argv = build_argv(
                settings=settings,
                agent=run_agent,
                project=project,
                message=message,
                profile_dir=profile_dir,
                out_dir=out_dir,
                session_id=session_id,
                resume=resume_flag,
                sandbox=sandbox,
                extra_dirs=extra_dirs,
            )
        start_cb = on_spawn if resume_flag == resume else None
        result = _execute_job(
            conn=conn,
            settings=settings,
            argv=attempt_argv,
            prompt=prompt_text,
            cwd=cwd,
            env=attempt_env,
            log_path=log_file,
            transcript_path=transcript_file,
            usage_path=usage_file,
            run_id=run_id,
            message=message,
            timeout=attempt_timeout,
            on_start=start_cb,
            result_path=result_file,
            on_handoff=on_handoff_cb,
            budget=context_budget.budget_for(
                settings,
                run_agent,
                getattr(org, "limits", None),
                spill_dir=trace_store.runs_dir(settings.runtime_dir) / str(run_id),
            ),
            agent=run_agent,
            hook_runner=hook_runner,
            wip_limits=getattr(org, "limits", None),
            org=org,
            task_budget_guard=task_budget_guard,
            preloaded_skills=preloaded_skills,
            notice_dir=notice_dir,
            result_gate=result_gate,
        )
        if runner_router.fresh_after_missing_session(
            resume=resume_flag,
            missing_session=_missing_session(result),
            home=settings.home,
            agent=agent.name,
            run_id=run_id,
        ):
            # The stored session is gone at the provider. Recreate it under the
            # same id instead of failing the message's attempt.
            db.audit(
                conn,
                "supervisor",
                "session.resume_missing",
                run_id,
                {"session": session_id, "action": "fresh --session-id"},
            )
            fresh_argv = build_argv(
                settings=settings,
                agent=run_agent,
                project=project,
                message=message,
                profile_dir=profile_dir,
                out_dir=out_dir,
                session_id=session_id,
                resume=False,
                sandbox=sandbox,
                extra_dirs=extra_dirs,
            )
            result = _execute_job(
                conn=conn,
                settings=settings,
                argv=fresh_argv,
                prompt=prompt_text,
                cwd=cwd,
                env=attempt_env,
                log_path=log_file,
                transcript_path=transcript_file,
                usage_path=usage_file,
                run_id=run_id,
                message=message,
                timeout=attempt_timeout,
                on_start=start_cb,
                result_path=result_file,
                on_handoff=on_handoff_cb,
                budget=context_budget.budget_for(
                    settings,
                    run_agent,
                    getattr(org, "limits", None),
                    spill_dir=trace_store.runs_dir(settings.runtime_dir) / str(run_id),
                ),
                agent=run_agent,
                hook_runner=hook_runner,
                wip_limits=getattr(org, "limits", None),
                org=org,
                task_budget_guard=task_budget_guard,
                preloaded_skills=preloaded_skills,
                notice_dir=notice_dir,
                result_gate=result_gate,
            )
        return result

    pause_watch_used = {"started": False}

    def execute(prompt_text: str, **kwargs) -> ExecResult:
        if pause_watch_used["started"]:
            # Only the main turn is interrupted by pause; repair/verify/feedback
            # turns are short and finish normally if a pause arrives during them.
            return _execute_once(prompt_text, **kwargs)
        pause_watch_used["started"] = True
        pause_stop = threading.Event()
        pause_thread = threading.Thread(
            target=_pause_watch_loop,
            args=(
                settings,
                run_id,
                message["id"],
                child_proc,
                pause_stop,
                PAUSE_KILL_GRACE_SECONDS,
            ),
            daemon=True,
            name=f"pause-watch-{run_id}",
        )
        pause_thread.start()
        try:
            return _execute_once(prompt_text, **kwargs)
        finally:
            pause_stop.set()
            pause_thread.join(timeout=1.0)

    execution = execute(
        prompt,
        resume_flag=resume,
        result_file=result_path,
        usage_file=usage_path,
        log_file=log_path,
        transcript_file=transcript_path,
        on_handoff_cb=on_handoff,
        attempt_timeout=timeout,
    )

    parked = _suspend_for_pause(
        conn,
        settings,
        message,
        agent,
        run_id,
        execution,
        result_path=result_path,
        out_dir=out_dir,
        transcript_path=transcript_path,
        hook_runner=hook_runner,
        release_result=release_result_event,
    )
    if parked is not None:
        _unregister_checkpoint(run_id)
        return parked

    suspended = _suspend_for_restart(
        conn,
        settings,
        message,
        agent,
        run_id,
        execution,
        result_path=result_path,
        out_dir=out_dir,
        transcript_path=transcript_path,
        hook_runner=hook_runner,
        release_result=release_result_event,
    )
    if suspended is not None:
        _unregister_checkpoint(run_id)
        return suspended

    _unregister_checkpoint(run_id)
    exit_code = execution.exit_code
    last_text = execution.last_text
    usage = execution.usage
    execution_error = execution.error
    error = execution_error
    timed_out = execution.timed_out

    if execution.spawn_failed:
        _finish_run(conn, settings, run_id, "failed", None, None, None, error, agent)
        hook_runner.fire(
            "run.end",
            {"agent": agent.name, "status": "failed", "exit_code": None, "error": error},
        )
        inbox.fail(conn, message, error or "spawn failed", mailbox=mailbox)
        return RunOutcome(
            run_id,
            "failed",
            "failed",
            AgentResult(status="failed", summary=error or "spawn failed"),
            None,
            error,
            transcript_path,
        )

    # ---- recover and guard the structured result -------------------------
    def read_result() -> tuple[AgentResult | None, list[str]]:
        """Parse and shape-check result.json; None plus errors when unusable."""
        try:
            text = result_path.read_text(encoding="utf-8")
        except OSError as exc:
            return None, [f"cannot parse result.json: {exc}"]
        validation = runner_router.validate_result(
            text,
            result_schema=result_schema or {},
            repo_work=repo_work,
            verify_enforced=verify_enforced,
            message_type=message["type"],
            home=settings.home,
            agent=agent.name,
            run_id=run_id,
        )
        return validation.result, list(validation.errors)

    def has_agent_result() -> bool:
        """True when result.json may hold an agent result (not our checkpoint).

        An unparseable file counts: the guard must still repair it.
        """
        data = _read_result_json(result_path)
        if data is None:
            return result_path.is_file()
        return not result_is_checkpoint(data)

    initial_errors: list[str] | None = None
    if has_agent_result():
        _, initial_errors = read_result()
    if result_schema:
        db.audit(
            conn,
            "supervisor",
            "run.result_schema",
            run_id,
            {
                "fields": sorted(result_schema),
                "action": "validate",
                "initial_errors": bool(initial_errors),
            },
        )
        run_trace.record_result_schema(
            {
                "fields": sorted(result_schema),
                "initial_errors": initial_errors or [],
                "rejected": False,
            }
        )
    first_usage = usage
    fallback_reason: str | None = None
    fallback_usage: dict = {}
    failed_model = effective_model(settings, agent)
    thinking_400 = last_attempt_thinking_400(conn, message["id"])
    retry_resume = resume_after_failure(execution, settings, thinking_400=thinking_400)

    def run_retry():
        # Item 4: continue the failed cheap session so the retry does not
        # re-pay the full fresh prefix. Fresh stays the fallback whenever the
        # session itself is unusable, including one the provider just rejected
        # for missing thinking blocks: its 400 is visible only in the run's
        # events, so ``retry_resume`` needs ``thinking_400``. Audit the
        # decision only here, where a retry actually runs.
        detail: dict = {"action": "resume" if retry_resume else "fresh"}
        if thinking_400:
            detail["reason"] = THINKING_400_CAUSE
        db.audit(conn, "supervisor", "run.retry_resume", run_id, detail)
        return execute(
            prompt,
            resume_flag=retry_resume,
            result_file=result_path,
            usage_file=out_dir / "usage-fallback.json",
            log_file=settings.logs_dir / f"{run_id}-fallback.log",
            transcript_file=settings.transcripts_dir / f"{run_id}-fallback.jsonl",
            on_handoff_cb=on_handoff,
            attempt_timeout=timeout,
            exec_agent=_tier_agent(agent, tiers.DEFAULT_TIER),
        )

    fallback_reason, fallback_execution = _run_tier_fallback(
        agent,
        execution,
        initial_errors,
        run_retry,
        result_path=result_path,
    )
    # Transcript of the attempt whose text ``last_text`` came from, so a
    # recovered result can be checked for a mid-turn cut.
    transcript_used = transcript_path
    if fallback_execution is not None:
        fallback_usage = fallback_execution.usage or {}
        execution = fallback_execution
        exit_code = fallback_execution.exit_code
        last_text = fallback_execution.last_text
        usage = fallback_execution.usage
        execution_error = fallback_execution.error
        error = execution_error
        timed_out = fallback_execution.timed_out
        transcript_used = settings.transcripts_dir / f"{run_id}-fallback.jsonl"

    # ---- SI-194: opt-in provider fallback model chain -------------------
    # Only a failed primary attempt whose stored provider failure is an
    # overload/server error switches; each configured fallback model is tried
    # once, and a successful primary never reaches this block.
    model_fallback_records: list[dict] = []
    model_fallback_usage: list[dict] = []
    model_fallback_failed = False
    model_fallback_primary = failed_model or "default"
    model_fallback_chain = fallback_chain(org, agent)
    model_fallback_tried = [model_fallback_primary]
    if model_fallback_chain and not execution.spawn_failed and not timed_out:
        failure_text = _execution_failure_text(
            conn, run_id, execution, result_path, log_path
        )
        previous_model = model_fallback_primary
        previous_usage = usage
        while failure_text and is_provider_fallback_error(failure_text):
            model = next(
                (item for item in model_fallback_chain if item not in model_fallback_tried),
                None,
            )
            if model is None:
                break
            model_fallback_tried.append(model)
            attempt_number = len(model_fallback_records) + 1
            try:
                result_path.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                pass
            event_watermark = _last_event_id(conn, run_id)
            fb_usage_path = out_dir / f"usage-model-fallback-{attempt_number}.json"
            fb_log_path = settings.logs_dir / f"{run_id}-model-fallback-{attempt_number}.log"
            fb_transcript_path = (
                settings.transcripts_dir
                / f"{run_id}-model-fallback-{attempt_number}.jsonl"
            )
            fallback_started = time.monotonic()
            fb_execution = execute(
                prompt,
                resume_flag=False,
                result_file=result_path,
                usage_file=fb_usage_path,
                log_file=fb_log_path,
                transcript_file=fb_transcript_path,
                on_handoff_cb=on_handoff,
                attempt_timeout=timeout,
                exec_agent=_model_fallback_agent(agent, model),
            )
            duration_ms = round((time.monotonic() - fallback_started) * 1000)
            fallback_text = _execution_failure_text(
                conn,
                run_id,
                fb_execution,
                result_path,
                log_path=fb_log_path,
                event_after_id=event_watermark,
            )
            record = {
                "failed_model": previous_model,
                "model": model,
                "reason": PROVIDER_FALLBACK_REASON,
                "duration_ms": duration_ms,
                "run_id": run_id,
                "message_id": message["id"],
                "failed": bool(fallback_text),
            }
            db.audit(conn, agent.name, "run.model_fallback", message["id"], record)
            run_trace.record_model_fallback(record)
            model_fallback_records.append(record)
            if previous_usage:
                model_fallback_usage.append(previous_usage)
            execution = fb_execution
            exit_code = fb_execution.exit_code
            last_text = fb_execution.last_text
            usage = fb_execution.usage
            execution_error = fb_execution.error
            error = execution_error
            timed_out = fb_execution.timed_out
            transcript_path = fb_transcript_path
            transcript_used = fb_transcript_path
            log_path = fb_log_path
            usage_path = fb_usage_path
            previous_model = model
            previous_usage = usage
            failure_text = fallback_text
            if not failure_text:
                break

    repair_usage: dict = {}
    result_pre_usage: dict = {}
    truncation: str | None = None
    checkpoint_recovery: dict | None = None
    if has_agent_result():
        emit_phase_event(
            "run.validating", {"phase": "shape", "path": str(result_path)}
        )
        result, guard_errors = read_result()
        # One repair attempt, and only when the run itself succeeded: a
        # timeout, cap or non-zero exit already explains the outcome.
        if (
            guard_errors
            and not timed_out
            and not execution_error
            and exit_code in (0, None)
        ):
            db.audit(
                conn,
                "supervisor",
                "run.result_guard",
                run_id,
                {"errors": guard_errors, "action": "repair"},
            )
            emit_phase_event(
                "run.repairing",
                {
                    "action": "repair",
                    "errors": guard_errors,
                    "path": str(result_path),
                },
            )
            repair = execute(
                result_guard.repair_prompt(
                    guard_errors, result_path=str(result_path), agent=agent.name
                ),
                resume_flag=True,
                result_file=result_path,
                usage_file=out_dir / "usage-repair.json",
                log_file=settings.logs_dir / f"{run_id}-repair.log",
                transcript_file=settings.transcripts_dir / f"{run_id}-repair.jsonl",
                on_handoff_cb=None,
                attempt_timeout=min(timeout, RESULT_REPAIR_TIMEOUT),
            )
            repair_usage = repair.usage or {}
            result, guard_errors = read_result()
        if guard_errors:
            reason = "result.json rejected after 1 repair attempt: " + "; ".join(guard_errors)
            detail = {"errors": guard_errors, "attempts": 2, "path": str(result_path)}
            if result_schema:
                detail["result_schema"] = sorted(result_schema)
                run_trace.record_result_schema(
                    {
                        "fields": sorted(result_schema),
                        "rejected": True,
                        "errors": guard_errors,
                    }
                )
            db.audit(
                conn,
                "supervisor",
                "run.result_rejected",
                run_id,
                detail,
            )
            error = reason
            result = AgentResult(status="failed", summary=reason)
    else:
        checkpoint_data = _read_result_json(result_path)
        checkpoint_text = _checkpoint_summary_text(checkpoint_data)
        message_text = (last_text or "").strip()
        recovered_text = message_text or checkpoint_text
        recovery_source = (
            "recovered_message"
            if message_text
            else "checkpoint"
            if checkpoint_text
            else ""
        )
        # SI-204: only an unclean stop is failed; a clean exit keeps the
        # recovered progress summary as a done (or parsed) result.
        clean_stop = (
            not timed_out
            and not execution_error
            and exit_code in (0, None)
            and not execution.stop_cause
        )
        result = recovered_result(
            last_text, checkpoint_text=checkpoint_text, clean_stop=clean_stop
        )
        if recovered_text:
            checkpoint_recovery = {
                "recovered": recovered_text,
                "source": recovery_source,
                "clean_stop": clean_stop,
            }
            db.audit(
                conn,
                "supervisor",
                "checkpoint.recovered",
                run_id,
                {
                    "source": recovery_source,
                    "recovered": recovered_text,
                    "clean_stop": clean_stop,
                    "kind": "progress_summary",
                },
            )
        truncation = transcript_truncation(transcript_used)
        if checkpoint_data is not None:
            if recovery_source == "checkpoint":
                error = error or (
                    "run left only a supervisor checkpoint; recovered progress "
                    "summary from checkpoint"
                )
            else:
                error = error or "run left only a supervisor checkpoint; recovered from final message"
        else:
            error = error or "agent did not write result.json; recovered from final message"

    classification = runner_router.classify_outcome(
        status=result.status,
        summary=result.summary or "",
        error=error,
        timed_out=timed_out,
        execution_error=execution_error,
        exit_code=exit_code,
        timeout=timeout,
        error_tail=_tail(log_path, 500),
        missing_result=False,
        home=settings.home,
        agent=agent.name,
        run_id=run_id,
    )
    result.status = classification.status
    error = classification.error
    result.summary = classification.summary

    # A default-done with no usable content, or one recovered from a transcript
    # that stops mid-turn, is not a done: report the real failure class so the
    # deviation guard does not call it a D3 shape defect.
    missing_result = _classify_missing_result(
        result, conn, message["id"], run_id, out_dir, truncation=truncation
    )
    if missing_result:
        error = error or (
            f"incomplete_run (truncated-turn): {truncation}"
            if truncation
            else "incomplete_run (missing-result): no usable result from the final message"
        )

    if model_fallback_records and result.status == "failed":
        model_fallback_failed = True
        names = " -> ".join(
            [model_fallback_primary] + [item["model"] for item in model_fallback_records]
        )
        note = f"model fallback failed ({names})"
        if note not in (error or ""):
            error = f"{error} | {note}" if error else note
        if note not in (result.summary or ""):
            result.summary = f"{result.summary} [{note}]" if result.summary else note

    # ---- SI-200: pre-finalize result guardrail hook ---------------------
    # ``result.pre`` runs before result.json is finalized. An exit-0 hook
    # decision {"continue": true, "reason": "..."} triggers at most one bounded
    # continuation turn of the same run with the reason injected. A second
    # decision is ignored and still recorded in the trace and audit rows.
    result_pre_continues = 0
    eligible_for_continue = (
        not timed_out and not execution_error and exit_code in (0, None)
    )

    def _record_result_pre(decision: dict, *, acted: bool, ignored_reason: str = "") -> None:
        detail = {
            "action": "continue" if acted else "ignored",
            "hook": decision.get("hook"),
            "reason": decision.get("reason"),
            "continuation": result_pre_continues,
        }
        if decision.get("rule"):
            detail["rule"] = decision.get("rule")
        if ignored_reason:
            detail["ignored_reason"] = ignored_reason
        db.audit(conn, "supervisor", "run.result_pre", run_id, detail)
        run_trace.record_result_pre(
            {
                "continue": acted,
                "hook": decision.get("hook"),
                "reason": decision.get("reason"),
                "rule": decision.get("rule"),
                "continuation": result_pre_continues,
                "ignored_reason": ignored_reason,
            }
        )

    while True:
        pre_results = hook_runner.fire(
            "result.pre",
            {
                "agent": agent.name,
                "project": message["project"],
                "mode": runner_mode,
                "status": result.status,
                "summary": result.summary or "",
                "verify": result.verify,
                "result_path": str(result_path),
                "exit_code": exit_code,
                "repo_work": repo_work,
                "continuation": result_pre_continues,
            },
        )
        decisions = [
            decision
            for item in pre_results
            if (decision := hooks_store.parse_continue(item)) is not None
        ]
        if not decisions:
            break
        acted = False
        for decision in decisions:
            ignored_reason = ""
            if result_pre_continues >= 1:
                ignored_reason = "continuation cap reached (max 1 per run)"
            elif not eligible_for_continue:
                ignored_reason = "run state is not eligible for a continuation"
            if ignored_reason:
                _record_result_pre(
                    decision, acted=False, ignored_reason=ignored_reason
                )
                continue
            result_pre_continues += 1
            acted = True
            _record_result_pre(decision, acted=True)
            continuation = execute(
                result_guard.continue_prompt(
                    decision["reason"],
                    result_path=str(result_path),
                    agent=agent.name,
                ),
                resume_flag=True,
                result_file=result_path,
                usage_file=out_dir / "usage-result-pre.json",
                log_file=settings.logs_dir / f"{run_id}-result-pre.log",
                transcript_file=settings.transcripts_dir / f"{run_id}-result-pre.jsonl",
                on_handoff_cb=on_handoff,
                attempt_timeout=min(timeout, RESULT_REPAIR_TIMEOUT),
            )
            result_pre_usage = continuation.usage or {}
            result, guard_errors = read_result()
            if guard_errors:
                reason = (
                    "result.json rejected after 1 result.pre continuation: "
                    + "; ".join(guard_errors)
                )
                db.audit(
                    conn,
                    "supervisor",
                    "run.result_rejected",
                    run_id,
                    {"errors": guard_errors, "attempts": 2, "path": str(result_path)},
                )
                error = reason
                result = AgentResult(status="failed", summary=reason)
            elif missing_result:
                # The continuation wrote a usable result.json; the earlier
                # missing-result classification no longer describes the run.
                missing_result = None
                if error and error.startswith("incomplete_run"):
                    error = None
        if not acted:
            break

    # A recovered result (no result.json) cannot be repaired, but it still must
    # not close a repo-work done without a verify when the policy is enforced.
    if runner_router.verify_gate(
        status=result.status,
        repo_work=repo_work,
        verify_enforced=verify_enforced,
        verify=result.verify,
        home=settings.home,
        agent=agent.name,
        run_id=run_id,
    ):
        reason = result_guard.VERIFY_ERROR
        db.audit(
            conn,
            "supervisor",
            "run.result_rejected",
            run_id,
            {"errors": [reason], "attempts": 1, "path": str(result_path)},
        )
        result.status = "failed"
        result.summary = (
            f"{result.summary} {reason}".strip() if result.summary else reason
        )
        error = error or reason

    # ---- SI-127: run the agent-supplied verify before a repo-work done -----
    # The command runs in the run's worktree under bash when available (POSIX
    # sh fallback); its exit code is recorded in result.json and the audit row.
    # A non-zero exit is not a done result.
    # SI-187: a non-zero verify gets one feedback turn in the same session,
    # then runs once more. The final outcome carries attempts and
    # first_exit_code so result.json and the audit trail show the retry.
    # SI-157: the same outcome also goes into the run trace as one
    # ``verify.receipt`` line: exit code, duration and the first failing
    # line, so ``agentsctl show <msg>`` names them (and says ``none`` when
    # the run has no verify at all).
    verify_usage: dict = {}
    if (
        result.status == "done"
        and repo_work
        and verify_policy.get("enabled")
        and result.verify
    ):
        verify_command = result.verify
        verify_cwd, verify_cwd_error = _verify_cwd(
            result.verify_cwd,
            refs,
            cwd,
            private_worktree=_message_private_worktree(conn, message, refs, settings),
            org_root=settings.home,
            command=verify_command,
        )
        if verify_cwd_error:
            reason = verify_cwd_error
            result.status = "failed"
            result.summary = (
                f"{result.summary} {reason}".strip() if result.summary else reason
            )
            error = error or reason
        else:
            verify_outcome = acceptance.run(verify_command, verify_cwd)
            verify_outcome["attempts"] = 1
            verify_outcome["cwd"] = str(verify_cwd)
            db.audit(conn, agent.name, "run.verify", run_id, verify_outcome)
            if verify_outcome["exit_code"] != 0:
                # Exactly one feedback turn: the agent sees the command,
                # exit code and output tail, then verify runs once more.
                _record_verify_feedback_shadow(
                    org,
                    settings,
                    agent,
                    message,
                    current_model=effective_model(settings, agent),
                )
                feedback = execute(
                    acceptance.verify_feedback_prompt(verify_command, verify_outcome),
                    resume_flag=True,
                    result_file=result_path,
                    usage_file=out_dir / "usage-verify.json",
                    log_file=settings.logs_dir / f"{run_id}-verify.log",
                    transcript_file=settings.transcripts_dir / f"{run_id}-verify.jsonl",
                    on_handoff_cb=on_handoff,
                    attempt_timeout=timeout,
                )
                verify_usage = feedback.usage or {}
                first_exit_code = verify_outcome["exit_code"]
                if has_agent_result():
                    updated, _ = read_result()
                    if updated is not None:
                        result = updated
                verify_command = result.verify or verify_command
                verify_outcome = acceptance.run(verify_command, verify_cwd)
                verify_outcome["attempts"] = 2
                verify_outcome["first_exit_code"] = first_exit_code
                verify_outcome["cwd"] = str(verify_cwd)
                db.audit(conn, agent.name, "run.verify", run_id, verify_outcome)
            result.verify_result = acceptance.record(verify_outcome)
            run_trace.record_verify(
                {
                    "command": verify_command,
                    "cwd": str(verify_cwd),
                    "exit_code": verify_outcome["exit_code"],
                    "duration_ms": verify_outcome.get("duration_ms"),
                    "output_tail": verify_outcome.get("output_tail"),
                }
            )
            verify_status = runner_router.verify_outcome_status(
                status=result.status,
                exit_code=verify_outcome["exit_code"],
                home=settings.home,
                agent=agent.name,
                run_id=run_id,
            )
            if verify_status == "failed" and result.status != "failed":
                # SI-203: a failing verify always ends the run failed, even if
                # the feedback turn rewrote result.json to another status.
                reason = runner_router.verify_failure_reason(
                    exit_code=verify_outcome["exit_code"],
                    command=verify_command,
                )
                result.status = "failed"
                result.summary = (
                    f"{result.summary} {reason}".strip() if result.summary else reason
                )
                error = error or reason

    # ---- SI-084: executed acceptance before a done result is accepted ------
    acceptance_usage: dict = {}
    acceptance_command = acceptance.command_from(refs)
    if acceptance_command and result.status == "done":
        outcome = acceptance.run(acceptance_command, cwd)
        db.audit(conn, agent.name, "run.acceptance", run_id, {**outcome, "attempts": 1})
        if outcome["exit_code"] != 0:
            # Exactly one feedback turn: the agent sees the command, exit code
            # and output tail, then the command runs once more.
            feedback = execute(
                acceptance.feedback_prompt(acceptance_command, outcome),
                resume_flag=True,
                result_file=result_path,
                usage_file=out_dir / "usage-acceptance.json",
                log_file=settings.logs_dir / f"{run_id}-acceptance.log",
                transcript_file=settings.transcripts_dir / f"{run_id}-acceptance.jsonl",
                on_handoff_cb=on_handoff,
                attempt_timeout=timeout,
            )
            acceptance_usage = feedback.usage or {}
            if has_agent_result():
                updated, _ = read_result()
                if updated is not None:
                    result = updated
            first_exit_code = outcome["exit_code"]
            outcome = acceptance.run(acceptance_command, cwd)
            outcome["attempts"] = 2
            outcome["first_exit_code"] = first_exit_code
            db.audit(conn, agent.name, "run.acceptance", run_id, outcome)
            if result.status == "done" and outcome["exit_code"] != 0:
                reason = (
                    f"acceptance command failed (exit {outcome['exit_code']}): "
                    f"{acceptance_command}"
                )
                result.status = "failed"
                result.summary = f"{result.summary} {reason}".strip() if result.summary else reason
                error = error or reason
        result.acceptance = acceptance.record(outcome)

    # A failed run keeps its last activity even when the final message was
    # empty: stop_cause alone does not explain what the run was doing. The
    # structured record lands in result.json and runs.result_json, and the
    # generic no-recoverable-summary text names it for human readers.
    annotate_failed_result(result, transcript_used)

    # SI-071: a failed run names the grace/signal death in its result.json, so
    # no failure is left as a bare exit 128+N. Normal exits carry no cause.
    stop_cause = runner_router.classify_stop(
        status=result.status,
        execution_stop_cause=execution.stop_cause,
        exit_code=exit_code,
        timed_out=timed_out,
        log_tail=_tail(log_path, 4000),
        missing_result=bool(missing_result),
        home=settings.home,
        agent=agent.name,
        run_id=run_id,
    )

    # SI-070: the final write happens last, after capping and stop-loss, so
    # result.json reflects exactly the status/summary that _finish_run stores.
    final_tier = tiers.DEFAULT_TIER if fallback_reason else agent.tier
    tokens = _summarise_usage(usage, tier=final_tier)
    if fallback_reason:
        _merge_usage(tokens, _summarise_usage(first_usage, tier=tiers.CHEAP_TIER))
    for replaced_usage in model_fallback_usage:
        _merge_usage(tokens, _summarise_usage(replaced_usage, tier=final_tier))
    if model_fallback_records:
        tokens["model_fallback"] = {
            "from": model_fallback_records[0]["failed_model"],
            "to": model_fallback_records[-1]["model"],
            "models": [item["model"] for item in model_fallback_records],
            "reason": model_fallback_records[0]["reason"],
            "attempts": len(model_fallback_records),
            "failed": model_fallback_failed,
        }
    if repair_usage:
        _merge_usage(tokens, _summarise_usage(repair_usage, tier=final_tier))
    if result_pre_usage:
        _merge_usage(tokens, _summarise_usage(result_pre_usage, tier=final_tier))
    if verify_usage:
        _merge_usage(tokens, _summarise_usage(verify_usage, tier=final_tier))
    if acceptance_usage:
        _merge_usage(tokens, _summarise_usage(acceptance_usage, tier=final_tier))
    if runner_mode == "job":
        tokens = _usage_delta(conn, settings, run_id, started_at, usage, tokens)
    if execution.context:
        tokens["context"] = execution.context
    if execution.turns is not None:
        tokens["turns"] = execution.turns
    if execution.subagent_turns:
        tokens["subagent_turns"] = execution.subagent_turns
        if execution.subagent_turns_by_agent:
            tokens["subagent_turns_by_agent"] = execution.subagent_turns_by_agent
    # SI-060 phase 2 stop-loss. Disabled (the unconfigured org) skips
    # observation entirely; an explicit enforce:false only writes advice.
    error, stop_loss_stopped = _apply_stop_loss(settings, run_id, tokens, result, error)
    if prompt_meta:
        prompt_meta = dict(prompt_meta)
        if execution.skill is not None:
            prompt_meta["skill_bytes"] = int(execution.skill.get("bytes", 0) or 0)
            prompt_meta["skill_loads"] = int(execution.skill.get("loads", 0) or 0)
            prompt_meta["skill_body_cap"] = int(execution.skill.get("cap", 0) or 0)
            prompt_meta["skill_body_warnings"] = int(
                execution.skill.get("warnings", 0) or 0
            )
        prompt_meta["segments"] = metrics_shared.prompt_segments(
            prompt,
            meta=prompt_meta,
            cache_read_tokens=int(tokens.get("cacheReadTokens", 0) or 0),
            fresh_tokens=metrics_shared.run_fresh_tokens(tokens),
            tool_result_bytes=int((tokens.get("context") or {}).get("kept_bytes", 0) or 0),
            basis=metrics_shared.cost_basis(started_at),
        )
        tokens["prompt"] = prompt_meta
        # SI-150: a repo task that was offered an index but read no body gets
        # one advisory warning; a run with no skills dir has index_items=0.
        if (
            repo_work
            and int(prompt_meta.get("skills_index_items", 0) or 0) > 0
            and int(prompt_meta.get("skill_loads", 0) or 0) == 0
        ):
            _emit_skill_adoption_warning(
                conn,
                run_id,
                agent=agent,
                index_items=int(prompt_meta.get("skills_index_items", 0) or 0),
            )
    credits = tokens.get("totalNanoAiu")

    # SI-087: warn-only artifact lint. Never rejects and never repairs: the
    # declared status is untouched, and a result.json without artifacts
    # records nothing at all, so plain runs behave byte-identically.
    lint_data = _read_result_json(result_path)
    if isinstance(lint_data, dict) and not result_guard.validate_result(lint_data):
        lint_reasons = result_guard.lint_artifacts(
            lint_data,
            roots=[cwd, settings.home, out_dir, profile_dir, *(extra_dirs or [])],
            base=cwd,
        )
        lint_reasons.extend(
            f"result_lint: {reason}"
            for reason in result_guard.shape_warnings(lint_data)
        )
        lint_reasons.extend(
            result_guard.verify_advisories(
                lint_data, repo_work=repo_work, policy=verify_policy
            )
        )
        # A merge into a project's deploy branch without a deploy ask cannot
        # close clean: the reason is recorded and the tick is turned into the
        # needs_input ask the rule requires, so the human still gets it.
        deploy_reasons, deploy_misses = _deploy_lint(conn, org, lint_data)
        lint_reasons.extend(deploy_reasons)
        if deploy_misses:
            result.status = "needs_input"
            for miss in deploy_misses:
                question = result_guard.deploy_ask_question(miss)
                if question not in result.questions:
                    result.questions.append(question)
        if lint_reasons:
            db.audit(
                conn,
                "supervisor",
                "run.result_lint",
                run_id,
                {
                    "reasons": lint_reasons,
                    "action": "ask" if deploy_reasons else "warn",
                },
            )
            result.summary = "; ".join(
                part for part in ((result.summary or "").strip(), *lint_reasons) if part
            )

    # Cap before the result is stored, journaled or enqueued: the gate of
    # record reads result.json and the enqueued bodies, so both must be bounded.
    # SI-070: normal exit overwrites the checkpoint with the real outcome, and
    # it does so after stop-loss may have flipped status/summary, so a completed
    # run never leaves the incomplete shape behind and result.json never
    # disagrees with the stored run result.
    _cap_handoff(conn, message, run_id, result, out_dir=out_dir)
    _write_final_result(
        result_path,
        result,
        stop_cause,
        loop_guard=execution.loop_guard,
        cause="missing-result" if missing_result else None,
        turns=execution.turns,
        task_budget=execution.task_budget,
        checkpoint_recovery=checkpoint_recovery,
    )

    if fallback_reason:
        fallback_models = list((fallback_usage.get("modelMetrics") or {}).keys()) if isinstance(fallback_usage, dict) else []
        _record_tier_fallback(
            conn,
            agent,
            message["id"],
            tokens,
            reason=fallback_reason,
            failed_model=failed_model,
            model=fallback_models[0] if fallback_models else agent.model,
        )
        if agent.name == "clerk":
            _escalate_cheap_failure(
                conn,
                org,
                agent,
                message,
                reason=fallback_reason,
                outcome=result.status,
                mailbox=mailbox,
            )

    # The shape check and every later validation gate have passed: emit the
    # one terminal result event now, so a live viewer never sees done/exit
    # before validation (and a shape-check repair is not a second completion).
    release_result_event()
    run_status = "failed" if result.status == "failed" else "completed"
    _finish_run(
        conn,
        settings,
        run_id,
        run_status,
        exit_code,
        credits,
        tokens,
        error,
        agent,
        result,
        stop_cause=stop_cause,
        loop_guard=execution.loop_guard,
    )
    # After the result is written and the run row closed: one run.end per run.
    hook_runner.fire(
        "run.end",
        {
            "agent": agent.name,
            "status": result.status,
            "run_status": run_status,
            "exit_code": exit_code,
            "error": error,
            "summary": result.summary or "",
        },
    )

    current = conn.execute("SELECT state FROM messages WHERE id = ?", (message["id"],)).fetchone()
    current_state = current["state"] if current is not None else None
    state_plan = runner_router.claim_enqueue(
        result_status=result.status,
        message_type=message["type"],
        current_state=current_state,
        error=error,
        has_answer=bool(result.answer),
        home=settings.home,
        agent=agent.name,
        run_id=run_id,
    )
    message_state = state_plan.message_state
    finished_elsewhere = state_plan.finished_elsewhere
    error = state_plan.error

    retry_plan = runner_router.plan_retry(
        message_state=message_state,
        finished_elsewhere=finished_elsewhere,
        stop_cause=stop_cause,
        sigterm_resume_enabled=sigterm_resume_enabled(settings),
        error=error,
        summary=result.summary or "",
        last_attempt_thinking_400=last_attempt_thinking_400(conn, message["id"]),
        resume=resume,
        session_in_use_attempts=session_in_use_recovery_attempts(conn, message["id"]),
        last_attempt_session_in_use=last_attempt_session_in_use(
            conn, message["id"], error
        ),
        timed_out=timed_out,
        is_replay_error=is_replay_error(f"{error or ''} {result.summary}"),
        exit_code=exit_code,
        thinking_cause=THINKING_400_CAUSE,
        session_in_use_cause=SESSION_IN_USE_CAUSE,
        home=settings.home,
        agent=agent.name,
        run_id=run_id,
    )
    sigterm_resume = retry_plan.sigterm_resume
    reset_session = retry_plan.reset_session
    thinking_recovery = retry_plan.thinking_recovery
    session_in_use_recovery = retry_plan.session_in_use_recovery
    reset_reason = retry_plan.reset_reason
    reset_detail = None
    if retry_plan.rule == "thinking_400":
        reset_detail = thinking_400_reset_detail(conn, message["id"], error)
    elif retry_plan.rule == "session_in_use":
        reset_detail = {
            "reason": SESSION_IN_USE_CAUSE,
            "message_id": message["id"],
            "run_id": run_id,
            "session": message["session_id"],
            "action": "fresh",
        }
    error = retry_plan.error
    if reset_session:
        conn.execute("UPDATE messages SET session_id = NULL WHERE id = ?", (message["id"],))
        db.audit(
            conn,
            "supervisor",
            "session.reset",
            message["id"],
            reset_detail or {"reason": reset_reason},
        )
        if session_in_use_recovery:
            db.audit(
                conn,
                "supervisor",
                SESSION_IN_USE_ACTION,
                run_id,
                reset_detail,
            )

    if state_plan.apply == "fail":
        fresh = conn.execute("SELECT * FROM messages WHERE id = ?", (message["id"],)).fetchone()
        # The provider 400 gets one recovery attempt per message: a fresh
        # session (the replay is what it rejects) is already built by the reset
        # above. A second identical rejection dead-letters instead of looping,
        # even if the envelope allows more attempts.
        recovery_spent = thinking_recovery and thinking_recovery_attempts(
            conn, message["id"]
        ) >= 1
        current_row = fresh if fresh is not None else message
        if stop_loss_stopped or recovery_spent:
            # The guard must bound spend: a run killed for crossing its budget
            # is not retried into the same spend.
            attempt_limit = 1
        elif session_in_use_recovery:
            # The fresh-session recovery is already bounded to one per message
            # by the audit counter. Give that recovery its requeue even when
            # the message arrived at max_attempts (the incident shape: a crash
            # requeue consumed the last attempt, then the live session collided).
            attempt_limit = max(
                int(current_row["max_attempts"] or 1),
                int(current_row["attempts"] or 0) + 1,
            )
        else:
            attempt_limit = None
        message_state = inbox.fail(
            conn,
            current_row,
            error or result.summary or "run failed",
            mailbox=mailbox,
            max_attempts=attempt_limit,
            backoff_seconds=0 if (reset_session or sigterm_resume) else settings.get_int("AGENTS_RETRY_BACKOFF", 30),
        )
        if message_state == "queued":
            restart_resume.mark_resume_retry(
                conn,
                message_id=message["id"],
                run_id=run_id,
                reason=retry_plan.rule or "run failed",
            )
        if sigterm_resume:
            # The requeue keeps the session, so the next attempt continues the
            # conversation. ``inbox.fail`` still counts the attempt and
            # dead-letters at max_attempts: a host that keeps sending SIGTERM
            # cannot requeue forever.
            db.audit(
                conn,
                "supervisor",
                "run.retry_resume",
                run_id,
                {
                    "action": "resume" if message_state == "queued" else "dead",
                    "reason": SIGTERM_RESUME_REASON,
                    "message_id": message["id"],
                    "session": (fresh if fresh is not None else message)["session_id"],
                    "attempt": fresh["attempts"] if fresh is not None else None,
                    "max_attempts": fresh["max_attempts"] if fresh is not None else None,
                },
            )
        if thinking_recovery:
            # Exactly one ``run.thinking_recovery`` per message: a later
            # rejection of the recovery attempt is recorded separately.
            granted = message_state == "queued"
            db.audit(
                conn,
                "supervisor",
                THINKING_RECOVERY_ACTION if granted else THINKING_RECOVERY_EXHAUSTED_ACTION,
                run_id,
                {
                    "message_id": message["id"],
                    "action": "fresh_retry" if granted else "exhausted",
                    "attempt": fresh["attempts"] if fresh is not None else None,
                    "max_attempts": fresh["max_attempts"] if fresh is not None else None,
                    "payload": thinking_400_payload(conn, message["id"]),
                },
            )
    elif state_plan.apply == "set_state":
        inbox.set_state(conn, message["id"], message_state, mailbox=mailbox)

    # P6: a terminal child may complete its parent's join group. One roll-up
    # report, idempotent per parent; never breaks finalization.
    if message_state in inbox.TERMINAL_STATES:
        try:
            join.maybe_rollup(conn, org, mailbox, message)
        except Exception as exc:  # noqa: BLE001
            db.audit(conn, "supervisor", "join.failed", message["id"], {"error": str(exc)})

    # ---- side effects ----------------------------------------------------
    # A needs_input run still did real work: keep its memories and delegations.
    if result.status != "failed":
        _persist_memories(conn, settings, agent, message, run_id, result)
        # Same run scope as the mid-run handoff, so a final result that repeats
        # the handoff payload is suppressed instead of enqueued a second time.
        failures: list[dict] = []
        warnings: list[dict] = []
        created = _enqueue_actions(
            conn, org, agent, message, result, mailbox, run_id=run_id,
            failures=failures, warnings=warnings,
            site=location.load(settings).name,
        )
        # Deviation guard (D0-D6): a result that contradicts the contract of
        # its inbound message opens an automatic defect review. It runs after
        # the result is final and its handoff enqueued, never rewrites or
        # retries the run, and is idempotent per run_id.
        try:
            opened = deviation.guard(
                conn,
                org,
                mailbox,
                run_id=run_id,
                message=message,
                agent=agent,
                result=result,
                out_dir=out_dir,
                pr_checker=deviation.gh_pr_exists,
                pr_state_checker=deviation.gh_pr_state,
            )
        except Exception as exc:  # bookkeeping must never fail the run
            opened = []
            db.audit(
                conn, "supervisor", "run.deviation.failed", message["id"],
                {"run": run_id, "error": str(exc)},
            )
        if opened:
            print(
                f"warning: run-contract deviation for {message['id']} "
                f"({', '.join(item['trigger'] for item in opened)})",
                file=sys.stderr,
                flush=True,
            )
        try:
            deviation.mark_tick(conn)
            # An idle reviewer with a still-unclaimed item gets one urgent
            # bump on this finalization (never while a run is in flight).
            deviation.escalate_idle(conn, org, mailbox)
            deviation.sweep(conn, org, mailbox)
        except Exception as exc:  # never fail the run over the sweep
            db.audit(
                conn, "supervisor", "run.deviation.sweep_failed", message["id"],
                {"run": run_id, "error": str(exc)},
            )
        if warnings:
            result.summary = _note_routing_warnings(result.summary, warnings)
            db.audit(
                conn,
                agent.name,
                "run.routing_warned",
                message["id"],
                {"run": run_id, "warnings": warnings},
            )
            print(
                f"warning: routing mismatch (warn-only) for {message['id']} "
                f"({len(warnings)} action(s))",
                file=sys.stderr,
                flush=True,
            )
        if failures:
            result.summary = _note_delegation_failures(result.summary, failures)
            result.delegation_failures = list(failures)
            db.audit(
                conn,
                agent.name,
                "run.delegation_failed",
                message["id"],
                {"run": run_id, "failures": failures},
            )
            for item in failures:
                print(
                    f"warning: delegation not enqueued for {message['id']} "
                    f"({item['to']}: {item['subject']}): {item['error']}",
                    file=sys.stderr,
                    flush=True,
                )
        if failures or warnings:
            # The stored result and run row were written before enqueueing;
            # rewrite both so a refused action cannot read as a clean done.
            _persist_delegation_outcome(
                conn,
                result_path,
                run_id,
                result,
                stop_cause=stop_cause,
                missing_result=missing_result,
                execution=execution,
                checkpoint_recovery=checkpoint_recovery,
            )

    _journal(settings, agent, message, run_id, result, exit_code)

    if not finished_elsewhere:
        # The actor that finished the message already queued its report.
        _queue_email(conn, settings, org, agent, message, result, message_state, error, run_id)

    # SI-144: the run is finished and its result, journal, memories, delegated
    # messages and outbox report are written, so an unreferenced spill file
    # can be removed. A resumable state keeps its spill files for the resume.
    if message_state not in ("waiting", "queued", "claimed", "running", "needs_input"):
        try:
            reclaim_spills(conn, settings, run_id, result=result)
        except Exception as exc:  # bookkeeping must never fail the run
            db.audit(
                conn, "supervisor", "context.spills_reclaim_failed", run_id,
                {"error": str(exc)},
            )

    finished_detail = {
        "status": result.status,
        "exit_code": exit_code,
        "tokens": tokens.get("inputTokens", 0) + tokens.get("outputTokens", 0),
    }
    if stop_cause:
        finished_detail["stop_cause"] = stop_cause
    if stop_cause == stop_policy.TURN_BUDGET:
        budget_detail = _turn_budget_detail(settings, execution, error)
        finished_detail["turns"] = budget_detail.get("turns")
        finished_detail["limit"] = budget_detail.get("limit")
        finished_detail["turn_budget"] = budget_detail
        if not getattr(execution, "turn_budget", None):
            _record_turn_budget_stop(conn, run_id, message, budget_detail)
    db.audit(
        conn,
        "supervisor",
        "run.finished",
        run_id,
        finished_detail,
    )
    return RunOutcome(run_id, result.status, message_state, result, exit_code, error, transcript_path)


def _block_at_run_start(
    conn,
    settings: Settings,
    message,
    agent: AgentConfig,
    run_id: str,
    decision: dict,
    transcript_path: Path,
    mailbox,
    mode: str = "job",
    hook_runner: hooks_store.HookRunner | None = None,
) -> RunOutcome:
    """Stop a message before spawn when a message.start hook blocks it (SI-218)."""
    reason = str(decision.get("reason") or "blocked by message.start hook")
    result = AgentResult(status="blocked", summary=reason)
    now = db.iso()
    conn.execute(
        """
        INSERT INTO runs(id, message_id, agent, project, mode, status, result_json, error, transcript_path, started_at, ended_at)
        VALUES (?, ?, ?, ?, ?, 'cancelled', ?, ?, ?, ?, ?)
        """,
        (
            run_id,
            message["id"],
            agent.name,
            message["project"],
            mode,
            db.dumps(result.to_dict()),
            reason,
            str(transcript_path),
            now,
            now,
        ),
    )
    conn.execute(
        "UPDATE agents SET state = 'idle', last_seen_at = ? WHERE name = ?",
        (now, agent.name),
    )
    inbox.set_state(
        conn,
        message["id"],
        "cancelled",
        error=reason,
        reason=reason,
        actor="supervisor",
        mailbox=mailbox,
    )
    db.audit(
        conn,
        "supervisor",
        "run.message_start_blocked",
        run_id,
        {
            "decision": "block",
            "reason": reason,
            "hook": decision.get("hook"),
            "message": message["id"],
        },
    )
    _write_final_result(settings.out_dir / run_id / "result.json", result)
    if hook_runner is not None:
        hook_runner.fire(
            "run.end",
            {
                "agent": agent.name,
                "status": "cancelled",
                "run_status": "cancelled",
                "exit_code": None,
                "error": reason,
                "summary": reason,
            },
        )
    return RunOutcome(
        run_id=run_id,
        status="cancelled",
        message_state="cancelled",
        result=result,
        exit_code=None,
        error=reason,
        transcript_path=transcript_path,
    )


def _park_untrusted(
    conn,
    settings: Settings,
    message,
    agent: AgentConfig,
    run_id: str,
    hit: dict[str, str],
    refs,
    transcript_path: Path,
    mailbox,
    mode: str = "job",
    hook_runner: hooks_store.HookRunner | None = None,
) -> RunOutcome:
    """End the run needs_input before spawning: the body tried to instruct."""
    now = db.iso()
    question = untrusted.directive_question(hit, refs)
    result = AgentResult(status="needs_input", summary=question, questions=[question])
    conn.execute(
        """
        INSERT INTO runs(id, message_id, agent, project, mode, status, transcript_path, started_at, heartbeat_at)
        VALUES (?, ?, ?, ?, ?, 'running', ?, ?, ?)
        """,
        (run_id, message["id"], agent.name, message["project"], mode, str(transcript_path), now, now),
    )
    inbox.set_state(conn, message["id"], "needs_input", mailbox=mailbox)
    _write_final_result(
        settings.out_dir / run_id / "result.json", result, stop_cause="untrusted_directive"
    )
    # Close the row like every other finished run: result_json + stop_cause.
    _finish_run(
        conn,
        settings,
        run_id,
        "completed",
        None,
        None,
        None,
        None,
        agent,
        result,
        stop_cause="untrusted_directive",
    )
    db.audit(conn, "supervisor", "run.untrusted_directive", run_id, hit)
    if hook_runner is not None:
        hook_runner.fire("run.end", {"agent": agent.name, "status": "needs_input", "exit_code": None, "error": None})
    return RunOutcome(
        run_id=run_id,
        status="needs_input",
        message_state="needs_input",
        result=result,
        exit_code=None,
        error=None,
        transcript_path=transcript_path,
    )


def _fail_fast(
    conn,
    settings: Settings,
    message,
    agent: AgentConfig,
    run_id: str,
    error: str,
    transcript_path: Path,
    mailbox,
    mode: str = "job",
    hook_runner: hooks_store.HookRunner | None = None,
    retryable: bool = False,
    audit_action: str | None = None,
    audit_detail: dict | None = None,
) -> RunOutcome:
    """Record a run that could not start (e.g. worktree conflict) without spawning."""
    now = db.iso()
    conn.execute(
        """
        INSERT INTO runs(id, message_id, agent, project, mode, status, error, transcript_path, started_at, ended_at)
        VALUES (?, ?, ?, ?, ?, 'failed', ?, ?, ?, ?)
        """,
        (run_id, message["id"], agent.name, message["project"], mode, error, str(transcript_path), now, now),
    )
    conn.execute("UPDATE agents SET state = 'idle', last_seen_at = ? WHERE name = ?", (now, agent.name))
    backoff_seconds = settings.get_int("AGENTS_RETRY_BACKOFF", 30)
    escalated = False
    limit = max(1, settings.get_int("AGENTS_CHECKOUT_MISSING_LIMIT", 3))
    if retryable:
        prior = conn.execute(
            """
            SELECT COUNT(*) AS n FROM audit a JOIN runs r ON r.id = a.target
            WHERE a.action = 'run.checkout_missing' AND r.message_id = ?
            """,
            (message["id"],),
        ).fetchone()
        prior_attempts = int(prior["n"] or 0) if prior is not None else 0
        if prior_attempts + 1 >= limit:
            # Bounded recovery: after a small threshold stop the requeue loop
            # and dead-letter once with the checkout error and an audit/alert.
            state = "dead"
            escalated = True
            inbox.set_state(
                conn,
                message["id"],
                "dead",
                error=error,
                mailbox=mailbox,
                actor="supervisor",
            )
        else:
            # SI-205: a configuration gap is not the message's fault. Keep it
            # queued, give the claim's attempt back and wait before retrying so
            # the message runs once the checkout path is configured.
            state = "queued"
            inbox.set_state(
                conn,
                message["id"],
                "queued",
                error=error,
                mailbox=mailbox,
                actor="supervisor",
            )
            conn.execute(
                """
                UPDATE messages
                SET attempts = CASE WHEN attempts > 0 THEN attempts - 1 ELSE 0 END,
                    not_before = ?, completed_at = NULL, updated_at = ?
                WHERE id = ?
                """,
                (db.iso_shift(max(backoff_seconds, 1)), db.iso(), message["id"]),
            )
    else:
        state = inbox.fail(
            conn,
            message,
            error,
            mailbox=mailbox,
            backoff_seconds=backoff_seconds,
        )
    db.audit(conn, "supervisor", "run.rejected", run_id, {"error": error})
    if audit_action:
        db.audit(
            conn,
            "supervisor",
            audit_action,
            run_id,
            {"error": error, "run_id": run_id, **(audit_detail or {})},
        )
    if escalated:
        detail = {
            "error": error,
            "run_id": run_id,
            "attempts": prior_attempts + 1,
            "limit": limit,
            **(audit_detail or {}),
        }
        db.audit(conn, "supervisor", "run.checkout_escalated", run_id, detail)
        try:
            notifier.alert_once(
                settings,
                f"checkout-missing:{message['id']}",
                "project checkout missing: retry loop stopped",
                f"{error}\n\n"
                f"Message {message['id']} failed checkout preflight"
                f" {prior_attempts + 1} times (limit {limit}) and is now dead.\n"
                "Fix projects.<slug>.path or create the checkout, then run"
                f" `./agentsctl retry {message['id']}`.",
                conn=conn,
            )
        except Exception as exc:  # alerting must never break the run outcome
            print(f"checkout-missing alert failed: {exc}", file=sys.stderr)
    # SI-070: replace the run-start checkpoint with the real failure result.
    _write_final_result(
        settings.out_dir / run_id / "result.json",
        AgentResult(status="failed", summary=error),
    )
    if hook_runner is not None:
        hook_runner.fire("run.end", {"agent": agent.name, "status": "failed", "exit_code": None, "error": error})
    return RunOutcome(
        run_id=run_id,
        status="failed",
        message_state=state,
        result=AgentResult(status="failed", summary=error),
        exit_code=None,
        error=error,
        transcript_path=transcript_path,
    )


def _finish_run(
    conn,
    settings: Settings,
    run_id: str,
    status: str,
    exit_code: int | None,
    credits,
    tokens: dict | None,
    error: str | None,
    agent: AgentConfig,
    result: AgentResult | None = None,
    stop_cause: str | None = None,
    loop_guard: dict | None = None,
) -> None:
    # A failed row must explain itself: the log tail alone omits the provider
    # message, which is the whole reason a 400 death needed an events join and a
    # log read to attribute to an agent.
    if status == "failed":
        error = error_with_session_failure(conn, run_id, error)
    started_row = conn.execute(
        "SELECT started_at FROM runs WHERE id = ?", (run_id,)
    ).fetchone()
    started_at = started_row["started_at"] if started_row is not None else None
    conn.execute(
        """
        UPDATE runs
        SET status = ?, exit_code = ?, credits = ?, tokens_json = ?, result_json = ?,
            error = ?, stop_cause = ?, loop_guard_json = ?, ended_at = ?, heartbeat_at = ?
        WHERE id = ?
        """,
        (
            status,
            exit_code,
            credits,
            db.dumps(tokens or {}),
            db.dumps(result.to_dict()) if result is not None else None,
            error,
            stop_cause,
            db.dumps(loop_guard) if loop_guard else None,
            db.iso(),
            db.iso(),
            run_id,
        ),
    )
    conn.execute("UPDATE agents SET state = 'idle', last_seen_at = ? WHERE name = ?", (db.iso(), agent.name))
    # A steer that raced the end of the run is never delivered; close it out so
    # it cannot look pending forever.
    conn.execute("UPDATE steering SET state = 'dropped' WHERE run_id = ? AND state = 'pending'", (run_id,))
    try:
        cost = metrics_shared.usage_cost(
            tokens or {}, basis=metrics_shared.cost_basis(started_at)
        )
        expansion_profile.record_run(
            settings.home,
            run_id=run_id,
            agent=agent.name,
            status=status,
            usd=cost.get("usd", 0.0),
            tokens=tokens or {},
        )
    except Exception:
        pass


def _proc_stat(pid: int) -> tuple[str, str] | None:
    """Return ``(state, starttime)`` from /proc/<pid>/stat, or None when gone.

    ``starttime`` is field 22 of proc(5), in clock ticks since boot. It is the
    pid-reuse guard: a recycled pid has a different start time.
    """
    try:
        raw = Path(f"/proc/{int(pid)}/stat").read_text(encoding="utf-8", errors="replace")
    except (FileNotFoundError, ProcessLookupError, OSError):
        return None
    # comm (field 2) may contain spaces and parentheses; fields resume after the last ')'
    tail = raw[raw.rfind(")") + 2 :].split()
    if len(tail) <= 19:
        return None
    return tail[0], tail[19]


def _process_start_ticks(pid: int) -> str | None:
    stat = _proc_stat(pid)
    return stat[1] if stat else None


def _record_worker_pid(conn, run_id: str, pid: int) -> None:
    """Persist the worker pid together with its start time (pid-reuse guard)."""
    conn.execute(
        "UPDATE runs SET pid = ?, pid_start = ? WHERE id = ?",
        (pid, _process_start_ticks(pid), run_id),
    )


def probe_worker(pid, pid_start) -> dict:
    """Independent liveness probe for a lease owner.

    ``alive`` means the process exists and is not a zombie; ``dead`` means it is
    gone (or the pid now belongs to a different process); ``unknown`` means the
    probe cannot decide (no pid recorded, or no /proc on this platform).
    """
    if not pid or int(pid) <= 0:
        return {"result": "unknown", "reason": "no pid recorded"}
    pid = int(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return {"result": "dead", "reason": "kill(0): process gone"}
    except PermissionError:
        pass  # exists, owned by another user
    except OSError as exc:
        return {"result": "unknown", "reason": f"kill(0) failed: {exc}"}
    if not Path("/proc").is_dir():
        return {"result": "alive", "reason": "kill(0) succeeded; no /proc start-time guard"}
    stat = _proc_stat(pid)
    if stat is None:
        return {"result": "dead", "reason": "process vanished after probe"}
    state, start = stat
    if state == "Z":
        return {"result": "dead", "reason": "zombie: exited, not reaped"}
    if pid_start and str(pid_start) != start:
        return {"result": "dead", "reason": "pid reused (start time differs)"}
    return {"result": "alive", "reason": "kill(0) succeeded"}


def reap_stale_runs(conn, settings: Settings, *, probe=probe_worker, now=None) -> int:
    """Mark runs whose worker disappeared or whose message is already terminal as failed.

    A fresh heartbeat only proves *some* process is alive; it does not prove the
    message still needs it. An orphaned worker can keep a run 'running' after the
    message reached a terminal state, so close those runs regardless of heartbeat.

    A stale heartbeat is detection, not proof of death (SI-073): a run is reaped
    only after two consecutive stale observations *and* either a dead worker pid
    or, when the probe stays unknown, the deferral cap (~2 heartbeat intervals).
    """
    now = now or db.utcnow()
    cutoff = db.iso(now - timedelta(seconds=max(settings.lease_seconds * 2, 120)))
    cap = max(settings.heartbeat_seconds * 2, 30)
    placeholders = ",".join("?" * len(inbox.TERMINAL_STATES))
    abandoned = conn.execute(
        f"""
        SELECT r.id AS id, m.state AS state
        FROM runs r JOIN messages m ON m.id = r.message_id
        WHERE r.status = 'running' AND m.state IN ({placeholders})
        """,
        inbox.TERMINAL_STATES,
    ).fetchall()
    total = 0
    for row in abandoned:
        total += conn.execute(
            "UPDATE runs SET status = 'failed', error = ?, ended_at = ? "
            "WHERE id = ? AND status = 'running'",
            (f"abandoned: message already {row['state']}", db.iso(), row["id"]),
        ).rowcount
    # A heartbeat that came back means the run recovered: forget stale evidence.
    conn.execute(
        "UPDATE runs SET stale_observations = 0, stale_since = NULL "
        "WHERE status = 'running' AND stale_observations > 0 AND heartbeat_at >= ?",
        (cutoff,),
    )
    rows = conn.execute(
        "SELECT id, pid, pid_start, stale_observations, stale_since FROM runs "
        "WHERE status = 'running' AND (heartbeat_at IS NULL OR heartbeat_at < ?)",
        (cutoff,),
    ).fetchall()
    for row in rows:
        observations = int(row["stale_observations"] or 0) + 1
        stale_since = row["stale_since"]
        if observations <= 1 or not stale_since:
            stale_since = db.iso(now)
        try:
            first_seen = db.parse_iso(stale_since)
        except Exception:
            first_seen = now
        elapsed = max(0.0, (now - first_seen).total_seconds())
        result = probe(row["pid"], row["pid_start"])
        evidence = {
            "observations": observations,
            "pid": row["pid"],
            "pid_start": row["pid_start"],
            "probe": result.get("result"),
            "reason": result.get("reason"),
            "elapsed_seconds": round(elapsed, 1),
            "cap_seconds": cap,
        }
        reap = observations >= 2 and (
            result.get("result") == "dead"
            or (result.get("result") == "unknown" and elapsed >= cap)
        )
        if reap:
            total += conn.execute(
                "UPDATE runs SET status = 'failed', error = COALESCE(error, 'stale: worker lost'), "
                "ended_at = ?, stale_observations = 0, stale_since = NULL "
                "WHERE id = ? AND status = 'running'",
                (db.iso(), row["id"]),
            ).rowcount
            db.audit(conn, "supervisor", "run.reaped_worker_lost", row["id"], evidence)
        else:
            conn.execute(
                "UPDATE runs SET stale_observations = ?, stale_since = ? WHERE id = ?",
                (observations, stale_since, row["id"]),
            )
            db.audit(conn, "supervisor", "run.worker_stale_observed", row["id"], evidence)
    return total


def reap_pre_boot_runs(conn, boot_at: str) -> int:
    """Close runs left 'running' by a previous supervisor process.

    Only called once at startup: a worker cannot outlive the supervisor that
    spawned it in this design, so any run older than this process is an orphan.
    A run whose message carries an active restart intent is recorded as
    ``restarted`` (``stop_cause='restart'``) because the new supervisor resumes
    it; every other orphan is a genuine ``failed``.
    """
    placeholders = ", ".join("?" for _ in restart_resume.ACTIVE_STATES)
    restarted = conn.execute(
        "UPDATE runs SET status = 'restarted', stop_cause = ?, "
        "error = COALESCE(error, 'abandoned: interrupted by supervisor restart'), "
        "ended_at = ? "
        "WHERE status = 'running' AND started_at < ? "
        "AND message_id IN (SELECT message_id FROM restart_resumes"
        f" WHERE kind = 'restart' AND state IN ({placeholders}))",
        (stop_policy.RESTART, db.iso(), boot_at, *restart_resume.ACTIVE_STATES),
    ).rowcount
    failed = conn.execute(
        "UPDATE runs SET status = 'failed', "
        "error = COALESCE(error, 'abandoned: started before supervisor boot'), ended_at = ? "
        "WHERE status = 'running' AND started_at < ?",
        (db.iso(), boot_at),
    ).rowcount
    return restarted + failed
