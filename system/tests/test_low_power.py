"""Low Power manual caps + per-task defer: state, metrics block, queue contract and POSTs."""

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
from agentsctl.config import ConfigError, Org, PeakWindow, Settings  # noqa: E402
from agentsctl.models import Envelope  # noqa: E402

WINDOW = PeakWindow(days=(0, 1, 2, 3, 4), windows=((60, 240), (360, 600)), tz="UTC")
PEAK = datetime(2026, 11, 25, 2, 0, tzinfo=timezone.utc)      # Wednesday 02:00
OFF_PEAK = datetime(2026, 11, 25, 12, 0, tzinfo=timezone.utc)  # Wednesday 12:00


class LowPowerStateTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={"AGENTS_MAX_PARALLEL": "6"})
        self.settings.ensure_dirs()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_default_is_manual_100_and_never_auto_engages_at_peak(self) -> None:
        for at in (PEAK, OFF_PEAK):
            with self.subTest(at=at):
                state = low_power.status(self.settings, WINDOW, now=at)
                self.assertEqual(state["mode"], "manual")
                self.assertEqual(state["percentage"], 100)
                self.assertEqual(state["percentages"], [100, 50, 25])
                self.assertFalse(state["engaged"])
                self.assertEqual((state["cap"], state["normal_cap"]), (6, 6))
                self.assertIsNone(state["next_arm_utc"])
                self.assertEqual(state["endpoint"], "/api/low-power")

    def test_manual_50_and_25_set_caps_and_persist(self) -> None:
        state = low_power.set_percentage(self.settings, 50, WINDOW, now=PEAK)
        self.assertEqual((state["percentage"], state["cap"], state["engaged"]), (50, 3, True))
        saved = json.loads((self.settings.runtime_dir / "low_power.json").read_text())
        self.assertEqual(saved, {"percentage": 50})
        self.assertEqual(low_power.status(self.settings, WINDOW, now=OFF_PEAK)["cap"], 3)
        state = low_power.set_percentage(self.settings, "25%", WINDOW, now=PEAK)
        self.assertEqual((state["percentage"], state["cap"]), (25, 1))
        self.assertEqual(low_power.effective_cap(self.settings, WINDOW, now=PEAK), 1)

    def test_home_caps_are_four_two_one(self) -> None:
        settings = Settings(home=self.home, file_env={}, env={"AGENTS_MAX_PARALLEL": "4"})
        settings.ensure_dirs()
        for percentage, expected in ((100, 4), (50, 2), (25, 1)):
            with self.subTest(percentage=percentage):
                state = low_power.set_percentage(settings, percentage, WINDOW, now=PEAK)
                self.assertEqual(state["cap"], expected)
                self.assertEqual(state["engaged"], expected < 4)
                self.assertIsNone(state["next_arm_utc"])

    def test_manual_choice_never_rearms_at_a_later_peak(self) -> None:
        low_power.set_percentage(self.settings, 50, WINDOW, now=PEAK)
        later_peak = datetime(2026, 11, 26, 2, 0, tzinfo=timezone.utc)
        state = low_power.status(self.settings, WINDOW, now=later_peak)
        self.assertEqual((state["percentage"], state["cap"]), (50, 3))
        self.assertIsNone(state["next_arm_utc"])

    def test_legacy_mode_file_loads_as_100(self) -> None:
        path = self.settings.runtime_dir / "low_power.json"
        for legacy in ({"mode": "off", "off_until": "2026-11-26T01:00:00Z"},
                       {"mode": "on"}, {"mode": "auto"}):
            with self.subTest(legacy=legacy):
                path.write_text(json.dumps(legacy), encoding="utf-8")
                state = low_power.status(self.settings, WINDOW, now=PEAK)
                self.assertEqual((state["mode"], state["percentage"], state["cap"]),
                                 ("manual", 100, 6))
                self.assertFalse(state["engaged"])

    def test_irrelevant_peak_never_auto_engages_but_manual_still_applies(self) -> None:
        window = PeakWindow(days=(0, 1, 2, 3, 4), windows=((60, 240), (360, 600)),
                            tz="UTC", relevant=False)
        state = low_power.status(self.settings, window, now=PEAK)
        self.assertFalse(state["engaged"])
        self.assertEqual((state["cap"], state["normal_cap"]), (6, 6))
        state = low_power.set_percentage(self.settings, 50, window, now=PEAK)
        self.assertEqual((state["percentage"], state["cap"]), (50, 3))

    def test_auto_on_off_words_rejected_as_percentages(self) -> None:
        for value in ("auto", "on", "off", "turbo", 33):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    low_power.set_percentage(self.settings, value, WINDOW, now=PEAK)
        with self.assertRaises(ValueError):
            low_power.set_mode(self.settings, "auto", WINDOW, now=PEAK)

    def test_set_mode_accepts_percentage_alias(self) -> None:
        state = low_power.set_mode(self.settings, 50, WINDOW, now=PEAK)
        self.assertEqual((state["percentage"], state["cap"]), (50, 3))


class LowPowerConfigTests(unittest.TestCase):
    def _org(self, block) -> Org:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "system" / "config" / "org.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "agents": {"alpha": {"role": "Alpha"}}, "projects": {}, "schedules": [],
            "sendwork": {"low_power": block},
        }), encoding="utf-8")
        return Org.load(path)

    def test_valid_block_parses_enabled_and_percentage(self) -> None:
        org = self._org({"enabled": True, "percentage": 50})
        self.assertEqual(org.sendwork["low_power"],
                         {"enabled": True, "percentage": 50})
        self.assertEqual(low_power.default_percentage(org), 50)
        org = self._org({"enabled": True})
        self.assertEqual(org.sendwork["low_power"]["percentage"], 100)
        self.assertEqual(low_power.default_percentage(org), 100)

    def test_legacy_cap_is_dropped_and_bad_values_rejected(self) -> None:
        org = self._org({"enabled": True, "cap": 2})
        self.assertEqual(org.sendwork["low_power"],
                         {"enabled": True, "percentage": 100})
        for block in ({"enabled": True, "percentage": 33},
                      {"enabled": True, "percentage": 50.0},
                      {"enabled": "yes", "percentage": 50},
                      {"enabled": True, "percentage": None}):
            with self.subTest(block=block):
                with self.assertRaises(ConfigError):
                    self._org(block)


class LowPowerWebTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={"AGENTS_MAX_PARALLEL": "6"})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.mailbox = inbox.Mailbox(self.settings.mail_dir)
        path = self.settings.org_config_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "agents": {"alpha": {"role": "Alpha"}}, "projects": {}, "schedules": [],
            "sendwork": {"low_power": {"enabled": True, "percentage": 100}},
        }), encoding="utf-8")
        self.org = Org.load(path)
        self.conn.execute("INSERT INTO agents (name, role, state, updated_at) VALUES ('alpha', 'Alpha', 'idle', ?)", (db.iso(),))
        self._servers = []
        self._opener = build_opener(ProxyHandler({}))

    def tearDown(self) -> None:
        for httpd in self._servers:
            httpd.shutdown()
            httpd.server_close()
        self.conn.close()
        self._tmp.cleanup()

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

    def enqueue(self, subject: str) -> str:
        return inbox.enqueue(self.conn, Envelope.from_dict({
            "to": "alpha", "from": "human", "type": "task", "subject": subject, "body": "b",
        }), self.mailbox, list(self.org.agents))

    def test_post_low_power_round_trip(self) -> None:
        base = self.serve()
        status, body = self.post(base + "/api/low-power", {"percentage": 50})
        self.assertEqual(status, 200)
        self.assertEqual((body["mode"], body["percentage"], body["engaged"], body["cap"]),
                         ("manual", 50, True, 3))
        status, body = self.post(base + "/api/low-power", {"mode": "25%"})
        self.assertEqual(status, 200)
        self.assertEqual((body["percentage"], body["cap"]), (25, 1))
        status, body = self.post(base + "/api/low-power", {"percentage": 100})
        self.assertEqual((status, body["percentage"], body["engaged"], body["cap"]),
                         (200, 100, False, 6))
        for bad in ({"mode": "auto"}, {"mode": "on"}, {"mode": "off"},
                    {"percentage": 33}, {"mode": "nope"}, {}):
            with self.subTest(bad=bad):
                self.assertEqual(self.post(base + "/api/low-power", bad)[0], 400)

    def test_metrics_carries_low_power_block(self) -> None:
        base = self.serve()
        with self._opener.open(base + "/api/metrics?days=1", timeout=5) as response:
            payload = json.loads(response.read())
        block = payload["cost"]["low_power"]
        for key in ("enabled", "mode", "percentage", "percentages", "engaged",
                    "cap", "normal_cap", "next_arm_utc", "endpoint"):
            self.assertIn(key, block)
        self.assertEqual((block["mode"], block["percentage"], block["cap"]), ("manual", 100, 6))

    def test_queue_advertises_defer(self) -> None:
        message_id = self.enqueue("defer me")
        base = self.serve()
        with self._opener.open(base + "/api/queue", timeout=5) as response:
            payload = json.loads(response.read())
        self.assertTrue(payload["defer"])
        self.assertTrue(payload["capabilities"]["defer"])
        item = payload["agents"][0]["items"][0]
        self.assertEqual(item["id"], message_id)
        self.assertTrue(item["deferrable"])
        self.assertIsNone(item["deferred_until"])

    def test_queue_capacity_follows_manual_cap(self) -> None:
        base = self.serve()
        for percentage, expected_cap in ((50, 3), (25, 1), (100, 6)):
            with self.subTest(percentage=percentage):
                status, body = self.post(base + "/api/low-power",
                                         {"percentage": percentage})
                self.assertEqual((status, body["cap"]), (200, expected_cap))
                with self._opener.open(base + "/api/queue", timeout=5) as response:
                    payload = json.loads(response.read())
                self.assertEqual(payload["capacity"], expected_cap)

    def test_defer_and_undefer(self) -> None:
        message_id = self.enqueue("defer me")
        base = self.serve()
        status, body = self.post(f"{base}/api/queue/{message_id}/defer", {"deferred": True})
        self.assertEqual(status, 200)
        self.assertTrue(body["deferred"])
        self.assertIsNotNone(body["deferred_until"])
        with self._opener.open(base + "/api/queue", timeout=5) as response:
            item = json.loads(response.read())["agents"][0]["items"][0]
        self.assertIsNotNone(item["deferred_until"])
        status, body = self.post(f"{base}/api/queue/{message_id}/defer", {"deferred": False})
        self.assertEqual((status, body["deferred"], body["deferred_until"]), (200, False, None))

    def test_defer_404_and_409(self) -> None:
        message_id = self.enqueue("already running")
        self.conn.execute("UPDATE messages SET state = 'running' WHERE id = ?", (message_id,))
        base = self.serve()
        self.assertEqual(self.post(f"{base}/api/queue/msg_missing/defer", {"deferred": True})[0], 404)
        self.assertEqual(self.post(f"{base}/api/queue/{message_id}/defer", {"deferred": True})[0], 409)
        self.assertEqual(self.post(f"{base}/api/queue/{message_id}/defer", {"deferred": "yes"})[0], 400)
