"""F19: external callers poll results and cancel over the loopback service path.

Run with: python3 -m unittest system.tests.test_web_service_poll -v
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import db, ingress, web  # noqa: E402
from agentsctl.config import AgentConfig, Org, Settings  # noqa: E402
from agentsctl.inbox import Mailbox  # noqa: E402
from system.tests.web_peers import LanPeer  # noqa: E402


class ServicePollTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(
            home=self.home,
            file_env={},
            env={
                "TEST_CALLER_SECRET": "s3cret",
                "TEST_OTHER_SECRET": "other",
                "AGENTS_WEB_TOKEN": "panel-token",
            },
        )
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.mailbox = Mailbox(self.settings.mail_dir)
        self.org = Org(
            agents={"upstream_search": AgentConfig(name="upstream_search")},
            projects={},
            schedules=[],
            defaults={},
            source=self.home / "org.json",
            external_callers={
                "upstream-app": {
                    "agents": ["upstream_search"],
                    "projects": [],
                    "max_priority": "normal",
                    "mode": "pull",
                    "secret_env": "TEST_CALLER_SECRET",
                    "callback_secret_env": "",
                    "max_deadline_seconds": 900,
                    "enabled": True,
                },
                "other-service": {
                    "agents": ["upstream_search"],
                    "projects": [],
                    "max_priority": "normal",
                    "mode": "pull",
                    "secret_env": "TEST_OTHER_SECRET",
                    "callback_secret_env": "",
                    "max_deadline_seconds": 900,
                    "enabled": True,
                },
            },
        )
        bound = type("BoundHandler", (LanPeer, web.Handler), {"settings": self.settings, "org": self.org})
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), bound)
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.conn.close()
        self._tmp.cleanup()

    def submit(self, caller: str = "upstream-app", secret: str = "s3cret", task: str = "task-1") -> str:
        body, status = ingress.submit(
            self.conn,
            self.settings,
            self.org,
            {
                "envelope_version": "0",
                "caller": caller,
                "caller_task_id": task,
                "agent": "upstream_search",
                "task_class": "task",
                "subject": "look this up",
                "body": "please look it up",
                "priority": "normal",
            },
            self.mailbox,
            presented_secret=secret,
            remote="127.0.0.1",
        )
        self.assertEqual(status, 202)
        return body["task_id"]

    def get(self, path: str, caller: str | None = None, secret: str | None = None):
        headers = {}
        if caller is not None:
            headers["X-Agents-Caller"] = caller
        if secret is not None:
            headers["X-Agents-Caller-Secret"] = secret
        opener = build_opener(ProxyHandler({}))
        try:
            with opener.open(Request(self.base + path, headers=headers), timeout=5) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_poll_requires_caller_secret(self) -> None:
        task = self.submit()
        status, _ = self.get(f"/api/messages/{task}")
        self.assertEqual(status, 401)

    def test_poll_rejects_wrong_secret(self) -> None:
        task = self.submit()
        status, _ = self.get(f"/api/messages/{task}", "upstream-app", "wrong")
        self.assertEqual(status, 401)

    def test_poll_returns_queued_message_for_owner(self) -> None:
        task = self.submit()
        status, body = self.get(f"/api/messages/{task}", "upstream-app", "s3cret")
        self.assertEqual(status, 200)
        self.assertEqual(body["message"]["id"], task)
        self.assertEqual(body["message"]["state"], "queued")

    def test_poll_returns_terminal_result_json(self) -> None:
        task = self.submit()
        result = {"status": "done", "summary": "found it", "artifacts": [], "questions": []}
        self.conn.execute(
            "INSERT INTO runs (id, message_id, agent, status, started_at, result_json, tokens_json)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("run-1", task, "upstream_search", "done", "2026-11-23T00:00:00Z", json.dumps(result), "{}"),
        )
        self.conn.commit()
        status, body = self.get(f"/api/messages/{task}", "upstream-app", "s3cret")
        self.assertEqual(status, 200)
        self.assertEqual(body["runs"][0]["result"], result)

    def test_poll_hides_another_callers_task(self) -> None:
        task = self.submit()
        status, _ = self.get(f"/api/messages/{task}", "other-service", "other")
        self.assertEqual(status, 404)

    def test_list_is_scoped_to_the_caller(self) -> None:
        mine = self.submit(task="mine")
        theirs = self.submit(caller="other-service", secret="other", task="theirs")
        status, body = self.get("/api/messages?limit=50", "upstream-app", "s3cret")
        self.assertEqual(status, 200)
        ids = [item["id"] for item in body["messages"]]
        self.assertEqual(ids, [mine])
        self.assertNotIn(theirs, ids)

    def test_caller_credentials_do_not_open_panel_routes(self) -> None:
        status, _ = self.get("/api/health", "upstream-app", "s3cret")
        self.assertEqual(status, 401)

    def post(self, caller=None, secret=None, task: str = "post-1", body_text: str = "please look it up"):
        headers = {"Content-Type": "application/json"}
        if caller is not None:
            headers["X-Agents-Caller"] = caller
        if secret is not None:
            headers["X-Agents-Caller-Secret"] = secret
        payload = {
            "envelope_version": "0",
            "caller_task_id": task,
            "agent": "upstream_search",
            "task_class": "task",
            "subject": "look this up",
            "body": body_text,
        }
        opener = build_opener(ProxyHandler({}))
        request = Request(
            self.base + "/api/messages",
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with opener.open(request, timeout=5) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_submit_accepts_caller_credentials_without_panel_token(self) -> None:
        status, body = self.post("upstream-app", "s3cret")
        self.assertEqual(status, 202)
        self.assertEqual(body["state"], "queued")
        self.assertEqual(body["caller"], "upstream-app")

    def test_submit_requires_caller_secret(self) -> None:
        self.assertEqual(self.post("upstream-app", "wrong")[0], 401)
        self.assertEqual(self.post()[0], 401)

    def test_submit_replays_same_task_with_200(self) -> None:
        first = self.post("upstream-app", "s3cret")
        self.assertEqual(first[0], 202)
        replay = self.post("upstream-app", "s3cret")
        self.assertEqual(replay[0], 200)
        self.assertEqual(replay[1]["task_id"], first[1]["task_id"])

    def test_submit_conflicting_body_is_409(self) -> None:
        self.assertEqual(self.post("upstream-app", "s3cret")[0], 202)
        status, body = self.post("upstream-app", "s3cret", body_text="a different question")
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "idempotency_conflict")

    def test_cancel_reaches_cancelled_for_owner(self) -> None:
        task = self.submit()
        self.conn.execute(
            "INSERT INTO runs (id, message_id, agent, status, started_at, pid)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            ("run-3", task, "upstream_search", "running", "2026-11-23T00:00:00Z", 4242),
        )
        self.conn.commit()
        opener = build_opener(ProxyHandler({}))
        req = Request(
            self.base + "/api/runs/run-3/cancel",
            data=b"{}",
            method="POST",
            headers={
                "X-Agents-Caller": "upstream-app",
                "X-Agents-Caller-Secret": "s3cret",
                "Content-Type": "application/json",
            },
        )
        with mock.patch.object(web.runner, "terminate_process", return_value=None):
            with opener.open(req, timeout=5) as response:
                self.assertEqual(response.status, 200)
        row = self.conn.execute("SELECT state FROM messages WHERE id = ?", (task,)).fetchone()
        self.assertEqual(row["state"], "cancelled")

    def test_cancel_is_scoped_to_the_caller(self) -> None:
        task = self.submit()
        self.conn.execute(
            "INSERT INTO runs (id, message_id, agent, status, started_at, pid)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            ("run-2", task, "upstream_search", "running", "2026-11-23T00:00:00Z", 0),
        )
        self.conn.commit()
        opener = build_opener(ProxyHandler({}))
        req = Request(
            self.base + "/api/runs/run-2/cancel",
            data=b"{}",
            method="POST",
            headers={
                "X-Agents-Caller": "other-service",
                "X-Agents-Caller-Secret": "other",
                "Content-Type": "application/json",
            },
        )
        with self.assertRaises(HTTPError) as caught:
            opener.open(req, timeout=5)
        self.assertEqual(caught.exception.code, 404)


if __name__ == "__main__":
    unittest.main()
