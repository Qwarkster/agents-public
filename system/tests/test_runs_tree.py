"""SI-167: ``agentsctl runs tree <root_id>`` lists one root's runs and totals.

Run with:  python3 -m unittest system.tests.test_runs_tree -v
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
for _ambient in [key for key in os.environ if key.startswith("AGENTS_")]:
    del os.environ[_ambient]

from agentsctl import cli, db, metrics  # noqa: E402
from agentsctl.config import Settings  # noqa: E402

ROOT_ID = "msg_root"
CHILD_1 = "msg_child_1"
CHILD_2 = "msg_child_2"
RUN_IDS = ["run_a", "run_b", "run_c", "run_d", "run_e"]
STARTED = [
    "2026-11-28T03:00:00.000Z",
    "2026-11-28T03:01:00.000Z",
    "2026-11-28T03:02:00.000Z",
    "2026-11-28T03:03:00.000Z",
    "2026-11-28T03:04:00.000Z",
]


class RunsTreeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.add_message(ROOT_ID, ROOT_ID, None, "2026-11-28T02:59:00.000Z")
        self.add_message(CHILD_1, ROOT_ID, ROOT_ID, "2026-11-28T03:01:00.000Z")
        self.add_message(CHILD_2, ROOT_ID, CHILD_1, "2026-11-28T03:03:00.000Z")
        self.add_run(RUN_IDS[0], ROOT_ID, "ops", "completed", None, 100, 10)
        self.add_run(RUN_IDS[1], ROOT_ID, "ops", "failed", "provider rate limit", 200, 20)
        self.add_run(
            RUN_IDS[2], CHILD_1, "implementer", "completed", None, 300, 30
        )
        self.add_run(RUN_IDS[3], CHILD_1, "implementer", "failed", "loop guard", 400, 40)
        self.add_run(RUN_IDS[4], CHILD_2, "ops", "completed", None, 500, 50)
        self.conn.commit()

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def add_message(
        self, message_id: str, root_id: str, reply_to: str | None, created_at: str
    ) -> None:
        self.conn.execute(
            "INSERT INTO messages(id, root_id, reply_to, sender, recipient, type,"
            " subject, created_at, updated_at) VALUES (?, ?, ?, 'main', 'ops',"
            " 'task', 'SI-167 fixture', ?, ?)",
            (message_id, root_id, reply_to, created_at, created_at),
        )

    def add_run(
        self,
        run_id: str,
        message_id: str,
        agent: str,
        status: str,
        error: str | None,
        input_tokens: int,
        output_tokens: int,
    ) -> None:
        tokens = {"inputTokens": input_tokens, "outputTokens": output_tokens}
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, status, tokens_json, error,"
            " started_at, ended_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                run_id,
                message_id,
                agent,
                status,
                json.dumps(tokens),
                error,
                STARTED[RUN_IDS.index(run_id)],
                STARTED[RUN_IDS.index(run_id)],
            ),
        )

    def tree(self, root_id: str = ROOT_ID, *extra: str):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--home", str(self.home), "runs", "tree", root_id, *extra])
        return code, out.getvalue(), err.getvalue()

    def test_fixture_root_lists_five_runs_once_in_order_with_totals(self) -> None:
        code, out, err = self.tree()
        self.assertEqual(code, 0, err)
        positions = [out.index(run_id) for run_id in RUN_IDS]
        self.assertEqual(positions, sorted(positions))
        for run_id in RUN_IDS:
            self.assertEqual(out.count(run_id), 1, run_id)
        self.assertIn("messages=3", out)
        self.assertIn("runs=5", out)
        self.assertIn("failed=2", out)
        self.assertIn("provider=1", out)
        self.assertIn("loop_guard=1", out)

    def test_json_emits_same_fields_and_root_totals(self) -> None:
        code, out, err = self.tree(ROOT_ID, "--json")
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["root_id"], ROOT_ID)
        self.assertEqual(payload["messages"], 3)
        self.assertEqual([item["id"] for item in payload["runs"]], RUN_IDS)
        expected_keys = {
            "id",
            "message_id",
            "agent",
            "state",
            "tokens",
            "est_usd",
            "failure_class",
        }
        self.assertTrue(expected_keys <= set(payload["runs"][0]))
        self.assertEqual(payload["runs"][0]["agent"], "ops")
        self.assertEqual(payload["runs"][0]["state"], "completed")
        self.assertIsNone(payload["runs"][0]["failure_class"])
        self.assertEqual(payload["runs"][1]["state"], "failed")
        self.assertEqual(payload["runs"][1]["failure_class"], "provider")
        self.assertEqual(payload["runs"][2]["agent"], "implementer")
        self.assertEqual(payload["runs"][3]["failure_class"], "loop_guard")
        self.assertEqual(
            payload["totals"],
            {
                "messages": 3,
                "runs": 5,
                "tokens": 1650,
                "input_tokens": 1500,
                "output_tokens": 150,
                "est_usd": payload["totals"]["est_usd"],
                "failed": 2,
                "by_state": {"completed": 3, "failed": 2},
                "by_failure_class": {"loop_guard": 1, "provider": 1},
            },
        )
        expected_usd = 0.0
        for item, (input_tokens, output_tokens) in zip(
            payload["runs"],
            [(100, 10), (200, 20), (300, 30), (400, 40), (500, 50)],
        ):
            self.assertEqual(item["tokens"], input_tokens + output_tokens)
            usage = {"inputTokens": input_tokens, "outputTokens": output_tokens}
            expected_usd += metrics.usage_cost(
                usage, basis=metrics.cost_basis(item["started_at"])
            )["usd"]
        self.assertAlmostEqual(payload["totals"]["est_usd"], round(expected_usd, 6))
        self.assertEqual(
            [item["state"] for item in payload["runs"]],
            ["completed", "failed", "completed", "failed", "completed"],
        )

    def test_text_order_matches_json_order(self) -> None:
        code, text, err = self.tree()
        self.assertEqual(code, 0, err)
        code, raw, err = self.tree(ROOT_ID, "--json")
        self.assertEqual(code, 0, err)
        payload = json.loads(raw)
        positions = [text.index(item["id"]) for item in payload["runs"]]
        self.assertEqual(positions, sorted(positions))

    def test_unknown_root_exits_one_without_traceback(self) -> None:
        code, out, err = self.tree("msg_missing")
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("no root found for msg_missing", err)
        self.assertNotIn("Traceback", err)

    def test_runs_explain_still_works(self) -> None:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(
                ["--home", str(self.home), "runs", "explain", RUN_IDS[0]]
            )
        self.assertEqual(code, 0, err.getvalue())
        self.assertIn("run.start", out.getvalue())


if __name__ == "__main__":
    unittest.main()
