"""Email notifications (stdlib SMTP).

Disabled unless ``AGENTS_SMTP_HOST`` and ``AGENTS_EMAIL_TO`` are set. Failures
are logged and never break a run.
"""

from __future__ import annotations

import json
import re
import smtplib
import sys
import time
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

from . import db, email_html
from .config import Settings, write_json_atomic

# Bounded so an SMTP regression fails fast instead of holding a worker slot.
NETWORK_TIMEOUT = 10.0

# Watermark for ``alert_once``; runtime/ so it never shows up as code drift.
ALERTS_FILE = "health-alerts.json"

DEFAULT_EVENTS = {"done", "user_review", "user_answer", "needs_input", "failed", "report", "escalation"}


@dataclass
class EmailConfig:
    host: str
    port: int
    sender: str
    recipients: list[str]
    user: str | None = None
    password: str | None = None
    starttls: bool = True
    use_ssl: bool = False
    events: set[str] = field(default_factory=lambda: set(DEFAULT_EVENTS))


def load_email_config(settings: Settings) -> EmailConfig | None:
    host = (settings.get("AGENTS_SMTP_HOST") or "").strip()
    recipients_raw = (settings.get("AGENTS_EMAIL_TO") or "").strip()
    if not host or not recipients_raw:
        return None
    recipients = [item.strip() for item in recipients_raw.split(",") if item.strip()]
    sender = (settings.get("AGENTS_EMAIL_FROM") or "").strip() or (
        settings.get("AGENTS_SMTP_USER") or "agents@localhost"
    )
    configured_events = (settings.get("AGENTS_EMAIL_EVENTS") or "").strip()
    events = (
        {item.strip().lower() for item in configured_events.split(",") if item.strip()}
        if configured_events
        else set(DEFAULT_EVENTS)
    )
    return EmailConfig(
        host=host,
        port=settings.get_int("AGENTS_SMTP_PORT", 465 if settings.get_bool("AGENTS_SMTP_SSL", False) else 587),
        sender=sender,
        recipients=recipients,
        user=(settings.get("AGENTS_SMTP_USER") or "").strip() or None,
        password=settings.get("AGENTS_SMTP_PASSWORD") or None,
        starttls=settings.get_bool("AGENTS_SMTP_TLS", True),
        use_ssl=settings.get_bool("AGENTS_SMTP_SSL", False),
        events=events,
    )


def describe(settings: Settings) -> dict:
    """Non-secret view of the email configuration for CLI/doctor output."""
    config = load_email_config(settings)
    missing = [
        key
        for key in ("AGENTS_SMTP_HOST", "AGENTS_EMAIL_TO")
        if not (settings.get(key) or "").strip()
    ]
    if config is None:
        return {
            "configured": False,
            "missing": missing,
            "host": None,
            "port": None,
            "recipients": [],
            "sender": None,
            "events": [],
        }
    return {
        "configured": True,
        "missing": missing,
        "host": config.host,
        "port": config.port,
        "recipients": config.recipients,
        "sender": config.sender,
        "events": sorted(config.events),
        "tls": config.starttls,
        "ssl": config.use_ssl,
    }


def _enqueue_alert(settings: Settings, subject: str, body: str, conn=None) -> bool:
    """Queue one alert on the host-drained outbox.

    Alerts are raised from inside a run, whose sandbox has no DNS or SMTP
    egress, so a direct send there is unverifiable. The supervisor is a host
    process with network access and drains the outbox every loop, so queueing is
    the one delivery path that works from both a run and the supervisor.
    """
    from . import outbox  # local import: outbox imports this module

    own_conn = conn is None
    if own_conn:
        conn = db.connect(settings.db_path)
        db.init_db(conn, fast=True)
    try:
        item = outbox.enqueue(
            conn,
            settings,
            kind="notification",
            agent=(settings.get("AGENTS_AGENT") or "").strip() or "supervisor",
            subject=subject,
            body=body,
        )
        return item is not None
    finally:
        if own_conn:
            conn.close()


def alert_once(
    settings: Settings,
    key: str,
    subject: str,
    body: str,
    *,
    cooldown: float | None = None,
    conn=None,
    direct: bool = False,
) -> bool:
    """Raise one alert per incident ``key``, at most once per cooldown window.

    A crash-looping supervisor and a monitor polling ``./agentsctl health`` both
    reach this on every attempt, so the watermark in ``runtime/health-alerts.json``
    is what keeps the human to a single email instead of thousands.

    Delivery normally goes through the outbox, which the supervisor drains from
    the host; that is the only transport that works when the caller is a
    sandboxed run. Host-side callers that may be observing a supervisor that is
    down (the watchdog and bootstrap) pass ``direct=True``: they try SMTP first
    and only fall back to the outbox. On 2026-12-12 a crash-loop alert was
    queued to an outbox that stayed undrained for eleven hours because the
    supervisor it was reporting was the thing that could not start.
    """
    if cooldown is None:
        cooldown = float(settings.get_int("AGENTS_HEALTH_ALERT_COOLDOWN_S", 21600))
    path = settings.runtime_dir / ALERTS_FILE
    now = time.time()
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    if not isinstance(state, dict):
        state = {}
    previous = state.get(key)
    try:
        last = float(previous.get("sent_at") or 0) if isinstance(previous, dict) else 0.0
    except (TypeError, ValueError):
        last = 0.0
    if last and now - last < cooldown:
        return False
    delivered = False
    if direct:
        try:
            delivered = notify(settings, "escalation", subject, body, force=True)
        except Exception as exc:  # alerting must never break the caller
            print(f"alert mail failed ({key}): {exc}", file=sys.stderr)
    if not delivered:
        try:
            delivered = _enqueue_alert(settings, subject, body, conn=conn)
        except Exception as exc:  # alerting must never break the caller
            print(f"alert queue failed ({key}): {exc}", file=sys.stderr)
    if not delivered and not direct:
        try:
            delivered = notify(settings, "escalation", subject, body, force=True)
        except Exception as exc:  # alerting must never break the caller
            print(f"alert mail failed ({key}): {exc}", file=sys.stderr)
    if delivered:
        state[key] = {"sent_at": now, "subject": subject}
        try:
            settings.ensure_dirs()
            write_json_atomic(path, state)
        except Exception as exc:
            print(f"alert watermark write failed ({key}): {exc}", file=sys.stderr)
    return delivered


def notify(
    settings: Settings,
    event: str,
    subject: str,
    body: str,
    *,
    force: bool = False,
    conn=None,
    message_id: str | None = None,
    root_id: str | None = None,
    run_id: str | None = None,
    agent: str | None = None,
) -> bool:
    """Send one notification. Returns True when it was accepted by the server.

    When a DB connection and ``message_id`` are supplied, the outbound
    ``Message-ID`` is recorded so a human reply can be mapped back to the same
    inbox thread and Copilot session.
    """
    config = load_email_config(settings)
    if config is None:
        return False
    if not force and event.lower() not in config.events:
        return False

    outbound_id = make_msgid(domain=(config.sender.split("@")[-1] if "@" in config.sender else "agents.local"))
    message = EmailMessage()
    message["Subject"] = f"[agents] {subject}"
    message["From"] = config.sender
    message["To"] = ", ".join(config.recipients)
    message["Date"] = formatdate(localtime=True)
    message["Message-ID"] = outbound_id
    text, html = email_html.render(
        agent=agent or settings.get("AGENTS_AGENT") or "agents",
        status=event,
        subject=subject,
        summary=body,
        message_id=message_id,
        created_at=db.iso(),
    )
    message.set_content(text)
    message.add_alternative(html, subtype="html")

    try:
        if config.use_ssl:
            client: smtplib.SMTP = smtplib.SMTP_SSL(config.host, config.port, timeout=NETWORK_TIMEOUT)
        else:
            client = smtplib.SMTP(config.host, config.port, timeout=NETWORK_TIMEOUT)
        with client:
            if config.starttls and not config.use_ssl:
                client.starttls()
            if config.user and config.password:
                client.login(config.user, config.password)
            client.send_message(message)
    except Exception as exc:  # notification failures must never break the loop
        print(f"email notification failed ({event}): {exc}", file=sys.stderr)
        return False

    if conn is not None and message_id:
        try:
            conn.execute(
                "INSERT OR REPLACE INTO email_messages("
                "message_id, thread_root_id, reply_to, agent_message_id, sender, recipient, "
                "subject, received_at, status, error, created_at"
                ") VALUES (?, ?, NULL, ?, ?, ?, ?, ?, 'sent', NULL, ?)",
                (
                    outbound_id,
                    root_id or message_id,
                    message_id,
                    config.sender,
                    ", ".join(config.recipients),
                    subject,
                    db.iso(),
                    db.iso(),
                ),
            )
            db.audit(
                conn,
                "notifier",
                "email.sent",
                outbound_id,
                {"message": message_id, "run": run_id, "event": event},
            )
        except Exception as exc:  # a mapping failure must not undo the send
            print(f"email thread mapping failed ({outbound_id}): {exc}", file=sys.stderr)
    return True


def run_report(
    *,
    agent: str,
    status: str,
    subject: str,
    summary: str,
    questions: list[str] | None = None,
    recommendation: str | None = None,
    artifacts: list[dict] | None = None,
    message_id: str | None = None,
    action: str = "Review it with `agentsctl show {id}`",
) -> str:
    lines = [f"agent: {agent}", f"status: {status}", f"subject: {subject}", "", summary or "(no summary)"]
    if questions:
        lines += ["", "Questions:"]
        lines += [f"- {question}" for question in questions]
    if recommendation:
        lines += ["", "Recommendation:", recommendation.strip()]
    if artifacts:
        lines += ["", "Artifacts:"]
        for artifact in artifacts:
            lines.append(f"- {artifact.get('type', 'item')}: {artifact.get('url', '')} {artifact.get('description', '')}".rstrip())
    if message_id:
        lines += ["", action.format(id=message_id)]
    return "\n".join(lines)


_REPORT_HEAD_RE = re.compile(r"^(?:agent|status|subject|project|ticket|when):")
_SECTION_HEADERS = {
    "Questions:": "questions",
    "Recommendation:": "recommendation",
    "Artifacts:": "artifacts",
}
_ACTION_PREFIXES = (
    "Reply to this email with the decision;",
    "Review it with `agentsctl show ",
    "Review only; no reply needed.",
    "Answer ready; no reply needed.",
    "Retry with `agentsctl retry ",
    "No action needed. Ticket ",
)


def _report_body(body: str) -> str:
    head, sep, rest = (body or "").partition("\n\n")
    if sep and head.startswith("agent: ") and all(
        _REPORT_HEAD_RE.match(line) for line in head.splitlines() if line.strip()
    ):
        return rest
    return body or ""


def _artifact_from_line(text: str) -> dict:
    kind, sep, rest = text.partition(": ")
    if not sep:
        return {"type": "item", "url": "", "description": text.strip()}
    rest = rest.strip()
    head, _, tail = rest.partition(" ")
    if head and ("/" in head or head.startswith("http")):
        return {"type": kind.strip() or "item", "url": head, "description": tail.strip()}
    return {"type": kind.strip() or "item", "url": "", "description": rest}


def parse_report(body: str) -> dict:
    """Split a ``run_report`` body back into structured fields for HTML mail.

    Unknown bodies (agent replies, peer mail) come back whole as the summary
    with empty sections, so the rendered HTML stays a superset of the plain
    body it replaces.
    """
    rest = _report_body(body)
    stripped = rest.rstrip()
    action = ""
    cut = stripped.rfind("\n\n")
    if cut >= 0:
        tail = stripped[cut + 2 :].strip()
        if tail and any(tail.startswith(prefix) for prefix in _ACTION_PREFIXES):
            action = tail
            stripped = stripped[:cut].rstrip()
    summary_lines: list[str] = []
    questions: list[str] = []
    recommendation_lines: list[str] = []
    artifacts: list[dict] = []
    section = "summary"
    for line in stripped.splitlines():
        header = line.strip()
        if header in _SECTION_HEADERS:
            section = _SECTION_HEADERS[header]
            continue
        if section == "summary":
            summary_lines.append(line)
        elif section == "questions":
            if line.startswith("- "):
                questions.append(line[2:].strip())
            elif line.strip():
                if questions:
                    questions[-1] += "\n" + line.strip()
                else:
                    questions.append(line.strip())
        elif section == "recommendation":
            recommendation_lines.append(line)
        elif section == "artifacts":
            if line.startswith("- "):
                artifacts.append(_artifact_from_line(line[2:].strip()))
            elif line.strip() and artifacts:
                prior = artifacts[-1]
                prior["description"] = f"{prior['description']} {line.strip()}".strip()
    return {
        "summary": "\n".join(summary_lines).strip(),
        "questions": questions,
        "recommendation": "\n".join(recommendation_lines).strip(),
        "artifacts": artifacts,
        "action": action,
    }
