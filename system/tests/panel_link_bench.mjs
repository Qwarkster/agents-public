// Deterministic benchmark for the Following panel file-linkifier path.
//
// Usage: node system/tests/panel_link_bench.mjs [path-to-panel-links.js] [runs]
//
// There is no headless browser on the host (shared fact
// ui.host-no-headless-browser), so this harness drives the real linkifier
// against a minimal fake DOM with browser-like mutation delivery and
// requestAnimationFrame batching. It measures the three reported hot spots:
// initial transcript load, streaming characterData churn (thinking/preview/
// status updates), and a link-base change over an already rendered transcript.
// Counts (regex scans, events/requests) are deterministic; times are the
// median of several runs.
import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";
import { performance } from "node:perf_hooks";
import { fileURLToPath } from "node:url";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const DEFAULT_LINKS = path.resolve(HERE, "..", "agentsctl", "static", "panel", "panel-links.js");
const linksPath = path.resolve(process.argv[2] || DEFAULT_LINKS);
const runs = Math.max(1, Number(process.argv[3]) || 3);

let pendingRecords = [];
const observers = [];
let rafQueue = [];
let mutationHook = null;

function record(rec) {
  if (mutationHook) mutationHook(rec);
  pendingRecords.push(rec);
}

class MiniNode {
  constructor(type, tag) {
    this.nodeType = type;
    this.tagName = tag ? String(tag).toUpperCase() : "";
    this.childNodes = [];
    this.parentNode = null;
    this._text = "";
    this.className = "";
    this.dataset = {};
    this.attrs = {};
    this.title = "";
    this.type = "";
    this.hidden = false;
    this._innerHTML = "";
    this.classList = {
      add: (c) => { if (this.className.split(/\s+/).indexOf(c) === -1) this.className = (this.className + " " + c).trim(); },
      remove: (c) => { this.className = this.className.split(/\s+/).filter((x) => x !== c).join(" "); },
      contains: (c) => this.className.split(/\s+/).indexOf(c) !== -1,
      toggle: () => {},
    };
  }
  get children() { return this.childNodes; }
  get isConnected() {
    let cur = this;
    while (cur) {
      if (cur === globalThis.__benchBody) return true;
      cur = cur.parentNode;
    }
    return false;
  }
  get nodeValue() { return this._text; }
  set nodeValue(v) {
    this._text = String(v);
    if (this.nodeType === 3 && this.parentNode && this.parentNode.isConnected) {
      record({ type: "characterData", target: this, addedNodes: [], removedNodes: [] });
    }
  }
  get textContent() { return this.nodeType === 3 ? this._text : this.childNodes.map((c) => c.textContent).join(""); }
  set textContent(v) {
    if (this.nodeType === 3) { this._text = String(v); return; }
    const removed = this.childNodes.slice();
    removed.forEach((c) => { c.parentNode = null; });
    this.childNodes = [];
    const added = [];
    if (v != null && String(v) !== "") {
      const t = new MiniNode(3);
      t._text = String(v);
      t.parentNode = this;
      this.childNodes.push(t);
      added.push(t);
    }
    if (this.isConnected && (added.length || removed.length)) {
      record({ type: "childList", target: this, addedNodes: added, removedNodes: removed });
    }
  }
  get innerHTML() { return this._innerHTML; }
  set innerHTML(v) { this._innerHTML = String(v); this.childNodes = []; }
  get firstChild() { return this.childNodes[0] || null; }
  get nextSibling() {
    if (!this.parentNode) return null;
    const i = this.parentNode.childNodes.indexOf(this);
    return i >= 0 ? (this.parentNode.childNodes[i + 1] || null) : null;
  }
  appendChild(n) {
    if (n.nodeType === 11) {
      const kids = n.childNodes.slice();
      kids.forEach((c) => this.appendChild(c));
      n.childNodes = [];
      return n;
    }
    if (n.parentNode) n.parentNode.removeChild(n);
    n.parentNode = this;
    this.childNodes.push(n);
    if (this.isConnected) {
      record({ type: "childList", target: this, addedNodes: [n], removedNodes: [] });
    }
    return n;
  }
  append(...ns) { ns.forEach((n) => this.appendChild(n)); }
  replaceChildren(...ns) {
    const removed = this.childNodes.slice();
    removed.forEach((c) => { c.parentNode = null; });
    this.childNodes = [];
    ns.forEach((n) => this.appendChild(n));
    if (this.isConnected && removed.length) {
      record({ type: "childList", target: this, addedNodes: [], removedNodes: removed });
    }
  }
  removeChild(n) {
    this.childNodes = this.childNodes.filter((c) => c !== n);
    n.parentNode = null;
    return n;
  }
  replaceChild(frag, old) {
    const i = this.childNodes.indexOf(old);
    if (i < 0) return old;
    const kids = frag.nodeType === 11 ? frag.childNodes.slice() : [frag];
    if (frag.nodeType === 11) frag.childNodes = [];
    old.parentNode = null;
    kids.forEach((k) => { k.parentNode = this; });
    this.childNodes.splice(i, 1, ...kids);
    if (this.isConnected) {
      record({ type: "childList", target: this, addedNodes: kids, removedNodes: [old] });
    }
    return old;
  }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; }
  removeAttribute(k) { delete this.attrs[k]; }
  addEventListener() {}
  querySelectorAll() { return []; }
  querySelector() { return null; }
  matchesSel(part) {
    const p = part.trim();
    if (!p || p === "*") return true;
    const m = /^([a-zA-Z][\w-]*)?((?:\.[\w-]+)*)$/.exec(p);
    if (!m) return false;
    if (m[1] && this.tagName !== m[1].toUpperCase()) return false;
    const classes = m[2] ? m[2].split(".").filter(Boolean) : [];
    const own = String(this.className || "").split(/\s+/);
    return classes.every((cls) => own.indexOf(cls) !== -1);
  }
  matches(sel) { return String(sel).split(",").some((part) => this.matchesSel(part)); }
  closest(sel) {
    let cur = this;
    while (cur && cur.nodeType === 1) {
      if (cur.matches(sel)) return cur;
      cur = cur.parentNode;
    }
    return null;
  }
  scrollIntoView() {}
}

function textNode(t) {
  const n = new MiniNode(3);
  n._text = String(t);
  return n;
}
function el(tag, cls, text) {
  const n = new MiniNode(1, tag);
  if (cls) n.className = cls;
  if (text !== undefined && text !== null) n.textContent = String(text);
  return n;
}

class FakeMutationObserver {
  constructor(cb) { this.cb = cb; observers.push(this); }
  observe(target, opts) { this.target = target; this.opts = opts; }
  disconnect() {}
}

function flushMutations() {
  const batch = pendingRecords.splice(0);
  if (!batch.length) return;
  observers.forEach((observer) => observer.cb(batch));
}
function flushFrames() {
  let guard = 0;
  while (rafQueue.length && guard < 100) {
    const callbacks = rafQueue;
    rafQueue = [];
    callbacks.forEach((cb) => cb());
    guard += 1;
  }
}

async function settle(extraTicks) {
  const rounds = extraTicks || 12;
  for (let i = 0; i < rounds; i += 1) {
    let active = false;
    if (pendingRecords.length) { flushMutations(); active = true; }
    if (rafQueue.length) { flushFrames(); active = true; }
    await new Promise((resolve) => setTimeout(resolve, 0));
    if (pendingRecords.length) { flushMutations(); active = true; }
    if (rafQueue.length) { flushFrames(); active = true; }
    if (!active && !pendingRecords.length && !rafQueue.length && i >= 2) break;
  }
}

function makeEnv(source) {
  pendingRecords = [];
  observers.length = 0;
  rafQueue = [];
  const fetchCalls = [];
  const document = {
    createElement: (tag) => new MiniNode(1, tag),
    createTextNode: (t) => textNode(t),
    createDocumentFragment: () => new MiniNode(11, ""),
    addEventListener: () => {},
    querySelectorAll: () => [],
    body: new MiniNode(1, "body"),
  };
  globalThis.__benchBody = document.body;
  const sandbox = {
    console,
    setTimeout,
    clearTimeout,
    Promise,
    Map,
    Set,
    WeakMap,
    Date,
    Math,
    Number,
    String,
    Array,
    Object,
    RegExp,
    JSON,
    encodeURIComponent,
    document,
    MutationObserver: FakeMutationObserver,
    requestAnimationFrame: (cb) => { rafQueue.push(cb); return rafQueue.length; },
    window: null,
    fetch: (url, opts) => {
      fetchCalls.push(String(url));
      const q = String(url).split("?")[1] || "";
      const params = new URLSearchParams(q);
      const base = params.get("base") || "";
      const paths = params.getAll("path");
      return Promise.resolve({
        ok: true,
        status: 200,
        json: () => Promise.resolve({
          base,
          results: paths.map((p) => ({
            status: "resolved",
            path: base ? base + "/" + p : "/" + p,
            kind: p.endsWith(".md") ? "markdown" : "text",
          })),
        }),
      });
    },
  };
  const ctx = vm.createContext(sandbox);
  vm.runInContext(source, ctx, { filename: linksPath });
  vm.runInContext(`globalThis.__benchStats = { findCalls: 0, findChars: 0, textCalls: 0, treeCalls: 0 };
const __origFind = findFileRefs;
findFileRefs = function (t) {
  globalThis.__benchStats.findCalls += 1;
  globalThis.__benchStats.findChars += String(t == null ? "" : t).length;
  return __origFind(t);
};
const __origText = linkifyTextNode;
linkifyTextNode = function (n, b, c) {
  globalThis.__benchStats.textCalls += 1;
  return __origText(n, b, c);
};
const __origTree = linkifyTree;
linkifyTree = function (root, b) {
  globalThis.__benchStats.treeCalls += 1;
  return __origTree(root, b);
};`, ctx);
  return {
    ctx,
    document,
    transcript: el("div", "transcript"),
    stats: () => Object.assign({}, ctx.__benchStats, { fetchCalls: fetchCalls.length }),
    resetStats: () => {
      ctx.__benchStats.findCalls = 0;
      ctx.__benchStats.findChars = 0;
      ctx.__benchStats.textCalls = 0;
      ctx.__benchStats.treeCalls = 0;
      fetchCalls.length = 0;
    },
  };
}

const REF_A = "system/agentsctl/static/panel/panel-views.js:128";
const REF_B = "/home/user/projects/agents/docs/report.md";
const PROSE = (
  "The supervisor appended the event batch synchronously and the renderer "
  + "recalculated the layout counters for turn budgets, timers and status rows. "
);
function proseText(seed, chars) {
  let out = "";
  let i = seed;
  while (out.length < chars) {
    out += PROSE + "step " + i + " ";
    i += 1;
  }
  return out.slice(0, chars);
}

function buildDiff(lines, seed) {
  const wrap = el("div", "ev-diff");
  const cols = el("div", "ev-diff-cols");
  ["old", "new"].forEach((kind) => {
    const col = el("div", "ev-diff-col ev-diff-col-" + kind);
    col.appendChild(el("div", "ev-diff-col-head", kind === "old" ? "Original" : "New"));
    const body = el("div", "ev-diff-lines");
    for (let i = 0; i < lines; i += 1) {
      const row = el("div", "ev-diff-line context");
      row.appendChild(el("span", "ev-diff-gutter", String(i + 1)));
      const text = i % 11 === 0
        ? "changed " + REF_A + " for line " + i + " " + proseText(seed + i, 70)
        : proseText(seed + i, 90);
      row.appendChild(el("span", "ev-diff-text", text));
      body.appendChild(row);
    }
    col.appendChild(body);
    cols.appendChild(col);
  });
  wrap.appendChild(cols);
  return wrap;
}

function toolRow(seed) {
  const row = el("div", "ev tool ok");
  const head = el("button", "ev-tool-head");
  head.appendChild(el("span", "ev-status ok", "✓"));
  head.appendChild(el("span", "ev-action", "Read and ran tool step " + seed));
  head.appendChild(el("span", "ev-toggle-label", "details"));
  const preview = el("div", "ev-preview");
  preview.hidden = false;
  preview.appendChild(el("span", "ev-preview-line",
    "output starts with " + proseText(seed, 90) + " see " + REF_B));
  const details = el("div", "ev-details");
  details.hidden = true;
  details.appendChild(el("div", "ev-detail-label", "Changes"));
  details.appendChild(buildDiff(60, seed));
  details.appendChild(el("div", "ev-detail-label", "Arguments"));
  details.appendChild(el("pre", "ev-detail-pre",
    "arguments " + proseText(seed, 1200) + " edited " + REF_A + " and " + REF_B));
  details.appendChild(el("div", "ev-detail-label", "Result"));
  details.appendChild(el("pre", "ev-detail-pre",
    "result " + proseText(seed, 6000) + " " + REF_A + " " + REF_B + " runtime/tmp/out.log"));
  row.append(head, preview, details);
  return row;
}

function thinkingRow(seed) {
  const row = el("div", "ev thinking");
  const head = el("button", "ev-thinking-head");
  head.appendChild(el("span", "k", "thinking"));
  head.appendChild(el("span", "ev-thinking-preview", "Considering step " + seed + " …"));
  const body = el("div", "ev-thinking-text",
    "thinking body " + proseText(seed, 3000) + " " + REF_A);
  body.hidden = true;
  row.append(head, body);
  return row;
}

function assistantRow(seed) {
  const row = el("div", "ev agent");
  row.appendChild(el("span", "k", "agent"));
  row.appendChild(el("span", "txt",
    "Summary " + proseText(seed, 900) + " updated " + REF_A + " and " + REF_B + " and art-20261229-abcdef."));
  return row;
}

function buildTranscript(env, counts) {
  const built = [];
  const { transcript } = env;
  for (let i = 0; i < counts.assistant; i += 1) built.push(assistantRow(i));
  for (let i = 0; i < counts.tools; i += 1) built.push(toolRow(1000 + i));
  for (let i = 0; i < counts.thinking; i += 1) built.push(thinkingRow(2000 + i));
  for (let i = 0; i < counts.plain; i += 1) {
    const row = el("div", "ev timing");
    row.appendChild(el("span", "k", "api wait"));
    row.appendChild(el("span", "ev-text", (i + 1) + "ms · " + proseText(i, 40)));
    built.push(row);
  }
  built.forEach((row) => transcript.appendChild(row));
  return { built, transcript };
}

async function scenarioInitialLoad(source) {
  const env = makeEnv(source);
  env.document.body.appendChild(env.transcript);
  flushMutations();
  env.transcript.setAttribute("id", "transcript");
  env.transcript.setAttribute("data-link-base", "/repo/worktree");
  flushMutations();
  flushFrames();
  await settle(2);
  env.resetStats();
  const started = performance.now();
  buildTranscript(env, { assistant: 150, tools: 120, thinking: 80, plain: 50 });
  await settle(8);
  const ms = performance.now() - started;
  return { ms, stats: env.stats() };
}

async function scenarioStreamingChurn(source) {
  const env = makeEnv(source);
  env.transcript.setAttribute("id", "transcript");
  env.document.body.appendChild(env.transcript);
  flushMutations();
  env.transcript.setAttribute("data-link-base", "/repo/worktree");
  flushMutations();
  flushFrames();
  const thinking = thinkingRow(77);
  const tool = toolRow(88);
  env.transcript.append(thinking, tool);
  await settle(6);
  const body = thinking.childNodes[1];
  const preview = thinking.childNodes[0].childNodes[1];
  const status = el("span", "ev-status", "running");
  env.transcript.appendChild(status);
  await settle(4);
  env.resetStats();
  let raw = "thinking body " + proseText(0, 500);
  const started = performance.now();
  for (let i = 0; i < 200; i += 1) {
    raw += " delta " + i + " " + (i % 25 === 0 ? REF_A : "prose text");
    body.textContent = raw;
    preview.textContent = "Considering step " + i + " …";
    status.textContent = "turn " + i + " · elapsed " + i + "s";
    flushMutations();
    flushFrames();
  }
  await settle(4);
  const ms = performance.now() - started;
  return { ms, stats: env.stats() };
}

async function scenarioBaseChange(source) {
  const env = makeEnv(source);
  env.transcript.setAttribute("id", "transcript");
  env.document.body.appendChild(env.transcript);
  flushMutations();
  env.transcript.setAttribute("data-link-base", "/repo/worktree");
  flushMutations();
  flushFrames();
  buildTranscript(env, { assistant: 150, tools: 120, thinking: 80, plain: 50 });
  await settle(8);
  env.resetStats();
  const started = performance.now();
  env.ctx.setFileLinkBase(env.transcript, "/repo/other-worktree");
  await settle(8);
  const ms = performance.now() - started;
  return { ms, stats: env.stats() };
}

const scenarios = {
  "initial-load": scenarioInitialLoad,
  "streaming-churn": scenarioStreamingChurn,
  "base-change": scenarioBaseChange,
};

function median(values) {
  const sorted = values.slice().sort((a, b) => a - b);
  return sorted[Math.floor(sorted.length / 2)];
}

const source = fs.readFileSync(linksPath, "utf8");
const report = { file: linksPath, runs, scenarios: {} };
for (const [name, fn] of Object.entries(scenarios)) {
  const times = [];
  let last = null;
  for (let i = 0; i < runs; i += 1) {
    const out = await fn(source);
    times.push(out.ms);
    last = out;
  }
  report.scenarios[name] = {
    medianMs: Number(median(times).toFixed(2)),
    runsMs: times.map((t) => Number(t.toFixed(2))),
    findCalls: last.stats.findCalls,
    findChars: last.stats.findChars,
    textCalls: last.stats.textCalls,
    treeCalls: last.stats.treeCalls,
    resolveRequests: last.stats.fetchCalls,
  };
}
console.log(JSON.stringify(report, null, 2));
