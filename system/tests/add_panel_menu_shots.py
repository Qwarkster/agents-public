#!/usr/bin/env python3
"""Render the Add Panel menu evidence PNGs (2026-11-29 human report).

Boots the real system/agentsctl/static/index.html in headless Chromium over a
realistic 14-panel dock (one container per workspace, Logs left unboxed as the
default seed does) and captures, at 1440x900 and 1280x720:

  add-panel-menu-closed-<size>.png  the header as served, menu closed
  add-panel-menu-open-<size>.png    the menu open: only panels NOT painted on
                                    workspace 1 are offered, and no panel chip
                                    stands outside the menu

    python3 system/tests/add_panel_menu_shots.py

Chromium comes from $PANEL_CHROMIUM or the Playwright cache; without a browser
the script skips (exit 0). Output defaults to system/tests/artifacts/.
"""
import glob
import json
import os
import shutil
import subprocess

import panel_chrome
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
INDEX = os.path.join(ROOT, "system", "agentsctl", "static", "index.html")
OUT = os.path.join(ROOT, "system", "tests", "artifacts")
SIZES = ("1440,900", "1280,720")

PANELS = ["follow", "result", "agents", "queue", "backlog", "active", "inbox",
          "outbox", "artifacts", "prs", "projects", "metrics", "history",
          "logs"]
BOXES = {
    # Logs stays unboxed like the default seed, so it is an Add Panel chip -
    # the human's "Logs sits outside the menu" case.
    "box1": ("w1", ["follow", "result", "active", "inbox", "outbox"]),
    "box2": ("w2", ["artifacts", "prs", "projects"]),
    "box3": ("w3", ["queue", "backlog", "metrics"]),
    "box4": ("w4", ["agents", "history"]),
}


def payload():
    placement = {"compose": "w1"}
    parent = {}
    for box, (ws, members) in BOXES.items():
        for panel in members:
            placement[panel] = ws
            parent[panel] = box
    placement["logs"] = "w1"
    return {"rev": 8, "workspace": "w1", "order": PANELS, "composeAt": 0,
            "placement": placement, "boxes": sorted(BOXES),
            "boxPlacement": {box: ws for box, (ws, _) in BOXES.items()},
            "boxAt": {box: 0 for box in BOXES}, "boxParent": parent,
            "logsSeen": True,
            "hiddenWs": {"w1": {}, "w2": {}, "w3": {}, "w4": {}}}


SEED = ("<script>\ntry { localStorage.setItem('agents.dock.v1', %s); }"
        " catch (e) {}\n</script>\n</head>"
        % json.dumps(json.dumps(payload())))

OPEN = r"""
<script>
setTimeout(function () { document.querySelector("#dock-add-panel").click(); }, 400);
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
    browser = find_chromium()
    if not browser:
        print("skip: no headless Chromium found (set PANEL_CHROMIUM)")
        return 0
    os.makedirs(OUT, exist_ok=True)
    source = open(INDEX, encoding="utf-8").read().replace("</head>", SEED)
    workdir = tempfile.mkdtemp(prefix="add-panel-shots-")
    try:
        pages = {}
        for state, extra in (("closed", ""), ("open", OPEN)):
            page = os.path.join(workdir, state + ".html")
            with open(page, "w", encoding="utf-8") as handle:
                handle.write(source.replace("</body>", extra + "</body>"))
            pages[state] = page
        for size in SIZES:
            width, height = size.split(",")
            for state in ("closed", "open"):
                name = os.path.join(OUT, "add-panel-menu-%s-%sx%s.png"
                                    % (state, width, height))
                run = panel_chrome.run(
                    browser,
                    ["--headless", "--disable-gpu", "--no-sandbox",
                     "--hide-scrollbars", "--window-size=" + size,
                     "--virtual-time-budget=3000",
                     "--screenshot=" + name, "file://" + pages[state]],
                    timeout=120)
                if not os.path.exists(name):
                    print("FAIL: no screenshot for %s %s\n%s"
                          % (state, size, run.stderr[-400:]))
                    return 1
                print("%s  %s" % (os.path.relpath(name, ROOT), state))
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
