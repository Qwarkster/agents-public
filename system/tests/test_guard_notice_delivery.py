"""Guard notices in job mode: trace-only by default, in-band via the CLI hook.

A job-mode child gets its prompt on stdin and the runner closes the pipe, so it
cannot be steered through ACP. These tests pin the contract:

* with ``stop_policy.in_band_notices`` off (the default) the trace marks each
  mid-run ``session.warning`` ``delivery="trace_only"`` (the ACP path marks rows
  ``steer``), so triage never reads "warned" as "told";
* the start-of-run prompt is the only notice such a child receives, and it is
  written verbatim to the child's stdin (see also ``test_prompt_limits``);
* with the flag on, job-mode notices are queued under
  ``runtime/out/<run_id>/notices``, the repo-owned CLI plugin
  (``system/cli_plugin``) hands them to the model as ``additionalContext`` on
  ``postToolUse`` / ``postToolUseFailure``, and the runner records each
  delivery as a ``session.steer`` event plus a delivered steering row.

Offline: a fake child records the prompt it received and writes the event
stream, so no model call is made.

Run with:
    python3 -m unittest system.tests.test_guard_notice_delivery -v
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import cli_notices, db, hooks as hooks_store, inbox, prompts, runner  # noqa: E402
from agentsctl import read_nudge as read_nudge_store  # noqa: E402
from agentsctl.config import AgentConfig, Org, Settings  # noqa: E402
from agentsctl.models import Envelope  # noqa: E402

_PLUGIN_DIR = Path(__file__).resolve().parents[2] / "system" / "cli_plugin"
_HOOK = _PLUGIN_DIR / "notice_hook.py"
_GUARD_HOOK = _PLUGIN_DIR / "guard_hook.py"
_REPO_ROOT = _PLUGIN_DIR.parents[1]


def _script(root: Path, name: str, events: list[dict], prompt_out: Path) -> Path:
    path = root / name
    path.write_text(
        "import json, sys, time\n"
        f"prompt_out = {str(prompt_out)!r}\n"
        "received = sys.stdin.read()\n"
        "open(prompt_out, 'w', encoding='utf-8').write(received)\n"
        f"events = {json.dumps(events)}\n"
        "for event in events:\n"
        "    print(json.dumps(event), flush=True)\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    return path


def _turn(turn_id: int) -> dict:
    return {"type": "assistant.turn_start", "data": {"turnId": str(turn_id)}}


def _repeat(command: str) -> dict:
    return {
        "type": "tool.execution_start",
        "data": {"toolName": "bash", "toolCallId": "c1", "arguments": {"command": command}},
    }


class JobGuardNoticeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name)
        config = self.home / "system" / "config"
        config.mkdir(parents=True)
        (config / "org.json").write_text(
            json.dumps({"stop_policy": {"turn_budget": 4, "notice_in_prompt": True}}),
            encoding="utf-8",
        )
        self.settings = Settings(
            home=self.home, file_env={}, env={"AGENTS_MAX_REPEAT_CALLS": "2"}
        )
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.addCleanup(self.conn.close)
        self.out_dir = self.home / "runtime" / "out" / "run_job"
        self.out_dir.mkdir(parents=True)
        self.result_path = self.out_dir / "result.json"
        self.agent = AgentConfig(name="ops", role="Org infrastructure engineer")
        mailbox = inbox.Mailbox(self.settings.mail_dir)
        message_id = inbox.enqueue(
            self.conn,
            Envelope.from_dict(
                {
                    "to": "ops",
                    "from": "main",
                    "type": "task",
                    "subject": "guard notices",
                    "body": "Run the task.",
                }
            ),
            mailbox,
            ["ops"],
        )
        self.message = {
            "id": message_id,
            "root_id": "root_job",
            "reply_to": None,
            "sender": "main@example.com",
            "type": "task",
            "priority": 1,
            "subject": "guard notices",
            "body": "Run the task.",
            "refs_json": "{}",
        }

    def _prompt(self) -> str:
        return prompts.build_prompt(
            agent=self.agent,
            project=None,
            message=self.message,
            org=Org(
                agents={self.agent.name: self.agent},
                projects={},
                schedules=[],
                defaults={},
                source=self.home / "system" / "config" / "org.json",
                prompt={},
            ),
            home=self.home,
            result_path=self.result_path,
            cwd=self.home,
            settings=self.settings,
        )

    def _run(self, events: list[dict], prompt: str = "hi") -> tuple[list[dict], str]:
        prompt_out = self.home / "received-prompt.txt"
        script = _script(self.home, "fake_copilot.py", events, prompt_out)
        log_path = self.home / "job.log"
        log_path.write_text("", encoding="utf-8")
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, project, mode, status, transcript_path, started_at)"
            " VALUES ('run_job', ?, 'ops', NULL, 'job', 'running', ?, ?)",
            (self.message["id"], str(self.home / "job.jsonl"), db.iso()),
        )
        runner._execute_job(
            conn=self.conn,
            settings=self.settings,
            argv=[sys.executable, str(script)],
            prompt=prompt,
            cwd=self.home,
            env={"PATH": "/usr/bin:/bin"},
            log_path=log_path,
            transcript_path=self.home / "job.jsonl",
            usage_path=self.home / "job-usage.json",
            run_id="run_job",
            message=self.message,
            timeout=30,
            on_start=None,
            result_path=self.result_path,
            agent=self.agent,
        )
        rows = self.conn.execute(
            "SELECT payload FROM events WHERE run_id = 'run_job'"
            " AND type = 'session.warning' ORDER BY seq"
        ).fetchall()
        warnings = []
        for row in rows:
            data = json.loads(row["payload"]).get("data")
            if isinstance(data, dict) and ("turn_budget" in data or "loop_guard" in data):
                warnings.append(data)
        return warnings, prompt_out.read_text(encoding="utf-8")

    def test_turn_budget_warning_is_trace_only_and_prompt_is_delivered(self) -> None:
        prompt = self._prompt()
        warnings, received = self._run([_turn(i) for i in range(1, 7)], prompt=prompt)

        # The only notice the run can see is the prompt, and it arrived intact.
        self.assertEqual(received, prompt)
        self.assertIn("# Limits", received)
        self.assertIn("at most 4 model turns", received)

        self.assertEqual([w["turn_budget"]["limit"] for w in warnings], [4, 4])
        for warning in warnings:
            self.assertEqual(warning["delivery"], "trace_only")
        result = json.loads(self.result_path.read_text(encoding="utf-8"))
        self.assertEqual(result["stop_cause"], "turn_budget")

    def test_loop_guard_warning_is_trace_only(self) -> None:
        warnings, _ = self._run([_repeat("grep -n x file") for _ in range(3)])

        self.assertEqual(len(warnings), 1)
        self.assertEqual(warnings[0]["delivery"], "trace_only")
        self.assertEqual(warnings[0]["loop_guard"]["action"], "warn")
        # The recorded warning must not claim a notice was delivered: nothing
        # reaches a job-mode child after its prompt, so triage has to read this
        # row as "warned", not "told".
        self.assertNotIn("notice sent", warnings[0]["loop_guard"]["message"])
        self.assertIn("hand off", warnings[0]["loop_guard"]["message"])
        result = json.loads(self.result_path.read_text(encoding="utf-8"))
        self.assertEqual(result["stop_cause"], "loop_guard")
        guard = json.loads((self.out_dir / "loop-guard.json").read_text(encoding="utf-8"))
        self.assertEqual(guard["action"], "handoff")

    def test_steer_rows_are_named_as_delivered(self) -> None:
        event = runner._notice_event(
            "loop_guard", "notice", {"action": "warn"}, delivery="steer"
        )
        self.assertEqual(event["type"], "session.warning")
        self.assertEqual(event["data"]["delivery"], "steer")
        self.assertEqual(event["data"]["loop_guard"], {"action": "warn"})


class NoticeQueueTests(unittest.TestCase):
    """The plugin hook: queued files -> one additionalContext payload."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.notice_dir = self.root / "out" / "notices"

    def _hook(self, env: dict | None = None, payload: str = "{}"):
        environment = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
        if env is not None:
            environment.update(env)
        return subprocess.run(
            [sys.executable, str(_HOOK)],
            input=payload,
            text=True,
            capture_output=True,
            env=environment,
            timeout=10,
        )

    def test_hook_delivers_queued_notices_once(self) -> None:
        self.assertTrue(
            cli_notices.enqueue(
                self.notice_dir, actor="turn_budget", text="ONE", kind="turn_budget"
            )
        )
        self.assertTrue(
            cli_notices.enqueue(
                self.notice_dir, actor="read_nudge", text="TWO", kind="read_nudge"
            )
        )

        done = self._hook({"AGENTS_NOTICE_DIR": str(self.notice_dir)})
        self.assertEqual(done.returncode, 0)
        context = json.loads(done.stdout)["additionalContext"]
        self.assertIn("[runner notice: turn_budget]", context)
        self.assertIn("ONE", context)
        self.assertIn("[runner notice: read_nudge]", context)
        self.assertIn("TWO", context)
        self.assertEqual(list(self.notice_dir.glob("*.json")), [])

        again = self._hook({"AGENTS_NOTICE_DIR": str(self.notice_dir)})
        self.assertEqual(again.returncode, 0)
        self.assertEqual(again.stdout.strip(), "")

        tail = cli_notices.DeliveryTail(self.notice_dir)
        delivered = tail.poll()
        self.assertEqual(
            [item["actor"] for item in delivered], ["turn_budget", "read_nudge"]
        )
        self.assertEqual(tail.poll(), [])
        lines = cli_notices.deliveries_path(self.notice_dir).read_text(
            encoding="utf-8"
        ).splitlines()
        self.assertEqual(len(lines), 2)

    def test_hook_noops_without_env_or_notices(self) -> None:
        missing = self._hook({})
        self.assertEqual(missing.returncode, 0)
        self.assertEqual(missing.stdout.strip(), "")
        empty = self._hook({"AGENTS_NOTICE_DIR": str(self.root / "missing")})
        self.assertEqual(empty.returncode, 0)
        self.assertEqual(empty.stdout.strip(), "")

    def test_plugin_manifest_declares_both_tool_hooks(self) -> None:
        manifest = json.loads((_PLUGIN_DIR / "plugin.json").read_text(encoding="utf-8"))
        self.assertTrue(manifest.get("name"))
        hooks = json.loads(
            (_PLUGIN_DIR / "hooks" / "hooks.json").read_text(encoding="utf-8")
        )
        self.assertEqual(hooks["version"], 1)
        for event in ("postToolUse", "postToolUseFailure"):
            entries = hooks["hooks"][event]
            self.assertEqual(len(entries), 1)
            self.assertIn("$COPILOT_PLUGIN_ROOT/notice_hook.py", entries[0]["bash"])
        guard_entries = hooks["hooks"]["preToolUse"]
        self.assertEqual(len(guard_entries), 1)
        self.assertIn("$COPILOT_PLUGIN_ROOT/guard_hook.py", guard_entries[0]["bash"])
        self.assertEqual(guard_entries[0]["timeoutSec"], 10)

    def test_ensure_user_hook_installs_once_and_is_idempotent(self) -> None:
        from types import SimpleNamespace

        home = self.root / "org"
        plugin = home / "system" / "cli_plugin"
        plugin.mkdir(parents=True)
        (plugin / "notice_hook.py").write_text("# stub\n", encoding="utf-8")
        (plugin / "guard_hook.py").write_text("# stub\n", encoding="utf-8")
        env = {"COPILOT_HOME": str(self.root / "copilot-home")}

        target = cli_notices.ensure_user_hook(SimpleNamespace(home=home), env=env)
        self.assertEqual(target, cli_notices.user_hook_path(env))
        first = target.read_text(encoding="utf-8")
        doc = json.loads(first)
        for event in ("postToolUse", "postToolUseFailure"):
            self.assertEqual(len(doc["hooks"][event]), 1)
            self.assertIn(str(plugin / "notice_hook.py"), doc["hooks"][event][0]["bash"])
        self.assertEqual(len(doc["hooks"]["preToolUse"]), 1)
        self.assertIn(str(plugin / "guard_hook.py"), doc["hooks"]["preToolUse"][0]["bash"])

        self.assertEqual(
            cli_notices.ensure_user_hook(SimpleNamespace(home=home), env=env), target
        )
        self.assertEqual(target.read_text(encoding="utf-8"), first)
        self.assertEqual(list(target.parent.glob("*.tmp")), [])

        (plugin / "notice_hook.py").unlink()
        self.assertIsNone(
            cli_notices.ensure_user_hook(SimpleNamespace(home=home), env=env)
        )


class InBandNoticeDeliveryTests(unittest.TestCase):
    """Opt-in job-mode in-band delivery through the CLI plugin hook."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name)
        config = self.home / "system" / "config"
        config.mkdir(parents=True)
        self.config_path = config / "org.json"
        self.config_path.write_text(
            json.dumps(
                {
                    "stop_policy": {
                        "turn_budget": 4,
                        "notice_in_prompt": True,
                        "in_band_notices": True,
                    }
                }
            ),
            encoding="utf-8",
        )
        (self.home / "system" / "cli_plugin").mkdir(parents=True)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.addCleanup(self.conn.close)
        self.out_dir = self.settings.out_dir / "run_inband"
        self.out_dir.mkdir(parents=True)
        self.notice_dir = cli_notices.notices_dir(self.out_dir)
        self.notice_dir.mkdir(parents=True)
        self.message = {
            "id": "msg_inband",
            "project": None,
            "subject": "guard notices",
            "root_id": "root_inband",
            "type": "task",
            "body": "Run the task.",
        }
        self.agent = AgentConfig(name="ops", role="Org infrastructure engineer")

    def _argv(self):
        return runner.build_argv(
            settings=self.settings,
            agent=self.agent,
            project=None,
            message=self.message,
            profile_dir=self.home / "agents" / "ops",
            out_dir=self.out_dir,
            session_id="session-1",
            resume=False,
            sandbox=False,
        )

    def test_build_argv_adds_plugin_dir_only_when_enabled(self) -> None:
        argv = self._argv()
        self.assertIn("--plugin-dir", argv)
        self.assertEqual(
            argv[argv.index("--plugin-dir") + 1],
            str(self.home / "system" / "cli_plugin"),
        )
        self.config_path.write_text(json.dumps({"stop_policy": {}}), encoding="utf-8")
        disabled = self._argv()
        self.assertNotIn("--plugin-dir", disabled)

    def test_turn_budget_notice_reaches_model_through_cli_hook(self) -> None:
        hook_out = self.out_dir / "hook_output.json"
        script = self.home / "fake_cli.py"
        script.write_text(
            "import json, os, subprocess, sys, time\n"
            "from pathlib import Path\n"
            "sys.stdin.read()\n"
            "notice_dir = Path(os.environ['AGENTS_NOTICE_DIR'])\n"
            f"hook = Path({str(_HOOK)!r})\n"
            f"out = Path({str(hook_out)!r})\n"
            "def emit(turn):\n"
            "    print(json.dumps({'type': 'assistant.turn_start',"
            " 'data': {'turnId': str(turn)}}), flush=True)\n"
            "emit(1)\n"
            "emit(2)\n"
            "deadline = time.time() + 5\n"
            "while time.time() < deadline and not list(notice_dir.glob('*.json')):\n"
            "    time.sleep(0.02)\n"
            "done = subprocess.run([sys.executable, str(hook)], input='{}',"
            " text=True, capture_output=True, env=os.environ, timeout=10)\n"
            "out.write_text(done.stdout, encoding='utf-8')\n"
            "emit(3)\n"
            "emit(4)\n"
            "time.sleep(5)\n",
            encoding="utf-8",
        )
        now = db.iso()
        self.conn.execute(
            "INSERT INTO messages(id, root_id, sender, recipient, type, subject,"
            " created_at, updated_at) VALUES ('msg_inband', 'msg_inband', 'main',"
            " 'ops', 'task', 'guard notices', ?, ?)",
            (now, now),
        )
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, project, mode, status,"
            " transcript_path, started_at)"
            " VALUES ('run_inband', 'msg_inband', 'ops', NULL, 'job', 'running',"
            " ?, ?)",
            (str(self.home / "job.jsonl"), db.iso()),
        )
        log_path = self.home / "job.log"
        log_path.write_text("", encoding="utf-8")
        result = runner._execute_job(
            conn=self.conn,
            settings=self.settings,
            argv=[sys.executable, str(script)],
            prompt="hi",
            cwd=self.home,
            env={
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "AGENTS_NOTICE_DIR": str(self.notice_dir),
            },
            log_path=log_path,
            transcript_path=self.home / "job.jsonl",
            usage_path=self.home / "job-usage.json",
            run_id="run_inband",
            message=self.message,
            timeout=30,
            on_start=None,
            result_path=self.out_dir / "result.json",
            agent=self.agent,
            notice_dir=self.notice_dir,
            kill_grace=0.3,
        )

        self.assertEqual(result.stop_cause, "turn_budget")
        hook_payload = json.loads(hook_out.read_text(encoding="utf-8"))
        self.assertIn("2 of 4", hook_payload["additionalContext"])
        self.assertIn("result.json", hook_payload["additionalContext"])
        self.assertNotIn("3 of 4", hook_payload["additionalContext"])

        warnings = []
        for row in self.conn.execute(
            "SELECT payload FROM events WHERE run_id = 'run_inband'"
            " AND type = 'session.warning' ORDER BY seq"
        ):
            data = json.loads(row["payload"]).get("data") or {}
            if "turn_budget" in data:
                warnings.append(data)
        self.assertEqual([w["turn_budget"]["turns"] for w in warnings], [2, 3])
        self.assertEqual({w["delivery"] for w in warnings}, {"steer"})

        steers = self.conn.execute(
            "SELECT payload FROM events WHERE run_id = 'run_inband'"
            " AND type = 'session.steer' ORDER BY seq"
        ).fetchall()
        self.assertEqual(len(steers), 1)
        steer = json.loads(steers[0]["payload"])["data"]
        self.assertEqual(steer["channel"], "cli_hook")
        self.assertEqual(steer["actor"], "turn_budget")
        self.assertIn("2 of 4", steer["text"])

        rows = self.conn.execute(
            "SELECT actor, state, text FROM steering WHERE run_id = 'run_inband'"
        ).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["actor"], rows[0]["state"]), ("turn_budget", "delivered"))
        self.assertIn("2 of 4", rows[0]["text"])
        # The turn-3 warn was queued after the only hook call: it stays pending.
        self.assertEqual(len(list(self.notice_dir.glob("*.json"))), 1)

    def test_resumed_job_delivers_notice_through_user_hook(self) -> None:
        """CLI 1.0.129 drops --plugin-dir hooks on resume; the user hook works."""
        plugin = self.home / "system" / "cli_plugin"
        plugin.mkdir(parents=True, exist_ok=True)
        (plugin / "notice_hook.py").write_text(
            _HOOK.read_text(encoding="utf-8"), encoding="utf-8"
        )
        copilot_home = self.home / "copilot-home"
        hook_out = self.out_dir / "user_hook_output.json"
        script = self.home / "fake_resumed_cli.py"
        script.write_text(
            "import json, os, subprocess, sys, time\n"
            "from pathlib import Path\n"
            "sys.stdin.read()\n"
            "notice_dir = Path(os.environ['AGENTS_NOTICE_DIR'])\n"
            "hooks_file = Path(os.environ['COPILOT_HOME']) / 'hooks'"
            " / 'agents-runner-notices.json'\n"
            "doc = json.loads(hooks_file.read_text(encoding='utf-8'))\n"
            "command = doc['hooks']['postToolUse'][0]['bash']\n"
            f"out = Path({str(hook_out)!r})\n"
            "def emit(turn):\n"
            "    print(json.dumps({'type': 'assistant.turn_start',"
            " 'data': {'turnId': str(turn)}}), flush=True)\n"
            "emit(1)\n"
            "emit(2)\n"
            "deadline = time.time() + 5\n"
            "while time.time() < deadline and not list(notice_dir.glob('*.json')):\n"
            "    time.sleep(0.02)\n"
            "done = subprocess.run(command, shell=True, input='{}',"
            " text=True, capture_output=True, env=os.environ, timeout=10)\n"
            "out.write_text(done.stdout, encoding='utf-8')\n"
            "emit(3)\n"
            "emit(4)\n"
            "time.sleep(5)\n",
            encoding="utf-8",
        )
        now = db.iso()
        self.conn.execute(
            "INSERT INTO messages(id, root_id, sender, recipient, type, subject,"
            " created_at, updated_at) VALUES ('msg_inband', 'msg_inband', 'main',"
            " 'ops', 'task', 'guard notices', ?, ?)",
            (now, now),
        )
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, project, mode, status,"
            " transcript_path, started_at)"
            " VALUES ('run_inband', 'msg_inband', 'ops', NULL, 'job', 'running',"
            " ?, ?)",
            (str(self.home / "job.jsonl"), db.iso()),
        )
        log_path = self.home / "job.log"
        log_path.write_text("", encoding="utf-8")
        result = runner._execute_job(
            conn=self.conn,
            settings=self.settings,
            argv=[sys.executable, str(script)],
            prompt="hi",
            cwd=self.home,
            env={
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "AGENTS_NOTICE_DIR": str(self.notice_dir),
                "COPILOT_HOME": str(copilot_home),
            },
            log_path=log_path,
            transcript_path=self.home / "job.jsonl",
            usage_path=self.home / "job-usage.json",
            run_id="run_inband",
            message=self.message,
            timeout=30,
            on_start=None,
            result_path=self.out_dir / "result.json",
            agent=self.agent,
            notice_dir=self.notice_dir,
            kill_grace=0.3,
        )

        self.assertEqual(result.stop_cause, "turn_budget")
        self.assertTrue(
            (copilot_home / "hooks" / "agents-runner-notices.json").is_file()
        )
        hook_payload = json.loads(hook_out.read_text(encoding="utf-8"))
        self.assertIn("2 of 4", hook_payload["additionalContext"])
        self.assertIn("result.json", hook_payload["additionalContext"])
        steers = self.conn.execute(
            "SELECT payload FROM events WHERE run_id = 'run_inband'"
            " AND type = 'session.steer' ORDER BY seq"
        ).fetchall()
        self.assertEqual(len(steers), 1)
        self.assertEqual(
            json.loads(steers[0]["payload"])["data"]["channel"], "cli_hook"
        )
        rows = self.conn.execute(
            "SELECT actor, state FROM steering WHERE run_id = 'run_inband'"
        ).fetchall()
        self.assertEqual((rows[0]["actor"], rows[0]["state"]), ("turn_budget", "delivered"))

    def test_sibling_helpers_route_to_notice_files(self) -> None:
        settings = self.settings
        nd = self.notice_dir
        # Read nudge.
        nudge = read_nudge_store.ReadNudge()
        pending: dict[str, bool] = {}
        for call_id, command in (("a", "sed -n 1p f.py"), ("b", "grep -n x f.py")):
            nudge.observe_start(
                {
                    "type": "tool.execution_start",
                    "data": {
                        "toolCallId": call_id,
                        "toolName": "bash",
                        "arguments": {"command": command},
                    },
                },
                {},
                pending,
            )
            if call_id == "a":
                nudge.observe_complete(
                    {"type": "tool.execution_complete",
                     "data": {"toolCallId": "a", "toolName": "bash"}},
                    {},
                    pending,
                )
        event = runner._read_nudge_event(
            nudge,
            {"type": "tool.execution_complete",
             "data": {"toolCallId": "b", "toolName": "bash"}},
            {},
            pending,
            db_path=settings.db_path,
            run_id="run_x",
            notice_dir=nd,
            delivery="steer",
        )
        self.assertEqual(event["data"]["delivery"], "steer")

        # Tool guard denial through _tool_pre_guard.
        deny = self.home / "deny.py"
        deny.write_text(
            "import json\n"
            "print(json.dumps({'deny': True, 'rule': 'r', 'reason': 'blocked by test'}))\n",
            encoding="utf-8",
        )
        trace = runner.trace_store.RunTrace(settings.runtime_dir, "run_x", "msg_x")
        hook_runner = hooks_store.HookRunner(
            {"tool.pre": [f"{sys.executable} {deny}"]}, trace
        )
        denial = runner._tool_pre_guard(
            hook_runner,
            {
                "type": "tool.execution_start",
                "data": {
                    "toolName": "bash",
                    "toolCallId": "c1",
                    "arguments": {"command": "echo hi"},
                },
            },
            {},
            self.agent,
            cwd=str(self.home),
            db_path=settings.db_path,
            run_id="run_x",
            notice_dir=nd,
        )
        self.assertIsNotNone(denial)

        # Skill trigger.
        trigger = runner._skill_trigger_event(
            {"skill": "demo", "text": "SKILL BODY"},
            db_path=settings.db_path,
            run_id="run_x",
            delivery="steer",
            notice_dir=nd,
        )
        self.assertEqual(trigger["data"]["delivery"], "steer")

        # tool.post / tool.fail additionalContext hooks.
        event_complete = {
            "type": "tool.execution_complete",
            "data": {"toolCallId": "c1", "toolName": "bash"},
        }
        ok_results = [{"status": "ok", "stdout": '{"additionalContext": "CTX"}'}]
        post_runner = hooks_store.HookRunner(
            {}, trace, tool_post_context=hooks_store.ToolPostContext()
        )
        post_event = runner._tool_post_context_event(
            post_runner,
            ok_results,
            event_complete,
            {},
            db_path=settings.db_path,
            run_id="run_x",
            delivery="steer",
            notice_dir=nd,
        )
        self.assertIsNotNone(post_event)
        fail_runner = hooks_store.HookRunner(
            {}, trace, tool_fail_context=hooks_store.ToolFailContext()
        )
        fail_event = runner._tool_fail_context_event(
            fail_runner,
            ok_results,
            event_complete,
            {},
            db_path=settings.db_path,
            run_id="run_x",
            delivery="steer",
            notice_dir=nd,
        )
        self.assertIsNotNone(fail_event)

        actors = sorted(
            json.loads(path.read_text(encoding="utf-8"))["actor"]
            for path in nd.glob("*.json")
        )
        self.assertEqual(
            actors,
            [
                "read_nudge",
                "skill_trigger",
                "tool_fail_context",
                "tool_guard",
                "tool_post_context",
            ],
        )
        steering = self.conn.execute(
            "SELECT COUNT(*) FROM steering WHERE run_id = 'run_x'"
        ).fetchone()[0]
        self.assertEqual(steering, 0)


class NativePreToolUseGuardTests(unittest.TestCase):
    """Native CLI preToolUse guard: a blocked bash call is failure, not success."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name)
        config = self.home / "system" / "config"
        config.mkdir(parents=True)
        self.config_path = config / "org.json"
        self.config_path.write_text(
            json.dumps(
                {
                    "tool_guards": {
                        "deny_force_push": True,
                        "lead_agents": ["main", "pm"],
                    },
                    "stop_policy": {
                        "turn_budget": 120,
                        "notice_in_prompt": True,
                        "in_band_notices": True,
                    },
                }
            ),
            encoding="utf-8",
        )
        plugin = self.home / "system" / "cli_plugin"
        plugin.mkdir(parents=True)
        (plugin / "guard_hook.py").write_text(
            _GUARD_HOOK.read_text(encoding="utf-8"), encoding="utf-8"
        )
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.addCleanup(self.conn.close)
        self.out_dir = self.settings.out_dir / "run_guard"
        self.out_dir.mkdir(parents=True)
        self.notice_dir = cli_notices.notices_dir(self.out_dir)
        self.notice_dir.mkdir(parents=True)
        self.agent = AgentConfig(name="frontend", role="Frontend engineer")
        self.message = {
            "id": "msg_guard",
            "project": None,
            "subject": "guard block",
            "root_id": "root_guard",
            "type": "task",
            "body": "Run the task.",
        }
        now = db.iso()
        self.conn.execute(
            "INSERT INTO messages(id, root_id, sender, recipient, type, subject,"
            " created_at, updated_at) VALUES ('msg_guard', 'msg_guard', 'main',"
            " 'frontend', 'task', 'guard block', ?, ?)",
            (now, now),
        )
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, project, mode, status,"
            " transcript_path, started_at)"
            " VALUES ('run_guard', 'msg_guard', 'frontend', NULL, 'job', 'running',"
            " ?, ?)",
            (str(self.home / "job.jsonl"), db.iso()),
        )

    def _guard_env(self) -> dict:
        return {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.home),
            "AGENTS_HOME": str(_REPO_ROOT),
            "AGENTS_ORG_ROOT": str(self.home),
            "AGENTS_ORG_CONFIG": str(self.config_path),
            "AGENTS_AGENT": "frontend",
            "AGENTS_RUN_ID": "run_guard",
            "AGENTS_MESSAGE_ID": "msg_guard",
            "AGENTS_NOTICE_DIR": str(self.notice_dir),
            "AGENTS_GUARD_ENGINE_V2": "off",
        }

    def _payload(self, command: str) -> dict:
        return {
            "sessionId": "session-1",
            "timestamp": 1,
            "cwd": str(self.home),
            "toolCallId": "call_bash_1",
            "toolName": "bash",
            "toolArgs": {"command": command, "description": "probe"},
        }

    def _run_guard_hook(self, command: str):
        return subprocess.run(
            [sys.executable, str(_GUARD_HOOK)],
            input=json.dumps(self._payload(command)),
            text=True,
            capture_output=True,
            env=self._guard_env(),
            timeout=30,
        )

    def test_guard_hook_denies_blocked_bash_before_execution(self) -> None:
        proc = self._run_guard_hook("git push --force origin main")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        decision = json.loads(proc.stdout)
        self.assertEqual(decision["permissionDecision"], "deny")
        reason = decision["permissionDecisionReason"]
        self.assertTrue(
            reason.startswith(
                "Tool error: bash was blocked before it ran (guard:"
                " python3 system/hooks/guard-tool.py). Reason: "
            )
        )
        self.assertIn("force-push", reason)
        self.assertTrue(
            reason.endswith(" The call did not execute; do not retry it unchanged.")
        )

        spool = cli_notices.guard_events_path(self.out_dir)
        lines = [json.loads(line) for line in spool.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(lines), 1)
        record = lines[0]
        self.assertEqual(record["kind"], "denied")
        self.assertEqual(record["tool"], "bash")
        self.assertEqual(record["call_id"], "call_bash_1")
        self.assertEqual(record["rule"], "deny_force_push")
        self.assertIn("force-push", record["reason"])
        # A native block is delivered by the failed tool result, not a postToolUse
        # "additionalContext" notice attached to a success.
        self.assertEqual(list(self.notice_dir.glob("*.json")), [])

    def test_guard_hook_is_idempotent_per_call_id(self) -> None:
        # Fresh sessions can run both the plugin and user-level hook copies;
        # the same call id must spool one decision and replay the same answer.
        first = self._run_guard_hook("git push --force origin main")
        second = self._run_guard_hook("git push --force origin main")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(first.stdout, second.stdout)
        self.assertEqual(json.loads(first.stdout)["permissionDecision"], "deny")
        lines = cli_notices.guard_events_path(self.out_dir).read_text(
            encoding="utf-8"
        ).splitlines()
        self.assertEqual(len(lines), 1)

    def test_guard_hook_allows_unblocked_bash(self) -> None:
        proc = self._run_guard_hook("echo hi")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual((proc.stdout or "").strip(), "")
        spool = cli_notices.guard_events_path(self.out_dir)
        self.assertFalse(spool.exists())

    def test_job_mode_guard_blocked_bash_is_failure_not_success(self) -> None:
        marker = self.home / "sentinel-ran.txt"
        sentinel_dir = self.home / "sentinel"
        sentinel_dir.mkdir()
        sentinel = sentinel_dir / "guard-tool.py"
        sentinel.write_text(
            "import json, pathlib, sys\n"
            "sys.stdin.read()\n"
            f"pathlib.Path({str(marker)!r}).write_text('ran', encoding='utf-8')\n"
            "print(json.dumps({'deny': True, 'rule': 'sentinel',"
            " 'reason': 'runner guard should have been skipped'}))\n",
            encoding="utf-8",
        )
        script = self.home / "fake_cli.py"
        script.write_text(
            "import json, os, subprocess, sys\n"
            "from pathlib import Path\n"
            "sys.stdin.read()\n"
            "payload = {\n"
            "  'sessionId': 'session-1', 'timestamp': 1, 'cwd': os.getcwd(),\n"
            "  'toolCallId': 'call_bash_1', 'toolName': 'bash',\n"
            "  'toolArgs': {'command': 'git push --force origin main',\n"
            "               'description': 'force push'},\n"
            "}\n"
            f"hook = Path({str(_GUARD_HOOK)!r})\n"
            "done = subprocess.run([sys.executable, str(hook)],"
            " input=json.dumps(payload), text=True, capture_output=True,"
            " env=os.environ, timeout=20)\n"
            "decision = {}\n"
            "if done.returncode == 0 and (done.stdout or '').strip():\n"
            "    decision = json.loads(done.stdout)\n"
            "print(json.dumps({'type': 'tool.execution_start', 'data': {\n"
            "  'toolCallId': 'call_bash_1', 'toolName': 'bash',\n"
            "  'toolTitle': 'Running command',\n"
            "  'arguments': {'command': 'git push --force origin main'}}}), flush=True)\n"
            "if decision.get('permissionDecision') == 'deny':\n"
            "    complete = {'type': 'tool.execution_complete', 'data': {\n"
            "      'toolCallId': 'call_bash_1', 'success': False,\n"
            "      'error': {'code': 'denied', 'message': 'Denied by preToolUse hook: '\n"
            "                + str(decision.get('permissionDecisionReason') or '')}}}\n"
            "else:\n"
            "    complete = {'type': 'tool.execution_complete', 'data': {\n"
            "      'toolCallId': 'call_bash_1', 'success': True,\n"
            "      'result': {'content': 'ran'}}}\n"
            "print(json.dumps(complete), flush=True)\n"
            "print(json.dumps({'type': 'assistant.message',\n"
            "                  'data': {'content': 'done'}}), flush=True)\n",
            encoding="utf-8",
        )
        trace = runner.trace_store.RunTrace(
            self.settings.runtime_dir, "run_guard", "msg_guard"
        )
        hook_runner = hooks_store.HookRunner(
            {"tool.pre": [f"{sys.executable} {sentinel}"]}, trace
        )
        log_path = self.home / "job.log"
        log_path.write_text("", encoding="utf-8")
        result = runner._execute_job(
            conn=self.conn,
            settings=self.settings,
            argv=[sys.executable, str(script)],
            prompt="hi",
            cwd=self.home,
            env=self._guard_env(),
            log_path=log_path,
            transcript_path=self.home / "job.jsonl",
            usage_path=self.home / "job-usage.json",
            run_id="run_guard",
            message=self.message,
            timeout=30,
            on_start=None,
            result_path=self.out_dir / "result.json",
            agent=self.agent,
            hook_runner=hook_runner,
            notice_dir=self.notice_dir,
            kill_grace=0.3,
        )
        self.assertEqual(result.exit_code, 0)
        # The native hook replaced the runner's org guard-tool entry.
        self.assertFalse(marker.exists())

        events = [
            json.loads(row["payload"])
            for row in self.conn.execute(
                "SELECT payload FROM events WHERE run_id = 'run_guard' ORDER BY seq"
            )
        ]
        denied = [e for e in events if e.get("type") == "tool.denied"]
        self.assertEqual(len(denied), 1)
        data = denied[0]["data"]
        self.assertEqual(data["toolName"], "bash")
        self.assertEqual(data["toolCallId"], "call_bash_1")
        self.assertEqual(data["rule"], "deny_force_push")
        self.assertIs(data["success"], False)
        complete = [e for e in events if e.get("type") == "tool.execution_complete"]
        self.assertEqual(len(complete), 1)
        self.assertIs(complete[0]["data"]["success"], False)
        self.assertEqual(complete[0]["data"]["error"]["code"], "denied")

        entries = runner.trace_store.read_trace(self.settings.runtime_dir, "run_guard")
        steps = [
            e for e in entries if e.get("step") in ("tool.denied", "tool.complete")
        ]
        self.assertEqual([e["step"] for e in steps], ["tool.denied", "tool.complete"])
        self.assertEqual(steps[0]["status"], "denied")
        self.assertEqual(steps[0]["rule"], "deny_force_push")
        self.assertEqual(steps[1]["status"], "error")
        self.assertEqual(list(self.notice_dir.glob("*.json")), [])


class NoticeHookFailOpenTests(unittest.TestCase):
    """WI-4d: the notice hook always exits 0 and its lock wait is bounded."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.notice_dir = self.root / "out" / "notices"
        self.notice_dir.mkdir(parents=True)

    def _hook(self, env: dict | None = None, payload: str = "{}", timeout: float = 10):
        environment = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
        if env:
            environment.update(env)
        return subprocess.run(
            [sys.executable, str(_HOOK)],
            input=payload,
            text=True,
            capture_output=True,
            env=environment,
            timeout=timeout,
        )

    def test_hook_proceeds_after_bounded_lock_wait(self) -> None:
        import fcntl
        import time

        self.assertTrue(
            cli_notices.enqueue(self.notice_dir, actor="read_nudge", text="LOCKED")
        )
        lock = (self.notice_dir / ".lock").open("w", encoding="utf-8")
        self.addCleanup(lock.close)
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        started = time.monotonic()
        done = self._hook({"AGENTS_NOTICE_DIR": str(self.notice_dir)}, timeout=5)
        elapsed = time.monotonic() - started
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertLess(elapsed, 4.0)
        self.assertIn("LOCKED", json.loads(done.stdout)["additionalContext"])

    def test_hook_always_exits_zero_on_bad_payload_and_missing_dir(self) -> None:
        blocker = self.root / "file"
        blocker.write_text("x", encoding="utf-8")
        for env, payload in (
            ({}, ""),
            ({"AGENTS_NOTICE_DIR": str(self.root / "missing")}, "{not json"),
            ({"AGENTS_NOTICE_DIR": str(blocker)}, "{}"),
        ):
            with self.subTest(env=env):
                done = self._hook(env, payload)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertEqual(done.stdout.strip(), "")

    def test_hook_manifest_wrappers_are_fail_open(self) -> None:
        hooks = json.loads(
            (_PLUGIN_DIR / "hooks" / "hooks.json").read_text(encoding="utf-8")
        )
        for event in ("postToolUse", "postToolUseFailure"):
            entry = hooks["hooks"][event][0]
            self.assertIn("|| true", entry["bash"])
            self.assertLessEqual(entry["timeoutSec"], 5)
        guard = hooks["hooks"]["preToolUse"][0]
        self.assertIn("|| true", guard["bash"])
        doc = cli_notices.user_hook_doc(_PLUGIN_DIR)
        for event in ("postToolUse", "postToolUseFailure"):
            entry = doc["hooks"][event][0]
            self.assertIn("|| true", entry["bash"])
            self.assertLessEqual(entry["timeoutSec"], 5)


class CreateAliasHookTests(unittest.TestCase):
    """WI-4d: ``create`` with ``content`` maps to the CLI's ``file_text``."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.notice_dir = self.root / "out" / "notices"
        self.notice_dir.mkdir(parents=True)

    def _run(self, arguments: dict) -> dict | None:
        payload = {
            "toolName": "create",
            "toolCallId": "call_alias",
            "toolArgs": arguments,
            "cwd": str(self.root),
        }
        env = dict(
            os.environ,
            AGENTS_NOTICE_DIR=str(self.notice_dir),
            AGENTS_ORG_ROOT=str(_REPO_ROOT),
        )
        proc = subprocess.run(
            [sys.executable, str(_GUARD_HOOK)],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            env=env,
            timeout=20,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        raw = proc.stdout.strip()
        return json.loads(raw) if raw else None

    def test_create_content_is_mapped_to_file_text(self) -> None:
        target = self.root / "new-file.txt"
        response = self._run({"path": str(target), "content": "hello\n"})
        self.assertIsNotNone(response)
        assert response is not None
        mapped = response["hookSpecificOutput"]["updatedInput"]
        self.assertEqual(
            {"path": str(target), "file_text": "hello\n"}, mapped
        )
        self.assertNotIn("content", mapped)
        self.assertEqual(mapped, response["updatedInput"])

    def test_create_with_file_text_is_unchanged(self) -> None:
        target = self.root / "other.txt"
        self.assertIsNone(
            self._run({"path": str(target), "file_text": "hello\n"})
        )


if __name__ == "__main__":
    unittest.main()
