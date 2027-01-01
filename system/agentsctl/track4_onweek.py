"""On-week gate verification for the five Track 4 v2 router flags.

After the 2026-12-25 switch all five v2 flags are ``on``: guard, prompt,
runner and metrics were observed live at 2026-12-25T13:04:05Z (supervisor
restart), and panel static at 2026-12-25T13:04:03Z (web restart). Each flag is
eligible for retirement only after seven consecutive days ``on`` from its
observed live start (earliest 2027-01-01T13:04:05Z; panel static 13:04:03Z),
and only after the 2026-12-31T03:15Z expansion window is closed out by
``sched_expansion_week_verify`` at 03:30Z.

This zero-LLM job checks, without changing any flag or state:

* ``copilot.env`` matches the time-bound 1.0.129-base mode/sha: before
  ``EXPANSION_VERIFY_AT`` (2026-12-31T03:30:00Z) the AGENTS_EXPANSION_PROFILE
  line is present with its profile value + ``044b4d58...``; at/after it is
  absent/off + ``e998e9b1...`` regardless of the after row (drift markers
  expansion_profile_still_set / expansion_profile_missing_before_closeout);
  once all five v2 flags are absent/off from ``copilot.env`` the env is in
  post_retirement mode (absent/off flags allowed, + ``ddd7eb80...``); in the
  expansion/post_closeout modes all five v2 flags stay on; any rollback/other
  edit resets the clock.
* the post-flip canary rows in ``runtime/usage/shadow/metrics_v2.jsonl`` and
  ``panel_static_v2.jsonl`` are ``flag=on``, ``matched=true`` and error-free,
  with full-week coverage: >= 660 distinct slot timestamps in the seven-day
  window (scaled to the elapsed slots before the window ends), first row
  within 30m of the live start, last within 30m of the window end (or of now),
  max gap <= 30m; duplicate in-window timestamps fail closed as
  ``canary_duplicate_ts:<stage>`` (one distinct row per 15m slot); the
  pre-authorized gate-day metrics_v2 659-row literal waiver is default-off
  until a record is present in ``KNOWN_COVERAGE_WAIVERS`` and fails closed on
  every other ruling condition (see ``_apply_coverage_waiver``);
* the pre-flip shadow logs ``guard_engine_v2.jsonl``, ``prompt_builder_v2.jsonl``
  and ``runner_stages_v2.jsonl`` are static (nothing written after the switch);
* the live restart records ``runtime/process.json`` (supervisor) and
  ``runtime/web.json`` (panel) are present, valid JSON objects with a
  non-empty ``build`` and a parseable ``started_at`` between the stage live
  start and now (drift markers ``restart_process_*`` / ``restart_web_*``);
* Step 5 unexpected fallbacks: ``runtime/usage/shadow/router_fallback.jsonl``
  has no rows with ``ts >= 2026-12-25T13:04:05Z`` and no undated rows (drift
  markers ``router_fallback:<N>`` / ``router_fallback_undated``), and
  ``runtime/logs/supervisor.log`` is present and streamed line by line with no
  *effective* ``Traceback`` line in the post-flip window (raw tracebacks are
  counted and reported, but the exact 10 bootstrap ``CheckoutDriftError``
  tracebacks observed at ``2026-12-29T01:01:55Z`` are waived by main ruling;
  drift markers ``supervisor_traceback:<effective N>`` /
  ``supervisor_log_missing``), and it covers the post-flip window with a fresh
  last timestamp (drift markers ``supervisor_log_no_window_rows`` /
  ``supervisor_log_stale:<last_ts|missing>`` / ``supervisor_log_late_start``);
* the ``sched_expansion_week_verify`` dependency is still in the schedule store
  and the expansion window metadata is intact; at/after its 03:30Z fire time
  the behaviour-contract after row must be recorded and at least one in-window
  ``expansion_profile.jsonl`` run with ``profile=track3-expansion-2026-12``
  must exist (in-window runs=0 is G3 ``no_go`` reason ``expansion_runs_zero``).
  Close-out fails closed with ``expansion_after_row_pending`` (literal marker
  remains), ``expansion_after_row_missing`` (no non-pending, non-negated,
  non-modal, non-provisional/hedged ``After row`` line/sentence carrying a digit
  plus both ``baseline`` and ``expansion``; qualifiers such as ``subject to``,
  ``provisional(ly)``, ``preliminary``, ``draft``, ``interim``, ``unofficial``,
  ``so far``, ``for now``, ``unconfirmed``, ``disputed`` or ``with caveats`` rejected),
  ``expansion_audit_refresh_missing:<doc>`` (audit absent/unreadable),
  ``expansion_audit_stale:<doc>:<date|missing>`` (latest refresh marker before
  2026-12-31T03:30Z, date-only markers compared by day against 2026-12-31) or
  ``expansion_audit_future:<doc>:<date>`` (refresh later than now) for ``docs/rewrite-retirement-audit.md`` and
  ``docs/rewrite-si-loop-readiness-audit.md``; before 03:30Z G3 stays pending and these checks add no drift.

The report written to ``runtime/usage/track4_onweek/report.json`` is
keys-and-hashes-only (flag modes, counts, timestamps, digests, no message
bodies or prompt text). It is run by ``sched_track4_onweek_health``
(recurring, ``every: 6h``) and ``sched_track4_retirement_verify`` (one-shot
2027-01-01T13:15Z); it exits non-zero on drift/rollback or before eligibility.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import (
    backlog as backlog_store,
    db,
    expansion_profile,
    freeze as freeze_store,
    schedule_store,
    shadow,
)
from .config import ConfigError, Org, _read_env_file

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
# Time-bound env modes (EXPANSION_VERIFY_AT = 2026-12-31T03:30:00Z): before
# the close-out verify time copilot.env must be in expansion mode (the
# AGENTS_EXPANSION_PROFILE line present with its profile value and sha256
# 044b4d58...); at/after it copilot.env must be in post_closeout mode (that
# line absent/off and sha256 e998e9b1...), regardless of the after row. Once
# the retirement PR removes the five v2 flag lines from copilot.env (all five
# absent/off) the env is in post_retirement mode (sha256 ddd7eb80...);
# absent/off flags are allowed in that mode only. The close-out
# (sched_expansion_week_verify) backs up copilot.env, removes only the
# AGENTS_EXPANSION_PROFILE line and keeps the five v2 flags on; any other
# content is drift. All hashes are on the 1.0.129 CLI-bin base (the
# 2026-12-26T02:46:54Z operator 1.0.120->1.0.129 edit superseded
# 33e053a5... / eee587d0...; reverting to that older bin base is drift).
EXPECTED_ENV_SHA256 = "044b4d585d7962fbe473d44d1c95784963ea7e97fea09f639427780843f2acaf"
POST_CLOSEOUT_ENV_SHA256 = "e998e9b12ace63d682db337fd75973328c816e431831d893ac2c0774d6fb7f3f"
POST_RETIREMENT_ENV_SHA256 = "ddd7eb80d06a6f1dd8f104a25248dff1251b07553446053ef8b5977ba33b385c"
EXPECTED_ENV_SHA256_BY_MODE = {
    "expansion": EXPECTED_ENV_SHA256,
    "post_closeout": POST_CLOSEOUT_ENV_SHA256,
    "post_retirement": POST_RETIREMENT_ENV_SHA256,
}
EXPANSION_FLAG = "AGENTS_EXPANSION_PROFILE"
EARLIEST_RETIREMENT = "2027-01-01T13:04:03Z"
GATE_ELIGIBLE_SUBJECT = (
    "Track 4 on-week gate: retirement eligible (5/5 flags on for 7x24h)"
)
GATE_NOT_ELIGIBLE_SUBJECT = "Track 4 on-week gate: retirement not yet eligible"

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
#: Observed quarter-hour producer phase (seconds after each :00/:15/:30/:45
#: UTC) used to build the nominal canary slot grid for the informational
#: ``missed_slots`` fields: metrics_v2 rows land ~:15:25 (+25s; dispatch
#: :15:19), panel_static_v2 rows land ~:16:25 (+85s; dispatch :16:24).
CANARY_SLOT_PHASE_OFFSETS_SECONDS = {
    "metrics_v2": 25,
    "panel_static_v2": 85,
}
#: Same +/-90s row-matching tolerance as the 12:45Z pre-closeout monitor.
CANARY_SLOT_MATCH_TOLERANCE_SECONDS = 90
#: Exact 2026-12-26/27 supervisor main-loop starvation gaps documented in
#: docs/rewrite-parity-audit-readiness.md Step 4 and
#: docs/rewrite-retirement-audit.md: zero-LLM jobs ran synchronously and cold
#: scans of the events table blocked the loop, skipping the next canary slot.
#: The three 2026-12-26 gaps were waived in a29174e (#1693); the six later
#: windows (23:00Z, 02:00Z, 05:00Z on 2026-12-26/27) are the same pre-fix class
#: (sync jobs, builds aa3139b/8806af4/53e475f all pre-date a29174e) and are
#: waived here. The 2026-12-27T06:00:42Z->07:25:17Z metrics_v2 gap (5075s) is
#: attributed in run_179836040185237bd08 (#1699): after a29174e the off-loop
#: sched_metrics_v2_shadow job exceeded its 600s AGENTS_SCHED_JOB_TIMEOUT on
#: four slots during a 06:15-07:25Z host/DB contention window and was killed;
#: the 07:15Z slot completed at 07:25:17Z. All five v2 flags stayed on and
#: every row was matched=true with 0 errors (no canary mismatch). It is a
#: post-a29174e BackgroundJobs deadline defect fixed by per-job 840s timeout in
#: #1699; only this exact observed window is waived. The 2026-12-27T13:00:24Z
#: ->13:52:18Z metrics_v2 gap (3114s) is attributed in run_1798382869696d7e448:
#: the 13:15:31Z and 13:30:19Z sched_metrics_v2_shadow slots each ran past the
#: 840s per-job deadline and were killed at 13:29:46Z and 13:44:21Z (supervisor
#: log 309103-309104) while a long read transaction held the WAL read-mark and
#: the job's unbounded busy-retry waited; the 13:45:20Z slot completed at
#: 13:52:18Z. All five v2 flags stayed on and every row was matched=true with
#: 0 errors. metrics_shadow now bounds its connect/audit waits and snapshot
#: read-mark wait inside the deadline. The 2026-12-27T15:15:25Z->15:51:51Z
#: metrics_v2 gap (2186s) is pre-deploy: the 15:30:39Z sched_metrics_v2_shadow
#: slot ran on build 0c97ac1 and was killed at 15:44:52Z after 842.9s
#: (supervisor.log:309121) with no row; the 15:45:36Z retry on deployed
#: bdd38f5 logged its row at 15:51:51Z. The 2026-12-27T16:00:23Z->16:45:28Z
#: metrics_v2 gap (2705s) is post-deploy but the same observed class: the
#: 16:18:40Z slot dispatch (after database-is-locked loop errors at 16:16-16:18Z)
#: was killed by schedule.timeout at 16:33:10Z after 859.9s with no row, and
#: the 16:45:23Z dispatch logged its row at 16:45:28Z. All rows in both
#: windows are flag=on, matched=true with 0 errors. The 2026-12-29T14:45:23Z
#: ->15:15:24Z metrics_v2 gap (1801s) is a deploy/config-version-skew scheduler
#: failure, not a flag/parity regression (main ruling on the 2026-12-29T16:09:25Z
#: Track 4 report): the 15:00Z sched_metrics_v2_shadow slot ran while the
#: supervisor build a16cf4e was older than the shared checkout 996aa8c.
#: runtime/logs/supervisor.log:312826 (15:00:15Z) logged "org config reload
#: failed: ... projects.minecraft.services[0] has unknown keys: port" (optional
#: port added by PR #1830 / 996aa8c) and supervisor.log:312827 (15:00:22Z)
#: logged "scheduler job metrics-v2-shadow (sched_metrics_v2_shadow) exited 1
#: after 2.2s" with that ConfigError, so the 15:00Z slot produced no row.
#: Deploy activated 996aa8c at 15:02:32Z and restarted the supervisor on build
#: 996aa8c at 15:02:44Z; the next slot (15:15:24Z) logged matched=true and all
#: 385 post-flip rows are flag=on/matched=true with 0 errors. Only these exact
#: observed pairs are waived; any other >30m gap is drift. The 2026-12-29T21:45Z
#: slot miss is the same config-skew class, now from the host-local
#: project-repos map: home's runtime/config/project-repos.json gained
#: "chess-trainer" before registry PR #1842 (2f6ab78) merged at 21:59:06Z and
#: deployed at 22:01:28/22:03:46Z. supervisor.log:313781 (21:45:21Z) logged
#: sched_metrics_v2_shadow exited 1 after 2.1s and :313794 (21:46:26Z) logged
#: sched_panel_static_shadow exited 1 after 2.1s, both with ConfigError
#: "runtime/config/project-repos.json: unknown project 'chess-trainer'". The
#: paired observations 2026-12-29T21:30:26Z->22:00:26Z (metrics_v2, 1800s) and
#: 2026-12-29T21:31:25Z->22:01:26Z (panel_static_v2, 1801s) are waived; every
#: other row in both windows is flag=on/matched=true with 0 errors and 0
#: differences. The durable fix makes an unknown host-map slug a warning
#: instead of a ConfigError (config.py:_apply_host_project_repos), so a future
#: registration cannot repeat the skew.
KNOWN_STALL_GAPS = {
    "metrics_v2": (
        ("2026-12-26T12:30:27Z", "2026-12-26T13:01:20Z"),
        ("2026-12-26T16:15:28Z", "2026-12-26T17:01:09Z"),
        ("2026-12-26T23:00:26Z", "2026-12-26T23:33:56Z"),
        ("2026-12-27T02:00:31Z", "2026-12-27T02:36:36Z"),
        ("2026-12-27T05:00:35Z", "2026-12-27T05:43:08Z"),
        ("2026-12-27T06:00:42Z", "2026-12-27T07:25:17Z"),
        ("2026-12-27T13:00:24Z", "2026-12-27T13:52:18Z"),
        ("2026-12-27T15:15:25Z", "2026-12-27T15:51:51Z"),
        ("2026-12-27T16:00:23Z", "2026-12-27T16:45:28Z"),
        ("2026-12-29T14:45:23Z", "2026-12-29T15:15:24Z"),
        ("2026-12-29T21:30:26Z", "2026-12-29T22:00:26Z"),
    ),
    "panel_static_v2": (
        ("2026-12-26T16:16:24Z", "2026-12-26T17:01:11Z"),
        ("2026-12-26T23:01:25Z", "2026-12-26T23:34:23Z"),
        ("2026-12-27T02:02:10Z", "2026-12-27T02:36:53Z"),
        ("2026-12-27T05:01:32Z", "2026-12-27T05:43:37Z"),
        ("2026-12-29T21:31:25Z", "2026-12-29T22:01:26Z"),
    ),
}
CANARY_EDGE_TOLERANCE_SECONDS = 30 * 60
#: Exact false-positive canary rows waived by main ruling on the accepted G4
#: condition-1 triage report (msg_17984351156975044c5, 2026-12-28). Same
#: literal-canary policy as the 2026-12-26 gap waiver ruling: the snapshot
#: still compares every block, flags and thresholds are unchanged, and only
#: these exact rows (ts + observed signature) are waived. Evidence per row:
#: - 2026-12-27T23:27:28Z: LockTimeoutError at the snapshot deadline.
#:   sched_metrics_v2_shadow dispatched 23:15:22Z, row appended 23:27:29Z =
#:   726.5s ~ SNAPSHOT_BUDGET_SECONDS=720 (metrics_shadow.py:68);
#:   metrics.snapshot raised at the deadline so metrics_v2.snapshot never ran
#:   (legacy_bytes=v2_bytes=0, empty sha256 digests, changed_blocks=[]), so a
#:   v2/legacy divergence is impossible. Recovery slots 23:30:21Z->23:34:56Z
#:   and 23:45:24Z matched=true.
#: - 2026-12-28T05:00:25Z: deliverables filesystem race. metrics_shared.py
#:   deliverables() read runtime/out/*/merge-intent.jsonl and
#:   shared/artifacts/**/meta.json outside the SQLite read transaction;
#:   runtime/out/run_17984338596287530fa/merge-intent.jsonl recorded
#:   Qwarkster/towerrpg#4 at 2026-12-28T05:00:22Z (dispatch 05:00:20Z), so
#:   legacy counted 101 merges and v2 102 (equal bytes 595463, differing
#:   sha256, changed_blocks=[cost_per_merge,deliverables], no error). Durable
#:   fix: metrics_shadow freezes the deliverables inputs once per snapshot
#:   pair and passes them to both implementations.
#: - panel_static_v2 2026-12-28T16:16:25Z..18:01:25Z (8 rows): PR #1786
#:   (d6d15a0) added the run.validating/run.repairing branches only to the
#:   legacy static/index.html before the split panel JS fix in #1793 (9552011,
#:   merged 2026-12-28T17:58:35Z; canary matched=true again from 18:16:25Z).
#:   Each waived row is flag=on, matched=false, empty error,
#:   differences=["script"]; waived by main ruling recorded in the
#:   2026-12-28T17:50Z journal note under G2 of
#:   docs/rewrite-track4-lift-decision-packet.md:14.
PANEL_STATIC_V2_WAIVED_TS = (
    "2026-12-28T16:16:25Z",
    "2026-12-28T16:31:25Z",
    "2026-12-28T16:46:25Z",
    "2026-12-28T17:01:24Z",
    "2026-12-28T17:16:24Z",
    "2026-12-28T17:31:25Z",
    "2026-12-28T17:46:26Z",
    "2026-12-28T18:01:25Z",
)
KNOWN_CANARY_FALSE_POSITIVES = {
    "metrics_v2": {
        "2026-12-27T23:27:28Z": {
            "flag": "on",
            "matched": False,
            "error": "LockTimeoutError",
            "changed_blocks": (),
        },
        "2026-12-28T05:00:25Z": {
            "flag": "on",
            "matched": False,
            "error": "",
            "changed_blocks": ("cost_per_merge", "deliverables"),
        },
        # Clock-stability false positive: metrics_shared.cancellations (and
        # other clock-reading helpers) recomputed `since` from their own
        # db.utcnow() inside each snapshot, so in the sequential legacy-then-v2
        # dual read a message cancelled on the 7-day boundary entered legacy
        # only. Two messages cancelled at 2026-12-24T23:00:22Z (exactly 7 days
        # before this row) landed in legacy cancellations only. Fixed by
        # freezing one snapshot clock in metrics_shadow.build_record and
        # threading it through both snapshots and the shared helpers.
        "2026-12-31T23:00:24Z": {
            "flag": "on",
            "matched": False,
            "error": "",
            "changed_blocks": ("cancellations",),
        },
    },
    "panel_static_v2": {
        stamp: {
            "flag": "on",
            "matched": False,
            "error": "",
            "differences": ("script",),
        }
        for stamp in PANEL_STATIC_V2_WAIVED_TS
    },
}

#: Gate-day 659-row literal coverage waiver for metrics_v2, pre-authorized by
#: main ruling 2026-12-31T05:25Z (shared memory key
#: ``main.track4-gate-pregate-coverage-ruling-2026-12-31``). metrics_v2 is
#: zero-slack for the 2027-01-01T13:15Z retirement gate: 660 rows is the exact
#: floor over 672 15m slots, so one missed slot leaves 659 rows =
#: 659/672 = 98.07%, clearing the 98% ratio behind CANARY_MIN_ROWS=660.
#:
#: Default-off until recorded: a waiver applies only when a literal record for
#: the stage is present in KNOWN_COVERAGE_WAIVERS (empty by default). With no
#: record, coverage stays the strict ``rows >= min_rows`` rule and 659 rows
#: still drifts ``canary_coverage_low:metrics_v2``. The record is validated
#: fail-closed and applies ONLY for stage metrics_v2 in the full-week window
#: when ALL ruling conditions hold: rows == 659, gap_ok, first_ok, last_ok,
#: 0 unwaived error rows, 0 unmatched rows, panel_static_v2 ok, all five v2
#: flags on in copilot.env, and env mode post_closeout (sha_ok). Anything else
#: (658 rows, gap/first/last fail, any error/unmatched row, panel not ok, a
#: flag off, env expansion/post_retirement, partial window, or a record under
#: another stage) fails closed with canary_coverage_low:metrics_v2.
GATE_DAY_659_COVERAGE_WAIVER = {
    "stage": "metrics_v2",
    "ruling": "main.track4-gate-pregate-coverage-ruling-2026-12-31",
    "rows": 659,
    "slots": CANARY_SLOTS_PER_WEEK,
    "min_rows": CANARY_MIN_ROWS,
    "min_ratio": 0.98,
    "env_mode": "post_closeout",
    "panel_stage": "panel_static_v2",
}
#: Recorded opt-in coverage waivers by stage (stage -> literal record). Empty
#: by default so the strict coverage threshold is unchanged until a ruling is
#: recorded by adding an entry (e.g. {"metrics_v2": GATE_DAY_659_COVERAGE_WAIVER}).
KNOWN_COVERAGE_WAIVERS: dict[str, dict] = {}

# Step 5 post-flip window (same constant as the parity-audit Step 5 script and
# the supervisor live start above): router_fallback rows and supervisor.log
# tracebacks at/after this instant are drift.
STEP5_WINDOW_START = "2026-12-25T13:04:05Z"
ROUTER_FALLBACK_RELPATH = ("runtime", "usage", "shadow", "router_fallback.jsonl")
SUPERVISOR_LOG_RELPATH = ("runtime", "logs", "supervisor.log")
SUPERVISOR_RESTART_RELPATH = ("runtime", "process.json")
PANEL_RESTART_RELPATH = ("runtime", "web.json")
SUPERVISOR_LIVE_START = LIVE_START_BY_STAGE["guard_engine_v2"]
PANEL_LIVE_START = LIVE_START_BY_STAGE["panel_static_v2"]
RESTART_RECORD_SPECS = (
    ("process", SUPERVISOR_RESTART_RELPATH, SUPERVISOR_LIVE_START),
    ("web", PANEL_RESTART_RELPATH, PANEL_LIVE_START),
)
SUPERVISOR_LOG_MAX_STALE_SECONDS = 2 * 3600
_SUPERVISOR_TS_RE = re.compile(r"\[(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ)\]")
#: Exact-signature waiver for the 10 observed bootstrap CheckoutDriftError
#: tracebacks, by main ruling recorded in shared memory
#: ``track4.supervisor-traceback-waiver-2026-12-29`` (2026-12-29T01:19Z).
#: Same literal-policy as KNOWN_STALL_GAPS / KNOWN_CANARY_FALSE_POSITIVES:
#: only these exact observed tracebacks are counted and excluded from drift;
#: every other traceback remains drift.
#: Evidence:
#: - Observed timestamp: 2026-12-29T01:01:55Z (the last timestamped line
#:   before the tracebacks; the blocks themselves are untimestamped
#:   continuations, lines 310872-310989 of runtime/logs/supervisor.log, 10
#:   ``Traceback (most recent call last):`` lines = 5 chained exception pairs
#:   at lines 310872, 310881, 310899, 310908, 310926, 310935, 310953, 310962,
#:   310980 and 310989).
#: - Exception signature (class + message, repeated in every block):
#:   ``agentsctl.checkout_guard.CheckoutDriftError: shared checkout
#:   /home/user/projects/agents is 1 commit(s) behind origin/main
#:   (7a86a19..45d614a). Fix: git merge --ff-only origin/main (or
#:   ./agentsctl update). Set AGENTS_BOOTSTRAP_CHECKOUT_GUARD=0 to start
#:   anyway.``
#: - Attribution: supervisor.bootstrap -> checkout_guard.assert_on_main raised
#:   during the 2026-12-28 20:00-20:10 local checkout-drift outage, when
#:   untracked root artifacts/ blocked checkout_guard.recover() and left the
#:   shared checkout 1 commit behind origin/main. The service is healthy since
#:   2026-12-29T01:10:43Z on build 45d614a and the checkout is at 45d614a;
#:   prevention work is tracked in ops task msg_1798506827926c80f73.
#: - Waiver: exactly these 10 tracebacks (timestamp + signature, capped at
#:   SUPERVISOR_TRACEBACK_WAIVER_MAX) are counted as raw tracebacks, reported
#:   as waived, and excluded from the drift count; any unwaived traceback
#:   still yields drift ``supervisor_traceback:<effective N>``.
SUPERVISOR_TRACEBACK_WAIVER_TS = "2026-12-29T01:01:55Z"
SUPERVISOR_TRACEBACK_WAIVER_EXCEPTION = (
    "agentsctl.checkout_guard.CheckoutDriftError: shared checkout "
    "/home/user/projects/agents is 1 commit(s) behind origin/main "
    "(7a86a19..45d614a). Fix: git merge --ff-only origin/main "
    "(or ./agentsctl update). Set AGENTS_BOOTSTRAP_CHECKOUT_GUARD=0 "
    "to start anyway."
)
SUPERVISOR_TRACEBACK_WAIVER_MAX = 10

EXPANSION_SCHEDULE_ID = "sched_expansion_week_verify"
EXPANSION_CRON = "30 3 31 12 *"
EXPANSION_PROFILE = "track3-expansion-2026-12"
EXPANSION_WINDOW_START = "2026-12-24T03:15:00Z"
EXPANSION_WINDOW_END = "2026-12-31T03:15:00Z"
# Time-bound mode boundary: before this instant the env must be in expansion
# mode (profile line present, EXPECTED_ENV_SHA256); at/after it the env must
# be in post_closeout mode (profile line absent/off, POST_CLOSEOUT_ENV_SHA256).
EXPANSION_VERIFY_AT = "2026-12-31T03:30:00Z"
EXPANSION_AFTER_ROW_PENDING = "**After row: pending**"
EXPANSION_AUDIT_DOC_RELPATHS = (
    ("docs", "rewrite-retirement-audit.md"),
    ("docs", "rewrite-si-loop-readiness-audit.md"),
)

# Lift-day G1-G7 gate evaluation (docs/rewrite-si-reenable-runbook.md:15-21,
# docs/rewrite-track4-lift-decision-packet.md:44-57). G4 and G5 are manual
# unless a green/red verdict is recorded as a shared fact or a report file;
# the defaults below keep the existing evidence pointers visible.
G1_CLOCK_END = "2027-01-01T13:04:05Z"
G6_DEFERRAL_KEY = "rewrite.g6.deferral-2026-12-28"
G4_FACT_PREFIXES = ("rewrite.g4",)
G5_FACT_PREFIXES = ("rewrite.g5",)
#: Gate-day 659-row metrics_v2 coverage waiver recorded as DATA, read at check
#: time (default-off when absent, fail-closed when invalid): shared fact key
#: matching prefix ``rewrite.g2`` (newest matching key last-wins) or runtime
#: JSON ``runtime/usage/track4_lift/g2_waiver.json``.
G2_FACT_PREFIXES = ("rewrite.g2",)
G2_WAIVER_REPORT_RELPATHS = (
    ("runtime", "usage", "track4_lift", "g2_waiver.json"),
)
G2_WAIVER_STAGE = "metrics_v2"
G2_WAIVER_GATE = "G2"
G4_REPORT_RELPATHS = (
    ("runtime", "usage", "track4_lift", "g4.json"),
    ("runtime", "usage", "track4_onweek", "g4.json"),
)
G5_REPORT_RELPATHS = (
    ("runtime", "usage", "track4_lift", "g5.json"),
    ("runtime", "usage", "track4_onweek", "g5.json"),
)
GATE_NAMES = {
    "G1": "five v2 flags plus panel on continuously for 7x24h",
    "G2": "green differential, shadow and canary evidence",
    "G3": "expansion window close-out green",
    "G4": "reviewer parity audit green",
    "G5": "ops retirement re-audit green",
    "G6": "retirement PR merged or explicit deferral decision",
    "G7": "state hygiene and no hidden drift",
}
GATE_OWNERS = {
    "G1": "ops",
    "G2": "ops (verdicts), reviewer (parity)",
    "G3": "ops",
    "G4": "reviewer",
    "G5": "ops",
    "G6": "main with human if asked",
    "G7": "ops",
}
GATE_ORDER = ("G1", "G2", "G3", "G4", "G5", "G6", "G7")
_GATE_GREEN = {"green", "go", "pass", "passed", "ok", "verified", "complete", "completed"}
_GATE_RED = {"red", "no-go", "no_go", "nogo", "fail", "failed", "blocked"}
_FACT_LINE_RE = re.compile(r"^-\s*\[([0-9-]+)\]\s*(.+?)\s+—\s+(.*)$")
_FACT_FROM_RE = re.compile(r"\s+\(from\s+[^)]*\)\s*$")


def _env_sha256_by_mode() -> dict[str, str]:
    """Current expected hash per mode (read globals at call time)."""
    return {
        "expansion": EXPECTED_ENV_SHA256,
        "post_closeout": POST_CLOSEOUT_ENV_SHA256,
        "post_retirement": POST_RETIREMENT_ENV_SHA256,
    }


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


def _read_jsonl(path: Path) -> tuple[list[dict], bool, int]:
    """Read a JSONL log, counting non-blank malformed or non-object lines."""
    if not path.is_file():
        return [], False, 0
    records: list[dict] = []
    malformed_lines = 0
    try:
        with path.open("r", encoding="utf-8") as handle:
            for raw in handle:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    item = json.loads(raw)
                except json.JSONDecodeError:
                    malformed_lines += 1
                    continue
                if isinstance(item, dict):
                    records.append(item)
                else:
                    malformed_lines += 1
    except OSError:
        return [], False, 0
    return records, True, malformed_lines


def _env_profile_set(values: dict[str, str]) -> bool:
    profile = str(values.get(EXPANSION_FLAG, "") or "").strip()
    return profile not in ("", "off", "0", "false", "no", "baseline")


def _env_flag_off(value: object) -> bool:
    return str(value or "").strip().lower() in (
        "",
        "off",
        "0",
        "false",
        "no",
        "baseline",
    )


def _env_flags_retired(values: dict[str, str]) -> bool:
    """True when all five v2 flags are absent/off in copilot.env."""
    return all(_env_flag_off(values.get(name, "")) for name in V2_FLAGS)


def _env_sha_mode(values: dict[str, str]) -> str:
    """Return the observed copilot.env mode.

    Present profile with a value -> ``expansion``; absent/off profile with all
    five v2 flags absent/off -> ``post_retirement``; absent/off profile with
    any v2 flag still set -> ``post_closeout``. The time-bound expected mode
    (``_env_expected_mode``) decides which one is required at ``now``.
    """
    if _env_profile_set(values):
        return "expansion"
    if _env_flags_retired(values):
        return "post_retirement"
    return "post_closeout"


def _env_expected_mode(now: datetime, values: dict[str, str] | None = None) -> str:
    """Time-bound required env mode.

    Before verify time: ``expansion``. At/after it: ``post_retirement`` once
    all five v2 flags are absent/off, else ``post_closeout``.
    """
    verify_at_dt = _parse_ts(EXPANSION_VERIFY_AT)
    if verify_at_dt is not None and now >= verify_at_dt:
        if values is not None and _env_flags_retired(values):
            return "post_retirement"
        return "post_closeout"
    return "expansion"


def _check_env(home: Path, now: datetime, drift: list[str]) -> dict:
    env_path = home / "copilot.env"
    present = env_path.is_file()
    actual_sha = _sha256_file(env_path) if present else ""
    values = _read_env_file(env_path) if present else {}
    sha_mode = _env_sha_mode(values)
    expected_mode = _env_expected_mode(now, values)
    expected_sha = _env_sha256_by_mode()[expected_mode]
    profile = str(values.get(EXPANSION_FLAG, "") or "").strip()
    profile_set = _env_profile_set(values)
    if not present:
        drift.append("copilot_env_missing")
    else:
        if expected_mode in ("post_closeout", "post_retirement") and profile_set:
            drift.append("expansion_profile_still_set")
        elif expected_mode == "expansion" and not profile_set:
            drift.append("expansion_profile_missing_before_closeout")
        if expected_mode == "expansion" and profile_set and profile != EXPANSION_PROFILE:
            drift.append("expansion_profile_value_mismatch")
        if actual_sha != expected_sha:
            drift.append("copilot_env_sha_mismatch")
    flags: dict[str, dict] = {}
    for name, live_start, earliest, stage in FLAG_SPECS:
        mode = str(values.get(name, "") or "").strip()
        on = mode.lower() == "on"
        retired = expected_mode == "post_retirement" and _env_flag_off(mode)
        if present and not on and not retired:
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
            "eligible": (on or retired) and clock_eligible,
            "seconds_to_eligible": max(0, remaining),
        }
    return {
        "path": "copilot.env",
        "present": present,
        "sha256": actual_sha,
        "expected_sha256": expected_sha,
        "expected_sha256_by_mode": _env_sha256_by_mode(),
        "expected_mode": expected_mode,
        "sha_mode": sha_mode,
        "expansion_profile_set": profile_set,
        "sha256_ok": present and actual_sha == expected_sha,
        "flags": flags,
    }


def _row_matches_waiver(row: dict, waiver: dict) -> bool:
    """True only when the row carries the exact observed waived signature."""
    if (
        str(row.get("flag") or "") != waiver["flag"]
        or row.get("matched") is not waiver["matched"]
        or str(row.get("error") or "") != waiver["error"]
    ):
        return False
    if "changed_blocks" in waiver:
        return tuple(sorted(row.get("changed_blocks") or ())) == tuple(
            sorted(waiver["changed_blocks"])
        )
    return list(row.get("differences") or ()) == list(waiver["differences"])


def _check_canary(home: Path, stage: str, now: datetime) -> tuple[dict, list[str]]:
    path = shadow.shadow_log_path(home, stage)
    records, present, malformed_lines = _read_jsonl(path)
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
    waivers = KNOWN_CANARY_FALSE_POSITIVES.get(stage, {})
    waived_flags: list[bool] = []
    waived_rows: list[str] = []
    for row in post:
        stamp = str(row.get("ts") or "")
        waiver = waivers.get(stamp)
        is_waived = waiver is not None and _row_matches_waiver(row, waiver)
        waived_flags.append(is_waived)
        if is_waived:
            waived_rows.append(stamp)
    unwaived = [row for row, waived in zip(post, waived_flags) if not waived]
    matched = sum(1 for row in unwaived if row.get("matched") is True)
    errors = sum(1 for row in unwaived if row.get("error"))
    flag_modes: dict[str, int] = {}
    differences = 0
    for row, waived in zip(post, waived_flags):
        mode = str(row.get("flag") or "missing")
        flag_modes[mode] = flag_modes.get(mode, 0) + 1
        if not waived and row.get("differences"):
            differences += 1
    if not present:
        drift.append(f"canary_missing:{stage}")
    elif not post:
        drift.append(f"canary_no_post_flip_rows:{stage}")
    else:
        if flag_modes != {"on": len(post)}:
            drift.append(f"canary_flag_not_on:{stage}")
        if matched != len(unwaived):
            drift.append(f"canary_unmatched:{stage}")
        if errors:
            drift.append(f"canary_error:{stage}")
        if differences:
            drift.append(f"canary_differences:{stage}")
    if undated:
        drift.append(f"canary_undated:{stage}")
    if malformed_lines:
        drift.append(f"canary_malformed:{stage}")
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
        if not coverage["duplicate_ok"]:
            drift.append(f"canary_duplicate_ts:{stage}")
    report = {
        "stage": stage,
        "log": f"runtime/usage/shadow/{stage}.jsonl",
        "present": present,
        "rows": len(records),
        "post_flip_rows": len(post),
        "post_flip_threshold": threshold,
        "matched": matched,
        "matched_rate": round(matched / len(unwaived), 4) if unwaived else 0.0,
        "waived_rows": sorted(waived_rows),
        "errors": errors,
        "differences": differences,
        "flag_modes": flag_modes,
        "undated_rows": undated,
        "malformed_lines": malformed_lines,
        "first_ts": timestamps[0] if timestamps else "",
        "last_ts": timestamps[-1] if timestamps else "",
        "coverage": coverage,
        "sha256": _sha256_file(path) if present else "",
        "ok": present
        and bool(post)
        and matched == len(unwaived)
        and errors == 0
        and differences == 0
        and undated == 0
        and malformed_lines == 0
        and flag_modes == {"on": len(post)}
        and coverage["ok"],
    }
    return report, drift


def _missed_canary_slots(
    stage: str,
    stamps: list[datetime],
    start_dt: datetime | None,
    window_end: datetime,
    now: datetime,
) -> list[datetime]:
    """Return nominal missed canary slots in sorted order (informational).

    Grid: first quarter-hour slot at/after ``start_dt`` aligned to the stage's
    observed producer phase (metrics_v2 :15/:30/:45/:00 at +25s, panel_static_v2
    at +85s), through the last slot <= ``window_end`` whose +90s tolerance has
    elapsed at ``now``. A slot is present when a distinct in-window row
    timestamp lies within +/-90s of it. Slots inside a KNOWN_STALL_GAPS waived
    (start, end) pair are excluded so pre-waived historical stalls do not
    pollute the list. Never raises for malformed waiver pairs; a pair that
    fails to parse is ignored (its slots stay eligible for reporting).
    """
    if start_dt is None:
        return []
    phase_seconds = CANARY_SLOT_PHASE_OFFSETS_SECONDS.get(stage, 25)
    quarter = start_dt.replace(
        minute=(start_dt.minute // 15) * 15, second=0, microsecond=0
    )
    slot = quarter + timedelta(seconds=phase_seconds)
    if slot < start_dt:
        slot += timedelta(minutes=15)
    waived_pairs: list[tuple[datetime, datetime]] = []
    for start, end in KNOWN_STALL_GAPS.get(stage, ()):
        start_ts = _parse_ts(start)
        end_ts = _parse_ts(end)
        if start_ts is not None and end_ts is not None:
            waived_pairs.append((start_ts, end_ts))
    tolerance = timedelta(seconds=CANARY_SLOT_MATCH_TOLERANCE_SECONDS)
    missed: list[datetime] = []
    index = 0
    total = len(stamps)
    while slot <= window_end and slot + tolerance <= now:
        if not any(start <= slot <= end for start, end in waived_pairs):
            lower = slot - tolerance
            while index < total and stamps[index] < lower:
                index += 1
            if not (index < total and stamps[index] <= slot + tolerance):
                missed.append(slot)
        slot += timedelta(minutes=15)
    return missed


def _canary_coverage(
    stage: str,
    post: list[dict],
    start_dt: datetime | None,
    now: datetime,
) -> dict:
    """Full-week coverage and cadence for the post-flip canary rows.

    Mirrors the parity-audit Step 4 script: >= 660 distinct slot timestamps in
    the fixed seven-day window, first row within 30m of the live start, last
    within 30m of the window end (or of now, before the window ends), and max
    gap <= 30m. Only timestamps inside the coverage window count; a duplicate
    in-window timestamp is reported explicitly (``rows_raw`` vs ``rows``,
    ``duplicate_ts``/``duplicate_rows``/``duplicate_ts_list``) and fails
    closed (``duplicate_ok=false``, ``ok=false``) because a repeated row must
    not mask a missed 15m slot.

    ``projected_rows_at_window_end`` and ``rows_slack`` are informational only:
    they extend the current distinct-slot row count over the remaining 15m
    slots of the fixed window (assuming no further missed slots) and compare
    it with the 660-row full-week threshold. They do not affect ``rows_ok``,
    ``ok`` or the drift tokens.

    ``missed_slots`` (sorted ISO 8601 UTC list) and ``missed_slots_count`` are
    informational and fail-closed: they name every nominal 15m slot on the
    stage's observed producer phase grid (quarter-hour +25s for metrics_v2,
    +85s for panel_static_v2; first slot at/after the window start, up to the
    last slot <= window end whose +90s tolerance has elapsed at ``now``) with
    no in-window row ts within +/-90s. Slots inside a KNOWN_STALL_GAPS waived
    (start, end) pair are excluded so pre-waived historical stalls do not
    pollute the list. They never change ``rows``, ``rows_ok``, ``ok``, the
    waiver validator/applier, drift tokens, lift gates or eligibility.
    """
    end_dt = _parse_ts(CANARY_WINDOW_END_BY_STAGE.get(stage, CANARY_WINDOW_END))
    if end_dt is None:
        end_dt = now
    window_end = min(now, end_dt)
    in_window = sorted(
        ts
        for ts in (_parse_ts(row.get("ts")) for row in post)
        if ts is not None and (start_dt is None or ts >= start_dt) and ts <= window_end
    )
    stamp_counts: dict[datetime, int] = {}
    for ts in in_window:
        stamp_counts[ts] = stamp_counts.get(ts, 0) + 1
    duplicate_stamps = sorted(ts for ts, count in stamp_counts.items() if count > 1)
    stamps = sorted(stamp_counts)
    rows_raw = len(in_window)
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
    total_slots = 0.0
    if start_dt:
        elapsed = (window_end - start_dt).total_seconds()
        elapsed_slots = max(0.0, elapsed) / 900.0
        total_slots = max(0.0, (end_dt - start_dt).total_seconds()) / 900.0
    scaled = int(elapsed_slots * CANARY_COVERAGE_RATIO)
    min_rows = CANARY_MIN_ROWS if elapsed_slots >= CANARY_SLOTS_PER_WEEK else scaled
    remaining_slots = max(0.0, total_slots - elapsed_slots)
    projected_rows = rows + remaining_slots
    missed_slots = _missed_canary_slots(stage, stamps, start_dt, window_end, now)
    return {
        "window_start": _iso(start_dt) if start_dt else "",
        "window_end": _iso(window_end),
        "rows": rows,
        "rows_raw": rows_raw,
        "duplicate_ts": len(duplicate_stamps),
        "duplicate_rows": rows_raw - rows,
        "duplicate_ts_list": [_iso(ts) for ts in duplicate_stamps],
        "duplicate_ok": not duplicate_stamps,
        "min_rows": min_rows,
        "min_rows_full_week": CANARY_MIN_ROWS,
        "rows_ok": rows >= min_rows,
        "waived": False,
        "waiver": {},
        "projected_rows_at_window_end": round(projected_rows, 2),
        "rows_slack": round(projected_rows - CANARY_MIN_ROWS, 2),
        "missed_slots": [_iso(slot) for slot in missed_slots],
        "missed_slots_count": len(missed_slots),
        "max_gap_seconds": max_gap,
        "max_unwaived_gap_seconds": max_unwaived_gap,
        "max_gap_limit_seconds": CANARY_MAX_GAP_SECONDS,
        "waived_gaps": waived,
        "gap_ok": gap_ok,
        "first_ts": _iso(stamps[0]) if stamps else "",
        "first_ok": first_ok,
        "last_ts": _iso(stamps[-1]) if stamps else "",
        "last_ok": last_ok,
        "ok": rows >= min_rows
        and gap_ok
        and first_ok
        and last_ok
        and not duplicate_stamps,
    }


def _validate_coverage_waiver_record(stage: str, record: object) -> dict | None:
    """Validate an exact metrics_v2 gate-day 659-row coverage waiver record.

    Fail-closed: only an exact metrics_v2 record with a ruling, the canonical
    slot/min_rows terms and the post_closeout env mode is accepted; anything
    malformed or recorded for another stage is ignored.
    """
    if stage != G2_WAIVER_STAGE:
        return None
    if not isinstance(record, dict):
        return None
    if str(record.get("stage") or "") != stage:
        return None
    if not str(record.get("ruling") or "").strip():
        return None
    try:
        rows = int(record.get("rows"))
        slots = int(record.get("slots"))
        min_rows = int(record.get("min_rows"))
        min_ratio = float(record.get("min_ratio"))
    except (TypeError, ValueError):
        return None
    if rows != 659 or slots != CANARY_SLOTS_PER_WEEK or min_rows != CANARY_MIN_ROWS:
        return None
    if rows / slots < min_ratio or min_ratio < 0.98:
        return None
    if str(record.get("env_mode") or "") != "post_closeout":
        return None
    if str(record.get("panel_stage") or "") != "panel_static_v2":
        return None
    return record


_COVERAGE_WAIVER_REQUIRED_FIELDS = (
    "stage",
    "ruling",
    "rows",
    "slots",
    "min_rows",
    "min_ratio",
    "env_mode",
    "panel_stage",
)


def _coverage_waiver_record_from_fields(
    stage: str,
    raw_fields: dict[str, object],
    *,
    hedge_text: str = "",
) -> tuple[dict | None, str]:
    """Build and validate a waiver record from fact/JSON fields.

    Returns (record, detail); detail is empty on success and a fail-closed
    reason otherwise (missing/invalid field, wrong stage, hedged wording).
    """
    if stage != G2_WAIVER_STAGE:
        return None, f"stage mismatch: {stage} != {G2_WAIVER_STAGE}"
    normalized: dict[str, str] = {}
    for name in _COVERAGE_WAIVER_REQUIRED_FIELDS:
        value = raw_fields.get(name)
        if value is None:
            return None, f"missing field {name}"
        if isinstance(value, (dict, list, tuple, bool)):
            return None, f"invalid field {name}"
        text = str(value).strip()
        if not text:
            return None, f"empty field {name}"
        normalized[name] = text
    if normalized["stage"] != stage:
        return None, (
            f"stage mismatch: stage={normalized['stage']} != {stage}"
        )
    hedge_candidates = [hedge_text] if hedge_text else []
    hedge_candidates.extend(
        str(value)
        for key, value in raw_fields.items()
        if key in normalized or key in _VERDICT_FIELD_NAMES
    )
    for text in hedge_candidates:
        if "?" in text or _VERDICT_UNCERTAIN_RE.search(text):
            return None, "hedged wording"
    record = dict(normalized)
    if _validate_coverage_waiver_record(stage, record) is None:
        return None, "invalid waiver terms"
    return record, ""


def _data_coverage_waiver(
    stage: str, home: Path | None, now: datetime | None
) -> tuple[dict | None, str, str]:
    """Read a data-recorded coverage waiver: (record, pointer, reason).

    Shared facts matching prefix ``rewrite.g2`` are checked newest matching
    key first (last-wins; the newest matching key decides, even when it fails
    closed). A present runtime JSON ``runtime/usage/track4_lift/g2_waiver.json``
    is the fallback. Absent returns (None, "", ""); an invalid record returns
    a pointer + rejection reason for the G2 evidence note.
    """
    if stage != G2_WAIVER_STAGE or home is None:
        return None, "", ""
    home = Path(home)
    now_dt = _as_utc(now)
    _facts_path, facts = _shared_fact_records(home)
    candidate_key = None
    for key in reversed(list(facts)):
        if any(_key_matches_prefix(key, prefix) for prefix in G2_FACT_PREFIXES):
            candidate_key = key
            break
    if candidate_key is not None:
        line_date, value = facts[candidate_key]
        pointer_base = f"shared/memory/facts.md:{candidate_key}"
        fields = _fact_fields(value)
        conflicts = _fact_field_conflicts(value)
        if conflicts:
            gate_conflict = conflicts.get("gate")
            if gate_conflict is not None:
                return (
                    None,
                    f"{pointer_base} (gate mismatch: duplicate gate="
                    f"{'/'.join(gate_conflict)} != {G2_WAIVER_GATE})",
                    "gate_mismatch",
                )
            return (
                None,
                f"{pointer_base} (conflicting duplicate fields: "
                f"{_fact_conflict_summary(conflicts)})",
                "fact_field_conflict",
            )
        declared_gate = fields.get("gate", "").strip().upper()
        if declared_gate and declared_gate != G2_WAIVER_GATE:
            return (
                None,
                f"{pointer_base} (gate mismatch: gate={declared_gate} != "
                f"{G2_WAIVER_GATE})",
                "gate_mismatch",
            )
        record_date = _fact_record_date(line_date, fields)
        freshness = _record_freshness_status(record_date, now_dt)
        if freshness != "ok":
            if freshness == "future":
                return (
                    None,
                    f"{pointer_base} (future record: date="
                    f"{record_date or 'missing'} > {_iso(now_dt)})",
                    "record_future",
                )
            return (
                None,
                f"{pointer_base} (stale record: date="
                f"{record_date or 'missing'} < {G1_CLOCK_END})",
                "stale_record",
            )
        record, detail = _coverage_waiver_record_from_fields(
            stage, fields, hedge_text=value
        )
        if record is not None:
            return record, pointer_base, ""
        return None, f"{pointer_base} (invalid waiver record: {detail})", "invalid_record"
    for relpath in G2_WAIVER_REPORT_RELPATHS:
        path = home.joinpath(*relpath)
        if not path.is_file():
            continue
        doc_pointer = Path(*relpath).as_posix()
        data, conflicts = _report_json(path)
        if conflicts:
            gate_conflict = conflicts.get("gate")
            if gate_conflict is not None:
                gate_values = "/".join(
                    json.dumps(value, sort_keys=True) for value in gate_conflict
                )
                return (
                    None,
                    f"{doc_pointer} (gate mismatch: duplicate gate="
                    f"{gate_values} != {G2_WAIVER_GATE})",
                    "gate_mismatch",
                )
            return (
                None,
                f"{doc_pointer} (conflicting duplicate fields: "
                f"{_report_conflict_summary(conflicts)})",
                "report_field_conflict",
            )
        if data is None:
            return (
                None,
                f"{doc_pointer} (invalid waiver record: malformed JSON object)",
                "invalid_record",
            )
        declared_gate = str(data.get("gate") or "").strip().upper()
        if declared_gate and declared_gate != G2_WAIVER_GATE:
            return (
                None,
                f"{doc_pointer} (gate mismatch: gate={declared_gate} != "
                f"{G2_WAIVER_GATE})",
                "gate_mismatch",
            )
        record_date = str(data.get("date") or "").strip()
        source = "date"
        if not record_date:
            try:
                mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
            except OSError:
                record_date = ""
                source = "mtime"
            else:
                record_date = _iso(mtime)
                source = "mtime"
        freshness = _record_freshness_status(record_date, now_dt)
        if freshness != "ok":
            if freshness == "future":
                return (
                    None,
                    f"{doc_pointer} (future record: {source}="
                    f"{record_date or 'missing'} > {_iso(now_dt)})",
                    "record_future",
                )
            return (
                None,
                f"{doc_pointer} (stale record: {source}="
                f"{record_date or 'missing'} < {G1_CLOCK_END})",
                "stale_record",
            )
        raw_fields: dict[str, object] = {
            str(key).strip().lower(): value for key, value in data.items()
        }
        record, detail = _coverage_waiver_record_from_fields(
            stage, raw_fields
        )
        if record is not None:
            return record, doc_pointer, ""
        return None, f"{doc_pointer} (invalid waiver record: {detail})", "invalid_record"
    return None, "", ""


def _coverage_waiver_lookup(
    stage: str,
    *,
    home: Path | None = None,
    now: datetime | None = None,
) -> tuple[dict | None, str, str]:
    """Return (record, rejection pointer, reason) for a stage's waiver."""
    if stage in KNOWN_COVERAGE_WAIVERS:
        record = KNOWN_COVERAGE_WAIVERS.get(stage)
        return _validate_coverage_waiver_record(stage, record), "", ""
    if stage != G2_WAIVER_STAGE:
        return None, "", ""
    return _data_coverage_waiver(stage, home, now)


def _coverage_waiver_record(
    stage: str,
    *,
    home: Path | None = None,
    now: datetime | None = None,
) -> dict | None:
    """Return the validated recorded coverage waiver for ``stage`` or None."""
    record, _pointer, _reason = _coverage_waiver_lookup(
        stage, home=home, now=now
    )
    return record


def _apply_coverage_waiver(
    stage: str,
    canary: dict,
    stage_drift: list[str],
    *,
    env: dict,
    canaries: dict[str, dict],
    home: Path | None = None,
    now: datetime | None = None,
) -> dict | None:
    """Apply the recorded 659-row coverage waiver fail-closed.

    Mutates ``canary``/``stage_drift`` only when every ruling condition holds;
    returns the waiver evidence dict when applied, else None (behaviour
    unchanged). A present but rejected data record leaves a keys-only
    rejection note in coverage for the G2 evidence.
    """
    record, rejected_pointer, rejected_reason = _coverage_waiver_lookup(
        stage, home=home, now=now
    )
    if not isinstance(canary, dict):
        return None
    coverage = canary.get("coverage")
    if not isinstance(coverage, dict):
        return None
    if record is None:
        if rejected_pointer:
            coverage["waiver_rejected"] = {
                "reason": rejected_reason or "invalid_record",
                "evidence": rejected_pointer,
            }
        return None
    token = f"canary_coverage_low:{stage}"
    if token not in stage_drift or [item for item in stage_drift if item != token]:
        return None
    if canary.get("present") is not True or not canary.get("post_flip_rows"):
        return None
    if coverage.get("min_rows") != CANARY_MIN_ROWS:
        return None
    if coverage.get("min_rows_full_week") != CANARY_MIN_ROWS:
        return None
    rows = int(coverage.get("rows", 0))
    if rows != int(record["rows"]):
        return None
    slots = int(record["slots"])
    ratio = rows / slots
    if ratio < float(record["min_ratio"]):
        return None
    if not (
        coverage.get("gap_ok") is True
        and coverage.get("first_ok") is True
        and coverage.get("last_ok") is True
    ):
        return None
    post_rows = int(canary.get("post_flip_rows", 0))
    waived_rows = len(canary.get("waived_rows") or [])
    if canary.get("errors") != 0 or canary.get("differences") != 0:
        return None
    if canary.get("undated_rows") != 0:
        return None
    if canary.get("matched") != post_rows - waived_rows:
        return None
    if canary.get("flag_modes") != {"on": post_rows}:
        return None
    panel = canaries.get(str(record.get("panel_stage") or "")) or {}
    if panel.get("ok") is not True:
        return None
    env_mode = str(record.get("env_mode") or "")
    if str(env.get("sha_mode") or "") != env_mode:
        return None
    if str(env.get("expected_mode") or "") != env_mode:
        return None
    if env.get("sha256_ok") is not True:
        return None
    flags = env.get("flags") or {}
    if set(flags) != set(V2_FLAGS):
        return None
    if not all(
        info.get("on") is True and str(info.get("mode") or "").strip().lower() == "on"
        for info in flags.values()
    ):
        return None
    waiver = {
        "stage": stage,
        "rows": rows,
        "min_rows": CANARY_MIN_ROWS,
        "slots": slots,
        "ratio": round(ratio, 4),
        "ruling": record["ruling"],
        "env_mode": env_mode,
        "panel_stage": record.get("panel_stage", "panel_static_v2"),
    }
    coverage["waived"] = True
    coverage["waiver"] = waiver
    coverage["rows_ok"] = True
    coverage["ok"] = True
    canary["ok"] = True
    stage_drift.remove(token)
    return waiver


def _check_shadow_static(home: Path, stage: str) -> tuple[dict, list[str]]:
    path = shadow.shadow_log_path(home, stage)
    records, present, malformed_lines = _read_jsonl(path)
    threshold = LIVE_START_BY_STAGE[stage]
    threshold_dt = _parse_ts(threshold)
    drift: list[str] = []
    pre = 0
    after = 0
    matched = 0
    unmatched = 0
    errors = 0
    undated = 0
    timestamps: list[str] = []
    for row in records:
        ts = _parse_ts(row.get("ts"))
        if ts is None:
            undated += 1
        else:
            timestamps.append(str(row.get("ts") or ""))
            if threshold_dt is not None and ts > threshold_dt:
                after += 1
            else:
                pre += 1
        if row.get("matched") is True:
            matched += 1
        elif row.get("matched") is False:
            unmatched += 1
        if row.get("error"):
            errors += 1
    timestamps.sort()
    if not present:
        drift.append(f"shadow_missing:{stage}")
    else:
        if after:
            drift.append(f"shadow_not_static:{stage}")
        if pre == 0:
            drift.append(f"shadow_no_pre_flip_rows:{stage}")
        if matched == 0:
            drift.append(f"shadow_no_matched_rows:{stage}")
        if errors:
            drift.append(f"shadow_error:{stage}")
        if undated:
            drift.append(f"shadow_undated:{stage}")
        if malformed_lines:
            drift.append(f"shadow_malformed:{stage}")
    evidence_ok = (
        present
        and after == 0
        and pre > 0
        and matched > 0
        and errors == 0
        and undated == 0
        and malformed_lines == 0
    )
    report = {
        "stage": stage,
        "log": f"runtime/usage/shadow/{stage}.jsonl",
        "present": present,
        "rows": len(records),
        "last_ts": timestamps[-1] if timestamps else "",
        "pre_flip_rows": pre,
        "after_flip_rows": after,
        "matched_rows": matched,
        "unmatched_rows": unmatched,
        "error_rows": errors,
        "undated_rows": undated,
        "malformed_lines": malformed_lines,
        "static_after": threshold,
        "sha256": _sha256_file(path) if present else "",
        "static": present and after == 0,
        "evidence_ok": evidence_ok,
    }
    return report, drift


def _check_router_fallback(home: Path, drift: list[str]) -> dict:
    """Step 5 fallback signal: no post-flip or undated router_fallback rows."""
    path = shadow.shadow_log_path(home, shadow.STAGE_ROUTER_FALLBACK)
    records, present, malformed_lines = _read_jsonl(path)
    threshold_dt = _parse_ts(STEP5_WINDOW_START)
    since_flip = 0
    undated = 0
    timestamps: list[str] = []
    for row in records:
        ts = _parse_ts(row.get("ts"))
        if ts is None:
            undated += 1
            continue
        if threshold_dt is not None and ts >= threshold_dt:
            since_flip += 1
            timestamps.append(str(row.get("ts") or ""))
    timestamps.sort()
    if since_flip:
        drift.append(f"router_fallback:{since_flip}")
    if undated:
        drift.append("router_fallback_undated")
    if present and malformed_lines:
        drift.append("router_fallback_malformed")
    return {
        "stage": shadow.STAGE_ROUTER_FALLBACK,
        "log": "/".join(ROUTER_FALLBACK_RELPATH),
        "present": present,
        "rows": len(records),
        "rows_since_flip": since_flip,
        "undated_rows": undated,
        "malformed_lines": malformed_lines,
        "window_start": STEP5_WINDOW_START,
        "last_ts": timestamps[-1] if timestamps else "",
        "sha256": _sha256_file(path) if present else "",
        "ok": since_flip == 0 and undated == 0 and malformed_lines == 0,
    }


def _check_restart_records(home: Path, now: datetime, drift: list[str]) -> dict:
    """Verify the live restart records prove the switch stayed in place."""
    report: dict[str, dict] = {}
    for key, relpath, live_start in RESTART_RECORD_SPECS:
        path = home.joinpath(*relpath)
        present = path.is_file()
        row: dict = {
            "path": "/".join(relpath),
            "present": present,
            "pid": None,
            "build": "",
            "started_at": "",
            "live_start": live_start,
            "ok": False,
        }
        if not present:
            drift.append(f"restart_{key}_missing")
            report[key] = row
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            raw = None
        if not isinstance(raw, dict):
            drift.append(f"restart_{key}_invalid")
            report[key] = row
            continue
        if "release" in raw:
            release = raw.get("release")
            row["release"] = release if isinstance(release, str) else ""
        pid = raw.get("pid")
        if isinstance(pid, int) and not isinstance(pid, bool):
            row["pid"] = pid
        build = raw.get("build")
        build_ok = isinstance(build, str) and bool(build.strip())
        if build_ok:
            row["build"] = build.strip()
        else:
            drift.append(f"restart_{key}_invalid")
        started_raw = raw.get("started_at")
        started_at = started_raw if isinstance(started_raw, str) else ""
        row["started_at"] = started_at
        started_dt = _parse_ts(started_raw)
        live_dt = _parse_ts(live_start)
        if started_dt is None:
            drift.append(f"restart_{key}_stale:missing")
        elif live_dt is not None and started_dt < live_dt:
            drift.append(f"restart_{key}_stale:{started_at}")
        elif started_dt > now:
            drift.append(f"restart_{key}_future:{started_at}")
        row["ok"] = bool(
            build_ok
            and started_dt is not None
            and live_dt is not None
            and started_dt >= live_dt
            and started_dt <= now
        )
        report[key] = row
    return report


def _check_supervisor_log(home: Path, now: datetime, drift: list[str]) -> dict:
    """Step 5 traceback scan: stream supervisor.log line by line, keys only.

    Mirrors the parity-audit Step 5 script's window logic: once a timestamped
    line enters the window, every ``Traceback`` line counts (including
    untimestamped continuation lines). Never reads the whole file at once and
    never copies raw log lines into the report. Also requires at least one
    post-flip timestamped line and a last timestamp no older than
    ``SUPERVISOR_LOG_MAX_STALE_SECONDS`` before ``now``.
    """
    path = home.joinpath(*SUPERVISOR_LOG_RELPATH)
    present = path.is_file()
    lines = 0
    byte_count = 0
    tracebacks = 0
    waived = 0
    first_ts = ""
    last_ts = ""
    sha256 = ""
    in_window = False
    current_stamp = ""
    pending_open = False
    pending_stamp = ""
    if present:
        digest = hashlib.sha256()
        try:
            with path.open("rb") as handle:
                for raw in handle:
                    digest.update(raw)
                    byte_count += len(raw)
                    lines += 1
                    text = raw.decode("utf-8", errors="replace")
                    match = _SUPERVISOR_TS_RE.match(text)
                    if match:
                        current_stamp = match.group(1)
                        pending_open = False
                        if current_stamp >= STEP5_WINDOW_START:
                            in_window = True
                            stamp = current_stamp
                            if not first_ts:
                                first_ts = stamp
                            last_ts = stamp
                    if in_window and "Traceback" in text:
                        tracebacks += 1
                        pending_open = True
                        pending_stamp = current_stamp
                        continue
                    if pending_open and SUPERVISOR_TRACEBACK_WAIVER_EXCEPTION in text:
                        if (
                            pending_stamp == SUPERVISOR_TRACEBACK_WAIVER_TS
                            and waived < SUPERVISOR_TRACEBACK_WAIVER_MAX
                        ):
                            waived += 1
                        pending_open = False
            sha256 = digest.hexdigest()
        except OSError:
            present = False
            lines = 0
            byte_count = 0
            tracebacks = 0
            waived = 0
            first_ts = ""
            last_ts = ""
            sha256 = ""
            in_window = False
    effective = tracebacks - waived
    last_dt = _parse_ts(last_ts)
    max_stale = timedelta(seconds=SUPERVISOR_LOG_MAX_STALE_SECONDS)
    window_ok = bool(in_window)
    fresh_ok = bool(present and last_dt is not None and last_dt >= now - max_stale)
    if not present:
        drift.append("supervisor_log_missing")
    else:
        if effective:
            drift.append(f"supervisor_traceback:{effective}")
        if not window_ok:
            drift.append("supervisor_log_no_window_rows")
        if last_dt is None:
            drift.append("supervisor_log_stale:missing")
        elif last_dt < now - max_stale:
            drift.append(f"supervisor_log_stale:{last_ts}")
        first_dt = _parse_ts(first_ts)
        live_dt = _parse_ts(SUPERVISOR_LIVE_START)
        if (
            first_dt is not None
            and live_dt is not None
            and first_dt
            > live_dt + timedelta(seconds=CANARY_EDGE_TOLERANCE_SECONDS)
        ):
            drift.append(f"supervisor_log_late_start:{first_ts}")
    return {
        "log": "/".join(SUPERVISOR_LOG_RELPATH),
        "present": present,
        "bytes_scanned": byte_count,
        "lines_scanned": lines,
        "window_start": STEP5_WINDOW_START,
        "live_start": SUPERVISOR_LIVE_START,
        "max_stale_seconds": SUPERVISOR_LOG_MAX_STALE_SECONDS,
        "in_window": in_window,
        "window_ok": window_ok,
        "fresh_ok": fresh_ok,
        "tracebacks_since_flip": tracebacks,
        "tracebacks_waived": waived,
        "tracebacks_effective": effective,
        "first_ts": first_ts,
        "last_ts": last_ts,
        "sha256": sha256,
        "ok": bool(present and effective == 0 and window_ok and fresh_ok),
    }


_EXPANSION_AFTER_ROW_RE = re.compile(r"\bafter\s+row\b", re.IGNORECASE)
_EXPANSION_PENDING_WORD_RE = re.compile(r"\bpending\b", re.IGNORECASE)
_EXPANSION_AFTER_ROW_NEGATED_RE = re.compile(
    r"\b(?:not|never|no|none|without|unmet|unrecorded|missing|absent|awaiting|"
    r"unavailable)\b|n['’]t\b|\byet\s+to\s+be\b",
    re.IGNORECASE,
)
_EXPANSION_AFTER_ROW_UNCERTAIN_RE = re.compile(
    r"\b(?:may|might|would|could|should|shall|will|can|if|whether|unknown|"
    r"unsure|uncertain|unclear|unless|tentative|tentatively|planned|plan|"
    r"prospective|prospectively|future|conditional|conditionally|upcoming|"
    r"expected|expect|proposed|proposal|likely|possibly|probably|subject\s+to|provisional|provisionally|"
    r"preliminary|preliminarily|draft|interim|unofficial|unconfirmed|disputed|hedged|so\s+far|for\s+now|with\s+caveats?|to\s+be|going\s+to|"
    r"estimat(?:e|es|ed|ing)|rough(?:ly)?|approx(?:imate|imately)?|"
    r"seems?|seemingly|appears?|apparently|reportedly|reported|reports?|"
    r"supposed(?:ly)?|suppose|in\s+theory|believed|believe|believes|"
    r"we\s+think|think|thought\s+to\s+be|under\s+review|tbd|tba|"
    r"assum(?:e|es|ed|ing|ption|ptions)|presumabl[ey]|presumed|"
    r"unverified|unvetted|allegedly|alleged|purportedly|purported|maybe|"
    r"ballpark|indicative|indicatively)\b|n['’]t\b",
    re.IGNORECASE,
)
_EXPANSION_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+|\n+")


def _expansion_after_row_recorded(text: str) -> bool:
    """True when a non-pending, non-negated, non-modal, non-provisional 'After row' sentence records the numbers."""
    for segment in _EXPANSION_SENTENCE_SPLIT_RE.split(text):
        if not _EXPANSION_AFTER_ROW_RE.search(segment):
            continue
        if "?" in segment:
            continue
        if _EXPANSION_PENDING_WORD_RE.search(segment):
            continue
        if _EXPANSION_AFTER_ROW_NEGATED_RE.search(segment):
            continue
        if _EXPANSION_AFTER_ROW_UNCERTAIN_RE.search(segment):
            continue
        lowered = segment.lower()
        if "baseline" in lowered and "expansion" in lowered and re.search(r"\d", segment):
            return True
    return False


def _expansion_audit_refresh_status(
    refresh: str, now: datetime, verify_at_dt: datetime
) -> str:
    """Return ok|stale|future for one audit refresh marker at close-out."""
    if not refresh:
        return "stale"
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", refresh):
        try:
            day = datetime.strptime(refresh, "%Y-%m-%d").date()
        except ValueError:
            return "stale"
        if day > now.date():
            return "future"
        if day < verify_at_dt.date():
            return "stale"
        return "ok"
    parsed = _parse_ts(refresh)
    if parsed is None:
        return "stale"
    if parsed > now:
        return "future"
    if parsed < verify_at_dt:
        return "stale"
    return "ok"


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

    window_start_dt = _parse_ts(EXPANSION_WINDOW_START)
    window_end_dt = _parse_ts(EXPANSION_WINDOW_END)
    ledger_path = (
        home / "runtime" / "usage" / "shadow" / expansion_profile.SHADOW_FILENAME
    )
    ledger_rows, ledger_present, ledger_malformed = _read_jsonl(ledger_path)
    if ledger_present and ledger_malformed:
        drift.append("expansion_ledger_malformed")
    runs_total = 0
    runs_in_window = 0
    baseline_runs = 0
    baseline_runs_in_window = 0
    for record in ledger_rows:
        profile = str(record.get("profile") or "").strip().lower()
        if profile not in (expansion_profile.PROFILE_NAME, expansion_profile.BASELINE):
            continue
        stamp = _parse_ts(record.get("ts"))
        in_window = bool(
            stamp
            and window_start_dt
            and window_end_dt
            and window_start_dt <= stamp <= window_end_dt
        )
        if profile == expansion_profile.PROFILE_NAME:
            runs_total += 1
            if in_window:
                runs_in_window += 1
        else:
            baseline_runs += 1
            if in_window:
                baseline_runs_in_window += 1

    after_row_pending: bool | None = None
    after_row_recorded = False
    docs_present = bool(docs_path is not None and docs_path.is_file())
    contract_text = ""
    if docs_present:
        try:
            contract_text = docs_path.read_text(encoding="utf-8")
        except OSError:
            docs_present = False
    if docs_present:
        after_row_pending = EXPANSION_AFTER_ROW_PENDING in contract_text
        after_row_recorded = _expansion_after_row_recorded(contract_text)
    after_row_ok = bool(docs_present and after_row_recorded and after_row_pending is False)

    verify_at_dt = _parse_ts(EXPANSION_VERIFY_AT)
    at_or_after_verify = bool(verify_at_dt and now >= verify_at_dt)
    audits: dict[str, dict] = {}
    audits_refreshed = True
    for relpath in EXPANSION_AUDIT_DOC_RELPATHS:
        doc_id = "/".join(relpath)
        path = home.joinpath(*relpath)
        present = False
        refresh_date = ""
        audit_ok = False
        text = ""
        if path.is_file():
            try:
                text = path.read_text(encoding="utf-8")
                present = True
            except OSError:
                present = False
        if present:
            refresh_date = _latest_audit_refresh_date(text)
            if at_or_after_verify and verify_at_dt:
                audit_status = _expansion_audit_refresh_status(
                    refresh_date, now, verify_at_dt
                )
                audit_ok = audit_status == "ok"
                if audit_status == "future":
                    drift.append(f"expansion_audit_future:{doc_id}:{refresh_date}")
                elif audit_status == "stale":
                    drift.append(
                        f"expansion_audit_stale:{doc_id}:{refresh_date or 'missing'}"
                    )
        elif at_or_after_verify:
            drift.append(f"expansion_audit_refresh_missing:{doc_id}")
        audits[doc_id] = {
            "path": doc_id,
            "present": present,
            "refresh_date": refresh_date,
            "ok": audit_ok,
        }
        if not (present and audit_ok):
            audits_refreshed = False

    closeout_evidence_ok = False
    if window_end_dt and now < window_end_dt:
        status = "pending"
    elif verify_at_dt and now < verify_at_dt:
        status = "awaiting_verify"
    else:
        after_row_token = ""
        if at_or_after_verify:
            if after_row_pending:
                after_row_token = "expansion_after_row_pending"
            elif not after_row_recorded:
                after_row_token = "expansion_after_row_missing"
        closeout_evidence_ok = bool(
            at_or_after_verify and docs_present and after_row_ok and audits_refreshed
        )
        status = "verified" if closeout_evidence_ok else "missing"
        if not closeout_evidence_ok:
            drift.append("expansion_closeout_missing")
        if after_row_token:
            drift.append(after_row_token)
    return {
        "schedule_id": EXPANSION_SCHEDULE_ID,
        "schedule_present": schedule_present,
        "schedule_ok": schedule_ok,
        "cron": EXPANSION_CRON,
        "window_start": EXPANSION_WINDOW_START,
        "window_end": EXPANSION_WINDOW_END,
        "verify_at": EXPANSION_VERIFY_AT,
        "window_present": window_present,
        "window_ok": window_ok,
        "profile": window_profile,
        "until": window_until,
        "runs": runs_in_window,
        "runs_in_window": runs_in_window,
        "runs_total": runs_total,
        "malformed_lines": ledger_malformed,
        "baseline_runs": baseline_runs,
        "baseline_runs_in_window": baseline_runs_in_window,
        "after_row_pending": after_row_pending,
        "after_row_recorded": after_row_recorded,
        "after_row_ok": after_row_ok,
        "audits_refreshed": audits_refreshed,
        "audits": audits,
        "closeout_evidence_ok": closeout_evidence_ok,
        "status": status,
        "satisfied": status == "verified",
    }


def _shared_fact_records(home: Path) -> tuple[Path, dict[str, tuple[str, str]]]:
    """Read shared facts as key -> (fact line date, value), newest append wins."""
    path = home / "shared" / "memory" / "facts.md"
    records: dict[str, tuple[str, str]] = {}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return path, records
    for line in text.splitlines():
        match = _FACT_LINE_RE.match(line.strip())
        if not match:
            continue
        line_date = match.group(1).strip()
        key = match.group(2).strip()
        value = _FACT_FROM_RE.sub("", match.group(3)).strip()
        records.pop(key, None)
        records[key] = (line_date, value)
    return path, records


def _shared_facts(home: Path) -> tuple[Path, dict[str, str]]:
    """Read the shared facts markdown mirror (read-only, append order, last-wins per key)."""
    path, records = _shared_fact_records(home)
    return path, {key: value for key, (_date, value) in records.items()}


def _fact_field_pairs(value: str) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for part in (value or "").split(";"):
        if "=" not in part:
            continue
        name, raw = part.split("=", 1)
        pairs.append((name.strip().lower(), raw.strip().strip("`\"'")))
    return pairs


def _fact_fields(value: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    for name, val in _fact_field_pairs(value):
        fields[name] = val
    return fields


def _fact_field_conflicts(value: str) -> dict[str, list[str]]:
    """Field name -> distinct values when a repeated field name disagrees."""
    seen: dict[str, list[str]] = {}
    for name, val in _fact_field_pairs(value):
        values = seen.setdefault(name, [])
        if val not in values:
            values.append(val)
    return {name: values for name, values in seen.items() if len(values) > 1}


def _fact_conflict_summary(conflicts: dict[str, list[str]]) -> str:
    return ", ".join(
        f"{name}={'|'.join(values)}" for name, values in sorted(conflicts.items())
    )


_VERDICT_FIELD_NAMES = ("status", "verdict", "result", "decision")
_VERDICT_UNCERTAIN_RE = re.compile(
    r"\b(?:pending|awaiting|unless|if|whether|only\s+if|may|might|would|could|"
    r"should|shall|will|can|tentative|tentatively|prospective|prospectively|"
    r"provisional|provisionally|preliminary|preliminarily|draft|interim|"
    r"unofficial|unofficially|so\s+far|for\s+now|subject\s+to|disputed|"
    r"with\s+caveats?|in\s+spirit|partial|partially|once|when|after|"
    r"conditional|conditionally|unknown|unsure|uncertain|unclear|planned|plan|"
    r"expected|expect|proposed|proposal|likely|possibly|probably|future|"
    r"to\s+be|going\s+to|yet|not|never|no|none|without|unmet|unconfirmed|"
    r"unverified)\b|n['’]t\b|\b(?:on|from|by|as\s+of|starting|effective)\s+"
    r"\d{4}-\d{2}-\d{2}\b",
    re.IGNORECASE,
)


def _verdict_word(fields: dict[str, str], value: str) -> str | None:
    text = value or ""
    directions: set[str] = set()
    populated = False
    for name in _VERDICT_FIELD_NAMES:
        word = fields.get(name, "").strip()
        if not word:
            continue
        populated = True
        lowered = word.lower()
        if lowered not in _GATE_GREEN and lowered not in _GATE_RED:
            return None
        tail = ""
        matches = list(re.finditer(rf"(?i)(?:^|;)\s*{re.escape(name)}\s*=\s*", text))
        if matches:
            tail = text[matches[-1].end():].strip().lstrip("`\"'")
            if tail.lower().startswith(lowered):
                tail = tail[len(lowered):]
        if _VERDICT_UNCERTAIN_RE.search(tail) or "?" in tail:
            return None
        directions.add("go" if lowered in _GATE_GREEN else "no_go")
    if populated:
        if len(directions) != 1:
            return None
        return next(iter(directions))
    parts = re.split(r"[;\s,]", text.strip().lower(), maxsplit=1)
    head = parts[0]
    tail = parts[1] if len(parts) > 1 else ""
    if _VERDICT_UNCERTAIN_RE.search(tail) or "?" in tail:
        return None
    if head in _GATE_GREEN:
        return "go"
    if head in _GATE_RED:
        return "no_go"
    return None


def _date_prefix(value: object) -> str:
    """Return a validated YYYY-MM-DD prefix from a date/timestamp value."""
    text = str(value or "").strip()
    match = re.match(r"^(\d{4}-\d{2}-\d{2})", text)
    if not match:
        return ""
    day = match.group(1)
    try:
        datetime.strptime(day, "%Y-%m-%d")
    except ValueError:
        return ""
    return day


def _fact_record_date(line_date: str, fields: dict[str, str]) -> str:
    """Fact date precedence: the fact line [YYYY-MM-DD] wins; value date= is fallback."""
    return _date_prefix(line_date) or _date_prefix(fields.get("date", ""))


def _record_freshness_status(value: object, now: datetime) -> str:
    """Return ok|stale|future for a G4/G5 record date at ``now``.

    A record must be at/after the G1 clock (date-only compared by day against
    2027-01-01, timestamps against 2027-01-01T13:04:05Z) and must not be dated
    after ``now``: date-only records are future when day > now.date();
    timestamps/mtime are future when parsed > now.
    """
    clock = _parse_ts(G1_CLOCK_END)
    text = str(value or "").strip()
    if clock is None or not text:
        return "stale"
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        day = _date_prefix(text)
        if not day:
            return "stale"
        if datetime.strptime(day, "%Y-%m-%d").date() > now.date():
            return "future"
        if day < clock.date().isoformat():
            return "stale"
        return "ok"
    parsed = _parse_ts(text)
    if parsed is None:
        return "stale"
    if parsed > now:
        return "future"
    if parsed < clock:
        return "stale"
    return "ok"


def _report_json(path: Path) -> tuple[dict | None, dict[str, list[object]]]:
    """Parse a report JSON object and collect conflicting duplicate top-level keys."""
    calls: list[list[tuple[str, object]]] = []

    def hook(items: list[tuple[str, object]]) -> dict:
        calls.append(items)
        return dict(items)

    try:
        data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=hook)
    except (OSError, json.JSONDecodeError):
        return None, {}
    if not isinstance(data, dict):
        return None, {}
    seen: dict[str, list[object]] = {}
    for key, value in calls[-1]:
        values = seen.setdefault(key, [])
        if not any(
            type(existing) is type(value) and existing == value for existing in values
        ):
            values.append(value)
    conflicts = {key: values for key, values in seen.items() if len(values) > 1}
    return data, conflicts


def _report_conflict_summary(conflicts: dict[str, list[object]]) -> str:
    return ", ".join(
        f"{name}={'|'.join(json.dumps(value, sort_keys=True) for value in values)}"
        for name, values in sorted(conflicts.items())
    )


def _report_file_record(path: Path) -> tuple[str | None, str, str, str]:
    """Return (verdict, record date, source, declared gate) from a report file."""
    data, conflicts = _report_json(path)
    if data is None or conflicts:
        return None, "", "", ""
    return _report_record_from_data(path, data)


def _report_record_from_data(
    path: Path, data: dict
) -> tuple[str | None, str, str, str]:
    """Return the record tuple from already-parsed report JSON."""
    text = "; ".join(
        f"{key}={value}" for key, value in data.items() if isinstance(value, str)
    )
    verdict = _verdict_word(_fact_fields(text), text)
    explicit_verdict = any(
        isinstance(data.get(name), str) and data.get(name, "").strip()
        for name in _VERDICT_FIELD_NAMES
    )
    if verdict is None and explicit_verdict:
        return None, "", "", ""
    signals: list[str] = []
    if verdict is not None:
        signals.append(verdict)
    for name in ("green", "ok"):
        value = data.get(name)
        if isinstance(value, bool):
            signals.append("go" if value else "no_go")
    if not signals or len(set(signals)) > 1:
        return None, "", "", ""
    verdict = signals[0]
    declared_gate = str(data.get("gate") or "").strip().upper()
    record_date = str(data.get("date") or "").strip()
    if record_date:
        return verdict, record_date, "date", declared_gate
    try:
        mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
    except OSError:
        return verdict, "", "mtime", declared_gate
    return verdict, _iso(mtime), "mtime", declared_gate


def _report_file_verdict(path: Path) -> str | None:
    verdict, _record_date, _source, _gate = _report_file_record(path)
    return verdict


def _key_matches_prefix(key: str, prefix: str) -> bool:
    low = key.lower()
    prefix = prefix.lower()
    return low == prefix or low.startswith(prefix + ".") or low.startswith(prefix + "-") or low.startswith(prefix + "_")


_WEEK_ON_RE = re.compile(r"\bweek[- `]*on\b", re.IGNORECASE)
_NEGATED_GAP_RE = re.compile(
    r"\b(?:not|never|no|none|without|unmet)\b|n['’]t\b|\byet\s+to\s+be\b",
    re.IGNORECASE,
)
_WEEK_ON_NEGATED_RE = re.compile(
    r"\b(?:not|never|no|none|without|unmet)\b|n['’]t\b|\byet[\s-]+to[\s-]+be\b",
    re.IGNORECASE,
)
_WEEK_ON_UNCERTAIN_RE = re.compile(
    r"\b(?:may|would|could|might|should|will|shall|only\s+if|if|whether|"
    r"unknown|unclear|future|pending|awaiting|prospective|conditional|"
    r"conditionally|unless|tentative|yet|once|until|after|before|upon|"
    r"scheduled|due|soon|likely|unlikely|probably|possibly|maybe|perhaps|"
    r"expected|expect|expects|expecting|plan|plans|planned|planning|"
    r"think|thinks|believe|believes|opinion|arguably|apparently|seemingly|"
    r"seems?|appears?|suggests?|hope|hopefully|guess|assume|presume|"
    r"subject\s+to|in\s+spirit|in\s+principle|in\s+part|partial|partially|"
    r"partly|still\s+open|remains?\s+open|left\s+open|open\s+question|"
    r"still\s+(?:pending|under|to\s+be)|under\s+review|by\s+the\s+panel|"
    r"not\s+final|provisional|provisionally|tentatively|roughly|nearly|"
    r"almost|more\s+or\s+less|as\s+of)\b",
    re.IGNORECASE,
)
_WEEK_ON_PARTIAL_RE = re.compile(
    r"\b\d+\s*/\s*\d+\b|\b\d+\s+of\s+\d+\b",
    re.IGNORECASE,
)
_WEEK_ON_DATE_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
_WEEK_ON_INTERROGATIVE_PREFIX_RE = re.compile(
    r"^\s*(?:is|are|was|were|am|do|does|did|has|have|had|will|would|can|could|"
    r"may|might|shall|should)\b",
    re.IGNORECASE,
)
_WEEK_ON_AFTER_DENIAL_RE = re.compile(
    r"^\s*(?:[:=?,\-]|\b(?:is|was|are|were|remains?)\b)?\s*"
    r"[\"'`]?(?:false|no|none|never|not(?:\s+yet)?|unmet|denied)\b",
    re.IGNORECASE,
)
_WEEK_ON_ANSWERED_YES_RE = re.compile(
    r"^\s*\?\s*[\"'`]?(?:yes|true|met|confirmed|green)\b",
    re.IGNORECASE,
)


def _week_on_met(text: str) -> bool:
    """True when text positively states the week-on condition is met.

    Fails closed on negation, modal/prospective, conditional, interrogative,
    hedge/qualifier/opinion/partial wording, post-met dates and a trailing
    question mark in the same sentence as the week-on phrase.
    """
    for match in _WEEK_ON_RE.finditer(text):
        line_start = text.rfind("\n", 0, match.start()) + 1
        prefix = re.split(
            r"[.!?]\s+", text[line_start : match.start()]
        )[-1]
        if (
            _WEEK_ON_NEGATED_RE.search(prefix)
            or _WEEK_ON_UNCERTAIN_RE.search(prefix)
            or _WEEK_ON_INTERROGATIVE_PREFIX_RE.search(prefix)
        ):
            continue
        line_end = text.find("\n", match.end())
        end = len(text) if line_end < 0 else line_end
        window = text[match.end() : end][:80]
        hit = re.search(r"\bmet\b", window, re.IGNORECASE)
        if hit is None:
            continue
        gap = window[: hit.start()]
        if _WEEK_ON_NEGATED_RE.search(gap) or _WEEK_ON_UNCERTAIN_RE.search(gap):
            continue
        after = window[hit.end() :]
        if _WEEK_ON_AFTER_DENIAL_RE.search(after[:24]):
            continue
        if _WEEK_ON_ANSWERED_YES_RE.match(after):
            after = after[_WEEK_ON_ANSWERED_YES_RE.match(after).end() :]
        elif re.match(r"^\s*\?", after):
            continue
        suffix = re.split(r"(?<=[.!?])\s+", after, maxsplit=1)[0][:80]
        if (
            _WEEK_ON_NEGATED_RE.search(suffix)
            or _WEEK_ON_UNCERTAIN_RE.search(suffix)
            or _WEEK_ON_PARTIAL_RE.search(suffix)
            or _WEEK_ON_DATE_RE.search(suffix)
            or "?" in suffix
        ):
            continue
        return True
    return False


_AUDIT_REFRESH_DATE_RE = re.compile(
    r"\b(?:refreshed|updated|refresh\s+date)\b[*_\s:=-]*(?:(?:at|on|to)\s+)?"
    r"(\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?Z?)?)",
    re.IGNORECASE,
)
_AUDIT_REFRESH_NEGATED_RE = re.compile(
    r"\b(?:not|never|pending|expected|planned|will|awaiting|yet\s+to\s+be|"
    r"to\s+be|next|may|would|could|might|should|if|whether|unknown|future|"
    r"prospective|conditional|conditionally|unless|tentative|can|possibly|"
    r"probably|likely|maybe|upcoming|scheduled|due|only\s+after|on\s+track|"
    r"target(?:ing|ed|s)?|soon|provisional|provisionally|preliminary|"
    r"preliminarily|draft|interim|unofficial|unconfirmed|unverified|"
    r"unvetted|subject[\s-]+to|so\s+far|for\s+now|estimat(?:e|ed)|"
    r"approx(?:imate|imately)?|tbd|placeholder|caveats?|indicative|"
    r"indicatively|hedged)\b|n['’]t\b",
    re.IGNORECASE,
)
_AUDIT_REFRESH_INTERROGATIVE_RE = re.compile(
    r"^\s*(?:is|are|was|were|am|do|does|did|has|have|had|will|would|can|"
    r"could|may|might|shall|should)\b",
    re.IGNORECASE,
)
_V2_FLAG_RE = re.compile(r"\bAGENTS_[A-Z0-9_]+_V2\b")
_AUDIT_UNRESOLVED_RE = re.compile(
    r"\bno\s+full\s+week\b"
    r"|\bunresolved\b"
    r"|\bunmet\b"
    r"|\bnot\s+met\b"
    r"|\bnot\s+yet\b"
    r"|\bpending\b"
    r"|\bdeferred\b(?![\s-]+(?:reason[\s:-]+)?resolved\b)"
    r"|\bstill\s+live\b"
    r"|\bstays\s+live\b"
    r"|\bremains\s+(?:live|here)\b"
    r"|\bawait(?:ing|s)?\b"
    r"|\b(?:may|could|might|would|will|should|can|shall)\s+"
    r"(?:stay|stays|remain|remains)\s+live\b"
    r"|\bneeds?\b"
    r"|\bshort\s+(?:by|of)\b"
    r"|\bbelow\b"
    r"|\bfailing\b"
    r"|\bincomplete\b"
    r"|\bpartial(?:ly)?\b"
    r"|\b(?:unknown|unclear)\b"
    r"|\b(?:expected|planned|prospective)\b",
    re.IGNORECASE,
)


def _audit_refresh_marker_positive(text: str, match: re.Match[str]) -> bool:
    """False when the refresh marker sits in negated, uncertain or interrogative wording."""
    prefix = re.sub(r"\s+", " ", text[max(0, match.start() - 120) : match.start()])
    prefix = re.split(r"[.!?]\s+", prefix)[-1][-80:]
    if (
        _AUDIT_REFRESH_NEGATED_RE.search(prefix)
        or re.search(r"\bno\s+$", prefix, re.IGNORECASE)
        or _AUDIT_REFRESH_INTERROGATIVE_RE.search(prefix)
    ):
        return False
    line_end = text.find("\n", match.end())
    suffix_end = len(text) if line_end < 0 else line_end
    raw_suffix = text[match.end() : min(suffix_end, match.end() + 80)]
    if "?" in re.sub(r"`[^`]*`", "", raw_suffix):
        return False
    suffix = re.split(r"[.!?](?:\s|$)", raw_suffix, maxsplit=1)[0][:60]
    if _AUDIT_REFRESH_NEGATED_RE.search(suffix):
        return False
    return True


def _latest_audit_refresh_date(text: str) -> str:
    """Return the newest in-document refresh date/timestamp, or '' when absent."""
    latest = ""
    latest_dt: datetime | None = None
    for match in _AUDIT_REFRESH_DATE_RE.finditer(text):
        if not _audit_refresh_marker_positive(text, match):
            continue
        raw = match.group(1)
        parsed = _parse_ts(raw)
        if parsed is None:
            day = _date_prefix(raw)
            if not day:
                continue
            parsed = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        if latest_dt is None or parsed >= latest_dt:
            latest, latest_dt = raw, parsed
    return latest


def _audit_unresolved_flag_rows(text: str) -> list[str]:
    """Return per-flag rows that still carry deferred/unmet/prospective wording."""
    rows: list[str] = []
    for line in text.splitlines():
        if not _V2_FLAG_RE.search(line):
            continue
        if _AUDIT_UNRESOLVED_RE.search(line):
            rows.append(line)
    return rows


def _recorded_gate_report(
    home: Path,
    gate: str,
    fact_prefixes: tuple[str, ...],
    report_relpaths: tuple[tuple[str, ...], ...],
    now: datetime,
) -> tuple[str | None, str, str]:
    """Return (go|no_go|None, evidence pointer, reason) for a fresh recorded G4/G5 report.

    Freshness is anchored to G1_CLOCK_END (2027-01-01T13:04:05Z) and capped at
    ``now``: shared facts use the fact line date (falling back to the value
    date= field) at/after the G1 clock date; report JSON uses its date field
    (falling back to file mtime) at/after the clock; the retirement-audit
    fallback uses its in-document refresh date. Records dated ahead of ``now``
    are not fresh and fail closed as ``record_future`` (date-only is future
    when day > now.date(); timestamps/mtime are future when parsed > now).
    Pre-clock records are ignored as ``stale_record``. Either way G4/G5 stay
    manual with an explicit evidence pointer. A fact/report declaring a
    different ``gate=`` fails closed as ``gate_mismatch``.
    """
    pointer = ""
    reason = ""

    def note(status: str, text: str) -> None:
        nonlocal pointer, reason
        if not pointer:
            pointer = text
            reason = status

    _facts_path, facts = _shared_fact_records(home)
    for key in reversed(list(facts)):
        if not any(_key_matches_prefix(key, prefix) for prefix in fact_prefixes):
            continue
        line_date, value = facts[key]
        fields = _fact_fields(value)
        conflicts = _fact_field_conflicts(value)
        if conflicts:
            fact_pointer = f"shared/memory/facts.md:{key}"
            gate_conflict = conflicts.get("gate")
            if gate_conflict is not None:
                note(
                    "gate_mismatch",
                    f"{fact_pointer} (gate mismatch: duplicate gate="
                    f"{'/'.join(gate_conflict)} != {gate})",
                )
            else:
                note(
                    "fact_field_conflict",
                    f"{fact_pointer} (conflicting duplicate fields: "
                    f"{_fact_conflict_summary(conflicts)})",
                )
            continue
        verdict = _verdict_word(fields, value)
        if not verdict:
            continue
        declared_gate = fields.get("gate", "").strip().upper()
        if declared_gate and declared_gate != gate:
            note(
                "gate_mismatch",
                f"shared/memory/facts.md:{key} "
                f"(gate mismatch: gate={declared_gate} != {gate})",
            )
            continue
        record_date = _fact_record_date(line_date, fields)
        freshness = _record_freshness_status(record_date, now)
        if freshness != "ok":
            if freshness == "future":
                note(
                    "record_future",
                    f"shared/memory/facts.md:{key} "
                    f"(future record: date={record_date or 'missing'} > {_iso(now)})",
                )
            else:
                note(
                    "stale_record",
                    f"shared/memory/facts.md:{key} "
                    f"(stale record: date={record_date or 'missing'} < {G1_CLOCK_END})",
                )
            continue
        return verdict, f"shared/memory/facts.md:{key}", ""
    for relpath in report_relpaths:
        path = home.joinpath(*relpath)
        if not path.is_file():
            continue
        data, conflicts = _report_json(path)
        if conflicts:
            doc_pointer = Path(*relpath).as_posix()
            gate_conflict = conflicts.get("gate")
            if gate_conflict is not None:
                gate_values = "/".join(
                    json.dumps(value, sort_keys=True) for value in gate_conflict
                )
                note(
                    "gate_mismatch",
                    f"{doc_pointer} (gate mismatch: duplicate gate="
                    f"{gate_values} != {gate})",
                )
            else:
                note(
                    "report_field_conflict",
                    f"{doc_pointer} (conflicting duplicate fields: "
                    f"{_report_conflict_summary(conflicts)})",
                )
            continue
        if data is None:
            continue
        verdict, record_date, source, declared_gate = _report_record_from_data(
            path, data
        )
        if not verdict:
            continue
        doc_pointer = Path(*relpath).as_posix()
        if declared_gate and declared_gate != gate:
            note(
                "gate_mismatch",
                f"{doc_pointer} (gate mismatch: gate={declared_gate} != {gate})",
            )
            continue
        freshness = _record_freshness_status(record_date, now)
        if freshness != "ok":
            if freshness == "future":
                note(
                    "record_future",
                    f"{doc_pointer} (future record: {source}="
                    f"{record_date or 'missing'} > {_iso(now)})",
                )
            else:
                note(
                    "stale_record",
                    f"{doc_pointer} (stale record: {source}="
                    f"{record_date or 'missing'} < {G1_CLOCK_END})",
                )
            continue
        return verdict, doc_pointer, ""
    if gate == "G5":
        doc = home / "docs" / "rewrite-retirement-audit.md"
        try:
            text = doc.read_text(encoding="utf-8")
        except OSError:
            pass
        else:
            refresh_date = _latest_audit_refresh_date(text)
            freshness = _record_freshness_status(refresh_date, now)
            refreshed = freshness == "ok"
            week_on_met = _week_on_met(text)
            unresolved = _audit_unresolved_flag_rows(text)
            if refreshed and week_on_met and not unresolved:
                return "go", f"docs/rewrite-retirement-audit.md (refreshed {refresh_date})", ""
            if not pointer:
                if freshness == "future":
                    pointer = (
                        "docs/rewrite-retirement-audit.md "
                        f"(future record: refreshed {refresh_date or 'missing'} > {_iso(now)})"
                    )
                    reason = "record_future"
                elif not refreshed:
                    if refresh_date or week_on_met or unresolved:
                        pointer = (
                            "docs/rewrite-retirement-audit.md "
                            f"(stale record: refreshed {refresh_date or 'missing'} < {G1_CLOCK_END})"
                        )
                        reason = "stale_record"
                elif unresolved:
                    pointer = (
                        "docs/rewrite-retirement-audit.md "
                        f"(stale record: refreshed {refresh_date}; "
                        f"unresolved flag rows={len(unresolved)} < {G1_CLOCK_END})"
                    )
                    reason = "stale_record"
                elif not week_on_met:
                    pointer = (
                        "docs/rewrite-retirement-audit.md "
                        f"(stale record: refreshed {refresh_date}; week-on condition not met)"
                    )
                    reason = "stale_record"
    return None, pointer, reason


# Lift-day schedules the 2027-01-01T13:15Z gate tick, G5 re-audit and recurring
# on-week health check depend on (docs/rewrite-si-reenable-runbook.md:21, :80-105).
G7_LIFT_DAY_SCHEDULES = (
    "sched_track4_retirement_verify",
    "sched_track4_g5_reaudit",
    "sched_track4_onweek_health",
)
_G7_LIFT_DAY_REASON_PREFIX = {
    schedule_id: schedule_id.replace("sched_", "schedule_", 1)
    for schedule_id in G7_LIFT_DAY_SCHEDULES
}
_G7_LIFT_DAY_CRON_JOBS = {
    "sched_track4_retirement_verify": (JOB_NAME, "15 13 1 1 *"),
    "sched_track4_g5_reaudit": (None, "20 13 1 1 *"),
}
_G7_LIFT_DAY_GUARD_DATE = "datetime.date(2027,1,1)"
_G7_ONWEEK_HEALTH_SCHEDULE = "sched_track4_onweek_health"
_G7_ONWEEK_HEALTH_EVERY_MINUTES = 6 * 60
_G7_UTC_TZ_NAMES = {"UTC", "ETC/UTC", "GMT", "Z"}

# 15m canary producer schedules that feed G2 evidence and must stay enabled
# through the gate (docs/rewrite-track4-g2-canary-coverage-rehearsal-2026-12-28.md).
CANARY_SHADOW_SCHEDULES = (
    ("sched_metrics_v2_shadow", "metrics-v2-shadow"),
    ("sched_panel_static_shadow", "panel-static-shadow"),
)
_G7_CANARY_SHADOW_EVERY_MINUTES = 15
_G7_CANARY_SHADOW_JOBS = dict(CANARY_SHADOW_SCHEDULES)


def _g7_canary_schedule_problems(entry: dict, schedule_id: str) -> list[str]:
    """Fields of a canary producer schedule that drift from the G7 contract."""
    problems: list[str] = []
    if entry.get("enabled") is False:
        problems.append("disabled")
    if entry.get("job") != _G7_CANARY_SHADOW_JOBS[schedule_id]:
        problems.append("job")
    if entry.get("agent") != "ops":
        problems.append("agent")
    if schedule_store.every_minutes(entry.get("every")) != _G7_CANARY_SHADOW_EVERY_MINUTES:
        problems.append("every")
    if entry.get("location") != "home":
        problems.append("location")
    if entry.get("cron"):
        problems.append("cron")
    if str(entry.get("type") or "task") != "task":
        problems.append("type")
    return problems


def _g7_lift_day_schedule_problems(entry: dict, schedule_id: str) -> list[str]:
    """Fields of a lift-day schedule that drift from the G7 gate contract."""
    problems: list[str] = []
    if entry.get("enabled") is False:
        problems.append("disabled")
    if entry.get("agent") != "ops":
        problems.append("agent")
    if str(entry.get("type") or "task") != "task":
        problems.append("type")
    if entry.get("location") != "home":
        problems.append("location")
    if schedule_id == _G7_ONWEEK_HEALTH_SCHEDULE:
        if entry.get("job") != JOB_NAME:
            problems.append("job")
        if entry.get("cron"):
            problems.append("cron")
        minutes = schedule_store.every_minutes(entry.get("every"))
        if minutes != _G7_ONWEEK_HEALTH_EVERY_MINUTES:
            problems.append("every")
        return problems
    expected_job, expected_cron = _G7_LIFT_DAY_CRON_JOBS[schedule_id]
    if expected_job is None:
        if entry.get("job"):
            problems.append("job")
    elif entry.get("job") != expected_job:
        problems.append("job")
    if entry.get("cron") != expected_cron:
        problems.append("cron")
    if entry.get("every"):
        problems.append("every")
    tz = str(entry.get("tz") or "").strip().upper()
    if tz not in _G7_UTC_TZ_NAMES:
        problems.append("tz")
    if entry.get("outside_window") is not True:
        problems.append("outside_window")
    guard = entry.get("guard")
    if not isinstance(guard, str) or _G7_LIFT_DAY_GUARD_DATE not in guard:
        problems.append("guard")
    return problems


def _g7_freeze_state(
    home: Path, freeze_info: dict
) -> tuple[list[str], str, str]:
    """Validate ``rewrite.freeze`` for G7; return (reasons, evidence, state).

    The pre-lift gate requires ``active=true`` with the canonical decision,
    mode and resume. Once the freeze is deliberately lifted, ``active=false``
    with the same decision/mode/resume is accepted as ``lifted``. A state fact
    that omits decision/mode/resume (the parser fills defaults) or a mismatched
    value fails closed with ``freeze_state_mismatch``; absent/unreadable facts
    are not an explicit lift either.
    """
    active = freeze_info.get("active")
    decision = freeze_info.get("decision")
    mode = freeze_info.get("mode")
    resume = freeze_info.get("resume")
    source = freeze_info.get("source")
    base_text = (
        f"freeze active={active} mode={mode} resume={resume}"
    )
    canonical = (
        decision == freeze_store.FACT_KEY
        and mode == "rewrite-slices"
        and resume == "Track 4"
    )
    explicit_ok = True
    field_conflicts: dict[str, list[str]] = {}
    if source == "state":
        _path, facts = _shared_facts(home)
        state_text = facts.get(freeze_store.STATE_KEY, "")
        fields = _fact_fields(state_text)
        field_conflicts = _fact_field_conflicts(state_text)
        explicit_ok = not field_conflicts and all(
            bool(fields.get(name)) for name in ("decision", "mode", "resume")
        )
    if field_conflicts:
        base_text = (
            f"{base_text} conflict={_fact_conflict_summary(field_conflicts)}"
        )
    if active is True and source in ("state", "decision") and canonical and explicit_ok:
        return [], f"{base_text} freeze_state=active", "active"
    if active is False and source == "state" and canonical and explicit_ok:
        return [], f"{base_text} freeze_state=lifted", "lifted"
    reasons = ["freeze_state_mismatch"]
    if field_conflicts:
        reasons.append("freeze_field_conflict")
    return (
        reasons,
        f"{base_text} freeze_state=mismatch",
        "mismatch",
    )


def _check_g7_state_hygiene(
    home: Path,
    org_config_path: Path,
    schedules_path: Path,
) -> tuple[list[str], str, str]:
    """Check freeze/config/backlog/cadence state hygiene (read-only)."""
    reasons: list[str] = []
    freeze_text = "freeze=unreadable"
    freeze_state = "unreadable"
    try:
        freeze_info = freeze_store.read(home)
    except freeze_store.FreezeError as exc:
        reasons.append(f"freeze_state:{exc}")
    else:
        freeze_reasons, freeze_text, freeze_state = _g7_freeze_state(
            home, freeze_info
        )
        reasons.extend(freeze_reasons)

    config_text = "config unreadable"
    try:
        data = json.loads(org_config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        reasons.append(f"config_unreadable:{exc}")
    else:
        try:
            audit = backlog_store.org_config_audit(data)
        except ValueError as exc:
            reasons.append(f"config_invalid:{exc}")
        else:
            load_ok = True
            load_error = ""
            try:
                Org.load(org_config_path)
            except (ConfigError, OSError) as exc:
                load_ok = False
                load_error = str(exc)
            config_ok = bool(audit["ok"]) and load_ok
            config_text = f"config ok={config_ok} unread={audit['unread']}"
            if not config_ok:
                detail = load_error or f"unread={audit['unread']}"
                reasons.append(f"config_audit:{detail}")

    schedule_text = "sched_self_improvement missing"
    try:
        raw = json.loads(schedules_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raw = None
    entries = (
        raw
        if isinstance(raw, list)
        else (raw.get("schedules") or [])
        if isinstance(raw, dict)
        else []
    )

    def schedule_by_id(schedule_id: str) -> dict | None:
        for item in entries:
            if isinstance(item, dict) and item.get("id") == schedule_id:
                return item
        return None

    entry = schedule_by_id(schedule_store.SELF_IMPROVEMENT_SCHEDULE)
    if entry is None:
        reasons.append("schedule_self_improvement_missing")
    else:
        enabled = entry.get("enabled") is not False
        every = entry.get("every")
        minutes = schedule_store.every_minutes(every)
        cron = entry.get("cron")
        schedule_ok = enabled and not cron and minutes == schedule_store.SELF_IMPROVEMENT_EVERY_MINUTES
        schedule_text = (
            f"sched_self_improvement every={every} cron={cron} enabled={enabled}"
        )
        if not schedule_ok:
            reasons.append("schedule_self_improvement_cadence")

    schedule_segments = [schedule_text]
    for schedule_id in G7_LIFT_DAY_SCHEDULES:
        entry = schedule_by_id(schedule_id)
        reason_prefix = _G7_LIFT_DAY_REASON_PREFIX[schedule_id]
        if entry is None:
            reasons.append(f"{reason_prefix}_missing")
            schedule_segments.append(f"{schedule_id} status=missing")
            continue
        problems = _g7_lift_day_schedule_problems(entry, schedule_id)
        if problems:
            reasons.append(f"{reason_prefix}_changed")
            schedule_segments.append(
                f"{schedule_id} status=changed problems={','.join(problems)}"
            )
        else:
            schedule_segments.append(f"{schedule_id} status=ok")

    for schedule_id, _expected_job in CANARY_SHADOW_SCHEDULES:
        entry = schedule_by_id(schedule_id)
        if entry is None:
            reasons.append(f"canary_schedule_missing:{schedule_id}")
            schedule_segments.append(f"{schedule_id} status=missing")
            continue
        problems = _g7_canary_schedule_problems(entry, schedule_id)
        if problems:
            reasons.append(
                f"canary_schedule_changed:{schedule_id}:{','.join(problems)}"
            )
            schedule_segments.append(
                f"{schedule_id} status=changed problems={','.join(problems)}"
            )
        else:
            schedule_segments.append(f"{schedule_id} status=ok")

    backlog_text = "backlog_doctor unavailable"
    backlog_path = backlog_store.path_for(home)
    try:
        text = backlog_path.read_text(encoding="utf-8")
    except OSError as exc:
        reasons.append(f"backlog_unreadable:{exc}")
    else:
        try:
            items = backlog_store.parse(text)
        except backlog_store.BacklogError as exc:
            reasons.append(f"backlog_conflict:{exc}")
        else:
            report = backlog_store.doctor(items, lambda _number: None, home=home)
            findings = report["findings"]
            unchecked = report["unchecked"]
            backlog_text = (
                f"backlog_doctor findings={len(findings)} unchecked={len(unchecked)}"
            )
            if findings:
                kinds = sorted(
                    {
                        str(item.get("kind") or "finding")
                        for item in findings
                        if isinstance(item, dict)
                    }
                )
                reasons.append(
                    "backlog_doctor_findings:"
                    + ",".join(kinds or ["unknown"])
                    + f":{len(findings)}"
                )

    evidence = (
        "docs/rewrite-si-reenable-runbook.md:21; "
        f"{freeze_text}; {config_text}; {'; '.join(schedule_segments)}; {backlog_text}"
    )
    return reasons, evidence, freeze_state


def _drift_gate(token: str) -> str:
    if token.startswith(
        (
            "copilot_env_",
            "flag_not_on:",
            "expansion_profile_",
            "restart_",
            "supervisor_log_no_window_rows",
            "supervisor_log_stale",
            "supervisor_log_late_start",
        )
    ):
        return "G1"
    if token.startswith(("canary_", "shadow_", "router_fallback")):
        return "G2"
    if token.startswith("expansion_"):
        return "G3"
    return "G7"


G6_REAUDIT_SCHEDULE = "sched_track4_retirement_reaudit"
G6_DEFERRAL_OWNERS = {"main", "human"}
G6_MERGED_STATUSES = {"merged", "green", "go", "pass"}
G6_REAUDIT_ALIASES = ("re-audit", "reaudit", "re_audit")
G6_SCOPE_ALIASES = ("deferred_scope", "scope")
G6_DEFERRAL_AUDIT_RELPATH = ("docs", "rewrite-retirement-audit.md")
_G6_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:$|[T ])")
_G6_ISO_TIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}")
_G6_DEFERRAL_HEADING_LINE_RE = re.compile(r"^\s{0,3}#{1,6}\s+")
_G6_DEFERRAL_BLOCK_SPLIT_RE = re.compile(r"\n\s*\n+")
_G6_DEFERRAL_CLAUSE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+|;")
_G6_DEFERRAL_HEDGE_RE = re.compile(
    r"\b(?:not|never|no|none|without|unmet|unrecorded|missing|absent|"
    r"awaiting|unavailable|pending|withdrawn|revoked|rescinded|void|"
    r"cancelled|canceled|tentative|tentatively|proposed|proposal|"
    r"expected|expect|expects|planned|plan|unless|whether|unknown|unclear|"
    r"unsure|uncertain|if|until|future|conditional|conditionally|"
    r"prospective|prospectively|provisional|provisionally|preliminary|"
    r"draft|interim|unofficial|unconfirmed|disputed|hedged|so\s+far|"
    r"for\s+now|subject\s+to|to\s+be|going\s+to|yet|may|might|would|could|"
    r"should|shall|will|can)\b|n['’]t\b",
    re.IGNORECASE,
)


def _g6_audit_blocks(text: str) -> list[str]:
    """Return paragraph or heading-section blocks that can hold the G6 record."""
    paragraphs = [
        para for para in _G6_DEFERRAL_BLOCK_SPLIT_RE.split(text) if para.strip()
    ]
    heading_indices = [
        index
        for index, para in enumerate(paragraphs)
        if _G6_DEFERRAL_HEADING_LINE_RE.match(para.lstrip())
    ]
    heading_set = set(heading_indices)
    blocks: list[str] = []
    for index, para in enumerate(paragraphs):
        if index in heading_set:
            end = next(
                (item for item in heading_indices if item > index), len(paragraphs)
            )
            blocks.append("\n\n".join(paragraphs[index:end]))
        else:
            blocks.append(para)
    return blocks


def _g6_record_clause_positive(clause: str) -> bool:
    """False when a clause is negated, hedged, conditional or interrogative."""
    if "?" in clause:
        return False
    if _AUDIT_REFRESH_INTERROGATIVE_RE.match(clause):
        return False
    return not _G6_DEFERRAL_HEDGE_RE.search(clause)


def _g6_deferral_audit_record_positive(
    text: str,
    *,
    reaudit_day: str | None,
    markers: tuple[str, ...],
) -> bool:
    """True when one audit block affirmatively records the decision and date."""
    names = tuple(dict.fromkeys(name for name in markers if name))
    if not names:
        return False
    marker_re = re.compile("|".join(re.escape(name) for name in names), re.IGNORECASE)
    date_re = (
        re.compile(rf"(?<!\d){re.escape(reaudit_day)}(?!\d)")
        if reaudit_day
        else None
    )
    for block in _g6_audit_blocks(text):
        normalized = re.sub(r"\s+", " ", block)
        clauses = [
            clause.strip()
            for clause in _G6_DEFERRAL_CLAUSE_SPLIT_RE.split(normalized)
            if clause.strip()
        ]
        marker_ok = any(
            marker_re.search(clause) and _g6_record_clause_positive(clause)
            for clause in clauses
        )
        if not marker_ok:
            continue
        if date_re is None:
            return True
        if any(
            date_re.search(clause) and _g6_record_clause_positive(clause)
            for clause in clauses
        ):
            return True
    return False


def _parse_iso_moment(value: object) -> tuple[datetime, bool] | None:
    """Parse an ISO 8601 date or timestamp; return (utc moment, has_time)."""
    text = str(value or "").strip()
    if not text or not _G6_ISO_DATE_RE.match(text):
        return None
    has_time = bool(_G6_ISO_TIME_RE.match(text))
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc), has_time


def _schedule_entry(schedules_path: Path, schedule_id: str) -> dict | None:
    """Return one raw schedule store entry by id (read-only)."""
    try:
        raw = json.loads(schedules_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    entries = (
        raw
        if isinstance(raw, list)
        else (raw.get("schedules") if isinstance(raw, dict) else None)
    )
    if not isinstance(entries, list):
        return None
    for item in entries:
        if isinstance(item, dict) and item.get("id") == schedule_id:
            return item
    return None


def _cron_matches_reaudit(entry: dict, moment: datetime, has_time: bool) -> bool:
    """True when the schedule cron fires on the re-audit moment (UTC)."""
    tz = str(entry.get("tz") or "UTC").strip().upper()
    if tz not in {"UTC", "ETC/UTC", "GMT", "Z"}:
        return False
    fields = str(entry.get("cron") or "").split()
    if len(fields) != 5:
        return False
    minute, hour, day, month, weekday = fields
    try:
        if int(month) != moment.month or int(day) != moment.day:
            return False
        if has_time and (
            int(hour) != moment.hour or int(minute) != moment.minute
        ):
            return False
        if weekday != "*":
            cron_dow = (moment.weekday() + 1) % 7
            values = {
                int(token) % 7 for token in weekday.split(",") if token.strip()
            }
            if cron_dow not in values:
                return False
    except ValueError:
        return False
    return True


def _g6_verdict_class(value: str) -> str:
    """Classify a populated G6 verdict field fail-closed."""
    text = (value or "").strip().strip("`\"'")
    if not text:
        return ""
    lowered = text.lower()
    match = re.match(r"[a-z_\-]+", lowered)
    head = match.group(0) if match else ""
    tail = lowered[match.end():] if match else lowered
    if head == "deferred":
        klass = "deferred"
    elif head in G6_MERGED_STATUSES or head in _GATE_GREEN:
        klass = "green"
    elif head in _GATE_RED:
        klass = "red"
    else:
        return "unknown"
    if _VERDICT_UNCERTAIN_RE.search(tail) or "?" in tail:
        return "hedged"
    return klass


def _g6_status_class(status_word: str) -> str:
    if status_word == "deferred":
        return "deferred"
    if status_word in G6_MERGED_STATUSES or status_word in _GATE_GREEN:
        return "green"
    return ""


def _g6_alias_conflict(fields: dict[str, str], aliases: tuple[str, ...]) -> bool:
    values = {
        fields.get(name, "").strip()
        for name in aliases
        if fields.get(name, "").strip()
    }
    return len(values) > 1


def _g6_deferral_validation_reasons(
    home: Path,
    schedules_path: Path,
    fields: dict[str, str],
    *,
    now: datetime,
    status_word: str,
    reaudit: str,
    deferral_key: str,
) -> list[str]:
    """Validate the G6 deferral re-audit date, schedule, owner/PR and audit record."""
    reasons: list[str] = []
    owner = fields.get("owner", "").strip().lower()
    if not owner:
        reasons.append("deferral_owner_missing")
    elif owner not in G6_DEFERRAL_OWNERS:
        reasons.append("deferral_owner_invalid")
    status_class = _g6_status_class(status_word)
    if status_class:
        for name in _VERDICT_FIELD_NAMES:
            if name == "status":
                continue
            raw = fields.get(name, "").strip()
            if not raw:
                continue
            if _g6_verdict_class(raw) != status_class:
                reasons.append("deferral_status_conflict")
                break
    if _g6_alias_conflict(fields, G6_REAUDIT_ALIASES):
        reasons.append("deferral_reaudit_conflict")
    if _g6_alias_conflict(fields, G6_SCOPE_ALIASES):
        reasons.append("deferral_scope_conflict")
    if status_word in G6_MERGED_STATUSES and not (
        fields.get("pr") or fields.get("url")
    ):
        reasons.append("deferral_pr_missing")
    parsed = _parse_iso_moment(reaudit)
    reaudit_dt = None
    has_time = False
    if reaudit:
        if parsed is None:
            reasons.append("deferral_reaudit_invalid")
        else:
            reaudit_dt, has_time = parsed
            if reaudit_dt.date() < now.date():
                reasons.append("deferral_reaudit_stale")
    schedule = _schedule_entry(schedules_path, G6_REAUDIT_SCHEDULE)
    if schedule is None or schedule.get("enabled") is False:
        reasons.append("deferral_reaudit_schedule_missing")
    elif reaudit_dt is not None and not _cron_matches_reaudit(
        schedule, reaudit_dt, has_time
    ):
        reasons.append("deferral_reaudit_schedule_mismatch")
    audit_path = home.joinpath(*G6_DEFERRAL_AUDIT_RELPATH)
    try:
        audit_text = audit_path.read_text(encoding="utf-8")
    except OSError:
        audit_text = ""
    reaudit_day = (
        reaudit_dt.strftime("%Y-%m-%d") if reaudit_dt is not None else None
    )
    record_ok = _g6_deferral_audit_record_positive(
        audit_text,
        reaudit_day=reaudit_day,
        markers=(
            deferral_key,
            G6_DEFERRAL_KEY,
            "g6 deferral decision",
        ),
    )
    if not audit_text or not record_ok:
        reasons.append("deferral_audit_record_missing")
    return reasons


def _lift_gates(
    home: Path,
    *,
    now: datetime,
    drift: list[str],
    env: dict,
    canaries: dict,
    static: dict,
    fallback: dict,
    supervisor: dict,
    restart_records: dict,
    expansion: dict,
    flags_eligible: bool,
    org_config_path: Path,
    schedules_path: Path,
) -> dict:
    """Classify G1-G7 and compute the lift-day GO/NO-GO/PENDING verdict."""
    drift_by_gate: dict[str, list[str]] = {gate: [] for gate in GATE_ORDER}
    for token in drift:
        drift_by_gate[_drift_gate(token)].append(token)

    gates: dict[str, dict] = {}

    def add(
        gate: str,
        status: str,
        evidence: str,
        reasons: list[str] | None = None,
    ) -> None:
        gates[gate] = {
            "gate": gate,
            "name": GATE_NAMES[gate],
            "owner": GATE_OWNERS[gate],
            "status": status,
            "evidence": evidence,
            "reasons": list(reasons or []),
            "drift": sorted(drift_by_gate.get(gate, [])),
        }

    # G1: flags on continuously plus the 7x24h clock.
    g1_drift = drift_by_gate["G1"]
    flags_on = all(
        info.get("on") or info.get("eligible") for info in env["flags"].values()
    )
    restart_records_ok = all(
        info.get("ok") for info in restart_records.values()
    )
    supervisor_window_ok = bool(supervisor.get("window_ok"))
    supervisor_fresh_ok = bool(supervisor.get("fresh_ok"))
    g1_evidence = (
        "docs/rewrite-si-reenable-runbook.md:15; "
        f"copilot.env sha256_ok={env['sha256_ok']} mode={env.get('sha_mode', '')} "
        f"expected_mode={env.get('expected_mode', '')}; flags_on={flags_on} "
        f"flags_eligible={flags_eligible}; restart_records_ok={restart_records_ok} "
        f"supervisor window_ok={supervisor_window_ok} fresh_ok={supervisor_fresh_ok}; "
        f"earliest_retirement={EARLIEST_RETIREMENT}; "
        f"clock_end={G1_CLOCK_END}"
    )
    clock_end = _parse_ts(G1_CLOCK_END)
    if g1_drift:
        add("G1", "no_go", g1_evidence, g1_drift)
    elif clock_end and now < clock_end:
        add("G1", "pending", g1_evidence, [f"clock_pending:{G1_CLOCK_END}"])
    elif not flags_eligible or not flags_on:
        ineligible = [
            name
            for name, info in sorted(env["flags"].items())
            if not info.get("eligible")
        ]
        add("G1", "no_go", g1_evidence, ["ineligible_flags:" + ",".join(ineligible)])
    else:
        add("G1", "go", g1_evidence)

    # G2: canaries, static shadow logs and post-flip fallback evidence.
    g2_drift = drift_by_gate["G2"]
    canaries_ok = all(info.get("ok") for info in canaries.values())
    static_ok = all(
        info.get("static") and info.get("evidence_ok") for info in static.values()
    )
    fallback_ok = bool(fallback.get("ok"))
    shadow_counts = ", ".join(
        f"{stage}:pre={info.get('pre_flip_rows', 0)}/"
        f"matched={info.get('matched_rows', 0)}/"
        f"unmatched={info.get('unmatched_rows', 0)}/"
        f"errors={info.get('error_rows', 0)}/"
        f"undated={info.get('undated_rows', 0)}/"
        f"ok={info.get('evidence_ok', False)}"
        for stage, info in sorted(static.items())
    )
    coverage_bits = []
    for stage, info in sorted(canaries.items()):
        cov = info.get("coverage") or {}
        rows = int(cov.get("rows", 0))
        full_week = int(cov.get("min_rows_full_week", CANARY_MIN_ROWS))
        bit = (
            f"{stage}:rows={rows}/min_rows={cov.get('min_rows', 0)}/"
            f"full_week={full_week}/rows_short_full_week={max(0, full_week - rows)}"
        )
        waiver = cov.get("waiver") or {}
        if cov.get("waived") is True:
            bit += (
                f"/waived=true/stage={waiver.get('stage', '')}"
                f"/rows={waiver.get('rows', 0)}"
                f"/min_rows={waiver.get('min_rows', 0)}"
                f"/ratio={waiver.get('ratio', 0)}"
            )
        coverage_bits.append(bit)
    rejection_bits = []
    for stage, info in sorted(canaries.items()):
        cov = info.get("coverage") or {}
        rejected = cov.get("waiver_rejected")
        if isinstance(rejected, dict) and rejected:
            rejection_bits.append(
                f"{stage}:{rejected.get('evidence', '')} "
                f"({rejected.get('reason', 'invalid_record')})"
            )
    canary_coverage = ", ".join(coverage_bits) or "none"
    g2_evidence = (
        "docs/rewrite-si-reenable-runbook.md:16; "
        f"canaries_ok={canaries_ok} canary_coverage=[{canary_coverage}] "
        f"shadow_static={static_ok} "
        f"shadow_evidence=[{shadow_counts}] "
        f"fallback_ok={fallback_ok} (runtime/usage/shadow/)"
    )
    if rejection_bits:
        g2_evidence += (
            " waiver_rejected=[" + "; ".join(rejection_bits) + "]"
        )
    if g2_drift:
        add("G2", "no_go", g2_evidence, g2_drift)
    elif not (canaries_ok and static_ok and fallback_ok):
        reasons = []
        if not canaries_ok:
            reasons.append("canary_not_ok")
        if not static_ok:
            reasons.append("shadow_not_static")
        if not fallback_ok:
            reasons.append("router_fallback_not_ok")
        add("G2", "no_go", g2_evidence, reasons)
    else:
        add("G2", "go", g2_evidence)

    # G3: expansion close-out, date-gated to 2026-12-31T03:30Z.
    g3_drift = drift_by_gate["G3"]
    g3_evidence = (
        "docs/rewrite-si-reenable-runbook.md:17; "
        f"expansion status={expansion.get('status')} "
        f"satisfied={expansion.get('satisfied')} window_end={expansion.get('window_end')} "
        f"verify_at={expansion.get('verify_at')} "
        f"runs={expansion.get('runs_in_window', 0)} "
        f"window={EXPANSION_WINDOW_START}..{EXPANSION_WINDOW_END} "
        f"runs_total={expansion.get('runs_total', 0)} "
        f"baseline_runs={expansion.get('baseline_runs_in_window', 0)} "
        f"after_row_recorded={expansion.get('after_row_recorded')} "
        f"after_row_ok={expansion.get('after_row_ok')} "
        f"audits_refreshed={expansion.get('audits_refreshed')} "
        f"closeout_evidence_ok={expansion.get('closeout_evidence_ok')}"
    )
    verify_dt = _parse_ts(EXPANSION_VERIFY_AT)
    if g3_drift:
        add("G3", "no_go", g3_evidence, g3_drift)
    elif (verify_dt and now < verify_dt) or expansion.get("status") in (
        "pending",
        "awaiting_verify",
    ):
        add("G3", "pending", g3_evidence, [f"closeout_pending:{EXPANSION_VERIFY_AT}"])
    elif expansion.get("satisfied"):
        if expansion.get("runs_in_window", 0) > 0:
            add("G3", "go", g3_evidence)
        else:
            add("G3", "no_go", g3_evidence, ["expansion_runs_zero"])
    else:
        add("G3", "no_go", g3_evidence, ["expansion_closeout_not_green"])

    # G4: reviewer parity audit (manual unless a recorded verdict exists).
    g4_status, g4_pointer, g4_reason = _recorded_gate_report(
        home, "G4", G4_FACT_PREFIXES, G4_REPORT_RELPATHS, now
    )
    g4_default = (
        "docs/rewrite-si-reenable-runbook.md:18; "
        "docs/rewrite-parity-audit-readiness.md:687-1265; "
        "no recorded reviewer verdict (record rewrite.g4.* or runtime/usage/track4_lift/g4.json)"
    )
    if g4_status:
        add("G4", g4_status, g4_pointer, [] if g4_status == "go" else ["parity_verdict_red"])
    elif g4_pointer:
        add("G4", "manual", g4_pointer, [g4_reason or "stale_record"])
    else:
        add("G4", "manual", g4_default, ["reviewer_parity_audit"])

    # G5: ops retirement re-audit (manual unless a recorded report exists).
    g5_status, g5_pointer, g5_reason = _recorded_gate_report(
        home, "G5", G5_FACT_PREFIXES, G5_REPORT_RELPATHS, now
    )
    g5_default = (
        "docs/rewrite-si-reenable-runbook.md:19; "
        "docs/rewrite-retirement-audit.md:285-316; "
        "no recorded re-audit report (record rewrite.g5.* or runtime/usage/track4_lift/g5.json, "
        f"or refresh docs/rewrite-retirement-audit.md at/after {G1_CLOCK_END} with week-on met)"
    )
    if g5_status:
        add("G5", g5_status, g5_pointer, [] if g5_status == "go" else ["reaudit_verdict_red"])
    elif g5_pointer:
        add("G5", "manual", g5_pointer, [g5_reason or "stale_record"])
    else:
        add("G5", "manual", g5_default, ["ops_retirement_reaudit"])

    # G6: recorded deferral decision fact.
    facts_path, facts = _shared_facts(home)
    deferral_value = None
    deferral_key = None
    for key in sorted(facts, key=lambda item: item.lower()):
        if key.lower() == G6_DEFERRAL_KEY:
            deferral_key = key
            deferral_value = facts[key]
    if deferral_value is None:
        add(
            "G6",
            "no_go",
            "docs/rewrite-si-reenable-runbook.md:20; "
            f"shared/memory/facts.md missing {G6_DEFERRAL_KEY}; "
            "docs/rewrite-retirement-audit.md:125-139",
            [f"deferral_fact_missing:{G6_DEFERRAL_KEY}"],
        )
    else:
        fields = _fact_fields(deferral_value)
        conflicts = _fact_field_conflicts(deferral_value)
        status_word = fields.get("status", "").strip().lower()
        scope = fields.get("deferred_scope") or fields.get("scope") or ""
        reaudit = (
            fields.get("re-audit")
            or fields.get("reaudit")
            or fields.get("re_audit")
            or ""
        )
        g6_reasons: list[str] = []
        if conflicts:
            g6_reasons.append("deferral_fact_conflict")
        if not (
            status_word in {"deferred", "merged", "green", "go", "pass"}
            and bool(scope)
            and bool(reaudit)
        ):
            g6_reasons.append("deferral_fact_incomplete")
        g6_reasons.extend(
            _g6_deferral_validation_reasons(
                home,
                schedules_path,
                fields,
                now=now,
                status_word=status_word,
                reaudit=reaudit,
                deferral_key=deferral_key or G6_DEFERRAL_KEY,
            )
        )
        g6_reasons = list(dict.fromkeys(g6_reasons))
        g6_conflict_text = (
            f" conflict={_fact_conflict_summary(conflicts)}" if conflicts else ""
        )
        g6_evidence = (
            "docs/rewrite-si-reenable-runbook.md:20; "
            f"shared/memory/facts.md:{deferral_key} status={status_word} "
            f"re-audit={reaudit}{g6_conflict_text}; "
            "docs/rewrite-retirement-audit.md:125-139"
        )
        if not g6_reasons:
            add("G6", "go", g6_evidence)
        else:
            add("G6", "no_go", g6_evidence, g6_reasons)

    # G7: freeze/config/backlog/cadence state hygiene.
    g7_reasons, g7_evidence, g7_freeze_state = _check_g7_state_hygiene(
        home, org_config_path, schedules_path
    )
    g7_reasons = list(dict.fromkeys(g7_reasons + drift_by_gate["G7"]))
    add(
        "G7",
        "no_go" if g7_reasons else "go",
        g7_evidence,
        g7_reasons,
    )
    lifted = g7_freeze_state == "lifted"

    blocking: list[str] = []
    for gate in GATE_ORDER:
        info = gates[gate]
        if info["status"] == "go":
            continue
        reason = info["reasons"][0] if info["reasons"] else info["status"]
        blocking.append(f"{gate}:{info['status']}:{reason}")

    statuses = [gates[gate]["status"] for gate in GATE_ORDER]
    if "no_go" in statuses:
        verdict = "NO-GO"
    elif any(status in ("pending", "manual") for status in statuses):
        verdict = "PENDING"
    elif lifted:
        verdict = "LIFTED"
    else:
        verdict = "GO"
    return {
        "verdict": verdict,
        "go": verdict == "GO",
        "lifted": lifted,
        "freeze_state": g7_freeze_state,
        "blocking": blocking,
        "gates": gates,
    }


def verify(
    home: Path | str,
    *,
    now: datetime | None = None,
    schedules_path: Path | str | None = None,
    docs_path: Path | str | None = None,
    org_config_path: Path | str | None = None,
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
    if org_config_path is None:
        org_config_path = schedules_path.with_name("org.json")
    org_config_path = Path(org_config_path)

    drift: list[str] = []
    env = _check_env(home, now_dt, drift)
    canaries: dict[str, dict] = {}
    canary_drifts: dict[str, list[str]] = {}
    for stage in CANARY_STAGES:
        canary, stage_drift = _check_canary(home, stage, now_dt)
        canaries[stage] = canary
        canary_drifts[stage] = stage_drift
    for stage in CANARY_STAGES:
        _apply_coverage_waiver(
            stage,
            canaries[stage],
            canary_drifts[stage],
            env=env,
            canaries=canaries,
            home=home,
            now=now_dt,
        )
        drift.extend(canary_drifts[stage])
    static: dict[str, dict] = {}
    for stage in SHADOW_STATIC_STAGES:
        row, stage_drift = _check_shadow_static(home, stage)
        static[stage] = row
        drift.extend(stage_drift)
    fallback = _check_router_fallback(home, drift)
    restart_records = _check_restart_records(home, now_dt, drift)
    supervisor = _check_supervisor_log(home, now_dt, drift)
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
        "fallback": fallback,
        "restart_records": restart_records,
        "supervisor": supervisor,
        "expansion": expansion,
    }
    report["lift_gates"] = _lift_gates(
        home,
        now=now_dt,
        drift=report["drift"],
        env=env,
        canaries=canaries,
        static=static,
        fallback=fallback,
        supervisor=supervisor,
        restart_records=restart_records,
        expansion=expansion,
        flags_eligible=flags_eligible,
        org_config_path=org_config_path,
        schedules_path=schedules_path,
    )
    return report


def _expansion_audit_summary(expansion: dict) -> str:
    audits = expansion.get("audits") or {}
    return ", ".join(
        f"{doc}:present={info.get('present')}/"
        f"refresh_date={info.get('refresh_date') or 'missing'}/ok={info.get('ok')}"
        for doc, info in sorted(audits.items())
    ) or "none"


def render(report: dict) -> str:
    """Short human summary of the keys-and-hashes-only report."""
    lines = [
        f"Track 4 on-week gate {report['ts']}: "
        + ("OK (retirement eligible)" if report["ok"] else "NOT READY"),
        f"flags eligible: {report['flags_eligible']}  clock eligible: {report['clock_eligible']}  "
        f"drift: {len(report['drift'])}",
        f"copilot.env sha256: {report['env']['sha256']} (expected {report['env']['expected_sha256']} "
        f"mode={report['env'].get('sha_mode', '')} expected_mode={report['env'].get('expected_mode', '')})",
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
            f"matched={info['matched']} waived_rows={len(info.get('waived_rows') or [])} "
            f"errors={info['errors']} flag_modes={info['flag_modes']} "
            f"coverage_rows={coverage.get('rows', 0)}/{coverage.get('min_rows', 0)} "
            f"max_gap_s={coverage.get('max_gap_seconds', 0)} ok={info['ok']} "
            f"waived={coverage.get('waived', False)}"
        )
    for stage, info in report["shadow_static"].items():
        lines.append(
            f"  shadow {stage}: rows={info['rows']} last_ts={info['last_ts']} "
            f"pre_flip={info['pre_flip_rows']} after_flip={info['after_flip_rows']} "
            f"matched={info['matched_rows']} unmatched={info['unmatched_rows']} "
            f"errors={info['error_rows']} undated={info['undated_rows']} "
            f"static={info['static']} evidence_ok={info['evidence_ok']}"
        )
    fallback = report["fallback"]
    lines.append(
        f"  fallback router_fallback: present={fallback['present']} rows={fallback['rows']} "
        f"rows_since_flip={fallback['rows_since_flip']} undated={fallback['undated_rows']} "
        f"last_ts={fallback['last_ts']} ok={fallback['ok']}"
    )
    for name, info in (report.get("restart_records") or {}).items():
        release = f" release={info['release']}" if "release" in info else ""
        lines.append(
            f"  restart records {name}: present={info['present']} pid={info['pid']} "
            f"build={info['build']}{release} started_at={info['started_at']} "
            f"live_start={info['live_start']} ok={info['ok']}"
        )
    supervisor = report["supervisor"]
    lines.append(
        f"  supervisor log: present={supervisor['present']} "
        f"lines_scanned={supervisor['lines_scanned']} bytes_scanned={supervisor['bytes_scanned']} "
        f"tracebacks_since_flip={supervisor['tracebacks_since_flip']} "
        f"tracebacks_waived={supervisor['tracebacks_waived']} "
        f"tracebacks_effective={supervisor['tracebacks_effective']} "
        f"first_ts={supervisor['first_ts']} last_ts={supervisor['last_ts']} "
        f"window_ok={supervisor.get('window_ok')} fresh_ok={supervisor.get('fresh_ok')} "
        f"ok={supervisor['ok']}"
    )
    expansion = report["expansion"]
    lines.append(
        f"  expansion: status={expansion['status']} window_end={expansion['window_end']} "
        f"verify_at={expansion['verify_at']} schedule_ok={expansion['schedule_ok']} "
        f"after_row_pending={expansion['after_row_pending']} "
        f"after_row_recorded={expansion['after_row_recorded']} "
        f"after_row_ok={expansion['after_row_ok']} "
        f"audits_refreshed={expansion['audits_refreshed']} "
        f"closeout_evidence_ok={expansion['closeout_evidence_ok']} "
        f"audits=[{_expansion_audit_summary(expansion)}]"
    )
    if report["drift"]:
        lines.append("drift: " + ", ".join(report["drift"]))
    lift_gates = report.get("lift_gates")
    if isinstance(lift_gates, dict):
        blocking = [str(item) for item in (lift_gates.get("blocking") or [])]
        lines.append(
            f"Lift gates (G1-G7): verdict={lift_gates.get('verdict') or 'UNKNOWN'} "
            f"blocking={', '.join(blocking) if blocking else 'none'}"
        )
        gates = lift_gates.get("gates")
        if isinstance(gates, dict):
            for gate in GATE_ORDER:
                info = gates.get(gate)
                if not isinstance(info, dict):
                    continue
                lines.append(
                    f"- {gate} {info.get('name', GATE_NAMES.get(gate, ''))}: "
                    f"status={info.get('status', 'unknown')} "
                    f"evidence={info.get('evidence', '')}"
                )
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
        f"mode={env.get('sha_mode', '')} expected_mode={env.get('expected_mode', '')} "
        f"ok={env['sha256_ok']}"
    )
    lines.append("")
    lines.append("Canary post-flip rows (flag=on, matched, zero errors):")
    for stage, info in report["canaries"].items():
        coverage = info.get("coverage") or {}
        projection = ""
        if any(
            key in coverage
            for key in (
                "min_rows_full_week",
                "projected_rows_at_window_end",
                "rows_slack",
                "rows_ok",
            )
        ):
            projection = (
                f" min_rows_full_week={coverage.get('min_rows_full_week', 'n/a')} "
                f"projected_rows_at_window_end={coverage.get('projected_rows_at_window_end', 'n/a')} "
                f"rows_slack={coverage.get('rows_slack', 'n/a')} "
                f"rows_ok={coverage.get('rows_ok', False)}"
            )
        missed_note = ""
        if "missed_slots" in coverage or "missed_slots_count" in coverage:
            missed_list = coverage.get("missed_slots") or []
            missed_note = (
                f" missed_slots_count={coverage.get('missed_slots_count', len(missed_list))} "
                f"missed_slots=[{', '.join(str(item) for item in missed_list)}]"
            )
        lines.append(
            f"- {stage}: rows={info['rows']} post_flip={info['post_flip_rows']} "
            f"matched={info['matched']} waived_rows={len(info.get('waived_rows') or [])} "
            f"errors={info['errors']} "
            f"flag_modes={info['flag_modes']} first={info['first_ts']} last={info['last_ts']} "
            f"coverage_rows={coverage.get('rows', 0)}/{coverage.get('min_rows', 0)} "
            f"max_gap_s={coverage.get('max_gap_seconds', 0)}"
            f"{projection} "
            f"gap_ok={coverage.get('gap_ok', False)} ok={info['ok']} "
            f"waived={coverage.get('waived', False)}"
            f"{missed_note}"
        )
    lines.append("Shadow logs static after the switch:")
    for stage, info in report["shadow_static"].items():
        lines.append(
            f"- {stage}: rows={info['rows']} last_ts={info['last_ts']} "
            f"pre_flip_rows={info['pre_flip_rows']} "
            f"after_flip_rows={info['after_flip_rows']} "
            f"matched_rows={info['matched_rows']} "
            f"unmatched_rows={info['unmatched_rows']} "
            f"error_rows={info['error_rows']} undated_rows={info['undated_rows']} "
            f"static={info['static']} evidence_ok={info['evidence_ok']}"
        )
    fallback = report["fallback"]
    lines.append(
        f"Step 5 fallback signal: present={fallback['present']} rows={fallback['rows']} "
        f"rows_since_flip={fallback['rows_since_flip']} undated_rows={fallback['undated_rows']} "
        f"last_ts={fallback['last_ts']} ok={fallback['ok']}"
    )
    for name, info in (report.get("restart_records") or {}).items():
        lines.append(
            f"Live restart record {name}: present={info['present']} pid={info['pid']} "
            f"build={info['build']} started_at={info['started_at']} "
            f"live_start={info['live_start']} ok={info['ok']}"
        )
    supervisor = report["supervisor"]
    lines.append(
        f"Step 5 supervisor tracebacks: present={supervisor['present']} "
        f"lines_scanned={supervisor['lines_scanned']} bytes_scanned={supervisor['bytes_scanned']} "
        f"tracebacks_since_flip={supervisor['tracebacks_since_flip']} "
        f"tracebacks_waived={supervisor['tracebacks_waived']} "
        f"tracebacks_effective={supervisor['tracebacks_effective']} "
        f"first_ts={supervisor['first_ts']} last_ts={supervisor['last_ts']} "
        f"window_ok={supervisor.get('window_ok')} fresh_ok={supervisor.get('fresh_ok')} "
        f"ok={supervisor['ok']}"
    )
    expansion = report["expansion"]
    lines.append(
        f"Expansion dependency: status={expansion['status']} window_end={expansion['window_end']} "
        f"verify_at={expansion['verify_at']} schedule_present={expansion['schedule_present']} "
        f"schedule_ok={expansion['schedule_ok']} window_ok={expansion['window_ok']} "
        f"after_row_pending={expansion['after_row_pending']} "
        f"after_row_recorded={expansion['after_row_recorded']} "
        f"after_row_ok={expansion['after_row_ok']} "
        f"audits_refreshed={expansion['audits_refreshed']} "
        f"closeout_evidence_ok={expansion['closeout_evidence_ok']} "
        f"audits=[{_expansion_audit_summary(expansion)}]"
    )
    lines.append("Drift: " + (", ".join(report["drift"]) if report["drift"] else "none"))
    lift_gates = report.get("lift_gates")
    if isinstance(lift_gates, dict):
        blocking = [str(item) for item in (lift_gates.get("blocking") or [])]
        lines.append(
            f"Lift gates (G1-G7): verdict={lift_gates.get('verdict') or 'UNKNOWN'} "
            f"blocking={', '.join(blocking) if blocking else 'none'}"
        )
        gates = lift_gates.get("gates")
        if isinstance(gates, dict):
            for gate in GATE_ORDER:
                info = gates.get(gate)
                if not isinstance(info, dict):
                    continue
                lines.append(
                    f"- {gate} {info.get('name', GATE_NAMES.get(gate, ''))}: "
                    f"status={info.get('status', 'unknown')} "
                    f"evidence={info.get('evidence', '')}"
                )
    lines.append(f"Report JSON (keys-and-hashes only): {report_path}")
    lines.append(
        "No flag, copilot.env or rewrite.freeze was changed by this job. "
        "Reviewer parity audit is still required before rewrite.freeze active=false; "
        "the retirement PR is separate and only after 2027-01-01T13:04:05Z "
        "(panel static 13:04:03Z) and the expansion close-out."
    )
    return "\n".join(lines)


def _gate_report_already_emitted(conn, subject: str) -> bool:
    """True when a prior at-gate report with this exact subject is in the inbox DB."""
    try:
        row = conn.execute(
            "SELECT 1 FROM messages"
            " WHERE sender = ? AND recipient = ? AND type = ?"
            " AND subject = ? LIMIT 1",
            (
                "ops",
                "main",
                "report",
                subject,
            ),
        ).fetchone()
    except sqlite3.Error:
        return False
    return row is not None


def _report_message(
    conn,
    org,
    settings,
    report: dict,
    report_path: Path,
    now: datetime,
) -> str | None:
    """Queue a report to ``main`` on drift or at/after the retirement gate.

    Drift and rollback reports always fire. The gate-eligibility report fires
    once at/after the retirement gate (the 2027-01-01T13:15Z tick) and is
    suppressed on repeated health ticks after it was emitted or once
    ``rewrite.freeze`` has been lifted.
    """
    earliest = _parse_ts(EARLIEST_RETIREMENT)
    at_gate = bool(earliest and now >= earliest)
    if report["eligible"]:
        subject = GATE_ELIGIBLE_SUBJECT
    elif report["drift"]:
        subject = "Track 4 on-week gate drift: " + ", ".join(report["drift"][:3])
    else:
        subject = GATE_NOT_ELIGIBLE_SUBJECT
    if not report["drift"]:
        lift_gates = report.get("lift_gates")
        lifted = bool(
            isinstance(lift_gates, dict) and lift_gates.get("lifted")
        )
        if not at_gate or lifted or _gate_report_already_emitted(conn, subject):
            return None
    from .inbox import Mailbox, enqueue
    from .models import Envelope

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
        org_config_path=settings.org_config_path,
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
