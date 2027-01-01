"""Weekly advisory line-count hygiene for the split panel assets.

The 3,000-line rule for ``system/agentsctl/static/panel/`` is advisory: feature
PRs are not gated on it, and crossing 3,000 lines opens one later refactor task
(shared decision ``decision.panel-line-limit-advisory-2026-12-30``; audit
``docs/reports/2026-12-27-work-time-limits-policy-audit.md`` section 5).

This zero-LLM scheduler job scans every top-level file in the split panel
directory. For each file above 3,000 lines it enqueues at most one low-priority
``frontend`` refactor task per crossing (``refactor phase: split <asset> over
3,000 lines``). The crossing is remembered in
``runtime/panel-hygiene/state.json`` so weekly ticks do not repeat the task; an
already open/queued refactor task in the DB also dedupes it, and the crossing
re-arms once the asset drops back to 3,000 lines or fewer. A no-op run writes
its audit/journal row and queues nothing. No backlog row is added and feature
PRs are untouched (``rewrite.freeze`` respected).
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
import json

from . import db

JOB_NAME = "panel-hygiene"
AUDIT_ACTION = "panel.hygiene"
THRESHOLD_LINES = 3000
TARGET_AGENT = "frontend"
PROJECT = "agents"
STATE_FILENAME = "state.json"
PANEL_RELATIVE_DIR = Path("system") / "agentsctl" / "static" / "panel"
OPEN_STATES = ("queued", "claimed", "running", "paused", "needs_input", "waiting")


def asset_line_counts(panel_dir: Path | str) -> dict[str, int]:
    """Line counts for every top-level file in the split panel directory."""
    directory = Path(panel_dir)
    if not directory.is_dir():
        return {}
    counts: dict[str, int] = {}
    for path in sorted(directory.iterdir()):
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        counts[path.name] = len(text.splitlines())
    return counts


def subject_for(asset: str) -> str:
    return f"refactor phase: split {asset} over 3,000 lines"


def task_body(asset: str, lines: int) -> str:
    return (
        f"Panel asset `system/agentsctl/static/panel/{asset}` is {lines} lines, "
        "over the 3,000-line advisory threshold "
        "(decision.panel-line-limit-advisory-2026-12-30; "
        "docs/reports/2026-12-27-work-time-limits-policy-audit.md section 5). "
        "The threshold is advisory and feature PRs are not blocked by it; this "
        "task owns the later refactor slice.\n\n"
        "Acceptance:\n"
        "- Split along the existing view boundaries (do not re-route or compact "
        "unrelated feature code just to satisfy a line count).\n"
        "- Preserve the byte-exact legacy mirror/reassembly contract between "
        "`system/agentsctl/static/panel/` and legacy `system/agentsctl/static/index.html`; "
        "keep the shell asset order and router whitelist in sync if you add an asset.\n"
        "- Tests pass: `python3 -m unittest system.tests.test_panel_split -v` "
        "and the panel test slice for any other file you touch."
    )


def _load_state(path: Path) -> dict:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"version": 1, "assets": {}}
    if not isinstance(raw, dict):
        return {"version": 1, "assets": {}}
    assets = raw.get("assets")
    if not isinstance(assets, dict):
        raw["assets"] = {}
    raw["version"] = 1
    return raw


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)


def _open_refactor(conn, asset: str) -> str | None:
    """Existing queued/claimed/running refactor task for ``asset``, if any."""
    placeholders = ",".join("?" for _ in OPEN_STATES)
    rows = conn.execute(
        "SELECT id, subject, refs_json FROM messages"
        " WHERE recipient = ? AND type = 'task'"
        f" AND state IN ({placeholders})"
        " ORDER BY created_at DESC",
        (TARGET_AGENT, *OPEN_STATES),
    ).fetchall()
    subject = subject_for(asset)
    for row in rows:
        if str(row["subject"] or "").strip() == subject:
            return str(row["id"])
        refs = db.loads(row["refs_json"], {})
        if isinstance(refs, dict) and refs.get("panel_refactor") == asset:
            return str(row["id"])
    return None


def _enqueue_refactor(conn, org, settings, asset: str, lines: int, now: datetime):
    from .inbox import Mailbox, enqueue
    from .models import Envelope

    envelope = Envelope.from_dict(
        {
            "to": TARGET_AGENT,
            "from": "ops",
            "type": "task",
            "project": PROJECT,
            "priority": "low",
            "subject": subject_for(asset),
            "body": task_body(asset, lines),
            "refs": {
                "source": JOB_NAME,
                "panel_refactor": asset,
                "threshold_lines": THRESHOLD_LINES,
                "observed_lines": lines,
            },
        }
    )
    return enqueue(
        conn,
        envelope,
        Mailbox(settings.mail_dir),
        agents=list(org.agents),
        org=org,
    )


def run(
    conn,
    org,
    settings,
    now: datetime | None = None,
    *,
    panel_dir: Path | str | None = None,
) -> dict:
    """Scan split panel assets and enqueue one refactor task per new crossing."""
    home = Path(settings.home)
    directory = (
        Path(panel_dir)
        if panel_dir is not None
        else home / PANEL_RELATIVE_DIR
    )
    moment = now or db.utcnow()
    stamp = moment.strftime("%Y-%m-%d")
    out_dir = home / "runtime" / "panel-hygiene"
    state_path = out_dir / STATE_FILENAME
    journal_path = out_dir / f"{stamp}.json"

    state = _load_state(state_path)
    tracked: dict = state.get("assets") if isinstance(state.get("assets"), dict) else {}
    counts = asset_line_counts(directory)
    above = {name: lines for name, lines in counts.items() if lines > THRESHOLD_LINES}

    rearmed = sorted(name for name in list(tracked) if name not in above)
    for name in rearmed:
        tracked.pop(name, None)

    opened: list[dict] = []
    deduped: list[dict] = []
    changed = bool(rearmed)
    for asset in sorted(above):
        lines = above[asset]
        if asset in tracked:
            if tracked[asset].get("lines") != lines:
                tracked[asset]["lines"] = lines
                changed = True
            continue
        existing = _open_refactor(conn, asset)
        if existing:
            tracked[asset] = {
                "lines": lines,
                "crossed_at": db.iso(moment),
                "message_id": existing,
                "subject": subject_for(asset),
            }
            deduped.append({"asset": asset, "lines": lines, "message_id": existing})
            changed = True
            continue
        message_id = _enqueue_refactor(conn, org, settings, asset, lines, moment)
        tracked[asset] = {
            "lines": lines,
            "crossed_at": db.iso(moment),
            "message_id": message_id,
            "subject": subject_for(asset),
        }
        opened.append({"asset": asset, "lines": lines, "message_id": message_id})
        changed = True

    state["version"] = 1
    state["assets"] = tracked
    if changed:
        _write_json(state_path, state)

    detail = {
        "job": JOB_NAME,
        "threshold_lines": THRESHOLD_LINES,
        "panel_dir": str(directory),
        "assets": counts,
        "over_limit": above,
        "crossings": sorted(tracked),
        "opened": opened,
        "deduped": deduped,
        "rearmed": rearmed,
        "state": str(state_path),
        "journal": str(journal_path),
        "changed": changed,
        "message_id": opened[0]["message_id"] if opened else None,
    }
    _write_json(journal_path, {"ts": db.iso(moment), **detail})
    db.audit(conn, JOB_NAME, AUDIT_ACTION, None, detail)
    return detail
