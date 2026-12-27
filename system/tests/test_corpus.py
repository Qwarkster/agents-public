"""Track 2 deliverable 1: read-only decision-point corpus extractor.

Run with:  python3 -m unittest system.tests.test_corpus -v
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import (  # noqa: E402
    cli,
    corpus,
    corpus_harness,
    corpus_refresh,
    db,
    prompt_differential,
    scheduler,
)
from agentsctl.config import Org, Settings  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]

PROMPT_ONE = "# Run context\n\nDo the corpus work.\n"
PROMPT_TWO = "# Run context\n\nOld prompt.\n"
SIGTERM_ERROR = "copilot exited with code 143"
THINKING_ERROR = (
    "Failed to get response from the AI model: content[].thinking must be passed back"
)


def _capture(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli.main(argv)
    return code, out.getvalue(), err.getvalue()


def _snapshot(paths: list[Path]) -> dict[str, tuple[str, int]]:
    snapshot: dict[str, tuple[str, int]] = {}
    for path in paths:
        if path.is_dir():
            for child in sorted(path.rglob("*")):
                if child.is_file():
                    payload = child.read_bytes()
                    snapshot[str(child)] = (
                        hashlib.sha256(payload).hexdigest(),
                        len(payload),
                    )
        elif path.is_file():
            payload = path.read_bytes()
            snapshot[str(path)] = (hashlib.sha256(payload).hexdigest(), len(payload))
    return snapshot


def _event(run_id: str, ts: str, kind: str, payload: dict) -> tuple:
    return (run_id, 1, ts, kind, json.dumps(payload))


def _build_runtime(root: Path) -> Path:
    runtime = root / "runtime"
    db_path = runtime / "db" / "agents.sqlite"
    db_path.parent.mkdir(parents=True)
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE messages (id TEXT PRIMARY KEY, subject TEXT, body TEXT)"
    )
    conn.execute(
        "CREATE TABLE runs (id TEXT PRIMARY KEY, message_id TEXT, agent TEXT,"
        " status TEXT, exit_code INTEGER, error TEXT, stop_cause TEXT,"
        " started_at TEXT)"
    )
    conn.execute(
        "CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT,"
        " seq INTEGER, ts TEXT, type TEXT, payload TEXT)"
    )
    conn.execute(
        "INSERT INTO messages (id, subject, body) VALUES (?, ?, ?)",
        ("msg_inbox_1", "Corpus extractor", "Run the extractor."),
    )
    conn.executemany(
        "INSERT INTO runs (id, message_id, agent, status, exit_code, error,"
        " stop_cause, started_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (
                "run_new",
                "msg_inbox_1",
                "ops",
                "failed",
                143,
                SIGTERM_ERROR,
                "external_sigterm",
                "2026-12-23T05:00:00Z",
            ),
            (
                "run_thinking",
                None,
                "ops",
                "failed",
                1,
                THINKING_ERROR,
                None,
                "2026-12-22T05:00:00Z",
            ),
            (
                "run_completed",
                None,
                "ops",
                "completed",
                0,
                None,
                None,
                "2026-12-23T04:00:00Z",
            ),
            (
                "run_old",
                None,
                "ops",
                "failed",
                1,
                "old failure",
                None,
                "2026-12-10T05:00:00Z",
            ),
        ],
    )
    conn.executemany(
        "INSERT INTO events (run_id, seq, ts, type, payload) VALUES (?, ?, ?, ?, ?)",
        [
            _event(
                "run_new",
                "2026-12-23T05:00:01Z",
                "tool.execution_start",
                {
                    "type": "tool.execution_start",
                    "data": {
                        "toolCallId": "call_deny",
                        "toolName": "bash",
                        "arguments": {"command": "gh pr merge 1"},
                    },
                },
            ),
            _event(
                "run_new",
                "2026-12-23T05:00:01Z",
                "tool.denied",
                {
                    "type": "tool.denied",
                    "data": {
                        "toolCallId": "call_deny",
                        "rule": "deny_pr_merge_non_lead",
                        "reason": "non-lead merge",
                        "hook": "python3 system/hooks/guard-tool.py",
                    },
                },
            ),
            _event(
                "run_new",
                "2026-12-23T05:00:02Z",
                "tool.execution_start",
                {
                    "type": "tool.execution_start",
                    "data": {
                        "toolCallId": "call_route",
                        "toolName": "bash",
                        "arguments": {"command": "grep -rn x"},
                    },
                },
            ),
            _event(
                "run_new",
                "2026-12-23T05:00:02Z",
                "guard.routed",
                {
                    "type": "guard.routed",
                    "data": {
                        "toolCallId": "call_route",
                        "rule": "guard_routed",
                        "route": "capped",
                        "verb": "grep",
                        "cap": 4000,
                        "reason": "routed to cap",
                    },
                },
            ),
            _event(
                "run_new",
                "2026-12-23T05:00:03Z",
                "tool.execution_start",
                {
                    "type": "tool.execution_start",
                    "data": {
                        "toolCallId": "call_allow",
                        "toolName": "view",
                        "arguments": {"path": "README.md"},
                    },
                },
            ),
            _event(
                "run_new",
                "2026-12-10T05:00:04Z",
                "tool.execution_start",
                {
                    "type": "tool.execution_start",
                    "data": {
                        "toolCallId": "call_old",
                        "toolName": "bash",
                        "arguments": {"command": "echo old"},
                    },
                },
            ),
            _event(
                "run_new",
                "2026-12-23T05:00:06Z",
                "result",
                {"type": "result", "exitCode": 143, "sessionId": "session-new"},
            ),
            _event(
                "run_thinking",
                "2026-12-22T05:00:06Z",
                "result",
                {"type": "result", "exitCode": 1, "sessionId": "session-thinking"},
            ),
            _event(
                "run_thinking",
                "2026-12-22T05:00:07Z",
                "session.error",
                {
                    "type": "session.error",
                    "data": {"message": "content[].thinking must be passed back"},
                },
            ),
        ],
    )
    conn.commit()
    conn.close()

    transcripts = runtime / "transcripts"
    transcripts.mkdir(parents=True)
    (transcripts / "run_new.jsonl").write_text(
        "".join(
            json.dumps(record) + "\n"
            for record in [
                {
                    "type": "user.message",
                    "id": "evt_prompt_one",
                    "timestamp": "2026-12-23T05:00:05Z",
                    "data": {
                        "content": PROMPT_ONE,
                        "transformedContent": PROMPT_ONE,
                        "messageId": "session-message-1",
                        "turnId": "0",
                    },
                },
                {
                    "type": "result",
                    "timestamp": "2026-12-23T05:00:06Z",
                    "sessionId": "session-new",
                    "exitCode": 143,
                },
                {
                    "type": "session.error",
                    "data": {
                        "message": "content[].thinking must be passed back"
                    },
                },
            ]
        ),
        encoding="utf-8",
    )
    (transcripts / "run_thinking.jsonl").write_text(
        "".join(
            json.dumps(record) + "\n"
            for record in [
                {
                    "type": "user.message",
                    "id": "evt_prompt_two",
                    "timestamp": "2026-12-22T05:00:05Z",
                    "data": {
                        "content": PROMPT_TWO,
                        "transformedContent": PROMPT_TWO,
                        "messageId": "session-message-2",
                        "turnId": "0",
                    },
                },
                {
                    "type": "result",
                    "timestamp": "2026-12-22T05:00:06Z",
                    "sessionId": "session-thinking",
                    "exitCode": 1,
                },
            ]
        ),
        encoding="utf-8",
    )
    (transcripts / "run_old.jsonl").write_text(
        json.dumps(
            {
                "type": "user.message",
                "id": "evt_prompt_old",
                "timestamp": "2026-12-10T05:00:05Z",
                "data": {
                    "content": "old prompt",
                    "transformedContent": "old prompt",
                    "messageId": "session-message-old",
                    "turnId": "0",
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    out = runtime / "out"
    for run_id in ("run_new", "run_thinking", "run_completed"):
        run_out = out / run_id
        run_out.mkdir(parents=True)
        (run_out / "result.json").write_text(
            json.dumps({"status": "failed" if run_id != "run_completed" else "done"}),
            encoding="utf-8",
        )
    return runtime


class CorpusExtractorTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.runtime = _build_runtime(self.root)
        self.out = self.runtime / "corpus"

    def test_extract_writes_one_corpus_per_decision_point(self) -> None:
        manifest = corpus.extract(self.runtime, days=7)
        self.assertEqual(manifest["schema"], 1)
        self.assertEqual(manifest["window_days"], 7)
        self.assertEqual(
            corpus.load_manifest(self.out)["manifest_sha256"],
            manifest["manifest_sha256"],
        )
        points = manifest["decision_points"]
        self.assertEqual(points["guard"]["count"], 3)
        self.assertEqual(points["prompt"]["count"], 2)
        self.assertEqual(points["result"]["count"], 2)
        self.assertEqual(
            points["guard"]["date_range"],
            {"first": "2026-12-23T05:00:01Z", "last": "2026-12-23T05:00:03Z"},
        )
        self.assertEqual(
            points["prompt"]["date_range"],
            {"first": "2026-12-22T05:00:05Z", "last": "2026-12-23T05:00:05Z"},
        )
        self.assertEqual(
            points["result"]["date_range"],
            {"first": "2026-12-22T05:00:00Z", "last": "2026-12-23T05:00:00Z"},
        )
        for entry in points.values():
            self.assertTrue(entry["window"]["from"])
            self.assertTrue(entry["window"]["to"])
            self.assertIn(entry["file"], corpus.CORPUS_FILES.values())

        guard = [
            json.loads(line)
            for line in (self.out / "guard.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        decisions = {record["tool_call_id"]: record["output"] for record in guard}
        self.assertEqual(decisions["call_deny"]["decision"], "deny")
        self.assertEqual(decisions["call_deny"]["rule"], "deny_pr_merge_non_lead")
        self.assertEqual(decisions["call_route"]["decision"], "route")
        self.assertEqual(decisions["call_route"]["cap"], 4000)
        self.assertEqual(decisions["call_allow"]["decision"], "allow")
        self.assertNotIn("call_old", decisions)

        prompts = [
            json.loads(line)
            for line in (self.out / "prompt.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        by_run = {record["run_id"]: record for record in prompts}
        self.assertEqual(by_run["run_new"]["input"]["inbox_message_id"], "msg_inbox_1")
        self.assertEqual(
            by_run["run_new"]["output"]["prompt_sha256"],
            hashlib.sha256(PROMPT_ONE.encode("utf-8")).hexdigest(),
        )
        self.assertEqual(
            by_run["run_new"]["output"]["prompt_bytes"], len(PROMPT_ONE.encode("utf-8"))
        )
        self.assertNotIn("run_old", by_run)

        results = [
            json.loads(line)
            for line in (self.out / "result.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        by_run = {record["run_id"]: record for record in results}
        self.assertEqual(
            by_run["run_new"]["output"]["failure_class"], "external_sigterm"
        )
        self.assertEqual(
            by_run["run_thinking"]["output"]["failure_class"], "thinking_400"
        )
        self.assertEqual(by_run["run_new"]["input"]["out_result_status"], "failed")
        self.assertEqual(by_run["run_new"]["input"]["events"]["result_exit_code"], 143)
        self.assertNotIn("run_old", by_run)

    def test_two_runs_produce_identical_manifest_and_hashes(self) -> None:
        corpus.extract(self.runtime, days=7)
        first = {
            path.name: path.read_bytes()
            for path in sorted(self.out.iterdir())
            if path.is_file()
        }
        corpus.extract(self.runtime, days=7)
        second = {
            path.name: path.read_bytes()
            for path in sorted(self.out.iterdir())
            if path.is_file()
        }
        self.assertEqual(first, second)
        self.assertEqual(
            json.loads(first[corpus.MANIFEST_NAME])["manifest_sha256"],
            json.loads(second[corpus.MANIFEST_NAME])["manifest_sha256"],
        )

    def test_inputs_are_not_modified(self) -> None:
        inputs = [
            self.runtime / "db",
            self.runtime / "transcripts",
            self.runtime / "out",
        ]
        before = _snapshot(inputs)
        manifest = corpus.extract(self.runtime, days=7)
        after = _snapshot(inputs)
        self.assertEqual(before, after)
        self.assertEqual(manifest["decision_points"]["guard"]["count"], 3)

    def test_cli_extract_json_and_text(self) -> None:
        code, out, err = _capture(
            [
                "corpus",
                "extract",
                "--runtime",
                str(self.runtime),
                "--days",
                "7",
                "--out",
                str(self.out),
                "--json",
            ]
        )
        self.assertEqual(code, 0, err)
        manifest = json.loads(out)
        self.assertEqual(manifest["decision_points"]["guard"]["count"], 3)
        code, out, err = _capture(
            [
                "corpus",
                "extract",
                "--runtime",
                str(self.runtime),
                "--days",
                "7",
                "--out",
                str(self.out),
            ]
        )
        self.assertEqual(code, 0, err)
        self.assertIn("guard: 3 records", out)
        self.assertIn("prompt: 2 records", out)
        self.assertIn("result: 2 records", out)
        self.assertIn("manifest sha256:", out)

    def test_days_below_seven_is_rejected(self) -> None:
        with self.assertRaises(corpus.CorpusError):
            corpus.extract(self.runtime, days=6)
        code, out, err = _capture(
            [
                "corpus",
                "extract",
                "--runtime",
                str(self.runtime),
                "--days",
                "6",
                "--out",
                str(self.out),
            ]
        )
        self.assertEqual(code, 2)
        self.assertIn("at least 7", err)
        self.assertFalse(self.out.exists())

    def test_tampered_corpus_is_rejected(self) -> None:
        corpus.extract(self.runtime, days=7)
        path = self.out / "guard.jsonl"
        path.write_text(path.read_text(encoding="utf-8") + "{}\n", encoding="utf-8")
        with self.assertRaises(corpus.CorpusError):
            corpus.load_manifest(self.out)


class CorpusRefreshScheduleAndJobTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.runtime = _build_runtime(self.root)

    def _audit_conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.runtime / "db" / "agents.sqlite")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS audit ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL,"
            "actor TEXT NOT NULL, action TEXT NOT NULL, target TEXT,"
            "detail_json TEXT)"
        )
        conn.commit()
        return conn

    def test_shipped_schedule_is_weekly_enabled_on_home(self) -> None:
        store = json.loads(
            (REPO_ROOT / "system" / "config" / "schedules.json").read_text(
                encoding="utf-8"
            )
        )
        by_id = {item.get("id"): item for item in store}
        refresh = by_id["sched_corpus_refresh"]
        self.assertEqual(refresh["job"], corpus_refresh.JOB_NAME)
        self.assertEqual(refresh["agent"], "ops")
        self.assertEqual(refresh["cron"], "0 7 * * mon")
        self.assertEqual(refresh["tz"], "UTC")
        self.assertEqual(refresh["location"], "home")
        self.assertTrue(refresh["enabled"])
        self.assertEqual(refresh["priority"], "low")
        org = Org.load(REPO_ROOT / "system" / "config" / "org.json")
        loaded = {item.get("id"): item for item in org.schedules}
        self.assertEqual(loaded["sched_corpus_refresh"]["job"], corpus_refresh.JOB_NAME)
        planned = {
            row["id"]: row
            for row in scheduler.plan(
                org, "home", now=datetime(2026, 12, 24, 0, 0, tzinfo=timezone.utc)
            )["schedules"]
        }["sched_corpus_refresh"]
        self.assertEqual(planned["location"], "home")
        self.assertTrue(planned["enabled"])
        self.assertEqual(planned["state"], "scheduled")
        next_run = datetime.fromisoformat(
            planned["next_run"].replace("Z", "+00:00")
        )
        self.assertEqual(next_run.weekday(), 0)
        self.assertEqual((next_run.hour, next_run.minute), (7, 0))
        self.assertEqual(next_run.tzinfo, timezone.utc)

    def test_job_extracts_verifies_and_audits_manifest_sha(self) -> None:
        settings = Settings(home=self.root, file_env={}, env={})
        org = Org(
            agents={"main": {}, "ops": {}},
            projects={},
            schedules=[],
            defaults={},
            source=self.root / "system" / "config" / "org.json",
        )
        conn = self._audit_conn()
        try:
            detail = corpus_refresh.run(conn, org, settings)
            self.assertEqual(detail["job"], corpus_refresh.JOB_NAME)
            self.assertTrue(detail["verified"])
            manifest = corpus.load_manifest(self.runtime / "corpus")
            self.assertEqual(detail["manifest_sha256"], manifest["manifest_sha256"])
            self.assertEqual(
                detail["counts"], {"guard": 3, "prompt": 2, "result": 2}
            )
            rows = conn.execute(
                "SELECT actor, action, detail_json FROM audit"
                " WHERE action = 'corpus.refresh'"
            ).fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0][0], corpus_refresh.JOB_NAME)
            self.assertEqual(
                json.loads(rows[0][2])["manifest_sha256"],
                manifest["manifest_sha256"],
            )
            again = corpus_refresh.run(conn, org, settings)
            self.assertEqual(again["manifest_sha256"], detail["manifest_sha256"])
            count = conn.execute(
                "SELECT COUNT(*) FROM audit WHERE action = 'corpus.refresh'"
            ).fetchone()[0]
            self.assertEqual(count, 2)
        finally:
            conn.close()

    def test_scheduler_dispatches_corpus_refresh_job(self) -> None:
        home = self.root / "scheduler-home"
        settings = Settings(home=home, file_env={}, env={})
        settings.ensure_dirs()
        conn = db.connect(settings.db_path)
        db.init_db(conn)
        self.addCleanup(conn.close)
        org = Org(
            agents={"main": {}, "ops": {}},
            projects={},
            schedules=[],
            defaults={},
            source=home / "system" / "config" / "org.json",
        )
        spec = {
            "id": "sched_corpus_refresh",
            "job": corpus_refresh.JOB_NAME,
            "agent": "ops",
            "cron": "0 7 * * mon",
            "tz": "UTC",
            "location": "home",
            "enabled": True,
            "priority": "low",
        }
        now = datetime(2026, 12, 28, 7, 0, tzinfo=timezone.utc)
        conn.execute(
            "INSERT INTO schedules(id, agent, spec_json, next_run, last_run, enabled, updated_at) "
            "VALUES (?, ?, ?, ?, NULL, 1, ?)",
            (
                spec["id"],
                spec["agent"],
                db.dumps(spec),
                db.iso(now),
                db.iso(now),
            ),
        )
        conn.commit()
        detail = {"job": corpus_refresh.JOB_NAME, "manifest_sha256": "a" * 64}
        with mock.patch.object(corpus_refresh, "run", return_value=detail) as run:
            fired = scheduler.fire_due(
                conn, org, settings, now=now, location="home"
            )
        self.assertEqual(fired, [])
        run.assert_called_once()
        audit = conn.execute(
            "SELECT detail_json FROM audit WHERE action = 'schedule.job'"
        ).fetchone()
        self.assertEqual(
            db.loads(audit["detail_json"], {})["job"], corpus_refresh.JOB_NAME
        )


class CorpusHarnessGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.runtime = _build_runtime(self.root)
        self.out = self.runtime / "corpus"
        self.now = datetime(2026, 12, 24, 6, 0, tzinfo=timezone.utc)

    def _runners(self, **overrides):
        prompt_rule = prompt_differential.NAMED_RULES[0]
        good_prompt = {
            "manifest": {
                "baseline": {"count": 2, "sha256": "b" * 64},
                "skipped": {"count": 0},
                "corpus": {"count": 2},
            },
            "replay": {
                "compared": 2,
                "identical": 2,
                "differences": 0,
                "unclassified": 0,
                "candidate_sha256": "b" * 64,
                "candidate_count": 2,
                "missing_from_candidate": [],
                "rule_counts": {},
            },
            "recorded": {
                "compared": 2,
                "identical": 0,
                "differences": 2,
                "unclassified": 0,
                "rule_counts": {prompt_rule: 2},
            },
            "baseline_sha256": "b" * 64,
        }
        reports = {
            "guard": {"compared": 3, "differences": 0, "mismatches": []},
            "prompt": good_prompt,
            "result": {"compared": 2, "differences": 0, "mismatches": []},
        }
        reports.update(overrides)
        return {
            name: (lambda corpus_dir, report=report: report)
            for name, report in reports.items()
        }

    def test_missing_manifest_fails_not_skips(self) -> None:
        with self.assertRaises(corpus.CorpusError):
            corpus_harness.run_harness(self.runtime, now=self.now)
        code, out, err = _capture(
            [
                "corpus",
                "verify",
                "--runtime",
                str(self.runtime),
                "--now",
                "2026-12-24T06:00:00Z",
            ]
        )
        self.assertEqual(code, 2)
        self.assertIn("missing corpus manifest", err)
        self.assertEqual(out, "")

    def test_tampered_corpus_and_manifest_fail(self) -> None:
        corpus.extract(self.runtime, days=7)
        guard = self.out / "guard.jsonl"
        original = guard.read_text(encoding="utf-8")
        guard.write_text(original + "{}\n", encoding="utf-8")
        code, _out, err = _capture(
            ["corpus", "verify", "--runtime", str(self.runtime), "--now", "2026-12-24T06:00:00Z"]
        )
        self.assertEqual(code, 2)
        self.assertIn("sha256 does not match the manifest", err)
        guard.write_text(original, encoding="utf-8")
        manifest_path = self.out / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["manifest_sha256"] = "0" * 64
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        code, _out, err = _capture(
            ["corpus", "verify", "--runtime", str(self.runtime), "--now", "2026-12-24T06:00:00Z"]
        )
        self.assertEqual(code, 2)
        self.assertIn("manifest_sha256 does not match the manifest", err)

    def test_stale_corpus_fails_before_differentials(self) -> None:
        corpus.extract(self.runtime, days=7)
        manifest = corpus.load_manifest(self.out)
        with self.assertRaises(corpus_harness.HarnessError) as ctx:
            corpus_harness.verify_manifest(
                manifest, now=datetime(2027, 1, 10, tzinfo=timezone.utc)
            )
        self.assertIn("stale corpus", str(ctx.exception))
        code, _out, err = _capture(
            ["corpus", "verify", "--runtime", str(self.runtime), "--now", "2027-01-10T00:00:00Z"]
        )
        self.assertEqual(code, 2)
        self.assertIn("stale corpus", err)

    def test_empty_manifest_is_rejected(self) -> None:
        empty = {
            "window_days": 7,
            "decision_points": {
                name: {"count": 0, "window": {"to": "2026-12-23T05:00:00Z"}}
                for name in corpus.DECISION_POINTS
            },
        }
        with self.assertRaises(corpus_harness.HarnessError) as ctx:
            corpus_harness.verify_manifest(empty, now=self.now)
        self.assertIn("corpus is empty", str(ctx.exception))

    def test_gate_passes_with_three_bounded_summary_lines(self) -> None:
        corpus.extract(self.runtime, days=7)
        report = corpus_harness.run_harness(
            self.runtime, now=self.now, runners=self._runners()
        )
        self.assertTrue(report["ok"], report)
        self.assertEqual(len(report["summary"]), 3)
        for line in report["summary"]:
            self.assertLessEqual(len(line), corpus_harness.SUMMARY_LIMIT)
            self.assertIn("verdict=pass", line)
        self.assertEqual(
            report["manifest_sha256"],
            corpus.load_manifest(self.out)["manifest_sha256"],
        )
        rendered = corpus_harness.render(report)
        self.assertIn("harness gate: pass", rendered)

    def test_gate_fails_on_nonzero_or_unclassified_difference(self) -> None:
        corpus.extract(self.runtime, days=7)
        guard_bug = {
            "compared": 3,
            "differences": 1,
            "mismatches": [{"classification": "bug"}],
        }
        report = corpus_harness.run_harness(
            self.runtime,
            now=self.now,
            runners=self._runners(guard=guard_bug),
        )
        self.assertFalse(report["ok"])
        self.assertEqual(report["decision_points"]["guard"]["verdict"], "fail")
        self.assertEqual(report["decision_points"]["prompt"]["verdict"], "pass")

        result_diff = {
            "compared": 2,
            "differences": 1,
            "mismatches": [{"classification": "bug"}],
        }
        report = corpus_harness.run_harness(
            self.runtime,
            now=self.now,
            runners=self._runners(result=result_diff),
        )
        self.assertFalse(report["ok"])
        self.assertEqual(report["decision_points"]["result"]["verdict"], "fail")

        base_runners = self._runners()
        prompt_cases = {
            "replay_differences": {
                "manifest": {"baseline": {"count": 2, "sha256": "b" * 64}},
                "replay": {
                    "compared": 2,
                    "differences": 1,
                    "unclassified": 0,
                    "candidate_sha256": "b" * 64,
                },
                "recorded": {"differences": 0, "unclassified": 0, "rule_counts": {}},
            },
            "recorded_unclassified": {
                "manifest": {"baseline": {"count": 2, "sha256": "b" * 64}},
                "replay": {
                    "compared": 2,
                    "differences": 0,
                    "unclassified": 0,
                    "candidate_sha256": "b" * 64,
                },
                "recorded": {
                    "differences": 2,
                    "unclassified": 1,
                    "rule_counts": {},
                },
            },
            "unnamed_rule": {
                "manifest": {"baseline": {"count": 2, "sha256": "b" * 64}},
                "replay": {
                    "compared": 2,
                    "differences": 0,
                    "unclassified": 0,
                    "candidate_sha256": "b" * 64,
                },
                "recorded": {
                    "differences": 2,
                    "unclassified": 0,
                    "rule_counts": {"sec 5 invented rule": 2},
                },
            },
        }
        for label, prompt_report in prompt_cases.items():
            with self.subTest(case=label):
                runners = dict(base_runners)
                runners["prompt"] = lambda corpus_dir, report=prompt_report: report
                report = corpus_harness.run_harness(
                    self.runtime, now=self.now, runners=runners
                )
                self.assertFalse(report["ok"], label)
                self.assertEqual(
                    report["decision_points"]["prompt"]["verdict"], "fail", label
                )


if __name__ == "__main__":
    unittest.main()
