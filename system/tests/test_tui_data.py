"""T1: read-only TUI data adapter tests.

Run with:  python3 -m unittest system.tests.test_tui_data -v
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# Drop ambient AGENTS_* overrides so a live host's config cannot leak into a
# fixture; the adapter itself reads only what the caller passes.
for _ambient in [key for key in os.environ if key.startswith("AGENTS_")]:
    del os.environ[_ambient]

from agentsctl import tui_data  # noqa: E402
from agentsctl.tui_data import Result, Surface  # noqa: E402


def _cli_result(stdout: str = "", *, state: str = tui_data.OK, detail: str = "") -> Result:
    return Result(state, stdout, detail)


class NormalizeQueueTests(unittest.TestCase):
    def test_queue_rows_and_items(self):
        payload = {
            "ts": "2026-12-18T00:00:00Z",
            "capacity": 2,
            "agents": [
                {
                    "name": "pm",
                    "role": "Project lead",
                    "state": "running",
                    "queued": 2,
                    "running": 1,
                    "needs_input": 1,
                    "user_review": 0,
                    "dead": 0,
                    "items": [
                        {
                            "id": "msg_1",
                            "subject": "deliver x",
                            "state": "queued",
                            "type": "task",
                            "priority": 1,
                            "project": "delve",
                            "created_at": "2026-12-17T00:00:00Z",
                            "deferrable": True,
                            "deferred": True,
                            "deferred_until": "2026-12-18T16:00:00Z",
                            "defer_reason": "hold",
                        }
                    ],
                }
            ],
        }
        surface = tui_data.normalize_queue(payload)
        self.assertEqual(surface.state, tui_data.OK)
        self.assertEqual(surface.data["capacity"], 2)
        row = surface.data["agents"][0]
        self.assertEqual((row["name"], row["queued"], row["running"]), ("pm", 2, 1))
        item = row["items"][0]
        self.assertEqual((item["id"], item["project"], item["deferred"]), ("msg_1", "delve", True))

    def test_queue_missing_name_is_malformed(self):
        surface = tui_data.normalize_queue({"agents": [{"role": "x"}]})
        self.assertEqual(surface.state, tui_data.MALFORMED)
        self.assertIn("missing name", surface.detail)

    def test_queue_wrong_shape_is_malformed(self):
        self.assertEqual(tui_data.normalize_queue([]).state, tui_data.MALFORMED)
        self.assertEqual(tui_data.normalize_queue({"agents": "nope"}).state, tui_data.MALFORMED)

    def test_queue_without_work_is_empty(self):
        payload = {
            "agents": [
                {
                    "name": "pm",
                    "role": "Project lead",
                    "state": "idle",
                    "queued": 0,
                    "running": 0,
                    "needs_input": 0,
                    "user_review": 0,
                    "dead": 0,
                    "items": [],
                }
            ]
        }
        surface = tui_data.normalize_queue(payload)
        self.assertEqual(surface.state, tui_data.EMPTY)
        self.assertTrue(surface.ok)

    def test_queue_no_agents_is_empty(self):
        self.assertEqual(tui_data.normalize_queue({"agents": []}).state, tui_data.EMPTY)

    def test_queue_from_status_fallback(self):
        status = {
            "agents": [
                ["pm", "Project lead", "running", "3", "1", "0", "0", "0"],
                ["ops", "Org infrastructure engineer", "idle", "0", "0", "0", "0", "0"],
            ]
        }
        surface = tui_data.normalize_queue_from_status(status)
        self.assertEqual(surface.state, tui_data.OK)
        self.assertEqual(surface.data["source"], "cli-status")
        self.assertEqual(surface.data["agents"][0]["queued"], 3)
        self.assertEqual(surface.data["agents"][0]["running"], 1)

    def test_queue_from_status_empty_and_malformed(self):
        status = {
            "agents": [["pm", "Project lead", "idle", "0", "0", "0", "0", "0"]]
        }
        self.assertEqual(tui_data.normalize_queue_from_status(status).state, tui_data.EMPTY)
        self.assertEqual(
            tui_data.normalize_queue_from_status({"agents": [["short"]]}).state,
            tui_data.MALFORMED,
        )


class NormalizeAgentsTests(unittest.TestCase):
    def test_status_rows_become_agent_rows(self):
        surface = tui_data.normalize_agents(
            {"agents": [["main", "Chief of Staff", "idle", "1", "0", "0", "2", "0"]], "message_counts": {}}
        )
        self.assertEqual(surface.state, tui_data.OK)
        row = surface.data["agents"][0]
        self.assertEqual(
            (row["name"], row["role"], row["state"], row["queued"], row["dead"]),
            ("main", "Chief of Staff", "idle", 1, 2),
        )

    def test_status_rows_short_padded(self):
        surface = tui_data.normalize_agents({"agents": [["main", "Chief"]]})
        self.assertEqual(surface.state, tui_data.OK)
        self.assertEqual(surface.data["agents"][0]["queued"], 0)

    def test_no_agents_is_empty(self):
        self.assertEqual(tui_data.normalize_agents({"agents": []}).state, tui_data.EMPTY)

    def test_bad_agents_is_malformed(self):
        self.assertEqual(tui_data.normalize_agents({"agents": "x"}).state, tui_data.MALFORMED)
        self.assertEqual(tui_data.normalize_agents([1, 2]).state, tui_data.MALFORMED)


class NormalizeRunsTests(unittest.TestCase):
    def test_runs_rows(self):
        payload = [
            {
                "id": "run_1",
                "agent": "implementer",
                "status": "failed",
                "exit_code": 1,
                "stop_cause": None,
                "error": "x" * 400,
                "error_class": "turn_budget",
                "started_at": "2026-12-18T00:00:00Z",
            }
        ]
        surface = tui_data.normalize_runs(payload)
        self.assertEqual(surface.state, tui_data.OK)
        row = surface.data["runs"][0]
        self.assertEqual((row["id"], row["agent"], row["error_class"]), ("run_1", "implementer", "turn_budget"))
        self.assertLessEqual(len(row["error"]), 200)

    def test_runs_empty_and_malformed(self):
        self.assertEqual(tui_data.normalize_runs([]).state, tui_data.EMPTY)
        self.assertEqual(tui_data.normalize_runs({}).state, tui_data.MALFORMED)
        self.assertEqual(tui_data.normalize_runs([{"agent": "pm"}]).state, tui_data.MALFORMED)


class NormalizeStatusTests(unittest.TestCase):
    def _payload(self) -> dict:
        return {
            "message_counts": {"queued": 3, "running": 1, "done": 10},
            "today": {"input_tokens": 100, "output_tokens": 20},
            "runs": [
                {"id": "run_1", "agent": "pm", "status": "completed", "exit_code": 0, "tokens": "1/2", "started_at": "x"}
            ],
            "location": {"name": "home", "open": True, "parked": 0},
            "deviations": {"open": 1, "review_owed": 0, "fix_pending": 0, "flag": False},
            "schedules": [{"id": "sched_1"}],
            "stale_loopback": [],
            "gated": [],
            "deferred_count": 0,
        }

    def test_status_totals(self):
        surface = tui_data.normalize_status(self._payload())
        self.assertEqual(surface.state, tui_data.OK)
        data = surface.data
        self.assertEqual(data["message_counts"]["queued"], 3)
        self.assertEqual(data["today"], {"input_tokens": 100, "output_tokens": 20})
        self.assertEqual(data["location"], {"name": "home", "open": True, "parked": 0})
        self.assertEqual(data["deviations"]["open"], 1)
        self.assertEqual(data["schedules"], 1)

    def test_status_empty(self):
        surface = tui_data.normalize_status({"message_counts": {}, "runs": []})
        self.assertEqual(surface.state, tui_data.EMPTY)

    def test_status_malformed(self):
        self.assertEqual(tui_data.normalize_status({"message_counts": []}).state, tui_data.MALFORMED)
        self.assertEqual(tui_data.normalize_status("nope").state, tui_data.MALFORMED)


class NormalizeMetricsHealthTests(unittest.TestCase):
    def test_metrics_summary(self):
        payload = {
            "generated_at": "2026-12-18T00:00:00Z",
            "window_days": 7,
            "queued": 9,
            "running": 2,
            "runs": {"total": 10, "by_status": {"completed": 7, "failed": 3}},
            "failures": {"total": 3, "by_class": {"thinking_400": 2, "unknown": 0, "provider": 1}},
            "tokens": {"input": 1000, "output": 50},
            "cost": {"est_usd": 1.5},
        }
        surface = tui_data.normalize_metrics(payload)
        self.assertEqual(surface.state, tui_data.OK)
        data = surface.data
        self.assertEqual((data["runs_total"], data["runs_failed"], data["failures_total"]), (10, 3, 3))
        self.assertEqual(data["failures_by_class"], {"thinking_400": 2, "provider": 1})
        self.assertEqual(data["est_usd"], 1.5)

    def test_metrics_empty_and_malformed(self):
        self.assertEqual(tui_data.normalize_metrics({}).state, tui_data.EMPTY)
        self.assertEqual(tui_data.normalize_metrics({"tokens": "x"}).state, tui_data.OK)
        self.assertEqual(tui_data.normalize_metrics([]).state, tui_data.MALFORMED)

    def test_health(self):
        surface = tui_data.normalize_health({"ok": True, "ts": "2026-12-18T00:00:00Z", "build": "0ca9aea", "stale": False})
        self.assertEqual(surface.state, tui_data.OK)
        self.assertTrue(surface.data["ok"])
        self.assertEqual(surface.data["build"], "0ca9aea")
        self.assertEqual(tui_data.normalize_health({"ok": "yes"}).state, tui_data.MALFORMED)


class NormalizeBacklogTests(unittest.TestCase):
    def test_backlog_items(self):
        payload = {
            "path": "/tmp/SELF-IMPROVEMENT.md",
            "counts": {"ready": 2, "done": 181},
            "items": [
                {"id": "SI-1", "area": "memory", "item": "do x", "size": "S", "status": "ready", "state": "ready"}
            ],
            "next_ready": {"id": "SI-1"},
        }
        surface = tui_data.normalize_backlog(payload)
        self.assertEqual(surface.state, tui_data.OK)
        self.assertEqual(surface.data["next_ready"], "SI-1")
        self.assertEqual(surface.data["items"][0]["state"], "ready")

    def test_backlog_uses_rows_alias(self):
        surface = tui_data.normalize_backlog(
            {"counts": {"ready": 1}, "rows": [{"id": "SI-2", "status": "ready", "item": "y"}]}
        )
        self.assertEqual(surface.state, tui_data.OK)
        self.assertEqual(surface.data["items"][0]["id"], "SI-2")

    def test_backlog_empty_and_read_error(self):
        self.assertEqual(tui_data.normalize_backlog({"counts": {}, "items": []}).state, tui_data.EMPTY)
        broken = tui_data.normalize_backlog({"error": "FileNotFoundError: missing", "items": [], "counts": {}})
        self.assertEqual(broken.state, tui_data.MALFORMED)
        self.assertIn("missing", broken.detail)

    def test_backlog_malformed(self):
        self.assertEqual(tui_data.normalize_backlog({"items": [{}]}).state, tui_data.MALFORMED)
        self.assertEqual(tui_data.normalize_backlog({"counts": []}).state, tui_data.MALFORMED)


class DecodeResultTests(unittest.TestCase):
    def test_cli_unavailable_is_passed_through(self):
        surface = tui_data._decode_result(
            Result(tui_data.CLI_UNAVAILABLE, detail="No module named agentsctl"), "status", tui_data.normalize_status
        )
        self.assertEqual(surface.state, tui_data.CLI_UNAVAILABLE)
        self.assertFalse(surface.ok)

    def test_web_unavailable_is_passed_through(self):
        surface = tui_data._decode_result(
            Result(tui_data.WEB_UNAVAILABLE, detail="Connection refused"), "queue", tui_data.normalize_queue
        )
        self.assertEqual(surface.state, tui_data.WEB_UNAVAILABLE)

    def test_malformed_json_body(self):
        surface = tui_data._decode_result(
            Result(tui_data.OK, "{not json"), "queue", tui_data.normalize_queue
        )
        self.assertEqual(surface.state, tui_data.MALFORMED)
        self.assertIn("JSONDecodeError", surface.detail)

    def test_empty_body(self):
        surface = tui_data._decode_result(Result(tui_data.OK, "   "), "queue", tui_data.normalize_queue)
        self.assertEqual(surface.state, tui_data.MALFORMED)
        self.assertIn("empty body", surface.detail)

    def test_decode_json_ok(self):
        value, detail = tui_data.decode_json('{"a": 1}')
        self.assertEqual((value, detail), ({"a": 1}, ""))


class FakeTransports:
    """In-memory stand-ins for the CLI and the web port."""

    def __init__(self, cli: dict[str, Result] | None = None, web: dict[str, Result] | None = None):
        self.cli = cli or {}
        self.web = web or {}
        self.cli_calls: list[list[str]] = []
        self.web_calls: list[str] = []

    def run_cli(self, args, **kwargs) -> Result:
        self.cli_calls.append(list(args))
        for prefix, result in self.cli.items():
            if list(args[: len(prefix.split())]) == prefix.split():
                return result
        return Result(tui_data.CLI_UNAVAILABLE, detail="unexpected cli args")

    def fetch_web(self, base, path, **kwargs) -> Result:
        self.web_calls.append(path)
        for prefix, result in self.web.items():
            if path.startswith(prefix):
                return result
        return Result(tui_data.WEB_UNAVAILABLE, detail=f"Connection refused: {path}")


def _good_cli() -> dict[str, Result]:
    status = json.dumps(
        {
            "agents": [["pm", "Project lead", "running", "2", "1", "0", "0", "0"]],
            "message_counts": {"queued": 2, "running": 1},
            "today": {"input_tokens": 1, "output_tokens": 1},
            "runs": [],
            "location": {"name": "home", "open": True, "parked": 0},
            "deviations": {"open": 0, "review_owed": 0, "fix_pending": 0, "flag": False},
            "schedules": [{"id": "sched_1"}],
        }
    )
    runs = json.dumps(
        [{"id": "run_1", "agent": "pm", "status": "completed", "exit_code": 0, "error": "-", "error_class": "unknown"}]
    )
    metrics = json.dumps(
        {"generated_at": "x", "window_days": 7, "queued": 2, "running": 1, "runs": {"total": 1, "by_status": {"completed": 1}}, "failures": {"total": 0, "by_class": {}}, "tokens": {"input": 1, "output": 1}, "cost": {"est_usd": 0.1}}
    )
    backlog = json.dumps(
        {"path": "p", "counts": {"ready": 1, "done": 2}, "items": [{"id": "SI-1", "state": "ready", "item": "x"}], "next_ready": {"id": "SI-1"}}
    )
    return {
        "status": Result(tui_data.OK, status),
        "runs": Result(tui_data.OK, runs),
        "metrics": Result(tui_data.OK, metrics),
        "backlog": Result(tui_data.OK, backlog),
    }


def _good_web() -> dict[str, Result]:
    queue = json.dumps(
        {
            "ts": "x",
            "capacity": 2,
            "agents": [
                {
                    "name": "pm",
                    "role": "Project lead",
                    "state": "running",
                    "queued": 2,
                    "running": 1,
                    "needs_input": 0,
                    "user_review": 0,
                    "dead": 0,
                    "items": [{"id": "msg_1", "subject": "s", "state": "queued"}],
                }
            ],
        }
    )
    return {"/api/queue": Result(tui_data.OK, queue)}


def _collector(cli: dict[str, Result], web: dict[str, Result]) -> tuple[tui_data.Snapshot, FakeTransports]:
    fake = FakeTransports(cli, web)
    collector = tui_data.Collector(
        home="/tmp/fake-home",
        web_base="http://127.0.0.1:8787",
        cli_runner=fake.run_cli,
        web_fetcher=fake.fetch_web,
    )
    return collector.snapshot(), fake


class CollectorTests(unittest.TestCase):
    def test_all_surfaces_ok(self):
        snapshot, fake = _collector(_good_cli(), _good_web())
        self.assertEqual(set(snapshot.panels), set(tui_data.PANELS))
        for name, surface in snapshot.panels.items():
            self.assertEqual(surface.state, tui_data.OK, name)
        self.assertEqual(snapshot.degraded(), [])
        self.assertIn("/api/queue?limit=50", fake.web_calls)
        self.assertIn(["status", "--no-prs"], fake.cli_calls)
        self.assertIn(["runs", "--limit", "50"], fake.cli_calls)
        self.assertIn(["metrics", "--format", "json"], fake.cli_calls)
        self.assertIn(["backlog"], fake.cli_calls)
        self.assertEqual(snapshot.panels["status"].data["metrics"]["runs_total"], 1)

    def test_web_unavailable_falls_back_to_cli_queue(self):
        snapshot, fake = _collector(_good_cli(), {})
        queue = snapshot.panels["queue"]
        self.assertEqual(queue.state, tui_data.OK)
        self.assertEqual(queue.data["source"], "cli-status")
        self.assertEqual(queue.data["agents"][0]["name"], "pm")
        self.assertEqual(fake.web_calls, ["/api/queue?limit=50"])

    def test_web_and_cli_unavailable_both_degrade(self):
        snapshot, _ = _collector({}, {})
        queue = snapshot.panels["queue"]
        self.assertEqual(queue.state, tui_data.WEB_UNAVAILABLE)
        self.assertEqual(snapshot.panels["agents"].state, tui_data.CLI_UNAVAILABLE)
        self.assertEqual(snapshot.panels["runs"].state, tui_data.CLI_UNAVAILABLE)
        self.assertEqual(snapshot.panels["status"].state, tui_data.CLI_UNAVAILABLE)
        self.assertEqual(snapshot.panels["backlog"].state, tui_data.CLI_UNAVAILABLE)
        self.assertEqual(len(snapshot.degraded()), 5)
        self.assertTrue(all(not s.ok for s in snapshot.panels.values()))

    def test_malformed_web_queue_falls_back_to_cli(self):
        snapshot, _ = _collector(_good_cli(), {"/api/queue": Result(tui_data.OK, "{oops")})
        self.assertEqual(snapshot.panels["queue"].state, tui_data.OK)
        self.assertEqual(snapshot.panels["queue"].data["source"], "cli-status")

    def test_malformed_web_queue_with_cli_down_reports_malformed(self):
        snapshot, _ = _collector({}, {"/api/queue": Result(tui_data.OK, "{oops")})
        self.assertEqual(snapshot.panels["queue"].state, tui_data.MALFORMED)
        self.assertIn("JSONDecodeError", snapshot.panels["queue"].detail)

    def test_transport_exception_never_raises(self):
        def boom(*args, **kwargs):
            raise RuntimeError("transport exploded")

        collector = tui_data.Collector(cli_runner=boom, web_fetcher=boom)
        snapshot = collector.snapshot()
        self.assertEqual(snapshot.panels["queue"].state, tui_data.WEB_UNAVAILABLE)
        self.assertEqual(snapshot.panels["runs"].state, tui_data.CLI_UNAVAILABLE)
        self.assertIn("transport exploded", snapshot.panels["runs"].detail)

    def test_empty_surfaces_are_ok_not_degraded(self):
        cli = {
            "status": Result(tui_data.OK, json.dumps({"agents": []})),
            "runs": Result(tui_data.OK, "[]"),
            "metrics": Result(tui_data.OK, "{}"),
            "backlog": Result(tui_data.OK, json.dumps({"counts": {}, "items": []})),
        }
        snapshot, _ = _collector(cli, {"/api/queue": Result(tui_data.OK, json.dumps({"agents": []}))})
        for name in ("queue", "agents", "runs", "backlog"):
            self.assertEqual(snapshot.panels[name].state, tui_data.EMPTY, name)
        self.assertEqual(snapshot.degraded(), [])

    def test_cli_nonzero_marks_unavailable(self):
        cli = {"status": Result(tui_data.CLI_UNAVAILABLE, detail="no such file or directory")}
        snapshot, _ = _collector(cli, {})
        self.assertEqual(snapshot.panels["agents"].state, tui_data.CLI_UNAVAILABLE)
        self.assertEqual(snapshot.panels["agents"].detail, "no such file or directory")

    def test_snapshot_dict_is_json_serializable(self):
        snapshot, _ = _collector(_good_cli(), _good_web())
        blob = json.dumps(snapshot.as_dict(), default=str)
        self.assertIn('"queue"', blob)
        self.assertIn('"state": "ok"', blob)


class TransportTests(unittest.TestCase):
    def test_run_cli_missing_binary_is_unavailable(self):
        with mock.patch.object(tui_data.subprocess, "run", side_effect=FileNotFoundError("no python3")):
            result = tui_data.run_cli(["status", "--no-prs"], timeout=10)
        self.assertEqual(result.state, tui_data.CLI_UNAVAILABLE)
        self.assertIn("no python3", result.detail)

    def test_run_cli_nonzero_exit_is_unavailable(self):
        completed = subprocess.CompletedProcess([], 1, stdout="", stderr="No module named agentsctl\n")
        with mock.patch.object(tui_data.subprocess, "run", return_value=completed):
            result = tui_data.run_cli(["status", "--no-prs"], timeout=10)
        self.assertEqual(result.state, tui_data.CLI_UNAVAILABLE)
        self.assertIn("No module named agentsctl", result.detail)

    def test_run_cli_timeout_is_unavailable(self):
        with mock.patch.object(
            tui_data.subprocess, "run", side_effect=subprocess.TimeoutExpired(["python3"], 10)
        ):
            result = tui_data.run_cli(["status", "--no-prs"], timeout=10)
        self.assertEqual(result.state, tui_data.CLI_UNAVAILABLE)
        self.assertIn("TimeoutExpired", result.detail)

    def test_run_cli_builds_module_invocation(self):
        completed = subprocess.CompletedProcess([], 0, stdout='{"agents": []}', stderr="")
        with mock.patch.object(tui_data.subprocess, "run", return_value=completed) as run:
            result = tui_data.run_cli(["status", "--no-prs"], home="/tmp/h", timeout=10)
        self.assertEqual(result.state, tui_data.OK)
        argv = run.call_args.args[0]
        self.assertEqual(argv[:4], [sys.executable, "-m", "agentsctl.cli", "--home"])
        self.assertEqual(argv[4:], ["/tmp/h", "status", "--no-prs", "--json"])
        self.assertEqual(run.call_args.kwargs["timeout"], 10)

    def test_metrics_does_not_get_json_flag(self):
        # ``metrics`` already prints JSON with --format json; a trailing --json
        # makes argparse reject the call (unrecognized arguments).
        completed = subprocess.CompletedProcess([], 0, stdout="{}", stderr="")
        with mock.patch.object(tui_data.subprocess, "run", return_value=completed) as run:
            tui_data.run_cli(["metrics", "--format", "json"], timeout=10)
        argv = run.call_args.args[0]
        self.assertEqual(argv[-3:], ["metrics", "--format", "json"])
        self.assertNotIn("--json", argv)

    def test_fetch_web_refused_is_web_unavailable(self):
        result = tui_data.fetch_web("http://127.0.0.1:1", "/api/health", timeout=1.0)
        self.assertEqual(result.state, tui_data.WEB_UNAVAILABLE)

    def test_run_cli_live_status_json(self):
        """A real read-only call against the throwaway-ish live org home (skips if absent)."""
        home = Path("/home/user/projects/agents")
        if not (home / "system" / "agentsctl" / "cli.py").is_file():
            self.skipTest("no live org checkout")
        result = tui_data.run_cli(["status", "--no-prs"], home=str(home), timeout=120)
        self.assertEqual(result.state, tui_data.OK, result.detail)
        surface = tui_data._decode_result(result, "status", tui_data.normalize_agents)
        self.assertIn(surface.state, (tui_data.OK, tui_data.EMPTY))
        self.assertTrue(surface.data.get("agents"))

    def test_live_web_health_when_served(self):
        result = tui_data.fetch_web(tui_data.DEFAULT_WEB_BASE, "/api/health", timeout=1.0)
        if result.state != tui_data.OK:
            self.skipTest("web panel not served on 127.0.0.1:8787")
        value, detail = tui_data.decode_json(result.stdout)
        self.assertEqual(detail, "")
        surface = tui_data.normalize_health(value)
        self.assertEqual(surface.state, tui_data.OK)


class ReadOnlyGuardTests(unittest.TestCase):
    """The adapter source must stay write-free and verb-free."""

    def test_no_write_calls_or_new_verbs(self):
        source = Path(tui_data.__file__).read_text(encoding="utf-8")
        for forbidden in (
            "urllib.request.method =",
            '"POST"',
            "'POST'",
            "PATCH",
            "write_text(",
            "unlink(",
            "rmdir(",
            "os.remove",
            "subprocess.Popen",
            "add_parser",
            "add_verb",
        ):
            self.assertNotIn(forbidden, source, forbidden)
        # No file is opened for writing: the only open( is urlopen().
        self.assertEqual(source.count("open("), source.count("urlopen("), "open( outside urlopen")
        self.assertIn("urlopen(", source)
        self.assertIn('method="GET"', source)

    def test_cli_args_are_existing_read_only_verbs(self):
        snapshot_calls: list[list[str]] = []

        def run(args, **kwargs):
            snapshot_calls.append(list(args))
            return Result(tui_data.CLI_UNAVAILABLE, detail="stop")

        collector = tui_data.Collector(cli_runner=run, web_fetcher=lambda *a, **k: Result(tui_data.WEB_UNAVAILABLE))
        collector.snapshot()
        allowed = {
            ("status", "--no-prs"),
            ("runs", "--limit", "50"),
            ("metrics", "--format", "json"),
            ("backlog",),
        }
        for call in snapshot_calls:
            self.assertIn(tuple(call), allowed, call)


if __name__ == "__main__":
    unittest.main()
