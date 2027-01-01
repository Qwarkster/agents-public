"""Read-only projection of the org's schedules for the Routines panel.

Combines the committed schedule specs (``org.schedules``, loaded from
``system/config/schedules.json``) with the live scheduler state
(``scheduler.plan`` plus the runtime ``schedules`` table) into one
human-readable view: what each routine does, its owning agent, its cadence in
words, site/window constraints, deferrals, and the next/last run stamps.

No scheduler logic lives here and nothing is written: the panel never parses
cron or reads the runtime DB itself. ``GET /api/routines`` serves this payload.
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

from . import db, location as location_mod, scheduler
from .config import Settings

ENDPOINT = "/api/routines"
API_VERSION = 1

# Zero-LLM maintenance jobs carry no `subject`; these human labels say what the
# routine does. Unknown job slugs fall back to a humanised slug.
JOB_LABELS = {
    "maintenance": "Scheduled maintenance",
    "worktree-lifecycle": "Worktree lifecycle cleanup",
    "dead-settle": "Settle dead and failed rows",
    "corpus-refresh": "Decision-corpus refresh",
    "branch-hygiene": "Stale branch hygiene",
    "panel-hygiene": "Panel asset hygiene",
    "panel-static-shadow": "Panel static v2 canary",
    "metrics-v2-shadow": "Metrics v2 canary",
    "track4-onweek-verify": "Track 4 on-week health check",
    "public-sync": "Public mirror sync",
}

_WEEKDAYS = {
    0: "Sunday",
    1: "Monday",
    2: "Tuesday",
    3: "Wednesday",
    4: "Thursday",
    5: "Friday",
    6: "Saturday",
}
_MONTHS = {
    1: "January", 2: "February", 3: "March", 4: "April", 5: "May",
    6: "June", 7: "July", 8: "August", 9: "September", 10: "October",
    11: "November", 12: "December",
}
_CRON_NAMES = {
    "sun": 0, "mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6,
}


def _job_label(job: str) -> str:
    slug = str(job or "").strip().lower()
    if not slug:
        return ""
    if slug in JOB_LABELS:
        return JOB_LABELS[slug]
    return slug.replace("-", " ").replace("_", " ").strip().capitalize()


def every_human(value: object) -> str:
    """Human words for a compact ``every`` interval (e.g. ``45m``)."""
    match = re.fullmatch(r"\s*(\d+)\s*([smhd])\s*", str(value or ""), re.IGNORECASE)
    if not match:
        return "every " + str(value or "")
    amount = int(match.group(1))
    unit = match.group(2).lower()
    names = {"s": "second", "m": "minute", "h": "hour", "d": "day"}
    return "every " + str(amount) + " " + names[unit] + ("" if amount == 1 else "s")


def _clock(hour: int, minute: int) -> str:
    return f"{hour:02d}:{minute:02d}"


def _single(field: str) -> int | None:
    text = field.strip()
    if re.fullmatch(r"\d+", text):
        return int(text)
    return None


def _weekday_span(field: str) -> list[int] | None:
    """Resolve a simple weekday field to sorted cron weekday numbers."""
    text = field.strip().lower()
    if text in _CRON_NAMES:
        return [_CRON_NAMES[text]]
    match = re.fullmatch(r"([a-z]{3})-([a-z]{3})", text)
    if match and match.group(1) in _CRON_NAMES and match.group(2) in _CRON_NAMES:
        start = _CRON_NAMES[match.group(1)]
        end = _CRON_NAMES[match.group(2)]
        return list(range(start, end + 1)) if start <= end else None
    return None


def _weekday_text(field: str) -> str | None:
    days = _weekday_span(field)
    if not days:
        return None
    if days == [1, 2, 3, 4, 5]:
        return "weekdays (Mon-Fri)"
    if days == [0, 6]:
        return "weekends"
    if len(days) == 1:
        return "on " + _WEEKDAYS[days[0]]
    return "on " + ", ".join(_WEEKDAYS[day] for day in days)


def _time_text(minute_field: str, hour_field: str) -> str | None:
    minute = _single(minute_field)
    hour = _single(hour_field)
    if minute is not None and hour is not None:
        return "at " + _clock(hour, minute)
    if minute is not None and "*/" in hour_field:
        return "at minute " + str(minute) + ", " + hour_field.strip()
    if minute is not None:
        span = re.fullmatch(r"(\d+)-(\d+)", hour_field.strip())
        if span:
            return "every hour from " + _clock(int(span.group(1)), minute) + \
                " to " + _clock(int(span.group(2)), minute)
        if hour_field.strip() == "*":
            return "hourly at minute " + str(minute)
    if hour is not None and minute_field.strip() == "*":
        return "every minute during hour " + str(hour).zfill(2)
    if minute_field.startswith("*/") and hour_field.strip() == "*":
        return "every " + minute_field[2:] + " minutes"
    return None


def cron_human(expr: object, tz: object = None) -> str:
    """Human words for the common 5-field cron forms; falls back to the expr."""
    raw = " ".join(str(expr or "").split())
    zone = str(tz or "UTC")
    fields = raw.split()
    if len(fields) != 5:
        return "cron " + (raw or "?") + " (" + zone + ")"
    minute_field, hour_field, dom_field, month_field, dow_field = fields
    time_text = _time_text(minute_field, hour_field)
    if time_text is None:
        return "cron " + raw + " (" + zone + ")"
    dom = _single(dom_field)
    month = _single(month_field)
    if dow_field.strip() != "*":
        weekday = _weekday_text(dow_field)
        if weekday is None:
            return "cron " + raw + " (" + zone + ")"
        day_text = weekday if weekday.startswith("weekdays") or weekday == "weekends" \
            else "weekly " + weekday
        return day_text[0].upper() + day_text[1:] + " " + time_text + " (" + zone + ")"
    if dom_field.strip() != "*":
        if dom is None:
            return "cron " + raw + " (" + zone + ")"
        if month is not None and month in _MONTHS:
            day_text = "yearly on " + _MONTHS[month] + " " + str(dom)
        elif month_field.strip() == "*":
            day_text = "monthly on day " + str(dom)
        else:
            return "cron " + raw + " (" + zone + ")"
        return day_text[0].upper() + day_text[1:] + " " + time_text + " (" + zone + ")"
    if month is not None and month in _MONTHS:
        return "Daily in " + _MONTHS[month] + " " + time_text + " (" + zone + ")"
    if month_field.strip() != "*":
        return "cron " + raw + " (" + zone + ")"
    return "Daily " + time_text + " (" + zone + ")"


def cadence(spec: dict) -> dict:
    """Human cadence plus the raw fields the UI never has to parse itself."""
    if spec.get("every"):
        return {
            "kind": "every",
            "human": every_human(spec.get("every")),
            "every": str(spec.get("every")),
            "cron": None,
            "tz": None,
        }
    if spec.get("cron"):
        return {
            "kind": "cron",
            "human": cron_human(spec.get("cron"), spec.get("tz")),
            "every": None,
            "cron": str(spec.get("cron")),
            "tz": str(spec.get("tz") or "UTC"),
        }
    return {"kind": "unknown", "human": "no cadence configured",
            "every": None, "cron": None, "tz": None}


def _location_name(settings: Settings) -> str:
    try:
        return location_mod.load(settings).name
    except Exception:
        return location_mod.DEFAULT_LOCATION


def _live_rows(settings: Settings) -> dict[str, dict]:
    path = Path(settings.db_path)
    if not path.is_file():
        return {}
    conn = None
    try:
        conn = db.connect(path)
        rows = conn.execute(
            "SELECT id, agent, next_run, last_run, enabled, deferred_json FROM schedules"
        ).fetchall()
    except sqlite3.Error:
        return {}
    finally:
        if conn is not None:
            conn.close()
    out: dict[str, dict] = {}
    for row in rows:
        out[str(row["id"])] = {
            "agent": row["agent"],
            "next_run": row["next_run"],
            "last_run": row["last_run"],
            "enabled": bool(row["enabled"]),
            "deferred": db.loads(row["deferred_json"], None)
            if "deferred_json" in row.keys() else None,
        }
    return out


def _routine(spec: dict, projected: dict, live: dict | None) -> dict:
    sid = spec.get("id") or scheduler.schedule_id(spec)
    projected = projected or {}
    live = live or {}
    state = projected.get("state") or (
        "disabled" if not bool(spec.get("enabled", True)) else "scheduled"
    )
    subject = str(spec.get("subject") or "").strip()
    job = str(spec.get("job") or "").strip()
    purpose = subject or _job_label(job) or "Scheduled routine"
    next_run = live.get("next_run") or projected.get("next_run")
    deferred_record = live.get("deferred")
    if not isinstance(deferred_record, dict):
        deferred_record = None
    deferred_by_window = bool(projected.get("deferred_by_window"))
    deferred_from = (
        (deferred_record or {}).get("slot")
        or projected.get("deferred_from")
        or None
    )
    deferred_to = (
        (deferred_record or {}).get("deferred_to")
        or (next_run if deferred_by_window else None)
    )
    deferred = bool(deferred_from or deferred_by_window or deferred_record)
    return {
        "id": sid,
        "agent": str(spec.get("agent") or ""),
        "title": purpose,
        "subject": subject or None,
        "job": job or None,
        "type": str(spec.get("type") or "task"),
        "priority": str(spec.get("priority") or "normal"),
        "enabled": bool(spec.get("enabled", True)),
        "live_enabled": bool(live["enabled"]) if "enabled" in live else None,
        "state": state,
        "next_run": next_run or None,
        "last_run": live.get("last_run") or None,
        "deferred": deferred,
        "deferred_by_window": deferred_by_window,
        "deferred_from": deferred_from,
        "deferred_to": deferred_to,
        "cadence": cadence(spec),
        "location": str(spec["location"]) if spec.get("location") else None,
        "outside_window": bool(spec.get("outside_window")),
        "note": str(spec.get("note") or "").strip() or None,
        "error": str(projected.get("error") or "").strip() or None,
    }


def _sort_key(row: dict) -> tuple:
    state_rank = {
        "scheduled": 0,
        "invalid": 1,
        "other-location": 2,
        "disabled": 3,
    }.get(row.get("state"), 4)
    if row.get("enabled") is False and state_rank < 2:
        state_rank = 1
    return (
        state_rank,
        0 if row.get("next_run") else 1,
        str(row.get("next_run") or ""),
        str(row.get("agent") or ""),
        str(row.get("title") or "").lower(),
    )


def payload(org, settings: Settings, now=None) -> dict:
    """Read-only combined view for ``GET /api/routines``."""
    now_dt = now or db.utcnow()
    site = _location_name(settings)
    try:
        plan = scheduler.plan(org, site, now=now_dt)
    except Exception as exc:  # a broken config still paints the empty state
        plan = {"location": site, "window": {"always_on": True, "tz": "UTC"},
                "open": True, "next_open": None, "schedules": [],
                "error": f"{type(exc).__name__}: {exc}"}
    projected = {row.get("id"): row for row in plan.get("schedules") or []}
    live_rows = _live_rows(settings)
    routines: list[dict] = []
    seen: set[str] = set()
    for spec in getattr(org, "schedules", []) or []:
        if not isinstance(spec, dict):
            continue
        sid = spec.get("id") or scheduler.schedule_id(spec)
        seen.add(sid)
        routines.append(_routine(spec, projected.get(sid) or {}, live_rows.get(sid)))
    # A runtime row disabled because its spec was removed stays visible so the
    # panel does not silently drop a routine the supervisor still tracks.
    for sid, live in live_rows.items():
        if sid in seen:
            continue
        routines.append({
            "id": sid,
            "agent": str(live.get("agent") or ""),
            "title": "Removed schedule",
            "subject": None,
            "job": None,
            "type": "task",
            "priority": "normal",
            "enabled": False,
            "live_enabled": bool(live.get("enabled")),
            "state": "disabled",
            "next_run": None,
            "last_run": live.get("last_run") or None,
            "deferred": False,
            "deferred_by_window": False,
            "deferred_from": None,
            "deferred_to": None,
            "cadence": {"kind": "unknown", "human": "no longer configured",
                        "every": None, "cron": None, "tz": None},
            "location": None,
            "outside_window": False,
            "note": "Tracked in the runtime DB but no longer present in schedules.json.",
            "error": None,
        })
    routines.sort(key=_sort_key)
    counts = {
        "total": len(routines),
        "active": sum(1 for r in routines if r["state"] == "scheduled" and r["enabled"]),
        "disabled": sum(1 for r in routines if r["state"] == "disabled" or not r["enabled"]),
        "other_location": sum(1 for r in routines if r["state"] == "other-location"),
        "invalid": sum(1 for r in routines if r["state"] == "invalid" or r["error"]),
        "deferred": sum(1 for r in routines if r["deferred"]),
    }
    return {
        "ok": True,
        "api_version": API_VERSION,
        "endpoint": ENDPOINT,
        "site": site,
        "location": site,
        "window": plan.get("window") or {"always_on": True, "tz": "UTC"},
        "open": bool(plan.get("open", True)),
        "next_open": plan.get("next_open"),
        "generated_at": db.iso(now_dt),
        "counts": counts,
        "routines": routines,
    }
