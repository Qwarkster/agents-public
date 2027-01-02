"""Core tests: envelope, inbox semantics, scheduling, argv and prompt contracts.

Run with:  python3 -m unittest discover -s system/tests -v
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import types
import unittest
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

# Tests build throwaway homes. On a live host the ambient environment carries
# AGENTS_* overrides (AGENTS_ORG_CONFIG names the real registry, AGENTS_LOCATION
# the real site), and CLI entry points re-read them, so a fixture would write
# over the running org's config instead of its own. Drop them before any test
# runs; tests inject the overrides they need explicitly. The opt-in switch for
# network tests is the one exception: it is a test-runner flag, not a fixture.
_KEEP_AMBIENT = {"AGENTS_NETWORK_TESTS"}
for _ambient in [key for key in os.environ if key.startswith("AGENTS_") and key not in _KEEP_AMBIENT]:
    del os.environ[_ambient]

import netguard  # noqa: E402

# Default runs are offline; network tests are opt-in via AGENTS_NETWORK_TESTS=1.
netguard.install()


def recent_iso(hours: int = 1) -> str:
    """A UTC stamp inside any rolling window the code under test reads."""
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")

from agentsctl import acp, acp_pool, artifacts, attachments as attachments_mod, backlog, backup, body_trim, canary_slot, checkout_guard, cleanup, cli, db, gc, email_intake, gates, inbox, location, memory, metrics, notifier, outbox, project, project_scope, prompts, replay, restart, retention, routing, runlog, runner, scheduler, update as update_mod, worktree  # noqa: E402
from agentsctl.supervisor import Supervisor  # noqa: E402
from agentsctl.config import AgentConfig, ConfigError, LocationWindow, Org, ProjectConfig, ProviderOverride, Settings, office_registry_drift, profile_frontmatter_issue, update_json_atomic, write_json_atomic  # noqa: E402
from agentsctl import providers  # noqa: E402
from agentsctl import context_budget  # noqa: E402
from agentsctl.context_budget import ContextBudget  # noqa: E402
from agentsctl.models import AgentResult, Envelope, ValidationError  # noqa: E402


class OrgTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        patcher = mock.patch.object(
            canary_slot, "utcnow",
            return_value=datetime(2026, 12, 31, 19, 20, tzinfo=timezone.utc),
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.mailbox = inbox.Mailbox(self.settings.mail_dir)
        self.agent = AgentConfig(name="main", role="Chief of Staff")
        self.org = Org(
            agents={"main": self.agent},
            projects={},
            schedules=[],
            defaults={},
            source=self.home / "system" / "config" / "org.json",
        )

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def enqueue(self, **overrides) -> str:
        payload = {
            "to": "main",
            "from": "human",
            "type": "task",
            "subject": "do a thing",
            "body": "details",
            "idempotency_key": overrides.pop("idempotency_key", None),
        }
        payload.update(overrides)
        return inbox.enqueue(self.conn, Envelope.from_dict(payload), self.mailbox, ["main"])

    def message_row(self, message_id: str):
        return self.conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()


class NetworkGuardTests(unittest.TestCase):
    """A default run must never wait on the network."""

    @unittest.skipIf(netguard.NETWORK_TESTS_ENABLED, "network tests enabled")
    def test_non_loopback_connect_fails_immediately(self) -> None:
        with self.assertRaises(OSError) as caught:
            socket.create_connection(("203.0.113.1", 25), timeout=10)
        self.assertIn("AGENTS_NETWORK_TESTS", str(caught.exception))

    def test_connection_timeout_is_bounded(self) -> None:
        self.assertLessEqual(netguard.NETWORK_TIMEOUT, 10)


class AgentProfileTests(unittest.TestCase):
    def test_profiles_have_well_formed_frontmatter(self) -> None:
        root = Path(__file__).resolve().parents[2]
        profiles = sorted(root.glob("agents/*/.github/agents/*.agent.md"))
        self.assertTrue(profiles)
        for path in profiles:
            self.assertIsNone(profile_frontmatter_issue(path), str(path))

    def test_unquoted_colon_in_description_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bad.agent.md"
            path.write_text("---\nname: bad\ndescription: owner: worker\n---\n", encoding="utf-8")
            self.assertIn("quote the description", profile_frontmatter_issue(path) or "")


class SupervisorConfigReloadTests(OrgTestCase):
    def _write_org(self, agents: dict) -> Path:
        path = self.home / "system" / "config" / "org.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"agents": agents, "projects": {}, "schedules": []}), encoding="utf-8")
        return path

    @staticmethod
    def _touch(path: Path) -> None:
        later = time.time() + 5
        os.utime(path, (later, later))

    def test_reload_picks_up_new_agent_without_restart(self) -> None:
        path = self._write_org({"main": {"role": "Chief of Staff"}})
        supervisor = Supervisor(self.settings, self.org)
        try:
            conn = supervisor.bootstrap()
            self.assertEqual(["main"], list(supervisor.org.agents))
            path.write_text(
                json.dumps(
                    {
                        "agents": {
                            "main": {"role": "Chief of Staff"},
                            "ops": {"role": "Org infrastructure engineer"},
                        },
                        "projects": {},
                        "schedules": [],
                    }
                ),
                encoding="utf-8",
            )
            self._touch(path)
            self.assertTrue(supervisor.reload_org_if_changed(conn))
            self.assertIn("ops", supervisor.org.agents)
            self.assertIsNotNone(
                conn.execute("SELECT name FROM agents WHERE name = 'ops'").fetchone()
            )
            envelope = Envelope.from_dict({"to": "ops", "type": "task", "subject": "queued direct"})
            inbox.enqueue(conn, envelope, self.mailbox, list(supervisor.org.agents))
            self.assertIsNotNone(inbox.claim(conn, "ops", self.settings.lease_seconds))
        finally:
            supervisor.close()

    def test_reload_reseeds_with_the_location_window(self) -> None:
        path = self._write_org({"main": {"role": "Chief of Staff"}})
        supervisor = Supervisor(self.settings, self.org)
        try:
            conn = supervisor.bootstrap()
            supervisor.location_name = "office"
            path.write_text(
                json.dumps(
                    {
                        "agents": {"main": {"role": "Chief of Staff"}},
                        "projects": {},
                        "locations": {
                            "office": {
                                "window": {
                                    "days": ["mon", "tue", "wed", "thu", "fri"],
                                    "start": "08:00",
                                    "end": "18:00",
                                    "tz": "America/New_York",
                                }
                            }
                        },
                        "schedules": [
                            {"id": "sched_tick", "agent": "main", "every": "20m", "subject": "tick"}
                        ],
                    }
                ),
                encoding="utf-8",
            )
            self._touch(path)
            # Friday 18:01 in New York. A reload must re-arm with the window;
            # seeding without the site would arm the tick for 23:21Z tonight.
            friday_closed = datetime(2026, 11, 20, 23, 1, tzinfo=timezone.utc)
            with mock.patch("agentsctl.scheduler.db.utcnow", return_value=friday_closed):
                self.assertTrue(supervisor.reload_org_if_changed(conn))
            self.assertEqual(
                conn.execute(
                    "SELECT next_run FROM schedules WHERE id = 'sched_tick'"
                ).fetchone()["next_run"],
                "2026-11-23T13:00:00Z",  # Monday 08:00 America/New_York
            )
        finally:
            supervisor.close()

    def test_invalid_reload_keeps_last_good_org(self) -> None:
        path = self._write_org({"main": {"role": "Chief of Staff"}})
        supervisor = Supervisor(self.settings, self.org)
        try:
            conn = supervisor.bootstrap()
            path.write_text("{not json", encoding="utf-8")
            self._touch(path)
            self.assertFalse(supervisor.reload_org_if_changed(conn))
            self.assertEqual(["main"], list(supervisor.org.agents))
        finally:
            supervisor.close()

    def test_shrinking_reload_snapshots_the_previous_config(self) -> None:
        path = self._write_org(
            {
                "main": {"role": "Chief of Staff"},
                "ops": {"role": "Org infrastructure engineer"},
                "pm": {"role": "Project manager"},
            }
        )
        before = path.read_text(encoding="utf-8")
        supervisor = Supervisor(self.settings, Org.load(path))
        try:
            conn = supervisor.bootstrap()
            path.write_text(
                json.dumps(
                    {
                        "agents": {"main": {"role": "Chief of Staff"}},
                        "projects": {},
                        "schedules": [],
                    }
                ),
                encoding="utf-8",
            )
            self._touch(path)
            stderr = io.StringIO()
            with mock.patch("sys.stderr", stderr):
                self.assertTrue(supervisor.reload_org_if_changed(conn))
            (backup,) = sorted(path.parent.glob("org.json.pre-shrink-*"))
            self.assertEqual(before, backup.read_text(encoding="utf-8"))
            self.assertEqual(0o600, backup.stat().st_mode & 0o777)
            self.assertIn("error: org config reload would drop agents (3 -> 1)", stderr.getvalue())
            self.assertIn("removing ops,pm", stderr.getvalue())
            shrunk = conn.execute(
                "SELECT detail_json FROM audit WHERE action = 'org.reload.shrunk'"
            ).fetchone()
            self.assertIsNotNone(shrunk)
            self.assertEqual(str(backup), json.loads(shrunk["detail_json"])["backup"])
            reload_row = conn.execute(
                "SELECT detail_json FROM audit WHERE action = 'org.reload'"
            ).fetchone()
            self.assertEqual(
                str(backup), json.loads(reload_row["detail_json"])["pre_shrink_backup"]
            )
            self.assertEqual(["main"], list(supervisor.org.agents))
        finally:
            supervisor.close()

    def test_unchanged_config_is_not_reloaded(self) -> None:
        self._write_org({"main": {"role": "Chief of Staff"}})
        supervisor = Supervisor(self.settings, self.org)
        try:
            conn = supervisor.bootstrap()
            self.assertFalse(supervisor.reload_org_if_changed(conn))
        finally:
            supervisor.close()

    def test_reload_picks_up_a_schedule_store_change(self) -> None:
        path = self._write_org({"main": {"role": "Chief of Staff"}})
        store = path.with_name("schedules.json")
        store.write_text(json.dumps([]), encoding="utf-8")
        supervisor = Supervisor(self.settings, self.org)
        try:
            conn = supervisor.bootstrap()
            self.assertEqual(
                conn.execute("SELECT COUNT(*) AS n FROM schedules WHERE enabled = 1").fetchone()["n"],
                0,
            )
            store.write_text(
                json.dumps(
                    [
                        {
                            "id": "sched_store_tick",
                            "agent": "main",
                            "every": "20m",
                            "subject": "tick",
                        }
                    ]
                ),
                encoding="utf-8",
            )
            self._touch(store)
            self.assertTrue(supervisor.reload_org_if_changed(conn))
            self.assertEqual(
                [spec.get("id") for spec in supervisor.org.schedules],
                ["sched_store_tick"],
            )
            self.assertIsNotNone(
                conn.execute(
                    "SELECT id FROM schedules WHERE id = 'sched_store_tick'"
                ).fetchone()
            )
        finally:
            supervisor.close()

    def test_growing_reload_writes_no_snapshot(self) -> None:
        path = self._write_org({"main": {"role": "Chief of Staff"}})
        supervisor = Supervisor(self.settings, self.org)
        try:
            conn = supervisor.bootstrap()
            path.write_text(
                json.dumps(
                    {
                        "agents": {
                            "main": {"role": "Chief of Staff"},
                            "ops": {"role": "Org infrastructure engineer"},
                        },
                        "projects": {},
                        "schedules": [],
                    }
                ),
                encoding="utf-8",
            )
            self._touch(path)
            self.assertTrue(supervisor.reload_org_if_changed(conn))
            self.assertEqual([], list(path.parent.glob("org.json.pre-shrink-*")))
        finally:
            supervisor.close()


class SupervisorConcurrencyTests(OrgTestCase):
    def test_dispatch_uses_all_parallel_slots(self) -> None:
        names = ["alpha", "beta", "gamma", "delta", "epsilon", "zeta"]
        org = Org(
            agents={name: AgentConfig(name=name) for name in names},
            projects={},
            schedules=[],
            defaults={},
            source=self.home / "system" / "config" / "org.json",
        )
        settings = Settings(home=self.home, file_env={"AGENTS_MAX_PARALLEL": "6"}, env={})
        # Manual cap 100% for this test: full normal capacity is the point.
        settings.ensure_dirs()
        (settings.runtime_dir / "low_power.json").write_text(
            '{"percentage": 100}', encoding="utf-8"
        )
        supervisor = Supervisor(settings, org)
        release = threading.Event()
        try:
            conn = supervisor.bootstrap()
            for name in names:
                envelope = Envelope.from_dict({"to": name, "type": "task", "subject": name})
                inbox.enqueue(conn, envelope, self.mailbox, names)

            def hold(_message_id: str):
                release.wait(5)
                return mock.Mock(status="completed", message_state="done", run_id="test")

            with mock.patch.object(supervisor, "_run_one", side_effect=hold):
                self.assertEqual(6, supervisor.dispatch(conn))
                self.assertEqual(6, supervisor._active)
            release.set()
            supervisor._wait_idle()
            self.assertEqual(0, supervisor._active)
        finally:
            release.set()
            supervisor.close()

    def test_freed_slot_goes_to_least_recently_served_agent(self) -> None:
        """A starving queued agent must get a freed slot, not config order.

        Regression: with the global cap saturated by the earliest agents in
        ``org.json``, ``dispatch`` walked the static order every tick and
        reviewer's queued deviation items never got a slot (reviewer idle,
        N queued, 0 running) while main/ops re-claimed every release.
        """
        names = ["main", "ops", "reviewer"]
        org = Org(
            agents={name: AgentConfig(name=name) for name in names},
            projects={},
            schedules=[],
            defaults={},
            source=self.home / "system" / "config" / "org.json",
        )
        settings = Settings(home=self.home, file_env={"AGENTS_MAX_PARALLEL": "2"}, env={})
        settings.ensure_dirs()
        (settings.runtime_dir / "low_power.json").write_text(
            '{"percentage": 100}', encoding="utf-8"
        )
        supervisor = Supervisor(settings, org)
        release = threading.Event()
        try:
            conn = supervisor.bootstrap()
            ids = {}
            for name in names:
                envelope = Envelope.from_dict({"to": name, "type": "task", "subject": name})
                ids[name] = inbox.enqueue(conn, envelope, self.mailbox, [name])

            # main and ops hold both slots; reviewer has never been served.
            with supervisor._lock:
                supervisor._active = 2
                supervisor._busy.update({"main", "ops"})
                supervisor._serve_seq = 2
                supervisor._last_served = {"main": 1, "ops": 2}

            def hold(_message_id: str):
                release.wait(5)
                return mock.Mock(status="completed", message_state="done", run_id="test")

            with mock.patch.object(supervisor, "_run_one", side_effect=hold):
                with supervisor._lock:
                    supervisor._busy.discard("ops")
                    supervisor._active = 1
                self.assertEqual(1, supervisor.dispatch(conn))
                self.assertIn("reviewer", supervisor._busy)
            state = self.message_row(ids["reviewer"])["state"]
            self.assertEqual("claimed", state)
        finally:
            release.set()
            supervisor.close()

    def test_longest_queue_wins_freed_slot(self) -> None:
        """With 4+ agents queued, a freed slot goes to the deepest queue."""
        names = ["alpha", "beta", "gamma", "delta"]
        counts = {"alpha": 1, "beta": 1, "gamma": 1, "delta": 3}
        org = Org(
            agents={name: AgentConfig(name=name) for name in names},
            projects={},
            schedules=[],
            defaults={},
            source=self.home / "system" / "config" / "org.json",
        )
        settings = Settings(home=self.home, file_env={"AGENTS_MAX_PARALLEL": "1"}, env={})
        settings.ensure_dirs()
        (settings.runtime_dir / "low_power.json").write_text(
            '{"percentage": 100}', encoding="utf-8"
        )
        supervisor = Supervisor(settings, org)
        release = threading.Event()
        try:
            conn = supervisor.bootstrap()
            ids = {}
            for name in names:
                ids[name] = []
                for i in range(counts[name]):
                    envelope = Envelope.from_dict(
                        {"to": name, "type": "task", "subject": f"{name}-{i}"}
                    )
                    ids[name].append(inbox.enqueue(conn, envelope, self.mailbox, [name]))

            def hold(_message_id: str):
                release.wait(5)
                return mock.Mock(status="completed", message_state="done", run_id="test")

            with mock.patch.object(supervisor, "_run_one", side_effect=hold):
                self.assertEqual(1, supervisor.dispatch(conn))
                self.assertIn("delta", supervisor._busy)
            delta_states = [self.message_row(mid)["state"] for mid in ids["delta"]]
            self.assertEqual(1, delta_states.count("claimed"))
            for name in ("alpha", "beta", "gamma"):
                self.assertEqual("queued", self.message_row(ids[name][0])["state"])
        finally:
            release.set()
            supervisor.close()

    def test_equal_depths_rotate_least_recently_served(self) -> None:
        """Equal depth keeps LRU order, config order breaking ties."""
        names = ["alpha", "beta", "gamma", "delta"]
        org = Org(
            agents={name: AgentConfig(name=name) for name in names},
            projects={},
            schedules=[],
            defaults={},
            source=self.home / "system" / "config" / "org.json",
        )
        settings = Settings(home=self.home, file_env={"AGENTS_MAX_PARALLEL": "1"}, env={})
        settings.ensure_dirs()
        (settings.runtime_dir / "low_power.json").write_text(
            '{"percentage": 100}', encoding="utf-8"
        )
        supervisor = Supervisor(settings, org)
        release = threading.Event()
        try:
            conn = supervisor.bootstrap()
            ids = {}
            for name in names:
                envelope = Envelope.from_dict({"to": name, "type": "task", "subject": name})
                ids[name] = inbox.enqueue(conn, envelope, self.mailbox, [name])
            with supervisor._lock:
                supervisor._serve_seq = 4
                supervisor._last_served = {"alpha": 4, "beta": 3, "gamma": 2, "delta": 1}

            order = [agent.name for agent in supervisor._dispatch_order(conn)]
            self.assertEqual(["delta", "gamma", "beta", "alpha"], order)

            def hold(_message_id: str):
                release.wait(5)
                return mock.Mock(status="completed", message_state="done", run_id="test")

            with mock.patch.object(supervisor, "_run_one", side_effect=hold):
                self.assertEqual(1, supervisor.dispatch(conn))
                self.assertIn("delta", supervisor._busy)
            self.assertEqual("claimed", self.message_row(ids["delta"])["state"])
        finally:
            release.set()
            supervisor.close()

    def test_busy_agent_skipped_despite_deepest_queue(self) -> None:
        """A busy agent with the deepest queue does not consume a freed slot."""
        names = ["alpha", "beta", "gamma", "delta"]
        counts = {"alpha": 1, "beta": 1, "gamma": 2, "delta": 5}
        org = Org(
            agents={name: AgentConfig(name=name) for name in names},
            projects={},
            schedules=[],
            defaults={},
            source=self.home / "system" / "config" / "org.json",
        )
        settings = Settings(home=self.home, file_env={"AGENTS_MAX_PARALLEL": "2"}, env={})
        settings.ensure_dirs()
        (settings.runtime_dir / "low_power.json").write_text(
            '{"percentage": 100}', encoding="utf-8"
        )
        supervisor = Supervisor(settings, org)
        release = threading.Event()
        try:
            conn = supervisor.bootstrap()
            ids = {}
            for name in names:
                ids[name] = []
                for i in range(counts[name]):
                    envelope = Envelope.from_dict(
                        {"to": name, "type": "task", "subject": f"{name}-{i}"}
                    )
                    ids[name].append(inbox.enqueue(conn, envelope, self.mailbox, [name]))
            with supervisor._lock:
                supervisor._busy.add("delta")
                supervisor._active = 1

            def hold(_message_id: str):
                release.wait(5)
                return mock.Mock(status="completed", message_state="done", run_id="test")

            with mock.patch.object(supervisor, "_run_one", side_effect=hold):
                self.assertEqual(1, supervisor.dispatch(conn))
                self.assertIn("gamma", supervisor._busy)
            self.assertEqual(
                ["queued"] * counts["delta"],
                [self.message_row(mid)["state"] for mid in ids["delta"]],
            )
        finally:
            release.set()
            supervisor.close()

    def _intake_supervisor(self, names, parallel="1"):
        org = Org(
            agents={name: AgentConfig(name=name) for name in names},
            projects={},
            schedules=[],
            defaults={},
            source=self.home / "system" / "config" / "org.json",
        )
        settings = Settings(
            home=self.home, file_env={"AGENTS_MAX_PARALLEL": parallel}, env={}
        )
        settings.ensure_dirs()
        (settings.runtime_dir / "low_power.json").write_text(
            '{"percentage": 100}', encoding="utf-8"
        )
        return Supervisor(settings, org)

    def _enqueue_many(self, conn, counts):
        ids = {}
        for name, count in counts.items():
            ids[name] = []
            for i in range(count):
                envelope = Envelope.from_dict(
                    {"to": name, "type": "task", "subject": f"{name}-{i}"}
                )
                ids[name].append(inbox.enqueue(conn, envelope, self.mailbox, [name]))
        return ids

    def test_main_intake_preempts_deeper_queue(self) -> None:
        """One queued intake message puts main first ahead of a depth-5 agent."""
        supervisor = self._intake_supervisor(["main", "alpha", "delta"])
        release = threading.Event()
        try:
            conn = supervisor.bootstrap()
            ids = self._enqueue_many(conn, {"main": 1, "alpha": 1, "delta": 5})
            order = [agent.name for agent in supervisor._dispatch_order(conn)]
            self.assertEqual("main", order[0])

            def hold(_message_id: str):
                release.wait(5)
                return mock.Mock(status="completed", message_state="done", run_id="test")

            with mock.patch.object(supervisor, "_run_one", side_effect=hold):
                self.assertEqual(1, supervisor.dispatch(conn))
                self.assertIn("main", supervisor._busy)
            self.assertEqual("claimed", self.message_row(ids["main"][0])["state"])
            self.assertEqual(
                ["queued"] * 5,
                [self.message_row(mid)["state"] for mid in ids["delta"]],
            )
        finally:
            release.set()
            supervisor.close()

    def test_busy_main_does_not_block_deepest_queue(self) -> None:
        """A busy main with claimable work still yields the slot to the deepest queue."""
        supervisor = self._intake_supervisor(["main", "delta"], parallel="2")
        release = threading.Event()
        try:
            conn = supervisor.bootstrap()
            ids = self._enqueue_many(conn, {"main": 1, "delta": 5})
            with supervisor._lock:
                supervisor._busy.add("main")
                supervisor._active = 1
            order = [agent.name for agent in supervisor._dispatch_order(conn)]
            self.assertEqual("delta", order[0])

            def hold(_message_id: str):
                release.wait(5)
                return mock.Mock(status="completed", message_state="done", run_id="test")

            with mock.patch.object(supervisor, "_run_one", side_effect=hold):
                self.assertEqual(1, supervisor.dispatch(conn))
                self.assertIn("delta", supervisor._busy)
            self.assertEqual("queued", self.message_row(ids["main"][0])["state"])
            delta_states = [self.message_row(mid)["state"] for mid in ids["delta"]]
            self.assertEqual(1, delta_states.count("claimed"))
        finally:
            release.set()
            supervisor.close()

    def test_empty_main_keeps_longest_depth_order(self) -> None:
        """No claimable main work leaves longest-depth ranking untouched."""
        supervisor = self._intake_supervisor(["main", "alpha", "delta"])
        try:
            conn = supervisor.bootstrap()
            self._enqueue_many(conn, {"alpha": 1, "delta": 3})
            order = [agent.name for agent in supervisor._dispatch_order(conn)]
            self.assertEqual(["delta", "alpha", "main"], order)
        finally:
            supervisor.close()

    def test_non_main_equal_depths_rotate_lru_with_idle_main(self) -> None:
        """Idle main does not disturb LRU rotation among equal-depth agents."""
        supervisor = self._intake_supervisor(["main", "alpha", "beta"])
        try:
            conn = supervisor.bootstrap()
            self._enqueue_many(conn, {"alpha": 1, "beta": 1})
            with supervisor._lock:
                supervisor._serve_seq = 3
                supervisor._last_served = {"alpha": 2, "beta": 1}
            order = [agent.name for agent in supervisor._dispatch_order(conn)]
            self.assertEqual(["beta", "alpha", "main"], order)
        finally:
            supervisor.close()

    def test_crashed_worker_clears_session_and_closes_run(self) -> None:
        from concurrent.futures import Future

        supervisor = Supervisor(self.settings, self.org)
        try:
            conn = supervisor.bootstrap()
            message_id = self.enqueue()
            inbox.claim(conn, "main", 60)
            conn.execute(
                "UPDATE messages SET state = 'running', session_id = 'sess_live' WHERE id = ?",
                (message_id,),
            )
            now = db.iso()
            conn.execute(
                "INSERT INTO runs(id, message_id, agent, status, started_at, heartbeat_at)"
                " VALUES ('run_orphan', ?, 'main', 'running', ?, ?)",
                (message_id, now, now),
            )
            with supervisor._lock:
                supervisor._busy.add("main")
                supervisor._active = 1
            crashed = Future()
            crashed.set_exception(RuntimeError("database is locked"))
            supervisor._on_done(crashed, "main", message_id)
            row = self.message_row(message_id)
            self.assertEqual("queued", row["state"])
            self.assertIsNone(row["session_id"])
            audit = self.conn.execute(
                "SELECT detail_json FROM audit WHERE action = 'session.reset' AND target = ?",
                (message_id,),
            ).fetchone()
            self.assertIsNotNone(audit)
            self.assertIn("worker crashed", json.loads(audit["detail_json"])["reason"])
            run = self.conn.execute("SELECT * FROM runs WHERE id = 'run_orphan'").fetchone()
            self.assertEqual("failed", run["status"])
            self.assertIn("worker crashed", run["error"])
            self.assertIsNotNone(run["ended_at"])
        finally:
            supervisor.close()

    def test_crashed_worker_releases_its_row(self) -> None:
        from concurrent.futures import Future

        supervisor = Supervisor(self.settings, self.org)
        try:
            conn = supervisor.bootstrap()
            message_id = self.enqueue()
            inbox.claim(conn, "main", 60)
            inbox.set_state(conn, message_id, "running")
            with supervisor._lock:
                supervisor._busy.add("main")
                supervisor._active = 1
            crashed = Future()
            crashed.set_exception(RuntimeError("database is locked"))
            supervisor._on_done(crashed, "main", message_id)
            row = self.message_row(message_id)
            self.assertEqual("queued", row["state"])
            self.assertIsNone(row["lease_until"])
            self.assertIn("worker crashed", row["last_error"])
            self.assertEqual(0, supervisor._active)
            self.assertNotIn("main", supervisor._busy)
        finally:
            supervisor.close()


class OfficeRegistryDriftTests(unittest.TestCase):
    def test_flags_only_projects_outside_shipped_office_allowlist(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "system" / "config").mkdir(parents=True)
            shipped = root / "system" / "config" / "org.json"
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            subprocess.run(
                ["git", "-C", str(root), "remote", "add", "origin", "https://github.com/o/agents.git"],
                check=True,
            )
            shipped.write_text(
                json.dumps(
                    {
                        "projects": {
                            "upstream-app": {"site": "office", "repo": "o/ot", "path": "/srv/ot"},
                            "agents": {"site": "home", "repo": "o/agents", "path": str(root)},
                        }
                    }
                )
            )
            office = root / "office.json"
            office.write_text(
                json.dumps(
                    {
                        "projects": {
                            "upstream-app": {"repo": "o/ot"},
                            "agents-local": {"path": str(root)},
                            "agents-checkout": {"repo": "o/agents"},
                            # Accepted: site-local registry names the same shipped
                            # project differently after the privacy scrub.
                            "renamed": {"repo": "o/renamed", "shipped_slug": "upstream-app"},
                            "phantom": {"repo": "o/phantom"},
                        }
                    }
                )
            )
            self.assertEqual(office_registry_drift(office, shipped), ["phantom"])
            self.assertEqual(office_registry_drift(shipped, shipped), [])

    def test_shipped_slug_alias_does_not_accept_unknown_targets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "system" / "config").mkdir(parents=True)
            shipped = root / "system" / "config" / "org.json"
            shipped.write_text(
                json.dumps({"projects": {"upstream-app": {"site": "office"}}})
            )
            office = root / "office.json"
            office.write_text(
                json.dumps(
                    {
                        "projects": {
                            "good-alias": {"shipped_slug": "upstream-app"},
                            "bad-alias": {"shipped_slug": "home-only"},
                        }
                    }
                )
            )
            self.assertEqual(office_registry_drift(office, shipped), ["bad-alias"])

    def test_accepts_a_repo_less_row_only_at_the_shipped_checkout_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "system" / "config").mkdir(parents=True)
            shipped = root / "system" / "config" / "org.json"
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            subprocess.run(
                ["git", "-C", str(root), "remote", "add", "origin", "https://github.com/o/agents.git"],
                check=True,
            )
            shipped.write_text(
                json.dumps(
                    {
                        "projects": {
                            "agents": {"site": "home", "repo": "o/agents", "path": str(root)}
                        }
                    }
                )
            )
            office = root / "office.json"
            office.write_text(
                json.dumps(
                    {
                        "projects": {
                            # Accepted: repo-less maintenance row for the local checkout.
                            "agents-local": {"path": str(root)},
                            # Rejected: repo-less, but the path is not the checkout, so the
                            # slug alone must not whitelist it.
                            "agents-copy": {"path": str(root / "elsewhere")},
                            # Rejected: a repo the shipped registry never assigned here.
                            "phantom": {"repo": "o/phantom"},
                        }
                    }
                )
            )
            self.assertEqual(
                office_registry_drift(office, shipped), ["agents-copy", "phantom"]
            )


class ShippedRegistryTests(unittest.TestCase):
    """The shipped project table survives concurrent merges intact.

    Two branches can edit ``system/config/org.json`` and a later merge can
    silently drop one side's block. On 2026-12-12 the delve registration was
    believed lost; the audit found the block present and every key-set change
    in history additive, but the duplicate-key and grant checks below make the
    failure mode explicit.
    """

    def _shipped(self) -> Path:
        return Path(__file__).resolve().parents[2] / "system" / "config" / "org.json"

    def _data(self) -> dict:
        return json.loads(self._shipped().read_text(encoding="utf-8"))

    def test_no_duplicate_keys(self) -> None:
        duplicates: list[str] = []

        def hook(pairs):
            names = [key for key, _ in pairs]
            duplicates.extend(name for name in set(names) if names.count(name) > 1)
            return dict(pairs)

        json.loads(self._shipped().read_text(encoding="utf-8"), object_pairs_hook=hook)

        self.assertEqual(duplicates, [])

    def test_delve_is_registered_verbatim(self) -> None:
        self.assertEqual(
            self._data()["projects"]["delve"],
            {
                "repo": "example-org/delve",
                "path": "../delve",
                "site": "home",
                "lead": "pm",
                "contributors": [
                    "main",
                    "implementer",
                    "reviewer",
                    "generalist",
                    "frontend",
                ],
                "merge_policy": {
                    "require_ci": False,
                    "require_lead_approval": False,
                },
                "allow": ["all"],
                "deny": ["write(copilot.env)"],
                "build_cache": {
                    "dir": "~/.cache/delve-target",
                    "env": {
                        "C_INCLUDE_PATH": "~/.cache/delve-sysroot/usr/include:~/.cache/delve-sysroot/usr/include/x86_64-linux-gnu",
                        "DELVE_BIN": "~/.cache/delve-target/debug/delve-server",
                        "LIBRARY_PATH": "~/.cache/delve-sysroot/usr/lib/x86_64-linux-gnu",
                    },
                },
                "services": [
                    {
                        "id": "delve",
                        "label": "Delve tabletop service",
                        "unit": "delve.service",
                        "port": 8090,
                    },
                    {
                        "id": "delve-backup",
                        "label": "delve daily SQLite backup",
                        "unit": "delve-backup.service",
                    },
                ],
            },
        )

    def test_project_paths_are_workspace_granted(self) -> None:
        data = self._data()
        home = self._shipped().parents[2]

        def resolved(raw: str) -> Path:
            path = Path(raw).expanduser()
            return path if path.is_absolute() else (home / path).resolve()

        extra = data["workspace"]["extra_dirs"]
        missing = [
            name
            for name, project in data["projects"].items()
            if project.get("path")
            and not any(
                resolved(project["path"]) == resolved(granted)
                or resolved(granted) in resolved(project["path"]).parents
                for granted in extra
            )
        ]
        self.assertEqual(missing, [])

    def test_shipped_checkout_paths_are_site_neutral(self) -> None:
        data = self._data()
        paths = [data.get("disk", {}).get("project_root"), *data.get("disk", {}).get("roots", [])]
        paths += list(data.get("workspace", {}).get("extra_dirs", []))
        paths += [project.get("path") for project in data["projects"].values()]
        offending = [
            str(path)
            for path in paths
            if path and str(path).startswith("/home/")
        ]
        self.assertEqual(offending, [])


class HostProjectReposOverrideTests(OrgTestCase):
    """Host-local project repo overrides keep the tracked registry scrubbed.

    After the public-conversion privacy scrub the tracked ``org.json`` carries
    ``example-org/<slug>`` placeholders. A host restores its real private
    repos through ``runtime/config/project-repos.json`` (or
    ``AGENTS_PROJECT_REPOS``) so triage targets real repositories without
    leaking their names back into the tracked config.
    """

    def setUp(self) -> None:
        super().setUp()
        self.config = self.home / "system" / "config" / "org.json"
        self.config.parent.mkdir(parents=True, exist_ok=True)
        self.config.write_text(
            json.dumps(
                {
                    "agents": {"pm": {}, "ops": {}},
                    "projects": {
                        "placeholder": {"repo": "example-org/placeholder", "lead": "pm"},
                        "explicit": {"repo": "private-org/explicit", "lead": "pm"},
                        "office-owned": {
                            "repo": "example-org/office-owned",
                            "lead": "pm",
                            "site": "office",
                        },
                    },
                    "schedules": [],
                }
            ),
            encoding="utf-8",
        )

    def _write_override(self, payload, *, path: Path | None = None) -> Path:
        path = path or (self.home / "runtime" / "config" / "project-repos.json")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            payload if isinstance(payload, str) else json.dumps(payload),
            encoding="utf-8",
        )
        return path

    def test_host_map_replaces_placeholder_repo_only(self) -> None:
        self._write_override(
            {"placeholder": "private-org/placeholder", "explicit": "private-org/other"}
        )
        org = Org.load(self.config)
        self.assertEqual(org.project("placeholder").repo, "private-org/placeholder")
        self.assertEqual(org.project("explicit").repo, "private-org/explicit")

    def test_missing_map_keeps_tracked_registry(self) -> None:
        org = Org.load(self.config)
        self.assertEqual(org.project("placeholder").repo, "example-org/placeholder")

    def test_env_points_at_map_outside_the_default_path(self) -> None:
        custom = self._write_override(
            {"placeholder": "private-org/placeholder"},
            path=self.home / "custom" / "repos.json",
        )
        with mock.patch.dict(os.environ, {"AGENTS_PROJECT_REPOS": str(custom)}):
            org = Org.load(self.config)
        self.assertEqual(org.project("placeholder").repo, "private-org/placeholder")

    def test_copilot_env_points_at_map_relative_to_home(self) -> None:
        self._write_override(
            {"placeholder": "private-org/placeholder"},
            path=self.home / "runtime" / "site-repos.json",
        )
        (self.home / "copilot.env").write_text(
            "AGENTS_PROJECT_REPOS=runtime/site-repos.json\n", encoding="utf-8"
        )
        org = Org.load(self.config)
        self.assertEqual(org.project("placeholder").repo, "private-org/placeholder")

    def test_malformed_map_fails_loud(self) -> None:
        for payload in (
            "{not json",
            [],
            {"placeholder": "no-slash"},
            {"placeholder": "/x"},
            {"placeholder": "   "},
            {"missing": "no-slash"},
        ):
            with self.subTest(payload=payload):
                self._write_override(payload)
                with self.assertRaises(ConfigError):
                    Org.load(self.config)

    def test_unknown_slug_is_ignored_with_warning(self) -> None:
        # A host can add a project's map entry before its tracked registry
        # entry deploys (project registration writes the map first); Org.load
        # must keep working so zero-LLM scheduler jobs keep their slots.
        self._write_override(
            {
                "not-yet-registered": "private-org/new",
                "placeholder": "private-org/placeholder",
            }
        )
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            org = Org.load(self.config)
        self.assertEqual(org.project("placeholder").repo, "private-org/placeholder")
        self.assertIsNone(org.project("not-yet-registered"))
        self.assertIn("not-yet-registered", stderr.getvalue())
        self.assertIn("ignoring unknown project", stderr.getvalue())

    def test_has_work_lead_scan_uses_overridden_repos(self) -> None:
        self._write_override({"placeholder": "private-org/placeholder"})
        args = argparse.Namespace(
            home=str(self.home),
            pr_command="has-work",
            project=None,
            repo=None,
            lead="pm",
            limit=20,
            state="open",
            base=None,
            search=None,
            json=True,
        )
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"AGENTS_LOCATION": "home"}), mock.patch.object(
            cli, "_gh_json", return_value=[]
        ) as fake_gh, mock.patch("sys.stdout", out):
            self.assertEqual(cli.cmd_pr(args), 1)
        self.assertEqual(
            sorted(call.args[0][3] for call in fake_gh.call_args_list),
            ["private-org/explicit", "private-org/placeholder"],
        )
        payload = json.loads(out.getvalue())
        self.assertEqual(
            [item["project"] for item in payload["repos"]],
            ["placeholder", "explicit"],
        )


class OfficeAgentsBoundaryTests(unittest.TestCase):
    """An office deliverable request for the agents repo belongs to home."""

    def _org(self, **overrides):
        checkout = str(Path(__file__).resolve().parents[2])
        fields = {
            "slug": "agents-local",
            "path": checkout,
            "lead": "pm",
            "contributors": ["main"],
            "pr_triage": False,
            "site": "office",
            "scope": "maintenance",
        }
        fields.update(overrides)
        return Org(
            agents={},
            projects={"agents-local": ProjectConfig(**fields)},
            schedules=[],
            defaults={},
            source=Path("/tmp/org.json"),
        )

    def test_deliverable_agents_request_redirects_to_home(self):
        decision = routing.classify(
            self._org(),
            project_slug="agents-local",
            subject="Add a metrics endpoint",
            body="Implement it and open a PR on Qwarkster/agents.",
            site="office",
        )
        self.assertTrue(decision.redirect)
        self.assertEqual(decision.owner, "home")
        self.assertEqual(decision.peer, "home")
        self.assertIsNone(decision.carve_out)

    def test_update_install_doctor_health_panel_and_read_stay_local(self):
        for body, carved in (
            ("Run ./agentsctl update", "install"),
            ("Update the local install", "install"),
            ("Run ./agentsctl doctor", "install"),
            ("Run the health check", "install"),
            ("Restart the panel", "panel"),
            ("Read the routing module", "read"),
        ):
            with self.subTest(body=body):
                decision = routing.classify(
                    self._org(),
                    project_slug="agents-local",
                    subject="agents-local upkeep",
                    body=body,
                    site="office",
                )
                self.assertFalse(decision.redirect)
                self.assertEqual(decision.carve_out, carved)

    def test_home_deliverable_request_is_unchanged(self):
        decision = routing.classify(
            self._org(site="home", scope="deliverable"),
            project_slug="agents-local",
            subject="Add a metrics endpoint",
            body="Implement it and open a PR.",
            site="home",
        )
        self.assertFalse(decision.redirect)


class EnvelopeTests(unittest.TestCase):
    def test_finalize_assigns_ids(self) -> None:
        envelope = Envelope.from_dict({"to": "main", "type": "task", "subject": "hi"})
        envelope.finalize()
        self.assertTrue(envelope.id.startswith("msg_"))
        self.assertEqual(envelope.root_id, envelope.id)
        self.assertEqual(envelope.sender, "human")
        self.assertTrue(envelope.created_at.endswith("Z"))

    def test_rejects_bad_input(self) -> None:
        with self.assertRaises(ValidationError):
            Envelope.from_dict({"type": "task", "subject": "missing to"})
        with self.assertRaises(ValidationError):
            Envelope.from_dict({"to": "main", "type": "nonsense", "subject": "x"})
        with self.assertRaises(ValidationError):
            Envelope.from_dict({"to": "main", "type": "task", "subject": "x", "priority": "asap"})


class InboxTests(OrgTestCase):
    def test_idempotent_enqueue(self) -> None:
        first = self.enqueue(idempotency_key="key-1")
        second = self.enqueue(idempotency_key="key-1")
        self.assertEqual(first, second)
        count = self.conn.execute("SELECT COUNT(*) AS n FROM messages").fetchone()["n"]
        self.assertEqual(count, 1)

    def test_claim_priority_and_attempts(self) -> None:
        self.enqueue(subject="low", priority="low")
        urgent = self.enqueue(subject="urgent", priority="urgent")
        claimed = inbox.claim(self.conn, "main", 60)
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["id"], urgent)
        self.assertEqual(claimed["state"], "claimed")
        self.assertEqual(claimed["attempts"], 1)

    def test_lease_expiry_requeues_then_dies(self) -> None:
        message_id = self.enqueue()
        inbox.claim(self.conn, "main", 30)
        reaped = inbox.reap_expired(self.conn, mailbox=self.mailbox, now=db.iso_shift(120))
        self.assertEqual(len(reaped), 1)
        self.assertEqual(reaped[0]["state"], "queued")
        # a retry is held back by the backoff window
        self.assertIsNone(inbox.claim(self.conn, "main", 30))
        self.assertIsNotNone(inbox.claim(self.conn, "main", 30, now=db.iso_shift(600)))
        reaped = inbox.reap_expired(self.conn, mailbox=self.mailbox, now=db.iso_shift(1200))
        self.assertEqual(reaped[0]["state"], "dead")
        self.assertEqual(self.message_row(message_id)["state"], "dead")

    def test_requeue_resets_or_keeps_session(self) -> None:
        message_id = self.enqueue()
        claimed = inbox.claim(self.conn, "main", 30)
        inbox.set_session(self.conn, message_id, "session-1")
        inbox.set_state(self.conn, message_id, "failed", error="boom")
        self.assertTrue(inbox.requeue(self.conn, message_id))
        row = self.message_row(message_id)
        self.assertEqual(row["state"], "queued")
        self.assertEqual(row["attempts"], 0)
        self.assertIsNone(row["last_error"])
        self.assertEqual(row["session_id"], "session-1")
        inbox.requeue(self.conn, message_id, fresh_session=True)
        self.assertIsNone(self.message_row(message_id)["session_id"])

    def _paused_run(self, session_id: str | None = None, state: str = "needs_input"):
        message_id = self.enqueue()
        inbox.set_state(self.conn, message_id, state, mailbox=self.mailbox)
        if session_id:
            inbox.set_session(self.conn, message_id, session_id)
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, status, session_id, started_at)"
            " VALUES ('run_answer', ?, 'main', 'done', ?, ?)",
            (message_id, session_id, db.iso()),
        )
        self.conn.commit()
        return "run_answer", message_id

    def test_answer_resumes_stored_session(self) -> None:
        session_id = "session-answer"
        run_id, message_id = self._paused_run(session_id)
        copilot = self.home / "copilot"
        (copilot / "session-state" / session_id).mkdir(parents=True)
        payload = runner.answer_run(self.conn, run_id, "yes, use the token", home=copilot)
        self.assertEqual(payload["path"], "resume")
        self.assertIsNone(payload["fallback"])
        self.assertIn("resuming session", payload["summary"])
        row = self.message_row(message_id)
        self.assertEqual(row["state"], "queued")
        self.assertEqual(row["session_id"], session_id)
        self.assertIn("yes, use the token", row["body"])
        detail = json.loads(
            self.conn.execute(
                "SELECT detail_json FROM audit WHERE action = 'run.answered'"
            ).fetchone()["detail_json"]
        )
        self.assertTrue(detail["resume"])
        self.assertIsNone(detail["fallback"])

    def test_answer_falls_back_when_session_is_gone(self) -> None:
        run_id, message_id = self._paused_run("session-gone")
        payload = runner.answer_run(
            self.conn, run_id, "use option b", home=self.home / "empty-copilot"
        )
        self.assertEqual(payload["path"], "fresh")
        self.assertIn("session-gone", payload["fallback"])
        self.assertIn("fallback", payload["summary"])
        row = self.message_row(message_id)
        self.assertEqual(row["state"], "queued")
        self.assertIsNone(row["session_id"])
        self.assertIn("use option b", row["body"])
        detail = json.loads(
            self.conn.execute(
                "SELECT detail_json FROM audit WHERE action = 'run.answered'"
            ).fetchone()["detail_json"]
        )
        self.assertFalse(detail["resume"])
        self.assertIn("no longer exists", detail["fallback"])

    def test_answer_rejects_non_needs_input_run(self) -> None:
        run_id, _ = self._paused_run(state="done")
        with self.assertRaises(runner.AnswerError) as caught:
            runner.answer_run(self.conn, run_id, "too late")
        self.assertIn("only a needs_input run can be answered", str(caught.exception))
        with self.assertRaises(runner.AnswerError):
            runner.answer_run(self.conn, "run_missing", "x")

    def test_cli_runs_answer_prints_summary(self) -> None:
        session_id = "session-cli"
        run_id, message_id = self._paused_run(session_id)
        args = argparse.Namespace(
            home=str(self.home), run_id=run_id, text="ship it", json=False
        )
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"COPILOT_HOME": str(self.home / "copilot")}), \
                mock.patch("sys.stdout", out):
            (self.home / "copilot" / "session-state" / session_id).mkdir(parents=True)
            self.assertEqual(cli.cmd_runs_answer(args), 0)
        self.assertIn("resuming session", out.getvalue())
        self.assertEqual(self.message_row(message_id)["state"], "queued")

    def test_reap_expired_skips_message_whose_run_heartbeat_is_fresh(self) -> None:
        message_id = self.enqueue()
        inbox.claim(self.conn, "main", 30)
        inbox.set_state(self.conn, message_id, "running")
        inbox.renew(self.conn, message_id, 30)
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, status, started_at, heartbeat_at)"
            " VALUES ('run_live', ?, 'main', 'running', ?, ?)",
            (message_id, db.iso(), db.iso_shift(100)),
        )
        self.conn.commit()
        reaped = inbox.reap_expired(
            self.conn, mailbox=self.mailbox, now=db.iso_shift(120), lease_seconds=30
        )
        self.assertEqual(reaped, [])
        self.assertEqual(self.message_row(message_id)["state"], "running")
        self.conn.execute(
            "UPDATE runs SET heartbeat_at = ? WHERE id = 'run_live'",
            (db.iso_shift(10),),
        )
        self.conn.commit()
        reaped = inbox.reap_expired(
            self.conn, mailbox=self.mailbox, now=db.iso_shift(120), lease_seconds=30
        )
        self.assertEqual(len(reaped), 1)
        self.assertEqual(self.message_row(message_id)["state"], "queued")

    def test_running_state_needs_renewed_lease(self) -> None:
        message_id = self.enqueue()
        inbox.claim(self.conn, "main", 60)
        inbox.set_state(self.conn, message_id, "running")
        self.assertIsNone(self.message_row(message_id)["lease_until"])
        inbox.renew(self.conn, message_id, 60)
        reaped = inbox.reap_expired(self.conn, mailbox=self.mailbox, now=db.iso_shift(200))
        self.assertEqual(len(reaped), 1)
        self.assertEqual(reaped[0]["state"], "queued")

    def test_categorize_classifies_by_sender_and_subject(self) -> None:
        self.assertEqual(inbox.categorize("owner@example.com", "anything", "task", ["main"]), "human")
        self.assertEqual(inbox.categorize("scheduler", "Standup: review org state", "task"), "standup")
        self.assertEqual(inbox.categorize("main", "PR triage tick", "task", ["main"]), "triage")
        self.assertEqual(inbox.categorize("main", "Phase C done", "report", ["main"]), "report")
        self.assertEqual(inbox.categorize("main", "Fix the UI", "task", ["main"]), "work")
        self.assertEqual(inbox.categorize("main", "Fix the UI", "question", ["main"]), "work")

    def test_enqueue_stores_category_and_backfills_old_rows(self) -> None:
        human = self.enqueue(**{"from": "owner@example.com"})
        standup = self.enqueue(subject="Standup: review org state")
        self.assertEqual(self.message_row(human)["category"], "human")
        self.assertEqual(self.message_row(standup)["category"], "standup")
        self.conn.execute("UPDATE messages SET category = NULL")
        self.conn.commit()
        self.assertEqual(inbox.backfill_categories(self.conn, ["main"]), 2)
        self.assertEqual(self.message_row(human)["category"], "human")

    def test_duplicate_priority_names_roundtrip(self) -> None:
        message_id = self.enqueue(priority="high")
        envelope = Envelope.from_row(self.message_row(message_id))
        self.assertEqual(envelope.priority, "high")


class SchedulerTests(OrgTestCase):
    def test_cron_and_interval_math(self) -> None:
        base = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
        self.assertEqual(scheduler.cron_next("*/15 * * * *", base), datetime(2026, 1, 1, 12, 15, tzinfo=timezone.utc))
        self.assertEqual(
            scheduler.cron_next("0 9 * * mon-fri", base), datetime(2026, 1, 2, 9, 0, tzinfo=timezone.utc)
        )
        self.assertEqual(
            scheduler.cron_next("0 0 1 1 *", base), datetime(2027, 1, 1, 0, 0, tzinfo=timezone.utc)
        )
        # bare weekday names must parse (regression: names.get returned an int)
        self.assertEqual(
            scheduler.cron_next("0 9 * * mon", base), datetime(2026, 1, 5, 9, 0, tzinfo=timezone.utc)
        )
        self.assertEqual(
            scheduler.cron_next("0 9 * * mon,wed", base), datetime(2026, 1, 5, 9, 0, tzinfo=timezone.utc)
        )
        self.assertEqual(scheduler.parse_every("15m"), timedelta(minutes=15))
        self.assertEqual(scheduler.parse_every("2h"), timedelta(hours=2))
        with self.assertRaises(ConfigError):
            scheduler.parse_every("soon")
        with self.assertRaises(ConfigError):
            scheduler.cron_next("not a cron", base)

    def test_cron_timezone_converts_to_utc(self) -> None:
        winter = datetime(2026, 1, 15, 12, 0, tzinfo=timezone.utc)
        summer = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
        spec = {"cron": "0 9 * * *", "tz": "America/New_York"}

        self.assertEqual(
            scheduler.next_fire(spec, winter),
            datetime(2026, 1, 15, 14, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(
            scheduler.next_fire(spec, summer),
            datetime(2026, 6, 1, 13, 0, tzinfo=timezone.utc),
        )
        with self.assertRaises(ConfigError):
            scheduler.next_fire({"cron": "0 9 * * *", "tz": "Not/AZone"}, winter)

    def test_location_window_parks_periodic_ticks(self) -> None:
        window = LocationWindow(
            days=(0, 1, 2, 3, 4), start_minute=8 * 60, end_minute=18 * 60,
            tz="America/New_York",
        )
        spec = {"id": "sched_tick", "agent": "main", "every": "20m", "subject": "tick"}
        org = Org(agents={"main": self.agent}, projects={}, schedules=[spec], defaults={},
                  source=Path("org.json"), locations={"office": window})
        # Friday 18:01 in New York: the window has just closed.
        friday_closed = datetime(2026, 11, 20, 23, 1, tzinfo=timezone.utc)
        scheduler.seed(self.conn, org, now=friday_closed, location="office")
        self.assertEqual(
            self.conn.execute("SELECT next_run FROM schedules").fetchone()["next_run"],
            "2026-11-23T13:00:00Z",  # Monday 08:00 America/New_York
        )

        fired = scheduler.fire_due(
            self.conn, org, self.settings, self.mailbox,
            now=friday_closed + timedelta(minutes=30), location="office",
        )
        self.assertEqual(fired, [])
        self.assertEqual(
            self.conn.execute("SELECT next_run FROM schedules").fetchone()["next_run"],
            "2026-11-23T13:00:00Z",
        )

    def test_on_demand_work_dispatches_outside_window_and_blocker_wakes_site(self) -> None:
        window = LocationWindow(
            days=(0, 1, 2, 3, 4), start_minute=8 * 60, end_minute=18 * 60,
            tz="America/New_York",
        )
        spec = {"id": "sched_tick", "agent": "main", "every": "20m", "subject": "tick"}
        org = Org(agents={"main": self.agent}, projects={}, schedules=[spec], defaults={},
                  source=Path("org.json"), locations={"office": window})
        supervisor = Supervisor(self.settings, org)
        supervisor.location_name = "office"
        try:
            conn = supervisor.bootstrap()
            # Friday 18:01 in New York: the window has just closed.
            friday_closed = datetime(2026, 11, 20, 23, 1, tzinfo=timezone.utc)
            supervisor.dispatch(conn)
            # A scheduled tick alone must stay parked while asleep.
            inbox.enqueue(
                conn,
                Envelope.from_dict({"to": "main", "from": "scheduler", "type": "task",
                                    "subject": "periodic tick"}),
                self.mailbox, list(org.agents),
            )
            with mock.patch.object(db, "utcnow", return_value=friday_closed):
                self.assertTrue(supervisor.asleep())
                self.assertFalse(supervisor._has_blocker_work(conn))
            # An assigned on-demand message is a blocker: it must dispatch.
            assigned = Envelope.from_dict({"to": "main", "from": "web", "type": "task",
                                           "subject": "assigned work"})
            assigned_id = inbox.enqueue(conn, assigned, self.mailbox, list(org.agents))
            with mock.patch.object(db, "utcnow", return_value=friday_closed):
                with mock.patch.object(supervisor, "_run_one",
                                       return_value=mock.Mock(status="completed",
                                                              message_state="done",
                                                              run_id="test")):
                    self.assertTrue(supervisor._has_blocker_work(conn))
                    claimed = supervisor.dispatch(conn)
                    self.assertGreaterEqual(claimed, 1)
                    row = conn.execute(
                        "SELECT state FROM messages WHERE id = ?", (assigned_id,)
                    ).fetchone()
                    self.assertEqual("claimed", row["state"])
            supervisor._wait_idle()
        finally:
            supervisor.close()

    def test_catch_up_is_office_only_and_allowed_outside_window(self) -> None:
        window = LocationWindow(
            days=(0, 1, 2, 3, 4), start_minute=8 * 60, end_minute=18 * 60,
            tz="America/New_York",
        )
        spec = {"id": "sched_catch_up", "agent": "main", "location": "office",
                "cron": "30 7 * * mon-fri", "tz": "America/New_York",
                "outside_window": True, "subject": "catch-up"}
        org = Org(agents={"main": self.agent}, projects={}, schedules=[spec], defaults={},
                  source=Path("org.json"), locations={"office": window})
        saturday = datetime(2026, 11, 21, 12, 0, tzinfo=timezone.utc)
        office = scheduler.plan(org, "office", saturday)
        self.assertEqual(office["schedules"][0]["next_run"], "2026-11-23T12:30:00Z")
        self.assertFalse(office["open"])
        self.assertEqual(scheduler.plan(org, "home", saturday)["schedules"][0]["state"], "other-location")

    def test_shipped_loopback_schedule_is_loaded_and_arms_daily_at_office(self) -> None:
        shipped = Path(__file__).resolve().parents[2] / "system" / "config" / "org.json"
        org = Org.load(shipped)
        self.assertNotIn("sched_status_update_away_20261219", {s.get("id") for s in org.schedules})
        self.assertNotIn(
            "sched_status_update_away_cleanup_20261219", {s.get("id") for s in org.schedules}
        )
        spec = next(s for s in org.schedules if s.get("id") == "sched_ops_loopback_weekly")
        self.assertEqual(spec["cron"], "0 6 * * *")
        self.assertEqual(spec["tz"], "UTC")
        self.assertTrue(spec["outside_window"])
        # The office window opens 08:00 America/New_York, so 06:00 UTC is out of
        # window: a cron entry not marked outside_window can never be armed there.
        org = Org(
            agents=org.agents, projects={}, schedules=[spec], defaults={},
            source=shipped, locations={"office": org.locations["office"]},
        )
        scheduler.seed(
            self.conn, org,
            now=datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc), location="office",
        )
        row = self.conn.execute(
            "SELECT id, next_run, enabled FROM schedules WHERE id = ?",
            ("sched_ops_loopback_weekly",),
        ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["enabled"], 1)
        self.assertEqual(row["next_run"], "2026-12-01T06:00:00Z")

    def test_schedule_store_keeps_location_and_outside_window(self) -> None:
        shipped = Path(__file__).resolve().parents[2] / "system" / "config" / "schedules.json"
        store = json.loads(shipped.read_text(encoding="utf-8"))
        catch_up = next(s for s in store if s.get("id") == "sched_office_catch_up")
        self.assertEqual(catch_up["location"], "office")
        self.assertTrue(catch_up["outside_window"])
        hourly = next(s for s in store if s.get("id") == "sched_hourly_work_update")
        self.assertEqual(hourly["location"], "home")
        self.assertIn("outside_window", next(
            s for s in store if s.get("id") == "sched_ops_loopback_weekly"
        ))

    def test_seed_recomputes_changed_spec(self) -> None:
        start = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
        first = {"id": "sched_test", "agent": "main", "every": "1h", "subject": "tick", "enabled": True}
        second = {**first, "every": "2h"}
        org = Org(agents={"main": self.agent}, projects={}, schedules=[first], defaults={}, source=Path("org.json"))
        scheduler.seed(self.conn, org, now=start)
        self.assertEqual(
            self.conn.execute("SELECT next_run FROM schedules").fetchone()["next_run"],
            "2026-01-01T13:00:00Z",
        )

        org = Org(agents={"main": self.agent}, projects={}, schedules=[second], defaults={}, source=Path("org.json"))
        scheduler.seed(self.conn, org, now=start)
        self.assertEqual(
            self.conn.execute("SELECT next_run FROM schedules").fetchone()["next_run"],
            "2026-01-01T14:00:00Z",
        )

    def test_seed_keeps_timer_when_only_non_timing_fields_change(self) -> None:
        # Regression: editing a schedule's body/guard in org.json (which happens far
        # more often than cadence changes) used to rebase next_run onto now, so a 4h
        # tick whose config was touched could never come due.
        start = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
        first = {"id": "sched_test", "agent": "main", "every": "4h", "subject": "tick", "enabled": True}
        org = Org(agents={"main": self.agent}, projects={}, schedules=[first], defaults={}, source=Path("org.json"))
        scheduler.seed(self.conn, org, now=start)

        edited = {**first, "subject": "tick (edited)", "body": "new instructions", "priority": "low"}
        org = Org(agents={"main": self.agent}, projects={}, schedules=[edited], defaults={}, source=Path("org.json"))
        scheduler.seed(self.conn, org, now=start + timedelta(minutes=30))

        self.assertEqual(
            self.conn.execute("SELECT next_run FROM schedules").fetchone()["next_run"],
            "2026-01-01T16:00:00Z",
        )

    def test_fires_after_config_edit_and_non_timing_seed(self) -> None:
        start = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
        spec = {"id": "sched_si", "agent": "main", "every": "4h", "subject": "tick", "enabled": True}
        org = Org(agents={"main": self.agent}, projects={}, schedules=[spec], defaults={}, source=Path("org.json"))
        scheduler.seed(self.conn, org, now=start)

        edited = {**spec, "body": "edited body"}
        org = Org(agents={"main": self.agent}, projects={}, schedules=[edited], defaults={}, source=Path("org.json"))
        scheduler.seed(self.conn, org, now=start + timedelta(hours=3))

        fired = scheduler.fire_due(
            self.conn, org, self.settings, self.mailbox, now=start + timedelta(hours=4)
        )

        self.assertEqual(len(fired), 1)
        row = self.conn.execute("SELECT last_run, next_run FROM schedules").fetchone()
        self.assertEqual(row["last_run"], "2026-01-01T16:00:00Z")
        self.assertEqual(row["next_run"], "2026-01-01T20:00:00Z")

    def test_late_tick_advances_from_slot_not_from_now(self) -> None:
        # A late tick must keep the cadence: the next fire is the next slot after
        # now, not now + interval.
        spec = {"id": "sched_late", "agent": "main", "every": "1h", "subject": "tick", "enabled": True}
        org = Org(agents={"main": self.agent}, projects={}, schedules=[spec], defaults={}, source=Path("org.json"))
        start = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
        scheduler.seed(self.conn, org, now=start)

        fired = scheduler.fire_due(
            self.conn, org, self.settings, self.mailbox, now=start + timedelta(hours=2, minutes=40)
        )

        self.assertEqual(len(fired), 1)
        self.assertEqual(
            self.conn.execute("SELECT next_run FROM schedules").fetchone()["next_run"],
            "2026-01-01T15:00:00Z",
        )

    def test_acceptance_command_reaches_message_refs(self) -> None:
        # SI-084: the scheduler copies the spec's acceptance_command into refs so
        # the runner can execute it before accepting a done result (P1).
        spec = {
            "id": "sched_accept",
            "agent": "main",
            "every": "1h",
            "subject": "tick",
            "enabled": True,
            "acceptance_command": "python3 -m unittest system.tests.test_deviation",
        }
        org = Org(agents={"main": self.agent}, projects={}, schedules=[spec], defaults={}, source=Path("org.json"))
        start = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
        scheduler.seed(self.conn, org, now=start)
        scheduler.fire_due(self.conn, org, self.settings, self.mailbox, now=start + timedelta(hours=1))

        row = self.conn.execute("SELECT refs_json FROM messages ORDER BY created_at DESC, id DESC").fetchone()
        self.assertEqual(
            json.loads(row["refs_json"])["acceptance_command"],
            "python3 -m unittest system.tests.test_deviation",
        )

        # A spec without the key must not grow an empty one.
        plain = {key: value for key, value in spec.items() if key != "acceptance_command"}
        org = Org(agents={"main": self.agent}, projects={}, schedules=[plain], defaults={}, source=Path("org.json"))
        scheduler.seed(self.conn, org, now=start + timedelta(hours=2))
        scheduler.fire_due(
            self.conn, org, self.settings, self.mailbox, now=start + timedelta(hours=3)
        )
        # Envelope.created_at is wall-clock at finalize, so both messages can
        # share a second; rowid is the insertion order the test actually means.
        row = self.conn.execute("SELECT refs_json FROM messages ORDER BY rowid DESC LIMIT 1").fetchone()
        self.assertNotIn("acceptance_command", json.loads(row["refs_json"]))

    def test_disabled_schedule_has_no_next_fire(self) -> None:
        spec = {"agent": "main", "every": "1h", "subject": "tick", "enabled": False}
        org = Org(agents={"main": self.agent}, projects={}, schedules=[spec], defaults={}, source=Path("org.json"))
        scheduler.seed(self.conn, org, now=datetime(2026, 1, 1, tzinfo=timezone.utc))
        self.assertIsNone(
            self.conn.execute("SELECT next_run FROM schedules").fetchone()["next_run"]
        )

    def test_removed_schedule_is_disabled(self) -> None:
        spec = {"agent": "main", "every": "1h", "subject": "tick", "enabled": True}
        org = Org(agents={"main": self.agent}, projects={}, schedules=[spec], defaults={}, source=Path("org.json"))
        scheduler.seed(self.conn, org, now=datetime(2026, 1, 1, tzinfo=timezone.utc))
        empty = Org(agents={"main": self.agent}, projects={}, schedules=[], defaults={}, source=Path("org.json"))

        scheduler.seed(self.conn, empty, now=datetime(2026, 1, 1, tzinfo=timezone.utc))

        row = self.conn.execute("SELECT enabled, next_run FROM schedules").fetchone()
        self.assertEqual(row["enabled"], 0)
        self.assertIsNone(row["next_run"])

    def test_guard_skips_without_starting_agent(self) -> None:
        spec = {"agent": "main", "every": "1h", "subject": "guarded", "enabled": True, "guard": "false"}
        org = Org(agents={"main": self.agent}, projects={}, schedules=[spec], defaults={}, source=Path("org.json"))
        start = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
        scheduler.seed(self.conn, org, now=start)

        fired = scheduler.fire_due(self.conn, org, self.settings, self.mailbox, now=start + timedelta(hours=1))

        self.assertEqual(fired, [])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 0)
        row = self.conn.execute("SELECT last_run, next_run FROM schedules").fetchone()
        self.assertEqual(row["last_run"], "2026-01-01T13:00:00Z")
        self.assertEqual(row["next_run"], "2026-01-01T14:00:00Z")
        self.assertIsNotNone(
            self.conn.execute("SELECT id FROM audit WHERE action = 'schedule.skipped'").fetchone()
        )

    def test_guard_allows_when_work_exists(self) -> None:
        spec = {"agent": "main", "every": "1h", "subject": "guarded", "enabled": True, "guard": "true"}
        org = Org(agents={"main": self.agent}, projects={}, schedules=[spec], defaults={}, source=Path("org.json"))
        start = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
        scheduler.seed(self.conn, org, now=start)

        fired = scheduler.fire_due(self.conn, org, self.settings, self.mailbox, now=start + timedelta(hours=1))

        self.assertEqual(len(fired), 1)

    def test_fire_advances_and_never_duplicates(self) -> None:
        spec = {"agent": "main", "every": "1h", "subject": "tick", "enabled": True}
        org = Org(agents={"main": self.agent}, projects={}, schedules=[spec], defaults={}, source=Path("org.json"))
        start = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
        scheduler.seed(self.conn, org, now=start)
        row = self.conn.execute("SELECT * FROM schedules").fetchone()
        self.assertEqual(row["next_run"], "2026-01-01T13:00:00Z")

        fired = scheduler.fire_due(self.conn, org, self.settings, self.mailbox, now=start + timedelta(hours=1))
        self.assertEqual(len(fired), 1)
        again = scheduler.fire_due(self.conn, org, self.settings, self.mailbox, now=start + timedelta(hours=1))
        self.assertEqual(again, [])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) AS n FROM messages").fetchone()["n"], 1)

        # replaying the same slot must not create a second message
        slot = self.conn.execute("SELECT last_run FROM schedules").fetchone()["last_run"]
        self.conn.execute("UPDATE schedules SET next_run = ?", (slot,))
        replayed = scheduler.fire_due(self.conn, org, self.settings, self.mailbox, now=start + timedelta(hours=1))
        self.assertEqual(len(replayed), 1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) AS n FROM messages").fetchone()["n"], 1)

    def test_disabled_schedule_is_not_fired(self) -> None:
        spec = {"agent": "main", "every": "1h", "subject": "tick", "enabled": False}
        org = Org(agents={"main": self.agent}, projects={}, schedules=[spec], defaults={}, source=Path("org.json"))
        scheduler.seed(self.conn, org, now=datetime(2026, 1, 1, tzinfo=timezone.utc))
        fired = scheduler.fire_due(
            self.conn, org, self.settings, self.mailbox, now=datetime(2026, 6, 1, tzinfo=timezone.utc)
        )
        self.assertEqual(fired, [])


class ResultTests(unittest.TestCase):
    def test_parses_fenced_json(self) -> None:
        text = 'Work done.\n```json\n{"status": "needs_input", "summary": "need creds", "questions": ["token?"]}\n```\n'
        result = AgentResult.from_text(text)
        self.assertEqual(result.status, "needs_input")
        self.assertEqual(result.questions, ["token?"])

    def test_parses_bare_json_and_filters_actions(self) -> None:
        text = json.dumps(
            {
                "status": "done",
                "summary": "ok",
                "next_actions": [{"to": "main", "subject": "valid"}, {"subject": "no recipient"}],
            }
        )
        result = AgentResult.from_text(text)
        self.assertEqual(len(result.next_actions), 1)
        self.assertEqual(result.next_actions[0]["to"], "main")

    def test_falls_back_to_plain_text(self) -> None:
        result = AgentResult.from_text("just a sentence")
        self.assertEqual(result.status, "done")
        self.assertEqual(result.summary, "just a sentence")

    def test_unknown_status_is_coerced(self) -> None:
        result = AgentResult.from_dict({"status": "weird", "summary": "x"})
        self.assertEqual(result.status, "done")
        result = AgentResult.from_dict({"status": "weird", "summary": "x", "questions": ["q"]})
        self.assertEqual(result.status, "needs_input")

    def test_answer_accepts_object_or_string_and_round_trips_only_when_present(self) -> None:
        plain = AgentResult.from_dict({"status": "done", "summary": "x"})
        self.assertNotIn("answer", plain.to_dict())

        obj = AgentResult.from_dict(
            {
                "status": "done",
                "summary": "answered",
                "answer": {
                    "body": "Use option B.",
                    "format": "text",
                    "key_points": ["cheap", "reversible"],
                },
            }
        )
        self.assertEqual(obj.answer["body"], "Use option B.")
        self.assertEqual(obj.answer["format"], "text")
        self.assertEqual(obj.answer["key_points"], ["cheap", "reversible"])
        self.assertEqual(obj.to_dict()["answer"], obj.answer)

        bare = AgentResult.from_dict(
            {"status": "done", "summary": "answered", "answer": "  Plain answer  "}
        )
        self.assertEqual(bare.answer, {"body": "Plain answer", "format": "markdown"})

        malformed = AgentResult.from_dict(
            {"status": "done", "summary": "x", "answer": {"format": "markdown"}}
        )
        self.assertIsNone(malformed.answer)
        self.assertNotIn("answer", malformed.to_dict())


class HandoffTests(OrgTestCase):
    def test_read_handoff_only_accepts_handoff_status(self) -> None:
        path = self.home / "result.json"
        path.write_text(json.dumps({"status": "done", "summary": "x"}), encoding="utf-8")
        self.assertIsNone(runner._read_handoff(path))
        path.write_text(json.dumps({"status": "handoff", "summary": "delegating"}), encoding="utf-8")
        partial = runner._read_handoff(path)
        self.assertIsNotNone(partial)
        self.assertEqual(partial.status, "handoff")
        path.write_text("not json", encoding="utf-8")
        self.assertIsNone(runner._read_handoff(path))
        self.assertIsNone(runner._read_handoff(self.home / "missing.json"))

    def test_handoff_enqueues_actions_immediately(self) -> None:
        message_id = self.enqueue()
        message = self.message_row(message_id)
        partial = AgentResult.from_dict(
            {
                "status": "handoff",
                "summary": "delegating to main",
                "next_actions": [{"to": "main", "type": "task", "subject": "do it", "body": "go"}],
            }
        )
        created = runner._handoff(
            self.conn, self.settings, self.org, self.agent, message, "run_test", partial, self.mailbox
        )
        self.assertEqual(len(created), 1)
        row = self.message_row(created[0])
        self.assertEqual(row["state"], "queued")
        self.assertEqual(row["subject"], "do it")
        # A second handoff for the same message must not duplicate the delegation.
        again = runner._handoff(
            self.conn, self.settings, self.org, self.agent, message, "run_test", partial, self.mailbox
        )
        self.assertEqual(again, created)

    def test_empty_handoff_does_not_consume_the_one_shot(self) -> None:
        message_id = self.enqueue()
        message = self.message_row(message_id)
        empty = AgentResult.from_dict({"status": "handoff", "summary": "nothing yet"})
        self.assertEqual(
            runner._handoff(self.conn, self.settings, self.org, self.agent, message, "run_test", empty, self.mailbox),
            [],
        )
        usable = AgentResult.from_dict(
            {
                "status": "handoff",
                "summary": "delegating to main",
                "next_actions": [{"to": "main", "type": "task", "subject": "do it", "body": "go"}],
            }
        )
        created = runner._handoff(
            self.conn, self.settings, self.org, self.agent, message, "run_test", usable, self.mailbox
        )
        self.assertEqual(len(created), 1)

    def test_handoff_then_different_final_actions_are_both_enqueued(self) -> None:
        message_id = self.enqueue()
        message = self.message_row(message_id)
        handoff = AgentResult.from_dict(
            {
                "status": "handoff",
                "summary": "delegating A",
                "next_actions": [{"to": "main", "type": "task", "subject": "A", "body": "a"}],
            }
        )
        final = AgentResult.from_dict(
            {
                "status": "done",
                "summary": "delegating B",
                "next_actions": [{"to": "main", "type": "task", "subject": "B", "body": "b"}],
            }
        )
        runner._handoff(self.conn, self.settings, self.org, self.agent, message, "run_test", handoff, self.mailbox)
        created = runner._enqueue_actions(self.conn, self.org, self.agent, message, final, self.mailbox)
        self.assertEqual(len(created), 1)
        self.assertEqual(self.message_row(created[0])["subject"], "B")
        subjects = [
            row["subject"]
            for row in self.conn.execute("SELECT subject FROM messages WHERE reply_to = ?", (message_id,))
        ]
        self.assertEqual(sorted(subjects), ["A", "B"])

    def test_final_result_does_not_repeat_handoff_actions(self) -> None:
        message_id = self.enqueue()
        message = self.message_row(message_id)
        actions = [
            {"to": "main", "type": "task", "subject": "A", "body": "a"},
            {"to": "main", "type": "task", "subject": "B", "body": "b"},
        ]
        handoff = AgentResult.from_dict(
            {"status": "handoff", "summary": "delegating", "next_actions": actions}
        )
        created = runner._handoff(
            self.conn, self.settings, self.org, self.agent, message, "run_dup", handoff, self.mailbox
        )
        self.assertEqual(len(created), 2)
        # End of run: the final result repeats the handoff payload byte for byte.
        # The same run must not enqueue a second copy of each action.
        final = AgentResult.from_dict(
            {"status": "done", "summary": "delegating", "next_actions": actions}
        )
        again = runner._enqueue_actions(
            self.conn, self.org, self.agent, message, final, self.mailbox, run_id="run_dup"
        )
        self.assertEqual(again, created)
        rows = self.conn.execute(
            "SELECT id FROM messages WHERE reply_to = ?", (message_id,)
        ).fetchall()
        self.assertEqual(len(rows), 2)
        suppressed = self.conn.execute(
            "SELECT COUNT(*) AS n FROM audit WHERE action = 'message.deduplicated'"
        ).fetchone()["n"]
        self.assertEqual(suppressed, 2)

    def test_handoff_does_not_duplicate_journal_or_memories(self) -> None:
        message_id = self.enqueue()
        message = self.message_row(message_id)
        partial = AgentResult.from_dict(
            {
                "status": "handoff",
                "summary": "delegating",
                "next_actions": [{"to": "main", "type": "task", "subject": "do it", "body": "go"}],
                "memories": [{"key": "k", "value": "v", "scope": "agent"}],
            }
        )
        runner._handoff(self.conn, self.settings, self.org, self.agent, message, "run_test", partial, self.mailbox)
        journal = memory.journal_path(self.agent.profile_dir(self.settings.home))
        self.assertFalse(journal.is_file())
        facts = memory.facts_path(self.settings.home, "agent", self.agent.profile_dir(self.settings.home))
        self.assertFalse(facts.is_file())

    def test_on_handoff_ignores_empty_handoff_and_keeps_watching(self) -> None:
        message_id = self.enqueue()
        message = self.message_row(message_id)
        empty = AgentResult.from_dict({"status": "handoff", "summary": "nothing yet", "next_actions": []})
        real = AgentResult.from_dict(
            {
                "status": "handoff",
                "summary": "delegating",
                "next_actions": [{"to": "main", "type": "task", "subject": "do it", "body": "go"}],
            }
        )
        calls: list[AgentResult] = []
        handoff = {"done": False}

        def on_handoff(partial: AgentResult) -> None:
            if handoff["done"] or not partial.next_actions:
                return
            try:
                runner._handoff(
                    self.conn, self.settings, self.org, self.agent, message, "run_test", partial, self.mailbox
                )
            except Exception:
                return
            handoff["done"] = True
            calls.append(partial)

        on_handoff(empty)
        self.assertFalse(handoff["done"])
        on_handoff(real)
        self.assertTrue(handoff["done"])
        self.assertEqual(len(calls), 1)
        rows = self.conn.execute("SELECT subject FROM messages WHERE reply_to = ?", (message_id,)).fetchall()
        self.assertEqual([row["subject"] for row in rows], ["do it"])

    def test_execute_job_applies_handoff_mid_run(self) -> None:
        message_id = self.enqueue()
        message = self.message_row(message_id)
        out_dir = self.home / "runtime" / "out" / "run_job"
        out_dir.mkdir(parents=True)
        result_path = out_dir / "result.json"
        script = (
            "import json, pathlib, sys\n"
            f"path = pathlib.Path({str(result_path)!r})\n"
            "path.write_text(json.dumps({'status': 'handoff', 'summary': 'delegating',"
            " 'next_actions': [{'to': 'main', 'type': 'task', 'subject': 'mid', 'body': 'go'}]}))\n"
            "print(json.dumps({'type': 'assistant.message', 'data': {'content': 'delegated'}}), flush=True)\n"
        )
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, project, mode, status, transcript_path, started_at)"
            " VALUES ('run_job', ?, 'main', NULL, 'job', 'running', ?, ?)",
            (message_id, str(self.home / "run.jsonl"), db.iso()),
        )
        seen: list[AgentResult] = []

        def on_handoff(partial: AgentResult) -> None:
            seen.append(partial)
            runner._handoff(
                self.conn, self.settings, self.org, self.agent, message, "run_job", partial, self.mailbox
            )

        execution = runner._execute_job(
            conn=self.conn,
            settings=self.settings,
            argv=[sys.executable, "-c", script],
            prompt="",
            cwd=self.home,
            env=dict(os.environ),
            log_path=self.home / "run.log",
            transcript_path=self.home / "run.jsonl",
            usage_path=self.home / "usage.json",
            run_id="run_job",
            message=message,
            timeout=60,
            on_start=None,
            result_path=result_path,
            on_handoff=on_handoff,
        )
        self.assertEqual(execution.exit_code, 0)
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0].status, "handoff")
        rows = self.conn.execute("SELECT subject FROM messages WHERE reply_to = ?", (message_id,)).fetchall()
        self.assertEqual([row["subject"] for row in rows], ["mid"])

    def test_execute_job_truncates_tool_output_to_budget(self) -> None:
        message_id = self.enqueue()
        message = self.message_row(message_id)
        out_dir = self.home / "runtime" / "out" / "run_job_ctx"
        out_dir.mkdir(parents=True)
        payload = "z" * 200
        script = (
            "import json, sys\n"
            "print(json.dumps({'type': 'tool.execution_start', 'data':"
            " {'toolName': 'bash', 'arguments': {}, 'toolCallId': 'c1'}}), flush=True)\n"
            "print(json.dumps({'type': 'tool.execution_complete', 'data':"
            " {'success': True, 'toolCallId': 'c1', 'result': {'content': '"
            + payload
            + "'}}}), flush=True)\n"
        )
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, project, mode, status, transcript_path, started_at)"
            " VALUES ('run_job_ctx', ?, 'main', NULL, 'job', 'running', ?, ?)",
            (message_id, str(self.home / "run_ctx.jsonl"), db.iso()),
        )

        execution = runner._execute_job(
            conn=self.conn,
            settings=self.settings,
            argv=[sys.executable, "-c", script],
            prompt="",
            cwd=self.home,
            env=dict(os.environ),
            log_path=self.home / "run_ctx.log",
            transcript_path=self.home / "run_ctx.jsonl",
            usage_path=self.home / "usage_ctx.json",
            run_id="run_job_ctx",
            message=message,
            timeout=60,
            on_start=None,
            result_path=out_dir / "result.json",
            budget=ContextBudget(50),
        )
        self.assertEqual(execution.exit_code, 0)
        self.assertIsNotNone(execution.context)
        self.assertEqual(execution.context["truncations"], 1)
        self.assertEqual(execution.context["limit"], 50)
        self.assertGreater(execution.context["omitted_bytes"], 0)

    def test_execute_job_flushed_event_batch_has_unique_seqs(self) -> None:
        message_id = self.enqueue()
        message = self.message_row(message_id)
        out_dir = self.home / "runtime" / "out" / "run_job_seq"
        out_dir.mkdir(parents=True)
        payload = "z" * 200
        script = (
            "import json, sys\n"
            "print(json.dumps({'type': 'tool.execution_start', 'data':"
            " {'toolName': 'bash', 'arguments': {}, 'toolCallId': 'c1'}}), flush=True)\n"
            "print(json.dumps({'type': 'tool.execution_complete', 'data':"
            " {'success': True, 'toolCallId': 'c1', 'result': {'content': '"
            + payload
            + "'}}}), flush=True)\n"
        )
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, project, mode, status, transcript_path, started_at)"
            " VALUES ('run_job_seq', ?, 'main', NULL, 'job', 'running', ?, ?)",
            (message_id, str(self.home / "run_seq.jsonl"), db.iso()),
        )

        execution = runner._execute_job(
            conn=self.conn,
            settings=self.settings,
            argv=[sys.executable, "-c", script],
            prompt="",
            cwd=self.home,
            env=dict(os.environ),
            log_path=self.home / "run_seq.log",
            transcript_path=self.home / "run_seq.jsonl",
            usage_path=self.home / "usage_seq.json",
            run_id="run_job_seq",
            message=message,
            timeout=60,
            on_start=None,
            result_path=out_dir / "result.json",
            budget=ContextBudget(50),
        )
        self.assertEqual(execution.exit_code, 0)
        rows = self.conn.execute(
            "SELECT seq, type, payload FROM events WHERE run_id = 'run_job_seq' ORDER BY rowid"
        ).fetchall()
        self.assertEqual(len(rows), 4)
        seqs = [row["seq"] for row in rows]
        self.assertEqual(len(seqs), len(set(seqs)), f"duplicate seq in batch: {seqs}")
        # Flush inserts in seq order so a live reader cannot observe the
        # higher-seq context.truncated side event before the main completion.
        self.assertEqual(seqs, sorted(seqs))
        self.assertEqual(
            [row["type"] for row in rows],
            [
                "tool.execution_start",
                "tool.execution_complete",
                "context.truncated",
                "result",
            ],
        )
        self.assertEqual(rows[1]["type"], "tool.execution_complete")
        self.assertEqual(rows[1]["seq"] + 1, rows[2]["seq"])
        # The script emitted no closing result event; the runner persists one
        # with the child's exit code so the transcript ends at the terminal row.
        result_payload = json.loads(rows[3]["payload"])
        self.assertEqual(result_payload["exitCode"], 0)
        self.assertTrue(result_payload.get("synthetic"))

    def test_execute_job_second_phase_continues_seq_and_ends_with_result(self) -> None:
        """Repair/retry phases share run_id; their seq must continue, not reset."""
        message_id = self.enqueue(subject="multi-phase seq")
        message = self.message_row(message_id)
        run_id = "run_job_phases"
        transcript = self.home / "run_phases.jsonl"
        out_dir = self.home / "runtime" / "out" / run_id
        out_dir.mkdir(parents=True)
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, project, mode, status, transcript_path, started_at)"
            " VALUES (?, ?, 'main', NULL, 'job', 'running', ?, ?)",
            (run_id, message_id, str(transcript), db.iso()),
        )

        def phase(script: str, name: str) -> None:
            runner._execute_job(
                conn=self.conn,
                settings=self.settings,
                argv=[sys.executable, "-c", script],
                prompt="",
                cwd=self.home,
                env=dict(os.environ),
                log_path=self.home / f"run_phases-{name}.log",
                transcript_path=transcript,
                usage_path=self.home / f"usage_{name}.json",
                run_id=run_id,
                message=message,
                timeout=60,
                on_start=None,
                result_path=out_dir / "result.json",
                budget=ContextBudget(50_000),
            )

        phase(
            "import json\n"
            "print(json.dumps({'type': 'session.start', 'data': {'sessionId': 's1'}}), flush=True)\n"
            "print(json.dumps({'type': 'assistant.message', 'data': {'content': 'first'}}), flush=True)\n",
            "primary",
        )
        phase(
            "import json\n"
            "print(json.dumps({'type': 'assistant.message', 'data': {'content': 'repair'}}), flush=True)\n"
            "print(json.dumps({'type': 'result', 'timestamp': '2026-12-27T15:29:20.050Z',"
            " 'exitCode': 0, 'usage': {}}), flush=True)\n",
            "repair",
        )

        rows = self.conn.execute(
            "SELECT seq, type, payload FROM events WHERE run_id = ? ORDER BY seq", (run_id,)
        ).fetchall()
        seqs = [row["seq"] for row in rows]
        self.assertEqual(len(seqs), len(set(seqs)), f"duplicate seq across phases: {seqs}")
        self.assertEqual(seqs, sorted(seqs))
        self.assertEqual(
            [row["type"] for row in rows],
            ["session.start", "assistant.message", "result", "assistant.message", "result"],
        )
        # The CLI's own result event is kept (not duplicated by a synthetic one)
        # and the transcript ends assistant.message -> result(exitCode 0).
        self.assertEqual(rows[-1]["type"], "result")
        self.assertFalse(json.loads(rows[-1]["payload"]).get("synthetic", False))
        self.assertEqual(json.loads(rows[-1]["payload"])["exitCode"], 0)
        self.assertEqual(rows[-2]["type"], "assistant.message")
        self.assertLess(rows[-2]["seq"], rows[-1]["seq"])

    def test_execute_job_long_tool_call_flushes_events_while_running(self) -> None:
        message_id = self.enqueue(subject="long tool call")
        message = self.message_row(message_id)
        run_id = "run_job_long_tool"
        transcript = self.home / "run_long_tool.jsonl"
        out_dir = self.home / "runtime" / "out" / run_id
        out_dir.mkdir(parents=True)
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, project, mode, status, transcript_path, started_at)"
            " VALUES (?, ?, 'main', NULL, 'job', 'running', ?, ?)",
            (run_id, message_id, str(transcript), db.iso()),
        )
        script = (
            "import json, time\n"
            "print(json.dumps({'type': 'tool.execution_start', 'data':"
            " {'toolName': 'bash', 'arguments': {'command': 'sleep 2'}, 'toolCallId': 'c1'}}),"
            " flush=True)\n"
            "time.sleep(2.0)\n"
            "print(json.dumps({'type': 'tool.execution_complete', 'data':"
            " {'success': True, 'toolCallId': 'c1'}}), flush=True)\n"
            "print(json.dumps({'type': 'assistant.message', 'data': {'content': 'done'}}), flush=True)\n"
        )
        outcome: dict = {}

        def run() -> None:
            try:
                outcome["result"] = runner._execute_job(
                    conn=self.conn,
                    settings=self.settings,
                    argv=[sys.executable, "-c", script],
                    prompt="",
                    cwd=self.home,
                    env=dict(os.environ),
                    log_path=self.home / "run_long_tool.log",
                    transcript_path=transcript,
                    usage_path=self.home / "usage_long_tool.json",
                    run_id=run_id,
                    message=message,
                    timeout=60,
                    on_start=None,
                    result_path=out_dir / "result.json",
                    budget=ContextBudget(50_000),
                )
            except Exception as exc:  # surfaced after join
                outcome["error"] = exc

        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        reader = db.connect(self.settings.db_path)
        try:
            seen_live = False
            deadline = time.monotonic() + 1.8
            while time.monotonic() < deadline and worker.is_alive():
                row = reader.execute(
                    "SELECT COUNT(*) AS n FROM events WHERE run_id = ? AND type = 'tool.execution_start'",
                    (run_id,),
                ).fetchone()
                if row["n"]:
                    seen_live = True
                    break
                time.sleep(0.05)
            self.assertTrue(
                seen_live,
                "pending batch was not flushed during the long tool call",
            )
        finally:
            reader.close()
            worker.join(timeout=15)
        self.assertNotIn("error", outcome, outcome.get("error"))
        self.assertEqual(outcome["result"].exit_code, 0)
        rows = self.conn.execute(
            "SELECT seq, type, payload FROM events WHERE run_id = ? ORDER BY seq", (run_id,)
        ).fetchall()
        seqs = [row["seq"] for row in rows]
        self.assertEqual(len(seqs), len(set(seqs)), f"duplicate seq: {seqs}")
        self.assertEqual(seqs, sorted(seqs))
        self.assertEqual(rows[-2]["type"], "assistant.message")
        self.assertEqual(rows[-1]["type"], "result")
        self.assertEqual(json.loads(rows[-1]["payload"])["exitCode"], 0)

    def test_execute_job_tees_stdout_and_stderr_into_log(self) -> None:
        message_id = self.enqueue()
        message = self.message_row(message_id)
        out_dir = self.home / "runtime" / "out" / "run_job_tee"
        out_dir.mkdir(parents=True)
        script = (
            "import json, sys\n"
            "print(json.dumps({'type': 'assistant.message', 'data': {'content': 'hello'}}), flush=True)\n"
            "print('stderr evidence', file=sys.stderr, flush=True)\n"
        )
        log_path = self.home / "run_tee.log"
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, project, mode, status, transcript_path, started_at)"
            " VALUES ('run_job_tee', ?, 'main', NULL, 'job', 'running', ?, ?)",
            (message_id, str(self.home / "run_tee.jsonl"), db.iso()),
        )
        execution = runner._execute_job(
            conn=self.conn,
            settings=self.settings,
            argv=[sys.executable, "-c", script],
            prompt="",
            cwd=self.home,
            env=dict(os.environ),
            log_path=log_path,
            transcript_path=self.home / "run_tee.jsonl",
            usage_path=self.home / "usage_tee.json",
            run_id="run_job_tee",
            message=message,
            timeout=60,
            on_start=None,
            result_path=out_dir / "result.json",
        )
        self.assertEqual(execution.exit_code, 0)
        logged = log_path.read_text(encoding="utf-8")
        self.assertIn('"assistant.message"', logged)
        self.assertIn("stderr evidence", logged)
        self.assertIn("stderr evidence", execution.stderr_tail)
        self.assertNotIn("assistant.message", execution.stderr_tail)

    def test_run_log_mirror_budget_drops_stdout_but_keeps_stderr(self) -> None:
        path = self.home / "run_bounded.log"
        line = json.dumps({"type": "assistant.message", "data": {"content": "x" * 60}})
        with runner.RunLog(path, mirror_limit_bytes=200) as log:
            for _ in range(50):
                log.stdout(line)
            log.stderr("stderr evidence")
            self.assertIn("stderr evidence", log.stderr_tail())
        text = path.read_text(encoding="utf-8")
        self.assertEqual(text.count(runlog.TRUNCATION_MARKER.format(limit=200)), 1)
        self.assertIn('"assistant.message"', text)
        self.assertLess(text.count('"assistant.message"'), 50)
        self.assertIn("stderr evidence", text)

    def test_truncated_mirror_log_ends_with_the_real_stop_cause(self) -> None:
        # The log's own tail feeds runs.error, last_error and error
        # classification. Once the mirror capped, the file used to end wherever
        # the budget ran out, so a verbose lane run stored a mid-JSON fragment
        # instead of its provider 400 (msg_179589128278737d419, 2026-11-28).
        path = self.home / "run_tail.log"
        noise = json.dumps({"type": "assistant.message", "data": {"content": "x" * 200}})
        cause = (
            "400 The `content[].thinking` in the thinking mode must be passed "
            "back to the API."
        )
        payload = json.dumps({"type": "session.error", "data": {"message": cause}})
        with runner.RunLog(path, mirror_limit_bytes=200) as log:
            for _ in range(50):
                log.stdout(noise)
            log.stdout(payload)
        text = path.read_text(encoding="utf-8")
        self.assertEqual(text.count(runlog.TRUNCATION_MARKER.format(limit=200)), 1)
        self.assertTrue(text.rstrip().splitlines()[-1].startswith("[agentsctl] stdout tail"))
        self.assertIn("content[].thinking", runner._tail(path, 500))

    def test_truncated_mirror_names_the_transcript_holding_the_full_stream(self) -> None:
        path = self.home / "run_tail_transcript.log"
        transcript = self.home / "transcripts" / "run_tail.jsonl"
        line = json.dumps({"type": "assistant.message", "data": {"content": "x" * 200}})
        with runner.RunLog(path, mirror_limit_bytes=200, transcript_path=transcript) as log:
            for _ in range(50):
                log.stdout(line)
        text = path.read_text(encoding="utf-8")
        self.assertIn(runlog.TRANSCRIPT_MARKER.format(transcript=transcript), text)
        self.assertTrue(text.rstrip().splitlines()[-1].startswith("[agentsctl] stdout tail"))

    def test_untruncated_mirror_adds_no_closing_lines(self) -> None:
        path = self.home / "run_short.log"
        with runner.RunLog(path, mirror_limit_bytes=4096) as log:
            log.stdout('{"n": 1}')
        text = path.read_text(encoding="utf-8")
        self.assertNotIn(runlog.CLOSING_MARKER.split("{")[0], text)
        self.assertEqual(text, '{"n": 1}\n')

    def test_run_log_mirror_budget_zero_mirrors_every_line(self) -> None:
        path = self.home / "run_unbounded.log"
        with runner.RunLog(path, mirror_limit_bytes=0) as log:
            for index in range(50):
                log.stdout(f'{{"n": {index}}}')
        text = path.read_text(encoding="utf-8")
        self.assertNotIn("truncated", text)
        self.assertEqual(len(text.splitlines()), 50)

    def test_execute_job_applies_mirror_budget_from_settings(self) -> None:
        message_id = self.enqueue()
        message = self.message_row(message_id)
        out_dir = self.home / "runtime" / "out" / "run_job_mirror"
        out_dir.mkdir(parents=True)
        script = (
            "import json, sys\n"
            "for i in range(200):\n"
            "    print(json.dumps({'type': 'assistant.message', 'data': {'content': 'x' * 100}}), flush=True)\n"
            "print('stderr evidence', file=sys.stderr, flush=True)\n"
        )
        log_path = self.home / "run_mirror.log"
        transcript_path = self.home / "run_mirror.jsonl"
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, project, mode, status, transcript_path, started_at)"
            " VALUES ('run_job_mirror', ?, 'main', NULL, 'job', 'running', ?, ?)",
            (message_id, str(transcript_path), db.iso()),
        )
        settings = Settings(
            home=self.home, file_env={}, env={"AGENTS_RUN_LOG_MIRROR_KIB": "1"}
        )
        execution = runner._execute_job(
            conn=self.conn,
            settings=settings,
            argv=[sys.executable, "-c", script],
            prompt="",
            cwd=self.home,
            env=dict(os.environ),
            log_path=log_path,
            transcript_path=transcript_path,
            usage_path=self.home / "usage_mirror.json",
            run_id="run_job_mirror",
            message=message,
            timeout=60,
            on_start=None,
            result_path=out_dir / "result.json",
        )
        self.assertEqual(execution.exit_code, 0)
        logged = log_path.read_text(encoding="utf-8")
        transcript = transcript_path.read_text(encoding="utf-8")
        self.assertIn("truncated", logged)
        self.assertIn("stderr evidence", logged)
        self.assertIn("stderr evidence", execution.stderr_tail)
        # 200 emitted events + the runner's synthetic terminal result row.
        transcript_lines = transcript.splitlines()
        self.assertEqual(len(transcript_lines), 201)
        self.assertEqual(json.loads(transcript_lines[-1])["type"], "result")
        self.assertLess(len(logged), len(transcript) // 5)


class CommandTests(OrgTestCase):
    def test_tool_scope_and_ask_user_flags_are_opt_in(self) -> None:
        message = self._message_dict(self.enqueue())
        base = runner.build_argv(
            settings=self.settings,
            agent=self.agent,
            project=None,
            message=message,
            profile_dir=self.home / "agents" / "main",
            out_dir=self.home / "runtime" / "out" / "run_1",
            session_id="s",
            resume=False,
            sandbox=False,
        )
        self.assertNotIn("--available-tools", base)
        self.assertNotIn("--excluded-tools", base)
        self.assertNotIn("--no-ask-user", base)
        agent = AgentConfig(
            name="main",
            available_tools=["bash", "edit"],
            excluded_tools=["web_fetch"],
            ask_user=False,
        )
        argv = runner.build_argv(
            settings=self.settings,
            agent=agent,
            project=None,
            message=message,
            profile_dir=self.home / "agents" / "main",
            out_dir=self.home / "runtime" / "out" / "run_1",
            session_id="s",
            resume=False,
            sandbox=False,
        )
        self.assertEqual(argv[argv.index("--available-tools") + 1], "bash,edit")
        self.assertEqual(argv[argv.index("--excluded-tools") + 1], "web_fetch")
        self.assertIn("--no-ask-user", argv)

    def test_retry_resume_policy(self) -> None:
        ok = types.SimpleNamespace(error=None, timed_out=False, spawn_failed=False)
        replay = types.SimpleNamespace(
            error="content[].thinking must be passed back", timed_out=False, spawn_failed=False
        )
        timeout = types.SimpleNamespace(error=None, timed_out=True, spawn_failed=False)
        self.assertTrue(runner.resume_after_failure(ok, self.settings))
        self.assertFalse(runner.resume_after_failure(replay, self.settings))
        self.assertFalse(runner.resume_after_failure(timeout, self.settings))
        # A run with an ordinary truncated tail can still be a provider 400:
        # only its session.error events carry the marker, so the caller passes
        # the event-based verdict in and resume must stand down.
        self.assertFalse(
            runner.resume_after_failure(ok, self.settings, thinking_400=True)
        )
        always = mock.Mock()
        always.get.return_value = "always"
        self.assertTrue(
            runner.resume_after_failure(ok, always, thinking_400=True),
            "an explicit AGENTS_RETRY_RESUME=always still wins",
        )

    def test_cli_version_pin(self) -> None:
        from agentsctl import version_pin

        self.assertEqual(version_pin.pinned_version(), "1.0.129")
        self.assertTrue(version_pin.matches("copilot 1.0.129"))
        self.assertFalse(version_pin.matches("copilot 1.0.101"))
        self.assertTrue(version_pin.is_newer("copilot 1.0.130", "1.0.129"))
        self.assertFalse(version_pin.is_newer("copilot 1.0.101", "1.0.129"))
        self.assertFalse(version_pin.is_newer("garbage", "1.0.129"))
        from agentsctl import hooks

        self.assertIn("tool.pre", hooks.HOOK_EVENTS)

    def test_cli_identity_separates_the_launcher_label_from_the_payload(self) -> None:
        """2026-12-04: the 1.0.119 shim runs the 1.0.120 payload, while
        session.start records the label, so an audit by banner misclassifies the run."""
        from agentsctl import version_pin

        root = self.home / "runtime" / "cli" / "1.0.119" / "node_modules"
        launcher = root / ".bin" / "copilot"
        launcher.parent.mkdir(parents=True, exist_ok=True)
        launcher.write_text("#!/bin/sh\necho 'GitHub Copilot CLI 1.0.120.'\n", encoding="utf-8")
        launcher.chmod(0o755)
        (root / "@github" / "copilot").mkdir(parents=True)
        (root / "@github" / "copilot" / "package.json").write_text(
            json.dumps({"name": "@github/copilot", "version": "1.0.119"}), encoding="utf-8"
        )

        identity = version_pin.cli_identity(launcher)
        self.assertEqual(identity["label"], "1.0.119")
        self.assertEqual(identity["effective"], "1.0.120")
        self.assertEqual(version_pin.version_token("GitHub Copilot CLI 1.0.118-2."), "1.0.118-2")

        fields = runner.cli_trace_fields(str(launcher))
        self.assertEqual(fields["cli_label"], "1.0.119")
        self.assertEqual(fields["cli_effective"], "1.0.120")

    def test_per_lane_cli_version_selects_a_versioned_launcher(self) -> None:
        message = self._message_dict(self.enqueue())
        agent = AgentConfig(name="main", cli_version="1.0.118-2")
        argv = runner.build_argv(
            settings=self.settings,
            agent=agent,
            project=None,
            message=message,
            profile_dir=self.home / "agents" / "main",
            out_dir=self.home / "runtime" / "out" / "run_1",
            session_id="s",
            resume=False,
            sandbox=False,
        )
        expected = (
            self.home / "runtime" / "cli" / "1.0.118-2"
            / "node_modules" / ".bin" / "copilot"
        )
        self.assertEqual(argv[0], str(expected))
        # Every lane without an override keeps the global launcher.
        self.assertEqual(
            runner.cli_bin(self.settings, AgentConfig(name="main")),
            self.settings.copilot_bin,
        )

    def test_per_lane_cli_version_honours_the_versions_root_override(self) -> None:
        settings = Settings(
            home=self.home, file_env={}, env={"AGENTS_CLI_VERSIONS_DIR": "/opt/copilot-cli"}
        )
        agent = AgentConfig(name="main", cli_version="1.0.118-2")
        self.assertEqual(
            runner.cli_bin(settings, agent),
            "/opt/copilot-cli/1.0.118-2/node_modules/.bin/copilot",
        )

    def test_per_lane_cli_version_is_a_semver(self) -> None:
        from agentsctl import version_pin

        self.assertTrue(version_pin.is_cli_version("1.0.118-2"))
        self.assertTrue(version_pin.is_cli_version("1.0.117"))
        self.assertFalse(version_pin.is_cli_version("1.0"))
        self.assertFalse(version_pin.is_cli_version("1.0.118 beta"))
        self.assertTrue(version_pin.matches_version("GitHub Copilot CLI 1.0.118-2.", "1.0.118-2"))
        self.assertFalse(version_pin.matches_version("GitHub Copilot CLI 1.0.118-1.", "1.0.118-2"))

        path = self.home / "org.json"
        path.write_text(
            json.dumps({"agents": {"main": {"cli_version": "1.0.118 beta"}}}), encoding="utf-8"
        )
        with self.assertRaises(ConfigError):
            Org.load(path)

    def test_allow_all_and_session_flags(self) -> None:
        message = self._message_dict(self.enqueue())
        argv = runner.build_argv(
            settings=self.settings,
            agent=self.agent,
            project=None,
            message=message,
            profile_dir=self.home / "agents" / "main",
            out_dir=self.home / "runtime" / "out" / "run_1",
            session_id="session-1",
            resume=False,
            sandbox=False,
        )
        self.assertIn("--allow-all", argv)
        self.assertEqual(argv[argv.index("--session-id") + 1], "session-1")
        self.assertNotIn("--resume", argv)
        self.assertEqual(argv[argv.index("--agent") + 1], "main")
        self.assertEqual(argv[argv.index("--secret-env-vars") + 1], runner.DEFAULT_SECRETS)
        self.assertNotIn("--sandbox", argv)

    def test_quoted_subject_is_sanitized_and_bounded_in_name(self) -> None:
        message = self._message_dict(
            self.enqueue(subject='Fix red tests on PR #249 (id="follow" missing) ' + "x" * 200)
        )
        argv = runner.build_argv(
            settings=self.settings,
            agent=self.agent,
            project=None,
            message=message,
            profile_dir=self.home / "agents" / "main",
            out_dir=self.home / "runtime" / "out" / "run_1",
            session_id="session-1",
            resume=False,
            sandbox=False,
        )
        name = argv[argv.index("--name") + 1]
        self.assertNotIn('"', name)
        self.assertNotIn("'", name)
        self.assertLessEqual(len(name), runner.SESSION_NAME_MAX)
        self.assertRegex(name, r"^[A-Za-z0-9 ._#-]+$")
        self.assertIn("Fix red tests on PR #249", name)

    def test_project_overrides_allow_and_unions_deny(self) -> None:
        agent = AgentConfig(name="main", allow=["all"], deny=["write(copilot.env)"])
        project = ProjectConfig(slug="demo", allow=["write"], deny=["shell(gh pr merge)"])
        message = self._message_dict(self.enqueue(project="demo"))
        argv = runner.build_argv(
            settings=self.settings,
            agent=agent,
            project=project,
            message=message,
            profile_dir=self.home / "agents" / "main",
            out_dir=self.home / "runtime" / "out" / "run_1",
            session_id="s",
            resume=True,
            sandbox=True,
        )
        self.assertNotIn("--allow-all", argv)
        self.assertEqual(argv.count("--allow-tool"), 1)
        self.assertEqual(argv[argv.index("--allow-tool") + 1], "write")
        denies = [argv[i + 1] for i, item in enumerate(argv) if item == "--deny-tool"]
        self.assertIn("write(copilot.env)", denies)
        self.assertIn("shell(gh pr merge)", denies)
        self.assertIn("--resume", argv)
        self.assertIn("--sandbox", argv)

    def test_prompt_contains_contract_and_body(self) -> None:
        message_id = self.enqueue(subject="hello", body="the body text")
        message = self.message_row(message_id)
        result_path = self.home / "runtime" / "out" / "run_x" / "result.json"
        prompt = prompts.build_prompt(
            agent=self.agent,
            project=None,
            message=message,
            org=self.org,
            home=self.home,
            result_path=result_path,
            cwd=self.home,
        )
        self.assertIn(str(result_path), prompt)
        self.assertIn("the body text", prompt)
        self.assertIn("next_actions", prompt)
        self.assertIn("registered project slug", prompt)
        self.assertIn("Do not put `project`", prompt)
        self.assertIn("never emit type `note` with an empty `url`", prompt)
        self.assertIn("A verified no-work tick may have no deliverable to cite", prompt)
        self.assertIn("agents/<agent>/memory/journal/YYYY-MM-DD.md", prompt)
        self.assertIn(message_id, prompt)

    def test_prompt_warns_that_a_backgrounded_shell_kills_the_run(self) -> None:
        """Root cause of the provider 400: a shell outliving initial_wait.

        The synthetic tool-calling turn injected when a background shell
        completes carries no thinking block, and DeepSeek rejects the next
        request (upstream github/copilot-cli#4946). The prompt has to warn every
        role off backgrounding, not only the lane that last died.
        """
        prompt = prompts.build_prompt(
            agent=self.agent,
            project=None,
            message=self.message_row(self.enqueue(subject="hi", body="body")),
            org=self.org,
            home=self.home,
            result_path=self.home / "runtime" / "out" / "run_x" / "result.json",
            cwd=self.home,
        )
        self.assertIn("# Long-running commands", prompt)
        self.assertIn("initial_wait` 300-600", prompt)
        self.assertIn("github/copilot-cli#4946", prompt)
        self.assertIn('mode="async"', prompt)

    def test_prompt_injects_compacted_history_and_records_metrics(self) -> None:
        history = _twenty_turn_history()
        result_path = self.home / "runtime" / "out" / "run_x" / "result.json"
        meta: dict = {}
        prompt = prompts.build_prompt(
            agent=self.agent,
            project=None,
            message=self.message_row(self.enqueue(subject="hi", body="body")),
            org=self.org,
            home=self.home,
            result_path=result_path,
            cwd=self.home,
            settings=self.settings,
            meta=meta,
            history=history,
        )
        self.assertIn("Prior turns (compacted)", prompt)
        self.assertIn("first user message", prompt)
        self.assertIn("turn 19 reply", prompt)
        self.assertIn("[tool result elided: bash call c0,", prompt)
        # Exactly the ten kept turns still carry their payload; the ten older
        # ones were stubbed.
        self.assertEqual(10, prompt.count("[tool result elided: bash call"))
        self.assertEqual(10 * 400, prompt.count("tool output line\n"))
        self.assertEqual(meta["history_compacted"], 10)
        self.assertGreater(meta["history_saved_bytes"], 0)
        self.assertEqual(meta["history_keep_turns"], 10)
        # Static prefix (system prompt) is unchanged by compaction.
        plain = prompts.build_prompt(
            agent=self.agent,
            project=None,
            message=self.message_row(self.enqueue(subject="hi", body="body")),
            org=self.org,
            home=self.home,
            result_path=result_path,
            cwd=self.home,
            settings=self.settings,
        )
        self.assertEqual(
            prompt.split(prompts.CACHE_BREAKPOINT)[0],
            plain.split(prompts.CACHE_BREAKPOINT)[0],
        )

    def test_prompt_run_budget_evicts_oldest_history_into_spill(self) -> None:
        # SI-119: after compaction the retained tool payloads still exceed the
        # run ceiling, so the oldest are evicted to a resolvable spill file and
        # the newest turns survive. The static prefix stays byte-identical.
        self.agent.context_max_bytes = 6000
        meta: dict = {}
        spill_root = self.home / "runtime" / "runs" / "run_x"
        prompt = prompts.build_prompt(
            agent=self.agent,
            project=None,
            message=self.message_row(self.enqueue(subject="hi", body="body")),
            org=self.org,
            home=self.home,
            result_path=self.home / "runtime" / "out" / "run_x" / "result.json",
            cwd=self.home,
            settings=self.settings,
            meta=meta,
            history=_twenty_turn_history(),
            spill_dir=spill_root,
        )
        self.assertEqual(6000, meta["history_run_budget"])
        self.assertGreater(meta["history_evicted"], 0)
        self.assertGreater(meta["history_evicted_bytes"], 0)
        self.assertEqual(0, meta["history_unresolved_spills"])
        self.assertTrue(meta["history_spill_paths"])
        for path in meta["history_spill_paths"]:
            self.assertTrue(Path(path).is_file(), path)
            self.assertEqual(spill_root.resolve(), Path(path).parent)
        self.assertIn("turn 19 reply", prompt)
        self.assertIn("[tool result evicted:", prompt)

    def test_fresh_session_replay_emits_history_turns_and_a_compacted_stub(self) -> None:
        # SI-120 liveness: a fresh session with a prior K-turn attempt reads the
        # stored conversation, replays it, and compacts the older tool payloads.
        # The counters that prove it in production are history_turns and
        # history_compacted in prompt meta.
        message_id = self.enqueue(subject="retry", body="body")
        prior_run = "run_si120_prior"
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, started_at) VALUES (?, ?, 'main', ?)",
            (prior_run, message_id, "2026-12-10T00:00:00Z"),
        )
        for seq, event in enumerate(_twenty_turn_history(), start=1):
            self.conn.execute(
                "INSERT INTO events(run_id, seq, ts, type, payload) VALUES (?, ?, ?, ?, ?)",
                (prior_run, seq, "2026-12-10T00:00:00Z", event["type"], json.dumps(event)),
            )
        self.conn.commit()

        replayed = replay.history_for(self.conn, message_id)
        self.assertTrue(replayed)
        meta: dict = {}
        prompt = prompts.build_prompt(
            agent=self.agent,
            project=None,
            message=self.message_row(message_id),
            org=self.org,
            home=self.home,
            result_path=self.home / "runtime" / "out" / "run_si120" / "result.json",
            cwd=self.home,
            settings=self.settings,
            meta=meta,
            history=replayed,
            spill_dir=self.home / "runtime" / "runs" / "run_si120",
        )
        self.assertEqual(20, meta["history_turns"])
        self.assertEqual(10, meta["history_turns_compacted"])
        self.assertEqual(10, meta["history_compacted"])
        self.assertGreater(meta["history_saved_bytes"], 0)
        self.assertIn("# Prior turns (compacted)", prompt)
        self.assertIn("[tool result elided: bash call c0,", prompt)
        self.assertIn("turn 19 reply", prompt)

    def test_run_env_scopes_agent_identity(self) -> None:
        env = runner.run_env(self.settings, self.agent, self.home / "agents" / "main")
        self.assertEqual(env["AGENTS_AGENT"], "main")
        self.assertIn("COPILOT_CUSTOM_INSTRUCTIONS_DIRS", env)
        self.assertIn(str(self.home / "agents" / "main"), env["COPILOT_CUSTOM_INSTRUCTIONS_DIRS"])
        self.assertIn(str(self.home / "shared"), env["COPILOT_CUSTOM_INSTRUCTIONS_DIRS"])

    def test_session_plan_and_replay_detection(self) -> None:
        message = {"session_id": "s1"}
        session_id, resume = runner.session_plan(message, self.settings)
        self.assertEqual((session_id, resume), ("s1", True))
        never = Settings(home=self.home, file_env={"AGENTS_SESSION_RESUME": "never"}, env={})
        session_id, resume = runner.session_plan(message, never)
        self.assertNotEqual(session_id, "s1")
        self.assertFalse(resume)
        session_id, resume = runner.session_plan({"session_id": None}, self.settings)
        self.assertTrue(session_id)
        self.assertFalse(resume)
        self.assertTrue(
            runner.is_replay_error(
                "400 The `content[].thinking` in the thinking mode must be passed back to the API."
            )
        )
        self.assertFalse(runner.is_replay_error("copilot exited with code 1"))

    def test_plan_session_skips_resume_when_cwd_changed(self) -> None:
        conn = sqlite3.connect(":memory:")
        conn.execute(
            "CREATE TABLE runs (id TEXT, session_id TEXT, workdir TEXT, started_at TEXT)"
        )
        conn.execute(
            "INSERT INTO runs VALUES ('r1', 's1', ?, '2026-01-01T00:00:00Z')",
            (str(self.home / "worktrees" / "one"),),
        )
        message = {"session_id": "s1"}
        self.assertEqual(
            runner.plan_session(
                message, self.settings, conn=conn, cwd=self.home / "worktrees" / "one"
            ),
            ("s1", True, None),
        )
        moved = runner.plan_session(
            message, self.settings, conn=conn, cwd=self.home / "worktrees" / "two"
        )
        self.assertNotEqual(moved[0], "s1")
        self.assertFalse(moved[1])
        self.assertEqual(moved[2], "cwd_changed")
        # With no prior run on record there is nothing to compare; resume.
        self.assertEqual(
            runner.plan_session(
                {"session_id": "s2"}, self.settings, conn=conn, cwd=self.home
            ),
            ("s2", True, None),
        )

    def test_cli_add_dirs_ignore_the_per_run_out_dir(self) -> None:
        message = self._message_dict(self.enqueue())

        def added(argv):
            return [argv[i + 1] for i, item in enumerate(argv) if item == "--add-dir"]

        job = []
        acp = []
        for name in ("run_a", "run_b"):
            out_dir = self.home / "runtime" / "out" / name
            job.append(
                added(
                    runner.build_argv(
                        settings=self.settings,
                        agent=self.agent,
                        project=None,
                        message=message,
                        profile_dir=self.home / "agents" / "main",
                        out_dir=out_dir,
                        session_id="s",
                        resume=True,
                        sandbox=False,
                    )
                )
            )
            acp.append(
                added(
                    runner.build_acp_argv(
                        settings=self.settings,
                        agent=self.agent,
                        project=None,
                        profile_dir=self.home / "agents" / "main",
                        out_dir=out_dir,
                    )
                )
            )
        self.assertEqual(job[0], job[1], "attempts must not change the CLI environment")
        self.assertEqual(acp[0], acp[1])
        for argv in (job[0], acp[0]):
            self.assertIn(str(self.settings.out_dir), argv)
            self.assertNotIn(str(self.home / "runtime" / "out" / "run_a"), argv)

    def test_reasoning_effort_flag(self) -> None:
        agent = AgentConfig(name="main", allow=["all"], reasoning_effort="none")
        message = self._message_dict(self.enqueue())
        argv = runner.build_argv(
            settings=self.settings,
            agent=agent,
            project=None,
            message=message,
            profile_dir=self.home / "agents" / "main",
            out_dir=self.home / "runtime" / "out" / "run_1",
            session_id="s",
            resume=False,
            sandbox=False,
        )
        self.assertEqual(argv[argv.index("--reasoning-effort") + 1], "none")

    def test_single_supervisor_lock(self) -> None:
        from agentsctl.supervisor import Supervisor

        first = Supervisor(self.settings, self.org)
        second = Supervisor(self.settings, self.org)
        try:
            with first.lock() as acquired:
                self.assertTrue(acquired)
                with second.lock() as second_acquired:
                    self.assertFalse(second_acquired)
            with second.lock() as acquired_after:
                self.assertTrue(acquired_after)
        finally:
            first.close()
            second.close()

    def _message_dict(self, message_id: str) -> dict:
        row = self.message_row(message_id)
        return {key: row[key] for key in row.keys()}

    def test_project_checkout_is_added_as_dir(self) -> None:
        checkout = self.home / "checkout"
        checkout.mkdir()
        project = ProjectConfig(slug="demo", path=str(checkout))
        message = self._message_dict(self.enqueue(project="demo"))
        argv = runner.build_argv(
            settings=self.settings,
            agent=self.agent,
            project=project,
            message=message,
            profile_dir=self.home / "agents" / "main",
            out_dir=self.home / "runtime" / "out" / "run_1",
            session_id="s",
            resume=False,
            sandbox=False,
        )
        added = [argv[i + 1] for i, item in enumerate(argv) if item == "--add-dir"]
        self.assertIn(str(checkout), added)

    def test_extra_workspace_dirs_are_added_as_dir(self) -> None:
        sibling = self.home / "projects"
        sibling.mkdir()
        message = self._message_dict(self.enqueue())
        argv = runner.build_argv(
            settings=self.settings,
            agent=self.agent,
            project=None,
            message=message,
            profile_dir=self.home / "agents" / "main",
            out_dir=self.home / "runtime" / "out" / "run_1",
            session_id="s",
            resume=False,
            sandbox=True,
            extra_dirs=[sibling],
        )
        added = [argv[i + 1] for i, item in enumerate(argv) if item == "--add-dir"]
        self.assertIn(str(sibling), added)

    def test_resolve_extra_dirs_merges_config_and_env(self) -> None:
        configured = self.home / "configured"
        from_env = self.home / "from-env"
        configured.mkdir()
        from_env.mkdir()
        source = self.home / "org.json"
        source.write_text(
            json.dumps(
                {
                    "agents": {"main": {}},
                    "workspace": {"extra_dirs": [str(configured)]},
                }
            ),
            encoding="utf-8",
        )
        org = Org(
            agents={"main": self.agent},
            projects={},
            schedules=[],
            defaults={},
            source=source,
            extra_dirs=["/stale"],
        )
        settings = Settings(
            home=self.home,
            file_env={},
            env={"AGENTS_EXTRA_DIRS": str(from_env)},
        )
        self.assertEqual(runner.resolve_extra_dirs(settings, org), [configured, from_env])

    def test_org_load_reads_workspace_extra_dirs(self) -> None:
        path = self.home / "org.json"
        path.write_text(
            json.dumps(
                {
                    "agents": {"main": {}},
                    "workspace": {"extra_dirs": ["/srv/projects"]},
                }
            ),
            encoding="utf-8",
        )
        org = Org.load(path)
        self.assertEqual(org.extra_dirs, ["/srv/projects"])

    def test_resolve_extra_dirs_resolves_checkout_relative_entries(self) -> None:
        org_home = self.home / "projects" / "agents"
        org_home.mkdir(parents=True)
        sibling = self.home / "projects" / "sibling"
        sibling.mkdir()
        source = org_home / "org.json"
        source.write_text(
            json.dumps(
                {"agents": {"main": {}}, "workspace": {"extra_dirs": ["../sibling"]}}
            ),
            encoding="utf-8",
        )
        org = Org(
            agents={"main": self.agent},
            projects={},
            schedules=[],
            defaults={},
            source=source,
            extra_dirs=["../sibling"],
        )
        settings = Settings(home=org_home, file_env={}, env={})
        self.assertEqual(runner.resolve_extra_dirs(settings, org), [sibling.resolve()])

    def test_cli_workspace_add_and_remove(self) -> None:
        config_dir = self.home / "system" / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "org.json").write_text(
            json.dumps({"agents": {"main": {}}, "projects": {}, "schedules": []}),
            encoding="utf-8",
        )
        target = self.home / "sibling"
        target.mkdir()
        base = argparse.Namespace(home=str(self.home), workspace_command="add", path="sibling")
        self.assertEqual(cli.cmd_workspace(base), 0)
        org = Org.load(self.home / "system" / "config" / "org.json")
        self.assertIn(str(target), org.extra_dirs)
        base.workspace_command = "remove"
        self.assertEqual(cli.cmd_workspace(base), 0)
        org = Org.load(self.home / "system" / "config" / "org.json")
        self.assertNotIn(str(target), org.extra_dirs)

    def test_cli_workspace_add_creates_missing_directory(self) -> None:
        config_dir = self.home / "system" / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "org.json").write_text(
            json.dumps({"agents": {"main": {}}, "projects": {}, "schedules": []}),
            encoding="utf-8",
        )
        target = self.home / "later" / "nested"
        base = argparse.Namespace(home=str(self.home), workspace_command="add", path=str(target))
        self.assertEqual(cli.cmd_workspace(base), 0)
        self.assertTrue(target.is_dir())
        org = Org.load(self.home / "system" / "config" / "org.json")
        self.assertIn(str(target), org.extra_dirs)

    def test_cli_work_has_work_agent_ignores_other_queues(self) -> None:
        config_dir = self.home / "system" / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "org.json").write_text(
            json.dumps({"agents": {"main": {}}, "projects": {}, "schedules": []}),
            encoding="utf-8",
        )
        # Another agent's queued work must not block a self-driven tick.
        self.enqueue(to="generalist")
        base = argparse.Namespace(home=str(self.home), work_command="has-work", json=False, agent="main")
        self.assertEqual(cli.cmd_work(base), 0)
        # The agent's own queued message does block it.
        self.enqueue()
        self.assertEqual(cli.cmd_work(base), 1)

    def test_cli_work_has_work_backlog_idle_blocks_while_si_item_in_progress(self) -> None:
        config_dir = self.home / "system" / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "org.json").write_text(
            json.dumps({"agents": {"main": {}}, "projects": {}, "schedules": []}),
            encoding="utf-8",
        )
        (config_dir / "schedules.json").write_text(
            json.dumps([{"id": "sched_self_improvement", "agent": "main", "every": "15m", "enabled": True}]),
            encoding="utf-8",
        )
        (self.home / "org").mkdir(parents=True, exist_ok=True)
        doc = self.home / "org" / "SELF-IMPROVEMENT.md"
        doc.write_text(
            "# Self-improvement loop\n\n## Backlog\n\n"
            "| ID | Area | Item | Size | Status | Notes |\n"
            "|---|---|---|---|---|---|\n"
            "| SI-001 | tooling | in flight item | S | in_progress | owner ops |\n"
            "| SI-002 | tooling | next item | S | ready | |\n",
            encoding="utf-8",
        )
        base = argparse.Namespace(
            home=str(self.home),
            work_command="has-work",
            json=True,
            agent="main",
            backlog_idle=True,
        )

        def run() -> tuple[int, dict]:
            import contextlib
            import io

            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                code = cli.cmd_work(base)
            return code, json.loads(buffer.getvalue())

        # One SI item in flight: the tick is skipped even though main is idle.
        code, payload = run()
        self.assertEqual(code, 1)
        self.assertTrue(payload["agent_free"])
        self.assertFalse(payload["backlog_idle"])
        self.assertFalse(payload["work"])
        self.assertEqual(payload["backlog_in_progress"], ["SI-001"])

        # Once the in-flight row finishes and a ready row exists, the tick runs.
        doc.write_text(
            doc.read_text(encoding="utf-8").replace(
                "| SI-001 | tooling | in flight item | S | in_progress | owner ops |",
                "| SI-001 | tooling | in flight item | S | done 2026-12-20 | owner ops |",
            ),
            encoding="utf-8",
        )
        code, payload = run()
        self.assertEqual(code, 0)
        self.assertTrue(payload["backlog_idle"])
        self.assertEqual(payload["backlog_in_progress"], [])

    def test_cli_work_has_work_backlog_max_in_progress_tops_up_to_depth(self) -> None:
        import contextlib
        import io

        config_dir = self.home / "system" / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "org.json").write_text(
            json.dumps({"agents": {"main": {}}, "projects": {}, "schedules": []}),
            encoding="utf-8",
        )
        (config_dir / "schedules.json").write_text(
            json.dumps([{"id": "sched_self_improvement", "agent": "main", "every": "15m", "enabled": True}]),
            encoding="utf-8",
        )
        (self.home / "org").mkdir(parents=True, exist_ok=True)
        doc = self.home / "org" / "SELF-IMPROVEMENT.md"

        def write_rows(in_progress: int) -> None:
            rows = []
            for index in range(1, 5):
                state = "in_progress" if index <= in_progress else "ready"
                rows.append(
                    f"| SI-00{index} | tooling | item {index} | S | {state} | owner ops |"
                )
            doc.write_text(
                "# Self-improvement loop\n\n## Backlog\n\n"
                "| ID | Area | Item | Size | Status | Notes |\n"
                "|---|---|---|---|---|---|\n"
                + "\n".join(rows)
                + "\n",
                encoding="utf-8",
            )

        def run(max_in_progress: int | None = None, backlog_idle: bool = True) -> tuple[int, dict]:
            namespace = argparse.Namespace(
                home=str(self.home),
                work_command="has-work",
                json=True,
                agent="main",
                backlog_idle=backlog_idle,
            )
            if max_in_progress is not None:
                namespace.backlog_max_in_progress = max_in_progress
            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                code = cli.cmd_work(namespace)
            return code, json.loads(buffer.getvalue())

        write_rows(0)
        code, payload = run(3)
        self.assertEqual(code, 0)
        self.assertTrue(payload["backlog_idle"])
        self.assertEqual(payload["backlog_max_in_progress"], 3)
        self.assertEqual(payload["backlog_in_progress"], [])

        for count in (1, 2):
            write_rows(count)
            code, payload = run(3)
            self.assertEqual(code, 0, f"depth 3 should top up with {count} in progress")
            self.assertTrue(payload["backlog_idle"])
            self.assertEqual(
                payload["backlog_in_progress"],
                [f"SI-00{index}" for index in range(1, count + 1)],
            )

        write_rows(3)
        code, payload = run(3)
        self.assertEqual(code, 1)
        self.assertFalse(payload["backlog_idle"])
        self.assertEqual(payload["backlog_in_progress"], ["SI-001", "SI-002", "SI-003"])

        # Absent flag keeps single-flight: one in-progress row already blocks.
        write_rows(1)
        code, payload = run()
        self.assertEqual(code, 1)
        self.assertFalse(payload["backlog_idle"])
        self.assertEqual(payload["backlog_max_in_progress"], 1)
        self.assertEqual(payload["backlog_in_progress"], ["SI-001"])
        code, payload = run(1)
        self.assertEqual(code, 1)
        self.assertEqual(payload["backlog_max_in_progress"], 1)

        # The depth flag alone implies the backlog check.
        write_rows(1)
        code, payload = run(3, backlog_idle=False)
        self.assertEqual(code, 0)
        self.assertTrue(payload["backlog_idle"])

        with self.assertRaises(cli.ConfigError):
            run(0)

    def test_cli_work_has_work_backlog_conflict_fails_visibly(self) -> None:
        import contextlib
        import io

        config_dir = self.home / "system" / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "org.json").write_text(
            json.dumps({"agents": {"main": {}, "ops": {}}, "projects": {}, "schedules": []}),
            encoding="utf-8",
        )
        (self.home / "org").mkdir(parents=True, exist_ok=True)
        doc = self.home / "org" / "SELF-IMPROVEMENT.md"
        doc.write_text(
            "# Self-improvement loop\n\n## Backlog\n\n"
            "| ID | Area | Item | Size | Status | Notes |\n"
            "|---|---|---|---|---|---|\n"
            "<<<<<<< Updated upstream\n"
            "| SI-216 | skills | item | S | done 2026-12-21 | owner ops |\n"
            "=======\n"
            "| SI-216 | skills | item | S | in_progress | owner ops |\n"
            ">>>>>>> Stashed changes\n"
            "| SI-219 | tooling | item | S | ready | owner ops |\n",
            encoding="utf-8",
        )
        namespace = argparse.Namespace(
            home=str(self.home),
            work_command="has-work",
            json=True,
            agent="main",
            backlog_idle=True,
            backlog_max_in_progress=3,
        )
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.cmd_work(namespace)
        payload = json.loads(out.getvalue())
        self.assertEqual(code, 2)
        self.assertFalse(payload["work"])
        self.assertNotIn("backlog_idle", payload)
        self.assertIn("conflict marker", payload["backlog_error"])
        self.assertIn("duplicate id SI-216", payload["backlog_error"])
        self.assertIn("error: backlog:", err.getvalue())

    def test_cli_work_has_work_backlog_stale_fails_visibly(self) -> None:
        import contextlib
        import io

        config_dir = self.home / "system" / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "org.json").write_text(
            json.dumps({"agents": {"main": {}, "ops": {}}, "projects": {}, "schedules": []}),
            encoding="utf-8",
        )
        (self.home / "org").mkdir(parents=True, exist_ok=True)
        (self.home / "org" / "SELF-IMPROVEMENT.md").write_text(
            "# Self-improvement loop\n\n## Backlog\n\n"
            "| ID | Area | Item | Size | Status | Notes |\n"
            "|---|---|---|---|---|---|\n"
            "| SI-219 | tooling | item | S | ready | owner ops |\n",
            encoding="utf-8",
        )
        namespace = argparse.Namespace(
            home=str(self.home),
            work_command="has-work",
            json=True,
            agent="main",
            backlog_idle=True,
            backlog_max_in_progress=3,
        )
        stale = "org/SELF-IMPROVEMENT.md is 2 commit(s) behind origin/main; run ./agentsctl update"
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(backlog, "stale_ref", return_value=stale):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.cmd_work(namespace)
        payload = json.loads(out.getvalue())
        self.assertEqual(code, 2)
        self.assertFalse(payload["work"])
        self.assertNotIn("backlog_idle", payload)
        self.assertEqual(payload["backlog_error"], stale)
        self.assertIn("error: backlog:", err.getvalue())

    def test_cli_work_has_work_depth_three_keeps_three_ops_si_tasks_in_flight(self) -> None:
        import contextlib
        import io

        config_dir = self.home / "system" / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "org.json").write_text(
            json.dumps({"agents": {"main": {}, "ops": {}}, "projects": {}, "schedules": []}),
            encoding="utf-8",
        )
        (config_dir / "schedules.json").write_text(
            json.dumps([{"id": "sched_self_improvement", "agent": "main", "every": "15m", "enabled": True}]),
            encoding="utf-8",
        )
        (self.home / "org").mkdir(parents=True, exist_ok=True)
        rows = [
            f"| SI-22{index} | tooling | item {index} | S | in_progress | owner ops |"
            for index in (1, 2, 3)
        ]
        (self.home / "org" / "SELF-IMPROVEMENT.md").write_text(
            "# Self-improvement loop\n\n## Backlog\n\n"
            "| ID | Area | Item | Size | Status | Notes |\n"
            "|---|---|---|---|---|---|\n"
            + "\n".join(rows)
            + "\n",
            encoding="utf-8",
        )
        # main already dispatched one task per in_progress row; ops has all three
        # queued, so the pipeline needs no new tick and no row-close formality.
        for index in (1, 2, 3):
            self.enqueue(to="ops", subject=f"SI-22{index}", refs={"backlog": f"SI-22{index}"})
        namespace = argparse.Namespace(
            home=str(self.home),
            work_command="has-work",
            json=True,
            agent="main",
            backlog_idle=True,
            backlog_max_in_progress=3,
        )
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.cmd_work(namespace)
        payload = json.loads(out.getvalue())
        self.assertEqual(code, 1)
        self.assertTrue(payload["agent_free"])
        self.assertFalse(payload["backlog_idle"])
        self.assertEqual(payload["backlog_in_progress"], ["SI-221", "SI-222", "SI-223"])
        ops = argparse.Namespace(
            home=str(self.home),
            work_command="has-work",
            json=True,
            idle_agent="ops",
        )
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.cmd_work(ops)
        payload = json.loads(out.getvalue())
        self.assertEqual(code, 1)
        self.assertFalse(payload["agent_idle"])
        self.assertEqual(payload["states"]["queued"], 3)

    def test_shipped_self_improvement_pipeline_depth_is_three(self) -> None:
        root = Path(__file__).resolve().parents[2]
        shipped = json.loads((root / "system" / "config" / "schedules.json").read_text(encoding="utf-8"))
        schedule = next(
            item
            for item in shipped
            if isinstance(item, dict) and item.get("id") == "sched_self_improvement"
        )
        self.assertIn("--backlog-max-in-progress 3", schedule["guard"])
        self.assertIn("pipeline depth is 3", schedule["body"].lower())
        self.assertIn("up to 3 in flight", schedule["body"])
        self.assertNotIn("at most one item in flight", schedule["body"])
        for relative in (
            "org/SELF-IMPROVEMENT.md",
            "org/WORKFLOWS.md",
            "system/GUARDS.md",
        ):
            text = (root / relative).read_text(encoding="utf-8")
            self.assertIn("--backlog-max-in-progress 3", text, relative)
            self.assertIn("pipeline depth 3", text, relative)

    def test_cli_work_has_work_separates_open_gates_from_new_work(self) -> None:
        config_dir = self.home / "system" / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "org.json").write_text(
            json.dumps({"agents": {"main": {}}, "projects": {}, "schedules": []}),
            encoding="utf-8",
        )
        base = argparse.Namespace(home=str(self.home), work_command="has-work", json=True)
        gate = self.enqueue()
        inbox.set_state(self.conn, gate, "needs_input", actor="test")
        self.assertEqual(self.message_row(gate)["state"], "needs_input")
        import contextlib
        import io

        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            self.assertEqual(cli.cmd_work(base), 0)
        payload = json.loads(buffer.getvalue())
        self.assertEqual(payload["attention"], 0)
        self.assertTrue(payload["only_open_gates"])
        self.assertEqual([item["id"] for item in payload["open_gates"]], [gate])
        # New work of any kind clears the "only open gates" signal.
        self.enqueue(to="generalist")
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            self.assertEqual(cli.cmd_work(base), 0)
        payload = json.loads(buffer.getvalue())
        self.assertEqual(payload["attention"], 1)
        self.assertFalse(payload["only_open_gates"])

    def test_cli_workspace_add_writes_audit_row(self) -> None:
        config_dir = self.home / "system" / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "org.json").write_text(
            json.dumps({"agents": {"main": {}}, "projects": {}, "schedules": []}),
            encoding="utf-8",
        )
        target = self.home / "audited"
        base = argparse.Namespace(
            home=str(self.home),
            workspace_command="add",
            path=str(target),
            agent="generalist",
            message_id="msg_audit",
        )
        self.assertEqual(cli.cmd_workspace(base), 0)
        conn = db.connect(self.home / "runtime" / "db" / "agents.sqlite")
        try:
            row = conn.execute(
                "SELECT actor, target, detail_json FROM audit WHERE action = 'workspace.granted'"
            ).fetchone()
        finally:
            conn.close()
        self.assertIsNotNone(row)
        self.assertEqual(row["actor"], "generalist")
        self.assertEqual(row["target"], str(target))
        self.assertIn("msg_audit", row["detail_json"])

    def test_cli_cancel_signals_running_run(self) -> None:
        message_id = self.enqueue()
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, status, pid, started_at) "
            "VALUES ('run_cancel', ?, 'main', 'running', 4242, ?)",
            (message_id, db.iso()),
        )
        self.conn.commit()
        args = argparse.Namespace(home=str(self.home), id=message_id)
        with mock.patch.object(cli.runner, "terminate_process") as terminate:
            self.assertEqual(cli.cmd_cancel(args), 0)
        terminate.assert_called_once_with(4242)
        row = self.message_row(message_id)
        self.assertEqual(row["state"], "cancelled")

    def test_cli_dismiss_closes_needs_input_and_dead(self) -> None:
        stale = self.enqueue(subject="stale question")
        dead = self.enqueue(subject="dead one")
        live = self.enqueue(subject="still queued")
        inbox.set_state(self.conn, stale, "needs_input", mailbox=self.mailbox)
        inbox.set_state(self.conn, dead, "dead", mailbox=self.mailbox)
        args = argparse.Namespace(home=str(self.home), ids=[stale, dead, live], all=False,
                                  reason="answered")
        self.assertEqual(cli.cmd_dismiss(args), 0)
        self.assertEqual(self.message_row(stale)["state"], "cancelled")
        self.assertEqual(self.message_row(dead)["state"], "cancelled")
        self.assertEqual(self.message_row(live)["state"], "queued")
        audit = self.conn.execute(
            "SELECT COUNT(*) AS n FROM audit WHERE action = 'message.dismissed'"
        ).fetchone()["n"]
        self.assertEqual(audit, 2)

    def test_cli_dismiss_all(self) -> None:
        first = self.enqueue(subject="one")
        second = self.enqueue(subject="two")
        inbox.set_state(self.conn, first, "needs_input", mailbox=self.mailbox)
        inbox.set_state(self.conn, second, "needs_input", mailbox=self.mailbox)
        args = argparse.Namespace(home=str(self.home), ids=[], all=True, reason="superseded")
        self.assertEqual(cli.cmd_dismiss(args), 0)
        self.assertEqual(self.message_row(first)["state"], "cancelled")
        self.assertEqual(self.message_row(second)["state"], "cancelled")

    def test_missing_project_checkout_is_not_added_and_is_flagged(self) -> None:
        project = ProjectConfig(slug="demo", path=str(self.home / "gone"))
        message = self._message_dict(self.enqueue(project="demo"))
        argv = runner.build_argv(
            settings=self.settings,
            agent=self.agent,
            project=project,
            message=message,
            profile_dir=self.home / "agents" / "main",
            out_dir=self.home / "runtime" / "out" / "run_1",
            session_id="s",
            resume=False,
            sandbox=False,
        )
        added = [argv[i + 1] for i, item in enumerate(argv) if item == "--add-dir"]
        self.assertNotIn(str(self.home / "gone"), added)
        prompt = prompts.build_prompt(
            agent=self.agent,
            project=project,
            message=message,
            org=self.org,
            home=self.home,
            result_path=self.home / "result.json",
            cwd=self.home,
        )
        self.assertIn("MISSING on this host", prompt)



class AutoSettleCompletedTests(OrgTestCase):
    def setUp(self) -> None:
        super().setUp()
        gates._GH_CACHE.clear()
        config_dir = self.home / "system" / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "org.json").write_text(
            json.dumps(
                {
                    "agents": {"main": {"role": "Chief"}, "ops": {"role": "Infra"}},
                    "projects": {
                        "agents": {"repo": "Qwarkster/agents"},
                        "delve": {"repo": "example-org/delve"},
                    },
                    "schedules": [],
                }
            ),
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        gates._GH_CACHE.clear()
        super().tearDown()

    def dead(self, state: str = "dead", **overrides) -> str:
        message_id = self.enqueue(**overrides)
        inbox.set_state(self.conn, message_id, state, mailbox=self.mailbox, actor="test")
        return message_id

    def add_run(
        self,
        message_id: str,
        *,
        run_id: str = "run_done",
        status: str = "completed",
        result: dict | None = None,
        started_at: str = "2026-12-18T00:00:00Z",
    ) -> None:
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, status, result_json, started_at) "
            "VALUES (?, ?, 'main', ?, ?, ?)",
            (run_id, message_id, status, db.dumps(result) if result is not None else None, started_at),
        )
        self.conn.commit()

    def clean_completed(self, *, apply: bool = False) -> tuple[int, dict]:
        args = argparse.Namespace(
            home=str(self.home),
            work_command="clean-completed",
            apply=apply,
            json=True,
        )
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = cli.cmd_work(args)
        return code, json.loads(buffer.getvalue())

    @contextlib.contextmanager
    def pr_states(self, states: dict):
        def fake_gh(args, key):
            number = int(args[2])
            repo = args[args.index("--repo") + 1]
            state = states.get((repo, number), states.get(f"{repo}#{number}"))
            if state is None:
                return 1, "", "not found"
            return 0, json.dumps({"state": state}), ""

        gates._GH_CACHE.clear()
        with mock.patch.object(gates, "_gh", side_effect=fake_gh):
            yield
        gates._GH_CACHE.clear()

    def test_run_done_with_pr_artifact_is_cancelled_once_as_obsolete(self) -> None:
        message_id = self.dead(
            subject="delve slice 2/3",
            project="delve",
            body="deliver the slice",
        )
        self.add_run(
            message_id,
            run_id="run_done_1",
            result={
                "status": "done",
                "artifacts": [
                    {
                        "type": "pr",
                        "url": "https://github.com/example-org/delve/pull/40",
                        "description": "slice 2",
                    }
                ],
            },
        )

        code, dry = self.clean_completed(apply=False)
        self.assertEqual(code, 0)
        self.assertTrue(dry["dry_run"])
        self.assertEqual(dry["would_cancel_count"], 1)
        self.assertEqual(dry["cancelled_count"], 0)
        self.assertEqual(self.message_row(message_id)["state"], "dead")
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) AS n FROM audit WHERE action = 'message.dismissed'")
            .fetchone()["n"],
            0,
        )

        code, applied = self.clean_completed(apply=True)
        self.assertEqual(code, 0)
        self.assertEqual(applied["cancelled_count"], 1)
        item = applied["cancelled"][0]
        self.assertEqual(item["id"], message_id)
        self.assertEqual(item["run"], "run_done_1")
        self.assertEqual(item["pr"], "example-org/delve#40")
        row = self.message_row(message_id)
        self.assertEqual(row["state"], "cancelled")
        detail = db.loads(row["cancel_detail"], {})
        self.assertEqual(detail["code"], "obsolete")
        self.assertEqual(detail["run"], "run_done_1")
        self.assertEqual(detail["pr"], "example-org/delve#40")
        self.assertIn("run_done_1", row["cancel_reason"])
        self.assertIn("example-org/delve#40", row["cancel_reason"])
        audit = self.conn.execute(
            "SELECT actor, detail_json FROM audit WHERE action = 'message.dismissed'"
        ).fetchall()
        self.assertEqual(len(audit), 1)
        audit_detail = db.loads(audit[0]["detail_json"], {})
        self.assertEqual(audit_detail["code"], "obsolete")
        self.assertEqual(audit_detail["run"], "run_done_1")
        self.assertEqual(audit_detail["pr"], "example-org/delve#40")

        code, again = self.clean_completed(apply=True)
        self.assertEqual(code, 0)
        self.assertEqual(again["scanned"], 0)
        self.assertEqual(again["cancelled_count"], 0)
        self.assertEqual(self.message_row(message_id)["state"], "cancelled")
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) AS n FROM audit WHERE action = 'message.dismissed'")
            .fetchone()["n"],
            1,
        )

    def test_dead_without_evidence_is_untouched_and_listed(self) -> None:
        message_id = self.dead(subject="dead task with no run", state="failed")

        code, report = self.clean_completed(apply=True)
        self.assertEqual(code, 0)
        self.assertEqual(report["would_cancel_count"], 0)
        self.assertEqual(report["cancelled_count"], 0)
        self.assertEqual(report["unclear_count"], 1)
        self.assertEqual(report["unclear"][0]["id"], message_id)
        self.assertIn("no cited PR", report["unclear"][0]["reason"])
        row = self.message_row(message_id)
        self.assertEqual(row["state"], "failed")
        self.assertIsNone(row["cancel_reason"])
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) AS n FROM audit WHERE action = 'message.dismissed'")
            .fetchone()["n"],
            0,
        )

    def test_open_cited_pr_is_untouched(self) -> None:
        message_id = self.dead(
            subject="Review PR #41",
            body="wait for the PR to merge",
            refs={"pr": 41},
        )
        with self.pr_states({("Qwarkster/agents", 41): "OPEN"}):
            code, report = self.clean_completed(apply=True)
        self.assertEqual(code, 0)
        self.assertEqual(report["would_cancel_count"], 0)
        self.assertEqual(report["unclear_count"], 1)
        self.assertIn("OPEN", report["unclear"][0]["reason"])
        self.assertEqual(self.message_row(message_id)["state"], "dead")
        self.assertIsNone(self.message_row(message_id)["cancel_reason"])

    def test_merged_cited_pr_is_cancelled_as_obsolete(self) -> None:
        message_id = self.dead(
            subject="Merge PR #42",
            body="land it",
            refs={"pr": 42},
        )
        with self.pr_states({("Qwarkster/agents", 42): "MERGED"}):
            code, report = self.clean_completed(apply=True)
        self.assertEqual(code, 0)
        self.assertEqual(report["cancelled_count"], 1)
        item = report["cancelled"][0]
        self.assertEqual(item["pr"], "Qwarkster/agents#42")
        row = self.message_row(message_id)
        self.assertEqual(row["state"], "cancelled")
        self.assertEqual(db.loads(row["cancel_detail"], {})["code"], "obsolete")
        self.assertIn("Qwarkster/agents#42", row["cancel_reason"])

    def test_non_dead_or_failed_rows_are_never_changed(self) -> None:
        queued = self.enqueue(subject="queued PR #43", refs={"pr": 43})
        needs_input = self.enqueue(subject="question PR #43", refs={"pr": 43})
        inbox.set_state(self.conn, needs_input, "needs_input", mailbox=self.mailbox, actor="test")
        done = self.enqueue(subject="done task")
        inbox.set_state(self.conn, done, "done", mailbox=self.mailbox, actor="test")
        with self.pr_states({("Qwarkster/agents", 43): "MERGED"}):
            code, report = self.clean_completed(apply=True)
        self.assertEqual(code, 0)
        self.assertEqual(report["scanned"], 0)
        self.assertEqual(report["cancelled_count"], 0)
        self.assertEqual(self.message_row(queued)["state"], "queued")
        self.assertEqual(self.message_row(needs_input)["state"], "needs_input")
        self.assertEqual(self.message_row(done)["state"], "done")
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) AS n FROM audit WHERE action = 'message.dismissed'")
            .fetchone()["n"],
            0,
        )


class CheapReportTests(OrgTestCase):
    """SI-028: waits/report are zero-model reads with no message or run rows."""

    def _org(self, projects=None) -> None:
        config_dir = self.home / "system" / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "org.json").write_text(
            json.dumps(
                {
                    "agents": {"main": {}},
                    "projects": projects or {},
                    "schedules": [],
                }
            ),
            encoding="utf-8",
        )

    def _waits_args(self, **overrides) -> argparse.Namespace:
        payload = {
            "home": str(self.home),
            "json": True,
            "no_prs": True,
            "fail_on": None,
        }
        payload.update(overrides)
        return argparse.Namespace(**payload)

    def _report_status_args(self, **overrides) -> argparse.Namespace:
        payload = {
            "home": str(self.home),
            "report_command": "status",
            "json": False,
            "brief": True,
            "no_prs": True,
        }
        payload.update(overrides)
        return argparse.Namespace(**payload)

    def _table_counts(self) -> tuple[int, int]:
        messages = self.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        runs = self.conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
        return int(messages), int(runs)

    def test_waits_json_returns_all_facts_without_writing_rows(self) -> None:
        self._org()
        queued = self.enqueue()
        self.enqueue(to="main", subject="second")
        self.conn.execute("UPDATE messages SET state = 'needs_input' WHERE id = ?", (queued,))
        self.conn.commit()
        before = self._table_counts()

        with mock.patch("sys.stdout", new=io.StringIO()) as out:
            code = cli.cmd_waits(self._waits_args())

        self.assertEqual(code, 0)
        payload = json.loads(out.getvalue())
        for key in (
            "queued",
            "running",
            "needs_input",
            "dead",
            "failed",
            "open_prs",
            "stale_loopbacks",
            "blocked",
        ):
            self.assertIn(key, payload)
        self.assertEqual(payload["queued"], 1)
        self.assertEqual(payload["needs_input"], 1)
        self.assertTrue(payload["blocked"])
        self.assertEqual(self._table_counts(), before)

    def test_waits_fail_on_blocked_is_nonzero(self) -> None:
        self._org()
        queued = self.enqueue()
        self.assertEqual(cli.cmd_waits(self._waits_args(fail_on="blocked")), 0)
        self.conn.execute("UPDATE messages SET state = 'needs_input' WHERE id = ?", (queued,))
        self.conn.commit()
        self.assertEqual(cli.cmd_waits(self._waits_args(fail_on="blocked")), 1)
        # A failed run is retryable, not blocking.
        self.conn.execute("UPDATE messages SET state = 'failed' WHERE id = ?", (queued,))
        self.conn.commit()
        self.assertEqual(cli.cmd_waits(self._waits_args(fail_on="blocked")), 0)
        self.assertEqual(cli.cmd_waits(self._waits_args(fail_on="failed")), 1)

    def test_waits_counts_claimed_and_waiting_as_running(self) -> None:
        self._org()
        self.enqueue()
        self.conn.execute("UPDATE messages SET state = 'waiting'")
        self.conn.commit()
        with mock.patch("sys.stdout", new=io.StringIO()) as out:
            cli.cmd_waits(self._waits_args())
        self.assertEqual(json.loads(out.getvalue())["running"], 1)

    def test_waits_open_prs_uses_gh_once_per_repo(self) -> None:
        self._org(
            {
                "alpha": {"repo": "Qwarkster/agents"},
                "beta": {"repo": "Qwarkster/agents"},
                "gamma": {"repo": "example-org/other"},
            }
        )
        calls: list[list[str]] = []
        prs = [{"number": 7, "title": "cheap path", "url": "https://example.test/7"}]

        def fake_gh(argv):
            calls.append(argv)
            return prs if "Qwarkster/agents" in argv else []

        with mock.patch.object(cli, "_gh_json_optional", side_effect=fake_gh):
            with mock.patch("sys.stdout", new=io.StringIO()) as out:
                cli.cmd_waits(self._waits_args(no_prs=False))
        payload = json.loads(out.getvalue())
        self.assertEqual(len(calls), 2)
        self.assertEqual(payload["open_prs"], 1)
        self.assertEqual(payload["open_prs_unreadable"], False)

    def test_report_status_brief_is_under_500_bytes(self) -> None:
        self._org()
        self.enqueue()
        with mock.patch("sys.stdout", new=io.StringIO()) as out:
            self.assertEqual(cli.cmd_report(self._report_status_args()), 0)
        line = out.getvalue().strip()
        self.assertLess(len(line.encode("utf-8")), 500)
        self.assertIn("q=1", line)
        self.assertIn("prs=0", line)
        self.assertIn("stale=0", line)

    def test_report_thread_lists_root_and_replies(self) -> None:
        self._org()
        root = self.enqueue(subject="root")
        reply = self.enqueue(subject="reply", reply_to=root, type="report")
        args = argparse.Namespace(
            home=str(self.home), report_command="thread", id=root, json=True
        )
        with mock.patch("sys.stdout", new=io.StringIO()) as out:
            self.assertEqual(cli.cmd_report(args), 0)
        rows = json.loads(out.getvalue())
        self.assertEqual([row["id"] for row in rows], [root, reply])

    def test_report_thread_orders_same_timestamp_by_insertion(self) -> None:
        # Red run 44866394699: ids carry a random suffix, so ordering by id
        # swaps rows that share a created_at. Insertion order must win.
        self._org()
        stamp = "2026-01-01T00:00:00.000000Z"
        root = self.enqueue(
            id="msg_0000000000000fff", subject="root", created_at=stamp
        )
        reply = self.enqueue(
            id="msg_0000000000000aaa",
            subject="reply",
            reply_to=root,
            created_at=stamp,
            type="report",
        )
        args = argparse.Namespace(
            home=str(self.home), report_command="thread", id=root, json=True
        )
        with mock.patch("sys.stdout", new=io.StringIO()) as out:
            self.assertEqual(cli.cmd_report(args), 0)
        rows = json.loads(out.getvalue())
        self.assertEqual([row["id"] for row in rows], [root, reply])

    def test_report_thread_missing_id_is_a_lookup_miss(self) -> None:
        self._org()
        args = argparse.Namespace(
            home=str(self.home), report_command="thread", id="msg_missing", json=False
        )
        with mock.patch("sys.stderr", new=io.StringIO()):
            self.assertEqual(cli.cmd_report(args), 1)

    def test_report_pr_renders_one_pr(self) -> None:
        self._org({"alpha": {"repo": "Qwarkster/agents"}})
        pr = {
            "number": 209,
            "title": "backlog rows",
            "state": "OPEN",
            "isDraft": False,
            "mergeable": "MERGEABLE",
            "reviewDecision": "APPROVED",
            "statusCheckRollup": [{"state": "SUCCESS"}],
            "headRefName": "agent/triage/rows",
            "baseRefName": "main",
            "url": "https://example.test/209",
        }
        args = argparse.Namespace(
            home=str(self.home),
            report_command="pr",
            number=209,
            repo=None,
            project="alpha",
            json=True,
        )
        with mock.patch.object(cli, "_gh_json", return_value=[pr]):
            with mock.patch("sys.stdout", new=io.StringIO()) as out:
                self.assertEqual(cli.cmd_report(args), 0)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["repo"], "Qwarkster/agents")
        self.assertEqual(payload["number"], 209)
        self.assertEqual(payload["checks"], "success")


class MemoryTests(OrgTestCase):
    def profile(self, agent: str = "main") -> Path:
        return self.home / "agents" / agent

    def add(self, key: str, value: str, *, owner: str = "main", scope: str = "agent", confidence: float = 0.7) -> None:
        memory.upsert(
            self.conn,
            scope=scope,
            owner=owner,
            key=key,
            value=value,
            confidence=confidence,
        )

    def insert_raw(self, memory_id: str, key: str, value: str, *, owner: str = "main", confidence: float = 0.7) -> None:
        now = db.iso()
        self.conn.execute(
            "INSERT INTO memories(id, scope, agent, key, value, confidence, created_at, updated_at) "
            "VALUES (?, 'agent', ?, ?, ?, ?, ?, ?)",
            (memory_id, owner, key, value, confidence, now, now),
        )

    def test_search_uses_fts_ranking(self) -> None:
        self.add("style.css", "Buttons are blue")
        self.add("deploy.tool", "Deployments run through Fly.io")

        results = memory.search(self.conn, self.home, self.profile(), "main", "deploy")

        self.assertEqual(results[0]["key"], "deploy.tool")
        self.assertIn("rank", results[0])

    def test_context_prefers_relevant_facts_within_budget(self) -> None:
        for index in range(15):
            self.add(f"noise.{index}", f"unrelated note number {index}", confidence=0.9)
        self.add("deploy.tool", "Deployments run through Fly.io", confidence=0.4)

        items = memory.select_context(
            self.conn, self.home, self.profile(), "main", "how do we deploy?", limit=3, char_limit=200
        )

        self.assertEqual(items[0]["key"], "deploy.tool")
        self.assertLessEqual(sum(len(item["display"]) + 1 for item in items), 200)

    def test_context_reserves_journal_slots_when_facts_are_full(self) -> None:
        for index in range(12):
            self.add(f"deploy.fact{index}", f"deploy fact number {index} fills a slot", confidence=0.9)
        memory.journal_append(
            self.profile(),
            "## Deploy journal\n\nWe deployed the widget service on Friday.",
            source="test",
        )

        items = memory.select_context(
            self.conn,
            self.home,
            self.profile(),
            "main",
            "deploy",
            limit=4,
            journal_limit=1,
            char_limit=4000,
        )

        self.assertEqual(len(items), 4)
        journals = [item for item in items if item.get("kind") == "journal"]
        facts = [item for item in items if item.get("kind") != "journal"]
        self.assertEqual(len(journals), 1)
        self.assertEqual(len(facts), 3)
        self.assertTrue(facts[0]["key"].startswith("deploy."))

    def test_context_journal_slots_fall_back_to_facts_when_fewer_journals(self) -> None:
        for index in range(10):
            self.add(f"deploy.fact{index}", f"deploy fact number {index} fills a slot", confidence=0.9)
        memory.journal_append(
            self.profile(),
            "## Deploy journal\n\nOnly one deploy journal entry mentions the deploy.",
            source="test",
        )

        items = memory.select_context(
            self.conn,
            self.home,
            self.profile(),
            "main",
            "deploy",
            limit=5,
            journal_limit=3,
            char_limit=4000,
        )

        self.assertEqual(len(items), 5)
        self.assertEqual(sum(1 for item in items if item.get("kind") == "journal"), 1)
        self.assertEqual(sum(1 for item in items if item.get("kind") != "journal"), 4)

    def test_context_reserved_journals_survive_char_budget(self) -> None:
        for index in range(12):
            self.add(
                f"deploy.fact{index}",
                f"deploy fact number {index} " + "detail " * 90,
                confidence=0.9,
            )
        for index in range(2):
            memory.journal_append(
                self.profile(),
                f"## Deploy journal {index}\n\n" + "deploy journal detail " * 40,
                source="test",
            )

        items = memory.select_context(
            self.conn,
            self.home,
            self.profile(),
            "main",
            "deploy",
            limit=5,
            journal_limit=2,
            char_limit=1500,
        )

        self.assertEqual(sum(1 for item in items if item.get("kind") == "journal"), 2)
        self.assertLessEqual(sum(len(item["display"]) + 1 for item in items), 1500)

    def test_context_journal_limit_zero_keeps_facts_first(self) -> None:
        for index in range(12):
            self.add(f"deploy.fact{index}", f"deploy fact number {index} fills a slot", confidence=0.9)
        memory.journal_append(
            self.profile(),
            "## Deploy journal\n\nDeploy journal that would otherwise match.",
            source="test",
        )

        items = memory.select_context(
            self.conn,
            self.home,
            self.profile(),
            "main",
            "deploy",
            limit=5,
            journal_limit=0,
            char_limit=4000,
        )

        self.assertEqual(len(items), 5)
        self.assertEqual(sum(1 for item in items if item.get("kind") == "journal"), 0)

    def test_prompt_carries_journal_entry_through_reserved_slots(self) -> None:
        for index in range(12):
            self.add(f"deploy.fact{index}", f"deploy fact number {index} fills a slot", confidence=0.9)
        memory.journal_append(
            self.profile(),
            "## Deploy journal\n\nDeploy journal marker zebra-9071 reaches the prompt.",
            source="test",
        )
        message_row = self.message_row(self.enqueue(subject="deploy the api", body="ship it"))
        message = {key: message_row[key] for key in message_row.keys()}
        meta: dict = {}
        org = Org(
            agents={"main": self.agent},
            projects={},
            schedules=[],
            defaults={},
            prompt={"journal_limit": 3},
            source=self.home / "system" / "config" / "org.json",
        )

        prompt = prompts.build_prompt(
            agent=self.agent,
            project=None,
            message=message,
            org=org,
            home=self.home,
            result_path=self.home / "runtime" / "out" / "run_x" / "result.json",
            cwd=self.home,
            conn=self.conn,
            meta=meta,
        )

        self.assertEqual(meta["journal_cap"], 3)
        self.assertGreaterEqual(meta["journal_injected"], 1)
        self.assertIn("zebra-9071", prompt)
        self.assertIn("deploy.fact", prompt)

    def test_garden_merges_duplicate_keys_and_compacts_markdown(self) -> None:
        self.insert_raw("mem_a", "Build Tooling", "pnpm", confidence=0.6)
        self.insert_raw("mem_b", "build-tooling", "uses corepack", confidence=0.8)
        memory.append_fact(self.home, "agent", self.profile(), "Build Tooling", "pnpm", source="test")
        memory.append_fact(self.home, "agent", self.profile(), "build-tooling", "uses corepack", source="test")

        report = memory.garden(self.conn, self.home, {"main": self.profile()})

        self.assertEqual(report["merged_keys"], 1)
        self.assertEqual(report["deleted"], 1)
        self.assertEqual(report["compacted"], 1)
        rows = self.conn.execute(
            "SELECT key, value, confidence FROM memories WHERE scope = 'agent' AND agent = 'main'"
        ).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["key"], "build-tooling")
        self.assertIn("pnpm", rows[0]["value"])
        self.assertIn("corepack", rows[0]["value"])
        facts = (self.profile() / "memory" / "facts.md").read_text(encoding="utf-8")
        self.assertNotIn("Build Tooling —", facts)
        self.assertIn("build-tooling — uses corepack", facts)

    def test_garden_promotes_facts_agents_agree_on(self) -> None:
        self.add("policy.merge", "leads merge on green", confidence=0.8)
        self.add("policy.merge", "leads merge on green", owner="pm", confidence=0.9)

        report = memory.garden(
            self.conn,
            self.home,
            {"main": self.profile(), "pm": self.profile("pm")},
        )

        self.assertEqual(len(report["promoted"]), 1)
        shared = self.conn.execute(
            "SELECT value, confidence FROM memories WHERE scope = 'shared' AND key = 'policy.merge'"
        ).fetchone()
        self.assertIsNotNone(shared)
        self.assertEqual(shared["value"], "leads merge on green")
        self.assertAlmostEqual(shared["confidence"], 0.9)

    def test_garden_dry_run_changes_nothing(self) -> None:
        self.insert_raw("mem_a", "Build Tooling", "pnpm")
        self.insert_raw("mem_b", "build-tooling", "corepack")

        report = memory.garden(self.conn, self.home, dry_run=True)

        self.assertTrue(report["dry_run"])
        count = self.conn.execute("SELECT COUNT(*) AS n FROM memories").fetchone()["n"]
        self.assertEqual(count, 2)

    def test_garden_warns_above_size_thresholds(self) -> None:
        profile = self.profile()
        memory_dir = profile / "memory"
        memory_dir.mkdir(parents=True, exist_ok=True)
        (memory_dir / "facts.md").write_bytes(b"x" * (memory.FACTS_WARN_BYTES + 1))
        journal = memory_dir / "journal" / "2020-01-02.md"
        journal.parent.mkdir(parents=True, exist_ok=True)
        journal.write_bytes(b"x" * (memory.JOURNAL_WARN_BYTES + 1))
        for index in range(3):
            self.add(f"shared.{index}", f"value {index}", owner="shared", scope="shared")

        with mock.patch.object(memory, "SHARED_ROWS_WARN", 2):
            report = memory.garden(self.conn, self.home, {"main": profile})

        self.assertEqual(
            sorted(warning["kind"] for warning in report["warnings"]),
            ["facts_bytes", "journal_bytes", "shared_rows"],
        )
        audited = self.conn.execute(
            "SELECT COUNT(*) AS n FROM audit WHERE action = 'memory.size_warning'"
        ).fetchone()["n"]
        self.assertEqual(audited, 3)

    def test_garden_size_alarms_quiet_below_thresholds(self) -> None:
        profile = self.profile()
        memory_dir = profile / "memory"
        memory_dir.mkdir(parents=True, exist_ok=True)
        (memory_dir / "facts.md").write_text("- small fact\n", encoding="utf-8")
        journal = memory_dir / "journal" / "2020-01-02.md"
        journal.parent.mkdir(parents=True, exist_ok=True)
        journal.write_text("## small day\n\nnothing big\n", encoding="utf-8")
        self.add("shared.one", "value", owner="shared", scope="shared")

        with mock.patch.object(memory, "SHARED_ROWS_WARN", 2):
            report = memory.garden(self.conn, self.home, {"main": profile})

        self.assertEqual(report["warnings"], [])
        audited = self.conn.execute(
            "SELECT COUNT(*) AS n FROM audit WHERE action = 'memory.size_warning'"
        ).fetchone()["n"]
        self.assertEqual(audited, 0)

    def test_memory_cli_rejects_status_key_and_forgets_round_trip(self) -> None:
        from agentsctl.config import ConfigError

        def run(args):
            conn = db.connect(self.settings.db_path)
            db.init_db(conn, fast=True)
            try:
                with mock.patch.object(
                    cli, "_open", return_value=(self.settings, self.org, conn, self.mailbox)
                ):
                    return cli.cmd_memory(args)
            finally:
                try:
                    conn.close()
                except Exception:
                    pass

        status_args = types.SimpleNamespace(
            memory_command="write",
            agent="main",
            key="standup.2026-12-23",
            value="all healthy",
            scope="agent",
            confidence=0.7,
            expires_at=None,
            ttl_days=None,
        )
        with self.assertRaises(ConfigError):
            run(status_args)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) AS n FROM memories").fetchone()["n"], 0
        )

        write_args = types.SimpleNamespace(
            memory_command="write",
            agent="main",
            key="build.tooling-2026-12-23",
            value="repo uses pnpm",
            scope="agent",
            confidence=0.8,
            expires_at=None,
            ttl_days=None,
        )
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            run(write_args)
        self.assertIn("wrote agent memory", out.getvalue())
        row = self.conn.execute(
            "SELECT expires_at FROM memories WHERE key = ?", ("build.tooling-2026-12-23",)
        ).fetchone()
        self.assertIsNotNone(row["expires_at"])

        forget_args = types.SimpleNamespace(
            memory_command="forget",
            agent="main",
            key="build.tooling-2026-12-23",
            scope="agent",
            json=False,
        )
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = run(forget_args)
        self.assertEqual(code, 0)
        self.assertIn("forgot", out.getvalue())
        self.assertIsNone(
            self.conn.execute(
                "SELECT id FROM memories WHERE key = ?", ("build.tooling-2026-12-23",)
            ).fetchone()
        )
        facts = (self.profile() / "memory" / "facts.md").read_text(encoding="utf-8")
        self.assertNotIn("build.tooling-2026-12-23", facts)

    def test_search_includes_journal_entries(self) -> None:
        memory.journal_append(
            self.profile(),
            "## Deploy runbook\n\nDeployments run through Fly.io; run `fly deploy`.",
            source="test",
        )

        results = memory.search(self.conn, self.home, self.profile(), "main", "deploy")

        journals = [item for item in results if item.get("kind") == "journal"]
        self.assertTrue(journals)
        self.assertIn("Fly.io", journals[0]["value"])
        self.assertNotIn("_source:", journals[0]["value"])

    def test_journal_search_honours_scope(self) -> None:
        memory.journal_append(
            self.profile(),
            "## Agent note\n\nprivate deployment detail",
            source="test",
        )
        shared_journal = self.home / "shared" / "memory" / "journal" / "2026-11-16.md"
        shared_journal.parent.mkdir(parents=True)
        shared_journal.write_text("## Shared note\n\nshared deployment detail\n", encoding="utf-8")

        shared = memory.search(
            self.conn, self.home, self.profile(), "main", "deployment", scope="shared"
        )
        agent = memory.search(
            self.conn, self.home, self.profile(), "main", "deployment", scope="agent"
        )

        self.assertEqual([item["scope"] for item in shared], ["shared"])
        self.assertEqual([item["scope"] for item in agent], ["agent"])

    def test_prompt_uses_relevance_selected_memory(self) -> None:
        self.add("deploy.tool", "Deployments run through Fly.io")
        self.add("style.css", "Buttons are blue")
        message_row = self.message_row(self.enqueue(subject="deploy the api", body="ship it"))
        message = {key: message_row[key] for key in message_row.keys()}

        prompt = prompts.build_prompt(
            agent=self.agent,
            project=None,
            message=message,
            org=self.org,
            home=self.home,
            result_path=self.home / "runtime" / "out" / "run_x" / "result.json",
            cwd=self.home,
            conn=self.conn,
        )

        self.assertIn("Fly.io", prompt)
        self.assertIn("[agent] deploy.tool", prompt)

    def test_fact_index_lists_keys_with_one_line_summaries(self) -> None:
        long_value = "deploy pipeline detail " + " ".join(f"step{index}" for index in range(40))
        self.add("deploy.tool", long_value)
        self.add("style.css", "Buttons are blue")

        items = memory.fact_index(self.conn, self.home, self.profile(), "main")

        by_key = {item["key"]: item for item in items}
        self.assertEqual(set(by_key), {"deploy.tool", "style.css"})
        self.assertLess(len(by_key["deploy.tool"]["summary"]), len(long_value))
        self.assertTrue(by_key["deploy.tool"]["summary"].endswith("…"))
        self.assertLessEqual(len(by_key["deploy.tool"]["summary"]), memory.INDEX_CHARS)
        self.assertEqual(items[0]["scope"], "agent")

    def test_page_returns_one_fact_within_char_budget(self) -> None:
        self.add("deploy.tool", "Deployments run through Fly.io and nowhere else")

        item = memory.page(
            self.conn, self.home, self.profile(), "main", "deploy-tool", max_chars=20
        )

        self.assertIsNotNone(item)
        self.assertEqual(item["key"], "deploy.tool")
        self.assertLessEqual(len(item["value"]), 20)
        self.assertTrue(item["value"].endswith("…"))
        self.assertIsNone(memory.page(self.conn, self.home, self.profile(), "main", "nope"))

    def test_prompt_indexes_withheld_facts_and_injects_three_values(self) -> None:
        values = []
        for index in range(6):
            value = f"deploy detail number {index} " + " ".join(
                f"step{index}x{part}" for part in range(20)
            )
            values.append(value)
            self.add(f"deploy.{index}", value)
        message_row = self.message_row(self.enqueue(subject="deploy the api", body="ship it"))
        message = {key: message_row[key] for key in message_row.keys()}
        meta: dict = {}

        prompt = prompts.build_prompt(
            agent=self.agent,
            project=None,
            message=message,
            org=self.org,
            home=self.home,
            result_path=self.home / "runtime" / "out" / "run_x" / "result.json",
            cwd=self.home,
            conn=self.conn,
            meta=meta,
        )

        self.assertEqual(meta["memory_full_values"], 2)
        self.assertGreater(meta["memory_index_items"], 0)
        self.assertEqual(meta["memory.fallback"], "index")
        self.assertGreater(meta["memory_bytes"], 0)
        self.assertIn("Key index", prompt)
        self.assertIn("memory page --key", prompt)
        self.assertEqual(sum(1 for value in values if value in prompt), 2)

        self.org.prompt = {"memory_values": 1}
        meta = {}
        prompts.build_prompt(
            agent=self.agent,
            project=None,
            message=message,
            org=self.org,
            home=self.home,
            result_path=self.home / "runtime" / "out" / "run_x" / "result.json",
            cwd=self.home,
            conn=self.conn,
            meta=meta,
        )
        self.assertEqual(meta["memory_full_values"], 1)

    def test_prompt_falls_back_to_full_injection_and_records_it(self) -> None:
        message_row = self.message_row(self.enqueue(subject="unrelated", body="nothing here"))
        message = {key: message_row[key] for key in message_row.keys()}
        meta: dict = {}

        prompt = prompts.build_prompt(
            agent=self.agent,
            project=None,
            message=message,
            org=self.org,
            home=self.home,
            result_path=self.home / "runtime" / "out" / "run_x" / "result.json",
            cwd=self.home,
            conn=self.conn,
            meta=meta,
        )

        self.assertEqual(meta["memory.fallback"], "full")
        self.assertEqual(meta["memory_index_items"], 0)
        self.assertNotIn("Key index", prompt)


class MessageBodyTrimTests(OrgTestCase):
    """SI-039: trim quotes/boilerplate for the prompt only, never the store."""

    def _body(self) -> str:
        return (
            "Please land the queue fix on branch agent/ops/queue and open the PR for review.\n"
            "Acceptance: the panel reloads without a restart and the retry test passes.\n"
            + "".join(f"implementation detail {index}\n" for index in range(30))
            + "\nOn Tue, 18 Nov 2026 at 10:00, ops <ops@example.com> wrote:\n"
            "> the earlier request text that is now quoted back at length\n"
            "> and a second quoted paragraph of prior thread history\n"
        )

    def test_quoted_thread_is_replaced_with_a_marker(self) -> None:
        body = self._body()

        injected, stats = body_trim.trim_body(body, message_id="msg_1")

        self.assertTrue(stats["message_trimmed"])
        self.assertIn("Please land the queue fix", injected)
        self.assertNotIn("quoted back at length", injected)
        self.assertIn("quoted prior thread trimmed", injected)
        self.assertIn("agentsctl show msg_1 --full-body", injected)
        self.assertEqual(stats["message_quoted_blocks"], 1)
        self.assertGreater(stats["message_stripped_bytes"], 0)
        self.assertEqual(
            stats["message_stripped_bytes"],
            len(body.encode("utf-8")) - len(injected.encode("utf-8")),
        )

    def test_run_context_boilerplate_is_trimmed(self) -> None:
        # The preamble has to be big enough that removing it clears
        # MIN_SAVED_BYTES even after the marker is inserted; a two-line
        # preamble is intentionally left alone (see body_trim guards).
        body = (
            "Fix the queue panel.\n" + "".join(f"detail line {index}\n" for index in range(30))
            + "\n# Run context\n\nYou are running headlessly as agent `ops`.\n\n"
            + "\n".join(
                f"- preamble rule {index}: keep the worktree and checkout clean"
                for index in range(12)
            )
            + "\n\n# Checkout rules\n\n- do all work in that directory\n\n"
            "# Inbox message\n\nolder request body\n"
        )

        injected, stats = body_trim.trim_body(body, message_id="msg_2")

        self.assertTrue(stats["message_trimmed"])
        self.assertIn("Fix the queue panel.", injected)
        self.assertNotIn("You are running headlessly", injected)
        self.assertIn("run-context boilerplate trimmed", injected)
        self.assertIn("older request body", injected)
        self.assertEqual(stats["message_boilerplate_blocks"], 1)

    def test_short_or_all_quoted_bodies_are_left_alone(self) -> None:
        self.assertEqual(body_trim.trim_body("ship it")[0], "ship it")
        all_quote = "> only a quoted request that must survive\n" * 30
        injected, stats = body_trim.trim_body(all_quote)
        self.assertEqual(injected, all_quote)
        self.assertFalse(stats["message_trimmed"])
        self.assertEqual(stats["message_stripped_bytes"], 0)

    def test_prompt_injects_trimmed_body_and_store_is_untouched(self) -> None:
        original = self._body()
        message_row = self.message_row(
            self.enqueue(subject="queue fix", body=original)
        )
        message = {key: message_row[key] for key in message_row.keys()}
        meta: dict = {}

        prompt = prompts.build_prompt(
            agent=self.agent,
            project=None,
            message=message,
            org=self.org,
            home=self.home,
            result_path=self.home / "runtime" / "out" / "run_x" / "result.json",
            cwd=self.home,
            conn=self.conn,
            meta=meta,
        )

        self.assertIn("Please land the queue fix", prompt)
        self.assertNotIn("quoted back at length", prompt)
        self.assertTrue(meta["message_trimmed"])
        self.assertGreater(meta["message_stripped_bytes"], 0)
        self.assertEqual(meta["message_original_bytes"], len(original.encode("utf-8")))
        self.assertEqual(self.message_row(message["id"])["body"], original)

    def test_show_full_body_returns_the_stored_body(self) -> None:
        original = self._body()
        message_id = self.enqueue(subject="queue fix", body=original)
        org_path = self.home / "system" / "config" / "org.json"
        org_path.parent.mkdir(parents=True, exist_ok=True)
        org_path.write_text(
            json.dumps({"agents": {"main": {"role": "Chief of Staff"}}, "projects": {}, "schedules": []}),
            encoding="utf-8",
        )

        full = io.StringIO()
        with contextlib.redirect_stdout(full):
            self.assertEqual(cli.main(["--home", str(self.home), "show", message_id, "--full-body"]), 0)
        self.assertIn("quoted back at length", full.getvalue())

        trimmed = io.StringIO()
        with contextlib.redirect_stdout(trimmed):
            self.assertEqual(cli.main(["--home", str(self.home), "show", message_id]), 0)
        self.assertNotIn("quoted back at length", trimmed.getvalue())
        self.assertIn("quoted prior thread trimmed", trimmed.getvalue())


class RetentionTests(OrgTestCase):
    def old(self) -> str:
        return db.iso(db.utcnow() - timedelta(days=60))

    def make_finished(self) -> tuple[str, str, Path, Path, Path]:
        message_id = self.enqueue(subject="old done")
        old = self.old()
        self.conn.execute(
            "UPDATE messages SET state = 'done', completed_at = ?, updated_at = ? WHERE id = ?",
            (old, old, message_id),
        )
        run_id = "run_old"
        transcript = self.settings.transcripts_dir / f"{run_id}.jsonl"
        transcript.write_text("{}\n", encoding="utf-8")
        out_dir = self.settings.out_dir / run_id
        out_dir.mkdir(parents=True)
        (out_dir / "result.json").write_text("{}", encoding="utf-8")
        log_path = self.settings.logs_dir / f"{run_id}.log"
        log_path.write_text("log\n", encoding="utf-8")
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, status, transcript_path, workdir, log_path, started_at, ended_at) "
            "VALUES (?, ?, 'main', 'completed', ?, ?, ?, ?, ?)",
            (run_id, message_id, str(transcript), str(self.home), str(log_path), old, old),
        )
        self.conn.execute(
            "INSERT INTO events(run_id, seq, ts, type, payload) VALUES (?, 1, ?, 'test', '{}')",
            (run_id, old),
        )
        self.conn.execute(
            "INSERT INTO steering(run_id, message_id, actor, text, state, created_at) "
            "VALUES (?, ?, 'web', 'steer', 'delivered', ?)",
            (run_id, message_id, old),
        )
        processed = self.settings.mail_dir / "main" / "processed" / f"{message_id}.json"
        processed.parent.mkdir(parents=True)
        processed.write_text("{}", encoding="utf-8")
        self.conn.execute(
            "INSERT INTO audit(ts, actor, action, target, detail_json) VALUES (?, 'test', 'old.event', NULL, '{}')",
            (old,),
        )
        return message_id, run_id, transcript, out_dir, log_path

    def test_prune_removes_old_terminal_work_only(self) -> None:
        message_id, run_id, transcript, out_dir, log_path = self.make_finished()
        queued = self.enqueue(subject="still queued")
        waiting = self.enqueue(subject="needs a human")
        self.conn.execute(
            "UPDATE messages SET state = 'needs_input', completed_at = ?, updated_at = ? WHERE id = ?",
            (self.old(), self.old(), waiting),
        )

        report = retention.prune(self.conn, self.settings, days=30)

        self.assertEqual(report["messages"], 1)
        self.assertEqual(report["runs"], 1)
        self.assertEqual(report["events"], 1)
        self.assertEqual(report["steering"], 1)
        self.assertGreaterEqual(report["files"], 4)
        self.assertFalse(transcript.exists())
        self.assertFalse(out_dir.exists())
        self.assertFalse(log_path.exists())
        ids = {row["id"] for row in self.conn.execute("SELECT id FROM messages")}
        self.assertNotIn(message_id, ids)
        self.assertIn(queued, ids)
        self.assertIn(waiting, ids)
        self.assertIsNone(self.conn.execute("SELECT id FROM runs WHERE id = ?", (run_id,)).fetchone())
        self.assertIsNone(
            self.conn.execute("SELECT id FROM audit WHERE action = 'old.event'").fetchone()
        )

    def test_prune_removes_dispatch_aliases_for_messages(self) -> None:
        message_id, *_ = self.make_finished()
        self.conn.execute(
            "INSERT INTO dispatch_aliases(key, message_id, created_at) VALUES (?, ?, ?)",
            ("scope:old", message_id, self.old()),
        )

        report = retention.prune(self.conn, self.settings, days=30)

        self.assertEqual(report["messages"], 1)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM dispatch_aliases").fetchone()[0], 0
        )

    def test_prune_clears_dispatch_aliases_without_cascade_schema(self) -> None:
        message_id, *_ = self.make_finished()
        self.conn.execute("PRAGMA foreign_keys=OFF")
        self.conn.execute("DROP TABLE dispatch_aliases")
        self.conn.execute(
            "CREATE TABLE dispatch_aliases ("
            "key TEXT PRIMARY KEY, "
            "message_id TEXT NOT NULL REFERENCES messages(id), "
            "created_at TEXT NOT NULL)"
        )
        self.conn.execute(
            "INSERT INTO dispatch_aliases(key, message_id, created_at) VALUES (?, ?, ?)",
            ("scope:old", message_id, self.old()),
        )
        self.conn.execute("PRAGMA foreign_keys=ON")

        report = retention.prune(self.conn, self.settings, days=30)

        self.assertEqual(report["messages"], 1)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM dispatch_aliases").fetchone()[0], 0
        )

    def test_prune_dry_run_changes_nothing(self) -> None:
        message_id, run_id, transcript, out_dir, log_path = self.make_finished()

        report = retention.prune(self.conn, self.settings, days=30, dry_run=True)

        self.assertTrue(report["dry_run"])
        self.assertEqual(report["messages"], 1)
        self.assertTrue(transcript.exists())
        self.assertTrue(out_dir.exists())
        self.assertTrue(log_path.exists())
        self.assertIsNotNone(
            self.conn.execute("SELECT id FROM messages WHERE id = ?", (message_id,)).fetchone()
        )
        self.assertIsNotNone(self.conn.execute("SELECT id FROM runs WHERE id = ?", (run_id,)).fetchone())

    def test_prune_expires_events_and_transcripts_independently(self) -> None:
        message_id, run_id, transcript, out_dir, log_path = self.make_finished()
        recent = db.iso()
        self.conn.execute(
            "UPDATE messages SET state = 'done', completed_at = ?, updated_at = ? WHERE id = ?",
            (recent, recent, message_id),
        )
        ten_days = db.iso(db.utcnow() - timedelta(days=10))
        self.conn.execute(
            "UPDATE runs SET started_at = ?, ended_at = ? WHERE id = ?",
            (ten_days, ten_days, run_id),
        )
        self.conn.execute("UPDATE events SET ts = ? WHERE run_id = ?", (ten_days, run_id))

        report = retention.prune(
            self.conn, self.settings, days=30, events_days=7, transcripts_days=7
        )

        self.assertEqual(report["events_expired"], 1)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM events WHERE run_id = ?", (run_id,)).fetchone()[0],
            0,
        )
        self.assertFalse(transcript.exists())
        self.assertFalse(out_dir.exists())
        self.assertFalse(log_path.exists())
        # The message and run row are kept under the longer message window.
        self.assertIsNotNone(
            self.conn.execute("SELECT id FROM messages WHERE id = ?", (message_id,)).fetchone()
        )
        run = self.conn.execute("SELECT transcript_path, log_path FROM runs WHERE id = ?", (run_id,)).fetchone()
        self.assertIsNotNone(run)
        self.assertIsNone(run["transcript_path"])
        self.assertIsNone(run["log_path"])

    def test_prune_drops_historical_delta_rows(self) -> None:
        message_id = self.enqueue(subject="noise")
        now = db.iso()
        self.conn.execute(
            "UPDATE messages SET state = 'done', completed_at = ?, updated_at = ? WHERE id = ?",
            (now, now, message_id),
        )
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, status, started_at, ended_at) "
            "VALUES ('run_terminal', ?, 'main', 'completed', ?, ?)",
            (message_id, now, now),
        )
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, status, started_at) "
            "VALUES ('run_live', ?, 'main', 'running', ?)",
            (message_id, now),
        )
        for seq, run_id, event_type in (
            (1, "run_terminal", "assistant.tool_call_delta"),
            (2, "run_terminal", "assistant.message"),
            (3, "run_live", "assistant.tool_call_delta"),
        ):
            self.conn.execute(
                "INSERT INTO events(run_id, seq, ts, type, payload) VALUES (?, ?, ?, ?, '{}')",
                (run_id, seq, now, event_type),
            )

        report = retention.prune(
            self.conn, self.settings, days=30, events_days=0, transcripts_days=0
        )

        self.assertEqual(report["events_noise"], 1)
        remaining = {
            (row["run_id"], row["seq"])
            for row in self.conn.execute("SELECT run_id, seq FROM events")
        }
        self.assertEqual(remaining, {("run_terminal", 2), ("run_live", 3)})

    def test_event_window_is_independent_of_transcript_window(self) -> None:
        message_id, run_id, transcript, out_dir, log_path = self.make_finished()
        recent = db.iso()
        self.conn.execute(
            "UPDATE messages SET state = 'done', completed_at = ?, updated_at = ? WHERE id = ?",
            (recent, recent, message_id),
        )
        ten_days = db.iso(db.utcnow() - timedelta(days=10))
        self.conn.execute(
            "UPDATE runs SET started_at = ?, ended_at = ? WHERE id = ?",
            (ten_days, ten_days, run_id),
        )
        self.conn.execute("UPDATE events SET ts = ? WHERE run_id = ?", (ten_days, run_id))

        report = retention.prune(
            self.conn, self.settings, days=30, events_days=1, transcripts_days=30
        )

        self.assertEqual(report["events_expired"], 1)
        self.assertTrue(transcript.exists())
        self.assertTrue(out_dir.exists())
        self.assertTrue(log_path.exists())
        run = self.conn.execute("SELECT transcript_path, log_path FROM runs WHERE id = ?", (run_id,)).fetchone()
        self.assertEqual(run["transcript_path"], str(transcript))
        self.assertEqual(run["log_path"], str(log_path))


class BackupTests(OrgTestCase):
    def populate(self) -> None:
        memory.upsert(
            self.conn, scope="agent", owner="main", key="deploy.tool", value="Fly.io"
        )
        memory.append_fact(self.home, "agent", self.home / "agents" / "main", "deploy.tool", "Fly.io")
        memory.journal_append(self.home / "agents" / "main", "## note\n\njournal body", source="test")
        (self.home / "shared" / "memory").mkdir(parents=True, exist_ok=True)
        (self.home / "shared" / "memory" / "facts.md").write_text("# Shared facts\n", encoding="utf-8")
        (self.home / "copilot.env").write_text("SECRET=1\n", encoding="utf-8")
        (self.home / "system" / "config").mkdir(parents=True, exist_ok=True)
        (self.home / "system" / "config" / "org.json").write_text("{}\n", encoding="utf-8")

    def test_create_and_extract_round_trip(self) -> None:
        self.populate()
        archive = self.home / "runtime" / "backups" / "test.tar.gz"

        info = backup.create(self.settings, destination=archive)

        self.assertTrue(archive.is_file())
        self.assertGreater(info["bytes"], 0)
        with tarfile.open(archive, "r:gz") as tar:
            names = set(tar.getnames())
        self.assertIn("runtime/db/agents.sqlite", names)
        self.assertIn("manifest.json", names)
        self.assertIn("agents/main/memory/facts.md", names)
        self.assertNotIn("copilot.env", names)

        target = self.home / "restore"
        result = backup.extract(archive, target)

        self.assertGreater(result["files"], 2)
        self.assertIn("Fly.io", (target / "agents" / "main" / "memory" / "facts.md").read_text())
        self.assertTrue((target / "system" / "config" / "org.json").is_file())
        self.assertFalse((target / "copilot.env").exists())

    def test_extract_rejects_traversal(self) -> None:
        archive = self.home / "evil.tar.gz"
        with tarfile.open(archive, "w:gz") as tar:
            payload = b"escape"
            info = tarfile.TarInfo("../escape.txt")
            info.size = len(payload)
            tar.addfile(info, io.BytesIO(payload))

        with self.assertRaises(backup.BackupError):
            backup.extract(archive, self.home / "restore")

    def test_in_place_requires_force_and_stopped_supervisor(self) -> None:
        archive = self.home / "runtime" / "backups" / "test.tar.gz"
        backup.create(self.settings, destination=archive)

        with self.assertRaises(backup.BackupError):
            backup.restore_in_place(self.settings, archive)

        lock = self.settings.runtime_dir / "supervisor.lock"
        lock.write_text(str(os.getpid()), encoding="utf-8")
        with self.assertRaises(backup.BackupError):
            backup.restore_in_place(self.settings, archive, force=True)

    def test_in_place_guard_sees_supervisor_through_held_lock(self) -> None:
        # inside an agent run the lock pid is invisible (PID namespace), but the
        # flock is not: the guard must still refuse instead of silently passing
        archive = self.home / "runtime" / "backups" / "test.tar.gz"
        backup.create(self.settings, destination=archive)
        (self.settings.runtime_dir / "supervisor.lock").write_text("4194304", encoding="utf-8")
        with mock.patch.object(restart, "_pid_alive", return_value=False), mock.patch.object(
            restart, "_lock_held", return_value=True
        ):
            with self.assertRaises(backup.BackupError) as ctx:
                backup.restore_in_place(self.settings, archive, force=True)
        # assert the guard fired, not a later failure (e.g. a missing-paths error)
        self.assertIn("stop the supervisor", str(ctx.exception))


class NotifierTests(unittest.TestCase):
    def test_describe_unconfigured_and_no_send(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(home=Path(tmp), file_env={}, env={})
            info = notifier.describe(settings)
            self.assertFalse(info["configured"])
            self.assertEqual(set(info["missing"]), {"AGENTS_SMTP_HOST", "AGENTS_EMAIL_TO"})
            self.assertFalse(notifier.notify(settings, "report", "subject", "body"))

    def test_describe_never_exposes_password(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(home=Path(tmp), file_env={
                    "AGENTS_SMTP_HOST": "smtp.example.com",
                    "AGENTS_EMAIL_TO": "ops@example.com",
                    "AGENTS_SMTP_USER": "user",
                    "AGENTS_SMTP_PASSWORD": "hunter2",
                },
                env={},
            )
            info = notifier.describe(settings)
            self.assertTrue(info["configured"])
            self.assertEqual(info["recipients"], ["ops@example.com"])
            self.assertNotIn("hunter2", json.dumps(info))
            self.assertNotIn("password", info)


class MetricsTests(OrgTestCase):
    def test_snapshot_and_prometheus(self) -> None:
        self.enqueue(subject="queued work")
        message_id = self.enqueue(subject="finished work")
        now = db.iso()
        self.conn.execute(
            "UPDATE messages SET state = 'done', completed_at = ?, updated_at = ? WHERE id = ?",
            (now, now, message_id),
        )
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, status, credits, tokens_json, started_at) "
            "VALUES ('run_metrics', ?, 'main', 'completed', 5.0, ?, ?)",
            (
                message_id,
                json.dumps({"inputTokens": 12, "outputTokens": 4}),
                now,
            ),
        )

        data = metrics.snapshot(self.conn, days=7)
        text = metrics.render_prometheus(data)

        self.assertGreaterEqual(data["messages"]["queued"], 1)
        self.assertEqual(data["runs"]["total"], 1)
        self.assertEqual(data["tokens"]["input"], 12)
        self.assertEqual(data["tokens"]["output"], 4)
        self.assertEqual(data["nano_aiu"], 5.0)
        main = next(item for item in data["agents"] if item["name"] == "main")
        self.assertEqual(main["runs"], 1)
        self.assertEqual(main["input_tokens"], 12)
        self.assertIn('agents_messages{state="queued"}', text)
        self.assertIn("agents_tokens_total{kind=\"input\"} 12", text)
        self.assertIn('agents_agent_runs{agent="main"} 1', text)

    def test_snapshot_project_task_rollup_and_durations(self) -> None:
        first = self.enqueue(subject="first task", project="demo")
        second = self.enqueue(subject="second task", project="demo")
        now = db.utcnow()
        runs = [
            # (id, message, agent, status, input, output, started, ended)
            ("run_a", first, "main", "completed", 10, 4, now - timedelta(seconds=65), now - timedelta(seconds=5)),
            ("run_b", first, "main", "failed", 5, 1, now - timedelta(seconds=125), now - timedelta(seconds=5)),
            ("run_c", second, "tester", "completed", 3, 2, now - timedelta(seconds=5), now - timedelta(seconds=8)),
        ]
        for run_id, message_id, agent, status, tin, tout, started, ended in runs:
            self.conn.execute(
                "INSERT INTO runs(id, message_id, agent, project, status, tokens_json, started_at, ended_at) "
                "VALUES (?, ?, ?, NULL, ?, ?, ?, ?)",
                (run_id, message_id, agent, status,
                 json.dumps({"inputTokens": tin, "outputTokens": tout}),
                 db.iso(started), db.iso(ended)),
            )

        data = metrics.snapshot(self.conn, days=7)

        # Existing contract keys keep their shape.
        for key in (
            "generated_at", "window_days", "since", "messages", "queued", "running",
            "oldest_queued_seconds", "runs", "failures", "tokens", "models",
            "context", "tool_output", "nano_aiu", "cancellations", "agents", "daily",
        ):
            self.assertIn(key, data)
        self.assertEqual(data["runs"]["total"], 3)
        self.assertEqual(data["tokens"]["input"], 18)
        self.assertEqual(data["tokens"]["output"], 7)
        main = next(item for item in data["agents"] if item["name"] == "main")
        self.assertEqual(main["duration"]["runs"], 2)

        project = data["projects"][0]
        self.assertEqual(project["project"], "demo")
        self.assertEqual(project["runs"], 3)
        self.assertEqual(project["completed"], 2)
        self.assertEqual(project["failed"], 1)
        self.assertEqual(project["tasks"], 2)
        self.assertEqual(project["tokens"]["input"], 18)
        self.assertEqual(project["tokens"]["output"], 7)
        self.assertEqual(project["duration"]["p50_seconds"], 60.0)

        self.assertEqual([task["message_id"] for task in data["tasks"]], [first, second])
        self.assertEqual(data["tasks_total"], 2)
        top = data["tasks"][0]
        self.assertEqual(top["subject"], "first task")
        self.assertEqual(top["runs"], 2)
        self.assertEqual(top["tokens"]["input"], 15)
        self.assertEqual(top["duration"]["runs"], 2)
        # The negative-duration run is skipped everywhere.
        self.assertEqual(data["durations"]["overall"]["runs"], 2)
        self.assertEqual(data["durations"]["overall"]["p90_seconds"], 120.0)
        self.assertEqual(data["durations"]["by_agent"]["main"], main["duration"])
        self.assertIn("demo", data["durations"]["by_project"])
        self.assertIn("projects:", metrics.render_table(data))
        self.assertIn("p50=60.0s", metrics.render_table(data))

    def test_cancellations_record_reason_and_aggregate(self) -> None:
        self._schedule("sched_x")
        operator = self.enqueue(subject="op cancel")
        timeout = self.enqueue(subject="schedule cancel", idempotency_key="sched_x:slot")
        legacy = self.enqueue(subject="legacy cancel")
        inbox.set_state(self.conn, operator, "cancelled", reason="operator")
        inbox.set_state(self.conn, timeout, "cancelled", reason="timeout")
        now = db.iso()
        self.conn.execute(
            "UPDATE messages SET state = 'cancelled', completed_at = ?, updated_at = ? WHERE id = ?",
            (now, now, legacy),
        )

        data = metrics.snapshot(self.conn, days=7)
        cancellations = data["cancellations"]

        self.assertEqual(cancellations["total"], 3)
        self.assertEqual(cancellations["by_reason"]["operator"], 1)
        self.assertEqual(cancellations["by_reason"]["timeout"], 1)
        self.assertEqual(cancellations["by_reason"]["unrecorded"], 1)
        self.assertEqual(cancellations["by_agent"]["main"], 3)
        self.assertEqual(cancellations["by_schedule"]["sched_x"], 1)
        self.assertEqual(cancellations["by_schedule"]["unscheduled"], 2)
        text = metrics.render_prometheus(data)
        self.assertIn('agents_cancelled{reason="operator"} 1', text)
        self.assertIn("agents_cancelled_total 3", text)
        self.assertIn("operator", metrics.render_table(data))

    def test_set_state_cancel_stores_non_empty_reason(self) -> None:
        message_id = self.enqueue()
        inbox.set_state(self.conn, message_id, "cancelled")
        self.assertEqual(self.message_row(message_id)["cancel_reason"], "unspecified")

    def test_cancel_reason_survives_runner_finish(self) -> None:
        message_id = self.enqueue()
        inbox.set_state(self.conn, message_id, "cancelled", reason="budget cap")
        # The runner closes the already-cancelled message again when the run ends.
        inbox.set_state(self.conn, message_id, "cancelled")
        self.assertEqual(self.message_row(message_id)["cancel_reason"], "budget cap")

    def test_cli_cancel_records_reason(self) -> None:
        message_id = self.enqueue()
        args = argparse.Namespace(home=str(self.home), id=message_id, reason="budget cap")
        self.assertEqual(cli.cmd_cancel(args), 0)
        self.assertEqual(self.message_row(message_id)["cancel_reason"], "budget cap")

    def test_cancellations_report_codes_and_keep_text(self) -> None:
        coded = self.enqueue(subject="superseded cancel")
        text_only = self.enqueue(subject="legacy cancel")
        inbox.set_state(
            self.conn, coded, "cancelled",
            reason="superseded by #2", code="superseded",
        )
        inbox.set_state(self.conn, text_only, "cancelled", reason="free text only")

        data = metrics.snapshot(self.conn, days=7)
        self.assertEqual(data["cancellations"]["total"], 2)
        self.assertEqual(data["cancellations"]["by_code"]["superseded"], 1)
        # SI-131: a cancel with no code defaults to the named "unspecified" code.
        self.assertEqual(data["cancellations"]["by_code"]["unspecified"], 1)
        self.assertEqual(data["cancellations"]["by_reason"]["free text only"], 1)
        self.assertEqual(
            db.loads(self.message_row(coded)["cancel_detail"], {}),
            {"code": "superseded", "text": "superseded by #2"},
        )
        self.assertEqual(
            db.loads(self.message_row(text_only)["cancel_detail"], {}),
            {"code": "unspecified", "text": "free text only"},
        )
        self.assertEqual(data["cancellations"]["coverage"]["code_recorded"], 2)
        text = metrics.render_prometheus(data)
        self.assertIn('agents_cancelled_total{code="superseded"} 1', text)
        self.assertIn('agents_cancelled_total{code="unspecified"} 1', text)
        self.assertIn("by code:", metrics.render_table(data))

    def test_unknown_cancel_code_is_rejected(self) -> None:
        message_id = self.enqueue()
        with self.assertRaises(ValueError):
            inbox.set_state(self.conn, message_id, "cancelled", code="nonsense")
        args = argparse.Namespace(
            home=str(self.home), id=message_id, reason=None, reason_code="nonsense",
        )
        self.assertEqual(cli.cmd_cancel(args), 2)
        self.assertEqual(self.message_row(message_id)["state"], "queued")
        self.assertIsNone(self.message_row(message_id)["cancel_detail"])

    def test_cli_cancel_default_code_and_explicit_code(self) -> None:
        defaulted = self.enqueue()
        explicit = self.enqueue()
        self.assertEqual(
            cli.cmd_cancel(argparse.Namespace(home=str(self.home), id=defaulted)), 0
        )
        self.assertEqual(self.message_row(defaulted)["cancel_reason"], "operator")
        self.assertEqual(
            db.loads(self.message_row(defaulted)["cancel_detail"], {})["code"], "operator"
        )
        self.assertEqual(
            cli.cmd_cancel(
                argparse.Namespace(
                    home=str(self.home), id=explicit, reason="wrong ticket",
                    reason_code="duplicate",
                )
            ),
            0,
        )
        self.assertEqual(
            db.loads(self.message_row(explicit)["cancel_detail"], {}),
            {"code": "duplicate", "text": "wrong ticket"},
        )

    def test_cli_dismiss_reason_code_and_legacy_reason(self) -> None:
        coded = self.enqueue(subject="stale question")
        legacy = self.enqueue(subject="answered question")
        inbox.set_state(self.conn, coded, "needs_input", mailbox=self.mailbox)
        inbox.set_state(self.conn, legacy, "needs_input", mailbox=self.mailbox)
        self.assertEqual(
            cli.cmd_dismiss(
                argparse.Namespace(
                    home=str(self.home), ids=[coded], all=False, reason=None,
                    reason_code="stale",
                )
            ),
            0,
        )
        self.assertEqual(
            db.loads(self.message_row(coded)["cancel_detail"], {})["code"], "stale"
        )
        self.assertEqual(
            cli.cmd_dismiss(
                argparse.Namespace(
                    home=str(self.home), ids=[legacy], all=False,
                    reason="answered in email", reason_code=None,
                )
            ),
            0,
        )
        detail = db.loads(self.message_row(legacy)["cancel_detail"], {})
        # SI-131: a free-text dismiss with no code gets the named default.
        self.assertEqual(detail["code"], "unspecified")
        self.assertEqual(detail["text"], "answered in email")
        self.assertEqual(self.message_row(legacy)["cancel_reason"], "answered in email")

    def _schedule(self, schedule_id: str) -> None:
        self.conn.execute(
            "INSERT INTO schedules(id, agent, spec_json, next_run, last_run, enabled, updated_at) "
            "VALUES (?, 'main', '{}', NULL, NULL, 1, ?)",
            (schedule_id, db.iso()),
        )

    def _run_for(
        self, message_id: str, *, status: str, credits: float, tokens: dict, agent: str = "main"
    ) -> None:
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, status, credits, tokens_json, started_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (f"run_{message_id}", message_id, agent, status, credits, json.dumps(tokens), db.iso()),
        )

    def test_schedule_costs_attributes_explicit_schedule_ids(self) -> None:
        self._schedule("sched_x")
        ticks = [
            ("2026-11-18T10:00:00Z", "completed", 2.0, {"inputTokens": 10, "outputTokens": 3}),
            ("2026-11-18T11:00:00Z", "failed", 4.0, {"inputTokens": 20, "outputTokens": 5}),
        ]
        for slot, status, credits, tokens in ticks:
            message_id = self.enqueue(subject=f"tick {slot}", idempotency_key=f"sched_x:{slot}")
            self._run_for(message_id, status=status, credits=credits, tokens=tokens)
        control = self.enqueue(subject="action", idempotency_key="msg_control:action:0")
        self._run_for(control, status="completed", credits=99.0, tokens={"inputTokens": 999})

        self.assertNotIn("schedules", metrics.snapshot(self.conn, days=7))
        data = metrics.snapshot(self.conn, days=7, schedules=True)

        self.assertEqual(len(data["schedules"]), 1)
        bucket = data["schedules"][0]
        self.assertEqual(bucket["schedule"], "sched_x")
        self.assertEqual(bucket["ticks"], 2)
        self.assertEqual(bucket["completed"], 1)
        self.assertEqual(bucket["failed"], 1)
        self.assertEqual(bucket["nano_aiu"], 6.0)
        self.assertEqual(bucket["credits_per_tick"], 3.0)
        self.assertEqual(bucket["input_tokens"], 30)
        self.assertEqual(bucket["output_tokens"], 8)

    def test_schedule_costs_attributes_ids_without_sched_prefix(self) -> None:
        self._schedule("digest")
        message_id = self.enqueue(
            subject="digest tick", idempotency_key="digest:2026-11-18T09:00:00Z"
        )
        self._run_for(message_id, status="completed", credits=1.5, tokens={"inputTokens": 7})

        data = metrics.snapshot(self.conn, days=7, schedules=True)

        self.assertEqual([bucket["schedule"] for bucket in data["schedules"]], ["digest"])
        self.assertEqual(data["schedules"][0]["ticks"], 1)
        self.assertEqual(data["schedules"][0]["input_tokens"], 7)

    def _budget_ticks(self, schedule_id: str, ticks: list[tuple[str, float, dict]]) -> None:
        self._schedule(schedule_id)
        for slot, credits, tokens in ticks:
            message_id = self.enqueue(
                subject=f"tick {slot}", idempotency_key=f"{schedule_id}:{slot}"
            )
            self._run_for(message_id, status="completed", credits=credits, tokens=tokens)

    def _budget(
        self, *, schedule: str | None = None, agent: str | None = None, max_tokens: int, days: int = 7
    ) -> argparse.Namespace:
        config_dir = self.home / "system" / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "org.json").write_text(
            json.dumps(
                {
                    "agents": {"main": {}, "frontend": {}, "reviewer": {}},
                    "projects": {},
                    "schedules": [],
                }
            ),
            encoding="utf-8",
        )
        return argparse.Namespace(
            home=str(self.home),
            schedule=schedule,
            agent=agent,
            max_tokens=max_tokens,
            days=days,
            json=False,
        )

    def test_budget_under_cap_exits_zero(self) -> None:
        self._budget_ticks(
            "sched_budget",
            [
                ("2026-11-18T10:00:00Z", 0.0, {"inputTokens": 1000, "outputTokens": 100}),
                ("2026-11-18T14:00:00Z", 0.0, {"inputTokens": 500, "outputTokens": 50}),
            ],
        )

        result = metrics.budget_check(self.conn, schedule="sched_budget", max_tokens=3000)

        self.assertFalse(result["over_budget"])
        self.assertEqual(result["measured_tokens"], 1650)
        self.assertEqual(result["ticks"], 2)
        self.assertIn("within budget", result["reason"])
        self.assertEqual(
            cli.cmd_metrics_budget(self._budget(schedule="sched_budget", max_tokens=3000)), 0
        )

    def test_budget_over_cap_exits_nonzero_with_reason(self) -> None:
        self._budget_ticks(
            "sched_budget",
            [
                ("2026-11-18T10:00:00Z", 0.0, {"inputTokens": 1_700_000, "outputTokens": 20_000}),
            ],
        )

        result = metrics.budget_check(self.conn, schedule="sched_budget", max_tokens=1_500_000)

        self.assertTrue(result["over_budget"])
        self.assertEqual(result["measured_tokens"], 1_720_000)
        self.assertIn("over budget", result["reason"])
        self.assertIn("1.72M tokens in 7d > 1.50M", result["reason"])
        self.assertEqual(
            cli.cmd_metrics_budget(self._budget(schedule="sched_budget", max_tokens=1_500_000)), 1
        )

    def test_budget_with_no_ticks_does_not_skip(self) -> None:
        self._schedule("sched_idle")

        result = metrics.budget_check(self.conn, schedule="sched_idle", max_tokens=10)

        self.assertFalse(result["over_budget"])
        self.assertEqual(result["measured_tokens"], 0)
        self.assertEqual(result["ticks"], 0)
        self.assertIn("no ticks", result["reason"])
        self.assertEqual(
            cli.cmd_metrics_budget(self._budget(schedule="sched_idle", max_tokens=10)), 0
        )

    def test_budget_credits_never_rescue_a_token_overspend(self) -> None:
        self._budget_ticks(
            "sched_credits",
            [
                ("2026-11-18T10:00:00Z", 9.0, {"inputTokens": 5000, "outputTokens": 0}),
                ("2026-11-18T14:00:00Z", 0.0, {"inputTokens": 0, "outputTokens": 0}),
            ],
        )

        over = metrics.budget_check(self.conn, schedule="sched_credits", max_tokens=1000)
        under = metrics.budget_check(self.conn, schedule="sched_credits", max_tokens=10_000)

        self.assertTrue(over["over_budget"])
        self.assertEqual(over["credits"], 9.0)
        self.assertFalse(under["over_budget"])
        self.assertEqual(under["credits"], 9.0)

    def test_budget_unknown_schedule_is_a_config_error(self) -> None:
        result = metrics.budget_check(self.conn, schedule="sched_missing", max_tokens=10)

        self.assertFalse(result["over_budget"])
        self.assertIn("unknown schedule", result.get("error", ""))
        self.assertEqual(
            cli.cmd_metrics_budget(self._budget(schedule="sched_missing", max_tokens=10)), 2
        )

    def test_budget_default_cap_is_ten_million(self) -> None:
        self.assertEqual(metrics.DEFAULT_BUDGET_TOKENS, 10_000_000)
        self.assertEqual(metrics.DEFAULT_BUDGET_WARN_AT, 0.8)
        args = cli.build_parser().parse_args(["metrics", "budget", "--schedule", "sched_budget"])
        self.assertEqual(args.max_tokens, 10_000_000)
        self.assertEqual(args.warn_at, 0.8)
        self.assertFalse(args.escalate)

    def test_budget_warning_band_runs_and_escalates(self) -> None:
        self._budget_ticks(
            "sched_warn",
            [("2026-11-18T10:00:00Z", 0.0, {"inputTokens": 8_200_000, "outputTokens": 100_000})],
        )

        result = metrics.budget_check(self.conn, schedule="sched_warn", max_tokens=10_000_000)

        self.assertFalse(result["over_budget"])
        self.assertTrue(result["warning"])
        self.assertEqual(result["band"], "warning")
        self.assertIn("warning:", result["reason"])
        subject, body = metrics.budget_escalation(result, override_tokens=20_000_000)
        self.assertIn("8.30M", subject)
        self.assertIn("10,000,000", body)
        self.assertIn("20,000,000", body)
        args = self._budget(schedule="sched_warn", max_tokens=10_000_000)
        args.escalate = True
        with mock.patch.object(cli.outbox, "enqueue", return_value=None) as enqueue:
            self.assertEqual(cli.cmd_metrics_budget(args), 0)
        enqueue.assert_called_once()
        self.assertIn("warning band", enqueue.call_args.kwargs["subject"])
        self.assertIn("sched_warn", enqueue.call_args.kwargs["idempotency_key"])

    def test_budget_over_cap_skips_and_escalates(self) -> None:
        self._budget_ticks(
            "sched_over",
            [("2026-11-18T10:00:00Z", 0.0, {"inputTokens": 10_500_000, "outputTokens": 500_000})],
        )

        result = metrics.budget_check(self.conn, schedule="sched_over", max_tokens=10_000_000)

        self.assertTrue(result["over_budget"])
        self.assertEqual(result["band"], "over")
        self.assertIn("over budget", result["reason"])
        args = self._budget(schedule="sched_over", max_tokens=10_000_000)
        args.escalate = True
        with mock.patch.object(cli.outbox, "enqueue", return_value=None) as enqueue:
            self.assertEqual(cli.cmd_metrics_budget(args), 1)
        body = enqueue.call_args.kwargs["body"]
        self.assertIn("at/over the cap", body)
        self.assertIn("11,000,000", body)

    def _agent_run(self, agent: str, tokens: dict, *, credits: float = 0.0) -> None:
        message_id = self.enqueue(subject=f"work for {agent}")
        self._run_for(
            message_id, status="completed", credits=credits, tokens=tokens, agent=agent
        )

    def test_budget_agent_under_cap_exits_zero(self) -> None:
        self._agent_run("frontend", {"inputTokens": 800, "outputTokens": 200})

        result = metrics.budget_check(
            self.conn, agent="frontend", max_tokens=2000, known_agents={"frontend", "main"}
        )

        self.assertFalse(result["over_budget"])
        self.assertEqual(result["scope"], "agent")
        self.assertEqual(result["agent"], "frontend")
        self.assertEqual(result["measured_tokens"], 1000)
        self.assertIn("within budget", result["reason"])
        self.assertIn("frontend", result["reason"])
        self.assertEqual(
            cli.cmd_metrics_budget(self._budget(agent="frontend", max_tokens=2000)), 0
        )

    def test_budget_agent_over_cap_exits_nonzero_with_reason(self) -> None:
        self._agent_run(
            "frontend", {"inputTokens": 2_700_000, "outputTokens": 60_000}, credits=0.0
        )

        result = metrics.budget_check(
            self.conn, agent="frontend", max_tokens=1_500_000, known_agents={"frontend"}
        )

        self.assertTrue(result["over_budget"])
        self.assertEqual(result["measured_tokens"], 2_760_000)
        self.assertIn("over budget", result["reason"])
        self.assertIn("2.76M tokens in 7d > 1.50M", result["reason"])
        self.assertIn("agent frontend", result["reason"])
        self.assertEqual(
            cli.cmd_metrics_budget(self._budget(agent="frontend", max_tokens=1_500_000)), 1
        )

    def test_budget_agent_unknown_is_a_config_error(self) -> None:
        result = metrics.budget_check(
            self.conn, agent="ghost", max_tokens=10, known_agents={"main"}
        )

        self.assertFalse(result["over_budget"])
        self.assertIn("unknown agent", result.get("error", ""))
        self.assertEqual(cli.cmd_metrics_budget(self._budget(agent="ghost", max_tokens=10)), 2)

    def test_budget_agent_with_no_runs_does_not_skip(self) -> None:
        self._agent_run("frontend", {"inputTokens": 5000})

        result = metrics.budget_check(
            self.conn, agent="reviewer", max_tokens=10, known_agents={"frontend", "reviewer"}
        )

        self.assertFalse(result["over_budget"])
        self.assertEqual(result["measured_tokens"], 0)
        self.assertEqual(result["ticks"], 0)
        self.assertIn("no ticks", result["reason"])
        self.assertIn("reviewer", result["reason"])
        self.assertEqual(
            cli.cmd_metrics_budget(self._budget(agent="reviewer", max_tokens=10)), 0
        )

    def test_budget_agent_clamps_day_window(self) -> None:
        self._agent_run("frontend", {"inputTokens": 100})

        low = metrics.budget_check(
            self.conn, agent="frontend", max_tokens=1000, days=0, known_agents={"frontend"}
        )
        high = metrics.budget_check(
            self.conn, agent="frontend", max_tokens=1000, days=999, known_agents={"frontend"}
        )

        self.assertEqual(low["days"], 1)
        self.assertEqual(high["days"], 365)
        self.assertEqual(low["measured_tokens"], 100)
        self.assertEqual(high["measured_tokens"], 100)


    def test_test_command_kind_separates_scope_from_mentions(self) -> None:
        self.assertEqual(
            metrics.test_command_kind("python3 -m unittest discover -s system/tests -v"), "full"
        )
        self.assertEqual(
            metrics.test_command_kind("python3 -m unittest system.tests.test_core.MetricsTests -v"),
            "scoped",
        )
        self.assertEqual(metrics.test_command_kind("./agentsctl pr tests 42"), "scoped")
        self.assertIsNone(metrics.test_command_kind("grep -rn unittest system/agentsctl"))

    def test_test_block_time_pairs_tool_events(self) -> None:
        message_id = self.enqueue()
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, status, started_at)"
            " VALUES ('run_tests_block', ?, 'implementer', 'completed', '2026-11-21T10:00:00Z')",
            (message_id,),
        )
        events = [
            ("tool.execution_start", "2026-11-21T10:00:00Z",
             {"toolCallId": "c1", "toolName": "bash", "turnId": "0",
              "arguments": {"command": "python3 -m unittest system.tests.test_core.MetricsTests -v"}}),
            ("tool.execution_complete", "2026-11-21T10:01:30Z", {"toolCallId": "c1", "turnId": "0"}),
            ("tool.execution_start", "2026-11-21T10:02:00Z",
             {"toolCallId": "c2", "toolName": "bash", "turnId": "1", "arguments": {"command": "ls"}}),
            ("tool.execution_complete", "2026-11-21T10:02:30Z", {"toolCallId": "c2", "turnId": "1"}),
        ]
        for seq, (kind, ts, data) in enumerate(events):
            self.conn.execute(
                "INSERT INTO events(run_id, seq, ts, type, payload) VALUES"
                " ('run_tests_block', ?, ?, ?, ?)",
                (seq, ts, kind, json.dumps({"type": kind, "data": data})),
            )

        block = metrics.test_block_time(self.conn)

        self.assertEqual(block["runs_with_tests"], 1)
        self.assertEqual(block["runs"][0]["seconds"], 90.0)
        self.assertEqual(block["runs"][0]["calls"], 1)
        self.assertEqual(block["runs"][0]["turns"][0]["kinds"], {"scoped": 1})
        self.assertEqual(block["turn_seconds"]["median"], 90.0)
        self.assertEqual(block["unmatched"], 0)

    def test_queue_depth_reconstructs_pm_load(self) -> None:
        first = self.enqueue(to="pm")
        second = self.enqueue(to="pm")
        self.conn.execute(
            "UPDATE messages SET created_at = '2026-11-21T10:00:00Z' WHERE id IN (?, ?)",
            (first, second),
        )
        self.conn.execute(
            "UPDATE messages SET state = 'done', completed_at = '2026-11-21T10:05:00Z' WHERE id = ?",
            (first,),
        )

        depth = metrics.queue_depth(self.conn, since="2026-11-21", until="2026-11-22")

        self.assertEqual(depth["days"][0]["max"], 2)
        self.assertEqual(depth["days"][0]["median"], 1)
        self.assertEqual(depth["samples"], 1440)

    def test_tests_report_documents_sources_and_caveats(self) -> None:
        data = metrics.tests_report(
            self.conn, since="2026-11-21", until="2026-11-22", projects=[], use_gh=False
        )
        text = metrics.render_tests_report(data)

        self.assertIn("tool.execution_start", data["data_sources"]["test_block_time"])
        self.assertTrue(data["caveats"])
        self.assertIn("test acceptance metrics 2026-11-21..2026-11-22", text)


class OutboxTests(OrgTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.email_settings = Settings(
            home=self.home,
            file_env={
                "AGENTS_SMTP_HOST": "smtp.gmail.com",
                "AGENTS_SMTP_USER": "agents@example.com",
                "AGENTS_SMTP_PASSWORD": "app-password",
                "AGENTS_EMAIL_FROM": "agents@example.com",
                "AGENTS_EMAIL_TO": "human@example.com",
            },
            env={},
        )

    def test_enqueue_records_thread_before_send(self) -> None:
        message_id = self.enqueue(subject="needs input")
        item = outbox.enqueue(
            self.conn,
            self.email_settings,
            kind="notification",
            agent="main",
            subject="main: needs_input — needs input",
            body="please answer",
            agent_message_id=message_id,
            root_id=message_id,
            idempotency_key="notify:run_1:needs_input",
        )
        self.assertIsNotNone(item)
        self.assertEqual(item.status, "queued")
        self.assertEqual(item.recipients, ["human@example.com"])
        row = self.conn.execute(
            "SELECT agent_message_id, status FROM email_messages WHERE message_id = ?",
            (item.message_id,),
        ).fetchone()
        self.assertEqual(row["agent_message_id"], message_id)
        self.assertEqual(row["status"], "queued")

        again = outbox.enqueue(
            self.conn,
            self.email_settings,
            kind="notification",
            agent="main",
            subject="duplicate",
            body="x",
            agent_message_id=message_id,
            idempotency_key="notify:run_1:needs_input",
        )
        self.assertEqual(again.id, item.id)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0], 1)

    def test_drain_sends_and_marks_sent(self) -> None:
        message_id = self.enqueue(subject="needs input")
        item = outbox.enqueue(
            self.conn,
            self.email_settings,
            kind="notification",
            agent="main",
            subject="a question",
            body="please answer",
            agent_message_id=message_id,
            root_id=message_id,
        )

        class FakeSMTP:
            def __init__(self, *args, **kwargs):
                self.sent = []

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def starttls(self):
                pass

            def login(self, user, password):
                pass

            def send_message(self, message):
                self.sent.append(message)

        fake = FakeSMTP()
        with mock.patch.object(outbox.smtplib, "SMTP", return_value=fake):
            result = outbox.drain(self.conn, self.email_settings)

        self.assertEqual(result["sent"], 1)
        self.assertEqual(fake.sent[0]["Message-ID"], item.message_id)
        self.assertEqual(fake.sent[0]["X-Agents-Agent"], "main")
        row = self.conn.execute("SELECT status, sent_at FROM outbox WHERE id = ?", (item.id,)).fetchone()
        self.assertEqual(row["status"], "sent")
        self.assertIsNotNone(row["sent_at"])
        mapping = self.conn.execute(
            "SELECT status FROM email_messages WHERE message_id = ?", (item.message_id,)
        ).fetchone()
        self.assertEqual(mapping["status"], "sent")

    def test_attachment_is_staged_and_sent(self) -> None:
        source = self.home / "artwork.png"
        source.write_bytes(b"\x89PNG\r\n\x1a\n fake image")
        item = outbox.enqueue(
            self.conn,
            self.email_settings,
            kind="reply",
            agent="main",
            subject="artwork",
            body="see attached",
            attachments=[str(source)],
        )
        self.assertEqual(len(item.attachments), 1)
        staged = Path(item.attachments[0])
        self.assertTrue(staged.is_file())
        self.assertNotEqual(staged, source)
        source.unlink()  # delivery must not depend on the original path

        sent = []

        class FakeSMTP:
            def __init__(self, *args, **kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def starttls(self):
                pass

            def login(self, user, password):
                pass

            def send_message(self, message):
                sent.append(message)

        with mock.patch.object(outbox.smtplib, "SMTP", return_value=FakeSMTP()):
            result = outbox.drain(self.conn, self.email_settings)
        self.assertEqual(result["sent"], 1)
        parts = list(sent[0].iter_attachments())
        self.assertEqual(len(parts), 1)
        self.assertEqual(parts[0].get_filename(), "artwork.png")
        self.assertEqual(parts[0].get_content_type(), "image/png")
        self.assertEqual(parts[0].get_payload(decode=True), b"\x89PNG\r\n\x1a\n fake image")

    def test_attachment_missing_file_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            outbox.enqueue(
                self.conn,
                self.email_settings,
                kind="reply",
                agent="main",
                subject="artwork",
                body="see attached",
                attachments=[str(self.home / "nope.png")],
            )
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0], 0)

    def test_drain_failure_keeps_item_queued_then_fails(self) -> None:
        item = outbox.enqueue(
            self.conn,
            self.email_settings,
            kind="reply",
            agent="main",
            subject="hello",
            body="body",
        )
        with mock.patch.object(outbox.smtplib, "SMTP", side_effect=OSError("no dns")):
            result = outbox.drain(self.conn, self.email_settings)
        self.assertEqual(result["failed"], 1)
        row = self.conn.execute("SELECT status, attempts, error FROM outbox WHERE id = ?", (item.id,)).fetchone()
        self.assertEqual(row["status"], "queued")
        self.assertEqual(row["attempts"], 1)
        self.assertIn("no dns", row["error"])

        self.conn.execute("UPDATE outbox SET attempts = ? WHERE id = ?", (outbox.MAX_ATTEMPTS - 1, item.id))
        with mock.patch.object(outbox.smtplib, "SMTP", side_effect=OSError("no dns")):
            outbox.drain(self.conn, self.email_settings)
        row = self.conn.execute("SELECT status FROM outbox WHERE id = ?", (item.id,)).fetchone()
        self.assertEqual(row["status"], "failed")
        self.assertTrue(outbox.retry(self.conn, self.email_settings, item.id))
        row = self.conn.execute("SELECT status, attempts FROM outbox WHERE id = ?", (item.id,)).fetchone()
        self.assertEqual((row["status"], row["attempts"]), ("queued", 0))
        # A retry updates the same row; it never enqueues a second delivery.
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0], 1)

    def test_cancel_marks_thread_mapping_cancelled(self) -> None:
        item = outbox.enqueue(
            self.conn,
            self.email_settings,
            kind="reply",
            agent="main",
            subject="cancelled",
            body="body",
            agent_message_id="msg_cancel_test",
            root_id="msg_cancel_test",
        )
        self.assertTrue(outbox.cancel(self.conn, item.id))
        row = self.conn.execute(
            "SELECT status, sending_at FROM outbox WHERE id = ?", (item.id,)
        ).fetchone()
        self.assertEqual(row["status"], "cancelled")
        self.assertIsNone(row["sending_at"])
        mapping = self.conn.execute(
            "SELECT status FROM email_messages WHERE message_id = ?", (item.message_id,)
        ).fetchone()
        self.assertEqual(mapping["status"], "cancelled")

    def test_recover_stale_requeues_interrupted_sends(self) -> None:
        item = outbox.enqueue(
            self.conn, self.email_settings, kind="reply", agent="main", subject="s", body="b"
        )
        self.conn.execute(
            "UPDATE outbox SET status = 'sending', attempts = 1, sending_at = ? WHERE id = ?",
            (db.iso_shift(-3600), item.id),
        )
        result = outbox.recover_stale(self.conn)
        self.assertEqual(result["requeued"], 1)
        row = self.conn.execute(
            "SELECT status, sending_at FROM outbox WHERE id = ?", (item.id,)
        ).fetchone()
        self.assertEqual(row["status"], "queued")
        self.assertIsNone(row["sending_at"])

        self.conn.execute(
            "UPDATE outbox SET status = 'sending', attempts = ?, sending_at = ? WHERE id = ?",
            (outbox.MAX_ATTEMPTS, db.iso_shift(-3600), item.id),
        )
        result = outbox.recover_stale(self.conn)
        self.assertEqual(result["failed"], 1)
        row = self.conn.execute("SELECT status FROM outbox WHERE id = ?", (item.id,)).fetchone()
        self.assertEqual(row["status"], "failed")

    def test_recover_stale_leaves_fresh_sends_alone(self) -> None:
        item = outbox.enqueue(
            self.conn, self.email_settings, kind="reply", agent="main", subject="s", body="b"
        )
        self.conn.execute(
            "UPDATE outbox SET status = 'sending', sending_at = ? WHERE id = ?",
            (db.iso(), item.id),
        )
        self.assertEqual(outbox.recover_stale(self.conn)["recovered"], 0)
        row = self.conn.execute("SELECT status FROM outbox WHERE id = ?", (item.id,)).fetchone()
        self.assertEqual(row["status"], "sending")

    def test_recover_stale_ignores_old_enqueue_time_while_sending(self) -> None:
        # A row queued long ago but whose send only just started must not be
        # requeued: the SMTP call is still in flight and a requeue duplicates mail.
        item = outbox.enqueue(
            self.conn, self.email_settings, kind="reply", agent="main", subject="s", body="b"
        )
        self.conn.execute(
            "UPDATE outbox SET status = 'sending', attempts = 1, created_at = ?, sending_at = ? "
            "WHERE id = ?",
            (db.iso_shift(-3600), db.iso(), item.id),
        )
        self.assertEqual(outbox.recover_stale(self.conn)["recovered"], 0)
        row = self.conn.execute("SELECT status FROM outbox WHERE id = ?", (item.id,)).fetchone()
        self.assertEqual(row["status"], "sending")

    def test_deliver_stamps_sending_at(self) -> None:
        item = outbox.enqueue(
            self.conn, self.email_settings, kind="reply", agent="main", subject="s", body="b"
        )
        seen = {}

        def fake_send(config, message):
            row = self.conn.execute(
                "SELECT status, sending_at FROM outbox WHERE id = ?", (item.id,)
            ).fetchone()
            seen["status"] = row["status"]
            seen["sending_at"] = row["sending_at"]

        with mock.patch.object(outbox, "_send", side_effect=fake_send):
            self.assertTrue(outbox.deliver(self.conn, self.email_settings, item))
        self.assertEqual(seen["status"], "sending")
        self.assertIsNotNone(seen["sending_at"])
        row = self.conn.execute(
            "SELECT status, sending_at, sent_at FROM outbox WHERE id = ?", (item.id,)
        ).fetchone()
        self.assertEqual(row["status"], "sent")
        self.assertIsNone(row["sending_at"])
        self.assertIsNotNone(row["sent_at"])

    def _write_cli_home(self) -> None:
        config_dir = self.home / "system" / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "org.json").write_text(
            json.dumps({"agents": {"main": {"role": "Chief of Staff"}}, "projects": {}, "schedules": []}),
            encoding="utf-8",
        )
        (self.home / "copilot.env").write_text(
            "\n".join(
                [
                    "AGENTS_SMTP_HOST=smtp.gmail.com",
                    "AGENTS_SMTP_USER=agents@example.com",
                    "AGENTS_SMTP_PASSWORD=app-password",
                    "AGENTS_EMAIL_FROM=agents@example.com",
                    "AGENTS_EMAIL_TO=human@example.com",
                ]
            )
            + "\n",
            encoding="utf-8",
        )

    def test_cli_send_reply_to_threads_on_parent_mail(self) -> None:
        # Regression: the reply lookup selected email_messages.refs, a column
        # that does not exist, so every --reply-to send raised OperationalError.
        self._write_cli_home()
        parent = self.enqueue(subject="needs input")
        outbox.enqueue(
            self.conn,
            self.email_settings,
            kind="notification",
            agent="main",
            subject="main: needs_input — needs input",
            body="please answer",
            agent_message_id=parent,
            root_id=parent,
        )
        parent_mail = self.conn.execute(
            "SELECT message_id FROM email_messages WHERE agent_message_id = ?", (parent,)
        ).fetchone()["message_id"]

        args = argparse.Namespace(
            home=str(self.home),
            outbox_command="send",
            agent="main",
            to=None,
            subject="Re: needs input",
            body="here is the answer",
            body_file=None,
            reply_to=parent,
            in_reply_to=None,
            json=True,
        )
        buffer = io.StringIO()
        with mock.patch.dict(os.environ, {"AGENTS_HOME": str(self.home)}), \
                mock.patch("sys.stdout", buffer):
            self.assertEqual(cli.cmd_outbox(args), 0)
        payload = json.loads(buffer.getvalue())
        self.assertEqual(payload["kind"], "reply")
        self.assertEqual(payload["agent_message_id"], parent)
        self.assertEqual(payload["root_id"], parent)
        self.assertEqual(payload["in_reply_to"], parent_mail)
        self.assertEqual(payload["references"], [parent_mail])

    def test_cli_send_reply_to_unknown_message_fails_cleanly(self) -> None:
        self._write_cli_home()
        args = argparse.Namespace(
            home=str(self.home),
            outbox_command="send",
            agent="main",
            to=None,
            subject="Re: nothing",
            body="body",
            body_file=None,
            reply_to="msg_missing",
            in_reply_to=None,
            json=True,
        )
        with mock.patch.dict(os.environ, {"AGENTS_HOME": str(self.home)}):
            with self.assertRaises(ConfigError):
                cli.cmd_outbox(args)

    def test_unconfigured_email_queues_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(home=Path(tmp), file_env={}, env={})
            self.assertIsNone(
                outbox.enqueue(self.conn, settings, kind="reply", agent="main", subject="s", body="b")
            )

    def test_reply_to_agent_question_routes_to_lead_and_steers(self) -> None:
        org = Org(
            agents={"main": self.agent, "implementer": AgentConfig(name="implementer")},
            projects={},
            schedules=[],
            defaults={},
            source=self.home / "system" / "config" / "org.json",
        )
        settings = Settings(home=self.home, file_env={
                "AGENTS_SMTP_HOST": "smtp.gmail.com",
                "AGENTS_SMTP_USER": "agents@example.com",
                "AGENTS_SMTP_PASSWORD": "app-password",
                "AGENTS_EMAIL_FROM": "agents@example.com",
                "AGENTS_EMAIL_TO": "human@example.com",
            },
            env={},
        )
        worker_message = self.enqueue(subject="blocked", to="implementer")
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, status, mode, started_at) "
            "VALUES ('run_live', ?, 'implementer', 'running', 'acp', ?)",
            (worker_message, db.iso()),
        )
        item = outbox.enqueue(
            self.conn,
            settings,
            kind="notification",
            agent="implementer",
            subject="implementer: needs_input — blocked",
            body="which option?",
            agent_message_id=worker_message,
            root_id=worker_message,
        )
        reply = EmailMessage()
        reply["From"] = "human@example.com"
        reply["To"] = "agents@example.com"
        reply["Subject"] = "Re: [agents] implementer: needs_input — blocked"
        reply["Message-ID"] = "<answer@example.test>"
        reply["In-Reply-To"] = item.message_id
        reply["Authentication-Results"] = "mx.example.test; dkim=pass spf=pass dmarc=pass"
        reply.set_content("use option B")
        parsed = email_intake.parse_message(reply.as_bytes(), settings=settings, org=org)
        result = email_intake.ingest(self.conn, settings, org, parsed, self.mailbox)

        self.assertEqual(result["status"], "accepted")
        self.assertEqual(result["target"], "main")
        self.assertTrue(result["steered"])
        row = self.conn.execute(
            "SELECT recipient, reply_to FROM messages WHERE id = ?", (result["agent_message_id"],)
        ).fetchone()
        self.assertEqual(row["recipient"], "main")
        self.assertEqual(row["reply_to"], worker_message)
        steer = self.conn.execute("SELECT run_id, actor, text FROM steering").fetchone()
        self.assertEqual(steer["run_id"], "run_live")
        self.assertEqual(steer["actor"], "email")
        self.assertIn("use option B", steer["text"])


@netguard.network_tests
class EmailIntakeTests(OrgTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.email_settings = Settings(
            home=self.home,
            file_env={
                "AGENTS_SMTP_HOST": "smtp.gmail.com",
                "AGENTS_SMTP_USER": "agents@example.com",
                "AGENTS_SMTP_PASSWORD": "app-password",
                "AGENTS_EMAIL_FROM": "agents@example.com",
                "AGENTS_EMAIL_TO": "human@example.com",
                "AGENTS_LOCATION": "office",
                "AGENTS_LOCATION_PEERS": "home=peer@example.com",
            },
            env={},
        )
        self.email_org = Org(
            agents={"main": self.agent, "triage": AgentConfig(name="triage"), "clerk": AgentConfig(name="clerk")},
            projects={},
            schedules=[],
            defaults={},
            source=self.home / "system" / "config" / "org.json",
        )
        self.counter = 0

    def make_email(
        self,
        subject: str,
        body: str,
        *,
        sender: str = "human@example.com",
        message_id: str | None = None,
        headers: dict | None = None,
        attachments: list[tuple[str, bytes, str]] | None = None,
    ) -> bytes:
        self.counter += 1
        message = EmailMessage()
        message["From"] = sender
        message["To"] = "agents@example.com"
        message["Subject"] = subject
        message["Message-ID"] = message_id or f"<m{self.counter}@example.test>"
        message["Date"] = "Mon, 16 Nov 2026 03:00:00 +0000"
        if not headers or "Authentication-Results" not in headers:
            message["Authentication-Results"] = "mx.example.test; dkim=pass spf=pass dmarc=pass"
        for key, value in (headers or {}).items():
            message[key] = value
        message.set_content(body)
        for name, payload, content_type in attachments or []:
            maintype, subtype = content_type.split("/", 1)
            message.add_attachment(payload, maintype=maintype, subtype=subtype, filename=name)
        return message.as_bytes()

    PNG = b"\x89PNG\r\n\x1a\n" + b"pixels" * 4

    def test_inbound_attachment_is_persisted_and_named_in_body(self) -> None:
        raw = self.make_email(
            "retouch this",
            "Make the background blue.",
            attachments=[("../../evil name!.png", self.PNG, "image/png")],
        )
        parsed = email_intake.parse_message(raw, settings=self.email_settings, org=self.email_org)
        result = email_intake.ingest(self.conn, self.email_settings, self.email_org, parsed)
        self.assertEqual(result["status"], "accepted")
        row = self.conn.execute("SELECT * FROM email_attachments").fetchone()
        self.assertEqual(row["status"], "accepted")
        self.assertEqual(row["filename"], "evil name_.png")
        self.assertEqual(row["declared_mime"], "image/png")
        self.assertEqual(row["mime"], "image/png")
        self.assertEqual(row["size"], len(self.PNG))
        stored = Path(row["stored_path"])
        self.assertTrue(stored.is_file())
        self.assertEqual(stored.parent.parent, self.home / "inbox" / "attachments")
        self.assertEqual(stored.parent.name, row["message_id"].strip("<>"))
        self.assertEqual(stored.read_bytes(), self.PNG)
        message = self.conn.execute(
            "SELECT body, refs_json FROM messages WHERE id = ?", (result["agent_message_id"],)
        ).fetchone()
        self.assertIn(str(stored), message["body"])
        self.assertIn("untrusted data", message["body"])
        refs = json.loads(message["refs_json"])
        self.assertEqual(refs["email"]["attachments"][0]["path"], str(stored))

    def test_inbound_attachment_rejects_executable_and_mismatch(self) -> None:
        raw = self.make_email(
            "files",
            "Two files.",
            attachments=[
                ("run.exe", b"MZ" + b"\x00" * 32, "application/octet-stream"),
                ("photo.png", b"this is not a png", "image/png"),
                ("macro.xlsm", b"PK\x03\x04macro", "application/octet-stream"),
            ],
        )
        parsed = email_intake.parse_message(raw, settings=self.email_settings, org=self.email_org)
        result = email_intake.ingest(self.conn, self.email_settings, self.email_org, parsed)
        self.assertEqual(result["status"], "accepted")
        rows = self.conn.execute(
            "SELECT filename, status, reason, stored_path FROM email_attachments ORDER BY filename"
        ).fetchall()
        self.assertEqual({row["filename"] for row in rows}, {"run.exe", "photo.png", "macro.xlsm"})
        for row in rows:
            self.assertEqual(row["status"], "rejected")
            self.assertIsNone(row["stored_path"])
            self.assertTrue(row["reason"])
        body = self.conn.execute(
            "SELECT body FROM messages WHERE id = ?", (result["agent_message_id"],)
        ).fetchone()["body"]
        self.assertIn("photo.png rejected", body)
        self.assertIn("refused file type", body)
        self.assertIn("does not match content", body)
        self.assertEqual(
            list((self.home / "inbox" / "attachments").glob("*/*")), []
        )

    def test_inbound_attachment_over_file_budget_is_rejected(self) -> None:
        oversize = self.PNG + b"\x00" * (attachments_mod.MAX_FILE_BYTES)
        raw = self.make_email(
            "big", "One big file.", attachments=[("big.png", oversize, "image/png")]
        )
        parsed = email_intake.parse_message(raw, settings=self.email_settings, org=self.email_org)
        result = email_intake.ingest(self.conn, self.email_settings, self.email_org, parsed)
        self.assertEqual(result["status"], "accepted")
        row = self.conn.execute("SELECT status, reason FROM email_attachments").fetchone()
        self.assertEqual(row["status"], "rejected")
        self.assertIn("exceeds", row["reason"])

    def test_inbound_attachment_round_trips_through_artifact_delivery(self) -> None:
        raw = self.make_email(
            "retouch this",
            "Please brighten the image and send it back.",
            attachments=[("source.png", self.PNG, "image/png")],
        )
        parsed = email_intake.parse_message(raw, settings=self.email_settings, org=self.email_org)
        email_intake.ingest(self.conn, self.email_settings, self.email_org, parsed)
        row = self.conn.execute("SELECT stored_path FROM email_attachments").fetchone()
        art = artifacts.add(
            self.home,
            source=row["stored_path"],
            artifact_type="image",
            title="Brightened image",
            tool="test-recipe",
        )
        delivered = artifacts.deliver(
            self.conn, self.email_settings, art["id"], agent="main"
        )
        self.assertEqual(delivered["mode"], "attachment")
        sent = []

        class FakeSMTP:
            def __init__(self, *args, **kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def starttls(self):
                pass

            def login(self, user, password):
                pass

            def send_message(self, message):
                sent.append(message)

        with mock.patch.object(outbox.smtplib, "SMTP", return_value=FakeSMTP()):
            result = outbox.drain(self.conn, self.email_settings)
        self.assertEqual(result["sent"], 2)  # ticket ack + artifact delivery
        with_files = [item for item in sent if list(item.iter_attachments())]
        self.assertEqual(len(with_files), 1)
        parts = list(with_files[0].iter_attachments())
        self.assertEqual([part.get_filename() for part in parts], ["source.png"])
        self.assertEqual(parts[0].get_content_type(), "image/png")

    def test_status_does_not_expose_password(self) -> None:
        info = email_intake.describe(self.email_settings)
        self.assertTrue(info["configured"])
        self.assertEqual(info["host"], "imap.gmail.com")
        self.assertIn("human@example.com", info["allowed_senders"])
        self.assertNotIn("app-password", json.dumps(info))

    def test_routing_and_metadata(self) -> None:
        raw = self.make_email(
            "[triage] Plan the release",
            "agent: triage\ntype: question\npriority: high\n\nPlease split this into tasks.",
        )
        parsed = email_intake.parse_message(
            raw, settings=self.email_settings, org=self.email_org
        )

        self.assertEqual(parsed["target"], "triage")
        self.assertEqual(parsed["type"], "question")
        self.assertEqual(parsed["priority"], "high")
        self.assertEqual(parsed["subject"], "Plan the release")

    def test_authentication_failure_is_rejected(self) -> None:
        raw = self.make_email(
            "hello",
            "do work",
            headers={"Authentication-Results": "mx.example.test; dkim=fail spf=fail dmarc=fail"},
        )
        parsed = email_intake.parse_message(
            raw, settings=self.email_settings, org=self.email_org
        )

        result = email_intake.ingest(
            self.conn, self.email_settings, self.email_org, parsed, self.mailbox
        )

        self.assertEqual(result["status"], "rejected")
        self.assertIn("authentication", result["error"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 0)

    def test_ambiguous_info_is_routed_to_clerk(self) -> None:
        raw = self.make_email("[INFO] please figure this out", "something odd happened")
        parsed = email_intake.parse_message(
            raw, settings=self.email_settings, org=self.email_org
        )

        result = email_intake.ingest(
            self.conn, self.email_settings, self.email_org, parsed, self.mailbox
        )

        self.assertEqual(result["status"], "accepted")
        row = self.conn.execute("SELECT recipient, type FROM messages").fetchone()
        self.assertEqual(row["recipient"], "clerk")
        self.assertEqual(row["type"], "question")

    def test_unknown_sender_is_rejected(self) -> None:
        raw = self.make_email("hello", "do work", sender="stranger@example.com")
        parsed = email_intake.parse_message(
            raw, settings=self.email_settings, org=self.email_org
        )

        result = email_intake.ingest(
            self.conn, self.email_settings, self.email_org, parsed, self.mailbox
        )

        self.assertEqual(result["status"], "rejected")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 0)
        row = self.conn.execute("SELECT status FROM email_messages").fetchone()
        self.assertEqual(row["status"], "rejected")

    def test_reply_reuses_thread_and_session(self) -> None:
        first = email_intake.parse_message(
            self.make_email("hello", "first request", message_id="<first@example.test>"),
            settings=self.email_settings,
            org=self.email_org,
        )
        accepted = email_intake.ingest(
            self.conn, self.email_settings, self.email_org, first, self.mailbox
        )
        self.assertEqual(accepted["status"], "accepted")
        agent_message = accepted["agent_message_id"]
        self.conn.execute(
            "UPDATE messages SET session_id = 'session-1' WHERE id = ?", (agent_message,)
        )

        reply = email_intake.parse_message(
            self.make_email(
                "Re: [agents] hello",
                "follow-up",
                message_id="<second@example.test>",
                headers={"In-Reply-To": "<first@example.test>"},
            ),
            settings=self.email_settings,
            org=self.email_org,
        )
        second = email_intake.ingest(
            self.conn, self.email_settings, self.email_org, reply, self.mailbox
        )

        self.assertEqual(second["status"], "accepted")
        row = self.conn.execute(
            "SELECT reply_to, root_id, session_id FROM messages WHERE id = ?",
            (second["agent_message_id"],),
        ).fetchone()
        self.assertEqual(row["reply_to"], agent_message)
        self.assertEqual(row["root_id"], agent_message)
        self.assertEqual(row["session_id"], "session-1")

    def test_info_request_is_answered_without_agent_run(self) -> None:
        raw = self.make_email("[INFO] projects", "projects")
        parsed = email_intake.parse_message(
            raw, settings=self.email_settings, org=self.email_org
        )

        result = email_intake.ingest(
            self.conn, self.email_settings, self.email_org, parsed, self.mailbox
        )

        self.assertEqual(result["status"], "answered")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 0)
        answer = self.conn.execute("SELECT kind, subject FROM outbox").fetchone()
        self.assertEqual(answer["kind"], "info")
        self.assertIn("Projects", answer["subject"] + self.conn.execute("SELECT body FROM outbox").fetchone()["body"])
        row = self.conn.execute(
            "SELECT status FROM email_messages WHERE message_id = ?", (parsed["message_id"],)
        ).fetchone()
        self.assertEqual(row["status"], "answered")

    def test_agents_info_lists_capability_summaries(self) -> None:
        index = self.home / "org" / "CAPABILITIES.md"
        index.parent.mkdir(parents=True, exist_ok=True)
        index.write_text(
            "| Agent | Role | Type | Summary | Full sheet |\n"
            "|---|---|---|---|---|\n"
            "| `main` | Chief of Staff | Lead | Triages the inbox and dispatches work. | [main](agents/main/CAPABILITIES.md) |\n"
            "| `triage` | Work decomposition | Staff/advisory | Splits large work into owned subtasks. | [triage](agents/triage/CAPABILITIES.md) |\n",
            encoding="utf-8",
        )
        raw = self.make_email("[INFO] roster", "agents")
        parsed = email_intake.parse_message(
            raw, settings=self.email_settings, org=self.email_org
        )

        result = email_intake.ingest(
            self.conn, self.email_settings, self.email_org, parsed, self.mailbox
        )

        self.assertEqual(result["status"], "answered")
        body = self.conn.execute("SELECT body FROM outbox").fetchone()["body"]
        self.assertIn("Triages the inbox and dispatches work.", body)
        self.assertIn("Splits large work into owned subtasks.", body)
        self.assertIn("org/CAPABILITIES.md", body)

    def test_capabilities_info_lists_sheets(self) -> None:
        raw = self.make_email("[INFO] capabilities", "capabilities")
        parsed = email_intake.parse_message(
            raw, settings=self.email_settings, org=self.email_org
        )

        result = email_intake.ingest(
            self.conn, self.email_settings, self.email_org, parsed, self.mailbox
        )

        self.assertEqual(result["status"], "answered")
        body = self.conn.execute("SELECT body FROM outbox").fetchone()["body"]
        self.assertIn("agents/main/CAPABILITIES.md", body)
        self.assertIn("agents/clerk/CAPABILITIES.md", body)

    def test_action_queues_ticket_ack(self) -> None:
        raw = self.make_email("[ACTION] investigate the repo", "Please investigate.")
        parsed = email_intake.parse_message(
            raw, settings=self.email_settings, org=self.email_org
        )

        result = email_intake.ingest(
            self.conn, self.email_settings, self.email_org, parsed, self.mailbox
        )

        self.assertEqual(result["status"], "accepted")
        self.assertIsNotNone(result["ack"])
        ack = self.conn.execute("SELECT kind, agent_message_id FROM outbox WHERE id = ?", (result["ack"],)).fetchone()
        self.assertEqual(ack["kind"], "ack")
        self.assertEqual(ack["agent_message_id"], result["agent_message_id"])

    def test_peer_ack_notice_is_not_queued(self) -> None:
        preamble = (
            "agent: main\n"
            "status: report\n"
            "subject: [ACK] msg_1795092890908a8c838 Peer handshake\n"
            "ticket: msg_1795092890908a8c838\n\n"
            "SUMMARY\n"
        )
        for subject, body in (
            (
                "[ACK] msg_1795092890908a8c838 Peer handshake",
                "[ACK] msg_1795092890908a8c838\n\nReceived: Peer handshake\nThe request is queued.",
            ),
            (
                "[ACK] msg_1795092890908a8c838 Peer handshake",
                preamble
                + "[ACK] msg_1795092890908a8c838\n\nReceived: Peer handshake\nThe request is queued.",
            ),
            (
                "Re: msg_1795092890908a8c838 Peer handshake",
                "status: report\n[ACK] msg_1795092890908a8c838\n\nReceived: Peer handshake\nThe request is queued.",
            ),
        ):
            with self.subTest(subject=subject, body=body):
                self.conn.execute("DELETE FROM messages")
                self.conn.execute("DELETE FROM outbox")
                raw = self.make_email(
                    subject,
                    body,
                    sender="peer@example.com",
                )
                parsed = email_intake.parse_message(
                    raw, settings=self.email_settings, org=self.email_org
                )

                result = email_intake.ingest(
                    self.conn, self.email_settings, self.email_org, parsed, self.mailbox
                )

                self.assertEqual(result["status"], "notification")
                self.assertEqual(
                    self.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 0
                )
                self.assertEqual(
                    self.conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0], 0
                )
                row = self.conn.execute(
                    "SELECT status FROM email_messages WHERE message_id = ?",
                    (parsed["message_id"],),
                ).fetchone()
                self.assertEqual(row["status"], "notification")

    def test_peer_ack_does_not_queue_ack(self) -> None:
        peer_settings = Settings(
            home=self.home,
            file_env={
                "AGENTS_SMTP_HOST": "smtp.gmail.com",
                "AGENTS_SMTP_USER": "agents@example.com",
                "AGENTS_SMTP_PASSWORD": "app-password",
                "AGENTS_EMAIL_FROM": "agents@example.com",
                "AGENTS_EMAIL_TO": "human@example.com",
                "AGENTS_LOCATION": "home",
                "AGENTS_LOCATION_PEERS": "office=peer@example.com",
            },
            env={},
        )
        raw = self.make_email(
            "[ACK] msg_x [home] [ACTION] investigate the repo",
            "Kind: action\nTarget: main\n\nThe request is queued.",
            sender="peer@example.com",
        )
        parsed = email_intake.parse_message(raw, settings=peer_settings, org=self.email_org)

        result = email_intake.ingest(
            self.conn, peer_settings, self.email_org, parsed, self.mailbox
        )

        self.assertEqual(result["status"], "accepted")
        self.assertIsNone(result["ack"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0], 0)
        skipped = self.conn.execute(
            "SELECT COUNT(*) FROM audit WHERE action = 'email.ack.skipped'"
        ).fetchone()[0]
        self.assertEqual(skipped, 1)

    def test_re_prefix_protocol_tag_does_not_queue_ack(self) -> None:
        raw = self.make_email(
            "Re: [DONE] msg_x finished",
            "Kind: action\n\npretend this is new work",
        )
        parsed = email_intake.parse_message(
            raw, settings=self.email_settings, org=self.email_org
        )

        result = email_intake.ingest(
            self.conn, self.email_settings, self.email_org, parsed, self.mailbox
        )

        self.assertEqual(result["status"], "accepted")
        self.assertIsNone(result["ack"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0], 0)

    def test_peer_report_is_still_queued(self) -> None:
        raw = self.make_email(
            "[DONE] msg_1795092890908a8c838 Peer handshake",
            "agent: main\nstatus: report\n\nSUMMARY\n[DONE] msg_1795092890908a8c838\n\nHandshake applied.",
            sender="peer@example.com",
        )
        parsed = email_intake.parse_message(
            raw, settings=self.email_settings, org=self.email_org
        )

        result = email_intake.ingest(
            self.conn, self.email_settings, self.email_org, parsed, self.mailbox
        )

        self.assertEqual(result["status"], "accepted")
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 1
        )
        row = self.conn.execute("SELECT type, state FROM messages").fetchone()
        self.assertEqual(row["type"], "task")
        self.assertEqual(row["state"], "queued")

    def test_fyi_does_not_queue_ack(self) -> None:
        raw = self.make_email("[FYI] status note", "no action needed")
        parsed = email_intake.parse_message(
            raw, settings=self.email_settings, org=self.email_org
        )

        result = email_intake.ingest(
            self.conn, self.email_settings, self.email_org, parsed, self.mailbox
        )

        self.assertEqual(result["status"], "accepted")
        self.assertIsNone(result["ack"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 1)

    def test_project_intake_creates_investigation_task(self) -> None:
        candidate = self.home / "candidate"
        candidate.mkdir()
        raw = self.make_email("[PROJECT] investigate " + str(candidate), "please assess")
        parsed = email_intake.parse_message(
            raw, settings=self.email_settings, org=self.email_org
        )

        result = email_intake.ingest(
            self.conn, self.email_settings, self.email_org, parsed, self.mailbox
        )

        self.assertEqual(result["status"], "accepted")
        row = self.conn.execute("SELECT recipient, body, refs_json FROM messages").fetchone()
        self.assertEqual(row["recipient"], "main")
        self.assertIn(str(candidate.resolve()), row["body"])
        self.assertIn("Do not register", row["body"])
        self.assertIn("project_intake", row["refs_json"])

    def test_project_intake_rejects_missing_path(self) -> None:
        raw = self.make_email("[PROJECT] investigate /definitely/not/here", "assess")
        parsed = email_intake.parse_message(
            raw, settings=self.email_settings, org=self.email_org
        )

        result = email_intake.ingest(
            self.conn, self.email_settings, self.email_org, parsed, self.mailbox
        )

        self.assertEqual(result["status"], "blocked")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 0)
        reply = self.conn.execute("SELECT kind, body FROM outbox").fetchone()
        self.assertEqual(reply["kind"], "blocked")
        self.assertIn("not found", reply["body"])

    def test_retry_control_requeues_a_failed_ticket(self) -> None:
        message_id = self.enqueue(subject="failed ticket")
        inbox.set_state(self.conn, message_id, "failed", error="boom", mailbox=self.mailbox)
        raw = self.make_email(f"[RETRY] {message_id}", "please retry")
        parsed = email_intake.parse_message(
            raw, settings=self.email_settings, org=self.email_org
        )

        result = email_intake.ingest(
            self.conn, self.email_settings, self.email_org, parsed, self.mailbox
        )

        self.assertEqual(result["status"], "answered")
        row = self.conn.execute("SELECT state FROM messages WHERE id = ?", (message_id,)).fetchone()
        self.assertEqual(row["state"], "queued")
        reply = self.conn.execute("SELECT kind FROM outbox").fetchone()
        self.assertEqual(reply["kind"], "answered")

    def test_steer_without_running_session_is_explained(self) -> None:
        message_id = self.enqueue(subject="queued ticket")
        raw = self.make_email(f"[STEER] {message_id}", "focus on tests")
        parsed = email_intake.parse_message(
            raw, settings=self.email_settings, org=self.email_org
        )

        result = email_intake.ingest(
            self.conn, self.email_settings, self.email_org, parsed, self.mailbox
        )

        self.assertEqual(result["status"], "answered")
        self.assertIn("not running", result["control"])

    def test_outbound_notification_records_thread_for_replies(self) -> None:
        message_id = self.enqueue(subject="needs input")

        class FakeSMTP:
            def __init__(self, *args, **kwargs):
                self.sent = None

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def starttls(self):
                pass

            def login(self, user, password):
                pass

            def send_message(self, message):
                self.sent = message

        fake = FakeSMTP()
        with mock.patch.object(notifier.smtplib, "SMTP", return_value=fake):
            sent = notifier.notify(
                self.email_settings,
                "needs_input",
                "a question",
                "please answer",
                conn=self.conn,
                message_id=message_id,
                root_id=message_id,
                run_id="run_test",
            )

        self.assertTrue(sent)
        outbound_id = fake.sent["Message-ID"]
        row = self.conn.execute(
            "SELECT agent_message_id, status FROM email_messages WHERE message_id = ?",
            (outbound_id,),
        ).fetchone()
        self.assertEqual(row["agent_message_id"], message_id)
        self.assertEqual(row["status"], "sent")

        reply = email_intake.parse_message(
            self.make_email(
                "Re: [agents] a question",
                "the answer",
                message_id="<reply@example.test>",
                headers={"In-Reply-To": outbound_id},
            ),
            settings=self.email_settings,
            org=self.email_org,
        )
        accepted = email_intake.ingest(
            self.conn, self.email_settings, self.email_org, reply, self.mailbox
        )
        reply_row = self.conn.execute(
            "SELECT reply_to FROM messages WHERE id = ?", (accepted["agent_message_id"],)
        ).fetchone()
        self.assertEqual(reply_row["reply_to"], message_id)

    def test_in_reply_to_wins_over_oldest_reference(self) -> None:
        first = email_intake.parse_message(
            self.make_email("hello", "first request", message_id="<first@example.test>"),
            settings=self.email_settings,
            org=self.email_org,
        )
        accepted = email_intake.ingest(
            self.conn, self.email_settings, self.email_org, first, self.mailbox
        )
        agent_message = accepted["agent_message_id"]

        reply = email_intake.parse_message(
            self.make_email(
                "Re: [agents] hello",
                "follow-up",
                message_id="<second@example.test>",
                headers={
                    "In-Reply-To": "<first@example.test>",
                    "References": "<first@example.test> <unknown@example.test>",
                },
            ),
            settings=self.email_settings,
            org=self.email_org,
        )
        second = email_intake.ingest(
            self.conn, self.email_settings, self.email_org, reply, self.mailbox
        )
        row = self.conn.execute(
            "SELECT reply_to FROM messages WHERE id = ?", (second["agent_message_id"],)
        ).fetchone()
        self.assertEqual(row["reply_to"], agent_message)

    def test_poll_enqueues_and_files_without_losing_source_mailbox(self) -> None:
        raw = self.make_email("hello", "polled work", message_id="<poll@example.test>")

        class FakeImap:
            def __init__(self, raw: bytes):
                self.raw = raw
                self.selected = ""
                self.moves = []
                self.created = []

            def select(self, name, readonly=False):
                self.selected = name
                return "OK", [b"1"]

            def uid(self, command, *args):
                if command == "SEARCH":
                    return "OK", [b"1"]
                if command == "FETCH":
                    return "OK", [(b"meta", self.raw), b")"]
                if command == "MOVE":
                    self.moves.append((self.selected, args[0], args[1]))
                    return "OK", []
                if command == "STORE":
                    return "OK", []
                raise AssertionError(f"unexpected IMAP command {command}")

            def create(self, name):
                self.created.append(name)
                return "OK", []

            def logout(self):
                pass

        fake = FakeImap(raw)
        with mock.patch.object(email_intake, "_connect", return_value=fake):
            result = email_intake.poll(
                self.conn,
                self.email_settings,
                self.email_org,
                self.mailbox,
                limit=5,
            )

        self.assertEqual(result["scanned"], 1)
        self.assertEqual(result["accepted"], 1)
        self.assertEqual(result["failed"], 0)
        self.assertEqual(fake.moves[0][0], '"INBOX"')
        self.assertEqual(fake.moves[0][2], '"Agents/Processed"')
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 1)

    def test_poll_files_peer_ack_as_notification(self) -> None:
        raw = self.make_email(
            "[ACK] msg_1795092890908a8c838 Peer handshake",
            "status: report\n[ACK] msg_1795092890908a8c838\n\nReceived: Peer handshake\nThe request is queued.",
            sender="peer@example.com",
            message_id="<ack@example.test>",
        )
        moves = []

        class FakeImap:
            def select(self, name, readonly=False):
                return "OK", [b"1"]

            def uid(self, command, *args):
                if command == "SEARCH":
                    return "OK", [b"1"]
                if command == "FETCH":
                    return "OK", [(b"meta", raw), b")"]
                if command == "MOVE":
                    moves.append(args[1])
                    return "OK", []
                if command == "STORE":
                    return "OK", []
                raise AssertionError(f"unexpected IMAP command {command}")

            def create(self, name):
                return "OK", []

            def logout(self):
                pass

        with mock.patch.object(email_intake, "_connect", return_value=FakeImap()):
            result = email_intake.poll(
                self.conn, self.email_settings, self.email_org, self.mailbox, limit=5
            )

        self.assertEqual(result["notification"], 1)
        self.assertEqual(result["accepted"], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 0)
        self.assertEqual(moves, ['"Agents/Processed"'])

    def test_html_only_body_becomes_text(self) -> None:
        message = EmailMessage()
        message["From"] = "human@example.com"
        message["To"] = "agents@example.com"
        message["Subject"] = "html"
        message["Message-ID"] = "<html@example.test>"
        message["Authentication-Results"] = "mx.example.test; dkim=pass spf=pass dmarc=pass"
        message.set_content("<p>Hello <b>agents</b></p>", subtype="html")

        parsed = email_intake.parse_message(
            message.as_bytes(), settings=self.email_settings, org=self.email_org
        )

        self.assertIn("Hello", parsed["body"])
        self.assertIn("agents", parsed["body"])
        self.assertNotIn("<p>", parsed["body"])


    def test_prior_thread_dedupes_repeated_references(self) -> None:
        first = email_intake.parse_message(
            self.make_email("hello", "first request", message_id="<first@example.test>"),
            settings=self.email_settings,
            org=self.email_org,
        )
        accepted = email_intake.ingest(
            self.conn, self.email_settings, self.email_org, first, self.mailbox
        )
        agent_message = accepted["agent_message_id"]

        # In-Reply-To repeats the newest reference; the dedupe must not skip the
        # match and fall through to an older, unrelated thread.
        parsed = email_intake.parse_message(
            self.make_email(
                "Re: [agents] hello",
                "follow-up",
                message_id="<second@example.test>",
                headers={
                    "In-Reply-To": "<first@example.test>",
                    "References": "<first@example.test> <first@example.test>",
                },
            ),
            settings=self.email_settings,
            org=self.email_org,
        )
        prior = email_intake._prior_thread(self.conn, parsed)
        self.assertIsNotNone(prior)
        self.assertEqual(prior["agent_message_id"], agent_message)

        unknown = dict(parsed, in_reply_to="<nope@example.test>", references=["<nope@example.test>"])
        self.assertIsNone(email_intake._prior_thread(self.conn, unknown))


    def test_ack_for_long_chain_subject_has_exactly_one_id(self) -> None:
        chain = " ".join(f"msg_{index:03d}" for index in range(20))
        raw = self.make_email(f"[ACTION] {chain} Peer handshake", "Please investigate.")
        parsed = email_intake.parse_message(
            raw, settings=self.email_settings, org=self.email_org
        )
        result = email_intake.ingest(
            self.conn, self.email_settings, self.email_org, parsed, self.mailbox
        )
        self.assertIsNotNone(result["ack"])
        subject = self.conn.execute(
            "SELECT subject FROM outbox WHERE id = ?", (result["ack"],)
        ).fetchone()["subject"]
        self.assertEqual(
            subject, f"[ACK] {result['agent_message_id']} Peer handshake"
        )
        self.assertEqual(subject.count("msg_"), 1)


class SubjectHygieneTests(OrgTestCase):
    def test_reply_subject_keeps_one_tag_and_one_ticket_id(self) -> None:
        self.assertEqual(
            email_intake.reply_subject(
                "ACK", "msg_new", "[ACK] msg_a msg_b [home] [ACTION] Peer handshake (resend)"
            ),
            "[ACK] msg_new Peer handshake (resend)",
        )
        self.assertEqual(
            email_intake.reply_subject(
                "DONE", "msg_new", "Re: [DONE] msg_a msg_b msg_c Peer handshake"
            ),
            "[DONE] msg_new Peer handshake",
        )

    def test_repeated_ack_done_round_trips_do_not_grow(self) -> None:
        title = "Peer handshake (resend)"
        subject = title
        for hop in range(1, 11):
            subject = email_intake.reply_subject("ACK", f"msg_hop{hop}", subject)
            subject = email_intake.reply_subject("DONE", f"msg_done{hop}", subject)
        self.assertEqual(subject, "[DONE] msg_done10 Peer handshake (resend)")
        self.assertEqual(subject.count("msg_"), 1)

    def test_long_title_is_capped_with_ellipsis(self) -> None:
        title = "x" * 300
        out = email_intake.reply_subject("ACK", "msg_new", title)
        body = out.removeprefix("[ACK] msg_new ")
        self.assertEqual(len(body), 80)
        self.assertTrue(body.endswith("..."))

    def test_digest_subject_counts_tickets_instead_of_listing_ids(self) -> None:
        ids = " ".join(f"msg_{index:03d}" for index in range(30))
        out = email_intake.digest_subject("DONE", 30, f"[DONE] {ids} daily standup")
        self.assertEqual(out, "[DONE] 30 tickets daily standup")
        self.assertNotIn("msg_", out)

class RunLimitTests(OrgTestCase):
    def test_event_cap_terminates_a_runaway_job(self) -> None:
        settings = Settings(home=self.home, file_env={"AGENTS_MAX_EVENTS": "3"})
        message_id = self.enqueue(subject="limit test")
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, status, started_at) "
            "VALUES ('run_limit', ?, 'main', 'running', ?)",
            (message_id, db.iso()),
        )
        run_dir = self.home / "runtime" / "out" / "run_limit"
        run_dir.mkdir(parents=True)
        script = (
            "import json,sys,time\n"
            "for i in range(50):\n"
            "    print(json.dumps({'type':'assistant.message','data':{'content':'x'}}), flush=True)\n"
            "time.sleep(60)\n"
        )

        result = runner._execute_job(
            conn=self.conn,
            settings=settings,
            argv=[sys.executable, "-c", script],
            prompt="",
            cwd=self.home,
            env={},
            log_path=run_dir / "run.log",
            transcript_path=run_dir / "transcript.jsonl",
            usage_path=run_dir / "usage.json",
            run_id="run_limit",
            message={"id": message_id},
            timeout=10,
            on_start=None,
            result_path=run_dir / "result.json",
            kill_grace=0.5,
        )

        self.assertIn("event cap exceeded", result.error or "")
        self.assertLessEqual(result.exit_code or 0, 0)

    def test_terminate_process_targets_group_after_leader_is_gone(self) -> None:
        def fake_getpgid(pid):
            if pid == 123:
                raise ProcessLookupError
            return 999

        with mock.patch.object(runner.os, "getpgid", side_effect=fake_getpgid), mock.patch.object(
            runner.os, "killpg"
        ) as killpg, mock.patch.object(runner.os, "kill") as kill:
            runner.terminate_process(123)
        killpg.assert_called_once_with(123, runner.signal.SIGTERM)
        kill.assert_not_called()

    def test_execute_job_kills_child_when_post_loop_db_write_fails(self) -> None:
        message_id = self.enqueue(subject="crash cleanup")
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, status, started_at) "
            "VALUES ('run_cleanup', ?, 'main', 'running', ?)",
            (message_id, db.iso()),
        )
        run_dir = self.home / "runtime" / "out" / "run_cleanup"
        run_dir.mkdir(parents=True)
        marker = self.home / "child.marker"
        pgid_file = self.home / "child.pgid"
        child_code = (
            "import os, signal, sys, time\n"
            "def stop(signum, frame):\n"
            f"    open({str(marker)!r}, 'a').write(' terminated')\n"
            "    sys.exit(0)\n"
            "signal.signal(signal.SIGTERM, stop)\n"
            f"open({str(marker)!r}, 'w').write('started')\n"
            f"open({str(pgid_file)!r}, 'w').write(str(os.getpgrp()))\n"
            "time.sleep(60)\n"
        )
        script = (
            "import json, os, subprocess, sys, time\n"
            "subprocess.Popen([sys.executable, '-c', " + repr(child_code) + "],"
            " stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,"
            " stderr=subprocess.DEVNULL)\n"
            f"while not os.path.exists({str(pgid_file)!r}): time.sleep(0.01)\n"
            "print(json.dumps({'type': 'assistant.message', 'data': {'content': 'ok'}}), flush=True)\n"
        )
        try:
            with mock.patch.object(
                runner, "_flush_events", side_effect=RuntimeError("database is locked")
            ):
                with self.assertRaisesRegex(RuntimeError, "database is locked"):
                    runner._execute_job(
                        conn=self.conn,
                        settings=self.settings,
                        argv=[sys.executable, "-c", script],
                        prompt="",
                        cwd=self.home,
                        env=dict(os.environ),
                        log_path=run_dir / "run.log",
                        transcript_path=run_dir / "transcript.jsonl",
                        usage_path=run_dir / "usage.json",
                        run_id="run_cleanup",
                        message={"id": message_id},
                        timeout=10,
                        on_start=None,
                        result_path=run_dir / "result.json",
                        kill_grace=0.5,
                    )
            deadline = time.monotonic() + 3
            text = ""
            while time.monotonic() < deadline:
                if marker.exists():
                    text = marker.read_text(encoding="utf-8")
                    if "terminated" in text:
                        break
                time.sleep(0.05)
            self.assertIn("terminated", text)
        finally:
            if pgid_file.exists():
                try:
                    os.killpg(int(pgid_file.read_text()), 9)
                except (OSError, ValueError):
                    pass

    def test_terminate_process_prefers_its_own_group(self) -> None:
        with mock.patch.object(runner.os, "getpgid", side_effect=lambda pid: 100 if pid == 123 else 200), mock.patch.object(
            runner.os, "killpg"
        ) as killpg, mock.patch.object(runner.os, "kill") as kill:
            runner.terminate_process(123)
        killpg.assert_called_once_with(100, runner.signal.SIGTERM)
        kill.assert_not_called()

    def test_terminate_process_falls_back_when_group_is_shared(self) -> None:
        with mock.patch.object(runner.os, "getpgid", return_value=200), mock.patch.object(
            runner.os, "killpg"
        ) as killpg, mock.patch.object(runner.os, "kill") as kill:
            runner.terminate_process(123)
        killpg.assert_not_called()
        kill.assert_called_once_with(123, runner.signal.SIGTERM)

    def test_repeated_tool_call_terminates_a_runaway_job(self) -> None:
        settings = Settings(home=self.home, file_env={"AGENTS_MAX_REPEAT_CALLS": "4"})
        message_id = self.enqueue(subject="loop test")
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, status, started_at) "
            "VALUES ('run_loop', ?, 'main', 'running', ?)",
            (message_id, db.iso()),
        )
        run_dir = self.home / "runtime" / "out" / "run_loop"
        run_dir.mkdir(parents=True)
        event = {
            "type": "tool.execution_start",
            "data": {"toolCallId": "x", "toolName": "bash", "arguments": {"command": "echo hi"}},
        }
        script = (
            "import json\n"
            f"event = {event!r}\n"
            "for _ in range(50):\n"
            "    print(json.dumps(event), flush=True)\n"
            "import time; time.sleep(60)\n"
        )

        result = runner._execute_job(
            conn=self.conn,
            settings=settings,
            argv=[sys.executable, "-c", script],
            prompt="",
            cwd=self.home,
            env={},
            log_path=run_dir / "run.log",
            transcript_path=run_dir / "transcript.jsonl",
            usage_path=run_dir / "usage.json",
            run_id="run_loop",
            message={"id": message_id},
            timeout=10,
            on_start=None,
            result_path=run_dir / "result.json",
            kill_grace=0.5,
        )

        self.assertIn("loop guard handoff", result.error or "")
        self.assertIn("repeated tool call loop: bash x5", result.error or "")
        self.assertNotIn(result.exit_code, (0, None))
        self.assertEqual((result.loop_guard or {}).get("repeat_count"), 5)
        self.assertIn("#sha256:", (result.loop_guard or {}).get("signature", ""))

    def test_loop_guard_warns_once_then_handoffs(self) -> None:
        """SI-072: five identical calls yield one notice, then a handoff."""
        guard = runner.LoopGuard(3)
        event = {
            "type": "tool.execution_start",
            "data": {"toolName": "bash", "arguments": {"command": "git status"}},
        }
        hits = [guard.observe_hit(event) for _ in range(5)]
        self.assertIsNone(hits[0])
        self.assertIsNone(hits[1])
        self.assertIsNotNone(hits[2])
        self.assertEqual(hits[2].action, "warn")
        self.assertIsNotNone(hits[3])
        self.assertEqual(hits[3].action, "handoff")
        self.assertEqual(hits[3].repeat_count, 4)
        self.assertEqual(hits[3].tool, "bash")
        self.assertIn("#sha256:", hits[3].signature)
        # One corrective notice only, even if the caller observes further calls.
        self.assertFalse(
            any(hit is not None and hit.action == "warn" for hit in hits[3:])
        )

    def test_loop_guard_catches_near_identical_calls(self) -> None:
        guard = runner.LoopGuard(3)

        def call(command: str) -> dict:
            return {
                "type": "tool.execution_start",
                "data": {"toolName": "bash", "arguments": {"command": command}},
            }

        self.assertIsNone(guard.observe(call("x" * 200 + "0")))
        self.assertIsNone(guard.observe(call("x" * 200 + "1")))
        self.assertIsNone(guard.observe(call("x" * 200 + "2")))
        self.assertIsNone(guard.observe(call("x" * 200 + "3")))
        self.assertIsNone(guard.observe(call("x" * 200 + "4")))
        error = guard.observe(call("x" * 200 + "5"))
        self.assertIn("repeated similar tool call loop", error or "")

    def test_loop_guard_allows_progressive_edits_to_one_path(self) -> None:
        guard = runner.LoopGuard(3)
        for index in range(8):
            error = guard.observe(
                {
                    "type": "tool.execution_start",
                    "data": {
                        "toolName": "edit",
                        "arguments": {
                            "path": "system/agentsctl/update.py",
                            "old_str": f"old {index} " + "a" * 140,
                            "new_str": f"new {index} " + str(index) * 140,
                        },
                    },
                }
            )
            self.assertIsNone(error)

    def test_loop_guard_allows_distinct_edits_to_one_path(self) -> None:
        """Eight surgical edits to one hot file are progress, not a loop."""
        guard = runner.LoopGuard(3)

        def call(index: int) -> dict:
            return {
                "type": "tool.execution_start",
                "data": {
                    "toolName": "edit",
                    "arguments": {
                        "path": "system/agentsctl/runner.py",
                        "old_str": f"if self.counts[{index}] == 0:",
                        "new_str": f"if self.counts[{index}] == 1:",
                    },
                },
            }

        for index in range(8):
            self.assertIsNone(guard.observe(call(index)), f"edit {index} killed")

    def test_loop_guard_kills_identical_edits_to_one_path(self) -> None:
        guard = runner.LoopGuard(3)
        event = {
            "type": "tool.execution_start",
            "data": {
                "toolName": "edit",
                "arguments": {"path": "system/agentsctl/runner.py", "old_str": "a", "new_str": "b"},
            },
        }
        error = None
        for _ in range(6):
            error = guard.observe(event)
            if error:
                break
        self.assertIn("repeated tool call loop: edit", error or "")

    def test_loop_guard_keys_apply_patch_on_target_file(self) -> None:
        guard = runner.LoopGuard(3)
        for index in range(8):
            error = guard.observe(
                {
                    "type": "tool.execution_start",
                    "data": {
                        "toolName": "apply_patch",
                        "arguments": {
                            "input": (
                                "*** Begin Patch\n*** Update File: system/agentsctl/runner.py\n"
                                f"@@ -{index},1 +{index},1 @@\n-old {index}\n+new {index}\n*** End Patch"
                            )
                        },
                    },
                }
            )
            self.assertIsNone(error, f"patch {index} killed")

    def test_loop_guard_still_kills_repeated_grep(self) -> None:
        """bash/grep similarity behaviour is unchanged by the edit-cluster fix."""
        guard = runner.LoopGuard(3)
        for pattern in ("loop", "loops", "looped", "looping", "loop_"):
            self.assertIsNone(
                guard.observe(
                    {
                        "type": "tool.execution_start",
                        "data": {
                            "toolName": "grep",
                            "arguments": {"path": "system/agentsctl/runner.py", "pattern": pattern},
                        },
                    }
                )
            )
        error = guard.observe(
            {
                "type": "tool.execution_start",
                "data": {
                    "toolName": "grep",
                    "arguments": {"path": "system/agentsctl/runner.py", "pattern": "looped_"},
                },
            }
        )
        self.assertIn("repeated similar tool call loop: grep", error or "")

    def test_loop_guard_allows_distinct_heredocs_sharing_preamble(self) -> None:
        guard = runner.LoopGuard(3)
        preamble = (
            "cd /home/user/projects/agents/agents/ops/worktrees/auto-update-web-restart "
            "&& export AGENTS_HOME=/home/user/projects/agents "
            "&& python3 - <<'PY'"
        )
        self.assertGreater(len(preamble), 120)
        bodies = [
            "path = 'system/agentsctl/update.py'\nprint(path)\n",
            "import json\nprint(json.dumps({'a': 1}))\n",
            "for i in range(3):\n    print('index', i)\n",
            "print(sorted({'b', 'a'}))\n",
            "raise SystemExit(0)\n",
            "print('done', __name__)\n",
        ]
        for body in bodies:
            error = guard.observe(
                {
                    "type": "tool.execution_start",
                    "data": {"toolName": "bash", "arguments": {"command": preamble + "\n" + body}},
                }
            )
            self.assertIsNone(error)

    def test_loop_guard_allows_distinct_view_slices_of_one_path(self) -> None:
        """Disjoint view_range slices of one file are progress, not a loop."""
        guard = runner.LoopGuard(3)
        path = "system/agentsctl/runner.py"
        for index in range(9):
            first = index * 20 + 1
            hit = guard.observe_hit(
                {
                    "type": "tool.execution_start",
                    "data": {
                        "toolName": "view",
                        "arguments": {
                            "path": path,
                            "view_range": [first, first + 19],
                        },
                    },
                }
            )
            self.assertIsNone(hit, f"view slice {index} was flagged")

    def test_loop_guard_keeps_identical_view_calls(self) -> None:
        guard = runner.LoopGuard(3)
        event = {
            "type": "tool.execution_start",
            "data": {
                "toolName": "view",
                "arguments": {
                    "path": "system/agentsctl/runner.py",
                    "view_range": [1, 20],
                },
            },
        }
        hits = [guard.observe_hit(event) for _ in range(5)]
        self.assertIsNone(hits[0])
        self.assertIsNone(hits[1])
        self.assertIsNotNone(hits[2])
        self.assertEqual(hits[2].action, "warn")
        self.assertIn("repeated tool call loop: view x3", hits[2].message)
        self.assertIsNotNone(hits[3])
        self.assertEqual(hits[3].action, "handoff")

    def test_loop_notice_says_similar_arguments_for_similar_hits(self) -> None:
        similar = runner.LoopHit(
            "warn", "msg", "view", "view#sha256:x", 6, "similar"
        )
        self.assertIn("similar arguments", runner._loop_notice(similar))
        repeat = runner.LoopHit(
            "warn", "msg", "bash", "bash#sha256:x", 3, "repeat"
        )
        self.assertIn("the same arguments", runner._loop_notice(repeat))

    def test_loop_guard_catches_near_identical_long_payload(self) -> None:
        guard = runner.LoopGuard(3)
        body = "payload = " + "".join(f"'{c}'" for c in "abcdefghij" * 12) + "\nprint(payload)\n"
        command = "cd /tmp && python3 - <<'PY'\n" + body
        for index in range(5):
            self.assertIsNone(
                guard.observe(
                    {
                        "type": "tool.execution_start",
                        "data": {"toolName": "bash", "arguments": {"command": f"{command}# {index}"}},
                    }
                )
            )
        error = guard.observe(
            {
                "type": "tool.execution_start",
                "data": {"toolName": "bash", "arguments": {"command": f"{command}# 5"}},
            }
        )
        self.assertIn("repeated similar tool call loop", error or "")

    def test_loop_guard_catches_exact_duplicates(self) -> None:
        guard = runner.LoopGuard(3)
        event = {
            "type": "tool.execution_start",
            "data": {"toolName": "bash", "arguments": {"command": "echo hi"}},
        }
        self.assertIsNone(guard.observe(event))
        self.assertIsNone(guard.observe(event))
        error = guard.observe(event)
        self.assertIn("repeated tool call loop: bash x3", error or "")

    def test_loop_guard_signature_bounds_distinct_calls(self) -> None:
        guard = runner.LoopGuard(3, max_signatures=8)
        for index in range(20):
            guard.observe(
                {
                    "type": "tool.execution_start",
                    "data": {"toolName": "bash", "arguments": {"command": f"echo {index} {'z' * 300}"}},
                }
            )
        self.assertLessEqual(len(guard.clusters["bash"]), 8)

    def test_numeric_delegated_priority_normalizes(self) -> None:
        result = runner.AgentResult.from_dict(
            {
                "summary": "delegate",
                "next_actions": [
                    {"to": "pm", "subject": "two", "body": "b", "priority": "2"},
                    {"to": "pm", "subject": "one", "body": "b", "priority": 1},
                    {"to": "pm", "subject": "odd", "body": "b", "priority": "weird"},
                    {"to": "pm", "subject": "named", "body": "b", "priority": "urgent"},
                ],
            }
        )
        self.assertEqual(
            [action["priority"] for action in result.next_actions],
            ["high", "normal", "normal", "urgent"],
        )

    def test_prompt_renders_priority_name(self) -> None:
        from agentsctl import prompts

        self.assertEqual(prompts._priority_label(2), "high")
        self.assertEqual(prompts._priority_label("1"), "normal")
        self.assertEqual(prompts._priority_label("urgent"), "urgent")
        source = Path(prompts.__file__).read_text()
        self.assertIn("- priority: {_priority_label(message['priority'])}", source)

    def test_removed_agent_delegation_stays_queued(self) -> None:
        message_id = self.enqueue(subject="delegation to removed agent")
        self.conn.execute(
            "INSERT OR REPLACE INTO agents(name, role, updated_at) VALUES ('ghost', 'Former role', ?)",
            (db.iso(),),
        )
        result = runner.AgentResult.from_dict(
            {"summary": "done", "next_actions": [{"to": "ghost", "subject": "kept", "body": "b"}]}
        )
        failures: list[dict] = []

        class _Agent:
            name = "main"

        created = runner._enqueue_actions(
            self.conn,
            mock.Mock(agents={"main": 1}, projects={}, source=""),
            _Agent(),
            {"id": message_id, "project": None, "root_id": message_id},
            result,
            None,
            run_id="run_removed",
            failures=failures,
        )
        self.assertEqual(len(created), 1)
        self.assertEqual(failures, [])
        row = self.conn.execute(
            "SELECT recipient, state FROM messages WHERE id = ?", (created[0],)
        ).fetchone()
        self.assertEqual(row["recipient"], "ghost")
        self.assertEqual(row["state"], "queued")
        self.assertIsNone(
            self.conn.execute(
                "SELECT 1 FROM audit WHERE action = 'action.unknown_agent'"
            ).fetchone()
        )
        self.assertIsNotNone(
            self.conn.execute(
                "SELECT 1 FROM audit WHERE action = 'action.kept_for_removed_agent'"
            ).fetchone()
        )

    def test_failed_delegations_surface_in_summary(self) -> None:
        message_id = self.enqueue(subject="delegation failure test")
        result = runner.AgentResult.from_dict(
            {
                "summary": "done",
                "next_actions": [{"to": "nobody", "subject": "lost", "body": "b"}],
            }
        )
        failures: list[dict] = []

        class _Agent:
            name = "main"

        created = runner._enqueue_actions(
            self.conn,
            mock.Mock(agents={"main": 1}, projects={}, source=""),
            _Agent(),
            {"id": message_id, "project": None, "root_id": message_id},
            result,
            None,
            run_id="run_test",
            failures=failures,
        )
        self.assertEqual(created, [])
        self.assertEqual(failures[0]["error"], "unknown agent")
        summary = runner._note_delegation_failures(result.summary, failures)
        self.assertIn("FAILED DELEGATIONS", summary)
        self.assertIn("nobody: lost", summary)

    def test_loop_guard_caps_total_tool_calls(self) -> None:
        guard = runner.LoopGuard(0, max_calls=5)
        error = None
        for index in range(5):
            error = guard.observe(
                {
                    "type": "tool.execution_start",
                    "data": {"toolName": "bash", "arguments": {"command": f"echo {index}"}},
                }
            )
        self.assertIn("tool call cap reached (5)", error or "")

    def test_loop_guard_no_progress_resets_on_message(self) -> None:
        guard = runner.LoopGuard(0, max_no_progress=3)
        for _ in range(3):
            guard.observe(self._read_call("echo 0"))
        self.assertEqual(guard.no_progress, 2)
        # Substantive text starts a new phase, so the signature is new again.
        guard.observe(
            {"type": "assistant.message", "data": {"content": "I found the cause and will fix it."}}
        )
        self.assertEqual(guard.no_progress, 0)
        for _ in range(3):
            self.assertIsNone(guard.observe_hit(self._read_call("echo 0")))
        error = guard.observe_hit(self._read_call("echo 0"))
        self.assertIn("without progress", (error.message if error else ""))

    @staticmethod
    def _read_call(command: str) -> dict:
        return {
            "type": "tool.execution_start",
            "data": {"toolName": "bash", "arguments": {"command": command}},
        }

    def test_loop_guard_no_progress_allows_120_distinct_calls(self) -> None:
        """A long investigation is progress even with no assistant text.

        Regression: the cap used to reset only on >=20-char assistant text, so a
        model that emits empty intermediate messages (deepseek-flash) was killed at
        a flat 120 calls while every call was distinct.
        """
        guard = runner.LoopGuard(0, max_no_progress=120)
        hits = [
            guard.observe_hit(self._read_call(f"cat system/file_{index}.py"))
            for index in range(120)
        ]
        self.assertEqual([hit for hit in hits if hit is not None], [])
        self.assertEqual(guard.no_progress, 0)
        self.assertEqual(guard.tool_calls, 120)

    def test_loop_guard_no_progress_catches_command_cycle(self) -> None:
        """Cycling three already-used commands is a plateau, not progress.

        The first use of each signature is progress; once all three are in the
        window every call repeats one, so 120 cycling calls trip the cap.
        """
        guard = runner.LoopGuard(0, max_no_progress=120)
        for name in ("alpha", "beta", "gamma"):
            self.assertIsNone(guard.observe_hit(self._read_call(f"grep {name} run.log")))
        fired_at = None
        hit = None
        for index in range(120):
            name = ("alpha", "beta", "gamma")[index % 3]
            hit = guard.observe_hit(self._read_call(f"grep {name} run.log"))
            if hit is not None:
                fired_at = index
                break
        self.assertEqual(fired_at, 119)
        self.assertIsNotNone(hit)
        self.assertEqual(hit.action, "handoff")
        self.assertIn("tool call loop without progress", hit.message)
        self.assertEqual(hit.repeat_count, 120)

    def test_loop_guard_no_progress_counts_repeated_reads(self) -> None:
        """The first use of a signature is progress; the next repeats accumulate."""
        guard = runner.LoopGuard(0, max_no_progress=3)
        self.assertIsNone(guard.observe_hit(self._read_call("git status")))
        self.assertIsNone(guard.observe_hit(self._read_call("git status")))
        self.assertIsNone(guard.observe_hit(self._read_call("git status")))
        error = guard.observe_hit(self._read_call("git status"))
        self.assertIsNotNone(error)
        self.assertIn("without progress", error.message)

    def test_loop_guard_no_progress_accepts_new_edit_digest(self) -> None:
        """Rewriting one file with new content is progress, not a plateau."""
        guard = runner.LoopGuard(0, max_no_progress=2)
        for index in range(12):
            error = guard.observe_hit(
                {
                    "type": "tool.execution_start",
                    "data": {
                        "toolName": "edit",
                        "arguments": {
                            "path": "system/agentsctl/runner.py",
                            "old_str": f"old {index}",
                            "new_str": f"new {index}",
                        },
                    },
                }
            )
            self.assertIsNone(error)

    def test_loop_guard_no_progress_reports_distinct_calls(self) -> None:
        """A no-progress hit reports the plateau window, not one signature."""
        guard = runner.LoopGuard(0, max_no_progress=5)

        def call(command: str) -> dict:
            return {
                "type": "tool.execution_start",
                "data": {"toolName": "bash", "arguments": {"command": command}},
            }

        names = ("alpha", "beta", "gamma")
        for name in names:
            self.assertIsNone(guard.observe(call(f"grep {name} run.log")))
        hit = None
        for index in range(5):
            hit = guard.observe_hit(call(f"grep {names[index % 3]} run.log"))
        self.assertIsNotNone(hit)
        payload = hit.payload()
        self.assertEqual(payload["kind"], "no_progress")
        self.assertEqual(payload["repeat_count"], 5)
        self.assertEqual(payload["distinct_calls"], 3)
        self.assertEqual(payload["signature"], "")
        self.assertIn("tool call loop without progress", payload["message"])
        self.assertIn(
            "5 consecutive calls added no new signature (3 distinct in the window)",
            payload["message"],
        )
        self.assertIn("last call bash: grep beta run.log", payload["message"])
        self.assertNotIn("since the last substantive assistant message", payload["message"])

    def test_loop_guard_no_progress_distinct_window_resets_on_message(self) -> None:
        guard = runner.LoopGuard(0, max_no_progress=3)

        def call(command: str) -> dict:
            return {
                "type": "tool.execution_start",
                "data": {"toolName": "bash", "arguments": {"command": command}},
            }

        self.assertIsNone(guard.observe(call("echo a0")))
        self.assertIsNone(guard.observe(call("echo a0")))
        guard.observe(
            {"type": "assistant.message", "data": {"content": "I found the cause and will fix it."}}
        )
        for _ in range(3):
            self.assertIsNone(guard.observe(call("echo b0")))
        hit = guard.observe_hit(call("echo b0"))
        self.assertIsNotNone(hit)
        # Only the post-message window counts, and only its one signature does.
        self.assertEqual(hit.repeat_count, 3)
        self.assertEqual(hit.distinct_calls, 1)

    def test_loop_guard_hit_kinds(self) -> None:
        """repeat, similar, no_progress and tool_cap stay distinguishable."""
        repeat = runner.LoopGuard(1).observe_hit(
            {
                "type": "tool.execution_start",
                "data": {"toolName": "bash", "arguments": {"command": "git status"}},
            }
        )
        self.assertIsNotNone(repeat)
        self.assertEqual(repeat.kind, "repeat")

        similar_guard = runner.LoopGuard(3)
        similar = None
        for index in range(6):
            similar = similar_guard.observe_hit(
                {
                    "type": "tool.execution_start",
                    "data": {
                        "toolName": "bash",
                        "arguments": {"command": "x" * 200 + str(index)},
                    },
                }
            )
        self.assertIsNotNone(similar)
        self.assertEqual(similar.kind, "similar")

        cap_guard = runner.LoopGuard(0, max_calls=2)
        cap = None
        for index in range(2):
            cap = cap_guard.observe_hit(
                {
                    "type": "tool.execution_start",
                    "data": {"toolName": "bash", "arguments": {"command": f"echo {index}"}},
                }
            )
        self.assertIsNotNone(cap)
        self.assertEqual(cap.kind, "tool_cap")
        self.assertIn("#sha256:", cap.signature)
        self.assertEqual(cap.payload()["kind"], "tool_cap")

    def test_loop_guard_scopes_repeats_per_subagent(self) -> None:
        """Parallel subagents each reading one shared file once are not a loop."""
        guard = runner.LoopGuard(3)
        shared = {"command": "cat runtime/tmp/msg/HEAD_MAP.md"}

        def call(agent_id: str | None = None) -> dict:
            event = {
                "type": "tool.execution_start",
                "data": {"toolName": "bash", "arguments": shared},
            }
            if agent_id is not None:
                event["agentId"] = agent_id
            return event

        for agent_id in ("056742f5", "73398c86", "a3994b89", "c95aa98e"):
            self.assertIsNone(
                guard.observe_hit(call(agent_id)),
                f"subagent {agent_id}'s first read was flagged",
            )
        # Main's own repeats still warn at 3 and hand off at 4: the subagents'
        # reads did not aggregate into the main agent's counter.
        main_hits = [guard.observe_hit(call()) for _ in range(4)]
        self.assertIsNone(main_hits[0])
        self.assertIsNone(main_hits[1])
        self.assertIsNotNone(main_hits[2])
        self.assertEqual(main_hits[2].action, "warn")
        self.assertEqual(main_hits[2].kind, "repeat")
        self.assertEqual(main_hits[2].repeat_count, 3)
        self.assertIsNotNone(main_hits[3])
        self.assertEqual(main_hits[3].action, "handoff")
        self.assertEqual(main_hits[3].repeat_count, 4)

    def test_loop_guard_scopes_warned_and_clusters_per_subagent(self) -> None:
        guard = runner.LoopGuard(3)

        def call(agent_id: str | None = None, command: str = "echo hi") -> dict:
            event = {
                "type": "tool.execution_start",
                "data": {"toolName": "bash", "arguments": {"command": command}},
            }
            if agent_id is not None:
                event["agentId"] = agent_id
            return event

        sub_hits = [guard.observe_hit(call("agent-a")) for _ in range(3)]
        self.assertIsNone(sub_hits[0])
        self.assertIsNone(sub_hits[1])
        self.assertEqual(sub_hits[2].action, "warn")
        # A subagent's warning does not consume the main agent's one warning.
        main_hits = [guard.observe_hit(call()) for _ in range(3)]
        self.assertIsNone(main_hits[0])
        self.assertIsNone(main_hits[1])
        self.assertEqual(main_hits[2].action, "warn")
        self.assertEqual(main_hits[2].kind, "repeat")

        similar = runner.LoopGuard(3)
        for index in range(5):
            self.assertIsNone(
                similar.observe_hit(call("agent-b", "x" * 200 + str(index)))
            )
        sub_similar = similar.observe_hit(call("agent-b", "x" * 200 + "5"))
        self.assertIsNotNone(sub_similar)
        self.assertEqual(sub_similar.kind, "similar")
        self.assertNotIn("bash", similar.clusters)

    def test_loop_guard_read_bash_clusters_by_shell_id(self) -> None:
        """Different background shells with delay 60 are distinct work."""
        guard = runner.LoopGuard(3)
        for index in range(8):
            hit = guard.observe_hit(
                {
                    "type": "tool.execution_start",
                    "data": {
                        "toolName": "read_bash",
                        "arguments": {"shellId": str(100 + index), "delay": 60},
                    },
                }
            )
            self.assertIsNone(hit, f"read_bash shell {100 + index} was clustered")

    def test_loop_guard_read_bash_same_shell_any_delay_still_trips(self) -> None:
        """Six waits on one shell cluster even when the delay changes."""
        guard = runner.LoopGuard(3)
        delays = [0, 5, 30, 60, 90, 120]
        hits = [
            guard.observe_hit(
                {
                    "type": "tool.execution_start",
                    "data": {
                        "toolName": "read_bash",
                        "arguments": {"shellId": "106", "delay": delay},
                    },
                }
            )
            for delay in delays
        ]
        for hit in hits[:5]:
            self.assertIsNone(hit)
        self.assertIsNotNone(hits[5])
        self.assertEqual(hits[5].kind, "similar")
        self.assertEqual(hits[5].repeat_count, 6)

    def test_ephemeral_deltas_are_not_persisted(self) -> None:
        message_id = self.enqueue(subject="event noise")
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, status, started_at) "
            "VALUES ('run_events', ?, 'main', 'running', ?)",
            (message_id, db.iso()),
        )
        batch = [
            (1, {"type": "assistant.tool_call_delta", "data": {"delta": "..."}}),
            (2, {"type": "session.background_tasks_changed", "data": {}}),
            (3, {"type": "assistant.message", "data": {"content": "done"}}),
        ]
        runner._flush_events(self.conn, "run_events", batch)
        rows = self.conn.execute(
            "SELECT seq, type FROM events WHERE run_id = 'run_events' ORDER BY seq"
        ).fetchall()
        self.assertEqual([(row["seq"], row["type"]) for row in rows], [(3, "assistant.message")])

    def test_flush_events_inserts_batch_in_seq_order(self) -> None:
        message_id = self.enqueue(subject="ordered events")
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, status, started_at) "
            "VALUES ('run_ordered', ?, 'main', 'running', ?)",
            (message_id, db.iso()),
        )
        # The job/codex loops append higher-seq side events before the main
        # event; the batch must still land in seq order so a live web._stream
        # cursor (max seq) cannot skip the lower-seq main event.
        batch = [
            (3, {"type": "guard.routed", "data": {}}),
            (1, {"type": "assistant.message", "data": {"content": "done"}}),
            (2, {"type": "tool.execution_complete", "data": {}}),
        ]
        runner._flush_events(self.conn, "run_ordered", batch)
        rows = self.conn.execute(
            "SELECT seq FROM events WHERE run_id = 'run_ordered' ORDER BY id"
        ).fetchall()
        self.assertEqual([row["seq"] for row in rows], [1, 2, 3])
        self.assertFalse(self.conn.in_transaction)

    def test_flush_events_bumps_seqs_that_collide_with_stored_rows(self) -> None:
        """A phase restarting at seq 1 must not duplicate stored (run_id, seq)."""
        message_id = self.enqueue(subject="phase restart")
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, status, started_at) "
            "VALUES ('run_restart', ?, 'main', 'running', ?)",
            (message_id, db.iso()),
        )
        self.conn.execute(
            "INSERT INTO events(run_id, seq, ts, type, payload) VALUES"
            " ('run_restart', 7, ?, 'assistant.message', '{}')",
            (db.iso(),),
        )
        batch = [
            (1, {"type": "session.start", "data": {}}),
            (2, {"type": "assistant.message", "data": {"content": "repair"}}),
            (3, {"type": "result", "exitCode": 0, "usage": {}}),
        ]
        runner._flush_events(self.conn, "run_restart", batch)
        rows = self.conn.execute(
            "SELECT seq, type FROM events WHERE run_id = 'run_restart' ORDER BY seq"
        ).fetchall()
        seqs = [row["seq"] for row in rows]
        self.assertEqual(len(seqs), len(set(seqs)), f"duplicate seq: {seqs}")
        self.assertEqual(seqs, sorted(seqs))
        self.assertEqual(seqs, [7, 8, 9, 10])
        self.assertEqual(
            [row["type"] for row in rows],
            ["assistant.message", "session.start", "assistant.message", "result"],
        )

    def test_flush_events_batch_is_atomic(self) -> None:
        message_id = self.enqueue(subject="atomic events")
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, status, started_at) "
            "VALUES ('run_atomic', ?, 'main', 'running', ?)",
            (message_id, db.iso()),
        )
        self.conn.execute(
            "CREATE TRIGGER fail_second BEFORE INSERT ON events"
            " WHEN NEW.seq = 2 BEGIN SELECT RAISE(ABORT, 'boom'); END"
        )
        try:
            with self.assertRaises(sqlite3.IntegrityError):
                runner._flush_events(
                    self.conn,
                    "run_atomic",
                    [
                        (3, {"type": "guard.routed", "data": {}}),
                        (1, {"type": "assistant.message", "data": {}}),
                        (2, {"type": "tool.execution_complete", "data": {}}),
                    ],
                )
        finally:
            self.conn.execute("DROP TRIGGER fail_second")
        rows = self.conn.execute(
            "SELECT seq FROM events WHERE run_id = 'run_atomic'"
        ).fetchall()
        self.assertEqual(rows, [])
        self.assertFalse(self.conn.in_transaction)

    def test_oversized_assistant_message_stays_replayable(self) -> None:
        """A big message must keep its content, not replay as an empty event.

        Regression: run_1795878404795771c5a stored two `assistant.message` rows as
        bare previews, so replaying its events showed a 123-call no-progress
        plateau and fired at 120, while the live guard had reset on the message
        content and correctly kept running.
        """
        content = "Now I'll implement the module."
        event = {
            "type": "assistant.message",
            "ts": "2026-11-28T15:11:07.028Z",
            "data": {
                "content": content,
                "messageId": "m-1",
                "toolRequests": [{"name": "bash", "arguments": "x" * 400} for _ in range(300)],
                "reasoningBlocks": [{"text": "y" * 400} for _ in range(100)],
            },
        }
        payload = db.event_payload(event)
        self.assertLessEqual(len(payload), db.EVENT_PAYLOAD_LIMIT)
        stored = json.loads(payload)
        self.assertTrue(stored["truncated"])
        self.assertEqual(stored["type"], "assistant.message")
        self.assertEqual(stored["data"]["content"], content)
        self.assertEqual(stored["data"]["messageId"], "m-1")
        self.assertEqual(stored["data"]["toolRequests"]["count"], 300)

        guard = runner.LoopGuard(0, max_no_progress=2)
        for _ in range(3):
            guard.observe_hit(
                {
                    "type": "tool.execution_start",
                    "data": {"toolName": "bash", "arguments": {"command": "git status"}},
                }
            )
        self.assertGreater(guard.no_progress, 0)
        guard.observe_hit(stored)
        self.assertEqual(guard.no_progress, 0)

    def test_oversized_event_falls_back_to_preview(self) -> None:
        """An event that stays oversized after compaction keeps a bounded preview."""
        event = {
            "type": "tool.shell_output",
            "data": {f"k{index}": "z" * 200 for index in range(400)},
        }
        payload = db.event_payload(event)
        self.assertLessEqual(len(payload), db.EVENT_PAYLOAD_LIMIT)
        stored = json.loads(payload)
        self.assertTrue(stored["truncated"])
        self.assertIn("preview", stored)

    def test_flush_events_keeps_oversized_message_content(self) -> None:
        message_id = self.enqueue(subject="big event")
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, status, started_at) "
            "VALUES ('run_big', ?, 'main', 'running', ?)",
            (message_id, db.iso()),
        )
        big = {
            "type": "assistant.message",
            "data": {
                "content": "Now I'll implement the module.",
                "toolRequests": [{"arguments": "x" * 400} for _ in range(300)],
            },
        }
        runner._flush_events(self.conn, "run_big", [(1, big)])
        row = self.conn.execute(
            "SELECT payload FROM events WHERE run_id = 'run_big' ORDER BY seq"
        ).fetchone()
        stored = json.loads(row["payload"])
        self.assertEqual(stored["data"]["content"], "Now I'll implement the module.")

    def test_usage_delta_subtracts_resumed_session_total(self) -> None:
        message_id = self.enqueue(subject="usage")
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, session_id, status, started_at) "
            "VALUES ('run_prev', ?, 'main', 'sess', 'completed', '2026-01-01T00:00:00Z')",
            (message_id,),
        )
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, session_id, status, started_at) "
            "VALUES ('run_cur', ?, 'main', 'sess', 'running', '2026-01-01T01:00:00Z')",
            (message_id,),
        )
        prev_dir = self.settings.out_dir / "run_prev"
        prev_dir.mkdir(parents=True)
        (prev_dir / "usage.json").write_text(
            json.dumps(
                {
                    "modelMetrics": {
                        "m": {"usage": {"inputTokens": 80, "outputTokens": 5}}
                    }
                }
            ),
            encoding="utf-8",
        )
        tokens = {
            "inputTokens": 100,
            "outputTokens": 10,
            "totalNanoAiu": 0,
            # The provider reports these cumulative for the whole session too.
            "models": {"m": {"inputTokens": 100, "outputTokens": 10, "tier": "default"}},
        }
        delta = runner._usage_delta(
            self.conn,
            self.settings,
            "run_cur",
            "2026-01-01T01:00:00Z",
            {"sessionStartTime": "2026-01-01T00:00:00Z"},
            tokens,
        )
        self.assertEqual(delta["inputTokens"], 20)
        self.assertEqual(delta["outputTokens"], 5)
        # Per-model rows must be deltas too, or metrics count the previous run.
        self.assertEqual(delta["models"]["m"]["inputTokens"], 20)
        self.assertEqual(delta["models"]["m"]["outputTokens"], 5)
        self.assertEqual(delta["models"]["m"]["tier"], "default")

        fresh = runner._usage_delta(
            self.conn,
            self.settings,
            "run_cur",
            "2026-01-01T01:00:00Z",
            {"sessionStartTime": "2026-01-01T01:00:01Z"},
            tokens,
        )
        self.assertIs(fresh, tokens)

    def test_fast_init_skips_schema_after_version_stamp(self) -> None:
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)
        with mock.patch.object(db, "_migrate") as migrate, mock.patch.object(
            db, "_ensure_memory_fts"
        ) as fts:
            db.init_db(self.conn, fast=True)
        migrate.assert_not_called()
        fts.assert_not_called()


class WorktreeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.repo = self.home / "repo"
        self.repo.mkdir()
        for command in (
            ["git", "init", "-b", "main"],
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "--allow-empty", "-m", "init"],
        ):
            completed = subprocess.run(command, cwd=self.repo, capture_output=True, text=True)
            self.assertEqual(completed.returncode, 0, completed.stderr)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.project = ProjectConfig(slug="demo", repo="example/demo", path=str(self.repo))
        self.message = {"id": "msg_abc123", "subject": "do work"}

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_creates_and_reuses_worktree(self) -> None:
        first = worktree.ensure(self.settings, self.project, "main", self.message)
        self.assertIsNotNone(first)
        self.assertTrue(first.created)
        self.assertTrue(first.path.is_dir())
        self.assertEqual(first.branch, "agent/main/msg-abc123")
        self.assertEqual(
            subprocess.run(["git", "-C", str(first.path), "branch", "--show-current"], capture_output=True, text=True).stdout.strip(),
            "agent/main/msg-abc123",
        )
        second = worktree.ensure(self.settings, self.project, "main", self.message)
        self.assertFalse(second.created)
        self.assertEqual(second.path, first.path)
        worktree.remove(first.repo, first.path, first.branch, delete_branch=True)
        self.assertFalse(first.path.exists())

    def test_custom_branch_prefix_and_root(self) -> None:
        project = ProjectConfig(
            slug="demo",
            path=str(self.repo),
            worktrees=str(self.home / "wts"),
            branch_prefix="feature/{agent}/{task}",
        )
        info = worktree.ensure(self.settings, project, "pm", self.message)
        self.assertEqual(info.branch, "feature/pm/msg-abc123")
        self.assertEqual(info.path, self.home / "wts" / "msg-abc123")

    def test_non_repository_returns_none(self) -> None:
        project = ProjectConfig(slug="plain", path=str(self.home))
        self.assertIsNone(worktree.ensure(self.settings, project, "main", self.message))
        self.assertIsNone(worktree.ensure(self.settings, None, "main", self.message))

    def test_invalid_branch_prefix_is_rejected(self) -> None:
        project = ProjectConfig(slug="bad", path=str(self.repo), branch_prefix="agent/{nope}/{task}")
        with self.assertRaises(worktree.WorktreeError):
            worktree.ensure(self.settings, project, "main", self.message)

    def test_repo_without_commits_is_rejected(self) -> None:
        empty = self.home / "empty"
        empty.mkdir()
        subprocess.run(["git", "init", "-b", "main"], cwd=empty, capture_output=True)
        project = ProjectConfig(slug="empty", path=str(empty))
        with self.assertRaises(worktree.WorktreeError):
            worktree.ensure(self.settings, project, "main", self.message)


    def test_private_worktree_lives_under_agent_dir(self) -> None:
        settings = Settings(home=self.repo, file_env={}, env={})
        first = worktree.private(settings, "ops", "demo-task", base="main")
        self.assertTrue(first.created)
        self.assertEqual(first.branch, "agent/ops/demo-task")
        self.assertEqual(first.path, self.repo / "agents" / "ops" / "worktrees" / "demo-task")
        self.assertEqual(
            subprocess.run(
                ["git", "-C", str(first.path), "branch", "--show-current"], capture_output=True, text=True
            ).stdout.strip(),
            "agent/ops/demo-task",
        )
        second = worktree.private(settings, "ops", "demo-task", base="main")
        self.assertFalse(second.created)
        self.assertEqual(second.path, first.path)
        with self.assertRaises(worktree.WorktreeError):
            worktree.private(settings, "ops", "Bad Slug", base="main")

    def test_fallback_decision_only_for_sandbox_errors(self) -> None:
        read_only = subprocess.CompletedProcess(
            ["git"], 128, "",
            "fatal: could not create directory of '.git/worktrees/x': Read-only file system",
        )
        busy = subprocess.CompletedProcess(
            ["git"], 128, "", "error: failed to delete '.git/worktrees/x': Device or resource busy"
        )
        bad_ref = subprocess.CompletedProcess(["git"], 128, "", "fatal: invalid reference: nope")
        success = subprocess.CompletedProcess(["git"], 0, "", "")
        self.assertTrue(worktree.fallback_allowed(read_only))
        self.assertTrue(worktree.fallback_allowed(busy))
        self.assertFalse(worktree.fallback_allowed(bad_ref))
        self.assertFalse(worktree.fallback_allowed(success))
        self.assertFalse(worktree.sandbox_blocked(""))

    def test_inventory_covers_standalone_clones(self) -> None:
        registered = worktree.ensure(self.settings, self.project, "main", self.message)
        clone = self.repo / "agents" / "ops" / "worktrees" / "clone-one"
        clone.parent.mkdir(parents=True)
        subprocess.run(["git", "clone", str(self.repo), str(clone)], capture_output=True, check=True)
        notes = clone / "agents" / "ops" / "notes" / "ai-search-smoke.md"
        notes.parent.mkdir(parents=True)
        notes.write_text("raw\n", encoding="utf-8")

        report = worktree.inventory(
            self.repo,
            worktree.default_inventory_roots(self.repo),
            ["agents/ops/notes/ai-search-*.md"],
        )
        entries = {Path(entry["path"]).name: entry for entry in report["entries"]}

        self.assertEqual(entries[registered.path.name]["kind"], "worktree")
        self.assertEqual(entries["clone-one"]["kind"], "clone")
        self.assertGreaterEqual(entries["clone-one"]["dirty"], 1)
        self.assertEqual(entries["clone-one"]["matches"], ["agents/ops/notes/ai-search-smoke.md"])
        self.assertEqual(report["summary"]["clones"], 1)
        self.assertEqual(report["summary"]["with_matches"], 1)

    def test_inventory_skips_non_repositories(self) -> None:
        plain = self.repo / "agents" / "pm" / "worktrees" / "not-a-repo"
        plain.mkdir(parents=True)
        report = worktree.inventory(self.repo, worktree.default_inventory_roots(self.repo))
        paths = {entry["path"] for entry in report["entries"]}
        self.assertNotIn(str(plain.resolve()), paths)
        self.assertEqual(report["summary"]["total"], 1)

    def _clone_into(self, name: str, agent: str = "ops") -> Path:
        clone = self.repo / "agents" / agent / "worktrees" / name
        clone.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "clone", str(self.repo), str(clone)], capture_output=True, check=True)
        return clone

    def test_scrub_clones_dry_run_keeps_everything(self) -> None:
        clone = self._clone_into("clone-dry")
        registered = worktree.ensure(self.settings, self.project, "main", self.message)
        quarantine = self.home / "q"
        report = worktree.scrub_clones(
            self.repo,
            worktree.default_inventory_roots(self.repo),
            quarantine=quarantine,
            apply=False,
            remote=False,
        )
        row = next(item for item in report["rows"] if item["name"] == "clone-dry")
        self.assertEqual(row["verdict"], "reachable")
        self.assertTrue(clone.is_dir())
        self.assertTrue(registered.path.is_dir())
        self.assertEqual(report["summary"]["removed"], 0)
        self.assertFalse(quarantine.exists())
        # registered worktrees are never scrub candidates
        self.assertNotIn(registered.path.name, {item["name"] for item in report["rows"]})

    def test_scrub_owner_roots_never_touch_another_agent(self) -> None:
        own = self._clone_into("own-clone")
        other = self._clone_into("other-clone", agent="frontend")
        report = worktree.scrub_clones(
            self.repo,
            worktree.owner_roots(self.repo, "ops"),
            quarantine=self.home / "q",
            apply=True,
            remote=False,
        )
        self.assertEqual({row["name"] for row in report["rows"]}, {"own-clone"})
        self.assertFalse(own.exists())
        self.assertTrue(other.is_dir())

    def test_scrub_default_scope_excludes_shared_root(self) -> None:
        own = self._clone_into("scope-default")
        shared = worktree.shared_root(self.repo)
        shared_clone = shared / "shared-clone"
        shared_clone.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "clone", str(self.repo), str(shared_clone)], capture_output=True, check=True)

        roots = worktree.owner_roots(self.repo, "ops")
        self.assertEqual(roots, [self.repo / "agents" / "ops" / "worktrees"])
        self.assertNotIn(shared, roots)

        report = worktree.scrub_clones(
            self.repo, roots, quarantine=self.home / "q", apply=True, remote=False
        )
        self.assertEqual({row["name"] for row in report["rows"]}, {"scope-default"})
        self.assertFalse(own.exists())
        self.assertTrue(shared_clone.is_dir())

    def test_scrub_clones_bundles_local_only_tip_then_removes(self) -> None:
        clone = self._clone_into("clone-local")
        (clone / "only-here.txt").write_text("wip\n", encoding="utf-8")
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
        subprocess.run(["git", "-C", str(clone), *identity, "add", "only-here.txt"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(clone), *identity, "commit", "-m", "local only"], check=True, capture_output=True)
        tip = subprocess.run(
            ["git", "-C", str(clone), "rev-parse", "HEAD"], capture_output=True, text=True
        ).stdout.strip()

        report = worktree.scrub_clones(
            self.repo,
            worktree.default_inventory_roots(self.repo),
            quarantine=self.home / "q",
            apply=True,
            remote=False,
        )
        row = next(item for item in report["rows"] if item["name"] == "clone-local")
        self.assertEqual(row["verdict"], "bundle")
        self.assertTrue(row["verified"])
        self.assertFalse(clone.exists())
        bundle = Path(row["bundle"])
        self.assertTrue(bundle.is_file())
        self.assertEqual(bundle.stat().st_mode & 0o777, 0o600)
        self.assertEqual(
            subprocess.run(["git", "bundle", "verify", str(bundle)], cwd=self.repo, capture_output=True).returncode,
            0,
        )
        recovered = self.home / "recovered"
        subprocess.run(["git", "init", "-q", str(recovered)], check=True, capture_output=True)
        unbundled = subprocess.run(
            ["git", "-C", str(recovered), "bundle", "unbundle", str(bundle)], check=True, capture_output=True
        )
        self.assertIn(tip, unbundled.stdout.decode())

    def test_scrub_clones_refuses_dirty_and_stashed(self) -> None:
        clone = self._clone_into("clone-dirty")
        (clone / "untracked.txt").write_text("x\n", encoding="utf-8")
        report = worktree.scrub_clones(
            self.repo,
            worktree.default_inventory_roots(self.repo),
            quarantine=self.home / "q",
            apply=True,
            remote=False,
        )
        row = next(item for item in report["rows"] if item["name"] == "clone-dirty")
        self.assertEqual(row["verdict"], "skip-dirty")
        self.assertNotIn("action", row)
        self.assertTrue(clone.is_dir())
        self.assertFalse((self.home / "q").exists())
        self.assertEqual(report["summary"]["skipped_dirty"], 1)

    def _commit_in(self, clone: Path, name: str) -> str:
        (clone / name).write_text("v1\n", encoding="utf-8")
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
        subprocess.run(["git", "-C", str(clone), *identity, "add", name], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(clone), *identity, "commit", "-m", f"add {name}"],
            check=True,
            capture_output=True,
        )
        return subprocess.run(
            ["git", "-C", str(clone), "rev-parse", "HEAD"], capture_output=True, text=True
        ).stdout.strip()

    def _local_only_clone(self, name: str, agent: str = "ops") -> Path:
        clone = self._clone_into(name, agent=agent)
        self._commit_in(clone, f"{name}.txt")
        return clone

    def _failing_git(self, verb: str):
        real_git = worktree.git

        def failing(repo: Path, args: list[str], timeout: int = 120):
            if args[:2] == ["bundle", verb]:
                return subprocess.CompletedProcess(args, 1, "", f"fatal: simulated {verb}")
            return real_git(repo, args, timeout=timeout)

        return mock.patch.object(worktree, "git", side_effect=failing)

    def test_scrub_keeps_clone_when_status_is_unreadable(self) -> None:
        clone = self._clone_into("clone-corrupt")
        (clone / "uncommitted.txt").write_text("keep me\n", encoding="utf-8")
        (clone / ".git" / "index").write_bytes(b"\x00garbage")
        report = worktree.scrub_clones(
            self.repo, [clone.parent], quarantine=self.home / "q", apply=True, remote=False
        )
        row = next(item for item in report["rows"] if item["name"] == "clone-corrupt")
        self.assertEqual(row["verdict"], "skip-error")
        self.assertNotIn("action", row)
        self.assertTrue(clone.is_dir())
        self.assertTrue((clone / "uncommitted.txt").is_file())
        self.assertFalse((self.home / "q").exists())

    def test_scrub_refuses_modified_tracked_file(self) -> None:
        clone = self._clone_into("clone-modified")
        self._commit_in(clone, "tracked.txt")
        (clone / "tracked.txt").write_text("v2\n", encoding="utf-8")
        report = worktree.scrub_clones(
            self.repo, [clone.parent], quarantine=self.home / "q", apply=True, remote=False
        )
        row = next(item for item in report["rows"] if item["name"] == "clone-modified")
        self.assertEqual(row["verdict"], "skip-dirty")
        self.assertTrue((clone / "tracked.txt").is_file())

    def test_scrub_refuses_stashed_changes(self) -> None:
        clone = self._clone_into("clone-stashed")
        self._commit_in(clone, "tracked.txt")
        (clone / "tracked.txt").write_text("v2\n", encoding="utf-8")
        subprocess.run(
            ["git", "-C", str(clone), "stash", "push", "-m", "wip"], check=True, capture_output=True
        )
        report = worktree.scrub_clones(
            self.repo, [clone.parent], quarantine=self.home / "q", apply=True, remote=False
        )
        row = next(item for item in report["rows"] if item["name"] == "clone-stashed")
        self.assertEqual(row["verdict"], "skip-dirty")
        self.assertEqual(row["stashes"], 1)
        self.assertTrue(clone.is_dir())

    def test_scrub_bundle_create_failure_keeps_clone(self) -> None:
        clone = self._local_only_clone("clone-createfail")
        with self._failing_git("create"):
            report = worktree.scrub_clones(
                self.repo, [clone.parent], quarantine=self.home / "q", apply=True, remote=False
            )
        row = next(item for item in report["rows"] if item["name"] == "clone-createfail")
        self.assertEqual(row["verdict"], "bundle-failed")
        self.assertTrue(clone.is_dir())
        self.assertEqual(report["summary"]["removed"], 0)

    def test_scrub_bundle_verify_failure_keeps_clone_and_unlinks_bundle(self) -> None:
        clone = self._local_only_clone("clone-verifyfail")
        bundles_dir = self.home / "q" / "clones"
        with self._failing_git("verify"):
            report = worktree.scrub_clones(
                self.repo, [clone.parent], quarantine=self.home / "q", apply=True, remote=False
            )
        row = next(item for item in report["rows"] if item["name"] == "clone-verifyfail")
        self.assertEqual(row["verdict"], "bundle-failed")
        self.assertTrue(clone.is_dir())
        self.assertFalse(worktree.bundle_path(bundles_dir, clone).exists())
        self.assertEqual(report["summary"]["removed"], 0)

    def test_scrub_records_manifest_row_matching_bundle(self) -> None:
        clone = self._local_only_clone("clone-manifest")
        tip = subprocess.run(
            ["git", "-C", str(clone), "rev-parse", "HEAD"], capture_output=True, text=True
        ).stdout.strip()
        report = worktree.scrub_clones(
            self.repo, [clone.parent], quarantine=self.home / "q", apply=True, remote=False
        )
        row = next(item for item in report["rows"] if item["name"] == "clone-manifest")
        digest = hashlib.sha256(Path(row["bundle"]).read_bytes()).hexdigest()
        self.assertEqual(row["sha256"], digest)
        bundles_dir = self.home / "q" / "clones"
        manifest = (bundles_dir / "MANIFEST.md").read_text(encoding="utf-8")
        self.assertIn(digest, manifest)
        self.assertIn(tip, manifest)
        self.assertIn(str(clone), manifest)
        json_rows = [
            json.loads(line)
            for line in (bundles_dir / "MANIFEST.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertEqual(json_rows[-1]["sha256"], digest)
        self.assertEqual(json_rows[-1]["tip"], tip)
        self.assertEqual(json_rows[-1]["original_path"], str(clone))
        self.assertEqual(json_rows[-1]["status"], "removed")

    def test_scrub_origin_guard_refuses_mismatch_and_missing_origin(self) -> None:
        foreign = self._local_only_clone("clone-foreign")
        subprocess.run(
            ["git", "-C", str(foreign), "remote", "set-url", "origin", "https://example.invalid/elsewhere.git"],
            check=True,
            capture_output=True,
        )
        originless = self._local_only_clone("clone-originless")
        subprocess.run(
            ["git", "-C", str(originless), "remote", "remove", "origin"], check=True, capture_output=True
        )
        report = worktree.scrub_clones(
            self.repo, [foreign.parent], quarantine=self.home / "q", apply=True, remote=False
        )
        rows = {row["name"]: row for row in report["rows"]}
        self.assertEqual(rows["clone-foreign"]["verdict"], "skip-error")
        self.assertIn("does not match", rows["clone-foreign"]["reason"])
        self.assertEqual(rows["clone-originless"]["verdict"], "skip-error")
        self.assertEqual(rows["clone-originless"]["reason"], "clone has no origin")
        self.assertTrue(foreign.is_dir())
        self.assertTrue(originless.is_dir())
        # The fixture repo has no remote: the guard keys on its own path.
        self.assertFalse(report["origin_guard"]["repo_origin"])
        self.assertIn(str(self.repo), report["origin_guard"]["expected"])
        self.assertEqual(report["summary"]["removed"], 0)

    def test_scrub_failed_drain_records_correction(self) -> None:
        clone = self._local_only_clone("clone-drainfail")
        with mock.patch.object(worktree.shutil, "rmtree", side_effect=OSError("device busy")):
            report = worktree.scrub_clones(
                self.repo, [clone.parent], quarantine=self.home / "q", apply=True, remote=False
            )
        row = next(item for item in report["rows"] if item["name"] == "clone-drainfail")
        self.assertEqual(row["verdict"], "remove-failed")
        self.assertNotIn("action", row)
        self.assertTrue(clone.is_dir())
        self.assertEqual(report["summary"]["removed"], 0)
        self.assertEqual(report["summary"]["failed"], 1)
        bundles_dir = self.home / "q" / "clones"
        json_rows = [
            json.loads(line)
            for line in (bundles_dir / "MANIFEST.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertEqual(json_rows[0]["status"], "removed")
        self.assertEqual(json_rows[-1]["status"], "drain-failed")
        self.assertEqual(json_rows[-1]["original_path"], str(clone))
        self.assertIn("drain-failed", (bundles_dir / "MANIFEST.md").read_text(encoding="utf-8"))

    def test_scrub_reachable_drain_failure_keeps_clone(self) -> None:
        clone = self._clone_into("clone-reachfail")
        with mock.patch.object(worktree.shutil, "rmtree", side_effect=OSError("device busy")):
            report = worktree.scrub_clones(
                self.repo, [clone.parent], quarantine=self.home / "q", apply=True, remote=False
            )
        row = next(item for item in report["rows"] if item["name"] == "clone-reachfail")
        self.assertEqual(row["verdict"], "remove-failed")
        self.assertNotIn("action", row)
        self.assertTrue(clone.is_dir())
        self.assertFalse((self.home / "q").exists())

    def _remote_git(self, output: str, returncode: int = 0):
        """Stand in for the live ``git ls-remote origin`` listing."""
        real_git = worktree.git

        def wrapper(repo: Path, args: list[str], timeout: int = 120):
            if args[:2] == ["ls-remote", "origin"]:
                return subprocess.CompletedProcess(
                    args, returncode, output, "" if returncode == 0 else "fatal: simulated"
                )
            return real_git(repo, args, timeout=timeout)

        return mock.patch.object(worktree, "git", side_effect=wrapper)

    def _tip_of(self, clone: Path) -> str:
        return subprocess.run(
            ["git", "-C", str(clone), "rev-parse", "HEAD"], capture_output=True, text=True
        ).stdout.strip()

    def test_scrub_remote_live_head_is_reachable(self) -> None:
        clone = self._local_only_clone("clone-remote")
        tip = self._tip_of(clone)
        with self._remote_git(f"{tip}\trefs/heads/only-remote\n"):
            report = worktree.scrub_clones(
                self.repo, [clone.parent], quarantine=self.home / "q", apply=False, remote=True
            )
        row = next(item for item in report["rows"] if item["name"] == "clone-remote")
        self.assertEqual(row["verdict"], "reachable")
        self.assertEqual(row["origin_ref"], "refs/heads/only-remote")

    def test_scrub_remote_pull_ref_only_tip_is_reachable(self) -> None:
        clone = self._local_only_clone("clone-pullref")
        tip = self._tip_of(clone)
        listing = (
            "0000000000000000000000000000000000000000\tHEAD\n"
            "1111111111111111111111111111111111111111\trefs/heads/main\n"
            f"{tip}\trefs/pull/1051/head\n"
        )
        with self._remote_git(listing):
            report = worktree.scrub_clones(
                self.repo, [clone.parent], quarantine=self.home / "q", apply=False, remote=True
            )
        row = next(item for item in report["rows"] if item["name"] == "clone-pullref")
        # The tip is published only on a pull ref: live-reachable, never a bundle.
        self.assertEqual(row["verdict"], "reachable")
        self.assertEqual(row["origin_ref"], "refs/pull/1051/head")
        self.assertEqual(row["refs"], [])
        self.assertEqual(report["summary"]["bundled"], 0)
        self.assertTrue(clone.is_dir())

    def test_scrub_remote_tip_absent_from_all_live_refs_is_bundle(self) -> None:
        clone = self._local_only_clone("clone-absent")
        listing = (
            "0000000000000000000000000000000000000000\tHEAD\n"
            "1111111111111111111111111111111111111111\trefs/heads/main\n"
            "2222222222222222222222222222222222222222\trefs/pull/1053/head\n"
        )
        with self._remote_git(listing):
            report = worktree.scrub_clones(
                self.repo, [clone.parent], quarantine=self.home / "q", apply=False, remote=True
            )
        row = next(item for item in report["rows"] if item["name"] == "clone-absent")
        self.assertEqual(row["verdict"], "bundle")
        self.assertEqual(row["refs"], [])
        self.assertNotIn("origin_ref", row)
        self.assertTrue(clone.is_dir())

    def test_scrub_remote_failure_keeps_bundle_verdict(self) -> None:
        clone = self._local_only_clone("clone-lsremote-fail")
        tip = self._tip_of(clone)
        with self._remote_git(f"{tip}\trefs/pull/9/head\n", returncode=128):
            report = worktree.scrub_clones(
                self.repo, [clone.parent], quarantine=self.home / "q", apply=False, remote=True
            )
        row = next(item for item in report["rows"] if item["name"] == "clone-lsremote-fail")
        self.assertEqual(row["verdict"], "bundle")

    def test_scrub_no_remote_ignores_live_pull_refs(self) -> None:
        clone = self._local_only_clone("clone-noremote")
        tip = self._tip_of(clone)
        with self._remote_git(f"{tip}\trefs/pull/1051/head\n"):
            report = worktree.scrub_clones(
                self.repo, [clone.parent], quarantine=self.home / "q", apply=False, remote=False
            )
        row = next(item for item in report["rows"] if item["name"] == "clone-noremote")
        self.assertEqual(row["verdict"], "bundle")
        self.assertNotIn("origin_ref", row)

    def test_live_remote_refs_parses_every_advertised_ref(self) -> None:
        sha = "a" * 40
        listing = "\n".join(
            [
                f"{sha}\tHEAD",
                f"{sha}\trefs/tags/v1",
                f"{sha}\trefs/tags/v1^{{}}",
                f"{sha}\trefs/pull/7/head",
                f"{sha}\trefs/heads/main",
            ]
        ) + "\n"
        with self._remote_git(listing):
            refs = worktree.live_remote_refs(self.repo)
        # HEAD is symbolic and a peeled ``^{}`` line is not a ref; heads outrank
        # pull refs and tags when several point at one commit.
        self.assertEqual(refs, {sha: "refs/heads/main"})
        only_pull = f"{sha}\trefs/pull/7/head\n"
        with self._remote_git(only_pull):
            self.assertEqual(worktree.live_remote_refs(self.repo), {sha: "refs/pull/7/head"})
        with self._remote_git("", returncode=1):
            self.assertEqual(worktree.live_remote_refs(self.repo), {})

    def test_scrub_duplicate_basenames_keep_distinct_bundles(self) -> None:
        first = self._local_only_clone("dup", agent="ops")
        second = self._local_only_clone("dup", agent="frontend")
        report = worktree.scrub_clones(
            self.repo,
            worktree.default_inventory_roots(self.repo),
            quarantine=self.home / "q",
            apply=True,
            remote=False,
        )
        rows = [row for row in report["rows"] if row["name"] == "dup"]
        self.assertEqual(len(rows), 2)
        bundles = {row["bundle"] for row in rows}
        self.assertEqual(len(bundles), 2)
        for row in rows:
            self.assertEqual(row["verdict"], "bundle")
            self.assertTrue(Path(row["bundle"]).is_file())
        self.assertFalse(first.exists())
        self.assertFalse(second.exists())

    def test_scrub_all_agents_scope_covers_other_agent_roots(self) -> None:
        self._clone_into("scope-own", agent="ops")
        self._clone_into("scope-other", agent="frontend")
        report = worktree.scrub_clones(
            self.repo,
            worktree.default_inventory_roots(self.repo),
            quarantine=self.home / "q",
            apply=False,
            remote=False,
        )
        names = {row["name"] for row in report["rows"]}
        self.assertIn("scope-own", names)
        self.assertIn("scope-other", names)

    def _block_worktree_add(self, clone_fails: bool = False):
        real_git = worktree.git

        def blocked(repo: Path, args: list[str], timeout: int = 120):
            if args[:2] == ["worktree", "add"]:
                return subprocess.CompletedProcess(
                    args, 128, "",
                    "fatal: could not create directory of '.git/worktrees/x': Read-only file system",
                )
            if clone_fails and args[:1] == ["clone"]:
                return subprocess.CompletedProcess(args, 128, "", "fatal: could not read from remote")
            return real_git(repo, args, timeout=timeout)

        return mock.patch.object(worktree, "git", side_effect=blocked)

    def _shallow_home(self) -> Path:
        upstream = self.home / "upstream"
        upstream.mkdir()
        subprocess.run(["git", "init", "-b", "main"], cwd=upstream, capture_output=True, check=True)
        for message in ("one", "two"):
            subprocess.run(
                ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "--allow-empty", "-m", message],
                cwd=upstream,
                capture_output=True,
                check=True,
            )
        shallow = self.home / "shallow"
        subprocess.run(
            ["git", "clone", "--depth", "1", f"file://{upstream}", str(shallow)],
            capture_output=True,
            check=True,
        )
        return shallow

    def test_shallow_reference_detection(self) -> None:
        self.assertTrue(
            worktree.shallow_reference("fatal: reference repository '/repo' is shallow")
        )
        self.assertFalse(worktree.shallow_reference("fatal: could not read from remote"))
        self.assertFalse(worktree.shallow_reference(""))
        self.assertFalse(worktree.shallow_reference(None))

    def test_private_plain_clone_when_source_is_shallow(self) -> None:
        shallow = self._shallow_home()
        self.assertEqual(
            subprocess.run(
                ["git", "-C", str(shallow), "rev-parse", "--is-shallow-repository"],
                capture_output=True, text=True,
            ).stdout.strip(),
            "true",
        )
        settings = Settings(home=shallow, file_env={}, env={})
        with self._block_worktree_add():
            info = worktree.private(settings, "ops", "shallow-task", base="main")
        self.assertTrue(info.created)
        self.assertEqual(info.mode, "clone")
        self.assertEqual(info.clone_kind, "plain")
        self.assertEqual(info.branch, "agent/ops/shallow-task")
        self.assertEqual(info.path, shallow / "agents" / "ops" / "worktrees" / "shallow-task")
        self.assertFalse(worktree.branch_exists(shallow, "agent/ops/shallow-task"))
        # A plain clone copies objects; nothing may point back at the shallow source.
        self.assertEqual(worktree.clone_kind(info.path), "plain")
        self.assertEqual(
            subprocess.run(
                ["git", "-C", str(info.path), "branch", "--show-current"], capture_output=True, text=True
            ).stdout.strip(),
            "agent/ops/shallow-task",
        )
        with self._block_worktree_add():
            again = worktree.private(settings, "ops", "shallow-task", base="main")
        self.assertFalse(again.created)
        self.assertEqual(again.clone_kind, "plain")
        self.assertEqual(again.path, info.path)

    def test_private_refuses_checkout_not_on_agent_branch(self) -> None:
        settings = Settings(home=self.repo, file_env={}, env={})
        path = self.repo / "agents" / "ops" / "worktrees" / "wrong-branch"
        path.parent.mkdir(parents=True)
        subprocess.run(["git", "-C", str(self.repo), "branch", "elsewhere"], capture_output=True, check=True)
        subprocess.run(
            ["git", "-C", str(self.repo), "worktree", "add", str(path), "elsewhere"],
            capture_output=True, check=True,
        )
        with self.assertRaises(worktree.WorktreeError) as caught:
            worktree.private(settings, "ops", "wrong-branch", base="main")
        self.assertIn("expected agent/ops/wrong-branch", str(caught.exception))

    def test_private_falls_back_to_reference_clone(self) -> None:
        settings = Settings(home=self.repo, file_env={}, env={})
        with self._block_worktree_add():
            info = worktree.private(settings, "ops", "fallback-task", base="main")
        self.assertTrue(info.created)
        self.assertEqual(info.mode, "clone")
        self.assertEqual(info.clone_kind, "reference")
        self.assertEqual(worktree.clone_kind(info.path), "reference")
        self.assertEqual(info.path, self.repo / "agents" / "ops" / "worktrees" / "fallback-task")
        self.assertEqual(info.branch, "agent/ops/fallback-task")
        self.assertTrue((info.path / ".git").is_dir())
        self.assertFalse(worktree._registered(self.repo, info.path))
        self.assertEqual(worktree._clone_branch(info.path), "agent/ops/fallback-task")
        self.assertEqual(
            subprocess.run(
                ["git", "-C", str(info.path), "branch", "--show-current"],
                capture_output=True, text=True,
            ).stdout.strip(),
            "agent/ops/fallback-task",
        )
        # The ref the failed worktree add created is gone from the shared repo.
        self.assertFalse(worktree.branch_exists(self.repo, "agent/ops/fallback-task"))
        # A second call reuses the clone instead of creating another checkout.
        with self._block_worktree_add():
            again = worktree.private(settings, "ops", "fallback-task", base="main")
        self.assertFalse(again.created)
        self.assertEqual(again.mode, "clone")
        self.assertEqual(again.path, info.path)

    def test_failed_fallback_clone_leaves_no_checkout(self) -> None:
        settings = Settings(home=self.repo, file_env={}, env={})
        with self._block_worktree_add(clone_fails=True):
            with self.assertRaises(worktree.WorktreeError) as caught:
                worktree.private(settings, "ops", "broken-task", base="main")
        self.assertIn("git clone", str(caught.exception))
        self.assertFalse((self.repo / "agents" / "ops" / "worktrees" / "broken-task").exists())


class WorktreeCleanupQueueTests(unittest.TestCase):
    """Agent-requested cleanup: the run queues it, the host performs it.

    The run sandbox keeps `.git/worktrees` read-only, so an agent cannot remove
    a worktree itself; `cleanup` records the request and the supervisor applies
    it outside the sandbox. These tests play the supervisor.
    """

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.repo = self.home / "repo"
        self.repo.mkdir()
        for command in (
            ["git", "init", "-b", "main"],
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "--allow-empty", "-m", "init"],
        ):
            completed = subprocess.run(command, cwd=self.repo, capture_output=True, text=True)
            self.assertEqual(completed.returncode, 0, completed.stderr)
        self.settings = Settings(home=self.home, file_env={}, env={})

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _worktree(self, branch: str = "agent/ops/demo") -> Path:
        path = self.home / "wts" / branch.replace("/", "-")
        path.parent.mkdir(parents=True, exist_ok=True)
        completed = subprocess.run(
            ["git", "-C", str(self.repo), "worktree", "add", "-b", branch, str(path)],
            capture_output=True,
            text=True,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        return path

    def test_drain_removes_clean_worktree_and_merged_branch(self) -> None:
        path = self._worktree()
        item = cleanup.request(
            self.settings, path, repo=self.repo, branch="agent/ops/demo", delete_branch=True, by="ops"
        )
        self.assertEqual(item["status"], "queued")
        self.assertEqual(item["requested_by"], "ops")

        report = cleanup.drain(self.settings)

        self.assertEqual((report["processed"], report["done"]), (1, 1))
        self.assertFalse(path.exists())
        self.assertNotIn(str(path), {entry["path"] for entry in worktree.list_worktrees(self.repo)})
        self.assertFalse(worktree.branch_exists(self.repo, "agent/ops/demo"))
        self.assertIn("worktree removed", report["items"][0]["detail"])
        self.assertEqual(cleanup.pending(self.settings), [])
        self.assertEqual(cleanup.drain(self.settings)["processed"], 0)

    def test_dirty_worktree_is_refused_and_not_retried(self) -> None:
        path = self._worktree()
        (path / "scratch.txt").write_text("work in progress", encoding="utf-8")
        cleanup.request(self.settings, path, repo=self.repo, branch="agent/ops/demo", delete_branch=True)

        report = cleanup.drain(self.settings)

        self.assertEqual(report["refused"], 1)
        self.assertTrue(path.exists())
        self.assertTrue(worktree.branch_exists(self.repo, "agent/ops/demo"))
        self.assertIn("dirty worktree", report["items"][0]["detail"])
        # A refusal is sticky: the next tick must not hammer the same request.
        self.assertEqual(cleanup.drain(self.settings)["processed"], 0)
        # Asking again re-arms it.
        cleanup.request(self.settings, path, repo=self.repo, branch="agent/ops/demo")
        self.assertEqual(len(cleanup.pending(self.settings)), 1)

    def test_discard_dirty_removes_and_saves_a_patch(self) -> None:
        (self.repo / "tracked.txt").write_text("base\n", encoding="utf-8")
        for command in (
            ["git", "add", "tracked.txt"],
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-m", "base"],
        ):
            subprocess.run(command, cwd=self.repo, capture_output=True, text=True, check=True)
        path = self._worktree()
        (path / "tracked.txt").write_text("changed in progress\n", encoding="utf-8")
        (path / "scratch.txt").write_text("untracked work\n", encoding="utf-8")
        cleanup.request(
            self.settings,
            path,
            repo=self.repo,
            branch="agent/ops/demo",
            delete_branch=True,
            discard_dirty=True,
            by="ops",
        )
        # A re-request without the flag keeps the explicit discard opt-in.
        again = cleanup.request(self.settings, path, repo=self.repo, branch="agent/ops/demo")
        self.assertTrue(again["discard_dirty"])

        report = cleanup.drain(self.settings)

        self.assertEqual((report["processed"], report["done"]), (1, 1))
        self.assertFalse(path.exists())
        self.assertIn("dirty patch saved", report["items"][0]["detail"])
        patch = Path(cleanup.load(self.settings)[0]["patch"])
        self.assertTrue(patch.exists())
        self.assertEqual(patch.stat().st_mode & 0o777, 0o600)
        body = patch.read_text(encoding="utf-8")
        self.assertIn("changed in progress", body)
        self.assertIn("scratch.txt", body)
        self.assertIn("untracked work", body)

    def test_moved_tip_keeps_the_branch(self) -> None:
        path = self._worktree()
        tip = subprocess.run(
            ["git", "-C", str(self.repo), "rev-parse", "agent/ops/demo"], capture_output=True, text=True
        ).stdout.strip()
        (path / "later.txt").write_text("landed after the request", encoding="utf-8")
        for command in (["git", "add", "later.txt"], ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-m", "later"]):
            subprocess.run(command, cwd=path, capture_output=True, text=True, check=True)
        cleanup.request(
            self.settings,
            path,
            repo=self.repo,
            branch="agent/ops/demo",
            delete_branch=True,
            expect_tip=tip,
        )

        report = cleanup.drain(self.settings)

        self.assertEqual(report["done"], 1)
        self.assertFalse(path.exists())
        self.assertTrue(worktree.branch_exists(self.repo, "agent/ops/demo"))
        self.assertIn("tip moved", report["items"][0]["detail"])

    def test_unmerged_branch_is_kept_without_an_expect_tip(self) -> None:
        path = self._worktree()
        (path / "only-here.txt").write_text("unlanded", encoding="utf-8")
        for command in (["git", "add", "only-here.txt"], ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-m", "unlanded"]):
            subprocess.run(command, cwd=path, capture_output=True, text=True, check=True)
        cleanup.request(self.settings, path, repo=self.repo, branch="agent/ops/demo", delete_branch=True)

        report = cleanup.drain(self.settings)

        self.assertEqual(report["done"], 1)
        self.assertFalse(path.exists())
        self.assertTrue(worktree.branch_exists(self.repo, "agent/ops/demo"))
        self.assertIn("not merged", report["items"][0]["detail"])

    def test_main_working_tree_is_refused(self) -> None:
        cleanup.request(self.settings, self.repo, repo=self.repo, branch="main", delete_branch=True)

        report = cleanup.drain(self.settings)

        self.assertEqual(report["refused"], 1)
        self.assertTrue(self.repo.exists())
        self.assertTrue(worktree.branch_exists(self.repo, "main"))

    def test_request_coalesces_while_queued(self) -> None:
        path = self._worktree()
        first = cleanup.request(self.settings, path, repo=self.repo, branch="agent/ops/demo")
        second = cleanup.request(self.settings, path, repo=self.repo, branch="agent/ops/demo")

        self.assertEqual(first["request_file"], second["request_file"])
        self.assertEqual(len(cleanup.load(self.settings)), 1)

    def test_sandbox_block_detection(self) -> None:
        self.assertTrue(
            cleanup.sandbox_blocked(
                "error: failed to delete '/x/.git/worktrees/si-005': Read-only file system"
            )
        )
        self.assertTrue(cleanup.sandbox_blocked("error: failed to delete '/x/wt': Device or resource busy"))
        self.assertFalse(cleanup.sandbox_blocked("fatal: not a git repository"))

    def test_supervisor_drains_the_queue_between_ticks(self) -> None:
        path = self._worktree()
        cleanup.request(self.settings, path, repo=self.repo, branch="agent/ops/demo", delete_branch=True)
        conn = db.connect(self.home / "agents.sqlite")
        try:
            db.init_db(conn)
            supervisor = Supervisor.__new__(Supervisor)
            supervisor.settings = self.settings
            supervisor._worktree_drain_at = 0.0

            report = supervisor._drain_worktree_requests(conn)

            self.assertIsNotNone(report)
            self.assertEqual(report["done"], 1)
            self.assertFalse(path.exists())
            action = conn.execute(
                "SELECT COUNT(*) FROM audit WHERE action = 'worktree.request.drain'"
            ).fetchone()[0]
            self.assertEqual(action, 1)
            # Throttled: the next tick inside the window does nothing.
            self.assertIsNone(supervisor._drain_worktree_requests(conn))
        finally:
            conn.close()

    def test_cli_request_and_requests_round_trip(self) -> None:
        path = self._worktree()
        org_path = self.home / "system" / "config" / "org.json"
        org_path.parent.mkdir(parents=True, exist_ok=True)
        org_path.write_text(
            json.dumps({"agents": {"main": {"role": "Chief of Staff"}}, "projects": {}, "schedules": []}),
            encoding="utf-8",
        )

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(
                [
                    "--home",
                    str(self.home),
                    "worktree",
                    "request",
                    "--path",
                    str(path),
                    "--repo",
                    str(self.repo),
                    "--branch",
                    "agent/ops/demo",
                    "--delete-branch",
                    "--by",
                    "ops",
                    "--json",
                ]
            )
        self.assertEqual(code, 0)
        queued = json.loads(out.getvalue())
        self.assertEqual(queued["status"], "queued")
        self.assertEqual(queued["requested_by"], "ops")

        listing = io.StringIO()
        with contextlib.redirect_stdout(listing):
            self.assertEqual(
                cli.main(["--home", str(self.home), "worktree", "requests", "--json"]), 0
            )
        items = json.loads(listing.getvalue())
        self.assertEqual([item["status"] for item in items], ["queued"])
        self.assertTrue(items[0]["delete_branch"])


class CliModuleWiringTests(unittest.TestCase):
    def test_brief_get_unknown_key_is_an_error_not_a_missing_import(self) -> None:
        # A merge once dropped `briefs as briefs_store` from cli's import line;
        # `agentsctl brief get` then raised AttributeError instead of a clean
        # "unknown brief". No test exercised the handler, so add one.
        self.assertTrue(hasattr(cli, "briefs_store"))
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = cli.main(["brief", "get", "definitely-not-a-brief"])
        self.assertEqual(code, 2)
        self.assertIn("unknown brief", err.getvalue())


class FakeAcpSession:
    """Minimal AcpSession stand-in: no process, just lifecycle bookkeeping."""

    def __init__(self, **kwargs):
        self.argv = list(kwargs["argv"])
        self.cwd = kwargs["cwd"]
        self.on_event = kwargs["on_event"]
        self.append_log = kwargs.get("append_log", False)
        self.started = False
        self.closed = False
        self.initialized = 0
        self.discarded = 0

    def start(self) -> None:
        self.started = True

    def initialize(self) -> dict:
        self.initialized += 1
        return {}

    def is_alive(self) -> bool:
        return self.started and not self.closed

    def close(self) -> None:
        self.closed = True

    def discard_pending_events(self) -> None:
        self.discarded += 1


class RunFinishTests(OrgTestCase):
    """The run-finish block must move the message out of 'claimed' and run side effects."""

    def _run(self, result: AgentResult, *, error: str | None = None, session_id: str | None = None, settings=None, sender: str | None = None, execution=None, during_execute=None, message_type: str | None = None, message_id: str | None = None):
        settings = settings or self.settings
        extra = {"from": sender} if sender else {}
        if message_type:
            extra["type"] = message_type
        message_id = message_id or self.enqueue(**extra)
        if session_id:
            self.conn.execute(
                "UPDATE messages SET session_id = ? WHERE id = ?", (session_id, message_id)
            )
        inbox.claim(self.conn, "main", 600)
        message = self.message_row(message_id)
        execution = execution or runner.ExecResult(
            exit_code=0, last_text="", usage={}, timed_out=False, error=error
        )

        def fake_execute(**kwargs):
            kwargs["usage_path"].write_text("{}", encoding="utf-8")
            kwargs["transcript_path"].write_text("", encoding="utf-8")
            kwargs["log_path"].write_text("", encoding="utf-8")
            kwargs["usage_path"].parent.joinpath("result.json").write_text(
                json.dumps(result.to_dict()), encoding="utf-8"
            )
            if during_execute is not None:
                during_execute(message_id)
            return execution

        with mock.patch.object(runner, "_execute_job", side_effect=fake_execute), mock.patch.object(
            runner, "_journal"
        ) as journal, mock.patch.object(runner, "_persist_memories") as memories, mock.patch.object(
            runner, "_enqueue_actions"
        ) as actions:
            outcome = runner.run_message(
                conn=self.conn,
                settings=settings,
                org=self.org,
                message=message,
                mailbox=self.mailbox,
            )
        return outcome, self.message_row(message_id), journal, memories, actions

    def test_needs_input_releases_the_claim(self) -> None:
        outcome, row, journal, memories, actions = self._run(
            AgentResult(status="needs_input", summary="need a decision", questions=["which?"])
        )
        self.assertEqual(outcome.message_state, "needs_input")
        self.assertEqual(row["state"], "needs_input")
        self.assertIsNone(row["lease_until"])
        journal.assert_called_once()
        memories.assert_called_once()
        actions.assert_called_once()

    def test_report_run_lands_in_user_review_and_is_not_rerun(self) -> None:
        outcome, row, journal, memories, actions = self._run(
            AgentResult(status="done", summary="report ready"), message_type="report"
        )
        self.assertEqual(outcome.message_state, "user_review")
        self.assertEqual(row["state"], "user_review")
        self.assertIsNone(row["lease_until"])
        journal.assert_called_once()
        memories.assert_called_once()
        actions.assert_called_once()
        # Terminal: the report itself is never claimable again, so it is never
        # re-run. Assert on this message, not the whole inbox: the run-finish
        # sweep legitimately enqueues supervisor work (retroactive deviation
        # reviews), and that must not be mistaken for a re-run of the report.
        self.assertIsNone(
            self.conn.execute(
                "SELECT 1 FROM messages WHERE id = ? AND state = 'queued'", (row["id"],)
            ).fetchone()
        )
        claimed = inbox.claim(self.conn, "main", 600)
        self.assertNotEqual(claimed["id"] if claimed is not None else None, row["id"])

    def test_question_run_lands_in_user_answer_with_dedicated_answer(self) -> None:
        outcome, row, *_ = self._run(
            AgentResult(
                status="done",
                summary="answered the question",
                answer={"body": "The answer is 42.", "format": "text"},
            ),
            message_type="question",
        )
        self.assertEqual(outcome.message_state, "user_answer")
        self.assertEqual(row["state"], "user_answer")
        self.assertEqual(outcome.result.answer["body"], "The answer is 42.")
        stored = self.conn.execute(
            "SELECT result_json FROM runs WHERE message_id = ?", (row["id"],)
        ).fetchone()
        self.assertEqual(json.loads(stored["result_json"])["answer"]["body"], "The answer is 42.")

    def test_question_done_without_answer_is_rejected(self) -> None:
        outcome, _row, *_ = self._run(
            AgentResult(status="done", summary="answered without a field"),
            message_type="question",
        )
        self.assertEqual(outcome.result.status, "failed")
        self.assertIn("answer is required", outcome.result.summary)

    def test_task_with_implied_question_answer_lands_in_user_answer(self) -> None:
        outcome, row, *_ = self._run(
            AgentResult(
                status="done",
                summary="did the task and answered the implied question",
                answer={"body": "Yes, it is safe to retry."},
            )
        )
        self.assertEqual(outcome.message_state, "user_answer")
        self.assertEqual(row["state"], "user_answer")

    def test_user_answer_email_is_distinct_and_sent_once(self) -> None:
        settings = self._email_settings()
        outcome, row, *_ = self._run(
            AgentResult(
                status="done",
                summary="answered the question",
                answer={"body": "The answer is 42."},
            ),
            settings=settings,
            message_type="question",
        )
        self.assertEqual(row["state"], "user_answer")
        out = self.conn.execute(
            "SELECT idempotency_key, subject, body FROM outbox"
        ).fetchall()
        self.assertEqual(
            [item["idempotency_key"] for item in out], [f"notify:{row['id']}:user_answer"]
        )
        self.assertTrue(out[0]["subject"].startswith(f"[ANSWER] {row['id']} "))
        self.assertIn("status: user_answer", out[0]["body"])
        self.assertIn("The answer is 42.", out[0]["body"])
        self.assertIn("Mark it read", out[0]["body"])
        runner._queue_email(
            self.conn, settings, self.org, self.agent, row,
            outcome.result, "user_answer", None, "run_b",
        )
        keys = [item["idempotency_key"] for item in self.conn.execute("SELECT idempotency_key FROM outbox")]
        self.assertEqual(keys, [f"notify:{row['id']}:user_answer"])
        self.assertFalse(any(key.endswith(":done") for key in keys))

    def test_task_run_still_lands_in_done(self) -> None:
        outcome, row, *_ = self._run(AgentResult(status="done", summary="ok"))
        self.assertEqual(outcome.message_state, "done")
        self.assertEqual(row["state"], "done")

    def test_refused_action_is_persisted_in_stored_result_and_run_row(self) -> None:
        message_id = self.enqueue(type="report", **{"from": "reviewer"})
        inbox.claim(self.conn, "main", 600)
        message = self.message_row(message_id)
        result = AgentResult.from_dict(
            {
                "status": "done",
                "summary": "report ready",
                "next_actions": [
                    {"to": "main", "type": "task", "subject": "quasar leak", "body": "a"},
                    {"to": "main", "type": "task", "subject": "zephyr drift", "body": "b"},
                ],
            }
        )

        def fake_execute(**kwargs):
            kwargs["usage_path"].write_text("{}", encoding="utf-8")
            kwargs["transcript_path"].write_text("", encoding="utf-8")
            kwargs["log_path"].write_text("", encoding="utf-8")
            kwargs["usage_path"].parent.joinpath("result.json").write_text(
                json.dumps(result.to_dict()), encoding="utf-8"
            )
            return runner.ExecResult(
                exit_code=0, last_text="", usage={}, timed_out=False, error=None
            )

        with mock.patch.object(runner, "_execute_job", side_effect=fake_execute), \
            mock.patch.object(runner, "_journal"), \
            mock.patch.object(runner, "_persist_memories"), \
            mock.patch.object(runner, "_queue_email"), \
            mock.patch.object(runner, "preflight_cli_binary", return_value="/bin/true"), \
            mock.patch.object(
                runner.chain_guard,
                "policy",
                return_value={
                    "enabled": True,
                    "max_depth": 6,
                    "max_tasks_from_report": 1,
                    "exempt_types": ("question",),
                },
            ):
            outcome = runner.run_message(
                conn=self.conn,
                settings=self.settings,
                org=self.org,
                message=message,
                mailbox=self.mailbox,
            )
        stored_file = json.loads(
            (self.settings.out_dir / outcome.run_id / "result.json").read_text(encoding="utf-8")
        )
        run_row = self.conn.execute(
            "SELECT result_json FROM runs WHERE id = ?", (outcome.run_id,)
        ).fetchone()
        stored_row = json.loads(run_row["result_json"])
        for stored in (stored_file, stored_row):
            self.assertIn("FAILED DELEGATIONS", stored["summary"])
            self.assertEqual(len(stored["delegation_failures"]), 1)
            self.assertEqual(
                stored["delegation_failures"][0]["reason"], "report_fanout"
            )
            self.assertEqual(
                stored["delegation_failures"][0]["subject"], "zephyr drift"
            )

    def test_user_review_email_is_distinct_and_sent_once(self) -> None:
        settings = self._email_settings()
        outcome, row, *_ = self._run(
            AgentResult(status="done", summary="report ready"),
            settings=settings,
            message_type="report",
        )
        self.assertEqual(row["state"], "user_review")
        out = self.conn.execute(
            "SELECT idempotency_key, subject, body FROM outbox"
        ).fetchall()
        self.assertEqual([item["idempotency_key"] for item in out], [f"notify:{row['id']}:user_review"])
        self.assertTrue(out[0]["subject"].startswith(f"[REVIEW] {row['id']} "))
        self.assertIn("status: user_review", out[0]["body"])
        self.assertIn("no reply needed", out[0]["body"])
        # A retry/follow-up in the same thread must not re-mail, and the plain
        # completion notification must never fire for a user_review item.
        runner._queue_email(
            self.conn, settings, self.org, self.agent, row,
            AgentResult(status="done", summary="again"), "user_review", None, "run_b",
        )
        keys = [item["idempotency_key"] for item in self.conn.execute("SELECT idempotency_key FROM outbox")]
        self.assertEqual(keys, [f"notify:{row['id']}:user_review"])
        self.assertFalse(any(key.endswith(":done") for key in keys))

    def test_cli_acknowledge_is_idempotent(self) -> None:
        reviewed = self.enqueue(subject="a report", type="report")
        queued = self.enqueue(subject="still queued")
        inbox.set_state(self.conn, reviewed, "user_review", mailbox=self.mailbox)
        finished = "2026-12-24T10:00:00Z"
        self.conn.execute(
            "UPDATE messages SET completed_at = ? WHERE id = ?", (finished, reviewed)
        )
        args = argparse.Namespace(home=str(self.home), ids=[reviewed, reviewed])
        self.assertEqual(cli.cmd_acknowledge(args), 0)
        self.assertEqual(self.message_row(reviewed)["state"], "done")
        self.assertEqual(self.message_row(reviewed)["completed_at"], finished)
        self.assertEqual(self.message_row(queued)["state"], "queued")
        audit = self.conn.execute(
            "SELECT COUNT(*) AS n FROM audit WHERE action = 'message.reviewed'"
        ).fetchone()["n"]
        self.assertEqual(audit, 1)
        # Re-running is a no-op success: the row stays done, no second audit row.
        self.assertEqual(cli.cmd_acknowledge(args), 0)
        self.assertEqual(self.message_row(reviewed)["state"], "done")
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) AS n FROM audit WHERE action = 'message.reviewed'"
            ).fetchone()["n"],
            1,
        )

    def test_cli_acknowledge_marks_answer_read_idempotently(self) -> None:
        answered = self.enqueue(subject="a question", type="question")
        inbox.set_state(self.conn, answered, "user_answer", mailbox=self.mailbox)
        finished = "2026-12-24T11:00:00Z"
        self.conn.execute(
            "UPDATE messages SET completed_at = ? WHERE id = ?", (finished, answered)
        )
        args = argparse.Namespace(home=str(self.home), ids=[answered, answered])
        self.assertEqual(cli.cmd_acknowledge(args), 0)
        self.assertEqual(self.message_row(answered)["state"], "done")
        self.assertEqual(self.message_row(answered)["completed_at"], finished)
        audit = self.conn.execute(
            "SELECT COUNT(*) AS n FROM audit WHERE action = 'message.answer_read'"
        ).fetchone()["n"]
        self.assertEqual(audit, 1)
        self.assertEqual(cli.cmd_acknowledge(args), 0)
        self.assertEqual(self.message_row(answered)["state"], "done")
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) AS n FROM audit WHERE action = 'message.answer_read'"
            ).fetchone()["n"],
            1,
        )

    def test_requeued_message_is_not_overwritten_by_run_finish(self) -> None:
        def requeue(message_id: str) -> None:
            # Simulate resolve_waiting/retry moving the parent back to queued
            # while the run that was finishing still holds the old row.
            self.conn.execute(
                "UPDATE messages SET state = 'queued', lease_until = NULL, claimed_at = NULL"
                " WHERE id = ?",
                (message_id,),
            )
            self.conn.commit()

        outcome, row, journal, memories, actions = self._run(
            AgentResult(status="done", summary="ok"), during_execute=requeue
        )
        self.assertEqual(outcome.message_state, "queued")
        self.assertEqual(row["state"], "queued")

    def test_failed_run_is_requeued_or_dead_lettered(self) -> None:
        outcome, row, journal, memories, actions = self._run(
            AgentResult(status="failed", summary="boom"), error="boom"
        )
        self.assertIn(outcome.message_state, {"queued", "dead"})
        self.assertEqual(row["state"], outcome.message_state)
        journal.assert_called_once()
        memories.assert_not_called()
        actions.assert_not_called()

    def test_thinking_400_event_forces_a_fresh_retry(self) -> None:
        # The provider 400 is only in the run's session.error event, so
        # resume_after_failure cannot see it in execution.error; the call site
        # must pass the event-based verdict or the retry resumes the session
        # the provider just rejected.
        with mock.patch.object(
            runner, "last_attempt_thinking_400", return_value=True
        ), mock.patch.object(
            runner, "resume_after_failure", wraps=runner.resume_after_failure
        ) as policy:
            outcome, row, *_ = self._run(
                AgentResult(status="failed", summary="boom"),
                error="copilot exited with code 1: log tail",
            )
        self.assertEqual(policy.call_args.kwargs, {"thinking_400": True})
        self.assertEqual(outcome.message_state, "queued")
        self.assertIsNone(row["session_id"])
        actions = {
            json.loads(row["detail_json"])["action"]
            for row in self.conn.execute(
                "SELECT detail_json FROM audit WHERE action = 'run.retry_resume'"
            )
        }
        self.assertNotIn("resume", actions)

    def test_replay_error_clears_session_and_requeues_without_backoff(self) -> None:
        outcome, row, journal, memories, actions = self._run(
            AgentResult(status="failed", summary="boom"),
            error="400 content[].thinking must be passed back",
            session_id="sess_old",
        )
        self.assertEqual(outcome.message_state, "queued")
        self.assertEqual(row["state"], "queued")
        self.assertIsNone(row["session_id"])
        self.assertLessEqual(row["not_before"], db.iso_shift(5))
        audit = self.conn.execute(
            "SELECT action FROM audit WHERE action = 'session.reset'"
        ).fetchone()
        self.assertIsNotNone(audit)
        journal.assert_called_once()
        memories.assert_not_called()
        actions.assert_not_called()

    def test_fresh_rebuild_replays_the_prior_attempt_history(self) -> None:
        # A session.reset nulls messages.session_id, so the retry rebuilds a
        # fresh session. The stored turns of the failed attempt are replayed
        # (with old tool payloads stubbed) instead of the agent starting from
        # nothing (SI-037).
        message_id = self.enqueue()
        prior_run = "run_si037_prior"
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, started_at) VALUES (?, ?, 'main', ?)",
            (prior_run, message_id, "2026-12-10T00:00:00Z"),
        )
        for seq, event in enumerate(_twenty_turn_history(), start=1):
            self.conn.execute(
                "INSERT INTO events(run_id, seq, ts, type, payload) VALUES (?, ?, ?, ?, ?)",
                (
                    prior_run,
                    seq,
                    "2026-12-10T00:00:00Z",
                    event["type"],
                    json.dumps(event),
                ),
            )
        self.conn.commit()
        inbox.claim(self.conn, "main", 600)
        message = self.message_row(message_id)
        self.assertIsNone(message["session_id"])

        captured: dict = {}

        def fake_execute(**kwargs):
            captured["prompt"] = kwargs["prompt"]
            captured["argv"] = kwargs["argv"]
            kwargs["usage_path"].write_text("{}", encoding="utf-8")
            kwargs["transcript_path"].write_text("", encoding="utf-8")
            kwargs["log_path"].write_text("", encoding="utf-8")
            kwargs["usage_path"].parent.joinpath("result.json").write_text(
                json.dumps(AgentResult(status="done", summary="ok").to_dict()),
                encoding="utf-8",
            )
            return runner.ExecResult(exit_code=0, last_text="", usage={}, timed_out=False, error=None)

        with mock.patch.object(runner, "_execute_job", side_effect=fake_execute), mock.patch.object(
            runner, "_journal"
        ), mock.patch.object(runner, "_persist_memories"), mock.patch.object(
            runner, "_enqueue_actions"
        ):
            runner.run_message(
                conn=self.conn,
                settings=self.settings,
                org=self.org,
                message=message,
                mailbox=self.mailbox,
            )

        prompt = captured["prompt"]
        self.assertNotIn("--resume", captured["argv"])
        self.assertIn("# Prior turns (compacted)", prompt)
        self.assertIn("first user message", prompt)
        self.assertIn("turn 19 reply", prompt)
        self.assertIn("[tool result elided: bash call c0,", prompt)
        self.assertEqual(10, prompt.count("[tool result elided: bash call"))
        self.assertEqual(10 * 400, prompt.count("tool output line\n"))

    def test_thinking_400_event_clears_session_before_the_retry(self) -> None:
        # A run that dies on the provider's thinking-block 400 exits 1 with a log
        # tail for an error; the provider message exists only in the final
        # session.error event. The retry after it must start a fresh session
        # instead of resuming the one the provider just rejected.
        message_id = self.enqueue()
        self.conn.execute(
            "UPDATE messages SET session_id = 'sess_poisoned' WHERE id = ?", (message_id,)
        )
        inbox.claim(self.conn, "main", 600)
        message = self.message_row(message_id)
        real_finish = runner._finish_run

        def finish(*args, **kwargs):
            run_id = args[2]
            self.conn.execute(
                "INSERT INTO events(run_id, seq, ts, type, payload) VALUES (?, 1, ?, 'session.error', ?)",
                (
                    run_id,
                    db.iso(),
                    json.dumps(
                        {
                            "type": "session.error",
                            "data": {
                                "message": "400 The `content[].thinking` in the thinking mode"
                                " must be passed back to the API."
                            },
                        }
                    ),
                ),
            )
            self.conn.commit()
            return real_finish(*args, **kwargs)

        def fake_execute(**kwargs):
            kwargs["usage_path"].write_text("{}", encoding="utf-8")
            kwargs["transcript_path"].write_text("", encoding="utf-8")
            kwargs["log_path"].write_text("", encoding="utf-8")
            kwargs["usage_path"].parent.joinpath("result.json").write_text(
                json.dumps(AgentResult(status="failed", summary="incomplete").to_dict()),
                encoding="utf-8",
            )
            return runner.ExecResult(
                exit_code=1,
                last_text="",
                usage={},
                timed_out=False,
                error="copilot exited with code 1: [agentsctl] stdout mirror truncated at 524288 bytes",
            )

        with mock.patch.object(runner, "_execute_job", side_effect=fake_execute), mock.patch.object(
            runner, "_finish_run", side_effect=finish
        ), mock.patch.object(runner, "_journal"), mock.patch.object(
            runner, "_enqueue_actions"
        ):
            outcome = runner.run_message(
                conn=self.conn,
                settings=self.settings,
                org=self.org,
                message=message,
                mailbox=self.mailbox,
            )
        row = self.message_row(message_id)
        self.assertEqual(row["state"], "queued")
        self.assertIsNone(row["session_id"])
        self.assertLessEqual(row["not_before"], db.iso_shift(5))
        self.assertIsNotNone(
            self.conn.execute("SELECT 1 FROM audit WHERE action = 'session.reset'").fetchone()
        )
        # The message error names the cause instead of replaying the JSON tail,
        # and the audit row keeps that tail plus the discarded attempt's cost so
        # the retry tax is measurable per tick.
        self.assertEqual(
            row["last_error"],
            "provider 400: thinking blocks were not passed back"
            "; cleared session; retrying fresh",
        )
        detail = json.loads(
            self.conn.execute(
                "SELECT detail_json FROM audit WHERE action = 'session.reset' AND target = ?",
                (message_id,),
            ).fetchone()["detail_json"]
        )
        self.assertEqual(detail["reason"], "provider 400: thinking blocks were not passed back")
        self.assertEqual(detail["run_id"], outcome.run_id)
        self.assertTrue(detail["started_at"])
        self.assertIsInstance(detail["duration_ms"], int)
        self.assertGreaterEqual(detail["duration_ms"], 0)
        self.assertIn("stdout mirror truncated", detail["tail"])
        self.assertNotIn("thinking blocks were not passed back", detail["tail"])

    def test_thinking_400_grants_exactly_one_recovery(self) -> None:
        # A recorded 400 payload buys one fresh-session retry and one
        # run.thinking_recovery audit row; the retry dying the same way
        # dead-letters instead of granting a second recovery.
        message_id = self.enqueue()
        self.conn.execute(
            "UPDATE messages SET session_id = 'sess_poisoned' WHERE id = ?", (message_id,)
        )
        self.conn.commit()

        def insert_payload(_message_id: str) -> None:
            self._insert_run_event(
                _message_id,
                {
                    "type": "session.error",
                    "data": {
                        "message": "400 The `content[].thinking` in the thinking mode"
                        " must be passed back to the API.",
                        "statusCode": 400,
                    },
                },
            )

        def run_attempt():
            return self._run(
                AgentResult(status="failed", summary="boom"),
                error="copilot exited with code 1: log tail",
                during_execute=insert_payload,
                message_id=message_id,
            )

        outcome, row, *_ = run_attempt()
        self.assertEqual(row["state"], "queued")
        self.assertIsNone(row["session_id"])
        recovery = [
            json.loads(item["detail_json"])
            for item in self.conn.execute(
                "SELECT detail_json FROM audit WHERE action = 'run.thinking_recovery'"
            )
        ]
        self.assertEqual(len(recovery), 1)
        self.assertEqual(recovery[0]["message_id"], message_id)
        self.assertEqual(recovery[0]["action"], "fresh_retry")
        self.assertEqual(recovery[0]["attempt"], 1)
        self.assertIn("must be passed back", recovery[0]["payload"])

        outcome, row, *_ = run_attempt()
        self.assertEqual(row["state"], "dead")
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) AS n FROM audit WHERE action = 'run.thinking_recovery'"
            ).fetchone()["n"],
            1,
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) AS n FROM audit"
                " WHERE action = 'run.thinking_recovery_exhausted'"
            ).fetchone()["n"],
            1,
        )

    def _insert_run_event(self, message_id: str, event: dict) -> None:
        run = self.conn.execute(
            "SELECT id FROM runs WHERE message_id = ? ORDER BY started_at DESC LIMIT 1",
            (message_id,),
        ).fetchone()
        self.conn.execute(
            "INSERT INTO events(run_id, seq, ts, type, payload) VALUES (?, 1, ?, ?, ?)",
            (run["id"], db.iso(), event["type"], json.dumps(event)),
        )
        self.conn.commit()

    def test_failed_run_error_names_the_provider_failure(self) -> None:
        # The stored error is a log tail; the provider message lives in events.
        # A dead row must name it so a 400 death is countable in one query.
        message = (
            "400 The `content[].thinking` in the thinking mode must be passed back to the API."
        )
        outcome, *_ = self._run(
            AgentResult(status="failed", summary="boom"),
            error="copilot exited with code 1: log tail",
            during_execute=lambda message_id: self._insert_run_event(
                message_id,
                {"type": "session.error", "data": {"message": message, "statusCode": 400}},
            ),
        )
        stored = self.conn.execute(
            "SELECT error FROM runs WHERE id = ?", (outcome.run_id,)
        ).fetchone()["error"]
        self.assertTrue(
            stored.startswith("copilot exited with code 1: log tail | session.error: 400 ")
        )
        self.assertIn("must be passed back", stored)
        self.assertEqual(metrics.classify_error(stored), "thinking_400")

    def test_completed_run_keeps_its_error_free_of_session_events(self) -> None:
        # A recovered session.error says nothing about how a completed run ended.
        outcome, *_ = self._run(
            AgentResult(status="done", summary="ok"),
            during_execute=lambda message_id: self._insert_run_event(
                message_id,
                {"type": "session.error", "data": {"message": "400 must be passed back"}},
            ),
        )
        stored = self.conn.execute(
            "SELECT status, error FROM runs WHERE id = ?", (outcome.run_id,)
        ).fetchone()
        self.assertEqual(stored["status"], "completed")
        self.assertIsNone(stored["error"])

    def test_model_call_failure_is_stored_when_no_session_error_exists(self) -> None:
        outcome, *_ = self._run(
            AgentResult(status="failed", summary="boom"),
            error="copilot exited with code 1: log tail",
            during_execute=lambda message_id: self._insert_run_event(
                message_id,
                {
                    "type": "model.call_failure",
                    "data": {
                        "statusCode": 400,
                        "errorMessage": json.dumps(
                            {
                                "type": "invalid_request_error",
                                "message": "The `content[].thinking` in the thinking mode"
                                " must be passed back to the API.",
                            }
                        ),
                    },
                },
            ),
        )
        stored = self.conn.execute(
            "SELECT error FROM runs WHERE id = ?", (outcome.run_id,)
        ).fetchone()["error"]
        self.assertIn("| model.call_failure: 400 The `content[].thinking`", stored)

    def test_loop_error_clears_session_and_requeues_fresh(self) -> None:
        outcome, row, journal, memories, actions = self._run(
            AgentResult(status="failed", summary="loop"),
            error="repeated tool call loop: bash x8: git show ...",
            session_id="sess_loop",
        )
        self.assertEqual(outcome.message_state, "queued")
        self.assertEqual(row["state"], "queued")
        self.assertIsNone(row["session_id"])
        audit = self.conn.execute(
            "SELECT detail_json FROM audit WHERE action = 'session.reset'"
        ).fetchone()
        self.assertIsNotNone(audit)
        self.assertIn("runaway tool loop", audit["detail_json"])
        journal.assert_called_once()
        memories.assert_not_called()
        actions.assert_not_called()

    def test_loop_error_survives_sigterm_and_clears_session(self) -> None:
        """A guard kill exits -15; the loop reason must win so the retry resets."""
        execution = runner.ExecResult(
            exit_code=-15,
            last_text="",
            usage={},
            timed_out=False,
            error="repeated tool call loop: bash x3: python3 - <<EOF",
        )
        outcome, row, journal, memories, actions = self._run(
            AgentResult(status="done", summary="claimed success"),
            session_id="sess_loop",
            execution=execution,
        )
        self.assertEqual(outcome.status, "failed")
        self.assertIn("repeated tool call loop", outcome.error or "")
        self.assertEqual(outcome.message_state, "queued")
        self.assertIsNone(row["session_id"])
        audit = self.conn.execute(
            "SELECT detail_json FROM audit WHERE action = 'session.reset'"
        ).fetchone()
        self.assertIsNotNone(audit)
        self.assertIn("runaway tool loop", audit["detail_json"])
        journal.assert_called_once()
        memories.assert_not_called()
        actions.assert_not_called()

    def test_disposed_session_is_not_resumed_again(self) -> None:
        execution = runner.ExecResult(
            exit_code=-15,
            last_text="",
            usage={},
            timed_out=False,
            error="Cannot invoke native session after disposal has started",
        )
        outcome, row, _, _, _ = self._run(
            AgentResult(status="failed", summary="boom"),
            session_id="sess_dead",
            execution=execution,
        )
        self.assertEqual(outcome.message_state, "queued")
        self.assertIsNone(row["session_id"])

    def test_failed_spawn_leaves_session_unset_and_retry_is_fresh(self) -> None:
        subject = 'Fix red tests on PR #249 (id="follow" missing)'
        message_id = self.enqueue(subject=subject)
        inbox.claim(self.conn, "main", 600)
        message = self.message_row(message_id)
        captured: list[list[str]] = []

        def fail_spawn(**kwargs):
            captured.append(list(kwargs["argv"]))
            kwargs["log_path"].write_text(
                'copilot: Session name must not contain double quotes.\n', encoding="utf-8"
            )
            return runner.ExecResult(
                exit_code=1,
                last_text="",
                usage={},
                timed_out=False,
                error="copilot exited with code 1",
                spawn_failed=True,
            )

        with mock.patch.object(runner, "_execute_job", side_effect=fail_spawn):
            outcome = runner.run_message(
                conn=self.conn,
                settings=self.settings,
                org=self.org,
                message=message,
                mailbox=self.mailbox,
            )
        self.assertEqual(outcome.status, "failed")
        self.assertIsNone(self.message_row(message_id)["session_id"])
        name = captured[0][captured[0].index("--name") + 1]
        self.assertNotIn('"', name)

        self.conn.execute(
            "UPDATE messages SET state = 'queued', not_before = NULL, lease_until = NULL,"
            " claimed_at = NULL WHERE id = ?",
            (message_id,),
        )
        inbox.claim(self.conn, "main", 600)

        def succeed(**kwargs):
            captured.append(list(kwargs["argv"]))
            if kwargs.get("on_start") is not None:
                kwargs["on_start"](object())
            kwargs["usage_path"].write_text("{}", encoding="utf-8")
            kwargs["transcript_path"].write_text("", encoding="utf-8")
            kwargs["log_path"].write_text("", encoding="utf-8")
            kwargs["usage_path"].parent.joinpath("result.json").write_text(
                json.dumps(AgentResult(status="done", summary="ok").to_dict()), encoding="utf-8"
            )
            return runner.ExecResult(exit_code=0, last_text="", usage={}, timed_out=False, error=None)

        with mock.patch.object(runner, "_execute_job", side_effect=succeed):
            retried = runner.run_message(
                conn=self.conn,
                settings=self.settings,
                org=self.org,
                message=self.message_row(message_id),
                mailbox=self.mailbox,
            )
        self.assertEqual(retried.status, "done")
        self.assertNotIn("--resume", captured[1])
        self.assertEqual(captured[1][captured[1].index("--session-id") + 1], self.message_row(message_id)["session_id"])
        self.assertIsNotNone(self.message_row(message_id)["session_id"])

    def test_resume_no_match_retries_with_session_id(self) -> None:
        message_id = self.enqueue(subject="resume me")
        self.conn.execute(
            "UPDATE messages SET session_id = 'gone-session' WHERE id = ?", (message_id,)
        )
        inbox.claim(self.conn, "main", 600)
        message = self.message_row(message_id)
        captured: list[list[str]] = []

        def fake_execute(**kwargs):
            captured.append(list(kwargs["argv"]))
            kwargs["usage_path"].write_text("{}", encoding="utf-8")
            kwargs["transcript_path"].write_text("", encoding="utf-8")
            if len(captured) == 1:
                marker = "No session, task, or name matched gone-session\n"
                kwargs["log_path"].write_text(marker, encoding="utf-8")
                return runner.ExecResult(
                    exit_code=1,
                    last_text="",
                    usage={},
                    timed_out=False,
                    error="copilot exited with code 1",
                    # Missing-session detection reads the child's stderr tail,
                    # not the run log (agents#533).
                    stderr_tail=marker,
                )
            kwargs["log_path"].write_text("", encoding="utf-8")
            kwargs["usage_path"].parent.joinpath("result.json").write_text(
                json.dumps(AgentResult(status="done", summary="recovered").to_dict()),
                encoding="utf-8",
            )
            return runner.ExecResult(exit_code=0, last_text="", usage={}, timed_out=False, error=None)

        with mock.patch.object(runner, "_execute_job", side_effect=fake_execute):
            outcome = runner.run_message(
                conn=self.conn,
                settings=self.settings,
                org=self.org,
                message=message,
                mailbox=self.mailbox,
            )
        self.assertEqual(outcome.status, "done")
        self.assertEqual(len(captured), 2)
        self.assertIn("--resume", captured[0])
        self.assertNotIn("--resume", captured[1])
        self.assertEqual(captured[1][captured[1].index("--session-id") + 1], "gone-session")

    def test_cancel_during_run_is_preserved(self) -> None:
        message_id = self.enqueue()
        inbox.claim(self.conn, "main", 600)
        message = self.message_row(message_id)
        execution = runner.ExecResult(exit_code=0, last_text="", usage={}, timed_out=False, error=None)

        def fake_execute(**kwargs):
            kwargs["usage_path"].write_text("{}", encoding="utf-8")
            kwargs["transcript_path"].write_text("", encoding="utf-8")
            kwargs["log_path"].write_text("", encoding="utf-8")
            kwargs["usage_path"].parent.joinpath("result.json").write_text(
                json.dumps(AgentResult(status="done", summary="finished").to_dict()), encoding="utf-8"
            )
            inbox.set_state(self.conn, message_id, "cancelled")
            return execution

        with mock.patch.object(runner, "_execute_job", side_effect=fake_execute), mock.patch.object(
            runner, "_journal"
        ), mock.patch.object(runner, "_persist_memories"), mock.patch.object(
            runner, "_enqueue_actions"
        ):
            outcome = runner.run_message(
                conn=self.conn,
                settings=self.settings,
                org=self.org,
                message=message,
                mailbox=self.mailbox,
            )
        self.assertEqual(outcome.message_state, "cancelled")
        self.assertEqual(self.message_row(message_id)["state"], "cancelled")

    def test_terminal_state_from_another_actor_is_not_retouched_or_reported(self) -> None:
        """A row finished elsewhere while the run is in flight must not be re-reported.

        Re-applying the same terminal state bumped updated_at, re-archived the
        inbox file and queued a second completion report for the run (agents#127).
        """
        message_id = self.enqueue()
        inbox.claim(self.conn, "main", 600)
        message = self.message_row(message_id)
        finished: dict[str, str] = {}
        settings = Settings(
            home=self.home,
            file_env={
                "AGENTS_SMTP_HOST": "smtp.gmail.com",
                "AGENTS_SMTP_USER": "agents@example.com",
                "AGENTS_SMTP_PASSWORD": "app-password",
                "AGENTS_EMAIL_FROM": "agents@example.com",
                "AGENTS_EMAIL_TO": "human@example.com",
            },
            env={},
        )
        execution = runner.ExecResult(exit_code=0, last_text="", usage={}, timed_out=False, error=None)

        def fake_execute(**kwargs):
            kwargs["usage_path"].write_text("{}", encoding="utf-8")
            kwargs["transcript_path"].write_text("", encoding="utf-8")
            kwargs["log_path"].write_text("", encoding="utf-8")
            kwargs["usage_path"].parent.joinpath("result.json").write_text(
                json.dumps(AgentResult(status="done", summary="late finish").to_dict()),
                encoding="utf-8",
            )
            # Another actor finishes the message while this run is in flight.
            inbox.set_state(self.conn, message_id, "done")
            finished["at"] = self.message_row(message_id)["updated_at"]
            return execution

        with mock.patch.object(runner, "_execute_job", side_effect=fake_execute), mock.patch.object(
            runner, "_journal"
        ), mock.patch.object(runner, "_persist_memories"), mock.patch.object(
            runner, "_enqueue_actions"
        ):
            outcome = runner.run_message(
                conn=self.conn,
                settings=settings,
                org=self.org,
                message=message,
                mailbox=self.mailbox,
            )
        self.assertEqual(outcome.message_state, "done")
        row = self.message_row(message_id)
        self.assertEqual(row["state"], "done")
        self.assertEqual(row["updated_at"], finished["at"])
        writes = self.conn.execute(
            "SELECT COUNT(*) AS n FROM audit WHERE action = 'message.done' AND target = ?",
            (message_id,),
        ).fetchone()["n"]
        self.assertEqual(writes, 1, "the finished row was re-written by the late run")
        reports = self.conn.execute(
            "SELECT COUNT(*) AS n FROM outbox WHERE agent_message_id = ?", (message_id,)
        ).fetchone()["n"]
        self.assertEqual(reports, 0, "a message finished elsewhere must not be reported twice")

    def test_dead_letter_emits_failed_notification(self) -> None:
        message_id = self.enqueue()
        self.conn.execute("UPDATE messages SET max_attempts = 1 WHERE id = ?", (message_id,))
        inbox.claim(self.conn, "main", 600)
        message = self.message_row(message_id)
        settings = Settings(
            home=self.home,
            file_env={
                "AGENTS_SMTP_HOST": "smtp.gmail.com",
                "AGENTS_SMTP_USER": "agents@example.com",
                "AGENTS_SMTP_PASSWORD": "app-password",
                "AGENTS_EMAIL_FROM": "agents@example.com",
                "AGENTS_EMAIL_TO": "human@example.com",
            },
            env={},
        )
        execution = runner.ExecResult(
            exit_code=1, last_text="", usage={}, timed_out=False, error="boom"
        )

        def fake_execute(**kwargs):
            kwargs["usage_path"].write_text("{}", encoding="utf-8")
            kwargs["transcript_path"].write_text("", encoding="utf-8")
            kwargs["log_path"].write_text("", encoding="utf-8")
            kwargs["usage_path"].parent.joinpath("result.json").write_text(
                json.dumps(AgentResult(status="failed", summary="boom").to_dict()), encoding="utf-8"
            )
            return execution

        with mock.patch.object(runner, "_execute_job", side_effect=fake_execute), mock.patch.object(
            runner, "_journal"
        ), mock.patch.object(runner, "_persist_memories"), mock.patch.object(
            runner, "_enqueue_actions"
        ):
            outcome = runner.run_message(
                conn=self.conn,
                settings=settings,
                org=self.org,
                message=message,
                mailbox=self.mailbox,
            )
        self.assertEqual(outcome.message_state, "dead")
        row = self.conn.execute(
            "SELECT subject, idempotency_key FROM outbox WHERE idempotency_key = ?",
            (f"notify:{message_id}:failed",),
        ).fetchone()
        self.assertIsNotNone(row)
        self.assertTrue(row["subject"].startswith("main: failed — "))

    def _email_settings(self) -> Settings:
        return Settings(
            home=self.home,
            file_env={
                "AGENTS_SMTP_HOST": "smtp.gmail.com",
                "AGENTS_SMTP_USER": "agents@example.com",
                "AGENTS_SMTP_PASSWORD": "app-password",
                "AGENTS_EMAIL_FROM": "agents@example.com",
                "AGENTS_EMAIL_TO": "human@example.com",
            },
            env={},
        )

    def test_done_human_task_emits_done_notification(self) -> None:
        outcome, row, _, _, _ = self._run(
            AgentResult(status="done", summary="finished the work", artifacts=[{"type": "pr", "url": "https://example/pr/1"}]),
            settings=self._email_settings(),
        )
        self.assertEqual(outcome.message_state, "done")
        self.assertEqual(row["state"], "done")
        out = self.conn.execute(
            "SELECT subject, body FROM outbox WHERE idempotency_key = ?",
            (f"notify:{row['id']}:done",),
        ).fetchone()
        self.assertIsNotNone(out)
        self.assertEqual(out["subject"], f"[DONE] {row['id']} do a thing")
        self.assertIn("status: done", out["body"])
        self.assertIn("https://example/pr/1", out["body"])

    def test_scheduled_done_task_does_not_email(self) -> None:
        self._run(AgentResult(status="done", summary="tick"), settings=self._email_settings(), sender="scheduler")
        count = self.conn.execute("SELECT COUNT(*) AS n FROM outbox").fetchone()["n"]
        self.assertEqual(count, 0)

    def test_reaped_dead_message_emits_failed_notification(self) -> None:
        message_id = self.enqueue()
        inbox.claim(self.conn, "main", 600)
        message = self.message_row(message_id)
        inbox.fail(self.conn, message, "lease expired: worker presumed dead", max_attempts=1)
        dead = self.message_row(message_id)
        runner.queue_dead_notification(self.conn, self._email_settings(), self.org, dead, dead["last_error"])
        out = self.conn.execute(
            "SELECT subject FROM outbox WHERE idempotency_key = ?",
            (f"notify:{message_id}:failed",),
        ).fetchone()
        self.assertIsNotNone(out)
        self.assertTrue(out["subject"].startswith("main: failed — "))

    def test_needs_input_question_is_emailed_once_per_thread(self) -> None:
        settings = self._email_settings()
        first = self.enqueue(subject="which database?")
        message = self.message_row(first)
        result = AgentResult(status="needs_input", summary="q", questions=["which?"])
        runner._queue_email(self.conn, settings, self.org, self.agent, message, result, "needs_input", None, "run_a")
        # A retry of the same message and a follow-up in the same thread must not re-ask.
        runner._queue_email(self.conn, settings, self.org, self.agent, message, result, "needs_input", None, "run_b")
        follow_up = self.enqueue(subject="re: which database?", root_id=message["root_id"])
        runner._queue_email(
            self.conn, settings, self.org, self.agent, self.message_row(follow_up), result,
            "needs_input", None, "run_c",
        )
        rows = self.conn.execute("SELECT idempotency_key FROM outbox").fetchall()
        self.assertEqual([row["idempotency_key"] for row in rows], [f"notify:{first}:needs_input"])

    def test_blocked_without_questions_is_mailed_for_review_not_answer(self) -> None:
        settings = self._email_settings()
        message_id = self.enqueue(subject="blocked on access")
        message = self.message_row(message_id)
        result = AgentResult(status="blocked", summary="no access to the repo", questions=[])
        runner._queue_email(
            self.conn, settings, self.org, self.agent, message, result, "needs_input", None, "run_a"
        )
        rows = self.conn.execute("SELECT idempotency_key, subject, body FROM outbox").fetchall()
        self.assertEqual([row["idempotency_key"] for row in rows], [f"notify:{message_id}:user_review"])
        self.assertTrue(rows[0]["subject"].startswith(f"[REVIEW] {message_id} "))
        self.assertIn("status: blocked", rows[0]["body"])
        # No question was asked, so the mail must not invite a reply that would
        # surface as an empty [ANSWER] in the thread.
        self.assertNotIn("Reply to this email with the decision", rows[0]["body"])
        # A retry of the same blocked run must not re-mail it.
        runner._queue_email(
            self.conn, settings, self.org, self.agent, message, result, "needs_input", None, "run_b"
        )
        self.assertEqual(len(self.conn.execute("SELECT id FROM outbox").fetchall()), 1)

    def test_blocked_with_questions_still_prompts_for_an_answer(self) -> None:
        settings = self._email_settings()
        message_id = self.enqueue(subject="blocked on access")
        message = self.message_row(message_id)
        result = AgentResult(status="blocked", summary="need a decision", questions=["which repo?"])
        runner._queue_email(
            self.conn, settings, self.org, self.agent, message, result, "needs_input", None, "run_a"
        )
        out = self.conn.execute("SELECT idempotency_key, body FROM outbox").fetchone()
        self.assertEqual(out["idempotency_key"], f"notify:{message_id}:needs_input")
        self.assertIn("- which repo?", out["body"])
        self.assertIn("Reply to this email with the decision", out["body"])

    def test_needs_input_email_carries_recommendation_without_vague_fallback(self) -> None:
        settings = self._email_settings()
        message_id = self.enqueue(subject="choose a database")
        message = self.message_row(message_id)
        result = AgentResult(
            status="needs_input",
            summary="One decision is needed before work starts.",
            questions=["Approve the proposed scope?"],
            recommendation="Approve as proposed.",
        )
        runner._queue_email(
            self.conn, settings, self.org, self.agent, message, result, "needs_input", None, "run_a"
        )
        out = self.conn.execute("SELECT body FROM outbox").fetchone()
        self.assertIn("- Approve the proposed scope?", out["body"])
        self.assertIn("Recommendation:\nApprove as proposed.", out["body"])
        self.assertIn("Reply to this email with the decision", out["body"])
        self.assertNotIn(
            "No action is needed if the summary already answers it", out["body"]
        )

    def test_notification_idempotency_keys_on_message(self) -> None:
        message_id = self.enqueue()
        message = self.message_row(message_id)
        result = AgentResult(status="needs_input", summary="q", questions=["which?"])
        settings = Settings(home=self.home, file_env={
                "AGENTS_SMTP_HOST": "smtp.gmail.com",
                "AGENTS_SMTP_USER": "agents@example.com",
                "AGENTS_SMTP_PASSWORD": "app-password",
                "AGENTS_EMAIL_FROM": "agents@example.com",
                "AGENTS_EMAIL_TO": "human@example.com",
            },
            env={},
        )
        for run_id in ("run_a", "run_b"):
            runner._queue_email(
                self.conn, settings, self.org, self.agent, message, result, "needs_input", None, run_id
            )
        rows = self.conn.execute("SELECT idempotency_key FROM outbox").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["idempotency_key"], f"notify:{message_id}:needs_input")


class AcpPoolTests(OrgTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.settings.file_env.update({"AGENTS_ACP_POOL": "on", "AGENTS_ACP_POOL_IDLE": "60"})
        self.now = [1000.0]
        self.pool = acp_pool.AcpPool(
            self.settings,
            session_factory=FakeAcpSession,
            clock=lambda: self.now[0],
        )

    def tearDown(self) -> None:
        self.pool.close()
        super().tearDown()

    def acquire(self, argv=None, env=None):
        return self.pool.acquire(
            "main",
            argv=argv or ["copilot", "--acp"],
            cwd=self.home,
            env={} if env is None else env,
            log_path=self.home / "acp.log",
            on_event=lambda event: None,
        )

    def test_reuses_warm_process_and_skips_reinitialize(self) -> None:
        first = self.acquire()
        session = first.session
        self.pool.release(first)

        second = self.acquire()

        self.assertIs(second.session, session)
        self.assertEqual(session.initialized, 1)
        self.assertEqual(self.pool.size(), 1)
        self.pool.release(second)

    def test_argv_change_restarts_process(self) -> None:
        first = self.acquire()
        old = first.session
        self.pool.release(first)

        second = self.acquire(["copilot", "--acp", "--sandbox"])

        self.assertIsNot(second.session, old)
        self.assertTrue(old.closed)
        self.assertEqual(second.session.initialized, 1)
        self.pool.release(second)

    def test_provider_env_change_restarts_process(self) -> None:
        # Key rotation and base_url changes arrive through the environment, not
        # argv; the stale session must not serve the old provider until reap.
        old_env = {
            "COPILOT_PROVIDER_TYPE": "openai",
            "COPILOT_PROVIDER_BASE_URL": "https://a.example",
            "COPILOT_PROVIDER_API_KEY": "old-key",
            "COPILOT_MODEL": "m",
        }
        first = self.acquire(env=old_env)
        old = first.session
        self.pool.release(first)

        rotated = dict(old_env, COPILOT_PROVIDER_API_KEY="new-key")
        second = self.acquire(env=rotated)
        self.assertIsNot(second.session, old)
        self.assertTrue(old.closed)
        self.pool.release(second)

    def test_same_provider_env_is_reused(self) -> None:
        env = {"COPILOT_PROVIDER_API_KEY": "k", "COPILOT_MODEL": "m"}
        first = self.acquire(env=env)
        session = first.session
        self.pool.release(first)

        second = self.acquire(env=dict(env))

        self.assertIs(second.session, session)
        self.pool.release(second)

    def test_model_only_change_restarts_process(self) -> None:
        first = self.acquire(env={"COPILOT_MODEL": "old-model"})
        old = first.session
        self.pool.release(first)

        second = self.acquire(env={"COPILOT_MODEL": "new-model"})

        self.assertIsNot(second.session, old)
        self.assertTrue(old.closed)
        self.pool.release(second)

    def test_provider_fingerprint_ignores_unrelated_env_and_hides_the_key(self) -> None:
        base = {"COPILOT_MODEL": "m", "PATH": "/bin"}
        self.assertEqual(
            acp_pool.provider_env_fingerprint(base),
            acp_pool.provider_env_fingerprint({**base, "PATH": "/usr/bin"}),
        )
        self.assertNotEqual(
            acp_pool.provider_env_fingerprint(base),
            acp_pool.provider_env_fingerprint({"COPILOT_MODEL": "n", "PATH": "/bin"}),
        )
        digest = acp_pool.provider_env_fingerprint({"COPILOT_PROVIDER_API_KEY": "secret-value"})
        self.assertNotIn("secret", digest)
        self.assertEqual(acp_pool.provider_env_fingerprint({}), "")

    def test_dead_process_is_replaced(self) -> None:
        first = self.acquire()
        old = first.session
        old.closed = True
        self.pool.release(first)

        second = self.acquire()

        self.assertIsNot(second.session, old)
        self.assertEqual(self.pool.size(), 1)
        self.pool.release(second)

    def test_broken_release_discards_entry(self) -> None:
        entry = self.acquire()
        session = entry.session
        self.pool.release(entry, broken=True)

        self.assertTrue(session.closed)
        self.assertEqual(self.pool.size(), 0)

    def test_idle_reaper_closes_process(self) -> None:
        entry = self.acquire()
        session = entry.session
        self.pool.release(entry)

        self.now[0] += 61
        self.assertEqual(self.pool.reap(), 1)

        self.assertTrue(session.closed)
        self.assertEqual(self.pool.size(), 0)

    def test_busy_entry_cannot_be_acquired_twice(self) -> None:
        self.acquire()
        with self.assertRaises(RuntimeError):
            self.acquire()

    def test_release_discards_pending_thought(self) -> None:
        entry = self.acquire()
        self.pool.release(entry)
        self.assertEqual(entry.session.discarded, 1)

    # -- ACP event mapping (acp.py) --------------------------------------
    def _acp_session(self, events: list[dict]) -> acp.AcpSession:
        return acp.AcpSession(
            ["copilot", "--acp"],
            cwd=self.home,
            env={},
            log_path=self.home / "acp-events.log",
            on_event=events.append,
        )

    @staticmethod
    def _acp_update(session: acp.AcpSession, update: dict) -> None:
        session._handle_method({"method": "session/update", "params": {"update": update}})

    def test_map_update_completion_inherits_remembered_tool_name(self) -> None:
        names: dict[str, str] = {}
        start = acp.map_update(
            {
                "sessionUpdate": "tool_call",
                "toolCallId": "call-1",
                "title": "bash",
                "rawInput": {"command": "ls"},
            },
            names,
        )
        self.assertEqual(start["type"], "tool.execution_start")
        self.assertEqual(start["data"]["toolName"], "bash")

        complete = acp.map_update(
            {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "call-1",
                "status": "completed",
                "content": [
                    {"type": "content", "content": {"type": "text", "text": "ok"}}
                ],
            },
            names,
        )
        self.assertEqual(complete["type"], "tool.execution_complete")
        self.assertEqual(complete["data"]["toolName"], "bash")
        self.assertTrue(complete["data"]["success"])
        self.assertEqual(complete["data"]["result"]["content"], "ok")

    def test_map_update_carries_raw_openai_and_raw_input_payloads(self) -> None:
        names: dict[str, str] = {}
        nested = json.dumps({"path": "a.py", "content": "new", "old_text": "old"})
        start = acp.map_update(
            {
                "sessionUpdate": "tool_call",
                "toolCallId": "call-openai",
                "title": "write_file",
                "rawOpenAI": {"name": "write_file", "arguments": nested},
            },
            names,
        )
        self.assertEqual(start["type"], "tool.execution_start")
        self.assertEqual(start["data"]["arguments"]["path"], "a.py")
        self.assertEqual(start["data"]["arguments"]["content"], "new")
        self.assertEqual(start["data"]["arguments"]["old_text"], "old")

        merged = acp.map_update(
            {
                "sessionUpdate": "tool_call",
                "toolCallId": "call-both",
                "title": "str_replace",
                "rawInput": {"path": "b.py", "old_str": "a"},
                "rawOpenAI": {"new_str": "b", "old_text": "ignored"},
                "diff": "@@ -1 +1 @@\n-a\n+b",
            },
            names,
        )
        merged_args = merged["data"]["arguments"]
        self.assertEqual(merged_args["old_str"], "a")
        self.assertEqual(merged_args["new_str"], "b")
        self.assertEqual(merged_args["diff"], "@@ -1 +1 @@\n-a\n+b")
        self.assertEqual(merged_args["old_text"], "ignored")

        top_only = acp.map_update(
            {
                "sessionUpdate": "tool_call",
                "toolCallId": "call-top",
                "title": "write_file",
                "old_text": "before",
                "diff": "@@ -1 +1 @@\n-before\n+after",
            },
            names,
        )
        self.assertEqual(top_only["data"]["arguments"]["old_text"], "before")
        self.assertEqual(top_only["data"]["arguments"]["diff"], "@@ -1 +1 @@\n-before\n+after")

    def test_map_update_completion_carries_raw_payload_and_falls_back(self) -> None:
        names: dict[str, str] = {}
        acp.map_update(
            {
                "sessionUpdate": "tool_call",
                "toolCallId": "call-10",
                "title": "write_file",
                "rawInput": {"path": "a.py"},
            },
            names,
        )
        complete = acp.map_update(
            {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "call-10",
                "status": "completed",
                "content": [{"content": {"text": "ok"}}],
                "rawInput": {"path": "a.py", "content": "new", "old_text": "old"},
            },
            names,
        )
        self.assertEqual(complete["type"], "tool.execution_complete")
        self.assertEqual(complete["data"]["arguments"]["old_text"], "old")
        self.assertEqual(complete["data"]["arguments"]["content"], "new")
        self.assertEqual(complete["data"]["result"]["content"], "ok")
        self.assertEqual(complete["data"]["toolName"], "write_file")

        raw_openai = acp.map_update(
            {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "call-10",
                "status": "failed",
                "rawOpenAI": json.dumps({"path": "a.py", "old_text": "old", "content": "new"}),
            },
            names,
        )
        self.assertFalse(raw_openai["data"]["success"])
        self.assertEqual(raw_openai["data"]["arguments"]["old_text"], "old")

        plain = acp.map_update(
            {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "call-11",
                "status": "completed",
                "content": [{"content": {"text": "done"}}],
            },
            {},
        )
        self.assertNotIn("arguments", plain["data"])
        self.assertEqual(plain["data"]["result"]["content"], "done")

    def test_map_update_completion_without_start_uses_own_title_or_kind(self) -> None:
        titled = acp.map_update(
            {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "call-2",
                "status": "failed",
                "title": "Read file",
            },
            {},
        )
        self.assertEqual(titled["data"]["toolName"], "Read file")
        self.assertFalse(titled["data"]["success"])

        kind = acp.map_update(
            {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "call-3",
                "status": "completed",
                "kind": "read",
            },
            {},
        )
        self.assertEqual(kind["data"]["toolName"], "read")

        anonymous = acp.map_update(
            {"sessionUpdate": "tool_call_update", "toolCallId": "call-4", "status": "completed"},
            {},
        )
        self.assertNotIn("toolName", anonymous["data"])

    def test_acp_session_completion_without_prior_start_names_the_tool(self) -> None:
        events: list[dict] = []
        session = self._acp_session(events)
        self._acp_update(
            session,
            {
                "sessionUpdate": "tool_call",
                "toolCallId": "call-9",
                "title": "bash",
                "rawInput": {"command": "ls"},
            },
        )
        self._acp_update(
            session,
            {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "call-9",
                "status": "completed",
                "content": [{"content": {"text": "done"}}],
            },
        )
        self.assertEqual(
            [event["type"] for event in events],
            ["tool.execution_start", "tool.execution_complete"],
        )
        self.assertEqual(events[1]["data"]["toolName"], "bash")

        # Resumed mid-call: the session never saw the start update, but the
        # completion itself still carries a title.
        resumed_events: list[dict] = []
        resumed = self._acp_session(resumed_events)
        self._acp_update(
            resumed,
            {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "orphan",
                "status": "completed",
                "title": "Write file",
                "content": [{"content": {"text": "wrote"}}],
            },
        )
        self.assertEqual(resumed_events[0]["data"]["toolName"], "Write file")

    def test_acp_session_coalesces_consecutive_thought_chunks(self) -> None:
        events: list[dict] = []
        session = self._acp_session(events)
        for chunk in ("first ", "second"):
            self._acp_update(
                session, {"sessionUpdate": "agent_thought_chunk", "content": {"text": chunk}}
            )
        self.assertEqual(events, [])

        self._acp_update(
            session, {"sessionUpdate": "agent_message_chunk", "content": {"text": "answer"}}
        )
        self._acp_update(
            session, {"sessionUpdate": "agent_thought_chunk", "content": {"text": "trailing"}}
        )
        session._handle_response({"id": 7, "result": {"stopReason": "end_turn"}})

        self.assertEqual(
            [(event["type"], (event.get("data") or {}).get("content")) for event in events],
            [
                ("assistant.thought_delta", "first second"),
                ("assistant.message_delta", "answer"),
                ("assistant.thought_delta", "trailing"),
            ],
        )

    def test_acp_session_flushes_thought_before_tool_events(self) -> None:
        events: list[dict] = []
        session = self._acp_session(events)
        self._acp_update(
            session, {"sessionUpdate": "agent_thought_chunk", "content": {"text": "plan"}}
        )
        self._acp_update(
            session, {"sessionUpdate": "tool_call", "toolCallId": "c1", "title": "bash"}
        )
        self._acp_update(
            session, {"sessionUpdate": "agent_thought_chunk", "content": {"text": "next"}}
        )
        self._acp_update(
            session, {"sessionUpdate": "tool_call_update", "toolCallId": "c1", "status": "completed"}
        )
        self.assertEqual(
            [event["type"] for event in events],
            [
                "assistant.thought_delta",
                "tool.execution_start",
                "assistant.thought_delta",
                "tool.execution_complete",
            ],
        )
        self.assertEqual(events[0]["data"]["content"], "plan")
        self.assertEqual(events[2]["data"]["content"], "next")

    def test_acp_session_discard_drops_buffered_thought(self) -> None:
        events: list[dict] = []
        session = self._acp_session(events)
        self._acp_update(
            session, {"sessionUpdate": "agent_thought_chunk", "content": {"text": "stale"}}
        )
        session.discard_pending_events()
        self._acp_update(
            session, {"sessionUpdate": "agent_message_chunk", "content": {"text": "fresh"}}
        )
        self.assertEqual(
            [(event["type"], event["data"]["content"]) for event in events],
            [("assistant.message_delta", "fresh")],
        )

    def test_coalesced_thought_keeps_transcript_order_and_resume_seq(self) -> None:
        events: list[dict] = []
        session = self._acp_session(events)
        self._acp_update(
            session, {"sessionUpdate": "agent_thought_chunk", "content": {"text": "a"}}
        )
        self._acp_update(
            session, {"sessionUpdate": "agent_thought_chunk", "content": {"text": "b"}}
        )
        self._acp_update(
            session, {"sessionUpdate": "tool_call", "toolCallId": "c1", "title": "bash"}
        )
        self._acp_update(
            session, {"sessionUpdate": "agent_thought_chunk", "content": {"text": "c"}}
        )
        self._acp_update(
            session, {"sessionUpdate": "tool_call_update", "toolCallId": "c1", "status": "completed"}
        )
        self._acp_update(
            session, {"sessionUpdate": "agent_thought_chunk", "content": {"text": "d"}}
        )
        self._acp_update(
            session, {"sessionUpdate": "agent_message_chunk", "content": {"text": "done"}}
        )
        session.flush_pending_events()

        message_id = self.enqueue(subject="acp coalesce")
        run_id = "run_acp_coalesce"
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, status, started_at) "
            "VALUES (?, ?, 'main', 'running', ?)",
            (run_id, message_id, db.iso()),
        )
        transcript = self.home / "transcript.jsonl"
        sink = acp.EventSink(self.settings.db_path, run_id, transcript)
        for event in events:
            sink.push(event)
        sink.close()

        lines = [
            json.loads(line)
            for line in transcript.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertEqual(
            [(event["type"], (event.get("data") or {}).get("content")) for event in lines],
            [
                ("assistant.thought_delta", "ab"),
                ("tool.execution_start", None),
                ("assistant.thought_delta", "c"),
                ("tool.execution_complete", None),
                ("assistant.thought_delta", "d"),
                ("assistant.message_delta", "done"),
            ],
        )

        rows = self.conn.execute(
            "SELECT seq, type FROM events WHERE run_id = ? ORDER BY seq", (run_id,)
        ).fetchall()
        self.assertEqual(
            [row["type"] for row in rows],
            ["tool.execution_start", "tool.execution_complete"],
        )
        seqs = [row["seq"] for row in rows]
        self.assertLess(seqs[0], seqs[1])
        # SSE resume reads persisted rows with seq > after: skipping the
        # ephemeral thought seqs must still return every later durable event.
        resumed = self.conn.execute(
            "SELECT type FROM events WHERE run_id = ? AND seq > ? ORDER BY seq",
            (run_id, seqs[0]),
        ).fetchall()
        self.assertEqual([row["type"] for row in resumed], ["tool.execution_complete"])


class SteeringTests(OrgTestCase):
    def make_run(self, message_id: str) -> str:
        run_id = db.new_id("run")
        self.conn.execute(
            """
            INSERT INTO runs(id, message_id, agent, mode, status, started_at)
            VALUES (?, ?, 'main', 'acp', 'running', ?)
            """,
            (run_id, message_id, db.iso()),
        )
        return run_id

    def insert_steer(self, run_id: str, message_id: str, text: str) -> int:
        cursor = self.conn.execute(
            """
            INSERT INTO steering(run_id, message_id, actor, text, state, created_at)
            VALUES (?, ?, 'web', ?, 'pending', ?)
            """,
            (run_id, message_id, text, db.iso()),
        )
        return cursor.lastrowid

    def test_claim_is_single_use(self) -> None:
        message_id = self.enqueue()
        run_id = self.make_run(message_id)
        steer_id = self.insert_steer(run_id, message_id, "focus on tests")

        row = runner._claim_steer(self.conn, run_id)

        self.assertIsNotNone(row)
        self.assertEqual(row["id"], steer_id)
        self.assertIsNone(runner._claim_steer(self.conn, run_id))

        runner._finish_steer(self.conn, steer_id, "delivered")
        state = self.conn.execute("SELECT state, delivered_at FROM steering WHERE id = ?", (steer_id,)).fetchone()
        self.assertEqual(state["state"], "delivered")
        self.assertIsNotNone(state["delivered_at"])

    def test_pending_steers_are_dropped_at_run_end(self) -> None:
        message_id = self.enqueue()
        run_id = self.make_run(message_id)
        steer_id = self.insert_steer(run_id, message_id, "too late")

        runner._drop_pending_steers(self.conn, run_id)

        state = self.conn.execute("SELECT state FROM steering WHERE id = ?", (steer_id,)).fetchone()
        self.assertEqual(state["state"], "dropped")


class PrStatusChecksTests(unittest.TestCase):
    """statusCheckRollup needs checks:read; fall back to Actions runs on the head SHA."""

    def test_rollup_denied_falls_back_to_runs(self) -> None:
        calls: list[list[str]] = []

        def fake_gh(args):
            calls.append(args)
            if "statusCheckRollup" in " ".join(args):
                raise RuntimeError("GraphQL: Resource not accessible by personal access token (statusCheckRollup)")
            if args[:2] == ["pr", "list"]:
                return [{"number": 7, "headRefName": "b", "headRefOid": "a" * 40, "isDraft": False, "mergeable": "MERGEABLE"}]
            return [
                {"headSha": "a" * 40, "status": "COMPLETED", "conclusion": "SUCCESS", "name": "tests"},
                {"headSha": "old", "status": "COMPLETED", "conclusion": "FAILURE", "name": "tests"},
            ]

        args = mock.Mock(limit=10, state="open", base=None, search=None)
        with mock.patch.object(cli, "_gh_json", side_effect=fake_gh):
            prs, source = cli.fetch_prs("o/r", args)

        self.assertEqual(source, "runs")
        self.assertEqual(cli.rollup_state(prs[0]["statusCheckRollup"]), "success")
        self.assertTrue(any("--branch" in call for call in calls))

    def test_runs_rollup_marks_in_progress_pending(self) -> None:
        sha = "a" * 40
        runs = [{"headSha": sha, "status": "IN_PROGRESS", "conclusion": "", "name": "tests"}]
        with mock.patch.object(cli, "_gh_json", return_value=runs):
            rollup = cli.runs_rollup("o/r", "b", sha)
        self.assertEqual(cli.rollup_state(rollup), "pending")

    def test_unreadable_runs_do_not_block_without_require_ci(self) -> None:
        # Advisory CI: an unreadable or missing Actions run is not a blocker.
        with mock.patch.object(cli, "_gh_json", side_effect=RuntimeError("403")):
            self.assertIsNone(cli.runs_rollup("o/r", "b", "abc"))
        body = {"body": "python3 -m unittest discover -s system/tests -v\nOK"}
        pr = {"statusCheckRollup": [], "mergeable": "MERGEABLE", **body}
        ready, reasons = cli.evaluate_pr(pr, {"require_ci": False})
        self.assertTrue(ready, reasons)
        # Gated CI: no run on the head SHA blocks the merge.
        ready, reasons = cli.evaluate_pr(pr, {"require_ci": True})
        self.assertFalse(ready)
        self.assertIn("no ci checks", reasons)

    def test_require_ci_gates_checks(self) -> None:
        body = "python3 -m unittest discover -s system/tests -v\nRan 291 tests in 4.2s\n\nOK"
        cases = (
            ([], "no ci checks"),
            ([{"conclusion": "FAILURE"}], "ci failure"),
            ([{"status": "IN_PROGRESS", "conclusion": ""}], "ci pending"),
        )
        for checks, reason in cases:
            pr = {"statusCheckRollup": checks, "mergeable": "MERGEABLE", "body": body}
            ready, reasons = cli.evaluate_pr(pr, {"require_ci": True})
            self.assertFalse(ready, f"{checks} should not be ready")
            self.assertIn(reason, reasons)
            ready, reasons = cli.evaluate_pr(pr, {"require_ci": False})
            self.assertTrue(ready, reasons)
        self.assertEqual(cli.rollup_state([{"conclusion": "FAILURE"}]), "failure")

    def test_require_review_blocks_on_none_but_not_on_approval(self) -> None:
        # P2: a single-account repo can never produce an APPROVED review, so the
        # gate blocks only when nothing has reviewed the PR at all.
        body = "python3 -m unittest discover -s system/tests -v\nRan 291 tests in 4.2s\n\nOK"
        pr = {"statusCheckRollup": [], "mergeable": "MERGEABLE", "body": body}
        ready, reasons = cli.evaluate_pr(pr, {"require_ci": False, "require_review": True})
        self.assertFalse(ready)
        self.assertIn("review none", reasons)

        reviewed = {
            **pr,
            "reviews": [{"state": "COMMENTED", "body": "**Review: approve**\nlooks good", "submittedAt": "2026-11-29T00:00:00Z"}],
        }
        ready, reasons = cli.evaluate_pr(reviewed, {"require_ci": False, "require_review": True})
        self.assertTrue(ready, reasons)

        # Default off: an unreviewed PR keeps today's behaviour.
        ready, reasons = cli.evaluate_pr(pr, {"require_ci": False})
        self.assertTrue(ready, reasons)

    def test_require_ci_green_replaces_local_evidence(self) -> None:
        # The suite runs in Actions, so a green head SHA is enough; contributors
        # do not also have to paste a local run into the body.
        pr = {"statusCheckRollup": [{"conclusion": "SUCCESS"}], "mergeable": "MERGEABLE", "body": "summary"}
        ready, reasons = cli.evaluate_pr(pr, {"require_ci": True})
        self.assertTrue(ready, reasons)
        self.assertIn("no local test evidence", cli.evaluate_pr(pr, {"require_ci": False})[1])

    def test_real_conflict_still_blocks(self) -> None:
        pr = {
            "statusCheckRollup": [],
            "mergeable": "CONFLICTING",
            "body": "python3 -m unittest discover -s system/tests -v\nOK",
        }
        ready, reasons = cli.evaluate_pr(pr, {"require_ci": False})
        self.assertFalse(ready)
        self.assertIn("mergeable=conflicting", reasons)
        self.assertNotIn("no ci checks", reasons)

    def test_missing_local_test_evidence_blocks(self) -> None:
        for body in ("", "just a summary", "Ran 291 tests in 4.2s\n\nOK"):
            pr = {"statusCheckRollup": [{"conclusion": "SUCCESS"}], "mergeable": "MERGEABLE", "body": body}
            ready, reasons = cli.evaluate_pr(pr, {"require_ci": False})
            self.assertFalse(ready, body)
            self.assertIn("no local test evidence", reasons)

    def test_shell_suite_evidence_is_accepted(self) -> None:
        # Shell-only PRs have no pytest run to paste; bash -n, shellcheck and a
        # script's own --check must count as local evidence (UpstreamApp#124).
        bodies = (
            "bash -n scripts/install-deploy-grant.sh\nexit 0",
            "shellcheck -S warning scripts/install-deploy-grant.sh\nno issues",
            "bash scripts/install-deploy-grant.sh --check\nok: root shell",
            "$ sh tests/run.sh\n3 passed",
            "bats tests/deploy.bats\nall tests pass",
        )
        for body in bodies:
            pr = {"statusCheckRollup": [], "mergeable": "MERGEABLE", "body": body}
            ready, reasons = cli.evaluate_pr(pr, {"require_ci": False})
            self.assertTrue(ready, (body, reasons))

    def test_project_script_evidence_is_accepted(self) -> None:
        # delve's documented suite entry point is ``./tools/verify.sh --fast``;
        # pasting it with its "test result: ok" lines is local evidence even
        # though no interpreter precedes the script (delve#10, #12).
        bodies = (
            "`$ RUSTUP_TOOLCHAIN=stable C_INCLUDE_PATH=/x:/y ./tools/verify.sh --fast`\n"
            "```\ntest result: ok. 61 passed; 0 failed\n```",
            "- `./tools/verify.sh --fast`\ntest result: ok. 64 tests",
            "./tools/verify.sh --fast\ntest result: ok.",
            "cd /srv/checkout && ./tools/verify.sh --fast\nexit code 0",
            "tools/verify.sh --fast\nok",
        )
        for body in bodies:
            pr = {"statusCheckRollup": [], "mergeable": "MERGEABLE", "body": body}
            ready, reasons = cli.evaluate_pr(pr, {"require_ci": False})
            self.assertTrue(ready, (body, reasons))

    def test_shell_words_without_a_command_still_block(self) -> None:
        for body in (
            "the installer looks fine\nexit 0",
            "bash\nexit 0",
            "see tools/verify.sh for details\nexit 0",
        ):
            pr = {"statusCheckRollup": [], "mergeable": "MERGEABLE", "body": body}
            ready, reasons = cli.evaluate_pr(pr, {"require_ci": False})
            self.assertFalse(ready, body)
            self.assertIn("no local test evidence", reasons)

    def test_other_gh_errors_still_raise(self) -> None:
        args = mock.Mock(limit=10, state="open", base=None, search=None)
        with mock.patch.object(cli, "_gh_json", side_effect=RuntimeError("HTTP 404: Not Found")):
            with self.assertRaises(RuntimeError):
                cli.fetch_prs("o/r", args)


class CiWaitTests(unittest.TestCase):
    """agentsctl ci wait turns Actions runs on the head SHA into one exit code."""

    SHA = "a" * 40
    PR = {"number": 7, "state": "OPEN", "headRefOid": SHA, "headRefName": "b", "url": "https://x/7"}
    OK = [{"headSha": SHA, "status": "COMPLETED", "conclusion": "SUCCESS", "name": "tests"}]
    BAD = [{"headSha": SHA, "status": "COMPLETED", "conclusion": "FAILURE", "name": "tests"}]
    RUNNING = [{"headSha": SHA, "status": "IN_PROGRESS", "conclusion": "", "name": "tests"}]

    def _patch(self, runs):
        def fake_gh(args):
            if args[:2] == ["pr", "view"]:
                return [dict(self.PR)]
            if isinstance(runs, Exception):
                raise runs
            return runs

        return mock.patch.object(cli, "_gh_json", side_effect=fake_gh)

    def test_success_exits_zero(self) -> None:
        with self._patch(self.OK):
            result = cli.ci_wait("o/r", 7, 0)
        self.assertEqual(result["state"], "success")
        self.assertEqual(cli.CI_EXIT[result["state"]], 0)
        self.assertEqual(result["head_sha"], self.SHA)

    def test_failure_exits_one(self) -> None:
        with self._patch(self.BAD):
            result = cli.ci_wait("o/r", 7, 0)
        self.assertEqual(result["state"], "failure")
        self.assertEqual(cli.CI_EXIT[result["state"]], 1)

    def test_pending_times_out(self) -> None:
        with self._patch(self.RUNNING):
            result = cli.ci_wait("o/r", 7, 0)
        self.assertEqual(result["state"], "timeout")
        self.assertEqual(cli.CI_EXIT[result["state"]], 2)

    def test_missing_runs_are_not_a_timeout(self) -> None:
        with self._patch([]):
            result = cli.ci_wait("o/r", 7, 0)
        self.assertEqual(result["state"], "no-checks")
        self.assertEqual(cli.CI_EXIT[result["state"]], 1)

    def test_unreadable_checks_exit_three(self) -> None:
        with self._patch(RuntimeError("403 for run list")):
            result = cli.ci_wait("o/r", 7, 0)
        self.assertEqual(result["state"], "unavailable")
        self.assertEqual(cli.CI_EXIT[result["state"]], 3)

    def test_polls_until_checks_settle(self) -> None:
        ticks = iter([0, 100, 200, 300, 400])
        runs = [self.RUNNING, self.RUNNING, self.OK]
        slept: list[float] = []

        def fake_gh(args):
            if args[:2] == ["pr", "view"]:
                return [dict(self.PR)]
            return runs.pop(0)

        with mock.patch.object(cli, "_gh_json", side_effect=fake_gh):
            result = cli.ci_wait(
                "o/r", 7, 1000, 15, sleep=slept.append, clock=lambda: next(ticks)
            )
        self.assertEqual(result["state"], "success")
        self.assertEqual(result["attempts"], 3)
        self.assertEqual(len(slept), 2)

    def test_short_head_sha_cannot_match_branch_runs(self) -> None:
        """A truncated SHA must not fall back to "any run on the branch"."""
        def fake_gh(args):
            raise AssertionError("gh must not be called with an unusable SHA")

        with mock.patch.object(cli, "_gh_json_optional", side_effect=fake_gh):
            self.assertIsNone(cli.runs_rollup("o/r", "main", "bd1750f"))
            self.assertIsNone(cli.runs_rollup("o/r", "main", ""))

    def test_stale_run_on_branch_is_ignored(self) -> None:
        runs = [{"headSha": "b" * 40, "status": "COMPLETED", "conclusion": "SUCCESS", "name": "tests"}]
        with mock.patch.object(cli, "_gh_json_optional", return_value=runs):
            self.assertEqual(cli.runs_rollup("o/r", "main", self.SHA), [])

    def test_unparseable_rollup_is_not_success(self) -> None:
        self.assertEqual(cli.rollup_state(["success"]), "none")
        self.assertEqual(cli.rollup_state([{}]), "none")
        body = {
            "statusCheckRollup": ["success"],
            "body": "python3 -m unittest discover -s system/tests -v\nRan 1 test in 0.001s\n\nOK",
        }
        # Gated CI: an unparseable rollup is never green, local evidence cannot
        # stand in for it.
        ready, reasons = cli.evaluate_pr(body, {"require_ci": True})
        self.assertFalse(ready)
        self.assertIn("no ci checks", reasons)
        # Advisory CI: local evidence alone decides readiness.
        ready, reasons = cli.evaluate_pr(body, {"require_ci": False})
        self.assertTrue(ready, reasons)

    def test_verify_commit_requires_a_green_run(self) -> None:
        with mock.patch.object(cli, "_gh_json_optional", return_value=list(self.OK)):
            result = cli.verify_commit("o/r", self.SHA)
        self.assertEqual(result["state"], "success")
        self.assertEqual(cli.CI_EXIT[result["state"]], 0)

    def test_verify_commit_without_runs_fails_closed(self) -> None:
        with mock.patch.object(cli, "_gh_json_optional", return_value=[]):
            result = cli.verify_commit("o/r", self.SHA)
        self.assertEqual(result["state"], "no-checks")
        self.assertEqual(cli.CI_EXIT[result["state"]], 1)

    def test_verify_commit_rejects_a_malformed_sha(self) -> None:
        """bd1750f and the 39-char typo are both refused, not read as "no runs"."""
        with mock.patch.object(cli, "_gh_json_optional") as gh:
            result = cli.verify_commit("o/r", "bd1750ff52f278a84999db03db4b70ce94195eb")
        gh.assert_not_called()
        self.assertEqual(result["state"], "bad-commit")
        self.assertEqual(cli.CI_EXIT[result["state"]], 1)


class PrTestScopeTests(OrgTestCase):
    """Contributors run the classes their change touches; the lead runs the full suite."""

    def test_changed_files_map_to_their_classes(self) -> None:
        plan = cli.pr_test_plan({"files": ["system/agentsctl/inbox.py", "system/agentsctl/runner.py"]})
        self.assertEqual(plan["scope"], "scoped")
        self.assertEqual(
            plan["classes"],
            ["InboxTests", "RunLimitTests", "RunFinishTests", "HandoffTests", "SubjectHygieneTests"],
        )
        self.assertIn("system.tests.test_core.InboxTests", plan["command"])

    def test_unmapped_file_falls_back_to_full_suite(self) -> None:
        plan = cli.pr_test_plan({"files": ["system/agentsctl/inbox.py", "README.md"]})
        self.assertEqual(plan["scope"], "full")
        self.assertEqual(plan["command"], cli.FULL_TEST_COMMAND)
        self.assertIn("README.md", plan["reason"])

    def test_no_changed_files_runs_everything(self) -> None:
        plan = cli.pr_test_plan({"files": []})
        self.assertEqual(plan["scope"], "full")

    def test_every_mapped_class_exists(self) -> None:
        for prefix, classes in cli.TEST_MAP:
            module = cli.TEST_MODULES.get(prefix, "system.tests.test_core")
            source = (Path(__file__).resolve().parent / f"{module.rsplit('.', 1)[-1]}.py").read_text(
                encoding="utf-8"
            )
            for name in classes:
                self.assertIn(f"class {name}(", source)

    def test_tui_modules_map_to_their_test_modules(self) -> None:
        plan = cli.pr_test_plan({"files": ["system/agentsctl/tui.py", "system/agentsctl/tui_data.py"]})
        self.assertEqual(plan["scope"], "scoped")
        self.assertEqual(plan["unmapped"], [])
        self.assertIn("LayoutPersistenceTests", plan["classes"])
        self.assertIn("CursesAdapterTests", plan["classes"])
        self.assertIn("NormalizeQueueTests", plan["classes"])
        self.assertIn("ReadOnlyGuardTests", plan["classes"])
        self.assertIn("system.tests.test_tui.LayoutPersistenceTests", plan["command"])
        self.assertIn("system.tests.test_tui_data.NormalizeQueueTests", plan["command"])
        self.assertNotIn("system.tests.test_core.LayoutPersistenceTests", plan["command"])

    def test_cli_pr_tests_prints_the_scoped_command(self) -> None:
        config_dir = self.home / "system" / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "org.json").write_text(
            json.dumps({"agents": {"main": {}}, "projects": {}, "schedules": []}), encoding="utf-8"
        )
        args = argparse.Namespace(
            home=str(self.home), pr_command="tests", number=7, repo="o/r", project=None, json=True
        )
        pr = {"number": 7, "title": "t", "files": [{"path": "system/agentsctl/outbox.py"}]}
        out = io.StringIO()
        with mock.patch.object(cli, "_gh_json", return_value=[pr]), mock.patch("sys.stdout", out):
            self.assertEqual(cli.cmd_pr(args), 0)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["classes"], ["OutboxTests"])
        self.assertEqual(payload["scope"], "scoped")


class PrTriageFlagTests(OrgTestCase):
    """Projects marked pr_triage=false are out of scope instead of a hard error."""

    def setUp(self) -> None:
        super().setUp()
        config_dir = self.home / "system" / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "org.json").write_text(
            json.dumps(
                {
                    "agents": {"main": {}, "ops": {}, "pm": {}},
                    # ops leads these projects, so it must be a hook lead too or
                    # guard merge would pass and guard-tool.py would deny it.
                    "tool_guards": {"lead_agents": ["main", "pm", "ops"]},
                    "projects": {
                        "local-tools": {"lead": "ops", "path": str(self.home), "pr_triage": False},
                        "tracked": {"repo": "o/r", "lead": "ops"},
                        "home-pm": {"repo": "o/home", "lead": "pm"},
                        # Mirrors upstream-app: registered at home for maintenance reads
                        # but owned (and triaged) by the office site.
                        "office-owned": {"repo": "o/office", "lead": "pm", "site": "office"},
                    },
                    "schedules": [],
                }
            ),
            encoding="utf-8",
        )

    def _args(self, command: str, **overrides) -> argparse.Namespace:
        payload = {
            "home": str(self.home),
            "pr_command": command,
            "project": None,
            "repo": None,
            "lead": None,
            "limit": 20,
            "state": "open",
            "base": None,
            "search": None,
            "json": False,
        }
        payload.update(overrides)
        return argparse.Namespace(**payload)

    def test_status_notes_out_of_scope_and_exits_zero(self) -> None:
        out = io.StringIO()
        with mock.patch.object(cli, "_gh_json", side_effect=AssertionError("gh must not run")), mock.patch(
            "sys.stdout", out
        ):
            self.assertEqual(cli.cmd_pr(self._args("status", project="local-tools")), 0)
        self.assertEqual(out.getvalue().strip(), "local-tools: not PR-triaged (pr_triage=false)")

    def test_status_json_reports_out_of_scope(self) -> None:
        out = io.StringIO()
        with mock.patch.object(cli, "_gh_json", side_effect=AssertionError("gh must not run")), mock.patch(
            "sys.stdout", out
        ):
            self.assertEqual(cli.cmd_pr(self._args("status", project="local-tools", json=True)), 0)
        self.assertEqual(
            json.loads(out.getvalue()),
            {"project": "local-tools", "repo": None, "prs": [], "out_of_scope": True},
        )

    def test_has_work_exits_one_with_note(self) -> None:
        out = io.StringIO()
        with mock.patch.object(cli, "_gh_json", side_effect=AssertionError("gh must not run")), mock.patch(
            "sys.stdout", out
        ):
            self.assertEqual(cli.cmd_pr(self._args("has-work", project="local-tools")), 1)
        self.assertEqual(out.getvalue().strip(), "local-tools: not PR-triaged (pr_triage=false)")

    def test_has_work_json_reports_no_work(self) -> None:
        out = io.StringIO()
        with mock.patch.object(cli, "_gh_json", side_effect=AssertionError("gh must not run")), mock.patch(
            "sys.stdout", out
        ):
            self.assertEqual(cli.cmd_pr(self._args("has-work", project="local-tools", json=True)), 1)
        self.assertEqual(
            json.loads(out.getvalue()),
            {"work": False, "repos": [], "project": "local-tools", "out_of_scope": True},
        )

    def test_lead_scan_keeps_skipping_repo_less_projects(self) -> None:
        out = io.StringIO()
        with mock.patch.object(cli, "_gh_json", return_value=[]) as fake_gh, mock.patch("sys.stdout", out):
            self.assertEqual(cli.cmd_pr(self._args("has-work", lead="ops", json=True)), 1)
        self.assertEqual([call.args[0][3] for call in fake_gh.call_args_list], ["o/r"])
        payload = json.loads(out.getvalue())
        self.assertEqual([item["project"] for item in payload["repos"]], ["tracked"])

    def test_home_lead_scan_excludes_other_site_projects(self) -> None:
        """A home pm tick sees only home-owned projects, never office-owned ones."""
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"AGENTS_LOCATION": "home"}), mock.patch.object(
            cli, "_gh_json", return_value=[]
        ) as fake_gh, mock.patch("sys.stdout", out):
            self.assertEqual(cli.cmd_pr(self._args("has-work", lead="pm", json=True)), 1)
        self.assertEqual([call.args[0][3] for call in fake_gh.call_args_list], ["o/home"])
        payload = json.loads(out.getvalue())
        self.assertEqual([item["project"] for item in payload["repos"]], ["home-pm"])

    def test_office_lead_scan_includes_office_owned_projects(self) -> None:
        """The office tick still triages its own office-owned project."""
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"AGENTS_LOCATION": "office"}), mock.patch.object(
            cli, "_gh_json", return_value=[]
        ) as fake_gh, mock.patch("sys.stdout", out):
            self.assertEqual(cli.cmd_pr(self._args("has-work", lead="pm", json=True)), 1)
        self.assertEqual({call.args[0][3] for call in fake_gh.call_args_list}, {"o/home", "o/office"})
        payload = json.loads(out.getvalue())
        self.assertEqual({item["project"] for item in payload["repos"]}, {"home-pm", "office-owned"})

    def test_pr_triage_defaults_to_true(self) -> None:
        org = Org.load(self.home / "system" / "config" / "org.json")
        self.assertTrue(org.project("tracked").pr_triage)
        self.assertFalse(org.project("local-tools").pr_triage)

    def test_non_boolean_pr_triage_is_rejected(self) -> None:
        path = self.home / "system" / "config" / "org.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["projects"]["tracked"]["pr_triage"] = "no"
        path.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaises(ConfigError):
            Org.load(path)


class PrHasWorkScanTests(OrgTestCase):
    """has-work must report every open PR, not only the first on the page."""

    def setUp(self) -> None:
        super().setUp()
        config_dir = self.home / "system" / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "org.json").write_text(
            json.dumps(
                {
                    "agents": {"pm": {}},
                    "projects": {"agents": {"repo": "Qwarkster/agents", "lead": "pm"}},
                    "schedules": [],
                }
            ),
            encoding="utf-8",
        )

    def _args(self, **overrides) -> argparse.Namespace:
        payload = {
            "home": str(self.home),
            "pr_command": "has-work",
            "project": None,
            "repo": None,
            "lead": "pm",
            "json": True,
        }
        payload.update(overrides)
        return argparse.Namespace(**payload)

    def test_every_open_pr_is_counted(self) -> None:
        open_prs = [
            {"number": number, "title": f"pr {number}", "url": f"https://example.test/{number}"}
            for number in (1057, 1058, 1059)
        ]
        limits: list[int] = []

        def fake_gh(argv):
            limit = int(argv[argv.index("--limit") + 1])
            limits.append(limit)
            return open_prs[:limit]

        out = io.StringIO()
        with mock.patch.object(cli, "_gh_json", side_effect=fake_gh), mock.patch("sys.stdout", out):
            self.assertEqual(cli.cmd_pr(self._args()), 0)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["work"], True)
        # Regression: the old default of limit=1 reported open=1 and hid a ready
        # PR (#1057) behind another open one (#1058) in the same repo.
        self.assertEqual(len(limits), 1)
        self.assertGreaterEqual(limits[0], len(open_prs))
        row = payload["repos"][0]
        self.assertEqual(row["project"], "agents")
        self.assertEqual(row["open"], 3)
        self.assertEqual([pr["number"] for pr in row["prs"]], [1057, 1058, 1059])


class PrStatusProjectSlugTests(OrgTestCase):
    """pr status resolves a project slug to its configured repo and merge policy.

    Regression: the office registry exposed the org checkout only as a
    repo-less ``agents-local`` project, so ``pr status --project agents`` failed
    with "unknown project" even though the committed config declared it.
    """

    def setUp(self) -> None:
        super().setUp()
        config_dir = self.home / "system" / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "org.json").write_text(
            json.dumps(
                {
                    "agents": {"main": {}, "ops": {}, "pm": {}},
                    "projects": {
                        "agents": {
                            "repo": "Qwarkster/agents",
                            "path": str(self.home),
                            "lead": "pm",
                            "contributors": ["main", "ops"],
                            "merge_policy": {"require_ci": True, "require_lead_approval": True},
                        }
                    },
                    "schedules": [],
                }
            ),
            encoding="utf-8",
        )

    def _args(self, **overrides) -> argparse.Namespace:
        payload = {
            "home": str(self.home),
            "pr_command": "status",
            "project": None,
            "repo": None,
            "lead": None,
            "limit": 20,
            "state": "open",
            "base": None,
            "search": None,
            "json": True,
        }
        payload.update(overrides)
        return argparse.Namespace(**payload)

    @staticmethod
    def _pr(**overrides) -> dict:
        pr = {
            "number": 12,
            "title": "Reconcile project slug",
            "author": {"login": "ops"},
            "headRefName": "agent/ops/slug",
            "baseRefName": "main",
            "isDraft": False,
            "mergeable": "MERGEABLE",
            "statusCheckRollup": [{"conclusion": "SUCCESS"}],
            "reviewDecision": "APPROVED",
            "body": "python3 -m unittest system.tests.test_core.CommandTests -v\nOK",
            "url": "https://github.com/Qwarkster/agents/pull/12",
            "updatedAt": "2026-11-20T12:00:00Z",
        }
        pr.update(overrides)
        return pr

    def test_status_resolves_slug_to_configured_repo(self) -> None:
        out = io.StringIO()
        with mock.patch.object(cli, "_gh_json", return_value=[self._pr()]) as fake_gh, mock.patch(
            "sys.stdout", out
        ):
            self.assertEqual(cli.cmd_pr(self._args(project="agents")), 0)
        self.assertEqual(fake_gh.call_args.args[0][:4], ["pr", "list", "-R", "Qwarkster/agents"])
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["project"], "agents")
        self.assertEqual(payload["repo"], "Qwarkster/agents")
        self.assertEqual(payload["policy"], {"require_ci": True, "require_lead_approval": True})
        self.assertTrue(payload["prs"][0]["ready"])

    def test_status_applies_project_merge_policy(self) -> None:
        out = io.StringIO()
        with mock.patch.object(cli, "_gh_json", return_value=[self._pr(reviewDecision="NONE")]), mock.patch(
            "sys.stdout", out
        ):
            self.assertEqual(cli.cmd_pr(self._args(project="agents")), 0)
        row = json.loads(out.getvalue())["prs"][0]
        self.assertFalse(row["ready"])
        self.assertEqual(row["reasons"], ["review none"])

    def _write_policy(self, policy: dict, projects: dict | None = None) -> None:
        config_dir = self.home / "system" / "config"
        (config_dir / "org.json").write_text(
            json.dumps(
                {
                    "agents": {"main": {}, "ops": {}, "pm": {}},
                    "projects": projects
                    or {
                        "agents": {
                            "repo": "Qwarkster/agents",
                            "path": str(self.home),
                            "lead": "pm",
                            "merge_policy": policy,
                        }
                    },
                    "schedules": [],
                }
            ),
            encoding="utf-8",
        )

    def _status(self, **kwargs):
        out = io.StringIO()
        with mock.patch.object(
            cli, "_gh_json", return_value=[self._pr(reviewDecision="NONE")]
        ), mock.patch("sys.stdout", out):
            self.assertEqual(cli.cmd_pr(self._args(**kwargs)), 0)
        return json.loads(out.getvalue())

    def test_status_repo_flag_applies_project_policy_for_unreviewed_pr(self) -> None:
        # Merge-gate fail-open (D-1080 class): --repo left the project unresolved,
        # so the default policy hid 'review none' and an unreviewed PR read ready.
        policy = {"require_ci": False, "require_review": True, "require_lead_approval": False}
        self._write_policy(policy)
        payload = self._status(repo="Qwarkster/agents")
        self.assertEqual(payload["project"], "agents")
        self.assertEqual(payload["repo"], "Qwarkster/agents")
        self.assertEqual(payload["policy"], policy)
        row = payload["prs"][0]
        self.assertEqual(row["review_verdict"], "NONE")
        self.assertFalse(row["ready"])
        self.assertEqual(row["reasons"], ["review none"])

    def test_status_repo_and_project_agree_for_unreviewed_pr(self) -> None:
        policy = {"require_ci": False, "require_review": True, "require_lead_approval": False}
        self._write_policy(policy)
        seen = []
        for kwargs in ({"project": "agents"}, {"repo": "Qwarkster/agents"}):
            payload = self._status(**kwargs)
            row = payload["prs"][0]
            seen.append(
                (payload["project"], payload["policy"], row["ready"], row["reasons"])
            )
        self.assertEqual(seen[0], seen[1])
        self.assertFalse(seen[0][2])

    def test_status_repo_flag_canonicalises_to_registry_spelling(self) -> None:
        # _repo_key matches case/.git/whitespace-insensitively, so the resolved
        # project's spelling must reach gh and the payload: 'qwarkster/AGENTS.git'
        # is not a repo gh can resolve, and the raw value used to leak through.
        for raw in ("qwarkster/AGENTS.git", " Qwarkster/agents "):
            out = io.StringIO()
            with mock.patch.object(
                cli, "_gh_json", return_value=[self._pr()]
            ) as fake_gh, mock.patch("sys.stdout", out):
                self.assertEqual(cli.cmd_pr(self._args(repo=raw)), 0)
            self.assertEqual(
                fake_gh.call_args.args[0][:4], ["pr", "list", "-R", "Qwarkster/agents"]
            )
            payload = json.loads(out.getvalue())
            self.assertEqual(payload["project"], "agents")
            self.assertEqual(payload["repo"], "Qwarkster/agents")

    def test_status_repo_flag_refuses_unregistered_repo(self) -> None:
        with mock.patch.object(cli, "_gh_json") as fake_gh:
            with self.assertRaisesRegex(ConfigError, r"pass --project"):
                cli.cmd_pr(self._args(repo="example-org/elsewhere"))
        fake_gh.assert_not_called()

    def test_status_repo_flag_on_repo_less_project_is_refused(self) -> None:
        # A project with no repo must not evaluate an arbitrary --repo under its
        # policy: refuse rather than accept a repo the registry never declared.
        self._write_policy(
            {"require_review": True},
            projects={"agents": {"path": str(self.home), "lead": "pm"}},
        )
        with mock.patch.object(cli, "_gh_json") as fake_gh:
            with self.assertRaisesRegex(ConfigError, r"has no repo configured"):
                cli.cmd_pr(self._args(project="agents", repo="example-org/elsewhere"))
        fake_gh.assert_not_called()

    def test_status_repo_matching_several_projects_requires_project(self) -> None:
        # showcase and showcase-local share a repo in the live registry.
        self._write_policy(
            {"require_review": True},
            projects={
                "showcase": {"repo": "example-org/shared", "lead": "pm"},
                "showcase-local": {"repo": "example-org/shared", "pr_triage": False},
            },
        )
        with mock.patch.object(cli, "_gh_json") as fake_gh:
            with self.assertRaisesRegex(ConfigError, r"matches several projects.*pass --project"):
                cli.cmd_pr(self._args(repo="example-org/shared"))
        fake_gh.assert_not_called()

    def test_status_project_with_foreign_repo_is_refused(self) -> None:
        with mock.patch.object(cli, "_gh_json") as fake_gh:
            with self.assertRaisesRegex(ConfigError, r"owns 'Qwarkster/agents'"):
                cli.cmd_pr(self._args(project="agents", repo="example-org/elsewhere"))
        fake_gh.assert_not_called()

    def test_status_documented_default_policy_without_merge_policy_block(self) -> None:
        # A registered project without merge_policy resolves to the documented
        # default, not an accidental empty dict.
        self._write_policy(
            {},
            projects={
                "agents": {
                    "repo": "Qwarkster/agents",
                    "path": str(self.home),
                    "lead": "pm",
                }
            },
        )
        out = io.StringIO()
        with mock.patch.object(cli, "_gh_json", return_value=[self._pr()]), mock.patch(
            "sys.stdout", out
        ):
            self.assertEqual(cli.cmd_pr(self._args(project="agents")), 0)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["policy"], cli.DEFAULT_MERGE_POLICY)

    def test_status_blocks_on_commented_changes_requested_verdict(self) -> None:
        # Regression: gh auth is the PR author here, so a reviewer cannot submit
        # event=REQUEST_CHANGES and leaves the verdict as a COMMENTED review.
        # reviewDecision stays empty, but the marker must still block the merge.
        review = {
            "author": {"login": "example-org"},
            "state": "COMMENTED",
            "submittedAt": "2026-11-26T19:30:20Z",
            "body": "**Review: changes requested (blocking)**\n\n**B1.** dead selector",
            "commit": {"oid": "94b98feddf9dea00b9ae8ffd325622d8446c283a"},
        }
        pr = self._pr(reviewDecision="", reviews=[review])
        pr.pop("reviewDecision")
        out = io.StringIO()
        with mock.patch.object(cli, "_gh_json", return_value=[pr]), mock.patch("sys.stdout", out):
            self.assertEqual(cli.cmd_pr(self._args(project="agents")), 0)
        row = json.loads(out.getvalue())["prs"][0]
        self.assertEqual(row["review"], "NONE")
        self.assertEqual(row["review_verdict"], "CHANGES_REQUESTED")
        self.assertFalse(row["ready"])
        self.assertIn("changes requested", row["reasons"])

    def test_comment_verdict_accepts_verdict_label_variants(self) -> None:
        # Reviewers write "Verdict: ..." as often as "Review: ..."; a marker the
        # gate cannot see would hide a blocking review from the merge decision.
        changes_requested = [
            "**Verdict: request changes**\n\n**B1.** PDF is stale",
            "## Verdict: REQUEST CHANGES — PDF out of sync with the markdown",
            "**Verdict:** changes requested",
            "- Verdict: Request Changes (blocking)",
            "**Review: changes requested (blocking)**",
            "**Review: approved**",
        ]
        for body in changes_requested[:-1]:
            self.assertEqual(cli.comment_verdict(body), "CHANGES_REQUESTED", body)
        self.assertEqual(cli.comment_verdict(changes_requested[-1]), "APPROVED")
        for body in (
            "Verdict: approved with non-blocking nits",
            "Verdict: **approve**",
        ):
            self.assertEqual(cli.comment_verdict(body), "APPROVED", body)
        for unmarked in (
            "",
            None,
            "I would request changes if the PDF was not regenerated.",
            "Verdict: comments only",
        ):
            self.assertEqual(cli.comment_verdict(unmarked), "", unmarked)

    def test_comment_verdict_earliest_marker_wins_over_quoted_verdict(self) -> None:
        # Reviewers quote an older verdict marker in prose; the marker the review
        # actually leads with must govern, regardless of which pattern wins the
        # fixed CHANGES_REQUESTED-first order.
        head = "577057eb00000000000000000000000000000001"
        older = "9d90ddaa00000000000000000000000000000002"
        approve = (
            f"Verdict: approve {head[:8]}\n\n"
            f"All blockers are resolved; earlier I wrote (`Verdict: request changes {older[:8]}`)."
        )
        self.assertEqual(cli.comment_verdict(approve), "APPROVED")
        self.assertEqual(cli.verdict_head_sha(approve), head[:8])
        changes = (
            f"Verdict: request changes {head[:8]}\n\n"
            f"My (`Verdict: approve {older[:8]}`) does not apply to this head."
        )
        self.assertEqual(cli.comment_verdict(changes), "CHANGES_REQUESTED")
        self.assertEqual(cli.verdict_head_sha(changes), head[:8])

    def test_status_approval_quoting_older_marker_is_ready(self) -> None:
        # OT-Python#268 review 6500145457: the approve led with the exact head
        # but quoted an older request-changes marker in paragraph 2, so pr status
        # parsed CHANGES_REQUESTED for the older sha and blocked the merge.
        head = "577057eb00000000000000000000000000000001"
        older = "9d90ddaa00000000000000000000000000000002"
        body = (
            f"Verdict: approve {head[:8]}\n\n"
            f"Fixed. (`Verdict: request changes {older[:8]}`) was for the prior head."
        )
        pr = self._pr(
            headRefOid=head,
            reviews=[self._review(body, "2026-12-24T19:07:39Z", head)],
        )
        row = self._status_row(pr)
        self.assertEqual(row["review_verdict"], "APPROVED")
        self.assertEqual(row["review_verdict_sha"], head[:8])
        self.assertEqual(row["review_verdict_head"], "current")
        self.assertTrue(row["ready"], row["reasons"])

    def test_status_changes_requested_quoting_approve_marker_still_blocks(self) -> None:
        head = "577057eb00000000000000000000000000000001"
        older = "9d90ddaa00000000000000000000000000000002"
        body = (
            f"Verdict: request changes {head[:8]}\n\n"
            f"My (`Verdict: approve {older[:8]}`) no longer applies."
        )
        pr = self._pr(
            headRefOid=head,
            reviews=[self._review(body, "2026-12-24T19:07:39Z", head)],
        )
        row = self._status_row(pr)
        self.assertEqual(row["review_verdict"], "CHANGES_REQUESTED")
        self.assertEqual(row["review_verdict_sha"], head[:8])
        self.assertEqual(row["review_verdict_head"], "current")
        self.assertFalse(row["ready"])
        self.assertIn("changes requested", row["reasons"])

    def test_status_blocks_on_verdict_prefix_changes_requested(self) -> None:
        # agents#975 wrote the verdict as "**Verdict: request changes**" and the
        # gate reported review_verdict NONE, so a lead could merge over it.
        review = {
            "author": {"login": "example-org"},
            "state": "COMMENTED",
            "submittedAt": "2026-11-29T14:58:48Z",
            "body": "**Verdict: request changes**\n\n**B1.** committed PDF predates the policy paragraph",
            "commit": {"oid": "6c9a7070000000000000000000000000000000aa"},
        }
        pr = self._pr(reviewDecision="", reviews=[review])
        pr.pop("reviewDecision")
        out = io.StringIO()
        with mock.patch.object(cli, "_gh_json", return_value=[pr]), mock.patch("sys.stdout", out):
            self.assertEqual(cli.cmd_pr(self._args(project="agents")), 0)
        row = json.loads(out.getvalue())["prs"][0]
        self.assertEqual(row["review"], "NONE")
        self.assertEqual(row["review_verdict"], "CHANGES_REQUESTED")
        self.assertFalse(row["ready"])
        self.assertIn("changes requested", row["reasons"])

    def test_status_newest_commented_approval_clears_blocking_verdict(self) -> None:
        reviews = [
            {
                "state": "COMMENTED",
                "submittedAt": "2026-11-26T10:00:00Z",
                "body": "**Review: changes requested (blocking)**",
            },
            {
                "state": "COMMENTED",
                "submittedAt": "2026-11-26T11:00:00Z",
                "body": "**Review: approved** — blocking item fixed",
            },
        ]
        pr = self._pr(reviews=reviews)
        pr.pop("reviewDecision")
        out = io.StringIO()
        with mock.patch.object(cli, "_gh_json", return_value=[pr]), mock.patch("sys.stdout", out):
            self.assertEqual(cli.cmd_pr(self._args(project="agents")), 0)
        row = json.loads(out.getvalue())["prs"][0]
        self.assertEqual(row["review_verdict"], "APPROVED")
        self.assertTrue(row["ready"])

    # agents#1032: a reviewer approved e9bff81, ops pushed 26b4403, and the gate
    # still reported ready=true because the verdict sha was never compared with
    # the PR head. A verdict that names a sha is head-bound.
    HEAD = "26b4403381e22290e402f2f2114ebccea2012769"
    PREVIOUS = "e9bff81922cf5fc4d7af1883c86b7ac02a776e9d"

    @staticmethod
    def _review(body: str, submitted_at: str, oid: str = "", state: str = "COMMENTED") -> dict:
        review = {
            "author": {"login": "example-org"},
            "state": state,
            "submittedAt": submitted_at,
            "body": body,
        }
        if oid:
            review["commit"] = {"oid": oid}
        return review

    def _status_row(self, pr: dict) -> dict:
        out = io.StringIO()
        with mock.patch.object(cli, "_gh_json", return_value=[pr]), mock.patch("sys.stdout", out):
            self.assertEqual(cli.cmd_pr(self._args(project="agents")), 0)
        return json.loads(out.getvalue())["prs"][0]

    def test_status_approval_naming_the_head_is_ready(self) -> None:
        for named in (self.HEAD, self.HEAD[:7]):
            pr = self._pr(
                headRefOid=self.HEAD,
                reviews=[self._review(f"**Verdict: approve {named}**", "2026-11-30T04:44:15Z", self.HEAD)],
            )
            row = self._status_row(pr)
            self.assertEqual(row["review_verdict"], "APPROVED", named)
            self.assertEqual(row["review_verdict_sha"], named.lower())
            self.assertEqual(row["review_verdict_head"], "current", named)
            self.assertTrue(row["ready"], row["reasons"])
            self.assertEqual(row["reasons"], [])

    # agents#1049: the merge verdict named the head as ``Verdict: approve
    # 99c9472`` while the API headRefOid was the full sha. Abbreviated verdict
    # shas bind by prefix, a sub-minimum sha names no head, and a different
    # abbreviated sha is a verdict for another head.
    R4_HEAD = "99c9472f7120b84b7b5330d6399d6a9a2a011693"

    def test_status_abbreviated_verdict_sha_binds_by_prefix(self) -> None:
        pr = self._pr(
            headRefOid=self.R4_HEAD,
            reviews=[self._review("Verdict: approve 99c9472", "2026-11-30T20:20:00Z", self.R4_HEAD)],
        )
        row = self._status_row(pr)
        self.assertEqual(row["review_verdict"], "APPROVED")
        self.assertEqual(row["review_verdict_sha"], "99c9472")
        self.assertEqual(row["review_verdict_head"], "current")
        self.assertTrue(row["ready"], row["reasons"])

    def test_status_sub_minimum_verdict_sha_stays_unbound(self) -> None:
        pr = self._pr(
            headRefOid=self.R4_HEAD,
            reviews=[self._review("Verdict: approve 99c947", "2026-11-30T20:20:00Z", self.R4_HEAD)],
        )
        row = self._status_row(pr)
        self.assertEqual(row["review_verdict"], "APPROVED")
        self.assertEqual(row["review_verdict_sha"], "")
        self.assertEqual(row["review_verdict_head"], "unbound")
        self.assertTrue(row["ready"], row["reasons"])

    def test_status_abbreviated_verdict_for_other_head_blocks(self) -> None:
        pr = self._pr(
            headRefOid=self.R4_HEAD,
            reviews=[self._review("Verdict: approve d7c39cc", "2026-11-30T20:20:00Z", "d7c39cc")],
        )
        row = self._status_row(pr)
        self.assertEqual(row["review_verdict"], "APPROVED")
        self.assertEqual(row["review_verdict_head"], "older")
        self.assertFalse(row["ready"])
        self.assertIn("approval is for an older head d7c39cc", row["reasons"])

    def test_status_abbreviated_approval_binds_when_newer_approval_is_void(self) -> None:
        # agents#1049 replay, reordered so the void verdict is newest: the approve
        # naming d7c39cc does not match the head, so it is void even though it comes
        # last; the older abbreviated approval of the head still governs and the head
        # is ready.
        head = "99c9472f7120b84b7b5330d6399d6a9a2a011693"
        pr = self._pr(
            headRefOid=head,
            reviews=[
                self._review(
                    "Verdict: request changes 5751813",
                    "2026-11-30T20:18:10Z",
                    "57518139006e7d4976c9a265486eab4365702e43",
                ),
                self._review("Verdict: approve 99c9472", "2026-11-30T20:22:54Z", head),
                self._review("Verdict: approve d7c39cc", "2026-11-30T20:23:18Z", head),
            ],
        )
        row = self._status_row(pr)
        self.assertEqual((row["review_verdict"], row["review_verdict_sha"]), ("APPROVED", "99c9472"))
        self.assertEqual(row["review_verdict_head"], "current")
        self.assertTrue(row["ready"], row["reasons"])
        self.assertEqual(row["reasons"], [])

    def test_status_approval_for_older_head_blocks(self) -> None:
        pr = self._pr(
            headRefOid=self.HEAD,
            reviews=[self._review(f"**Verdict: approve {self.PREVIOUS}**", "2026-11-30T04:44:15Z", self.PREVIOUS)],
        )
        row = self._status_row(pr)
        self.assertEqual(row["review_verdict"], "APPROVED")
        self.assertEqual(row["review_verdict_head"], "older")
        self.assertFalse(row["ready"])
        self.assertIn(f"approval is for an older head {self.PREVIOUS}", row["reasons"])

    def test_status_formal_approval_for_older_commit_blocks(self) -> None:
        pr = self._pr(
            headRefOid=self.HEAD,
            reviews=[self._review("LGTM", "2026-11-30T04:44:15Z", self.PREVIOUS, state="APPROVED")],
        )
        row = self._status_row(pr)
        self.assertEqual(row["review_verdict"], "APPROVED")
        self.assertEqual(row["review_verdict_head"], "older")
        self.assertFalse(row["ready"])
        self.assertIn(f"approval is for an older head {self.PREVIOUS}", row["reasons"])

    def test_status_changes_requested_for_head_blocks(self) -> None:
        pr = self._pr(
            headRefOid=self.HEAD,
            reviews=[self._review(f"**Verdict: request changes {self.HEAD}**", "2026-11-30T04:44:15Z", self.HEAD)],
        )
        row = self._status_row(pr)
        self.assertEqual(row["review_verdict"], "CHANGES_REQUESTED")
        self.assertEqual(row["review_verdict_head"], "current")
        self.assertFalse(row["ready"])
        self.assertIn("changes requested", row["reasons"])

    def test_status_latest_verdict_wins_on_same_sha(self) -> None:
        pr = self._pr(
            headRefOid=self.HEAD,
            reviews=[
                self._review(f"**Verdict: approve {self.HEAD}**", "2026-11-30T04:40:00Z", self.HEAD),
                self._review(f"**Verdict: request changes {self.HEAD}**", "2026-11-30T04:45:00Z", self.HEAD),
            ],
        )
        row = self._status_row(pr)
        self.assertEqual(row["review_verdict"], "CHANGES_REQUESTED")
        self.assertFalse(row["ready"])
        self.assertIn("changes requested", row["reasons"])

    def test_status_stale_approve_does_not_clear_head_bound_changes_requested(self) -> None:
        # pm's acceptance case (e): a COMMENTED approve for an older sha lands
        # after a changes-requested for the head; the head-bound block stands.
        pr = self._pr(
            headRefOid=self.HEAD,
            reviews=[
                self._review(f"**Verdict: request changes {self.HEAD}**", "2026-11-30T04:40:00Z", self.HEAD),
                self._review(f"**Verdict: approve {self.PREVIOUS}**", "2026-11-30T04:45:00Z", self.PREVIOUS),
            ],
        )
        row = self._status_row(pr)
        self.assertEqual(row["review_verdict"], "CHANGES_REQUESTED")
        self.assertEqual(row["review_verdict_head"], "current")
        self.assertFalse(row["ready"])
        self.assertIn("changes requested", row["reasons"])
        self.assertNotIn(f"approval is for an older head {self.PREVIOUS}", row["reasons"])

    def test_status_sha_less_verdict_stays_unbound(self) -> None:
        # A verdict that names no sha keeps applying to any head (unchanged).
        pr = self._pr(
            headRefOid=self.HEAD,
            reviews=[self._review("**Verdict: approve with non-blocking nits**", "2026-11-30T04:44:15Z")],
        )
        row = self._status_row(pr)
        self.assertEqual(row["review_verdict"], "APPROVED")
        self.assertEqual(row["review_verdict_sha"], "")
        self.assertEqual(row["review_verdict_head"], "unbound")
        self.assertTrue(row["ready"], row["reasons"])

    def test_status_still_rejects_unknown_slug(self) -> None:
        with mock.patch.object(cli, "_gh_json", side_effect=AssertionError("gh must not run")):
            with self.assertRaises(ConfigError):
                cli.cmd_pr(self._args(project="missing"))

    @staticmethod
    def _make_repo(path: Path, message: str) -> str:
        def git(*args: str) -> str:
            return subprocess.run(
                ["git", "-C", str(path), *args], capture_output=True, text=True, check=True
            ).stdout.strip()

        path.mkdir(parents=True, exist_ok=True)
        git("init", "-q", "-b", "main")
        git("config", "user.email", "test@example.com")
        git("config", "user.name", "Test")
        (path / "README.md").write_text(message + "\n", encoding="utf-8")
        git("add", "-A")
        git("commit", "-q", "-m", message)
        return git("rev-parse", "HEAD")

    def test_status_reports_each_projects_own_head(self) -> None:
        trees = {"alpha": self.home / "alpha", "beta": self.home / "beta"}
        heads = {slug: self._make_repo(path, slug) for slug, path in trees.items()}
        self.assertNotEqual(heads["alpha"], heads["beta"])
        (self.home / "system" / "config" / "org.json").write_text(
            json.dumps(
                {
                    "agents": {"main": {}, "ops": {}, "pm": {}},
                    "projects": {
                        slug: {"repo": f"example-org/{slug}", "path": str(trees[slug])}
                        for slug in trees
                    },
                    "schedules": [],
                }
            ),
            encoding="utf-8",
        )
        settings = Settings(home=self.home, file_env={}, env={"AGENTS_CHECKOUT_FETCH": "0"})
        for slug in trees:
            out = io.StringIO()
            with mock.patch.object(cli, "_gh_json", return_value=[]), mock.patch.object(
                cli, "_settings", return_value=settings
            ), mock.patch("sys.stdout", out):
                self.assertEqual(cli.cmd_pr(self._args(project=slug)), 0)
            checkout = json.loads(out.getvalue())["checkout"]
            self.assertEqual(checkout["path"], str(trees[slug]))
            self.assertEqual(checkout["head"], heads[slug])

    def test_status_flags_fallback_to_agents_checkout(self) -> None:
        missing = self.home / "projects" / "dev" / "UpstreamApp"
        (self.home / "system" / "config" / "org.json").write_text(
            json.dumps(
                {
                    "agents": {"main": {}},
                    "projects": {
                        "remote": {
                            "repo": "example-org/UpstreamApp",
                            "path": str(missing),
                            "site": "office",
                        }
                    },
                    "schedules": [],
                }
            ),
            encoding="utf-8",
        )
        settings = Settings(home=self.home, file_env={}, env={"AGENTS_CHECKOUT_FETCH": "0"})
        out = io.StringIO()
        with mock.patch.object(cli, "_gh_json", return_value=[]), mock.patch.object(
            cli, "_settings", return_value=settings
        ), mock.patch("sys.stdout", out):
            self.assertEqual(cli.cmd_pr(self._args(project="remote")), 0)
        payload = json.loads(out.getvalue())
        checkout = payload["checkout"]
        self.assertEqual(checkout["path"], str(self.home))
        self.assertTrue(checkout["fallback"])
        self.assertEqual(checkout["declared_path"], str(missing))
        self.assertEqual(checkout["declared_site"], "office")
        self.assertTrue(
            any("absent on this host" in warning for warning in payload["warnings"]),
            payload["warnings"],
        )

    def test_status_warns_when_project_checkout_is_stale(self) -> None:
        path = self.home / "stale"
        first = self._make_repo(path, "first")

        def git(*args: str) -> str:
            return subprocess.run(
                ["git", "-C", str(path), *args], capture_output=True, text=True, check=True
            ).stdout.strip()

        (path / "README.md").write_text("second\n", encoding="utf-8")
        git("commit", "-qam", "second")
        second = git("rev-parse", "HEAD")
        git("update-ref", "refs/remotes/origin/main", second)
        git("reset", "-q", "--hard", first)
        (self.home / "system" / "config" / "org.json").write_text(
            json.dumps(
                {
                    "agents": {"main": {}},
                    "projects": {"stale": {"repo": "example-org/stale", "path": str(path)}},
                    "schedules": [],
                }
            ),
            encoding="utf-8",
        )
        settings = Settings(home=self.home, file_env={}, env={"AGENTS_CHECKOUT_FETCH": "0"})
        out = io.StringIO()
        with mock.patch.object(cli, "_gh_json", return_value=[]), mock.patch.object(
            cli, "_settings", return_value=settings
        ), mock.patch("sys.stdout", out):
            self.assertEqual(cli.cmd_pr(self._args(project="stale")), 0)
        payload = json.loads(out.getvalue())
        checkout = payload["checkout"]
        self.assertEqual(checkout["path"], str(path))
        self.assertEqual(checkout["head"], first)
        self.assertEqual(checkout["origin_main"], second)
        self.assertEqual(checkout["behind"], 1)
        self.assertTrue(
            any("behind origin/main" in warning for warning in payload["warnings"]),
            payload["warnings"],
        )

    def test_status_surfaces_stale_checkout_policy(self) -> None:
        stale = {
            "branch": "main",
            "head": "a" * 40,
            "origin_main": "b" * 40,
            "behind": 5,
            "ahead": 0,
            "config_differs": True,
            "warnings": ["system/config/org.json differs from origin/main: policy stale"],
        }
        out = io.StringIO()
        with mock.patch.object(cli, "_gh_json", return_value=[self._pr()]), mock.patch.object(
            cli.checkout_guard, "inspect_policy", return_value=stale
        ), mock.patch("sys.stdout", out):
            self.assertEqual(cli.cmd_pr(self._args(project="agents")), 0)
        payload = json.loads(out.getvalue())
        self.assertTrue(payload["checkout"]["config_differs"])
        self.assertEqual(payload["checkout"]["behind"], 5)
        self.assertEqual(payload["warnings"], stale["warnings"])


class MergeGuardTests(OrgTestCase):
    """`guard merge` refuses a merge unless a lead asks and the PR is ready now.

    D-1080: eight 2026-12-01 merges landed before their approving verdict.
    Nothing in the repo refused them. This gate is the narrowest enforceable
    check that stays inside agentsctl: lead identity plus live readiness.
    """

    OLDER = "e9bff81922cf5fc4d7af1883c86b7ac02a776e9d"

    def setUp(self) -> None:
        super().setUp()
        config_dir = self.home / "system" / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "org.json").write_text(
            json.dumps(
                {
                    "agents": {
                        "pm": {"role": "Project lead"},
                        "ops": {"role": "Org infrastructure engineer"},
                        "implementer": {"role": "Software engineer"},
                    },
                    "projects": {
                        "agents": {
                            "repo": "Qwarkster/agents",
                            "path": str(self.home),
                            "lead": "pm",
                            "merge_policy": {"require_ci": False, "require_review": True},
                        }
                    },
                    "schedules": [],
                }
            ),
            encoding="utf-8",
        )

    def _args(self, **overrides) -> argparse.Namespace:
        payload = {
            "home": str(self.home),
            "guard_command": "merge",
            "project": "agents",
            "pr": 1081,
            "agent": "pm",
            "json": True,
        }
        payload.update(overrides)
        return argparse.Namespace(**payload)

    @staticmethod
    def _pr(**overrides) -> dict:
        pr = {
            "number": 1081,
            "title": "Add the merge gate",
            "author": {"login": "ops"},
            "headRefName": "agent/ops/merge-gate",
            "baseRefName": "main",
            "headRefOid": "a" * 40,
            "state": "OPEN",
            "isDraft": False,
            "mergeable": "MERGEABLE",
            "statusCheckRollup": [],
            "reviewDecision": "",
            "reviews": [
                {
                    "state": "COMMENTED",
                    "submittedAt": "2026-12-01T18:00:00Z",
                    "body": "**Review: approved**",
                }
            ],
            "body": "python3 -m unittest system.tests.test_core.MergeGuardTests -v\nOK",
            "url": "https://github.com/Qwarkster/agents/pull/1081",
        }
        pr.update(overrides)
        return pr

    def _run(self, args, cap=None):
        out = io.StringIO()
        with mock.patch.object(cli, "_gh_json", return_value=[self._pr()]) as fake_gh, mock.patch.object(
            cli, "_org_tooling_cap", return_value=cap
        ), mock.patch("sys.stdout", out):
            code = cli.cmd_guard_merge(args)
        return code, (json.loads(out.getvalue()) if out.getvalue().strip() else None), fake_gh

    def test_allows_lead_when_pr_is_ready(self) -> None:
        code, payload, fake_gh = self._run(self._args())
        self.assertEqual(code, 0)
        self.assertTrue(payload["allowed"])
        self.assertTrue(payload["ready"])
        self.assertEqual(payload["head"], "a" * 40)
        # Readiness is read live: a `pr view` call for this PR, no cached report.
        # (The allow also POSTs the required commit status through the same shim.)
        calls = [call.args[0][:4] for call in fake_gh.call_args_list]
        self.assertIn(["pr", "view", "1081", "-R"], calls)

    def test_refuses_ready_false(self) -> None:
        # The D-1080 case: an approving verdict exists, but for the head *before*
        # the pushed commits, so the live check must refuse.
        stale = self._pr(
            reviews=[
                {
                    "state": "COMMENTED",
                    "submittedAt": "2026-12-01T17:00:00Z",
                    "body": f"**Review: approved** {MergeGuardTests.OLDER}",
                }
            ]
        )
        out = io.StringIO()
        with mock.patch.object(cli, "_gh_json", return_value=[stale]), mock.patch("sys.stdout", out):
            code = cli.cmd_guard_merge(self._args())
        payload = json.loads(out.getvalue())
        self.assertEqual(code, 1)
        self.assertFalse(payload["allowed"])
        self.assertFalse(payload["ready"])
        self.assertIn(f"older head {self.OLDER}", payload["reason"])

    def test_refuses_unreviewed_pr(self) -> None:
        pr = self._pr(reviews=[])
        out = io.StringIO()
        with mock.patch.object(cli, "_gh_json", return_value=[pr]), mock.patch("sys.stdout", out):
            code = cli.cmd_guard_merge(self._args())
        payload = json.loads(out.getvalue())
        self.assertEqual(code, 1)
        self.assertIn("review none", payload["reasons"])

    def test_follows_project_merge_policy(self) -> None:
        # A project with require_review off makes an unreviewed PR ready; the
        # guard must follow the project policy, not a hard-coded one.
        pr = self._pr(reviews=[])
        args = self._args()
        config = json.loads((self.home / "system" / "config" / "org.json").read_text())
        config["projects"]["agents"]["merge_policy"] = {"require_ci": False}
        (self.home / "system" / "config" / "org.json").write_text(json.dumps(config))
        out = io.StringIO()
        with mock.patch.object(cli, "_gh_json", return_value=[pr]), mock.patch("sys.stdout", out):
            code = cli.cmd_guard_merge(args)
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out.getvalue())["allowed"])

    def test_refuses_non_lead(self) -> None:
        code, payload, fake_gh = self._run(self._args(agent="implementer"))
        self.assertEqual(code, 1)
        self.assertFalse(payload["allowed"])
        self.assertIn("is not a lead", payload["reason"])
        self.assertFalse(fake_gh.called, "a non-lead is refused before any gh call")

    def test_refuses_unconfigured_caller(self) -> None:
        code, payload, _ = self._run(self._args(agent="stranger"))
        self.assertEqual(code, 1)
        self.assertIn("not a configured agent", payload["reason"])

    def test_allows_role_lead_when_not_the_configured_lead(self) -> None:
        config = json.loads((self.home / "system" / "config" / "org.json").read_text())
        config["agents"]["main"] = {"role": "Lead"}
        (self.home / "system" / "config" / "org.json").write_text(json.dumps(config))
        code, payload, _ = self._run(self._args(agent="main"))
        self.assertEqual(code, 0)
        self.assertTrue(payload["allowed"])

    def test_refuses_merged_or_closed_pr(self) -> None:
        for state in ("MERGED", "CLOSED"):
            out = io.StringIO()
            with mock.patch.object(cli, "_gh_json", return_value=[self._pr(state=state)]), mock.patch(
                "sys.stdout", out
            ):
                code = cli.cmd_guard_merge(self._args())
            self.assertEqual(code, 1, state)
            self.assertIn("not an open PR", json.loads(out.getvalue())["reason"])

    def test_refuses_draft_and_conflict(self) -> None:
        for overrides, needle in (
            ({"isDraft": True}, "draft"),
            ({"mergeable": "CONFLICTING"}, "mergeable=conflicting"),
        ):
            out = io.StringIO()
            with mock.patch.object(cli, "_gh_json", return_value=[self._pr(**overrides)]), mock.patch(
                "sys.stdout", out
            ):
                code = cli.cmd_guard_merge(self._args())
            self.assertEqual(code, 1)
            self.assertIn(needle, json.loads(out.getvalue())["reason"])

    def test_unreadable_pr_refuses_instead_of_allowing(self) -> None:
        out = io.StringIO()
        with mock.patch.object(cli, "_gh_json", side_effect=RuntimeError("gh: HTTP 502")), mock.patch(
            "sys.stdout", out
        ):
            code = cli.cmd_guard_merge(self._args())
        self.assertEqual(code, 1)
        self.assertIn("cannot read PR", json.loads(out.getvalue())["reason"])

    def test_unknown_project_is_a_usage_error(self) -> None:
        with self.assertRaises(cli.ConfigError):
            cli.cmd_guard_merge(self._args(project="nope"))

    def test_project_lead_must_be_in_tool_guards(self) -> None:
        # guard merge accepts the project lead; the hook only accepts
        # tool_guards.lead_agents. Config load refuses the drift instead of
        # letting the gate pass and the hook deny the same merge.
        path = self.home / "system" / "config" / "org.json"
        config = json.loads(path.read_text())
        config["tool_guards"] = {"lead_agents": ["main"]}
        path.write_text(json.dumps(config), encoding="utf-8")
        with self.assertRaisesRegex(ConfigError, "tool_guards.lead_agents"):
            Org.load(path)
        config["tool_guards"]["lead_agents"] = ["main", "pm"]
        path.write_text(json.dumps(config), encoding="utf-8")
        self.assertEqual(Org.load(path).project("agents").lead, "pm")

    def test_absent_tool_guards_block_still_enforces_the_lead_invariant(self) -> None:
        # guard-tool.py falls back to DEFAULTS["lead_agents"] when the block is
        # absent, so an absent block must not skip the load-time cross-check.
        path = self.home / "system" / "config" / "org.json"
        config = json.loads(path.read_text())
        config.pop("tool_guards", None)
        path.write_text(json.dumps(config), encoding="utf-8")
        self.assertEqual(Org.load(path).project("agents").lead, "pm")
        config["projects"]["agents"]["lead"] = "ops"
        path.write_text(json.dumps(config), encoding="utf-8")
        with self.assertRaisesRegex(ConfigError, "tool_guards.lead_agents"):
            Org.load(path)

    def test_padded_lead_agent_entries_are_normalised_at_load(self) -> None:
        # guard-tool.py strips the entries too, so padding must not pass load
        # and then fail the hook.
        path = self.home / "system" / "config" / "org.json"
        config = json.loads(path.read_text())
        config["tool_guards"] = {"lead_agents": [" main ", " pm "]}
        path.write_text(json.dumps(config), encoding="utf-8")
        self.assertEqual(Org.load(path).project("agents").lead, "pm")

    def test_role_lead_outside_tool_guards_is_refused(self) -> None:
        # caller_is_lead() also accepts an agent whose role names a lead, so
        # that agent must be in lead_agents or the gate passes and the hook denies.
        path = self.home / "system" / "config" / "org.json"
        config = json.loads(path.read_text())
        config["agents"]["ops"]["role"] = "Project lead"
        path.write_text(json.dumps(config), encoding="utf-8")
        with self.assertRaisesRegex(ConfigError, "lead role"):
            Org.load(path)

    def test_runs_fallback_retries_without_rollup_and_uses_the_head_sha(self) -> None:
        # A token without checks:read 403s the whole `pr view` query on
        # statusCheckRollup. The retry must drop only that field and read
        # Actions runs pinned to the head SHA.
        config_path = self.home / "system" / "config" / "org.json"
        config = json.loads(config_path.read_text())
        config["projects"]["agents"]["merge_policy"] = {"require_ci": True, "require_review": False}
        config_path.write_text(json.dumps(config), encoding="utf-8")
        pr = self._pr()
        pr.pop("statusCheckRollup")
        calls = []

        def fake_gh(args):
            calls.append(list(args))
            if len(calls) == 1:
                raise RuntimeError("gh: HTTP 403 statusCheckRollup needs checks:read")
            return [dict(pr)]

        out = io.StringIO()
        with mock.patch.object(cli, "_gh_json", side_effect=fake_gh), mock.patch.object(
            cli,
            "runs_rollup",
            return_value=[{"name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"}],
        ) as fake_runs, mock.patch("sys.stdout", out):
            code = cli.cmd_guard_merge(self._args())
        payload = json.loads(out.getvalue())
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["ready"])
        self.assertIn("statusCheckRollup", calls[0][calls[0].index("--json") + 1])
        self.assertNotIn("statusCheckRollup", calls[1][calls[1].index("--json") + 1])
        fake_runs.assert_called_once_with("Qwarkster/agents", "agent/ops/merge-gate", "a" * 40)

    def test_runs_fallback_fails_closed_when_runs_are_unreadable(self) -> None:
        config_path = self.home / "system" / "config" / "org.json"
        config = json.loads(config_path.read_text())
        config["projects"]["agents"]["merge_policy"] = {"require_ci": True, "require_review": False}
        config_path.write_text(json.dumps(config), encoding="utf-8")
        pr = self._pr()
        pr.pop("statusCheckRollup")
        out = io.StringIO()
        with mock.patch.object(
            cli,
            "_gh_json",
            side_effect=[RuntimeError("gh: HTTP 403 statusCheckRollup"), [dict(pr)]],
        ), mock.patch.object(cli, "runs_rollup", return_value=None), mock.patch.object(
            cli, "_post_guard_status", return_value={"posted": True, "state": "failure"}
        ), mock.patch("sys.stdout", out):
            code = cli.cmd_guard_merge(self._args())
        payload = json.loads(out.getvalue())
        self.assertEqual(code, 1)
        self.assertFalse(payload["ready"])
        self.assertIn("no ci checks", payload["reasons"])

    # -- W6 cap gate (2026-12-02 #1099: ready=true while 412/60 was merged) ----

    @staticmethod
    def _cap(**overrides) -> dict:
        payload = {
            "repo": "Qwarkster/agents",
            "org_tooling": 412,
            "limits": {"per_day": 12, "per_week": 60},
            "over": {"day": False, "week": True},
            "since": "2026-11-25T00:00:00Z",
            "source": "cache",
        }
        payload.update(overrides)
        return payload

    def _write_exception(self, value: str) -> None:
        path = self.home / "shared" / "memory" / "facts.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "# Shared facts\n\n"
            f"- [2026-12-02] staffing.org-tooling-cap-exception — {value} (from resources)\n",
            encoding="utf-8",
        )

    def _run_capped(self, cap, pr=None, agent="pm", enforced=True):
        out = io.StringIO()
        with mock.patch.object(cli, "_gh_json", return_value=[pr or self._process_pr()]), mock.patch.object(
            cli, "_org_tooling_cap", return_value=cap
        ), mock.patch.object(
            cli.org_cap, "cap_enforced", return_value=enforced
        ), mock.patch("sys.stdout", out):
            code = cli.cmd_guard_merge(self._args(agent=agent))
        return code, json.loads(out.getvalue())

    def _process_pr(self) -> dict:
        return self._pr(files=[{"path": "system/agentsctl/cli.py"}])

    def test_refuses_over_cap_process_merge_without_exception(self) -> None:
        code, payload = self._run_capped(self._cap())
        self.assertEqual(code, 1, payload)
        self.assertFalse(payload["allowed"])
        self.assertTrue(payload["ready"], "readiness alone was the hole this gate closes")
        self.assertEqual(payload["cap"]["classification"], "process")
        self.assertIn("W6 cap", payload["reason"])
        self.assertIn("no staffing.org-tooling-cap-exception entry", payload["reason"])
        self.assertIn("60", payload["reason"])

    def test_cap_retired_allows_over_cap_process_merge(self) -> None:
        # Human decision 2026-12-05 (msg_179651541884782352f): the merge cap is
        # gone, so even an over-cap PROCESS merge must pass with the gate
        # retired, and the counter must not even be consulted.
        out = io.StringIO()
        with mock.patch.object(cli, "_gh_json", return_value=[self._process_pr()]), mock.patch.object(
            cli, "_org_tooling_cap", return_value=self._cap()
        ) as fake_cap, mock.patch("sys.stdout", out):
            code = cli.cmd_guard_merge(self._args(agent="pm"))
        payload = json.loads(out.getvalue())
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["allowed"])
        self.assertFalse(payload["cap"]["enforced"])
        self.assertNotIn("W6 cap", payload["reason"])
        fake_cap.assert_not_called()

    def test_retired_cap_ignores_exception_key_and_refusals(self) -> None:
        # The exception path is inert while the gate is off: even a REFUSED block
        # naming this PR must not be read, because volume does not gate a merge.
        self._write_exception(
            f"REFUSED #1081 at head {'a' * 40} — rule 6: no merge while over cap"
        )
        out = io.StringIO()
        with mock.patch.object(cli, "_gh_json", return_value=[self._process_pr()]), mock.patch.object(
            cli, "_org_tooling_cap", return_value=self._cap()
        ) as fake_cap, mock.patch.object(
            cli, "_cap_exception_state"
        ) as fake_exception, mock.patch("sys.stdout", out):
            code = cli.cmd_guard_merge(self._args(agent="pm"))
        payload = json.loads(out.getvalue())
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["allowed"])
        self.assertFalse(payload["cap"]["enforced"])
        fake_cap.assert_not_called()
        fake_exception.assert_not_called()

    def test_cap_gate_reads_a_live_count_not_the_cache(self) -> None:
        # A burst inside one 600 s cache window would each read the count from
        # before the previous merge, so the gate must ask gh, not the cache.
        out = io.StringIO()
        with mock.patch.object(cli, "_gh_json", return_value=[self._process_pr()]), mock.patch.object(
            cli, "_org_tooling_cap", return_value=self._cap()
        ) as fake_cap, mock.patch.object(
            cli.org_cap, "cap_enforced", return_value=True
        ), mock.patch("sys.stdout", out):
            cli.cmd_guard_merge(self._args(agent="pm"))
        self.assertTrue(fake_cap.call_args.kwargs.get("refresh"))

    def test_allows_over_cap_process_merge_with_head_bound_exception(self) -> None:
        self._write_exception(f"Qwarkster/agents#1081 at head {'a' * 40} ONLY (human msg_x).")
        code, payload = self._run_capped(self._cap())
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["allowed"])
        self.assertTrue(payload["cap"]["exception"]["head_bound"])

    def test_exception_for_another_pr_does_not_allow(self) -> None:
        self._write_exception(f"Qwarkster/agents#1094 at head {'a' * 40} ONLY.")
        code, payload = self._run_capped(self._cap())
        self.assertEqual(code, 1)
        self.assertFalse(payload["cap"]["exception"]["names_pr"])
        self.assertIn("does not name #1081", payload["reason"])

    def test_exception_not_bound_to_the_current_head_does_not_allow(self) -> None:
        self._write_exception("Qwarkster/agents#1081 (no head recorded).")
        code, payload = self._run_capped(self._cap())
        self.assertEqual(code, 1)
        self.assertFalse(payload["cap"]["exception"]["head_bound"])
        self.assertIn("not bound to head", payload["reason"])

    def test_exception_bound_to_a_moved_head_does_not_allow(self) -> None:
        # A newer push invalidates the head the exception named; merging on the
        # old binding is the "ready=true while over cap" hole in another shape.
        self._write_exception(f"Qwarkster/agents#1081 at head {self.OLDER} ONLY.")
        code, payload = self._run_capped(self._cap())
        self.assertEqual(code, 1)
        self.assertFalse(payload["cap"]["exception"]["head_bound"])
        self.assertIn("not bound to head", payload["reason"])

    def _write_fact_lines(self, *keys_and_values: tuple[str, str]) -> None:
        path = self.home / "shared" / "memory" / "facts.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        entries = "".join(
            f"- [2026-12-05] {key} — {value} (from resources)\n"
            for key, value in keys_and_values
        )
        path.write_text("# Shared facts\n\n" + entries, encoding="utf-8")

    def test_prefix_key_grant_does_not_allow(self) -> None:
        # 2026-12-05 #1145: a retro key that merely STARTS with the exception
        # key was read as an exception because `[—-]` matched the key's own
        # hyphen, and its value names a PR at a head. Prefix text is not a grant.
        retro = (
            "staffing.org-tooling-cap-exception-retro-r6-17-1146-"
            "d0b5ce4-ed3131e-2026-12-05"
        )
        self._write_fact_lines(
            (
                retro,
                f"RETROACTIVE rule-6 approval of Qwarkster/agents#1081 at head "
                f"{'a' * 40}; #1145 stays cap-held with no exception.",
            )
        )
        code, payload = self._run_capped(self._cap())
        self.assertEqual(code, 1, payload)
        self.assertFalse(payload["allowed"])
        self.assertFalse(payload["cap"]["exception"]["present"])
        self.assertFalse(payload["cap"]["exception"]["names_pr"])
        self.assertFalse(payload["cap"]["exception"]["head_bound"])
        self.assertIn("no staffing.org-tooling-cap-exception entry", payload["reason"])

    def test_retro_index_prefix_key_grant_does_not_allow(self) -> None:
        # The approval-index key is the same collision in its shorter form.
        self._write_fact_lines(
            (
                "staffing.org-tooling-cap-exception-retro-approval-index-2026-12-05",
                f"APPROVAL INDEX: Qwarkster/agents#1081 at head {'a' * 40} ALLOWED",
            )
        )
        code, payload = self._run_capped(self._cap())
        self.assertEqual(code, 1, payload)
        self.assertFalse(payload["allowed"])
        self.assertFalse(payload["cap"]["exception"]["names_pr"])
        self.assertFalse(payload["cap"]["exception"]["head_bound"])

    def test_exact_key_grant_still_allows_with_prefix_lines_present(self) -> None:
        # The boundary must not stop reading the real key when prefix lines exist.
        self._write_fact_lines(
            (
                "staffing.org-tooling-cap-exception-retro-r6-17-1146-2026-12-05",
                f"Qwarkster/agents#1094 at head {self.OLDER} irrelevant retro entry",
            ),
            (
                "staffing.org-tooling-cap-exception",
                f"Qwarkster/agents#1081 at head {'a' * 40} ONLY (human msg_x).",
            ),
        )
        code, payload = self._run_capped(self._cap())
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["allowed"])
        self.assertTrue(payload["cap"]["exception"]["head_bound"])

    def test_exact_key_refused_still_denies_with_a_prefix_grant_present(self) -> None:
        # A REFUSED under the exact key denies; a prefix grant beside it is not
        # read at all and cannot outrank the refusal.
        self._write_fact_lines(
            (
                "staffing.org-tooling-cap-exception-retro-r6-17-1146-2026-12-05",
                f"Qwarkster/agents#1081 at head {'a' * 40} ALLOWED (retro, not a grant)",
            ),
            (
                "staffing.org-tooling-cap-exception",
                "REFUSED Qwarkster/agents#1081 at head " + "a" * 7 + " — human said no",
            ),
        )
        code, payload = self._run_capped(self._cap())
        self.assertEqual(code, 1, payload)
        self.assertFalse(payload["allowed"])
        self.assertTrue(payload["cap"]["exception"]["refused"])

    def test_prefix_key_refused_does_not_deny(self) -> None:
        # Neither direction of the collision is read: a REFUSED under a prefix
        # key must not deny, so an exact-key head-bound grant still allows.
        self._write_fact_lines(
            (
                "staffing.org-tooling-cap-exception-retro-r6-17-1146-2026-12-05",
                "REFUSED Qwarkster/agents#1081 at head " + "a" * 7 + " (prefix, not read)",
            ),
            (
                "staffing.org-tooling-cap-exception",
                f"Qwarkster/agents#1081 at head {'a' * 40} ONLY (human msg_x).",
            ),
        )
        code, payload = self._run_capped(self._cap())
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["allowed"])
        self.assertTrue(payload["cap"]["exception"]["head_bound"])

    def test_refused_marker_on_a_continuation_line_still_denies(self) -> None:
        # GUARDS.md advertises "a header plus continuation lines" for the fact,
        # and a hand-written markdown fact really can wrap. The continuation
        # must reach the matcher, or a REFUSED header whose PR is named below
        # it reads as an exception with no PR and the gate allows the merge.
        path = self.home / "shared" / "memory" / "facts.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "# Shared facts\n\n"
            f"- [2026-12-02] staffing.org-tooling-cap-exception — REFUSED\n"
            f"  Qwarkster/agents#1081 at head {'a' * 40} — the human said no\n",
            encoding="utf-8",
        )
        code, payload = self._run_capped(self._cap())
        self.assertEqual(code, 1, payload)
        self.assertFalse(payload["allowed"])
        self.assertTrue(payload["cap"]["exception"]["refused"])

    def test_refused_marker_appended_to_an_existing_entry_still_denies(self) -> None:
        # A reversal is often appended as a continuation line of an existing
        # multi-paragraph grant entry. Joining the continuation with a space
        # erased the line break `_refused_blocks` keys on, so the grant allowed.
        path = self.home / "shared" / "memory" / "facts.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "# Shared facts\n\n"
            f"- [2026-12-02] staffing.org-tooling-cap-exception — "
            f"Qwarkster/agents#1081 at head {'a' * 40} ALLOWED (earlier grant)\n"
            f"  REFUSED #1081 at head {'a' * 7} — human reversed it, do not merge\n",
            encoding="utf-8",
        )
        code, payload = self._run_capped(self._cap())
        self.assertEqual(code, 1, payload)
        self.assertFalse(payload["allowed"])
        self.assertTrue(payload["cap"]["exception"]["refused"])
        self.assertIn("REFUSED", payload["reason"])

    def test_listed_files_below_changed_files_is_unclassifiable(self) -> None:
        # gh lists at most 100 files, so a truncated list can look complete.
        # changedFiles closes it: fewer listed paths than changed is unknown.
        code, payload = self._run_capped(
            self._cap(),
            pr=self._pr(files=[{"path": "system/agentsctl/cli.py"}], changedFiles=150),
        )
        self.assertEqual(code, 1, payload)
        self.assertEqual(payload["cap"]["classification"], "unknown")
        self.assertIn("cannot be classified", payload["reason"])

    def test_allows_product_merge_while_over_cap(self) -> None:
        code, payload = self._run_capped(
            self._cap(), pr=self._pr(files=[{"path": "src/app.py"}])
        )
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["cap"]["classification"], "product")

    def test_allows_process_merge_when_not_over_cap(self) -> None:
        code, payload = self._run_capped(self._cap(over={"day": False, "week": False}))
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["allowed"])

    def test_refuses_when_the_cap_count_cannot_be_read(self) -> None:
        code, payload = self._run_capped(self._cap(error="gh: HTTP 502"))
        self.assertEqual(code, 1)
        self.assertIn("cannot read the W6 cap", payload["reason"])

    def test_refuses_unclassifiable_pr_while_over_cap(self) -> None:
        code, payload = self._run_capped(self._cap(), pr=self._pr(files=[]))
        self.assertEqual(code, 1)
        self.assertEqual(payload["cap"]["classification"], "unknown")
        self.assertIn("cannot be classified", payload["reason"])

    def _write_exception_lines(self, *values: str) -> None:
        path = self.home / "shared" / "memory" / "facts.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        entries = "".join(
            f"- [2026-12-02] staffing.org-tooling-cap-exception — {value} (from resources)\n"
            for value in values
        )
        path.write_text("# Shared facts\n\n" + entries, encoding="utf-8")

    def test_refused_marker_denies_even_with_a_later_appositive_grant(self) -> None:
        # #1097/#1099: the human refused, a grant line was written afterwards, and
        # only grant text was read. The machine-readable header is a hard deny.
        head = "a" * 40
        self._write_exception_lines(
            f"REFUSED #1081 at head {head[:7]} — human OPTION A, do not merge while over cap",
            f"Qwarkster/agents#1081 at head {head} ALLOWED (grant written after the refusal)",
        )
        code, payload = self._run_capped(self._cap())
        self.assertEqual(code, 1, payload)
        self.assertFalse(payload["allowed"])
        self.assertTrue(payload["cap"]["exception"]["refused"])
        self.assertTrue(
            payload["cap"]["exception"]["head_bound"],
            "the later grant would allow on its own; the REFUSED block must outrank it",
        )
        self.assertIn("REFUSED", payload["reason"])

    def test_refused_marker_for_another_pr_does_not_deny(self) -> None:
        self._write_exception_lines(
            "REFUSED #1097 at head " + "b" * 7 + " — not this PR",
            f"Qwarkster/agents#1081 at head {'a' * 40} ONLY.",
        )
        code, payload = self._run_capped(self._cap())
        self.assertEqual(code, 0, payload)
        self.assertFalse(payload["cap"]["exception"]["refused"])

    def test_allowed_merge_records_run_id_agent_and_head(self) -> None:
        message_id = self.enqueue(to="pm")
        run_id = "run_test_merge_intent"
        self.conn.execute(
            "INSERT INTO runs (id, message_id, agent, status, started_at) VALUES (?, ?, ?, ?, ?)",
            (run_id, message_id, "pm", "running", "2026-12-02T00:00:00Z"),
        )
        self.conn.commit()
        code, payload = self._run_capped(self._cap(over={"day": False, "week": False}))
        self.assertEqual(code, 0, payload)
        path = self.home / "runtime" / "out" / run_id / "merge-intent.jsonl"
        self.assertTrue(path.is_file(), payload)
        lines = path.read_text(encoding="utf-8").splitlines()
        record = json.loads(lines[-1])
        self.assertEqual(record["run_id"], run_id)
        self.assertEqual(record["agent"], "pm")
        self.assertEqual(record["pr"], 1081)
        self.assertEqual(record["head"], "a" * 40)
        self.assertEqual(record["event"], "merge-intent")
        self.assertEqual(payload["merge_intent"]["path"], str(path))

    def test_refused_merge_records_no_intent_line(self) -> None:
        message_id = self.enqueue(to="pm")
        run_id = "run_test_no_intent"
        self.conn.execute(
            "INSERT INTO runs (id, message_id, agent, status, started_at) VALUES (?, ?, ?, ?, ?)",
            (run_id, message_id, "pm", "running", "2026-12-02T00:00:00Z"),
        )
        self.conn.commit()
        code, payload = self._run_capped(self._cap())
        self.assertEqual(code, 1, payload)
        self.assertFalse(
            (self.home / "runtime" / "out" / run_id / "merge-intent.jsonl").exists(),
            "a refused merge never becomes a merge attempt",
        )

    # -- required commit status (2026-12-02 human decision, option B) ----------
    # `guard/org-tooling-cap` becomes a required status on main, posted only by
    # this command: success on an allow, failure on a refusal. Absence of the
    # status is the fail-closed case for a caller that skips the gate.

    def _status_recorder(self, *, posted: bool = True, error: str | None = None):
        calls: list[dict] = []

        def fake(repo, sha, state, description):
            calls.append({"repo": repo, "sha": sha, "state": state, "description": description})
            outcome = {
                "context": cli.GUARD_STATUS_CONTEXT,
                "state": state,
                "sha": sha,
                "posted": posted,
            }
            if error:
                outcome["error"] = error
            return outcome

        return calls, fake

    def _run_guard(self, cap, fake, pr=None, agent="pm"):
        out = io.StringIO()
        with mock.patch.object(cli, "_gh_json", return_value=[pr or self._process_pr()]), mock.patch.object(
            cli, "_org_tooling_cap", return_value=cap
        ), mock.patch.object(
            cli.org_cap, "cap_enforced", return_value=True
        ), mock.patch.object(cli, "_post_guard_status", side_effect=fake), mock.patch(
            "sys.stdout", out
        ):
            code = cli.cmd_guard_merge(self._args(agent=agent))
        return code, (json.loads(out.getvalue()) if out.getvalue().strip() else None)

    def test_allowed_merge_posts_success_status_on_the_head(self) -> None:
        calls, fake = self._status_recorder()
        code, payload = self._run_guard(None, fake)
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["allowed"])
        self.assertEqual(len(calls), 1, calls)
        self.assertEqual(calls[0]["state"], "success")
        self.assertEqual(calls[0]["repo"], "Qwarkster/agents")
        self.assertEqual(calls[0]["sha"], "a" * 40)
        self.assertIn("PR #1081", calls[0]["description"])
        self.assertIn("a" * 12, calls[0]["description"])
        self.assertIn("ready=true", calls[0]["description"])
        self.assertTrue(payload["cap"]["status_posted"])
        self.assertEqual(payload["cap"]["status_state"], "success")

    def test_cap_refusal_posts_failure_status(self) -> None:
        calls, fake = self._status_recorder()
        code, payload = self._run_guard(self._cap(), fake)
        self.assertEqual(code, 1, payload)
        self.assertFalse(payload["allowed"])
        self.assertEqual([call["state"] for call in calls], ["failure"], calls)
        self.assertIn("W6 cap", calls[0]["description"])
        self.assertTrue(payload["cap"]["status_posted"])
        self.assertEqual(payload["cap"]["status_state"], "failure")

    def test_unreadable_cap_posts_failure_status(self) -> None:
        # An uncountable/unreadable input is a refusal, so the merge must stay
        # blocked, not fall through with no status (which would read as Expected).
        calls, fake = self._status_recorder()
        code, payload = self._run_guard(self._cap(error="gh: HTTP 502"), fake)
        self.assertEqual(code, 1, payload)
        self.assertEqual([call["state"] for call in calls], ["failure"], calls)
        self.assertIn("cannot read the W6 cap", calls[0]["description"])

    def test_refused_merge_never_posts_success(self) -> None:
        stale = self._pr(
            reviews=[
                {
                    "state": "COMMENTED",
                    "submittedAt": "2026-12-01T17:00:00Z",
                    "body": f"**Review: approved** {self.OLDER}",
                }
            ]
        )
        calls, fake = self._status_recorder()
        code, payload = self._run_guard(None, fake, pr=stale)
        self.assertEqual(code, 1, payload)
        self.assertNotIn("success", [call["state"] for call in calls], calls)
        self.assertEqual([call["state"] for call in calls], ["failure"], calls)

    def test_success_status_failure_turns_allow_into_refusal(self) -> None:
        # If the success status cannot land, GitHub would block the merge on the
        # missing required check, so a bare exit 0 would be a lie. Refuse instead.
        calls, fake = self._status_recorder(
            posted=False, error="gh: HTTP 403 Resource not accessible by integration"
        )
        code, payload = self._run_guard(None, fake)
        self.assertEqual(code, 1, payload)
        self.assertFalse(payload["allowed"])
        self.assertIn("cannot post", payload["reason"])
        self.assertEqual([call["state"] for call in calls], ["success", "failure"], calls)
        self.assertFalse(payload["cap"]["status_posted"])

    def test_non_org_repo_posts_no_status(self) -> None:
        config_path = self.home / "system" / "config" / "org.json"
        config = json.loads(config_path.read_text())
        config["projects"]["elsewhere"] = {
            "repo": "example-org/elsewhere",
            "lead": "pm",
            "merge_policy": {"require_ci": False},
        }
        config_path.write_text(json.dumps(config), encoding="utf-8")
        calls, fake = self._status_recorder()
        out = io.StringIO()
        with mock.patch.object(cli, "_gh_json", return_value=[self._pr()]), mock.patch.object(
            cli, "_org_tooling_cap", return_value=None
        ), mock.patch.object(cli, "_post_guard_status", side_effect=fake), mock.patch(
            "sys.stdout", out
        ):
            code = cli.cmd_guard_merge(self._args(project="elsewhere"))
        self.assertEqual(code, 0, out.getvalue())
        self.assertEqual(calls, [], "only the org repo carries the required context")

    def test_post_guard_status_refuses_unknown_state_without_a_gh_call(self) -> None:
        with mock.patch.object(cli, "_gh_json") as fake_gh:
            outcome = cli._post_guard_status("Qwarkster/agents", "a" * 40, "pending", "x")
        self.assertFalse(outcome["posted"])
        self.assertFalse(fake_gh.called, "an unknown state must not reach gh")

    def test_parser_wires_guard_merge(self) -> None:
        args = cli.build_parser().parse_args(["guard", "merge", "agents", "--pr", "1081"])
        self.assertIs(args.func, cli.cmd_guard_merge)
        self.assertEqual((args.project, args.pr), ("agents", 1081))
        self.assertFalse(args.json)
        with mock.patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
            cli.build_parser().parse_args(["guard", "merge", "agents"])


class PrIntentOverlapTests(OrgTestCase):
    """SI-054: advisory intent-overlap report on pr status.

    A pair is reported only when both signals agree: a shared changed path and
    overlapping title intent. Overlaps must never move `ready`.
    """

    def setUp(self) -> None:
        super().setUp()
        config_dir = self.home / "system" / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "org.json").write_text(
            json.dumps(
                {
                    "agents": {"main": {}},
                    # pr status resolves --repo to a registered project, so the
                    # fixture repo is registered with the default policy.
                    "projects": {"fixture": {"repo": "o/r", "lead": "main"}},
                    "schedules": [],
                }
            ),
            encoding="utf-8",
        )

    def _args(self, **overrides) -> argparse.Namespace:
        payload = {
            "home": str(self.home),
            "pr_command": "status",
            "project": None,
            "repo": "o/r",
            "lead": None,
            "limit": 20,
            "state": "open",
            "base": None,
            "search": None,
            "json": True,
        }
        payload.update(overrides)
        return argparse.Namespace(**payload)

    @staticmethod
    def _pr(number: int, title: str, **overrides) -> dict:
        pr = {
            "number": number,
            "title": title,
            "author": {"login": "implementer"},
            "headRefName": f"agent/implementer/pr-{number}",
            "baseRefName": "main",
            "isDraft": False,
            "mergeable": "MERGEABLE",
            "statusCheckRollup": [{"conclusion": "SUCCESS"}],
            "reviewDecision": "APPROVED",
            "body": "python3 -m unittest system.tests.test_core.PrIntentOverlapTests -v\nOK",
            "url": f"https://github.com/o/r/pull/{number}",
            "updatedAt": "2026-11-22T12:00:00Z",
        }
        pr.update(overrides)
        return pr

    def _status(self, prs, files=None):
        files = files or {}

        def fake_gh(args):
            if args[:2] == ["pr", "list"]:
                return prs
            if args[:2] == ["pr", "view"]:
                number = int(args[2])
                return [{"files": [{"path": path} for path in files.get(number, [])]}]
            raise AssertionError(args)

        out = io.StringIO()
        with mock.patch.object(cli, "_gh_json", side_effect=fake_gh), mock.patch("sys.stdout", out):
            self.assertEqual(cli.cmd_pr(self._args()), 0)
        return json.loads(out.getvalue())

    def test_same_path_and_intent_is_reported(self) -> None:
        payload = self._status(
            [
                self._pr(1, "Add PR intent overlap report"),
                self._pr(2, "PR intent overlap report wiring"),
            ],
            {1: ["system/agentsctl/cli.py"], 2: ["system/agentsctl/cli.py"]},
        )
        rows = {row["number"]: row for row in payload["prs"]}
        self.assertEqual([item["number"] for item in rows[1]["overlaps"]], [2])
        self.assertEqual([item["number"] for item in rows[2]["overlaps"]], [1])
        self.assertEqual(rows[1]["overlaps"][0]["shared_paths"], ["system/agentsctl/cli.py"])
        self.assertIn("intent", rows[1]["overlaps"][0]["shared_intent"])
        # Advisory only: both PRs stay ready.
        self.assertTrue(rows[1]["ready"])
        self.assertTrue(rows[2]["ready"])
        self.assertTrue(any("#1" in line and "#2" in line for line in payload["warnings"]))

    def test_different_paths_are_not_reported(self) -> None:
        payload = self._status(
            [
                self._pr(1, "Add PR intent overlap report"),
                self._pr(2, "PR intent overlap report wiring"),
            ],
            {1: ["system/agentsctl/cli.py"], 2: ["system/agentsctl/overlap.py"]},
        )
        self.assertEqual([row["overlaps"] for row in payload["prs"]], [[], []])
        self.assertNotIn("warnings", payload)

    def test_single_pr_has_no_overlap_or_warning(self) -> None:
        def fake_gh(args):
            if args[:2] == ["pr", "list"]:
                return [self._pr(1, "Add PR intent overlap report")]
            raise AssertionError(f"a single PR needs no file lookup: {args}")

        out = io.StringIO()
        with mock.patch.object(cli, "_gh_json", side_effect=fake_gh), mock.patch("sys.stdout", out):
            self.assertEqual(cli.cmd_pr(self._args()), 0)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["prs"][0]["overlaps"], [])
        self.assertNotIn("warnings", payload)


class PrOverlapVerbTests(OrgTestCase):
    """SI-054 wave 2: standalone advisory ``pr overlap`` verb.

    It reuses the overlap computation behind ``pr status`` and must never
    change a readiness decision or a ``pr has-work`` exit code.
    """

    def setUp(self) -> None:
        super().setUp()
        config_dir = self.home / "system" / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "org.json").write_text(
            json.dumps(
                {
                    "agents": {"main": {}},
                    # pr status resolves --repo to a registered project, so the
                    # fixture repo is registered with the default policy.
                    "projects": {"fixture": {"repo": "o/r", "lead": "main"}},
                    "schedules": [],
                }
            ),
            encoding="utf-8",
        )

    def _args(self, **overrides) -> argparse.Namespace:
        payload = {
            "home": str(self.home),
            "pr_command": "overlap",
            "project": None,
            "repo": "o/r",
            "lead": None,
            "limit": 50,
            "numbers": [],
            "json": True,
        }
        payload.update(overrides)
        return argparse.Namespace(**payload)

    @staticmethod
    def _pr(number: int, title: str, **overrides) -> dict:
        pr = {
            "number": number,
            "title": title,
            "author": {"login": "implementer"},
            "headRefName": f"agent/implementer/pr-{number}",
            "baseRefName": "main",
            "isDraft": False,
            "mergeable": "MERGEABLE",
            "statusCheckRollup": [{"conclusion": "SUCCESS"}],
            "reviewDecision": "APPROVED",
            "state": "OPEN",
            "body": "python3 -m unittest system.tests.test_core.PrOverlapVerbTests -v\nOK",
            "url": f"https://github.com/o/r/pull/{number}",
            "updatedAt": "2026-11-22T12:00:00Z",
        }
        pr.update(overrides)
        return pr

    @staticmethod
    def _fake_gh(prs, files, allow_list=True):
        by_number = {pr["number"]: pr for pr in prs}

        def fake_gh(command):
            if command[:2] == ["pr", "list"]:
                if not allow_list:
                    raise AssertionError("explicit PR numbers must not list every PR")
                return prs
            if command[:2] == ["pr", "view"]:
                number = int(command[2])
                pr = by_number[number]
                return [{**pr, "files": [{"path": path} for path in files.get(number, [])]}]
            raise AssertionError(command)

        return fake_gh

    def _capture(self, args, fake_gh) -> dict:
        out = io.StringIO()
        with mock.patch.object(cli, "_gh_json", side_effect=fake_gh), mock.patch("sys.stdout", out):
            self.assertEqual(cli.cmd_pr(args), 0)
        return json.loads(out.getvalue())

    def test_same_file_overlapping_pair_is_reported(self) -> None:
        prs = [
            self._pr(1, "Add PR intent overlap report"),
            self._pr(2, "PR intent overlap report wiring"),
        ]
        payload = self._capture(
            self._args(),
            self._fake_gh(prs, {1: ["system/agentsctl/cli.py"], 2: ["system/agentsctl/cli.py"]}),
        )
        self.assertTrue(payload["advisory"])
        self.assertEqual(len(payload["pairs"]), 1)
        pair = payload["pairs"][0]
        self.assertEqual(pair["prs"], [1, 2])
        self.assertEqual(pair["branches"], ["agent/implementer/pr-1", "agent/implementer/pr-2"])
        self.assertEqual(pair["shared_paths"], ["system/agentsctl/cli.py"])
        self.assertEqual((pair["merge"], pair["drop"]), (1, 2))
        self.assertEqual(pair["recommendation"], "merge #1, drop #2")
        self.assertEqual(len(payload["warnings"]), 1)
        self.assertEqual([row["number"] for row in payload["prs"]], [1, 2])

    def test_disjoint_set_reports_empty_list(self) -> None:
        prs = [
            self._pr(1, "Add PR intent overlap report"),
            self._pr(2, "PR intent overlap report wiring"),
        ]
        payload = self._capture(
            self._args(),
            self._fake_gh(prs, {1: ["system/agentsctl/cli.py"], 2: ["system/agentsctl/overlap.py"]}),
        )
        self.assertEqual(payload["pairs"], [])
        self.assertNotIn("warnings", payload)

    def test_explicit_numbers_skip_the_open_pr_listing(self) -> None:
        prs = [
            self._pr(2, "PR intent overlap report wiring"),
            self._pr(7, "Add PR intent overlap report"),
        ]
        payload = self._capture(
            self._args(numbers=[7, 2]),
            self._fake_gh(
                prs,
                {2: ["system/agentsctl/cli.py"], 7: ["system/agentsctl/cli.py"]},
                allow_list=False,
            ),
        )
        self.assertEqual(payload["pairs"][0]["prs"], [2, 7])
        self.assertEqual([row["number"] for row in payload["prs"]], [7, 2])

    def test_table_view_names_the_recommendation(self) -> None:
        prs = [
            self._pr(1, "Add PR intent overlap report"),
            self._pr(2, "PR intent overlap report wiring"),
        ]
        out = io.StringIO()
        with mock.patch.object(
            cli,
            "_gh_json",
            side_effect=self._fake_gh(prs, {1: ["system/agentsctl/cli.py"], 2: ["system/agentsctl/cli.py"]}),
        ), mock.patch("sys.stdout", out):
            self.assertEqual(cli.cmd_pr(self._args(json=False)), 0)
        text = out.getvalue()
        self.assertIn("#1 #2", text)
        self.assertIn("merge #1, drop #2", text)
        self.assertIn("advisory only", text)

    def test_readiness_and_has_work_are_unchanged(self) -> None:
        prs = [
            self._pr(1, "Add PR intent overlap report"),
            self._pr(2, "PR intent overlap report wiring"),
        ]
        files = {1: ["system/agentsctl/cli.py"], 2: ["system/agentsctl/cli.py"]}
        fake_gh = self._fake_gh(prs, files)
        status_args = argparse.Namespace(
            home=str(self.home),
            pr_command="status",
            project=None,
            repo="o/r",
            lead=None,
            limit=20,
            state="open",
            base=None,
            search=None,
            json=True,
        )
        has_args = argparse.Namespace(
            home=str(self.home), pr_command="has-work", project=None, repo="o/r", lead=None, json=True
        )

        def decisions(payload):
            return [(row["number"], row["ready"], row["reasons"]) for row in payload["prs"]]

        before = self._capture(status_args, fake_gh)
        with mock.patch.object(cli, "_gh_json", side_effect=fake_gh):
            has_work_before = cli.cmd_pr(has_args)
        with mock.patch.object(cli, "_gh_json", side_effect=fake_gh), mock.patch("sys.stdout", io.StringIO()):
            self.assertEqual(cli.cmd_pr(self._args()), 0)
        with mock.patch.object(cli, "_gh_json", side_effect=fake_gh):
            has_work_after = cli.cmd_pr(has_args)
        after = self._capture(status_args, fake_gh)

        self.assertEqual(decisions(before), decisions(after))
        self.assertEqual([row["ready"] for row in after["prs"]], [True, True])
        self.assertEqual(has_work_before, 0)
        self.assertEqual(has_work_after, 0)


class WebUiFollowTests(unittest.TestCase):
    """The supervisor UI transcript follows the active agent's output."""

    def setUp(self) -> None:
        from agentsctl import web

        self.html = web.INDEX_HTML

    def test_transcript_follows_new_output(self) -> None:
        self.assertIn('id="run-progress"', self.html)
        self.assertIn('id="transcript"', self.html)
        self.assertIn("function setFollow(", self.html)
        self.assertIn("if (added && state.follow)", self.html)
        self.assertIn("initFollow();", self.html)

    def test_finished_run_never_steals_the_transcript(self) -> None:
        # Human decision 2026-11-21: only a click changes the watched run.
        self.assertNotIn("followActiveRun", self.html)
        self.assertIn("function syncFollowSubject(", self.html)
        self.assertIn("function restoreSelection(", self.html)

    def test_inbox_filters_are_status_only(self) -> None:
        self.assertIn('id="filters"', self.html)
        self.assertIn("function renderFilters(", self.html)
        # Status is the only filter axis, and each chip keeps its count.
        self.assertIn('chip.dataset.status = key;', self.html)
        self.assertIn("chip.innerHTML = escHtml(label) + '<span class=\"n\">'", self.html)
        self.assertIn("statuses: { queued: true", self.html)
        # Turning every status off is an explicit empty state.
        self.assertIn("no filters selected — turn on a status filter", self.html)
        # The category axis was removed; guard against it coming back.
        for gone in ("state.category", 'category: "all"', "CATEGORIES", "data-category"):
            self.assertNotIn(gone, self.html)

    def test_needs_input_items_can_be_dismissed(self) -> None:
        self.assertIn('"/dismiss"', self.html)
        self.assertIn("Dismiss", self.html)

    def test_result_panel_and_structured_card_are_retired(self) -> None:
        # The Result dock panel was removed; its needs-input answer form now
        # lives in Send work's Respond tab.
        self.assertNotIn('id="d-result"', self.html)
        self.assertNotIn("function renderResult(", self.html)
        self.assertIn('id="compose-pane-respond"', self.html)
        self.assertIn("function answerFormElement(", self.html)


if __name__ == "__main__":
    unittest.main()


class ProjectNewTests(unittest.TestCase):
    """``agentsctl project new``: dry-run plan, apply and idempotency (no network)."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.projects = self.home / "projects"
        self.projects.mkdir()
        config_dir = self.home / "system" / "config"
        config_dir.mkdir(parents=True)
        self.org_path = config_dir / "org.json"
        self.org_path.write_text(
            json.dumps(
                {
                    "agents": {"main": {}, "pm": {}, "implementer": {}, "reviewer": {}, "generalist": {}},
                    "projects": {},
                    "workspace": {"extra_dirs": [str(self.projects)]},
                }
            ),
            encoding="utf-8",
        )
        self.settings = Settings(
            home=self.home,
            file_env={"AGENTS_TEMPLATES_DIR": str(Path(__file__).resolve().parents[2] / "shared" / "templates" / "project")},
            env={},
        )
        self.org = Org.load(self.org_path)
        self.gh_calls: list[list[str]] = []
        self.repo_exists = False
        self.protected = False
        self.has_remote_main = False

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _fake_gh(self, args, cwd=None, input_text=None):
        self.gh_calls.append(list(args))
        if args[:2] == ["repo", "view"]:
            return subprocess.CompletedProcess(args, 0 if self.repo_exists else 1, "", "")
        if args[:2] == ["repo", "create"]:
            self.repo_exists = True
            return subprocess.CompletedProcess(args, 0, "", "")
        if args[0] == "api":
            path = next((item for item in args if item.startswith("repos/")), "")
            if path.endswith("/branches/main/protection"):
                self.protected = True
                return subprocess.CompletedProcess(args, 0, "", "")
            if path.endswith("/branches/main"):
                return subprocess.CompletedProcess(args, 0 if self.has_remote_main else 1, "", "")
        return subprocess.CompletedProcess(args, 1, "", "unexpected")

    def _plan(self, **kwargs):
        return project.build_plan(
            self.settings,
            self.org,
            slug=kwargs.pop("slug", "demo-app"),
            projects_dir=self.projects,
            **kwargs,
        )

    def _apply(self, plan, gh=None):
        real_git = project._git

        def fake_git(path, args):
            if args[:1] == ["push"]:
                return subprocess.CompletedProcess(["git", "-C", str(path), *args], 0, "", "")
            return real_git(path, args)

        with mock.patch.object(project, "_gh", side_effect=gh or self._fake_gh), mock.patch.object(
            project, "gh_available", return_value=True
        ), mock.patch.object(project, "_git", side_effect=fake_git):
            return project.apply_plan(self.settings, self.org, plan)

    def test_failed_remote_creation_aborts_before_scaffold(self) -> None:
        plan = self._plan(template="python", purpose="Demo app")

        def failing_gh(args, cwd=None, input_text=None):
            self.gh_calls.append(list(args))
            if args[:2] == ["repo", "view"]:
                return subprocess.CompletedProcess(args, 1, "", "")
            if args[:2] == ["repo", "create"]:
                return subprocess.CompletedProcess(args, 1, "", "HTTP 404: Not Found")
            return subprocess.CompletedProcess(args, 1, "", "unexpected")

        with self.assertRaises(project.ProjectError):
            self._apply(plan, gh=failing_gh)
        # The remote is step 2: nothing local or registered may exist afterwards.
        self.assertFalse((self.projects / "demo-app").exists())
        self.assertEqual(json.loads(self.org_path.read_text())["projects"], {})
        self.assertEqual(
            [call for call in self.gh_calls if call[0] == "api"],
            [],
            "no protection/registration probes after a failed remote creation",
        )

    def test_dry_run_plan_has_no_side_effects(self) -> None:
        plan = self._plan(template="python", purpose="Demo app")
        statuses = {step.name: step.status for step in plan.steps}
        self.assertEqual(plan.steps[0].name, "github")
        self.assertEqual(
            [step.name for step in plan.steps],
            [
                "github",
                "scaffold",
                "git-init",
                "seed",
                "commit",
                "remote",
                "push",
                "protection",
                "org-json",
                "workspace",
            ],
        )
        self.assertEqual(statuses["github"], "create")
        self.assertEqual(statuses["scaffold"], "create")
        self.assertEqual(statuses["org-json"], "create")
        self.assertEqual(statuses["workspace"], "skip")  # parent already granted
        self.assertFalse((self.projects / "demo-app").exists())
        self.assertEqual(self.gh_calls, [])
        self.assertEqual(json.loads(self.org_path.read_text())["projects"], {})
        self.assertIn("demo_app/__init__.py", plan.files)
        self.assertIn("notes/INTAKE.md", plan.files)
        self.assertNotIn(".github/workflows/ci.yml", plan.files)
        self.assertEqual(
            plan.verification,
            [
                "./agentsctl pr status --project demo-app --json",
                "./agentsctl worktree ensure --project demo-app",
            ],
        )
        self.assertEqual(plan.org_entry["lead"], "pm")
        self.assertEqual(plan.org_entry["merge_policy"], {"require_ci": False, "require_lead_approval": False})
        self.assertEqual(plan.org_entry["allow"], ["all"])
        self.assertEqual(plan.org_entry["deny"], ["write(copilot.env)"])

    def test_apply_scaffolds_commits_and_registers(self) -> None:
        plan = self._plan(template="node", purpose="Demo app")
        executed = self._apply(plan)
        self.assertEqual(
            [step.name for step in executed],
            ["github", "scaffold", "git-init", "seed", "commit", "remote", "push", "protection", "org-json"],
        )
        checkout = self.projects / "demo-app"
        self.assertTrue((checkout / "package.json").is_file())
        self.assertFalse((checkout / ".github" / "workflows" / "ci.yml").exists())
        readme = (checkout / "README.md").read_text(encoding="utf-8")
        self.assertIn("# demo-app", readme)
        self.assertIn("Demo app", readme)
        self.assertNotIn("{{", readme)
        self.assertEqual(
            subprocess.run(
                ["git", "-C", str(checkout), "branch", "--show-current"], capture_output=True, text=True
            ).stdout.strip(),
            "main",
        )
        self.assertEqual(
            subprocess.run(
                ["git", "-C", str(checkout), "rev-list", "--count", "HEAD"], capture_output=True, text=True
            ).stdout.strip(),
            "1",
        )
        org = Org.load(self.org_path)
        self.assertEqual(org.projects["demo-app"].repo, "example-org/demo-app")
        self.assertEqual(org.projects["demo-app"].path, str(checkout))
        self.assertEqual(org.projects["demo-app"].lead, "pm")
        self.assertFalse(org.projects["demo-app"].merge_policy["require_ci"])
        self.assertIn(["repo", "create", "example-org/demo-app", "--private", "--description", "Demo app"], self.gh_calls)
        self.assertNotIn("--source", [item for call in self.gh_calls for item in call])
        self.assertEqual(
            subprocess.run(
                ["git", "-C", str(checkout), "remote", "get-url", "origin"], capture_output=True, text=True
            ).stdout.strip(),
            "https://github.com/example-org/demo-app.git",
        )

    def test_second_run_is_a_no_op(self) -> None:
        self._apply(self._plan(template="static"))
        self.has_remote_main = True
        self.gh_calls.clear()
        org = Org.load(self.org_path)
        with mock.patch.object(project, "_gh", side_effect=self._fake_gh):
            plan = project.build_plan(
                self.settings, org, slug="demo-app", template="static", projects_dir=self.projects
            )
        self.assertEqual(plan.changes, [])
        self.assertEqual(self._apply(plan), [])
        # Only read-only probes; nothing is created or pushed again.
        mutating = [
            call
            for call in self.gh_calls
            if call[0] == "repo" and call[1] == "create" or call[0] == "api" and "--method" in call
        ]
        self.assertEqual(mutating, [])
        self.assertEqual(
            subprocess.run(
                ["git", "-C", str(self.projects / "demo-app"), "rev-list", "--count", "HEAD"],
                capture_output=True,
                text=True,
            ).stdout.strip(),
            "1",
        )

    def test_protection_unavailable_on_free_private_repo_warns(self) -> None:
        def fake_gh(args, cwd=None, input_text=None):
            self.gh_calls.append(list(args))
            if args[:2] == ["repo", "view"]:
                return subprocess.CompletedProcess(args, 0 if self.repo_exists else 1, "", "")
            if args[:2] == ["repo", "create"]:
                self.repo_exists = True
                return subprocess.CompletedProcess(args, 0, "", "")
            if args[0] == "api":
                return subprocess.CompletedProcess(
                    args,
                    1,
                    "",
                    "gh: Upgrade to GitHub Pro or make this repository public to enable this feature. (HTTP 403)",
                )
            return subprocess.CompletedProcess(args, 1, "", "unexpected")

        plan = self._plan(template="python")
        executed = self._apply(plan, gh=fake_gh)
        steps = {step.name: step.status for step in executed}
        self.assertEqual(steps["protection"], "warn")
        # The remaining steps still run: the bootstrap is not left half-done.
        self.assertEqual(steps["org-json"], "create")
        self.assertIn("demo-app", Org.load(self.org_path).projects)

    def test_apply_resumes_after_a_failed_step(self) -> None:
        plan = self._plan(template="python")
        # Simulate a run that scaffolded and seeded but died before committing.
        plan.path.mkdir(parents=True)
        subprocess.run(["git", "init", "-b", "main", str(plan.path)], capture_output=True, check=True)
        root = project.templates_root(self.settings) / "python"
        for source in project.template_files(root):
            target = plan.path / source.relative_to(root)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
        (plan.path / "README.md").write_text("hand edited\n", encoding="utf-8")
        org = Org.load(self.org_path)
        resumed = project.build_plan(self.settings, org, slug="demo-app", projects_dir=self.projects)
        executed = self._apply(resumed)
        self.assertEqual([step.name for step in executed], ["github", "seed", "commit", "remote", "push", "protection", "org-json"])
        self.assertEqual((plan.path / "README.md").read_text(encoding="utf-8"), "hand edited\n")
        self.assertEqual(
            subprocess.run(
                ["git", "-C", str(plan.path), "rev-list", "--count", "HEAD"], capture_output=True, text=True
            ).stdout.strip(),
            "1",
        )

    def test_workspace_grant_when_parent_not_granted(self) -> None:
        data = json.loads(self.org_path.read_text())
        data["workspace"]["extra_dirs"] = [str(self.home / "elsewhere")]
        self.org_path.write_text(json.dumps(data), encoding="utf-8")
        org = Org.load(self.org_path)
        plan = project.build_plan(self.settings, org, slug="demo-app", projects_dir=self.projects)
        statuses = {step.name: step.status for step in plan.steps}
        self.assertEqual(statuses["workspace"], "create")
        self._apply(plan)
        self.assertIn(str(self.projects / "demo-app"), Org.load(self.org_path).extra_dirs)

    def test_rejects_bad_slug_and_template(self) -> None:
        with self.assertRaises(ConfigError):
            self._plan(slug="Bad Slug")
        with self.assertRaises(ConfigError):
            self._plan(template="cobol")

    def test_refuses_non_repo_directory_with_content(self) -> None:
        target = self.projects / "demo-app"
        target.mkdir()
        (target / "stray.txt").write_text("x", encoding="utf-8")
        with self.assertRaises(project.ProjectError):
            self._plan()

    def test_every_template_has_required_files_and_real_test_command(self) -> None:
        root = project.templates_root(self.settings)
        for template in project.TEMPLATES:
            files = {str(path.relative_to(root / template)) for path in project.template_files(root / template)}
            for required in ("README.md", "AGENTS.md", ".gitignore", ".env.example", "notes/INTAKE.md"):
                self.assertIn(required, files, template)
            # GitHub Actions is banned org-wide: no template may ship a workflow.
            self.assertFalse(
                any(f.startswith(".github/workflows/") for f in files), template
            )
            readme = (root / template / "README.md").read_text(encoding="utf-8")
            self.assertIn("{{slug}}", readme, template)

    def test_rust_template_ships_a_cargo_workspace_and_health_endpoint(self) -> None:
        root = project.templates_root(self.settings) / "rust"
        workspace = (root / "Cargo.toml").read_text(encoding="utf-8")
        self.assertIn("[workspace]", workspace)
        self.assertIn('members = ["core", "server"]', workspace)
        self.assertIn('name = "{{slug}}-core"', (root / "core" / "Cargo.toml").read_text(encoding="utf-8"))
        self.assertIn('name = "{{slug}}-server"', (root / "server" / "Cargo.toml").read_text(encoding="utf-8"))
        self.assertTrue((root / "core" / "src" / "lib.rs").is_file())
        self.assertTrue((root / "server" / "src" / "lib.rs").is_file())
        self.assertTrue((root / "server" / "src" / "main.rs").is_file())
        self.assertTrue((root / "server" / "tests" / "health.rs").is_file())
        self.assertIn("cargo test --workspace", (root / "README.md").read_text(encoding="utf-8"))
        self.assertIn(
            '("GET", "/health")', (root / "server" / "src" / "lib.rs").read_text(encoding="utf-8")
        )
        self.assertFalse((root / ".github").exists())

    def test_godot_template_ships_headless_verify_and_export_preset(self) -> None:
        root = project.templates_root(self.settings) / "godot"
        verify = (root / "tools" / "verify.sh").read_text(encoding="utf-8")
        # The side-effect-free gate: no install, no network, resolved editor, pinned data dir.
        self.assertIn("$HOME/Applications/godot-4.7.2/bin/godot", verify)
        self.assertIn("command -v godot", verify)
        self.assertIn('XDG_DATA_HOME="$HOME/Applications/godot-4.7.2/data"', verify)
        self.assertIn("--check-only", verify)
        self.assertIn("res://tests/run_tests.gd", verify)
        self.assertIn("--seed=1234", verify)
        self.assertIn("has_importable_assets", verify)
        self.assertIn("import skipped", verify)
        presets = (root / "export_presets.cfg").read_text(encoding="utf-8")
        self.assertIn('name="Linux"', presets)
        self.assertIn('export_path="build/linux/{{slug}}.x86_64"', presets)

    def test_cli_dry_run_prints_plan(self) -> None:
        args = argparse.Namespace(
            home=str(self.home),
            project_command="new",
            slug="demo-app",
            template="python",
            private=True,
            public=False,
            purpose=None,
            owner="example-org",
            projects_dir=str(self.projects),
            apply=False,
            json=False,
        )
        buffer = io.StringIO()
        with mock.patch("sys.stdout", buffer), mock.patch.dict(
            os.environ, {"AGENTS_TEMPLATES_DIR": str(project.templates_root(self.settings))}
        ):
            self.assertEqual(cli.cmd_project(args), 0)
        output = buffer.getvalue()
        self.assertIn("dry run", output)
        self.assertIn("agentsctl pr status --project demo-app --json", output)
        self.assertIn("agentsctl worktree ensure --project demo-app", output)
        self.assertFalse((self.projects / "demo-app").exists())


class SchemaUpgradeTests(unittest.TestCase):
    def test_existing_database_gains_parent_id_and_index(self) -> None:
        """#118 put the index in schema.sql, so it ran before the column existed.

        On a live database ``CREATE TABLE IF NOT EXISTS`` is a no-op and the
        script aborted with "no such column: parent_id", breaking every CLI call.
        """
        with tempfile.TemporaryDirectory() as tmp:
            import sqlite3

            conn = sqlite3.connect(Path(tmp) / "old.sqlite")
            conn.row_factory = sqlite3.Row
            db.init_db(conn)
            # simulate a v3 database: no parent_id column, no index, old stamp
            conn.execute("DROP INDEX IF EXISTS idx_messages_parent")
            conn.execute("ALTER TABLE messages DROP COLUMN parent_id")
            conn.execute("PRAGMA user_version = 3")
            conn.commit()
            db.init_db(conn)
            columns = {row[1] for row in conn.execute("PRAGMA table_info(messages)")}
            self.assertIn("parent_id", columns)
            indexes = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
            self.assertIn("idx_messages_parent", indexes)
            self.assertEqual(db.SCHEMA_VERSION, conn.execute("PRAGMA user_version").fetchone()[0])
            conn.close()


class CancelDetailMigrationTests(unittest.TestCase):
    def test_cancel_detail_migration_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            import sqlite3

            conn = sqlite3.connect(Path(tmp) / "old.sqlite")
            conn.row_factory = sqlite3.Row
            db.init_db(conn)
            conn.execute("ALTER TABLE messages DROP COLUMN cancel_detail")
            conn.execute("PRAGMA user_version = 4")
            now = db.iso()
            conn.execute(
                "INSERT INTO messages(id, root_id, sender, recipient, type, subject, created_at, updated_at) "
                "VALUES ('msg_v4', 'msg_v4', 'human', 'main', 'task', 'old', ?, ?)",
                (now, now),
            )
            conn.commit()
            for _ in range(2):
                db.init_db(conn)
                columns = {row[1] for row in conn.execute("PRAGMA table_info(messages)")}
                self.assertIn("cancel_detail", columns)
                self.assertEqual(
                    db.SCHEMA_VERSION, conn.execute("PRAGMA user_version").fetchone()[0]
                )
            rows = conn.execute("SELECT id, subject FROM messages").fetchall()
            self.assertEqual([(row["id"], row["subject"]) for row in rows], [("msg_v4", "old")])
            conn.close()


class IntentClaimsMigrationTests(unittest.TestCase):
    def test_fast_init_creates_intent_claims_on_stamped_database(self) -> None:
        """#339 added the table but did not bump SCHEMA_VERSION.

        A live database stamped at the old version hit the fast path in
        init_db(), which returns before _migrate(), so ``agentsctl claims``
        kept failing with "no such table: intent_claims".
        """
        with tempfile.TemporaryDirectory() as tmp:
            import sqlite3

            conn = sqlite3.connect(Path(tmp) / "old.sqlite")
            conn.row_factory = sqlite3.Row
            db.init_db(conn)
            conn.execute("DROP TABLE IF EXISTS intent_claims")
            conn.execute("PRAGMA user_version = 6")
            conn.commit()
            db.init_db(conn, fast=True)
            indexes = {
                row[0]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")
            }
            self.assertIn("idx_intent_claims_fingerprint", indexes)
            self.assertEqual(
                db.SCHEMA_VERSION, conn.execute("PRAGMA user_version").fetchone()[0]
            )
            conn.close()

    def test_migrate_rebuilds_dispatch_aliases_with_cascade(self) -> None:
        """Old databases kept dispatch_aliases without ON DELETE CASCADE."""
        with tempfile.TemporaryDirectory() as tmp:
            conn = db.connect(Path(tmp) / "old.sqlite")
            db.init_db(conn)
            now = db.iso()
            conn.execute(
                "INSERT INTO messages(id, root_id, sender, recipient, type, subject, created_at, updated_at) "
                "VALUES ('msg_old', 'msg_old', 'human', 'main', 'task', 'old', ?, ?)",
                (now, now),
            )
            conn.execute("PRAGMA foreign_keys=OFF")
            conn.execute("DROP TABLE dispatch_aliases")
            conn.execute(
                "CREATE TABLE dispatch_aliases ("
                "key TEXT PRIMARY KEY, "
                "message_id TEXT NOT NULL REFERENCES messages(id), "
                "created_at TEXT NOT NULL)"
            )
            conn.execute(
                "INSERT INTO dispatch_aliases(key, message_id, created_at) VALUES ('scope:old', 'msg_old', ?)",
                (now,),
            )
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA user_version = 10")

            db.init_db(conn, fast=True)

            fks = conn.execute("PRAGMA foreign_key_list(dispatch_aliases)").fetchall()
            self.assertEqual(
                [(row["table"], row["from"], row["on_delete"]) for row in fks],
                [("messages", "message_id", "CASCADE")],
            )
            self.assertEqual(
                conn.execute("SELECT key FROM dispatch_aliases").fetchall()[0]["key"],
                "scope:old",
            )
            conn.execute("DELETE FROM messages WHERE id = 'msg_old'")
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM dispatch_aliases").fetchone()[0], 0
            )
            self.assertEqual(
                db.SCHEMA_VERSION, conn.execute("PRAGMA user_version").fetchone()[0]
            )
            conn.close()


class ReviewedCompletionRepairTests(unittest.TestCase):
    """The migration restores the finish time overwritten by old acknowledgements."""

    def test_migration_restores_original_completion_time_for_reviewed_rows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            conn = db.connect(Path(tmp) / "old.sqlite")
            db.init_db(conn)

            def add_message(ident: str, state: str, completed_at: str) -> None:
                conn.execute(
                    "INSERT INTO messages"
                    " (id, root_id, sender, recipient, type, subject, state,"
                    "  created_at, updated_at, completed_at)"
                    " VALUES (?, ?, 'agent', 'main', 'report', ?, ?,"
                    "         '2026-12-24T09:00:00Z', ?, ?)",
                    (ident, ident, ident, state, completed_at, completed_at),
                )

            def add_audit(ts: str, action: str, target: str) -> None:
                conn.execute(
                    "INSERT INTO audit (ts, actor, action, target)"
                    " VALUES (?, 'supervisor', ?, ?)",
                    (ts, action, target),
                )

            add_message("msg_acked", "done", "2026-12-24T12:00:00Z")
            add_audit("2026-12-24T10:00:00Z", "message.user_review", "msg_acked")
            add_audit("2026-12-24T12:00:00Z", "message.reviewed", "msg_acked")
            # Older row with no user_review audit: fall back to the run end.
            add_message("msg_run", "done", "2026-12-24T12:30:00Z")
            add_audit("2026-12-24T12:30:00Z", "message.reviewed", "msg_run")
            conn.execute(
                "INSERT INTO runs (id, message_id, agent, status, started_at, ended_at)"
                " VALUES ('run_1', 'msg_run', 'main', 'completed', ?, ?)",
                ("2026-12-24T10:40:00Z", "2026-12-24T10:45:00Z"),
            )
            # A row reviewed then requeued and finished again keeps its new time.
            add_message("msg_rerun", "done", "2026-12-24T14:00:00Z")
            add_audit("2026-12-24T08:00:00Z", "message.user_review", "msg_rerun")
            add_audit("2026-12-24T08:30:00Z", "message.reviewed", "msg_rerun")
            add_audit("2026-12-24T13:00:00Z", "message.requeued", "msg_rerun")
            add_audit("2026-12-24T14:00:00Z", "message.done", "msg_rerun")
            add_message("msg_untouched", "done", "2026-12-24T11:00:00Z")

            conn.execute("PRAGMA user_version = 12")
            conn.commit()
            db.init_db(conn, fast=True)
            self.assertEqual(
                db.SCHEMA_VERSION, conn.execute("PRAGMA user_version").fetchone()[0]
            )

            def completed(ident: str):
                return conn.execute(
                    "SELECT completed_at FROM messages WHERE id = ?", (ident,)
                ).fetchone()["completed_at"]

            self.assertEqual(completed("msg_acked"), "2026-12-24T10:00:00Z")
            self.assertEqual(completed("msg_run"), "2026-12-24T10:45:00Z")
            self.assertEqual(completed("msg_rerun"), "2026-12-24T14:00:00Z")
            self.assertEqual(completed("msg_untouched"), "2026-12-24T11:00:00Z")
            # Re-running the migration is a no-op for already repaired rows.
            db.init_db(conn)
            self.assertEqual(completed("msg_acked"), "2026-12-24T10:00:00Z")
            self.assertEqual(completed("msg_run"), "2026-12-24T10:45:00Z")
            conn.close()


class WebStateGuardTests(unittest.TestCase):
    """A panel that does not own web.lock must not clobber runtime/web.json."""

    def setUp(self) -> None:
        from agentsctl import web as web_mod

        self.web_mod = web_mod
        # serve() starts a metrics-warm daemon thread that can still write under
        # runtime/ when the fake serve_forever() returns and tearDown removes
        # the temp home; keep this state/lock test synchronous.
        warm_patch = mock.patch.object(web_mod, "warm_metrics_async", return_value=None)
        warm_patch.start()
        self.addCleanup(warm_patch.stop)
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self.org = Org(
            agents={"main": AgentConfig(name="main", role="Chief of Staff")},
            projects={},
            schedules=[],
            defaults={},
            source=self.home / "system" / "config" / "org.json",
        )
        self.state_path = self.settings.runtime_dir / restart.WEB_STATE
        self.lock_path = self.settings.runtime_dir / restart.WEB_LOCK
        self.authoritative = {
            "pid": 4242,
            "host": "127.0.0.1",
            "port": 8787,
            "build": "abc1234",
        }

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_serve(self, port: int) -> str:
        fake_httpd = mock.Mock()
        fake_httpd.serve_forever.side_effect = KeyboardInterrupt
        err = io.StringIO()
        with mock.patch.object(
            self.web_mod, "ThreadingHTTPServer", return_value=fake_httpd
        ), mock.patch.object(
            self.web_mod, "process_build", return_value="abc1234"
        ), contextlib.redirect_stderr(err):
            self.assertEqual(0, self.web_mod.serve(self.settings, self.org, port=port))
        return err.getvalue()

    def test_instance_without_lock_leaves_authoritative_state_untouched(self) -> None:
        import fcntl

        self.state_path.write_text(json.dumps(self.authoritative), encoding="utf-8")
        with self.lock_path.open("a+", encoding="utf-8") as holder:
            fcntl.flock(holder.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            note = self._run_serve(port=8799)
            self.assertEqual(
                self.authoritative, json.loads(self.state_path.read_text(encoding="utf-8"))
            )
        self.assertIn(self.lock_path.name, note)
        self.assertIn(self.state_path.name, note)

    def test_lock_owner_writes_state_and_cleans_it_up(self) -> None:
        seen: dict = {}
        fake_httpd = mock.Mock()

        def stop_after_reading_state() -> None:
            seen.update(json.loads(self.state_path.read_text(encoding="utf-8")))
            raise KeyboardInterrupt

        fake_httpd.serve_forever.side_effect = stop_after_reading_state
        with mock.patch.object(
            self.web_mod, "ThreadingHTTPServer", return_value=fake_httpd
        ), mock.patch.object(
            self.web_mod, "process_build", return_value="abc1234"
        ), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(0, self.web_mod.serve(self.settings, self.org, port=8787))
        self.assertEqual(os.getpid(), seen.get("pid"))
        self.assertEqual(8787, seen.get("port"))
        self.assertEqual("abc1234", seen.get("build"))
        self.assertFalse(self.state_path.exists())


class RestartTests(OrgTestCase):
    def test_describe_reports_stopped_without_lock(self) -> None:
        info = restart.describe(self.settings)
        self.assertFalse(info["running"])
        self.assertIsNone(info["pid"])
        self.assertFalse(info["requested"])

    def test_describe_reports_unknown_when_lock_held_but_pid_invisible(self) -> None:
        # agent runs are PID-namespaced: the lock pid is unreadable, but the
        # flock is still visible, so this must not read as an outage
        (self.settings.runtime_dir / "supervisor.lock").write_text("4194304", encoding="utf-8")
        with mock.patch.object(restart, "_pid_alive", return_value=False), mock.patch.object(
            restart, "_lock_held", return_value=True
        ), mock.patch.object(restart, "_systemd_unit", return_value=None):
            info = restart.describe(self.settings)
        self.assertFalse(info["running"])
        self.assertEqual("unknown", info["state"])

    def test_describe_reports_unknown_due_to_sandbox_with_started_marker(self) -> None:
        # regression: from inside a run the supervisor pid is invisible, but a
        # matching 'supervisor started' tail plus the held lock prove it is up.
        # Reporting running=False here made agents escalate a healthy daemon.
        (self.settings.runtime_dir / "supervisor.lock").write_text("4194304", encoding="utf-8")
        (self.settings.logs_dir / "supervisor.log").write_text(
            "[2026-11-19T17:42:15Z] restart requested (upgrade); stopping\n"
            "[2026-11-19T17:42:15Z] supervisor stopping; waiting for running agents\n"
            "[2026-11-19T17:42:20Z] supervisor started: pid=4194304, build=4799a05, "
            "11 agents, max_parallel=6, db=/tmp/agents.sqlite\n"
            "[2026-11-19T17:42:55Z] ops: done -> done\n",
            encoding="utf-8",
        )
        with mock.patch.object(restart, "_pid_alive", return_value=False), mock.patch.object(
            restart, "_lock_held", return_value=True
        ), mock.patch.object(restart, "_systemd_unit", return_value=None):
            info = restart.describe(self.settings)
        self.assertEqual(4194304, info["pid"])
        self.assertEqual("unknown_due_to_sandbox", info["running"])
        self.assertEqual("unknown_due_to_sandbox", info["state"])
        self.assertFalse(info["pid_visible"])
        self.assertEqual("started", info["log_signal"])

    def test_web_info_reports_stopped_without_state(self) -> None:
        # port 9 is closed, so the HTTP tie-breaker cannot see a real panel
        (self.settings.runtime_dir / "web.json").write_text(
            json.dumps({"host": "127.0.0.1", "port": 9}), encoding="utf-8"
        )
        info = restart.web_info(self.settings)
        self.assertFalse(info["running"])
        self.assertEqual("stopped", info["state"])
        result = restart.restart_web(self.settings)
        self.assertEqual("skipped:not_running", result["web"])

    def _org_web(self, host: str, port: int = 8787, text: str | None = None) -> None:
        path = self.settings.org_config_path
        path.parent.mkdir(parents=True, exist_ok=True)
        if text is not None:
            path.write_text(text, encoding="utf-8")
            return
        path.write_text(
            json.dumps(
                {
                    "agents": {"main": {"profile": "agents/main"}},
                    "web": {"host": host, "port": port},
                }
            ),
            encoding="utf-8",
        )

    def test_web_info_without_state_uses_the_reviewed_bind(self) -> None:
        # a lost runtime/web.json used to fall back to loopback, so ensure_web
        # could resurrect a loopback-only panel on a host reviewed for a LAN bind
        self._org_web("0.0.0.0", 8787)
        for label, body in (("missing", None), ("unreadable", "{not json")):
            with self.subTest(state=label):
                if body is not None:
                    (self.settings.runtime_dir / "web.json").write_text(body, encoding="utf-8")
                with mock.patch.object(restart, "_http_health", return_value=None):
                    info = restart.web_info(self.settings)
                self.assertEqual("0.0.0.0", info["host"])
                self.assertEqual(8787, info["port"])

    def test_ensure_web_spawns_the_reviewed_bind_without_state(self) -> None:
        self._org_web("0.0.0.0", 8787)
        with mock.patch.object(restart, "_spawn_web", return_value=5555) as spawn, mock.patch.object(
            restart, "_pid_alive", return_value=True
        ), mock.patch.object(restart, "_http_health", return_value=None):
            restart.ensure_web(self.settings, timeout=0.3)
        spawn.assert_called_once_with(self.settings, "0.0.0.0", 8787)

    def test_web_info_state_file_bind_still_wins(self) -> None:
        self._org_web("0.0.0.0", 8787)
        (self.settings.runtime_dir / "web.json").write_text(
            json.dumps({"host": "127.0.0.1", "port": 9}), encoding="utf-8"
        )
        with mock.patch.object(restart, "_http_health", return_value=None):
            info = restart.web_info(self.settings)
        self.assertEqual("127.0.0.1", info["host"])
        self.assertEqual(9, info["port"])

    def test_broken_registry_keeps_the_loopback_default(self) -> None:
        # a broken registry must not crash startup: keep the old fallback
        self._org_web("0.0.0.0", text="{not json")
        with mock.patch.object(restart, "_http_health", return_value=None):
            info = restart.web_info(self.settings)
        self.assertEqual("127.0.0.1", info["host"])
        self.assertEqual(8787, info["port"])

    def test_web_restart_uses_systemd_unit_when_owned(self) -> None:
        (self.settings.runtime_dir / "web.json").write_text(
            json.dumps({"pid": 4321, "host": "127.0.0.1", "port": 8787}), encoding="utf-8"
        )
        completed = mock.Mock(returncode=0, stdout="", stderr="")
        with mock.patch.object(restart, "_pid_alive", return_value=True), mock.patch.object(
            restart, "_systemd_unit", return_value=restart.WEB_UNIT
        ), mock.patch.object(
            restart, "_systemctl_scope", return_value=["systemctl", "--user"]
        ), mock.patch.object(restart, "build_id", return_value="abc1234"), mock.patch.object(
            restart, "_http_health", return_value={"ok": True, "pid": 9999, "build": "abc1234"}
        ), mock.patch.object(restart.subprocess, "run", return_value=completed) as run:
            result = restart.restart_web(self.settings)
        self.assertEqual("restarted", result["web"])
        self.assertEqual("systemd", result["backend"])
        self.assertEqual("abc1234", result["build"])
        self.assertIn(restart.WEB_UNIT, run.call_args.args[0])

    def test_web_restart_systemd_noop_is_not_reported_restarted(self) -> None:
        # office: `systemctl restart agentsctl-web.service` exited 0 while the
        # MainPID stayed on the old build, and update still said "restarted"
        (self.settings.runtime_dir / "web.json").write_text(
            json.dumps({"pid": 4321, "host": "127.0.0.1", "port": 8787, "build": "de4062c"}),
            encoding="utf-8",
        )
        completed = mock.Mock(returncode=0, stdout="", stderr="")
        with mock.patch.object(restart, "_pid_alive", return_value=True), mock.patch.object(
            restart, "_systemd_unit", return_value=restart.WEB_UNIT
        ), mock.patch.object(
            restart, "_systemctl_scope", return_value=["systemctl", "--user"]
        ), mock.patch.object(restart, "build_id", return_value="abc1234"), mock.patch.object(
            restart, "_http_health", return_value={"ok": True, "pid": 4321, "build": "de4062c"}
        ), mock.patch.object(restart.subprocess, "run", return_value=completed):
            result = restart.restart_web(self.settings, timeout=1.0)
        self.assertTrue(result["web"].startswith("failed:"), result["web"])
        self.assertIn("de4062c", result["web"])
        self.assertIsNone(result.get("build"))

    def test_http_health_presents_the_panel_token(self) -> None:
        # /api/health sits behind AGENTS_WEB_TOKEN: an unauthenticated probe
        # answered 401, so every healthy restart was logged as a failure
        settings = mock.Mock()
        settings.get.return_value = "s3cret"
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = b'{"ok": true, "pid": 7, "build": "abc1234"}'
        with mock.patch.object(restart.urllib.request, "urlopen", return_value=response) as urlopen:
            health = restart._http_health(settings, "127.0.0.1", 8787)
        request = urlopen.call_args.args[0]
        self.assertEqual("s3cret", request.get_header("X-agents-token"))
        self.assertEqual("abc1234", health["build"])

    def test_web_restart_accepts_a_new_mainpid_when_the_probe_is_gated(self) -> None:
        # office 2026-11-20: the unit came back on a new MainPID and served the
        # new build, but the token-gated probe returned nothing and update
        # reported "restart left pid <old> serving <old build>"
        (self.settings.runtime_dir / "web.json").write_text(
            json.dumps({"pid": 4321, "host": "127.0.0.1", "port": 8787, "build": "de4062c"}),
            encoding="utf-8",
        )
        restart_ok = mock.Mock(returncode=0, stdout="", stderr="")
        show = mock.Mock(returncode=0, stdout="MainPID=9999\nActiveState=active\n", stderr="")
        with mock.patch.object(restart, "_pid_alive", return_value=True), mock.patch.object(
            restart, "_systemd_unit", return_value=restart.WEB_UNIT
        ), mock.patch.object(
            restart, "_systemctl_scope", return_value=["systemctl", "--user"]
        ), mock.patch.object(restart, "build_id", return_value="abc1234"), mock.patch.object(
            restart, "_http_health", return_value=None
        ), mock.patch.object(restart.subprocess, "run", side_effect=[restart_ok, show]):
            result = restart.restart_web(self.settings, timeout=0.1)
        self.assertEqual("restarted", result["web"])
        self.assertEqual("mainpid", result["verified"])
        self.assertEqual(9999, result["pid"])
        self.assertEqual(4321, result["old_pid"])

    def test_web_restart_still_fails_when_mainpid_did_not_move(self) -> None:
        (self.settings.runtime_dir / "web.json").write_text(
            json.dumps({"pid": 4321, "host": "127.0.0.1", "port": 8787, "build": "de4062c"}),
            encoding="utf-8",
        )
        restart_ok = mock.Mock(returncode=0, stdout="", stderr="")
        show = mock.Mock(returncode=0, stdout="MainPID=4321\nActiveState=active\n", stderr="")
        with mock.patch.object(restart, "_pid_alive", return_value=True), mock.patch.object(
            restart, "_systemd_unit", return_value=restart.WEB_UNIT
        ), mock.patch.object(
            restart, "_systemctl_scope", return_value=["systemctl", "--user"]
        ), mock.patch.object(restart, "build_id", return_value="abc1234"), mock.patch.object(
            restart, "_http_health", return_value=None
        ), mock.patch.object(restart.subprocess, "run", side_effect=[restart_ok, show]):
            result = restart.restart_web(self.settings, timeout=0.1)
        self.assertTrue(result["web"].startswith("failed:"), result["web"])
        self.assertIn("4321", result["web"])

    def test_web_restart_reports_failed_systemd_restart(self) -> None:
        (self.settings.runtime_dir / "web.json").write_text(
            json.dumps({"pid": 4321, "host": "127.0.0.1", "port": 8787}), encoding="utf-8"
        )
        completed = mock.Mock(returncode=1, stdout="", stderr="unit failed")
        with mock.patch.object(restart, "_pid_alive", return_value=True), mock.patch.object(
            restart, "_systemd_unit", return_value=restart.WEB_UNIT
        ), mock.patch.object(
            restart, "_systemctl_scope", return_value=["systemctl", "--user"]
        ), mock.patch.object(restart.subprocess, "run", return_value=completed):
            result = restart.restart_web(self.settings)
        self.assertTrue(result["web"].startswith("failed:"))

    def test_web_restart_skips_when_pid_is_invisible(self) -> None:
        # flock says the panel is up, but its pid is unreadable in this namespace
        (self.settings.runtime_dir / "web.json").write_text(
            json.dumps({"pid": 4321, "host": "127.0.0.1", "port": 8787}), encoding="utf-8"
        )
        with mock.patch.object(restart, "_pid_alive", return_value=False), mock.patch.object(
            restart, "_path_lock_held", return_value=True
        ), mock.patch.object(restart, "_systemd_unit", return_value=None):
            result = restart.restart_web(self.settings)
        self.assertEqual("skipped:unknown", result["web"])

    def test_ensure_web_starts_a_stopped_panel(self) -> None:
        stopped = {"running": False, "state": "stopped", "pid": None, "host": "127.0.0.1", "port": 8787, "build": None}
        running = dict(stopped, running=True, state="running", pid=5555)
        with mock.patch.object(restart, "web_info", side_effect=[stopped, running]), mock.patch.object(
            restart, "_pid_alive", return_value=True
        ), mock.patch.object(restart, "_spawn_web", return_value=5555) as spawn:
            result = restart.ensure_web(self.settings, timeout=5.0)
        self.assertEqual("started", result["web"])
        self.assertEqual(5555, result["pid"])
        spawn.assert_called_once()

    def test_ensure_web_leaves_a_current_panel_alone(self) -> None:
        info = {"running": True, "state": "running", "pid": 5555, "host": "127.0.0.1", "port": 8787, "build": "abc1234"}
        with mock.patch.object(restart, "web_info", return_value=info), mock.patch.object(
            restart, "build_id", return_value="abc1234"
        ), mock.patch.object(restart, "restart_web") as restart_web:
            result = restart.ensure_web(self.settings)
        self.assertEqual("current", result["web"])
        restart_web.assert_not_called()

    def test_web_request_round_trips(self) -> None:
        path = restart.request_web(self.settings, "update")
        self.assertTrue(path.is_file())
        self.assertEqual("update", restart.take_web_request(self.settings))
        self.assertIsNone(restart.take_web_request(self.settings))


    def test_describe_stays_unknown_when_started_marker_is_another_pid(self) -> None:
        # a started line for a different pid means a restart is in flight: the
        # pid in the lock is not proven alive yet
        (self.settings.runtime_dir / "supervisor.lock").write_text("4194304", encoding="utf-8")
        (self.settings.logs_dir / "supervisor.log").write_text(
            "[2026-11-19T17:42:20Z] supervisor started: pid=4194305, build=4799a05\n",
            encoding="utf-8",
        )
        with mock.patch.object(restart, "_pid_alive", return_value=False), mock.patch.object(
            restart, "_lock_held", return_value=True
        ), mock.patch.object(restart, "_systemd_unit", return_value=None):
            info = restart.describe(self.settings)
        self.assertEqual("unknown", info["state"])
        self.assertFalse(info["running"])

    def test_describe_reports_running_when_pid_visible(self) -> None:
        (self.settings.runtime_dir / "supervisor.lock").write_text("4194304", encoding="utf-8")
        with mock.patch.object(restart, "_pid_alive", return_value=True), mock.patch.object(
            restart, "_lock_held", return_value=True
        ), mock.patch.object(restart, "_systemd_unit", return_value=None):
            info = restart.describe(self.settings)
        self.assertIs(True, info["running"])
        self.assertEqual("running", info["state"])

    def test_describe_reports_stopped_when_lock_free(self) -> None:
        (self.settings.runtime_dir / "supervisor.lock").write_text("4194304", encoding="utf-8")
        with mock.patch.object(restart, "_pid_alive", return_value=False), mock.patch.object(
            restart, "_lock_held", return_value=False
        ):
            info = restart.describe(self.settings)
        self.assertIsNone(info["pid"])
        self.assertEqual("stopped", info["state"])

    def test_supervisor_pid_trusts_held_lock_over_invisible_pid(self) -> None:
        (self.settings.runtime_dir / "supervisor.lock").write_text("4194304", encoding="utf-8")
        with mock.patch.object(restart, "_pid_alive", return_value=False), mock.patch.object(
            restart, "_lock_held", return_value=True
        ):
            self.assertEqual(4194304, restart.supervisor_pid(self.settings))

    def test_cli_status_exit_code_distinguishes_unknown(self) -> None:
        args = argparse.Namespace(home=str(self.home), restart_command="status")
        with mock.patch.object(
            restart, "describe", return_value={"running": False, "state": "unknown"}
        ), mock.patch("sys.stdout", io.StringIO()):
            self.assertEqual(cli.cmd_restart(args), 3)
        with mock.patch.object(
            restart, "describe", return_value={"running": False, "state": "stopped"}
        ), mock.patch("sys.stdout", io.StringIO()):
            self.assertEqual(cli.cmd_restart(args), 1)
        with mock.patch.object(
            restart,
            "describe",
            return_value={"running": "unknown_due_to_sandbox", "state": "unknown_due_to_sandbox"},
        ), mock.patch("sys.stdout", io.StringIO()):
            self.assertEqual(cli.cmd_restart(args), 3)
        with mock.patch.object(
            restart, "describe", return_value={"running": True, "state": "running"}
        ), mock.patch("sys.stdout", io.StringIO()):
            self.assertEqual(cli.cmd_restart(args), 0)

    def test_request_round_trip(self) -> None:
        path = restart.request(self.settings, "config change")
        self.assertTrue(path.is_file())
        self.assertTrue(restart.describe(self.settings)["requested"])
        self.assertEqual("config change", restart.take_request(self.settings))
        self.assertIsNone(restart.take_request(self.settings))

    def test_request_records_requester_and_time(self) -> None:
        restart.request(self.settings, "config change", by="ops")
        info = restart.pending(self.settings)
        self.assertTrue(info["requested"])
        self.assertEqual("ops", info["requested_by"])
        self.assertEqual("config change", info["reason"])
        self.assertEqual(1, info["asks"])
        self.assertRegex(info["requested_at"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
        self.assertGreaterEqual(info["age_s"], 0)
        status = restart.describe(self.settings)
        self.assertTrue(status["requested"])
        self.assertEqual("ops", status["requested_by"])
        self.assertEqual(1, status["requested_asks"])

    def test_second_request_same_reason_coalesces_without_resetting_first(self) -> None:
        restart.request(self.settings, "config change", by="ops")
        first = restart.pending(self.settings)
        restart.request(self.settings, "config change", by="implementer")
        second = restart.pending(self.settings)
        self.assertEqual(2, second["asks"])
        self.assertEqual("ops", second["requested_by"])
        self.assertEqual(first["requested_at"], second["requested_at"])
        self.assertEqual("config change", second["reason"])
        # still exactly one flag for the supervisor to consume
        self.assertEqual(2, restart.describe(self.settings)["requested_asks"])

    def test_second_request_different_reason_is_kept_as_coalesced_note(self) -> None:
        restart.request(self.settings, "org.json change", by="ops")
        first = restart.pending(self.settings)
        restart.request(self.settings, "stale build", by="frontend")
        second = restart.pending(self.settings)
        self.assertEqual(2, second["asks"])
        self.assertEqual(first["requested_at"], second["requested_at"])
        self.assertEqual("org.json change", second["reason"])
        raw = json.loads((self.settings.runtime_dir / restart.REQUEST_FILE).read_text(encoding="utf-8"))
        self.assertEqual(["org.json change", "stale build"], [ask["reason"] for ask in raw["asks"]])
        self.assertEqual(["ops", "frontend"], [ask["by"] for ask in raw["asks"]])

    def test_request_coalescing_is_capped_but_keeps_first_ask(self) -> None:
        restart.request(self.settings, "first", by="ops")
        for index in range(restart.MAX_REQUEST_ASKS + 5):
            restart.request(self.settings, f"ask {index}", by="implementer")
        info = restart.pending(self.settings)
        self.assertEqual(restart.MAX_REQUEST_ASKS + 6, info["asks"])
        raw = json.loads((self.settings.runtime_dir / restart.REQUEST_FILE).read_text(encoding="utf-8"))
        self.assertEqual(restart.MAX_REQUEST_ASKS, len(raw["asks"]))
        self.assertEqual("first", raw["asks"][0]["reason"])
        self.assertEqual("ops", raw["asks"][0]["by"])

    def test_take_request_clears_flag_and_reports_requester(self) -> None:
        restart.request(self.settings, "config change", by="ops")
        restart.request(self.settings, "stale build", by="frontend")
        text = restart.take_request(self.settings)
        self.assertIn("config change", text)
        self.assertIn("by ops", text)
        self.assertIn("2 asks", text)
        self.assertIsNone(restart.pending(self.settings))
        self.assertIsNone(restart.take_request(self.settings))

    def test_legacy_plain_text_request_still_visible_and_consumed(self) -> None:
        (self.settings.runtime_dir / restart.REQUEST_FILE).write_text("old style reason\n", encoding="utf-8")
        info = restart.pending(self.settings)
        self.assertTrue(info["requested"])
        self.assertEqual("old style reason", info["reason"])
        self.assertEqual("unknown", info["requested_by"])
        # coalescing rewrites it as JSON without losing the original ask
        restart.request(self.settings, "new reason", by="ops")
        info = restart.pending(self.settings)
        self.assertEqual(2, info["asks"])
        self.assertEqual("old style reason", info["reason"])
        self.assertEqual("new reason", restart.take_request_detail(self.settings)["asks"][-1]["reason"])

    def test_cli_pending_reports_flag_and_exit_codes(self) -> None:
        args = argparse.Namespace(home=str(self.home), restart_command="pending", json=True)
        out = io.StringIO()
        with mock.patch("sys.stdout", out):
            self.assertEqual(cli.cmd_restart(args), 1)
        self.assertEqual(False, json.loads(out.getvalue())["requested"])
        restart.request(self.settings, "config change", by="ops")
        out = io.StringIO()
        with mock.patch("sys.stdout", out):
            self.assertEqual(cli.cmd_restart(args), 0)
        payload = json.loads(out.getvalue())
        self.assertTrue(payload["requested"])
        self.assertEqual("ops", payload["requested_by"])
        self.assertEqual(1, payload["asks"])

    def test_cli_request_prints_already_requested_without_resetting(self) -> None:
        args = argparse.Namespace(home=str(self.home), restart_command="request", reason="org.json change", by="ops")
        out = io.StringIO()
        with mock.patch("sys.stdout", out):
            self.assertEqual(cli.cmd_restart(args), 0)
        first = restart.pending(self.settings)
        self.assertIn("restart requested", out.getvalue())
        args = argparse.Namespace(home=str(self.home), restart_command="request", reason="stale build", by="frontend")
        out = io.StringIO()
        with mock.patch("sys.stdout", out):
            self.assertEqual(cli.cmd_restart(args), 0)
        self.assertIn("already requested", out.getvalue())
        self.assertIn("by ops", out.getvalue())
        self.assertIn("2 asks", out.getvalue())
        second = restart.pending(self.settings)
        self.assertEqual(first["requested_at"], second["requested_at"])
        self.assertEqual("ops", second["requested_by"])

    def test_supervisor_honors_request_between_runs(self) -> None:
        supervisor = Supervisor(self.settings, self.org)
        try:
            restart.request(self.settings, "test")
            with mock.patch.object(restart, "managed_unit", return_value=None):
                supervisor._restart_if_requested(self.conn)
            self.assertTrue(supervisor._stop.is_set())
            # process backend: cmd_daemon must spawn the replacement itself
            self.assertTrue(supervisor.respawn_requested)
            self.assertFalse((self.settings.runtime_dir / restart.REQUEST_FILE).exists())
        finally:
            supervisor.close()

    def test_supervisor_leaves_respawn_to_systemd(self) -> None:
        supervisor = Supervisor(self.settings, self.org)
        try:
            restart.request(self.settings, "test")
            with mock.patch.object(restart, "managed_unit", return_value="agentsctl.service"):
                supervisor._restart_if_requested(self.conn)
            self.assertTrue(supervisor._stop.is_set())
            self.assertFalse(supervisor.respawn_requested)
        finally:
            supervisor.close()

    def test_panel_is_unsupervised_when_only_the_daemon_unit_exists(self) -> None:
        # Stage 2 home: agentsctl.service runs `agentsctl daemon` alone, so the
        # daemon must keep calling ensure_web until a panel unit is enabled.
        with mock.patch.object(restart, "managed_unit", return_value="agentsctl.service"), mock.patch.object(
            restart, "web_unit_installed", return_value=False
        ):
            self.assertFalse(restart.panel_supervised_by_unit(os.getpid()))

    def test_panel_is_supervised_when_both_units_exist(self) -> None:
        with mock.patch.object(restart, "managed_unit", return_value="agentsctl.service"), mock.patch.object(
            restart, "web_unit_installed", return_value=True
        ):
            self.assertTrue(restart.panel_supervised_by_unit(os.getpid()))

    def test_web_unit_installed_requires_unit_and_enable_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp)
            unit = config / "systemd" / "user" / restart.WEB_UNIT
            unit.parent.mkdir(parents=True)
            unit.write_text("[Service]\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(config)}):
                self.assertFalse(restart.web_unit_installed())
                wants = unit.parent / "default.target.wants"
                wants.mkdir()
                (wants / restart.WEB_UNIT).symlink_to(unit)
                self.assertTrue(restart.web_unit_installed())

    def test_supervisor_defers_request_while_runs_active(self) -> None:
        supervisor = Supervisor(self.settings, self.org)
        try:
            restart.request(self.settings, "test")
            supervisor._active = 1
            self.assertTrue(supervisor._restart_if_requested(self.conn))
            self.assertFalse(supervisor._stop.is_set())
            self.assertTrue((self.settings.runtime_dir / restart.REQUEST_FILE).exists())
        finally:
            supervisor.close()

    def test_supervisor_forces_stop_after_bounded_restart_grace(self) -> None:
        supervisor = Supervisor(self.settings, self.org)
        try:
            path = restart.request(self.settings, "stale build", by="ops")
            data = json.loads(path.read_text(encoding="utf-8"))
            data["requested_at"] = time.strftime(
                "%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 901)
            )
            path.write_text(json.dumps(data, sort_keys=True) + "\n", encoding="utf-8")
            # The old idle-starvation cap is gone: a queued restart is bounded
            # by stop_policy.restart_grace_seconds, measured from this
            # supervisor's first observation of the request -- a stale request
            # left over a boot or deferral gets a full grace, not an immediate
            # force-stop on the first loop.
            self.settings.env["AGENTS_RESTART_IDLE_STARVE_SECONDS"] = "120"
            supervisor._active = 1
            stderr = io.StringIO()
            with mock.patch.object(restart, "managed_unit", return_value=None), mock.patch.object(
                runner, "terminate_process"
            ) as terminate, mock.patch("sys.stderr", stderr):
                self.assertTrue(supervisor._restart_if_requested(self.conn))
                self.assertFalse(supervisor._stop.is_set())
                self.assertTrue(path.exists())
                supervisor._restart_observed_at = time.time() - 901
                self.assertTrue(supervisor._restart_if_requested(self.conn))
            terminate.assert_not_called()
            self.assertTrue(supervisor._stop.is_set())
            self.assertTrue(supervisor.respawn_requested)
            self.assertFalse(path.exists())
            self.assertIn("restart grace", stderr.getvalue())
            self.assertNotIn("starved ", stderr.getvalue())
        finally:
            supervisor.close()

    def test_supervisor_honors_request_once_active_runs_finish(self) -> None:
        supervisor = Supervisor(self.settings, self.org)
        try:
            path = restart.request(self.settings, "stale build", by="ops")
            supervisor._active = 1
            self.assertTrue(supervisor._restart_if_requested(self.conn))
            self.assertFalse(supervisor._stop.is_set())
            self.assertTrue(path.exists())
            # the last active run ended normally: consume and let the daemon exit
            supervisor._active = 0
            stderr = io.StringIO()
            with mock.patch.object(restart, "managed_unit", return_value=None), mock.patch(
                "sys.stderr", stderr
            ):
                self.assertTrue(supervisor._restart_if_requested(self.conn))
            self.assertTrue(supervisor._stop.is_set())
            self.assertTrue(supervisor.respawn_requested)
            self.assertFalse(path.exists())
            self.assertRegex(stderr.getvalue(), r"pending \d+s")
        finally:
            supervisor.close()

    def test_dispatch_claims_nothing_while_restart_pending(self) -> None:
        supervisor = Supervisor(self.settings, self.org)
        try:
            restart.request(self.settings, "stale build", by="ops")
            with mock.patch.object(inbox, "claim") as claim:
                self.assertEqual(0, supervisor.dispatch(self.conn))
            claim.assert_not_called()
        finally:
            supervisor.close()

    def test_supervisor_restarts_panel_while_runs_active(self) -> None:
        supervisor = Supervisor(self.settings, self.org)
        try:
            path = restart.request_web(self.settings, "panel is stale")
            supervisor._active = 2
            with mock.patch.object(
                restart, "ensure_web", return_value={"web": "restarted", "pid": 4242}
            ) as ensure:
                supervisor._restart_if_requested(self.conn)
            ensure.assert_called_once()
            # the panel is restarted, but the supervisor itself keeps running
            self.assertFalse(supervisor._stop.is_set())
            self.assertFalse(path.exists())
        finally:
            supervisor.close()

    def test_cli_refuses_restart_inside_agent_run(self) -> None:
        args = argparse.Namespace(home=str(self.home), restart_command=None, timeout=1.0)
        buffer = io.StringIO()
        with mock.patch.dict(os.environ, {"AGENTS_AGENT": "main"}), mock.patch("sys.stderr", buffer):
            self.assertEqual(cli.cmd_restart(args), 2)
        self.assertIn("refusing", buffer.getvalue())

    def test_cli_request_queues_file(self) -> None:
        args = argparse.Namespace(home=str(self.home), restart_command="request", reason="docs")
        buffer = io.StringIO()
        with mock.patch("sys.stdout", buffer):
            self.assertEqual(cli.cmd_restart(args), 0)
        self.assertTrue((self.settings.runtime_dir / restart.REQUEST_FILE).is_file())


    def test_respawn_refuses_while_lock_held(self) -> None:
        lock = self.settings.runtime_dir / "supervisor.lock"
        import fcntl

        with lock.open("a+", encoding="utf-8") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            handle.write(str(os.getpid()))
            handle.flush()
            with mock.patch.object(restart, "_spawn") as spawn:
                with self.assertRaises(RuntimeError):
                    restart.respawn(self.settings, timeout=1.0)
                spawn.assert_not_called()
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


class QueuedRestartRespawnTests(unittest.TestCase):
    """End-to-end: a queued request must bring the process backend back up."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        config = self.home / "system" / "config"
        config.mkdir(parents=True)
        (config / "org.json").write_text(
            json.dumps({"agents": {"main": {"role": "test"}}, "projects": {}, "schedules": []}),
            encoding="utf-8",
        )
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.log_path = self.home / "daemon.out"
        self.daemon: subprocess.Popen | None = None

    def tearDown(self) -> None:
        if self.daemon is not None and self.daemon.poll() is None:
            self.daemon.terminate()
            try:
                self.daemon.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.daemon.kill()
        pid = restart._lock_pid(self.settings)
        if pid is not None and restart.supervisor_pid(self.settings) == pid:
            try:
                os.kill(pid, 15)
            except OSError:
                pass
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and restart._lock_held(self.settings) is not False:
                time.sleep(0.2)
        self._tmp.cleanup()

    def _daemon_env(self) -> dict:
        env = {k: v for k, v in os.environ.items() if k != "AGENTS_AGENT"}
        # model a bare daemon: systemd markers would make it defer to a unit
        env.pop("INVOCATION_ID", None)
        env.pop("JOURNAL_STREAM", None)
        env.update(
            {
                "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
                "AGENTS_POLL_SECONDS": "0.2",
                "AGENTS_GARDEN_SECONDS": "0",
                "AGENTS_PRUNE_SECONDS": "0",
                "AGENTS_CANARY_SLOT_NOW": "2026-12-31T19:20:00Z",
            }
        )
        return env

    def _start_daemon(self) -> subprocess.Popen:
        with self.log_path.open("ab") as handle:
            proc = subprocess.Popen(
                [sys.executable, "-m", "agentsctl.cli", "--home", str(self.home), "daemon"],
                cwd=str(self.home),
                env=self._daemon_env(),
                stdin=subprocess.DEVNULL,
                stdout=handle,
                stderr=handle,
                start_new_session=True,
            )
        return proc

    def _wait_for_lock_pid(self, predicate, timeout: float = 30.0) -> int:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            pid = restart._lock_pid(self.settings)
            if pid is not None and predicate(pid) and restart._lock_held(self.settings) is True:
                return pid
            time.sleep(0.2)
        self.fail(f"lock pid never satisfied predicate; log:\n{self.log_path.read_text()}")

    def test_queued_request_respawns_and_consumes_request(self) -> None:
        self.daemon = self._start_daemon()
        try:
            old = self._wait_for_lock_pid(lambda pid: True)
            self.assertEqual(self.daemon.pid, old)

            restart.request(self.settings, "regression test")

            self.assertEqual(0, self.daemon.wait(timeout=60), self.log_path.read_text())
            self.assertFalse((self.settings.runtime_dir / restart.REQUEST_FILE).exists())

            new = self._wait_for_lock_pid(lambda pid: pid != old, timeout=60)
            self.assertNotEqual(old, new)
            self.assertEqual(new, restart._lock_pid(self.settings))

            log = self.log_path.read_text()
            self.assertIn(f"pid={new}", log)
            self.assertIn("build=", log)

            conn = db.connect(self.settings.db_path)
            try:
                row = conn.execute(
                    "SELECT detail_json FROM audit WHERE action = 'supervisor.restart' ORDER BY id DESC LIMIT 1"
                ).fetchone()
            finally:
                conn.close()
            self.assertIsNotNone(row)
            self.assertIn("regression test", row["detail_json"])

            # duplicate-supervisor guard: a second daemon must refuse the lock
            second = self._start_daemon()
            self.assertEqual(3, second.wait(timeout=30), self.log_path.read_text())
            self.assertEqual(new, restart._lock_pid(self.settings))
        finally:
            if self.daemon.poll() is None:
                self.daemon.terminate()


class LocationTests(unittest.TestCase):
    """Host-local site identity: parsing, prompts, outbox tagging and intake."""

    def settings(self, **env) -> Settings:
        return Settings(home=Path(tempfile.mkdtemp()), file_env=dict(env), env={})

    def org(self, agent: AgentConfig) -> Org:
        return Org(
            agents={agent.name: agent},
            projects={},
            schedules=[],
            defaults={},
            source=Path(tempfile.mkdtemp()) / "org.json",
        )

    def test_defaults_to_home(self) -> None:
        site = location.load(self.settings())
        self.assertEqual(site.name, "home")
        self.assertEqual(site.peers, {})
        self.assertEqual(site.tag, "[home]")

    def test_normalizes_and_validates(self) -> None:
        self.assertEqual(location.normalize("  Office "), "office")
        self.assertEqual(location.normalize(""), "home")
        self.assertEqual(location.normalize(None), "home")
        for bad in ("bad name", "-lead", "a" * 33, "semi;colon"):
            with self.assertRaises(location.LocationError):
                location.normalize(bad)

    def test_peers_parse_and_self_is_dropped(self) -> None:
        site = location.load(
            self.settings(
                AGENTS_LOCATION="office",
                AGENTS_LOCATION_PEERS="home=agents@home.example, office=agents@office.example",
            )
        )
        self.assertEqual(site.peers, {"home": "agents@home.example"})
        self.assertEqual(site.peer_address("HOME"), "agents@home.example")
        self.assertIsNone(site.peer_address("nowhere"))

    def test_bad_peer_entry_is_an_error(self) -> None:
        with self.assertRaises(location.LocationError):
            location.load(self.settings(AGENTS_LOCATION_PEERS="home=not-an-address"))

    def test_mixed_case_peer_address_is_normalized(self) -> None:
        settings = self.settings(
            AGENTS_LOCATION="office",
            AGENTS_LOCATION_PEERS="Home=Agents@Home.Example",
            AGENTS_EMAIL_FROM="agents@office.example",
            AGENTS_EMAIL_TO="human@example.com",
            AGENTS_IMAP_HOST="imap.example.test",
            AGENTS_IMAP_USER="agents@office.example",
            AGENTS_IMAP_PASSWORD="secret",
        )
        site = location.load(settings)
        self.assertEqual(site.peers, {"home": "agents@home.example"})
        config = email_intake.load_config(settings)
        self.assertIn("agents@home.example", config.allowed_senders)
        self.assertNotIn("agents@home.example", config.ignored_senders)

        message = EmailMessage()
        message["From"] = "Agents@Home.Example"
        message["To"] = "agents@office.example"
        message["Subject"] = "[agents] [home] status"
        message["Message-ID"] = "<peer-mixed@example.test>"
        message["Date"] = "Mon, 16 Nov 2026 03:00:00 +0000"
        message["Authentication-Results"] = "mx.example.test; dkim=pass spf=pass dmarc=pass"
        message.set_content("hello from home")
        parsed = email_intake.parse_message(
            message.as_bytes(), settings=settings, org=self.org(AgentConfig(name="main"))
        )
        self.assertEqual(parsed["sender"], "agents@home.example")
        self.assertEqual(parsed["origin_site"], "home")

    def test_duplicate_peer_name_is_an_error(self) -> None:
        with self.assertRaises(location.LocationError):
            location.load(
                self.settings(
                    AGENTS_LOCATION_PEERS="home=a@home.example, HOME=b@home.example"
                )
            )

    def test_describe_reports_invalid_without_raising(self) -> None:
        info = location.describe(self.settings(AGENTS_LOCATION="bad name"))
        self.assertFalse(info["configured"])
        self.assertIn("invalid location", info["error"])

    def test_address_prefers_from_then_smtp_user(self) -> None:
        site = location.load(self.settings())
        self.assertEqual(
            site.address(self.settings(AGENTS_EMAIL_FROM="a@x.test", AGENTS_SMTP_USER="b@x.test")),
            "a@x.test",
        )
        self.assertEqual(site.address(self.settings(AGENTS_SMTP_USER="b@x.test")), "b@x.test")
        self.assertIsNone(site.address(self.settings()))

    def _prompt_message(self, message_id: str, body: str = "b") -> dict:
        return {
            "id": message_id,
            "root_id": "msg_root",
            "reply_to": None,
            "sender": "human@example.com",
            "type": "task",
            "priority": 1,
            "subject": "s",
            "body": body,
            "refs_json": "{}",
        }

    def test_prompt_prefix_is_byte_identical_across_message_ids(self) -> None:
        """SI-029: the cacheable prefix must not depend on the message."""
        settings = self.settings()
        agent = AgentConfig(name="main", role="Chief of Staff")
        org = self.org(agent)
        first = prompts.build_prompt(
            agent=agent,
            project=None,
            message=self._prompt_message("msg_a", "first body"),
            org=org,
            home=settings.home,
            result_path=settings.home / "runtime" / "out" / "run_a" / "result.json",
            cwd=settings.home,
            settings=settings,
        )
        second = prompts.build_prompt(
            agent=agent,
            project=None,
            message=self._prompt_message("msg_b", "second body"),
            org=org,
            home=settings.home,
            result_path=settings.home / "runtime" / "out" / "run_b" / "result.json",
            cwd=settings.home,
            settings=settings,
        )
        head_a, tail_a = prompts.split_cache_breakpoint(first)
        head_b, _ = prompts.split_cache_breakpoint(second)
        self.assertIn(prompts.CACHE_BREAKPOINT, first)
        self.assertEqual(head_a, head_b)
        self.assertNotIn("msg_a", head_a)
        self.assertNotIn("run_a", head_a)
        self.assertNotIn("first body", head_a)
        self.assertIn("msg_a", tail_a)

    def test_prompt_metadata_reports_assembled_bytes(self) -> None:
        settings = self.settings()
        agent = AgentConfig(name="main", role="Chief of Staff")
        meta: dict = {}
        prompt = prompts.build_prompt(
            agent=agent,
            project=None,
            message=self._prompt_message("msg_m"),
            org=self.org(agent),
            home=settings.home,
            result_path=settings.home / "result.json",
            cwd=settings.home,
            settings=settings,
            meta=meta,
        )
        self.assertEqual(meta["bytes"], len(prompt))
        self.assertLess(meta["static_bytes"], meta["bytes"])
        self.assertEqual(meta["journal_cap"], 3)

    def test_journal_injection_is_capped_and_recorded(self) -> None:
        settings = self.settings()
        agent = AgentConfig(name="main", role="Chief of Staff")
        org = self.org(agent)
        items = [
            {"scope": "agent", "key": f"journal.day{i}", "value": f"journal note {i}", "kind": "journal"}
            for i in range(6)
        ]
        meta: dict = {}
        with mock.patch.object(prompts.memory_store, "select_context", return_value=items):
            prompt = prompts.build_prompt(
                agent=agent,
                project=None,
                message=self._prompt_message("msg_j"),
                org=org,
                home=settings.home,
                result_path=settings.home / "result.json",
                cwd=settings.home,
                conn=object(),
                settings=settings,
                meta=meta,
            )
        self.assertEqual(meta["journal_cap"], 3)
        self.assertEqual(meta["journal_injected"], 3)
        self.assertNotIn("journal note 0", prompt)
        self.assertIn("journal note 5", prompt)

        org.prompt = {"journal_limit": 1}
        with mock.patch.object(prompts.memory_store, "select_context", return_value=items):
            one = prompts.build_prompt(
                agent=agent,
                project=None,
                message=self._prompt_message("msg_j2"),
                org=org,
                home=settings.home,
                result_path=settings.home / "result.json",
                cwd=settings.home,
                conn=object(),
                settings=settings,
            )
        self.assertIn("journal note 5", one)
        self.assertNotIn("journal note 4", one)

    def test_memory_facts_duplicated_with_memory_or_org_appear_once(self) -> None:
        settings = self.settings()
        agent = AgentConfig(name="main", role="Chief of Staff")
        org = self.org(agent)
        same = "one durable fact stated twice with the same wording"
        org_path = f"shared memory and decisions: {settings.home / 'shared' / 'memory'}"
        items = [
            {"scope": "agent", "key": "k1", "value": same, "kind": "fact"},
            {"scope": "shared", "key": "k2", "value": same, "kind": "fact"},
            {"scope": "agent", "key": "k3", "value": org_path, "kind": "fact"},
        ]
        with mock.patch.object(prompts.memory_store, "select_context", return_value=items):
            prompt = prompts.build_prompt(
                agent=agent,
                project=None,
                message=self._prompt_message("msg_d"),
                org=org,
                home=settings.home,
                result_path=settings.home / "result.json",
                cwd=settings.home,
                conn=object(),
                settings=settings,
            )
        self.assertEqual(prompt.count(same), 1)
        self.assertEqual(prompt.count(org_path), 1)

    def _write_memory_fixture(self, settings: Settings, agent_name: str) -> None:
        profile = settings.home / "agents" / agent_name / "memory"
        profile.mkdir(parents=True, exist_ok=True)
        (profile / "facts.md").write_text("- lane secret fact\n", encoding="utf-8")
        (profile / "state.json").write_text(
            '{"open_loops": ["lane secret loop"]}', encoding="utf-8"
        )
        shared = settings.home / "shared" / "memory"
        shared.mkdir(parents=True, exist_ok=True)
        (shared / "facts.md").write_text("- shared secret fact\n", encoding="utf-8")

    def test_provider_lane_prompt_withholds_memory_and_state(self) -> None:
        """A BYOK lane is a consent boundary: no facts, journals or open loops."""
        lane = ProviderOverride(
            type="openai",
            base_url="https://generativelanguage.googleapis.com/v1beta/openai",
            model="gemini-2.5-flash",
            api_key_env="GEMINI_API_KEY",
        )
        settings = self.settings(GEMINI_API_KEY="lane-key")
        self._write_memory_fixture(settings, "scout")
        agent = AgentConfig(name="scout", role="Scout", provider=lane)
        meta: dict = {}
        prompt = prompts.build_prompt(
            agent=agent,
            project=None,
            message=self._prompt_message("msg_lane"),
            org=self.org(agent),
            home=settings.home,
            result_path=settings.home / "result.json",
            cwd=settings.home,
            settings=settings,
            meta=meta,
        )
        self.assertNotIn("lane secret fact", prompt)
        self.assertNotIn("shared secret fact", prompt)
        self.assertNotIn("lane secret loop", prompt)
        self.assertIn("suppressed: per-agent provider lane", prompt)
        self.assertEqual(meta["lane_scoped"], 1)
        self.assertEqual(meta["memory_suppressed"], 1)

    def test_declared_lane_without_a_key_keeps_memory(self) -> None:
        # Fail-closed: without the key the run uses the default provider, so the
        # prompt is not lane-scoped and memory injection is unchanged.
        lane = ProviderOverride(
            type="openai",
            base_url="https://generativelanguage.googleapis.com/v1beta/openai",
            model="gemini-2.5-flash",
            api_key_env="GEMINI_API_KEY",
        )
        settings = self.settings()
        self._write_memory_fixture(settings, "scout")
        agent = AgentConfig(name="scout", role="Scout", provider=lane)
        meta: dict = {}
        prompt = prompts.build_prompt(
            agent=agent,
            project=None,
            message=self._prompt_message("msg_nokey"),
            org=self.org(agent),
            home=settings.home,
            result_path=settings.home / "result.json",
            cwd=settings.home,
            settings=settings,
            meta=meta,
        )
        self.assertIn("lane secret fact", prompt)
        self.assertEqual(meta["lane_scoped"], 0)

    def test_prompt_names_the_site_and_peers(self) -> None:
        settings = self.settings(
            AGENTS_LOCATION="office", AGENTS_LOCATION_PEERS="home=agents@home.example"
        )
        agent = AgentConfig(name="main", role="Chief of Staff")
        prompt = prompts.build_prompt(
            agent=agent,
            message={
                "id": "msg_1",
                "root_id": "msg_1",
                "reply_to": None,
                "sender": "human@example.com",
                "type": "task",
                "priority": 1,
                "subject": "s",
                "body": "b",
                "refs_json": "{}",
            },
            home=settings.home,
            org=self.org(agent),
            project=None,
            result_path=settings.home / "result.json",
            cwd=settings.home,
            settings=settings,
        )
        self.assertIn("location: `office`", prompt)
        self.assertIn("home=agents@home.example", prompt)

    def test_prompt_without_settings_has_no_location_block(self) -> None:
        agent = AgentConfig(name="main", role="Chief of Staff")
        prompt = prompts.build_prompt(
            agent=agent,
            message={
                "id": "msg_1",
                "root_id": "msg_1",
                "reply_to": None,
                "sender": "human@example.com",
                "type": "task",
                "priority": 1,
                "subject": "s",
                "body": "b",
                "refs_json": "{}",
            },
            home=Path(tempfile.mkdtemp()),
            org=self.org(agent),
            project=None,
            result_path=Path(tempfile.mkdtemp()) / "result.json",
            cwd=Path(tempfile.mkdtemp()),
        )
        self.assertNotIn("location:", prompt)

    def test_outbox_tags_subject_and_header(self) -> None:
        item = outbox.OutboxItem(
            id="out_1",
            kind="reply",
            agent="main",
            sender="agents@office.example",
            recipients=["agents@home.example"],
            subject="[agents] hello",
            body="b",
            message_id="<o1@example.test>",
            root_id=None,
            agent_message_id=None,
            status="queued",
            attempts=0,
            created_at="2026-11-18T00:00:00Z",
            in_reply_to=None,
            references=[],
            attachments=[],
            error=None,
            sent_at=None,
        )
        config = notifier.EmailConfig(
            host="smtp.example.test",
            port=587,
            user="u",
            password="p",
            sender="agents@office.example",
            recipients=["agents@home.example"],
        )
        message = outbox._build(item, config, "office")
        self.assertEqual(message["Subject"], "[agents] [office] hello")
        self.assertEqual(message["X-Agents-Location"], "office")
        # Already-tagged subjects are not tagged twice.
        again = outbox._build(item, config, "office")
        self.assertEqual(again["Subject"], "[agents] [office] hello")

    def test_outbox_retags_reply_without_stacking(self) -> None:
        item = outbox.OutboxItem(
            id="out_2",
            kind="reply",
            agent="main",
            sender="agents@office.example",
            recipients=["agents@home.example"],
            subject="[agents] [home] status",
            body="b",
            message_id="<o2@example.test>",
            root_id=None,
            agent_message_id=None,
            status="queued",
            attempts=0,
            created_at="2026-11-18T00:00:00Z",
            in_reply_to="<peer1@example.test>",
            references=["<peer1@example.test>"],
            attachments=[],
            error=None,
            sent_at=None,
        )
        config = notifier.EmailConfig(
            host="smtp.example.test",
            port=587,
            user="u",
            password="p",
            sender="agents@office.example",
            recipients=["agents@home.example"],
        )
        message = outbox._build(item, config, "office")
        self.assertEqual(message["Subject"], "[agents] [office] status")
        self.assertEqual(message["In-Reply-To"], "<peer1@example.test>")
        # A subject with no tags at all still gets exactly one of each.
        plain = outbox.OutboxItem(**{**item.__dict__, "subject": "status"})
        self.assertEqual(outbox._build(plain, config, "office")["Subject"], "[agents] [office] status")

    def test_peer_sender_requires_authentication(self) -> None:
        settings = self.settings(
            AGENTS_LOCATION="office",
            AGENTS_LOCATION_PEERS="home=agents@home.example",
            AGENTS_EMAIL_FROM="agents@office.example",
            AGENTS_EMAIL_TO="human@example.com",
            AGENTS_IMAP_HOST="imap.example.test",
            AGENTS_IMAP_USER="agents@office.example",
            AGENTS_IMAP_PASSWORD="secret",
            AGENTS_EMAIL_REQUIRE_AUTH="false",
        )
        config = email_intake.load_config(settings)
        self.assertFalse(config.require_auth)
        self.assertEqual(config.peer_senders, frozenset({"agents@home.example"}))

        message = EmailMessage()
        message["From"] = "agents@home.example"
        message["To"] = "agents@office.example"
        message["Subject"] = "[agents] [home] status"
        message["Message-ID"] = "<spoofed@example.test>"
        message["Date"] = "Mon, 16 Nov 2026 03:00:00 +0000"
        message.set_content("spoofed")
        parsed = email_intake.parse_message(
            message.as_bytes(), settings=settings, org=self.org(AgentConfig(name="main"))
        )
        self.assertIsNone(parsed["auth_ok"])
        self.assertEqual(parsed["origin_site"], "home")
        settings.ensure_dirs()
        conn = db.connect(settings.db_path)
        db.init_db(conn)
        try:
            result = email_intake.ingest(conn, settings, self.org(AgentConfig(name="main")), parsed)
        finally:
            conn.close()
        self.assertEqual(result["status"], "rejected")
        self.assertEqual(result["error"], "email authentication failed")

    def test_intake_accepts_peer_sender_and_records_origin(self) -> None:
        settings = self.settings(
            AGENTS_LOCATION="office",
            AGENTS_LOCATION_PEERS="home=agents@home.example",
            AGENTS_EMAIL_FROM="agents@office.example",
            AGENTS_EMAIL_TO="human@example.com",
            AGENTS_IMAP_HOST="imap.example.test",
            AGENTS_IMAP_USER="agents@office.example",
            AGENTS_IMAP_PASSWORD="secret",
        )
        config = email_intake.load_config(settings)
        self.assertIn("agents@home.example", config.allowed_senders)
        self.assertNotIn("agents@home.example", config.ignored_senders)

        message = EmailMessage()
        message["From"] = "agents@home.example"
        message["To"] = "agents@office.example"
        message["Subject"] = "[agents] [home] status"
        message["Message-ID"] = "<peer1@example.test>"
        message["Date"] = "Mon, 16 Nov 2026 03:00:00 +0000"
        message["Authentication-Results"] = "mx.example.test; dkim=pass spf=pass dmarc=pass"
        message.set_content("hello from home")
        parsed = email_intake.parse_message(
            message.as_bytes(), settings=settings, org=self.org(AgentConfig(name="main"))
        )
        self.assertEqual(parsed["origin_site"], "home")

    def test_cli_location_json(self) -> None:
        settings = self.settings(
            AGENTS_LOCATION="office",
            AGENTS_LOCATION_PEERS="home=agents@home.example",
            AGENTS_EMAIL_FROM="agents@office.example",
        )
        args = argparse.Namespace(home=str(settings.home), json=True)
        buffer = io.StringIO()
        with mock.patch.object(cli, "_settings", return_value=settings), mock.patch(
            "sys.stdout", buffer
        ):
            self.assertEqual(cli.cmd_location(args), 0)
        info = json.loads(buffer.getvalue())
        self.assertEqual(info["location"], "office")
        self.assertEqual(info["peers"], {"home": "agents@home.example"})

    def test_outbox_to_accepts_peer_name(self) -> None:
        settings = self.settings(
            AGENTS_LOCATION="office", AGENTS_LOCATION_PEERS="home=agents@home.example"
        )
        self.assertEqual(
            cli._resolve_recipients(settings, ["home", "human@example.com"]),
            ["agents@home.example", "human@example.com"],
        )
        with self.assertRaises(ConfigError) as ctx:
            cli._resolve_recipients(settings, ["nowhere"])
        self.assertIn("unknown location", str(ctx.exception))

    def test_outbox_to_web_uses_org_config(self) -> None:
        settings = self.settings()
        path = settings.home / "system" / "config" / "org.json"
        path.parent.mkdir(parents=True)
        config = {
            "outbox": {"web_ui": {"enabled": True, "recipients": ["web@example.com"]}}
        }
        path.write_text(json.dumps(config), encoding="utf-8")
        self.assertEqual(
            cli._resolve_recipients(settings, ["web", "human@example.com"]),
            ["web@example.com", "human@example.com"],
        )
        config["outbox"]["web_ui"]["enabled"] = False
        path.write_text(json.dumps(config), encoding="utf-8")
        with self.assertRaises(ConfigError) as ctx:
            cli._resolve_recipients(settings, ["web"])
        self.assertIn("no web UI recipient configured", str(ctx.exception))
        path.unlink()
        with self.assertRaises(ConfigError):
            cli._resolve_recipients(settings, ["web"])

    def test_artifact_deliver_resolves_web_alias(self) -> None:
        settings = self.settings(
            AGENTS_EMAIL_FROM="agents@home.example",
            AGENTS_EMAIL_TO="human@example.com",
            AGENTS_SMTP_HOST="smtp.example.test",
        )
        path = settings.home / "system" / "config" / "org.json"
        path.parent.mkdir(parents=True)
        path.write_text(
            json.dumps({"outbox": {"web_ui": {"recipients": ["web@example.com"]}}}),
            encoding="utf-8",
        )
        source = settings.home / "note.txt"
        source.write_text("hello", encoding="utf-8")
        art = artifacts.add(
            settings.home, source=source, artifact_type="text", title="Note", tool="test"
        )
        conn = db.connect(settings.db_path)
        db.init_db(conn)
        try:
            result = artifacts.deliver(conn, settings, art["id"], to=["web"])
            row = conn.execute(
                "SELECT recipients FROM outbox WHERE id = ?", (result["outbox_id"],)
            ).fetchone()
            self.assertEqual(row["recipients"], "web@example.com")
            with self.assertRaises(artifacts.ArtifactError):
                artifacts.deliver(conn, settings, art["id"], to=["nowhere"])
        finally:
            conn.close()


class SelfImprovementBacklogTests(unittest.TestCase):
    SAMPLE = """# Self-improvement loop

## Backlog

| ID | Area | Item | Size | Status | Notes |
|---|---|---|---|---|---|
| SI-001 | tooling | guard flag | S | done 2026-11-17 | PR |
| SI-002 | ui | panel | M | ready | web.py |
| SI-003 | performance | cap spend | S | blocked: needs runner numbers | follow-up |

## Completion email
"""

    def test_parse_rows_and_states(self) -> None:
        items = backlog.parse(self.SAMPLE)
        self.assertEqual([item["id"] for item in items], ["SI-001", "SI-002", "SI-003"])
        self.assertEqual([item["state"] for item in items], ["done", "ready", "blocked"])
        self.assertEqual(items[1]["size"], "M")
        self.assertEqual(items[1]["item"], "panel")
        self.assertEqual(backlog.next_ready(items)["id"], "SI-002")
        self.assertEqual(backlog.counts(items)["done"], 1)

    def test_unknown_state_is_not_ready(self) -> None:
        items = backlog.parse("## Backlog\n| ID | Item | Status |\n|---|---|---|\n| SI-9 | x | wibble |")
        self.assertEqual(items[0]["state"], "unknown")
        self.assertIsNone(backlog.next_ready(items))

    def test_gated_state_is_not_next_ready(self) -> None:
        sample = (
            "## Backlog\n| ID | Item | Status |\n|---|---|---|\n"
            "| SI-003 | review | gated 2026-12-01 |\n"
            "| SI-008 | panel | ready |"
        )
        items = backlog.parse(sample)
        self.assertEqual(items[0]["state"], "gated")
        self.assertEqual(backlog.next_ready(items)["id"], "SI-008")
        self.assertEqual(backlog.counts(items)["gated"], 1)

    def test_pending_is_parked_and_never_next_ready(self) -> None:
        sample = (
            "## Backlog\n| ID | Item | Status |\n|---|---|---|\n"
            "| SI-003 | parked | pending |\n"
            "| SI-008 | panel | ready |"
        )
        items = backlog.parse(sample)
        self.assertEqual(items[0]["state"], "pending")
        self.assertEqual(backlog.next_ready(items)["id"], "SI-008")
        parked_only = backlog.parse(
            "## Backlog\n| ID | Item | Status |\n|---|---|---|\n| SI-003 | parked | pending |"
        )
        self.assertIsNone(backlog.next_ready(parked_only))

    def test_gated_si_006_before_si_008_returns_si_008(self) -> None:
        sample = (
            "## Backlog\n| ID | Item | Status |\n|---|---|---|\n"
            "| SI-006 | digest | gated >3 items/week |\n"
            "| SI-008 | panel | ready |"
        )
        items = backlog.parse(sample)
        self.assertEqual(items[0]["state"], "gated")
        self.assertEqual(backlog.next_ready(items)["id"], "SI-008")
        real = Path(__file__).resolve().parents[2] / "org" / "SELF-IMPROVEMENT.md"
        states = {item["id"]: item["state"] for item in backlog.parse(real.read_text(encoding="utf-8"))}
        self.assertEqual(states["SI-006"], "gated")

    def test_path_for_uses_org_relative_file(self) -> None:
        self.assertEqual(backlog.path_for(Path("/tmp/org-root")), Path("/tmp/org-root/org/SELF-IMPROVEMENT.md"))

    def test_missing_file_reports_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            args = argparse.Namespace(home=tmp, file=None, status=None, format="table")
            with mock.patch("sys.stderr", io.StringIO()) as err:
                self.assertEqual(cli.cmd_backlog(args), 1)
            self.assertIn("no backlog file", err.getvalue())

    def test_json_output_filters_by_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "org" / "SELF-IMPROVEMENT.md"
            path.parent.mkdir(parents=True)
            path.write_text(self.SAMPLE, encoding="utf-8")
            args = argparse.Namespace(home=tmp, file=None, status="ready", format="json")
            buffer = io.StringIO()
            with mock.patch("sys.stdout", buffer):
                self.assertEqual(cli.cmd_backlog(args), 0)
            payload = json.loads(buffer.getvalue())
            self.assertEqual([item["id"] for item in payload["items"]], ["SI-002"])
            self.assertEqual(payload["next_ready"]["id"], "SI-002")

    def _backlog_args(self, tmp: str, **overrides) -> argparse.Namespace:
        values = {"home": tmp, "file": None, "status": None, "format": "table"}
        values.update(overrides)
        return argparse.Namespace(**values)

    def _write_sample(self, tmp: str) -> None:
        path = Path(tmp) / "org" / "SELF-IMPROVEMENT.md"
        path.parent.mkdir(parents=True)
        path.write_text(self.SAMPLE, encoding="utf-8")

    def _write_contract(self, tmp: str) -> None:
        path = Path(tmp) / "docs" / "behaviour-contract.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        headings = "".join(f"## {number}. Section {number}\n\n" for number in range(1, 17))
        path.write_text("# contract\n\n" + headings, encoding="utf-8")

    def test_table_lists_newest_first_with_counts_and_next_ready_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self._write_sample(tmp)
            buffer = io.StringIO()
            with mock.patch("sys.stdout", buffer):
                self.assertEqual(cli.cmd_backlog(self._backlog_args(tmp)), 0)
            out = buffer.getvalue()
        self.assertLess(out.index("SI-003"), out.index("SI-001"))
        self.assertIn("done=1", out)
        self.assertIn("ready=1", out)
        self.assertIn("blocked=1", out)
        self.assertIn("next ready: SI-002 panel", out)

    def test_status_filter_keeps_newest_first_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self._write_sample(tmp)
            buffer = io.StringIO()
            with mock.patch("sys.stdout", buffer):
                self.assertEqual(
                    cli.cmd_backlog(self._backlog_args(tmp, status="done,ready")), 0
                )
        out = buffer.getvalue()
        self.assertLess(out.index("SI-002"), out.index("SI-001"))
        self.assertIn("next ready: SI-002 panel", out)

    def test_json_items_are_newest_first_but_next_ready_stays_file_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self._write_sample(tmp)
            buffer = io.StringIO()
            with mock.patch("sys.stdout", buffer):
                self.assertEqual(
                    cli.cmd_backlog(self._backlog_args(tmp, format="json")), 0
                )
            payload = json.loads(buffer.getvalue())
        self.assertEqual([item["id"] for item in payload["items"]], ["SI-003", "SI-002", "SI-001"])
        self.assertEqual(payload["next_ready"]["id"], "SI-002")

    def test_real_backlog_next_ready_follows_file_order(self) -> None:
        real = Path(__file__).resolve().parents[2] / "org" / "SELF-IMPROVEMENT.md"
        items = backlog.parse(real.read_text(encoding="utf-8"))
        # Expected value is derived, not pinned: the row that is ready drifts
        # every tick, and a hard-coded id makes this test fail on backlog edits.
        ready = [item["id"] for item in items if item["state"] == "ready"]
        if ready:
            self.assertEqual(backlog.next_ready(items)["id"], ready[0])
        else:
            # An empty ready set is legitimate (every open item may be
            # in_progress or parked); next_ready must report "nothing to pick".
            self.assertIsNone(backlog.next_ready(items))
        def id_number(item: dict) -> int:
            return int(item["id"].rsplit("-", 1)[1])
        self.assertEqual(backlog.newest_first(items)[0]["id"], max(items, key=id_number)["id"])
        self.assertEqual(backlog.newest_first(items)[-1]["id"], min(items, key=id_number)["id"])

    def test_set_status_rewrites_one_row_in_place(self) -> None:
        updated = backlog.set_status(self.SAMPLE, "SI-002", "in_progress", note="started", today="2026-11-18")
        before = self.SAMPLE.splitlines()
        after = updated.splitlines()
        self.assertEqual(len(before), len(after))
        self.assertEqual(before[6], after[6])
        self.assertEqual(before[8], after[8])
        self.assertEqual(after[7], "| SI-002 | ui | panel | M | in_progress | started |")
        self.assertEqual(backlog.parse(updated)[1]["state"], "in_progress")

    def test_set_status_keeps_notes_without_note(self) -> None:
        updated = backlog.set_status(self.SAMPLE, "SI-002", "blocked", today="2026-11-18")
        self.assertIn("| SI-002 | ui | panel | M | blocked | web.py |", updated)
        self.assertEqual(backlog.parse(updated)[1]["notes"], "web.py")

    def test_set_status_done_records_date(self) -> None:
        updated = backlog.set_status(self.SAMPLE, "SI-002", "done", today="2026-11-18")
        self.assertIn("| SI-002 | ui | panel | M | done 2026-11-18 | web.py |", updated)
        self.assertEqual(backlog.parse(updated)[1]["state"], "done")

    def test_set_status_rejects_bad_inputs(self) -> None:
        with self.assertRaises(backlog.BacklogError):
            backlog.set_status(self.SAMPLE, "SI-999", "done", today="2026-11-18")
        with self.assertRaises(backlog.BacklogError):
            backlog.set_status(self.SAMPLE, "SI-002", "gated", today="2026-11-18")
        with self.assertRaises(backlog.BacklogError):
            backlog.set_status(self.SAMPLE, "SI-002", "done", note="a | b", today="2026-11-18")
        duplicate = self.SAMPLE.replace("| SI-003 |", "| SI-002 |")
        with self.assertRaises(backlog.BacklogError):
            backlog.set_status(duplicate, "SI-002", "done", today="2026-11-18")
        with self.assertRaises(backlog.BacklogError):
            backlog.set_status("# no table\n", "SI-002", "done", today="2026-11-18")
        short_row = self.SAMPLE.replace(
            "| SI-002 | ui | panel | M | ready | web.py |", "| SI-002 | ui | panel |"
        )
        with self.assertRaises(backlog.BacklogError):
            backlog.set_status(short_row, "SI-002", "in_progress", today="2026-11-18")

    def test_set_status_ready_restaffs_in_place(self) -> None:
        updated = backlog.set_status(
            self.SAMPLE, "SI-002", "ready",
            note="owner implementer; docs/behaviour-contract.md §6", today="2026-11-18",
        )
        before = self.SAMPLE.splitlines()
        after = updated.splitlines()
        self.assertEqual(len(before), len(after))
        self.assertEqual(before[:7], after[:7])
        self.assertEqual(before[8:], after[8:])
        self.assertEqual(
            after[7],
            "| SI-002 | ui | panel | M | ready | owner implementer; docs/behaviour-contract.md §6 |",
        )
        item = backlog.parse(updated)[1]
        self.assertEqual((item["state"], item["status"]), ("ready", "ready"))
        self.assertEqual(item["notes"], "owner implementer; docs/behaviour-contract.md §6")

    def test_set_status_preserves_crlf_and_spacing(self) -> None:
        source = self.SAMPLE.replace("\n", "\r\n").replace(
            "| SI-002 | ui | panel | M | ready | web.py |",
            "|  SI-002  | ui | panel | M | ready  | web.py |",
        )
        updated = backlog.set_status(source, "SI-002", "in_progress", today="2026-11-18")
        self.assertEqual(updated.count("\r\n"), source.count("\r\n"))
        self.assertIn("|  SI-002  | ui | panel | M | in_progress | web.py |", updated)
        self.assertIn("| SI-001 | tooling | guard flag | S | done 2026-11-17 | PR |", updated)

    def test_cli_set_status_writes_file_and_json_list(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "org" / "SELF-IMPROVEMENT.md"
            path.parent.mkdir(parents=True)
            path.write_text(self.SAMPLE, encoding="utf-8")
            args = argparse.Namespace(home=tmp, file=None, id="SI-002", state="blocked", note="waiting on runner", json=True)
            buffer = io.StringIO()
            with mock.patch("sys.stdout", buffer):
                self.assertEqual(cli.cmd_backlog_set_status(args), 0)
            payload = json.loads(buffer.getvalue())
            self.assertEqual(payload["item"]["state"], "blocked")
            self.assertEqual(payload["item"]["notes"], "waiting on runner")
            self.assertIn("| SI-002 | ui | panel | M | blocked | waiting on runner |", path.read_text(encoding="utf-8"))

            list_args = argparse.Namespace(home=tmp, file=None, status=None, format="json", json=True)
            buffer = io.StringIO()
            with mock.patch("sys.stdout", buffer):
                self.assertEqual(cli.cmd_backlog(list_args), 0)
            listed = json.loads(buffer.getvalue())
            self.assertEqual([item["id"] for item in listed["items"]], ["SI-003", "SI-002", "SI-001"])

    def test_cli_set_status_unknown_id_leaves_file_alone(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "org" / "SELF-IMPROVEMENT.md"
            path.parent.mkdir(parents=True)
            path.write_text(self.SAMPLE, encoding="utf-8")
            args = argparse.Namespace(home=tmp, file=None, id="SI-999", state="done", note=None, json=False)
            with mock.patch("sys.stderr", io.StringIO()) as err:
                self.assertEqual(cli.cmd_backlog_set_status(args), 1)
            self.assertIn("SI-999", err.getvalue())
            self.assertEqual(path.read_text(encoding="utf-8"), self.SAMPLE)

    def test_add_appends_one_row_and_preserves_the_rest(self) -> None:
        updated = backlog.add_item(
            self.SAMPLE, "SI-009", "tooling",
            "surface failed runs docs/behaviour-contract.md §6", "S",
        )
        before = self.SAMPLE.splitlines()
        after = updated.splitlines()
        self.assertEqual(len(after), len(before) + 1)
        self.assertEqual(after[:8], before[:8])
        self.assertEqual(
            after[9],
            "| SI-009 | tooling | surface failed runs docs/behaviour-contract.md §6 | S | ready |  |",
        )
        self.assertEqual(after[10:], before[9:])
        added = [item for item in backlog.parse(updated) if item["id"] == "SI-009"][0]
        self.assertEqual((added["state"], added["size"], added["notes"]), ("ready", "S", ""))
        self.assertEqual(backlog.next_ready(backlog.parse(updated))["id"], "SI-002")

    def test_add_refuses_duplicate_id(self) -> None:
        with self.assertRaises(backlog.BacklogError) as caught:
            backlog.add_item(self.SAMPLE, "SI-002", "ui", "duplicate", "S")
        self.assertIn("already exists", str(caught.exception))

    def test_add_gate_and_bad_values(self) -> None:
        gated = backlog.add_item(
            self.SAMPLE, "SI-010", "comms", "loopback", "S", gate="2026-12-01",
            note="docs/behaviour-contract.md §6",
        )
        row = [item for item in backlog.parse(gated) if item["id"] == "SI-010"][0]
        self.assertEqual((row["state"], row["status"]), ("gated", "gated 2026-12-01"))
        self.assertEqual(backlog.next_ready(backlog.parse(gated))["id"], "SI-002")
        with self.assertRaises(backlog.BacklogError):
            backlog.add_item(self.SAMPLE, "SI-011", "tooling", "x", "S", gate="soon")
        with self.assertRaises(backlog.BacklogError):
            backlog.add_item(self.SAMPLE, "SI-011", "tooling", "x", "S", note="a | b")
        with self.assertRaises(backlog.BacklogError):
            backlog.add_item(self.SAMPLE, "SI-011", "tooling", "", "S")
        with self.assertRaises(backlog.BacklogError):
            backlog.add_item(self.SAMPLE, "", "tooling", "x", "S")
        with self.assertRaises(backlog.BacklogError):
            backlog.add_item("# no table\n", "SI-011", "tooling", "x", "S")

    def test_add_keeps_crlf(self) -> None:
        source = self.SAMPLE.replace("\n", "\r\n")
        updated = backlog.add_item(
            source, "SI-009", "tooling", "runs", "S", note="docs/behaviour-contract.md §6"
        )
        self.assertEqual(updated.count("\r\n"), source.count("\r\n") + 1)

    def test_cli_add_then_list_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "org" / "SELF-IMPROVEMENT.md"
            path.parent.mkdir(parents=True)
            path.write_text(self.SAMPLE, encoding="utf-8")
            self._write_contract(tmp)
            add_args = argparse.Namespace(
                home=tmp, file=None, id="SI-009", area="tooling", item="surface failed runs",
                size="S", gate=None,
                note="review 2026-11-19; docs/behaviour-contract.md §6", json=True,
            )
            buffer = io.StringIO()
            with mock.patch("sys.stdout", buffer):
                self.assertEqual(cli.cmd_backlog_add(add_args), 0)
            payload = json.loads(buffer.getvalue())
            self.assertEqual((payload["item"]["id"], payload["item"]["state"]), ("SI-009", "ready"))
            self.assertEqual(
                payload["item"]["notes"], "review 2026-11-19; docs/behaviour-contract.md §6"
            )

            list_args = argparse.Namespace(home=tmp, file=None, status="ready", format="json", json=True)
            buffer = io.StringIO()
            with mock.patch("sys.stdout", buffer):
                self.assertEqual(cli.cmd_backlog(list_args), 0)
            listed = json.loads(buffer.getvalue())
            self.assertEqual([item["id"] for item in listed["items"]], ["SI-009", "SI-002"])

            with mock.patch("sys.stderr", io.StringIO()) as err:
                self.assertEqual(cli.cmd_backlog_add(add_args), 1)
            self.assertIn("already exists", err.getvalue())
            self.assertEqual(path.read_text(encoding="utf-8").count("SI-009"), 1)

    def test_parser_add_subcommand(self) -> None:
        parser = cli.build_parser()
        added = parser.parse_args(
            ["backlog", "add", "--id", "SI-011", "--area", "tooling", "--item", "x", "--size", "S"]
        )
        self.assertEqual(added.func, cli.cmd_backlog_add)
        self.assertIsNone(added.gate)
        gated = parser.parse_args(
            ["backlog", "--file", "x.md", "add", "--id", "SI-011", "--area", "tooling",
             "--item", "x", "--size", "S", "--gate", "2026-12-01"]
        )
        self.assertEqual((gated.file, gated.gate), ("x.md", "2026-12-01"))

    DOCTOR_SAMPLE = """# Self-improvement loop

## Backlog

| ID | Area | Item | Size | Status | Notes |
|---|---|---|---|---|---|
| SI-101 | tooling | merged while running | S | in_progress | PR #12 merged 2026-11-20; docs/behaviour-contract.md §8 |
| SI-102 | tooling | still running | S | in_progress | PR #13 open; docs/behaviour-contract.md §8 |
| SI-103 | tooling | no ref | S | in_progress | no ticket yet; docs/behaviour-contract.md §8 |
| SI-104 | tooling | superseded ready row | S | ready | PR #14 already landed; docs/behaviour-contract.md §8 |
| SI-105 | tooling | live ready row | S | ready | #15 under review; docs/behaviour-contract.md §8 |
| SI-106 | tooling | done row | S | done 2026-11-20 | PR #16 merged |

## Other
"""

    def test_pr_refs(self) -> None:
        self.assertEqual(backlog.pr_refs("PR #73 merged 2026-11-19"), [73])
        self.assertEqual(backlog.pr_refs("agents#269 and #12, then #12 again"), [269, 12])
        self.assertEqual(backlog.pr_refs("no ticket yet"), [])
        self.assertEqual(backlog.pr_refs(""), [])
        self.assertEqual(backlog.merged_claim_refs("PR #73 merged 2026-11-19"), [73])
        self.assertEqual(backlog.merged_claim_refs("PR #14 already landed"), [14])
        self.assertEqual(backlog.merged_claim_refs("superseded by #22"), [22])
        self.assertEqual(backlog.merged_claim_refs("wave gating (pm sprint-2, PR #228)"), [])
        self.assertEqual(backlog.merged_claim_refs("PR #212 failed on one test"), [])

    def test_doctor_flags_merged_and_ignores_open(self) -> None:
        states = {12: "MERGED", 13: "OPEN", 14: "MERGED", 15: "OPEN", 16: "MERGED"}
        report = backlog.doctor(backlog.parse(self.DOCTOR_SAMPLE), states.get)
        self.assertEqual(
            [(row["id"], row["kind"], row["pr"]) for row in report["findings"]],
            [("SI-101", "in_progress_merged", 12), ("SI-104", "ready_superseded", 14)],
        )
        self.assertEqual(report["unchecked"], [])
        self.assertIn("mark it done", report["findings"][0]["message"])

    def test_doctor_unreadable_state_is_unchecked_not_a_crash(self) -> None:
        asked: list[int] = []

        def offline(number: int):
            asked.append(number)
            return None

        report = backlog.doctor(backlog.parse(self.DOCTOR_SAMPLE), offline)
        self.assertEqual(report["findings"], [])
        self.assertIn({"id": "SI-101", "state": "in_progress", "pr": 12}, report["unchecked"])
        self.assertIn(12, asked)

    def test_doctor_skips_rows_without_pr_refs(self) -> None:
        asked: list[int] = []
        backlog.doctor(backlog.parse(self.DOCTOR_SAMPLE), lambda number: asked.append(number) or "OPEN")
        self.assertNotIn(0, asked)
        asked.clear()
        backlog.doctor(backlog.parse("## Backlog\n| ID | Item | Status | Notes |\n|---|---|---|---|\n| SI-1 | x | ready | none |"), lambda n: asked.append(n))
        self.assertEqual(asked, [])

    def _doctor_args(self, home, path=None, json_flag=False):
        return argparse.Namespace(home=home, file=str(path) if path else None, json=json_flag, format="json" if json_flag else "table")

    def test_cli_doctor_json_clean_and_drift_exit_codes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "org" / "SELF-IMPROVEMENT.md"
            path.parent.mkdir(parents=True)
            path.write_text(self.DOCTOR_SAMPLE, encoding="utf-8")
            self._write_contract(tmp)
            states = {12: "MERGED", 13: "OPEN", 14: "MERGED", 15: "OPEN", 16: "MERGED"}
            with mock.patch.object(cli, "_gh_pr_state", side_effect=lambda n, cwd: states.get(n)):
                buffer = io.StringIO()
                with mock.patch("sys.stdout", buffer):
                    self.assertEqual(cli.cmd_backlog_doctor(self._doctor_args(tmp, json_flag=True)), 1)
                payload = json.loads(buffer.getvalue())
            self.assertEqual(payload["path"], str(path))
            self.assertFalse(payload["ok"])
            self.assertEqual([row["id"] for row in payload["findings"]], ["SI-101", "SI-104"])
            self.assertEqual(path.read_text(encoding="utf-8"), self.DOCTOR_SAMPLE)

            clean = self.DOCTOR_SAMPLE.replace("PR #12 merged 2026-11-20", "PR #13 open").replace(
                "PR #14 already landed", "#15 under review"
            )
            path.write_text(clean, encoding="utf-8")
            with mock.patch.object(cli, "_gh_pr_state", side_effect=lambda n, cwd: "OPEN"):
                buffer = io.StringIO()
                with mock.patch("sys.stdout", buffer):
                    self.assertEqual(cli.cmd_backlog_doctor(self._doctor_args(tmp, json_flag=True)), 0)
                payload = json.loads(buffer.getvalue())
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["findings"], [])
            self.assertEqual(path.read_text(encoding="utf-8"), clean)

    def test_cli_doctor_gh_failure_is_unchecked_and_exit_zero(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "org" / "SELF-IMPROVEMENT.md"
            path.parent.mkdir(parents=True)
            path.write_text(self.DOCTOR_SAMPLE, encoding="utf-8")
            self._write_contract(tmp)
            with mock.patch.object(cli, "_gh_pr_state", return_value=None):
                buffer = io.StringIO()
                with mock.patch("sys.stdout", buffer):
                    self.assertEqual(cli.cmd_backlog_doctor(self._doctor_args(tmp, json_flag=True)), 0)
                payload = json.loads(buffer.getvalue())
            self.assertEqual(payload["findings"], [])
            self.assertEqual([row["pr"] for row in payload["unchecked"]], [12, 13, 14])

    def test_cli_doctor_honours_file_and_missing_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            custom = Path(tmp) / "custom.md"
            custom.write_text(self.DOCTOR_SAMPLE, encoding="utf-8")
            self._write_contract(tmp)
            states = {12: "MERGED"}
            with mock.patch.object(cli, "_gh_pr_state", side_effect=lambda n, cwd: states.get(n)):
                buffer = io.StringIO()
                with mock.patch("sys.stdout", buffer):
                    self.assertEqual(cli.cmd_backlog_doctor(self._doctor_args(tmp, path=custom, json_flag=True)), 1)
                payload = json.loads(buffer.getvalue())
            self.assertEqual(payload["path"], str(custom))
            self.assertEqual([row["id"] for row in payload["findings"]], ["SI-101"])

            with mock.patch("sys.stderr", io.StringIO()) as err:
                self.assertEqual(cli.cmd_backlog_doctor(self._doctor_args(tmp, path=Path(tmp) / "missing.md")), 1)
            self.assertIn("no backlog file", err.getvalue())

    def test_parser_doctor_subcommand(self) -> None:
        parser = cli.build_parser()
        parsed = parser.parse_args(["backlog", "--file", "x.md", "doctor", "--json"])
        self.assertEqual(parsed.func, cli.cmd_backlog_doctor)
        self.assertEqual((parsed.file, parsed.json), ("x.md", True))

    def test_parser_backlog_subcommands(self) -> None:
        parser = cli.build_parser()
        listed = parser.parse_args(["backlog", "list", "--json"])
        self.assertTrue(listed.json)
        set_status = parser.parse_args(
            ["backlog", "set-status", "--id", "SI-007", "--state", "in_progress", "--note", "picked up"]
        )
        self.assertEqual(set_status.func, cli.cmd_backlog_set_status)
        self.assertEqual((set_status.id, set_status.state, set_status.note), ("SI-007", "in_progress", "picked up"))
        bare = parser.parse_args(["backlog", "--json"])
        self.assertEqual((bare.func, bare.json), (cli.cmd_backlog, True))
        styled = parser.parse_args(
            ["backlog", "set-status", "--id", "SI-007", "--state", "ready", "--note", "owner ops"]
        )
        self.assertEqual((styled.state, styled.note), ("ready", "owner ops"))
        with mock.patch("sys.stderr", io.StringIO()):
            with self.assertRaises(SystemExit):
                parser.parse_args(["backlog", "set-status", "--id", "SI-007", "--state", "gated"])

    def test_parser_backlog_options_before_subcommand_are_kept(self) -> None:
        parser = cli.build_parser()
        before = parser.parse_args(["backlog", "--file", "custom.md", "list"])
        self.assertEqual(before.file, "custom.md")
        # format is resolved to table at render time (None keeps concise default active)
        self.assertEqual((before.status, before.format, before.json), (None, None, False))
        filtered = parser.parse_args(["backlog", "--status", "done", "list"])
        self.assertEqual(filtered.status, "done")
        json_first = parser.parse_args(["backlog", "--json", "list"])
        self.assertTrue(json_first.json)
        set_file = parser.parse_args(
            ["backlog", "--file", "custom.md", "set-status", "--id", "SI-007", "--state", "done"]
        )
        self.assertEqual(set_file.file, "custom.md")
        self.assertFalse(set_file.json)
        after = parser.parse_args(["backlog", "list", "--file", "after.md"])
        self.assertEqual(after.file, "after.md")

    def test_cli_file_before_subcommand_reads_and_writes_that_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            default_path = Path(tmp) / "org" / "SELF-IMPROVEMENT.md"
            default_path.parent.mkdir(parents=True)
            default_path.write_text(self.SAMPLE, encoding="utf-8")
            custom_path = Path(tmp) / "copy.md"
            custom_path.write_text(self.SAMPLE, encoding="utf-8")
            parser = cli.build_parser()

            args = parser.parse_args(
                ["backlog", "--file", str(custom_path), "set-status", "--id", "SI-002", "--state", "in_progress"]
            )
            args.home = tmp
            self.assertEqual(args.func(args), 0)
            self.assertEqual(default_path.read_text(encoding="utf-8"), self.SAMPLE)
            self.assertIn(
                "| SI-002 | ui | panel | M | in_progress | web.py |",
                custom_path.read_text(encoding="utf-8"),
            )

            listed = parser.parse_args(["backlog", "--file", str(custom_path), "list", "--json"])
            listed.home = tmp
            buffer = io.StringIO()
            with mock.patch("sys.stdout", buffer):
                self.assertEqual(listed.func(listed), 0)
            payload = json.loads(buffer.getvalue())
            self.assertEqual(payload["path"], str(custom_path))


class UpdateTests(unittest.TestCase):
    """``agentsctl update``: ff-only, memory-churn tolerance, no push, no new commits."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        patcher = mock.patch.object(
            canary_slot, "utcnow",
            return_value=datetime(2026, 12, 31, 19, 20, tzinfo=timezone.utc),
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.root = Path(self._tmp.name)
        self.origin = self.root / "origin.git"
        self._run(["git", "init", "--bare", "-b", "main", str(self.origin)])
        self._run(["git", "init", "-b", "main", str(self.root / "seed")])
        seed = self.root / "seed"
        self._configure(seed)
        (seed / "agentsctl").write_text("#!/bin/sh\n", encoding="utf-8")
        (seed / "README.md").write_text("seed\n", encoding="utf-8")
        (seed / "system").mkdir()
        (seed / "system" / "pyproject.toml").write_text("[project]\nname = 'x'\n", encoding="utf-8")
        (seed / "agents" / "ops" / "memory").mkdir(parents=True)
        (seed / "agents" / "ops" / "memory" / "facts.md").write_text("# facts\n", encoding="utf-8")
        self._run(["git", "-C", str(seed), "add", "-A"])
        self._run(["git", "-C", str(seed), "commit", "-m", "seed"])
        self._run(["git", "-C", str(seed), "remote", "add", "origin", str(self.origin)])
        self._run(["git", "-C", str(seed), "push", "-u", "origin", "main"])
        self.home = self.root / "home"
        self._run(["git", "clone", str(self.origin), str(self.home)])
        self._configure(self.home)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self._other_count = 0

    def _run(self, argv, check: bool = True) -> subprocess.CompletedProcess:
        completed = subprocess.run(argv, capture_output=True, text=True)
        if check:
            self.assertEqual(0, completed.returncode, completed.stderr)
        return completed

    def _configure(self, path: Path) -> None:
        for key, value in (("user.name", "t"), ("user.email", "t@example.com")):
            self._run(["git", "-C", str(path), "config", key, value])

    def _sha(self, cwd: Path, rev: str = "HEAD") -> str:
        if cwd == self.origin:  # implicit bare-repo discovery is disabled by config
            return self._run(["git", f"--git-dir={self.origin}", "rev-parse", rev]).stdout.strip()
        return self._run(["git", "-C", str(cwd), "rev-parse", rev]).stdout.strip()

    def _advance_origin(self, name: str = "README.md", text: str = "changed\n") -> str:
        self._other_count += 1
        other = self.root / f"other{self._other_count}"
        self._run(["git", "clone", str(self.origin), str(other)])
        self._configure(other)
        target = other / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        self._run(["git", "-C", str(other), "add", "-A"])
        self._run(["git", "-C", str(other), "commit", "-m", f"origin {self._other_count}"])
        self._run(["git", "-C", str(other), "push", "origin", "main"])
        return self._sha(other)

    def _update(self, **kwargs):
        kwargs.setdefault("restart", False)
        with mock.patch.object(update_mod, "_run_checks", return_value=None):
            return update_mod.update(self.settings, **kwargs)

    def test_stale_rebase_head_does_not_block(self) -> None:
        # a finished/aborted rebase leaves .git/REBASE_HEAD behind with no
        # rebase-merge/rebase-apply dir and a clean status: stale, not active
        marker = self.home / ".git" / "REBASE_HEAD"
        marker.write_text("deadbeef\n", encoding="utf-8")
        head = self._sha(self.home)
        lines: list[str] = []
        report = self._update(emit=lines.append)
        self.assertEqual(head, report["from"])
        self.assertEqual(head, self._sha(self.home))
        warnings = [line for line in lines if "stale REBASE_HEAD" in line]
        self.assertEqual(1, len(warnings))
        self.assertIn("leaving it in place", warnings[0])
        # the marker stays put: removing it is the operator's call
        self.assertTrue(marker.exists())
        self.assertEqual("deadbeef\n", marker.read_text(encoding="utf-8"))

    def test_stale_rebase_head_warns_on_the_ff_path_too(self) -> None:
        (self.home / ".git" / "REBASE_HEAD").write_text("deadbeef\n", encoding="utf-8")
        target = self._advance_origin()
        lines: list[str] = []
        report = self._update(emit=lines.append)
        self.assertEqual(target, self._sha(self.home))
        self.assertEqual(target, report["to"])
        self.assertEqual(1, sum("stale REBASE_HEAD" in line for line in lines))

    def test_rebase_in_progress_is_refused(self) -> None:
        (self.home / ".git" / "rebase-merge").mkdir()
        with self.assertRaises(update_mod.UpdateError) as caught:
            self._update()
        self.assertIn("rebase in progress", str(caught.exception))

    def test_merge_conflict_in_progress_is_refused(self) -> None:
        self._advance_origin(text="origin side\n")
        (self.home / "README.md").write_text("local side\n", encoding="utf-8")
        self._run(["git", "-C", str(self.home), "add", "-A"])
        self._run(["git", "-C", str(self.home), "commit", "-m", "local"])
        self._run(["git", "-C", str(self.home), "fetch", "origin", "main"])
        merged = self._run(["git", "-C", str(self.home), "merge", "origin/main"], check=False)
        self.assertNotEqual(0, merged.returncode)
        with self.assertRaises(update_mod.UpdateError) as caught:
            self._update()
        self.assertIn("merge in progress", str(caught.exception))

    def test_four_commits_behind_with_memory_churn_fast_forwards(self) -> None:
        # the live case: main 4 commits behind origin with only agent-memory churn
        old = self._sha(self.home)
        for index in range(4):
            target = self._advance_origin(text=f"changed {index}\n")
        (self.home / "agents" / "ops" / "memory" / "facts.md").write_text(
            "# facts\nchurn\n", encoding="utf-8"
        )
        report = self._update()
        self.assertEqual(target, self._sha(self.home))
        self.assertEqual(old, report["from"])
        self.assertEqual(target, report["to"])
        self.assertEqual(4, report["changed"])

    def test_up_to_date_is_a_noop(self) -> None:
        head = self._sha(self.home)
        report = self._update()
        self.assertEqual(0, report["changed"])
        self.assertEqual(head, report["from"])
        self.assertEqual(head, report["to"])
        self.assertFalse(report["deps"])
        self.assertEqual("skipped", report["restart"])
        self.assertEqual("skipped:up_to_date", report["web"])
        self.assertEqual(head, self._sha(self.home))

    def test_up_to_date_with_stale_running_build_queues_both_restarts(self) -> None:
        # checkout at origin/main but the daemon/panel still on an older build:
        # "up to date" must not mean "do nothing"
        head = self._sha(self.home)
        builds = {
            "head": head[:7],
            "supervisor": "deadbee",
            "web": "deadbee",
            "web_running": True,
            "stale": ["supervisor", "web"],
        }
        with mock.patch.object(update_mod.restart_mod, "running_builds", return_value=builds):
            report = self._update(restart=True)
        self.assertEqual(0, report["changed"])
        self.assertEqual("queued:stale-build", report["restart"])
        self.assertEqual("queued:stale-build", report["web"])
        self.assertTrue((self.settings.runtime_dir / "restart.request").is_file())
        self.assertTrue((self.settings.runtime_dir / "web-restart.request").is_file())

    def test_up_to_date_with_restart_requested_still_noops(self) -> None:
        head = self._sha(self.home)
        report = self._update(restart=True)
        self.assertEqual(0, report["changed"])
        self.assertEqual("skipped", report["restart"])
        self.assertEqual("skipped:up_to_date", report["web"])
        self.assertFalse((self.settings.runtime_dir / "restart.request").exists())
        self.assertFalse((self.settings.runtime_dir / "web-restart.request").exists())
        self.assertEqual(head, self._sha(self.home))

    def test_web_queued_even_when_panel_looks_stopped(self) -> None:
        # a panel started by an older build writes no web.json; skipping the
        # request here is what let stale UI survive an update
        self._advance_origin()
        with mock.patch.object(
            update_mod.restart_mod, "web_info", return_value={"running": False, "state": "stopped"}
        ):
            report = self._update(restart=True)
        self.assertEqual("queued:process backend", report["web"])
        self.assertTrue((self.settings.runtime_dir / "web-restart.request").is_file())

    def test_web_queued_when_panel_liveness_is_unclear(self) -> None:
        self._advance_origin()
        with mock.patch.object(
            update_mod.restart_mod, "web_info", return_value={"running": False, "state": "unknown"}
        ):
            report = self._update(restart=True)
        self.assertEqual("queued:process backend", report["web"])
        self.assertTrue((self.settings.runtime_dir / "web-restart.request").is_file())

    def test_web_restart_queued_on_process_backend(self) -> None:
        self._advance_origin()
        info = {"running": True, "state": "running", "pid": 4321}
        supervisor = {"systemd": False, "unit": None}
        with mock.patch.object(
            update_mod.restart_mod, "web_info", return_value=info
        ), mock.patch.object(update_mod.restart_mod, "describe", return_value=supervisor):
            report = self._update(restart=True)
        self.assertTrue(report["web"].startswith("queued:"))
        self.assertTrue((self.settings.runtime_dir / "web-restart.request").is_file())

    def test_web_queued_not_claimed_on_systemd_supervisor(self) -> None:
        # under systemd update cannot restart the panel in the supervisor's
        # scope; claiming "restarted" is what let a stale panel survive
        self._advance_origin()
        info = {"running": True, "state": "running", "pid": 4321}
        supervisor = {"systemd": True, "unit": update_mod.restart_mod.UNIT}
        with mock.patch.object(
            update_mod.restart_mod, "web_info", return_value=info
        ), mock.patch.object(
            update_mod.restart_mod, "describe", return_value=supervisor
        ):
            report = self._update(restart=True)
        self.assertEqual("queued:systemd", report["web"])
        self.assertTrue((self.settings.runtime_dir / "web-restart.request").is_file())

    def test_diverged_history_is_refused(self) -> None:
        (self.home / "local.txt").write_text("local\n", encoding="utf-8")
        self._run(["git", "-C", str(self.home), "add", "-A"])
        self._run(["git", "-C", str(self.home), "commit", "-m", "local"])
        local = self._sha(self.home)
        remote_new = self._advance_origin()
        with self.assertRaises(update_mod.UpdateError) as caught:
            self._update()
        self.assertIn("diverged", str(caught.exception))
        self.assertEqual(local, self._sha(self.home))
        self.assertEqual(remote_new, self._sha(self.origin, "main"))

    def test_dirty_non_memory_refuses_and_changes_nothing(self) -> None:
        old = self._sha(self.home)
        self._advance_origin()
        (self.home / "README.md").write_text("dirty edit\n", encoding="utf-8")
        with self.assertRaises(update_mod.UpdateError) as caught:
            self._update()
        self.assertIn("README.md", " ".join(caught.exception.paths))
        self.assertEqual(old, self._sha(self.home))
        self.assertEqual("dirty edit\n", (self.home / "README.md").read_text(encoding="utf-8"))

    def test_memory_churn_is_tolerated(self) -> None:
        target = self._advance_origin()
        (self.home / "agents" / "ops" / "memory" / "facts.md").write_text(
            "# facts\nmore\n", encoding="utf-8"
        )
        report = self._update()
        self.assertEqual(target, self._sha(self.home))
        self.assertEqual(report["to"], target)

    def test_incoming_memory_change_keeps_live_local_copy(self) -> None:
        # the supervisor keeps rewriting memory; an incoming snapshot of that
        # same path must not block the fast-forward or clobber live state
        facts = self.home / "agents" / "ops" / "memory" / "facts.md"
        facts.write_text("# facts\nlive\n", encoding="utf-8")
        target = self._advance_origin("agents/ops/memory/facts.md", "# facts\nsnapshot\n")
        report = self._update()
        self.assertEqual(target, report["to"])
        self.assertEqual(target, self._sha(self.home))
        self.assertEqual("# facts\nlive\n", facts.read_text(encoding="utf-8"))

    def test_incoming_memory_addition_keeps_untracked_local_copy(self) -> None:
        journal = self.home / "agents" / "ops" / "memory" / "journal" / "2026-11-21.md"
        journal.parent.mkdir(parents=True)
        journal.write_text("live note\n", encoding="utf-8")
        target = self._advance_origin("agents/ops/memory/journal/2026-11-21.md", "snapshot note\n")
        report = self._update()
        self.assertEqual(target, report["to"])
        self.assertEqual("live note\n", journal.read_text(encoding="utf-8"))

    def test_strict_refuses_memory_churn(self) -> None:
        old = self._sha(self.home)
        self._advance_origin()
        (self.home / "agents" / "ops" / "memory" / "facts.md").write_text(
            "# facts\nmore\n", encoding="utf-8"
        )
        with self.assertRaises(update_mod.UpdateError):
            self._update(strict=True)
        self.assertEqual(old, self._sha(self.home))

    def test_fast_forward_creates_no_commits_and_pushes_nothing(self) -> None:
        old = self._sha(self.home)
        target = self._advance_origin()
        remote_before = self._sha(self.origin, "main")
        report = self._update()
        self.assertEqual(target, self._sha(self.home))
        self.assertEqual(remote_before, self._sha(self.origin, "main"))
        count = int(
            self._run(["git", "-C", str(self.home), "rev-list", "--count", f"{old}..HEAD"]).stdout.strip()
        )
        self.assertEqual(1, count)
        self.assertEqual(old, report["from"])
        self.assertEqual(target, report["to"])
        self.assertEqual(1, report["changed"])

    def test_deps_refresh_skipped_when_manifest_unchanged(self) -> None:
        self._advance_origin()
        with mock.patch.object(update_mod, "_refresh_deps") as refresh:
            report = self._update()
        refresh.assert_not_called()
        self.assertFalse(report["deps"])

    def test_dependency_change_requires_agents_venv(self) -> None:
        self._advance_origin("system/pyproject.toml", "[project]\nname = 'x'\ndependencies = ['requests']\n")
        with mock.patch.dict(os.environ, {"AGENTS_VENV": ""}):
            with self.assertRaises(update_mod.UpdateError) as caught:
                self._update()
        self.assertIn("AGENTS_VENV", str(caught.exception))

    def test_deps_refresh_runs_when_pyproject_declares_dependencies(self) -> None:
        self._advance_origin("system/pyproject.toml", "[project]\nname = 'x'\ndependencies = ['requests']\n")
        with mock.patch.dict(os.environ, {"AGENTS_VENV": "/nonexistent"}), mock.patch.object(
            update_mod, "_refresh_deps", return_value=True
        ) as refresh:
            report = self._update()
        refresh.assert_called_once()
        self.assertTrue(report["deps"])

    def test_deps_refresh_skipped_when_dependencies_are_empty(self) -> None:
        self._advance_origin("system/pyproject.toml", "[project]\nname = 'x'\ndependencies = []\n")
        with mock.patch.object(update_mod, "_refresh_deps") as refresh:
            report = self._update()
        refresh.assert_not_called()
        self.assertFalse(report["deps"])

    def test_json_report_has_the_contract_keys(self) -> None:
        out = io.StringIO()
        report = self._update()
        with mock.patch("sys.stdout", out):
            update_mod.print_report(report, json_output=True)
        payload = json.loads(out.getvalue())
        self.assertEqual(
            {"from", "to", "changed", "deps", "restart", "web", "release", "warnings"}, set(payload)
        )
        # Stage 0/1 hosts have no release unit, so the step reports skipped but
        # still names the HEAD it inspected.
        self.assertEqual("skipped:stage2", payload["release"]["state"])
        self.assertEqual(self._sha(self.home), payload["release"]["head"])


class DoctorCopilotCheckTests(unittest.TestCase):
    """The copilot probe warns when the run sandbox hides the launcher."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _settings(self, **env) -> Settings:
        launcher = self.home / "bin" / "copilot"
        launcher.parent.mkdir(parents=True, exist_ok=True)
        launcher.symlink_to(self.home / "lib" / "node_modules" / "copilot" / "npm-loader.js")
        return Settings(home=self.home, file_env={"AGENTS_COPILOT_BIN": str(launcher)}, env=env)

    def _missing(self, *args, **kwargs):
        raise FileNotFoundError(2, "No such file or directory", "copilot")

    def test_missing_launcher_in_run_sandbox_warns(self) -> None:
        settings = self._settings()
        with mock.patch("subprocess.run", side_effect=self._missing):
            ok, detail, critical, warning = cli._copilot_check(settings, {"AGENTS_AGENT": "ops"})
        self.assertFalse(ok)
        self.assertFalse(critical)
        self.assertTrue(warning)
        self.assertIn("run sandbox", detail)
        self.assertIn("dangling", detail)

    def test_missing_launcher_when_required_stays_critical(self) -> None:
        settings = self._settings(AGENTSCTL_REQUIRE_COPILOT="1")
        with mock.patch("subprocess.run", side_effect=self._missing):
            ok, detail, critical, warning = cli._copilot_check(settings, {"AGENTS_AGENT": "ops"})
        self.assertFalse(ok)
        self.assertTrue(critical)
        self.assertFalse(warning)

    def test_missing_launcher_on_host_warns(self) -> None:
        settings = self._settings()
        with mock.patch("subprocess.run", side_effect=self._missing):
            ok, detail, critical, warning = cli._copilot_check(settings, {})
        self.assertFalse(ok)
        self.assertFalse(critical)
        self.assertTrue(warning)
        self.assertIn("host PATH", detail)
        self.assertIn("AGENTS_COPILOT_BIN", detail)

    def test_missing_launcher_on_host_when_required_stays_critical(self) -> None:
        settings = self._settings(AGENTSCTL_REQUIRE_COPILOT="1")
        with mock.patch("subprocess.run", side_effect=self._missing):
            ok, _, critical, warning = cli._copilot_check(settings, {})
        self.assertFalse(ok)
        self.assertTrue(critical)
        self.assertFalse(warning)

    def test_resolved_launcher_is_critical_and_ok(self) -> None:
        settings = self._settings()
        completed = subprocess.CompletedProcess(["copilot", "--version"], 0, "1.2.3\n", "")
        with mock.patch("subprocess.run", return_value=completed):
            ok, detail, critical, warning = cli._copilot_check(settings, {"AGENTS_AGENT": "ops"})
        self.assertTrue(ok)
        self.assertEqual("1.2.3", detail)
        self.assertTrue(critical)
        self.assertFalse(warning)

    def test_doctor_json_records_the_warning(self) -> None:
        settings = self._settings()
        with mock.patch.object(cli.Settings, "load", return_value=settings), mock.patch(
            "subprocess.run", side_effect=self._missing
        ), mock.patch.dict(os.environ, {"AGENTS_AGENT": "ops"}), mock.patch("sys.stdout", io.StringIO()) as out:
            code = cli.cmd_doctor(argparse.Namespace(home=str(self.home), json=True))
        payload = json.loads(out.getvalue().strip().splitlines()[-1])
        self.assertEqual(1, code)
        self.assertNotIn("copilot", payload["critical_failures"])
        self.assertTrue(any("copilot" in warning for warning in payload["warnings"]))

    def test_doctor_reports_root_strays_as_a_warning(self) -> None:
        settings = self._settings()
        strays = ["artifacts/", "stray.py"]
        with mock.patch.object(cli.Settings, "load", return_value=settings), mock.patch(
            "subprocess.run", side_effect=self._missing
        ), mock.patch.object(
            cli.checkout_guard, "root_strays", return_value=strays
        ), mock.patch.dict(os.environ, {"AGENTS_AGENT": "ops"}), mock.patch(
            "sys.stdout", io.StringIO()
        ) as out:
            cli.cmd_doctor(argparse.Namespace(home=str(self.home), json=True))
        payload = json.loads(out.getvalue().strip().splitlines()[-1])
        row = next(c for c in payload["checks"] if c["name"] == "root strays")
        self.assertFalse(row["ok"])
        self.assertFalse(row["critical"])
        self.assertIn("artifacts/", row["detail"])
        self.assertIn("agents/<agent>/artifacts/", row["detail"])


class UpdateCheckWarningTests(unittest.TestCase):
    def test_doctor_warning_is_reported_not_fatal(self) -> None:
        settings = Settings(home=Path("/tmp/org"), file_env={}, env={})
        doctor = {
            "ok": True,
            "checks": [],
            "warnings": ["copilot: launcher not visible in run sandbox (dangling /usr/local/bin/copilot)"],
            "critical_failures": [],
        }

        def fake_run(argv, **_kwargs):
            is_doctor = "doctor" in argv
            return subprocess.CompletedProcess(
                argv, 0, json.dumps(doctor) if is_doctor else "", ""
            )

        lines: list[str] = []
        with mock.patch("subprocess.run", side_effect=fake_run):
            warnings = update_mod._run_checks(settings, lines.append)
        self.assertEqual([doctor["warnings"][0]], warnings)
        self.assertTrue(any(line.startswith("warn: copilot:") for line in lines))
        self.assertIn("check: doctor ok", lines)


class DeployUnitTests(unittest.TestCase):
    """The web panel renders /api/queue capacity from its own environment."""

    def test_agentsctl_units_agree_on_max_parallel(self) -> None:
        repo = Path(__file__).resolve().parents[2]
        paths = sorted((repo / "system" / "deploy").glob("*.service"))
        paths.append(repo / "scripts" / "deploy" / "agentsctl.user.service.template")
        seen: dict[str, str] = {}
        for path in paths:
            values = [
                line.split("=", 2)[2].strip()
                for line in path.read_text(encoding="utf-8").splitlines()
                if line.startswith("Environment=AGENTS_MAX_PARALLEL=")
            ]
            if values:
                seen[str(path.relative_to(repo))] = values[0]
        self.assertIn("system/deploy/agentsctl.user.service", seen)
        self.assertIn("system/deploy/agentsctl-web.user.service", seen)
        self.assertIn("scripts/deploy/agentsctl.user.service.template", seen)
        self.assertEqual(set(seen.values()), {"4"}, f"units disagree: {seen}")


class SettingsLoadIsolationTests(unittest.TestCase):
    """A fixture home must not inherit AGENTS_ORG_CONFIG from the shell.

    A test that builds its org config in a temp home while the ambient
    environment still names the live registry writes its stub over the running
    org; the supervisor then reloads a one-agent roster and drops all work.
    """

    def test_explicit_env_ignores_ambient_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            live = home / "live.json"
            with mock.patch.dict(os.environ, {"AGENTS_ORG_CONFIG": str(live)}):
                ambient = Settings.load(home)
                isolated = Settings.load(home, env={})
        self.assertEqual(ambient.org_config_path, live)
        self.assertEqual(
            isolated.org_config_path, home / "system" / "config" / "org.json"
        )


class AtomicOrgWriteTests(unittest.TestCase):
    """org.json writes must never publish another writer's partial document."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "org.json"

    def test_write_is_complete_and_leaves_no_temp_file(self) -> None:
        write_json_atomic(self.path, {"agents": {"a": {}}})
        write_json_atomic(self.path, {"agents": {"a": {}, "b": {}}})
        self.assertEqual(
            set(json.loads(self.path.read_text(encoding="utf-8"))["agents"]),
            {"a", "b"},
        )
        self.assertEqual([item.name for item in self.path.parent.iterdir()], ["org.json"])

    def test_concurrent_writers_get_distinct_temp_files(self) -> None:
        payloads = [{"writer": index, "body": "x" * 200_000} for index in range(2)]
        captured: list[Path] = []
        lock = threading.Lock()

        def capture(src, dst) -> None:
            with lock:
                captured.append(Path(src))
            self.assertEqual(Path(dst), self.path)

        def worker(data: dict) -> None:
            write_json_atomic(self.path, data)

        with mock.patch("agentsctl.config.os.replace", side_effect=capture):
            threads = [threading.Thread(target=worker, args=(data,)) for data in payloads]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

        self.assertEqual(len(captured), 2)
        self.assertEqual(len({item.name for item in captured}), 2)
        for item in captured:
            self.assertIn(json.loads(item.read_text(encoding="utf-8"))["writer"], {0, 1})
            item.unlink(missing_ok=True)

    def test_reader_never_sees_partial_document(self) -> None:
        """A json.load during a write loop must always see a whole document."""
        write_json_atomic(self.path, {"counter": 0, "body": "x" * 200_000})
        stop = threading.Event()
        broken: list[str] = []

        def writer() -> None:
            for counter in range(1, 60):
                update_json_atomic(
                    self.path,
                    lambda data: data.update(counter=counter, body="y" * 200_000),
                )
            stop.set()

        def reader() -> None:
            while not stop.is_set():
                try:
                    text = self.path.read_text(encoding="utf-8")
                except FileNotFoundError:
                    continue
                try:
                    json.loads(text)
                except json.JSONDecodeError as exc:
                    broken.append(str(exc))

        threads = [threading.Thread(target=writer), threading.Thread(target=reader)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
            self.assertFalse(thread.is_alive(), "reader or writer hung")
        self.assertEqual(broken, [])
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8"))["counter"], 59)

    def test_concurrent_merges_do_not_lose_updates(self) -> None:
        """Re-read-merge under a lock must preserve every writer's change."""
        write_json_atomic(self.path, {"keys": []})

        def add(name: str) -> None:
            for _ in range(20):
                update_json_atomic(self.path, lambda data: data["keys"].append(name))

        threads = [threading.Thread(target=add, args=(name,)) for name in ("a", "b", "c")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
            self.assertFalse(thread.is_alive(), "writer hung")
        keys = json.loads(self.path.read_text(encoding="utf-8"))["keys"]
        self.assertEqual(sorted(keys), sorted("a" * 20 + "b" * 20 + "c" * 20))

    def test_memory_write_survives_concurrent_org_writes(self) -> None:
        """The reported failure mode: `agentsctl memory write` during a write loop."""
        home = Path(self._tmp.name) / "home"
        config = home / "system" / "config" / "org.json"
        config.parent.mkdir(parents=True)
        write_json_atomic(
            config,
            {"agents": {"ops": {"role": "Org infrastructure engineer"}}, "projects": {}, "schedules": []},
        )
        system_root = Path(__file__).resolve().parents[1]
        env = {
            **os.environ,
            "AGENTS_HOME": str(home),
            "AGENTS_AGENT": "ops",
            "PYTHONPATH": str(system_root),
        }
        stop = threading.Event()

        def writer() -> None:
            while not stop.is_set():
                update_json_atomic(
                    config,
                    lambda data: data.setdefault("workspace", {}).update(extra_dirs=["/tmp/ws"]),
                )

        thread = threading.Thread(target=writer)
        thread.start()
        try:
            completed = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "agentsctl.cli",
                    "memory",
                    "write",
                    "--agent",
                    "ops",
                    "--scope",
                    "agent",
                    "--key",
                    "atomic-write-test",
                    "--value",
                    "survived concurrent org.json writes",
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
        finally:
            stop.set()
            thread.join(timeout=60)
        self.assertFalse(thread.is_alive(), "writer hung")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("wrote agent memory", completed.stdout)
        json.loads(config.read_text(encoding="utf-8"))


class TestLaneTests(OrgTestCase):
    """Test lane: a parent parks with no slot and resumes on the child's outcome."""

    def _park(self, to: str = "tester") -> tuple[str, str]:
        parent = self.enqueue(subject="change needs the full suite")
        child = inbox.queue_test_request(
            self.conn,
            parent_id=parent,
            to=to,
            sender="main",
            subject="run the suite",
            body="commands: python3 -m unittest discover -s system/tests",
            agents=["main"],
        )
        return parent, child

    def _row(self, message_id: str):
        return self.conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()

    def test_parent_parks_without_consuming_a_slot(self) -> None:
        parent, child = self._park()
        row = self._row(parent)
        self.assertEqual(row["state"], "waiting")
        self.assertIsNone(row["lease_until"])
        self.assertIsNone(inbox.claim(self.conn, "main", 60))
        kid = self._row(child)
        self.assertEqual((kid["lane"], kid["parent_id"]), ("test", parent))
        self.assertEqual(kid["state"], "queued")

    def test_child_green_resumes_parent(self) -> None:
        parent, child = self._park()
        inbox.set_state(self.conn, child, "done")
        resolved = inbox.resolve_waiting(self.conn)
        self.assertEqual([item["id"] for item in resolved], [parent])
        row = self._row(parent)
        self.assertEqual(row["state"], "queued")
        self.assertEqual(json.loads(row["refs_json"])["test_result"]["state"], "done")
        self.assertEqual(inbox.resolve_waiting(self.conn), [])

    def test_result_carries_verdict_and_log_path(self) -> None:
        parent, child = self._park()
        log_path = self.home / "lane.log"
        log_path.write_text('{"type": "assistant.message"}\n', encoding="utf-8")
        self.conn.execute(
            "INSERT INTO runs (id, message_id, agent, status, result_json, log_path, started_at)"
            " VALUES ('run_lane', ?, 'generalist', 'completed', ?, ?, ?)",
            (child, db.dumps({"summary": "ran 12 tests, OK"}), str(log_path), db.iso()),
        )
        self.conn.commit()
        inbox.set_state(self.conn, child, "done")
        inbox.resolve_waiting(self.conn)
        result = json.loads(self._row(parent)["refs_json"])["test_result"]
        self.assertEqual(result["verdict"], "pass")
        self.assertEqual(result["log_path"], str(log_path))
        self.assertGreater(result["log_bytes"], 0)
        self.assertIn("12 tests", result["summary"])

    def test_pass_verdict_with_empty_log_is_downgraded(self) -> None:
        parent, child = self._park()
        log_path = self.home / "lane_empty.log"
        log_path.write_text("", encoding="utf-8")
        self.conn.execute(
            "INSERT INTO runs (id, message_id, agent, status, result_json, log_path, started_at)"
            " VALUES ('run_lane_empty', ?, 'generalist', 'completed', ?, ?, ?)",
            (child, db.dumps({"summary": "all green"}), str(log_path), db.iso()),
        )
        self.conn.commit()
        inbox.set_state(self.conn, child, "done")
        inbox.resolve_waiting(self.conn)
        result = json.loads(self._row(parent)["refs_json"])["test_result"]
        self.assertEqual(result["verdict"], "fail")
        self.assertTrue(result["log_empty"])
        self.assertEqual(result["log_bytes"], 0)
        self.assertIn("0-byte log", result["summary"])

    def test_pass_verdict_without_log_path_is_downgraded(self) -> None:
        parent, child = self._park()
        inbox.set_state(self.conn, child, "done")
        inbox.resolve_waiting(self.conn)
        result = json.loads(self._row(parent)["refs_json"])["test_result"]
        self.assertEqual(result["verdict"], "fail")
        self.assertTrue(result["log_empty"])

    def test_child_red_resumes_parent_with_failure_text(self) -> None:
        parent, child = self._park()
        inbox.set_state(self.conn, child, "failed", error="3 tests failed: TestQueue")
        inbox.resolve_waiting(self.conn)
        row = self._row(parent)
        self.assertEqual(row["state"], "queued")
        self.assertIn("3 tests failed", json.loads(row["refs_json"])["test_result"]["summary"])

    def test_deadline_sweep_fails_wedged_parent_once(self) -> None:
        parent, child = self._park()
        expired = inbox.reap_waiting(self.conn, 60, now=db.iso_shift(120))
        self.assertEqual([item["id"] for item in expired], [parent])
        row = self._row(parent)
        self.assertEqual(row["state"], "dead")
        self.assertIn("deadline exceeded", row["last_error"])
        self.assertEqual(self._row(child)["state"], "cancelled")
        self.assertEqual(inbox.reap_waiting(self.conn, 60, now=db.iso_shift(240)), [])
        self.assertEqual(self._row(parent)["state"], "dead")

    def test_restart_mid_wait_resumes(self) -> None:
        parent, child = self._park()
        self.conn.close()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.assertEqual(self._row(parent)["state"], "waiting")
        inbox.set_state(self.conn, child, "done")
        self.assertEqual([item["id"] for item in inbox.resolve_waiting(self.conn)], [parent])
        self.assertEqual(self._row(parent)["state"], "queued")

    def test_retry_clears_a_wait(self) -> None:
        parent, child = self._park()
        self.assertEqual(inbox.cancel_wait(self.conn, parent, reason="retry"), 1)
        self.assertTrue(inbox.requeue(self.conn, parent))
        self.assertEqual(self._row(parent)["state"], "queued")
        self.assertEqual(self._row(child)["state"], "cancelled")

    def test_retry_then_re_request_creates_a_new_child(self) -> None:
        parent, first = self._park()
        inbox.cancel_wait(self.conn, parent, reason="retry")
        self.assertTrue(inbox.requeue(self.conn, parent))
        second = inbox.queue_test_request(
            self.conn,
            parent_id=parent,
            to="tester",
            sender="main",
            subject="run the suite again",
            body="again",
            agents=["main"],
        )
        self.assertNotEqual(first, second)
        self.assertEqual(self._row(second)["state"], "queued")
        self.assertEqual(self._row(parent)["state"], "waiting")

    def test_re_request_does_not_resolve_against_the_previous_child(self) -> None:
        parent, first = self._park()
        inbox.cancel_wait(self.conn, parent, reason="retry")
        self.assertTrue(inbox.requeue(self.conn, parent))
        second = inbox.queue_test_request(
            self.conn,
            parent_id=parent,
            to="tester",
            sender="main",
            subject="run the suite again",
            body="again",
            agents=["main"],
        )
        # The first attempt is terminal; it must not satisfy the new wait.
        self.assertEqual(self._row(first)["state"], "cancelled")
        self.assertEqual(inbox.resolve_waiting(self.conn), [])
        self.assertEqual(self._row(parent)["state"], "waiting")
        self.assertEqual(self._row(second)["state"], "queued")

        inbox.set_state(self.conn, second, "done")
        resolved = inbox.resolve_waiting(self.conn)
        self.assertEqual([item["child"] for item in resolved], [second])
        self.assertEqual(self._row(parent)["state"], "queued")
        self.assertEqual(json.loads(self._row(parent)["refs_json"])["test_result"]["state"], "done")

    def test_deadline_sweep_still_expires_a_later_attempt(self) -> None:
        parent, first = self._park()
        inbox.cancel_wait(self.conn, parent, reason="retry")
        self.assertTrue(inbox.requeue(self.conn, parent))
        second = inbox.queue_test_request(
            self.conn,
            parent_id=parent,
            to="tester",
            sender="main",
            subject="run the suite again",
            body="again",
            agents=["main"],
        )
        # A terminal child from the first attempt must not disable the net.
        expired = inbox.reap_waiting(self.conn, 60, now=db.iso_shift(120))
        self.assertEqual([item["id"] for item in expired], [parent])
        self.assertEqual(self._row(parent)["state"], "dead")
        self.assertEqual(self._row(second)["state"], "cancelled")

    def test_terminal_parent_is_rejected(self) -> None:
        parent, child = self._park()
        inbox.cancel_wait(self.conn, parent, reason="test")
        inbox.set_state(self.conn, parent, "done")
        with self.assertRaises(ValueError):
            inbox.queue_test_request(
                self.conn,
                parent_id=parent,
                to="tester",
                sender="main",
                subject="again",
                body="again",
                agents=["main"],
            )

    def test_deadline_sweep_keeps_a_terminal_child_result(self) -> None:
        parent, child = self._park()
        inbox.set_state(self.conn, child, "done")
        self.assertEqual(inbox.reap_waiting(self.conn, 60, now=db.iso_shift(120)), [])
        self.assertEqual(self._row(parent)["state"], "waiting")
        self.assertEqual([item["id"] for item in inbox.resolve_waiting(self.conn)], [parent])
        self.assertEqual(self._row(parent)["state"], "queued")

    def test_cmd_retry_clears_waiting_parent(self) -> None:
        parent, child = self._park()
        self._write_org_config()
        args = argparse.Namespace(home=str(self.home), id=parent, fresh=False, resume=False, run=False, json=False)
        with mock.patch("sys.stdout", io.StringIO()):
            self.assertEqual(cli.cmd_retry(args), 0)
        self.assertEqual(self._row(parent)["state"], "queued")
        self.assertEqual(self._row(child)["state"], "cancelled")

    def _write_org_config(self) -> None:
        path = self.home / "system" / "config" / "org.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"agents": {"main": {"role": "Chief of Staff"}}, "projects": {}, "schedules": []}),
            encoding="utf-8",
        )

    def _retry_failed(
        self,
        error: str,
        *,
        resume: bool = False,
        session_error: str | None = None,
        log_text: str | None = None,
    ) -> str:
        message_id = self.enqueue()
        inbox.set_session(self.conn, message_id, "sess-poisoned")
        inbox.set_state(self.conn, message_id, "failed", error=error)
        log_path = None
        if log_text is not None:
            log_path = str(self.home / "runtime" / "logs" / "run_retry.log")
            Path(log_path).parent.mkdir(parents=True, exist_ok=True)
            Path(log_path).write_text(log_text, encoding="utf-8")
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, status, session_id, error, log_path, started_at)"
            " VALUES ('run_retry', ?, 'main', 'failed', 'sess-poisoned', ?, ?, ?)",
            (message_id, error, log_path, db.iso()),
        )
        if session_error is not None:
            self.conn.execute(
                "INSERT INTO events(run_id, seq, ts, type, payload) VALUES (?, 1, ?, 'session.error', ?)",
                (
                    "run_retry",
                    db.iso(),
                    json.dumps({"type": "session.error", "data": {"message": session_error}}),
                ),
            )
        self.conn.commit()
        self._write_org_config()
        args = argparse.Namespace(
            home=str(self.home), id=message_id, fresh=False, resume=resume, run=False, json=False
        )
        with mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
            self.assertEqual(cli.cmd_retry(args), 0)
        return message_id

    def test_retry_after_thinking_400_starts_fresh(self) -> None:
        # The stored error is a truncated log tail, so the 400 is found in events.
        message_id = self._retry_failed(
            "copilot exited with code 1: log tail",
            session_error="400 The `content[].thinking` in the thinking mode must be passed back to the API.",
        )
        self.assertEqual(self._row(message_id)["state"], "queued")
        self.assertIsNone(self._row(message_id)["session_id"])

    def test_retry_after_thinking_400_in_log_tail_starts_fresh(self) -> None:
        message_id = self._retry_failed(
            "copilot exited with code 1: log tail",
            log_text="session.error 400 The content[].thinking must be passed back to the API\n",
        )
        self.assertIsNone(self._row(message_id)["session_id"])

    def test_retry_after_ordinary_failure_keeps_session(self) -> None:
        message_id = self._retry_failed("copilot exited with code 1: tests failed")
        self.assertEqual(self._row(message_id)["session_id"], "sess-poisoned")

    def test_retry_resume_flag_keeps_the_session_after_thinking_400(self) -> None:
        message_id = self._retry_failed(
            "400 The `content[].thinking` must be passed back", resume=True
        )
        self.assertEqual(self._row(message_id)["session_id"], "sess-poisoned")


class TestSupervisorSweepOrder(OrgTestCase):
    def test_resolves_waiting_before_reaping_deadline(self) -> None:
        supervisor = Supervisor(self.settings, self.org)
        calls: list[str] = []
        try:
            supervisor.bootstrap().close()
            real_resolve = inbox.resolve_waiting
            real_reap = inbox.reap_waiting

            def resolve(*args, **kwargs):
                calls.append("resolve")
                return real_resolve(*args, **kwargs)

            def reap(*args, **kwargs):
                calls.append("reap")
                return real_reap(*args, **kwargs)

            with mock.patch.object(inbox, "resolve_waiting", side_effect=resolve), mock.patch.object(
                inbox, "reap_waiting", side_effect=reap
            ), mock.patch.object(supervisor, "_garden_if_due"), mock.patch.object(
                supervisor, "_prune_if_due"
            ), mock.patch.object(supervisor, "_poll_email_if_due"), mock.patch.object(
                supervisor, "_drain_outbox_if_due"
            ):
                supervisor.run_once(max_rounds=0)
            self.assertEqual(["resolve", "reap"], calls)
        finally:
            supervisor.close()

    def test_deadline_passed_parent_with_terminal_child_is_resolved(self) -> None:
        parent = self.enqueue(subject="all tests")
        child = inbox.queue_test_request(
            self.conn,
            parent_id=parent,
            to="tester",
            sender="main",
            subject="suite",
            body="run",
            agents=["main"],
        )
        inbox.set_state(self.conn, child, "done")
        self.conn.execute(
            "UPDATE messages SET updated_at = ? WHERE id = ?",
            (db.iso_shift(-3000), parent),
        )
        self.conn.commit()
        supervisor = Supervisor(self.settings, self.org)
        try:
            with mock.patch.object(supervisor, "_garden_if_due"), mock.patch.object(
                supervisor, "_prune_if_due"
            ), mock.patch.object(supervisor, "_poll_email_if_due"), mock.patch.object(
                supervisor, "_drain_outbox_if_due"
            ):
                supervisor.run_once(max_rounds=0)
            row = self.conn.execute(
                "SELECT * FROM messages WHERE id = ?", (parent,)
            ).fetchone()
            self.assertEqual(row["state"], "queued")
        finally:
            supervisor.close()


def _twenty_turn_history() -> list[dict]:
    payload = "tool output line\n" * 400
    history: list[dict] = [
        {"type": "user.message", "data": {"content": "first user message"}}
    ]
    for turn in range(20):
        history.append(
            {"type": "assistant.message", "data": {"content": f"turn {turn} reply"}}
        )
        history.append(
            {"type": "tool.execution_start", "data": {"toolCallId": f"c{turn}", "toolName": "bash"}}
        )
        history.append(
            {
                "type": "tool.execution_complete",
                "data": {"toolCallId": f"c{turn}", "result": {"content": payload}},
            }
        )
    return history


class ContextBudgetTests(unittest.TestCase):
    """SI-015: per-run tool-output ceiling with a visible truncation marker."""

    def test_under_ceiling_is_untouched(self) -> None:
        budget = ContextBudget(100)
        text = "x" * 80
        kept, omitted = budget.feed(text)
        self.assertEqual(kept, text)
        self.assertEqual(omitted, 0)
        stats = budget.stats()
        self.assertEqual(stats["kept_bytes"], 80)
        self.assertEqual(stats["omitted_bytes"], 0)
        self.assertEqual(stats["truncations"], 0)

    def test_over_ceiling_truncates_at_boundary_with_marker(self) -> None:
        budget = ContextBudget(10)
        kept, omitted = budget.feed("a" * 4)
        self.assertEqual(kept, "aaaa")
        self.assertEqual(omitted, 0)

        kept, omitted = budget.feed("b" * 20)
        self.assertEqual(kept[:6], "bbbbbb")
        self.assertEqual(omitted, 14)
        self.assertIn("[truncated: 14 bytes omitted]", kept)

        later, omitted = budget.feed("cccc")
        self.assertEqual(later, "\n[truncated: 4 bytes omitted]")
        self.assertEqual(omitted, 4)

        stats = budget.stats()
        self.assertEqual(stats["seen_bytes"], 28)
        self.assertEqual(stats["kept_bytes"], 10)
        self.assertEqual(stats["omitted_bytes"], 18)
        self.assertEqual(stats["truncations"], 2)

    def test_marker_names_the_tool_that_produced_the_output(self) -> None:
        budget = ContextBudget(4)
        kept, omitted = budget.feed("abcdefgh", tool="bash")
        self.assertEqual(omitted, 4)
        self.assertIn("[truncated: 4 bytes omitted", kept)
        self.assertIn("from tool bash", kept)

        names: dict[str, str] = {}
        context_budget.remember_tool(
            {"type": "tool.execution_start", "data": {"toolName": "edit", "toolCallId": "c9"}},
            names,
        )
        audit = context_budget.truncate_tool_event(
            {
                "type": "tool.execution_complete",
                "data": {"toolCallId": "c9", "result": {"content": "q" * 40}},
            },
            ContextBudget(8),
            names,
        )
        self.assertEqual(audit["data"]["tool"], "edit")
        self.assertEqual(names["c9"], "edit")

    def test_unknown_tool_call_id_keeps_the_plain_marker(self) -> None:
        for call_id in ("c-unknown", None):
            names: dict[str, str] = {}
            event = {
                "type": "tool.execution_complete",
                "data": {"toolCallId": call_id, "result": {"content": "q" * 40}},
            }
            audit = context_budget.truncate_tool_event(event, ContextBudget(8), names)
            self.assertIsNotNone(audit)
            self.assertEqual(audit["data"]["tool"], context_budget.DEFAULT_TOOL)
            kept = event["data"]["result"]["content"]
            self.assertEqual(kept[:8], "q" * 8)
            self.assertTrue(kept.endswith("[truncated: 32 bytes omitted]"), kept)
            self.assertNotIn("from tool", kept)

    def test_plain_marker_is_unchanged_without_a_tool(self) -> None:
        self.assertEqual(context_budget.marker(7), "\n[truncated: 7 bytes omitted]")

    def test_run_ceiling_spills_omitted_bytes_and_points_at_the_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            budget = ContextBudget(10, spill_dir=tmp)
            budget.feed("a" * 4)
            kept, omitted = budget.feed("b" * 20, tool="bash")
            self.assertEqual(omitted, 14)
            self.assertEqual(kept[:6], "b" * 6)
            self.assertIn("[elided 14 bytes at ", kept)
            self.assertIn("(tool bash)", kept)
            prefix = "[elided 14 bytes at "
            start = kept.index(prefix) + len(prefix)
            path = Path(kept[start : kept.index("]", start)])
            self.assertEqual(path.parent, Path(tmp).resolve())
            self.assertEqual(path.name, "tool-1.log")
            self.assertTrue(path.is_file())
            self.assertEqual(path.read_bytes(), b"b" * 14)
            self.assertEqual(budget.stats()["spill_files"], 1)

    def test_per_call_elision_spill_matches_bytes_and_lines(self) -> None:
        lines = [f"line {i:03d} " + "x" * 36 for i in range(60)]
        text = "\n".join(lines) + "\n"
        encoded = text.encode("utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            budget = ContextBudget(0, per_tool_limit=1000, spill_dir=tmp)
            kept, omitted = budget.feed(text, tool="bash")
            self.assertGreater(omitted, 0)
            self.assertIn("[elided ", kept)
            self.assertNotIn("bytes omitted", kept)
            body = kept.split("[elided ", 1)[1]
            omitted_s, body = body.split(" bytes at ", 1)
            path_s, body = body.split("]", 1)
            self.assertEqual(int(omitted_s), omitted)
            details = body.split(")", 1)[0].strip()[1:]
            kept_part, bytes_part, lines_part = details.split("; ")
            self.assertTrue(kept_part.startswith("kept "))
            first_byte, last_byte = (
                int(value) for value in bytes_part.split()[1].split("-")
            )
            first_line, last_line = (
                int(value) for value in lines_part.split()[1].split("-")
            )
            path = Path(path_s)
            self.assertTrue(path.is_file())
            data = path.read_bytes()
            self.assertEqual(data, encoded[first_byte:last_byte])
            self.assertEqual(len(data), omitted)
            self.assertEqual(first_line, text.count("\n", 0, first_byte) + 1)
            self.assertEqual(len(data.splitlines()), last_line - first_line + 1)
            self.assertEqual(budget.spill_files, [str(path)])

    def test_elided_count_matches_spill_when_cut_lands_mid_character(self) -> None:
        # per_tool_limit=10 cuts inside the 3-byte 漢, so head/tail decoding
        # drops a partial character; the marker must still name exactly the
        # bytes written to the spill file.
        text = "abcé漢" + "x" * 20 + "é" * 4
        encoded = text.encode("utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            budget = ContextBudget(0, per_tool_limit=10, spill_dir=tmp)
            kept, _ = budget.feed(text, tool="bash")
            self.assertIn("[elided ", kept)
            body = kept.split("[elided ", 1)[1]
            omitted_s, body = body.split(" bytes at ", 1)
            path_s = body.split("]", 1)[0]
            data = Path(path_s).read_bytes()
            self.assertEqual(int(omitted_s), len(data))
            first_byte, last_byte = (
                int(value)
                for value in body.split("bytes ", 1)[1].split(";", 1)[0].split("-")
            )
            self.assertEqual((first_byte, last_byte), (5, 32))
            self.assertEqual(data, encoded[first_byte:last_byte])

    def test_audit_keeps_every_spill_path_when_both_caps_trip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            budget = ContextBudget(40, per_tool_limit=100, spill_dir=tmp)
            event = {
                "type": "tool.execution_complete",
                "data": {
                    "toolCallId": "c1",
                    "result": {"content": "ab" * 200},
                },
            }
            audit = context_budget.truncate_tool_event(event, budget, {"c1": "bash"})
            self.assertIsNotNone(audit)
            paths = audit["data"]["spill_paths"]
            self.assertEqual(len(paths), 2)
            self.assertEqual(paths, budget.spill_files)
            self.assertEqual(audit["data"]["spill_path"], paths[-1])
            for path in paths:
                self.assertTrue(Path(path).is_file())
            # The visible marker still points at the final cut.
            self.assertIn(paths[-1], event["data"]["result"]["content"])

    def test_elided_line_range_ends_on_the_last_elided_line(self) -> None:
        # 24 lines of exactly 50 bytes: the per-call cut is bytes 600-800, so
        # the last elided byte is the newline ending line 16.
        text = "".join(f"row {i:03d} " + "y" * 41 + "\n" for i in range(24))
        self.assertEqual(len(text.encode("utf-8")), 1200)
        budget = ContextBudget(0, per_tool_limit=1000)
        kept, _ = budget.feed(text, tool="bash")
        lines_part = kept.split("; lines ", 1)[1].split("]", 1)[0].split(")", 1)[0]
        first_line, last_line = (int(value) for value in lines_part.split("-"))
        self.assertEqual((first_line, last_line), (13, 16))
        self.assertEqual(last_line - first_line + 1, 4)

    def test_spill_failure_keeps_the_lossy_marker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            blocker = Path(tmp) / "not-a-dir"
            blocker.write_text("x", encoding="utf-8")
            budget = ContextBudget(10, spill_dir=blocker)
            budget.feed("a" * 4)
            kept, omitted = budget.feed("b" * 20, tool="bash")
            self.assertEqual(omitted, 14)
            self.assertIn("[truncated: 14 bytes omitted from tool bash]", kept)
            self.assertNotIn(" at ", kept)
            self.assertIsNone(budget.last_spill_path)
            self.assertEqual(budget.spill_files, [])

    def test_per_agent_override_wins_over_host_default(self) -> None:
        settings = types.SimpleNamespace(context_max_bytes=512_000)
        self.assertEqual(context_budget.budget_for(settings, types.SimpleNamespace()).limit, 512_000)
        tuned = types.SimpleNamespace(context_max_bytes=2048)
        self.assertEqual(context_budget.budget_for(settings, tuned).limit, 2048)
        disabled = types.SimpleNamespace(context_max_bytes=0)
        self.assertFalse(context_budget.budget_for(settings, disabled).enabled)

    def test_history_compaction_stubs_old_tool_payloads(self) -> None:
        history = _twenty_turn_history()
        compacted, stats = context_budget.compact_history(history, keep_turns=10)
        self.assertEqual(stats["turns"], 20)
        self.assertEqual(stats["turns_compacted"], 10)
        self.assertEqual(stats["compacted"], 10)
        self.assertGreater(stats["saved_bytes"], 0)
        # Old payloads become one-line stubs; the last 10 turns are identical.
        self.assertTrue(
            compacted[3]["data"]["result"]["content"].startswith(
                "[tool result elided: bash call c0,"
            )
        )
        self.assertEqual(compacted[-30:], history[-30:])
        self.assertEqual(compacted[0], history[0])  # first user message
        # The input transcript is never mutated, and the injected copy shrinks.
        self.assertEqual(history[3]["data"]["result"]["content"], "tool output line\n" * 400)
        before = len(json.dumps(history).encode("utf-8"))
        after = len(json.dumps(compacted).encode("utf-8"))
        self.assertLessEqual(after, before * 0.6)
        # 0 disables the feature; it is the reversible off switch.
        untouched, same = context_budget.compact_history(history, keep_turns=0)
        self.assertEqual(untouched, history)
        self.assertEqual(same["compacted"], 0)

    def test_disabled_config_keeps_everything(self) -> None:
        budget = ContextBudget(0)
        self.assertFalse(budget.enabled)
        text = "y" * 5000
        kept, omitted = budget.feed(text)
        self.assertEqual(kept, text)
        self.assertEqual(omitted, 0)
        self.assertEqual(budget.stats()["truncations"], 0)

    def test_setting_default_and_disable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            self.assertEqual(Settings(home=home, file_env={}, env={}).context_max_bytes, 512_000)
            for raw in ("0", ""):
                settings = Settings(home=home, file_env={"AGENTS_CONTEXT_MAX_BYTES": raw}, env={})
                if raw == "0":
                    self.assertEqual(settings.context_max_bytes, 0)
                else:
                    self.assertEqual(settings.context_max_bytes, 512_000)
            tuned = Settings(
                home=home, file_env={"AGENTS_CONTEXT_MAX_BYTES": "2048"}, env={}
            )
            self.assertEqual(tuned.context_max_bytes, 2048)


class ContextMetricsTests(OrgTestCase):
    def test_snapshot_reports_context_bytes(self) -> None:
        message_id = self.enqueue(subject="context work")
        now = db.iso()
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, status, credits, tokens_json, started_at) "
            "VALUES ('run_ctx', ?, 'main', 'completed', 0, ?, ?)",
            (
                message_id,
                json.dumps(
                    {
                        "inputTokens": 1,
                        "outputTokens": 1,
                        "context": {
                            "limit": 10,
                            "seen_bytes": 30,
                            "kept_bytes": 10,
                            "omitted_bytes": 20,
                            "truncations": 1,
                        },
                    }
                ),
                now,
            ),
        )

        data = metrics.snapshot(self.conn, days=7)

        self.assertEqual(data["context"]["bytes"], 10)
        self.assertEqual(data["context"]["seen_bytes"], 30)
        self.assertEqual(data["context"]["omitted_bytes"], 20)
        self.assertEqual(data["context"]["truncations"], 1)
        main = next(item for item in data["agents"] if item["name"] == "main")
        self.assertEqual(main["context_bytes"], 10)
        self.assertIn("context:", metrics.render_table(data))
        self.assertIn("agents_context_bytes 10", metrics.render_prometheus(data))
        self.assertEqual(data["context"]["truncated_bytes"], 20)
        self.assertIn("agents_context_bytes_truncated 20", metrics.render_prometheus(data))

    def test_runs_without_context_report_zero(self) -> None:
        message_id = self.enqueue(subject="plain run")
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, status, credits, tokens_json, started_at) "
            "VALUES ('run_plain', ?, 'main', 'completed', 0, ?, ?)",
            (message_id, json.dumps({"inputTokens": 3, "outputTokens": 1}), db.iso()),
        )
        data = metrics.snapshot(self.conn, days=7)
        self.assertEqual(data["context"]["bytes"], 0)
        self.assertEqual(data["context"]["truncations"], 0)


class CheckoutGuardTests(unittest.TestCase):
    """The supervisor bootstrap must refuse a checkout parked off main."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def git(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["git", "-C", str(self.home), "-c", "user.email=t@example.com", "-c", "user.name=t", *args],
            capture_output=True,
            text=True,
            check=check,
        )

    def _repo(self) -> str:
        self.git("init", "-q", "-b", "main")
        (self.home / "a.txt").write_text("a\n", encoding="utf-8")
        self.git("add", "a.txt")
        self.git("commit", "-q", "-m", "one")
        base = self.git("rev-parse", "HEAD").stdout.strip()
        self.git("update-ref", "refs/remotes/origin/main", base)
        return base

    def test_non_git_home_is_skipped(self) -> None:
        self.assertIsNone(checkout_guard.inspect(self.home, fetch=False))
        self.assertIsNone(checkout_guard.assert_on_main(self.settings, fetch=False))

    def test_main_at_origin_main_passes(self) -> None:
        self._repo()
        # RepoTestCase homes are not checkouts; this one is, so drop the DB
        # bootstrap's git requirements by asserting directly.
        report = checkout_guard.assert_on_main(self.settings, fetch=False)
        self.assertEqual(report["branch"], "main")
        self.assertEqual(report["behind"], 0)

    def test_non_main_branch_is_refused(self) -> None:
        self._repo()
        self.git("switch", "-q", "-c", "agent/ops/leftover")
        with self.assertRaises(checkout_guard.CheckoutDriftError) as caught:
            checkout_guard.assert_on_main(self.settings, fetch=False)
        self.assertIn("agent/ops/leftover", str(caught.exception))
        self.assertIn("git switch main", str(caught.exception))

    def test_behind_origin_main_is_refused(self) -> None:
        base = self._repo()
        self.git("commit", "-q", "--allow-empty", "-m", "two")
        self.git("update-ref", "refs/remotes/origin/main", self.git("rev-parse", "HEAD").stdout.strip())
        self.git("reset", "-q", "--hard", base)
        with self.assertRaises(checkout_guard.CheckoutDriftError) as caught:
            checkout_guard.assert_on_main(self.settings, fetch=False)
        self.assertIn("1 commit(s) behind", str(caught.exception))

    def test_inspect_policy_flags_stale_config(self) -> None:
        self._repo()
        config_dir = self.home / "system" / "config"
        config_dir.mkdir(parents=True)
        (config_dir / "org.json").write_text('{"require_ci": false}\n', encoding="utf-8")
        self.git("add", "system/config/org.json")
        self.git("commit", "-q", "-m", "policy advisory")
        base = self.git("rev-parse", "HEAD").stdout.strip()
        (config_dir / "org.json").write_text('{"require_ci": true}\n', encoding="utf-8")
        self.git("commit", "-q", "-am", "policy gating")
        self.git("update-ref", "refs/remotes/origin/main", self.git("rev-parse", "HEAD").stdout.strip())
        self.git("reset", "-q", "--hard", base)
        report = checkout_guard.inspect_policy(self.home, fetch=False)
        self.assertEqual(report["behind"], 1)
        self.assertTrue(report["config_differs"])
        self.assertTrue(any("differs from origin/main" in warning for warning in report["warnings"]))

    def test_inspect_policy_is_quiet_when_current(self) -> None:
        self._repo()
        report = checkout_guard.inspect_policy(self.home, fetch=False)
        self.assertFalse(report["config_differs"])
        self.assertEqual(report["warnings"], [])

    def test_guard_can_be_disabled(self) -> None:
        self._repo()
        self.git("switch", "-q", "-c", "agent/ops/leftover")
        settings = Settings(
            home=self.home, file_env={"AGENTS_BOOTSTRAP_CHECKOUT_GUARD": "0"}, env={}
        )
        self.assertIsNone(checkout_guard.assert_on_main(settings, fetch=False))


class PerToolCapTests(unittest.TestCase):
    """SI-030: per-call cap, head/tail with elided middle, dedupe and knobs."""

    def _log(self, lines: int = 400) -> str:
        body = [f"step {i}: compiling module_{i} ok" for i in range(lines)]
        body.insert(lines // 2, "error: module_200 failed with exit code 2")
        body.append("SUMMARY: 1 error, 399 ok")
        return "\n".join(body)

    def test_two_megabyte_log_is_capped_head_and_tail(self) -> None:
        text = self._log(4000) * 20
        self.assertGreater(len(text.encode("utf-8")), 2_000_000)
        budget = ContextBudget(0, per_tool_limit=2000)
        kept, omitted = budget.feed(text, tool="bash")
        self.assertGreater(omitted, 0)
        self.assertLessEqual(len(kept.encode("utf-8")), 2000 + 400 + 4096)
        self.assertIn("[truncated:", kept)
        self.assertIn("from tool bash", kept)
        self.assertIn("lines ", kept)
        self.assertIn("bytes ", kept)
        self.assertTrue(kept.startswith("step 0:"), kept[:40])
        self.assertTrue(kept.endswith("SUMMARY: 1 error, 399 ok"))
        self.assertIn("FAILED", kept.upper())
        self.assertIn("SUMMARY: 1 error, 399 ok", kept.split("[truncated:", 1)[1])
        self.assertEqual(budget.truncations, 1)

    def test_identical_repeat_becomes_a_one_line_stub(self) -> None:
        budget = ContextBudget(0, per_tool_limit=20_000)
        text = "same payload " * 200
        first, omitted = budget.feed(text, tool="view", call_id="c1")
        self.assertEqual(omitted, 0)
        second, omitted = budget.feed(text, tool="view", call_id="c2")
        self.assertGreater(omitted, 0)
        self.assertIn("[same output as call 1, unchanged]", second)
        stub, omitted = budget.feed(text, tool="view", call_id="c3")
        self.assertLess(len(stub), 200)
        self.assertIn("[same output as call 1, unchanged]", stub)
        self.assertEqual(stub, second)
        self.assertEqual(budget.duplicates, 2)

    def test_repeat_read_saves_bytes_in_tokens_json(self) -> None:
        # SI-036 gate of record: one 20 KB file read twice.
        payload = "line of file content\n" * 1000
        self.assertEqual(len(payload.encode("utf-8")), 21_000)
        budget = ContextBudget(0, per_tool_limit=20_000)
        budget.feed(payload, tool="view", args_digest="sha256:aa")
        stub, omitted = budget.feed(payload, tool="view", args_digest="sha256:aa")
        self.assertEqual(stub, "[same output as call 1, unchanged]")
        self.assertEqual(omitted, 21_000)
        stats = budget.stats()
        self.assertEqual(stats["seen_bytes"], 42_000)
        self.assertEqual(stats["deduped_bytes"], 21_000 - len(stub))
        self.assertGreater(stats["deduped_bytes"], 0)
        self.assertNotIn("duplicate_bytes_saved", stats)

    def test_same_bytes_with_different_args_or_tool_are_not_stubbed(self) -> None:
        budget = ContextBudget(0, per_tool_limit=20_000)
        text = "constant output " * 20
        budget.feed(text, tool="bash", args_digest="sha256:aa")
        other_args, _ = budget.feed(text, tool="bash", args_digest="sha256:bb")
        other_tool, _ = budget.feed(text, tool="view", args_digest="sha256:aa")
        self.assertEqual(other_args, text)
        self.assertEqual(other_tool, text)
        self.assertEqual(budget.duplicates, 0)

    def test_event_path_keys_dedupe_on_tool_and_arguments(self) -> None:
        budget = ContextBudget(0, per_tool_limit=20_000)
        names: dict[str, str] = {}
        args: dict[str, str] = {}
        starts = [
            {"type": "tool.execution_start", "data": {"toolName": "view", "arguments": {"path": "/a"}, "toolCallId": "c1"}},
            {"type": "tool.execution_start", "data": {"toolName": "view", "arguments": {"path": "/a"}, "toolCallId": "c2"}},
            {"type": "tool.execution_start", "data": {"toolName": "view", "arguments": {"path": "/b"}, "toolCallId": "c3"}},
        ]
        for start in starts:
            context_budget.remember_tool(start, names, args)
        self.assertNotEqual(args["c1"], args["c3"])

        def complete(call_id: str, content: str) -> str:
            event = {
                "type": "tool.execution_complete",
                "data": {"toolCallId": call_id, "result": {"content": content}},
            }
            context_budget.truncate_tool_event(event, budget, names, args)
            return event["data"]["result"]["content"]

        text = "unchanged listing " * 10
        first = complete("c1", text)
        repeat = complete("c2", text)
        different_args = complete("c3", text)
        self.assertEqual(first, text)
        self.assertEqual(repeat, "[same output as call 1, unchanged]")
        self.assertEqual(different_args, text)
        self.assertEqual(budget.duplicates, 1)

    def test_changed_content_is_never_deduped(self) -> None:
        budget = ContextBudget(0, per_tool_limit=20_000)
        first, _ = budget.feed("payload " * 100, tool="view")
        second, omitted = budget.feed("payload " * 101, tool="view")
        self.assertEqual(omitted, 0)
        self.assertNotEqual(first, second)
        self.assertEqual(budget.duplicates, 0)

    def test_org_json_limits_and_agent_override_precedence(self) -> None:
        settings = types.SimpleNamespace(
            context_max_bytes=512_000, context_max_bytes_per_tool=20_000
        )
        plain = types.SimpleNamespace(context_max_bytes_per_tool=None)
        self.assertEqual(
            context_budget.budget_for(settings, plain).per_tool_limit, 20_000
        )
        self.assertEqual(
            context_budget.budget_for(
                settings, plain, {"context_max_bytes_per_tool": 1234}
            ).per_tool_limit,
            1234,
        )
        tuned = types.SimpleNamespace(context_max_bytes_per_tool=99)
        self.assertEqual(
            context_budget.budget_for(
                settings, tuned, {"context_max_bytes_per_tool": 1234}
            ).per_tool_limit,
            99,
        )
        disabled = types.SimpleNamespace(context_max_bytes_per_tool=0)
        self.assertFalse(
            context_budget.budget_for(settings, disabled).per_tool_limit
        )


class ContextReportTests(unittest.TestCase):
    """SI-030: `agentsctl context report` reads the recorded truncations."""

    def _conn(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute("CREATE TABLE runs (id TEXT PRIMARY KEY, message_id TEXT, agent TEXT,"
                     " project TEXT, status TEXT, started_at TEXT, ended_at TEXT,"
                     " tokens_json TEXT, credits REAL, error TEXT)")
        conn.execute("CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT,"
                     " seq INTEGER, ts TEXT, type TEXT, agent_id TEXT, payload TEXT)")
        return conn

    def test_report_aggregates_truncation_events(self) -> None:
        conn = self._conn()
        conn.execute(
            "INSERT INTO runs (id, agent, status, started_at, tokens_json)"
            " VALUES ('run_a', 'ops', 'completed', '2026-11-21T00:00:00Z', ?)",
            (json.dumps({"context": {"truncations": 1, "duplicates": 1,
                                     "omitted_bytes": 5000, "seen_bytes": 9000,
                                     "deduped_bytes": 21_000}}),),
        )
        conn.execute(
            "INSERT INTO events (run_id, seq, ts, type, payload) VALUES"
            " ('run_a', 1, '2026-11-21T00:00:01Z', 'context.truncated', ?)",
            (json.dumps({"type": "context.truncated", "data": {
                "tool": "bash", "bytes": 9000, "kept_this_call": 4000, "omitted_bytes": 5000}}),),
        )
        data = metrics.context_report(conn, last=20)
        self.assertEqual(len(data["runs"]), 1)
        self.assertEqual(data["totals"]["truncations"], 1)
        self.assertEqual(data["totals"]["deduped_bytes"], 21_000)
        self.assertEqual(data["runs"][0]["events"][0]["tool"], "bash")
        rendered = metrics.render_context_report(data)
        self.assertIn("deduped_bytes=21000", rendered)

    def test_metrics_json_exposes_tool_output_deduped_bytes(self) -> None:
        # SI-036 gate of record, assertable from the CLI: metrics.tool_output.deduped_bytes.
        conn = self._conn()
        conn.execute("CREATE TABLE messages (id TEXT, state TEXT, recipient TEXT,"
                     " created_at TEXT, cancel_reason TEXT, idempotency_key TEXT,"
                     " message_id TEXT, completed_at TEXT, updated_at TEXT,"
                     " project TEXT, subject TEXT)")
        conn.execute("CREATE TABLE agents (name TEXT, role TEXT, state TEXT)")
        conn.execute("CREATE TABLE schedules (id TEXT)")
        conn.execute(
            "INSERT INTO runs (id, agent, status, started_at, tokens_json)"
            " VALUES ('run_a', 'ops', 'completed', ?, ?)",
            (recent_iso(), json.dumps({"inputTokens": 1000, "cacheReadTokens": 12_345, "context": {
                "truncations": 1, "duplicates": 1, "omitted_bytes": 21_000,
                "seen_bytes": 42_000, "deduped_bytes": 20_962}})),
        )
        data = metrics.snapshot(conn, days=7)
        self.assertEqual(data["context"]["deduped_bytes"], 20_962)
        self.assertGreater(data["tool_output"]["deduped_bytes"], 0)
        self.assertEqual(data["tool_output"]["deduped_bytes"], data["context"]["deduped_bytes"])
        # Deduping saves fresh input; it must not move the cache-hit counter.
        self.assertEqual(data["tokens"]["cache_read"], 12_345)
        self.assertEqual(data["tokens"]["input"], 1000)

    def test_cli_context_report_exits_zero(self) -> None:
        conn = self._conn()
        with mock.patch("agentsctl.cli._open", return_value=(None, None, conn, None)):
            with mock.patch("sys.stdout", io.StringIO()) as out:
                code = cli.main(["context", "report", "--last", "20"])
        self.assertEqual(code, 0)
        self.assertIn("context report", out.getvalue())


class GcTests(OrgTestCase):
    """SI-056: GC keeps referenced evidence and frees only expired files."""

    def old_file(self, path: Path, data: str = "x" * 100) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data, encoding="utf-8")
        stamp = (datetime.now(timezone.utc) - timedelta(days=60)).timestamp()
        os.utime(path, (stamp, stamp))
        return path

    def add_run(self, run_id: str, state: str, message_id: str | None = None) -> str:
        message_id = message_id or self.enqueue(subject=f"run {run_id}")
        old = db.iso(db.utcnow() - timedelta(days=60))
        if state == "running":
            self.conn.execute("UPDATE messages SET state = 'running' WHERE id = ?", (message_id,))
        else:
            self.conn.execute(
                "UPDATE messages SET state = 'done', completed_at = ?, updated_at = ? WHERE id = ?",
                (old, old, message_id),
            )
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, status, workdir, started_at, ended_at) "
            "VALUES (?, ?, 'main', 'completed', ?, ?, ?)",
            (run_id, message_id, str(self.home), old,
             None if state == "running" else old),
        )
        return message_id

    def test_gc_keeps_referenced_and_live_evidence(self) -> None:
        self.add_run("run_live", "running")
        live_trace = self.old_file(self.settings.runtime_dir / "runs" / "run_live" / "tool-1.log")
        self.add_run("run_ref", "done")
        ref_trace = self.old_file(self.settings.runtime_dir / "runs" / "run_ref" / "tool-1.log")
        self.add_run("run_old", "done")
        old_trace = self.old_file(self.settings.runtime_dir / "runs" / "run_old" / "tool-1.log")

        policy = gc.load_policy(self.settings)
        for name in gc.CATEGORIES:
            policy[name]["keep_last_n"] = 0
        dry = gc.collect(self.conn, self.settings, dry_run=True, policy=policy, open_refs="agent/ops/run_ref")
        self.assertGreaterEqual(dry["total_bytes"], old_trace.stat().st_size)
        self.assertTrue(old_trace.exists())
        self.assertTrue(ref_trace.exists())

        real = gc.collect(self.conn, self.settings, dry_run=False, policy=policy, open_refs="agent/ops/run_ref")
        self.assertEqual(dry["total_bytes"], real["total_bytes"])
        self.assertEqual(real["categories"]["traces"]["removed"], 1)
        self.assertFalse(old_trace.exists())
        self.assertTrue(ref_trace.exists())
        self.assertTrue(live_trace.exists())
        self.assertTrue(live_trace.parent.is_dir())
        reasons = {item["reason"] for item in real["skipped"]}
        self.assertIn("live_run", reasons)
        self.assertIn("referenced_by_open_pr_or_branch", reasons)

    def test_gc_reports_categories_and_total(self) -> None:
        self.add_run("run_old", "done")
        self.old_file(self.settings.runtime_dir / "runs" / "run_old" / "events.jsonl")
        self.old_file(self.settings.runtime_dir / "runs" / "run_old" / "trace.bin")
        self.old_file(self.settings.logs_dir / "process-run_old.log")
        wt = self.old_file(self.settings.runtime_dir / "worktrees" / "wt_old" / "file")
        stamp = (datetime.now(timezone.utc) - timedelta(days=60)).timestamp()
        os.utime(wt.parent, (stamp, stamp))

        policy = gc.load_policy(self.settings)
        for name in gc.CATEGORIES:
            policy[name]["keep_last_n"] = 0
        report = gc.collect(self.conn, self.settings, dry_run=True, policy=policy)

        self.assertTrue(report["dry_run"])
        self.assertGreater(report["categories"]["events"]["bytes"], 0)
        self.assertGreater(report["categories"]["traces"]["bytes"], 0)
        self.assertGreater(report["categories"]["logs"]["bytes"], 0)
        self.assertGreater(report["categories"]["worktrees"]["bytes"], 0)
        self.assertEqual(report["total_bytes"], sum(b["bytes"] for b in report["categories"].values()))
        self.assertTrue((self.settings.runtime_dir / "runs" / "run_old" / "trace.bin").exists())
        self.assertTrue((self.settings.runtime_dir / "worktrees" / "wt_old").exists())

    def test_gc_keeps_external_results_for_contract_window(self) -> None:
        def external_run(run_id: str, *, state: str, age_days: int) -> Path:
            message_id = self.enqueue(subject=f"external {run_id}")
            stamp_db = db.iso(db.utcnow() - timedelta(days=age_days))
            self.conn.execute(
                "UPDATE messages SET state = ?, idempotency_key = ?, completed_at = ?, "
                "updated_at = ? WHERE id = ?",
                (
                    state,
                    f"external:upstream-app-ai:{run_id}",
                    None if state == "needs_input" else stamp_db,
                    stamp_db,
                    message_id,
                ),
            )
            self.conn.execute(
                "INSERT INTO runs(id, message_id, agent, status, workdir, started_at, ended_at) "
                "VALUES (?, ?, 'generalist', 'completed', ?, ?, ?)",
                (
                    run_id,
                    message_id,
                    str(self.home),
                    stamp_db,
                    None if state == "needs_input" else stamp_db,
                ),
            )
            path = self.settings.out_dir / run_id / "result.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("{}", encoding="utf-8")
            stamp = (datetime.now(timezone.utc) - timedelta(days=age_days)).timestamp()
            os.utime(path, (stamp, stamp))
            os.utime(path.parent, (stamp, stamp))
            return path

        fresh = external_run("run_ext_fresh", state="done", age_days=20)
        waiting = external_run("run_ext_wait", state="needs_input", age_days=40)
        stale = external_run("run_ext_stale", state="done", age_days=40)
        internal = self.old_file(self.settings.out_dir / "run_internal" / "result.json")
        os.utime(internal.parent, (internal.stat().st_mtime, internal.stat().st_mtime))

        policy = gc.load_policy(self.settings)
        for name in gc.CATEGORIES:
            policy[name]["keep_last_n"] = 0
        report = gc.collect(self.conn, self.settings, dry_run=False, policy=policy, open_refs="")

        self.assertTrue(fresh.exists())
        self.assertTrue(waiting.exists())
        self.assertFalse(stale.exists())
        self.assertFalse(internal.exists())
        reasons = {item["reason"] for item in report["skipped"]}
        self.assertIn("referenced_by_external_retention", reasons)

    def test_gc_never_removes_never_remove_paths(self) -> None:
        self.add_run("run_old", "done")
        memory = self.old_file(self.home / "agents" / "ops" / "memory" / "facts.md")
        report = gc.collect(self.conn, self.settings, dry_run=False)
        self.assertTrue(memory.exists())
        self.assertNotIn(str(memory), [item["path"] for item in report["skipped"] if item["reason"] != "never_remove"])

    def test_gc_dry_run_lists_every_planned_removal(self) -> None:
        self.add_run("run_old", "done")
        trace = self.old_file(self.settings.runtime_dir / "runs" / "run_old" / "trace.bin")
        log = self.old_file(self.settings.logs_dir / "process-run_old.log")
        policy = gc.load_policy(self.settings)
        for name in gc.CATEGORIES:
            policy[name]["keep_last_n"] = 0

        report = gc.collect(self.conn, self.settings, dry_run=True, policy=policy, open_refs="")

        listed = {item["path"]: item for item in report["would_remove"]}
        self.assertIn(str(trace), listed)
        self.assertIn(str(log), listed)
        self.assertEqual(listed[str(trace)]["category"], "traces")
        self.assertEqual(listed[str(log)]["category"], "logs")
        for item in report["would_remove"]:
            self.assertEqual(set(item), {"path", "category", "bytes", "age_days", "reason"})
            self.assertGreater(item["bytes"], 0)
            self.assertGreaterEqual(item["age_days"], gc.MIN_AGE_DAYS)
            self.assertIn("older than", item["reason"])
        # The per-item list is exactly the set the aggregates count, and no
        # skipped item is ever also planned for removal.
        self.assertEqual(len(report["would_remove"]), report["total_files"])
        self.assertEqual(
            sum(item["bytes"] for item in report["would_remove"]), report["total_bytes"]
        )
        self.assertFalse(
            {item["path"] for item in report["would_remove"]}
            & {item["path"] for item in report["skipped"]}
        )
        self.assertTrue(trace.exists())
        self.assertTrue(log.exists())

    def test_gc_list_prints_items_and_deletes_nothing(self) -> None:
        org_path = self.home / "system" / "config" / "org.json"
        org_path.parent.mkdir(parents=True, exist_ok=True)
        org_path.write_text(
            json.dumps(
                {
                    "agents": {"main": {"role": "Chief of Staff"}},
                    "projects": {},
                    "schedules": [],
                    "retention": {name: {"keep_last_n": 0} for name in gc.CATEGORIES},
                }
            ),
            encoding="utf-8",
        )
        self.add_run("run_old", "done")
        trace = self.old_file(self.settings.runtime_dir / "runs" / "run_old" / "trace.bin")

        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            self.assertEqual(cli.main(["--home", str(self.home), "gc", "--list"]), 0)
        output = buffer.getvalue()
        self.assertIn(str(trace), output)
        self.assertIn("would remove", output)
        self.assertIn("older than", output)
        self.assertTrue(trace.exists())


class RetentionSafetyTests(OrgTestCase):
    """prune refuses a path that GC marked as live or referenced."""

    def test_prune_skips_protected_path(self) -> None:
        keep_dir = self.settings.out_dir / "run_keep"
        keep_dir.mkdir(parents=True)
        (keep_dir / "tool-1.log").write_text("keep", encoding="utf-8")
        stamp = (datetime.now(timezone.utc) - timedelta(days=60)).timestamp()
        os.utime(keep_dir, (stamp, stamp))
        report = retention.prune(
            self.conn, self.settings, days=30, protected={str(keep_dir.resolve())}
        )
        self.assertTrue((keep_dir / "tool-1.log").exists())
        self.assertTrue(report["skipped"])
class CostTests(OrgTestCase):
    """deepseek-flash USD estimate: rates, peak/off-peak basis, split fallback."""

    def test_rate_table_is_flash_only_and_off_peak_is_half_of_peak(self) -> None:
        rates = metrics.FLASH_PRICING["rates"]
        self.assertEqual(metrics.FLASH_PRICING["model"], "deepseek-flash")
        self.assertNotIn("v4-pro", json.dumps(metrics.FLASH_PRICING))
        self.assertEqual(rates["off_peak"], {
            "input_cache_hit": 0.003,
            "input_cache_miss": 0.15,
            "output": 0.60,
        })
        for key, off_peak in rates["off_peak"].items():
            self.assertAlmostEqual(off_peak * 2, rates["peak"][key])

    def test_cost_basis_peak_window_weekend_and_holiday(self) -> None:
        # 2026-11-23 is a Monday.
        self.assertEqual(metrics.cost_basis("2026-11-23T01:00:00Z"), "peak")
        self.assertEqual(metrics.cost_basis("2026-11-23T03:59:00Z"), "peak")
        self.assertEqual(metrics.cost_basis("2026-11-23T04:00:00Z"), "off_peak")
        self.assertEqual(metrics.cost_basis("2026-11-23T06:00:00Z"), "peak")
        self.assertEqual(metrics.cost_basis("2026-11-23T09:59:00Z"), "peak")
        self.assertEqual(metrics.cost_basis("2026-11-23T10:00:00Z"), "off_peak")
        self.assertEqual(metrics.cost_basis("2026-11-21T02:00:00Z"), "off_peak")
        self.assertEqual(metrics.cost_basis("2026-11-22T02:00:00Z"), "off_peak")
        self.assertEqual(
            metrics.cost_basis("2026-11-23T02:00:00Z", holidays={"2026-11-23"}),
            "off_peak",
        )
        self.assertEqual(metrics.cost_basis(None), "off_peak")

    def test_usage_cost_peak_and_off_peak(self) -> None:
        usage = {"inputTokens": 1_000_000, "outputTokens": 1_000_000, "cacheReadTokens": 0}
        off_peak = metrics.usage_cost(usage, basis="off_peak")
        peak = metrics.usage_cost(usage, basis="peak")
        self.assertAlmostEqual(off_peak["usd"], 0.75)
        self.assertAlmostEqual(peak["usd"], 1.50)
        self.assertFalse(off_peak["cache_split_assumed"])

    def test_usage_cost_applies_cache_hit_split(self) -> None:
        usage = {"inputTokens": 1_000_000, "cacheReadTokens": 900_000, "outputTokens": 0}
        cost = metrics.usage_cost(usage, basis="off_peak")
        self.assertEqual(cost["cache_hit_tokens"], 900_000)
        self.assertEqual(cost["cache_miss_tokens"], 100_000)
        self.assertAlmostEqual(cost["usd"], 900_000 * 0.003 / 1_000_000 + 0.015)

    def test_missing_cache_split_is_charged_as_cache_miss(self) -> None:
        missing = metrics.usage_cost({"inputTokens": 1_000_000, "outputTokens": 0}, basis="off_peak")
        explicit = metrics.usage_cost(
            {"inputTokens": 1_000_000, "cacheReadTokens": 0, "outputTokens": 0}, basis="off_peak"
        )
        self.assertTrue(missing["cache_split_assumed"])
        self.assertFalse(explicit["cache_split_assumed"])
        self.assertEqual(missing["cache_miss_tokens"], 1_000_000)
        self.assertAlmostEqual(missing["usd"], 0.15)
        self.assertAlmostEqual(explicit["usd"], 0.15)

    def _insert_cost_run(self, tokens: dict, started_at: str) -> str:
        message_id = self.enqueue(subject="cost run")
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, status, credits, tokens_json, started_at) "
            "VALUES ('run_cost', ?, 'main', 'completed', 0, ?, ?)",
            (message_id, json.dumps(tokens), started_at),
        )
        return message_id

    def test_snapshot_and_renderers_surface_est_usd(self) -> None:
        started_at = db.iso(db.utcnow())
        tokens = {"inputTokens": 1_000_000, "outputTokens": 1_000_000, "cacheReadTokens": 0}
        self._insert_cost_run(tokens, started_at)

        data = metrics.snapshot(self.conn, days=7)
        expected = metrics.usage_cost(tokens, basis=metrics.cost_basis(started_at))["usd"]

        self.assertEqual(data["cost"]["model"], "deepseek-flash")
        self.assertEqual(data["cost"]["basis"], metrics.cost_basis(started_at))
        self.assertAlmostEqual(data["cost"]["est_usd"], round(expected, 4))
        self.assertAlmostEqual(data["cost"]["est_usd_off_peak"], 0.75)
        self.assertAlmostEqual(data["cost"]["est_usd_peak"], 1.50)
        self.assertEqual(data["tokens"]["input"], 1_000_000)
        self.assertIn("cost: est. USD $", metrics.render_table(data))
        self.assertIn('agents_est_usd_total{basis="off_peak"} 0.75', metrics.render_prometheus(data))

    def test_budget_reports_est_usd_without_changing_token_band(self) -> None:
        started_at = db.iso(db.utcnow())
        tokens = {"inputTokens": 1_000_000, "outputTokens": 1_000_000, "cacheReadTokens": 0}
        self._insert_cost_run(tokens, started_at)

        over = metrics.budget_check(self.conn, agent="main", max_tokens=1_000, known_agents={"main"})
        under = metrics.budget_check(self.conn, agent="main", max_tokens=10_000_000, known_agents={"main"})

        self.assertTrue(over["over_budget"])
        self.assertEqual(over["band"], "over")
        self.assertFalse(under["over_budget"])
        self.assertEqual(over["est_usd"], under["est_usd"])
        self.assertAlmostEqual(over["est_usd"], round(
            metrics.usage_cost(tokens, basis=metrics.cost_basis(started_at))["usd"], 4
        ))


class ShareOnFailureTests(unittest.TestCase):
    """Item 6: transcript archiving is opt-in and kept only for failed runs."""

    def test_share_flag_is_default_off(self):
        from system.agentsctl import runner

        old = os.environ.pop("AGENTS_SHARE_ON_FAILURE", None)
        try:
            self.assertIsNone(runner.share_on_failure_path(Path("/tmp/out")))
        finally:
            if old is not None:
                os.environ["AGENTS_SHARE_ON_FAILURE"] = old

    def test_share_flag_enabled(self):
        from system.agentsctl import runner

        old = os.environ.get("AGENTS_SHARE_ON_FAILURE")
        os.environ["AGENTS_SHARE_ON_FAILURE"] = "on"
        try:
            path = runner.share_on_failure_path(Path("/tmp/out"))
            self.assertEqual(path, Path("/tmp/out/transcript.md"))
        finally:
            if old is None:
                os.environ.pop("AGENTS_SHARE_ON_FAILURE", None)
            else:
                os.environ["AGENTS_SHARE_ON_FAILURE"] = old

    def test_transcript_discarded_on_success_kept_on_failure(self):
        import tempfile

        from system.agentsctl import runner

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "transcript.md"
            path.write_text("x")
            runner.discard_share_on_success(path, 1)
            self.assertTrue(path.exists())
            runner.discard_share_on_success(path, 0)
            self.assertFalse(path.exists())
            runner.discard_share_on_success(path, 0)  # idempotent


class JournalDigestTests(OrgTestCase):
    def profile(self) -> Path:
        return self.home / "agents" / "main"

    def write_day(self, day: str, title: str, body: str) -> Path:
        path = self.profile() / "memory" / "journal" / f"{day}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"## {title}\n\n{body}\n", encoding="utf-8")
        return path

    def test_old_journal_searches_as_one_digest_entry(self) -> None:
        path = self.write_day("2020-01-02", "Deploy runbook", "Deployments run through Fly.io")
        before = path.read_bytes()

        results = memory.search(self.conn, self.home, self.profile(), "main", "deploy", digest_days=1)

        journals = [item for item in results if item.get("kind") == "journal"]
        self.assertEqual(len(journals), 1)
        self.assertEqual(journals[0]["key"], "journal.2020-01-02")
        self.assertIn("Fly.io", journals[0]["value"])
        self.assertEqual(path.read_bytes(), before)
        self.assertTrue((path.parent / "digests.json").is_file())

    def test_recent_journal_stays_raw(self) -> None:
        from datetime import timedelta

        day = (db.utcnow() - timedelta(days=1)).strftime("%Y-%m-%d")
        path = self.write_day(day, "Deploy runbook", "Deployments run through Fly.io")

        memory.search(self.conn, self.home, self.profile(), "main", "deploy", digest_days=7)

        self.assertFalse((path.parent / "digests.json").exists())

    def test_garden_digests_old_journals(self) -> None:
        path = self.write_day("2020-01-02", "Deploy runbook", "Deployments run through Fly.io")

        report = memory.garden(
            self.conn,
            self.home,
            {"main": self.profile()},
            journal_digest_days=7,
        )

        self.assertEqual(report["digested"], 1)
        self.assertTrue((path.parent / "digests.json").is_file())
        self.assertIn("Fly.io", path.read_text(encoding="utf-8"))

    def test_digest_rerun_does_not_duplicate_entries(self) -> None:
        import json

        first = self.write_day("2020-01-02", "Deploy runbook", "Deployments run through Fly.io")
        second = self.write_day("2020-01-03", "Rollback", "Rollback runs through Fly.io")
        before = {path: path.read_bytes() for path in (first, second)}
        profiles = {"main": self.profile()}

        first_report = memory.garden(self.conn, self.home, profiles, journal_digest_days=7)
        second_report = memory.garden(self.conn, self.home, profiles, journal_digest_days=7)

        self.assertEqual(first_report["digested"], 2)
        self.assertEqual(second_report["digested"], 0)
        cache = json.loads((first.parent / "digests.json").read_text(encoding="utf-8"))
        self.assertEqual(sorted(cache["entries"]), ["2020-01-02", "2020-01-03"])
        for path, raw in before.items():
            self.assertEqual(path.read_bytes(), raw)

    def test_digest_knob_defaults_off(self) -> None:
        path = self.write_day("2020-01-02", "Deploy runbook", "Deployments run through Fly.io")
        before = path.read_bytes()

        report = memory.garden(self.conn, self.home, {"main": self.profile()})

        self.assertEqual(report["journal_digest_days"], 0)
        self.assertEqual(report["digested"], 0)
        self.assertFalse((path.parent / "digests.json").exists())
        self.assertEqual(path.read_bytes(), before)

    def test_garden_rotates_a_digested_day_and_keeps_it_searchable(self) -> None:
        body = "Deployments run through Fly.io. " * 200
        path = self.write_day("2020-01-02", "Deploy runbook", body)
        profiles = {"main": self.profile()}

        report = memory.garden(
            self.conn, self.home, profiles, journal_digest_days=7, journal_rotate_days=30
        )

        gz = path.with_name(path.name + ".gz")
        self.assertEqual(report["digested"], 1)
        self.assertEqual(report["rotation"]["rotated"], 1)
        self.assertGreater(report["rotation"]["bytes_before"], report["rotation"]["bytes_after"])
        self.assertFalse(path.exists())
        self.assertTrue(gz.exists())

        # Digest search still finds the day, and a digest-off search reads the
        # gzip raw path rather than losing recall.
        for digest_days in (7, 0):
            results = memory.search(
                self.conn,
                self.home,
                self.profile(),
                "main",
                "deploy",
                digest_days=digest_days,
            )
            journals = [item for item in results if item.get("kind") == "journal"]
            self.assertTrue(journals)
            self.assertIn("Fly.io", journals[0]["value"])

        again = memory.garden(
            self.conn, self.home, profiles, journal_digest_days=7, journal_rotate_days=30
        )
        self.assertEqual(again["digested"], 0)
        self.assertEqual(again["rotation"]["rotated"], 0)

    def test_rotation_skips_undigested_and_recent_days(self) -> None:
        old = self.write_day("2020-01-02", "Deploy runbook", "Deployments run through Fly.io")
        today = self.write_day(
            db.utcnow().strftime("%Y-%m-%d"), "Current", "Today stays append-only"
        )

        report = memory.rotate_journals(self.home, self.profile(), "main", days=30)

        self.assertEqual(report["rotated"], 0)
        self.assertEqual(report["skipped_undigested"], 1)
        self.assertEqual(report["skipped_recent"], 1)
        self.assertTrue(old.exists())
        self.assertTrue(today.exists())
        self.assertFalse(old.with_name(old.name + ".gz").exists())

    def test_rotation_dry_run_reports_without_writing(self) -> None:
        path = self.write_day("2020-01-02", "Deploy runbook", "Deployments run through Fly.io")
        memory.digest_journals(self.home, self.profile(), "main", days=7)

        report = memory.rotate_journals(self.home, self.profile(), "main", days=30, dry_run=True)

        self.assertEqual(report["rotated"], 1)
        self.assertGreater(report["bytes_after"], 0)
        self.assertTrue(path.exists())
        self.assertFalse(path.with_name(path.name + ".gz").exists())

    def test_supervisor_garden_forwards_configured_digest_days(self) -> None:
        self.write_day("2020-01-02", "Deploy runbook", "Deployments run through Fly.io")
        self.org.memory = {"journal_digest_days": 7}
        supervisor = Supervisor(self.settings, self.org)
        conn = supervisor.bootstrap()
        try:
            report = supervisor._garden_if_due(conn)

            self.assertIsNotNone(report)
            self.assertEqual(report["journal_digest_days"], 7)
            self.assertGreaterEqual(report["digested"], 1)
            self.assertTrue((self.profile() / "memory" / "journal" / "digests.json").is_file())
            row = conn.execute(
                "SELECT detail_json FROM audit WHERE action = 'memory.garden' "
                "ORDER BY id DESC LIMIT 1"
            ).fetchone()
            self.assertEqual(json.loads(row["detail_json"])["journal_digest_days"], 7)
        finally:
            conn.close()
            supervisor.close()

    def test_supervisor_garden_surfaces_warnings_as_an_alert(self) -> None:
        shared = self.home / "shared" / "memory" / "facts.md"
        shared.parent.mkdir(parents=True, exist_ok=True)
        shared.write_bytes(b"x" * (memory.FACTS_WARN_BYTES + 1))
        supervisor = Supervisor(self.settings, self.org)
        conn = supervisor.bootstrap()
        try:
            with mock.patch.object(notifier, "alert_once") as alert:
                report = supervisor._garden_if_due(conn)

            self.assertTrue(report["warnings"])
            alert.assert_called_once()
            args, kwargs = alert.call_args
            self.assertIn("memory-warnings:facts_bytes", args[1])
            self.assertIn("memory garden warnings", args[2])
            self.assertIn(str(shared), args[3])
            self.assertIs(kwargs.get("conn"), conn)
        finally:
            conn.close()
            supervisor.close()


class SchemaVersionMigrationTests(unittest.TestCase):
    def test_fast_init_migrates_an_existing_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = db.connect(Path(tmp) / "old.sqlite")
            db.init_db(conn)
            conn.execute("ALTER TABLE schedules DROP COLUMN deferred_json")
            conn.execute(f"PRAGMA user_version = {db.SCHEMA_VERSION - 1}")
            db.init_db(conn, fast=True)
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(schedules)")}
            self.assertIn("deferred_json", columns)
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)


class AcceptanceCommandTests(unittest.TestCase):
    """SI-084: optional executed acceptance check."""

    def test_unset_adds_no_key_and_no_command(self):
        from system.agentsctl import acceptance
        from system.agentsctl.models import AgentResult

        self.assertIsNone(acceptance.command_from({}))
        self.assertIsNone(acceptance.command_from(None))
        self.assertIsNone(acceptance.command_from({"acceptance_command": "   "}))
        self.assertIsNone(acceptance.command_from({"acceptance_command": 7}))
        result = AgentResult(status="done", summary="ok")
        self.assertEqual(
            set(result.to_dict()),
            {"status", "summary", "artifacts", "questions", "next_actions", "memories"},
        )

    def test_command_from_refs(self):
        from system.agentsctl import acceptance

        self.assertEqual(
            acceptance.command_from({"acceptance_command": " pytest -q "}), "pytest -q"
        )

    def test_run_records_command_and_exit_code(self):
        from system.agentsctl import acceptance

        with tempfile.TemporaryDirectory() as tmp:
            ok = acceptance.run("true", tmp)
            self.assertEqual(ok["exit_code"], 0)
            self.assertEqual(ok["command"], "true")
            self.assertFalse(ok["timed_out"])
            record = acceptance.record(ok)
            self.assertEqual(record["command"], "true")
            self.assertEqual(record["exit_code"], 0)
            self.assertEqual(record["attempts"], 1)
            self.assertNotIn("first_exit_code", record)

            bad = acceptance.run("echo boom >&2; exit 3", tmp)
            self.assertEqual(bad["exit_code"], 3)
            self.assertIn("boom", bad["output_tail"])
            self.assertEqual(acceptance.record(bad)["exit_code"], 3)

    def test_feedback_prompt_names_command_exit_and_output(self):
        from system.agentsctl import acceptance

        text = acceptance.feedback_prompt(
            "pytest -q", {"exit_code": 2, "output_tail": "1 failed"}
        )
        self.assertIn("pytest -q", text)
        self.assertIn("exit code: 2", text)
        self.assertIn("1 failed", text)

    def test_record_keeps_retry_metadata(self):
        from system.agentsctl import acceptance

        record = acceptance.record(
            {
                "command": "make test",
                "exit_code": 0,
                "attempts": 2,
                "first_exit_code": 4,
                "duration_ms": 5,
                "timed_out": False,
            }
        )
        self.assertEqual(record["attempts"], 2)
        self.assertEqual(record["first_exit_code"], 4)

    def test_result_payload_carries_acceptance_only_when_set(self):
        from system.agentsctl.models import AgentResult

        result = AgentResult(status="done", summary="ok")
        result.acceptance = {
            "command": "make test",
            "exit_code": 0,
            "attempts": 1,
            "duration_ms": 3,
            "timed_out": False,
        }
        self.assertEqual(result.to_dict()["acceptance"], result.acceptance)


class DeviationGuardTests(unittest.TestCase):
    """D1: a delegating run that ends done with no next_actions is a deviation."""

    def _message(self, **overrides):
        payload = {
            "id": "msg_deviation",
            "subject": "decompose the work",
            "project": None,
            "root_id": "msg_deviation",
            "type": "report",
            "body": "",
            "refs_json": "{}",
        }
        payload.update(overrides)
        return payload

    def _agent(self, *, delegates=True, role="Work decomposition", name="triage"):
        return types.SimpleNamespace(name=name, delegates=delegates, role=role)

    def _triggers(self, result, message, agent):
        from agentsctl import deviation

        return [item.trigger for item in deviation.evaluate(result, message, agent=agent)]

    def test_done_with_empty_next_actions_is_a_deviation(self) -> None:
        # D1 is scoped to task/project/steer (run_17957117237649de91c), so the
        # assignment — not the default report shape — is what a delegating run
        # must dispatch.
        triggers = self._triggers(
            runner.AgentResult.from_dict({"status": "done", "summary": "planned", "next_actions": []}),
            self._message(type="task"),
            self._agent(),
        )
        self.assertIn("D1", triggers)

    def test_done_with_next_actions_is_not_a_deviation(self) -> None:
        result = runner.AgentResult.from_dict(
            {"status": "done", "summary": "delegated", "next_actions": [
                {"to": "ops", "type": "task", "subject": "S1", "body": "b"}
            ]}
        )
        self.assertEqual(self._triggers(result, self._message(), self._agent()), [])

    def test_done_with_no_contract_promise_is_not_a_deviation(self) -> None:
        result = runner.AgentResult.from_dict({"status": "done", "summary": "reported"})
        self.assertEqual(
            self._triggers(
                result,
                self._message(),
                self._agent(delegates=False, role="Org infrastructure engineer", name="ops"),
            ),
            [],
        )

    def test_non_done_status_is_not_a_deviation(self) -> None:
        result = runner.AgentResult.from_dict({"status": "failed", "summary": "?"})
        self.assertEqual(self._triggers(result, self._message(), self._agent()), [])


class SqliteBusyRetryTest(OrgTestCase):
    """A held write lock must not kill a run (regression: msg_17956663070540e6d8b)."""

    def setUp(self) -> None:
        super().setUp()
        db.BUSY_RETRY_COUNT = 0

    def _hold_write_lock(self):
        holder = sqlite3.connect(
            str(self.settings.db_path), timeout=5, isolation_level=None, check_same_thread=False
        )
        holder.execute("PRAGMA busy_timeout=5000")
        holder.execute("BEGIN IMMEDIATE")
        holder.execute("INSERT INTO audit(ts, actor, action) VALUES ('t', 'holder', 'lock')")
        return holder

    def test_transient_lock_is_retried_and_write_lands(self) -> None:
        holder = self._hold_write_lock()
        conn = db.connect(self.settings.db_path, timeout=0.05)
        timer = threading.Timer(0.5, holder.rollback)
        timer.start()
        try:
            conn.execute("INSERT INTO audit(ts, actor, action) VALUES ('t', 'writer', 'after-lock')")
            conn.commit()
        finally:
            timer.cancel()
            holder.close()
            conn.close()
        self.assertGreater(db.BUSY_RETRY_COUNT, 0)
        rows = self.conn.execute("SELECT actor FROM audit WHERE action = 'after-lock'").fetchall()
        self.assertEqual([row[0] for row in rows], ["writer"])

    def test_stuck_lock_still_fails_after_bounded_retries(self) -> None:
        original = db.BUSY_RETRY_SECONDS
        db.BUSY_RETRY_SECONDS = 0.3
        holder = self._hold_write_lock()
        conn = db.connect(self.settings.db_path, timeout=0.05)
        try:
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute("INSERT INTO audit(ts, actor, action) VALUES ('t', 'writer', 'never')")
        finally:
            db.BUSY_RETRY_SECONDS = original
            holder.rollback()
            holder.close()
            conn.close()


class ProviderOverrideTests(unittest.TestCase):
    """Per-agent BYOK lane: off by default, applied only to the named agent."""

    ORG = Path(__file__).resolve().parents[2] / "system" / "config" / "org.json"
    GLOBAL = {
        "COPILOT_PROVIDER_TYPE": "anthropic",
        "COPILOT_PROVIDER_BASE_URL": "https://api.deepseek.com/anthropic",
        "COPILOT_PROVIDER_API_KEY": "global-key",
        "COPILOT_MODEL": "deepseek-flash",
        "COPILOT_PROVIDER_MAX_PROMPT_TOKENS": "840000",
        "COPILOT_PROVIDER_MAX_OUTPUT_TOKENS": "384000",
    }
    LANE = {
        "type": "openai",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "model": "gemini-2.5-flash",
        "api_key_env": "GEMINI_API_KEY",
    }

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.raw = json.loads(self.ORG.read_text(encoding="utf-8"))
        self.no_lane = mock.patch.dict(os.environ, {"GEMINI_API_KEY": ""})
        self.no_lane.start()
        self.addCleanup(self.no_lane.stop)
        self.addCleanup(self._tmp.cleanup)

    def load(
        self,
        provider=None,
        *,
        with_block: bool = False,
        file_env=None,
        allow=("scout",),
        lanes=None,
    ) -> tuple[Org, Settings]:
        data = json.loads(json.dumps(self.raw))
        agent = data["agents"]["scout"]
        agent.pop("provider", None)
        if with_block:
            agent["provider"] = provider if provider is not None else {}
        if lanes is not None:
            data["provider_lanes"] = lanes
        elif provider:
            # A non-empty block needs an explicit consent allowlist entry.
            data["provider_lanes"] = {"allow": list(allow)}
        path = self.tmp / "org.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        env = dict(self.GLOBAL) if file_env is None else dict(file_env)
        settings = Settings(home=self.tmp, file_env=env, env={})
        return Org.load(path), settings

    def env_for(self, org: Org, settings: Settings, name: str) -> dict[str, str]:
        return runner.run_env(settings, org.agents[name], self.tmp / "agents" / name)

    def model_for(self, settings: Settings, agent) -> str:
        argv = runner.build_argv(
            settings=settings,
            agent=agent,
            project=None,
            message={"id": "msg_1", "subject": "hi", "to": agent.name, "project": None},
            profile_dir=self.tmp / "agents" / agent.name,
            out_dir=self.tmp / "runtime" / "out" / "run_1",
            session_id="s",
            resume=False,
            sandbox=False,
        )
        return argv[argv.index("--model") + 1] if "--model" in argv else None

    def test_absent_or_empty_override_leaves_env_untouched(self) -> None:
        plain, settings = self.load()
        empty, _ = self.load({}, with_block=True)
        for name in ("main", "scout", "ops"):
            reference = self.env_for(plain, settings, name)
            self.assertEqual(reference["COPILOT_PROVIDER_TYPE"], "anthropic")
            self.assertEqual(reference["COPILOT_MODEL"], "deepseek-flash")
            self.assertEqual(self.env_for(empty, settings, name), reference, name)
            # Per-agent identity vars are the only difference between two agents.
            per_agent = ("AGENTS_AGENT", "COPILOT_CUSTOM_INSTRUCTIONS_DIRS")
            stripped = {k: v for k, v in reference.items() if k not in per_agent}
            main_only = {
                k: v for k, v in self.env_for(plain, settings, "main").items() if k not in per_agent
            }
            self.assertEqual(stripped, main_only, name)

    def test_override_applies_to_scout_only(self) -> None:
        org, settings = self.load(dict(self.LANE), with_block=True)
        settings.file_env["GEMINI_API_KEY"] = "test-key"
        scout = self.env_for(org, settings, "scout")
        self.assertEqual(scout["COPILOT_PROVIDER_TYPE"], "openai")
        self.assertEqual(scout["COPILOT_PROVIDER_BASE_URL"], self.LANE["base_url"])
        self.assertEqual(scout["COPILOT_PROVIDER_API_KEY"], "test-key")
        self.assertEqual(scout["COPILOT_MODEL"], "gemini-2.5-flash")
        # DeepSeek token caps must not leak into the lane.
        self.assertNotIn("COPILOT_PROVIDER_MAX_PROMPT_TOKENS", scout)
        self.assertNotIn("COPILOT_PROVIDER_MAX_OUTPUT_TOKENS", scout)
        self.assertEqual(self.model_for(settings, org.agents["scout"]), "gemini-2.5-flash")
        for name in ("main", "ops"):
            env = self.env_for(org, settings, name)
            self.assertEqual(env["COPILOT_PROVIDER_TYPE"], "anthropic", name)
            self.assertEqual(env["COPILOT_PROVIDER_API_KEY"], "global-key", name)
            self.assertEqual(env["COPILOT_PROVIDER_MAX_OUTPUT_TOKENS"], "384000", name)
            # No override means no --model: the child reads COPILOT_MODEL.
            self.assertIsNone(self.model_for(settings, org.agents[name]), name)

    def test_missing_key_keeps_the_default_provider(self) -> None:
        org, settings = self.load(dict(self.LANE), with_block=True)
        reference, _ = self.load()
        env = self.env_for(org, settings, "scout")
        self.assertEqual(env["COPILOT_PROVIDER_TYPE"], "anthropic")
        self.assertEqual(env["COPILOT_MODEL"], "deepseek-flash")
        self.assertEqual(env, self.env_for(reference, settings, "scout"))
        self.assertIsNone(self.model_for(settings, org.agents["scout"]))

    def test_lane_config_is_validated_loudly(self) -> None:
        self.load({"type": "openai", "base_url": "https://x", "model": "m", "api_key_env": "K"}, with_block=True)
        with self.assertRaisesRegex(ConfigError, "missing"):
            self.load({"type": "openai", "model": "m", "api_key_env": "K"}, with_block=True)
        with self.assertRaisesRegex(ConfigError, "unknown keys"):
            self.load({**self.LANE, "apiKeyEnv": "K"}, with_block=True)

    def test_token_only_block_is_not_silently_dropped(self) -> None:
        # A partial block fails loudly; token caps alone are still a partial block.
        with self.assertRaisesRegex(ConfigError, "missing"):
            self.load({"max_output_tokens": 1024}, with_block=True)
        with self.assertRaisesRegex(ConfigError, "negative"):
            self.load({**self.LANE, "max_prompt_tokens": -1}, with_block=True)
        with self.assertRaisesRegex(ConfigError, "negative"):
            self.load({**self.LANE, "max_output_tokens": -1}, with_block=True)

    def test_provider_block_requires_an_allowlist_entry(self) -> None:
        # Consent boundary: a real block on an agent that is not enrolled is a
        # config error, not a silently live lane.
        with self.assertRaisesRegex(ConfigError, "provider is not allowed"):
            self.load(dict(self.LANE), with_block=True, allow=())
        # An empty block is off, not a lane, so scout's documented switch
        # still loads without an allowlist entry.
        org, _ = self.load({}, with_block=True, allow=())
        self.assertIsNone(org.agents["scout"].provider)
        # Enrolled agent: the block loads.
        enrolled, _ = self.load(dict(self.LANE), with_block=True, allow=("scout",))
        self.assertIsNotNone(enrolled.agents["scout"].provider)
        self.assertEqual(enrolled.provider_lanes["allow"], ["scout"])

    def test_provider_lane_allowlist_is_validated(self) -> None:
        with self.assertRaisesRegex(ConfigError, "not a configured agent"):
            self.load(dict(self.LANE), with_block=True, allow=("ghost",))
        with self.assertRaisesRegex(ConfigError, "unknown keys"):
            self.load(
                dict(self.LANE),
                with_block=True,
                allow=(),
                lanes={"allow": [], "enabled": True},
            )
        with self.assertRaisesRegex(ConfigError, "'provider_lanes' must be an object"):
            self.load(dict(self.LANE), with_block=True, allow=(), lanes=["scout"])
        # A falsy non-object must fail too, not fall back to "no allowlist".
        with self.assertRaisesRegex(ConfigError, "'provider_lanes' must be an object"):
            self.load(dict(self.LANE), with_block=True, allow=(), lanes=[])

    def test_shipped_config_enrolls_no_agent(self) -> None:
        # The consent decision is recorded in the source of truth: the
        # allowlist is empty and scout's block is empty (off).
        org = Org.load(self.ORG)
        self.assertEqual(org.provider_lanes, {"allow": []})
        self.assertIsNone(org.agents["scout"].provider)

    def test_key_in_copilot_env_enables_the_lane(self) -> None:
        # The key may live in copilot.env rather than the supervisor's environ.
        org, settings = self.load(
            dict(self.LANE),
            with_block=True,
            file_env={**self.GLOBAL, "GEMINI_API_KEY": "copilot-env-key"},
        )
        env = self.env_for(org, settings, "scout")
        self.assertEqual(env["COPILOT_PROVIDER_TYPE"], "openai")
        self.assertEqual(env["COPILOT_PROVIDER_API_KEY"], "copilot-env-key")
        self.assertEqual(env["COPILOT_MODEL"], "gemini-2.5-flash")

    def test_blank_key_counts_as_off(self) -> None:
        for blank in ("", "   "):
            org, settings = self.load(
                dict(self.LANE),
                with_block=True,
                file_env={**self.GLOBAL, "GEMINI_API_KEY": blank},
            )
            env = self.env_for(org, settings, "scout")
            self.assertEqual(env["COPILOT_PROVIDER_TYPE"], "anthropic", repr(blank))
            self.assertEqual(env["COPILOT_MODEL"], "deepseek-flash", repr(blank))

    def test_build_acp_argv_carries_the_lane_model(self) -> None:
        org, settings = self.load(
            dict(self.LANE),
            with_block=True,
            file_env={**self.GLOBAL, "GEMINI_API_KEY": "k"},
        )
        argv = runner.build_acp_argv(
            settings=settings,
            agent=org.agents["scout"],
            project=None,
            profile_dir=self.tmp / "agents" / "scout",
            out_dir=self.tmp / "runtime" / "out" / "acp" / "scout",
        )
        self.assertEqual(argv[argv.index("--model") + 1], "gemini-2.5-flash")

        plain, plain_settings = self.load()
        plain_argv = runner.build_acp_argv(
            settings=plain_settings,
            agent=plain.agents["scout"],
            project=None,
            profile_dir=self.tmp / "agents" / "scout",
            out_dir=self.tmp / "runtime" / "out" / "acp" / "scout",
        )
        # Off-lane scout has no explicit model; the child reads COPILOT_MODEL.
        self.assertNotIn("--model", plain_argv)


class OpenScaleLimitWindowTests(unittest.TestCase):
    """The OpenScale seed must fit the documented prompt + max_tokens window."""

    WINDOW = 1048568

    def test_seed_keeps_prompt_plus_output_inside_the_window(self) -> None:
        # OpenScale counts one request as prompt + max_tokens <= 1,048,568
        # (openscale.so/docs/models.md): 840,000 + 384,000 is refused as
        # context_length_exceeded, while 664,568 + 384,000 fills the window.
        prompt = providers.OPENSCALE_SEED["max_prompt_tokens"]
        output = providers.OPENSCALE_SEED["max_output_tokens"]
        self.assertEqual((prompt, output), (664568, 384000))
        self.assertEqual(prompt + output, self.WINDOW)

    def test_activation_writes_both_limits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            env_file = home / "copilot.env"
            env_file.write_text(
                "COPILOT_PROVIDER_TYPE=anthropic\nCOPILOT_MODEL=deepseek-flash\n",
                encoding="utf-8",
            )
            settings = Settings(
                home=home,
                file_env={},
                env={"AGENTS_PROVIDER_STATE_DIR": str(Path(tmp) / "state")},
            )
            settings.ensure_dirs()
            seed = providers.OPENSCALE_SEED
            providers.save_service(
                settings,
                {
                    "name": seed["name"],
                    "provider_type": seed["provider_type"],
                    "base_url": seed["base_url"],
                    "model": seed["model"],
                    "max_prompt_tokens": seed["max_prompt_tokens"],
                    "max_output_tokens": seed["max_output_tokens"],
                    "api_key": "test-openscale-key",
                },
                "openscale-unlimited",
            )
            result = providers.activate(settings, {"service_id": "openscale-unlimited"})
            self.assertEqual(result["effective"]["max_prompt_tokens"], 664568)
            self.assertEqual(result["effective"]["max_output_tokens"], 384000)
            values = {}
            for line in env_file.read_text(encoding="utf-8").splitlines():
                if "=" in line and not line.lstrip().startswith("#"):
                    key, value = line.split("=", 1)
                    values[key] = value
            self.assertEqual(values["COPILOT_PROVIDER_MAX_PROMPT_TOKENS"], "664568")
            self.assertEqual(values["COPILOT_PROVIDER_MAX_OUTPUT_TOKENS"], "384000")
            # A store that already holds the raised limits keeps them through
            # activation instead of resetting to the seed.
            store = json.loads((Path(tmp) / "state" / "providers.json").read_text())
            service = next(
                item for item in store["services"] if item["id"] == "openscale-unlimited"
            )
            self.assertEqual(
                (service["max_prompt_tokens"], service["max_output_tokens"]),
                (664568, 384000),
            )


class ProviderFallbackModelTests(OrgTestCase):
    """SI-194: opt-in fallback model chain on provider overload/server errors."""

    ORG = Path(__file__).resolve().parents[2] / "system" / "config" / "org.json"

    def _org(self, *, agent_fallback=None, org_fallback=None, model="primary-model"):
        agent = AgentConfig(
            name="main",
            role="Chief of Staff",
            model=model,
            fallback_models=list(agent_fallback or []),
        )
        return Org(
            agents={"main": agent},
            projects={},
            schedules=[],
            defaults={},
            source=self.home / "system" / "config" / "org.json",
            fallback_models=list(org_fallback or []),
        )

    def _run(self, org, specs, *, message_id=None):
        message_id = message_id or self.enqueue()
        inbox.claim(self.conn, "main", 600)
        message = self.message_row(message_id)
        calls: list[dict] = []

        def fake_execute(**kwargs):
            index = len(calls)
            spec = specs[index] if index < len(specs) else specs[-1]
            calls.append(kwargs)
            kwargs["usage_path"].write_text(json.dumps(spec.get("usage") or {}), encoding="utf-8")
            kwargs["transcript_path"].write_text("", encoding="utf-8")
            kwargs["log_path"].write_text(spec.get("log", ""), encoding="utf-8")
            result = spec.get("result")
            if result is not None:
                kwargs["result_path"].write_text(
                    json.dumps(result.to_dict()), encoding="utf-8"
                )
            event = spec.get("event")
            if event is not None:
                self.conn.execute(
                    "INSERT INTO events(run_id, seq, ts, type, payload) VALUES (?, ?, ?, ?, ?)",
                    (
                        kwargs["run_id"],
                        index + 1,
                        db.iso(),
                        event["type"],
                        json.dumps(event),
                    ),
                )
                self.conn.commit()
            return spec["execution"]

        with mock.patch.object(runner, "_execute_job", side_effect=fake_execute), mock.patch.object(
            runner, "_journal"
        ), mock.patch.object(runner, "_persist_memories"), mock.patch.object(
            runner, "_enqueue_actions"
        ):
            outcome = runner.run_message(
                conn=self.conn,
                settings=self.settings,
                org=org,
                message=message,
                mailbox=self.mailbox,
            )
        return outcome, calls, message_id

    @staticmethod
    def _model(argv: list[str]):
        return argv[argv.index("--model") + 1] if "--model" in argv else None

    def _provider_failure(self, message="provider overloaded: temporarily at capacity 529"):
        return {
            "execution": runner.ExecResult(
                exit_code=1,
                last_text="",
                usage={"modelMetrics": {"primary-model": {"usage": {"inputTokens": 10}}}},
                timed_out=False,
                error="copilot exited with code 1: [agentsctl] stdout mirror truncated",
            ),
            "result": AgentResult(status="failed", summary="primary boom"),
            "event": {
                "type": "session.error",
                "data": {"message": message, "statusCode": 529},
            },
        }

    def _success(self, summary="fallback ok", model="fallback-model"):
        return {
            "execution": runner.ExecResult(
                exit_code=0,
                last_text="",
                usage={"modelMetrics": {model: {"usage": {"inputTokens": 20}}}},
                timed_out=False,
                error=None,
            ),
            "result": AgentResult(status="done", summary=summary),
        }

    def test_provider_failure_runs_once_on_fallback_and_records_audit_and_trace(self):
        org = self._org(agent_fallback=["fallback-model"])
        outcome, calls, message_id = self._run(
            org, [self._provider_failure(), self._success()]
        )
        self.assertEqual(outcome.status, "done")
        self.assertEqual(len(calls), 2)
        self.assertEqual(self._model(calls[0]["argv"]), "primary-model")
        self.assertEqual(self._model(calls[1]["argv"]), "fallback-model")
        self.assertEqual(calls[0]["prompt"], calls[1]["prompt"])
        self.assertEqual(
            metrics.classify_error("provider overloaded: temporarily at capacity 529"),
            "provider",
        )
        audit_rows = self.conn.execute(
            "SELECT target, detail_json FROM audit WHERE action = 'run.model_fallback'"
        ).fetchall()
        self.assertEqual(len(audit_rows), 1)
        detail = json.loads(audit_rows[0]["detail_json"])
        self.assertEqual(detail["failed_model"], "primary-model")
        self.assertEqual(detail["model"], "fallback-model")
        self.assertIn("overload", detail["reason"])
        self.assertIsInstance(detail["duration_ms"], int)
        self.assertGreaterEqual(detail["duration_ms"], 0)
        traces = runner.trace_store.read_trace(self.settings.runtime_dir, outcome.run_id)
        fallback_lines = [
            entry for entry in traces if entry.get("step") == "run.model_fallback"
        ]
        self.assertEqual(len(fallback_lines), 1)
        self.assertEqual(fallback_lines[0]["failed_model"], "primary-model")
        self.assertEqual(fallback_lines[0]["model"], "fallback-model")
        tokens = json.loads(
            self.conn.execute(
                "SELECT tokens_json FROM runs WHERE id = ?", (outcome.run_id,)
            ).fetchone()["tokens_json"]
        )
        self.assertEqual(tokens["model_fallback"]["to"], "fallback-model")

    def test_successful_primary_never_uses_the_chain(self):
        org = self._org(agent_fallback=["fallback-model"])
        outcome, calls, _ = self._run(
            org, [self._success(summary="primary ok", model="primary-model")]
        )
        self.assertEqual(outcome.status, "done")
        self.assertEqual(len(calls), 1)
        self.assertEqual(self._model(calls[0]["argv"]), "primary-model")
        count = self.conn.execute(
            "SELECT COUNT(*) AS n FROM audit WHERE action = 'run.model_fallback'"
        ).fetchone()["n"]
        self.assertEqual(count, 0)
        traces = runner.trace_store.read_trace(self.settings.runtime_dir, outcome.run_id)
        self.assertFalse(any(entry.get("step") == "run.model_fallback" for entry in traces))

    def test_rate_limit_auth_and_transport_errors_do_not_switch(self):
        cases = [
            "provider overloaded: rate limit exceeded (429)",
            "provider overloaded: 401 unauthorized invalid api key",
            "provider overloaded: error sending request connection reset",
        ]
        for index, failure_text in enumerate(cases):
            with self.subTest(failure=failure_text):
                org = self._org(agent_fallback=["fallback-model"])
                outcome, calls, _ = self._run(
                    org,
                    [self._provider_failure(message=failure_text)],
                    message_id=self.enqueue(subject=f"no fallback {index}"),
                )
                self.assertEqual(outcome.status, "failed")
                self.assertEqual(len(calls), 1)
                self.assertEqual(self._model(calls[0]["argv"]), "primary-model")
                count = self.conn.execute(
                    "SELECT COUNT(*) AS n FROM audit WHERE action = 'run.model_fallback'"
                ).fetchone()["n"]
                self.assertEqual(count, 0)

    def test_fallback_failure_preserves_failed_outcome_with_both_models_named(self):
        org = self._org(agent_fallback=["fallback-model"])
        fallback_failure = {
            "execution": runner.ExecResult(
                exit_code=1,
                last_text="",
                usage={},
                timed_out=False,
                error="copilot exited with code 1: status 503 service unavailable",
            ),
            "result": AgentResult(status="failed", summary="fallback boom"),
        }
        outcome, calls, _ = self._run(
            org, [self._provider_failure(), fallback_failure]
        )
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(len(calls), 2)
        stored = self.conn.execute(
            "SELECT error, result_json FROM runs WHERE id = ?", (outcome.run_id,)
        ).fetchone()
        self.assertIn("primary-model", stored["error"])
        self.assertIn("fallback-model", stored["error"])
        self.assertIn("primary-model", outcome.result.summary)
        self.assertIn("fallback-model", outcome.result.summary)
        detail = json.loads(
            self.conn.execute(
                "SELECT detail_json FROM audit WHERE action = 'run.model_fallback'"
            ).fetchone()["detail_json"]
        )
        self.assertEqual(detail["failed_model"], "primary-model")
        self.assertEqual(detail["model"], "fallback-model")

    def test_no_configured_chain_keeps_primary_only_behavior(self):
        org = self._org()
        outcome, calls, _ = self._run(org, [self._provider_failure()])
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(len(calls), 1)
        self.assertEqual(self._model(calls[0]["argv"]), "primary-model")
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) AS n FROM audit WHERE action = 'run.model_fallback'"
            ).fetchone()["n"],
            0,
        )
        stored = self.conn.execute(
            "SELECT error FROM runs WHERE id = ?", (outcome.run_id,)
        ).fetchone()["error"]
        self.assertNotIn("model fallback failed", stored)

    def test_org_chain_is_inherited_and_walked_once_in_order(self):
        org = self._org(org_fallback=["mid-model", "last-model"])
        fb1_failure = {
            "execution": runner.ExecResult(
                exit_code=1,
                last_text="",
                usage={},
                timed_out=False,
                error="copilot exited with code 1: 503 service unavailable",
            ),
            "result": AgentResult(status="failed", summary="mid boom"),
            "event": {
                "type": "session.error",
                "data": {"message": "server error 503", "statusCode": 503},
            },
        }
        outcome, calls, _ = self._run(
            org,
            [
                self._provider_failure(),
                fb1_failure,
                self._success(summary="last ok", model="last-model"),
            ],
        )
        self.assertEqual(outcome.status, "done")
        self.assertEqual(
            [self._model(call["argv"]) for call in calls],
            ["primary-model", "mid-model", "last-model"],
        )
        details = [
            json.loads(row["detail_json"])
            for row in self.conn.execute(
                "SELECT detail_json FROM audit WHERE action = 'run.model_fallback'"
                " ORDER BY rowid"
            )
        ]
        self.assertEqual(
            [(item["failed_model"], item["model"]) for item in details],
            [("primary-model", "mid-model"), ("mid-model", "last-model")],
        )

    def test_per_agent_chain_overrides_org_chain(self):
        org = self._org(
            agent_fallback=["agent-model"], org_fallback=["org-model"]
        )
        outcome, calls, _ = self._run(org, [self._provider_failure(), self._success()])
        self.assertEqual(outcome.status, "done")
        self.assertEqual(
            [self._model(call["argv"]) for call in calls],
            ["primary-model", "agent-model"],
        )

    def test_fallback_chain_is_validated_at_load_time(self):
        def load(extra_agent=None, org_extra=None):
            data = {
                "agents": {"main": {"role": "Chief of Staff", **(extra_agent or {})}},
                "projects": {},
                "schedules": [],
                **(org_extra or {}),
            }
            path = self.home / "org.json"
            path.write_text(json.dumps(data), encoding="utf-8")
            return Org.load(path)

        loaded = load(
            {"fallback_models": ["m1", "m2", "m3"]},
            {"fallback_models": ["o1"]},
        )
        self.assertEqual(loaded.agents["main"].fallback_models, ["m1", "m2", "m3"])
        self.assertEqual(loaded.fallback_models, ["o1"])
        with self.assertRaisesRegex(ConfigError, "at most 3"):
            load({"fallback_models": ["m1", "m2", "m3", "m4"]})
        with self.assertRaisesRegex(ConfigError, "at most 3"):
            load(org_extra={"fallback_models": ["o1", "o2", "o3", "o4"]})
        with self.assertRaisesRegex(ConfigError, "list of model names"):
            load({"fallback_models": "m1"})
        with self.assertRaisesRegex(ConfigError, "list of model names"):
            load({"fallback_models": [1]})
        with self.assertRaisesRegex(ConfigError, "duplicate"):
            load({"fallback_models": ["m1", "m1"]})
        shipped = Org.load(self.ORG)
        self.assertEqual(shipped.fallback_models, [])
        self.assertTrue(all(not agent.fallback_models for agent in shipped.agents.values()))


class GatedChainCascadeTests(OrgTestCase):
    """SI-196: recursive deadlock walk and bounded retry-root."""

    def write_org(self) -> None:
        config_dir = self.home / "system" / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "org.json").write_text(
            json.dumps(
                {
                    "agents": {
                        "main": {"role": "Chief"},
                        "ops": {"role": "Infra"},
                    },
                    "projects": {},
                    "schedules": [],
                }
            ),
            encoding="utf-8",
        )

    def step(self, subject: str, state: str | None = None, depends_on: list[str] | None = None) -> str:
        payload = {
            "to": "ops",
            "from": "main",
            "type": "task",
            "subject": subject,
            "body": "work",
        }
        if depends_on:
            payload["refs"] = {
                "depends_on": depends_on,
                "gate_deadline": "auto:+12h",
            }
        message_id = inbox.enqueue(
            self.conn, Envelope.from_dict(payload), self.mailbox, ["ops"]
        )
        if state is not None:
            inbox.set_state(
                self.conn, message_id, state, reason=f"fixture {state}", actor="test"
            )
        return message_id

    def chain(self, tail_state: str = "dead") -> tuple[str, str, str]:
        root = self.step("root work", state=tail_state)
        middle = self.step("middle work", depends_on=[f"msg:{root}"])
        head = self.step("head work", depends_on=[f"msg:{middle}"])
        return head, middle, root

    def doctor(self, **extra) -> tuple[int, dict]:
        args = argparse.Namespace(
            home=str(self.home), work_command="doctor", json=True, **extra
        )
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = cli.cmd_work(args)
        return code, json.loads(buffer.getvalue())

    def has_work(self) -> tuple[int, dict]:
        args = argparse.Namespace(
            home=str(self.home), work_command="has-work", json=True
        )
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = cli.cmd_work(args)
        return code, json.loads(buffer.getvalue())

    def retry_root(self, message_id: str) -> tuple[int, dict | None, str]:
        args = argparse.Namespace(
            home=str(self.home),
            work_command="retry-root",
            id=message_id,
            json=True,
        )
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = cli.cmd_work(args)
        payload = json.loads(stdout.getvalue()) if stdout.getvalue().strip() else None
        return code, payload, stderr.getvalue()

    def audit_rows(self, action: str = "work.retry_root") -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM audit WHERE action = ? ORDER BY id", (action,)
        ).fetchall()

    def test_work_doctor_reports_recursive_chain_all_rows_and_root(self) -> None:
        self.write_org()
        head, middle, root = self.chain("dead")

        code, payload = self.doctor()
        self.assertEqual(code, 1)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["count"], 2)
        self.assertEqual({item["id"] for item in payload["stranded"]}, {head, middle})
        self.assertEqual(len(payload["chains"]), 1)
        chain = payload["chains"][0]
        self.assertEqual(chain["root"], root)
        self.assertEqual(chain["root_state"], "dead")
        self.assertIn("dead", chain["root_reason"])
        self.assertEqual(chain["descendants"], [middle, head])
        self.assertEqual(chain["descendant_count"], 2)
        self.assertEqual({row["id"] for row in chain["rows"]}, {head, middle, root})
        self.assertEqual({row["id"] for row in payload["rows"]}, {head, middle, root})
        root_row = next(row for row in chain["rows"] if row["id"] == root)
        self.assertEqual(root_row["state"], "dead")
        self.assertIn("dead", root_row["reason"])

        head_item = next(item for item in payload["stranded"] if item["id"] == head)
        self.assertEqual(head_item["root"], root)
        self.assertEqual(head_item["chain"], [head, middle, root])
        self.assertEqual(head_item["blocker_ids"], [f"msg:{middle}"])
        self.assertIn("dead", head_item["root_reason"])
        middle_item = next(item for item in payload["stranded"] if item["id"] == middle)
        self.assertEqual(middle_item["root"], root)
        self.assertEqual(middle_item["blocker_ids"], [f"msg:{root}"])

        code, has = self.has_work()
        self.assertEqual(code, 0)
        self.assertTrue(has["work"])
        self.assertEqual(has["states"]["queued"], 0)
        self.assertEqual(has["stranded_count"], 2)
        self.assertEqual(has["chains"][0]["root"], root)
        self.assertEqual(has["chains"][0]["descendant_count"], 2)

    def test_work_doctor_orders_same_millisecond_descendants_by_creation(self) -> None:
        # Ids carry a millisecond clock plus random hex, so messages created in
        # the same millisecond sort randomly by id; the chain must follow
        # insertion (rowid) order.
        self.write_org()
        ids = iter([
            "msg_0000000000013aaaaa",
            "msg_0000000000012aaaaa",
            "msg_0000000000011aaaaa",
        ])
        real_new_id = db.new_id

        def fake_new_id(prefix: str) -> str:
            return next(ids) if prefix == "msg" else real_new_id(prefix)

        with mock.patch.object(db, "new_id", side_effect=fake_new_id):
            head, middle, root = self.chain("dead")
        code, payload = self.doctor()
        self.assertEqual(code, 1)
        chain = payload["chains"][0]
        self.assertEqual(chain["root"], root)
        self.assertEqual(chain["descendants"], [middle, head])

    def test_healthy_chain_is_unchanged(self) -> None:
        self.write_org()
        tail = self.step("tail work")
        middle = self.step("middle work", depends_on=[f"msg:{tail}"])
        head = self.step("head work", depends_on=[f"msg:{middle}"])

        self.assertEqual(gates.deadlocked(self.conn), [])
        self.assertEqual(gates.deadlocked_chains(self.conn), [])
        code, payload = self.doctor()
        self.assertEqual(code, 0)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["count"], 0)
        self.assertEqual(payload["chains"], [])
        self.assertEqual(payload["rows"], [])
        code, has = self.has_work()
        self.assertEqual(code, 0)
        self.assertEqual(has["states"]["queued"], 3)
        self.assertEqual(has["stranded_count"], 0)
        self.assertEqual(has["attention"], 3)
        self.assertEqual(
            self.message_row(head)["state"], "queued"
        )
        self.assertEqual(self.message_row(middle)["state"], "queued")
        self.assertEqual(self.message_row(tail)["state"], "queued")

    def test_work_retry_root_requeues_only_the_root_once_and_audits(self) -> None:
        self.write_org()
        head, middle, root = self.chain("dead")
        self.conn.execute(
            "UPDATE messages SET attempts = 2, max_attempts = 2 WHERE id = ?", (root,)
        )

        code, payload, _ = self.retry_root(root)
        self.assertEqual(code, 0)
        self.assertEqual(payload["id"], root)
        self.assertEqual(payload["root"], root)
        self.assertEqual(payload["from_state"], "dead")
        self.assertEqual(payload["state"], "queued")
        self.assertEqual(payload["descendant_count"], 2)
        self.assertEqual(set(payload["descendants"]), {head, middle})

        root_row = self.message_row(root)
        self.assertEqual(root_row["state"], "queued")
        self.assertEqual(root_row["attempts"], 0)
        self.assertEqual(self.message_row(head)["state"], "queued")
        self.assertEqual(self.message_row(middle)["state"], "queued")
        self.assertEqual(gates.deadlocked(self.conn), [])

        audit = self.audit_rows()
        self.assertEqual(len(audit), 1)
        self.assertEqual(audit[0]["actor"], "cli")
        self.assertEqual(audit[0]["target"], root)
        detail = json.loads(audit[0]["detail_json"])
        self.assertEqual(detail["root"], root)
        self.assertEqual(detail["from_state"], "dead")
        self.assertEqual(detail["attempts"], 2)
        self.assertEqual(detail["descendant_count"], 2)
        self.assertEqual(set(detail["descendants"]), {head, middle})
        requeued = [
            row
            for row in self.conn.execute(
                "SELECT target FROM audit WHERE action = 'message.requeued'"
            ).fetchall()
        ]
        self.assertEqual([row["target"] for row in requeued], [root])

        # A second invocation refuses now that the root is queued and touches nothing.
        code, payload, stderr = self.retry_root(root)
        self.assertEqual(code, 1)
        self.assertIsNone(payload)
        self.assertIn("queued", stderr)
        self.assertEqual(len(self.audit_rows()), 1)
        self.assertEqual(self.message_row(root)["state"], "queued")

    def test_work_retry_root_refuses_non_root_and_invalid_targets(self) -> None:
        self.write_org()
        head, middle, root = self.chain("dead")
        done = self.step("finished work", state="done")
        lonely = self.step("lonely dead", state="dead")

        for target in (head, middle, done, lonely, "msg_never_existed"):
            with self.subTest(target=target):
                code, payload, stderr = self.retry_root(target)
                self.assertEqual(code, 1)
                self.assertIsNone(payload)
                self.assertTrue(stderr.strip())
        self.assertEqual(self.message_row(root)["state"], "dead")
        self.assertEqual(self.audit_rows(), [])
        self.assertEqual(
            self.conn.execute(
                "SELECT count(*) FROM audit WHERE action = 'message.requeued'"
            ).fetchone()[0],
            0,
        )

        # Unique prefixes resolve; ambiguous prefixes are refused cleanly.
        code, payload, _ = self.retry_root(root[:-1])
        self.assertEqual(code, 0)
        self.assertEqual(payload["root"], root)
        second = self.step("second dead", state="dead")
        self.step(f"dependent on {second}", depends_on=[f"msg:{second}"])
        code, payload, stderr = self.retry_root("ms")
        self.assertEqual(code, 1)
        self.assertIsNone(payload)
        self.assertIn("ambiguous", stderr)

    def test_recursive_walk_is_bounded_for_cycles_and_depth(self) -> None:
        self.write_org()
        # A pure queued cycle has no terminal root and must not hang.
        a = self.step("cycle a")
        b = self.step("cycle b", depends_on=[f"msg:{a}"])
        self.conn.execute(
            "UPDATE messages SET refs_json = ? WHERE id = ?",
            (db.dumps({"depends_on": [f"msg:{b}"], "gate_deadline": "auto:+12h"}), a),
        )
        self.assertEqual(gates.deadlocked(self.conn), [])

        # A chain of depth 3 below the head: default finds it, a shallow bound stops.
        root = self.step("deep root", state="dead")
        level3 = self.step("level 3", depends_on=[f"msg:{root}"])
        level2 = self.step("level 2", depends_on=[f"msg:{level3}"])
        head = self.step("level 1", depends_on=[f"msg:{level2}"])
        default_ids = {item["id"] for item in gates.deadlocked(self.conn)}
        self.assertTrue({head, level2, level3}.issubset(default_ids))
        bounded = gates.deadlocked(self.conn, max_depth=1)
        self.assertNotIn(head, {item["id"] for item in bounded})
        self.assertTrue(bounded)
        for item in bounded:
            self.assertEqual(item["root"], root)


class TurnBudgetDriftTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name)
        config = self.home / "system" / "config"
        config.mkdir(parents=True)
        self.config = config / "org.json"
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()

    def _write_config(self, turns: int) -> None:
        self.config.write_text(
            json.dumps(
                {
                    "agents": {"ops": {"role": "infra"}},
                    "stop_policy": {"turn_budget": turns},
                }
            ),
            encoding="utf-8",
        )

    def test_doctor_reports_loaded_and_configured_turn_budget_mismatch(self) -> None:
        self._write_config(80)
        restart.write_process_state(self.settings)
        self._write_config(120)
        before = self.config.read_bytes()

        out = io.StringIO()
        with mock.patch.object(cli.Settings, "load", return_value=self.settings), \
                mock.patch("subprocess.run", side_effect=FileNotFoundError(2, "no", "copilot")), \
                contextlib.redirect_stdout(out):
            code = cli.cmd_doctor(argparse.Namespace(home=str(self.home), json=True))
        payload = json.loads(out.getvalue().strip().splitlines()[-1])
        check = next(item for item in payload["checks"] if item["name"] == "turn budget")
        self.assertFalse(check["ok"])
        self.assertIn("80", check["detail"])
        self.assertIn("120", check["detail"])
        self.assertEqual(self.config.read_bytes(), before)
        self.assertIn(code, (0, 1))

    def test_turn_budget_stop_records_resolved_limit_in_audit_row(self) -> None:
        self._write_config(3)
        conn = db.connect(self.settings.db_path)
        db.init_db(conn)
        self.addCleanup(conn.close)
        message_id = inbox.enqueue(
            conn,
            Envelope.from_dict(
                {
                    "to": "ops",
                    "from": "main",
                    "type": "task",
                    "subject": "turn limit",
                    "body": "run",
                }
            ),
            inbox.Mailbox(self.settings.mail_dir),
            ["ops"],
        )
        out_dir = self.settings.out_dir / "run_turn"
        out_dir.mkdir(parents=True)
        conn.execute(
            "INSERT INTO runs(id, message_id, agent, project, mode, status, transcript_path, started_at)"
            " VALUES ('run_turn', ?, 'ops', NULL, 'job', 'running', ?, ?)",
            (message_id, str(self.home / "t.jsonl"), db.iso()),
        )
        script = self.home / "turns.py"
        script.write_text(
            "import json, time\n"
            "for i in range(1, 5):\n"
            "    print(json.dumps({'type': 'assistant.turn_start',"
            " 'data': {'turnId': str(i)}}), flush=True)\n"
            "time.sleep(5)\n",
            encoding="utf-8",
        )
        log = self.home / "job.log"
        log.write_text("", encoding="utf-8")
        result = runner._execute_job(
            conn=conn,
            settings=self.settings,
            argv=[sys.executable, str(script)],
            prompt="",
            cwd=self.home,
            env={},
            log_path=log,
            transcript_path=self.home / "t.jsonl",
            usage_path=self.home / "usage.json",
            run_id="run_turn",
            message={"id": message_id},
            timeout=10,
            on_start=None,
            result_path=out_dir / "result.json",
            kill_grace=0.3,
        )
        self.assertEqual(result.stop_cause, "turn_budget")
        rows = conn.execute(
            "SELECT detail_json FROM audit WHERE target = 'run_turn'"
            " AND action = 'run.turn_budget'"
        ).fetchall()
        self.assertEqual(len(rows), 1)
        detail = json.loads(rows[0]["detail_json"])
        self.assertEqual(detail["limit"], 3)
        self.assertEqual(detail["turns"], 3)
        self.assertEqual(detail["stop_cause"], "turn_budget")


def _fake_done_execute(prompts: list[str], cwds: list[Path] | None = None):
    """A successful `_execute_job` double that records the prompt and cwd."""
    def fake_execute(**kwargs):
        prompts.append(kwargs["prompt"])
        if cwds is not None:
            cwds.append(kwargs["cwd"])
        kwargs["usage_path"].write_text("{}", encoding="utf-8")
        kwargs["transcript_path"].write_text("", encoding="utf-8")
        kwargs["log_path"].write_text("", encoding="utf-8")
        kwargs["result_path"].write_text(
            json.dumps(
                {
                    "status": "done",
                    "summary": "ran",
                    "artifacts": [],
                    "questions": [],
                    "next_actions": [],
                    "memories": [],
                }
            ),
            encoding="utf-8",
        )
        return runner.ExecResult(
            exit_code=0, last_text="", usage={}, timed_out=False, error=None
        )

    return fake_execute


class ProjectCheckoutPreflightTests(OrgTestCase):
    """SI-205: missing checkout fails before dispatch, stays retryable."""

    def _org(self, path: str | None) -> Org:
        project = ProjectConfig(slug="demo", path=path)
        return Org(
            agents={"main": self.agent},
            projects={"demo": project},
            schedules=[],
            defaults={},
            source=self.home / "system" / "config" / "org.json",
        )

    def _enqueue(self) -> str:
        return inbox.enqueue(
            self.conn,
            Envelope.from_dict(
                {
                    "to": "main",
                    "from": "human",
                    "type": "task",
                    "subject": "demo repo work",
                    "body": "touch the demo repo",
                    "project": "demo",
                }
            ),
            self.mailbox,
            ["main"],
        )

    def test_preflight_reports_project_path(self) -> None:
        missing = self.home / "gone"
        error = runner.preflight_project_checkout(
            ProjectConfig(slug="demo", path=str(missing)), self.settings
        )
        self.assertIsNotNone(error)
        self.assertIn("demo", error)
        self.assertIn(str(missing), error)
        unset = runner.preflight_project_checkout(
            ProjectConfig(slug="demo"), self.settings
        )
        self.assertIn("(no path configured)", unset)
        checkout = self.home / "checkout"
        checkout.mkdir()
        self.assertIsNone(
            runner.preflight_project_checkout(
                ProjectConfig(slug="demo", path=str(checkout)), self.settings
            )
        )

    def test_preflight_resolves_relative_path_against_org_home(self) -> None:
        checkout = self.home / "projects" / "agents"
        checkout.mkdir(parents=True)
        settings = Settings(home=checkout, file_env={}, env={})
        self.assertIsNone(
            runner.preflight_project_checkout(
                ProjectConfig(slug="agents", path="../agents"), settings
            )
        )

    def test_checkout_root_resolves_relative_project_path(self) -> None:
        checkout = self.home / "projects" / "agents"
        checkout.mkdir(parents=True)
        settings = Settings(home=checkout, file_env={}, env={})
        project = ProjectConfig(slug="agents", path="../agents")
        root, warning = cli._checkout_root(project, settings)
        self.assertEqual(root, checkout)
        self.assertIsNone(warning)

    def test_fail_fast_leaves_message_queued_and_audits(self) -> None:
        missing = self.home / "gone"
        org = self._org(str(missing))
        message_id = self._enqueue()
        inbox.claim(self.conn, "main", self.settings.lease_seconds)
        message = self.message_row(message_id)
        with mock.patch.object(runner, "_execute_job") as execute, mock.patch.object(
            runner, "preflight_cli_binary", return_value="/bin/true"
        ):
            outcome = runner.run_message(
                conn=self.conn,
                settings=self.settings,
                org=org,
                message=message,
                mailbox=self.mailbox,
            )
        execute.assert_not_called()
        self.assertEqual(outcome.status, "failed")
        self.assertIn(str(missing), outcome.error)
        row = self.message_row(message_id)
        self.assertEqual(row["state"], "queued")
        self.assertEqual(row["attempts"], 0)
        run = self.conn.execute(
            "SELECT error FROM runs WHERE id = ?", (outcome.run_id,)
        ).fetchone()
        self.assertIn(str(missing), run["error"])
        audit = self.conn.execute(
            "SELECT detail_json FROM audit WHERE action = 'run.checkout_missing' AND target = ?",
            (outcome.run_id,),
        ).fetchone()
        self.assertIsNotNone(audit)
        detail = json.loads(audit["detail_json"])
        self.assertEqual(detail["project"], "demo")
        self.assertEqual(detail["path"], str(missing))

    def test_configured_path_runs_after_retry(self) -> None:
        missing = self.home / "gone"
        org = self._org(str(missing))
        message_id = self._enqueue()
        inbox.claim(self.conn, "main", self.settings.lease_seconds)
        message = self.message_row(message_id)
        with mock.patch.object(runner, "preflight_cli_binary", return_value="/bin/true"):
            runner.run_message(
                conn=self.conn,
                settings=self.settings,
                org=org,
                message=message,
                mailbox=self.mailbox,
            )
        self.assertEqual(self.message_row(message_id)["state"], "queued")
        missing.mkdir()
        self.conn.execute(
            "UPDATE messages SET not_before = NULL WHERE id = ?", (message_id,)
        )
        self.conn.commit()
        claimed = inbox.claim(self.conn, "main", self.settings.lease_seconds)
        self.assertEqual(claimed["id"], message_id)
        prompts: list[str] = []

        def fake_execute(**kwargs):
            prompts.append(kwargs["prompt"])
            kwargs["usage_path"].write_text("{}", encoding="utf-8")
            kwargs["transcript_path"].write_text("", encoding="utf-8")
            kwargs["log_path"].write_text("", encoding="utf-8")
            kwargs["result_path"].write_text(
                json.dumps(
                    {
                        "status": "done",
                        "summary": "ran",
                        "artifacts": [],
                        "questions": [],
                        "next_actions": [],
                        "memories": [],
                    }
                ),
                encoding="utf-8",
            )
            return runner.ExecResult(
                exit_code=0, last_text="", usage={}, timed_out=False, error=None
            )

        with mock.patch.object(runner, "_execute_job", side_effect=fake_execute), mock.patch.object(
            runner, "_journal"
        ), mock.patch.object(runner, "_persist_memories"), mock.patch.object(
            runner, "_enqueue_actions"
        ), mock.patch.object(
            runner, "_queue_email"
        ), mock.patch.object(
            runner, "preflight_cli_binary", return_value="/bin/true"
        ):
            outcome = runner.run_message(
                conn=self.conn,
                settings=self.settings,
                org=org,
                message=self.conn.execute(
                    "SELECT * FROM messages WHERE id = ?", (message_id,)
                ).fetchone(),
                mailbox=self.mailbox,
            )
        self.assertEqual(outcome.status, "done")
        self.assertEqual(len(prompts), 1)
        self.assertEqual(self.message_row(message_id)["state"], "done")

    def _attempt(self, org, message_id, settings):
        self.conn.execute(
            "UPDATE messages SET not_before = NULL WHERE id = ?", (message_id,)
        )
        self.conn.commit()
        claimed = inbox.claim(self.conn, "main", settings.lease_seconds)
        self.assertIsNotNone(claimed)
        with mock.patch.object(runner, "_execute_job") as execute, mock.patch.object(
            runner, "preflight_cli_binary", return_value="/bin/true"
        ):
            outcome = runner.run_message(
                conn=self.conn,
                settings=settings,
                org=org,
                message=self.message_row(message_id),
                mailbox=self.mailbox,
            )
            execute.assert_not_called()
        return outcome

    def test_repeated_checkout_missing_dead_letters_once_and_retry_runs(self) -> None:
        missing = self.home / "gone"
        org = self._org(str(missing))
        settings = Settings(
            home=self.home,
            file_env={
                "AGENTS_SMTP_HOST": "smtp.example.test",
                "AGENTS_EMAIL_TO": "human@example.test",
            },
            env={},
        )
        message_id = self._enqueue()
        for attempt in (1, 2):
            outcome = self._attempt(org, message_id, settings)
            self.assertEqual(outcome.status, "failed")
            row = self.message_row(message_id)
            self.assertEqual(row["state"], "queued")
            self.assertEqual(row["attempts"], 0)
        outcome = self._attempt(org, message_id, settings)
        self.assertEqual(outcome.status, "failed")
        row = self.message_row(message_id)
        self.assertEqual(row["state"], "dead")
        self.assertIn(str(missing), row["last_error"])
        missing_audits = self.conn.execute(
            "SELECT COUNT(*) AS n FROM audit WHERE action = 'run.checkout_missing'"
        ).fetchone()
        self.assertEqual(missing_audits["n"], 3)
        escalated = self.conn.execute(
            "SELECT detail_json FROM audit WHERE action = 'run.checkout_escalated'"
        ).fetchall()
        self.assertEqual(len(escalated), 1)
        detail = json.loads(escalated[0]["detail_json"])
        self.assertEqual(detail["project"], "demo")
        self.assertEqual(detail["path"], str(missing))
        self.assertEqual(detail["attempts"], 3)
        self.assertEqual(detail["limit"], 3)
        alerts = self.conn.execute(
            "SELECT subject FROM outbox WHERE kind = 'notification'"
        ).fetchall()
        self.assertEqual(len(alerts), 1)
        self.assertIn("checkout missing", alerts[0]["subject"])
        # Dead is terminal: the supervisor does not reclaim it in a tight loop.
        self.conn.execute(
            "UPDATE messages SET not_before = NULL WHERE id = ?", (message_id,)
        )
        self.conn.commit()
        self.assertIsNone(inbox.claim(self.conn, "main", settings.lease_seconds))
        # Fixing the checkout and retrying runs it once.
        missing.mkdir()
        self.assertTrue(inbox.requeue(self.conn, message_id))
        self.conn.commit()
        claimed = inbox.claim(self.conn, "main", settings.lease_seconds)
        self.assertEqual(claimed["id"], message_id)
        prompts: list[str] = []
        with mock.patch.object(
            runner, "_execute_job", side_effect=_fake_done_execute(prompts)
        ), mock.patch.object(runner, "_journal"), mock.patch.object(
            runner, "_persist_memories"
        ), mock.patch.object(runner, "_enqueue_actions"), mock.patch.object(
            runner, "_queue_email"
        ), mock.patch.object(
            runner, "preflight_cli_binary", return_value="/bin/true"
        ):
            outcome = runner.run_message(
                conn=self.conn,
                settings=settings,
                org=org,
                message=self.message_row(message_id),
                mailbox=self.mailbox,
            )
        self.assertEqual(outcome.status, "done")
        self.assertEqual(len(prompts), 1)
        self.assertEqual(self.message_row(message_id)["state"], "done")


class ProjectScopeRecoveryTests(OrgTestCase):
    """Inferred projects never attach the org repo or gate org-tooling mail."""

    def _org_root(self) -> tuple[Path, Path]:
        root = self.home / "projects" / "agents"
        source = root / "system" / "config" / "org.json"
        source.parent.mkdir(parents=True)
        source.write_text("{}", encoding="utf-8")
        return root, source

    def test_org_repo_resolves_relative_path_against_org_home_not_cwd(self) -> None:
        _root, source = self._org_root()
        org = Org(
            agents={"main": self.agent},
            projects={
                "agents": ProjectConfig(
                    slug="agents", repo="Qwarkster/agents", path="../agents"
                ),
                "demo": ProjectConfig(
                    slug="demo", repo="example-org/demo", path="../demo"
                ),
            },
            schedules=[],
            defaults={},
            source=source,
        )
        elsewhere = self.home / "elsewhere"
        elsewhere.mkdir()
        previous = os.getcwd()
        os.chdir(elsewhere)
        try:
            self.assertTrue(project_scope.is_org_repo(org, "agents"))
            self.assertEqual(
                project_scope.infer_project(org, subject="Qwarkster/agents docs"),
                "agents",
            )
            self.assertIsNone(
                project_scope.infer_project(org, subject="restart the agents daemon")
            )
            self.assertEqual(
                project_scope.infer_project(
                    org, subject="fix demo", body="repo: example-org/demo"
                ),
                "demo",
            )
        finally:
            os.chdir(previous)

    def test_inferred_org_repo_does_not_gate_org_tooling_mail(self) -> None:
        root, source = self._org_root()
        broken = self.home / "gone" / "agents"
        ops = AgentConfig(name="ops", role="Infrastructure")
        org = Org(
            agents={"main": self.agent, "ops": ops},
            projects={
                "agents": ProjectConfig(
                    slug="agents", repo="Qwarkster/agents", path=str(broken)
                )
            },
            schedules=[],
            defaults={},
            source=source,
        )
        settings = Settings(home=root, file_env={}, env={})
        settings.ensure_dirs()
        message_id = inbox.enqueue(
            self.conn,
            Envelope.from_dict(
                {
                    "to": "ops",
                    "from": "human",
                    "type": "task",
                    "subject": "ops tooling",
                    "body": "Update Qwarkster/agents docs",
                }
            ),
            self.mailbox,
            ["main", "ops"],
            org=org,
        )
        row = self.message_row(message_id)
        self.assertEqual(row["project"], "agents")
        self.assertEqual(
            json.loads(row["refs_json"])["project_source"], "inferred"
        )
        claimed = inbox.claim(self.conn, "ops", settings.lease_seconds)
        self.assertEqual(claimed["id"], message_id)
        prompts: list[str] = []
        cwds: list[Path] = []
        with mock.patch.object(
            runner, "_execute_job", side_effect=_fake_done_execute(prompts, cwds)
        ), mock.patch.object(runner, "_journal"), mock.patch.object(
            runner, "_persist_memories"
        ), mock.patch.object(runner, "_enqueue_actions"), mock.patch.object(
            runner, "_queue_email"
        ), mock.patch.object(
            runner, "preflight_cli_binary", return_value="/bin/true"
        ):
            outcome = runner.run_message(
                conn=self.conn,
                settings=settings,
                org=org,
                message=self.message_row(message_id),
                mailbox=self.mailbox,
            )
        self.assertEqual(outcome.status, "done")
        self.assertEqual(len(prompts), 1)
        self.assertEqual(cwds, [root])
        self.assertEqual(self.message_row(message_id)["state"], "done")
        audit = self.conn.execute(
            "SELECT COUNT(*) AS n FROM audit WHERE action = 'run.checkout_missing'"
        ).fetchone()
        self.assertEqual(audit["n"], 0)

    def test_inferred_project_with_missing_checkout_runs_in_org_root(self) -> None:
        missing = self.home / "gone-demo"
        org = Org(
            agents={"main": self.agent},
            projects={
                "demo": ProjectConfig(
                    slug="demo", repo="example-org/demo", path=str(missing)
                )
            },
            schedules=[],
            defaults={},
            source=self.home / "system" / "config" / "org.json",
        )
        message_id = inbox.enqueue(
            self.conn,
            Envelope.from_dict(
                {
                    "to": "main",
                    "from": "human",
                    "type": "task",
                    "subject": "demo repo work",
                    "body": "touch example-org/demo",
                }
            ),
            self.mailbox,
            ["main"],
            org=org,
        )
        row = self.message_row(message_id)
        self.assertEqual(row["project"], "demo")
        self.assertEqual(
            json.loads(row["refs_json"])["project_source"], "inferred"
        )
        claimed = inbox.claim(self.conn, "main", self.settings.lease_seconds)
        self.assertEqual(claimed["id"], message_id)
        prompts: list[str] = []
        cwds: list[Path] = []
        with mock.patch.object(
            runner, "_execute_job",
            side_effect=_fake_done_execute(prompts, cwds),
        ), mock.patch.object(runner, "_journal"), mock.patch.object(
            runner, "_persist_memories"
        ), mock.patch.object(runner, "_enqueue_actions"), mock.patch.object(
            runner, "_queue_email"
        ), mock.patch.object(
            runner, "preflight_cli_binary", return_value="/bin/true"
        ):
            outcome = runner.run_message(
                conn=self.conn,
                settings=self.settings,
                org=org,
                message=self.message_row(message_id),
                mailbox=self.mailbox,
            )
        self.assertEqual(outcome.status, "done")
        self.assertEqual(len(prompts), 1)
        self.assertEqual(cwds, [self.home])
        self.assertEqual(self.message_row(message_id)["state"], "done")
        audit = self.conn.execute(
            "SELECT COUNT(*) AS n FROM audit WHERE action = 'run.checkout_missing'"
        ).fetchone()
        self.assertEqual(audit["n"], 0)


    def test_incidental_project_mention_does_not_steal_the_org_repo(self) -> None:
        _root, source = self._org_root()
        org = Org(
            agents={"main": self.agent},
            projects={
                "agents": ProjectConfig(
                    slug="agents", repo="Qwarkster/agents", path="../agents"
                ),
                "raspberry": ProjectConfig(
                    slug="raspberry", repo="Qwarkster/raspberry", path="../raspberry"
                ),
            },
            schedules=[],
            defaults={},
            source=source,
        )
        self.assertIsNone(
            project_scope.infer_project(
                org,
                subject="Track 4 soak verdict",
                body="PR #1617 (58bbb5e, raspberry project)",
            )
        )
        self.assertEqual(
            project_scope.infer_project(
                org,
                subject="Track 4 soak verdict",
                body="explained by merged PR Qwarkster/agents#1617 (raspberry project)",
            ),
            "agents",
        )
        self.assertEqual(
            project_scope.infer_project(org, subject="fix projects/raspberry/x.py"),
            "raspberry",
        )


class CheckpointRecoveryTests(OrgTestCase):
    """SI-204: a checkpoint-only run keeps its recovered progress summary."""

    def setUp(self) -> None:
        super().setUp()
        self.addCleanup(runner._CHECKPOINTS.clear)

    def _run(self, fake_execute):
        message_id = self.enqueue()
        inbox.claim(self.conn, "main", 600)
        message = self.message_row(message_id)
        with mock.patch.object(runner, "_execute_job", side_effect=fake_execute), \
                mock.patch.object(runner, "preflight_cli_binary", return_value="copilot"), \
                mock.patch.object(runner, "_journal"), \
                mock.patch.object(runner, "_persist_memories"), \
                mock.patch.object(runner, "_enqueue_actions"), \
                mock.patch.object(runner, "_queue_email"):
            outcome = runner.run_message(
                conn=self.conn,
                settings=self.settings,
                org=self.org,
                message=message,
                mailbox=self.mailbox,
            )
        data = json.loads(
            (self.settings.out_dir / outcome.run_id / "result.json").read_text(encoding="utf-8")
        )
        return outcome, data

    def _recovery_audit(self, run_id: str) -> dict:
        row = self.conn.execute(
            "SELECT detail_json FROM audit WHERE target = ? AND action = 'checkpoint.recovered'",
            (run_id,),
        ).fetchone()
        self.assertIsNotNone(row)
        return json.loads(row["detail_json"])

    def test_clean_stop_keeps_final_message_as_progress_summary(self) -> None:
        text = "Finished the status check; PR #9 opened."

        def fake_execute(**kwargs):
            kwargs["usage_path"].write_text("{}", encoding="utf-8")
            kwargs["transcript_path"].write_text("", encoding="utf-8")
            kwargs["log_path"].write_text("", encoding="utf-8")
            return runner.ExecResult(
                exit_code=0, last_text=text, usage={}, timed_out=False, error=None
            )

        outcome, data = self._run(fake_execute)
        self.assertEqual(outcome.status, "done")
        self.assertEqual(data["status"], "done")
        self.assertEqual(data["summary"], text)
        self.assertEqual(data["checkpoint"]["recovered"], text)
        self.assertEqual(data["checkpoint"]["source"], "recovered_message")
        detail = self._recovery_audit(outcome.run_id)
        self.assertEqual(detail["source"], "recovered_message")
        self.assertEqual(detail["recovered"], text)
        self.assertTrue(detail["clean_stop"])

    def test_unclean_stop_fails_but_keeps_the_message_text(self) -> None:
        text = "Still running the full test suite."

        def fake_execute(**kwargs):
            kwargs["usage_path"].write_text("{}", encoding="utf-8")
            kwargs["transcript_path"].write_text("", encoding="utf-8")
            kwargs["log_path"].write_text("", encoding="utf-8")
            return runner.ExecResult(
                exit_code=143, last_text=text, usage={}, timed_out=False, error=None
            )

        outcome, data = self._run(fake_execute)
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(data["status"], "failed")
        self.assertEqual(data["summary"], text)
        self.assertEqual(data["checkpoint"]["recovered"], text)
        detail = self._recovery_audit(outcome.run_id)
        self.assertEqual(detail["source"], "recovered_message")
        self.assertFalse(detail["clean_stop"])

    def test_checkpoint_summary_is_used_when_the_final_message_is_empty(self) -> None:
        text = "Checkpoint progress: 3 queued items left."

        def fake_execute(**kwargs):
            runner._checkpoint_result(
                kwargs["result_path"],
                cause="stop_signal_15",
                summary=text,
                stop_cause="external_sigterm",
            )
            kwargs["usage_path"].write_text("{}", encoding="utf-8")
            kwargs["transcript_path"].write_text("", encoding="utf-8")
            kwargs["log_path"].write_text("", encoding="utf-8")
            return runner.ExecResult(
                exit_code=143, last_text="", usage={}, timed_out=False, error=None
            )

        outcome, data = self._run(fake_execute)
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(data["summary"], text)
        self.assertNotIn("no recoverable summary", data["summary"])
        self.assertEqual(data["checkpoint"]["recovered"], text)
        self.assertEqual(data["checkpoint"]["source"], "checkpoint")
        detail = self._recovery_audit(outcome.run_id)
        self.assertEqual(detail["source"], "checkpoint")
        self.assertEqual(detail["recovered"], text)
