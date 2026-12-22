"""SI-122: off-peak enqueue for non-urgent agent-to-agent handoffs.

A normal or low priority ``task`` from one configured agent to another that is
enqueued inside the paid peak window gets ``not_before`` at the window edge.
Urgent/high mail, human mail, non-task mail and off-peak enqueues keep their
immediate delivery.

Offline: no network, no model call.

Run with:
    python3 -m unittest system.tests.test_offpeak_dispatch -v
"""

from __future__ import annotations

import unittest

import argparse
import io
import json
import sys
import tempfile
from contextlib import redirect_stdout
from pathlib import Path

from system.agentsctl import cli, db, inbox, web
from system.agentsctl.config import AgentConfig, Org, PeakWindow, Settings
from system.agentsctl.models import Envelope

# 2026-12-11 is a Friday: 02:10 UTC is inside 01:00-04:00 UTC, and the next
# off-peak minute is 04:00 UTC.
PEAK_MOMENT = "2026-12-11T02:10:00Z"
OFFPEAK_EDGE = "2026-12-11T04:00:00Z"


class OffPeakDispatchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = db.connect(":memory:", timeout=1)
        db.init_db(self.conn)
        self.agents = [AgentConfig(name="ops"), AgentConfig(name="pm")]
        self.org = Org(
            agents={agent.name: agent for agent in self.agents},
            projects={},
            schedules=[],
            defaults={},
            source=None,
            peak_window=PeakWindow(windows=((60, 240),), tz="UTC"),
        )

    def enqueue(self, **overrides) -> str:
        fields = {
            "to": "pm",
            "sender": "ops",
            "type": "task",
            "priority": "normal",
            "subject": "handoff",
            "body": "work",
            "created_at": PEAK_MOMENT,
        }
        fields.update(overrides)
        return inbox.enqueue(
            self.conn, Envelope(**fields), None, self.agents, org=self.org
        )

    def not_before(self, message_id: str):
        row = self.conn.execute(
            "SELECT not_before FROM messages WHERE id = ?", (message_id,)
        ).fetchone()
        return row["not_before"]

    def test_normal_agent_to_agent_at_peak_is_deferred_to_the_edge(self) -> None:
        message_id = self.enqueue()
        self.assertEqual(OFFPEAK_EDGE, self.not_before(message_id))

    def test_low_priority_is_deferred(self) -> None:
        message_id = self.enqueue(priority="low")
        self.assertEqual(OFFPEAK_EDGE, self.not_before(message_id))

    def test_high_and_urgent_keep_immediate_delivery(self) -> None:
        for priority in ("high", "urgent"):
            with self.subTest(priority=priority):
                message_id = self.enqueue(priority=priority, subject=f"handoff {priority}")
                self.assertIsNone(self.not_before(message_id))

    def test_human_mail_is_not_deferred(self) -> None:
        message_id = self.enqueue(sender="human")
        self.assertIsNone(self.not_before(message_id))

    def test_non_task_mail_is_not_deferred(self) -> None:
        message_id = self.enqueue(type="report")
        self.assertIsNone(self.not_before(message_id))

    def test_offpeak_enqueue_keeps_immediate_delivery(self) -> None:
        message_id = self.enqueue(created_at="2026-12-11T05:30:00Z")
        self.assertIsNone(self.not_before(message_id))

    def test_weekend_is_off_peak(self) -> None:
        message_id = self.enqueue(created_at="2026-12-12T02:10:00Z")
        self.assertIsNone(self.not_before(message_id))

    def test_no_peak_window_configured_keeps_immediate_delivery(self) -> None:
        self.org.peak_window = None
        message_id = self.enqueue()
        self.assertIsNone(self.not_before(message_id))

    def _thread_root(self, sender: str = "web", **overrides) -> str:
        fields = {
            "to": "ops",
            "sender": sender,
            "type": "task",
            "priority": "normal",
            "subject": "human request",
            "body": "please do this",
            "created_at": PEAK_MOMENT,
        }
        fields.update(overrides)
        return inbox.enqueue(
            self.conn, Envelope(**fields), None, self.agents, org=self.org
        )

    def test_web_origin_thread_is_not_deferred(self) -> None:
        root = self._thread_root()
        message_id = self.enqueue(
            sender="ops", root_id=root, reply_to=root, subject="forwarded human task"
        )
        self.assertIsNone(self.not_before(message_id))

    def test_operator_marked_human_thread_is_not_deferred(self) -> None:
        from system.agentsctl import untrusted

        root = self._thread_root(
            sender="human",
            refs={untrusted.OPERATOR_KEY: untrusted.operator_marker(source="cli")},
        )
        message_id = self.enqueue(sender="ops", root_id=root, reply_to=root)
        self.assertIsNone(self.not_before(message_id))

    def test_human_email_thread_is_not_deferred(self) -> None:
        root = self._thread_root(sender="owner@example.com")
        row = self.conn.execute("SELECT category FROM messages WHERE id = ?", (root,)).fetchone()
        self.assertEqual(row["category"], "human")
        message_id = self.enqueue(sender="ops", root_id=root, reply_to=root)
        self.assertIsNone(self.not_before(message_id))

    def test_untrusted_peer_thread_still_defers(self) -> None:
        from system.agentsctl import untrusted

        root = self._thread_root(
            sender="peer@other.example",
            refs={"provenance": untrusted.provenance(False, site="office", sender="peer@other.example", auth_ok=None)},
        )
        message_id = self.enqueue(sender="ops", root_id=root, reply_to=root)
        self.assertEqual(OFFPEAK_EDGE, self.not_before(message_id))

    def test_agent_rooted_thread_still_defers(self) -> None:
        root = self.enqueue(sender="ops", subject="agent root")
        self.assertEqual(OFFPEAK_EDGE, self.not_before(root))
        child = self.enqueue(sender="ops", root_id=root, reply_to=root, subject="agent follow-up")
        self.assertEqual(OFFPEAK_EDGE, self.not_before(child))

    def test_irrelevant_peak_holds_no_handoff(self) -> None:
        # spend.peak_window.relevant: false (OpenScale has no peak rates): no
        # agent-to-agent task waits for an off-peak edge, at any priority and
        # whatever the thread root.
        self.org.peak_window = PeakWindow(windows=((60, 240),), tz="UTC", relevant=False)
        self.assertIsNone(self.not_before(self.enqueue()))
        self.assertIsNone(self.not_before(self.enqueue(priority="low")))
        root = self.enqueue(sender="ops", subject="agent root")
        self.assertIsNone(self.not_before(root))
        child = self.enqueue(sender="ops", root_id=root, reply_to=root, priority="low")
        self.assertIsNone(self.not_before(child))


class DeferredVisibilityTests(unittest.TestCase):
    def setUp(self) -> None:
        from datetime import timedelta

        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        config = self.home / "system" / "config" / "org.json"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(
            json.dumps(
                {
                    "agents": {"ops": {"role": "Ops"}, "pm": {"role": "PM"}},
                    "projects": {},
                    "schedules": [],
                    "spend": {
                        "peak_window": {
                            "tz": "UTC",
                            "days": ["mon", "tue", "wed", "thu", "fri"],
                            "windows": [{"start": "01:00", "end": "04:00"}],
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        self.org = Org.load(config)
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.agents = list(self.org.agents.values())
        now = db.utcnow()
        peak = now.replace(hour=2, minute=10, second=0, microsecond=0)
        if peak <= now:
            peak += timedelta(days=1)
        while peak.weekday() >= 5:
            peak += timedelta(days=1)
        self.peak_moment = db.iso(peak)
        self.offpeak_edge = db.iso(peak.replace(hour=4, minute=0))
        self.message_id = inbox.enqueue(
            self.conn,
            Envelope(
                id="msg_deferred_offpeak",
                to="pm",
                sender="ops",
                type="task",
                priority="normal",
                subject="held handoff",
                body="work",
                created_at=self.peak_moment,
            ),
            None,
            self.agents,
            org=self.org,
        )

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def test_status_json_and_text_label_deferred_until(self) -> None:
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.cmd_status(argparse.Namespace(home=str(self.home), json=True, no_prs=True))
        self.assertEqual(code, 0)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["deferred_count"], 1)
        item = payload["deferred"][0]
        self.assertEqual(item["id"], self.message_id)
        self.assertEqual(item["deferred_until"], self.offpeak_edge)
        self.assertEqual(item["defer_reason"], "offpeak")

        text = io.StringIO()
        with redirect_stdout(text):
            code = cli.cmd_status(argparse.Namespace(home=str(self.home), json=False, no_prs=True))
        self.assertEqual(code, 0)
        rendered = text.getvalue()
        self.assertIn("deferred:", rendered)
        self.assertIn(self.message_id, rendered)
        self.assertIn(self.offpeak_edge, rendered)

    def test_queue_snapshot_labels_deferred_until_and_reason(self) -> None:
        snapshot = web.queue_snapshot(
            self.conn,
            [(agent.name, agent.role) for agent in self.agents],
            6,
        )
        item = next(
            row
            for agent in snapshot["agents"]
            for row in agent["items"]
            if row["id"] == self.message_id
        )
        self.assertTrue(item["deferred"])
        self.assertEqual(item["deferred_until"], self.offpeak_edge)
        self.assertEqual(item["defer_reason"], "offpeak")


if __name__ == "__main__":
    unittest.main()
