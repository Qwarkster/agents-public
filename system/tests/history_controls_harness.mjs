// Boot the real panel script in a small DOM and drive the History controls.
//
// The regression this covers: the History panel paints review (user_review)
// rows from the /api/queue payload but its done rows from /api/messages. The
// panel starts both reads at boot, and a queue read that landed after the
// history read used to leave the review rows unpainted: the silent poll skips
// a page whose ids did not change, so nothing repainted them until a reload.
// The control handlers then repainted from whatever the queue payload held.
//
// The harness holds the queue answer, lets the history answer paint, then
// releases the queue and requires the review rows to appear with no reload
// and no control change. It then changes the range control and requires the
// done rows to be refetched in place with the review rows still on screen.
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
// The controls the script reads, plus the two containers it paints.
["history", "history-rows", "history-q", "history-range", "history-agent",
 "history-project", "history-dates", "history-from", "history-to",
 "history-reset", "history-status"].forEach(pick);
pick("history-q").value = "";
pick("history-range").value = "all";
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
  createTextNode: (text) => ({ nodeValue: String(text), textContent: String(text) }),
  addEventListener: () => {},
  body,
  documentElement: pick("html"),
  activeElement: null,
  hidden: false,
};

const store = new Map();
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
const ctxFetch = (url) => {
  const u = String(url);
  calls.push(u);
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
  Set, Map, Error, FormData, Promise, RegExp, isNaN, parseInt, parseFloat,
  encodeURIComponent, decodeURIComponent, setTimeout, clearTimeout,
  setInterval, clearInterval,
  EventSource: function () { this.close = () => {}; this.addEventListener = () => {}; },
  alert: () => {},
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

const sleep = (ms) => new Promise((done) => setTimeout(done, ms));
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
function reviewRows() {
  const block = pick("history-rows").querySelector("#history-review");
  return block ? block.querySelectorAll("li.q-item")
    .map((li) => li.textContent.replace(/\s+/g, " ").trim()) : [];
}
function doneRows() {
  const list = pick("history-rows").querySelector("#history-list");
  return list ? list.querySelectorAll("li.q-item")
    .map((li) => li.textContent.replace(/\s+/g, " ").trim()) : [];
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
  if (reviewRows().length) {
    problems.push("queue answer was not held: review rows painted too early");
  }

  // 1b. A message row with a resolved run offers a run button that opens its
  // timeline without also opening the message row.
  const firstList = pick("history-rows").querySelector("#history-list");
  const runBtn = firstList && firstList.querySelector("button.q-run");
  if (!runBtn) {
    problems.push("history row did not render a run link");
  } else {
    let stopped = false;
    runBtn.onclick({ stopPropagation() { stopped = true; } });
    if (!stopped) problems.push("run link did not stop the row click");
    if (opened.length !== 1 || opened[0][0] !== "run" ||
        opened[0][1] !== "run_a1" || !opened[0][2]) {
      problems.push("run link did not open its run: " + JSON.stringify(opened));
    }
  }

  // 2. Releasing the queue must populate the review rows in place. This is
  // the reported regression: no reload and no control change happens here.
  if (!releaseQueue) problems.push("no /api/queue read was attempted");
  else releaseQueue();
  await until(() => reviewRows().length > 0);
  if (!reviewRows().length) {
    problems.push("review rows did not populate when /api/queue landed late");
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
  const runLinks = pick("history-rows").querySelectorAll("button.q-run");
  if (runLinks.length !== 3) {
    problems.push("run links did not skip the row without run_id: " +
                  runLinks.length);
  }

  // 3. A control change refetches the done rows in place and keeps the
  // review rows on screen; nothing here reloads the page.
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
  if (!reviewRows().length) {
    problems.push("range change dropped the review rows");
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
  if (!reviewRows().length) {
    problems.push("query change dropped the review rows");
  }

  if (problems.length) {
    console.error("FAIL: history controls\n- " + problems.join("\n- "));
    process.exit(1);
  }
  console.log("HISTORY OK: review rows painted from a late queue read, " +
              "controls refetched in place");
  process.exit(0);
})();
