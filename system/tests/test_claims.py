"""SI-049: intent-fingerprint claim registry across different root_ids.

Run with:  python3 -m unittest system.tests.test_claims -v
"""

from __future__ import annotations

import contextlib
import io
import os
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
for _ambient in [key for key in os.environ if key.startswith("AGENTS_")]:
    del os.environ[_ambient]

from agentsctl import claims, cli, db, inbox  # noqa: E402
from agentsctl.config import Settings  # noqa: E402
from agentsctl.models import Envelope  # noqa: E402

# No branch or repo#PR: SI-041 target coalescing must not see these as one
# work item, so the registry is what collapses them.
BODY = (
    "Summarize the delivery metrics for the sprint and report the top three risks. "
    "Reply on msg_1795353604285f1af41 by 2026-11-22T09:00:00Z; see /home/user/projects/agents/x.py."
)

#: Same intent, different bytes: W9 now rejects an identical re-send, and the
#: fingerprint deliberately ignores this volatile timestamp, so this is the
#: same request sent again rather than a duplicate send.
BODY_AGAIN = BODY.replace("2026-11-22T09:00:00Z", "2026-11-22T09:05:00Z")


class ClaimRegistryTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.mailbox = inbox.Mailbox(self.settings.mail_dir)

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def send(self, body: str = BODY, subject: str = "Summarize delivery metrics", sender: str = "pm") -> str:
        envelope = Envelope(
            to="main", sender=sender, type="task", subject=subject, body=body, project="agents"
        )
        return inbox.enqueue(self.conn, envelope, self.mailbox)

    def state(self, message_id: str) -> str:
        return self.conn.execute(
            "SELECT state FROM messages WHERE id = ?", (message_id,)
        ).fetchone()["state"]

    def audit(self, action: str) -> list[dict]:
        rows = self.conn.execute(
            "SELECT detail_json FROM audit WHERE action = ? ORDER BY id", (action,)
        ).fetchall()
        return [db.loads(row["detail_json"], {}) for row in rows]

    def test_same_intent_different_root_is_logged_in_advisory(self) -> None:
        first = self.send()
        second = self.send(body=BODY_AGAIN)
        self.assertNotEqual(
            self.conn.execute("SELECT root_id FROM messages WHERE id=?", (first,)).fetchone()["root_id"],
            self.conn.execute("SELECT root_id FROM messages WHERE id=?", (second,)).fetchone()["root_id"],
        )
        self.assertEqual(self.state(first), "queued")
        self.assertEqual(self.state(second), "queued")
        conflicts = self.audit("claim_conflict")
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0]["of_message"], first)
        self.assertEqual(conflicts[0]["mode"], "advisory")
        # Advisory still records both claims, so the conflict is visible.
        self.assertEqual(len(claims.recent(self.conn)), 2)

    def test_same_intent_different_root_is_blocked_in_enforce(self) -> None:
        first = self.send()
        with mock.patch.dict(os.environ, {claims.CLAIM_MODE_ENV: "enforce"}):
            second = self.send(body=BODY_AGAIN)
        self.assertEqual(self.state(first), "queued")
        self.assertEqual(self.state(second), "cancelled")
        row = self.conn.execute(
            "SELECT cancel_detail FROM messages WHERE id = ?", (second,)
        ).fetchone()
        detail = db.loads(row["cancel_detail"], {})
        self.assertEqual(detail["of"], first)
        self.assertTrue(detail["claim"].startswith("claim_"))
        self.assertEqual(len(self.audit("claim_conflict")), 1)

    def test_distinct_intents_never_blocked(self) -> None:
        with mock.patch.dict(os.environ, {claims.CLAIM_MODE_ENV: "enforce"}):
            first = self.send()
            second = self.send(subject="Rebase the feature branch instead", body="Rebase agent/ops/other-2 on main.")
        self.assertEqual(self.state(first), "queued")
        self.assertEqual(self.state(second), "queued")
        self.assertEqual(self.audit("claim_conflict"), [])

    def test_volatile_fields_do_not_change_the_fingerprint(self) -> None:
        first = claims.intent_fingerprint("main", "Fix it", BODY, "agents")
        varied = BODY.replace("msg_1795353604285f1af41", "msg_deadbeef1234").replace(
            "2026-11-22T09:00:00Z", "2026-11-23T11:22:00Z"
        ).replace("/home/user/projects/agents/x.py", "/tmp/other.py")
        second = claims.intent_fingerprint("main", "Fix it", varied, "agents")
        self.assertEqual(first, second)

    def test_failed_claim_frees_the_fingerprint(self) -> None:
        first = self.send()
        self.conn.execute("UPDATE messages SET state='failed' WHERE id=?", (first,))
        with mock.patch.dict(os.environ, {claims.CLAIM_MODE_ENV: "enforce"}):
            second = self.send(body=BODY_AGAIN)
        self.assertEqual(self.state(second), "queued")
        self.assertEqual(self.audit("claim_conflict"), [])

    def test_cli_lists_live_claims_with_runs(self) -> None:
        first = self.send()
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, status, started_at) VALUES (?, ?, ?, ?, ?)",
            ("run_test0001", first, "main", "running", db.iso()),
        )
        self.conn.commit()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(["--home", str(self.home), "claims", "--json"])
        self.assertEqual(code, 0)
        payload = db.loads(out.getvalue(), {})
        self.assertEqual(payload["mode"], "advisory")
        self.assertEqual(len(payload["claims"]), 1)
        self.assertEqual(payload["claims"][0]["message_id"], first)
        self.assertEqual([run["id"] for run in payload["claims"][0]["runs"]], ["run_test0001"])


if __name__ == "__main__":
    unittest.main()
