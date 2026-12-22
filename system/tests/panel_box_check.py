#!/usr/bin/env python3
"""Headless check for the box-only dock (2026-11-28).

A panel paints only as a member of a layout container, header chips are drag
sources, and a drop outside every container changes nothing. This boots the
real system/agentsctl/static/index.html in headless Chromium and asserts:

  a. a header chip dragged into a container appears in it (membership stored,
     the panel painted, the stored workspace follows the container),
  b. a chip released on the page background or the header leaves the dock
     payload byte-identical, paints no panel and leaves no preview behind,
  c. a hand-written config with standalone panels plus one container renders
     only the container (the standalone panels are not painted, and their
     chips are the way back),
  d. seeding the stored payload captured after (a) reproduces that layout
     exactly (post-drop order == painted order == stored order == reloaded),
  e. at 390x844 and 900x700 the mobile deck is the whole panel set: the tab
     strip lists every panel once in dock order (Send work at its own slot),
     a box paints no chrome and no slide, exactly one panel is in the viewport
     for the selected tab, a tab click lands on that panel alone, saves it by
     id and the document never scrolls horizontally,
  f. a box drag paints no slot between boxes and does not resize anything: it
     shows the insertion end state under the pointer (drag-to-insert with live
     reflow, never a swap), the release persists that order and it survives a
     reload; dropping a sibling where it already sits is a no-op rather than a
     swap,
  g. a pointer click on a header add chip (off-workspace pull tab or restore
     chip) places no panel and writes no dock state; only the drop does,
  h. every painted box, default or loaded from a saved layout, has an enabled
     close control: closing a populated box unboxes its members into the
     Add Panel menu instead of refusing, and the closed box stays closed after a
     reload.

Chromium comes from $PANEL_CHROMIUM or the Playwright cache; without a browser
the check skips (exit 0) instead of failing a host that has none.

    python3 system/tests/panel_box_check.py
"""
import glob
import html as htmllib
import json
import os
import re
import subprocess

import panel_chrome
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
INDEX = os.environ.get("PANEL_INDEX") or os.path.join(
    ROOT, "system", "agentsctl", "static", "index.html")


def find_browser():
    explicit = os.environ.get("PANEL_CHROMIUM")
    if explicit and os.path.exists(explicit):
        return explicit
    cache = os.path.expanduser("~/.cache/ms-playwright")
    for path in sorted(glob.glob(os.path.join(cache, "chromium*", "chrome-linux",
                                              "headless_shell"))):
        if os.path.exists(path):
            return path
    for name in ("chromium", "chromium-browser", "google-chrome"):
        for base in os.environ.get("PATH", "").split(os.pathsep):
            if base and os.path.exists(os.path.join(base, name)):
                return os.path.join(base, name)
    return None


HELPERS = r"""
  var errors = [];
  function dockRaw() { return localStorage.getItem("agents.dock.v1"); }
  function dockState() { try { return JSON.parse(dockRaw() || "{}"); }
                         catch (e) { return {}; } }
  function ev(type, dt) { return new DragEvent(type,
      { bubbles: true, cancelable: true, dataTransfer: dt }); }
  function dragStart(el) { var dt = new DataTransfer();
      el.dispatchEvent(ev("dragstart", dt)); return dt; }
  function dragEnd(el, dt) { el.dispatchEvent(ev("dragend", dt)); }
  function hover(el, dt) { el.dispatchEvent(ev("dragover", dt)); }
  function release(el, dt) { el.dispatchEvent(ev("drop", dt)); }
  function shown(el) {
    if (!el) return false;
    var cs = getComputedStyle(el);
    var r = el.getBoundingClientRect();
    return cs.display !== "none" && cs.visibility !== "hidden" &&
           r.width > 1 && r.height > 1;
  }
  function painted() {
    return Array.prototype.slice.call(document.querySelectorAll("#left .panel"))
      .filter(function (el) { return shown(el) && !el.classList.contains("box"); })
      .map(function (el) { return el.dataset.panel || el.dataset.dock; });
  }
  function panelNode(id) {
    return document.querySelector('.panel[data-panel="' + id + '"]');
  }
  // Header chips carry data-panel too, so a bare attribute query would name a
  // chip instead of the section it points at.
  // Send work is the one non-panel section: it keeps its own dock slot and is
  // not a standalone *panel*, so it is never counted here.
  function standalone() {
    return painted().filter(function (id) {
      if (id === "compose") return false;
      var el = panelNode(id);
      return el && !el.closest(".box");
    });
  }
"""

PROBE_DRAG = HELPERS + r"""
setTimeout(function () {
  var out = {errors: errors};
  try {
    var box = document.querySelector('#left .box[data-panel="box1"]');
    var body = box.querySelector(".box-body");
    var chip = document.querySelector('#dock-hidden [data-show="logs"]') ||
               document.querySelector('#dock-pull [data-panel="logs"]');
    out.chipFound = !!chip;
    out.paintedBefore = painted();
    // (g) A pointer click on an add chip places nothing: neither the
    // off-workspace pull tab nor the restore chip may add a panel. Only the
    // drop inside a box (below) writes membership.
    var pullChip0 = document.querySelector('#dock-pull [data-panel="artifacts"]');
    out.pullChip0 = !!pullChip0;
    var rawBeforeClicks = dockRaw();
    var boxesBeforeClicks = (dockState().boxes || []).length;
    if (pullChip0) pullChip0.click();
    chip.click();
    out.clickAdd = {
      same: dockRaw() === rawBeforeClicks,
      boxesSame: (dockState().boxes || []).length === boxesBeforeClicks,
      paintedSame: painted().join() === out.paintedBefore.join(),
      logsUnpainted: !shown(panelNode("logs")),
      artifactsUnpainted: !shown(panelNode("artifacts")),
      restoreStillChip: !!document.querySelector(
        '#dock-hidden [data-show="logs"], #dock-pull [data-panel="logs"]'),
    };
    var dt = dragStart(chip);
    hover(body, dt);
    release(body, dt);
    dragEnd(chip, dt);
    var state = dockState();
    var logs = panelNode("logs");
    out.a = {
      parent: state.boxParent && state.boxParent.logs,
      placement: state.placement && state.placement.logs,
      boxWorkspace: state.boxPlacement && state.boxPlacement.box1,
      painted: !!logs && shown(logs),
      inBody: !!body.querySelector('.panel[data-panel="logs"]'),
      after: painted(),
      storedOrder: state.order ? state.order.indexOf("logs") : -1,
    };
    // (b) every drop outside a container is a no-op.
    var pull = document.querySelector('#dock-pull [data-panel="artifacts"]');
    out.pullChip = !!pull;
    out.b = {};
    [["header", document.querySelector("header")],
     ["background", document.body]].forEach(function (pair) {
      var snapshot = dockRaw();
      var d2 = dragStart(pull);
      hover(pair[1], d2);
      release(pair[1], d2);
      dragEnd(pull, d2);
      var art = panelNode("artifacts");
      out.b[pair[0]] = {
        same: dockRaw() === snapshot,
        hidden: !!art && !shown(art),
        leftover: document.querySelectorAll(
          ".panel.dragging, .panel.drop-before, .panel.drop-after, .dock-gap.on").length,
      };
    });
    out.raw = dockRaw();
    out.paintedAfter = painted();
  } catch (e) { out.errors.push(String(e && e.stack || e)); }
  var pre = document.createElement("pre");
  pre.id = "boxcheck";
  pre.textContent = JSON.stringify(out);
  document.body.appendChild(pre);
}, 700);
"""


PROBE_CLOSE = HELPERS + r"""
setTimeout(function () {
  var out = {errors: errors};
  function boxes() {
    return Array.prototype.slice.call(
      document.querySelectorAll("#left > .panel.box")).filter(shown);
  }
  try {
    var seeded = (dockState().boxes || []).slice();
    out.seededBoxes = seeded;
    out.controls = boxes().map(function (el) {
      var b = el.querySelector(".ph-box-remove");
      return {id: el.dataset.panel, disabled: !b || b.disabled,
              painted: !!b && shown(b), title: b ? b.title : "",
              opacity: b ? getComputedStyle(b).opacity : ""};
    });
    out.paintedBefore = boxes().map(function (el) { return el.dataset.panel; });
    var target = out.paintedBefore[0];
    var targetEl = target && document.querySelector(
      '#left .box[data-panel="' + target + '"]');
    var parent = dockState().boxParent || {};
    var members = Object.keys(parent).filter(function (id) {
      return parent[id] === target;
    });
    out.target = target;
    out.members = members;
    var btn = targetEl && targetEl.querySelector(".ph-box-remove");
    out.targetDisabled = !btn || btn.disabled;
    if (btn) btn.click();
    var state = dockState();
    out.closed = {
      gone: (state.boxes || []).indexOf(target) < 0,
      elementGone: !document.querySelector(
        '#left .box[data-panel="' + target + '"]'),
      painted: boxes().map(function (el) { return el.dataset.panel; }),
      unparented: members.every(function (id) {
        return !(state.boxParent || {})[id];
      }),
      chips: Array.prototype.slice.call(
        document.querySelectorAll('#dock-hidden [data-panel], #dock-pull [data-panel]'))
        .map(function (el) { return el.dataset.panel; }),
      standalone: standalone(),
      noPanelLost: members.every(function (id) {
        return (state.order || []).indexOf(id) >= 0;
      }),
    };
    // Close every remaining painted box too: none may be a dead control.
    boxes().forEach(function (el) {
      var b = el.querySelector(".ph-box-remove");
      if (b) b.click();
    });
    var after = dockState();
    out.afterAll = {
      painted: boxes().length,
      storedPainted: (after.boxes || []).filter(function (id) {
        return out.paintedBefore.indexOf(id) >= 0;
      }),
      parentLeft: Object.keys(after.boxParent || {}).filter(function (id) {
        return out.paintedBefore.indexOf(after.boxParent[id]) >= 0;
      }),
      chips: Array.prototype.slice.call(
        document.querySelectorAll('#dock-hidden [data-panel], #dock-pull [data-panel]'))
        .map(function (el) { return el.dataset.panel; }),
      standalone: standalone(),
    };
    out.raw = dockRaw();
  } catch (e) { out.errors.push(String(e && e.stack || e)); }
  var pre = document.createElement("pre");
  pre.id = "boxcheck";
  pre.textContent = JSON.stringify(out);
  document.body.appendChild(pre);
}, 700);
"""


PROBE_BOXES = HELPERS + r"""
setTimeout(function () {
  var out = {errors: errors};
  function order() {
    return Array.prototype.slice.call(document.querySelectorAll("#left > .panel.box"))
      .filter(shown).map(function (el) { return el.dataset.panel; });
  }
  function hint(box) {
    return getComputedStyle(box.querySelector(".box-body"), "::after").content;
  }
  function state(box) {
    var el = document.querySelector('#left .box[data-panel="' + box + '"]');
    var cs = getComputedStyle(el);
    return {empty: el.classList.contains("empty"),
            borderStyle: cs.borderTopStyle,
            borderWidth: cs.borderTopWidth,
            hint: hint(el)};
  }
  try {
    out.before = {order: order(), box1: state("box1"), box2: state("box2")};
    function sizes() {
      return ["box1", "box2"].map(function (id) {
        var r = document.querySelector('#left .box[data-panel="' + id + '"]')
          .getBoundingClientRect();
        return [Math.round(r.width), Math.round(r.height)];
      });
    }
    out.beforeSizes = sizes();
    // A container drag paints no ghost, placeholder, destination highlight,
    // swap mark or bar between boxes; it shows the end state under the pointer
    // (drag-to-insert with a live reflow).
    var box1 = document.querySelector('#left .box[data-panel="box1"]');
    var grip = document.querySelector('#left .box[data-panel="box2"] .ph-grip');
    var dt = dragStart(grip);
    hover(box1, dt);
    out.noGap = document.querySelectorAll("#left .dock-gap").length === 0;
    out.noBars = document.querySelectorAll(
      ".panel.drop-before, .panel.drop-after").length === 0;
    out.noSwapMark = document.querySelectorAll(".panel.drop-swap").length === 0;
    out.duringBoxDrag = {order: order(), sizes: sizes()};
    release(box1, dt);
    dragEnd(grip, dt);
    out.afterBoxDrag = {order: order(),
                        stored: (dockState().boxAt || {}),
                        boxes: dockState().boxes || []};
    out.afterSizes = sizes();
    // Dropping the first box onto the top half of the second inserts it there;
    // it already sits there, so the release is a no-op. An exchange model
    // would flip the two boxes, which is exactly what must not happen.
    var grip2 = document.querySelector('#left .box[data-panel="box2"] .ph-grip');
    var d4 = dragStart(grip2);
    hover(document.querySelector('#left .box[data-panel="box1"]'), d4);
    out.secondDuring = order();
    release(document.querySelector('#left .box[data-panel="box1"]'), d4);
    dragEnd(grip2, d4);
    out.afterSecond = {order: order(), boxes: dockState().boxes || []};
    // A panel drag moves the inner member and leaves the boxes alone. Its only
    // insertion slots are inside a box body: nothing is painted between boxes.
    var boxesBefore = order().slice();
    var panelGrip = document.querySelector('#left .box[data-panel="box2"] .panel .ph-grip');
    var target = document.querySelector('#left .box[data-panel="box1"] .box-body');
    var d2 = dragStart(panelGrip);
    out.panelGapsOutside = document.querySelectorAll("#left > .dock-gap").length;
    out.panelGapCount = document.querySelectorAll("#left .dock-gap").length;
    out.panelGapsInBox = Array.prototype.every.call(
      document.querySelectorAll("#left .dock-gap"),
      function (g) { return !!g.closest(".box-body"); });
    hover(target, d2);
    var hoveredBox = target.closest(".box");
    out.panelTargetOutline = {
      box: hoveredBox ?
        window.getComputedStyle(hoveredBox).outlineStyle : "",
      body: window.getComputedStyle(target).outlineStyle,
    };
    release(target, d2);
    dragEnd(panelGrip, d2);
    out.afterPanelDrag = {
      boxesUnchanged: order().join() === boxesBefore.join(),
      parent: (dockState().boxParent || {}).inbox,
      box1: state("box1"), box2: state("box2"),
      painted: painted(),
    };
    // A member released outside every box is a no-op: no preview moved it, no
    // target stayed marked, and the payload is byte-identical.
    var outsider = document.querySelector(
      '#left .box[data-panel="box1"] .panel .ph-grip');
    var beforeOut = dockRaw();
    var d3 = dragStart(outsider);
    out.panelNoBarsOutside = document.querySelectorAll(
      "#left > .dock-gap, .panel.drop-before, .panel.drop-after").length;
    hover(document.body, d3);
    release(document.body, d3);
    dragEnd(outsider, d3);
    out.outsidePanel = {
      same: dockRaw() === beforeOut,
      painted: painted(),
      leftover: document.querySelectorAll(
        ".panel.dragging, .dock-gap, .panel.drop-swap").length,
    };
    out.raw = dockRaw();
  } catch (e) { out.errors.push(String(e && e.stack || e)); }
  var pre = document.createElement("pre");
  pre.id = "boxcheck";
  pre.textContent = JSON.stringify(out);
  document.body.appendChild(pre);
}, 800);
"""

PROBE_ORDER = HELPERS + r"""
setTimeout(function () {
  var out = {errors: errors};
  out.order = Array.prototype.slice.call(
    document.querySelectorAll("#left > .panel.box"))
    .filter(shown).map(function (el) { return el.dataset.panel; });
  out.rev = dockState().rev;
  var pre = document.createElement("pre");
  pre.id = "boxcheck";
  pre.textContent = JSON.stringify(out);
  document.body.appendChild(pre);
}, 700);
"""

PROBE_MOBILE = HELPERS + r"""
setTimeout(function () {
  var out = {errors: errors};
  try {
    var state = dockState();
    var main = document.querySelector("main");
    var mw = main.clientWidth || 1;
    function selectedTab() {
      var sel = document.querySelector('#mobile-tabs [aria-selected="true"]');
      return sel ? sel.dataset.mobileTab : "";
    }
    function idOf(el) { return el.dataset.panel || el.dataset.dock || ""; }
    function pages() {
      return Array.prototype.slice.call(
        document.querySelectorAll(".mobile-page")).filter(function (el) {
          return shown(el) && !el.classList.contains("box");
        });
    }
    // The page under the scroller's resting position: the slide whose left
    // edge is nearest the viewport, matched by geometry like the shell does.
    function inViewport() {
      return pages().filter(function (el) {
        var r = el.getBoundingClientRect();
        return r.left > -mw / 2 && r.left < mw / 2;
      }).map(idOf);
    }
    // The expected deck is the stored order with Send work spliced in at its
    // own slot, i.e. exactly what dockOrder() replays.
    var seq = (state.order || []).slice();
    seq.splice(Math.max(0, Math.min(seq.length, state.composeAt || 0)), 0,
               "compose");
    out.expected = seq;
    out.tabs = Array.prototype.slice.call(
      document.querySelectorAll('#mobile-tabs [data-mobile-tab]'))
      .map(function (el) { return el.dataset.mobileTab; });
    out.labels = Array.prototype.slice.call(
      document.querySelectorAll('#mobile-tabs .mt-label'))
      .map(function (el) { return el.textContent; });
    out.mobile = document.body.classList.contains("mobile-shell");
    out.mw = mw;
    out.scrollW = main.scrollWidth;
    out.overflowDoc = document.documentElement.scrollWidth -
                      document.documentElement.clientWidth;
    out.pages = pages().map(idOf);
    out.boxChrome = Array.prototype.slice.call(
      document.querySelectorAll('#left > .panel.box'))
      .filter(shown).map(function (el) { return el.dataset.panel; });
    out.boxHeads = Array.prototype.slice.call(
      document.querySelectorAll('#left > .panel.box > .panel-head'))
      .filter(shown).length;
    out.boxArrows = Array.prototype.slice.call(
      document.querySelectorAll('.ph-box-move')).filter(shown).length;
    out.selectedAtRest = selectedTab();
    out.inViewAtRest = inViewport();
    out.keyAtRest = localStorage.getItem("agents.mobile.panel.v1");
    // The last tab is the far end of the deck: the one a stale slot-based
    // selection would miss.
    var last = out.tabs[out.tabs.length - 1];
    var tab = document.querySelector('#mobile-tabs [data-mobile-tab="' +
                                      last + '"]');
    out.clicked = !!tab;
    if (tab) tab.click();
    setTimeout(function () {
      var el = document.querySelector(
        '#left .panel[data-panel="' + last + '"], [data-dock="' + last + '"]');
      var r = el ? el.getBoundingClientRect() : null;
      out.after = {
        tab: last,
        selected: selectedTab(),
        inView: inViewport(),
        key: localStorage.getItem("agents.mobile.panel.v1"),
        left: r ? Math.round(r.left) : null,
        width: r ? Math.round(r.width) : null,
        scroll: Math.round(main.scrollLeft),
      };
      // A swipe must agree with a tab click: park the scroller on a snap
      // point two slides in and read the strip back after the settle timer.
      // The click's programmatic window (900ms) must be over first, or the
      // shell deliberately ignores the scroll it did not initiate.
      main.scrollLeft = mw * 2;
      // Headless drops the native event of a scripted scroll, so deliver the
      // one a human swipe produces; the handler itself is the real one.
      main.dispatchEvent(new Event("scroll"));
      setTimeout(function () {
        out.swipe = {
          target: out.tabs[2],
          selected: selectedTab(),
          inView: inViewport(),
          key: localStorage.getItem("agents.mobile.panel.v1"),
          scroll: Math.round(main.scrollLeft),
        };
        var pre = document.createElement("pre");
        pre.id = "boxcheck";
        pre.textContent = JSON.stringify(out);
        document.body.appendChild(pre);
      }, 400);
    }, 1100);
  } catch (e) {
    out.errors.push(String(e && e.stack || e));
    var pre = document.createElement("pre");
    pre.id = "boxcheck";
    pre.textContent = JSON.stringify(out);
    document.body.appendChild(pre);
  }
}, 1100);
"""

PROBE_SEEDED = HELPERS + r"""
setTimeout(function () {
  var out = {errors: errors};
  try {
    var state = dockState();
    out.standaloneVisible = standalone();
    out.painted = painted();
    out.boxes = Array.prototype.slice.call(
      document.querySelectorAll('#left .panel.box'))
      .filter(shown).map(function (el) { return el.dataset.panel; });
    out.emptyBoxes = Array.prototype.slice.call(
      document.querySelectorAll('#left .panel.box.empty'))
      .filter(shown).map(function (el) { return el.dataset.panel; });
    out.chips = Array.prototype.slice.call(
      document.querySelectorAll('#dock-hidden [data-panel], #dock-pull [data-panel]'))
      .map(function (el) { return el.dataset.panel; });
    out.store = {
      boxes: state.boxes || [],
      parent: state.boxParent || {},
      order: state.order || [],
      rev: state.rev,
    };
    out.mobilePages = Array.prototype.slice.call(
      document.querySelectorAll('#mobile-tabs [data-mobile-tab]'))
      .map(function (el) { return el.dataset.mobileTab; });
    out.mobileLabels = Array.prototype.slice.call(
      document.querySelectorAll('#mobile-tabs .mt-label'))
      .map(function (el) { return el.textContent; });
    var compose = document.querySelector("main > .composer, #compose-panel");
    out.composeShown = !!compose && shown(compose);
    out.composeInBox = !!(compose && compose.closest(".box"));
    out.mobileShell = document.body.classList.contains("mobile-shell");
    out.overflowDoc = document.documentElement.scrollWidth -
                      document.documentElement.clientWidth;
    out.vw = window.innerWidth;
  } catch (e) { out.errors.push(String(e && e.stack || e)); }
  var pre = document.createElement("pre");
  pre.id = "boxcheck";
  pre.textContent = JSON.stringify(out);
  document.body.appendChild(pre);
}, 900);
"""


def run_page(browser, seed, probe, size):
    source = open(INDEX, encoding="utf-8").read()
    inject = ""
    if seed:
        source = source.replace("</head>", "<script>\ntry {" + seed +
                                "} catch (e) {}\n</script>\n</head>")
    inject += "<script>\n" + probe + "\n</script>"
    source = source.replace("</body>", inject + "\n</body>")
    with tempfile.NamedTemporaryFile("w", suffix=".html", delete=False,
                                     encoding="utf-8") as fh:
        fh.write(source)
        path = fh.name
    try:
        proc = panel_chrome.run(
            browser,
            ["--headless", "--no-sandbox", "--disable-gpu",
             "--disable-dev-shm-usage", "--virtual-time-budget=4000",
             # The deck's swipe is a smooth scroll; force the reduced-motion
             # path so a tab click lands in one frame instead of racing the
             # animation. Desktop is unaffected (it never scrolls sideways).
             "--force-prefers-reduced-motion",
             "--window-size=" + size, "--dump-dom", "file://" + path],
            timeout=120,
        )
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass
    match = re.search(r'<pre id="boxcheck">(.*?)</pre>', proc.stdout, re.S)
    if not match:
        raise SystemExit("no probe output at " + size + "\n" + (proc.stderr or "")[-800:])
    return json.loads(htmllib.unescape(match.group(1)))


def seed_payload(payload):
    return ('localStorage.setItem("agents.dock.v1", %s);'
            % json.dumps(json.dumps(payload)))


def main():
    browser = find_browser()
    if not browser:
        print("SKIP: no Chromium on this host")
        return 0
    if not os.path.exists(INDEX):
        print("SKIP: no panel at " + INDEX)
        return 0
    failures = []

    def check(name, condition, detail=""):
        if not condition:
            failures.append(name + ((" :: " + json.dumps(detail)) if detail else ""))

    drag = run_page(browser, "", PROBE_DRAG, "1440,900")
    check("probe ran clean", not drag["errors"], drag["errors"])
    # (a) a chip dragged into a box appears in it.
    check("chip found", drag["chipFound"])
    check("chip drop sets membership",
          drag["a"]["parent"] == "box1", drag["a"])
    check("chip drop places in the box workspace",
          drag["a"]["placement"] == drag["a"]["boxWorkspace"] == "w1", drag["a"])
    check("chip drop paints the panel inside the box",
          drag["a"]["painted"] and drag["a"]["inBody"], drag["a"])
    check("logs joined the painted stack",
          "logs" in drag["a"]["after"], drag["a"]["after"])
    check("the stored slot was kept",
          drag["a"]["storedOrder"] >= 0, drag["a"])
    # (b) a drop outside every box changes nothing.
    check("pull chip found", drag["pullChip"])
    for target in ("header", "background"):
        entry = drag["b"][target]
        check("drop on " + target + " keeps the payload identical",
              entry["same"], entry)
        check("drop on " + target + " paints nothing",
              entry["hidden"], entry)
        check("drop on " + target + " leaves no preview",
              entry["leftover"] == 0, entry)

    # (g) a pointer click on an add chip adds nothing; the drop is the only
    # pointer path into a box.
    check("an off-workspace add chip is present to click", drag["pullChip0"])
    check("clicking add chips adds no box and writes no dock state",
          drag["clickAdd"]["same"] and drag["clickAdd"]["boxesSame"],
          drag["clickAdd"])
    check("clicking add chips paints nothing",
          drag["clickAdd"]["paintedSame"] and
          drag["clickAdd"]["artifactsUnpainted"], drag["clickAdd"])
    check("clicking the logs chip leaves it unpainted with its chip intact",
          drag["clickAdd"]["logsUnpainted"] and
          drag["clickAdd"]["restoreStillChip"], drag["clickAdd"])

    # (h) every box closes, including the defaults and a populated saved box;
    # members are unboxed into the Add Panel menu and the close persists.
    fresh_close = run_page(browser, "", PROBE_CLOSE, "1440,900")
    check("default close probe ran clean", not fresh_close["errors"],
          fresh_close["errors"])
    check("a fresh browser still seeds default boxes",
          bool(fresh_close["seededBoxes"]), fresh_close["seededBoxes"])
    check("every default box paints an enabled close control",
          bool(fresh_close["controls"]) and
          all(c["painted"] and not c["disabled"] and c["opacity"] == "1"
              for c in fresh_close["controls"]),
          fresh_close["controls"])
    check("the default box holds panels (the reported stuck case)",
          bool(fresh_close["members"]), fresh_close)
    check("the default close control is enabled",
          not fresh_close["targetDisabled"], fresh_close)
    check("closing a populated default box removes it",
          fresh_close["closed"]["gone"] and
          fresh_close["closed"]["elementGone"] and
          fresh_close["target"] not in fresh_close["closed"]["painted"],
          fresh_close["closed"])
    check("its members are unboxed, not lost",
          fresh_close["closed"]["unparented"] and
          fresh_close["closed"]["noPanelLost"] and
          set(fresh_close["members"]) <= set(fresh_close["closed"]["chips"]),
          fresh_close["closed"])
    check("no panel paints standalone after the close",
          fresh_close["closed"]["standalone"] == [], fresh_close["closed"])
    check("every painted default box closes",
          fresh_close["afterAll"]["painted"] == 0 and
          fresh_close["afterAll"]["storedPainted"] == [] and
          fresh_close["afterAll"]["parentLeft"] == [],
          fresh_close["afterAll"])
    fresh_reload = run_page(
        browser, seed_payload(json.loads(fresh_close["raw"])),
        PROBE_SEEDED, "1440,900")
    check("closed default box stays closed after reload",
          fresh_close["target"] not in fresh_reload["store"]["boxes"],
          fresh_reload["store"])
    check("reload paints no box on the emptied workspace",
          fresh_reload["boxes"] == [], fresh_reload["boxes"])
    check("reload keeps the unboxed members reachable as chips",
          set(fresh_close["members"]) <= set(fresh_reload["chips"]),
          fresh_reload["chips"])

    saved = {
        "rev": 6, "workspace": "w1",
        "order": ["inbox", "agents", "outbox", "compose"],
        "placement": {"inbox": "w1", "agents": "w1", "outbox": "w1",
                      "compose": "w1"},
        "boxes": ["box1", "box2"],
        "boxPlacement": {"box1": "w1", "box2": "w1"},
        "boxParent": {"inbox": "box1", "agents": "box1"},
        "boxWidth": {"box1": "flex", "box2": "flex"},
        "hiddenWs": {"w1": {}, "w2": {}, "w3": {}, "w4": {}},
    }
    saved_close = run_page(browser, seed_payload(saved), PROBE_CLOSE, "1440,900")
    check("saved close probe ran clean", not saved_close["errors"],
          saved_close["errors"])
    check("a saved populated box has an enabled close control",
          not saved_close["targetDisabled"] and
          bool(saved_close["members"]), saved_close)
    check("closing a saved populated box unboxes its members",
          saved_close["target"] not in saved_close["closed"]["painted"] and
          saved_close["closed"]["unparented"] and
          saved_close["closed"]["gone"], saved_close["closed"])
    check("both saved boxes close, the empty one included",
          saved_close["afterAll"]["painted"] == 0,
          saved_close["afterAll"])
    saved_reload = run_page(
        browser, seed_payload(json.loads(saved_close["raw"])),
        PROBE_SEEDED, "1440,900")
    check("saved boxes stay closed after reload",
          saved_reload["boxes"] == [] and
          saved_reload["store"]["boxes"] == [], saved_reload["store"])
    check("saved reload keeps every unboxed panel reachable",
          set(saved_close["members"]) <= set(saved_reload["chips"]),
          saved_reload["chips"])

    # (c) standalone panels plus one box renders only the box.
    seeded = {
        "rev": 3, "workspace": "w1",
        "order": ["inbox", "agents", "outbox", "queue"],
        "placement": {"inbox": "w1", "agents": "w1", "outbox": "w1",
                      "queue": "w3"},
        "boxes": ["box1"], "boxPlacement": {"box1": "w1"},
        "boxParent": {"inbox": "box1"},
        "hiddenWs": {"w1": {}, "w2": {}, "w3": {}, "w4": {}},
    }
    lone = run_page(browser, seed_payload(seeded), PROBE_SEEDED, "1440,900")
    check("seeded probe ran clean", not lone["errors"], lone["errors"])
    check("only the boxed panel paints in the dock",
          lone["painted"] == ["inbox"], lone["painted"])
    # Send work keeps its own slot beside the box, as the proposal states.
    check("Send work paints as the one non-panel section",
          lone["composeShown"] and not lone["composeInBox"], lone)
    check("unboxed panels stay unpainted", lone["standaloneVisible"] == [],
          lone["standaloneVisible"])
    check("only one box is painted", lone["boxes"] == ["box1"], lone["boxes"])
    check("an unboxed panel keeps a drag chip",
          "agents" in lone["chips"] and "outbox" in lone["chips"], lone["chips"])
    check("the seeded payload keeps its layout, stamped at the current rev",
          lone["store"]["boxes"] == ["box1"] and lone["store"]["rev"] == 8,
          lone["store"])

    # (d) the post-drop payload reproduces the painted layout on reload.
    reloaded = run_page(browser, seed_payload(json.loads(drag["raw"])),
                        PROBE_SEEDED, "1440,900")
    check("reload probe ran clean", not reloaded["errors"], reloaded["errors"])
    check("reload reproduces the painted order",
          reloaded["painted"] == drag["paintedAfter"],
          {"before": drag["paintedAfter"], "after": reloaded["painted"]})
    check("reload keeps the stored membership",
          reloaded["store"]["parent"].get("logs") == "box1",
          reloaded["store"])

    # (f) a container drag inserts (no gap, no marker, no resize); a panel
    # drag never reorders the boxes and moving the last member out leaves a
    # valid empty box.
    two = {
        "rev": 3, "workspace": "w1",
        "order": ["inbox", "agents"],
        "placement": {"inbox": "w1", "agents": "w1", "compose": "w1"},
        "boxes": ["box1", "box2"], "boxPlacement": {"box1": "w1", "box2": "w1"},
        "boxParent": {"inbox": "box2"},
        "hiddenWs": {"w1": {}, "w2": {}, "w3": {}, "w4": {}},
    }
    boxes = run_page(browser, seed_payload(two), PROBE_BOXES, "1440,900")
    check("box probe ran clean", not boxes["errors"], boxes["errors"])
    check("empty box paints no border but keeps its drop hint",
          boxes["before"]["box1"]["empty"] and
          boxes["before"]["box1"]["borderWidth"] == "0px" and
          boxes["before"]["box1"]["borderStyle"] == "none" and
          "Drop a panel here" in boxes["before"]["box1"]["hint"],
          boxes["before"]["box1"])
    check("populated box paints no border",
          not boxes["before"]["box2"]["empty"] and
          boxes["before"]["box2"]["borderWidth"] == "0px" and
          boxes["before"]["box2"]["borderStyle"] == "none",
          boxes["before"]["box2"])
    check("a box drag paints no insertion slot", boxes["noGap"], boxes)
    check("a box drag paints no inter-box drop bar", boxes["noBars"], boxes)
    check("a box drag paints no swap marker or destination highlight",
          boxes["noSwapMark"], boxes)
    check("a box drag reflows to the insertion end state",
          boxes["duringBoxDrag"]["order"] == ["box2", "box1"],
          boxes["duringBoxDrag"])
    check("a box drag resizes nothing",
          boxes["duringBoxDrag"]["sizes"] == boxes["beforeSizes"],
          boxes["duringBoxDrag"])
    check("a container drop inserts the dragged box before the target",
          boxes["afterBoxDrag"]["order"] == ["box2", "box1"],
          boxes["afterBoxDrag"])
    check("the insertion persists as the box list order",
          boxes["afterBoxDrag"]["boxes"] == ["box2", "box1"],
          boxes["afterBoxDrag"])
    check("dropping a box where it already sits is a no-op, never a swap",
          boxes["afterSecond"]["order"] == ["box2", "box1"] and
          boxes["afterSecond"]["boxes"] == ["box2", "box1"],
          boxes["afterSecond"])
    check("the inserted boxes keep their sizes",
          boxes["afterSizes"] == boxes["beforeSizes"],
          {"before": boxes["beforeSizes"], "after": boxes["afterSizes"]})
    check("a panel drag paints no gap between boxes",
          boxes["panelGapsOutside"] == 0, boxes)
    check("a panel drag paints its slots inside a box",
          boxes["panelGapCount"] > 0 and boxes["panelGapsInBox"], boxes)
    check("a panel drop never reorders the containers",
          boxes["afterPanelDrag"]["boxesUnchanged"], boxes["afterPanelDrag"])
    check("a panel drop moves membership and repaints",
          boxes["afterPanelDrag"]["parent"] == "box1" and
          boxes["afterPanelDrag"]["painted"] == ["inbox"],
          boxes["afterPanelDrag"])
    check("a hovered box paints no target outline during a panel drag",
          boxes["panelTargetOutline"]["box"] == "none" and
          boxes["panelTargetOutline"]["body"] == "none",
          boxes["panelTargetOutline"])
    check("a member drag paints no bar outside a box",
          boxes["panelNoBarsOutside"] == 0, boxes)
    check("a member released outside every box is a no-op",
          boxes["outsidePanel"]["same"] and
          boxes["outsidePanel"]["painted"] == boxes["afterPanelDrag"]["painted"],
          boxes["outsidePanel"])
    check("an out-of-box release leaves no mark",
          boxes["outsidePanel"]["leftover"] == 0, boxes["outsidePanel"])
    check("the emptied box stays a valid drop target without a border",
          boxes["afterPanelDrag"]["box2"]["empty"] and
          boxes["afterPanelDrag"]["box2"]["borderWidth"] == "0px" and
          boxes["afterPanelDrag"]["box2"]["borderStyle"] == "none" and
          "Drop a panel here" in boxes["afterPanelDrag"]["box2"]["hint"],
          boxes["afterPanelDrag"]["box2"])
    check("the receiving box stays borderless",
          boxes["afterPanelDrag"]["box1"]["borderWidth"] == "0px" and
          boxes["afterPanelDrag"]["box1"]["borderStyle"] == "none",
          boxes["afterPanelDrag"]["box1"])

    box_reload = run_page(browser, seed_payload(json.loads(boxes["raw"])),
                          PROBE_ORDER, "1440,900")
    check("box reload probe ran clean", not box_reload["errors"], box_reload["errors"])
    check("reload keeps the inserted box order",
          box_reload["order"] == boxes["afterBoxDrag"]["order"],
          {"before": boxes["afterBoxDrag"]["order"],
           "after": box_reload["order"]})

    # (e) the mobile deck: every panel once, boxes dissolved, one panel at a
    # time, at the two phone widths the human reported.
    phone_reports = {}
    for size in ("390,844", "900,700"):
        phone = run_page(browser, seed_payload(json.loads(drag["raw"])),
                         PROBE_MOBILE, size)
        phone_reports[size] = phone
        check(size + " phone probe ran clean", not phone["errors"],
              phone["errors"])
        check(size + " phone is on the mobile gate", phone["mobile"], phone)
        # The strip is the whole panel set in dock order: a boxed panel, an
        # off-workspace panel and a hidden panel are all listed, and no box
        # id appears.
        check(size + " strip lists every panel once in dock order",
              phone["tabs"] == phone["expected"], phone["tabs"])
        check(size + " strip carries no box page",
              not any(t.startswith("box") for t in phone["tabs"]),
              phone["tabs"])
        check(size + " every tab is labelled",
              len(phone["labels"]) == len(phone["tabs"]) and
              all(phone["labels"]), phone["labels"])
        # A box paints nothing: no frame, no head, no in-box move arrows.
        check(size + " boxes paint no chrome",
              phone["boxChrome"] == [] and phone["boxHeads"] == 0 and
              phone["boxArrows"] == 0, phone)
        # One slide per panel and no anonymous slide: the deck is exactly N
        # viewports wide (the "Drop a panel here" text used to widen it).
        check(size + " deck is one slide per panel",
              phone["scrollW"] == phone["mw"] * len(phone["tabs"]),
              {"scrollW": phone["scrollW"], "mw": phone["mw"],
               "tabs": len(phone["tabs"])})
        check(size + " one panel shows at rest",
              phone["inViewAtRest"] == [phone["selectedAtRest"]] and
              phone["selectedAtRest"] == phone["keyAtRest"],
              {"inView": phone["inViewAtRest"],
               "selected": phone["selectedAtRest"],
               "key": phone["keyAtRest"]})
        after = phone["after"]
        check(size + " a tab click shows only its panel",
              phone["clicked"] and after["selected"] == after["tab"] and
              after["inView"] == [after["tab"]],
              after)
        check(size + " a tab click lands the panel on the viewport edge",
              after["left"] == 0 and after["width"] == phone["mw"], after)
        check(size + " a tab click saves the panel id",
              after["key"] == after["tab"], after)
        swipe = phone["swipe"]
        check(size + " a swipe selects the same panel a tab would",
              swipe["selected"] == swipe["target"] and
              swipe["inView"] == [swipe["target"]] and
              swipe["key"] == swipe["target"], swipe)
        check(size + " phone has no horizontal overflow",
              phone["overflowDoc"] <= 0, phone)

    if failures:
        print("FAIL: box-only layout")
        for failure in failures:
            print(" - " + failure)
        return 1
    print("BOX OK: chip->box paint, click adds nothing, outside drops no-op, "
          "standalone hidden, default+saved boxes close and stay closed, "
          "reload stable, 390/900 mobile deck lists every panel")
    print(json.dumps({
        "a": {k: drag["a"][k] for k in ("parent", "placement", "painted",
                                        "inBody", "after")},
        "b": drag["b"],
        "clickAdd": drag["clickAdd"],
        "close": {"defaultTarget": fresh_close["target"],
                  "defaultMembers": fresh_close["members"],
                  "savedTarget": saved_close["target"],
                  "savedMembers": saved_close["members"]},
        "seeded": {k: lone[k] for k in ("painted", "boxes", "standaloneVisible",
                                        "chips")},
        "reload": {"painted": reloaded["painted"]},
        "boxes": {"afterBoxDrag": boxes["afterBoxDrag"]["order"],
                  "afterPanelDrag": boxes["afterPanelDrag"],
                  "panelOutline": boxes["panelTargetOutline"]},
        "phone": {size: {"tabs": r["tabs"], "inView": r["after"]["inView"],
                         "labels": r["labels"], "overflow": r["overflowDoc"]}
                  for size, r in phone_reports.items()},
    }, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
