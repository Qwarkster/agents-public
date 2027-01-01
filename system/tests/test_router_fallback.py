"""Track 4 on-mode router fallback signal: all four routers, all modes.

Each supervisor router (guard, prompt, runner, metrics) returns the legacy
answer when its v2 implementation raises in ``on`` mode and records exactly
one bounded ``router_fallback`` row. ``off`` and ``shadow`` modes must not
write that signal, and a fallback-log write failure must never change the
delivered answer.

Run with:
  python3 -m unittest system.tests.test_router_fallback -v
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SYSTEM = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SYSTEM))

from agentsctl import (  # noqa: E402
    guard_router,
    guard_rules,
    metrics_router,
    prompt_builder_v2,
    prompt_router,
    runner_router,
    shadow,
)

ALLOWED_KEYS = {
    "ts",
    "stage",
    "event",
    "router",
    "shadow_stage",
    "error",
    "agent",
    "message_id",
    "run_id",
    "op",
}
BOUNDED_MAX = 96
PAYLOAD = "SECRET_PAYLOAD_VALUE that must not reach the fallback log"


def _home() -> tuple[tempfile.TemporaryDirectory, Path]:
    tmp = tempfile.TemporaryDirectory()
    return tmp, Path(tmp.name)


def _guard_exc() -> tuple[dict, dict]:
    event = {
        "event": "tool.pre",
        "tool": "shell",
        "agent": "ops",
        "arguments": {"command": f"git push origin main # {PAYLOAD}"},
    }
    legacy = {"deny": False, "rule": None, "reason": PAYLOAD}
    return event, legacy


class OnModeFallbackTests(unittest.TestCase):
    def _assert_bounded_row(
        self,
        home: Path,
        *,
        router: str,
        shadow_stage: str,
        error: str,
        agent: str = "",
        message_id: str = "",
        run_id: str = "",
        op: str = "",
    ) -> dict:
        path = shadow.shadow_log_path(home, shadow.STAGE_ROUTER_FALLBACK)
        self.assertTrue(path.is_file(), "on-mode fallback must write the log")
        raw = path.read_text(encoding="utf-8")
        self.assertNotIn(PAYLOAD, raw)
        records = [json.loads(line) for line in raw.splitlines() if line.strip()]
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertTrue(set(record) <= ALLOWED_KEYS, sorted(record))
        self.assertEqual(record["stage"], shadow.STAGE_ROUTER_FALLBACK)
        self.assertEqual(record["event"], "on_fallback")
        self.assertEqual(record["router"], router)
        self.assertEqual(record["shadow_stage"], shadow_stage)
        self.assertEqual(record["error"], error)
        if agent:
            self.assertEqual(record["agent"], agent)
        if message_id:
            self.assertEqual(record["message_id"], message_id)
        if run_id:
            self.assertEqual(record["run_id"], run_id)
        if op:
            self.assertEqual(record["op"], op)
        for key, value in record.items():
            if isinstance(value, str) and key not in {"ts", "stage", "event"}:
                self.assertLessEqual(len(value), BOUNDED_MAX, key)
                self.assertEqual(value, " ".join(value.split()), key)
        return record

    def test_guard_on_fallback_records_exactly_one_bounded_row(self) -> None:
        tmp, home = _home()
        self.addCleanup(tmp.cleanup)
        event, legacy = _guard_exc()
        with mock.patch.object(
            guard_rules, "evaluate", side_effect=RuntimeError(PAYLOAD)
        ):
            decision = guard_router.decide(
                event,
                lambda _event: legacy,
                rules={},
                env={"AGENTS_GUARD_ENGINE_V2": "on"},
                home=home,
            )
        self.assertIs(decision, legacy)
        record = self._assert_bounded_row(
            home,
            router="guard",
            shadow_stage=shadow.STAGE_GUARD_ENGINE_V2,
            error="RuntimeError",
            agent="ops",
        )
        self.assertNotIn("arguments", record)
        self.assertNotIn("deny", record)

    def test_guard_on_fallback_bounds_long_identifiers(self) -> None:
        tmp, home = _home()
        self.addCleanup(tmp.cleanup)
        event, legacy = _guard_exc()
        event["agent"] = "x" * 300
        with mock.patch.object(
            guard_rules, "evaluate", side_effect=RuntimeError(PAYLOAD)
        ):
            decision = guard_router.decide(
                event,
                lambda _event: legacy,
                rules={},
                env={"AGENTS_GUARD_ENGINE_V2": "on"},
                home=home,
            )
        self.assertIs(decision, legacy)
        records = shadow.read_records(home, shadow.STAGE_ROUTER_FALLBACK)
        self.assertEqual(len(records), 1)
        self.assertEqual(len(records[0]["agent"]), BOUNDED_MAX)
        self.assertEqual(records[0]["agent"], "x" * BOUNDED_MAX)

    def test_prompt_on_fallback_records_exactly_one_bounded_row(self) -> None:
        tmp, home = _home()
        self.addCleanup(tmp.cleanup)

        def blocks():
            return object()

        with mock.patch.object(
            prompt_builder_v2, "compose", side_effect=RuntimeError(PAYLOAD)
        ):
            text = prompt_router.decide(
                legacy=f"legacy prompt {PAYLOAD}",
                blocks=blocks,
                home=home,
                agent="main",
                message_id="msg_on",
                env={"AGENTS_PROMPT_BUILDER_V2": "on"},
            )
        self.assertEqual(text, f"legacy prompt {PAYLOAD}")
        self._assert_bounded_row(
            home,
            router="prompt",
            shadow_stage=shadow.STAGE_PROMPT_BUILDER_V2,
            error="RuntimeError",
            agent="main",
            message_id="msg_on",
        )

    def test_runner_on_fallback_records_exactly_one_bounded_row(self) -> None:
        tmp, home = _home()
        self.addCleanup(tmp.cleanup)

        def boom():
            raise ValueError(PAYLOAD)

        decision = runner_router.decide(
            "claim_enqueue",
            lambda: {"status": "legacy", "summary": PAYLOAD},
            boom,
            home=home,
            agent="ops",
            run_id="run_on",
            op="claim",
            env={"AGENTS_RUNNER_STAGES_V2": "on"},
        )
        self.assertEqual(decision, {"status": "legacy", "summary": PAYLOAD})
        self._assert_bounded_row(
            home,
            router="runner",
            shadow_stage=shadow.STAGE_RUNNER_STAGES_V2,
            error="ValueError",
            agent="ops",
            run_id="run_on",
            op="claim",
        )

    def test_metrics_on_fallback_records_exactly_one_bounded_row(self) -> None:
        tmp, home = _home()
        self.addCleanup(tmp.cleanup)

        def boom():
            raise KeyError(PAYLOAD)

        legacy_payload = {"tokens": {"input": 1000}, "note": PAYLOAD}
        decision = metrics_router.decide(
            lambda: legacy_payload,
            boom,
            home=home,
            env={"AGENTS_METRICS_V2": "on"},
            window_days=7,
        )
        self.assertEqual(decision, legacy_payload)
        self._assert_bounded_row(
            home,
            router="metrics",
            shadow_stage=shadow.STAGE_METRICS_V2,
            error="KeyError",
        )

    def test_router_fallback_stage_is_known(self) -> None:
        self.assertIn(shadow.STAGE_ROUTER_FALLBACK, shadow.KNOWN_STAGES)


class OffAndShadowModesWriteNoFallbackTests(unittest.TestCase):
    def _assert_no_fallback(self, home: Path) -> None:
        path = shadow.shadow_log_path(home, shadow.STAGE_ROUTER_FALLBACK)
        self.assertFalse(path.exists(), "off/shadow must not write router_fallback")
        self.assertEqual(
            shadow.read_records(home, shadow.STAGE_ROUTER_FALLBACK), []
        )

    def test_guard_off_and_shadow_write_no_router_fallback(self) -> None:
        tmp, home = _home()
        self.addCleanup(tmp.cleanup)
        event, legacy = _guard_exc()
        with mock.patch.object(
            guard_rules, "evaluate", side_effect=RuntimeError(PAYLOAD)
        ):
            decision = guard_router.decide(
                event, lambda _event: legacy, rules={}, env={}, home=home
            )
        self.assertIs(decision, legacy)
        self._assert_no_fallback(home)
        with mock.patch.object(
            guard_rules, "evaluate", side_effect=RuntimeError(PAYLOAD)
        ):
            decision = guard_router.decide(
                event,
                lambda _event: legacy,
                rules={},
                env={"AGENTS_GUARD_ENGINE_V2": "shadow"},
                home=home,
            )
        self.assertIs(decision, legacy)
        self._assert_no_fallback(home)
        self.assertEqual(
            len(shadow.read_records(home, shadow.STAGE_GUARD_ENGINE_V2)), 1
        )

    def test_prompt_off_and_shadow_write_no_router_fallback(self) -> None:
        tmp, home = _home()
        self.addCleanup(tmp.cleanup)

        def blocks():
            return object()

        with mock.patch.object(
            prompt_builder_v2, "compose", side_effect=RuntimeError(PAYLOAD)
        ):
            text = prompt_router.decide(
                legacy="legacy", blocks=blocks, home=home, env={}
            )
        self.assertEqual(text, "legacy")
        self._assert_no_fallback(home)
        with mock.patch.object(
            prompt_builder_v2, "compose", side_effect=RuntimeError(PAYLOAD)
        ):
            text = prompt_router.decide(
                legacy="legacy",
                blocks=blocks,
                home=home,
                env={"AGENTS_PROMPT_BUILDER_V2": "shadow"},
            )
        self.assertEqual(text, "legacy")
        self._assert_no_fallback(home)
        self.assertEqual(
            len(shadow.read_records(home, shadow.STAGE_PROMPT_BUILDER_V2)), 1
        )

    def test_runner_off_and_shadow_write_no_router_fallback(self) -> None:
        tmp, home = _home()
        self.addCleanup(tmp.cleanup)

        def boom():
            raise RuntimeError(PAYLOAD)

        decision = runner_router.decide(
            "claim_enqueue", lambda: "legacy", boom, home=home, env={}
        )
        self.assertEqual(decision, "legacy")
        self._assert_no_fallback(home)
        decision = runner_router.decide(
            "claim_enqueue",
            lambda: "legacy",
            boom,
            home=home,
            env={"AGENTS_RUNNER_STAGES_V2": "shadow"},
        )
        self.assertEqual(decision, "legacy")
        self._assert_no_fallback(home)
        self.assertEqual(
            len(shadow.read_records(home, shadow.STAGE_RUNNER_STAGES_V2)), 1
        )

    def test_metrics_off_and_shadow_write_no_router_fallback(self) -> None:
        tmp, home = _home()
        self.addCleanup(tmp.cleanup)

        def boom():
            raise RuntimeError(PAYLOAD)

        decision = metrics_router.decide(
            lambda: {"tokens": {"input": 1}}, boom, home=home, env={}
        )
        self.assertEqual(decision, {"tokens": {"input": 1}})
        self._assert_no_fallback(home)
        decision = metrics_router.decide(
            lambda: {"tokens": {"input": 1}},
            boom,
            home=home,
            env={"AGENTS_METRICS_V2": "shadow"},
        )
        self.assertEqual(decision, {"tokens": {"input": 1}})
        self._assert_no_fallback(home)
        self.assertEqual(
            len(shadow.read_records(home, shadow.STAGE_METRICS_V2)), 1
        )


class WriteFailureNeverChangesDecisionTests(unittest.TestCase):
    """A fallback-log write failure (home is a regular file) is swallowed."""

    def _blocked_home(self) -> tuple[tempfile.TemporaryDirectory, Path]:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        blocker = Path(tmp.name) / "not-a-directory"
        blocker.write_text("x", encoding="utf-8")
        return tmp, blocker

    def test_guard_write_failure_returns_legacy_decision(self) -> None:
        _tmp, home = self._blocked_home()
        event, legacy = _guard_exc()
        with mock.patch.object(
            guard_rules, "evaluate", side_effect=RuntimeError(PAYLOAD)
        ):
            decision = guard_router.decide(
                event,
                lambda _event: legacy,
                rules={},
                env={"AGENTS_GUARD_ENGINE_V2": "on"},
                home=home,
            )
        self.assertIs(decision, legacy)

    def test_prompt_write_failure_returns_legacy_prompt(self) -> None:
        _tmp, home = self._blocked_home()

        def blocks():
            return object()

        with mock.patch.object(
            prompt_builder_v2, "compose", side_effect=RuntimeError(PAYLOAD)
        ):
            text = prompt_router.decide(
                legacy="legacy prompt",
                blocks=blocks,
                home=home,
                env={"AGENTS_PROMPT_BUILDER_V2": "on"},
            )
        self.assertEqual(text, "legacy prompt")

    def test_runner_write_failure_returns_legacy_decision(self) -> None:
        _tmp, home = self._blocked_home()

        def boom():
            raise RuntimeError(PAYLOAD)

        decision = runner_router.decide(
            "claim_enqueue",
            lambda: "legacy",
            boom,
            home=home,
            env={"AGENTS_RUNNER_STAGES_V2": "on"},
        )
        self.assertEqual(decision, "legacy")

    def test_metrics_write_failure_returns_legacy_payload(self) -> None:
        _tmp, home = self._blocked_home()

        def boom():
            raise RuntimeError(PAYLOAD)

        legacy_payload = {"tokens": {"input": 1000}}
        decision = metrics_router.decide(
            lambda: legacy_payload,
            boom,
            home=home,
            env={"AGENTS_METRICS_V2": "on"},
        )
        self.assertEqual(decision, legacy_payload)


if __name__ == "__main__":
    unittest.main()
