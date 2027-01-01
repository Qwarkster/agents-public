"""Track 3 phase 6: named shadow expansion profile and one-week comparison.

Run with:
  python3 -m unittest system.tests.test_expansion_profile -v
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

SYSTEM = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SYSTEM))

from agentsctl import context_budget, expansion_profile as ep, prompts, scheduler  # noqa: E402
from agentsctl.config import Org, Settings  # noqa: E402

GUARD = SYSTEM / "hooks" / "guard-tool.py"
FIXED_NOW = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)


class ExpansionProfileConfigTests(unittest.TestCase):
    def test_shipped_config_caps_are_unchanged_and_no_profile_key(self) -> None:
        raw = json.loads(
            (SYSTEM / "config" / "org.json").read_text(encoding="utf-8")
        )
        self.assertEqual(raw["limits"]["context_max_bytes_per_tool"], 20_000)
        self.assertEqual(raw["tool_guards"]["read_cap_bytes"], 4_000)
        self.assertEqual(raw["prompt"]["journal_limit"], 3)
        self.assertEqual(raw["prompt"]["memory_values"], 2)
        self.assertTrue(
            all(
                value == 4_000
                for value in raw["limits"]["context_max_bytes_by_verb"].values()
            )
        )
        self.assertNotIn("expansion_profile", raw)
        self.assertNotIn("AGENTS_EXPANSION_PROFILE", json.dumps(raw))

    def test_flag_defaults_to_baseline_and_names_profile(self) -> None:
        self.assertEqual(ep.flag_mode({}), ep.BASELINE)
        self.assertFalse(ep.active({}))
        for value in ("", "off", "false", "0", "no", "baseline", "unknown"):
            self.assertEqual(ep.flag_mode({ep.ENV_FLAG: value}), ep.BASELINE)
        for value in (ep.PROFILE_NAME, "shadow", "on", "1", "true"):
            self.assertEqual(ep.flag_mode({ep.ENV_FLAG: value}), ep.PROFILE_NAME)
            self.assertTrue(ep.active({ep.ENV_FLAG: value}))

    def test_effective_caps_raise_baseline_and_keep_disabled_zero(self) -> None:
        env = {ep.ENV_FLAG: ep.PROFILE_NAME}
        self.assertEqual(ep.effective_per_tool(20_000, {}), 20_000)
        self.assertEqual(ep.effective_per_tool(20_000, env), 100_000)
        self.assertEqual(ep.effective_per_tool(0, env), 0)
        self.assertEqual(ep.effective_per_tool(250_000, env), 250_000)
        self.assertEqual(ep.effective_verb_cap(4_000, env), 16_000)
        self.assertEqual(ep.effective_verb_cap(0, env), 0)
        self.assertEqual(
            ep.effective_verb_limits({"grep": 4_000, "cat": 0, "rg": 20_000}, env),
            {"grep": 16_000, "cat": 0, "rg": 20_000},
        )
        self.assertEqual(ep.effective_journal_limit(3, env), 6)
        self.assertEqual(ep.effective_memory_values(2, env), 4)
        self.assertEqual(ep.effective_journal_limit(0, env), 0)
        self.assertEqual(ep.effective_memory_values(0, env), 0)
        self.assertEqual(ep.effective_memory_values(10, env), 10)

    def test_effective_limits_and_tool_guards_copy_without_mutating(self) -> None:
        limits = {
            "context_max_bytes_per_tool": 20_000,
            "context_max_bytes_by_verb": {"sed": 4_000, "cat": 0},
        }
        before = json.dumps(limits, sort_keys=True)
        raised = ep.effective_limits(limits, {})
        self.assertEqual(raised, limits)
        env = {ep.ENV_FLAG: ep.PROFILE_NAME}
        raised = ep.effective_limits(limits, env)
        self.assertEqual(json.dumps(limits, sort_keys=True), before)
        self.assertEqual(raised["context_max_bytes_per_tool"], 100_000)
        self.assertEqual(
            raised["context_max_bytes_by_verb"], {"sed": 16_000, "cat": 0}
        )
        rules = {"read_cap_bytes": 4_000, "verb_caps": {"grep": 4_000}}
        guarded = ep.effective_tool_guards(rules, env)
        self.assertEqual(rules["read_cap_bytes"], 4_000)
        self.assertEqual(guarded["read_cap_bytes"], 16_000)
        self.assertEqual(guarded["verb_caps"], {"grep": 16_000})


class ExpansionProfileIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})

    def test_context_budget_uses_expansion_caps_only_when_active(self) -> None:
        limits = {
            "context_max_bytes_per_tool": 20_000,
            "context_max_bytes_by_verb": {"grep": 4_000},
        }
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(ep.ENV_FLAG, None)
            base = context_budget.budget_for(self.settings, SimpleNamespace(), limits)
        with mock.patch.dict(
            os.environ, {ep.ENV_FLAG: ep.PROFILE_NAME}, clear=False
        ):
            raised = context_budget.budget_for(self.settings, SimpleNamespace(), limits)
        self.assertEqual(base.per_tool_limit, 20_000)
        self.assertEqual(base.verb_limits["grep"], 4_000)
        self.assertEqual(base.verb_limits["cat"], 4_000)
        self.assertEqual(raised.per_tool_limit, 100_000)
        self.assertEqual(raised.verb_limits["grep"], 16_000)
        self.assertEqual(raised.verb_limits["cat"], 16_000)

    def test_prompt_journal_and_memory_values_raise_when_active(self) -> None:
        org = SimpleNamespace(prompt={"journal_limit": 3, "memory_values": 2})
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(ep.ENV_FLAG, None)
            self.assertEqual(prompts._context_journal_limit(org), 3)
            self.assertEqual(prompts._memory_value_limit(org), 2)
        with mock.patch.dict(
            os.environ, {ep.ENV_FLAG: ep.PROFILE_NAME}, clear=False
        ):
            self.assertEqual(prompts._context_journal_limit(org), 6)
            self.assertEqual(prompts._memory_value_limit(org), 4)

    def test_guard_tool_read_cap_raises_when_active(self) -> None:
        config = self.home / "org.json"
        config.write_text(
            json.dumps({"tool_guards": {"deny_bash_read": True}}),
            encoding="utf-8",
        )
        event = {
            "event": "tool.pre",
            "tool": "shell",
            "agent": "ops",
            "arguments": {"command": "cat /etc/hosts"},
            "cwd": str(self.home),
        }
        base_env = dict(
            os.environ,
            AGENTS_ORG_ROOT=str(self.home),
            AGENTS_ORG_CONFIG=str(config),
        )
        base_env.pop(ep.ENV_FLAG, None)
        proc = subprocess.run(
            [sys.executable, str(GUARD)],
            input=json.dumps(event),
            text=True,
            capture_output=True,
            env=base_env,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        base = json.loads(proc.stdout)
        self.assertIn("per-verb cap (4000 bytes", base["reason"])
        raised_env = dict(base_env, **{ep.ENV_FLAG: ep.PROFILE_NAME})
        proc = subprocess.run(
            [sys.executable, str(GUARD)],
            input=json.dumps(event),
            text=True,
            capture_output=True,
            env=raised_env,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        raised = json.loads(proc.stdout)
        self.assertIn("per-verb cap (16000 bytes", raised["reason"])

    def test_one_week_comparison_splits_baseline_and_expansion(self) -> None:
        since = FIXED_NOW - timedelta(days=7)
        env = {ep.ENV_FLAG: ep.PROFILE_NAME}
        rows = [
            ("base-1", "baseline", "completed", 2.0, 0),
            ("base-2", "baseline", "completed", 2.0, 1),
            ("base-3", "baseline", "completed", 1.0, 2),
            ("base-4", "baseline", "failed", 1.0, 3),
            ("exp-1", ep.PROFILE_NAME, "completed", 1.0, 0),
            ("exp-2", ep.PROFILE_NAME, "completed", 1.0, 1),
            ("exp-3", ep.PROFILE_NAME, "failed", 1.0, 2),
        ]
        for index, (run_id, profile, status, usd, offset) in enumerate(rows):
            shadow_env = {} if profile == "baseline" else env
            ep.record_run(
                self.home,
                run_id=run_id,
                agent="ops",
                status=status,
                usd=usd,
                tokens={"inputTokens": 100, "outputTokens": 10},
                env=shadow_env,
                now=FIXED_NOW - timedelta(days=6, hours=offset),
            )
        out = self.home / "runtime" / "out"
        base_dir = out / "run-base"
        base_dir.mkdir(parents=True)
        (base_dir / ep.MERGE_INTENT_FILENAME).write_text(
            "\n".join(
                json.dumps(
                    {
                        "ts": (FIXED_NOW - timedelta(days=3)).strftime(
                            "%Y-%m-%dT%H:%M:%SZ"
                        ),
                        "repo": "Qwarkster/agents",
                        "pr": pr,
                        "head": f"sha{pr}",
                        "expansion_profile": "baseline",
                    }
                )
                for pr in (1, 2)
            )
            + "\n",
            encoding="utf-8",
        )
        exp_dir = out / "run-exp"
        exp_dir.mkdir(parents=True)
        (exp_dir / ep.MERGE_INTENT_FILENAME).write_text(
            json.dumps(
                {
                    "ts": (FIXED_NOW - timedelta(days=2)).strftime(
                        "%Y-%m-%dT%H:%M:%SZ"
                    ),
                    "repo": "Qwarkster/agents",
                    "pr": 3,
                    "head": "sha3",
                    "expansion_profile": ep.PROFILE_NAME,
                }
            )
            + "\n",
            encoding="utf-8",
        )
        report = ep.compare(
            self.home,
            now=FIXED_NOW,
            days=7,
        )
        self.assertEqual(report["since"], since.strftime("%Y-%m-%dT%H:%M:%SZ"))
        self.assertEqual(report["baseline"]["runs"], 4)
        self.assertEqual(report["baseline"]["completed"], 3)
        self.assertEqual(report["baseline"]["failed"], 1)
        self.assertEqual(report["baseline"]["completion_rate"], 0.75)
        self.assertEqual(report["baseline"]["failures_per_run"], 0.25)
        self.assertEqual(report["baseline"]["usd"], 6.0)
        self.assertEqual(report["baseline"]["merges"], 2)
        self.assertEqual(report["baseline"]["cost_per_merge"], 3.0)
        self.assertEqual(report["expansion"]["runs"], 3)
        self.assertEqual(report["expansion"]["completed"], 2)
        self.assertEqual(report["expansion"]["failed"], 1)
        self.assertEqual(report["expansion"]["completion_rate"], 0.6667)
        self.assertEqual(report["expansion"]["failures_per_run"], 0.3333)
        self.assertEqual(report["expansion"]["usd"], 3.0)
        self.assertEqual(report["expansion"]["merges"], 1)
        self.assertEqual(report["expansion"]["cost_per_merge"], 3.0)
        self.assertEqual(report["caps"]["expansion"]["per_tool_max_bytes"], 100_000)
        self.assertIn("per-verb", report["concise_policy"])

    def test_comparison_counts_untagged_merge_intent_as_baseline(self) -> None:
        out = self.home / "runtime" / "out" / "_merge-intent"
        out.mkdir(parents=True)
        stamp = (FIXED_NOW - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        (out / "day.jsonl").write_text(
            json.dumps(
                {
                    "ts": stamp,
                    "repo": "Qwarkster/agents",
                    "pr": 9,
                    "head": "sha9",
                }
            )
            + "\n",
            encoding="utf-8",
        )
        report = ep.compare(self.home, now=FIXED_NOW, days=7)
        self.assertEqual(report["baseline"]["merges"], 1)
        self.assertEqual(report["expansion"]["merges"], 0)
        self.assertEqual(report["baseline"]["runs"], 0)
        self.assertEqual(report["baseline"]["cost_per_merge"], 0.0)
        self.assertIsNone(report["expansion"]["cost_per_merge"])



class ExpansionProfileScheduleTests(unittest.TestCase):
    def test_shipped_one_shot_window_close_out_schedule(self) -> None:
        store = json.loads(
            (SYSTEM / "config" / "schedules.json").read_text(encoding="utf-8")
        )
        by_id = {item.get("id"): item for item in store}
        entry = by_id["sched_expansion_week_verify"]
        self.assertEqual(entry["agent"], "ops")
        self.assertEqual(entry["cron"], "30 3 31 12 *")
        self.assertEqual(entry["tz"], "UTC")
        self.assertEqual(entry["location"], "home")
        self.assertTrue(entry["outside_window"])
        self.assertTrue(entry["enabled"])
        self.assertIn("date(2026,12,31)", entry["guard"])
        self.assertIn("AGENTS_EXPANSION_PROFILE=track3-expansion-2026-12", entry["body"])
        self.assertIn("2026-12-24T03:15:00Z", entry["body"])
        self.assertIn("2026-12-31T03:15:00Z", entry["body"])
        self.assertIn("docs/behaviour-contract.md sec 14", entry["body"])
        self.assertIn("expansion runs > 0", entry["body"])
        # Gate-day slot protection ruling (2026-12-30, msg_1798604952146013a61):
        # restart/update timing guard and the expected zero-slack drift waiver.
        self.assertIn("TIMING GUARD", entry["body"])
        self.assertIn("03:30:2xZ metrics_v2 row", entry["body"])
        self.assertIn("canary_coverage_low:metrics_v2", entry["body"])
        self.assertIn("rows_slack > -1.0", entry["body"])
        self.assertIn("Gate-day slot guard (2026-12-30)", entry["note"])
        after = datetime(2026, 12, 24, 3, 15, tzinfo=timezone.utc)
        self.assertEqual(
            scheduler.next_fire(entry, after),
            datetime(2026, 12, 31, 3, 30, tzinfo=timezone.utc),
        )
        self.assertEqual(
            scheduler.next_fire(entry, datetime(2026, 12, 31, 3, 31, tzinfo=timezone.utc)),
            datetime(2027, 12, 31, 3, 30, tzinfo=timezone.utc),
        )


if __name__ == "__main__":
    unittest.main()
