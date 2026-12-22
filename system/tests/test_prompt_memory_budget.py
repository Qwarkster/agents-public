"""R2/R3: the memory segment stays bounded and truncation is never silent.

The assertion is built on a synthetic worst case (many large matching facts so
the key index is over its cap), never on live telemetry: live p99 is ~4 KB only
because ``MEMORY_CHAR_LIMIT`` is 4,000. The fixture leaves ``state.json`` empty
on purpose; the 2,000-char state cap is separate from the facts/index knobs
this test guards.

Run with:
    python3 -m unittest system.tests.test_prompt_memory_budget -v
"""

from __future__ import annotations

import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from system.agentsctl import db, memory, metrics, prompts
from system.agentsctl.config import AgentConfig, Org, Settings

MEMORY_SEGMENT_CAP = 3000
FULL_VALUE_CAP = 2
MARKER_RE = re.compile(r"… ([\d,]+) more keys; run memory keys")


class MemoryPromptBudgetTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.agent = AgentConfig(name="generalist", role="Generalist")
        self.org = Org(
            agents={"generalist": self.agent},
            projects={},
            schedules=[],
            defaults={},
            source=self.home / "system" / "config" / "org.json",
        )
        self.message = {
            "id": "msg_budget",
            "root_id": "root_budget",
            "reply_to": None,
            "sender": "main@example.com",
            "type": "task",
            "priority": 1,
            "subject": "deploy the api",
            "body": "deploy notes",
            "refs_json": "{}",
        }

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def add_facts(self, count: int, *, chars: int = 400) -> None:
        filler = ("step " * (chars // 5)).strip()
        for index in range(count):
            memory.upsert(
                self.conn,
                scope="shared",
                owner="shared",
                key=f"deploy.{index:03d}",
                value=f"deploy pipeline {index} {filler}",
                confidence=0.9,
            )

    def build(self) -> tuple[str, dict, dict]:
        meta: dict = {}
        prompt = prompts.build_prompt(
            agent=self.agent,
            project=None,
            message=self.message,
            org=self.org,
            home=self.home,
            result_path=self.home / "runtime" / "out" / "run_x" / "result.json",
            cwd=self.home,
            conn=self.conn,
            meta=meta,
        )
        return prompt, meta, metrics.prompt_segments(prompt, meta=meta)

    def test_worst_case_memory_segment_is_bounded(self) -> None:
        self.add_facts(90)

        prompt, meta, segments = self.build()

        self.assertLessEqual(meta["memory_full_values"], FULL_VALUE_CAP)
        self.assertLessEqual(segments["memory"]["bytes"], MEMORY_SEGMENT_CAP)
        self.assertIsNotNone(MARKER_RE.search(prompt))

    def test_no_marker_when_the_whole_index_fits(self) -> None:
        self.add_facts(3, chars=40)

        prompt, _, _ = self.build()

        self.assertIn("Key index", prompt)
        self.assertIsNone(MARKER_RE.search(prompt))

    def test_item_cap_emits_the_marker_too(self) -> None:
        self.add_facts(90, chars=40)
        fake_index = [
            {"scope": "shared", "key": f"k{index:03d}", "summary": "short"}
            for index in range(prompts.INDEX_ITEM_LIMIT + 20)
        ]

        with mock.patch.object(prompts, "INDEX_CHAR_LIMIT", 100_000), mock.patch.object(
            prompts.memory_store, "fact_index", return_value=fake_index
        ):
            prompt, meta, segments = self.build()

        self.assertEqual(meta["memory_index_items"], prompts.INDEX_ITEM_LIMIT)
        self.assertIsNotNone(MARKER_RE.search(prompt))
        self.assertLessEqual(segments["memory"]["bytes"], MEMORY_SEGMENT_CAP)


if __name__ == "__main__":
    unittest.main()
