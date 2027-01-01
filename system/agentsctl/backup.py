"""Backup and restore for the org's durable state.

A backup is a gzipped tar containing a consistent SQLite snapshot plus the
agent/shared memory, org charter and project notes. ``copilot.env`` (provider
and SMTP credentials) is deliberately never included.

Restoring in place requires the supervisor to be stopped and ``--force``; the
current database is kept as ``agents.sqlite.pre-restore-<timestamp>``.
"""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import sqlite3
import tarfile
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from . import backup_area, db, restart
from .config import Settings

FORMAT_VERSION = 1
INCLUDE_ROOTS = ("org", "agents", "shared", "projects")
SKIP_PARTS = {".git", "__pycache__", ".copilot", "worktrees"}
REQUIRED_RESTORE = ("agents", "shared", "org", "system/config/org.json", "runtime/db/agents.sqlite")


class BackupError(RuntimeError):
    pass


def _archive_name(now: datetime | None = None) -> str:
    stamp = (now or db.utcnow()).strftime("%Y%m%d-%H%M%S")
    return f"agents-{stamp}.tar.gz"


def _iter_files(home: Path):
    for root_name in INCLUDE_ROOTS:
        root = home / root_name
        if not root.exists():
            continue
        for path in sorted(root.rglob("*")):
            relative = path.relative_to(home)
            if any(part in SKIP_PARTS for part in relative.parts):
                continue
            if path.is_file():
                yield path, relative
    config = home / "system" / "config" / "org.json"
    if config.is_file():
        yield config, config.relative_to(home)


def _db_snapshot(settings: Settings, destination: Path) -> dict:
    source_path = settings.db_path
    if not source_path.is_file():
        raise BackupError(f"database not found: {source_path}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    source = sqlite3.connect(str(source_path), timeout=15)
    target = sqlite3.connect(str(destination))
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()
    digest = hashlib.sha256(destination.read_bytes()).hexdigest()
    return {"bytes": destination.stat().st_size, "sha256": digest}


def create(settings: Settings, *, destination: Path | None = None) -> dict:
    """Write a backup archive into the common area and return a manifest-style result."""
    settings.ensure_dirs()
    destination = (
        Path(destination)
        if destination
        else backup_area.project_dir(settings, "agents") / _archive_name()
    )
    destination.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(dir=settings.runtime_dir) as temp_dir:
        snapshot = Path(temp_dir) / "agents.sqlite"
        db_info = _db_snapshot(settings, snapshot)

        files: list[tuple[Path, Path]] = [
            (path, relative)
            for path, relative in _iter_files(settings.home)
            if path.resolve() != destination.resolve()
        ]
        manifest = {
            "format": FORMAT_VERSION,
            "created_at": db.iso(),
            "home": str(settings.home),
            "db": db_info,
            "files": len(files),
            "note": "copilot.env and runtime artifacts are excluded",
        }
        with tarfile.open(destination, "w:gz") as archive:
            archive.add(snapshot, arcname="runtime/db/agents.sqlite")
            for path, relative in files:
                archive.add(path, arcname=str(relative))
            payload = json.dumps(manifest, indent=2, ensure_ascii=False).encode("utf-8")
            info = tarfile.TarInfo("manifest.json")
            info.size = len(payload)
            info.mtime = int(datetime.now(timezone.utc).timestamp())
            archive.addfile(info, io.BytesIO(payload))
        return {
            "path": str(destination),
            "bytes": destination.stat().st_size,
            "files": len(files) + 2,
            "db_bytes": db_info["bytes"],
            "created_at": manifest["created_at"],
        }


def _check_member(target: Path, name: str) -> Path:
    destination = (target / name).resolve()
    try:
        destination.relative_to(target.resolve())
    except ValueError as exc:
        raise BackupError(f"archive member escapes the target: {name!r}") from exc
    if Path(name).is_absolute() or ".." in Path(name).parts:
        raise BackupError(f"unsafe archive member: {name!r}")
    return destination


def extract(archive_path: Path, target: Path) -> dict:
    """Safely extract an archive into ``target`` (no symlinks, no traversal)."""
    archive_path = Path(archive_path)
    target = Path(target)
    if not archive_path.is_file():
        raise BackupError(f"archive not found: {archive_path}")
    target.mkdir(parents=True, exist_ok=True)
    count = 0
    with tarfile.open(archive_path, "r:gz") as archive:
        for member in archive.getmembers():
            if member.issym() or member.islnk():
                raise BackupError(f"archive contains a link: {member.name!r}")
            destination = _check_member(target, member.name)
            if member.isdir():
                destination.mkdir(parents=True, exist_ok=True)
                continue
            if not member.isfile():
                continue
            source = archive.extractfile(member)
            if source is None:
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            with destination.open("wb") as handle:
                shutil.copyfileobj(source, handle)
            count += 1
    return {"path": str(archive_path), "target": str(target), "files": count}


def _supervisor_running(settings: Settings) -> bool:
    # restart.supervisor_pid() trusts the flock, so a pid that is invisible from
    # inside a PID-namespaced agent run still counts as a live supervisor.
    return restart.supervisor_pid(settings) is not None


def restore_in_place(settings: Settings, archive_path: Path, *, force: bool = False) -> dict:
    """Replace live state with the archive. Destructive, guarded and backed up."""
    if not force:
        raise BackupError("in-place restore requires --force")
    if _supervisor_running(settings):
        raise BackupError("stop the supervisor before restoring in place")
    staging = Path(tempfile.mkdtemp(dir=settings.runtime_dir, prefix="restore-"))
    try:
        extract(archive_path, staging)
        missing = [item for item in REQUIRED_RESTORE if not (staging / item).exists()]
        if missing:
            raise BackupError(f"archive is missing required paths: {', '.join(missing)}")

        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        db_path = settings.db_path
        for suffix in ("", "-wal", "-shm"):
            current = Path(str(db_path) + suffix)
            if current.exists():
                current.rename(Path(str(db_path) + f".pre-restore-{stamp}" + suffix))
        db_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(staging / "runtime" / "db" / "agents.sqlite", db_path)

        for name in ("org", "agents", "shared", "projects"):
            source = staging / name
            if source.is_dir():
                shutil.copytree(source, settings.home / name, dirs_exist_ok=True)
        org_config = staging / "system" / "config" / "org.json"
        target_config = settings.home / "system" / "config" / "org.json"
        target_config.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(org_config, target_config)
        return {"path": str(archive_path), "stamp": stamp, "from": str(staging)}
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def list_backups(settings: Settings) -> list[dict]:
    directories = [
        backup_area.project_dir(settings, "agents"),
        settings.runtime_dir / "backups",
    ]
    found: dict[Path, Path] = {}
    for directory in directories:
        if not directory.is_dir():
            continue
        for path in directory.glob("*.tar.gz"):
            if path.is_file() and not path.is_symlink():
                found[path.resolve()] = path
    items = []
    for path in sorted(found.values(), key=lambda item: item.stat().st_mtime, reverse=True):
        stat = path.stat()
        items.append(
            {
                "path": str(path),
                "bytes": stat.st_size,
                "created_at": db.iso(datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc)),
            }
        )
    return items
