"""Boot regression for the panel script.

The panel's own unit tests only evaluate extracted "pure" blocks, so a
top-level TDZ error slipped through twice: initDock() ran before
``let panelPollKey``, the script aborted after paint, and every panel stayed
on "loading…" while the 401 banner (which needs a fetch to happen) never
appeared. This test boots the whole inline script in a DOM shim and requires
the first panel requests to actually fire.
"""
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HARNESS = Path(__file__).with_name("panel_boot_harness.mjs")
INDEX = ROOT / "system" / "agentsctl" / "static" / "index.html"


class PanelBootTests(unittest.TestCase):
    def test_script_boots_and_fetches_every_panel(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        proc = subprocess.run(
            [node, str(HARNESS), str(INDEX)],
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(
            proc.returncode, 0,
            "panel boot failed:\n" + (proc.stderr or proc.stdout),
        )
        self.assertIn("BOOT OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
