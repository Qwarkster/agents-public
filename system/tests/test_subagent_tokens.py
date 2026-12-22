"""SI-124: split subagent usage from the parent in metrics and the run trace."""

from __future__ import annotations

import json
import unittest
from datetime import timedelta

from system.agentsctl import db, metrics, runner


def _usage(input_tokens: int, output_tokens: int) -> dict:
    return {
        "inputTokens": input_tokens,
        "outputTokens": output_tokens,
        "cacheReadTokens": 0,
        "cacheWriteTokens": 0,
        "reasoningTokens": 0,
    }


def _usage_file(parent: tuple[int, int], child: tuple[int, int]) -> dict:
    return {
        "totalNanoAiu": 0,
        "modelMetrics": {
            "m": {"usage": _usage(parent[0] + child[0], parent[1] + child[1])}
        },
        "agentMetrics": {
            "main": {
                "totalNanoAiu": 0,
                "modelMetrics": {"m": {"usage": _usage(*parent)}},
            },
            "researcher": {
                "totalNanoAiu": 0,
                "modelMetrics": {"m": {"usage": _usage(*child)}},
            },
        },
    }


class SummariseUsageTests(unittest.TestCase):
    def test_agent_metrics_become_a_per_agent_split(self) -> None:
        tokens = runner._summarise_usage(_usage_file((100, 10), (40, 4)))
        self.assertEqual(140, tokens["inputTokens"])
        self.assertEqual(14, tokens["outputTokens"])
        self.assertEqual(40, tokens["agents"]["researcher"]["inputTokens"])
        self.assertEqual(4, tokens["agents"]["researcher"]["outputTokens"])
        self.assertEqual(100, tokens["agents"]["main"]["inputTokens"])

    def test_no_agent_metrics_keeps_the_old_shape(self) -> None:
        tokens = runner._summarise_usage({"modelMetrics": {"m": {"usage": _usage(5, 1)}}})
        self.assertNotIn("agents", tokens)


class SubagentSplitTests(unittest.TestCase):
    def test_parent_part_is_total_minus_children(self) -> None:
        tokens = {
            **_usage(140, 14),
            "agents": {"main": _usage(100, 10), "researcher": _usage(40, 4)},
        }
        own, children = metrics.subagent_split(tokens)
        self.assertEqual(100, own["input"])
        self.assertEqual(10, own["output"])
        self.assertEqual(40, children["researcher"]["input"])
        self.assertEqual(4, children["researcher"]["output"])

    def test_no_main_key_splits_nothing(self) -> None:
        tokens = {**_usage(140, 14), "agents": {"researcher": _usage(40, 4)}}
        own, children = metrics.subagent_split(tokens)
        self.assertEqual(140, own["input"])
        self.assertEqual({}, children)


class SnapshotSubagentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = db.connect(":memory:", timeout=1)
        db.init_db(self.conn)
        stamp = db.iso(db.utcnow() - timedelta(hours=1))
        self.conn.execute(
            "INSERT INTO messages (id, root_id, sender, recipient, type, state,"
            " subject, created_at, updated_at)"
            " VALUES ('msg_fixture', 'msg_fixture', 'pm', 'ops', 'task', 'done',"
            " 'fixture', ?, ?)",
            (stamp, stamp),
        )
        self.conn.execute(
            "INSERT INTO runs (id, message_id, agent, status, tokens_json, started_at)"
            " VALUES ('run_fixture', 'msg_fixture', 'ops', 'completed', ?, ?)",
            (
                json.dumps(
                    {
                        **_usage(140, 14),
                        "agents": {"main": _usage(100, 10), "researcher": _usage(40, 4)},
                    }
                ),
                stamp,
            ),
        )
        self.conn.execute(
            "INSERT INTO agents (name, role, state, updated_at)"
            " VALUES ('ops', 'engine', 'idle', ?)",
            (stamp,),
        )

    def tearDown(self) -> None:
        self.conn.close()

    def test_snapshot_reports_child_tokens_under_the_child(self) -> None:
        data = metrics.snapshot(self.conn, days=7)
        bucket = next(item for item in data["agents"] if item["name"] == "ops")
        self.assertEqual(100, bucket["input_tokens"])
        self.assertEqual(10, bucket["output_tokens"])
        self.assertEqual(40, bucket["subagents"]["researcher"]["input_tokens"])
        self.assertEqual(4, bucket["subagents"]["researcher"]["output_tokens"])


if __name__ == "__main__":
    unittest.main()
