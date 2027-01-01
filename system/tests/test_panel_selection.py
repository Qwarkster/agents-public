"""Dock selectors: a header chip selects a panel inside a box.

Human report 2026-11-28: "the logs panel is broken it doesn't show when
selected, and the top panel selectors haven't been fixed, they are not
draggables so they put panels in beside boxes." The header strip
(#dock-pull) is the drag source, and a later human report
(2026-11-28) asked for the click-to-add to go away: the add buttons must only
be grab targets. The pointer click is inert; Enter/Space remains the keyboard
path and the drag drop remains the pointer path.

A selection goes through selectDockPanel(id), which paints the panel only as a
container member: an unboxed panel gets a box, an off-workspace panel is
rehomed into one, and the chosen id is recorded in memory (dock.selected) by
panel id - never a strip slot. The record is an activation, not layout: it is
not stored in the payload and no chip keeps an `.on`/aria-current mark, so a
reload cannot render a panel option as selected (2026-11-28 human report: the
History option looked selected beside its neutral siblings). A pointer click on
a chip adds nothing (2026-11-28 human report: the add buttons are grab
targets); the drag drop and Enter/Space are the ways a panel is placed.

Two layers of coverage:

  * a node boot of the real selection block proves the placement contract
    (boxing, rehoming, id-keyed selection, no-op for an unknown id);
  * a headless-Chromium probe boots the real page, answers the frozen
    /api/logs contract with one source and one line, activates the Logs chip
    from the keyboard (Enter) and asserts the panel paints inside its box with
    that content, survives a reload, and that no chip selection ever paints a
    panel outside a box; at
    600x900 the strip lists Logs once, as its own slide: clicking that tab
    puts the Logs panel alone in the viewport and stores "logs", with no box
    chrome and no box page (boxes are desktop-only).

Run against the pre-fix page to see it fail:

    git show <pre-fix>:system/agentsctl/static/index.html > /tmp/prefix/index.html
    AGENTS_PANEL_INDEX=/tmp/prefix/index.html python3 -m unittest \
        system.tests.test_panel_selection -v

Without a Chromium binary the rendered checks skip (the node block still runs).
"""

from __future__ import annotations

import glob
import html as htmllib
import json
import os
import re
import shutil
import subprocess

import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import panel_chrome  # noqa: E402
import tempfile
import unittest
from pathlib import Path

DEFAULT_INDEX = Path(__file__).resolve().parents[1] / "agentsctl" / "static" / "index.html"
INDEX = Path(os.environ.get("AGENTS_PANEL_INDEX") or DEFAULT_INDEX)

START = "function selectedDockPanel"
END = "function workspaceSummary"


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


BROWSER = find_browser()
NODE = shutil.which("node")

# The frozen log-source contract: GET /api/logs/sources and
# GET /api/logs/<id>?cursor=&limit=. The stub answers only those two shapes and
# an empty object elsewhere, so the panel proves it renders from the contract.
FETCH_STUB = r"""
window.fetch = function (url) {
  var path = String(url || "");
  function reply(body) {
    return Promise.resolve(new Response(JSON.stringify(body), {
      status: 200, headers: { "Content-Type": "application/json" } }));
  }
  if (path.indexOf("/api/logs/sources") >= 0) {
    return reply({ sources: [{ id: "main", label: "Main", state: "live",
                               backlog_lines: 200 }] });
  }
  if (path.indexOf("/api/logs/") >= 0 && path.indexOf("/stream") < 0) {
    return reply({ lines: [{ seq: 7, ts: "2026-11-28T00:00:00Z",
                             text: "hello from the log" }],
                   cursor: 7, truncated: false, state: "live" });
  }
  return reply({});
};
"""

INFO_FETCH_STUB = r"""
window.EventSource = function (url) { this.url = String(url || ""); this.readyState = 1; };
window.EventSource.prototype.addEventListener = function () {};
window.EventSource.prototype.close = function () {};
window.fetch = function (url) {
  var path = String(url || "");
  function reply(body) {
    return Promise.resolve(new Response(JSON.stringify(body), {
      status: 200, headers: { "Content-Type": "application/json" } }));
  }
  if (path.indexOf("/api/overview") >= 0) {
    return reply({ ts: "2026-12-29T21:00:00Z", supervisor: { pid: 4321 },
      stale_after: "2026-12-29T20:50:00Z", agents: [{ name: "ops", role: "Ops" }],
      active: [{ run_id: "run_1", agent: "ops", message_id: "msg_1",
        subject: "Do <b>work</b>", started_at: "2026-12-29T20:55:00Z",
        heartbeat_at: "2026-12-29T20:59:00Z", status: "running",
        turn_limit: 10, turns: 2, turn_id: "1",
        timing: { enabled: true, model_wait_ms: 3000, tool_ms: 6000 } }],
      messages: [], categories: [], schedules: [] });
  }
  if (path.indexOf("/api/queue") >= 0) return reply({ capacity: 4, agents: [] });
  if (path.indexOf("/api/messages/msg_1") >= 0) {
    return reply({ message: { id: "msg_1", recipient: "ops", subject: "Do <b>work</b>",
      state: "running", body: "body", project: "agents",
      created_at: "2026-12-29T20:55:00Z" },
      runs: [{ id: "run_1", status: "running",
               started_at: "2026-12-29T20:55:00Z" }] });
  }
  if (path.indexOf("/api/runs/run_1/events") >= 0) {
    return reply({ run: { id: "run_1", message_id: "msg_1", agent: "ops",
      status: "running", subject: "Do <b>work</b>",
      started_at: "2026-12-29T20:55:00Z", turns: 2, turn_limit: 10,
      turn_id: "1", timing: { enabled: true, model_wait_ms: 3000, tool_ms: 6000 } },
      events: [
        { seq: 1, type: "user.message", data: { content: "run <task>" } },
        { seq: 2, type: "assistant.message", data: { content: "working on it" } }
      ] });
  }
  if (path.indexOf("/api/runs/run_1/usage") >= 0) {
    return reply({ running_total: 5000, last_call: 900 });
  }
  return reply({});
};
"""

HELPERS = r"""
  var errors = [];
  function dockState() { try { return JSON.parse(
      localStorage.getItem("agents.dock.v1") || "{}"); } catch (e) { return {}; } }
  function shown(el) {
    if (!el) return false;
    var cs = getComputedStyle(el);
    var r = el.getBoundingClientRect();
    return cs.display !== "none" && cs.visibility !== "hidden" &&
           r.width > 1 && r.height > 1;
  }
  function panelNode(id) {
    return document.querySelector('.panel[data-panel="' + id + '"]');
  }
  function painted() {
    return Array.prototype.slice.call(document.querySelectorAll("#left .panel"))
      .filter(shown)
      .map(function (el) { return el.dataset.panel; });
  }
  function standalone() {
    return painted().filter(function (id) {
      if (id === "compose") return false;
      var el = panelNode(id);
      return el && !el.closest(".box");
    });
  }
  function allInsideBoxes() {
    return painted().every(function (id) {
      var el = panelNode(id);
      return !el || el.classList.contains("box") || !!el.closest(".box-body");
    });
  }
  function chipFor(id) {
    return document.querySelector('#dock-pull [data-panel="' + id + '"]') ||
           document.querySelector('#dock-hidden [data-panel="' + id + '"]');
  }
  function report(out) {
    var pre = document.createElement("pre");
    pre.id = "selectioncheck";
    pre.textContent = JSON.stringify(out);
    document.body.appendChild(pre);
  }
  // Deferred panels fetch when they become visible, so wait for the async
  // reply to paint before reading the rendered state.
  function waitUntil(check, done, budget) {
    var started = Date.now();
    (function poll() {
      var ok = false;
      try { ok = !!check(); } catch (e) { return done(); }
      if (ok || Date.now() - started > (budget || 3000)) return done();
      setTimeout(poll, 25);
    })();
  }
  function logsLoaded() {
    var view = document.querySelector("#logs-view");
    var empty = document.querySelector("#logs-empty");
    return ((view && view.textContent) || "").indexOf("hello from the log") >= 0 ||
           !!(empty && !empty.hidden);
  }
"""

PROBE_LOGS = HELPERS + r"""
setTimeout(function () {
  var out = { errors: errors };
  function finish() {
    try {
      var after = panelNode("logs");
      out.after = {
        shown: shown(after),
        inBox: !!(after && after.closest(".box-body")),
        viewText: (document.querySelector("#logs-view") || {}).textContent || "",
        selected: dockState().selected,
        logsSeen: dockState().logsSeen,
        boxParent: (dockState().boxParent || {}).logs,
        bar: (document.querySelector("#dock-bar") || { dataset: {} })
          .dataset.selectedPanel,
        standalone: standalone(),
        painted: painted(),
      };
      out.noStandalone = standalone().length === 0;
      out.allInside = allInsideBoxes();
      out.raw = localStorage.getItem("agents.dock.v1");
    } catch (e) { out.errors.push(String(e && e.stack || e)); }
    report(out);
  }
  try {
    var logs = panelNode("logs");
    out.before = { chip: !!chipFor("logs"), shown: shown(logs),
                   selected: dockState().selected,
                   logsSeen: dockState().logsSeen };
    var chip = chipFor("logs");
    // A pointer click adds nothing, so activate the chip from the keyboard:
    // Enter keeps the strip operable and is the remaining selection path.
    if (chip) chip.dispatchEvent(new KeyboardEvent("keydown",
      { key: "Enter", bubbles: true, cancelable: true }));
    waitUntil(logsLoaded, finish);
  } catch (e) {
    out.errors.push(String(e && e.stack || e));
    report(out);
  }
}, 1200);
"""

PROBE_LOGS_RELOAD = HELPERS + r"""
setTimeout(function () {
  var out = { errors: errors };
  waitUntil(logsLoaded, function () {
    try {
      var logs = panelNode("logs");
      out.shown = shown(logs);
      out.inBox = !!(logs && logs.closest(".box-body"));
      out.viewText = (document.querySelector("#logs-view") || {}).textContent || "";
      out.selected = dockState().selected;
      out.bar = (document.querySelector("#dock-bar") || { dataset: {} })
        .dataset.selectedPanel;
      out.noStandalone = standalone().length === 0;
      out.allInside = allInsideBoxes();
    } catch (e) { out.errors.push(String(e && e.stack || e)); }
    report(out);
  });
}, 1000);
"""

# The same page with no configured source: the panel must explain itself
# inside whatever container holds it, never hide behind display:none.
FETCH_STUB_EMPTY_SOURCES = r"""
window.fetch = function (url) {
  var path = String(url || "");
  function reply(body) {
    return Promise.resolve(new Response(JSON.stringify(body), {
      status: 200, headers: { "Content-Type": "application/json" } }));
  }
  if (path.indexOf("/api/logs/sources") >= 0) return reply({ sources: [] });
  return reply({});
};
"""

# The same page with a foreign-site source: the list is non-empty, the row is
# display-only (state error + available_at, no follower) and the backend behind
# its id is a 404 naming the owning site. The panel must explain it rather than
# poll a missing source, so every request to the placeholder id is recorded.
FETCH_STUB_PLACEHOLDER_SOURCE = r"""
window.__logFetches = [];
window.fetch = function (url) {
  var path = String(url || "");
  window.__logFetches.push(path);
  function reply(body) {
    return Promise.resolve(new Response(JSON.stringify(body), {
      status: 200, headers: { "Content-Type": "application/json" } }));
  }
  if (path.indexOf("/api/logs/sources") >= 0) {
    return reply({ sources: [{ id: "upstream-app-prod",
                               label: "Office UpstreamApp prod", state: "error",
                               error: "only available at site office",
                               available_at: "office", remote: true,
                               backlog_lines: 500 }] });
  }
  if (path.indexOf("/api/logs/") >= 0) {
    return Promise.resolve(new Response(JSON.stringify({
      error: "log source upstream-app-prod is only available at site office" }),
      { status: 404, headers: { "Content-Type": "application/json" } }));
  }
  return reply({});
};
"""

# A payload from before Logs was placed: it owns no container, is hidden on
# its home workspace and the browser never opted in (logsSeen false). Both
# entry points must still paint it as a box member; the box already exists so
# the default seeding cannot quietly re-box everything.
def stale_logs_payload():
    return {
        "rev": 7,
        "logsSeen": False,
        "boxes": ["box1"],
        "boxPlacement": {"box1": "w1"},
        "boxWidth": {"box1": "flex"},
        "boxAt": {"box1": 0},
        "boxParent": {},
        "hidden": {"logs": True},
        "hiddenWs": {"w1": {"logs": True}, "w2": {}, "w3": {}, "w4": {}},
    }


PROBE_LOGS_DROP = HELPERS + r"""
setTimeout(function () {
  var out = { errors: errors };
  function finish() {
    try {
      var box = document.querySelector("#left > .panel.box");
      var logs = panelNode("logs");
      var empty = document.querySelector("#logs-empty");
      out.after = {
        shown: shown(logs),
        inBox: !!(logs && logs.closest(".box-body")),
        emptyHidden: empty ? !!empty.hidden : null,
        emptyText: empty ? (empty.textContent || "") : "",
        viewText: ((document.querySelector("#logs-view") || {}).textContent) || "",
        logsSeen: dockState().logsSeen,
        boxParent: (dockState().boxParent || {}).logs,
        boxEmpty: !!(box && box.classList.contains("empty")),
        painted: painted(),
      };
    } catch (e) { out.errors.push(String(e && e.stack || e)); }
    report(out);
  }
  try {
    var chip = chipFor("logs");
    var box = document.querySelector("#left > .panel.box");
    var body = box && box.querySelector(".box-body");
    out.before = { shown: shown(panelNode("logs")),
                   logsSeen: dockState().logsSeen,
                   hidden: !!(dockState().hidden || {}).logs,
                   chip: !!chip, box: !!box };
    var dt = new DataTransfer();
    chip.dispatchEvent(new DragEvent("dragstart",
      { bubbles: true, cancelable: true, dataTransfer: dt }));
    body.dispatchEvent(new DragEvent("drop",
      { bubbles: true, cancelable: true, dataTransfer: dt }));
    waitUntil(logsLoaded, finish);
  } catch (e) {
    out.errors.push(String(e && e.stack || e));
    report(out);
  }
}, 1200);
"""

PROBE_LOGS_SELECT = HELPERS + r"""
setTimeout(function () {
  var out = { errors: errors };
  function finish() {
    try {
      var box = document.querySelector("#left > .panel.box");
      var logs = panelNode("logs");
      var empty = document.querySelector("#logs-empty");
      out.after = {
        shown: shown(logs),
        inBox: !!(logs && logs.closest(".box-body")),
        emptyHidden: empty ? !!empty.hidden : null,
        emptyText: empty ? (empty.textContent || "") : "",
        viewText: ((document.querySelector("#logs-view") || {}).textContent) || "",
        logsSeen: dockState().logsSeen,
        boxParent: (dockState().boxParent || {}).logs,
        boxEmpty: !!(box && box.classList.contains("empty")),
        painted: painted(),
      };
    } catch (e) { out.errors.push(String(e && e.stack || e)); }
    report(out);
  }
  try {
    var chip = chipFor("logs");
    var box = document.querySelector("#left > .panel.box");
    out.before = { shown: shown(panelNode("logs")), chip: !!chip, box: !!box };
    if (chip) chip.dispatchEvent(new KeyboardEvent("keydown",
      { key: "Enter", bubbles: true, cancelable: true }));
    waitUntil(logsLoaded, finish);
  } catch (e) {
    out.errors.push(String(e && e.stack || e));
    report(out);
  }
}, 1200);
"""

PROBE_LOGS_UNSEEN = HELPERS + r"""
setTimeout(function () {
  var out = { errors: errors };
  try {
    var logs = panelNode("logs");
    out.shown = shown(logs);
    out.logsSeen = dockState().logsSeen;
    out.painted = painted();
  } catch (e) { out.errors.push(String(e && e.stack || e)); }
  report(out);
}, 1100);
"""

PROBE_LOGS_PLACEHOLDER = HELPERS + r"""
setTimeout(function () {
  var out = { errors: errors };
  function sourceReady() {
    var picker = document.querySelector("#logs-source");
    var option = picker && picker.children[0];
    return !!(option && option.value === "upstream-app-prod");
  }
  function finish() {
    try {
      var logs = panelNode("logs");
      var picker = document.querySelector("#logs-source");
      var option = picker && picker.children[0];
      var note = document.querySelector("#logs-source-note");
      var err = document.querySelector("#logs-error");
      var follow = document.querySelector("#logs-follow");
      out.after = {
        shown: shown(logs),
        inBox: !!(logs && logs.closest(".box-body")),
        viewText: (document.querySelector("#logs-view") || {}).textContent || "",
        optionText: option ? option.textContent : "",
        optionValue: option ? option.value : "",
        noteText: note ? note.textContent : "",
        noteHidden: note ? !!note.hidden : null,
        errorHidden: err ? !!err.hidden : null,
        followDisabled: follow ? !!follow.disabled : null,
        fetches: (window.__logFetches || []).slice(),
      };
    } catch (e) { out.errors.push(String(e && e.stack || e)); }
    report(out);
  }
  try {
    var chip = chipFor("logs");
    var box = document.querySelector("#left > .panel.box");
    out.before = { shown: shown(panelNode("logs")), chip: !!chip, box: !!box };
    if (chip) chip.dispatchEvent(new KeyboardEvent("keydown",
      { key: "Enter", bubbles: true, cancelable: true }));
    waitUntil(sourceReady, finish);
  } catch (e) {
    out.errors.push(String(e && e.stack || e));
    report(out);
  }
}, 1600);
"""

PROBE_LOGS_ON_LOAD = HELPERS + r"""
setTimeout(function () {
  var out = { errors: errors };
  try {
    var logs = panelNode("logs");
    var state = dockState();
    out.logs = {
      shown: shown(logs),
      inBox: !!(logs && logs.closest(".box-body")),
      display: logs ? getComputedStyle(logs).display : null,
      placement: (state.placement || {}).logs || "",
      boxParent: (state.boxParent || {}).logs || "",
      logsSeen: state.logsSeen,
      chip: !!chipFor("logs"),
      emptyShown: shown(document.querySelector("#logs-empty")),
    };
  } catch (e) { out.errors.push(String(e && e.stack || e)); }
  report(out);
}, 1100);
"""

PROBE_MOBILE_EMPTY_LOGS = HELPERS + r"""
setTimeout(function () {
  var out = { errors: errors };
  try {
    var app = document.getElementById("mapp");
    var logs = panelNode("logs");
    var tabs = Array.prototype.slice.call(document.querySelectorAll("#mapp .ms-tab"));
    out.mobile = document.body.classList.contains("mobile-drive");
    out.appShown = !!app && !app.hidden && shown(app);
    out.tabs = tabs.map(function (b) { return b.getAttribute("data-ms-tab"); });
    out.logsHidden = !shown(logs);
    out.overflow = document.documentElement.scrollWidth -
                   document.documentElement.clientWidth;
    out.appOverflow = app ? app.scrollWidth - app.clientWidth : 0;
  } catch (e) { out.errors.push(String(e && e.stack || e)); }
  report(out);
}, 1400);
"""

PROBE_EVERY_CHIP = HELPERS + r"""
setTimeout(function () {
  var out = { errors: [], steps: [] };
  try {
    var ids = Array.prototype.slice.call(
      document.querySelectorAll('#dock-pull [data-panel], #dock-hidden [data-panel]'))
      .map(function (el) { return el.dataset.panel; });
    ids.forEach(function (id) {
      var chip = chipFor(id);
      if (!chip) return;
      // The keyboard path, not a pointer click: a click adds nothing.
      chip.dispatchEvent(new KeyboardEvent("keydown",
        { key: "Enter", bubbles: true, cancelable: true }));
      var state = dockState();
      out.steps.push({
        id: id,
        selected: state.selected || "",
        bar: (document.querySelector("#dock-bar") || { dataset: {} })
          .dataset.selectedPanel || "",
        standalone: standalone(),
        allInside: allInsideBoxes(),
        shownPanel: shown(panelNode(id)),
      });
    });
    out.ids = ids;
    out.final = { standalone: standalone(), allInside: allInsideBoxes(),
                  selected: dockState().selected,
                  bar: (document.querySelector("#dock-bar") || { dataset: {} })
                    .dataset.selectedPanel };
  } catch (e) { out.errors.push(String(e && e.stack || e)); }
  report(out);
}, 1100);
"""

PROBE_MOBILE = HELPERS + r"""
setTimeout(function () {
  var out = { errors: errors };
  try {
    function hidden(sel) {
      var el = document.querySelector(sel);
      return !el || !shown(el);
    }
    var app = document.getElementById("mapp");
    var tabs = Array.prototype.slice.call(document.querySelectorAll("#mapp .ms-tab"));
    out.mobile = document.body.classList.contains("mobile-drive");
    out.appShown = !!app && !app.hidden && shown(app);
    out.tabs = tabs.map(function (b) { return b.getAttribute("data-ms-tab"); });
    out.selected = tabs.filter(function (b) {
      return b.getAttribute("aria-current") === "page";
    }).map(function (b) { return b.getAttribute("data-ms-tab"); });
    out.screens = Array.prototype.slice.call(
      document.querySelectorAll("#mapp .ms-screen")).filter(shown)
      .map(function (el) { return el.id; });
    out.headerHidden = hidden("header");
    out.mainHidden = hidden("main");
    out.oldTabsHidden = hidden("#mobile-tabs");
    out.logsHidden = hidden("#logs-panel");
    out.overflow = document.documentElement.scrollWidth -
                   document.documentElement.clientWidth;
    out.appOverflow = app ? app.scrollWidth - app.clientWidth : 0;
  } catch (e) { out.errors.push(String(e && e.stack || e)); }
  report(out);
}, 1400);
"""


PROBE_MOBILE_INFO = HELPERS + r"""
setTimeout(function () {
  var out = { errors: errors };
  try {
    var tabs = Array.prototype.slice.call(document.querySelectorAll("#mapp .ms-tab"));
    out.tabs = tabs.map(function (b) { return b.getAttribute("data-ms-tab"); });
    var infoBtn = document.querySelector('#mapp .ms-tab[data-ms-tab="info"]');
    infoBtn.click();
    var head = document.querySelector("#ms-info-head");
    var term = document.querySelector("#ms-info-term");
    setTimeout(function () {
      try {
        out.header = {
          screen: Array.prototype.slice.call(
            document.querySelectorAll("#mapp .ms-screen")).filter(shown)
            .map(function (el) { return el.id; }),
          headerSelected: document.querySelector('[data-ms-info-tab="header"]')
            .getAttribute("aria-selected"),
          termSelected: document.querySelector('[data-ms-info-tab="terminal"]')
            .getAttribute("aria-selected"),
          headShown: shown(head),
          termShown: shown(term),
          inHead: !!document.querySelector("#ms-info-head #run-progress"),
          inTerm: !!document.querySelector("#ms-info-term #transcript"),
          progressShown: shown(document.querySelector("#run-progress")),
          subject: (document.querySelector("#rp-subject") || {}).textContent || "",
          agent: (document.querySelector("#rp-agent") || {}).textContent || "",
          status: (document.querySelector("#rp-status") || {}).textContent || "",
          turn: (document.querySelector("#rp-turn") || {}).textContent || "",
          turnShown: shown(document.querySelector("#rp-turn")),
          timingShown: shown(document.querySelector("#rp-timing")),
          api: (document.querySelector("#rp-api-label") || {}).textContent || "",
          tooltime: (document.querySelector("#rp-tooltime-label") || {}).textContent || "",
          emptyHidden: document.querySelector("#ms-info-empty").hidden,
          transcript: (document.querySelector("#transcript") || {}).textContent || ""
        };
        document.querySelector('[data-ms-info-tab="terminal"]').click();
        out.terminal = {
          headerSelected: document.querySelector('[data-ms-info-tab="header"]')
            .getAttribute("aria-selected"),
          termSelected: document.querySelector('[data-ms-info-tab="terminal"]')
            .getAttribute("aria-selected"),
          headShown: shown(head),
          termShown: shown(term),
          transcriptShown: shown(document.querySelector("#transcript")),
          transcript: (document.querySelector("#transcript") || {}).textContent || ""
        };
        Promise.resolve(window.msRefresh ? window.msRefresh(true) : null)
          .then(function () {
            try {
              out.afterPoll = {
                headerSelected: document.querySelector('[data-ms-info-tab="header"]')
                  .getAttribute("aria-selected"),
                termSelected: document.querySelector('[data-ms-info-tab="terminal"]')
                  .getAttribute("aria-selected"),
                headShown: shown(head),
                termShown: shown(term),
                tab: Array.prototype.slice.call(
                  document.querySelectorAll('#mapp .ms-tab[aria-current="page"]'))
                  .map(function (b) { return b.getAttribute("data-ms-tab"); })
              };
              document.querySelector('[data-ms-info-tab="header"]').click();
              out.back = { headShown: shown(head), termShown: shown(term),
                           progressShown: shown(document.querySelector("#run-progress")) };
              var rp = document.querySelector("#run-progress");
              out.dark = { theme: document.querySelector("#mapp").getAttribute("data-ms-theme"),
                           bg: getComputedStyle(rp).backgroundColor,
                           tabHeight: document.querySelector("#ms-info-tab-header").getBoundingClientRect().height };
              document.querySelector("#ms-theme-btn").click();
              out.light = { theme: document.querySelector("#mapp").getAttribute("data-ms-theme"),
                            bg: getComputedStyle(rp).backgroundColor };
              document.querySelector("#ms-panels-btn").click();
              out.panels = {
                open: document.body.classList.contains("mobile-tabs-open"),
                progressInFollow: !!document.querySelector("#follow-dock #run-progress"),
                transcriptInFollow: !!document.querySelector("#follow-dock #transcript")
              };
              document.querySelector("#mobile-drive-back").click();
              out.closed = {
                open: document.body.classList.contains("mobile-tabs-open"),
                progressInHead: !!document.querySelector("#ms-info-head #run-progress"),
                transcriptInTerm: !!document.querySelector("#ms-info-term #transcript")
              };
              out.overflow = Math.max(0, document.documentElement.scrollWidth -
                                         window.innerWidth);
              var appEl = document.querySelector("#mapp");
              out.appOverflow = appEl ? Math.max(0, appEl.scrollWidth -
                                                     appEl.clientWidth) : 0;
            } catch (e) { errors.push(String(e && e.stack || e)); }
            report(out);
          });
      } catch (e) { errors.push(String(e && e.stack || e)); report(out); }
    }, 700);
  } catch (e) { errors.push(String(e && e.stack || e)); report(out); }
}, 900);
"""

PROBE_DESKTOP_FOLLOWING = HELPERS + r"""
setTimeout(function () {
  var out = { errors: errors };
  try {
    var app = document.querySelector("#mapp");
    out.appHidden = !!app && app.hidden;
    out.progressInMapp = !!document.querySelector("#mapp #run-progress");
    out.transcriptInMapp = !!document.querySelector("#mapp #transcript");
    out.progressInFollow = !!document.querySelector("#follow-dock #run-progress");
    out.transcriptInFollow = !!document.querySelector("#transcript");
    out.followShown = shown(document.querySelector("#follow-dock"));
    out.tabs = Array.prototype.slice.call(
      document.querySelectorAll("#mapp .ms-tab"))
      .map(function (b) { return b.getAttribute("data-ms-tab"); });
  } catch (e) { errors.push(String(e && e.stack || e)); }
  report(out);
}, 1200);
"""

PROBE_DEFAULT_PAYLOAD = HELPERS + r"""
setTimeout(function () {
  var out = { errors: errors };
  try {
    out.raw = localStorage.getItem("agents.dock.v1") || "";
  } catch (e) { out.errors.push(String(e && e.stack || e)); }
  report(out);
}, 1000);
"""

# A payload that still carries a selection (the human's browser kept
# selected=history while History lives off workspace 1) must not render any
# chip as chosen. The strip's chips are compared by computed style, so the
# assertion covers the accent border and the inset ring, not just a class name.
PROBE_STALE_SELECTION = HELPERS + r"""
setTimeout(function () {
  var out = { errors: errors };
  try {
    var chips = Array.prototype.slice.call(document.querySelectorAll(
      '#dock-pull [data-panel], #dock-hidden [data-panel]'));
    out.chips = chips.map(function (c) { return c.dataset.panel; });
    out.marked = chips.filter(function (c) {
      return c.classList.contains("on") || c.hasAttribute("aria-current");
    }).map(function (c) { return c.dataset.panel; });
    var history = chipFor("history");
    var sibling = chipFor("agents");
    out.historyChip = !!history;
    out.siblingChip = !!sibling;
    out.historyCurrent = history ? history.hasAttribute("aria-current") : null;
    out.historyClass = history ? String(history.className) : "";
    function styleOf(el) {
      if (!el) return null;
      var cs = getComputedStyle(el);
      return { border: cs.borderTopColor, ring: cs.boxShadow,
               color: cs.color, borderWidth: cs.borderTopWidth };
    }
    out.historyStyle = styleOf(history);
    out.siblingStyle = styleOf(sibling);
    out.selected = dockState().selected;
    out.bar = (document.querySelector("#dock-bar") || { dataset: {} })
      .dataset.selectedPanel || "";
  } catch (e) { out.errors.push(String(e && e.stack || e)); }
  report(out);
}, 1200);
"""

# A stored order that lists two w1-homed panels twice. The paint is keyed by
# panel id, so w1 looks right; the other workspaces used to emit one pull chip
# per repeat (2026-11-28 human report: duplicated chips on workspaces 2,3,4).
DUP_ORDER = ["follow", "agents", "queue", "backlog", "active",
             "inbox", "outbox", "artifacts", "prs", "metrics",
             "history", "logs", "active", "inbox"]
DUP_BOXES = {
    "box1": ("w1", ["follow", "active", "inbox", "outbox", "logs"]),
    "box2": ("w2", ["artifacts", "prs"]),
    "box3": ("w3", ["queue", "backlog", "metrics"]),
    "box4": ("w4", ["agents", "history"]),
}


def _duplicate_order_payload():
    placement = {"compose": "w1"}
    parent = {}
    for box, (ws, members) in DUP_BOXES.items():
        for panel in members:
            placement[panel] = ws
            parent[panel] = box
    return {"rev": 8, "workspace": "w1", "order": DUP_ORDER,
            "placement": placement, "composeAt": 0,
            "boxes": sorted(DUP_BOXES),
            "boxPlacement": {box: ws for box, (ws, _) in DUP_BOXES.items()},
            "boxAt": {box: 0 for box in DUP_BOXES},
            "boxParent": parent, "logsSeen": True,
            "hiddenWs": {"w1": {}, "w2": {}, "w3": {}, "w4": {}}}


PROBE_CHIP_UNIQUENESS = HELPERS + r"""
setTimeout(function () {
  var out = { errors: [], perWorkspace: {} };
  try {
    ["w1", "w2", "w3", "w4"].forEach(function (ws) {
      setWorkspace(ws);
      var chips = Array.prototype.slice.call(document.querySelectorAll(
        '#dock-pull [data-panel], #dock-hidden [data-panel]'));
      out.perWorkspace[ws] = chips.map(function (el) {
        return { id: el.dataset.panel,
                 host: el.closest("#dock-pull") ? "pull" : "hidden",
                 label: (el.textContent || "").trim() };
      });
      // Painted panels (boxes excluded) to prove the menu never re-offers one.
      out.painted = out.painted || {};
      out.painted[ws] = Array.prototype.slice.call(
        document.querySelectorAll('#left .panel[data-panel]'))
        .filter(shown).map(function (el) { return el.dataset.panel; })
        .filter(function (id) { return id.indexOf("box") !== 0; });
    });
    out.order = dockState().order || [];
  } catch (e) { out.errors.push(String(e && e.stack || e)); }
  report(out);
}, 1400);
"""


def run_page(probe, size, seed=None, stub=FETCH_STUB):
    source = INDEX.read_text(encoding="utf-8")
    if seed:
        source = source.replace(
            "</head>",
            "<script>\ntry {" + seed + "} catch (e) {}\n</script>\n</head>")
    source = source.replace("</head>", "<script>\n" + stub + "\n</script>\n</head>")
    source = source.replace("</body>", "<script>\n" + probe + "\n</script>\n</body>")
    with tempfile.NamedTemporaryFile("w", suffix=".html", delete=False,
                                     encoding="utf-8") as fh:
        fh.write(source)
        path = fh.name
    try:
        proc = panel_chrome.run(
            BROWSER,
            ["--headless", "--no-sandbox", "--disable-gpu",
             "--disable-dev-shm-usage", "--virtual-time-budget=5000",
             # The deck swipes with a smooth scroll; the reduced-motion path
             # lands a tab click in one frame so the probe never races it.
             "--force-prefers-reduced-motion",
             "--window-size=" + size, "--dump-dom", "file://" + path],
            timeout=120,
        )
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass
    match = re.search(r'<pre id="selectioncheck">(.*?)</pre>', proc.stdout, re.S)
    if not match:
        raise AssertionError("no probe output at " + size + "\n" +
                             (proc.stderr or "")[-800:])
    return json.loads(htmllib.unescape(match.group(1)))


def seed_payload(payload):
    return ('localStorage.setItem("agents.dock.v1", %s);'
            % json.dumps(json.dumps(payload)))


@unittest.skipUnless(NODE, "node is required to boot the selection block")
class SelectionBlockTests(unittest.TestCase):
    """Node boot of the real selection block: placement and id keying."""

    @classmethod
    def setUpClass(cls):
        cls.html = INDEX.read_text(encoding="utf-8")
        start = cls.html.index(START)
        end = cls.html.index(END, start)
        cls.block = cls.html[start:end]

    def _block(self, start_marker: str, end_marker: str) -> str:
        start = self.html.index(start_marker)
        return self.html[start:self.html.index(end_marker, start)]

    def test_drag_paths_never_change_the_selection(self):
        # The drag contract and the click contract share one key: dock.selected,
        # keyed by panel id and written only by selectDockPanel() /
        # markDockSelection(). Every drag path writes placement/order instead,
        # so a drop inserts without silently moving the selection to the panel
        # it carried (human decision 2026-11-28: insertion + live reflow).
        for name, end in (
                ("function movePanelIntoBox", "// Closing a container unboxes"),
                ("function reorderInBox", "function panelEl"),
                ("function wireSectionReorder",
                 "// ---- Layout container rendering")):
            block = self._block(name, end)
            self.assertNotIn("dock.selected", block)
            self.assertNotIn("selectDockPanel", block)
            self.assertNotIn("markDockSelection", block)
        # The key is still panel-id keyed and ignores an unknown id.
        selection = self._block("function selectedDockPanel", "function workspaceSummary")
        self.assertIn("dock.selected", selection)
        self.assertIn("WORKSPACE_PANELS.indexOf(dock.selected)", selection)
        self.assertIn("function selectDockPanel", selection)
        # Only the loader normaliser, markDockSelection() and selectDockPanel()
        # touch the key.
        self.assertEqual(self.html.count("dock.selected ="), 3)

    def test_selection_boxes_rehomes_and_keys_by_id(self):
        prelude = r"""
const WORKSPACES = ["w1", "w2", "w3", "w4"];
const WORKSPACE_PANELS = ["logs", "inbox", "agents", "compose"];
const COMPOSE = "compose";
const dock = {
  workspace: "w1", selected: "", logsSeen: false, hidden: {},
  hiddenWs: { w1: {}, w2: {}, w3: {}, w4: {} },
  placement: { logs: "w1", inbox: "w2", agents: "w1" },
  boxParent: { agents: "box1" },
};
const calls = [];
const chips = [];
function workspaceById(ws) { return ws; }
function panelWorkspace(id) { return dock.placement[id]; }
function boxForPanel(id) { return dock.boxParent[id] || null; }
function boxWorkspace() { return "w1"; }
function ensureBoxFor() { calls.push(["ensureBoxFor"]); return "box9"; }
function assignPanel(id, ws) {
  calls.push(["assignPanel", id, ws]);
  dock.placement[id] = ws;
  dock.boxParent[id] = "box7";
}
function saveDock() { calls.push(["saveDock"]); }
function applyDock() { calls.push(["applyDock"]); }
function makeChip(id) {
  const classes = new Set();
  const attrs = {};
  return {
    dataset: { panel: id }, classes: classes, attrs: attrs,
    classList: {
      add(c) { classes.add(c); },
      remove(c) { classes.delete(c); },
      toggle(c, on) { if (on) classes.add(c); else classes.delete(c); },
      contains(c) { return classes.has(c); },
    },
    setAttribute(k, v) { attrs[k] = String(v); },
    removeAttribute(k) { delete attrs[k]; },
  };
}
const bar = { dataset: {} };
globalThis.document = {
  querySelector(sel) { return sel === "#dock-bar" ? bar : null; },
  querySelectorAll(sel) { return chips; },
};
function $(sel) { return document.querySelector(sel); }
"""
        body = r"""
const out = {};
let saves = 0;
function countSaves() { return calls.filter((c) => c[0] === "saveDock").length; }
out.unknown = selectDockPanel("nope");
out.unknownWrote = countSaves();

out.logs = selectDockPanel("logs");
out.logsState = { box: dock.boxParent.logs, logsSeen: dock.logsSeen,
                  selected: dock.selected, placement: dock.placement.logs };

out.inbox = selectDockPanel("inbox");
out.inboxCall = calls.filter((c) => c[0] === "assignPanel").slice(-1)[0];
out.inboxState = { box: dock.boxParent.inbox, selected: dock.selected,
                   placement: dock.placement.inbox };

delete dock.boxParent.agents;
out.unboxed = selectDockPanel("agents");
out.unboxedState = { box: dock.boxParent.agents, selected: dock.selected };

chips.push(makeChip("logs"), makeChip("inbox"));
markDockSelection("inbox");
out.marked = chips.map((c) => ({ panel: c.dataset.panel,
                                 on: c.classes.has("on"),
                                 current: c.attrs["aria-current"] || "" }));
out.bar = bar.dataset.selectedPanel;
out.selectedDockPanel = selectedDockPanel();
dock.selected = "gone";
out.stale = selectedDockPanel();
console.log(JSON.stringify(out));
"""
        script = prelude + self.block + body
        proc = subprocess.run([NODE, "-e", script], capture_output=True,
                              text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])
        report = json.loads(proc.stdout)

        self.assertFalse(report["unknown"])
        self.assertEqual(report["unknownWrote"], 0)
        self.assertTrue(report["logs"])
        self.assertEqual(report["logsState"],
                         {"box": "box9", "logsSeen": True,
                          "selected": "logs", "placement": "w1"})
        self.assertTrue(report["inbox"])
        self.assertEqual(report["inboxCall"], ["assignPanel", "inbox", "w1"])
        self.assertEqual(report["inboxState"],
                         {"box": "box7", "selected": "inbox",
                          "placement": "w1"})
        self.assertTrue(report["unboxed"])
        self.assertEqual(report["unboxedState"],
                         {"box": "box9", "selected": "agents"})
        # markDockSelection() records the id on the bar and clears any chip
        # mark: a header option never rests in a selected style.
        self.assertEqual(report["marked"],
                         [{"panel": "logs", "on": False, "current": ""},
                          {"panel": "inbox", "on": False, "current": ""}])
        self.assertEqual(report["bar"], "inbox")
        self.assertEqual(report["selectedDockPanel"], "inbox")
        # An id this build no longer knows is never resolved to a neighbour.
        self.assertEqual(report["stale"], "")

    def test_dock_order_keeps_one_slot_per_panel(self):
        # Every chip producer walks dockOrder() as a list of sections. A
        # repeated id used to become a second section, so the same panel got
        # two header chips on the workspaces that did not own it.
        prelude = ('const dock = { order: ["logs", "inbox", "agents", "inbox"],'
                   ' composeAt: 0 };\n')
        body = "console.log(JSON.stringify(dockOrder()));\n"
        script = prelude + self._block(
            "function dockOrder", "// The single order every drop target") + body
        proc = subprocess.run([NODE, "-e", script], capture_output=True,
                              text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])
        order = json.loads(proc.stdout)
        self.assertEqual(order, ["compose", "logs", "inbox", "agents"])
        self.assertEqual(len(order), len(set(order)))


@unittest.skipUnless(BROWSER, "no Chromium browser on this host")
class RenderedSelectionTests(unittest.TestCase):
    """Real page: Logs paints in its box, nothing paints beside a box."""

    def test_selecting_logs_paints_it_in_its_box_with_content(self):
        report = run_page(PROBE_LOGS, "1440,900")
        self.assertEqual(report["errors"], [])
        self.assertTrue(report["before"]["chip"], "Logs must be selectable")
        self.assertFalse(report["before"]["shown"])
        after = report["after"]
        self.assertTrue(after["shown"], "a selected panel must be visible")
        self.assertTrue(after["inBox"], "it must paint inside its box")
        self.assertIn("hello from the log", after["viewText"])
        # The activation is recorded by id in memory only: the payload must not
        # carry it, or a reload would paint the chip as chosen.
        self.assertEqual(after["selected"], "")
        self.assertEqual(after["boxParent"], "box1")
        self.assertTrue(after["logsSeen"])
        self.assertEqual(after["bar"], "logs")
        self.assertTrue(report["noStandalone"], report["after"]["standalone"])
        self.assertTrue(report["allInside"])

        reloaded = run_page(PROBE_LOGS_RELOAD, "1440,900",
                            seed=seed_payload(json.loads(report["raw"])))
        self.assertEqual(reloaded["errors"], [])
        self.assertTrue(reloaded["shown"])
        self.assertTrue(reloaded["inBox"])
        self.assertIn("hello from the log", reloaded["viewText"])
        # A reload restores the placement (the panel is painted in its box) but
        # not a selected chip: nothing was activated in this page.
        self.assertEqual(reloaded["selected"], "")
        self.assertEqual(reloaded["bar"], "")
        self.assertTrue(reloaded["noStandalone"])
        self.assertTrue(reloaded["allInside"])

    def test_no_header_selection_paints_a_panel_beside_a_box(self):
        report = run_page(PROBE_EVERY_CHIP, "1440,900")
        self.assertEqual(report["errors"], [])
        self.assertTrue(report["steps"], "the header strips must offer panels")
        for step in report["steps"]:
            # The activation is id-keyed in memory (the bar), never stored.
            self.assertEqual(step["bar"], step["id"], step)
            self.assertEqual(step["selected"], "", step)
            self.assertEqual(step["standalone"], [], step)
            self.assertTrue(step["allInside"], step)
            self.assertTrue(step["shownPanel"], step)
        self.assertEqual(report["final"]["standalone"], [])
        self.assertTrue(report["final"]["allInside"])
        self.assertEqual(report["final"]["selected"], "")
        self.assertEqual(report["final"]["bar"], report["steps"][-1]["bar"])

    def test_stale_selected_history_does_not_mark_the_chip(self):
        # 2026-11-28 human report: "our history panel option takes on a
        # different style from all the other options ... it appears selected."
        # History lives on workspace 4 by default, so it is a pull tab on
        # workspace 1; a payload that still carried selected=history painted it
        # with the accent border and inset ring on every reload. A stored
        # selection is an activation record, not a resting state.
        fresh = run_page(PROBE_DEFAULT_PAYLOAD, "1440,900")
        self.assertEqual(fresh["errors"], [])
        payload = json.loads(fresh["raw"])
        self.assertEqual(payload.get("selected"), "",
                         "a fresh layout must not store a selection")
        payload["selected"] = "history"
        for size in ("1440,900", "1280,720"):
            report = run_page(PROBE_STALE_SELECTION, size,
                              seed=seed_payload(payload))
            self.assertEqual(report["errors"], [], size)
            self.assertTrue(report["historyChip"],
                            "History must be offered in a strip: " + size)
            self.assertTrue(report["siblingChip"], size)
            # No chip carries the selected mark, and History's resting paint is
            # exactly its sibling's (no accent border, no inset ring).
            self.assertEqual(report["marked"], [], size)
            self.assertFalse(report["historyCurrent"], size)
            self.assertNotIn("on", report["historyClass"].split(), size)
            self.assertEqual(report["historyStyle"], report["siblingStyle"], size)
            # The stale id is neither restored nor re-stored.
            self.assertEqual(report["selected"], "", size)
            self.assertEqual(report["bar"], "", size)

    def test_mobile_drive_shell_lists_five_destinations(self):
        report = run_page(PROBE_MOBILE, "600,900")
        self.assertEqual(report["errors"], [])
        self.assertTrue(report["mobile"])
        self.assertTrue(report["appShown"])
        self.assertEqual(report["tabs"], ["home", "queue", "info", "waiting", "send"])
        self.assertEqual(report["selected"], ["home"])
        self.assertEqual(report["screens"], ["ms-home"])
        self.assertTrue(report["headerHidden"],
                        "desktop header painted over the mobile shell")
        self.assertTrue(report["mainHidden"],
                        "desktop panel grid painted over the mobile shell")
        self.assertTrue(report["oldTabsHidden"],
                        "old swipe strip painted under the drive shell")
        self.assertTrue(report["logsHidden"],
                        "Logs is intentionally off the Option A mobile shell")
        self.assertEqual(report["overflow"], 0)
        self.assertLessEqual(report["appOverflow"], 1)

    def test_mobile_info_shows_header_then_terminal_and_keeps_subtab(self):
        for size in ("390,844", "600,900"):
            with self.subTest(size=size):
                report = run_page(PROBE_MOBILE_INFO, size, stub=INFO_FETCH_STUB)
                self.assertEqual(report["errors"], [])
                self.assertEqual(report["tabs"],
                                 ["home", "queue", "info", "waiting", "send"])
                header = report["header"]
                self.assertEqual(header["screen"], ["ms-info"])
                self.assertEqual(header["headerSelected"], "true")
                self.assertEqual(header["termSelected"], "false")
                self.assertTrue(header["headShown"])
                self.assertFalse(header["termShown"])
                # Both Following-panel nodes are reused inside the Info panes.
                self.assertTrue(header["inHead"])
                self.assertTrue(header["inTerm"])
                self.assertTrue(header["progressShown"])
                self.assertEqual(header["subject"], "Do <b>work</b>")
                self.assertEqual(header["agent"], "agent ops")
                self.assertEqual(header["status"], "running")
                self.assertEqual(header["turn"], "2")
                self.assertTrue(header["turnShown"])
                self.assertTrue(header["timingShown"])
                self.assertIn("api", header["api"])
                self.assertIn("tools", header["tooltime"])
                self.assertTrue(header["emptyHidden"])
                self.assertIn("run <task>", header["transcript"])
                self.assertIn("working on it", header["transcript"])
                term = report["terminal"]
                self.assertEqual(term["headerSelected"], "false")
                self.assertEqual(term["termSelected"], "true")
                self.assertFalse(term["headShown"])
                self.assertTrue(term["termShown"])
                self.assertTrue(term["transcriptShown"])
                # A poll re-renders Home/Queue/Waiting but keeps the terminal sub-tab.
                after = report["afterPoll"]
                self.assertEqual(after["headerSelected"], "false")
                self.assertEqual(after["termSelected"], "true")
                self.assertFalse(after["headShown"])
                self.assertTrue(after["termShown"])
                self.assertEqual(after["tab"], ["info"])
                self.assertTrue(report["back"]["headShown"])
                self.assertFalse(report["back"]["termShown"])
                self.assertTrue(report["back"]["progressShown"])
                # Both themes repaint the reused header via the ms-* tokens,
                # and the Info sub-tab keeps a 44px touch target.
                self.assertEqual(report["dark"]["theme"], "dark")
                self.assertEqual(report["light"]["theme"], "light")
                self.assertNotEqual(report["dark"]["bg"], report["light"]["bg"])
                self.assertGreaterEqual(report["dark"]["tabHeight"], 44)
                # Panels drawer gets the Following panel's nodes back, and the
                # Info view remounts them when the drawer closes.
                self.assertTrue(report["panels"]["open"])
                self.assertTrue(report["panels"]["progressInFollow"])
                self.assertTrue(report["panels"]["transcriptInFollow"])
                self.assertFalse(report["closed"]["open"])
                self.assertTrue(report["closed"]["progressInHead"])
                self.assertTrue(report["closed"]["transcriptInTerm"])
                self.assertEqual(report["overflow"], 0)
                self.assertLessEqual(report["appOverflow"], 1)

    def test_desktop_following_panel_is_not_moved_into_info(self):
        report = run_page(PROBE_DESKTOP_FOLLOWING, "1440,900")
        self.assertEqual(report["errors"], [])
        self.assertTrue(report["appHidden"])
        self.assertFalse(report["progressInMapp"])
        self.assertFalse(report["transcriptInMapp"])
        self.assertTrue(report["progressInFollow"])
        self.assertTrue(report["transcriptInFollow"])
        self.assertTrue(report["followShown"])
        self.assertEqual(report["tabs"],
                         ["home", "queue", "info", "waiting", "send"])


PANEL_IDS = ["follow", "agents", "queue", "backlog", "active",
             "inbox", "outbox", "artifacts", "prs", "metrics",
             "history", "logs", "notes", "providers", "tools", "project-services",
             "routines"]

# A chip paints for every panel that lives on another workspace and is boxed,
# so these two payloads are the real selector sets: the everyday layout (eight
# panels elsewhere) and the widest one (every panel elsewhere).
TYPICAL_OFF = ["agents", "queue", "backlog", "artifacts", "prs",
               "metrics", "history"]


def _off_workspace_payload(off_workspace):
    placement = {p: ("w2" if p in off_workspace else "w1") for p in PANEL_IDS}
    placement["compose"] = "w1"
    parent = {p: ("box2" if p in off_workspace else "box1") for p in PANEL_IDS}
    return {"rev": 8, "workspace": "w1", "order": PANEL_IDS,
            "placement": placement, "composeAt": 0,
            "boxes": ["box1", "box2"],
            "boxPlacement": {"box1": "w1", "box2": "w2"},
            "boxAt": {"box1": 0, "box2": 0}, "boxParent": parent,
            "hiddenWs": {"w1": {}, "w2": {}, "w3": {}, "w4": {}}}


PROBE_HEADER_ROWS = HELPERS + r"""
setTimeout(function () {
  var out = { errors: errors };
  try {
    // One band per visual row: items whose spans overlap share a band.
    function bands(els) {
      var found = [];
      els.forEach(function (el) {
        var b = el.getBoundingClientRect();
        if (b.width < 1 || b.height < 1) return;
        var hit = null;
        found.forEach(function (row) {
          if (b.top < row.bottom - 0.5 && b.bottom > row.top + 0.5) hit = row;
        });
        if (hit) {
          hit.top = Math.min(hit.top, b.top);
          hit.bottom = Math.max(hit.bottom, b.bottom);
        } else {
          found.push({ top: b.top, bottom: b.bottom });
        }
      });
      return found;
    }
    var header = document.querySelector("header");
    var button = document.querySelector("#dock-add-panel");
    var menu = document.querySelector("#dock-pull");
    out.headerRows = bands(Array.prototype.slice.call(header.children)).length;
    out.headerH = Math.round(header.getBoundingClientRect().height);
    out.tabRows = bands(Array.prototype.slice.call(
      document.querySelectorAll("#dock-workspaces .ws-tab"))).length;
    out.buttonW = Math.round(button.getBoundingClientRect().width);
    out.buttonH = Math.round(button.getBoundingClientRect().height);
    out.buttonLabel = button.getAttribute("aria-label");
    out.menuHidden = !!menu.hidden;
    out.menuShown = shown(menu);
    out.selectorChipsVisible = Array.prototype.slice.call(
      document.querySelectorAll("#dock-bar .pull-tab, #dock-add-panel"))
      .filter(shown).length;
    out.overflow = Math.max(0, document.documentElement.scrollWidth -
                               window.innerWidth);
  } catch (e) { out.errors.push(String(e && e.stack || e)); }
  report(out);
}, 1600);
"""


DEPLOY_FETCH_STUB = r"""
window.fetch = function (url) {
  var path = String(url || "");
  function reply(body) {
    return Promise.resolve(new Response(JSON.stringify(body), {
      status: 200, headers: { "Content-Type": "application/json" } }));
  }
  if (path.indexOf("/api/state") >= 0) {
    return reply({
      ts: "2026-12-02T03:00:00Z",
      restart_pending: { queued: false, reason: "", requested_at: null,
                         age_seconds: null, target: null, targets: [] },
      deploy: __DEPLOY_STATE__
    });
  }
  return reply({});
};
"""

PROBE_DEPLOY_WIDGET = HELPERS + r"""
setTimeout(function () {
  var out = { errors: errors };
  try {
    function bands(els) {
      var found = [];
      els.forEach(function (el) {
        var b = el.getBoundingClientRect();
        if (b.width < 1 || b.height < 1) return;
        var hit = null;
        found.forEach(function (row) {
          if (b.top < row.bottom - 0.5 && b.bottom > row.top + 0.5) hit = row;
        });
        if (hit) {
          hit.top = Math.min(hit.top, b.top);
          hit.bottom = Math.max(hit.bottom, b.bottom);
        } else {
          found.push({ top: b.top, bottom: b.bottom });
        }
      });
      return found;
    }
    function rect(el) {
      if (!el) return null;
      var r = el.getBoundingClientRect();
      return { left: r.left, right: r.right, top: r.top, bottom: r.bottom,
               width: r.width, height: r.height };
    }
    function overlap(a, b) {
      if (!a || !b || a.width < 1 || b.width < 1) return false;
      return a.left < b.right - 0.5 && a.right > b.left + 0.5 &&
             a.top < b.bottom - 0.5 && a.bottom > b.top + 0.5;
    }
    var header = document.querySelector("header");
    var widget = document.querySelector("#deploy-release");
    var clock = document.querySelector("#clock");
    var help = document.querySelector("#help-open");
    var health = document.querySelector("#health");
    var brand = document.querySelector("header .brand");
    var dock = document.querySelector("#dock-bar");
    var tabs = document.querySelector("#mobile-tabs");
    var mobileBar = document.querySelector("#mobile-bar");
    var w = rect(widget);
    out.header = {
      rows: bands(Array.prototype.slice.call(header.children)).length,
      h: Math.round(header.getBoundingClientRect().height),
      overflow: Math.max(0, document.documentElement.scrollWidth - window.innerWidth)
    };
    out.widget = { shown: shown(widget), text: widget.textContent,
                   title: widget.title,
                   deploying: widget.classList.contains("deploying"),
                   rect: w };
    out.overlap = {
      clock: overlap(w, rect(clock)),
      help: overlap(w, rect(help)),
      health: overlap(w, rect(health)),
      brand: overlap(w, rect(brand)),
      dock: overlap(w, rect(dock)),
      tabs: overlap(w, rect(tabs)),
      mobileBar: overlap(w, rect(mobileBar))
    };
    out.clock = rect(clock);
    out.help = rect(help);
    out.dock = rect(dock);
    var appEl = document.querySelector("#mapp");
    out.headerShown = shown(header);
    out.appShown = !!(appEl && shown(appEl));
    out.driveTabs = Array.prototype.slice.call(
      document.querySelectorAll("#mapp .ms-tab"))
      .map(function (el) { return el.getAttribute("data-ms-tab"); });
    out.appOverflow = appEl ? Math.max(0, appEl.scrollWidth - appEl.clientWidth) : 0;
    out.overflow = Math.max(0, document.documentElement.scrollWidth - window.innerWidth);
    out.viewport = window.innerWidth;
  } catch (e) { out.errors.push(String(e && e.stack || e)); }
  report(out);
}, 1700);
"""

PROBE_ADD_MENU = HELPERS + r"""
setTimeout(function () {
  var out = { errors: errors };
  try {
    function cols(el) {
      var t = getComputedStyle(el).gridTemplateColumns || "";
      return t.split(/\s+/).filter(function (v) { return v && v !== "none"; });
    }
    function boxCount() {
      return document.querySelectorAll("#left > .panel.box").length;
    }
    function visibleBox() {
      return Array.prototype.slice.call(
        document.querySelectorAll("#left > .panel.box")).filter(shown)[0] || null;
    }
    var button = document.querySelector("#dock-add-panel");
    var menu = document.querySelector("#dock-pull");
    var chips = Array.prototype.slice.call(menu.querySelectorAll(".pull-tab"));
    out.closed = { expanded: button.getAttribute("aria-expanded"),
                   hidden: !!menu.hidden, shown: shown(menu),
                   chipCount: chips.length, columns: cols(menu).length,
                   ids: chips.map(function (c) { return c.dataset.panel; }),
                   hiddenChips: Array.prototype.slice.call(
                     document.querySelectorAll("#dock-hidden [data-panel]"))
                     .map(function (el) { return el.dataset.panel; }),
                   draggable: chips.every(function (c) { return c.draggable; }),
                   grip: chips.every(function (c) {
                     return (getComputedStyle(c, "::before").content || "")
                       .indexOf("\u2807") >= 0; }) };
    button.click();
    out.opened = { expanded: button.getAttribute("aria-expanded"),
                   hidden: !!menu.hidden, shown: shown(menu),
                   chipCount: menu.querySelectorAll(".pull-tab").length,
                   columns: cols(menu).length };
    // Drag a chip that lives on another workspace into the first visible box
    // on this workspace. The drop must not close the menu.
    var chip = menu.querySelector('.pull-tab[data-panel="artifacts"]') ||
               menu.querySelector(".pull-tab");
    var pid = chip && chip.dataset.panel;
    var box = visibleBox();
    var body = box && box.querySelector(".box-body");
    var dt = new DataTransfer();
    chip.dispatchEvent(new DragEvent("dragstart",
      { bubbles: true, cancelable: true, dataTransfer: dt }));
    body.dispatchEvent(new DragEvent("drop",
      { bubbles: true, cancelable: true, dataTransfer: dt }));
    var moved = panelNode(pid);
    out.afterDrop = {
      expanded: button.getAttribute("aria-expanded"),
      hidden: !!menu.hidden, shown: shown(menu),
      inBoxHere: !!(moved && moved.closest(".box-body")),
      placement: (dockState().placement || {})[pid],
      ids: Array.prototype.slice.call(menu.querySelectorAll(".pull-tab"))
        .map(function (c) { return c.dataset.panel; }),
      chipCount: menu.querySelectorAll(".pull-tab").length };
    // A click outside closes it; reopening then Escape closes it again.
    document.body.dispatchEvent(new MouseEvent("click",
      { bubbles: true, cancelable: true }));
    out.outside = { expanded: button.getAttribute("aria-expanded"),
                    hidden: !!menu.hidden };
    button.click();
    out.reopened = { expanded: button.getAttribute("aria-expanded"),
                     hidden: !!menu.hidden };
    document.dispatchEvent(new KeyboardEvent("keydown",
      { key: "Escape", bubbles: true, cancelable: true }));
    out.escape = { expanded: button.getAttribute("aria-expanded"),
                   hidden: !!menu.hidden };
    var beforeBoxes = boxCount();
    document.querySelector("#dock-add-box").click();
    out.addBox = { before: beforeBoxes, after: boxCount() };
    // Closed menu = no header growth: one row at the measured width.
    function bands(els) {
      var found = [];
      els.forEach(function (el) {
        var b = el.getBoundingClientRect();
        if (b.width < 1 || b.height < 1) return;
        var hit = null;
        found.forEach(function (row) {
          if (b.top < row.bottom - 0.5 && b.bottom > row.top + 0.5) hit = row;
        });
        if (hit) {
          hit.top = Math.min(hit.top, b.top);
          hit.bottom = Math.max(hit.bottom, b.bottom);
        } else {
          found.push({ top: b.top, bottom: b.bottom });
        }
      });
      return found;
    }
    var header = document.querySelector("header");
    out.header = { rows: bands(Array.prototype.slice.call(header.children)).length,
                   buttonW: Math.round(button.getBoundingClientRect().width),
                   overflow: Math.max(0, document.documentElement.scrollWidth -
                                          window.innerWidth) };
  } catch (e) { out.errors.push(String(e && e.stack || e)); }
  report(out);
}, 1600);
"""


PROBE_HIDDEN_PANELS_MENU = HELPERS + r"""
setTimeout(function () {
  var out = { errors: errors };
  try {
    var button = document.querySelector("#dock-add-panel");
    var menu = document.querySelector("#dock-pull");
    function chipIds() {
      return Array.prototype.slice.call(menu.querySelectorAll(".pull-tab"))
        .map(function (c) { return c.dataset.panel; });
    }
    function hiddenIds() {
      return Array.prototype.slice.call(
        document.querySelectorAll("#dock-hidden [data-panel]"))
        .map(function (el) { return el.dataset.panel; });
    }
    out.before = {
      chips: chipIds(), hidden: hiddenIds(),
      agentsShown: shown(panelNode("agents")),
      logsShown: shown(panelNode("logs")),
      addBox: !!document.querySelector("#dock-add-box"),
    };
    button.click();
    var logsChip = menu.querySelector('.pull-tab[data-panel="logs"]');
    out.logsChip = !!logsChip;
    out.agentsChip = !!menu.querySelector('.pull-tab[data-panel="agents"]');
    // The keyboard path is the reveal: Enter selects the panel into a box.
    if (logsChip) {
      logsChip.dispatchEvent(new KeyboardEvent("keydown",
        { key: "Enter", bubbles: true, cancelable: true }));
    }
    var logs = panelNode("logs");
    out.after = {
      chips: chipIds(), hidden: hiddenIds(),
      logsShown: shown(logs),
      logsInBox: !!(logs && logs.closest(".box-body")),
      menuOpen: !menu.hidden,
    };
  } catch (e) { out.errors.push(String(e && e.stack || e)); }
  report(out);
}, 1600);
"""

# Human report 2026-12-03 (web): "the send work add panel icon renders
# outside the panel dropdown, when it should be included in the dropdown. the
# add box icon is the only one outside that menu." Send work is a workspace
# panel badge, so a hidden composer belongs in the menu; the header must carry
# no Send work control beside it. The probe also drags the badge into a box to
# prove the reveal still works and the menu stays open across the drop.
PROBE_HIDDEN_SEND = HELPERS + r"""
setTimeout(function () {
  var out = { errors: errors };
  try {
    var button = document.querySelector("#dock-add-panel");
    var menu = document.querySelector("#dock-pull");
    var compose = document.querySelector("#compose-panel");
    var strip = document.querySelector("#dock-hidden");
    function menuIds() {
      return Array.prototype.slice.call(menu.querySelectorAll(".pull-tab"))
        .map(function (c) { return c.dataset.panel; });
    }
    function headerPanelControls() {
      return Array.prototype.slice.call(
        document.querySelectorAll("header [data-panel]"))
        .filter(function (el) { return !el.closest("#dock-pull"); })
        .map(function (el) { return el.dataset.panel; });
    }
    out.before = {
      composeShown: shown(compose),
      menuIds: menuIds(),
      hiddenChips: Array.prototype.slice.call(
        document.querySelectorAll("#dock-hidden [data-panel]"))
        .map(function (el) { return el.dataset.panel; }),
      stripShown: !!strip,
      outside: headerPanelControls(),
      addBox: shown(document.querySelector("#dock-add-box")),
      overflow: document.documentElement.scrollWidth - window.innerWidth
    };
    button.click();
    var chip = menu.querySelector('.pull-tab[data-panel="compose"]');
    out.chip = !!chip;
    out.chipTitle = chip ? chip.title : "";
    out.chipDraggable = chip ? chip.draggable : null;
    out.columns = (getComputedStyle(menu).gridTemplateColumns || "")
      .split(/\s+/).filter(function (v) { return v && v !== "none"; }).length;
    var cr = chip ? chip.getBoundingClientRect() : null;
    var mr = menu.getBoundingClientRect();
    out.geometry = {
      chipLeft: Math.round(cr ? cr.left : -1),
      chipRight: Math.round(cr ? cr.right : -1),
      menuLeft: Math.round(mr.left),
      menuRight: Math.round(mr.right),
      viewport: window.innerWidth
    };
    var box = Array.prototype.slice.call(
      document.querySelectorAll("#left > .panel.box")).filter(shown)[0];
    var body = box && box.querySelector(".box-body");
    out.dropped = !!(chip && body);
    if (out.dropped) {
      var dt = new DataTransfer();
      chip.dispatchEvent(new DragEvent("dragstart",
        { bubbles: true, cancelable: true, dataTransfer: dt }));
      body.dispatchEvent(new DragEvent("drop",
        { bubbles: true, cancelable: true, dataTransfer: dt }));
    }
    var state = dockState();
    out.after = {
      composeShown: shown(compose),
      inBox: !!(compose && compose.closest(".box-body")),
      hiddenChipCount: document.querySelectorAll(
        "#dock-hidden [data-panel]").length,
      menuOpen: !menu.hidden,
      expanded: button.getAttribute("aria-expanded"),
      menuIds: menuIds(),
      placement: (state.placement || {}).compose,
      outside: headerPanelControls(),
      overflow: document.documentElement.scrollWidth - window.innerWidth
    };
  } catch (e) { out.errors.push(String(e && e.stack || e)); }
  report(out);
}, 1600);
"""

PROBE_MENU_FITS = HELPERS + r"""
setTimeout(function () {
  var out = { errors: errors };
  try {
    var button = document.querySelector("#dock-add-panel");
    var menu = document.querySelector("#dock-pull");
    button.click();
    var rect = menu.getBoundingClientRect();
    out.open = shown(menu);
    out.left = Math.round(rect.left);
    out.right = Math.round(rect.right);
    out.width = Math.round(rect.width);
    out.viewport = window.innerWidth;
    out.columns = (getComputedStyle(menu).gridTemplateColumns || "")
      .split(/\s+/).filter(function (v) { return v && v !== "none"; }).length;
  } catch (e) { out.errors.push(String(e && e.stack || e)); }
  report(out);
}, 1400);
"""


@unittest.skipUnless(BROWSER, "headless Chromium is required to render the header")
class RenderedChipUniquenessTests(unittest.TestCase):
    """Each panel offers at most one header chip on every workspace.

    2026-11-28 human report: "panel selection chips are duplicated on
    workspaces 2,3,4." A stored order that listed a panel twice became two
    sections in dockOrder(); the paint is keyed by panel id, so the panel's
    home workspace looked right while the other three emitted one pull chip
    per repeat. The 2026-11-29 Add Panel menu lists every non-hidden panel on
    every workspace, so the same repeat would now duplicate a menu row. The
    load-time repair keeps the first slot only.
    """

    def test_repeated_order_ids_emit_one_chip_per_workspace(self):
        report = run_page(PROBE_CHIP_UNIQUENESS, "1440,900",
                          seed=seed_payload(_duplicate_order_payload()))
        self.assertEqual(report["errors"], [])
        per = report["perWorkspace"]
        for ws in ("w1", "w2", "w3", "w4"):
            chips = per[ws]
            ids = [c["id"] for c in chips]
            labels = [c["label"] for c in chips]
            self.assertEqual(len(ids), len(set(ids)),
                             ws + " repeated a panel chip: " + repr(ids))
            self.assertEqual(len(labels), len(set(labels)),
                             ws + " repeated a chip label: " + repr(labels))
            # The menu and the painted set partition the panels on every
            # workspace: no chip repeats, no chip is also on screen, and every
            # panel is reachable one way or the other. The hidden strip adds
            # nothing while no panel carries a hide flag (2026-11-29).
            menu = [c["id"] for c in chips if c["host"] == "pull"]
            painted = report["painted"][ws]
            self.assertFalse(set(menu) & set(painted),
                             ws + " offers a panel that is already painted")
            # Send work is the one non-panel section: it has no node in the
            # #left paint query, so it is offered by the menu on the
            # workspaces that do not own it and absent on its home (w1 here).
            self.assertLessEqual(set(menu) - set(PANEL_IDS), {"compose"}, ws)
            self.assertLessEqual(set(painted) - set(PANEL_IDS), set(), ws)
            self.assertEqual(sorted(set(menu + painted) & set(PANEL_IDS)),
                             sorted(PANEL_IDS), ws)
            self.assertEqual("compose" in menu, ws != "w1", ws)
            self.assertEqual([c for c in chips if c["host"] == "hidden"], [],
                             ws)
        # The repair is written back once, so the next load starts clean.
        order = report["order"]
        self.assertEqual(len(order), len(set(order)), order)


@unittest.skipUnless(BROWSER, "headless Chromium is required to render the header")
class RenderedHeaderRowTests(unittest.TestCase):
    """The desktop header stays one row whatever the panel set.

    Before 2026-11-28 the strip kept one chip row, so its max-content widened
    #dock-bar past the header budget and pushed the clock strip and Help onto
    another header row. That build let the chips wrap inside a bounded strip;
    the 2026-11-29 follow-up replaces the inline strip with one fixed-width
    Add Panel button and puts the chips in an out-of-flow menu, so the header
    cannot grow with the panel count at all. The widest case (14 panels) still
    has to report a single header row at 1440x900 and 1280x720.
    """

    def _assert_one_header_row(self, report, size):
        self.assertEqual(report["errors"], [], size)
        self.assertEqual(report["headerRows"], 1,
                         "header wrapped at " + size)
        self.assertEqual(report["tabRows"], 1,
                         "workspace tabs wrapped at " + size)
        self.assertEqual(report["overflow"], 0,
                         "page scrolls sideways at " + size)
        # Closed by default: the chips are out of flow, so the header carries
        # exactly the Add Panel button and no visible chip.
        self.assertTrue(report["menuHidden"], size)
        self.assertFalse(report["menuShown"], size)
        self.assertEqual(report["selectorChipsVisible"], 1, size)
        self.assertEqual(report["buttonW"], 64,
                         "Add Panel button did not stay fixed-size at " + size)
        self.assertEqual(report["buttonLabel"], "Add Panel", size)

    def test_typical_layout_keeps_the_header_on_one_row(self):
        payload = _off_workspace_payload(TYPICAL_OFF)
        for size in ("1440,900", "1280,720"):
            report = run_page(PROBE_HEADER_ROWS, size, seed=seed_payload(payload))
            self._assert_one_header_row(report, size)

    def test_every_panel_elsewhere_keeps_the_header_on_one_row(self):
        payload = _off_workspace_payload(PANEL_IDS)
        for size in ("1440,900", "1280,720"):
            report = run_page(PROBE_HEADER_ROWS, size, seed=seed_payload(payload))
            self._assert_one_header_row(report, size)

    def _deploy_stub(self, deploy):
        return DEPLOY_FETCH_STUB.replace("__DEPLOY_STATE__", json.dumps(deploy))

    def test_deployed_widget_sits_left_of_clock_without_header_shift(self):
        sha = "a" * 40
        state = {
            "ts": "2026-12-02T03:00:00Z", "state": "deployed",
            "in_progress": False,
            "deployed": {"release": sha, "sha": sha,
                          "created_at": "2026-12-01T10:00:00Z",
                          "activated_at": "2026-12-01T10:05:00Z"},
            "deploy": None,
        }
        for size in ("1440,900", "1280,720"):
            baseline = run_page(PROBE_DEPLOY_WIDGET, size, stub=FETCH_STUB)
            self.assertEqual(baseline["errors"], [], size)
            self.assertFalse(baseline["widget"]["shown"], size)
            report = run_page(PROBE_DEPLOY_WIDGET, size,
                              stub=self._deploy_stub(state))
            self.assertEqual(report["errors"], [], size)
            self.assertEqual(report["header"]["rows"], 1,
                             "deploy widget wrapped the header at " + size)
            self.assertEqual(report["header"]["overflow"], 0, size)
            # Same one-line header height as when the widget is absent.
            self.assertEqual(report["header"]["h"], baseline["header"]["h"],
                             "deploy widget grew the header at " + size)
            widget = report["widget"]
            self.assertTrue(widget["shown"], size)
            self.assertEqual("release " + sha[:7], widget["text"], size)
            self.assertIn(sha, widget["title"], size)
            self.assertIn("activated 2026-12-01T10:05:00Z", widget["title"], size)
            self.assertFalse(widget["deploying"], size)
            # Immediately left of the clock, with the header gap between them.
            self.assertLessEqual(widget["rect"]["right"],
                                 report["clock"]["left"], size)
            self.assertLessEqual(report["clock"]["left"] - widget["rect"]["right"],
                                 16, size)
            self.assertGreaterEqual(widget["rect"]["left"],
                                    report["dock"]["right"] - 0.5, size)
            self.assertLessEqual(report["clock"]["right"],
                                 report["help"]["left"] + 0.5, size)

    def test_in_progress_widget_stays_compact_and_distinct(self):
        sha = "a" * 40
        target = "b" * 40
        state = {
            "ts": "2026-12-02T03:00:00Z", "state": "in_progress",
            "in_progress": True,
            "deployed": {"release": sha, "sha": sha},
            "deploy": {"status": "running", "operation": "apply",
                        "active": True, "release": target,
                        "started_at": "2026-12-02T03:00:00Z"},
        }
        report = run_page(PROBE_DEPLOY_WIDGET, "1280,720",
                          stub=self._deploy_stub(state))
        self.assertEqual(report["errors"], [])
        self.assertEqual(report["header"]["rows"], 1)
        self.assertEqual(report["header"]["overflow"], 0)
        widget = report["widget"]
        self.assertTrue(widget["shown"])
        self.assertTrue(widget["deploying"])
        self.assertEqual("deploying " + target[:7], widget["text"])
        self.assertLessEqual(widget["rect"]["right"], report["clock"]["left"])

    def test_mobile_drive_shell_replaces_the_header_controls(self):
        # Option A hides the desktop header (and its deploy widget) on the
        # mobile gate in favour of the drive shell's own top bar.
        sha = "a" * 40
        state = {
            "ts": "2026-12-02T03:00:00Z", "state": "deployed",
            "in_progress": False,
            "deployed": {"release": sha, "sha": sha,
                          "created_at": "2026-12-01T10:00:00Z"},
            "deploy": None,
        }
        for size in ("390,844", "600,900"):
            report = run_page(PROBE_DEPLOY_WIDGET, size,
                              stub=self._deploy_stub(state))
            self.assertEqual(report["errors"], [], size)
            self.assertEqual(report["header"]["overflow"], 0, size)
            self.assertFalse(report["headerShown"],
                             "old header painted over the drive shell at " + size)
            self.assertTrue(report["appShown"], size)
            self.assertEqual(report["driveTabs"],
                             ["home", "queue", "info", "waiting", "send"], size)
            self.assertEqual(report["overflow"], 0, size)
            self.assertLessEqual(report["appOverflow"], 1, size)


PROBE_MOBILE_DOCK = HELPERS + r"""
setTimeout(function () {
  var out = { errors: errors };
  try {
    function vis(sel) {
      var el = document.querySelector(sel);
      return el ? shown(el) : null;
    }
    out.button = vis("#dock-add-panel");
    out.menu = vis("#dock-pull");
    out.addBox = vis("#dock-add-box");
    out.workspaces = vis("#dock-workspaces");
    out.mobileTabs = vis("#mobile-tabs");
    out.app = vis("#mapp");
    out.driveTabs = Array.prototype.slice.call(
      document.querySelectorAll("#mapp .ms-tab"))
      .map(function (el) { return el.getAttribute("data-ms-tab"); });
    var appEl = document.querySelector("#mapp");
    out.appOverflow = appEl ? Math.max(0, appEl.scrollWidth - appEl.clientWidth) : 0;
    out.overflow = Math.max(0, document.documentElement.scrollWidth -
                               window.innerWidth);
  } catch (e) { out.errors.push(String(e && e.stack || e)); }
  report(out);
}, 1400);
"""


@unittest.skipUnless(BROWSER, "headless Chromium is required to render the menu")
class RenderedAddPanelMenuTests(unittest.TestCase):
    """The Add Panel button is the desktop header's only selector entry point.

    The button is the only header control that can open the palette; the menu
    is a 4-column grid of the same draggable chips. A chip drop into a box
    rehomes the panel and must leave the menu open so several panels can be
    dragged in a row. Only the button, Escape or a click outside closes it.
    """

    def test_menu_is_the_only_selector_and_survives_a_drop(self):
        report = run_page(PROBE_ADD_MENU, "1440,900")
        self.assertEqual(report["errors"], [])
        closed = report["closed"]
        self.assertEqual(closed["expanded"], "false")
        self.assertTrue(closed["hidden"])
        self.assertFalse(closed["shown"])
        # A fresh dock boxes workspace 1's panels, so the menu offers the nine
        # panels that are not on screen here - never one that already is
        # (human 2026-11-29: "add panel menu should not show already visible
        # panels"). No panel stands outside the menu as a restore chip.
        painted_here = ["follow", "active", "inbox", "outbox", "notes"]
        expected = [p for p in PANEL_IDS if p not in painted_here]
        self.assertEqual(closed["ids"], expected)
        self.assertNotIn("follow", closed["ids"])
        self.assertEqual(closed["hiddenChips"], [])
        self.assertEqual(closed["chipCount"], len(expected))
        self.assertTrue(closed["draggable"])
        self.assertTrue(closed["grip"], "a menu chip lost its grip glyph")
        opened = report["opened"]
        self.assertEqual(opened["expanded"], "true")
        self.assertFalse(opened["hidden"])
        self.assertTrue(opened["shown"])
        self.assertEqual(opened["chipCount"], len(expected))
        self.assertEqual(opened["columns"], 4,
                         "the open menu is not a 4-column grid")
        drop = report["afterDrop"]
        self.assertEqual(drop["expanded"], "true",
                         "a drop closed the Add Panel menu")
        self.assertFalse(drop["hidden"])
        self.assertTrue(drop["shown"])
        self.assertTrue(drop["inBoxHere"],
                        "the dragged chip did not land in the box")
        self.assertEqual(drop["placement"], "w1",
                         "the drop did not rehome the panel")
        # The panel is painted here now, so its chip leaves the menu.
        self.assertNotIn("artifacts", drop["ids"])
        self.assertEqual(drop["chipCount"], len(expected) - 1)
        self.assertEqual(report["outside"],
                         {"expanded": "false", "hidden": True})
        self.assertEqual(report["reopened"],
                         {"expanded": "true", "hidden": False})
        self.assertEqual(report["escape"],
                         {"expanded": "false", "hidden": True})
        self.assertEqual(report["addBox"]["after"],
                         report["addBox"]["before"] + 1)
        self.assertEqual(report["header"]["rows"], 1)
        self.assertEqual(report["header"]["buttonW"], 64)
        self.assertEqual(report["header"]["overflow"], 0)

    def test_hidden_panels_are_menu_chips_and_recoverable(self):
        # Human 2026-11-29: the standalone "Agents"/"Logs" controls outside the
        # Add Panel menu are hidden-panel restore chips. They must be menu
        # entries instead, with no chip outside the menu, and Enter on it
        # still reveals the panel inside a box. + Box stays.
        fresh = run_page(PROBE_DEFAULT_PAYLOAD, "1440,900")
        self.assertEqual(fresh["errors"], [])
        payload = json.loads(fresh["raw"])
        payload["hiddenWs"]["w4"]["agents"] = True
        payload["hiddenWs"]["w1"]["logs"] = True
        payload.get("boxParent", {}).pop("logs", None)
        for size in ("1440,900", "1280,720"):
            report = run_page(PROBE_HIDDEN_PANELS_MENU, size,
                              seed=seed_payload(payload))
            self.assertEqual(report["errors"], [], size)
            before = report["before"]
            self.assertFalse(before["agentsShown"], size)
            self.assertFalse(before["logsShown"], size)
            self.assertTrue(before["addBox"], size)
            # Both hidden panels are offered in the menu, and no panel chip
            # stands outside it.
            self.assertIn("agents", before["chips"], size)
            self.assertIn("logs", before["chips"], size)
            self.assertEqual(before["hidden"], [], size)
            self.assertTrue(report["agentsChip"], size)
            self.assertTrue(report["logsChip"], size)
            after = report["after"]
            self.assertTrue(after["menuOpen"], size)
            self.assertTrue(after["logsShown"], size)
            self.assertTrue(after["logsInBox"], size)
            self.assertNotIn("logs", after["chips"], size)
            self.assertEqual(after["hidden"], [], size)

    def test_hidden_send_work_is_a_menu_badge_not_a_header_icon(self):
        # Human report 2026-12-03 (web): the Send work add-panel icon rendered
        # outside the Add Panel dropdown; '+ Box' must be the only control
        # outside the menu. A hidden composer is now a menu chip and no header
        # control carries it; dragging that chip into a box still reveals it and
        # leaves the menu open (the #1008 drop behaviour).
        fresh = run_page(PROBE_DEFAULT_PAYLOAD, "1440,900")
        self.assertEqual(fresh["errors"], [])
        payload = json.loads(fresh["raw"])
        payload["hiddenWs"]["w1"]["compose"] = True
        for size in ("1440,900", "1280,720"):
            report = run_page(PROBE_HIDDEN_SEND, size,
                              seed=seed_payload(payload))
            self.assertEqual(report["errors"], [], size)
            before = report["before"]
            self.assertFalse(before["composeShown"], size)
            self.assertIn("compose", before["menuIds"], size)
            self.assertEqual(before["hiddenChips"], [], size)
            self.assertFalse(before["stripShown"], size)
            self.assertEqual(before["outside"], [],
                             "a Send work control stands outside the menu at " +
                             size)
            self.assertTrue(before["addBox"], size)
            self.assertEqual(before["overflow"], 0, size)
            self.assertTrue(report["chip"], size)
            self.assertTrue(report["dropped"], size)
            self.assertTrue(report["chipDraggable"], size)
            self.assertIn("Interact", report["chipTitle"], size)
            self.assertEqual(report["columns"], 4, size)
            geom = report["geometry"]
            self.assertGreaterEqual(geom["chipLeft"], geom["menuLeft"], size)
            self.assertLessEqual(geom["chipRight"], geom["menuRight"], size)
            self.assertLessEqual(geom["menuRight"], geom["viewport"], size)
            after = report["after"]
            self.assertTrue(after["composeShown"], size)
            self.assertTrue(after["inBox"], size)
            self.assertEqual(after["placement"], "w1", size)
            self.assertEqual(after["hiddenChipCount"], 0, size)
            self.assertTrue(after["menuOpen"], size)
            self.assertEqual(after["expanded"], "true", size)
            self.assertNotIn("compose", after["menuIds"], size)
            self.assertEqual(after["outside"], [], size)
            self.assertEqual(after["overflow"], 0, size)

    def test_narrow_desktop_keeps_the_open_menu_inside_the_viewport(self):
        # 901-1099px is desktop chrome: the header may wrap, so the button is
        # not far enough left for a left-anchored 30rem menu. A menu that runs
        # past the viewport is unreachable (body overflow:hidden), so the open
        # menu must stay inside it at every width the desktop dock serves.
        payload = _off_workspace_payload(TYPICAL_OFF)
        for size in ("1000,900", "930,900"):
            report = run_page(PROBE_MENU_FITS, size,
                              seed=seed_payload(payload))
            self.assertEqual(report["errors"], [], size)
            self.assertTrue(report["open"], size)
            self.assertEqual(report["columns"], 4, size)
            self.assertGreaterEqual(report["left"], 0,
                                    "menu clips off the left edge at " + size)
            self.assertLessEqual(report["right"], report["viewport"],
                                 "menu clips off the right edge at " + size)

    def test_mobile_gate_shows_the_drive_shell_as_the_selector(self):
        report = run_page(PROBE_MOBILE_DOCK, "600,900")
        self.assertEqual(report["errors"], [])
        self.assertFalse(report["button"], "Add Panel button painted on mobile")
        self.assertFalse(report["menu"], "Add Panel menu painted on mobile")
        self.assertFalse(report["addBox"], "+ Box painted on mobile")
        self.assertFalse(report["workspaces"], "workspace tabs painted on mobile")
        self.assertFalse(report["mobileTabs"],
                         "the old swipe strip painted under the drive shell")
        self.assertTrue(report["app"], "the drive-first shell is not painted")
        self.assertEqual(report["driveTabs"],
                         ["home", "queue", "info", "waiting", "send"])
        self.assertEqual(report["overflow"], 0)
        self.assertLessEqual(report["appOverflow"], 1)


@unittest.skipUnless(NODE, "node is required to boot the logs renderer")
class LogsEmptyStateBlockTests(unittest.TestCase):
    """An empty source list must not hide the panel that carries the copy."""

    def test_empty_sources_keep_the_panel_and_show_the_empty_copy(self):
        html = INDEX.read_text(encoding="utf-8")
        start = html.index("function renderLogSources")
        block = html[start:html.index("function setLogStatus", start)]
        prelude = r"""
const toggles = [];
function makeEl(id) {
  const classes = new Set();
  const el = {
    id: id, hidden: false, disabled: false, value: "", textContent: "",
    innerHTML: "", children: [], classes: classes,
    classList: {
      add(c) { classes.add(c); toggles.push([id, "add", c]); },
      remove(c) { classes.delete(c); toggles.push([id, "remove", c]); },
      contains(c) { return classes.has(c); },
      toggle(c, on) {
        const next = on === undefined ? !classes.has(c) : !!on;
        if (next) classes.add(c); else classes.delete(c);
        toggles.push([id, "toggle", c, next]);
        return next;
      },
    },
    appendChild(child) { el.children.push(child); },
  };
  return el;
}
const elements = {};
["#logs-source", "#logs-empty", "#logs-view", "#logs-source-note",
 "#logs-panel"].forEach((sel) => { elements[sel] = makeEl(sel); });
const logState = { sources: [], current: "", loadError: "" };
const document = { createElement(tag) { return makeEl(tag); } };
function $(sel) { return elements[sel] || null; }
function logSourceStatusLabel() { return ""; }
function logSourceNote() { return ""; }
"""
        body = r"""
const out = {};
renderLogSources();
out.emptyHidden = elements["#logs-empty"].hidden;
out.viewText = elements["#logs-view"].textContent;
out.pickerDisabled = elements["#logs-source"].disabled;
out.panelClasses = Array.from(elements["#logs-panel"].classes);
out.toggles = toggles.slice();
logState.sources = [{ id: "main", label: "Main", state: "live" }];
logState.current = "main";
renderLogSources();
out.populated = {
  emptyHidden: elements["#logs-empty"].hidden,
  pickerDisabled: elements["#logs-source"].disabled,
  optionCount: elements["#logs-source"].children.length,
  panelClasses: Array.from(elements["#logs-panel"].classes),
};
console.log(JSON.stringify(out));
"""
        proc = subprocess.run([NODE, "-e", prelude + block + body],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])
        report = json.loads(proc.stdout)
        # An empty list is a state of the panel, not a reason to remove it:
        # the copy lives inside the box the human added.
        self.assertFalse(report["emptyHidden"])
        self.assertTrue(report["viewText"].strip())
        self.assertTrue(report["pickerDisabled"])
        self.assertNotIn("no-source", report["panelClasses"])
        self.assertNotIn("hidden-panel", report["panelClasses"])
        self.assertFalse(
            any("no-source" in str(step) or "hidden" in str(step)
                for step in report["toggles"]),
            "renderLogSources() must not hide the panel: " + str(report["toggles"]))
        self.assertTrue(report["populated"]["emptyHidden"])
        self.assertFalse(report["populated"]["pickerDisabled"])
        self.assertEqual(report["populated"]["optionCount"], 1)
        self.assertNotIn("no-source", report["populated"]["panelClasses"])


@unittest.skipUnless(BROWSER, "no Chromium browser on this host")
class RenderedLogsEmptySourcesTests(unittest.TestCase):
    """Empty /api/logs/sources paints the panel's copy inside its box."""

    def assertPaintedInsideBox(self, report):
        self.assertEqual(report["errors"], [])
        self.assertTrue(report["before"]["chip"], "Logs must be selectable")
        self.assertTrue(report["before"]["box"], "a box must exist")
        self.assertFalse(report["before"]["shown"],
                         "the stale payload starts with Logs unseen")
        after = report["after"]
        self.assertTrue(after["shown"], "the panel must be visible after placement")
        self.assertTrue(after["inBox"], "it must paint inside its box")
        self.assertTrue(after["logsSeen"])
        self.assertEqual(after["boxParent"], "box1")
        self.assertFalse(after["boxEmpty"], "the box must not look empty")
        self.assertFalse(after["emptyHidden"],
                         "the empty state must render inside the box")
        self.assertIn("No log sources", after["emptyText"])
        self.assertIn("logs", after["painted"])

    def test_dragging_logs_into_a_box_with_no_sources_explains_itself(self):
        report = run_page(PROBE_LOGS_DROP, "1440,900",
                          seed=seed_payload(stale_logs_payload()),
                          stub=FETCH_STUB_EMPTY_SOURCES)
        self.assertEqual(report["before"]["hidden"], True)
        self.assertFalse(report["before"]["logsSeen"])
        self.assertPaintedInsideBox(report)

    def test_selecting_logs_with_no_sources_explains_itself(self):
        report = run_page(PROBE_LOGS_SELECT, "1440,900",
                          seed=seed_payload(stale_logs_payload()),
                          stub=FETCH_STUB_EMPTY_SOURCES)
        self.assertPaintedInsideBox(report)

    def test_dragging_logs_with_sources_paints_its_stream(self):
        report = run_page(PROBE_LOGS_DROP, "1440,900",
                          seed=seed_payload(stale_logs_payload()))
        self.assertEqual(report["errors"], [])
        after = report["after"]
        self.assertTrue(after["shown"])
        self.assertTrue(after["inBox"])
        self.assertIn("hello from the log", after["viewText"])

    def test_mobile_drive_shell_hides_logs_without_overflow(self):
        # Option A replaces the per-panel swipe pages with four destinations,
        # so Logs (and its empty-state copy) stays on the desktop dock.
        report = run_page(PROBE_MOBILE_EMPTY_LOGS, "600,900",
                          stub=FETCH_STUB_EMPTY_SOURCES)
        self.assertEqual(report["errors"], [])
        self.assertTrue(report["mobile"])
        self.assertTrue(report["appShown"])
        self.assertEqual(report["tabs"], ["home", "queue", "info", "waiting", "send"])
        self.assertTrue(report["logsHidden"])
        self.assertEqual(report["overflow"], 0)
        self.assertLessEqual(report["appOverflow"], 1)

    def test_boxed_logs_paints_on_load_even_when_the_flag_never_saw_it(self):
        # A payload may hold a container membership without the logsSeen flag
        # (the seed predates the panel), and its stored placement can disagree
        # with the container's workspace. Either one used to paint the box head
        # over an invisible member; the loader now reads membership as the
        # opt-in and repairs the pair on load.
        fresh = run_page(PROBE_DEFAULT_PAYLOAD, "1440,900")
        payload = json.loads(fresh["raw"])
        box = (payload.get("boxes") or ["box1"])[0]
        box_ws = (payload.get("boxPlacement") or {}).get(box, "w1")
        payload["logsSeen"] = False
        payload["boxParent"] = dict(payload.get("boxParent") or {}, logs=box)
        payload["placement"] = dict(
            payload.get("placement") or {},
            logs="w2" if box_ws == "w1" else "w1")
        payload["hidden"] = {}
        payload["hiddenWs"] = dict((ws, {}) for ws in ("w1", "w2", "w3", "w4"))
        report = run_page(PROBE_LOGS_ON_LOAD, "1440,900",
                          seed=seed_payload(payload),
                          stub=FETCH_STUB_EMPTY_SOURCES)
        self.assertEqual(report["errors"], [])
        logs = report["logs"]
        self.assertTrue(logs["shown"], report)
        self.assertTrue(logs["inBox"], report)
        self.assertTrue(logs["logsSeen"], report)
        self.assertEqual(logs["placement"], box_ws)
        self.assertNotEqual(logs["display"], "none", report)

    def test_unseen_logs_stay_hidden_with_no_sources(self):
        # The deliberate one-time default hide is untouched: a browser that
        # never opted in must not auto-show the panel, even when the list is
        # empty.
        report = run_page(PROBE_LOGS_UNSEEN, "1440,900",
                          stub=FETCH_STUB_EMPTY_SOURCES)
        self.assertEqual(report["errors"], [])
        self.assertFalse(report["shown"])
        self.assertFalse(report["logsSeen"])
        self.assertNotIn("logs", report["painted"])


@unittest.skipUnless(BROWSER, "no Chromium browser on this host")
class RenderedLogsForeignSourceTests(unittest.TestCase):
    """A foreign-site row explains itself instead of fetching a missing id."""

    def assertExplainsItself(self, after):
        self.assertTrue(after["shown"], "the panel must stay visible")
        self.assertIn("only available at site office", after["optionText"])
        self.assertIn("Unavailable source: Office UpstreamApp prod",
                      after["noteText"])
        self.assertFalse(after["noteHidden"])
        self.assertEqual(after["viewText"],
                         "Log output is only available at site office.")
        self.assertTrue(after["errorHidden"],
                        "the note already says why; no duplicate error line")
        self.assertTrue(after["followDisabled"],
                        "a display-only row has no follower to pause")
        targeted = [f for f in after["fetches"] if "upstream-app-prod" in f]
        self.assertEqual(targeted, [],
                         "no request may target the placeholder id")

    def test_selecting_a_foreign_site_source_explains_itself(self):
        report = run_page(PROBE_LOGS_PLACEHOLDER, "1440,900",
                          seed=seed_payload(stale_logs_payload()),
                          stub=FETCH_STUB_PLACEHOLDER_SOURCE)
        self.assertEqual(report["errors"], [])
        self.assertTrue(report["before"]["box"], "a box must exist")
        self.assertTrue(report["after"]["inBox"],
                        "it must paint inside its box")
        self.assertEqual(report["after"]["optionValue"], "upstream-app-prod")
        self.assertExplainsItself(report["after"])

    def test_mobile_drive_shell_fits_a_narrow_phone(self):
        # A foreign-site log source stays off the mobile shell too; the desktop
        # test above proves the explanation copy. Here the drive shell must
        # still fit 360px without a horizontal scrollbar or JS error.
        report = run_page(PROBE_MOBILE_EMPTY_LOGS, "360,844",
                          stub=FETCH_STUB_PLACEHOLDER_SOURCE)
        self.assertEqual(report["errors"], [])
        self.assertTrue(report["mobile"])
        self.assertTrue(report["appShown"])
        self.assertEqual(report["tabs"], ["home", "queue", "info", "waiting", "send"])
        self.assertTrue(report["logsHidden"])
        self.assertEqual(report["overflow"], 0)
        self.assertLessEqual(report["appOverflow"], 1)


if __name__ == "__main__":
    unittest.main()
