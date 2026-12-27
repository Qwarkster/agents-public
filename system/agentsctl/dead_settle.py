"""Zero-LLM recurring settlement of dead/failed rows (SI-191 scheduled).

Every ``every: 30m`` tick the scheduler runs ``clean_completed(apply=True)``:
dead/failed rows whose latest linked run finished ``done`` with a durable
artifact, or whose cited PRs are all MERGED, are dismissed with
``reason_code=obsolete`` and audited as ``message.dismissed``. The pass only
reads ``dead``/``failed`` rows, so a repeated tick is a no-op and never retries
work.

Rows that do not meet the deterministic evidence bar are never changed. They
are written to a bounded ``runtime/dead-settle/unclear.json`` report (id, state,
recipient, age, linked run and reason) and audited as ``dead.settle`` so the
maintenance digest and the 45m standup can surface them for owner review.
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path

from . import db, settle

JOB_NAME = "dead-settle"
LIST_CAP = 8


def report_dir(settings) -> Path:
    return Path(settings.home) / "runtime" / "dead-settle"


def report_path(settings) -> Path:
    return report_dir(settings) / "unclear.json"


def _unclear_row(item: dict) -> dict:
    return {
        "id": item.get("id"),
        "state": item.get("state"),
        "recipient": item.get("recipient"),
        "subject": item.get("subject"),
        "run": item.get("run"),
        "created_at": item.get("created_at"),
        "age_minutes": item.get("age_minutes"),
        "reason": item.get("reason"),
    }


def run(
    conn,
    org,
    settings,
    now: datetime | None = None,
    mailbox=None,
    pr_state=None,
) -> dict:
    """Settle eligible rows, write the bounded unclear report and audit both."""
    moment = now or db.utcnow()
    report = settle.clean_completed(
        conn,
        org=org,
        mailbox=mailbox,
        apply=True,
        pr_state=pr_state,
        actor=JOB_NAME,
        now=moment,
    )
    unclear = [_unclear_row(item) for item in report["unclear"]]
    payload = {
        "generated_at": db.iso(moment),
        "unclear_count": len(unclear),
        "unclear": unclear[:LIST_CAP],
        "cancelled_count": report["cancelled_count"],
        "cancelled_ids": [item["id"] for item in report["cancelled"]],
    }
    path = report_path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)
    summary = {
        "job": JOB_NAME,
        "report": str(path),
        "scanned": report["scanned"],
        "cancelled": report["cancelled_count"],
        "cancelled_ids": payload["cancelled_ids"],
        "unclear": len(unclear),
        "unclear_rows": unclear[:LIST_CAP],
        "unclear_truncated": len(unclear) > LIST_CAP,
    }
    db.audit(conn, JOB_NAME, "dead.settle", str(path), summary)
    return summary


def read_report(settings) -> dict:
    """Return the last unclear-row report, or an empty bounded shape."""
    try:
        raw = json.loads(report_path(settings).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"generated_at": None, "unclear_count": 0, "unclear": []}
    if not isinstance(raw, dict):
        return {"generated_at": None, "unclear_count": 0, "unclear": []}
    rows = raw.get("unclear")
    rows = rows if isinstance(rows, list) else []
    return {
        "generated_at": raw.get("generated_at"),
        "unclear_count": int(raw.get("unclear_count") or len(rows)),
        "unclear": [_unclear_row(item) for item in rows[:LIST_CAP] if isinstance(item, dict)],
    }
