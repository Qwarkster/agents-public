#!/usr/bin/env python3
"""Render before/after PNGs for the dock width control.

Boots the real system/agentsctl/static/index.html in headless Chromium with
only Send work (composer) and Following visible, sets both panels either to
`flex` or to a pinned `50%` by clicking the real width buttons, and captures
the viewport. The pair of images is the visual proof for
test_fixed_50_equals_flex_pair: fixed 50% + fixed 50% must look exactly like
flex + flex, with no wrapped second row and no dock scrollbar.

    python3 system/tests/panel_width_shots.py

Chromium comes from $PANEL_CHROMIUM or the Playwright cache; without a browser
the script skips (exit 0). Output defaults to system/tests/artifacts/.
"""
import glob
import os
import subprocess

import panel_chrome
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
INDEX = os.path.join(ROOT, "system", "agentsctl", "static", "index.html")
OUT = os.path.join(ROOT, "system", "tests", "artifacts")
SIZES = ("1440,900", "1280,720")

SETUP = r"""
<script>
setTimeout(function () {
  Array.prototype.forEach.call(
    document.querySelectorAll("main .panel, main .composer"), function (el) {
      var id = el.dataset ? el.dataset.panel : null;
      if (el.id !== "compose-panel" && id !== "follow") el.style.display = "none";
    });
  document.querySelectorAll('[data-panel-width="compose"] [data-width]')
    .forEach(function (b) { if (b.dataset.width === "%MODE%") b.click(); });
  document.querySelectorAll('[data-panel-width="follow"] [data-width]')
    .forEach(function (b) { if (b.dataset.width === "%MODE%") b.click(); });
}, 300);
</script>
"""


def find_chromium():
    env = os.environ.get("PANEL_CHROMIUM")
    if env and os.path.exists(env):
        return env
    for root in ("~/.cache/ms-playwright", "~/.cache/puppeteer"):
        for name in ("headless_shell", "chrome", "chromium", "chrome-headless-shell"):
            hits = sorted(glob.glob(os.path.join(os.path.expanduser(root), "**", name),
                                    recursive=True))
            if hits:
                return hits[-1]
    from shutil import which
    for name in ("chromium", "chromium-browser", "google-chrome"):
        hit = which(name)
        if hit:
            return hit
    return None


def main():
    browser = find_chromium()
    if not browser:
        print("skip: no headless Chromium found (set PANEL_CHROMIUM)")
        return 0
    os.makedirs(OUT, exist_ok=True)
    source = open(INDEX, encoding="utf-8").read()
    workdir = tempfile.mkdtemp(prefix="panel-shots-")
    pages = {}
    for mode in ("flex", "50"):
        page = os.path.join(workdir, mode + ".html")
        with open(page, "w", encoding="utf-8") as handle:
            handle.write(source.replace("</body>", SETUP.replace("%MODE%", mode)
                                        + "</body>"))
        pages[mode] = page
    for size in SIZES:
        width, height = size.split(",")
        for mode in ("flex", "50"):
            name = os.path.join(OUT, "dock-width-%s-%sx%s.png"
                                % (mode, width, height))
            run = panel_chrome.run(
                browser,
                ["--headless", "--disable-gpu", "--no-sandbox",
                 "--hide-scrollbars", "--window-size=" + size,
                 "--virtual-time-budget=3000",
                 "--screenshot=" + name, "file://" + pages[mode]],
                timeout=120)
            if not os.path.exists(name):
                print("FAIL: no screenshot for %s %s\n%s"
                      % (mode, size, run.stderr[-400:]))
                return 1
            print("%s  %s" % (os.path.relpath(name, ROOT),
                              "flex+flex" if mode == "flex" else "50%+50%"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
