"""Low-context scout profile (SI-033).

The scout is config-only: an ``agents.scout`` entry in org.json, a profile under
``agents/scout/`` and the existing supervisor caps. These tests lock the parts a
silent edit could widen — the read-only tool set, the byte ceilings and the
profile/cap agreement — and prove the agent resolves from the CLI.

Run with:  python3 -m unittest system.tests.test_scout_profile -v
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import cli, handoff_caps, runner  # noqa: E402
from agentsctl.config import Org, profile_frontmatter_issue  # noqa: E402
from agentsctl.models import AgentResult  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]
ORG = REPO_ROOT / "system" / "config" / "org.json"
PROFILE = REPO_ROOT / "agents" / "scout"
AGENT_MD = PROFILE / ".github" / "agents" / "scout.agent.md"
AGENTS_MD = PROFILE / "AGENTS.md"

# Tools that can create or modify files. The scout must not receive any of them.
WRITE_TOOLS = {"create", "edit", "apply_patch"}
# The whole point of the profile: reads, searches and diffs only.
READ_ONLY_TOOLS = {"view", "grep", "glob", "bash", "read_bash", "list_bash"}

DIGEST_MAX_BYTES = 1200
DIGEST_MAX_LINES = 100


def _flag_values(argv: list[str], flag: str) -> list[str]:
    values: list[str] = []
    for index, part in enumerate(argv):
        if part == flag:
            values.append(argv[index + 1])
    return values


class ScoutConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self.org = Org.load(ORG)
        self.agent = self.org.agents["scout"]

    def test_scout_resolves_with_a_valid_profile(self) -> None:
        self.assertTrue(self.agent.enabled)
        self.assertEqual(self.agent.profile, "agents/scout")
        self.assertEqual(self.agent.agent_id, "scout")
        # Cheap tier: the research note puts read-only digest work there, and the
        # tier already refuses pushes, PR creation and config writes.
        self.assertEqual(self.agent.tier, "cheap")
        self.assertEqual(self.agent.reasoning_effort, "low")
        self.assertIsNone(profile_frontmatter_issue(AGENT_MD))
        self.assertTrue(AGENTS_MD.is_file())

    def test_show_agent_resolves_the_entry(self) -> None:
        payload = cli.agent_show_payload(self.org, "scout", REPO_ROOT)
        self.assertIsNotNone(payload)
        assert payload is not None  # for type checkers
        self.assertEqual(payload["agent"], "scout")
        self.assertTrue(payload["profile_ok"])
        self.assertEqual(set(payload["available_tools"]), READ_ONLY_TOOLS)
        # The fallback is exact and cannot shadow a message id space: an unknown
        # name stays unknown.
        self.assertIsNone(cli.agent_show_payload(self.org, "msg_nope", REPO_ROOT))
        rendered = cli.render_agent_show(payload)
        self.assertIn("scout", rendered)
        self.assertIn("48000 B/run, 8000 B/tool", rendered)

    def test_scout_has_no_write_tools(self) -> None:
        scope = runner._tool_scope_args(self.agent)
        available = set(_flag_values(scope, "--available-tools")[0].split(","))
        excluded = set(_flag_values(scope, "--excluded-tools")[0].split(","))
        self.assertEqual(available, READ_ONLY_TOOLS)
        self.assertFalse(available & WRITE_TOOLS)
        self.assertTrue(WRITE_TOOLS <= excluded)
        self.assertIn("--no-ask-user", scope)
        # Permission layer: every file write is denied, and so is every command
        # that could change the repo.
        permissions = runner._permission_args(self.agent, None)
        denied = set(_flag_values(permissions, "--deny-tool"))
        self.assertIn("write", denied)
        for mutation in ("shell(git push)", "shell(git commit)", "shell(gh)", "shell(rm)"):
            self.assertIn(mutation, denied)

    def test_context_ceilings_bound_tool_output(self) -> None:
        self.assertEqual(self.agent.context_max_bytes_per_tool, 8000)
        self.assertEqual(self.agent.context_max_bytes, 48000)
        self.assertLess(self.agent.context_max_bytes_per_tool, 20_000)
        self.assertLess(self.agent.context_max_bytes, 512_000)

    def test_profile_declares_the_enforced_output_ceiling(self) -> None:
        # The digest ceiling is not prompt-only: the supervisor's handoff cap is
        # what makes it hard, so pin the two numbers together.
        self.assertEqual(handoff_caps.SUMMARY_LIMIT, DIGEST_MAX_BYTES)
        for path in (AGENT_MD, AGENTS_MD):
            text = path.read_text(encoding="utf-8")
            self.assertIn(str(DIGEST_MAX_BYTES), text, path)
            self.assertIn(str(DIGEST_MAX_LINES), text, path)
        frontmatter = AGENT_MD.read_text(encoding="utf-8").split("---", 2)[1]
        tools_line = next(line for line in frontmatter.splitlines() if line.startswith("tools:"))
        tools = set(json.loads(tools_line.split(":", 1)[1].strip()))
        self.assertEqual(tools, READ_ONLY_TOOLS)

    def test_an_overlong_digest_is_capped_not_delivered(self) -> None:
        result = AgentResult(status="done", summary="finding\n" * (DIGEST_MAX_BYTES // 4))
        with tempfile.TemporaryDirectory() as tmp:
            records = handoff_caps.cap_result(result, tmp)
        self.assertTrue(records)
        self.assertLessEqual(len(result.summary.encode("utf-8")), DIGEST_MAX_BYTES)
        self.assertEqual(records[0]["field"], "summary")


if __name__ == "__main__":
    unittest.main()
