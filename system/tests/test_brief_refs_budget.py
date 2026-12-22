"""SI-053 brief-by-reference and SI-055 delegation budget guard.

Run with:  python3 -m unittest system.tests.test_brief_refs_budget -v
The SI-049 claim regression is the existing system.tests.test_claims.
"""

from __future__ import annotations

import argparse
import inspect
import io
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
for _ambient in [key for key in os.environ if key.startswith("AGENTS_")]:
    del os.environ[_ambient]

from agentsctl import briefs, cli, delegation_budget, inbox  # noqa: E402

BLOCK = "# Delegation contract\n\n" + "\n".join(
    f"- rule {index}: do the named thing carefully and report it." for index in range(1, 9)
)
QUESTIONS = "Questions:\n- which branch should I use?"


class BriefTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        (self.dir / "demo.md").write_text(BLOCK, encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_known_block_shrinks_and_keeps_key(self):
        body = "Do the work.\n\n" + BLOCK + "\n\n" + QUESTIONS
        new, used = briefs.apply(body, self.dir)
        self.assertEqual(used, ["demo"])
        self.assertIn("[brief: demo]", new)
        self.assertLessEqual(len(new), len(body) * 0.5, "handoff must shrink >=50%")
        self.assertIn("which branch", new, "questions are never replaced")
        self.assertEqual(briefs.get("demo", self.dir).strip("\n"), BLOCK)

    def test_question_message_is_never_rewritten(self):
        body = BLOCK
        new, used = briefs.apply(body, self.dir, "question")
        self.assertEqual((new, used), (body, []))

    def test_unknown_key_fails_loudly(self):
        with self.assertRaises(briefs.BriefError):
            briefs.get("nope", self.dir)
        args = argparse.Namespace(key="nope", max_bytes=None, json=False)
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            code = cli.cmd_brief(args)
        self.assertEqual(code, 2)
        self.assertIn("unknown brief", stderr.getvalue())

    def test_over_max_bytes_does_not_truncate(self):
        with self.assertRaises(briefs.BriefError):
            briefs.get("demo", self.dir, max_bytes=10)

    def test_enqueue_path_applies_briefs(self):
        self.assertIn("brief_dir", inspect.signature(inbox.enqueue).parameters)
        self.assertIn("briefs.apply", inspect.getsource(inbox.enqueue))


class BudgetTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.execute(
            "CREATE TABLE runs(agent TEXT, started_at TEXT, input_tokens INT, output_tokens INT)"
        )
        # Inside the rolling window the budget guard reads, not a fixed date.
        recent = (datetime.now(timezone.utc) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        for _ in range(5):
            self.conn.execute(
                "INSERT INTO runs VALUES('worker', ?, 800, 200)", (recent,)
            )

    def tearDown(self):
        self.conn.close()

    def cfg(self, **over):
        base = {
            "enabled": True,
            "window_days": 7,
            "max_tokens_per_window": 1_000_000,
            "max_child_tokens": 5_000,
            "tier_factors": {"default": 1.0, "cheap": 0.6},
        }
        base.update(over)
        return base

    def test_estimate_tracks_medians_within_20pct(self):
        est = delegation_budget.estimate(self.conn, "worker", "x" * 400, cfg=self.cfg())
        # median 1000 tokens + 100 prompt tokens per run.
        self.assertEqual(est["median_tokens"], 1000)
        self.assertEqual(est["prompt_tokens"], 100)
        self.assertLessEqual(abs(est["tokens"] - 1100), 1100 * 0.2)

    def test_cheap_tier_scales_estimate(self):
        cheap = delegation_budget.estimate(
            self.conn, "worker", "x" * 400, tier="cheap", cfg=self.cfg()
        )
        self.assertEqual(cheap["tokens"], 660)

    def test_over_budget_rejected_with_reason_and_no_rows(self):
        before = self.conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
        est = delegation_budget.estimate(self.conn, "lead", "x" * 400, cfg=self.cfg())
        verdict = delegation_budget.verdict(
            self.conn, "lead", est, self.cfg(max_child_tokens=10)
        )
        self.assertFalse(verdict["allowed"])
        self.assertEqual(verdict["reason"], "budget")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0], before)
        tables = {row[0] for row in self.conn.execute("SELECT name FROM sqlite_master")}
        self.assertNotIn("messages", tables, "a rejected delegation writes no row")

    def test_under_cap_is_allowed(self):
        est = delegation_budget.estimate(self.conn, "lead", "x" * 400, cfg=self.cfg())
        verdict = delegation_budget.verdict(self.conn, "lead", est, self.cfg())
        self.assertTrue(verdict["allowed"])
        self.assertEqual(verdict["reason"], "")

    def test_disabled_policy_is_advisory(self):
        est = delegation_budget.estimate(self.conn, "lead", "x" * 400, cfg=self.cfg())
        verdict = delegation_budget.verdict(
            self.conn, "lead", est, self.cfg(enabled=False, max_child_tokens=1)
        )
        self.assertTrue(verdict["allowed"])
        self.assertFalse(verdict["enforced"])

    def test_shipped_policy_is_enabled_with_generous_caps(self):
        shipped = delegation_budget.policy()
        self.assertTrue(shipped["enabled"])
        self.assertGreaterEqual(shipped["max_child_tokens"], 1_000_000)


if __name__ == "__main__":
    unittest.main()
