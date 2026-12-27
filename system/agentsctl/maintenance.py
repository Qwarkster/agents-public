"""Zero-LLM maintenance tick (SI-051).

One scheduled job composes the deterministic checks the org used to spend model
runs on -- ``backlog doctor``, the SI-042 stale branch/worktree reconciliation,
standup housekeeping and the SI-198 provably-safe unheld branch prune (dry-run
unless ``branches.apply`` is true) -- writes one bounded report and opens no
agent run. Nothing here calls a model: the scheduler handles
``job: "maintenance"`` directly and only writes a file plus an audit row.
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path

from . import backlog as backlog_store
from . import dead_settle
from . import branches as branch_store
from . import db, diskhygiene, diskmon

MAX_REPORT_BYTES = 4096
JOB_NAME = "maintenance"
STATE_NAMES = ("queued", "claimed", "running", "needs_input", "failed", "dead", "cancelled")
SECTIONS = ("backlog", "staleness", "standup", "dead_rows", "disk", "disk_space", "disk_growth", "branches")
LIST_CAP = 8


def report_dir(settings) -> Path:
    return Path(settings.home) / "runtime" / "maintenance"


def report_path(settings, now: datetime | None = None) -> Path:
    stamp = (now or db.utcnow()).strftime("%Y-%m-%d")
    return report_dir(settings) / f"{stamp}.json"


def _backlog(settings) -> dict:
    path = backlog_store.path_for(Path(settings.home))
    try:
        items = backlog_store.parse(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"ok": True, "path": str(path), "findings": [], "note": "no backlog file"}
    except backlog_store.BacklogError as exc:
        message = f"backlog: {exc}"
        return {
            "ok": False,
            "path": str(path),
            "error": message,
            "findings": [{"id": None, "message": message}],
            "finding_count": 1,
            "unchecked": 0,
        }
    # Zero network: PR state is reported as unchecked, not guessed.
    report = backlog_store.doctor(items, lambda _number: None, home=Path(settings.home))
    findings = [
        {"id": row.get("id"), "message": row.get("message", "")}
        for row in report.get("findings", [])
    ]
    return {
        "ok": not findings,
        "path": str(path),
        "findings": findings[:LIST_CAP],
        "finding_count": len(findings),
        "unchecked": len(report.get("unchecked", [])),
    }


def _staleness(settings, projects) -> dict:
    from . import cli as cli_store

    snapshot = cli_store._stale_branches_snapshot(
        projects or {}, Path(settings.home), include_prs=False, now=None
    )
    stale = snapshot.get("stale", []) or snapshot.get("branches", [])
    return {
        "ok": not stale,
        "count": len(stale),
        "stale": stale[:LIST_CAP],
        "gh_unavailable": bool(snapshot.get("gh_unavailable")),
    }


def _is_git_checkout(path: Path) -> bool:
    return bool(path and path.is_dir() and (path / ".git").exists())


def _branch_repos(settings, projects) -> list[Path]:
    """Local git checkouts whose agent/** refs the maintenance pass may prune.

    The org root is the main store, so it is always a candidate when it is a
    git checkout; configured project checkouts are added and deduped by
    resolved path. Missing or non-git directories are skipped without running
    git, which keeps the default tick quiet in tests and unconfigured hosts.
    """
    home = Path(settings.home)
    repos: list[Path] = []
    seen: set[str] = set()

    def add(candidate) -> None:
        if candidate is None:
            return
        path = Path(candidate)
        if not _is_git_checkout(path):
            return
        key = str(path.resolve())
        if key in seen:
            return
        seen.add(key)
        repos.append(path)

    add(home)
    for slug in sorted(projects or {}):
        project = projects[slug]
        repo = project.repo_path(home) if hasattr(project, "repo_path") else None
        add(repo)
    return repos


def _branch_config(config) -> dict:
    if not isinstance(config, dict):
        return {}
    nested = config.get("prune")
    if isinstance(nested, dict):
        merged = {key: value for key, value in config.items() if key != "prune"}
        merged.update(nested)
        return merged
    return config


def _branch_ref_detail(row: dict) -> dict:
    return {
        "repo": row.get("repo"),
        "ref": row.get("ref"),
        "sha": row.get("sha"),
        "verdict": row.get("verdict"),
        "action": row.get("action"),
    }


def _branches(settings, projects, config=None) -> dict:
    """SI-198: prune provably-safe unheld agent refs in the daily tick.

    Dry-run by default. Only ``census.select(safe_only=True, held=False)``
    rows reach ``branches.prune`` and the explicit guard is repeated here, so
    a ``unique`` or worktree-held ref can never be deleted by construction.
    """
    prune = _branch_config(config)
    apply = bool(prune.get("apply", False))
    base = str(prune.get("base") or branch_store.DEFAULT_BASE)
    repos = _branch_repos(settings, projects)
    errors: list[dict] = []
    by_verdict = {name: 0 for name in branch_store.VERDICTS}
    safe_count = deleted_count = refused_count = 0
    all_rows: list[dict] = []
    totals = {"total": 0, "held": 0, "unique": 0, "safe_unheld": 0}
    checked_repos: list[str] = []
    for repo in repos:
        try:
            census = branch_store.census(repo, base)
        except branch_store.BranchError as exc:
            errors.append({"repo": str(repo), "error": str(exc)})
            continue
        checked_repos.append(str(repo))
        summary = census.summary()
        totals["total"] += summary["total"]
        totals["held"] += summary["held"]
        totals["unique"] += summary["by_verdict"]["unique"]
        for name in by_verdict:
            by_verdict[name] += summary["by_verdict"][name]
        rows = [
            row
            for row in census.select(safe_only=True, held=False)
            if row.safe and not row.held
        ]
        result = branch_store.prune(repo, rows, apply=apply)
        for raw in result["deleted"]:
            entry = {
                **raw,
                "repo": str(repo),
                "action": "deleted" if raw.get("deleted") else "would-delete",
            }
            detail = _branch_ref_detail(entry)
            safe_count += 1
            if raw.get("deleted"):
                deleted_count += 1
            all_rows.append(detail)
        for raw in result["refused"]:
            entry = {
                **raw,
                "repo": str(repo),
                "action": "refused",
            }
            detail = _branch_ref_detail(entry)
            refused_count += 1
            all_rows.append(detail)
    totals["safe_unheld"] = safe_count
    totals["deleted"] = deleted_count
    totals["refused"] = refused_count
    totals["would_delete"] = safe_count if not apply else 0
    totals["by_verdict"] = by_verdict
    truncated = len(all_rows) > LIST_CAP or len(errors) > LIST_CAP
    return {
        "ok": not errors and not refused_count,
        "apply": apply,
        "base": base,
        "repo_count": len(checked_repos),
        "repos": checked_repos,
        "counts": totals,
        "safe_count": safe_count,
        "deleted_count": deleted_count,
        "refused_count": refused_count,
        "unique_count": totals["unique"],
        "held_count": totals["held"],
        "refs": all_rows[:LIST_CAP],
        "truncated": truncated,
        "errors": errors[:LIST_CAP],
    }


def _standup(conn) -> dict:
    rows = conn.execute(
        "SELECT state, COUNT(*) AS n FROM messages GROUP BY state"
    ).fetchall()
    counts = {str(row["state"]): int(row["n"]) for row in rows}
    counts = {name: counts.get(name, 0) for name in STATE_NAMES}
    oldest = conn.execute(
        "SELECT id, recipient, created_at FROM messages WHERE state = 'queued' "
        "ORDER BY created_at ASC LIMIT 1"
    ).fetchone()
    attention = conn.execute(
        "SELECT id, state FROM messages WHERE state IN ('dead', 'failed', 'needs_input') "
        "ORDER BY updated_at DESC LIMIT ?",
        (LIST_CAP,),
    ).fetchall()
    return {
        "ok": not (counts["dead"] or counts["failed"] or counts["needs_input"]),
        "counts": counts,
        "oldest_queued": db.row_to_dict(oldest) if oldest is not None else None,
        "attention": [db.row_to_dict(row) for row in attention],
    }


def _dead_rows(settings) -> dict:
    """Unclear dead/failed rows from the last 30m dead-settle report."""
    report = dead_settle.read_report(settings)
    unclear = report.get("unclear", [])
    return {
        "ok": not unclear,
        "unclear_count": report.get("unclear_count", len(unclear)),
        "unclear": unclear[:LIST_CAP],
        "generated_at": report.get("generated_at"),
        "report": str(dead_settle.report_path(settings)),
    }


def compose(
    conn,
    settings,
    projects=None,
    now: datetime | None = None,
    disk: dict | None = None,
    disk_monitor: dict | None = None,
    branches_config: dict | None = None,
) -> dict:
    """All maintenance checks in one deterministic payload."""
    if disk_monitor is None:
        disk_monitor = {
            "space": diskmon.space_report(settings),
            "growth": _cached_growth(settings),
        }
    payload = {
        "generated_at": db.iso(now),
        "job": JOB_NAME,
        "backlog": _backlog(settings),
        "staleness": _staleness(settings, projects),
        "standup": _standup(conn),
        "dead_rows": _dead_rows(settings),
        "disk": disk if disk is not None else diskhygiene.scan(),
        "disk_space": disk_monitor["space"],
        "disk_growth": diskmon.bounded_growth(disk_monitor["growth"], LIST_CAP),
        "branches": _branches(settings, projects, branches_config),
    }
    payload["ok"] = all(
        payload[section]["ok"] for section in SECTIONS
    )
    payload["drift"] = not payload["ok"]
    return payload


def _cached_growth(settings) -> dict:
    """Last growth sample for read-only reports; never runs the heavy scan."""
    state = diskmon.load_state(settings)
    entries = diskmon._entry_sizes(state)
    top = diskmon.saved_top(settings, LIST_CAP)
    return {
        "ok": True,
        "status": "cached" if entries else "skipped",
        "skipped": None if entries else "no growth sample yet",
        "root": state.get("root"),
        "sampled_at": state.get("sampled_at_iso"),
        "baseline": False,
        "total_bytes": sum(item["bytes"] for item in entries.values()),
        "top": top,
        "anomalies": [],
        "offenders": [],
        "thresholds": state.get("thresholds") or {},
    }


def _encode(payload: dict) -> str:
    text = json.dumps(payload, ensure_ascii=False, indent=1)
    if len(text.encode("utf-8")) <= MAX_REPORT_BYTES:
        return text
    trimmed = json.loads(json.dumps(payload))
    trimmed["truncated"] = True
    for section in SECTIONS:
        part = trimmed.get(section, {})
        for key in (
            "findings",
            "unclear",
            "stale",
            "attention",
            "files",
            "entries",
            "top",
            "anomalies",
            "safe",
            "deleted",
            "refused",
            "refs",
            "errors",
        ):
            if isinstance(part.get(key), list):
                part[key] = part[key][:2]
    text = json.dumps(trimmed, ensure_ascii=False, indent=1)
    while len(text.encode("utf-8")) > MAX_REPORT_BYTES:
        text = text[: MAX_REPORT_BYTES // 2]
    return text


def run(conn, org, settings, now: datetime | None = None) -> dict:
    """Compose, write one bounded report and audit it. No model run.

    The disk guard runs first so the report describes the tree after reclamation:
    retired trigram generations and a stale over-cap index are deleted here
    without spending a model run (2026-11-28 tgrep incident).
    """
    disk = diskhygiene.maintenance_tick()
    disk_monitor = diskmon.maintenance_tick(settings, now=now, conn=conn)
    payload = compose(
        conn,
        settings,
        getattr(org, "projects", {}) or {},
        now=now,
        disk=disk,
        disk_monitor=disk_monitor,
        branches_config=getattr(org, "branches", {}) or {},
    )
    text = _encode(payload)
    path = report_path(settings, now)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)
    space = disk_monitor["space"]
    first = space["spaces"][0] if space.get("spaces") else {}
    summary = {
        "report": str(path),
        "bytes": len(text.encode("utf-8")),
        "ok": payload["ok"],
        "backlog_findings": payload["backlog"].get("finding_count", 0),
        "stale_branches": payload["staleness"].get("count", 0),
        "dead": payload["standup"]["counts"].get("dead", 0),
        "dead_unclear": payload["dead_rows"].get("unclear_count", 0),
        "disk_hotspots": payload["disk"].get("count", 0),
        "disk_reclaimed_bytes": payload["disk"].get("prune", {}).get("reclaimed_bytes", 0),
        "disk_space_status": space.get("status"),
        "disk_free_bytes": first.get("free_bytes"),
        "disk_growth_offenders": disk_monitor["growth"].get("offenders", []),
        "disk_alerts": disk_monitor.get("alerts", {}),
        "branch_safe": payload["branches"].get("safe_count", 0),
        "branches_deleted": payload["branches"].get("deleted_count", 0),
        "branches_apply": payload["branches"].get("apply", False),
    }
    db.audit(conn, "maintenance", "maintenance.tick", str(path), summary)
    branch_section = payload["branches"]
    if branch_section.get("repo_count") or branch_section.get("errors"):
        db.audit(
            conn,
            "maintenance",
            "maintenance.branches",
            str(path),
            {
                "apply": branch_section["apply"],
                "base": branch_section["base"],
                "repos": branch_section["repos"],
                "counts": branch_section["counts"],
                "refs": branch_section["refs"],
                "truncated": branch_section["truncated"],
                "errors": branch_section["errors"],
            },
        )
    return summary
