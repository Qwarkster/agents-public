"""Track 3 phase 5: concise output is an explicit per-verb policy.

Run with:
  python3 -m unittest system.tests.test_concise_policy -v
"""

from __future__ import annotations

import os
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import cli, concise  # noqa: E402


class ConcisePolicyTableTests(unittest.TestCase):
    def test_every_covered_verb_has_an_explicit_policy(self) -> None:
        expected = {
            "ls", "show", "status", "runs", "metrics", "backlog",
            "pr status", "outbox status", "outbox list",
            "memory search", "memory keys", "brief get",
        }
        self.assertEqual(set(concise.VERB_POLICY), expected)
        for verb, policy in concise.VERB_POLICY.items():
            self.assertEqual(policy.verb, verb)
            self.assertIs(policy, concise.policy_for(verb))
            self.assertTrue(policy.flag)
        self.assertFalse(concise.policy_for("brief get").concise)
        self.assertFalse(concise.policy_for("brief get").env_default)
        self.assertEqual(
            {verb for verb, policy in concise.VERB_POLICY.items() if policy.env_default},
            expected - {"brief get"},
        )
        self.assertIsNone(concise.policy_for("unknown"))

    def test_uncovered_verb_never_uses_the_agent_default(self) -> None:
        args = types.SimpleNamespace(concise_verb="unknown")
        with mock.patch.dict(os.environ, {"AGENTS_CONCISE": "1"}, clear=True):
            self.assertFalse(concise.enabled(args))
        args = types.SimpleNamespace(concise_verb="brief get", concise=True)
        with mock.patch.dict(os.environ, {"AGENTS_CONCISE": "1"}, clear=True):
            self.assertFalse(concise.enabled(args))

    def test_per_verb_policy_selects_agent_default_and_flags(self) -> None:
        with mock.patch.dict(os.environ, {"AGENTS_CONCISE": "1"}, clear=True):
            self.assertTrue(
                concise.enabled(types.SimpleNamespace(concise_verb="ls"))
            )
            self.assertTrue(
                concise.enabled(types.SimpleNamespace(concise_verb="metrics"))
            )
            self.assertFalse(
                concise.enabled(types.SimpleNamespace(concise_verb="brief get"))
            )
            self.assertFalse(
                concise.enabled(
                    types.SimpleNamespace(concise_verb="ls", full=True)
                )
            )
            self.assertFalse(
                concise.enabled(
                    types.SimpleNamespace(concise_verb="ls", format="table")
                )
            )
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertFalse(
                concise.enabled(types.SimpleNamespace(concise_verb="ls"))
            )
            self.assertTrue(
                concise.enabled(
                    types.SimpleNamespace(concise_verb="ls", concise=True)
                )
            )


class ConciseParserPolicyTests(unittest.TestCase):
    def _assert_verb(self, argv: list[str], verb: str, *, env: bool = True) -> None:
        parser = cli.build_parser()
        args = parser.parse_args(argv)
        self.assertEqual(getattr(args, "concise_verb", None), verb)
        with mock.patch.dict(
            os.environ,
            {"AGENTS_CONCISE": "1"} if env else {},
            clear=True,
        ):
            self.assertTrue(concise.enabled(args))
            self.assertFalse(concise.enabled(parser.parse_args([*argv, "--full"])))

    def test_cli_parser_marks_each_covered_verb(self) -> None:
        cases = [
            (["ls"], "ls"),
            (["show", "msg_1"], "show"),
            (["status"], "status"),
            (["runs"], "runs"),
            (["metrics"], "metrics"),
            (["backlog"], "backlog"),
            (["pr", "status"], "pr status"),
            (["outbox", "status"], "outbox status"),
            (["outbox", "list"], "outbox list"),
            (["memory", "search", "token"], "memory search"),
            (["memory", "keys"], "memory keys"),
        ]
        for argv, verb in cases:
            with self.subTest(argv=argv, verb=verb):
                self._assert_verb(argv, verb)

    def test_brief_policy_returns_the_whole_brief(self) -> None:
        parser = cli.build_parser()
        args = parser.parse_args(["brief", "get", "sprint-3"])
        self.assertEqual(args.concise_verb, "brief get")
        with mock.patch.dict(os.environ, {"AGENTS_CONCISE": "1"}, clear=True):
            self.assertFalse(concise.enabled(args))
            self.assertFalse(
                concise.enabled(parser.parse_args(["brief", "get", "sprint-3", "--concise"]))
            )


if __name__ == "__main__":
    unittest.main()
