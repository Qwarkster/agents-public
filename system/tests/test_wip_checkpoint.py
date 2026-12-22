"""WIP checkpoint commits (SI-098).

Run with:  python3 -m unittest system.tests.test_wip_checkpoint -v
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import cli, db, runner, trace as trace_store, wip, worktree  # noqa: E402
from agentsctl.config import Settings  # noqa: E402


class WipCheckpointTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name) / "home"
        self.home.mkdir()
        self._git("init", "-b", "main")
        self._git("config", "user.name", "t")
        self._git("config", "user.email", "t@example.com")
        (self.home / "README.md").write_text("base\n", encoding="utf-8")
        self._git("add", "-A")
        self._git("commit", "-m", "init")
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.trace = trace_store.RunTrace(self.settings.runtime_dir, "run1", "msg1")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # -- helpers ---------------------------------------------------------
    def _git(self, *args: str, cwd: Path | None = None, check: bool = True):
        completed = subprocess.run(
            ["git", "-C", str(cwd or self.home), *args],
            capture_output=True,
            text=True,
        )
        if check:
            self.assertEqual(completed.returncode, 0, completed.stderr)
        return completed

    def _private(self, task: str = "t1") -> Path:
        return worktree.private(self.settings, "ops", task, base="main").path

    def _tracker(self, limits: dict | None = None, cwd: Path | None = None) -> wip.Checkpoints:
        return wip.Checkpoints(
            self.settings, {"wip_checkpoints": 1} if limits is None else limits,
            "run1", cwd or self.home, self.trace,
        )

    def _edit(self, tracker, call_id: str, path: Path, tool: str = "edit", success: bool = True):
        arguments = {"file_path": str(path)}
        tracker.observe_start(
            {
                "type": "tool.execution_start",
                "data": {"toolCallId": call_id, "toolName": tool, "arguments": arguments},
            },
            {},
        )
        return tracker.observe_complete(
            {
                "type": "tool.execution_complete",
                "data": {
                    "toolCallId": call_id,
                    "toolName": tool,
                    "arguments": arguments,
                    "success": success,
                },
            },
            {},
        )

    def _subject(self, path: Path) -> str:
        return self._git("log", "-1", "--format=%s", cwd=path).stdout.strip()

    def _commits(self, path: Path) -> list[str]:
        return self._git("log", "--format=%s", cwd=path).stdout.splitlines()

    def _wip_lines(self) -> list[dict]:
        return [
            entry
            for entry in trace_store.read_trace(self.settings.runtime_dir, "run1")
            if entry.get("step") == "wip.checkpoint"
        ]

    # -- flag off --------------------------------------------------------
    def test_flag_off_makes_no_git_call_and_writes_no_trace(self) -> None:
        path = self._private()
        tracker = self._tracker(limits={}, cwd=path)
        (path / "a.txt").write_text("one\n", encoding="utf-8")
        with mock.patch.object(worktree, "git", side_effect=AssertionError("git called")):
            tracker.observe_start(
                {
                    "type": "tool.execution_start",
                    "data": {
                        "toolCallId": "c1",
                        "toolName": "edit",
                        "arguments": {"file_path": str(path / "a.txt")},
                    },
                },
                {},
            )
            self.assertIsNone(
                tracker.observe_complete(
                    {
                        "type": "tool.execution_complete",
                        "data": {"toolCallId": "c1", "success": True},
                    },
                    {},
                )
            )
        self.assertEqual(self._commits(path)[0], "init")
        self.assertFalse(trace_store.trace_path(self.settings.runtime_dir, "run1").is_file())

    def test_env_override_wins_over_limits(self) -> None:
        on = Settings(home=self.home, file_env={}, env={wip.ENV_FLAG: "1"})
        off = Settings(home=self.home, file_env={}, env={wip.ENV_FLAG: "0"})
        self.assertTrue(wip.enabled(on, {"wip_checkpoints": 0}))
        self.assertFalse(wip.enabled(off, {"wip_checkpoints": 1}))
        self.assertTrue(wip.enabled(self.settings, {"wip_checkpoints": 1}))
        self.assertFalse(wip.enabled(self.settings, {}))

    # -- single write ----------------------------------------------------
    def test_single_write_commits_and_records_hash(self) -> None:
        path = self._private()
        tracker = self._tracker(cwd=path)
        (path / "a.txt").write_text("one\n", encoding="utf-8")
        result = self._edit(tracker, "c1", path / "a.txt")
        self.assertIsNotNone(result)
        self.assertEqual(self._subject(path), "wip(run1): 1 files")
        head = self._git("rev-parse", "HEAD", cwd=path).stdout.strip()
        self.assertEqual(result["commit"], head)
        self.assertEqual(result["branch"], "agent/ops/t1")
        lines = self._wip_lines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["commit"], head)
        self.assertEqual(lines[0]["files"], 1)
        self.assertEqual(lines[0]["branch"], "agent/ops/t1")
        self.assertEqual(self._git("status", "--porcelain", cwd=path).stdout.strip(), "")

    def test_multi_edit_accumulates_one_commit_per_edit(self) -> None:
        path = self._private()
        tracker = self._tracker(cwd=path)
        (path / "a.txt").write_text("one\n", encoding="utf-8")
        first = self._edit(tracker, "c1", path / "a.txt")
        (path / "b.txt").write_text("two\n", encoding="utf-8")
        (path / "c.txt").write_text("three\n", encoding="utf-8")
        second = self._edit(tracker, "c2", path / "b.txt")
        self.assertNotEqual(first["commit"], second["commit"])
        self.assertEqual(
            self._commits(path)[:3], ["wip(run1): 2 files", "wip(run1): 1 files", "init"]
        )
        lines = self._wip_lines()
        self.assertEqual([line["files"] for line in lines], [1, 2])
        self.assertEqual([line["commit"] for line in lines], [first["commit"], second["commit"]])

    def test_pathless_patch_commits_the_runs_worktree(self) -> None:
        path = self._private()
        tracker = self._tracker(cwd=path)
        (path / "a.txt").write_text("one\n", encoding="utf-8")
        tracker.observe_start(
            {"type": "tool.execution_start", "data": {"toolCallId": "c1", "toolName": "apply_patch"}},
            {},
        )
        result = tracker.observe_complete(
            {
                "type": "tool.execution_complete",
                "data": {"toolCallId": "c1", "toolName": "apply_patch", "success": True},
            },
            {},
        )
        self.assertIsNotNone(result)
        self.assertEqual(self._subject(path), "wip(run1): 1 files")

    def test_failed_edit_does_not_commit(self) -> None:
        path = self._private()
        tracker = self._tracker(cwd=path)
        (path / "a.txt").write_text("one\n", encoding="utf-8")
        self.assertIsNone(self._edit(tracker, "c1", path / "a.txt", success=False))
        self.assertEqual(self._subject(path), "init")
        self.assertEqual(self._wip_lines(), [])

    # -- skips -----------------------------------------------------------
    def test_shared_checkout_is_never_committed(self) -> None:
        tracker = self._tracker()
        (self.home / "shared.txt").write_text("wip\n", encoding="utf-8")
        self.assertIsNone(self._edit(tracker, "c1", self.home / "shared.txt"))
        self.assertEqual(self._subject(self.home), "init")
        self.assertIn("shared.txt", self._git("status", "--porcelain").stdout)
        self.assertEqual(self._wip_lines(), [])

    def test_path_outside_the_org_root_is_skipped(self) -> None:
        outside = Path(self._tmp.name) / "elsewhere"
        outside.mkdir()
        self._git("init", "-b", "main", cwd=outside)
        tracker = self._tracker()
        (outside / "a.txt").write_text("one\n", encoding="utf-8")
        self.assertIsNone(self._edit(tracker, "c1", outside / "a.txt"))
        self.assertEqual(self._git("log", "--format=%s", cwd=outside, check=False).returncode, 128)

    def test_clean_worktree_has_nothing_to_commit(self) -> None:
        path = self._private()
        self.assertIsNone(worktree.checkpoint(path, "run1", branch="agent/ops/t1"))

    def test_relative_and_missing_paths_are_skipped(self) -> None:
        self.assertIsNone(worktree.private_checkout(self.settings, None))
        self.assertIsNone(worktree.private_checkout(self.settings, "a.txt"))

    def test_unexpected_branch_is_skipped(self) -> None:
        path = self._private()
        self._git("checkout", "-b", "hand-made", cwd=path)
        (path / "a.txt").write_text("one\n", encoding="utf-8")
        self.assertIsNone(worktree.checkpoint(path, "run1", branch="agent/ops/t1"))
        self.assertEqual(self._subject(path), "init")

    # -- never push ------------------------------------------------------
    def test_checkpoint_never_pushes(self) -> None:
        origin = Path(self._tmp.name) / "origin.git"
        subprocess.run(["git", "init", "--bare", "-b", "main", str(origin)], check=True,
                       capture_output=True)
        self._git("remote", "add", "origin", str(origin))
        self._git("push", "-u", "origin", "main")
        before = self._git("ls-remote", "--heads", "origin").stdout
        path = self._private()
        tracker = self._tracker(cwd=path)
        (path / "a.txt").write_text("one\n", encoding="utf-8")
        self._edit(tracker, "c1", path / "a.txt")
        self.assertEqual(self._git("ls-remote", "--heads", "origin").stdout, before)
        self.assertNotIn("agent/ops/t1", self._git("branch", "-r", "--format=%(refname:short)",
                                                   check=False).stdout)

    # -- trace surfacing -------------------------------------------------
    def test_runs_explain_surfaces_the_checkpoint(self) -> None:
        path = self._private()
        tracker = self._tracker(cwd=path)
        (path / "a.txt").write_text("one\n", encoding="utf-8")
        self._edit(tracker, "c1", path / "a.txt")
        rows = cli._explain_wip_rows(
            trace_store.read_trace(self.settings.runtime_dir, "run1")
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["step"], "wip.checkpoint")
        self.assertIn("files=1", rows[0]["detail"])
        self.assertIn("branch=agent/ops/t1", rows[0]["detail"])
        rendered = cli._explain_detail(rows[0])
        self.assertIn("files=1", rendered)

    def test_explain_payload_surfaces_the_checkpoint_row(self) -> None:
        path = self._private()
        tracker = self._tracker(cwd=path)
        (path / "a.txt").write_text("one\n", encoding="utf-8")
        result = self._edit(tracker, "c1", path / "a.txt")
        row = {
            "id": "run1",
            "agent": "ops",
            "message_id": "msg1",
            "started_at": "2026-11-29T00:00:00Z",
            "status": "completed",
            "stop_cause": "completed",
            "exit_code": 0,
        }
        payload = cli._explain_payload(self.settings, row, "")
        wip_rows = [item for item in payload["timeline"] if item["step"] == "wip.checkpoint"]
        self.assertEqual(len(wip_rows), 1)
        self.assertIn(result["commit"][:8], wip_rows[0]["detail"])
        self.assertEqual(payload["timeline"][0]["step"], "run.start")
        self.assertEqual(payload["timeline"][-1]["step"], "run.stop")


if __name__ == "__main__":
    unittest.main()


class RunnerWiringTests(unittest.TestCase):
    """``_execute_job`` turns a successful edit event into one checkpoint."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name) / "home"
        self.home.mkdir()
        self._git("init", "-b", "main")
        self._git("config", "user.name", "t")
        self._git("config", "user.email", "t@example.com")
        (self.home / "README.md").write_text("base\n", encoding="utf-8")
        self._git("add", "-A")
        self._git("commit", "-m", "init")
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn, fast=True)
        self.conn.execute(
            "INSERT INTO messages(id, root_id, sender, recipient, type, subject, body,"
            " created_at, updated_at)"
            " VALUES ('msg1', 'msg1', 'main', 'ops', 'task', 'do it', '', ?, ?)",
            (db.iso(), db.iso()),
        )
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, project, mode, status, transcript_path,"
            " started_at) VALUES ('run1', 'msg1', 'ops', NULL, 'job', 'running', ?, ?)",
            (str(self.home / "run.jsonl"), db.iso()),
        )
        self.conn.commit()
        self.worktree = worktree.private(self.settings, "ops", "t1", base="main").path

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def _git(self, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
        completed = subprocess.run(
            ["git", "-C", str(cwd or self.home), *args], capture_output=True, text=True
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        return completed

    def _fake_run(self, wip_limits: dict) -> None:
        out_dir = self.home / "runtime" / "out" / "run1"
        out_dir.mkdir(parents=True, exist_ok=True)
        result_path = out_dir / "result.json"
        edited = self.worktree / "a.txt"
        start = {
            "type": "tool.execution_start",
            "data": {
                "toolCallId": "c1",
                "toolName": "edit",
                "arguments": {"file_path": str(edited)},
            },
        }
        complete = {
            "type": "tool.execution_complete",
            "data": {"toolCallId": "c1", "toolName": "edit", "success": True},
        }
        script = (
            "import json, pathlib\n"
            f"pathlib.Path({str(edited)!r}).write_text('one\\n')\n"
            f"print(json.dumps({start!r}), flush=True)\n"
            f"print(json.dumps({complete!r}), flush=True)\n"
            f"pathlib.Path({str(result_path)!r}).write_text("
            "json.dumps({'status': 'done', 'summary': 'edited'}))\n"
        )
        runner._execute_job(
            conn=self.conn,
            settings=self.settings,
            argv=[sys.executable, "-c", script],
            prompt="",
            cwd=self.worktree,
            env=dict(os.environ),
            log_path=self.home / "run.log",
            transcript_path=self.home / "run.jsonl",
            usage_path=self.home / "usage.json",
            run_id="run1",
            message={"id": "msg1", "project": None},
            timeout=60,
            on_start=None,
            result_path=result_path,
            wip_limits=wip_limits,
        )

    def test_flag_on_commits_from_the_runner_and_traces_the_hash(self) -> None:
        self._fake_run({"wip_checkpoints": 1})
        subject = self._git("log", "-1", "--format=%s", cwd=self.worktree).stdout.strip()
        self.assertEqual(subject, "wip(run1): 1 files")
        head = self._git("rev-parse", "HEAD", cwd=self.worktree).stdout.strip()
        lines = [
            entry
            for entry in trace_store.read_trace(self.settings.runtime_dir, "run1")
            if entry.get("step") == "wip.checkpoint"
        ]
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["commit"], head)

    def test_flag_off_leaves_the_worktree_dirty_and_traces_no_checkpoint(self) -> None:
        self._fake_run({})
        subject = self._git("log", "-1", "--format=%s", cwd=self.worktree).stdout.strip()
        self.assertEqual(subject, "init")
        self.assertIn("a.txt", self._git("status", "--porcelain", cwd=self.worktree).stdout)
        steps = [
            entry.get("step")
            for entry in trace_store.read_trace(self.settings.runtime_dir, "run1")
        ]
        self.assertNotIn("wip.checkpoint", steps)


if __name__ == "__main__":
    unittest.main()
