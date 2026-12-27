"""Peer-mail loopback heartbeat (SI-013).

There is no delivery heartbeat for site mail: a broken home<->office path is
only noticed when someone misses a mail. A *loopback ping* is a tiny message
with a distinctly recognisable subject, queued through the normal outbox. Both
sides record the attempt in the local ``audit`` store:

* ``outbox.loopback.sent`` — this site queued a ping to a peer.
* ``outbox.loopback.received`` — a ping or receipt from a peer arrived.
* ``outbox.loopback.echoed`` — this site answered a peer ping with a receipt.

The round trip needs a return leg: the receiving site answers a ``ping`` with
a ``receipt`` (same ``[loopback]`` prefix, so the sender records it as a
receipt). Receipts are never echoed, so the exchange stops after one hop.

``status()`` summarises last-sent/last-received per peer and flags a peer as
stale when no receipt has been seen for ``STALE_DAYS`` days, or when the newest
send has gone unanswered for longer than ``GRACE_MINUTES`` minutes. A newer
unanswered send is normal (every ping is newer than the receipt it follows), so
it is treated as *in flight* during the grace window instead of as a failure:
a fresh receipt plus a send younger than the grace window is healthy, while an
abandoned send older than the grace window is stale even before the receipt
ages out of ``STALE_DAYS``.

No new table is needed: audit rows are the local delivery ledger and survive
supervisor restarts. The ping itself is *sent* by the supervisor drain, like
every other outbox item — agents have no SMTP egress.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import timedelta

from . import db, inbox, location, outbox
from .config import Settings
from .models import Envelope

PING_PREFIX = "[loopback]"
STALE_DAYS = 7
# How long an unanswered send is considered in flight before it counts against
# peer health. Round trips here take minutes; an hour leaves room for SMTP/IMAP
# lag without hiding a broken return leg for days. Configurable per host with
# ``AGENTS_LOOPBACK_GRACE_MINUTES``.
GRACE_MINUTES = 60
GRACE_ENV = "AGENTS_LOOPBACK_GRACE_MINUTES"
SENT_ACTION = "outbox.loopback.sent"
RECEIVED_ACTION = "outbox.loopback.received"
ECHOED_ACTION = "outbox.loopback.echoed"
ALERT_ACTION = "outbox.loopback.alerted"
PING_WORD = "ping"
RECEIPT_WORD = "receipt"
ALERT_RECIPIENT = "main"


class LoopbackError(RuntimeError):
    """Raised when a ping cannot be queued or a peer address is invalid."""


def ping_subject(token: str, site: str | None = None) -> str:
    where = site or location.normalize(None)
    return f"{PING_PREFIX} {where} {PING_WORD} {token}"


def receipt_subject(token: str, site: str | None = None) -> str:
    where = site or location.normalize(None)
    return f"{PING_PREFIX} {where} {RECEIPT_WORD} {token}"


# Peers sometimes drop the ``[loopback]`` prefix and send the bare
# ``<site> ping <token>`` subject. Only a synthetic token in the exact shape
# ``db.new_id("ping")`` produces (``ping_`` + 13 millisecond digits + 6 hex)
# qualifies, so ordinary mail like "office ping ping_pong" or "office ping
# check" stays non-loopback.
_SITE_SUBJECT_BODY = (
    r"(?P<site>[A-Za-z0-9_.-]+)\s+(?P<kind>ping|receipt)\s+"
    r"(?P<token>ping_\d{13}[0-9a-f]{6})\s*$"
)
SITE_SUBJECT_RE = re.compile(r"^" + _SITE_SUBJECT_BODY, re.IGNORECASE)
PREFIXED_SUBJECT_RE = re.compile(
    r"^" + re.escape(PING_PREFIX) + r"\s+" + _SITE_SUBJECT_BODY, re.IGNORECASE
)


def _prefixed_kind(subject: str | None) -> str | None:
    """Legacy ``[loopback] ...`` classification (any suffix counts as a ping)."""
    if not (subject or "").strip().lower().startswith(PING_PREFIX):
        return None
    words = (subject or "").strip().lower().split()
    return words[2] if len(words) >= 3 else PING_WORD


def is_ping(subject: str | None) -> bool:
    return subject_kind(subject) is not None


def subject_kind(subject: str | None) -> str | None:
    """``ping``/``receipt`` for loopback subjects, ``None`` for anything else."""
    kind = _prefixed_kind(subject)
    if kind is not None:
        return kind
    match = SITE_SUBJECT_RE.match((subject or "").strip())
    return match.group("kind").lower() if match else None


def first_line_body_subject(body: str | None) -> str | None:
    """The canonical ``[loopback] <site> ping <token>`` line if it opens the body.

    Only the first line is inspected: a mail that merely mentions the prefix
    further down is not a ping.
    """
    lines = (body or "").splitlines()
    if not lines:
        return None
    line = lines[0].strip()
    if PREFIXED_SUBJECT_RE.match(line) is None:
        return None
    return line


def is_receipt(subject: str | None) -> bool:
    return subject_kind(subject) == RECEIPT_WORD


def subject_token(subject: str | None) -> str:
    words = (subject or "").strip().split()
    return words[-1] if words else "unknown"


def resolve_peer(settings: Settings, peer: str | None) -> str:
    """Resolve a configured peer location name or a literal address to a mailbox.

    Schedules name the peer site (``office``) instead of a baked-in address,
    so the mailbox comes from this host's ``AGENTS_LOCATION_PEERS``.
    """
    value = (peer or "").strip()
    if not value:
        raise LoopbackError("loopback peer must be an email address or configured peer name")
    if "@" in value:
        return value
    try:
        site = location.load(settings)
    except location.LocationError as exc:
        raise LoopbackError(str(exc)) from exc
    address = site.peer_address(value)
    if address is None:
        known = ", ".join(sorted(site.peers)) or "(none)"
        raise LoopbackError(
            f"unknown location {value!r}; configured peers: {known}. "
            "Set AGENTS_LOCATION_PEERS=name=address@example.com"
        )
    return address


def configured_peer_addresses(settings: Settings) -> set[str] | None:
    """Configured peer mailboxes on this host, or ``None`` when unreadable.

    Loopback status/alerting only counts real configured peers: a historical
    audit row for a placeholder address must not keep raising a false stale
    alert on a host that never configured it.
    """
    try:
        site = location.load(settings)
    except location.LocationError:
        return None
    return {address.strip().lower() for address in site.peers.values()}


def send_ping(
    conn,
    settings: Settings,
    peer: str,
    *,
    agent: str = "ops",
) -> dict:
    """Queue one loopback ping and record the attempt.

    ``peer`` may be a configured peer location name (from
    ``AGENTS_LOCATION_PEERS``) or a full email address; the recorded audit
    target is always the resolved mailbox. Raises ``LoopbackError`` when the
    peer is empty or unknown, or email is not configured; the caller turns
    that into a config error before anything is recorded.
    """
    peer = resolve_peer(settings, peer)
    token = db.new_id("ping")
    subject = ping_subject(token, location.load(settings).name)
    body = (
        "Loopback ping. This message only checks that site mail round-trips.\n\n"
        f"peer: {peer}\n"
        f"token: {token}\n"
        "A receiving site records the arrival automatically; no action is needed."
    )
    item = outbox.enqueue(
        conn,
        settings,
        kind="loopback",
        agent=agent,
        subject=subject,
        body=body,
        to=[peer],
        idempotency_key=f"loopback:{token}",
    )
    if item is None:
        raise LoopbackError("email is not configured (AGENTS_SMTP_HOST / AGENTS_EMAIL_TO)")
    record = {
        "peer": peer,
        "message_id": item.message_id,
        "outbox_id": item.id,
        "token": token,
        "status": item.status,
        "sent_at": item.created_at,
    }
    with db.transaction(conn):
        db.audit(conn, "outbox", SENT_ACTION, peer, record)
    return record


def echo_ping(
    conn,
    settings: Settings,
    *,
    peer: str,
    message_id: str,
    subject: str | None,
    agent: str = "main",
):
    """Answer an arriving ping with a receipt so the sender sees the round trip.

    Returns the queued ``OutboxItem``, or ``None`` when the mail is not a
    ``ping`` (receipts are never echoed), the peer is missing, or email is not
    configured. Idempotent by the inbound Message-ID.
    """
    if not is_ping(subject) or is_receipt(subject):
        return None
    peer = (peer or "").strip()
    if not peer:
        return None
    token = subject_token(subject)
    item = outbox.enqueue(
        conn,
        settings,
        kind="loopback",
        agent=agent,
        subject=receipt_subject(token, location.load(settings).name),
        body=(
            "Loopback receipt. This answers a loopback ping; no action is needed.\n\n"
            f"peer: {peer}\n"
            f"token: {token}\n"
        ),
        to=[peer],
        in_reply_to=message_id,
        idempotency_key=f"loopback-echo:{message_id}",
    )
    if item is None:
        return None
    with db.transaction(conn):
        db.audit(
            conn,
            "email",
            ECHOED_ACTION,
            peer,
            {
                "peer": peer,
                "message_id": item.message_id,
                "in_reply_to": message_id,
                "outbox_id": item.id,
                "token": token,
            },
        )
    return item


def record_receipt(
    conn,
    *,
    peer: str,
    message_id: str,
    subject: str | None,
    received_at: str | None = None,
) -> dict | None:
    """Record an arriving ping. Returns None when the mail is not a ping."""
    if not is_ping(subject):
        return None
    peer = (peer or "").strip()
    now = received_at or db.iso()
    for row in conn.execute(
        "SELECT detail_json FROM audit WHERE action = ? AND target = ?", (RECEIVED_ACTION, peer)
    ):
        existing = db.loads(row["detail_json"], {}) or {}
        if existing.get("message_id") == message_id:
            return existing
    receipt = {
        "peer": peer,
        "message_id": message_id,
        "subject": (subject or "").strip(),
        "received_at": now,
    }
    with db.transaction(conn):
        db.audit(conn, "email", RECEIVED_ACTION, peer, receipt)
    return receipt


def _peer_row(peer: str) -> dict:
    return {
        "peer": peer,
        "last_sent": None,
        "last_sent_message_id": None,
        "last_received": None,
        "last_received_message_id": None,
    }


def configured_grace(settings: Settings) -> int:
    """Grace window in minutes, overridable with ``AGENTS_LOOPBACK_GRACE_MINUTES``."""
    minutes = settings.get_int(GRACE_ENV, GRACE_MINUTES)
    return max(minutes, 0)


def status(
    conn,
    *,
    peer: str | None = None,
    stale_days: int = STALE_DAYS,
    grace_minutes: int = GRACE_MINUTES,
    now: str | None = None,
    configured_peers: Iterable[str] | None = None,
) -> dict:
    """Per-peer round-trip health, newest event wins.

    ``healthy`` means a receipt arrived within ``stale_days`` and no send is
    overdue. A send may sit unanswered: pings are queued after each receipt, so
    ``last_sent`` is normally newer than ``last_received``. Such a send is *in
    flight* — not a failure — until it is older than ``grace_minutes``
    (default ``GRACE_MINUTES``, one hour). After that it counts, so a peer
    turns stale when its newest receipt ages out of ``stale_days`` or its
    newest send stays unanswered past the grace window. ``stale`` is the
    negation of ``healthy``. When ``configured_peers`` is given, only rows
    for those mailboxes are reported, so a non-configured placeholder peer
    cannot produce a false stale alert.
    """
    allowed = (
        None
        if configured_peers is None
        else {str(item).strip().lower() for item in configured_peers}
    )
    peers: dict[str, dict] = {}
    if peer:
        peers[peer] = _peer_row(peer)
    for row in conn.execute(
        "SELECT ts, action, target, detail_json FROM audit "
        "WHERE action IN (?, ?) ORDER BY ts, id",
        (SENT_ACTION, RECEIVED_ACTION),
    ):
        target = str(row["target"])
        if peer and target != peer:
            continue
        if allowed is not None and target.strip().lower() not in allowed:
            continue
        entry = peers.setdefault(target, _peer_row(target))
        detail = db.loads(row["detail_json"], {}) or {}
        if row["action"] == SENT_ACTION:
            entry["last_sent"] = detail.get("sent_at") or row["ts"]
            entry["last_sent_message_id"] = detail.get("message_id")
        else:
            entry["last_received"] = detail.get("received_at") or row["ts"]
            entry["last_received_message_id"] = detail.get("message_id")
    now_dt = db.parse_iso(now) if now else db.utcnow()
    cutoff = db.iso(now_dt - timedelta(days=stale_days))
    grace_cutoff = db.iso(now_dt - timedelta(minutes=grace_minutes))
    for entry in peers.values():
        received = entry["last_received"]
        sent = entry["last_sent"]
        # A send is overdue only once it is unanswered *and* older than the
        # grace window; until then the round trip may simply still be in
        # flight, so it must not flip a just-answered peer stale.
        overdue = bool(
            sent and (received is None or received < sent) and sent <= grace_cutoff
        )
        entry["healthy"] = bool(received and received >= cutoff and not overdue)
        entry["stale"] = not entry["healthy"]
    return {
        "stale_days": stale_days,
        "grace_minutes": grace_minutes,
        "peers": [peers[key] for key in sorted(peers)],
    }


def stale_peers(
    conn,
    *,
    now: str | None = None,
    stale_days: int = STALE_DAYS,
    grace_minutes: int = GRACE_MINUTES,
    configured_peers: Iterable[str] | None = None,
) -> list[dict]:
    """Peers whose round trip has not completed (SI-021)."""
    return [
        entry
        for entry in status(
            conn,
            now=now,
            stale_days=stale_days,
            grace_minutes=grace_minutes,
            configured_peers=configured_peers,
        )["peers"]
        if entry["stale"]
    ]


def _episode(entry: dict) -> str:
    """Token that changes whenever a peer's last event changes.

    One alert is raised per episode: repeating the check while nothing has
    happened stays silent, while a new ping or receipt re-arms it.
    """
    sent, received = entry.get("last_sent"), entry.get("last_received")
    if sent and (not received or sent >= received):
        return str(entry.get("last_sent_message_id") or sent)
    return str(entry.get("last_received_message_id") or received or "never")


def alert_stale(
    conn,
    settings: Settings,
    *,
    mailbox=None,
    agents=None,
    org=None,
    now: str | None = None,
    stale_days: int = STALE_DAYS,
    grace_minutes: int = GRACE_MINUTES,
) -> list[dict]:
    """Raise one report to ``main`` per stale peer episode.

    Dedupe rides on the message ``idempotency_key``: it is derived from the
    peer and its newest loopback event, so a repeatedly stale peer is reported
    once and stays quiet until a new ping or receipt changes the episode. No
    new table and no loopback send/receipt semantics change.
    """
    raised: list[dict] = []
    sender = (settings.get("AGENTS_AGENT") or "ops").strip()
    for entry in stale_peers(
        conn,
        now=now,
        stale_days=stale_days,
        grace_minutes=grace_minutes,
        configured_peers=configured_peer_addresses(settings),
    ):
        peer = entry["peer"]
        key = f"loopback-stale:{peer}:{_episode(entry)}"
        if conn.execute(
            "SELECT id FROM messages WHERE idempotency_key = ?", (key,)
        ).fetchone():
            continue
        envelope = Envelope(
            to=ALERT_RECIPIENT,
            sender=sender,
            type="report",
            priority="normal",
            subject=f"Loopback stale: {peer}",
            body=(
                "Site-mail loopback is stale, so mail between this site and the "
                "peer may be failing.\n\n"
                f"peer: {peer}\n"
                f"last sent: {entry['last_sent'] or 'never'}\n"
                f"last received: {entry['last_received'] or 'never'}\n"
                f"stale after: no receipt for {stale_days} days, or a ping "
                f"unanswered for more than {grace_minutes} minutes\n\n"
                "Check with `./agentsctl outbox loopback status --json` on this "
                "host. This report is raised once per stale episode; a new ping "
                "or receipt re-arms it."
            ),
            idempotency_key=key,
            refs={"loopback_peer": peer},
        )
        message_id = inbox.enqueue(conn, envelope, mailbox, agents, org=org)
        with db.transaction(conn):
            db.audit(
                conn,
                "email",
                ALERT_ACTION,
                peer,
                {"peer": peer, "message_id": message_id, **entry},
            )
        raised.append({"peer": peer, "message_id": message_id})
    return raised
