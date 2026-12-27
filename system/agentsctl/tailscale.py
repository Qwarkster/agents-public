"""Tailscale peer transport (Phase 3).

Agents on hosts that are on the same tailnet exchange envelopes, files and DB
snapshots over a tailnet-only HTTP endpoint instead of SMTP/IMAP. The endpoint
is ``POST /api/peer/messages`` (plus ``POST /api/peer/chunks`` for opaque file
and snapshot parts) on ``AGENTS_TAILSCALE_PORT`` (default 8789), bound only to
this host's tailnet IP or loopback. Every request proves the peer site with
``X-Agents-Peer`` plus ``X-Agents-Peer-Secret``; the tailnet ACL and the
per-peer secret are independent layers. Inbound envelopes go through the same
inbox/DB path as email intake, and inbound files/snapshots are stored opaquely
and never executed, extracted or restored automatically.

All peer addresses and secrets stay host-local in ``copilot.env`` (mode 600):
``AGENTS_TRANSPORT_PEERS=office=100.64.0.10,home=<home-tailnet-ip>`` and
``AGENTS_PEER_SECRET_<PEER>=...``. They are never read from tracked
``system/config/org.json`` and never written to git, logs or messages.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import ipaddress
import json
import os
import re
import sys
import tempfile
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

from . import attachments, db, email_intake, inbox, ingress, location, snapshot
from .config import ConfigError, Settings
from .models import MESSAGE_TYPES, PRIORITIES, Envelope, ValidationError

ENABLED_ENV = "AGENTS_TRANSPORT_TAILSCALE"
PORT_ENV = "AGENTS_TAILSCALE_PORT"
BIND_ENV = "AGENTS_TAILSCALE_BIND"
PEERS_ENV = "AGENTS_TRANSPORT_PEERS"
PEER_SECRET_PREFIX = "AGENTS_PEER_SECRET_"
PEER_ENABLED_PREFIX = "AGENTS_PEER_ENABLED_"
POLICY_ENV = "AGENTS_TRANSPORT_POLICY"

DEFAULT_PORT = 8789
DEFAULT_BIND = "127.0.0.1"
DEFAULT_CHUNK_BYTES = snapshot.DEFAULT_CHUNK_BYTES
FILE_FORMAT = "agents-file/1"
PEER_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
UPLOAD_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,119}$")
HEADER_PART = "X-Agents-Chunk-Part"
HEADER_KIND = "X-Agents-Snapshot-Kind"
HEADER_SNAPSHOT = "X-Agents-Snapshot-Id"
HEADER_INDEX = "X-Agents-Chunk-Index"
HEADER_TOTAL = "X-Agents-Chunk-Total"
HEADER_SIZE = "X-Agents-Chunk-Size"
HEADER_SHA256 = "X-Agents-Chunk-Sha256"

MESSAGE_PATHS = ("/api/peer/messages",)
CHUNK_PATHS = ("/api/peer/chunks", "/api/peer/files", "/api/peer/snapshots")
PEER_PATHS = MESSAGE_PATHS + CHUNK_PATHS
MAX_BODY_BYTES = 16 * 1024 * 1024
NETWORK_TIMEOUT = 10.0
BACKOFF_SECONDS = (15, 60, 300, 900, 3600)
TAILNET_NET = ipaddress.ip_network("100.64.0.0/10")

# Fields a peer may send. Scope/identity/state stay server-side, as in the
# external ingress; these are rejected rather than ignored.
PEER_ALLOWED_FIELDS = frozenset(
    {
        "envelope_version",
        "caller_task_id",
        "peer_task_id",
        "agent",
        "to",
        "task_class",
        "type",
        "project",
        "priority",
        "subject",
        "body",
        "refs",
        "deadline_seconds",
        "expects_reply",
        "thread_id",
        "reply_to",
    }
)
PEER_PRIVILEGED_FIELDS = frozenset(
    {
        "branch",
        "worktree",
        "scope",
        "tools",
        "state",
        "attempts",
        "from",
        "sender",
        "runner",
        "lane",
        "session_id",
        "parent_id",
        "notify_email",
        "id",
        "created_at",
        "owner",
        "caller",
    }
)


class PeerError(RuntimeError):
    """Structured peer transport rejection with an HTTP status."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message

    def to_dict(self) -> dict:
        return {"error": {"code": self.code, "message": self.message}}


@dataclass(frozen=True)
class Peer:
    name: str
    host: str
    port: int
    enabled: bool = True
    secret_env: str = ""
    secret: str = field(default="", repr=False, compare=False)

    @property
    def address(self) -> str:
        return f"{self.host}:{self.port}"

    def url(self, path: str = "/api/peer/messages") -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"http://{host}:{self.port}{path}"

    def describe(self) -> dict:
        return {
            "name": self.name,
            "address": self.host,
            "port": self.port,
            "enabled": self.enabled,
            "secret_env": self.secret_env,
            "secret_set": bool(self.secret),
        }


# ---------------------------------------------------------------------------
# configuration (host-local only)
# ---------------------------------------------------------------------------


def _as_bool(value: object, default: bool) -> bool:
    if value is None:
        return default
    text = str(value).strip().lower()
    if not text:
        return default
    return text in {"1", "true", "yes", "on", "y"}


def enabled(settings: Settings) -> bool:
    return _as_bool(settings.get(ENABLED_ENV), False)


def peer_secret_env(name: str) -> str:
    return PEER_SECRET_PREFIX + re.sub(r"[^A-Za-z0-9]+", "_", name).upper()


def peer_enabled_env(name: str) -> str:
    return PEER_ENABLED_PREFIX + re.sub(r"[^A-Za-z0-9]+", "_", name).upper()


def _host_ip(value: str, where: str, *, allow_loopback: bool = True) -> str:
    raw = (value or "").strip()
    if raw.lower() == "localhost":
        if not allow_loopback:
            raise ConfigError(f"{where} must be a tailscale IP, not localhost")
        return "127.0.0.1"
    try:
        ip = ipaddress.ip_address(raw)
    except ValueError as exc:
        raise ConfigError(f"{where} must be an IP address, got {raw!r}") from exc
    if ip.is_unspecified:
        raise ConfigError(f"{where} must not be 0.0.0.0/:: (never bind/expose publicly)")
    if ip.is_loopback:
        if allow_loopback:
            return str(ip)
        raise ConfigError(f"{where} must be a tailnet IP, not loopback")
    if ip.version == 4 and ip in TAILNET_NET:
        return str(ip)
    raise ConfigError(
        f"{where} must be this host's tailscale IP (100.64.0.0/10) or loopback, got {raw!r}"
    )


def _split_address(raw: str) -> tuple[str, int | None]:
    value = (raw or "").strip()
    if not value:
        raise ConfigError("peer address is empty")
    if value.startswith("["):
        end = value.find("]")
        if end < 0:
            raise ConfigError(f"invalid IPv6 peer address {value!r}")
        host = value[1:end]
        rest = value[end + 1 :]
        if rest.startswith(":"):
            port_text = rest[1:]
            if not port_text.isdigit():
                raise ConfigError(f"invalid peer port in {value!r}")
            return host, int(port_text)
        if rest:
            raise ConfigError(f"invalid peer address {value!r}")
        return host, None
    if value.count(":") == 1:
        host, port_text = value.split(":", 1)
        if not port_text.isdigit():
            raise ConfigError(f"invalid peer port in {value!r}")
        return host, int(port_text)
    return value, None


def _validate_port(value: object, where: str) -> int:
    if isinstance(value, bool):
        raise ConfigError(f"{where} must be an integer port")
    try:
        port = int(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{where} must be an integer port, got {value!r}") from exc
    if not 1 <= port <= 65535:
        raise ConfigError(f"{where} must be between 1 and 65535")
    return port


def _default_port(settings: Settings) -> int:
    return _validate_port(settings.get_int(PORT_ENV, DEFAULT_PORT), PORT_ENV)


def load_peers(settings: Settings) -> dict[str, Peer]:
    """Parse host-local ``AGENTS_TRANSPORT_PEERS`` and per-peer secrets."""
    raw = settings.get(PEERS_ENV) or ""
    peers: dict[str, Peer] = {}
    default_port = _default_port(settings)
    for entry in raw.split(","):
        text = entry.strip()
        if not text:
            continue
        name_raw, sep, address_raw = text.partition("=")
        if not sep:
            raise ConfigError(
                f"{PEERS_ENV} entry {text!r} must be name=tailscale-ip[:port]"
            )
        name = name_raw.strip().lower()
        if not PEER_NAME_RE.match(name):
            raise ConfigError(
                f"{PEERS_ENV} peer name {name_raw!r} must be 1-32 chars of a-z, 0-9, '-' or '_'"
            )
        if name in peers:
            raise ConfigError(f"{PEERS_ENV} has duplicate peer {name!r}")
        host_raw, port = _split_address(address_raw)
        host = _host_ip(host_raw, f"{PEERS_ENV}.{name}")
        port = default_port if port is None else _validate_port(port, f"{PEERS_ENV}.{name} port")
        secret_env = peer_secret_env(name)
        secret = (settings.get(secret_env) or "").strip()
        peer_enabled = _as_bool(settings.get(peer_enabled_env(name)), True)
        peers[name] = Peer(
            name=name,
            host=host,
            port=port,
            enabled=peer_enabled,
            secret_env=secret_env,
            secret=secret,
        )
    return peers


def bind(settings: Settings) -> tuple[str, int]:
    raw_host = (settings.get(BIND_ENV) or DEFAULT_BIND).strip() or DEFAULT_BIND
    host = _host_ip(raw_host, BIND_ENV)
    port = _default_port(settings)
    return host, port


def policy(settings: Settings) -> list[str]:
    raw = (settings.get(POLICY_ENV) or "").strip().lower()
    if not raw:
        return []
    return [item.strip() for item in raw.split(",") if item.strip()]


def fallback_to_email(settings: Settings) -> bool:
    order = policy(settings)
    if not order:
        return False
    try:
        index = order.index("tailscale")
    except ValueError:
        return False
    return "email" in order[index + 1 :]


def config(settings: Settings) -> dict:
    """Validated non-secret view of this host's transport configuration."""
    if not enabled(settings):
        return {
            "enabled": False,
            "bind": None,
            "port": None,
            "loopback": None,
            "peers": [],
            "missing_secrets": [],
            "policy": policy(settings),
        }
    host, port = bind(settings)
    peers = load_peers(settings)
    missing = [
        item.secret_env for item in peers.values() if item.enabled and not item.secret
    ]
    loopback = ipaddress.ip_address(host.split("%", 1)[0]).is_loopback
    return {
        "enabled": True,
        "bind": host,
        "port": port,
        "loopback": loopback,
        "peers": [item.describe() for item in peers.values()],
        "missing_secrets": missing,
        "policy": policy(settings),
    }


def describe(settings: Settings, conn=None) -> dict:
    """Non-secret status for doctor/CLI; never prints secret values."""
    try:
        report = config(settings)
        error = None
    except ConfigError as exc:
        report = {
            "enabled": enabled(settings),
            "bind": None,
            "port": None,
            "loopback": None,
            "peers": [],
            "missing_secrets": [],
            "policy": [],
        }
        error = str(exc)
    if conn is not None:
        counts: dict[str, dict[str, int]] = {}
        for row in conn.execute(
            "SELECT transport, status, COUNT(*) AS n FROM outbox GROUP BY transport, status"
        ):
            counts.setdefault(row["transport"] or "email", {})[row["status"]] = row["n"]
        queued = [
            {
                "id": row["id"],
                "peer": row["recipients"],
                "subject": row["subject"],
                "attempts": row["attempts"],
                "error": row["error"],
                "next_attempt_at": row["next_attempt_at"],
            }
            for row in conn.execute(
                "SELECT id, recipients, subject, attempts, error, next_attempt_at "
                "FROM outbox WHERE transport = 'tailscale' AND status = 'queued' "
                "ORDER BY created_at LIMIT 20"
            )
        ]
        report["outbox"] = {"by_transport": counts, "queued_tailscale": queued}
    report["configured"] = error is None
    if error:
        report["error"] = error
    return report


# ---------------------------------------------------------------------------
# auth
# ---------------------------------------------------------------------------


def authenticate(
    settings: Settings, peer_name: str | None, presented: str | None
) -> Peer:
    """Validate peer identity/secret. Unknown/bad secret=401, disabled=403."""
    if not enabled(settings):
        raise PeerError(403, "transport_disabled", "tailscale transport is disabled")
    try:
        peers = load_peers(settings)
    except ConfigError as exc:
        raise PeerError(500, "transport_misconfigured", str(exc)) from exc
    name = (peer_name or "").strip().lower()
    peer = peers.get(name)
    if peer is None:
        raise PeerError(401, "unauthenticated", "unknown peer")
    if not peer.enabled:
        raise PeerError(403, "peer_disabled", f"peer {name!r} is disabled")
    if not peer.secret:
        raise PeerError(401, "unauthenticated", "peer secret is not configured")
    if not presented:
        raise PeerError(401, "unauthenticated", "peer secret is required")
    if not hmac.compare_digest(str(presented), str(peer.secret)):
        raise PeerError(401, "unauthenticated", "peer secret is invalid")
    return peer


def resolve_peer(settings: Settings, value: str) -> Peer:
    """Resolve ``--to`` (peer name or tailnet IP) for an outbound item."""
    if not enabled(settings):
        raise ConfigError(
            "tailscale transport is disabled (set AGENTS_TRANSPORT_TAILSCALE=on)"
        )
    raw = (value or "").strip()
    if not raw:
        raise ConfigError("tailscale destination peer is required")
    peers = load_peers(settings)
    name = raw.lower()
    peer = peers.get(name)
    if peer is None:
        try:
            host, _ = _split_address(raw)
            host = _host_ip(host, "peer address")
        except ConfigError:
            host = ""
        if host:
            for candidate in peers.values():
                if candidate.host == host:
                    peer = candidate
                    break
    if peer is None:
        known = ", ".join(sorted(peers)) or "(none)"
        raise ConfigError(
            f"unknown tailscale peer {value!r}; configured peers: {known} "
            f"(set {PEERS_ENV} in copilot.env)"
        )
    if not peer.enabled:
        raise ConfigError(f"tailscale peer {peer.name!r} is disabled")
    if not peer.secret:
        raise ConfigError(f"{peer.secret_env} is not set for peer {peer.name!r}")
    return peer


def resolve_targets(settings: Settings, values: list[str] | None) -> list[Peer]:
    names = [str(item).strip() for item in (values or []) if str(item).strip()]
    if not names:
        raise ConfigError("tailscale transport needs --to <peer>")
    return [resolve_peer(settings, item) for item in names]


# ---------------------------------------------------------------------------
# outbound helpers (used by outbox drain)
# ---------------------------------------------------------------------------


def _sender_identity(settings: Settings, peer: Peer) -> tuple[str, str]:
    try:
        sender = location.load(settings).name
    except location.LocationError:
        sender = "local"
    secret = (settings.get(peer_secret_env(sender)) or "").strip() or peer.secret
    return sender, secret


def _headers(peer: Peer, extra: dict[str, str] | None = None, *, sender: str | None = None, secret: str | None = None) -> dict[str, str]:
    headers = {
        "X-Agents-Peer": sender or peer.name,
        "X-Agents-Peer-Secret": secret or peer.secret,
        "X-Agents-Transport": "tailscale",
    }
    if extra:
        headers.update(extra)
    return headers


def _post(
    settings: Settings,
    peer: Peer,
    path: str,
    body: bytes,
    *,
    content_type: str,
    extra_headers: dict[str, str] | None = None,
) -> tuple[int, bytes]:
    sender, secret = _sender_identity(settings, peer)
    headers = _headers(peer, extra_headers, sender=sender, secret=secret)
    headers["Content-Type"] = content_type
    request = Request(
        peer.url(path),
        data=body,
        headers=headers,
        method="POST",
    )
    try:
        opener = build_opener(ProxyHandler({}))
        with opener.open(request, timeout=NETWORK_TIMEOUT) as response:
            return response.status, response.read()
    except HTTPError as exc:
        return exc.code, exc.read()
    except URLError as exc:
        raise RuntimeError(f"peer {peer.name} unreachable: {exc.reason}") from exc
    except (OSError, TimeoutError) as exc:
        raise RuntimeError(f"peer {peer.name} request failed: {exc}") from exc


def deliver(conn, settings: Settings, item) -> bool:
    """Deliver one tailscale outbox row. Bounded retries/backoff, never drops."""
    from . import outbox  # local import avoids an import cycle at module load

    peer_name = item.recipients[0] if item.recipients else ""
    attempts = int(item.attempts or 0) + 1
    conn.execute(
        "UPDATE outbox SET status = 'sending', attempts = ?, sending_at = ?, error = NULL "
        "WHERE id = ?",
        (attempts, db.iso(), item.id),
    )
    try:
        peer = resolve_peer(settings, peer_name)
        if item.kind in ("snapshot", "file") and item.attachments:
            status, body_text = _deliver_upload_item(settings, peer, item)
        else:
            status, body_text = _deliver_message_item(settings, peer, item)
        if status not in (200, 201, 202):
            detail = body_text.decode("utf-8", "replace")[:500]
            raise RuntimeError(f"peer returned HTTP {status}: {detail}")
    except Exception as exc:  # delivery failures are recorded, never raised
        error = str(exc)[:2000]
        if attempts >= outbox.MAX_ATTEMPTS:
            if _requeue_on_email(conn, settings, item, peer_name, error):
                return False
            conn.execute(
                "UPDATE outbox SET status = 'failed', error = ?, sending_at = NULL, "
                "next_attempt_at = NULL WHERE id = ?",
                (error, item.id),
            )
            db.audit(
                conn,
                "outbox",
                "outbox.peer_failed",
                item.id,
                {
                    "transport": "tailscale",
                    "peer": peer_name,
                    "attempts": attempts,
                    "error": error,
                    "alert": True,
                },
            )
        else:
            delay = BACKOFF_SECONDS[min(attempts - 1, len(BACKOFF_SECONDS) - 1)]
            next_at = db.iso_shift(delay)
            conn.execute(
                "UPDATE outbox SET status = 'queued', error = ?, sending_at = NULL, "
                "next_attempt_at = ? WHERE id = ?",
                (error, next_at, item.id),
            )
            db.audit(
                conn,
                "outbox",
                "outbox.peer_retry",
                item.id,
                {
                    "transport": "tailscale",
                    "peer": peer_name,
                    "attempts": attempts,
                    "next_attempt_at": next_at,
                    "error": error,
                },
            )
        print(f"tailscale delivery failed ({item.id} -> {peer_name}): {exc}", file=sys.stderr)
        return False
    conn.execute(
        "UPDATE outbox SET status = 'sent', error = NULL, sending_at = NULL, "
        "sent_at = ?, next_attempt_at = NULL WHERE id = ?",
        (db.iso(), item.id),
    )
    if item.agent_message_id:
        conn.execute(
            "UPDATE email_messages SET status = 'sent', error = NULL WHERE message_id = ?",
            (item.message_id,),
        )
    db.audit(
        conn,
        "outbox",
        "outbox.sent",
        item.id,
        {
            "transport": "tailscale",
            "peer": peer_name,
            "message": item.agent_message_id,
            "idempotent": status == 200,
        },
    )
    return True


def _requeue_on_email(conn, settings: Settings, item, peer_name: str, error: str) -> bool:
    """Optional explicit fallback ``AGENTS_TRANSPORT_POLICY=tailscale,email``."""
    if not fallback_to_email(settings):
        return False
    from .notifier import load_email_config

    config = load_email_config(settings)
    if config is None:
        return False
    try:
        site = location.load(settings)
        address = site.peer_address(peer_name)
    except location.LocationError:
        address = None
    if not address:
        return False
    conn.execute(
        "UPDATE outbox SET transport = 'email', sender = ?, recipients = ?, status = 'queued', "
        "attempts = 0, error = NULL, sending_at = NULL, next_attempt_at = NULL WHERE id = ?",
        (config.sender, address, item.id),
    )
    db.audit(
        conn,
        "outbox",
        "outbox.fallback",
        item.id,
        {
            "from_transport": "tailscale",
            "to_transport": "email",
            "peer": peer_name,
            "to": address,
            "error": error,
        },
    )
    return True


def _deliver_message_item(settings: Settings, peer: Peer, item) -> tuple[int, bytes]:
    payload = {
        "envelope_version": "0",
        "caller_task_id": item.id,
        "task_class": "task",
        "subject": item.subject,
        "body": item.body,
        "priority": "normal",
    }
    if item.root_id:
        payload["thread_id"] = item.root_id
    if item.in_reply_to:
        payload["reply_to"] = item.in_reply_to
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return _post(settings, peer, "/api/peer/messages", body, content_type="application/json")


FILE_MANIFEST_RE = re.compile(
    r"^agents-file-manifest-(?P<upload_id>[A-Za-z0-9_.-]+)\.json$"
)
FILE_CHUNK_RE = re.compile(
    r"^agents-file-chunk-(?P<upload_id>[A-Za-z0-9_.-]+)-(?P<index>\d{4})\.bin$"
)
_CHUNK_BODY_RE = re.compile(r"chunk:\s*(\d+)\s+of\s+(\d+)")


def _deliver_upload_item(settings: Settings, peer: Peer, item) -> tuple[int, bytes]:
    path = Path(item.attachments[0])
    if not path.is_file():
        raise RuntimeError(f"attachment missing at delivery: {path}")
    name = path.name
    if snapshot.MANIFEST_NAME_RE.match(name):
        doc = json.loads(path.read_text(encoding="utf-8"))
        snapshot_id = doc.get("snapshot_id") or ""
        raw = path.read_bytes()
        headers = {
            HEADER_PART: "manifest",
            HEADER_KIND: "snapshot",
            HEADER_SNAPSHOT: str(snapshot_id),
            HEADER_SHA256: hashlib.sha256(raw).hexdigest(),
            HEADER_SIZE: str(len(raw)),
        }
        return _post(settings, peer, "/api/peer/chunks", raw, content_type="application/json", extra_headers=headers)
    match = snapshot.CHUNK_NAME_RE.match(name)
    if match:
        meta, raw = snapshot._parse_chunk_payload(path.read_bytes())
        headers = {
            HEADER_PART: "chunk",
            HEADER_KIND: "snapshot",
            HEADER_SNAPSHOT: meta["snapshot_id"],
            HEADER_INDEX: str(meta["index"]),
            HEADER_TOTAL: str(meta["total"]),
            HEADER_SIZE: str(meta["size"]),
            HEADER_SHA256: meta["sha256"],
        }
        return _post(settings, peer, "/api/peer/chunks", raw, content_type="application/octet-stream", extra_headers=headers)
    match = FILE_MANIFEST_RE.match(name)
    if match:
        raw = path.read_bytes()
        try:
            doc = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise RuntimeError("file manifest is not valid JSON") from exc
        upload_id = str(doc.get("snapshot_id") or match.group("upload_id"))
        headers = {
            HEADER_PART: "manifest",
            HEADER_KIND: "file",
            HEADER_SNAPSHOT: upload_id,
            HEADER_SHA256: hashlib.sha256(raw).hexdigest(),
            HEADER_SIZE: str(len(raw)),
        }
        return _post(settings, peer, "/api/peer/chunks", raw, content_type="application/json", extra_headers=headers)
    match = FILE_CHUNK_RE.match(name)
    if match:
        raw = path.read_bytes()
        body_match = _CHUNK_BODY_RE.search(item.body or "")
        index = int(match.group("index"))
        total = int(body_match.group(2)) if body_match else 0
        headers = {
            HEADER_PART: "chunk",
            HEADER_KIND: "file",
            HEADER_SNAPSHOT: match.group("upload_id"),
            HEADER_INDEX: str(index),
            HEADER_TOTAL: str(total),
            HEADER_SIZE: str(len(raw)),
            HEADER_SHA256: hashlib.sha256(raw).hexdigest(),
        }
        return _post(settings, peer, "/api/peer/chunks", raw, content_type="application/octet-stream", extra_headers=headers)
    raise RuntimeError(f"unrecognized peer transport attachment: {name}")


# ---------------------------------------------------------------------------
# inbound envelope
# ---------------------------------------------------------------------------


def _check_peer_fields(payload: dict) -> None:
    privileged = sorted(set(payload) & PEER_PRIVILEGED_FIELDS)
    if privileged:
        raise PeerError(
            400,
            "envelope_invalid",
            f"privileged field(s) not callable: {', '.join(privileged)}",
        )
    unknown = sorted(set(payload) - PEER_ALLOWED_FIELDS)
    if unknown:
        raise PeerError(400, "envelope_invalid", f"unknown field(s): {', '.join(unknown)}")


def _content_hash(payload: dict, agent: str, msg_type: str) -> str:
    canonical = {
        "agent": agent,
        "type": msg_type,
        "project": payload.get("project") or None,
        "priority": str(payload.get("priority") or "normal").lower(),
        "subject": str(payload.get("subject") or ""),
        "body": str(payload.get("body") or ""),
        "refs": payload.get("refs") or {},
        "deadline_seconds": payload.get("deadline_seconds"),
    }
    return "sha256:" + hashlib.sha256(
        json.dumps(canonical, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _default_agent(settings: Settings, org) -> str:
    config = email_intake.load_config(settings)
    name = config.default_agent if config is not None else "main"
    if name not in org.agents:
        name = "main" if "main" in org.agents else (sorted(org.agents)[0] if org.agents else "main")
    return name


def _route_agent(settings: Settings, org, subject: str, body: str) -> str:
    agents = set(org.agents)
    return email_intake._route_agent(
        subject, body, {}, agents, _default_agent(settings, org)
    )


def ingest_message(
    conn,
    settings: Settings,
    org,
    payload: dict,
    peer: Peer,
    *,
    remote: str = "",
) -> tuple[dict, int]:
    if not isinstance(payload, dict):
        raise PeerError(400, "envelope_invalid", "body must be an object")
    _check_peer_fields(payload)
    version = payload.get("envelope_version", "0")
    if not isinstance(version, str) or version != "0":
        raise PeerError(400, "envelope_invalid", f"unsupported envelope_version {version!r}")
    caller_task_id = payload.get("caller_task_id") or payload.get("peer_task_id")
    if not isinstance(caller_task_id, str) or not caller_task_id.strip() or " " in caller_task_id.strip():
        raise PeerError(400, "envelope_invalid", "'caller_task_id' must be 1-128 visible characters")
    caller_task_id = caller_task_id.strip()

    agent_raw = payload.get("agent") or payload.get("to")
    if agent_raw is not None and not isinstance(agent_raw, str):
        raise PeerError(400, "envelope_invalid", "'agent' must be a string")
    subject_raw = payload.get("subject")
    body_raw = payload.get("body")
    if not isinstance(subject_raw, str) or not subject_raw.strip():
        raise PeerError(400, "envelope_invalid", "'subject' is required")
    subject = subject_raw.strip()
    if len(subject) > 200:
        raise PeerError(400, "envelope_invalid", "'subject' must be <= 200 characters")
    if not isinstance(body_raw, str) or not body_raw.strip():
        raise PeerError(400, "envelope_invalid", "'body' is required")
    body = body_raw

    agent = (agent_raw or "").strip().lower()
    if not agent:
        agent = _route_agent(settings, org, subject, body)
    if agent not in org.agents:
        raise PeerError(403, "agent_not_allowed", f"agent {agent!r} is not configured")
    agent_cfg = org.agents[agent]
    if not getattr(agent_cfg, "enabled", True):
        raise PeerError(403, "agent_disabled", f"agent {agent!r} is disabled")

    task_class = str(payload.get("task_class") or payload.get("type") or "task").strip().lower()
    if task_class not in (set(ingress.TASK_CLASSES) | set(MESSAGE_TYPES)):
        raise PeerError(400, "envelope_invalid", f"'task_class' is invalid: {task_class!r}")
    if task_class not in MESSAGE_TYPES:
        task_class = "task"

    project = str(payload.get("project") or "").strip() or None
    if project is not None:
        if project not in getattr(org, "projects", {}):
            raise PeerError(422, "project_unknown", f"project {project!r} is not registered")
        project_cfg = org.projects[project]
        if str(getattr(project_cfg, "scope", "deliverable")).lower() != "deliverable":
            raise PeerError(
                403,
                "project_not_deliverable",
                f"project {project!r} is maintenance-only at this site",
            )

    priority = str(payload.get("priority") or "normal").lower()
    if priority not in PRIORITIES:
        raise PeerError(400, "envelope_invalid", f"'priority' must be one of {', '.join(PRIORITIES)}")

    deadline_seconds = payload.get("deadline_seconds")
    if deadline_seconds is not None:
        if isinstance(deadline_seconds, bool) or not isinstance(deadline_seconds, int) or not 60 <= deadline_seconds <= 86400:
            raise PeerError(400, "envelope_invalid", "'deadline_seconds' must be an integer 60..86400")

    refs_in = payload.get("refs") or {}
    if not isinstance(refs_in, dict):
        raise PeerError(400, "envelope_invalid", "'refs' must be an object")
    try:
        ingress._check_refs_scope(refs_in)
        ingress._check_refs_fields(refs_in)
    except ingress.CallerError as exc:
        raise PeerError(exc.status, exc.code, exc.message) from exc
    try:
        refs_bytes = len(json.dumps(refs_in, default=str).encode("utf-8"))
    except (TypeError, ValueError) as exc:
        raise PeerError(400, "envelope_invalid", "'refs' must be JSON-serialisable") from exc
    if refs_bytes > 4096:
        raise PeerError(400, "envelope_invalid", "'refs' must be <= 4 KB")

    content_hash = _content_hash(payload, agent, task_class)
    idem = f"peer:{peer.name}:{caller_task_id}"
    existing = conn.execute(
        "SELECT id, root_id, state, refs_json FROM messages WHERE idempotency_key = ?",
        (idem,),
    ).fetchone()
    if existing is not None:
        stored_refs = db.loads(existing["refs_json"], {}) or {}
        stored = stored_refs.get("peer") or {}
        if stored.get("content_hash") and stored["content_hash"] != content_hash:
            raise PeerError(
                409,
                "idempotency_conflict",
                "caller_task_id reused with a different body",
            )
        db.audit(
            conn,
            f"peer:{peer.name}",
            "peer.replay",
            existing["id"],
            {"peer": peer.name, "caller_task_id": caller_task_id},
        )
        return (
            {
                "task_id": existing["id"],
                "thread_id": existing["root_id"],
                "state": existing["state"],
                "idempotent_replay": True,
                "peer": peer.name,
                "transport": "tailscale",
            },
            200,
        )

    refs = dict(refs_in)
    refs["peer"] = {
        "id": peer.name,
        "caller_task_id": caller_task_id,
        "remote": remote or peer.host,
        "content_hash": content_hash,
        "transport": "tailscale",
    }
    refs["peer_id"] = peer.name
    refs["transport"] = "tailscale"
    thread_id = payload.get("thread_id") if isinstance(payload.get("thread_id"), str) and payload.get("thread_id").strip() else None
    reply_to = payload.get("reply_to") if isinstance(payload.get("reply_to"), str) and payload.get("reply_to").strip() else None
    envelope = Envelope.from_dict(
        {
            "to": agent,
            "from": f"peer:{peer.name}",
            "type": task_class,
            "subject": subject,
            "body": body,
            "project": project,
            "priority": priority,
            "reply_to": reply_to,
            "root_id": thread_id,
            "idempotency_key": idem,
            "max_attempts": settings.max_attempts,
            "expects_reply": bool(payload.get("expects_reply", False)),
            "refs": refs,
        }
    )
    try:
        message_id = inbox.enqueue(
            conn, envelope, inbox.Mailbox(settings.mail_dir), list(org.agents), org=org
        )
    except ValidationError as exc:
        raise PeerError(400, "envelope_invalid", str(exc)) from exc
    db.audit(
        conn,
        f"peer:{peer.name}",
        "peer.accepted",
        message_id,
        {
            "peer": peer.name,
            "caller_task_id": caller_task_id,
            "transport": "tailscale",
            "remote": remote or peer.host,
        },
    )
    return (
        {
            "task_id": message_id,
            "thread_id": envelope.root_id or message_id,
            "state": "queued",
            "idempotent_replay": False,
            "peer": peer.name,
            "transport": "tailscale",
        },
        202,
    )


# ---------------------------------------------------------------------------
# inbound chunked files/snapshots
# ---------------------------------------------------------------------------


def _header(headers, name: str) -> str:
    if headers is None:
        return ""
    value = headers.get(name)
    if value is None and hasattr(headers, "items"):
        for key, candidate in headers.items():
            if str(key).lower() == name.lower():
                value = candidate
                break
    return str(value or "").strip()


def _int_header(headers, name: str) -> int:
    raw = _header(headers, name)
    try:
        return int(raw or "0")
    except ValueError as exc:
        raise PeerError(400, "chunk_invalid", f"invalid {name}") from exc


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _validate_manifest(doc: object, expected_id: str, kind: str, peer: Peer) -> dict:
    if not isinstance(doc, dict):
        raise PeerError(400, "manifest_invalid", "manifest is not a JSON object")
    if kind == "snapshot":
        try:
            manifest = snapshot._validate_manifest(doc, expected_id)
        except snapshot.SnapshotError as exc:
            raise PeerError(400, "manifest_invalid", str(exc)) from exc
        if manifest["source_site"] != peer.name:
            raise PeerError(400, "manifest_invalid", "manifest source_site does not match the peer")
        return manifest
    fmt = doc.get("format")
    if fmt not in (FILE_FORMAT, snapshot.FORMAT):
        raise PeerError(400, "manifest_invalid", "unsupported file manifest format")
    upload_id = doc.get("snapshot_id") or doc.get("file_id") or doc.get("id")
    if not isinstance(upload_id, str) or not UPLOAD_ID_RE.fullmatch(upload_id) or upload_id != expected_id:
        raise PeerError(400, "manifest_invalid", "manifest id is invalid")
    if ".." in upload_id or "/" in upload_id or "\\" in upload_id:
        raise PeerError(400, "manifest_invalid", "manifest id is invalid")
    source_site = doc.get("source_site") or peer.name
    if not isinstance(source_site, str) or source_site != peer.name:
        raise PeerError(400, "manifest_invalid", "manifest source_site does not match the peer")
    raw_name = doc.get("filename")
    if not isinstance(raw_name, str) or not raw_name or len(raw_name) > 120:
        raise PeerError(400, "manifest_invalid", "manifest filename is invalid")
    filename = attachments.safe_filename(raw_name, fallback="attachment.bin")
    if filename != raw_name:
        raise PeerError(400, "manifest_invalid", "manifest filename is not sanitized")
    size = doc.get("size")
    if not _is_int(size) or size <= 0 or size > snapshot.MAX_SNAPSHOT_BYTES:
        raise PeerError(400, "manifest_invalid", "manifest size is invalid")
    sha256 = doc.get("sha256")
    if not isinstance(sha256, str) or not snapshot.SHA256_RE.fullmatch(sha256):
        raise PeerError(400, "manifest_invalid", "manifest sha256 is invalid")
    chunk_size = doc.get("chunk_size", DEFAULT_CHUNK_BYTES)
    if not _is_int(chunk_size) or not snapshot.MIN_CHUNK_BYTES <= chunk_size <= snapshot.MAX_CHUNK_BYTES:
        raise PeerError(400, "manifest_invalid", "manifest chunk_size is invalid")
    chunks = doc.get("chunks")
    if not isinstance(chunks, list) or not chunks or len(chunks) > snapshot.MAX_CHUNKS:
        raise PeerError(400, "manifest_invalid", "manifest chunks list is invalid")
    if len(chunks) != (size + chunk_size - 1) // chunk_size:
        raise PeerError(400, "manifest_invalid", "manifest chunk count does not match size/chunk_size")
    normalized = []
    remaining = size
    for position, entry in enumerate(chunks, 1):
        if not isinstance(entry, dict):
            raise PeerError(400, "manifest_invalid", "manifest chunk entry is invalid")
        index = entry.get("index")
        chunk_bytes = entry.get("size")
        digest = entry.get("sha256")
        expected_size = min(chunk_size, remaining)
        if not _is_int(index) or index != position:
            raise PeerError(400, "manifest_invalid", "manifest chunk index is invalid")
        if not _is_int(chunk_bytes) or chunk_bytes != expected_size:
            raise PeerError(400, "manifest_invalid", "manifest chunk size is invalid")
        if not isinstance(digest, str) or not snapshot.SHA256_RE.fullmatch(digest):
            raise PeerError(400, "manifest_invalid", "manifest chunk sha256 is invalid")
        normalized.append({"index": index, "size": chunk_bytes, "sha256": digest})
        remaining -= chunk_bytes
    created_at = doc.get("created_at")
    if not isinstance(created_at, str) or not created_at or len(created_at) > 64:
        raise PeerError(400, "manifest_invalid", "manifest created_at is invalid")
    return {
        "format": FILE_FORMAT,
        "snapshot_id": upload_id,
        "source_site": peer.name,
        "filename": filename,
        "size": size,
        "sha256": sha256,
        "chunk_size": chunk_size,
        "chunks": normalized,
        "created_at": created_at,
    }


def _file_root(settings: Settings) -> Path:
    return settings.home / "inbox" / "attachments"


def _file_dir(settings: Settings, upload_id: str) -> Path:
    if not UPLOAD_ID_RE.fullmatch(upload_id):
        raise PeerError(400, "chunk_invalid", f"invalid upload id: {upload_id!r}")
    return _file_root(settings) / upload_id


def _chunk_paths(directory: Path, index: int) -> tuple[Path, Path]:
    return (
        directory / "chunks" / f"chunk-{index:04d}.bin",
        directory / "chunks" / f"chunk-{index:04d}.json",
    )


def _read_chunk_meta(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _stored_manifest(directory: Path, upload_id: str, kind: str, peer: Peer) -> dict | None:
    path = directory / "manifest.json"
    if not path.is_file():
        return None
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    try:
        return _validate_manifest(doc, upload_id, kind, peer)
    except PeerError:
        return None


def _file_chunk_meta_path(directory: Path, index: int) -> Path:
    return _chunk_paths(directory, index)[1]


def _file_ingest_manifest(
    conn,
    settings: Settings,
    peer: Peer,
    upload_id: str,
    raw_manifest: bytes,
    *,
    message_id: str,
) -> tuple[dict, int]:
    try:
        doc = json.loads(raw_manifest.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise PeerError(400, "manifest_invalid", "snapshot manifest is not valid JSON") from exc
    manifest = _validate_manifest(doc, upload_id, "file", peer)
    directory = _file_dir(settings, upload_id)
    existing = _stored_manifest(directory, upload_id, "file", peer)
    if existing is not None:
        if existing != manifest:
            raise PeerError(409, "manifest_conflict", "a different manifest is already stored for this upload")
        db.audit(
            conn,
            "peer",
            "peer.file_received",
            upload_id,
            {"kind": "manifest", "duplicate": True, "peer": peer.name, "message_id": message_id},
        )
        return (
            {
                "status": "accepted",
                "kind": "manifest",
                "snapshot_id": upload_id,
                "duplicate": True,
                "chunks": len(manifest["chunks"]),
                "size": manifest["size"],
                "sha256": manifest["sha256"],
            },
            200,
        )
    chunks_dir = directory / "chunks"
    stored_indices: set[int] = set()
    if chunks_dir.is_dir():
        for path in chunks_dir.iterdir():
            if path.name.startswith("chunk-") and path.name.endswith(".json"):
                stem = path.name[len("chunk-") : -len(".json")]
                if stem.isdigit():
                    stored_indices.add(int(stem))
    for index in sorted(stored_indices):
        if index > len(manifest["chunks"]):
            raise PeerError(409, "chunk_conflict", f"stored chunk {index} is not in the manifest")
        bin_path, meta_path = _chunk_paths(directory, index)
        meta = _read_chunk_meta(meta_path)
        expected = manifest["chunks"][index - 1]
        if (
            meta is None
            or meta.get("snapshot_id") != upload_id
            or meta.get("total") != len(manifest["chunks"])
            or meta.get("index") != index
            or meta.get("size") != expected["size"]
            or meta.get("sha256") != expected["sha256"]
            or not bin_path.is_file()
        ):
            raise PeerError(409, "chunk_conflict", f"stored chunk {index} conflicts with the manifest")
    directory.mkdir(parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
    snapshot._write_atomic(
        directory / "manifest.json",
        (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8"),
    )
    snapshot._write_atomic(
        directory / "manifest.meta.json",
        (
            json.dumps(
                {
                    "sender": peer.host,
                    "origin_site": peer.name,
                    "message_id": message_id,
                    "received_at": db.iso(),
                    "transport": "tailscale",
                },
                sort_keys=True,
            )
            + "\n"
        ).encode("utf-8"),
    )
    db.audit(
        conn,
        "peer",
        "peer.file_received",
        upload_id,
        {
            "kind": "manifest",
            "peer": peer.name,
            "message_id": message_id,
            "chunks": len(manifest["chunks"]),
            "size": manifest["size"],
            "sha256": manifest["sha256"],
        },
    )
    return (
        {
            "status": "accepted",
            "kind": "manifest",
            "snapshot_id": upload_id,
            "duplicate": False,
            "chunks": len(manifest["chunks"]),
            "size": manifest["size"],
            "sha256": manifest["sha256"],
        },
        202,
    )


def _file_ingest_chunk(
    conn,
    settings: Settings,
    peer: Peer,
    upload_id: str,
    index: int,
    raw: bytes,
    meta: dict,
    *,
    message_id: str,
) -> tuple[dict, int]:
    total = meta.get("total")
    size = meta.get("size")
    sha256 = meta.get("sha256")
    if (
        not _is_int(total)
        or not 1 <= total <= snapshot.MAX_CHUNKS
        or not _is_int(index)
        or not 1 <= index <= total
    ):
        raise PeerError(400, "chunk_invalid", "chunk index/total is invalid")
    if not _is_int(size) or not 1 <= size <= snapshot.MAX_CHUNK_BYTES:
        raise PeerError(400, "chunk_invalid", "chunk size is invalid")
    if not isinstance(sha256, str) or not snapshot.SHA256_RE.fullmatch(sha256):
        raise PeerError(400, "chunk_invalid", "chunk sha256 is invalid")
    if len(raw) != size or hashlib.sha256(raw).hexdigest() != sha256:
        raise PeerError(400, "chunk_invalid", "chunk bytes do not match size/sha256")
    directory = _file_dir(settings, upload_id)
    manifest = _stored_manifest(directory, upload_id, "file", peer)
    if (directory / "manifest.json").exists() and manifest is None:
        raise PeerError(409, "manifest_conflict", "stored manifest is invalid")
    if manifest is not None:
        if meta.get("total") != len(manifest["chunks"]) or index > len(manifest["chunks"]):
            raise PeerError(409, "chunk_conflict", "snapshot chunk count does not match the manifest")
        expected = manifest["chunks"][index - 1]
        if meta.get("size") != expected["size"] or meta.get("sha256") != expected["sha256"]:
            raise PeerError(409, "chunk_conflict", "snapshot chunk does not match the manifest")
    bin_path, meta_path = _chunk_paths(directory, index)
    old_meta = _read_chunk_meta(meta_path)
    if bin_path.exists() or meta_path.exists():
        if (
            old_meta is not None
            and old_meta.get("snapshot_id") == upload_id
            and old_meta.get("index") == index
            and old_meta.get("total") == total
            and old_meta.get("size") == size
            and old_meta.get("sha256") == sha256
            and bin_path.is_file()
            and bin_path.stat().st_size == size
            and hashlib.sha256(bin_path.read_bytes()).hexdigest() == sha256
        ):
            db.audit(
                conn,
                "peer",
                "peer.file_received",
                upload_id,
                {"kind": "chunk", "index": index, "duplicate": True, "peer": peer.name, "message_id": message_id},
            )
            return (
                {
                    "status": "accepted",
                    "kind": "chunk",
                    "snapshot_id": upload_id,
                    "index": index,
                    "total": total,
                    "duplicate": True,
                },
                200,
            )
        raise PeerError(409, "chunk_conflict", f"a different chunk {index} is already stored")
    directory.mkdir(parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
    sidecar = {
        "format": FILE_FORMAT,
        "snapshot_id": upload_id,
        "index": index,
        "total": total,
        "size": size,
        "sha256": sha256,
        "sender": peer.host,
        "origin_site": peer.name,
        "message_id": message_id,
        "received_at": db.iso(),
        "transport": "tailscale",
    }
    snapshot._write_atomic(bin_path, raw)
    snapshot._write_atomic(meta_path, (json.dumps(sidecar, sort_keys=True) + "\n").encode("utf-8"))
    db.audit(
        conn,
        "peer",
        "peer.file_received",
        upload_id,
        {
            "kind": "chunk",
            "index": index,
            "total": total,
            "size": size,
            "sha256": sha256,
            "peer": peer.name,
            "message_id": message_id,
        },
    )
    return (
        {
            "status": "accepted",
            "kind": "chunk",
            "snapshot_id": upload_id,
            "index": index,
            "total": total,
            "duplicate": False,
        },
        202,
    )


def _snapshot_ingest_part(
    conn,
    settings: Settings,
    peer: Peer,
    upload_id: str,
    *,
    part: str,
    raw: bytes,
    meta: dict | None,
    message_id: str,
) -> tuple[dict, int]:
    try:
        snapshot._snapshot_dir(settings, upload_id)
    except snapshot.SnapshotError as exc:
        raise PeerError(400, "chunk_invalid", str(exc)) from exc
    if part == "manifest":
        parsed = {
            "message_id": message_id,
            "sender": peer.host,
            "origin_site": peer.name,
            "transport": "tailscale",
            "received_at": db.iso(),
            "auth_ok": True,
            "snapshot_parts": [
                {
                    "filename": f"agents-snapshot-manifest-{upload_id}.txt",
                    "content_type": "text/plain",
                    "payload": raw,
                }
            ],
            "attachment_parts": [],
        }
    else:
        if meta is None:
            raise PeerError(400, "chunk_invalid", "chunk metadata is required")
        required = ("index", "total", "size", "sha256")
        if any(key not in meta for key in required):
            raise PeerError(400, "chunk_invalid", "chunk metadata is incomplete")
        header = {
            "format": snapshot.FORMAT,
            "snapshot_id": upload_id,
            "index": meta["index"],
            "total": meta["total"],
            "size": meta["size"],
            "sha256": meta["sha256"],
        }
        try:
            wrapped = snapshot._chunk_part(header, raw)
        except snapshot.SnapshotError as exc:
            raise PeerError(400, "chunk_invalid", str(exc)) from exc
        parsed = {
            "message_id": message_id,
            "sender": peer.host,
            "origin_site": peer.name,
            "transport": "tailscale",
            "received_at": db.iso(),
            "auth_ok": True,
            "snapshot_parts": [
                {
                    "filename": f"agents-snapshot-chunk-{upload_id}-{int(meta['index']):04d}.txt",
                    "content_type": "text/plain",
                    "payload": wrapped,
                }
            ],
            "attachment_parts": [],
        }
    outcome = snapshot.ingest_inbound(conn, settings, parsed)
    if outcome.get("status") == "snapshot_rejected":
        reason = str(outcome.get("error") or "snapshot rejected")
        status = 409 if any(
            word in reason
            for word in ("conflict", "different", "does not match the manifest", "already stored")
        ) else 400
        raise PeerError(status, "chunk_conflict" if status == 409 else "chunk_invalid", reason)
    duplicate = bool(outcome.get("duplicate"))
    return outcome, 200 if duplicate else 202


def _decode_b64(value: str) -> bytes:
    try:
        return base64.b64decode(value.encode("ascii"), validate=True)
    except (binascii.Error, UnicodeEncodeError, ValueError) as exc:
        raise PeerError(400, "chunk_invalid", "data is not valid base64") from exc


def ingest_chunk_request(
    conn,
    settings: Settings,
    peer: Peer,
    headers,
    raw: bytes,
    *,
    path: str = "/api/peer/chunks",
) -> tuple[dict, int]:
    """Store one opaque file/snapshot manifest or chunk; never execute it."""
    part_header = _header(headers, HEADER_PART).lower()
    if part_header:
        kind = _header(headers, HEADER_KIND).lower() or (
            "snapshot" if "snapshot" in path else "file"
        )
        if kind not in ("snapshot", "file"):
            raise PeerError(400, "chunk_invalid", f"unknown chunk kind {kind!r}")
        upload_id = _header(headers, HEADER_SNAPSHOT)
        if not upload_id:
            raise PeerError(400, "chunk_invalid", "snapshot id header is required")
        part = "manifest" if part_header in ("manifest", "manifest_blob") else "chunk"
        if part == "manifest":
            if len(raw) > attachments.MAX_FILE_BYTES:
                raise PeerError(400, "manifest_invalid", "manifest exceeds the size cap")
        elif len(raw) > snapshot.MAX_CHUNK_BYTES:
            raise PeerError(400, "chunk_invalid", "chunk exceeds the size cap")
        message_id = f"peer:{peer.name}:{kind}:{upload_id}:{part}:{_header(headers, HEADER_INDEX) or '0'}"
        meta = None
        if part == "chunk":
            meta = {
                "index": _int_header(headers, HEADER_INDEX),
                "total": _int_header(headers, HEADER_TOTAL),
                "size": _int_header(headers, HEADER_SIZE),
                "sha256": _header(headers, HEADER_SHA256),
            }
        if kind == "snapshot":
            return _snapshot_ingest_part(
                conn,
                settings,
                peer,
                upload_id,
                part=part,
                raw=raw,
                meta=meta,
                message_id=message_id,
            )
        if part == "manifest":
            return _file_ingest_manifest(
                conn, settings, peer, upload_id, raw, message_id=message_id
            )
        return _file_ingest_chunk(
            conn, settings, peer, upload_id, meta["index"], raw, meta, message_id=message_id
        )

    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise PeerError(400, "chunk_invalid", "chunk body must be JSON or header-framed bytes") from exc
    if not isinstance(payload, dict):
        raise PeerError(400, "chunk_invalid", "chunk body must be an object")
    kind = str(payload.get("kind") or ("snapshot" if "snapshot" in path else "file")).strip().lower()
    if kind in ("attachment", "attachments"):
        kind = "file"
    if kind not in ("snapshot", "file"):
        raise PeerError(400, "chunk_invalid", f"unknown chunk kind {kind!r}")
    upload_id = str(payload.get("snapshot_id") or payload.get("file_id") or payload.get("id") or "").strip()
    if not upload_id:
        raise PeerError(400, "chunk_invalid", "snapshot_id is required")
    part = str(payload.get("part") or "").strip().lower()
    if not part:
        part = "manifest" if "chunks" in payload and "index" not in payload else "chunk"
    if part in ("manifest_blob",):
        part = "manifest"
    if part not in ("manifest", "chunk"):
        raise PeerError(400, "chunk_invalid", f"unknown chunk part {part!r}")
    message_id = f"peer:{peer.name}:{kind}:{upload_id}:{part}:{payload.get('index') or '0'}"

    if part == "manifest":
        manifest_doc = payload.get("manifest")
        if isinstance(manifest_doc, dict):
            raw_manifest = json.dumps(manifest_doc, sort_keys=True).encode("utf-8")
        elif isinstance(payload.get("data"), str):
            raw_manifest = _decode_b64(payload["data"])
        else:
            raw_manifest = json.dumps(payload, sort_keys=True).encode("utf-8")
        if kind == "snapshot":
            return _snapshot_ingest_part(
                conn,
                settings,
                peer,
                upload_id,
                part="manifest",
                raw=raw_manifest,
                meta=None,
                message_id=message_id,
            )
        return _file_ingest_manifest(
            conn, settings, peer, upload_id, raw_manifest, message_id=message_id
        )

    data = payload.get("data")
    if data is None:
        data = payload.get("data_b64")
    if isinstance(data, str):
        raw_chunk = _decode_b64(data)
    else:
        raise PeerError(400, "chunk_invalid", "chunk 'data' base64 is required")
    meta = {
        "index": payload.get("index"),
        "total": payload.get("total"),
        "size": payload.get("size"),
        "sha256": payload.get("sha256"),
    }
    if kind == "snapshot":
        if not _is_int(meta["index"]):
            raise PeerError(400, "chunk_invalid", "chunk index must be an integer")
        return _snapshot_ingest_part(
            conn,
            settings,
            peer,
            upload_id,
            part="chunk",
            raw=raw_chunk,
            meta=meta,
            message_id=message_id,
        )
    if not _is_int(meta["index"]):
        raise PeerError(400, "chunk_invalid", "chunk index must be an integer")
    return _file_ingest_chunk(
        conn, settings, peer, upload_id, meta["index"], raw_chunk, meta, message_id=message_id
    )


# ---------------------------------------------------------------------------
# HTTP handler glue
# ---------------------------------------------------------------------------


def is_peer_path(path: str) -> bool:
    return path in PEER_PATHS


def handle_post(
    settings: Settings,
    org,
    path: str,
    headers,
    raw: bytes,
    *,
    conn=None,
    remote: str = "",
) -> tuple[int, dict]:
    """Authenticated handler shared by the panel listener and ``:8789``."""
    if not is_peer_path(path):
        return 404, {"error": "no route for " + path}
    try:
        peer = authenticate(
            settings,
            _header(headers, "X-Agents-Peer"),
            _header(headers, "X-Agents-Peer-Secret"),
        )
        if len(raw) > MAX_BODY_BYTES:
            raise PeerError(413, "payload_too_large", f"body exceeds {MAX_BODY_BYTES} bytes")
        own_conn = conn is None
        if own_conn:
            conn = db.connect(settings.db_path)
            db.init_db(conn)
        try:
            if path in MESSAGE_PATHS:
                try:
                    payload = json.loads(raw.decode("utf-8") or "{}")
                except (UnicodeDecodeError, ValueError) as exc:
                    raise PeerError(400, "envelope_invalid", "invalid JSON body") from exc
                body, status = ingest_message(
                    conn, settings, org, payload, peer, remote=remote
                )
                return status, body
            body, status = ingest_chunk_request(
                conn, settings, peer, headers, raw, path=path
            )
            return status, body
        finally:
            if own_conn:
                conn.close()
    except PeerError as exc:
        return exc.status, exc.to_dict()
    except ConfigError as exc:
        return 500, {"error": {"code": "transport_misconfigured", "message": str(exc)}}
    except Exception as exc:  # pragma: no cover - defensive
        return 500, {"error": {"code": "internal_error", "message": f"{type(exc).__name__}: {exc}"}}


class PeerHandler(BaseHTTPRequestHandler):
    """Minimal listener for the tailnet peer endpoint (no panel routes)."""

    settings: Settings
    org = None
    server_version = "agents-peer/1"

    def log_message(self, fmt, *args):  # keep the console clean
        pass

    def _conn(self):
        return db.connect(self.settings.db_path)

    def _json(self, payload, status: int = 200) -> None:
        body = json.dumps(payload, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        parsed_path = self.path.split("?", 1)[0]
        if parsed_path == "/api/peer/health":
            try:
                report = config(self.settings)
            except ConfigError as exc:
                return self._json({"error": str(exc)}, 500)
            return self._json({"ok": report["enabled"], "transport": "tailscale"})
        return self._json({"error": "no route"}, 404)

    def do_POST(self) -> None:  # noqa: N802
        parsed_path = self.path.split("?", 1)[0]
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return self._json({"error": "invalid Content-Length"}, 400)
        if length > MAX_BODY_BYTES:
            return self._json({"error": "body too large"}, 413)
        raw = self.rfile.read(length) if length else b""
        conn = self._conn()
        try:
            status, payload = handle_post(
                self.settings,
                self.org,
                parsed_path,
                self.headers,
                raw,
                conn=conn,
                remote=(self.client_address[0] if self.client_address else ""),
            )
        finally:
            conn.close()
        return self._json(payload, status)


def start_server(settings: Settings, org, *, host: str | None = None, port: int | None = None):
    """Bind the peer listener on this host's tailscale IP or loopback."""
    if not enabled(settings):
        raise ConfigError(
            "tailscale transport is disabled (set AGENTS_TRANSPORT_TAILSCALE=on)"
        )
    bound_host, bound_port = bind(settings)
    host = bound_host if host is None else _host_ip(host, "peer bind host")
    port = bound_port if port is None else _validate_port(port, "peer bind port")
    bound = type("BoundPeerHandler", (PeerHandler,), {"settings": settings, "org": org})
    httpd = ThreadingHTTPServer((host, port), bound)
    httpd.daemon_threads = True
    thread = threading.Thread(target=httpd.serve_forever, name="agents-peer", daemon=True)
    thread.start()
    return httpd


def serve(settings: Settings, org, *, host: str | None = None, port: int | None = None) -> int:
    httpd = start_server(settings, org, host=host, port=port)
    print(f"peer transport: http://{httpd.server_address[0]}:{httpd.server_address[1]}/api/peer/messages", file=sys.stderr)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.shutdown()
        httpd.server_close()
    return 0


# ---------------------------------------------------------------------------
# outbound chunking helper (files/snapshots)
# ---------------------------------------------------------------------------


def _chunk_size(settings: Settings, override: int | None) -> int:
    value = override if override is not None else settings.get_int(
        "AGENTS_SNAPSHOT_CHUNK_BYTES", DEFAULT_CHUNK_BYTES
    )
    if not snapshot.MIN_CHUNK_BYTES <= value <= snapshot.MAX_CHUNK_BYTES:
        raise ConfigError(
            f"chunk size must be between {snapshot.MIN_CHUNK_BYTES} and {snapshot.MAX_CHUNK_BYTES} bytes"
        )
    return value


def send_chunks(
    conn,
    settings: Settings,
    source_path: str | Path,
    *,
    to: str,
    kind: str = "snapshot",
    agent: str = "ops",
    name: str | None = None,
    chunk_bytes: int | None = None,
) -> dict:
    """Queue a chunked file or snapshot over tailscale with a sha256 manifest."""
    from . import outbox  # local import avoids an import cycle at module load

    kind = (kind or "snapshot").strip().lower()
    if kind in ("attachment", "file"):
        kind = "file"
    elif kind != "snapshot":
        raise ConfigError(f"unknown chunk kind: {kind!r}")
    source = Path(source_path).expanduser()
    if not source.is_file():
        raise ConfigError(f"file not found: {source_path}")
    size = source.stat().st_size
    if size <= 0:
        raise ConfigError("file is empty")
    if size > snapshot.MAX_SNAPSHOT_BYTES:
        raise ConfigError(f"file exceeds {snapshot.MAX_SNAPSHOT_BYTES} bytes")
    peer = resolve_peer(settings, to)
    chunk_size = _chunk_size(settings, chunk_bytes)
    chunk_total = (size + chunk_size - 1) // chunk_size
    if chunk_total > snapshot.MAX_CHUNKS:
        raise ConfigError(f"file needs more than {snapshot.MAX_CHUNKS} chunks")
    upload_id = db.new_id("snap" if kind == "snapshot" else "att")
    if kind == "snapshot" and not snapshot.SNAPSHOT_ID_RE.fullmatch(upload_id):
        raise ConfigError("invalid snapshot id")
    recorded_name = attachments.safe_filename(name or source.name, fallback="snapshot.dump")
    full = hashlib.sha256()
    chunks: list[dict] = []
    with source.open("rb") as handle:
        index = 1
        while True:
            raw = handle.read(chunk_size)
            if not raw:
                break
            full.update(raw)
            chunks.append({"index": index, "size": len(raw), "sha256": hashlib.sha256(raw).hexdigest()})
            index += 1
    digest = full.hexdigest()
    manifest = {
        "format": snapshot.FORMAT if kind == "snapshot" else FILE_FORMAT,
        "snapshot_id": upload_id,
        "source_site": location.load(settings).name,
        "filename": recorded_name,
        "size": size,
        "sha256": digest,
        "chunk_size": chunk_size,
        "chunks": chunks,
        "created_at": db.iso(),
    }
    outbox_ids: list[str] = []
    with tempfile.TemporaryDirectory(prefix="agents-peer-") as tmp:
        tmpdir = Path(tmp)
        if kind == "snapshot":
            manifest_path = tmpdir / f"agents-snapshot-manifest-{upload_id}.txt"
        else:
            manifest_path = tmpdir / f"agents-file-manifest-{upload_id}.json"
        manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        item = outbox.enqueue(
            conn,
            settings,
            kind=kind,
            agent=agent,
            subject=f"{kind} {upload_id} manifest",
            body=(
                "Peer file transfer.\n"
                "This carries opaque bytes with a sha256 manifest; nothing is "
                "executed, extracted or restored automatically.\n\n"
                f"snapshot_id: {upload_id}\n"
                f"size: {size}\n"
                f"sha256: {digest}\n"
            ),
            to=[peer.name],
            transport="tailscale",
            idempotency_key=f"{kind}:{upload_id}:manifest",
            attachments=[str(manifest_path)],
        )
        if item is None:
            raise ConfigError("could not queue tailscale manifest")
        outbox_ids.append(item.id)
        with source.open("rb") as handle:
            for entry in chunks:
                raw = handle.read(chunk_size)
                if len(raw) != entry["size"] or hashlib.sha256(raw).hexdigest() != entry["sha256"]:
                    raise ConfigError("file changed while sending; aborting")
                if kind == "snapshot":
                    meta = {
                        "format": snapshot.FORMAT,
                        "snapshot_id": upload_id,
                        "index": entry["index"],
                        "total": len(chunks),
                        "size": entry["size"],
                        "sha256": entry["sha256"],
                    }
                    part_path = tmpdir / f"agents-snapshot-chunk-{upload_id}-{entry['index']:04d}.txt"
                    part_path.write_bytes(snapshot._chunk_part(meta, raw))
                else:
                    part_path = tmpdir / f"agents-file-chunk-{upload_id}-{entry['index']:04d}.bin"
                    part_path.write_bytes(raw)
                item = outbox.enqueue(
                    conn,
                    settings,
                    kind=kind,
                    agent=agent,
                    subject=f"{kind} {upload_id} chunk {entry['index']}/{len(chunks)}",
                    body=(
                        "Peer file transfer.\n"
                        f"snapshot_id: {upload_id}\n"
                        f"chunk: {entry['index']} of {len(chunks)}\n"
                        f"size: {entry['size']}\n"
                        f"sha256: {entry['sha256']}\n"
                    ),
                    to=[peer.name],
                    transport="tailscale",
                    idempotency_key=f"{kind}:{upload_id}:chunk:{entry['index']}",
                    attachments=[str(part_path)],
                )
                if item is None:
                    raise ConfigError(f"could not queue chunk {entry['index']}")
                outbox_ids.append(item.id)
                part_path.unlink()
    db.audit(
        conn,
        "peer",
        f"peer.{kind}_queued",
        upload_id,
        {
            "peer": peer.name,
            "address": peer.host,
            "filename": recorded_name,
            "size": size,
            "sha256": digest,
            "chunks": len(chunks),
            "transport": "tailscale",
            "outbox": outbox_ids,
        },
    )
    return {
        "snapshot_id": upload_id,
        "peer": peer.name,
        "address": peer.host,
        "filename": recorded_name,
        "size": size,
        "sha256": digest,
        "chunks": len(chunks),
        "chunk_size": chunk_size,
        "transport": "tailscale",
        "outbox": outbox_ids,
    }
