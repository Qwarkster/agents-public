#!/usr/bin/env python3
"""Deterministic check for the 2026-11-22 stale-dock report.

The human report was: workspace 1 showed no Outbox entry until Outbox was
enabled/disabled on another workspace. Dock layout is client-only state in
``localStorage["agents.dock.v1"]``, so a browser is not needed: this script
seeds the exact stale payload, runs the panel's real ``loadDock()`` in node
against a fake localStorage, and reports what the panel would render.

It also checks the served markup for the tab strip: the four workspace icons
must stay plain switches, with no per-tab ``+`` add-panel badge (panels are
pulled in from the other workspaces, never pushed from the active one).

Run it against a checkout, or straight against the panel on :8787::

    python3 system/tests/dock_stale_repro.py                     # fixed: exit 0
    python3 system/tests/dock_stale_repro.py --url http://127.0.0.1:8787/
    python3 system/tests/dock_stale_repro.py --html /tmp/main-index.html

Exit codes: 0 = layout heals and the tab strip has no ``+`` badge; 1 = the
stale layout reproduces (or a tab still carries an add badge); 2 = could not
run the check.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import re
import shutil
import subprocess
import sys
import urllib.parse
import urllib.request

HERE = pathlib.Path(__file__).resolve().parent
DEFAULT_HTML = HERE.parent / "agentsctl" / "static" / "index.html"

# Pre-rev-2 payload: Outbox is placed on w2 and hidden on w2 *and* w1 (the
# orphan flag: placement is a single home, so w1 owning no outbox cannot hide
# it). History is legitimately hidden on its own home w4.
STALE_PAYLOAD = {
    "rev": 1,
    "workspace": "w1",
    "placement": {
        "agents": "w4", "queue": "w3", "backlog": "w3", "active": "w1",
        "inbox": "w1", "outbox": "w2", "artifacts": "w2", "projects": "w2",
        "metrics": "w3", "history": "w4", "compose": "w1",
    },
    "hiddenWs": {"w1": {"outbox": True}, "w2": {"outbox": True},
                 "w4": {"history": True}},
}

PROBE = r"""
loadDock();
const stored = JSON.parse(localStorage.getItem("agents.dock.v1"));
const panel = document.querySelector("#outbox-panel");
console.log(JSON.stringify({
  home: panelWorkspace("outbox"),
  visibleOnW1: panelVisible(dock.hiddenWs.w1, "outbox", "w1"),
  w1Hidden: hiddenAnywhere("outbox"),
  keptHistoryHide: !!(dock.hiddenWs.w4 || {}).history,
  storedW1: (stored.hiddenWs || {}).w1 || {},
  storedW2: (stored.hiddenWs || {}).w2 || {},
  storedRev: stored.rev,
  persisted: JSON.parse(localStorage.getItem("agents.dock.v1")).rev,
  panelHiddenClass: panel ? panel.classList.contains("hidden-panel") : null,
}));
"""


def load_markup(args: argparse.Namespace) -> tuple[str, str]:
    if args.url:
        # A local :8787 panel must never go through the environment's outbound
        # proxy, which answers loopback requests with 502.
        host = urllib.parse.urlsplit(args.url).hostname or ""
        if host in ("localhost", "127.0.0.1", "::1"):
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        else:
            opener = urllib.request.build_opener()
        with opener.open(args.url, timeout=10) as resp:
            return resp.read().decode("utf-8", "replace"), args.url
    path = pathlib.Path(args.html)
    return path.read_text(encoding="utf-8"), str(path)


def run_dock(html: str, node: str) -> dict:
    start = html.index("const PANELS =")
    end = html.index("// --8<-- end dock-state", start)
    prelude = (
        "const __store = {};\n"
        "const localStorage = { getItem: (k) => (k in __store ? __store[k] : null),"
        " setItem: (k, v) => { __store[k] = String(v); } };\n"
        "const dockOrder = () => dock.order.concat(['compose']);\n"
        "globalThis.document = { querySelector: () => null };\n"
    )
    seed = json.dumps({"agents.dock.v1": json.dumps(STALE_PAYLOAD)})
    js = (prelude
          + "const __seed = %s;\n" % seed
          + "Object.keys(__seed).forEach((k) => localStorage.setItem(k, __seed[k]));\n"
          + html[start:end] + "\n" + PROBE)
    out = subprocess.run([node, "-e", js], capture_output=True, text=True, timeout=30)
    if out.returncode != 0:
        raise RuntimeError(out.stderr.strip() or "node exited %d" % out.returncode)
    return json.loads(out.stdout)


def tab_badges(html: str) -> dict:
    header = html[html.index("<header>"):html.index("</header>")]
    return {
        "workspace_tabs": sorted(set(re.findall(r'data-workspace="(w\d)"', header))),
        "add_badges": len(re.findall(r'class="ws-add"', header)),
        "menu_triggers": len(re.findall(r'aria-haspopup="menu"', header)),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--html", default=str(DEFAULT_HTML),
                        help="index.html to check (default: this checkout)")
    source.add_argument("--url", help="fetch index.html from a running panel")
    args = parser.parse_args()

    node = shutil.which("node")
    if not node:
        print("SKIP: node is required to exercise the dock load path", file=sys.stderr)
        return 2
    try:
        html, origin = load_markup(args)
    except (OSError, ValueError) as exc:
        print("ERROR: cannot read index.html: %s" % exc, file=sys.stderr)
        return 2

    missing = [marker for marker in ("const PANELS =", "// --8<-- end dock-state",
                                     "<header>", "</header>")
               if marker not in html]
    if missing:
        print("ERROR: %s is not a panel page (missing %s)" % (origin, missing),
              file=sys.stderr)
        return 2

    try:
        dock = run_dock(html, node)
    except (ValueError, RuntimeError) as exc:
        print("ERROR: dock probe failed: %s" % exc, file=sys.stderr)
        return 2

    badges = tab_badges(html)
    checks = {
        "outbox_back_on_w1": dock["home"] == "w1",
        "outbox_visible_on_w1": dock["visibleOnW1"] is True,
        "outbox_not_hidden_anywhere": not dock["w1Hidden"],
        "orphan_w1_hide_dropped": dock["storedW1"] == {},
        "stale_w2_hide_dropped": dock["storedW2"] == {},
        "own_w4_history_hide_kept": dock["keptHistoryHide"] is True,
        "payload_bumped_to_rev2": dock["storedRev"] == 2 and dock["persisted"] == 2,
        "tab_strip_has_no_add_badge": (badges["workspace_tabs"] == ["w1", "w2", "w3", "w4"]
                                       and badges["add_badges"] == 0
                                       and badges["menu_triggers"] == 0),
    }
    healed = all(checks.values())

    print("source: %s" % origin)
    print("stale payload: %s" % json.dumps(STALE_PAYLOAD, sort_keys=True))
    print("after loadDock(): %s" % json.dumps(dock, sort_keys=True))
    print("tab badges: %s" % json.dumps(badges, sort_keys=True))
    for name, ok in checks.items():
        print("%s %s" % ("PASS" if ok else "FAIL", name))
    print(json.dumps({"ok": healed, "checks": checks}, sort_keys=True))
    if not healed:
        print("\nSTALE LAYOUT REPRODUCED: at least one check failed. "
              "On pre-fix pages this is the expected repro; after the fix all "
              "checks must pass.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
