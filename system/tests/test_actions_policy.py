"""Guard tests for the total GitHub Actions ban.

Run with: python3 -m unittest system.tests.test_actions_policy -v
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "system" / "tools"))

import check_actions_policy as policy  # noqa: E402


class TriggerTests(unittest.TestCase):
    def test_dispatch_only_is_a_violation(self) -> None:
        text = "name: tests\n\non:\n  workflow_dispatch:\n\njobs:\n  t:\n    runs-on: ubuntu-latest\n"
        self.assertEqual(policy.triggers(text), ["workflow_dispatch"])
        problems = policy.workflow_violations({"tests.yml": text})
        self.assertEqual(len(problems), 1)
        self.assertIn("workflow_dispatch", problems[0])
        self.assertIn("banned", problems[0])

    def test_push_and_pr_are_violations(self) -> None:
        text = "on:\n  push:\n    branches: [main]\n  pull_request:\n\njobs: {}\n"
        self.assertEqual(policy.triggers(text), ["push", "pull_request"])
        self.assertTrue(policy.workflow_violations({"ci.yml": text}))

    def test_schedule_is_a_violation(self) -> None:
        text = "on:\n  schedule:\n    - cron: '0 6 * * *'\n  workflow_dispatch:\n\njobs: {}\n"
        problems = policy.workflow_violations({"nightly.yml": text})
        self.assertEqual(len(problems), 1)
        self.assertIn("schedule", problems[0])

    def test_inline_list_is_parsed(self) -> None:
        self.assertEqual(policy.triggers("on: [push, workflow_dispatch]\njobs: {}\n"), ["push", "workflow_dispatch"])

    def test_require_ci_true_is_a_violation(self) -> None:
        config = {"projects": {"demo": {"merge_policy": {"require_ci": True}}}}
        problems = policy.registry_violations(config)
        self.assertEqual(len(problems), 1)
        self.assertIn("demo", problems[0])

    def test_require_ci_true_with_dispatch_only_ci_is_a_violation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self._write_workflow(
                Path(tmp),
                "tests.yml",
                "on:\n  workflow_dispatch:\n\njobs: {}\n",
            )
            config = {
                "projects": {
                    "demo": {
                        "path": tmp,
                        "merge_policy": {"require_ci": True},
                    }
                }
            }
            problems = policy.registry_violations(config)
        self.assertEqual(len(problems), 1)
        self.assertIn("require_ci", problems[0])

    def test_require_ci_true_with_real_ci_is_still_a_violation(self) -> None:
        # Release-only policy: real CI triggers do not justify a CI gate.
        with tempfile.TemporaryDirectory() as tmp:
            self._write_workflow(
                Path(tmp),
                "tests.yml",
                "on:\n  push:\n    branches: [nextdev]\n  pull_request:\n  workflow_dispatch:\n\njobs: {}\n",
            )
            config = {
                "projects": {
                    "upstream-app": {
                        "path": tmp,
                        "merge_policy": {"require_ci": True},
                    }
                }
            }
            self.assertEqual(len(policy.registry_violations(config)), 1)
            self.assertEqual(len(policy.local_violations(config)), 1)

    def test_tag_and_release_workflow_is_a_violation(self) -> None:
        text = "on:\n  push:\n    tags: ['v*']\n  release:\n    types: [published]\n  workflow_dispatch:\n\njobs: {}\n"
        problems = policy.workflow_violations({"release.yml": text})
        self.assertEqual(len(problems), 1)
        self.assertIn("push, release, workflow_dispatch", problems[0])

    def test_empty_workflow_set_is_clean(self) -> None:
        self.assertEqual(policy.workflow_violations({}), [])

    def test_push_with_tags_and_branches_is_a_violation(self) -> None:
        text = "on:\n  push:\n    tags: ['v*']\n    branches: [main]\n\njobs: {}\n"
        problems = policy.workflow_violations({"release.yml": text})
        self.assertEqual(len(problems), 1)
        self.assertIn("push", problems[0])

    def test_workflow_call_only_is_a_violation(self) -> None:
        problems = policy.workflow_violations({"reuse.yml": "on:\n  workflow_call:\n\njobs: {}\n"})
        self.assertEqual(len(problems), 1)

    def test_require_ci_false_is_clean(self) -> None:
        config = {"projects": {"demo": {"merge_policy": {"require_ci": False}}}}
        self.assertEqual(policy.registry_violations(config), [])

    @staticmethod
    def _write_workflow(root: Path, name: str, text: str) -> None:
        wfdir = root / ".github" / "workflows"
        wfdir.mkdir(parents=True, exist_ok=True)
        (wfdir / name).write_text(text, encoding="utf-8")

    def test_live_registry_is_clean(self) -> None:
        import json

        config = json.loads(policy.CONFIG.read_text(encoding="utf-8"))
        self.assertEqual(policy.registry_violations(config), [])

    def test_registry_path_honors_site_override(self) -> None:
        with mock.patch.dict(os.environ, {"AGENTS_ORG_CONFIG": "/tmp/site-org.json"}):
            self.assertEqual(policy.registry_path(), Path("/tmp/site-org.json"))
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AGENTS_ORG_CONFIG", None)
            self.assertEqual(policy.registry_path(), policy.CONFIG)

    def test_local_check_has_no_require_ci_exemption(self) -> None:
        text = "on:\n  push:\n    branches: [main]\n  pull_request:\n\njobs: {}\n"
        with tempfile.TemporaryDirectory() as tmp:
            self._write_workflow(Path(tmp), "ci.yml", text)
            config = {
                "projects": {
                    "gated": {
                        "path": tmp,
                        "merge_policy": {"require_ci": True},
                    }
                }
            }
            problems = policy.local_violations(config)
        self.assertEqual(len(problems), 1)
        self.assertIn("gated/ci.yml", problems[0])
        self.assertIn("push", problems[0])

    def test_deleted_on_origin_main_is_clean_despite_a_stale_checkout(self) -> None:
        """A checkout behind origin/main still holds the old file; trust origin/main."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_workflow(root, "tests.yml", "on:\n  push:\n  pull_request:\n\njobs: {}\n")
            run = lambda *args: subprocess.run(  # noqa: E731
                ["git", "-C", tmp, "-c", "user.email=t@example.com", "-c", "user.name=t", *args],
                check=True,
                capture_output=True,
            )
            run("init", "-q")
            run("add", "-A")
            run("commit", "-qm", "add workflow")
            (root / ".github" / "workflows" / "tests.yml").unlink()
            run("commit", "-qam", "delete workflow")
            run("update-ref", "refs/remotes/origin/main", "HEAD")
            self._write_workflow(root, "tests.yml", "on:\n  push:\n  pull_request:\n\njobs: {}\n")
            self.assertEqual(policy._workflow_texts(root), {})
            self.assertEqual(policy.local_violations({"projects": {"demo": {"path": tmp}}}), [])

    @staticmethod
    def _public_mirror_reason() -> str | None:
        """The public test mirror intentionally carries tests.yml."""
        reason = "public test mirror intentionally carries tests.yml"
        if os.environ.get("AGENTS_PUBLIC_MIRROR", "").lower() in {"1", "true", "yes"}:
            return reason
        runner = REPO_ROOT / "system" / "tests" / "run_public_suite.py"
        workflow = REPO_ROOT / ".github" / "workflows" / "tests.yml"
        if runner.is_file() and workflow.is_file():
            return reason
        return None

    def test_org_repo_has_no_workflows(self) -> None:
        reason = self._public_mirror_reason()
        if reason:
            self.skipTest(reason)
        wfdir = REPO_ROOT / ".github" / "workflows"
        files = sorted(p.name for p in wfdir.glob("*.y*ml")) if wfdir.is_dir() else []
        self.assertEqual(files, [])


class GitTimeoutTests(unittest.TestCase):
    """Git probes are time-bounded so a contended disk cannot stall selfcheck."""

    def test_ls_tree_timeout_falls_back_to_checkout(self) -> None:
        text = "on:\n  push:\n\njobs: {}\n"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".git").mkdir()
            TriggerTests._write_workflow(root, "tests.yml", text)
            calls: list[tuple] = []

            def fake_run(cmd, **kwargs):
                calls.append((cmd, kwargs))
                raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout"))

            with mock.patch.object(policy.subprocess, "run", side_effect=fake_run):
                files = policy._workflow_texts(root)
            self.assertEqual(files, {"tests.yml": text})
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][1]["timeout"], policy.GIT_TIMEOUT_SECONDS)
            with mock.patch.object(policy.subprocess, "run", side_effect=fake_run):
                problems = policy.local_violations(
                    {"projects": {"demo": {"path": tmp}}}
                )
            self.assertEqual(len(problems), 1)
            self.assertIn("demo/tests.yml", problems[0])

    def test_show_timeout_reads_local_checkout_copy(self) -> None:
        text = "on:\n  pull_request:\n\njobs: {}\n"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".git").mkdir()
            TriggerTests._write_workflow(root, "ci.yml", text)
            calls: list[tuple] = []

            def fake_run(cmd, **kwargs):
                calls.append((cmd, kwargs))
                if "ls-tree" in cmd:
                    return subprocess.CompletedProcess(
                        cmd, 0, ".github/workflows/ci.yml\n", ""
                    )
                raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout"))

            with mock.patch.object(policy.subprocess, "run", side_effect=fake_run):
                files = policy._workflow_texts(root)
            self.assertEqual(files, {"ci.yml": text})
            self.assertEqual(len(calls), 2)
            self.assertTrue(all(call[1]["timeout"] == policy.GIT_TIMEOUT_SECONDS for call in calls))

    def test_timeout_override_and_gh_timeout_response(self) -> None:
        with mock.patch.dict(
            os.environ, {"AGENTS_ACTIONS_POLICY_GIT_TIMEOUT": "2.5"}
        ):
            self.assertEqual(policy._probe_timeout(), 2.5)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AGENTS_ACTIONS_POLICY_GIT_TIMEOUT", None)
            self.assertEqual(policy._probe_timeout(), policy.GIT_TIMEOUT_SECONDS)
        with mock.patch.object(
            policy.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired(["gh"], 30),
        ):
            result = policy._gh("api", "repos/x/y/actions/workflows")
        self.assertEqual(result.returncode, 124)
        self.assertIn("timed out", result.stderr)


class RequiredChecksTests(unittest.TestCase):
    """The guard status may be required on the org repo; nothing else may be."""

    @staticmethod
    def _completed(stdout: str) -> mock.Mock:
        return mock.Mock(returncode=0, stdout=stdout, stderr="")

    def _remote(self, checks_by_repo: dict[str, dict], actions_enabled: bool = False) -> list[str]:
        def fake(*args):
            import json as _json

            slug = "/".join(args[1].split("/")[1:3])
            if args[1].endswith("/actions/workflows"):
                return self._completed('{"workflows": []}')
            if args[1].endswith("/actions/permissions"):
                return self._completed(_json.dumps({"enabled": actions_enabled}))
            if args[1].endswith("/protection"):
                checks = checks_by_repo.get(slug)
                body = {"required_status_checks": checks} if checks is not None else {}
                return self._completed(_json.dumps(body))
            raise AssertionError(args)

        config = {"projects": {"agents": {"repo": "Qwarkster/agents"}, "other": {"repo": "example-org/other"}}}
        with mock.patch.object(policy, "_gh", side_effect=fake):
            return policy.remote_violations(config)

    def test_guard_context_alone_is_allowed_on_the_org_repo(self) -> None:
        problems = self._remote(
            {
                "Qwarkster/agents": {
                    "strict": True,
                    "contexts": ["guard/org-tooling-cap"],
                }
            }
        )
        self.assertEqual(problems, [])

    def test_any_other_required_check_is_a_violation(self) -> None:
        problems = self._remote(
            {
                "Qwarkster/agents": {
                    "strict": True,
                    "contexts": ["guard/org-tooling-cap", "ci"],
                }
            }
        )
        self.assertEqual(len(problems), 1)
        self.assertIn("agents", problems[0])
        self.assertIn("ci", problems[0])
        self.assertNotIn("guard/org-tooling-cap", problems[0])

    def test_enabled_actions_is_a_violation(self) -> None:
        problems = self._remote({}, actions_enabled=True)
        self.assertEqual(len(problems), 2)
        self.assertTrue(all("Actions is enabled" in p for p in problems))

    def test_the_guard_context_is_not_allowed_on_another_project(self) -> None:
        problems = self._remote(
            {
                "example-org/other": {
                    "strict": True,
                    "contexts": ["guard/org-tooling-cap"],
                }
            }
        )
        self.assertEqual(len(problems), 1)
        self.assertIn("other", problems[0])


class TowerRpgExceptionTests(unittest.TestCase):
    """The 2026-12-28 human decision allows Actions for towerrpg only."""

    def test_exempt_set_is_explicit(self) -> None:
        self.assertEqual(policy.ACTIONS_EXEMPT_PROJECTS, frozenset({"towerrpg"}))

    def test_towerrpg_workflows_are_allowed_locally(self) -> None:
        text = "on:\n  push:\n  pull_request:\n\njobs: {}\n"
        with tempfile.TemporaryDirectory() as tmp:
            TriggerTests._write_workflow(Path(tmp), "ci.yml", text)
            config = {
                "projects": {
                    "towerrpg": {"path": tmp},
                    "demo": {"path": tmp},
                }
            }
            problems = policy.local_violations(config)
        self.assertEqual(len(problems), 1)
        self.assertIn("demo/ci.yml", problems[0])
        self.assertNotIn("towerrpg", problems[0])

    def test_towerrpg_may_opt_into_require_ci(self) -> None:
        config = {
            "projects": {
                "towerrpg": {"merge_policy": {"require_ci": True}},
                "demo": {"merge_policy": {"require_ci": True}},
            }
        }
        problems = policy.registry_violations(config)
        self.assertEqual(len(problems), 1)
        self.assertIn("demo", problems[0])
        self.assertNotIn("towerrpg", problems[0])

    def test_towerrpg_placeholder_repo_is_exempt_without_gh_calls(self) -> None:
        config = {"projects": {"towerrpg": {"repo": "example-org/towerrpg"}}}
        with mock.patch.object(policy, "_gh", side_effect=AssertionError("called")):
            self.assertEqual(policy.remote_violations(config), [])

    def test_towerrpg_may_enable_actions_and_require_checks(self) -> None:
        def fake(*args):
            import json as _json

            path = args[1]
            if path.endswith("/actions/workflows"):
                wf = {"id": 1, "name": "CI", "path": ".github/workflows/ci.yml"}
                return mock.Mock(returncode=0, stdout=_json.dumps({"workflows": [wf]}), stderr="")
            if "/contents/.github/workflows/ci.yml" in path:
                import base64

                body = base64.b64encode(b"on:\n  push:\n\njobs: {}\n").decode()
                return mock.Mock(
                    returncode=0,
                    stdout=_json.dumps({"content": body}),
                    stderr="",
                )
            if path.endswith("/actions/permissions"):
                return mock.Mock(returncode=0, stdout='{"enabled": true}', stderr="")
            if path.endswith("/protection"):
                checks = {"strict": True, "contexts": ["ci", "guard/org-tooling-cap"]}
                return mock.Mock(
                    returncode=0,
                    stdout=_json.dumps({"required_status_checks": checks}),
                    stderr="",
                )
            raise AssertionError(args)

        config = {"projects": {"towerrpg": {"repo": "Qwarkster/towerrpg"}}}
        with mock.patch.object(policy, "_gh", side_effect=fake):
            self.assertEqual(policy.remote_violations(config), [])

    def test_other_projects_keep_the_ban(self) -> None:
        def fake(*args):
            import json as _json

            path = args[1]
            if path.endswith("/actions/workflows"):
                return mock.Mock(returncode=0, stdout='{"workflows": []}', stderr="")
            if path.endswith("/actions/permissions"):
                return mock.Mock(
                    returncode=0, stdout=_json.dumps({"enabled": True}), stderr=""
                )
            if path.endswith("/protection"):
                checks = {"strict": True, "contexts": ["ci"]}
                return mock.Mock(
                    returncode=0,
                    stdout=_json.dumps({"required_status_checks": checks}),
                    stderr="",
                )
            raise AssertionError(args)

        config = {"projects": {"other": {"repo": "example-org/other"}}}
        with mock.patch.object(policy, "_gh", side_effect=fake):
            problems = policy.remote_violations(config)
        self.assertEqual(len(problems), 2)
        self.assertTrue(any("Actions is enabled" in p for p in problems))
        self.assertTrue(any("requires status checks" in p for p in problems))


class StaleRegistryTests(unittest.TestCase):
    """A listed workflow whose file is gone cannot trigger and is inert."""

    @staticmethod
    def _remote(content_stderr: str) -> list[str]:
        def fake(*args):
            import json as _json

            path = args[1]
            if path.endswith("/actions/workflows"):
                wf = {"id": 1, "name": "Tests", "path": ".github/workflows/tests.yml"}
                return mock.Mock(returncode=0, stdout=_json.dumps({"workflows": [wf]}), stderr="")
            if "/contents/.github/workflows/tests.yml" in path:
                return mock.Mock(returncode=1, stdout="", stderr=content_stderr)
            if path.endswith("/actions/permissions"):
                return mock.Mock(returncode=0, stdout='{"enabled": false}', stderr="")
            return mock.Mock(returncode=1, stdout="", stderr="gh: Not Found (HTTP 404)")

        config = {"projects": {"demo": {"repo": "example-org/demo"}}}
        with mock.patch.object(policy, "_gh", side_effect=fake):
            return policy.remote_violations(config)

    def test_contents_404_is_not_a_violation(self) -> None:
        self.assertEqual(self._remote("gh: Not Found (HTTP 404)\n"), [])

    def test_other_content_failure_is_still_a_violation(self) -> None:
        problems = self._remote("gh: Resource not accessible (HTTP 403)\n")
        self.assertEqual(len(problems), 1)
        self.assertIn("cannot read workflow", problems[0])


if __name__ == "__main__":
    unittest.main()
