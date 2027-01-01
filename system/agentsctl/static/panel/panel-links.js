// ---- Clickable file references: one shared safe linkifier -----------------
// Every panel surface (Following/terminal transcript, History, Notes, Messages,
// Outbox, Logs, result cards, artifact annotations) runs its rendered text
// through this helper. Detection is pure and shared; DOM output is always
// text nodes and buttons built with textContent, so escaping and existing
// truncation/wrap behaviour are unchanged. Clicking a reference opens the
// existing full-screen #art-modal document dialog.
// --8<-- file-links:pure
const FILE_VIEW_ENDPOINT = "/api/view";
const FILE_VIEW_TEXT_EXTS = {
  txt: 1, text: 1, log: 1, json: 1, jsonl: 1, ndjson: 1, csv: 1, tsv: 1,
  xml: 1, yml: 1, yaml: 1, toml: 1, ini: 1, cfg: 1, conf: 1, properties: 1,
  py: 1, pyi: 1, js: 1, mjs: 1, cjs: 1, ts: 1, tsx: 1, jsx: 1, css: 1,
  scss: 1, less: 1, html: 1, htm: 1, vue: 1, svelte: 1, sh: 1, bash: 1,
  zsh: 1, fish: 1, sql: 1, diff: 1, patch: 1, rs: 1, go: 1, c: 1, h: 1,
  cc: 1, cpp: 1, hpp: 1, java: 1, kt: 1, scala: 1, rb: 1, php: 1, pl: 1,
  lua: 1, r: 1, swift: 1, dart: 1, ex: 1, exs: 1, erl: 1, hs: 1, ml: 1,
  clj: 1, graphql: 1, gql: 1, proto: 1, tf: 1, dockerfile: 1, make: 1,
};
const FILE_VIEW_MARKDOWN_EXTS = { md: 1, markdown: 1, mdown: 1, mkd: 1 };
const FILE_VIEW_PDF_EXTS = { pdf: 1 };
const FILE_VIEW_IMAGE_EXTS = { png: 1, jpg: 1, jpeg: 1, gif: 1, webp: 1, bmp: 1, svg: 1 };
const FILE_VIEW_TEXT_NAMES = {
  Makefile: 1, Dockerfile: 1, Containerfile: 1, LICENSE: 1, README: 1,
  CHANGELOG: 1, AGENTS: 1, CLAUDE: 1,
};
const FILE_VIEW_ARTIFACT_RE = /^art-\d{8}-[0-9a-f]{6}$/;
const FILE_VIEW_SCAN_RE = /(art-\d{8}-[0-9a-f]{6})|(?:file:\/\/[^\s"'<>()[\]{}#]+|(?:\$\{TMPDIR\}|\$TMPDIR)?(?:~\/)?(?:\/)?(?:[A-Za-z0-9_.@+~-]+\/)*[A-Za-z0-9_.@+~-]+)/g;
const FILE_LINK_SKIP_TAGS = {
  A: 1, BUTTON: 1, TEXTAREA: 1, INPUT: 1, SELECT: 1, OPTION: 1,
  SCRIPT: 1, STYLE: 1, NOSCRIPT: 1, SVG: 1, CANVAS: 1,
};
const FILE_RESOLVE_ENDPOINT = "/api/resolve";
// Cheap reject test run before the generic token scan: text without an
// artifact id, a viewable extension, or a viewable bare filename can never
// produce a reference. Most transcript prose (counters, timers, tool previews)
// rejects here in one linear pass instead of tokenizing every word.
const FILE_VIEW_QUICK_RE = (function () {
  const escape = (s) => s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const exts = Object.keys(FILE_VIEW_TEXT_EXTS)
    .concat(Object.keys(FILE_VIEW_MARKDOWN_EXTS),
            Object.keys(FILE_VIEW_PDF_EXTS),
            Object.keys(FILE_VIEW_IMAGE_EXTS))
    .sort((a, b) => b.length - a.length).map(escape);
  const names = Object.keys(FILE_VIEW_TEXT_NAMES)
    .sort((a, b) => b.length - a.length).map(escape);
  return new RegExp(
    "art-\\d{8}-[0-9a-f]{6}|\\.(?:" + exts.join("|") + ")(?![A-Za-z0-9_])|\\b(?:" +
    names.join("|") + ")\\b", "i");
})();
// Single text nodes above this size stay plain: bounding per-node regex work
// matters more than linking a path buried in a giant un-capped tool dump.
const FILE_LINK_MAX_TEXT = 120000;
// Collapsed tool details and thinking bodies are hidden until the user expands
// the row; scanning them on every append/stream delta is wasted work, so they
// are deferred until the expansion click reveals them.
const FILE_LINK_DEFER_SELECTOR = ".ev-details, .ev-thinking-text";

// Return "text" | "markdown" | "pdf" | "image" for a viewable path, else "".
function fileViewKind(path) {
  const raw = String(path == null ? "" : path);
  const base = raw.split(/[\\/]/).pop() || "";
  if (FILE_VIEW_TEXT_NAMES[base]) return "text";
  const dot = base.lastIndexOf(".");
  if (dot <= 0 || dot === base.length - 1) return "";
  const ext = base.slice(dot + 1).toLowerCase();
  if (FILE_VIEW_MARKDOWN_EXTS[ext]) return "markdown";
  if (FILE_VIEW_PDF_EXTS[ext]) return "pdf";
  if (FILE_VIEW_IMAGE_EXTS[ext]) return "image";
  if (FILE_VIEW_TEXT_EXTS[ext]) return "text";
  return "";
}

function fileViewUrl(ref) {
  if (!ref) return "";
  let url;
  if (ref.artifact) {
    url = FILE_VIEW_ENDPOINT + "?artifact=" + encodeURIComponent(ref.artifact);
  } else {
    url = FILE_VIEW_ENDPOINT + "?path=" +
      encodeURIComponent(String(ref.resolvedPath || ref.path || ""));
  }
  if (ref.line) url += "&line=" + encodeURIComponent(String(ref.line));
  url += "&download=1";
  return url;
}

function fileViewDisplay(ref) {
  if (!ref) return "";
  if (ref.artifact) return ref.artifact;
  return String(ref.path || "") + (ref.line
    ? ":" + ref.line + (ref.lineEnd ? "-" + ref.lineEnd : "") : "");
}

// True when the text position sits inside a URL token (http://, https://, ...).
// file:// URLs are local file references and are kept linkable.
function fileRefInsideUrl(text, start) {
  let at = start;
  while (at > 0 && !/\s/.test(text.charAt(at - 1)) &&
         "<>\"'()[]{}".indexOf(text.charAt(at - 1)) === -1) {
    at -= 1;
  }
  const prefix = text.slice(at, start);
  if (/^file:\/\//i.test(prefix)) return false;
  if (prefix.indexOf("://") !== -1) return true;
  if (/^[A-Za-z][A-Za-z0-9+.-]*:/.test(prefix)) return true;
  if (prefix.charAt(prefix.length - 1) === "@") return true;
  return false;
}

function fileRefBoundaryOk(text, start, end) {
  if (start > 0) {
    const prev = text.charAt(start - 1);
    if (/[A-Za-z0-9_./\\@~-]/.test(prev)) return false;
  }
  if (end < text.length) {
    const next = text.charAt(end);
    if (/[A-Za-z0-9_/\\-]/.test(next)) return false;
    if (next === "." && /[A-Za-z0-9_]/.test(text.charAt(end + 1) || "")) return false;
  }
  return true;
}

// Split text into plain segments and viewable file/artifact references.
// Returns [{start, end, text, ref}] in source order; never returns URLs,
// non-viewable binaries or prose without a viewable extension/artifact id.
function findFileRefs(text) {
  const source = String(text == null ? "" : text);
  if (!source || source.length < 4) return [];
  if (!FILE_VIEW_QUICK_RE.test(source)) return [];
  const out = [];
  FILE_VIEW_SCAN_RE.lastIndex = 0;
  let m;
  while ((m = FILE_VIEW_SCAN_RE.exec(source)) !== null) {
    const start = m.index;
    const matched = m[0] || "";
    if (!matched) { FILE_VIEW_SCAN_RE.lastIndex = start + 1; continue; }
    if (m[1]) {
      if (start > 0 && /[A-Za-z0-9_-]/.test(source.charAt(start - 1))) continue;
      const after = start + matched.length;
      if (after < source.length && /[A-Za-z0-9_-]/.test(source.charAt(after))) continue;
      if (fileRefInsideUrl(source, start)) continue;
      if (!FILE_VIEW_ARTIFACT_RE.test(matched)) continue;
      const ref = { artifact: matched, path: "", line: 0, lineEnd: 0, kind: "artifact", raw: matched };
      out.push({ start: start, end: after, text: matched, ref: ref });
      continue;
    }
    let pathPart = matched.replace(/[.,;:!?'")\]}]+$/, "");
    if (!pathPart) continue;
    let line = 0;
    let lineEnd = 0;
    let end = start + pathPart.length;
    const rest = source.slice(end);
    const lineMatch = /^#L(\d+)(?:-L?(\d+))?/i.exec(rest) ||
      /^:(\d+)(?:-(\d+))?/.exec(rest);
    if (lineMatch) {
      line = parseInt(lineMatch[1], 10) || 0;
      lineEnd = lineMatch[2] ? (parseInt(lineMatch[2], 10) || 0) : 0;
      end += lineMatch[0].length;
    }
    const kind = fileViewKind(pathPart);
    if (!kind) continue;
    if (!fileRefBoundaryOk(source, start, end)) continue;
    if (fileRefInsideUrl(source, start)) continue;
    const raw = source.slice(start, end);
    const ref = { artifact: "", path: pathPart, line: line, lineEnd: lineEnd, kind: kind, raw: raw };
    out.push({ start: start, end: end, text: raw, ref: ref });
    FILE_VIEW_SCAN_RE.lastIndex = Math.max(FILE_VIEW_SCAN_RE.lastIndex, end);
  }
  return out;
}

function fileRefTitle(ref, meta) {
  if (!ref) return "";
  if (ref.artifact) {
    const name = meta && (meta.filename || meta.title) ? (meta.filename || meta.title) : ref.artifact;
    return String(name);
  }
  return fileViewDisplay(ref);
}
// --8<-- end file-links:pure

// ---- Context-aware resolution: base dirs, batching and caching ----------
const FILE_RESOLVE_TTL_OK = 60000;
const FILE_RESOLVE_TTL_MISS = 15000;
const FILE_RESOLVE_MAX_CACHE = 2000;
const FILE_RESOLVE_CHUNK = 16;
// The browser allows only six connections per origin. Slow /api/resolve
// batches used to fire one request per distinct base at once and keep every
// connection busy, so a later click (outbox detail, message, run) queued
// behind them and appeared to hang on "Loading…". Bound resolve to a couple
// of connections and give each batch a deadline so it can never starve the UI.
const FILE_RESOLVE_MAX_INFLIGHT = 2;
const FILE_RESOLVE_TIMEOUT_MS = 8000;
const fileResolveCache = new Map();
const fileResolveWaiting = new Map();
const fileResolveQueue = [];
const fileResolvePending = [];
let fileResolveInflight = 0;
const fileLinkPendingNodes = new WeakMap();
let fileResolveTimer = null;

function fileRefElementBase(el) {
  if (!el || el.nodeType !== 1 || typeof el.getAttribute !== "function") return null;
  const value = el.getAttribute("data-link-base");
  return typeof value === "string" ? value : null;
}

function fileRefBaseOf(node) {
  let cur = node;
  while (cur) {
    if (cur.nodeType === 1) {
      const own = fileRefElementBase(cur);
      if (own !== null) return own;
    }
    cur = cur.parentNode;
  }
  return "";
}

// Attach the surface's real base directory and linkify its current text.
function setFileLinkBaseOn(selector, base) {
  if (typeof $ !== "function") return;
  const el = $(selector);
  if (el) setFileLinkBase(el, base || "");
}

function setFileLinkBase(el, base) {
  if (!el || el.nodeType !== 1 || typeof el.setAttribute !== "function") return "";
  const value = String(base == null ? "" : base).trim();
  const prevRaw = typeof el.getAttribute === "function" ? el.getAttribute("data-link-base") : null;
  const prev = prevRaw == null ? "" : String(prevRaw);
  if (value) el.setAttribute("data-link-base", value);
  else if (typeof el.removeAttribute === "function") el.removeAttribute("data-link-base");
  else el.setAttribute("data-link-base", "");
  // Re-scan through the shared frame queue instead of walking the whole
  // subtree synchronously; repeated base changes before paint coalesce, and a
  // quiet surface stays untouched.
  if (prev !== value) fileLinkQueueRoot(el);
  return value;
}

function fileLinkResolveSyncFn() {
  const scope = typeof globalThis !== "undefined" ? globalThis : null;
  if (scope && typeof scope.fileLinkResolveSync === "function") return scope.fileLinkResolveSync;
  if (typeof window !== "undefined" && window && typeof window.fileLinkResolveSync === "function") {
    return window.fileLinkResolveSync;
  }
  return null;
}

function fileResolveKey(base, path) {
  return String(base || "") + "\n" + String(path || "");
}

function fileResolveCacheGet(key) {
  const entry = fileResolveCache.get(key);
  if (!entry) return null;
  const ttl = entry.res && entry.res.status === "resolved"
    ? FILE_RESOLVE_TTL_OK : FILE_RESOLVE_TTL_MISS;
  if (Date.now() - entry.ts > ttl) {
    fileResolveCache.delete(key);
    return null;
  }
  return entry.res;
}

function fileResolveCacheSet(key, res) {
  if (fileResolveCache.size >= FILE_RESOLVE_MAX_CACHE) {
    const first = fileResolveCache.keys().next();
    if (!first.done) fileResolveCache.delete(first.value);
  }
  fileResolveCache.set(key, { res: res, ts: Date.now() });
}

function applyFileResolution(ref, res) {
  if (!res || res.status !== "resolved" || !res.path) return false;
  ref.resolvedPath = String(res.path);
  if (res.kind) ref.kind = String(res.kind);
  if (!ref.line && res.line) ref.line = Number(res.line) || 0;
  if (!ref.lineEnd && res.line_end) ref.lineEnd = Number(res.line_end) || 0;
  return true;
}

function fileResolveRef(ref, base) {
  const path = String(ref.path || "");
  const key = fileResolveKey(base, path);
  const cached = fileResolveCacheGet(key);
  if (cached) return { known: true, res: cached, key: key };
  const sync = fileLinkResolveSyncFn();
  if (sync) {
    let res;
    try { res = sync(path, base, ref); } catch (e) { res = { status: "error" }; }
    if (!res || typeof res !== "object") res = { status: "missing" };
    fileResolveCacheSet(key, res);
    return { known: true, res: res, key: key };
  }
  return { known: false, res: null, key: key };
}

function fileResolveComplete(key, res) {
  fileResolveCacheSet(key, res);
  const callbacks = fileResolveWaiting.get(key) || [];
  fileResolveWaiting.delete(key);
  callbacks.forEach((cb) => {
    try { cb(res); } catch (e) { /* isolate one subscriber */ }
  });
}

function fileResolveFetchChunk(fetchFn, base, chunk) {
  fileResolvePending.push({ fetchFn: fetchFn, base: base, chunk: chunk });
  fileResolvePump();
}

function fileResolvePump() {
  while (fileResolveInflight < FILE_RESOLVE_MAX_INFLIGHT && fileResolvePending.length) {
    const job = fileResolvePending.shift();
    fileResolveInflight += 1;
    fileResolveRunChunk(job.fetchFn, job.base, job.chunk, () => {
      fileResolveInflight -= 1;
      fileResolvePump();
    });
  }
}

function fileResolveRunChunk(fetchFn, base, chunk, done) {
  const params = [];
  if (base) params.push("base=" + encodeURIComponent(base));
  chunk.forEach((item) => params.push("path=" + encodeURIComponent(item.path)));
  const url = FILE_RESOLVE_ENDPOINT + (params.length ? "?" + params.join("&") : "");
  const opts = typeof headers === "function" ? { headers: headers() } : {};
  const controller = typeof AbortController === "function" ? new AbortController() : null;
  if (controller) opts.signal = controller.signal;
  let settled = false;
  let timer = null;
  const finish = (results, fallbackStatus) => {
    if (settled) return;
    settled = true;
    if (timer != null && typeof clearTimeout === "function") clearTimeout(timer);
    chunk.forEach((item, idx) => {
      const res = results ? results[idx] : null;
      fileResolveComplete(item.key, res && typeof res === "object" ? res : { status: fallbackStatus || "missing" });
    });
    done();
  };
  if (typeof setTimeout === "function") {
    timer = setTimeout(() => {
      if (settled) return;
      if (controller && typeof controller.abort === "function") {
        try { controller.abort(); } catch (e) { /* already settled */ }
      }
      finish(null, "error");
    }, FILE_RESOLVE_TIMEOUT_MS);
  }
  let request;
  try { request = fetchFn(url, opts); } catch (e) { request = Promise.reject(e); }
  Promise.resolve(request).then((res) => {
    if (!res || !res.ok) throw new Error("resolve " + (res ? res.status : 0));
    return typeof res.json === "function" ? res.json() : Promise.resolve({});
  }).then((data) => {
    finish(data && Array.isArray(data.results) ? data.results : [], "missing");
  }).catch(() => {
    finish(null, "error");
  });
}

function fileResolveFlush() {
  fileResolveTimer = null;
  const items = fileResolveQueue.splice(0);
  if (!items.length) return;
  const fetchFn = typeof fetch === "function" ? fetch : null;
  if (!fetchFn) {
    items.forEach((item) => fileResolveComplete(item.key, { status: "missing" }));
    return;
  }
  const groups = new Map();
  items.forEach((item) => {
    if (!groups.has(item.base)) groups.set(item.base, []);
    groups.get(item.base).push(item);
  });
  groups.forEach((group, base) => {
    for (let i = 0; i < group.length; i += FILE_RESOLVE_CHUNK) {
      fileResolveFetchChunk(fetchFn, base, group.slice(i, i + FILE_RESOLVE_CHUNK));
    }
  });
}

function fileRefEnqueueResolve(path, base, key, cb) {
  const cached = fileResolveCacheGet(key);
  if (cached) { cb(cached); return; }
  let callbacks = fileResolveWaiting.get(key);
  if (!callbacks) {
    callbacks = [];
    fileResolveWaiting.set(key, callbacks);
    fileResolveQueue.push({ path: String(path || ""), base: String(base || ""), key: key });
  }
  callbacks.push(cb);
  if (fileResolveTimer == null) {
    if (typeof setTimeout === "function") {
      fileResolveTimer = setTimeout(fileResolveFlush, 0);
    } else {
      fileResolveFlush();
    }
  }
}

function fileRefSkipEl(el) {
  if (!el || el.nodeType !== 1) return false;
  const tag = String(el.tagName || "").toUpperCase();
  if (FILE_LINK_SKIP_TAGS[tag]) return true;
  if (el.isContentEditable) return true;
  if (el.getAttribute && (el.getAttribute("data-no-linkify") !== null ||
      el.getAttribute("contenteditable") !== null)) return true;
  if (typeof el.closest === "function") {
    if (el.closest("a, button, textarea, input, select, script, style, noscript, [contenteditable], [data-no-linkify], .art-modal-head, .file-text-view")) {
      return true;
    }
  }
  return false;
}

function fileRefButton(ref, text) {
  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = "file-ref";
  btn.textContent = String(text);
  const label = fileViewDisplay(ref);
  btn.title = "Open " + label + " in the viewer";
  btn.setAttribute("aria-label", "Open " + label + " in the viewer");
  if (ref.artifact) btn.dataset.artifact = ref.artifact;
  else btn.dataset.filePath = ref.resolvedPath || ref.path;
  if (ref.line) btn.dataset.fileLine = String(ref.line);
  btn.dataset.fileKind = ref.kind || "";
  return btn;
}

function fileLinkDeferredHidden(el) {
  if (!el || el.nodeType !== 1) return false;
  const hidden = el.hidden === true ||
    (typeof el.getAttribute === "function" && el.getAttribute("hidden") !== null);
  if (!hidden) return false;
  if (typeof el.matches === "function") return el.matches(FILE_LINK_DEFER_SELECTOR);
  const cls = " " + String(el.className == null ? "" : el.className) + " ";
  return cls.indexOf(" ev-details ") !== -1 || cls.indexOf(" ev-thinking-text ") !== -1;
}

function linkifyTextNode(node, baseOverride, parentChecked) {
  if (!node || typeof node.nodeType !== "number" || node.nodeType !== 3) return 0;
  const text = node.nodeValue || "";
  if (!text || text.length < 4 || text.length > FILE_LINK_MAX_TEXT) return 0;
  const parent = node.parentNode;
  if (!parent) return 0;
  if (!parentChecked && fileRefSkipEl(parent)) return 0;
  if (fileLinkDeferredHidden(parent)) return 0;
  const base = baseOverride !== undefined && baseOverride !== null
    ? String(baseOverride) : fileRefBaseOf(parent);
  const pending = fileLinkPendingNodes.get(node);
  if (pending && pending.text === text && pending.base === base) return 0;
  const refs = findFileRefs(text);
  if (!refs.length) return 0;
  const linked = [];
  const unresolved = [];
  let waiting = 0;
  refs.forEach((m) => {
    if (m.ref.artifact) { linked.push(true); return; }
    const out = fileResolveRef(m.ref, base);
    if (out.known) {
      linked.push(applyFileResolution(m.ref, out.res));
      return;
    }
    linked.push(false);
    waiting += 1;
    unresolved.push({ ref: m.ref, key: out.key });
  });
  if (waiting > 0) {
    // Keep the node plain until every reference in it is decided; this is the
    // single batch per rendered subtree and avoids partial/rewritten DOM.
    fileLinkPendingNodes.set(node, { text: text, base: base, remaining: waiting });
    unresolved.forEach((item) => {
      fileRefEnqueueResolve(item.ref.path, base, item.key, () => {
        const record = fileLinkPendingNodes.get(node);
        if (!record || record.text !== text || record.base !== base) return;
        record.remaining -= 1;
        if (record.remaining > 0) return;
        fileLinkPendingNodes.delete(node);
        if (node.parentNode && node.nodeValue === text) linkifyTextNode(node, base);
      });
    });
    return 0;
  }
  let count = 0;
  refs.forEach((m, idx) => { if (linked[idx]) count += 1; });
  if (!count) return 0;
  const frag = document.createDocumentFragment();
  let at = 0;
  refs.forEach((m, idx) => {
    if (m.start > at) frag.appendChild(document.createTextNode(text.slice(at, m.start)));
    if (linked[idx]) frag.appendChild(fileRefButton(m.ref, m.text));
    else frag.appendChild(document.createTextNode(text.slice(m.start, m.end)));
    at = m.end;
  });
  if (at < text.length) frag.appendChild(document.createTextNode(text.slice(at)));
  parent.replaceChild(frag, node);
  return count;
}

// Walk a rendered subtree and turn resolved, viewable path/artifact text into
// buttons. Text nodes only: never parses HTML, never changes visible text.
// The nearest [data-link-base] ancestor supplies the surface's base directory.
function linkifyTree(root, baseValue) {
  if (!root || typeof root.nodeType !== "number") return 0;
  if (root.nodeType === 3) return linkifyTextNode(root, baseValue);
  if (root.nodeType === 1 && fileLinkDeferredHidden(root)) return 0;
  let base = baseValue;
  if (root.nodeType === 1) {
    const own = fileRefElementBase(root);
    if (own !== null) base = own;
  }
  let total = 0;
  const children = [];
  for (let child = root.firstChild; child; child = child.nextSibling) {
    if (typeof child.nodeType !== "number") break;
    children.push(child);
  }
  children.forEach((child) => {
    if (child.nodeType === 3) {
      if (!fileRefSkipEl(child.parentNode)) total += linkifyTextNode(child, base, true);
    } else if (child.nodeType === 1 && !fileRefSkipEl(child)) {
      if (fileLinkDeferredHidden(child)) return;
      total += linkifyTree(child, base);
    }
  });
  return total;
}

// ---- Batched linkification queue ------------------------------------------
// One frame's worth of DOM mutations is coalesced into a single pass: appended
// rows, streamed characterData deltas and base-dir changes all share the queue.
// In a browser the flush runs on the next animation frame; without rAF (node
// mini-DOM harnesses) it runs synchronously so direct observer tests still see
// links immediately.
const fileLinkPendingRoots = new Set();
const fileLinkPendingTexts = new Set();
let fileLinkFlushHandle = null;

function fileLinkFlushPending() {
  fileLinkFlushHandle = null;
  const roots = Array.from(fileLinkPendingRoots);
  const texts = Array.from(fileLinkPendingTexts);
  fileLinkPendingRoots.clear();
  fileLinkPendingTexts.clear();
  const rootSet = new Set(roots);
  const hasRootAncestor = (node) => {
    let cur = node ? node.parentNode : null;
    while (cur) {
      if (rootSet.has(cur)) return true;
      cur = cur.parentNode;
    }
    return false;
  };
  let total = 0;
  texts.forEach((node) => {
    if (!node || !node.parentNode || hasRootAncestor(node)) return;
    total += linkifyTextNode(node);
  });
  roots.forEach((node) => {
    if (!node || node.nodeType !== 1 || node.isConnected === false) return;
    if (hasRootAncestor(node)) return;
    total += linkifyTree(node);
  });
  return total;
}

function fileLinkScheduleFlush() {
  if (fileLinkFlushHandle !== null) return;
  if (typeof requestAnimationFrame === "function") {
    fileLinkFlushHandle = requestAnimationFrame(() => {
      fileLinkFlushPending();
    });
    return;
  }
  fileLinkFlushPending();
}

function fileLinkQueueRoot(node) {
  if (!node || typeof node.nodeType !== "number") return;
  if (node.nodeType === 3) fileLinkPendingTexts.add(node);
  else if (node.nodeType === 1) fileLinkPendingRoots.add(node);
  else return;
  fileLinkScheduleFlush();
}

function fileRefFromButton(btn) {
  if (!btn || !btn.dataset) return null;
  if (btn.dataset.artifact) {
    return { artifact: btn.dataset.artifact, path: "", line: Number(btn.dataset.fileLine) || 0,
             kind: "artifact", raw: btn.textContent || btn.dataset.artifact };
  }
  const path = btn.dataset.filePath || "";
  if (!path) return null;
  return { artifact: "", path: path, line: Number(btn.dataset.fileLine) || 0,
           kind: btn.dataset.fileKind || fileViewKind(path), raw: btn.textContent || path };
}

function fileRefAuthed(url) {
  if (typeof artifactAuthedUrl === "function") return artifactAuthedUrl(url);
  return url;
}

function fileRefDialogItem(ref, meta) {
  const kind = meta && meta.kind ? meta.kind : (ref.artifact ? "none" : (ref.kind || fileViewKind(ref.path)));
  const title = fileRefTitle(ref, meta);
  const item = {
    file_path: ref.artifact ? ((meta && meta.path) || ref.artifact) : ref.path,
    title: title,
    line: ref.line || 0,
    kind: kind,
    type: kind === "image" ? "image" : (kind === "pdf" ? "document" : "text"),
    mime: meta && meta.mime ? meta.mime : "",
    view_url: fileViewUrl(ref),
  };
  if (ref.artifact) item.artifact_id = ref.artifact;
  if (kind === "none" || kind === "unsupported") {
    item.fallback_message = "Preview is not available for this file type. Use Download to open it.";
  }
  return item;
}

function fileRefGoneMessage(status, gone) {
  if (gone === "temp") return "This temporary file is no longer available.";
  if (gone === "artifact_expired") return "This artifact has expired.";
  if (gone === "artifact" || gone === "artifact_missing") return "This artifact is no longer available.";
  if (gone === "missing" || status === 404) return "This file could not be found.";
  if (gone === "too_large" || status === 413) return "This file is too large to preview. Use Download to open it.";
  if (gone === "unviewable" || status === 415) return "This file type cannot be previewed. Use Download to open it.";
  if (gone === "denied" || gone === "outside" || status === 403) return "This file is not available to the viewer.";
  return "The file could not be loaded.";
}

// -- Viewer adapters used by the shared #art-modal dialog in panel-history.js.
function fileViewerError(res) {
  const err = new Error("HTTP " + (res ? res.status : 0));
  err.status = res ? res.status : 0;
  if (res && typeof res.json === "function" && [403, 404, 410, 413, 415].indexOf(res.status) !== -1) {
    return res.json().then((info) => { err.info = info || {}; throw err; }, () => { throw err; });
  }
  return Promise.reject(err);
}

// Above this size the text renders as one text node (no per-line spans) so a
// multi-megabyte dump never builds tens of thousands of DOM nodes; that plain
// fallback is the only view without a line-number gutter.
const FILE_VIEW_NUMBER_LIMIT = 200000;
// Above this many lines the numbered view stays plain (no token spans) so a
// huge file never pays the tokenizer cost; normal files highlight in place.
const FILE_VIEW_HIGHLIGHT_MAX_LINES = 5000;

// ---- Basic syntax highlighting for the text viewer --------------------------
// A tiny self-contained line tokenizer for the common text/code file types:
// no third-party bundle and no network. Tokens nest inside each .file-line
// span and are built with textContent (never innerHTML), so line numbers,
// .file-line.hit, scrollIntoView and exact copied source are all preserved.
function fileHlWords(text) {
  const map = {};
  String(text).split(/\s+/).forEach((word) => { if (word) map[word] = 1; });
  return map;
}

const FILE_HL_KEYWORDS = {
  python: fileHlWords("False None True and as assert async await break class " +
    "continue def del elif else except finally for from global if import in " +
    "is lambda nonlocal not or pass raise return try while with yield match case"),
  js: fileHlWords("async await break case catch class const continue debugger " +
    "default delete do else export extends false finally for from function get " +
    "if import in instanceof let new null of return set static super switch " +
    "this throw true try typeof undefined var void while with yield interface " +
    "type enum implements private protected public readonly declare namespace " +
    "abstract as is keyof infer satisfies override"),
  json: fileHlWords("true false null"),
  css: fileHlWords("auto none inherit initial unset block inline flex grid " +
    "absolute relative fixed sticky solid dashed dotted bold normal center " +
    "left right top bottom repeat no-repeat cover contain"),
  shell: fileHlWords("if then else elif fi for while until do done case esac " +
    "in function select time return exit export local readonly declare typeset " +
    "unset set shift source alias unalias eval exec trap wait read test"),
};

const FILE_HL_EXT_LANG = {
  py: "python", pyi: "python", pyw: "python",
  html: "html", htm: "html", xhtml: "html", xml: "html", svg: "html",
  vue: "html", svelte: "html",
  js: "js", mjs: "js", cjs: "js", jsx: "js", ts: "js", tsx: "js",
  mts: "js", cts: "js",
  json: "json", jsonl: "json", ndjson: "json", webmanifest: "json",
  geojson: "json",
  css: "css", scss: "css", less: "css",
  sh: "shell", bash: "shell", zsh: "shell", ksh: "shell", fish: "shell",
  md: "markdown", markdown: "markdown", mdown: "markdown", mkd: "markdown",
  dockerfile: "shell", makefile: "shell",
};
const FILE_HL_NAME_LANG = {
  dockerfile: "shell", containerfile: "shell", makefile: "shell",
  gnumakefile: "shell", bashrc: "shell", zshrc: "shell",
};
const FILE_HL_MIME_LANG = {
  "text/x-python": "python", "application/x-python": "python",
  "text/x-python3": "python",
  "text/html": "html", "application/xhtml+xml": "html", "text/xml": "html",
  "application/xml": "html", "image/svg+xml": "html",
  "text/javascript": "js", "application/javascript": "js",
  "application/x-javascript": "js", "text/x-javascript": "js",
  "text/typescript": "js", "application/typescript": "js",
  "application/json": "json", "text/json": "json",
  "application/x-ndjson": "json", "application/ndjson": "json",
  "text/css": "css",
  "application/x-sh": "shell", "text/x-shellscript": "shell",
  "application/x-shellscript": "shell",
  "text/markdown": "markdown", "text/x-markdown": "markdown",
};

function fileHlLangFromName(value) {
  const raw = String(value == null ? "" : value).trim();
  if (!raw) return "";
  const base = raw.split(/[\\/]/).pop().replace(/:\d+(?:-\d+)?$/, "")
    .replace(/[?#].*$/, "").toLowerCase();
  if (!base) return "";
  if (FILE_HL_NAME_LANG[base]) return FILE_HL_NAME_LANG[base];
  const dot = base.lastIndexOf(".");
  const ext = dot > 0 ? base.slice(dot + 1) : "";
  return ext && FILE_HL_EXT_LANG[ext] ? FILE_HL_EXT_LANG[ext] : "";
}

// Language from file_path / path / title / filename / name, then mime fallback.
function fileHlLang(item) {
  if (!item) return "";
  const names = [item.file_path, item.path, item.title, item.filename, item.name];
  for (let i = 0; i < names.length; i += 1) {
    const lang = fileHlLangFromName(names[i]);
    if (lang) return lang;
  }
  const mime = String(item.mime || "").split(";")[0].trim().toLowerCase();
  return mime && FILE_HL_MIME_LANG[mime] ? FILE_HL_MIME_LANG[mime] : "";
}

function fileHlPush(out, cls, text) {
  if (!text) return;
  const last = out.length ? out[out.length - 1] : null;
  if (last && last.cls === cls) last.text += text;
  else out.push({ cls: cls || "", text: text });
}

function fileHlStringEnd(line, start, quote, escapes) {
  let i = start + quote.length;
  while (i < line.length) {
    const ch = line.charAt(i);
    if (escapes && ch === "\\") { i += 2; continue; }
    if (line.slice(i, i + quote.length) === quote) return i + quote.length;
    i += 1;
  }
  return -1;
}

function fileHlCloseString(line, quote, escapes) {
  let i = 0;
  while (i < line.length) {
    const ch = line.charAt(i);
    if (escapes && ch === "\\") { i += 2; continue; }
    if (line.slice(i, i + quote.length) === quote) return i + quote.length;
    i += 1;
  }
  return -1;
}

function fileHlNumberEnd(line, start) {
  let i = start;
  if (line.charAt(i) === "0" && /[xXbBoO]/.test(line.charAt(i + 1))) {
    i += 2;
    while (i < line.length && /[0-9a-fA-F_]/.test(line.charAt(i))) i += 1;
    return i;
  }
  while (i < line.length && /[0-9_]/.test(line.charAt(i))) i += 1;
  if (line.charAt(i) === "." && /[0-9]/.test(line.charAt(i + 1))) {
    i += 1;
    while (i < line.length && /[0-9_]/.test(line.charAt(i))) i += 1;
  }
  if (/[eE]/.test(line.charAt(i)) && /[0-9+-]/.test(line.charAt(i + 1))) {
    i += 1;
    if (/[+-]/.test(line.charAt(i))) i += 1;
    while (i < line.length && /[0-9_]/.test(line.charAt(i))) i += 1;
  }
  return i;
}

const FILE_HL_PY_STR_RE = /^(?:[rRbBuUfF]{1,2})?(?:"""|'''|"|')/;

function fileHlPythonString(line, start, out, st) {
  const m = FILE_HL_PY_STR_RE.exec(line.slice(start));
  if (!m) return start + 1;
  const raw = m[0];
  const tail = raw.slice(-3);
  const quote = tail === '"""' || tail === "'''" ? tail : raw.slice(-1);
  const quoteStart = start + raw.length - quote.length;
  const end = fileHlStringEnd(line, quoteStart, quote, true);
  if (end === -1) {
    fileHlPush(out, "tok-str", line.slice(start));
    if (quote.length === 3) st.str = quote;
    return line.length;
  }
  fileHlPush(out, "tok-str", line.slice(start, end));
  return end;
}

function fileHlPython(line, st) {
  const out = [];
  let i = 0;
  if (st.str) {
    const end = fileHlCloseString(line, st.str, true);
    if (end === -1) { fileHlPush(out, "tok-str", line); return out; }
    fileHlPush(out, "tok-str", line.slice(0, end));
    st.str = "";
    i = end;
  }
  while (i < line.length) {
    const ch = line.charAt(i);
    if (ch === "#") { fileHlPush(out, "tok-com", line.slice(i)); break; }
    if (ch === '"' || ch === "'" ||
        (/[rRbBuUfF]/.test(ch) && FILE_HL_PY_STR_RE.test(line.slice(i)))) {
      i = fileHlPythonString(line, i, out, st);
      continue;
    }
    if (/[0-9]/.test(ch) || (ch === "." && /[0-9]/.test(line.charAt(i + 1)))) {
      const end = fileHlNumberEnd(line, i);
      fileHlPush(out, "tok-num", line.slice(i, end));
      i = end;
      continue;
    }
    if (/[A-Za-z_]/.test(ch)) {
      let j = i + 1;
      while (j < line.length && /[A-Za-z0-9_]/.test(line.charAt(j))) j += 1;
      const word = line.slice(i, j);
      fileHlPush(out, FILE_HL_KEYWORDS.python[word] ? "tok-kw" : "", word);
      i = j;
      continue;
    }
    fileHlPush(out, "", ch);
    i += 1;
  }
  return out;
}

function fileHlHtmlTag(line, i, out) {
  const rest = line.slice(i);
  const m = /^<(\/?)([A-Za-z][A-Za-z0-9:_.-]*)/.exec(rest);
  if (!m) {
    if (rest.slice(0, 2) === "<!" || rest.slice(0, 2) === "<?") {
      const end = line.indexOf(">", i + 2);
      const stop = end === -1 ? line.length : end + 1;
      fileHlPush(out, "tok-tag", line.slice(i, stop));
      return stop;
    }
    return -1;
  }
  let j = i + m[0].length;
  fileHlPush(out, "tok-tag", m[0]);
  while (j < line.length) {
    const ch = line.charAt(j);
    if (ch === ">") { fileHlPush(out, "", ">"); return j + 1; }
    if (ch === "/" && line.charAt(j + 1) === ">") {
      fileHlPush(out, "tok-tag", "/>");
      return j + 2;
    }
    if (/\s/.test(ch)) {
      let k = j + 1;
      while (k < line.length && /\s/.test(line.charAt(k))) k += 1;
      fileHlPush(out, "", line.slice(j, k));
      j = k;
      continue;
    }
    if (ch === "=") { fileHlPush(out, "", "="); j += 1; continue; }
    if (ch === '"' || ch === "'") {
      const end = fileHlStringEnd(line, j, ch, true);
      const stop = end === -1 ? line.length : end;
      fileHlPush(out, "tok-str", line.slice(j, stop));
      j = stop;
      continue;
    }
    const am = /^[A-Za-z_:@][A-Za-z0-9:_.@-]*/.exec(line.slice(j));
    if (am) { fileHlPush(out, "tok-attr", am[0]); j += am[0].length; continue; }
    let k = j + 1;
    while (k < line.length && !/[\s>]/.test(line.charAt(k))) k += 1;
    fileHlPush(out, "tok-str", line.slice(j, k));
    j = k;
  }
  return j;
}

function fileHlHtml(line, st) {
  const out = [];
  let i = 0;
  if (st.com) {
    const end = line.indexOf(st.com);
    if (end === -1) { fileHlPush(out, "tok-com", line); return out; }
    const stop = end + st.com.length;
    fileHlPush(out, "tok-com", line.slice(0, stop));
    st.com = "";
    i = stop;
  }
  while (i < line.length) {
    if (line.slice(i, i + 4) === "<!--") {
      const end = line.indexOf("-->", i + 4);
      if (end === -1) {
        fileHlPush(out, "tok-com", line.slice(i));
        st.com = "-->";
        return out;
      }
      fileHlPush(out, "tok-com", line.slice(i, end + 3));
      i = end + 3;
      continue;
    }
    if (line.charAt(i) === "<") {
      const stop = fileHlHtmlTag(line, i, out);
      if (stop > i) { i = stop; continue; }
    }
    let j = line.indexOf("<", i + 1);
    if (j === -1) j = line.length;
    fileHlPush(out, "", line.slice(i, j));
    i = j;
  }
  return out;
}

function fileHlJs(line, st) {
  const out = [];
  let i = 0;
  if (st.com) {
    const end = line.indexOf("*/");
    if (end === -1) { fileHlPush(out, "tok-com", line); return out; }
    const stop = end + 2;
    fileHlPush(out, "tok-com", line.slice(0, stop));
    st.com = "";
    i = stop;
  }
  if (st.str) {
    const end = fileHlCloseString(line, st.str, true);
    if (end === -1) { fileHlPush(out, "tok-str", line); return out; }
    fileHlPush(out, "tok-str", line.slice(0, end));
    st.str = "";
    i = end;
  }
  while (i < line.length) {
    const ch = line.charAt(i);
    if (ch === "/" && line.charAt(i + 1) === "/") {
      fileHlPush(out, "tok-com", line.slice(i));
      break;
    }
    if (ch === "/" && line.charAt(i + 1) === "*") {
      const end = line.indexOf("*/", i + 2);
      if (end === -1) {
        fileHlPush(out, "tok-com", line.slice(i));
        st.com = "*/";
        return out;
      }
      fileHlPush(out, "tok-com", line.slice(i, end + 2));
      i = end + 2;
      continue;
    }
    if (ch === '"' || ch === "'" || ch === "`") {
      const end = fileHlStringEnd(line, i, ch, true);
      if (end === -1) {
        fileHlPush(out, "tok-str", line.slice(i));
        if (ch === "`") st.str = "`";
        return out;
      }
      fileHlPush(out, "tok-str", line.slice(i, end));
      i = end;
      continue;
    }
    if (/[0-9]/.test(ch) || (ch === "." && /[0-9]/.test(line.charAt(i + 1)))) {
      const end = fileHlNumberEnd(line, i);
      fileHlPush(out, "tok-num", line.slice(i, end));
      i = end;
      continue;
    }
    if (/[A-Za-z_$]/.test(ch)) {
      let j = i + 1;
      while (j < line.length && /[A-Za-z0-9_$]/.test(line.charAt(j))) j += 1;
      const word = line.slice(i, j);
      fileHlPush(out, FILE_HL_KEYWORDS.js[word] ? "tok-kw" : "", word);
      i = j;
      continue;
    }
    fileHlPush(out, "", ch);
    i += 1;
  }
  return out;
}

function fileHlJson(line) {
  const out = [];
  let i = 0;
  while (i < line.length) {
    const ch = line.charAt(i);
    if (ch === '"' || ch === "'") {
      const end = fileHlStringEnd(line, i, ch, true);
      const stop = end === -1 ? line.length : end;
      let k = stop;
      while (k < line.length && /\s/.test(line.charAt(k))) k += 1;
      fileHlPush(out, line.charAt(k) === ":" ? "tok-key" : "tok-str",
        line.slice(i, stop));
      i = stop;
      continue;
    }
    if (/[0-9]/.test(ch) || (ch === "-" && /[0-9]/.test(line.charAt(i + 1)))) {
      const end = fileHlNumberEnd(line, i + (ch === "-" ? 1 : 0));
      fileHlPush(out, "tok-num", line.slice(i, end));
      i = end;
      continue;
    }
    if (/[A-Za-z_]/.test(ch)) {
      let j = i + 1;
      while (j < line.length && /[A-Za-z0-9_]/.test(line.charAt(j))) j += 1;
      const word = line.slice(i, j);
      fileHlPush(out, FILE_HL_KEYWORDS.json[word] ? "tok-kw" : "", word);
      i = j;
      continue;
    }
    fileHlPush(out, "", ch);
    i += 1;
  }
  return out;
}

function fileHlCss(line, st) {
  if (typeof st.depth !== "number") st.depth = 0;
  const out = [];
  let i = 0;
  if (st.com) {
    const end = line.indexOf("*/");
    if (end === -1) { fileHlPush(out, "tok-com", line); return out; }
    const stop = end + 2;
    fileHlPush(out, "tok-com", line.slice(0, stop));
    st.com = "";
    i = stop;
  }
  while (i < line.length) {
    const ch = line.charAt(i);
    if (ch === "/" && line.charAt(i + 1) === "*") {
      const end = line.indexOf("*/", i + 2);
      if (end === -1) {
        fileHlPush(out, "tok-com", line.slice(i));
        st.com = "*/";
        return out;
      }
      fileHlPush(out, "tok-com", line.slice(i, end + 2));
      i = end + 2;
      continue;
    }
    if (ch === '"' || ch === "'") {
      const end = fileHlStringEnd(line, i, ch, true);
      const stop = end === -1 ? line.length : end;
      fileHlPush(out, "tok-str", line.slice(i, stop));
      i = stop;
      continue;
    }
    if (ch === "{") { st.depth += 1; fileHlPush(out, "", ch); i += 1; continue; }
    if (ch === "}") {
      if (st.depth > 0) st.depth -= 1;
      fileHlPush(out, "", ch);
      i += 1;
      continue;
    }
    if (ch === "@") {
      const m = /^@[A-Za-z-]+/.exec(line.slice(i));
      if (m) { fileHlPush(out, "tok-kw", m[0]); i += m[0].length; continue; }
    }
    if (ch === "!" && line.slice(i, i + 10).toLowerCase() === "!important") {
      fileHlPush(out, "tok-kw", line.slice(i, i + 10));
      i += 10;
      continue;
    }
    if (ch === "#") {
      const m = /^#[0-9a-fA-F]{3,8}\b|^#[A-Za-z_-][\w-]*/.exec(line.slice(i));
      if (m) {
        const hex = /^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$/
          .test(m[0]);
        fileHlPush(out, hex ? "tok-num" : "tok-tag", m[0]);
        i += m[0].length;
        continue;
      }
    }
    if (/[0-9]/.test(ch) || (ch === "." && /[0-9]/.test(line.charAt(i + 1)))) {
      let j = fileHlNumberEnd(line, i);
      while (j < line.length && /[%a-zA-Z]/.test(line.charAt(j))) j += 1;
      fileHlPush(out, "tok-num", line.slice(i, j));
      i = j;
      continue;
    }
    if (/[A-Za-z_-]/.test(ch)) {
      let j = i + 1;
      while (j < line.length && /[A-Za-z0-9_-]/.test(line.charAt(j))) j += 1;
      const word = line.slice(i, j);
      let k = j;
      while (k < line.length && /\s/.test(line.charAt(k))) k += 1;
      if (st.depth > 0 && line.charAt(k) === ":") {
        fileHlPush(out, "tok-attr", word);
      } else if (st.depth === 0 && !FILE_HL_KEYWORDS.css[word]) {
        fileHlPush(out, "tok-tag", word);
      } else if (FILE_HL_KEYWORDS.css[word]) {
        fileHlPush(out, "tok-kw", word);
      } else {
        fileHlPush(out, "", word);
      }
      i = j;
      continue;
    }
    fileHlPush(out, "", ch);
    i += 1;
  }
  return out;
}

function fileHlShell(line, st) {
  const out = [];
  let i = 0;
  if (st.str) {
    const end = fileHlCloseString(line, st.str, st.str === '"');
    if (end === -1) { fileHlPush(out, "tok-str", line); return out; }
    fileHlPush(out, "tok-str", line.slice(0, end));
    st.str = "";
    i = end;
  }
  while (i < line.length) {
    const ch = line.charAt(i);
    const prev = i > 0 ? line.charAt(i - 1) : "";
    if (ch === "#" && (i === 0 || /\s/.test(prev) || ";&|()".indexOf(prev) !== -1)) {
      fileHlPush(out, "tok-com", line.slice(i));
      break;
    }
    if (ch === "'" || ch === '"') {
      const end = fileHlStringEnd(line, i, ch, ch === '"');
      if (end === -1) {
        fileHlPush(out, "tok-str", line.slice(i));
        st.str = ch;
        return out;
      }
      fileHlPush(out, "tok-str", line.slice(i, end));
      i = end;
      continue;
    }
    if (ch === "$") {
      const m = /^\$(?:\{[^}]*\}|[A-Za-z_][A-Za-z0-9_]*|[0-9@*#?$!-])/
        .exec(line.slice(i));
      if (m) { fileHlPush(out, "tok-attr", m[0]); i += m[0].length; continue; }
    }
    if (/[0-9]/.test(ch) && !/[A-Za-z_]/.test(prev)) {
      const end = fileHlNumberEnd(line, i);
      fileHlPush(out, "tok-num", line.slice(i, end));
      i = end;
      continue;
    }
    if (/[A-Za-z_]/.test(ch)) {
      let j = i + 1;
      while (j < line.length && /[A-Za-z0-9_]/.test(line.charAt(j))) j += 1;
      const word = line.slice(i, j);
      fileHlPush(out, FILE_HL_KEYWORDS.shell[word] ? "tok-kw" : "", word);
      i = j;
      continue;
    }
    fileHlPush(out, "", ch);
    i += 1;
  }
  return out;
}

function fileHlMarkdown(line, st) {
  const out = [];
  if (st.fence) {
    if (/^\s{0,3}(```|~~~)/.test(line)) st.fence = "";
    fileHlPush(out, "tok-str", line);
    return out;
  }
  const fence = /^\s{0,3}(```|~~~)/.exec(line);
  if (fence) {
    st.fence = fence[1];
    fileHlPush(out, "tok-str", line);
    return out;
  }
  const heading = /^(\s{0,3}#{1,6})(\s*)(.*)$/.exec(line);
  if (heading) {
    fileHlPush(out, "tok-kw", heading[1]);
    fileHlPush(out, "", heading[2]);
    if (heading[3]) fileHlPush(out, "tok-tag", heading[3]);
    return out;
  }
  const mark = /^(\s*)((?:>\s*)+|(?:[-*+]|\d+\.)\s+)/.exec(line);
  let i = 0;
  if (mark) {
    fileHlPush(out, "", mark[1]);
    fileHlPush(out, "tok-kw", mark[2]);
    i = mark[0].length;
  }
  while (i < line.length) {
    const ch = line.charAt(i);
    if (ch === "`") {
      const end = line.indexOf("`", i + 1);
      if (end !== -1) {
        fileHlPush(out, "tok-str", line.slice(i, end + 1));
        i = end + 1;
        continue;
      }
    }
    if (ch === "[") {
      const close = line.indexOf("](", i + 1);
      if (close !== -1) {
        const end = line.indexOf(")", close + 2);
        if (end !== -1) {
          fileHlPush(out, "tok-attr", line.slice(i, close + 1));
          fileHlPush(out, "", "(");
          fileHlPush(out, "tok-str", line.slice(close + 2, end));
          fileHlPush(out, "", ")");
          i = end + 1;
          continue;
        }
      }
    }
    let j = i + 1;
    while (j < line.length && line.charAt(j) !== "`" && line.charAt(j) !== "[") j += 1;
    fileHlPush(out, "", line.slice(i, j));
    i = j;
  }
  return out;
}

function fileHlLine(lang, line, st) {
  if (lang === "python") return fileHlPython(line, st);
  if (lang === "html") return fileHlHtml(line, st);
  if (lang === "js") return fileHlJs(line, st);
  if (lang === "json") return fileHlJson(line);
  if (lang === "css") return fileHlCss(line, st);
  if (lang === "shell") return fileHlShell(line, st);
  if (lang === "markdown") return fileHlMarkdown(line, st);
  return null;
}

function fileViewerText(box, item, source) {
  const text = String(source == null ? "" : source);
  const lineNo = Number(item && item.line) || 0;
  const pre = artifactNode("pre", "file-text-view");
  if (text.length > FILE_VIEW_NUMBER_LIMIT) {
    pre.classList.add("file-text-plain");
    pre.textContent = text;
  } else {
    const lines = text.split("\n");
    // Highlight normal-size files; above the line cap the numbered view falls
    // back to plain per-line text so huge files never freeze the browser.
    const lang = lines.length <= FILE_VIEW_HIGHLIGHT_MAX_LINES ? fileHlLang(item) : "";
    if (lang) {
      pre.classList.add("file-hl");
      pre.setAttribute("data-lang", lang);
    }
    // Gutter digits drive the CSS gutter width so numbers stay right-aligned
    // without the text column shifting between short and long line numbers.
    pre.setAttribute("data-ln-digits", String(Math.max(3, String(lines.length).length)));
    const frag = document.createDocumentFragment();
    const st = { com: "", str: "", depth: 0, fence: "" };
    lines.forEach((line, index) => {
      const span = document.createElement("span");
      span.className = index + 1 === lineNo ? "file-line hit" : "file-line";
      span.setAttribute("data-line", String(index + 1));
      if (lang && line) {
        const tokens = fileHlLine(lang, line, st);
        tokens.forEach((token) => {
          if (token.cls) {
            const el = document.createElement("span");
            el.className = token.cls;
            el.textContent = token.text;
            span.appendChild(el);
          } else if (token.text) {
            span.appendChild(document.createTextNode(token.text));
          }
        });
      } else if (line) {
        span.appendChild(document.createTextNode(line));
      }
      if (index < lines.length - 1) span.appendChild(document.createTextNode("\n"));
      frag.append(span);
    });
    pre.append(frag);
  }
  box.replaceChildren(pre);
  const hit = typeof pre.querySelector === "function" ? pre.querySelector(".file-line.hit") : null;
  if (hit && typeof hit.scrollIntoView === "function") {
    try { hit.scrollIntoView({ block: "center" }); } catch (e) { /* noop */ }
  }
}

function fileViewerHandleError(box, item, err, showFallback) {
  const info = (err && err.info) || {};
  const gone = info.gone ? String(info.gone) : "";
  const status = Number(err && err.status) || 0;
  if (!(gone === "too_large" || gone === "unviewable")) item.gone = true;
  return showFallback(box, item, fileRefGoneMessage(status, gone));
}

function fileViewerImageFailed(stage, item, showFallback) {
  const url = typeof artifactDownloadUrl === "function" ? artifactDownloadUrl(item) : "";
  if (!url || typeof fetch !== "function") return false;
  const opts = typeof headers === "function" ? { headers: headers() } : {};
  const glyph = () => stage.replaceChildren(
    artifactNode("span", "art-glyph", artifactGlyph(item)));
  fetch(url, opts).then((res) => {
    const parse = res && typeof res.json === "function"
      ? res.json().catch(() => ({})) : Promise.resolve({});
    return parse.then((info) => ({ status: res ? res.status : 0, info: info || {} }));
  }).then((out) => {
    if (stage.isConnected === false) return;
    if (out.status >= 400) {
      const gone = out.info && out.info.gone ? String(out.info.gone) : "";
      if (!(gone === "too_large" || gone === "unviewable")) item.gone = true;
      glyph();
      showFallback(stage, item, fileRefGoneMessage(out.status, gone));
      return;
    }
    glyph();
  }).catch(() => { if (stage.isConnected !== false) glyph(); });
  return true;
}

let fileRefOpenSeq = 0;

function openFileRef(ref, trigger) {
  if (!ref || typeof artifactDialogOpen !== "function") return;
  if (!ref.artifact) {
    fileRefOpenSeq += 1;
    artifactDialogOpen(fileRefDialogItem(ref), trigger);
    return;
  }
  const seq = ++fileRefOpenSeq;
  const url = fileRefAuthed(FILE_VIEW_ENDPOINT + "?artifact=" +
    encodeURIComponent(ref.artifact) + "&meta=1");
  const opts = typeof headers === "function" ? { headers: headers() } : {};
  fetch(url, opts).then((res) => {
    const parse = typeof res.json === "function" ? res.json().catch(() => ({})) : Promise.resolve({});
    return parse.then((data) => ({ ok: Boolean(res && res.ok), status: res ? res.status : 0, data: data || {} }));
  }).then((out) => {
    if (seq !== fileRefOpenSeq) return;
    if (out.ok) {
      artifactDialogOpen(fileRefDialogItem(ref, out.data), trigger);
      return;
    }
    const item = fileRefDialogItem(ref, { kind: "unsupported" });
    item.gone = true;
    item.fallback_message = fileRefGoneMessage(out.status, out.data && out.data.gone);
    artifactDialogOpen(item, trigger);
  }).catch(() => {
    if (seq !== fileRefOpenSeq) return;
    const item = fileRefDialogItem(ref, { kind: "unsupported" });
    item.gone = true;
    item.fallback_message = "The artifact could not be opened.";
    artifactDialogOpen(item, trigger);
  });
}

let fileLinkObserver = null;

function initFileLinks() {
  if (typeof document === "undefined" || !document.addEventListener) return;
  linkifyTree(document.body);
  document.addEventListener("click", (ev) => {
    const target = ev.target;
    const closest = target && typeof target.closest === "function"
      ? (sel) => target.closest(sel) : () => null;
    const btn = closest(".file-ref");
    if (btn) {
      if (ev.preventDefault) ev.preventDefault();
      if (ev.stopPropagation) ev.stopPropagation();
      openFileRef(fileRefFromButton(btn), btn);
      return;
    }
    // Collapsed rows defer linkification of their hidden details/thinking body
    // until this click reveals them; the row's own handler toggles first, so
    // scan one tick later.
    const head = closest(".ev-tool-head, .ev-thinking-head");
    if (!head) return;
    const reveal = () => {
      const row = head.closest ? head.closest(".ev") : null;
      if (!row || typeof row.querySelectorAll !== "function") return;
      const boxes = row.querySelectorAll(FILE_LINK_DEFER_SELECTOR);
      for (let i = 0; i < boxes.length; i += 1) {
        if (!fileLinkDeferredHidden(boxes[i])) fileLinkQueueRoot(boxes[i]);
      }
    };
    if (typeof setTimeout === "function") setTimeout(reveal, 0);
    else reveal();
  }, true);
  if (typeof MutationObserver === "function" && document.body) {
    fileLinkObserver = new MutationObserver((records) => {
      let queued = false;
      records.forEach((rec) => {
        if (rec.type === "characterData") {
          if (rec.target && rec.target.parentNode && !fileRefSkipEl(rec.target.parentNode) &&
              !fileLinkDeferredHidden(rec.target.parentNode)) {
            fileLinkPendingTexts.add(rec.target);
            queued = true;
          }
          return;
        }
        const added = rec.addedNodes || [];
        for (let i = 0; i < added.length; i += 1) {
          const node = added[i];
          if (!node || typeof node.nodeType !== "number") continue;
          if (node.nodeType === 3) {
            if (!fileRefSkipEl(node.parentNode) && !fileLinkDeferredHidden(node.parentNode)) {
              fileLinkPendingTexts.add(node);
              queued = true;
            }
          } else if (node.nodeType === 1 && !fileRefSkipEl(node)) {
            fileLinkPendingRoots.add(node);
            queued = true;
          }
        }
      });
      if (queued) fileLinkScheduleFlush();
    });
    fileLinkObserver.observe(document.body, {
      childList: true, subtree: true, characterData: true,
    });
  }
}

initFileLinks();
