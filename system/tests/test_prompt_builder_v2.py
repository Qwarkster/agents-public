"""Track 3 phase 3: prompt builder v2 named blocks, budgets and router.

Run with:
  python3 -m unittest system.tests.test_prompt_builder_v2 -v
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SYSTEM = Path(__file__).resolve().parents[1]
ROOT = SYSTEM.parent
sys.path.insert(0, str(SYSTEM))

from agentsctl import prompt_builder_v2 as v2  # noqa: E402
from agentsctl import prompt_differential as pd  # noqa: E402
from agentsctl import prompt_router, shadow, prompts  # noqa: E402


def _blocks() -> v2.PromptBlocks:
    return v2.PromptBlocks(
        static_run_context="# Run context\n\nstatic head\n",
        volatile_run=v2.render_volatile_run(
            project_block="none",
            cwd="/tmp/cwd",
            worktree=None,
            profile_dir="/tmp/home/agents/main",
            home="/tmp/home",
            extra_block="(none)",
            location_block="\n- location: `home` (host testhost)",
            agent_name="main",
            message_id="msg_1",
            root_id="msg_1",
            reply_to=None,
            repo_work_block="",
            policy_block="",
            limits_block="",
            task_budget_block="",
            notes_block="",
            repo_map_block="",
            skills_block="",
            triggered_block="",
        ),
        inbox_message=v2.render_inbox_message(
            sender="pm",
            message_type="task",
            priority="normal",
            subject_display="A task",
            refs_block="",
            body_markup="<body>\nhello\n</body>",
            inputs_block="",
            artifact_block="",
            handoff_block="",
            history_block="",
        ),
        memory=v2.render_memory(
            memory_block="- [shared] fact — value",
            profile_dir=Path("/tmp/home/agents/main"),
            state="",
        ),
        output_path=v2.render_output_path(
            result_path=Path("/tmp/home/out/result.json")
        ),
        message_tail="\n## Tail\nhook\n",
    )


class PromptBuilderV2Tests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)

    def test_compose_uses_contract_order_and_breakpoint(self) -> None:
        blocks = _blocks()
        result = v2.compose(blocks)
        split = pd.split_sections(result.text)
        self.assertEqual(split["static_prefix"], "# Run context\n\nstatic head\n\n")
        self.assertTrue(result.text.startswith(
            "# Run context\n\nstatic head\n\n" + prompts.CACHE_BREAKPOINT + "\n\n# Run\n"
        ))
        order = [
            result.text.index("# Run\n"),
            result.text.index("# Inbox message\n"),
            result.text.index("# Memory\n"),
            result.text.index("# Output path\n"),
            result.text.index("\n## Tail"),
        ]
        self.assertEqual(order, sorted(order))
        self.assertEqual(
            result.text,
            blocks.static_run_context
            + "\n"
            + prompts.CACHE_BREAKPOINT
            + "\n"
            + blocks.volatile_run
            + blocks.inbox_message
            + blocks.memory
            + blocks.output_path
            + blocks.message_tail,
        )
        self.assertEqual(result.truncated, ())

    def test_named_blocks_and_budgets_are_explicit(self) -> None:
        self.assertEqual(v2.BLOCK_NAMES, (
            "static_run_context",
            "volatile_run",
            "inbox_message",
            "memory",
            "output_path",
            "message_tail",
        ))
        self.assertEqual(set(v2.DEFAULT_BUDGETS), set(v2.BLOCK_NAMES))
        for name, budget in v2.DEFAULT_BUDGETS.items():
            self.assertGreater(budget, 0, name)
        # Measured corpus maxima (2026-12-23) fit inside every shipped budget.
        self.assertGreaterEqual(v2.DEFAULT_BUDGETS[v2.BLOCK_STATIC_RUN_CONTEXT], 9246)
        self.assertGreaterEqual(v2.DEFAULT_BUDGETS[v2.BLOCK_VOLATILE_RUN], 5291)
        self.assertGreaterEqual(v2.DEFAULT_BUDGETS[v2.BLOCK_INBOX_MESSAGE], 16161)
        self.assertGreaterEqual(v2.DEFAULT_BUDGETS[v2.BLOCK_OUTPUT_PATH], 351)

    def test_over_budget_block_is_truncated_and_reported(self) -> None:
        blocks = _blocks()
        budgets = v2.Budgets(output_path=120)
        result = v2.compose(blocks, budgets)
        self.assertEqual(result.truncated, ("output_path",))
        self.assertLessEqual(
            len(result.blocks["output_path"].encode("utf-8")), 120
        )
        self.assertTrue(result.blocks["output_path"].endswith("… (truncated)"))
        self.assertLess(len(result.text), len(v2.compose(blocks).text))

    def test_router_off_returns_legacy_without_composing(self) -> None:
        def blocks():
            raise AssertionError("v2 blocks rendered")

        with mock.patch.object(
            v2, "compose", side_effect=AssertionError("v2 called")
        ):
            text = prompt_router.decide(
                legacy="legacy prompt",
                blocks=blocks,
                home=self.home,
                env={},
            )
        self.assertEqual(text, "legacy prompt")
        self.assertEqual(prompt_router.flag_mode({}), prompt_router.MODE_OFF)
        self.assertEqual(
            prompt_router.flag_mode({"AGENTS_PROMPT_BUILDER_V2": "nonsense"}),
            prompt_router.MODE_OFF,
        )

    def test_router_on_returns_v2(self) -> None:
        blocks = _blocks()
        expected = v2.compose(blocks).text
        with mock.patch.object(v2, "compose", wraps=v2.compose):
            text = prompt_router.decide(
                legacy="legacy prompt",
                blocks=blocks,
                home=self.home,
                env={"AGENTS_PROMPT_BUILDER_V2": "on"},
            )
        self.assertEqual(text, expected)
        self.assertNotEqual(text, "legacy prompt")

    def test_router_shadow_records_hashes_only_and_returns_legacy(self) -> None:
        blocks = _blocks()
        expected_v2 = v2.compose(blocks).text
        text = prompt_router.decide(
            legacy="legacy prompt",
            blocks=blocks,
            home=self.home,
            agent="main",
            message_id="msg_shadow",
            request_kind="task",
            env={"AGENTS_PROMPT_BUILDER_V2": "shadow"},
        )
        self.assertEqual(text, "legacy prompt")
        log = shadow.shadow_log_path(self.home, shadow.STAGE_PROMPT_BUILDER_V2)
        self.assertTrue(log.is_file())
        raw = log.read_text(encoding="utf-8")
        self.assertNotIn("legacy prompt", raw)
        self.assertNotIn("hello", raw)
        record = json.loads(raw.splitlines()[0])
        self.assertEqual(record["stage"], shadow.STAGE_PROMPT_BUILDER_V2)
        self.assertEqual(record["message_id"], "msg_shadow")
        self.assertFalse(record["matched"])
        self.assertEqual(record["baseline_bytes"], len("legacy prompt"))
        self.assertEqual(record["v2_bytes"], len(expected_v2.encode("utf-8")))
        self.assertEqual(
            record["baseline_sha256"],
            hashlib.sha256(b"legacy prompt").hexdigest(),
        )
        self.assertEqual(
            record["v2_sha256"],
            hashlib.sha256(expected_v2.encode("utf-8")).hexdigest(),
        )

    def test_router_shadow_records_an_error_and_keeps_legacy(self) -> None:
        blocks = _blocks()
        with mock.patch.object(v2, "compose", side_effect=RuntimeError("boom")):
            text = prompt_router.decide(
                legacy="legacy prompt",
                blocks=blocks,
                home=self.home,
                env={"AGENTS_PROMPT_BUILDER_V2": "shadow"},
            )
        self.assertEqual(text, "legacy prompt")
        log = shadow.shadow_log_path(self.home, shadow.STAGE_PROMPT_BUILDER_V2)
        record = json.loads(log.read_text(encoding="utf-8").splitlines()[0])
        self.assertFalse(record["matched"])
        self.assertEqual(record["error"], "RuntimeError")
        self.assertEqual(record["v2_bytes"], 0)

    def test_shadow_stage_is_known_to_metrics(self) -> None:
        self.assertIn(
            shadow.STAGE_PROMPT_BUILDER_V2, shadow.KNOWN_STAGES
        )

    def test_default_prompt_is_byte_identical_off_and_on_for_sample(self) -> None:
        from agentsctl.config import AgentConfig, Org, Settings

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / "system" / "config").mkdir(parents=True)
            (home / "system" / "config" / "org.json").write_text(
                json.dumps({"agents": {"main": {"role": "Chief of Staff"}}}),
                encoding="utf-8",
            )
            org = Org.load(home / "system" / "config" / "org.json")
            agent = AgentConfig(name="main", role="Chief of Staff")
            message = {
                "id": "msg_sample",
                "root_id": "msg_sample",
                "reply_to": None,
                "sender": "pm",
                "type": "task",
                "priority": 1,
                "subject": "Sample",
                "body": "Do the thing.",
                "refs_json": "{}",
            }
            settings = Settings(home=home, file_env={}, env={})
            kwargs = dict(
                agent=agent,
                project=None,
                message=message,
                org=org,
                home=home,
                result_path=home / "out" / "result.json",
                cwd=home,
                settings=settings,
            )
            with mock.patch.dict(
                os.environ, {"AGENTS_PROMPT_BUILDER_V2": "off"}, clear=False
            ):
                legacy = prompts.build_prompt(**kwargs)
            with mock.patch.dict(
                os.environ, {"AGENTS_PROMPT_BUILDER_V2": "on"}, clear=False
            ):
                built_v2 = prompts.build_prompt(**kwargs)
            self.assertIn(prompts.OUTPUT_PATH_FINISH_NOTE, legacy)
            self.assertIn(prompts.OUTPUT_PATH_FINISH_NOTE, built_v2)
            self.assertIn(
                prompts.OUTPUT_PATH_FINISH_NOTE,
                v2.render_output_path(result_path=home / "out" / "result.json"),
            )
            self.assertEqual(legacy, built_v2)


def _corpus_or_skip(test: unittest.TestCase) -> Path:
    configured = (
        os.environ.get("AGENTS_PROMPT_CORPUS")
        or os.environ.get("AGENTS_CORPUS_DIR")
        or ""
    ).strip()
    candidates: list[Path] = []
    if configured:
        path = Path(configured).expanduser()
        candidates.append(path.parent if path.name == "prompt.jsonl" else path)
    candidates.append(ROOT.parent / "runtime" / "corpus")
    candidates.append(ROOT / "runtime" / "corpus")
    for candidate in candidates:
        if (candidate / "prompt.jsonl").is_file() and (
            candidate / "manifest.json"
        ).is_file():
            return candidate
    test.skipTest("prompt corpus not found; set AGENTS_PROMPT_CORPUS")
    raise AssertionError("unreachable")


class PromptBuilderV2CorpusTests(unittest.TestCase):
    def test_shadow_comparison_matches_legacy_on_the_prompt_corpus(self) -> None:
        directory = _corpus_or_skip(self)
        runtime = directory.parent
        if not (runtime / "db" / "agents.sqlite").is_file() or not (
            runtime / "transcripts"
        ).is_dir():
            self.skipTest(f"event store or transcripts not found under {runtime}")
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            with mock.patch.dict(
                os.environ,
                {"AGENTS_PROMPT_BUILDER_V2": "shadow"},
                clear=False,
            ):
                count = 0
                for _case in pd._iter_cases(runtime, ROOT, out):
                    count += 1
            log = (
                out
                / "prompt-replay"
                / "runtime"
                / "usage"
                / "shadow"
                / "prompt_builder_v2.jsonl"
            )
            records = [
                json.loads(line)
                for line in log.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertEqual(len(records), count)
            self.assertGreater(count, 0)
            self.assertTrue(all(row["matched"] for row in records))
            self.assertFalse(any(row.get("truncated") for row in records))
            self.assertFalse(any(row.get("error") for row in records))
            raw = log.read_text(encoding="utf-8")
            self.assertNotIn("# Run context", raw)
            self.assertNotIn("# Inbox message", raw)


if __name__ == "__main__":
    unittest.main()
