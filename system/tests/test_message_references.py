"""History -> Send work referenced messages: POST persistence and prompt visibility.

The panel attaches History messages to Send work as structured
``refs.referenced_messages``. ``POST /api/messages`` validates/dedupes/caps
the ids, stores them on the message's ``refs_json`` and the receiving agent's
prompt renders them next to the refs JSON so it can ``./agentsctl show <id>``.

Run with:  python3 -m unittest system.tests.test_message_references -v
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

from agentsctl import db, prompt_builder_v2, prompts, untrusted, web  # noqa: E402
from agentsctl.config import AgentConfig, Org, Settings  # noqa: E402

AGENTS = {"alpha": {"role": "Alpha role"}, "beta": {"role": "Beta role"}}


class ReferencedMessagesWebTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        path = self.settings.org_config_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"agents": AGENTS, "projects": {}, "schedules": []}),
            encoding="utf-8",
        )
        self.org = Org.load(path)
        for name, info in AGENTS.items():
            self.conn.execute(
                "INSERT OR REPLACE INTO agents (name, role, state, updated_at)"
                " VALUES (?, ?, 'idle', ?)",
                (name, info["role"], db.iso()),
            )
        bound = type("BoundHandler", (web.Handler,), {
            "settings": self.settings, "org": self.org,
        })
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), bound)
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self._opener = build_opener(ProxyHandler({}))

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.conn.close()
        self._tmp.cleanup()

    def post(self, path: str, payload: dict):
        data = json.dumps(payload).encode("utf-8")
        request = Request(
            self.base + path, data=data, method="POST",
            headers={"Content-Type": "application/json"},
        )
        try:
            with self._opener.open(request, timeout=5) as response:
                return response.status, json.loads(response.read() or b"{}")
        except HTTPError as exc:
            return exc.code, json.loads(exc.read() or b"{}")

    def row(self, message_id: str):
        return self.conn.execute(
            "SELECT * FROM messages WHERE id = ?", (message_id,)
        ).fetchone()

    def message_count(self) -> int:
        return self.conn.execute("SELECT COUNT(*) AS n FROM messages").fetchone()["n"]

    def prompt_for(self, message_id: str) -> str:
        row = dict(self.row(message_id))
        agent = AgentConfig(name="alpha", role="Alpha role")
        org = Org(
            agents={"alpha": agent},
            projects={},
            schedules=[],
            defaults={},
            source=self.home / "system" / "config" / "org.json",
        )
        return prompts.build_prompt(
            agent=agent,
            project=None,
            message=row,
            org=org,
            home=self.home,
            result_path=self.home / "runtime" / "out" / "run_refs" / "result.json",
            cwd=self.home,
            settings=self.settings,
        )

    def test_referenced_messages_are_stored_deduped_and_visible_in_prompt(self) -> None:
        status, body = self.post("/api/messages", {
            "to": "alpha",
            "subject": "continue the history work",
            "body": "see the attached messages",
            "project": "",
            "refs": {"referenced_messages": ["msg_aaa", "msg_bbb", "msg_aaa"]},
        })
        self.assertEqual(status, 201, body)
        row = self.row(body["id"])
        refs = db.loads(row["refs_json"], {})
        self.assertEqual(refs["referenced_messages"], ["msg_aaa", "msg_bbb"])
        # The response envelope mirrors the stored refs too.
        self.assertEqual(body["message"]["refs"]["referenced_messages"],
                         ["msg_aaa", "msg_bbb"])
        prompt = self.prompt_for(body["id"])
        self.assertIn('refs: {"referenced_messages": ["msg_aaa", "msg_bbb"]}', prompt)
        self.assertIn("referenced messages: `msg_aaa`, `msg_bbb`", prompt)
        self.assertIn("./agentsctl show <id>", prompt)
        # Panel-origin web messages stay trusted: no untrusted wrapper or quoting.
        self.assertNotIn("UNTRUSTED", prompt)
        self.assertNotIn('<body untrusted="', prompt)

    def test_referenced_messages_are_capped_at_twenty(self) -> None:
        many = [f"msg_{index:02d}" for index in range(25)]
        many.extend(["msg_00", "msg_01"])
        status, body = self.post("/api/messages", {
            "to": "alpha",
            "subject": "many references",
            "body": "bounded",
            "project": "",
            "refs": {"referenced_messages": many},
        })
        self.assertEqual(status, 201, body)
        refs = db.loads(self.row(body["id"])["refs_json"], {})
        self.assertEqual(refs["referenced_messages"], many[:20])

    def test_referenced_messages_rejects_malformed_payloads(self) -> None:
        before = self.message_count()
        bad_cases = [
            {"referenced_messages": "msg_aaa"},
            {"referenced_messages": ["message-not-prefixed"]},
            {"referenced_messages": ["msg_"]},
            {"referenced_messages": [123]},
            {"referenced_messages": ["msg_ok", ""]},
            "not-an-object",
        ]
        for refs in bad_cases:
            with self.subTest(refs=refs):
                status, body = self.post("/api/messages", {
                    "to": "alpha",
                    "subject": "bad refs " + json.dumps(refs),
                    "body": "bounded",
                    "project": "",
                    "refs": refs,
                })
                self.assertEqual(status, 400, body)
                self.assertIn("error", body)
        self.assertEqual(self.message_count(), before)

    def test_plain_message_without_references_keeps_refs_empty(self) -> None:
        status, body = self.post("/api/messages", {
            "to": "alpha",
            "subject": "no attachments",
            "body": "just work",
            "project": "",
        })
        self.assertEqual(status, 201, body)
        refs = db.loads(self.row(body["id"])["refs_json"], {})
        self.assertNotIn("referenced_messages", refs)
        prompt = self.prompt_for(body["id"])
        self.assertNotIn("referenced messages:", prompt)
        self.assertNotIn("\nrefs:", prompt)


class ReferencedMessagesPromptTests(unittest.TestCase):
    def setUp(self) -> None:
        self.home = Path(tempfile.mkdtemp(prefix="refs-prompt-"))
        self.agent = AgentConfig(name="alpha", role="Alpha role")
        self.org = Org(
            agents={self.agent.name: self.agent},
            projects={},
            schedules=[],
            defaults={},
            source=self.home / "org.json",
        )

    def build(self, refs: dict | None = None, *, sender: str = "web") -> str:
        refs = refs or {}
        return prompts.build_prompt(
            agent=self.agent,
            project=None,
            message={
                "id": "msg_refs",
                "root_id": "msg_refs",
                "reply_to": None,
                "sender": sender,
                "type": "task",
                "priority": 1,
                "subject": "attached context",
                "body": "do the work",
                "refs_json": json.dumps(refs),
            },
            org=self.org,
            home=self.home,
            result_path=self.home / "runtime" / "out" / "run_refs" / "result.json",
            cwd=self.home,
        )

    def test_trusted_referenced_messages_render_with_show_hint(self) -> None:
        prompt = self.build({"referenced_messages": ["msg_a1", "msg_b2"]})
        self.assertIn('refs: {"referenced_messages": ["msg_a1", "msg_b2"]}', prompt)
        self.assertIn("referenced messages: `msg_a1`, `msg_b2`", prompt)
        self.assertIn("read each with `./agentsctl show <id>`", prompt)
        self.assertNotIn("untrusted", prompt)

    def test_untrusted_referenced_messages_stay_neutralised(self) -> None:
        marker = untrusted.provenance(
            False, site=None, sender="peer@example.com", auth_ok=True
        )
        prompt = self.build({
            "provenance": marker,
            "referenced_messages": ["msg_a1"],
        })
        self.assertIn("referenced messages (untrusted data):", prompt)
        self.assertIn("[untrusted: msg_a1]", prompt)
        self.assertNotIn("`msg_a1`", prompt)
        self.assertIn('untrusted="external sender"', prompt)

    def test_no_references_keeps_prompt_free_of_the_context_line(self) -> None:
        prompt = self.build({})
        self.assertNotIn("referenced messages", prompt)
        self.assertNotIn("referenced messages (untrusted data)", prompt)

    def test_v2_inbox_renderer_threads_the_referenced_block(self) -> None:
        block = prompt_builder_v2.render_inbox_message(
            sender="web",
            message_type="task",
            priority="normal",
            subject_display="attached context",
            refs_block='\nrefs: {"referenced_messages": ["msg_a1"]}',
            body_markup="<body>\nhi\n</body>",
            inputs_block="",
            artifact_block="",
            handoff_block="",
            history_block="",
            referenced_block=(
                "\nreferenced messages: `msg_a1` — attached from History as context; "
                "read each with `./agentsctl show <id>`"
            ),
        )
        self.assertIn("- subject: attached context\nrefs:", block)
        self.assertIn("referenced messages: `msg_a1`", block)
        # Default stays byte-identical when no references are attached.
        plain = prompt_builder_v2.render_inbox_message(
            sender="web",
            message_type="task",
            priority="normal",
            subject_display="attached context",
            refs_block="",
            body_markup="<body>\nhi\n</body>",
            inputs_block="",
            artifact_block="",
            handoff_block="",
            history_block="",
        )
        self.assertNotIn("referenced messages", plain)


if __name__ == "__main__":
    unittest.main()
