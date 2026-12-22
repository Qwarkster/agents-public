"""SI-109: ``agents/<agent>/.github/skills/<name>/SKILL.md`` prompt index.

This is the layout SI-062 writes and the CLI loads through the profile
``--add-dir``, so the index reads the same path and one discovery mechanism
covers both. The body is never inlined: a run reads the file only when the
skill's trigger applies. The index lives in the volatile tail so editing a
skill body does not disturb the cache-stable prefix.

Offline: no network, no model call.

Run with:
    python3 -m unittest system.tests.test_prompt_skills -v
"""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from system.agentsctl import prompts, trace
from system.agentsctl.config import AgentConfig, Org

HEADING = "# Agent skills (index)"
REPO_ROOT = Path(__file__).resolve().parents[2]


class SkillsIndexPromptTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="si-109-"))
        self.home = self.root / "home"
        self.home.mkdir()
        self.agent = AgentConfig(name="ops", role="Org infrastructure engineer")
        self.skills = self.home / "agents" / "ops" / ".github" / "skills"
        self.message = {
            "id": "msg_si109",
            "root_id": "root_si109",
            "reply_to": None,
            "sender": "main@example.com",
            "type": "task",
            "priority": 1,
            "subject": "do the task",
            "body": "Do it.",
            "refs_json": "{}",
        }

    def org(self, prompt_cfg: dict | None = None) -> Org:
        return Org(
            agents={self.agent.name: self.agent},
            projects={},
            schedules=[],
            defaults={},
            source=self.root / "org.json",
            prompt={} if prompt_cfg is None else prompt_cfg,
        )

    def build(self, prompt_cfg: dict | None = None) -> tuple[str, dict]:
        meta: dict = {}
        prompt = prompts.build_prompt(
            agent=self.agent,
            project=None,
            message=self.message,
            org=self.org(prompt_cfg),
            home=self.home,
            result_path=self.home / "runtime" / "out" / "run_x" / "result.json",
            cwd=self.home,
            meta=meta,
        )
        return prompt, meta

    def write_skill(self, name: str, text: str) -> Path:
        path = self.skills / name / "SKILL.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def test_one_index_line_per_skill_and_body_absent(self) -> None:
        body = "STEP ONE: run the deploy.\nSTEP TWO: verify it.\n" + "B" * 4000
        self.write_skill("deploy-rollback", body)

        prompt, meta = self.build()

        self.assertEqual(1, prompt.count(HEADING))
        index_lines = [line for line in prompt.splitlines() if line.startswith("- `deploy-rollback`")]
        self.assertEqual(1, len(index_lines))
        self.assertIn("STEP ONE: run the deploy.", index_lines[0])
        self.assertIn(
            "`agents/ops/.github/skills/deploy-rollback/SKILL.md`", index_lines[0]
        )
        # The body itself is nowhere in the prompt.
        self.assertNotIn("STEP TWO", prompt)
        self.assertNotIn("B" * 40, prompt)
        self.assertEqual(1, meta["skills_index_items"])
        self.assertGreater(meta["skills_index_bytes"], 0)

    def test_two_skills_add_exactly_two_lines(self) -> None:
        self.write_skill("alpha", "---\ndescription: Use when alpha applies.\n---\nALPHA BODY\n")
        self.write_skill("beta", "Use when beta applies.\nBETA BODY\n")
        prompt, meta = self.build()

        self.assertIn("- `alpha` — Use when alpha applies.", prompt)
        self.assertIn("- `beta` — Use when beta applies.", prompt)
        self.assertEqual(2, meta["skills_index_items"])
        self.assertNotIn("ALPHA BODY", prompt)
        self.assertNotIn("BETA BODY", prompt)

    def test_legacy_flat_skills_dir_is_ignored(self) -> None:
        legacy = self.home / "agents" / "ops" / "skills"
        legacy.mkdir(parents=True)
        (legacy / "deploy.md").write_text("LEGACY BODY\n", encoding="utf-8")

        prompt, meta = self.build()

        self.assertNotIn(HEADING, prompt)
        self.assertNotIn("LEGACY BODY", prompt)
        self.assertEqual(0, meta["skills_index_items"])

    def test_only_skill_md_files_are_indexed(self) -> None:
        self.write_skill("real", "REAL BODY\n")
        extra = self.skills / "not-a-skill"
        extra.mkdir(parents=True)
        (extra / "README.md").write_text("README BODY\n", encoding="utf-8")

        prompt, meta = self.build()

        self.assertIn("- `real`", prompt)
        self.assertNotIn("not-a-skill", prompt)
        self.assertNotIn("README BODY", prompt)
        self.assertEqual(1, meta["skills_index_items"])

    def test_missing_skills_dir_injects_nothing(self) -> None:
        absent, absent_meta = self.build()
        self.assertNotIn(HEADING, absent)
        self.assertEqual(0, absent_meta["skills_index_items"])
        self.assertEqual(0, absent_meta["skills_index_bytes"])

        # Proof of a 0-byte delta: the same agent with a skill present but a
        # zero cap assembles byte-identically.
        self.write_skill("gamma", "GAMMA BODY")
        zero_cap, zero_meta = self.build({"skills_bytes": 0})
        self.assertEqual(absent, zero_cap)
        self.assertEqual(absent_meta["bytes"], zero_meta["bytes"])
        self.assertEqual(absent_meta["static_bytes"], zero_meta["static_bytes"])
        self.assertEqual(0, zero_meta["skills_index_items"])

    def test_empty_skills_dir_injects_nothing(self) -> None:
        self.skills.mkdir(parents=True)
        prompt, meta = self.build()
        self.assertNotIn(HEADING, prompt)
        self.assertEqual(0, meta["skills_index_bytes"])

    def test_skills_index_stays_below_the_cache_breakpoint(self) -> None:
        self.write_skill("delta", "Use when delta applies.\n")
        first, _ = self.build()
        self.write_skill("delta", "Use when delta applies, rewritten.\n")
        second, _ = self.build()

        head_a, sep, tail_a = first.partition(prompts.CACHE_BREAKPOINT)
        head_b, _, tail_b = second.partition(prompts.CACHE_BREAKPOINT)
        self.assertTrue(sep)
        self.assertEqual(head_a, head_b)
        self.assertNotIn(HEADING, head_a)
        self.assertIn(HEADING, tail_a)
        self.assertIn("rewritten", tail_b)

    def test_cap_truncates_the_index(self) -> None:
        for name in ("one", "two", "three"):
            self.write_skill(name, "x" * 200)
        prompt, meta = self.build({"skills_bytes": 200})
        self.assertIn("skills index truncated", prompt)
        self.assertLess(meta["skills_index_items"], 3)
        self.assertIn(HEADING, prompt)


class SkillResourcesPromptTests(unittest.TestCase):
    """SI-215: a loaded skill body lists resource filenames, never contents."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="si-215-"))
        self.home = self.root / "home"
        self.home.mkdir()
        self.agent = AgentConfig(name="ops", role="Org infrastructure engineer")
        self.skills = self.home / "agents" / "ops" / ".github" / "skills"
        self.message = {
            "id": "msg_si215",
            "root_id": "root_si215",
            "reply_to": None,
            "sender": "main@example.com",
            "type": "task",
            "priority": 1,
            "subject": "deploy task",
            "body": "Please rollback the deploy.",
            "refs_json": "{}",
        }

    def build(self, message=None) -> tuple[str, dict]:
        meta: dict = {}
        prompt = prompts.build_prompt(
            agent=self.agent,
            project=None,
            message=message or self.message,
            org=Org(
                agents={self.agent.name: self.agent},
                projects={},
                schedules=[],
                defaults={},
                source=self.root / "org.json",
                prompt={},
            ),
            home=self.home,
            result_path=self.home / "runtime" / "out" / "run_si215" / "result.json",
            cwd=self.home,
            meta=meta,
        )
        return prompt, meta

    def write_skill(self, name: str, frontmatter: str = "", body: str = "BODY") -> Path:
        path = self.skills / name / "SKILL.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            f"---\nname: {name}\ndescription: Use when {name} applies.\n"
            f"{frontmatter}---\n{body}\n",
            encoding="utf-8",
        )
        return path

    def write_resource(self, skill: str, relative: str, text: str) -> Path:
        path = self.skills / skill / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def test_triggered_skill_lists_resource_filenames_without_contents(self) -> None:
        self.write_skill(
            "deploy-rollback",
            "triggers:\n  keywords: [rollback]\n",
            "ROLLBACK BODY STEP",
        )
        self.write_resource("deploy-rollback", "references/REFERENCE.md", "REF SECRET CONTENT")
        self.write_resource("deploy-rollback", "scripts/check.py", "SCRIPT SECRET CONTENT")

        prompt, meta = self.build()

        self.assertIn(prompts.SKILL_RESOURCE_HEADING, prompt)
        self.assertIn("- `references/REFERENCE.md`", prompt)
        self.assertIn("- `scripts/check.py`", prompt)
        self.assertNotIn("REF SECRET CONTENT", prompt)
        self.assertNotIn("SCRIPT SECRET CONTENT", prompt)
        item = meta["skill_triggers"][0]
        self.assertEqual(
            ["references/REFERENCE.md", "scripts/check.py"], item["resources"]
        )
        self.assertFalse(item.get("resources_truncated"))

        run_trace = trace.RunTrace(self.root / "runtime", "run_si215")
        run_trace.record_skill_trigger(item)
        lines = [
            json.loads(line)
            for line in run_trace.path.read_text(encoding="utf-8").splitlines()
        ]
        self.assertEqual("skill.triggered", lines[0]["step"])
        self.assertEqual(
            ["references/REFERENCE.md", "scripts/check.py"], lines[0]["resources"]
        )
        self.assertNotIn("SECRET CONTENT", run_trace.path.read_text(encoding="utf-8"))

    def test_huge_and_nested_resource_dirs_are_capped(self) -> None:
        self.write_skill(
            "huge-skill",
            "triggers:\n  keywords: [rollback]\n",
        )
        for index in range(prompts.SKILL_RESOURCE_LIMIT + 10):
            self.write_resource("huge-skill", f"references/r{index:02d}.md", "X")
        self.write_resource(
            "huge-skill", "assets/l1/l2/l3/l4/l5/deep.txt", "DEEP CONTENT"
        )

        prompt, meta = self.build()

        item = meta["skill_triggers"][0]
        self.assertEqual(prompts.SKILL_RESOURCE_LIMIT, len(item["resources"]))
        self.assertTrue(item.get("resources_truncated"))
        self.assertIn("more files not listed", prompt)
        self.assertNotIn("references/r29.md", prompt)
        self.assertNotIn("assets/l1/l2/l3/l4/l5/deep.txt", prompt)
        self.assertNotIn("DEEP CONTENT", prompt)

    def test_nested_dir_beyond_depth_is_capped(self) -> None:
        self.write_skill(
            "nested-skill",
            "triggers:\n  keywords: [rollback]\n",
        )
        self.write_resource(
            "nested-skill", "assets/l1/l2/l3/l4/l5/deep.txt", "DEEP"
        )

        prompt, meta = self.build()

        item = meta["skill_triggers"][0]
        self.assertEqual([], item.get("resources") or [])
        self.assertTrue(item.get("resources_truncated"))
        self.assertIn(prompts.SKILL_RESOURCE_HEADING, prompt)
        self.assertNotIn("deep.txt", prompt)

    def test_no_resource_dirs_keeps_current_trigger_output(self) -> None:
        self.write_skill(
            "plain-skill",
            "triggers:\n  keywords: [rollback]\n",
            "PLAIN BODY",
        )

        prompt, meta = self.build()

        self.assertIn("PLAIN BODY", prompt)
        self.assertNotIn(prompts.SKILL_RESOURCE_HEADING, prompt)
        self.assertNotIn("resources", meta["skill_triggers"][0])
        section = prompt.split(prompts.SKILL_TRIGGER_HEADING, 1)[1]
        section = section.split("\n# Inbox message", 1)[0]
        self.assertIn(
            "\n## `plain-skill` (trigger: keyword `rollback`)\n"
            "Path: `agents/ops/.github/skills/plain-skill/SKILL.md`\n\n",
            section,
        )
        self.assertTrue(section.strip().endswith("PLAIN BODY"))

    def test_path_triggered_text_lists_resources_without_contents(self) -> None:
        self.write_skill("edit-python", "paths:\n  - \"src/**/*.py\"\n", "EDIT BODY")
        self.write_resource("edit-python", "references/REFERENCE.md", "REF SECRET")
        self.write_resource("edit-python", "scripts/check.py", "SCRIPT SECRET")
        tracker = prompts.SkillBodyLoads(
            self.home / "agents" / "ops", self.home, 4000, cwd=self.home
        )
        event = {
            "type": "tool.execution_start",
            "data": {
                "toolCallId": "c1",
                "toolName": "view",
                "arguments": {"path": "src/app.py"},
            },
        }

        results = tracker.observe_trigger(event, {})

        self.assertEqual(1, len(results))
        text = results[0]["text"]
        self.assertIn("- `references/REFERENCE.md`", text)
        self.assertIn("- `scripts/check.py`", text)
        self.assertNotIn("REF SECRET", text)
        self.assertNotIn("SCRIPT SECRET", text)
        self.assertEqual(
            ["references/REFERENCE.md", "scripts/check.py"],
            results[0]["resources"],
        )

    def test_tool_load_trace_lists_resources_without_contents(self) -> None:
        self.write_skill("tool-skill", "", "TOOL BODY")
        self.write_resource("tool-skill", "references/REFERENCE.md", "REF SECRET")
        self.write_resource("tool-skill", "assets/logo.txt", "ASSET SECRET")
        tracker = prompts.SkillBodyLoads(
            self.home / "agents" / "ops", self.home, 4000
        )
        tracker.observe_start(
            {
                "type": "tool.execution_start",
                "data": {
                    "toolCallId": "c1",
                    "toolName": "skill",
                    "arguments": {"skill": "tool-skill"},
                },
            },
            {},
        )
        outcome = tracker.observe_complete(
            {
                "type": "tool.execution_complete",
                "data": {"toolCallId": "c1", "success": True},
            },
            {},
        )

        self.assertIsNotNone(outcome)
        self.assertEqual(
            ["references/REFERENCE.md", "assets/logo.txt"],
            outcome["load"]["resources"],
        )
        run_trace = trace.RunTrace(self.root / "runtime", "run_si215_tool")
        run_trace.record_skill(outcome["load"])
        line = json.loads(run_trace.path.read_text(encoding="utf-8").splitlines()[0])
        self.assertEqual("skill.loaded", line["step"])
        self.assertEqual(
            ["references/REFERENCE.md", "assets/logo.txt"], line["resources"]
        )
        self.assertNotIn("SECRET", run_trace.path.read_text(encoding="utf-8"))


class SkillContextCommandPromptTests(unittest.TestCase):
    """SI-216: optional SKILL.md context_command stdout joins a body load."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="si-216-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.home = self.root / "home"
        self.home.mkdir()
        self.agent = AgentConfig(name="ops", role="Org infrastructure engineer")
        self.skills = self.home / "agents" / "ops" / ".github" / "skills"
        self.message = {
            "id": "msg_si216",
            "root_id": "root_si216",
            "reply_to": None,
            "sender": "main@example.com",
            "type": "task",
            "priority": 1,
            "subject": "deploy task",
            "body": "Please rollback the deploy.",
            "refs_json": "{}",
        }

    def build(self) -> tuple[str, dict]:
        meta: dict = {}
        prompt = prompts.build_prompt(
            agent=self.agent,
            project=None,
            message=self.message,
            org=Org(
                agents={self.agent.name: self.agent},
                projects={},
                schedules=[],
                defaults={},
                source=self.root / "org.json",
                prompt={},
            ),
            home=self.home,
            result_path=self.home / "runtime" / "out" / "run_si216" / "result.json",
            cwd=self.home,
            meta=meta,
        )
        return prompt, meta

    def write_skill(self, frontmatter: str, body: str = "CONTEXT BODY") -> Path:
        path = self.skills / "context-skill" / "SKILL.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "---\nname: context-skill\n"
            "description: Use when context-skill applies.\n"
            "triggers:\n  keywords: [rollback]\n"
            f"{frontmatter}---\n{body}\n",
            encoding="utf-8",
        )
        return path

    def test_context_command_appends_stdout_and_trace_records_bytes(self) -> None:
        path = self.write_skill("context_command: printf hi\n")

        prompt, meta = self.build()

        raw = path.read_text(encoding="utf-8")
        self.assertIn(raw + "hi", prompt)
        item = meta["skill_triggers"][0]
        self.assertEqual(len((raw + "hi").encode("utf-8")), item["bytes"])
        self.assertEqual(2, item["context_bytes"])
        run_trace = trace.RunTrace(self.root / "runtime", "run_si216_ctx")
        run_trace.record_skill_trigger(item)
        line = json.loads(run_trace.path.read_text(encoding="utf-8").splitlines()[0])
        self.assertEqual(item["bytes"], line["bytes"])
        self.assertEqual(2, line["context_bytes"])

    def test_timeout_and_error_leave_body_unchanged(self) -> None:
        path = self.write_skill("context_command: sleep 2\n")
        raw = path.read_text(encoding="utf-8")
        previous = prompts.SKILL_CONTEXT_TIMEOUT
        prompts.SKILL_CONTEXT_TIMEOUT = 0.2
        try:
            prompt, meta = self.build()
        finally:
            prompts.SKILL_CONTEXT_TIMEOUT = previous
        self.assertIn(raw, prompt)
        item = meta["skill_triggers"][0]
        self.assertEqual(path.stat().st_size, item["bytes"])
        self.assertNotIn("context_bytes", item)

        path = self.write_skill("context_command: printf nope; exit 1\n")
        prompt, meta = self.build()
        raw = path.read_text(encoding="utf-8")
        self.assertIn(raw, prompt)
        self.assertNotIn(raw + "nope", prompt)
        item = meta["skill_triggers"][0]
        self.assertEqual(path.stat().st_size, item["bytes"])
        self.assertNotIn("context_bytes", item)

    def test_default_off_is_byte_identical_and_output_is_capped(self) -> None:
        path = self.write_skill("")
        prompt, meta = self.build()
        self.assertEqual(path.stat().st_size, meta["skill_triggers"][0]["bytes"])
        self.assertNotIn("context_bytes", meta["skill_triggers"][0])

        path = self.write_skill(
            "context_command: python3 -c 'print(\"x\" * 5000)'\n"
        )
        prompt, meta = self.build()
        item = meta["skill_triggers"][0]
        self.assertEqual(prompts.SKILL_CONTEXT_BYTES, item["context_bytes"])
        self.assertIn("x" * prompts.SKILL_CONTEXT_BYTES, prompt)
        self.assertNotIn("x" * (prompts.SKILL_CONTEXT_BYTES + 1), prompt)
        self.assertEqual(
            path.stat().st_size + prompts.SKILL_CONTEXT_BYTES, item["bytes"]
        )


class ShippedSkillIndexTests(unittest.TestCase):
    """The served profiles must produce a nonzero index (SI-109 acceptance)."""

    def test_main_ops_pm_have_a_nonzero_index(self) -> None:
        for name in ("main", "ops", "pm"):
            with self.subTest(agent=name):
                agent = AgentConfig(name=name)
                meta: dict = {}
                prompt = prompts.build_prompt(
                    agent=agent,
                    project=None,
                    message={
                        "id": "msg_si109_shipped",
                        "root_id": "root_si109_shipped",
                        "reply_to": None,
                        "sender": "pm@example.com",
                        "type": "task",
                        "priority": 1,
                        "subject": "inspect the index",
                        "body": "Do it.",
                        "refs_json": "{}",
                    },
                    org=Org(
                        agents={name: agent},
                        projects={},
                        schedules=[],
                        defaults={},
                        source=REPO_ROOT / "org.json",
                        prompt={},
                    ),
                    home=REPO_ROOT,
                    result_path=REPO_ROOT / "runtime" / "out" / "run_si109" / "result.json",
                    cwd=REPO_ROOT,
                    meta=meta,
                )
                self.assertGreater(meta["skills_index_items"], 0)
                self.assertIn(HEADING, prompt)


class SkillArgumentsPromptTests(unittest.TestCase):
    """SI-213: skill tool arguments fill ``$ARGUMENTS``/``$N`` in a loaded body."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="si-213-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.home = self.root / "home"
        self.home.mkdir()
        self.agent = AgentConfig(name="ops", role="Org infrastructure engineer")
        self.profile = self.home / "agents" / "ops"
        self.skills = self.profile / ".github" / "skills"
        self.message = {
            "id": "msg_si213",
            "root_id": "root_si213",
            "reply_to": None,
            "sender": "main@example.com",
            "type": "task",
            "priority": 1,
            "subject": "do the task",
            "body": "Do it.",
            "refs_json": "{}",
        }

    def write_skill(self, name: str, body: str, trigger: str = "") -> Path:
        path = self.skills / name / "SKILL.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        extra = f"triggers:\n  keywords: [{trigger}]\n" if trigger else ""
        path.write_text(
            f"---\nname: {name}\ndescription: Use when {name} applies.\n"
            f"{extra}---\n{body}",
            encoding="utf-8",
        )
        return path

    def load(
        self,
        tracker: prompts.SkillBodyLoads,
        name: str,
        arguments: dict | None = None,
        call_id: str = "c1",
    ) -> dict | None:
        args: dict = {"skill": name}
        if arguments is not None:
            args.update(arguments)
        tracker.observe_start(
            {
                "type": "tool.execution_start",
                "data": {
                    "toolCallId": call_id,
                    "toolName": "skill",
                    "arguments": args,
                },
            },
            {},
        )
        return tracker.observe_complete(
            {
                "type": "tool.execution_complete",
                "data": {"toolCallId": call_id, "success": True},
            },
            {},
        )

    def build(self, message: dict | None = None) -> tuple[str, dict]:
        meta: dict = {}
        prompt = prompts.build_prompt(
            agent=self.agent,
            project=None,
            message=message or self.message,
            org=Org(
                agents={self.agent.name: self.agent},
                projects={},
                schedules=[],
                defaults={},
                source=self.root / "org.json",
                prompt={},
            ),
            home=self.home,
            result_path=self.home / "runtime" / "out" / "run_si213" / "result.json",
            cwd=self.home,
            meta=meta,
        )
        return prompt, meta

    def test_tool_arguments_substitute_arguments_and_record_loaded_bytes(self) -> None:
        path = self.write_skill("fix-issue", "Fix $ARGUMENTS\n")
        tracker = prompts.SkillBodyLoads(self.profile, self.home, 4000)

        outcome = self.load(tracker, "fix-issue", {"arguments": "123"})

        self.assertIsNotNone(outcome)
        expected = path.read_text(encoding="utf-8").replace("$ARGUMENTS", "123")
        self.assertEqual(len(expected.encode("utf-8")), outcome["load"]["bytes"])
        self.assertNotEqual(path.stat().st_size, outcome["load"]["bytes"])
        body, _, _ = prompts._skill_body_text(path, 4000, "123")
        self.assertIn("Fix 123", body)
        self.assertEqual(["fix-issue"], tracker.summary()["skills"])

    def test_dollar_zero_and_dollar_one_are_positional(self) -> None:
        path = self.write_skill("branch", "For $0 on $1\n")
        tracker = prompts.SkillBodyLoads(self.profile, self.home, 4000)

        outcome = self.load(tracker, "branch", {"arguments": "issue main"})

        expected = path.read_text(encoding="utf-8").replace("$0", "issue").replace(
            "$1", "main"
        )
        self.assertEqual(len(expected.encode("utf-8")), outcome["load"]["bytes"])
        body, _, _ = prompts._skill_body_text(path, 4000, "issue main")
        self.assertIn("For issue on main", body)

    def test_no_placeholder_appends_arguments_line(self) -> None:
        self.write_skill("plain", "PLAIN BODY\n")
        tracker = prompts.SkillBodyLoads(self.profile, self.home, 4000)

        outcome = self.load(tracker, "plain", {"arguments": "123"})

        path = self.skills / "plain" / "SKILL.md"
        expected = path.read_text(encoding="utf-8").rstrip("\n") + "\n\nARGUMENTS: 123\n"
        self.assertEqual(len(expected.encode("utf-8")), outcome["load"]["bytes"])

    def test_no_arguments_keeps_body_byte_identical(self) -> None:
        path = self.write_skill("fix-issue", "Fix $ARGUMENTS\n")
        tracker = prompts.SkillBodyLoads(self.profile, self.home, 4000)

        outcome = self.load(tracker, "fix-issue")

        self.assertEqual(path.stat().st_size, outcome["load"]["bytes"])
        body, size, truncated = prompts._skill_body_text(path, 4000)
        self.assertEqual(path.read_text(encoding="utf-8"), body)
        self.assertEqual(path.stat().st_size, size)
        self.assertFalse(truncated)

    def test_cap_is_still_skill_bytes_after_substitution(self) -> None:
        path = self.write_skill("capped", "Fix $ARGUMENTS\n")
        body, size, truncated = prompts._skill_body_text(path, 120, "X" * 500)
        self.assertLessEqual(size, 120)
        self.assertLessEqual(len(body.encode("utf-8")), 120)
        self.assertTrue(truncated)

        tracker = prompts.SkillBodyLoads(self.profile, self.home, 120)
        outcome = self.load(tracker, "capped", {"arguments": "X" * 500})
        self.assertLessEqual(outcome["load"]["bytes"], 120)
        self.assertTrue(outcome["load"]["truncated"])

    def test_task_slash_arguments_fill_the_triggered_body(self) -> None:
        self.write_skill("fix-issue", "Fix $ARGUMENTS\n", trigger="fix-issue")
        message = {**self.message, "subject": "work the ticket", "body": "/fix-issue 123"}

        prompt, meta = self.build(message)

        self.assertIn("Fix 123", prompt)
        self.assertNotIn("Fix $ARGUMENTS", prompt)
        self.assertEqual(1, meta["triggered_skill_items"])
        self.assertIn("Fix 123", prompt)

        without = {**self.message, "subject": "work the ticket", "body": "/fix-issue"}
        bare, _ = self.build(without)
        self.assertIn("Fix $ARGUMENTS", bare)


if __name__ == "__main__":
    unittest.main()
