"""Model/effort tier contracts (SI-031).

Run with:  python3 -m unittest discover -s system/tests -v
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import db, metrics, runner, tiers, trace  # noqa: E402
from agentsctl.config import AgentConfig, Org  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]
ORG = REPO_ROOT / "system" / "config" / "org.json"


class TierNormalizationTests(unittest.TestCase):
    def test_known_tiers_do_not_fall_back(self) -> None:
        self.assertEqual(tiers.normalize("cheap"), ("cheap", None))
        self.assertEqual(tiers.normalize("mid"), ("mid", None))
        self.assertEqual(tiers.normalize("DEFAULT"), ("default", None))
        self.assertEqual(tiers.normalize("strong"), ("default", None))

    def test_unset_tier_falls_back_to_default(self) -> None:
        self.assertEqual(tiers.normalize(None), ("default", "unset"))
        self.assertEqual(tiers.normalize(""), ("default", "unset"))

    def test_unknown_tier_falls_back_without_raising(self) -> None:
        self.assertEqual(tiers.normalize("turbo"), ("default", "unknown:turbo"))


class CheapTierGuardTests(unittest.TestCase):
    def test_cheap_tier_refuses_pr_create_and_config_write(self) -> None:
        agent = AgentConfig(name="clerk", tier="cheap")
        argv = runner._permission_args(agent, None)
        denied = [argv[i + 1] for i, part in enumerate(argv) if part == "--deny-tool"]
        self.assertIn("shell(gh pr create)", denied)
        self.assertIn("write(system/config/org.json)", denied)
        # The refused call itself: the same rule is rejected by the guard.
        self.assertFalse(tiers.check("cheap", "shell(gh pr create)")["allowed"])
        self.assertFalse(tiers.check("cheap", "write(system/config/org.json)")["allowed"])

    def test_mid_tier_keeps_merge_decisions_off_the_read_only_tier(self) -> None:
        self.assertFalse(tiers.check("mid", "shell(gh pr merge)")["allowed"])
        self.assertFalse(tiers.check("mid", "shell(gh pr create)")["allowed"])
        self.assertTrue(tiers.check("mid", "shell(gh pr view)")["allowed"])
        agent = AgentConfig(name="resources", tier="mid")
        argv = runner._permission_args(agent, None)
        denied = [argv[i + 1] for i, part in enumerate(argv) if part == "--deny-tool"]
        self.assertIn("shell(gh pr merge)", denied)

    def test_mid_tier_may_push_its_own_branches(self) -> None:
        """Human decision 2026-11-23: resources pushes ``agent/resources/*``."""
        self.assertTrue(tiers.check("mid", "shell(git push)")["allowed"])
        # Publishing a branch does not bring PR creation back.
        agent = AgentConfig(name="resources", tier="mid")
        argv = runner._permission_args(agent, None)
        self.assertNotIn("shell(git push)", argv)
        self.assertIn("shell(gh pr create)", [argv[i + 1] for i, part in enumerate(argv) if part == "--deny-tool"])

    def test_cheap_tier_still_cannot_push(self) -> None:
        self.assertFalse(tiers.check("cheap", "shell(git push)")["allowed"])
        argv = runner._permission_args(AgentConfig(name="triage", tier="cheap"), None)
        self.assertIn("shell(git push)", argv)

    def test_roles_that_must_not_push_keep_an_explicit_deny(self) -> None:
        org = Org.load(ORG)
        argv = runner._permission_args(org.agents["reviewer"], None)
        self.assertIn("shell(git push)", argv)
        self.assertIsNotNone(org.agents["resources"].deny)
        self.assertNotIn("shell(git push)", org.agents["resources"].deny)

    def test_default_tier_is_unrestricted_by_tier(self) -> None:
        agent = AgentConfig(name="main", tier="default")
        argv = runner._permission_args(agent, None)
        self.assertNotIn("shell(gh pr create)", argv)
        self.assertTrue(tiers.check("default", "shell(gh pr create)")["allowed"])


class TierConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def load(self, tier) -> Org:
        data = json.loads(ORG.read_text(encoding="utf-8"))
        data["agents"]["clerk"]["tier"] = tier
        path = self.tmp / "org.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return Org.load(path)

    def test_read_only_decision_roles_use_cheap_or_mid_tiers(self) -> None:
        org = Org.load(ORG)
        self.assertEqual(org.agents["resources"].tier, "mid")
        self.assertEqual(org.agents["reviewer"].tier, "mid")
        self.assertEqual(org.agents["triage"].tier, "cheap")
        # Code, research and lead roles stay on the strong tier. The project lead
        # must publish branches and merge, which the mid tier refuses.
        for name in ("pm", "implementer", "researcher", "generalist", "ops", "main"):
            self.assertEqual(org.agents[name].tier, "default", name)
        for name in ("resources", "reviewer", "triage"):
            self.assertFalse(org.agents[name].tier_fallback, name)
        for name in ("resources", "triage"):
            self.assertEqual(org.agents[name].reasoning_effort, "low", name)
        self.assertEqual(org.agents["reviewer"].reasoning_effort, "medium")

    def test_configured_lead_tier_allows_push_and_merge(self) -> None:
        """Regression: a lead on the mid tier could not publish or merge.

        A lead role may still refuse merging on policy (``ops`` on
        showcase-local keeps ``shell(gh pr merge)`` in its own deny list); only
        a deny the *tier* adds is a regression.
        """
        org = Org.load(ORG)
        for slug, project in org.projects.items():
            if not project.lead:
                continue
            lead = org.agents[project.lead]
            with self.subTest(project=slug, lead=project.lead):
                self.assertTrue(tiers.check(lead.tier, "shell(git push)")["allowed"])
                self.assertTrue(tiers.check(lead.tier, "shell(gh pr merge)")["allowed"])
                argv = runner._permission_args(lead, project)
                denied = [argv[i + 1] for i, part in enumerate(argv) if part == "--deny-tool"]
                self.assertNotIn("shell(git push)", denied)
                role_deny = set(lead.deny) | set(project.deny or ())
                tier_deny = tiers.deny_rules(lead.tier)
                self.assertEqual(
                    [rule for rule in denied if rule in tier_deny and rule not in role_deny],
                    [],
                )

    def test_per_task_override_switches_merge_work_to_strong(self) -> None:
        data = json.loads(ORG.read_text(encoding="utf-8"))
        data["agents"]["pm"]["tier"] = "mid"  # a lead misconfigured on the mid tier
        path = self.tmp / "org.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        org = Org.load(path)
        pm = org.agents["pm"]
        effective, reason = tiers.override(pm, "strong")
        self.assertIsNone(reason)
        self.assertEqual(effective.tier, "default")
        self.assertNotIn("shell(gh pr merge)", runner._permission_args(effective, None))
        self.assertEqual(pm.tier, "mid")  # configured agent is untouched

    def test_unknown_tier_falls_back_and_flags_for_audit(self) -> None:
        org = self.load("turbo")
        clerk = org.agents["clerk"]
        self.assertEqual(clerk.tier, "default")
        self.assertTrue(clerk.tier_fallback)
        self.assertEqual(clerk.tier_requested, "turbo")
        self.assertEqual(clerk.tier_fallback_reason, "unknown:turbo")

    def test_unset_tier_falls_back_to_default(self) -> None:
        org = self.load(None)
        clerk = org.agents["clerk"]
        self.assertEqual(clerk.tier, "default")
        self.assertEqual(clerk.tier_fallback_reason, "unset")


class TierAuditTests(unittest.TestCase):
    def test_unset_and_unknown_tiers_write_one_audit_row_each(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            conn = db.connect(Path(tmp) / "db.sqlite")
            db.init_db(conn, fast=True)
            runner._audit_tier_fallback(
                conn,
                AgentConfig(name="clerk", tier_requested="turbo", tier_fallback=True, tier_fallback_reason="unknown:turbo"),
                "msg_1",
            )
            runner._audit_tier_fallback(
                conn,
                AgentConfig(name="clerk", tier_fallback_reason="unset"),
                "msg_2",
            )
            # A configured tier writes nothing.
            runner._audit_tier_fallback(conn, AgentConfig(name="clerk", tier="cheap"), "msg_3")
            conn.commit()
            rows = conn.execute("SELECT target, detail_json FROM audit WHERE action = 'run.tier_fallback' ORDER BY rowid").fetchall()
            self.assertEqual([row["target"] for row in rows], ["msg_1", "msg_2"])
            self.assertEqual(json.loads(rows[0]["detail_json"])["reason"], "unknown:turbo")
            self.assertEqual(json.loads(rows[1]["detail_json"])["reason"], "unset")
            conn.close()


class TraceAndMetricsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_trace_records_model_and_tier(self) -> None:
        writer = trace.RunTrace(self.tmp, "run_1", "msg_1")
        writer.record_run(model=None, tier="cheap")
        entries = trace.read_trace(self.tmp, "run_1")
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["step"], "run.model")
        self.assertEqual(entries[0]["model"], "default")
        self.assertEqual(entries[0]["tier"], "cheap")

    def test_metrics_reports_per_model_totals(self) -> None:
        conn = db.connect(self.tmp / "db.sqlite")
        db.init_db(conn, fast=True)
        conn.execute("PRAGMA foreign_keys = OFF")
        # cacheReadTokens is a slice of inputTokens (metrics.token_split), so
        # every model row keeps cache_read <= its input and the row sum stays
        # inside the run's own cache_read.
        tokens = {
            "inputTokens": 30,
            "outputTokens": 6,
            "cacheReadTokens": 20,
            "models": {
                "cheap-model": {"inputTokens": 10, "outputTokens": 2, "cacheReadTokens": 4},
                "strong-model": {"inputTokens": 20, "outputTokens": 4, "cacheReadTokens": 16},
            },
        }
        conn.execute(
            "INSERT INTO runs(id, message_id, agent, project, mode, status, tokens_json, started_at)"
            " VALUES ('run_1', 'msg_1', 'clerk', NULL, 'job', 'completed', ?, ?)",
            (json.dumps(tokens), db.iso()),
        )
        conn.commit()
        data = metrics.snapshot(conn, days=7)
        by_model = {(row["model"], row["tier"]): row for row in data["models"]}
        self.assertEqual(by_model[("cheap-model", "default")]["runs"], 1)
        self.assertEqual(by_model[("cheap-model", "default")]["input_tokens"], 10)
        self.assertEqual(by_model[("cheap-model", "default")]["output_tokens"], 2)
        self.assertEqual(by_model[("cheap-model", "default")]["cache_read"], 4)
        self.assertEqual(by_model[("strong-model", "default")]["cache_read"], 16)
        self.assertIn("cheap-model", metrics.render_table(data))
        conn.close()


class CheapTierFallbackTests(unittest.TestCase):
    """Acceptance: a failed cheap attempt retries on default and is recorded."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_unparseable_cheap_output_falls_back_and_records_metrics(self) -> None:
        agent = AgentConfig(name="clerk", tier="cheap", model="cheap-model")
        unparseable = runner.ExecResult(
            exit_code=0,
            last_text="not json",
            usage={},
            timed_out=False,
            error=None,
        )
        result_path = self.tmp / "result.json"
        result_path.write_text("{not json", encoding="utf-8")
        calls: list[str] = []

        def fallback() -> runner.ExecResult:
            calls.append("default")
            return runner.ExecResult(
                exit_code=0,
                last_text="ok",
                usage={
                    "modelMetrics": {
                        "strong-model": {
                            "usage": {"inputTokens": 20, "outputTokens": 4, "cacheReadTokens": 50}
                        }
                    }
                },
                timed_out=False,
                error=None,
            )

        reason, execution = runner._run_tier_fallback(
            agent,
            unparseable,
            ["cannot parse result.json: Expecting property name"],
            fallback,
            result_path=result_path,
        )
        # The fallback call happened and the unparseable file was cleared first.
        self.assertEqual(calls, ["default"])
        self.assertIsNotNone(execution)
        self.assertIn("unparseable", reason or "")
        self.assertFalse(result_path.exists())

        conn = db.connect(self.tmp / "db.sqlite")
        db.init_db(conn, fast=True)
        conn.execute("PRAGMA foreign_keys = OFF")
        tokens = runner._summarise_usage(execution.usage, tier="default")
        runner._merge_usage(tokens, runner._summarise_usage(unparseable.usage, tier="cheap"))
        record = runner._record_tier_fallback(
            conn,
            agent,
            "msg_1",
            tokens,
            reason=reason or "",
            failed_model=agent.model,
            model="strong-model",
        )
        conn.execute(
            "INSERT INTO runs(id, message_id, agent, project, mode, status, tokens_json, started_at)"
            " VALUES ('run_1', 'msg_1', 'clerk', NULL, 'job', 'completed', ?, ?)",
            (json.dumps(tokens), db.iso()),
        )
        conn.commit()
        data = metrics.snapshot(conn, days=7)
        row = next(item for item in data["models"] if item["model"] == "strong-model")
        self.assertEqual(row["tier"], "default")
        self.assertEqual(row["fallbacks"], 1)
        self.assertEqual(row["fallback_reasons"], [reason])
        self.assertEqual(record["model"], "strong-model")
        self.assertEqual(record["to"], "default")
        audit_row = conn.execute(
            "SELECT detail_json FROM audit WHERE action = 'run.tier_fallback_applied'"
        ).fetchone()
        self.assertEqual(json.loads(audit_row["detail_json"])["reason"], reason)
        conn.close()

    def test_timeout_and_error_are_cheap_failures(self) -> None:
        agent = AgentConfig(name="clerk", tier="cheap")
        timed_out = runner.ExecResult(exit_code=None, last_text="", usage={}, timed_out=True, error=None)
        errored = runner.ExecResult(exit_code=0, last_text="", usage={}, timed_out=False, error="model unavailable")
        self.assertIn("timed out", runner._cheap_failure(agent, timed_out, None))
        self.assertIn("model unavailable", runner._cheap_failure(agent, errored, None))
        # A healthy cheap attempt and a default-tier run never fall back.
        ok = runner.ExecResult(exit_code=0, last_text="", usage={}, timed_out=False, error=None)
        self.assertIsNone(runner._cheap_failure(agent, ok, None))
        self.assertIsNone(runner._cheap_failure(AgentConfig(name="clerk"), errored, None))

    def test_clerk_cheap_failure_escalates_to_main_with_parent_link(self) -> None:
        conn = db.connect(self.tmp / "db.sqlite")
        db.init_db(conn, fast=True)
        org = Org.load(ORG)
        message = {
            "id": "msg_clerk_1",
            "sender": "main",
            "recipient": "clerk",
            "subject": "re: ambiguous invoice mail",
            "project": None,
            "root_id": "msg_root",
        }
        created = runner._escalate_cheap_failure(
            conn,
            org,
            org.agents["clerk"],
            message,
            reason="cheap tier timed out",
            outcome="done",
        )
        self.assertIsNotNone(created)
        row = conn.execute("SELECT * FROM messages WHERE id = ?", (created,)).fetchone()
        self.assertEqual(row["recipient"], "main")
        self.assertEqual(row["type"], "escalation")
        self.assertIn("cheap-tier failure", row["subject"])
        self.assertEqual(row["root_id"], "msg_root")
        self.assertEqual(row["reply_to"], "msg_clerk_1")
        self.assertEqual(row["state"], "queued")
        conn.close()


class RoutingAccuracySampleTests(unittest.TestCase):
    """The offline sample that gates any tier switch (system/tools/routing_accuracy.py)."""

    @classmethod
    def setUpClass(cls) -> None:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
        import routing_accuracy

        cls.sample = routing_accuracy.SAMPLE
        cls.result, cls.code = routing_accuracy.evaluate(0.95)

    def test_sample_is_at_least_fifty_real_inbound_messages(self) -> None:
        rows = [line for line in self.sample.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertGreaterEqual(len(rows), 50)
        self.assertEqual(self.result["messages"], len(rows))

    def test_type_routing_matches_the_recorded_baseline(self) -> None:
        self.assertGreaterEqual(self.result["type_accuracy"], 0.95)

    def test_owner_agreement_is_reported_not_assumed(self) -> None:
        # Known drift on replies whose inherited subject names another agent:
        # recorded, not waived.
        self.assertGreaterEqual(self.result["owner_accuracy"], 0.80)
        self.assertEqual(self.code, 1)  # owner < 95%: main stays on default


if __name__ == "__main__":
    unittest.main()
