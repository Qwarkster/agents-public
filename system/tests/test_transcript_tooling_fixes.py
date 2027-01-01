"""Focused tests for the 2026-12-26 transcript-tooling proposals P1/P2/P4/P5/P7.

Run with:
    python3 -m unittest system.tests.test_transcript_tooling_fixes -v
"""

from __future__ import annotations

import contextlib
import io
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from system.agentsctl import (
    cli,
    fileview,
    finish,
    guard_rules,
    prompts,
    result_guard,
    runner,
    selfcheck,
    skills,
)
from system.agentsctl.config import AgentConfig, Org, Settings

REPO_ROOT = Path(__file__).resolve().parents[2]


def _capture(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli.main(argv)
    return code, out.getvalue(), err.getvalue()


class Fixture(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="tooling-fixes-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.home = self.root / "home"
        self.home.mkdir()
        self.agent = AgentConfig(name="ops", role="Org infrastructure engineer")
        self.org_data = {
            "agents": {"ops": {}},
            "projects": {
                "here": {"path": str(self.home)},
                "gone": {"path": str(self.root / "missing-project")},
            },
        }
        self.org_path = self.home / "system" / "config" / "org.json"
        self.org_path.parent.mkdir(parents=True, exist_ok=True)
        self.org_path.write_text(json.dumps(self.org_data), encoding="utf-8")
        self.org = Org.load(self.org_path)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.profile = self.agent.profile_dir(self.home)
        self.profile.mkdir(parents=True, exist_ok=True)


class P1LinkedSkillTests(Fixture):
    def _shared(self, name: str, category: str = "workflow") -> Path:
        path = self.home / "shared" / "skills" / category / name / "SKILL.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            f"---\nname: {name}\ndescription: Use when {name} applies.\n---\nBODY\n",
            encoding="utf-8",
        )
        return path

    def test_materialize_linked_skills_links_shared_skill(self) -> None:
        target = self._shared("inbox-task-intake")
        overlay = skills.materialize_linked_skills(
            self.home,
            "main",
            ["inbox-task-intake", "missing-skill"],
            self.home / "runtime",
        )
        self.assertIsNotNone(overlay)
        link = overlay / ".github" / "skills" / "inbox-task-intake" / "SKILL.md"
        self.assertTrue(link.is_symlink())
        self.assertEqual(target.resolve(), link.resolve())
        self.assertFalse((overlay / ".github" / "skills" / "missing-skill").exists())

    def test_materialize_drops_stale_links(self) -> None:
        self._shared("alpha")
        self._shared("beta")
        runtime = self.home / "runtime"
        first = skills.materialize_linked_skills(
            self.home, "main", ["alpha"], runtime
        )
        self.assertTrue((first / ".github" / "skills" / "alpha" / "SKILL.md").is_symlink())
        second = skills.materialize_linked_skills(
            self.home, "main", ["beta"], runtime
        )
        self.assertFalse((second / ".github" / "skills" / "alpha").exists())
        self.assertTrue((second / ".github" / "skills" / "beta" / "SKILL.md").is_symlink())

    def test_profile_skill_keeps_precedence_over_linked_shared(self) -> None:
        self._shared("inbox-task-intake")
        profile_file = self.profile / ".github" / "skills" / "inbox-task-intake" / "SKILL.md"
        profile_file.parent.mkdir(parents=True, exist_ok=True)
        profile_file.write_text("---\nname: inbox-task-intake\n---\nPROFILE\n", encoding="utf-8")
        target, failure = prompts.skill_body_resolution(
            self.profile, self.home, "inbox-task-intake", ["inbox-task-intake"]
        )
        self.assertIsNone(failure)
        self.assertEqual(profile_file, target[1])

    def test_materialize_without_links_returns_none(self) -> None:
        self.assertIsNone(
            skills.materialize_linked_skills(self.home, "main", [], self.home / "runtime")
        )


class P2FinishTests(Fixture):
    def setUp(self) -> None:
        super().setUp()
        self.run_id = "run_finish_test"
        self.result_path = self.home / "runtime" / "out" / self.run_id / "result.json"
        self.result_path.parent.mkdir(parents=True, exist_ok=True)
        self.result_path.write_text(
            json.dumps({"status": "failed", "summary": "", "checkpoint": True, "cause": "incomplete_run"}),
            encoding="utf-8",
        )

    def _finish(self, **fields):
        base = {
            "status": "done",
            "summary": "did the thing",
            "verify": None,
            "artifacts": [],
            "questions": [],
            "recommendation": None,
            "next_actions": [],
            "memories": [],
        }
        base.update(fields)
        journal = base.pop("journal", [])
        return finish.finish(
            settings=self.settings,
            org=self.org,
            conn=None,
            agent_name="ops",
            result_path=self.result_path,
            fields=base,
            repo_work=True,
            journal=journal,
        )

    def test_done_repo_work_without_verify_refuses_and_keeps_checkpoint(self) -> None:
        report = self._finish(verify=None)
        self.assertFalse(report["ok"])
        self.assertFalse(report["written"])
        self.assertIn(result_guard.VERIFY_ERROR, report["errors"])
        on_disk = json.loads(self.result_path.read_text(encoding="utf-8"))
        self.assertTrue(on_disk.get("checkpoint"))

    def test_done_repo_work_with_verify_writes_result_and_journal(self) -> None:
        report = self._finish(
            verify="python3 -m unittest system.tests.test_transcript_tooling_fixes -v",
            artifacts=[finish.parse_artifact("pr|https://example.invalid/pr/1|change")],
            journal=["finished via helper"],
        )
        self.assertTrue(report["ok"], report["errors"])
        self.assertTrue(report["written"])
        data = json.loads(self.result_path.read_text(encoding="utf-8"))
        self.assertEqual("done", data["status"])
        self.assertNotIn("checkpoint", data)
        self.assertIn("verify", data)
        self.assertEqual("https://example.invalid/pr/1", data["artifacts"][0]["url"])
        self.assertTrue(report["journal"])
        self.assertTrue(Path(report["journal"][0]).is_file())

    def test_cli_finish_validates_and_writes(self) -> None:
        code, out, err = _capture([
            "--home", str(self.home), "finish", "--run", self.run_id,
            "--agent", "ops", "--status", "done", "--summary", "cli write",
        ])
        self.assertEqual(2, code, out + err)
        self.assertIn("verify", out + err)
        code, out, err = _capture([
            "--home", str(self.home), "finish", "--run", self.run_id,
            "--agent", "ops", "--status", "done", "--summary", "cli write",
            "--verify", "true",
        ])
        self.assertEqual(0, code, out + err)
        data = json.loads(self.result_path.read_text(encoding="utf-8"))
        self.assertEqual("cli write", data["summary"])
        self.assertEqual("true", data["verify"])

    def test_parse_helpers(self) -> None:
        self.assertEqual(
            {"type": "pr", "url": "https://x/y", "description": "d"},
            finish.parse_artifact("pr|https://x/y|d"),
        )
        self.assertEqual(
            {"to": ["a", "b"], "subject": "s", "body": "b"},
            finish.parse_outbox("a,b|s|b"),
        )
        with self.assertRaises(finish.FinishError):
            finish.parse_outbox("missing-pipes")

    def test_summary_file_writes_summary_without_shell_quoting(self) -> None:
        summary_path = self.root / "summary.md"
        summary_path.write_text('line one\nline "two"\n', encoding="utf-8")
        code, out, err = _capture([
            "--home", str(self.home), "finish", "--run", self.run_id,
            "--agent", "ops", "--status", "done",
            "--summary-file", str(summary_path), "--verify", "true",
        ])
        self.assertEqual(0, code, out + err)
        data = json.loads(self.result_path.read_text(encoding="utf-8"))
        self.assertEqual('line one\nline "two"', data["summary"])

    def test_omitted_summary_preserves_existing_summary(self) -> None:
        code, out, err = _capture([
            "--home", str(self.home), "finish", "--run", self.run_id,
            "--agent", "ops", "--status", "done", "--summary", "keep me",
            "--verify", "old-cmd",
        ])
        self.assertEqual(0, code, out + err)
        code, out, err = _capture([
            "--home", str(self.home), "finish", "--run", self.run_id,
            "--agent", "ops", "--status", "done", "--verify", "new-cmd",
        ])
        self.assertEqual(0, code, out + err)
        data = json.loads(self.result_path.read_text(encoding="utf-8"))
        self.assertEqual("keep me", data["summary"])
        self.assertEqual("new-cmd", data["verify"])

    def test_verify_only_updates_only_verify_fields(self) -> None:
        code, out, err = _capture([
            "--home", str(self.home), "finish", "--run", self.run_id,
            "--agent", "ops", "--status", "done", "--summary", "kept",
            "--verify", "old-cmd", "--artifact", "pr|https://x/1|a",
            "--next-action", '{"to":"pm","type":"task","subject":"merge"}',
        ])
        self.assertEqual(0, code, out + err)
        before = json.loads(self.result_path.read_text(encoding="utf-8"))
        code, out, err = _capture([
            "--home", str(self.home), "finish", "--run", self.run_id,
            "--agent", "ops", "--status", "done", "--verify-only",
            "--verify", "new-cmd",
        ])
        self.assertEqual(0, code, out + err)
        data = json.loads(self.result_path.read_text(encoding="utf-8"))
        self.assertEqual("kept", data["summary"])
        self.assertEqual("new-cmd", data["verify"])
        self.assertEqual("done", data["status"])
        self.assertEqual(before["artifacts"], data["artifacts"])
        self.assertEqual(before["next_actions"], data["next_actions"])

    def test_from_json_merges_result_object(self) -> None:
        doc = {
            "status": "done",
            "summary": "from json",
            "verify": "true",
            "artifacts": [{"type": "pr", "url": "https://x/2", "description": "d"}],
            "next_actions": [{"to": "pm", "type": "task", "subject": "merge it"}],
            "answer": {"body": "yes"},
        }
        json_path = self.root / "result-input.json"
        json_path.write_text(json.dumps(doc), encoding="utf-8")
        code, out, err = _capture([
            "--home", str(self.home), "finish", "--run", self.run_id,
            "--agent", "ops", "--from-json", str(json_path),
        ])
        self.assertEqual(0, code, out + err)
        data = json.loads(self.result_path.read_text(encoding="utf-8"))
        self.assertEqual("from json", data["summary"])
        self.assertEqual("https://x/2", data["artifacts"][0]["url"])
        self.assertEqual("pm", data["next_actions"][0]["to"])
        self.assertEqual({"body": "yes"}, data["answer"])
        self.assertEqual("true", data["verify"])

    def test_next_action_file_accepts_json_array(self) -> None:
        actions_path = self.root / "actions.json"
        actions_path.write_text(
            json.dumps([
                {"to": "pm", "type": "task", "subject": "a"},
                {"to": "ops", "type": "task", "subject": "b"},
            ]),
            encoding="utf-8",
        )
        code, out, err = _capture([
            "--home", str(self.home), "finish", "--run", self.run_id,
            "--agent", "ops", "--status", "done", "--summary", "s",
            "--verify", "true", "--next-action-file", str(actions_path),
        ])
        self.assertEqual(0, code, out + err)
        data = json.loads(self.result_path.read_text(encoding="utf-8"))
        self.assertEqual(
            ["a", "b"], [item["subject"] for item in data["next_actions"]]
        )

    def test_verify_only_refuses_checkpoint_without_existing_result(self) -> None:
        code, out, err = _capture([
            "--home", str(self.home), "finish", "--run", self.run_id,
            "--agent", "ops", "--status", "done", "--verify-only",
            "--verify", "true",
        ])
        self.assertNotEqual(0, code)
        self.assertIn("--verify-only needs an existing result.json", out + err)


class P4OutboundBodyTests(Fixture):
    def test_guard_reads_body_file_through_tmpdir(self) -> None:
        body = self.root / "body.md"
        body.write_text("hello body", encoding="utf-8")
        with mock.patch.dict("os.environ", {"TMPDIR": str(self.root)}):
            text = guard_rules._read_body_file("$TMPDIR/body.md", str(self.home))
        self.assertEqual("hello body", text)

    def test_run_env_points_tmpdir_at_visible_runtime_dir(self) -> None:
        env = runner.run_env(self.settings, self.agent, self.profile)
        tmpdir = Path(env["TMPDIR"])
        self.assertEqual((self.home / "runtime" / "tmp").resolve(), tmpdir.resolve())
        self.assertTrue(tmpdir.is_dir())


class P5WorkdirPreflightTests(Fixture):
    def test_ensure_run_workdir_recreates_missing_dir(self) -> None:
        missing = self.home / "worktrees" / "task" / "worktree"
        path, detail = runner.ensure_run_workdir(missing, self.home)
        self.assertEqual(missing, path)
        self.assertTrue(missing.is_dir())
        self.assertEqual("recreated", detail["action"])

    def test_ensure_run_workdir_existing_dir_is_untouched(self) -> None:
        path, detail = runner.ensure_run_workdir(self.home, self.root)
        self.assertEqual(self.home, path)
        self.assertIsNone(detail)

    def test_ensure_run_workdir_falls_back_when_mkdir_fails(self) -> None:
        blocker = self.home / "blocker"
        blocker.write_text("file", encoding="utf-8")
        missing = blocker / "child"
        path, detail = runner.ensure_run_workdir(missing, self.home)
        self.assertEqual(self.home, path)
        self.assertEqual("fallback", detail["action"])

    def test_bwrap_chdir_path_parses_tool_error(self) -> None:
        text = (
            '{"content": "bwrap: Can\'t chdir to /home/user/projects/x.worktrees/t: '
            'No such file or directory\\n"}'
        )
        self.assertEqual(
            "/home/user/projects/x.worktrees/t", runner.bwrap_chdir_path(text)
        )
        self.assertIsNone(runner.bwrap_chdir_path("ordinary error"))


class P7ProjectPathCheckTests(Fixture):
    def test_selfcheck_flags_missing_project_path(self) -> None:
        check = selfcheck._check_project_paths(self.settings)
        self.assertFalse(check["ok"])
        self.assertIn("gone=", check["detail"])

    def test_selfcheck_passes_when_all_paths_resolve(self) -> None:
        data = {
            "agents": {"ops": {}},
            "projects": {"here": {"path": str(self.home)}},
        }
        self.org_path.write_text(json.dumps(data), encoding="utf-8")
        check = selfcheck._check_project_paths(self.settings)
        self.assertTrue(check["ok"], check["detail"])


class P3FileviewSandboxMessageTests(Fixture):
    def test_outside_path_message_suggests_tmpdir_and_names_tmp_privacy(self) -> None:
        with mock.patch.dict(
            "os.environ", {"TMPDIR": str(self.home / "runtime" / "tmp")}
        ):
            with self.assertRaises(fileview.ViewError) as ctx:
                fileview.read(self.settings, {"path": "/var/tmp/outbox-shot.png"}, self.org)
        message = str(ctx.exception)
        self.assertIn("/var/tmp/outbox-shot.png", message)
        self.assertIn("$TMPDIR", message)
        self.assertIn("runtime/tmp", message)
        self.assertIn("agents/<agent>/artifacts/", message)
        self.assertIn("private per bash call", message)


if __name__ == "__main__":
    unittest.main()
