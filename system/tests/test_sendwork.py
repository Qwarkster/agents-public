"""S2/S3 send-work backends: gated Low Power cap and per-task non-peak defer."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import db, inbox, low_power, web  # noqa: E402
from agentsctl.config import Org, PeakWindow, Settings  # noqa: E402
from agentsctl.models import Envelope  # noqa: E402
from agentsctl.supervisor import Supervisor  # noqa: E402

WINDOW = PeakWindow(days=(0, 1, 2, 3, 4), windows=((60, 240), (360, 600)), tz="UTC")
PEAK = datetime(2026, 11, 25, 2, 0, tzinfo=timezone.utc)          # Wed 02:00
WAKE = datetime(2026, 11, 25, 4, 0, tzinfo=timezone.utc)          # off-peak opens


def make_org(home: Path, agents: dict, enabled: bool) -> Org:
    path = home / "system" / "config" / "org.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "agents": agents,
        "projects": {},
        "schedules": [],
        "spend": {"peak_window": {"tz": "UTC", "days": ["mon", "tue", "wed", "thu", "fri"],
                                  "windows": [{"start": "01:00", "end": "04:00"},
                                              {"start": "06:00", "end": "10:00"}]}},
        "sendwork": {"low_power": {"enabled": enabled, "percentage": 100}},
    }), encoding="utf-8")
    return Org.load(path)


class GateTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={"AGENTS_MAX_PARALLEL": "6"})
        self.settings.ensure_dirs()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_gate_off_keeps_normal_cap(self) -> None:
        org = make_org(self.home, {"alpha": {"role": "Alpha"}}, enabled=False)
        self.assertFalse(low_power.enabled(org))
        self.assertEqual(low_power.effective_cap(self.settings, WINDOW, now=PEAK,
                                                 enabled=low_power.enabled(org)), 6)
        status = low_power.status(self.settings, WINDOW, now=PEAK, enabled=False)
        self.assertFalse(status["enabled"])
        self.assertFalse(status["engaged"])
        self.assertEqual((status["mode"], status["percentage"]), ("manual", 100))

    def test_gate_off_rejects_writes(self) -> None:
        with self.assertRaises(ValueError):
            low_power.set_percentage(self.settings, 50, WINDOW, now=PEAK, enabled=False)

    def test_gate_on_defaults_to_100_and_honours_manual_percentage(self) -> None:
        org = make_org(self.home, {"alpha": {"role": "Alpha"}}, enabled=True)
        self.assertEqual((low_power.enabled(org),
                          low_power.default_percentage(org)), (True, 100))
        self.assertEqual(low_power.effective_cap(
            self.settings, WINDOW, now=PEAK, enabled=True,
            default_percentage=low_power.default_percentage(org)), 6)
        low_power.set_percentage(self.settings, 50, WINDOW, now=PEAK, enabled=True)
        self.assertEqual(low_power.effective_cap(
            self.settings, WINDOW, now=PEAK, enabled=True,
            default_percentage=low_power.default_percentage(org)), 3)


class CapDispatchTests(unittest.TestCase):
    """Manual caps on a home-sized normal cap of 4: 50% allows two, 25% one."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={"AGENTS_MAX_PARALLEL": "4"})
        self.settings.ensure_dirs()
        self.gate = threading.Event()

    def tearDown(self) -> None:
        self.gate.set()
        self._tmp.cleanup()

    def _supervisor(self, enabled: bool, count: int, percentage=None):
        agents = {f"a{i}": {"role": f"A{i}"} for i in range(count)}
        org = make_org(self.home, agents, enabled=enabled)
        if percentage is not None:
            low_power.set_percentage(self.settings, percentage, WINDOW, now=PEAK,
                                     enabled=enabled, default_percentage=100)
        conn = db.connect(self.settings.db_path)
        db.init_db(conn)
        for i in range(count):
            inbox.enqueue(conn, Envelope.from_dict({
                "to": f"a{i}", "from": "human", "type": "task",
                "subject": f"work {i}", "body": "b",
            }), inbox.Mailbox(self.settings.mail_dir), list(org.agents))
        sup = Supervisor(self.settings, org)
        sup.org = org
        sup._run_one = lambda message_id: self.gate.wait(5)  # hold slots open
        sup._on_done = lambda *args, **kwargs: None
        sup.dispatch(conn)
        running = conn.execute("SELECT COUNT(*) AS n FROM messages WHERE state IN ('claimed','running')").fetchone()["n"]
        conn.close()
        sup.close()
        return int(running)

    def test_manual_50_percent_allows_two_and_holds_the_third(self) -> None:
        self.assertEqual(self._supervisor(True, 3, percentage=50), 2)

    def test_manual_25_percent_allows_one(self) -> None:
        self.assertEqual(self._supervisor(True, 3, percentage=25), 1)

    def test_manual_100_percent_lets_all_three_run(self) -> None:
        self.assertEqual(self._supervisor(True, 3), 3)

    def test_disabled_gate_lets_all_three_run(self) -> None:
        self.assertEqual(self._supervisor(False, 3), 3)


class DeferTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={"AGENTS_MAX_PARALLEL": "6"})
        self.settings.ensure_dirs()
        self.org = make_org(self.home, {"alpha": {"role": "Alpha"}}, enabled=True)
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.conn.execute("INSERT INTO agents (name, role, state, updated_at) VALUES ('alpha', 'Alpha', 'idle', ?)", (db.iso(),))
        self.mailbox = inbox.Mailbox(self.settings.mail_dir)
        self._servers = []
        self._opener = build_opener(ProxyHandler({}))

    def tearDown(self) -> None:
        for httpd in self._servers:
            httpd.shutdown()
            httpd.server_close()
        self.conn.close()
        self._tmp.cleanup()

    def enqueue(self) -> str:
        return inbox.enqueue(self.conn, Envelope.from_dict({
            "to": "alpha", "from": "human", "type": "task", "subject": "defer me", "body": "b",
        }), self.mailbox, list(self.org.agents))

    def serve(self) -> str:
        bound = type("BoundHandler", (web.Handler,), {"settings": self.settings, "org": self.org})
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), bound)
        httpd.daemon_threads = True
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self._servers.append(httpd)
        return f"http://127.0.0.1:{httpd.server_address[1]}"

    def post(self, url: str, payload: dict) -> tuple[int, dict]:
        request = Request(url, data=json.dumps(payload).encode(), method="POST",
                          headers={"Content-Type": "application/json"})
        try:
            with self._opener.open(request, timeout=5) as response:
                return response.status, json.loads(response.read())
        except HTTPError as exc:
            return exc.code, json.loads(exc.read() or b"{}")

    def test_defer_accepted_with_wake_and_reason(self) -> None:
        message_id = self.enqueue()
        base = self.serve()
        status, body = self.post(f"{base}/api/queue/{message_id}/defer",
                                 {"deferred": True, "reason": "wait for off-peak"})
        self.assertEqual(status, 200)
        self.assertTrue(body["deferred"])
        self.assertEqual(body["defer_reason"], "wait for off-peak")
        self.assertIsNone(inbox.claim(self.conn, "alpha", 60, now=db.iso(PEAK)))

    def test_defer_survives_restart_and_releases_at_window_open(self) -> None:
        message_id = self.enqueue()
        base = self.serve()
        self.assertEqual(self.post(f"{base}/api/queue/{message_id}/defer", {"deferred": True})[0], 200)
        self.conn.close()
        self.conn = db.connect(self.settings.db_path)          # "restart"
        row = self.conn.execute("SELECT not_before FROM messages WHERE id = ?", (message_id,)).fetchone()
        expected = db.iso(WINDOW.next_off_peak(db.utcnow()))
        self.assertEqual(row["not_before"], expected)
        self.assertIsNone(inbox.claim(self.conn, "alpha", 60, now=db.iso(PEAK)))
        claimed = inbox.claim(self.conn, "alpha", 60, now=row["not_before"])
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["id"], message_id)

    def test_clear_releases_immediately(self) -> None:
        message_id = self.enqueue()
        base = self.serve()
        self.assertEqual(self.post(f"{base}/api/queue/{message_id}/defer", {"deferred": True})[0], 200)
        self.assertEqual(self.post(f"{base}/api/queue/{message_id}/defer", {"deferred": False})[0], 200)
        claimed = inbox.claim(self.conn, "alpha", 60, now=db.iso(PEAK))
        self.assertEqual(claimed["id"], message_id)


if __name__ == "__main__":
    unittest.main()
