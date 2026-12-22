"""Per-project scope for ``agentsctl metrics --project <slug>`` (SI-154).

Scoping selects the runs whose attributed project (message project, else run
project, trimmed, project-less as ``untagged``) matches the slug, so the run,
token, cost, failure, agent, daily and series blocks equal the matching row of
the unscoped JSON's ``projects`` view. An unknown slug exits 2 naming the
project registry.

Run with:  python3 -m unittest system.tests.test_metrics_project_scope -v
"""

from __future__ import annotations

import io
import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

SYSTEM = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SYSTEM))

from agentsctl import cli, db, metrics  # noqa: E402

FIXED_NOW = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
USAGE = {"inputTokens": 1000, "outputTokens": 100}
OTHER_USAGE = {"inputTokens": 500, "outputTokens": 50}


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE runs (id TEXT PRIMARY KEY, message_id TEXT, agent TEXT,"
        " project TEXT, status TEXT, started_at TEXT, ended_at TEXT,"
        " tokens_json TEXT, credits REAL, error TEXT)"
    )
    conn.execute(
        "CREATE TABLE messages (id TEXT PRIMARY KEY, recipient TEXT, sender TEXT,"
        " state TEXT, subject TEXT, project TEXT, created_at TEXT, updated_at TEXT,"
        " completed_at TEXT, cancel_reason TEXT, cancel_detail TEXT,"
        " idempotency_key TEXT)"
    )
    conn.execute(
        "CREATE TABLE events (run_id TEXT, seq INTEGER, ts TEXT, type TEXT,"
        " agent_id TEXT, payload TEXT)"
    )
    return conn


def _run(
    conn,
    run_id,
    message_id,
    *,
    message_project,
    run_project,
    status="completed",
    tokens=None,
    error=None,
    minutes_ago=60,
) -> None:
    started = FIXED_NOW - timedelta(minutes=minutes_ago)
    conn.execute(
        "INSERT INTO messages (id, recipient, sender, state, subject, project,"
        " created_at) VALUES (?, 'ops', 'pm', 'done', ?, ?, ?)",
        (message_id, f"task {message_id}", message_project, db.iso(started)),
    )
    conn.execute(
        "INSERT INTO runs (id, message_id, agent, project, status, started_at,"
        " ended_at, tokens_json, credits, error) VALUES (?, ?, 'ops', ?, ?, ?, ?,"
        " ?, 0, ?)",
        (
            run_id,
            message_id,
            run_project,
            status,
            db.iso(started),
            db.iso(started),
            json.dumps(tokens or USAGE),
            error,
        ),
    )


def _event(conn, run_id, seq, event_type, data, *, minutes_ago=60) -> None:
    ts = db.iso(FIXED_NOW - timedelta(minutes=minutes_ago))
    payload = json.dumps({"type": event_type, "data": data})
    conn.execute(
        "INSERT INTO events (run_id, seq, ts, type, agent_id, payload)"
        " VALUES (?, ?, ?, ?, NULL, ?)",
        (run_id, seq, ts, event_type, payload),
    )


def _failed_tool(conn, run_id, seq, tool, call_id) -> None:
    _event(
        conn,
        run_id,
        seq,
        "tool.execution_start",
        {"toolName": tool, "toolCallId": call_id},
    )
    _event(
        conn,
        run_id,
        seq + 1,
        "tool.execution_complete",
        {
            "toolCallId": call_id,
            "success": False,
            "error": {"code": "failure", "message": "boom"},
        },
    )


def _denied(conn, run_id, seq, rule) -> None:
    _event(
        conn,
        run_id,
        seq,
        "tool.denied",
        {"toolName": "shell", "reason": "blocked", "rule": rule},
    )


def _seeded() -> sqlite3.Connection:
    conn = _connect()
    _run(
        conn,
        "r_delve",
        "msg_delve",
        message_project="delve",
        run_project="delve",
        tokens=USAGE,
        minutes_ago=90,
    )
    _failed_tool(conn, "r_delve", 1, "bash", "c1")
    _denied(conn, "r_delve", 3, "deny_force_push")
    _run(
        conn,
        "r_agents",
        "msg_agents",
        message_project="agents",
        run_project="agents",
        status="failed",
        tokens=OTHER_USAGE,
        error="worker lost",
        minutes_ago=80,
    )
    _failed_tool(conn, "r_agents", 1, "edit", "c2")
    _denied(conn, "r_agents", 3, "deny_git_in_org_root")
    # The message project is authoritative over the run's own project column.
    _run(
        conn,
        "r_mix",
        "msg_mix",
        message_project="delve",
        run_project="agents",
        tokens={"inputTokens": 200, "outputTokens": 20},
        minutes_ago=70,
    )
    _run(
        conn,
        "r_untagged",
        "msg_untagged",
        message_project="",
        run_project="",
        tokens={"inputTokens": 300, "outputTokens": 30},
        minutes_ago=60,
    )
    return conn


def _snapshot(conn, **kwargs) -> dict:
    with mock.patch.object(db, "utcnow", return_value=FIXED_NOW):
        return metrics.snapshot(conn, days=7, **kwargs)


def _project_row(data: dict, slug: str) -> dict:
    return next(row for row in data["projects"] if row["project"] == slug)


class MetricsProjectScopeTests(unittest.TestCase):
    def test_scoped_totals_equal_unscoped_project_row(self) -> None:
        conn = _seeded()
        unscoped = _snapshot(conn)
        scoped = _snapshot(conn, project="delve")
        row = _project_row(unscoped, "delve")

        self.assertEqual(scoped["projects"], [row])
        self.assertEqual(scoped["runs"]["total"], row["runs"])
        self.assertEqual(sum(scoped["runs"]["by_status"].values()), row["runs"])
        self.assertEqual(scoped["tokens"], row["tokens"])
        self.assertEqual(scoped["cost"]["est_usd"], row["est_usd"])
        self.assertEqual(scoped["failures"]["total"], row["failed"])
        self.assertEqual(scoped["tasks_total"], row["tasks"])
        self.assertEqual(sum(item["runs"] for item in scoped["agents"]), row["runs"])
        self.assertEqual(sum(item["runs"] for item in scoped["daily"]), row["runs"])
        self.assertEqual(sum(item["runs"] for item in scoped["series"]), row["runs"])
        self.assertEqual(
            scoped["models_coverage"]["headline_total"], row["tokens"]["total"]
        )

    def test_scoped_tokens_and_cost_match_expected_project_rows(self) -> None:
        scoped = _snapshot(_seeded(), project="delve")
        expected = metrics.token_split(USAGE)
        expected["input"] += 200
        expected["output"] += 20
        expected["input_cache_miss"] = expected["input"]
        expected["total"] += 220
        self.assertEqual(scoped["runs"]["total"], 2)
        self.assertEqual(scoped["tokens"], expected)
        self.assertEqual(scoped["tasks_total"], 2)
        self.assertEqual({task["message_id"] for task in scoped["tasks"]},
                         {"msg_delve", "msg_mix"})

    def test_scoped_failures_include_tool_and_denial_blocks(self) -> None:
        conn = _seeded()
        scoped = _snapshot(conn, project="delve")
        failures = scoped["failures"]
        self.assertEqual(failures["total"], 0)
        self.assertEqual(failures["tool_total"], 1)
        self.assertEqual(failures["by_tool"], {"bash": 1})
        self.assertEqual(scoped["denials"]["total"], 1)
        self.assertEqual(scoped["denials"]["by_rule"], {"deny_force_push": 1})

        agents = _snapshot(conn, project="agents")
        self.assertEqual(agents["runs"]["total"], 1)
        self.assertEqual(agents["failures"]["total"], 1)
        self.assertEqual(agents["failures"]["tool_total"], 1)
        self.assertEqual(agents["failures"]["by_tool"], {"edit": 1})
        self.assertEqual(agents["denials"]["by_rule"], {"deny_git_in_org_root": 1})
        row = _project_row(_snapshot(conn), "agents")
        self.assertEqual(agents["failures"]["total"], row["failed"])
        self.assertEqual(agents["tokens"], row["tokens"])

    def test_scoped_series_and_daily_reconcile_with_scoped_tokens(self) -> None:
        scoped = _snapshot(_seeded(), project="delve")
        for key in ("input", "output", "cache_read", "cache_write", "reasoning",
                    "input_cache_miss", "total"):
            self.assertEqual(
                sum(point[key] for point in scoped["series"]),
                scoped["tokens"][key],
            )
        self.assertEqual(
            sum(point["input_tokens"] + point["output_tokens"] for point in scoped["daily"]),
            scoped["tokens"]["input"] + scoped["tokens"]["output"],
        )

    def test_untagged_selector_scopes_to_untagged_block(self) -> None:
        conn = _seeded()
        unscoped = _snapshot(conn)
        scoped = _snapshot(conn, project="untagged")
        untagged = unscoped["untagged"]
        self.assertEqual(scoped["runs"]["total"], untagged["runs"])
        self.assertEqual(scoped["tokens"], untagged["tokens"])
        self.assertEqual(scoped["cost"]["est_usd"], untagged["est_usd"])
        self.assertEqual(scoped["failures"]["total"], untagged["failed"])
        self.assertEqual(scoped["projects"], [])
        self.assertEqual([task["message_id"] for task in scoped["tasks"]],
                         ["msg_untagged"])

    def test_known_project_with_no_runs_reports_zero_totals(self) -> None:
        scoped = _snapshot(_seeded(), project="labyrinth")
        self.assertEqual(scoped["runs"]["total"], 0)
        self.assertEqual(scoped["tokens"]["total"], 0)
        self.assertEqual(scoped["cost"]["est_usd"], 0.0)
        self.assertEqual(scoped["failures"]["total"], 0)
        self.assertEqual(scoped["failures"]["tool_total"], 0)
        self.assertEqual(scoped["projects"], [])
        self.assertEqual(scoped["tasks"], [])
        self.assertEqual(scoped["tasks_total"], 0)

    def test_unscoped_snapshot_keeps_both_projects_and_untagged(self) -> None:
        data = _snapshot(_seeded())
        self.assertEqual(
            sorted(row["project"] for row in data["projects"]),
            ["agents", "delve"],
        )
        self.assertEqual(data["untagged"]["runs"], 1)
        self.assertEqual(data["runs"]["total"], 4)

    def test_parser_accepts_project_scope_flag(self) -> None:
        args = cli.build_parser().parse_args(["metrics", "--project", "delve"])
        self.assertEqual(args.func, cli.cmd_metrics)
        self.assertEqual(args.project, "delve")


class MetricsProjectScopeCliTests(unittest.TestCase):
    def _home(self, root: Path) -> Path:
        home = root / "home"
        config_dir = home / "system" / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "org.json").write_text(
            json.dumps(
                {
                    "agents": {"main": {}, "ops": {}},
                    "projects": {
                        "delve": {
                            "repo": "example-org/delve",
                            "path": str(home / "projects" / "delve"),
                            "lead": "main",
                            "contributors": ["ops"],
                        },
                        "agents": {
                            "repo": "Qwarkster/agents",
                            "path": str(home),
                            "lead": "main",
                            "contributors": ["ops"],
                        },
                    },
                    "schedules": [],
                }
            ),
            encoding="utf-8",
        )
        return home

    def test_unknown_project_exits_two_naming_registry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = self._home(Path(tmp))
            err = io.StringIO()
            with redirect_stderr(err):
                code = cli.main(
                    ["--home", str(home), "metrics", "--project", "ghost"]
                )
        self.assertEqual(code, 2)
        message = err.getvalue()
        self.assertIn("unknown project", message)
        self.assertIn("delve", message)
        self.assertIn("agents", message)
        self.assertIn("registry", message)

    def test_untagged_is_not_rejected_against_registry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = self._home(Path(tmp))
            args = cli.build_parser().parse_args(
                ["--home", str(home), "metrics", "--project", "untagged"]
            )
            out = io.StringIO()
            with mock.patch("sys.stdout", out):
                code = cli.cmd_metrics(args)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue())["projects"], [])


if __name__ == "__main__":
    unittest.main()
