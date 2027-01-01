"""Codex CLI runner-seam pilot: default-off flag, provider and hooks.

Offline: a fake Codex launcher emits the Codex JSONL shape; no network call.

Run with:
    python3 -m unittest system.tests.test_codex_pilot -v
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import codex_runner, db, inbox, runner  # noqa: E402
from agentsctl.config import AgentConfig, ConfigError, Org, Settings  # noqa: E402
from agentsctl.models import AgentResult, Envelope  # noqa: E402

FAKE_CODEX = r"""
const fs = require("fs");
let prompt = "";
try { prompt = fs.readFileSync(0, "utf8"); } catch (e) {}
const args = process.argv.slice(2);
const outIdx = args.indexOf("--output-last-message");
const outPath = outIdx >= 0 ? args[outIdx + 1] : null;
if (process.env.FAKE_CODEX_ENV) fs.writeFileSync(process.env.FAKE_CODEX_ENV, JSON.stringify({args, home: process.env.CODEX_HOME, key: process.env.CODEX_API_KEY ? "set" : "missing"}));
const tail = prompt.split("# Output path").pop() || "";
const m = tail.match(/(\/[^\s]+result\.json)/);
if (m) fs.writeFileSync(m[1], JSON.stringify({status:"done", summary:"fake codex done", artifacts:[{type:"file", url:m[1], description:"result"}]}));
if (outPath) fs.writeFileSync(outPath, "fake codex done");
const emit = (o) => process.stdout.write(JSON.stringify(o) + "\n");
emit({type:"thread.started", thread_id:"thread-123"});
emit({type:"turn.started"});
emit({type:"item.started", item:{id:"item_1", type:"command_execution", command:"echo hi", status:"in_progress"}});
emit({type:"item.completed", item:{id:"item_1", type:"command_execution", command:"echo hi", aggregated_output:"hi", exit_code:0, status:"completed"}});
emit({type:"item.completed", item:{id:"item_2", type:"agent_message", text:"fake codex done"}});
emit({type:"turn.completed", usage:{input_tokens:1000, cached_input_tokens:900, output_tokens:50}});
"""


class CodexPilotTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(
            home=self.home,
            file_env={
                "AGENTS_CODEX_PILOT": "triage",
                "COPILOT_PROVIDER_BASE_URL": "https://api.openscale.so/anthropic",
                "COPILOT_MODEL": "deepseek/deepseek-v4.1-flash",
                "COPILOT_PROVIDER_API_KEY": "test-secret-key",
            },
            env={},
        )
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def test_pilot_is_default_off(self) -> None:
        agent = AgentConfig(name="triage", pilot="codex")
        self.assertFalse(codex_runner.pilot_enabled(Settings(home=self.home, file_env={}, env={}), agent))
        self.assertTrue(codex_runner.pilot_enabled(self.settings, agent))
        self.assertFalse(codex_runner.pilot_enabled(self.settings, AgentConfig(name="ops")))

    def test_config_rejects_unknown_pilot(self) -> None:
        path = self.home / "org.json"
        path.write_text(json.dumps({"agents": {"triage": {"pilot": "bogus"}}}), encoding="utf-8")
        with self.assertRaisesRegex(ConfigError, "pilot must be one of"):
            Org.load(path)

    def test_provider_translates_anthropic_base_to_responses(self) -> None:
        provider = codex_runner.provider_config(self.settings)
        self.assertEqual(provider["base_url"], "https://api.openscale.so/v1")
        self.assertEqual(provider["model"], "deepseek/deepseek-v4.1-flash")
        home = codex_runner.codex_home(self.settings, AgentConfig(name="triage"))
        config = codex_runner.write_config(home, provider)
        text = config.read_text(encoding="utf-8")
        self.assertIn('base_url = "https://api.openscale.so/v1"', text)
        self.assertIn('wire_api = "responses"', text)
        self.assertNotIn("test-secret-key", text)

    def test_provider_refuses_non_openscale(self) -> None:
        self.settings.file_env["COPILOT_PROVIDER_BASE_URL"] = "https://api.deepseek.com/anthropic"
        with self.assertRaises(codex_runner.CodexUnavailable):
            codex_runner.provider_config(self.settings)

    def test_event_translation_maps_tools_and_usage(self) -> None:
        start = codex_runner.translate_event(
            {"type": "item.started", "item": {"id": "i1", "type": "command_execution", "command": "echo hi"}}
        )
        self.assertEqual(start[0]["type"], "tool.execution_start")
        self.assertEqual(start[0]["data"]["toolName"], "shell")
        done = codex_runner.translate_event(
            {"type": "item.completed", "item": {"id": "i1", "type": "command_execution", "command": "echo hi", "aggregated_output": "hi", "exit_code": 0}}
        )
        self.assertEqual(done[0]["type"], "tool.execution_complete")
        self.assertTrue(done[0]["data"]["success"])
        usage = codex_runner.translate_event(
            {"type": "turn.completed", "usage": {"input_tokens": 1000, "cached_input_tokens": 900, "output_tokens": 50}}
        )
        self.assertEqual(usage[0]["data"], {"inputTokens": 1000, "outputTokens": 50, "cacheReadTokens": 900})

    def test_file_change_preserves_patch_and_old_text(self) -> None:
        item = {
            "id": "fc1",
            "type": "file_change",
            "status": "in_progress",
            "changes": [{"path": "a.py", "kind": "update", "diff": "@@ -1 +1 @@\n-old\n+new"}],
            "patch": "*** Begin Patch\n*** Update File: a.py\n@@\n-old\n+new\n*** End Patch",
            "old_text": "old",
            "new_text": "new",
            "aggregated_output": "old -> new",
        }
        start = codex_runner.translate_event({"type": "item.started", "item": item})
        self.assertEqual(start[0]["type"], "tool.execution_start")
        self.assertEqual(start[0]["data"]["toolName"], "apply_patch")
        args = start[0]["data"]["arguments"]
        self.assertEqual(args["changes"], item["changes"])
        self.assertEqual(args["patch"], item["patch"])
        self.assertEqual(args["old_text"], "old")
        self.assertEqual(args["new_text"], "new")
        self.assertEqual(args["aggregated_output"], "old -> new")

        done = codex_runner.translate_event(
            {"type": "item.completed", "item": {**item, "status": "completed"}}
        )
        self.assertEqual(done[0]["type"], "tool.execution_complete")
        self.assertTrue(done[0]["data"]["success"])
        self.assertEqual(done[0]["data"]["arguments"], args)
        payload = json.loads(done[0]["data"]["result"]["content"])
        self.assertEqual(payload["changes"], item["changes"])
        self.assertEqual(payload["old_text"], "old")
        self.assertEqual(payload["patch"], item["patch"])

    def test_file_change_without_old_text_keeps_changes_fallback(self) -> None:
        changes = [{"path": "gone.py", "kind": "delete"}]
        item = {"id": "fc2", "type": "file_change", "status": "completed", "changes": changes}
        start = codex_runner.translate_event({"type": "item.started", "item": item})
        self.assertEqual(start[0]["data"]["arguments"], {"changes": changes})
        done = codex_runner.translate_event({"type": "item.completed", "item": item})
        self.assertEqual(done[0]["data"]["arguments"], {"changes": changes})
        self.assertEqual(done[0]["data"]["result"]["content"], json.dumps(changes))
        command = codex_runner.translate_event(
            {"type": "item.started", "item": {"id": "c1", "type": "command_execution", "command": "echo hi"}}
        )
        self.assertEqual(command[0]["data"]["arguments"], {"command": "echo hi"})

    def test_resume_argv_uses_resume_flag_set(self) -> None:
        fake = self.home / "fake-codex.js"
        fake.write_text("", encoding="utf-8")
        self.settings.file_env["AGENTS_CODEX_BIN"] = str(fake)
        argv = codex_runner.build_argv(
            settings=self.settings,
            agent=AgentConfig(name="triage", pilot="codex"),
            cwd=self.home,
            out_dir=self.home,
            session_id="thread-123",
            resume=True,
            sandbox=False,
            extra_dirs=[self.home],
        )
        self.assertEqual(argv[:4], ["node", str(fake), "exec", "resume"])
        self.assertNotIn("-C", argv)
        self.assertNotIn("-s", argv)
        self.assertNotIn("--add-dir", argv)
        self.assertIn('sandbox_mode="workspace-write"', argv)
        self.assertEqual(argv[-1], "thread-123")

    def test_run_message_uses_codex_and_fires_hooks(self) -> None:
        fake = self.home / "fake-codex.js"
        fake.write_text(FAKE_CODEX, encoding="utf-8")
        snapshot = self.home / "fake-env.json"
        hook_log = self.home / "hooks.log"
        hook = (
            "python3 -c "
            + repr(
                "import json,sys,pathlib; e=json.load(sys.stdin); "
                f"pathlib.Path({str(hook_log)!r}).open('a').write(e['event']+'\\n')"
            )
        )
        self.settings.file_env["AGENTS_CODEX_BIN"] = str(fake)
        os.environ["FAKE_CODEX_ENV"] = str(snapshot)
        try:
            org = Org(
                agents={"triage": AgentConfig(
                    name="triage", agent_id="triage", pilot="codex",
                    model="deepseek/deepseek-v4.1-flash", enable_memory=False,
                )},
                projects={}, schedules=[], defaults={}, source=self.home / "org.json",
                hooks={"message.start": [hook], "tool.pre": [hook], "tool.post": [hook], "run.end": [hook]},
            )
            message_id = inbox.enqueue(
                self.conn,
                Envelope.from_dict({
                    "to": "triage", "from": "human", "type": "task",
                    "subject": "classify this", "body": "real inbox message", "priority": "normal",
                }),
                inbox.Mailbox(self.settings.mail_dir), ["triage"],
            )
            claimed = inbox.claim(self.conn, "triage", 600)
            self.assertEqual(claimed["id"], message_id)
            outcome = runner.run_message(
                conn=self.conn, settings=self.settings, org=org,
                message=claimed, mailbox=inbox.Mailbox(self.settings.mail_dir),
            )
        finally:
            os.environ.pop("FAKE_CODEX_ENV", None)
        self.assertEqual(outcome.status, "done", outcome.error)
        self.assertEqual(outcome.message_state, "done")
        row = self.conn.execute("SELECT state, session_id FROM messages WHERE id = ?", (message_id,)).fetchone()
        self.assertEqual(row["state"], "done")
        self.assertEqual(row["session_id"], "thread-123")
        env_info = json.loads(snapshot.read_text(encoding="utf-8"))
        self.assertIn("--skip-git-repo-check", env_info["args"])
        self.assertEqual(env_info["key"], "set")
        fired = hook_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(fired.count("message.start"), 1)
        self.assertEqual(fired.count("tool.pre"), 1)
        self.assertEqual(fired.count("tool.post"), 1)
        self.assertEqual(fired.count("run.end"), 1)
        usage = json.loads((self.settings.out_dir / outcome.run_id / "usage.json").read_text())
        metrics = next(iter(usage["modelMetrics"].values()))["usage"]
        self.assertEqual(metrics["inputTokens"], 1000)
        self.assertEqual(metrics["cacheReadTokens"], 900)
        result = json.loads((self.settings.out_dir / outcome.run_id / "result.json").read_text())
        self.assertEqual(result["status"], "done")


if __name__ == "__main__":
    unittest.main()
