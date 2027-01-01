"""GET /api/queue contract tests: per-agent counts, items, cap and auth.

Run with:  python3 -m unittest discover -s system/tests -v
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

from agentsctl import db, inbox, metrics, web  # noqa: E402
from system.tests.web_peers import LanPeer  # noqa: E402
from agentsctl.config import Org, Settings  # noqa: E402
from agentsctl.models import Envelope  # noqa: E402

AGENTS = {
    "alpha": {"role": "Alpha role"},
    "beta": {"role": "Beta role"},
    "idle": {"role": "Idle role"},
}


class WebQueueTests(unittest.TestCase):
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
        self.agents = [(agent.name, agent.role) for agent in self.org.agents.values()]
        for name, info in AGENTS.items():
            self.conn.execute(
                "INSERT OR REPLACE INTO agents (name, role, state, updated_at) VALUES (?, ?, 'idle', ?)",
                (name, info["role"], db.iso()),
            )
        self._servers: list[ThreadingHTTPServer] = []
        self._opener = build_opener(ProxyHandler({}))

    def tearDown(self) -> None:
        for httpd in self._servers:
            httpd.shutdown()
            httpd.server_close()
        self.conn.close()
        self._tmp.cleanup()

    # -- helpers ---------------------------------------------------------
    def enqueue(self, to: str, subject: str, created_at: str | None = None, **extra) -> str:
        payload = {
            "to": to,
            "from": "human",
            "type": "task",
            "subject": subject,
            "body": "details",
        }
        payload.update(extra)
        message_id = inbox.enqueue(
            self.conn, Envelope.from_dict(payload), self.mailbox, list(self.org.agents)
        )
        if created_at is not None:
            self.conn.execute(
                "UPDATE messages SET created_at = ? WHERE id = ?", (created_at, message_id)
            )
        return message_id

    def snapshot(self, limit: int = 20) -> dict:
        return web.queue_snapshot(self.conn, self.agents, 6, limit)

    @staticmethod
    def by_name(snapshot: dict) -> dict:
        return {agent["name"]: agent for agent in snapshot["agents"]}

    def serve(self, token: str | None = None, *, lan: bool = False) -> str:
        env = {"AGENTS_WEB_TOKEN": token} if token else {}
        settings = Settings(home=self.home, file_env={}, env=env)
        bases = (LanPeer, web.Handler) if lan else (web.Handler,)
        bound = type("BoundHandler", bases, {"settings": settings, "org": self.org})
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), bound)
        httpd.daemon_threads = True
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self._servers.append(httpd)
        return f"http://127.0.0.1:{httpd.server_address[1]}"

    def get(self, url: str, token: str | None = None):
        request = Request(url, headers={"X-Agents-Token": token} if token else {})
        return self._opener.open(request, timeout=5)

    # -- payload shape ---------------------------------------------------
    def test_metrics_payload_is_additive(self) -> None:
        message_id = self.enqueue("alpha", "attributed work", project="demo")
        now = db.iso()
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, status, tokens_json, started_at, ended_at) "
            "VALUES ('run_api', ?, 'alpha', 'completed', ?, ?, ?)",
            (message_id, json.dumps({"inputTokens": 7, "outputTokens": 2}), now, now),
        )
        base = self.serve()
        payload = json.loads(self.get(base + "/api/metrics?days=7").read())

        # Pre-existing contract keys are unchanged.
        for key in (
            "generated_at", "window_days", "since", "messages", "queued", "running",
            "oldest_queued_seconds", "runs", "failures", "tokens", "models",
            "context", "tool_output", "nano_aiu", "cancellations", "agents", "daily",
        ):
            self.assertIn(key, payload)
        self.assertEqual(payload["tokens"]["input"], 7)
        self.assertEqual(
            set(payload["tokens"]),
            {"input", "output", "cache_read", "cache_write", "reasoning", "input_cache_miss", "total"},
        )

        # New attribution keys are present and consistent.
        projects = {item["project"]: item for item in payload["projects"]}
        self.assertEqual(projects["demo"]["runs"], 1)
        self.assertEqual(projects["demo"]["tokens"]["input"], 7)
        self.assertIn("est_usd", projects["demo"])
        self.assertEqual(payload["tasks"][0]["message_id"], message_id)
        self.assertEqual(payload["durations"]["overall"]["runs"], 1)
        self.assertEqual(payload["durations"]["by_agent"]["alpha"]["p50_seconds"], 0.0)

    def test_project_est_usd_sums_to_global_estimate(self) -> None:
        demo = self.enqueue("alpha", "demo work", project="demo")
        other = self.enqueue("beta", "other work", project="other")
        now = db.iso()
        for run_id, message_id, agent, tokens in (
            ("run_demo", demo, "alpha", {"inputTokens": 1_000_000}),
            ("run_other", other, "beta", {"outputTokens": 1_000_000}),
        ):
            self.conn.execute(
                "INSERT INTO runs(id, message_id, agent, status, tokens_json,"
                " started_at, ended_at) VALUES (?, ?, ?, 'completed', ?, ?, ?)",
                (run_id, message_id, agent, json.dumps(tokens), now, now),
            )
        base = self.serve()
        payload = json.loads(self.get(base + "/api/metrics?days=7").read())

        projects = {item["project"]: item for item in payload["projects"]}
        expected_demo = metrics.usage_cost(
            {"inputTokens": 1_000_000}, basis=metrics.cost_basis(now)
        )["usd"]
        expected_other = metrics.usage_cost(
            {"outputTokens": 1_000_000}, basis=metrics.cost_basis(now)
        )["usd"]
        self.assertAlmostEqual(projects["demo"]["est_usd"], expected_demo, places=4)
        self.assertAlmostEqual(projects["other"]["est_usd"], expected_other, places=4)
        self.assertGreater(projects["demo"]["est_usd"], 0.0)
        self.assertGreater(projects["other"]["est_usd"], 0.0)
        self.assertAlmostEqual(
            sum(item["est_usd"] for item in payload["projects"]),
            payload["cost"]["est_usd"],
            places=4,
        )

    def test_envelope_has_contract_keys(self) -> None:
        snapshot = self.snapshot()
        self.assertEqual(set(snapshot), {"ts", "capacity", "defer", "capabilities", "agents"})
        self.assertTrue(snapshot["defer"])
        self.assertTrue(snapshot["capabilities"]["defer"])
        self.assertEqual(snapshot["capacity"], 6)
        self.assertTrue(snapshot["ts"])
        for agent in snapshot["agents"]:
            self.assertEqual(
                set(agent),
                {
                    "name",
                    "role",
                    "state",
                    "limit",
                    "running",
                    "paused",
                    "queued",
                    "needs_input",
                    "user_review",
                    "user_answer",
                    "dead",
                    "items",
                },
            )
            for item in agent["items"]:
                self.assertEqual(
                    set(item),
                    {"id", "subject", "state", "type", "priority", "project", "created_at"},
                )

    def test_queue_item_exposes_run_timing_for_review_rows(self) -> None:
        reviewed = self.enqueue("alpha", "review report")
        self.conn.execute(
            "UPDATE messages SET state = 'user_review', completed_at = ? WHERE id = ?",
            ("2026-12-24T12:06:30Z", reviewed),
        )
        self.conn.execute(
            "INSERT INTO runs (id, message_id, agent, status, started_at, ended_at)"
            " VALUES ('run-review', ?, 'alpha', 'completed', ?, ?)",
            (reviewed, "2026-12-24T12:00:00Z", "2026-12-24T12:02:00Z"),
        )
        self.conn.execute(
            "INSERT INTO runs (id, message_id, agent, status, started_at, ended_at)"
            " VALUES ('run-review-new', ?, 'alpha', 'completed', ?, ?)",
            (reviewed, "2026-12-24T12:05:00Z", "2026-12-24T12:06:00Z"),
        )
        self.conn.commit()
        item = self.by_name(self.snapshot())["alpha"]["items"][0]
        self.assertEqual(item["run_id"], "run-review-new")
        self.assertEqual(item["run_started_at"], "2026-12-24T12:05:00Z")
        self.assertEqual(item["run_ended_at"], "2026-12-24T12:06:00Z")
        self.assertEqual(item["duration_seconds"], 60.0)

    def test_multiple_agents_get_only_their_own_items(self) -> None:
        first = self.enqueue("alpha", "alpha one", "2026-11-19T00:00:01Z")
        second = self.enqueue("beta", "beta one", "2026-11-19T00:00:02Z")
        agents = self.by_name(self.snapshot())
        self.assertEqual([item["id"] for item in agents["alpha"]["items"]], [first])
        self.assertEqual([item["id"] for item in agents["beta"]["items"]], [second])
        self.assertEqual(agents["alpha"]["queued"], 1)
        self.assertEqual(agents["beta"]["queued"], 1)
        self.assertEqual(agents["idle"]["queued"], 0)

    def test_empty_agent_is_present_with_zero_counts(self) -> None:
        agents = self.by_name(self.snapshot())
        idle = agents["idle"]
        self.assertEqual(idle["role"], "Idle role")
        self.assertEqual(idle["items"], [])
        self.assertEqual(
            [idle[key] for key in ("running", "queued", "needs_input", "dead")], [0, 0, 0, 0]
        )

    def test_items_are_capped_but_counts_stay_true(self) -> None:
        for index in range(25):
            self.enqueue("alpha", f"msg {index:02d}", f"2026-11-19T00:00:{index:02d}Z")
        agent = self.by_name(self.snapshot(limit=20))["alpha"]
        self.assertEqual(len(agent["items"]), 20)
        self.assertEqual(agent["queued"], 25)
        self.assertEqual(agent["items"][0]["subject"], "msg 00")
        self.assertEqual(agent["items"][-1]["subject"], "msg 19")

        small = self.by_name(self.snapshot(limit=3))["alpha"]
        self.assertEqual(len(small["items"]), 3)
        self.assertEqual(small["queued"], 25)

    def test_items_are_oldest_first_across_completion_order(self) -> None:
        newest = self.enqueue("alpha", "newest", "2026-11-19T00:00:03Z")
        oldest = self.enqueue("alpha", "oldest", "2026-11-19T00:00:01Z")
        middle = self.enqueue("alpha", "middle", "2026-11-19T00:00:02Z")
        items = self.by_name(self.snapshot())["alpha"]["items"]
        self.assertEqual([item["id"] for item in items], [oldest, middle, newest])

    def test_states_are_counted_and_only_live_states_listed(self) -> None:
        self.enqueue("alpha", "queued one")
        running = self.enqueue("alpha", "running one")
        waiting = self.enqueue("alpha", "waiting one")
        dead = self.enqueue("alpha", "dead one")
        delivered = self.enqueue("alpha", "delivered one")
        for message_id, state in (
            (running, "running"),
            (waiting, "needs_input"),
            (dead, "dead"),
            (delivered, "delivered"),
        ):
            self.conn.execute("UPDATE messages SET state = ? WHERE id = ?", (state, message_id))
        self.conn.execute("UPDATE agents SET state = 'running' WHERE name = 'alpha'")
        agent = self.by_name(self.snapshot())["alpha"]
        self.assertEqual(agent["state"], "running")
        self.assertEqual(agent["running"], 1)
        self.assertEqual(agent["queued"], 1)
        self.assertEqual(agent["needs_input"], 1)
        self.assertEqual(agent["dead"], 1)
        listed = {item["id"] for item in agent["items"]}
        self.assertNotIn(delivered, listed)
        self.assertEqual(len(listed), 4)

    def test_route_exposes_status_counts_for_header_chips(self) -> None:
        # The page-header strip sums these per-agent counts into queued,
        # running, review (user_review), needs-input and dead chips; all three
        # attention states must ride the /api/queue contract, not just DB rows.
        queued = self.enqueue("alpha", "headline queue")
        review = self.enqueue("alpha", "review report")
        needs = self.enqueue("beta", "answer needed")
        dead = self.enqueue("beta", "dead one")
        for message_id, state in (
            (queued, "queued"),
            (review, "user_review"),
            (needs, "needs_input"),
            (dead, "dead"),
        ):
            self.conn.execute("UPDATE messages SET state = ? WHERE id = ?", (state, message_id))
        with self.get(f"{self.serve()}/api/queue") as response:
            self.assertEqual(response.status, 200)
            agents = self.by_name(json.load(response))
        counts = ("queued", "running", "user_review", "needs_input", "dead")
        self.assertEqual({key: agents["alpha"][key] for key in counts},
                         {"queued": 1, "running": 0, "user_review": 1,
                          "needs_input": 0, "dead": 0})
        self.assertEqual({key: agents["beta"][key] for key in counts},
                         {"queued": 0, "running": 0, "user_review": 0,
                          "needs_input": 1, "dead": 1})
        self.assertEqual({item["state"] for item in agents["alpha"]["items"]},
                         {"queued", "user_review"})
        self.assertEqual({item["state"] for item in agents["beta"]["items"]},
                         {"needs_input", "dead"})

    def test_limit_is_per_agent_not_global(self) -> None:
        for index in range(3):
            self.enqueue("alpha", f"a{index}")
            self.enqueue("beta", f"b{index}")
        agents = self.by_name(self.snapshot(limit=2))
        self.assertEqual(len(agents["alpha"]["items"]), 2)
        self.assertEqual(len(agents["beta"]["items"]), 2)
        self.assertEqual(agents["alpha"]["queued"], 3)
        self.assertEqual(agents["beta"]["queued"], 3)

    # -- HTTP route ------------------------------------------------------
    def test_route_serves_queue_json(self) -> None:
        self.enqueue("alpha", "over the wire")
        with self.get(f"{self.serve()}/api/queue?limit=5") as response:
            self.assertEqual(response.status, 200)
            payload = json.load(response)
        self.assertEqual(set(payload), {"ts", "capacity", "defer", "capabilities", "agents"})
        names = {agent["name"] for agent in payload["agents"]}
        self.assertEqual(names, set(AGENTS))

    def test_route_clamps_limit(self) -> None:
        for index in range(30):
            self.enqueue("alpha", f"msg {index:02d}")
        base = self.serve()
        with self.get(f"{base}/api/queue?limit=0") as response:
            self.assertEqual(len(self.by_name(json.load(response))["alpha"]["items"]), 1)
        with self.get(f"{base}/api/queue?limit=500") as response:
            self.assertEqual(len(self.by_name(json.load(response))["alpha"]["items"]), 30)

    def test_token_auth_still_guards_queue(self) -> None:
        base = self.serve(token="s3cret", lan=True)
        with self.assertRaises(HTTPError) as denied:
            self.get(f"{base}/api/queue")
        self.assertEqual(denied.exception.code, 401)
        with self.get(f"{base}/api/queue", token="s3cret") as response:
            self.assertEqual(response.status, 200)


if __name__ == "__main__":
    unittest.main()
