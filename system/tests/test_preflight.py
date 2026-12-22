"""SI-032: deterministic preflight for redundant agent mail.

The verb is read-only: a rejection writes one audit row and never a message
or a run. ``gh`` is the only network call and is mocked here.

Run with:  python3 -m unittest discover -s system/tests
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

for _ambient in [key for key in os.environ if key.startswith("AGENTS_")]:
    del os.environ[_ambient]

from agentsctl import cli, db, deviation, inbox, preflight, runner  # noqa: E402
from agentsctl.config import Settings  # noqa: E402
from agentsctl.models import Envelope  # noqa: E402

NOW = "2026-11-21T12:00:00Z"


def gh_result(state: str, returncode: int = 0, head: str = "da5316a1234567890"):
    return mock.Mock(
        returncode=returncode,
        stdout=json.dumps(
            {
                "state": state,
                "mergedAt": "2026-11-21T10:00:00Z" if state == "MERGED" else None,
                "headRefOid": head,
            }
        ),
    )


def gh_review_result(head: str, reviews=None, state: str = "OPEN"):
    return mock.Mock(
        returncode=0,
        stdout=json.dumps(
            {
                "state": state,
                "mergedAt": None,
                "headRefOid": head,
                "reviews": reviews or [],
            }
        ),
    )


def approved_at(sha: str, submitted: str = "2026-12-01T09:00:00Z") -> dict:
    return {"state": "APPROVED", "commit": {"oid": sha}, "submittedAt": submitted}


def changes_requested_at(sha: str, submitted: str = "2026-12-01T09:00:00Z") -> dict:
    return {"state": "CHANGES_REQUESTED", "commit": {"oid": sha}, "submittedAt": submitted}


class _PreflightBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        config = self.settings.org_config_path
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(
            json.dumps({"agents": {"main": {"role": "Chief"}, "reviewer": {"role": "Reviewer"}}}),
            encoding="utf-8",
        )
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def add(
        self,
        *,
        to: str = "reviewer",
        subject: str = "review X",
        body: str = "please",
        state: str = "queued",
        root_id: str | None = None,
        created_at: str = "2026-11-21T11:50:00Z",
        completed_at: str | None = None,
    ) -> str:
        message_id = db.new_id("msg")
        self.conn.execute(
            "INSERT INTO messages(id, root_id, sender, recipient, type, subject, body, state,"
            " created_at, updated_at, completed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                message_id,
                root_id or message_id,
                "pm",
                to,
                "task",
                subject,
                body,
                state,
                created_at,
                completed_at or created_at,
                completed_at,
            ),
        )
        return message_id

    def check(self, **overrides):
        payload = {"to": "reviewer", "subject": "review X", "body": "please", "now": NOW}
        payload.update(overrides)
        return preflight.check(self.conn, **payload)

    def counts(self) -> tuple[int, int, int]:
        messages = self.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        runs = self.conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
        audits = self.conn.execute(
            "SELECT COUNT(*) FROM audit WHERE action = 'message.preflight_rejected'"
        ).fetchone()[0]
        return messages, runs, audits


class PreflightTest(_PreflightBase):
    def test_new_work_returns_none(self) -> None:
        self.assertIsNone(self.check())
        self.assertEqual(self.counts(), (0, 0, 0))

    def test_already_running_matches_normalized_subject_and_root(self) -> None:
        existing = self.add(subject="Re: [agents] msg_abc123 Review X", root_id="msg_root")
        result = self.check(subject="review x", root_id="msg_root")
        self.assertEqual(result["reason"], "already_running")
        self.assertIn(existing, result["detail"])

    def test_already_running_other_root_is_new(self) -> None:
        self.add(root_id="msg_root_a")
        self.assertIsNone(self.check(root_id="msg_root_b"))

    def test_duplicate_subject_inside_window(self) -> None:
        existing = self.add(
            subject="Re: review  X", body="please", state="done",
            completed_at="2026-11-21T11:50:00Z",
        )
        result = self.check(subject="review x", body=" please ")
        self.assertEqual(result["reason"], "duplicate_subject")
        self.assertIn(existing, result["detail"])

    def test_duplicate_outside_window_is_new(self) -> None:
        self.add(state="done", completed_at="2026-11-21T11:00:00Z")
        self.assertIsNone(self.check())

    def test_duplicate_body_different_subject_inside_window(self) -> None:
        body = "Fix the duplicate preflight gap: body-hash the submission window"
        existing = self.add(
            subject="dispatch duplicate preflight", body=body, state="done",
            completed_at="2026-11-21T11:50:00Z",
        )
        result = self.check(subject="dispatch: subject variants", body=body)
        self.assertEqual(result["reason"], "duplicate_body")
        self.assertEqual(result["conflict"], existing)
        self.assertIn(existing, result["detail"])

    def test_duplicate_body_outside_window_is_new(self) -> None:
        body = "Fix the duplicate preflight gap: body-hash the submission window"
        self.add(subject="dispatch duplicate preflight", body=body, state="done",
                 completed_at="2026-11-21T11:00:00Z")
        self.assertIsNone(self.check(subject="dispatch: subject variants", body=body))

    def test_same_subject_different_body_is_new_as_before(self) -> None:
        self.add(
            subject="review X", body="first wording of the request", state="done",
            completed_at="2026-11-21T11:50:00Z",
        )
        self.assertIsNone(self.check(subject="review x", body="an unrelated second wording"))

    def test_short_body_different_subject_is_new(self) -> None:
        self.add(subject="one subject", body="please", state="done",
                 completed_at="2026-11-21T11:50:00Z")
        self.assertIsNone(self.check(subject="another subject", body="please"))

    def test_duplicate_body_in_flight_other_subject(self) -> None:
        body = "Run the full acceptance suite for the preflight body-hash change"
        existing = self.add(subject="one subject", body=body, state="queued")
        result = self.check(subject="another subject", body=body)
        self.assertEqual(result["reason"], "duplicate_body")
        self.assertEqual(result["conflict"], existing)

    def test_already_running_subject_beats_body_duplicate(self) -> None:
        body = "Run the full acceptance suite for the preflight body-hash change"
        queued = self.add(subject="review X", body="different body entirely", state="queued")
        self.add(subject="other", body=body, state="queued",
                 created_at="2026-11-21T11:40:00Z")
        result = self.check(subject="review x", body=body)
        self.assertEqual(result["reason"], "already_running")
        self.assertEqual(result["conflict"], queued)

    def test_superseded_by_newer_non_terminal_in_thread(self) -> None:
        root = self.add(state="done", subject="old work", created_at="2026-11-21T11:00:00Z")
        newer = self.add(
            root_id=root, state="queued", subject="follow up", body="later",
            created_at="2026-11-21T11:05:00Z",
        )
        result = self.check(subject="new work", body="other", root_id=root)
        self.assertEqual(result["reason"], "superseded")
        self.assertIn(newer, result["detail"])

    def test_superseded_needs_a_terminal_root(self) -> None:
        root = self.add(state="running", subject="old work", created_at="2026-11-21T11:00:00Z")
        self.add(
            root_id=root, state="queued", subject="follow up", body="later",
            created_at="2026-11-21T11:05:00Z",
        )
        self.assertIsNone(self.check(subject="new work", body="other", root_id=root))

    def test_done_pr_merged_and_closed(self) -> None:
        for state in ("MERGED", "CLOSED"):
            with self.subTest(state=state), mock.patch(
                "agentsctl.preflight.subprocess.run", return_value=gh_result(state)
            ) as run:
                result = self.check(pr=223, repo="Qwarkster/agents")
                self.assertEqual(result["reason"], "done_pr")
                run.assert_called_once()

    def test_done_pr_open_is_new(self) -> None:
        with mock.patch(
            "agentsctl.preflight.subprocess.run", return_value=gh_result("OPEN")
        ):
            self.assertIsNone(self.check(pr=223, repo="Qwarkster/agents"))

    def test_done_pr_requires_both_pr_and_repo(self) -> None:
        with mock.patch("agentsctl.preflight.subprocess.run") as run:
            self.assertIsNone(self.check(pr=223))
            run.assert_not_called()


class PreflightCliTest(_PreflightBase):
    def run_cli(self, *argv: str) -> tuple[int, dict | str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(["--home", str(self.home), "preflight", *argv])
        text = out.getvalue().strip()
        payload = json.loads(text) if "--json" in argv else text
        return code, payload

    def test_json_shape_and_exit_zero_for_new_work(self) -> None:
        code, payload = self.run_cli("--to", "reviewer", "--subject", "review X", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(
            payload,
            {
                "to": "reviewer",
                "subject": "review X",
                "noop": False,
                "reason": None,
                "detail": None,
            },
        )
        self.assertEqual(self.counts(), (0, 0, 0))

    def test_rejection_audits_once_and_enqueues_nothing(self) -> None:
        self.add(subject="Re: review X")
        before = self.counts()
        code, payload = self.run_cli(
            "--to", "reviewer", "--subject", "review x", "--body", "please", "--json"
        )
        self.assertEqual(code, 3)
        self.assertEqual(payload["reason"], "already_running")
        self.assertTrue(payload["noop"])
        self.assertEqual(self.counts(), (before[0], 0, 1))

        row = self.conn.execute(
            "SELECT actor, target, detail_json FROM audit"
            " WHERE action = 'message.preflight_rejected'"
        ).fetchone()
        self.assertEqual(row["actor"], "preflight")
        self.assertEqual(row["target"], "reviewer")
        self.assertEqual(
            json.loads(row["detail_json"]),
            {
                "to": "reviewer",
                "subject": "review x",
                "reason": "already_running",
                "by": "preflight",
            },
        )

    def test_duplicate_subject_exit_three(self) -> None:
        self.add(state="done", completed_at="2026-11-21T11:50:00Z")
        with mock.patch.dict(os.environ, {preflight.NOW_ENV: NOW}):
            code, payload = self.run_cli(
                "--to", "reviewer", "--subject", "review X", "--body", "please", "--json"
            )
        self.assertEqual((code, payload["reason"]), (3, "duplicate_subject"))
        self.assertEqual(self.counts(), (1, 0, 1))

    def test_duplicate_subject_outside_window_exit_zero(self) -> None:
        self.add(state="done", completed_at="2026-11-21T11:00:00Z")
        with mock.patch.dict(os.environ, {preflight.NOW_ENV: NOW}):
            code, payload = self.run_cli(
                "--to", "reviewer", "--subject", "review X", "--body", "please", "--json"
            )
        self.assertEqual((code, payload["reason"]), (0, None))
        self.assertEqual(self.counts(), (1, 0, 0))

    def test_duplicate_subject_uses_real_clock_without_hook(self) -> None:
        self.add(state="done", completed_at=db.iso(db.utcnow()))
        code, payload = self.run_cli(
            "--to", "reviewer", "--subject", "review X", "--body", "please", "--json"
        )
        self.assertEqual((code, payload["reason"]), (3, "duplicate_subject"))
        self.assertEqual(self.counts(), (1, 0, 1))

    def test_superseded_exit_three(self) -> None:
        root = self.add(state="done", subject="old work", created_at="2026-11-21T11:00:00Z")
        self.add(
            root_id=root, state="queued", subject="follow up", body="later",
            created_at="2026-11-21T11:05:00Z",
        )
        code, payload = self.run_cli(
            "--to", "reviewer", "--subject", "new work", "--body", "other",
            "--root-id", root, "--json",
        )
        self.assertEqual((code, payload["reason"]), (3, "superseded"))
        self.assertEqual(self.counts(), (2, 0, 1))

    def test_done_pr_exit_three(self) -> None:
        with mock.patch(
            "agentsctl.preflight.subprocess.run", return_value=gh_result("MERGED")
        ) as run:
            code, payload = self.run_cli(
                "--to", "reviewer", "--subject", "land it",
                "--pr", "223", "--repo", "Qwarkster/agents", "--json",
            )
        self.assertEqual((code, payload["reason"]), (3, "done_pr"))
        run.assert_called_once()
        self.assertEqual(self.counts(), (0, 0, 1))

    def test_usage_error_exit_one(self) -> None:
        code, _ = self.run_cli("--body", "x")
        self.assertEqual(code, 1)



class EquivalenceTest(_PreflightBase):
    """R2: same (project, PR, head sha, action) is a duplicate whatever the wording."""

    def add_task(self, subject: str, *, body: str = "please", sha=None, pr=None,
                 project=None, created_at="2026-11-25T03:10:00Z") -> str:
        message_id = self.add(subject=subject, body=body, created_at=created_at)
        refs = {}
        if sha:
            refs["head_sha"] = sha
        if pr:
            refs["pr"] = pr
        self.conn.execute(
            "UPDATE messages SET refs_json = ?, project = ? WHERE id = ?",
            (json.dumps(refs), project, message_id),
        )
        return message_id

    def test_629_pair_11_seconds_apart_at_45dafa9_is_duplicate(self) -> None:
        first = self.add_task("review #629 at 45dafa9", created_at="2026-11-25T03:10:00Z")
        self.add_task(
            "Review PR #629, head 45dafa9", body="post a verdict please",
            created_at="2026-11-25T03:10:11Z",
        )
        result = self.check(subject="Review PR #629 @ 45dafa9", body="different wording")
        self.assertEqual(result["reason"], "duplicate_open")
        self.assertEqual(result["conflict"], first)
        self.assertIn(first, result["detail"])

    def test_different_head_is_new_work(self) -> None:
        self.add_task("review #629 at 45dafa9")
        self.assertIsNone(self.check(subject="review #629 at da5316a"))

    def test_different_action_is_new_work(self) -> None:
        self.add_task("review #629 at 45dafa9")
        self.assertIsNone(self.check(subject="rebase #629 at 45dafa9"))

    def test_different_project_is_new_work(self) -> None:
        self.add_task("review #629 at 45dafa9", project="agents")
        self.assertIsNone(
            self.check(subject="Review PR #629 head 45dafa9", project="lunar-lander")
        )

    def test_no_pr_or_sha_reference_is_unchanged(self) -> None:
        self.add(subject="write the weekly digest")
        self.assertIsNone(self.check(subject="summarise the numbers", body="other"))

    def test_send_reports_duplicate_and_exits_three(self) -> None:
        first = self.add_task("review #629 at 45dafa9")
        code = cli.main([
            "--home", str(self.home), "send", "--from", "pm", "--to", "reviewer",
            "--subject", "Review PR #629", "--pr", "629", "--sha", "45dafa9",
        ])
        self.assertEqual(code, 3)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 1)

    def test_send_force_bypasses_duplicate(self) -> None:
        self.add_task("review #629 at 45dafa9")
        code = cli.main([
            "--home", str(self.home), "send", "--from", "pm", "--to", "reviewer",
            "--subject", "Review PR #629", "--pr", "629", "--sha", "45dafa9", "--force",
        ])
        self.assertEqual(code, 0)


class StaleGuardTest(_PreflightBase):
    """R3: refuse a dispatch when the PR merged or the head moved."""

    def run_cli(self, *argv: str):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = cli.main(["--home", str(self.home), "preflight", *argv])
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()

    def test_merged_pr_exits_four_and_names_the_merged_sha(self) -> None:
        with mock.patch(
            "agentsctl.preflight.subprocess.run",
            return_value=gh_result("MERGED", head="45dafa9abcdef"),
        ):
            code, out, _ = self.run_cli("--pr", "629", "--sha", "45dafa9", "--json")
        self.assertEqual(code, 4)
        payload = json.loads(out)
        self.assertEqual(payload["guard"], "stale")
        self.assertEqual(payload["reason"], "merged")
        self.assertIn("45dafa9abcdef", payload["detail"])

    def test_head_mismatch_exits_four(self) -> None:
        with mock.patch(
            "agentsctl.preflight.subprocess.run",
            return_value=gh_result("OPEN", head="da5316a1234567890"),
        ):
            code, out, _ = self.run_cli("--pr", "629", "--sha", "45dafa9")
        self.assertEqual(code, 4)
        self.assertIn("head-mismatch", out)
        self.assertIn("da5316a1234567890", out)

    def test_matching_head_is_fresh(self) -> None:
        with mock.patch(
            "agentsctl.preflight.subprocess.run",
            return_value=gh_result("OPEN", head="45dafa9abcdef"),
        ):
            code, out, _ = self.run_cli("--pr", "629", "--sha", "45dafa9")
        self.assertEqual(code, 0)
        self.assertIn("fresh", out)

    def test_offline_is_a_warning_not_a_refusal(self) -> None:
        with mock.patch(
            "agentsctl.preflight.subprocess.run", side_effect=FileNotFoundError("gh")
        ):
            code, out, _ = self.run_cli("--pr", "629", "--sha", "45dafa9")
        self.assertEqual(code, 0)
        self.assertIn("warn (offline)", out)

    def test_help_documents_exit_codes(self) -> None:
        code, out, _ = self.run_cli("--help")
        self.assertEqual(code, 0)
        for fragment in ("Exit codes", "0 =", "1 =", "3 =", "4 ="):
            self.assertIn(fragment, out)


class ReviewClaimGuardTest(_PreflightBase):
    """S6: one reviewer dispatch per (PR, sha), behind sendwork.review_claim."""

    HEAD = "45dafa9abcdef1234567890"

    def enqueue_review(self, *, to: str = "reviewer", subject: str = "Review PR #629",
                       body: str = "post a verdict", refs=None, sender: str = "pm",
                       org=None) -> str:
        envelope = Envelope(
            to=to,
            sender=sender,
            type="task",
            subject=subject,
            body=body,
            project=None,
            refs=refs if refs is not None else {"pr": 629},
        )
        return inbox.enqueue(self.conn, envelope, None, ["main", "reviewer"], org=org)

    def row(self, message_id: str):
        return self.conn.execute(
            "SELECT state, cancel_detail FROM messages WHERE id = ?", (message_id,)
        ).fetchone()

    def claim_audits(self) -> int:
        return self.conn.execute(
            "SELECT COUNT(*) FROM audit WHERE action = 'message.review_claim'"
        ).fetchone()[0]

    def test_flag_off_is_inert_even_when_head_has_a_verdict(self) -> None:
        env = {key: value for key, value in os.environ.items() if key != preflight.REVIEW_CLAIM_ENV}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch(
            "agentsctl.preflight.subprocess.run",
            return_value=gh_review_result(self.HEAD, [approved_at(self.HEAD)]),
        ) as run:
            message_id = self.enqueue_review()
        self.assertEqual(self.row(message_id)["state"], "queued")
        run.assert_not_called()

    def test_verdicted_sha_is_cancelled_as_review_claim(self) -> None:
        with mock.patch.dict(os.environ, {preflight.REVIEW_CLAIM_ENV: "1"}), mock.patch(
            "agentsctl.preflight.subprocess.run",
            return_value=gh_review_result(self.HEAD, [approved_at(self.HEAD)]),
        ):
            message_id = self.enqueue_review()
        row = self.row(message_id)
        self.assertEqual(row["state"], "cancelled")
        detail = json.loads(row["cancel_detail"])
        self.assertEqual(detail["code"], "review_claim")
        self.assertEqual(detail["sha"], self.HEAD)
        self.assertEqual(detail["verdict"], "APPROVED")
        self.assertEqual(self.claim_audits(), 1)

    def test_moved_head_is_allowed(self) -> None:
        older = "aaaaaaa1111111111111111"
        with mock.patch.dict(os.environ, {preflight.REVIEW_CLAIM_ENV: "1"}), mock.patch(
            "agentsctl.preflight.subprocess.run",
            return_value=gh_review_result(self.HEAD, [approved_at(older)]),
        ):
            message_id = self.enqueue_review()
        self.assertEqual(self.row(message_id)["state"], "queued")
        self.assertEqual(self.claim_audits(), 0)

    def test_merged_pr_is_claimed_even_without_a_verdict(self) -> None:
        # 2026-12-04: a review of merged code changes nothing, so it is the
        # same wasted run as a re-review at a verdicted head.
        once = gh_review_result(self.HEAD, [])
        once.stdout = json.dumps(
            {"state": "MERGED", "mergedAt": "2026-12-01T09:00:00Z",
             "headRefOid": self.HEAD, "reviews": []}
        )
        with mock.patch.dict(os.environ, {preflight.REVIEW_CLAIM_ENV: "1"}), mock.patch(
            "agentsctl.preflight.subprocess.run", return_value=once
        ):
            message_id = self.enqueue_review()
        row = self.row(message_id)
        self.assertEqual(row["state"], "cancelled")
        detail = json.loads(row["cancel_detail"])
        self.assertEqual(detail["code"], "review_claim")
        self.assertEqual(detail["refusal"], "merged")

    def test_closed_pr_is_claimed(self) -> None:
        with mock.patch.dict(os.environ, {preflight.REVIEW_CLAIM_ENV: "1"}), mock.patch(
            "agentsctl.preflight.subprocess.run",
            return_value=gh_review_result(self.HEAD, [], state="CLOSED"),
        ):
            message_id = self.enqueue_review()
        detail = json.loads(self.row(message_id)["cancel_detail"])
        self.assertEqual(detail["refusal"], "closed")

    def test_human_can_still_request_a_merged_review(self) -> None:
        with mock.patch.dict(os.environ, {preflight.REVIEW_CLAIM_ENV: "1"}), mock.patch(
            "agentsctl.preflight.subprocess.run",
            return_value=gh_review_result(self.HEAD, [], state="MERGED"),
        ) as run:
            message_id = self.enqueue_review(sender="human")
        self.assertEqual(self.row(message_id)["state"], "queued")
        run.assert_not_called()

    def test_gh_unavailable_warns_and_allows(self) -> None:
        with mock.patch.dict(os.environ, {preflight.REVIEW_CLAIM_ENV: "1"}), mock.patch(
            "agentsctl.preflight.subprocess.run", side_effect=FileNotFoundError("gh")
        ), contextlib.redirect_stderr(io.StringIO()) as err:
            message_id = self.enqueue_review()
        self.assertEqual(self.row(message_id)["state"], "queued")
        self.assertIn("warn (offline)", err.getvalue())

    def test_review_request_task_class_is_guarded_for_any_recipient(self) -> None:
        envelope = Envelope(
            to="main",
            sender="pm",
            type="review_request",
            subject="Review PR #629",
            body="post a verdict",
            refs={"pr": 629},
        )
        with mock.patch.dict(os.environ, {preflight.REVIEW_CLAIM_ENV: "1"}), mock.patch(
            "agentsctl.preflight.subprocess.run",
            return_value=gh_review_result(self.HEAD, [approved_at(self.HEAD)]),
        ):
            message_id = inbox.enqueue(self.conn, envelope, None, ["main", "reviewer"])
        self.assertEqual(self.row(message_id)["state"], "cancelled")

    def test_human_review_request_is_not_claimed(self) -> None:
        # A person's explicit request is theirs to make, as for W9 duplicates.
        with mock.patch.dict(os.environ, {preflight.REVIEW_CLAIM_ENV: "1"}), mock.patch(
            "agentsctl.preflight.subprocess.run",
            return_value=gh_review_result(self.HEAD, [approved_at(self.HEAD)]),
        ) as run:
            message_id = self.enqueue_review(sender="human")
        self.assertEqual(self.row(message_id)["state"], "queued")
        run.assert_not_called()

    def test_bare_repo_token_maps_to_the_registered_repo(self) -> None:
        # "agents#629" must become --repo Qwarkster/agents: gh rejects a bare name.
        org = types.SimpleNamespace(
            projects={"agents": types.SimpleNamespace(repo="Qwarkster/agents")},
            sendwork={"review_claim": True},
        )
        with mock.patch(
            "agentsctl.preflight.subprocess.run",
            return_value=gh_review_result(self.HEAD, [approved_at(self.HEAD)]),
        ) as run:
            message_id = self.enqueue_review(
                subject="Review agents#629 at new head", refs={}, org=org
            )
        self.assertEqual(self.row(message_id)["state"], "cancelled")
        command = run.call_args[0][0]
        self.assertEqual(command[command.index("--repo") + 1], "Qwarkster/agents")

    def test_answer_to_reviewer_at_a_verdicted_head_is_queued(self) -> None:
        # A reply about the review is not a new dispatch: cancelling it as
        # review_claim would drop the conversation.
        envelope = Envelope(
            to="reviewer",
            sender="pm",
            type="answer",
            subject="Answer: Review PR #629",
            body="the head is c1f3038",
            refs={"pr": 629},
        )
        with mock.patch.dict(os.environ, {preflight.REVIEW_CLAIM_ENV: "1"}), mock.patch(
            "agentsctl.preflight.subprocess.run",
            return_value=gh_review_result(self.HEAD, [approved_at(self.HEAD)]),
        ) as run:
            message_id = inbox.enqueue(self.conn, envelope, None, ["main", "reviewer"])
        self.assertEqual(self.row(message_id)["state"], "queued")
        run.assert_not_called()

    def test_join_report_to_reviewer_is_queued(self) -> None:
        # join.py rollups send a report to the group recipient, reviewer included.
        envelope = Envelope(
            to="reviewer",
            sender="supervisor",
            type="report",
            subject="[JOIN] parent children complete",
            body="children: 2",
            refs={"join": "rollup", "pr": 629},
        )
        with mock.patch.dict(os.environ, {preflight.REVIEW_CLAIM_ENV: "1"}), mock.patch(
            "agentsctl.preflight.subprocess.run",
            return_value=gh_review_result(self.HEAD, [approved_at(self.HEAD)]),
        ) as run:
            message_id = inbox.enqueue(self.conn, envelope, None, ["main", "reviewer"])
        self.assertEqual(self.row(message_id)["state"], "queued")
        run.assert_not_called()

    def test_changes_requested_at_current_head_is_claimed(self) -> None:
        with mock.patch.dict(os.environ, {preflight.REVIEW_CLAIM_ENV: "1"}), mock.patch(
            "agentsctl.preflight.subprocess.run",
            return_value=gh_review_result(
                self.HEAD, [changes_requested_at(self.HEAD)]
            ),
        ):
            message_id = self.enqueue_review()
        row = self.row(message_id)
        self.assertEqual(row["state"], "cancelled")
        self.assertEqual(json.loads(row["cancel_detail"])["verdict"], "CHANGES_REQUESTED")

    def test_named_repo_that_cannot_be_resolved_fails_open(self) -> None:
        # "Review retro-weather#12" with no registry entry: `gh` must not run in
        # the cwd, where it would read agents#12 instead.
        with mock.patch.dict(os.environ, {preflight.REVIEW_CLAIM_ENV: "1"}), mock.patch(
            "agentsctl.preflight.subprocess.run",
            return_value=gh_review_result(self.HEAD, [approved_at(self.HEAD)]),
        ) as run:
            message_id = self.enqueue_review(
                subject="Review retro-weather#12", refs={}
            )
        self.assertEqual(self.row(message_id)["state"], "queued")
        run.assert_not_called()

    def test_bare_refs_repo_that_cannot_be_resolved_fails_open(self) -> None:
        org = types.SimpleNamespace(
            projects={"agents": types.SimpleNamespace(repo="Qwarkster/agents")},
            sendwork={"review_claim": True},
        )
        with mock.patch(
            "agentsctl.preflight.subprocess.run",
            return_value=gh_review_result(self.HEAD, [approved_at(self.HEAD)]),
        ) as run:
            message_id = self.enqueue_review(
                subject="Review PR #12", refs={"pr": 12, "repo": "retro-weather"}, org=org
            )
        self.assertEqual(self.row(message_id)["state"], "queued")
        run.assert_not_called()

    def test_trusted_email_sender_is_exempt(self) -> None:
        # email_intake leaves the person's address as the sender; provenance
        # carries the allowlist outcome, not the literal "human".
        envelope = Envelope(
            to="reviewer",
            sender="user@example.com",
            type="task",
            subject="Review PR #629",
            body="post a verdict",
            refs={
                "pr": 629,
                "provenance": {
                    "trusted": True,
                    "site": None,
                    "sender": "user@example.com",
                    "auth_ok": None,
                },
            },
        )
        with mock.patch.dict(os.environ, {preflight.REVIEW_CLAIM_ENV: "1"}), mock.patch(
            "agentsctl.preflight.subprocess.run",
            return_value=gh_review_result(self.HEAD, [approved_at(self.HEAD)]),
        ) as run:
            message_id = inbox.enqueue(self.conn, envelope, None, ["main", "reviewer"])
        self.assertEqual(self.row(message_id)["state"], "queued")
        run.assert_not_called()

    def test_untrusted_peer_review_request_is_guarded(self) -> None:
        envelope = Envelope(
            to="reviewer",
            sender="office@example.test",
            type="task",
            subject="Review PR #629",
            body="post a verdict",
            refs={
                "pr": 629,
                "provenance": {
                    "trusted": False,
                    "site": "office",
                    "sender": "office@example.test",
                    "auth_ok": "pass",
                },
            },
        )
        with mock.patch.dict(os.environ, {preflight.REVIEW_CLAIM_ENV: "1"}), mock.patch(
            "agentsctl.preflight.subprocess.run",
            return_value=gh_review_result(self.HEAD, [approved_at(self.HEAD)]),
        ):
            message_id = inbox.enqueue(self.conn, envelope, None, ["main", "reviewer"])
        self.assertEqual(self.row(message_id)["state"], "cancelled")

    def test_claim_does_not_hold_the_write_lock(self) -> None:
        # The guard shells out to gh; a claim inside BEGIN IMMEDIATE would block
        # every other writer for the whole subprocess.
        import sqlite3

        def probe(*args, **kwargs):
            other = sqlite3.connect(str(self.settings.db_path), timeout=0.2, isolation_level=None)
            try:
                other.execute("BEGIN IMMEDIATE")
                other.execute("ROLLBACK")
            finally:
                other.close()
            return gh_review_result(self.HEAD, [approved_at(self.HEAD)])

        with mock.patch.dict(os.environ, {preflight.REVIEW_CLAIM_ENV: "1"}), mock.patch(
            "agentsctl.preflight.subprocess.run", side_effect=probe
        ):
            message_id = self.enqueue_review()
        self.assertEqual(self.row(message_id)["state"], "cancelled")

    def test_send_reports_review_claim_and_exits_three(self) -> None:
        with mock.patch.dict(os.environ, {preflight.REVIEW_CLAIM_ENV: "1"}), mock.patch(
            "agentsctl.preflight.subprocess.run",
            return_value=gh_review_result(self.HEAD, [approved_at(self.HEAD)]),
        ), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
            code = cli.main([
                "--home", str(self.home), "send", "--from", "pm", "--to", "reviewer",
                "--subject", "Review PR #629", "--pr", "629",
            ])
        self.assertEqual(code, 3)
        self.assertIn("review_claim:", err.getvalue())
        row = self.conn.execute(
            "SELECT state, cancel_detail FROM messages ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(row["state"], "cancelled")
        self.assertEqual(json.loads(row["cancel_detail"])["code"], "review_claim")


class ReviewTriggerTest(_PreflightBase):
    """Review targeting: a review dispatch must cite a risk class or a human."""

    def enqueue_review(self, *, subject="Review PR #629", body="post a verdict",
                       refs=None, sender="pm", kind="task", to="reviewer") -> str:
        envelope = Envelope(
            to=to,
            sender=sender,
            type=kind,
            subject=subject,
            body=body,
            refs=refs if refs is not None else {"pr": 629},
        )
        return inbox.enqueue(self.conn, envelope, None, ["main", "reviewer"])

    def row(self, message_id: str):
        return self.conn.execute(
            "SELECT state, cancel_detail FROM messages WHERE id = ?", (message_id,)
        ).fetchone()

    def test_flag_off_is_inert(self) -> None:
        env = {
            key: value
            for key, value in os.environ.items()
            if key != preflight.REVIEW_TRIGGER_ENV
        }
        with mock.patch.dict(os.environ, env, clear=True):
            message_id = self.enqueue_review()
        self.assertEqual(self.row(message_id)["state"], "queued")

    def test_routine_dispatch_without_a_trigger_is_cancelled(self) -> None:
        with mock.patch.dict(os.environ, {preflight.REVIEW_TRIGGER_ENV: "1"}):
            message_id = self.enqueue_review(
                subject="Review PR #1172", body="routine slice merge; take a look"
            )
        row = self.row(message_id)
        self.assertEqual(row["state"], "cancelled")
        detail = json.loads(row["cancel_detail"])
        self.assertEqual(detail["code"], "review_trigger")
        self.assertIn("data-migration", detail["risks"])

    def test_trigger_line_risk_class_is_queued(self) -> None:
        with mock.patch.dict(os.environ, {preflight.REVIEW_TRIGGER_ENV: "1"}):
            message_id = self.enqueue_review(
                subject="Review PR #1172",
                body="Trigger: risk:data-migration\nbackfills the rows",
            )
        self.assertEqual(self.row(message_id)["state"], "queued")

    def test_named_risky_surface_in_prose_is_queued(self) -> None:
        with mock.patch.dict(os.environ, {preflight.REVIEW_TRIGGER_ENV: "1"}):
            message_id = self.enqueue_review(
                subject="Review the auth migration in PR #1172", body="verdict please"
            )
        self.assertEqual(self.row(message_id)["state"], "queued")

    def test_human_request_is_a_trigger(self) -> None:
        with mock.patch.dict(os.environ, {preflight.REVIEW_TRIGGER_ENV: "1"}):
            message_id = self.enqueue_review(
                subject="Review PR #1172", body="human request: second read on this one"
            )
        self.assertEqual(self.row(message_id)["state"], "queued")

    def test_human_sender_is_exempt(self) -> None:
        with mock.patch.dict(os.environ, {preflight.REVIEW_TRIGGER_ENV: "1"}):
            message_id = self.enqueue_review(sender="human", body="take a look at #1172")
        self.assertEqual(self.row(message_id)["state"], "queued")

    def test_supervisor_deviation_review_always_passes(self) -> None:
        with mock.patch.dict(os.environ, {preflight.REVIEW_TRIGGER_ENV: "1"}):
            message_id = self.enqueue_review(
                sender="supervisor",
                subject="Deviation review run_1 msg_2",
                body="check this run",
                refs={"deviation": "D1103"},
            )
        self.assertEqual(self.row(message_id)["state"], "queued")

    DEVIATION_RUN = "run_1797049627709ab099e"
    DEVIATION_CASE = "dev_1797049767334f09547"

    def add_thread_message(self, *, refs=None, reply_to=None, sender="reviewer",
                           recipient="ops", subject="thread", body="",
                           state="done") -> str:
        message_id = db.new_id("msg")
        self.conn.execute(
            "INSERT INTO messages(id, root_id, sender, recipient, type, subject, body,"
            " state, refs_json, reply_to, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, 'task', ?, ?, ?, ?, ?, ?, ?)",
            (message_id, message_id, sender, recipient, subject, body, state,
             json.dumps(refs or {}), reply_to, NOW, NOW),
        )
        return message_id

    def add_deviation(self, *, state="open") -> str:
        """Supervisor deviation item plus its ledger row; returns the item id."""
        deviation.ensure_schema(self.conn)
        item = self.add_thread_message(
            sender="supervisor",
            recipient="reviewer",
            subject=f"[DEVIATION] {self.DEVIATION_RUN} msg_deviated",
            refs={
                "root_message": "msg_deviated",
                "run": self.DEVIATION_RUN,
                "deviation": "D6",
                "expects_delegation": False,
            },
        )
        self.conn.execute(
            "INSERT INTO deviations(id, run_id, message_id, agent, declared_status,"
            " trigger, item_id, state, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (self.DEVIATION_CASE, self.DEVIATION_RUN, "msg_deviated", "implementer",
             "done", "D6", item, state, NOW, NOW),
        )
        return item

    def test_worker_deviation_reverify_with_a_fix_gate_is_queued(self) -> None:
        """Regression for msg_1797050068889b4f2f4: a re-verify was cancelled."""
        dev_item = self.add_deviation()
        reviewer_task = self.add_thread_message(
            refs={"root_message": dev_item},
            reply_to=dev_item,
            subject=f"D6 false positive (run {self.DEVIATION_RUN})",
        )
        with mock.patch.dict(os.environ, {preflight.REVIEW_TRIGGER_ENV: "1"}):
            message_id = self.enqueue_review(
                sender="ops",
                subject=f"Re-verify {self.DEVIATION_RUN} D6 after fix PR #1240 merges",
                body="Gated on pr:Qwarkster/agents#1240 (do not run before MERGED).",
                refs={
                    "root_message": reviewer_task,
                    "depends_on": ["pr:Qwarkster/agents#1240"],
                    "gate_deadline": "auto:+48h",
                },
            )
        self.assertEqual(self.row(message_id)["state"], "queued")
        stored = json.loads(
            self.conn.execute(
                "SELECT refs_json FROM messages WHERE id = ?", (message_id,)
            ).fetchone()[0]
        )
        self.assertEqual(stored["depends_on"], ["pr:Qwarkster/agents#1240"])

    def test_worker_reverify_resolves_through_the_open_deviation_thread(self) -> None:
        """The reply chain alone proves the dispatch is a re-verify."""
        dev_item = self.add_deviation()
        reviewer_task = self.add_thread_message(
            refs={"root_message": dev_item},
            reply_to=dev_item,
            subject="D6 false positive: closure phrase not recognized",
        )
        with mock.patch.dict(os.environ, {preflight.REVIEW_TRIGGER_ENV: "1"}):
            message_id = self.enqueue_review(
                sender="ops",
                subject="Re-verify the D6 finding after the fix merges",
                body="The fix is in PR #1240; confirm the repro is clean.",
                refs={"root_message": reviewer_task},
            )
        self.assertEqual(self.row(message_id)["state"], "queued")

    def test_worker_reverify_for_a_closed_deviation_is_still_cancelled(self) -> None:
        """A routine dispatch that only resembles a re-verify stays refused."""
        dev_item = self.add_deviation(state="closed")
        reviewer_task = self.add_thread_message(
            refs={"root_message": dev_item},
            reply_to=dev_item,
            subject=f"D6 false positive (run {self.DEVIATION_RUN})",
        )
        with mock.patch.dict(os.environ, {preflight.REVIEW_TRIGGER_ENV: "1"}):
            message_id = self.enqueue_review(
                sender="ops",
                subject=f"Re-verify {self.DEVIATION_RUN} D6 after fix PR #1240 merges",
                body="Gated on pr:Qwarkster/agents#1240.",
                refs={
                    "root_message": reviewer_task,
                    "depends_on": ["pr:Qwarkster/agents#1240"],
                },
            )
        row = self.row(message_id)
        self.assertEqual(row["state"], "cancelled")
        self.assertEqual(json.loads(row["cancel_detail"])["code"], "review_trigger")

    def test_report_to_reviewer_is_not_a_dispatch(self) -> None:
        with mock.patch.dict(os.environ, {preflight.REVIEW_TRIGGER_ENV: "1"}):
            message_id = self.enqueue_review(kind="report", body="children: 2")
        self.assertEqual(self.row(message_id)["state"], "queued")

    def test_unrecognised_trigger_line_still_cancels(self) -> None:
        # "Trigger: looks fine" names no risk class and no human request.
        with mock.patch.dict(os.environ, {preflight.REVIEW_TRIGGER_ENV: "1"}):
            message_id = self.enqueue_review(body="Trigger: looks fine\nverdict please")
        self.assertEqual(self.row(message_id)["state"], "cancelled")

    def test_config_gate_enables_the_rule(self) -> None:
        org = types.SimpleNamespace(sendwork={"review_trigger": True})
        env = {
            key: value
            for key, value in os.environ.items()
            if key != preflight.REVIEW_TRIGGER_ENV
        }
        envelope = Envelope(
            to="reviewer", sender="pm", type="task", subject="Review PR #629",
            body="routine", refs={"pr": 629},
        )
        with mock.patch.dict(os.environ, env, clear=True):
            message_id = inbox.enqueue(self.conn, envelope, None, ["main", "reviewer"], org=org)
        row = self.conn.execute(
            "SELECT state, cancel_detail FROM messages WHERE id = ?", (message_id,)
        ).fetchone()
        self.assertEqual(row["state"], "cancelled")
        self.assertEqual(json.loads(row["cancel_detail"])["code"], "review_trigger")


    def test_send_reports_review_trigger_and_exits_three(self) -> None:
        with mock.patch.dict(os.environ, {preflight.REVIEW_TRIGGER_ENV: "1"}), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            code = cli.main([
                "--home", str(self.home), "send", "--from", "pm", "--to", "reviewer",
                "--subject", "Review PR #629", "--pr", "629", "--body",
                "routine slice merge, take a look",
            ])
        self.assertEqual(code, 3)
        self.assertIn("review_trigger:", err.getvalue())
        row = self.conn.execute(
            "SELECT state, cancel_detail FROM messages ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(row["state"], "cancelled")
        self.assertEqual(json.loads(row["cancel_detail"])["code"], "review_trigger")


class ReviewTriggerActionTest(_PreflightBase):
    """SI-209: a next_action review dispatch cancelled by review_trigger is
    reported as a failed delegation, not silently dropped."""

    def _org(self):
        return types.SimpleNamespace(
            agents={"main": {}, "reviewer": {}},
            sendwork={"review_trigger": True},
            source=None,
        )

    def test_cancelled_next_action_reports_reason_and_risks(self) -> None:
        parent_id = self.add(to="main", subject="parent run", body="")
        result = runner.AgentResult.from_dict(
            {
                "summary": "done",
                "next_actions": [
                    {
                        "to": "reviewer",
                        "type": "task",
                        "subject": "Review PR #629",
                        "body": "routine slice merge, take a look",
                        "project": None,
                    }
                ],
            }
        )
        failures: list[dict] = []

        class _Agent:
            name = "main"

        with mock.patch.dict(os.environ, {preflight.REVIEW_TRIGGER_ENV: "1"}):
            created = runner._enqueue_actions(
                self.conn,
                self._org(),
                _Agent(),
                {"id": parent_id, "project": None, "root_id": parent_id},
                result,
                None,
                run_id="run_review_trigger",
                failures=failures,
            )
        self.assertEqual(created, [])
        self.assertEqual(len(failures), 1)
        self.assertEqual(failures[0]["reason"], "review_trigger")
        self.assertEqual(failures[0]["risks"], list(preflight.REVIEW_RISK_CLASSES))
        self.assertIn("review_trigger", failures[0]["error"])

        note = runner._note_delegation_failures(result.summary, failures)
        self.assertIn("FAILED DELEGATIONS", note)
        self.assertIn("reviewer: Review PR #629", note)
        self.assertIn("reason=review_trigger", note)

    def test_cancelled_review_dispatch_audits_code_reason_and_risks(self) -> None:
        parent_id = self.add(to="main", subject="parent run", body="")
        result = runner.AgentResult.from_dict(
            {
                "summary": "done",
                "next_actions": [
                    {
                        "to": "reviewer",
                        "type": "task",
                        "subject": "Review PR #629",
                        "body": "routine slice merge, take a look",
                    }
                ],
            }
        )

        class _Agent:
            name = "main"

        with mock.patch.dict(os.environ, {preflight.REVIEW_TRIGGER_ENV: "1"}):
            runner._enqueue_actions(
                self.conn,
                self._org(),
                _Agent(),
                {"id": parent_id, "project": None, "root_id": parent_id},
                result,
                None,
                run_id="run_review_trigger",
                failures=[],
            )
        audit_row = self.conn.execute(
            "SELECT detail_json FROM audit WHERE action = 'action.delegation_cancelled'"
            " ORDER BY id DESC LIMIT 1"
        ).fetchone()
        self.assertIsNotNone(audit_row)
        detail = json.loads(audit_row["detail_json"])
        self.assertEqual(detail["code"], "review_trigger")
        self.assertEqual(detail["risks"], list(preflight.REVIEW_RISK_CLASSES))
        self.assertTrue(detail["reason"])

    def test_triggered_review_dispatch_is_queued_normally(self) -> None:
        parent_id = self.add(to="main", subject="parent run", body="")
        result = runner.AgentResult.from_dict(
            {
                "summary": "done",
                "next_actions": [
                    {
                        "to": "reviewer",
                        "type": "task",
                        "subject": "Review PR #629",
                        "body": "Trigger: risk:data-migration\nbackfills the rows",
                    }
                ],
            }
        )
        failures: list[dict] = []

        class _Agent:
            name = "main"

        with mock.patch.dict(os.environ, {preflight.REVIEW_TRIGGER_ENV: "1"}):
            created = runner._enqueue_actions(
                self.conn,
                self._org(),
                _Agent(),
                {"id": parent_id, "project": None, "root_id": parent_id},
                result,
                None,
                run_id="run_review_trigger",
                failures=failures,
            )
        self.assertEqual(len(created), 1)
        self.assertEqual(failures, [])
        row = self.conn.execute(
            "SELECT recipient, state FROM messages WHERE id = ?", (created[0],)
        ).fetchone()
        self.assertEqual(row["recipient"], "reviewer")
        self.assertEqual(row["state"], "queued")


class AckSuppressionTest(_PreflightBase):
    """R7c: warn on a report that repeats its parent without a state delta."""

    def test_no_delta_report_warns(self) -> None:
        parent = self.add(subject="verdict posted", body="45dafa9 approved")
        warning = preflight.ack_warning(self.conn, parent, "acked, thanks")
        self.assertIsNotNone(warning)
        self.assertIn(parent, warning)

    def test_new_state_token_is_a_delta(self) -> None:
        parent = self.add(subject="verdict posted", body="45dafa9 approved")
        self.assertIsNone(
            preflight.ack_warning(self.conn, parent, "PR #629 merged at 45dafa9")
        )

    def test_report_without_reply_has_no_warning(self) -> None:
        self.assertIsNone(preflight.ack_warning(self.conn, None, "standalone report"))

    def test_allow_ack_suppresses_the_warning(self) -> None:
        parent = self.add(subject="verdict posted", body="45dafa9 approved")
        with mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            code = cli.main([
                "--home", str(self.home), "send", "--from", "pm", "--to", "reviewer", "--type", "report",
                "--subject", "Re: verdict posted", "--reply-to", parent,
                "--body", "acked", "--allow-ack",
            ])
        self.assertEqual(code, 0)
        self.assertNotIn("no state delta", err.getvalue())


class StatePlaceholderRegressionTest(_PreflightBase):
    """Every terminal state must bind against the queries that filter on it.

    The SQL placeholder count has to track ``TERMINAL_STATES``; a hardcoded
    list here would only surface as a sqlite3.ProgrammingError mid-suite.
    """

    def test_each_terminal_state_is_detected_as_finished(self) -> None:
        for state in preflight.TERMINAL_STATES:
            with self.subTest(state=state):
                subject = f"work {state}"
                self.add(state=state, subject=subject, completed_at="2026-11-21T11:55:00Z")
                payload = self.check(subject=subject)
                self.assertEqual(payload["reason"], "duplicate_subject")

    def test_superseded_query_binds_the_terminal_tuple(self) -> None:
        root = self.add(
            state="done", subject="old work", created_at="2026-11-21T11:00:00Z"
        )
        self.add(
            root_id=root,
            state="queued",
            subject="follow up",
            created_at="2026-11-21T11:05:00Z",
        )
        payload = self.check(subject="new work", body="other", root_id=root)
        self.assertEqual(payload["reason"], "superseded")


if __name__ == "__main__":
    unittest.main()
