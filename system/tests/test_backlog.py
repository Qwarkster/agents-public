"""Tests for the SI-201 missing Verify module backlog doctor."""

from __future__ import annotations

import argparse
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import backlog, cli  # noqa: E402

HEADER = "## Backlog\n\n| ID | Area | Item | Size | Status | Notes |\n|---|---|---|---|---|---|\n"


def _row(item_id: str, status: str, notes: str, item: str = "test row") -> str:
    return f"| {item_id} | tooling | {item} | S | {status} | {notes} |\n"


def _write_contract(home: Path, extra: str = "") -> None:
    path = home / "docs" / "behaviour-contract.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    headings = "".join(f"## {number}. Section {number}\n\n" for number in range(1, 17))
    path.write_text("# contract\n\n" + headings + extra, encoding="utf-8")


class MissingVerifyModuleTests(unittest.TestCase):
    def _home(self, tmp: str) -> Path:
        home = Path(tmp)
        _write_contract(home)
        (home / "system" / "tests").mkdir(parents=True)
        (home / "system" / "tests" / "test_exists.py").write_text("", encoding="utf-8")
        return home

    def test_verify_modules_parses_unittest_commands(self) -> None:
        notes = (
            "docs/behaviour-contract.md §6. owner ops. Verify: `python3 -m unittest system.tests.test_core "
            "system.tests.test_tools_recipes -v`. Residual: no cluster adopted."
        )
        self.assertEqual(
            backlog.verify_modules(notes),
            ["system.tests.test_core", "system.tests.test_tools_recipes"],
        )
        self.assertEqual(
            backlog.verify_modules(
                "Verify: run a task; `python3 -m unittest system.tests.test_runner_binary_preflight` "
                "Nearest SI-067"
            ),
            ["system.tests.test_runner_binary_preflight"],
        )
        self.assertEqual(backlog.verify_modules("owner ops. Accept: something"), [])
        self.assertEqual(backlog.verify_modules(""), [])

    def test_ready_row_with_missing_module_is_listed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = self._home(tmp)
            text = HEADER + _row(
                "SI-301",
                "ready",
                "docs/behaviour-contract.md §6. owner ops. Verify: python3 -m unittest system.tests.test_missing_module",
            )
            items = backlog.parse(text)
            report = backlog.doctor(items, lambda _number: None, home=home)
            self.assertEqual([row["id"] for row in report["findings"]], ["SI-301"])
            finding = report["findings"][0]
            self.assertEqual(finding["kind"], "ready_missing_verify")
            self.assertEqual(finding["module"], "system.tests.test_missing_module")
            self.assertEqual(finding["modules"], ["system.tests.test_missing_module"])
            self.assertIn("SI-301", finding["message"])
            self.assertIn("system.tests.test_missing_module", finding["message"])

    def test_quiet_when_all_verify_modules_resolve(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = self._home(tmp)
            text = HEADER + _row(
                "SI-302",
                "ready",
                "docs/behaviour-contract.md §6. owner ops. Verify: `python3 -m unittest system.tests.test_exists`",
            )
            report = backlog.doctor(backlog.parse(text), lambda _number: None, home=home)
            self.assertEqual(report["findings"], [])

    def test_only_ready_rows_are_checked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = self._home(tmp)
            notes = "docs/behaviour-contract.md §6. owner ops. Verify: python3 -m unittest system.tests.test_missing_module"
            text = HEADER + (
                _row("SI-303", "pending", notes, "pending row")
                + _row("SI-304", "in_progress", notes, "running row")
                + _row("SI-305", "done 2026-12-19", notes, "finished row")
                + _row("SI-306", "blocked", notes, "blocked row")
            )
            report = backlog.doctor(backlog.parse(text), lambda _number: None, home=home)
            self.assertEqual(report["findings"], [])

    def test_multiple_modules_lists_only_the_missing_ones(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = self._home(tmp)
            text = HEADER + _row(
                "SI-307",
                "ready",
                "docs/behaviour-contract.md §6. owner ops. Verify: `python3 -m unittest system.tests.test_exists "
                "system.tests.test_missing` -> Ran 1 test OK",
            )
            report = backlog.doctor(backlog.parse(text), lambda _number: None, home=home)
            self.assertEqual(
                [row["modules"] for row in report["findings"]],
                [["system.tests.test_missing"]],
            )

    def test_doctor_is_read_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = self._home(tmp)
            path = home / "org" / "SELF-IMPROVEMENT.md"
            path.parent.mkdir(parents=True)
            text = HEADER + _row(
                "SI-308",
                "ready",
                "docs/behaviour-contract.md §6. owner ops. Verify: python3 -m unittest system.tests.test_missing_module",
            )
            path.write_text(text, encoding="utf-8")
            report = backlog.doctor(
                backlog.parse(path.read_text(encoding="utf-8")),
                lambda _number: None,
                home=home,
            )
            self.assertEqual(len(report["findings"]), 1)
            self.assertEqual(path.read_text(encoding="utf-8"), text)

    def test_cli_quiet_exit_zero_and_missing_finding(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = self._home(tmp)
            path = home / "org" / "SELF-IMPROVEMENT.md"
            path.parent.mkdir(parents=True)
            clean = HEADER + _row(
                "SI-309",
                "ready",
                "docs/behaviour-contract.md §6. owner ops. Verify: python3 -m unittest system.tests.test_exists",
            )
            path.write_text(clean, encoding="utf-8")
            args = argparse.Namespace(home=str(home), file=None, json=True, format="json")
            buffer = io.StringIO()
            with mock.patch.object(cli, "_gh_pr_state", return_value=None):
                with redirect_stdout(buffer):
                    self.assertEqual(cli.cmd_backlog_doctor(args), 0)
            payload = json.loads(buffer.getvalue())
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["findings"], [])
            self.assertEqual(path.read_text(encoding="utf-8"), clean)

            missing = HEADER + _row(
                "SI-310",
                "ready",
                "docs/behaviour-contract.md §6. owner ops. Verify: python3 -m unittest system.tests.test_missing_module",
            )
            path.write_text(missing, encoding="utf-8")
            buffer = io.StringIO()
            with mock.patch.object(cli, "_gh_pr_state", return_value=None):
                with redirect_stdout(buffer):
                    self.assertEqual(cli.cmd_backlog_doctor(args), 1)
            payload = json.loads(buffer.getvalue())
            self.assertFalse(payload["ok"])
            self.assertEqual([row["id"] for row in payload["findings"]], ["SI-310"])

class BacklogConflictGuardTests(unittest.TestCase):
    """Conflict markers, duplicate ids and a stale checkout fail loudly."""

    def _conflicted(self) -> str:
        return HEADER + (
            "<<<<<<< Updated upstream\n"
            + _row("SI-001", "done 2026-12-21", "owner ops")
            + "=======\n"
            + _row("SI-001", "in_progress", "owner ops")
            + ">>>>>>> Stashed changes\n"
            + _row("SI-002", "ready", "owner ops")
        )

    def test_parse_rejects_conflict_markers_and_duplicate_ids(self) -> None:
        with self.assertRaises(backlog.BacklogConflictError) as caught:
            backlog.parse(self._conflicted())
        message = str(caught.exception)
        self.assertIn("conflict marker", message)
        self.assertIn("duplicate id SI-001 (2 rows)", message)
        with self.assertRaises(backlog.BacklogError):
            backlog.set_status(self._conflicted(), "SI-002", "done")
        with self.assertRaises(backlog.BacklogError):
            backlog.add_item(self._conflicted(), "SI-999", "tooling", "new row", "S")

    def test_parse_rejects_duplicate_ids_without_markers(self) -> None:
        text = HEADER + _row("SI-001", "ready", "owner ops") + _row("SI-001", "done 2026-12-21", "owner ops")
        with self.assertRaises(backlog.BacklogConflictError) as caught:
            backlog.parse(text)
        self.assertIn("duplicate id SI-001", str(caught.exception))

    def test_parse_accepts_clean_backlog(self) -> None:
        items = backlog.parse(HEADER + _row("SI-001", "ready", "owner ops"))
        self.assertEqual([item["id"] for item in items], ["SI-001"])

    def test_stale_ref_reports_origin_main_ahead(self) -> None:
        completed = mock.Mock(returncode=0, stdout="2\n", stderr="")
        with mock.patch.object(backlog.subprocess, "run", return_value=completed) as run:
            message = backlog.stale_ref(Path("/tmp"))
        self.assertIn("2 commit(s) behind origin/main", message)
        self.assertIn("agentsctl update", message)
        self.assertIn("org/SELF-IMPROVEMENT.md", run.call_args.args[0])

    def test_stale_ref_quiet_when_fresh_or_not_git(self) -> None:
        for completed in (
            mock.Mock(returncode=0, stdout="0\n", stderr=""),
            mock.Mock(returncode=128, stdout="", stderr="not a git repository"),
        ):
            with mock.patch.object(backlog.subprocess, "run", return_value=completed):
                self.assertIsNone(backlog.stale_ref(Path("/tmp")))
        with mock.patch.object(backlog.subprocess, "run", side_effect=OSError("no git")):
            self.assertIsNone(backlog.stale_ref(Path("/tmp")))

    def test_cli_list_and_doctor_fail_visibly_on_conflicted_backlog(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "org" / "SELF-IMPROVEMENT.md"
            path.parent.mkdir(parents=True)
            path.write_text(self._conflicted(), encoding="utf-8")

            list_args = argparse.Namespace(file=str(path), status=None, format="table", json=False)
            err = io.StringIO()
            with redirect_stdout(io.StringIO()), redirect_stderr(err):
                code = cli.cmd_backlog(list_args)
            self.assertEqual(code, 2)
            self.assertIn("error: backlog:", err.getvalue())
            self.assertIn("conflict marker", err.getvalue())

            doctor_args = argparse.Namespace(home=tmp, file=str(path), json=True, format="json")
            buffer, err = io.StringIO(), io.StringIO()
            with redirect_stdout(buffer), redirect_stderr(err):
                code = cli.cmd_backlog_doctor(doctor_args)
            self.assertEqual(code, 2)
            payload = json.loads(buffer.getvalue())
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["findings"], [])
            self.assertIn("conflict marker", payload["error"])


class ReadyRestaffTests(unittest.TestCase):
    """backlog set-status --state ready re-staffs an existing ready row in place."""

    def _sample(self) -> str:
        return HEADER + (
            _row("SI-001", "ready", "owner ops; source researcher.md")
            + _row("SI-002", "pending", "owner implementer; parked")
            + _row("SI-003", "done 2026-12-20", "owner generalist")
        )

    def test_set_status_ready_rewrites_only_the_row(self) -> None:
        source = self._sample().replace("\n", "\r\n")
        updated = backlog.set_status(
            source, "SI-002", "ready",
            note="owner implementer; docs/behaviour-contract.md §6",
        )
        self.assertEqual(updated.count("\r\n"), source.count("\r\n"))
        before = source.splitlines()
        after = updated.splitlines()
        self.assertEqual(len(before), len(after))
        self.assertEqual(before[:5], after[:5])
        self.assertEqual(before[6:], after[6:])
        self.assertEqual(
            after[5],
            "| SI-002 | tooling | test row | S | ready | owner implementer; docs/behaviour-contract.md §6 |",
        )
        item = [row for row in backlog.parse(updated) if row["id"] == "SI-002"][0]
        self.assertEqual((item["state"], item["status"]), ("ready", "ready"))

    def test_cli_set_status_ready_json_returns_updated_row(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "org" / "SELF-IMPROVEMENT.md"
            path.parent.mkdir(parents=True)
            path.write_text(self._sample(), encoding="utf-8")
            args = argparse.Namespace(
                home=tmp, file=None, id="SI-001", state="ready",
                note="owner ops; docs/behaviour-contract.md §6", json=True,
            )
            buffer = io.StringIO()
            with mock.patch("sys.stdout", buffer):
                self.assertEqual(cli.cmd_backlog_set_status(args), 0)
            payload = json.loads(buffer.getvalue())
            self.assertEqual(payload["item"]["id"], "SI-001")
            self.assertEqual((payload["item"]["state"], payload["item"]["status"]), ("ready", "ready"))
            self.assertEqual(payload["item"]["notes"], "owner ops; docs/behaviour-contract.md §6")
            saved = path.read_text(encoding="utf-8")
            self.assertEqual(backlog.parse(saved)[0]["state"], "ready")

    def test_set_status_unknown_states_still_rejected(self) -> None:
        for state in ("gated", "bogus"):
            with self.assertRaises(backlog.BacklogError) as caught:
                backlog.set_status(self._sample(), "SI-001", state)
            self.assertIn("choose from", str(caught.exception))
            self.assertIn("ready", str(caught.exception))



class ContractCitationValidationTests(unittest.TestCase):
    """Citations must name a section that exists in docs/behaviour-contract.md."""

    BASE = HEADER + _row("SI-001", "ready", "docs/behaviour-contract.md §6")

    def test_add_item_rejects_fabricated_section_with_valid_range(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            _write_contract(home)
            with self.assertRaises(backlog.BacklogError) as caught:
                backlog.add_item(
                    self.BASE,
                    "SI-002",
                    "tooling",
                    "new row",
                    "S",
                    note="docs/behaviour-contract.md §99",
                    home=home,
                )
            message = str(caught.exception)
            self.assertIn("SI-002", message)
            self.assertIn("§99", message)
            self.assertIn("§1-§16", message)

    def test_add_item_accepts_valid_section(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            _write_contract(home)
            updated = backlog.add_item(
                self.BASE,
                "SI-003",
                "tooling",
                "new row",
                "S",
                note="docs/behaviour-contract.md §6",
                home=home,
            )
            self.assertIn("| SI-003 |", updated)

    def test_add_item_fails_closed_when_contract_unreadable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            with self.assertRaises(backlog.BacklogError) as caught:
                backlog.add_item(
                    self.BASE,
                    "SI-004",
                    "tooling",
                    "new row",
                    "S",
                    note="docs/behaviour-contract.md §6",
                    home=home,
                )
            self.assertIn("cannot be validated", str(caught.exception))

    def test_add_item_requires_heading_for_dotted_section(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            _write_contract(home)
            with self.assertRaises(backlog.BacklogError):
                backlog.add_item(
                    self.BASE,
                    "SI-005",
                    "tooling",
                    "new row",
                    "S",
                    note="docs/behaviour-contract.md §6.1",
                    home=home,
                )
            _write_contract(home, extra="### 6.1. Detail\n\n")
            updated = backlog.add_item(
                self.BASE,
                "SI-006",
                "tooling",
                "new row",
                "S",
                note="docs/behaviour-contract.md §6.1",
                home=home,
            )
            self.assertIn("| SI-006 |", updated)

    def test_doctor_flags_invalid_citation_and_keeps_valid_rows_clean(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            _write_contract(home)
            text = HEADER + (
                _row("SI-101", "ready", "docs/behaviour-contract.md §99", "bad citation")
                + _row("SI-102", "ready", "docs/behaviour-contract.md §6", "valid citation")
                + _row("SI-103", "pending", "behaviour-contract.md section 8", "another valid")
                + _row("SI-104", "done 2026-12-30", "docs/behaviour-contract.md §99", "closed row")
            )
            report = backlog.doctor(backlog.parse(text), lambda _number: None, home=home)
            self.assertEqual(
                [(row["id"], row["kind"]) for row in report["findings"]],
                [("SI-101", "invalid_contract_citation")],
            )
            finding = report["findings"][0]
            self.assertEqual(finding["section"], "99")
            self.assertIn("§99", finding["message"])
            self.assertIn("§1-§16", finding["message"])

    def test_doctor_fails_closed_when_contract_unreadable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            report = backlog.doctor(backlog.parse(self.BASE), lambda _number: None, home=home)
            self.assertEqual(
                [(row["id"], row["kind"]) for row in report["findings"]],
                [("SI-001", "invalid_contract_citation")],
            )
            self.assertIn("could not be read", report["findings"][0]["message"])

    def test_doctor_keeps_missing_citation_distinct_from_invalid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            _write_contract(home)
            text = HEADER + (
                _row("SI-201", "ready", "owner ops", "uncited row")
                + _row("SI-202", "ready", "docs/behaviour-contract.md §99", "bad citation")
            )
            report = backlog.doctor(backlog.parse(text), lambda _number: None, home=home)
            self.assertEqual(
                sorted((row["id"], row["kind"]) for row in report["findings"]),
                [
                    ("SI-201", "missing_contract_citation"),
                    ("SI-202", "invalid_contract_citation"),
                ],
            )


if __name__ == "__main__":
    unittest.main()
