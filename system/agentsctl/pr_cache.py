"""Local open-PR snapshot shared by ``pr status`` and prompt preflight.

``agentsctl pr status`` already evaluates every open PR against project policy
and computes merge readiness. It stores a compact snapshot in
``runtime/pr-status.json`` (atomically, best effort) so prompt assembly can
show the open/ready counts for the message's project without any GitHub call.
The same file doubles as the ``runtime/pr-status.json`` open-PR text cache that
``gc.open_ref_text`` already reads. A missing or unreadable snapshot is simply
omitted from the prompt.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from . import db

PR_STATUS_CACHE = "pr-status.json"


def path_for(home: Path | str, settings=None) -> Path:
    base = Path(settings.home) if settings is not None else Path(home)
    return base / "runtime" / PR_STATUS_CACHE


def read_snapshot(home: Path | str, settings=None) -> dict:
    """The parsed cache object, or ``{}`` when missing or unreadable."""
    try:
        raw = path_for(home, settings).read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict) or not isinstance(data.get("projects"), dict):
        return {}
    return data


def project_summary(snapshot: dict, slug: str) -> dict | None:
    """The cached open/ready summary for one project slug, or None."""
    projects = snapshot.get("projects") if isinstance(snapshot, dict) else None
    if not isinstance(projects, dict):
        return None
    entry = projects.get(slug)
    if not isinstance(entry, dict):
        return None
    if not isinstance(entry.get("open"), int) or isinstance(entry.get("open"), bool):
        return None
    return entry


def write_project_summary(settings, slug: str, repo: str, rows: list[dict]) -> bool:
    """Merge one project's open-PR snapshot into the cache; never raises."""
    if not slug:
        return False
    path = path_for(settings.home, settings)
    projects: dict = {}
    try:
        existing = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(existing, dict) and isinstance(existing.get("projects"), dict):
            projects = dict(existing["projects"])
    except (OSError, ValueError):
        projects = {}
    prs = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        prs.append(
            {
                "number": row.get("number"),
                "title": str(row.get("title") or ""),
                "url": str(row.get("url") or ""),
                "ready": bool(row.get("ready")),
                "reasons": [str(reason) for reason in row.get("reasons") or []][:5],
            }
        )
        if len(prs) >= 100:
            break
    stamp = db.iso()
    projects[slug] = {
        "project": slug,
        "repo": repo,
        "fetched_at": stamp,
        "open": len(prs),
        "ready": sum(1 for item in prs if item["ready"]),
        "prs": prs,
    }
    payload = {"fetched_at": stamp, "projects": projects}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        return False
    return True
