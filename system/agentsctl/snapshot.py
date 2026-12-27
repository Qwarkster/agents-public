"""Peer DB snapshot transfer over email (office -> home).

Snapshots are arbitrary opaque bytes, typically a PostgreSQL ``pg_dump`` that may
be compressed and larger than one mail. They travel as base64 ``text/plain``
parts so general human-mail attachment rules stay unchanged: text passes the
inbound allowlist while archives, executables and binary magic are still
refused. Only configured and authenticated peer mail is accepted as a snapshot;
received pieces are stored opaquely under
``<home>/inbox/snapshots/<snapshot-id>/`` and are never executed, extracted or
restored automatically. An operator explicitly runs ``snapshot materialize`` after
the manifest, each chunk and the whole-file sha256/size verify.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import re
import shutil
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import attachments, db, location, outbox
from .config import Settings

FORMAT = "agents-snapshot/1"
CHUNK_HEADER = "agents-snapshot-chunk/1"
SNAPSHOT_ID_RE = re.compile(r"^snap_\d{13}[0-9a-f]{6}$")
MANIFEST_NAME_RE = re.compile(
    r"^agents-snapshot-manifest-(?P<snapshot_id>snap_\d{13}[0-9a-f]{6})\.txt$"
)
CHUNK_NAME_RE = re.compile(
    r"^agents-snapshot-chunk-(?P<snapshot_id>snap_\d{13}[0-9a-f]{6})-(?P<index>\d{4})\.txt$"
)
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
SITE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")

# Base64 inflates by 4/3 and 76-char wrapping adds a little more. 7 MiB raw is
# about 9.46 MiB of text, still below the 10 MiB inbound per-file cap and well
# inside the 20/25 MiB outbox budget. 6 MiB is the conservative default.
DEFAULT_CHUNK_BYTES = 6 * 1024 * 1024
MIN_CHUNK_BYTES = 1024
MAX_CHUNK_BYTES = 7 * 1024 * 1024
MAX_CHUNKS = 4096
MAX_SNAPSHOT_BYTES = MAX_CHUNKS * MAX_CHUNK_BYTES


class SnapshotError(RuntimeError):
    """Raised when a snapshot cannot be sent, received or materialized."""


def root(settings: Settings) -> Path:
    return settings.home / "inbox" / "snapshots"


def _chunk_size(settings: Settings, override: int | None) -> int:
    value = (
        override
        if override is not None
        else settings.get_int("AGENTS_SNAPSHOT_CHUNK_BYTES", DEFAULT_CHUNK_BYTES)
    )
    if not MIN_CHUNK_BYTES <= value <= MAX_CHUNK_BYTES:
        raise SnapshotError(
            f"chunk size must be between {MIN_CHUNK_BYTES} and {MAX_CHUNK_BYTES} bytes"
        )
    return value


def _basename(filename: str | None) -> str:
    return str(filename or "").replace("\\", "/").rsplit("/", 1)[-1]


def is_snapshot_part(filename: str | None) -> bool:
    """True for the protocol part names this module sends and receives."""
    base = _basename(filename)
    return bool(MANIFEST_NAME_RE.match(base) or CHUNK_NAME_RE.match(base))


def _snapshot_dir(settings: Settings, snapshot_id: str) -> Path:
    if not SNAPSHOT_ID_RE.fullmatch(snapshot_id):
        raise SnapshotError(f"invalid snapshot id: {snapshot_id!r}")
    return root(settings) / snapshot_id


def _write_atomic(path: Path, data: bytes, *, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _validate_manifest(doc: object, expected_id: str | None = None) -> dict:
    if not isinstance(doc, dict):
        raise SnapshotError("manifest is not a JSON object")
    if doc.get("format") != FORMAT:
        raise SnapshotError("unsupported manifest format")
    snapshot_id = doc.get("snapshot_id")
    if not isinstance(snapshot_id, str) or not SNAPSHOT_ID_RE.fullmatch(snapshot_id):
        raise SnapshotError("manifest snapshot_id is invalid")
    if expected_id is not None and snapshot_id != expected_id:
        raise SnapshotError("manifest snapshot_id does not match the part name")
    source_site = doc.get("source_site")
    if not isinstance(source_site, str) or not SITE_RE.fullmatch(source_site):
        raise SnapshotError("manifest source_site is invalid")
    raw_name = doc.get("filename")
    if not isinstance(raw_name, str) or not raw_name or len(raw_name) > 120:
        raise SnapshotError("manifest filename is invalid")
    filename = attachments.safe_filename(raw_name, fallback="snapshot.dump")
    if filename != raw_name:
        raise SnapshotError("manifest filename is not sanitized")
    size = doc.get("size")
    if not _is_int(size) or size <= 0 or size > MAX_SNAPSHOT_BYTES:
        raise SnapshotError("manifest size is invalid")
    sha256 = doc.get("sha256")
    if not isinstance(sha256, str) or not SHA256_RE.fullmatch(sha256):
        raise SnapshotError("manifest sha256 is invalid")
    chunk_size = doc.get("chunk_size")
    if (
        not _is_int(chunk_size)
        or chunk_size < MIN_CHUNK_BYTES
        or chunk_size > MAX_CHUNK_BYTES
    ):
        raise SnapshotError("manifest chunk_size is invalid")
    chunks = doc.get("chunks")
    if not isinstance(chunks, list) or not chunks or len(chunks) > MAX_CHUNKS:
        raise SnapshotError("manifest chunks list is invalid")
    expected_count = (size + chunk_size - 1) // chunk_size
    if len(chunks) != expected_count:
        raise SnapshotError("manifest chunk count does not match size/chunk_size")
    normalized: list[dict] = []
    remaining = size
    for position, entry in enumerate(chunks, 1):
        if not isinstance(entry, dict):
            raise SnapshotError("manifest chunk entry is invalid")
        index = entry.get("index")
        chunk_bytes = entry.get("size")
        digest = entry.get("sha256")
        expected_size = min(chunk_size, remaining)
        if not _is_int(index) or index != position:
            raise SnapshotError("manifest chunk index is invalid")
        if not _is_int(chunk_bytes) or chunk_bytes != expected_size:
            raise SnapshotError("manifest chunk size is invalid")
        if not isinstance(digest, str) or not SHA256_RE.fullmatch(digest):
            raise SnapshotError("manifest chunk sha256 is invalid")
        normalized.append({"index": index, "size": chunk_bytes, "sha256": digest})
        remaining -= chunk_bytes
    created_at = doc.get("created_at")
    if not isinstance(created_at, str) or not created_at or len(created_at) > 64:
        raise SnapshotError("manifest created_at is invalid")
    return {
        "format": FORMAT,
        "snapshot_id": snapshot_id,
        "source_site": source_site,
        "filename": filename,
        "size": size,
        "sha256": sha256,
        "chunk_size": chunk_size,
        "chunks": normalized,
        "created_at": created_at,
    }


def _resolve_peer(site: location.Location, value: str) -> tuple[str, str]:
    raw = (value or "").strip()
    if not raw:
        raise SnapshotError("snapshot destination is required")
    address = None
    if "@" in raw:
        candidate = raw.lower()
        for name, peer_address in site.peers.items():
            if peer_address == candidate:
                return name, peer_address
        raise SnapshotError(f"snapshot destination is not a configured peer: {value!r}")
    try:
        name = location.normalize(raw)
    except location.LocationError as exc:
        raise SnapshotError(str(exc)) from exc
    address = site.peer_address(name)
    if not address:
        known = ", ".join(sorted(site.peers)) or "(none)"
        raise SnapshotError(
            f"unknown snapshot peer {value!r}; configured peers: {known}"
        )
    return name, address


def _b64_lines(raw: bytes) -> str:
    text = base64.b64encode(raw).decode("ascii")
    return "\n".join(text[pos:pos + 76] for pos in range(0, len(text), 76))


def _chunk_part(meta: dict, raw: bytes) -> bytes:
    header = json.dumps(meta, sort_keys=True, separators=(",", ":"))
    return f"{CHUNK_HEADER}\n{header}\n\n{_b64_lines(raw)}\n".encode("ascii")


def send(
    conn,
    settings: Settings,
    source_path: str | Path,
    *,
    to: str,
    agent: str = "ops",
    name: str | None = None,
    chunk_bytes: int | None = None,
    transport: str = "email",
) -> dict:
    """Queue a manifest and its base64 chunks through the normal outbox."""
    transport = (transport or "email").strip().lower()
    if transport not in ("email", "tailscale"):
        raise SnapshotError(f"unknown snapshot transport: {transport!r}")
    source = Path(source_path).expanduser()
    if not source.is_file():
        raise SnapshotError(f"snapshot file not found: {source_path}")
    size = source.stat().st_size
    if size <= 0:
        raise SnapshotError("snapshot file is empty")
    if size > MAX_SNAPSHOT_BYTES:
        raise SnapshotError(f"snapshot exceeds {MAX_SNAPSHOT_BYTES} bytes")
    site = location.load(settings)
    if transport == "tailscale":
        from . import tailscale as tailscale_mod

        try:
            peer = tailscale_mod.resolve_peer(settings, to)
        except Exception as exc:
            raise SnapshotError(str(exc)) from exc
        peer_name, peer_address = peer.name, peer.host
        recipient = peer_name
    else:
        peer_name, peer_address = _resolve_peer(site, to)
        recipient = peer_address
    if peer_name == site.name:
        raise SnapshotError("snapshot destination must be another site")
    chunk_size = _chunk_size(settings, chunk_bytes)
    chunk_total = (size + chunk_size - 1) // chunk_size
    if chunk_total > MAX_CHUNKS:
        raise SnapshotError(f"snapshot needs more than {MAX_CHUNKS} chunks")

    snapshot_id = db.new_id("snap")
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
            chunks.append(
                {
                    "index": index,
                    "size": len(raw),
                    "sha256": hashlib.sha256(raw).hexdigest(),
                }
            )
            index += 1
    if len(chunks) != chunk_total:
        raise SnapshotError("snapshot changed while it was being read")
    digest = full.hexdigest()
    created_at = db.iso()
    manifest = {
        "format": FORMAT,
        "snapshot_id": snapshot_id,
        "source_site": site.name,
        "filename": recorded_name,
        "size": size,
        "sha256": digest,
        "chunk_size": chunk_size,
        "chunks": chunks,
        "created_at": created_at,
    }
    body_note = (
        "Automatic peer snapshot transfer.\n"
        "This mail carries an opaque database snapshot as base64 text; "
        "nothing is executed, extracted or restored automatically.\n\n"
        f"snapshot_id: {snapshot_id}\n"
        f"source_site: {site.name}\n"
        f"filename: {recorded_name}\n"
        f"size: {size}\n"
        f"sha256: {digest}\n"
    )
    outbox_ids: list[str] = []
    with tempfile.TemporaryDirectory(prefix="agents-snapshot-") as tmp:
        tmpdir = Path(tmp)
        manifest_path = tmpdir / f"agents-snapshot-manifest-{snapshot_id}.txt"
        manifest_path.write_text(
            json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        item = outbox.enqueue(
            conn,
            settings,
            kind="snapshot",
            agent=agent,
            subject=f"snapshot {snapshot_id} manifest",
            body=body_note + f"chunks: {len(chunks)}\n",
            to=[recipient],
            transport=transport,
            idempotency_key=f"snapshot:{snapshot_id}:manifest",
            attachments=[str(manifest_path)],
        )
        if item is None:
            raise SnapshotError(
                "could not queue snapshot manifest (email is not configured or no recipient)"
            )
        outbox_ids.append(item.id)
        with source.open("rb") as handle:
            for entry in chunks:
                raw = handle.read(chunk_size)
                if (
                    len(raw) != entry["size"]
                    or hashlib.sha256(raw).hexdigest() != entry["sha256"]
                ):
                    raise SnapshotError("snapshot changed while sending; aborting")
                meta = {
                    "format": FORMAT,
                    "snapshot_id": snapshot_id,
                    "index": entry["index"],
                    "total": len(chunks),
                    "size": entry["size"],
                    "sha256": entry["sha256"],
                }
                part_path = (
                    tmpdir
                    / f"agents-snapshot-chunk-{snapshot_id}-{entry['index']:04d}.txt"
                )
                part_path.write_bytes(_chunk_part(meta, raw))
                item = outbox.enqueue(
                    conn,
                    settings,
                    kind="snapshot",
                    agent=agent,
                    subject=f"snapshot {snapshot_id} chunk {entry['index']}/{len(chunks)}",
                    body=body_note + f"chunk: {entry['index']} of {len(chunks)}\n",
                    to=[recipient],
                    transport=transport,
                    idempotency_key=f"snapshot:{snapshot_id}:chunk:{entry['index']}",
                    attachments=[str(part_path)],
                )
                if item is None:
                    raise SnapshotError(
                        f"could not queue snapshot chunk {entry['index']}"
                    )
                outbox_ids.append(item.id)
                part_path.unlink()
    db.audit(
        conn,
        "snapshot",
        "snapshot.sent",
        snapshot_id,
        {
            "peer": peer_name,
            "address": peer_address,
            "filename": recorded_name,
            "size": size,
            "sha256": digest,
            "chunks": len(chunks),
            "chunk_size": chunk_size,
            "outbox": outbox_ids,
            "transport": transport,
        },
    )
    return {
        "snapshot_id": snapshot_id,
        "peer": peer_name,
        "address": peer_address,
        "filename": recorded_name,
        "size": size,
        "sha256": digest,
        "chunks": len(chunks),
        "chunk_size": chunk_size,
        "transport": transport,
        "outbox": outbox_ids,
    }


def _parse_chunk_payload(payload: bytes) -> tuple[dict, bytes]:
    try:
        text = payload.decode("ascii")
    except UnicodeDecodeError as exc:
        raise SnapshotError("snapshot chunk is not ASCII text") from exc
    lines = text.splitlines()
    if len(lines) < 4 or lines[0].strip() != CHUNK_HEADER:
        raise SnapshotError("snapshot chunk header is invalid")
    try:
        meta = json.loads(lines[1])
    except ValueError as exc:
        raise SnapshotError("snapshot chunk metadata is invalid") from exc
    if not isinstance(meta, dict):
        raise SnapshotError("snapshot chunk metadata is invalid")
    if lines[2].strip() != "":
        raise SnapshotError("snapshot chunk metadata separator is invalid")
    encoded = "".join(line.strip() for line in lines[3:])
    if not encoded:
        raise SnapshotError("snapshot chunk body is empty")
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise SnapshotError("snapshot chunk base64 is invalid") from exc
    snapshot_id = meta.get("snapshot_id")
    index = meta.get("index")
    total = meta.get("total")
    size = meta.get("size")
    sha256 = meta.get("sha256")
    if meta.get("format") != FORMAT:
        raise SnapshotError("snapshot chunk format is invalid")
    if not isinstance(snapshot_id, str) or not SNAPSHOT_ID_RE.fullmatch(snapshot_id):
        raise SnapshotError("snapshot chunk id is invalid")
    if not _is_int(index) or not _is_int(total):
        raise SnapshotError("snapshot chunk index is invalid")
    if total < 1 or total > MAX_CHUNKS or index < 1 or index > total:
        raise SnapshotError("snapshot chunk index is out of range")
    if not _is_int(size) or size <= 0 or size > MAX_CHUNK_BYTES:
        raise SnapshotError("snapshot chunk size is invalid")
    if not isinstance(sha256, str) or not SHA256_RE.fullmatch(sha256):
        raise SnapshotError("snapshot chunk sha256 is invalid")
    if len(raw) != size:
        raise SnapshotError("snapshot chunk size does not match its metadata")
    if hashlib.sha256(raw).hexdigest() != sha256:
        raise SnapshotError("snapshot chunk sha256 does not match its content")
    return {
        "format": FORMAT,
        "snapshot_id": snapshot_id,
        "index": index,
        "total": total,
        "size": size,
        "sha256": sha256,
    }, raw


def _chunk_paths(directory: Path, index: int) -> tuple[Path, Path]:
    base = directory / "chunks" / f"chunk-{index:04d}"
    return base.with_suffix(".bin"), base.with_suffix(".json")


def _read_chunk_meta(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if (
        data.get("format") != FORMAT
        or not isinstance(data.get("snapshot_id"), str)
        or not _is_int(data.get("index"))
        or not _is_int(data.get("total"))
        or not _is_int(data.get("size"))
        or not isinstance(data.get("sha256"), str)
    ):
        return None
    return data


def _load_manifest(directory: Path) -> dict:
    path = directory / "manifest.json"
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise SnapshotError("snapshot manifest has not arrived") from exc
    except (OSError, ValueError) as exc:
        raise SnapshotError("snapshot manifest is unreadable") from exc
    return _validate_manifest(doc)


def _stored_manifest(directory: Path, snapshot_id: str) -> dict | None:
    path = directory / "manifest.json"
    if not path.is_file():
        return None
    try:
        return _validate_manifest(json.loads(path.read_text(encoding="utf-8")), snapshot_id)
    except (OSError, ValueError, SnapshotError):
        return None


def _ingest_manifest(
    conn,
    settings: Settings,
    parsed: dict,
    payload: bytes,
    snapshot_id: str,
    reject,
) -> dict:
    try:
        doc = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return reject("snapshot manifest is not valid JSON")
    try:
        manifest = _validate_manifest(doc, snapshot_id)
    except SnapshotError as exc:
        return reject(str(exc))
    if manifest["source_site"] != parsed.get("origin_site"):
        return reject("snapshot manifest source_site does not match the sender")
    directory = _snapshot_dir(settings, snapshot_id)
    existing = _stored_manifest(directory, snapshot_id)
    if existing is not None:
        if existing != manifest:
            return reject("a different manifest is already stored for this snapshot")
        db.audit(
            conn,
            "snapshot",
            "snapshot.received",
            snapshot_id,
            {
                "kind": "manifest",
                "duplicate": True,
                "sender": parsed["sender"],
                "message_id": parsed["message_id"],
            },
        )
        return {
            "status": "snapshot",
            "kind": "manifest",
            "snapshot_id": snapshot_id,
            "duplicate": True,
            "chunks": len(manifest["chunks"]),
            "size": manifest["size"],
            "sha256": manifest["sha256"],
        }
    chunks_dir = directory / "chunks"
    stored_indices: set[int] = set()
    if chunks_dir.is_dir():
        for path in chunks_dir.iterdir():
            name = path.name
            if not name.startswith("chunk-") or "." not in name:
                continue
            stem = name.split(".", 1)[0][len("chunk-"):]
            if stem.isdigit():
                stored_indices.add(int(stem))
    for index in sorted(stored_indices):
        bin_path, meta_path = _chunk_paths(directory, index)
        if index > len(manifest["chunks"]):
            return reject(f"stored chunk {index} is not in the manifest")
        meta = _read_chunk_meta(meta_path)
        expected = manifest["chunks"][index - 1]
        if (
            meta is None
            or meta["snapshot_id"] != snapshot_id
            or meta["total"] != len(manifest["chunks"])
            or meta["index"] != index
            or meta["size"] != expected["size"]
            or meta["sha256"] != expected["sha256"]
            or not bin_path.is_file()
        ):
            return reject(f"stored chunk {index} conflicts with the manifest")
    directory.mkdir(parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
    _write_atomic(
        directory / "manifest.json",
        (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8"),
    )
    _write_atomic(
        directory / "manifest.meta.json",
        (
            json.dumps(
                {
                    "sender": parsed["sender"],
                    "origin_site": parsed.get("origin_site"),
                    "message_id": parsed["message_id"],
                    "received_at": parsed["received_at"],
                },
                sort_keys=True,
            )
            + "\n"
        ).encode("utf-8"),
    )
    db.audit(
        conn,
        "snapshot",
        "snapshot.received",
        snapshot_id,
        {
            "kind": "manifest",
            "sender": parsed["sender"],
            "message_id": parsed["message_id"],
            "chunks": len(manifest["chunks"]),
            "size": manifest["size"],
            "sha256": manifest["sha256"],
        },
    )
    return {
        "status": "snapshot",
        "kind": "manifest",
        "snapshot_id": snapshot_id,
        "duplicate": False,
        "chunks": len(manifest["chunks"]),
        "size": manifest["size"],
        "sha256": manifest["sha256"],
    }


def _ingest_chunk(
    conn,
    settings: Settings,
    parsed: dict,
    payload: bytes,
    snapshot_id: str,
    index: int,
    reject,
) -> dict:
    try:
        meta, raw = _parse_chunk_payload(payload)
    except SnapshotError as exc:
        return reject(str(exc))
    if meta["snapshot_id"] != snapshot_id or meta["index"] != index:
        return reject("snapshot chunk metadata does not match its part name")
    directory = _snapshot_dir(settings, snapshot_id)
    manifest = _stored_manifest(directory, snapshot_id)
    if (directory / "manifest.json").exists() and manifest is None:
        return reject("stored manifest is invalid")
    if manifest is not None:
        if meta["total"] != len(manifest["chunks"]) or index > len(manifest["chunks"]):
            return reject("snapshot chunk count does not match the manifest")
        expected = manifest["chunks"][index - 1]
        if meta["size"] != expected["size"] or meta["sha256"] != expected["sha256"]:
            return reject("snapshot chunk does not match the manifest")
    bin_path, meta_path = _chunk_paths(directory, index)
    old_meta = _read_chunk_meta(meta_path)
    if bin_path.exists() or meta_path.exists():
        if (
            old_meta is not None
            and old_meta["snapshot_id"] == snapshot_id
            and old_meta["index"] == index
            and old_meta["total"] == meta["total"]
            and old_meta["size"] == meta["size"]
            and old_meta["sha256"] == meta["sha256"]
            and bin_path.is_file()
            and bin_path.stat().st_size == meta["size"]
            and hashlib.sha256(bin_path.read_bytes()).hexdigest() == meta["sha256"]
        ):
            db.audit(
                conn,
                "snapshot",
                "snapshot.received",
                snapshot_id,
                {
                    "kind": "chunk",
                    "index": index,
                    "duplicate": True,
                    "sender": parsed["sender"],
                    "message_id": parsed["message_id"],
                },
            )
            return {
                "status": "snapshot",
                "kind": "chunk",
                "snapshot_id": snapshot_id,
                "index": index,
                "total": meta["total"],
                "duplicate": True,
            }
        return reject(f"a different chunk {index} is already stored")
    directory.mkdir(parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
    sidecar = {
        "format": FORMAT,
        "snapshot_id": snapshot_id,
        "index": index,
        "total": meta["total"],
        "size": meta["size"],
        "sha256": meta["sha256"],
        "sender": parsed["sender"],
        "message_id": parsed["message_id"],
        "received_at": parsed["received_at"],
    }
    _write_atomic(bin_path, raw)
    _write_atomic(
        meta_path, (json.dumps(sidecar, sort_keys=True) + "\n").encode("utf-8")
    )
    db.audit(
        conn,
        "snapshot",
        "snapshot.received",
        snapshot_id,
        {
            "kind": "chunk",
            "index": index,
            "total": meta["total"],
            "size": meta["size"],
            "sha256": meta["sha256"],
            "sender": parsed["sender"],
            "message_id": parsed["message_id"],
        },
    )
    return {
        "status": "snapshot",
        "kind": "chunk",
        "snapshot_id": snapshot_id,
        "index": index,
        "total": meta["total"],
        "duplicate": False,
    }


def ingest_inbound(conn, settings: Settings, parsed: dict) -> dict:
    """Validate and store one peer snapshot part; never executes or restores it."""
    message_id = parsed.get("message_id")

    def reject(reason: str) -> dict:
        db.audit(
            conn,
            "snapshot",
            "snapshot.rejected",
            message_id,
            {"sender": parsed.get("sender"), "reason": reason},
        )
        return {
            "status": "snapshot_rejected",
            "error": reason,
            "sender": parsed.get("sender"),
        }

    parts = parsed.get("snapshot_parts") or []
    if len(parts) != 1:
        return reject("snapshot message must contain exactly one snapshot part")
    if parsed.get("attachment_parts"):
        return reject("snapshot message must not include other attachments")
    if parsed.get("transport") == "tailscale":
        # The tailscale listener already authenticated the peer secret; verify
        # again defensively and never require SMTP/IMAP configuration.
        origin = parsed.get("origin_site")
        try:
            from . import tailscale as tailscale_mod

            peer = tailscale_mod.load_peers(settings).get(str(origin or "").lower())
        except Exception as exc:
            return reject(str(exc))
        if peer is None or not peer.enabled or peer.host != (parsed.get("sender") or ""):
            return reject("snapshot sender is not a configured tailscale peer")
        if parsed.get("auth_ok") is not True:
            return reject("peer snapshot failed peer authentication")
    else:
        try:
            site = location.load(settings)
        except location.LocationError as exc:
            return reject(str(exc))
        sender = (parsed.get("sender") or "").lower()
        if sender not in set(site.peers.values()):
            return reject("snapshot sender is not a configured peer")
        if parsed.get("origin_site") is None:
            return reject("snapshot sender is not a configured peer")
        if parsed.get("auth_ok") is not True:
            return reject("peer snapshot failed email authentication")
    part = parts[0]
    payload = part.get("payload") or b""
    if len(payload) > attachments.MAX_FILE_BYTES:
        return reject(
            f"snapshot part exceeds {attachments.MAX_FILE_BYTES} bytes"
        )
    base = _basename(part.get("filename"))
    manifest_match = MANIFEST_NAME_RE.match(base)
    if manifest_match:
        return _ingest_manifest(
            conn, settings, parsed, payload, manifest_match.group("snapshot_id"), reject
        )
    chunk_match = CHUNK_NAME_RE.match(base)
    if chunk_match:
        return _ingest_chunk(
            conn,
            settings,
            parsed,
            payload,
            chunk_match.group("snapshot_id"),
            int(chunk_match.group("index")),
            reject,
        )
    return reject("snapshot part name is not recognized")


def _verify_chunks(directory: Path, manifest: dict) -> list[str]:
    mismatched: list[str] = []
    for entry in manifest["chunks"]:
        bin_path, _ = _chunk_paths(directory, entry["index"])
        if not bin_path.is_file():
            continue
        try:
            raw = bin_path.read_bytes()
        except OSError:
            mismatched.append(f"chunk {entry['index']}")
            continue
        if len(raw) != entry["size"]:
            mismatched.append(f"chunk {entry['index']} size")
        elif hashlib.sha256(raw).hexdigest() != entry["sha256"]:
            mismatched.append(f"chunk {entry['index']} sha256")
    return mismatched


def _describe(directory: Path, *, verify: bool = False) -> dict:
    snapshot_id = directory.name
    entry: dict = {
        "snapshot_id": snapshot_id,
        "path": str(directory),
        "state": "empty",
        "manifest": False,
        "chunks_received": 0,
        "chunks_total": None,
        "missing": [],
        "mismatched": [],
        "filename": None,
        "size": None,
        "sha256": None,
        "source_site": None,
        "created_at": None,
    }
    manifest_path = directory / "manifest.json"
    manifest = None
    if manifest_path.exists():
        try:
            manifest = _validate_manifest(
                json.loads(manifest_path.read_text(encoding="utf-8")), snapshot_id
            )
        except (OSError, ValueError, SnapshotError) as exc:
            entry["state"] = "invalid_manifest"
            entry["error"] = str(exc)
            return entry
    chunks_dir = directory / "chunks"
    received = 0
    if manifest is not None:
        entry["manifest"] = True
        entry["chunks_total"] = len(manifest["chunks"])
        entry["filename"] = manifest["filename"]
        entry["size"] = manifest["size"]
        entry["sha256"] = manifest["sha256"]
        entry["source_site"] = manifest["source_site"]
        entry["created_at"] = manifest["created_at"]
        for item in manifest["chunks"]:
            index = item["index"]
            bin_path, meta_path = _chunk_paths(directory, index)
            sidecar = _read_chunk_meta(meta_path)
            if not bin_path.is_file():
                entry["missing"].append(index)
                continue
            received += 1
            if (
                sidecar is None
                or sidecar.get("snapshot_id") != snapshot_id
                or sidecar.get("index") != index
                or sidecar.get("total") != len(manifest["chunks"])
                or sidecar.get("size") != item["size"]
                or sidecar.get("sha256") != item["sha256"]
                or bin_path.stat().st_size != item["size"]
            ):
                entry["mismatched"].append(index)
        entry["chunks_received"] = received
        if verify:
            mismatched = set(_verify_chunks(directory, manifest))
            for token in mismatched:
                try:
                    index = int(token.split()[1])
                except (IndexError, ValueError):
                    continue
                if index not in entry["mismatched"]:
                    entry["mismatched"].append(index)
            entry["mismatched"].sort()
            if not entry["missing"] and not entry["mismatched"]:
                full = hashlib.sha256()
                total = 0
                for item in manifest["chunks"]:
                    bin_path, _ = _chunk_paths(directory, item["index"])
                    raw = bin_path.read_bytes()
                    full.update(raw)
                    total += len(raw)
                if total != manifest["size"] or full.hexdigest() != manifest["sha256"]:
                    entry["mismatched"].append("full")
        entry["state"] = (
            "complete" if not entry["missing"] and not entry["mismatched"] else "incomplete"
        )
        return entry
    if chunks_dir.is_dir():
        for meta_path in sorted(chunks_dir.glob("chunk-*.json")):
            sidecar = _read_chunk_meta(meta_path)
            if sidecar is None or sidecar.get("snapshot_id") != snapshot_id:
                continue
            bin_path = meta_path.with_suffix(".bin")
            if not bin_path.is_file():
                continue
            received += 1
            if entry["chunks_total"] is None:
                entry["chunks_total"] = sidecar.get("total")
    entry["chunks_received"] = received
    if received:
        entry["state"] = "awaiting_manifest"
    return entry


def status(
    settings: Settings, snapshot_id: str | None = None, *, verify: bool = False
) -> list[dict]:
    """Describe stored snapshots without changing them."""
    base = root(settings)
    if snapshot_id is not None:
        if not SNAPSHOT_ID_RE.fullmatch(snapshot_id):
            raise SnapshotError(f"invalid snapshot id: {snapshot_id!r}")
        directory = base / snapshot_id
        if directory.is_symlink() or not directory.is_dir():
            raise SnapshotError(f"snapshot not found: {snapshot_id}")
        return [_describe(directory, verify=verify)]
    if not base.is_dir():
        return []
    directories = sorted(
        (
            path
            for path in base.iterdir()
            if path.is_dir() and not path.is_symlink() and SNAPSHOT_ID_RE.fullmatch(path.name)
        ),
        key=lambda path: path.name,
    )
    return [_describe(path, verify=verify) for path in directories]


def verify(settings: Settings, snapshot_id: str) -> dict:
    entry = status(settings, snapshot_id, verify=True)[0]
    ok = (
        entry["manifest"]
        and entry["state"] == "complete"
        and not entry["missing"]
        and not entry["mismatched"]
    )
    return {**entry, "ok": ok}


def materialize(
    settings: Settings,
    snapshot_id: str,
    out_path: str | Path,
    *,
    force: bool = False,
) -> dict:
    """Reassemble a stored snapshot to an explicit output file after verification.

    Never restores a database, extracts an archive or executes anything; it only
    writes the exact byte stream whose sha256 matches the manifest.
    """
    directory = _snapshot_dir(settings, snapshot_id)
    if directory.is_symlink() or not directory.is_dir():
        raise SnapshotError(f"snapshot not found: {snapshot_id}")
    manifest = _load_manifest(directory)
    out = Path(out_path).expanduser()
    if not out.is_absolute():
        out = Path.cwd() / out
    out = out.resolve()
    base = root(settings).resolve()
    try:
        out.relative_to(base)
    except ValueError:
        pass
    else:
        raise SnapshotError("output path must be outside inbox/snapshots")
    if out.exists() and out.is_dir():
        raise SnapshotError(f"output path is a directory: {out}")
    if out.exists() and not force:
        raise SnapshotError(f"output exists: {out} (pass --force to overwrite)")
    out.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=out.parent, prefix=f".{out.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    full = hashlib.sha256()
    total = 0
    try:
        with os.fdopen(fd, "wb") as handle:
            for item in manifest["chunks"]:
                bin_path, _ = _chunk_paths(directory, item["index"])
                if bin_path.is_symlink() or not bin_path.is_file():
                    raise SnapshotError(f"missing chunk {item['index']}")
                raw = bin_path.read_bytes()
                if len(raw) != item["size"]:
                    raise SnapshotError(f"chunk {item['index']} size mismatch")
                if hashlib.sha256(raw).hexdigest() != item["sha256"]:
                    raise SnapshotError(f"chunk {item['index']} sha256 mismatch")
                handle.write(raw)
                full.update(raw)
                total += len(raw)
            handle.flush()
            os.fsync(handle.fileno())
        if total != manifest["size"]:
            raise SnapshotError(
                f"snapshot size mismatch ({total} != {manifest['size']})"
            )
        if full.hexdigest() != manifest["sha256"]:
            raise SnapshotError("snapshot sha256 mismatch")
        os.chmod(tmp, 0o600)
        if force:
            os.replace(tmp, out)
        else:
            try:
                os.link(tmp, out)
            except FileExistsError as exc:
                raise SnapshotError(
                    f"output exists: {out} (pass --force to overwrite)"
                ) from exc
            os.unlink(tmp)
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    return {
        "snapshot_id": snapshot_id,
        "path": str(out),
        "filename": manifest["filename"],
        "size": total,
        "sha256": manifest["sha256"],
        "verified": True,
    }


def prune(settings: Settings, *, days: int = 30, dry_run: bool = False) -> dict:
    """Remove snapshot directories whose newest file is older than ``days``."""
    if days < 0:
        raise SnapshotError("days must be zero or positive")
    cutoff = db.iso(db.utcnow() - timedelta(days=days))
    report = {
        "cutoff": cutoff,
        "days": days,
        "dry_run": dry_run,
        "snapshots": 0,
        "files": 0,
        "bytes": 0,
        "removed": [],
    }
    base = root(settings)
    if not base.is_dir():
        return report
    base_resolved = base.resolve()
    for directory in sorted(base.iterdir()):
        if not directory.is_dir() or directory.is_symlink():
            continue
        try:
            directory.resolve().relative_to(base_resolved)
        except ValueError:
            continue
        files = [path for path in directory.rglob("*") if path.is_file()]
        try:
            newest = max(
                [path.stat().st_mtime for path in files]
                + [directory.stat().st_mtime]
            )
        except OSError:
            continue
        newest_iso = db.iso(datetime.fromtimestamp(newest, tz=timezone.utc))
        if newest_iso >= cutoff:
            continue
        report["snapshots"] += 1
        report["files"] += len(files)
        report["bytes"] += sum(path.stat().st_size for path in files if path.exists())
        report["removed"].append(directory.name)
        if not dry_run:
            shutil.rmtree(directory)
    return report
