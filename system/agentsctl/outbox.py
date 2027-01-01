"""Outbox: durable, host-delivered outbound email.

Agents run inside a sandbox without DNS or SMTP egress, so an agent can never
send mail itself. Instead every outbound message is *queued* here and the
supervisor (a host process with network access) drains the queue. That gives
one place to see, retry and audit everything the org sends.

Two kinds of mail share the queue:

* ``notification`` — supervisor-generated reports (needs_input, failed,
  escalation, report). These are queued automatically by ``runner``.
* ``reply`` — an agent answering a human, or a human answering an agent's
  question. Agents request these with ``agentsctl outbox send``.

Every queued message is recorded in ``email_messages`` with its outbound
``Message-ID`` *before* it is sent, so a human reply threads back to the agent
message (and Copilot session) that produced it even if delivery is retried.
"""

from __future__ import annotations

import json
import mimetypes
import re
import smtplib
import sys
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from pathlib import Path

from . import db, email_html, location
from .config import ConfigError, Settings
from .notifier import EmailConfig, load_email_config, parse_report

# Bounded so an SMTP regression fails fast instead of holding a worker slot.
NETWORK_TIMEOUT = 10.0

STATUSES = ("queued", "sending", "sent", "failed", "cancelled")
MAX_ATTEMPTS = 5
# Attachments are copied into the outbox at enqueue time so delivery never
# depends on a file that a later run (or a cleaned worktree) may have removed.
MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024
MAX_ATTACHMENTS_TOTAL_BYTES = 25 * 1024 * 1024

# Subject lint is advisory only: a bad subject is still sent, it just carries
# the reason so the sender (and the audit trail) can see it.
SUBJECT_MAX_CHARS = 78
_SUBJECT_PREFIX_RE = re.compile(r"^\s*\[[A-Za-z0-9][A-Za-z0-9 _./-]*\]")


def lint_subject(subject: str | None) -> dict:
    """Return ``{"ok": bool, "reasons": [str, ...]}`` for an outbound subject.

    Warn-only: callers must never refuse to send on a non-ok result.
    """
    text = (subject or "").strip()
    reasons: list[str] = []
    if not _SUBJECT_PREFIX_RE.match(text):
        reasons.append("missing subject prefix tag (e.g. '[SELF-IMPROVE]', '[PROJECT]')")
    if len(text) > SUBJECT_MAX_CHARS:
        reasons.append(f"subject is {len(text)} chars (max {SUBJECT_MAX_CHARS})")
    return {"ok": not reasons, "reasons": reasons}


@dataclass
class OutboxItem:
    id: str
    kind: str
    agent: str
    sender: str
    recipients: list[str]
    subject: str
    body: str
    message_id: str
    root_id: str | None
    agent_message_id: str | None
    in_reply_to: str | None
    references: list[str]
    status: str
    attempts: int
    error: str | None
    created_at: str
    sent_at: str | None
    attachments: list[str]
    transport: str = "email"
    next_attempt_at: str | None = None


def _row_to_item(row) -> OutboxItem:
    return OutboxItem(
        id=row["id"],
        kind=row["kind"],
        agent=row["agent"],
        sender=row["sender"],
        recipients=[item for item in (row["recipients"] or "").split(",") if item],
        subject=row["subject"],
        body=row["body"],
        message_id=row["message_id"],
        root_id=row["root_id"],
        agent_message_id=row["agent_message_id"],
        in_reply_to=row["in_reply_to"],
        references=[item for item in (row["refs"] or "").split() if item],
        status=row["status"],
        attempts=int(row["attempts"] or 0),
        error=row["error"],
        created_at=row["created_at"],
        sent_at=row["sent_at"],
        attachments=[item for item in (row["attachments"] or "").split(",") if item],
        transport=((row["transport"] if "transport" in row.keys() else None) or "email"),
        next_attempt_at=(
            row["next_attempt_at"] if "next_attempt_at" in row.keys() else None
        ),
    )


def web_ui_recipients(settings: Settings) -> list[str]:
    """Recipients for the ``web`` destination, from org.json ``outbox.web_ui``.

    The web UI has no mailbox of its own: a site points ``web`` at the address(es)
    the portal ingests. An empty list means the site has not configured it.
    """
    try:
        raw = json.loads(Path(settings.org_config_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    section = (raw.get("outbox") or {}).get("web_ui") or {}
    if not section.get("enabled", True):
        return []
    return [
        str(item).strip()
        for item in section.get("recipients") or []
        if str(item).strip()
    ]


def resolve_recipients(settings: Settings, values: list[str]) -> list[str]:
    """Expand ``--to office`` into that peer site's address.

    A bare word that is not an address is treated as a location name, so mail
    between sites never depends on remembering the other host's mailbox. The
    reserved name ``web`` expands to the site's configured web-UI recipients.
    """
    if not values:
        return values
    site = None
    resolved: list[str] = []
    for value in values:
        if "@" in value:
            resolved.append(value)
            continue
        if value.strip().lower() == "web":
            web = web_ui_recipients(settings)
            if not web:
                raise ConfigError(
                    "no web UI recipient configured; add "
                    'outbox.web_ui.recipients to system/config/org.json'
                )
            resolved.extend(web)
            continue
        if site is None:
            try:
                site = location.load(settings)
            except location.LocationError as exc:
                raise ConfigError(str(exc)) from exc
        address = site.peer_address(value)
        if address is None:
            known = ", ".join(sorted(site.peers)) or "(none)"
            raise ConfigError(
                f"unknown location {value!r}; configured peers: {known}. "
                "Set AGENTS_LOCATION_PEERS=name=address@example.com"
            )
        resolved.append(address)
    return resolved


def _recipients(settings: Settings, config: EmailConfig, to: list[str] | None) -> list[str]:
    values = [item.strip() for item in (to or []) if item and item.strip()]
    if values:
        # Resolve here so no enqueue path can queue a bare location name or
        # ``web`` and fail SMTP with an invalid RFC 5321 address later.
        return resolve_recipients(settings, values)
    return list(config.recipients)


def _attachment_dir(settings: Settings) -> Path:
    return settings.home / "outbox" / "attachments"


def _stage_attachments(settings: Settings, item_id: str, paths: list[str] | None) -> list[str]:
    """Copy attachments into the outbox and return their stored paths.

    Raises ``ValueError`` for a missing file or when the size budget is exceeded;
    the caller turns that into a config error before anything is queued.
    """
    staged: list[str] = []
    total = 0
    for raw in paths or []:
        source = Path(raw).expanduser()
        if not source.is_file():
            raise ValueError(f"attachment not found: {raw}")
        size = source.stat().st_size
        if size > MAX_ATTACHMENT_BYTES:
            raise ValueError(f"attachment too large ({size} bytes): {raw}")
        total += size
        if total > MAX_ATTACHMENTS_TOTAL_BYTES:
            raise ValueError("attachments exceed the total size budget")
        target_dir = _attachment_dir(settings) / item_id
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / source.name
        target.write_bytes(source.read_bytes())
        staged.append(str(target))
    return staged


def enqueue(
    conn,
    settings: Settings,
    *,
    kind: str,
    agent: str,
    subject: str,
    body: str,
    to: list[str] | None = None,
    agent_message_id: str | None = None,
    root_id: str | None = None,
    in_reply_to: str | None = None,
    references: list[str] | None = None,
    idempotency_key: str | None = None,
    attachments: list[str] | None = None,
    transport: str = "email",
) -> OutboxItem | None:
    """Queue one outbound message. Returns None when email is not configured.

    ``idempotency_key`` makes repeated calls (e.g. a retried run) a no-op.
    ``transport`` is ``email`` (default) or ``tailscale``; a tailscale row is
    queued without SMTP/IMAP configuration and carries the peer name(s).
    """
    transport = (transport or "email").strip().lower()
    if transport not in ("email", "tailscale"):
        raise ConfigError(f"unknown outbox transport: {transport!r}")
    if idempotency_key:
        existing = conn.execute(
            "SELECT * FROM outbox WHERE idempotency_key = ?", (idempotency_key,)
        ).fetchone()
        if existing is not None:
            return _row_to_item(existing)
    send_config = None
    sender = ""
    message_id = ""
    if transport == "tailscale":
        from . import tailscale as tailscale_mod

        peers = tailscale_mod.resolve_targets(settings, to)
        recipients = [peer.name for peer in peers]
        site = tailscale_mod.location.load(settings).name
        sender = f"peer:{site}"
        message_id = make_msgid(domain="agents.tailscale")
    else:
        send_config = load_email_config(settings)
        if send_config is None:
            return None
        recipients = _recipients(settings, send_config, to)
        if not recipients:
            return None
        sender = send_config.sender
        domain = sender.split("@")[-1] if "@" in sender else "agents.local"
        message_id = make_msgid(domain=domain)
    item_id = db.new_id("out")
    now = db.iso()
    staged = _stage_attachments(settings, item_id, attachments)
    with db.transaction(conn):
        conn.execute(
            """
            INSERT INTO outbox(
                id, kind, agent, sender, recipients, subject, body, message_id, root_id,
                agent_message_id, in_reply_to, refs, status, attempts, error,
                idempotency_key, created_at, sent_at, attachments, transport
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', 0, NULL, ?, ?, NULL, ?, ?)
            """,
            (
                item_id,
                kind,
                agent,
                sender,
                ", ".join(recipients),
                subject,
                body,
                message_id,
                root_id,
                agent_message_id,
                in_reply_to,
                " ".join(references or []),
                idempotency_key,
                now,
                ",".join(staged),
                transport,
            ),
        )
        # Record the thread mapping up front so a reply that arrives before the
        # send completes still resolves to the right agent message.
        if agent_message_id and transport == "email":
            conn.execute(
                "INSERT OR REPLACE INTO email_messages("
                "message_id, thread_root_id, reply_to, agent_message_id, sender, recipient, "
                "subject, received_at, status, error, created_at"
                ") VALUES (?, ?, NULL, ?, ?, ?, ?, ?, 'queued', NULL, ?)",
                (
                    message_id,
                    root_id or agent_message_id,
                    agent_message_id,
                    sender,
                    ", ".join(recipients),
                    subject,
                    now,
                    now,
                ),
            )
        db.audit(
            conn,
            "outbox",
            "outbox.queued",
            item_id,
            {
                "kind": kind,
                "agent": agent,
                "message": agent_message_id,
                "to": recipients,
                "transport": transport,
                "attachments": [Path(path).name for path in staged],
                "subject_lint": lint_subject(subject),
            },
        )
    row = conn.execute("SELECT * FROM outbox WHERE id = ?", (item_id,)).fetchone()
    return _row_to_item(row)


_TAG_RE = re.compile(r"^\s*(?:\[agents\]\s*)?(?:\[[A-Za-z0-9_-]+\]\s*)*", re.IGNORECASE)
# ``[loopback]`` is protocol, not routing: re-tagging must not drop it, or the
# peer cannot tell a ping from ordinary mail (SI-013 round trip).
_LOOPBACK_TAG_RE = re.compile(r"^\s*\[loopback\]\s*", re.IGNORECASE)
_REPORT_STATUS_RE = re.compile(r"^status:\s*([A-Za-z_]+)\s*$", re.MULTILINE)


def _report_status(body: str) -> str | None:
    """The event badge for a queued notification (``run_report`` carries it)."""
    match = _REPORT_STATUS_RE.search(body or "")
    return match.group(1) if match else None


def _build(item: OutboxItem, config: EmailConfig, site: str | None = None) -> EmailMessage:
    message = EmailMessage()
    # Strip any tag the subject already carries (e.g. a reply quoting
    # "[agents] [home] status" from another site) so re-tagging never stacks.
    # A loopback tag is protocol, so it is moved behind the routing tags below
    # and survives intake's `_clean_subject`.
    raw_subject = item.subject or ""
    loopback_tag = "[loopback] " if _LOOPBACK_TAG_RE.match(raw_subject) else ""
    subject = _TAG_RE.sub("", raw_subject).strip()
    subject = f"{loopback_tag}{subject}" if loopback_tag else subject
    subject = f"[agents] {subject}" if subject else "[agents]"
    # The site tag tells a human (and the receiving org) which host sent this.
    if site:
        subject = f"[agents] [{site}] {subject[len('[agents] '):]}"
    message["Subject"] = subject
    message["From"] = item.sender
    message["To"] = ", ".join(item.recipients)
    message["Date"] = formatdate(localtime=True)
    message["Message-ID"] = item.message_id
    message["X-Agents-Agent"] = item.agent
    message["X-Agents-Outbox"] = item.id
    if site:
        message["X-Agents-Location"] = site
    if item.in_reply_to:
        message["In-Reply-To"] = item.in_reply_to
    references = list(item.references)
    if item.in_reply_to and item.in_reply_to not in references:
        references.append(item.in_reply_to)
    if references:
        message["References"] = " ".join(references)
    report = parse_report(item.body)
    text, html = email_html.render(
        agent=item.agent,
        status=_report_status(item.body) or item.kind,
        subject=item.subject,
        summary=report["summary"],
        questions=report["questions"],
        recommendation=report["recommendation"],
        artifacts=report["artifacts"],
        action=report["action"],
        message_id=item.agent_message_id,
        created_at=item.created_at,
    )
    message.set_content(text)
    message.add_alternative(html, subtype="html")
    for path in item.attachments:
        source = Path(path)
        if not source.is_file():
            raise FileNotFoundError(f"attachment missing at delivery: {path}")
        guessed, _ = mimetypes.guess_type(source.name)
        maintype, _, subtype = (guessed or "application/octet-stream").partition("/")
        message.add_attachment(
            source.read_bytes(),
            maintype=maintype or "application",
            subtype=subtype or "octet-stream",
            filename=source.name,
        )
    return message


def _send(config: EmailConfig, message: EmailMessage) -> None:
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


def _site_name(settings: Settings) -> str | None:
    try:
        return location.load(settings).name
    except location.LocationError:
        return None


def deliver(conn, settings: Settings, item: OutboxItem, *, config: EmailConfig | None = None) -> bool:
    """Attempt one delivery. Records the outcome; never raises."""
    config = config or load_email_config(settings)
    if config is None:
        return False
    conn.execute(
        "UPDATE outbox SET status = 'sending', attempts = attempts + 1, sending_at = ? WHERE id = ?",
        (db.iso(), item.id),
    )
    try:
        _send(config, _build(item, config, _site_name(settings)))
    except Exception as exc:  # delivery failures are recorded, never raised
        attempts = item.attempts + 1
        status = "failed" if attempts >= MAX_ATTEMPTS else "queued"
        conn.execute(
            "UPDATE outbox SET status = ?, error = ?, sending_at = NULL WHERE id = ?",
            (status, str(exc)[:2000], item.id),
        )
        if item.agent_message_id:
            conn.execute(
                "UPDATE email_messages SET status = ?, error = ? WHERE message_id = ?",
                (status, str(exc)[:2000], item.message_id),
            )
        db.audit(conn, "outbox", "outbox.failed", item.id, {"error": str(exc), "attempts": attempts})
        print(f"outbox delivery failed ({item.id}): {exc}", file=sys.stderr)
        return False
    conn.execute(
        "UPDATE outbox SET status = 'sent', error = NULL, sending_at = NULL, sent_at = ? WHERE id = ?",
        (db.iso(), item.id),
    )
    if item.agent_message_id:
        conn.execute(
            "UPDATE email_messages SET status = 'sent', error = NULL WHERE message_id = ?",
            (item.message_id,),
        )
    db.audit(conn, "outbox", "outbox.sent", item.id, {"message": item.agent_message_id})
    return True


def recover_stale(conn, *, max_age_seconds: int = 300) -> dict:
    """Return rows stuck in 'sending' to the queue.

    ``deliver`` marks a row 'sending' before the SMTP call; a supervisor crash
    mid-send would otherwise strand it forever (silent mail loss). Rows whose
    send started more than ``max_age_seconds`` ago are requeued while attempts
    remain, else failed.

    The cutoff uses ``sending_at`` (set by ``deliver``), not ``created_at``: a
    row can sit queued for a long time before its send starts, and requeueing
    it mid-flight would duplicate the mail.
    """
    cutoff = db.iso_shift(-max(1, max_age_seconds))
    rows = conn.execute(
        "SELECT * FROM outbox WHERE status = 'sending' AND COALESCE(sending_at, created_at) <= ?",
        (cutoff,),
    ).fetchall()
    requeued = failed = 0
    for row in rows:
        status = "failed" if int(row["attempts"] or 0) >= MAX_ATTEMPTS else "queued"
        error = "interrupted while sending (supervisor restart)"
        conn.execute(
            "UPDATE outbox SET status = ?, error = ?, sending_at = NULL, "
            "next_attempt_at = NULL WHERE id = ?",
            (status, error, row["id"]),
        )
        if row["agent_message_id"]:
            conn.execute(
                "UPDATE email_messages SET status = ?, error = ? WHERE message_id = ?",
                (status, error, row["message_id"]),
            )
        db.audit(conn, "outbox", "outbox.recovered", row["id"], {"status": status})
        requeued += 1 if status == "queued" else 0
        failed += 1 if status == "failed" else 0
    return {"recovered": len(rows), "requeued": requeued, "failed": failed}


def drain(conn, settings: Settings, *, limit: int = 20) -> dict:
    """Send every due queued item. Called by the supervisor each loop."""
    from . import tailscale as tailscale_mod

    config = load_email_config(settings)
    tailscale_on = tailscale_mod.enabled(settings)
    if config is None and not tailscale_on:
        return {"configured": False, "sent": 0, "failed": 0, "items": []}
    rows = conn.execute(
        "SELECT * FROM outbox WHERE status = 'queued' AND"
        " (next_attempt_at IS NULL OR next_attempt_at <= ?)"
        " ORDER BY created_at LIMIT ?",
        (db.iso(), max(1, limit)),
    ).fetchall()
    sent = failed = 0
    items = []
    for row in rows:
        item = _row_to_item(row)
        if item.transport == "tailscale":
            if not tailscale_on:
                continue
            ok = tailscale_mod.deliver(conn, settings, item)
        else:
            if config is None:
                continue
            ok = deliver(conn, settings, item, config=config)
        sent += 1 if ok else 0
        failed += 0 if ok else 1
        items.append(
            {
                "id": item.id,
                "kind": item.kind,
                "subject": item.subject,
                "transport": item.transport,
                "sent": ok,
            }
        )
    return {"configured": True, "sent": sent, "failed": failed, "items": items}


def retry(conn, settings: Settings, item_id: str) -> OutboxItem | None:
    row = conn.execute("SELECT * FROM outbox WHERE id = ? OR id LIKE ?", (item_id, item_id + "%")).fetchone()
    if row is None:
        return None
    conn.execute(
        "UPDATE outbox SET status = 'queued', attempts = 0, error = NULL, sending_at = NULL, next_attempt_at = NULL WHERE id = ?",
        (row["id"],),
    )
    if row["agent_message_id"]:
        conn.execute(
            "UPDATE email_messages SET status = 'queued', error = NULL WHERE message_id = ?",
            (row["message_id"],),
        )
    db.audit(conn, "outbox", "outbox.requeued", row["id"], {})
    fresh = conn.execute("SELECT * FROM outbox WHERE id = ?", (row["id"],)).fetchone()
    return _row_to_item(fresh)


def cancel(conn, item_id: str) -> bool:
    row = conn.execute("SELECT * FROM outbox WHERE id = ? OR id LIKE ?", (item_id, item_id + "%")).fetchone()
    if row is None or row["status"] == "sent":
        return False
    conn.execute("UPDATE outbox SET status = 'cancelled', sending_at = NULL WHERE id = ?", (row["id"],))
    if row["agent_message_id"]:
        conn.execute(
            "UPDATE email_messages SET status = 'cancelled', error = 'cancelled' WHERE message_id = ?",
            (row["message_id"],),
        )
    db.audit(conn, "outbox", "outbox.cancelled", row["id"], {})
    return True


def get_item(conn, outbox_id: str) -> OutboxItem | None:
    row = conn.execute("SELECT * FROM outbox WHERE id = ?", (outbox_id,)).fetchone()
    return _row_to_item(row) if row is not None else None


def list_items(
    conn, *, status: str | None = None, transport: str | None = None, limit: int = 50
) -> list[OutboxItem]:
    query = "SELECT * FROM outbox"
    params: list = []
    clauses: list[str] = []
    if status:
        states = [state.strip() for state in status.split(",") if state.strip()]
        clauses.append(f"status IN ({','.join('?' for _ in states)})")
        params.extend(states)
    if transport:
        clauses.append("transport = ?")
        params.append(transport.strip().lower())
    if clauses:
        query += " WHERE " + " AND ".join(clauses)
    query += " ORDER BY created_at DESC LIMIT ?"
    params.append(limit)
    return [_row_to_item(row) for row in conn.execute(query, params).fetchall()]


def describe(settings: Settings) -> dict:
    config = load_email_config(settings)
    try:
        from . import tailscale as tailscale_mod

        tailscale_on = tailscale_mod.enabled(settings)
    except Exception:
        tailscale_on = False
    return {
        "configured": config is not None or tailscale_on,
        "sender": config.sender if config else None,
        "default_recipients": list(config.recipients) if config else [],
        "max_attempts": MAX_ATTEMPTS,
        "email_configured": config is not None,
        "tailscale_enabled": tailscale_on,
    }
