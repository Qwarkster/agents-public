"""Lifecycle hooks (SI-016): config, dispatcher, trace capture and run wiring.

Run with:  python3 -m unittest system.tests.test_hooks -v
"""

from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import context_budget, db, hooks, inbox, prompts, runner, trace  # noqa: E402
from agentsctl.config import (  # noqa: E402
    AgentConfig,
    ConfigError,
    Org,
    ProjectConfig,
    Settings,
)
from agentsctl.models import AgentResult, Envelope  # noqa: E402


def _write_script(root: Path, name: str, body: str) -> Path:
    path = root / name
    path.write_text(body, encoding="utf-8")
    return path


def _hook_command(root: Path, out: Path, exit_code: int = 0, sleep: float = 0) -> str:
    """Hook command that appends its stdin payload to ``out``."""
    script = _write_script(
        root,
        f"hook_{abs(hash((str(out), exit_code, sleep)))}.py",
        "import json, sys, time\n"
        "data = sys.stdin.read()\n"
        "open(sys.argv[1], 'a', encoding='utf-8').write(data + '\\n')\n"
        f"time.sleep({sleep})\n"
        "print('hook.stdout')\n"
        "sys.stderr.write('hook.stderr\\n')\n"
        f"sys.exit({exit_code})\n",
    )
    return f"{sys.executable} {script} {out}"


class HookConfigTests(unittest.TestCase):
    def _load(self, extra: dict) -> Org:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "org.json"
        data = {"agents": {"main": {"role": "Chief of Staff"}}, "projects": {}, "schedules": []}
        data.update(extra)
        path.write_text(json.dumps(data), encoding="utf-8")
        return Org.load(path)

    def test_missing_hooks_key_is_empty(self) -> None:
        self.assertEqual(self._load({}).hooks, {})

    def test_empty_hooks_map_is_empty(self) -> None:
        self.assertEqual(self._load({"hooks": {}}).hooks, {})

    def test_message_start_context_is_off_by_default(self) -> None:
        self.assertIsNone(self._load({}).message_start_context)

    def test_message_start_context_parses_true_and_object(self) -> None:
        org = self._load({"hooks": {"message_start_context": True}})
        self.assertEqual(
            hooks.MESSAGE_START_CONTEXT_DEFAULT_BYTES, org.message_start_context.max_bytes
        )
        self.assertEqual(600, org.message_start_context.max_bytes)
        self.assertNotIn("message_start_context", org.hooks)
        org = self._load({"hooks": {"message_start_context": {"max_bytes": 900}}})
        self.assertEqual(900, org.message_start_context.max_bytes)
        self.assertIsNone(
            self._load({"hooks": {"message_start_context": False}}).message_start_context
        )

    def test_message_start_context_rejects_bad_shapes(self) -> None:
        for raw in ({"max_bytes": 5000}, {"max_bytes": 0}, {"enabled": "yes"}, "yes"):
            with self.assertRaises(ConfigError, msg=str(raw)):
                self._load({"hooks": {"message_start_context": raw}})

    def test_tool_post_context_is_off_by_default(self) -> None:
        self.assertIsNone(self._load({}).tool_post_context)
        self.assertIsNone(
            self._load({"hooks": {"tool.post": ["audit"]}}).tool_post_context
        )

    def test_tool_post_context_parses_true_and_object(self) -> None:
        org = self._load({"hooks": {"tool_post_context": True}})
        self.assertEqual(
            hooks.TOOL_POST_CONTEXT_DEFAULT_BYTES, org.tool_post_context.max_bytes
        )
        self.assertEqual(600, org.tool_post_context.max_bytes)
        self.assertNotIn("tool_post_context", org.hooks)
        org = self._load({"hooks": {"tool_post_context": {"max_bytes": 900}}})
        self.assertEqual(900, org.tool_post_context.max_bytes)
        self.assertIsNone(
            self._load({"hooks": {"tool_post_context": False}}).tool_post_context
        )

    def test_tool_post_context_rejects_bad_shapes(self) -> None:
        for raw in ({"max_bytes": 5000}, {"max_bytes": 0}, {"enabled": "yes"}, "yes"):
            with self.assertRaises(ConfigError, msg=str(raw)):
                self._load({"hooks": {"tool_post_context": raw}})

    def test_hooks_parse_string_and_list(self) -> None:
        org = self._load(
            {
                "hooks": {
                    "message.start": "audit-start",
                    "tool.post": ["audit-tool", "notify"],
                    "run.end": [],
                }
            }
        )
        self.assertEqual(org.hooks["message.start"], ["audit-start"])
        self.assertEqual(org.hooks["tool.post"], ["audit-tool", "notify"])
        self.assertNotIn("run.end", org.hooks)

    def test_unknown_hook_event_is_rejected(self) -> None:
        with self.assertRaises(ConfigError):
            self._load({"hooks": {"message.stop": ["x"]}})

    def test_non_string_hook_is_rejected(self) -> None:
        with self.assertRaises(ConfigError):
            self._load({"hooks": {"tool.post": [1]}})

    def test_hook_object_parses_on_failure_and_defaults_fail_open(self) -> None:
        org = self._load(
            {
                "hooks": {
                    "tool.pre": [
                        "plain-hook",
                        {"command": "guarded-hook", "on_failure": "block"},
                        {"command": "defaulted-hook"},
                    ]
                }
            }
        )
        self.assertEqual(
            org.hooks["tool.pre"], ["plain-hook", "guarded-hook", "defaulted-hook"]
        )
        self.assertEqual(
            [entry.on_failure for entry in org.hooks["tool.pre"]],
            ["allow", "block", "allow"],
        )
        single = self._load(
            {"hooks": {"tool.pre": {"command": "only", "on_failure": "block"}}}
        )
        self.assertEqual(single.hooks["tool.pre"], ["only"])
        self.assertEqual(single.hooks["tool.pre"][0].on_failure, "block")

    def test_hook_object_rejects_bad_shapes(self) -> None:
        for raw in (
            {"command": "x", "on_failure": "open"},
            {"command": "x", "on_failure": True},
            {"command": ""},
            {"on_failure": "block"},
            {"command": "x", "extra": 1},
            {"command": "x", "match": ""},
            {"command": "x", "match": []},
            {"command": "x", "match": [1]},
            {"command": "x", "match": True},
            {"command": "x", "if": ""},
            {"command": "x", "if": []},
            {"command": "x", "if": [1]},
            {"command": "x", "if": "("},
            1,
        ):
            with self.assertRaises(ConfigError, msg=str(raw)):
                self._load({"hooks": {"tool.pre": [raw]}})

    def test_hook_object_parses_timeout_and_defaults_to_five(self) -> None:
        org = self._load(
            {
                "hooks": {
                    "tool.pre": [
                        {"command": "slow", "timeout": 10},
                        {"command": "default"},
                        {"command": "fractional", "timeout": 1.5},
                    ]
                }
            }
        )
        entries = org.hooks["tool.pre"]
        self.assertEqual([entry.timeout for entry in entries], [10.0, 5.0, 1.5])

    def test_hook_object_rejects_bad_timeout(self) -> None:
        for raw in (0, 601, -1, 0.5, 600.1, "5", True, None, []):
            with self.assertRaises(ConfigError, msg=str(raw)):
                self._load(
                    {"hooks": {"tool.pre": [{"command": "x", "timeout": raw}]}}
                )

    def test_hook_object_parses_match_and_if_filters(self) -> None:
        org = self._load(
            {
                "hooks": {
                    "tool.pre": [
                        {
                            "command": "filtered",
                            "match": ["bash", "edit*"],
                            "if": "git\\s+push",
                        },
                        {"command": "name-only", "match": "bash"},
                        {"command": "args-only", "if": ["rm -rf", "force"]},
                    ]
                }
            }
        )
        filtered, name_only, args_only = org.hooks["tool.pre"]
        self.assertEqual(filtered, "filtered")
        self.assertEqual(filtered.match, ("bash", "edit*"))
        self.assertEqual(
            [pattern.pattern for pattern in filtered.if_patterns], ["git\\s+push"]
        )
        self.assertEqual(name_only.match, ("bash",))
        self.assertIsNone(name_only.if_patterns)
        self.assertIsNone(args_only.match)
        self.assertEqual(
            [pattern.pattern for pattern in args_only.if_patterns],
            ["rm -rf", "force"],
        )
        plain = self._load({"hooks": {"tool.pre": ["plain"]}}).hooks["tool.pre"][0]
        self.assertIsNone(plain.match)
        self.assertIsNone(plain.if_patterns)


class AgentScopedHookConfigTests(unittest.TestCase):
    """SI-220: ``agents.<name>.hooks`` validates like org hooks, per agent."""

    def _load(self, data: dict) -> Org:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "org.json"
        if "agents" not in data:
            data = {**data, "agents": {"main": {"role": "Chief of Staff"}}}
        data.setdefault("projects", {})
        data.setdefault("schedules", [])
        path.write_text(json.dumps(data), encoding="utf-8")
        return Org.load(path)

    def test_absent_agent_hooks_is_empty_and_org_hooks_unchanged(self) -> None:
        org = self._load({"hooks": {"message.start": ["org-start"]}})
        self.assertEqual(org.hooks["message.start"], ["org-start"])
        self.assertEqual(org.agent("main").hooks, {})

    def test_agent_hooks_parse_like_org_hooks(self) -> None:
        org = self._load(
            {
                "hooks": {"message.start": ["org-start"]},
                "agents": {
                    "main": {
                        "role": "Chief of Staff",
                        "hooks": {
                            "message.start": [
                                "agent-start",
                                {
                                    "command": "guarded",
                                    "on_failure": "block",
                                    "match": "bash",
                                    "if": "git",
                                    "timeout": 10,
                                },
                            ],
                            "tool.pre": {"command": "one", "async": True},
                            "run.end": [],
                        },
                    },
                    "other": {"role": "Other"},
                },
            }
        )
        self.assertEqual(org.hooks["message.start"], ["org-start"])
        self.assertEqual(org.hooks["message.start"][0].source, "org")
        agent_hooks = org.agent("main").hooks
        self.assertEqual(
            agent_hooks["message.start"], ["agent-start", "guarded"]
        )
        self.assertEqual(
            [entry.source for entry in agent_hooks["message.start"]],
            ["agent", "agent"],
        )
        guarded = agent_hooks["message.start"][1]
        self.assertEqual(guarded.on_failure, "block")
        self.assertEqual(guarded.match, ("bash",))
        self.assertEqual([p.pattern for p in guarded.if_patterns], ["git"])
        self.assertEqual(guarded.timeout, 10.0)
        self.assertEqual(agent_hooks["tool.pre"][0].async_mode, True)
        self.assertNotIn("run.end", agent_hooks)
        self.assertEqual(org.agent("other").hooks, {})

    def test_agent_hooks_reject_bad_shapes_like_org_hooks(self) -> None:
        for raw in (
            {"message.stop": ["x"]},
            {"tool.pre": [1]},
            {"tool.pre": [{"command": "x", "on_failure": "open"}]},
            {"tool.pre": [{"command": "x", "extra": 1}]},
            {"tool.pre": [{"command": "x", "timeout": 0}]},
            {"tool.pre": [{"command": "x", "async": True, "on_failure": "block"}]},
            {"command": ""},
            ["tool.pre"],
            "not-an-object",
        ):
            with self.assertRaises(ConfigError, msg=str(raw)):
                self._load(
                    {"agents": {"main": {"role": "Chief of Staff", "hooks": raw}}}
                )


class AgentScopedHookRunTests(unittest.TestCase):
    """SI-220: org + one agent's hooks at runtime, source traced per hook."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.settings = Settings(home=self.root, file_env={}, env={})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def _runner(self, hooks_raw, agent):
        run_trace = trace.RunTrace(self.settings.runtime_dir, "run_si220", "msg_si220")
        return runner._hook_runner(
            hooks_raw,
            settings=self.settings,
            run_id="run_si220",
            message={"id": "msg_si220"},
            agent=agent,
            conn=self.conn,
            run_trace=run_trace,
        )

    def _trace_entries(self) -> list[dict]:
        return trace.read_trace(self.settings.runtime_dir, "run_si220")

    def test_agent_run_applies_org_plus_agent_hooks_with_source(self) -> None:
        out = self.root / "events.jsonl"
        org_hook = _hook_command(self.root, out)
        agent_script = _write_script(
            self.root,
            "agent_hook.py",
            "import json, sys\n"
            "data = sys.stdin.read()\n"
            f"open({str(self.root / 'agent.jsonl')!r}, 'a', encoding='utf-8').write(data + '\\n')\n"
            "print('agent.stdout')\n",
        )
        agent = AgentConfig(
            name="main",
            role="Chief of Staff",
            hooks={"message.start": [f"{sys.executable} {agent_script}"]},
        )
        hook_runner = self._runner({"message.start": [org_hook]}, agent)
        results = hook_runner.fire("message.start", {"agent": "main"})
        self.assertEqual([r["status"] for r in results], ["ok", "ok"])
        self.assertEqual([r["source"] for r in results], ["org", "agent"])
        entries = [
            e for e in self._trace_entries() if e.get("step") == "hook.message.start"
        ]
        self.assertEqual([e["source"] for e in entries], ["org", "agent"])
        self.assertIn("agent.stdout", entries[1]["stdout"])
        payload = json.loads(
            (self.root / "agent.jsonl").read_text(encoding="utf-8").strip()
        )
        self.assertEqual(payload["event"], "message.start")
        rows = self.conn.execute(
            "SELECT detail_json FROM audit WHERE action = 'hook.message.start'"
        ).fetchall()
        self.assertEqual(
            [json.loads(row[0])["source"] for row in rows], ["org", "agent"]
        )

    def test_other_agent_run_sees_only_org_hooks(self) -> None:
        out = self.root / "events.jsonl"
        agent_script = _write_script(
            self.root,
            "agent_hook_other.py",
            "import sys\nsys.stdin.read()\nopen(sys.argv[1], 'a', encoding='utf-8').write('ran')\n",
        )
        marker = self.root / "agent-ran.txt"
        agent = AgentConfig(
            name="main",
            role="Chief of Staff",
            hooks={"message.start": [f"{sys.executable} {agent_script} {marker}"]},
        )
        other = AgentConfig(name="other", role="Other")
        # Same config loaded for main, but the run is for another agent.
        self._runner({"message.start": [_hook_command(self.root, out)]}, other)
        results = self._runner(
            {"message.start": [_hook_command(self.root, out)]}, other
        ).fire("message.start", {"agent": "other"})
        self.assertEqual([r["source"] for r in results], ["org"])
        self.assertFalse(marker.exists())
        entries = [
            e for e in self._trace_entries() if e.get("step") == "hook.message.start"
        ]
        self.assertEqual([e["source"] for e in entries], ["org"])

    def test_absent_agent_hooks_leave_orchestration_identical(self) -> None:
        out = self.root / "events.jsonl"
        hooks_raw = {"message.start": [_hook_command(self.root, out)]}
        baseline = self._runner(hooks_raw, AgentConfig(name="main", role="Chief"))
        baseline_results = baseline.fire("message.start", {"agent": "main"})
        baseline_entries = self._trace_entries()
        # A second runner in the same trace with no agent hooks, and a third
        # with an empty hooks map, both dispatch exactly the org hook.
        again = self._runner(hooks_raw, AgentConfig(name="main", role="Chief"))
        again_results = again.fire("message.start", {"agent": "main"})
        empty = self._runner(
            hooks_raw, AgentConfig(name="main", role="Chief", hooks={})
        )
        empty_results = empty.fire("message.start", {"agent": "main"})
        again_entries = self._trace_entries()
        shape = lambda results: [
            (r["event"], r["status"], r["exit_code"], r["source"]) for r in results
        ]
        self.assertEqual(shape(baseline_results), [("message.start", "ok", 0, "org")])
        self.assertEqual(shape(baseline_results), shape(again_results))
        self.assertEqual(shape(baseline_results), shape(empty_results))
        self.assertEqual([e["source"] for e in baseline_entries], ["org"])
        self.assertEqual([e["source"] for e in again_entries], ["org", "org", "org"])


class ProjectScopedHookConfigTests(unittest.TestCase):
    """SI-243: ``projects.<slug>.hooks`` validates like org hooks, per project."""

    def _load(self, data: dict) -> Org:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "org.json"
        if "agents" not in data:
            data = {**data, "agents": {"main": {"role": "Chief of Staff"}}}
        data.setdefault("projects", {})
        data.setdefault("schedules", [])
        path.write_text(json.dumps(data), encoding="utf-8")
        return Org.load(path)

    def test_absent_project_hooks_is_empty_and_org_hooks_unchanged(self) -> None:
        org = self._load(
            {
                "hooks": {"message.start": ["org-start"]},
                "projects": {"agents": {"repo": "Qwarkster/agents"}},
            }
        )
        self.assertEqual(org.hooks["message.start"], ["org-start"])
        self.assertEqual(org.project("agents").hooks, {})

    def test_project_hooks_parse_like_org_hooks(self) -> None:
        org = self._load(
            {
                "hooks": {"message.start": ["org-start"]},
                "projects": {
                    "agents": {
                        "repo": "Qwarkster/agents",
                        "hooks": {
                            "message.start": [
                                "project-start",
                                {
                                    "command": "guarded",
                                    "on_failure": "block",
                                    "match": "bash",
                                    "if": "git",
                                    "timeout": 10,
                                },
                            ],
                            "tool.pre": {"command": "one", "async": True},
                            "run.end": [],
                        },
                    },
                    "delve": {"repo": "example-org/delve"},
                },
            }
        )
        self.assertEqual(org.hooks["message.start"], ["org-start"])
        self.assertEqual(org.hooks["message.start"][0].source, "org")
        project_hooks = org.project("agents").hooks
        self.assertEqual(
            project_hooks["message.start"], ["project-start", "guarded"]
        )
        self.assertEqual(
            [entry.source for entry in project_hooks["message.start"]],
            ["project", "project"],
        )
        self.assertEqual(
            [entry.project for entry in project_hooks["message.start"]],
            ["agents", "agents"],
        )
        guarded = project_hooks["message.start"][1]
        self.assertEqual(guarded.on_failure, "block")
        self.assertEqual(guarded.match, ("bash",))
        self.assertEqual([p.pattern for p in guarded.if_patterns], ["git"])
        self.assertEqual(guarded.timeout, 10.0)
        self.assertEqual(project_hooks["tool.pre"][0].async_mode, True)
        self.assertNotIn("run.end", project_hooks)
        self.assertEqual(org.project("delve").hooks, {})

    def test_project_hooks_accept_all_lifecycle_events(self) -> None:
        events = {
            name: [f"hook-{name}"] for name in hooks.HOOK_EVENTS
        }
        org = self._load(
            {"projects": {"agents": {"repo": "Qwarkster/agents", "hooks": events}}}
        )
        self.assertEqual(set(org.project("agents").hooks), set(hooks.HOOK_EVENTS))

    def test_project_hooks_reject_bad_shapes_like_org_hooks(self) -> None:
        for raw in (
            {"message.stop": ["x"]},
            {"tool.pre": [1]},
            {"tool.pre": [{"command": "x", "on_failure": "open"}]},
            {"tool.pre": [{"command": "x", "extra": 1}]},
            {"tool.pre": [{"command": "x", "timeout": 0}]},
            {"tool.pre": [{"command": "x", "async": True, "on_failure": "block"}]},
            {"command": ""},
            ["tool.pre"],
            "not-an-object",
        ):
            with self.assertRaises(ConfigError, msg=str(raw)) as ctx:
                self._load(
                    {
                        "projects": {
                            "agents": {
                                "repo": "Qwarkster/agents",
                                "hooks": raw,
                            }
                        }
                    }
                )
            self.assertIn("projects.agents.hooks", str(ctx.exception))


class ProjectScopedHookRunTests(unittest.TestCase):
    """SI-243: org + matching project's hooks at runtime, source/slug traced."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.settings = Settings(home=self.root, file_env={}, env={})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def _runner(self, hooks_raw, project):
        run_trace = trace.RunTrace(self.settings.runtime_dir, "run_si243", "msg_si243")
        return runner._hook_runner(
            hooks_raw,
            settings=self.settings,
            run_id="run_si243",
            message={"id": "msg_si243"},
            project=project,
            conn=self.conn,
            run_trace=run_trace,
        )

    def _trace_entries(self) -> list[dict]:
        return trace.read_trace(self.settings.runtime_dir, "run_si243")

    def test_project_run_applies_org_plus_project_hooks_with_source(self) -> None:
        out = self.root / "events.jsonl"
        org_hook = _hook_command(self.root, out)
        project_script = _write_script(
            self.root,
            "project_hook.py",
            "import json, sys\n"
            "data = sys.stdin.read()\n"
            f"open({str(self.root / 'project.jsonl')!r}, 'a', encoding='utf-8').write(data + '\\n')\n"
            "print('project.stdout')\n",
        )
        project = ProjectConfig(
            slug="agents",
            repo="Qwarkster/agents",
            hooks={"message.start": [f"{sys.executable} {project_script}"]},
        )
        hook_runner = self._runner({"message.start": [org_hook]}, project)
        results = hook_runner.fire("message.start", {"agent": "main"})
        self.assertEqual([r["status"] for r in results], ["ok", "ok"])
        self.assertEqual([r["source"] for r in results], ["org", "project"])
        self.assertEqual([r.get("project") for r in results], [None, "agents"])
        entries = [
            e for e in self._trace_entries() if e.get("step") == "hook.message.start"
        ]
        self.assertEqual([e["source"] for e in entries], ["org", "project"])
        self.assertEqual(entries[1]["project"], "agents")
        self.assertNotIn("project", entries[0])
        self.assertIn("project.stdout", entries[1]["stdout"])
        payload = json.loads(
            (self.root / "project.jsonl").read_text(encoding="utf-8").strip()
        )
        self.assertEqual(payload["event"], "message.start")
        rows = self.conn.execute(
            "SELECT detail_json FROM audit WHERE action = 'hook.message.start'"
        ).fetchall()
        details = [json.loads(row[0]) for row in rows]
        self.assertEqual([d["source"] for d in details], ["org", "project"])
        self.assertEqual(details[1]["project"], "agents")
        self.assertNotIn("project", details[0])

    def test_untagged_run_sees_only_org_hooks(self) -> None:
        out = self.root / "events.jsonl"
        org_hook = _hook_command(self.root, out)
        hook_runner = self._runner({"message.start": [org_hook]}, None)
        results = hook_runner.fire("message.start", {"agent": "main"})
        self.assertEqual([r["source"] for r in results], ["org"])
        entries = [
            e for e in self._trace_entries() if e.get("step") == "hook.message.start"
        ]
        self.assertEqual([e["source"] for e in entries], ["org"])
        self.assertFalse(any("project" in e for e in entries))

    def test_absent_project_hooks_leave_orchestration_identical(self) -> None:
        out = self.root / "events.jsonl"
        hooks_raw = {"message.start": [_hook_command(self.root, out)]}
        tagged = self._runner(
            hooks_raw, ProjectConfig(slug="agents", repo="Qwarkster/agents")
        )
        tagged_results = tagged.fire("message.start", {"agent": "main"})
        tagged_entries = self._trace_entries()
        untagged = self._runner(
            hooks_raw, ProjectConfig(slug="delve", repo="example-org/delve")
        )
        untagged_results = untagged.fire("message.start", {"agent": "main"})
        untagged_entries = self._trace_entries()
        shape = lambda results: [
            (r["event"], r["status"], r["exit_code"], r["source"])
            for r in results
        ]
        self.assertEqual(
            shape(tagged_results), [("message.start", "ok", 0, "org")]
        )
        self.assertEqual(shape(tagged_results), shape(untagged_results))
        self.assertEqual([e["source"] for e in tagged_entries], ["org"])
        self.assertEqual([e["source"] for e in untagged_entries], ["org", "org"])
        self.assertFalse(any("project" in e for e in tagged_entries))


class HookRunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.trace_writer = trace.RunTrace(self.root / "runtime", "run_1", "msg_1")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _entries(self) -> list[dict]:
        return trace.read_trace(self.root / "runtime", "run_1")

    def test_no_hooks_is_a_noop(self) -> None:
        runner_ = hooks.HookRunner({}, self.trace_writer)
        self.assertEqual(runner_.fire("message.start", {}), [])
        self.assertEqual(self._entries(), [])

    def test_successful_hook_receives_payload_and_is_traced(self) -> None:
        out = self.root / "events.jsonl"
        runner_ = hooks.HookRunner(
            {"message.start": [_hook_command(self.root, out)]}, self.trace_writer
        )
        results = runner_.fire("message.start", {"agent": "ops"})
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["status"], "ok")
        payload = json.loads(out.read_text(encoding="utf-8").strip())
        self.assertEqual(payload["event"], "message.start")
        self.assertEqual(payload["run_id"], "run_1")
        self.assertEqual(payload["message_id"], "msg_1")
        self.assertEqual(payload["agent"], "ops")
        self.assertTrue(payload["ts"])
        entries = self._entries()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["step"], "hook.message.start")
        self.assertEqual(entries[0]["status"], "ok")
        self.assertIn("hook.stdout", entries[0]["stdout"])
        self.assertIn("hook.stderr", entries[0]["stderr"])

    def test_non_zero_exit_is_recorded_and_does_not_stop_later_hooks(self) -> None:
        out = self.root / "events.jsonl"
        command = _hook_command(self.root, out, exit_code=7)
        runner_ = hooks.HookRunner({"tool.post": [command, command]}, self.trace_writer)
        results = runner_.fire("tool.post", {"tool": "bash"})
        self.assertEqual([r["status"] for r in results], ["error", "error"])
        self.assertEqual([r["exit_code"] for r in results], [7, 7])
        self.assertEqual(len(self._entries()), 2)

    def test_timeout_kills_hook_and_is_recorded(self) -> None:
        out = self.root / "events.jsonl"
        command = _hook_command(self.root, out, sleep=3)
        runner_ = hooks.HookRunner({"run.end": [command]}, self.trace_writer, timeout=0.2)
        started = time.monotonic()
        results = runner_.fire("run.end", {"status": "done"})
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 2.0)
        self.assertEqual(results[0]["status"], "timeout")
        self.assertIn("timeout", results[0]["stderr"])
        entry = self._entries()[0]
        self.assertEqual(entry["status"], "timeout")
        self.assertEqual(entry["step"], "hook.run.end")

    def test_per_hook_timeout_overrides_runner_default_and_is_traced(self) -> None:
        out = self.root / "events.jsonl"
        command = _hook_command(self.root, out, sleep=0.6)
        runner_ = hooks.HookRunner(
            {"run.end": [{"command": command, "timeout": 1}]},
            self.trace_writer,
            timeout=0.2,
        )
        results = runner_.fire("run.end", {"status": "done"})
        self.assertEqual(results[0]["status"], "ok")
        self.assertEqual(results[0]["timeout"], 1.0)
        entry = self._entries()[0]
        self.assertEqual(entry["status"], "ok")
        self.assertEqual(entry["timeout"], 1.0)

    def test_per_hook_timeout_kills_slow_hook_at_its_own_cutoff(self) -> None:
        out = self.root / "events.jsonl"
        command = _hook_command(self.root, out, sleep=2)
        runner_ = hooks.HookRunner(
            {"run.end": [{"command": command, "timeout": 1}]},
            self.trace_writer,
        )
        started = time.monotonic()
        results = runner_.fire("run.end", {"status": "done"})
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 1.8)
        self.assertEqual(results[0]["status"], "timeout")
        self.assertIn("1s timeout", results[0]["stderr"])
        self.assertEqual(results[0]["timeout"], 1.0)
        entry = self._entries()[0]
        self.assertEqual(entry["status"], "timeout")
        self.assertEqual(entry["timeout"], 1.0)

    def test_absent_hook_timeout_uses_five_seconds_and_keeps_trace_bytes(self) -> None:
        out = self.root / "events.jsonl"
        command = _hook_command(self.root, out)
        runner_ = hooks.HookRunner({"run.end": [{"command": command}]}, self.trace_writer)
        self.assertEqual(runner_.hooks["run.end"][0].timeout, 5.0)
        results = runner_.fire("run.end", {"status": "done"})
        self.assertEqual(results[0]["status"], "ok")
        self.assertNotIn("timeout", results[0])
        self.assertNotIn("timeout", self._entries()[0])
        self.assertNotIn("timeout", json.dumps(self._entries()[0]))

    def test_on_result_callback_observes_failures(self) -> None:
        seen: list[dict] = []
        out = self.root / "events.jsonl"
        runner_ = hooks.HookRunner(
            {"tool.post": [_hook_command(self.root, out, exit_code=2)]},
            self.trace_writer,
            on_result=seen.append,
        )
        runner_.fire("tool.post", {})
        self.assertEqual(seen[0]["status"], "error")


class HookMatcherTests(unittest.TestCase):
    """SI-170: tool-name and argument filters on ``tool.*`` hook entries."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.trace_writer = trace.RunTrace(self.root / "runtime", "run_1", "msg_1")
        self.out = self.root / "events.jsonl"
        self.command = _hook_command(self.root, self.out)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _events(self) -> list[dict]:
        if not self.out.exists():
            return []
        return [
            json.loads(line)
            for line in self.out.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def test_match_list_spawns_only_for_matching_tool(self) -> None:
        seen: list[dict] = []
        runner_ = hooks.HookRunner(
            {"tool.pre": [{"command": self.command, "match": ["bash"]}]},
            self.trace_writer,
            on_result=seen.append,
        )
        results = runner_.fire(
            "tool.pre", {"tool": "edit", "arguments": {"path": "a.py"}}
        )
        self.assertEqual(results, [])
        self.assertEqual(seen, [])
        self.assertEqual(self._events(), [])
        hook_steps = [
            entry
            for entry in trace.read_trace(self.root / "runtime", "run_1")
            if str(entry.get("step") or "").startswith("hook.")
        ]
        self.assertEqual(hook_steps, [])

        results = runner_.fire(
            "tool.pre", {"tool": "bash", "arguments": {"command": "true"}}
        )
        self.assertEqual(len(results), 1)
        self.assertEqual(len(seen), 1)
        self.assertEqual([e["tool"] for e in self._events()], ["bash"])

    def test_plain_string_hook_is_unfiltered_command_not_pattern(self) -> None:
        runner_ = hooks.HookRunner(
            {"tool.pre": [self.command]}, self.trace_writer
        )
        runner_.fire("tool.pre", {"tool": "bash", "arguments": {"command": "true"}})
        runner_.fire("tool.pre", {"tool": "edit", "arguments": {"path": "a.py"}})
        self.assertEqual([e["tool"] for e in self._events()], ["bash", "edit"])

    def test_match_filters_tool_post_independently(self) -> None:
        runner_ = hooks.HookRunner(
            {
                "tool.pre": [{"command": self.command, "match": ["bash"]}],
                "tool.post": [{"command": self.command, "match": ["bash"]}],
            },
            self.trace_writer,
        )
        runner_.fire("tool.pre", {"tool": "edit", "arguments": {"path": "a.py"}})
        runner_.fire("tool.post", {"tool": "edit", "status": "ok"})
        self.assertEqual(self._events(), [])
        runner_.fire("tool.pre", {"tool": "bash", "arguments": {"command": "true"}})
        runner_.fire("tool.post", {"tool": "bash", "status": "ok"})
        self.assertEqual(
            [e["event"] for e in self._events()], ["tool.pre", "tool.post"]
        )

    def test_if_filters_arguments_for_pre_and_post(self) -> None:
        runner_ = hooks.HookRunner(
            {"tool.pre": [{"command": self.command, "if": r"git\s+push"}],
             "tool.post": [{"command": self.command, "if": r"git\s+push"}]},
            self.trace_writer,
        )
        runner_.fire(
            "tool.pre",
            {"tool": "bash", "call_id": "c1", "arguments": {"command": "git status"}},
        )
        self.assertEqual(self._events(), [])
        runner_.fire(
            "tool.pre",
            {"tool": "bash", "call_id": "c2",
             "arguments": {"command": "git push origin feature"}},
        )
        runner_.fire("tool.post", {"tool": "bash", "call_id": "c2", "status": "ok"})
        runner_.fire("tool.post", {"tool": "bash", "call_id": "c1", "status": "ok"})
        self.assertEqual(
            [e["event"] for e in self._events()], ["tool.pre", "tool.post"]
        )
        self.assertEqual(self._events()[0]["arguments"]["command"], "git push origin feature")

    def test_match_and_if_must_both_match(self) -> None:
        runner_ = hooks.HookRunner(
            {"tool.pre": [{"command": self.command, "match": ["bash"], "if": "git"}]},
            self.trace_writer,
        )
        runner_.fire("tool.pre", {"tool": "edit", "arguments": {"command": "git status"}})
        runner_.fire("tool.pre", {"tool": "bash", "arguments": {"command": "ls"}})
        self.assertEqual(self._events(), [])
        runner_.fire("tool.pre", {"tool": "bash", "arguments": {"command": "git status"}})
        self.assertEqual(len(self._events()), 1)

    def test_bash_string_arguments_are_matched_directly(self) -> None:
        runner_ = hooks.HookRunner(
            {"tool.pre": [{"command": self.command, "if": "push"}]},
            self.trace_writer,
        )
        runner_.fire("tool.pre", {"tool": "bash", "arguments": "git status"})
        runner_.fire("tool.pre", {"tool": "bash", "arguments": "git push"})
        self.assertEqual(
            [e["arguments"] for e in self._events()], ["git push"]
        )


class HookOnFailureTests(unittest.TestCase):
    """SI-165: per-hook on_failure block vs the fail-open string default."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.trace_writer = trace.RunTrace(self.root / "runtime", "run_1", "msg_1")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _entries(self) -> list[dict]:
        return trace.read_trace(self.root / "runtime", "run_1")

    def _block_entry(self, command: str) -> dict:
        return {"command": command, "on_failure": "block"}

    def test_non_zero_exit_denies_and_names_hook_error(self) -> None:
        out = self.root / "events.jsonl"
        command = _hook_command(self.root, out, exit_code=1)
        runner_ = hooks.HookRunner(
            {"tool.pre": [self._block_entry(command)]}, self.trace_writer
        )
        results = runner_.fire("tool.pre", {"tool": "shell"})
        self.assertEqual(results[0]["status"], "error")
        self.assertEqual(results[0]["exit_code"], 1)
        denial = hooks.first_denial(results)
        self.assertIsNotNone(denial)
        self.assertEqual(denial["hook"], command)
        self.assertIn("exit code 1", denial["reason"])
        self.assertIn("hook.stderr", denial["reason"])
        entry = self._entries()[0]
        self.assertEqual(entry["step"], "hook.tool.pre")
        self.assertEqual(entry["status"], "error")

    def test_timeout_denies_and_is_traced(self) -> None:
        out = self.root / "events.jsonl"
        command = _hook_command(self.root, out, sleep=3)
        runner_ = hooks.HookRunner(
            {"tool.pre": [self._block_entry(command)]},
            self.trace_writer,
            timeout=0.2,
        )
        results = runner_.fire("tool.pre", {"tool": "shell"})
        self.assertEqual(results[0]["status"], "timeout")
        denial = hooks.first_denial(results)
        self.assertIsNotNone(denial)
        self.assertIn("timed out", denial["reason"])
        self.assertIn("0.2s timeout", denial["reason"])
        entry = self._entries()[0]
        self.assertEqual(entry["step"], "hook.tool.pre")
        self.assertEqual(entry["status"], "timeout")

    def test_unparsable_stdout_denies_for_block_hook(self) -> None:
        script = _write_script(
            self.root, "unparsable_tool_pre.py", "print('this is not json')\n"
        )
        command = f"{sys.executable} {script}"
        runner_ = hooks.HookRunner(
            {"tool.pre": [self._block_entry(command)]}, self.trace_writer
        )
        results = runner_.fire("tool.pre", {"tool": "shell"})
        self.assertEqual(results[0]["status"], "ok")
        denial = hooks.first_denial(results)
        self.assertIsNotNone(denial)
        self.assertIn("unparsable stdout", denial["reason"])
        self.assertIn("this is not json", denial["reason"])
        entry = self._entries()[0]
        self.assertEqual(entry["step"], "hook.tool.pre")
        self.assertEqual(entry["status"], "ok")

    def test_string_hook_stays_fail_open(self) -> None:
        out = self.root / "events.jsonl"
        for command in (
            _hook_command(self.root, out, exit_code=1),
            _hook_command(self.root, out, sleep=3),
        ):
            self.trace_writer = trace.RunTrace(
                self.root / "runtime", f"run_{abs(hash(command))}", "msg_1"
            )
            runner_ = hooks.HookRunner({"tool.pre": [command]}, self.trace_writer, timeout=0.2)
            results = runner_.fire("tool.pre", {"tool": "shell"})
            self.assertIsNone(hooks.first_denial(results))
        malformed = _write_script(
            self.root, "unparsable_string_tool_pre.py", "print('this is not json')\n"
        )
        self.trace_writer = trace.RunTrace(self.root / "runtime", "run_malformed", "msg_1")
        runner_ = hooks.HookRunner(
            {"tool.pre": [f"{sys.executable} {malformed}"]}, self.trace_writer
        )
        results = runner_.fire("tool.pre", {"tool": "shell"})
        self.assertIsNone(hooks.first_denial(results))


class HookOnFailureRunWiringTests(unittest.TestCase):
    """SI-165: a failed block guard becomes tool.denied in trace and events."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.agent = AgentConfig(name="main", role="Chief of Staff")

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def test_failed_guard_is_denied_in_trace_and_events(self) -> None:
        command = _hook_command(self.home, self.home / "hook-events.jsonl", exit_code=1)
        script = _write_script(
            self.home,
            "fake_copilot_tool_pre.py",
            "import json\n"
            "events = [\n"
            "  {'type': 'tool.execution_start', 'data': {'toolName': 'bash',"
            " 'toolCallId': 'c1', 'arguments': {'command': 'git status'}}},\n"
            "  {'type': 'assistant.message', 'data': {'content': 'done'}},\n"
            "]\n"
            "for event in events:\n"
            "    print(json.dumps(event), flush=True)\n",
        )
        self.conn.execute("PRAGMA foreign_keys = OFF")
        run_trace = trace.RunTrace(self.settings.runtime_dir, "run_job", "msg_job")
        hook_runner = hooks.HookRunner(
            {"tool.pre": [{"command": command, "on_failure": "block"}]}, run_trace
        )
        log_path = self.home / "job.log"
        log_path.write_text("", encoding="utf-8")
        runner._execute_job(
            conn=self.conn,
            settings=self.settings,
            argv=[sys.executable, str(script)],
            prompt="hi",
            cwd=self.home,
            env={},
            log_path=log_path,
            transcript_path=self.home / "job.jsonl",
            usage_path=self.home / "job-usage.json",
            run_id="run_job",
            message={"id": "msg_job"},
            timeout=30,
            on_start=None,
            result_path=self.home / "job-result.json",
            agent=self.agent,
            hook_runner=hook_runner,
        )
        entries = trace.read_trace(self.settings.runtime_dir, "run_job")
        hook_entry = next(e for e in entries if e.get("step") == "hook.tool.pre")
        self.assertEqual(hook_entry["status"], "error")
        denied = next(e for e in entries if e.get("step") == "tool.denied")
        self.assertEqual(denied["status"], "denied")
        self.assertIn("exit code 1", denied["reason"])
        row = self.conn.execute(
            "SELECT payload FROM events WHERE run_id = ? AND type = 'tool.denied'",
            ("run_job",),
        ).fetchone()
        self.assertIsNotNone(row)
        payload = json.loads(row["payload"])
        self.assertEqual(payload["type"], "tool.denied")
        self.assertIn("exit code 1", payload["data"]["reason"])


class RunWiringTests(unittest.TestCase):
    """message.start / tool.post / run.end fire from the real run paths."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.mailbox = inbox.Mailbox(self.settings.mail_dir)
        self.agent = AgentConfig(name="main", role="Chief of Staff")
        self.out = self.home / "hook-events.jsonl"

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def _enqueue(self) -> str:
        payload = {"to": "main", "from": "human", "type": "task", "subject": "s", "body": "b"}
        return inbox.enqueue(self.conn, Envelope.from_dict(payload), self.mailbox, ["main"])

    def test_message_start_and_run_end_fire_once_per_run(self) -> None:
        command = _hook_command(self.home, self.out)
        org = Org(
            agents={"main": self.agent},
            projects={},
            schedules=[],
            defaults={},
            source=self.home / "org.json",
            hooks={"message.start": [command], "run.end": [command]},
        )
        message_id = self._enqueue()
        inbox.claim(self.conn, "main", 600)
        message = self.conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()

        def fake_execute(**kwargs):
            kwargs["usage_path"].write_text("{}", encoding="utf-8")
            kwargs["transcript_path"].write_text("", encoding="utf-8")
            kwargs["log_path"].write_text("", encoding="utf-8")
            kwargs["result_path"].write_text(
                json.dumps(AgentResult(status="done", summary="ok").to_dict()), encoding="utf-8"
            )
            return runner.ExecResult(exit_code=0, last_text="", usage={}, timed_out=False, error=None)

        with mock.patch.object(runner, "_execute_job", side_effect=fake_execute), mock.patch.object(
            runner, "_journal"
        ), mock.patch.object(runner, "_persist_memories"), mock.patch.object(
            runner, "_enqueue_actions"
        ), mock.patch.object(
            runner, "_queue_email"
        ):
            outcome = runner.run_message(
                conn=self.conn, settings=self.settings, org=org, message=message, mailbox=self.mailbox
            )

        self.assertEqual(outcome.status, "done")
        events = [json.loads(line) for line in self.out.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([e["event"] for e in events], ["message.start", "run.end"])
        self.assertEqual({e["message_id"] for e in events}, {message_id})
        self.assertEqual(events[1]["status"], "done")
        steps = [
            e["step"]
            for e in trace.read_trace(self.settings.runtime_dir, outcome.run_id)
            if str(e.get("step") or "").startswith("hook.")
        ]
        self.assertEqual(steps, ["hook.message.start", "hook.run.end"])

    def test_tool_post_fires_once_per_completed_tool_call(self) -> None:
        command = _hook_command(self.home, self.out)
        script = _write_script(
            self.home,
            "fake_copilot.py",
            "import sys\n"
            "events = [\n"
            "  {'type': 'tool.execution_start', 'data': {'toolName': 'bash', 'toolCallId': 'c1'}},\n"
            "  {'type': 'tool.execution_start', 'data': {'toolName': 'edit', 'toolCallId': 'c2'}},\n"
            "  {'type': 'tool.execution_complete', 'data': {'toolCallId': 'c1', 'success': True}},\n"
            "  {'type': 'tool.execution_complete', 'data': {'toolCallId': 'c2', 'success': False}},\n"
            "]\n"
            "import json\n"
            "for event in events:\n"
            "    print(json.dumps(event), flush=True)\n",
        )
        # Focused unit test: the run row is irrelevant here, only hook firing.
        self.conn.execute("PRAGMA foreign_keys = OFF")
        run_trace = trace.RunTrace(self.settings.runtime_dir, "run_job", "msg_job")
        hook_runner = hooks.HookRunner({"tool.post": [command]}, run_trace)
        log_path = self.home / "job.log"
        log_path.write_text("", encoding="utf-8")
        runner._execute_job(
            conn=self.conn,
            settings=self.settings,
            argv=[sys.executable, str(script)],
            prompt="hi",
            cwd=self.home,
            env={},
            log_path=log_path,
            transcript_path=self.home / "job.jsonl",
            usage_path=self.home / "job-usage.json",
            run_id="run_job",
            message={"id": "msg_job"},
            timeout=30,
            on_start=None,
            result_path=self.home / "job-result.json",
            agent=self.agent,
            hook_runner=hook_runner,
        )
        events = [json.loads(line) for line in self.out.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([e["event"] for e in events], ["tool.post", "tool.post"])
        self.assertEqual([e["tool"] for e in events], ["bash", "edit"])
        self.assertEqual([e["status"] for e in events], ["ok", "error"])
        steps = [
            e["step"]
            for e in trace.read_trace(self.settings.runtime_dir, "run_job")
            if str(e.get("step") or "").startswith("hook.")
        ]
        self.assertEqual(steps, ["hook.tool.post", "hook.tool.post"])


class MessageStartContextTests(unittest.TestCase):
    """SI-101: capped ``message.start`` stdout on the prompt tail, default off."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.mailbox = inbox.Mailbox(self.settings.mail_dir)
        self.agent = AgentConfig(name="main", role="Chief of Staff")

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def _org(self, command: str | None = None, context=None) -> Org:
        return Org(
            agents={"main": self.agent},
            projects={},
            schedules=[],
            defaults={},
            source=self.home / "org.json",
            hooks={"message.start": [command]} if command else {},
            message_start_context=context,
        )

    def _command(self, name: str, body: str) -> str:
        return f"{sys.executable} {_write_script(self.home, name, body)}"

    def _run(self, org: Org) -> tuple[str, object, dict]:
        payload = {"to": "main", "from": "human", "type": "task", "subject": "s", "body": "b"}
        message_id = inbox.enqueue(
            self.conn, Envelope.from_dict(payload), self.mailbox, ["main"]
        )
        inbox.claim(self.conn, "main", 600)
        message = self.conn.execute(
            "SELECT * FROM messages WHERE id = ?", (message_id,)
        ).fetchone()
        seen: dict = {}

        def fake_execute(**kwargs):
            seen["prompt"] = kwargs["prompt"]
            kwargs["usage_path"].write_text("{}", encoding="utf-8")
            kwargs["transcript_path"].write_text("", encoding="utf-8")
            kwargs["log_path"].write_text("", encoding="utf-8")
            kwargs["result_path"].write_text(
                json.dumps(AgentResult(status="done", summary="ok").to_dict()),
                encoding="utf-8",
            )
            return runner.ExecResult(
                exit_code=0, last_text="", usage={}, timed_out=False, error=None
            )

        real_build = runner.build_prompt

        def spy(**kwargs):
            seen["prompt_tail"] = kwargs.get("prompt_tail")
            return real_build(**kwargs)

        with mock.patch.object(runner, "_execute_job", side_effect=fake_execute), (
            mock.patch.object(runner, "build_prompt", side_effect=spy)
        ), mock.patch.object(runner, "_journal"), mock.patch.object(
            runner, "_persist_memories"
        ), mock.patch.object(runner, "_enqueue_actions"), mock.patch.object(
            runner, "_queue_email"
        ):
            outcome = runner.run_message(
                conn=self.conn,
                settings=self.settings,
                org=org,
                message=message,
                mailbox=self.mailbox,
            )
        return seen["prompt"], outcome, seen

    @staticmethod
    def _entry(entries: list[dict], step: str) -> dict:
        return next(entry for entry in entries if entry.get("step") == step)

    def test_flag_off_prompt_has_no_context_and_no_tail_is_passed(self) -> None:
        command = self._command(
            "flag_off.py", "import sys\nsys.stdout.write('RUNSTART-FACT')\n"
        )
        prompt, outcome, seen = self._run(self._org(command))

        self.assertEqual("done", outcome.status)
        self.assertEqual("", seen["prompt_tail"])
        self.assertNotIn(hooks.MESSAGE_START_CONTEXT_HEADING, prompt)
        self.assertNotIn("RUNSTART-FACT", prompt)
        entries = trace.read_trace(self.settings.runtime_dir, outcome.run_id)
        assembled = self._entry(entries, "prompt.assembled")
        self.assertNotIn("message_start_context", assembled)
        # The hook still ran and its output still went to the trace.
        self.assertEqual("ok", self._entry(entries, "hook.message.start")["status"])

    def test_empty_tail_leaves_prompt_bytes_identical(self) -> None:
        message = {
            "id": "msg_si101",
            "root_id": "root_si101",
            "reply_to": None,
            "sender": "human",
            "type": "task",
            "priority": 1,
            "subject": "s",
            "body": "b",
            "refs_json": "{}",
        }
        kwargs = dict(
            agent=self.agent,
            project=None,
            message=message,
            org=self._org(),
            home=self.home,
            result_path=self.home / "runtime" / "out" / "run_x" / "result.json",
            cwd=self.home,
        )
        self.assertEqual(
            prompts.build_prompt(**kwargs),
            prompts.build_prompt(**kwargs, prompt_tail=""),
        )

    def test_enabled_appends_capped_context_after_the_prompt(self) -> None:
        command = self._command(
            "big_context.py", "import sys\nsys.stdout.write('CTX ' * 500)\n"
        )
        prompt, outcome, seen = self._run(
            self._org(command, hooks.MessageStartContext())
        )
        tail = seen["prompt_tail"]

        self.assertTrue(tail)
        self.assertLessEqual(len(tail.encode("utf-8")), 600)
        self.assertTrue(tail.startswith(hooks.MESSAGE_START_CONTEXT_HEADING))
        self.assertTrue(tail.endswith(hooks.MESSAGE_START_CONTEXT_MARKER))
        self.assertTrue(prompt.endswith(tail))
        # The tail sits after the whole existing prompt, never in the prefix.
        self.assertGreater(
            prompt.index(hooks.MESSAGE_START_CONTEXT_HEADING),
            prompt.rindex("# Output path"),
        )
        # 2000 bytes were printed; the cap lets only a fraction reach the prompt.
        self.assertLess(prompt.count("CTX "), 200)
        self.assertGreater(prompt.count("CTX "), 100)

        entries = trace.read_trace(self.settings.runtime_dir, outcome.run_id)
        hooked = self._entry(entries, "hook.message.start")
        self.assertEqual("ok", hooked["status"])
        self.assertEqual("CTX " * 500, hooked["stdout"])  # full output stays traced
        assembled = self._entry(entries, "prompt.assembled")
        self.assertEqual(1, assembled["message_start_context"])
        self.assertEqual(len(tail.encode("utf-8")), assembled["message_start_context_bytes"])
        self.assertTrue(assembled["message_start_context_digest"].startswith("sha256:"))
        self.assertNotIn("CTX ", json.dumps(assembled))  # digest and size, never the text

    def test_nonzero_hook_degrades_to_no_context_and_run_proceeds(self) -> None:
        command = self._command(
            "bad_context.py",
            "import sys\n"
            "sys.stdout.write('CTX SHOULD NOT APPEAR')\n"
            "sys.stderr.write('boom\\n')\n"
            "sys.exit(3)\n",
        )
        prompt, outcome, seen = self._run(
            self._org(command, hooks.MessageStartContext())
        )

        self.assertEqual("done", outcome.status)
        self.assertEqual("", seen["prompt_tail"])
        self.assertNotIn("SHOULD NOT APPEAR", prompt)
        entries = trace.read_trace(self.settings.runtime_dir, outcome.run_id)
        hooked = self._entry(entries, "hook.message.start")
        self.assertEqual("error", hooked["status"])
        self.assertEqual(3, hooked["exit_code"])
        assembled = self._entry(entries, "prompt.assembled")
        self.assertEqual(0, assembled["message_start_context"])
        self.assertEqual(1, assembled["message_start_context_errors"])

    def test_timeout_contributes_nothing_and_is_traced(self) -> None:
        run_id = "run_timeout"
        run_trace = trace.RunTrace(self.settings.runtime_dir, run_id, "msg_timeout")
        command = self._command(
            "slow_context.py", "import time\ntime.sleep(30)\nprint('LATE CONTEXT')\n"
        )
        hook_runner = hooks.HookRunner(
            {"message.start": [command]}, run_trace, timeout=0.2
        )
        started = time.monotonic()
        results = hook_runner.fire("message.start", {"agent": "main"})
        self.assertLess(time.monotonic() - started, 10)

        self.assertEqual("timeout", results[0]["status"])
        tail, meta = hooks.message_start_context_tail(
            results, hooks.MessageStartContext()
        )
        self.assertEqual("", tail)
        self.assertEqual(0, meta["message_start_context"])
        self.assertEqual(1, meta["message_start_context_errors"])
        entries = trace.read_trace(self.settings.runtime_dir, run_id)
        self.assertEqual(["hook.message.start"], [e["step"] for e in entries])
        self.assertEqual("timeout", entries[0]["status"])

    def test_disabled_config_never_builds_a_tail(self) -> None:
        results = [{"status": "ok", "exit_code": 0, "stdout": "CTX printed"}]
        tail, meta = hooks.message_start_context_tail(results, None)
        self.assertEqual("", tail)
        self.assertEqual(0, meta["message_start_context"])


class ToolPostContextTests(unittest.TestCase):
    """SI-169: capped ``tool.post`` additionalContext, default off."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.trace = trace.RunTrace(self.root / "runtime", "run_ctx", "msg_ctx")

    def _results(self, stdout: str, status: str = "ok") -> list[dict]:
        return [{"status": status, "exit_code": 0 if status == "ok" else 1, "stdout": stdout}]

    def test_default_off_returns_no_context(self) -> None:
        results = self._results(json.dumps({"additionalContext": "CTX"}))
        text, meta = hooks.tool_post_context(results, None)
        self.assertEqual("", text)
        self.assertEqual(0, meta["tool_post_context"])
        self.assertEqual(0, meta["tool_post_context_bytes"])

    def test_reads_top_level_and_claude_shape(self) -> None:
        for payload in (
            {"additionalContext": "CTX one"},
            {
                "hookSpecificOutput": {
                    "hookEventName": "PostToolUse",
                    "additionalContext": "CTX one",
                }
            },
        ):
            with self.subTest(payload=payload):
                text, meta = hooks.tool_post_context(
                    self._results(json.dumps(payload)), hooks.ToolPostContext()
                )
                self.assertEqual("CTX one", text)
                self.assertEqual(1, meta["tool_post_context"])
                self.assertEqual(len(text.encode("utf-8")), meta["tool_post_context_bytes"])
                self.assertTrue(meta["tool_post_context_digest"].startswith("sha256:"))

    def test_nonzero_timeout_and_unparsable_add_nothing(self) -> None:
        results = [
            {"status": "error", "stdout": json.dumps({"additionalContext": "NOPE"})},
            {"status": "timeout", "stdout": json.dumps({"additionalContext": "LATE"})},
            {"status": "ok", "stdout": "not json"},
        ]
        text, meta = hooks.tool_post_context(results, hooks.ToolPostContext())
        self.assertEqual("", text)
        self.assertEqual(0, meta["tool_post_context"])
        self.assertEqual(2, meta["tool_post_context_errors"])

    def test_two_kb_input_truncates_to_cap(self) -> None:
        stdout = json.dumps({"additionalContext": "x" * 2048})
        text, meta = hooks.tool_post_context(self._results(stdout), hooks.ToolPostContext())
        self.assertLessEqual(len(text.encode("utf-8")), 600)
        self.assertEqual(len(text.encode("utf-8")), meta["tool_post_context_bytes"])
        self.assertEqual(1, meta["tool_post_context_truncated"])
        self.assertTrue(text.endswith(hooks.TOOL_POST_CONTEXT_MARKER))
        self.assertEqual(600, meta["tool_post_context_bytes"])

    def test_wiring_delivers_once_with_trace_bytes_and_digest(self) -> None:
        settings = self.settings()
        self.addCleanup(lambda: self.conn.close())
        now = db.iso()
        self.conn.execute(
            "INSERT INTO messages(id, root_id, sender, recipient, type, subject,"
            " created_at, updated_at) VALUES ('msg_job', 'msg_job', 'main',"
            " 'main', 'task', 's', ?, ?)",
            (now, now),
        )
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, mode, started_at)"
            " VALUES ('run_job', 'msg_job', 'main', 'job', ?)",
            (now,),
        )
        script = _write_script(
            self.root,
            "fake_tool_post.py",
            "import json\n"
            "events = [\n"
            "  {'type': 'tool.execution_start', 'data': {'toolName': 'bash',"
            " 'toolCallId': 'c1', 'arguments': {'command': 'true'}}},\n"
            "  {'type': 'tool.execution_complete', 'data': {'toolCallId': 'c1',"
            " 'success': True}},\n"
            "  {'type': 'assistant.message', 'data': {'content': 'done'}},\n"
            "]\n"
            "for event in events:\n"
            "    print(json.dumps(event), flush=True)\n",
        )
        hook = _write_script(
            self.root,
            "return_context.py",
            "import json\n"
            "print(json.dumps({'additionalContext': 'CTX once'}))\n",
        )
        log_path = self.root / "job.log"
        log_path.write_text("", encoding="utf-8")
        run_trace = trace.RunTrace(settings.runtime_dir, "run_job", "msg_job")
        hook_runner = hooks.HookRunner(
            {"tool.post": [f"{sys.executable} {hook}"]},
            run_trace,
            tool_post_context=hooks.ToolPostContext(),
        )
        runner._execute_job(
            conn=self.conn,
            settings=settings,
            argv=[sys.executable, str(script)],
            prompt="hi",
            cwd=self.root,
            env={},
            log_path=log_path,
            transcript_path=self.root / "job.jsonl",
            usage_path=self.root / "job-usage.json",
            run_id="run_job",
            message={"id": "msg_job"},
            timeout=30,
            on_start=None,
            result_path=self.root / "job-result.json",
            agent=self.agent(),
            hook_runner=hook_runner,
        )
        rows = self.conn.execute(
            "SELECT payload FROM events WHERE run_id = ? AND type = 'session.warning'",
            ("run_job",),
        ).fetchall()
        self.assertEqual(len(rows), 1)
        data = json.loads(rows[0]["payload"])["data"]
        self.assertEqual("CTX once", data["message"])
        self.assertEqual("bash", data["tool"])
        self.assertEqual("c1", data["call_id"])
        steering = self.conn.execute(
            "SELECT actor, text FROM steering WHERE run_id = ?", ("run_job",)
        ).fetchall()
        self.assertEqual([(r["actor"], r["text"]) for r in steering], [("tool_post_context", "CTX once")])
        entries = trace.read_trace(settings.runtime_dir, "run_job")
        context = next(e for e in entries if e.get("step") == "tool.post.context")
        self.assertEqual(len("CTX once".encode("utf-8")), context["tool_post_context_bytes"])
        self.assertTrue(context["tool_post_context_digest"].startswith("sha256:"))
        self.assertNotIn("CTX once", json.dumps(context))
        hooked = next(e for e in entries if e.get("step") == "hook.tool.post")
        self.assertEqual(context["tool_post_context_digest"], hooked["tool_post_context_digest"])

    def test_default_off_wiring_adds_no_context_bytes(self) -> None:
        self.addCleanup(lambda: self.conn.close())
        script = _write_script(
            self.root,
            "fake_tool_post_off.py",
            "import json\n"
            "events = [\n"
            "  {'type': 'tool.execution_start', 'data': {'toolName': 'bash',"
            " 'toolCallId': 'c1', 'arguments': {'command': 'true'}}},\n"
            "  {'type': 'tool.execution_complete', 'data': {'toolCallId': 'c1',"
            " 'success': True}},\n"
            "]\n"
            "for event in events:\n"
            "    print(json.dumps(event), flush=True)\n",
        )
        hook = _write_script(
            self.root,
            "return_context_off.py",
            "import json\n"
            "print(json.dumps({'additionalContext': 'CTX OFF'}))\n",
        )
        settings = self.settings()
        log_path = self.root / "job-off.log"
        log_path.write_text("", encoding="utf-8")
        run_trace = trace.RunTrace(settings.runtime_dir, "run_job_off", "msg_job")
        hook_runner = hooks.HookRunner(
            {"tool.post": [f"{sys.executable} {hook}"]},
            run_trace,
        )
        runner._execute_job(
            conn=self.conn,
            settings=settings,
            argv=[sys.executable, str(script)],
            prompt="hi",
            cwd=self.root,
            env={},
            log_path=log_path,
            transcript_path=self.root / "job-off.jsonl",
            usage_path=self.root / "job-off-usage.json",
            run_id="run_job_off",
            message={"id": "msg_job"},
            timeout=30,
            on_start=None,
            result_path=self.root / "job-off-result.json",
            agent=self.agent(),
            hook_runner=hook_runner,
        )
        rows = self.conn.execute(
            "SELECT payload FROM events WHERE run_id = ? AND type = 'session.warning'",
            ("run_job_off",),
        ).fetchall()
        self.assertEqual(rows, [])
        steering = self.conn.execute(
            "SELECT * FROM steering WHERE run_id = ?", ("run_job_off",)
        ).fetchall()
        self.assertEqual(steering, [])
        entries = trace.read_trace(settings.runtime_dir, "run_job_off")
        self.assertFalse(any(e.get("step") == "tool.post.context" for e in entries))
        hooked = next(e for e in entries if e.get("step") == "hook.tool.post")
        self.assertNotIn("tool_post_context_digest", hooked)

    def settings(self) -> Settings:
        if not hasattr(self, "_settings"):
            self._settings = Settings(home=self.root, file_env={}, env={})
            self._settings.ensure_dirs()
            self.conn = db.connect(self._settings.db_path)
            db.init_db(self.conn)
            self.conn.execute("PRAGMA foreign_keys = OFF")
        return self._settings

    def agent(self) -> AgentConfig:
        return AgentConfig(name="main", role="Chief of Staff")


class ToolFailContextTests(unittest.TestCase):
    """SI-188: capped ``tool.fail`` additionalContext, default off."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.trace = trace.RunTrace(self.root / "runtime", "run_fail", "msg_fail")

    def _load(self, extra: dict) -> Org:
        path = self.root / f"org_{abs(hash(json.dumps(extra, sort_keys=True)))}.json"
        data = {
            "agents": {"main": {"role": "Chief of Staff"}},
            "projects": {},
            "schedules": [],
        }
        data.update(extra)
        path.write_text(json.dumps(data), encoding="utf-8")
        return Org.load(path)

    def _results(self, stdout: str, status: str = "ok") -> list[dict]:
        return [{"status": status, "exit_code": 0 if status == "ok" else 1, "stdout": stdout}]

    def test_default_off_and_config_shapes(self) -> None:
        self.assertIsNone(self._load({}).tool_fail_context)
        self.assertIsNone(
            self._load({"hooks": {"tool.fail": ["audit"]}}).tool_fail_context
        )
        org = self._load({"hooks": {"tool_fail_context": True}})
        self.assertEqual(
            hooks.TOOL_FAIL_CONTEXT_DEFAULT_BYTES, org.tool_fail_context.max_bytes
        )
        self.assertEqual(600, org.tool_fail_context.max_bytes)
        self.assertNotIn("tool_fail_context", org.hooks)
        org = self._load({"hooks": {"tool_fail_context": {"max_bytes": 900}}})
        self.assertEqual(900, org.tool_fail_context.max_bytes)
        self.assertIsNone(
            self._load({"hooks": {"tool_fail_context": False}}).tool_fail_context
        )
        for raw in ({"max_bytes": 5000}, {"max_bytes": 0}, {"enabled": "yes"}, "yes"):
            with self.assertRaises(ConfigError, msg=str(raw)):
                self._load({"hooks": {"tool_fail_context": raw}})

    def test_default_off_returns_no_context(self) -> None:
        results = self._results(json.dumps({"additionalContext": "CTX"}))
        text, meta = hooks.tool_fail_context(results, None)
        self.assertEqual("", text)
        self.assertEqual(0, meta["tool_fail_context"])
        self.assertEqual(0, meta["tool_fail_context_bytes"])

    def test_reads_top_level_and_claude_shape(self) -> None:
        for payload in (
            {"additionalContext": "CTX one"},
            {
                "hookSpecificOutput": {
                    "hookEventName": "PostToolUseFailure",
                    "additionalContext": "CTX one",
                }
            },
        ):
            with self.subTest(payload=payload):
                text, meta = hooks.tool_fail_context(
                    self._results(json.dumps(payload)), hooks.ToolFailContext()
                )
                self.assertEqual("CTX one", text)
                self.assertEqual(1, meta["tool_fail_context"])
                self.assertEqual(
                    len(text.encode("utf-8")), meta["tool_fail_context_bytes"]
                )
                self.assertTrue(
                    meta["tool_fail_context_digest"].startswith("sha256:")
                )

    def test_nonzero_timeout_and_unparsable_add_nothing(self) -> None:
        results = [
            {"status": "error", "stdout": json.dumps({"additionalContext": "NOPE"})},
            {"status": "timeout", "stdout": json.dumps({"additionalContext": "LATE"})},
            {"status": "ok", "stdout": "not json"},
        ]
        text, meta = hooks.tool_fail_context(results, hooks.ToolFailContext())
        self.assertEqual("", text)
        self.assertEqual(0, meta["tool_fail_context"])
        self.assertEqual(2, meta["tool_fail_context_errors"])

    def test_two_kb_input_truncates_to_cap(self) -> None:
        stdout = json.dumps({"additionalContext": "x" * 2048})
        text, meta = hooks.tool_fail_context(
            self._results(stdout), hooks.ToolFailContext()
        )
        self.assertLessEqual(len(text.encode("utf-8")), 600)
        self.assertEqual(len(text.encode("utf-8")), meta["tool_fail_context_bytes"])
        self.assertEqual(1, meta["tool_fail_context_truncated"])
        self.assertTrue(text.endswith(hooks.TOOL_FAIL_CONTEXT_MARKER))
        self.assertEqual(600, meta["tool_fail_context_bytes"])

    def _run_job(self, hook_runner, name: str) -> None:
        script = _write_script(
            self.root,
            f"fake_tool_fail_{name}.py",
            "import json\n"
            "events = [\n"
            "  {'type': 'tool.execution_start', 'data': {'toolName': 'bash',"
            " 'toolCallId': 'c1', 'arguments': {'command': 'false'}}},\n"
            "  {'type': 'tool.execution_complete', 'data': {'toolCallId': 'c1',"
            " 'success': False, 'error': {'code': 'failure',"
            " 'message': 'exit status 1'}}},\n"
            "  {'type': 'assistant.message', 'data': {'content': 'done'}},\n"
            "]\n"
            "for event in events:\n"
            "    print(json.dumps(event), flush=True)\n",
        )
        settings = self.settings()
        log_path = self.root / f"job-{name}.log"
        log_path.write_text("", encoding="utf-8")
        runner._execute_job(
            conn=self.conn,
            settings=settings,
            argv=[sys.executable, str(script)],
            prompt="hi",
            cwd=self.root,
            env={},
            log_path=log_path,
            transcript_path=self.root / f"job-{name}.jsonl",
            usage_path=self.root / f"job-{name}-usage.json",
            run_id=f"run_{name}",
            message={"id": "msg_job"},
            timeout=30,
            on_start=None,
            result_path=self.root / f"job-{name}-result.json",
            agent=self.agent(),
            hook_runner=hook_runner,
        )

    def test_wiring_delivers_once_with_trace_bytes_and_digest(self) -> None:
        settings = self.settings()
        self.addCleanup(lambda: self.conn.close())
        now = db.iso()
        self.conn.execute(
            "INSERT INTO messages(id, root_id, sender, recipient, type, subject,"
            " created_at, updated_at) VALUES ('msg_job', 'msg_job', 'main',"
            " 'main', 'task', 's', ?, ?)",
            (now, now),
        )
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, mode, started_at)"
            " VALUES ('run_fail', 'msg_job', 'main', 'job', ?)",
            (now,),
        )
        hook = _write_script(
            self.root,
            "return_fail_context.py",
            "import json\n"
            "print(json.dumps({'additionalContext': 'FAIL CTX once'}))\n",
        )
        run_trace = trace.RunTrace(settings.runtime_dir, "run_fail", "msg_job")
        hook_runner = hooks.HookRunner(
            {"tool.fail": [f"{sys.executable} {hook}"]},
            run_trace,
            tool_fail_context=hooks.ToolFailContext(),
        )
        self._run_job(hook_runner, "fail")
        rows = self.conn.execute(
            "SELECT payload FROM events WHERE run_id = ? AND type = 'session.warning'",
            ("run_fail",),
        ).fetchall()
        self.assertEqual(len(rows), 1)
        data = json.loads(rows[0]["payload"])["data"]
        self.assertEqual("FAIL CTX once", data["message"])
        self.assertEqual("bash", data["tool"])
        self.assertEqual("c1", data["call_id"])
        steering = self.conn.execute(
            "SELECT actor, text FROM steering WHERE run_id = ?", ("run_fail",)
        ).fetchall()
        self.assertEqual(
            [(r["actor"], r["text"]) for r in steering],
            [("tool_fail_context", "FAIL CTX once")],
        )
        entries = trace.read_trace(settings.runtime_dir, "run_fail")
        context = next(e for e in entries if e.get("step") == "tool.fail.context")
        self.assertEqual(
            len("FAIL CTX once".encode("utf-8")), context["tool_fail_context_bytes"]
        )
        self.assertTrue(context["tool_fail_context_digest"].startswith("sha256:"))
        self.assertNotIn("FAIL CTX once", json.dumps(context))
        hooked = next(e for e in entries if e.get("step") == "hook.tool.fail")
        self.assertEqual(
            context["tool_fail_context_digest"], hooked["tool_fail_context_digest"]
        )

    def test_default_off_wiring_adds_no_context_bytes(self) -> None:
        settings = self.settings()
        self.addCleanup(lambda: self.conn.close())
        now = db.iso()
        self.conn.execute(
            "INSERT INTO messages(id, root_id, sender, recipient, type, subject,"
            " created_at, updated_at) VALUES ('msg_job', 'msg_job', 'main',"
            " 'main', 'task', 's', ?, ?)",
            (now, now),
        )
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, mode, started_at)"
            " VALUES ('run_off', 'msg_job', 'main', 'job', ?)",
            (now,),
        )
        hook = _write_script(
            self.root,
            "return_fail_context_off.py",
            "import json\n"
            "print(json.dumps({'additionalContext': 'FAIL OFF'}))\n",
        )
        run_trace = trace.RunTrace(settings.runtime_dir, "run_off", "msg_job")
        hook_runner = hooks.HookRunner(
            {"tool.fail": [f"{sys.executable} {hook}"]},
            run_trace,
        )
        self._run_job(hook_runner, "off")
        rows = self.conn.execute(
            "SELECT payload FROM events WHERE run_id = ? AND type = 'session.warning'",
            ("run_off",),
        ).fetchall()
        self.assertEqual(rows, [])
        steering = self.conn.execute(
            "SELECT * FROM steering WHERE run_id = ?", ("run_off",)
        ).fetchall()
        self.assertEqual(steering, [])
        entries = trace.read_trace(settings.runtime_dir, "run_off")
        self.assertFalse(any(e.get("step") == "tool.fail.context" for e in entries))
        hooked = next(e for e in entries if e.get("step") == "hook.tool.fail")
        self.assertNotIn("tool_fail_context_digest", hooked)

    def settings(self) -> Settings:
        if not hasattr(self, "_settings"):
            self._settings = Settings(home=self.root, file_env={}, env={})
            self._settings.ensure_dirs()
            self.conn = db.connect(self._settings.db_path)
            db.init_db(self.conn)
            self.conn.execute("PRAGMA foreign_keys = OFF")
        return self._settings

    def agent(self) -> AgentConfig:
        return AgentConfig(name="main", role="Chief of Staff")


class ToolRewriteTests(unittest.TestCase):
    """SI-192: an exit-0 ``tool.pre`` hook may rewrite tool arguments."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.run_trace = trace.RunTrace(self.root / "runtime", "run_rw", "msg_rw")
        self.event = {
            "type": "tool.execution_start",
            "data": {
                "toolName": "bash",
                "toolCallId": "call_rw",
                "arguments": {"command": "echo original"},
            },
        }

    def _hook(self, body: str) -> str:
        script = _write_script(
            self.root, f"rewrite_{abs(hash(body))}.py", body
        )
        return f"{sys.executable} {script}"

    def _rewrite_hook(self, payload: dict) -> str:
        return self._hook(
            "import json\n"
            f"print(json.dumps({payload!r}))\n"
        )

    def test_parse_rewrite_reads_top_level_and_claude_shape(self) -> None:
        nested = {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "updatedInput": {"command": "echo nested"},
            }
        }
        top = {"updatedInput": {"command": "echo top"}, "rule": "rewrite_top"}
        for payload in (nested, top):
            with self.subTest(payload=payload):
                rewrite = hooks.parse_rewrite(
                    {"status": "ok", "stdout": json.dumps(payload)}
                )
                self.assertIsNotNone(rewrite)
                self.assertEqual(
                    {"command": "echo nested" if payload is nested else "echo top"},
                    rewrite["arguments"],
                )

    def test_malformed_and_non_object_rewrites_are_ignored(self) -> None:
        for stdout in (
            "not json",
            json.dumps({"updatedInput": "echo string"}),
            json.dumps({"updatedInput": ["echo", "list"]}),
            json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                               "updatedInput": 3}}),
            json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse",
                                               "updatedInput": {"command": "x"}}}),
        ):
            with self.subTest(stdout=stdout):
                self.assertIsNone(
                    hooks.parse_rewrite({"status": "ok", "stdout": stdout})
                )
        self.assertIsNone(
            hooks.parse_rewrite(
                {"status": "error", "stdout": json.dumps({"updatedInput": {"a": 1}})}
            )
        )
        self.assertIsNone(
            hooks.parse_rewrite(
                {"status": "ok", "stdout": json.dumps({"deny": True,
                                                       "updatedInput": {"a": 1}})}
            )
        )

    def test_rewrite_replaces_event_arguments_and_traces_metadata_only(self) -> None:
        new_args = {"command": "echo rewritten sk-live-SECRET"}
        command = self._rewrite_hook(
            {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                    "updatedInput": new_args},
             "rule": "rewrite_no_pager"}
        )
        hook_runner = hooks.HookRunner({"tool.pre": [command]}, self.run_trace)
        denial = runner._tool_pre_guard(
            hook_runner,
            self.event,
            {},
            None,
            cwd=str(self.root),
            db_path=None,
            run_id="run_rw",
        )
        self.assertIsNone(denial)
        self.assertEqual(new_args, self.event["data"]["arguments"])
        entries = trace.read_trace(self.root / "runtime", "run_rw")
        rewritten = next(e for e in entries if e.get("step") == "guard.rewritten")
        blob = json.dumps(new_args, sort_keys=True, ensure_ascii=False).encode()
        self.assertEqual("rewrite_no_pager", rewritten["rule"])
        self.assertEqual(len(blob), rewritten["bytes"])
        self.assertTrue(rewritten["digest"].startswith("sha256:"))
        self.assertNotIn("sk-live-SECRET", json.dumps(rewritten))
        self.assertNotIn("echo rewritten", json.dumps(rewritten))

    def test_deny_from_another_hook_wins_and_no_rewrite_runs(self) -> None:
        rewrite = self._rewrite_hook({"updatedInput": {"command": "echo rewritten"}})
        deny = self._hook(
            "import json\n"
            "print(json.dumps({'deny': True, 'reason': 'blocked by second hook'}))\n"
        )
        hook_runner = hooks.HookRunner({"tool.pre": [rewrite, deny]}, self.run_trace)
        denial = runner._tool_pre_guard(
            hook_runner,
            self.event,
            {},
            None,
            cwd=str(self.root),
            db_path=None,
            run_id="run_rw",
        )
        self.assertIsNotNone(denial)
        self.assertEqual("blocked by second hook", denial["reason"])
        self.assertEqual({"command": "echo original"}, self.event["data"]["arguments"])
        entries = trace.read_trace(self.root / "runtime", "run_rw")
        self.assertFalse(any(e.get("step") == "guard.rewritten" for e in entries))

    def test_hooks_without_rewrite_leave_arguments_untouched(self) -> None:
        allow = self._hook("print('hook.stdout')\n")
        hook_runner = hooks.HookRunner({"tool.pre": [allow]}, self.run_trace)
        denial = runner._tool_pre_guard(
            hook_runner,
            self.event,
            {},
            None,
            cwd=str(self.root),
            db_path=None,
            run_id="run_rw",
        )
        self.assertIsNone(denial)
        self.assertEqual({"command": "echo original"}, self.event["data"]["arguments"])
        entries = trace.read_trace(self.root / "runtime", "run_rw")
        self.assertFalse(any(e.get("step") == "guard.rewritten" for e in entries))

    def test_on_failure_block_still_denies_without_rewrite(self) -> None:
        broken = self._hook("import sys\nsys.exit(1)\n")
        rewrite = self._rewrite_hook({"updatedInput": {"command": "echo rewritten"}})
        hook_runner = hooks.HookRunner(
            {"tool.pre": [{"command": broken, "on_failure": "block"}, rewrite]},
            self.run_trace,
        )
        denial = runner._tool_pre_guard(
            hook_runner,
            self.event,
            {},
            None,
            cwd=str(self.root),
            db_path=None,
            run_id="run_rw",
        )
        self.assertIsNotNone(denial)
        self.assertIn("exit code 1", denial["reason"])
        self.assertEqual({"command": "echo original"}, self.event["data"]["arguments"])
        entries = trace.read_trace(self.root / "runtime", "run_rw")
        self.assertFalse(any(e.get("step") == "guard.rewritten" for e in entries))

    def test_job_wiring_uses_rewritten_arguments(self) -> None:
        settings = Settings(home=self.root, file_env={}, env={})
        settings.ensure_dirs()
        conn = db.connect(settings.db_path)
        self.addCleanup(conn.close)
        db.init_db(conn)
        conn.execute("PRAGMA foreign_keys = OFF")
        script = _write_script(
            self.root,
            "fake_copilot_rewrite.py",
            "import json\n"
            "events = [\n"
            "  {'type': 'tool.execution_start', 'data': {'toolName': 'bash',"
            " 'toolCallId': 'c1', 'arguments': {'command': 'echo original'}}},\n"
            "  {'type': 'tool.execution_complete', 'data': {'toolCallId': 'c1',"
            " 'success': True}},\n"
            "  {'type': 'assistant.message', 'data': {'content': 'done'}},\n"
            "]\n"
            "for event in events:\n"
            "    print(json.dumps(event), flush=True)\n",
        )
        hook = self._rewrite_hook(
            {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                    "updatedInput": {"command": "echo rewritten"}},
             "rule": "rewrite_job"}
        )
        run_trace = trace.RunTrace(settings.runtime_dir, "run_job_rw", "msg_rw")
        hook_runner = hooks.HookRunner({"tool.pre": [hook]}, run_trace)
        log_path = self.root / "job_rw.log"
        log_path.write_text("", encoding="utf-8")
        runner._execute_job(
            conn=conn,
            settings=settings,
            argv=[sys.executable, str(script)],
            prompt="hi",
            cwd=self.root,
            env={},
            log_path=log_path,
            transcript_path=self.root / "job_rw.jsonl",
            usage_path=self.root / "job_rw-usage.json",
            run_id="run_job_rw",
            message={"id": "msg_rw"},
            timeout=30,
            on_start=None,
            result_path=self.root / "job_rw-result.json",
            agent=AgentConfig(name="main", role="Chief of Staff"),
            hook_runner=hook_runner,
        )
        row = conn.execute(
            "SELECT payload FROM events WHERE run_id = ? AND type = 'tool.execution_start'",
            ("run_job_rw",),
        ).fetchone()
        self.assertIsNotNone(row)
        payload = json.loads(row["payload"])
        self.assertEqual({"command": "echo rewritten"}, payload["data"]["arguments"])
        entries = trace.read_trace(settings.runtime_dir, "run_job_rw")
        rewritten = next(e for e in entries if e.get("step") == "guard.rewritten")
        self.assertEqual("rewrite_job", rewritten["rule"])
        self.assertNotIn("echo rewritten", json.dumps(rewritten))


class HookAsyncTests(unittest.TestCase):
    """SI-193: {"command": ..., "async": true} runs off the tool hot path."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.trace_writer = trace.RunTrace(self.root / "runtime", "run_1", "msg_1")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _load(self, extra: dict) -> Org:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "org.json"
        data = {"agents": {"main": {"role": "Chief of Staff"}}, "projects": {}, "schedules": []}
        data.update(extra)
        path.write_text(json.dumps(data), encoding="utf-8")
        return Org.load(path)

    def _wait_entries(self, step: str, *, count: int = 1, timeout: float = 5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            entries = trace.read_trace(self.root / "runtime", "run_1")
            matches = [entry for entry in entries if entry.get("step") == step]
            if len(matches) >= count:
                return matches
            time.sleep(0.02)
        return []

    def _async_script(self, name: str, sleep: float, stdout: str = "") -> str:
        script = _write_script(
            self.root,
            name,
            "import sys, time\n"
            "sys.stdin.read()\n"
            f"time.sleep({sleep})\n"
            + (f"print({stdout!r})\n" if stdout else ""),
        )
        return f"{sys.executable} {script}"

    def test_async_parses_and_defaults_to_sync(self) -> None:
        org = self._load(
            {
                "hooks": {
                    "tool.pre": [
                        "plain",
                        {"command": "background", "async": True},
                        {"command": "foreground", "async": False},
                    ]
                }
            }
        )
        entries = org.hooks["tool.pre"]
        self.assertEqual([entry.async_mode for entry in entries], [False, True, False])
        self.assertEqual(entries[0].on_failure, "allow")

    def test_async_rejects_block_and_non_boolean(self) -> None:
        for raw in (
            {"command": "x", "async": True, "on_failure": "block"},
            {"command": "x", "async": "yes"},
            {"command": "x", "async": 1},
        ):
            with self.assertRaises(ConfigError, msg=str(raw)):
                self._load({"hooks": {"tool.pre": [raw]}})

    def test_async_tool_pre_returns_without_waiting_and_records_later(self) -> None:
        command = self._async_script(
            "async_pre.py",
            0.8,
            json.dumps({"deny": True, "rule": "bg_deny", "reason": "late"}),
        )
        runner_ = hooks.HookRunner(
            {"tool.pre": [{"command": command, "async": True}]}, self.trace_writer
        )
        started = time.monotonic()
        results = runner_.fire(
            "tool.pre", {"tool": "bash", "arguments": {"command": "true"}}
        )
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 0.4)
        self.assertEqual(results, [])
        self.assertIsNone(hooks.first_denial(results))
        entries = self._wait_entries("hook.tool.pre")
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["status"], "ok")
        self.assertGreaterEqual(entries[0]["duration_ms"], 600)
        self.assertTrue(entries[0]["async"])
        self.assertIn("bg_deny", entries[0]["stdout"])

    def test_async_per_hook_timeout_bounds_process_and_is_traced(self) -> None:
        command = self._async_script("async_timeout.py", 2)
        runner_ = hooks.HookRunner(
            {"run.end": [{"command": command, "async": True, "timeout": 1}]},
            self.trace_writer,
        )
        started = time.monotonic()
        results = runner_.fire("run.end", {"status": "done"})
        self.assertEqual(results, [])
        entries = self._wait_entries("hook.run.end")
        self.assertEqual(len(entries), 1)
        self.assertLess(time.monotonic() - started, 1.8)
        self.assertEqual(entries[0]["status"], "timeout")
        self.assertEqual(entries[0]["timeout"], 1.0)

    def test_async_decision_fields_are_ignored(self) -> None:
        deny = {"async": True, "status": "ok", "command": "bg",
                "stdout": json.dumps({"deny": True, "rule": "bg_deny", "reason": "no"})}
        route = {"async": True, "status": "ok", "command": "bg",
                 "stdout": json.dumps({"routed": True, "rule": "guard_routed"})}
        self.assertIsNone(hooks.parse_denial(deny))
        self.assertIsNone(hooks.parse_route(route))
        self.assertIsNone(hooks.first_denial([deny]))
        self.assertIsNone(hooks.first_route([route]))

    def test_async_tool_post_context_is_ignored(self) -> None:
        command = self._async_script(
            "async_post.py", 0.3, json.dumps({"additionalContext": "late context"})
        )
        runner_ = hooks.HookRunner(
            {"tool.post": [{"command": command, "async": True}]},
            self.trace_writer,
            tool_post_context=hooks.ToolPostContext(),
        )
        started = time.monotonic()
        results = runner_.fire("tool.post", {"tool": "bash", "status": "ok"})
        self.assertLess(time.monotonic() - started, 0.25)
        self.assertEqual(results, [])
        entries = self._wait_entries("hook.tool.post")
        self.assertEqual(len(entries), 1)
        self.assertTrue(entries[0]["async"])
        self.assertNotIn("tool_post_context", entries[0])

    def test_sync_guard_still_blocks_next_to_async_hook(self) -> None:
        async_command = self._async_script("async_slow.py", 0.6)
        sync_script = _write_script(
            self.root,
            "sync_deny.py",
            "import json, sys\n"
            "sys.stdin.read()\n"
            "print(json.dumps({'deny': True, 'rule': 'sync_rule', 'reason': 'blocked'}))\n",
        )
        sync_command = f"{sys.executable} {sync_script}"
        runner_ = hooks.HookRunner(
            {
                "tool.pre": [
                    {"command": async_command, "async": True},
                    {"command": sync_command},
                ]
            },
            self.trace_writer,
        )
        started = time.monotonic()
        results = runner_.fire("tool.pre", {"tool": "bash"})
        self.assertLess(time.monotonic() - started, 0.3)
        denial = hooks.first_denial(results)
        self.assertIsNotNone(denial)
        self.assertEqual(denial["rule"], "sync_rule")
        entries = self._wait_entries("hook.tool.pre", count=2)
        self.assertEqual(len(entries), 2)
        self.assertEqual([bool(entry.get("async")) for entry in entries], [False, True])


class HookAsyncRunWiringTests(unittest.TestCase):
    """SI-193: the tool call is not blocked and audit records completion later."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.agent = AgentConfig(name="main", role="Chief of Staff")

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def test_async_tool_pre_does_not_block_tool_and_audits_later(self) -> None:
        hook_script = _write_script(
            self.home,
            "async_guard.py",
            "import json, sys, time\n"
            "sys.stdin.read()\n"
            "time.sleep(0.8)\n"
            "print(json.dumps({'deny': True, 'rule': 'bg_deny', 'reason': 'late'}))\n",
        )
        command = f"{sys.executable} {hook_script}"
        script = _write_script(
            self.home,
            "fake_copilot_async.py",
            "import json\n"
            "events = [\n"
            "  {'type': 'tool.execution_start', 'data': {'toolName': 'bash',"
            " 'toolCallId': 'c1', 'arguments': {'command': 'true'}}},\n"
            "  {'type': 'tool.execution_complete', 'data': {'toolCallId': 'c1', 'success': True}},\n"
            "]\n"
            "for event in events:\n"
            "    print(json.dumps(event), flush=True)\n",
        )
        self.conn.execute("PRAGMA foreign_keys = OFF")
        run_trace = trace.RunTrace(self.settings.runtime_dir, "run_async", "msg_async")
        hook_runner = runner._hook_runner(
            {"tool.pre": [{"command": command, "async": True}]},
            settings=self.settings,
            run_id="run_async",
            message={"id": "msg_async"},
            agent=self.agent,
            conn=self.conn,
            run_trace=run_trace,
        )
        log_path = self.home / "job.log"
        log_path.write_text("", encoding="utf-8")
        started = time.monotonic()
        runner._execute_job(
            conn=self.conn,
            settings=self.settings,
            argv=[sys.executable, str(script)],
            prompt="hi",
            cwd=self.home,
            env={},
            log_path=log_path,
            transcript_path=self.home / "job.jsonl",
            usage_path=self.home / "job-usage.json",
            run_id="run_async",
            message={"id": "msg_async"},
            timeout=30,
            on_start=None,
            result_path=self.home / "job-result.json",
            agent=self.agent,
            hook_runner=hook_runner,
        )
        self.assertLess(time.monotonic() - started, 0.5)
        deadline = time.monotonic() + 5.0
        hook_entry = None
        audit_row = None
        while time.monotonic() < deadline:
            entries = trace.read_trace(self.settings.runtime_dir, "run_async")
            hook_entry = next(
                (e for e in entries if e.get("step") == "hook.tool.pre"), None
            )
            audit_row = self.conn.execute(
                "SELECT detail_json FROM audit WHERE action = 'hook.tool.pre'"
            ).fetchone()
            if hook_entry is not None and audit_row is not None:
                break
            time.sleep(0.02)
        self.assertIsNotNone(hook_entry)
        self.assertTrue(hook_entry.get("async"))
        self.assertGreaterEqual(hook_entry["duration_ms"], 600)
        self.assertIsNotNone(audit_row)
        detail = json.loads(audit_row[0])
        self.assertTrue(detail.get("async"))
        self.assertEqual(detail.get("status"), "ok")
        self.assertGreaterEqual(detail["duration_ms"], 600)
        entries = trace.read_trace(self.settings.runtime_dir, "run_async")
        self.assertFalse([e for e in entries if e.get("step") == "tool.denied"])
        denied = self.conn.execute(
            "SELECT COUNT(*) FROM events WHERE run_id = ? AND type = 'tool.denied'",
            ("run_async",),
        ).fetchone()[0]
        self.assertEqual(denied, 0)


def _compact_events(turns: int = 20, *, payload: str = "tool output line\n" * 400) -> list[dict]:
    events: list[dict] = [
        {"type": "user.message", "data": {"content": "first user message"}}
    ]
    for turn in range(turns):
        events.append(
            {"type": "assistant.message", "data": {"content": f"turn {turn} reply"}}
        )
        events.append(
            {
                "type": "tool.execution_start",
                "data": {"toolCallId": f"c{turn}", "toolName": "bash"},
            }
        )
        events.append(
            {
                "type": "tool.execution_complete",
                "data": {"toolCallId": f"c{turn}", "result": {"content": payload}},
            }
        )
    return events


class CompactPostHookTests(unittest.TestCase):
    """SI-219: compact.post fires after compaction without changing the prompt."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.agent = AgentConfig(name="main", role="Chief of Staff")
        self.message = {
            "id": "msg_si219",
            "root_id": "root_si219",
            "reply_to": None,
            "sender": "main@example.com",
            "type": "task",
            "priority": 1,
            "subject": "compact post",
            "body": "compact then keep going",
            "refs_json": "{}",
        }

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _org(self, limits: dict | None = None) -> Org:
        return Org(
            agents={self.agent.name: self.agent},
            projects={},
            schedules=[],
            defaults={},
            source=self.root / "org.json",
            limits=limits or {},
        )

    def _build(self, *, events=None, runner_arg=None) -> tuple[str, dict]:
        meta: dict = {}
        prompt = prompts.build_prompt(
            agent=self.agent,
            project=None,
            message=self.message,
            org=self._org(),
            home=self.root,
            result_path=self.root / "runtime" / "out" / "run_si219" / "result.json",
            cwd=self.root,
            meta=meta,
            history=events,
            hook_runner=runner_arg,
        )
        return prompt, meta

    def test_compact_post_is_a_lifecycle_event(self) -> None:
        self.assertIn("compact.post", hooks.HOOK_EVENTS)

    def test_post_hook_fires_after_rewrite_with_before_after_bytes(self) -> None:
        calls: list[tuple[dict, str]] = []

        def post_hook(payload: dict) -> None:
            # The hook runs after rewriting, so payload["events"] is the live
            # compacted copy with the oldest payload already stubbed.
            calls.append((payload, payload["events"][3]["data"]["result"]["content"]))

        compacted, stats = context_budget.compact_history(
            _compact_events(), keep_turns=10, post_hook=post_hook
        )

        self.assertEqual(1, len(calls))
        self.assertEqual(1, stats["post_hook_calls"])
        self.assertEqual(10, stats["compacted"])
        payload, content_at_call = calls[0]
        self.assertTrue(content_at_call.startswith("[tool result elided: bash call c0,"))
        self.assertEqual(20, payload["turns"])
        self.assertEqual(10, payload["keep_turns"])
        self.assertEqual(10, payload["turns_compacted"])
        self.assertEqual(10, payload["compacted"])
        self.assertGreater(payload["before_bytes"], payload["after_bytes"])
        self.assertTrue(compacted[3]["data"]["result"]["content"].startswith("[tool result elided"))

    def test_post_hook_skips_when_nothing_is_compacted_and_records_errors(self) -> None:
        calls: list[dict] = []

        def post_hook(payload: dict) -> None:
            calls.append(payload)

        _, disabled = context_budget.compact_history(
            _compact_events(), keep_turns=0, post_hook=post_hook
        )
        _, tiny = context_budget.compact_history(
            _compact_events(payload="small"), keep_turns=10, post_hook=post_hook
        )
        self.assertEqual([], calls)
        self.assertEqual(0, disabled["post_hook_calls"])
        self.assertEqual(0, tiny["post_hook_calls"])

        def boom(payload: dict) -> None:
            raise RuntimeError("disk full")

        compacted, stats = context_budget.compact_history(
            _compact_events(), keep_turns=10, post_hook=boom
        )
        self.assertIn("disk full", stats["post_hook_error"])
        self.assertEqual(1, stats["post_hook_calls"])
        self.assertEqual(10, stats["compacted"])
        self.assertTrue(compacted[3]["data"]["result"]["content"].startswith("[tool result elided"))

    def test_configured_hook_runs_after_compaction_without_changing_prompt(self) -> None:
        capture = self.root / "compact.post.jsonl"
        script = self.root / "compact_post.py"
        script.write_text(
            "import sys\n"
            "data = sys.stdin.read()\n"
            f"open({str(capture)!r}, 'a', encoding='utf-8').write(data + '\\n')\n"
            "print('# Prior turns (compacted)\\n- prompt override must be ignored')\n",
            encoding="utf-8",
        )
        command = f"{sys.executable} {script}"
        target = self.root / "runtime" / "handoff" / "main--root_si219.md"
        baseline, base_meta = self._build(events=_compact_events())
        if target.exists():
            target.unlink()
        run_trace = trace.RunTrace(self.root / "runtime" / "runs", "run_si219", "msg_si219")
        hook_runner = hooks.HookRunner(
            {"compact.post": [command]}, run_trace, cwd=self.root
        )
        hooked, hooked_meta = self._build(events=_compact_events(), runner_arg=hook_runner)

        self.assertEqual(baseline, hooked)
        self.assertEqual(base_meta["history_compacted"], hooked_meta["history_compacted"])
        payloads = [
            json.loads(line)
            for line in capture.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertEqual(1, len(payloads))
        payload = payloads[0]
        self.assertEqual("compact.post", payload["event"])
        self.assertEqual("main", payload["agent"])
        self.assertEqual("msg_si219", payload["message_id"])
        self.assertEqual(20, payload["turns"])
        self.assertEqual(10, payload["keep_turns"])
        self.assertEqual(10, payload["turns_compacted"])
        self.assertGreater(payload["before_bytes"], payload["after_bytes"])
        entries = trace.read_trace(self.root / "runtime" / "runs", "run_si219")
        hooks_entries = [e for e in entries if e.get("step") == "hook.compact.post"]
        self.assertEqual(1, len(hooks_entries))
        entry = hooks_entries[0]
        self.assertEqual("ok", entry["status"])
        self.assertEqual(payload["before_bytes"], entry["before_bytes"])
        self.assertEqual(payload["after_bytes"], entry["after_bytes"])
        self.assertEqual(20, entry["turns"])
        self.assertEqual(10, entry["keep_turns"])
        self.assertEqual(10, entry["turns_compacted"])

    def test_unconfigured_hook_leaves_prompt_and_trace_identical(self) -> None:
        baseline, _ = self._build(events=_compact_events())
        target = self.root / "runtime" / "handoff" / "main--root_si219.md"
        if target.exists():
            target.unlink()
        run_trace = trace.RunTrace(
            self.root / "runtime" / "runs", "run_si219_none", "msg_si219"
        )
        # Another hook is configured, but not compact.post: nothing fires and
        # no trace line is written for compaction.
        hook_runner = hooks.HookRunner(
            {"run.end": [f"{sys.executable} {self.root / 'missing.py'}"]},
            run_trace,
            cwd=self.root,
        )
        hooked, _ = self._build(events=_compact_events(), runner_arg=hook_runner)
        self.assertEqual(baseline, hooked)
        self.assertEqual([], trace.read_trace(self.root / "runtime" / "runs", "run_si219_none"))


class ParseContinueTests(unittest.TestCase):
    """SI-200: exit-0 ``result.pre`` continue decision parsing."""

    def test_continue_decision_carries_reason_and_hook(self) -> None:
        decision = hooks.parse_continue(
            {
                "status": "ok",
                "exit_code": 0,
                "command": "guard.py",
                "stdout": json.dumps({"continue": True, "reason": "fix verify"}),
            }
        )
        self.assertEqual(decision["reason"], "fix verify")
        self.assertEqual(decision["hook"], "guard.py")

    def test_continue_without_reason_gets_default(self) -> None:
        decision = hooks.parse_continue(
            {"status": "ok", "stdout": json.dumps({"continue": True})}
        )
        self.assertIn("requested another turn", decision["reason"])

    def test_no_decision_nonzero_error_async_and_malformed_are_ignored(self) -> None:
        cases = [
            {"status": "ok", "stdout": ""},
            {"status": "ok", "stdout": "{}"},
            {"status": "ok", "stdout": json.dumps({"continue": False})},
            {"status": "ok", "stdout": "not json"},
            {"status": "error", "exit_code": 1, "stdout": json.dumps({"continue": True})},
            {"status": "timeout", "stdout": json.dumps({"continue": True})},
            {
                "status": "ok",
                "async": True,
                "stdout": json.dumps({"continue": True}),
            },
        ]
        for result in cases:
            with self.subTest(result=result):
                self.assertIsNone(hooks.parse_continue(result))


class ParseBlockTests(unittest.TestCase):
    """SI-218: exit-0 ``message.start`` block decision parsing."""

    def test_block_decision_carries_reason_and_hook(self) -> None:
        decision = hooks.parse_block(
            {
                "status": "ok",
                "exit_code": 0,
                "command": "guard.py",
                "stdout": json.dumps(
                    {"decision": "block", "reason": "malformed task"}
                ),
            }
        )
        self.assertEqual(decision["reason"], "malformed task")
        self.assertEqual(decision["hook"], "guard.py")

    def test_block_without_reason_gets_default(self) -> None:
        decision = hooks.parse_block(
            {"status": "ok", "stdout": json.dumps({"decision": "block"})}
        )
        self.assertIn("blocked by message.start hook", decision["reason"])

    def test_no_decision_nonzero_error_async_and_malformed_are_ignored(self) -> None:
        cases = [
            {"status": "ok", "stdout": ""},
            {"status": "ok", "stdout": "{}"},
            {"status": "ok", "stdout": json.dumps({"decision": "allow"})},
            {"status": "ok", "stdout": "not json"},
            {
                "status": "error",
                "exit_code": 1,
                "stdout": json.dumps({"decision": "block", "reason": "x"}),
            },
            {
                "status": "timeout",
                "stdout": json.dumps({"decision": "block", "reason": "x"}),
            },
            {
                "status": "ok",
                "async": True,
                "stdout": json.dumps({"decision": "block", "reason": "x"}),
            },
        ]
        for result in cases:
            with self.subTest(result=result):
                self.assertIsNone(hooks.parse_block(result))


class ResultPreRunTests(unittest.TestCase):
    """SI-200: one bounded continuation turn from a ``result.pre`` hook."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.mailbox = inbox.Mailbox(self.settings.mail_dir)
        self.agent = AgentConfig(name="main", role="Chief of Staff")
        self.payloads = self.home / "result-pre-payloads.jsonl"

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def _hook(self, stdout: str) -> str:
        script = _write_script(
            self.home,
            f"hook_result_pre_{abs(hash(stdout))}.py",
            "import json, sys\n"
            "data = sys.stdin.read()\n"
            f"open({str(self.payloads)!r}, 'a', encoding='utf-8').write(data + '\\n')\n"
            f"sys.stdout.write({stdout!r})\n",
        )
        return f"{sys.executable} {script}"

    def _run(self, hooks_config: dict, results: list[dict]):
        org = Org(
            agents={"main": self.agent},
            projects={},
            schedules=[],
            defaults={},
            source=self.home / "org.json",
            hooks=hooks_config,
        )
        message_id = inbox.enqueue(
            self.conn,
            Envelope.from_dict(
                {"to": "main", "from": "human", "type": "task", "subject": "s", "body": "b"}
            ),
            self.mailbox,
            ["main"],
        )
        inbox.claim(self.conn, "main", 600)
        message = self.conn.execute(
            "SELECT * FROM messages WHERE id = ?", (message_id,)
        ).fetchone()
        prompts: list[str] = []

        def fake_execute(**kwargs):
            prompts.append(kwargs["prompt"])
            payload = results[min(len(prompts) - 1, len(results) - 1)]
            kwargs["usage_path"].write_text("{}", encoding="utf-8")
            kwargs["transcript_path"].write_text("", encoding="utf-8")
            kwargs["log_path"].write_text("", encoding="utf-8")
            kwargs["result_path"].write_text(json.dumps(payload), encoding="utf-8")
            return runner.ExecResult(
                exit_code=0, last_text="", usage={}, timed_out=False, error=None
            )

        with mock.patch.object(runner, "_execute_job", side_effect=fake_execute), mock.patch.object(
            runner, "_journal"
        ), mock.patch.object(runner, "_persist_memories"), mock.patch.object(
            runner, "_enqueue_actions"
        ), mock.patch.object(runner, "_queue_email"):
            outcome = runner.run_message(
                conn=self.conn,
                settings=self.settings,
                org=org,
                message=message,
                mailbox=self.mailbox,
            )
        return outcome, prompts

    @staticmethod
    def _result(summary: str) -> dict:
        return {
            "status": "done",
            "summary": summary,
            "artifacts": [],
            "questions": [],
            "next_actions": [],
            "memories": [],
        }

    def test_continue_triggers_one_extra_turn_with_reason(self) -> None:
        stdout = json.dumps({"continue": True, "reason": "add the verify command"})
        outcome, prompts = self._run(
            {"result.pre": [self._hook(stdout)]},
            [self._result("first"), self._result("after continue")],
        )
        self.assertEqual(outcome.status, "done")
        self.assertEqual(len(prompts), 2)
        self.assertIn("add the verify command", prompts[1])
        stored = json.loads(
            self.conn.execute(
                "SELECT result_json FROM runs WHERE id = ?", (outcome.run_id,)
            ).fetchone()[0]
        )
        self.assertEqual(stored["summary"], "after continue")

        # Second decision is ignored at the hard cap of one continuation/run.
        audits = self.conn.execute(
            "SELECT detail_json FROM audit WHERE target = ?"
            " AND action = 'run.result_pre' ORDER BY id",
            (outcome.run_id,),
        ).fetchall()
        details = [json.loads(row[0]) for row in audits]
        self.assertEqual([d["action"] for d in details], ["continue", "ignored"])
        self.assertIn("max 1 per run", details[1]["ignored_reason"])
        self.assertIn("add the verify command", details[0]["reason"])

        entries = trace.read_trace(self.settings.runtime_dir, outcome.run_id)
        steps = [e for e in entries if e.get("step") == "result.pre"]
        self.assertEqual([s["status"] for s in steps], ["continue", "ignored"])
        hook_steps = [e for e in entries if e.get("step") == "hook.result.pre"]
        self.assertEqual(len(hook_steps), 2)
        payload_lines = [
            json.loads(line)
            for line in self.payloads.read_text(encoding="utf-8").splitlines()
        ]
        self.assertEqual([p["event"] for p in payload_lines], ["result.pre", "result.pre"])
        self.assertEqual([p["continuation"] for p in payload_lines], [0, 1])

    def test_exit_zero_without_decision_changes_nothing(self) -> None:
        outcome, prompts = self._run(
            {"result.pre": [self._hook("")]}, [self._result("unchanged")]
        )
        self.assertEqual(outcome.status, "done")
        self.assertEqual(len(prompts), 1)
        stored = json.loads(
            self.conn.execute(
                "SELECT result_json FROM runs WHERE id = ?", (outcome.run_id,)
            ).fetchone()[0]
        )
        self.assertEqual(stored["summary"], "unchanged")
        audits = [
            row[0]
            for row in self.conn.execute(
                "SELECT action FROM audit WHERE target = ? ORDER BY id",
                (outcome.run_id,),
            )
        ]
        self.assertIn("hook.result.pre", audits)
        self.assertNotIn("run.result_pre", audits)
        entries = trace.read_trace(self.settings.runtime_dir, outcome.run_id)
        self.assertEqual(
            [e for e in entries if e.get("step") == "result.pre"], []
        )
        self.assertEqual(
            len([e for e in entries if e.get("step") == "hook.result.pre"]), 1
        )


class RunStartBlockTests(unittest.TestCase):
    """SI-218: an exit-0 ``message.start`` block cancels before spawn."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.mailbox = inbox.Mailbox(self.settings.mail_dir)
        self.agent = AgentConfig(name="main", role="Chief of Staff")

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def _run(self, stdout: str):
        script = _write_script(
            self.home,
            f"hook_start_block_{abs(hash(stdout))}.py",
            f"import sys\nsys.stdin.read()\nsys.stdout.write({stdout!r})\n",
        )
        org = Org(
            agents={"main": self.agent},
            projects={},
            schedules=[],
            defaults={},
            source=self.home / "org.json",
            hooks={"message.start": [f"{sys.executable} {script}"]},
        )
        message_id = inbox.enqueue(
            self.conn,
            Envelope.from_dict(
                {"to": "main", "from": "human", "type": "task", "subject": "s", "body": "b"}
            ),
            self.mailbox,
            ["main"],
        )
        inbox.claim(self.conn, "main", 600)
        message = self.conn.execute(
            "SELECT * FROM messages WHERE id = ?", (message_id,)
        ).fetchone()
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
                        "summary": "ok",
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

        with mock.patch.object(
            runner, "preflight_cli_binary", return_value="/bin/true"
        ), mock.patch.object(
            runner, "_execute_job", side_effect=fake_execute
        ), mock.patch.object(runner, "_journal"), mock.patch.object(
            runner, "_persist_memories"
        ), mock.patch.object(runner, "_enqueue_actions"), mock.patch.object(
            runner, "_queue_email"
        ):
            outcome = runner.run_message(
                conn=self.conn,
                settings=self.settings,
                org=org,
                message=message,
                mailbox=self.mailbox,
            )
        return outcome, message_id, prompts

    def test_block_cancels_before_spawn_with_reason_and_audit(self) -> None:
        stdout = json.dumps({"decision": "block", "reason": "malformed task"})
        outcome, message_id, prompts = self._run(stdout)
        self.assertEqual(outcome.message_state, "cancelled")
        self.assertEqual(outcome.status, "cancelled")
        self.assertEqual(prompts, [])
        self.assertIn("malformed task", outcome.result.summary)
        row = self.conn.execute(
            "SELECT state, cancel_reason FROM messages WHERE id = ?", (message_id,)
        ).fetchone()
        self.assertEqual(row["state"], "cancelled")
        self.assertEqual(row["cancel_reason"], "malformed task")
        audit = self.conn.execute(
            "SELECT target, detail_json FROM audit"
            " WHERE action = 'run.message_start_blocked'"
        ).fetchone()
        self.assertIsNotNone(audit)
        self.assertEqual(audit["target"], outcome.run_id)
        detail = json.loads(audit["detail_json"])
        self.assertEqual(detail["reason"], "malformed task")
        entries = trace.read_trace(self.settings.runtime_dir, outcome.run_id)
        self.assertEqual(
            [e for e in entries if e.get("step") == "prompt.assembled"], []
        )
        result_path = self.settings.out_dir / outcome.run_id / "result.json"
        stored = json.loads(result_path.read_text(encoding="utf-8"))
        self.assertIn("malformed task", stored["summary"])

    def test_no_output_keeps_current_behaviour(self) -> None:
        outcome, message_id, prompts = self._run("")
        self.assertEqual(outcome.status, "done")
        self.assertEqual(outcome.message_state, "done")
        self.assertEqual(len(prompts), 1)
        row = self.conn.execute(
            "SELECT state FROM messages WHERE id = ?", (message_id,)
        ).fetchone()
        self.assertEqual(row["state"], "done")
        audit = self.conn.execute(
            "SELECT COUNT(*) FROM audit WHERE action = 'run.message_start_blocked'"
        ).fetchone()[0]
        self.assertEqual(audit, 0)


if __name__ == "__main__":
    unittest.main()
