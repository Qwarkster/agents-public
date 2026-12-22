"""Role output contracts: report requests default to a PDF artifact.

Human direction (msg_179597060690147e71c, 2026-11-29): when the requester asks
for a report or information, the deliverable is a PDF artifact rendered with
``creators/recipes/report_pdf``. The rule lives in every active role's
``AGENTS.md`` under ``## Output contract`` and reads the same everywhere, so a
new role cannot ship without the policy or drift into its own wording.

Run with:  python3 -m unittest system.tests.test_role_output_contract -v
"""

from __future__ import annotations

import json
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
AGENTS_DIR = REPO_ROOT / "agents"
ORG = REPO_ROOT / "system" / "config" / "org.json"
HEADING = "## Output contract"
REQUIRED = (
    "creators/recipes/report_pdf",
    'artifact add --tool "WordCraft/PDFCraft"',
    "non-PDF",
)


def active_roles() -> list[str]:
    agents = json.loads(ORG.read_text(encoding="utf-8")).get("agents", {})
    return sorted(
        name
        for name, cfg in agents.items()
        if cfg.get("enabled", True) and (AGENTS_DIR / name / "AGENTS.md").is_file()
    )


class RoleOutputContractTest(unittest.TestCase):
    def test_every_active_role_declares_the_pdf_default(self) -> None:
        roles = active_roles()
        self.assertGreaterEqual(len(roles), 12, roles)
        blocks: dict[str, str] = {}
        for role in roles:
            text = (AGENTS_DIR / role / "AGENTS.md").read_text(encoding="utf-8")
            self.assertIn(HEADING, text, role)
            block = HEADING + text.split(HEADING, 1)[1]
            for needle in REQUIRED:
                self.assertIn(needle, block, role)
            blocks[role] = block
        self.assertEqual(len(set(blocks.values())), 1, blocks)


if __name__ == "__main__":
    unittest.main()
