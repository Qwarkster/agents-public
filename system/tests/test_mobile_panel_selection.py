"""Mobile panel selector: selection must stay on the chosen panel id.

Human report 2026-11-27: "once a panel is selected, the selector menu moves
itself to a different item, instead of staying on the selected one." The tab
strip used to derive the selected slot from scroll position / a stored index,
so a re-render (add, remove, reorder) or the scroller settling mid-jump could
move the highlight to a neighbour.

The harness boots the page's real mobile-shell block in node with a minimal
DOM, derives the page ids from the page itself (PANELS + COMPOSE), and drives
selection, reorder, removal, reload and a stray scroll. Run with:

    python3 -m unittest system.tests.test_mobile_panel_selection -v
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import unittest
from pathlib import Path

DEFAULT_INDEX = Path(__file__).resolve().parents[1] / "agentsctl" / "static" / "index.html"
INDEX = Path(os.environ.get("AGENTS_PANEL_INDEX") or DEFAULT_INDEX)

START = "const MOBILE_MQ = "
END = "// --8<-- end mobile-shell:pure"

HARNESS = r"""
const PAGE_IDS = __PAGE_IDS__;
const COMPOSE = "compose";

class El {
  constructor(tag) {
    this.tagName = String(tag).toUpperCase();
    this.children = [];
    this.dataset = {};
    this.attrs = {};
    this.classes = new Set();
    this.className = "";
    this.textContent = "";
    this.hidden = false;
    this.value = "";
    this.id = "";
    this.type = "";
    this.tabIndex = 0;
    this.offsetLeft = 0;
    this.offsetWidth = 60;
    this.clientWidth = 0;
    this.scrollWidth = 0;
    this.scrollLeft = 0;
    this._rect = { left: 0, top: 0, right: 0, bottom: 0, width: 0, height: 0 };
    this._handlers = {};
    this._html = "";
    this.parentNode = null;
    const self = this;
    this.style = {
      props: {},
      setProperty(k, v) { this.props[k] = v; },
      removeProperty(k) { delete this.props[k]; },
    };
    this.classList = {
      add(c) { self.classes.add(c); },
      remove(c) { self.classes.delete(c); },
      contains(c) { return self.classes.has(c); },
      toggle(c, on) {
        const next = on === undefined ? !self.classes.has(c) : !!on;
        if (next) self.classes.add(c); else self.classes.delete(c);
        return next;
      },
    };
  }
  set innerHTML(v) {
    if (v === "") this.children.length = 0;
    this._html = String(v);
  }
  get innerHTML() { return this._html; }
  setAttribute(k, v) {
    this.attrs[k] = String(v);
    if (k.indexOf("data-") === 0) {
      const camel = k.slice(5).replace(/-([a-z])/g, (m, c) => c.toUpperCase());
      this.dataset[camel] = String(v);
    }
  }
  getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; }
  removeAttribute(k) { delete this.attrs[k]; }
  appendChild(child) { this.children.push(child); child.parentNode = this; return child; }
  append(...kids) { kids.forEach((k) => this.appendChild(k)); }
  removeChild(child) {
    const i = this.children.indexOf(child);
    if (i >= 0) this.children.splice(i, 1);
    child.parentNode = null;
    return child;
  }
  querySelector(sel) {
    if (!sel || sel.charAt(0) !== ".") return null;
    const name = sel.slice(1);
    return this.children.find((c) => c.className === name || c.classes.has(name)) || null;
  }
  querySelectorAll(sel) {
    if (sel === "[data-mobile-tab]") return this.children.slice();
    if (sel && sel.charAt(0) === ".") {
      const name = sel.slice(1);
      return this.children.filter((c) => c.className === name || c.classes.has(name));
    }
    return [];
  }
  getBoundingClientRect() { return Object.assign({}, this._rect); }
  // The real scroller lands a jump at the page's slot and fires scroll.
  scrollIntoView() {
    const pages = visualPages();
    const i = pages.indexOf(this);
    if (i >= 0) {
      main.scrollLeft = i * main.clientWidth;
      layoutPages();
      main.fire("scroll");
    }
  }
  addEventListener(type, fn) { (this._handlers[type] = this._handlers[type] || []).push(fn); }
  removeEventListener() {}
  fire(type) { (this._handlers[type] || []).forEach((fn) => fn({ type: type })); }
  focus() {}
  scrollTo() {}
  contains() { return false; }
}

const panels = {};
PAGE_IDS.forEach((id) => { const el = new El("section"); el.id = "panel-" + id; panels[id] = el; });
function panelEl(id) { return panels[id] || null; }
function panelName(id) { return String(id).charAt(0).toUpperCase() + String(id).slice(1); }

let dockOrder = PAGE_IDS.slice();
function dockSections() { return dockOrder.slice(); }
function hiddenAnywhere() { return false; }
function boxIsContainer() { return false; }
const state = { overview: { messages: [] } };
function outboxUnseenNeeds() { return []; }
function showPanel() {}
function openMessage() { return Promise.resolve(); }
function renderOverview() {}

const main = new El("main");
main.clientWidth = 390;
const nav = new El("nav");
nav.clientWidth = 300;
nav.scrollWidth = 600;
const bar = new El("div");
const send = new El("button");
const needs = new El("button");
const count = new El("span");
const els = {
  "#mobile-tabs": nav, "#mobile-bar": bar, "#mobile-send": send,
  "#mobile-needs": needs, "#mobile-needs-count": count,
};

function $(sel) { return els[sel] || main; }
const document = {
  body: new El("body"),
  querySelector(sel) { return sel === "main" ? main : (els[sel] || new El("div")); },
  querySelectorAll(sel) {
    if (sel === ".mobile-page") {
      return PAGE_IDS.map(panelEl).filter((el) => el && el.classList.contains("mobile-page"));
    }
    return [];
  },
  createElement(tag) { return new El(tag); },
};
// The real DOM fires a scroll event when the scroller moves; drive it here so
// the settle handler sees the same transition the browser would deliver.
const store = new Map();
const localStorage = {
  getItem(k) { return store.has(k) ? store.get(k) : null; },
  setItem(k, v) { store.set(k, String(v)); },
  removeItem(k) { store.delete(k); },
};
const requestAnimationFrame = (fn) => setTimeout(fn, 0);
const matchMedia = () => ({
  matches: true, media: "", onchange: null,
  addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {},
});
const window = { matchMedia: matchMedia, addEventListener() {} };

function layoutPages() {
  visualPages().forEach((el, i) => {
    if (el) el._rect.left = i * main.clientWidth - main.scrollLeft;
  });
}
// The rendered strip is a flex row: page order comes from --mobile-order when
// the shell wrote it, otherwise from document order (where the composer sits
// after #left no matter what its tab slot is). Modelling both is what makes
// "tab index i == page index i" checkable here.
const STRIP = PAGE_IDS.slice(1).map(panelEl).concat([panelEl(PAGE_IDS[0])]);
function visualIndex(el) {
  const raw = el && el.style ? el.style.props["--mobile-order"] : undefined;
  if (raw !== undefined && raw !== "") return Number(raw);
  return STRIP.indexOf(el) + 1000;
}
function visualPages() {
  return STRIP.slice().sort((a, b) => visualIndex(a) - visualIndex(b));
}
function highlighted() {
  return nav.children
    .filter((b) => b.getAttribute("aria-selected") === "true")
    .map((b) => b.dataset.mobileTab);
}
function renderedPages() { return mobilePages().map((el) => el.id.replace(/^panel-/, "")); }
function restingPage() {
  const pages = visualPages();
  const i = Math.round(main.scrollLeft / (main.clientWidth || 1));
  return pages[i] ? pages[i].id.replace(/^panel-/, "") : "";
}
function sleep(ms) { return new Promise((r) => setTimeout(r, ms)); }

__BLOCK__

(async () => {
  const failures = [];
  function check(name, cond, detail) {
    if (!cond) failures.push(name + (detail ? " :: " + detail : ""));
  }
  function snap() {
    return JSON.stringify({
      ids: mobileShell.ids, selected: mobileShell.selected,
      index: mobileShell.index, saved: readMobilePanel(),
      highlighted: highlighted(), resting: restingPage(), pages: renderedPages(),
    });
  }
  initMobileShell();
  await sleep(20);
  const ids = mobileShell.ids.slice();
  check("boot renders every page", ids.length === PAGE_IDS.length, snap());
  check("boot has exactly one highlighted tab", highlighted().length === 1, snap());
  // One ordered list drives tabs and slides: index i on the strip is tab i,
  // and the rendered page order is that same array (not document order).
  check("boot lists every panel", PAGE_IDS.every((id) => ids.indexOf(id) >= 0), snap());
  check("tab index equals page index",
        ids.every((id, i) => visualIndex(panelEl(id)) === i), snap());
  check("rendered page order matches tab order",
        visualPages().map((el) => el.id.replace(/^panel-/, "")).join() ===
        ids.join(), snap());

  // A one-step swipe crosses exactly one page, in both directions.
  mobileSelect(1, { instant: true });
  await sleep(350);
  const swipeFrom = mobileShell.selected;
  main.scrollLeft = (visualIndex(panelEl(swipeFrom)) + 1) * main.clientWidth;
  layoutPages();
  main.fire("scroll");
  await sleep(200);
  check("a one-step swipe moves exactly one page",
        mobileShell.selected === ids[ids.indexOf(swipeFrom) + 1], snap());
  main.scrollLeft = visualIndex(panelEl(swipeFrom)) * main.clientWidth;
  layoutPages();
  main.fire("scroll");
  await sleep(200);
  check("a one-step swipe back returns to the previous page",
        mobileShell.selected === swipeFrom, snap());

  // Select a page that is not the first, then verify the selector, the saved
  // key and the rendered page all name the same panel.
  const pick = ids[2];
  mobileSelect(2);
  await sleep(20);
  check("selection follows the chosen panel", mobileShell.selected === pick, snap());
  check("selector highlights the chosen panel", highlighted().join() === pick, snap());
  check("selection persists by id", readMobilePanel() === pick, snap());
  check("chosen page is the rendered page", renderedPages().includes(pick), snap());

  // Reorder: the selected panel moves to a different slot. The highlight must
  // travel with the panel, not stay on the slot.
  dockOrder = [ids[1], ids[3], pick, ids[0]];
  renderMobileTabs();
  await sleep(20);
  check("reorder keeps the chosen panel selected", mobileShell.selected === pick, snap());
  check("reorder highlights the chosen panel", highlighted().join() === pick, snap());
  check("reorder slot matches the chosen panel",
        mobileShell.ids[mobileShell.index] === pick, snap());
  check("reorder did not repoint the saved key", readMobilePanel() === pick, snap());

  // A re-render can briefly zero the scroller before the restored page lands.
  // That transition must not be read as a swipe to the first page.
  main.scrollLeft = 0;
  layoutPages();
  main.fire("scroll");
  await sleep(200);
  check("stray scroll does not move the selection", mobileShell.selected === pick, snap());
  check("stray scroll keeps the highlight on the chosen panel",
        highlighted().join() === pick, snap());
  check("stray scroll does not overwrite the saved key", readMobilePanel() === pick, snap());

  // A jump in flight passes intermediate pages; they are not user swipes.
  mobileSelect(3, { instant: true });
  await sleep(20);
  const jump = mobileShell.ids[3];
  main.scrollLeft = 0;
  layoutPages();
  main.fire("scroll");
  await sleep(200);
  check("in-flight jump is not re-read as a swipe", mobileShell.selected === jump, snap());
  check("jump highlight stays on the chosen panel", highlighted().join() === jump, snap());

  // Reload: a fresh boot resolves the saved panel id against the current list.
  const keep = mobileShell.selected;
  mobileShell.selected = "";
  mobileShell.index = 0;
  mobileShell.ids = [];
  dockOrder = PAGE_IDS.slice();
  renderMobileTabs();
  await sleep(20);
  check("reload restores the saved panel by id", mobileShell.selected === keep, snap());
  check("reload highlights the saved panel", highlighted().join() === keep, snap());

  // Removing the selected panel must not highlight a neighbour by stale slot:
  // the fallback is a real page, and it is both selected and rendered.
  dockOrder = PAGE_IDS.filter((id) => id !== keep);
  renderMobileTabs();
  await sleep(20);
  const fallback = mobileShell.selected;
  check("removal falls back to a real page",
        fallback && mobileShell.ids.indexOf(fallback) >= 0, snap());
  check("removal highlight is the selected page", highlighted().join() === fallback, snap());
  check("removal index is in range",
        mobileShell.index >= 0 && mobileShell.index < mobileShell.ids.length, snap());
  check("removal leaves no slot/selection mismatch",
        mobileShell.ids[mobileShell.index] === fallback, snap());

  // Removing a page that precedes the selection keeps the same panel.
  dockOrder = PAGE_IDS.slice();
  renderMobileTabs();
  await sleep(20);
  mobileSelect(PAGE_IDS.length - 1, { instant: true });
  await sleep(20);
  const last = mobileShell.selected;
  dockOrder = PAGE_IDS.slice(1);
  renderMobileTabs();
  await sleep(20);
  check("removing a preceding page keeps the selected panel",
        mobileShell.selected === last, snap());
  check("removing a preceding page keeps the highlight on it",
        highlighted().join() === last, snap());

  if (failures.length) {
    console.error("FAIL: mobile panel selection\n- " + failures.join("\n- "));
    process.exit(1);
  }
  console.log("PASS: mobile panel selection stays on the chosen panel id");
  process.exit(0);
})().catch((err) => {
  console.error("FAIL: harness threw :: " + (err && err.stack || err));
  process.exit(1);
});
"""


def page_ids(html: str) -> list[str]:
    """Derive the page ids from the page, not from pinned strings."""
    match = re.search(r"const PANELS = \[(.*?)\];", html, re.S)
    if not match:
        raise AssertionError("PANELS list not found in index.html")
    panels = re.findall(r'"([^"]+)"', match.group(1))
    compose = re.search(r'const COMPOSE = "([^"]+)";', html)
    if not compose:
        raise AssertionError("COMPOSE not found in index.html")
    # dock.order is PANELS and composeAt defaults to 0, so the mobile list is
    # Send work followed by every panel. The whole set, not a sample: the
    # strip must list every panel and the page order must be the same list.
    return [compose.group(1)] + panels

class MobilePanelSelectionTests(unittest.TestCase):
    def test_selection_stays_on_the_chosen_panel(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        html = INDEX.read_text(encoding="utf-8")
        start = html.index(START)
        block = html[start:html.index(END, start)]
        script = HARNESS.replace(
            "__PAGE_IDS__", json.dumps(page_ids(html))).replace("__BLOCK__", block)
        out = subprocess.run([node, "-e", script], capture_output=True,
                             text=True, timeout=90)
        self.assertEqual(0, out.returncode,
                         (out.stderr or "") + (out.stdout or ""))
        self.assertIn("PASS: mobile panel selection", out.stdout)


if __name__ == "__main__":
    unittest.main()
