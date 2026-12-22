"""alert_once delivery order: host-side alerts must not depend on the outbox.

The 2026-12-12 crash-loop alert was queued to an outbox drained by the
supervisor that could not start, so the human never received it. Host-side
callers now pass ``direct=True`` to try SMTP before queueing.

Run with:  python3 -m unittest system.tests.test_notifier_alert -v
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import notifier  # noqa: E402
from agentsctl.config import Settings  # noqa: E402


class AlertOnceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name) / "agents"
        self.home.mkdir()
        self.settings = Settings(home=self.home, file_env={}, env={})

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_direct_tries_smtp_before_outbox(self) -> None:
        with mock.patch.object(notifier, "notify", return_value=True) as mail, \
             mock.patch.object(notifier, "_enqueue_alert") as queue:
            delivered = notifier.alert_once(
                self.settings, "watchdog:escalate:checkout-drift", "s", "b", direct=True
            )
        self.assertTrue(delivered)
        mail.assert_called_once()
        queue.assert_not_called()
        state = json.loads((self.home / "runtime" / "health-alerts.json").read_text())
        self.assertIn("watchdog:escalate:checkout-drift", state)

    def test_direct_falls_back_to_outbox_when_smtp_fails(self) -> None:
        with mock.patch.object(notifier, "notify", return_value=False) as mail, \
             mock.patch.object(notifier, "_enqueue_alert", return_value=True) as queue:
            delivered = notifier.alert_once(self.settings, "k", "s", "b", direct=True)
        self.assertTrue(delivered)
        mail.assert_called_once()
        queue.assert_called_once()

    def test_default_still_queues_first_for_sandboxed_callers(self) -> None:
        with mock.patch.object(notifier, "notify", return_value=True) as mail, \
             mock.patch.object(notifier, "_enqueue_alert", return_value=True) as queue:
            delivered = notifier.alert_once(self.settings, "k", "s", "b")
        self.assertTrue(delivered)
        queue.assert_called_once()
        mail.assert_not_called()

    def test_cooldown_suppresses_a_repeat_alert(self) -> None:
        with mock.patch.object(notifier, "notify", return_value=True) as mail:
            self.assertTrue(notifier.alert_once(self.settings, "k", "s", "b", direct=True))
            self.assertFalse(notifier.alert_once(self.settings, "k", "s", "b", direct=True))
        self.assertEqual(mail.call_count, 1)


if __name__ == "__main__":
    unittest.main()
