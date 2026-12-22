"""Tests for the optional ``refs.result_schema`` result contract (SI-239).

Run with:  python3 -m unittest system.tests.test_result_schema -v
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from agentsctl import inbox, result_guard, runner  # noqa: E402
from test_core import OrgTestCase  # noqa: E402
from test_result_guard import valid_result  # noqa: E402


class ResultSchemaTests(unittest.TestCase):
    """SI-239: optional refs.result_schema field validation."""

    SCHEMA = {"findings": "string", "rows": "array"}

    def test_schema_accepts_required_fields_plus_extra(self) -> None:
        data = valid_result(findings="ok", rows=[], extra="stays allowed")
        self.assertEqual(result_guard.schema_errors(data, self.SCHEMA), [])

    def test_missing_findings_is_named(self) -> None:
        data = valid_result(rows=[], ignored="extra")
        errors = result_guard.schema_errors(data, self.SCHEMA)
        self.assertEqual(errors, ["findings is required (missing)"])

    def test_wrong_type_is_named(self) -> None:
        data = valid_result(findings=3, rows="nope")
        errors = result_guard.schema_errors(data, self.SCHEMA)
        self.assertEqual(len(errors), 2)
        self.assertIn("findings must be a string", errors[0])
        self.assertIn("rows must be a array", errors[1])

    def test_schema_from_refs_accepts_mapping_and_rejects_malformed(self) -> None:
        self.assertEqual(
            result_guard.result_schema_from_refs({"result_schema": self.SCHEMA}),
            self.SCHEMA,
        )
        self.assertIsNone(result_guard.result_schema_from_refs({}))
        self.assertIsNone(
            result_guard.result_schema_from_refs({"result_schema": "not-a-map"})
        )
        self.assertIsNone(
            result_guard.result_schema_from_refs({"result_schema": {"x": "nope"}})
        )
        self.assertIsNone(
            result_guard.result_schema_from_refs(
                {"result_schema": {f"f{i}": "string" for i in range(13)}}
            )
        )

    def test_absent_schema_keeps_guard_bytes(self) -> None:
        data = valid_result()
        self.assertEqual(
            result_guard.schema_errors(data, result_guard.result_schema_from_refs({}) or {}), []
        )
        self.assertEqual(result_guard.validate_result(data), [])


class ResultSchemaRunTests(OrgTestCase):
    """End-to-end: schema validation, one repair, recorded rejection."""

    def _run(self, attempts, *, refs=None):
        message_id = self.enqueue(**({"refs": refs} if refs is not None else {}))
        inbox.claim(self.conn, "main", 600)
        message = self.message_row(message_id)
        prompts: list[str] = []

        def fake_execute(**kwargs):
            prompts.append(kwargs["prompt"])
            payload = attempts[min(len(prompts) - 1, len(attempts) - 1)]
            kwargs["usage_path"].write_text("{}", encoding="utf-8")
            kwargs["transcript_path"].write_text("", encoding="utf-8")
            kwargs["log_path"].write_text("", encoding="utf-8")
            kwargs["result_path"].write_text(json.dumps(payload), encoding="utf-8")
            return runner.ExecResult(
                exit_code=0, last_text="", usage={}, timed_out=False, error=None
            )

        with mock.patch.object(
            runner, "preflight_cli_binary", return_value="/bin/true"
        ), mock.patch.object(runner, "_execute_job", side_effect=fake_execute), mock.patch.object(
            runner, "_journal"
        ), mock.patch.object(runner, "_persist_memories"), mock.patch.object(
            runner, "_enqueue_actions"
        ), mock.patch.object(
            runner, "_queue_email"
        ):
            outcome = runner.run_message(
                conn=self.conn,
                settings=self.settings,
                org=self.org,
                message=message,
                mailbox=self.mailbox,
            )
        run = self.conn.execute(
            "SELECT * FROM runs WHERE id = ?", (outcome.run_id,)
        ).fetchone()
        audits = [
            row["action"]
            for row in self.conn.execute(
                "SELECT action FROM audit WHERE target = ? ORDER BY id", (outcome.run_id,)
            )
        ]
        return outcome, run, audits, prompts, self.message_row(message_id)

    def test_schema_accepts_result_with_extra_field(self) -> None:
        payload = valid_result(findings="ok", rows=[], extra="allowed")
        outcome, run, audits, prompts, _ = self._run(
            [payload], refs={"result_schema": {"findings": "string", "rows": "array"}}
        )
        self.assertEqual(outcome.status, "done")
        self.assertEqual(len(prompts), 1)
        self.assertIn("run.result_schema", audits)
        self.assertNotIn("run.result_guard", audits)
        self.assertNotIn("run.result_rejected", audits)

    def test_schema_missing_findings_repairs_once(self) -> None:
        bad = valid_result(rows=[])
        good = valid_result(findings="ok", rows=[])
        outcome, run, audits, prompts, _ = self._run(
            [bad, good], refs={"result_schema": {"findings": "string", "rows": "array"}}
        )
        self.assertEqual(outcome.status, "done")
        self.assertEqual(len(prompts), 2)
        self.assertIn("findings is required (missing)", prompts[1])
        self.assertIn("run.result_guard", audits)
        self.assertIn("run.result_schema", audits)
        self.assertNotIn("run.result_rejected", audits)

    def test_schema_still_invalid_after_repair_is_rejected(self) -> None:
        outcome, run, audits, prompts, row = self._run(
            [valid_result(rows=[])], refs={"result_schema": {"findings": "string"}}
        )
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(len(prompts), 2)
        self.assertIn("run.result_rejected", audits)
        self.assertIn("findings is required", json.loads(run["result_json"])["summary"])
        self.assertIn("findings is required", run["error"])
        rejected = self.conn.execute(
            "SELECT detail_json FROM audit WHERE target = ? AND action = 'run.result_rejected'",
            (outcome.run_id,),
        ).fetchone()
        self.assertIn("result_schema", rejected["detail_json"])

    def test_absent_schema_result_is_byte_identical(self) -> None:
        payload = valid_result()
        outcome, run, audits, prompts, _ = self._run([payload])
        self.assertEqual(outcome.status, "done")
        self.assertEqual(len(prompts), 1)
        self.assertNotIn("run.result_schema", audits)
        self.assertEqual(json.loads(run["result_json"])["summary"], "shipped the thing")
