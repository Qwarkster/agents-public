"""Track 0 (option C): org.json audit and rewrite-phase freeze mechanics.

Run with:  python3 -m unittest system.tests.test_track0_freeze -v
"""

from __future__ import annotations

import argparse
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import backlog, cli, freeze  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]
SHIPPED = REPO_ROOT / "system" / "config" / "org.json"
HEADER = "## Backlog\n\n| ID | Area | Item | Size | Status | Notes |\n|---|---|---|---|---|---|\n"
FACT = (
    "- [2026-12-22] rewrite.option-c-scope-and-freeze-2026-12-22 — Human accepted "
    "option C in msg_17979008016207e7298.\n"
)


class OrgConfigAuditTests(unittest.TestCase):
    def test_shipped_keys_are_all_classified(self) -> None:
        data = json.loads(SHIPPED.read_text(encoding="utf-8"))
        report = backlog.org_config_audit(data)
        self.assertTrue(report["ok"])
        self.assertEqual(report["counts"]["unread"], 0)
        self.assertEqual(report["unread"], 0)
        self.assertEqual(report["read_with_no_default"], ["agents"])
        self.assertEqual(report["defaults_with_no_reader"], [])
        self.assertEqual(report["total"], len(data))

    def test_every_key_has_a_class_and_zero_unclassified(self) -> None:
        data = json.loads(SHIPPED.read_text(encoding="utf-8"))
        report = backlog.org_config_audit(data)
        for row in report["keys"]:
            self.assertIn(row["class"], ("read", "unread", "local_override"))
            self.assertTrue(row["caller"])
        self.assertEqual(set(data), {row["key"] for row in report["keys"]})

    def test_new_key_is_unread_and_fails_the_audit(self) -> None:
        report = backlog.org_config_audit({"agents": {}, "brand_new_key": {}})
        self.assertFalse(report["ok"])
        self.assertEqual(report["counts"]["unread"], 1)
        self.assertEqual(report["unread"], 1)
        self.assertEqual(report["read_with_no_default"], ["agents"])
        self.assertEqual(report["defaults_with_no_reader"], ["brand_new_key"])
        unread = [row for row in report["keys"] if row["class"] == "unread"]
        self.assertEqual([row["key"] for row in unread], ["brand_new_key"])

    def test_local_override_wins_over_read(self) -> None:
        report = backlog.org_config_audit(
            {"schedules": [], "agents": {}},
            overrides={"schedules": "host replaces it"},
        )
        classes = {row["key"]: row["class"] for row in report["keys"]}
        self.assertEqual(classes["schedules"], "local_override")
        self.assertEqual(classes["agents"], "read")

    def test_cli_config_audit_reports_zero_unread(self) -> None:
        settings = cli.Settings.load(None, env={})
        args = argparse.Namespace(home=str(REPO_ROOT), file=None, json=True, format="json")
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = cli.cmd_config(args)
        payload = json.loads(buffer.getvalue())
        self.assertEqual(code, 0)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["counts"]["unread"], 0)
        self.assertEqual(payload["counts"]["local_override"], 3)
        self.assertTrue(payload["load_ok"])
        self.assertEqual([item["label"] for item in payload["load"]], ["host"])
        expected = len(
            json.loads(
                (REPO_ROOT / "system" / "config" / "schedules.json").read_text(encoding="utf-8")
            )
        )
        self.assertEqual(payload["load"][0]["schedules"], expected)
        self.assertTrue(payload["schedule_store"]["exists"])
        self.assertEqual(payload["schedule_store"]["schedules"], expected)

    def test_cli_config_audit_fails_on_new_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "org.json"
            path.write_text(json.dumps({"agents": {}, "new_key": 1}), encoding="utf-8")
            args = argparse.Namespace(home=tmp, file=str(path), json=True, format="json")
            buffer = io.StringIO()
            with redirect_stdout(buffer):
                code = cli.cmd_config(args)
        payload = json.loads(buffer.getvalue())
        self.assertEqual(code, 1)
        self.assertFalse(payload["ok"])


class FreezeTests(unittest.TestCase):
    def _home(self, tmp: str, fact: bool = True) -> Path:
        home = Path(tmp)
        facts = home / "shared" / "memory" / "facts.md"
        facts.parent.mkdir(parents=True)
        facts.write_text("# Shared facts\n\n" + (FACT if fact else ""), encoding="utf-8")
        (home / "system" / "config").mkdir(parents=True)
        (home / "system" / "config" / "org.json").write_text(
            json.dumps({"agents": {"main": {}}, "projects": {}, "schedules": []}),
            encoding="utf-8",
        )
        (home / "system" / "config" / "schedules.json").write_text(
            json.dumps(
                [
                    {
                        "id": "sched_self_improvement",
                        "agent": "main",
                        "every": "15m",
                        "enabled": True,
                    }
                ]
            ),
            encoding="utf-8",
        )
        (home / "org").mkdir()
        (home / "org" / "SELF-IMPROVEMENT.md").write_text(
            HEADER + "| SI-001 | tooling | x | S | ready | |\n", encoding="utf-8"
        )
        (home / "docs").mkdir()
        (home / "docs" / "behaviour-contract.md").write_text(
            "# contract\n\n"
            + "".join(f"## {number}. Section {number}\n\n" for number in range(1, 17)),
            encoding="utf-8",
        )
        return home

    def test_active_reads_the_recorded_decision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = self._home(tmp)
            self.assertTrue(freeze.active(home))
        with tempfile.TemporaryDirectory() as tmp:
            home = self._home(tmp, fact=False)
            self.assertFalse(freeze.active(home))
        self.assertFalse(freeze.active(None))

    def test_backlog_add_is_refused_during_freeze(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = self._home(tmp)
            args = argparse.Namespace(
                home=str(home), file=None, json=True, format="json",
                id="SI-999", area="tooling", item="new row", size="S",
                gate=None, note="docs/behaviour-contract.md §6", allow_during_freeze=False,
            )
            err = io.StringIO()
            with redirect_stderr(err):
                code = cli.cmd_backlog_add(args)
            self.assertEqual(code, 1)
            self.assertIn("rewrite-phase freeze", err.getvalue())
            text = (home / "org" / "SELF-IMPROVEMENT.md").read_text(encoding="utf-8")
            self.assertNotIn("SI-999", text)

    def test_backlog_add_allows_an_explicit_slice(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = self._home(tmp)
            args = argparse.Namespace(
                home=str(home), file=None, json=True, format="json",
                id="SI-999", area="tooling", item="new row", size="S",
                gate=None, note="docs/behaviour-contract.md §6", allow_during_freeze=True,
            )
            with redirect_stdout(io.StringIO()):
                code = cli.cmd_backlog_add(args)
            self.assertEqual(code, 0)
            text = (home / "org" / "SELF-IMPROVEMENT.md").read_text(encoding="utf-8")
            self.assertIn("SI-999", text)

    def test_backlog_add_still_works_without_the_fact(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = self._home(tmp, fact=False)
            args = argparse.Namespace(
                home=str(home), file=None, json=True, format="json",
                id="SI-999", area="tooling", item="new row", size="S",
                gate=None, note="docs/behaviour-contract.md §6", allow_during_freeze=False,
            )
            with redirect_stdout(io.StringIO()):
                code = cli.cmd_backlog_add(args)
            self.assertEqual(code, 0)

    def _has_work(self, home: Path) -> tuple[int, dict, str]:
        (home / "runtime" / "db").mkdir(parents=True, exist_ok=True)
        args = argparse.Namespace(
            home=str(home), work_command="has-work", json=True,
            agent="main", backlog_idle=True, backlog_max_in_progress=3,
        )
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.cmd_work(args)
        return code, json.loads(out.getvalue()), err.getvalue()

    def _three_in_progress(self, home: Path) -> None:
        rows = [
            f"| SI-22{index} | tooling | item {index} | S | in_progress | owner ops |"
            for index in (1, 2, 3)
        ]
        (home / "org" / "SELF-IMPROVEMENT.md").write_text(
            HEADER + "\n".join(rows) + "\n", encoding="utf-8"
        )

    def test_has_work_reports_the_freeze(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = self._home(tmp)
            code, payload, _ = self._has_work(home)
            self.assertEqual(code, 0)
            self.assertTrue(payload["rewrite_freeze"])
            self.assertEqual(payload["rewrite_freeze_source"], "decision")
            self.assertEqual(payload["rewrite_freeze_mode"], "rewrite-slices")
            self.assertEqual(payload["rewrite_freeze_resume"], "Track 4")
            self.assertIn("rewrite slice", payload["rewrite_freeze_next"])

    def test_guard_lets_the_rewrite_tick_run_at_depth_three_when_frozen(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = self._home(tmp)
            self._three_in_progress(home)
            code, payload, _ = self._has_work(home)
            self.assertEqual(code, 0)
            self.assertTrue(payload["agent_free"])
            self.assertTrue(payload["work"])
            self.assertFalse(payload["backlog_idle"])
            self.assertEqual(
                payload["backlog_in_progress"], ["SI-221", "SI-222", "SI-223"]
            )
            self.assertTrue(payload["rewrite_freeze"])

    def test_guard_blocks_at_depth_three_when_the_freeze_is_lifted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = self._home(tmp)
            self._three_in_progress(home)
            facts = home / "shared" / "memory" / "facts.md"
            facts.write_text(
                facts.read_text(encoding="utf-8")
                + "- [2026-12-22] rewrite.freeze — active=false; "
                "decision=rewrite.option-c-scope-and-freeze-2026-12-22; "
                "since=2026-12-22; mode=rewrite-slices; resume=Track 4 "
                "(from msg_17979008016207e7298)\n",
                encoding="utf-8",
            )
            code, payload, _ = self._has_work(home)
            self.assertEqual(code, 1)
            self.assertFalse(payload["work"])
            self.assertFalse(payload["rewrite_freeze"])
            self.assertEqual(payload["rewrite_freeze_source"], "state")
            self.assertNotIn("rewrite_freeze_next", payload)

    def test_lift_appended_after_existing_state_line_wins_everywhere(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = self._home(tmp)
            self._append_state(home, "true")
            self._append_state(home, "false")

            info = freeze.read(home)
            self.assertFalse(info["active"])
            self.assertEqual(info["source"], "state")

            code, payload, err = self._has_work(home)
            self.assertEqual(code, 0)
            self.assertEqual(err, "")
            self.assertTrue(payload["work"])
            self.assertFalse(payload["rewrite_freeze"])
            self.assertEqual(payload["rewrite_freeze_source"], "state")
            self.assertEqual(payload["backlog_ready"], 1)
            self.assertFalse(payload["backlog_ready_floor_ok"])
            self.assertFalse(payload["backlog_ready_floor_waived"])
            self.assertIn(
                "below the 25-ready floor", payload["backlog_ready_floor_warning"]
            )
            self.assertNotIn("rewrite_freeze_next", payload)

            add_args = argparse.Namespace(
                home=str(home), file=None, json=True, format="json",
                id="SI-900", area="tooling", item="new row", size="S",
                gate=None, note="docs/behaviour-contract.md §6",
                allow_during_freeze=False,
            )
            with redirect_stdout(io.StringIO()):
                add_code = cli.cmd_backlog_add(add_args)
            self.assertEqual(add_code, 0)
            self.assertIn(
                "SI-900",
                (home / "org" / "SELF-IMPROVEMENT.md").read_text(encoding="utf-8"),
            )

            page_code, page_out, page_err = self._page_state(home)
            self.assertEqual(page_code, 0, page_err)
            self.assertTrue(page_out.strip().startswith("active=false;"))

            garden_code, garden_out, garden_err = self._memory_cmd(
                home, memory_command="garden", min_agents=2,
                dry_run=False, json=True,
            )
            self.assertEqual(garden_code, 0, garden_err)
            self.assertGreaterEqual(json.loads(garden_out)["compacted"], 1)
            facts = (home / "shared" / "memory" / "facts.md").read_text(encoding="utf-8")
            self.assertEqual(facts.count("rewrite.freeze —"), 1)
            self.assertIn("active=false;", facts)
            self.assertFalse(freeze.read(home)["active"])

    def test_memory_write_lift_then_rollback_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = self._home(tmp)
            self._append_state(home, "true")

            code, out, err = self._write_state(home, "false")
            self.assertEqual(code, 0, err)
            self.assertIn("wrote shared memory: rewrite.freeze", out)
            facts = (home / "shared" / "memory" / "facts.md").read_text(encoding="utf-8")
            self.assertEqual(facts.count("rewrite.freeze —"), 2)
            self.assertFalse(freeze.read(home)["active"])
            self.assertEqual(freeze.read(home)["source"], "state")
            page_code, page_out, _ = self._page_state(home)
            self.assertEqual(page_code, 0)
            self.assertTrue(page_out.strip().startswith("active=false;"))

            # Rollback re-records the older active=true value after active=false.
            code, out, err = self._write_state(home, "true")
            self.assertEqual(code, 0, err)
            self.assertIn("wrote shared memory: rewrite.freeze", out)
            facts = (home / "shared" / "memory" / "facts.md").read_text(encoding="utf-8")
            self.assertEqual(facts.count("rewrite.freeze —"), 3)
            self.assertTrue(freeze.read(home)["active"])
            self.assertEqual(freeze.read(home)["source"], "state")
            page_code, page_out, _ = self._page_state(home)
            self.assertEqual(page_code, 0)
            self.assertTrue(page_out.strip().startswith("active=true;"))

            code, payload, err = self._has_work(home)
            self.assertEqual(code, 0)
            self.assertEqual(err, "")
            self.assertTrue(payload["rewrite_freeze"])
            self.assertEqual(payload["rewrite_freeze_source"], "state")
            self.assertTrue(payload["backlog_ready_floor_waived"])
            self.assertNotIn("backlog_ready_floor_warning", payload)
            self.assertIn("rewrite slice", payload["rewrite_freeze_next"])

            add_args = argparse.Namespace(
                home=str(home), file=None, json=True, format="json",
                id="SI-901", area="tooling", item="new row", size="S",
                gate=None, note="docs/behaviour-contract.md §6",
                allow_during_freeze=False,
            )
            add_err = io.StringIO()
            with redirect_stderr(add_err):
                add_code = cli.cmd_backlog_add(add_args)
            self.assertEqual(add_code, 1)
            self.assertIn("rewrite-phase freeze", add_err.getvalue())

            # Repeating the current value still does not append a duplicate line.
            code, _, err = self._write_state(home, "true")
            self.assertEqual(code, 0, err)
            facts = (home / "shared" / "memory" / "facts.md").read_text(encoding="utf-8")
            self.assertEqual(facts.count("rewrite.freeze —"), 3)
            self.assertTrue(freeze.read(home)["active"])

    def test_single_state_line_and_malformed_state_paths_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = self._home(tmp)
            self._append_state(home, "true")
            info = freeze.read(home)
            self.assertTrue(info["active"])
            self.assertEqual(info["source"], "state")
            code, payload, _ = self._has_work(home)
            self.assertEqual(code, 0)
            self.assertTrue(payload["rewrite_freeze"])
            self.assertEqual(payload["rewrite_freeze_source"], "state")

        with tempfile.TemporaryDirectory() as tmp:
            home = self._home(tmp)
            self._append_state(home, "false")
            self._append_state(home, "true")
            facts = home / "shared" / "memory" / "facts.md"
            facts.write_text(
                facts.read_text(encoding="utf-8")
                + "- [2026-12-22] rewrite.freeze — paused for the rewrite "
                "(from msg_17979008016207e7298)\n",
                encoding="utf-8",
            )
            code, payload, err = self._has_work(home)
            self.assertEqual(code, 2)
            self.assertFalse(payload["work"])
            self.assertIn("rewrite.freeze", payload["freeze_error"])
            self.assertIn("error: freeze:", err)
            self.assertNotIn("backlog_idle", payload)
            with self.assertRaises(freeze.FreezeError):
                freeze.active(home)

    def test_malformed_freeze_state_fails_loudly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = self._home(tmp)
            facts = home / "shared" / "memory" / "facts.md"
            facts.write_text(
                facts.read_text(encoding="utf-8")
                + "- [2026-12-22] rewrite.freeze — paused for the rewrite "
                "(from msg_17979008016207e7298)\n",
                encoding="utf-8",
            )
            code, payload, err = self._has_work(home)
            self.assertEqual(code, 2)
            self.assertFalse(payload["work"])
            self.assertIn("rewrite.freeze", payload["freeze_error"])
            self.assertIn("error: freeze:", err)
            self.assertNotIn("backlog_idle", payload)
            with self.assertRaises(freeze.FreezeError):
                freeze.active(home)

    def _set_schedule(self, home: Path, **fields) -> None:
        schedule = {
            "id": "sched_self_improvement",
            "agent": "main",
            "every": "15m",
            "enabled": True,
        }
        schedule.update(fields)
        (home / "system" / "config" / "schedules.json").write_text(
            json.dumps([schedule]), encoding="utf-8"
        )

    STATE_VALUES = {
        "true": (
            "active=true; decision=rewrite.option-c-scope-and-freeze-2026-12-22; "
            "since=2026-12-22; mode=rewrite-slices; resume=Track 4"
        ),
        "false": (
            "active=false; decision=rewrite.option-c-scope-and-freeze-2026-12-22; "
            "since=2026-12-22; mode=rewrite-slices; resume=Track 4"
        ),
    }

    def _append_state(self, home: Path, active: str, *, source: str = "cli") -> None:
        facts = home / "shared" / "memory" / "facts.md"
        facts.write_text(
            facts.read_text(encoding="utf-8")
            + f"- [2026-12-22] rewrite.freeze — {self.STATE_VALUES[active]} "
            f"(from {source})\n",
            encoding="utf-8",
        )

    def _memory_cmd(self, home: Path, **fields) -> tuple[int, str, str]:
        values = {"home": str(home), "agent": "main", "json": False}
        values.update(fields)
        args = argparse.Namespace(**values)
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.cmd_memory(args)
        return code, out.getvalue(), err.getvalue()

    def _write_state(self, home: Path, active: str) -> tuple[int, str, str]:
        return self._memory_cmd(
            home,
            memory_command="write",
            key="rewrite.freeze",
            value=self.STATE_VALUES[active],
            scope="shared",
            confidence=0.7,
            expires_at=None,
            ttl_days=None,
        )

    def _page_state(self, home: Path) -> tuple[int, str, str]:
        return self._memory_cmd(
            home, memory_command="page", key="rewrite.freeze", max_chars=300
        )

    def _lift_freeze(self, home: Path) -> None:
        facts = home / "shared" / "memory" / "facts.md"
        facts.write_text(
            facts.read_text(encoding="utf-8")
            + "- [2026-12-22] rewrite.freeze — active=false; "
            "decision=rewrite.option-c-scope-and-freeze-2026-12-22; "
            "since=2026-12-22; mode=rewrite-slices; resume=Track 4 "
            "(from msg_17979008016207e7298)\n",
            encoding="utf-8",
        )

    def test_has_work_refuses_when_cadence_is_off(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = self._home(tmp)
            self._set_schedule(home, every="1h")
            code, payload, err = self._has_work(home)
            self.assertEqual(code, 2)
            self.assertFalse(payload["work"])
            self.assertIn("expected 15m", payload["schedule_error"])
            self.assertIn("1h", payload["schedule_error"])
            self.assertIn("error: schedule:", err)
            self.assertNotIn("backlog_idle", payload)

    def test_has_work_refuses_when_schedule_is_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = self._home(tmp)
            self._set_schedule(home, enabled=False)
            code, payload, err = self._has_work(home)
            self.assertEqual(code, 2)
            self.assertFalse(payload["work"])
            self.assertIn("disabled", payload["schedule_error"])
            self.assertIn("error: schedule:", err)

    def test_has_work_reports_cadence_ok_and_frozen_floor_waiver(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = self._home(tmp)
            code, payload, _ = self._has_work(home)
            self.assertEqual(code, 0)
            self.assertTrue(payload["rewrite_freeze"])
            self.assertTrue(payload["backlog_idle"])
            self.assertEqual(payload["backlog_ready"], 1)
            self.assertEqual(payload["backlog_ready_floor"], 25)
            self.assertFalse(payload["backlog_ready_floor_ok"])
            self.assertTrue(payload["backlog_ready_floor_waived"])
            self.assertNotIn("backlog_ready_floor_warning", payload)
            self.assertEqual(payload["backlog_uncited_contract"], ["SI-001"])
            self.assertEqual(payload["backlog_uncited_contract_count"], 1)

    def test_ready_floor_waived_while_frozen(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = self._home(tmp)
            (home / "org" / "SELF-IMPROVEMENT.md").write_text(
                HEADER + "| SI-001 | tooling | x | S | pending | |\n", encoding="utf-8"
            )
            code, payload, _ = self._has_work(home)
            self.assertEqual(code, 0)
            self.assertTrue(payload["rewrite_freeze"])
            self.assertEqual(payload["backlog_ready"], 0)
            self.assertTrue(payload["backlog_ready_floor_waived"])
            self.assertNotIn("backlog_ready_floor_warning", payload)

    def test_ready_floor_below_25_is_audited_when_unfrozen(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = self._home(tmp)
            self._lift_freeze(home)
            code, payload, _ = self._has_work(home)
            self.assertEqual(code, 0)
            self.assertFalse(payload["rewrite_freeze"])
            self.assertTrue(payload["backlog_idle"])
            self.assertTrue(payload["work"])
            self.assertEqual(payload["backlog_ready"], 1)
            self.assertFalse(payload["backlog_ready_floor_ok"])
            self.assertFalse(payload["backlog_ready_floor_waived"])
            self.assertIn("below the 25-ready floor", payload["backlog_ready_floor_warning"])

    def test_ready_floor_at_25_passes_when_unfrozen(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = self._home(tmp)
            self._lift_freeze(home)
            rows = [
                f"| SI-{index:03d} | tooling | row {index} | S | ready | docs/behaviour-contract.md §6 |"
                for index in range(1, 26)
            ]
            (home / "org" / "SELF-IMPROVEMENT.md").write_text(
                HEADER + "\n".join(rows) + "\n", encoding="utf-8"
            )
            code, payload, _ = self._has_work(home)
            self.assertEqual(code, 0)
            self.assertEqual(payload["backlog_ready"], 25)
            self.assertTrue(payload["backlog_ready_floor_ok"])
            self.assertFalse(payload["backlog_ready_floor_waived"])
            self.assertNotIn("backlog_ready_floor_warning", payload)
            self.assertEqual(payload["backlog_uncited_contract"], [])

    def test_backlog_add_refuses_uncited_row(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = self._home(tmp)
            with self.assertRaises(backlog.BacklogError) as caught:
                backlog.add_item(
                    HEADER + "| SI-001 | tooling | x | S | ready | |\n",
                    "SI-002", "tooling", "new row", "S",
                )
            self.assertIn("behaviour-contract.md", str(caught.exception))
            args = argparse.Namespace(
                home=str(home), file=None, json=True, format="json",
                id="SI-999", area="tooling", item="new row", size="S",
                gate=None, note="", allow_during_freeze=True,
            )
            err = io.StringIO()
            with redirect_stderr(err):
                code = cli.cmd_backlog_add(args)
            self.assertEqual(code, 1)
            self.assertIn("behaviour-contract.md", err.getvalue())
            text = (home / "org" / "SELF-IMPROVEMENT.md").read_text(encoding="utf-8")
            self.assertNotIn("SI-999", text)

    def test_uncited_row_is_reported_by_doctor(self) -> None:
        text = HEADER + (
            "| SI-001 | tooling | uncited | S | ready | owner ops |\n"
            "| SI-002 | tooling | cited | S | ready | docs/behaviour-contract.md §8 |\n"
            "| SI-003 | tooling | done uncited | S | done 2026-12-22 | owner ops |\n"
            "| SI-004 | tooling | cited prose | S | ready | behaviour-contract.md section 6 |\n"
            "| SI-005 | tooling | bare filename | S | ready | docs/behaviour-contract.md |\n"
        )
        report = backlog.doctor(backlog.parse(text), lambda _number: None)
        uncited = [row for row in report["findings"] if row["kind"] == "missing_contract_citation"]
        self.assertEqual([row["id"] for row in uncited], ["SI-001", "SI-005"])
        self.assertIn("behaviour-contract.md", uncited[0]["message"])

    def test_tick_body_reads_the_freeze_and_dispatches_a_slice(self) -> None:
        shipped = json.loads(
            SHIPPED.with_name("schedules.json").read_text(encoding="utf-8")
        )
        schedule = next(
            item for item in shipped
            if isinstance(item, dict) and item.get("id") == "sched_self_improvement"
        )
        body = schedule["body"]
        self.assertIn("msg_17979008016207e7298", body)
        self.assertIn("rewrite slice", body)
        self.assertIn("not a runaway correction", body)
        self.assertIn("Track 4", body)
        self.assertIn("rewrite.freeze", body)
        self.assertIn("memory page --key rewrite.freeze", body)
        self.assertIn("rewrite_freeze", body)
        self.assertIn("do NOT pick `ready` rows", body)
        self.assertIn("25-`ready` floor", body)


if __name__ == "__main__":
    unittest.main()
