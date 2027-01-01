"""Denial metrics and per-rule hints (SI-099).

``agentsctl metrics`` gains a top-level ``denials`` block: ``total`` plus
``by_rule`` counts of ``tool.denied`` rows over the same 7d window as
``failures``, grouped by the stable rule id the guard emits. A guard rule may
also carry an optional ``hint`` in ``tool_guards.hints``; it is appended to the
deny reason as ``<reason> (hint: ...)`` and a rule without one emits exactly
the pre-SI-099 reason.

Run with:  python3 -m unittest system.tests.test_metrics -v
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

SYSTEM = Path(__file__).resolve().parents[1]
ROOT = SYSTEM.parent
sys.path.insert(0, str(SYSTEM))

from agentsctl import cli, db, hooks, metrics, runner  # noqa: E402
from agentsctl.config import Settings  # noqa: E402

GUARD = ROOT / "system" / "hooks" / "guard-tool.py"

FIXED_NOW = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)

FORCE_PUSH_REASON = (
    "force-push is forbidden: it can rewrite a shared branch; any --force,"
    " --force-with-lease, -f or a leading '+' force refspec such as"
    " +HEAD:refs/heads/x is denied. Use a merge commit instead:"
    " `git merge origin/main` into your branch and push without force"
    " (shared memory key org.force-push-forbidden-use-merge-commit)"
)


def _org_root_reason(root: str, subcommand: str = "commit") -> str:
    return (
        f"git {subcommand} is forbidden in the org root ({root});"
        " create a private worktree with `./agentsctl worktree private` first"
    )


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE runs (id TEXT PRIMARY KEY, message_id TEXT, agent TEXT,"
        " project TEXT, status TEXT, started_at TEXT, ended_at TEXT,"
        " tokens_json TEXT, credits REAL, error TEXT)"
    )
    conn.execute(
        "CREATE TABLE events (run_id TEXT, seq INTEGER, ts TEXT, type TEXT,"
        " agent_id TEXT, payload TEXT)"
    )
    return conn


def _run(
    conn, run_id, *, status="completed", minutes_ago=60, error=None, agent="main"
) -> None:
    started = FIXED_NOW - timedelta(minutes=minutes_ago)
    conn.execute(
        "INSERT INTO runs (id, message_id, agent, project, status, started_at,"
        " ended_at, tokens_json, credits, error) VALUES (?, ?, ?, 'demo', ?, ?, ?, '{}', 0, ?)",
        (run_id, f"msg_{run_id}", agent, status, db.iso(started), db.iso(started), error),
    )


def _event(conn, run_id, seq, event_type, data, *, minutes_ago=60) -> None:
    ts = db.iso(FIXED_NOW - timedelta(minutes=minutes_ago))
    payload = json.dumps({"type": event_type, "data": data})
    conn.execute(
        "INSERT INTO events (run_id, seq, ts, type, agent_id, payload) VALUES (?, ?, ?, ?, NULL, ?)",
        (run_id, seq, ts, event_type, payload),
    )


def _retry(conn, run_id, seq, reason, *, minutes_ago=60, ephemeral=True) -> None:
    ts = db.iso(FIXED_NOW - timedelta(minutes=minutes_ago))
    event = {
        "type": "assistant.turn_retry",
        "data": {"turnId": str(seq), "model": "flash", "reason": reason},
        "timestamp": ts,
        "ephemeral": ephemeral,
    }
    conn.execute(
        "INSERT INTO events (run_id, seq, ts, type, agent_id, payload) VALUES (?, ?, ?, ?, NULL, ?)",
        (run_id, seq, ts, event["type"], json.dumps(event)),
    )


def _denied(conn, run_id, seq, *, rule=None, reason="blocked", **kwargs) -> None:
    data = {
        "toolName": "shell",
        "toolCallId": f"call_{run_id}_{seq}",
        "reason": reason,
        "hook": "python3 system/hooks/guard-tool.py",
        "success": False,
    }
    if rule is not None:
        data["rule"] = rule
    _event(conn, run_id, seq, "tool.denied", data, **kwargs)


def _seeded() -> sqlite3.Connection:
    conn = _connect()
    _run(conn, "r1", minutes_ago=60)
    _denied(conn, "r1", 1, rule="deny_force_push", reason=FORCE_PUSH_REASON)
    _denied(conn, "r1", 2, rule="deny_force_push", reason=FORCE_PUSH_REASON)
    # A legacy row (no rule field) from the same run.
    _denied(conn, "r1", 3, reason=_org_root_reason("/home/user/projects/agents"))

    _run(conn, "r2", status="failed", minutes_ago=120, error="worker lost")
    _denied(conn, "r2", 1, rule="deny_git_in_org_root", reason="git commit is forbidden")
    # Unrecognised legacy reason: counted under (unattributed), never dropped.
    _denied(conn, "r2", 2, reason="something else blocked")
    # An allow row must not count.
    _event(conn, "r2", 3, "tool.execution_start", {"toolName": "bash", "toolCallId": "c1"})

    # Outside the 7d window.
    _run(conn, "r3", minutes_ago=9 * 24 * 60)
    _denied(conn, "r3", 1, rule="deny_force_push", reason=FORCE_PUSH_REASON, minutes_ago=9 * 24 * 60)
    return conn


class DenialAggregationTests(unittest.TestCase):
    def _snapshot(self, conn) -> dict:
        with mock.patch.object(db, "utcnow", return_value=FIXED_NOW):
            return metrics.snapshot(conn, days=7)

    def test_counts_by_rule_with_total(self) -> None:
        data = self._snapshot(_seeded())
        denials = data["denials"]
        self.assertEqual(
            denials["by_rule"],
            {
                "deny_force_push": 2,
                "deny_git_in_org_root": 2,
                "(unattributed)": 1,
            },
        )
        self.assertEqual(denials["total"], 5)
        self.assertEqual(sum(denials["by_rule"].values()), denials["total"])

    def test_absent_rules_are_omitted(self) -> None:
        denials = self._snapshot(_seeded())["denials"]
        self.assertNotIn("deny_pr_merge_non_lead", denials["by_rule"])
        self.assertNotIn("deny_pr_self_review", denials["by_rule"])
        self.assertTrue(all(count > 0 for count in denials["by_rule"].values()))

    def test_window_excludes_old_denials(self) -> None:
        denials = metrics.denial_counts(_seeded(), db.iso(FIXED_NOW - timedelta(days=7)))
        self.assertNotIn("r3", json.dumps(denials))
        self.assertEqual(denials["total"], 5)

    def test_failures_block_is_unchanged(self) -> None:
        data = self._snapshot(_seeded())
        self.assertEqual(data["failures"]["total"], 1)
        self.assertEqual(data["failures"]["tool_total"], 0)

    def test_renders_table_line(self) -> None:
        table = metrics.render_table(self._snapshot(_seeded()))
        self.assertIn(
            "denials: deny_force_push=2  deny_git_in_org_root=2  (unattributed)=1  (total=5)",
            table,
        )

    def test_missing_events_table_reports_zero(self) -> None:
        conn = _connect()
        conn.execute("DROP TABLE events")
        _run(conn, "r1")
        with mock.patch.object(db, "utcnow", return_value=FIXED_NOW):
            data = metrics.snapshot(conn, days=7)
        self.assertEqual(data["denials"], {"total": 0, "by_rule": {}})
        self.assertIn("denials: 0  (total=0)", metrics.render_table(data))


class RestartedRunMetricTests(unittest.TestCase):
    def test_restarted_run_is_not_counted_as_a_failure(self) -> None:
        conn = _connect()
        _run(conn, "r_fail", status="failed", minutes_ago=60, error="worker lost")
        _run(conn, "r_restart", status="restarted", minutes_ago=60)
        with mock.patch.object(db, "utcnow", return_value=FIXED_NOW):
            data = metrics.snapshot(conn, days=7)
        self.assertEqual(data["runs"]["by_status"].get("restarted"), 1)
        self.assertEqual(data["runs"]["by_status"].get("failed"), 1)
        self.assertEqual(data["failures"]["total"], 1)
        self.assertEqual(data["failures"]["by_class"]["worker_lost"], 1)
        agent = next(item for item in data["agents"] if item["name"] == "main")
        self.assertEqual(agent["runs"], 2)
        self.assertEqual(agent["failed"], 1)
        project = next(item for item in data["projects"] if item["project"] == "demo")
        self.assertEqual(project["failed"], 1)


class TurnRetryMetricTests(unittest.TestCase):
    def _snapshot(self, conn) -> dict:
        with mock.patch.object(db, "utcnow", return_value=FIXED_NOW):
            return metrics.snapshot(conn, days=7)

    def _seeded(self) -> sqlite3.Connection:
        conn = _connect()
        _run(conn, "r1", status="completed", minutes_ago=60, agent="main")
        _retry(conn, "r1", 1, "streaming_error")
        _retry(conn, "r1", 2, "streaming_error")
        _run(
            conn,
            "r2",
            status="failed",
            minutes_ago=120,
            agent="implementer",
            error="worker lost",
        )
        _retry(conn, "r2", 1, "api_error")
        _run(conn, "r3", status="completed", minutes_ago=30)
        _run(conn, "r4", status="completed", minutes_ago=9 * 24 * 60)
        _retry(conn, "r4", 1, "streaming_error", minutes_ago=9 * 24 * 60)
        return conn

    def test_counts_retries_reasons_runs_and_agents(self) -> None:
        data = self._snapshot(self._seeded())
        retries = data["turn_retries"]
        self.assertEqual(retries["total"], 3)
        self.assertEqual(
            retries["by_reason"], {"streaming_error": 2, "api_error": 1}
        )
        # r1 has two retries and is still one affected run.
        self.assertEqual(retries["affected_runs"], 2)
        self.assertEqual(
            retries["by_agent"], {"main": 2, "implementer": 1}
        )
        self.assertEqual(
            retries["runs_by_status"], {"completed": 1, "failed": 1}
        )

    def test_existing_failure_classes_are_unchanged(self) -> None:
        failures = self._snapshot(self._seeded())["failures"]
        self.assertEqual(failures["total"], 1)
        self.assertEqual(failures["by_class"]["worker_lost"], 1)

    def test_renders_table_line(self) -> None:
        table = metrics.render_table(self._snapshot(self._seeded()))
        self.assertIn(
            "turn retries: streaming_error=2  api_error=1"
            "  (total=3, affected_runs=2)"
            "  agents: main=2  implementer=1",
            table,
        )

    def test_no_events_yields_zero(self) -> None:
        conn = _connect()
        _run(conn, "r1")
        data = self._snapshot(conn)
        self.assertEqual(
            data["turn_retries"],
            {
                "total": 0,
                "by_reason": {},
                "affected_runs": 0,
                "by_agent": {},
                "runs_by_status": {},
            },
        )
        table = metrics.render_table(data)
        self.assertIn(
            "turn retries: 0  (total=0, affected_runs=0)  agents: 0", table
        )

    def test_missing_events_table_reports_zero(self) -> None:
        conn = _connect()
        conn.execute("DROP TABLE events")
        _run(conn, "r1")
        data = self._snapshot(conn)
        self.assertEqual(data["turn_retries"]["total"], 0)
        self.assertEqual(data["turn_retries"]["affected_runs"], 0)

    def test_ephemeral_flagged_retry_is_persisted_and_counted(self) -> None:
        conn = _connect()
        _run(conn, "r1", agent="main")
        event = {
            "type": "assistant.turn_retry",
            "data": {"turnId": "0", "model": "flash", "reason": "streaming_error"},
            "ephemeral": True,
        }
        self.assertFalse(db.is_ephemeral_event(event))
        runner._flush_events(conn, "r1", [(1, event)])
        row = conn.execute(
            "SELECT type, payload FROM events WHERE run_id = 'r1'"
        ).fetchone()
        self.assertEqual(row["type"], "assistant.turn_retry")
        self.assertTrue(json.loads(row["payload"])["ephemeral"])
        data = self._snapshot(conn)
        self.assertEqual(data["turn_retries"]["total"], 1)
        self.assertEqual(data["turn_retries"]["affected_runs"], 1)


class PerTaskUsdMetricTests(unittest.TestCase):
    TWO_RUNS = (
        ({"inputTokens": 1000, "cacheReadTokens": 200, "outputTokens": 100}, 180),
        ({"inputTokens": 500, "cacheReadTokens": 100, "outputTokens": 50}, 150),
    )
    CACHE_RUN = (
        {"inputTokens": 2000, "cacheReadTokens": 1800, "outputTokens": 200},
        120,
    )

    def _seeded(self) -> sqlite3.Connection:
        conn = _connect()
        for index, (tokens, minutes_ago) in enumerate(self.TWO_RUNS, start=1):
            self._run(
                conn, f"r_two_{index}", "msg_two", tokens, minutes_ago=minutes_ago
            )
        self._run(
            conn, "r_cache", "msg_cache", self.CACHE_RUN[0],
            minutes_ago=self.CACHE_RUN[1],
        )
        return conn

    def _run(self, conn, run_id, message_id, tokens, *, minutes_ago) -> None:
        started = db.iso(FIXED_NOW - timedelta(minutes=minutes_ago))
        conn.execute(
            "INSERT INTO runs (id, message_id, agent, project, status, started_at,"
            " ended_at, tokens_json, credits, error) VALUES (?, ?, 'main', 'demo',"
            " 'completed', ?, ?, ?, 0, NULL)",
            (run_id, message_id, started, started, json.dumps(tokens)),
        )

    def _snapshot(self) -> dict:
        with mock.patch.object(db, "utcnow", return_value=FIXED_NOW):
            return metrics.snapshot(self._seeded(), days=7)

    def test_task_rows_carry_usd_and_cache_fields(self) -> None:
        data = self._snapshot()
        tasks = {task["message_id"]: task for task in data["tasks"]}
        self.assertEqual(set(tasks), {"msg_two", "msg_cache"})

        two = tasks["msg_two"]
        self.assertEqual(two["runs"], 2)
        self.assertEqual(two["cache_read"], 300)
        self.assertEqual(two["input_cache_miss"], 1200)
        self.assertEqual(two["cache_hit_pct"], 20.0)
        usages = [tokens for tokens, _ in self.TWO_RUNS]
        expected = sum(
            metrics.usage_cost(
                tokens,
                basis=metrics.cost_basis(FIXED_NOW - timedelta(minutes=minutes_ago)),
            )["usd"]
            for tokens, minutes_ago in self.TWO_RUNS
        )
        expected_off = sum(
            metrics.usage_cost(tokens, basis="off_peak")["usd"] for tokens in usages
        )
        expected_peak = sum(
            metrics.usage_cost(tokens, basis="peak")["usd"] for tokens in usages
        )
        self.assertAlmostEqual(two["est_usd"], expected, places=6)
        self.assertAlmostEqual(two["est_usd_off_peak"], expected_off, places=6)
        self.assertAlmostEqual(two["est_usd_peak"], expected_peak, places=6)

        heavy = tasks["msg_cache"]
        self.assertEqual(heavy["cache_read"], 1800)
        self.assertEqual(heavy["input_cache_miss"], 200)
        self.assertEqual(heavy["cache_hit_pct"], 90.0)
        self.assertAlmostEqual(
            heavy["est_usd"],
            metrics.usage_cost(
                self.CACHE_RUN[0],
                basis=metrics.cost_basis(
                    FIXED_NOW - timedelta(minutes=self.CACHE_RUN[1])
                ),
            )["usd"],
            places=6,
        )

    def test_task_usd_window_sum_matches_cost_and_keeps_existing_keys(self) -> None:
        data = self._snapshot()
        self.assertAlmostEqual(
            sum(task["est_usd"] for task in data["tasks"]),
            data["cost"]["est_usd"],
            places=4,
        )
        for key in (
            "message_id", "project", "subject", "agent", "runs", "completed",
            "failed", "tokens", "stages", "duration", "first_run_input_tokens",
            "second_run_input_tokens", "retry_amplified",
        ):
            self.assertIn(key, data["tasks"][0])


class RulePlumbingTests(unittest.TestCase):
    def test_parse_denial_carries_rule(self) -> None:
        denial = hooks.parse_denial(
            {
                "status": "ok",
                "command": "python3 system/hooks/guard-tool.py",
                "stdout": json.dumps(
                    {"deny": True, "rule": "deny_force_push", "reason": FORCE_PUSH_REASON}
                ),
            }
        )
        self.assertEqual(denial["rule"], "deny_force_push")
        event = runner._tool_denied_event(dict(denial, tool="shell", call_id="call_1"))
        self.assertEqual(event["data"]["rule"], "deny_force_push")

    def test_hook_without_rule_stays_valid(self) -> None:
        denial = hooks.parse_denial(
            {"status": "ok", "stdout": '{"deny": true, "reason": "no"}'}
        )
        self.assertEqual(denial, {"hook": None, "reason": "no"})
        event = runner._tool_denied_event(dict(denial, tool="shell", call_id="call_1"))
        self.assertIsNone(event["data"]["rule"])


class GuardHintTests(unittest.TestCase):
    """End-to-end runs of the shipped guard against a temp config."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.org_root = self.tmp / "org"
        self.org_root.mkdir()

    def _run(self, event: dict, tool_guards: dict | None = None) -> dict | None:
        env = dict(os.environ, AGENTS_ORG_ROOT=str(self.org_root))
        if tool_guards is not None:
            config = self.tmp / "org.json"
            config.write_text(json.dumps({"tool_guards": tool_guards}), encoding="utf-8")
            env["AGENTS_ORG_CONFIG"] = str(config)
        proc = subprocess.run(
            [sys.executable, str(GUARD)],
            input=json.dumps(event),
            text=True,
            capture_output=True,
            env=env,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout) if proc.stdout.strip() else None

    def _shell(self, command: str, agent: str = "ops") -> dict:
        return {
            "event": "tool.pre",
            "tool": "shell",
            "agent": agent,
            "arguments": {"command": command},
            "cwd": str(self.org_root),
        }

    def test_no_hint_reason_is_byte_identical_to_today(self) -> None:
        root = str(self.org_root)
        expectations = {
            "git push --force origin main": FORCE_PUSH_REASON,
            "git commit -m wip": _org_root_reason(root, "commit"),
            "git checkout main": _org_root_reason(root, "checkout"),
            "gh pr merge 12 --squash": (
                "agent 'ops' may not merge a pull request"
                " (lead agents: main, pm); open the PR and hand it to the lead"
            ),
        }
        for command, expected in expectations.items():
            with self.subTest(command=command):
                denial = self._run(self._shell(command))
                self.assertTrue(denial["deny"])
                self.assertEqual(denial["reason"], expected)
                self.assertNotIn("hint:", denial["reason"])

    def test_hint_is_appended_to_that_rule_only(self) -> None:
        hint = "push a new branch and open a PR instead"
        denial = self._run(
            self._shell("git push --force origin main"),
            {"deny_force_push": True, "hints": {"deny_force_push": hint}},
        )
        self.assertEqual(denial["rule"], "deny_force_push")
        self.assertEqual(denial["reason"], f"{FORCE_PUSH_REASON} (hint: {hint})")

        org_denial = self._run(
            self._shell("git commit -m wip"),
            {"deny_force_push": True, "hints": {"deny_force_push": hint}},
        )
        self.assertEqual(org_denial["rule"], "deny_git_in_org_root")
        self.assertEqual(org_denial["reason"], _org_root_reason(str(self.org_root)))

    def test_hint_whitespace_is_collapsed_to_one_line(self) -> None:
        denial = self._run(
            self._shell("git commit -m wip"),
            {"hints": {"deny_git_in_org_root": "  use a\n private worktree  "}},
        )
        self.assertEqual(
            denial["reason"],
            _org_root_reason(str(self.org_root)) + " (hint: use a private worktree)",
        )

    def test_every_denial_names_its_rule(self) -> None:
        cases = {
            "git push -f origin main": "deny_force_push",
            "git switch main": "deny_git_in_org_root",
            "gh pr merge 12": "deny_pr_merge_non_lead",
            "gh pr review 12 --approve": "deny_pr_self_review",
        }
        for command, rule in cases.items():
            with self.subTest(command=command):
                denial = self._run(self._shell(command))
                self.assertEqual(denial["rule"], rule)


class RunsFailedThinking400Tests(unittest.TestCase):
    """SI-206: `runs --failed` names a thinking-400 session.error cause."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        config = self.settings.org_config_path
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(json.dumps({"agents": {"ops": {"role": "Ops"}}}), encoding="utf-8")
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.addCleanup(self.conn.close)

    def _add_run(self, run_id: str, *, error: str, transcript_path: str | None = None) -> None:
        message_id = f"msg_{run_id}"
        now = db.iso_shift(-86460)
        self.conn.execute(
            "INSERT INTO messages(id, root_id, sender, recipient, type, subject, created_at, updated_at)"
            " VALUES (?, ?, 'test', 'ops', 'task', 'subject', ?, ?)",
            (message_id, message_id, now, now),
        )
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, status, exit_code, error, transcript_path,"
            " started_at, ended_at) VALUES (?, ?, 'ops', 'failed', 1, ?, ?, ?, ?)",
            (run_id, message_id, error, transcript_path, db.iso_shift(-86400), db.iso_shift(-86400)),
        )
        self.conn.commit()

    def _runs(self, **overrides) -> tuple[int, str]:
        args = argparse.Namespace(home=str(self.home), failed=True, agent=None, limit=20, json=False)
        for key, value in overrides.items():
            setattr(args, key, value)
        buffer = io.StringIO()
        with mock.patch.object(cli.Settings, "load", return_value=self.settings), contextlib.redirect_stdout(buffer):
            code = cli.cmd_runs(args)
        return code, buffer.getvalue()

    def test_transcript_session_error_names_thinking_400_beside_exit_code(self) -> None:
        transcript = self.settings.transcripts_dir / "run_think.jsonl"
        transcript.write_text(
            json.dumps(
                {
                    "type": "session.error",
                    "data": {
                        "message": "400 The `content[].thinking` in the thinking mode"
                        " must be passed back to the API.",
                        "statusCode": 400,
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )
        self._add_run("run_think", error="copilot exited with code 1", transcript_path=str(transcript))
        code, output = self._runs(json=True)
        self.assertEqual(code, 0)
        item = json.loads(output)[0]
        self.assertEqual(item["exit_code"], 1)
        self.assertEqual(item["error_class"], "thinking_400")
        self.assertIn("session.error", item["error"])
        self.assertIn("must be passed back", item["error"])
        code, output = self._runs()
        self.assertEqual(code, 0)
        row = next(line for line in output.splitlines() if "run_think" in line)
        self.assertIn(" 1 ", row)
        self.assertIn("thinking_400", row)

    def test_events_session_error_names_thinking_400_without_transcript(self) -> None:
        self._add_run("run_event", error="copilot exited with code 1")
        self.conn.execute(
            "INSERT INTO events(run_id, seq, ts, type, payload) VALUES (?, 1, ?, 'session.error', ?)",
            (
                "run_event",
                db.iso_shift(-86400),
                json.dumps(
                    {
                        "type": "session.error",
                        "data": {"message": "400 must be passed back: content[].thinking"},
                    }
                ),
            ),
        )
        self.conn.commit()
        code, output = self._runs(json=True)
        self.assertEqual(code, 0)
        item = json.loads(output)[0]
        self.assertEqual(item["error_class"], "thinking_400")
        self.assertIn("session.error", item["error"])

    def test_classify_error_is_unchanged(self) -> None:
        self.assertEqual(metrics.classify_error("copilot exited with code 1"), "exit_nonzero")
        self.assertEqual(
            metrics.classify_error("400 The `content[].thinking` must be passed back"),
            "thinking_400",
        )


if __name__ == "__main__":
    unittest.main()
