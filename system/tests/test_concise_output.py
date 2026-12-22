"""Contracts for opt-in concise responses on the noisy read verbs (SI-059).

Run with:  python3 -m pytest system/tests/test_concise_output.py
    or:    python3 -m unittest system.tests.test_concise_output -v
"""

from __future__ import annotations

import contextlib
import io
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "system" / "tools"))
sys.path.insert(0, str(REPO_ROOT / "system"))

import token_gate  # noqa: E402
from agentsctl import backlog, briefs, cli, inbox, memory  # noqa: E402

SCENARIOS = token_gate.load_responses()
RENDERERS = token_gate._default_renderers()
BY_NAME = {scenario["name"]: scenario for scenario in SCENARIOS}


def render(name: str, concise_mode: bool) -> str:
    scenario = BY_NAME[name]
    return RENDERERS[scenario["verb"]](scenario["payload"], concise_mode)


class ConciseReductionTests(unittest.TestCase):
    def test_median_concise_reduction_is_at_least_30_percent(self) -> None:
        report = token_gate.measure_responses(SCENARIOS)
        self.assertGreaterEqual(report["median_reduction"], token_gate.MIN_MEDIAN_REDUCTION)
        self.assertGreater(report["total_detailed_bytes"], report["total_concise_bytes"])

    def test_detailed_mode_is_byte_for_byte_unchanged(self) -> None:
        report = token_gate.measure_responses(SCENARIOS)
        for scenario in SCENARIOS:
            measured = report["scenarios"][scenario["name"]]["detailed_bytes"]
            self.assertEqual(
                measured,
                scenario["detailed_bytes"],
                msg=f"detailed output drifted for {scenario['name']}",
            )
        # At least one verb asserts the exact detailed bytes, not just a count.
        self.assertEqual(render("inbox-list", False), BY_NAME["inbox-list"]["detailed_exact"])

    def test_noisy_verbs_shrink_and_carry_no_timestamps(self) -> None:
        for name in ("backlog-si059", "inbox-list", "show-one", "metrics-snapshot", "memory-search"):
            concise = render(name, True)
            self.assertLess(len(concise.encode("utf-8")), len(render(name, False).encode("utf-8")))
        for name in ("inbox-list", "show-one"):
            self.assertNotIn("2026-11-22T", render(name, True))
        self.assertNotIn("/home/user", render("backlog-si059", True))
        self.assertNotIn("/home/user", render("show-one", True))

    def test_prompt_token_gate_stays_green(self) -> None:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = token_gate.main(["--check"])
        self.assertEqual(code, 0, msg=out.getvalue() + err.getvalue())


class ConciseActionableFieldTests(unittest.TestCase):
    """Concise keeps the fields an agent must act on."""

    def test_backlog_keeps_id_state_title_pr_ref_and_next(self) -> None:
        text = render("backlog-si059", True)
        self.assertIn("SI-059", text)
        self.assertIn("in_progress", text)
        self.assertIn("Agent-shaped tool responses", text)
        self.assertIn("PR #337", text)
        self.assertIn("next:", text)

    def test_inbox_keeps_state_owner_subject_and_next(self) -> None:
        text = render("inbox-list", True)
        self.assertIn("msg_1795369870075f289ad", text)
        self.assertIn("queued", text)
        self.assertIn("implementer", text)
        self.assertIn("SI-059 opt-in concise mode", text)
        self.assertIn("next: ./agentsctl show msg_1795369870075f289ad", text)
        self.assertEqual(len(text.splitlines()), len(BY_NAME["inbox-list"]["payload"]["rows"]) + 1)

    def test_show_keeps_state_subject_error_and_corrective_command(self) -> None:
        text = render("show-one", True)
        self.assertIn("failed", text)
        self.assertIn("SI-059 opt-in concise mode", text)
        self.assertIn("error: exit 1: token gate regression", text)
        self.assertIn("next: ./agentsctl retry msg_1795369870075f289ad", text)

    def test_metrics_keeps_counts_tokens_and_next(self) -> None:
        text = render("metrics-snapshot", True)
        self.assertIn("queued=12", text)
        self.assertIn("running=3", text)
        self.assertIn("tokens_in=412000", text)
        self.assertIn("next: ./agentsctl metrics --format table", text)

    def test_memory_search_keeps_key_and_next_page_command(self) -> None:
        text = render("memory-search", True)
        self.assertIn("si058.merged-2026-11-22:", text)
        self.assertIn("next: ./agentsctl memory page --key si058.merged-2026-11-22", text)

    def test_memory_keys_keeps_key_and_summary(self) -> None:
        text = render("memory-key-index", True)
        self.assertIn("implementer.worktree-convention", text)
        self.assertIn("per-task worktrees under", text)

    def test_brief_is_never_truncated(self) -> None:
        self.assertEqual(render("brief-get", True), render("brief-get", False))


class ConciseOptInTests(unittest.TestCase):
    def test_default_is_detailed_and_concise_is_per_call(self) -> None:
        parser = cli.build_parser()
        cases = [
            (["ls"], ["ls", "--concise"]),
            (["show", "msg_1"], ["show", "msg_1", "--concise"]),
            (["metrics"], ["metrics", "--concise"]),
            (["brief", "get", "sprint-3"], ["brief", "get", "sprint-3", "--concise"]),
            (["memory", "search", "token"], ["memory", "search", "token", "--concise"]),
            (["memory", "keys"], ["memory", "keys", "--concise"]),
        ]
        for detailed_argv, concise_argv in cases:
            self.assertFalse(getattr(parser.parse_args(detailed_argv), "concise", False))
            self.assertTrue(getattr(parser.parse_args(concise_argv), "concise", False))
        self.assertNotEqual(parser.parse_args(["backlog"]).format, "concise")
        self.assertEqual(parser.parse_args(["backlog", "--format", "concise"]).format, "concise")


class ConciseErrorTextTests(unittest.TestCase):
    """Every covered verb with an error path names the next corrective action."""

    def test_backlog_unknown_id_names_list_command(self) -> None:
        text = backlog.path_for(REPO_ROOT).read_text(encoding="utf-8")
        with self.assertRaises(backlog.BacklogError) as caught:
            backlog.set_status(text, "SI-999", "done")
        self.assertIn("unknown id 'SI-999'; run ./agentsctl backlog to list ids", str(caught.exception))

    def test_show_unknown_id_names_list_command(self) -> None:
        self.assertIn("./agentsctl ls", inbox.unknown_message("msg_999"))

    def test_brief_unknown_key_names_get_command(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as empty:
            with self.assertRaises(briefs.BriefError) as caught:
                briefs.get("si-999", directory=Path(empty))
        self.assertIn("./agentsctl brief get", str(caught.exception))

    def test_memory_unknown_key_names_keys_command(self) -> None:
        self.assertIn("./agentsctl memory keys", memory.unknown_fact("nope"))


if __name__ == "__main__":
    unittest.main()
