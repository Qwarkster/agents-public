"""One common backup area for every host project's backups.

Backups live under ``runtime/backups/<project>/`` in the org home (override with
``AGENTS_BACKUP_ROOT`` or ``--root``). Project backup scripts either write there
directly through ``agentsctl backup put`` or keep their old directory path as a
symlink into the common area (``agentsctl backup migrate``).

One command checks the latest backup per project and its freshness
(``agentsctl backup check``); one routine prunes every series to the newest
``AGENTS_BACKUP_KEEP`` (default 2) entries and drops stale SQLite sidecars
(``agentsctl backup prune --apply``). ``snapshot_db()`` writes through the same
area and prunes after each snapshot.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from . import db
from .config import Settings

DEFAULT_KEEP = 2
DEFAULT_MAX_AGE_HOURS = 36
SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")
TEMP_SUFFIXES = (".partial", ".part", ".tmp")
ORPHAN_SIDECAR_REASONS = {"orphan_sidecar", "stale_sidecar"}

_TIMESTAMP_PATTERNS = (
    re.compile(r"\d{8}T\d{9}Z?"),
    re.compile(r"\d{8}T\d{6}Z?"),
    re.compile(r"\d{8}-\d{6}"),
    re.compile(r"\d{4}-\d{2}-\d{2}"),
)


class BackupAreaError(RuntimeError):
    pass


def root(settings: Settings, override: str | Path | None = None) -> Path:
    """Resolved common backup root (``runtime/backups`` unless overridden)."""
    if override not in (None, ""):
        raw = Path(str(override)).expanduser()
    else:
        configured = (settings.get("AGENTS_BACKUP_ROOT") or "").strip()
        raw = Path(configured).expanduser() if configured else settings.runtime_dir / "backups"
    if not raw.is_absolute():
        raw = settings.home / raw
    return Path(os.path.abspath(raw))


def keep_default(settings: Settings) -> int:
    try:
        value = settings.get_int("AGENTS_BACKUP_KEEP", DEFAULT_KEEP)
    except Exception:
        value = DEFAULT_KEEP
    return max(1, value)


def max_age_hours_default(settings: Settings) -> float:
    try:
        value = settings.get_float("AGENTS_BACKUP_MAX_AGE_HOURS", float(DEFAULT_MAX_AGE_HOURS))
    except Exception:
        value = float(DEFAULT_MAX_AGE_HOURS)
    return value if value > 0 else float(DEFAULT_MAX_AGE_HOURS)


def _slug(project: str) -> str:
    text = str(project or "").strip()
    if not text or text in (".", "..") or text.startswith("."):
        raise BackupAreaError(f"invalid project slug: {project!r}")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", text):
        raise BackupAreaError(f"invalid project slug: {project!r}")
    return text


def project_dir(
    settings: Settings, project: str, *, root_override: str | Path | None = None
) -> Path:
    return root(settings, root_override) / _slug(project)


def _inside(path: Path, base: Path) -> bool:
    try:
        path.resolve().relative_to(base.resolve())
    except (OSError, ValueError):
        return False
    return True


def _is_sidecar(name: str) -> bool:
    return any(name.endswith(suffix) for suffix in SIDECAR_SUFFIXES)


def _base_name(name: str) -> str:
    for suffix in SIDECAR_SUFFIXES:
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


def _is_temp(name: str) -> bool:
    return any(name.endswith(suffix) for suffix in TEMP_SUFFIXES) or ".tmp-" in name


def sidecars(path: Path) -> list[Path]:
    return [Path(str(path) + suffix) for suffix in SIDECAR_SUFFIXES]


def _entry_size(path: Path) -> int:
    try:
        if path.is_symlink():
            return 0
        if path.is_file():
            return path.stat().st_size
        if path.is_dir():
            return sum(
                item.stat().st_size for item in path.rglob("*") if item.is_file() and not item.is_symlink()
            )
    except OSError:
        pass
    return 0


def _entry_mtime(path: Path) -> float:
    try:
        if path.is_symlink():
            return path.lstat().st_mtime
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _artifacts(directory: Path) -> list[Path]:
    if not directory.is_dir():
        return []
    items = []
    for path in directory.iterdir():
        name = path.name
        if name.startswith(".") or _is_sidecar(name) or _is_temp(name):
            continue
        items.append(path)
    return items


def series_key(name: str) -> str:
    """Group backup files into one retention series.

    Names in a series share everything except a timestamp (and for SQLite
    ``.pre-*`` snapshots, the pre-write label), so pruning one series never
    mixes unrelated backup kinds such as database snapshots and config tarballs.
    """
    base = _base_name(name)
    lower = base.lower()
    if ".pre-" in lower and lower.endswith(".sqlite"):
        return base[: lower.index(".pre-")] + ".pre-snapshot.sqlite"
    if ".pre-" in lower and lower.startswith("agents.sqlite.pre-"):
        return "agents.sqlite.pre-snapshot.sqlite"
    cleaned = base
    for pattern in _TIMESTAMP_PATTERNS:
        cleaned = pattern.sub("", cleaned)
    cleaned = re.sub(r"[-_.]{2,}", ".", cleaned).strip(".-_")
    return cleaned or base


def _iso(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def check(
    settings: Settings,
    *,
    max_age_hours: float | None = None,
    project: str | None = None,
    root_override: str | Path | None = None,
    now: datetime | None = None,
) -> dict:
    """List the newest backup per project and whether it is fresh enough."""
    area = root(settings, root_override)
    limit = max_age_hours if max_age_hours is not None else max_age_hours_default(settings)
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    report = {
        "root": str(area),
        "max_age_hours": limit,
        "generated_at": db.iso(current),
        "exists": area.is_dir(),
        "ok": True,
        "projects": [],
    }
    if not area.is_dir():
        report["ok"] = False
        report["reason"] = "backup root does not exist"
        return report
    wanted = _slug(project) if project else None
    directories = [area / wanted] if wanted else sorted(
        item for item in area.iterdir() if item.is_dir() and not item.name.startswith(".")
    )
    for directory in directories:
        if not directory.is_dir():
            if wanted:
                report["ok"] = False
                report["projects"].append(
                    {"project": directory.name, "ok": False, "latest": None, "backups": 0, "bytes": 0}
                )
            continue
        artifacts = _artifacts(directory)
        artifacts.sort(key=lambda item: (_entry_mtime(item), item.name), reverse=True)
        total_bytes = 0
        for artifact in artifacts:
            total_bytes += _entry_size(artifact)
            for sidecar in sidecars(artifact):
                if sidecar.exists() and not sidecar.is_symlink():
                    total_bytes += _entry_size(sidecar)
        row = {
            "project": directory.name,
            "backups": len(artifacts),
            "bytes": total_bytes,
            "latest": None,
            "ok": False,
        }
        if artifacts:
            latest = artifacts[0]
            mtime = _entry_mtime(latest)
            age_hours = max(0.0, (current.timestamp() - mtime) / 3600.0)
            fresh = age_hours <= limit
            row["latest"] = {
                "name": latest.name,
                "path": str(latest),
                "bytes": _entry_size(latest),
                "modified_at": _iso(mtime),
                "age_hours": round(age_hours, 1),
                "fresh": fresh,
            }
            row["ok"] = fresh
        if wanted or artifacts:
            report["projects"].append(row)
        if not row["ok"]:
            report["ok"] = False
    return report


def _delete_path(path: Path, area: Path, *, apply: bool) -> str | None:
    if not _inside(path, area):
        return f"refusing to delete outside backup root: {path}"
    if not apply:
        return None
    try:
        if path.is_symlink() or path.is_file():
            path.unlink()
        elif path.is_dir():
            shutil.rmtree(path)
        else:
            return None
    except OSError as exc:
        return f"{path}: {exc}"
    return None


def prune(
    settings: Settings,
    *,
    project: str | None = None,
    keep: int | None = None,
    apply: bool = False,
    root_override: str | Path | None = None,
) -> dict:
    """Keep the newest ``keep`` backups per series, remove stale sidecars.

    Dry-run unless ``apply`` is true. Only paths inside the common backup root
    are touched; the live database lives elsewhere and is never considered.
    """
    area = root(settings, root_override)
    wanted_keep = keep if keep is not None else keep_default(settings)
    if wanted_keep < 1:
        raise BackupAreaError("keep must be >= 1")
    report = {
        "root": str(area),
        "keep": wanted_keep,
        "apply": apply,
        "dry_run": not apply,
        "projects": [],
        "removed": 0,
        "bytes_removed": 0,
        "errors": [],
    }
    if not area.is_dir():
        return report
    wanted = _slug(project) if project else None
    directories = [area / wanted] if wanted else sorted(
        item for item in area.iterdir() if item.is_dir() and not item.name.startswith(".")
    )
    for directory in directories:
        if not directory.is_dir():
            continue
        artifacts = _artifacts(directory)
        groups: dict[str, list[Path]] = {}
        for artifact in artifacts:
            groups.setdefault(series_key(artifact.name), []).append(artifact)
        kept: list[str] = []
        removed: list[dict] = []
        for _, group in sorted(groups.items()):
            group.sort(key=lambda item: (_entry_mtime(item), item.name), reverse=True)
            kept.extend(item.name for item in group[:wanted_keep])
            for artifact in group[wanted_keep:]:
                size = _entry_size(artifact)
                removed.append(
                    {"path": str(artifact), "name": artifact.name, "bytes": size, "reason": "retention"}
                )
                for sidecar in sidecars(artifact):
                    if sidecar.exists() and not sidecar.is_symlink():
                        removed.append(
                            {
                                "path": str(sidecar),
                                "name": sidecar.name,
                                "bytes": _entry_size(sidecar),
                                "reason": "retention_sidecar",
                            }
                        )
        kept_artifacts = [directory / name for name in kept]
        # Drop sidecars that belong to kept snapshots only when their WAL is
        # empty (no uncheckpointed frames); never delete a non-empty WAL.
        for artifact in kept_artifacts:
            wal = Path(str(artifact) + "-wal")
            shm = Path(str(artifact) + "-shm")
            journal = Path(str(artifact) + "-journal")
            try:
                wal_empty = (not wal.exists()) or wal.stat().st_size == 0
            except OSError:
                wal_empty = False
            if not wal_empty:
                continue
            for sidecar in (wal, shm, journal):
                if sidecar.exists() and not sidecar.is_symlink():
                    removed.append(
                        {
                            "path": str(sidecar),
                            "name": sidecar.name,
                            "bytes": _entry_size(sidecar),
                            "reason": "stale_sidecar",
                        }
                    )
        # Orphan sidecars: base backup was already removed (or never moved).
        seen_bases = {item.name for item in artifacts}
        for item in directory.iterdir():
            if not _is_sidecar(item.name):
                continue
            if _base_name(item.name) in seen_bases:
                continue
            if any(entry["path"] == str(item) for entry in removed):
                continue
            if not item.is_file() or item.is_symlink():
                continue
            removed.append(
                {
                    "path": str(item),
                    "name": item.name,
                    "bytes": _entry_size(item),
                    "reason": "orphan_sidecar",
                }
            )
        row = {
            "project": directory.name,
            "kept": sorted(kept),
            "removed": removed,
            "bytes_removed": sum(entry["bytes"] for entry in removed),
            "count_before": len(artifacts),
            "count_after": len(kept),
        }
        for entry in removed:
            error = _delete_path(Path(entry["path"]), area, apply=apply)
            if error:
                report["errors"].append(error)
        report["removed"] += len(removed)
        report["bytes_removed"] += row["bytes_removed"]
        report["projects"].append(row)
    return report


def _same_file(left: Path, right: Path) -> bool:
    try:
        if left.stat().st_size != right.stat().st_size:
            return False
        left_hash = hashlib.sha256()
        right_hash = hashlib.sha256()
        for target, handle in ((left_hash, left), (right_hash, right)):
            with handle.open("rb") as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    target.update(block)
        return left_hash.digest() == right_hash.digest()
    except OSError:
        return False


def _unique_destination(directory: Path, name: str) -> Path:
    candidate = directory / name
    if not candidate.exists():
        return candidate
    stem = Path(name)
    for index in range(1, 1000):
        suffix = f".legacy{index if index > 1 else ''}"
        candidate = directory / f"{stem.name}{suffix}"
        if not candidate.exists():
            return candidate
    raise BackupAreaError(f"cannot find a free destination name for {name}")


def _move_path(source: Path, destination: Path, *, apply: bool) -> None:
    if not apply:
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    if source.is_dir() and not source.is_symlink():
        shutil.copytree(source, destination, symlinks=True)
        shutil.rmtree(source)
    else:
        try:
            os.rename(source, destination)
        except OSError:
            shutil.copy2(source, destination, follow_symlinks=False)
            source.unlink()
    try:
        os.chmod(destination, 0o700 if destination.is_dir() else 0o600)
    except OSError:
        pass


def put(
    settings: Settings,
    project: str,
    source: str | Path,
    *,
    name: str | None = None,
    move: bool = False,
    keep: int | None = None,
    prune_after: bool = True,
    default_symlink: bool = False,
    dry_run: bool = False,
    root_override: str | Path | None = None,
) -> dict:
    """Store one backup (file or directory) in the common area.

    This is the write helper for project backup scripts. With ``default_symlink``
    the original path is replaced by a symlink to the stored copy, so an
    unmodified script keeps writing into the common area.
    """
    src = Path(source).expanduser()
    if not src.exists() and not src.is_symlink():
        raise BackupAreaError(f"backup source not found: {src}")
    destination_dir = project_dir(settings, project, root_override=root_override)
    entry_name = name or src.name
    if not entry_name or "/" in entry_name or entry_name in (".", ".."):
        raise BackupAreaError(f"invalid backup name: {entry_name!r}")
    destination = destination_dir / entry_name
    report = {
        "root": str(root(settings, root_override)),
        "project": _slug(project),
        "source": str(src),
        "destination": str(destination),
        "dry_run": dry_run,
        "moved": False,
        "stored": False,
        "pruned": None,
    }
    if src.is_symlink() and src.resolve() == destination.resolve():
        report["stored"] = True
        if prune_after and not dry_run:
            report["pruned"] = prune(
                settings, project=project, keep=keep, apply=True, root_override=root_override
            )
        return report
    if src.resolve() == destination.resolve():
        report["stored"] = True
        if prune_after and not dry_run:
            report["pruned"] = prune(
                settings, project=project, keep=keep, apply=True, root_override=root_override
            )
        return report
    if destination.exists():
        if src.is_file() and destination.is_file() and _same_file(src, destination):
            report["deduped"] = True
        else:
            raise BackupAreaError(f"backup already exists: {destination}")
    if dry_run:
        report["planned"] = "move" if move else "copy"
        return report
    destination_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(destination_dir, 0o700)
    except OSError:
        pass
    if not destination.exists() and not report.get("deduped"):
        if move:
            _move_path(src, destination, apply=True)
            report["moved"] = True
        elif src.is_dir():
            temp = destination.with_name(f".{destination.name}.tmp-{os.getpid()}")
            if temp.exists():
                shutil.rmtree(temp)
            shutil.copytree(src, temp, symlinks=True)
            os.replace(temp, destination)
        else:
            temp = destination.with_name(f".{destination.name}.tmp-{os.getpid()}")
            shutil.copy2(src, temp, follow_symlinks=False)
            os.replace(temp, destination)
            try:
                os.chmod(destination, 0o600)
            except OSError:
                pass
    report["stored"] = True
    if default_symlink and not src.is_symlink() and src.resolve() != destination.resolve():
        # The copy lives in the common area; point the old name at it.
        if src.is_dir():
            if any(src.iterdir()):
                raise BackupAreaError(f"cannot replace non-empty directory with symlink: {src}")
            src.rmdir()
        else:
            src.unlink()
        src.symlink_to(destination)
    if prune_after:
        report["pruned"] = prune(
            settings, project=project, keep=keep, apply=True, root_override=root_override
        )
    return report


def clean_snapshot_sidecars(path: Path) -> list[str]:
    """Remove empty WAL/SHM sidecars left next to a freshly written snapshot."""
    removed = []
    wal = Path(str(path) + "-wal")
    try:
        wal_empty = (not wal.exists()) or wal.stat().st_size == 0
    except OSError:
        wal_empty = False
    if not wal_empty:
        return removed
    for sidecar in sidecars(path):
        if sidecar.exists() and not sidecar.is_symlink():
            try:
                sidecar.unlink()
                removed.append(sidecar.name)
            except OSError:
                pass
    return removed


def _legacy_dir_map(settings: Settings) -> list[tuple[Path, str]]:
    projects_dir = settings.home.parent
    host_home = projects_dir.parent
    return [
        (projects_dir / "delve-deploy" / "backups", "delve"),
        (projects_dir / "minecraft" / "backups", "minecraft"),
        (projects_dir / "ot-python-production" / "backups", "ot-python-production"),
        (projects_dir / "ot-python-production" / "db-backups", "ot-python-production"),
        (projects_dir / "ot-python-production" / "shared" / "db" / "backups", "ot-python-production"),
        (projects_dir / "OT-Python" / "db" / "backups", "ot-python"),
        (host_home / ".local" / "share" / "towerrpg-backups", "towerrpg"),
        (host_home / "towerrpg-backups-mirror", "towerrpg-mirror"),
        (host_home / ".local" / "share" / "chess-trainer" / "backups", "chess-trainer"),
        (host_home / "backups" / "chess-trainer", "chess-trainer"),
        (host_home / ".config" / "agents" / "backups", "agents-config"),
    ]


def _legacy_file_map(settings: Settings) -> list[tuple[Path, str, bool]]:
    """(source file, project, keep symlink at the old path)."""
    projects_dir = settings.home.parent
    map: list[tuple[Path, str, bool]] = []
    snapshots = projects_dir / "ot-python-snapshots"
    if snapshots.is_dir():
        for item in sorted(snapshots.glob("*.dump")):
            map.append((item, "ot-python-snapshots", True))
    db_dir = settings.runtime_dir / "db"
    if db_dir.is_dir():
        for item in sorted(db_dir.glob("agents.sqlite.pre-init-*")):
            map.append((item, "agents", False))
    return map


def migrate(
    settings: Settings,
    *,
    apply: bool = False,
    root_override: str | Path | None = None,
) -> dict:
    """Move scattered legacy backup locations into the common area.

    Directories are moved into ``<root>/<project>/`` and the old directory path
    becomes a symlink to the common directory, so unmodified project scripts and
    systemd units keep working. Loose backups in the old ``runtime/backups``
    directory move to ``<root>/agents/``. Idempotent: symlinks already pointing
    at the common area are reported as ``already`` and left alone.
    """
    area = root(settings, root_override)
    report: dict = {
        "root": str(area),
        "apply": apply,
        "dry_run": not apply,
        "actions": [],
        "errors": [],
    }

    def record(action: dict) -> None:
        report["actions"].append(action)

    # 1. Loose entries in the old runtime/backups root belong to the agents project.
    if area.is_dir():
        for item in sorted(area.iterdir()):
            if item.is_dir() or item.is_symlink():
                continue
            destination = area / "agents" / item.name
            action = {
                "action": "move_file",
                "project": "agents",
                "source": str(item),
                "target": str(destination),
                "bytes": _entry_size(item),
            }
            record(action)
            if apply and not destination.exists():
                try:
                    _move_path(item, destination, apply=True)
                except OSError as exc:
                    report["errors"].append(f"{item}: {exc}")

    # 2. Legacy directory locations become symlinks into the common area.
    for source, project in _legacy_dir_map(settings):
        target = area / project
        if source.is_symlink():
            if source.resolve() == target.resolve():
                record({"action": "already", "project": project, "source": str(source), "target": str(target)})
            else:
                record(
                    {
                        "action": "skip_symlink",
                        "project": project,
                        "source": str(source),
                        "target": str(source.resolve()),
                        "reason": "symlink points outside the common backup area",
                    }
                )
            continue
        if not source.exists():
            continue
        if not source.is_dir():
            record(
                {
                    "action": "skip",
                    "project": project,
                    "source": str(source),
                    "reason": "not a directory",
                }
            )
            continue
        moves = []
        for child in sorted(source.iterdir()):
            destination = target / child.name
            action = "move"
            if destination.exists() or destination.is_symlink():
                if child.is_file() and destination.is_file() and _same_file(child, destination):
                    action = "dedupe"
                else:
                    destination = _unique_destination(target, child.name)
                    action = "move_renamed"
            moves.append(
                {
                    "action": action,
                    "project": project,
                    "source": str(child),
                    "target": str(destination),
                    "bytes": _entry_size(child),
                }
            )
        if not moves:
            moves.append(
                {
                    "action": "symlink_empty",
                    "project": project,
                    "source": str(source),
                    "target": str(target),
                    "bytes": 0,
                }
            )
        record(
            {
                "action": "adopt_directory",
                "project": project,
                "source": str(source),
                "target": str(target),
                "entries": len(moves),
                "bytes": sum(entry["bytes"] for entry in moves),
                "moves": moves,
            }
        )
        if not apply:
            continue
        try:
            target.mkdir(parents=True, exist_ok=True)
            for move in moves:
                if move["action"] == "symlink_empty":
                    continue
                child = Path(move["source"])
                destination = Path(move["target"])
                if move["action"] == "dedupe":
                    child.unlink()
                else:
                    _move_path(child, destination, apply=True)
            if source.exists() and not source.is_symlink():
                try:
                    source.rmdir()
                except OSError:
                    # Unexpected leftover entries stay reachable; do not hide them.
                    report["errors"].append(f"{source}: directory not empty after adopt; symlink skipped")
                    continue
                source.symlink_to(target)
        except OSError as exc:
            report["errors"].append(f"{source}: {exc}")

    # 3. Loose legacy backup files already written elsewhere.
    for source, project, leave_symlink in _legacy_file_map(settings):
        target = area / project / source.name
        existing_symlink = source.is_symlink()
        if existing_symlink and source.resolve() == target.resolve():
            record({"action": "already", "project": project, "source": str(source), "target": str(target)})
            continue
        if not source.exists():
            continue
        action_name = "move_file_and_symlink" if leave_symlink else "move_file"
        if target.exists():
            if _same_file(source, target):
                action_name = "dedupe"
            else:
                target = _unique_destination(area / project, source.name)
                action_name = "move_file_renamed"
        record(
            {
                "action": action_name,
                "project": project,
                "source": str(source),
                "target": str(target),
                "bytes": _entry_size(source),
            }
        )
        if not apply:
            continue
        try:
            if action_name == "dedupe":
                source.unlink()
                if leave_symlink:
                    source.symlink_to(target)
            else:
                _move_path(source, target, apply=True)
                if leave_symlink:
                    source.symlink_to(target)
        except OSError as exc:
            report["errors"].append(f"{source}: {exc}")

    report["moved"] = sum(
        1
        for item in report["actions"]
        if item["action"] in {"adopt_directory", "move_file", "move_file_and_symlink", "move_file_renamed"}
    )
    return report


def snapshot_store(
    settings: Settings,
    project: str,
    label: str,
    *,
    keep: int | None = None,
    root_override: str | Path | None = None,
) -> Path:
    """Copy the live agents SQLite database into the common area and prune."""
    destination = (
        project_dir(settings, project, root_override=root_override)
        / f"{settings.db_path.name}.pre-{label}-{db.utcnow().strftime('%Y%m%d-%H%M%S')}.sqlite"
    )
    destination.parent.mkdir(parents=True, exist_ok=True)
    source = sqlite3.connect(str(settings.db_path), timeout=15)
    target = sqlite3.connect(str(destination))
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()
    try:
        os.chmod(destination, 0o600)
    except OSError:
        pass
    clean_snapshot_sidecars(destination)
    prune(settings, project=project, keep=keep, apply=True, root_override=root_override)
    return destination
