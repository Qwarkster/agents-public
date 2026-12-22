"""SI-052: cross-run cache-prefix invariance for one agent.

SI-029 proves the prefix does not vary with the message id inside one build.
This file covers the across-run case: consecutive runs of the *same* agent with
different messages, run ids, timestamps and working directories must still
produce byte-identical bytes up to ``prompts.CACHE_BREAKPOINT``.

The mutation cases are the point of the test: each one hoists a volatile field
above the breakpoint and asserts the shared comparison helper rejects it with a
readable diff, so the invariance assertion cannot pass vacuously.

Offline: no network, no model call.

Run with:
    python3 -m unittest system.tests.test_prompt_cache_prefix -v
"""

from __future__ import annotations

import difflib
import tempfile
import time
import unittest
from pathlib import Path

from system.agentsctl import prompts
from system.agentsctl.config import AgentConfig, Org, Settings


def cacheable_prefix(prompt: str) -> str:
    """Everything before the breakpoint; this is what a provider cache reuses."""
    return prompts.split_cache_breakpoint(prompt)[0]


def prefix_divergence(
    first: str, second: str, label_a: str = "first run", label_b: str = "second run"
) -> str:
    """Return ``""`` when the prefixes match, else a byte offset plus unified diff."""
    head_a, head_b = cacheable_prefix(first), cacheable_prefix(second)
    if head_a == head_b:
        return ""
    raw_a, raw_b = head_a.encode("utf-8"), head_b.encode("utf-8")
    offset = next(
        (index for index, pair in enumerate(zip(raw_a, raw_b)) if pair[0] != pair[1]),
        min(len(raw_a), len(raw_b)),
    )
    line_no = raw_a[:offset].count(b"\n") + 1
    diff = "\n".join(
        difflib.unified_diff(
            head_a.splitlines(),
            head_b.splitlines(),
            fromfile=f"{label_a} prefix",
            tofile=f"{label_b} prefix",
            lineterm="",
            n=2,
        )
    )
    return f"cacheable prefix differs at byte {offset} (line {line_no}):\n{diff}"


def assert_prefix_identical(
    testcase: unittest.TestCase,
    first: str,
    second: str,
    label_a: str = "first run",
    label_b: str = "second run",
) -> None:
    """Fail with the byte offset and diff when the cacheable prefixes differ."""
    divergence = prefix_divergence(first, second, label_a, label_b)
    testcase.assertEqual("", divergence, msg="\n" + divergence)


def hoist_above_breakpoint(prompt: str, line: str) -> str:
    """Simulate an assembler change that emits ``line`` in the static prefix."""
    head, sep, tail = prompt.partition(prompts.CACHE_BREAKPOINT)
    if not sep:
        raise AssertionError("prompt has no cache breakpoint to hoist above")
    return f"{head}{line}\n{sep}{tail}"


class PromptCachePrefixInvarianceTests(unittest.TestCase):
    """One agent, consecutive runs, volatile fields only in the tail."""

    def setUp(self) -> None:
        self.home = Path(tempfile.mkdtemp(prefix="si-052-home-"))
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.agent = AgentConfig(name="ops", role="Org infrastructure engineer")
        self.org = Org(
            agents={self.agent.name: self.agent},
            projects={},
            schedules=[],
            defaults={},
            source=Path(tempfile.mkdtemp(prefix="si-052-org-")) / "org.json",
        )

    def run_spec(self, suffix: str, *, body: str, subject: str = "s") -> dict:
        cwd = Path(tempfile.mkdtemp(prefix=f"si-052-cwd-{suffix}-"))
        minutes = {"a": "26", "b": "27", "c": "28"}.get(suffix, "29")
        return {
            "suffix": suffix,
            "message": {
                "id": f"msg_{suffix}",
                "root_id": f"root_{suffix}",
                "reply_to": f"msg_parent_{suffix}" if suffix != "a" else None,
                "sender": "pm@example.com",
                "type": "task",
                "priority": 1,
                "subject": subject,
                "body": body,
                "refs_json": "{}",
            },
            "result_path": self.home / "runtime" / "out" / f"run_{suffix}" / "result.json",
            "run_id": f"run_{suffix}",
            "cwd": cwd,
            "timestamp": f"2026-11-22T09:{minutes}:00-05:00",
            "history": [
                {"type": "user.message", "data": {"content": f"prior turn for {suffix}"}},
                {"type": "tool.execution_complete", "data": {"content": f"tool output {suffix}"}},
            ],
        }

    def assemble(self, spec: dict, *, extra_dirs: list[Path] | None = None) -> str:
        return prompts.build_prompt(
            agent=self.agent,
            project=None,
            message=spec["message"],
            org=self.org,
            home=self.home,
            result_path=spec["result_path"],
            cwd=spec["cwd"],
            extra_dirs=extra_dirs,
            settings=self.settings,
            history=spec["history"],
        )

    def consecutive_runs(self) -> list[dict]:
        return [
            self.run_spec(
                "a",
                body=f"First request, started {self._timestamp('a')}.",
                subject="SI-052 run a",
            ),
            self.run_spec(
                "b",
                body=f"Second request, started {self._timestamp('b')}.",
                subject="SI-052 run b",
            ),
            self.run_spec(
                "c",
                body=f"Third request, started {self._timestamp('c')}.",
                subject="SI-052 run c",
            ),
        ]

    def _timestamp(self, suffix: str) -> str:
        return self.run_spec(suffix, body="")["timestamp"]

    def test_consecutive_runs_keep_identical_cacheable_prefix(self) -> None:
        prompts_by_run = [(spec, self.assemble(spec)) for spec in self.consecutive_runs()]
        self.assertIn(prompts.CACHE_BREAKPOINT, prompts_by_run[0][1])
        for (spec_a, prompt_a), (spec_b, prompt_b) in zip(
            prompts_by_run, prompts_by_run[1:]
        ):
            with self.subTest(run_a=spec_a["run_id"], run_b=spec_b["run_id"]):
                assert_prefix_identical(
                    self,
                    prompt_a,
                    prompt_b,
                    label_a=spec_a["run_id"],
                    label_b=spec_b["run_id"],
                )

    def test_volatile_fields_stay_below_the_breakpoint(self) -> None:
        spec = self.consecutive_runs()[1]
        prompt = self.assemble(spec)
        head, tail = prompts.split_cache_breakpoint(prompt)
        self.assertTrue(head)
        for volatile in (
            spec["message"]["id"],
            spec["run_id"],
            str(spec["cwd"]),
            spec["timestamp"],
            spec["message"]["subject"],
            spec["message"]["body"],
        ):
            with self.subTest(field=volatile):
                self.assertNotIn(volatile, head)
        self.assertIn(spec["message"]["id"], tail)

    def _assert_hoist_breaks(self, field: str, render) -> None:
        spec_a, spec_b = self.consecutive_runs()[:2]
        prompt_a, prompt_b = self.assemble(spec_a), self.assemble(spec_b)
        # Baseline: the unmutated pair is identical, so the failure below is
        # caused by the hoist alone.
        assert_prefix_identical(self, prompt_a, prompt_b, "a", "b")

        mutated_a = hoist_above_breakpoint(prompt_a, render(spec_a))
        mutated_b = hoist_above_breakpoint(prompt_b, render(spec_b))
        with self.assertRaises(AssertionError) as caught:
            assert_prefix_identical(self, mutated_a, mutated_b, "run a", "run b")

        message = str(caught.exception)
        self.assertIn("cacheable prefix differs at byte", message)
        self.assertIn("--- run a prefix", message)
        self.assertIn("+++ run b prefix", message)
        self.assertIn("@@", message)
        self.assertIn(render(spec_a).split(": ", 1)[-1], message)
        self.assertIn(render(spec_b).split(": ", 1)[-1], message)
        self.assertNotIn("Traceback", message)
        self.assertIn(field, message.lower())

    def test_mutation_hoisted_message_id_fails_comparison(self) -> None:
        self._assert_hoist_breaks(
            "message id", lambda spec: f"- message id: {spec['message']['id']}"
        )

    def test_mutation_hoisted_run_id_fails_comparison(self) -> None:
        self._assert_hoist_breaks("run id", lambda spec: f"- run id: {spec['run_id']}")

    def test_mutation_hoisted_timestamp_fails_comparison(self) -> None:
        self._assert_hoist_breaks(
            "timestamp", lambda spec: f"- timestamp: {spec['timestamp']}"
        )

    def test_mutation_hoisted_cwd_fails_comparison(self) -> None:
        self._assert_hoist_breaks(
            "working directory", lambda spec: f"- working directory: {spec['cwd']}"
        )

    def test_whole_file_builds_and_compares_well_under_ten_seconds(self) -> None:
        started = time.monotonic()
        runs = self.consecutive_runs()
        assembled = [self.assemble(spec) for spec in runs]
        for prompt in assembled[1:]:
            assert_prefix_identical(self, assembled[0], prompt)
        for spec in runs:
            self._assert_hoist_breaks("message id", lambda s: f"- message id: {s['message']['id']}")
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 10.0, msg=f"prompt build/compare took {elapsed:.2f}s")


if __name__ == "__main__":
    unittest.main()
