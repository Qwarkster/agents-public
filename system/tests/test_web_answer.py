"""POST /api/messages/{id}/answer and notify_email persistence.

Run with:  python3 -m unittest discover -s system/tests -v
"""

from __future__ import annotations

import json
import re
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

from agentsctl import db, inbox, runner, web  # noqa: E402
from agentsctl.config import AgentConfig, Org, Settings  # noqa: E402
from agentsctl.models import AgentResult, Envelope  # noqa: E402
from system.tests.web_peers import LanPeer  # noqa: E402

AGENTS = {"alpha": {"role": "Alpha role"}, "beta": {"role": "Beta role"}}
INDEX = Path(web.__file__).resolve().parent / "static" / "index.html"


class WebAnswerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.mailbox = inbox.Mailbox(self.settings.mail_dir)
        path = self.settings.org_config_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"agents": AGENTS, "projects": {}, "schedules": []}), encoding="utf-8"
        )
        self.org = Org.load(path)
        for name, info in AGENTS.items():
            self.conn.execute(
                "INSERT OR REPLACE INTO agents (name, role, state, updated_at) VALUES (?, ?, 'idle', ?)",
                (name, info["role"], db.iso()),
            )
        self._servers: list[ThreadingHTTPServer] = []
        self._opener = build_opener(ProxyHandler({}))
        bound = type("BoundHandler", (web.Handler,), {"settings": self.settings, "org": self.org})
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), bound)
        httpd.daemon_threads = True
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self._servers.append(httpd)
        self.base = f"http://127.0.0.1:{httpd.server_address[1]}"

    def tearDown(self) -> None:
        for httpd in self._servers:
            httpd.shutdown()
            httpd.server_close()
        self.conn.close()
        self._tmp.cleanup()

    # -- helpers ---------------------------------------------------------
    def enqueue(self, to: str = "alpha", subject: str = "wire the panel", **extra) -> str:
        payload = {
            "to": to,
            "from": "human",
            "type": "task",
            "subject": subject,
            "body": "details",
        }
        payload.update({k: v for k, v in extra.items() if k != "state"})
        message_id = inbox.enqueue(
            self.conn, Envelope.from_dict(payload), self.mailbox, list(self.org.agents)
        )
        if extra.get("state"):
            self.conn.execute(
                "UPDATE messages SET state = ? WHERE id = ?", (extra["state"], message_id)
            )
            self.conn.commit()
        return message_id

    def row(self, message_id: str):
        return self.conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()

    def get(self, path: str):
        try:
            with self._opener.open(self.base + path, timeout=5) as response:
                return response.status, response.headers, response.read()
        except HTTPError as exc:
            return exc.code, exc.headers, exc.read()

    def post(self, path: str, payload: dict):
        data = json.dumps(payload).encode("utf-8")
        request = Request(
            self.base + path, data=data, method="POST", headers={"Content-Type": "application/json"}
        )
        try:
            with self._opener.open(request, timeout=5) as response:
                return response.status, json.loads(response.read() or b"{}")
        except HTTPError as exc:
            return exc.code, json.loads(exc.read() or b"{}")

    # -- review route ----------------------------------------------------
    def test_review_acknowledges_user_review_idempotently(self) -> None:
        reviewed = self.enqueue(state="user_review", type="report")
        status, body = self.post(f"/api/messages/{reviewed}/review", {})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["state"], "done")
        self.assertEqual(self.row(reviewed)["state"], "done")
        # Pressing Done twice is a no-op success, never a second audit row.
        status, body = self.post(f"/api/messages/{reviewed}/review", {})
        self.assertEqual(status, 200, body)
        audit = self.conn.execute(
            "SELECT COUNT(*) AS n FROM audit WHERE action = 'message.reviewed' AND target = ?",
            (reviewed,),
        ).fetchone()
        self.assertEqual(audit["n"], 1)
        # Only user_review is acknowledgeable; queued work is not.
        queued = self.enqueue()
        status, _ = self.post(f"/api/messages/{queued}/review", {})
        self.assertEqual(status, 409)

    def test_review_acknowledgement_keeps_original_completion_time_and_history_order(self) -> None:
        first = self.enqueue(state="user_review", type="report", subject="first report")
        untouched = self.enqueue(state="done", type="task", subject="untouched work")
        second = self.enqueue(state="user_review", type="report", subject="second report")
        stamps = {
            first: "2026-12-24T10:00:00Z",
            untouched: "2026-12-24T10:30:00Z",
            second: "2026-12-24T11:00:00Z",
        }
        for ident, stamp in stamps.items():
            self.conn.execute(
                "UPDATE messages SET completed_at = ? WHERE id = ?", (stamp, ident)
            )
        self.conn.commit()
        # A single acknowledgement keeps the report's original finish time.
        status, body = self.post(f"/api/messages/{first}/review", {})
        self.assertEqual(status, 200, body)
        self.assertEqual(self.row(first)["completed_at"], stamps[first])
        # Clearing the remaining review rows (the panel's Clear reviews loop)
        # leaves every row on its own timeline and never moves untouched work.
        status, body = self.post(f"/api/messages/{second}/review", {})
        self.assertEqual(status, 200, body)
        self.assertEqual(self.row(second)["completed_at"], stamps[second])
        self.assertEqual(self.row(untouched)["completed_at"], stamps[untouched])
        status, _, raw = self.get("/api/messages?state=done&order=history")
        self.assertEqual(status, 200)
        history = json.loads(raw)
        self.assertEqual(
            [item["id"] for item in history["messages"]],
            [second, untouched, first],
        )
        self.assertEqual(
            [item["completed_at"] for item in history["messages"]],
            [stamps[second], stamps[untouched], stamps[first]],
        )

    # -- answer route ----------------------------------------------------
    def test_answer_requeues_thread_for_same_agent(self) -> None:
        original = self.enqueue(state="needs_input", session_id="sess-1", notify_email="all")
        status, body = self.post(f"/api/messages/{original}/answer", {"body": "use option B"})
        self.assertEqual(status, 201, body)
        self.assertEqual(body["id"], original)
        self.assertEqual(body["state"], "done")

        answer = self.row(body["answer_id"])
        self.assertEqual(answer["root_id"], self.row(original)["root_id"])
        self.assertEqual(answer["reply_to"], original)
        self.assertEqual(answer["sender"], "human")
        self.assertEqual(answer["recipient"], "alpha")
        self.assertEqual(answer["type"], "answer")
        self.assertEqual(answer["session_id"], "sess-1")
        self.assertEqual(answer["state"], "queued")
        self.assertEqual(answer["notify_email"], "all")

        # The answered message stops being offered as needs_input.
        self.assertEqual(self.row(original)["state"], "done")
        audit = self.conn.execute(
            "SELECT COUNT(*) AS n FROM audit WHERE action = 'message.answered' AND target = ?",
            (original,),
        ).fetchone()
        self.assertEqual(audit["n"], 1)

    def test_answer_targets_explicit_agent(self) -> None:
        original = self.enqueue(state="needs_input")
        status, body = self.post(
            f"/api/messages/{original}/answer", {"body": "ask beta", "to": "beta"}
        )
        self.assertEqual(status, 201, body)
        self.assertEqual(self.row(body["answer_id"])["recipient"], "beta")
        status, _ = self.post(f"/api/messages/{original}/answer", {"body": "x", "to": "nobody"})
        self.assertEqual(status, 409)  # consumed by the first answer

    def test_answer_rejects_unknown_agent(self) -> None:
        original = self.enqueue(state="needs_input")
        status, body = self.post(
            f"/api/messages/{original}/answer", {"body": "x", "to": "nobody"}
        )
        self.assertEqual(status, 400, body)
        self.assertIn("unknown recipient", body["error"])
        self.assertEqual(self.row(original)["state"], "needs_input")

    def test_answer_unknown_message_is_404(self) -> None:
        status, body = self.post("/api/messages/msg_missing/answer", {"body": "x"})
        self.assertEqual(status, 404, body)

    def test_answer_requires_body(self) -> None:
        original = self.enqueue(state="needs_input")
        status, body = self.post(f"/api/messages/{original}/answer", {"body": "   "})
        self.assertEqual(status, 400, body)

    def test_answer_only_for_waiting_states(self) -> None:
        queued = self.enqueue()
        status, body = self.post(f"/api/messages/{queued}/answer", {"body": "x"})
        self.assertEqual(status, 409, body)
        for state in ("dead", "failed"):
            message_id = self.enqueue(state=state)
            status, body = self.post(f"/api/messages/{message_id}/answer", {"body": "retry it"})
            self.assertEqual(status, 201, body)

    def test_answer_is_idempotent_safe(self) -> None:
        original = self.enqueue(state="needs_input")
        status, body = self.post(f"/api/messages/{original}/answer", {"body": "done?"})
        self.assertEqual(status, 201, body)
        status, body = self.post(f"/api/messages/{original}/answer", {"body": "done?"})
        self.assertEqual(status, 409, body)
        count = self.conn.execute(
            "SELECT COUNT(*) AS n FROM messages WHERE reply_to = ?", (original,)
        ).fetchone()
        self.assertEqual(count["n"], 1)

    def test_panel_answer_posts_the_key_the_handler_reads(self) -> None:
        """The panel's JS literal and ``_answer`` must agree on the payload key."""
        html = INDEX.read_text(encoding="utf-8")
        match = re.search(
            r'post\("/api/messages/" \+ m\.id \+ "/(answer)",\s*\{\s*(\w+):', html
        )
        self.assertIsNotNone(match, "panel answer POST not found in index.html")
        key = match.group(2)

        waiting = self.enqueue(state="needs_input")
        status, body = self.post(f"/api/messages/{waiting}/{match.group(1)}", {key: "use B"})
        self.assertEqual(status, 201, body)
        self.assertEqual(body["id"], waiting)
        self.assertEqual(body["state"], "done")
        self.assertIn("answer_id", body)
        # Only the genuine panel entry point may stamp the operator marker; the
        # settle-parent hook accepts nothing weaker than this for a human gate.
        from agentsctl import untrusted

        answer = self.row(body["answer_id"])
        self.assertTrue(untrusted.is_operator(db.loads(answer["refs_json"], {})))

        other = self.enqueue(state="needs_input")
        status, body = self.post(f"/api/messages/{other}/answer", {"text": "use B"})
        self.assertEqual(status, 400, body)
        self.assertEqual(self.row(other)["state"], "needs_input")

    # -- notify_email ----------------------------------------------------
    def test_create_message_persists_notify_email(self) -> None:
        status, body = self.post(
            "/api/messages",
            {"to": "alpha", "subject": "please watch", "body": "x", "notify_email": "all"},
        )
        self.assertEqual(status, 201, body)
        self.assertEqual(self.row(body["id"])["notify_email"], "all")

        status, body = self.post("/api/messages", {"to": "alpha", "subject": "default"})
        self.assertEqual(status, 201, body)
        self.assertEqual(self.row(body["id"])["notify_email"], "inherited")

        status, body = self.post(
            "/api/messages", {"to": "alpha", "subject": "bad", "notify_email": "loud"}
        )
        self.assertEqual(status, 400, body)

    def test_create_message_rejects_body_duplicate_with_prior_id(self) -> None:
        body = ("Rework the duplicate preflight check so a subject variant is "
                "caught before a second run starts")
        status, first = self.post(
            "/api/messages", {"to": "alpha", "subject": "agents ui", "body": body}
        )
        self.assertEqual(status, 201, first)

        status, second = self.post(
            "/api/messages", {"to": "alpha", "subject": "agents ui workspace icons", "body": body}
        )
        self.assertEqual(status, 409, second)
        self.assertEqual(second["reason"], "duplicate_body")
        self.assertEqual(second["id"], first["id"])
        rows = self.conn.execute(
            "SELECT COUNT(*) FROM messages WHERE recipient = 'alpha'"
        ).fetchone()[0]
        self.assertEqual(rows, 1)

        status, forced = self.post(
            "/api/messages",
            {"to": "alpha", "subject": "agents ui workspace icons", "body": body, "force": True},
        )
        self.assertEqual(status, 201, forced)

    def test_answer_inherits_notify_email_from_parent(self) -> None:
        original = self.enqueue(state="needs_input", notify_email="all")
        status, body = self.post(f"/api/messages/{original}/answer", {"body": "go"})
        self.assertEqual(status, 201, body)
        self.assertEqual(self.row(body["answer_id"])["notify_email"], "all")

    def test_is_external_sender_honours_notify_all(self) -> None:
        self.assertFalse(runner.is_external_sender(self.org, {"sender": "web"}))
        self.assertTrue(
            runner.is_external_sender(self.org, {"sender": "web", "notify_email": "all"})
        )
        self.assertTrue(
            runner.is_external_sender(self.org, {"sender": "web", "notify_email": "inherited"})
            is False
        )
        self.assertTrue(runner.is_external_sender(self.org, {"sender": "user@example.com"}))
        self.assertFalse(
            runner.is_external_sender(self.org, {"sender": "alpha", "notify_email": "all"})
        )

    def test_runs_result_exposes_recommendation_and_omits_absent_field(self) -> None:
        for suffix, recommendation in (
            ("with", "Approve as proposed."),
            ("without", None),
        ):
            with self.subTest(suffix=suffix):
                message_id = self.enqueue(subject=f"decide {suffix}")
                run_id = f"run_reco_{suffix}"
                self.conn.execute(
                    "INSERT INTO runs(id, message_id, agent, status, started_at) "
                    "VALUES (?, ?, 'alpha', 'running', ?)",
                    (run_id, message_id, db.iso()),
                )
                self.conn.commit()
                result = AgentResult(
                    status="needs_input",
                    summary="One decision is needed.",
                    questions=["Approve the plan?"],
                    recommendation=recommendation,
                )
                runner._finish_run(
                    self.conn,
                    self.settings,
                    run_id,
                    "completed",
                    0,
                    None,
                    {},
                    None,
                    AgentConfig(name="alpha", role="Alpha role"),
                    result,
                )
                self.conn.commit()
                status, _, raw = self.get(f"/api/messages/{message_id}")
                self.assertEqual(status, 200, raw)
                stored = json.loads(raw)["runs"][0]["result"]
                self.assertEqual(stored["questions"], ["Approve the plan?"])
                if recommendation is None:
                    self.assertNotIn("recommendation", stored)
                else:
                    self.assertEqual(stored["recommendation"], recommendation)

    # -- /static/index.html ----------------------------------------------
    def test_static_index_serves_checkout_bytes(self) -> None:
        raw = INDEX.read_bytes()
        status, headers, body = self.get("/static/index.html")
        self.assertEqual(status, 200)
        self.assertEqual(int(headers["Content-Length"]), len(raw))
        self.assertEqual(body, raw)
        self.assertNotIn(b'name="agents-build"', body)

    def test_static_index_requires_token(self) -> None:
        token = "s3cret-token"
        settings = Settings(home=self.home, file_env={}, env={"AGENTS_WEB_TOKEN": token})
        bound = type("TokenHandler", (LanPeer, web.Handler), {"settings": settings, "org": self.org})
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), bound)
        httpd.daemon_threads = True
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self._servers.append(httpd)
        base = f"http://127.0.0.1:{httpd.server_address[1]}"
        with self.assertRaises(HTTPError) as caught:
            self._opener.open(base + "/static/index.html", timeout=5)
        self.assertEqual(caught.exception.code, 401)
        request = Request(base + "/static/index.html", headers={"X-Agents-Token": token})
        with self._opener.open(request, timeout=5) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(response.read(), INDEX.read_bytes())

    def test_static_index_serves_crlf_bytes_unmodified(self) -> None:
        """A CRLF checkout must be served verbatim: read_text() would collapse CRLF to LF."""
        crlf_dir = Path(self._tmp.name) / "crlf-static"
        crlf_dir.mkdir()
        crlf = INDEX.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
        (crlf_dir / "index.html").write_bytes(crlf)
        with mock.patch.object(web, "STATIC_DIR", crlf_dir):
            status, headers, body = self.get("/static/index.html")
        self.assertEqual(status, 200)
        self.assertEqual(int(headers["Content-Length"]), len(crlf))
        self.assertEqual(body, (crlf_dir / "index.html").read_bytes())
        self.assertIn(b"\r\n", body)

    def test_static_index_falls_back_to_embedded_copy(self) -> None:
        missing = Path(self._tmp.name) / "no-static"
        with mock.patch.object(web, "STATIC_DIR", missing):
            status, headers, body = self.get("/static/index.html")
        self.assertEqual(status, 200)
        self.assertEqual(int(headers["Content-Length"]), len(body))
        self.assertEqual(body, web.INDEX_HTML.encode("utf-8"))


if __name__ == "__main__":
    unittest.main()
