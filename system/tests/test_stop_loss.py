"""Tests for the SI-060 phase 2 per-run stop-loss (default OFF)."""

import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import runner, stop_loss  # noqa: E402
from agentsctl.config import Settings  # noqa: E402
from agentsctl.metrics import classify_error  # noqa: E402
from agentsctl.models import AgentResult  # noqa: E402

OVER = {"inputTokens": 300_000, "cacheReadTokens": 80_000, "cacheWriteTokens": 20_000,
        "outputTokens": 1_000}
UNDER = {"inputTokens": 50_000, "cacheReadTokens": 10_000, "cacheWriteTokens": 5_000}


class DefaultOffTests(unittest.TestCase):
    def test_unconfigured_org_is_off(self):
        config = stop_loss.config_from_org({})
        self.assertFalse(config.enabled)
        self.assertFalse(config.enforce)
        self.assertEqual(config.threshold_tokens, 200_000)

    def test_unconfigured_run_is_not_observed(self):
        seen = []
        guard = stop_loss.StopLoss(stop_loss.StopLossConfig(), "run-1", log=seen.append)
        self.assertEqual(guard.observe(OVER).action, stop_loss.DISABLED)
        self.assertEqual(guard.observe(UNDER).action, stop_loss.DISABLED)
        self.assertEqual(seen, [])

    def test_under_threshold_is_silent(self):
        seen = []
        guard = stop_loss.StopLoss(
            stop_loss.StopLossConfig(enabled=True), "run-1", log=seen.append
        )
        self.assertEqual(guard.observe(UNDER).action, stop_loss.OFF)
        self.assertEqual(seen, [])

    def test_explicit_enforce_false_is_advisory(self):
        config = stop_loss.config_from_org({"stop_loss": {"enforce": False}})
        self.assertTrue(config.enabled)
        self.assertFalse(config.enforce)

    def test_non_positive_threshold_refuses_to_arm(self):
        for bad in (0, -1, "0"):
            config = stop_loss.config_from_org(
                {"stop_loss": {"enforce": True, "threshold_tokens": bad}}
            )
            self.assertFalse(config.enabled, bad)
            self.assertFalse(config.enforce, bad)

    def test_string_enforce_is_not_a_boolean(self):
        # bool("false") is True; a string must never arm enforcement.
        for bad in ("false", "true", 1, 0):
            config = stop_loss.config_from_org(
                {"stop_loss": {"enforce": bad, "threshold_tokens": 25_000}}
            )
            self.assertFalse(config.enabled, bad)
            self.assertFalse(config.enforce, bad)


class AdvisoryTests(unittest.TestCase):
    def test_advisory_log_on_cross(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / stop_loss.ADVISORY_FILE
            guard = stop_loss.StopLoss(
                stop_loss.StopLossConfig(enabled=True, enforce=False),
                "run-42",
                log=stop_loss.file_logger(path, "run-42"),
            )
            decision = guard.observe(OVER)
            self.assertEqual(decision.action, stop_loss.ADVISORY)
            self.assertIsNone(decision.error)
            text = path.read_text(encoding="utf-8")
            self.assertIn("run-42", text)
            self.assertIn("would have crossed", text)
            self.assertIn("200,000", text)
            self.assertIn("enforcement is off", text)
            guard.observe(OVER)
            self.assertEqual(len(path.read_text(encoding="utf-8").splitlines()), 1)

    def test_advisory_uses_configured_threshold(self):
        seen = []
        config = stop_loss.config_from_org({"stop_loss": {"threshold_tokens": 25_000}})
        decision = stop_loss.StopLoss(config, "run-7", log=seen.append).observe(UNDER)
        self.assertEqual(decision.action, stop_loss.ADVISORY)
        self.assertEqual(decision.threshold, 25_000)
        self.assertIn("25,000", seen[0])


class EnforcementTests(unittest.TestCase):
    def test_enforcement_emits_budget_exhausted(self):
        # Observed fresh input (350k) is deliberately distinct from the 200k
        # threshold so the event must carry both numbers, not one of them.
        over = {"inputTokens": 400_000, "cacheReadTokens": 40_000, "cacheWriteTokens": 10_000}
        guard = stop_loss.StopLoss(stop_loss.StopLossConfig(enforce=True), "run-99")
        decision = guard.observe(over)
        self.assertEqual(decision.action, stop_loss.STOP)
        self.assertIn("budget_exhausted", decision.error)
        self.assertIn("run stop-loss", decision.error)
        self.assertIn("run-99", decision.error)  # run id is carried
        self.assertIn("350,000", decision.error)  # observed token count is carried
        self.assertIn("200,000", decision.error)  # configured threshold is carried
        self.assertEqual(classify_error(decision.error), "budget_exhausted")
        # A stopped run is reported once, never re-stopped on later readings.
        self.assertNotEqual(guard.observe(over).action, stop_loss.STOP)

    def test_enforcement_below_threshold_keeps_running(self):
        guard = stop_loss.StopLoss(stop_loss.StopLossConfig(enforce=True), "run-100")
        decision = guard.observe(UNDER)
        self.assertEqual(decision.action, stop_loss.UNDER)
        self.assertIsNone(decision.error)


class FreshInputTests(unittest.TestCase):
    def test_provider_and_summary_shapes_agree(self):
        self.assertEqual(stop_loss.fresh_input_tokens(OVER), 200_000)
        self.assertEqual(
            stop_loss.fresh_input_tokens(
                {"input": 300_000, "cache_read": 80_000, "cache_write": 20_000}
            ),
            200_000,
        )
        self.assertEqual(stop_loss.fresh_input_tokens({}), 0)

    def test_malformed_config_falls_back_to_off(self):
        config = stop_loss.config_from_org({"stop_loss": {"enforce": True, "threshold_tokens": "x"}})
        self.assertFalse(config.enabled)
        self.assertFalse(config.enforce)
        self.assertEqual(stop_loss.load_config(Path("/nonexistent-home")), stop_loss.StopLossConfig())

    def test_malformed_config_writes_no_advisory(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / stop_loss.ADVISORY_FILE
            config = stop_loss.config_from_org({"stop_loss": {"threshold_tokens": 0}})
            decision = stop_loss.StopLoss(
                config, "run-0", log=stop_loss.file_logger(path, "run-0")
            ).observe(OVER)
            self.assertEqual(decision.action, stop_loss.DISABLED)
            self.assertFalse(path.exists())


class RunnerWiringTests(unittest.TestCase):
    """The runner must not even observe a run for an unconfigured org."""

    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.settings = Settings(home=self.home, file_env={}, env={})

    def _write_org(self, payload) -> None:
        path = self.settings.org_config_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload), encoding="utf-8")

    def _advisory_path(self, run_id: str) -> Path:
        return self.settings.out_dir / run_id / stop_loss.ADVISORY_FILE

    def _apply(self, run_id: str, error=None, result: AgentResult | None = None):
        result = result if result is not None else AgentResult()
        new_error, stopped = runner._apply_stop_loss(
            self.settings, run_id, OVER, result, error
        )
        return result, new_error, stopped

    def test_unconfigured_300k_usage_writes_nothing(self):
        self._write_org({"agents": {}})
        result, error, stopped = self._apply("run-300k")
        self.assertFalse(stopped)
        self.assertIsNone(error)
        self.assertEqual(result.status, "done")
        self.assertFalse(self._advisory_path("run-300k").exists())

    def test_explicit_enforce_false_writes_advisory(self):
        self._write_org({"stop_loss": {"enforce": False}})
        result, error, stopped = self._apply("run-adv")
        self.assertFalse(stopped)
        self.assertIsNone(error)
        self.assertEqual(result.status, "done")
        self.assertIn("would have crossed", self._advisory_path("run-adv").read_text())

    def test_enforcing_stop_sets_error_and_class(self):
        self._write_org({"stop_loss": {"enforce": True, "threshold_tokens": 100_000}})
        result, error, stopped = self._apply("run-stop")
        self.assertTrue(stopped)
        self.assertEqual(result.status, "failed")
        self.assertEqual(classify_error(error), "budget_exhausted")

    def test_stop_does_not_overwrite_existing_error(self):
        self._write_org({"stop_loss": {"enforce": True, "threshold_tokens": 100_000}})
        prior = AgentResult(summary="timed out after 900s")
        result, error, stopped = self._apply(
            "run-timeout", error="timed out after 900s", result=prior
        )
        self.assertTrue(stopped)
        self.assertEqual(error, "timed out after 900s")
        self.assertEqual(result.status, "failed")
        # Both the failure text and the stop reason must survive.
        self.assertIn("timed out after 900s", result.summary)
        self.assertIn("budget_exhausted", result.summary)

    def test_config_for_honours_org_config_override(self):
        override = self.home / "elsewhere" / "custom.json"
        override.parent.mkdir(parents=True)
        override.write_text(json.dumps({"stop_loss": {"enforce": True}}), encoding="utf-8")
        settings = Settings(home=self.home, file_env={}, env={"AGENTS_ORG_CONFIG": str(override)})
        config = stop_loss.config_for(settings)
        self.assertTrue(config.enabled)
        self.assertTrue(config.enforce)


if __name__ == "__main__":
    unittest.main()
