#!/usr/bin/env python3
"""Render the Send-work panel in a short dock cell and report its geometry.

Boots a copy of system/agentsctl/static/index.html (or --source, so the
pre-change file can be captured for before/after evidence) in headless
Chromium with only the composer visible, clamps it to a short panel, and
captures dark, light (token override) and narrow (~360px) shots. Each run
also dumps the panel, textarea and Send-button rectangles so a clipped
control or a horizontal scrollbar fails loudly.

    python3 system/tests/compose_compact_shots.py --prefix compact
    git show HEAD:system/agentsctl/static/index.html > /tmp/before.html
    python3 system/tests/compose_compact_shots.py --source /tmp/before.html \
        --prefix compact-before

Chromium comes from $PANEL_CHROMIUM or the Playwright cache; without a browser
the script skips (exit 0). Output defaults to system/tests/artifacts/.
"""
import argparse
import glob
import json
import os
import re
import shutil
import subprocess

import panel_chrome
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
INDEX = os.path.join(ROOT, "system", "agentsctl", "static", "index.html")
OUT = os.path.join(ROOT, "system", "tests", "artifacts")

# Shots: name, window size, panel width, panel height, light tokens.
SHOTS = (
    ("short-600-dark", "600,420", "600px", "300px", False),
    ("short-600-light", "600,420", "600px", "300px", True),
    ("narrow-360-dark", "360,560", "100%", "380px", False),
    ("wide-1440-dark", "1440,900", "650px", "406px", False),
)

LIGHT = """
<style>
:root { --bg:#f6f8fa; --panel:#ffffff; --panel-2:#eef2f6; --line:#d0d7de;
        --fg:#1f2328; --dim:#57606a; --accent:#0969da; --ok:#1a7f37;
        --warn:#9a6700; --bad:#cf222e; --review:#8250df; }
body, input, textarea, select, button { background-color: var(--bg); }
header { background: rgba(246,248,250,.95); }
.composer input, .composer textarea, .select-ctl { background: var(--panel) !important; }
#clock { background: var(--panel-2); }
</style>
"""

SETUP = r"""
<script>
setTimeout(function () {
  Array.prototype.forEach.call(
    document.querySelectorAll("main .panel, main .composer"), function (el) {
      if (el.id !== "compose-panel") el.style.display = "none";
    });
  var c = document.querySelector("#compose-panel");
  c.style.cssText += "flex:0 0 auto !important;align-self:flex-start !important;" +
    "width:%W% !important;max-width:%W% !important;height:%H% !important;" +
    "max-height:%H% !important;";
  setTimeout(function () {
    var send = c.querySelector('form button[type="submit"]');
    var ta = c.querySelector('textarea[name="body"]');
    var picks = c.querySelector('.compose-picks');
    var cr = c.getBoundingClientRect(), sr = send.getBoundingClientRect();
    var tr = ta.getBoundingClientRect();
    var m = {
      panelW: Math.round(cr.width), clientW: c.clientWidth, scrollW: c.scrollWidth,
      panelH: Math.round(cr.height), clientH: c.clientHeight, scrollH: c.scrollHeight,
      hscroll: c.scrollWidth > c.clientWidth + 1,
      pageHscroll: document.documentElement.scrollWidth > window.innerWidth + 1,
      sendOnBodyRow: Math.abs(sr.top - tr.top) < 8,
      sendInPanel: sr.top >= cr.top - 1 && sr.bottom <= cr.bottom + 1,
      sendRightInside: sr.right <= cr.right + 1,
      textareaH: Math.round(tr.height),
      picksH: picks ? Math.round(picks.getBoundingClientRect().height) : null
    };
    var out = document.createElement("div");
    out.id = "shot-metrics";
    out.textContent = JSON.stringify(m);
    document.body.appendChild(out);
  }, 400);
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
    for name in ("chromium", "chromium-browser", "google-chrome"):
        hit = shutil.which(name)
        if hit:
            return hit
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", default=INDEX, help="index.html to render")
    ap.add_argument("--prefix", default="compact", help="output filename prefix")
    args = ap.parse_args()

    browser = find_chromium()
    if not browser:
        print("skip: no headless Chromium found (set PANEL_CHROMIUM)")
        return 0
    os.makedirs(OUT, exist_ok=True)
    source = open(args.source, encoding="utf-8").read()
    workdir = tempfile.mkdtemp(prefix="compose-shots-")
    failed = False
    for name, size, width, height, light in SHOTS:
        page = os.path.join(workdir, name + ".html")
        setup = SETUP.replace("%W%", width).replace("%H%", height)
        html = source.replace("</body>", (LIGHT if light else "") + setup + "</body>")
        with open(page, "w", encoding="utf-8") as handle:
            handle.write(html)
        png = os.path.join(OUT, "%s-%s.png" % (args.prefix, name))
        common = ["--headless", "--disable-gpu", "--no-sandbox",
                  "--hide-scrollbars", "--window-size=" + size,
                  "--virtual-time-budget=3000"]
        run = panel_chrome.run(browser, common + ["--screenshot=" + png,
                                                  "file://" + page], timeout=120)
        if not os.path.exists(png):
            print("FAIL: no screenshot for %s\n%s" % (name, run.stderr[-400:]))
            return 1
        dom = panel_chrome.run(browser, common + ["--dump-dom", "file://" + page],
                               timeout=120).stdout
        found = re.search(r'id="shot-metrics">(\{.*?\})</div>', dom)
        metrics = json.loads(found.group(1)) if found else {}
        bad = [k for k in ("hscroll", "pageHscroll") if metrics.get(k)]
        if not metrics.get("sendInPanel", True):
            bad.append("sendClipped")
        if not metrics.get("sendRightInside", True):
            bad.append("sendOverflow")
        if metrics.get("textareaH", 0) < 60:
            bad.append("textareaTooShort")
        print("%s  %s  %s" % (os.path.relpath(png, ROOT),
                              json.dumps(metrics, sort_keys=True),
                              "FAIL " + ",".join(bad) if bad else "ok"))
        failed = failed or bool(bad)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
