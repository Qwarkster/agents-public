"""SI-022: settle a needs_input parent when a done reply answers it.

Runs the real hook script (``system/hooks/settle-parent.py``) against a
throwaway home, the same way the ``run.end`` lifecycle hook does.

Run with:  python3 -m unittest system.tests.test_settle_parent_hook -v
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "system"))

from agentsctl import db, inbox  # noqa: E402
from agentsctl.config import Org, Settings  # noqa: E402
from agentsctl.models import Envelope  # noqa: E402

HOOK = REPO_ROOT / "system" / "hooks" / "settle-parent.py"

QUESTION = (
    "UpstreamApp #37: keep deploy source sync default-ON, or flip to opt-in? "
    "Options: (A) keep default-ON, (B) flip to opt-in, (C) dedicated deploy clone."
)


class SettleParentHookTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.addCleanup(self.conn.close)
        self.mailbox = inbox.Mailbox(self.settings.mail_dir)

    def _message(self, **kwargs) -> str:
        payload = {
            "to": "main",
            "from": "main",
            "type": "report",
            "subject": "s",
            "body": "b",
        }
        payload.update(kwargs)
        return inbox.enqueue(self.conn, Envelope.from_dict(payload), self.mailbox, ["main"])

    def _parent(
        self,
        body: str = QUESTION,
        state: str = "needs_input",
        questions: list[str] | None = None,
    ) -> str:
        parent_id = self._message(subject="nextdev CI healthy", body=body)
        inbox.set_state(self.conn, parent_id, state, mailbox=self.mailbox)
        self._run(parent_id, questions or [])
        return parent_id

    def _run(
        self,
        message_id: str,
        questions: list[str] | None = None,
        *,
        result: object = ...,
        started_at: str | None = None,
    ) -> None:
        """A finished run row, so the hook can read the parent's questions.

        ``result=None`` writes a newest run with no result yet (still running or
        crashed); ``result`` as a dict is stored as-is.
        """
        if result is ...:
            result = {
                "status": "needs_input" if questions else "done",
                "questions": questions or [],
            }
        stored = result if result is None or isinstance(result, str) else json.dumps(result)
        moment = started_at or db.iso()
        self.conn.execute(
            "INSERT INTO runs (id, message_id, agent, mode, status, result_json,"
            " started_at, ended_at) VALUES (?, ?, 'main', 'job', 'completed', ?, ?, ?)",
            (db.new_id("run"), message_id, stored, moment, moment),
        )
        self.conn.commit()

    def _reply(
        self, parent_id: str, body: str, *, sender: str = "main", refs: dict | None = None
    ) -> str:
        return self._message(
            **{"from": sender},
            subject="Re: nextdev CI healthy",
            body=body,
            reply_to=parent_id,
            refs=refs or {},
        )

    def _fire(self, message_id: str, *, status: str = "done", summary: str = "answered") -> dict:
        payload = {
            "event": "run.end",
            "ts": db.iso(),
            "run_id": "run_test",
            "message_id": message_id,
            "status": status,
            "run_status": "completed",
            "summary": summary,
        }
        env = dict(os.environ)
        env["AGENTS_HOME"] = str(self.home)
        proc = subprocess.run(
            [sys.executable, str(HOOK)],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            cwd=str(REPO_ROOT),
            env=env,
            timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout) if proc.stdout.strip() else {}

    def _state(self, message_id: str) -> str:
        return self.conn.execute(
            "SELECT state FROM messages WHERE id = ?", (message_id,)
        ).fetchone()["state"]

    def _audit(self) -> list[dict]:
        return [
            dict(row)
            for row in self.conn.execute(
                "SELECT actor, action, target, detail_json FROM audit ORDER BY id"
            )
        ]

    def _audits(self, action: str) -> list[dict]:
        return [row for row in self._audit() if row["action"] == action]

    def test_done_reply_settles_parent_and_audits(self) -> None:
        parent_id = self._parent()
        reply_id = self._reply(parent_id, "The A option is acceptable.")
        outcome = self._fire(reply_id, summary="The A option is acceptable.")
        self.assertEqual(outcome["action"], "settled")
        self.assertEqual(self._state(parent_id), "done")
        rows = self._audits("message.parent_settled")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["target"], parent_id)
        detail = json.loads(rows[0]["detail_json"])
        self.assertEqual(detail["answered_by"], reply_id)
        self.assertEqual(detail["run_id"], "run_test")

    def test_failed_reply_leaves_parent_needs_input(self) -> None:
        parent_id = self._parent()
        reply_id = self._reply(parent_id, "The A option is acceptable.")
        self._fire(reply_id, status="failed")
        self.assertEqual(self._state(parent_id), "needs_input")
        self.assertEqual(self._audits("message.parent_settled"), [])
        self.assertEqual(self._audits("message.parent_settle_skip"), [])

    def test_empty_summary_does_not_settle(self) -> None:
        parent_id = self._parent()
        reply_id = self._reply(parent_id, "The A option is acceptable.")
        self._fire(reply_id, summary="")
        self.assertEqual(self._state(parent_id), "needs_input")
        self.assertEqual(self._audits("message.parent_settled"), [])

    def test_unrelated_reply_skips_with_audit(self) -> None:
        parent_id = self._parent()
        reply_id = self._reply(parent_id, "Lunch moved to Thursday, thanks.")
        outcome = self._fire(reply_id, summary="Lunch moved")
        self.assertEqual(outcome["action"], "skip")
        self.assertEqual(self._state(parent_id), "needs_input")
        self.assertEqual(self._audits("message.parent_settled"), [])
        rows = self._audits("message.parent_settle_skip")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["target"], parent_id)
        self.assertEqual(json.loads(rows[0]["detail_json"])["answered_by"], reply_id)

    def test_parent_already_done_is_a_noop(self) -> None:
        parent_id = self._parent(state="done")
        reply_id = self._reply(parent_id, "The A option is acceptable.")
        before = self._audit()
        self._fire(reply_id)
        self.assertEqual(self._state(parent_id), "done")
        self.assertEqual(self._audit(), before)

    def test_agent_reply_cannot_close_a_human_question(self) -> None:
        parent_id = self._parent(questions=[QUESTION])
        reply_id = self._reply(
            parent_id, "Confirmed: keep the deploy default-ON, opt-in stays optional."
        )
        outcome = self._fire(reply_id, summary="keep the deploy default-ON")
        self.assertEqual(outcome["action"], "skip")
        self.assertIn("human question", outcome["reason"])
        self.assertEqual(self._state(parent_id), "needs_input")
        self.assertEqual(self._audits("message.parent_settled"), [])
        rows = self._audits("message.parent_settle_skip")
        self.assertEqual(len(rows), 1)
        self.assertEqual(json.loads(rows[0]["detail_json"])["questions"], 1)

    def test_human_reply_closes_a_human_question_without_shared_tokens(self) -> None:
        parent_id = self._parent(questions=[QUESTION])
        reply_id = self._reply(
            parent_id,
            "Yes.",
            sender="human",
            refs={"operator": {"human": True, "source": "panel"}},
        )
        outcome = self._fire(reply_id, summary="approved")
        self.assertEqual(outcome["action"], "settled")
        self.assertEqual(self._state(parent_id), "done")
        detail = json.loads(self._audits("message.parent_settled")[0]["detail_json"])
        self.assertEqual(detail["answerer"], "human")

    def test_bare_human_sender_cannot_close_a_human_question(self) -> None:
        # `agentsctl send --from human` used to be the default and is writable by
        # any agent shell, so the sender string alone is not evidence.
        parent_id = self._parent(questions=[QUESTION])
        reply_id = self._reply(parent_id, "Yes.", sender="human")
        outcome = self._fire(reply_id, summary="approved")
        self.assertEqual(outcome["action"], "skip")
        self.assertIn("human question", outcome["reason"])
        self.assertEqual(self._state(parent_id), "needs_input")
        self.assertEqual(self._audits("message.parent_settled"), [])

    def test_operator_marker_from_cli_closes_a_human_question(self) -> None:
        parent_id = self._parent(questions=[QUESTION])
        reply_id = self._reply(
            parent_id,
            "Approved.",
            refs={"operator": {"human": True, "source": "cli"}},
        )
        outcome = self._fire(reply_id, summary="approved")
        self.assertEqual(outcome["action"], "settled")
        self.assertEqual(self._state(parent_id), "done")

    def test_running_newest_run_is_not_masked_by_an_older_clean_run(self) -> None:
        parent_id = self._message(subject="nextdev CI healthy", body=QUESTION)
        inbox.set_state(self.conn, parent_id, "needs_input", mailbox=self.mailbox)
        self._run(parent_id, [QUESTION], started_at="2026-12-04T09:00:00Z")
        self._run(parent_id, [], started_at="2026-12-04T10:00:00Z")
        self._run(parent_id, None, result=None, started_at="2026-12-04T11:00:00Z")
        reply_id = self._reply(
            parent_id, "Confirmed: keep the deploy default-ON, opt-in stays optional."
        )
        outcome = self._fire(reply_id, summary="keep the deploy default-ON")
        self.assertEqual(outcome["action"], "skip")
        self.assertIn("unavailable", outcome["reason"])
        self.assertEqual(self._state(parent_id), "needs_input")
        self.assertEqual(self._audits("message.parent_settled"), [])

    def test_trusted_email_reply_closes_a_human_question(self) -> None:
        parent_id = self._parent(questions=[QUESTION])
        reply_id = self._reply(
            parent_id,
            "Approved.",
            sender="owner@example.com",
            refs={
                "provenance": {
                    "trusted": True,
                    "site": None,
                    "sender": "owner@example.com",
                    "auth_ok": True,
                }
            },
        )
        outcome = self._fire(reply_id, summary="approved")
        self.assertEqual(outcome["action"], "settled")
        self.assertEqual(self._state(parent_id), "done")

    def test_untrusted_peer_reply_cannot_close_a_human_question(self) -> None:
        parent_id = self._parent(questions=[QUESTION])
        reply_id = self._reply(
            parent_id,
            "Keep the deploy default-ON.",
            sender="office@example.com",
            refs={
                "provenance": {
                    "trusted": False,
                    "site": "office",
                    "sender": "office@example.com",
                    "auth_ok": True,
                }
            },
        )
        outcome = self._fire(reply_id, summary="keep the deploy default-ON")
        self.assertEqual(outcome["action"], "skip")
        self.assertEqual(self._state(parent_id), "needs_input")

    def test_missing_parent_result_does_not_settle_on_agent_reply(self) -> None:
        parent_id = self._message(subject="nextdev CI healthy", body=QUESTION)
        inbox.set_state(self.conn, parent_id, "needs_input", mailbox=self.mailbox)
        reply_id = self._reply(parent_id, "The A option is acceptable.")
        outcome = self._fire(reply_id)
        self.assertEqual(outcome["action"], "skip")
        self.assertIn("unavailable", outcome["reason"])
        self.assertEqual(self._state(parent_id), "needs_input")

    def test_cli_send_as_human_needs_the_operator_flag(self) -> None:
        from agentsctl import cli

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = cli.main(
                ["--home", str(self.home), "send", "--to", "main", "--subject", "ping", "--body", "hello"]
            )
        self.assertEqual(code, 2)
        self.assertIn("--operator", err.getvalue())
        count = self.conn.execute("SELECT COUNT(*) AS n FROM messages").fetchone()["n"]
        self.assertEqual(count, 0)

    def test_cli_operator_send_stamps_the_marker(self) -> None:
        from agentsctl import cli, untrusted

        # `agentsctl --home` resolves the org from <home>/system/config/org.json.
        config_dir = self.home / "system" / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy(REPO_ROOT / "system" / "config" / "org.json", config_dir / "org.json")
        with contextlib.redirect_stdout(io.StringIO()):
            code = cli.main(
                [
                    "--home", str(self.home), "send", "--to", "main",
                    "--subject", "ping", "--body", "hello", "--operator",
                ]
            )
        self.assertEqual(code, 0)
        row = self.conn.execute(
            "SELECT sender, refs_json FROM messages ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(row["sender"], "human")
        self.assertTrue(untrusted.is_operator(db.loads(row["refs_json"], {})))

    def test_config_wires_the_hook(self) -> None:
        org = Org.load(REPO_ROOT / "system" / "config" / "org.json")
        self.assertIn("python3 system/hooks/settle-parent.py", org.hooks["run.end"])


if __name__ == "__main__":
    unittest.main()
