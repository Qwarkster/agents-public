"""Track 3 phase 3: prompt builder v2 named blocks, budgets and router.

Run with:
  python3 -m unittest system.tests.test_prompt_builder_v2 -v
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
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
        preflight_context="# Preflight context\n\n- queue: needs_input=0 dead=0 queued=0\n\n",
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
            result.text.index("# Preflight context\n"),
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
            + blocks.preflight_context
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
            "preflight_context",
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
        self.assertEqual(v2.DEFAULT_BUDGETS[v2.BLOCK_PREFLIGHT_CONTEXT], 1200)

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

    def test_router_on_fallback_records_bounded_signal(self) -> None:
        blocks = _blocks()
        env = {"AGENTS_PROMPT_BUILDER_V2": "on"}
        text = prompt_router.decide(
            legacy="legacy prompt",
            blocks=blocks,
            home=self.home,
            agent="main",
            message_id="msg_on",
            env=env,
        )
        self.assertNotEqual(text, "legacy prompt")
        log = shadow.shadow_log_path(self.home, shadow.STAGE_ROUTER_FALLBACK)
        self.assertFalse(log.exists(), "normal on path emits no fallback record")
        with mock.patch.object(v2, "compose", side_effect=RuntimeError("boom")):
            text = prompt_router.decide(
                legacy="legacy prompt",
                blocks=blocks,
                home=self.home,
                agent="main",
                message_id="msg_on",
                env=env,
            )
        self.assertEqual(text, "legacy prompt")
        records = shadow.read_records(self.home, shadow.STAGE_ROUTER_FALLBACK)
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertEqual(record["event"], "on_fallback")
        self.assertEqual(record["router"], "prompt")
        self.assertEqual(record["shadow_stage"], shadow.STAGE_PROMPT_BUILDER_V2)
        self.assertEqual(record["error"], "RuntimeError")
        self.assertEqual(record["agent"], "main")
        self.assertEqual(record["message_id"], "msg_on")
        self.assertNotIn("legacy prompt", json.dumps(record))
        self.assertIn(shadow.STAGE_ROUTER_FALLBACK, shadow.KNOWN_STAGES)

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

    def _preflight_fixture(self):
        from agentsctl import db

        home = self.home
        project_dir = home / "projects" / "agents"
        project_dir.mkdir(parents=True)
        worktree_dir = home / "worktrees" / "msg_preflight"
        worktree_dir.mkdir(parents=True)
        (home / "system" / "config").mkdir(parents=True)
        (home / "system" / "config" / "org.json").write_text(
            json.dumps(
                {
                    "agents": {"ops": {"role": "Org infrastructure engineer"}},
                    "projects": {
                        "agents": {"repo": "Qwarkster/agents", "path": str(project_dir)}
                    },
                }
            ),
            encoding="utf-8",
        )
        (home / "runtime").mkdir(parents=True)
        (home / "runtime" / "pr-status.json").write_text(
            json.dumps(
                {
                    "fetched_at": "2026-12-27T05:00:00Z",
                    "projects": {
                        "agents": {
                            "project": "agents",
                            "repo": "Qwarkster/agents",
                            "fetched_at": "2026-12-27T05:00:00Z",
                            "open": 3,
                            "ready": 1,
                            "prs": [],
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        db.init_db(conn)
        self.addCleanup(conn.close)
        now = "2026-12-27T00:00:00Z"
        for index, state in enumerate(
            [
                "needs_input",
                "needs_input",
                "dead",
                "queued",
                "queued",
                "queued",
                "queued",
                "done",
            ],
            start=1,
        ):
            conn.execute(
                "INSERT INTO messages (id, root_id, sender, recipient, type, state,"
                " subject, created_at, updated_at) VALUES (?, ?, 'pm', 'ops', 'task',"
                " ?, 'fixture', ?, ?)",
                (f"m{index}", f"m{index}", state, now, now),
            )
        conn.commit()
        org = prompts.Org.load(home / "system" / "config" / "org.json")
        message = {
            "id": "msg_preflight",
            "root_id": "msg_preflight",
            "reply_to": None,
            "sender": "pm",
            "type": "task",
            "priority": 1,
            "subject": "Preflight fixture",
            "body": "Do the thing.",
            "refs_json": "{}",
        }
        worktree = SimpleNamespace(path=worktree_dir, branch="agent/ops/preflight")
        kwargs = dict(
            agent=org.agents["ops"],
            project=org.projects["agents"],
            message=message,
            org=org,
            home=home,
            result_path=home / "runtime" / "out" / "run_preflight" / "result.json",
            cwd=worktree_dir,
            worktree=worktree,
            conn=conn,
            settings=prompts.Settings(home=home, file_env={}, env={}),
        )
        return kwargs, project_dir, worktree_dir

    def test_preflight_context_carries_pr_queue_paths_and_cheatsheet(self) -> None:
        from agentsctl import tools

        kwargs, project_dir, worktree_dir = self._preflight_fixture()
        meta: dict = {}
        with mock.patch.dict(os.environ, {"AGENTS_PROMPT_BUILDER_V2": "off"}, clear=False):
            legacy = prompts.build_prompt(meta=meta, **kwargs)
        meta_on: dict = {}
        with mock.patch.dict(os.environ, {"AGENTS_PROMPT_BUILDER_V2": "on"}, clear=False):
            built_v2 = prompts.build_prompt(meta=meta_on, **kwargs)
        self.assertEqual(legacy, built_v2)
        self.assertIn("# Preflight context", legacy)
        self.assertIn(f"- checkout: {project_dir}", legacy)
        self.assertIn(f"- worktree: {worktree_dir}", legacy)
        self.assertIn("- queue: needs_input=2 dead=1 queued=4", legacy)
        self.assertIn(
            "- open PRs (agents): 3 open, 1 ready (cached 2026-12-27T05:00:00Z)",
            legacy,
        )
        commands = tools.cheat_sheet(tools.load_recipes())
        self.assertLessEqual(len(commands), 10)
        for command in commands:
            self.assertIn(f"  {command}\n", legacy)
        self.assertGreater(meta["preflight_bytes"], 0)
        self.assertEqual(meta["preflight_cap"], 1200)
        self.assertEqual(meta_on["preflight_bytes"], meta["preflight_bytes"])
        self.assertEqual(meta_on["preflight_cap"], meta["preflight_cap"])

        (self.home / "runtime" / "pr-status.json").unlink()
        meta_absent: dict = {}
        with mock.patch.dict(os.environ, {"AGENTS_PROMPT_BUILDER_V2": "off"}, clear=False):
            absent = prompts.build_prompt(meta=meta_absent, **kwargs)
        self.assertNotIn("open PRs (", absent)
        self.assertIn("- queue: needs_input=2 dead=1 queued=4", absent)

    def test_preflight_context_truncates_deterministically(self) -> None:
        kwargs = dict(
            checkout_path="/tmp/" + "x" * 100,
            worktree_path="/tmp/" + "y" * 100,
            queue_counts={"needs_input": 2, "dead": 1, "queued": 4},
            pr_summary={
                "open": 3,
                "ready": 1,
                "fetched_at": "2026-12-27T05:00:00Z",
            },
            cheat_sheet=[f"./agentsctl cmd-{i} --flag <v>" for i in range(12)],
            cap=160,
        )
        first = v2.render_preflight_context(**kwargs)
        second = v2.render_preflight_context(**kwargs)
        self.assertEqual(first, second)
        self.assertLessEqual(len(first.encode("utf-8")), 160)
        self.assertIn("… (truncated)", first)
        blocks = v2.PromptBlocks(
            preflight_context="# Preflight context\n\n" + "z" * 500
        )
        result = v2.compose(blocks, v2.Budgets(preflight_context=80))
        self.assertEqual(result.truncated, ("preflight_context",))
        self.assertLessEqual(
            len(result.blocks["preflight_context"].encode("utf-8")), 80
        )
        self.assertIn("… (truncated)", result.blocks["preflight_context"])

    def test_pr_cache_round_trip_feeds_preflight_counts(self) -> None:
        from agentsctl import pr_cache

        settings = prompts.Settings(home=self.home, file_env={}, env={})
        wrote = pr_cache.write_project_summary(
            settings,
            "agents",
            "Qwarkster/agents",
            [
                {"number": 1, "title": "one", "url": "u1", "ready": True, "reasons": []},
                {"number": 2, "title": "two", "url": "u2", "ready": False, "reasons": ["draft"]},
                {"number": 3, "title": "three", "url": "u3", "ready": False, "reasons": ["ci"]},
            ],
        )
        self.assertTrue(wrote)
        snapshot = pr_cache.read_snapshot(self.home, settings)
        summary = pr_cache.project_summary(snapshot, "agents")
        self.assertEqual(summary["open"], 3)
        self.assertEqual(summary["ready"], 1)
        self.assertEqual(len(summary["prs"]), 3)
        self.assertIsNone(pr_cache.project_summary(snapshot, "no-such-project"))

    def test_preflight_context_zero_budget_omits_the_block(self) -> None:
        kwargs, _project_dir, _worktree_dir = self._preflight_fixture()
        config = json.loads(
            (self.home / "system" / "config" / "org.json").read_text(encoding="utf-8")
        )
        config["prompt"] = {"preflight_bytes": 0}
        (self.home / "system" / "config" / "org.json").write_text(
            json.dumps(config), encoding="utf-8"
        )
        kwargs["org"] = prompts.Org.load(self.home / "system" / "config" / "org.json")
        meta: dict = {}
        with mock.patch.dict(
            os.environ, {"AGENTS_PROMPT_BUILDER_V2": "on"}, clear=False
        ):
            built = prompts.build_prompt(meta=meta, **kwargs)
        self.assertNotIn("# Preflight context", built)
        self.assertEqual(meta["preflight_bytes"], 0)
        self.assertEqual(meta["preflight_cap"], 0)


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
