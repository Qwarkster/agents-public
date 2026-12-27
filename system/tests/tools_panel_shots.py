#!/usr/bin/env python3
"""Render the Tools inventory panel evidence PNGs.

Boots the real system/agentsctl/static/index.html in headless Chromium with
the read-only /api/tools payload stubbed from the checked-in role index,
capability sheets and recipe catalog, and captures:

  add-panel-menu-tools-1440x900.png   fresh Add Panel menu offers "Tools"
  tools-inventory-1440x900.png        Tools on workspace 4 beside Agents/History
  tools-inventory-1280x720.png        the same at 1280x720
  tools-recipes-1440x900.png          scrolled to the tool-recipe catalog
  tools-mobile-600x900.png            the 600px swipe page for Tools

    python3 system/tests/tools_panel_shots.py

Chromium comes from $PANEL_CHROMIUM or the Playwright cache; without a browser
the script skips (exit 0). Output defaults to system/tests/artifacts/.
"""
import json
import sys
import tempfile
from pathlib import Path

import panel_chrome

ROOT = Path(__file__).resolve().parents[2]
INDEX = ROOT / "system" / "agentsctl" / "static" / "index.html"
OUT = ROOT / "system" / "tests" / "artifacts"
SIZES = ("1440,900", "1280,720")

sys.path.insert(0, str(ROOT / "system"))
from agentsctl import tools_inventory  # noqa: E402

PANELS = ["follow", "result", "agents", "queue", "backlog", "active", "inbox",
          "outbox", "artifacts", "prs", "projects", "metrics", "history",
          "logs", "notes", "providers", "tools", "project-services"]


def _fetch_stub() -> str:
    payload = tools_inventory.inventory_payload(ROOT)
    data = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    return r"""
window.fetch = function (url) {
  var path = String(url || "");
  function reply(body) {
    return Promise.resolve(new Response(JSON.stringify(body), {
      status: 200, headers: { "Content-Type": "application/json" } }));
  }
  if (path.indexOf("/api/tools") >= 0) {
    return reply(__TOOLS__);
  }
  return reply({});
};
""".replace("__TOOLS__", data)


def _seed() -> str:
    payload = {
        "rev": 8, "workspace": "w4", "order": PANELS, "composeAt": 0,
        "placement": {"agents": "w4", "history": "w4", "tools": "w4"},
        "boxes": ["box4"], "boxPlacement": {"box4": "w4"},
        "boxWidth": {"box4": "flex"}, "boxAt": {"box4": 0},
        "boxParent": {"agents": "box4", "history": "box4", "tools": "box4"},
        "toolsSeen": True, "logsSeen": True,
        "hiddenWs": {"w1": {}, "w2": {}, "w3": {}, "w4": {}},
    }
    return ("<script>\ntry { localStorage.setItem('agents.dock.v1', %s); }"
            " catch (e) {}\n</script>\n"
            % json.dumps(json.dumps(payload)))


def _write(workdir: Path, name: str, probe: str, seed: str) -> Path:
    source = INDEX.read_text(encoding="utf-8")
    source = source.replace("</head>", seed + "<script>\n" + _fetch_stub() +
                            "\n</script>\n</head>")
    if probe:
        source = source.replace("</body>", "<script>\n" + probe + "\n</script>\n</body>")
    path = workdir / name
    path.write_text(source, encoding="utf-8")
    return path


def main() -> int:
    browser = panel_chrome.find_chromium()
    if not browser:
        print("skip: no headless Chromium found (set PANEL_CHROMIUM)")
        return 0
    OUT.mkdir(parents=True, exist_ok=True)
    seed = _seed()
    open_menu = "document.querySelector('#dock-add-panel').click();"
    scroll_recipes = (
        "var el=document.querySelector('[data-tools-block=\"tools\"]');"
        " if (el) el.scrollIntoView({block:'start'});")
    mobile_probe = (
        "var t=document.querySelector('#mobile-tabs [data-mobile-tab=\"tools\"]');"
        " if (t) t.click();")
    pages = {
        "menu": (open_menu, ""),
        "inventory": ("", seed),
        "recipes": (scroll_recipes, seed),
        "mobile": (mobile_probe, ""),
    }
    with tempfile.TemporaryDirectory(prefix="tools-panel-shots-") as tmp:
        workdir = Path(tmp)
        for key, (probe, seed_js) in pages.items():
            pages[key] = _write(workdir, key + ".html", probe, seed_js)
        shots = [
            ("add-panel-menu-tools-1440x900.png", "1440,900", pages["menu"]),
            ("tools-inventory-1440x900.png", "1440,900", pages["inventory"]),
            ("tools-inventory-1280x720.png", "1280,720", pages["inventory"]),
            ("tools-recipes-1440x900.png", "1440,900", pages["recipes"]),
            ("tools-mobile-600x900.png", "600,900", pages["mobile"]),
        ]
        for filename, size, page in shots:
            target = OUT / filename
            if target.exists():
                target.unlink()
            run = panel_chrome.run(
                browser,
                ["--headless", "--no-sandbox", "--disable-gpu", "--hide-scrollbars",
                 "--window-size=" + size, "--screenshot=" + str(target),
                 "file://" + str(page)],
                timeout=120,
            )
            if not target.exists():
                print("FAIL: no screenshot for %s\n%s" % (filename, run.stderr[-400:]))
                return 1
            print("%s  %s" % (target.relative_to(ROOT), size))
    return 0


if __name__ == "__main__":
    sys.exit(main())
