"""Read-only GET /api/outbox contract tests.

Delivery-only rows (kind ``ack``) live in the outbox table, not in messages,
so the panel needs this route to list them. The route must never accept writes.

Run with:  python3 -m unittest system.tests.test_web_outbox -v
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import db, web  # noqa: E402
from agentsctl.config import Settings  # noqa: E402
from system.tests.web_peers import LanPeer  # noqa: E402

KEYS = {"id", "kind", "agent", "subject", "status", "created_at", "agent_message_id"}


class WebOutboxTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.settings = Settings(home=Path(self._tmp.name), file_env={}, env={})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self._servers: list[ThreadingHTTPServer] = []
        self._opener = build_opener(ProxyHandler({}))

    def tearDown(self) -> None:
        for httpd in self._servers:
            httpd.shutdown()
            httpd.server_close()
        self.conn.close()
        self._tmp.cleanup()

    def add(self, item_id: str, *, kind: str, status: str, created_at: str, subject: str = "") -> None:
        self.conn.execute(
            "INSERT INTO outbox("
            "id, kind, agent, sender, recipients, subject, body, message_id, status,"
            " attempts, created_at, agent_message_id"
            ") VALUES (?, ?, 'alpha', 'a@agents.local', 'human@example.com', ?, 'body', ?, ?,"
            " 0, ?, 'msg_1')",
            (item_id, kind, subject or item_id, f"<{item_id}@agents.local>", status, created_at),
        )
        self.conn.commit()

    def serve(self, token: str | None = None, *, lan: bool = False) -> str:
        env = {"AGENTS_WEB_TOKEN": token} if token else {}
        settings = Settings(home=self.settings.home, file_env={}, env=env)
        bases = (LanPeer, web.Handler) if lan else (web.Handler,)
        bound = type("BoundHandler", bases, {"settings": settings, "org": None})
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), bound)
        httpd.daemon_threads = True
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self._servers.append(httpd)
        return f"http://127.0.0.1:{httpd.server_address[1]}"

    def get(self, url: str, token: str | None = None) -> dict:
        headers = {"X-Agents-Token": token} if token else {}
        return json.load(self._opener.open(Request(url, headers=headers), timeout=5))

    def test_newest_first_with_ack_rows(self) -> None:
        self.add("out_1", kind="ack", status="sent", created_at="2026-11-22T10:00:00Z")
        self.add("out_2", kind="reply", status="queued", created_at="2026-11-22T11:00:00Z")
        base = self.serve()
        payload = self.get(f"{base}/api/outbox")
        self.assertEqual([item["id"] for item in payload["items"]], ["out_2", "out_1"])
        self.assertEqual(set(payload["items"][0]), KEYS)
        self.assertEqual(payload["items"][1]["kind"], "ack")
        self.assertEqual(payload["items"][1]["agent_message_id"], "msg_1")

    def test_status_filter_and_limit(self) -> None:
        self.add("out_1", kind="ack", status="sent", created_at="2026-11-22T10:00:00Z")
        self.add("out_2", kind="ack", status="sent", created_at="2026-11-22T11:00:00Z")
        self.add("out_3", kind="reply", status="failed", created_at="2026-11-22T12:00:00Z")
        base = self.serve()
        sent = self.get(f"{base}/api/outbox?status=sent")
        self.assertEqual([item["id"] for item in sent["items"]], ["out_2", "out_1"])
        limited = self.get(f"{base}/api/outbox?limit=1")
        self.assertEqual([item["id"] for item in limited["items"]], ["out_3"])
        mixed = self.get(f"{base}/api/outbox?status=sent,failed")
        self.assertEqual(len(mixed["items"]), 3)

    def test_empty_table_returns_empty_items(self) -> None:
        payload = self.get(f"{self.serve()}/api/outbox")
        self.assertEqual(payload, {"items": []})

    def test_token_auth_still_guards_outbox(self) -> None:
        base = self.serve(token="s3cret", lan=True)
        with self.assertRaises(HTTPError) as denied:
            self.get(f"{base}/api/outbox")
        self.assertEqual(denied.exception.code, 401)
        self.add("out_1", kind="ack", status="sent", created_at="2026-11-22T10:00:00Z")
        payload = self.get(f"{base}/api/outbox", token="s3cret")
        self.assertEqual([item["id"] for item in payload["items"]], ["out_1"])

    def test_route_is_read_only(self) -> None:
        self.serve_url = self.serve()
        request = Request(f"{self.serve_url}/api/outbox", data=b"{}", method="POST")
        with self.assertRaises(HTTPError) as ctx:
            self._opener.open(request, timeout=5)
        self.assertEqual(ctx.exception.code, 404)


if __name__ == "__main__":
    unittest.main()
