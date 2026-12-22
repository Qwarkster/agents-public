"""GET /api/messages: search, date/agent filters, paging and the filtered total.

The history panel reads completed work through this route, so these tests pin
the additive contract: ``q``/``from``/``to``/``offset``/``order=history``/
``facets=1`` and the ``total`` count, while the original ``agent``/``state``/
``category``/``limit`` params and the caller ownership filter stay unchanged.

Run with:  python3 -m unittest system.tests.test_web_messages -v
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
from urllib.parse import urlencode
from urllib.request import ProxyHandler, Request, build_opener

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import db, ingress, web  # noqa: E402
from agentsctl.config import AgentConfig, Org, ProjectConfig, Settings  # noqa: E402
from agentsctl.inbox import Mailbox  # noqa: E402
from system.tests.web_peers import LanPeer  # noqa: E402


class WebMessagesTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(
            home=self.home,
            file_env={},
            env={
                "TEST_CALLER_SECRET": "s3cret",
                "TEST_OTHER_SECRET": "other",
                # The peer mixin presents a LAN address, so the panel needs its
                # token; caller reads present only caller credentials.
                "AGENTS_WEB_TOKEN": "panel-token",
            },
        )
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.org = Org(
            agents={"alpha": AgentConfig(name="alpha"), "beta": AgentConfig(name="beta")},
            projects={},
            schedules=[],
            defaults={},
            source=self.home / "org.json",
            external_callers={
                "upstream-app": {
                    "agents": ["alpha"],
                    "projects": [],
                    "max_priority": "normal",
                    "mode": "pull",
                    "secret_env": "TEST_CALLER_SECRET",
                    "callback_secret_env": "",
                    "max_deadline_seconds": 900,
                    "enabled": True,
                },
                "other-service": {
                    "agents": ["alpha"],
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
        self._opener = build_opener(ProxyHandler({}))

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.conn.close()
        self._tmp.cleanup()

    # -- helpers ---------------------------------------------------------
    def add(self, ident: str, **overrides) -> str:
        row = {
            "subject": "subject " + ident,
            "body": "body " + ident,
            "recipient": "alpha",
            "sender": "human",
            "state": "done",
            "created_at": "2026-01-01T00:00:00Z",
            "updated_at": None,
            "completed_at": None,
            "refs": {},
            "category": None,
            "project": None,
        }
        row.update(overrides)
        self.conn.execute(
            "INSERT INTO messages (id, root_id, sender, recipient, type, state, subject, body,"
            " refs_json, created_at, updated_at, completed_at, category, project)"
            " VALUES (?, ?, ?, ?, 'task', ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                ident,
                ident,
                row["sender"],
                row["recipient"],
                row["state"],
                row["subject"],
                row["body"],
                json.dumps(row["refs"]),
                row["created_at"],
                row["updated_at"] or row["created_at"],
                row["completed_at"],
                row["category"],
                row["project"],
            ),
        )
        return ident

    def get(self, path: str, caller: str | None = None, secret: str | None = None,
            token: str | None = "panel-token"):
        headers = {"X-Agents-Token": token} if token else {}
        if caller is not None:
            headers["X-Agents-Caller"] = caller
        if secret is not None:
            headers["X-Agents-Caller-Secret"] = secret
        try:
            with self._opener.open(Request(self.base + path, headers=headers), timeout=5) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def list_messages(self, **params):
        query = urlencode(params)
        status, body = self.get("/api/messages?" + query)
        self.assertEqual(status, 200, body)
        return body

    def ids(self, body) -> list[str]:
        return [item["id"] for item in body["messages"]]

    # -- search ----------------------------------------------------------
    def test_search_covers_subject_body_id_and_refs(self) -> None:
        self.add("msg_aaa", subject="Retry the flaky uplink check", state="done",
                 completed_at="2026-01-02T00:00:00Z")
        self.add("msg_bbb", subject="Deploy notes", body="mentions the flaky uplink too",
                 state="done", completed_at="2026-01-01T00:00:00Z")
        self.add("msg_ccc", subject="Open the follow-up PR", state="done",
                 refs={"pr": 1234}, completed_at="2026-01-03T00:00:00Z")
        self.add("msg_ddd", subject="Unrelated", state="done",
                 completed_at="2026-01-04T00:00:00Z")
        self.conn.commit()
        found = self.list_messages(q="FLAKY", state="done", limit=50)
        self.assertEqual(sorted(self.ids(found)), ["msg_aaa", "msg_bbb"])
        # Case-insensitive substring, and an id search reaches the row.
        self.assertEqual(self.ids(self.list_messages(q="msg_cc", state="done")), ["msg_ccc"])
        # Refs: "PR #1234", "#1234" and a bare "1234" all resolve.
        for needle in ("PR #1234", "#1234", "1234"):
            body = self.list_messages(q=needle, state="done")
            self.assertIn("msg_ccc", self.ids(body), needle)
            self.assertNotIn("msg_ddd", self.ids(body), needle)
        self.assertEqual(found["total"], 2)

    def test_search_matches_recipient_and_sender(self) -> None:
        self.add("one", recipient="alpha", state="done", completed_at="2026-01-01T00:00:00Z")
        self.add("two", recipient="beta", state="done", completed_at="2026-01-01T00:00:00Z")
        body = self.list_messages(q="beta", state="done")
        self.assertEqual(self.ids(body), ["two"])
        # A LIKE wildcard in the term is literal, never a pattern.
        self.assertEqual(self.list_messages(q="%", state="done")["total"], 0)

    # -- date/agent filters ----------------------------------------------
    def test_date_range_filters_on_completion_time(self) -> None:
        self.add("old", state="done", created_at="2025-11-01T00:00:00Z",
                 completed_at="2025-11-02T00:00:00Z")
        self.add("mid", state="done", created_at="2026-01-01T00:00:00Z",
                 completed_at="2026-01-02T00:00:00Z")
        self.add("new", state="done", created_at="2026-02-01T00:00:00Z",
                 completed_at="2026-02-02T00:00:00Z")
        self.add("legacy", state="done", created_at="2025-12-01T00:00:00Z",
                 updated_at="2025-12-03T00:00:00Z")
        self.conn.commit()
        body = self.list_messages(state="done", order="history",
                                  **{"from": "2026-01-01T00:00:00Z", "to": "2026-01-31T23:59:59Z"})
        self.assertEqual(self.ids(body), ["mid"])
        self.assertEqual(body["total"], 1)
        recent = self.list_messages(state="done", order="history", **{"from": "2025-12-01T00:00:00Z"})
        self.assertEqual(sorted(self.ids(recent)), ["legacy", "mid", "new"])
        # No bounds means all history.
        self.assertEqual(self.list_messages(state="done")["total"], 4)

    def test_agent_filter_composes_with_state_and_search(self) -> None:
        self.add("a1", recipient="alpha", subject="ping", state="done",
                 completed_at="2026-01-01T00:00:00Z")
        self.add("b1", recipient="beta", subject="ping", state="done",
                 completed_at="2026-01-01T00:00:00Z")
        self.add("b2", recipient="beta", subject="ping", state="queued")
        body = self.list_messages(agent="beta", state="done", q="ping")
        self.assertEqual(self.ids(body), ["b1"])
        self.assertEqual(body["total"], 1)

    def test_facets_list_every_recipient_in_scope(self) -> None:
        self.add("a1", recipient="alpha", state="done", completed_at="2026-01-01T00:00:00Z")
        self.add("b1", recipient="beta", state="done", completed_at="2026-01-01T00:00:00Z")
        self.add("b2", recipient="beta", state="queued")
        body = self.list_messages(state="done", agent="alpha", facets="1")
        self.assertEqual(body["agents"], ["alpha", "beta"])

    # -- project filter and facet ----------------------------------------
    def test_project_filter_is_sql_and_reflected_in_total(self) -> None:
        self.add("a1", project="agents", state="done", completed_at="2026-01-01T00:00:00Z")
        self.add("a2", project="agents", state="queued")
        self.add("f1", project="frontend", state="done", completed_at="2026-01-01T00:00:00Z")
        self.add("u1", state="done", completed_at="2026-01-01T00:00:00Z")
        self.add("j1", project="-", state="done", completed_at="2026-01-01T00:00:00Z")
        self.conn.commit()
        body = self.list_messages(state="done", project="agents")
        self.assertEqual(self.ids(body), ["a1"])
        self.assertEqual(body["total"], 1)
        # A comma list is a union; surrounding whitespace and empty items are ignored.
        both = self.list_messages(state="done", project="agents, frontend, ")
        self.assertEqual(sorted(self.ids(both)), ["a1", "f1"])
        self.assertEqual(both["total"], 2)
        # Untagged rows never match a project, and no param means all rows.
        self.assertEqual(self.list_messages(state="done", project="unknown")["total"], 0)
        self.assertEqual(self.list_messages(state="done")["total"], 4)

    def test_project_facet_carries_counts_for_scope(self) -> None:
        self.add("a1", project="agents", state="done", completed_at="2026-01-01T00:00:00Z")
        self.add("a2", project="agents", state="done", completed_at="2026-01-02T00:00:00Z")
        self.add("a3", project="agents", state="done", completed_at="2026-01-03T00:00:00Z")
        self.add("f1", project="frontend", state="done", completed_at="2026-01-01T00:00:00Z")
        self.add("o1", project="other", state="done", completed_at="2026-01-01T00:00:00Z")
        self.add("o2", project="other", state="done", completed_at="2026-01-02T00:00:00Z")
        self.add("q1", project="agents", state="queued")
        self.add("u1", state="done", completed_at="2026-01-01T00:00:00Z")
        self.add("j1", project=" ", state="done", completed_at="2026-01-01T00:00:00Z")
        self.add("j2", project="-", state="done", completed_at="2026-01-01T00:00:00Z")
        self.conn.commit()
        expected = [
            {"project": "agents", "count": 3},
            {"project": "other", "count": 2},
            {"project": "frontend", "count": 1},
        ]
        body = self.list_messages(state="done", facets="1", by="project")
        self.assertEqual(body["projects"], expected)
        # The existing facets=1 still returns every recipient.
        self.assertEqual(body["agents"], ["alpha"])
        # The project facet is not narrowed by the agent or project filter.
        narrowed = self.list_messages(state="done", agent="alpha", project="frontend",
                                      facets="1", by="project")
        self.assertEqual(narrowed["projects"], expected)
        # projects=1 is the standalone spelling and does not add agents.
        standalone = self.list_messages(state="done", projects="1")
        self.assertEqual(standalone["projects"], expected)
        self.assertNotIn("agents", standalone)

    # -- paging ----------------------------------------------------------
    def test_order_is_stable_and_pages_do_not_duplicate_or_skip(self) -> None:
        # Five rows share one completion stamp: id DESC is the stable tiebreak.
        for index in range(5):
            self.add(f"row-{index}", state="done", created_at="2026-01-01T00:00:00Z",
                     completed_at="2026-01-02T00:00:00Z")
        self.add("newest", state="done", created_at="2026-01-03T00:00:00Z",
                 completed_at="2026-01-03T00:00:00Z")
        self.conn.commit()
        first = self.list_messages(state="done", order="history", limit=3, offset=0)
        second = self.list_messages(state="done", order="history", limit=3, offset=3)
        self.assertEqual(first["total"], 6)
        self.assertEqual(second["total"], 6)
        self.assertEqual(first["limit"], 3)
        self.assertEqual(second["offset"], 3)
        self.assertEqual(self.ids(first), ["newest", "row-4", "row-3"])
        self.assertEqual(self.ids(second), ["row-2", "row-1", "row-0"])
        self.assertEqual(set(self.ids(first)) & set(self.ids(second)), set())

    def test_default_limit_is_fifty_and_limit_stays_bounded(self) -> None:
        for index in range(60):
            self.add(f"m-{index:02d}", state="done", created_at=f"2026-01-01T00:00:{index:02d}Z",
                     completed_at=f"2026-01-01T00:00:{index:02d}Z")
        self.conn.commit()
        body = self.list_messages(state="done", order="history")
        self.assertEqual(body["limit"], 50)
        self.assertEqual(len(body["messages"]), 50)
        self.assertEqual(body["total"], 60)
        self.assertEqual(body["messages"][0]["id"], "m-59")
        # A negative limit used to mean "no limit" in SQLite; it is now empty.
        self.assertEqual(self.list_messages(state="done", limit=-1)["messages"], [])
        self.assertEqual(self.list_messages(state="done", limit=500)["limit"], 200)

    def test_default_order_is_still_creation_order(self) -> None:
        # Existing callers keep created_at DESC: a later completion on an older
        # message must not jump ahead of a newer one.
        self.add("older", state="done", created_at="2026-01-01T00:00:00Z",
                 completed_at="2026-03-01T00:00:00Z")
        self.add("newer", state="done", created_at="2026-02-01T00:00:00Z",
                 completed_at="2026-02-02T00:00:00Z")
        self.conn.commit()
        self.assertEqual(self.ids(self.list_messages(state="done")), ["newer", "older"])
        self.assertEqual(self.ids(self.list_messages(state="done", order="history")),
                         ["older", "newer"])

    def test_invalid_timestamp_is_a_400(self) -> None:
        status, body = self.get("/api/messages?state=done&from=yesterday")
        self.assertEqual(status, 400, body)

    # -- run timeline link -----------------------------------------------
    def test_message_row_exposes_latest_run_id(self) -> None:
        self.add("msg_with_runs", state="done", completed_at="2026-01-05T00:00:00Z")
        self.add("msg_without_runs", state="done", completed_at="2026-01-04T00:00:00Z")
        for run_id, started_at in (
            ("run-old", "2026-01-05T00:00:00Z"),
            ("run-new", "2026-01-05T00:05:00Z"),
        ):
            self.conn.execute(
                "INSERT INTO runs (id, message_id, agent, status, started_at)"
                " VALUES (?, 'msg_with_runs', 'alpha', 'completed', ?)",
                (run_id, started_at),
            )
        # Same start stamp: the larger id is the newest run.
        self.conn.execute(
            "INSERT INTO runs (id, message_id, agent, status, started_at)"
            " VALUES ('run-newer', 'msg_with_runs', 'alpha', 'completed', ?)",
            ("2026-01-05T00:05:00Z",),
        )
        self.conn.commit()
        body = self.list_messages(state="done", order="history", limit=50)
        rows = {item["id"]: item for item in body["messages"]}
        self.assertEqual(rows["msg_with_runs"]["run_id"], "run-newer")
        self.assertIsNone(rows["msg_without_runs"]["run_id"])
        status, detail = self.get("/api/messages/msg_with_runs")
        self.assertEqual(status, 200, detail)
        self.assertEqual(detail["message"]["run_id"], "run-newer")

    # -- caller scoping --------------------------------------------------
    def test_caller_scope_survives_search_and_paging(self) -> None:
        self.org.projects = {
            "agents": ProjectConfig(slug="agents"),
            "frontend": ProjectConfig(slug="frontend"),
        }

        def submit(caller: str, secret: str, task: str, project: str = "agents") -> str:
            body, status = ingress.submit(
                self.conn,
                self.settings,
                self.org,
                {
                    "envelope_version": "0",
                    "caller": caller,
                    "caller_task_id": task,
                    "agent": "alpha",
                    "task_class": "task",
                    "subject": "lookup " + task,
                    "body": "needle in " + task,
                    "priority": "normal",
                    "project": project,
                },
                Mailbox(self.settings.mail_dir),
                presented_secret=secret,
                remote="127.0.0.1",
            )
            self.assertEqual(status, 202)
            return body["task_id"]

        mine = submit("upstream-app", "s3cret", "mine")
        theirs = submit("other-service", "other", "theirs", project="frontend")
        self.conn.execute(
            "UPDATE messages SET state = 'done', completed_at = ? WHERE id IN (?, ?)",
            ("2026-01-05T00:00:00Z", mine, theirs),
        )
        self.conn.commit()
        status, body = self.get("/api/messages?state=done&q=needle&order=history",
                                "upstream-app", "s3cret", token=None)
        self.assertEqual(status, 200, body)
        self.assertEqual(self.ids(body), [mine])
        self.assertEqual(body["total"], 1)
        self.assertEqual(body["caller"], "upstream-app")
        # The project filter still composes with the caller ownership filter.
        status, scoped = self.get("/api/messages?state=done&project=agents",
                                  "upstream-app", "s3cret", token=None)
        self.assertEqual(status, 200, scoped)
        self.assertEqual(self.ids(scoped), [mine])
        self.assertEqual(scoped["total"], 1)
        status, scoped = self.get("/api/messages?state=done&project=agents",
                                  "other-service", "other", token=None)
        self.assertEqual(status, 200, scoped)
        self.assertEqual(self.ids(scoped), [])
        # The other caller's spelling of the same search finds only its own row.
        status, other = self.get("/api/messages?state=done&q=needle&order=history",
                                 "other-service", "other", token=None)
        self.assertEqual(status, 200, other)
        self.assertEqual(self.ids(other), [theirs])
        # Panel facets are never exposed to an external caller.
        for suffix in ("facets=1", "projects=1", "facets=1&by=project"):
            status, body = self.get("/api/messages?state=done&" + suffix,
                                    "upstream-app", "s3cret", token=None)
            self.assertEqual(status, 200, body)
            self.assertNotIn("agents", body)
            self.assertNotIn("projects", body)


if __name__ == "__main__":
    unittest.main()
