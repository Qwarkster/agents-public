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
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import ProxyHandler, Request, build_opener

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import db, ingress, inbox, pause, web  # noqa: E402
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

    def post(self, path: str, payload: dict | None = None,
             token: str | None = "panel-token"):
        headers = {"X-Agents-Token": token} if token else {}
        headers["Content-Type"] = "application/json"
        request = Request(
            self.base + path,
            data=json.dumps(payload or {}).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with self._opener.open(request, timeout=5) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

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

    def test_inbox_read_rows_carry_project_slug(self) -> None:
        # Both inbox sources (the /api/overview slice and a narrowed
        # /api/messages read) must carry project for every row so the panel
        # can show the slug, and untagged rows stay null/blank/"-".
        self.add("a1", project="agents", state="queued")
        self.add("u1", project="-", state="queued")
        self.add("n1", state="queued")
        self.conn.commit()
        rows = {m["id"]: m for m in self.list_messages(state="queued")["messages"]}
        self.assertEqual(rows["a1"]["project"], "agents")
        self.assertEqual(rows["u1"]["project"], "-")
        self.assertIsNone(rows["n1"]["project"])
        status, overview = self.get("/api/overview")
        self.assertEqual(status, 200, overview)
        ov = {m["id"]: m for m in overview["messages"]}
        self.assertEqual(ov["a1"]["project"], "agents")
        self.assertEqual(ov["u1"]["project"], "-")
        self.assertIsNone(ov["n1"]["project"])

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

    def test_message_row_exposes_latest_run_duration_and_timing(self) -> None:
        self.add("timed", state="done", completed_at="2026-01-05T00:07:00Z")
        self.add("unfinished", state="done", completed_at="2026-01-05T00:03:00Z")
        self.add("untimed", state="done", completed_at="2026-01-04T00:00:00Z")
        for message_id, run_id, started_at, ended_at in (
            ("timed", "run-old", "2026-01-05T00:00:00Z", "2026-01-05T00:01:00Z"),
            ("timed", "run-new", "2026-01-05T00:05:00Z", "2026-01-05T00:06:30Z"),
            ("unfinished", "run-live", "2026-01-05T00:02:00Z", None),
        ):
            self.conn.execute(
                "INSERT INTO runs (id, message_id, agent, status, started_at, ended_at)"
                " VALUES (?, ?, 'alpha', 'completed', ?, ?)",
                (run_id, message_id, started_at, ended_at),
            )
        self.conn.commit()
        body = self.list_messages(state="done", order="history", limit=50)
        rows = {item["id"]: item for item in body["messages"]}
        timed = rows["timed"]
        self.assertEqual(timed["run_id"], "run-new")
        self.assertEqual(timed["run_started_at"], "2026-01-05T00:05:00Z")
        self.assertEqual(timed["run_ended_at"], "2026-01-05T00:06:30Z")
        # The newest run's own duration: 90s, not the older 60s attempt added in.
        self.assertEqual(timed["duration_seconds"], 90.0)
        unfinished = rows["unfinished"]
        self.assertEqual(unfinished["run_id"], "run-live")
        self.assertIsNone(unfinished["duration_seconds"])
        untimed = rows["untimed"]
        self.assertIsNone(untimed["run_id"])
        self.assertIsNone(untimed["run_started_at"])
        self.assertIsNone(untimed["run_ended_at"])
        self.assertIsNone(untimed["duration_seconds"])
        status, detail = self.get("/api/messages/timed")
        self.assertEqual(status, 200, detail)
        self.assertEqual(detail["message"]["run_id"], "run-new")
        self.assertEqual(detail["message"]["duration_seconds"], 90.0)

    # -- live run telemetry ----------------------------------------------
    def test_run_events_are_chronological_and_result_carries_exit_code(self) -> None:
        self.add("msg_ev_order", state="done")
        self._run(
            "run_ev_order", "msg_ev_order", status="completed",
            started_at="2026-01-05T00:00:00Z", ended_at="2026-01-05T00:01:00Z",
        )
        rows = [
            (2, "2026-01-05T00:00:02Z", "assistant.message",
             {"type": "assistant.message", "timestamp": "2026-01-05T00:00:02Z",
              "data": {"content": "final answer"}}),
            (1, "2026-01-05T00:00:01Z", "session.start",
             {"type": "session.start", "timestamp": "2026-01-05T00:00:01Z", "data": {}}),
            (3, "2026-01-05T00:00:03Z", "result",
             {"type": "result", "timestamp": "2026-01-05T00:00:03Z",
              "sessionId": "s1", "exitCode": 0,
              "usage": {"totalApiDurationMs": 1500}}),
        ]
        for seq, ts, kind, payload in rows:
            self.conn.execute(
                "INSERT INTO events (run_id, seq, ts, type, payload) VALUES (?, ?, ?, ?, ?)",
                ("run_ev_order", seq, ts, kind, json.dumps(payload)),
            )
        self.conn.commit()
        status, body = self.get("/api/runs/run_ev_order/events")
        self.assertEqual(status, 200, body)
        events = body["events"]
        self.assertEqual([event["seq"] for event in events], [1, 2, 3])
        self.assertEqual(
            [event["type"] for event in events],
            ["session.start", "assistant.message", "result"],
        )
        self.assertEqual(events[-1]["exitCode"], 0)
        # The panel reads ev.data.exitCode / ev.data.usage; the CLI result
        # event stores those at the top level, so the API mirrors them.
        self.assertEqual(events[-1]["data"]["exitCode"], 0)
        self.assertEqual(events[-1]["data"]["usage"]["totalApiDurationMs"], 1500)

    def _run(self, run_id: str, message_id: str, status: str = "running",
             mode: str = "job", tokens: dict | None = None,
             started_at: str = "2026-01-05T00:00:00Z",
             ended_at: str | None = None) -> None:
        self.conn.execute(
            "INSERT INTO runs (id, message_id, agent, mode, status, tokens_json,"
            " started_at, ended_at) VALUES (?, ?, 'alpha', ?, ?, ?, ?, ?)",
            (run_id, message_id, mode, status,
             json.dumps(tokens) if tokens is not None else None, started_at, ended_at),
        )

    def _event(self, run_id: str, seq: int, event_type: str, data: dict) -> None:
        self.conn.execute(
            "INSERT INTO events (run_id, seq, ts, type, payload) VALUES (?, ?, ?, ?, ?)",
            (run_id, seq, "2026-01-05T00:00:01Z", event_type,
             json.dumps({"type": event_type, "data": data})),
        )

    def _timed_event(self, run_id: str, seq: int, ts: str, event_type: str,
                     data: dict) -> None:
        self.conn.execute(
            "INSERT INTO events (run_id, seq, ts, type, payload) VALUES (?, ?, ?, ?, ?)",
            (run_id, seq, ts, event_type,
             json.dumps({"type": event_type, "timestamp": ts, "data": data})),
        )

    def _trace(self, run_id: str, lines: list[dict]) -> Path:
        path = self.settings.runtime_dir / "runs" / run_id / "events.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8"
        )
        return path

    def _usage_file(self, run_id: str, payload: dict) -> Path:
        path = self.settings.out_dir / run_id / "usage.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def test_restarted_run_payload_exposes_restart_contract(self) -> None:
        message_id = self.add("msg_restart", state="queued")
        self.conn.execute(
            "INSERT INTO runs (id, message_id, agent, mode, status, stop_cause,"
            " error, result_json, started_at, ended_at) VALUES (?, ?, 'alpha', 'acp',"
            " 'restarted', ?, ?, ?, ?, ?)",
            (
                "run_restart",
                message_id,
                "restart",
                "supervisor stopped run for restart: external_sigterm",
                json.dumps(
                    {"status": "restarted", "summary": "checkpoint saved"}
                ),
                "2026-01-05T00:00:00Z",
                "2026-01-05T00:00:01Z",
            ),
        )
        self.conn.commit()
        status, body = self.get("/api/runs/run_restart")
        self.assertEqual(status, 200, body)
        run = body["run"]
        self.assertEqual(run["status"], "restarted")
        self.assertEqual(run["stop_cause"], "restart")
        self.assertEqual(run["result"]["status"], "restarted")
        self.assertIn("for restart", run["error"])
        status, body = self.get(f"/api/messages/{message_id}")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["runs"][0]["status"], "restarted")
        self.assertEqual(body["runs"][0]["stop_cause"], "restart")

    def test_live_run_payload_exposes_turn_and_token_telemetry(self) -> None:
        self.add("msg_live", state="running")
        self._run("run_live", "msg_live", status="running", mode="job")
        self._event("run_live", 1, "assistant.turn_start", {"turnId": "0"})
        self._event("run_live", 2, "assistant.turn_end", {"turnId": "0"})
        self._event("run_live", 3, "assistant.turn_start", {"turnId": "1"})
        self._event("run_live", 4, "tool.execution_complete", {
            "toolCallId": "c1",
            "toolTelemetry": {"metrics": {"context_current_tokens": 900}},
        })
        self._event("run_live", 5, "assistant.message", {"turnId": "1", "outputTokens": 80})
        self._event("run_live", 6, "session.usage_checkpoint",
                    {"totalNanoAiu": 42, "totalPremiumRequests": 2})
        self._usage_file("run_live", {
            "lastCallInputTokens": 1200,
            "lastCallOutputTokens": 80,
            "totalUserRequests": 3,
            "totalNanoAiu": 42,
            "modelMetrics": {
                "m1": {
                    "requests": {"count": 4, "cost": 0},
                    "usage": {"inputTokens": 10000, "outputTokens": 500,
                              "cacheReadTokens": 8000, "cacheWriteTokens": 0},
                },
            },
            "secret_path": "/home/user/private/secret.txt",
            "api_key": "sk-super-secret",
        })
        self.conn.commit()

        status, body = self.get("/api/messages/msg_live")
        self.assertEqual(status, 200, body)
        run = body["runs"][-1]
        self.assertEqual(run["id"], "run_live")
        self.assertEqual(run["tokens"], {})
        self.assertEqual(run["turns"], 2)
        self.assertEqual(run["turn_id"], "1")
        usage = run["usage"]
        self.assertEqual(usage["running_total"], 10500)
        self.assertEqual(usage["last_call"], 1280)
        self.assertEqual(usage["last_call_input"], 1200)
        self.assertEqual(usage["last_call_output"], 80)
        self.assertEqual(usage["requests"], 4)
        self.assertEqual(usage["lastCallInputTokens"], 1200)
        self.assertEqual(usage["lastCallOutputTokens"], 80)
        self.assertEqual(usage["totalUserRequests"], 3)
        self.assertEqual(usage["totalNanoAiu"], 42)
        self.assertEqual(usage["modelMetrics"]["m1"]["usage"]["inputTokens"], 10000)
        self.assertEqual(usage["modelMetrics"]["m1"]["requests"]["count"], 4)
        dumped = json.dumps(body)
        self.assertNotIn("secret.txt", dumped)
        self.assertNotIn("sk-super-secret", dumped)
        self.assertNotIn(str(self.home), dumped)

        # /api/overview active rows keep their existing fields and add the
        # same live turn/token snapshot.
        status, overview = self.get("/api/overview")
        self.assertEqual(status, 200, overview)
        row = next(item for item in overview["active"] if item["run_id"] == "run_live")
        for key in ("agent", "message_id", "started_at", "session_id", "heartbeat_at", "subject"):
            self.assertIn(key, row)
        self.assertEqual(row["agent"], "alpha")
        self.assertEqual(row["message_id"], "msg_live")
        self.assertEqual(row["subject"], "subject msg_live")
        self.assertEqual(row["turns"], 2)
        self.assertEqual(row["usage"]["running_total"], 10500)
        self.assertEqual(row["usage"]["last_call"], 1280)

        # /api/runs/<id>/events run payload and /api/state active snapshot.
        status, events = self.get("/api/runs/run_live/events")
        self.assertEqual(status, 200, events)
        self.assertEqual(events["run"]["turns"], 2)
        self.assertEqual(events["run"]["usage"]["last_call"], 1280)
        self.assertIn("assistant.turn_start", {ev["type"] for ev in events["events"]})
        status, direct = self.get("/api/runs/run_live/usage")
        self.assertEqual(status, 200, direct)
        self.assertEqual(direct["running_total"], 10500)
        self.assertEqual(direct["last_call"], 1280)
        self.assertNotIn("secret.txt", json.dumps(direct))
        status, state = self.get("/api/state")
        self.assertEqual(status, 200, state)
        state_row = next(item for item in state["active"] if item["run_id"] == "run_live")
        self.assertEqual(state_row["usage"]["running_total"], 10500)
        self.assertEqual(state_row["turns"], 2)

        # A finished request moves the snapshot: update usage.json and add a
        # turn boundary; the next read reports the new counts.
        self._usage_file("run_live", {
            "lastCallInputTokens": 2500,
            "lastCallOutputTokens": 120,
            "totalUserRequests": 4,
            "modelMetrics": {
                "m1": {
                    "requests": {"count": 5},
                    "usage": {"inputTokens": 20500, "outputTokens": 620,
                              "cacheReadTokens": 16000},
                },
            },
        })
        self._event("run_live", 7, "assistant.turn_start", {"turnId": "2"})
        self.conn.commit()
        status, body = self.get("/api/messages/msg_live")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["runs"][-1]["turns"], 3)
        self.assertEqual(body["runs"][-1]["usage"]["running_total"], 21120)
        self.assertEqual(body["runs"][-1]["usage"]["last_call"], 2620)
        self.assertEqual(body["runs"][-1]["usage"]["requests"], 5)

    def test_resumed_task_api_payload_sums_runs_and_following_seeds(self) -> None:
        self.add("msg_resumed_tokens", state="done", completed_at="2026-01-05T00:10:00Z")
        self._run(
            "run_prev_tok", "msg_resumed_tokens", status="restarted",
            tokens={"inputTokens": 100, "outputTokens": 10, "cacheReadTokens": 80},
            started_at="2026-01-05T00:00:00Z", ended_at="2026-01-05T00:01:00Z",
        )
        self._run(
            "run_cur_tok", "msg_resumed_tokens", status="completed",
            tokens={"inputTokens": 50, "outputTokens": 5, "cacheReadTokens": 40},
            started_at="2026-01-05T00:02:00Z", ended_at="2026-01-05T00:03:00Z",
        )
        self.conn.commit()
        status, body = self.get("/api/messages/msg_resumed_tokens")
        self.assertEqual(status, 200, body)
        # History sums per-run values without double counting resumed runs.
        per_run = [run["usage"]["running_total"] for run in body["runs"]]
        self.assertEqual(per_run, [110, 55])
        self.assertEqual(sum(per_run), 165)
        # Following/usage reports the resumed task's cumulative total.
        status, usage = self.get("/api/runs/run_cur_tok/usage")
        self.assertEqual(status, 200, usage)
        self.assertEqual(usage["running_total"], 165)

    def test_live_acp_run_derives_tokens_from_events(self) -> None:
        self.add("msg_acp", state="running")
        self._run("run_acp", "msg_acp", status="running", mode="acp")
        self._event("run_acp", 1, "assistant.turn_start", {"turnId": "0"})
        self._event("run_acp", 2, "assistant.message", {"turnId": "0", "outputTokens": 100})
        self._event("run_acp", 3, "tool.execution_complete", {
            "toolCallId": "c1",
            "toolTelemetry": {"metrics": {"context_current_tokens": 900.7}},
        })
        self._event("run_acp", 4, "assistant.message", {"turnId": "1", "outputTokens": 50})
        self._event("run_acp", 5, "session.usage_checkpoint",
                    {"totalNanoAiu": 7, "totalPremiumRequests": 1})
        self.conn.commit()
        status, body = self.get("/api/runs/run_acp/events")
        self.assertEqual(status, 200, body)
        run = body["run"]
        self.assertEqual(run["turns"], 2)
        self.assertEqual(run["turn_id"], "1")
        usage = run["usage"]
        self.assertEqual(usage["running_total"], 1050)
        self.assertEqual(usage["last_call"], 950)
        self.assertEqual(usage["last_call_input"], 900)
        self.assertEqual(usage["last_call_output"], 50)
        self.assertEqual(usage["requests"], 2)
        self.assertEqual(usage["totalNanoAiu"], 7)
        self.assertEqual(usage["totalPremiumRequests"], 1)
        self.assertNotIn(str(self.home), json.dumps(body))

    def test_finished_run_snapshot_uses_stored_tokens_json(self) -> None:
        self.add("msg_done", state="done", completed_at="2026-01-05T00:10:00Z")
        tokens = {
            "inputTokens": 5000,
            "outputTokens": 300,
            "cacheReadTokens": 1000,
            "cacheWriteTokens": 0,
            "reasoningTokens": 20,
            "models": {"m": {"inputTokens": 5000, "outputTokens": 300,
                             "cacheReadTokens": 1000, "tier": "default"}},
            "totalNanoAiu": 3,
            "turns": 4,
        }
        self._run("run_done", "msg_done", status="completed", mode="job", tokens=tokens)
        for seq in (1, 2, 3, 4):
            self._event("run_done", seq, "assistant.turn_start", {"turnId": str(seq - 1)})
        self._event("run_done", 5, "tool.execution_complete", {
            "toolCallId": "c1",
            "toolTelemetry": {"metrics": {"context_current_tokens": 600}},
        })
        self._event("run_done", 6, "assistant.message", {"turnId": "3", "outputTokens": 40})
        # A leftover live usage file must not override the stored run totals.
        self._usage_file("run_done", {
            "lastCallInputTokens": 999999,
            "lastCallOutputTokens": 999999,
            "modelMetrics": {"stale": {"usage": {"inputTokens": 1, "outputTokens": 1}}},
        })
        self.conn.commit()
        status, body = self.get("/api/messages/msg_done")
        self.assertEqual(status, 200, body)
        run = body["runs"][-1]
        self.assertEqual(run["tokens"]["inputTokens"], 5000)
        self.assertEqual(run["turns"], 4)
        self.assertEqual(run["turn_id"], "3")
        usage = run["usage"]
        self.assertEqual(usage["running_total"], 5320)
        self.assertEqual(usage["last_call"], 640)
        self.assertEqual(usage["last_call_input"], 600)
        self.assertEqual(usage["last_call_output"], 40)
        self.assertEqual(usage["requests"], 1)
        self.assertEqual(usage["modelMetrics"]["m"]["usage"]["inputTokens"], 5000)
        self.assertEqual(usage["totalNanoAiu"], 3)
        self.assertNotIn("stale", json.dumps(usage))
        self.assertNotIn(str(self.home), json.dumps(body))
        status, direct = self.get("/api/runs/run_done/usage")
        self.assertEqual(status, 200, direct)
        self.assertEqual(direct["running_total"], 5320)
        self.assertEqual(direct["last_call"], 640)

    def test_premium_requests_alias_from_usage_file_and_stored_tokens(self) -> None:
        # usage.json names the counter totalPremiumRequestCost on the current
        # CLI while the stored tokens_json names it premiumRequests.
        self.add("msg_prem", state="running")
        self._run("run_prem", "msg_prem", status="running", mode="job")
        self._usage_file("run_prem", {
            "totalPremiumRequestCost": 6,
            "totalNanoAiu": 4,
            "lastCallInputTokens": 10,
            "lastCallOutputTokens": 5,
            "modelMetrics": {"m": {"requests": {"count": 2},
                                   "usage": {"inputTokens": 30, "outputTokens": 9}}},
        })
        self.conn.commit()
        status, body = self.get("/api/runs/run_prem/usage")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["totalPremiumRequests"], 6)
        self.assertEqual(body["totalNanoAiu"], 4)

        self.add("msg_prem_done", state="done", completed_at="2026-01-05T00:10:00Z")
        self._run("run_prem_done", "msg_prem_done", status="completed", mode="job",
                  tokens={"inputTokens": 10, "outputTokens": 2, "premiumRequests": 9,
                          "totalNanoAiu": 1, "turns": 1})
        self.conn.commit()
        status, body = self.get("/api/runs/run_prem_done/usage")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["totalPremiumRequests"], 9)

    def test_event_stream_emits_usage_frame(self) -> None:
        self.add("msg_stream", state="done", completed_at="2026-01-05T00:10:00Z")
        self._run("run_stream", "msg_stream", status="completed", mode="job",
                  tokens={"inputTokens": 100, "outputTokens": 20})
        self._event("run_stream", 1, "assistant.turn_start", {"turnId": "0"})
        self.conn.commit()
        request = Request(
            self.base + "/api/runs/run_stream/stream?after=0",
            headers={"X-Agents-Token": "panel-token"},
        )
        with self._opener.open(request, timeout=5) as response:
            payload = response.read().decode("utf-8")
        self.assertIn("event: usage", payload)
        usage_line = next(
            line for line in payload.splitlines() if line.startswith('data: {"run_id"')
        )
        frame = json.loads(usage_line.removeprefix("data: "))
        self.assertEqual(frame["run_id"], "run_stream")
        self.assertEqual(frame["turns"], 1)
        self.assertEqual(frame["turn_seed"], 0)
        self.assertEqual(frame["turn_limit"], 0)
        self.assertEqual(frame["usage"]["running_total"], 120)
        self.assertTrue(payload.rstrip().endswith("event: end\ndata: {}"))

    def test_event_stream_emits_resumed_turn_seed(self) -> None:
        config = self.home / "system" / "config"
        config.mkdir(parents=True, exist_ok=True)
        config.joinpath("org.json").write_text(
            json.dumps({"stop_policy": {"turn_budget": 120}}), encoding="utf-8"
        )
        self.add("msg_stream_seed", state="running")
        self._run("run_stream_prev", "msg_stream_seed", status="restarted")
        self._event("run_stream_prev", 1, "assistant.turn_start", {"turnId": "0"})
        self._event("run_stream_prev", 2, "assistant.turn_start", {"turnId": "1"})
        self._run("run_stream_seed", "msg_stream_seed", status="completed",
                  tokens={"inputTokens": 10, "outputTokens": 2})
        self._event("run_stream_seed", 1, "assistant.turn_start", {"turnId": "0"})
        self.conn.commit()
        request = Request(
            self.base + "/api/runs/run_stream_seed/stream?after=0",
            headers={"X-Agents-Token": "panel-token"},
        )
        with self._opener.open(request, timeout=5) as response:
            payload = response.read().decode("utf-8")
        usage_line = next(
            line for line in payload.splitlines() if line.startswith('data: {"run_id"')
        )
        frame = json.loads(usage_line.removeprefix("data: "))
        self.assertEqual(frame["turn_seed"], 2)
        self.assertEqual(frame["turns"], 3)

    def test_turn_limit_on_overview_run_and_stream_surfaces(self) -> None:
        self.add("msg_limit_live", state="running")
        self._run("run_limit_live", "msg_limit_live", status="running", mode="job")
        self.add("msg_limit_done", state="done", completed_at="2026-01-05T00:10:00Z")
        self._run("run_limit_done", "msg_limit_done", status="completed", mode="job",
                  tokens={"inputTokens": 100, "outputTokens": 20})
        self._event("run_limit_done", 1, "assistant.turn_start", {"turnId": "0"})
        self.conn.commit()
        config = self.home / "system" / "config"
        config.mkdir(parents=True, exist_ok=True)

        def assert_limit(expected: int) -> None:
            status, overview = self.get("/api/overview")
            self.assertEqual(status, 200, overview)
            row = next(item for item in overview["active"]
                       if item["run_id"] == "run_limit_live")
            self.assertEqual(row["turn_limit"], expected)
            status, body = self.get("/api/runs/run_limit_live")
            self.assertEqual(status, 200, body)
            self.assertEqual(body["run"]["turn_limit"], expected)
            request = Request(
                self.base + "/api/runs/run_limit_done/stream?after=0",
                headers={"X-Agents-Token": "panel-token"},
            )
            with self._opener.open(request, timeout=5) as response:
                payload = response.read().decode("utf-8")
            usage_line = next(
                line for line in payload.splitlines() if line.startswith('data: {"run_id"')
            )
            self.assertEqual(json.loads(usage_line.removeprefix("data: "))["turn_limit"], expected)

        config.joinpath("org.json").write_text(
            json.dumps({"stop_policy": {"turn_budget": 120}}), encoding="utf-8"
        )
        assert_limit(120)
        config.joinpath("org.json").write_text(
            json.dumps({"stop_policy": {"turn_budget": 0}}), encoding="utf-8"
        )
        assert_limit(0)

    def test_event_stream_forwards_live_model_call_start(self) -> None:
        # The Following panel's in-flight model-call spinner depends on
        # model.call_start reaching the live follow SSE, not only the stored
        # event history. Publish it after the stream is already open.
        self.add("msg_call_live", state="running")
        self._run("run_call_live", "msg_call_live", status="running", mode="job")
        self._event("run_call_live", 1, "assistant.turn_start", {"turnId": "0"})
        self.conn.commit()

        def publish() -> None:
            time.sleep(0.25)
            writer = db.connect(self.settings.db_path)
            try:
                writer.execute(
                    "INSERT INTO events (run_id, seq, ts, type, payload)"
                    " VALUES (?, ?, ?, ?, ?)",
                    ("run_call_live", 2, "2026-01-05T00:00:02Z", "model.call_start",
                     json.dumps({"type": "model.call_start",
                                 "data": {"turnId": "0", "model": "m"}})),
                )
                writer.execute(
                    "INSERT INTO events (run_id, seq, ts, type, payload)"
                    " VALUES (?, ?, ?, ?, ?)",
                    ("run_call_live", 3, "2026-01-05T00:00:04Z", "model.call_finished",
                     json.dumps({"type": "model.call_finished",
                                 "data": {"turnId": "0", "outcome": "success"}})),
                )
                writer.commit()
                time.sleep(0.4)
                writer.execute(
                    "UPDATE runs SET status = 'completed', ended_at = ? WHERE id = ?",
                    ("2026-01-05T00:00:05Z", "run_call_live"),
                )
                writer.commit()
            finally:
                writer.close()

        worker = threading.Thread(target=publish, daemon=True)
        worker.start()
        request = Request(
            self.base + "/api/runs/run_call_live/stream?after=0",
            headers={"X-Agents-Token": "panel-token"},
        )
        with self._opener.open(request, timeout=10) as response:
            payload = response.read().decode("utf-8")
        worker.join(timeout=5)
        batches = [
            json.loads(line.removeprefix("data: "))
            for line in payload.splitlines()
            if line.startswith("data: [")
        ]
        forwarded = [event for batch in batches for event in batch]
        types = [event["type"] for event in forwarded]
        self.assertIn("model.call_start", types)
        start = next(event for event in forwarded
                     if event["type"] == "model.call_start")
        self.assertEqual(start["seq"], 2)
        self.assertEqual(start["data"]["turnId"], "0")
        self.assertIn("model.call_finished", types)
        self.assertTrue(payload.rstrip().endswith("event: end\ndata: {}"))

    def test_event_stream_rolls_past_deadline_while_run_is_running(self) -> None:
        # A live run that outlives AGENTS_WEB_STREAM_SECONDS must not be cut
        # off with event: end; the server emits a keepalive, rolls the window
        # and still forwards later events until the run is terminal.
        self.settings.env["AGENTS_WEB_STREAM_SECONDS"] = "0.3"
        self.add("msg_stream_deadline", state="running")
        self._run("run_stream_deadline", "msg_stream_deadline", status="running", mode="job")
        self._event("run_stream_deadline", 1, "assistant.turn_start", {"turnId": "0"})
        self.conn.commit()

        def publish() -> None:
            time.sleep(1.0)
            writer = db.connect(self.settings.db_path)
            try:
                writer.execute(
                    "INSERT INTO events (run_id, seq, ts, type, payload)"
                    " VALUES (?, ?, ?, ?, ?)",
                    ("run_stream_deadline", 2, "2026-01-05T00:00:02Z",
                     "tool.execution_complete",
                     json.dumps({"type": "tool.execution_complete",
                                 "data": {"toolCallId": "c1", "success": True}})),
                )
                writer.commit()
                time.sleep(0.3)
                writer.execute(
                    "UPDATE runs SET status = 'completed', ended_at = ? WHERE id = ?",
                    ("2026-01-05T00:00:05Z", "run_stream_deadline"),
                )
                writer.commit()
            finally:
                writer.close()

        worker = threading.Thread(target=publish, daemon=True)
        worker.start()
        request = Request(
            self.base + "/api/runs/run_stream_deadline/stream?after=0",
            headers={"X-Agents-Token": "panel-token"},
        )
        with self._opener.open(request, timeout=10) as response:
            payload = response.read().decode("utf-8")
        worker.join(timeout=5)
        self.assertIn("event: keepalive", payload)
        batches = [
            json.loads(line.removeprefix("data: "))
            for line in payload.splitlines()
            if line.startswith("data: [")
        ]
        forwarded = [event for batch in batches for event in batch]
        self.assertIn(
            "tool.execution_complete", [event["type"] for event in forwarded]
        )
        self.assertTrue(payload.rstrip().endswith("event: end\ndata: {}"))

    def test_run_timing_exposes_api_wait_phases_and_tool_stats(self) -> None:
        self.add("msg_timing", state="done", completed_at="2026-01-05T00:01:00Z")
        self._run(
            "run_timing", "msg_timing", status="completed", mode="job",
            tokens={"turns": 2},
            started_at="2026-01-05T00:00:00.000Z",
            ended_at="2026-01-05T00:01:00.000Z",
        )
        events = [
            (1, "2026-01-05T00:00:01.000Z", "assistant.turn_start", {"turnId": "0"}),
            (2, "2026-01-05T00:00:01.100Z", "model.call_start", {"turnId": "0"}),
            (3, "2026-01-05T00:00:06.100Z", "model.call_finished",
             {"turnId": "0", "dispatchDurationMs": 5000, "outcome": "success"}),
            (4, "2026-01-05T00:00:06.200Z", "tool.execution_start",
             {"toolCallId": "c1", "toolName": "bash"}),
            (5, "2026-01-05T00:00:08.200Z", "tool.execution_complete",
             {"toolCallId": "c1", "turnId": "0", "success": True}),
            (6, "2026-01-05T00:00:09.000Z", "assistant.turn_end", {"turnId": "0"}),
            (7, "2026-01-05T00:00:10.000Z", "assistant.turn_start", {"turnId": "1"}),
            (8, "2026-01-05T00:00:10.100Z", "model.call_start", {"turnId": "1"}),
            (9, "2026-01-05T00:00:13.100Z", "model.call_failure",
             {"durationMs": 3000, "failureKind": "transport"}),
            (10, "2026-01-05T00:00:13.200Z", "model.call_finished",
             {"turnId": "1", "dispatchDurationMs": 3000, "outcome": "error"}),
            (11, "2026-01-05T00:00:13.300Z", "model.call_start", {"turnId": "1"}),
            (12, "2026-01-05T00:00:15.300Z", "model.call_finished",
             {"turnId": "1", "dispatchDurationMs": 2000, "outcome": "success"}),
            (13, "2026-01-05T00:00:15.400Z", "tool.execution_start",
             {"toolCallId": "c2", "toolName": "edit"}),
            (14, "2026-01-05T00:00:15.500Z", "tool.execution_complete",
             {"toolCallId": "c2", "turnId": "1", "success": True}),
            (15, "2026-01-05T00:00:15.600Z", "tool.execution_start",
             {"toolCallId": "c3", "toolName": "view"}),
            (16, "2026-01-05T00:00:15.800Z", "tool.execution_complete",
             {"toolCallId": "c3", "turnId": "1", "success": True}),
            (17, "2026-01-05T00:00:16.000Z", "assistant.turn_end", {"turnId": "1"}),
        ]
        for seq, ts, event_type, data in events:
            self._timed_event("run_timing", seq, ts, event_type, data)
        self.conn.execute(
            "INSERT INTO events (run_id, seq, ts, type, payload) VALUES (?, ?, ?, ?, ?)",
            ("run_timing", 18, "2026-01-05T00:00:59.000Z", "result",
             json.dumps({"type": "result", "timestamp": "2026-01-05T00:00:59.000Z",
                         "usage": {"totalApiDurationMs": 999999,
                                   "sessionDurationMs": 60000}})),
        )
        self._trace("run_timing", [
            {"ts": "2026-01-05T00:00:00.500Z", "run_id": "run_timing",
             "step": "prompt.assembled", "status": "ok", "bytes": 123,
             "secret_path": "/home/user/private/secret.txt",
             "api_key": "sk-super-secret"},
            {"ts": "2026-01-05T00:00:08.250Z", "run_id": "run_timing",
             "step": "tool.complete", "tool": "bash", "call_id": "c1",
             "status": "ok", "duration_ms": 1900.0, "args": "SECRET-ARGS"},
            {"ts": "2026-01-05T00:00:15.520Z", "run_id": "run_timing",
             "step": "tool.complete", "tool": "edit", "call_id": "c2",
             "status": "ok", "duration_ms": 80.0},
            {"ts": "2026-01-05T00:00:30.000Z", "run_id": "run_timing",
             "step": "verify.receipt", "status": "ok", "exit_code": 0,
             "duration_ms": 1234.5, "tool": "python3 -m unittest"},
            {"ts": "2026-01-05T00:00:40.000Z", "run_id": "run_timing",
             "step": "verify.receipt", "status": "failed", "exit_code": 2,
             "duration_ms": 765.5, "tool": "make test"},
        ])
        self.conn.commit()

        status, body = self.get("/api/runs/run_timing/timing")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["run_id"], "run_timing")
        self.assertEqual(body["status"], "completed")
        self.assertEqual(body["duration_ms"], 60000.0)
        timing = body["timing"]
        self.assertTrue(timing["enabled"])
        self.assertEqual(timing["duration_ms"], 60000.0)
        self.assertEqual(timing["model_wait_ms"], 10000.0)
        self.assertEqual(timing["tool_ms"], 2180.0)
        self.assertEqual(timing["turn_count"], 2)
        self.assertEqual(timing["phases"]["prompt_assembly"]["duration_ms"], 500.0)
        self.assertEqual(timing["phases"]["model_wait"],
                         {"duration_ms": 10000.0, "calls": 3, "failures": 1})
        self.assertEqual(timing["phases"]["tool_execution"],
                         {"duration_ms": 2180.0, "calls": 3})
        self.assertEqual(timing["phases"]["verify"],
                         {"duration_ms": 2000.0, "commands": 2, "failed": 1})
        self.assertEqual(timing["phases"]["settle"]["duration_ms"], 1000.0)
        self.assertEqual(timing["turns"], [
            {"turn_id": "0", "duration_ms": 8000.0, "model_wait_ms": 5000.0,
             "model_calls": 1, "tool_ms": 1900.0, "tool_calls": 1},
            {"turn_id": "1", "duration_ms": 6000.0, "model_wait_ms": 5000.0,
             "model_calls": 2, "tool_ms": 280.0, "tool_calls": 2},
        ])
        self.assertEqual(timing["tools"]["bash"], {
            "count": 1, "total_ms": 1900.0, "p50_ms": 1900.0,
            "p90_ms": 1900.0, "max_ms": 1900.0,
        })
        self.assertEqual(timing["tools"]["edit"], {
            "count": 1, "total_ms": 80.0, "p50_ms": 80.0,
            "p90_ms": 80.0, "max_ms": 80.0,
        })
        self.assertEqual(timing["tools"]["view"], {
            "count": 1, "total_ms": 200.0, "p50_ms": 200.0,
            "p90_ms": 200.0, "max_ms": 200.0,
        })
        dumped = json.dumps(body)
        self.assertNotIn("secret.txt", dumped)
        self.assertNotIn("sk-super-secret", dumped)
        self.assertNotIn("SECRET-ARGS", dumped)
        self.assertNotIn(str(self.home), dumped)

        status, direct = self.get("/api/runs/run_timing")
        self.assertEqual(status, 200, direct)
        self.assertEqual(direct["run"]["timing"], timing)
        self.assertEqual(direct["run"]["duration_ms"], 60000.0)
        self.assertEqual(direct["run"]["turns"], 2)
        self.assertIn("usage", direct["run"])

        status, events_body = self.get("/api/runs/run_timing/events")
        self.assertEqual(status, 200, events_body)
        self.assertEqual(events_body["timing"], timing)
        self.assertEqual(events_body["timing"]["tools"]["view"]["max_ms"], 200.0)
        by_seq = {event["seq"]: event for event in events_body["events"]}
        self.assertEqual(by_seq[6]["duration_ms"], 8000.0)
        self.assertEqual(by_seq[17]["duration_ms"], 6000.0)
        self.assertEqual(by_seq[5]["duration_ms"], 1900.0)
        self.assertEqual(by_seq[14]["duration_ms"], 80.0)
        self.assertEqual(by_seq[16]["duration_ms"], 200.0)
        self.assertEqual(by_seq[3]["duration_ms"], 5000.0)
        self.assertEqual(by_seq[10]["duration_ms"], 3000.0)
        self.assertEqual(by_seq[9]["duration_ms"], 3000.0)
        self.assertEqual(by_seq[1]["type"], "assistant.turn_start")

        status, message_body = self.get("/api/messages/msg_timing")
        self.assertEqual(status, 200, message_body)
        run = message_body["runs"][-1]
        self.assertEqual(run["timing"], timing)
        self.assertEqual(run["duration_ms"], 60000.0)

        self.add("msg_timing_live", state="running")
        self._run("run_timing_live", "msg_timing_live", status="running", mode="job")
        self._timed_event("run_timing_live", 1, "2026-01-05T00:00:02.000Z",
                          "assistant.turn_start", {"turnId": "0"})
        self.conn.commit()
        status, overview = self.get("/api/overview")
        self.assertEqual(status, 200, overview)
        active = next(item for item in overview["active"]
                      if item["run_id"] == "run_timing_live")
        self.assertTrue(active["timing"]["enabled"])
        self.assertEqual(active["timing"]["turn_count"], 1)
        status, state = self.get("/api/state")
        self.assertEqual(status, 200, state)
        state_row = next(item for item in state["active"]
                         if item["run_id"] == "run_timing_live")
        self.assertTrue(state_row["timing"]["enabled"])

    def test_run_timing_flag_off_skips_fold(self) -> None:
        self.add("msg_timing_off", state="done", completed_at="2026-01-05T00:01:00Z")
        self._run(
            "run_timing_off", "msg_timing_off", status="completed", mode="job",
            tokens={}, started_at="2026-01-05T00:00:00Z",
            ended_at="2026-01-05T00:01:00Z",
        )
        self._timed_event("run_timing_off", 1, "2026-01-05T00:00:01.000Z",
                          "tool.execution_start",
                          {"toolCallId": "c1", "toolName": "bash"})
        self._timed_event("run_timing_off", 2, "2026-01-05T00:00:03.000Z",
                          "tool.execution_complete",
                          {"toolCallId": "c1", "turnId": "0", "success": True})
        self._trace("run_timing_off", [
            {"ts": "2026-01-05T00:00:00.500Z", "step": "prompt.assembled"},
            {"ts": "2026-01-05T00:00:03.100Z", "step": "tool.complete",
             "tool": "bash", "call_id": "c1", "status": "ok", "duration_ms": 1700.0},
        ])
        self.conn.commit()
        self.settings.env["AGENTS_RUN_TIMING"] = "off"
        self.addCleanup(self.settings.env.pop, "AGENTS_RUN_TIMING", None)

        status, body = self.get("/api/runs/run_timing_off/timing")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["duration_ms"], 60000.0)
        self.assertEqual(body["timing"],
                         {"enabled": False, "duration_ms": 60000.0})
        status, events_body = self.get("/api/runs/run_timing_off/events")
        self.assertEqual(status, 200, events_body)
        self.assertEqual(events_body["run"]["timing"]["enabled"], False)
        self.assertNotIn("duration_ms", events_body["events"][1])
        self.assertNotIn("tools", events_body["timing"])

    def test_run_timing_tool_percentiles_keyed_by_tool_name(self) -> None:
        self.add("msg_percentile", state="done", completed_at="2026-01-05T00:01:00Z")
        self._run(
            "run_percentile", "msg_percentile", status="completed", mode="job",
            tokens={}, started_at="2026-01-05T00:00:00Z",
            ended_at="2026-01-05T00:01:00Z",
        )
        self._trace("run_percentile", [
            {"ts": "2026-01-05T00:00:00.200Z", "step": "tool.complete",
             "tool": "bash", "call_id": f"c{index}", "status": "ok",
             "duration_ms": float(index * 100)}
            for index in range(1, 11)
        ])
        self.conn.execute(
            "INSERT INTO events (run_id, seq, ts, type, payload) VALUES (?, ?, ?, ?, ?)",
            ("run_percentile", 1, "2026-01-05T00:00:50.000Z", "result",
             json.dumps({"type": "result", "timestamp": "2026-01-05T00:00:50.000Z",
                         "usage": {"totalApiDurationMs": 4321.5}})),
        )
        self.conn.commit()

        status, body = self.get("/api/runs/run_percentile/timing")
        self.assertEqual(status, 200, body)
        timing = body["timing"]
        self.assertEqual(timing["tools"]["bash"], {
            "count": 10, "total_ms": 5500.0, "p50_ms": 500.0,
            "p90_ms": 900.0, "max_ms": 1000.0,
        })
        self.assertEqual(timing["phases"]["tool_execution"],
                         {"duration_ms": 5500.0, "calls": 10})
        self.assertEqual(timing["phases"]["model_wait"],
                         {"duration_ms": 4321.5, "calls": 0, "failures": 0})
        self.assertEqual(timing["phases"]["verify"],
                         {"duration_ms": None, "commands": 0, "failed": 0})
        self.assertIsNone(timing["phases"]["prompt_assembly"]["duration_ms"])
        self.assertEqual(timing["phases"]["settle"]["duration_ms"], 10000.0)

    def test_run_timing_prompt_assembly_uses_recorded_duration(self) -> None:
        self.add("msg_prompt_duration", state="done", completed_at="2026-01-05T00:00:10Z")
        # The runner stamps runs.started_at after prompt assembly, so
        # prompt.assembled precedes the run start; the recorded duration_ms is
        # the only real measurement.
        self._run(
            "run_prompt_duration", "msg_prompt_duration", status="completed", mode="job",
            tokens={}, started_at="2026-01-05T00:00:02Z",
            ended_at="2026-01-05T00:00:10Z",
        )
        self._trace("run_prompt_duration", [
            {"ts": "2026-01-05T00:00:02.500Z", "step": "prompt.assembled",
             "status": "ok", "duration_ms": 1234.5},
        ])
        self.conn.commit()

        status, body = self.get("/api/runs/run_prompt_duration/timing")
        self.assertEqual(status, 200, body)
        self.assertEqual(
            body["timing"]["phases"]["prompt_assembly"]["duration_ms"], 1234.5
        )

        # Legacy trace lines without duration_ms keep the old ts fold.
        self.add("msg_prompt_legacy", state="done", completed_at="2026-01-05T00:00:10Z")
        self._run(
            "run_prompt_legacy", "msg_prompt_legacy", status="completed", mode="job",
            tokens={}, started_at="2026-01-05T00:00:00Z",
            ended_at="2026-01-05T00:00:10Z",
        )
        self._trace("run_prompt_legacy", [
            {"ts": "2026-01-05T00:00:00.500Z", "step": "prompt.assembled"},
        ])
        self.conn.commit()

        status, body = self.get("/api/runs/run_prompt_legacy/timing")
        self.assertEqual(status, 200, body)
        self.assertEqual(
            body["timing"]["phases"]["prompt_assembly"]["duration_ms"], 500.0
        )

    # -- overview slice --------------------------------------------------
    def test_overview_messages_slice_is_active_only_capped_at_150(self) -> None:
        # The default inbox reads /api/overview: the slice is the newest 150
        # ACTIVE messages (queued/claimed/running/paused/needs_input/
        # user_review/user_answer) newest-first; completed history stays out.
        for i in range(160):
            self.add(
                f"msg_{i:03d}",
                state="queued",
                created_at=f"2026-01-01T00:{i // 60:02d}:{i % 60:02d}Z",
            )
        self.add("msg_done_newest", state="done", created_at="2026-01-02T00:00:00Z")
        self.add("msg_cancelled_newest", state="cancelled", created_at="2026-01-02T00:00:01Z")
        self.conn.commit()
        status, overview = self.get("/api/overview")
        self.assertEqual(status, 200, overview)
        rows = overview["messages"]
        self.assertEqual(len(rows), 150)
        self.assertEqual(rows[0]["id"], "msg_159")
        self.assertEqual(rows[-1]["id"], "msg_010")
        ids = {row["id"] for row in rows}
        self.assertNotIn("msg_000", ids)
        self.assertNotIn("msg_done_newest", ids)
        self.assertNotIn("msg_cancelled_newest", ids)
        self.assertTrue(all(row["state"] == "queued" for row in rows))

    def test_overview_messages_include_every_active_actionable_state(self) -> None:
        for state in ("queued", "claimed", "running", "paused", "needs_input",
                      "user_review", "user_answer"):
            self.add("msg_" + state, state=state, created_at="2026-01-01T00:00:00Z")
        self.add("msg_waiting", state="waiting", created_at="2026-01-01T00:00:01Z")
        self.add("msg_failed", state="failed", created_at="2026-01-01T00:00:02Z")
        self.add("msg_restarted", state="restarted", created_at="2026-01-01T00:00:03Z")
        self.conn.commit()
        status, overview = self.get("/api/overview")
        self.assertEqual(status, 200, overview)
        ids = {row["id"] for row in overview["messages"]}
        self.assertEqual(ids, {
            "msg_queued", "msg_claimed", "msg_running", "msg_paused",
            "msg_needs_input", "msg_user_review", "msg_user_answer",
        })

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


    # -- control plane: queued cancel + run pause/resume ------------------
    def test_cancel_queued_message_endpoint_and_claim_race(self) -> None:
        queued = self.add("msg_queued", state="queued", subject="queued task")
        deferred = self.add(
            "msg_deferred", state="queued", subject="deferred task",
            refs={"defer": {"requested_at": "2026-01-01T00:00:00Z", "reason": "user"}},
        )
        self.conn.execute(
            "UPDATE messages SET not_before = '2999-01-01T00:00:00Z' WHERE id = ?",
            (deferred,),
        )
        running = self.add("msg_running", state="running")
        claimed = self.add("msg_claimed", state="claimed")
        done = self.add("msg_done", state="done", completed_at="2026-01-02T00:00:00Z")
        self.conn.commit()

        status, body = self.post(
            f"/api/messages/{queued}/cancel", {"reason": "cancelled from panel"}
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["state"], "cancelled")
        self.assertFalse(body["already"])
        self.assertEqual(body["reason_code"], "operator")
        row = self.conn.execute(
            "SELECT * FROM messages WHERE id = ?", (queued,)
        ).fetchone()
        self.assertEqual(row["state"], "cancelled")
        self.assertEqual(row["cancel_reason"], "cancelled from panel")
        self.assertEqual(db.loads(row["cancel_detail"], {})["code"], "operator")
        self.assertTrue(
            self.conn.execute(
                "SELECT 1 FROM audit WHERE action = 'message.queued_cancelled' AND target = ?",
                (queued,),
            ).fetchone()
        )
        status, body = self.post(f"/api/messages/{queued}/cancel", {})
        self.assertEqual(status, 200, body)
        self.assertTrue(body["already"])

        # Deferred-but-unstarted counts as queued (not_before in the future);
        # cancel clears the pending defer.
        status, body = self.post(
            f"/api/messages/{deferred}/cancel",
            {"reason_code": "operator", "reason": "cancelled from panel"},
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["state"], "cancelled")
        row = self.conn.execute(
            "SELECT state, not_before FROM messages WHERE id = ?", (deferred,)
        ).fetchone()
        self.assertEqual(row["state"], "cancelled")
        self.assertIsNone(row["not_before"])

        # Non-queued states (including a claim race the supervisor won) are 409.
        for mid in (running, claimed, done):
            status, body = self.post(f"/api/messages/{mid}/cancel", {})
            self.assertEqual(status, 409, body)
            self.assertIn("not queued", body["error"])
        status, body = self.post("/api/messages/msg_unknown/cancel", {})
        self.assertEqual(status, 404, body)

        race = self.add("msg_race_claim", state="queued")
        self.conn.commit()
        claimed_row = inbox.claim(self.conn, "alpha", 600)
        self.assertEqual(claimed_row["id"], race)
        status, body = self.post(f"/api/messages/{race}/cancel", {})
        self.assertEqual(status, 409, body)
        self.assertIn("claimed", body["error"])
        self.assertEqual(
            self.conn.execute(
                "SELECT state FROM messages WHERE id = ?", (race,)
            ).fetchone()["state"],
            "claimed",
        )

        # Cancel wins the race: the supervisor claim cannot pick the row.
        other = self.add("msg_race_cancel", state="queued")
        self.conn.commit()
        status, body = self.post(f"/api/messages/{other}/cancel", {})
        self.assertEqual(status, 200, body)
        self.assertIsNone(inbox.claim(self.conn, "alpha", 600))

        badcode = self.add("msg_badcode", state="queued")
        self.conn.commit()
        status, body = self.post(
            f"/api/messages/{badcode}/cancel", {"reason_code": "bogus"}
        )
        self.assertEqual(status, 400, body)

    def test_pause_resume_endpoints_overview_payloads_and_errors(self) -> None:
        message_id = self.add("msg_pause", state="running", subject="long task")
        now = db.iso()
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, mode, session_id, status,"
            " started_at, heartbeat_at)"
            " VALUES ('run_pause', ?, 'alpha', 'job', 'sess_pause', 'running', ?, ?)",
            (message_id, now, now),
        )
        self.conn.commit()

        status, overview = self.get("/api/overview")
        self.assertEqual(status, 200, overview)
        row = next(item for item in overview["active"] if item["run_id"] == "run_pause")
        self.assertEqual(row["status"], "running")
        self.assertFalse(row["paused"])
        self.assertFalse(row["pausing"])
        self.assertEqual(overview["paused"], [])

        status, body = self.post("/api/runs/run_pause/pause", {})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["state"], "pausing")
        self.assertEqual(body["message_id"], message_id)
        self.assertTrue(body["pausing"])
        self.assertFalse(body["paused"])
        self.assertFalse(body["already"])
        intent = self.conn.execute(
            "SELECT kind, state, requested_at FROM restart_resumes WHERE message_id = ?",
            (message_id,),
        ).fetchone()
        self.assertEqual((intent["kind"], intent["state"]), ("pause", "pending"))
        status, body = self.post("/api/runs/run_pause/pause", {})
        self.assertEqual(status, 200, body)
        self.assertTrue(body["already"])
        self.assertEqual(body["state"], "pausing")
        status, overview = self.get("/api/overview")
        row = next(item for item in overview["active"] if item["run_id"] == "run_pause")
        self.assertFalse(row["paused"])
        self.assertTrue(row["pausing"])

        parked = pause.park(
            self.conn,
            message_id=message_id,
            run_id="run_pause",
            agent="alpha",
            session_id="sess_pause",
            checkpoint={"state": "in_progress", "summary": "halfway"},
            checkpoint_path=str(self.home / "cp.json"),
            reason="operator pause",
            requested_at=intent["requested_at"],
            summary="halfway",
            tokens={},
            exit_code=143,
        )
        self.assertIsNotNone(parked)

        status, overview = self.get("/api/overview")
        self.assertEqual(
            [item["run_id"] for item in overview["paused"]], ["run_pause"]
        )
        row = overview["paused"][0]
        self.assertEqual(row["status"], "paused")
        self.assertTrue(row["paused"])
        self.assertTrue(row["resumable"])
        self.assertIsNotNone(row["paused_at"])
        self.assertEqual(row["message_id"], message_id)
        status, run_payload = self.get("/api/runs/run_pause")
        run = run_payload["run"]
        self.assertEqual(run["status"], "paused")
        self.assertTrue(run["paused"])
        self.assertTrue(run["resumable"])
        self.assertEqual(run["message_state"], "paused")
        status, state = self.get("/api/state")
        row = next(item for item in state["active"] if item["run_id"] == "run_pause")
        self.assertTrue(row["paused"])
        status, message_payload = self.get(f"/api/messages/{message_id}")
        self.assertEqual(message_payload["message"]["state"], "paused")
        self.assertTrue(message_payload["message"]["paused"])
        self.assertTrue(message_payload["runs"][0]["resumable"])
        status, queue = self.get("/api/queue")
        alpha = next(item for item in queue["agents"] if item["name"] == "alpha")
        self.assertEqual(alpha["paused"], 1)
        item = next(i for i in alpha["items"] if i["id"] == message_id)
        self.assertEqual(item["state"], "paused")
        self.assertTrue(item["paused"])
        self.assertEqual(item["run_id"], "run_pause")
        self.assertTrue(queue["capabilities"]["pause_resume"])
        self.assertTrue(queue["capabilities"]["cancel_queued"])

        status, body = self.post("/api/runs/run_pause/pause", {})
        self.assertEqual(status, 200, body)
        self.assertTrue(body["already"])
        self.assertEqual(body["state"], "paused")
        self.assertTrue(body["paused"])
        status, body = self.post(f"/api/messages/{message_id}/cancel", {})
        self.assertEqual(status, 409, body)

        status, body = self.post("/api/runs/run_pause/resume", {})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["state"], "queued")
        self.assertEqual(body["message_state"], "queued")
        self.assertTrue(body["resumed"])
        self.assertFalse(body["already"])
        status, body = self.post("/api/runs/run_pause/resume", {})
        self.assertEqual(status, 200, body)
        self.assertTrue(body["already"])
        status, overview = self.get("/api/overview")
        self.assertEqual(overview["paused"], [])
        status, run_payload = self.get("/api/runs/run_pause")
        self.assertFalse(run_payload["run"]["resumable"])
        self.assertEqual(run_payload["run"]["message_state"], "queued")

        status, body = self.post("/api/runs/run_missing/pause", {})
        self.assertEqual(status, 404, body)
        status, body = self.post("/api/runs/run_missing/resume", {})
        self.assertEqual(status, 404, body)
        self.conn.execute("UPDATE runs SET status = 'completed' WHERE id = 'run_pause'")
        self.conn.execute(
            "UPDATE messages SET state = 'done' WHERE id = ?", (message_id,)
        )
        self.conn.commit()
        status, body = self.post("/api/runs/run_pause/pause", {})
        self.assertEqual(status, 409, body)
        self.assertIn("completed", body["error"])
        status, body = self.post("/api/runs/run_pause/resume", {})
        self.assertEqual(status, 409, body)

    def test_resume_while_pause_pending_cancels_request(self) -> None:
        message_id = self.add("msg_live", state="running", subject="live task")
        now = db.iso()
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, mode, session_id, status,"
            " started_at, heartbeat_at)"
            " VALUES ('run_live', ?, 'alpha', 'job', 'sess_live', 'running', ?, ?)",
            (message_id, now, now),
        )
        self.conn.commit()
        status, body = self.post("/api/runs/run_live/pause", {})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["state"], "pausing")
        status, body = self.post("/api/runs/run_live/resume", {})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["state"], "running")
        self.assertTrue(body["pause_cancelled"])
        self.assertFalse(body["already"])
        status, overview = self.get("/api/overview")
        row = next(item for item in overview["active"] if item["run_id"] == "run_live")
        self.assertFalse(row["pausing"])
        self.assertEqual(
            self.conn.execute(
                "SELECT state FROM restart_resumes WHERE message_id = ?", (message_id,)
            ).fetchone()["state"],
            "resumed",
        )


if __name__ == "__main__":
    unittest.main()
