"""SI-166: ``agentsctl runs restore`` restores a run's latest WIP checkpoint.

Run with:  python3 -m unittest system.tests.test_runs_restore -v
"""

from __future__ import annotations

import contextlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
for _ambient in [key for key in os.environ if key.startswith("AGENTS_")]:
    del os.environ[_ambient]

from agentsctl import cli, db, inbox, trace as trace_store, worktree  # noqa: E402
from agentsctl.config import Settings  # noqa: E402
from agentsctl.inbox import Mailbox  # noqa: E402
from agentsctl.models import Envelope  # noqa: E402

RUN_ID = "run_si166"


class RunsRestoreTests(unittest.TestCase):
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
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.message_id = inbox.enqueue(
            self.conn,
            Envelope(to="ops", sender="main", type="task", subject="SI-166 fixture", body="fixture"),
            Mailbox(self.settings.mail_dir),
        )
        self.path = worktree.private(self.settings, "ops", "t1", base="main").path
        self.trace = trace_store.RunTrace(self.settings.runtime_dir, RUN_ID, self.message_id)
        self.add_run()

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    # -- helpers ---------------------------------------------------------
    def _git(self, *args: str, cwd: Path | None = None):
        completed = subprocess.run(
            ["git", "-C", str(cwd or self.home), *args],
            capture_output=True,
            text=True,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        return completed

    def add_run(self) -> None:
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, status, exit_code, stop_cause, error,"
            " log_path, workdir, started_at, ended_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                RUN_ID,
                self.message_id,
                "ops",
                "failed",
                None,
                "external_sigterm",
                "terminated",
                None,
                str(self.path),
                "2026-12-16T00:00:00.000Z",
                "2026-12-16T00:01:00.000Z",
            ),
        )
        self.conn.commit()

    def _checkpoint(self, files: dict[str, str]) -> dict:
        for name, text in files.items():
            target = self.path / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        result = worktree.checkpoint(self.path, RUN_ID, branch="agent/ops/t1")
        self.assertIsNotNone(result)
        self.trace.record_wip(result)
        return result

    def _write(self, files: dict[str, str]) -> None:
        for name, text in files.items():
            target = self.path / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")

    def _bytes(self, *names: str) -> dict[str, bytes]:
        return {name: (self.path / name).read_bytes() for name in names}

    def restore(self, *extra: str):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--home", str(self.home), "runs", "restore", RUN_ID, *extra])
        return code, out.getvalue(), err.getvalue()

    # -- dry run ---------------------------------------------------------
    def test_dry_run_shows_latest_checkpoint_and_diff_without_changing_files(self) -> None:
        first = self._checkpoint({"a.txt": "one\n"})
        second = self._checkpoint({"a.txt": "two\n", "b.txt": "b-two\n"})
        self._write({"a.txt": "broken\n", "b.txt": "broken-b\n"})
        before = self._bytes("a.txt", "b.txt")

        code, out, err = self.restore()

        self.assertEqual(code, 0, err)
        self.assertIn(second["commit"], out)
        self.assertNotIn(first["commit"], out)
        self.assertIn("diff --git", out)
        self.assertIn("-broken", out)
        self.assertIn("+two", out)
        self.assertEqual(self._bytes("a.txt", "b.txt"), before)

    # -- apply -----------------------------------------------------------
    def test_apply_with_path_restores_only_that_file(self) -> None:
        self._checkpoint({"a.txt": "one\n"})
        second = self._checkpoint({"a.txt": "two\n", "b.txt": "b-two\n"})
        self._write({"a.txt": "broken\n", "b.txt": "broken-b\n"})

        code, out, err = self.restore("--apply", "--path", "a.txt")

        self.assertEqual(code, 0, err)
        self.assertIn(second["commit"], out)
        self.assertEqual((self.path / "a.txt").read_text(encoding="utf-8"), "two\n")
        self.assertEqual((self.path / "b.txt").read_text(encoding="utf-8"), "broken-b\n")

    def test_apply_without_path_restores_all_checkpoint_files(self) -> None:
        self._checkpoint({"a.txt": "one\n"})
        self._checkpoint({"a.txt": "two\n", "b.txt": "b-two\n"})
        self._write({"a.txt": "broken\n", "b.txt": "broken-b\n"})

        code, out, err = self.restore("--apply")

        self.assertEqual(code, 0, err)
        self.assertEqual((self.path / "a.txt").read_text(encoding="utf-8"), "two\n")
        self.assertEqual((self.path / "b.txt").read_text(encoding="utf-8"), "b-two\n")

    # -- failures --------------------------------------------------------
    def test_no_checkpoint_exits_1_with_one_line(self) -> None:
        self._write({"a.txt": "work\n"})
        before = self._bytes("a.txt")

        code, out, err = self.restore()

        self.assertEqual(code, 1)
        self.assertEqual(len((out + err).strip().splitlines()), 1)
        self.assertIn("no wip checkpoint", out + err)
        self.assertEqual(self._bytes("a.txt"), before)

    def test_path_outside_private_worktree_is_rejected(self) -> None:
        self._checkpoint({"a.txt": "one\n"})
        self._write({"a.txt": "broken\n"})

        code, out, err = self.restore("--apply", "--path", "../outside.txt")

        self.assertEqual(code, 1)
        self.assertEqual(len((out + err).strip().splitlines()), 1)
        self.assertIn("outside", out + err)
        self.assertEqual((self.path / "a.txt").read_text(encoding="utf-8"), "broken\n")


if __name__ == "__main__":
    unittest.main()
