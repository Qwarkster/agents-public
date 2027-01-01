#!/usr/bin/env python3
"""Scripted browser check for the box dock's rendered geometry.

A panel paints only as a member of a layout container (2026-11-28), so the
dock's measurable units are the containers plus Send work, and the panels are
slices of a container's body. This boots the real
system/agentsctl/static/index.html in headless Chromium at 1440x900,
1280x720 and 600x900 with a legacy agents.dock.v1 payload (half heights and
#742's dock.resultWidth) and asserts:

  * there is no height control and no half/full height class or dataset,
  * the legacy heights map is ignored and never written back,
  * desktop: the active workspace's containers plus Send work are the dock
    sections, they share one band (same top and height), sit left to right
    with no overlap, and no container from another workspace paints,
  * a panel paints only inside a container: every painted panel is a member of
    one, exactly once, and the painted set matches the dock state,
  * inside a container the members stack: one column, equal slices of the body
    on the dock's gap scale, filling it with no overlap and nothing painted
    outside the container,
  * nothing scrolls sideways (the page, or main at desktop), and the dock band
    never gains its own vertical scroll for the default layout,
  * the width control moves only the width of the section it is on (Send work
    or a container): flex -> 30/40/50% -> flex keeps it in the same band as its
    siblings, leaves every rendered height alone, and reflows the members of a
    pinned container to its new width at unchanged heights; two containers
    pinned at 50% land on the flex pair geometry,
  * at 600px the deck is the panel set: every panel is one viewport-wide page
    in the swipe strip, no box paints a page or a frame, the document never
    scrolls horizontally and a pinned % (on a box included) never shrinks a
    page,
  * the retired Result dock panel is gone (and a saved payload naming it still
    leaves no empty pane), Send work exposes Send work | Respond tabs, and a
    needs_input message lights the Respond tab with a short ask up front and
    the full details collapsed, mirroring the cue in the header when Send work
    is hidden.
  * Interact sharing a Box with another panel computes the same member slice
    (delta < 1px) at flex and 30/40/50 pinned widths, fills the band alone in
    a Box, keeps the dock-band height unboxed and pinned, and scrolls long
    content inside its .panel-body while the head stays pinned. Run just this
    fixture with --only-interact.

Chromium comes from $PANEL_CHROMIUM or the Playwright cache; without a browser
the check skips (exit 0) instead of failing a host that has none.

    python3 system/tests/panel_geometry_check.py

What a headless script cannot prove (check by hand; the dock is full height
everywhere, so neither may reintroduce a height control):

Container and member drag at 1440x900:

  1. Open :8787 on a workspace with at least two containers.
  2. Drag a container by its grip onto its sibling and hold: the dock paints
     the end state under the pointer (the dragged box sits where it would land)
     while nothing resizes and no insertion bar, outline or ghost appears.
     Releasing inserts the box there; grabbing it again and dropping it on the
     same edge is a no-op, not a swap.
  3. Drag a member by its grip inside a container, over another member: the
     only slots are between members inside that box (never between boxes), and
     releasing reorders only the stack. Releasing outside every box is a no-op.
  4. Reload and confirm the new order persisted in agents.dock.v1.

Mobile stacking at <=600px:

  1. Set DevTools to 390x844 (or any width <=600) and reload.
  2. Swipe the strip: every page is one container (or Send work), the page
     scrolls vertically, no member is wider than the viewport, and there is no
     horizontal scrollbar on the document.
  3. Repeat once with a persisted 30% width on a container: it must stay a full
     page and must not overflow.
  4. Check both light and dark themes for readable contrast.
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
# PANEL_INDEX lets the red-test proof point the harness at a pre-fix build
# (e.g. `git show <old>:system/agentsctl/static/index.html > /tmp/old.html`).
INDEX = os.environ.get("PANEL_INDEX") or os.path.join(
    ROOT, "system", "agentsctl", "static", "index.html")
SIZES = ("1440,900", "1280,720", "600,900")

SEED = """<script>
try { localStorage.setItem("agents.dock.v1", JSON.stringify({
  heights: { follow: "half", queue: "half", agents: "half" },
  followTab: "result",
  resultWidth: 30
})); } catch (e) {}
</script>"""

# Two containers on one workspace and Send work beside them. The remaining
# panels keep their default homes, so their containers are hidden here and the
# band is deterministic: box1, box2, compose.
WIDTH_SEED = """<script>
try { localStorage.setItem("agents.dock.v1", JSON.stringify({
  rev: 3,
  workspace: "w1",
  order: ["queue", "inbox", "artifacts", "prs"],
  placement: { queue: "w1", inbox: "w1", artifacts: "w1", prs: "w1",
               compose: "w1" },
  boxes: ["box1", "box2"],
  boxPlacement: { box1: "w1", box2: "w1" },
  boxAt: { box1: 0, box2: 2 },
  boxParent: { queue: "box1", inbox: "box1", artifacts: "box2", prs: "box2" },
  hiddenWs: { w1: {}, w2: {}, w3: {}, w4: {} }
})); } catch (e) {}
</script>"""

PROBE = r"""
<script>
setTimeout(function () {
  var out = {errors: []};
  function n(v) { return Math.round(v * 100) / 100; }
  function rect(el) {
    var b = el.getBoundingClientRect();
    return {x: n(b.x), y: n(b.y), w: n(b.width), h: n(b.height),
            right: n(b.right), bottom: n(b.bottom)};
  }
  function shown(el) {
    if (!el) return false;
    var cs = getComputedStyle(el);
    var b = el.getBoundingClientRect();
    return cs.display !== "none" && cs.visibility !== "hidden" &&
           b.width > 1 && b.height > 1;
  }
  function name(el) {
    return el.dataset.panel || el.dataset.dock || el.id || "?";
  }
  function hit(a, b) {
    return a.x < b.right - 1 && b.x < a.right - 1 &&
           a.y < b.bottom - 1 && b.y < a.bottom - 1;
  }
  function members(el) {
    return Array.prototype.filter.call(
      el.querySelectorAll(".box-body > .panel, .box-body > .composer"),
      function (child) { return shown(child); });
  }
  function bandOf(main) {
    var cs = getComputedStyle(main);
    return {w: n(main.clientWidth - parseFloat(cs.paddingLeft) -
                 parseFloat(cs.paddingRight)),
            h: n(main.clientHeight - parseFloat(cs.paddingTop) -
                 parseFloat(cs.paddingBottom)),
            gap: parseFloat(cs.columnGap) || 0};
  }
  try {
    var main = document.querySelector("main");
    out.vw = window.innerWidth;
    out.vh = window.innerHeight;
    out.mobile = document.body.classList.contains("mobile-shell");
    out.band = bandOf(main);
    out.heightControls = document.querySelectorAll(".ph-height").length;
    out.heightState = Array.prototype.slice.call(
      document.querySelectorAll(".half-height, .full-height, [data-height]"))
      .map(name);
    out.persistedHasHeights = false;
    try { var raw = JSON.parse(localStorage.getItem("agents.dock.v1") || "null");
      out.persistedHasHeights = !!(raw && "heights" in raw); } catch (e) {}
    out.dockHasHeights = typeof dock !== "undefined" && "heights" in dock;
    out.hasResultPanel = !!document.querySelector(
      '#left .panel[data-panel="result"]');
    out.consoleInFollow = !!document.querySelector('[data-panel="follow"] #d-side');
    out.composeTabs = Array.prototype.map.call(
      document.querySelectorAll("#compose-tabs [data-compose-tab]"),
      function (el) { return el.dataset.composeTab; });
    // On the mobile gate a box is display:contents chrome, so the measured
    // units are the panel pages; on desktop they are the box sections.
    out.sections = out.mobile ? [] : Array.prototype.filter.call(
      document.querySelectorAll("#left > .panel.box, main > .composer"),
      shown).map(function (el) {
        var box = el.classList.contains("box");
        var body = box ? el.querySelector(".box-body") : null;
        return {id: name(el), box: box, rect: rect(el),
                body: body ? rect(body) : null,
                gap: body ? (parseFloat(getComputedStyle(body).rowGap) || 0) : 0,
                members: (box ? members(el) : []).map(function (child) {
                  return {id: name(child), rect: rect(child)};
                })};
      });
    out.pages = Array.prototype.filter.call(
      document.querySelectorAll(".mobile-page"), shown).map(function (el) {
        return {id: name(el), rect: rect(el),
                // The strip paints slide i at --mobile-order i, so the deck
                // order is the computed order, never the DOM order.
                order: parseInt(getComputedStyle(el).order, 10) || 0,
                wsFixed: el.classList.contains("ws-fixed")};
      });
    // Painted panels: members of every shown container, plus Send work when it
    // paints in its own slot (it is the one non-panel section).
    var painted = [];
    function add(id) { if (painted.indexOf(id) < 0) painted.push(id); }
    out.sections.forEach(function (s) {
      if (s.box) s.members.forEach(function (m) { add(m.id); });
      else add(s.id);
    });
    if (out.mobile) painted = out.pages.map(function (p) { return p.id; });
    out.painted = painted;
    out.duplicates = out.painted.filter(function (id, index) {
      return out.painted.indexOf(id) !== index;
    });
    out.outsideBox = out.mobile ? [] : Array.prototype.filter.call(
      document.querySelectorAll("main .panel, main .composer"),
      function (el) {
        if (!shown(el) || el.classList.contains("box")) return false;
        // Send work is the one non-panel section and keeps its own slot.
        if (el.dataset.dock === COMPOSE) return false;
        return !el.closest(".box");
      }).map(name);
    out.allBoxes = Array.prototype.slice.call(
      document.querySelectorAll("#left > .panel.box")).map(name);
    out.hiddenBoxes = Array.prototype.filter.call(
      document.querySelectorAll("#left > .panel.box"),
      function (el) { return !shown(el); }).map(name);
    out.overlaps = [];
    for (var i = 0; i < out.sections.length; i++)
      for (var j = i + 1; j < out.sections.length; j++)
        if (hit(out.sections[i].rect, out.sections[j].rect))
          out.overlaps.push(out.sections[i].id + " overlaps " +
                            out.sections[j].id);
    out.overflowMain = main.scrollWidth - main.clientWidth;
    out.overflowDoc = document.documentElement.scrollWidth -
                      document.documentElement.clientWidth;
    out.dockH = main.clientHeight;
    out.dockScrollH = main.scrollHeight;
    out.pageScrollH = document.scrollingElement.scrollHeight;
    out.pageClientH = document.documentElement.clientHeight;
    out.pageScrollW = document.scrollingElement.scrollWidth;
    out.pageClientW = document.documentElement.clientWidth;
    out.mobileTabs = Array.prototype.slice.call(
      document.querySelectorAll("#mobile-tabs [data-mobile-tab]"))
      .map(function (el) { return el.dataset.mobileTab; });
    // The paint set the dock state promises. Box membership is the paint
    // condition, so an unboxed panel is expected to be absent everywhere.
    if (typeof dock !== "undefined" && typeof WORKSPACE_PANELS !== "undefined") {
      // The mobile deck lists every panel once (Send work included) whatever
      // its workspace, box or hide flag; desktop still paints box members.
      out.expected = out.mobile ? WORKSPACE_PANELS.slice()
        : WORKSPACE_PANELS.filter(function (id) {
            // Paint is gated on box membership, so an unboxed panel (Logs
            // until the human opts in) is expected to be absent everywhere.
            return panelVisible(dock.hidden, id) &&
                   (id === COMPOSE || !!boxForPanel(id));
          });
      out.expectedSections = out.mobile ? []
        : (dock.boxes || []).filter(function (id) {
            return boxVisible(id);
          }).concat(dock.hidden[COMPOSE] ? [] : [COMPOSE]);
    }
  } catch (e) { out.errors.push(String(e && e.stack || e)); }
  var pre = document.createElement("pre");
  pre.id = "geom";
  pre.textContent = JSON.stringify(out);
  document.body.appendChild(pre);
}, 600);
</script>"""


WIDTH_SCENARIO = r"""
<script>
setTimeout(function () {
  var out = {errors: [], states: {}};
  function n(v) { return Math.round(v * 100) / 100; }
  function rect(el) {
    var b = el.getBoundingClientRect();
    return {x: n(b.x), y: n(b.y), w: n(b.width), h: n(b.height),
            right: n(b.right), bottom: n(b.bottom)};
  }
  function shown(el) {
    if (!el) return false;
    var cs = getComputedStyle(el);
    var b = el.getBoundingClientRect();
    return cs.display !== "none" && cs.visibility !== "hidden" &&
           b.width > 1 && b.height > 1;
  }
  function name(el) { return el.dataset.panel || el.dataset.dock || el.id; }
  function bandOf(main) {
    var cs = getComputedStyle(main);
    return {w: n(main.clientWidth - parseFloat(cs.paddingLeft) -
                 parseFloat(cs.paddingRight)),
            h: n(main.clientHeight - parseFloat(cs.paddingTop) -
                 parseFloat(cs.paddingBottom)),
            gap: parseFloat(cs.columnGap) || 0};
  }
  function sections() {
    return Array.prototype.filter.call(
      document.querySelectorAll("#left > .panel.box, main > .composer"),
      shown);
  }
  function snap(tag) {
    var main = document.querySelector("main");
    out.states[tag] = {
      vw: window.innerWidth,
      band: bandOf(main),
      sections: sections().map(function (el) {
        var box = el.classList.contains("box");
        var body = box ? el.querySelector(".box-body") : null;
        return {id: name(el), box: box, rect: rect(el),
                body: body ? rect(body) : null,
                gap: body ? (parseFloat(getComputedStyle(body).rowGap) || 0) : 0,
                members: (box ? Array.prototype.filter.call(
                  el.querySelectorAll(".box-body > .panel, .box-body > .composer"),
                  function (child) { return shown(child); }) : [])
                  .map(function (child) {
                    return {id: name(child), rect: rect(child)};
                  })};
      }),
      pages: Array.prototype.filter.call(
        document.querySelectorAll(".mobile-page"), shown).map(function (el) {
          return {id: name(el), rect: rect(el)};
        }),
      overflowMain: main.scrollWidth - main.clientWidth,
      overflowDoc: document.documentElement.scrollWidth -
                   document.documentElement.clientWidth,
      dockH: main.clientHeight,
      dockScrollH: main.scrollHeight,
      pageScrollH: document.scrollingElement.scrollHeight,
      pageClientH: document.documentElement.clientHeight,
      pageScrollW: document.scrollingElement.scrollWidth,
      pageClientW: document.documentElement.clientWidth,
    };
  }
  function setWidth(id, value) {
    var btn = document.querySelector(
      '[data-panel-width="' + id + '"] [data-width="' + value + '"]');
    if (!btn) throw new Error("no width button " + id + "=" + value);
    btn.click();
  }
  // Fixture isolation only: the pair comparison needs exactly two sections in
  // the band, so the third container and Send work are taken out of flow. They
  // are put back before the next state is measured.
  function isolate(ids) {
    // The gate dissolves boxes, so hiding one here would hide its member
    // pages; the mobile page width check needs the whole deck.
    if (document.body.classList.contains("mobile-shell")) return;
    Array.prototype.forEach.call(
      document.querySelectorAll("#left > .panel.box, main > .composer"),
      function (el) {
        var id = name(el);
        el.style.display = ids.indexOf(id) >= 0 ? "" : "none";
      });
  }
  function restore() {
    if (document.body.classList.contains("mobile-shell")) return;
    isolate(["box1", "box2", "compose"]);
  }
  try {
    restore();
    setWidth("box1", "flex"); setWidth("box2", "flex");
    setWidth("compose", "flex");
    snap("all-flex");
    ["30", "40", "50"].forEach(function (pct) {
      setWidth("compose", pct); snap("compose" + pct);
    });
    setWidth("compose", "flex"); snap("compose-back");
    ["30", "40", "50"].forEach(function (pct) {
      setWidth("box1", pct);
      // The pinned container's members must reflow to its new width at the
      // same heights: read them off the same snapshot.
      snap("box" + pct);
    });
    setWidth("box1", "flex"); snap("box-back");

    // Two sections only: pinning both containers at 50% must reproduce the
    // flex pair, exactly like two flex panels did before the box model.
    isolate(["box1", "box2"]);
    snap("pair-flex");
    setWidth("box1", "50"); setWidth("box2", "50");
    snap("pair50");
    setWidth("box1", "flex"); setWidth("box2", "flex");
    restore();

    // Send work is the one non-panel section: its own width control moves it
    // and leaves the containers on the same band.
    setWidth("compose", "30"); snap("compose30-wide");
    setWidth("compose", "flex");
  } catch (e) { out.errors.push(String(e && e.stack || e)); }
  var pre = document.createElement("pre");
  pre.id = "scenario";
  pre.textContent = JSON.stringify(out);
  document.body.appendChild(pre);
}, 1200);
</script>"""

# Retired Result panel + Respond tab coverage. The saved payload still names
# the retired "result" id (order, placement and a container that held only
# it): the dock must drop it without leaving an empty pane. Then a needs_input
# message lights the Respond tab and renders the short ask with details
# collapsed, and the header mirrors the cue while Send work is hidden.
REVEAL_SEED = """<script>
try {
  localStorage.setItem("agents.dock.v1", JSON.stringify({
    rev: 8, workspace: "w1",
    order: ["follow", "result", "inbox", "outbox", "notes"],
    placement: { follow: "w1", result: "w2", inbox: "w1", outbox: "w1",
                 notes: "w1" },
    boxes: ["box1", "box2"],
    boxPlacement: { box1: "w1", box2: "w2" },
    boxParent: { follow: "box1", inbox: "box1", outbox: "box1",
                 notes: "box1", result: "box2" },
    hiddenWs: { w1: {}, w2: {}, w3: {}, w4: {} },
    notesSeen: true
  }));
} catch (e) {}
</script>"""

REVEAL_SCENARIO = r"""
<script>
setTimeout(function () {
  var out = {};
  try {
    out.resultPanelGone = !document.querySelector('#left .panel[data-panel="result"]');
    out.orphanBoxDropped = (dock.boxes || []).indexOf("box2") < 0;
    out.resultNotInOrder = (dock.order || []).indexOf("result") < 0;
    out.composeTabs = Array.prototype.map.call(
      document.querySelectorAll("#compose-tabs [data-compose-tab]"),
      function (el) { return el.dataset.composeTab; });
    // Resting state: nothing waiting, so only New is offered in the header.
    out.restingTabs = Array.prototype.filter.call(
      document.querySelectorAll("#compose-tabs [data-compose-tab]"),
      function (el) { return !el.hidden; }).map(function (el) {
        return el.dataset.composeTab;
      });
    out.restingRespondHidden = !!document.querySelector("#compose-tab-respond").hidden;
    out.respondEmptyServed = !!document.querySelector("#respond-empty");
    var msg = { id: "msg_probe", state: "needs_input", subject: "Probe task",
                body: "Long body text with background and links.", attempts: 1,
                created_at: "2026-12-26T00:00:00Z" };
    state.overview = { supervisor: {}, agents: [], active: [], messages: [msg],
                       stale_after: 0, counts: {} };
    respondSelectedMessage = msg;
    respondSelectedId = msg.id;
    respondDetails.set(msg.id, { attempts: 1, full: msg,
      result: { status: "blocked", summary: "Why it is blocked.",
                explanation: "More explanation text.",
                questions: ["Short ask? Detail after.", "Second question?"] } });
    setComposeTab("respond");
    renderRespond();
    var tab = document.querySelector("#compose-tab-respond");
    var badge = document.querySelector("#respond-badge");
    var cue = document.querySelector("#respond-cue");
    out.tabNeeds = !!(tab && tab.classList.contains("needs"));
    out.tabCurrent = tab ? (tab.getAttribute("aria-current") || "") : "";
    out.badge = badge ? badge.textContent : "";
    out.badgeShown = !!(badge && !badge.hidden);
    out.cue = cue ? cue.textContent : "";
    out.cueShown = !!(cue && !cue.hidden);
    var ask = document.querySelector("#d-answer .answer-ask");
    out.ask = ask ? ask.textContent : "";
    var details = document.querySelector("#d-answer details");
    out.detailsOpen = details ? details.hasAttribute("open") : null;
    out.detailsText = details ? details.textContent : "";
    out.hasAnswerForm = !!document.querySelector("#d-answer textarea");
    // Attention stays in the header when Send work is hidden on this workspace.
    hidePanel("compose");
    var add = document.querySelector("#dock-add-panel");
    out.hiddenCue = !!(add && add.classList.contains("needs"));
    hidePanel("compose");
    showPanel("compose");
    out.restoredCue = !!(add && add.classList.contains("needs"));
    // Answering the last waiting item hides the tab at once and falls back
    // to New, matching a fresh zero-waiting load (no lingering sent entry).
    answeredMessages.set(msg.id, { text: "Answered.", attempts: 1 });
    state.overview.messages = [];
    renderRespond();
    out.answeredTabHidden = tab.hidden;
    out.answeredEntry = !!document.querySelector("#d-answer .answer-box.answered");
    out.answeredActiveTab = composeTab;
    out.answeredSendPaneShown = !document.querySelector("#compose-pane-send").hidden;
    out.answeredRespondPaneHidden = document.querySelector("#compose-pane-respond").hidden;
    answeredMessages.clear();
    respondSelectedId = "";
    respondSelectedMessage = null;
    renderRespond();
    out.droppedTabHidden = tab.hidden;
    out.droppedActiveTab = composeTab;
    out.droppedSendPaneShown = !document.querySelector("#compose-pane-send").hidden;
  } catch (e) { out.error = String(e && e.stack || e); }
  var pre = document.createElement("pre");
  pre.id = "scenario";
  pre.textContent = JSON.stringify(out);
  document.body.appendChild(pre);
}, 900);
</script>"""


# Interact (Send work) sharing a Box with another panel: the regression this
# scenario pins is the 10px height delta that came from the composer having no
# .panel-body and a stripped top padding while its siblings kept .panel's
# padding and body chain. A single fixture covers the pair, pinned container
# widths, Interact alone in a Box, unboxed Interact and its scroll chain.
INTERACT_SEED = """<script>
try { localStorage.setItem("agents.dock.v1", JSON.stringify({
  rev: 3,
  workspace: "w1",
  order: ["queue", "inbox"],
  placement: { queue: "w1", inbox: "w1", compose: "w1" },
  boxes: ["box1", "box2"],
  boxPlacement: { box1: "w1", box2: "w1" },
  boxAt: { box1: 0, box2: 1 },
  boxParent: { queue: "box1", compose: "box1", inbox: "box2" },
  hiddenWs: { w1: {}, w2: {}, w3: {}, w4: {} }
})); } catch (e) {}
</script>"""

INTERACT_SCENARIO = r"""
<script>
setTimeout(function () {
  var out = {errors: [], states: {}};
  function n(v) { return Math.round(v * 100) / 100; }
  function rect(el) {
    var b = el.getBoundingClientRect();
    return {x: n(b.x), y: n(b.y), w: n(b.width), h: n(b.height),
            right: n(b.right), bottom: n(b.bottom)};
  }
  function shown(el) {
    if (!el) return false;
    var cs = getComputedStyle(el);
    var b = el.getBoundingClientRect();
    return cs.display !== "none" && cs.visibility !== "hidden" &&
           b.width > 1 && b.height > 1;
  }
  function members(box) {
    if (!box) return [];
    return Array.prototype.filter.call(
      box.querySelectorAll(".box-body > .panel, .box-body > .composer"),
      shown).map(function (el) {
        return {id: el.dataset.panel || el.dataset.dock || el.id,
                rect: rect(el), paddingTop: getComputedStyle(el).paddingTop};
      });
  }
  function bandOf(main) {
    var cs = getComputedStyle(main);
    return {w: n(main.clientWidth - parseFloat(cs.paddingLeft) -
                 parseFloat(cs.paddingRight)),
            h: n(main.clientHeight - parseFloat(cs.paddingTop) -
                 parseFloat(cs.paddingBottom)),
            gap: parseFloat(cs.columnGap) || 0};
  }
  function snap(tag) {
    var box = document.querySelector('#left .box[data-panel="box1"]');
    var body = box ? box.querySelector(".box-body") : null;
    var main = document.querySelector("main");
    var compose = document.querySelector("#compose-panel");
    out.states[tag] = {
      box: box && shown(box) ? rect(box) : null,
      body: body && shown(body) ? rect(body) : null,
      gap: body ? (parseFloat(getComputedStyle(body).rowGap) || 0) : 0,
      members: members(box),
      compose: compose && shown(compose) ? rect(compose) : null,
      composeInBox: !!(compose && compose.closest(".box")),
      band: bandOf(main),
      overflowDoc: document.documentElement.scrollWidth -
                   document.documentElement.clientWidth
    };
  }
  function setWidth(id, value) {
    var btn = document.querySelector(
      '#left .box[data-panel="' + id + '"] [data-panel-width="' + id +
      '"] [data-width="' + value + '"]');
    if (!btn) throw new Error("no width button " + id + "=" + value);
    btn.click();
  }
  try {
    snap("pair-flex");
    ["30", "40", "50"].forEach(function (pct) {
      setWidth("box1", pct);
      snap("box1-" + pct);
    });
    setWidth("box1", "flex");

    // Long content must scroll inside Interact's own .panel-body while the
    // head stays pinned above the scrollport.
    var panel = document.querySelector("#compose-panel");
    var paneBody = panel.querySelector(":scope > .panel-body");
    var head = panel.querySelector(":scope > .panel-head");
    var tall = document.createElement("div");
    tall.style.height = "1600px";
    document.querySelector("#compose-pane-send").appendChild(tall);
    var headTopBefore = head ? n(head.getBoundingClientRect().top) : null;
    var scrolled = false;
    var scrollH = 0, clientH = 0, overflowY = "";
    if (paneBody) {
      overflowY = getComputedStyle(paneBody).overflowY;
      scrollH = n(paneBody.scrollHeight);
      clientH = n(paneBody.clientHeight);
      paneBody.scrollTop = 500;
      scrolled = paneBody.scrollTop > 0;
    }
    out.scroll = {
      bodyFound: !!paneBody,
      overflowY: overflowY,
      scrollH: scrollH,
      clientH: clientH,
      scrolled: scrolled,
      headTopBefore: headTopBefore,
      headTopAfter: head ? n(head.getBoundingClientRect().top) : null,
      panelScrollTop: n(panel.scrollTop),
      panes: ["send", "respond", "review", "answer"].filter(function (t) {
        return !!(paneBody && paneBody.querySelector("#compose-pane-" + t));
      })
    };
    tall.remove();
    if (paneBody) paneBody.scrollTop = 0;

    // The four section tabs still toggle their panes through the wrapper.
    var reviewTab = document.querySelector("#compose-tab-review");
    if (reviewTab) reviewTab.hidden = false;
    var toReview = typeof setComposeTab === "function" &&
                   setComposeTab("review");
    var reviewShown = !document.querySelector("#compose-pane-review").hidden;
    var sendHidden = document.querySelector("#compose-pane-send").hidden;
    var backToSend = typeof setComposeTab === "function" &&
                     setComposeTab("send");
    out.tabs = {toReview: !!toReview, reviewShown: reviewShown,
                sendHidden: sendHidden, backToSend: !!backToSend,
                sendShown: !document.querySelector("#compose-pane-send").hidden,
                respondHidden: document.querySelector("#compose-pane-respond").hidden,
                answerHidden: document.querySelector("#compose-pane-answer").hidden};

    // Interact alone in a Box still fills the container body.
    movePanelIntoBox("queue", "box2");
    snap("alone");
    // Closing the Box unboxes Interact back to its dock slot.
    removeBox("box1");
    snap("unboxed");
    // A pinned width on unboxed Interact changes width only.
    if (typeof applyPanelWidth === "function") {
      applyPanelWidth("compose", "30");
      snap("unboxed-30");
      applyPanelWidth("compose", "flex");
    }
  } catch (e) { out.errors.push(String(e && e.stack || e)); }
  var pre = document.createElement("pre");
  pre.id = "interact";
  pre.textContent = JSON.stringify(out);
  document.body.appendChild(pre);
}, 1200);
</script>"""


def check_interact_box(tag, data, desktop, failures):
    """Interact in a Box computes the same slice as any sibling panel."""
    if data.get("errors"):
        failures.append("%s interact: probe error %r"
                        % (tag, data["errors"]))
        return ""
    if not desktop:
        # Mobile/stacked presentation is covered by the box/deck checks; this
        # fixture only asserts the desktop flex/box geometry above.
        return "stacked/mobile fixture booted"
    states = data.get("states") or {}
    pair = states.get("pair-flex")
    if not pair or not pair.get("compose") or len(pair.get("members") or []) != 2:
        failures.append("%s interact pair: fixture did not render a two-panel "
                        "box (members %r)"
                        % (tag, [m["id"] for m in (pair or {}).get(
                            "members") or []]))
        return ""
    facts = []
    ids = [m["id"] for m in pair["members"]]
    if "compose" not in ids:
        failures.append("%s interact pair: Interact is not a member (%r)"
                        % (tag, ids))
        return ""
    base_h = pair["compose"]["h"] if pair.get("compose") else None
    base_box_w = pair["box"]["w"]
    base_box_h = pair["box"]["h"]

    def check_pair(label, st):
        members = st.get("members") or []
        if len(members) != 2:
            failures.append("%s %s: members %r" % (tag, label,
                                                   [m["id"] for m in members]))
            return
        heights = [m["rect"]["h"] for m in members]
        if max(heights) - min(heights) >= 1:
            failures.append("%s %s: Interact and sibling heights differ %r "
                            "(delta %r)" % (tag, label, heights,
                                            max(heights) - min(heights)))
        body = st.get("body")
        if body:
            filled = sum(heights) + st["gap"] * (len(heights) - 1)
            if abs(filled - body["h"]) > 1:
                failures.append("%s %s: stack fills %r of %r body"
                                % (tag, label, filled, body["h"]))
        for member in members:
            if abs(member["rect"]["w"] - body["w"]) > 1:
                failures.append("%s %s: %s width %r != body %r"
                                % (tag, label, member["id"],
                                   member["rect"]["w"], body["w"]))
        compose_h = st["compose"]["h"]
        if abs(compose_h - base_h) >= 1:
            failures.append("%s %s: Interact height moved with width (%r -> "
                            "%r)" % (tag, label, base_h, compose_h))
        if abs(st["box"]["h"] - base_box_h) >= 1:
            failures.append("%s %s: container height moved with width (%r -> "
                            "%r)" % (tag, label, base_box_h, st["box"]["h"]))

    check_pair("pair-flex", pair)
    band = pair["band"]["w"]
    gap = pair["band"].get("gap", 12)
    for pct in ("30", "40", "50"):
        st = states.get("box1-" + pct)
        if not st:
            failures.append("%s box1-%s: state missing" % (tag, pct))
            continue
        check_pair("box1-" + pct, st)
        if st["box"]:
            want = (int(pct) / 100.0) * band - gap / 2
            if abs(st["box"]["w"] - want) > 1.5:
                failures.append("%s box1-%s: width %r, expected %r"
                                % (tag, pct, st["box"]["w"], want))
            if pct != "50" and st["box"]["w"] >= base_box_w - 1:
                failures.append("%s box1-%s: pinned width did not shrink the "
                                "container (%r vs %r)"
                                % (tag, pct, st["box"]["w"], base_box_w))
    facts.append("pair heights %r" % [m["rect"]["h"]
                                      for m in pair["members"]])
    facts.append("pinned heights %r" % [
        [m["rect"]["h"] for m in (states.get("box1-" + p) or {}).get(
            "members") or []] for p in ("30", "40", "50")])

    alone = states.get("alone") or {}
    alone_members = alone.get("members") or []
    alone_body = alone.get("body")
    if [m["id"] for m in alone_members] != ["compose"]:
        failures.append("%s alone: Box members %r, expected Interact alone"
                        % (tag, [m["id"] for m in alone_members]))
    elif not alone_body or abs(alone_members[0]["rect"]["h"] -
                               alone_body["h"]) > 1:
        failures.append("%s alone: Interact %r does not fill the %r body"
                        % (tag, (alone_members[0]["rect"]["h"]
                                 if alone_members else None),
                           alone_body and alone_body["h"]))
    else:
        facts.append("alone fills body %r" % alone_members[0]["rect"]["h"])

    unboxed = states.get("unboxed") or {}
    compose = unboxed.get("compose")
    if not compose or unboxed.get("composeInBox"):
        failures.append("%s unboxed: Interact did not return to its dock slot"
                        % tag)
    elif abs(compose["h"] - unboxed["band"]["h"]) > 1:
        failures.append("%s unboxed: Interact height %r != dock band %r"
                        % (tag, compose["h"], unboxed["band"]["h"]))
    else:
        facts.append("unboxed band height %r" % compose["h"])
    pinned = states.get("unboxed-30") or {}
    pcompose = pinned.get("compose")
    if pcompose and compose:
        if abs(pcompose["h"] - compose["h"]) > 1:
            failures.append("%s unboxed-30: pinned width moved height (%r -> "
                            "%r)" % (tag, compose["h"], pcompose["h"]))
        if pcompose["w"] >= compose["w"] - 1:
            failures.append("%s unboxed-30: pinned width did not shrink (%r "
                            "vs %r)" % (tag, pcompose["w"], compose["w"]))
        else:
            facts.append("pinned width %r height %r"
                         % (pcompose["w"], pcompose["h"]))
    scroll = data.get("scroll") or {}
    if not scroll.get("bodyFound"):
        failures.append("%s scroll: Interact has no .panel-body scrollport"
                        % tag)
    else:
        if scroll.get("overflowY") not in ("auto", "scroll"):
            failures.append("%s scroll: panel-body overflow-y %r"
                            % (tag, scroll.get("overflowY")))
        if scroll.get("scrollH", 0) <= scroll.get("clientH", 0):
            failures.append("%s scroll: tall content did not overflow "
                            "(scrollH %r <= clientH %r)"
                            % (tag, scroll.get("scrollH"),
                               scroll.get("clientH")))
        if not scroll.get("scrolled"):
            failures.append("%s scroll: panel-body did not scroll" % tag)
        if scroll.get("headTopAfter") is None or abs(
                scroll["headTopAfter"] - scroll["headTopBefore"]) > 1:
            failures.append("%s scroll: head moved while the pane scrolled "
                            "(%r -> %r)" % (tag, scroll.get("headTopBefore"),
                                            scroll.get("headTopAfter")))
        if len(scroll.get("panes") or []) != 4:
            failures.append("%s scroll: panes outside the scroll body %r"
                            % (tag, scroll.get("panes")))
        facts.append("scroll body %r/%r head fixed"
                     % (scroll.get("scrollH"), scroll.get("clientH")))
    tabs = data.get("tabs") or {}
    for key, label in (("toReview", "review tab did not switch"),
                       ("reviewShown", "review pane stayed hidden"),
                       ("sendHidden", "New pane stayed visible on Review"),
                       ("backToSend", "New tab did not switch back"),
                       ("sendShown", "New pane stayed hidden"),
                       ("respondHidden", "Respond pane leaked on New"),
                       ("answerHidden", "Answer pane leaked on New")):
        if not tabs.get(key):
            failures.append("%s tabs: %s" % (tag, label))
    if pair.get("overflowDoc", 0) > 1:
        failures.append("%s interact: horizontal overflow %r"
                        % (tag, pair.get("overflowDoc")))
    return "; ".join(facts)


def measure(browser, page, size, marker="geom", budget=6000):
    run = panel_chrome.run(
        browser,
        ["--headless", "--disable-gpu", "--no-sandbox",
         "--window-size=" + size, "--virtual-time-budget=" + str(budget),
         "--dump-dom", "file://" + page], timeout=120)
    match = re.search(r'<pre[^>]*id="' + marker + r'"[^>]*>(.*?)</pre>',
                      run.stdout, re.S)
    if not match:
        raise SystemExit("no %s probe in the DOM dump for %s" % (marker, size))
    data = json.loads(html.unescape(match.group(1)))
    if data.get("error"):
        raise SystemExit("%s probe failed for %s: %s"
                         % (marker, size, data["error"]))
    return data


def _overlap(a, b):
    return (a["x"] < b["right"] - 1 and b["x"] < a["right"] - 1 and
            a["y"] < b["bottom"] - 1 and b["y"] < a["bottom"] - 1)


def _stack(tag, label, section, failures):
    """Members are equal slices of the container body, one column, no overlap.

    Desktop only: the body is the stack and every member is bounded to its
    slice. On a phone the container is a page and its members flow at natural
    height inside the page's own scroller, so `_mobile_stack` checks them.
    """
    body = section["body"]
    kids = section["members"]
    if not body:
        failures.append("%s %s: container has no body box" % (tag, label))
        return
    if not kids:
        failures.append("%s %s: painted container stacks no panels"
                        % (tag, label))
        return
    first = kids[0]["rect"]
    if abs(first["y"] - body["y"]) > 2:
        failures.append("%s %s: the first member starts %rpx below the body "
                        "top %r" % (tag, label, first["y"] - body["y"],
                                    body["y"]))
    heights = [m["rect"]["h"] for m in kids]
    if max(heights) - min(heights) > 2:
        failures.append("%s %s: members are not equal slices of the stack "
                        "(%r)" % (tag, label, heights))
    for member in kids:
        r = member["rect"]
        if abs(r["w"] - body["w"]) > 1:
            failures.append("%s %s: %s is %rpx wide inside a %rpx body"
                            % (tag, label, member["id"], r["w"], body["w"]))
        if abs(r["x"] - body["x"]) > 1:
            failures.append("%s %s: %s is indented %rpx from the body edge"
                            % (tag, label, member["id"], r["x"] - body["x"]))
        if (r["x"] < section["rect"]["x"] - 1 or
                r["right"] > section["rect"]["right"] + 1):
            failures.append("%s %s: %s paints outside its container (%r)"
                            % (tag, label, member["id"], r))
        if (r["y"] < section["rect"]["y"] - 1 or
                r["bottom"] > section["rect"]["bottom"] + 1):
            failures.append("%s %s: %s paints past the container band (%r)"
                            % (tag, label, member["id"], r))
    for i in range(len(kids)):
        for j in range(i + 1, len(kids)):
            if _overlap(kids[i]["rect"], kids[j]["rect"]):
                failures.append("%s %s: %s and %s overlap"
                                % (tag, label, kids[i]["id"], kids[j]["id"]))
    gap = section["gap"]
    filled = sum(heights) + (len(kids) - 1) * gap
    if abs(filled - body["h"]) > 2:
        failures.append("%s %s: the stack fills %rpx of its %rpx body "
                        "(gap %r)" % (tag, label, filled, body["h"], gap))


def _mobile_stack(tag, label, section, failures):
    """A phone page flows its members at natural height inside its scroller."""
    body = section["body"]
    kids = section["members"]
    if not body or not kids:
        return
    for member in kids:
        r = member["rect"]
        if r["w"] > body["w"] + 1:
            failures.append("%s %s: %s is %rpx wide on a %rpx page"
                            % (tag, label, member["id"], r["w"], body["w"]))
        if (r["x"] < section["rect"]["x"] - 1 or
                r["right"] > section["rect"]["right"] + 1):
            failures.append("%s %s: %s paints outside its page (%r)"
                            % (tag, label, member["id"], r))
    for i in range(len(kids)):
        for j in range(i + 1, len(kids)):
            if _overlap(kids[i]["rect"], kids[j]["rect"]):
                failures.append("%s %s: %s and %s overlap"
                                % (tag, label, kids[i]["id"], kids[j]["id"]))


def check_dock(tag, data, desktop, failures):
    """Containers and Send work share one band; panels only live in them."""
    if data["errors"]:
        failures.append("%s: probe error %r" % (tag, data["errors"]))
    if data["heightControls"] != 0:
        failures.append("%s: %d height controls still rendered"
                        % (tag, data["heightControls"]))
    if data["heightState"]:
        failures.append("%s: half/full height state painted on %r"
                        % (tag, data["heightState"]))
    if data["persistedHasHeights"] or data["dockHasHeights"]:
        failures.append("%s: heights map still persisted or held in state"
                        % tag)
    if data["hasResultPanel"]:
        failures.append("%s: the retired Result dock panel is still rendered"
                        % tag)
    if not data["consoleInFollow"]:
        failures.append("%s: the Following console is not rendered" % tag)
    if data.get("composeTabs") != ["send", "respond"]:
        failures.append("%s: Send work tabs are %r"
                        % (tag, data.get("composeTabs")))
    if data["duplicates"]:
        failures.append("%s: a panel painted twice %r"
                        % (tag, data["duplicates"]))
    if data["outsideBox"]:
        failures.append("%s: panels paint outside a container %r"
                        % (tag, data["outsideBox"]))
    if data["mobile"] and not data.get("pages"):
        failures.append("%s: no panel page paints" % tag)
    if sorted(data["painted"]) != sorted(data.get("expected", [])):
        failures.append("%s: painted set %r does not match the dock state %r"
                        % (tag, sorted(data["painted"]),
                           sorted(data.get("expected", []))))
    painted_ids = [s["id"] for s in data["sections"]]
    if sorted(painted_ids) != sorted(data.get("expectedSections", [])):
        failures.append("%s: dock sections %r do not match the state %r"
                        % (tag, painted_ids, data.get("expectedSections")))
    if data["overlaps"]:
        failures.append("%s: dock sections overlap (%r)"
                        % (tag, data["overlaps"]))
    if data["overflowDoc"] > 1:
        failures.append("%s: the page overflows horizontally (%dpx)"
                        % (tag, data["overflowDoc"]))
    if not data["sections"] and not data["mobile"]:
        failures.append("%s: no dock section paints" % tag)
        return ""
    for section in data["sections"]:
        if not section["box"]:
            continue
        if desktop:
            _stack(tag, section["id"], section, failures)
        else:
            _mobile_stack(tag, section["id"], section, failures)
    evidence = []
    if desktop:
        tops = [s["rect"]["y"] for s in data["sections"]]
        heights = [s["rect"]["h"] for s in data["sections"]]
        if max(tops) - min(tops) > 2:
            failures.append("%s: dock sections start on different tops %r"
                            % (tag, tops))
        if max(heights) - min(heights) > 2:
            failures.append("%s: dock sections have different band heights %r"
                            % (tag, heights))
        if data["overflowMain"] > 1:
            failures.append("%s: the dock band overflows main (%dpx)"
                            % (tag, data["overflowMain"]))
        if data["dockScrollH"] > data["dockH"] + 1:
            failures.append("%s: the dock band needs its own vertical scroll "
                            "(%r > %r)" % (tag, data["dockScrollH"],
                                           data["dockH"]))
        if data["pageScrollH"] > data["pageClientH"] + 1:
            failures.append("%s: the page scrolls vertically (%r > %r)"
                            % (tag, data["pageScrollH"],
                               data["pageClientH"]))
        if data["hiddenBoxes"]:
            evidence.append("hidden containers " + repr(data["hiddenBoxes"]))
        members = sum(len(s["members"]) for s in data["sections"] if s["box"])
        evidence.insert(0, "band %rx%r gap %r; %d sections, %d members"
                        % (data["band"]["w"], data["band"]["h"],
                           data["band"]["gap"], len(data["sections"]), members))
        for section in data["sections"]:
            evidence.append("%s %rx%r at (%r,%r) stacks %r"
                            % (section["id"], section["rect"]["w"],
                               section["rect"]["h"], section["rect"]["x"],
                               section["rect"]["y"],
                               [m["id"] for m in section["members"]]))
    else:
        # Mobile: every panel is one viewport-wide page of the swipe strip and
        # no box paints a page or a frame.
        if not data["mobile"]:
            failures.append("%s: not the mobile shell at this width" % tag)
        vw = data["vw"]
        page_ids = [p["id"] for p in data.get("pages") or []]
        for page in data.get("pages") or []:
            r = page["rect"]
            if abs(r["w"] - vw) > 1:
                failures.append("%s: %s is %rpx, the %dpx page is the viewport"
                                % (tag, page["id"], r["w"], vw))
            extra = r["x"] % vw
            if extra > 1 and vw - extra > 1:
                failures.append("%s: %s starts %rpx into a page, not on a page "
                                "boundary" % (tag, page["id"], extra))
        deck = [p["id"] for p in sorted(data.get("pages") or [],
                                        key=lambda p: p["order"])]
        if data["mobileTabs"] != deck:
            failures.append("%s: the strip tabs %r do not match the deck %r"
                            % (tag, data["mobileTabs"], deck))
        if data["overflowMain"] % max(1, vw) > 1:
            failures.append("%s: the swipe strip is not whole pages (overflow "
                            "%rpx, %dpx viewport)"
                            % (tag, data["overflowMain"], vw))
        if data["pageScrollW"] > data["pageClientW"] + 1:
            failures.append("%s: the document scrolls horizontally (%r > %r)"
                            % (tag, data["pageScrollW"], data["pageClientW"]))
        if data["pageScrollH"] > data["pageClientH"] + 1:
            failures.append("%s: the page scrolls vertically (%r > %r)"
                            % (tag, data["pageScrollH"], data["pageClientH"]))
        evidence.append("strip %d panel pages of %dpx; overflow main %rpx"
                        % (len(data.get("pages") or []), vw,
                           data["overflowMain"]))
    return "; ".join(evidence)


def _section(state, sid):
    for section in state["sections"]:
        if section["id"] == sid:
            return section
    return None


def _row_fill(state):
    """Sum of section widths plus the inter-section gaps, against the band."""
    gap = state["band"]["gap"]
    widths = [s["rect"]["w"] for s in state["sections"]]
    total = sum(widths) + (len(widths) - 1) * gap
    return total, state["band"]["w"], len(widths)


def check_width_control(tag, data, desktop, failures):
    """The width control moves width only, and keeps its band."""
    if data["errors"]:
        failures.append("%s: width probe error %r" % (tag, data["errors"]))
        return ""
    states = data["states"]
    base = states["all-flex"]
    band = base["band"]["w"]
    gap = base["band"]["gap"]
    facts = ["band %r gap %r" % (band, gap)]

    for name in ("all-flex", "compose30", "compose40", "compose50",
                 "compose-back", "box30", "box40", "box50", "box-back",
                 "compose30-wide"):
        if name not in states:
            failures.append("%s %s: state was not measured" % (tag, name))
            return "; ".join(facts)
    base_compose = _section(base, "compose")
    base_box1 = _section(base, "box1")
    base_box2 = _section(base, "box2")
    if desktop and not (base_compose and base_box1 and base_box2):
        failures.append("%s all-flex: the fixture did not paint box1, box2 and "
                        "Send work (sections %r)"
                        % (tag, [s["id"] for s in base["sections"]]))
        return "; ".join(facts)
    if desktop:
        if abs(base_box1["rect"]["w"] - base_box2["rect"]["w"]) > 1:
            failures.append("%s all-flex: two flex containers are not equal "
                            "width (%r/%r)"
                            % (tag, base_box1["rect"]["w"],
                               base_box2["rect"]["w"]))
        fill, want, count = _row_fill(base)
        if abs(fill - want) > 2:
            failures.append("%s all-flex: %d sections fill %rpx of the %rpx "
                            "band" % (tag, count, fill, want))
    base_height = base_compose["rect"]["h"] if base_compose else 0

    def common(st, label):
        # A phone puts one page per section in a horizontal strip, so the band
        # top/height and row-fill identities only apply at desktop.
        if desktop:
            tops = [s["rect"]["y"] for s in st["sections"]]
            if max(tops) - min(tops) > 2:
                failures.append("%s %s: sections are not on one band top %r"
                                % (tag, label, tops))
            heights = [s["rect"]["h"] for s in st["sections"]]
            if max(heights) - min(heights) > 2:
                failures.append("%s %s: sections are not one band height %r"
                                % (tag, label, heights))
            for sid in ("compose", "box1", "box2"):
                sec = _section(st, sid)
                if sec is None:
                    failures.append("%s %s: %s left the band"
                                    % (tag, label, sid))
                elif abs(sec["rect"]["h"] - base_height) > 1:
                    failures.append("%s %s: %s height moved with width "
                                    "(%r -> %r)"
                                    % (tag, label, sid, base_height,
                                       sec["rect"]["h"]))
            fill, want, count = _row_fill(st)
            if abs(fill - want) > 2:
                failures.append("%s %s: %d sections fill %rpx of the %rpx band"
                                % (tag, label, count, fill, want))
        if st["overflowMain"] > 1 or st["overflowDoc"] > 1:
            failures.append("%s %s: horizontal overflow main=%r doc=%r"
                            % (tag, label, st["overflowMain"],
                               st["overflowDoc"]))
        if st["pageScrollW"] > st["pageClientW"] + 1:
            failures.append("%s %s: the page scrolls horizontally (%r > %r)"
                            % (tag, label, st["pageScrollW"],
                               st["pageClientW"]))
        if desktop and st["pageScrollH"] > st["pageClientH"] + 1:
            failures.append("%s %s: the page scrolls vertically (%r > %r)"
                            % (tag, label, st["pageScrollH"],
                               st["pageClientH"]))
        if desktop and st["dockScrollH"] > st["dockH"] + 1:
            failures.append("%s %s: the dock gained its own vertical scroll "
                            "(%r > %r)" % (tag, label, st["dockScrollH"],
                                           st["dockH"]))

    if desktop:
        for name, pct in (("compose30", 0.30), ("compose40", 0.40),
                          ("compose50", 0.50)):
            st = states[name]
            common(st, name)
            sec = _section(st, "compose")
            want_w = pct * band - gap / 2
            if sec is None:
                failures.append("%s %s: Send work left the band" % (tag, name))
                continue
            if abs(sec["rect"]["w"] - want_w) > 1.5:
                failures.append("%s %s: Send work is %rpx, %d%% of the %rpx "
                                "band after its gap share is %rpx"
                                % (tag, name, sec["rect"]["w"], pct * 100,
                                   band, want_w))
            if sec["rect"]["w"] >= band - 1:
                failures.append("%s %s: Send work took the whole band (%rpx)"
                                % (tag, name, sec["rect"]["w"]))
        back = states["compose-back"]
        sec = _section(back, "compose")
        if sec is None or abs(sec["rect"]["w"] - base_compose["rect"]["w"]) > 1:
            failures.append("%s compose-back: width did not return to flex (%r)"
                            % (tag, sec and sec["rect"]["w"]))
        facts.append("Send work w flex=%r 30/40/50=%r back=%r"
                     % (base_compose["rect"]["w"],
                        [(_section(states[n], "compose") or {}).get("rect", {})
                         .get("w") for n in
                         ("compose30", "compose40", "compose50")],
                        sec and sec["rect"]["w"]))
        for name, pct in (("box30", 0.30), ("box40", 0.40), ("box50", 0.50)):
            st = states[name]
            common(st, name)
            box = _section(st, "box1")
            if box is None:
                failures.append("%s %s: box1 left the band" % (tag, name))
                continue
            want_w = pct * band - gap / 2
            if abs(box["rect"]["w"] - want_w) > 1.5:
                failures.append("%s %s: box1 is %rpx, %d%% of the %rpx band "
                                "after its gap share is %rpx"
                                % (tag, name, box["rect"]["w"], pct * 100,
                                   band, want_w))
            if box["rect"]["w"] >= band - 1:
                failures.append("%s %s: the container took the whole band "
                                "(%rpx)" % (tag, name, box["rect"]["w"]))
            # Members reflow to the container's new width at unchanged heights.
            base_members = base_box1["members"]
            if [m["id"] for m in box["members"]] != [m["id"] for m in
                                                     base_members]:
                failures.append("%s %s: the width control changed membership "
                                "%r -> %r"
                                % (tag, name, [m["id"] for m in base_members],
                                   [m["id"] for m in box["members"]]))
            else:
                for member, before in zip(box["members"], base_members):
                    if abs(member["rect"]["w"] - box["body"]["w"]) > 1:
                        failures.append("%s %s: member %s did not reflow to "
                                        "the %rpx body (%rpx)"
                                        % (tag, name, member["id"],
                                           box["body"]["w"],
                                           member["rect"]["w"]))
                    if abs(member["rect"]["h"] - before["rect"]["h"]) > 1:
                        failures.append("%s %s: member %s height moved with "
                                        "the container width (%r -> %r)"
                                        % (tag, name, member["id"],
                                           before["rect"]["h"],
                                           member["rect"]["h"]))
            _stack(tag, name + " box1", box, failures)
        back = states["box-back"]
        box = _section(back, "box1")
        if box is None or abs(box["rect"]["w"] - base_box1["rect"]["w"]) > 1:
            failures.append("%s box-back: container width did not return to "
                            "flex (%r)" % (tag, box and box["rect"]["w"]))
        facts.append("box1 w flex=%r 30/40/50=%r back=%r; members %r"
                     % (base_box1["rect"]["w"],
                        [(_section(states[n], "box1") or {}).get("rect", {})
                         .get("w") for n in
                         ("box30", "box40", "box50")],
                        box and box["rect"]["w"],
                        [m["rect"]["w"] for m in base_box1["members"]]))

        pair = states["pair-flex"]
        pinned = states["pair50"]
        if sorted(s["id"] for s in pair["sections"]) != ["box1", "box2"]:
            failures.append("%s pair: the fixture did not isolate two "
                            "containers (%r)"
                            % (tag, [s["id"] for s in pair["sections"]]))
        else:
            if not all(abs(_section(pair, sid)["rect"]["y"] -
                           _section(pinned, sid)["rect"]["y"]) <= 1
                       for sid in ("box1", "box2")):
                failures.append("%s pair50: the two 50%% containers wrapped "
                                "onto separate bands" % tag)
            for sid in ("box1", "box2"):
                a = _section(pair, sid)["rect"]
                b = _section(pinned, sid)["rect"]
                for field in ("x", "y", "w", "h"):
                    if abs(a[field] - b[field]) > 1:
                        failures.append("%s pair50: %s %s differs flex=%r "
                                        "fixed=%r" % (tag, sid, field,
                                                      a[field], b[field]))
            if abs(pair["dockH"] - pinned["dockH"]) > 1:
                failures.append("%s pair50: dock height moved with the width "
                                "control (%r -> %r)"
                                % (tag, pair["dockH"], pinned["dockH"]))
            if pair["overflowDoc"] > 1 or pinned["overflowDoc"] > 1:
                failures.append("%s pair50: horizontal overflow doc=%r/%r"
                                % (tag, pair["overflowDoc"],
                                   pinned["overflowDoc"]))
        facts.append("pair50 == flex pair: %r"
                     % [[s["id"], s["rect"]["w"], s["rect"]["x"]]
                        for s in pinned["sections"]])
        # Send work keeps its band beside the containers.
        wide = states["compose30-wide"]
        common(wide, "compose30-wide")
        wide_sec = _section(wide, "compose")
        if wide_sec is None:
            failures.append("%s compose30-wide: Send work left the band"
                            % tag)
    else:
        # The deck: a stored width (on Send work or on a box) must never narrow
        # a panel page, and every page stays one viewport wide.
        vw = base["vw"]
        for name in ("compose30", "compose40", "compose50", "box30", "box40",
                     "box50"):
            st = states[name]
            for page in st["pages"]:
                if abs(page["rect"]["w"] - vw) > 1:
                    failures.append("%s %s: %s is %rpx, the %dpx page is the "
                                    "viewport" % (tag, name, page["id"],
                                                  page["rect"]["w"], vw))
            if st["overflowDoc"] > 1:
                failures.append("%s %s: the document overflows horizontally "
                                "(%dpx)" % (tag, name, st["overflowDoc"]))
            if st["overflowMain"] % max(1, vw) > 1:
                failures.append("%s %s: the swipe strip is not whole pages "
                                "(overflow %rpx)" % (tag, name,
                                                     st["overflowMain"]))
        facts.append("deck: every page stays %rpx wide" % vw)
    return "; ".join(facts)


def check_result_reveal(tag, data, desktop, failures):
    """Retired Result tolerance + Respond tab ask/attention in the real page."""
    if data.get("error"):
        failures.append("%s respond: probe error %s" % (tag, data["error"]))
        return ""
    expect = (
        ("resultPanelGone", True, "retired Result panel still renders"),
        ("orphanBoxDropped", True, "container that held only Result survives"),
        ("resultNotInOrder", True, "retired result id survives in dock.order"),
        ("composeTabs", ["send", "respond"], "Send work tabs missing"),
        ("restingTabs", ["send"], "resting Interact header shows an empty tab"),
        ("restingRespondHidden", True, "Respond tab is shown with nothing waiting"),
        ("respondEmptyServed", True, "Respond empty state is not served"),
        ("tabNeeds", True, "Respond tab does not demand attention"),
        ("tabCurrent", "true", "Respond tab lacks aria-current"),
        ("badge", "1", "Respond badge count is wrong"),
        ("badgeShown", True, "Respond badge is hidden"),
        ("cueShown", True, "Respond cue is hidden"),
        ("ask", "Short ask?", "headline is not the short question"),
        ("detailsOpen", False, "details are open by default"),
        ("hasAnswerForm", True, "answer textarea missing"),
        ("hiddenCue", True, "header cue missing when Send work is hidden"),
        ("restoredCue", False, "header cue stuck after Send work is shown"),
        ("answeredTabHidden", True, "Respond tab stayed after the last answer"),
        ("answeredEntry", False, "Answer sent entry survived the hidden tab"),
        ("answeredActiveTab", "send", "panel did not fall back to New after the last answer"),
        ("answeredSendPaneShown", True, "New pane stayed hidden after the last answer"),
        ("answeredRespondPaneHidden", True, "Respond pane stayed on screen after the last answer"),
        ("droppedTabHidden", True, "Respond tab stayed after the sent entry"),
        ("droppedActiveTab", "send", "panel did not fall back to New"),
        ("droppedSendPaneShown", True, "New pane stayed hidden after fallback"),
    )
    for key, want, why in expect:
        got = data.get(key)
        if got != want:
            failures.append("%s respond: %s (%s=%r, want %r)"
                            % (tag, why, key, got, want))
    details = data.get("detailsText") or ""
    for needed in ("Long body text with background and links.",
                   "Why it is blocked.", "More explanation text.",
                   "Second question?"):
        if needed not in details:
            failures.append("%s respond: details missing %r" % (tag, needed))
    cue = data.get("cue") or ""
    if "1 waiting" not in cue:
        failures.append("%s respond: cue text is %r" % (tag, cue))
    return ("retired result gone=%s orphanDropped=%s tabs=%r resting=%r "
            "answeredTabHidden=%s fallback=%r ask=%r detailsOpen=%s "
            "hiddenCue=%s restoredCue=%s"
            % (data.get("resultPanelGone"), data.get("orphanBoxDropped"),
               data.get("composeTabs"), data.get("restingTabs"),
               data.get("answeredTabHidden"), data.get("droppedActiveTab"),
               data.get("ask"), data.get("detailsOpen"),
               data.get("hiddenCue"), data.get("restoredCue")))


def find_chromium():
    env = os.environ.get("PANEL_CHROMIUM")
    if env and os.path.exists(env):
        return env
    roots = ["~/.cache/ms-playwright", "~/.cache/puppeteer"]
    names = ("headless_shell", "chrome", "chromium", "chrome-headless-shell")
    for root in roots:
        for name in names:
            hits = sorted(glob.glob(os.path.join(os.path.expanduser(root), "**", name),
                                    recursive=True))
            if hits:
                return hits[-1]
    for name in ("chromium", "chromium-browser", "google-chrome"):
        from shutil import which
        hit = which(name)
        if hit:
            return hit
    return None


def write_page(source, seed, probe, path):
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(source.replace("<script>", seed + "<script>", 1)
                     .replace("</body>", probe + "</body>"))


def main():
    browser = find_chromium()
    if not browser:
        print("skip: no headless Chromium found (set PANEL_CHROMIUM)")
        return 0
    source = open(INDEX, encoding="utf-8").read()
    workdir = tempfile.mkdtemp(prefix="panel-geom-")
    page = os.path.join(workdir, "index.html")
    write_page(source, SEED, PROBE, page)
    width_page = os.path.join(workdir, "width.html")
    write_page(source, WIDTH_SEED, WIDTH_SCENARIO, width_page)
    reveal_page = os.path.join(workdir, "reveal.html")
    write_page(source, REVEAL_SEED, REVEAL_SCENARIO, reveal_page)
    interact_page = os.path.join(workdir, "interact.html")
    write_page(source, INTERACT_SEED, INTERACT_SCENARIO, interact_page)
    failures = []
    only_interact = "--only-interact" in sys.argv[1:]
    if only_interact:
        for size in ("1440,900", "1280,720"):
            interact = measure(browser, interact_page, size, "interact", 8000)
            evidence = check_interact_box(size, interact, True, failures)
            print("interact %s: %s" % (size, evidence))
        if failures:
            for line in failures:
                print("FAIL:", line)
            return 1
        print("ok: Interact shares a Box at equal member heights and keeps "
              "its dock band, pinned width, scrolling body and all four panes")
        return 0
    for size in SIZES:
        data = measure(browser, page, size)
        desktop = data["vw"] > 900
        print("viewport %s (%dpx): %d sections, painted=%r"
              % (size, data["vw"], len(data["sections"]),
                 sorted(data["painted"])))
        evidence = check_dock(size, data, desktop, failures)
        print("  DOCK EVIDENCE " + evidence)
        width = measure(browser, width_page, size, "scenario", 8000)
        width_evidence = check_width_control(size, width, desktop, failures)
        print("  WIDTH EVIDENCE " + width_evidence)
        reveal = measure(browser, reveal_page, size, "scenario", 8000)
        reveal_evidence = check_result_reveal(size, reveal, desktop, failures)
        print("  RESPOND EVIDENCE " + reveal_evidence)
        interact = measure(browser, interact_page, size, "interact", 8000)
        interact_evidence = check_interact_box(size, interact, desktop, failures)
        print("  INTERACT EVIDENCE " + interact_evidence)
    if failures:
        for line in failures:
            print("FAIL:", line)
        return 1
    print("ok: panels live only in containers; one band, equal member slices, "
          "width moves width only")
    return 0


if __name__ == "__main__":
    sys.exit(main())
