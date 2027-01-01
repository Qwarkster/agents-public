"""One-off artifact store under ``shared/artifacts``.

:func:`add` creates a ``meta.json``; :func:`annotate` corrects its recorded
provenance and :func:`set_archived` flips the panel's archived flag, both
through the same atomic replace. Every other function reads. Delivery goes
through the outbox so the existing size caps apply; when the payload does not
fit, :func:`deliver` falls back to a panel link plus a small thumbnail and never
drops the artifact.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import outbox
from .config import ConfigError

ARTIFACT_ID_RE = re.compile(r"^art-\d{8}-[0-9a-f]{6}$")

# Per-artifact and collection budgets from the plan (§5).
MAX_ARTIFACT_BYTES = 100 * 1024 * 1024
TOTAL_BUDGET_BYTES = 1024 * 1024 * 1024
ONCE_DAYS = 90
THUMBNAIL_ATTACH_BYTES = 1024 * 1024
# Thumbnails larger than this are never served inline by the panel endpoint.
THUMBNAIL_SERVE_BYTES = 2 * 1024 * 1024

ARTIFACT_TYPES = ("image", "document", "model", "audio", "text")
_THUMBNAIL_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg")
RETENTIONS = ("save", "once")

_TYPE_MIME = {
    "image": "image/png",
    "document": "application/pdf",
    "model": "model/gltf-binary",
    "audio": "audio/mpeg",
    "text": "text/plain",
}
_SUFFIX_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
    ".pdf": "application/pdf",
    ".md": "text/markdown",
    ".txt": "text/plain",
    ".csv": "text/csv",
    ".json": "application/json",
    ".glb": "model/gltf-binary",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
}


class ArtifactError(RuntimeError):
    """A request the store cannot satisfy (unknown id, expired, over budget)."""


def root(home: Path) -> Path:
    return Path(home) / "shared" / "artifacts"


def slugify(text: str, limit: int = 60) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    slug = re.sub(r"-{2,}", "-", slug)
    return (slug[:limit].rstrip("-") or "artifact") if slug else "artifact"


def sha256_file(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def mime_for(path: Path, artifact_type: str) -> str:
    return _SUFFIX_MIME.get(Path(path).suffix.lower()) or _TYPE_MIME.get(artifact_type, "application/octet-stream")


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _id_for(now: datetime) -> str:
    return f"art-{now.strftime('%Y%m%d')}-{secrets.token_hex(3)}"


def _read_meta(path: Path) -> dict | None:
    try:
        meta = json.loads((path / "meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(meta, dict) or not ARTIFACT_ID_RE.match(str(meta.get("id", ""))):
        return None
    meta["_dir"] = str(path)
    return meta


def _safe_dir(home: Path, candidate: Path) -> Path | None:
    """Resolve ``candidate`` and keep it only when it stays under the store."""
    try:
        resolved = candidate.resolve()
        base = root(home).resolve()
    except OSError:
        return None
    if resolved == base or base not in resolved.parents:
        return None
    return resolved


def iter_artifacts(home: Path) -> list[dict]:
    base = root(home)
    if not base.is_dir():
        return []
    items: list[dict] = []
    for meta_path in sorted(base.glob("*/*/meta.json")):
        safe = _safe_dir(home, meta_path.parent)
        if safe is None:
            continue
        meta = _read_meta(safe)
        if meta is not None:
            items.append(meta)
    items.sort(key=lambda item: (str(item.get("created_at") or ""), str(item.get("id"))), reverse=True)
    return items


def find(home: Path, artifact_id: str) -> dict | None:
    if not ARTIFACT_ID_RE.match(artifact_id or ""):
        return None
    base = root(home)
    if not base.is_dir():
        return None
    for candidate in base.glob(f"*/{artifact_id}"):
        safe = _safe_dir(home, candidate)
        if safe is None:
            continue
        meta = _read_meta(safe)
        if meta is not None and meta.get("id") == artifact_id:
            return meta
    # Fallback: ids are unique, so scan metadata when the directory name differs
    # from the id (defensive only; ``add`` always names the dir after the id).
    for meta in iter_artifacts(home):
        if meta.get("id") == artifact_id:
            return meta
    return None


def is_expired(meta: dict, now: datetime | None = None) -> bool:
    expires = _parse_iso(meta.get("expires_at"))
    if expires is None:
        return False
    return expires <= (now or datetime.now(timezone.utc))


def primary_file(meta: dict) -> Path | None:
    directory = Path(str(meta.get("_dir") or ""))
    files = meta.get("files") or []
    for name in files:
        candidate = directory / str(name)
        if candidate.is_file():
            return candidate
    return None


def thumbnail_file(meta: dict) -> Path | None:
    directory = Path(str(meta.get("_dir") or ""))
    name = str(meta.get("thumbnail") or "")
    if name:
        candidate = directory / name
        if candidate.is_file():
            return candidate
    return None


def add(
    home: Path,
    *,
    source: str | Path,
    artifact_type: str,
    title: str,
    prompt: str = "",
    tool: str = "",
    command: str = "",
    requester: str = "",
    retention: str = "save",
    thumbnail: str | Path | None = None,
    slug: str | None = None,
    artifact_id: str | None = None,
    now: datetime | None = None,
) -> dict:
    """Write one artifact directory atomically; the only meta.json creator.

    ``tool`` names the toolchain that produced the file and is mandatory: a
    blank value would leave the panel drawer's provenance cell empty, so it is
    rejected here as well as by the ``--tool`` argparse requirement.
    """
    source_path = Path(source)
    if not source_path.is_file():
        raise ArtifactError(f"source not found: {source}")
    tool = (tool or "").strip()
    if not tool:
        raise ArtifactError(
            "artifact add requires a non-empty --tool naming the tool that produced the file "
            "(for example ReportLab, vectorcraft, or the agent file-write tool)"
        )
    if artifact_type not in ARTIFACT_TYPES:
        raise ArtifactError(f"type must be one of {', '.join(ARTIFACT_TYPES)}")
    if retention not in RETENTIONS:
        raise ArtifactError(f"retention must be one of {', '.join(RETENTIONS)}")
    created = now or datetime.now(timezone.utc)
    created_at = created.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    ident = artifact_id or _id_for(created)
    if not ARTIFACT_ID_RE.match(ident):
        raise ArtifactError(f"artifact id must match {ARTIFACT_ID_RE.pattern}")
    sha256, size = sha256_file(source_path)
    if size > MAX_ARTIFACT_BYTES:
        raise ArtifactError(f"artifact exceeds {MAX_ARTIFACT_BYTES} bytes")
    if find(home, ident) is not None:
        raise ArtifactError(f"artifact already exists: {ident}")

    slug_value = slugify(slug or title)
    month = created.astimezone(timezone.utc).strftime("%Y-%m")
    base = root(home) / month
    base.mkdir(parents=True, exist_ok=True)
    directory = base / ident

    expires_at = None
    if retention == "once":
        expires_at = (created.astimezone(timezone.utc) + timedelta(days=ONCE_DAYS)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )

    files = [source_path.name]
    thumbnail_name = None
    if thumbnail:
        thumb_path = Path(thumbnail)
        if not thumb_path.is_file():
            raise ArtifactError(f"thumbnail not found: {thumbnail}")
        thumbnail_name = f"thumbnail{thumb_path.suffix.lower() or '.png'}"
        files.append(thumbnail_name)

    meta = {
        "id": ident,
        "slug": slug_value,
        "title": (title or slug_value).strip(),
        "type": artifact_type,
        "mime": mime_for(source_path, artifact_type),
        "prompt": prompt or "",
        "tool": tool,
        "command": command or "",
        "requester": requester or "",
        "created_at": created_at,
        "sha256": sha256,
        "size": size,
        "retention": retention,
        "expires_at": expires_at,
        "archived": False,
        "files": files,
        "file": files[0],
        "thumbnail": thumbnail_name,
        "source_dir": str(source_path.resolve().parent),
    }

    temp = Path(tempfile.mkdtemp(prefix=f".{ident}-", dir=str(base)))
    try:
        shutil.copy2(source_path, temp / files[0])
        if thumbnail_name:
            shutil.copy2(Path(thumbnail), temp / thumbnail_name)
        (temp / "meta.json").write_text(json.dumps(meta, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.rename(temp, directory)
    except Exception:
        shutil.rmtree(temp, ignore_errors=True)
        raise
    stored = _read_meta(directory)
    return stored or meta


def _replace_meta(directory: Path, meta: dict) -> dict:
    """Atomically replace ``meta.json``; ``annotate`` and ``set_archived`` share it."""
    payload = {key: value for key, value in meta.items() if key != "_dir"}
    target = directory / "meta.json"
    temp = directory / "meta.json.tmp"
    temp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(temp, target)
    return _read_meta(directory) or payload


def annotate(
    home: Path,
    artifact_id: str,
    *,
    tool: str | None = None,
    command: str | None = None,
    thumbnail: str | Path | None = None,
    now: datetime | None = None,
) -> dict:
    """Correct the recorded provenance or attach a thumbnail to an existing artifact.

    Provenance and the preview image are the parts of a meta.json that can be
    wrong after the fact without the payload changing, so both get this narrow
    audited path instead of a hand edit. ``thumbnail`` copies a small image
    into the artifact directory as ``thumbnail<suffix>``, records it in
    ``files`` and ``thumbnail``, and leaves the primary ``file``, ``sha256``
    and ``size`` exactly as stored. Other fields (``created_at``,
    ``expires_at``, ``archived``/``archived_at``) are untouched; only the
    requested fields and the new ``annotated_at`` change.
    """
    if tool is None and command is None and thumbnail is None:
        raise ArtifactError("annotate needs --tool, --command and/or --thumbnail")
    if tool is not None:
        tool = tool.strip()
        if not tool:
            raise ArtifactError("annotate --tool must be non-empty when given")
    if command is not None:
        command = command.strip()
    thumb_source = None
    if thumbnail is not None:
        thumb_source = Path(thumbnail)
        if not thumb_source.is_file():
            raise ArtifactError(f"thumbnail not found: {thumbnail}")
        if thumb_source.suffix.lower() not in _THUMBNAIL_SUFFIXES:
            raise ArtifactError(
                f"thumbnail must be an image ({', '.join(_THUMBNAIL_SUFFIXES)}): {thumbnail}"
            )
        if thumb_source.stat().st_size > THUMBNAIL_SERVE_BYTES:
            raise ArtifactError(
                f"thumbnail exceeds {THUMBNAIL_SERVE_BYTES} bytes, above the panel's serve cap"
            )
    meta = find(home, artifact_id)
    if meta is None:
        raise ArtifactError(f"unknown artifact: {artifact_id}")
    directory = Path(str(meta.get("_dir") or ""))
    if tool is not None:
        meta["tool"] = tool
    if command is not None:
        meta["command"] = command
    replaced = False
    if thumb_source is not None:
        name = f"thumbnail{thumb_source.suffix.lower()}"
        target = directory / name
        replaced = target.is_file()
        temp = directory / f".{name}.tmp"
        shutil.copy2(thumb_source, temp)
        os.replace(temp, target)
        previous = str(meta.get("thumbnail") or "")
        files = [item for item in (meta.get("files") or []) if item != previous]
        if name not in files:
            files.append(name)
        meta["files"] = files
        meta["thumbnail"] = name
        if previous and previous != name:
            stale = directory / previous
            if _safe_dir(home, stale) is not None and stale.is_file():
                stale.unlink()
    meta["annotated_at"] = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    try:
        return _replace_meta(directory, meta)
    except Exception:
        if thumb_source is not None and not replaced:
            target.unlink(missing_ok=True)
        raise


def set_archived(home: Path, artifact_id: str, archived: bool, now: datetime | None = None) -> dict:
    """Flip the panel's ``archived`` flag; presentation state, not provenance.

    Archiving is presentation state: the files, retention and expiry are
    untouched, so an archived artifact still downloads and still expires.
    """
    meta = find(home, artifact_id)
    if meta is None:
        raise ArtifactError(f"unknown artifact: {artifact_id}")
    directory = Path(str(meta.get("_dir") or ""))
    meta.pop("_dir", None)
    meta["archived"] = bool(archived)
    meta["archived_at"] = (
        (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if archived
        else None
    )
    return _replace_meta(directory, meta)


def list_artifacts(
    home: Path,
    *,
    limit: int = 24,
    cursor: str | None = None,
    artifact_type: str | None = None,
    query: str | None = None,
    archived: bool = False,
) -> dict:
    """The exact ``GET /api/artifacts`` response body (plan §7).

    ``archived`` selects the Archive collection (Inbox is the default). Legacy
    metadata without the flag reads as unarchived, so old stores keep their
    previous behaviour.
    """
    limit = max(1, min(int(limit or 24), 200))
    items = iter_artifacts(home)
    inbox = sum(1 for item in items if not item.get("archived"))
    archived_count = len(items) - inbox
    selected = [item for item in items if bool(item.get("archived")) == bool(archived)]
    counts: dict[str, int] = {
        "total": len(selected),
        "inbox": inbox,
        "archived": archived_count,
    }
    for name in ARTIFACT_TYPES:
        counts[name] = sum(1 for item in selected if item.get("type") == name)

    if artifact_type:
        selected = [item for item in selected if item.get("type") == artifact_type]
    if query:
        needle = query.strip().lower()
        selected = [
            item
            for item in selected
            if needle in str(item.get("title", "")).lower()
            or needle in str(item.get("slug", "")).lower()
            or needle in str(item.get("prompt", "")).lower()
        ]
    if cursor:
        created, _, ident = cursor.partition(",")
        if created:
            key = (created, ident)
            selected = [
                item for item in selected if (str(item.get("created_at")), str(item.get("id"))) < key
            ]

    page = selected[:limit]
    has_next = len(selected) > limit
    payload = {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "items": [_item_json(item) for item in page],
        "counts": counts,
        "next": f"{page[-1]['created_at']},{page[-1]['id']}" if page and has_next else None,
    }
    return payload


def _item_json(meta: dict) -> dict:
    ident = meta.get("id")
    return {
        "id": ident,
        "title": meta.get("title"),
        "type": meta.get("type"),
        "mime": meta.get("mime"),
        "size": meta.get("size"),
        "created_at": meta.get("created_at"),
        "requester": meta.get("requester"),
        "tool": meta.get("tool"),
        "sha256": meta.get("sha256"),
        "thumbnail_url": f"/api/artifacts/{ident}/thumbnail",
        "download_url": f"/api/artifacts/{ident}/download",
        "retained_until": meta.get("expires_at"),
        "archived": bool(meta.get("archived")),
        "base": str(meta.get("source_dir") or ""),
    }


def detail(home: Path, artifact_id: str) -> dict:
    meta = find(home, artifact_id)
    if meta is None:
        raise ArtifactError(f"unknown artifact: {artifact_id}")
    payload = dict(meta)
    payload.pop("_dir", None)
    payload["base"] = str(meta.get("source_dir") or "")
    return payload


def panel_url(settings) -> str:
    explicit = settings.get("AGENTS_PANEL_URL")
    if explicit:
        return explicit.rstrip("/")
    host = settings.get("AGENTS_WEB_HOST") or "localhost"
    port = settings.get("AGENTS_WEB_PORT") or "8787"
    return f"http://{host}:{port}"


def _human_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if value < 1024 or unit == "GiB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{int(size)} B"


def deliver(
    conn,
    settings,
    artifact_id: str,
    *,
    to: list[str] | None = None,
    ticket: str | None = None,
    agent: str = "generalist",
) -> dict:
    """Email one artifact, falling back to panel link + thumbnail over budget.

    Never deletes the artifact. Returns the chosen mode so callers can report
    honestly; raises :class:`ArtifactError` when mail cannot be queued at all.
    """
    meta = find(settings.home, artifact_id)
    if meta is None:
        raise ArtifactError(f"unknown artifact: {artifact_id}")
    if is_expired(meta):
        raise ArtifactError(f"artifact expired: {artifact_id}")
    source = primary_file(meta)
    if source is None:
        raise ArtifactError(f"artifact file missing: {artifact_id}")
    size = int(meta.get("size") or source.stat().st_size)
    thumb = thumbnail_file(meta)
    link = f"{panel_url(settings)}/#artifacts/{artifact_id}"
    subject_tag = ticket or artifact_id

    attachments: list[str] = []
    mode = "attachment"
    fits = size <= outbox.MAX_ATTACHMENT_BYTES and size <= outbox.MAX_ATTACHMENTS_TOTAL_BYTES
    if fits:
        attachments.append(str(source))
    else:
        mode = "link"
        if thumb is not None and thumb.stat().st_size <= THUMBNAIL_ATTACH_BYTES:
            attachments.append(str(thumb))

    lines = [
        f"Artifact: {meta.get('title')} ({artifact_id})",
        f"Type: {meta.get('type')} ({meta.get('mime')})",
        f"Size: {_human_size(size)} ({size} bytes)",
        f"sha256: {meta.get('sha256')}",
        f"Panel: {link}",
    ]
    if mode == "link":
        lines.append(
            "The artifact exceeds the mail attachment budget, so this message links to "
            "the panel instead of attaching it; the file is retained on the host."
        )
    lines.append(
        "Output is compositional (vector/photo composition), not a diffusion-generated image."
    )
    if to:
        try:
            to = outbox.resolve_recipients(settings, to)
        except ConfigError as exc:
            raise ArtifactError(f"recipient not resolved: {exc}") from exc
    try:
        item = outbox.enqueue(
            conn,
            settings,
            kind="reply",
            agent=agent,
            subject=f"[DONE] {subject_tag} {meta.get('title')}",
            body="\n".join(lines),
            to=to or None,
            attachments=attachments,
            agent_message_id=ticket,
        )
    except ValueError as exc:
        raise ArtifactError(f"outbox rejected delivery: {exc}") from exc
    if item is None:
        raise ArtifactError("email is not configured (AGENTS_SMTP_HOST / AGENTS_EMAIL_TO)")
    return {
        "artifact": artifact_id,
        "outbox_id": item.id,
        "mode": mode,
        "attachments": [Path(path).name for path in attachments],
        "panel_url": link,
    }


_OPEN_STATES = ("queued", "claimed", "running", "user_review", "user_answer", "needs_input")


def _referenced(conn, artifact_id: str) -> bool:
    if conn is None:
        return False
    try:
        row = conn.execute(
            "SELECT 1 FROM messages WHERE state IN ({}) "
            "AND (body LIKE ? OR subject LIKE ?) LIMIT 1".format(",".join("?" * len(_OPEN_STATES))),
            (*_OPEN_STATES, f"%{artifact_id}%", f"%{artifact_id}%"),
        ).fetchone()
    except Exception:
        return False
    return row is not None


def prune(home: Path, conn=None, *, now: datetime | None = None, budget: int = TOTAL_BUDGET_BYTES, dry_run: bool = False) -> dict:
    """Remove expired unreferenced artifacts, then enforce the collection budget."""
    now = now or datetime.now(timezone.utc)
    items = iter_artifacts(home)
    total = sum(int(item.get("size") or 0) for item in items)
    removed: list[dict] = []

    def _drop(meta: dict) -> None:
        nonlocal total
        directory = _safe_dir(home, Path(str(meta.get("_dir") or "")))
        if directory is None:
            return
        size = int(meta.get("size") or 0)
        if not dry_run:
            shutil.rmtree(directory, ignore_errors=True)
        total -= size
        removed.append({"id": meta.get("id"), "size": size, "reason": "expired"})

    for meta in list(items):
        if is_expired(meta, now) and not _referenced(conn, str(meta.get("id"))):
            _drop(meta)
            items = [item for item in items if item is not meta]

    if total > budget:
        # Oldest ``once`` entries first; ``save`` is the human's collection.
        for meta in sorted(items, key=lambda item: str(item.get("created_at") or "")):
            if total <= budget:
                break
            if meta.get("retention") != "once":
                continue
            if _referenced(conn, str(meta.get("id"))):
                continue
            directory = _safe_dir(home, Path(str(meta.get("_dir") or "")))
            if directory is None:
                continue
            size = int(meta.get("size") or 0)
            if not dry_run:
                shutil.rmtree(directory, ignore_errors=True)
            total -= size
            removed.append({"id": meta.get("id"), "size": size, "reason": "budget"})

    return {
        "removed": removed,
        "freed": sum(item["size"] for item in removed),
        "remaining_bytes": max(total, 0),
        "budget": budget,
        "over_budget": total > budget,
        "dry_run": dry_run,
    }


# -- request parsing (runner-side validation, not intake) -------------------
_FIELD_RE = re.compile(r"^\s*(what|format|style|retention|to|agent|priority|type)\s*:\s*(.+?)\s*$", re.IGNORECASE)


def parse_request(body: str) -> dict:
    """Fields from an ``[ARTIFACT]`` mail body plus plan defaults.

    Intake accepts the mail; the runner calls this to decide whether it can
    start. ``missing`` carries the only required field, ``what``.
    """
    fields: dict[str, str] = {}
    for line in (body or "").splitlines()[:60]:
        match = _FIELD_RE.match(line)
        if match:
            key = match.group(1).lower()
            fields.setdefault(key, match.group(2).strip())
    what = fields.get("what", "").strip()
    return {
        "what": what,
        "format": fields.get("format", ""),
        "style": fields.get("style", ""),
        "retention": fields.get("retention", "save").lower() or "save",
        "to": fields.get("to", ""),
        "agent": fields.get("agent", ""),
        "image_long_edge": 2048,
        "document_page": "A4",
        "revision_limit": 1,
        "missing": [] if what else ["what"],
    }
