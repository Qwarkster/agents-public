"""Track 4 on-week gate job, schedules and retirement eligibility checks.

Run with:
  python3 -m unittest system.tests.test_track4_onweek -v
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

SYSTEM = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SYSTEM))

from agentsctl import (  # noqa: E402
    cli,
    db,
    freeze,
    preflight,
    scheduler,
    scheduler_job,
    selfcheck,
    shadow,
    track4_onweek,
)
from agentsctl.config import Org, Settings  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]

ENV_LINES = (
    "AGENTS_GUARD_ENGINE_V2=on\n"
    "AGENTS_PROMPT_BUILDER_V2=on\n"
    "AGENTS_RUNNER_STAGES_V2=on\n"
    "AGENTS_PANEL_STATIC_V2=on\n"
    "AGENTS_METRICS_V2=on\n"
    "AGENTS_EXPANSION_PROFILE=track3-expansion-2026-12\n"
)
POST_CLOSEOUT_ENV_LINES = ENV_LINES.replace(
    "AGENTS_EXPANSION_PROFILE=track3-expansion-2026-12\n", ""
)
POST_RETIREMENT_ENV_LINES = ""

# Verbatim paste-ready inputs from docs/rewrite-si-reenable-runbook.md
# ("Recording the G2 gate-day 659-row coverage waiver (lift day)").
RUNBOOK_G2_WAIVER_VALUE = (
    "stage=metrics_v2; rows=659; slots=672; min_rows=660; min_ratio=0.98; "
    "env_mode=post_closeout; panel_stage=panel_static_v2; gate=G2; "
    "ruling=main.track4-gate-pregate-coverage-ruling-2026-12-31; date=2027-01-01"
)
RUNBOOK_G2_WAIVER_JSON = (
    '{"stage": "metrics_v2", "rows": 659, "slots": 672, "min_rows": 660, '
    '"min_ratio": 0.98, "env_mode": "post_closeout", "panel_stage": '
    '"panel_static_v2", "gate": "G2", "ruling": '
    '"main.track4-gate-pregate-coverage-ruling-2026-12-31", "date": "2027-01-01"}'
)

# Verbatim gate-day lift sequence from docs/rewrite-si-reenable-runbook.md
# (sec 1 GO re-check, sec 2 freeze-lift write, post-lift verification table and
# sec 5 rollback append).
RUNBOOK_GO_RECHECK_COMMAND = (
    './agentsctl track4 onweek --json | python3 -c \'import sys,json; '
    'g=json.load(sys.stdin)["lift_gates"]; print("verdict=%s go=%s blocking=%s '
    'G4=%s G5=%s" % (g["verdict"], str(g["go"]).lower(), g["blocking"], '
    'g["gates"]["G4"]["status"], g["gates"]["G5"]["status"]))\''
)
RUNBOOK_GO_RECHECK_PY = RUNBOOK_GO_RECHECK_COMMAND.split("python3 -c '", 1)[1][:-1]
RUNBOOK_LIFT_WRITE_VALUE = (
    "active=false; decision=rewrite.option-c-scope-and-freeze-2026-12-22; "
    "since=2026-12-22; mode=rewrite-slices; resume=Track 4"
)
RUNBOOK_LIFT_WRITE_COMMAND = (
    "./agentsctl memory write --agent ops --scope shared --key rewrite.freeze \\\n"
    f"  --value '{RUNBOOK_LIFT_WRITE_VALUE}'"
)
RUNBOOK_ROLLBACK_WRITE_VALUE = RUNBOOK_LIFT_WRITE_VALUE.replace(
    "active=false", "active=true"
)
RUNBOOK_ROLLBACK_COMMAND = (
    "./agentsctl memory write --agent ops --scope shared --key rewrite.freeze \\\n"
    f"  --value '{RUNBOOK_ROLLBACK_WRITE_VALUE}'"
)
RUNBOOK_POST_LIFT_COMMANDS = (
    "./agentsctl memory page --key rewrite.freeze --max-chars 300",
    "./agentsctl work has-work --agent main --backlog-idle --backlog-max-in-progress 3 --json",
    "./agentsctl config --json",
    "./agentsctl track4 onweek --json",
    "./agentsctl backlog doctor --json",
)
RUNBOOK_SCHEDULE_SNIPPET_PY = (
    "import json\n"
    'for s in json.load(open("system/config/schedules.json")):\n'
    '    if s.get("id") in ("sched_self_improvement", "sched_expansion_week_verify", '
    '"sched_track4_retirement_verify", "sched_track4_g5_reaudit", '
    '"sched_track4_onweek_health", "sched_track4_retirement_reaudit"):\n'
    '        print(s["id"], "every="+str(s.get("every")), "cron="+str(s.get("cron")), '
    '"enabled="+str(s.get("enabled")))'
)
RUNBOOK_POST_LIFT_SCHEDULE_LINES = (
    "sched_self_improvement every=15m cron=None enabled=True",
    "sched_expansion_week_verify every=None cron=30 3 31 12 * enabled=True",
    "sched_track4_retirement_verify every=None cron=15 13 1 1 * enabled=True",
    "sched_track4_g5_reaudit every=None cron=20 13 1 1 * enabled=True",
    "sched_track4_onweek_health every=6h cron=None enabled=True",
    "sched_track4_retirement_reaudit every=None cron=15 13 15 1 * enabled=True",
)

PRECLOSEOUT_1245_BODY = (
    'Track 4 metrics_v2 pre-closeout coverage check (2027-01-01T12:45Z one-shot, schedule id '
    'sched_track4_precloseout_1245). The fixed canary window '
    '2026-12-25T13:04:05Z..2027-01-01T13:04:05Z is zero-slack for metrics_v2: '
    'CANARY_MIN_ROWS=660 post-flip rows are exactly attainable, so any missed or late slot in'
    ' the unmonitored tail turns the 13:15Z gate report to 659 rows and drift '
    'canary_coverage_low:metrics_v2. This tick is the pre-closeout monitor; the last '
    'automatic health tick was sched_track4_onweek_health at 2027-01-01T10:09:25Z and the '
    'final in-window check is sched_track4_precloseout_1302 at 13:02Z. Do NOT restart, '
    'update, merge or deploy anything in this tick (no supervisor/web restart): the remaining'
    ' 13:00:25Z slot depends on the host staying quiet. Step 1 (timing): the 12:45:25Z canary'
    ' row lands ~25s after the 12:45:19Z shadow dispatch, so if the current UTC time is '
    'before 2027-01-01T12:45:50Z, sleep until then first with a single <60s sleep: python3 -c'
    ' "import time,datetime; '
    't=datetime.datetime(2027,1,1,12,45,50,tzinfo=datetime.timezone.utc); '
    'time.sleep(max(0.0,(t-datetime.datetime.now(datetime.timezone.utc)).total_seconds()))". '
    'Step 2: run `./agentsctl track4 onweek --json` (exits 1 before 2027-01-01T13:04:05Z by '
    'design; judge only the JSON fields, never the exit code). Expected with the 12:45:25Z '
    'row landed: canaries.metrics_v2.coverage.rows == 659 (660 minus the one remaining '
    '13:00:25Z slot = 648 expected at the 10:09:25Z tick + 11 slots 10:15:25Z..12:45:25Z), '
    'last_ts at/near 2027-01-01T12:45:25Z, errors == 0, differences == 0, '
    'gap_ok/first_ok/last_ok true, and panel_static_v2 ok (it has ~9 rows of slack and is not'
    ' zero-slack). rows <= 658 means at least one nominal slot in '
    '2027-01-01T10:15:25Z..12:45:25Z was missed or landed late; rows >= 660 means an '
    'extra/catch-up row shifted the count (report it too). On any count other than 659, '
    'compute the exact missing nominal slot timestamp(s): compare the 15m grid 10:15:25Z, '
    '10:30:25Z, ..., 12:45:25Z (the shadow dispatches at :00/:15/:30/:45:19 and rows land '
    '~:23-:25) against the ts fields of rows in runtime/usage/shadow/metrics_v2.jsonl with a '
    '+/-90s tolerance; list every expected slot with no row in tolerance. Step 3: confirm the'
    ' producer is healthy: `./agentsctl schedules --json` must show sched_metrics_v2_shadow '
    'enabled with last_run 2027-01-01T12:45:19Z and next_run 2027-01-01T13:00:19Z; the last '
    'metrics_v2.jsonl row must have ts at/near 12:45:25Z, check=metrics_v2, flag=on, '
    'matched=true and no error field. Step 4 (pre-authorized gap-safe catch-up and report): '
    'on rows <= 658 name the exact missing nominal slot(s) on the quarter-hour +25s grid '
    '2027-01-01T10:15:25Z..12:45:25Z (+/-90s tolerance, waived KNOWN_STALL_GAPS slots '
    'excluded), then, pre-authorized by main.track4-gate-pregate-coverage-ruling-2026-12-31 '
    'and docs/rewrite-track4-lift-day-operator-guide.md sec 1, this 12:45Z tick itself '
    'appends one zero-LLM metrics-v2-shadow catch-up row per missing slot before '
    '2027-01-01T13:04:05Z with the gap-safe explicit --now form (the same mechanism as the 5 '
    'prior catch-up rows; a manual python3 -m scheduler_job run is not a '
    'restart/update/merge/deploy): `cd /home/user/projects/agents && python3 -m '
    'system.agentsctl.scheduler_job --home /home/user/projects/agents --job metrics-v2-shadow'
    ' --schedule-id sched_metrics_v2_shadow --slot <missed slot dispatch :19 ts> --now '
    '<missed nominal slot + 25s>`, e.g. a missed 11:30 slot -> `--slot 2027-01-01T11:30:19Z '
    '--now 2027-01-01T11:30:50Z` (the explicit --now stamps the row inside the missed slot '
    'gap so gap_ok stays true with max_unwaived_gap_seconds<=1800). Then re-run `./agentsctl '
    'track4 onweek --json` (exits 1 before 2027-01-01T13:04:05Z by design; judge only the '
    'JSON fields) and confirm rows rose by one per appended row and gap_ok=true with '
    'max_unwaived_gap_seconds<=1800. Then report to main IMMEDIATELY via next_actions (type '
    "report, subject 'Track 4 pre-closeout 12:45Z check: metrics_v2 rows=<N> last=<ts> "
    "CLEAN|CAUGHT-UP|MISS') whether clean, caught-up or a miss. Include before/after rows, "
    'each appended catch-up ts, last_ts, errors, differences, '
    'gap_ok/first_ok/last_ok/rows_ok, drift list, the exact missed slot ts(s) if any, '
    'remaining slot count (1: 13:00:25Z), attainable final rows (660 if clean or caught up '
    'in-window; 659 if a slot was missed and no catch-up row could be appended before '
    '13:04:05Z), sched_metrics_v2_shadow last_run/next_run and the last row ts/matched/flag, '
    'and the proposed ruling: on rows=659 clean no action is needed (the 13:15Z gate should '
    'report 660 rows and drift=[]); on rows<=658 name the missing slots and report each '
    'appended catch-up ts with the re-run rows and gap_ok=true '
    '(max_unwaived_gap_seconds<=1800), which makes the 13:15Z gate report 660 rows and '
    'drift=[]; if a catch-up cannot be appended in-window, report MISS with the exact ledger '
    "for main's pre-drafted literal-659 waiver ruling (drift exactly "
    "['canary_coverage_low:metrics_v2'], gap_ok=true with max_unwaived_gap_seconds<=1800). Do"
    ' not edit copilot.env or any flag, do not run agentsctl update/restart/merge/deploy, do '
    'not open a PR. Finish done with the report enqueued (needs_input only if track4 onweek '
    'or the metrics_v2 ledger cannot be read).'
)

PRECLOSEOUT_1302_BODY = (
    'Track 4 metrics_v2 final in-window coverage check with pre-authorized catch-up '
    '(2027-01-01T13:02Z one-shot, schedule id sched_track4_precloseout_1302). The fixed '
    'canary window 2026-12-25T13:04:05Z..2027-01-01T13:04:05Z is zero-slack for metrics_v2 '
    '(CANARY_MIN_ROWS=660); the last in-window slot is 13:00:25Z (dispatch 13:00:19Z, row '
    'lands ~13:00:25Z). The window closes at 2027-01-01T13:04:05Z, about 2 minutes after this'
    ' tick fires, so act fast and in order. Step 1 (immediately): run `./agentsctl track4 '
    'onweek --json` (exits 1 before 13:04:05Z by design; judge only the JSON fields). '
    'Expected: canaries.metrics_v2.coverage.rows == 660, last_ts at/near '
    '2027-01-01T13:00:25Z, errors == 0, differences == 0, gap_ok/first_ok/last_ok true, '
    'panel_static_v2 ok. Also inspect the last row of runtime/usage/shadow/metrics_v2.jsonl: '
    'ts at/near 13:00:25Z, check=metrics_v2, flag=on, matched=true, no error field; and '
    '`./agentsctl schedules --json` for sched_metrics_v2_shadow enabled with last_run '
    '2027-01-01T13:00:19Z and next_run 2027-01-01T13:15:19Z. Step 2 (pre-authorized '
    'remediation, ONLY if the 13:00:25Z row has NOT landed by this check: coverage.rows <= '
    '659 or the last row ts is before 13:00:00Z): main pre-authorizes appending one manual '
    'catch-up row with the zero-LLM metrics-v2-shadow job, the same mechanism as the 5 prior '
    'catch-up rows. Run it IMMEDIATELY, before window_end 13:04:05Z, from the org root: `cd '
    '/home/user/projects/agents && python3 -m system.agentsctl.scheduler_job --home '
    '/home/user/projects/agents --job metrics-v2-shadow --schedule-id sched_metrics_v2_shadow'
    ' --slot 2027-01-01T13:00:19Z` (takes ~6s idle; it appends one flag=on matched=true row '
    'at the current in-window ts to runtime/usage/shadow/metrics_v2.jsonl and audits '
    'schedule.job). If the run is late enough that the 12:45:25Z->run-ts gap would exceed '
    '1800s (a plain run-ts stamp can no longer repair gap_ok), add the gap-safe explicit '
    '--now fallback aligned with main.track4-gate-pregate-coverage-ruling-2026-12-31 and '
    'docs/rewrite-track4-lift-day-operator-guide.md sec 2: `cd /home/user/projects/agents && '
    'python3 -m system.agentsctl.scheduler_job --home /home/user/projects/agents --job '
    'metrics-v2-shadow --schedule-id sched_metrics_v2_shadow --slot 2027-01-01T13:00:19Z '
    '--now 2027-01-01T13:00:50Z` (--now stamps the row at the missed nominal slot 13:00:25Z +'
    ' 25s inside the gap, splitting it into two <=15m pairs). Then re-run `./agentsctl track4'
    ' onweek --json` and confirm coverage.rows == 660, last_ts within the window at/near '
    '13:00:25Z (or the explicit --now ts), errors == 0, differences == 0, gap_ok=true with '
    'max_unwaived_gap_seconds<=1800, gap_ok/first_ok/last_ok true, and the new row has '
    'matched=true, flag=on, no error. Step 3: report to main IMMEDIATELY via next_actions '
    "(type report, subject 'Track 4 final in-window check 13:02Z: metrics_v2 rows=<N> "
    "last=<ts> CLEAN|CAUGHT-UP|MISS') with rows, last_ts, errors, differences, "
    'gap_ok/first_ok/last_ok, drift list, whether a catch-up row was appended (and its ts, '
    'including the --now fallback when used), sched_metrics_v2_shadow last_run/next_run, and '
    'the proposed ruling: if rows == 660 clean (or caught up in-window, gap_ok=true with '
    'max_unwaived_gap_seconds<=1800), the 13:15Z gate report is expected to show metrics_v2 '
    'coverage 660 >= min_rows 660 and drift=[] (green G2); if the 13:00:25Z row is missing '
    'and the catch-up could NOT be appended before 13:04:05Z, report the exact final ledger '
    "(rows, last_ts, drift) for main's pre-drafted literal-659 waiver ruling: drift exactly "
    "['canary_coverage_low:metrics_v2'], all five v2 flags on, env post_closeout, "
    'panel_static_v2 ok. Do not edit copilot.env or any flag; do not restart, update, merge '
    'or deploy (the window is still open until 13:04:05Z); do not open a PR. Finish done with'
    ' the report enqueued (needs_input only if the ledger cannot be read or the catch-up run '
    'fails).'
)

PRECLOSEOUT_SLEEP_COMMAND = (
    'python3 -c "import time,datetime; t=datetime.datetime(2027,1,1,12,45,50,'
    'tzinfo=datetime.timezone.utc); time.sleep(max(0.0,(t-datetime.datetime.now('
    'datetime.timezone.utc)).total_seconds()))"'
)
PRECLOSEOUT_TRACK4_COMMAND = "./agentsctl track4 onweek --json"
PRECLOSEOUT_SCHEDULES_COMMAND = "./agentsctl schedules --json"
PRECLOSEOUT_CATCHUP_COMMAND = (
    "cd /home/user/projects/agents && python3 -m system.agentsctl.scheduler_job "
    "--home /home/user/projects/agents --job metrics-v2-shadow "
    "--schedule-id sched_metrics_v2_shadow --slot 2027-01-01T13:00:19Z"
)
PRECLOSEOUT_GAP_SAFE_CATCHUP_1245_COMMAND = (
    'cd /home/user/projects/agents && python3 -m system.agentsctl.scheduler_job --home /home/user/projects/agents --job metrics-v2-shadow --schedule-id sched_metrics_v2_shadow --slot <missed slot dispatch :19 ts> --now <missed nominal slot + 25s>'
)
PRECLOSEOUT_GAP_SAFE_CATCHUP_1245_EXAMPLE = (
    '--slot 2027-01-01T11:30:19Z --now 2027-01-01T11:30:50Z'
)
PRECLOSEOUT_GAP_SAFE_CATCHUP_1302_NOW_COMMAND = (
    'cd /home/user/projects/agents && python3 -m system.agentsctl.scheduler_job --home /home/user/projects/agents --job metrics-v2-shadow --schedule-id sched_metrics_v2_shadow --slot 2027-01-01T13:00:19Z --now 2027-01-01T13:00:50Z'
)

PRECLOSEOUT_GUARD = (
    'python3 -c "import datetime,sys; sys.exit(0 if datetime.datetime.now('
    'datetime.timezone.utc).date()==datetime.date(2027,1,1) else 1)"'
)

CHECKOUT_DRIFT_EXCEPTION = (
    "agentsctl.checkout_guard.CheckoutDriftError: shared checkout "
    "/home/user/projects/agents is 1 commit(s) behind origin/main "
    "(7a86a19..45d614a). Fix: git merge --ff-only origin/main "
    "(or ./agentsctl update). Set AGENTS_BOOTSTRAP_CHECKOUT_GUARD=0 "
    "to start anyway."
)
#: One observed bootstrap failure at 2026-12-29T01:01:55Z: a chained pair of
#: ``Traceback`` blocks (inner assert_on_main cause + outer bootstrap), both
#: carrying the exact CheckoutDriftError signature (live supervisor.log
#: lines 310872-310989 hold five such pairs = 10 Traceback lines).
WAIVED_BOOTSTRAP_TRACEBACK_PAIR = (
    "Traceback (most recent call last):\n"
    '  File "/home/user/projects/agents/runtime/releases/current/system/agentsctl/supervisor.py", line 231, in bootstrap\n'
    "    checkout_guard.assert_on_main(self.settings)\n"
    '  File "/home/user/projects/agents/runtime/releases/current/system/agentsctl/checkout_guard.py", line 204, in assert_on_main\n'
    "    raise CheckoutDriftError(\n"
    f"{CHECKOUT_DRIFT_EXCEPTION}\n"
    "\n"
    "The above exception was the direct cause of the following exception:\n"
    "\n"
    "Traceback (most recent call last):\n"
    '  File "<frozen runpy>", line 198, in _run_module_as_main\n'
    '  File "<frozen runpy>", line 88, in _run_code\n'
    '  File "/home/user/projects/agents/runtime/releases/current/system/agentsctl/cli.py", line 12505, in <module>\n'
    "    raise SystemExit(main())\n"
    '  File "/home/user/projects/agents/runtime/releases/current/system/agentsctl/cli.py", line 12496, in main\n'
    "    return args.func(args)\n"
    '  File "/home/user/projects/agents/runtime/releases/current/system/agentsctl/cli.py", line 10348, in cmd_daemon\n'
    "    supervisor.run_forever()\n"
    '  File "/home/user/projects/agents/runtime/releases/current/system/agentsctl/supervisor.py", line 1223, in run_forever\n'
    "    conn = self.bootstrap()\n"
    '  File "/home/user/projects/agents/runtime/releases/current/system/agentsctl/supervisor.py", line 249, in bootstrap\n'
    "    raise checkout_guard.CheckoutDriftError(\n"
    f"{CHECKOUT_DRIFT_EXCEPTION}\n"
    "Bootstrap checkout repair skipped: 1 uncommitted code path(s): artifacts/; refusing to move the checkout\n"
)

EXPANSION_SCHEDULE = {
    "id": "sched_expansion_week_verify",
    "agent": "ops",
    "cron": "30 3 31 12 *",
    "tz": "UTC",
    "location": "home",
    "outside_window": True,
    "enabled": True,
    "type": "task",
    "priority": "normal",
    "subject": "Track 3 phase 6 expansion-profile one-week shadow close-out (2026-12-31T03:30Z)",
    "guard": (
        "python3 -c \"import datetime,sys; sys.exit(0 if "
        "datetime.datetime.now(datetime.timezone.utc).date()==datetime.date(2026,12,31) else 1)\""
    ),
}

REAUDIT_SCHEDULE = {
    "id": "sched_track4_retirement_reaudit",
    "agent": "ops",
    "cron": "15 13 15 1 *",
    "tz": "UTC",
    "location": "home",
    "outside_window": True,
    "enabled": True,
    "type": "task",
    "priority": "normal",
    "subject": "Track 4 G6 deferred retirement re-audit (2027-01-15T13:15Z)",
}


class Track4OnWeekFixture(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name)
        self.config = self.home / "system" / "config"
        self.config.mkdir(parents=True)
        self.docs = self.home / "docs"
        self.docs.mkdir(parents=True)
        self.shadow_dir = self.home / "runtime" / "usage" / "shadow"
        self.shadow_dir.mkdir(parents=True)
        self.log_dir = self.home / "runtime" / "logs"
        self.log_dir.mkdir(parents=True)
        self.supervisor_log = self.log_dir / "supervisor.log"
        self.supervisor_log.write_text(
            "[2026-12-25T12:58:00Z] supervisor pre-flip line\n"
            "[2026-12-25T13:04:05Z] supervisor started: pid=1, build=fixture\n",
            encoding="utf-8",
        )
        self.process_record = self.home / "runtime" / "process.json"
        self.process_record.write_text(
            json.dumps(
                {
                    "pid": 1001,
                    "build": "c74a0c7",
                    "release": "c74a0c7f834c7290ae2ca712102ff0a418098378",
                    "started_at": "2026-12-29T00:03:39Z",
                }
            ),
            encoding="utf-8",
        )
        self.web_record = self.home / "runtime" / "web.json"
        self.web_record.write_text(
            json.dumps(
                {
                    "pid": 1002,
                    "build": "c74a0c7",
                    "started_at": "2026-12-29T00:03:38Z",
                }
            ),
            encoding="utf-8",
        )

        self.env_path = self.home / "copilot.env"
        self.env_path.write_text(ENV_LINES, encoding="utf-8")
        self.env_sha = hashlib.sha256(self.env_path.read_bytes()).hexdigest()
        patcher = mock.patch.object(
            track4_onweek, "EXPECTED_ENV_SHA256", self.env_sha
        )
        patcher.start()
        self.addCleanup(patcher.stop)

        (self.config / "schedules.json").write_text(
            json.dumps([EXPANSION_SCHEDULE]), encoding="utf-8"
        )
        (self.config / "org.json").write_text(
            json.dumps(
                {
                    "agents": {"main": {"role": "Chief of Staff"}, "ops": {"role": "ops"}},
                    "projects": {},
                    "schedules": [],
                }
            ),
            encoding="utf-8",
        )
        (self.shadow_dir / "expansion_profile.window.json").write_text(
            json.dumps(
                {
                    "profile": "track3-expansion-2026-12",
                    "since": "2026-12-24T03:15:00Z",
                    "until": "2026-12-31T03:15:00Z",
                }
            ),
            encoding="utf-8",
        )
        self._write_doc(pending=True)
        self._write_canary(
            "metrics_v2",
            [
                {"ts": "2026-12-25T13:00:25Z", "flag": "off", "matched": True},
                {"ts": "2026-12-25T13:15:25Z", "flag": "on", "matched": True},
                {"ts": "2026-12-25T13:30:25Z", "flag": "on", "matched": True},
            ],
        )
        self._write_canary(
            "panel_static_v2",
            [
                {"ts": "2026-12-25T13:01:25Z", "flag": "off", "matched": True},
                {"ts": "2026-12-25T13:16:25Z", "flag": "on", "matched": True},
                {"ts": "2026-12-25T13:31:25Z", "flag": "on", "matched": True},
            ],
        )
        self._write_shadow(
            "guard_engine_v2",
            [{"ts": "2026-12-25T13:03:34Z", "matched": True}],
        )
        self._write_shadow(
            "prompt_builder_v2",
            [{"ts": "2026-12-25T12:47:38Z", "matched": True}],
        )
        self._write_shadow(
            "runner_stages_v2",
            [{"ts": "2026-12-25T13:03:55Z", "matched": True}],
        )

    def _write_full_week(
        self, stage: str, *, start: str, end: str, until: str | None = None
    ) -> None:
        """Write the 660+ 15m-cadence rows the gate needs for a full week.

        15m cadence from start+20m (inside the 30m edge tolerance) through
        `until` (default `end`, the window end); at least 660 rows, max gap
        15m. Before the window end the rows are compressed into the elapsed
        period so every test that runs early still has 660 rows.
        """
        start_dt = datetime.fromisoformat(start.replace("Z", "+00:00"))
        last_dt = datetime.fromisoformat((until or end).replace("Z", "+00:00"))
        first = start_dt + timedelta(minutes=20)
        total = int((last_dt - first).total_seconds() // 900) + 1
        if total >= 660:
            stamps = [first + timedelta(minutes=15) * i for i in range(total)]
        else:
            step = (last_dt - first) / 659
            stamps = [first + step * i for i in range(660)]
        rows = [
            {"ts": moment.strftime("%Y-%m-%dT%H:%M:%SZ"), "flag": "on", "matched": True}
            for moment in stamps
        ]
        self._write_canary(stage, rows)

    def _write_doc(self, *, pending: bool) -> None:
        after_row = (
            "**After row: pending** until the window ends."
            if pending
            else "After row: baseline 0/0 vs expansion 0/0 recorded."
        )
        (self.docs / "behaviour-contract.md").write_text(
            "# Contract\n\n## 6. Schedules\n\n"
            f"## 14. Limits, spend and provider\n\n{after_row}\n",
            encoding="utf-8",
        )
        (self.docs / "rewrite-retirement-audit.md").write_text(
            "# Retirement audit\n\n"
            "Refreshed 2026-12-31T03:30:00Z\n\n"
            "### G6 deferral decision (2026-12-28)\n\n"
            "Shared memory fact `rewrite.g6.deferral-2026-12-28` (owner `main`) "
            "defers the retirement PR removing the five v2 router flags; "
            "re-audit 2027-01-15T13:15Z; scheduled as one-shot "
            "`sched_track4_retirement_reaudit` (cron `15 13 15 1 *` UTC).\n",
            encoding="utf-8",
        )
        (self.docs / "rewrite-si-loop-readiness-audit.md").write_text(
            "# SI loop readiness audit\n\n"
            "Refreshed 2026-12-31T03:30:00Z\n\n"
            "| AGENTS_EXPANSION_PROFILE | expansion comparison recorded at close-out |\n",
            encoding="utf-8",
        )

    def _write_canary(self, stage: str, rows: list[dict]) -> None:
        path = self.shadow_dir / f"{stage}.jsonl"
        path.write_text(
            "".join(json.dumps({"stage": stage, **row}) + "\n" for row in rows),
            encoding="utf-8",
        )

    def _append_row(self, stage: str, row: dict) -> None:
        path = self.shadow_dir / f"{stage}.jsonl"
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"stage": stage, **row}) + "\n")

    def _write_shadow(self, stage: str, rows: list[dict]) -> None:
        path = self.shadow_dir / f"{stage}.jsonl"
        path.write_text(
            "".join(json.dumps({"stage": stage, **row}) + "\n" for row in rows),
            encoding="utf-8",
        )

    def _write_expansion_rows(self, rows: list[dict]) -> None:
        self._write_shadow("expansion_profile", rows)

    def _write_expansion_run(
        self,
        *,
        ts: str = "2026-12-25T13:00:00Z",
        profile: str = "track3-expansion-2026-12",
        run_id: str = "run_fixture",
    ) -> None:
        self._append_row(
            "expansion_profile",
            {
                "profile": profile,
                "run_id": run_id,
                "status": "completed",
                "completed": True,
                "failed": False,
                "usd": 0.0,
                "tokens_total": 0,
                "ts": ts,
            },
        )

    def _write_fallback(self, rows: list[dict]) -> None:
        path = self.shadow_dir / "router_fallback.jsonl"
        path.write_text(
            "".join(
                json.dumps({"stage": "router_fallback", **row}) + "\n" for row in rows
            ),
            encoding="utf-8",
        )

    def _append_supervisor(self, iso: str) -> None:
        if self.supervisor_log.is_file():
            with self.supervisor_log.open("a", encoding="utf-8") as handle:
                handle.write(f"[{iso}] supervisor heartbeat: pid=1\n")

    def _verify(self, iso: str, *, fresh_supervisor: bool = True, **kwargs) -> dict:
        now = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        if fresh_supervisor:
            self._append_supervisor(iso)
        return track4_onweek.verify(self.home, now=now, **kwargs)

    def _full_week(self, *, until: str | None = None) -> None:
        self._write_full_week(
            "metrics_v2",
            start="2026-12-25T13:04:05Z",
            end="2027-01-01T13:04:05Z",
            until=until,
        )
        self._write_full_week(
            "panel_static_v2",
            start="2026-12-25T13:04:03Z",
            end="2027-01-01T13:04:03Z",
            until=until,
        )

    def _full_week_before_closeout(self) -> None:
        """660 rows per stage in a window that ends before the close-out."""
        self._full_week(until="2026-12-30T23:00:00Z")

    def _write_env_without_profile(self) -> str:
        """Remove the AGENTS_EXPANSION_PROFILE line and return the new sha."""
        self.env_path.write_text(POST_CLOSEOUT_ENV_LINES, encoding="utf-8")
        return hashlib.sha256(self.env_path.read_bytes()).hexdigest()

    def _enter_post_closeout(self) -> str:
        """Model the post-2026-12-31T03:30Z env: profile line gone, sha patched."""
        post_sha = self._write_env_without_profile()
        patcher = mock.patch.object(
            track4_onweek, "POST_CLOSEOUT_ENV_SHA256", post_sha
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        return post_sha

    def _write_env_post_retirement(self) -> str:
        """Remove the five v2 flag lines (and profile) and return the new sha."""
        self.env_path.write_text(POST_RETIREMENT_ENV_LINES, encoding="utf-8")
        return hashlib.sha256(self.env_path.read_bytes()).hexdigest()

    def _enter_post_retirement(self) -> str:
        """Model the post-retirement env: five flags gone, sha patched."""
        post_sha = self._write_env_post_retirement()
        patcher = mock.patch.object(
            track4_onweek, "POST_RETIREMENT_ENV_SHA256", post_sha
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        return post_sha


class Track4OnWeekVerifyTests(Track4OnWeekFixture):
    def test_health_check_before_eligibility_is_clean_but_not_ok(self) -> None:
        self._full_week_before_closeout()
        report = self._verify("2026-12-30T23:00:00Z")
        self.assertFalse(report["ok"])
        self.assertFalse(report["eligible"])
        self.assertFalse(report["flags_eligible"])
        self.assertFalse(report["clock_eligible"])
        self.assertEqual(report["drift"], [])
        self.assertTrue(report["env"]["sha256_ok"])
        self.assertTrue(all(item["on"] for item in report["env"]["flags"].values()))
        self.assertTrue(all(not item["eligible"] for item in report["env"]["flags"].values()))
        self.assertTrue(all(item["ok"] for item in report["canaries"].values()))
        self.assertTrue(all(item["static"] for item in report["shadow_static"].values()))
        self.assertEqual(report["expansion"]["status"], "pending")
        self.assertFalse(report["expansion"]["satisfied"])
        text = json.dumps(report)
        self.assertNotIn("fixture task", text)

    def test_eligibility_boundaries_per_flag_and_retirement_ok(self) -> None:
        self._write_doc(pending=False)
        self._full_week()
        self._enter_post_closeout()
        before = self._verify("2027-01-01T13:04:02Z")
        self.assertFalse(before["clock_eligible"])
        self.assertFalse(before["env"]["flags"]["AGENTS_PANEL_STATIC_V2"]["clock_eligible"])
        panel_only = self._verify("2027-01-01T13:04:03Z")
        self.assertTrue(panel_only["env"]["flags"]["AGENTS_PANEL_STATIC_V2"]["eligible"])
        self.assertFalse(panel_only["env"]["flags"]["AGENTS_GUARD_ENGINE_V2"]["eligible"])
        self.assertFalse(panel_only["flags_eligible"])
        self.assertFalse(panel_only["ok"])
        at_gate = self._verify("2027-01-01T13:04:05Z")
        self.assertTrue(at_gate["flags_eligible"])
        self.assertTrue(at_gate["clock_eligible"])
        self.assertEqual(at_gate["drift"], [])
        self.assertEqual(at_gate["expansion"]["status"], "verified")
        self.assertTrue(at_gate["ok"])
        self.assertTrue(at_gate["eligible"])
        for info in at_gate["env"]["flags"].values():
            self.assertTrue(info["eligible"])
            self.assertEqual(info["seconds_to_eligible"], 0)

    def test_flag_rollback_and_env_hash_mismatch_are_drift(self) -> None:
        self._write_doc(pending=False)
        self._full_week()
        self._enter_post_closeout()
        self.env_path.write_text(
            POST_CLOSEOUT_ENV_LINES.replace(
                "AGENTS_GUARD_ENGINE_V2=on", "AGENTS_GUARD_ENGINE_V2=shadow"
            ),
            encoding="utf-8",
        )
        new_sha = hashlib.sha256(self.env_path.read_bytes()).hexdigest()
        with mock.patch.object(track4_onweek, "POST_CLOSEOUT_ENV_SHA256", new_sha):
            report = self._verify("2027-01-01T13:15:00Z")
        self.assertFalse(report["ok"])
        self.assertIn("flag_not_on:AGENTS_GUARD_ENGINE_V2", report["drift"])
        self.assertFalse(report["env"]["flags"]["AGENTS_GUARD_ENGINE_V2"]["on"])
        self.assertFalse(report["env"]["flags"]["AGENTS_GUARD_ENGINE_V2"]["eligible"])
        report = self._verify("2027-01-01T13:15:00Z")
        self.assertIn("copilot_env_sha_mismatch", report["drift"])
        self.assertFalse(report["env"]["sha256_ok"])
        self.assertFalse(report["ok"])

    def test_canary_mismatch_error_or_flag_off_post_flip_is_drift(self) -> None:
        self._write_doc(pending=False)
        self._full_week()
        self._enter_post_closeout()
        self._append_row(
            "metrics_v2",
            {"ts": "2026-12-25T14:00:25Z", "flag": "on", "matched": False},
        )
        report = self._verify("2027-01-01T13:15:00Z")
        self.assertIn("canary_unmatched:metrics_v2", report["drift"])
        self.assertFalse(report["canaries"]["metrics_v2"]["ok"])

        self._full_week()
        self._append_row(
            "metrics_v2",
            {"ts": "2026-12-25T14:00:25Z", "flag": "on", "matched": True, "error": "RuntimeError"},
        )
        report = self._verify("2027-01-01T13:15:00Z")
        self.assertIn("canary_error:metrics_v2", report["drift"])
        self.assertFalse(report["ok"])

        self._full_week()
        self._append_row(
            "panel_static_v2",
            {"ts": "2026-12-25T14:00:25Z", "flag": "off", "matched": True},
        )
        report = self._verify("2027-01-01T13:15:00Z")
        self.assertIn("canary_flag_not_on:panel_static_v2", report["drift"])
        self.assertEqual(
            report["canaries"]["panel_static_v2"]["flag_modes"],
            {"on": report["canaries"]["panel_static_v2"]["post_flip_rows"] - 1, "off": 1},
        )
        self.assertFalse(report["ok"])

    def test_exact_metrics_v2_false_positive_rows_are_waived(self) -> None:
        self._write_doc(pending=False)
        self._full_week()
        self._enter_post_closeout()
        self._append_row(
            "metrics_v2",
            {
                "ts": "2026-12-27T23:27:28Z",
                "flag": "on",
                "matched": False,
                "error": "LockTimeoutError",
                "changed_blocks": [],
            },
        )
        self._append_row(
            "metrics_v2",
            {
                "ts": "2026-12-28T05:00:25Z",
                "flag": "on",
                "matched": False,
                "changed_blocks": ["cost_per_merge", "deliverables"],
            },
        )
        report = self._verify("2027-01-01T13:15:00Z")
        self.assertNotIn("canary_unmatched:metrics_v2", report["drift"])
        self.assertNotIn("canary_error:metrics_v2", report["drift"])
        self.assertEqual(
            report["canaries"]["metrics_v2"]["waived_rows"],
            ["2026-12-27T23:27:28Z", "2026-12-28T05:00:25Z"],
        )
        self.assertTrue(report["canaries"]["metrics_v2"]["ok"])
        # Only the exact observed signature is waived: a different error class
        # or changed_blocks at the same timestamp still reports drift.
        self._full_week()
        self._append_row(
            "metrics_v2",
            {
                "ts": "2026-12-27T23:27:28Z",
                "flag": "on",
                "matched": False,
                "error": "RuntimeError",
                "changed_blocks": [],
            },
        )
        report = self._verify("2027-01-01T13:15:00Z")
        self.assertIn("canary_unmatched:metrics_v2", report["drift"])
        self.assertIn("canary_error:metrics_v2", report["drift"])
        self.assertEqual(report["canaries"]["metrics_v2"]["waived_rows"], [])
        self.assertFalse(report["canaries"]["metrics_v2"]["ok"])

    def _append_panel_false_positive_row(self, ts: str, **overrides) -> None:
        row = {
            "ts": ts,
            "flag": "on",
            "matched": False,
            "differences": ["script"],
        }
        row.update(overrides)
        self._append_row("panel_static_v2", row)

    def test_exact_panel_static_v2_false_positive_rows_are_waived(self) -> None:
        self._write_doc(pending=False)
        self._full_week()
        self._enter_post_closeout()
        for ts in track4_onweek.PANEL_STATIC_V2_WAIVED_TS:
            self._append_panel_false_positive_row(ts)
        report = self._verify("2027-01-01T13:15:00Z")
        self.assertNotIn("canary_unmatched:panel_static_v2", report["drift"])
        self.assertNotIn("canary_differences:panel_static_v2", report["drift"])
        canary = report["canaries"]["panel_static_v2"]
        self.assertEqual(
            canary["waived_rows"], sorted(track4_onweek.PANEL_STATIC_V2_WAIVED_TS)
        )
        self.assertEqual(len(canary["waived_rows"]), 8)
        self.assertEqual(canary["differences"], 0)
        self.assertEqual(canary["matched_rate"], 1.0)
        self.assertTrue(canary["ok"])

        # A different signature or timestamp is not waived and still drifts.
        self._full_week()
        self._append_panel_false_positive_row(
            "2026-12-28T16:16:25Z", differences=["script", "route"]
        )
        self._append_panel_false_positive_row(
            "2026-12-28T16:17:25Z", differences=["script"]
        )
        report = self._verify("2027-01-01T13:15:00Z")
        self.assertIn("canary_unmatched:panel_static_v2", report["drift"])
        self.assertIn("canary_differences:panel_static_v2", report["drift"])
        self.assertEqual(report["canaries"]["panel_static_v2"]["waived_rows"], [])
        self.assertFalse(report["canaries"]["panel_static_v2"]["ok"])

        # metrics_v2 waivers still match after the matcher change.
        self._full_week()
        self._append_row(
            "metrics_v2",
            {
                "ts": "2026-12-27T23:27:28Z",
                "flag": "on",
                "matched": False,
                "error": "LockTimeoutError",
                "changed_blocks": [],
            },
        )
        self._append_row(
            "metrics_v2",
            {
                "ts": "2026-12-28T05:00:25Z",
                "flag": "on",
                "matched": False,
                "changed_blocks": ["cost_per_merge", "deliverables"],
            },
        )
        report = self._verify("2027-01-01T13:15:00Z")
        self.assertEqual(
            report["canaries"]["metrics_v2"]["waived_rows"],
            ["2026-12-27T23:27:28Z", "2026-12-28T05:00:25Z"],
        )
        self.assertTrue(report["canaries"]["metrics_v2"]["ok"])

    def test_shadow_log_static_requires_no_post_flip_rows(self) -> None:
        self._write_doc(pending=False)
        self._full_week()
        self._enter_post_closeout()
        self._append_row(
            "guard_engine_v2",
            {"ts": "2026-12-26T00:00:00Z", "matched": True},
        )
        report = self._verify("2027-01-01T13:15:00Z")
        self.assertIn("shadow_not_static:guard_engine_v2", report["drift"])
        self.assertFalse(report["shadow_static"]["guard_engine_v2"]["static"])
        self.assertEqual(report["shadow_static"]["guard_engine_v2"]["after_flip_rows"], 1)
        self.assertFalse(report["ok"])

    def test_post_flip_router_fallback_row_is_drift_without_payload_text(self) -> None:
        self._full_week_before_closeout()
        self._write_fallback(
            [
                {
                    "ts": "2026-12-25T14:00:00Z",
                    "event": "on_fallback",
                    "router": "guard_router",
                    "shadow_stage": "guard_engine_v2",
                    "error": "SECRET_ERROR_TEXT",
                    "agent": "SECRET_AGENT_TEXT",
                    "message_id": "SECRET_MESSAGE_TEXT",
                    "run_id": "SECRET_RUN_TEXT",
                }
            ]
        )
        report = self._verify("2026-12-30T23:00:00Z")
        self.assertIn("router_fallback:1", report["drift"])
        self.assertEqual(report["fallback"]["rows"], 1)
        self.assertEqual(report["fallback"]["rows_since_flip"], 1)
        self.assertTrue(report["fallback"]["present"])
        self.assertFalse(report["fallback"]["ok"])
        self.assertFalse(report["ok"])
        self.assertEqual(
            set(report["fallback"]),
            {
                "stage",
                "log",
                "present",
                "rows",
                "rows_since_flip",
                "undated_rows",
                "malformed_lines",
                "window_start",
                "last_ts",
                "sha256",
                "ok",
            },
        )
        text = json.dumps(report)
        for payload in (
            "SECRET_ERROR_TEXT",
            "SECRET_AGENT_TEXT",
            "SECRET_MESSAGE_TEXT",
            "SECRET_RUN_TEXT",
            "guard_router",
        ):
            self.assertNotIn(payload, text)

    def test_pre_flip_router_fallback_row_is_ignored(self) -> None:
        self._full_week_before_closeout()
        self._write_fallback(
            [
                {
                    "ts": "2026-12-25T13:04:04Z",
                    "event": "on_fallback",
                    "router": "guard_router",
                    "error": "OldError",
                }
            ]
        )
        report = self._verify("2026-12-30T23:00:00Z")
        self.assertEqual(report["drift"], [])
        self.assertEqual(report["fallback"]["rows"], 1)
        self.assertEqual(report["fallback"]["rows_since_flip"], 0)
        self.assertTrue(report["fallback"]["ok"])

    def test_post_flip_supervisor_traceback_is_drift(self) -> None:
        self._full_week_before_closeout()
        with self.supervisor_log.open("a", encoding="utf-8") as handle:
            handle.write("[2026-12-26T03:00:00Z] Traceback (most recent call last):\n")
            handle.write("  RuntimeError: SECRET_TRACEBACK_TEXT\n")
        report = self._verify("2026-12-30T23:00:00Z")
        self.assertIn("supervisor_traceback:1", report["drift"])
        supervisor = report["supervisor"]
        self.assertEqual(supervisor["tracebacks_since_flip"], 1)
        self.assertEqual(supervisor["first_ts"], "2026-12-25T13:04:05Z")
        self.assertEqual(supervisor["last_ts"], "2026-12-30T23:00:00Z")
        self.assertGreater(supervisor["lines_scanned"], 0)
        self.assertGreater(supervisor["bytes_scanned"], 0)
        self.assertEqual(len(supervisor["sha256"]), 64)
        self.assertFalse(supervisor["ok"])
        self.assertFalse(report["ok"])
        text = json.dumps(report)
        self.assertNotIn("Traceback (most recent call last)", text)
        self.assertNotIn("SECRET_TRACEBACK_TEXT", text)

    def test_pre_flip_supervisor_traceback_is_ignored(self) -> None:
        self._full_week_before_closeout()
        self.supervisor_log.write_text(
            "[2026-12-25T13:04:04Z] Traceback (most recent call last):\n"
            "  RuntimeError: preflip\n"
            "[2026-12-25T13:04:05Z] supervisor started\n",
            encoding="utf-8",
        )
        report = self._verify("2026-12-30T23:00:00Z")
        self.assertEqual(report["drift"], [])
        self.assertEqual(report["supervisor"]["tracebacks_since_flip"], 0)
        self.assertTrue(report["supervisor"]["ok"])

    def test_waived_bootstrap_tracebacks_are_counted_and_excluded_from_drift(self) -> None:
        self._full_week_before_closeout()
        with self.supervisor_log.open("a", encoding="utf-8") as handle:
            handle.write(
                "[2026-12-29T01:01:55Z] supervisor stopping; waiting for running agents\n"
            )
            for _ in range(5):
                handle.write(WAIVED_BOOTSTRAP_TRACEBACK_PAIR)
            handle.write("[2026-12-29T01:10:43Z] supervisor started: pid=2, build=45d614a\n")
        report = self._verify("2026-12-30T23:00:00Z")
        self.assertEqual(report["drift"], [])
        supervisor = report["supervisor"]
        self.assertEqual(supervisor["tracebacks_since_flip"], 10)
        self.assertEqual(supervisor["tracebacks_waived"], 10)
        self.assertEqual(supervisor["tracebacks_effective"], 0)
        self.assertTrue(supervisor["ok"])
        self.assertEqual(supervisor["first_ts"], "2026-12-25T13:04:05Z")
        self.assertEqual(supervisor["last_ts"], "2026-12-30T23:00:00Z")

    def test_unwaived_traceback_after_waived_tracebacks_is_drift(self) -> None:
        self._full_week_before_closeout()
        with self.supervisor_log.open("a", encoding="utf-8") as handle:
            handle.write(
                "[2026-12-29T01:01:55Z] supervisor stopping; waiting for running agents\n"
            )
            for _ in range(5):
                handle.write(WAIVED_BOOTSTRAP_TRACEBACK_PAIR)
            handle.write("[2026-12-29T01:10:43Z] Traceback (most recent call last):\n")
            handle.write("  RuntimeError: unwaived different timestamp\n")
        report = self._verify("2026-12-30T23:00:00Z")
        self.assertEqual(report["drift"], ["supervisor_traceback:1"])
        supervisor = report["supervisor"]
        self.assertEqual(supervisor["tracebacks_since_flip"], 11)
        self.assertEqual(supervisor["tracebacks_waived"], 10)
        self.assertEqual(supervisor["tracebacks_effective"], 1)
        self.assertFalse(supervisor["ok"])
        self.assertFalse(report["ok"])

    def test_same_timestamp_different_exception_is_not_waived(self) -> None:
        self._full_week_before_closeout()
        with self.supervisor_log.open("a", encoding="utf-8") as handle:
            handle.write(
                "[2026-12-29T01:01:55Z] supervisor stopping; waiting for running agents\n"
            )
            for _ in range(5):
                handle.write(WAIVED_BOOTSTRAP_TRACEBACK_PAIR)
            handle.write(
                "[2026-12-29T01:01:55Z] Traceback (most recent call last):\n"
                "  RuntimeError: unwaived different exception\n"
            )
        report = self._verify("2026-12-30T23:00:00Z")
        self.assertEqual(report["drift"], ["supervisor_traceback:1"])
        supervisor = report["supervisor"]
        self.assertEqual(supervisor["tracebacks_since_flip"], 11)
        self.assertEqual(supervisor["tracebacks_waived"], 10)
        self.assertEqual(supervisor["tracebacks_effective"], 1)
        self.assertFalse(supervisor["ok"])

    def test_pre_flip_waived_signature_traceback_remains_ignored(self) -> None:
        self._full_week_before_closeout()
        self.supervisor_log.write_text(
            "[2026-12-25T13:04:04Z] Traceback (most recent call last):\n"
            f"  {CHECKOUT_DRIFT_EXCEPTION}\n"
            "[2026-12-25T13:04:05Z] supervisor started\n",
            encoding="utf-8",
        )
        report = self._verify("2026-12-30T23:00:00Z")
        self.assertEqual(report["drift"], [])
        supervisor = report["supervisor"]
        self.assertEqual(supervisor["tracebacks_since_flip"], 0)
        self.assertEqual(supervisor["tracebacks_waived"], 0)
        self.assertEqual(supervisor["tracebacks_effective"], 0)
        self.assertTrue(supervisor["ok"])

    def test_missing_supervisor_log_is_drift(self) -> None:
        self._full_week_before_closeout()
        self.supervisor_log.unlink()
        report = self._verify("2026-12-30T23:00:00Z")
        self.assertEqual(report["drift"], ["supervisor_log_missing"])
        supervisor = report["supervisor"]
        self.assertFalse(supervisor["present"])
        self.assertEqual(supervisor["lines_scanned"], 0)
        self.assertEqual(supervisor["bytes_scanned"], 0)
        self.assertEqual(supervisor["sha256"], "")
        self.assertFalse(supervisor["ok"])
        self.assertFalse(report["ok"])

    def test_undated_router_fallback_row_is_drift(self) -> None:
        self._full_week_before_closeout()
        self._write_fallback(
            [
                {
                    "event": "on_fallback",
                    "router": "guard_router",
                    "error": "UndatedError",
                }
            ]
        )
        report = self._verify("2026-12-30T23:00:00Z")
        self.assertEqual(report["drift"], ["router_fallback_undated"])
        self.assertEqual(report["fallback"]["rows"], 1)
        self.assertEqual(report["fallback"]["rows_since_flip"], 0)
        self.assertEqual(report["fallback"]["undated_rows"], 1)
        self.assertFalse(report["fallback"]["ok"])
        self.assertNotIn("UndatedError", json.dumps(report))

    def test_expansion_closeout_dependency(self) -> None:
        self._full_week()
        self._enter_post_closeout()
        at_gate = self._verify("2027-01-01T13:15:00Z")
        self.assertIn("expansion_closeout_missing", at_gate["drift"])
        self.assertEqual(at_gate["expansion"]["status"], "missing")
        self.assertFalse(at_gate["expansion"]["satisfied"])
        self.assertFalse(at_gate["ok"])

        self._write_doc(pending=False)
        verified = self._verify("2027-01-01T13:15:00Z")
        self.assertEqual(verified["expansion"]["status"], "verified")
        self.assertTrue(verified["expansion"]["satisfied"])
        self.assertTrue(verified["ok"])

        (self.shadow_dir / "expansion_profile.window.json").write_text(
            json.dumps({"profile": "other", "until": "2026-12-31T03:15:00Z"}),
            encoding="utf-8",
        )
        changed = self._verify("2027-01-01T13:15:00Z")
        self.assertIn("expansion_window_missing_or_changed", changed["drift"])
        self.assertFalse(changed["ok"])

    def test_coverage_gap_and_stale_edges_are_drift(self) -> None:
        self._write_doc(pending=False)
        self._enter_post_closeout()
        # Low coverage: only the 2-row fixture, far below 660.
        report = self._verify("2027-01-01T13:15:00Z")
        self.assertIn("canary_coverage_low:metrics_v2", report["drift"])
        self.assertIn("canary_coverage_low:panel_static_v2", report["drift"])
        self.assertFalse(report["ok"])

        # Gap: drop a middle slot from an otherwise full week.
        self._full_week()
        path = self.shadow_dir / "metrics_v2.jsonl"
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        mid = next(
            i for i, row in enumerate(rows) if row["ts"] >= "2026-12-29T00:00:00Z"
        )
        self._write_canary("metrics_v2", rows[:mid] + rows[mid + 4 :])
        report = self._verify("2027-01-01T13:15:00Z")
        self.assertIn("canary_gap:metrics_v2", report["drift"])
        self.assertGreater(
            report["canaries"]["metrics_v2"]["coverage"]["max_gap_seconds"], 1800
        )
        self.assertFalse(report["ok"])

        # Pre-eligibility (elapsed < 7 days): the row threshold scales to the
        # elapsed slots, so an on-track early canary is not coverage drift.
        # Put the expansion line back to model the pre-close-out window.
        self.env_path.write_text(ENV_LINES, encoding="utf-8")
        self._full_week_before_closeout()
        report = self._verify("2026-12-30T23:00:00Z")
        self.assertEqual(report["drift"], [])
        self.assertLess(
            report["canaries"]["metrics_v2"]["coverage"]["min_rows"], 660
        )
        self._write_env_without_profile()

        # Stale end: the week stops an hour before the window end.
        self._write_full_week(
            "metrics_v2",
            start="2026-12-25T13:04:05Z",
            end="2027-01-01T13:04:05Z",
            until="2027-01-01T12:00:00Z",
        )
        report = self._verify("2027-01-01T13:15:00Z")
        self.assertIn("canary_stale_end:metrics_v2", report["drift"])
        self.assertFalse(report["ok"])

        # Stale start: the first row arrives an hour after the live start.
        self._write_full_week(
            "metrics_v2",
            start="2026-12-25T14:04:05Z",
            end="2027-01-01T13:04:05Z",
            until="2027-01-01T12:00:00Z",
        )
        row = {"ts": "2027-01-01T13:04:05Z", "flag": "on", "matched": True}
        self._append_row("metrics_v2", row)
        report = self._verify("2027-01-01T13:15:00Z")
        self.assertIn("canary_stale_start:metrics_v2", report["drift"])
        self.assertFalse(report["ok"])

    def test_missing_canary_is_only_missing_drift(self) -> None:
        self._write_doc(pending=False)
        self._full_week()
        self._enter_post_closeout()
        (self.shadow_dir / "metrics_v2.jsonl").unlink()
        report = self._verify("2027-01-01T13:15:00Z")
        self.assertEqual(
            [item for item in report["drift"] if "metrics_v2" in item],
            ["canary_missing:metrics_v2"],
        )
        self.assertFalse(report["ok"])

    def test_env_sha_reconciles_with_expansion_closeout(self) -> None:
        self._write_doc(pending=False)
        self._full_week()
        # At the gate the expansion line must already be gone.
        still_set = self._verify("2027-01-01T13:15:00Z")
        self.assertIn("expansion_profile_still_set", still_set["drift"])
        self.assertFalse(still_set["ok"])

        # Close-out removes only the AGENTS_EXPANSION_PROFILE line: accepted.
        post_sha = self._enter_post_closeout()
        report = self._verify("2027-01-01T13:15:00Z")
        self.assertEqual(report["drift"], [])
        self.assertEqual(report["env"]["sha_mode"], "post_closeout")
        self.assertEqual(report["env"]["expected_mode"], "post_closeout")
        self.assertEqual(report["env"]["expected_sha256"], post_sha)
        self.assertTrue(report["env"]["sha256_ok"])
        self.assertNotIn("copilot_env_sha_mismatch", report["drift"])

        # Any other edit is still drift.
        self.env_path.write_text(
            self.env_path.read_text(encoding="utf-8").replace(
                "AGENTS_METRICS_V2=on", "AGENTS_METRICS_V2=shadow"
            ),
            encoding="utf-8",
        )
        report = self._verify("2027-01-01T13:15:00Z")
        self.assertIn("copilot_env_sha_mismatch", report["drift"])
        self.assertIn("flag_not_on:AGENTS_METRICS_V2", report["drift"])
        self.assertFalse(report["ok"])

    def test_time_bound_env_mode_regression(self) -> None:
        # Pre-close-out: at 2026-12-30 the profile line must still be present.
        self._full_week_before_closeout()
        post_sha = self._write_env_without_profile()
        with mock.patch.object(track4_onweek, "EXPECTED_ENV_SHA256", post_sha):
            early = self._verify("2026-12-30T23:00:00Z")
        self.assertEqual(early["env"]["expected_mode"], "expansion")
        self.assertEqual(early["env"]["sha_mode"], "post_closeout")
        self.assertEqual(early["drift"], ["expansion_profile_missing_before_closeout"])
        self.assertFalse(early["ok"])

        # Restore the expansion env and a full week for the close-out checks.
        self.env_path.write_text(ENV_LINES, encoding="utf-8")
        self._write_doc(pending=False)
        self._full_week()

        # One second before the verify time the expansion line is still required.
        just_before = self._verify("2026-12-31T03:29:59Z")
        self.assertEqual(just_before["env"]["expected_mode"], "expansion")
        self.assertNotIn("expansion_profile_still_set", just_before["drift"])
        self.assertNotIn(
            "expansion_profile_missing_before_closeout", just_before["drift"]
        )

        # At/after verify time with the after row recorded but the profile line
        # still in copilot.env: drift, even though expansion status is verified.
        still_set = self._verify("2027-01-01T13:15:00Z")
        self.assertEqual(still_set["expansion"]["status"], "verified")
        self.assertEqual(still_set["env"]["expected_mode"], "post_closeout")
        self.assertEqual(still_set["env"]["sha_mode"], "expansion")
        self.assertIn("expansion_profile_still_set", still_set["drift"])
        self.assertNotIn(
            "expansion_profile_missing_before_closeout", still_set["drift"]
        )
        self.assertFalse(still_set["env"]["sha256_ok"])
        self.assertFalse(still_set["ok"])

        # Removing only that line (post-close-out sha patched) is clean.
        self._enter_post_closeout()
        clean = self._verify("2027-01-01T13:15:00Z")
        self.assertEqual(clean["drift"], [])
        self.assertEqual(clean["env"]["sha_mode"], "post_closeout")
        self.assertTrue(clean["env"]["sha256_ok"])
        self.assertTrue(clean["ok"])

        # If the removal also flips a v2 flag off, flag_not_on:<FLAG> is drift.
        self.env_path.write_text(
            POST_CLOSEOUT_ENV_LINES.replace(
                "AGENTS_METRICS_V2=on", "AGENTS_METRICS_V2=shadow"
            ),
            encoding="utf-8",
        )
        flipped_sha = hashlib.sha256(self.env_path.read_bytes()).hexdigest()
        with mock.patch.object(track4_onweek, "POST_CLOSEOUT_ENV_SHA256", flipped_sha):
            flipped = self._verify("2027-01-01T13:15:00Z")
        self.assertIn("flag_not_on:AGENTS_METRICS_V2", flipped["drift"])
        self.assertNotIn("expansion_profile_still_set", flipped["drift"])
        self.assertFalse(flipped["ok"])

    def test_post_retirement_env_mode_passes_with_flags_absent(self) -> None:
        self._write_doc(pending=False)
        self._full_week()
        post_sha = self._enter_post_retirement()
        report = self._verify("2027-01-01T13:15:00Z")
        self.assertEqual(report["drift"], [])
        self.assertEqual(report["env"]["sha_mode"], "post_retirement")
        self.assertEqual(report["env"]["expected_mode"], "post_retirement")
        self.assertEqual(report["env"]["expected_sha256"], post_sha)
        self.assertTrue(report["env"]["sha256_ok"])
        self.assertEqual(
            report["env"]["expected_sha256_by_mode"]["post_retirement"], post_sha
        )
        for name in track4_onweek.V2_FLAGS:
            self.assertFalse(report["env"]["flags"][name]["on"])
            self.assertNotIn(f"flag_not_on:{name}", report["drift"])
            self.assertTrue(report["env"]["flags"][name]["eligible"])
        self.assertTrue(report["flags_eligible"])
        self.assertTrue(report["ok"])

    def test_post_retirement_env_mode_allows_flags_off(self) -> None:
        self._write_doc(pending=False)
        self._full_week()
        self.env_path.write_text(
            POST_CLOSEOUT_ENV_LINES.replace("=on", "=off"), encoding="utf-8"
        )
        off_sha = hashlib.sha256(self.env_path.read_bytes()).hexdigest()
        with mock.patch.object(
            track4_onweek, "POST_RETIREMENT_ENV_SHA256", off_sha
        ):
            report = self._verify("2027-01-01T13:15:00Z")
        self.assertEqual(report["drift"], [])
        self.assertEqual(report["env"]["sha_mode"], "post_retirement")
        self.assertEqual(report["env"]["expected_mode"], "post_retirement")
        self.assertTrue(report["env"]["sha256_ok"])
        self.assertTrue(report["ok"])

    def test_post_retirement_env_mode_sha_mismatch_is_drift(self) -> None:
        self._write_doc(pending=False)
        self._full_week()
        post_sha = self._write_env_post_retirement()
        # Expected constant is still the real ddd7eb80...; the fixture env
        # (flags absent) is post-retirement shaped but its sha differs.
        report = self._verify("2027-01-01T13:15:00Z")
        self.assertEqual(report["env"]["expected_mode"], "post_retirement")
        self.assertEqual(report["env"]["sha_mode"], "post_retirement")
        self.assertIn("copilot_env_sha_mismatch", report["drift"])
        self.assertNotIn(
            "flag_not_on:AGENTS_METRICS_V2", report["drift"]
        )
        self.assertFalse(report["env"]["sha256_ok"])
        self.assertFalse(report["ok"])

        # With the sha patched, any other env edit is still drift.
        with mock.patch.object(
            track4_onweek, "POST_RETIREMENT_ENV_SHA256", post_sha
        ):
            clean = self._verify("2027-01-01T13:15:00Z")
            self.assertEqual(clean["drift"], [])
            self.env_path.write_text(
                POST_RETIREMENT_ENV_LINES + "# extra edit\n", encoding="utf-8"
            )
            edited = self._verify("2027-01-01T13:15:00Z")
        self.assertIn("copilot_env_sha_mismatch", edited["drift"])
        self.assertFalse(edited["ok"])

    def test_post_retirement_mode_requires_all_five_flags_absent_or_off(self) -> None:
        self._write_doc(pending=False)
        self._full_week()
        # Four flags removed, one still on: not post-retirement mode, so the
        # missing flags are flag_not_on drift plus the env sha mismatch.
        partial = "".join(
            f"{name}=on\n"
            for name in track4_onweek.V2_FLAGS
            if name == "AGENTS_METRICS_V2"
        )
        self.env_path.write_text(partial, encoding="utf-8")
        report = self._verify("2027-01-01T13:15:00Z")
        self.assertEqual(report["env"]["expected_mode"], "post_closeout")
        self.assertEqual(report["env"]["sha_mode"], "post_closeout")
        for name in track4_onweek.V2_FLAGS:
            if name == "AGENTS_METRICS_V2":
                self.assertNotIn(f"flag_not_on:{name}", report["drift"])
            else:
                self.assertIn(f"flag_not_on:{name}", report["drift"])
        self.assertIn("copilot_env_sha_mismatch", report["drift"])
        self.assertFalse(report["ok"])

    def test_post_retirement_mode_not_accepted_before_closeout(self) -> None:
        self._write_doc(pending=False)
        self._full_week_before_closeout()
        post_sha = self._write_env_post_retirement()
        with mock.patch.object(
            track4_onweek, "POST_RETIREMENT_ENV_SHA256", post_sha
        ):
            report = self._verify("2026-12-30T23:00:00Z")
        self.assertEqual(report["env"]["expected_mode"], "expansion")
        self.assertEqual(report["env"]["sha_mode"], "post_retirement")
        self.assertIn("expansion_profile_missing_before_closeout", report["drift"])
        self.assertIn("copilot_env_sha_mismatch", report["drift"])
        self.assertFalse(report["ok"])

    def test_cli_exit_codes_and_keys_only_json(self) -> None:
        self._full_week()
        with mock.patch.dict(
            os.environ, {"AGENTS_ORG_CONFIG": "", "AGENTS_SCHEDULES_CONFIG": ""}
        ):
            args = argparse.Namespace(
                home=str(self.home), track4_command="onweek", now="2026-12-26T00:00:00Z", json=True
            )
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = cli.cmd_track4(args)
            self.assertEqual(code, 1)
            payload = json.loads(out.getvalue())
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["job"], track4_onweek.JOB_NAME)
            self.assertEqual(
                set(payload["env"]["flags"]), set(track4_onweek.V2_FLAGS)
            )

            self._enter_post_closeout()
            args = argparse.Namespace(
                home=str(self.home),
                track4_command="onweek",
                now="2027-01-01T13:15:00Z",
                json=True,
            )
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = cli.cmd_track4(args)
            self.assertEqual(code, 1)  # expansion after row still pending
            self._write_doc(pending=False)
            self._append_supervisor("2027-01-01T13:15:00Z")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = cli.cmd_track4(args)
            self.assertEqual(code, 0)
            self.assertTrue(json.loads(out.getvalue())["ok"])


class Track4OnWeekScheduleAndJobTests(Track4OnWeekFixture):
    def test_shipped_schedules_and_loader(self) -> None:
        store = json.loads(
            (REPO_ROOT / "system" / "config" / "schedules.json").read_text(
                encoding="utf-8"
            )
        )
        by_id = {item.get("id"): item for item in store}
        health = by_id["sched_track4_onweek_health"]
        self.assertEqual(health["job"], track4_onweek.JOB_NAME)
        self.assertEqual(health["agent"], "ops")
        self.assertEqual(health["every"], "6h")
        self.assertEqual(health["location"], "home")
        self.assertTrue(health["enabled"])
        self.assertEqual(health["priority"], "low")
        after = datetime(2026, 12, 25, 13, 30, tzinfo=timezone.utc)
        nxt = scheduler.next_fire(health, after)
        self.assertEqual(nxt, datetime(2026, 12, 25, 19, 30, tzinfo=timezone.utc))

        retirement = by_id["sched_track4_retirement_verify"]
        self.assertEqual(retirement["job"], track4_onweek.JOB_NAME)
        self.assertEqual(retirement["agent"], "ops")
        self.assertEqual(retirement["cron"], "15 13 1 1 *")
        self.assertEqual(retirement["tz"], "UTC")
        self.assertEqual(retirement["location"], "home")
        self.assertTrue(retirement["outside_window"])
        self.assertTrue(retirement["enabled"])
        self.assertEqual(retirement["priority"], "normal")
        self.assertIn("date(2027,1,1)", retirement["guard"])
        self.assertEqual(
            scheduler.next_fire(retirement, datetime(2026, 12, 26, 0, 0, tzinfo=timezone.utc)),
            datetime(2027, 1, 1, 13, 15, tzinfo=timezone.utc),
        )
        self.assertEqual(
            scheduler.next_fire(retirement, datetime(2027, 1, 1, 13, 15, tzinfo=timezone.utc)),
            datetime(2028, 1, 1, 13, 15, tzinfo=timezone.utc),
        )

        g5_reaudit = by_id["sched_track4_g5_reaudit"]
        self.assertEqual(g5_reaudit["agent"], "ops")
        self.assertEqual(g5_reaudit["cron"], "20 13 1 1 *")
        self.assertEqual(g5_reaudit["tz"], "UTC")
        self.assertEqual(g5_reaudit["location"], "home")
        self.assertEqual(g5_reaudit["type"], "task")
        self.assertNotIn("job", g5_reaudit)
        self.assertTrue(g5_reaudit["outside_window"])
        self.assertTrue(g5_reaudit["enabled"])
        self.assertEqual(g5_reaudit["priority"], "normal")
        self.assertIn("date(2027,1,1)", g5_reaudit["guard"])
        for field in ("note", "body"):
            text = g5_reaudit[field]
            self.assertIn("rewrite.g5.retirement-reaudit-2027-01-01", text)
            self.assertIn("runtime/usage/track4_lift/g5.json", text)
            self.assertIn("Recording G4 and G5 verdicts", text)
            self.assertIn("Refreshed", text)
            self.assertIn("file mtime alone is not accepted", text)
            self.assertIn("AGENTS_PANEL_STATIC_V2", text)
            self.assertIn("G5-fatal", text)
            self.assertIn("canary_coverage_low:metrics_v2", text)
            self.assertIn("WATCH", text)
            self.assertIn("docs/rewrite-si-reenable-runbook.md:19", text)
            self.assertNotIn("docs/rewrite-si-reenable-runbook.md:17", text)
        g5_body = g5_reaudit["body"]
        self.assertIn(
            "verdict=green; gate=G5; owner=ops; date=2027-01-01; "
            "audit=docs/rewrite-retirement-audit.md",
            g5_body,
        )
        self.assertIn(
            '{"verdict": "green", "gate": "G5", "owner": "ops", '
            '"date": "2027-01-01"}',
            g5_body,
        )
        self.assertIn("do not require drift=[] or ok=true", g5_body)
        self.assertIn("still recorded from week-on/audit evidence", g5_body)
        self.assertEqual(
            scheduler.next_fire(g5_reaudit, datetime(2026, 12, 26, 0, 0, tzinfo=timezone.utc)),
            datetime(2027, 1, 1, 13, 20, tzinfo=timezone.utc),
        )
        self.assertEqual(
            scheduler.next_fire(g5_reaudit, datetime(2027, 1, 1, 13, 20, tzinfo=timezone.utc)),
            datetime(2028, 1, 1, 13, 20, tzinfo=timezone.utc),
        )

        reaudit = by_id["sched_track4_retirement_reaudit"]
        self.assertEqual(reaudit["agent"], "ops")
        self.assertEqual(reaudit["cron"], "15 13 15 1 *")
        self.assertEqual(reaudit["tz"], "UTC")
        self.assertEqual(reaudit["location"], "home")
        self.assertEqual(reaudit["type"], "task")
        self.assertNotIn("job", reaudit)
        self.assertTrue(reaudit["outside_window"])
        self.assertTrue(reaudit["enabled"])
        self.assertEqual(reaudit["priority"], "normal")
        self.assertIn("date(2027,1,15)", reaudit["guard"])
        self.assertIn(
            "docs/rewrite-si-reenable-runbook.md:161", reaudit["body"]
        )
        self.assertNotIn(
            "docs/rewrite-si-reenable-runbook.md:82", reaudit["body"]
        )
        self.assertEqual(
            scheduler.next_fire(reaudit, datetime(2026, 12, 26, 0, 0, tzinfo=timezone.utc)),
            datetime(2027, 1, 15, 13, 15, tzinfo=timezone.utc),
        )
        self.assertEqual(
            scheduler.next_fire(reaudit, datetime(2027, 1, 15, 13, 15, tzinfo=timezone.utc)),
            datetime(2028, 1, 15, 13, 15, tzinfo=timezone.utc),
        )

        loaded = {
            item.get("id"): item
            for item in Org.load(REPO_ROOT / "system" / "config" / "org.json").schedules
        }
        self.assertEqual(loaded["sched_track4_onweek_health"]["job"], track4_onweek.JOB_NAME)
        self.assertEqual(
            loaded["sched_track4_retirement_verify"]["job"], track4_onweek.JOB_NAME
        )
        self.assertEqual(loaded["sched_track4_g5_reaudit"]["agent"], "ops")
        self.assertEqual(loaded["sched_track4_g5_reaudit"]["type"], "task")
        self.assertEqual(loaded["sched_track4_g5_reaudit"]["cron"], "20 13 1 1 *")
        self.assertNotIn("job", loaded["sched_track4_g5_reaudit"])
        self.assertIn(
            "rewrite.g5.retirement-reaudit-2027-01-01",
            loaded["sched_track4_g5_reaudit"]["body"],
        )
        self.assertIn(
            "Recording G4 and G5 verdicts",
            loaded["sched_track4_g5_reaudit"]["note"],
        )
        self.assertEqual(loaded["sched_track4_retirement_reaudit"]["agent"], "ops")
        self.assertEqual(loaded["sched_track4_retirement_reaudit"]["type"], "task")
        self.assertEqual(loaded["sched_track4_retirement_reaudit"]["cron"], "15 13 15 1 *")
        self.assertNotIn("job", loaded["sched_track4_retirement_reaudit"])
        planned = {
            row["id"]: row
            for row in scheduler.plan(
                Org.load(REPO_ROOT / "system" / "config" / "org.json"),
                "home",
                now=datetime(2026, 12, 25, 14, 0, tzinfo=timezone.utc),
            )["schedules"]
        }
        self.assertEqual(planned["sched_track4_onweek_health"]["state"], "scheduled")
        self.assertEqual(planned["sched_track4_retirement_verify"]["state"], "scheduled")
        self.assertEqual(planned["sched_track4_g5_reaudit"]["state"], "scheduled")
        self.assertEqual(planned["sched_track4_retirement_reaudit"]["state"], "scheduled")

    def test_armed_reaudit_anchors_match_current_runbook_rows(self) -> None:
        lines = (
            REPO_ROOT / "docs" / "rewrite-si-reenable-runbook.md"
        ).read_text(encoding="utf-8").splitlines()
        g5_row = next(
            index
            for index, line in enumerate(lines, start=1)
            if line.startswith("| G5 ")
        )
        si006_row = next(
            index
            for index, line in enumerate(lines, start=1)
            if line.startswith("| SI-006 ")
        )
        store = json.loads(
            (REPO_ROOT / "system" / "config" / "schedules.json").read_text(
                encoding="utf-8"
            )
        )
        by_id = {item.get("id"): item for item in store if isinstance(item, dict)}
        g5_reaudit = by_id["sched_track4_g5_reaudit"]
        for field in ("note", "body"):
            anchors = re.findall(
                r"docs/rewrite-si-reenable-runbook\.md:(\d+)", g5_reaudit[field]
            )
            self.assertEqual(anchors, [str(g5_row)], field)
            self.assertEqual(anchors, ["19"], field)
        reaudit = by_id["sched_track4_retirement_reaudit"]
        anchors = re.findall(
            r"docs/rewrite-si-reenable-runbook\.md:(\d+)", reaudit["body"]
        )
        # The retirement re-audit body also cites the gated-not-writable note
        # near the SI-006 row; the restore anchor must be the row line itself.
        self.assertEqual(anchors, [str(si006_row)])
        self.assertEqual(anchors, ["161"])
        self.assertIn("SI-006", lines[si006_row - 1])

    def test_shipped_precloseout_monitor_schedules_pin_bodies_and_commands(self) -> None:
        store = json.loads(
            (REPO_ROOT / "system" / "config" / "schedules.json").read_text(
                encoding="utf-8"
            )
        )
        by_id = {item.get("id"): item for item in store if isinstance(item, dict)}
        expected = (
            (
                "sched_track4_precloseout_1245",
                "45 12 1 1 *",
                PRECLOSEOUT_1245_BODY,
                datetime(2027, 1, 1, 12, 45, tzinfo=timezone.utc),
            ),
            (
                "sched_track4_precloseout_1302",
                "2 13 1 1 *",
                PRECLOSEOUT_1302_BODY,
                datetime(2027, 1, 1, 13, 2, tzinfo=timezone.utc),
            ),
        )
        for schedule_id, cron, body, next_run in expected:
            with self.subTest(schedule=schedule_id):
                row = by_id[schedule_id]
                self.assertEqual(row["agent"], "ops")
                self.assertEqual(row["cron"], cron)
                self.assertEqual(row["tz"], "UTC")
                self.assertEqual(row["location"], "home")
                self.assertTrue(row["outside_window"])
                self.assertTrue(row["enabled"])
                self.assertEqual(row["type"], "task")
                self.assertEqual(row["priority"], "high")
                self.assertNotIn("job", row)
                self.assertEqual(row["guard"], PRECLOSEOUT_GUARD)
                self.assertEqual(row["body"], body)
                self.assertEqual(
                    scheduler.next_fire(
                        row, datetime(2026, 12, 26, 0, 0, tzinfo=timezone.utc)
                    ),
                    next_run,
                )
        body_1245 = by_id["sched_track4_precloseout_1245"]["body"]
        self.assertIn(PRECLOSEOUT_SLEEP_COMMAND, body_1245)
        self.assertIn(PRECLOSEOUT_TRACK4_COMMAND, body_1245)
        self.assertIn(PRECLOSEOUT_SCHEDULES_COMMAND, body_1245)
        self.assertIn(PRECLOSEOUT_GAP_SAFE_CATCHUP_1245_COMMAND, body_1245)
        self.assertIn(PRECLOSEOUT_GAP_SAFE_CATCHUP_1245_EXAMPLE, body_1245)
        self.assertIn(
            "main.track4-gate-pregate-coverage-ruling-2026-12-31", body_1245
        )
        self.assertIn("docs/rewrite-track4-lift-day-operator-guide.md sec 1", body_1245)
        self.assertNotIn("wait for main's decision", body_1245)
        for phrase in (
            "canaries.metrics_v2.coverage.rows == 659",
            "648 expected at the 10:09:25Z tick + 11 slots",
            "last_ts at/near 2027-01-01T12:45:25Z",
            "errors == 0",
            "differences == 0",
            "gap_ok/first_ok/last_ok true",
            "panel_static_v2 ok",
            "rows <= 658",
            "rows >= 660",
            "last_run 2027-01-01T12:45:19Z",
            "next_run 2027-01-01T13:00:19Z",
            "quarter-hour +25s grid 2027-01-01T10:15:25Z..12:45:25Z",
            "+/-90s tolerance, waived KNOWN_STALL_GAPS slots excluded",
            "same mechanism as the 5 prior catch-up rows",
            "max_unwaived_gap_seconds<=1800",
            "remaining slot count (1: 13:00:25Z)",
            "drift exactly ['canary_coverage_low:metrics_v2']",
        ):
            self.assertIn(phrase, body_1245)
        body_1302 = by_id["sched_track4_precloseout_1302"]["body"]
        self.assertNotIn("wait for main's decision", body_1302)
        self.assertIn(PRECLOSEOUT_TRACK4_COMMAND, body_1302)
        self.assertIn(PRECLOSEOUT_SCHEDULES_COMMAND, body_1302)
        self.assertIn(PRECLOSEOUT_CATCHUP_COMMAND, body_1302)
        self.assertIn(PRECLOSEOUT_GAP_SAFE_CATCHUP_1302_NOW_COMMAND, body_1302)
        self.assertIn(
            "main.track4-gate-pregate-coverage-ruling-2026-12-31", body_1302
        )
        self.assertIn("docs/rewrite-track4-lift-day-operator-guide.md sec 2", body_1302)
        for phrase in (
            "ONLY if the 13:00:25Z row has NOT landed",
            "canaries.metrics_v2.coverage.rows == 660",
            "last_ts at/near 2027-01-01T13:00:25Z",
            "gap_ok/first_ok/last_ok true",
            "panel_static_v2 ok",
            "last_run 2027-01-01T13:00:19Z",
            "next_run 2027-01-01T13:15:19Z",
            "same mechanism as the 5 prior catch-up rows",
            "takes ~6s idle",
            "one flag=on matched=true row",
            "12:45:25Z->run-ts gap would exceed 1800s",
            "max_unwaived_gap_seconds<=1800",
            "drift exactly ['canary_coverage_low:metrics_v2']",
        ):
            self.assertIn(phrase, body_1302)

    def test_shipped_g2_waiver_schedule_pins_body_and_commands(self) -> None:
        store = json.loads(
            (REPO_ROOT / "system" / "config" / "schedules.json").read_text(
                encoding="utf-8"
            )
        )
        by_id = {item.get("id"): item for item in store if isinstance(item, dict)}
        row = by_id["sched_track4_g2_waiver"]
        self.assertEqual(row["agent"], "ops")
        self.assertEqual(row["cron"], "6 13 1 1 *")
        self.assertEqual(row["tz"], "UTC")
        self.assertEqual(row["location"], "home")
        self.assertTrue(row["outside_window"])
        self.assertTrue(row["enabled"])
        self.assertEqual(row["type"], "task")
        self.assertEqual(row["priority"], "high")
        self.assertNotIn("job", row)
        self.assertEqual(row["guard"], PRECLOSEOUT_GUARD)
        self.assertEqual(
            row["subject"],
            "Track 4 gate-day G2 659-row waiver record (2027-01-01T13:06Z)",
        )
        self.assertEqual(
            scheduler.next_fire(
                row, datetime(2026, 12, 26, 0, 0, tzinfo=timezone.utc)
            ),
            datetime(2027, 1, 1, 13, 6, tzinfo=timezone.utc),
        )
        self.assertEqual(
            scheduler.next_fire(
                row, datetime(2027, 1, 1, 13, 6, tzinfo=timezone.utc)
            ),
            datetime(2028, 1, 1, 13, 6, tzinfo=timezone.utc),
        )
        body = row["body"]
        for phrase in (
            "schedule id sched_track4_g2_waiver",
            PRECLOSEOUT_TRACK4_COMMAND,
            "judge only the JSON fields, never the exit code",
            "canaries.metrics_v2.coverage",
            "canaries.metrics_v2.coverage.rows >= 660",
            "SKIP the waiver, write nothing",
            "rewrite.g2.waiver-2027-01-01",
            "stage=metrics_v2; rows=659; slots=672; min_rows=660; min_ratio=0.98; "
            "env_mode=post_closeout; panel_stage=panel_static_v2; gate=G2; "
            "ruling=main.track4-gate-pregate-coverage-ruling-2026-12-31; date=2027-01-01",
            "drift == ['canary_coverage_low:metrics_v2']",
            "gap_ok/first_ok/last_ok true",
            "duplicate_ok true",
            "errors == 0",
            "differences == 0",
            "matched == post_flip_rows - waived_rows",
            "panel_static_v2 ok",
            "all five v2 flags on",
            "sha256_ok true",
            "canaries.metrics_v2.coverage.waived=true",
            "waiver.stage=metrics_v2",
            "min_rows=660",
            "ratio=0.9807",
            "lift_gates.gates.G2.status=go",
            "no canary_coverage_low:metrics_v2 token in drift",
            "DO NOT write the waiver",
            "report the exact ledger and drift to main for a ruling",
            "must finish and report to main before the 13:15Z gate tick",
        ):
            self.assertIn(phrase, body)

    def test_shipped_lift_finalize_schedule_pins_body_and_commands(self) -> None:
        store = json.loads(
            (REPO_ROOT / "system" / "config" / "schedules.json").read_text(
                encoding="utf-8"
            )
        )
        by_id = {item.get("id"): item for item in store if isinstance(item, dict)}
        row = by_id["sched_track4_lift_finalize"]
        self.assertEqual(row["agent"], "ops")
        self.assertEqual(row["cron"], "45 13 1 1 *")
        self.assertEqual(row["tz"], "UTC")
        self.assertEqual(row["location"], "home")
        self.assertTrue(row["outside_window"])
        self.assertTrue(row["enabled"])
        self.assertEqual(row["type"], "task")
        self.assertEqual(row["priority"], "high")
        self.assertNotIn("job", row)
        self.assertEqual(row["guard"], PRECLOSEOUT_GUARD)
        self.assertEqual(
            row["subject"],
            "Track 4 freeze-lift finalize (2027-01-01T13:45Z)",
        )
        self.assertEqual(
            scheduler.next_fire(
                row, datetime(2026, 12, 26, 0, 0, tzinfo=timezone.utc)
            ),
            datetime(2027, 1, 1, 13, 45, tzinfo=timezone.utc),
        )
        self.assertEqual(
            scheduler.next_fire(
                row, datetime(2027, 1, 1, 13, 45, tzinfo=timezone.utc)
            ),
            datetime(2028, 1, 1, 13, 45, tzinfo=timezone.utc),
        )
        body = row["body"]
        for phrase in (
            "schedule id sched_track4_lift_finalize",
            "docs/rewrite-si-reenable-runbook.md:58-64",
            "judge the JSON fields only, never the exit code",
            PRECLOSEOUT_TRACK4_COMMAND,
            RUNBOOK_GO_RECHECK_COMMAND,
            "verdict=GO go=true blocking=[] G4=go G5=go",
            "If the replay is NOT exactly that line, do NOT write rewrite.freeze",
            "pending records (G4/G5 still manual) or a no_go gate",
            RUNBOOK_LIFT_WRITE_VALUE,
            "docs/rewrite-si-reenable-runbook.md:129-139",
            "rewrite_freeze=false",
            "no rewrite_freeze_next",
            "lift_gates.verdict=LIFTED/go=false/lifted=true/freeze_state=lifted/G7=go",
            "no freeze_state_mismatch",
            "backlog doctor --json` ok=true",
            "docs/rewrite-si-reenable-runbook.md:226",
            "if rewrite.freeze already shows active=false",
            "do not append a second conflicting state line",
        ):
            self.assertIn(phrase, body)
        self.assertEqual(
            track4_onweek.G7_LIFT_DAY_SCHEDULES,
            (
                "sched_track4_retirement_verify",
                "sched_track4_g5_reaudit",
                "sched_track4_onweek_health",
            ),
        )

    def test_shipped_g4_dispatch_schedule_pins_body_and_trigger(self) -> None:
        store = json.loads(
            (REPO_ROOT / "system" / "config" / "schedules.json").read_text(
                encoding="utf-8"
            )
        )
        by_id = {item.get("id"): item for item in store if isinstance(item, dict)}
        row = by_id["sched_track4_g4_dispatch"]
        self.assertEqual(row["agent"], "reviewer")
        self.assertEqual(row["project"], "agents")
        self.assertEqual(row["cron"], "18 13 1 1 *")
        self.assertEqual(row["tz"], "UTC")
        self.assertEqual(row["location"], "home")
        self.assertTrue(row["outside_window"])
        self.assertTrue(row["enabled"])
        self.assertEqual(row["type"], "task")
        self.assertEqual(row["priority"], "high")
        self.assertNotIn("job", row)
        self.assertEqual(row["guard"], PRECLOSEOUT_GUARD)
        self.assertEqual(
            row["subject"],
            "Track 4 retirement parity re-audit 2027-01-01",
        )
        self.assertEqual(
            scheduler.next_fire(
                row, datetime(2026, 12, 26, 0, 0, tzinfo=timezone.utc)
            ),
            datetime(2027, 1, 1, 13, 18, tzinfo=timezone.utc),
        )
        self.assertEqual(
            scheduler.next_fire(
                row, datetime(2027, 1, 1, 13, 18, tzinfo=timezone.utc)
            ),
            datetime(2028, 1, 1, 13, 18, tzinfo=timezone.utc),
        )
        body = row["body"]
        self.assertTrue(body.startswith("Trigger: risk:cutover\n"))
        self.assertEqual(preflight.review_trigger(body), "cutover")
        self.assertEqual(
            preflight.review_trigger(body.replace("Trigger: risk:cutover", "", 1)),
            "",
        )
        for phrase in (
            "G4 reviewer parity audit for the Track 4 retirement gate (2027-01-01)",
            "docs/rewrite-si-reenable-runbook.md:18",
            "docs/rewrite-track4-lift-decision-packet.md:18",
            "msg_17979008016207e7298",
            "docs/rewrite-parity-audit-readiness.md sec 5 Steps 0-7",
            "docs/rewrite-parity-audit-readiness.md:717-1930",
            "at/after 2027-01-01T13:04:05Z",
            "runtime/usage/track4_onweek/report.json",
            "Track 4 retirement parity re-audit 2027-01-01",
            "docs/rewrite-track4-parity-audit-step7-report-rehearsal-2026-12-28.md:148-181",
            "This audit is read-only",
            "do not flip any flag or edit copilot.env",
            "do not write rewrite.freeze",
            "do not merge, open a PR or deploy",
            "do not restart or update",
            "schedule sched_track4_g4_dispatch",
            "docs/rewrite-parity-audit-readiness.md sec 8 :2094-2153",
            "docs/rewrite-track4-lift-day-operator-guide.md step 5a",
        ):
            self.assertIn(phrase, body)
        note = row["note"]
        for phrase in (
            "sched_track4_g4_dispatch",
            "docs/rewrite-parity-audit-readiness.md",
            "docs/rewrite-track4-lift-day-operator-guide.md",
            "docs/rewrite-si-reenable-runbook.md",
            "13:18Z",
            "Trigger: risk:cutover",
        ):
            self.assertIn(phrase, note)
        for doc in (
            REPO_ROOT / "docs" / "rewrite-track4-lift-day-operator-guide.md",
            REPO_ROOT / "docs" / "rewrite-si-reenable-runbook.md",
            REPO_ROOT / "docs" / "rewrite-parity-audit-readiness.md",
        ):
            text = doc.read_text(encoding="utf-8")
            self.assertIn("sched_track4_g4_dispatch", text)
            self.assertIn("does NOT send a second manual", text)
            self.assertIn("code=review_trigger", text)

    def test_selfcheck_doc_drift_still_passes_with_new_schedules(self) -> None:
        settings = Settings(home=REPO_ROOT, file_env={}, env={})
        check = selfcheck._check_doc_drift(settings)
        self.assertTrue(check["ok"], check["detail"])

    def test_scheduler_dispatches_job_and_reports_to_main(self) -> None:
        self._write_doc(pending=False)
        self._full_week()
        self._enter_post_closeout()
        settings = Settings(home=self.home, file_env={}, env={})
        settings.ensure_dirs()
        conn = db.connect(settings.db_path)
        db.init_db(conn)
        self.addCleanup(conn.close)
        org = Org(
            agents={"main": {}, "ops": {}},
            projects={},
            schedules=[],
            defaults={},
            source=settings.org_config_path,
        )
        spec = {
            "id": "sched_track4_retirement_verify",
            "job": track4_onweek.JOB_NAME,
            "agent": "ops",
            "cron": "15 13 1 1 *",
            "tz": "UTC",
            "location": "home",
            "outside_window": True,
            "enabled": True,
            "priority": "normal",
        }
        now = datetime(2027, 1, 1, 13, 15, tzinfo=timezone.utc)
        self._append_supervisor("2027-01-01T13:15:00Z")
        conn.execute(
            "INSERT INTO schedules(id, agent, spec_json, next_run, last_run, enabled, updated_at) "
            "VALUES (?, ?, ?, ?, NULL, 1, ?)",
            (spec["id"], spec["agent"], db.dumps(spec), db.iso(now), db.iso(now)),
        )
        conn.commit()
        fired = scheduler.fire_due(conn, org, settings, now=now, location="home")
        self.assertEqual(fired, [])
        audit = conn.execute(
            "SELECT detail_json FROM audit WHERE action = 'schedule.job'"
        ).fetchone()
        detail = db.loads(audit["detail_json"], {})
        self.assertEqual(detail["job"], track4_onweek.JOB_NAME)
        self.assertTrue(detail["eligible"])
        self.assertEqual(detail["drift"], [])
        self.assertTrue(detail["message_id"])
        report_path = self.home / "runtime" / "usage" / "track4_onweek" / "report.json"
        self.assertTrue(report_path.is_file())
        report = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertTrue(report["ok"])
        message = conn.execute(
            "SELECT sender, recipient, type, subject FROM messages WHERE recipient = 'main'"
        ).fetchone()
        self.assertIsNotNone(message)
        self.assertEqual(message["sender"], "ops")
        self.assertEqual(message["type"], "report")
        self.assertIn("retirement eligible", message["subject"])

    def test_health_check_before_eligibility_stays_silent(self) -> None:
        self._full_week_before_closeout()
        settings = Settings(home=self.home, file_env={}, env={})
        settings.ensure_dirs()
        conn = db.connect(settings.db_path)
        db.init_db(conn)
        self.addCleanup(conn.close)
        org = Org(
            agents={"main": {}, "ops": {}},
            projects={},
            schedules=[],
            defaults={},
            source=settings.org_config_path,
        )
        now = datetime(2026, 12, 30, 23, 0, tzinfo=timezone.utc)
        self._append_supervisor("2026-12-30T23:00:00Z")
        detail = track4_onweek.run(conn, org, settings, now=now)
        self.assertEqual(detail["job"], track4_onweek.JOB_NAME)
        self.assertFalse(detail["eligible"])
        self.assertEqual(detail["drift"], [])
        self.assertIsNone(detail["message_id"])
        count = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        self.assertEqual(count, 0)

    def test_health_check_reports_drift_before_eligibility(self) -> None:
        self._full_week_before_closeout()
        settings = Settings(home=self.home, file_env={}, env={})
        settings.ensure_dirs()
        conn = db.connect(settings.db_path)
        db.init_db(conn)
        self.addCleanup(conn.close)
        org = Org(
            agents={"main": {}, "ops": {}},
            projects={},
            schedules=[],
            defaults={},
            source=settings.org_config_path,
        )
        self._append_row(
            "guard_engine_v2", {"ts": "2026-12-26T00:00:00Z", "matched": True}
        )
        now = datetime(2026, 12, 30, 23, 0, tzinfo=timezone.utc)
        self._append_supervisor("2026-12-30T23:00:00Z")
        detail = track4_onweek.run(conn, org, settings, now=now)
        self.assertEqual(
            detail["drift"],
            ["shadow_not_static:guard_engine_v2"],
        )
        self.assertTrue(detail["message_id"])
        message = conn.execute(
            "SELECT recipient, type, subject FROM messages WHERE recipient = 'main'"
        ).fetchone()
        self.assertIsNotNone(message)
        self.assertEqual(message["type"], "report")
        self.assertIn("drift", message["subject"])


RETIREMENT_VERIFY_SCHEDULE = {
    "id": "sched_track4_retirement_verify",
    "job": "track4-onweek-verify",
    "agent": "ops",
    "cron": "15 13 1 1 *",
    "tz": "UTC",
    "location": "home",
    "outside_window": True,
    "enabled": True,
    "priority": "normal",
    "guard": (
        "python3 -c \"import datetime,sys; sys.exit(0 if "
        "datetime.datetime.now(datetime.timezone.utc).date()==datetime.date(2027,1,1) else 1)\""
    ),
}
G5_REAUDIT_SCHEDULE = {
    "id": "sched_track4_g5_reaudit",
    "agent": "ops",
    "cron": "20 13 1 1 *",
    "tz": "UTC",
    "location": "home",
    "outside_window": True,
    "enabled": True,
    "type": "task",
    "priority": "normal",
    "guard": (
        "python3 -c \"import datetime,sys; sys.exit(0 if "
        "datetime.datetime.now(datetime.timezone.utc).date()==datetime.date(2027,1,1) else 1)\""
    ),
}
ONWEEK_HEALTH_SCHEDULE = {
    "id": "sched_track4_onweek_health",
    "job": "track4-onweek-verify",
    "agent": "ops",
    "every": "6h",
    "location": "home",
    "enabled": True,
    "priority": "low",
}
METRICS_V2_SHADOW_SCHEDULE = {
    "id": "sched_metrics_v2_shadow",
    "job": "metrics-v2-shadow",
    "agent": "ops",
    "every": "15m",
    "location": "home",
    "enabled": True,
    "priority": "low",
}
PANEL_STATIC_SHADOW_SCHEDULE = {
    "id": "sched_panel_static_shadow",
    "job": "panel-static-shadow",
    "agent": "ops",
    "every": "15m",
    "location": "home",
    "enabled": True,
    "priority": "low",
}
LIFT_DAY_SCHEDULES = (
    RETIREMENT_VERIFY_SCHEDULE,
    G5_REAUDIT_SCHEDULE,
    ONWEEK_HEALTH_SCHEDULE,
)
CANARY_SHADOW_SCHEDULES = (
    METRICS_V2_SHADOW_SCHEDULE,
    PANEL_STATIC_SHADOW_SCHEDULE,
)
LIFT_DAY_SCHEDULE_IDS = {
    schedule["id"] for schedule in LIFT_DAY_SCHEDULES + CANARY_SHADOW_SCHEDULES
}


class Track4PrecloseoutMonitorRehearsalTests(Track4OnWeekFixture):
    @staticmethod
    def _precloseout_metrics_stamps() -> list[str]:
        first = datetime(2026, 12, 25, 13, 15, 25, tzinfo=timezone.utc)
        last = datetime(2027, 1, 1, 12, 45, 25, tzinfo=timezone.utc)
        stamps = []
        moment = first
        while moment <= last:
            stamps.append(moment)
            moment += timedelta(minutes=15)
        # 672 nominal slots - 17 missed + 5 catch-up rows = 660 at 13:00:25Z;
        # 659 at 12:45:50Z with the 13:00:25Z slot still outstanding.
        drop = {20 + 54 * index for index in range(12)}
        return [
            moment.strftime("%Y-%m-%dT%H:%M:%SZ")
            for index, moment in enumerate(stamps)
            if index not in drop
        ]

    def _write_precloseout_canaries(self) -> None:
        stamps = self._precloseout_metrics_stamps()
        self.assertEqual(len(stamps), 659)
        self._write_canary(
            "metrics_v2",
            [
                {"ts": ts, "check": "metrics_v2", "flag": "on", "matched": True}
                for ts in stamps
            ],
        )
        self._write_full_week(
            "panel_static_v2",
            start="2026-12-25T13:04:03Z",
            end="2027-01-01T13:04:03Z",
            until="2027-01-01T12:45:25Z",
        )

    def test_1245_monitor_report_fields_and_659_row_count(self) -> None:
        self._write_doc(pending=False)
        self._enter_post_closeout()
        self._write_precloseout_canaries()
        report = self._verify("2027-01-01T12:45:50Z")
        metrics = report["canaries"]["metrics_v2"]
        coverage = metrics["coverage"]
        self.assertEqual(coverage["rows"], 659)
        self.assertEqual(coverage["rows_raw"], 659)
        self.assertEqual(coverage["duplicate_ts"], 0)
        self.assertTrue(coverage["duplicate_ok"])
        self.assertEqual(metrics["last_ts"], "2027-01-01T12:45:25Z")
        self.assertEqual(coverage["last_ts"], "2027-01-01T12:45:25Z")
        self.assertEqual(metrics["errors"], 0)
        self.assertEqual(metrics["differences"], 0)
        self.assertEqual(metrics["malformed_lines"], 0)
        for field in ("gap_ok", "first_ok", "last_ok", "rows_ok"):
            self.assertTrue(coverage[field], field)
        self.assertTrue(report["canaries"]["panel_static_v2"]["ok"])
        self.assertEqual(report["drift"], [])
        self.assertFalse(report["ok"])

    def test_1302_catchup_appends_single_in_window_row_and_keeps_660(self) -> None:
        self._write_doc(pending=False)
        self._enter_post_closeout()
        self._write_precloseout_canaries()
        ledger = self.shadow_dir / "metrics_v2.jsonl"
        before_lines = ledger.read_text(encoding="utf-8").splitlines()
        before = self._verify("2027-01-01T13:02:00Z")
        before_metrics = before["canaries"]["metrics_v2"]
        self.assertEqual(before_metrics["coverage"]["rows"], 659)
        self.assertTrue(before_metrics["coverage"]["rows_ok"])
        self.assertEqual(before_metrics["last_ts"], "2027-01-01T12:45:25Z")
        self.assertTrue(before_metrics["ok"])
        fixed_now = datetime(2027, 1, 1, 13, 2, 0, tzinfo=timezone.utc)

        class FixedDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return fixed_now if tz else fixed_now.replace(tzinfo=None)

        out = io.StringIO()
        with mock.patch.dict(os.environ, {"AGENTS_METRICS_V2": "on"}, clear=True):
            with mock.patch.object(db, "utcnow", return_value=fixed_now):
                with mock.patch.object(shadow, "datetime", FixedDatetime):
                    with contextlib.redirect_stdout(out):
                        rc = scheduler_job.main(
                            [
                                "--home",
                                str(self.home),
                                "--job",
                                "metrics-v2-shadow",
                                "--schedule-id",
                                "sched_metrics_v2_shadow",
                                "--slot",
                                "2027-01-01T13:00:19Z",
                            ]
                        )
        self.assertEqual(rc, 0, out.getvalue())
        self.assertIn('"ok": true', out.getvalue())
        after_lines = ledger.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(after_lines), len(before_lines) + 1)
        appended = json.loads(after_lines[-1])
        self.assertEqual(appended["ts"], "2027-01-01T13:02:00Z")
        self.assertEqual(appended["check"], "metrics_v2")
        self.assertEqual(appended["flag"], "on")
        self.assertIs(appended["matched"], True)
        self.assertNotIn("error", appended)
        self.assertEqual(appended["changed_blocks"], [])

        report = self._verify("2027-01-01T13:02:00Z")
        metrics = report["canaries"]["metrics_v2"]
        coverage = metrics["coverage"]
        self.assertEqual(coverage["rows"], 660)
        self.assertEqual(coverage["rows_raw"], 660)
        self.assertEqual(coverage["duplicate_ts"], 0)
        self.assertTrue(coverage["duplicate_ok"])
        self.assertEqual(metrics["last_ts"], "2027-01-01T13:02:00Z")
        self.assertEqual(coverage["last_ts"], "2027-01-01T13:02:00Z")
        self.assertEqual(metrics["errors"], 0)
        self.assertEqual(metrics["differences"], 0)
        self.assertEqual(metrics["malformed_lines"], 0)
        for field in ("rows_ok", "gap_ok", "first_ok", "last_ok", "ok"):
            self.assertTrue(coverage[field], field)
        self.assertNotIn("canary_duplicate_ts:metrics_v2", report["drift"])
        self.assertNotIn("canary_malformed:metrics_v2", report["drift"])
        self.assertEqual(report["drift"], [])
        self.assertFalse(report["ok"])

        gate = self._verify("2027-01-01T13:15:00Z")
        gate_coverage = gate["canaries"]["metrics_v2"]["coverage"]
        self.assertEqual(gate_coverage["rows"], 660)
        self.assertEqual(gate_coverage["min_rows"], 660)
        self.assertTrue(gate_coverage["rows_ok"])
        self.assertTrue(gate_coverage["ok"])
        self.assertEqual(gate["drift"], [])
        self.assertTrue(gate["ok"])
        self.assertEqual(gate["lift_gates"]["gates"]["G2"]["status"], "go")

    def test_1302_miss_without_catchup_drifts_coverage_low_at_gate(self) -> None:
        self._write_doc(pending=False)
        self._enter_post_closeout()
        self._write_precloseout_canaries()
        gate = self._verify("2027-01-01T13:15:00Z")
        coverage = gate["canaries"]["metrics_v2"]["coverage"]
        self.assertEqual(coverage["rows"], 659)
        self.assertEqual(coverage["min_rows"], 660)
        self.assertFalse(coverage["rows_ok"])
        self.assertEqual(gate["drift"], ["canary_coverage_low:metrics_v2"])
        self.assertEqual(gate["lift_gates"]["gates"]["G2"]["status"], "no_go")


class Track4LiftGateTests(Track4OnWeekFixture):
    def _write_facts(
        self,
        *,
        freeze: bool = True,
        lifted: bool = False,
        g6: bool = True,
        g4: bool = True,
        g5: bool = True,
    ) -> None:
        path = self.home / "shared" / "memory" / "facts.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = ["# Shared facts", ""]
        if freeze:
            lines.append(
                "- [2026-12-22] rewrite.freeze — active=true; "
                "decision=rewrite.option-c-scope-and-freeze-2026-12-22; "
                "since=2026-12-22; mode=rewrite-slices; resume=Track 4 (from cli)"
            )
            if lifted:
                lines.append(
                    "- [2027-01-02] rewrite.freeze — active=false; "
                    "decision=rewrite.option-c-scope-and-freeze-2026-12-22; "
                    "since=2026-12-22; mode=rewrite-slices; resume=Track 4 (from cli)"
                )
        if g6:
            lines.append(
                "- [2026-12-28] rewrite.g6.deferral-2026-12-28 — "
                "status=deferred; deferred_scope=retirement PR removing the five flags; "
                "re-audit=2027-01-15T13:15Z; owner=main; recorded=2026-12-28 (from main)"
            )
        if g4:
            lines.append(
                "- [2027-01-01] rewrite.g4.parity-verdict — "
                "status=green; verdict=pass; owner=reviewer (from reviewer)"
            )
        if g5:
            lines.append(
                "- [2027-01-01] rewrite.g5.retirement-reaudit — "
                "status=green; owner=ops (from ops)"
            )
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        self._write_reaudit_schedule()

    def _write_freeze_facts(self, freeze_lines: list[str]) -> None:
        path = self.home / "shared" / "memory" / "facts.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = ["# Shared facts", ""]
        for item in freeze_lines:
            lines.append(f"- [2026-12-22] rewrite.freeze — {item} (from cli)")
        lines.extend(
            [
                "- [2026-12-28] rewrite.g6.deferral-2026-12-28 — "
                "status=deferred; deferred_scope=retirement PR removing the five flags; "
                "re-audit=2027-01-15T13:15Z; owner=main; recorded=2026-12-28 (from main)",
                "- [2027-01-01] rewrite.g4.parity-verdict — "
                "status=green; verdict=pass; owner=reviewer (from reviewer)",
                "- [2027-01-01] rewrite.g5.retirement-reaudit — "
                "status=green; owner=ops (from ops)",
            ]
        )
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def _write_reaudit_schedule(self) -> None:
        path = self.config / "schedules.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        if not any(
            item.get("id") == REAUDIT_SCHEDULE["id"]
            for item in data
            if isinstance(item, dict)
        ):
            data.append(copy.deepcopy(REAUDIT_SCHEDULE))
        path.write_text(json.dumps(data), encoding="utf-8")

    def _write_verdict_facts(self, g4_lines: list[str], g5_lines: list[str]) -> None:
        path = self.home / "shared" / "memory" / "facts.md"
        lines = [
            "# Shared facts",
            "",
            "- [2026-12-22] rewrite.freeze — active=true; "
            "decision=rewrite.option-c-scope-and-freeze-2026-12-22; "
            "since=2026-12-22; mode=rewrite-slices; resume=Track 4 (from cli)",
            "- [2026-12-28] rewrite.g6.deferral-2026-12-28 — "
            "status=deferred; deferred_scope=retirement PR removing the five flags; "
            "re-audit=2027-01-15T13:15Z; owner=main; recorded=2026-12-28 (from main)",
            *g4_lines,
            *g5_lines,
        ]
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def _write_backlog(self) -> None:
        path = self.home / "org" / "SELF-IMPROVEMENT.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "# Self-improvement loop\n\n"
            "## Backlog\n\n"
            "| ID | Area | Item | Size | Status | Notes |\n"
            "|---|---|---|---|---|---|\n"
            "| SI-001 | tooling | Fixture row | S | ready | "
            "Cites docs/behaviour-contract.md section 6. |\n",
            encoding="utf-8",
        )

    def _write_lift_day_schedules(self) -> None:
        path = self.config / "schedules.json"
        data = [
            item
            for item in json.loads(path.read_text(encoding="utf-8"))
            if not (
                isinstance(item, dict) and item.get("id") in LIFT_DAY_SCHEDULE_IDS
            )
        ]
        for schedule in LIFT_DAY_SCHEDULES + CANARY_SHADOW_SCHEDULES:
            data.append(copy.deepcopy(schedule))
        path.write_text(json.dumps(data), encoding="utf-8")

    def _replace_lift_day_schedule(
        self, schedule_id: str, *, drop: tuple[str, ...] = (), **changes: object
    ) -> None:
        path = self.config / "schedules.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        for item in data:
            if isinstance(item, dict) and item.get("id") == schedule_id:
                for key in drop:
                    item.pop(key, None)
                item.update(changes)
        path.write_text(json.dumps(data), encoding="utf-8")

    def _remove_lift_day_schedule(self, schedule_id: str) -> None:
        path = self.config / "schedules.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data = [
            item
            for item in data
            if not (isinstance(item, dict) and item.get("id") == schedule_id)
        ]
        path.write_text(json.dumps(data), encoding="utf-8")

    def _write_self_improvement_schedule(self) -> None:
        path = self.config / "schedules.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        if not any(item.get("id") == "sched_self_improvement" for item in data):
            data.append(
                {
                    "id": "sched_self_improvement",
                    "agent": "main",
                    "every": "15m",
                    "enabled": True,
                    "type": "task",
                    "priority": "normal",
                }
            )
        if not any(
            item.get("id") == REAUDIT_SCHEDULE["id"]
            for item in data
            if isinstance(item, dict)
        ):
            data.append(copy.deepcopy(REAUDIT_SCHEDULE))
        path.write_text(json.dumps(data), encoding="utf-8")

    def _all_green(self, *, pre_clock: bool = False) -> None:
        self._write_facts()
        self._write_backlog()
        self._write_self_improvement_schedule()
        self._write_lift_day_schedules()
        if pre_clock:
            self._write_doc(pending=True)
            self._full_week_before_closeout()
        else:
            self._write_doc(pending=False)
            self._write_expansion_run()
            self._full_week()
            self._enter_post_closeout()

    def test_pre_clock_gates_are_pending_not_go(self) -> None:
        self._all_green(pre_clock=True)
        report = self._verify("2026-12-30T23:00:00Z")
        gates = report["lift_gates"]
        self.assertEqual(gates["verdict"], "PENDING")
        self.assertFalse(gates["go"])
        self.assertEqual(gates["gates"]["G1"]["status"], "pending")
        self.assertEqual(gates["gates"]["G3"]["status"], "pending")
        self.assertEqual(gates["gates"]["G2"]["status"], "go")
        self.assertEqual(gates["gates"]["G4"]["status"], "manual")
        self.assertEqual(gates["gates"]["G5"]["status"], "manual")
        self.assertEqual(gates["gates"]["G6"]["status"], "go")
        self.assertEqual(gates["gates"]["G7"]["status"], "go")
        self.assertEqual(len(gates["blocking"]), 4)
        self.assertTrue(gates["blocking"][0].startswith("G1:pending:"))
        self.assertTrue(gates["blocking"][1].startswith("G3:pending:"))
        self.assertEqual(gates["blocking"][2], "G4:manual:record_future")
        self.assertEqual(gates["blocking"][3], "G5:manual:record_future")

    def test_all_green_fixture_is_go(self) -> None:
        self._all_green()
        report = self._verify("2027-01-01T13:15:00Z")
        self.assertTrue(report["ok"])
        self.assertEqual(report["drift"], [])
        self.assertTrue(report["restart_records"]["process"]["ok"])
        self.assertTrue(report["restart_records"]["web"]["ok"])
        self.assertTrue(report["supervisor"]["window_ok"])
        self.assertTrue(report["supervisor"]["fresh_ok"])
        gates = report["lift_gates"]
        self.assertEqual(gates["verdict"], "GO")
        self.assertTrue(gates["go"])
        self.assertEqual(gates["blocking"], [])
        g1_evidence = gates["gates"]["G1"]["evidence"]
        self.assertIn("restart_records_ok=True", g1_evidence)
        self.assertIn("window_ok=True", g1_evidence)
        self.assertIn("fresh_ok=True", g1_evidence)
        for name in ("G1", "G2", "G3", "G4", "G5", "G6", "G7"):
            self.assertEqual(gates["gates"][name]["status"], "go", name)
            self.assertTrue(gates["gates"][name]["evidence"])
        rendered = track4_onweek.render(report)
        self.assertIn("restart records process: present=True", rendered)
        self.assertIn("restart records web: present=True", rendered)
        self.assertIn("window_ok=True fresh_ok=True", rendered)

        expansion = report["expansion"]
        self.assertTrue(expansion["after_row_recorded"])
        self.assertTrue(expansion["after_row_ok"])
        self.assertTrue(expansion["audits_refreshed"])
        self.assertTrue(expansion["closeout_evidence_ok"])
        for doc in (
            "docs/rewrite-retirement-audit.md",
            "docs/rewrite-si-loop-readiness-audit.md",
        ):
            info = expansion["audits"][doc]
            self.assertTrue(info["present"])
            self.assertTrue(info["ok"])
            self.assertEqual(info["refresh_date"], "2026-12-31T03:30:00Z")
        self.assertIn("after_row_recorded=True", gates["gates"]["G3"]["evidence"])
        self.assertIn("audits_refreshed=True", gates["gates"]["G3"]["evidence"])
        rendered = track4_onweek.render(report)
        self.assertIn("after_row_recorded=True", rendered)
        self.assertIn("audits_refreshed=True", rendered)
        body = track4_onweek._message_body(report, self.home / "report.json")
        self.assertIn("after_row_recorded=True", body)
        self.assertIn("audits_refreshed=True", body)

    def test_g1_missing_process_restart_record_is_no_go(self) -> None:
        self._all_green()
        self.process_record.unlink()
        report = self._verify("2027-01-01T13:15:00Z")
        self.assertIn("restart_process_missing", report["drift"])
        self.assertFalse(report["restart_records"]["process"]["present"])
        self.assertFalse(report["restart_records"]["process"]["ok"])
        gates = report["lift_gates"]
        self.assertEqual(gates["gates"]["G1"]["status"], "no_go")
        self.assertIn("restart_process_missing", gates["gates"]["G1"]["drift"])
        self.assertNotEqual(gates["verdict"], "GO")

    def test_g1_pre_switch_process_restart_record_is_stale(self) -> None:
        self._all_green()
        self.process_record.write_text(
            json.dumps(
                {
                    "pid": 1,
                    "build": "c74a0c7",
                    "started_at": "2026-12-25T13:04:04Z",
                }
            ),
            encoding="utf-8",
        )
        report = self._verify("2027-01-01T13:15:00Z")
        self.assertIn("restart_process_stale:2026-12-25T13:04:04Z", report["drift"])
        self.assertFalse(report["restart_records"]["process"]["ok"])
        gates = report["lift_gates"]
        self.assertEqual(gates["gates"]["G1"]["status"], "no_go")
        self.assertIn(
            "restart_process_stale:2026-12-25T13:04:04Z",
            gates["gates"]["G1"]["drift"],
        )
        for label, payload, token in (
            ("missing_started_at", {"build": "c74a0c7"}, "restart_process_stale:missing"),
            (
                "unparseable_started_at",
                {"build": "c74a0c7", "started_at": "not-a-timestamp"},
                "restart_process_stale:missing",
            ),
            (
                "future_started_at",
                {"build": "c74a0c7", "started_at": "2027-01-02T00:00:00Z"},
                "restart_process_future:2027-01-02T00:00:00Z",
            ),
        ):
            with self.subTest(case=label):
                self.process_record.write_text(json.dumps(payload), encoding="utf-8")
                report = self._verify("2027-01-01T13:15:00Z")
                self.assertIn(token, report["drift"])
                self.assertFalse(report["restart_records"]["process"]["ok"])
                self.assertEqual(report["lift_gates"]["gates"]["G1"]["status"], "no_go")

    def test_g1_malformed_web_restart_record_is_invalid(self) -> None:
        self._all_green()
        self.web_record.write_text("{not json", encoding="utf-8")
        report = self._verify("2027-01-01T13:15:00Z")
        self.assertIn("restart_web_invalid", report["drift"])
        self.assertFalse(report["restart_records"]["web"]["ok"])
        gates = report["lift_gates"]
        self.assertEqual(gates["gates"]["G1"]["status"], "no_go")
        self.assertIn("restart_web_invalid", gates["gates"]["G1"]["drift"])
        for label, payload in (
            ("not_object", []),
            (
                "empty_build",
                {"pid": 2, "build": "", "started_at": "2026-12-29T00:03:38Z"},
            ),
        ):
            with self.subTest(case=label):
                self.web_record.write_text(json.dumps(payload), encoding="utf-8")
                report = self._verify("2027-01-01T13:15:00Z")
                self.assertIn("restart_web_invalid", report["drift"])
                self.assertFalse(report["restart_records"]["web"]["ok"])

    def test_g1_pre_switch_web_restart_record_is_stale(self) -> None:
        self._all_green()
        self.web_record.write_text(
            json.dumps(
                {
                    "pid": 2,
                    "build": "c74a0c7",
                    "started_at": "2026-12-25T13:04:02Z",
                }
            ),
            encoding="utf-8",
        )
        report = self._verify("2027-01-01T13:15:00Z")
        self.assertIn("restart_web_stale:2026-12-25T13:04:02Z", report["drift"])
        self.assertFalse(report["restart_records"]["web"]["ok"])
        gates = report["lift_gates"]
        self.assertEqual(gates["gates"]["G1"]["status"], "no_go")
        self.assertIn(
            "restart_web_stale:2026-12-25T13:04:02Z",
            gates["gates"]["G1"]["drift"],
        )

    def test_g1_supervisor_log_without_window_rows_is_no_go(self) -> None:
        self._all_green(pre_clock=True)
        self.supervisor_log.write_text(
            "[2026-12-25T12:58:00Z] supervisor pre-flip line\n"
            "[2026-12-25T13:04:04Z] supervisor pre-flip line 2\n",
            encoding="utf-8",
        )
        report = self._verify("2026-12-30T23:00:00Z", fresh_supervisor=False)
        self.assertIn("supervisor_log_no_window_rows", report["drift"])
        supervisor = report["supervisor"]
        self.assertTrue(supervisor["present"])
        self.assertFalse(supervisor["in_window"])
        self.assertFalse(supervisor["window_ok"])
        self.assertFalse(supervisor["fresh_ok"])
        self.assertFalse(supervisor["ok"])
        gates = report["lift_gates"]
        self.assertEqual(gates["gates"]["G1"]["status"], "no_go")
        self.assertIn(
            "supervisor_log_no_window_rows", gates["gates"]["G1"]["drift"]
        )

    def test_g1_stale_supervisor_log_is_no_go(self) -> None:
        self._all_green(pre_clock=True)
        self.supervisor_log.write_text(
            "[2026-12-25T13:04:05Z] supervisor started: pid=1, build=fixture\n"
            "[2026-12-30T20:00:00Z] supervisor heartbeat: pid=1\n",
            encoding="utf-8",
        )
        report = self._verify("2026-12-30T23:00:00Z", fresh_supervisor=False)
        self.assertIn("supervisor_log_stale:2026-12-30T20:00:00Z", report["drift"])
        supervisor = report["supervisor"]
        self.assertTrue(supervisor["window_ok"])
        self.assertFalse(supervisor["fresh_ok"])
        self.assertFalse(supervisor["ok"])
        gates = report["lift_gates"]
        self.assertEqual(gates["gates"]["G1"]["status"], "no_go")
        self.assertIn(
            "supervisor_log_stale:2026-12-30T20:00:00Z",
            gates["gates"]["G1"]["drift"],
        )

    def test_g1_late_supervisor_log_start_is_g1_drift(self) -> None:
        self._all_green(pre_clock=True)
        self.supervisor_log.write_text(
            "[2026-12-25T15:00:00Z] supervisor started: pid=1, build=fixture\n"
            "[2026-12-30T23:00:00Z] supervisor heartbeat: pid=1\n",
            encoding="utf-8",
        )
        report = self._verify("2026-12-30T23:00:00Z", fresh_supervisor=False)
        self.assertIn("supervisor_log_late_start:2026-12-25T15:00:00Z", report["drift"])
        self.assertEqual(report["lift_gates"]["gates"]["G1"]["status"], "no_go")
        self.assertNotEqual(report["lift_gates"]["verdict"], "GO")

    def test_g3_zero_in_window_expansion_runs_after_row_is_no_go(self) -> None:
        self._all_green()
        self._write_expansion_rows([])
        report = self._verify("2027-01-01T13:15:00Z")
        gates = report["lift_gates"]
        self.assertEqual(report["expansion"]["runs"], 0)
        self.assertEqual(report["expansion"]["runs_in_window"], 0)
        self.assertEqual(report["expansion"]["runs_total"], 0)
        self.assertEqual(report["expansion"]["baseline_runs"], 0)
        self.assertEqual(gates["gates"]["G3"]["status"], "no_go")
        self.assertIn("G3:no_go:expansion_runs_zero", gates["blocking"])
        self.assertIn(
            "runs=0 window=2026-12-24T03:15:00Z..2026-12-31T03:15:00Z",
            gates["gates"]["G3"]["evidence"],
        )
        self.assertEqual(gates["verdict"], "NO-GO")
        self.assertEqual(report["drift"], [])

    def test_g3_missing_after_row_keeps_closeout_not_green_reason(self) -> None:
        self._all_green()
        self._write_doc(pending=True)
        report = self._verify("2027-01-01T13:15:00Z")
        gates = report["lift_gates"]
        self.assertEqual(report["expansion"]["runs_in_window"], 1)
        self.assertEqual(gates["gates"]["G3"]["status"], "no_go")
        self.assertIn("expansion_closeout_missing", gates["gates"]["G3"]["drift"])
        self.assertIn("expansion_after_row_pending", gates["gates"]["G3"]["drift"])
        self.assertTrue(
            any(item.startswith("G3:no_go:expansion_") for item in gates["blocking"])
        )
        self.assertNotIn("expansion_runs_zero", gates["blocking"])
        self.assertEqual(gates["verdict"], "NO-GO")

    def test_g3_expansion_rows_outside_window_not_counted(self) -> None:
        cases = (
            ("before", "2026-12-24T03:14:59Z"),
            ("after", "2026-12-31T03:15:01Z"),
        )
        for label, stamp in cases:
            with self.subTest(case=label):
                self._all_green()
                self._write_expansion_rows(
                    [{"profile": "track3-expansion-2026-12", "ts": stamp}]
                )
                report = self._verify("2027-01-01T13:15:00Z")
                self.assertEqual(report["expansion"]["runs_in_window"], 0)
                self.assertEqual(report["expansion"]["runs_total"], 1)
                self.assertEqual(report["lift_gates"]["gates"]["G3"]["status"], "no_go")
                self.assertIn(
                    "G3:no_go:expansion_runs_zero",
                    report["lift_gates"]["blocking"],
                )

    def test_g3_expansion_rows_at_window_bounds_counted(self) -> None:
        for stamp in ("2026-12-24T03:15:00Z", "2026-12-31T03:15:00Z"):
            with self.subTest(stamp=stamp):
                self._all_green()
                self._write_expansion_rows(
                    [{"profile": "track3-expansion-2026-12", "ts": stamp}]
                )
                report = self._verify("2027-01-01T13:15:00Z")
                self.assertEqual(report["expansion"]["runs_in_window"], 1)
                self.assertEqual(report["lift_gates"]["gates"]["G3"]["status"], "go")
                self.assertEqual(report["lift_gates"]["verdict"], "GO")

    def test_g3_baseline_only_rows_zero_expansion_runs(self) -> None:
        self._all_green()
        self._write_expansion_rows(
            [
                {"profile": "baseline", "ts": "2026-12-25T13:00:00Z"},
                {"profile": "baseline", "ts": "2026-12-26T13:00:00Z"},
            ]
        )
        report = self._verify("2027-01-01T13:15:00Z")
        self.assertEqual(report["expansion"]["runs"], 0)
        self.assertEqual(report["expansion"]["runs_in_window"], 0)
        self.assertEqual(report["expansion"]["baseline_runs"], 2)
        self.assertEqual(report["expansion"]["baseline_runs_in_window"], 2)
        self.assertEqual(report["lift_gates"]["gates"]["G3"]["status"], "no_go")
        self.assertIn(
            "G3:no_go:expansion_runs_zero", report["lift_gates"]["blocking"]
        )

    def test_g3_in_window_expansion_row_is_go(self) -> None:
        self._all_green()
        self._write_expansion_rows(
            [{"profile": "track3-expansion-2026-12", "ts": "2026-12-25T13:00:00Z"}]
        )
        report = self._verify("2027-01-01T13:15:00Z")
        gates = report["lift_gates"]
        self.assertEqual(report["expansion"]["runs_in_window"], 1)
        self.assertEqual(gates["gates"]["G3"]["status"], "go")
        self.assertIn(
            "runs=1 window=2026-12-24T03:15:00Z..2026-12-31T03:15:00Z",
            gates["gates"]["G3"]["evidence"],
        )
        self.assertEqual(gates["verdict"], "GO")

    def test_g3_zero_rows_before_verify_at_still_pending(self) -> None:
        self._all_green(pre_clock=True)
        for iso in ("2026-12-30T23:00:00Z", "2026-12-31T03:29:59Z"):
            with self.subTest(iso=iso):
                report = self._verify(iso)
                gates = report["lift_gates"]
                self.assertEqual(report["expansion"]["runs_in_window"], 0)
                self.assertEqual(gates["gates"]["G3"]["status"], "pending")
                self.assertNotIn("expansion_runs_zero", json.dumps(report))

    def test_g3_pending_marker_after_verify_is_no_go(self) -> None:
        self._all_green()
        self._write_doc(pending=True)
        report = self._verify("2027-01-01T13:15:00Z")
        self.assertIn("expansion_after_row_pending", report["drift"])
        self.assertIn("expansion_closeout_missing", report["drift"])
        self.assertTrue(report["expansion"]["after_row_pending"])
        self.assertFalse(report["expansion"]["after_row_ok"])
        self.assertFalse(report["expansion"]["closeout_evidence_ok"])
        self.assertEqual(report["expansion"]["status"], "missing")
        gates = report["lift_gates"]
        self.assertEqual(gates["gates"]["G3"]["status"], "no_go")
        self.assertIn("expansion_after_row_pending", gates["gates"]["G3"]["drift"])
        self.assertIn("after_row_recorded=False", gates["gates"]["G3"]["evidence"])

    def test_g3_malformed_after_row_is_no_go(self) -> None:
        cases = (
            "After row: recorded.",
            "After row: baseline 0/0 recorded.",
            "After row: expansion 0/0 recorded.",
            "After row: baseline x/y vs expansion x/y recorded.",
            "After row: not yet recorded (baseline 0/0 vs expansion 0/0).",
            "After row: baseline 0/0 vs expansion 0/0 not recorded yet.",
            "After row: unrecorded; baseline 0/0 vs expansion 0/0.",
            "After row is missing (baseline 0/0 vs expansion 0/0).",
            "After row: baseline 0/0 vs expansion 0/0 not yet available.",
            "The after row has not been recorded; baseline 0/0 vs expansion 0/0.",
            "After row may show baseline 10 vs expansion 20.",
            "After row would show baseline 10 vs expansion 20 for every flag.",
            "After row could record baseline 10 vs expansion 20.",
            "After row baseline 10 vs expansion 20 only if the audit passes.",
            "Whether the after row baseline 10 vs expansion 20 is recorded is unknown.",
            "After row baseline 10 vs expansion 20?",
            "After row baseline 10 vs expansion 20 unless the window closes early.",
            "If the after row shows baseline 10 vs expansion 20, close-out passes.",
            "After row baseline 10 vs expansion 20 is tentative.",
            "After row baseline 10 vs expansion 20 will be recorded on 2026-12-31.",
            "After row baseline 10 vs expansion 20 is planned.",
            "After row: baseline 91, expansion 2122 (subject to review).",
            "After row: baseline 91, expansion 2122 (preliminary).",
            "After row: baseline 91, expansion 2122 (provisional).",
            "After row: baseline 91, expansion 2122 (draft).",
            "After row: baseline 91, expansion 2122 (interim).",
            "After row: baseline 91, expansion 2122 (unofficial).",
            "After row: baseline 91, expansion 2122 so far.",
            "After row: baseline 91, expansion 2122 for now.",
            "After row: baseline 91, expansion 2122 (unconfirmed).",
            "After row: baseline 91, expansion 2122, though disputed.",
            "After row: baseline 91, expansion 2122 (provisional) and subject to later audit.",
            "After row: baseline 91, expansion 2122 (with caveats).",
            "After row is estimated to show 4 expansion rows vs baseline 2.",
            "After row: baseline 91, expansion 2122 reportedly.",
            "After row: baseline 91, expansion 2122 supposed to have.",
            "After row: baseline 91, expansion 2122 in theory.",
            "After row: baseline 91, expansion 2122 roughly.",
            "After row: baseline 91, expansion 2122 seems to show.",
            "After row: baseline 91, expansion 2122 appears to have.",
            "After row: baseline 91, expansion 2122 apparently.",
            "After row: baseline 91, expansion 2122 believed to have.",
            "After row: baseline 91, expansion 2122 still under review.",
            "After row: baseline 91, expansion 2122 we think.",
            "After row: baseline 91, expansion 2122 TBD.",
            "After row: baseline 91, expansion 2122 assumption.",
            "After row: baseline 91, expansion 2122 reported.",
            "After row: baseline 91, expansion 2122 approximately.",
            "After row: baseline 91, expansion 2122 unverified.",
        )
        for after_row in cases:
            with self.subTest(after_row=after_row):
                self._all_green()
                (self.docs / "behaviour-contract.md").write_text(
                    f"# Contract\n\n## 14. Limits, spend and provider\n\n{after_row}\n",
                    encoding="utf-8",
                )
                report = self._verify("2027-01-01T13:15:00Z")
                self.assertIn("expansion_after_row_missing", report["drift"])
                self.assertIn("expansion_closeout_missing", report["drift"])
                self.assertFalse(report["expansion"]["after_row_pending"])
                self.assertFalse(report["expansion"]["after_row_recorded"])
                self.assertFalse(report["expansion"]["after_row_ok"])
                self.assertEqual(report["lift_gates"]["gates"]["G3"]["status"], "no_go")
                self.assertIn(
                    "expansion_after_row_missing",
                    report["lift_gates"]["gates"]["G3"]["drift"],
                )

    def test_g3_recorded_after_row_positive_shapes(self) -> None:
        cases = (
            "After row: baseline 0/0 vs expansion 0/0 recorded.",
            "After row (2026-12-24T03:15:00Z..2026-12-31T03:15:00Z): "
            "baseline 3 runs vs expansion 1895 runs; completion 100% vs 100%; "
            "failures per run 0 vs 0; cost per merge $0.01 vs $0.01 recorded.",
            "After row: baseline 3 runs vs expansion 2000 runs; failures per "
            "run 0 vs 0; 0 failed; cost per merge $0.01 vs $0.01 recorded.",
        )
        for after_row in cases:
            with self.subTest(after_row=after_row):
                self._all_green()
                (self.docs / "behaviour-contract.md").write_text(
                    f"# Contract\n\n## 14. Limits, spend and provider\n\n{after_row}\n",
                    encoding="utf-8",
                )
                report = self._verify("2027-01-01T13:15:00Z")
                self.assertNotIn("expansion_after_row_missing", report["drift"])
                self.assertNotIn("expansion_closeout_missing", report["drift"])
                self.assertFalse(report["expansion"]["after_row_pending"])
                self.assertTrue(report["expansion"]["after_row_recorded"])
                self.assertTrue(report["expansion"]["after_row_ok"])
                self.assertEqual(report["lift_gates"]["gates"]["G3"]["status"], "go")

    def test_g3_stale_or_missing_retirement_audit_refresh_fails_closed(self) -> None:
        cases = (
            ("stale_timestamp", "Refreshed 2026-12-31T03:29:59Z\n", "2026-12-31T03:29:59Z", False),
            ("stale_date_only", "Updated 2026-12-30\n", "2026-12-30", False),
            ("missing_marker", "# Retirement audit\n\nno refresh marker\n", "missing", False),
            ("missing_doc", None, None, True),
        )
        doc = "docs/rewrite-retirement-audit.md"
        for label, content, value, absent in cases:
            with self.subTest(case=label):
                self._all_green()
                path = self.docs / "rewrite-retirement-audit.md"
                if absent:
                    path.unlink()
                    expected = f"expansion_audit_refresh_missing:{doc}"
                else:
                    path.write_text(content, encoding="utf-8")
                    expected = f"expansion_audit_stale:{doc}:{value}"
                report = self._verify("2027-01-01T13:15:00Z")
                self.assertIn(expected, report["drift"])
                self.assertEqual(report["lift_gates"]["gates"]["G3"]["status"], "no_go")
                self.assertIn(f"G3:no_go:{expected}", report["lift_gates"]["blocking"])
                self.assertFalse(report["expansion"]["closeout_evidence_ok"])
                self.assertFalse(report["expansion"]["audits"][doc]["ok"])

    def test_g3_stale_or_missing_readiness_audit_refresh_fails_closed(self) -> None:
        cases = (
            ("stale_timestamp", "Refreshed 2026-12-30T23:00:00Z\n", "2026-12-30T23:00:00Z", False),
            ("stale_date_only", "Refreshed 2026-12-30\n", "2026-12-30", False),
            ("missing_marker", "# SI loop readiness audit\n\nno refresh marker\n", "missing", False),
            ("missing_doc", None, None, True),
        )
        doc = "docs/rewrite-si-loop-readiness-audit.md"
        for label, content, value, absent in cases:
            with self.subTest(case=label):
                self._all_green()
                path = self.docs / "rewrite-si-loop-readiness-audit.md"
                if absent:
                    path.unlink()
                    expected = f"expansion_audit_refresh_missing:{doc}"
                else:
                    path.write_text(content, encoding="utf-8")
                    expected = f"expansion_audit_stale:{doc}:{value}"
                report = self._verify("2027-01-01T13:15:00Z")
                self.assertIn(expected, report["drift"])
                self.assertEqual(report["lift_gates"]["gates"]["G3"]["status"], "no_go")
                self.assertIn(f"G3:no_go:{expected}", report["lift_gates"]["blocking"])
                self.assertFalse(report["expansion"]["audits_refreshed"])
                self.assertFalse(report["expansion"]["audits"][doc]["ok"])

    def test_g3_future_audit_refresh_fails_closed(self) -> None:
        docs = (
            "rewrite-retirement-audit.md",
            "rewrite-si-loop-readiness-audit.md",
        )
        markers = (
            ("Refreshed 2027-01-02T00:00:00Z", "2027-01-02T00:00:00Z"),
            ("Updated 2027-01-02", "2027-01-02"),
        )
        for name in docs:
            for marker, expected_date in markers:
                with self.subTest(doc=name, marker=marker):
                    self._all_green()
                    (self.docs / name).write_text(
                        f"# audit\n\n{marker}\n", encoding="utf-8"
                    )
                    report = self._verify("2027-01-01T13:15:00Z")
                    token = f"expansion_audit_future:docs/{name}:{expected_date}"
                    self.assertIn(token, report["drift"])
                    self.assertIn(
                        f"G3:no_go:{token}",
                        report["lift_gates"]["blocking"],
                    )
                    self.assertEqual(
                        report["lift_gates"]["gates"]["G3"]["status"], "no_go"
                    )

    def test_g3_closeout_checks_are_time_gated_before_verify(self) -> None:
        self._all_green(pre_clock=True)
        for name in (
            "rewrite-retirement-audit.md",
            "rewrite-si-loop-readiness-audit.md",
        ):
            path = self.docs / name
            text = path.read_text(encoding="utf-8")
            path.write_text(
                "\n".join(
                    line
                    for line in text.splitlines()
                    if not line.startswith(("Refreshed ", "Updated "))
                )
                + "\n",
                encoding="utf-8",
            )
        report = self._verify("2026-12-30T23:00:00Z")
        self.assertEqual(report["drift"], [])
        self.assertEqual(report["expansion"]["status"], "pending")
        gates = report["lift_gates"]
        self.assertEqual(gates["gates"]["G3"]["status"], "pending")
        self.assertFalse(
            any(
                token.startswith(("expansion_after_row_", "expansion_audit_"))
                for token in report["drift"]
            )
        )

    def test_empty_static_shadow_log_is_g2_no_go(self) -> None:
        for stage in track4_onweek.SHADOW_STATIC_STAGES:
            with self.subTest(stage=stage):
                self._all_green()
                for other in track4_onweek.SHADOW_STATIC_STAGES:
                    self._write_shadow(
                        other,
                        [{"ts": "2026-12-25T13:03:00Z", "matched": True}],
                    )
                self._write_shadow(stage, [])
                report = self._verify("2027-01-01T13:15:00Z")
                self.assertIn(f"shadow_no_pre_flip_rows:{stage}", report["drift"])
                info = report["shadow_static"][stage]
                self.assertTrue(info["present"])
                self.assertEqual(info["rows"], 0)
                self.assertEqual(info["pre_flip_rows"], 0)
                self.assertEqual(info["matched_rows"], 0)
                self.assertTrue(info["static"])
                self.assertFalse(info["evidence_ok"])
                gates = report["lift_gates"]
                self.assertEqual(gates["gates"]["G2"]["status"], "no_go")
                self.assertNotEqual(gates["verdict"], "GO")
                self.assertFalse(report["ok"])

    def test_only_undated_static_shadow_row_is_g2_no_go(self) -> None:
        self._all_green()
        self._write_shadow(
            "guard_engine_v2",
            [{"ts": "not-a-timestamp", "matched": True}],
        )
        report = self._verify("2027-01-01T13:15:00Z")
        self.assertIn("shadow_undated:guard_engine_v2", report["drift"])
        self.assertIn("shadow_no_pre_flip_rows:guard_engine_v2", report["drift"])
        info = report["shadow_static"]["guard_engine_v2"]
        self.assertEqual(info["undated_rows"], 1)
        self.assertEqual(info["pre_flip_rows"], 0)
        self.assertEqual(info["matched_rows"], 1)
        self.assertFalse(info["evidence_ok"])
        gates = report["lift_gates"]
        self.assertEqual(gates["gates"]["G2"]["status"], "no_go")
        self.assertFalse(report["ok"])

    def test_static_shadow_pre_flip_error_row_is_g2_no_go(self) -> None:
        self._all_green()
        self._write_shadow(
            "guard_engine_v2",
            [
                {
                    "ts": "2026-12-25T13:03:34Z",
                    "matched": True,
                    "error": "SECRET_SHADOW_ERROR_TEXT",
                }
            ],
        )
        report = self._verify("2027-01-01T13:15:00Z")
        self.assertIn("shadow_error:guard_engine_v2", report["drift"])
        self.assertNotIn("shadow_no_pre_flip_rows:guard_engine_v2", report["drift"])
        self.assertNotIn("shadow_no_matched_rows:guard_engine_v2", report["drift"])
        self.assertNotIn("shadow_undated:guard_engine_v2", report["drift"])
        info = report["shadow_static"]["guard_engine_v2"]
        self.assertEqual(info["pre_flip_rows"], 1)
        self.assertEqual(info["matched_rows"], 1)
        self.assertEqual(info["error_rows"], 1)
        self.assertFalse(info["evidence_ok"])
        self.assertNotIn("SECRET_SHADOW_ERROR_TEXT", json.dumps(report))
        gates = report["lift_gates"]
        self.assertEqual(gates["gates"]["G2"]["status"], "no_go")
        self.assertFalse(report["ok"])

    def test_static_shadow_all_unmatched_pre_flip_rows_is_g2_no_go(self) -> None:
        self._all_green()
        self._write_shadow(
            "guard_engine_v2",
            [
                {"ts": "2026-12-25T13:01:00Z", "matched": False},
                {"ts": "2026-12-25T13:02:00Z", "matched": False},
            ],
        )
        report = self._verify("2027-01-01T13:15:00Z")
        self.assertIn("shadow_no_matched_rows:guard_engine_v2", report["drift"])
        self.assertNotIn("shadow_no_pre_flip_rows:guard_engine_v2", report["drift"])
        self.assertNotIn("shadow_error:guard_engine_v2", report["drift"])
        self.assertNotIn("shadow_undated:guard_engine_v2", report["drift"])
        info = report["shadow_static"]["guard_engine_v2"]
        self.assertEqual(info["pre_flip_rows"], 2)
        self.assertEqual(info["matched_rows"], 0)
        self.assertEqual(info["unmatched_rows"], 2)
        self.assertFalse(info["evidence_ok"])
        gates = report["lift_gates"]
        self.assertEqual(gates["gates"]["G2"]["status"], "no_go")
        self.assertFalse(report["ok"])

    def test_static_shadow_unmatched_rows_alone_keep_g2_go(self) -> None:
        self._all_green()
        self._write_shadow(
            "guard_engine_v2",
            [
                {"ts": "2026-12-25T13:01:00Z", "matched": False},
                {"ts": "2026-12-25T13:03:34Z", "matched": True},
            ],
        )
        report = self._verify("2027-01-01T13:15:00Z")
        self.assertEqual(report["drift"], [])
        info = report["shadow_static"]["guard_engine_v2"]
        self.assertEqual(info["matched_rows"], 1)
        self.assertEqual(info["unmatched_rows"], 1)
        self.assertTrue(info["evidence_ok"])
        self.assertEqual(report["lift_gates"]["gates"]["G2"]["status"], "go")
        self.assertTrue(report["ok"])

    def test_ineligible_flag_is_no_go_on_g1(self) -> None:
        self._all_green()
        self.env_path.write_text(
            POST_CLOSEOUT_ENV_LINES.replace(
                "AGENTS_GUARD_ENGINE_V2=on", "AGENTS_GUARD_ENGINE_V2=shadow"
            ),
            encoding="utf-8",
        )
        new_sha = hashlib.sha256(self.env_path.read_bytes()).hexdigest()
        with mock.patch.object(track4_onweek, "POST_CLOSEOUT_ENV_SHA256", new_sha):
            report = self._verify("2027-01-01T13:15:00Z")
        gates = report["lift_gates"]
        self.assertEqual(gates["verdict"], "NO-GO")
        self.assertEqual(gates["gates"]["G1"]["status"], "no_go")
        self.assertIn("flag_not_on:AGENTS_GUARD_ENGINE_V2", gates["gates"]["G1"]["drift"])
        self.assertTrue(any(item.startswith("G1:no_go:") for item in gates["blocking"]))
        self.assertFalse(report["ok"])

    def test_canary_drift_is_no_go_on_g2(self) -> None:
        self._all_green()
        self._append_row(
            "metrics_v2",
            {"ts": "2026-12-25T14:00:25Z", "flag": "on", "matched": False},
        )
        report = self._verify("2027-01-01T13:15:00Z")
        gates = report["lift_gates"]
        self.assertEqual(gates["verdict"], "NO-GO")
        self.assertEqual(gates["gates"]["G2"]["status"], "no_go")
        self.assertIn("canary_unmatched:metrics_v2", gates["gates"]["G2"]["drift"])
        self.assertTrue(any(item.startswith("G2:no_go:") for item in gates["blocking"]))

    def _metrics_gate_rows(self, count: int) -> list[dict]:
        first = datetime(2026, 12, 25, 13, 24, 5, tzinfo=timezone.utc)
        last = datetime(2027, 1, 1, 12, 54, 5, tzinfo=timezone.utc)
        step = (last - first) / (count - 1)
        stamps = [first + step * i for i in range(count)]
        return [
            {
                "ts": moment.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "flag": "on",
                "matched": True,
            }
            for moment in stamps
        ]

    def _write_metrics_gate_rows(self, count: int) -> None:
        self._write_canary("metrics_v2", self._metrics_gate_rows(count))

    @staticmethod
    def _gap_ledger_rows(
        *, jitter_seconds: int = 0, missed: set[int] | None = None
    ) -> list[dict]:
        """659 metrics_v2 rows with 13 missed 15m slots (30m gaps).

        The full nominal grid is 672 quarter-hour +25s slots through
        2027-01-01T13:00:25Z; dropping 13 non-adjacent slots leaves 659 rows
        whose gaps are exactly 1800s unless ``jitter_seconds`` shifts the rows
        around the first missed slot (row before -jitter, row after +jitter),
        producing the observed 1804s gap from one missed slot.
        """
        if missed is None:
            missed = {20 + 50 * index for index in range(13)}
        pivot = min(missed)
        first = datetime(2026, 12, 25, 13, 15, 25, tzinfo=timezone.utc)
        rows = []
        for index in range(672):
            if index in missed:
                continue
            moment = first + timedelta(minutes=15) * index
            if jitter_seconds and index == pivot - 1:
                moment -= timedelta(seconds=jitter_seconds)
            if jitter_seconds and index == pivot + 1:
                moment += timedelta(seconds=jitter_seconds)
            rows.append(
                {
                    "ts": moment.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "flag": "on",
                    "matched": True,
                }
            )
        return rows

    def _run_metrics_catchup(self, *, slot: str, now: str) -> None:
        wall = datetime(2030, 1, 2, 3, 4, 5, tzinfo=timezone.utc)

        class FixedDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return wall if tz else wall.replace(tzinfo=None)

        out = io.StringIO()
        with mock.patch.dict(os.environ, {"AGENTS_METRICS_V2": "on"}, clear=True):
            with mock.patch.object(shadow, "datetime", FixedDatetime):
                with contextlib.redirect_stdout(out):
                    rc = scheduler_job.main(
                        [
                            "--home",
                            str(self.home),
                            "--job",
                            "metrics-v2-shadow",
                            "--schedule-id",
                            "sched_metrics_v2_shadow",
                            "--slot",
                            slot,
                            "--now",
                            now,
                        ]
                    )
        self.assertEqual(rc, 0, out.getvalue())
        self.assertIn('"ok": true', out.getvalue())

    def test_gap_safe_backfill_ts_restores_gap_ok_and_g2_go(self) -> None:
        self._all_green()
        self._write_canary("metrics_v2", self._gap_ledger_rows(jitter_seconds=2))
        with self._coverage_waiver():
            before = self._verify("2027-01-01T13:15:00Z")
        coverage = before["canaries"]["metrics_v2"]["coverage"]
        self.assertEqual(coverage["rows"], 659)
        self.assertFalse(coverage["gap_ok"])
        self.assertEqual(coverage["max_unwaived_gap_seconds"], 1804)
        self.assertFalse(coverage["waived"])
        self.assertEqual(
            before["drift"],
            ["canary_coverage_low:metrics_v2", "canary_gap:metrics_v2"],
        )
        self.assertEqual(before["lift_gates"]["verdict"], "NO-GO")
        self.assertEqual(before["lift_gates"]["gates"]["G2"]["status"], "no_go")
        self.assertEqual(coverage["missed_slots_count"], 13)
        self.assertIn("2026-12-25T18:15:25Z", coverage["missed_slots"])

        self._run_metrics_catchup(
            slot="2026-12-25T18:15:19Z", now="2026-12-25T18:15:50Z"
        )
        ledger = [
            json.loads(line)
            for line in (self.shadow_dir / "metrics_v2.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
        ]
        appended = ledger[-1]
        self.assertEqual(appended["ts"], "2026-12-25T18:15:50Z")
        self.assertEqual(appended["check"], "metrics_v2")
        self.assertEqual(appended["flag"], "on")
        self.assertIs(appended["matched"], True)
        self.assertNotIn("error", appended)
        self.assertEqual(appended["changed_blocks"], [])

        after = self._verify("2027-01-01T13:15:00Z")
        coverage = after["canaries"]["metrics_v2"]["coverage"]
        self.assertEqual(coverage["rows"], 660)
        self.assertTrue(coverage["gap_ok"])
        self.assertEqual(coverage["max_unwaived_gap_seconds"], 1800)
        self.assertEqual(coverage["missed_slots_count"], 12)
        self.assertNotIn("2026-12-25T18:15:25Z", coverage["missed_slots"])
        self.assertEqual(after["drift"], [])
        self.assertEqual(after["lift_gates"]["verdict"], "GO")
        self.assertEqual(after["lift_gates"]["gates"]["G2"]["status"], "go")
        self.assertTrue(after["ok"])

    def test_659_row_waiver_applies_only_when_gap_is_at_most_30m(self) -> None:
        self._all_green()
        self._write_canary("metrics_v2", self._gap_ledger_rows(jitter_seconds=0))
        with self._coverage_waiver():
            ok_report = self._verify("2027-01-01T13:15:00Z")
        coverage = ok_report["canaries"]["metrics_v2"]["coverage"]
        self.assertEqual(coverage["rows"], 659)
        self.assertTrue(coverage["gap_ok"])
        self.assertEqual(coverage["max_unwaived_gap_seconds"], 1800)
        self.assertTrue(coverage["waived"])
        self.assertEqual(ok_report["drift"], [])
        self.assertEqual(ok_report["lift_gates"]["gates"]["G2"]["status"], "go")
        self.assertTrue(ok_report["ok"])

        self._write_canary("metrics_v2", self._gap_ledger_rows(jitter_seconds=2))
        with self._coverage_waiver():
            gap_report = self._verify("2027-01-01T13:15:00Z")
        coverage = gap_report["canaries"]["metrics_v2"]["coverage"]
        self.assertEqual(coverage["rows"], 659)
        self.assertFalse(coverage["gap_ok"])
        self.assertEqual(coverage["max_unwaived_gap_seconds"], 1804)
        self.assertFalse(coverage["waived"])
        self.assertEqual(
            gap_report["drift"],
            ["canary_coverage_low:metrics_v2", "canary_gap:metrics_v2"],
        )
        self.assertEqual(gap_report["lift_gates"]["gates"]["G2"]["status"], "no_go")

    def test_metrics_v2_cancellations_clock_stability_row_is_waived(self) -> None:
        self._all_green()
        rows = [
            row
            for row in self._gap_ledger_rows()
            if row["ts"] != "2026-12-31T23:00:25Z"
        ]
        rows.append(
            {
                "ts": "2026-12-31T23:00:24Z",
                "flag": "on",
                "matched": False,
                "error": "",
                "changed_blocks": ["cancellations"],
            }
        )
        self._write_canary("metrics_v2", rows)
        report = self._verify("2027-01-01T13:15:00Z")
        self.assertEqual(
            report["canaries"]["metrics_v2"]["waived_rows"],
            ["2026-12-31T23:00:24Z"],
        )
        self.assertEqual(report["drift"], ["canary_coverage_low:metrics_v2"])
        self.assertNotIn("canary_unmatched:metrics_v2", report["drift"])

        # Fail closed: a different changed_blocks at the same timestamp drifts.
        wrong_blocks = [dict(row) for row in rows]
        for row in wrong_blocks:
            if row["ts"] == "2026-12-31T23:00:24Z":
                row["changed_blocks"] = ["deliverables"]
        self._write_canary("metrics_v2", wrong_blocks)
        blocks_report = self._verify("2027-01-01T13:15:00Z")
        self.assertIn("canary_unmatched:metrics_v2", blocks_report["drift"])
        self.assertEqual(blocks_report["canaries"]["metrics_v2"]["waived_rows"], [])

        # Fail closed: the same signature at another timestamp drifts.
        wrong_ts = [dict(row) for row in rows]
        for row in wrong_ts:
            if row["ts"] == "2026-12-31T23:00:24Z":
                row["ts"] = "2026-12-31T23:15:24Z"
        self._write_canary("metrics_v2", wrong_ts)
        ts_report = self._verify("2027-01-01T13:15:00Z")
        self.assertIn("canary_unmatched:metrics_v2", ts_report["drift"])
        self.assertEqual(ts_report["canaries"]["metrics_v2"]["waived_rows"], [])

    def _coverage_waiver(self, key: str = "metrics_v2", **overrides):
        record = copy.deepcopy(track4_onweek.GATE_DAY_659_COVERAGE_WAIVER)
        record.update(overrides)
        return mock.patch.dict(track4_onweek.KNOWN_COVERAGE_WAIVERS, {key: record})

    def test_metrics_v2_gate_margin_is_visible_in_g2_evidence(self) -> None:
        self._all_green()
        self._write_metrics_gate_rows(660)
        report = self._verify("2027-01-01T13:15:00Z")
        self.assertEqual(report["drift"], [])
        coverage = report["canaries"]["metrics_v2"]["coverage"]
        self.assertEqual((coverage["rows"], coverage["min_rows"]), (660, 660))
        self.assertTrue(coverage["rows_ok"])
        gates = report["lift_gates"]
        self.assertEqual(gates["verdict"], "GO")
        self.assertEqual(gates["gates"]["G2"]["status"], "go")
        self.assertIn(
            "metrics_v2:rows=660/min_rows=660/full_week=660/"
            "rows_short_full_week=0",
            gates["gates"]["G2"]["evidence"],
        )

        self._write_metrics_gate_rows(659)
        report = self._verify("2027-01-01T13:15:00Z")
        self.assertEqual(report["drift"], ["canary_coverage_low:metrics_v2"])
        coverage = report["canaries"]["metrics_v2"]["coverage"]
        self.assertEqual((coverage["rows"], coverage["min_rows"]), (659, 660))
        self.assertFalse(coverage["rows_ok"])
        gates = report["lift_gates"]
        self.assertEqual(gates["verdict"], "NO-GO")
        self.assertEqual(gates["gates"]["G2"]["status"], "no_go")
        self.assertIn("canary_coverage_low:metrics_v2", gates["gates"]["G2"]["drift"])
        self.assertIn(
            "G2:no_go:canary_coverage_low:metrics_v2", gates["blocking"]
        )
        self.assertIn(
            "metrics_v2:rows=659/min_rows=660/full_week=660/"
            "rows_short_full_week=1",
            gates["gates"]["G2"]["evidence"],
        )

    def test_duplicate_canary_timestamp_fails_closed_on_g2(self) -> None:
        self._all_green()
        for stage in track4_onweek.CANARY_STAGES:
            path = self.shadow_dir / f"{stage}.jsonl"
            rows = [
                json.loads(line)
                for line in path.read_text(encoding="utf-8").splitlines()
            ]
            self._write_canary(stage, rows + [rows[len(rows) // 2]])
        report = self._verify("2027-01-01T13:15:00Z")
        self.assertIn("canary_duplicate_ts:metrics_v2", report["drift"])
        self.assertIn("canary_duplicate_ts:panel_static_v2", report["drift"])
        for stage in track4_onweek.CANARY_STAGES:
            info = report["canaries"][stage]
            coverage = info["coverage"]
            self.assertFalse(info["ok"])
            self.assertFalse(coverage["duplicate_ok"])
            self.assertEqual(coverage["duplicate_ts"], 1)
            self.assertEqual(coverage["duplicate_rows"], 1)
            self.assertEqual(
                (coverage["rows"], coverage["rows_raw"]),
                (671, 672),
            )
            self.assertTrue(coverage["rows_ok"])
            self.assertTrue(coverage["gap_ok"])
            self.assertTrue(coverage["first_ok"])
            self.assertTrue(coverage["last_ok"])
            self.assertFalse(coverage["ok"])
        gates = report["lift_gates"]
        self.assertEqual(gates["gates"]["G2"]["status"], "no_go")
        self.assertIn(
            "canary_duplicate_ts:metrics_v2",
            gates["gates"]["G2"]["drift"],
        )
        self.assertIn(
            "canary_duplicate_ts:panel_static_v2",
            gates["gates"]["G2"]["drift"],
        )
        self.assertFalse(report["ok"])

    def test_duplicate_timestamp_is_independent_of_gate_day_659_waiver(self) -> None:
        self._all_green()
        self._write_metrics_gate_rows(659)
        path = self.shadow_dir / "metrics_v2.jsonl"
        rows = [
            json.loads(line)
            for line in path.read_text(encoding="utf-8").splitlines()
        ]
        self._write_canary("metrics_v2", rows + [rows[len(rows) // 2]])
        with self._coverage_waiver():
            report = self._verify("2027-01-01T13:15:00Z")
        self.assertIn("canary_coverage_low:metrics_v2", report["drift"])
        self.assertIn("canary_duplicate_ts:metrics_v2", report["drift"])
        coverage = report["canaries"]["metrics_v2"]["coverage"]
        self.assertEqual((coverage["rows"], coverage["rows_raw"]), (659, 660))
        self.assertFalse(coverage["duplicate_ok"])
        self.assertFalse(coverage["waived"])
        self.assertFalse(coverage["ok"])
        self.assertEqual(report["lift_gates"]["gates"]["G2"]["status"], "no_go")

    def test_gate_day_659_row_recorded_waiver_applies_to_g2_go(self) -> None:
        self._all_green()
        self._write_metrics_gate_rows(659)
        with self._coverage_waiver():
            report = self._verify("2027-01-01T13:15:00Z")
        self.assertEqual(report["drift"], [])
        coverage = report["canaries"]["metrics_v2"]["coverage"]
        self.assertEqual((coverage["rows"], coverage["min_rows"]), (659, 660))
        self.assertTrue(coverage["rows_ok"])
        self.assertTrue(coverage["ok"])
        self.assertTrue(coverage["waived"])
        waiver = coverage["waiver"]
        self.assertEqual(waiver["stage"], "metrics_v2")
        self.assertEqual(waiver["rows"], 659)
        self.assertEqual(waiver["min_rows"], 660)
        self.assertEqual(waiver["slots"], 672)
        self.assertEqual(waiver["ratio"], 0.9807)
        self.assertGreaterEqual(waiver["ratio"], 0.98)
        gates = report["lift_gates"]
        self.assertEqual(gates["verdict"], "GO")
        self.assertEqual(gates["gates"]["G2"]["status"], "go")
        self.assertIn(
            "metrics_v2:rows=659/min_rows=660/full_week=660/"
            "rows_short_full_week=1/waived=true/stage=metrics_v2/"
            "rows=659/min_rows=660/ratio=0.9807",
            gates["gates"]["G2"]["evidence"],
        )
        self.assertTrue(report["ok"])

    def test_gate_day_658_rows_with_recorded_waiver_still_drifts(self) -> None:
        self._all_green()
        self._write_metrics_gate_rows(658)
        with self._coverage_waiver():
            report = self._verify("2027-01-01T13:15:00Z")
        self.assertEqual(report["drift"], ["canary_coverage_low:metrics_v2"])
        coverage = report["canaries"]["metrics_v2"]["coverage"]
        self.assertEqual((coverage["rows"], coverage["min_rows"]), (658, 660))
        self.assertFalse(coverage["rows_ok"])
        self.assertFalse(coverage["waived"])
        gates = report["lift_gates"]
        self.assertEqual(gates["verdict"], "NO-GO")
        self.assertEqual(gates["gates"]["G2"]["status"], "no_go")
        self.assertIn("G2:no_go:canary_coverage_low:metrics_v2", gates["blocking"])

    def test_coverage_waiver_rejected_on_gap_fail(self) -> None:
        self._all_green()
        rows = self._metrics_gate_rows(659)
        rows[300]["ts"] = rows[1]["ts"]
        self._write_canary("metrics_v2", rows)
        with self._coverage_waiver():
            report = self._verify("2027-01-01T13:15:00Z")
        coverage = report["canaries"]["metrics_v2"]["coverage"]
        self.assertFalse(coverage["gap_ok"])
        self.assertFalse(coverage["waived"])
        self.assertIn("canary_coverage_low:metrics_v2", report["drift"])
        self.assertIn("canary_gap:metrics_v2", report["drift"])
        self.assertEqual(report["lift_gates"]["gates"]["G2"]["status"], "no_go")

    def test_coverage_waiver_rejected_on_first_fail(self) -> None:
        self._all_green()
        rows = self._metrics_gate_rows(659)
        rows[0]["ts"] = "2026-12-25T14:30:25Z"
        self._write_canary("metrics_v2", rows)
        with self._coverage_waiver():
            report = self._verify("2027-01-01T13:15:00Z")
        coverage = report["canaries"]["metrics_v2"]["coverage"]
        self.assertFalse(coverage["first_ok"])
        self.assertFalse(coverage["waived"])
        self.assertIn("canary_coverage_low:metrics_v2", report["drift"])
        self.assertIn("canary_stale_start:metrics_v2", report["drift"])
        self.assertEqual(report["lift_gates"]["gates"]["G2"]["status"], "no_go")

    def test_coverage_waiver_rejected_on_last_fail(self) -> None:
        self._all_green()
        rows = self._metrics_gate_rows(659)
        rows[656]["ts"] = "2027-01-01T12:05:00Z"
        rows[657]["ts"] = "2027-01-01T12:15:00Z"
        rows[658]["ts"] = "2027-01-01T12:25:00Z"
        self._write_canary("metrics_v2", rows)
        with self._coverage_waiver():
            report = self._verify("2027-01-01T13:15:00Z")
        coverage = report["canaries"]["metrics_v2"]["coverage"]
        self.assertFalse(coverage["last_ok"])
        self.assertFalse(coverage["waived"])
        self.assertIn("canary_coverage_low:metrics_v2", report["drift"])
        self.assertIn("canary_stale_end:metrics_v2", report["drift"])
        self.assertEqual(report["lift_gates"]["gates"]["G2"]["status"], "no_go")

    def test_coverage_waiver_rejected_on_error_row(self) -> None:
        self._all_green()
        rows = self._metrics_gate_rows(659)
        rows[300]["error"] = "boom"
        self._write_canary("metrics_v2", rows)
        with self._coverage_waiver():
            report = self._verify("2027-01-01T13:15:00Z")
        canary = report["canaries"]["metrics_v2"]
        self.assertEqual(canary["errors"], 1)
        self.assertFalse(canary["coverage"]["waived"])
        self.assertIn("canary_coverage_low:metrics_v2", report["drift"])
        self.assertIn("canary_error:metrics_v2", report["drift"])
        self.assertEqual(report["lift_gates"]["gates"]["G2"]["status"], "no_go")

    def test_coverage_waiver_rejected_on_unmatched_row(self) -> None:
        self._all_green()
        rows = self._metrics_gate_rows(659)
        rows[300]["matched"] = False
        self._write_canary("metrics_v2", rows)
        with self._coverage_waiver():
            report = self._verify("2027-01-01T13:15:00Z")
        canary = report["canaries"]["metrics_v2"]
        self.assertEqual(canary["matched"], 658)
        self.assertFalse(canary["coverage"]["waived"])
        self.assertIn("canary_coverage_low:metrics_v2", report["drift"])
        self.assertIn("canary_unmatched:metrics_v2", report["drift"])
        self.assertEqual(report["lift_gates"]["gates"]["G2"]["status"], "no_go")

    def test_coverage_waiver_rejected_when_panel_not_ok(self) -> None:
        self._all_green()
        self._write_metrics_gate_rows(659)
        self._append_row(
            "panel_static_v2",
            {"ts": "2027-01-01T12:45:25Z", "flag": "on", "matched": False},
        )
        with self._coverage_waiver():
            report = self._verify("2027-01-01T13:15:00Z")
        self.assertFalse(report["canaries"]["panel_static_v2"]["ok"])
        self.assertFalse(report["canaries"]["metrics_v2"]["coverage"]["waived"])
        self.assertIn("canary_coverage_low:metrics_v2", report["drift"])
        self.assertEqual(report["lift_gates"]["gates"]["G2"]["status"], "no_go")

    def test_coverage_waiver_rejected_when_v2_flag_off(self) -> None:
        self._all_green()
        self._write_metrics_gate_rows(659)
        self.env_path.write_text(
            POST_CLOSEOUT_ENV_LINES.replace(
                "AGENTS_METRICS_V2=on", "AGENTS_METRICS_V2=off"
            ),
            encoding="utf-8",
        )
        new_sha = hashlib.sha256(self.env_path.read_bytes()).hexdigest()
        with mock.patch.object(track4_onweek, "POST_CLOSEOUT_ENV_SHA256", new_sha):
            with self._coverage_waiver():
                report = self._verify("2027-01-01T13:15:00Z")
        self.assertFalse(report["env"]["flags"]["AGENTS_METRICS_V2"]["on"])
        self.assertTrue(report["env"]["sha256_ok"])
        self.assertFalse(report["canaries"]["metrics_v2"]["coverage"]["waived"])
        self.assertIn("flag_not_on:AGENTS_METRICS_V2", report["drift"])
        self.assertIn("canary_coverage_low:metrics_v2", report["drift"])
        self.assertEqual(report["lift_gates"]["gates"]["G2"]["status"], "no_go")

    def test_coverage_waiver_rejected_in_expansion_env(self) -> None:
        self._all_green()
        self._write_metrics_gate_rows(659)
        self.env_path.write_text(ENV_LINES, encoding="utf-8")
        with self._coverage_waiver():
            report = self._verify("2027-01-01T13:15:00Z")
        self.assertEqual(report["env"]["sha_mode"], "expansion")
        self.assertFalse(report["canaries"]["metrics_v2"]["coverage"]["waived"])
        self.assertIn("canary_coverage_low:metrics_v2", report["drift"])
        self.assertEqual(report["lift_gates"]["gates"]["G2"]["status"], "no_go")

    def test_panel_static_v2_waiver_does_not_clear_metrics_v2(self) -> None:
        self._all_green()
        self._write_metrics_gate_rows(659)
        with self._coverage_waiver(key="panel_static_v2", stage="panel_static_v2"):
            report = self._verify("2027-01-01T13:15:00Z")
        self.assertEqual(report["drift"], ["canary_coverage_low:metrics_v2"])
        self.assertFalse(report["canaries"]["metrics_v2"]["coverage"]["waived"])
        self.assertEqual(report["lift_gates"]["gates"]["G2"]["status"], "no_go")

    def test_malformed_coverage_waiver_record_fails_closed(self) -> None:
        self._all_green()
        self._write_metrics_gate_rows(659)
        with self._coverage_waiver(ruling=""):
            report = self._verify("2027-01-01T13:15:00Z")
        self.assertEqual(report["drift"], ["canary_coverage_low:metrics_v2"])
        self.assertFalse(report["canaries"]["metrics_v2"]["coverage"]["waived"])
        self.assertEqual(report["lift_gates"]["gates"]["G2"]["status"], "no_go")

    def _g2_waiver_json(self, **overrides: object) -> dict:
        data: dict[str, object] = {
            "stage": "metrics_v2",
            "rows": 659,
            "slots": 672,
            "min_rows": 660,
            "min_ratio": 0.98,
            "env_mode": "post_closeout",
            "panel_stage": "panel_static_v2",
            "ruling": "main.track4-gate-pregate-coverage-ruling-2026-12-31",
            "gate": "G2",
            "date": "2027-01-01",
        }
        data.update(overrides)
        return data

    def _g2_waiver_value(self, **overrides: object) -> str:
        data = self._g2_waiver_json(**overrides)
        return "; ".join(f"{key}={value}" for key, value in data.items())

    def _append_g2_fact(
        self,
        value: str,
        *,
        line_date: str = "2027-01-01",
        key: str = "rewrite.g2.waiver-2027-01-01",
        source: str = "ops",
    ) -> None:
        path = self.home / "shared" / "memory" / "facts.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        text = path.read_text(encoding="utf-8") if path.exists() else "# Shared facts\n"
        path.write_text(
            text.rstrip("\n")
            + f"\n- [{line_date}] {key} — {value} (from {source})\n",
            encoding="utf-8",
        )

    def _write_g2_json(self, data: object) -> None:
        path = self.home / "runtime" / "usage" / "track4_lift" / "g2_waiver.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(data, str):
            path.write_text(data, encoding="utf-8")
        else:
            path.write_text(json.dumps(data), encoding="utf-8")

    def _assert_g2_waiver_applied(self, report: dict) -> None:
        self.assertEqual(report["drift"], [])
        coverage = report["canaries"]["metrics_v2"]["coverage"]
        self.assertEqual((coverage["rows"], coverage["min_rows"]), (659, 660))
        self.assertTrue(coverage["rows_ok"])
        self.assertTrue(coverage["ok"])
        self.assertTrue(coverage["waived"])
        waiver = coverage["waiver"]
        self.assertEqual(waiver["stage"], "metrics_v2")
        self.assertEqual(waiver["rows"], 659)
        self.assertEqual(waiver["min_rows"], 660)
        self.assertEqual(waiver["slots"], 672)
        self.assertEqual(waiver["ratio"], 0.9807)
        gates = report["lift_gates"]
        self.assertEqual(gates["verdict"], "GO")
        self.assertEqual(gates["gates"]["G2"]["status"], "go")
        self.assertIn("waived=true/stage=metrics_v2", gates["gates"]["G2"]["evidence"])

    def _assert_g2_waiver_rejected(self, report: dict) -> None:
        self.assertEqual(report["drift"], ["canary_coverage_low:metrics_v2"])
        coverage = report["canaries"]["metrics_v2"]["coverage"]
        self.assertEqual((coverage["rows"], coverage["min_rows"]), (659, 660))
        self.assertFalse(coverage["rows_ok"])
        self.assertFalse(coverage["waived"])
        self.assertIn("waiver_rejected", coverage)
        gates = report["lift_gates"]
        self.assertEqual(gates["verdict"], "NO-GO")
        self.assertEqual(gates["gates"]["G2"]["status"], "no_go")
        self.assertIn("waiver_rejected=", gates["gates"]["G2"]["evidence"])

    def test_g2_data_waiver_absent_keeps_strict_659_drift(self) -> None:
        self._all_green()
        self._write_metrics_gate_rows(659)
        report = self._verify("2027-01-01T13:15:00Z")
        self.assertEqual(report["drift"], ["canary_coverage_low:metrics_v2"])
        coverage = report["canaries"]["metrics_v2"]["coverage"]
        self.assertFalse(coverage["rows_ok"])
        self.assertFalse(coverage["waived"])
        self.assertNotIn("waiver_rejected", coverage)
        self.assertEqual(report["lift_gates"]["gates"]["G2"]["status"], "no_go")

    def test_g2_shared_fact_waiver_applies_to_g2_go(self) -> None:
        self._all_green()
        self._write_metrics_gate_rows(659)
        self._append_g2_fact(self._g2_waiver_value())
        report = self._verify("2027-01-01T13:15:00Z")
        self._assert_g2_waiver_applied(report)
        self.assertEqual(report["lift_gates"]["gates"]["G2"]["status"], "go")
        self.assertTrue(report["ok"])

    def test_g2_runtime_json_waiver_applies_to_g2_go(self) -> None:
        self._all_green()
        self._write_metrics_gate_rows(659)
        self._write_g2_json(self._g2_waiver_json())
        report = self._verify("2027-01-01T13:15:00Z")
        self._assert_g2_waiver_applied(report)
        self.assertTrue(report["ok"])

    def test_g2_runbook_verbatim_shared_fact_line_applies_to_g2_go(self) -> None:
        runbook = (REPO_ROOT / "docs" / "rewrite-si-reenable-runbook.md").read_text(
            encoding="utf-8"
        )
        self.assertIn(f"--value '{RUNBOOK_G2_WAIVER_VALUE}'", runbook)
        self.assertIn(f"printf '%s\\n' '{RUNBOOK_G2_WAIVER_JSON}'", runbook)
        self._all_green()
        self._write_metrics_gate_rows(659)
        self._append_g2_fact(
            RUNBOOK_G2_WAIVER_VALUE, line_date="2027-01-01", source="cli"
        )
        report = self._verify("2027-01-01T13:15:00Z")
        self._assert_g2_waiver_applied(report)
        self.assertTrue(report["ok"])

    def test_g2_runbook_verbatim_runtime_json_line_applies_to_g2_go(self) -> None:
        self._all_green()
        self._write_metrics_gate_rows(659)
        self._write_g2_json(RUNBOOK_G2_WAIVER_JSON + "\n")
        report = self._verify("2027-01-01T13:15:00Z")
        self._assert_g2_waiver_applied(report)
        self.assertTrue(report["ok"])

    def test_g2_runbook_memory_write_end_to_end_accepted_by_reader(self) -> None:
        self._all_green()
        self._write_metrics_gate_rows(659)
        gate_write = datetime(2027, 1, 1, 13, 10, 0, tzinfo=timezone.utc)
        key = "rewrite.g2.waiver-2027-01-01"
        out = io.StringIO()
        with mock.patch.object(db, "utcnow", return_value=gate_write):
            with contextlib.redirect_stdout(out):
                rc = cli.main(
                    [
                        "--home",
                        str(self.home),
                        "memory",
                        "write",
                        "--agent",
                        "ops",
                        "--scope",
                        "shared",
                        "--key",
                        key,
                        "--value",
                        RUNBOOK_G2_WAIVER_VALUE,
                    ]
                )
        self.assertEqual(rc, 0)
        self.assertIn(f"wrote shared memory: {key}", out.getvalue())
        self.assertIsNone(
            cli.memory_store.fact_shape_error(key, RUNBOOK_G2_WAIVER_VALUE)
        )
        self.assertIsNone(cli.memory_store.status_default_expires_at(key, gate_write))
        self.assertEqual(
            cli.memory_store.default_expires_at(key, now=gate_write),
            "2027-01-31",
        )
        facts_path = self.home / "shared" / "memory" / "facts.md"
        line = facts_path.read_text(encoding="utf-8").splitlines()[-1]
        self.assertEqual(
            line,
            f"- [2027-01-01] {key} — {RUNBOOK_G2_WAIVER_VALUE} (from cli)",
        )
        report = self._verify("2027-01-01T13:15:00Z")
        self._assert_g2_waiver_applied(report)
        self.assertTrue(report["ok"])

    def test_g2_waiver_newest_fact_key_wins(self) -> None:
        self._all_green()
        self._write_metrics_gate_rows(659)
        self._append_g2_fact(
            self._g2_waiver_value(), key="rewrite.g2.waiver-2027-01-01"
        )
        self._append_g2_fact(
            self._g2_waiver_value(rows=660), key="rewrite.g2.waiver-newest"
        )
        report = self._verify("2027-01-01T13:15:00Z")
        self._assert_g2_waiver_rejected(report)

    def test_g2_waiver_invalid_records_fail_closed(self) -> None:
        self._all_green()
        self._write_metrics_gate_rows(659)
        facts_path = self.home / "shared" / "memory" / "facts.md"
        baseline = facts_path.read_text(encoding="utf-8")
        fact_cases = {
            "missing_field": (
                self._g2_waiver_value().replace(
                    "ruling=main.track4-gate-pregate-coverage-ruling-2026-12-31; ", ""
                ),
                "2027-01-01",
            ),
            "wrong_rows": (self._g2_waiver_value(rows=660), "2027-01-01"),
            "other_stage": (
                self._g2_waiver_value(stage="panel_static_v2"),
                "2027-01-01",
            ),
            "gate_mismatch": (self._g2_waiver_value(gate="G1"), "2027-01-01"),
            "pre_2027": (self._g2_waiver_value(), "2026-12-31"),
            "future": (self._g2_waiver_value(), "2027-01-02"),
            "conflicting_duplicate": (
                self._g2_waiver_value() + "; rows=660",
                "2027-01-01",
            ),
            "hedged_wording": (
                self._g2_waiver_value(ruling="main ruling; subject to review"),
                "2027-01-01",
            ),
        }
        for name, (value, line_date) in fact_cases.items():
            with self.subTest(case=name):
                facts_path.write_text(baseline, encoding="utf-8")
                self._append_g2_fact(value, line_date=line_date)
                report = self._verify("2027-01-01T13:15:00Z")
                self._assert_g2_waiver_rejected(report)
                evidence = report["lift_gates"]["gates"]["G2"]["evidence"]
                self.assertIn("shared/memory/facts.md:rewrite.g2.waiver-2027-01-01", evidence)
        json_path = self.home / "runtime" / "usage" / "track4_lift" / "g2_waiver.json"
        json_cases = {
            "malformed_json": "{not json",
            "missing_field": json.dumps(
                {
                    key: value
                    for key, value in self._g2_waiver_json().items()
                    if key != "env_mode"
                }
            ),
            "wrong_panel": json.dumps(
                self._g2_waiver_json(panel_stage="panel_static_v1")
            ),
            "future_date": json.dumps(self._g2_waiver_json(date="2027-01-02")),
            "gate_mismatch": json.dumps(self._g2_waiver_json(gate="G5")),
            "conflicting_duplicate": (
                '{"stage": "metrics_v2", "rows": 659, "rows": 660, '
                '"slots": 672, "min_rows": 660, "min_ratio": 0.98, '
                '"env_mode": "post_closeout", "panel_stage": "panel_static_v2", '
                '"ruling": "main.track4-gate-pregate-coverage-ruling-2026-12-31", '
                '"gate": "G2", "date": "2027-01-01"}'
            ),
        }
        for name, text in json_cases.items():
            with self.subTest(case="json_" + name):
                facts_path.write_text(baseline, encoding="utf-8")
                json_path.parent.mkdir(parents=True, exist_ok=True)
                json_path.write_text(text, encoding="utf-8")
                report = self._verify("2027-01-01T13:15:00Z")
                self._assert_g2_waiver_rejected(report)
                evidence = report["lift_gates"]["gates"]["G2"]["evidence"]
                self.assertIn("runtime/usage/track4_lift/g2_waiver.json", evidence)

    def test_unrecorded_g4_g5_are_manual_with_evidence_pointers(self) -> None:
        self._write_facts(g4=False, g5=False)
        self._write_backlog()
        self._write_self_improvement_schedule()
        self._write_lift_day_schedules()
        self._write_doc(pending=False)
        self._write_expansion_run()
        self._full_week()
        self._enter_post_closeout()
        report = self._verify("2027-01-01T13:15:00Z")
        gates = report["lift_gates"]
        self.assertEqual(gates["verdict"], "PENDING")
        self.assertEqual(gates["gates"]["G4"]["status"], "manual")
        self.assertEqual(gates["gates"]["G5"]["status"], "manual")
        self.assertIn("docs/rewrite-si-reenable-runbook.md:18", gates["gates"]["G4"]["evidence"])
        self.assertIn(
            "docs/rewrite-retirement-audit.md (stale record: refreshed "
            "2026-12-31T03:30:00Z",
            gates["gates"]["G5"]["evidence"],
        )
        self.assertTrue(any(item.startswith("G4:manual:") for item in gates["blocking"]))
        self.assertTrue(any(item.startswith("G5:manual:") for item in gates["blocking"]))

    def _prepare_g5_fallback(self) -> None:
        self._write_facts(g4=False, g5=False)
        self._write_backlog()
        self._write_self_improvement_schedule()
        self._write_lift_day_schedules()
        self._write_doc(pending=False)
        self._write_expansion_run()
        self._full_week()
        self._enter_post_closeout()

    def _lift_gates(self) -> dict:
        return self._verify("2027-01-01T13:15:00Z")["lift_gates"]

    def _write_retirement_audit(self, text: str, *, mtime: str) -> Path:
        path = self.docs / "rewrite-retirement-audit.md"
        path.write_text(text, encoding="utf-8")
        stamp = datetime.fromisoformat(mtime.replace("Z", "+00:00")).timestamp()
        os.utime(path, (stamp, stamp))
        return path

    def _audit_refresh_text(
        self,
        refresh: str | None = "2027-01-01T13:05:00Z",
        *,
        phrase: str = "week-on condition met for every flag",
        resolved_rows: bool = True,
        extra: str = "",
    ) -> str:
        refresh_line = f"Refreshed {refresh}\n" if refresh is not None else ""
        rows = ""
        if resolved_rows:
            rows = (
                "| 2 guard | AGENTS_GUARD_ENGINE_V2 | deferred reason resolved; full week on verified |\n"
                "| 3 prompt builder | AGENTS_PROMPT_BUILDER_V2 | deferred reason resolved; full week on verified |\n"
                "| 4 runner stages | AGENTS_RUNNER_STAGES_V2 | deferred reason resolved; full week on verified |\n"
                "| 5 metrics | AGENTS_METRICS_V2 | deferred reason resolved; full week on verified |\n"
                "| 6 panel | AGENTS_PANEL_STATIC_V2 | deferred reason resolved; full week on verified |\n"
            )
        return f"# Retirement audit\n\n{refresh_line}\n{phrase}.\n\n{rows}{extra}"

    def test_refreshed_audit_positive_week_on_met_marks_g5_go(self) -> None:
        self._prepare_g5_fallback()
        for phrase in (
            "week-on condition met for every flag",
            "week `on` condition is met for every flag",
        ):
            with self.subTest(phrase=phrase):
                self._write_retirement_audit(
                    self._audit_refresh_text(phrase=phrase),
                    mtime="2027-01-01T13:05:00Z",
                )
                gates = self._lift_gates()
                self.assertEqual(gates["gates"]["G5"]["status"], "go")
                self.assertEqual(
                    gates["gates"]["G5"]["evidence"],
                    "docs/rewrite-retirement-audit.md (refreshed 2027-01-01T13:05:00Z)",
                )

    def test_refreshed_audit_negated_week_on_phrase_keeps_g5_manual(self) -> None:
        self._prepare_g5_fallback()
        for phrase in (
            "week-on condition not met",
            "week `on` condition not yet met",
            "no full week on condition met",
        ):
            with self.subTest(phrase=phrase):
                self._write_retirement_audit(
                    self._audit_refresh_text(phrase=phrase),
                    mtime="2027-01-01T13:05:00Z",
                )
                gates = self._lift_gates()
                self.assertEqual(gates["gates"]["G5"]["status"], "manual")

    def test_refreshed_audit_exact_clock_boundary_marks_g5_go(self) -> None:
        self._prepare_g5_fallback()
        self._write_retirement_audit(
            self._audit_refresh_text(refresh="2027-01-01T13:04:05Z"),
            mtime="2027-01-01T13:04:05Z",
        )
        gates = self._lift_gates()
        self.assertEqual(gates["gates"]["G5"]["status"], "go")
        self.assertEqual(
            gates["gates"]["G5"]["evidence"],
            "docs/rewrite-retirement-audit.md (refreshed 2027-01-01T13:04:05Z)",
        )

    def test_old_mtime_with_durable_refresh_date_and_resolved_rows_marks_g5_go(self) -> None:
        self._prepare_g5_fallback()
        for refresh in ("2027-01-01T13:05:00Z", "2027-01-01"):
            with self.subTest(refresh=refresh):
                self._write_retirement_audit(
                    self._audit_refresh_text(refresh=refresh),
                    mtime="2026-12-28T12:00:00Z",
                )
                gates = self._lift_gates()
                self.assertEqual(gates["gates"]["G5"]["status"], "go")
                self.assertEqual(
                    gates["gates"]["G5"]["evidence"],
                    f"docs/rewrite-retirement-audit.md (refreshed {refresh})",
                )

    def test_fresh_mtime_without_in_document_refresh_date_keeps_g5_manual(self) -> None:
        self._prepare_g5_fallback()
        self._write_retirement_audit(
            self._audit_refresh_text(refresh=None),
            mtime="2027-01-01T13:05:00Z",
        )
        gates = self._lift_gates()
        self.assertEqual(gates["gates"]["G5"]["status"], "manual")
        self.assertIn("G5:manual:stale_record", gates["blocking"])
        self.assertIn(
            "docs/rewrite-retirement-audit.md (stale record: refreshed missing",
            gates["gates"]["G5"]["evidence"],
        )

    def test_fresh_refresh_date_with_unresolved_flag_rows_keeps_g5_manual(self) -> None:
        self._prepare_g5_fallback()
        self._write_retirement_audit(
            self._audit_refresh_text(
                resolved_rows=False,
                extra=(
                    "| 2 guard | AGENTS_GUARD_ENGINE_V2 -> guard_rules.py | "
                    "earliest 2027-01-01T13:04:05Z | no full week on; side effects still live |\n"
                ),
            ),
            mtime="2027-01-01T13:05:00Z",
        )
        gates = self._lift_gates()
        self.assertEqual(gates["gates"]["G5"]["status"], "manual")
        self.assertIn("G5:manual:stale_record", gates["blocking"])
        self.assertIn(
            "docs/rewrite-retirement-audit.md (stale record: refreshed 2027-01-01T13:05:00Z; "
            "unresolved flag rows=1",
            gates["gates"]["G5"]["evidence"],
        )

    def test_fresh_refresh_date_with_awaiting_or_prospective_row_keeps_g5_manual(
        self,
    ) -> None:
        self._prepare_g5_fallback()
        row_shapes = (
            "| 5 metrics | AGENTS_METRICS_V2 | awaiting a full week |\n",
            "| 5 metrics | AGENTS_METRICS_V2 | may stay live |\n",
        )
        for extra in row_shapes:
            with self.subTest(extra=extra):
                self._write_retirement_audit(
                    self._audit_refresh_text(resolved_rows=False, extra=extra),
                    mtime="2027-01-01T13:05:00Z",
                )
                gates = self._lift_gates()
                self.assertEqual(gates["gates"]["G5"]["status"], "manual")
                self.assertIn("G5:manual:stale_record", gates["blocking"])
                self.assertIn("unresolved flag rows=1", gates["gates"]["G5"]["evidence"])

    def test_pre_clock_audit_with_positive_phrase_keeps_g5_manual(self) -> None:
        self._prepare_g5_fallback()
        self._write_retirement_audit(
            self._audit_refresh_text(refresh="2027-01-01T13:04:04Z"),
            mtime="2027-01-01T13:05:00Z",
        )
        gates = self._lift_gates()
        self.assertEqual(gates["gates"]["G5"]["status"], "manual")
        self.assertIn("G5:manual:stale_record", gates["blocking"])
        self.assertIn(
            "docs/rewrite-retirement-audit.md (stale record:",
            gates["gates"]["G5"]["evidence"],
        )

    def test_unrefreshed_audit_with_old_met_phrase_keeps_g5_manual(self) -> None:
        self._prepare_g5_fallback()
        self._write_retirement_audit(
            "week-on condition met for every flag\n",
            mtime="2026-12-28T12:00:00Z",
        )
        gates = self._lift_gates()
        self.assertEqual(gates["gates"]["G5"]["status"], "manual")

    def test_g6_requires_recorded_deferral_fact(self) -> None:
        self._write_facts(g6=False)
        self._write_backlog()
        self._write_self_improvement_schedule()
        self._write_lift_day_schedules()
        self._write_doc(pending=False)
        self._write_expansion_run()
        self._full_week()
        self._enter_post_closeout()
        report = self._verify("2027-01-01T13:15:00Z")
        gates = report["lift_gates"]
        self.assertEqual(gates["gates"]["G6"]["status"], "no_go")
        self.assertTrue(any(item.startswith("G6:no_go:") for item in gates["blocking"]))

    def _replace_g6_fact(self, value: str) -> None:
        path = self.home / "shared" / "memory" / "facts.md"
        lines = path.read_text(encoding="utf-8").splitlines()
        for index, line in enumerate(lines):
            if "rewrite.g6.deferral-2026-12-28" in line:
                lines[index] = (
                    "- [2026-12-28] rewrite.g6.deferral-2026-12-28 — "
                    f"{value} (from main)"
                )
                break
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def _update_reaudit_schedule(self, **changes: object) -> None:
        path = self.config / "schedules.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        for item in data:
            if isinstance(item, dict) and item.get("id") == REAUDIT_SCHEDULE["id"]:
                item.update(changes)
        path.write_text(json.dumps(data), encoding="utf-8")

    def _remove_reaudit_schedule(self) -> None:
        path = self.config / "schedules.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data = [
            item
            for item in data
            if not (
                isinstance(item, dict)
                and item.get("id") == REAUDIT_SCHEDULE["id"]
            )
        ]
        path.write_text(json.dumps(data), encoding="utf-8")

    def test_g6_valid_recorded_deferral_is_go(self) -> None:
        self._all_green()
        gates = self._lift_gates()
        self.assertEqual(gates["gates"]["G6"]["status"], "go")
        self.assertIn(
            "shared/memory/facts.md:rewrite.g6.deferral-2026-12-28 status=deferred "
            "re-audit=2027-01-15T13:15Z",
            gates["gates"]["G6"]["evidence"],
        )
        self.assertEqual(gates["verdict"], "GO")

    def test_g6_duplicate_conflicting_fields_fail_closed(self) -> None:
        cases = (
            (
                "status",
                "status=no_go; status=deferred; "
                "deferred_scope=retirement PR removing the five flags; "
                "re-audit=2027-01-15T13:15Z; owner=main; recorded=2026-12-28",
                "status=no_go|deferred",
            ),
            (
                "re-audit",
                "status=deferred; "
                "deferred_scope=retirement PR removing the five flags; "
                "re-audit=2027-01-15T13:15Z; re-audit=2027-02-15T13:15Z; "
                "owner=main; recorded=2026-12-28",
                "re-audit=2027-01-15T13:15Z|2027-02-15T13:15Z",
            ),
            (
                "owner",
                "status=deferred; "
                "deferred_scope=retirement PR removing the five flags; "
                "re-audit=2027-01-15T13:15Z; owner=bot; owner=main; "
                "recorded=2026-12-28",
                "owner=bot|main",
            ),
            (
                "deferred_scope",
                "status=deferred; "
                "deferred_scope=retirement PR removing the five flags; "
                "deferred_scope=another scope; re-audit=2027-01-15T13:15Z; "
                "owner=main; recorded=2026-12-28",
                "deferred_scope=retirement PR removing the five flags|another scope",
            ),
        )
        for name, value, conflict in cases:
            with self.subTest(case=name):
                self._all_green()
                self._replace_g6_fact(value)
                gates = self._lift_gates()
                self.assertEqual(gates["gates"]["G6"]["status"], "no_go")
                self.assertIn("G6:no_go:deferral_fact_conflict", gates["blocking"])
                self.assertIn(
                    f"conflict={conflict}", gates["gates"]["G6"]["evidence"]
                )
                self.assertNotEqual(gates["verdict"], "GO")

    def test_g6_duplicate_identical_fields_remain_go(self) -> None:
        self._all_green()
        self._replace_g6_fact(
            "status=deferred; status=deferred; "
            "deferred_scope=retirement PR removing the five flags; "
            "re-audit=2027-01-15T13:15Z; re-audit=2027-01-15T13:15Z; "
            "owner=main; owner=main; recorded=2026-12-28"
        )
        gates = self._lift_gates()
        self.assertEqual(gates["gates"]["G6"]["status"], "go")
        self.assertEqual(gates["verdict"], "GO")

    def test_g6_malformed_reaudit_is_no_go(self) -> None:
        self._all_green()
        self._replace_g6_fact(
            "status=deferred; deferred_scope=retirement PR removing the five flags; "
            "re-audit=tomorrow; owner=main; recorded=2026-12-28"
        )
        gates = self._lift_gates()
        self.assertEqual(gates["gates"]["G6"]["status"], "no_go")
        self.assertIn("G6:no_go:deferral_reaudit_invalid", gates["blocking"])
        self.assertEqual(gates["verdict"], "NO-GO")

    def test_g6_past_reaudit_date_is_no_go(self) -> None:
        self._all_green()
        self._replace_g6_fact(
            "status=deferred; deferred_scope=retirement PR removing the five flags; "
            "re-audit=2026-12-15T13:15Z; owner=main; recorded=2026-12-28"
        )
        gates = self._lift_gates()
        self.assertEqual(gates["gates"]["G6"]["status"], "no_go")
        self.assertIn("G6:no_go:deferral_reaudit_stale", gates["blocking"])

    def test_g6_missing_or_disabled_reaudit_schedule_is_no_go(self) -> None:
        for case in ("missing", "disabled"):
            with self.subTest(case=case):
                self._all_green()
                if case == "missing":
                    self._remove_reaudit_schedule()
                else:
                    self._update_reaudit_schedule(enabled=False)
                gates = self._lift_gates()
                self.assertEqual(gates["gates"]["G6"]["status"], "no_go")
                self.assertIn(
                    "G6:no_go:deferral_reaudit_schedule_missing",
                    gates["blocking"],
                )

    def test_g6_reaudit_schedule_cron_mismatch_is_no_go(self) -> None:
        self._all_green()
        self._update_reaudit_schedule(cron="30 13 15 1 *")
        gates = self._lift_gates()
        self.assertEqual(gates["gates"]["G6"]["status"], "no_go")
        self.assertIn("G6:no_go:deferral_reaudit_schedule_mismatch", gates["blocking"])

    def test_g6_missing_audit_deferral_record_is_no_go(self) -> None:
        self._all_green()
        (self.docs / "rewrite-retirement-audit.md").write_text(
            "# Retirement audit\n\nNo G6 deferral record recorded here.\n",
            encoding="utf-8",
        )
        gates = self._lift_gates()
        self.assertEqual(gates["gates"]["G6"]["status"], "no_go")
        self.assertIn("G6:no_go:deferral_audit_record_missing", gates["blocking"])

    def test_g6_negated_or_hedged_audit_deferral_is_no_go(self) -> None:
        self._all_green()
        shapes = (
            "We have not recorded a G6 deferral decision yet; "
            "re-audit 2027-01-15 is tentative.",
            "G6 deferral decision is pending (proposed date 2027-01-15).",
            "rewrite.g6.deferral-2026-12-28 was withdrawn; "
            "expected re-audit 2027-01-15.",
            "No rewrite.g6.deferral-2026-12-28 decision exists; "
            "proposed date 2027-01-15.",
            "G6 deferral decision: deferred until an unknown date "
            "2027-01-15 unless reverted.",
        )
        for shape in shapes:
            with self.subTest(shape=shape):
                (self.docs / "rewrite-retirement-audit.md").write_text(
                    f"# Retirement audit\n\n{shape}\n",
                    encoding="utf-8",
                )
                gates = self._lift_gates()
                self.assertEqual(gates["gates"]["G6"]["status"], "no_go")
                self.assertIn(
                    "G6:no_go:deferral_audit_record_missing",
                    gates["blocking"],
                )

    def test_g6_audit_date_outside_deferral_section_is_no_go(self) -> None:
        self._all_green()
        (self.docs / "rewrite-retirement-audit.md").write_text(
            "# Retirement audit\n\n"
            "### G6 deferral decision (2026-12-28)\n\n"
            "G6 deferral decision recorded under "
            "`rewrite.g6.deferral-2026-12-28`.\n\n"
            "## Later\n\n"
            "re-audit 2027-01-15T13:15Z confirmed elsewhere.\n",
            encoding="utf-8",
        )
        gates = self._lift_gates()
        self.assertEqual(gates["gates"]["G6"]["status"], "no_go")
        self.assertIn("G6:no_go:deferral_audit_record_missing", gates["blocking"])

    def test_g6_invalid_owner_is_no_go(self) -> None:
        self._all_green()
        self._replace_g6_fact(
            "status=deferred; deferred_scope=retirement PR removing the five flags; "
            "re-audit=2027-01-15T13:15Z; owner=bot; recorded=2026-12-28"
        )
        gates = self._lift_gates()
        self.assertEqual(gates["gates"]["G6"]["status"], "no_go")
        self.assertIn("G6:no_go:deferral_owner_invalid", gates["blocking"])

    def test_g6_missing_or_blank_owner_is_no_go(self) -> None:
        shapes = (
            "status=deferred; deferred_scope=retirement PR removing the five flags; "
            "re-audit=2027-01-15T13:15Z; recorded=2026-12-28",
            "status=deferred; deferred_scope=retirement PR removing the five flags; "
            "re-audit=2027-01-15T13:15Z; owner=; recorded=2026-12-28",
        )
        for shape in shapes:
            with self.subTest(shape=shape):
                self._all_green()
                self._replace_g6_fact(shape)
                gates = self._lift_gates()
                self.assertEqual(gates["gates"]["G6"]["status"], "no_go")
                self.assertIn(
                    "G6:no_go:deferral_owner_missing", gates["blocking"]
                )
                self.assertEqual(gates["verdict"], "NO-GO")

    def test_g6_conflicting_verdict_fields_are_no_go(self) -> None:
        shapes = (
            "status=deferred; verdict=red; deferred_scope=retirement PR removing "
            "the five flags; re-audit=2027-01-15T13:15Z; owner=main; "
            "recorded=2026-12-28",
            "status=deferred; decision=no_go; deferred_scope=retirement PR "
            "removing the five flags; re-audit=2027-01-15T13:15Z; owner=main; "
            "recorded=2026-12-28",
            "status=deferred; result=green; deferred_scope=retirement PR removing "
            "the five flags; re-audit=2027-01-15T13:15Z; owner=main; "
            "recorded=2026-12-28",
            "status=deferred; verdict=go (provisional); deferred_scope=retirement "
            "PR removing the five flags; re-audit=2027-01-15T13:15Z; owner=main; "
            "recorded=2026-12-28",
            "status=merged; verdict=red; deferred_scope=retirement PR removing "
            "the five flags; re-audit=2027-01-15T13:15Z; owner=main; "
            "pr=https://github.com/Qwarkster/agents/pull/9999; recorded=2026-12-28",
        )
        for shape in shapes:
            with self.subTest(shape=shape):
                self._all_green()
                self._replace_g6_fact(shape)
                gates = self._lift_gates()
                self.assertEqual(gates["gates"]["G6"]["status"], "no_go")
                self.assertIn(
                    "G6:no_go:deferral_status_conflict", gates["blocking"]
                )

    def test_g6_conflicting_alias_values_are_no_go(self) -> None:
        cases = (
            (
                "status=deferred; deferred_scope=retirement PR removing the five "
                "flags; re-audit=2027-01-15T13:15Z; reaudit=2026-12-31T13:15Z; "
                "owner=main; recorded=2026-12-28",
                "deferral_reaudit_conflict",
            ),
            (
                "status=deferred; deferred_scope=retirement PR removing the five "
                "flags; scope=no deferral; re-audit=2027-01-15T13:15Z; "
                "owner=main; recorded=2026-12-28",
                "deferral_scope_conflict",
            ),
        )
        for shape, token in cases:
            with self.subTest(token=token):
                self._all_green()
                self._replace_g6_fact(shape)
                gates = self._lift_gates()
                self.assertEqual(gates["gates"]["G6"]["status"], "no_go")
                self.assertIn(f"G6:no_go:{token}", gates["blocking"])

    def test_g6_equal_alias_repeats_and_matching_verdict_fields_are_go(self) -> None:
        shapes = (
            "status=deferred; deferred_scope=retirement PR removing the five flags; "
            "scope=retirement PR removing the five flags; "
            "re-audit=2027-01-15T13:15Z; reaudit=2027-01-15T13:15Z; "
            "owner=main; recorded=2026-12-28",
            "status=deferred; verdict=deferred; deferred_scope=retirement PR "
            "removing the five flags; re-audit=2027-01-15T13:15Z; owner=main; "
            "recorded=2026-12-28",
            "status=merged; verdict=pass; deferred_scope=retirement PR removing "
            "the five flags; re-audit=2027-01-15T13:15Z; owner=main; "
            "pr=https://github.com/Qwarkster/agents/pull/9999; recorded=2026-12-28",
        )
        for shape in shapes:
            with self.subTest(shape=shape):
                self._all_green()
                self._replace_g6_fact(shape)
                gates = self._lift_gates()
                self.assertEqual(gates["gates"]["G6"]["status"], "go")

    def test_g6_merged_status_requires_pr_or_url(self) -> None:
        self._all_green()
        self._replace_g6_fact(
            "status=merged; deferred_scope=retirement PR removing the five flags; "
            "re-audit=2027-01-15T13:15Z; owner=main; recorded=2026-12-28"
        )
        gates = self._lift_gates()
        self.assertEqual(gates["gates"]["G6"]["status"], "no_go")
        self.assertIn("G6:no_go:deferral_pr_missing", gates["blocking"])
        self._replace_g6_fact(
            "status=merged; deferred_scope=retirement PR removing the five flags; "
            "re-audit=2027-01-15T13:15Z; owner=main; "
            "pr=https://github.com/Qwarkster/agents/pull/9999; recorded=2026-12-28"
        )
        gates = self._lift_gates()
        self.assertEqual(gates["gates"]["G6"]["status"], "go")

    def test_g7_cadence_drift_is_no_go_on_g7(self) -> None:
        self._all_green()
        path = self.config / "schedules.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        for item in data:
            if item.get("id") == "sched_self_improvement":
                item["enabled"] = False
        path.write_text(json.dumps(data), encoding="utf-8")
        report = self._verify("2027-01-01T13:15:00Z")
        gates = report["lift_gates"]
        self.assertEqual(gates["verdict"], "NO-GO")
        self.assertEqual(gates["gates"]["G7"]["status"], "no_go")
        self.assertTrue(any(item.startswith("G7:no_go:") for item in gates["blocking"]))

    def test_g7_compliant_lift_day_schedules_are_go(self) -> None:
        self._all_green()
        report = self._verify("2027-01-01T13:15:00Z")
        self.assertEqual(report["drift"], [])
        gates = report["lift_gates"]
        self.assertEqual(gates["verdict"], "GO")
        self.assertEqual(gates["gates"]["G7"]["status"], "go")
        evidence = gates["gates"]["G7"]["evidence"]
        for schedule in LIFT_DAY_SCHEDULES + CANARY_SHADOW_SCHEDULES:
            self.assertIn(f"{schedule['id']} status=ok", evidence)

    def test_g7_lifted_freeze_state_is_go_with_lifted_lift_gates(self) -> None:
        self._all_green()
        self._write_facts(lifted=True)
        report = self._verify("2027-01-02T09:00:00Z")
        self.assertTrue(report["ok"])
        self.assertTrue(report["eligible"])
        self.assertEqual(report["drift"], [])
        gates = report["lift_gates"]
        g7 = gates["gates"]["G7"]
        self.assertEqual(g7["status"], "go")
        self.assertEqual(g7["reasons"], [])
        self.assertIn(
            "freeze active=False mode=rewrite-slices resume=Track 4", g7["evidence"]
        )
        self.assertIn("freeze_state=lifted", g7["evidence"])
        self.assertNotIn("freeze_state_mismatch", g7["evidence"])
        self.assertTrue(gates["lifted"])
        self.assertEqual(gates["freeze_state"], "lifted")
        self.assertEqual(gates["verdict"], "LIFTED")
        self.assertFalse(gates["go"])
        self.assertEqual(gates["blocking"], [])

    def test_g7_malformed_or_mismatched_freeze_facts_fail_closed(self) -> None:
        decision = "decision=rewrite.option-c-scope-and-freeze-2026-12-22"
        cases = (
            (
                "lifted_missing_decision",
                "active=false; since=2026-12-22; mode=rewrite-slices; resume=Track 4",
                "freeze_state_mismatch",
            ),
            (
                "lifted_missing_mode",
                f"active=false; {decision}; since=2026-12-22; resume=Track 4",
                "freeze_state_mismatch",
            ),
            (
                "lifted_missing_resume",
                f"active=false; {decision}; since=2026-12-22; mode=rewrite-slices",
                "freeze_state_mismatch",
            ),
            (
                "lifted_mismatched_decision",
                "active=false; decision=rewrite.other; since=2026-12-22; "
                "mode=rewrite-slices; resume=Track 4",
                "freeze_state_mismatch",
            ),
            (
                "lifted_mismatched_mode",
                f"active=false; {decision}; since=2026-12-22; mode=other; resume=Track 4",
                "freeze_state_mismatch",
            ),
            (
                "lifted_mismatched_resume",
                f"active=false; {decision}; since=2026-12-22; mode=rewrite-slices; "
                "resume=Track 3",
                "freeze_state_mismatch",
            ),
            (
                "active_missing_decision",
                "active=true; since=2026-12-22; mode=rewrite-slices; resume=Track 4",
                "freeze_state_mismatch",
            ),
            (
                "active_mismatched_resume",
                f"active=true; {decision}; since=2026-12-22; mode=rewrite-slices; "
                "resume=Track 3",
                "freeze_state_mismatch",
            ),
            (
                "malformed_active_value",
                f"active=maybe; {decision}; since=2026-12-22; mode=rewrite-slices; "
                "resume=Track 4",
                "freeze_state:",
            ),
            (
                "malformed_field_without_equals",
                f"active=false; {decision}; since=2026-12-22; mode=rewrite-slices; "
                "resume=Track 4; broken",
                "freeze_state:",
            ),
        )
        for name, value, reason_prefix in cases:
            with self.subTest(case=name):
                self._all_green()
                self._write_freeze_facts([value])
                report = self._verify("2027-01-02T09:00:00Z")
                gates = report["lift_gates"]
                g7 = gates["gates"]["G7"]
                self.assertEqual(g7["status"], "no_go")
                self.assertTrue(
                    any(
                        item.startswith(reason_prefix) for item in g7["reasons"]
                    ),
                    g7["reasons"],
                )
                self.assertTrue(
                    any(
                        item.startswith("G7:no_go:")
                        for item in gates["blocking"]
                    )
                )
                self.assertEqual(gates["verdict"], "NO-GO")
                self.assertFalse(gates["lifted"])

    def test_g7_conflicting_duplicate_freeze_fields_fail_closed(self) -> None:
        decision = "decision=rewrite.option-c-scope-and-freeze-2026-12-22"
        cases = (
            (
                "duplicate_mode",
                f"active=true; {decision}; since=2026-12-22; "
                "mode=rewrite-slices; mode=other; resume=Track 4",
                "mode=rewrite-slices|other",
            ),
            (
                "duplicate_active",
                f"active=true; active=false; {decision}; since=2026-12-22; "
                "mode=rewrite-slices; resume=Track 4",
                "active=true|false",
            ),
        )
        for name, value, conflict in cases:
            with self.subTest(case=name):
                self._all_green()
                self._write_freeze_facts([value])
                report = self._verify("2027-01-02T09:00:00Z")
                gates = report["lift_gates"]
                g7 = gates["gates"]["G7"]
                self.assertEqual(g7["status"], "no_go")
                self.assertIn("freeze_state_mismatch", g7["reasons"])
                self.assertIn("freeze_field_conflict", g7["reasons"])
                self.assertIn(f"conflict={conflict}", g7["evidence"])
                self.assertFalse(gates["lifted"])

    def test_g7_duplicate_identical_freeze_fields_remain_go(self) -> None:
        self._all_green()
        self._write_freeze_facts(
            [
                "active=true; active=true; "
                "decision=rewrite.option-c-scope-and-freeze-2026-12-22; "
                "decision=rewrite.option-c-scope-and-freeze-2026-12-22; "
                "since=2026-12-22; mode=rewrite-slices; mode=rewrite-slices; "
                "resume=Track 4; resume=Track 4"
            ]
        )
        gates = self._verify("2027-01-02T09:00:00Z")["lift_gates"]
        self.assertEqual(gates["gates"]["G7"]["status"], "go")
        self.assertIn("freeze_state=active", gates["gates"]["G7"]["evidence"])

    def test_g7_unreadable_facts_fail_closed(self) -> None:
        self._all_green()
        path = self.home / "shared" / "memory" / "facts.md"
        path.unlink()
        path.mkdir()
        report = self._verify("2027-01-02T09:00:00Z")
        gates = report["lift_gates"]
        self.assertEqual(gates["gates"]["G7"]["status"], "no_go")
        self.assertIn("G7:no_go:freeze_state_mismatch", gates["blocking"])
        self.assertFalse(gates["lifted"])

    def _job_env(self):
        settings = Settings(home=self.home, file_env={}, env={})
        settings.ensure_dirs()
        conn = db.connect(settings.db_path)
        db.init_db(conn)
        self.addCleanup(conn.close)
        org = Org(
            agents={"main": {}, "ops": {}},
            projects={},
            schedules=[],
            defaults={},
            source=settings.org_config_path,
        )
        return conn, org, settings

    def _run_job(self, conn, org, settings, iso: str) -> dict:
        self._append_supervisor(iso)
        now = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        return track4_onweek.run(conn, org, settings, now=now)

    def test_at_gate_eligibility_report_is_not_duplicated(self) -> None:
        self._all_green()
        conn, org, settings = self._job_env()
        first = self._run_job(conn, org, settings, "2027-01-01T13:15:00Z")
        self.assertTrue(first["eligible"])
        self.assertTrue(first["message_id"])
        row = conn.execute(
            "SELECT subject FROM messages WHERE recipient = 'main'"
        ).fetchone()
        self.assertIsNotNone(row)
        self.assertIn("retirement eligible", row["subject"])

        second = self._run_job(conn, org, settings, "2027-01-01T19:15:00Z")
        self.assertTrue(second["eligible"])
        self.assertIsNone(second["message_id"])
        count = conn.execute(
            "SELECT COUNT(*) FROM messages WHERE recipient = 'main'"
        ).fetchone()[0]
        self.assertEqual(count, 1)

        self._write_facts(lifted=True)
        third = self._run_job(conn, org, settings, "2027-01-02T01:15:00Z")
        self.assertTrue(third["eligible"])
        self.assertIsNone(third["message_id"])
        count = conn.execute(
            "SELECT COUNT(*) FROM messages WHERE recipient = 'main'"
        ).fetchone()[0]
        self.assertEqual(count, 1)

        self._append_row(
            "metrics_v2",
            {"ts": "2026-12-25T14:00:25Z", "flag": "on", "matched": False},
        )
        fourth = self._run_job(conn, org, settings, "2027-01-02T07:15:00Z")
        self.assertIn("canary_unmatched:metrics_v2", fourth["drift"])
        self.assertTrue(fourth["message_id"])
        count = conn.execute(
            "SELECT COUNT(*) FROM messages WHERE recipient = 'main'"
        ).fetchone()[0]
        self.assertEqual(count, 2)

    def test_lifted_freeze_suppresses_unemitted_gate_report(self) -> None:
        self._all_green()
        self._write_facts(lifted=True)
        conn, org, settings = self._job_env()
        detail = self._run_job(conn, org, settings, "2027-01-02T01:15:00Z")
        self.assertTrue(detail["eligible"])
        self.assertIsNone(detail["message_id"])
        count = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        self.assertEqual(count, 0)

    def test_not_eligible_gate_report_does_not_suppress_eligible_report(self) -> None:
        self._all_green()
        conn, org, settings = self._job_env()
        first = self._run_job(conn, org, settings, "2027-01-01T13:04:04Z")
        self.assertFalse(first["eligible"])
        self.assertFalse(first["flags_eligible"])
        self.assertEqual(first["drift"], [])
        self.assertTrue(first["message_id"])

        second = self._run_job(conn, org, settings, "2027-01-01T13:15:00Z")
        self.assertTrue(second["eligible"])
        self.assertTrue(second["message_id"])
        row = conn.execute(
            "SELECT subject FROM messages WHERE recipient = 'main'"
            " ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        self.assertIn("retirement eligible", row["subject"])
        count = conn.execute(
            "SELECT COUNT(*) FROM messages WHERE recipient = 'main'"
        ).fetchone()[0]
        self.assertEqual(count, 2)

        third = self._run_job(conn, org, settings, "2027-01-01T19:15:00Z")
        self.assertTrue(third["eligible"])
        self.assertIsNone(third["message_id"])
        count = conn.execute(
            "SELECT COUNT(*) FROM messages WHERE recipient = 'main'"
        ).fetchone()[0]
        self.assertEqual(count, 2)

    def test_repeat_not_eligible_gate_report_is_suppressed(self) -> None:
        self._all_green()
        conn, org, settings = self._job_env()
        first = self._run_job(conn, org, settings, "2027-01-01T13:04:03Z")
        self.assertFalse(first["eligible"])
        self.assertEqual(first["drift"], [])
        self.assertTrue(first["message_id"])

        second = self._run_job(conn, org, settings, "2027-01-01T13:04:04Z")
        self.assertFalse(second["eligible"])
        self.assertEqual(second["drift"], [])
        self.assertIsNone(second["message_id"])
        count = conn.execute(
            "SELECT COUNT(*) FROM messages WHERE recipient = 'main'"
        ).fetchone()[0]
        self.assertEqual(count, 1)

    def test_g7_missing_lift_day_schedule_is_no_go(self) -> None:
        for schedule in LIFT_DAY_SCHEDULES:
            with self.subTest(schedule=schedule["id"]):
                self._all_green()
                self._remove_lift_day_schedule(schedule["id"])
                report = self._verify("2027-01-01T13:15:00Z")
                gates = report["lift_gates"]
                reason = (
                    schedule["id"].replace("sched_", "schedule_", 1) + "_missing"
                )
                self.assertEqual(report["drift"], [])
                self.assertEqual(gates["gates"]["G7"]["status"], "no_go")
                self.assertIn(f"G7:no_go:{reason}", gates["blocking"])
                self.assertIn(
                    f"{schedule['id']} status=missing",
                    gates["gates"]["G7"]["evidence"],
                )
                self.assertEqual(gates["verdict"], "NO-GO")

    def test_g7_disabled_lift_day_schedule_is_no_go(self) -> None:
        for schedule in LIFT_DAY_SCHEDULES:
            with self.subTest(schedule=schedule["id"]):
                self._all_green()
                self._replace_lift_day_schedule(schedule["id"], enabled=False)
                gates = self._lift_gates()
                reason = (
                    schedule["id"].replace("sched_", "schedule_", 1) + "_changed"
                )
                self.assertEqual(gates["gates"]["G7"]["status"], "no_go")
                self.assertIn(f"G7:no_go:{reason}", gates["blocking"])
                self.assertIn(
                    f"{schedule['id']} status=changed problems=disabled",
                    gates["gates"]["G7"]["evidence"],
                )

    def test_g7_lift_day_schedule_guard_date_drift_is_no_go(self) -> None:
        cases = (
            ("sched_track4_retirement_verify", {"guard": ""}),
            (
                "sched_track4_retirement_verify",
                {
                    "guard": (
                        "python3 -c \"import datetime,sys; sys.exit(0 if "
                        "datetime.datetime.now(datetime.timezone.utc).date()"
                        "==datetime.date(2027,1,2) else 1)\""
                    )
                },
            ),
            ("sched_track4_g5_reaudit", {"drop": ("guard",)}),
            (
                "sched_track4_g5_reaudit",
                {
                    "guard": (
                        "python3 -c \"import datetime,sys; sys.exit(0 if "
                        "datetime.datetime.now(datetime.timezone.utc).date()"
                        "==datetime.date(2027,1,15) else 1)\""
                    )
                },
            ),
        )
        for schedule_id, change in cases:
            with self.subTest(schedule=schedule_id, change=change):
                self._all_green()
                self._replace_lift_day_schedule(schedule_id, **change)
                gates = self._lift_gates()
                reason = schedule_id.replace("sched_", "schedule_", 1) + "_changed"
                self.assertEqual(gates["gates"]["G7"]["status"], "no_go")
                self.assertIn(f"G7:no_go:{reason}", gates["blocking"])
                self.assertIn(
                    "problems=guard", gates["gates"]["G7"]["evidence"]
                )

    def test_g7_g5_reaudit_body_keeps_schedule_valid(self) -> None:
        store = json.loads(
            (REPO_ROOT / "system" / "config" / "schedules.json").read_text(
                encoding="utf-8"
            )
        )
        row = {
            item.get("id"): item for item in store if isinstance(item, dict)
        }["sched_track4_g5_reaudit"]
        self.assertEqual(
            track4_onweek._g7_lift_day_schedule_problems(
                row, "sched_track4_g5_reaudit"
            ),
            [],
        )
        self.assertIn("rewrite.g5.retirement-reaudit-2027-01-01", row["body"])
        self.assertIn("Recording G4 and G5 verdicts", row["body"])
        self.assertIn("G5-fatal", row["body"])
        self.assertIn("canary_coverage_low:metrics_v2", row["body"])
        self.assertIn("WATCH", row["body"])
        self._all_green()
        self._replace_lift_day_schedule(
            "sched_track4_g5_reaudit",
            note=row["note"],
            body=row["body"],
            subject=row["subject"],
            priority=row["priority"],
        )
        gates = self._lift_gates()
        self.assertEqual(gates["gates"]["G7"]["status"], "go")
        self.assertEqual(gates["gates"]["G7"]["reasons"], [])

    def test_g7_retargeted_lift_day_schedule_is_no_go(self) -> None:
        cases = (
            ("sched_track4_retirement_verify", {"cron": "15 14 1 1 *"}, "cron"),
            ("sched_track4_retirement_verify", {"job": "other-job"}, "job"),
            ("sched_track4_retirement_verify", {"location": "office"}, "location"),
            ("sched_track4_g5_reaudit", {"cron": "20 14 1 1 *"}, "cron"),
            ("sched_track4_g5_reaudit", {"job": "track4-onweek-verify"}, "job"),
            ("sched_track4_g5_reaudit", {"location": "office"}, "location"),
            ("sched_track4_onweek_health", {"every": "12h"}, "every"),
            ("sched_track4_onweek_health", {"job": "other-job"}, "job"),
            ("sched_track4_onweek_health", {"location": "office"}, "location"),
        )
        for schedule_id, change, problem in cases:
            with self.subTest(schedule=schedule_id, change=change):
                self._all_green()
                self._replace_lift_day_schedule(schedule_id, **change)
                gates = self._lift_gates()
                reason = schedule_id.replace("sched_", "schedule_", 1) + "_changed"
                self.assertEqual(gates["gates"]["G7"]["status"], "no_go")
                self.assertIn(f"G7:no_go:{reason}", gates["blocking"])
                self.assertIn(
                    f"{schedule_id} status=changed",
                    gates["gates"]["G7"]["evidence"],
                )
                self.assertIn(
                    f"problems={problem}", gates["gates"]["G7"]["evidence"]
                )

    def test_g7_shipped_schedules_match_lift_day_contract(self) -> None:
        store = json.loads(
            (REPO_ROOT / "system" / "config" / "schedules.json").read_text(
                encoding="utf-8"
            )
        )
        by_id = {
            item.get("id"): item for item in store if isinstance(item, dict)
        }
        for schedule in LIFT_DAY_SCHEDULES:
            with self.subTest(schedule=schedule["id"]):
                self.assertIn(schedule["id"], by_id)
                self.assertEqual(
                    track4_onweek._g7_lift_day_schedule_problems(
                        by_id[schedule["id"]], schedule["id"]
                    ),
                    [],
                )
        for schedule in CANARY_SHADOW_SCHEDULES:
            with self.subTest(schedule=schedule["id"]):
                self.assertIn(schedule["id"], by_id)
                self.assertEqual(
                    track4_onweek._g7_canary_schedule_problems(
                        by_id[schedule["id"]], schedule["id"]
                    ),
                    [],
                )

    def test_g7_missing_canary_schedule_is_no_go(self) -> None:
        for schedule in CANARY_SHADOW_SCHEDULES:
            with self.subTest(schedule=schedule["id"]):
                self._all_green()
                self._remove_lift_day_schedule(schedule["id"])
                report = self._verify("2027-01-01T13:15:00Z")
                gates = report["lift_gates"]
                reason = f"canary_schedule_missing:{schedule['id']}"
                self.assertEqual(report["drift"], [])
                self.assertEqual(gates["gates"]["G7"]["status"], "no_go")
                self.assertIn(f"G7:no_go:{reason}", gates["blocking"])
                self.assertIn(
                    f"{schedule['id']} status=missing",
                    gates["gates"]["G7"]["evidence"],
                )
                self.assertEqual(gates["verdict"], "NO-GO")

    def test_g7_changed_canary_schedule_is_no_go(self) -> None:
        cases = (
            ({"enabled": False}, "disabled"),
            ({"job": "other-job"}, "job"),
            ({"agent": "main"}, "agent"),
            ({"every": "1h"}, "every"),
            ({"location": "office"}, "location"),
            ({"cron": "0 * * * *"}, "cron"),
            ({"type": "other"}, "type"),
        )
        for schedule in CANARY_SHADOW_SCHEDULES:
            for change, problem in cases:
                with self.subTest(schedule=schedule["id"], problem=problem):
                    self._all_green()
                    self._replace_lift_day_schedule(schedule["id"], **change)
                    gates = self._lift_gates()
                    reason = (
                        f"canary_schedule_changed:{schedule['id']}:{problem}"
                    )
                    self.assertEqual(gates["gates"]["G7"]["status"], "no_go")
                    self.assertIn(f"G7:no_go:{reason}", gates["blocking"])
                    self.assertEqual(
                        gates["gates"]["G7"]["reasons"], [reason]
                    )
                    self.assertIn(
                        f"{schedule['id']} status=changed problems={problem}",
                        gates["gates"]["G7"]["evidence"],
                    )
                    self.assertEqual(gates["verdict"], "NO-GO")

    def _write_gate_report(
        self,
        name: str,
        data: dict,
        *,
        mtime: str | None = "2027-01-01T13:05:00Z",
    ) -> Path:
        report_dir = self.home / "runtime" / "usage" / "track4_lift"
        report_dir.mkdir(parents=True, exist_ok=True)
        path = report_dir / name
        path.write_text(json.dumps(data), encoding="utf-8")
        if mtime is not None:
            stamp = datetime.fromisoformat(mtime.replace("Z", "+00:00")).timestamp()
            os.utime(path, (stamp, stamp))
        return path

    def _write_raw_gate_report(
        self,
        name: str,
        text: str,
        *,
        mtime: str | None = "2027-01-01T13:05:00Z",
    ) -> Path:
        report_dir = self.home / "runtime" / "usage" / "track4_lift"
        report_dir.mkdir(parents=True, exist_ok=True)
        path = report_dir / name
        path.write_text(text, encoding="utf-8")
        if mtime is not None:
            stamp = datetime.fromisoformat(mtime.replace("Z", "+00:00")).timestamp()
            os.utime(path, (stamp, stamp))
        return path

    def test_recorded_report_file_can_mark_g4_go(self) -> None:
        self._write_facts(g4=False, g5=False)
        self._write_backlog()
        self._write_self_improvement_schedule()
        self._write_lift_day_schedules()
        self._write_doc(pending=False)
        self._write_expansion_run()
        self._full_week()
        self._enter_post_closeout()
        self._write_gate_report("g4.json", {"status": "green", "verdict": "pass"})
        self._write_gate_report("g5.json", {"status": "green"})
        report = self._verify("2027-01-01T13:15:00Z")
        gates = report["lift_gates"]
        self.assertEqual(gates["gates"]["G4"]["status"], "go")
        self.assertEqual(gates["gates"]["G5"]["status"], "go")
        self.assertEqual(gates["verdict"], "GO")

    def test_non_committal_report_verdict_fails_closed(self) -> None:
        self._prepare_g5_fallback()
        for data in (
            {"gate": "G5", "ok": True, "verdict": "pending", "date": "2027-01-01"},
            {"gate": "G5", "green": True, "status": "pending", "date": "2027-01-01"},
            {
                "gate": "G5",
                "ok": True,
                "verdict": "go pending confirmation",
                "date": "2027-01-01",
            },
        ):
            with self.subTest(data=data):
                self._write_gate_report("g5.json", data)
                gates = self._lift_gates()
                self.assertEqual(gates["gates"]["G5"]["status"], "manual")

    def test_conflicting_report_signals_keep_g5_manual(self) -> None:
        self._prepare_g5_fallback()
        for data in (
            {"gate": "G5", "green": True, "ok": False, "date": "2027-01-01"},
            {"gate": "G5", "green": False, "ok": True, "date": "2027-01-01"},
            {"gate": "G5", "status": "green", "ok": False, "date": "2027-01-01"},
            {"gate": "G5", "status": "green", "green": False, "date": "2027-01-01"},
            {"gate": "G5", "verdict": "green", "ok": False, "date": "2027-01-01"},
        ):
            with self.subTest(data=data):
                self._write_gate_report("g5.json", data)
                gates = self._lift_gates()
                self.assertEqual(gates["gates"]["G5"]["status"], "manual")

    def test_duplicate_key_report_json_fails_closed_for_g4_and_g5(self) -> None:
        self._prepare_g5_fallback()
        for gate in ("G4", "G5"):
            name = f"{gate.lower()}.json"
            other = "G5" if gate == "G4" else "G4"
            cases = (
                (
                    '{"verdict": "red", "verdict": "green", '
                    f'"gate": "{gate}", "date": "2027-01-02"}}',
                    "report_field_conflict",
                ),
                (
                    '{"gate": "' + gate + '", "gate": "' + other + '", '
                    '"verdict": "green", "date": "2027-01-02"}',
                    "gate_mismatch",
                ),
                (
                    '{"green": false, "green": true, "date": "2027-01-02"}',
                    "report_field_conflict",
                ),
                (
                    '{"verdict": "green", "date": "2026-12-01", '
                    '"date": "2027-01-02"}',
                    "report_field_conflict",
                ),
            )
            for text, reason in cases:
                with self.subTest(gate=gate, text=text):
                    self._write_raw_gate_report(name, text)
                    gates = self._lift_gates()
                    self.assertEqual(gates["gates"][gate]["status"], "manual")
                    self.assertIn(
                        f"{gate}:manual:{reason}", gates["blocking"]
                    )
                    self.assertIn(
                        f"runtime/usage/track4_lift/{name}",
                        gates["gates"][gate]["evidence"],
                    )
        for gate in ("G4", "G5"):
            with self.subTest(gate=gate, identical=True):
                self._write_raw_gate_report(
                    f"{gate.lower()}.json",
                    '{"gate": "' + gate + '", "gate": "' + gate + '", '
                    '"verdict": "green", "verdict": "green", '
                    '"date": "2027-01-01", "date": "2027-01-01"}',
                )
                gates = self._lift_gates()
                self.assertEqual(gates["gates"][gate]["status"], "go")

    def test_conflicting_g5_fact_fields_fail_closed(self) -> None:
        self._prepare_g5_fallback()
        self._write_verdict_facts(
            [],
            [
                "- [2027-01-01] rewrite.g5.retirement-reaudit — "
                "verdict=green; status=red; gate=G5; date=2027-01-01 "
                "(from ops)",
            ],
        )
        gates = self._lift_gates()
        self.assertEqual(gates["gates"]["G5"]["status"], "manual")

    def test_duplicate_conflicting_fact_fields_fail_closed(self) -> None:
        cases = (
            (
                "duplicate_verdict",
                [
                    "- [2027-01-01] rewrite.g4.parity-verdict — "
                    "verdict=red; verdict=green; gate=G4; owner=reviewer "
                    "(from reviewer)",
                ],
                [],
                "G4",
                "G4:manual:fact_field_conflict",
                "conflicting duplicate fields: verdict=red|green",
            ),
            (
                "duplicate_status",
                [],
                [
                    "- [2027-01-01] rewrite.g5.retirement-reaudit — "
                    "status=red; status=green; gate=G5; owner=ops (from ops)",
                ],
                "G5",
                "G5:manual:fact_field_conflict",
                "conflicting duplicate fields: status=red|green",
            ),
            (
                "duplicate_gate",
                [
                    "- [2027-01-01] rewrite.g4.parity-verdict — "
                    "gate=G5; gate=G4; verdict=green; owner=reviewer "
                    "(from reviewer)",
                ],
                [],
                "G4",
                "G4:manual:gate_mismatch",
                "duplicate gate=G5/G4 != G4",
            ),
        )
        self._all_green()
        for name, g4_lines, g5_lines, gate, blocking, evidence in cases:
            with self.subTest(case=name):
                self._write_verdict_facts(g4_lines, g5_lines)
                gates = self._lift_gates()
                self.assertEqual(gates["gates"][gate]["status"], "manual")
                self.assertIn(blocking, gates["blocking"])
                self.assertIn(evidence, gates["gates"][gate]["evidence"])
                self.assertEqual(gates["verdict"], "PENDING")

    def test_duplicate_identical_fact_fields_pass(self) -> None:
        self._all_green()
        self._write_verdict_facts(
            [
                "- [2027-01-01] rewrite.g4.parity-verdict — "
                "verdict=green; verdict=green; gate=G4; gate=G4; "
                "owner=reviewer (from reviewer)",
            ],
            [
                "- [2027-01-01] rewrite.g5.retirement-reaudit — "
                "status=green; status=green; gate=G5; gate=G5; "
                "owner=ops (from ops)",
            ],
        )
        gates = self._lift_gates()
        self.assertEqual(gates["gates"]["G4"]["status"], "go")
        self.assertEqual(gates["gates"]["G5"]["status"], "go")
        self.assertEqual(gates["verdict"], "GO")

    def test_pre_clock_fact_date_keeps_g4_manual_with_stale_record(self) -> None:
        self._all_green()
        self._write_verdict_facts(
            [
                "- [2026-12-29] rewrite.g4.parity-verdict — "
                "status=green; date=2026-12-29; owner=reviewer (from reviewer)",
            ],
            [
                "- [2027-01-01] rewrite.g5.retirement-reaudit — "
                "status=green; date=2027-01-01; owner=ops (from ops)",
            ],
        )
        report = self._verify("2027-01-01T13:15:00Z")
        gates = report["lift_gates"]
        self.assertEqual(gates["gates"]["G4"]["status"], "manual")
        self.assertIn("G4:manual:stale_record", gates["blocking"])
        self.assertIn(
            "shared/memory/facts.md:rewrite.g4.parity-verdict",
            gates["gates"]["G4"]["evidence"],
        )
        self.assertIn("stale record:", gates["gates"]["G4"]["evidence"])
        self.assertEqual(gates["gates"]["G5"]["status"], "go")

    def test_fact_line_date_takes_precedence_over_value_date(self) -> None:
        self._all_green()
        self._write_verdict_facts(
            [
                "- [2026-12-29] rewrite.g4.parity-verdict — "
                "status=green; date=2027-01-01; owner=reviewer (from reviewer)",
            ],
            [
                "- [2027-01-01] rewrite.g5.retirement-reaudit — "
                "status=green; date=2027-01-01; owner=ops (from ops)",
            ],
        )
        gates = self._lift_gates()
        self.assertEqual(gates["gates"]["G4"]["status"], "manual")
        self.assertIn("G4:manual:stale_record", gates["blocking"])
        self.assertEqual(gates["gates"]["G5"]["status"], "go")

    def test_pre_clock_report_json_mtime_keeps_g5_manual(self) -> None:
        self._prepare_g5_fallback()
        self._write_gate_report(
            "g5.json", {"verdict": "green"}, mtime="2026-12-29T12:00:00Z"
        )
        gates = self._lift_gates()
        self.assertEqual(gates["gates"]["G5"]["status"], "manual")
        self.assertIn("G5:manual:stale_record", gates["blocking"])
        self.assertIn(
            "runtime/usage/track4_lift/g5.json",
            gates["gates"]["G5"]["evidence"],
        )
        self.assertIn("stale record:", gates["gates"]["G5"]["evidence"])

    def test_pre_clock_report_json_date_keeps_g5_manual(self) -> None:
        self._prepare_g5_fallback()
        self._write_gate_report(
            "g5.json",
            {"verdict": "green", "date": "2026-12-29"},
            mtime="2027-01-01T13:05:00Z",
        )
        gates = self._lift_gates()
        self.assertEqual(gates["gates"]["G5"]["status"], "manual")
        self.assertIn("G5:manual:stale_record", gates["blocking"])
        self.assertIn("date=2026-12-29", gates["gates"]["G5"]["evidence"])

    def test_fresh_fact_date_marks_g4_and_g5_go(self) -> None:
        self._all_green()
        self._write_verdict_facts(
            [
                "- [2027-01-01] rewrite.g4.parity-verdict — "
                "status=green; date=2027-01-01; owner=reviewer (from reviewer)",
            ],
            [
                "- [2027-01-01] rewrite.g5.retirement-reaudit — "
                "verdict=green; date=2027-01-01; owner=ops (from ops)",
            ],
        )
        report = self._verify("2027-01-01T13:15:00Z")
        gates = report["lift_gates"]
        self.assertEqual(gates["gates"]["G4"]["status"], "go")
        self.assertEqual(gates["gates"]["G5"]["status"], "go")
        self.assertEqual(gates["verdict"], "GO")

    def test_fresh_report_json_date_marks_g4_and_g5_go(self) -> None:
        self._prepare_g5_fallback()
        self._write_gate_report(
            "g4.json",
            {"verdict": "green", "date": "2027-01-01"},
            mtime="2026-12-28T12:00:00Z",
        )
        self._write_gate_report(
            "g5.json",
            {"status": "green", "date": "2027-01-01"},
            mtime="2026-12-28T12:00:00Z",
        )
        report = self._verify("2027-01-01T13:15:00Z")
        gates = report["lift_gates"]
        self.assertEqual(gates["gates"]["G4"]["status"], "go")
        self.assertEqual(gates["gates"]["G5"]["status"], "go")
        self.assertEqual(gates["verdict"], "GO")

    def test_future_fact_date_fails_closed_before_now_and_passes_on_the_day(self) -> None:
        self._all_green(pre_clock=True)
        facts = (
            [
                "- [2027-01-01] rewrite.g4.parity-verdict — "
                "status=green; date=2027-01-01; owner=reviewer (from reviewer)",
            ],
            [
                "- [2027-01-01] rewrite.g5.retirement-reaudit — "
                "verdict=green; date=2027-01-01; owner=ops (from ops)",
            ],
        )
        self._write_verdict_facts(*facts)
        early = self._verify("2026-12-30T23:00:00Z")["lift_gates"]
        self.assertEqual(early["gates"]["G4"]["status"], "manual")
        self.assertEqual(early["gates"]["G5"]["status"], "manual")
        self.assertIn("G4:manual:record_future", early["blocking"])
        self.assertIn("G5:manual:record_future", early["blocking"])
        for gate in ("G4", "G5"):
            self.assertIn("future record:", early["gates"][gate]["evidence"])
            self.assertIn("date=2027-01-01", early["gates"][gate]["evidence"])
            self.assertIn("2026-12-30T23:00:00Z", early["gates"][gate]["evidence"])
        self.assertEqual(early["verdict"], "PENDING")
        self._all_green()
        self._write_verdict_facts(*facts)
        on_day = self._verify("2027-01-01T13:15:00Z")["lift_gates"]
        self.assertEqual(on_day["gates"]["G4"]["status"], "go")
        self.assertEqual(on_day["gates"]["G5"]["status"], "go")
        self.assertEqual(on_day["verdict"], "GO")

    def test_future_report_json_date_fails_closed_before_now_and_passes_on_the_day(
        self,
    ) -> None:
        self._prepare_g5_fallback()
        self._write_gate_report(
            "g4.json",
            {"verdict": "green", "date": "2027-01-01"},
            mtime="2026-12-28T12:00:00Z",
        )
        self._write_gate_report(
            "g5.json",
            {"status": "green", "date": "2027-01-01"},
            mtime="2026-12-28T12:00:00Z",
        )
        early = self._verify("2026-12-30T23:00:00Z")["lift_gates"]
        self.assertEqual(early["gates"]["G4"]["status"], "manual")
        self.assertEqual(early["gates"]["G5"]["status"], "manual")
        self.assertIn("G4:manual:record_future", early["blocking"])
        self.assertIn("G5:manual:record_future", early["blocking"])
        self.assertIn(
            "runtime/usage/track4_lift/g4.json (future record: date=2027-01-01",
            early["gates"]["G4"]["evidence"],
        )
        self.assertIn(
            "runtime/usage/track4_lift/g5.json (future record: date=2027-01-01",
            early["gates"]["G5"]["evidence"],
        )
        on_day = self._verify("2027-01-01T13:15:00Z")["lift_gates"]
        self.assertEqual(on_day["gates"]["G4"]["status"], "go")
        self.assertEqual(on_day["gates"]["G5"]["status"], "go")
        self.assertEqual(on_day["verdict"], "GO")

    def test_future_report_json_mtime_fails_closed_before_now(self) -> None:
        self._prepare_g5_fallback()
        self._write_gate_report(
            "g5.json", {"verdict": "green"}, mtime="2027-01-01T13:05:00Z"
        )
        early = self._verify("2026-12-30T23:00:00Z")["lift_gates"]
        self.assertEqual(early["gates"]["G5"]["status"], "manual")
        self.assertIn("G5:manual:record_future", early["blocking"])
        self.assertIn(
            "runtime/usage/track4_lift/g5.json "
            "(future record: mtime=2027-01-01T13:05:00Z > 2026-12-30T23:00:00Z)",
            early["gates"]["G5"]["evidence"],
        )
        on_day = self._verify("2027-01-01T13:15:00Z")["lift_gates"]
        self.assertEqual(on_day["gates"]["G5"]["status"], "go")

    def test_future_retirement_audit_refresh_fails_closed_before_now(
        self,
    ) -> None:
        self._prepare_g5_fallback()
        for refresh in ("2027-01-01", "2027-01-01T13:05:00Z"):
            with self.subTest(refresh=refresh):
                self._write_retirement_audit(
                    self._audit_refresh_text(refresh=refresh),
                    mtime="2026-12-28T12:00:00Z",
                )
                early = self._verify("2026-12-30T23:00:00Z")["lift_gates"]
                self.assertEqual(early["gates"]["G5"]["status"], "manual")
                self.assertIn("G5:manual:record_future", early["blocking"])
                self.assertIn(
                    "future record: refreshed", early["gates"]["G5"]["evidence"]
                )
                self.assertIn(refresh, early["gates"]["G5"]["evidence"])
                self.assertIn(
                    "2026-12-30T23:00:00Z", early["gates"]["G5"]["evidence"]
                )
                on_day = self._verify("2027-01-01T13:15:00Z")["lift_gates"]
                self.assertEqual(on_day["gates"]["G5"]["status"], "go")

    def test_fact_declaring_other_gate_does_not_resolve_the_wrong_gate(self) -> None:
        self._all_green()
        self._write_verdict_facts(
            [
                "- [2027-01-01] rewrite.g4.parity-verdict — "
                "status=green; gate=G5; owner=reviewer (from reviewer)",
            ],
            [
                "- [2027-01-01] rewrite.g5.retirement-reaudit — "
                "status=green; gate=G4; owner=ops (from ops)",
            ],
        )
        gates = self._lift_gates()
        self.assertEqual(gates["gates"]["G4"]["status"], "manual")
        self.assertEqual(gates["gates"]["G5"]["status"], "manual")
        self.assertIn("G4:manual:gate_mismatch", gates["blocking"])
        self.assertIn("G5:manual:gate_mismatch", gates["blocking"])
        self.assertIn("gate=G5 != G4", gates["gates"]["G4"]["evidence"])
        self.assertIn("gate=G4 != G5", gates["gates"]["G5"]["evidence"])

    def test_report_json_declaring_other_gate_does_not_resolve_the_wrong_gate(
        self,
    ) -> None:
        self._prepare_g5_fallback()
        self._write_gate_report(
            "g4.json", {"verdict": "green", "gate": "G5", "date": "2027-01-01"}
        )
        self._write_gate_report(
            "g5.json", {"verdict": "green", "gate": "G4", "date": "2027-01-01"}
        )
        gates = self._lift_gates()
        self.assertEqual(gates["gates"]["G4"]["status"], "manual")
        self.assertEqual(gates["gates"]["G5"]["status"], "manual")
        self.assertIn("G4:manual:gate_mismatch", gates["blocking"])
        self.assertIn("G5:manual:gate_mismatch", gates["blocking"])
        self.assertIn("gate=G5 != G4", gates["gates"]["G4"]["evidence"])
        self.assertIn("gate=G4 != G5", gates["gates"]["G5"]["evidence"])

    def test_pre_clock_red_fact_no_longer_blocks(self) -> None:
        self._all_green()
        self._write_verdict_facts(
            [
                "- [2026-12-29] rewrite.g4.parity-verdict — "
                "status=red; owner=reviewer (from reviewer)",
            ],
            [
                "- [2026-12-29] rewrite.g5.retirement-reaudit — "
                "status=red; owner=ops (from ops)",
            ],
        )
        report = self._verify("2027-01-01T13:15:00Z")
        gates = report["lift_gates"]
        self.assertEqual(gates["gates"]["G4"]["status"], "manual")
        self.assertEqual(gates["gates"]["G5"]["status"], "manual")
        self.assertNotIn("G4:no_go:parity_verdict_red", gates["blocking"])
        self.assertNotIn("G5:no_go:reaudit_verdict_red", gates["blocking"])
        self.assertIn("G4:manual:stale_record", gates["blocking"])
        self.assertIn("G5:manual:stale_record", gates["blocking"])
        self.assertEqual(gates["verdict"], "PENDING")

    def test_later_matching_fact_key_supersedes_earlier_no_go(self) -> None:
        self._all_green()
        self._write_verdict_facts(
            [
                "- [2027-01-01] rewrite.g4.a-red-verdict — "
                "status=red; owner=reviewer (from reviewer)",
                "- [2027-01-01] rewrite.g4.z-green-verdict — "
                "status=green; owner=reviewer (from reviewer)",
                "- [2027-01-01] rewrite.g4.zz-note — note=in-progress (from reviewer)",
            ],
            [
                "- [2027-01-01] rewrite.g5.a-red-reaudit — "
                "verdict=fail; owner=ops (from ops)",
                "- [2027-01-01] rewrite.g5.z-green-reaudit — "
                "verdict=green; owner=ops (from ops)",
            ],
        )
        report = self._verify("2027-01-01T13:15:00Z")
        gates = report["lift_gates"]
        self.assertEqual(gates["gates"]["G4"]["status"], "go")
        self.assertEqual(gates["gates"]["G5"]["status"], "go")
        self.assertEqual(
            gates["gates"]["G4"]["evidence"],
            "shared/memory/facts.md:rewrite.g4.z-green-verdict",
        )
        self.assertEqual(
            gates["gates"]["G5"]["evidence"],
            "shared/memory/facts.md:rewrite.g5.z-green-reaudit",
        )
        self.assertEqual(gates["verdict"], "GO")

    def test_later_no_go_fact_key_supersedes_earlier_go(self) -> None:
        self._all_green()
        self._write_verdict_facts(
            [
                "- [2027-01-01] rewrite.g4.a-green-verdict — "
                "status=green; owner=reviewer (from reviewer)",
                "- [2027-01-01] rewrite.g4.z-red-verdict — "
                "status=red; owner=reviewer (from reviewer)",
            ],
            [
                "- [2027-01-01] rewrite.g5.a-green-reaudit — "
                "status=green; owner=ops (from ops)",
                "- [2027-01-01] rewrite.g5.z-red-reaudit — "
                "status=red; owner=ops (from ops)",
            ],
        )
        report = self._verify("2027-01-01T13:15:00Z")
        gates = report["lift_gates"]
        self.assertEqual(gates["gates"]["G4"]["status"], "no_go")
        self.assertEqual(gates["gates"]["G5"]["status"], "no_go")
        self.assertIn("G4:no_go:parity_verdict_red", gates["blocking"])
        self.assertIn("G5:no_go:reaudit_verdict_red", gates["blocking"])
        self.assertEqual(gates["verdict"], "NO-GO")

    def test_same_key_append_resolves_last_wins(self) -> None:
        self._all_green()
        self._write_verdict_facts(
            [
                "- [2027-01-01] rewrite.g4.parity-verdict — "
                "status=red; owner=reviewer (from reviewer)",
                "- [2027-01-01] rewrite.g4.parity-verdict — "
                "status=green; owner=reviewer (from reviewer)",
            ],
            [
                "- [2027-01-01] rewrite.g5.retirement-reaudit — "
                "status=green; owner=ops (from ops)",
                "- [2027-01-01] rewrite.g5.retirement-reaudit — "
                "status=red; owner=ops (from ops)",
            ],
        )
        report = self._verify("2027-01-01T13:15:00Z")
        gates = report["lift_gates"]
        self.assertEqual(gates["gates"]["G4"]["status"], "go")
        self.assertEqual(gates["gates"]["G5"]["status"], "no_go")
        self.assertEqual(
            gates["gates"]["G4"]["evidence"],
            "shared/memory/facts.md:rewrite.g4.parity-verdict",
        )
        self.assertIn("G5:no_go:reaudit_verdict_red", gates["blocking"])
        self.assertEqual(gates["verdict"], "NO-GO")

    def _message_body_for(self, report: dict) -> str:
        report_path = self.home / "runtime" / "usage" / "track4_onweek" / "report.json"
        return track4_onweek._message_body(report, report_path)

    def _non_lift_lines(self, body: str) -> list[str]:
        return [
            line
            for line in body.splitlines()
            if not line.startswith("Lift gates (G1-G7):")
            and not any(
                line.startswith(f"- {gate} ")
                for gate in track4_onweek.GATE_ORDER
            )
        ]

    def _assert_lift_block(self, report: dict, body: str) -> None:
        lift = report["lift_gates"]
        blocking = ", ".join(lift["blocking"]) if lift["blocking"] else "none"
        self.assertIn(
            f"Lift gates (G1-G7): verdict={lift['verdict']} blocking={blocking}",
            body,
        )
        for gate in track4_onweek.GATE_ORDER:
            info = lift["gates"][gate]
            self.assertIn(
                f"- {gate} {info['name']}: status={info['status']} "
                f"evidence={info['evidence']}",
                body,
            )
        legacy = self._message_body_for(
            {key: value for key, value in report.items() if key != "lift_gates"}
        )
        self.assertNotIn("Lift gates (G1-G7):", legacy)
        self.assertEqual(self._non_lift_lines(body), legacy.splitlines())

    def test_message_body_go_includes_lift_gates_verdict(self) -> None:
        self._all_green()
        report = self._verify("2027-01-01T13:15:00Z")
        self.assertEqual(report["lift_gates"]["verdict"], "GO")
        body = self._message_body_for(report)
        self._assert_lift_block(report, body)
        self.assertIn("Lift gates (G1-G7): verdict=GO blocking=none", body)
        self.assertEqual(
            sum(1 for line in body.splitlines() if line.startswith("- G")), 7
        )

    def test_message_body_no_go_ineligible_flag_includes_blocking(self) -> None:
        self._all_green()
        self.env_path.write_text(
            POST_CLOSEOUT_ENV_LINES.replace(
                "AGENTS_GUARD_ENGINE_V2=on", "AGENTS_GUARD_ENGINE_V2=shadow"
            ),
            encoding="utf-8",
        )
        new_sha = hashlib.sha256(self.env_path.read_bytes()).hexdigest()
        with mock.patch.object(track4_onweek, "POST_CLOSEOUT_ENV_SHA256", new_sha):
            report = self._verify("2027-01-01T13:15:00Z")
        self.assertEqual(report["lift_gates"]["verdict"], "NO-GO")
        body = self._message_body_for(report)
        self._assert_lift_block(report, body)
        self.assertIn(
            "Lift gates (G1-G7): verdict=NO-GO blocking=G1:no_go:", body
        )
        self.assertIn("AGENTS_GUARD_ENGINE_V2", body)
        self.assertIn("- G1 five v2 flags plus panel on continuously for 7x24h: status=no_go ", body)

    def test_message_body_no_go_drift_includes_blocking_and_per_gate_lines(self) -> None:
        self._all_green()
        self._append_row(
            "metrics_v2",
            {"ts": "2026-12-25T14:00:25Z", "flag": "on", "matched": False},
        )
        report = self._verify("2027-01-01T13:15:00Z")
        self.assertEqual(report["lift_gates"]["verdict"], "NO-GO")
        body = self._message_body_for(report)
        self._assert_lift_block(report, body)
        self.assertIn("verdict=NO-GO blocking=G2:no_go:canary_unmatched:metrics_v2", body)
        self.assertIn("- G2 green differential, shadow and canary evidence: status=no_go ", body)

    def test_message_body_pending_includes_blocking_and_per_gate_lines(self) -> None:
        self._all_green(pre_clock=True)
        report = self._verify("2026-12-30T23:00:00Z")
        self.assertEqual(report["lift_gates"]["verdict"], "PENDING")
        body = self._message_body_for(report)
        self._assert_lift_block(report, body)
        self.assertIn("verdict=PENDING blocking=", body)
        self.assertIn("G1:pending:clock_pending:", body)
        self.assertIn("G3:pending:", body)
        self.assertIn("G4:manual:record_future", body)
        self.assertIn("G5:manual:record_future", body)
        self.assertIn("- G1 five v2 flags plus panel on continuously for 7x24h: status=pending ", body)
        self.assertIn("- G4 reviewer parity audit green: status=manual ", body)

    def test_message_body_without_lift_gates_key_renders_legacy_lines(self) -> None:
        self._all_green()
        report = self._verify("2027-01-01T13:15:00Z")
        legacy_report = {
            key: value for key, value in report.items() if key != "lift_gates"
        }
        body = self._message_body_for(legacy_report)
        self.assertNotIn("Lift gates (G1-G7):", body)
        self.assertIn("Drift: none", body)
        self.assertIn("Report JSON (keys-and-hashes only):", body)

    def test_message_body_includes_coverage_gate_projection(self) -> None:
        self._all_green()
        report = self._verify("2027-01-01T13:15:00Z")
        body = self._message_body_for(report)
        for stage, info in report["canaries"].items():
            coverage = info["coverage"]
            self.assertIn(
                f"- {stage}: ",
                body,
            )
            self.assertIn(
                f"coverage_rows={coverage['rows']}/{coverage['min_rows']} "
                f"max_gap_s={coverage['max_gap_seconds']} "
                f"min_rows_full_week={coverage['min_rows_full_week']} "
                f"projected_rows_at_window_end={coverage['projected_rows_at_window_end']} "
                f"rows_slack={coverage['rows_slack']} "
                f"rows_ok={coverage['rows_ok']} "
                f"gap_ok={coverage['gap_ok']} ok={info['ok']}",
                body,
            )

    def test_message_body_includes_missed_slots_count_and_list(self) -> None:
        self._all_green()
        report = self._verify("2027-01-01T13:15:00Z")
        clean = copy.deepcopy(report)
        for info in clean["canaries"].values():
            info["coverage"]["missed_slots"] = []
            info["coverage"]["missed_slots_count"] = 0
        clean_body = self._message_body_for(clean)
        for stage in track4_onweek.CANARY_STAGES:
            line = next(
                line
                for line in clean_body.splitlines()
                if line.startswith(f"- {stage}: ")
            )
            self.assertIn("missed_slots_count=0 missed_slots=[]", line)
        missed = copy.deepcopy(report)
        missed["canaries"]["metrics_v2"]["coverage"]["missed_slots"] = [
            "2026-12-31T23:15:25Z"
        ]
        missed["canaries"]["metrics_v2"]["coverage"]["missed_slots_count"] = 1
        body = self._message_body_for(missed)
        line = next(
            line
            for line in body.splitlines()
            if line.startswith("- metrics_v2: ")
        )
        self.assertIn(
            "missed_slots_count=1 missed_slots=[2026-12-31T23:15:25Z]",
            line,
        )

    def test_missed_slots_fields_are_informational_in_all_green_report(self) -> None:
        self._all_green()
        report = self._verify("2027-01-01T13:15:00Z")
        for stage in track4_onweek.CANARY_STAGES:
            coverage = report["canaries"][stage]["coverage"]
            self.assertIn("missed_slots", coverage)
            self.assertIn("missed_slots_count", coverage)
            self.assertEqual(
                coverage["missed_slots_count"], len(coverage["missed_slots"])
            )
            self.assertEqual(
                coverage["missed_slots"], sorted(coverage["missed_slots"])
            )
            self.assertTrue(coverage["rows_ok"], stage)
        self.assertEqual(report["drift"], [])
        self.assertTrue(report["ok"])
        self.assertTrue(report["eligible"])
        self.assertEqual(report["lift_gates"]["verdict"], "GO")

    def test_message_body_without_projection_keys_renders_legacy_line(self) -> None:
        self._all_green()
        report = self._verify("2027-01-01T13:15:00Z")
        legacy_report = copy.deepcopy(report)
        for info in legacy_report["canaries"].values():
            coverage = info["coverage"]
            for key in (
                "min_rows_full_week",
                "projected_rows_at_window_end",
                "rows_slack",
                "rows_ok",
            ):
                coverage.pop(key, None)
        body = self._message_body_for(legacy_report)
        self.assertNotIn("min_rows_full_week=", body)
        self.assertNotIn("projected_rows_at_window_end=", body)
        self.assertNotIn("rows_slack=", body)
        self.assertNotIn("rows_ok=", body)
        for stage, info in legacy_report["canaries"].items():
            coverage = info["coverage"]
            self.assertIn(
                f"- {stage}: ",
                body,
            )
            self.assertIn(
                f"coverage_rows={coverage['rows']}/{coverage['min_rows']} "
                f"max_gap_s={coverage['max_gap_seconds']} "
                f"gap_ok={coverage['gap_ok']} ok={info['ok']}",
                body,
            )

        partial_report = copy.deepcopy(report)
        for info in partial_report["canaries"].values():
            info["coverage"] = {"rows": 1, "min_rows": 2, "rows_ok": False}
        partial_body = self._message_body_for(partial_report)
        self.assertIn(
            "min_rows_full_week=n/a projected_rows_at_window_end=n/a "
            "rows_slack=n/a rows_ok=False",
            partial_body,
        )

    def _lift_block_lines(self, text: str) -> list[str]:
        return [
            line
            for line in text.splitlines()
            if line.startswith("Lift gates (G1-G7):")
            or any(line.startswith(f"- {gate} ") for gate in track4_onweek.GATE_ORDER)
        ]

    def test_render_includes_lift_gates_verdict_blocking_and_per_gate_status(self) -> None:
        self._all_green()
        report = self._verify("2027-01-01T13:15:00Z")
        self.assertEqual(report["lift_gates"]["verdict"], "GO")
        rendered = track4_onweek.render(report)
        body = self._message_body_for(report)
        self.assertIn("Lift gates (G1-G7): verdict=GO blocking=none", rendered)
        self.assertEqual(
            self._lift_block_lines(rendered), self._lift_block_lines(body)
        )
        self.assertEqual(len(self._lift_block_lines(rendered)), 8)

    def test_render_no_go_includes_blocking_and_per_gate_status(self) -> None:
        self._all_green()
        self._append_row(
            "metrics_v2",
            {"ts": "2026-12-25T14:00:25Z", "flag": "on", "matched": False},
        )
        report = self._verify("2027-01-01T13:15:00Z")
        self.assertEqual(report["lift_gates"]["verdict"], "NO-GO")
        rendered = track4_onweek.render(report)
        body = self._message_body_for(report)
        self.assertIn(
            "Lift gates (G1-G7): verdict=NO-GO "
            "blocking=G2:no_go:canary_unmatched:metrics_v2",
            rendered,
        )
        self.assertEqual(
            self._lift_block_lines(rendered), self._lift_block_lines(body)
        )

    def test_render_without_lift_gates_key_renders_legacy_lines(self) -> None:
        self._all_green()
        report = self._verify("2027-01-01T13:15:00Z")
        legacy_report = {
            key: value for key, value in report.items() if key != "lift_gates"
        }
        rendered = track4_onweek.render(legacy_report)
        self.assertNotIn("Lift gates (G1-G7):", rendered)
        self.assertEqual(self._lift_block_lines(rendered), [])
        self.assertEqual(
            rendered.splitlines(),
            [
                line
                for line in track4_onweek.render(report).splitlines()
                if not line.startswith("Lift gates (G1-G7):")
                and not any(
                    line.startswith(f"- {gate} ")
                    for gate in track4_onweek.GATE_ORDER
                )
            ],
        )


    def test_malformed_canary_jsonl_line_fails_closed_on_g2(self) -> None:
        self._all_green()
        for stage in track4_onweek.CANARY_STAGES:
            path = self.shadow_dir / f"{stage}.jsonl"
            with path.open("a", encoding="utf-8") as handle:
                # Corrupt JSON that would have been an unmatched/error/flag-off
                # post-flip row; if skipped silently it hides the failure.
                handle.write(
                    '{"ts": "2026-12-26T00:00:00Z", "flag": "off", '
                    '"matched": false, "error": "boom"\n'
                )
        report = self._verify("2027-01-01T13:15:00Z")
        for stage in track4_onweek.CANARY_STAGES:
            self.assertIn(f"canary_malformed:{stage}", report["drift"])
            info = report["canaries"][stage]
            self.assertEqual(info["malformed_lines"], 1)
            self.assertFalse(info["ok"])
            self.assertTrue(info["coverage"]["ok"])
        gates = report["lift_gates"]
        self.assertEqual(gates["gates"]["G2"]["status"], "no_go")
        self.assertIn("canary_malformed:metrics_v2", gates["gates"]["G2"]["drift"])
        self.assertIn(
            "canary_malformed:panel_static_v2", gates["gates"]["G2"]["drift"]
        )
        self.assertEqual(gates["verdict"], "NO-GO")
        self.assertFalse(report["ok"])

    def test_non_object_jsonl_lines_count_as_malformed(self) -> None:
        self._all_green()
        path = self.shadow_dir / "metrics_v2.jsonl"
        original = path.read_text(encoding="utf-8")
        for payload in ("[1, 2]", '"just-a-string"', "42"):
            with self.subTest(payload=payload):
                path.write_text(original + payload + "\n", encoding="utf-8")
                report = self._verify("2027-01-01T13:15:00Z")
                self.assertIn("canary_malformed:metrics_v2", report["drift"])
                info = report["canaries"]["metrics_v2"]
                self.assertEqual(info["malformed_lines"], 1)
                self.assertFalse(info["ok"])
                self.assertEqual(report["lift_gates"]["gates"]["G2"]["status"], "no_go")

    def test_malformed_shadow_static_log_line_fails_closed_on_g2(self) -> None:
        self._all_green()
        stage = "guard_engine_v2"
        path = self.shadow_dir / f"{stage}.jsonl"
        with path.open("a", encoding="utf-8") as handle:
            handle.write('{"ts": "2026-12-25T13:03:34Z", "matched": false\n')
        report = self._verify("2027-01-01T13:15:00Z")
        self.assertIn(f"shadow_malformed:{stage}", report["drift"])
        info = report["shadow_static"][stage]
        self.assertEqual(info["malformed_lines"], 1)
        self.assertFalse(info["evidence_ok"])
        self.assertFalse(report["ok"])
        self.assertEqual(report["lift_gates"]["gates"]["G2"]["status"], "no_go")
        self.assertIn(
            f"shadow_malformed:{stage}", report["lift_gates"]["gates"]["G2"]["drift"]
        )

    def test_malformed_router_fallback_log_line_fails_closed_on_g2(self) -> None:
        self._all_green()
        path = self.shadow_dir / "router_fallback.jsonl"
        path.write_text('{"ts": "2026-12-25T14:00:00Z"\n', encoding="utf-8")
        report = self._verify("2027-01-01T13:15:00Z")
        self.assertIn("router_fallback_malformed", report["drift"])
        info = report["fallback"]
        self.assertTrue(info["present"])
        self.assertEqual(info["malformed_lines"], 1)
        self.assertFalse(info["ok"])
        self.assertEqual(report["lift_gates"]["gates"]["G2"]["status"], "no_go")
        self.assertIn(
            "router_fallback_malformed", report["lift_gates"]["gates"]["G2"]["drift"]
        )

    def test_malformed_expansion_ledger_line_fails_closed_on_g3(self) -> None:
        self._all_green()
        path = self.shadow_dir / "expansion_profile.jsonl"
        with path.open("a", encoding="utf-8") as handle:
            handle.write("[1, 2]\n")
        report = self._verify("2027-01-01T13:15:00Z")
        self.assertIn("expansion_ledger_malformed", report["drift"])
        self.assertEqual(report["expansion"]["malformed_lines"], 1)
        gates = report["lift_gates"]
        self.assertEqual(gates["gates"]["G3"]["status"], "no_go")
        self.assertIn(
            "expansion_ledger_malformed", gates["gates"]["G3"]["drift"]
        )
        self.assertNotIn(
            "expansion_ledger_malformed", gates["gates"]["G2"]["drift"]
        )
        self.assertEqual(gates["verdict"], "NO-GO")

    def test_blank_jsonl_lines_are_ignored_and_clean_logs_unchanged(self) -> None:
        self._all_green()
        for name in (
            "metrics_v2.jsonl",
            "panel_static_v2.jsonl",
            "guard_engine_v2.jsonl",
            "prompt_builder_v2.jsonl",
            "runner_stages_v2.jsonl",
            "expansion_profile.jsonl",
        ):
            path = self.shadow_dir / name
            with path.open("a", encoding="utf-8") as handle:
                handle.write("\n   \n\t\n")
        (self.shadow_dir / "router_fallback.jsonl").write_text(
            "\n  \n", encoding="utf-8"
        )
        report = self._verify("2027-01-01T13:15:00Z")
        self.assertEqual(report["drift"], [])
        for stage in track4_onweek.CANARY_STAGES:
            info = report["canaries"][stage]
            self.assertEqual(info["malformed_lines"], 0)
            self.assertTrue(info["ok"])
        for stage, info in report["shadow_static"].items():
            self.assertEqual(info["malformed_lines"], 0)
            self.assertTrue(info["evidence_ok"])
        self.assertEqual(report["fallback"]["malformed_lines"], 0)
        self.assertTrue(report["fallback"]["ok"])
        self.assertEqual(report["expansion"]["malformed_lines"], 0)
        self.assertEqual(report["lift_gates"]["verdict"], "GO")

    def test_malformed_drift_tokens_map_to_g2_and_g3(self) -> None:
        self.assertEqual(
            track4_onweek._drift_gate("canary_malformed:metrics_v2"), "G2"
        )
        self.assertEqual(
            track4_onweek._drift_gate("canary_malformed:panel_static_v2"), "G2"
        )
        self.assertEqual(
            track4_onweek._drift_gate("shadow_malformed:guard_engine_v2"), "G2"
        )
        self.assertEqual(
            track4_onweek._drift_gate("router_fallback_malformed"), "G2"
        )
        self.assertEqual(
            track4_onweek._drift_gate("expansion_ledger_malformed"), "G3"
        )


class KnownStallGapWaiverTests(unittest.TestCase):
    def test_documented_2026_12_26_gaps_are_waived_but_new_gaps_fail(self) -> None:
        start = datetime(2026, 12, 25, 13, 4, 5, tzinfo=timezone.utc)
        now = datetime(2027, 1, 1, 13, 15, tzinfo=timezone.utc)
        first_gap = track4_onweek._canary_coverage(
            "metrics_v2",
            [
                {"ts": "2026-12-26T12:30:27Z"},
                {"ts": "2026-12-26T13:01:20Z"},
            ],
            start,
            now,
        )
        self.assertTrue(first_gap["gap_ok"])
        self.assertEqual(first_gap["max_unwaived_gap_seconds"], 0)
        self.assertEqual(
            [item["seconds"] for item in first_gap["waived_gaps"]], [1853]
        )
        second_gap = track4_onweek._canary_coverage(
            "metrics_v2",
            [
                {"ts": "2026-12-26T16:15:28Z"},
                {"ts": "2026-12-26T17:01:09Z"},
            ],
            start,
            now,
        )
        self.assertTrue(second_gap["gap_ok"])
        self.assertEqual(
            [item["seconds"] for item in second_gap["waived_gaps"]], [2741]
        )
        # A gap one second different from the documented anomaly is not waived.
        changed = [
            {"ts": "2026-12-26T12:30:27Z"},
            {"ts": "2026-12-26T13:01:21Z"},
        ]
        drift = track4_onweek._canary_coverage("metrics_v2", changed, start, now)
        self.assertFalse(drift["gap_ok"])
        self.assertEqual(drift["waived_gaps"], [])
        self.assertEqual(drift["max_unwaived_gap_seconds"], 1854)
        panel = track4_onweek._canary_coverage(
            "panel_static_v2",
            [
                {"ts": "2026-12-26T16:16:24Z"},
                {"ts": "2026-12-26T17:01:11Z"},
            ],
            start,
            now,
        )
        self.assertTrue(panel["gap_ok"])
        self.assertEqual(panel["waived_gaps"][0]["seconds"], 2687)

    def test_six_newer_2026_12_27_gaps_are_waived_but_new_gap_fails(self) -> None:
        start = datetime(2026, 12, 25, 13, 4, 5, tzinfo=timezone.utc)
        now = datetime(2027, 1, 1, 13, 15, tzinfo=timezone.utc)
        cases = (
            ("metrics_v2", "2026-12-26T23:00:26Z", "2026-12-26T23:33:56Z", 2010),
            ("metrics_v2", "2026-12-27T02:00:31Z", "2026-12-27T02:36:36Z", 2165),
            ("metrics_v2", "2026-12-27T05:00:35Z", "2026-12-27T05:43:08Z", 2553),
            ("panel_static_v2", "2026-12-26T23:01:25Z", "2026-12-26T23:34:23Z", 1978),
            ("panel_static_v2", "2026-12-27T02:02:10Z", "2026-12-27T02:36:53Z", 2083),
            ("panel_static_v2", "2026-12-27T05:01:32Z", "2026-12-27T05:43:37Z", 2525),
        )
        for stage, first, second, seconds in cases:
            coverage = track4_onweek._canary_coverage(
                stage,
                [{"ts": first}, {"ts": second}],
                start,
                now,
            )
            self.assertTrue(coverage["gap_ok"], stage + " " + first)
            self.assertEqual(coverage["max_unwaived_gap_seconds"], 0)
            self.assertEqual(
                [item["seconds"] for item in coverage["waived_gaps"]], [seconds]
            )
        # A new >30m gap in the same window still reports drift.
        new_gap = track4_onweek._canary_coverage(
            "metrics_v2",
            [{"ts": "2026-12-27T07:45:23Z"}, {"ts": "2026-12-27T08:20:23Z"}],
            start,
            now,
        )
        self.assertFalse(new_gap["gap_ok"])
        self.assertEqual(new_gap["waived_gaps"], [])
        self.assertEqual(new_gap["max_unwaived_gap_seconds"], 2100)

    def test_2026_12_27_0600_timeout_gap_is_waived_but_new_gap_fails(self) -> None:
        start = datetime(2026, 12, 25, 13, 4, 5, tzinfo=timezone.utc)
        now = datetime(2027, 1, 1, 13, 15, tzinfo=timezone.utc)
        coverage = track4_onweek._canary_coverage(
            "metrics_v2",
            [{"ts": "2026-12-27T06:00:42Z"}, {"ts": "2026-12-27T07:25:17Z"}],
            start,
            now,
        )
        self.assertTrue(coverage["gap_ok"])
        self.assertEqual(coverage["max_unwaived_gap_seconds"], 0)
        self.assertEqual(
            [item["seconds"] for item in coverage["waived_gaps"]], [5075]
        )
        # An exact one-second shift is not waived, and a new >30m gap in the
        # same window still reports drift.
        shifted = track4_onweek._canary_coverage(
            "metrics_v2",
            [{"ts": "2026-12-27T06:00:42Z"}, {"ts": "2026-12-27T07:25:18Z"}],
            start,
            now,
        )
        self.assertFalse(shifted["gap_ok"])
        self.assertEqual(shifted["waived_gaps"], [])
        self.assertEqual(shifted["max_unwaived_gap_seconds"], 5076)
        new_gap = track4_onweek._canary_coverage(
            "metrics_v2",
            [{"ts": "2026-12-27T07:45:23Z"}, {"ts": "2026-12-27T08:20:23Z"}],
            start,
            now,
        )
        self.assertFalse(new_gap["gap_ok"])
        self.assertEqual(new_gap["waived_gaps"], [])
        self.assertEqual(new_gap["max_unwaived_gap_seconds"], 2100)

    def test_2026_12_27_1300_timeout_gap_is_waived_but_new_gap_fails(self) -> None:
        start = datetime(2026, 12, 25, 13, 4, 5, tzinfo=timezone.utc)
        now = datetime(2027, 1, 1, 13, 15, tzinfo=timezone.utc)
        coverage = track4_onweek._canary_coverage(
            "metrics_v2",
            [{"ts": "2026-12-27T13:00:24Z"}, {"ts": "2026-12-27T13:52:18Z"}],
            start,
            now,
        )
        self.assertTrue(coverage["gap_ok"])
        self.assertEqual(coverage["max_unwaived_gap_seconds"], 0)
        self.assertEqual(
            [item["seconds"] for item in coverage["waived_gaps"]], [3114]
        )
        # Exact pair only: a one-second shift still reports drift, and a
        # new >30m gap in the same window still fails.
        shifted = track4_onweek._canary_coverage(
            "metrics_v2",
            [{"ts": "2026-12-27T13:00:24Z"}, {"ts": "2026-12-27T13:52:19Z"}],
            start,
            now,
        )
        self.assertFalse(shifted["gap_ok"])
        self.assertEqual(shifted["waived_gaps"], [])
        self.assertEqual(shifted["max_unwaived_gap_seconds"], 3115)
        new_gap = track4_onweek._canary_coverage(
            "metrics_v2",
            [{"ts": "2026-12-27T14:00:24Z"}, {"ts": "2026-12-27T14:40:24Z"}],
            start,
            now,
        )
        self.assertFalse(new_gap["gap_ok"])
        self.assertEqual(new_gap["waived_gaps"], [])
        self.assertEqual(new_gap["max_unwaived_gap_seconds"], 2400)

    def test_2026_12_27_1515_and_1600_timeout_gaps_are_waived_but_new_gap_fails(self) -> None:
        start = datetime(2026, 12, 25, 13, 4, 5, tzinfo=timezone.utc)
        now = datetime(2027, 1, 1, 13, 15, tzinfo=timezone.utc)
        coverage = track4_onweek._canary_coverage(
            "metrics_v2",
            [
                {"ts": "2026-12-27T15:15:25Z"},
                {"ts": "2026-12-27T15:51:51Z"},
                {"ts": "2026-12-27T16:00:23Z"},
                {"ts": "2026-12-27T16:45:28Z"},
            ],
            start,
            now,
        )
        self.assertTrue(coverage["gap_ok"])
        self.assertEqual(coverage["max_unwaived_gap_seconds"], 512)
        self.assertEqual(
            [item["seconds"] for item in coverage["waived_gaps"]], [2186, 2705]
        )
        # Exact pairs only: a one-second shift still reports drift.
        shifted = track4_onweek._canary_coverage(
            "metrics_v2",
            [
                {"ts": "2026-12-27T15:15:25Z"},
                {"ts": "2026-12-27T15:51:52Z"},
                {"ts": "2026-12-27T16:00:23Z"},
                {"ts": "2026-12-27T16:45:29Z"},
            ],
            start,
            now,
        )
        self.assertFalse(shifted["gap_ok"])
        self.assertEqual(shifted["waived_gaps"], [])
        self.assertEqual(shifted["max_unwaived_gap_seconds"], 2706)
        new_gap = track4_onweek._canary_coverage(
            "metrics_v2",
            [{"ts": "2026-12-27T17:15:25Z"}, {"ts": "2026-12-27T17:55:25Z"}],
            start,
            now,
        )
        self.assertFalse(new_gap["gap_ok"])
        self.assertEqual(new_gap["waived_gaps"], [])
        self.assertEqual(new_gap["max_unwaived_gap_seconds"], 2400)

    def test_2026_12_29_host_map_skew_gaps_are_waived_but_shift_fails(self) -> None:
        start = datetime(2026, 12, 25, 13, 4, 5, tzinfo=timezone.utc)
        now = datetime(2027, 1, 1, 13, 15, tzinfo=timezone.utc)
        panel = track4_onweek._canary_coverage(
            "panel_static_v2",
            [
                {"ts": "2026-12-29T21:31:25Z"},
                {"ts": "2026-12-29T22:01:26Z"},
            ],
            start,
            now,
        )
        self.assertTrue(panel["gap_ok"])
        self.assertEqual(panel["max_unwaived_gap_seconds"], 0)
        self.assertEqual(
            [item["seconds"] for item in panel["waived_gaps"]], [1801]
        )
        shifted_panel = track4_onweek._canary_coverage(
            "panel_static_v2",
            [
                {"ts": "2026-12-29T21:31:25Z"},
                {"ts": "2026-12-29T22:01:27Z"},
            ],
            start,
            now,
        )
        self.assertFalse(shifted_panel["gap_ok"])
        self.assertEqual(shifted_panel["waived_gaps"], [])
        self.assertEqual(shifted_panel["max_unwaived_gap_seconds"], 1802)
        metrics = track4_onweek._canary_coverage(
            "metrics_v2",
            [
                {"ts": "2026-12-29T21:30:26Z"},
                {"ts": "2026-12-29T22:00:26Z"},
            ],
            start,
            now,
        )
        self.assertTrue(metrics["gap_ok"])
        self.assertEqual(metrics["max_unwaived_gap_seconds"], 0)
        self.assertEqual(
            [item["seconds"] for item in metrics["waived_gaps"]], [1800]
        )
        shifted_metrics = track4_onweek._canary_coverage(
            "metrics_v2",
            [
                {"ts": "2026-12-29T21:30:26Z"},
                {"ts": "2026-12-29T22:00:27Z"},
            ],
            start,
            now,
        )
        self.assertFalse(shifted_metrics["gap_ok"])
        self.assertEqual(shifted_metrics["waived_gaps"], [])
        self.assertEqual(shifted_metrics["max_unwaived_gap_seconds"], 1801)


class CanaryMissedSlotsTests(unittest.TestCase):
    """Informational missed_slots naming of nominal canary slots."""

    @staticmethod
    def _nominal_slots(
        start: datetime, phase_seconds: int, count: int
    ) -> list[datetime]:
        quarter = start.replace(
            minute=(start.minute // 15) * 15, second=0, microsecond=0
        )
        slot = quarter + timedelta(seconds=phase_seconds)
        if slot < start:
            slot += timedelta(minutes=15)
        return [slot + timedelta(minutes=15) * index for index in range(count)]

    @staticmethod
    def _rows(slots: list[datetime], *, skip: set[int] | None = None) -> list[dict]:
        skip = skip or set()
        return [
            {"ts": slot.strftime("%Y-%m-%dT%H:%M:%SZ")}
            for index, slot in enumerate(slots)
            if index not in skip
        ]

    def test_clean_full_grid_gives_no_missed_slots(self) -> None:
        cases = (
            (
                "metrics_v2",
                datetime(2026, 12, 25, 13, 4, 5, tzinfo=timezone.utc),
                25,
                "2026-12-25T13:15:25Z",
                "2027-01-01T13:00:25Z",
            ),
            (
                "panel_static_v2",
                datetime(2026, 12, 25, 13, 4, 3, tzinfo=timezone.utc),
                85,
                "2026-12-25T13:16:25Z",
                "2027-01-01T13:01:25Z",
            ),
        )
        now = datetime(2027, 1, 1, 13, 15, tzinfo=timezone.utc)
        for stage, start, phase, first_iso, last_iso in cases:
            with self.subTest(stage=stage):
                slots = self._nominal_slots(start, phase, 672)
                self.assertEqual(
                    slots[0].strftime("%Y-%m-%dT%H:%M:%SZ"), first_iso
                )
                self.assertEqual(
                    slots[-1].strftime("%Y-%m-%dT%H:%M:%SZ"), last_iso
                )
                coverage = track4_onweek._canary_coverage(
                    stage, self._rows(slots), start, now
                )
                self.assertEqual(coverage["missed_slots"], [])
                self.assertEqual(coverage["missed_slots_count"], 0)

    def test_one_skipped_slot_names_exactly_that_nominal_ts(self) -> None:
        start = datetime(2026, 12, 30, 11, 0, 0, tzinfo=timezone.utc)
        now = datetime(2026, 12, 30, 12, 0, 0, tzinfo=timezone.utc)
        slots = self._nominal_slots(start, 25, 4)
        coverage = track4_onweek._canary_coverage(
            "metrics_v2", self._rows(slots, skip={1}), start, now
        )
        self.assertEqual(
            coverage["missed_slots"], ["2026-12-30T11:15:25Z"]
        )
        self.assertEqual(coverage["missed_slots_count"], 1)
        # Informational only: rows_ok/ok/gap/first/last stay unchanged.
        self.assertEqual(coverage["rows"], 3)
        self.assertEqual(coverage["rows_raw"], 3)
        self.assertTrue(coverage["rows_ok"])
        self.assertTrue(coverage["gap_ok"])
        self.assertTrue(coverage["first_ok"])
        self.assertTrue(coverage["last_ok"])
        self.assertTrue(coverage["ok"])

    def test_tolerance_boundary_plus_89s_present_plus_91s_missing(self) -> None:
        start = datetime(2026, 12, 30, 11, 0, 0, tzinfo=timezone.utc)
        now = datetime(2026, 12, 30, 11, 17, 0, tzinfo=timezone.utc)
        rows = [
            {"ts": "2026-12-30T11:01:54Z"},  # slot 11:00:25 + 89s
            {"ts": "2026-12-30T11:16:56Z"},  # slot 11:15:25 + 91s
        ]
        coverage = track4_onweek._canary_coverage(
            "metrics_v2", rows, start, now
        )
        self.assertEqual(
            coverage["missed_slots"], ["2026-12-30T11:15:25Z"]
        )
        self.assertEqual(coverage["missed_slots_count"], 1)
        present = [{"ts": "2026-12-30T11:01:54Z"}]
        boundary = track4_onweek._canary_coverage(
            "metrics_v2", present, start, now
        )
        self.assertNotIn("2026-12-30T11:00:25Z", boundary["missed_slots"])
        self.assertIn("2026-12-30T11:15:25Z", boundary["missed_slots"])

    def test_catch_up_row_covers_only_nearest_nominal_slot(self) -> None:
        start = datetime(2026, 12, 30, 11, 0, 0, tzinfo=timezone.utc)
        now = datetime(2026, 12, 30, 11, 17, 0, tzinfo=timezone.utc)
        rows = [{"ts": "2026-12-30T11:15:55Z"}]  # within 90s of 11:15:25
        coverage = track4_onweek._canary_coverage(
            "metrics_v2", rows, start, now
        )
        self.assertEqual(
            coverage["missed_slots"], ["2026-12-30T11:00:25Z"]
        )
        self.assertEqual(coverage["missed_slots_count"], 1)

    def test_waived_known_stall_gaps_slots_are_excluded(self) -> None:
        start = datetime(2026, 12, 26, 12, 15, 0, tzinfo=timezone.utc)
        now = datetime(2026, 12, 26, 13, 15, 0, tzinfo=timezone.utc)
        rows = [
            {"ts": "2026-12-26T12:30:27Z"},
            {"ts": "2026-12-26T13:01:20Z"},
        ]
        coverage = track4_onweek._canary_coverage(
            "metrics_v2", rows, start, now
        )
        self.assertEqual(
            coverage["missed_slots"], ["2026-12-26T12:15:25Z"]
        )
        self.assertEqual(coverage["missed_slots_count"], 1)
        self.assertNotIn("2026-12-26T12:45:25Z", coverage["missed_slots"])

    def test_slot_with_unelapsed_tolerance_is_not_reported(self) -> None:
        start = datetime(2026, 12, 30, 11, 0, 0, tzinfo=timezone.utc)
        rows = [{"ts": "2026-12-30T11:00:25Z"}]
        before = track4_onweek._canary_coverage(
            "metrics_v2",
            rows,
            start,
            datetime(2026, 12, 30, 11, 16, 54, tzinfo=timezone.utc),
        )
        self.assertEqual(before["missed_slots"], [])
        self.assertEqual(before["missed_slots_count"], 0)
        elapsed = track4_onweek._canary_coverage(
            "metrics_v2",
            rows,
            start,
            datetime(2026, 12, 30, 11, 16, 55, tzinfo=timezone.utc),
        )
        self.assertEqual(
            elapsed["missed_slots"], ["2026-12-30T11:15:25Z"]
        )
        self.assertEqual(elapsed["missed_slots_count"], 1)


class CanaryCoverageGateMarginTests(unittest.TestCase):
    """Pin the metrics_v2 projection and the 2-row margin at the gate.

    Read-only accounting at origin/main 9339b46 plus the 2026-12-27T15:15:25Z->
    15:51:51Z and 16:00:23Z->16:45:28Z waiver pairs (10 metrics_v2 pairs, 14
    exact waiver pairs total across both canary stages): the observed 199
    post-flip rows through 2026-12-27T17:15:25Z already miss 10 of the 672
    weekly slots. Under an uninterrupted 15m cadence:
    - the queued 2026-12-27T17:45:30Z gate re-run (msg_179836755059410bd46)
      sees 201 rows vs min_rows 206 (rows_ok=false) with gap_ok=true, so
      canary_coverage_low:metrics_v2 legitimately remains (not a regression);
    - rows_ok first holds transiently at 2026-12-30T15:45:25Z (481/481);
      because min_rows is scaled by 660/672 while the window is partial,
      rows_ok only holds just after each 15m row lands until it becomes
      continuous at 2026-12-31T04:30:25Z (532/532);
    - the 2027-01-01T13:04:05Z gate projects rows=662 vs min_rows=660
      (2 rows of slack), so three additional missed slots fail the gate.
    """

    START = datetime(2026, 12, 25, 13, 4, 5, tzinfo=timezone.utc)
    SNAPSHOT_LAST = datetime(2026, 12, 27, 17, 15, 25, tzinfo=timezone.utc)

    @staticmethod
    def _snapshot() -> list[dict]:
        cur = datetime(2026, 12, 25, 13, 15, 25, tzinfo=timezone.utc)
        end = datetime(2026, 12, 27, 17, 15, 25, tzinfo=timezone.utc)
        stamps: list[str] = []
        while cur <= end:
            stamps.append(cur.strftime("%Y-%m-%dT%H:%M:%SZ"))
            cur += timedelta(minutes=15)
        # Compact reconstruction of the observed 199-row series through
        # 17:15:25Z: the 17:45:25Z slot was skipped and 17:30:28Z->17:59:53Z is
        # the observed 1765s unwaived gap; every KNOWN_STALL_GAPS pair stays
        # consecutive so the exact-pair waiver matcher sees the observed pair.
        stamps = [
            stamp
            for stamp in stamps
            if stamp not in ("2026-12-26T17:45:25Z", "2026-12-26T18:00:25Z")
        ]
        stamps = [
            "2026-12-26T17:30:28Z" if stamp == "2026-12-26T17:30:25Z" else stamp
            for stamp in stamps
        ]
        stamps.append("2026-12-26T17:59:53Z")
        for start, stop in track4_onweek.KNOWN_STALL_GAPS["metrics_v2"]:
            # Waiver pairs observed after this reconstruction (the 2026-12-29
            # deploy-skew gap) belong to later tests, not this 2026-12-27
            # cadence series.
            if start > "2026-12-27T17:15:25Z":
                continue
            stamps = [stamp for stamp in stamps if not start < stamp < stop]
            stamps += [start, stop]
        return [{"ts": stamp} for stamp in sorted(set(stamps))]

    def _projected_rows(self, now: datetime) -> list[dict]:
        rows = self._snapshot()
        cur = self.SNAPSHOT_LAST
        while True:
            cur += timedelta(minutes=15)
            if cur > now:
                break
            rows.append({"ts": cur.strftime("%Y-%m-%dT%H:%M:%SZ")})
        return rows

    def _projected_coverage(self, now: datetime) -> dict:
        return track4_onweek._canary_coverage(
            "metrics_v2", self._projected_rows(now), self.START, now
        )

    def test_waiver_accounting_has_sixteen_exact_pairs(self) -> None:
        self.assertEqual(len(track4_onweek.KNOWN_STALL_GAPS["metrics_v2"]), 11)
        self.assertEqual(len(track4_onweek.KNOWN_STALL_GAPS["panel_static_v2"]), 5)
        self.assertEqual(
            sum(len(gaps) for gaps in track4_onweek.KNOWN_STALL_GAPS.values()), 16
        )
        self.assertIn(
            ("2026-12-29T14:45:23Z", "2026-12-29T15:15:24Z"),
            track4_onweek.KNOWN_STALL_GAPS["metrics_v2"],
        )
        self.assertIn(
            ("2026-12-29T21:30:26Z", "2026-12-29T22:00:26Z"),
            track4_onweek.KNOWN_STALL_GAPS["metrics_v2"],
        )
        self.assertIn(
            ("2026-12-29T21:31:25Z", "2026-12-29T22:01:26Z"),
            track4_onweek.KNOWN_STALL_GAPS["panel_static_v2"],
        )

    def test_2026_12_29_deploy_skew_gap_is_waived_and_gap_ok(self) -> None:
        now = datetime(2026, 12, 29, 16, 9, 25, tzinfo=timezone.utc)
        rows = [
            row
            for row in self._projected_rows(now)
            if row["ts"]
            not in {
                "2026-12-29T14:45:25Z",
                "2026-12-29T15:00:25Z",
                "2026-12-29T15:15:25Z",
            }
        ]
        rows += [
            {"ts": "2026-12-29T14:45:23Z"},
            {"ts": "2026-12-29T15:15:24Z"},
        ]
        rows.sort(key=lambda row: row["ts"])
        coverage = track4_onweek._canary_coverage(
            "metrics_v2", rows, self.START, now
        )
        self.assertTrue(coverage["gap_ok"])
        self.assertEqual(coverage["max_unwaived_gap_seconds"], 1765)
        self.assertEqual(len(coverage["waived_gaps"]), 10)
        self.assertIn(
            {
                "start": "2026-12-29T14:45:23Z",
                "end": "2026-12-29T15:15:24Z",
                "seconds": 1801,
            },
            coverage["waived_gaps"],
        )
        # Literal canary: a one-second shift is still an unwaived >30m gap.
        shifted = track4_onweek._canary_coverage(
            "metrics_v2",
            [
                {"ts": "2026-12-29T14:45:23Z"},
                {"ts": "2026-12-29T15:15:25Z"},
            ],
            self.START,
            now,
        )
        self.assertFalse(shifted["gap_ok"])
        self.assertEqual(shifted["waived_gaps"], [])
        self.assertEqual(shifted["max_unwaived_gap_seconds"], 1802)

    def test_17_45_gate_rerun_keeps_only_coverage_low(self) -> None:
        now = datetime(2026, 12, 27, 17, 45, 30, tzinfo=timezone.utc)
        coverage = self._projected_coverage(now)
        self.assertFalse(coverage["rows_ok"])
        self.assertTrue(coverage["gap_ok"])
        self.assertEqual(coverage["rows"], 201)
        self.assertEqual(coverage["min_rows"], 206)
        self.assertEqual(coverage["max_unwaived_gap_seconds"], 1765)
        self.assertLessEqual(
            coverage["max_unwaived_gap_seconds"], coverage["max_gap_limit_seconds"]
        )
        self.assertEqual(
            [item["seconds"] for item in coverage["waived_gaps"]],
            [1853, 2741, 2010, 2165, 2553, 5075, 3114, 2186, 2705],
        )
        self.assertTrue(coverage["first_ok"])
        self.assertTrue(coverage["last_ok"])
        self.assertFalse(coverage["ok"])

    def test_first_rows_ok_and_scaled_threshold_sawtooth(self) -> None:
        before = self._projected_coverage(
            datetime(2026, 12, 30, 15, 45, 20, tzinfo=timezone.utc)
        )
        self.assertEqual((before["rows"], before["min_rows"]), (480, 481))
        self.assertFalse(before["rows_ok"])
        first = self._projected_coverage(
            datetime(2026, 12, 30, 15, 45, 25, tzinfo=timezone.utc)
        )
        self.assertEqual((first["rows"], first["min_rows"]), (481, 481))
        self.assertTrue(first["rows_ok"])
        # The 98% threshold is scaled while the window is partial, so rows_ok
        # only holds just after each 15m row lands until 2026-12-31T04:30:25Z.
        between = self._projected_coverage(
            datetime(2026, 12, 30, 15, 50, tzinfo=timezone.utc)
        )
        self.assertEqual((between["rows"], between["min_rows"]), (481, 482))
        self.assertFalse(between["rows_ok"])
        steady = self._projected_coverage(
            datetime(2026, 12, 31, 4, 30, 25, tzinfo=timezone.utc)
        )
        self.assertEqual((steady["rows"], steady["min_rows"]), (532, 532))
        self.assertTrue(steady["rows_ok"])

    def test_2027_gate_has_two_row_margin(self) -> None:
        gate = datetime(2027, 1, 1, 13, 4, 5, tzinfo=timezone.utc)
        coverage = self._projected_coverage(gate)
        self.assertTrue(coverage["ok"])
        self.assertTrue(coverage["rows_ok"])
        self.assertTrue(coverage["gap_ok"])
        self.assertEqual(coverage["rows"], 662)
        self.assertEqual(coverage["min_rows"], 660)
        self.assertEqual(coverage["min_rows_full_week"], 660)
        self.assertEqual(coverage["rows"] - coverage["min_rows"], 2)
        self.assertEqual(coverage["projected_rows_at_window_end"], 662.0)
        self.assertEqual(coverage["rows_slack"], 2.0)
        self.assertEqual(len(coverage["waived_gaps"]), 9)
        # Losing two more slots still passes; a third fails the gate.
        rows = self._projected_rows(gate)
        two_short = track4_onweek._canary_coverage(
            "metrics_v2", rows[:-2], self.START, gate
        )
        three_short = track4_onweek._canary_coverage(
            "metrics_v2", rows[:-3], self.START, gate
        )
        self.assertEqual((two_short["rows"], two_short["min_rows"]), (660, 660))
        self.assertTrue(two_short["rows_ok"])
        self.assertEqual(two_short["projected_rows_at_window_end"], 660.0)
        self.assertEqual(two_short["rows_slack"], 0.0)
        self.assertEqual((three_short["rows"], three_short["min_rows"]), (659, 660))
        self.assertFalse(three_short["rows_ok"])
        self.assertEqual(three_short["projected_rows_at_window_end"], 659.0)
        self.assertEqual(three_short["rows_slack"], -1.0)

    def test_projection_is_informational_and_tracks_remaining_slots(self) -> None:
        start = self.START
        # One day elapsed = 96 of 672 slots; 95 rows means one missed slot.
        now = datetime(2026, 12, 26, 13, 4, 5, tzinfo=timezone.utc)
        rows = [
            {
                "ts": (start + timedelta(minutes=15 * (index + 1))).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                )
            }
            for index in range(95)
        ]
        coverage = track4_onweek._canary_coverage("metrics_v2", rows, start, now)
        self.assertEqual(coverage["rows"], 95)
        self.assertEqual(coverage["min_rows"], 94)
        self.assertTrue(coverage["rows_ok"])
        self.assertTrue(coverage["ok"])
        self.assertEqual(coverage["projected_rows_at_window_end"], 671.0)
        self.assertEqual(coverage["rows_slack"], 11.0)
        # 15m later with no new row, one more slot is counted as missed.
        later = now + timedelta(minutes=15)
        later_coverage = track4_onweek._canary_coverage(
            "metrics_v2", rows, start, later
        )
        self.assertEqual(later_coverage["projected_rows_at_window_end"], 670.0)
        self.assertEqual(later_coverage["rows_slack"], 10.0)
        # Past the fixed window end the projection clamps to the observed rows.
        after = datetime(2027, 1, 1, 14, 4, 5, tzinfo=timezone.utc)
        gate_rows = [
            {
                "ts": (start + timedelta(minutes=15 * (index + 1))).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                )
            }
            for index in range(660)
        ]
        after_coverage = track4_onweek._canary_coverage(
            "metrics_v2", gate_rows, start, after
        )
        self.assertTrue(after_coverage["rows_ok"])
        self.assertEqual(after_coverage["projected_rows_at_window_end"], 660.0)
        self.assertEqual(after_coverage["rows_slack"], 0.0)


class CanaryCoverageDuplicateTimestampTests(unittest.TestCase):
    """Coverage counts distinct slot timestamps; duplicate stamps fail closed."""

    STAGE_WINDOWS = {
        "metrics_v2": (
            datetime(2026, 12, 25, 13, 4, 5, tzinfo=timezone.utc),
            datetime(2027, 1, 1, 13, 4, 5, tzinfo=timezone.utc),
        ),
        "panel_static_v2": (
            datetime(2026, 12, 25, 13, 4, 3, tzinfo=timezone.utc),
            datetime(2027, 1, 1, 13, 4, 3, tzinfo=timezone.utc),
        ),
    }
    NOW = datetime(2027, 1, 1, 13, 15, tzinfo=timezone.utc)

    @staticmethod
    def _slots(start: datetime, *, count: int = 672, step_minutes: int = 15) -> list[dict]:
        first = start + timedelta(minutes=15)
        return [
            {
                "ts": (
                    first + timedelta(minutes=step_minutes * index)
                ).strftime("%Y-%m-%dT%H:%M:%SZ")
            }
            for index in range(count)
        ]

    def test_336_distinct_30m_slots_each_duplicated_fail_closed(self) -> None:
        for stage, (start, _end) in self.STAGE_WINDOWS.items():
            slots = self._slots(start, count=336, step_minutes=30)
            rows = slots + list(slots)
            coverage = track4_onweek._canary_coverage(stage, rows, start, self.NOW)
            self.assertEqual((coverage["rows"], coverage["rows_raw"]), (336, 672))
            self.assertEqual(coverage["duplicate_ts"], 336)
            self.assertEqual(coverage["duplicate_rows"], 336)
            self.assertEqual(len(coverage["duplicate_ts_list"]), 336)
            self.assertFalse(coverage["duplicate_ok"])
            self.assertFalse(coverage["rows_ok"])
            self.assertTrue(coverage["gap_ok"])
            self.assertTrue(coverage["first_ok"])
            self.assertTrue(coverage["last_ok"])
            self.assertFalse(coverage["ok"])

    def test_duplicated_row_masking_missed_slot_at_660_gate_fails_closed(self) -> None:
        start, _end = self.STAGE_WINDOWS["metrics_v2"]
        full = self._slots(start)
        self.assertEqual(len(full), 672)
        drop_indices = {
            50,
            100,
            150,
            200,
            250,
            300,
            350,
            400,
            450,
            500,
            550,
            600,
            650,
        }
        distinct = [row for index, row in enumerate(full) if index not in drop_indices]
        self.assertEqual(len(distinct), 659)
        duplicated = distinct[len(distinct) // 2]
        rows = distinct + [duplicated]
        coverage = track4_onweek._canary_coverage("metrics_v2", rows, start, self.NOW)
        self.assertEqual((coverage["rows"], coverage["rows_raw"]), (659, 660))
        self.assertEqual(coverage["duplicate_ts"], 1)
        self.assertEqual(coverage["duplicate_rows"], 1)
        self.assertEqual(coverage["duplicate_ts_list"], [duplicated["ts"]])
        self.assertFalse(coverage["duplicate_ok"])
        self.assertFalse(coverage["rows_ok"])
        self.assertTrue(coverage["gap_ok"])
        self.assertTrue(coverage["first_ok"])
        self.assertTrue(coverage["last_ok"])
        self.assertFalse(coverage["ok"])

    def test_one_duplicate_masking_one_missing_full_week_slot_fails_closed(self) -> None:
        start, _end = self.STAGE_WINDOWS["metrics_v2"]
        full = self._slots(start)
        missing = full.pop(200)
        rows = full + [full[100]]
        self.assertNotIn(missing["ts"], [row["ts"] for row in rows])
        coverage = track4_onweek._canary_coverage("metrics_v2", rows, start, self.NOW)
        self.assertEqual((coverage["rows"], coverage["rows_raw"]), (671, 672))
        self.assertEqual(coverage["duplicate_ts"], 1)
        self.assertEqual(coverage["duplicate_rows"], 1)
        self.assertEqual(coverage["duplicate_ts_list"], [full[100]["ts"]])
        self.assertTrue(coverage["rows_ok"])
        self.assertTrue(coverage["gap_ok"])
        self.assertTrue(coverage["first_ok"])
        self.assertTrue(coverage["last_ok"])
        self.assertFalse(coverage["duplicate_ok"])
        self.assertFalse(coverage["ok"])

    def test_clean_672_distinct_slots_pass_for_both_stages(self) -> None:
        for stage, (start, _end) in self.STAGE_WINDOWS.items():
            rows = self._slots(start)
            self.assertEqual(len(rows), 672)
            coverage = track4_onweek._canary_coverage(stage, rows, start, self.NOW)
            self.assertEqual((coverage["rows"], coverage["rows_raw"]), (672, 672))
            self.assertEqual(coverage["duplicate_ts"], 0)
            self.assertEqual(coverage["duplicate_rows"], 0)
            self.assertEqual(coverage["duplicate_ts_list"], [])
            self.assertTrue(coverage["duplicate_ok"])
            self.assertTrue(coverage["rows_ok"])
            self.assertTrue(coverage["gap_ok"])
            self.assertTrue(coverage["first_ok"])
            self.assertTrue(coverage["last_ok"])
            self.assertTrue(coverage["ok"])

    def test_duplicate_timestamps_outside_coverage_window_do_not_count(self) -> None:
        start, _end = self.STAGE_WINDOWS["metrics_v2"]
        clean = self._slots(start)
        pre = "2026-12-25T13:04:04Z"
        after = "2027-01-01T13:10:05Z"
        rows = (
            [{"ts": pre}, {"ts": pre}]
            + clean
            + [{"ts": after}, {"ts": after}]
        )
        coverage = track4_onweek._canary_coverage("metrics_v2", rows, start, self.NOW)
        self.assertEqual((coverage["rows"], coverage["rows_raw"]), (672, 672))
        self.assertEqual(coverage["duplicate_ts"], 0)
        self.assertEqual(coverage["duplicate_rows"], 0)
        self.assertEqual(coverage["duplicate_ts_list"], [])
        self.assertTrue(coverage["duplicate_ok"])
        self.assertTrue(coverage["ok"])


class AuditParserFailClosedTests(unittest.TestCase):
    def test_audit_refresh_negated_or_prospective_markers_return_empty(self) -> None:
        markers = (
            "This audit has not been refreshed 2027-01-15.",
            "Next refresh planned: will be refreshed on 2027-01-02.",
            "Refreshed marker: pending, refreshed 2027-01-02 expected.",
            "This audit was never refreshed 2027-01-15.",
            "The audit is awaiting refreshed 2027-01-02.",
            "The audit is yet to be refreshed 2027-01-02.",
            "No refresh date 2027-01-02 recorded.",
            "Refreshed 2027-01-02 not yet verified.",
            "Refresh date 2027-01-15 is prospective.",
            "Refresh date 2027-01-15 may be updated later.",
            "Refresh date 2027-01-15 would be valid if the audit passes.",
            "Refresh date 2027-01-15 should be refreshed.",
            "Refresh date 2027-01-15 is conditional on review.",
            "Refresh date 2027-01-15 unless re-audited.",
            "Refresh date 2027-01-02?",
            "Refreshed 2027-01-01 possibly",
            "Refreshed 2027-01-02 probably",
            "Refreshed 2027-01-02 likely",
            "Updated 2027-01-02 soon",
            "Refresh date 2027-01-02 only after gate",
            "Refreshed 2027-01-02 maybe",
            "Refresh date 2027-01-02 upcoming",
            "Refreshed 2027-01-02 scheduled for review",
            "Refresh date 2027-01-02 due after audit",
            "Refreshed 2027-01-02 can be confirmed later",
            "Refreshed 2027-01-02? pending review",
            "Refresh date 2027-01-02 (on track)",
            "Refreshed 2027-01-02 targeting",
            "Is the refresh date 2027-01-02",
            "Refreshed 2026-12-31 subject to review.",
            "Refreshed 2026-12-31 provisionally.",
            "Refreshed 2026-12-31 (provisional).",
            "Refreshed 2026-12-31 - draft.",
            "Refreshed 2026-12-31 - preliminary.",
            "Refreshed 2026-12-31, interim only.",
            "Refreshed 2026-12-31 unofficial.",
            "Refreshed 2026-12-31; unconfirmed.",
            "Refreshed 2026-12-31 for now.",
            "Refreshed 2026-12-31 so far.",
            "Refreshed 2026-12-31 (estimated).",
            "Refreshed 2026-12-31 approx.",
            "Refreshed 2026-12-31 - TBD.",
            "Refreshed 2026-12-31 - dated placeholder.",
            "Refreshed 2026-12-31; refresh date subject to change.",
            "Refreshed 2026-12-31, unverified.",
            "Refreshed 2026-12-31, unvetted.",
            "Refreshed 2026-12-31, provisional snapshot.",
            "Refreshed 2026-12-31; caveat: draft.",
            "Draft refreshed 2026-12-31.",
        )
        for text in markers:
            with self.subTest(text=text):
                self.assertEqual(track4_onweek._latest_audit_refresh_date(text), "")

    def test_audit_refresh_positive_markers_return_latest_date(self) -> None:
        cases = (
            ("Refreshed: 2027-01-01T13:20:00Z", "2027-01-01T13:20:00Z"),
            ("Updated 2027-01-01", "2027-01-01"),
            ("Refresh date 2027-01-01", "2027-01-01"),
            (
                "This audit has not been refreshed 2027-01-15.\n"
                "Refreshed 2027-01-01T13:04:05Z\n",
                "2027-01-01T13:04:05Z",
            ),
            (
                "Is the audit refreshed 2027-01-15?\n"
                "Refreshed 2027-01-01T13:04:05Z\n",
                "2027-01-01T13:04:05Z",
            ),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(
                    track4_onweek._latest_audit_refresh_date(text), expected
                )

    def test_week_on_denied_after_met_is_false(self) -> None:
        for text in (
            "Week-on condition met = false for AGENTS_GUARD_ENGINE_V2.",
            "week-on condition satisfied: met? no",
            "week-on condition met: false",
            "week-on condition met = no",
            "week-on condition met is false",
            "week-on condition met not yet",
            "week-on condition not met",
            "Not week-on met yet.",
            "It is not week-on met.",
            "No flag failed; week-on condition met.",
            "Week-on condition never met.",
            "Without the audit passing, week-on condition met.",
            "Week-on condition unmet.",
            "Week-on condition yet-to-be met.",
            "week-on condition may be met",
            "week-on condition would be met",
            "week-on condition could be met",
            "week-on condition might be met",
            "week-on condition should be met",
            "week-on condition met only if the audit passes",
            "week-on condition met if the audit passes",
            "week-on met (pending review).",
            "week-on condition is met pending final audit",
            "week-on condition met awaiting review",
            "whether the week-on condition is met is unknown.",
            "week-on condition future met",
            "week-on condition is conditionally met",
            "is the week-on condition met?",
            "will the week-on condition be met",
            "week-on condition met?",
            "The week-on condition is met once the gate closes.",
            "week on: met (subject to review)",
            "The week-on gate is met in spirit.",
            "The week on condition is met on 2027-01-02",
            "The week-on condition is met after the gate closes.",
            "The week-on condition is met until the audit passes.",
            "week-on met, but the office will decide",
            "The week-on condition is met beyond doubt?",
            "week on condition met partially",
            "week-on has been met: 5/7 days",
            "We think the week on requirement is met.",
            "We expect the week-on condition is met.",
            "We believe the week-on condition is met.",
            "The week-on is met by the panel; retirement still open",
        ):
            with self.subTest(text=text):
                self.assertFalse(track4_onweek._week_on_met(text))

    def test_week_on_positive_shapes_are_true(self) -> None:
        for text in (
            "week-on condition met for every flag",
            "week `on` condition is met for every flag",
            "week-on condition met = true",
            "week-on condition met? yes",
            "week-on condition met: true",
            "week-on condition is met",
        ):
            with self.subTest(text=text):
                self.assertTrue(track4_onweek._week_on_met(text))

    def test_audit_unresolved_flag_rows_flags_deferred_or_prospective_wording(
        self,
    ) -> None:
        rows = (
            "AGENTS_METRICS_V2: may stay live",
            "AGENTS_METRICS_V2: could remain live",
            "AGENTS_METRICS_V2: might stay live",
            "AGENTS_METRICS_V2: would remain live",
            "AGENTS_METRICS_V2: will stay live",
            "AGENTS_METRICS_V2: awaiting a full week",
            "AGENTS_GUARD_ENGINE_V2: awaits a full week",
            "AGENTS_METRICS_V2: needs one more day",
            "AGENTS_METRICS_V2: need another day",
            "AGENTS_METRICS_V2: short by 2 days",
            "AGENTS_METRICS_V2: short of 672 rows",
            "AGENTS_METRICS_V2: below 493 rows",
            "AGENTS_METRICS_V2: failing coverage",
            "AGENTS_METRICS_V2: incomplete week",
            "AGENTS_METRICS_V2: partial week",
            "AGENTS_METRICS_V2: partially retired",
            "AGENTS_METRICS_V2: unknown status",
            "AGENTS_METRICS_V2: unclear status",
            "AGENTS_METRICS_V2: expected to resolve 2027-01-02",
            "AGENTS_METRICS_V2: planned for 2027-01-02",
            "AGENTS_METRICS_V2: prospective retirement",
            "AGENTS_METRICS_V2: deferred",
            "AGENTS_METRICS_V2: no full week on",
            "AGENTS_METRICS_V2: still live",
            "AGENTS_METRICS_V2: remains here",
        )
        for row in rows:
            with self.subTest(row=row):
                self.assertEqual(
                    track4_onweek._audit_unresolved_flag_rows(row), [row]
                )

    def test_audit_unresolved_flag_rows_keeps_resolved_rows(self) -> None:
        rows = (
            "AGENTS_METRICS_V2: retired; week green 99/99",
            "| 5 metrics | AGENTS_METRICS_V2 | deferred reason resolved; "
            "full week on verified |",
            "| 2 guard | AGENTS_GUARD_ENGINE_V2 | deferred reason resolved; "
            "full week on verified |",
            "AGENTS_GUARD_ENGINE_V2: retired; week green; 0 errors",
            "AGENTS_PANEL_STATIC_V2: retired; full week green; coverage met",
            "no full week on yet",
        )
        for row in rows:
            with self.subTest(row=row):
                self.assertEqual(track4_onweek._audit_unresolved_flag_rows(row), [])

    def test_verdict_word_fails_closed_on_trailing_uncertain_wording(self) -> None:
        for text in (
            "go pending confirmation",
            "go unless the audit fails",
            "go, not yet confirmed",
            "go; if week-on met",
            "go - awaiting reviewer parity",
            "green pending",
            "ok only if no drift",
            "pass, tentative",
            "completed pending review",
            "go?",
            "go; subject to review",
            "go (provisional)",
            "go (preliminary)",
            "go (draft)",
            "go (interim)",
            "go (unofficial)",
            "go so far",
            "go for now",
            "go though disputed",
            "go, with caveats",
            "go in spirit",
            "go partially",
            "go once reviewed",
            "go when audited",
            "go on 2027-01-02",
            "go after audit",
        ):
            with self.subTest(text=text):
                self.assertIsNone(track4_onweek._verdict_word({}, text))
        for fields, text in (
            ({"status": "pending"}, "status=pending"),
            ({"verdict": "go pending confirmation"}, "status=pending"),
            ({"result": "green? "}, "status=pending"),
            ({"decision": "tentative"}, "status=pending"),
            ({"verdict": "go"}, "verdict=go; subject to review"),
            ({"status": "green"}, "status=green (provisional)"),
            ({"status": "green"}, "status=green; so far"),
        ):
            with self.subTest(fields=fields, text=text):
                self.assertIsNone(track4_onweek._verdict_word(fields, text))

    def test_verdict_word_fails_closed_on_conflicting_fields(self) -> None:
        cases = (
            ({"status": "green", "verdict": "red"}, "status=green; verdict=red"),
            ({"verdict": "green", "result": "red"}, "verdict=green; result=red"),
            (
                {"status": "passed", "verdict": "failed"},
                "status=passed; verdict=failed",
            ),
            ({"verdict": "ok", "result": "fail"}, "verdict=ok; result=fail"),
            (
                {"verdict": "green", "status": "red", "gate": "G5"},
                "verdict=green; status=red; gate=G5",
            ),
            (
                {"status": "no_go", "decision": "go"},
                "status=no_go; decision=go",
            ),
            (
                {"status": "green", "verdict": "pending"},
                "status=green; verdict=pending",
            ),
        )
        for fields, text in cases:
            with self.subTest(fields=fields, text=text):
                self.assertIsNone(track4_onweek._verdict_word(fields, text))

    def test_verdict_word_positive_shapes_parse(self) -> None:
        cases = (
            ({}, "green", "go"),
            ({}, "go", "go"),
            ({}, "red", "no_go"),
            ({}, "fail", "no_go"),
            ({}, "go; date=2027-01-01; owner=ops", "go"),
            ({"status": "green"}, "status=green; date=2027-01-01", "go"),
            ({"verdict": "pass"}, "verdict=pass; owner=reviewer", "go"),
            ({"status": "red"}, "status=red", "no_go"),
            ({"verdict": "failed"}, "verdict=failed", "no_go"),
            ({"status": "green", "verdict": "pass"}, "status=green; verdict=pass", "go"),
            (
                {"verdict": "green", "gate": "G4", "owner": "reviewer"},
                "verdict=green; gate=G4; owner=reviewer; date=2027-01-01",
                "go",
            ),
            (
                {"verdict": "green", "gate": "G5", "owner": "ops"},
                "verdict=green; gate=G5; owner=ops; date=2027-01-01; "
                "audit=docs/rewrite-retirement-audit.md",
                "go",
            ),
            ({"status": "red", "verdict": "failed"}, "status=red; verdict=failed", "no_go"),
        )
        for fields, text, expected in cases:
            with self.subTest(fields=fields, text=text):
                self.assertEqual(
                    track4_onweek._verdict_word(fields, text), expected
                )

    def test_report_file_non_committal_verdict_fails_closed(self) -> None:
        cases = (
            {"gate": "G5", "ok": True, "verdict": "pending", "date": "2027-01-01"},
            {"gate": "G5", "green": True, "status": "pending", "date": "2027-01-01"},
            {
                "gate": "G4",
                "ok": True,
                "verdict": "go pending confirmation",
                "date": "2027-01-01",
            },
            {
                "gate": "G5",
                "ok": True,
                "verdict": "go; subject to review",
                "date": "2027-01-01",
            },
            {
                "gate": "G5",
                "green": True,
                "verdict": "go (provisional)",
                "date": "2027-01-01",
            },
            {
                "gate": "G5",
                "ok": True,
                "status": "green",
                "verdict": "failed",
                "date": "2027-01-01",
            },
            {
                "gate": "G4",
                "verdict": "ok",
                "result": "fail",
                "date": "2027-01-01",
            },
        )
        with tempfile.TemporaryDirectory() as tmp:
            for index, data in enumerate(cases):
                with self.subTest(data=data):
                    path = Path(tmp) / f"report{index}.json"
                    path.write_text(json.dumps(data), encoding="utf-8")
                    verdict, _date, _source, _gate = (
                        track4_onweek._report_file_record(path)
                    )
                    self.assertIsNone(verdict)
            positive = Path(tmp) / "positive.json"
            positive.write_text(
                json.dumps(
                    {
                        "gate": "G5",
                        "status": "green",
                        "verdict": "pass",
                        "date": "2027-01-01",
                    }
                ),
                encoding="utf-8",
            )
            self.assertEqual(
                track4_onweek._report_file_record(positive)[0], "go"
            )
            bare = Path(tmp) / "bare.json"
            bare.write_text(
                json.dumps({"ok": True, "date": "2027-01-01"}), encoding="utf-8"
            )
            self.assertEqual(track4_onweek._report_file_record(bare)[0], "go")

    def test_report_file_conflicting_verdict_signals_fail_closed(self) -> None:
        cases = (
            {"gate": "G4", "green": True, "ok": False, "date": "2027-01-01"},
            {"gate": "G4", "green": False, "ok": True, "date": "2027-01-01"},
            {"gate": "G4", "status": "green", "ok": False, "date": "2027-01-01"},
            {"gate": "G4", "status": "green", "green": False, "date": "2027-01-01"},
            {"gate": "G4", "verdict": "green", "ok": False, "date": "2027-01-01"},
            {"gate": "G4", "status": "red", "green": True, "date": "2027-01-01"},
        )
        with tempfile.TemporaryDirectory() as tmp:
            for index, data in enumerate(cases):
                with self.subTest(data=data):
                    path = Path(tmp) / f"conflict{index}.json"
                    path.write_text(json.dumps(data), encoding="utf-8")
                    self.assertIsNone(
                        track4_onweek._report_file_record(path)[0]
                    )
            for data, expected in (
                (
                    {
                        "gate": "G5",
                        "status": "green",
                        "verdict": "pass",
                        "date": "2027-01-01",
                    },
                    "go",
                ),
                ({"ok": True, "date": "2027-01-01"}, "go"),
                ({"green": True, "date": "2027-01-01"}, "go"),
                (
                    {
                        "gate": "G4",
                        "verdict": "green",
                        "ok": True,
                        "date": "2027-01-01",
                    },
                    "go",
                ),
                ({"ok": False, "date": "2027-01-01"}, "no_go"),
                ({"green": False, "date": "2027-01-01"}, "no_go"),
                ({"status": "red", "date": "2027-01-01"}, "no_go"),
                ({"green": "true", "date": "2027-01-01"}, None),
            ):
                with self.subTest(data=data):
                    path = Path(tmp) / "positive.json"
                    path.write_text(json.dumps(data), encoding="utf-8")
                    self.assertEqual(
                        track4_onweek._report_file_record(path)[0], expected
                    )

    def test_report_file_duplicate_keys_conflict_fail_closed(self) -> None:
        cases = (
            '{"verdict": "red", "verdict": "green", "gate": "G4", "date": "2027-01-02"}',
            '{"gate": "G5", "gate": "G4", "verdict": "green", "date": "2027-01-02"}',
            '{"green": false, "green": true, "date": "2027-01-02"}',
            '{"verdict": "green", "date": "2026-12-01", "date": "2027-01-02"}',
            '{"ok": false, "ok": true, "date": "2027-01-01"}',
        )
        with tempfile.TemporaryDirectory() as tmp:
            for index, text in enumerate(cases):
                with self.subTest(text=text):
                    path = Path(tmp) / f"duplicate{index}.json"
                    path.write_text(text, encoding="utf-8")
                    self.assertIsNone(
                        track4_onweek._report_file_record(path)[0]
                    )
            identical = Path(tmp) / "identical.json"
            identical.write_text(
                '{"verdict": "green", "verdict": "green", "gate": "G4", '
                '"gate": "G4", "green": true, "green": true, '
                '"date": "2027-01-01", "date": "2027-01-01"}',
                encoding="utf-8",
            )
            self.assertEqual(
                track4_onweek._report_file_record(identical),
                ("go", "2027-01-01", "date", "G4"),
            )
            nested = Path(tmp) / "nested.json"
            nested.write_text(
                '{"verdict": "green", "meta": {"x": 1, "x": 2}, '
                '"date": "2027-01-01"}',
                encoding="utf-8",
            )
            self.assertEqual(
                track4_onweek._report_file_record(nested)[0], "go"
            )


class Track4RunbookLiftVerdictTests(Track4OnWeekFixture):
    G4_KEY = "rewrite.g4.parity-verdict-2027-01-01"
    G5_KEY = "rewrite.g5.retirement-reaudit-2027-01-01"
    G4_GREEN_VALUE = (
        "verdict=green; gate=G4; owner=reviewer; date=2027-01-01; "
        "report=msg_17987299905951562ac"
    )
    G4_RED_VALUE = (
        "verdict=red; gate=G4; owner=reviewer; date=2027-01-01; "
        "finding=parity mismatch in 3 rows"
    )
    G5_GREEN_VALUE = (
        "verdict=green; gate=G5; owner=ops; date=2027-01-01; "
        "audit=docs/rewrite-retirement-audit.md"
    )
    G5_JSON_LINE = (
        '{"verdict": "green", "gate": "G5", "owner": "ops", '
        '"date": "2027-01-01"}'
    )

    def _write_facts_lines(self, *lines: str) -> None:
        path = self.home / "shared" / "memory" / "facts.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "\n".join(["# Shared facts", "", *lines]) + "\n", encoding="utf-8"
        )

    def _write_g5_json(
        self, text: str | None = None, *, mtime: str = "2026-12-30T12:00:00Z"
    ) -> Path:
        path = self.home / "runtime" / "usage" / "track4_lift" / "g5.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text((text or self.G5_JSON_LINE) + "\n", encoding="utf-8")
        stamp = datetime.fromisoformat(mtime.replace("Z", "+00:00")).timestamp()
        os.utime(path, (stamp, stamp))
        return path

    def _gate_lift(self) -> dict:
        return track4_onweek.verify(
            self.home,
            now=datetime(2027, 1, 1, 13, 30, 0, tzinfo=timezone.utc),
        )["lift_gates"]

    def test_runbook_g4_green_fact_marks_g4_go(self) -> None:
        self._write_facts_lines(
            f"- [2027-01-01] {self.G4_KEY} — {self.G4_GREEN_VALUE} (from main)"
        )
        gates = self._gate_lift()
        self.assertEqual(gates["gates"]["G4"]["status"], "go")
        self.assertEqual(
            gates["gates"]["G4"]["evidence"],
            f"shared/memory/facts.md:{self.G4_KEY}",
        )
        self.assertNotIn("G4:no_go:parity_verdict_red", gates["blocking"])

    def test_runbook_g4_red_fact_marks_g4_no_go(self) -> None:
        self._write_facts_lines(
            f"- [2027-01-01] {self.G4_KEY} — {self.G4_RED_VALUE} (from main)"
        )
        gates = self._gate_lift()
        self.assertEqual(gates["gates"]["G4"]["status"], "no_go")
        self.assertIn("G4:no_go:parity_verdict_red", gates["blocking"])
        self.assertEqual(
            gates["gates"]["G4"]["evidence"],
            f"shared/memory/facts.md:{self.G4_KEY}",
        )

    def test_runbook_g5_green_fact_marks_g5_go(self) -> None:
        self._write_facts_lines(
            f"- [2027-01-01] {self.G5_KEY} — {self.G5_GREEN_VALUE} (from ops)"
        )
        gates = self._gate_lift()
        self.assertEqual(gates["gates"]["G5"]["status"], "go")
        self.assertEqual(
            gates["gates"]["G5"]["evidence"],
            f"shared/memory/facts.md:{self.G5_KEY}",
        )

    def test_runbook_g5_json_printf_line_marks_g5_go(self) -> None:
        path = self._write_g5_json()
        self.assertEqual(
            path.read_text(encoding="utf-8").strip(), self.G5_JSON_LINE
        )
        gates = self._gate_lift()
        self.assertEqual(gates["gates"]["G5"]["status"], "go")
        self.assertEqual(
            gates["gates"]["G5"]["evidence"],
            "runtime/usage/track4_lift/g5.json",
        )

    def test_runbook_no_record_keeps_g4_and_g5_manual(self) -> None:
        gates = self._gate_lift()
        self.assertEqual(gates["gates"]["G4"]["status"], "manual")
        self.assertEqual(gates["gates"]["G5"]["status"], "manual")
        self.assertTrue(
            any(item.startswith("G4:manual:") for item in gates["blocking"])
        )
        self.assertTrue(
            any(item.startswith("G5:manual:") for item in gates["blocking"])
        )
        self.assertNotIn("G4:no_go:parity_verdict_red", gates["blocking"])
        self.assertNotIn("G5:no_go:reaudit_verdict_red", gates["blocking"])

    def test_runbook_fact_line_date_takes_precedence_over_value_date(
        self,
    ) -> None:
        self._write_facts_lines(
            f"- [2026-12-31] {self.G4_KEY} — {self.G4_GREEN_VALUE} (from main)",
            "- [2027-01-01] rewrite.g5.retirement-reaudit-2027-01-01 — "
            "verdict=green; gate=G5; owner=ops; date=2026-12-31; "
            "audit=docs/rewrite-retirement-audit.md (from ops)",
        )
        gates = self._gate_lift()
        self.assertEqual(gates["gates"]["G4"]["status"], "manual")
        self.assertIn("G4:manual:stale_record", gates["blocking"])
        self.assertEqual(gates["gates"]["G5"]["status"], "go")

    def test_runbook_g5_json_date_field_beats_fresh_mtime(self) -> None:
        self._write_g5_json(
            '{"verdict": "green", "gate": "G5", "owner": "ops", '
            '"date": "2026-12-31"}',
            mtime="2027-01-01T13:05:00Z",
        )
        gates = self._gate_lift()
        self.assertEqual(gates["gates"]["G5"]["status"], "manual")
        self.assertIn("G5:manual:stale_record", gates["blocking"])
        self.assertIn("date=2026-12-31", gates["gates"]["G5"]["evidence"])

    def test_runbook_memory_write_commands_are_accepted_at_gate_check(
        self,
    ) -> None:
        write_now = datetime(2027, 1, 1, 13, 10, 0, tzinfo=timezone.utc)
        out = io.StringIO()
        with (
            mock.patch.object(db, "utcnow", return_value=write_now),
            contextlib.redirect_stdout(out),
        ):
            rc_g4 = cli.main(
                [
                    "--home",
                    str(self.home),
                    "memory",
                    "write",
                    "--agent",
                    "main",
                    "--scope",
                    "shared",
                    "--key",
                    self.G4_KEY,
                    "--value",
                    self.G4_GREEN_VALUE,
                ]
            )
            rc_g5 = cli.main(
                [
                    "--home",
                    str(self.home),
                    "memory",
                    "write",
                    "--agent",
                    "ops",
                    "--scope",
                    "shared",
                    "--key",
                    self.G5_KEY,
                    "--value",
                    self.G5_GREEN_VALUE,
                ]
            )
        self.assertEqual((rc_g4, rc_g5), (0, 0))
        lines = (
            (self.home / "shared" / "memory" / "facts.md")
            .read_text(encoding="utf-8")
            .splitlines()
        )
        self.assertIn(
            f"- [2027-01-01] {self.G4_KEY} — "
            f"{self.G4_GREEN_VALUE} (from cli)",
            lines,
        )
        self.assertIn(
            f"- [2027-01-01] {self.G5_KEY} — "
            f"{self.G5_GREEN_VALUE} (from cli)",
            lines,
        )
        conn = db.connect(self.home / "runtime" / "db" / "agents.sqlite")
        try:
            rows = {
                row["key"]: row["expires_at"]
                for row in conn.execute(
                    "SELECT key, expires_at FROM memories WHERE scope = 'shared'"
                )
            }
        finally:
            conn.close()
        for key in (self.G4_KEY, self.G5_KEY):
            self.assertIn(key, rows)
            self.assertIsNotNone(rows[key])
            expiry = datetime.strptime(rows[key], "%Y-%m-%d").replace(
                tzinfo=timezone.utc
            ).date()
            self.assertGreater(expiry, write_now.date())
        gates = self._gate_lift()
        self.assertEqual(gates["gates"]["G4"]["status"], "go")
        self.assertEqual(gates["gates"]["G5"]["status"], "go")


class Track4LiftSequenceRehearsalTests(Track4OnWeekFixture):
    NOW_ISO = "2027-01-01T13:25:00Z"
    NOW = datetime(2027, 1, 1, 13, 25, tzinfo=timezone.utc)
    # Paste-ready G4/G5 fact values pinned in #1932.
    G4_KEY = Track4RunbookLiftVerdictTests.G4_KEY
    G4_GREEN_VALUE = Track4RunbookLiftVerdictTests.G4_GREEN_VALUE
    G5_KEY = Track4RunbookLiftVerdictTests.G5_KEY
    G5_GREEN_VALUE = Track4RunbookLiftVerdictTests.G5_GREEN_VALUE

    def _run_cli(
        self, *argv: str, now: datetime | None = None
    ) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        env = {"AGENTS_ORG_CONFIG": "", "AGENTS_SCHEDULES_CONFIG": ""}
        with (
            mock.patch.dict(os.environ, env),
            mock.patch.object(db, "utcnow", return_value=now or self.NOW),
        ):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = cli.main(["--home", str(self.home), *argv])
        return rc, out.getvalue(), err.getvalue()

    def _prepare_lift_sequence_home(self) -> None:
        facts = self.home / "shared" / "memory" / "facts.md"
        facts.parent.mkdir(parents=True, exist_ok=True)
        facts.write_text(
            "# Shared facts\n\n"
            "- [2026-12-22] rewrite.freeze — active=true; "
            "decision=rewrite.option-c-scope-and-freeze-2026-12-22; "
            "since=2026-12-22; mode=rewrite-slices; resume=Track 4 (from cli)\n"
            "- [2026-12-28] rewrite.g6.deferral-2026-12-28 — "
            "status=deferred; deferred_scope=retirement PR removing the five flags; "
            "re-audit=2027-01-15T13:15Z; owner=main; recorded=2026-12-28 (from main)\n",
            encoding="utf-8",
        )
        # 0 ready rows so the post-lift guard matches the runbook floor warning.
        (self.home / "org").mkdir(parents=True, exist_ok=True)
        (self.home / "org" / "SELF-IMPROVEMENT.md").write_text(
            "# Self-improvement loop\n\n"
            "## Backlog\n\n"
            "| ID | Area | Item | Size | Status | Notes |\n"
            "|---|---|---|---|---|---|\n"
            "| SI-001 | tooling | Fixture row | S | pending | "
            "Cites docs/behaviour-contract.md section 6. |\n",
            encoding="utf-8",
        )
        schedules_path = self.config / "schedules.json"
        data = [
            item
            for item in json.loads(schedules_path.read_text(encoding="utf-8"))
            if isinstance(item, dict)
        ]
        for schedule in (
            REAUDIT_SCHEDULE,
            *LIFT_DAY_SCHEDULES,
            *CANARY_SHADOW_SCHEDULES,
            {
                "id": "sched_self_improvement",
                "agent": "main",
                "every": "15m",
                "enabled": True,
                "type": "task",
                "priority": "normal",
            },
        ):
            data.append(copy.deepcopy(schedule))
        schedules_path.write_text(json.dumps(data), encoding="utf-8")
        self._write_doc(pending=False)
        self._write_expansion_run()
        self._full_week()
        self._enter_post_closeout()
        self._append_supervisor(self.NOW_ISO)
        for key, value, agent in (
            (self.G4_KEY, self.G4_GREEN_VALUE, "main"),
            (self.G5_KEY, self.G5_GREEN_VALUE, "ops"),
        ):
            rc, out, err = self._run_cli(
                "memory",
                "write",
                "--agent",
                agent,
                "--scope",
                "shared",
                "--key",
                key,
                "--value",
                value,
            )
            self.assertEqual(rc, 0, err)
            self.assertIn(f"wrote shared memory: {key}", out)

    def test_runbook_gate_day_lift_commands_are_pinned_verbatim(self) -> None:
        runbook = (REPO_ROOT / "docs" / "rewrite-si-reenable-runbook.md").read_text(
            encoding="utf-8"
        )
        self.assertIn(RUNBOOK_GO_RECHECK_COMMAND, runbook)
        self.assertIn(RUNBOOK_LIFT_WRITE_COMMAND, runbook)
        self.assertIn(RUNBOOK_ROLLBACK_COMMAND, runbook)
        self.assertIn(
            "python3 - <<'PY'\n" + RUNBOOK_SCHEDULE_SNIPPET_PY + "\nPY", runbook
        )
        for command in RUNBOOK_POST_LIFT_COMMANDS:
            self.assertIn(command, runbook)
        for line in RUNBOOK_POST_LIFT_SCHEDULE_LINES:
            self.assertIn(line, runbook)
        for phrase in (
            "verdict=GO go=true blocking=[] G4=go G5=go",
            "lift_gates.verdict=LIFTED",
            "lift_gates.go=false",
            "lift_gates.lifted=true",
            "lift_gates.freeze_state=lifted",
            "freeze_state_mismatch",
        ):
            self.assertIn(phrase, runbook)

    def test_gate_day_lift_sequence_in_isolated_home(self) -> None:
        self._prepare_lift_sequence_home()

        # Sec 1: pre-lift GO re-check; feed the CLI JSON to the exact runbook
        # python -c extractor.
        rc, out, err = self._run_cli("track4", "onweek", "--json")
        self.assertEqual(rc, 0, err)
        go_report = json.loads(out)
        gates = go_report["lift_gates"]
        self.assertEqual(gates["verdict"], "GO")
        self.assertTrue(gates["go"])
        self.assertEqual(gates["blocking"], [])
        self.assertEqual(gates["gates"]["G4"]["status"], "go")
        self.assertEqual(gates["gates"]["G5"]["status"], "go")
        extractor = subprocess.run(
            [sys.executable, "-c", RUNBOOK_GO_RECHECK_PY],
            input=out,
            text=True,
            capture_output=True,
            check=True,
        )
        self.assertEqual(
            extractor.stdout.strip(),
            "verdict=GO go=true blocking=[] G4=go G5=go",
        )

        # Sec 2: freeze-lift memory write preserves decision/mode/resume.
        rc, out, err = self._run_cli(
            "memory",
            "write",
            "--agent",
            "ops",
            "--scope",
            "shared",
            "--key",
            "rewrite.freeze",
            "--value",
            RUNBOOK_LIFT_WRITE_VALUE,
        )
        self.assertEqual(rc, 0, err)
        self.assertIn("wrote shared memory: rewrite.freeze", out)
        info = freeze.read(self.home)
        self.assertFalse(info["active"])
        self.assertEqual(info["source"], "state")
        self.assertEqual(
            info["decision"], "rewrite.option-c-scope-and-freeze-2026-12-22"
        )
        self.assertEqual(info["mode"], "rewrite-slices")
        self.assertEqual(info["resume"], "Track 4")

        # Post-lift verification table.
        rc, out, err = self._run_cli(
            "memory", "page", "--key", "rewrite.freeze", "--max-chars", "300"
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(out.strip(), RUNBOOK_LIFT_WRITE_VALUE)

        rc, out, err = self._run_cli(
            "work",
            "has-work",
            "--agent",
            "main",
            "--backlog-idle",
            "--backlog-max-in-progress",
            "3",
            "--json",
        )
        self.assertIn(rc, (0, 1))
        guard = json.loads(out)
        self.assertFalse(guard["rewrite_freeze"])
        self.assertEqual(guard["rewrite_freeze_source"], "state")
        self.assertEqual(guard["backlog_ready"], 0)
        self.assertEqual(guard["backlog_ready_floor"], 25)
        self.assertFalse(guard["backlog_ready_floor_ok"])
        self.assertFalse(guard["backlog_ready_floor_waived"])
        self.assertIn(
            "below the 25-ready floor", guard["backlog_ready_floor_warning"]
        )
        self.assertNotIn("rewrite_freeze_next", guard)

        rc, out, err = self._run_cli("config", "--json")
        self.assertEqual(rc, 0, err)
        config_report = json.loads(out)
        self.assertTrue(config_report["ok"])
        self.assertEqual(config_report["unread"], 0)
        self.assertEqual(config_report["counts"]["unread"], 0)

        report_path = (
            self.home / "runtime" / "usage" / "track4_onweek" / "report.json"
        )
        self.assertFalse(report_path.exists())
        rc, out, err = self._run_cli("track4", "onweek", "--json")
        self.assertEqual(rc, 0, err)
        lifted = json.loads(out)
        self.assertTrue(lifted["ok"])
        self.assertTrue(lifted["eligible"])
        lift_gates = lifted["lift_gates"]
        self.assertEqual(lift_gates["verdict"], "LIFTED")
        self.assertFalse(lift_gates["go"])
        self.assertTrue(lift_gates["lifted"])
        self.assertEqual(lift_gates["freeze_state"], "lifted")
        g7 = lift_gates["gates"]["G7"]
        self.assertEqual(g7["status"], "go")
        self.assertIn("freeze_state=lifted", g7["evidence"])
        self.assertNotIn("freeze_state_mismatch", g7["evidence"])
        self.assertEqual(lift_gates["blocking"], [])
        self.assertFalse(report_path.exists())

        snippet = subprocess.run(
            [sys.executable, "-c", RUNBOOK_SCHEDULE_SNIPPET_PY],
            cwd=self.home,
            text=True,
            capture_output=True,
            check=True,
        )
        self.assertEqual(
            set(snippet.stdout.strip().splitlines()),
            set(RUNBOOK_POST_LIFT_SCHEDULE_LINES),
        )

        rc, out, err = self._run_cli("backlog", "doctor", "--json")
        self.assertEqual(rc, 0, err)
        doctor = json.loads(out)
        self.assertTrue(doctor["ok"])
        self.assertEqual(doctor["findings"], [])

        # Sec 5: rollback append restores active=true and the floor waiver.
        rc, out, err = self._run_cli(
            "memory",
            "write",
            "--agent",
            "ops",
            "--scope",
            "shared",
            "--key",
            "rewrite.freeze",
            "--value",
            RUNBOOK_ROLLBACK_WRITE_VALUE,
        )
        self.assertEqual(rc, 0, err)
        self.assertIn("wrote shared memory: rewrite.freeze", out)
        info = freeze.read(self.home)
        self.assertTrue(info["active"])
        self.assertEqual(info["source"], "state")
        self.assertEqual(
            info["decision"], "rewrite.option-c-scope-and-freeze-2026-12-22"
        )
        self.assertEqual(info["mode"], "rewrite-slices")
        self.assertEqual(info["resume"], "Track 4")
        rc, out, err = self._run_cli(
            "memory", "page", "--key", "rewrite.freeze", "--max-chars", "300"
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(out.strip(), RUNBOOK_ROLLBACK_WRITE_VALUE)
        rc, out, err = self._run_cli(
            "work",
            "has-work",
            "--agent",
            "main",
            "--backlog-idle",
            "--backlog-max-in-progress",
            "3",
            "--json",
        )
        self.assertIn(rc, (0, 1))
        rolled_back = json.loads(out)
        self.assertTrue(rolled_back["rewrite_freeze"])
        self.assertEqual(rolled_back["rewrite_freeze_source"], "state")
        self.assertTrue(rolled_back["backlog_ready_floor_waived"])
        self.assertNotIn("backlog_ready_floor_warning", rolled_back)
        self.assertIn("rewrite_freeze_next", rolled_back)
        rc, out, err = self._run_cli("config", "--json")
        self.assertEqual(rc, 0, err)
        config_report = json.loads(out)
        self.assertTrue(config_report["ok"])
        self.assertEqual(config_report["unread"], 0)


class Track4RunbookCitationPinTests(Track4OnWeekFixture):
    """Pin track4_onweek.py runbook gate-row citations and the contract anchor."""

    def _runbook_table(self) -> tuple[list[str], dict[str, int]]:
        lines = (
            REPO_ROOT / "docs" / "rewrite-si-reenable-runbook.md"
        ).read_text(encoding="utf-8").splitlines()
        rows: dict[str, int] = {}
        for line_no, line in enumerate(lines, start=1):
            match = re.match(r"^\| (G[1-7]) ", line)
            if match:
                rows[match.group(1)] = line_no
        return lines, rows

    def _prepare_gate_home(self, *, g6: bool) -> None:
        facts = self.home / "shared" / "memory" / "facts.md"
        facts.parent.mkdir(parents=True, exist_ok=True)
        facts_lines = [
            "# Shared facts",
            "",
            "- [2026-12-22] rewrite.freeze — active=true; "
            "decision=rewrite.option-c-scope-and-freeze-2026-12-22; "
            "since=2026-12-22; mode=rewrite-slices; resume=Track 4 (from cli)",
        ]
        if g6:
            facts_lines.append(
                "- [2026-12-28] rewrite.g6.deferral-2026-12-28 — "
                "status=deferred; deferred_scope=retirement PR removing the five flags; "
                "re-audit=2027-01-15T13:15Z; owner=main; recorded=2026-12-28 (from main)"
            )
        facts.write_text("\n".join(facts_lines) + "\n", encoding="utf-8")
        backlog = self.home / "org" / "SELF-IMPROVEMENT.md"
        backlog.parent.mkdir(parents=True, exist_ok=True)
        backlog.write_text(
            "# Self-improvement loop\n\n"
            "## Backlog\n\n"
            "| ID | Area | Item | Size | Status | Notes |\n"
            "|---|---|---|---|---|---|\n"
            "| SI-001 | tooling | Fixture row | S | ready | "
            "Cites docs/behaviour-contract.md section 6. |\n",
            encoding="utf-8",
        )
        schedules_path = self.config / "schedules.json"
        schedules = [
            item
            for item in json.loads(schedules_path.read_text(encoding="utf-8"))
            if not (
                isinstance(item, dict) and item.get("id") in LIFT_DAY_SCHEDULE_IDS
            )
        ]
        schedules.extend(
            copy.deepcopy(item)
            for item in (
                REAUDIT_SCHEDULE,
                {
                    "id": "sched_self_improvement",
                    "agent": "main",
                    "every": "15m",
                    "enabled": True,
                    "type": "task",
                    "priority": "normal",
                },
                *LIFT_DAY_SCHEDULES,
                *CANARY_SHADOW_SCHEDULES,
            )
        )
        schedules_path.write_text(json.dumps(schedules), encoding="utf-8")
        self._write_doc(pending=False)
        # A doc with no refresh marker leaves G5 on its runbook default pointer.
        (self.docs / "rewrite-retirement-audit.md").write_text(
            "# Retirement audit\n\nDeferred.\n", encoding="utf-8"
        )
        self._write_expansion_run()
        self._full_week()
        self._enter_post_closeout()

    def _cited_runbook_lines(self, evidence: str) -> list[str]:
        return re.findall(
            r"docs/rewrite-si-reenable-runbook\.md:(\d+(?:-\d+)?)", evidence
        )

    def test_gate_evidence_cites_matching_runbook_row(self) -> None:
        _lines, rows = self._runbook_table()
        self.assertEqual(sorted(rows), [f"G{i}" for i in range(1, 8)])
        self._prepare_gate_home(g6=True)
        report = self._verify("2027-01-01T13:15:00Z")
        gates = report["lift_gates"]["gates"]
        for gate, row in sorted(rows.items()):
            with self.subTest(gate=gate):
                self.assertEqual(
                    self._cited_runbook_lines(gates[gate]["evidence"]), [str(row)]
                )

    def test_g6_missing_deferral_fact_cites_g6_runbook_row(self) -> None:
        _lines, rows = self._runbook_table()
        self._prepare_gate_home(g6=False)
        report = self._verify("2027-01-01T13:15:00Z")
        evidence = report["lift_gates"]["gates"]["G6"]["evidence"]
        self.assertEqual(self._cited_runbook_lines(evidence), [str(rows["G6"])])

    def test_source_runbook_citations_point_at_gate_rows_or_waiver_section(self) -> None:
        lines, rows = self._runbook_table()
        self.assertEqual(sorted(rows), [f"G{i}" for i in range(1, 8)])
        section_start = next(
            index
            for index, line in enumerate(lines, start=1)
            if line.startswith(
                "### Recording the G2 gate-day 659-row coverage waiver"
            )
        )
        next_section = next(
            index
            for index, line in enumerate(lines, start=1)
            if index > section_start and line.startswith("## ")
        )
        allowed = {str(line) for line in rows.values()} | {
            f"{min(rows.values())}-{max(rows.values())}",
            f"{section_start}-{next_section - 2}",
        }
        source = (SYSTEM / "agentsctl" / "track4_onweek.py").read_text(
            encoding="utf-8"
        )
        specs = re.findall(
            r"docs/rewrite-si-reenable-runbook\.md:"
            r"(\d+(?:-\d+)?(?:,\s*:\d+(?:-\d+)?)*)",
            source,
        )
        self.assertEqual(len(specs), 10)
        for spec in specs:
            for part in re.findall(r"\d+(?:-\d+)?", spec):
                self.assertIn(part, allowed, spec)

    def test_contract_allow_during_freeze_anchor_resolves_to_cli_parser(self) -> None:
        contract = (
            REPO_ROOT / "docs" / "behaviour-contract.md"
        ).read_text(encoding="utf-8")
        cli_lines = (
            SYSTEM / "agentsctl" / "cli.py"
        ).read_text(encoding="utf-8").splitlines()
        start_index = next(
            index
            for index, line in enumerate(cli_lines)
            if line.strip() == '"--allow-during-freeze",'
        )
        end_index = start_index
        while cli_lines[end_index].strip() != ")":
            end_index += 1
        block = "\n".join(cli_lines[start_index : end_index + 1])
        self.assertIn('dest="allow_during_freeze"', block)
        self.assertIn('action="store_true"', block)
        anchor = f"cli.py:{start_index + 1}-{end_index + 1}"
        self.assertIn(f"`--allow-during-freeze` (`{anchor}`)", contract)


if __name__ == "__main__":
    unittest.main()
