"""Track 3 phase 2: guard engine v2 rule table, isolation, pure eval, router.

Run with:
  python3 -m unittest system.tests.test_guard_engine_v2 -v
"""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SYSTEM = Path(__file__).resolve().parents[1]
ROOT = SYSTEM.parent
GUARD = ROOT / "system" / "hooks" / "guard-tool.py"
sys.path.insert(0, str(SYSTEM))

from agentsctl import guard_router, guard_rules, shadow  # noqa: E402

EXPECTED_RULES = {
    "deny_create_existing_path",
    "deny_create_result_checkpoint",
    "deny_git_in_org_root",
    "deny_force_push",
    "deny_pr_merge_non_lead",
    "deny_pr_self_review",
    "deny_outbound_secrets",
    "deny_copilot_env_write",
    "deny_kill_non_numeric_pid",
    "deny_bash_read",
    "deny_send_operator",
    "deny_guard_approve",
    "deny_shadowed_program",
}
EXPECTED_CONFIG_KEYS = {
    "deny_git_in_org_root": "tool_guards.deny_git_in_org_root",
    "deny_force_push": "tool_guards.deny_force_push",
    "deny_pr_merge_non_lead": "tool_guards.deny_pr_merge_non_lead",
    "deny_pr_self_review": "tool_guards.deny_pr_self_review",
    "deny_outbound_secrets": "tool_guards.deny_outbound_secrets",
    "deny_copilot_env_write": "tool_guards.deny_copilot_env_write",
    "deny_create_existing_path": "tool_guards.deny_create_existing_path",
    "deny_create_result_checkpoint": "tool_guards.deny_create_existing_path",
    "deny_kill_non_numeric_pid": "tool_guards.deny_kill_non_numeric_pid",
    "deny_bash_read": "tool_guards.deny_bash_read",
    "deny_send_operator": "tool_guards.deny_send_operator",
    "deny_guard_approve": "tool_guards.deny_guard_approve",
    "deny_shadowed_program": "tool_guards.deny_shadowed_program",
}


class GuardEngineCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "org"
        self.root.mkdir()
        patcher = mock.patch.dict(
            os.environ,
            {"AGENTS_ORG_ROOT": str(self.root), "AGENTS_ALLOW_BASH_READ": ""},
            clear=False,
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def rules(self, **overrides) -> dict:
        rules = copy.deepcopy(guard_rules.DEFAULTS)
        rules["org_root"] = str(self.root)
        rules.update(overrides)
        return rules

    def shell(self, command: str, *, cwd=None, agent: str = "ops", **extra) -> dict:
        event = {
            "event": "tool.pre",
            "tool": "shell",
            "agent": agent,
            "arguments": {"command": command},
            "cwd": str(cwd or self.root),
        }
        event.update(extra)
        return event

    def assert_denied(self, event: dict, rule: str, rules: dict | None = None) -> dict:
        decision = guard_rules.evaluate(event, rules or self.rules())
        self.assertIsNotNone(decision)
        assert decision is not None
        self.assertIs(decision.get("deny"), True)
        self.assertEqual(decision.get("rule"), rule)
        self.assertTrue(str(decision.get("reason") or "").strip())
        return decision


class RuleTableTests(GuardEngineCase):
    def test_rule_table_names_key_matcher_reason_and_contract_citation(self) -> None:
        self.assertEqual({rule.rule for rule in guard_rules.RULES}, EXPECTED_RULES)
        for rule in guard_rules.RULES:
            with self.subTest(rule=rule.rule):
                self.assertTrue(
                    rule.config_key.startswith(EXPECTED_CONFIG_KEYS[rule.rule]),
                    f"{rule.rule}: {rule.config_key}",
                )
                self.assertTrue(callable(rule.matcher))
                self.assertTrue(str(rule.reason).strip())
                self.assertIn("docs/behaviour-contract.md sec 3", rule.contract)
                self.assertIn(rule.rule, rule.contract)

    def test_mechanisms_cover_routing_approval_hooks_and_settle_parent(self) -> None:
        mechanisms = {item["mechanism"]: item for item in guard_rules.MECHANISMS}
        self.assertEqual(
            set(mechanisms),
            {"read_routing", "one_shot_approval", "hook_lifecycle", "settle_parent"},
        )
        for name, item in mechanisms.items():
            with self.subTest(mechanism=name):
                self.assertIn("docs/behaviour-contract.md sec 3", item["contract"])
                self.assertTrue(str(item["reason"]).strip())
                self.assertTrue(item["owner"])
        self.assertTrue(mechanisms["read_routing"]["handled_by_engine"])
        self.assertTrue(mechanisms["one_shot_approval"]["handled_by_engine"])
        self.assertFalse(mechanisms["hook_lifecycle"]["handled_by_engine"])
        self.assertFalse(mechanisms["settle_parent"]["handled_by_engine"])
        self.assertIn("hooks", mechanisms["hook_lifecycle"]["config_key"])
        self.assertIn("settle-parent", mechanisms["settle_parent"]["owner"])
        ids = {rule.rule for rule in guard_rules.RULES}
        self.assertNotIn(mechanisms["read_routing"]["rule"], ids)
        self.assertNotIn(mechanisms["one_shot_approval"]["rule"], ids)


class RuleIsolationTests(GuardEngineCase):
    def test_rule_deny_git_in_org_root(self) -> None:
        event = self.shell("git commit -m wip")
        self.assert_denied(event, "deny_git_in_org_root")
        self.assertIsNone(
            guard_rules.evaluate(event, self.rules(deny_git_in_org_root=[]))
        )

    def test_rule_deny_force_push(self) -> None:
        event = self.shell("git push --force origin main")
        self.assert_denied(event, "deny_force_push")
        self.assertIsNone(
            guard_rules.evaluate(event, self.rules(deny_force_push=False))
        )

    def test_rule_deny_pr_merge_non_lead(self) -> None:
        event = self.shell("gh pr merge 12 --squash", agent="ops")
        self.assert_denied(event, "deny_pr_merge_non_lead")
        self.assertIsNone(
            guard_rules.evaluate(
                self.shell("gh pr merge 12", agent="main"), self.rules()
            )
        )
        self.assertIsNone(
            guard_rules.evaluate(event, self.rules(deny_pr_merge_non_lead=False))
        )

    def test_rule_deny_pr_self_review(self) -> None:
        event = self.shell("gh pr review 12 --approve")
        self.assert_denied(event, "deny_pr_self_review")
        self.assertIsNone(
            guard_rules.evaluate(event, self.rules(deny_pr_self_review=False))
        )

    def test_rule_deny_outbound_secrets(self) -> None:
        secret = "ghp_" + "a" * 24
        event = self.shell(f"gh pr create --title x --body {secret}")
        decision = self.assert_denied(event, "deny_outbound_secrets")
        self.assertNotIn(secret, decision["reason"])
        self.assertIsNone(
            guard_rules.evaluate(event, self.rules(deny_outbound_secrets=False))
        )

    def test_rule_deny_copilot_env_write(self) -> None:
        event = self.shell("echo value > copilot.env")
        self.assert_denied(event, "deny_copilot_env_write")
        self.assertIsNone(
            guard_rules.evaluate(event, self.rules(deny_copilot_env_write=False))
        )

    def test_rule_deny_create_existing_path(self) -> None:
        existing = self.root / "existing.txt"
        existing.write_text("data", encoding="utf-8")
        event = {
            "event": "tool.pre",
            "tool": "create",
            "agent": "ops",
            "arguments": {"file_path": str(existing)},
            "cwd": str(self.root),
        }
        self.assert_denied(event, "deny_create_existing_path")
        self.assertIsNone(
            guard_rules.evaluate(event, self.rules(deny_create_existing_path=False))
        )

    def test_rule_deny_create_result_checkpoint(self) -> None:
        result = self.root / "result.json"
        result.write_text("{}", encoding="utf-8")
        event = {
            "event": "tool.pre",
            "tool": "create",
            "agent": "ops",
            "arguments": {"file_path": str(result)},
            "result_path": str(result),
            "cwd": str(self.root),
        }
        self.assert_denied(event, "deny_create_result_checkpoint")
        self.assertIsNone(
            guard_rules.evaluate(event, self.rules(deny_create_existing_path=False))
        )

    def test_rule_deny_kill_non_numeric_pid(self) -> None:
        event = self.shell("kill $PID")
        self.assert_denied(event, "deny_kill_non_numeric_pid")
        self.assertIsNone(
            guard_rules.evaluate(event, self.rules(deny_kill_non_numeric_pid=False))
        )
        self.assertIsNone(guard_rules.evaluate(self.shell("kill 1234"), self.rules()))

    def test_rule_deny_bash_read(self) -> None:
        event = self.shell("cat big-file")
        rules = self.rules(read_cap_bytes=0, deny_bash_read=True)
        self.assert_denied(event, "deny_bash_read", rules)
        self.assertIsNone(
            guard_rules.evaluate(
                event,
                self.rules(read_cap_bytes=0, deny_bash_read=False),
            )
        )

    def test_rule_deny_send_operator(self) -> None:
        event = self.shell("./agentsctl send msg_test --operator")
        self.assert_denied(event, "deny_send_operator")
        self.assertIsNone(
            guard_rules.evaluate(event, self.rules(deny_send_operator=False))
        )

    def test_rule_deny_guard_approve(self) -> None:
        event = self.shell("./agentsctl guard approve msg_test --operator")
        self.assert_denied(event, "deny_guard_approve")
        self.assertIsNone(
            guard_rules.evaluate(event, self.rules(deny_guard_approve=False))
        )

    def test_rule_deny_shadowed_program(self) -> None:
        fake_bin = self.root / "bin"
        fake_bin.mkdir()
        fake = fake_bin / "fakecmd"
        fake.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake.chmod(0o755)
        path_value = str(fake_bin) + os.pathsep + os.environ.get("PATH", "")
        event = self.shell("fakecmd")
        with mock.patch.dict(
            os.environ,
            {"PATH": path_value},
            clear=False,
        ):
            self.assert_denied(
                event,
                "deny_shadowed_program",
                self.rules(deny_shadowed_program="enforce"),
            )
            warning = guard_rules.evaluate(
                event, self.rules(deny_shadowed_program="warning")
            )
            self.assertIsNotNone(warning)
            assert warning is not None
            self.assertIs(warning.get("deny"), False)
            self.assertEqual(warning.get("rule"), "deny_shadowed_program")
            self.assertIsNone(
                guard_rules.evaluate(
                    event, self.rules(deny_shadowed_program=False)
                )
            )


class EngineBehaviourTests(GuardEngineCase):
    def test_read_routing_is_a_no_deny_decision(self) -> None:
        decision = guard_rules.evaluate(
            self.shell("sed -n '1,20p' some-file"), self.rules()
        )
        self.assertIsNotNone(decision)
        assert decision is not None
        self.assertIs(decision.get("deny"), False)
        self.assertEqual(decision.get("rule"), "guard_routed")
        self.assertIs(decision.get("routed"), True)
        self.assertEqual(decision.get("route"), "capped")
        self.assertEqual(decision.get("cap"), 4000)

    def test_one_shot_approval_match_is_pure(self) -> None:
        event = self.shell("git push --force origin main", message_id="msg_approval")
        denial = self.assert_denied(event, "deny_force_push")
        digest = guard_rules.approval_digest(event)
        tokens = [
            {
                "rule": "deny_force_push",
                "args_digest": digest,
                "digest": digest,
                "expires_ts": 4_102_444_800,
                "message_id": "msg_approval",
            }
        ]
        before = copy.deepcopy(tokens)
        approved = guard_rules.approval_decision(event, denial, tokens, now=100.0)
        self.assertIsNotNone(approved)
        assert approved is not None
        self.assertIs(approved.get("deny"), False)
        self.assertEqual(approved.get("rule"), "guard_approved")
        self.assertIs(approved.get("guard_approved"), True)
        self.assertEqual(approved.get("approval_rule"), "deny_force_push")
        self.assertEqual(tokens, before, "pure matcher must not consume the token")
        wrong = copy.deepcopy(tokens)
        wrong[0]["rule"] = "deny_pr_merge_non_lead"
        self.assertIsNone(
            guard_rules.approval_decision(event, denial, wrong, now=100.0)
        )
        bad_digest = copy.deepcopy(tokens)
        bad_digest[0]["args_digest"] = "sha256:" + "0" * 64
        bad_digest[0]["digest"] = "sha256:" + "0" * 64
        self.assertIsNone(
            guard_rules.approval_decision(event, denial, bad_digest, now=100.0)
        )
        self.assertIsNone(
            guard_rules.approval_decision(
                event, denial, tokens, now=4_102_444_801
            )
        )

    def test_evaluate_is_side_effect_free_and_accepts_config(self) -> None:
        event = self.shell("git push --force origin main")
        snapshot = event.copy()
        config = {
            "tool_guards": {},
            "limits": {},
        }
        with mock.patch.object(
            guard_rules,
            "_load_rules",
            side_effect=AssertionError("config must not read org.json"),
        ):
            denied = guard_rules.evaluate(event, config=config)
            self.assertIsNotNone(denied)
            assert denied is not None
            self.assertEqual(denied.get("rule"), "deny_force_push")
            disabled = guard_rules.evaluate(
                event,
                config={"tool_guards": {"deny_force_push": False}},
            )
            self.assertIsNone(disabled)
        self.assertEqual(event, snapshot)
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertFalse((self.root / "runtime").exists())

        result = self.root / "result.json"
        result.write_text("{}", encoding="utf-8")
        create = {
            "event": "tool.pre",
            "tool": "create",
            "agent": "ops",
            "arguments": {"file_path": str(result)},
            "result_path": str(result),
            "cwd": str(self.root),
        }
        guard_rules.evaluate(create, self.rules())
        self.assertTrue(result.is_file(), "evaluate must not modify files")
        self.assertFalse((self.root / "runtime").exists())


class RouterFlagTests(GuardEngineCase):
    def test_router_flag_defaults_off_and_skips_engine(self) -> None:
        self.assertEqual(guard_router.flag_mode({}), "off")
        self.assertEqual(guard_router.flag_mode({"AGENTS_GUARD_ENGINE_V2": "off"}), "off")
        self.assertEqual(
            guard_router.flag_mode({"AGENTS_GUARD_ENGINE_V2": "nonsense"}), "off"
        )
        legacy_decision = {"deny": True, "rule": "legacy", "reason": "legacy"}
        with mock.patch.object(
            guard_rules,
            "evaluate",
            side_effect=AssertionError("off must not call engine v2"),
        ):
            decision = guard_router.decide(
                self.shell("git push --force origin main"),
                lambda _event: legacy_decision,
                rules=self.rules(),
                env={},
                home=self.root,
            )
        self.assertIs(decision, legacy_decision)
        self.assertFalse(
            shadow.shadow_log_path(
                self.root, shadow.STAGE_GUARD_ENGINE_V2
            ).exists()
        )

    def test_router_shadow_returns_legacy_and_logs_keys_only(self) -> None:
        event = self.shell("git push --force origin main")
        rules = self.rules()
        legacy_decision = guard_rules.evaluate(event, rules)
        env = {"AGENTS_GUARD_ENGINE_V2": "shadow"}
        decision = guard_router.decide(
            event,
            lambda _event: legacy_decision,
            rules=rules,
            env=env,
            home=self.root,
        )
        self.assertIs(decision, legacy_decision)
        mismatch_decision = {"deny": False, "rule": None, "reason": "allow"}
        guard_router.decide(
            event,
            lambda _event: mismatch_decision,
            rules=rules,
            env=env,
            home=self.root,
        )
        path = shadow.shadow_log_path(self.root, shadow.STAGE_GUARD_ENGINE_V2)
        self.assertTrue(path.is_file())
        raw = path.read_text(encoding="utf-8")
        self.assertNotIn("git push --force origin main", raw)
        self.assertNotIn("force-push is forbidden", raw)
        records = [
            json.loads(line) for line in raw.splitlines() if line.strip()
        ]
        self.assertEqual(len(records), 2)
        self.assertEqual(records[0]["stage"], shadow.STAGE_GUARD_ENGINE_V2)
        self.assertEqual(records[0]["tool"], "shell")
        self.assertTrue(records[0]["matched"])
        self.assertEqual(records[0]["legacy_rule"], "deny_force_push")
        self.assertEqual(records[0]["engine_rule"], "deny_force_push")
        self.assertFalse(records[1]["matched"])
        self.assertIs(records[1]["legacy_deny"], False)
        self.assertIs(records[1]["engine_deny"], True)
        for record in records:
            self.assertNotIn("arguments", record)
            self.assertNotIn("reason", record)

    def test_router_on_returns_engine_decision(self) -> None:
        event = self.shell("git push --force origin main")
        env = {"AGENTS_GUARD_ENGINE_V2": "on"}

        def legacy(_event):
            raise AssertionError("on mode must route to engine v2")

        decision = guard_router.decide(
            event, legacy, rules=self.rules(), env=env, home=self.root
        )
        self.assertIsNotNone(decision)
        assert decision is not None
        self.assertIs(decision.get("deny"), True)
        self.assertEqual(decision.get("rule"), "deny_force_push")
        self.assertFalse(
            shadow.shadow_log_path(
                self.root, shadow.STAGE_GUARD_ENGINE_V2
            ).exists()
        )

    def test_router_on_fallback_records_bounded_signal(self) -> None:
        event = self.shell("git push --force origin main")
        env = {"AGENTS_GUARD_ENGINE_V2": "on"}
        rules = self.rules()
        legacy_decision = {"deny": False, "rule": None, "reason": "legacy allow"}
        normal = guard_router.decide(
            event,
            lambda _event: legacy_decision,
            rules=rules,
            env=env,
            home=self.root,
        )
        self.assertIs(normal.get("deny"), True)
        log = shadow.shadow_log_path(self.root, shadow.STAGE_ROUTER_FALLBACK)
        self.assertFalse(log.exists(), "normal on path emits no fallback record")
        with mock.patch.object(
            guard_rules, "evaluate", side_effect=RuntimeError("boom")
        ):
            decision = guard_router.decide(
                event,
                lambda _event: legacy_decision,
                rules=rules,
                env=env,
                home=self.root,
            )
        self.assertIs(decision, legacy_decision)
        records = shadow.read_records(self.root, shadow.STAGE_ROUTER_FALLBACK)
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertEqual(record["event"], "on_fallback")
        self.assertEqual(record["router"], "guard")
        self.assertEqual(record["shadow_stage"], shadow.STAGE_GUARD_ENGINE_V2)
        self.assertEqual(record["error"], "RuntimeError")
        self.assertEqual(record["agent"], "ops")
        self.assertNotIn("git push --force origin main", json.dumps(record))
        self.assertIn(shadow.STAGE_ROUTER_FALLBACK, shadow.KNOWN_STAGES)

    def test_guard_tool_on_fallback_records_signal(self) -> None:
        import importlib.util

        spec = importlib.util.spec_from_file_location("guard_tool_fallback", GUARD)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        event = self.shell("git push --force origin main")
        env = {"AGENTS_GUARD_ENGINE_V2": "on", "AGENTS_ORG_ROOT": str(self.root)}
        with mock.patch.dict(os.environ, env, clear=False):
            expected = module.evaluate(event)
            decision = module._routed_evaluate(event)
            self.assertEqual(decision, expected)
            log = shadow.shadow_log_path(self.root, shadow.STAGE_ROUTER_FALLBACK)
            self.assertFalse(log.exists(), "normal on path emits no fallback record")
            with mock.patch.object(
                guard_rules, "evaluate", side_effect=RuntimeError("boom")
            ):
                decision = module._routed_evaluate(event)
            self.assertEqual(decision, expected)
            records = shadow.read_records(self.root, shadow.STAGE_ROUTER_FALLBACK)
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0]["router"], "guard")
            self.assertEqual(records[0]["error"], "RuntimeError")
            with mock.patch.object(
                guard_router, "decide", side_effect=ValueError("router boom")
            ):
                decision = module._routed_evaluate(event)
            self.assertEqual(decision, expected)
            records = shadow.read_records(self.root, shadow.STAGE_ROUTER_FALLBACK)
            self.assertEqual(len(records), 2)
            self.assertEqual(records[1]["error"], "ValueError")

    def test_guard_tool_default_off_shadow_and_on_end_to_end(self) -> None:
        event = self.shell("git push --force origin main")
        base_env = dict(os.environ)
        base_env["AGENTS_ORG_ROOT"] = str(self.root)
        base_env["AGENTS_ORG_CONFIG"] = str(
            ROOT / "system" / "config" / "org.json"
        )

        def run(flag: str | None) -> dict:
            env = dict(base_env)
            env.pop("AGENTS_GUARD_ENGINE_V2", None)
            if flag is not None:
                env["AGENTS_GUARD_ENGINE_V2"] = flag
            proc = subprocess.run(
                [sys.executable, str(GUARD)],
                input=json.dumps(event),
                text=True,
                capture_output=True,
                env=env,
                cwd=str(self.root),
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stderr, "")
            return json.loads(proc.stdout)

        default_decision = run(None)
        off_decision = run("off")
        on_decision = run("on")
        shadow_decision = run("shadow")
        for decision in (
            default_decision,
            off_decision,
            on_decision,
            shadow_decision,
        ):
            self.assertIs(decision["deny"], True)
            self.assertEqual(decision["rule"], "deny_force_push")
        self.assertEqual(default_decision, off_decision)
        self.assertEqual(default_decision, shadow_decision)
        self.assertEqual(on_decision["rule"], "deny_force_push")
        path = shadow.shadow_log_path(self.root, shadow.STAGE_GUARD_ENGINE_V2)
        self.assertTrue(path.is_file(), "shadow mode records one comparison")
        record = json.loads(path.read_text(encoding="utf-8").splitlines()[0])
        self.assertTrue(record["matched"])
        self.assertNotIn("arguments", record)


if __name__ == "__main__":
    unittest.main()
