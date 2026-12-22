"""Inbound email: poll an IMAP mailbox and turn messages into inbox work.

The agents address is a human-facing front door. A message is accepted only
from configured senders (by default ``AGENTS_EMAIL_TO``), routed to an agent,
and mirrored into the normal inbox. Replies use ``In-Reply-To``/``References``
to find the agent message that produced the notification, so the same Copilot
session continues.

Processed mail is moved to ``Agents/Processed``; rejected senders to
``Agents/Rejected`` and processing failures to ``Agents/Failed``. Message-IDs
are idempotency keys, so a crash between enqueue and move cannot duplicate work.
"""

from __future__ import annotations

import hashlib
import html
import imaplib
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from email import message_from_bytes, policy
from email.header import decode_header, make_header
from email.utils import parseaddr, parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path

from . import attachments as attachments_mod
from . import db, email_info, location, loopback, outbox, runner, snapshot as snapshot_store, untrusted
from .subject import digest_subject, reply_subject, subject_title
from .config import Org, Settings
from .inbox import Mailbox, enqueue, requeue, set_state
from .models import MESSAGE_TYPES, PRIORITIES, Envelope

# Bounded so an IMAP regression fails fast instead of holding a worker slot.
NETWORK_TIMEOUT = 10.0

KINDS = ("action", "info", "reply", "steer", "fyi", "ack", "project", "cancel", "retry")
KIND_ALIASES = {
    "action": "action",
    "task": "action",
    "info": "info",
    "status": "info",
    "reply": "reply",
    "answer": "reply",
    "steer": "steer",
    "fyi": "fyi",
    "report": "fyi",
    "ack": "ack",
    "project": "project",
    "cancel": "cancel",
    "retry": "retry",
}
KIND_TYPES = {
    "action": "task",
    "info": "question",
    "reply": "answer",
    "steer": "task",
    "fyi": "report",
    "ack": "report",
    "project": "task",
    "cancel": "task",
    "retry": "task",
}
TAG_RE = re.compile(
    r"^\s*\[\s*(ACTION|INFO|STATUS|REPLY|STEER|FYI|ACK|PROJECT|CANCEL|RETRY|ARTIFACT)\s*\]\s*",
    re.IGNORECASE,
)


ARTIFACT_TAG_RE = re.compile(r"^\s*\[\s*ARTIFACT\s*\]", re.IGNORECASE)


class EmailIntakeError(RuntimeError):
    pass


@dataclass
class ImapConfig:
    host: str
    port: int
    user: str
    password: str
    mailbox: str
    processed_mailbox: str
    rejected_mailbox: str
    failed_mailbox: str
    allowed_senders: set[str]
    ignored_senders: set[str]
    default_agent: str
    lead_agent: str
    clerk_agent: str
    poll_seconds: int
    max_per_poll: int
    use_ssl: bool
    require_auth: bool
    # Peer sites are trusted by configuration, so their mail must still prove
    # it really came from the peer mailbox.
    peer_senders: frozenset[str] = frozenset()


def _derive_imap_host(smtp_host: str) -> str:
    host = (smtp_host or "").lower()
    if "gmail" in host:
        return "imap.gmail.com"
    if "outlook" in host or "office365" in host:
        return "outlook.office365.com"
    if "yahoo" in host:
        return "imap.mail.yahoo.com"
    return ""


def load_config(settings: Settings) -> ImapConfig | None:
    raw_host = settings.get("AGENTS_IMAP_HOST")
    host = (
        raw_host.strip()
        if raw_host is not None and raw_host.strip()
        else _derive_imap_host(settings.get("AGENTS_SMTP_HOST") or "")
    )
    user = (settings.get("AGENTS_IMAP_USER") or settings.get("AGENTS_SMTP_USER") or "").strip()
    password = settings.get("AGENTS_IMAP_PASSWORD") or settings.get("AGENTS_SMTP_PASSWORD") or ""
    if not host or not user or not password:
        return None

    def _senders(raw: str | None) -> set[str]:
        values = set()
        for item in (raw or "").split(","):
            address = parseaddr(item.strip())[1].strip().lower()
            if address:
                values.add(address)
        return values

    allowed = _senders(settings.get("AGENTS_EMAIL_ALLOWED_SENDERS"))
    if not allowed:
        allowed = _senders(settings.get("AGENTS_EMAIL_TO"))
    # Peer sites are trusted by configuration, not by the human allowlist.
    try:
        peer_senders = frozenset(location.load(settings).peers.values())
    except location.LocationError:
        peer_senders = frozenset()
    allowed |= peer_senders
    ignored = _senders(settings.get("AGENTS_EMAIL_IGNORE_SENDERS"))
    ignored |= _senders(settings.get("AGENTS_EMAIL_FROM"))
    # A peer's address is never "our own sender", even if both sites share a
    # mailbox provider; only this site's own address is ignored.
    try:
        ignored -= set(location.load(settings).peers.values())
    except location.LocationError:
        pass
    return ImapConfig(
        host=host,
        port=settings.get_int("AGENTS_IMAP_PORT", 993),
        user=user,
        password=password,
        mailbox=(settings.get("AGENTS_IMAP_MAILBOX") or "INBOX").strip(),
        processed_mailbox=(settings.get("AGENTS_IMAP_PROCESSED_MAILBOX") or "Agents/Processed").strip(),
        rejected_mailbox=(settings.get("AGENTS_IMAP_REJECTED_MAILBOX") or "Agents/Rejected").strip(),
        failed_mailbox=(settings.get("AGENTS_IMAP_FAILED_MAILBOX") or "Agents/Failed").strip(),
        allowed_senders=allowed,
        ignored_senders=ignored,
        default_agent=(settings.get("AGENTS_EMAIL_DEFAULT_AGENT") or "main").strip(),
        lead_agent=(settings.get("AGENTS_EMAIL_LEAD_AGENT") or "main").strip(),
        clerk_agent=(settings.get("AGENTS_EMAIL_CLERK_AGENT") or "clerk").strip(),
        poll_seconds=settings.get_int("AGENTS_IMAP_POLL_SECONDS", 60),
        max_per_poll=settings.get_int("AGENTS_IMAP_MAX_PER_POLL", 20),
        use_ssl=settings.get_bool("AGENTS_IMAP_SSL", True),
        require_auth=settings.get_bool("AGENTS_EMAIL_REQUIRE_AUTH", True),
        peer_senders=peer_senders,
    )


def describe(settings: Settings) -> dict:
    config = load_config(settings)
    if config is None:
        missing = []
        if not ((settings.get("AGENTS_IMAP_HOST") or "").strip() or (settings.get("AGENTS_SMTP_HOST") or "").strip()):
            missing.append("AGENTS_IMAP_HOST")
        if not (settings.get("AGENTS_IMAP_USER") or settings.get("AGENTS_SMTP_USER") or "").strip():
            missing.append("AGENTS_IMAP_USER or AGENTS_SMTP_USER")
        if not (settings.get("AGENTS_IMAP_PASSWORD") or settings.get("AGENTS_SMTP_PASSWORD") or "").strip():
            missing.append("AGENTS_IMAP_PASSWORD or AGENTS_SMTP_PASSWORD")
        return {"configured": False, "missing": missing}
    return {
        "configured": True,
        "host": config.host,
        "port": config.port,
        "user": config.user,
        "mailbox": config.mailbox,
        "processed": config.processed_mailbox,
        "rejected": config.rejected_mailbox,
        "failed": config.failed_mailbox,
        "allowed_senders": sorted(config.allowed_senders),
        "default_agent": config.default_agent,
        "lead_agent": config.lead_agent,
        "clerk_agent": config.clerk_agent,
        "poll_seconds": config.poll_seconds,
        "max_per_poll": config.max_per_poll,
        "ssl": config.use_ssl,
        "require_auth": config.require_auth,
        "peer_senders": sorted(config.peer_senders),
    }


def summary(conn, settings: Settings) -> dict:
    """Non-secret email/outbox state for the CLI and dashboard."""
    info = describe(settings)
    email_counts = {
        row["status"]: int(row["n"])
        for row in conn.execute("SELECT status, COUNT(*) AS n FROM email_messages GROUP BY status")
    }
    outbox_counts = {
        row["status"]: int(row["n"])
        for row in conn.execute("SELECT status, COUNT(*) AS n FROM outbox GROUP BY status")
    }
    recent = [
        {
            "message_id": row["message_id"],
            "agent_message_id": row["agent_message_id"],
            "sender": row["sender"],
            "subject": row["subject"],
            "status": row["status"],
            "created_at": row["created_at"],
        }
        for row in conn.execute(
            "SELECT message_id, agent_message_id, sender, subject, status, created_at "
            "FROM email_messages ORDER BY created_at DESC LIMIT 20"
        )
    ]
    last_poll = conn.execute(
        "SELECT ts FROM audit WHERE action = 'email.poll' ORDER BY ts DESC LIMIT 1"
    ).fetchone()
    return {
        **info,
        "email_counts": email_counts,
        "outbox_counts": outbox_counts,
        "last_poll": last_poll["ts"] if last_poll else None,
        "recent": recent,
    }


def answer_info(conn, settings: Settings, org: Org, parsed: dict) -> dict | None:
    """Public wrapper used by tests/tools."""
    return email_info.answer(conn, settings, org, parsed)


class _TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag.lower() in {"script", "style"}:
            self._skip += 1
        elif tag.lower() in {"br", "p", "div", "li", "tr", "h1", "h2", "h3"}:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag.lower() in {"script", "style"} and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def _html_to_text(value: str) -> str:
    parser = _TextExtractor()
    try:
        parser.feed(value)
    except Exception:
        return html.unescape(re.sub(r"<[^>]+>", " ", value))
    return html.unescape("".join(parser.parts))


def _decode_header(value: str | None) -> str:
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value)))
    except Exception:
        return value


def _part_text(part) -> str:
    try:
        raw = part.get_payload(decode=True)
    except Exception:
        raw = None
    charset = part.get_content_charset() or "utf-8"
    if raw is None:
        return str(part.get_payload() or "")
    try:
        return raw.decode(charset, errors="replace")
    except LookupError:
        return raw.decode("utf-8", errors="replace")


def _body_and_attachments(message) -> tuple[str, list[str], list[dict], list[dict]]:
    plain: list[str] = []
    rich: list[str] = []
    names: list[str] = []
    parts: list[dict] = []
    snapshot_parts: list[dict] = []
    for part in message.walk():
        if part.is_multipart():
            continue
        disposition = (part.get("Content-Disposition") or "").lower()
        filename = part.get_filename()
        if filename or "attachment" in disposition:
            name = _decode_header(filename) if filename else f"attachment-{len(parts) + 1}"
            try:
                payload = part.get_payload(decode=True) or b""
            except Exception:
                payload = b""
            record = {
                "filename": name,
                "content_type": part.get_content_type(),
                "payload": payload,
            }
            # Snapshot protocol parts are diverted before general attachment
            # validation so human-mail rules stay unchanged and snapshot bytes
            # never land in inbox/attachments.
            if filename and snapshot_store.is_snapshot_part(name):
                snapshot_parts.append(record)
                continue
            names.append(name)
            parts.append(record)
            continue
        content_type = part.get_content_type()
        if content_type == "text/plain":
            plain.append(_part_text(part))
        elif content_type == "text/html":
            rich.append(_html_to_text(_part_text(part)))
    body = "\n".join(plain).strip() if plain else "\n".join(rich).strip()
    if names:
        body += "\n\n[attachments: " + ", ".join(names) + "]"
    return body[:100_000], names, parts, snapshot_parts


def _clean_subject(subject: str) -> str:
    value = re.sub(r"^\s*((re|fw|fwd)\s*:\s*)+", "", subject or "", flags=re.IGNORECASE)
    value = re.sub(r"^\s*\[agents\]\s*", "", value, flags=re.IGNORECASE)
    value = re.sub(r"^\s*\[\s*[A-Za-z0-9_-]+\s*\]\s*", "", value)
    return value.strip() or "(no subject)"


def _ids(value: str | None) -> list[str]:
    return re.findall(r"<[^>]+>", value or "") or ([value.strip()] if value and value.strip() else [])


def _auth_ok(message) -> bool | None:
    headers = message.get_all("Authentication-Results") or []
    if not headers:
        return None
    value = " ".join(str(item).lower() for item in headers)
    if "dmarc=pass" in value:
        return True
    return "dkim=pass" in value and "spf=pass" in value


def _route_agent(subject: str, body: str, headers, agents: set[str], default: str) -> str:
    header = (headers.get("X-Agents-Agent") or "").strip().lower()
    if header in agents:
        return header
    for line in body.splitlines()[:20]:
        match = re.match(r"^\s*(?:agent|to)\s*:\s*([A-Za-z0-9_-]+)\s*$", line)
        if match and match.group(1).lower() in agents:
            return match.group(1).lower()
        match = re.match(r"^\s*@([A-Za-z0-9_-]+)\s*$", line)
        if match and match.group(1).lower() in agents:
            return match.group(1).lower()
    cleaned = re.sub(r"^\s*((re|fw|fwd)\s*:\s*)+", "", subject or "", flags=re.IGNORECASE)
    match = re.match(r"^\s*\[\s*([A-Za-z0-9_-]+)\s*\]", cleaned)
    if match and match.group(1).lower() in agents:
        return match.group(1).lower()
    match = re.match(r"^\s*([A-Za-z0-9_-]+)\s*:", cleaned)
    if match and match.group(1).lower() in agents:
        return match.group(1).lower()
    return default if default in agents else "main"


def _metadata(body: str, org: Org) -> dict:
    meta = {"type": "task", "project": None, "priority": "normal"}
    for line in body.splitlines()[:30]:
        match = re.match(r"^\s*(type|project|priority)\s*:\s*(\S+)\s*$", line, re.IGNORECASE)
        if not match:
            continue
        key, value = match.group(1).lower(), match.group(2).strip()
        if key == "type" and value.lower() in MESSAGE_TYPES:
            meta["type"] = value.lower()
        elif key == "priority" and value.lower() in PRIORITIES:
            meta["priority"] = value.lower()
        elif key == "project" and value in org.projects:
            meta["project"] = value
    return meta


def _kind(subject: str, body: str, headers, *, is_reply: bool) -> str:
    header = (headers.get("X-Agents-Kind") or "").strip().lower()
    if header in KIND_ALIASES:
        return KIND_ALIASES[header]
    for line in body.splitlines()[:30]:
        match = re.match(r"^\s*kind\s*:\s*(\S+)\s*$", line, re.IGNORECASE)
        if match:
            return KIND_ALIASES.get(match.group(1).lower(), "action")
    match = TAG_RE.match(subject or "")
    if match:
        return KIND_ALIASES.get(match.group(1).lower(), "action")
    return "reply" if is_reply else "action"


def _expects(kind: str, body: str, headers) -> bool:
    header = (headers.get("X-Agents-Expects") or "").strip().lower()
    if header in {"reply", "yes", "true", "1"}:
        return True
    if header in {"none", "no", "false", "0"}:
        return False
    for line in body.splitlines()[:30]:
        match = re.match(r"^\s*expects\s*:\s*(\S+)\s*$", line, re.IGNORECASE)
        if match:
            return match.group(1).lower() in {"reply", "yes", "true", "1"}
    return kind in {"action", "info", "steer", "project"}


def _origin_site(settings: Settings, sender: str, message) -> str | None:
    """Which site sent this mail: a configured peer, or this site itself."""
    try:
        site = location.load(settings)
    except location.LocationError:
        return None
    for name, address in site.peers.items():
        if address.lower() == sender:
            return name
    # X-Agents-Location naming this site is *local* mail (self-relayed), never a
    # peer origin: returning the local name would mark it untrusted and park it.
    return None


# Headers a mailer puts above the human-readable part of a notification.
_NOTICE_PREAMBLE_KEYS = {
    "agent",
    "status",
    "subject",
    "ticket",
    "when",
    "kind",
    "target",
    "project",
    "priority",
    "type",
    "from",
    "to",
    "received",
}


def _ack_notice_text(body: str) -> str | None:
    """First meaningful line of the body, skipping notification headers."""
    lines = [line.strip() for line in (body or "").splitlines()]
    index = 0
    while index < len(lines):
        line = lines[index]
        if not line:
            index += 1
            continue
        key = line.split(":", 1)[0].strip().lower()
        if ":" in line and key in _NOTICE_PREAMBLE_KEYS:
            index += 1
            continue
        if line.upper() == "SUMMARY":
            index += 1
            continue
        return line
    return None


def _is_peer_ack_notice(parsed: dict, config: ImapConfig) -> bool:
    """A peer's automatic ``[ACK]`` receipt asks for nothing: never queue it.

    Replying to one produces another ACK, so these are recorded as
    notifications and dropped instead of becoming an agent run.
    """
    if parsed["sender"] not in config.peer_senders:
        return False
    # Mailers sometimes put headers above the receipt, so look at the first
    # meaningful line rather than requiring the body to start with the tag.
    first = _ack_notice_text(parsed.get("body", ""))
    if first:
        match = TAG_RE.match(first)
        if match and match.group(1).lower() == "ack":
            return True
    if parsed.get("kind") != "ack":
        return False
    match = TAG_RE.match(parsed.get("subject_raw") or "")
    return bool(match and match.group(1).lower() == "ack")


def parse_message(raw: bytes, *, settings: Settings, org: Org) -> dict:
    message = message_from_bytes(raw, policy=policy.default)
    config = load_config(settings)
    if config is None:
        raise EmailIntakeError("email intake is not configured")
    sender = parseaddr(_decode_header(message.get("From")))[1].strip().lower()
    recipients = _decode_header(message.get("To")) or ""
    subject_raw = _decode_header(message.get("Subject"))
    body, attachment_names, attachment_parts, snapshot_parts = _body_and_attachments(message)
    received_at = db.iso()
    date_header = message.get("Date")
    if date_header:
        try:
            received_at = db.iso(parsedate_to_datetime(date_header))
        except (TypeError, ValueError):
            pass
    message_id = (message.get("Message-ID") or "").strip()
    if not message_id:
        message_id = f"<generated-{hashlib.sha256(raw).hexdigest()[:32]}@agents.local>"
    agents = set(org.agents)
    meta = _metadata(body, org)
    default_agent = config.default_agent
    if meta["type"] == "artifact" or ARTIFACT_TAG_RE.match(subject_raw or ""):
        # One-off artifacts have no project; generalist runs them. An explicit
        # ``agent:``/``to:`` line still wins inside _route_agent.
        default_agent = "generalist"
    target = _route_agent(subject_raw, body, message, agents, default_agent)
    in_reply_to = (message.get("In-Reply-To") or "").strip()
    references = _ids(message.get("References")) + _ids(in_reply_to)
    kind = _kind(subject_raw, body, message, is_reply=bool(in_reply_to or references))
    explicit_type = meta["type"] != "task"
    message_type = meta["type"] if explicit_type else KIND_TYPES.get(kind, meta["type"])
    origin = _origin_site(settings, sender, message)
    auth_ok = _auth_ok(message)
    # Local = allowlisted human mail that peers cannot spoof (no peer origin,
    # no explicit auth failure). Everything else is data, not instructions.
    # ingest() already drops non-allowlisted senders; the allowlist check stays
    # here so parse-only/dry-run paths cannot mark external mail trusted.
    trusted = origin is None and auth_ok is not False and sender in config.allowed_senders
    provenance = untrusted.provenance(trusted, site=origin, sender=sender, auth_ok=auth_ok)
    return {
        "message_id": message_id,
        "sender": sender,
        "recipients": recipients,
        "subject_raw": subject_raw,
        "subject": _clean_subject(subject_raw),
        "body": body,
        "attachments": attachment_names,
        "attachment_parts": attachment_parts,
        "snapshot_parts": snapshot_parts,
        "received_at": received_at,
        "target": target,
        "kind": kind,
        "expects_reply": _expects(kind, body, message),
        "type": message_type,
        "project": meta["project"],
        "priority": meta["priority"],
        "references": references,
        "in_reply_to": in_reply_to,
        "auto_submitted": (message.get("Auto-Submitted") or "").strip().lower(),
        "auth_ok": auth_ok,
        "origin_site": origin,
        "provenance": provenance,
    }


def _prior_thread(conn, parsed: dict):
    # In-Reply-To names the message actually being answered; References is the
    # whole chain, oldest first, so it must only be a fallback.
    candidates = [parsed["in_reply_to"], *reversed(parsed["references"])]
    seen: set[str] = set()
    for ref in candidates:
        if not ref or ref in seen:
            continue
        seen.add(ref)
        row = conn.execute("SELECT * FROM email_messages WHERE message_id = ?", (ref,)).fetchone()
        if row is not None:
            return row
    return None


def _record(
    conn,
    parsed: dict,
    *,
    thread_root_id: str,
    agent_message_id: str,
    reply_to: str | None,
    status: str,
    error: str | None = None,
) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO email_messages("
        "message_id, thread_root_id, reply_to, agent_message_id, sender, recipient, "
        "subject, received_at, status, error, created_at"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            parsed["message_id"],
            thread_root_id,
            reply_to,
            agent_message_id,
            parsed["sender"],
            parsed["target"],
            parsed["subject"],
            parsed["received_at"],
            status,
            error,
            db.iso(),
        ),
    )


def _queue_reply(
    conn,
    settings: Settings,
    parsed: dict,
    *,
    subject: str,
    body: str,
    kind: str = "info",
    idempotency_key: str | None = None,
):
    return outbox.enqueue(
        conn,
        settings,
        kind=kind,
        agent="main",
        subject=subject,
        body=body,
        to=[parsed["sender"]],
        in_reply_to=parsed["message_id"],
        references=parsed["references"],
        idempotency_key=idempotency_key,
    )


def _project_intake(conn, settings: Settings, org: Org, parsed: dict) -> dict | None:
    """Handle ``[PROJECT] investigate <path>``; return a blocked reply or None."""
    text = f"{parsed.get('subject', '')}\n{parsed.get('body', '')}"
    match = re.search(r"(?:investigate|start|create)\s+(.+?)\s*$", text, re.IGNORECASE | re.MULTILINE)
    if not match:
        return None
    raw_path = match.group(1).strip().strip("\"'`")
    path = Path(raw_path).expanduser()
    if not path.is_dir():
        return {
            "status": "blocked",
            "body": (
                f"[BLOCKED] Project intake\n\n"
                f"Path not found or not a directory: {raw_path}\n"
                "Send a corrected [PROJECT] investigate <path> request."
            ),
        }
    resolved = path.resolve()
    body = f"""Project intake request.

Path: {resolved}
Requested by: {parsed['sender']}

Investigate this folder as a candidate project:
1. Confirm it is a git repository and identify its remote, default branch and current state.
2. Identify language, package manager, test/build commands, CI, license and documentation.
3. Check for secrets, generated files, large assets and untrusted hooks/config.
4. Write a short assessment under projects/<slug>/notes/ (create the directory).
5. Do not register or modify the checkout. Propose the exact `system/config/org.json`
   project entry: slug, repo, path, lead, contributors, merge_policy, allow/deny,
   worktrees and branch_prefix.
6. Return the proposal and the one human approval needed, or explain why it is unsuitable.

Do not merge, push, or change the folder's remotes.
"""
    return {
        "status": "accepted",
        "body": body,
        "path": str(resolved),
        "target": "main",
    }


def _resolve_message(conn, ticket: str):
    ticket = (ticket or "").strip()
    if not ticket:
        return None
    return conn.execute(
        "SELECT * FROM messages WHERE id = ? OR id LIKE ? ORDER BY created_at DESC LIMIT 1",
        (ticket, ticket + "%"),
    ).fetchone()


def _control(conn, settings: Settings, parsed: dict) -> dict | None:
    """Handle [STEER]/[CANCEL]/[RETRY] <ticket> before they reach an agent."""
    subject_raw = re.sub(r"[\[\]]", " ", parsed.get("subject_raw") or parsed.get("subject", ""))
    text = f"{subject_raw}\n{parsed.get('body', '')}"
    match = re.search(
        r"\b(steer|cancel|retry)\b\s+(msg_[A-Za-z0-9_]+)\b\s*(.*)",
        text,
        re.IGNORECASE | re.DOTALL,
    )
    if not match:
        return None
    command, ticket, instruction = match.group(1).lower(), match.group(2), match.group(3).strip()
    row = _resolve_message(conn, ticket)
    if row is None:
        return {"status": "blocked", "body": f"[BLOCKED] Unknown ticket {ticket}."}
    message_id = row["id"]
    if command == "retry":
        if row["state"] in {"failed", "dead", "needs_input", "cancelled"}:
            requeue(conn, message_id)
            db.audit(conn, "email", "email.control.retry", message_id, {"ticket": ticket})
            return {"status": "answered", "body": f"[INFO] Retried ticket {message_id} ({row['recipient']})."}
        return {
            "status": "answered",
            "body": f"[INFO] Ticket {message_id} is {row['state']}; retry only applies to failed, dead, needs_input or cancelled work.",
        }
    if command == "cancel":
        run = conn.execute(
            "SELECT id, pid FROM runs WHERE message_id = ? AND status = 'running' ORDER BY started_at DESC LIMIT 1",
            (message_id,),
        ).fetchone()
        if run is None:
            return {"status": "answered", "body": f"[INFO] Ticket {message_id} has no running run to cancel."}
        conn.execute(
            "UPDATE steering SET state = 'dropped' WHERE run_id = ? AND state IN ('pending','delivering')",
            (run["id"],),
        )
        if run["pid"]:
            try:
                runner.terminate_process(int(run["pid"]))
            except OSError as exc:
                return {"status": "blocked", "body": f"[BLOCKED] Could not cancel {message_id}: {exc}"}
        set_state(conn, message_id, "cancelled", actor="email", reason="operator-email", code="operator")
        db.audit(conn, "email", "email.control.cancel", message_id, {"run": run["id"]})
        return {"status": "answered", "body": f"[INFO] Cancel signal sent for ticket {message_id}."}
    if command == "steer":
        if not instruction:
            return {"status": "blocked", "body": f"[BLOCKED] Steer {message_id} needs an instruction after the ticket."}
        run = conn.execute(
            "SELECT id FROM runs WHERE message_id = ? AND status = 'running' AND mode = 'acp' "
            "ORDER BY started_at DESC LIMIT 1",
            (message_id,),
        ).fetchone()
        if run is None:
            return {
                "status": "answered",
                "body": f"[INFO] Ticket {message_id} is not running an ACP session; reply to its thread or send [ACTION] instead.",
            }
        conn.execute(
            "INSERT INTO steering(run_id, message_id, actor, text, state, created_at) "
            "VALUES (?, ?, 'email', ?, 'pending', ?)",
            (run["id"], message_id, instruction[:8000], db.iso()),
        )
        db.audit(conn, "email", "email.control.steer", message_id, {"run": run["id"]})
        return {"status": "answered", "body": f"[INFO] Steering ticket {message_id}."}
    return None


AUTOMATED_SUBJECT_TAGS = frozenset({"ACK", "DONE", "INFO", "BLOCKED", "FAILED", "ESCALATION"})
_REPLY_PREFIX_RE = re.compile(r"^\s*((re|fw|fwd)\s*:\s*)+", re.IGNORECASE)
_SUBJECT_TAG_RE = re.compile(r"^\s*\[\s*([A-Za-z0-9_-]+)\s*\]")


def _automated_subject_tag(parsed: dict) -> str | None:
    """Protocol tag on the inbound subject, ignoring Re:/Fwd: prefixes."""
    subject = _REPLY_PREFIX_RE.sub("", parsed.get("subject_raw") or parsed.get("subject") or "")
    match = _SUBJECT_TAG_RE.match(subject)
    if match and match.group(1).upper() in AUTOMATED_SUBJECT_TAGS:
        return match.group(1).upper()
    return None


def _ack_suppression(parsed: dict) -> str | None:
    """Why this inbound must not be auto-ACKed, or None for human mail.

    Auto-ACKing automated mail makes two sites ACK each other forever: an ACK
    is parsed as a fresh action because its body carries ``Kind: action``.
    """
    tag = _automated_subject_tag(parsed)
    if tag:
        return f"protocol tag [{tag}]"
    if parsed.get("origin_site"):
        return f"peer site {parsed['origin_site']}"
    if parsed.get("auto_submitted") not in {None, "", "no"}:
        return "auto-submitted header"
    return None


def _queue_ack(conn, settings: Settings, parsed: dict, agent_message_id: str, root_id: str | None) -> str | None:
    if parsed.get("kind") not in {"action", "project", "steer"} or not parsed.get("expects_reply", True):
        return None
    reason = _ack_suppression(parsed)
    if reason:
        print(
            f"skipped ACK (automated sender): {parsed['message_id']} from {parsed.get('sender')} ({reason})",
            file=sys.stderr,
        )
        db.audit(
            conn,
            "email",
            "email.ack.skipped",
            parsed["message_id"],
            {"reason": reason, "sender": parsed.get("sender")},
        )
        return None
    body = (
        f"[ACK] {agent_message_id}\n\n"
        f"Received: {parsed['subject']}\n"
        f"Kind: {parsed.get('kind', 'action')}\n"
        f"Target: {parsed['target']}\n\n"
        "The request is queued. Reply to this email to steer the work; "
        "the final result will be [DONE], [INFO], or [BLOCKED] with the ticket id.\n"
    )
    item = outbox.enqueue(
        conn,
        settings,
        kind="ack",
        agent=parsed["target"],
        subject=reply_subject("ACK", agent_message_id, parsed["subject"]),
        body=body,
        to=[parsed["sender"]],
        agent_message_id=agent_message_id,
        root_id=root_id or agent_message_id,
        in_reply_to=parsed["message_id"],
        references=parsed["references"],
        idempotency_key=f"email-ack:{parsed['message_id']}",
    )
    return item.id if item is not None else None


def ingest(
    conn,
    settings: Settings,
    org: Org,
    parsed: dict,
    mailbox: Mailbox | None = None,
    *,
    dry_run: bool = False,
) -> dict:
    config = load_config(settings)
    if config is None:
        raise EmailIntakeError("email intake is not configured")
    sender = parsed["sender"]
    base = {
        "message_id": parsed["message_id"],
        "sender": sender,
        "target": parsed["target"],
        "subject": parsed["subject"],
        "kind": parsed.get("kind", "action"),
        "expects_reply": parsed.get("expects_reply", True),
    }
    if not sender or sender not in config.allowed_senders:
        if not dry_run:
            _record(
                conn,
                parsed,
                thread_root_id=parsed["message_id"],
                agent_message_id="",
                reply_to=None,
                status="rejected",
                error="sender not allowed",
            )
            db.audit(conn, "email", "email.rejected", parsed["message_id"], {"sender": sender})
        return {**base, "status": "rejected"}
    if sender in config.ignored_senders:
        if not dry_run:
            _record(
                conn,
                parsed,
                thread_root_id=parsed["message_id"],
                agent_message_id="",
                reply_to=None,
                status="ignored",
                error="ignored sender",
            )
        return {**base, "status": "ignored"}
    if parsed["auto_submitted"] not in {"", "no"}:
        if not dry_run:
            _record(
                conn,
                parsed,
                thread_root_id=parsed["message_id"],
                agent_message_id="",
                reply_to=None,
                status="ignored",
                error="auto-submitted",
            )
        return {**base, "status": "ignored"}

    # A peer address is trusted by configuration, so a spoofed From: must not
    # ride on that trust: peer mail always has to authenticate.
    needs_auth = config.require_auth or sender in config.peer_senders
    if needs_auth and parsed.get("auth_ok") is not True:
        if not dry_run:
            _record(
                conn,
                parsed,
                thread_root_id=parsed["message_id"],
                agent_message_id="",
                reply_to=None,
                status="rejected",
                error="email authentication failed",
            )
            db.audit(
                conn,
                "email",
                "email.rejected",
                parsed["message_id"],
                {"sender": sender, "reason": "authentication failed"},
            )
        return {**base, "status": "rejected", "error": "email authentication failed"}

    # Peer snapshot parts are protocol, not agent work: store them opaquely and
    # never queue or restore anything automatically. The sender/auth check above
    # has already run; snapshot_store checks peer identity again defensively.
    if parsed.get("snapshot_parts"):
        if dry_run:
            return {**base, "status": "would_snapshot"}
        outcome = snapshot_store.ingest_inbound(conn, settings, parsed)
        status = outcome["status"]
        _record(
            conn,
            parsed,
            thread_root_id=parsed["message_id"],
            agent_message_id="",
            reply_to=None,
            status=status,
            error=outcome.get("error"),
        )
        db.audit(
            conn,
            "email",
            "email.snapshot",
            parsed["message_id"],
            {
                "status": status,
                "kind": outcome.get("kind"),
                "snapshot_id": outcome.get("snapshot_id"),
                "error": outcome.get("error"),
            },
        )
        return {**base, "status": status, "snapshot": outcome}

    # Attachments are persisted only for accepted senders, before routing or
    # reply handling, and the note is appended to the body the run receives.
    if not dry_run and parsed.get("attachment_parts"):
        records = attachments_mod.save_inbound(settings, conn, parsed)
        parsed = {
            **parsed,
            "attachments": records,
            "body": parsed["body"] + attachments_mod.run_note(records),
        }
        base = {**base, "attachments": len(records)}
        db.audit(
            conn,
            "email",
            "email.attachments",
            parsed["message_id"],
            {
                "accepted": sum(1 for item in records if item["status"] == "accepted"),
                "rejected": sum(1 for item in records if item["status"] == "rejected"),
            },
        )

    # A sender may keep ``[loopback]`` in front of the routing tags
    # ("[agents] [office] [loopback] ..."), and ``_clean_subject`` moves it back
    # to the front. Neither form alone covers both wire shapes, so check the
    # raw subject first and fall back to the cleaned one. Some peers drop the
    # prefix entirely (``office ping <token>``) or put it on the first body
    # line, so both of those count too.
    loopback_subject = next(
        (
            value
            for value in (parsed.get("subject_raw"), parsed.get("subject"))
            if loopback.is_ping(value)
        ),
        None,
    )
    if loopback_subject is None:
        loopback_subject = loopback.first_line_body_subject(parsed.get("body"))
    if loopback_subject is not None:
        if dry_run:
            return {**base, "status": "would_loopback"}
        loopback.record_receipt(
            conn,
            peer=sender,
            message_id=parsed["message_id"],
            subject=loopback_subject,
            received_at=parsed["received_at"],
        )
        _record(
            conn,
            parsed,
            thread_root_id=parsed["message_id"],
            agent_message_id="",
            reply_to=None,
            status="loopback",
        )
        echo = loopback.echo_ping(
            conn,
            settings,
            peer=sender,
            message_id=parsed["message_id"],
            subject=loopback_subject,
        )
        return {
            **base,
            "status": "loopback",
            "kind": "loopback",
            "echo": echo.id if echo else None,
        }


    if _is_peer_ack_notice(parsed, config):
        if dry_run:
            return {**base, "status": "would_notify"}
        _record(
            conn,
            parsed,
            thread_root_id=parsed["message_id"],
            agent_message_id="",
            reply_to=None,
            status="notification",
        )
        db.audit(
            conn,
            "email",
            "email.notification",
            parsed["message_id"],
            {"kind": parsed.get("kind"), "reason": "peer ack receipt"},
        )
        return {**base, "status": "notification"}

    if parsed.get("kind") == "info":
        answer = email_info.answer(conn, settings, org, parsed)
        if answer is not None:
            if dry_run:
                return {**base, "status": "would_answer", "info_command": answer["command"]}
            _record(
                conn,
                parsed,
                thread_root_id=parsed["message_id"],
                agent_message_id="",
                reply_to=None,
                status="answered",
            )
            item = _queue_reply(
                conn,
                settings,
                parsed,
                subject=reply_subject("INFO", None, parsed["subject"]),
                body=answer["body"],
                kind="info",
                idempotency_key=f"email-info:{parsed['message_id']}",
            )
            db.audit(
                conn,
                "email",
                "email.answered",
                parsed["message_id"],
                {"command": answer["command"], "outbox": item.id if item else None},
            )
            return {
                **base,
                "status": "answered",
                "info_command": answer["command"],
                "outbox": item.id if item else None,
            }

    if parsed.get("kind") == "info" and config.clerk_agent in org.agents:
        parsed = {**parsed, "target": config.clerk_agent}
        base = {**base, "target": config.clerk_agent}

    if parsed.get("kind") in {"steer", "cancel", "retry"}:
        control = _control(conn, settings, parsed)
        if control is not None:
            if dry_run:
                return {**base, "status": "would_answer", "control": control["body"]}
            status = "blocked" if control["status"] == "blocked" else "answered"
            _record(
                conn,
                parsed,
                thread_root_id=parsed["message_id"],
                agent_message_id="",
                reply_to=None,
                status=status,
            )
            item = _queue_reply(
                conn,
                settings,
                parsed,
                subject=reply_subject(status.upper(), None, parsed["subject"]),
                body=control["body"],
                kind=status,
                idempotency_key=f"email-control:{parsed['message_id']}",
            )
            db.audit(
                conn,
                "email",
                "email.control",
                parsed["message_id"],
                {"kind": parsed["kind"], "status": status, "outbox": item.id if item else None},
            )
            return {**base, "status": status, "control": control["body"], "outbox": item.id if item else None}

    if parsed.get("kind") == "project":
        intake = _project_intake(conn, settings, org, parsed)
        if intake is not None:
            if intake["status"] == "blocked":
                if not dry_run:
                    _record(
                        conn,
                        parsed,
                        thread_root_id=parsed["message_id"],
                        agent_message_id="",
                        reply_to=None,
                        status="blocked",
                    )
                    item = _queue_reply(
                        conn,
                        settings,
                        parsed,
                        subject=reply_subject("BLOCKED", None, parsed["subject"]),
                        body=intake["body"],
                        kind="blocked",
                        idempotency_key=f"email-project-blocked:{parsed['message_id']}",
                    )
                    db.audit(
                        conn,
                        "email",
                        "email.blocked",
                        parsed["message_id"],
                        {"reason": intake["body"], "outbox": item.id if item else None},
                    )
                return {**base, "status": "blocked", "reason": intake["body"]}
            parsed = {
                **parsed,
                "target": intake.get("target", "main"),
                "body": intake["body"],
                "project_intake_path": intake["path"],
            }
            base = {**base, "target": parsed["target"]}
            if dry_run:
                return {**base, "status": "would_enqueue", "project": intake["path"]}

    prior = _prior_thread(conn, parsed)
    reply_to = prior["agent_message_id"] if prior else None
    root_id = prior["thread_root_id"] if prior else None
    session_id = None
    if reply_to:
        # A human answering an agent's question is always handled by the lead,
        # so a stalled worker cannot swallow the unblock.
        if config.lead_agent in org.agents:
            parsed = {**parsed, "target": config.lead_agent}
            base = {**base, "target": config.lead_agent}
        row = conn.execute(
            "SELECT recipient, session_id FROM messages WHERE id = ?", (reply_to,)
        ).fetchone()
        # A stored session id belongs to the run that owned the prior message.
        # Resuming it from another agent's process fails with SessionInUseError,
        # so carry it only when the reply stays with the same owner; the thread
        # identity always carries over.
        if row is not None and row["recipient"] == parsed["target"]:
            session_id = row["session_id"]

    if dry_run:
        return {
            **base,
            "status": "would_enqueue",
            "reply_to": reply_to,
            "root_id": root_id,
            "type": parsed["type"],
            "expects_reply": parsed.get("expects_reply", True),
        }

    provenance = parsed.get("provenance")
    if provenance is None:
        # Relays and focused callers can hand ingest() a parsed dict that never
        # went through parse_message. Derive the same marker rather than
        # crashing, and keep peer mail untrusted either way.
        trusted = (
            not parsed.get("origin_site")
            and parsed.get("auth_ok") is not False
            and sender in config.allowed_senders
        )
        provenance = untrusted.provenance(
            trusted,
            site=parsed.get("origin_site"),
            sender=sender,
            auth_ok=parsed.get("auth_ok"),
        )

    envelope = Envelope.from_dict(
        {
            "to": parsed["target"],
            "from": sender,
            "type": parsed["type"],
            "subject": parsed["subject"],
            "body": parsed["body"],
            "project": parsed["project"],
            "priority": parsed["priority"],
            "idempotency_key": f"email:{parsed['message_id']}",
            "refs": {
                "provenance": provenance,
                "email": {
                    "message_id": parsed["message_id"],
                    "received_at": parsed["received_at"],
                    "attachments": parsed["attachments"],
                    **(
                        {"origin_site": parsed["origin_site"]}
                        if parsed.get("origin_site")
                        else {}
                    ),
                },
                **(
                    {"project_intake": {"path": parsed["project_intake_path"]}}
                    if parsed.get("project_intake_path")
                    else {}
                ),
            },
            "root_id": root_id,
            "reply_to": reply_to,
            "session_id": session_id,
            "expects_reply": parsed.get("expects_reply", True),
        }
    )
    envelope.finalize()
    try:
        agent_message_id = enqueue(conn, envelope, mailbox, org=org)
    except Exception as exc:
        _record(
            conn,
            parsed,
            thread_root_id=root_id or envelope.root_id or parsed["message_id"],
            agent_message_id="",
            reply_to=reply_to,
            status="failed",
            error=str(exc),
        )
        db.audit(conn, "email", "email.failed", parsed["message_id"], {"error": str(exc)})
        return {**base, "status": "failed", "error": str(exc)}
    _record(
        conn,
        parsed,
        thread_root_id=root_id or envelope.root_id or parsed["message_id"],
        agent_message_id=agent_message_id,
        reply_to=reply_to,
        status="accepted",
    )
    steered = _steer_running(conn, reply_to, parsed, sender) if reply_to else False
    ack = _queue_ack(conn, settings, parsed, agent_message_id, root_id)
    db.audit(
        conn,
        "email",
        "email.accepted",
        parsed["message_id"],
        {
            "to": parsed["target"],
            "message": agent_message_id,
            "reply_to": reply_to,
            "steered": steered,
            "kind": parsed.get("kind"),
            "expects_reply": parsed.get("expects_reply", True),
            "ack": ack,
        },
    )
    return {
        **base,
        "status": "accepted",
        "agent_message_id": agent_message_id,
        "steered": steered,
        "ack": ack,
    }


def _steer_running(conn, agent_message_id: str, parsed: dict, sender: str) -> bool:
    """Deliver a reply into a still-running ACP session instead of waiting.

    The queued message stays as the durable record; the steer makes the answer
    land mid-turn so the agent can act on it immediately.
    """
    row = conn.execute(
        "SELECT r.id FROM runs r WHERE r.message_id = ? AND r.status = 'running' AND r.mode = 'acp' "
        "ORDER BY r.started_at DESC LIMIT 1",
        (agent_message_id,),
    ).fetchone()
    if row is None:
        return False
    text = f"Reply from {sender} to your question:\n\n{parsed['body']}".strip()[:8000]
    conn.execute(
        "INSERT INTO steering(run_id, message_id, actor, text, state, created_at) "
        "VALUES (?, ?, 'email', ?, 'pending', ?)",
        (row["id"], agent_message_id, text, db.iso()),
    )
    db.audit(conn, "email", "email.steer", parsed["message_id"], {"run": row["id"]})
    return True


# ---------------------------------------------------------------------------
# IMAP plumbing
# ---------------------------------------------------------------------------


def _connect(config: ImapConfig) -> imaplib.IMAP4:
    try:
        if config.use_ssl:
            client: imaplib.IMAP4 = imaplib.IMAP4_SSL(config.host, config.port, timeout=NETWORK_TIMEOUT)
        else:
            client = imaplib.IMAP4(config.host, config.port, timeout=NETWORK_TIMEOUT)
        client.login(config.user, config.password)
        return client
    except imaplib.IMAP4.error as exc:
        raise EmailIntakeError(
            f"IMAP login failed for {config.user} at {config.host}: {exc}. "
            "Check that IMAP is enabled and the password is an app password."
        ) from exc
    except OSError as exc:
        raise EmailIntakeError(f"IMAP connection failed ({config.host}:{config.port}): {exc}") from exc


def _ensure_mailbox(client: imaplib.IMAP4, name: str) -> None:
    if not name:
        return
    parts = name.split("/")
    current = ""
    for part in parts:
        current = f"{current}/{part}" if current else part
        try:
            client.create(f'"{current}"')
        except imaplib.IMAP4.error:
            pass  # already exists, or the server rejects the create; MOVE reports later


def _move(client: imaplib.IMAP4, uid: str, destination: str) -> bool:
    if not destination:
        client.uid("STORE", uid, "+FLAGS", "(\\Seen)")
        return True
    _ensure_mailbox(client, destination)
    try:
        status, _ = client.uid("MOVE", uid, f'"{destination}"')
        if status == "OK":
            return True
    except imaplib.IMAP4.error:
        pass
    try:
        client.uid("COPY", uid, f'"{destination}"')
        client.uid("STORE", uid, "+FLAGS", "(\\Deleted)")
        try:
            client.uid("EXPUNGE", uid)
        except imaplib.IMAP4.error:
            client.expunge()
        return True
    except imaplib.IMAP4.error as exc:
        print(f"email archive failed ({destination}): {exc}", file=sys.stderr)
        try:
            client.uid("STORE", uid, "+FLAGS", "(\\Seen)")
        except imaplib.IMAP4.error:
            pass
        return False


def poll(
    conn,
    settings: Settings,
    org: Org,
    mailbox: Mailbox | None = None,
    *,
    limit: int | None = None,
    dry_run: bool = False,
) -> dict:
    config = load_config(settings)
    if config is None:
        raise EmailIntakeError("email intake is not configured")
    limit = max(1, int(limit or config.max_per_poll))
    client = _connect(config)
    results = {
        "configured": True,
        "host": config.host,
        "mailbox": config.mailbox,
        "dry_run": dry_run,
        "scanned": 0,
        "accepted": 0,
        "answered": 0,
        "rejected": 0,
        "ignored": 0,
        "notification": 0,
        "snapshot": 0,
        "snapshot_rejected": 0,
        "failed": 0,
        "items": [],
    }
    try:
        client.select(f'"{config.mailbox}"', readonly=False)
        status, data = client.uid("SEARCH", None, "UNSEEN")
        if status != "OK":
            raise EmailIntakeError(f"IMAP search failed: {data!r}")
        uids = (data[0] or b"").split()[:limit]
        for uid in uids:
            results["scanned"] += 1
            try:
                status, fetched = client.uid("FETCH", uid, "(BODY.PEEK[])")
                if status != "OK" or not fetched:
                    raise EmailIntakeError("IMAP fetch failed")
                raw = b""
                for item in fetched:
                    if isinstance(item, tuple) and len(item) >= 2:
                        raw = item[1]
                        break
                parsed = parse_message(raw, settings=settings, org=org)
                outcome = ingest(conn, settings, org, parsed, mailbox, dry_run=dry_run)
                key = outcome["status"].replace("would_enqueue", "accepted").replace("would_answer", "answered").replace("would_notify", "notification").replace("would_snapshot", "snapshot")
                results[key] = results.get(key, 0) + 1
                results["items"].append(outcome)
                if not dry_run:
                    if outcome["status"] in {
                        "accepted", "answered", "notification", "snapshot",
                    }:
                        _move(client, uid, config.processed_mailbox)
                    elif outcome["status"] in {"rejected", "ignored", "snapshot_rejected"}:
                        _move(client, uid, config.rejected_mailbox)
                    else:
                        _move(client, uid, config.failed_mailbox)
            except Exception as exc:
                results["failed"] += 1
                results["items"].append({"status": "failed", "error": str(exc)})
                if not dry_run:
                    _move(client, uid, config.failed_mailbox)
                db.audit(conn, "email", "email.failed", None, {"error": str(exc)})
    finally:
        try:
            client.logout()
        except Exception:
            pass
    return results
