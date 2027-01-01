// Boot the split panel shell (system/agentsctl/static/panel/index.html) and
// each of its external script assets in one shared global context, outside a
// browser. Fails loudly if a script throws, a script tag points outside
// /static/panel/, or the first panel requests never fire.
//
// Usage: node system/tests/panel_split_boot_harness.mjs [path/to/panel/index.html]
import fs from "fs";
import path from "path";
import vm from "vm";

const shellPath = process.argv[2] || path.join(
  path.dirname(new URL(import.meta.url).pathname),
  "..", "agentsctl", "static", "panel", "index.html");
const html = fs.readFileSync(shellPath, "utf8");
const shellDir = path.dirname(shellPath);
const sources = Array.from(html.matchAll(/<script\s+src="([^"]+)"\s*><\/script>/g),
                           (m) => m[1]);
if (!sources.length) {
  console.error("FAIL: no external <script src> blocks found in " + shellPath);
  process.exit(1);
}
const scripts = [];
for (const src of sources) {
  if (!src.startsWith("/static/panel/")) {
    console.error("FAIL: script src is not under /static/panel/: " + src);
    process.exit(1);
  }
  const file = path.join(shellDir, path.basename(src));
  scripts.push({ src, file, code: fs.readFileSync(file, "utf8") });
}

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

const problems = [];
let thrown = null;
for (const script of scripts) {
  try {
    vm.runInContext(script.code, ctx, { filename: script.src });
  } catch (err) {
    thrown = { src: script.src, err };
    break;
  }
}

setTimeout(() => {
  if (thrown) problems.push("script threw (" + thrown.src + "): " +
    (thrown.err.stack || thrown.err).split("\n")[0]);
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
  if (problems.length) {
    console.error("FAIL: split panel boot\n- " + problems.join("\n- "));
    process.exit(1);
  }
  console.log("BOOT OK: " + scripts.length + " scripts, " +
              calls.length + " panel requests fired with the token header");
  process.exit(0);
}, 1200);
