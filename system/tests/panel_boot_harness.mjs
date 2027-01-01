// Boot the real panel script from system/agentsctl/static/index.html outside a
// browser and fail loudly if it throws or never reaches the first fetch.
//
// This exists because unit tests that only assert on extracted "pure" blocks
// cannot see a top-level TDZ error: initDock() used to run before
// `let panelPollKey`, so the whole script aborted after paint and every panel
// stayed on its static "loading…" placeholder. A boot test is the cheapest
// way to catch that class of regression: it needs no browser, so it also runs
// where headless Chrome cannot start in its default multi-process mode.
// (On office-host the panel checks need `--single-process`; see
// system/tests/panel_chrome.py for the working invocation.)
//
// Usage: node system/tests/panel_boot_harness.mjs [path/to/index.html]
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
    set(t, p, v) { t[p] = v; return true; },
    has() { return true; },
  });
}

const els = new Map();
function el(sel) {
  if (!els.has(sel)) {
    const e = stub();
    e.dataset = {};
    e.classList = stub();
    e.style = stub();
    e.querySelectorAll = () => [];
    e.querySelector = () => stub();
    e.appendChild = () => {};
    e.contains = () => false;
    e.textContent = "";
    e.innerHTML = "";
    e.hidden = true;
    e.value = "";
    els.set(sel, e);
  }
  return els.get(sel);
}

const store = new Map();
const bootSeed = process.argv[3] || "";
if (bootSeed) store.set("agents.dock.v1", bootSeed);
const calls = [];
const document = {
  querySelector: el,
  querySelectorAll: () => [],
  getElementById: el,
  createTextNode: (text) => ({ nodeValue: String(text) }),
  createElement: () => {
    const e = stub();
    e.dataset = {};
    e.classList = stub();
    e.style = stub();
    e.appendChild = () => {};
    e.querySelectorAll = () => [];
    e.querySelector = () => null;
    return e;
  },
  addEventListener: () => {},
  body: el("body"),
  documentElement: el("html"),
  activeElement: null,
  hidden: false,
};

// The mobile shell queries a media list at boot; a shim that omits
// matchMedia throws before the first panel fetch.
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
  // Never touch the network: the assertion is that the calls are made at all,
  // with the persisted token attached.
  fetch: (url, opts) => {
    calls.push({ url: String(url), headers: Object.keys((opts && opts.headers) || {}) });
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({}) });
  },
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

setTimeout(() => {
  const problems = [];
  if (thrown) problems.push("script threw: " + (thrown.stack || thrown).split("\n")[0]);
  // Cold load fetches only what is on screen: the header/overview, the
  // visible workspace-1 panels (notes, outbox, compose) and the open panel
  // pollers. Hidden-workspace panels load lazily when they are shown.
  const expected = ["/api/overview", "/api/state", "/api/low-power",
                    "/api/projects", "/api/messages"];
  if (!bootSeed) expected.push("/api/notes", "/api/outbox?limit=50");
  const urls = calls.map((c) => c.url);
  expected.forEach((p) => {
    if (!urls.some((u) => u.startsWith(p))) problems.push("never fetched " + p);
  });
  if (!bootSeed) {
    const deferred = ["/api/queue", "/api/backlog", "/api/metrics", "/api/artifacts",
                      "/api/logs/sources", "/api/providers", "/api/projects/services",
                      "/api/routines", "/api/tools", "/api/prs"];
    deferred.forEach((p) => {
      if (urls.some((u) => u.startsWith(p))) problems.push("eager hidden fetch " + p);
    });
  }
  calls.forEach((c) => {
    if (c.headers.indexOf("X-Agents-Token") === -1) problems.push("no token header on " + c.url);
  });
  if (bootSeed && bootSeed.indexOf("project-dash:") >= 0) {
    const scoped = ["/api/projects/services?project=agents",
                    "/api/prs?project=agents",
                    "/api/metrics?days=7",
                    "/api/messages?state=running"];
    scoped.forEach((p) => {
      if (!urls.some((u) => u.startsWith(p))) problems.push("never fetched " + p);
    });
  }
  // A synchronous throw is already reported above; the banner is only the
  // visible symptom of the same failure.
  if (problems.length) {
    console.error("FAIL: panel boot\n- " + problems.join("\n- "));
    process.exit(1);
  }
  console.log("BOOT OK: " + calls.length + " panel requests fired with the token header");
  // The script starts interval timers in the shim; exit instead of waiting.
  process.exit(0);
}, 1200);
