// Boot the real panel script in a small DOM and drive the History controls.
//
// The History panel shows completed work only: bytes come from /api/messages
// (state=done), while pending user_review rows live in the Interact Review tab
// and the mobile Waiting view. The panel starts both the history and queue
// reads at boot; a queue payload update must never inject a review block,
// review rows, or Done/Clear reviews controls into History.
//
// The harness holds the queue answer, lets the history answer paint its done
// rows, then releases the queue and requires History to stay done-only. It
// then drives the filter controls and requires the done rows to be refetched
// in place with no review block appearing.
//
// Usage: node system/tests/history_controls_harness.mjs [path/to/index.html]
import fs from "fs";
import path from "path";
import vm from "vm";

const file = process.argv[2] || path.join(
  path.dirname(new URL(import.meta.url).pathname),
  "..", "agentsctl", "static", "index.html");
const html = fs.readFileSync(file, "utf8");
const match = html.match(/<script>([\s\S]*?)<\/script>/);
if (!match) {
  console.error("FAIL: no inline <script> block found in " + file);
  process.exit(1);
}
const code = match[1];

// ---- a DOM small enough to need, real enough to assert on ---------------
class Node {
  constructor(tag) {
    this.tagName = String(tag || "div").toUpperCase();
    this.children = [];
    this.parentNode = null;
    this.attrs = {};
    this.id = "";
    this.className = "";
    this.value = "";
    this.hidden = false;
    this.title = "";
    this._text = "";
    this.listeners = {};
    this.dataset = {};
    this.style = { setProperty() {}, removeProperty() {} };
    const self = this;
    this.classList = {
      add(name) {
        const set = new Set(String(self.className || "").split(/\s+/).filter(Boolean));
        set.add(name);
        self.className = [...set].join(" ");
      },
      remove(name) {
        const set = new Set(String(self.className || "").split(/\s+/).filter(Boolean));
        set.delete(name);
        self.className = [...set].join(" ");
      },
      toggle(name, on) {
        if (on === undefined) on = !self.classList.contains(name);
        if (on) self.classList.add(name);
        else self.classList.remove(name);
      },
      contains(name) {
        return String(self.className || "").split(/\s+/).includes(name);
      },
    };
  }
  get firstChild() { return this.children[0] || null; }
  get nextSibling() {
    if (!this.parentNode) return null;
    const index = this.parentNode.children.indexOf(this);
    return this.parentNode.children[index + 1] || null;
  }
  get textContent() {
    return this._text + this.children.map((child) => child.textContent).join("");
  }
  set textContent(text) {
    this._text = String(text == null ? "" : text);
    this.children.forEach((child) => { child.parentNode = null; });
    this.children = [];
  }
  setAttribute(name, value) {
    this.attrs[String(name)] = String(value);
    if (name === "id") this.id = String(value);
  }
  getAttribute(name) {
    return Object.prototype.hasOwnProperty.call(this.attrs, name)
      ? this.attrs[name] : null;
  }
  appendChild(node) {
    if (!node || typeof node !== "object") return node;
    if (node.parentNode) node.parentNode.removeChild(node);
    this.children.push(node);
    node.parentNode = this;
    return node;
  }
  append(...nodes) { nodes.forEach((node) => this.appendChild(node)); }
  insertBefore(node, ref) {
    const index = ref ? this.children.indexOf(ref) : -1;
    if (node.parentNode) node.parentNode.removeChild(node);
    if (index < 0) this.children.push(node);
    else this.children.splice(index, 0, node);
    node.parentNode = this;
    return node;
  }
  removeChild(node) {
    const index = this.children.indexOf(node);
    if (index >= 0) this.children.splice(index, 1);
    node.parentNode = null;
    return node;
  }
  remove(index) {
    if (index !== undefined) {
      const child = this.children[index];
      if (child) this.removeChild(child);
      return;
    }
    if (this.parentNode) this.parentNode.removeChild(this);
  }
  get options() { return this.children; }
  replaceChildren(...nodes) {
    this.children.forEach((child) => { child.parentNode = null; });
    this.children = [];
    nodes.forEach((node) => this.appendChild(node));
  }
  focus() {}
  blur() {}
  addEventListener(type, fn) {
    (this.listeners[type] = this.listeners[type] || []).push(fn);
  }
  removeEventListener(type, fn) {
    const list = this.listeners[type] || [];
    const index = list.indexOf(fn);
    if (index >= 0) list.splice(index, 1);
  }
  dispatchEvent(ev) {
    const event = ev || {};
    (this.listeners[event.type || ""] || []).slice()
      .forEach((fn) => fn.call(this, event));
    return true;
  }
  dispatch(type) {
    return this.dispatchEvent({ type, target: this, preventDefault() {},
                                stopPropagation() {} });
  }
  matches(sel) {
    // The selectors the panel and this check use: `#id`, `.class`, `tag` and
    // `tag.class`. Anything else simply does not match.
    const token = String(sel).trim();
    const parts = /^([a-zA-Z][\w-]*)?(?:#([\w-]+))?((?:\.[\w-]+)*)$/.exec(token);
    if (!parts) return false;
    const [tag, id, classes] = [parts[1], parts[2], parts[3]];
    if (tag && this.tagName !== tag.toUpperCase()) return false;
    if (id && this.id !== id) return false;
    return (classes ? classes.split(".").filter(Boolean) : [])
      .every((name) => this.classList.contains(name));
  }
  querySelectorAll(sel) {
    const found = [];
    const walk = (node) => node.children.forEach((child) => {
      if (child.matches && child.matches(sel)) found.push(child);
      if (child.children) walk(child);
    });
    walk(this);
    return found;
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  getBoundingClientRect() {
    return { top: 0, left: 0, right: 0, bottom: 0, width: 0, height: 0 };
  }
  scrollIntoView() {}
  set innerHTML(value) {
    this._text = "";
    this.children.forEach((child) => { child.parentNode = null; });
    this.children = [];
    if (value) this._text = "";
  }
  get innerHTML() { return ""; }
}

// Everything the panel touches that this check does not model answers with a
// harmless callable: the assertions only read the History panel.
function stub() {
  const target = function () {};
  return new Proxy(target, {
    apply() { return stub(); },
    get(t, p) {
      if (p === Symbol.toPrimitive) return () => "";
      if (p === "toString") return () => "";
      if (p === "then") return undefined;
      if (p === "length") return 0;
      if (p === Symbol.iterator) return function* () {};
      if (!(p in t)) t[p] = stub();
      return t[p];
    },
    // A stub target is a function, so a write to its own read-only props
    // (name, length) throws: the stub simply keeps the value it had.
    set(t, p, v) { try { t[p] = v; } catch (e) { /* read-only stub prop */ } return true; },
    has() { return true; },
  });
}

const real = new Map();
function pick(id) {
  if (!real.has(id)) real.set(id, new Node("div"));
  return real.get(id);
}
// The controls the script reads, plus the two containers it paints and the
// Send-work form the History msg-id buttons attach messages to.
["history", "history-rows", "history-q", "history-range", "history-agent",
 "history-project", "history-dates", "history-from", "history-to",
 "history-reset", "history-status", "send", "send-refs",
 "send-priority"].forEach(pick);
pick("history-q").value = "";
pick("history-range").value = "all";
let resetCount = 0;
pick("send").reset = () => { resetCount += 1; };
pick("send").querySelector = (sel) =>
  (sel === "#send-priority" ? pick("send-priority") : null);
// The markup gives both dropdowns their blank first option; mirror that so
// filling them keeps the same option list a browser would show.
["history-agent", "history-project"].forEach((id) => {
  const all = new Node("option");
  all.value = "";
  pick(id).append(all);
});

const body = new Node("body");
body.appendChild(pick("history"));
const document = {
  querySelector: (sel) => {
    if (typeof sel === "string" && sel.startsWith("#")) {
      const id = sel.slice(1);
      return real.has(id) ? real.get(id) : stub();
    }
    return stub();
  },
  querySelectorAll: () => [],
  getElementById: (id) => (real.has(id) ? real.get(id) : stub()),
  createElement: (tag) => new Node(tag),
  createElementNS: (ns, tag) => new Node(tag),
  createTextNode: (text) => ({ nodeValue: String(text), textContent: String(text) }),
  addEventListener: () => {},
  body,
  documentElement: pick("html"),
  activeElement: null,
  hidden: false,
};

const store = new Map();
// History lives off workspace 1 by default and panel loads are deferred until a
// panel is on screen: seed a layout that paints History on the active workspace.
store.set("agents.dock.v1", JSON.stringify({
  rev: 8, workspace: "w1",
  order: ["history", "queue", "inbox"],
  placement: { history: "w1", queue: "w1", inbox: "w1" },
  boxes: ["box1"], boxPlacement: { box1: "w1" },
  boxParent: { history: "box1", queue: "box1", inbox: "box1" },
  hiddenWs: { w1: {}, w2: {}, w3: {}, w4: {} },
}));
const mediaQuery = (query) => ({
  matches: false,
  media: String(query),
  onchange: null,
  addEventListener: () => {},
  removeEventListener: () => {},
  addListener: () => {},
  removeListener: () => {},
  dispatchEvent: () => false,
});

// ---- fixture server -----------------------------------------------------
// Subjects carry "alpha"; the range control selects by completion time, so
// the row count changes with the control and a stale paint is visible. Each
// row names a project, and the fixture applies project= in SQL-like fashion
// while the project facet stays scoped to state only, like the route.
const now = Date.now();
const hours = (n) => new Date(now - n * 3600 * 1000).toISOString();
const DONE = [
  { id: "msg_a1", state: "done", subject: "alpha one", recipient: "ops",
    project: "agents", run_id: "run_a1", completed_at: hours(1) },
  { id: "msg_a2", state: "done", subject: "alpha two", recipient: "ops",
    project: "frontend", run_id: "run_a2", completed_at: hours(48) },
  { id: "msg_b1", state: "done", subject: "beta one", recipient: "ops",
    project: "agents", run_id: "run_b1", completed_at: hours(72) },
  { id: "msg_c1", state: "done", subject: "gamma untagged", recipient: "ops",
    project: null, run_id: null, completed_at: hours(100) },
];
// Each message read carries the run telemetry the expanded details show:
// turns, token spend and run timing. msg_c1 has no runs, so its duration,
// turns and tokens stay hidden.
const RUNS = {
  msg_a1: [{ id: "run_a1", started_at: hours(1.05), ended_at: hours(1),
    turns: 7, usage: { running_total: 4321 } }],
  msg_a2: [{ id: "run_a2", started_at: hours(48.05), ended_at: hours(48),
    turns: 4, usage: { running_total: 2000 } }],
  msg_b1: [{ id: "run_b1", started_at: hours(72.02), ended_at: hours(72),
    turns: 2, tokens: { inputTokens: 1000, outputTokens: 500 } }],
};
const QUEUE = {
  agents: [{ name: "ops", items: [
    { id: "msg_r1", state: "user_review", subject: "review me",
      created_at: hours(1) },
  ] }],
};
const calls = [];
let releaseQueue = null;
function payload(url) {
  const u = String(url);
  const single = /^\/api\/messages\/([^/?#]+)$/.exec(u);
  if (single) {
    const id = decodeURIComponent(single[1]);
    const message = DONE.find((m) => m.id === id) || null;
    return { message, runs: RUNS[id] || [] };
  }
  if (u.startsWith("/api/messages")) {
    const q = /[?&]q=([^&]*)/.exec(u);
    const from = /[?&]from=([^&]*)/.exec(u);
    const project = /[?&]project=([^&]*)/.exec(u);
    const text = q ? decodeURIComponent(q[1]) : "";
    const after = from ? Date.parse(decodeURIComponent(from[1])) : null;
    const wanted = project
      ? decodeURIComponent(project[1]).split(",").map((v) => v.trim()).filter(Boolean)
      : [];
    const rows = DONE.filter((m) => (!text || m.subject.includes(text)) &&
      (after == null || Date.parse(m.completed_at) >= after) &&
      (!wanted.length || wanted.includes(String(m.project || "").trim())));
    const out = { messages: rows, total: rows.length };
    if (/[?&]facets=1(&|$)/.test(u)) {
      out.agents = ["ops"];
      if (/[?&]by=project(&|$)/.test(u) || /[?&]projects=1(&|$)/.test(u)) {
        const counts = new Map();
        DONE.forEach((m) => {
          const name = String(m.project || "").trim();
          if (!name || name === "-") return;
          counts.set(name, (counts.get(name) || 0) + 1);
        });
        out.projects = Array.from(counts.entries())
          .map(([name, count]) => ({ project: name, count }))
          .sort((a, b) => b.count - a.count || a.project.localeCompare(b.project));
      }
    }
    return out;
  }
  if (u.startsWith("/api/queue")) return QUEUE;
  if (u.startsWith("/api/overview")) return { agents: [], counts: { queue: 0 } };
  return {};
}
function respond(url) {
  return { ok: true, status: 200,
           json: () => Promise.resolve(payload(url)) };
}
const posted = [];
let postFails = false;
let formEntries = [["to", "ops"], ["type", "task"], ["priority", "normal"],
                   ["subject", "s"], ["body", "b"], ["project", ""]];
function HarnessFormData() {}
HarnessFormData.prototype.entries = function () { return formEntries.slice(); };
const alerts = [];
const ctxFetch = (url, opts) => {
  const u = String(url);
  calls.push(u);
  if (opts && opts.method === "POST") {
    const body = JSON.parse((opts && opts.body) || "{}");
    posted.push({ url: u, body });
    if (u === "/api/messages" && postFails) {
      return Promise.resolve({
        ok: false, status: 500,
        json: () => Promise.resolve({ error: "send failed" }),
      });
    }
    if (u === "/api/messages") {
      return Promise.resolve({
        ok: true, status: 201,
        json: () => Promise.resolve({ id: "msg_new", message: {} }),
      });
    }
    return Promise.resolve(respond(u));
  }
  if (u.startsWith("/api/queue")) {
    // Held until the history answer has painted, which is the boot ordering
    // that used to drop the review rows.
    return new Promise((resolve) => { releaseQueue = () => resolve(respond(u)); });
  }
  return Promise.resolve(respond(u));
};

const ctx = {
  document,
  location: { search: "?token=harness-token", pathname: "/", hash: "",
              href: "http://127.0.0.1:8787/?token=harness-token" },
  window: { addEventListener: () => {}, matchMedia: mediaQuery },
  matchMedia: mediaQuery,
  localStorage: {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => store.set(k, String(v)),
    removeItem: (k) => store.delete(k),
  },
  history: { replaceState: () => {} },
  fetch: ctxFetch,
  URL, URLSearchParams, JSON, Math, Number, String, Object, Array, Boolean, Date,
  Set, Map, Error, FormData: HarnessFormData, Promise, RegExp, isNaN, parseInt,
  parseFloat, encodeURIComponent, decodeURIComponent, setTimeout, clearTimeout,
  setInterval, clearInterval,
  EventSource: function () { this.close = () => {}; this.addEventListener = () => {}; },
  alert: (message) => { alerts.push(String(message)); },
  console,
};
ctx.globalThis = ctx;
vm.createContext(ctx);

let thrown = null;
try {
  vm.runInContext(code, ctx, { filename: "index-inline.js" });
} catch (err) {
  thrown = err;
}

// Detail-open calls are recorded so the run link can prove it opens the
// timeline without also opening the message row.
const opened = [];
ctx.openRun = (id, opts) => {
  opened.push(["run", id, !!(opts && opts.trigger)]);
  return Promise.resolve();
};
ctx.openMessage = (id) => {
  opened.push(["message", id]);
  return Promise.resolve();
};
// Following-panel reveal and the 24h clock are recorded for the row checks.
const followedPanels = [];
ctx.selectDockPanel = (id) => { followedPanels.push(id); return true; };
ctx.panelEl = () => null;
function hhmm(iso) {
  const d = new Date(Date.parse(iso));
  return String(d.getHours()).padStart(2, "0") + ":" +
    String(d.getMinutes()).padStart(2, "0");
}

const sleep = (ms) => new Promise((done) => setTimeout(done, ms));
// `const state` is a top-level lexical binding in the vm script, not a ctx
// property; read the live reference ids through the same context.
const refsOf = () => vm.runInContext("state.sendRefs.map((ref) => ref.id)", ctx);
async function until(fn, budget = 8000) {
  const started = Date.now();
  while (Date.now() - started < budget) {
    if (fn()) return true;
    await sleep(25);
  }
  return fn();
}
function rows() {
  return pick("history-rows").querySelectorAll("li.q-item")
    .map((li) => li.textContent.replace(/\s+/g, " ").trim());
}
function reviewBlock() {
  return pick("history-rows").querySelector("#history-review");
}
function historyReviewRows() {
  return pick("history-rows").querySelectorAll("li.q-item")
    .filter((li) => String(li.textContent || "").includes("user_review"))
    .map((li) => li.textContent.replace(/\s+/g, " ").trim());
}
function doneRows() {
  const list = pick("history-rows").querySelector("#history-list");
  return list ? list.querySelectorAll("li.q-item")
    .map((li) => li.textContent.replace(/\s+/g, " ").trim()) : [];
}
// Text a sighted reader sees in the collapsed row: hidden details are skipped.
function visibleText(node) {
  if (!node) return "";
  if (node.hidden) return "";
  if (!node.children) return String(node.textContent || "");
  return String(node._text || "") + node.children.map(visibleText).join("");
}
function rowById(id) {
  return pick("history-rows").querySelectorAll("li.q-item")
    .find((li) => li.getAttribute("data-history-msg") === id) || null;
}

(async () => {
  const problems = [];
  if (thrown) problems.push("script threw: " + String(thrown.message || thrown));

  // 1. The history read paints on its own; the queue answer is still held.
  await until(() => doneRows().length > 0);
  if (process.env.HISTORY_DEBUG) {
    console.error("DEBUG status:", JSON.stringify(pick("history-status").textContent),
                  "children:", pick("history-rows").children.length,
                  "boxes:", pick("history-rows").children.map(
                    (c) => c.tagName + "#" + c.id + "." + c.className).join(","),
                  "calls:", calls.filter((u) => u.includes("/api/messages") ||
                                          u.includes("/api/queue")).join(" | "));
    const list = pick("history-rows").querySelector("#history-list");
    console.error("DEBUG list:", list && list.tagName,
                  "children:", list && list.children.length,
                  "items:", list && list.children.map((c) => c.tagName + "." + c.className),
                  "match:", list && list.children[0] && list.children[0].matches(".q-item"));
  }
  if (!doneRows().length) problems.push("history never painted its first page");
  if (reviewBlock() || historyReviewRows().length) {
    problems.push("history painted review rows at boot");
  }

  // 1b. History rows carry no separate run badge or done badge; clicking the
  // row opens the message detail (and its run) as before.
  const firstList = pick("history-rows").querySelector("#history-list");
  const runBadges = firstList ? firstList.querySelectorAll("button.q-run") : [];
  if (runBadges.length) {
    problems.push("history row still rendered a run badge: " + runBadges.length);
  }
  const doneBadges = firstList ? firstList.querySelectorAll(".badge.done") : [];
  if (doneBadges.length) {
    problems.push("done history rows still rendered a done badge: " + doneBadges.length);
  }
  const firstRow = firstList && firstList.querySelector("li.q-item");
  if (!firstRow) {
    problems.push("history row did not render for the click check");
  } else {
    firstRow.onclick();
    if (opened.length !== 1 || opened[0][0] !== "message" ||
        opened[0][1] !== "msg_a1") {
      problems.push("row click did not open its message: " + JSON.stringify(opened));
    }
  }

  // 1c. The History msg id is a link-styled button: clicking it attaches the
  // message to Send work without opening the detail (stopPropagation), chips
  // paint under the body row, clicking again toggles it off, and the remove
  // button drops one chip with its accessible label.
  {
    const refsBox = pick("send-refs");
    const buttons = firstList ? firstList.querySelectorAll("button.q-id.q-ref") : [];
    if (buttons.length !== 4) {
      problems.push("history rows did not render an interactive msg id per row: " +
                    buttons.length);
    } else {
      const idBtn = buttons[0];
      if (idBtn.textContent !== "") {
        problems.push("msg id button still rendered raw text: " +
                      JSON.stringify(idBtn.textContent));
      }
      const icon = idBtn.querySelector("svg");
      if (!icon || icon.tagName !== "SVG" || !icon.querySelector("path")) {
        problems.push("msg id button missing its message-bubble icon");
      }
      if (String(idBtn.getAttribute("aria-label") || "").indexOf("Send work") === -1) {
        problems.push("msg id button missing accessible label: " +
                      JSON.stringify(idBtn.getAttribute("aria-label")));
      }
      if (idBtn.getAttribute("aria-pressed") !== "false") {
        problems.push("msg id button aria-pressed started as " +
                      JSON.stringify(idBtn.getAttribute("aria-pressed")));
      }
      if (String(idBtn.title || "").indexOf("alpha one") === -1) {
        problems.push("msg id tooltip did not expose the subject: " +
                      JSON.stringify(idBtn.title));
      }
      if (idBtn.type !== "button") {
        problems.push("msg id control was not a type=button: " + idBtn.type);
      }
      const openedBefore = opened.length;
      let stopped = false;
      idBtn.onclick({ stopPropagation() { stopped = true; } });
      if (!stopped) problems.push("msg id click did not stop propagation");
      if (opened.length !== openedBefore) {
        problems.push("msg id click opened message detail: " + JSON.stringify(opened));
      }
      if (idBtn.getAttribute("aria-pressed") !== "true") {
        problems.push("msg id button aria-pressed did not turn true after attach");
      }
      if (refsBox.hidden) problems.push("Send references stayed hidden after adding");
      let chips = refsBox.querySelectorAll(".send-ref");
      if (chips.length !== 1 ||
          chips[0].textContent.indexOf("msg_a1") === -1 ||
          String(chips[0].title || "").indexOf("alpha one") === -1) {
        problems.push("Send reference chip missing id/subject: " +
                      JSON.stringify(chips.map((c) => [c.textContent, c.title])));
      }
      if (chips[0]) {
        const remove = chips[0].querySelector("button.send-ref-remove");
        if (!remove ||
            remove.getAttribute("aria-label") !== "Remove reference msg_a1") {
          problems.push("chip remove button missing its aria-label");
        }
      }
      // Clicking the same msg id again toggles it off instead of duplicating.
      idBtn.onclick({ stopPropagation() {} });
      chips = refsBox.querySelectorAll(".send-ref");
      if (!refsBox.hidden || chips.length !== 0) {
        problems.push("re-clicking the msg id did not toggle the reference off");
      }
      if (idBtn.getAttribute("aria-pressed") !== "false") {
        problems.push("msg id button aria-pressed did not return false after detach");
      }
      // Two distinct messages are allowed; removing one keeps the other.
      idBtn.onclick({ stopPropagation() {} });
      buttons[1].onclick({ stopPropagation() {} });
      chips = refsBox.querySelectorAll(".send-ref");
      if (chips.length !== 2) {
        problems.push("two distinct references did not both render: " + chips.length);
      }
      const remove = chips[0] && chips[0].querySelector("button.send-ref-remove");
      if (remove) {
        let removeStopped = false;
        remove.onclick({ stopPropagation() { removeStopped = true; } });
        if (!removeStopped) problems.push("remove reference click did not stop propagation");
      }
      chips = refsBox.querySelectorAll(".send-ref");
      if (chips.length !== 1 ||
          chips[0].textContent.indexOf("msg_a2") === -1) {
        problems.push("remove button did not drop only its chip: " +
                      JSON.stringify(chips.map((c) => c.textContent)));
      }
      // Re-add msg_a1 so the later submit payload carries two references.
      idBtn.onclick({ stopPropagation() {} });
      if (refsBox.querySelectorAll(".send-ref").length !== 2) {
        problems.push("re-adding a removed reference failed");
      }
    }
  }

  // 1d. Collapsed rows show the subject (the title toggles details), the
  // finish clock (24h hh:mm) and a follow icon; done rows carry no done
  // badge. The title opens details (recipient, project, timestamp, run
  // duration, attach-ref, total turns and tokens) without navigating, the
  // keyboard toggles too, the follow icon opens the run in Following without
  // toggling details, and a message without run telemetry hides the missing
  // stats instead of faking zeros.
  {
    const li = firstRow;
    const head = li && li.querySelector(".q-history-head");
    const title = head && head.querySelector(".t");
    const details = li && li.querySelector(".q-details");
    if (!head || !title) {
      problems.push("history row missing its title disclosure control");
    } else if (!details) {
      problems.push("history row missing its details block");
    } else {
      if (li.querySelector("button.q-history-toggle")) {
        problems.push("history row still rendered a disclosure arrow button");
      }
      if (title.getAttribute("role") !== "button" ||
          title.getAttribute("tabindex") !== "0") {
        problems.push("title is not a keyboard-accessible disclosure control: " +
                      JSON.stringify([title.getAttribute("role"),
                                      title.getAttribute("tabindex")]));
      }
      if (title.getAttribute("aria-expanded") !== "false") {
        problems.push("row started expanded: " +
                      JSON.stringify(title.getAttribute("aria-expanded")));
      }
      if (!String(title.getAttribute("aria-controls") || "")
        .startsWith("history-details-")) {
        problems.push("title did not point at the details block: " +
                      JSON.stringify(title.getAttribute("aria-controls")));
      }
      if (String(title.getAttribute("aria-label") || "").indexOf("alpha one") === -1) {
        problems.push("title accessible label missing subject: " +
                      JSON.stringify(title.getAttribute("aria-label")));
      }
      if (!details.hidden) problems.push("details started visible");
      const collapsed = visibleText(li);
      if (!collapsed.includes("alpha one")) {
        problems.push("collapsed row missing subject: " + collapsed);
      }
      if (collapsed.includes("done") || head.querySelector(".badge.done")) {
        problems.push("collapsed done row rendered a done badge: " + collapsed);
      }
      const clock = head.querySelector(".q-history-clock");
      if (!clock) {
        problems.push("collapsed row missing its finish clock");
      } else {
        const expected = hhmm(DONE[0].completed_at);
        if (!/^\d{2}:\d{2}$/.test(String(clock.textContent || "")) ||
            clock.textContent !== expected) {
          problems.push("finish clock wrong: " +
                        JSON.stringify([clock.textContent, expected]));
        }
      }
      const follow = head.querySelector("button.q-history-follow");
      if (!follow || follow.type !== "button") {
        problems.push("history row missing its follow icon button");
      } else {
        if (String(follow.title || "").indexOf("Follow task") === -1) {
          problems.push("follow button missing its title: " +
                        JSON.stringify(follow.title));
        }
        const followLabel = String(follow.getAttribute("aria-label") || "");
        if (followLabel.indexOf("Follow task") === -1 ||
            followLabel.indexOf("alpha one") === -1) {
          problems.push("follow button missing its accessible label: " +
                        JSON.stringify(followLabel));
        }
        const icon = follow.querySelector("svg");
        if (!icon || icon.tagName !== "SVG" || !icon.querySelector("path")) {
          problems.push("follow button missing its icon");
        }
        if (follow.disabled) {
          problems.push("row with a run id disabled its follow button");
        }
      }
      if (collapsed.includes("→") || collapsed.includes("agents") ||
          collapsed.includes("ago")) {
        problems.push("collapsed row leaked details: " + collapsed);
      }
      if (collapsed.includes("turn") || collapsed.includes("token")) {
        problems.push("collapsed row showed turns or tokens: " + collapsed);
      }
      const readsBeforeExpand =
        calls.filter((u) => u === "/api/messages/msg_a1").length;
      const openedBefore = opened.length;
      let stopped = false;
      title.onclick({ stopPropagation() { stopped = true; } });
      if (!stopped) problems.push("title click did not stop propagation");
      if (opened.length !== openedBefore) {
        problems.push("title click opened message detail: " +
                      JSON.stringify(opened));
      }
      if (title.getAttribute("aria-expanded") !== "true" || details.hidden) {
        problems.push("title click did not expand the row");
      }
      await until(() => Boolean(details.querySelector(".q-duration")) &&
                       Boolean(details.querySelector(".q-turns")) &&
                       Boolean(details.querySelector(".q-tokens")));
      const durationText = (details.querySelector(".q-duration") || {}).textContent || "";
      const turnsText = (details.querySelector(".q-turns") || {}).textContent || "";
      const tokensText = (details.querySelector(".q-tokens") || {}).textContent || "";
      if (durationText !== "3m 0s") {
        problems.push("details duration wrong: " + JSON.stringify(durationText));
      }
      if (turnsText !== "7 turns") {
        problems.push("details turns wrong: " + JSON.stringify(turnsText));
      }
      if (tokensText !== "4.3k tokens") {
        problems.push("details tokens wrong: " + JSON.stringify(tokensText));
      }
      const expanded = visibleText(li);
      for (const wanted of ["alpha one", "→ ops", "agents", "ago",
                            "3m 0s", "7 turns", "4.3k tokens"]) {
        if (!expanded.includes(wanted)) {
          problems.push("expanded row missing " + JSON.stringify(wanted) + ": " +
                        expanded);
        }
      }
      if (expanded.includes("done")) {
        problems.push("expanded done row rendered a done badge: " + expanded);
      }
      if (!details.querySelector("button.q-id.q-ref")) {
        problems.push("expanded details missing the attach-ref button");
      }
      title.onclick({ stopPropagation() {} });
      if (title.getAttribute("aria-expanded") !== "false" || !details.hidden) {
        problems.push("title click did not collapse the row");
      }
      let keyStopped = false;
      let keyPrevented = false;
      title.onkeydown({ key: "Enter",
        preventDefault() { keyPrevented = true; },
        stopPropagation() { keyStopped = true; } });
      if (!keyStopped || !keyPrevented) {
        problems.push("title keyboard toggle did not consume the key");
      }
      if (title.getAttribute("aria-expanded") !== "true" || details.hidden) {
        problems.push("title keyboard toggle did not reopen the row");
      }
      const followBtn = head.querySelector("button.q-history-follow");
      if (followBtn && typeof followBtn.onclick === "function") {
        const openedBeforeFollow = opened.length;
        let followStopped = false;
        followBtn.onclick({ stopPropagation() { followStopped = true; } });
        if (!followStopped) problems.push("follow click did not stop propagation");
        if (opened.length !== openedBeforeFollow + 1 ||
            opened[openedBeforeFollow][0] !== "run" ||
            opened[openedBeforeFollow][1] !== "run_a1") {
          problems.push("follow click did not open its run: " +
                        JSON.stringify(opened.slice(openedBeforeFollow)));
        }
        if (!followedPanels.includes("follow")) {
          problems.push("follow click did not reveal the Following panel: " +
                        JSON.stringify(followedPanels));
        }
        if (title.getAttribute("aria-expanded") !== "true" || details.hidden) {
          problems.push("follow click toggled the details block");
        }
      }
      if (calls.filter((u) => u === "/api/messages/msg_a1").length !==
          readsBeforeExpand) {
        problems.push("expanding refetched the cached message read");
      }
    }
    await sleep(50);
    const emptyRow = rowById("msg_c1");
    if (!emptyRow) {
      problems.push("untagged row without run telemetry did not render");
    } else {
      const emptyHead = emptyRow.querySelector(".q-history-head");
      const emptyTitle = emptyHead && emptyHead.querySelector(".t");
      if (!emptyTitle) {
        problems.push("row without run telemetry missing its title control");
      } else {
        emptyTitle.onclick({ stopPropagation() {} });
      }
      const emptyDetails = emptyRow.querySelector(".q-details");
      if (!emptyDetails || emptyDetails.hidden) {
        problems.push("row without run telemetry did not expand");
      } else if (emptyDetails.querySelector(".q-turns") ||
                 emptyDetails.querySelector(".q-tokens") ||
                 emptyDetails.querySelector(".q-duration")) {
        problems.push("row without run telemetry painted missing stats");
      }
      const emptyFollow = emptyHead && emptyHead.querySelector("button.q-history-follow");
      if (!emptyFollow || !emptyFollow.disabled) {
        problems.push("row without a run did not disable its follow button");
      } else if (String(emptyFollow.title || "").indexOf("No run to follow") === -1) {
        problems.push("disabled follow button missing its tooltip: " +
                      JSON.stringify(emptyFollow.title));
      }
      if (emptyTitle) emptyTitle.onclick({ stopPropagation() {} });
    }
  }

  // 1e. A non-done state still earns its badge; the done rows above have none.
  {
    const failedReport = vm.runInContext(`(() => {
      const li = historyRow({ id: "msg_f1", state: "failed", subject: "failed row",
        recipient: "ops", run_id: "run_f1",
        completed_at: "2027-01-01T12:00:00Z" });
      const head = li.querySelector(".q-history-head");
      const badge = head.querySelector(".badge");
      return { text: badge ? badge.textContent : null,
               cls: badge ? badge.className : "",
               doneBadge: Boolean(head.querySelector(".badge.done")) };
    })()`, ctx);
    if (failedReport.text !== "failed" ||
        !String(failedReport.cls || "").includes("failed") ||
        failedReport.doneBadge) {
      problems.push("non-done state badge wrong: " + JSON.stringify(failedReport));
    }
  }

  // 2. Releasing the queue must not repaint anything into History: no review
  // block, no user_review rows, and the done rows stay untouched.
  if (!releaseQueue) problems.push("no /api/queue read was attempted");
  else releaseQueue();
  await sleep(100);
  if (reviewBlock() || historyReviewRows().length ||
      rows().some((text) => text.includes("review me"))) {
    problems.push("queue payload painted review rows into History: " +
                  JSON.stringify(rows()));
  }
  if (!doneRows().length) {
    problems.push("queue payload dropped the done rows: " +
                  JSON.stringify(doneRows()));
  }

  // 2b. The project dropdown is fed by the server project facet, so it lists
  // a project with no rows on the current page. Choosing one refetches with
  // project= and paints only that project with the exact filtered total.
  const projectSelect = pick("history-project");
  await until(() => (projectSelect.options || []).some((o) => o.value === "frontend"));
  const offered = (projectSelect.options || []).map((o) => o.value);
  if (offered.join(",") !== ",agents,frontend") {
    problems.push("project facet did not feed the dropdown: " +
                  JSON.stringify(offered));
  }
  const beforeProject = calls.length;
  projectSelect.value = "frontend";
  projectSelect.dispatch("change");
  await until(() => calls.slice(beforeProject)
    .some((u) => u.includes("project=frontend")));
  await until(() => doneRows().length === 1 &&
                   (doneRows()[0] || "").includes("alpha two"));
  const byProject = doneRows();
  if (byProject.length !== 1 || !byProject[0].includes("alpha two")) {
    problems.push("project change did not paint only its rows: " +
                  JSON.stringify(byProject));
  }
  if (!calls.slice(beforeProject).some((u) => u.includes("project=frontend") &&
                                           u.includes("facets=1") &&
                                           u.includes("by=project"))) {
    problems.push("project change did not request the server filter and facet");
  }
  const statusAfterProject = pick("history-status").textContent;
  if (statusAfterProject !== "showing 1 of 1") {
    problems.push("project total was not exact: " + JSON.stringify(statusAfterProject));
  }
  const stillOffered = (projectSelect.options || []).map((o) => o.value);
  if (stillOffered.join(",") !== ",agents,frontend") {
    problems.push("project facet was narrowed by its own filter: " +
                  JSON.stringify(stillOffered));
  }
  const beforeAll = calls.length;
  projectSelect.value = "";
  projectSelect.dispatch("change");
  await until(() => calls.slice(beforeAll).some((u) => {
    const m = /[?&]project=/.exec(u);
    return u.includes("/api/messages") && !m;
  }));
  await until(() => doneRows().length === 4);
  if (doneRows().length !== 4) {
    problems.push("clearing the project did not restore all rows: " +
                  JSON.stringify(doneRows()));
  }
  // Expansion is remembered per message id, so the filter repaint that hid and
  // restored msg_a1 keeps it expanded and its cached details intact.
  {
    const restored = rowById("msg_a1");
    const restoredHead = restored && restored.querySelector(".q-history-head");
    const restoredTitle = restoredHead && restoredHead.querySelector(".t");
    const restoredDetails = restored && restored.querySelector(".q-details");
    if (!restored || !restoredTitle || !restoredDetails ||
        restoredTitle.getAttribute("aria-expanded") !== "true" ||
        restoredDetails.hidden ||
        !restoredDetails.querySelector(".q-turns") ||
        !restoredDetails.querySelector(".q-tokens")) {
      problems.push("expanded state did not survive the filter repaint");
    }
  }
  const allRunBadges = pick("history-rows").querySelectorAll("button.q-run");
  if (allRunBadges.length !== 0) {
    problems.push("history rows rendered run badges: " + allRunBadges.length);
  }

  // 3. A control change refetches the done rows in place; nothing here
  // reloads the page and no review block appears in History.
  const before = calls.length;
  pick("history-range").value = "24h";
  pick("history-range").dispatch("change");
  await until(() => calls.slice(before).some((u) => u.includes("from=")));
  await until(() => doneRows().length === 1);
  const afterRange = doneRows();
  if (afterRange.length !== 1) {
    problems.push("range change did not repaint the done rows: " +
                  JSON.stringify(afterRange));
  }
  if (reviewBlock() || historyReviewRows().length) {
    problems.push("range change painted review rows into History");
  }

  // 4. A query change refetches too, and the note counts the new rows.
  pick("history-q").value = "alpha one";
  pick("history-q").dispatch("input");
  await until(() => calls.some((u) => u.includes("q=alpha%20one")));
  await until(() => doneRows().length === 1 &&
                   (doneRows()[0] || "").includes("alpha one"));
  const searched = doneRows();
  if (searched.length !== 1 || !searched[0].includes("alpha one")) {
    problems.push("query change did not repaint the matching rows: " +
                  JSON.stringify(searched));
  }
  if (reviewBlock() || historyReviewRows().length) {
    problems.push("query change painted review rows into History");
  }

  // 5. Send work posts refs.referenced_messages with the current chips and
  // clears them at the form reset only after a successful POST; a failed send
  // keeps the chips so the user can retry.
  {
    const refsBox = pick("send-refs");
    const submit = (pick("send").listeners.submit || [])[0];
    if (!submit) {
      problems.push("send submit handler was never wired");
    } else {
      const beforeState = refsOf();
      const resetsBefore = resetCount;
      const postedBefore = posted.length;
      postFails = false;
      await submit({ preventDefault() {}, target: pick("send") });
      const sent = posted[postedBefore];
      if (!sent || sent.url !== "/api/messages") {
        problems.push("send did not POST /api/messages: " + JSON.stringify(sent));
      } else {
        const ids = (sent.body.refs || {}).referenced_messages || [];
        if (ids.join(",") !== beforeState.join(",")) {
          problems.push("POST refs.referenced_messages mismatch: " +
                        JSON.stringify(ids) + " vs " + JSON.stringify(beforeState));
        }
        if (sent.body.subject !== "s" || sent.body.body !== "b") {
          problems.push("send body changed: " + JSON.stringify(sent.body));
        }
      }
      if (resetCount !== resetsBefore + 1) {
        problems.push("successful send did not reset the form exactly once");
      }
      if (refsOf().length !== 0 || !refsBox.hidden ||
          refsBox.querySelectorAll(".send-ref").length !== 0) {
        problems.push("successful send did not clear the referenced list");
      }

      // Failed send: chips stay, form is not reset.
      const currentBtn = pick("history-rows").querySelector("button.q-id.q-ref");
      if (!currentBtn) {
        problems.push("no history msg id button to re-add for the failure check");
      } else {
        currentBtn.onclick({ stopPropagation() {} });
        const retryIds = refsOf();
        const resetsBeforeFail = resetCount;
        const postedBeforeFail = posted.length;
        postFails = true;
        await submit({ preventDefault() {}, target: pick("send") });
        const failedPost = posted[postedBeforeFail];
        if (!failedPost ||
            ((failedPost.body.refs || {}).referenced_messages || []).join(",") !==
              retryIds.join(",")) {
          problems.push("retry POST did not carry the references: " +
                        JSON.stringify(failedPost && failedPost.body));
        }
        if (resetCount !== resetsBeforeFail) {
          problems.push("failed send reset the form");
        }
        if (refsOf().length !== retryIds.length || refsBox.hidden ||
            refsBox.querySelectorAll(".send-ref").length !== retryIds.length) {
          problems.push("failed send dropped the referenced list: " +
                        JSON.stringify(refsOf()));
        }
        if (!alerts.length) problems.push("failed send did not surface the error");
        postFails = false;
        vm.runInContext("clearSendRefs()", ctx);
      }
    }
  }

  if (problems.length) {
    console.error("FAIL: history controls\n- " + problems.join("\n- "));
    process.exit(1);
  }
  console.log("HISTORY OK: done rows only (no review block), controls " +
              "refetched in place, msg ids attach to Send work");
  process.exit(0);
})();
