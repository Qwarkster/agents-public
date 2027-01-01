"""SI-128: citation liveness across file, branch, PR, memory-key and message-id.

Run with:  python3 -m unittest system.tests.test_citation_liveness -v
"""

from __future__ import annotations

import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import deviation  # noqa: E402


class Result:
    def __init__(self, status="done", summary="did the work", **kwargs):
        self.status = status
        self.summary = summary
        self.artifacts = kwargs.get("artifacts", [])
        self.questions = kwargs.get("questions", [])
        self.next_actions = kwargs.get("next_actions", [])
        self.memories = kwargs.get("memories", [])


def message(**kwargs) -> dict:
    payload = {
        "id": "msg_dev_1",
        "root_id": "msg_dev_1",
        "type": "report",
        "sender": "main",
        "subject": "report",
        "body": "",
        "project": None,
        "refs_json": "{}",
    }
    payload.update(kwargs)
    return payload


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t", *args],
        check=True,
        capture_output=True,
    )


def _triggers(findings) -> list[str]:
    return [item.trigger for item in findings]


class CitationLivenessTest(unittest.TestCase):
    def evaluate(self, artifacts, **kwargs):
        return deviation.evaluate(
            Result(artifacts=artifacts), kwargs.pop("message", message()), **kwargs
        )

    # -- file ------------------------------------------------------------
    def test_existing_file_is_clean(self) -> None:
        self.assertNotIn("D5", _triggers(self.evaluate([{"type": "file", "url": __file__}])))

    def test_missing_file_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "docs" / "proof.md"
            findings = self.evaluate(
                [{"type": "file", "url": str(missing)}], repo=Path(tmp)
            )
            self.assertIn("D5", _triggers(findings))
            self.assertIn(f"file missing: {missing}", findings[0].observed)

    def test_file_only_on_an_unmerged_pr_head_warns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            copy = repo / "agents" / "ops" / "worktrees" / "task" / "docs" / "proof.md"
            copy.parent.mkdir(parents=True)
            copy.write_text("proof\n", encoding="utf-8")
            findings = self.evaluate(
                [{"type": "file", "url": str(repo / "docs" / "proof.md")}], repo=repo
            )
            self.assertEqual(_triggers(findings), ["D5"])
            self.assertIn("warning: unmerged PR head only", findings[0].observed)
            self.assertIn(f"found at {copy}", findings[0].observed)

    # -- branch ----------------------------------------------------------
    def test_existing_branch_is_clean(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _git(repo, "init", "-q")
            _git(repo, "commit", "--allow-empty", "-qm", "init")
            _git(repo, "branch", "agent/ops/feature")
            for artifact in (
                {"type": "branch", "url": "agent/ops/feature"},
                {"type": "branch", "branch": "agent/ops/feature"},
            ):
                with self.subTest(artifact=artifact):
                    findings = self.evaluate([artifact], repo=repo)
                    self.assertNotIn("D5", _triggers(findings))

    def test_missing_branch_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _git(repo, "init", "-q")
            _git(repo, "commit", "--allow-empty", "-qm", "init")
            findings = self.evaluate(
                [{"type": "branch", "url": "agent/ops/gone"}], repo=repo
            )
            self.assertIn("D5", _triggers(findings))
            self.assertIn("branch missing: agent/ops/gone", findings[0].observed)

    def test_sha_shaped_branch_citation_resolves_as_a_commit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _git(repo, "init", "-q")
            _git(repo, "commit", "--allow-empty", "-qm", "init")
            sha = subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "HEAD"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
            for artifact in (
                {"type": "branch", "url": sha},
                {"type": "branch", "branch": sha},
            ):
                with self.subTest(artifact=artifact):
                    findings = self.evaluate([artifact], repo=repo)
                    self.assertNotIn("D5", _triggers(findings))

    def test_sha_shaped_branch_citation_resolves_against_the_result_repo(self) -> None:
        sha = "b3a9ea8f1e64b306295fc558f2c557eeb3153336"
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _git(repo, "init", "-q")
            _git(repo, "commit", "--allow-empty", "-qm", "init")
            seen = []

            def commit_checker(slug: str, candidate: str) -> bool:
                seen.append((slug, candidate))
                return True

            findings = self.evaluate(
                [
                    {"type": "pr", "url": "https://github.com/Qwarkster/chess-trainer/pull/14"},
                    {"type": "branch", "url": sha},
                ],
                repo=repo,
                pr_checker=lambda _url: True,
                branch_checker=lambda _slug, _branch: False,
                commit_checker=commit_checker,
            )
            self.assertNotIn("D5", _triggers(findings))
            self.assertEqual(seen, [("Qwarkster/chess-trainer", sha)])

    def test_sha_shaped_branch_citation_absent_as_branch_and_commit_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _git(repo, "init", "-q")
            _git(repo, "commit", "--allow-empty", "-qm", "init")
            findings = self.evaluate(
                [{"type": "branch", "url": "deadbeef"}],
                repo=repo,
                commit_checker=lambda _slug, _sha: False,
            )
            self.assertIn("D5", _triggers(findings))
            self.assertIn("branch missing: deadbeef", findings[0].observed)

    def test_deleted_branch_that_was_a_merged_pr_head_is_clean(self) -> None:
        pr_url = "https://github.com/Qwarkster/agents/pull/1516"
        branch = "agent/ops/si-245-guard-approval"
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _git(repo, "init", "-q")
            _git(repo, "commit", "--allow-empty", "-qm", "init")
            findings = self.evaluate(
                [
                    {"type": "pr", "url": pr_url},
                    {"type": "branch", "url": branch, "repo": "Qwarkster/agents"},
                ],
                repo=repo,
                pr_checker=lambda _url: True,
                branch_checker=lambda *_args: False,
                pr_state_checker=lambda _url: {
                    "state": "MERGED",
                    "headRefName": branch,
                    "statusCheckRollup": [],
                },
            )
            self.assertNotIn("D5", _triggers(findings))

    def test_deleted_branch_without_a_matching_merged_pr_still_fails(self) -> None:
        pr_url = "https://github.com/Qwarkster/agents/pull/1516"
        branch = "agent/ops/si-245-guard-approval"
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _git(repo, "init", "-q")
            _git(repo, "commit", "--allow-empty", "-qm", "init")
            for state in (
                {"state": "MERGED", "headRefName": "agent/ops/other"},
                {"state": "OPEN", "headRefName": branch},
                {"state": "CLOSED", "headRefName": branch},
                {"state": "MERGED"},
                None,
            ):
                with self.subTest(state=state):
                    findings = self.evaluate(
                        [
                            {"type": "pr", "url": pr_url},
                            {"type": "branch", "url": branch},
                        ],
                        repo=repo,
                        pr_checker=lambda _url: True,
                        branch_checker=lambda *_args: False,
                        pr_state_checker=lambda _url, state=state: state,
                    )
                    self.assertIn("D5", _triggers(findings))
                    self.assertIn(
                        f"branch missing: {branch}", findings[0].observed
                    )

    def test_merged_pr_in_another_repo_does_not_clear_the_branch(self) -> None:
        branch = "agent/ops/si-245-guard-approval"
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _git(repo, "init", "-q")
            _git(repo, "commit", "--allow-empty", "-qm", "init")
            findings = self.evaluate(
                [
                    {
                        "type": "pr",
                        "url": "https://github.com/example-org/UpstreamApp/pull/181",
                    },
                    {"type": "branch", "url": branch, "repo": "Qwarkster/agents"},
                ],
                repo=repo,
                pr_checker=lambda _url: True,
                branch_checker=lambda *_args: False,
                pr_state_checker=lambda _url: {
                    "state": "MERGED",
                    "headRefName": branch,
                    "statusCheckRollup": [],
                },
            )
            self.assertIn("D5", _triggers(findings))
            self.assertIn(f"branch missing: {branch}", findings[0].observed)

    def test_gh_pr_state_reads_head_ref_name(self) -> None:
        completed = subprocess.CompletedProcess(
            args=[], returncode=0, stdout='{"state": "MERGED", "headRefName": "b"}'
        )
        seen = []

        def fake_run(cmd, **kwargs):
            seen.append(cmd)
            return completed

        with mock.patch.object(deviation.subprocess, "run", side_effect=fake_run):
            state = deviation.gh_pr_state(
                "https://github.com/Qwarkster/agents/pull/1516"
            )
        self.assertEqual(state["state"], "MERGED")
        self.assertIn("headRefName", " ".join(seen[0]))

    def test_branch_outside_a_git_repo_is_unknown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            findings = self.evaluate(
                [{"type": "branch", "url": "agent/ops/feature"}], repo=Path(tmp)
            )
            self.assertNotIn("D5", _triggers(findings))

    def test_cross_repo_branch_resolves_from_the_pr_artifact(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _git(repo, "init", "-q")
            _git(repo, "commit", "--allow-empty", "-qm", "init")
            seen = []

            def branch_checker(slug: str, branch: str) -> bool:
                seen.append((slug, branch))
                return True

            artifacts = [
                {"type": "pr", "url": "https://github.com/example-org/UpstreamApp/pull/181"},
                {
                    "type": "branch",
                    "url": "agent/frontend/sales-order-sidebar-zero-greyout",
                },
            ]
            findings = self.evaluate(
                artifacts,
                repo=repo,
                pr_checker=lambda _url: True,
                branch_checker=branch_checker,
            )
            self.assertNotIn("D5", _triggers(findings))
            self.assertEqual(
                seen,
                [
                    (
                        "example-org/UpstreamApp",
                        "agent/frontend/sales-order-sidebar-zero-greyout",
                    )
                ],
            )

    def test_explicit_repo_branch_form_is_repo_aware(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _git(repo, "init", "-q")
            _git(repo, "commit", "--allow-empty", "-qm", "init")
            seen = []

            def branch_checker(slug: str, branch: str) -> bool | None:
                seen.append((slug, branch))
                return None

            findings = self.evaluate(
                [
                    {
                        "type": "branch",
                        "url": "example-org/UpstreamApp:agent/frontend/sales-order",
                    }
                ],
                repo=repo,
                branch_checker=branch_checker,
            )
            self.assertNotIn("D5", _triggers(findings))
            self.assertEqual(
                seen, [("example-org/UpstreamApp", "agent/frontend/sales-order")]
            )

    def test_unverifiable_cross_repo_branch_is_unknown_not_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _git(repo, "init", "-q")
            _git(repo, "commit", "--allow-empty", "-qm", "init")
            config = repo / "system" / "config" / "org.json"
            config.parent.mkdir(parents=True)
            config.write_text(
                '{"projects": {"upstream-app": {"repo": "example-org/UpstreamApp"}}}',
                encoding="utf-8",
            )
            findings = self.evaluate(
                [{"type": "branch", "url": "agent/frontend/other-repo"}],
                repo=repo,
                branch_checker=lambda _slug, _branch: None,
                message=message(project="upstream-app"),
            )
            self.assertNotIn("D5", _triggers(findings))

    def test_cross_repo_branch_verified_absent_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _git(repo, "init", "-q")
            _git(repo, "commit", "--allow-empty", "-qm", "init")
            findings = self.evaluate(
                [
                    {
                        "type": "branch",
                        "url": "example-org/UpstreamApp:agent/frontend/gone",
                    }
                ],
                repo=repo,
                branch_checker=lambda _slug, _branch: False,
            )
            self.assertIn("D5", _triggers(findings))
            self.assertIn(
                "branch missing: example-org/UpstreamApp:agent/frontend/gone",
                findings[0].observed,
            )

    def test_branch_artifact_resolves_project_repo_from_message(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _git(repo, "init", "-q")
            _git(repo, "commit", "--allow-empty", "-qm", "init")
            config = repo / "system" / "config" / "org.json"
            config.parent.mkdir(parents=True)
            config.write_text(
                '{"projects": {"upstream-app": {"repo": "example-org/UpstreamApp"}}}',
                encoding="utf-8",
            )
            seen = []

            def branch_checker(slug: str, branch: str) -> bool:
                seen.append((slug, branch))
                return True

            result = Result(
                artifacts=[{"type": "branch", "url": "agent/frontend/sales-order"}]
            )
            findings = deviation.evaluate(
                result,
                message(project="upstream-app"),
                repo=repo,
                branch_checker=branch_checker,
            )
            self.assertNotIn("D5", _triggers(findings))
            self.assertEqual(
                seen, [("example-org/UpstreamApp", "agent/frontend/sales-order")]
            )

    def test_branch_artifact_pointing_at_a_pr_uses_the_pr_checker(self) -> None:
        url = "https://github.com/Qwarkster/agents/pull/1245"
        artifact = {"type": "branch", "url": url}
        clean = self.evaluate([artifact], pr_checker=lambda _url: True)
        self.assertNotIn("D5", _triggers(clean))
        findings = self.evaluate([artifact], pr_checker=lambda _url: False)
        self.assertIn("pull request missing", findings[0].observed)
        self.assertNotIn("branch missing", findings[0].observed)

    # -- pull request ----------------------------------------------------
    def test_pr_citation_passes_and_fails_with_the_checker(self) -> None:
        url = "https://github.com/Qwarkster/agents/pull/1245"
        artifact = {"type": "pr", "url": url}
        self.assertNotIn(
            "D5", _triggers(self.evaluate([artifact], pr_checker=lambda _url: True))
        )
        findings = self.evaluate([artifact], pr_checker=lambda _url: False)
        self.assertEqual(_triggers(findings), ["D5"])
        self.assertIn(f"pull request missing: {url}", findings[0].observed)

    def test_pr_without_a_checker_is_unknown(self) -> None:
        artifact = {
            "type": "pr",
            "url": "https://github.com/Qwarkster/agents/pull/1245",
        }
        self.assertNotIn("D5", _triggers(self.evaluate([artifact])))

    # -- memory key ------------------------------------------------------
    def test_memory_key_citation_passes_and_fails(self) -> None:
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE memories (scope TEXT, agent TEXT, key TEXT)")
        conn.execute(
            "INSERT INTO memories VALUES ('shared', 'shared', 'org.example-fact')"
        )
        clean = self.evaluate(
            [{"type": "memory", "url": "org.example-fact"}], repo=Path("."), conn=conn
        )
        self.assertNotIn("D5", _triggers(clean))
        findings = self.evaluate(
            [{"type": "memory", "url": "org.bogus-key"}], repo=Path("."), conn=conn
        )
        self.assertIn("D5", _triggers(findings))
        self.assertIn("memory key missing: org.bogus-key", findings[0].observed)

    # -- message id ------------------------------------------------------
    def test_message_id_in_the_mail_spool_is_clean(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            message_id = "msg_17966182289483356cf"
            spool = root / "runtime" / "mail" / "implementer" / "processed"
            spool.mkdir(parents=True)
            (spool / f"{message_id}.json").write_text("{}", encoding="utf-8")
            findings = self.evaluate(
                [{"type": "note", "url": message_id}], repo=root
            )
            self.assertNotIn("D5", _triggers(findings))

    def test_message_id_in_the_db_is_clean(self) -> None:
        message_id = "msg_17966182289483356cf"
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE messages (id TEXT PRIMARY KEY)")
        conn.execute("INSERT INTO messages VALUES (?)", (message_id,))
        findings = self.evaluate(
            [{"type": "note", "url": message_id}], repo=Path("."), conn=conn
        )
        self.assertNotIn("D5", _triggers(findings))

    def test_missing_message_id_fails_when_the_db_is_readable(self) -> None:
        message_id = "msg_17966182289483356cf"
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE messages (id TEXT PRIMARY KEY)")
        with tempfile.TemporaryDirectory() as tmp:
            findings = self.evaluate(
                [{"type": "note", "url": message_id}], repo=Path(tmp), conn=conn
            )
            self.assertIn("D5", _triggers(findings))
            self.assertIn(f"message missing: {message_id}", findings[0].observed)

    def test_message_id_without_a_readable_store_is_unknown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            findings = self.evaluate(
                [{"type": "note", "url": "msg_17966182289483356cf"}],
                repo=Path(tmp),
            )
            self.assertNotIn("D5", _triggers(findings))


if __name__ == "__main__":
    unittest.main()
