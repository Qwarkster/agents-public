#!/usr/bin/env python3
"""Browser check for workspace tab switching and the panel dock.

On desktop a panel paints only as a member of a layout box; on the mobile gate
the deck is the panel set, so a swipe page is the panel, never the box. This harness boots the real
system/agentsctl/static/index.html in headless Chromium, drives the workspace
tabs itself and asserts:

  * desktop renders the drag/close chrome (.ph-grip, .ph-hide,
    .ph-box-remove) and the mobile shell computes display:none for it,
  * switching workspace paints only that workspace's boxes and the panels
    stacked in them; every section owned by the previous workspace is
    unrendered (a hidden box hides its members too),
  * the selected workspace's single box takes the whole band (desktop), so
    no per-type width claim can squeeze it,
  * panels omitted from a stored dock.order still do not paint on a workspace
    that does not own them (the stale-panel bug: a missing id stayed painted
    on every tab and narrowed the selected workspace),
  * at <=600px the deck is the panel set: every panel is one swipe page
    (`.panel.mobile-page`), no box paints a page or a frame, every page is
    100% of the scroller - including a box with a stored 40% pin - and the
    document never overflows horizontally.

Chromium comes from $PANEL_CHROMIUM or the Playwright/Puppeteer cache; without
a browser the check skips (exit 0). PANEL_INDEX points the harness at another
build for the red test, e.g.
`PANEL_INDEX=/tmp/old.html python3 system/tests/panel_tab_switch_check.py`.

    python3 system/tests/panel_tab_switch_check.py
"""

import glob
import html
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

# One box per workspace under test: every other section is parked on w3, so a
# correct layout must give each of w1/w2/w4 exactly one full-band box holding
# one member panel.
_REST = {"queue": "w3", "backlog": "w3", "active": "w3", "inbox": "w3",
         "outbox": "w3", "artifacts": "w3", "prs": "w3", "projects": "w3",
         "metrics": "w3", "history": "w3", "logs": "w3", "compose": "w3"}
SEED_MAIN = {"rev": 2, "placement": dict(_REST, follow="w1", result="w2",
                                         agents="w4")}
# "queue" is deliberately absent from order: a payload written by an older
# build could drop an id, and that panel then stayed painted on every tab. It
# must stay off every other workspace even though the box model groups it into
# w4's box on migration.
SEED_LEGACY_ORDER = {"rev": 2,
                     "order": ["follow", "result", "compose", "agents"],
                     "placement": dict(_REST, follow="w1", result="w2",
                                       agents="w4", queue="w4")}
# A stored width pin belongs to a box now; the box dissolves on the mobile
# gate, so its member pages must still be 100% of the scroller. Explicit boxes
# stop the migration from re-boxing the payload, so box1 carries the pin.
_BOX_ORDER = ["follow", "result", "queue", "backlog", "active", "inbox",
              "outbox", "artifacts", "prs", "projects", "metrics", "history",
              "logs", "agents"]
_BOX_PARENT = {"follow": "box1", "result": "box2", "queue": "box4",
               "backlog": "box3", "active": "box3", "inbox": "box3",
               "outbox": "box3", "artifacts": "box3", "prs": "box3",
               "projects": "box3", "metrics": "box3", "history": "box3",
               "logs": "box3", "agents": "box4"}
SEED_MOBILE_PIN = {"rev": 4, "order": _BOX_ORDER,
                   "placement": dict(_REST, follow="w1", result="w2",
                                     agents="w4", queue="w4"),
                   "boxes": ["box1", "box2", "box3", "box4"],
                   "boxPlacement": {"box1": "w1", "box2": "w2",
                                    "box3": "w3", "box4": "w4"},
                   "boxParent": dict(_BOX_PARENT),
                   "boxWidth": {"box1": 40}}

PROBE = r"""
<script>
window.__tabSwitch = function (seedName) {
  var out = {seed: seedName};
  function rect(el) { var r = el.getBoundingClientRect();
    return {x: Math.round(r.x), y: Math.round(r.y),
            w: Math.round(r.width), h: Math.round(r.height)}; }
  // A member of a display:none box still computes display:flex on its own, so
  // a computed-style probe would count every off-workspace panel as painted.
  // Effective visibility is the painted state the box model actually shows.
  function shown(el) {
    if (!el) return false;
    var cs = window.getComputedStyle(el);
    var r = el.getBoundingClientRect();
    return cs.display !== "none" && cs.visibility !== "hidden" &&
           r.width > 1 && r.height > 1;
  }
  function sections() {
    var out = [];
    Array.prototype.forEach.call(document.querySelectorAll(".panel"), function (el) {
      if (!shown(el)) return;
      var box = el.closest(".box");
      var directBody = Array.prototype.some.call(el.children, function (kid) {
        return kid.classList && kid.classList.contains("box-body");
      });
      out.push({
        id: el.dataset.panel || el.dataset.dock || el.id,
        isBox: el.classList.contains("box"),
        isCompose: el.dataset.dock === "compose" || el.id === "compose-panel",
        isPage: el.classList.contains("mobile-page"),
        wsFixed: el.classList.contains("ws-fixed"),
        box: box && box !== el ? (box.dataset.panel || box.id) : "",
        hasBoxBody: directBody,
        w: rect(el).w, x: rect(el).x
      });
    });
    return out;
  }
  function snap() {
    var main = document.querySelector("main");
    var painted = sections();
    return {ws: dock.workspace,
            sections: painted,
            panels: painted.filter(function (p) { return !p.isBox; }),
            boxes: painted.filter(function (p) { return p.isBox; })
              .map(function (p) { return p.id; }),
            pages: painted.filter(function (p) { return p.isPage; })
              .map(function (p) { return p.id; }),
            dockBoxes: (dock.boxes || []).slice(),
            order: (dock.order || []).slice(),
            boxWs: Object.assign({}, dock.boxPlacement || {}),
            mainW: main.clientWidth,
            docOver: document.documentElement.scrollWidth -
                     document.documentElement.clientWidth,
            mainOver: main.scrollWidth - main.clientWidth,
            tabs: Array.prototype.map.call(
              document.querySelectorAll('#dock-workspaces [data-workspace]'),
              function (b) { return b.dataset.workspace + ':' +
                (b.getAttribute('aria-selected') === 'true' ? 'on' : 'off'); })}
  }
  function clickTab(ws) {
    var btn = document.querySelector('#dock-workspaces [data-workspace="' + ws + '"]');
    if (btn) btn.click();
    return snap();
  }
  try {
    out.chrome = {
      grip: Array.prototype.filter.call(
        document.querySelectorAll(".ph-grip"), shown).length,
      hide: Array.prototype.filter.call(
        document.querySelectorAll(".ph-hide"), shown).length,
      boxRemove: Array.prototype.filter.call(
        document.querySelectorAll(".ph-box-remove"), shown).length,
      boxes: document.querySelectorAll(".panel.box").length,
      gaps: document.querySelectorAll(".dock-gap").length,
      dropMarks: document.querySelectorAll(
        ".panel.drop-before, .panel.drop-after").length,
      mobileShell: document.body.classList.contains("mobile-shell")
    };
    // The close control and the drag source must still work on desktop; the
    // mobile shell skips both because the gate hides them. A restore chip is
    // a <button>: activate it with Enter, the path both the drag-only and the
    // click-selector builds support.
    out.closeCheck = (function () {
      var panel = null, btn = null, picked = "";
      dock.order.some(function (id) {
        var el = document.querySelector('#left .panel[data-panel="' + id + '"]');
        var b = el && el.querySelector(".ph-hide");
        if (b && shown(el) && window.getComputedStyle(b).display !== "none") {
          panel = el; btn = b; picked = id; return true;
        }
        return false;
      });
      if (!btn) return {skipped: true};
      btn.click();
      var hiddenNow = !shown(panel);
      // A hidden panel is an Add Panel menu chip now (2026-11-29), so the
      // restore path is Enter on that chip; the Send work restore chip keeps
      // the #dock-hidden form for its own section.
      var chip = document.querySelector('#dock-pull [data-panel="' + picked + '"]') ||
                 document.querySelector(
                   '#dock-hidden [data-show="' + picked + '"]');
      var hadChip = !!chip;
      if (chip) {
        chip.dispatchEvent(new KeyboardEvent("keydown",
          {key: "Enter", bubbles: true, cancelable: true}));
      }
      return {id: picked, hiddenNow: hiddenNow, chip: hadChip,
              chipPanel: chip ? (chip.dataset.panel || "") : "",
              restored: shown(panel)};
    })();
    out.dragStart = (function () {
      var grip = Array.prototype.filter.call(
        document.querySelectorAll(".ph-grip"), shown)[0];
      if (!grip) return {skipped: true};
      var ev;
      try {
        ev = new DragEvent("dragstart",
          {bubbles: true, dataTransfer: new DataTransfer()});
      } catch (e) { return {error: String(e)}; }
      grip.dispatchEvent(ev);
      var on = document.body.classList.contains("dock-dragging");
      grip.dispatchEvent(new DragEvent("dragend", {bubbles: true}));
      return {dragging: on, cleared: !document.body.classList.contains("dock-dragging")};
    })();
    // A hovered box paints no target outline of its own during a panel drag;
    // the in-box caret is the only drop cue. Read the computed style after a
    // dragover on the box body, while the drag is still live.
    out.panelOutline = (function () {
      var box = Array.prototype.filter.call(
        document.querySelectorAll(".panel.box"), shown)[0];
      var body = box && box.querySelector(".box-body");
      var grip = body && body.querySelector(".ph-grip");
      if (!grip || window.getComputedStyle(grip).display === "none") {
        return {skipped: true};
      }
      var dt;
      try { dt = new DataTransfer(); } catch (e) { return {error: String(e)}; }
      grip.dispatchEvent(new DragEvent("dragstart",
        {bubbles: true, cancelable: true, dataTransfer: dt}));
      body.dispatchEvent(new DragEvent("dragover",
        {bubbles: true, cancelable: true, dataTransfer: dt}));
      var outline = {box: window.getComputedStyle(box).outlineStyle,
                     body: window.getComputedStyle(body).outlineStyle};
      grip.dispatchEvent(new DragEvent("dragend", {bubbles: true}));
      return outline;
    })();
    out.w1 = snap();
    out.w4 = clickTab("w4");
    out.w1again = clickTab("w1");
    out.w2 = clickTab("w2");
    out.w3 = clickTab("w3");
  } catch (e) { out.error = String(e && e.stack || e); }
  return out;
};
setTimeout(function () {
  var pre = document.createElement("pre");
  pre.id = "geom";
  pre.textContent = JSON.stringify(window.__tabSwitch(window.__SEED_NAME || "main"));
  document.body.appendChild(pre);
}, 900);
</script>"""


def find_chromium():
    env = os.environ.get("PANEL_CHROMIUM")
    if env and os.path.exists(env):
        return env
    for root in ("~/.cache/ms-playwright", "~/.cache/puppeteer"):
        for name in ("headless_shell", "chrome", "chromium",
                     "chrome-headless-shell"):
            hits = sorted(glob.glob(os.path.join(os.path.expanduser(root), "**",
                                                 name), recursive=True))
            if hits:
                return hits[-1]
    from shutil import which
    for name in ("chromium", "chromium-browser", "google-chrome"):
        hit = which(name)
        if hit:
            return hit
    return None


def measure(browser, size, seed):
    src = open(INDEX).read()
    name = seed.pop("__name", "main")
    seed_js = ('<script>try{localStorage.setItem("agents.dock.v1",'
               'JSON.stringify(%s));}catch(e){}window.__SEED_NAME=%s;</script>'
               % (json.dumps(seed), json.dumps(name)))
    page = src.replace("</head>", seed_js + "</head>", 1)
    page = page.replace("</body>", PROBE + "</body>", 1)
    handle = tempfile.NamedTemporaryFile("w", suffix=".html", delete=False)
    handle.write(page)
    handle.close()
    profile = tempfile.mkdtemp(prefix="panel-tab-switch-")
    try:
        run = panel_chrome.run(
            browser,
            ["--headless", "--disable-gpu", "--no-sandbox",
             "--user-data-dir=" + profile,
             "--window-size=" + size, "--virtual-time-budget=10000",
             "--dump-dom", "file://" + handle.name], timeout=180)
    finally:
        os.unlink(handle.name)
        import shutil
        shutil.rmtree(profile, ignore_errors=True)
    match = re.search(r'<pre[^>]*id="geom"[^>]*>(.*?)</pre>', run.stdout, re.S)
    if not match:
        raise SystemExit("no geometry probe in the DOM dump for %s" % size)
    data = json.loads(html.unescape(match.group(1)))
    if data.get("error"):
        raise SystemExit("probe failed for %s: %s" % (size, data["error"]))
    return data


def members(snap):
    """Painted member panels: no boxes, no Send work, no swipe pages."""
    return sorted(p["id"] for p in snap["panels"]
                  if not p["isCompose"] and not p["isPage"])


def expected_members(seed, ws):
    return sorted(pid for pid, place in seed["placement"].items()
                  if place == ws and pid != "compose")


def check_desktop(tag, d, failures, seed):
    for name, snap, ws in (("boot", d["w1"], "w1"),
                           ("w4", d["w4"], "w4"),
                           ("boot-again", d["w1again"], "w1"),
                           ("w2", d["w2"], "w2")):
        want = expected_members(seed, ws)
        got = members(snap)
        if got != want:
            failures.append(
                "%s %s renders panels %s, expected only %s (a previous "
                "workspace is still painted or a box lost its member)"
                % (tag, name, got, want))
        if snap["pages"]:
            failures.append("%s %s: desktop paints mobile pages %s"
                            % (tag, name, snap["pages"]))
        painted_boxes = set(snap["boxes"])
        loose = [p["id"] for p in snap["panels"]
                 if not p["isCompose"] and not p["isBox"]
                 and p["box"] not in painted_boxes]
        if loose:
            failures.append("%s %s: %s paint outside a box (box-framed layout)"
                            % (tag, name, loose))
        wrong = sorted(b for b in snap["boxes"]
                       if snap["boxWs"].get(b) != ws)
        if wrong:
            failures.append("%s %s: boxes %s belong to another workspace"
                            % (tag, name, wrong))
        if snap["docOver"] > 0 or snap["mainOver"] > 0:
            failures.append("%s %s: horizontal overflow doc=%d main=%d"
                            % (tag, name, snap["docOver"], snap["mainOver"]))
    for name, snap in (("w4", d["w4"]), ("w2", d["w2"])):
        boxes = [p for p in snap["sections"] if p["isBox"]]
        if len(boxes) != 1:
            failures.append("%s %s: %d boxes paint, the seeded workspace has "
                            "exactly one" % (tag, name, len(boxes)))
            continue
        span, want = boxes[0]["w"], snap["mainW"] - 24
        if abs(span - want) > 2:
            failures.append("%s %s: the single box is %dpx of the %dpx band; "
                            "one box must fill it" % (tag, name, span, want))
    if d["w4"]["tabs"] != ["w1:off", "w2:off", "w3:off", "w4:on"]:
        failures.append("%s w4 tab state is %s" % (tag, d["w4"]["tabs"]))
    def boxw(snap):
        return next((p["w"] for p in snap["sections"] if p["isBox"]), 0)
    return ("boot %s, w4 %s (%dpx box of %dpx), back %s, w2 %s (%dpx box of %dpx)"
            % (members(d["w1"]), members(d["w4"]), boxw(d["w4"]),
               d["w4"]["mainW"] - 24, members(d["w1again"]), members(d["w2"]),
               boxw(d["w2"]), d["w2"]["mainW"] - 24))


def check_mobile(tag, d, failures, pinned=False):
    """At <=600px the deck is the panel set: one slide per panel, no box.

    Human report 2026-11-28 ("it shouldn't worry about boxes ... all panels
    listed in the selector, showing 1 panel at a time as its selected"): a box
    is desktop chrome, so a swipe page is the panel itself - never a box frame -
    and every panel is listed whatever its workspace, box membership or desktop
    hide flag. A stored width pin (a box pin included) must never narrow a page.
    """
    narrow, boxed, missing = [], [], []
    page_count = 0
    for name in ("w1", "w4", "w1again", "w2", "w3"):
        snap = d[name]
        pages = [p for p in snap["sections"] if p["isPage"]]
        page_count = max(page_count, len(pages))
        ids = sorted(p["id"] for p in pages)
        want = sorted(set(snap["order"]) | {"compose"})
        if ids != want:
            missing.append("%s@%s" % (name, sorted(set(want) - set(ids))))
        boxed.extend("%s@%s" % (p["id"], name) for p in pages if p["isBox"])
        for p in pages:
            if abs(p["w"] - snap["mainW"]) > 2:
                narrow.append("%s@%s=%dpx" % (p["id"], name, p["w"]))
        if snap["docOver"] > 0:
            failures.append("%s %s: document overflows by %dpx"
                            % (tag, name, snap["docOver"]))
    if page_count == 0:
        failures.append("%s no swipe page paints" % tag)
    if boxed:
        failures.append("%s a box paints as a swipe page (%s); boxes are "
                        "desktop chrome" % (tag, ", ".join(boxed)))
    if missing:
        failures.append("%s the deck does not list every panel: %s"
                        % (tag, ", ".join(missing)))
    if narrow:
        failures.append("%s pinned/normal pages are not full width against a "
                        "%dpx scroller: %s"
                        % (tag, d["w1"]["mainW"], ", ".join(narrow)))
    return ("%d panel pages all %dpx wide, no box frame, docOver=%d%s"
            % (page_count, d["w1"]["mainW"],
               max(d[s]["docOver"] for s in
                   ("w1", "w4", "w1again", "w2", "w3")),
               ", stored 40% box pin" if pinned else ""))


def check_chrome(tag, d, failures, desktop):
    c = d["chrome"]
    for key in ("dropMarks",):
        if c[key]:
            failures.append("%s %s marks left in the DOM (%d)"
                            % (tag, key, c[key]))
    keys = ("grip", "hide") + (("boxRemove",) if c.get("boxes") else ())
    for key in keys:
        if desktop and not c[key]:
            failures.append("%s %s chrome is missing on desktop" % (tag, key))
        if not desktop and c[key]:
            failures.append("%s %s chrome is visible on the mobile shell"
                            % (tag, key))


def check_panel_outline(tag, d, failures, desktop):
    o = d.get("panelOutline") or {}
    if o.get("skipped"):
        if desktop:
            failures.append("%s no member grip to probe for a target outline"
                            % tag)
        return
    if o.get("box") != "none" or o.get("body") != "none":
        failures.append(
            "%s a hovered box paints a target outline during a panel drag "
            "(box=%s body=%s)" % (tag, o.get("box"), o.get("body")))


def check_behaviour(tag, d, failures, desktop):
    c, g = d.get("closeCheck") or {}, d.get("dragStart") or {}
    if desktop:
        if not c.get("hiddenNow"):
            failures.append("%s close control does not hide the panel" % tag)
        if not c.get("chip"):
            failures.append("%s hidden panel has no restore chip" % tag)
        if c.get("chipPanel") != c.get("id"):
            failures.append("%s restore chip points at %s, not the hidden %s"
                            % (tag, c.get("chipPanel"), c.get("id")))
        if not c.get("restored"):
            failures.append("%s restore chip does not show the panel again" % tag)
        if not g.get("dragging"):
            failures.append("%s drag handle does not start a dock drag" % tag)
        if not g.get("cleared"):
            failures.append("%s dragend does not clear the dock drag" % tag)
    else:
        if not (c.get("skipped") and g.get("skipped")):
            failures.append("%s mobile shell exposes close/drag chrome" % tag)


def main():
    browser = find_chromium()
    if not browser:
        print("SKIP: no Chromium found (set PANEL_CHROMIUM)")
        return 0
    failures = []
    for size, desktop in (("1440,900", True), ("1280,720", True), ("600,1000", False)):
        tag = size.replace(",", "x")
        d = measure(browser, size, dict(SEED_MAIN))
        check_chrome(tag, d, failures, desktop)
        check_panel_outline(tag, d, failures, desktop)
        check_behaviour(tag, d, failures, desktop)
        if desktop:
            print("EVIDENCE %s tab switch: %s"
                  % (tag, check_desktop(tag, d, failures, SEED_MAIN)))
        else:
            print("EVIDENCE %s tab switch: %s"
                  % (tag, check_mobile(tag, d, failures)))
        d2 = measure(browser, size, dict(SEED_LEGACY_ORDER))
        check_chrome(tag + " legacy", d2, failures, desktop)
        check_panel_outline(tag + " legacy", d2, failures, desktop)
        if desktop:
            print("EVIDENCE %s legacy order: boot %s, w4 %s, back %s"
                  % (tag, members(d2["w1"]), members(d2["w4"]),
                     members(d2["w1again"])))
            if "queue" not in members(d2["w4"]):
                failures.append("%s legacy-order: queue missing from its own "
                                "workspace" % tag)
            if "queue" in members(d2["w1again"]):
                failures.append("%s legacy-order: queue is still painted on w1 "
                                "after leaving w4 (stale panel from a short "
                                "dock.order)" % tag)
        else:
            check_mobile(tag + " legacy", d2, failures)
        d3 = measure(browser, size, dict(SEED_MOBILE_PIN))
        check_chrome(tag + " pin", d3, failures, desktop)
        check_panel_outline(tag + " pin", d3, failures, desktop)
        if not desktop:
            check_mobile(tag + " pin", d3, failures, pinned=True)
    if failures:
        for line in failures:
            print("FAIL:", line)
        print("%d failure(s)" % len(failures))
        return 1
    print("PASS: tab switch paints one workspace's boxes, a single box fills "
          "the band, desktop drag/close chrome, mobile hides it, panel pages "
          "full width")
    return 0


if __name__ == "__main__":
    sys.exit(main())
