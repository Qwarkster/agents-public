"""Track 4 post-lift runbook sec 3-4 pin and rehearsal tests.

Pins the shipped sec 3 (restore the 25-ready floor, re-staff rows) and sec 4
(resume the 15m/depth-3 cadence and first tick) command lines of
``docs/rewrite-si-reenable-runbook.md`` and rehearses them end-to-end in an
isolated home at a simulated post-lift time.

Run with:
  python3 -m unittest system.tests.test_track4_postlift -v
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

SYSTEM = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SYSTEM))

from agentsctl import backlog, cli, db, freeze, outbox, schedule_store  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]
RUNBOOK = REPO_ROOT / "docs" / "rewrite-si-reenable-runbook.md"

# Verbatim paste-ready lines from docs/rewrite-si-reenable-runbook.md sec 3
# (:140-184) and sec 4 (:186-211).
RUNBOOK_BACKLOG_ADD = "./agentsctl backlog add"
RUNBOOK_RESTAFF_READY = (
    "./agentsctl backlog set-status --id SI-NNN --state ready --note 'owner <agent>; ...'"
)
RUNBOOK_CLOSE_PENDING = (
    "./agentsctl backlog set-status --id SI-223 --state pending \\\n"
    '  --note "<existing Notes text> Cites docs/behaviour-contract.md section 1."'
)
RUNBOOK_PICK_IN_PROGRESS = (
    './agentsctl backlog set-status --id SI-00N --state in_progress '
    '--note "<existing Notes> <ticket/PR ref>"'
)
RUNBOOK_BACKLOG_DOCTOR = "./agentsctl backlog doctor --json"
RUNBOOK_MEMORY_PAGE = "./agentsctl memory page --key rewrite.freeze"
RUNBOOK_HAS_WORK = (
    "./agentsctl work has-work --agent main --backlog-idle "
    "--backlog-max-in-progress 3 --json"
)
RUNBOOK_SCHEDULE_GUARD = (
    "work has-work --agent main --backlog-idle --backlog-max-in-progress 3 "
    "&& canary-slot clear --span 180"
)
RUNBOOK_OUTBOX_SEND = (
    "./agentsctl outbox send --agent main --subject '[SELF-IMPROVE] <id> <title>' "
    "--body-file <file>"
)
RUNBOOK_LIFT_VALUE = (
    "active=false; decision=rewrite.option-c-scope-and-freeze-2026-12-22; "
    "since=2026-12-22; mode=rewrite-slices; resume=Track 4"
)
RUNBOOK_MAIL_TEMPLATE_LINES = (
    "Subject: [SELF-IMPROVE] SI-00N <short title>",
    "What changed: <one or two sentences>",
    "Where: <PR link / file path / config key>",
    "Why it matters: <the user-visible or org-visible benefit>",
    'Please test: <the exact thing to try, or "nothing to test - informational">',
    'Feedback: reply to this mail with "keep", "drop", or what to change.',
    'Next: <the next backlog item, or "backlog empty - next tick is a review pass">',
)


def _runbook_sections() -> tuple[str, str]:
    text = RUNBOOK.read_text(encoding="utf-8")
    start3 = text.index("## 3. Restoring the 25-ready floor")
    start4 = text.index("## 4. Resuming the 15m/depth-3 cadence")
    start5 = text.index("## 5. Rollback path and limits")
    return text[start3:start4], text[start4:start5]


class Track4PostliftRunbookPinTests(unittest.TestCase):
    def test_runbook_sec3_and_sec4_command_lines_present_verbatim(self) -> None:
        sec3, sec4 = _runbook_sections()
        for line in (
            RUNBOOK_BACKLOG_ADD,
            RUNBOOK_RESTAFF_READY,
            RUNBOOK_CLOSE_PENDING,
            RUNBOOK_BACKLOG_DOCTOR,
        ):
            self.assertIn(line, sec3)
        for line in (
            RUNBOOK_MEMORY_PAGE,
            RUNBOOK_SCHEDULE_GUARD,
            RUNBOOK_PICK_IN_PROGRESS,
            RUNBOOK_OUTBOX_SEND,
        ):
            self.assertIn(line, sec4)
        for line in RUNBOOK_MAIL_TEMPLATE_LINES:
            self.assertIn(line, sec4)
        # The guard command the rehearsal runs is the shipped post-lift check
        # (sec 2 table); sec 4 pins its scheduled form above.
        self.assertIn(RUNBOOK_HAS_WORK, RUNBOOK.read_text(encoding="utf-8"))

    def test_runbook_sec3_and_sec4_checklist_steps_are_pinned(self) -> None:
        sec3, sec4 = _runbook_sections()
        for phrase in (
            "the only row writer",
            "New rows must cite a contract section that exists in the contract",
            "re-staffs an existing ready row in place",
            "the write never adds a row, so it is allowed while frozen",
            "`ready`, `pending` and `in_progress` are writable states",
            "no `--allow-during-freeze` needed after lift",
            "backlog_ready >= 25",
            "backlog_ready_floor_ok=true",
            "Do not promote the 20 parked `pending` rows",
        ):
            self.assertIn(phrase, sec3)
        for phrase in (
            "First-tick checklist after the lift:",
            "confirm `active=false`",
            "no `backlog_error`, `freeze_error` or `schedule_error`",
            "do not pick a parked `pending` row unless it was staffed and marked `ready`",
            "Count `in_progress` rows: at 3, report them and stop (depth 3)",
            "Never exceed 3 in flight in one tick",
            "prefer `ops`-owned, skip `blocked`",
            "update the row with the PR/result and send the human report",
        ):
            self.assertIn(phrase, sec4)

    def test_runbook_command_lines_parse_with_shipped_flags(self) -> None:
        parser = cli.build_parser()
        cases = (
            [
                "backlog", "set-status", "--id", "SI-223", "--state", "ready",
                "--note", "owner <agent>; ...",
            ],
            [
                "backlog", "set-status", "--id", "SI-223", "--state", "pending",
                "--note", "<existing Notes text> Cites docs/behaviour-contract.md section 1.",
            ],
            [
                "backlog", "set-status", "--id", "SI-301", "--state", "in_progress",
                "--note", "<existing Notes> <ticket/PR ref>",
            ],
            [
                "backlog", "add", "--id", "SI-401", "--area", "cli",
                "--item", "cited row", "--size", "S",
            ],
            ["backlog", "doctor", "--json"],
            [
                "work", "has-work", "--agent", "main", "--backlog-idle",
                "--backlog-max-in-progress", "3", "--json",
            ],
            ["memory", "page", "--key", "rewrite.freeze"],
            [
                "outbox", "send", "--agent", "main",
                "--subject", "[SELF-IMPROVE] SI-301 Root-task state ledger",
                "--body-file", "/tmp/body.txt",
            ],
        )
        parsed = [parser.parse_args(case) for case in cases]
        self.assertEqual(parsed[0].state, "ready")
        self.assertEqual(parsed[1].state, "pending")
        self.assertEqual(parsed[2].state, "in_progress")
        self.assertFalse(parsed[3].allow_during_freeze)
        self.assertTrue(parsed[4].json)
        self.assertEqual(parsed[5].backlog_max_in_progress, 3)
        self.assertTrue(parsed[5].backlog_idle)
        self.assertEqual(parsed[6].key, "rewrite.freeze")
        self.assertEqual(parsed[7].agent, "main")
        for state in ("ready", "pending", "in_progress"):
            self.assertIn(state, backlog.WRITABLE_STATES)

    def test_shipped_self_improvement_schedule_guard_carries_has_work(self) -> None:
        store = json.loads(
            (REPO_ROOT / "system" / "config" / "schedules.json").read_text(
                encoding="utf-8"
            )
        )
        by_id = {item.get("id"): item for item in store if isinstance(item, dict)}
        schedule = by_id[schedule_store.SELF_IMPROVEMENT_SCHEDULE]
        self.assertEqual(schedule["every"], "15m")
        self.assertTrue(schedule["enabled"])
        self.assertIn(
            "./agentsctl work has-work --agent main --backlog-idle "
            "--backlog-max-in-progress 3",
            schedule["guard"],
        )
        self.assertNotIn("--max-tokens", schedule["guard"])
        self.assertNotIn("metrics budget", schedule["guard"])
        self.assertTrue(
            schedule["guard"].endswith("./agentsctl canary-slot clear --span 180")
        )
        self.assertIn(
            "./agentsctl outbox send --agent main --subject '[SELF-IMPROVE] <id> <title>' "
            "--body-file <file>",
            schedule["body"],
        )


class Track4PostliftRehearsalTests(unittest.TestCase):
    NOW = datetime(2027, 1, 1, 13, 40, 0, tzinfo=timezone.utc)
    CONTRACT_SECTIONS = (1, 2, 3, 5, 6, 8, 11, 14)
    BACKLOG_HEADER = (
        "## Backlog\n\n"
        "| ID | Area | Item | Size | Status | Notes |\n"
        "|---|---|---|---|---|---|\n"
    )

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name)
        config = self.home / "system" / "config"
        config.mkdir(parents=True)
        (config / "org.json").write_text(
            json.dumps(
                {
                    "agents": {
                        "main": {"role": "Chief of Staff"},
                        "ops": {"role": "Org infrastructure engineer"},
                        "resources": {"role": "AI Resources"},
                        "researcher": {"role": "Researcher"},
                    },
                    "projects": {},
                    "schedules": [],
                }
            ),
            encoding="utf-8",
        )
        (config / "schedules.json").write_text(
            json.dumps(
                [
                    {
                        "id": "sched_self_improvement",
                        "agent": "main",
                        "every": "15m",
                        "enabled": True,
                        "type": "task",
                        "priority": "low",
                        "subject": "Self-improvement tick",
                        "location": "home",
                    }
                ]
            ),
            encoding="utf-8",
        )
        docs = self.home / "docs"
        docs.mkdir(parents=True)
        headings = "".join(
            f"## {number}. Section {number}\n\n"
            for number in self.CONTRACT_SECTIONS
        )
        (docs / "behaviour-contract.md").write_text(
            "# Contract\n\n" + headings, encoding="utf-8"
        )
        self.backlog_path = self.home / "org" / "SELF-IMPROVEMENT.md"
        self.backlog_path.parent.mkdir(parents=True)
        self.backlog_path.write_text(
            self.BACKLOG_HEADER
            + self._row(
                "SI-221",
                "in_progress",
                "docs/behaviour-contract.md section 1. owner ops; ticket msg_1798700000000000000",
                "Typed handoff inputs on next_actions",
            )
            + self._row(
                "SI-223",
                "pending",
                "owner ops.",
                "Root-task state ledger",
            )
            + self._row(
                "SI-301",
                "ready",
                "docs/behaviour-contract.md section 1. owner ops.",
                "Bounded refill candidate alpha",
            )
            + self._row(
                "SI-302",
                "ready",
                "docs/behaviour-contract.md section 1. owner ops.",
                "Bounded refill candidate beta",
            )
            + self._row(
                "SI-304",
                "ready",
                "docs/behaviour-contract.md section 1. owner ops.",
                "Bounded refill candidate gamma",
            ),
            encoding="utf-8",
        )
        facts = self.home / "shared" / "memory" / "facts.md"
        facts.parent.mkdir(parents=True)
        facts.write_text(
            "# Shared facts\n\n"
            "- [2026-12-22] rewrite.option-c-scope-and-freeze-2026-12-22 \u2014 "
            "decision=freeze; option C rewrite phase (from main)\n"
            "- [2026-12-22] rewrite.freeze \u2014 active=true; "
            "decision=rewrite.option-c-scope-and-freeze-2026-12-22; "
            "since=2026-12-22; mode=rewrite-slices; resume=Track 4 (from ops)\n",
            encoding="utf-8",
        )
        (self.home / "copilot.env").write_text(
            "AGENTS_SMTP_HOST=smtp.example.com\n"
            "AGENTS_EMAIL_TO=owner@example.com\n"
            "AGENTS_EMAIL_FROM=agents@example.com\n",
            encoding="utf-8",
        )

    @staticmethod
    def _row(item_id: str, status: str, notes: str, item: str) -> str:
        return f"| {item_id} | cli | {item} | S | {status} | {notes} |\n"

    def _run_cli(self, *argv: str) -> tuple[int, str, str]:
        out = io.StringIO()
        err = io.StringIO()
        env = {
            "PATH": os.environ.get("PATH", ""),
            "AGENTS_LOCATION": "home",
            "AGENTS_AGENT": "main",
        }
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(db, "utcnow", return_value=self.NOW),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            rc = cli.main(["--home", str(self.home), *argv])
        return rc, out.getvalue(), err.getvalue()

    def _backlog_rows(self) -> dict[str, dict]:
        items = backlog.parse(self.backlog_path.read_text(encoding="utf-8"))
        return {item["id"]: item for item in items}

    def _guard(self) -> tuple[int, dict]:
        rc, out, err = self._run_cli(
            "work", "has-work", "--agent", "main", "--backlog-idle",
            "--backlog-max-in-progress", "3", "--json",
        )
        self.assertTrue(out.strip(), err)
        return rc, json.loads(out)

    def test_sec3_and_sec4_postlift_rehearsal_end_to_end(self) -> None:
        # Pre-lift: the freeze refuses a new row and the guard reports active.
        rc, out, err = self._run_cli(
            "memory", "page", "--key", "rewrite.freeze", "--max-chars", "300"
        )
        self.assertEqual(rc, 0, err)
        self.assertTrue(out.strip().startswith("active=true;"))
        self.assertTrue(freeze.active(self.home))

        before = self.backlog_path.read_text(encoding="utf-8")
        rc, out, err = self._run_cli(
            "backlog", "add", "--id", "SI-401", "--area", "cli",
            "--item", "Pre-lift refill row citing the contract", "--size", "S",
            "--note", "docs/behaviour-contract.md section 6. owner ops",
        )
        self.assertEqual(rc, 1, out)
        self.assertIn("rewrite-phase freeze is active", err)
        self.assertEqual(self.backlog_path.read_text(encoding="utf-8"), before)

        # Sec 3: closing a legacy uncited row in place is allowed while frozen.
        rc, out, err = self._run_cli(
            "backlog", "set-status", "--id", "SI-223", "--state", "pending",
            "--note", "owner ops. Cites docs/behaviour-contract.md section 1.",
        )
        self.assertEqual(rc, 0, err)
        row = self._backlog_rows()["SI-223"]
        self.assertEqual(row["state"], "pending")
        self.assertIn("owner ops. Cites docs/behaviour-contract.md section 1.", row["notes"])
        self.assertEqual(len(backlog.parse(self.backlog_path.read_text(encoding="utf-8"))), 5)

        # Sec 2 lift write exactly as shipped; memory page then shows active=false.
        rc, out, err = self._run_cli(
            "memory", "write", "--agent", "ops", "--scope", "shared",
            "--key", "rewrite.freeze", "--value", RUNBOOK_LIFT_VALUE,
        )
        self.assertEqual(rc, 0, err)
        self.assertIn("wrote shared memory: rewrite.freeze", out)
        self.assertFalse(freeze.active(self.home))
        state = freeze.read(self.home)
        self.assertEqual(state["source"], "state")
        self.assertFalse(state["active"])
        facts = (
            self.home / "shared" / "memory" / "facts.md"
        ).read_text(encoding="utf-8").splitlines()
        self.assertIn(
            f"- [2027-01-01] rewrite.freeze \u2014 {RUNBOOK_LIFT_VALUE} (from cli)",
            facts,
        )
        rc, out, err = self._run_cli(
            "memory", "page", "--key", "rewrite.freeze", "--max-chars", "300"
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(out.strip(), RUNBOOK_LIFT_VALUE)

        # Sec 3: resources re-staffs an existing ready row in place.
        rc, out, err = self._run_cli(
            "backlog", "set-status", "--id", "SI-301", "--state", "ready",
            "--note", "owner resources; re-staffed post-lift; docs/behaviour-contract.md section 1.",
        )
        self.assertEqual(rc, 0, err)
        rows = self._backlog_rows()
        self.assertEqual(rows["SI-301"]["state"], "ready")
        self.assertIn("owner resources;", rows["SI-301"]["notes"])
        self.assertEqual(len(rows), 5)

        # Sec 3: cited add accepted without --allow-during-freeze.
        rc, out, err = self._run_cli(
            "backlog", "add", "--id", "SI-401", "--area", "cli",
            "--item", "Post-lift refill row citing the contract", "--size", "S",
            "--note", "docs/behaviour-contract.md section 6. owner ops",
        )
        self.assertEqual(rc, 0, err)
        rows = self._backlog_rows()
        self.assertEqual(rows["SI-401"]["state"], "ready")
        self.assertEqual(len(rows), 6)

        # Uncited and duplicate adds are refused.
        rc, out, err = self._run_cli(
            "backlog", "add", "--id", "SI-402", "--area", "cli",
            "--item", "Uncited refill row without any contract reference", "--size", "S",
        )
        self.assertEqual(rc, 1, out)
        self.assertIn("must cite a docs/behaviour-contract.md section", err)
        self.assertNotIn("SI-402", self._backlog_rows())

        rc, out, err = self._run_cli(
            "backlog", "add", "--id", "SI-401", "--area", "cli",
            "--item", "Duplicate id refill row", "--size", "S",
            "--note", "docs/behaviour-contract.md section 6. owner ops",
        )
        self.assertEqual(rc, 1, out)
        self.assertIn("already exists", err)
        self.assertEqual(len(self._backlog_rows()), 6)

        # Sec 4: pick one row in_progress (SI-221 is already in_progress).
        rc, out, err = self._run_cli(
            "backlog", "set-status", "--id", "SI-301", "--state", "in_progress",
            "--note", "owner resources; docs/behaviour-contract.md section 1. "
            "ticket msg_17987435619918b813f",
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(self._backlog_rows()["SI-301"]["state"], "in_progress")

        # Guard at depth 2: exit 0, post-lift fields, floor not waived.
        rc, report = self._guard()
        self.assertEqual(rc, 0, report)
        self.assertTrue(report["work"])
        self.assertTrue(report["agent_free"])
        self.assertFalse(report["rewrite_freeze"])
        self.assertEqual(report["rewrite_freeze_source"], "state")
        self.assertEqual(report["backlog_in_progress"], ["SI-221", "SI-301"])
        self.assertEqual(report["backlog_max_in_progress"], 3)
        self.assertTrue(report["backlog_idle"])
        self.assertEqual(report["backlog_ready"], 3)
        self.assertEqual(report["backlog_ready_floor"], 25)
        self.assertFalse(report["backlog_ready_floor_ok"])
        self.assertFalse(report["backlog_ready_floor_waived"])
        self.assertIn("backlog_ready_floor_warning", report)
        self.assertTrue(report["backlog_ready_floor_warning"])
        self.assertNotIn("rewrite_freeze_next", report)
        for field in ("backlog_error", "freeze_error", "schedule_error"):
            self.assertNotIn(field, report)
        self.assertEqual(report["backlog_uncited_contract"], [])
        self.assertEqual(report["backlog_uncited_contract_count"], 0)

        # Pick the third in_flight row: depth 3 stops the tick.
        rc, out, err = self._run_cli(
            "backlog", "set-status", "--id", "SI-302", "--state", "in_progress",
            "--note", "owner ops; docs/behaviour-contract.md section 1. "
            "ticket msg_17987435619918b813f",
        )
        self.assertEqual(rc, 0, err)
        before_guard = self.backlog_path.read_text(encoding="utf-8")
        rc, report = self._guard()
        self.assertEqual(rc, 1, report)
        self.assertFalse(report["work"])
        self.assertFalse(report["backlog_idle"])
        self.assertEqual(
            report["backlog_in_progress"], ["SI-221", "SI-301", "SI-302"]
        )
        self.assertEqual(report["backlog_max_in_progress"], 3)
        self.assertFalse(report["rewrite_freeze"])
        self.assertFalse(report["backlog_ready_floor_waived"])
        self.assertNotIn("rewrite_freeze_next", report)
        for field in ("backlog_error", "freeze_error", "schedule_error"):
            self.assertNotIn(field, report)
        self.assertEqual(self.backlog_path.read_text(encoding="utf-8"), before_guard)
        rows = self._backlog_rows()
        in_progress = [key for key, row in rows.items() if row["state"] == "in_progress"]
        self.assertEqual(in_progress, ["SI-221", "SI-301", "SI-302"])
        self.assertEqual(rows["SI-304"]["state"], "ready")
        self.assertEqual(rows["SI-401"]["state"], "ready")

        # Sec 3 closure acceptance: doctor is clean.
        rc, out, err = self._run_cli("backlog", "doctor", "--json")
        self.assertEqual(rc, 0, err)
        doctor = json.loads(out)
        self.assertTrue(doctor["ok"])
        self.assertEqual(doctor["findings"], [])
        self.assertEqual(doctor["unchecked"], [])

        # Sec 4 step 5: human report mail queues through enqueue validation.
        body_path = self.home / "si_301_report.txt"
        body_path.write_text(
            "Subject: [SELF-IMPROVE] SI-301 Root-task state ledger\n\n"
            "What changed: Picked SI-301 in_progress after the freeze lift.\n"
            "Where: org/SELF-IMPROVEMENT.md SI-301\n"
            "Why it matters: Keeps the post-lift self-improvement cadence moving.\n"
            "Please test: nothing to test - informational\n"
            'Feedback: reply to this mail with "keep", "drop", or what to change.\n'
            "Next: SI-302 (picked in the same tick)\n",
            encoding="utf-8",
        )
        subject = "[SELF-IMPROVE] SI-301 Root-task state ledger"
        rc, out, err = self._run_cli(
            "outbox", "send", "--agent", "main",
            "--subject", subject, "--body-file", str(body_path),
        )
        self.assertEqual(rc, 0, err)
        self.assertIn("queued out_", out)
        self.assertTrue(outbox.lint_subject(subject)["ok"])
        conn = db.connect(self.home / "runtime" / "db" / "agents.sqlite")
        try:
            queued = conn.execute("SELECT * FROM outbox").fetchall()
        finally:
            conn.close()
        self.assertEqual(len(queued), 1)
        item = queued[0]
        self.assertEqual(item["status"], "queued")
        self.assertEqual(item["agent"], "main")
        self.assertEqual(item["subject"], subject)
        self.assertEqual(item["body"], body_path.read_text(encoding="utf-8"))
        self.assertEqual(item["recipients"], "owner@example.com")


if __name__ == "__main__":
    unittest.main()
