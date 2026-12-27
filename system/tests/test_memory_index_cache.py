"""R6: the memories ordering index and the parsed facts.md mirror.

Run with:
    python3 -m unittest system.tests.test_memory_index_cache -v
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from system.agentsctl import db, memory
from system.agentsctl.config import Settings


class MemoryOrderingIndexTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def test_schema_creates_the_ordering_index(self) -> None:
        names = {
            row["name"]
            for row in self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'memories'"
            )
        }
        self.assertIn("idx_memories_scope_confidence", names)

    def test_confidence_order_query_uses_the_index(self) -> None:
        plan = self.conn.execute(
            "EXPLAIN QUERY PLAN "
            "SELECT m.* FROM memories m WHERE m.scope = 'shared' "
            "ORDER BY m.confidence DESC, m.updated_at DESC, m.key ASC LIMIT 10"
        ).fetchall()
        detail = " ".join(str(row["detail"]) for row in plan)
        self.assertIn("idx_memories_scope_confidence", detail)
        self.assertNotIn("TEMP B-TREE", detail.upper())

    def test_ordered_facts_merges_scopes_in_prompt_order(self) -> None:
        for key, value, confidence in (
            ("shared.high", "shared best", 0.9),
            ("shared.low", "shared weak", 0.4),
        ):
            memory.upsert(
                self.conn, scope="shared", owner="shared", key=key, value=value, confidence=confidence
            )
        for key, value, confidence in (
            ("agent.high", "agent best", 0.8),
            ("agent.low", "agent weak", 0.5),
        ):
            memory.upsert(
                self.conn, scope="agent", owner="main", key=key, value=value, confidence=confidence
            )

        items = memory.ordered_facts(self.conn, "main", 10)

        self.assertEqual(
            [item["key"] for item in items],
            ["shared.high", "agent.high", "agent.low", "shared.low"],
        )

    def test_migration_recreates_the_index_on_an_existing_database(self) -> None:
        self.conn.execute("DROP INDEX IF EXISTS idx_memories_scope_confidence")
        self.conn.execute(f"PRAGMA user_version = {db.SCHEMA_VERSION - 1}")

        db.init_db(self.conn, fast=True)
        db.init_db(self.conn, fast=True)

        names = {
            row["name"]
            for row in self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'memories'"
            )
        }
        self.assertIn("idx_memories_scope_confidence", names)
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)


class ParsedFactsMirrorTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.profile = self.home / "agents" / "main"
        self.shared = self.home / "shared" / "memory" / "facts.md"
        self.shared.parent.mkdir(parents=True, exist_ok=True)
        self.shared.write_text(
            "# Shared facts\n\n"
            "- [2026-11-01] deploy.tool — Deployments run through Fly.io (from test)\n"
            "- [2026-11-02] policy.merge — leads merge on green (from test)\n",
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def index(self) -> tuple[list[dict], dict]:
        stats: dict = {}
        entries = memory.fact_index(
            self.conn, self.home, self.profile, "main", limit=60, stats=stats
        )
        return entries, stats

    def test_second_build_reuses_the_parsed_mirror(self) -> None:
        first, first_stats = self.index()
        self.assertEqual(first_stats["markdown_parsed"], 1)
        self.assertEqual(first_stats["markdown_cached"], 0)
        cache = memory._facts_cache_path(self.shared, self.home)
        self.assertTrue(cache.is_file())
        self.assertIn("runtime", cache.parts)
        self.assertIn("cache", cache.parts)
        self.assertFalse((self.shared.parent / "facts.md.parsed.json").exists())

        second, second_stats = self.index()
        self.assertEqual(second_stats["markdown_parsed"], 0)
        self.assertEqual(second_stats["markdown_cached"], 1)
        self.assertEqual([item["key"] for item in first], [item["key"] for item in second])

    def test_edited_facts_file_invalidates_the_mirror(self) -> None:
        self.index()
        self.shared.write_text(
            self.shared.read_text(encoding="utf-8")
            + "- [2026-11-03] backup.tool — nightly sqlite snapshots (from test)\n",
            encoding="utf-8",
        )

        entries, stats = self.index()

        self.assertEqual(stats["markdown_parsed"], 1)
        self.assertEqual(stats["markdown_cached"], 0)
        self.assertIn("backup.tool", [item["key"] for item in entries])

    def test_corrupt_mirror_falls_back_to_a_fresh_parse(self) -> None:
        self.index()
        memory._facts_cache_path(self.shared, self.home).write_text(
            "{not json", encoding="utf-8"
        )

        entries, stats = self.index()

        self.assertEqual(stats["markdown_parsed"], 1)
        self.assertIn("deploy.tool", [item["key"] for item in entries])

    def test_fact_index_skips_the_markdown_cache_when_db_rows_cover_keys(self) -> None:
        for index in range(3):
            memory.upsert(
                self.conn,
                scope="shared",
                owner="shared",
                key=f"db.fact{index}",
                value=f"database fact {index}",
                confidence=0.9,
            )
        stats: dict = {}
        with mock.patch.object(
            memory, "_markdown_facts", side_effect=AssertionError("markdown loaded")
        ):
            entries = memory.fact_index(
                self.conn, self.home, self.profile, "main", limit=2, stats=stats
            )

        self.assertEqual([item["key"] for item in entries], ["db.fact0", "db.fact1"])
        self.assertEqual(stats["markdown_skipped"], 1)
        self.assertEqual(stats["markdown_parsed"], 0)
        self.assertEqual(stats["markdown_cached"], 0)
        self.assertFalse(memory._facts_cache_path(self.shared, self.home).exists())
