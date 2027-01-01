"""SI-096: per-project setup preflight and ``agentsctl project doctor``.

Run with:  python3 -m unittest system.tests.test_project_setup -v
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
for _ambient in [key for key in os.environ if key.startswith("AGENTS_")]:
    del os.environ[_ambient]

from agentsctl import cli, db, inbox, project, project_setup, runner, trace  # noqa: E402
from agentsctl.config import AgentConfig, Org, ProjectConfig, Settings  # noqa: E402
from agentsctl.inbox import Mailbox  # noqa: E402
from agentsctl.models import Envelope  # noqa: E402


class ProjectSetupTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.checkout = self.home / "projects" / "demo"
        self.checkout.mkdir(parents=True)
        self.ran = self.checkout / "ran.txt"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def project(self, *commands: str) -> ProjectConfig:
        return ProjectConfig(slug="demo", path=str(self.checkout), setup=list(commands))

    def lines(self) -> list[str]:
        if not self.ran.exists():
            return []
        return self.ran.read_text(encoding="utf-8").splitlines()

    def test_absent_setup_is_a_no_op(self) -> None:
        project = ProjectConfig(slug="demo", path=str(self.checkout))
        with mock.patch("agentsctl.project_setup.subprocess.run") as run:
            result = project_setup.run_setup(self.settings, project, self.checkout)
        run.assert_not_called()
        self.assertTrue(result.empty)
        self.assertEqual(result.status, "none")
        self.assertFalse(project_setup.stamps_dir(self.settings).exists())

    def test_first_run_then_cached_skip(self) -> None:
        project = self.project("echo one >> ran.txt")

        first = project_setup.run_setup(self.settings, project, self.checkout)

        self.assertEqual(first.status, "ran", first.error)
        self.assertEqual(first.reason, "stamp-missing")
        self.assertTrue(first.stamp_written)
        self.assertEqual([step.status for step in first.steps], ["ok"])
        self.assertEqual(self.lines(), ["one"])
        stamp = project_setup.stamp_path(self.settings, "demo", project.setup)
        self.assertTrue(stamp.is_file())

        second = project_setup.run_setup(self.settings, project, self.checkout)

        self.assertEqual(second.status, "skipped")
        self.assertEqual(second.reason, "stamp")
        self.assertEqual(second.steps, [])
        self.assertEqual(self.lines(), ["one"])

    def test_command_list_change_reruns(self) -> None:
        first_project = self.project("echo one >> ran.txt")
        project_setup.run_setup(self.settings, first_project, self.checkout)

        second_project = self.project("echo two >> ran.txt")
        result = project_setup.run_setup(self.settings, second_project, self.checkout)

        self.assertEqual(result.status, "ran", result.error)
        self.assertEqual(result.reason, "command-list-changed")
        self.assertEqual(self.lines(), ["one", "two"])

    def test_checkout_change_reruns(self) -> None:
        project = self.project("echo one >> ran.txt")
        project_setup.run_setup(self.settings, project, self.checkout)
        other = self.home / "worktrees" / "other"
        other.mkdir(parents=True)
        (other / "ran.txt").write_text("", encoding="utf-8")

        result = project_setup.run_setup(self.settings, project, other)

        self.assertEqual(result.status, "ran", result.error)
        self.assertEqual(result.reason, "checkout-changed")
        self.assertEqual((other / "ran.txt").read_text(encoding="utf-8"), "one\n")

    def test_failing_command_surfaces_error_and_stops(self) -> None:
        project = self.project(
            "echo before >> ran.txt",
            "sh -c 'exit 3'",
            "echo after >> ran.txt",
        )

        result = project_setup.run_setup(self.settings, project, self.checkout)

        self.assertTrue(result.failed)
        self.assertIn("sh -c 'exit 3'", result.error)
        self.assertIn("exited 3", result.error)
        self.assertEqual(self.lines(), ["before"])
        self.assertEqual([step.status for step in result.steps], ["ok", "failed"])
        self.assertEqual(result.steps[1].exit_code, 3)
        stamp = project_setup.stamp_path(self.settings, "demo", project.setup)
        self.assertFalse(stamp.exists())

    def test_command_timeout_is_reported(self) -> None:
        project = self.project("sleep 5")

        result = project_setup.run_setup(self.settings, project, self.checkout, timeout=1)

        self.assertTrue(result.failed)
        self.assertEqual([step.status for step in result.steps], ["timeout"])
        self.assertIn("timed out after 1s", result.error)

    def test_missing_checkout_fails_without_running(self) -> None:
        project = self.project("echo one >> ran.txt")
        with mock.patch("agentsctl.project_setup.subprocess.run") as run:
            result = project_setup.run_setup(
                self.settings, project, self.home / "missing"
            )
        run.assert_not_called()
        self.assertTrue(result.failed)
        self.assertIn("checkout not found", result.error)


class ProjectDoctorTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.checkout = self.home / "projects" / "demo"
        self.checkout.mkdir(parents=True)
        self.ran = self.checkout / "ran.txt"
        config = {
            "agents": {"ops": {"role": "Org infrastructure engineer"}},
            "projects": {
                "demo": {
                    "path": str(self.checkout),
                    "contributors": [],
                    "setup": ["echo doctor >> ran.txt"],
                }
            },
            "schedules": [],
        }
        path = self.home / "system" / "config" / "org.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(config), encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def doctor(self, *extra: str):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--home", str(self.home), "project", "doctor", *extra])
        return code, out.getvalue(), err.getvalue()

    def test_doctor_bypasses_stamp(self) -> None:
        project = ProjectConfig(
            slug="demo", path=str(self.checkout), setup=["echo doctor >> ran.txt"]
        )
        cached = project_setup.run_setup(self.settings, project, self.checkout)
        self.assertEqual(cached.status, "ran", cached.error)
        self.assertEqual(self.ran.read_text(encoding="utf-8"), "doctor\n")

        code, out, err = self.doctor("--project", "demo", "--json")

        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertTrue(payload["ok"])
        self.assertEqual([item["status"] for item in payload["projects"]], ["ran"])
        self.assertEqual(self.ran.read_text(encoding="utf-8"), "doctor\ndoctor\n")

    def test_doctor_exit_is_nonzero_on_failure(self) -> None:
        config = {
            "agents": {"ops": {"role": "Org infrastructure engineer"}},
            "projects": {
                "demo": {
                    "path": str(self.checkout),
                    "contributors": [],
                    "setup": ["sh -c 'exit 4'"],
                }
            },
            "schedules": [],
        }
        (self.home / "system" / "config" / "org.json").write_text(
            json.dumps(config), encoding="utf-8"
        )

        code, out, err = self.doctor("--project", "demo")

        self.assertEqual(code, 1, err)
        self.assertIn("FAILED", out)
        self.assertIn("exited 4", out)

    def test_doctor_without_projects_reports_clean(self) -> None:
        config = {
            "agents": {"ops": {"role": "Org infrastructure engineer"}},
            "projects": {"demo": {"path": str(self.checkout), "contributors": []}},
            "schedules": [],
        }
        (self.home / "system" / "config" / "org.json").write_text(
            json.dumps(config), encoding="utf-8"
        )

        code, out, err = self.doctor("--json")

        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["projects"], [])


class RunnerSetupTests(unittest.TestCase):
    """The runner wires setup in before the agent process starts."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self.checkout = self.home / "projects" / "demo"
        self.checkout.mkdir(parents=True)
        self.ran = self.checkout / "ran.txt"
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.mailbox = Mailbox(self.settings.mail_dir)
        self.agent = AgentConfig(name="ops", role="Org infrastructure engineer")

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def org_for(self, *commands: str) -> Org:
        project = ProjectConfig(slug="demo", path=str(self.checkout), setup=list(commands))
        return Org(
            agents={"ops": self.agent},
            projects={"demo": project},
            schedules=[],
            defaults={},
            source=self.home / "system" / "config" / "org.json",
        )

    def run_once(self, org: Org, *, execute: list | None = None):
        message_id = inbox.enqueue(
            self.conn,
            Envelope(
                to="ops",
                sender="human",
                type="task",
                subject="setup fixture",
                body="setup fixture",
                project="demo",
            ),
            self.mailbox,
        )
        inbox.claim(self.conn, "ops", 600)
        message = self.conn.execute(
            "SELECT * FROM messages WHERE id = ?", (message_id,)
        ).fetchone()

        def fake_execute(**kwargs):
            kwargs["usage_path"].write_text("{}", encoding="utf-8")
            kwargs["transcript_path"].write_text("", encoding="utf-8")
            kwargs["log_path"].write_text("", encoding="utf-8")
            kwargs["result_path"].write_text(
                json.dumps({"status": "done", "summary": "ok"}), encoding="utf-8"
            )
            if execute is not None:
                execute.append(1)
            return runner.ExecResult(exit_code=0, last_text="", usage={}, timed_out=False, error=None)

        with mock.patch.object(runner, "_execute_job", side_effect=fake_execute), mock.patch.object(
            runner, "_journal"
        ), mock.patch.object(runner, "_persist_memories"), mock.patch.object(
            runner, "_enqueue_actions"
        ):
            outcome = runner.run_message(
                conn=self.conn,
                settings=self.settings,
                org=org,
                message=message,
                mailbox=self.mailbox,
            )
        return outcome, trace.read_trace(self.settings.runtime_dir, outcome.run_id)

    def test_setup_runs_once_then_the_stamp_skips_it(self) -> None:
        org = self.org_for("echo setup >> ran.txt")
        executed: list = []

        first, events = self.run_once(org, execute=executed)
        self.assertEqual(first.status, "done", first.error)
        self.assertEqual(len(executed), 1)
        self.assertEqual(self.ran.read_text(encoding="utf-8"), "setup\n")
        steps = [entry["step"] for entry in events]
        self.assertIn("setup.preflight", steps)
        self.assertIn("setup.command", steps)
        preflight = next(entry for entry in events if entry["step"] == "setup.preflight")
        self.assertEqual(preflight["status"], "ran")

        second, events = self.run_once(org, execute=executed)
        self.assertEqual(second.status, "done", second.error)
        self.assertEqual(len(executed), 2)
        self.assertEqual(self.ran.read_text(encoding="utf-8"), "setup\n")
        preflight = next(entry for entry in events if entry["step"] == "setup.preflight")
        self.assertEqual(preflight["status"], "skipped")
        self.assertEqual(preflight["reason"], "stamp")

    def test_absent_setup_keeps_the_run_clean(self) -> None:
        org = self.org_for()
        executed: list = []

        outcome, events = self.run_once(org, execute=executed)

        self.assertEqual(outcome.status, "done", outcome.error)
        self.assertEqual(len(executed), 1)
        self.assertFalse(project_setup.stamps_dir(self.settings).exists())
        self.assertFalse([entry for entry in events if entry["step"].startswith("setup.")])

    def test_failing_setup_fails_the_run_before_spawning(self) -> None:
        org = self.org_for("echo before >> ran.txt", "sh -c 'exit 7'")
        executed: list = []

        outcome, events = self.run_once(org, execute=executed)

        self.assertEqual(outcome.status, "failed")
        self.assertEqual(executed, [])
        self.assertIn("sh -c 'exit 7'", outcome.error)
        self.assertIn("exited 7", outcome.error)
        self.assertEqual(self.ran.read_text(encoding="utf-8"), "before\n")
        row = self.conn.execute(
            "SELECT status, error FROM runs WHERE id = ?", (outcome.run_id,)
        ).fetchone()
        self.assertEqual(row["status"], "failed")
        self.assertIn("exited 7", row["error"])
        preflight = next(entry for entry in events if entry["step"] == "setup.preflight")
        self.assertEqual(preflight["status"], "failed")


class SetupExplainTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.message_id = inbox.enqueue(
            self.conn,
            Envelope(to="ops", sender="main", type="task", subject="setup", body="setup"),
            Mailbox(self.settings.mail_dir),
        )
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, status, exit_code, stop_cause,"
            " started_at, ended_at) VALUES (?,?,?,?,?,?,?,?)",
            (
                "run_setup",
                self.message_id,
                "ops",
                "failed",
                None,
                "setup_failed",
                "2026-11-28T03:00:00.000Z",
                "2026-11-28T03:00:01.000Z",
            ),
        )
        self.conn.commit()

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def test_setup_rows_appear_in_runs_explain(self) -> None:
        run_trace = trace.RunTrace(self.settings.runtime_dir, "run_setup", self.message_id)
        run_trace.record_setup(
            {
                "project": "demo",
                "checkout": "/tmp/demo",
                "status": "failed",
                "reason": "stamp-missing",
                "commands": ["echo one", "sh -c 'exit 3'"],
                "duration_ms": 12.5,
                "steps": [
                    {
                        "command": "echo one",
                        "status": "ok",
                        "exit_code": 0,
                        "duration_ms": 5.0,
                    },
                    {
                        "command": "sh -c 'exit 3'",
                        "status": "failed",
                        "exit_code": 3,
                        "duration_ms": 7.5,
                        "output": "boom",
                    },
                ],
            }
        )

        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = cli.main(["--home", str(self.home), "runs", "explain", "run_setup", "--json"])

        self.assertEqual(code, 0)
        payload = json.loads(out.getvalue())
        steps = [item["step"] for item in payload["timeline"]]
        self.assertEqual(steps, ["run.start", "setup.preflight", "setup.command", "setup.command", "run.stop"])
        preflight, first, second = payload["timeline"][1:4]
        self.assertEqual(preflight["status"], "failed")
        self.assertIn("reason=stamp-missing", preflight["detail"])
        self.assertIn("commands=2", preflight["detail"])
        self.assertEqual((first["tool"], first["status"]), ("echo one", "ok"))
        self.assertEqual((second["tool"], second["status"]), ("sh -c 'exit 3'", "failed"))
        self.assertIn("exit=3", second["detail"])
        self.assertEqual(second["duration_ms"], 7.5)


class ProjectGitIdentityTests(unittest.TestCase):
    """WI-4c: project bootstrap sets a repo-local git identity when unset."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.projects = self.home / "projects"
        self.projects.mkdir()
        config_dir = self.home / "system" / "config"
        config_dir.mkdir(parents=True)
        self.org_path = config_dir / "org.json"
        self.org_path.write_text(
            json.dumps({
                "agents": {"main": {}, "pm": {}, "implementer": {}, "reviewer": {}, "generalist": {}},
                "projects": {},
                "workspace": {"extra_dirs": [str(self.projects)]},
            }),
            encoding="utf-8",
        )
        templates = Path(__file__).resolve().parents[2] / "shared" / "templates" / "project"
        self.settings = Settings(
            home=self.home,
            file_env={"AGENTS_TEMPLATES_DIR": str(templates)},
            env={},
        )
        self.org = Org.load(self.org_path)
        # Parent CLI environments can inject a global identity through
        # GIT_CONFIG_*; clear it so this test proves the repo-local default.
        injected = {
            key: os.environ.pop(key)
            for key in list(os.environ)
            if key.startswith(("GIT_CONFIG_", "GIT_AUTHOR_", "GIT_COMMITTER_"))
        }
        self.addCleanup(os.environ.update, injected)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _fake_gh(self, args, cwd=None, input_text=None):
        if args[:2] == ["repo", "view"]:
            return subprocess.CompletedProcess(args, 1, "", "")
        if args[:2] == ["repo", "create"]:
            return subprocess.CompletedProcess(args, 0, "", "")
        if args[0] == "api":
            return subprocess.CompletedProcess(args, 0, "", "")
        return subprocess.CompletedProcess(args, 1, "", "unexpected")

    def test_project_new_sets_repo_local_git_identity(self) -> None:
        plan = project.build_plan(
            self.settings,
            self.org,
            slug="demo-id",
            projects_dir=self.projects,
            template="static",
            purpose="Demo",
        )
        real_git = project._git

        def fake_git(path, args):
            if args[:1] == ["push"]:
                return subprocess.CompletedProcess(["git", *args], 0, "", "")
            return real_git(path, args)

        with mock.patch.object(project, "_gh", side_effect=self._fake_gh), mock.patch.object(
            project, "gh_available", return_value=True
        ), mock.patch.object(project, "_git", side_effect=fake_git):
            project.apply_plan(self.settings, self.org, plan)
        checkout = self.projects / "demo-id"
        values = {}
        for key in ("user.name", "user.email"):
            values[key] = subprocess.run(
                ["git", "-C", str(checkout), "config", "--local", "--get", key],
                capture_output=True,
                text=True,
            ).stdout.strip()
        self.assertEqual("agentsctl", values["user.name"])
        self.assertEqual("agentsctl@localhost", values["user.email"])
        # The bootstrap commit still exists and the new identity is usable.
        committed = subprocess.run(
            ["git", "-C", str(checkout), "rev-list", "--count", "HEAD"],
            capture_output=True,
            text=True,
        )
        self.assertEqual("1", committed.stdout.strip())


if __name__ == "__main__":
    unittest.main()
