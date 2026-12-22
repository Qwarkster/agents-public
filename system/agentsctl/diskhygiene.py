"""Disk hotspot guard for host temp and cache directories.

Born from the 2026-11-28 incident: Copilot CLI's ``tgrep`` (a trigram-indexed
search engine) built a 3.9 GB index under ``~/.cache/copilot/tgrep-index``
because 118k of the 125k indexed files were untracked per-agent worktrees
(``agents/*/worktrees``, ``.worktrees``) that ``.gitignore`` did not cover.
Every regeneration also retired the previous ``index.bin`` and never collected
it, so the cache grew to several times the size of any single index.

Two guards live here:

* :func:`scan` flags any single file at or above a size cap under the site's
  temp/cache roots, so slow unbounded growth shows up in the daily zero-LLM
  maintenance report as well as in ``./agentsctl disk report``;
* :func:`prune` reclaims the disposable parts of the trigram cache -- retired
  generations and a legacy index directory that is over the cap and has not
  been touched for ``stale_hours`` -- and never touches a cache that is in
  active use.

The active ``tgrep-shared`` store is left alone: Copilot's own retention policy
(``retention.target_bytes``, 8 GiB) bounds it.
"""

from __future__ import annotations

import os
import shutil
import stat
import time
from datetime import datetime, timezone
from pathlib import Path

MIB = 1024 * 1024
GIB = 1024 * MIB
DEFAULT_MAX_FILE_BYTES = GIB
DEFAULT_STALE_HOURS = 24
DEFAULT_ROOTS = ("~/.cache/copilot", "/tmp")
ROOTS_ENV = "AGENTS_DISK_HYGIENE_ROOTS"
TGREP_INDEX = "tgrep-index"
RETIRED_DIR = ".retired"
INDEX_FILE = "index.bin"


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def configured_roots(explicit: list[str] | None = None) -> list[Path]:
    """Roots to scan: explicit paths, else ``$AGENTS_DISK_HYGIENE_ROOTS``, else defaults."""
    if explicit:
        return [Path(item).expanduser() for item in explicit]
    raw = os.environ.get(ROOTS_ENV, "")
    items = [item for item in raw.split(os.pathsep) if item.strip()]
    return [Path(item).expanduser() for item in (items or DEFAULT_ROOTS)]


def cache_root() -> Path:
    """Copilot CLI cache directory (``COPILOT_CACHE_HOME`` wins when set)."""
    override = os.environ.get("COPILOT_CACHE_HOME", "").strip()
    return Path(override).expanduser() if override else Path.home() / ".cache" / "copilot"


def tree_bytes(path: Path) -> int:
    """Total size of regular files below ``path`` (symlinks are not followed)."""
    total = 0
    for dirpath, dirnames, filenames in os.walk(path, followlinks=False):
        dirnames[:] = [
            name for name in dirnames if not os.path.islink(os.path.join(dirpath, name))
        ]
        for name in filenames:
            try:
                st = os.lstat(os.path.join(dirpath, name))
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode):
                total += st.st_size
    return total


def scan(
    roots: list[str] | None = None,
    *,
    max_bytes: int = DEFAULT_MAX_FILE_BYTES,
    limit: int = 50,
) -> dict:
    """Report every single file at or above ``max_bytes`` under the scan roots."""
    paths = configured_roots(roots)
    findings: list[dict] = []
    errors: list[str] = []
    count = 0
    total = 0
    for root in paths:
        if not root.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            dirnames[:] = [
                name
                for name in dirnames
                if not os.path.islink(os.path.join(dirpath, name))
            ]
            for name in filenames:
                path = os.path.join(dirpath, name)
                try:
                    st = os.lstat(path)
                except OSError as exc:
                    if len(errors) < 5:
                        errors.append(f"{path}: {exc}")
                    continue
                if not stat.S_ISREG(st.st_mode) or st.st_size < max_bytes:
                    continue
                count += 1
                total += st.st_size
                findings.append(
                    {"path": path, "bytes": st.st_size, "mtime": _iso(st.st_mtime)}
                )
    findings.sort(key=lambda item: item["bytes"], reverse=True)
    return {
        "ok": count == 0,
        "threshold_bytes": max_bytes,
        "roots": [str(root) for root in paths],
        "count": count,
        "total_bytes": total,
        "files": findings[:limit],
        "errors": errors,
    }


def _inside(base: Path, candidate: Path) -> bool:
    try:
        candidate.resolve().relative_to(base.resolve())
    except (OSError, ValueError):
        return False
    return True


def prune(
    *,
    apply: bool = False,
    max_bytes: int = DEFAULT_MAX_FILE_BYTES,
    stale_hours: int = DEFAULT_STALE_HOURS,
    cache: Path | None = None,
    now: float | None = None,
) -> dict:
    """Reclaim retired trigram generations and a stale, over-cap legacy index.

    A generation or index that was written inside the last ``stale_hours`` is
    left alone so a search that is still using it cannot fail. ``apply=False``
    only reports what would go.
    """
    index = (cache or cache_root()) / TGREP_INDEX
    result: dict = {
        "ok": True,
        "apply": apply,
        "index": str(index),
        "reclaimed_bytes": 0,
        "removed": [],
        "kept": [],
    }
    if not index.is_dir():
        result["note"] = "no tgrep index"
        return result
    cutoff = (now if now is not None else time.time()) - stale_hours * 3600

    def remove(path: Path, reason: str, newest: float) -> None:
        size = tree_bytes(path)
        if newest >= cutoff:
            result["kept"].append({"path": str(path), "bytes": size, "reason": "recent"})
            return
        if apply and _inside(index, path):
            shutil.rmtree(path, ignore_errors=True)
            result["reclaimed_bytes"] += size
            result["removed"].append({"path": str(path), "bytes": size, "reason": reason})
        elif not apply:
            result["reclaimed_bytes"] += size
            result["removed"].append(
                {"path": str(path), "bytes": size, "reason": reason, "dry_run": True}
            )

    for entry in sorted(index.iterdir()):
        if not entry.is_dir() or entry.is_symlink():
            continue
        retired = entry / RETIRED_DIR
        if retired.is_dir():
            generations = sorted(
                child
                for child in retired.iterdir()
                if child.is_dir() and not child.is_symlink()
            )
            for generation in generations:
                try:
                    built = generation / INDEX_FILE
                    newest = (
                        built.stat().st_mtime
                        if built.exists()
                        else generation.stat().st_mtime
                    )
                except OSError:
                    newest = 0
                remove(generation, "retired-generation", newest)
            try:
                if retired.is_dir() and not any(retired.iterdir()):
                    if apply:
                        retired.rmdir()
            except OSError:
                pass
        live = entry / INDEX_FILE
        try:
            st = live.stat()
        except OSError:
            continue
        if st.st_size < max_bytes:
            continue
        if not st.st_mtime < cutoff:
            result["kept"].append(
                {
                    "path": str(entry),
                    "bytes": st.st_size,
                    "reason": "over-cap-but-active",
                }
            )
            continue
        remove(entry, "over-cap-stale-index", st.st_mtime)
    return result


def maintenance_tick(
    *,
    roots: list[str] | None = None,
    max_bytes: int = DEFAULT_MAX_FILE_BYTES,
    stale_hours: int = DEFAULT_STALE_HOURS,
) -> dict:
    """Daily guard: scan, then prune only when the scan or a cache justifies it."""
    report = scan(roots, max_bytes=max_bytes)
    index = cache_root() / TGREP_INDEX
    index_bytes = tree_bytes(index) if index.is_dir() else 0
    if report["count"] or index_bytes > max_bytes:
        result = prune(apply=True, max_bytes=max_bytes, stale_hours=stale_hours)
        report["prune"] = {
            "reclaimed_bytes": result["reclaimed_bytes"],
            "removed": result["removed"],
        }
    else:
        report["prune"] = {"reclaimed_bytes": 0, "removed": []}
    return report
