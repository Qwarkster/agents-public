"""Rendering and routing tests for the split panel assets (Track 4).

The legacy single-file ``static/index.html`` stays in the tree until ops Track 4
D2 retires it. These tests prove the split assets under ``static/panel/``
reassemble to the exact legacy markup/CSS/script (no behaviour change), boot as
separate classic scripts, and are selected only through the default-off
``AGENTS_PANEL_STATIC_V2`` router flag. Asset line counts are reported and
warned when over the advisory 3,000-line refactor trigger, never enforced: do
not compact or re-route code to stay under it.

Run with:  python3 -m unittest system.tests.test_panel_split -v
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import panel_router  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "system" / "agentsctl" / "static"
LEGACY_INDEX = STATIC / "index.html"
PANEL_DIR = STATIC / "panel"
SHELL = PANEL_DIR / "index.html"
HARNESS = Path(__file__).with_name("panel_split_boot_harness.mjs")
NODE = shutil.which("node")
ADVISORY_LINE_LIMIT = 3000
JS_ORDER = [
    "panel-core.js",
    "panel-dock.js",
    "panel-queue.js",
    "panel-history.js",
    "panel-views.js",
    "panel-send-project.js",
    "panel-notes-mobile.js",
    "panel-routines.js",
    "panel-links.js",
]


class PanelSplitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.legacy = LEGACY_INDEX.read_text(encoding="utf-8")
        self.shell = SHELL.read_text(encoding="utf-8")

    def test_split_asset_sizes_are_reported(self) -> None:
        # 3,000 lines is an advisory refactor trigger, not a failing cap:
        # crossing it opens one later refactor task; do not compact or re-route
        # code to stay under. Always passes; prints a WARN line when over.
        files = sorted(p for p in PANEL_DIR.iterdir() if p.is_file())
        self.assertTrue(files)
        for path in files:
            lines = len(path.read_text(encoding="utf-8").splitlines())
            print(f"panel asset {path.name}: {lines} lines")
            if lines > ADVISORY_LINE_LIMIT:
                print(f"WARN: {path.name} over {ADVISORY_LINE_LIMIT} lines ({lines})")

    def test_legacy_index_is_still_present_for_d2_retirement(self) -> None:
        # Retirement is ops Track 4 D2, not this slice: the old shell remains
        # the legacy branch of the router flag.
        self.assertIn("<script>", self.legacy)
        self.assertIn("<style>", self.legacy)

    def test_split_assets_reassemble_the_legacy_panel_exactly(self) -> None:
        # Slice by markup markers, not fixed line numbers: any CSS/JS edit
        # shifts the lines and would fail the guard for the wrong reason.
        style = self.legacy[self.legacy.index("<style>\n") + len("<style>\n"):
                            self.legacy.index("</style>")]
        body = self.legacy[self.legacy.index("</head>") + len("</head>"):
                           self.legacy.index("\n<script>") + 1]
        script = self.legacy[self.legacy.index("<script>\n") + len("<script>\n"):
                             self.legacy.rindex("</script>")]
        self.assertEqual((PANEL_DIR / "panel.css").read_text(encoding="utf-8"), style)
        self.assertEqual(
            "".join((PANEL_DIR / name).read_text(encoding="utf-8") for name in JS_ORDER),
            script,
        )
        body_start = self.shell.index("</head>") + len("</head>")
        body_end = self.shell.index("\n<script ", body_start)
        self.assertEqual(self.shell[body_start:body_end] + "\n", body)

    def test_shell_loads_all_split_assets_in_order_without_external_urls(self) -> None:
        self.assertIn('<link rel="stylesheet" href="/static/panel/panel.css">', self.shell)
        srcs = re.findall(r'<script src="([^"]+)"\s*></script>', self.shell)
        self.assertEqual(srcs, [f"/static/panel/{name}" for name in JS_ORDER])
        self.assertEqual(sorted(panel_router.asset_names()),
                         sorted(["panel.css", *JS_ORDER]))
        for name in panel_router.asset_names():
            self.assertTrue((PANEL_DIR / name).is_file(), name)
        external = re.findall(r'(?:src|href)="(?:https?:)?//[^"]+"', self.shell)
        self.assertEqual(external, [])

    def test_split_scripts_boot_as_separate_classic_scripts(self) -> None:
        if not NODE:
            self.skipTest("node is not installed")
        proc = subprocess.run(
            [NODE, str(HARNESS), str(SHELL)],
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(proc.returncode, 0,
                         "split panel boot failed:\n" + (proc.stderr or proc.stdout))
        self.assertIn("BOOT OK", proc.stdout)

    def test_split_shell_boots_with_a_seeded_project_dashboard(self) -> None:
        if not NODE:
            self.skipTest("node is not installed")
        import json
        seed = json.dumps({
            "rev": 8, "workspace": "w1",
            "order": ["projects", "project-dash:agents"],
            "placement": {"projects": "w1", "project-dash:agents": "w1"},
            "boxes": ["box1"],
            "boxPlacement": {"box1": "w1"},
            "boxParent": {"projects": "box1", "project-dash:agents": "box1"},
            "hidden": {"projects": True},
            "hiddenWs": {"w1": {"projects": True}, "w2": {}, "w3": {}, "w4": {}},
        })
        proc = subprocess.run(
            [NODE, str(HARNESS), str(SHELL), seed],
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(proc.returncode, 0,
                         "seeded split boot failed:\n" + (proc.stderr or proc.stdout))
        self.assertIn("BOOT OK", proc.stdout)

    def test_split_shell_boots_with_a_payload_holding_only_the_retired_projects_panel(self) -> None:
        if not NODE:
            self.skipTest("node is not installed")
        import json
        seed = json.dumps({
            "rev": 8, "workspace": "w1", "selected": "projects",
            "order": ["projects"],
            "placement": {"projects": "w1"},
            "boxes": ["box1"],
            "boxPlacement": {"box1": "w1"},
            "boxParent": {"projects": "box1"},
            "hidden": {"projects": True},
            "hiddenWs": {"w1": {"projects": True}, "w2": {}, "w3": {}, "w4": {}},
        })
        proc = subprocess.run(
            [NODE, str(HARNESS), str(SHELL), seed],
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(proc.returncode, 0,
                         "retired-projects split boot failed:\n" + (proc.stderr or proc.stdout))
        self.assertIn("BOOT OK", proc.stdout)

    def test_router_flag_defaults_off_to_the_legacy_branch(self) -> None:
        self.assertEqual(panel_router.flag_mode({}), panel_router.MODE_OFF)
        self.assertFalse(panel_router.uses_split_assets({}))
        self.assertTrue(panel_router.legacy_reachable({}))
        self.assertEqual(panel_router.flag_mode({panel_router.ENV_FLAG: "on"}),
                         panel_router.MODE_ON)
        self.assertTrue(panel_router.uses_split_assets({panel_router.ENV_FLAG: "on"}))
        self.assertFalse(panel_router.legacy_reachable({panel_router.ENV_FLAG: "on"}))
        self.assertEqual(panel_router.flag_mode({panel_router.ENV_FLAG: "bogus"}),
                         panel_router.MODE_OFF)

    def test_router_only_serves_whitelisted_assets(self) -> None:
        for name in panel_router.asset_names():
            self.assertIsNotNone(panel_router.asset_path(name), name)
        for bad in ("index.html", "../index.html", "panel.css/../index.html",
                    "missing.js", ""):
            self.assertIsNone(panel_router.asset_path(bad), bad)
        self.assertEqual(panel_router.content_type("panel.css"),
                         "text/css; charset=utf-8")
        self.assertEqual(panel_router.content_type("panel-core.js"),
                         "text/javascript; charset=utf-8")
        with mock.patch.object(panel_router, "PANEL_DIR", Path("/nonexistent-panel")):
            self.assertIsNone(panel_router.asset_path("panel.css"))

    def test_shell_html_injects_the_build_stamp_like_the_legacy_shell(self) -> None:
        stamped = panel_router.shell_html("abc1234")
        self.assertIn('<meta name="agents-build" content="abc1234">', stamped)
        self.assertEqual(stamped.count("</head>"), 1)
        self.assertNotIn('name="agents-build"', panel_router.shell_html(""))
        self.assertEqual(panel_router.shell_html("abc1234"), stamped)


if __name__ == "__main__":
    unittest.main()
