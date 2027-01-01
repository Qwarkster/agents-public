"""Guard engine v2 parity with the host guard for read routing and denials.

Regression for the Track 4 soak blocker: from 2026-12-24T03:54:44Z the live
shadow log recorded ``matched=false`` rows after the supervisor restart loaded
``AGENTS_EXPANSION_PROFILE=track3-expansion-2026-12``. ``guard-tool.py``
applied ``expansion_profile.effective_tool_guards`` in ``_load_rules`` while
``guard_rules.py`` did not, so the v2 engine decided on the baseline 4 KB read
cap instead of the profile's 16 KB cap. Both guards must build byte-identical
decision objects for the same effective rules and environment.

Run with:
  python3 -m unittest system.tests.test_guard_rules -v
"""

from __future__ import annotations

import importlib.util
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
GUARD = SYSTEM / "hooks" / "guard-tool.py"
CONFIG = SYSTEM / "config" / "org.json"
PROFILE = "track3-expansion-2026-12"
sys.path.insert(0, str(SYSTEM))

from agentsctl import guard_router, guard_rules, shadow  # noqa: E402


def _load_guard_tool():
    spec = importlib.util.spec_from_file_location("guard_tool_parity", GUARD)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {GUARD}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class GuardRulesParityTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "org"
        self.root.mkdir()
        patcher = mock.patch.dict(os.environ, {}, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        for flag in (
            "AGENTS_EXPANSION_PROFILE",
            "AGENTS_GUARD_ENGINE_V2",
            "AGENTS_ALLOW_BASH_READ",
        ):
            os.environ.pop(flag, None)
        os.environ["AGENTS_ORG_ROOT"] = str(self.root)
        os.environ["AGENTS_ORG_CONFIG"] = str(CONFIG)
        self.config = json.loads(CONFIG.read_text(encoding="utf-8"))
        self.guard_tool = _load_guard_tool()

    def read_event(self, command: str) -> dict:
        return {
            "event": "tool.pre",
            "tool": "bash",
            "agent": "ops",
            "arguments": {"command": command},
            "cwd": str(self.root),
        }

    def assert_byte_identical(self, event: dict) -> dict:
        legacy = self.guard_tool.evaluate(event)
        engine = guard_rules.evaluate(event)
        self.assertEqual(
            json.dumps(legacy, sort_keys=True),
            json.dumps(engine, sort_keys=True),
        )
        assert legacy is not None
        return legacy

    def test_rules_from_config_applies_expansion_profile_caps(self) -> None:
        baseline = guard_rules.rules_from_config(self.config, env={})
        self.assertEqual(baseline["read_cap_bytes"], 4_000)
        self.assertTrue(
            all(value == 4_000 for value in baseline["verb_caps"].values())
        )
        raised = guard_rules.rules_from_config(
            self.config, env={"AGENTS_EXPANSION_PROFILE": PROFILE}
        )
        self.assertEqual(raised["read_cap_bytes"], 16_000)
        self.assertTrue(
            all(value == 16_000 for value in raised["verb_caps"].values())
        )
        disabled = guard_rules.rules_from_config(
            {"tool_guards": {}, "limits": {"context_max_bytes_by_verb": {"cat": 0}}},
            env={"AGENTS_EXPANSION_PROFILE": PROFILE},
        )
        self.assertEqual(disabled["verb_caps"], {"cat": 0})

    def test_routed_bash_read_decisions_match_under_expansion_profile(self) -> None:
        os.environ["AGENTS_EXPANSION_PROFILE"] = PROFILE
        decision = self.assert_byte_identical(self.read_event("cat big-file"))
        self.assertIs(decision.get("deny"), False)
        self.assertEqual(decision.get("rule"), "guard_routed")
        self.assertEqual(decision.get("route"), "capped")
        self.assertEqual(decision.get("verb"), "cat")
        self.assertEqual(decision.get("cap"), 16_000)
        self.assertIn("16000 bytes", decision.get("reason", ""))

    def test_deny_bash_read_decisions_match_under_expansion_profile(self) -> None:
        os.environ["AGENTS_EXPANSION_PROFILE"] = PROFILE
        decision = self.assert_byte_identical(
            self.read_event("cat 'unterminated")
        )
        self.assertIs(decision.get("deny"), True)
        self.assertEqual(decision.get("rule"), "deny_bash_read")
        self.assertIn("16000 bytes", decision.get("reason", ""))

    def test_decisions_still_match_without_expansion_profile(self) -> None:
        routed = self.assert_byte_identical(self.read_event("sed -n '1,20p' f"))
        self.assertEqual(routed.get("cap"), 4_000)
        denied = self.assert_byte_identical(self.read_event("cat 'unterminated"))
        self.assertEqual(denied.get("rule"), "deny_bash_read")

    def test_0354z_regression_under_expansion_profile_shadows_matched(self) -> None:
        os.environ["AGENTS_EXPANSION_PROFILE"] = PROFILE
        os.environ["AGENTS_GUARD_ENGINE_V2"] = "shadow"
        cases = [
            (self.read_event("cat big-file"), "guard_routed", False),
            (self.read_event("cat 'unterminated"), "deny_bash_read", True),
        ]
        config = self.config
        baseline_rules = guard_rules.rules_from_config(config, env={})
        for event, rule, deny in cases:
            legacy = self.guard_tool.evaluate(event)
            self.assertEqual((legacy or {}).get("rule"), rule)
            self.assertIs((legacy or {}).get("deny"), deny)
            # The pre-fix engine used baseline caps and differed from legacy.
            baseline_engine = guard_rules.evaluate(event, baseline_rules)
            self.assertNotEqual(legacy, baseline_engine)
            decision = guard_router.decide(
                event, self.guard_tool.evaluate, home=self.root
            )
            self.assertTrue(decision)
            self.assertEqual(decision, legacy)
        path = shadow.shadow_log_path(self.root, shadow.STAGE_GUARD_ENGINE_V2)
        records = [
            json.loads(line)
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertEqual(len(records), 2)
        for record in records:
            self.assertIs(record["matched"], True)
            self.assertNotIn("arguments", record)
            self.assertNotIn("reason", record)
        self.assertEqual(
            [record["legacy_rule"] for record in records],
            ["guard_routed", "deny_bash_read"],
        )
        self.assertEqual(
            [record["engine_rule"] for record in records],
            ["guard_routed", "deny_bash_read"],
        )

    def test_hook_shadow_mode_logs_matched_under_expansion_profile(self) -> None:
        base_env = dict(os.environ)
        base_env.update(
            {
                "AGENTS_ORG_ROOT": str(self.root),
                "AGENTS_ORG_CONFIG": str(CONFIG),
                "AGENTS_GUARD_ENGINE_V2": "shadow",
                "AGENTS_EXPANSION_PROFILE": PROFILE,
                "AGENTS_ALLOW_BASH_READ": "",
            }
        )
        expected = {
            "cat big-file": ("guard_routed", False, 16_000),
            "cat 'unterminated": ("deny_bash_read", True, 16_000),
        }
        for command, (rule, deny, cap) in expected.items():
            proc = subprocess.run(
                [sys.executable, str(GUARD)],
                input=json.dumps(self.read_event(command)),
                text=True,
                capture_output=True,
                env=base_env,
                cwd=str(self.root),
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stderr, "")
            decision = json.loads(proc.stdout)
            self.assertEqual(decision.get("rule"), rule)
            self.assertIs(decision.get("deny"), deny)
            if rule == "guard_routed":
                self.assertEqual(decision.get("cap"), cap)
        path = shadow.shadow_log_path(self.root, shadow.STAGE_GUARD_ENGINE_V2)
        records = [
            json.loads(line)
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertEqual(len(records), 2)
        for record in records:
            self.assertEqual(record["stage"], shadow.STAGE_GUARD_ENGINE_V2)
            self.assertIs(record["matched"], True)
            self.assertIs(record["legacy_deny"], record["engine_deny"])

    def test_round2_guard_fixes_match_between_legacy_and_engine(self) -> None:
        cases = (
            "git push origin +HEAD:refs/heads/agent/x/y",
            "git push origin HEAD",
            "git push --force-with-lease origin agent/ops/x",
            "gh api -X PATCH repos/Qwarkster/agents/pulls/1825 --input /nonexistent/body.json",
            "gh api --method PUT repos/Qwarkster/agents/branches/main/protection --input /nonexistent/p.json",
            "gh api --method PUT repos/Qwarkster/agents/pulls/1080/merge --input /nonexistent/m.json",
            "gh api graphql --input /nonexistent/m.graphql",
            "gh pr create --title x --body-file /nonexistent/body.md",
            "cat > /nonexistent/body.md <<'EOF'\ntoken ghp_AAAAAAAAAAAAAAAAAAAAAAAAAAAA\nEOF\ngh pr create --title x --body-file /nonexistent/body.md",
            "server & pid=$!; curl -s localhost; kill $pid",
            "kill $UNKNOWN",
            "kill $(cat /tmp/srv.pid)",
        )
        for command in cases:
            with self.subTest(command=command):
                event = self.read_event(command)
                legacy = self.guard_tool.evaluate(event)
                engine = guard_rules.evaluate(event)
                self.assertEqual(
                    json.dumps(legacy, sort_keys=True),
                    json.dumps(engine, sort_keys=True),
                )


if __name__ == "__main__":
    unittest.main()
