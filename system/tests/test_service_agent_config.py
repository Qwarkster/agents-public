"""The home registry carries no UpstreamService service lane.

`agents.upstream_search` and `external_callers.upstream-app` were deregistered on
2026-11-29 (incident `incident.private-data-in-home-repo-2026-11-29`): home
gets no Upstream production path or credentials, per
`decision.ai-search-smoke-office-only-2026-11-27`. The lane exists only in the
office registry (`AGENTS_ORG_CONFIG=~/.config/agents/org.office.json`), which
replaces the shipped config instead of merging with it.

These tests keep the removal from silently regressing: a re-added lane here
would restore Upstream access and an Upstream-shaped MCP server at home.

Run with:  python3 -m unittest system.tests.test_service_agent_config -v
"""

from __future__ import annotations

import json
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl.config import Org  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]
ORG = REPO_ROOT / "system" / "config" / "org.json"
MCP_CONFIG = REPO_ROOT / "system" / "config" / "upstream_search_mcp.json"
ROUTING = REPO_ROOT / "system" / "config" / "routing.json"
RAW = json.loads(ORG.read_text(encoding="utf-8"))

REMOVED_AGENT = "upstream_search"
REMOVED_CALLER = "upstream-app"
REMOVED_SECRET_ENV = "AGENTS_UPSTREAM_APP_CALLER_SECRET"


class OtSearchRemovedTests(unittest.TestCase):
    def test_agent_is_not_configured(self) -> None:
        self.assertNotIn(REMOVED_AGENT, RAW["agents"])
        self.assertNotIn(REMOVED_AGENT, Org.load(ORG).agents)

    def test_caller_is_not_registered(self) -> None:
        self.assertNotIn(REMOVED_CALLER, RAW["external_callers"])

    def test_mcp_config_file_is_gone(self) -> None:
        self.assertFalse(MCP_CONFIG.exists(), f"{MCP_CONFIG} must not be tracked at home")

    def test_no_caller_uses_the_caller_secret(self) -> None:
        for caller_id, caller in RAW["external_callers"].items():
            self.assertNotEqual(
                REMOVED_SECRET_ENV,
                caller["secret_env"],
                f"{caller_id} would re-open the home Upstream lane",
            )

    def test_secret_env_is_an_env_name_never_a_value(self) -> None:
        for caller_id, caller in RAW["external_callers"].items():
            secret = caller["secret_env"]
            self.assertRegex(
                secret, re.compile(r"^[A-Z][A-Z0-9_]*$"), f"{caller_id}: secret_env must be an env name"
            )

    def test_every_caller_agent_is_configured(self) -> None:
        for caller_id, caller in RAW["external_callers"].items():
            for agent in caller["agents"]:
                self.assertIn(agent, RAW["agents"], f"{caller_id} -> {agent}")

    def test_upstream_app_home_is_triaged_during_office_closure(self) -> None:
        # 2026-12-23 office closure handoff msg_17980365864835d08da: home owns
        # OT-Python triage and merges to nextdev until 2027-01-04 08:00.
        home = RAW["projects"]["upstream-app-home"]
        self.assertEqual(home["repo"], "example-org/UpstreamApp")
        self.assertEqual(home["site"], "home")
        # The tracked path stays the scrubbed placeholder; hosts alias the
        # checkout or supply it through a site-local registry.
        self.assertEqual(home["path"], "../UpstreamApp")
        self.assertEqual(home["lead"], "pm")
        self.assertTrue(home["pr_triage"])
        self.assertNotIn("exclusive_window", home)
        self.assertEqual(home["deploy_branch"], "nextdev")
        self.assertTrue(home["deploy_standing_approval"])
        office = RAW["projects"]["upstream-app"]
        self.assertEqual(office["site"], "office")
        self.assertEqual(office["deploy_branch"], "nextdev")
        self.assertNotIn("deploy_standing_approval", office)
        self.assertEqual(office["lead"], "pm")

    def test_upstream_app_ai_lane_is_untouched(self) -> None:
        caller = RAW["external_callers"]["upstream-app-ai"]
        self.assertEqual(caller["agents"], ["implementer", "generalist"])
        self.assertEqual(caller["projects"], ["upstream-app"])
        self.assertEqual(caller["secret_env"], "UPSTREAM_APP_AI_AGENTS_SECRET")
        self.assertEqual(caller["max_deadline_seconds"], 86400)
        self.assertTrue(caller["enabled"])

    def test_no_project_lists_the_removed_agent_as_contributor(self) -> None:
        for slug, project in RAW["projects"].items():
            self.assertNotIn(REMOVED_AGENT, project.get("contributors", []), slug)

    def test_upstream_lookup_tools_are_not_pre_approved_on_any_lane(self) -> None:
        for name, agent in RAW["agents"].items():
            rules = list(agent.get("allow") or []) + list(agent.get("extra_args") or [])
            self.assertFalse(
                [rule for rule in rules if str(rule).startswith("upstream_lookup")],
                f"{name} pre-approves an upstream_lookup tool at home",
            )

    def test_routing_table_has_no_upstream_search_recipient(self) -> None:
        table = json.loads(ROUTING.read_text(encoding="utf-8"))
        self.assertNotIn(REMOVED_AGENT, table["recipients"])

    def test_org_json_has_no_duplicate_top_level_agent_keys(self) -> None:
        # A repeated JSON key silently keeps the last block, so a re-provisioned
        # identity would mask drift instead of failing loudly.
        duplicates: list[str] = []

        def collect(pairs):
            seen = set()
            for key, _ in pairs:
                if key in seen:
                    duplicates.append(key)
                seen.add(key)
            return dict(pairs)

        json.loads(ORG.read_text(encoding="utf-8"), object_pairs_hook=collect)
        self.assertEqual([], duplicates)


if __name__ == "__main__":
    unittest.main()
