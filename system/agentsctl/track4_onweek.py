"""On-week gate verification for the five Track 4 v2 router flags.

After the 2026-12-25 switch all five v2 flags are ``on``: guard, prompt,
runner and metrics were observed live at 2026-12-25T13:04:05Z (supervisor
restart), and panel static at 2026-12-25T13:04:03Z (web restart). Each flag is
eligible for retirement only after seven consecutive days ``on`` from its
observed live start (earliest 2027-01-01T13:04:05Z; panel static 13:04:03Z),
and only after the 2026-12-31T03:15Z expansion window is closed out by
``sched_expansion_week_verify`` at 03:30Z.

This zero-LLM job checks, without changing any flag or state:

* ``copilot.env`` still matches the expected 1.0.129-base sha256
  (``044b4d58...`` with the expansion line present, ``e998e9b1...`` once the
  2026-12-31T03:30Z close-out removes only ``AGENTS_EXPANSION_PROFILE``) and
  all five v2 flags are still ``on`` (a rollback or any other edit resets the
  clock; the documented 2026-12-26T02:46:54Z CLI-bin-only edit from 1.0.120 to
  1.0.129 changed the sha without touching a flag);
* the post-flip canary rows in ``runtime/usage/shadow/metrics_v2.jsonl`` and
  ``panel_static_v2.jsonl`` are ``flag=on``, ``matched=true`` and error-free,
  with full-week coverage: >= 660 rows in the seven-day window (scaled to the
  elapsed slots before the window ends), first row within 30m of the live
  start, last within 30m of the window end (or of now), max gap <= 30m;
* the pre-flip shadow logs ``guard_engine_v2.jsonl``, ``prompt_builder_v2.jsonl``
  and ``runner_stages_v2.jsonl`` are static (nothing written after the switch);
* the ``sched_expansion_week_verify`` dependency is still in the schedule store
  and the expansion window metadata is intact; at/after its 03:30Z fire time
  the behaviour-contract after row must be recorded.

The report written to ``runtime/usage/track4_onweek/report.json`` is
keys-and-hashes-only (flag modes, counts, timestamps, digests, no message
bodies or prompt text). It is run by ``sched_track4_onweek_health``
(recurring, ``every: 6h``) and ``sched_track4_retirement_verify`` (one-shot
2027-01-01T13:15Z); it exits non-zero on drift/rollback or before eligibility.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import db, schedule_store, shadow
from .config import _read_env_file

JOB_NAME = "track4-onweek-verify"
AUDIT_ACTION = "track4.onweek"
REPORT_RELPATH = ("runtime", "usage", "track4_onweek", "report.json")

# Observed live clock starts recorded in docs/rewrite-retirement-audit.md sec 3
# and docs/rewrite-si-loop-readiness-audit.md sec 1. Earliest retirement is the
# live start plus seven days (7x24h).
FLAG_SPECS = (
    ("AGENTS_GUARD_ENGINE_V2", "2026-12-25T13:04:05Z", "2027-01-01T13:04:05Z", "guard_engine_v2"),
    ("AGENTS_PROMPT_BUILDER_V2", "2026-12-25T13:04:05Z", "2027-01-01T13:04:05Z", "prompt_builder_v2"),
    ("AGENTS_RUNNER_STAGES_V2", "2026-12-25T13:04:05Z", "2027-01-01T13:04:05Z", "runner_stages_v2"),
    ("AGENTS_METRICS_V2", "2026-12-25T13:04:05Z", "2027-01-01T13:04:05Z", "metrics_v2"),
    ("AGENTS_PANEL_STATIC_V2", "2026-12-25T13:04:03Z", "2027-01-01T13:04:03Z", "panel_static_v2"),
)
V2_FLAGS = tuple(spec[0] for spec in FLAG_SPECS)
LIVE_START_BY_STAGE = {spec[3]: spec[1] for spec in FLAG_SPECS}
# The 2026-12-31T03:30Z expansion close-out (sched_expansion_week_verify) backs
# up copilot.env, removes only the AGENTS_EXPANSION_PROFILE line and keeps the
# five v2 flags on. Removing that one line changes the file sha256 from
# 044b4d58... to e998e9b1..., so both hashes are expected: the pre-close-out
# one while the expansion line is present and the post-close-out one once it
# is gone. Any other content change is drift. Both hashes are on the 1.0.129
# CLI-bin base: the operator redirected AGENTS_COPILOT_BIN at 2026-12-26T02:46:54Z
# from 1.0.120 to 1.0.129 without changing any v2 flag or the expansion line,
# which superseded the 1.0.120-base pair (33e053a5... / eee587d0...). Reverting
# to that older bin base is drift by design.
EXPECTED_ENV_SHA256 = "044b4d585d7962fbe473d44d1c95784963ea7e97fea09f639427780843f2acaf"
POST_CLOSEOUT_ENV_SHA256 = "e998e9b12ace63d682db337fd75973328c816e431831d893ac2c0774d6fb7f3f"
EXPECTED_ENV_SHA256_BY_MODE = {
    "expansion": EXPECTED_ENV_SHA256,
    "post_closeout": POST_CLOSEOUT_ENV_SHA256,
}
EXPANSION_FLAG = "AGENTS_EXPANSION_PROFILE"
EARLIEST_RETIREMENT = "2027-01-01T13:04:03Z"

CANARY_STAGES = ("metrics_v2", "panel_static_v2")
SHADOW_STATIC_STAGES = ("guard_engine_v2", "prompt_builder_v2", "runner_stages_v2")
# Full-week canary coverage thresholds mirrored from the parity-audit Step 4
# gate script: 15m cadence over 7 days = 672 slots, require >= 98% = 660 rows,
# first row within 30m of the live start, last within 30m of the window end
# (or of now, before the window ends), and no gap between rows above 30m.
# Before the gate window has run 7 days the row-count threshold is scaled to
# the elapsed slots (672/7 per day, ~98%, same ratio as 660/672) so the
# recurring 6h health check does not report a coverage shortfall during the
# first six days; from the window end it is exactly 660.
CANARY_WINDOW_END = "2027-01-01T13:04:05Z"
CANARY_WINDOW_END_BY_STAGE = {
    "metrics_v2": CANARY_WINDOW_END,
    "panel_static_v2": "2027-01-01T13:04:03Z",
}
CANARY_SLOTS_PER_WEEK = 672
CANARY_MIN_ROWS = 660
CANARY_COVERAGE_RATIO = CANARY_MIN_ROWS / CANARY_SLOTS_PER_WEEK
CANARY_MAX_GAP_SECONDS = 30 * 60
#: Exact 2026-12-26 supervisor main-loop starvation gaps documented in
#: docs/rewrite-parity-audit-readiness.md Step 4 and
#: docs/rewrite-retirement-audit.md: zero-LLM jobs ran synchronously and cold
#: scans of the events table blocked the loop, skipping the next canary slot.
#: Only these exact (start, end) pairs are waived; any other >30m gap is drift.
KNOWN_STALL_GAPS = {
    "metrics_v2": (
        ("2026-12-26T12:30:27Z", "2026-12-26T13:01:20Z"),
        ("2026-12-26T16:15:28Z", "2026-12-26T17:01:09Z"),
    ),
    "panel_static_v2": (
        ("2026-12-26T16:16:24Z", "2026-12-26T17:01:11Z"),
    ),
}
CANARY_EDGE_TOLERANCE_SECONDS = 30 * 60

EXPANSION_SCHEDULE_ID = "sched_expansion_week_verify"
EXPANSION_CRON = "30 3 31 12 *"
EXPANSION_PROFILE = "track3-expansion-2026-12"
EXPANSION_WINDOW_END = "2026-12-31T03:15:00Z"
EXPANSION_VERIFY_AT = "2026-12-31T03:30:00Z"
EXPANSION_AFTER_ROW_PENDING = "**After row: pending**"


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _as_utc(moment: datetime | None) -> datetime:
    if moment is None:
        return db.utcnow().astimezone(timezone.utc)
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _parse_ts(value: object) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _read_jsonl(path: Path) -> tuple[list[dict], bool]:
    if not path.is_file():
        return [], False
    records: list[dict] = []
    try:
        with path.open("r", encoding="utf-8") as handle:
            for raw in handle:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    item = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if isinstance(item, dict):
                    records.append(item)
    except OSError:
        return [], False
    return records, True


def _env_sha_mode(values: dict[str, str], actual_sha: str) -> tuple[str, str]:
    """Return (mode, expected sha) for the actual copilot.env.

    The expansion line's presence names the state: present -> pre-close-out
    (044b4d58...), removed -> post-close-out (e998e9b1...). Either known hash
    is accepted in either state so an operator who updated EXPECTED_ENV_SHA256
    itself, or restored a backup, still matches; any other content is drift.
    """
    profile = str(values.get(EXPANSION_FLAG, "") or "").strip()
    if profile in ("", "off", "0", "false", "no", "baseline"):
        mode = "post_closeout"
        expected = POST_CLOSEOUT_ENV_SHA256
    else:
        mode = "expansion"
        expected = EXPECTED_ENV_SHA256
    if actual_sha in (EXPECTED_ENV_SHA256, POST_CLOSEOUT_ENV_SHA256):
        expected = actual_sha
    return mode, expected


def _check_env(home: Path, now: datetime, drift: list[str]) -> dict:
    env_path = home / "copilot.env"
    present = env_path.is_file()
    actual_sha = _sha256_file(env_path) if present else ""
    values = _read_env_file(env_path) if present else {}
    sha_mode, expected_sha = _env_sha_mode(values, actual_sha)
    if not present:
        drift.append("copilot_env_missing")
    elif actual_sha != expected_sha:
        drift.append("copilot_env_sha_mismatch")
    flags: dict[str, dict] = {}
    for name, live_start, earliest, stage in FLAG_SPECS:
        mode = str(values.get(name, "") or "").strip()
        on = mode.lower() == "on"
        if present and not on:
            drift.append(f"flag_not_on:{name}")
        earliest_dt = _parse_ts(earliest)
        clock_eligible = bool(earliest_dt and now >= earliest_dt)
        remaining = int((earliest_dt - now).total_seconds()) if earliest_dt else 0
        flags[name] = {
            "stage": stage,
            "mode": mode,
            "on": on,
            "live_start": live_start,
            "earliest_eligible": earliest,
            "clock_eligible": clock_eligible,
            "eligible": on and clock_eligible,
            "seconds_to_eligible": max(0, remaining),
        }
    return {
        "path": "copilot.env",
        "present": present,
        "sha256": actual_sha,
        "expected_sha256": expected_sha,
        "expected_sha256_by_mode": EXPECTED_ENV_SHA256_BY_MODE,
        "sha_mode": sha_mode,
        "sha256_ok": present and actual_sha == expected_sha,
        "flags": flags,
    }


def _check_canary(home: Path, stage: str, now: datetime) -> tuple[dict, list[str]]:
    path = shadow.shadow_log_path(home, stage)
    records, present = _read_jsonl(path)
    threshold = LIVE_START_BY_STAGE[stage]
    threshold_dt = _parse_ts(threshold)
    drift: list[str] = []
    post: list[dict] = []
    undated = 0
    for row in records:
        ts = _parse_ts(row.get("ts"))
        if ts is None:
            undated += 1
            continue
        if threshold_dt and ts >= threshold_dt:
            post.append(row)
    matched = sum(1 for row in post if row.get("matched") is True)
    errors = sum(1 for row in post if row.get("error"))
    flag_modes: dict[str, int] = {}
    differences = 0
    for row in post:
        mode = str(row.get("flag") or "missing")
        flag_modes[mode] = flag_modes.get(mode, 0) + 1
        if row.get("differences"):
            differences += 1
    if not present:
        drift.append(f"canary_missing:{stage}")
    elif not post:
        drift.append(f"canary_no_post_flip_rows:{stage}")
    else:
        if flag_modes != {"on": len(post)}:
            drift.append(f"canary_flag_not_on:{stage}")
        if matched != len(post):
            drift.append(f"canary_unmatched:{stage}")
        if errors:
            drift.append(f"canary_error:{stage}")
        if differences:
            drift.append(f"canary_differences:{stage}")
    if undated:
        drift.append(f"canary_undated:{stage}")
    timestamps = sorted(
        str(row.get("ts") or "") for row in post if _parse_ts(row.get("ts")) is not None
    )
    coverage = _canary_coverage(stage, post, threshold_dt, now)
    if bool(post):
        # Coverage/edge drift is only meaningful once rows exist; an empty log
        # already reports canary_no_post_flip_rows above.
        if not coverage["rows_ok"]:
            drift.append(f"canary_coverage_low:{stage}")
        if not coverage["gap_ok"]:
            drift.append(f"canary_gap:{stage}")
        if not coverage["first_ok"]:
            drift.append(f"canary_stale_start:{stage}")
        if not coverage["last_ok"]:
            drift.append(f"canary_stale_end:{stage}")
    report = {
        "stage": stage,
        "log": f"runtime/usage/shadow/{stage}.jsonl",
        "present": present,
        "rows": len(records),
        "post_flip_rows": len(post),
        "post_flip_threshold": threshold,
        "matched": matched,
        "matched_rate": round(matched / len(post), 4) if post else 0.0,
        "errors": errors,
        "differences": differences,
        "flag_modes": flag_modes,
        "undated_rows": undated,
        "first_ts": timestamps[0] if timestamps else "",
        "last_ts": timestamps[-1] if timestamps else "",
        "coverage": coverage,
        "sha256": _sha256_file(path) if present else "",
        "ok": present
        and bool(post)
        and matched == len(post)
        and errors == 0
        and differences == 0
        and undated == 0
        and flag_modes == {"on": len(post)}
        and coverage["ok"],
    }
    return report, drift


def _canary_coverage(
    stage: str,
    post: list[dict],
    start_dt: datetime | None,
    now: datetime,
) -> dict:
    """Full-week coverage and cadence for the post-flip canary rows.

    Mirrors the parity-audit Step 4 script: >= 660 rows in the fixed seven-day
    window, first row within 30m of the live start, last within 30m of the
    window end (or of now, before the window ends), and max gap <= 30m.
    """
    end_dt = _parse_ts(CANARY_WINDOW_END_BY_STAGE.get(stage, CANARY_WINDOW_END))
    if end_dt is None:
        end_dt = now
    window_end = min(now, end_dt)
    stamps = sorted(
        ts
        for ts in (_parse_ts(row.get("ts")) for row in post)
        if ts is not None and (start_dt is None or ts >= start_dt) and ts <= window_end
    )
    waived_pairs = {
        (_parse_ts(start), _parse_ts(end))
        for start, end in KNOWN_STALL_GAPS.get(stage, ())
    }
    pairs = list(zip(stamps, stamps[1:]))
    gaps = [int((b - a).total_seconds()) for a, b in pairs]
    max_gap = max(gaps) if gaps else 0
    waived: list[dict] = []
    unwaived: list[int] = []
    for a, b in pairs:
        seconds = int((b - a).total_seconds())
        if (a, b) in waived_pairs:
            waived.append({"start": _iso(a), "end": _iso(b), "seconds": seconds})
        else:
            unwaived.append(seconds)
    max_unwaived_gap = max(unwaived) if unwaived else 0
    first_ok = bool(
        stamps and start_dt and stamps[0] <= start_dt + timedelta(seconds=CANARY_EDGE_TOLERANCE_SECONDS)
    )
    last_ok = bool(
        stamps and stamps[-1] >= window_end - timedelta(seconds=CANARY_EDGE_TOLERANCE_SECONDS)
    )
    gap_ok = not unwaived or max_unwaived_gap <= CANARY_MAX_GAP_SECONDS
    rows = len(stamps)
    elapsed_slots = 0.0
    if start_dt:
        elapsed = (window_end - start_dt).total_seconds()
        elapsed_slots = max(0.0, elapsed) / 900.0
    scaled = int(elapsed_slots * CANARY_COVERAGE_RATIO)
    min_rows = CANARY_MIN_ROWS if elapsed_slots >= CANARY_SLOTS_PER_WEEK else scaled
    return {
        "window_start": _iso(start_dt) if start_dt else "",
        "window_end": _iso(window_end),
        "rows": rows,
        "min_rows": min_rows,
        "min_rows_full_week": CANARY_MIN_ROWS,
        "rows_ok": rows >= min_rows,
        "max_gap_seconds": max_gap,
        "max_unwaived_gap_seconds": max_unwaived_gap,
        "max_gap_limit_seconds": CANARY_MAX_GAP_SECONDS,
        "waived_gaps": waived,
        "gap_ok": gap_ok,
        "first_ts": _iso(stamps[0]) if stamps else "",
        "first_ok": first_ok,
        "last_ts": _iso(stamps[-1]) if stamps else "",
        "last_ok": last_ok,
        "ok": rows >= min_rows and gap_ok and first_ok and last_ok,
    }


def _check_shadow_static(home: Path, stage: str) -> tuple[dict, list[str]]:
    path = shadow.shadow_log_path(home, stage)
    records, present = _read_jsonl(path)
    threshold = LIVE_START_BY_STAGE[stage]
    threshold_dt = _parse_ts(threshold)
    drift: list[str] = []
    after = 0
    timestamps: list[str] = []
    for row in records:
        ts = _parse_ts(row.get("ts"))
        if ts is None:
            continue
        timestamps.append(str(row.get("ts") or ""))
        if threshold_dt and ts > threshold_dt:
            after += 1
    timestamps.sort()
    if not present:
        drift.append(f"shadow_missing:{stage}")
    elif after:
        drift.append(f"shadow_not_static:{stage}")
    report = {
        "stage": stage,
        "log": f"runtime/usage/shadow/{stage}.jsonl",
        "present": present,
        "rows": len(records),
        "last_ts": timestamps[-1] if timestamps else "",
        "after_flip_rows": after,
        "static_after": threshold,
        "sha256": _sha256_file(path) if present else "",
        "static": present and after == 0,
    }
    return report, drift


def _check_expansion(
    home: Path,
    schedules_path: Path | None,
    docs_path: Path | None,
    now: datetime,
    drift: list[str],
) -> dict:
    schedule_ok = False
    schedule_present = False
    if schedules_path is not None and schedules_path.is_file():
        try:
            store = json.loads(schedules_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            store = []
        entries = store if isinstance(store, list) else (store.get("schedules") or []) if isinstance(store, dict) else []
        entry = next(
            (
                item
                for item in entries
                if isinstance(item, dict) and item.get("id") == EXPANSION_SCHEDULE_ID
            ),
            None,
        )
        schedule_present = entry is not None
        if entry is not None:
            schedule_ok = (
                entry.get("enabled") is not False
                and entry.get("cron") == EXPANSION_CRON
                and entry.get("tz") == "UTC"
                and entry.get("location") == "home"
                and entry.get("outside_window") is True
            )
    if not schedule_ok:
        drift.append("expansion_schedule_missing_or_changed")

    window_path = home / "runtime" / "usage" / "shadow" / "expansion_profile.window.json"
    window_ok = False
    window_profile = ""
    window_until = ""
    window_present = False
    if window_path.is_file():
        window_present = True
        try:
            window = json.loads(window_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            window = {}
        if isinstance(window, dict):
            window_profile = str(window.get("profile") or "")
            window_until = str(window.get("until") or window.get("ends_at") or "")
            window_ok = (
                window_profile == EXPANSION_PROFILE
                and window_until == EXPANSION_WINDOW_END
            )
    if not window_ok:
        drift.append("expansion_window_missing_or_changed")

    after_row_pending: bool | None = None
    docs_present = bool(docs_path is not None and docs_path.is_file())
    if docs_present:
        try:
            after_row_pending = EXPANSION_AFTER_ROW_PENDING in docs_path.read_text(
                encoding="utf-8"
            )
        except OSError:
            docs_present = False
            after_row_pending = None

    window_end_dt = _parse_ts(EXPANSION_WINDOW_END)
    verify_at_dt = _parse_ts(EXPANSION_VERIFY_AT)
    if window_end_dt and now < window_end_dt:
        status = "pending"
    elif verify_at_dt and now < verify_at_dt:
        status = "awaiting_verify"
    else:
        recorded = docs_present and after_row_pending is False
        status = "verified" if recorded else "missing"
        if not recorded:
            drift.append("expansion_closeout_missing")
    return {
        "schedule_id": EXPANSION_SCHEDULE_ID,
        "schedule_present": schedule_present,
        "schedule_ok": schedule_ok,
        "cron": EXPANSION_CRON,
        "window_end": EXPANSION_WINDOW_END,
        "verify_at": EXPANSION_VERIFY_AT,
        "window_present": window_present,
        "window_ok": window_ok,
        "profile": window_profile,
        "until": window_until,
        "after_row_pending": after_row_pending,
        "status": status,
        "satisfied": status == "verified",
    }


def verify(
    home: Path | str,
    *,
    now: datetime | None = None,
    schedules_path: Path | str | None = None,
    docs_path: Path | str | None = None,
) -> dict:
    """Run every on-week gate check and return the keys-and-hashes-only report."""
    home = Path(home)
    now_dt = _as_utc(now)
    if schedules_path is None:
        schedules_path = home / "system" / "config" / "schedules.json"
    schedules_path = Path(schedules_path)
    if docs_path is None:
        docs_path = home / "docs" / "behaviour-contract.md"
    docs_path = Path(docs_path)

    drift: list[str] = []
    env = _check_env(home, now_dt, drift)
    canaries: dict[str, dict] = {}
    for stage in CANARY_STAGES:
        canary, stage_drift = _check_canary(home, stage, now_dt)
        canaries[stage] = canary
        drift.extend(stage_drift)
    static: dict[str, dict] = {}
    for stage in SHADOW_STATIC_STAGES:
        row, stage_drift = _check_shadow_static(home, stage)
        static[stage] = row
        drift.extend(stage_drift)
    expansion = _check_expansion(home, schedules_path, docs_path, now_dt, drift)

    flags_eligible = all(item["eligible"] for item in env["flags"].values())
    clock_eligible = all(item["clock_eligible"] for item in env["flags"].values())
    eligible = flags_eligible and expansion["satisfied"] and not drift
    report = {
        "job": JOB_NAME,
        "ts": _iso(now_dt),
        "ok": eligible,
        "eligible": eligible,
        "flags_eligible": flags_eligible,
        "clock_eligible": clock_eligible,
        "earliest_retirement": EARLIEST_RETIREMENT,
        "drift": sorted(drift),
        "env": env,
        "canaries": canaries,
        "shadow_static": static,
        "expansion": expansion,
    }
    return report


def render(report: dict) -> str:
    """Short human summary of the keys-and-hashes-only report."""
    lines = [
        f"Track 4 on-week gate {report['ts']}: "
        + ("OK (retirement eligible)" if report["ok"] else "NOT READY"),
        f"flags eligible: {report['flags_eligible']}  clock eligible: {report['clock_eligible']}  "
        f"drift: {len(report['drift'])}",
        f"copilot.env sha256: {report['env']['sha256']} (expected {report['env']['expected_sha256']})",
    ]
    for name, info in report["env"]["flags"].items():
        lines.append(
            f"  {name}: mode={info['mode'] or 'unset'} on={info['on']} "
            f"live={info['live_start']} earliest={info['earliest_eligible']} "
            f"eligible={info['eligible']}"
        )
    for stage, info in report["canaries"].items():
        coverage = info.get("coverage") or {}
        lines.append(
            f"  canary {stage}: post_flip_rows={info['post_flip_rows']} "
            f"matched={info['matched']} errors={info['errors']} flag_modes={info['flag_modes']} "
            f"coverage_rows={coverage.get('rows', 0)}/{coverage.get('min_rows', 0)} "
            f"max_gap_s={coverage.get('max_gap_seconds', 0)} ok={info['ok']}"
        )
    for stage, info in report["shadow_static"].items():
        lines.append(
            f"  shadow {stage}: rows={info['rows']} last_ts={info['last_ts']} static={info['static']}"
        )
    expansion = report["expansion"]
    lines.append(
        f"  expansion: status={expansion['status']} window_end={expansion['window_end']} "
        f"verify_at={expansion['verify_at']} schedule_ok={expansion['schedule_ok']}"
    )
    if report["drift"]:
        lines.append("drift: " + ", ".join(report["drift"]))
    return "\n".join(lines)


def _message_body(report: dict, report_path: Path) -> str:
    lines = [
        f"Track 4 on-week gate report at {report['ts']} (zero-LLM job {JOB_NAME}).",
        f"ok={report['ok']} eligible={report['eligible']} flags_eligible={report['flags_eligible']} "
        f"clock_eligible={report['clock_eligible']} earliest_retirement={report['earliest_retirement']}",
        "",
        "Per-flag eligibility (live clock start + 7x24h):",
    ]
    for name, info in report["env"]["flags"].items():
        lines.append(
            f"- {name}: mode={info['mode'] or 'unset'} on={info['on']} "
            f"live={info['live_start']} earliest={info['earliest_eligible']} "
            f"eligible={info['eligible']} seconds_to_eligible={info['seconds_to_eligible']}"
        )
    env = report["env"]
    lines.append(
        f"copilot.env sha256={env['sha256']} expected={env['expected_sha256']} "
        f"mode={env.get('sha_mode', '')} ok={env['sha256_ok']}"
    )
    lines.append("")
    lines.append("Canary post-flip rows (flag=on, matched, zero errors):")
    for stage, info in report["canaries"].items():
        coverage = info.get("coverage") or {}
        lines.append(
            f"- {stage}: rows={info['rows']} post_flip={info['post_flip_rows']} "
            f"matched={info['matched']} errors={info['errors']} "
            f"flag_modes={info['flag_modes']} first={info['first_ts']} last={info['last_ts']} "
            f"coverage_rows={coverage.get('rows', 0)}/{coverage.get('min_rows', 0)} "
            f"max_gap_s={coverage.get('max_gap_seconds', 0)} "
            f"gap_ok={coverage.get('gap_ok', False)} ok={info['ok']}"
        )
    lines.append("Shadow logs static after the switch:")
    for stage, info in report["shadow_static"].items():
        lines.append(
            f"- {stage}: rows={info['rows']} last_ts={info['last_ts']} "
            f"after_flip_rows={info['after_flip_rows']} static={info['static']}"
        )
    expansion = report["expansion"]
    lines.append(
        f"Expansion dependency: status={expansion['status']} window_end={expansion['window_end']} "
        f"verify_at={expansion['verify_at']} schedule_present={expansion['schedule_present']} "
        f"schedule_ok={expansion['schedule_ok']} window_ok={expansion['window_ok']} "
        f"after_row_pending={expansion['after_row_pending']}"
    )
    lines.append("Drift: " + (", ".join(report["drift"]) if report["drift"] else "none"))
    lines.append(f"Report JSON (keys-and-hashes only): {report_path}")
    lines.append(
        "No flag, copilot.env or rewrite.freeze was changed by this job. "
        "Reviewer parity audit is still required before rewrite.freeze active=false; "
        "the retirement PR is separate and only after 2027-01-01T13:04:05Z "
        "(panel static 13:04:03Z) and the expansion close-out."
    )
    return "\n".join(lines)


def _report_message(
    conn,
    org,
    settings,
    report: dict,
    report_path: Path,
    now: datetime,
) -> str | None:
    """Queue a report to ``main`` on drift or at/after the retirement gate."""
    earliest = _parse_ts(EARLIEST_RETIREMENT)
    at_gate = bool(earliest and now >= earliest)
    if not report["drift"] and not at_gate:
        return None
    from .inbox import Mailbox, enqueue
    from .models import Envelope

    if report["eligible"]:
        subject = "Track 4 on-week gate: retirement eligible (5/5 flags on for 7x24h)"
    elif report["drift"]:
        subject = "Track 4 on-week gate drift: " + ", ".join(report["drift"][:3])
    else:
        subject = "Track 4 on-week gate: retirement not yet eligible"
    envelope = Envelope.from_dict(
        {
            "to": "main",
            "from": "ops",
            "type": "report",
            "subject": subject,
            "body": _message_body(report, report_path),
            "priority": "normal",
        }
    )
    return enqueue(
        conn,
        envelope,
        Mailbox(settings.mail_dir),
        agents=list(org.agents),
        org=org,
    )


def run(conn, org, settings, now: datetime | None = None) -> dict:
    """Scheduler entry point for the ``track4-onweek-verify`` zero-LLM job."""
    home = Path(settings.home)
    now_dt = _as_utc(now)
    report = verify(
        home,
        now=now_dt,
        schedules_path=schedule_store.store_path(settings.org_config_path),
    )
    report_path = home.joinpath(*REPORT_RELPATH)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(
        json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    message_id = _report_message(conn, org, settings, report, report_path, now_dt)
    detail = {
        "job": JOB_NAME,
        "ok": report["ok"],
        "eligible": report["eligible"],
        "flags_eligible": report["flags_eligible"],
        "drift": list(report["drift"]),
        "report": str(report_path),
        "message_id": message_id,
    }
    db.audit(conn, JOB_NAME, AUDIT_ACTION, None, detail)
    return detail
