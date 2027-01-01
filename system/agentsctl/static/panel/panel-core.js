const $ = (sel) => document.querySelector(sel);
// --8<-- panel-token:pure
// Auth is on: every /api call needs the token, and it reaches the browser only
// as ?token=… on the link a human opens. Persist it on first sight so an
// ordinary reload, a bookmark or a history entry without the query still
// reaches the API instead of painting an authorized-looking shell over 401s.
// The URL token wins (it may be a rotation); the stored one is the fallback.
const TOKEN_KEY = "agents.web.token.v1";
function readSavedToken() {
  try { return localStorage.getItem(TOKEN_KEY) || ""; } catch (e) { return ""; }
}
function saveToken(token) {
  try {
    if (token) localStorage.setItem(TOKEN_KEY, token);
    else localStorage.removeItem(TOKEN_KEY);
  } catch (e) { /* storage blocked: the URL token still works for this load */ }
}
const URL_TOKEN = new URLSearchParams(location.search).get("token") || "";
const TOKEN = URL_TOKEN || readSavedToken();
if (URL_TOKEN) saveToken(URL_TOKEN);
// Once persisted, drop the token from the address bar so it does not linger in
// history, referrers or screenshots. The path, other query params and the hash
// (which drives panel routing) are kept.
function stripTokenFromAddress() {
  if (!URL_TOKEN || typeof history === "undefined" || typeof location.pathname !== "string") return;
  try {
    const params = new URLSearchParams(location.search);
    params.delete("token");
    const qs = params.toString();
    history.replaceState(null, "", location.pathname + (qs ? "?" + qs : "") + (location.hash || ""));
  } catch (e) { /* replaceState blocked: the URL token still works for this load */ }
}
stripTokenFromAddress();
const AUTH_HELP = "Not authorized: this panel needs its token. Open the panel link " +
  "that includes ?token=… once — it is remembered for later reloads.";
// --8<-- end panel-token:pure
// A top-level throw used to leave the painted shell on "loading…" with no
// explanation. Any uncaught error or rejected promise now paints the banner
// the human can actually act on.
function reportFatal(err) {
  const detail = String((err && (err.message || err.stack)) || err || "unknown error");
  const box = $("#auth");
  if (box) {
    box.textContent = "Panel script error: " + detail.split("\n")[0];
    box.hidden = false;
  }
  document.documentElement.setAttribute("data-panel-error", "1");
}
window.addEventListener("error", (e) => reportFatal(e.error || e.message));
window.addEventListener("unhandledrejection", (e) => reportFatal(e.reason));
const state = { overview: null, outboxAcks: [], messageId: null, runId: null, lastSeq: 0, es: null,
                follow: true,
                // Feature-gated server state: Low Power mode and per-row
                // deferral stay off unless the payload advertises them.
                lowPower: null, queueDefer: false,
                providers: { data: null, editingId: "", adding: false, form: null,
                             error: "", message: "", test: {}, busy: false },
                // Send work's project list: GET /api/projects rows, read once
                // when the composer initialises. Empty until that read lands.
                sendProjects: [],
                // Messages attached from History to the Send-work composer as
                // context, in click order: [{id, subject}]. Cleared only after
                // a successful POST /api/messages.
                sendRefs: [],
                // Project services: one read of /api/projects/services and a
                // fixed-action queue. Nothing here ever holds a shell command
                // or a secret: the contract returns none.
                projectServices: { data: null, loading: false, error: "",
                                   busy: {}, confirm: {}, results: {},
                                   actionError: {} },
                // Independent on/off status toggles.
                statuses: { queued: true, running: true, done: false, needs_input: true,
                            user_review: true, user_answer: true, failed: false,
                            restarted: false },
                // Rows read from /api/messages for a narrowed status filter,
                // plus their all-history match total for the cap note. The
                // all-on view keeps reading overview.messages.
                inbox: { rows: null, total: 0, error: false, seq: 0 },
                // Self-improvement status filters: null means every status
                // is on; a known status mapped to false hides its rows.
                // backlogNotes holds the row keys whose notes are expanded.
                backlogStatuses: null, backlogNotes: new Set(), backlogRaw: null,
                // Sprint filter: null/undefined means all sprints; a W-id
                // narrows rows and counts. Seeded from ?sprint= on first render.
                backlogSprint: undefined,
                // Queue agents whose "+N more" row is expanded. Kept on state
                // (not localStorage) so a periodic redraw cannot collapse it.
                queueExpanded: {},
                // Artifacts panel: one cursor page at a time. The poller
                // re-reads the first page and only repaints when its signature
                // (next cursor, total, id list) changed.
                artifacts: { items: [], next: "", total: 0, loading: false, error: "",
                             sig: "", counts: { inbox: 0, archived: 0 },
                             view: "tiled", tile: "large", tab: "inbox" },
                // Metrics: one throttled /api/metrics read per poll; the
                // window is the URL's days param, matching the API. The seed
                // is the literal default on purpose: METRICS_DEFAULT_DAYS is a
                // later `const`, and reading it here throws in the TDZ.
                metrics: { days: 7, raw: null, at: 0,
                           loading: false, error: "", sort: { key: "total", dir: -1 } },
                // History browse: the server filters and orders, the client
                // only appends pages. prefs stays null until restored so the
                // first paint does not touch a later `const` (TDZ).
                history: { prefs: null, rows: [], total: 0, served: 0,
                           projects: null, loading: false, error: "", sig: "",
                           pending: null, timing: {} } };
const SELECTION_KEY = "agents.selection.v1";
// --8<-- history:pure
// History is browsed server-side: the panel sends the filters, the server
// searches all completed history, orders by completion time with the id as a
// tiebreak and returns the filtered total. The inbox keeps its 150-item
// overview budget; history shows 50 per page and pages past it on demand.
const INBOX_CAP = 150;
const HISTORY_CAP = 50;
// The server caps one read at 200 rows, so a silent refresh can restore every
// page already on screen up to that ceiling.
const HISTORY_PAGE_MAX = 200;
const HISTORY_RANGES = ["24h", "7d", "30d", "all", "custom"];
const HISTORY_RANGE_HOURS = { "24h": 24, "7d": 168, "30d": 720 };
// Filters are a client preference under one versioned key. Reset clears it;
// a malformed or unknown payload falls back to the defaults below.
const HISTORY_PREFS_KEY = "agents.history.v1";
const HISTORY_MAX_Q = 200;
const HISTORY_MAX_AGENT = 64;
const HISTORY_MAX_PROJECT = 64;
function defaultHistoryPrefs() {
  return { q: "", range: "all", from: "", to: "", agent: "", project: "" };
}
// Date inputs are UTC days so they line up with the Z stamps the server stores.
function historyDate(value) {
  const text = String(value || "").trim();
  return /^\d{4}-\d{2}-\d{2}$/.test(text) ? text : "";
}
// Stored prefs are untrusted: non-strings, unknown ranges and unknown keys all
// fall back to a default instead of reaching the query string.
function normalizeHistoryPrefs(raw) {
  const base = defaultHistoryPrefs();
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return base;
  return {
    q: typeof raw.q === "string" ? raw.q.trim().slice(0, HISTORY_MAX_Q) : "",
    range: HISTORY_RANGES.includes(raw.range) ? raw.range : "all",
    from: historyDate(raw.from),
    to: historyDate(raw.to),
    agent: typeof raw.agent === "string" ? raw.agent.trim().slice(0, HISTORY_MAX_AGENT) : "",
    project: historyProjectName(raw.project),
  };
}
// A project is a slug; blank and the "-" placeholder are untagged work.
function historyProjectName(value) {
  if (typeof value !== "string") return "";
  const name = value.trim().slice(0, HISTORY_MAX_PROJECT);
  return name === "-" ? "" : name;
}
function loadHistoryPrefs() {
  try {
    return normalizeHistoryPrefs(JSON.parse(localStorage.getItem(HISTORY_PREFS_KEY) || "null"));
  } catch (e) {
    return defaultHistoryPrefs();
  }
}
function saveHistoryPrefs(prefs) {
  try {
    localStorage.setItem(HISTORY_PREFS_KEY, JSON.stringify(normalizeHistoryPrefs(prefs)));
  } catch (e) { /* localStorage blocked: the in-session filters still apply */ }
}
function clearHistoryPrefs() {
  try { localStorage.removeItem(HISTORY_PREFS_KEY); } catch (e) { /* ignore */ }
}
// Presets are relative to now; custom dates are inclusive whole UTC days.
// An empty bound means "unbounded", so no filter means all history.
function historyWindow(prefs, now) {
  const safe = normalizeHistoryPrefs(prefs);
  const stamp = Number(now) || Date.now();
  if (safe.range === "custom") {
    return {
      from: safe.from ? safe.from + "T00:00:00Z" : "",
      to: safe.to ? safe.to + "T23:59:59Z" : "",
    };
  }
  const hours = HISTORY_RANGE_HOURS[safe.range];
  if (!hours) return { from: "", to: "" };
  return { from: new Date(stamp - hours * 3600 * 1000).toISOString(), to: "" };
}
// state=done is the panel's fixed scope; order and page size are explicit so
// the same request lands on the same rows. Every value is URL-encoded. The
// project filter is sent like the others, so the server narrows the rows and
// the total describes the same filtered set.
function historyQuery(prefs, offset, cap, now) {
  const safe = normalizeHistoryPrefs(prefs);
  const bounds = historyWindow(safe, now);
  const parts = ["state=done", "order=history"];
  if (safe.q) parts.push("q=" + encodeURIComponent(safe.q));
  if (bounds.from) parts.push("from=" + encodeURIComponent(bounds.from));
  if (bounds.to) parts.push("to=" + encodeURIComponent(bounds.to));
  if (safe.agent) parts.push("agent=" + encodeURIComponent(safe.agent));
  if (safe.project) parts.push("project=" + encodeURIComponent(safe.project));
  parts.push("limit=" + String(Math.max(1, Number(cap) || HISTORY_CAP)));
  parts.push("offset=" + String(Math.max(0, Number(offset) || 0)));
  return "/api/messages?" + parts.join("&");
}
// Done items, newest first. completed_at is the moment the message reached a
// terminal state; updated_at is the fallback for older rows that predate it.
// A cap <= 0 keeps the whole page: pages are appended, not re-trimmed.
function historyItems(messages, cap) {
  const limit = Number(cap) > 0 ? Math.floor(Number(cap)) : Infinity;
  return (Array.isArray(messages) ? messages : [])
    .filter((m) => m && (!m.state || m.state === "done"))
    .slice()
    .sort((a, b) => historyWhen(b).localeCompare(historyWhen(a)))
    .slice(0, limit);
}
function historyWhen(m) {
  return String((m && (m.completed_at || m.updated_at || m.created_at)) || "");
}
// Finish clock for the collapsed row: 24h hh:mm in the reader's local zone,
// from the same timestamp historyWhen() picks. Invalid stamps return "" so
// the row omits the clock instead of faking a time.
function historyClockText(m) {
  const at = Date.parse(historyWhen(m));
  if (!Number.isFinite(at)) return "";
  const d = new Date(at);
  return String(d.getHours()).padStart(2, "0") + ":" +
    String(d.getMinutes()).padStart(2, "0");
}
// Pages are appended in server order and an id already shown is never repeated.
function historyMerge(shown, incoming, cap) {
  const seen = new Set();
  const out = [];
  (Array.isArray(shown) ? shown : []).forEach((m) => {
    const id = historyId(m);
    if (id) seen.add(id);
    out.push(m);
  });
  (Array.isArray(incoming) ? incoming : []).forEach((m) => {
    const id = historyId(m);
    if (id && seen.has(id)) return;
    if (id) seen.add(id);
    out.push(m);
  });
  const limit = Number(cap) > 0 ? Math.floor(Number(cap)) : Infinity;
  return out.slice(0, limit);
}
// The count is never silent: it says how much of the filtered set is on screen.
// Every active filter is applied by the server, so its total is exact.
function historyCount(shown, total) {
  const count = Math.max(0, Number(shown) || 0);
  const all = Math.max(count, Number(total) || 0);
  return "showing " + count + " of " + all;
}
// A history row is read by subject first: the raw msg_ id is a locator, not a
// headline, so it renders as a small mono token under the subject. Empty
// subjects get an explicit label rather than "undefined" or a bare id.
const HISTORY_NO_SUBJECT = "(no subject)";
function historyLabel(m) {
  const subject = String((m && m.subject) || "").trim();
  return subject || HISTORY_NO_SUBJECT;
}
function historyId(m) {
  return String((m && m.id) || "").trim();
}
// Ops resolves the newest run for each message row; an older payload has no
// run_id, so the row simply has no run timing to resolve.
function historyRunId(m) {
  return String((m && m.run_id) || "").trim();
}
// Total run time for a row. An additive duration_seconds from the server wins
// when present; otherwise the newest run's started_at/ended_at resolves to
// seconds. Missing or malformed timing is null so the row renders without a
// duration token.
function historyDurationField(m) {
  if (!m || typeof m !== "object") return null;
  const keys = ["duration_seconds", "run_duration_seconds", "total_duration_seconds"];
  for (let i = 0; i < keys.length; i += 1) {
    const raw = m[keys[i]];
    if (raw == null || raw === "") continue;
    const seconds = Number(raw);
    if (Number.isFinite(seconds) && seconds >= 0) return seconds;
  }
  return null;
}
function historySecondsBetween(start, end) {
  if (!start || !end) return null;
  const a = Date.parse(start), b = Date.parse(end);
  if (!Number.isFinite(a) || !Number.isFinite(b)) return null;
  const seconds = (b - a) / 1000;
  return Number.isFinite(seconds) && seconds >= 0 ? seconds : null;
}
function historyLatestRun(m) {
  const want = historyRunId(m);
  const runs = Array.isArray(m && m.runs)
    ? m.runs.filter((r) => r && typeof r === "object") : [];
  if (want) {
    const match = runs.find((r) => String(r.id || "") === want);
    if (match) return match;
  }
  let best = null;
  runs.forEach((r) => {
    if (!best) { best = r; return; }
    const stamp = String(r.started_at || ""), bestStamp = String(best.started_at || "");
    if (stamp > bestStamp ||
        (stamp === bestStamp && String(r.id || "") > String(best.id || ""))) best = r;
  });
  return best;
}
function historyRunSeconds(m) {
  if (!m || typeof m !== "object") return null;
  const field = historyDurationField(m);
  if (field != null) return field;
  const latest = historyLatestRun(m);
  if (latest) return historySecondsBetween(latest.started_at, latest.ended_at);
  const flat = historySecondsBetween(m.run_started_at, m.run_ended_at);
  if (flat != null) return flat;
  return historySecondsBetween(m.started_at, m.ended_at);
}
function historyDurationText(seconds) {
  if (seconds == null || !Number.isFinite(Number(seconds))) return "";
  return formatDuration(Number(seconds));
}
// Total turns and tokens for a History item come from the same per-message
// read that resolves run timing. A resumed run already carries its turn seed,
// so turns are the largest run count rather than their sum; token spend adds
// up across every run of the item.
function historyStatNumber(value) {
  if (value == null || value === "" || typeof value === "boolean") return 0;
  const n = Number(value);
  if (!Number.isFinite(n) || n <= 0) return 0;
  return Math.round(n);
}
function historyRunTurns(run) {
  if (!run || typeof run !== "object") return 0;
  const tokens = run.tokens && typeof run.tokens === "object" ? run.tokens : null;
  return Math.max(historyStatNumber(run.turns), tokens ? historyStatNumber(tokens.turns) : 0);
}
function historyModelTokens(models) {
  if (!models || typeof models !== "object") return 0;
  let total = 0;
  Object.keys(models).forEach((name) => {
    const item = models[name];
    if (!item || typeof item !== "object") return;
    const usage = item.usage && typeof item.usage === "object" ? item.usage : null;
    if (!usage) return;
    total += historyStatNumber(usage.inputTokens) + historyStatNumber(usage.outputTokens) +
      historyStatNumber(usage.reasoningTokens);
  });
  return total;
}
function historyRunTokens(run) {
  if (!run || typeof run !== "object") return 0;
  const usage = run.usage && typeof run.usage === "object" ? run.usage : null;
  const tokens = run.tokens && typeof run.tokens === "object" ? run.tokens : null;
  const direct = usage ? historyStatNumber(usage.running_total) : 0;
  if (direct) return direct;
  const top = tokens
    ? historyStatNumber(tokens.inputTokens) + historyStatNumber(tokens.outputTokens) +
      historyStatNumber(tokens.reasoningTokens)
    : 0;
  if (top) return top;
  return historyModelTokens(usage && usage.modelMetrics) ||
    historyModelTokens(tokens && tokens.models);
}
function historyMessageStats(m) {
  const runs = Array.isArray(m && m.runs)
    ? m.runs.filter((run) => run && typeof run === "object") : [];
  let turns = 0, tokens = 0;
  runs.forEach((run) => {
    turns = Math.max(turns, historyRunTurns(run));
    tokens += historyRunTokens(run);
  });
  return { turns: turns || null, tokens: tokens || null };
}
function historyTurnsText(turns) {
  const n = historyStatNumber(turns);
  if (!n) return "";
  return n + (n === 1 ? " turn" : " turns");
}
function historyTokensText(tokens) {
  const n = historyStatNumber(tokens);
  if (!n) return "";
  return formatTokens(n) + " tokens";
}
// A project is a slug, so a comparison trims and ignores case. The server
// narrows the rows now; the helper stays as the client-side guard so a row that
// slips through a mismatched response still cannot show under another project.
function historyProject(m) {
  return historyProjectName(m && m.project);
}
function historyProjectRows(rows, project) {
  const list = Array.isArray(rows) ? rows : [];
  const want = String(project || "").trim().toLowerCase();
  if (!want) return list.slice();
  return list.filter((m) => historyProject(m).toLowerCase() === want);
}
// Fallback for a payload without the project facet: derive the options from
// the loaded rows. Most-used first, so the dropdown leads with the project the
// page is about; blank projects are untagged rows, not a choice.
function historyProjects(rows) {
  const counts = new Map();
  (Array.isArray(rows) ? rows : []).forEach((m) => {
    const name = historyProject(m);
    if (!name) return;
    const key = name.toLowerCase();
    const entry = counts.get(key);
    if (entry) entry.n += 1;
    else counts.set(key, { name: name, n: 1 });
  });
  return Array.from(counts.values())
    .sort((a, b) => b.n - a.n || a.name.localeCompare(b.name))
    .map((entry) => entry.name);
}
// The project facet carries each project with its count, already ordered
// most-used first. The option set is the whole scope, not just the loaded
// page, so a project with no rows on this page is still a choice.
function historyProjectOptions(facet, rows) {
  if (!Array.isArray(facet)) return historyProjects(rows);
  const names = [];
  facet.forEach((entry) => {
    const name = historyProjectName(entry && entry.project);
    if (!name) return;
    const key = name.toLowerCase();
    if (names.some((seen) => seen.toLowerCase() === key)) return;
    names.push(name);
  });
  return names;
}
// --8<-- end history:pure
// --8<-- inbox-status:pure
// Status is the only filter axis; toggles are independent of each other.
// "running" absorbs claimed, "failed" absorbs dead/cancelled, and restarted
// is its own toggle so every state the inbox can show stays reachable.
const STATUS_FILTERS = [["queued", "Queued"], ["running", "Running"], ["done", "Done"],
                        ["user_review", "Review"], ["user_answer", "Answer"],
                        ["needs_input", "Needs input"],
                        ["failed", "Failed"], ["restarted", "Restarted"]];
const STATUS_STATES = { queued: ["queued"], running: ["claimed", "running", "paused"], done: ["done"],
                        // Terminal, not completed: its own toggle so the Done
                        // view never has to include review rows.
                        user_review: ["user_review"],
                        // Dedicated answers wait to be read, then close to done.
                        user_answer: ["user_answer"],
                        needs_input: ["needs_input"],
                        failed: ["failed", "dead", "cancelled"],
                        restarted: ["restarted"] };
// The inbox is the active-work surface: completed/failed/restarted work stays
// in History until the reader explicitly turns those chips on.
const STATUS_DEFAULTS = { queued: true, running: true, done: false, needs_input: true,
                          user_review: true, user_answer: true, failed: false, restarted: false };
// Chip visibility is a client preference, so it survives a reload without a
// server round trip. Only visible filters are stored; a filter missing from
// older payloads (or added later) starts visible.
const INBOX_FILTERS_KEY = "agents.inbox.filters.v1";
function statusKey(value) {
  const state = String(value || "queued");
  return STATUS_FILTERS.map(([key]) => key)
    .find((key) => STATUS_STATES[key].includes(state)) || null;
}
function statusOn(statuses, key) {
  return !statuses || statuses[key] !== false;
}
function anyStatusOn(statuses) {
  return STATUS_FILTERS.some(([key]) => statusOn(statuses, key));
}
function allStatusOn(statuses) {
  return STATUS_FILTERS.every(([key]) => statusOn(statuses, key));
}
function statusesAtDefault(statuses) {
  return STATUS_FILTERS.every(([key]) =>
    statusOn(statuses, key) === Boolean(STATUS_DEFAULTS[key]));
}
function defaultStatuses() {
  return Object.assign({}, STATUS_DEFAULTS);
}
// Stored state is a plain map of known status -> boolean. Anything else
// (corrupt JSON, an array, a string) degrades to the defaults; unknown keys
// are dropped so a removed filter cannot linger in the payload.
function normalizeStatuses(raw) {
  const saved = raw && typeof raw === "object" && !Array.isArray(raw) ? raw : {};
  const out = defaultStatuses();
  STATUS_FILTERS.forEach(([key]) => {
    if (Object.prototype.hasOwnProperty.call(saved, key)) out[key] = saved[key] !== false;
  });
  return out;
}
function loadStatusFilters() {
  try {
    return normalizeStatuses(JSON.parse(localStorage.getItem(INBOX_FILTERS_KEY) || "null"));
  } catch (e) {
    return defaultStatuses();
  }
}
function saveStatusFilters(statuses) {
  try { localStorage.setItem(INBOX_FILTERS_KEY, JSON.stringify(statuses)); }
  catch (e) { /* localStorage blocked: the in-session choice still applies */ }
}
function messagePassesFilters(m, statuses) {
  if (!m) return false;
  const key = statusKey(m.state);
  return key ? statusOn(statuses, key) : true;
}
// --8<-- end inbox-status:pure
// --8<-- inbox-category:pure
// Category visibility is the second inbox filter axis and composes with the
// status chips with AND: a row shows only when both agree. The taxonomy is
// the backend's six categories; an unknown or missing value reads as "other".
const INBOX_CATS = ["human", "standup", "triage", "work", "report", "other"];
const INBOX_CATS_KEY = "agents.inbox.categories.v1";
function categoryKey(value) {
  const key = String(value || "").trim().toLowerCase();
  return INBOX_CATS.includes(key) ? key : "other";
}
function categoryOn(categories, category) {
  return !categories || categories[categoryKey(category)] !== false;
}
function allCategoriesOn(categories) {
  return INBOX_CATS.every((key) => categoryOn(categories, key));
}
function hiddenCategories(categories) {
  return INBOX_CATS.filter((key) => !categoryOn(categories, key));
}
function defaultCategories() {
  const out = {};
  INBOX_CATS.forEach((key) => { out[key] = true; });
  return out;
}
// Stored state is a known-category -> boolean map. Corrupt JSON, arrays and
// primitives fall back to all visible; unknown keys are dropped so a new or
// removed category always starts visible.
function normalizeCategories(raw) {
  const saved = raw && typeof raw === "object" && !Array.isArray(raw) ? raw : {};
  const out = defaultCategories();
  INBOX_CATS.forEach((key) => { out[key] = saved[key] !== false; });
  return out;
}
function loadCategoryFilters() {
  try {
    return normalizeCategories(JSON.parse(localStorage.getItem(INBOX_CATS_KEY) || "null"));
  } catch (e) {
    return defaultCategories();
  }
}
function saveCategoryFilters(categories) {
  try { localStorage.setItem(INBOX_CATS_KEY, JSON.stringify(categories)); }
  catch (e) { /* localStorage blocked: the in-session choice still applies */ }
}
function messagePassesCategory(m, categories) {
  if (!m) return false;
  return categoryOn(categories, m.category);
}
// --8<-- end inbox-category:pure
// Applied before the first /api/overview render, so the saved chips paint
// directly instead of flashing the defaults first, and hidden rows never
// flash before being filtered out.
state.statuses = loadStatusFilters();
state.categories = loadCategoryFilters();
function headers(extra) {
  return Object.assign({}, TOKEN ? { "X-Agents-Token": TOKEN } : {}, extra || {});
}
// Any 401 means the token is missing or wrong: say so once, at the top of the
// page, and keep saying it until a call succeeds again.
function setAuthNotice(message) {
  const box = $("#auth");
  if (!box) return;
  box.textContent = message || "";
  box.hidden = !message;
}
async function api(path, opts) {
  const res = await fetch(path, Object.assign({ headers: headers() }, opts || {}));
  if (!res.ok) {
    const err = new Error(path + " -> " + res.status);
    err.status = res.status;
    if (res.status === 401) setAuthNotice(AUTH_HELP);
    throw err;
  }
  setAuthNotice("");
  return res.json();
}
async function post(path, body) {
  const res = await fetch(path, {
    method: "POST",
    headers: headers({ "Content-Type": "application/json" }),
    body: JSON.stringify(body || {}),
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    const err = new Error(data.error || (path + " -> " + res.status));
    err.status = res.status;
    throw err;
  }
  return data;
}
const esc = (s) => String(s == null ? "" : s);
const HTML_ESCAPES = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
// Only for values interpolated into innerHTML; textContent needs no escaping.
const escHtml = (s) => esc(s).replace(/[&<>"']/g, (ch) => HTML_ESCAPES[ch]);
const num = (value, floor) => {
  const n = Number(value);
  return Number.isFinite(n) ? Math.max(floor, n) : floor;
};
// ---- left column workspace dock -----------------------------------------
// The columns layout is the only layout. Four named workspaces each own a
// panel set; the active workspace, order and per-workspace hidden map persist
// in localStorage. Send work is a workspace section like the rest: it has one
// home, a hide control and its own hidden flag. The following/detail panel is
// still constant chrome, so it is not a workspace member.
const PANELS = ["follow", "agents", "queue", "backlog", "active", "inbox",
                "outbox", "artifacts", "prs", "metrics", "history",
                "logs", "notes", "providers", "tools", "project-services", "routines"];
// Logs is a normal dock section, but no workspace opts into it by default: a
// browser that has never shown the logs panel keeps it in the Add Panel menu
// until the human brings it in.
// Notes is the same opt-in for an older layout: the panel is new, so a stored
// payload predating it leaves the panel out of every box (and therefore in the
// Add Panel menu) until the human adds it. A fresh browser seeds it on
// workspace 1 like any other default panel (`notesSeen`).
const COMPOSE = "compose";
const WORKSPACE_PANELS = PANELS.concat([COMPOSE]);
// History is a first-class dock section: same reorder arrows, same hide
// control, same Add Panel menu chip and hidden map as the observation panels.
const HISTORY_SECTION = "history";
const DOCK_KEY = "agents.dock.v1";
// Bumped when a persisted layout needs a one-time repair. Rev 2 drops hide
// flags recorded outside a panel's own workspace and clears the stale Outbox
// hide that made workspace 1 show no outbox entry. Rev 3 is the box-only
// layout: a panel paints only as a member of a container, an old payload with
// no containers is boxed once (every workspace gets one container holding its
// sections), and an entry with no container is simply not painted - its
// placement, order slot and hide stay stored so a header chip can drag it
// back. Rev 4 simplifies the drag model: containers swap places only (no
// insertion slots between boxes, no live preview and no size change) and a
// panel's only drag slots live inside a box; Rev 6 below supersedes that drag
// model. Rev 5 makes the header strips
// selectors, not drag-only sources: choosing a panel there reveals it inside a
// container on the active workspace. The reveal is the cue, so the chosen id
// is a session-only activation (`selected`) and is never stored in the payload
// or painted on a chip. Rev 6 is drag-to-insert: a container drag paints the
// end state under the pointer (live reflow) and the release inserts it next to
// the target instead of exchanging two boxes; no layout is boxed or re-seeded by newer
// passes, they only stamp the payload and record their own state. Rev 7 is the
// mobile selector: the <=900px gate lists every panel as its own swipe page,
// dissolves boxes (no chrome, no slides, no empty-box page) and keeps its
// selection in the mobile key, so the served markup/JS semantics changed while
// the dock payload kept its meaning. Rev 8 makes a container membership the
// Logs opt-in: a payload that stacks Logs without the saved `logsSeen` flag
// paints it (and a container's workspace wins over a stale placement), while
// the default seed no longer boxes a Logs nobody asked for. The pass is
// idempotent: a second load writes nothing new.
const DOCK_REV = 8;
// composeAt is where Send work sits in the combined sequence (0 = leftmost).
// It is kept out of `order` so the stored section order only lists panels.
// followWidth and every container's boxWidth are "flex" (share the row) or a
// fixed percentage capped at 50. There is no heights map: every dock panel is
// full height, so a stored payload cannot bring back half-height state.
const dock = { workspace: "w1", order: PANELS.slice(),
               rev: DOCK_REV,
               // loadDock() fills this from the stored partition (or the
               // defaults). Until then panelWorkspace() falls back to
               // DEFAULT_PLACEMENT, so rendering never sees an unplaced panel.
               placement: {},
               // logsSeen records that a layout payload existed after the logs
               // panel was introduced, so the default hide is applied once.
               logsSeen: false,
               // notesSeen is the same gate for the Notes panel: only a browser
               // that has never stored a payload (or one whose payload already
               // stacks Notes) seeds it into a box. An older payload keeps it
               // in the Add Panel menu as an opt-in.
               notesSeen: false,
               // projectServicesSeen is the same gate for the Project
               // services panel: only a browser with no stored payload (or
               // one that already stacks the panel) seeds it into a box. An
               // older payload keeps it in the Add Panel menu instead.
               projectServicesSeen: false,
               // toolsSeen is the same gate for the Tools inventory panel: it
               // is introduced hidden like Logs, so a fresh browser keeps it in
               // the Add Panel menu until a human adds it.
               toolsSeen: false,
               routinesSeen: false, // same opt-in gate for the Routines panel
               // selected is the panel id the header selectors last chose in
               // this page. It is an id, never a slot, and it is an activation
               // cue only: no chip stays marked and it is not persisted, so a
               // reload cannot paint a panel option as chosen. "" means none.
               selected: "",
               composeAt: 0,
               // followWidth is the same flex/30/40/50 width control Send
               // work uses.
               followWidth: "flex",
               // prTab remembers the active project tab per workspace: it is
               // part of the dock payload, so it survives reloads with the
               // rest of the layout.
               prTab: {},
               hidden: {}, hiddenWs: { w1: {}, w2: {}, w3: {}, w4: {} },
               // Layout containers. boxes lists every container (any number,
               // on any workspace), boxPlacement is its single home workspace,
               // boxParent maps a panel to the container it is stacked in, and
               // boxWidth holds the same flex/30/40/50 width choice the other
               // resizable sections use.
               // boxTitle holds a human rename per container (absent means
               // the default "Box N"; a present empty string is an explicit
               // blank title); boxAt is a box's slot in the dock
               // sequence, counted as the number of panels that precede it,
               // so a container can sit between or past plain panels.
               boxes: [], boxPlacement: {}, boxParent: {}, boxWidth: {},
               boxTitle: {}, boxAt: {} };
// --8<-- metrics:pure
// The metrics panel reads GET /api/metrics. Every field is optional: an older
// payload, a window with no runs, or a future ops-side "by task" block all map
// to the same view model instead of throwing. Provider input already includes
// cache read/write, so the headline total counts cached + non-cached input +
// output + reasoning: each token exactly once. Cache hit/miss stay separate.
const METRICS_WINDOWS = [1, 3, 7, 30, 90];
const METRICS_DEFAULT_DAYS = 7;
function metricsNumber(value) {
  const n = Number(value);
  return Number.isFinite(n) ? Math.max(0, n) : 0;
}
function metricsDays(value) {
  const n = Math.round(metricsNumber(value));
  return n >= 1 && n <= 365 ? n : METRICS_DEFAULT_DAYS;
}
function metricsDaysLabel(days) {
  return days + (days === 1 ? " day" : " days");
}
function formatTokens(value) {
  const n = Math.round(metricsNumber(value));
  if (n < 1000) return String(n);
  if (n < 1e6) return (n / 1000).toFixed(n < 1e4 ? 1 : 0).replace(/\.0$/, "") + "k";
  return (n / 1e6).toFixed(n < 1e7 ? 1 : 0).replace(/\.0$/, "") + "M";
}
// Server-computed USD, never re-priced here. Four decimals matches the
// "cost: est. USD $" line in `agentsctl metrics` for the same window.
function formatUsd(value) {
  return "$" + metricsNumber(value).toFixed(4);
}
function metricsShare(part, whole) {
  const total = metricsNumber(whole);
  return total ? Math.round(metricsNumber(part) / total * 100) : 0;
}
// Duration rollups arrive as {runs, p50_seconds, p90_seconds}, with nulls when
// the window has no timed run. Older payloads and bare number fields are
// accepted too, so the panel renders with or without the rollup block.
function metricsDurationStats(value) {
  if (value == null || value === "") return null;
  if (typeof value === "number" || typeof value === "string") {
    const seconds = metricsNumber(value);
    return { runs: 0, p50: seconds, p90: null, timed: seconds > 0 };
  }
  if (typeof value !== "object") return null;
  const runs = metricsNumber(value.runs);
  const p50Raw = value.p50_seconds != null ? value.p50_seconds : value.p50;
  const p90Raw = value.p90_seconds != null ? value.p90_seconds : value.p90;
  const p50 = p50Raw == null ? null : metricsNumber(p50Raw);
  const p90 = p90Raw == null ? null : metricsNumber(p90Raw);
  if (!runs && p50 == null && p90 == null) return null;
  return { runs, p50, p90, timed: p50 != null || p90 != null };
}
function formatDuration(value) {
  if (value == null) return "—";
  const seconds = metricsNumber(value);
  if (seconds < 1) return seconds ? "<1s" : "0s";
  if (seconds < 10) return seconds.toFixed(1) + "s";
  if (seconds < 60) return Math.round(seconds) + "s";
  const mins = Math.floor(seconds / 60), secs = Math.round(seconds % 60);
  if (mins < 60) return mins + "m " + secs + "s";
  return Math.floor(mins / 60) + "h " + (mins % 60) + "m";
}
function metricsDurationMeta(stats) {
  if (!stats || !stats.timed) return "";
  return "p50 " + formatDuration(stats.p50) + " · p90 " + formatDuration(stats.p90);
}
function metricsTokenRow(raw) {
  const t = (raw && raw.tokens) || {};
  const input = metricsNumber(t.input), output = metricsNumber(t.output);
  const cacheRead = metricsNumber(t.cache_read), cacheWrite = metricsNumber(t.cache_write);
  const reasoning = metricsNumber(t.reasoning);
  const cacheMiss = t.input_cache_miss != null
    ? metricsNumber(t.input_cache_miss)
    : Math.max(0, input - cacheRead - cacheWrite);
  const total = t.total != null ? metricsNumber(t.total) : input + output + reasoning;
  return { input, output, cacheRead, cacheWrite, reasoning, cacheMiss, total };
}
function metricsDailyRows(raw) {
  const rows = raw && Array.isArray(raw.daily) ? raw.daily : [];
  return rows.map((d) => {
    const input = metricsNumber(d && (d.input != null ? d.input : d.input_tokens));
    const output = metricsNumber(d && (d.output != null ? d.output : d.output_tokens));
    const cacheRead = metricsNumber(d && (d.cache_read != null ? d.cache_read : d.cacheRead));
    const cacheMiss = d && d.input_cache_miss != null
      ? metricsNumber(d.input_cache_miss) : Math.max(0, input - cacheRead);
    const total = d && d.total != null ? metricsNumber(d.total) : input + output;
    return { day: String((d && (d.day || d.date)) || ""), input, output, cacheRead,
             cacheMiss, total,
             estUsd: d && d.est_usd != null ? metricsNumber(d.est_usd) : null,
             estUsdOffPeak: metricsNumber(d && d.est_usd_off_peak),
             estUsdPeak: metricsNumber(d && d.est_usd_peak),
             peakRuns: metricsNumber(d && d.peak_runs),
             offPeakRuns: metricsNumber(d && d.off_peak_runs) };
  });
}
function metricsAgentRows(raw) {
  const rows = raw && Array.isArray(raw.agents) ? raw.agents : [];
  return rows.map((a) => {
    const input = metricsNumber(a && a.input_tokens);
    const output = metricsNumber(a && a.output_tokens);
    const cacheRead = metricsNumber(a && a.cache_read);
    const cacheMiss = a && a.input_cache_miss != null
      ? metricsNumber(a.input_cache_miss) : Math.max(0, input - cacheRead);
    const total = a && a.total != null ? metricsNumber(a.total) : input + output;
    return { name: String((a && (a.name || a.agent)) || "unknown"),
             input, output, cacheRead, cacheMiss, total,
             runs: metricsNumber(a && a.runs),
             duration: metricsDurationStats(a && (a.duration || a.duration_seconds || a.seconds)) };
  });
}
function metricsModelRows(raw) {
  const rows = raw && Array.isArray(raw.models) ? raw.models : [];
  return rows.map((m) => {
    const input = metricsNumber(m && m.input_tokens);
    const output = metricsNumber(m && m.output_tokens);
    const cacheRead = metricsNumber(m && m.cache_read);
    const cacheMiss = m && m.input_cache_miss != null
      ? metricsNumber(m.input_cache_miss) : Math.max(0, input - cacheRead);
    const total = m && m.total != null ? metricsNumber(m.total) : input + output;
    const model = String((m && m.model) || "unknown");
    const tier = String((m && m.tier) || "");
    return { model, tier, input, output, cacheRead, cacheMiss, total,
             runs: metricsNumber(m && m.runs) };
  });
}
// Ops owns per-project/per-task attribution; consume it when the payload
// carries the fields and render nothing when it does not. Flat token aliases
// keep older payloads working while the nested {tokens:{...}} shape lands.
function metricsFlatTokens(raw) {
  const t = (raw && raw.tokens) || raw || {};
  return {
    input: metricsNumber(t.input != null ? t.input : t.input_tokens),
    output: metricsNumber(t.output != null ? t.output : t.output_tokens),
    cacheRead: metricsNumber(t.cache_read != null ? t.cache_read : t.cacheRead),
    cacheMiss: t.input_cache_miss != null ? metricsNumber(t.input_cache_miss) : 0,
    total: t.total != null ? metricsNumber(t.total) : 0,
  };
}
function metricsProjectRows(raw) {
  const rows = raw && Array.isArray(raw.projects) ? raw.projects : [];
  return rows.map((p) => {
    const tokens = metricsFlatTokens(p);
    return { name: String((p && p.project) || "unassigned"),
             input: tokens.input, output: tokens.output, cacheRead: tokens.cacheRead,
             cacheMiss: tokens.cacheMiss,
             total: tokens.total || tokens.input + tokens.output,
             runs: metricsNumber(p && p.runs),
             completed: metricsNumber(p && p.completed),
             failed: metricsNumber(p && p.failed),
             tasks: metricsNumber(p && p.tasks),
             estUsd: p && p.est_usd != null ? metricsNumber(p.est_usd) : null,
             duration: metricsDurationStats(p && p.duration) };
  });
}
function metricsTaskRows(raw) {
  const rows = raw && (raw.tasks || raw.by_task || raw.task_metrics);
  if (!Array.isArray(rows)) return [];
  return rows.map((t) => {
    const tokens = metricsFlatTokens(t);
    const subject = String((t && (t.subject || t.name || t.task)) || "").trim();
    return { name: subject || String((t && (t.message_id || t.project)) || "unattributed task"),
             id: String((t && (t.message_id || t.id)) || ""),
             project: String((t && t.project) || ""),
             agent: String((t && t.agent) || ""),
             input: tokens.input, output: tokens.output, cacheRead: tokens.cacheRead,
             cacheMiss: tokens.cacheMiss,
             total: tokens.total || tokens.input + tokens.output,
             runs: metricsNumber(t && t.runs),
             completed: metricsNumber(t && t.completed),
             failed: metricsNumber(t && t.failed),
             duration: metricsDurationStats(t && t.duration) };
  }).sort((a, b) => b.total - a.total || a.name.localeCompare(b.name));
}
const METRICS_SORTS = {
  name: (a) => String(a.name || a.model || "").toLowerCase(),
  total: (a) => a.total, input: (a) => a.input, output: (a) => a.output,
  cacheRead: (a) => a.cacheRead, runs: (a) => a.runs,
};
function metricsSortRows(rows, key, dir) {
  const pick = METRICS_SORTS[key] || METRICS_SORTS.total;
  const sign = dir < 0 ? -1 : 1;
  return (Array.isArray(rows) ? rows.slice() : []).sort((a, b) => {
    const av = pick(a), bv = pick(b);
    if (typeof av === "string" || typeof bv === "string") {
      return String(av).localeCompare(String(bv)) * sign;
    }
    return (av - bv || String(a.name || a.model || "").localeCompare(
      String(b.name || b.model || ""))) * sign;
  });
}
function metricsFailures(raw) {
  const f = (raw && raw.failures) || {};
  const byClass = f.by_class && typeof f.by_class === "object" ? f.by_class : {};
  const entries = Object.keys(byClass).map((name) => [name, metricsNumber(byClass[name])])
    .sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]));
  const total = metricsNumber(f.total) || entries.reduce((sum, item) => sum + item[1], 0);
  return { total, entries };
}
// Window cost is the server's own summary block (same numbers as
// `agentsctl metrics`); absent on older payloads, which simply hides the tile.
function metricsCost(raw) {
  if (!raw || typeof raw !== "object" || raw.est_usd == null) return null;
  return { estUsd: metricsNumber(raw.est_usd),
           offPeak: metricsNumber(raw.est_usd_off_peak),
           peak: metricsNumber(raw.est_usd_peak),
           basis: String(raw.basis || "off_peak"),
           model: String(raw.model || "") };
}
// Active Agents control. Ops owns the cap and the scheduler; this panel only
// states and changes the absolute active-agent count. Contract: the metrics
// payload carries
//   low_power: { enabled, mode: "manual", agents, max_agents, cap: int,
//                engaged: bool, endpoint?: "/api/low-power" }
// `agents` (fallback cap) is an integer 0..max_agents where 0 means dispatch
// is effectively off; `max_agents` falls back to the legacy normal_cap so an
// older server still paints a working slider. No low_power block (or
// enabled:false) hides the group instead of painting a control whose writes
// would fail.
const LOW_POWER_ENDPOINT = "/api/low-power";
let lowPowerPending = false;
let lowPowerLoaded = false;
function lowPowerInt(value) {
  const n = Number(value);
  return Number.isFinite(n) ? Math.floor(n) : null;
}
function lowPowerModel(payload) {
  const data = payload && typeof payload === "object" ? payload : {};
  const cost = data.cost && typeof data.cost === "object" ? data.cost : {};
  const raw = data.low_power && typeof data.low_power === "object" ? data.low_power
    : (cost.low_power && typeof cost.low_power === "object" ? cost.low_power : null);
  if (!raw || raw.enabled !== true) return { supported: false, enabled: false };
  const maxRaw = lowPowerInt(raw.max_agents != null ? raw.max_agents : raw.normal_cap);
  if (maxRaw == null || maxRaw < 0) return { supported: false, enabled: false };
  const agentsRaw = lowPowerInt(
    raw.agents != null ? raw.agents : (raw.cap != null ? raw.cap : maxRaw));
  const agents = agentsRaw == null ? maxRaw : Math.max(0, Math.min(maxRaw, agentsRaw));
  const engaged = typeof raw.engaged === "boolean" ? raw.engaged : agents < maxRaw;
  return {
    supported: true,
    enabled: true,
    agents: agents,
    maxAgents: maxRaw,
    cap: agents,
    engaged: engaged,
    endpoint: String(raw.endpoint || LOW_POWER_ENDPOINT),
  };
}
function lowPowerNote(model) {
  if (!model || !model.supported) return "";
  if (model.enabled === false) return "disabled by configuration";
  const text = model.agents + " of " + model.maxAgents;
  return model.agents === 0 ? text + " · off" : text;
}
function renderLowPower(model) {
  const box = $("#low-power");
  if (!box) return;
  const on = !!(model && model.supported && model.enabled !== false);
  box.hidden = !on;
  state.lowPower = on ? model : null;
  if (!on) return;
  const slider = $("#low-power-slider");
  if (slider) {
    slider.min = "0";
    slider.max = String(model.maxAgents);
    slider.step = "1";
    slider.value = String(model.agents);
    slider.disabled = model.enabled === false;
    slider.setAttribute("aria-valuetext", lowPowerNote(model));
  }
  const note = $("#low-power-note");
  if (note) note.textContent = lowPowerNote(model);
}
async function setLowPowerAgents(agents) {
  const model = state.lowPower;
  const value = lowPowerInt(agents);
  if (!model || value == null || model.enabled === false) return;
  const clamped = Math.max(0, Math.min(model.maxAgents, value));
  if (clamped === model.agents) { renderLowPower(model); return; }
  // One write at a time: the range fires change on release, but a second
  // queued write would race the reload that repaints the slider.
  if (lowPowerPending) return;
  lowPowerPending = true;
  const note = $("#low-power-note");
  try {
    await post(model.endpoint, { agents: clamped });
  } catch (err) {
    // Fail soft: repaint the last known server state and say why.
    renderLowPower(model);
    if (note) note.textContent = "active agents update failed: " + (err.message || err);
    return;
  } finally {
    lowPowerPending = false;
  }
  await loadLowPower();
}
function wireLowPower() {
  const slider = $("#low-power-slider");
  if (!slider) return;
  slider.addEventListener("input", () => {
    const model = state.lowPower;
    const note = $("#low-power-note");
    if (!model || !note) return;
    const value = Math.max(0, Math.min(model.maxAgents, lowPowerInt(slider.value) || 0));
    note.textContent = lowPowerNote(Object.assign({}, model, {
      agents: value, cap: value, engaged: value < model.maxAgents,
    }));
  });
  slider.addEventListener("change", () => {
    setLowPowerAgents(slider.value);
  });
}
// The slider needs one small block, not the full metrics snapshot: GET
// /api/low-power returns the same low_power object the metrics payload embeds
// under cost.low_power (and {} when the feature is off).
async function loadLowPower() {
  lowPowerLoaded = true;
  let raw = null;
  try {
    raw = await api("/api/low-power");
  } catch (err) {
    raw = null;
  }
  renderLowPower(lowPowerModel(raw));
}
function ensureLowPowerLoaded() {
  if (!lowPowerLoaded) loadLowPower();
}
function metricsViewModel(raw) {
  const data = raw && typeof raw === "object" ? raw : {};
  const tokens = metricsTokenRow(data);
  const daily = metricsDailyRows(data);
  const series = metricsSeriesRows(data);
  const chart = metricsChartBuckets(series, daily);
  const agents = metricsAgentRows(data);
  const models = metricsModelRows(data);
  const projects = metricsProjectRows(data);
  const tasks = metricsTaskRows(data);
  const failures = metricsFailures(data);
  const segments = metricsPromptSegments(data);
  const byStatus = (data.runs && data.runs.by_status) || {};
  const rollups = data.durations && typeof data.durations === "object" ? data.durations : {};
  return {
    days: metricsDays(data.window_days), since: String(data.since || ""), tokens,
    cacheShare: metricsShare(tokens.cacheRead, tokens.total),
    runs: metricsNumber(data.runs && data.runs.total),
    duration: metricsDurationStats(rollups.overall),
    cost: metricsCost(data.cost),
    tasksTotal: Math.max(tasks.length, metricsNumber(data.tasks_total)),
    byStatus, failures, daily, series, chart, segments, agents, models, projects, tasks,
    warming: Boolean(data.warming),
    empty: !chart.length && !segments && !agents.length && !models.length &&
           !projects.length && !tasks.length && !tokens.total,
  };
}
// Each bar is one time bucket's own usage: a 1d window plots hours, 3d plots
// 4-hour buckets, and longer windows keep the daily buckets the API returns.
// Nothing here sums across buckets, so the chart cannot read as a running total.
const METRICS_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
                        "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
function metricsBucketSpec(days) {
  const d = metricsDays(days);
  if (d === 1) return { days: d, hours: 1, unit: "hour", axis: "hour" };
  if (d === 3) return { days: d, hours: 4, unit: "4 hours", axis: "dayhour" };
  return { days: d, hours: 24, unit: "day", axis: "day" };
}
function metricsChartTitle(days) {
  return "Tokens per " + metricsBucketSpec(days).unit + ", last " +
    metricsDaysLabel(metricsBucketSpec(days).days);
}
// Ops owns the bucket series: [{start, input, output, cache_read, runs}] with
// an ISO-8601 UTC start per bucket, ascending and gap-free. Accept the flat
// token aliases the rest of this panel tolerates; drop rows with no start
// rather than inventing a bucket position.
function metricsSeriesRows(raw) {
  const rows = raw && Array.isArray(raw.series) ? raw.series : [];
  return rows.map((s) => {
    const input = metricsNumber(s && (s.input != null ? s.input : s.input_tokens));
    const output = metricsNumber(s && (s.output != null ? s.output : s.output_tokens));
    const cacheRead = metricsNumber(s && (s.cache_read != null ? s.cache_read : s.cache_read_tokens));
    const cacheMiss = s && s.input_cache_miss != null
      ? metricsNumber(s.input_cache_miss) : Math.max(0, input - cacheRead);
    const total = s && s.total != null ? metricsNumber(s.total) : input + output;
    return { start: String((s && (s.start || s.bucket_start)) || ""), input, output,
             cacheRead, cacheMiss, runs: metricsNumber(s && s.runs), total,
             estUsd: s && s.est_usd != null ? metricsNumber(s.est_usd) : null,
             estUsdOffPeak: metricsNumber(s && s.est_usd_off_peak),
             estUsdPeak: metricsNumber(s && s.est_usd_peak),
             peakRuns: metricsNumber(s && s.peak_runs),
             offPeakRuns: metricsNumber(s && s.off_peak_runs) };
  }).filter((row) => row.start)
    .sort((a, b) => (a.start < b.start ? -1 : a.start > b.start ? 1 : 0));
}
// Fallback for a payload without `series` (older server): the daily rows stay
// one bar per calendar day, so the panel still renders instead of going blank.
function metricsDailyBuckets(rows) {
  return (Array.isArray(rows) ? rows : []).map((row) => {
    const day = String(row.day || "");
    // `day` is a calendar label, not an instant: read it as MBT midnight so
    // the fallback keeps the date the server reported.
    return { start: day ? day + "T00:00:00-05:00" : "", input: row.input, output: row.output,
             cacheRead: row.cacheRead, cacheMiss: row.cacheMiss,
             runs: row.runs || 0, total: row.total,
             estUsd: row.estUsd == null ? null : row.estUsd,
             estUsdOffPeak: row.estUsdOffPeak || 0, estUsdPeak: row.estUsdPeak || 0,
             peakRuns: row.peakRuns || 0, offPeakRuns: row.offPeakRuns || 0 };
  }).filter((row) => row.start);
}
function metricsChartBuckets(series, daily) {
  return series.length ? series : metricsDailyBuckets(daily);
}
// --8<-- mbt:pure
// Every human-facing instant on the page is Manitoba Standard Time: fixed
// UTC-5 with no DST (in force 2026-10-31; tzdata 2026e re-bases
// America/Winnipeg). fmtMBT shifts the instant and reads the shifted Date with
// getUTC*, so neither the host nor the browser zone can leak into a label;
// day/month rollover falls out of the Date arithmetic. Stored data and API
// payloads stay UTC. Styles: "clock" -> 22:30 MBT, "seconds" -> 22:30:05 MBT,
// "date" -> 11-19, "datetime" -> 11-19 22:30 MBT, "long" -> Nov 19, 2026 MBT.
const MBT_TZ_LABEL = "MBT";
const MBT_TZ_OFFSET_MS = -5 * 60 * 60 * 1000;
const MBT_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
                    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
function mbtPad2(n) { return (n < 10 ? "0" : "") + n; }
function mbtZoneDate(value) {
  const ms = value instanceof Date ? value.getTime()
    : (typeof value === "number" ? value : Date.parse(value));
  return Number.isFinite(ms) ? new Date(ms + MBT_TZ_OFFSET_MS) : null;
}
function fmtMBT(value, style) {
  const d = mbtZoneDate(value == null ? new Date() : value);
  if (!d) return "";
  const date = mbtPad2(d.getUTCMonth() + 1) + "-" + mbtPad2(d.getUTCDate());
  const clock = mbtPad2(d.getUTCHours()) + ":" + mbtPad2(d.getUTCMinutes());
  if (style === "date") return date;
  if (style === "datetime") return date + " " + clock + " " + MBT_TZ_LABEL;
  if (style === "seconds") {
    return clock + ":" + mbtPad2(d.getUTCSeconds()) + " " + MBT_TZ_LABEL;
  }
  if (style === "long") {
    return MBT_MONTHS[d.getUTCMonth()] + " " + d.getUTCDate() + ", " +
      d.getUTCFullYear() + " " + MBT_TZ_LABEL;
  }
  return clock + " " + MBT_TZ_LABEL;
}
// A boundary that still lands today in MBT stays clock-only ("until 09:00
// MBT"), because the date would only repeat the surrounding copy. A boundary
// on another MBT date keeps it, so Sunday evening's peak never reads as
// tonight on Friday: "peak from 11-29 20:00 MBT". No reference means no day
// comparison, which keeps single-argument callers clock-only.
function mbtBoundaryClock(when, reference) {
  if (reference == null) return fmtMBT(when, "clock");
  const at = mbtZoneDate(when);
  const ref = mbtZoneDate(reference);
  if (!at || !ref) return fmtMBT(when, "clock");
  const sameDay = ref.getUTCFullYear() === at.getUTCFullYear()
    && ref.getUTCMonth() === at.getUTCMonth()
    && ref.getUTCDate() === at.getUTCDate();
  return fmtMBT(when, sameDay ? "clock" : "datetime");
}
// --8<-- end mbt:pure
const METRICS_TZ_LABEL = MBT_TZ_LABEL;
const METRICS_TZ_OFFSET_MS = MBT_TZ_OFFSET_MS;
function metricsZoneDate(value) { return mbtZoneDate(value); }
function metricsZoneClock(value) {
  return fmtMBT(value == null ? new Date() : value, "seconds");
}
function metricsBucketParts(start) {
  const d = metricsZoneDate(start);
  if (!d) return null;
  return { month: METRICS_MONTHS[d.getUTCMonth()], day: d.getUTCDate(),
           hour: d.getUTCHours(), minute: d.getUTCMinutes() };
}
function metricsPad2(n) { return (n < 10 ? "0" : "") + n; }
function metricsMonthIndex(month) {
  const i = METRICS_MONTHS.indexOf(month);
  return i < 0 ? 0 : i + 1;
}
// A daily bucket start is a calendar key, not an instant: the API keys
// daily[] by the same UTC date, so a bar has to print the date of the row it
// plots ("11-21"), never that date shifted into MBT ("11-20"). Intraday
// buckets are instants and do print in MBT.
function metricsDayKey(value) {
  const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(String(value == null ? "" : value));
  return m ? m[2] + "-" + m[3] : "";
}
// Hour-only ticks for 1d, day+hour for 3d, day for weekly windows.
function metricsTickLabel(start, axis) {
  if (axis === "day") return metricsDayKey(start);
  const p = metricsBucketParts(start);
  if (!p) return "";
  if (axis === "hour") return metricsPad2(p.hour) + ":" + metricsPad2(p.minute);
  if (axis === "dayhour") {
    return metricsPad2(metricsMonthIndex(p.month)) + "-" + metricsPad2(p.day) + " " +
      metricsPad2(p.hour) + ":" + metricsPad2(p.minute);
  }
  return metricsDayKey(start);
}
// Seven daily labels fit a phone, so only wider windows thin to about six
// ticks; every bar still renders, only its label drops out.
function metricsTickStride(count) {
  const n = Math.max(0, Math.round(metricsNumber(count)));
  return n > 8 ? Math.ceil(n / 6) : 1;
}
function metricsChartTicks(buckets, axis) {
  const stride = metricsTickStride(buckets.length);
  return buckets.map((b, i) =>
    (i % stride === 0 ? metricsTickLabel(b.start, axis) : ""));
}
// Stacked bars: one bar per bucket, split into input/output/cache-read. All
// segments share the peak bucket's scale, and a zero bucket keeps zero height
// so the gap is visible rather than interpolated.
function metricsChartBars(buckets, width, height) {
  const w = metricsNumber(width) || 1, h = metricsNumber(height) || 1;
  const n = buckets.length;
  const max = buckets.reduce((m, b) => Math.max(m, metricsNumber(b.total)), 0);
  if (!n || !max) return { max: 0, slot: n ? w / n : 0, bars: [] };
  const slot = w / n;
  const barWidth = Math.max(1, slot * 0.62);
  // Input is inclusive of cache, so stack the cache-hit slice, the cache-miss
  // remainder and output: the three add up to the bucket total exactly once.
  const keys = [["cache", "cacheRead"], ["input", "cacheMiss"], ["output", "output"]];
  const bars = buckets.map((bucket, i) => {
    const x = i * slot + (slot - barWidth) / 2;
    let base = h;
    const segments = keys.map(([key, field]) => {
      const value = metricsNumber(bucket[field]);
      const segH = value / max * h;
      base -= segH;
      return { key, x, y: base, width: barWidth, height: segH, value };
    });
    return { index: i, start: bucket.start, total: metricsNumber(bucket.total), segments,
             estUsd: bucket.estUsd == null ? null : metricsNumber(bucket.estUsd),
             estUsdOffPeak: metricsNumber(bucket.estUsdOffPeak),
             estUsdPeak: metricsNumber(bucket.estUsdPeak),
             peakRuns: metricsNumber(bucket.peakRuns),
             offPeakRuns: metricsNumber(bucket.offPeakRuns) };
  });
  return { max, slot, bars };
}
function metricsChartPeak(buckets) {
  return (Array.isArray(buckets) ? buckets : [])
    .reduce((m, b) => Math.max(m, metricsNumber(b.total)), 0);
}
// Y-axis steps share the gridline fractions (top, middle, baseline) so a
// reader can read magnitude without hovering. Duplicate rendered labels are
// dropped, which keeps small peaks from printing "1 / 1 / 0".
function metricsChartYTicks(max) {
  const peak = metricsNumber(max);
  if (!peak) return [];
  const ticks = [];
  [[1, "first"], [0.5, ""], [0, "last"]].forEach(([frac, place]) => {
    const value = peak * frac;
    const label = formatTokens(value);
    if (ticks.some((t) => t.label === label)) return;
    ticks.push({ frac, value, label, place });
  });
  return ticks;
}
// The basis label follows the runs in this bucket: a bucket spanning both
// windows says "mixed" instead of implying one rate for all of it.
function metricsBucketBasis(bar) {
  const peak = metricsNumber(bar && bar.peakRuns);
  const off = metricsNumber(bar && bar.offPeakRuns);
  if (peak && off) return "mixed";
  return peak ? "peak" : "off-peak";
}
// What a bar calls itself: its own date; intraday buckets add the MBT label.
function metricsBarWhen(bar, axis) {
  const label = metricsTickLabel(bar && bar.start, axis);
  if (axis === "day") return label;
  return label + " " + METRICS_TZ_LABEL;
}
// Integer shares of the stacked slices. The rows are their own base, so they
// always add up to 100 even when the headline total also counts reasoning
// tokens (which have no slice): a reader can compare the split without doing
// arithmetic. Rounding lands on the largest slice, keeping the printed
// integers at exactly 100.
function metricsSharePercents(values) {
  const nums = values.map(metricsNumber);
  const base = nums.reduce((s, v) => s + v, 0);
  if (!base) return nums.map(() => 0);
  const rounded = nums.map((v) => Math.round(v / base * 100));
  const diff = 100 - rounded.reduce((s, n) => s + n, 0);
  const biggest = nums.indexOf(Math.max.apply(null, nums));
  if (biggest >= 0) rounded[biggest] += diff;
  return rounded;
}
// A slice too small to round to a whole percent must not claim "0%": it reads
// "<1%" instead, and only a genuinely zero slice is left out of the tooltip.
function metricsShareText(percent, value) {
  if (metricsNumber(value) > 0 && Math.round(metricsNumber(percent)) < 1) return "<1%";
  return Math.round(metricsNumber(percent)) + "%";
}
// Tooltip copy for one bar: its own total plus the stack breakdown. A
// zero-height bucket returns null so hover never reports a made-up value.
function metricsBarTooltip(bar, axis) {
  const total = metricsNumber(bar && bar.total);
  if (!total) return null;
  const when = metricsBarWhen(bar, axis);
  const labels = { input: "Input (cache miss)", output: "Output", cache: "Input (cache hit)" };
  const rows = (Array.isArray(bar.segments) ? bar.segments : [])
    .filter((seg) => metricsNumber(seg.value) > 0);
  const percents = metricsSharePercents(rows.map((seg) => metricsNumber(seg.value)));
  const segments = rows.map((seg, i) => {
    const value = metricsNumber(seg.value);
    const percentText = metricsShareText(percents[i], value);
    return { key: seg.key, label: labels[seg.key] || seg.key, value,
             percent: percents[i], percentText,
             text: formatTokens(value) + " tokens · " + percentText };
  });
  const info = { when, total, totalText: formatTokens(total) + " tokens", segments };
  // Cost is optional: an older payload without per-bucket USD simply omits
  // the line rather than the panel inventing a price.
  if (bar && bar.estUsd != null) {
    info.costText = "est. " + formatUsd(bar.estUsd) +
      " (" + metricsBucketBasis(bar) + " basis)";
  }
  return info;
}
// Anchor the tooltip inside the plot: the first and last third align to the
// nearest edge, the middle third centres on its bar, so it never clips.
function metricsTooltipAnchor(index, count) {
  const n = Math.max(1, Math.round(metricsNumber(count)));
  const i = Math.max(0, Math.round(metricsNumber(index)));
  if (i * 3 < n) return "start";
  if ((i + 1) * 3 > n * 2) return "end";
  return "mid";
}
function metricsTooltipAria(info, when) {
  if (!info) return when + ", no tokens";
  const parts = info.segments.map((seg) => seg.text + " " + seg.label.toLowerCase());
  return when + ", " + info.totalText + (parts.length ? " (" + parts.join(", ") + ")" : "") +
    (info.costText ? ", " + info.costText : "");
}
// --8<-- prompt-segments:pure
// Prompt segment bars (SI-161). /api/metrics context.segments carries the
// five prompt sections the CLI prints, each with its prompt bytes and the
// cache-read tokens allocated to it. A payload without `segments`, or one
// whose segments are all zero, yields no model so the panel omits the block.
const PROMPT_SEGMENT_KEYS = ["system", "agent_prompt", "history", "memory", "tool_results"];
const PROMPT_SEGMENT_LABELS = {
  system: "System", agent_prompt: "Agent prompt", history: "History",
  memory: "Memory", tool_results: "Tool results",
};
function metricsPromptSegments(raw) {
  const data = raw && typeof raw === "object" ? raw : {};
  const context = data.context && typeof data.context === "object" ? data.context : {};
  const segments = context.segments;
  if (!segments || typeof segments !== "object" || Array.isArray(segments)) return null;
  const rows = PROMPT_SEGMENT_KEYS.map((key) => {
    const item = segments[key] && typeof segments[key] === "object" ? segments[key] : {};
    return { key, label: PROMPT_SEGMENT_LABELS[key],
             bytes: metricsNumber(item.bytes),
             cacheRead: metricsNumber(item.cache_read) };
  });
  const totalBytes = rows.reduce((sum, row) => sum + row.bytes, 0);
  if (!totalBytes) return null;
  const totalCacheRead = rows.reduce((sum, row) => sum + row.cacheRead, 0);
  return {
    totalBytes, totalCacheRead,
    rows: rows.map((row) => ({
      key: row.key, label: row.label, bytes: row.bytes, cacheRead: row.cacheRead,
      widthPct: row.bytes / totalBytes * 100,
      cacheShare: metricsShare(row.cacheRead, totalCacheRead),
    })),
  };
}
function renderMetricsSegments(model) {
  const wrap = metricsBlock("Prompt segments");
  const list = metricsText("div", "m-segs");
  model.rows.forEach((row) => {
    const item = metricsText("div", "m-seg");
    item.dataset.segment = row.key;
    const head = metricsText("div", "m-seg-head");
    head.appendChild(metricsText("span", "m-seg-name", row.label));
    head.appendChild(metricsText("span", "dim",
      formatTokens(row.bytes) + " bytes · cache-read " +
      formatTokens(row.cacheRead) + " (" + row.cacheShare + "%)"));
    item.appendChild(head);
    const track = metricsText("div", "m-seg-track");
    track.setAttribute("aria-hidden", "true");
    const fill = metricsText("span", "m-seg-fill");
    fill.style.width = row.widthPct.toFixed(2) + "%";
    track.appendChild(fill);
    item.appendChild(track);
    list.appendChild(item);
  });
  wrap.appendChild(list);
  wrap.appendChild(metricsText("div", "m-chart-note",
    "Prompt total " + formatTokens(model.totalBytes) + " bytes · " +
    formatTokens(model.totalCacheRead) + " cache-read tokens across segments."));
  return wrap;
}
// --8<-- end prompt-segments:pure
// --8<-- end metrics:pure
// --8<-- dock-state:pure
// Workspaces are positional: 1, 2, 3, 4. There is no category and no fixed
// panel set, so any panel may live in any workspace. `placement` maps every
// panel to exactly one workspace, which is what guarantees a panel never
// renders on two workspaces at once. Send work is one of those panels, so the
// same map caps it at one workspace. The following/detail panel is constant
// chrome, so it is not a workspace member. Panels stay the same DOM nodes;
// switching only toggles .hidden-panel.
const WORKSPACES = ["w1", "w2", "w3", "w4"];
// Seed partition for a fresh browser: every panel gets exactly one home.
const DEFAULT_PLACEMENT = {
  follow: "w1",
  agents: "w4", queue: "w3", backlog: "w3", active: "w1", inbox: "w1",
  outbox: "w1", artifacts: "w2", prs: "w2", metrics: "w3",
  history: "w4",
  logs: "w1", notes: "w1", compose: "w1", providers: "w3",
  "project-services": "w3",
  "tools": "w4", routines: "w3",
};
// Pre-2026-11-22 payloads stored these overlapping category sets. Migration
// keeps the first workspace (1..4) that listed a panel, so the result is a
// partition and no panel is duplicated or lost.
const LEGACY_WORKSPACE_PANELS = {
  w1: ["inbox", "active"],
  w2: ["artifacts", "inbox"],
  w3: ["metrics", "queue", "backlog", "active"],
  w4: ["history", "agents", "active"],
};
const COMPOSE_MAX = 50;
const COMPOSE_WIDTHS = ["flex", 30, 40, 50];
function workspaceById(id) {
  return WORKSPACES.indexOf(id) >= 0 ? id : WORKSPACES[0];
}
function workspaceLabel(id) {
  return String(WORKSPACES.indexOf(workspaceById(id)) + 1);
}
// One home per panel. Unknown values are ignored and every panel is
// backfilled from the defaults, so a hand-edited payload cannot strand one.
function normalisePlacement(raw) {
  const out = {};
  const ids = WORKSPACE_PANELS.concat(
    typeof projectDashPanelIds === "function" ? projectDashPanelIds() : []);
  if (raw && typeof raw === "object") {
    // One key per panel: a payload cannot put the same panel on two
    // workspaces, and any non-workspace value falls back to the default.
    ids.forEach((id) => {
      if (WORKSPACES.indexOf(raw[id]) >= 0) out[id] = raw[id];
    });
  }
  ids.forEach((id) => {
    if (!out[id]) out[id] = DEFAULT_PLACEMENT[id] || WORKSPACES[0];
  });
  return out;
}
function legacyPlacement() {
  const out = {};
  WORKSPACES.forEach((ws) => {
    (LEGACY_WORKSPACE_PANELS[ws] || []).forEach((id) => {
      if (PANELS.indexOf(id) >= 0 && !out[id]) out[id] = ws;
    });
  });
  return normalisePlacement(out);
}
function panelWorkspace(id) {
  return (dock.placement && dock.placement[id]) || DEFAULT_PLACEMENT[id] || WORKSPACES[0];
}
// The panels assigned to one workspace, in the shared dock order.
function workspacePanels(wsId) {
  const ws = workspaceById(wsId);
  return dock.order.filter((id) => panelWorkspace(id) === ws);
}
// Same set plus Send work, in the combined order, for the workspace caption.
function workspaceSections(wsId) {
  const ws = workspaceById(wsId);
  return dockOrder().filter((id) => panelWorkspace(id) === ws);
}
function workspaceStep(index, key, count) {
  if (key === "ArrowRight" || key === "ArrowDown") return (index + 1) % count;
  if (key === "ArrowLeft" || key === "ArrowUp") return (index - 1 + count) % count;
  if (key === "Home") return 0;
  if (key === "End") return count - 1;
  return index;
}
function normaliseHidden(raw) {
  const out = {};
  const ids = WORKSPACE_PANELS.concat(
    typeof projectDashPanelIds === "function" ? projectDashPanelIds() : []);
  if (raw && typeof raw === "object") {
    ids.forEach((id) => { if (raw[id] === true) out[id] = true; });
  }
  return out;
}
// A stored width can predate the 50% cap or be outside the offered set; clamp
// it so a hand-edited localStorage value can never widen the composer.
function composeWidthValue(value) {
  if (value === "flex" || value === null || value === undefined || value === "") return "flex";
  const n = Number(value);
  if (!Number.isFinite(n) || n <= 0) return "flex";
  return Math.min(COMPOSE_MAX, Math.max(1, Math.round(n)));
}
function composeWidthCss(value) {
  const width = composeWidthValue(value);
  return width === "flex" ? "flex" : width + "%";
}
// ---- following panel: human-friendly live run activity -------------------
// Tool calls are rendered as plain-language action rows (start + matching
// completion on the same row) with full arguments/output behind an explicit
// expand toggle. The progress header summarizes the run (agent, status,
// elapsed, completed tool calls, current/last action) and updates live.
// Pure helpers are DOM-free so node tests can exercise them directly.
// --8<-- follow-activity:pure
const FOLLOW_SUMMARY_MAX = 120;
const FOLLOW_COMMAND_MAX = 96;
const FOLLOW_TEST_COMMAND_RE = /(?:^|[\s;&|])(?:pytest|py\.test|(?:python\d*|py)\s+-m\s+(?:unittest|pytest)|npm\s+(?:run\s+)?test|yarn\s+(?:run\s+)?test|pnpm\s+(?:run\s+)?test|npx\s+(?:jest|vitest|mocha)|jest|vitest|mocha|cargo\s+test|go\s+test|dotnet\s+test|mvn\s+test|gradle\s+test|rspec|phpunit|bats|\.\/[^\s]*test[^\s]*)\b/i;
function followCollapseSpace(value) {
  return String(value == null ? "" : value).replace(/\s+/g, " ").trim();
}
function middleEllipsis(value, maxLen) {
  const text = followCollapseSpace(value);
  const limit = Math.max(8, Math.floor(Number(maxLen) || FOLLOW_SUMMARY_MAX));
  if (text.length <= limit) return text;
  const room = limit - 1;
  const headLen = Math.ceil(room * 0.6);
  const tailLen = room - headLen;
  return text.slice(0, headLen) + "…" + text.slice(text.length - tailLen);
}
const FOLLOW_SUBJECT_MAX = 200;
function followSubjectText(value) {
  const text = followCollapseSpace(value);
  if (!text) return "";
  return text.length > FOLLOW_SUBJECT_MAX ? middleEllipsis(text, FOLLOW_SUBJECT_MAX) : text;
}
function followTurnLimitValue(value) {
  const n = followCountValue(value);
  return n !== null && n > 0 ? n : null;
}
// --8<-- turn-tile:pure
// Continuous turn-budget ramp: green at 0%, yellow by 50%, orange by 75%,
// red from 90% on. One piecewise-linear RGB colour drives the border, text,
// tint and bottom-up fill together so the tile never steps at a threshold.
const FOLLOW_TURN_RAMP = [
  [0, [63, 185, 80]],
  [0.5, [227, 179, 65]],
  [0.75, [240, 136, 62]],
  [0.9, [248, 81, 73]],
];
function followTurnRampRgb(ratio) {
  const r = Number(ratio);
  if (!Number.isFinite(r) || r <= 0) return FOLLOW_TURN_RAMP[0][1].slice();
  const last = FOLLOW_TURN_RAMP[FOLLOW_TURN_RAMP.length - 1];
  if (r >= last[0]) return last[1].slice();
  for (let i = 1; i < FOLLOW_TURN_RAMP.length; i++) {
    const hi = FOLLOW_TURN_RAMP[i][0];
    if (r <= hi) {
      const lo = FOLLOW_TURN_RAMP[i - 1][0];
      const loColor = FOLLOW_TURN_RAMP[i - 1][1];
      const hiColor = FOLLOW_TURN_RAMP[i][1];
      const t = hi > lo ? (r - lo) / (hi - lo) : 1;
      return [0, 1, 2].map((k) => Math.round(loColor[k] + (hiColor[k] - loColor[k]) * t));
    }
  }
  return last[1].slice();
}
function followTurnRampColor(ratio) {
  const rgb = followTurnRampRgb(ratio);
  return "rgb(" + rgb[0] + ", " + rgb[1] + ", " + rgb[2] + ")";
}
function followTurnTileCount(value) {
  if (value === null || value === undefined || value === "") return null;
  const n = Number(value);
  if (!Number.isFinite(n) || n < 0) return null;
  return Math.floor(n);
}
function followTurnTileLimit(value) {
  const n = followTurnTileCount(value);
  return n !== null && n > 0 ? n : null;
}
// Shared tile model for every live run surface (Following header, Active rows,
// Queue rows): main turn count, configured limit, proportional fill and the
// continuous colour. "neutral" when no limit is configured.
function followTurnTileModel(info) {
  const data = info && typeof info === "object" ? info : {};
  const turnNumber = followTurnTileCount(
    data.turns !== undefined ? data.turns : data.turn);
  const turnLimit = followTurnTileLimit(
    data.turn_limit !== undefined ? data.turn_limit : data.turnLimit);
  const turnUsed = turnNumber === null ? 0 : turnNumber;
  const turnRatio = turnLimit ? turnUsed / turnLimit : 0;
  const hasTurns = turnNumber !== null;
  const turnColor = !turnLimit ? "neutral" : followTurnRampColor(turnRatio);
  const turnFillPct = turnLimit
    ? Math.max(0, Math.min(100, Math.round(turnRatio * 100))) : null;
  const turnTooltip = !hasTurns ? "" : (turnLimit
    ? turnUsed + "/" + turnLimit + " turns"
    : turnUsed + " turn" + (turnUsed === 1 ? "" : "s"));
  const turnAria = !hasTurns ? "" : "Turn " + turnUsed +
    (turnLimit ? " of " + turnLimit : "");
  return {
    turnText: hasTurns ? String(turnUsed) : "",
    turnUsed: hasTurns ? turnUsed : null,
    turnLimit: turnLimit,
    turnRatio: turnRatio,
    turnFillPct: turnFillPct,
    turnColor: turnColor,
    turnTooltip: turnTooltip,
    turnAria: turnAria,
  };
}
// --8<-- end turn-tile:pure
// The active row matching the followed run is the live source of its task
// subject and configured turn limit; only the followed run's own row is used.
function followActiveRow(overview, runId) {
  const id = String(runId == null ? "" : runId);
  if (!id || !overview || typeof overview !== "object") return null;
  const active = Array.isArray(overview.active) ? overview.active : [];
  for (let i = 0; i < active.length; i++) {
    const row = active[i];
    if (row && typeof row === "object" && String(row.run_id || row.id || "") === id) return row;
  }
  return null;
}
function followActiveSubject(overview, runId) {
  const row = followActiveRow(overview, runId);
  return row ? followSubjectText(row.subject) : "";
}
function followActiveLimit(overview, runId) {
  const row = followActiveRow(overview, runId);
  return row ? followTurnLimitValue(row.turn_limit !== undefined ? row.turn_limit : row.turnLimit) : null;
}
function followTimestampMs(value) {
  if (value == null || value === "") return 0;
  const parsed = Date.parse(String(value));
  if (Number.isFinite(parsed)) return parsed;
  const num = Number(value);
  return Number.isFinite(num) && num > 0 ? num : 0;
}
function formatElapsedSeconds(value) {
  const total = Math.max(0, Math.floor(Number(value) || 0));
  if (total < 60) return total + "s";
  const minutes = Math.floor(total / 60);
  const seconds = total % 60;
  if (minutes < 60) return minutes + "m " + (seconds < 10 ? "0" : "") + seconds + "s";
  const hours = Math.floor(minutes / 60);
  const mins = minutes % 60;
  return hours + "h " + (mins < 10 ? "0" : "") + mins + "m";
}
function followElapsedSeconds(startMs, endMs, nowMs) {
  const start = Number(startMs);
  if (!Number.isFinite(start) || start <= 0) return 0;
  const ended = Number(endMs);
  const now = Number(nowMs);
  const end = Number.isFinite(ended) && ended > 0 ? ended
    : (Number.isFinite(now) && now > 0 ? now : Date.now());
  return Math.max(0, Math.floor((end - start) / 1000));
}
function followArgsObject(data) {
  if (!data || typeof data !== "object") return {};
  let args = data.arguments;
  if (args === undefined || args === null) args = data.rawInput;
  if (args === undefined || args === null) args = data.raw_input;
  if (args === undefined || args === null) return {};
  if (typeof args === "string") {
    const text = args.trim();
    if (text && (text[0] === "{" || text[0] === "[")) {
      try { return JSON.parse(text); } catch (e) { return args; }
    }
    return args;
  }
  return args;
}
function followArgsText(args) {
  if (args === undefined || args === null) return "";
  if (typeof args === "string") {
    const text = args.trim();
    return text && text !== "{}" && text !== "[]" ? args : "";
  }
  if (Array.isArray(args) && !args.length) return "";
  if (typeof args === "object" && !Object.keys(args).length) return "";
  try { return JSON.stringify(args, null, 2); } catch (e) { return String(args); }
}
function followToolName(data) {
  const obj = data && typeof data === "object" ? data : {};
  const name = obj.toolName || obj.name || obj.tool || "";
  return followCollapseSpace(name);
}
function followFirstValue(args, keys) {
  if (!args || typeof args !== "object" || Array.isArray(args)) return "";
  for (let i = 0; i < keys.length; i++) {
    const value = args[keys[i]];
    if (Array.isArray(value) && value.length) {
      const joined = value.map((v) => String(v == null ? "" : v)).join(" ").trim();
      if (joined) return followCollapseSpace(joined);
    } else if (typeof value === "string" && value.trim()) {
      return followCollapseSpace(value);
    } else if (typeof value === "number" && Number.isFinite(value)) {
      return String(value);
    }
  }
  return "";
}
function followPatchTextTarget(text) {
  const raw = String(text || "");
  const patterns = [
    /^\*\*\* (?:Update|Add|Delete) File: (.+)$/m,
    /^\+\+\+ b\/(.+)$/m,
    /^diff --git a\/.+ b\/(.+)$/m,
  ];
  for (let i = 0; i < patterns.length; i++) {
    const match = patterns[i].exec(raw);
    if (match && match[1]) return followCollapseSpace(match[1]);
  }
  return "";
}
function followPatchTarget(args) {
  if (!args || typeof args !== "object") return "";
  if (Array.isArray(args.changes)) {
    for (let i = 0; i < args.changes.length; i++) {
      const change = args.changes[i];
      if (typeof change === "string") {
        const found = followPatchTextTarget(change);
        if (found) return found;
      } else if (change && typeof change === "object") {
        const path = followFirstValue(change, ["path", "file", "file_path", "filePath", "filename"]);
        if (path) return path;
      }
    }
  }
  const keys = ["patch", "diff", "input", "text", "content"];
  for (let i = 0; i < keys.length; i++) {
    const raw = args[keys[i]];
    if (typeof raw === "string" && raw.trim()) {
      const target = followPatchTextTarget(raw);
      if (target) return target;
    }
  }
  return "";
}
function followCommandText(args) {
  if (typeof args === "string") return followCollapseSpace(args);
  if (!args || typeof args !== "object") return "";
  let command = args.command;
  if (command === undefined || command === null) command = args.cmd;
  if (command === undefined || command === null) command = args.script;
  if (command === undefined || command === null) command = args.argv;
  if (Array.isArray(command)) command = command.map((v) => String(v == null ? "" : v)).join(" ");
  return followCollapseSpace(command);
}
function describeToolCall(toolName, args) {
  const collapsedTool = followCollapseSpace(toolName);
  const rawTool = collapsedTool || "tool";
  const norm = rawTool.toLowerCase().replace(/[\s./-]+/g, "_");
  const argsObject = args && typeof args === "object" && !Array.isArray(args) ? args : {};
  const agentTarget = followFirstValue(argsObject,
    ["agent_id", "agentId", "agent_name", "agentName", "agent", "subagent", "name", "id"]);
  const path = followFirstValue(argsObject, ["path", "file_path", "filePath", "file", "filename",
    "target", "target_file", "notebook_path"]);
  const pattern = followFirstValue(argsObject, ["pattern", "query", "regex", "q", "search", "expression"]);
  const command = followCommandText(args);
  const url = followFirstValue(argsObject, ["url", "uri", "href"]);
  const query = followFirstValue(argsObject, ["query", "q", "prompt", "text"]);
  let kind = "other";
  let action = "";
  if (/^(bash|shell|run_command|run_shell|execute|exec|command|command_execution|terminal|sh|zsh|powershell)$/.test(norm)) {
    kind = "shell";
    if (command) {
      const shown = middleEllipsis(command, FOLLOW_COMMAND_MAX);
      action = FOLLOW_TEST_COMMAND_RE.test(command)
        ? "Running tests: " + shown : "Running command: " + shown;
    } else {
      action = "Running command";
    }
  } else if (/^(view|read|read_file|readfile|cat|open|open_file|get_file|get_file_contents|file_read|notebook_read)$/.test(norm)) {
    kind = "read";
    action = path ? "Reading file " + path : "Reading file";
  } else if (/^(edit|edit_file|str_replace|str_replace_editor|replace|replace_in_file|apply_patch|patch|file_change)$/.test(norm)) {
    kind = "edit";
    const target = path || followPatchTarget(argsObject);
    action = target ? "Editing " + target : "Editing file";
  } else if (/^(create|create_file|new_file)$/.test(norm)) {
    kind = "edit";
    action = path ? "Creating " + path : "Creating file";
  } else if (/^(write|write_file|save|save_file|insert)$/.test(norm)) {
    kind = "edit";
    action = path ? "Writing " + path : "Writing file";
  } else if (/^(grep|rg|ripgrep|search|search_files|code_search|search_code|text_search|find_in_files)$/.test(norm)) {
    kind = "search";
    action = pattern ? "Searching for " + pattern : (path ? "Searching in " + path : "Searching files");
  } else if (/^(glob|find|list_files|list_dir|ls|directory_tree|find_files)$/.test(norm)) {
    kind = "search";
    const globPattern = followFirstValue(argsObject, ["pattern", "glob", "include", "files"]);
    action = globPattern ? "Searching files matching " + globPattern : "Listing files";
  } else if (/^(web_search|search_web|bing_search|google_search)$/.test(norm)) {
    kind = "search";
    action = query ? "Searching the web for " + query : "Searching the web";
  } else if (/^(web_fetch|fetch|fetch_url|http_get|open_url|read_url)$/.test(norm)) {
    kind = "read";
    action = url ? "Fetching " + url : "Fetching URL";
  } else if (/^(list_bash|list_shells|list_sessions)$/.test(norm)) {
    kind = "shell";
    action = "Listing bash sessions";
  } else if (/^(task|agent|subagent|spawn_agent|delegate|run_agent)$/.test(norm)) {
    kind = "task";
    const delegate = followFirstValue(argsObject, ["agent_type", "agentType", "agent", "agent_name", "name", "subagent"]);
    const description = followFirstValue(argsObject, ["description", "title", "prompt"]);
    action = delegate ? "Delegating to " + delegate : "Delegating task";
    if (description) action += ": " + description;
  } else if (/^(read_agent|agent_read|get_agent|agent_status)$/.test(norm)) {
    kind = "task";
    action = agentTarget ? "Reading agent " + agentTarget : "Reading agent";
  } else if (/^(write_agent|send_agent|message_agent|agent_message)$/.test(norm)) {
    kind = "task";
    const sent = followFirstValue(argsObject, ["subject", "title", "message", "prompt", "text"]);
    action = agentTarget ? "Sending message to agent " + agentTarget : "Sending message to agent";
    if (sent) action += ": " + sent;
  } else if (/^(wait|wait_for|await)$/.test(norm)) {
    kind = "task";
    const waiting = agentTarget || followFirstValue(argsObject,
      ["task_id", "taskId", "session_id", "sessionId", "shell_id", "shellId", "command"]);
    action = waiting ? "Waiting for " + waiting : "Waiting";
  } else if (/^(skill|load_skill|use_skill|skill_load)$/.test(norm)) {
    kind = "skill";
    const skill = followFirstValue(argsObject, ["name", "skill", "skill_name", "id"]);
    action = skill ? "Loading skill " + skill : "Loading skill";
  } else {
    const target = path || pattern || command || url || query;
    if (!collapsedTool) action = target ? "Tool call: " + target : "Tool call";
    else action = target ? "Using " + rawTool + ": " + target : "Using " + rawTool;
  }
  const full = followCollapseSpace(action);
  return {
    tool: rawTool,
    kind: kind,
    action: full,
    summary: middleEllipsis(full, FOLLOW_SUMMARY_MAX),
    command: command,
  };
}
function followTextValue(value) {
  if (value === undefined || value === null) return "";
  if (typeof value === "string") return value;
  if (Array.isArray(value)) {
    return value.map((item) => followTextValue(item)).filter((text) => text).join("\n");
  }
  if (typeof value === "object") {
    const keys = ["content", "detailedContent", "text", "output", "stdout", "stderr", "message"];
    for (let i = 0; i < keys.length; i++) {
      if (value[keys[i]] !== undefined) {
        const text = followTextValue(value[keys[i]]);
        if (text) return text;
      }
    }
    try { return JSON.stringify(value, null, 2); } catch (e) { return String(value); }
  }
  return String(value);
}
function followErrorText(data) {
  if (!data || typeof data !== "object" || !data.error) return "";
  const err = data.error;
  if (typeof err === "string") return followCollapseSpace(err);
  if (typeof err === "object") {
    const code = err.code != null ? String(err.code) : "";
    const message = err.message != null ? String(err.message) : "";
    return followCollapseSpace([code, message].filter((part) => part.trim()).join(": "));
  }
  return followCollapseSpace(err);
}
function followResultText(data) {
  if (!data || typeof data !== "object") return "";
  let text = "";
  if (data.result !== undefined && data.result !== null) text = followTextValue(data.result);
  if (!text && data.output !== undefined) text = followTextValue(data.output);
  if (!text && data.message !== undefined) text = followTextValue(data.message);
  const err = followErrorText(data);
  if (err && text.indexOf(err) === -1) text = text ? err + "\n" + text : err;
  return String(text || "").trim();
}
function collapseToolOutput(text) {
  const raw = String(text == null ? "" : text).replace(/\r\n?/g, "\n");
  const rawLines = raw.split("\n");
  let start = 0;
  let end = rawLines.length;
  while (start < end && !rawLines[start].trim()) start++;
  while (end > start && !rawLines[end - 1].trim()) end--;
  const lines = rawLines.slice(start, end);
  if (!lines.length) return { preview: "", extra: 0, total: 0 };
  let firstIndex = 0;
  for (let i = 0; i < lines.length; i++) {
    if (/[A-Za-z0-9]/.test(lines[i])) { firstIndex = i; break; }
  }
  return {
    preview: middleEllipsis(lines[firstIndex], FOLLOW_SUMMARY_MAX),
    extra: Math.max(0, lines.length - 1),
    total: lines.length,
  };
}
const FOLLOW_STATUS_META = {
  queued: { label: "queued", cls: "queued" },
  pending: { label: "queued", cls: "queued" },
  starting: { label: "starting", cls: "running" },
  running: { label: "running", cls: "running" },
  completed: { label: "completed", cls: "completed" },
  done: { label: "completed", cls: "completed" },
  failed: { label: "failed", cls: "failed" },
  error: { label: "failed", cls: "failed" },
  cancelled: { label: "cancelled", cls: "cancelled" },
  canceled: { label: "cancelled", cls: "cancelled" },
  ended: { label: "ended", cls: "ended" },
  restarted: { label: "restarted", cls: "restarted" },
};
function followStatusInfo(status) {
  const key = String(status == null ? "" : status).trim().toLowerCase();
  if (FOLLOW_STATUS_META[key]) return FOLLOW_STATUS_META[key];
  return { label: followCollapseSpace(key || "unknown"), cls: "" };
}
function followEventSubagentKey(ev) {
  if (!ev || typeof ev !== "object") return "";
  const d = ev.data && typeof ev.data === "object" ? ev.data : {};
  const type = String(ev.type || "");
  const values = [ev.agentId, ev.subagent, d.agentId];
  for (let i = 0; i < values.length; i++) {
    const key = followCollapseSpace(values[i]);
    if (key) return key;
  }
  const parent = followCollapseSpace(d.parentToolCallId || d.parent_tool_call_id);
  if (parent) return "parent:" + parent;
  if (/^subagent\.(started|completed|failed|cancelled|stopped)$/.test(type)) {
    const call = followCollapseSpace(d.toolCallId || d.tool_call_id);
    return call ? "call:" + call : "subagent";
  }
  return "";
}
function followEventIsSubagent(ev) {
  return !!followEventSubagentKey(ev);
}
function followTurnBudgetNotice(ev) {
  if (!ev || typeof ev !== "object") return false;
  const type = String(ev.type || "");
  const d = ev.data && typeof ev.data === "object" ? ev.data : {};
  if (d.turn_budget && typeof d.turn_budget === "object") return true;
  if (type === "session.warning") return /turn budget/i.test(String(d.message || ""));
  if (type === "session.steer") return String(d.kind || d.actor || "") === "turn_budget";
  if (type === "notice" || type === "run.notice" || type === "session.notice") {
    return String(d.kind || d.notice_kind || d.stop_cause || "") === "turn_budget" ||
      /turn budget (?:reached|exceeded)/i.test(String(d.message || d.text || ""));
  }
  return false;
}
function followTerminalStatus(status) {
  const raw = String(status == null ? "" : status).trim().toLowerCase();
  if (!raw) return false;
  if (["failed", "completed", "cancelled", "canceled", "ended", "done", "error", "stopped", "restarted"].indexOf(raw) >= 0) return true;
  const cls = followStatusInfo(raw).cls;
  return cls === "completed" || cls === "failed" || cls === "cancelled" || cls === "ended" || cls === "restarted";
}
function followTelemetryInit() {
  return {
    turnId: "",
    turnSeed: 0,
    turnStarts: 0,
    turns: null,
    turnLimit: null,
    subagentTurns: 0,
    totalTokens: null,
    lastCallTokens: null,
    lastCallInputTokens: null,
    lastCallOutputTokens: null,
    contextTokens: null,
    requests: 0,
    nanoAiu: null,
    premiumRequests: null,
  };
}
function followCountValue(value) {
  if (value === null || value === undefined || value === "") return null;
  const n = Number(value);
  if (!Number.isFinite(n) || n < 0) return null;
  return Math.floor(n);
}
function followDurationValue(value) {
  if (value === null || value === undefined || value === "" ||
      typeof value === "boolean") return null;
  const n = Number(value);
  if (!Number.isFinite(n) || n < 0) return null;
  return n;
}
// Server durations arrive in milliseconds; keep sub-second tool calls precise
// and switch to minute/hour labels for long phases.
function followFormatMs(value) {
  const ms = followDurationValue(value);
  if (ms === null) return "";
  if (ms < 1000) {
    const rounded = Math.round(ms);
    if (rounded < 1000) return rounded + "ms";
  }
  const seconds = ms / 1000;
  if (seconds < 60) {
    const text = seconds < 10 ? seconds.toFixed(1) : String(Math.round(seconds));
    return text.replace(/\.0$/, "") + "s";
  }
  const mins = Math.floor(seconds / 60);
  const secs = Math.round(seconds % 60);
  if (mins < 60) return mins + "m " + String(secs).padStart(2, "0") + "s";
  return Math.floor(mins / 60) + "h " + String(mins % 60).padStart(2, "0") + "m";
}
// Compact bar labels keep whole-minute/hour durations short ("5m" not "5m 00s").
function followBarTime(value) {
  return followFormatMs(value).replace(/(\d+m) 00s$/, "$1")
    .replace(/(\d+h) 00m$/, "$1");
}
function followTimingInit() {
  return {
    enabled: false,
    durationMs: null,
    modelWaitMs: null,
    toolMs: null,
    phases: {
      promptAssemblyMs: null,
      modelWaitMs: null,
      toolExecutionMs: null,
      verifyMs: null,
      settleMs: null,
    },
    turns: [],
  };
}
// Server run timing (PR #1648): phase durations, model/API wait, tool time and
// per-turn rollups. Missing fields keep the previous value; a disabled or
// empty snapshot is a no-op so older payloads render nothing extra.
function followTimingSnapshot(prev, raw) {
  const base = followTimingInit();
  if (prev && typeof prev === "object") {
    base.enabled = Boolean(prev.enabled);
    base.durationMs = followDurationValue(prev.durationMs);
    base.modelWaitMs = followDurationValue(prev.modelWaitMs);
    base.toolMs = followDurationValue(prev.toolMs);
    base.phases = Object.assign(base.phases, prev.phases || {});
    base.turns = Array.isArray(prev.turns) ? prev.turns.slice() : [];
  }
  if (!raw || typeof raw !== "object") return base;
  if (raw.enabled === false) return followTimingInit();
  let touched = false;
  const duration = followDurationValue(raw.duration_ms);
  if (duration !== null) { base.durationMs = duration; touched = true; }
  const phasesRaw = raw.phases && typeof raw.phases === "object" ? raw.phases : null;
  const phaseField = (group) => {
    if (!phasesRaw) return null;
    const block = phasesRaw[group];
    return block && typeof block === "object"
      ? followDurationValue(block.duration_ms) : null;
  };
  const directModel = followDurationValue(raw.model_wait_ms);
  const modelWait = directModel !== null ? directModel : phaseField("model_wait");
  if (modelWait !== null) { base.modelWaitMs = modelWait; touched = true; }
  const directTool = followDurationValue(raw.tool_ms);
  const toolMs = directTool !== null ? directTool : phaseField("tool_execution");
  if (toolMs !== null) { base.toolMs = toolMs; touched = true; }
  const phaseMap = {
    promptAssemblyMs: "prompt_assembly",
    modelWaitMs: "model_wait",
    toolExecutionMs: "tool_execution",
    verifyMs: "verify",
    settleMs: "settle",
  };
  Object.keys(phaseMap).forEach((key) => {
    const value = phaseField(phaseMap[key]);
    if (value !== null) { base.phases[key] = value; touched = true; }
  });
  if (Array.isArray(raw.turns)) {
    const turns = [];
    raw.turns.forEach((entry) => {
      if (!entry || typeof entry !== "object") return;
      const turnId = entry.turn_id == null ? "" : followCollapseSpace(entry.turn_id);
      if (!turnId) return;
      turns.push({
        turnId: turnId,
        durationMs: followDurationValue(entry.duration_ms),
        modelWaitMs: followDurationValue(entry.model_wait_ms),
        modelCalls: followCountValue(entry.model_calls),
        toolMs: followDurationValue(entry.tool_ms),
        toolCalls: followCountValue(entry.tool_calls),
      });
    });
    base.turns = turns.slice(-500);
    touched = true;
  }
  if (touched) base.enabled = true;
  return base;
}
// The current turn's server rollup: match the live turn id first, then the
// turn count the server reported. Never invents a turn that is absent.
function followTurnTiming(timing, telemetry) {
  const state = timing && typeof timing === "object" ? timing : {};
  const turns = Array.isArray(state.turns) ? state.turns : [];
  if (!turns.length) return null;
  const rawId = followCollapseSpace(telemetry && telemetry.turnId);
  let entry = rawId ? turns.find((item) => item && item.turnId === rawId) : null;
  if (!entry) {
    const current = followTurnNumber(telemetry);
    const seed = followCountValue(telemetry && telemetry.turnSeed) || 0;
    if (current !== null && current > seed) {
      const expected = String(current - seed - 1);
      entry = turns.find((item) => item && item.turnId === expected) || null;
    }
  }
  return entry || null;
}
function followTurnTimingParts(turn) {
  const bits = [];
  if (!turn || typeof turn !== "object") return bits;
  const apiWait = followDurationValue(turn.modelWaitMs);
  if (apiWait !== null) bits.push("api wait " + followFormatMs(apiWait));
  const toolMs = followDurationValue(turn.toolMs);
  if (toolMs !== null) bits.push("tools " + followFormatMs(toolMs));
  return bits;
}
// Fold one live event into the run's turn/token telemetry. Missing signals
// stay null so the header omits them instead of inventing a zero.
function followTelemetryEvent(prev, ev) {
  const base = Object.assign(followTelemetryInit(),
    prev && typeof prev === "object" ? prev : {});
  const type = ev && ev.type ? String(ev.type) : "";
  const d = ev && ev.data && typeof ev.data === "object" ? ev.data : {};
  const turnId = d.turnId == null ? "" : followCollapseSpace(d.turnId);
  const subagent = followEventIsSubagent(ev);
  if (type === "assistant.turn_start") {
    if (subagent) {
      base.subagentTurns = (followCountValue(base.subagentTurns) || 0) + 1;
    } else {
      base.turnStarts = (followCountValue(base.turnStarts) || 0) + 1;
    }
  }
  if (turnId && !subagent) base.turnId = turnId;
  const toolTelemetry = d.toolTelemetry && typeof d.toolTelemetry === "object"
    ? d.toolTelemetry : null;
  const metrics = toolTelemetry && toolTelemetry.metrics &&
    typeof toolTelemetry.metrics === "object" ? toolTelemetry.metrics : null;
  const contextTokens = metrics ? followCountValue(metrics.context_current_tokens) : null;
  if (contextTokens !== null && !subagent) base.contextTokens = contextTokens;
  if (type === "assistant.message") {
    const outputTokens = followCountValue(d.outputTokens);
    const explicitInput = followCountValue(
      d.inputTokens !== undefined ? d.inputTokens : d.input_tokens);
    const inputTokens = explicitInput !== null
      ? explicitInput : followCountValue(base.contextTokens);
    if (outputTokens !== null || inputTokens !== null) {
      const callTokens = (inputTokens || 0) + (outputTokens || 0);
      base.lastCallInputTokens = inputTokens;
      base.lastCallOutputTokens = outputTokens;
      base.lastCallTokens = callTokens;
      const previousTotal = followCountValue(base.totalTokens);
      base.totalTokens = (previousTotal === null ? 0 : previousTotal) + callTokens;
      base.requests = (followCountValue(base.requests) || 0) + 1;
    }
  }
  if (type === "session.usage_checkpoint") {
    const nanoAiu = followCountValue(d.totalNanoAiu);
    const premiumRequests = followCountValue(d.totalPremiumRequests);
    if (nanoAiu !== null) base.nanoAiu = nanoAiu;
    if (premiumRequests !== null) base.premiumRequests = premiumRequests;
  }
  return base;
}
// The server's usage snapshot (PR #1642) is authoritative for the running
// total and the last call: snake_case running_total/last_call/last_call_input/
// last_call_output/requests. Raw usage.json camelCase lastCall* and cumulative
// modelMetrics stay supported as fallbacks for older payloads.
function followTelemetryUsage(prev, usage) {
  const base = Object.assign(followTelemetryInit(),
    prev && typeof prev === "object" ? prev : {});
  if (!usage || typeof usage !== "object") return base;
  const runningTotal = followCountValue(usage.running_total);
  if (runningTotal !== null && runningTotal > 0) base.totalTokens = runningTotal;
  const directIn = followCountValue(usage.last_call_input);
  const directOut = followCountValue(usage.last_call_output);
  const directLast = followCountValue(usage.last_call);
  const hasDirectCall = (directLast !== null && directLast > 0) ||
    (directIn !== null && directIn > 0) || (directOut !== null && directOut > 0);
  if (hasDirectCall) {
    const lastIn = directIn !== null && directIn > 0
      ? directIn : followCountValue(usage.lastCallInputTokens);
    const lastOut = directOut !== null && directOut > 0
      ? directOut : followCountValue(usage.lastCallOutputTokens);
    base.lastCallInputTokens = lastIn;
    base.lastCallOutputTokens = lastOut;
    base.lastCallTokens = Math.max(directLast || 0, (lastIn || 0) + (lastOut || 0));
  } else {
    const lastIn = followCountValue(usage.lastCallInputTokens);
    const lastOut = followCountValue(usage.lastCallOutputTokens);
    if (lastIn !== null || lastOut !== null) {
      base.lastCallInputTokens = lastIn;
      base.lastCallOutputTokens = lastOut;
      base.lastCallTokens = (lastIn || 0) + (lastOut || 0);
    }
  }
  const directRequests = followCountValue(usage.requests);
  if (directRequests !== null) base.requests = directRequests;
  const models = usage.modelMetrics && typeof usage.modelMetrics === "object"
    ? usage.modelMetrics : null;
  if (models) {
    let inputTotal = null;
    let outputTotal = null;
    let requests = null;
    Object.keys(models).forEach((name) => {
      const model = models[name];
      if (!model || typeof model !== "object") return;
      const modelUsage = model.usage && typeof model.usage === "object" ? model.usage : null;
      const input = modelUsage ? followCountValue(modelUsage.inputTokens) : null;
      const output = modelUsage ? followCountValue(modelUsage.outputTokens) : null;
      if (input !== null) inputTotal = (inputTotal === null ? 0 : inputTotal) + input;
      if (output !== null) outputTotal = (outputTotal === null ? 0 : outputTotal) + output;
      const count = model.requests && typeof model.requests === "object"
        ? followCountValue(model.requests.count) : null;
      if (count !== null) requests = (requests === null ? 0 : requests) + count;
    });
    if ((runningTotal === null || runningTotal <= 0) &&
        (inputTotal !== null || outputTotal !== null)) {
      base.totalTokens = (inputTotal || 0) + (outputTotal || 0);
    }
    if (requests !== null && directRequests === null) base.requests = requests;
  }
  const nanoAiu = followCountValue(usage.totalNanoAiu);
  const premiumRequests = followCountValue(usage.totalPremiumRequests);
  if (nanoAiu !== null) base.nanoAiu = nanoAiu;
  if (premiumRequests !== null) base.premiumRequests = premiumRequests;
  return base;
}
// A run payload or SSE `usage` frame (PR #1642) carries the server's current
// turn, latest turn_id and usage snapshot. Merge it over the event-folded
// estimate so the header prefers server telemetry over client recomputation.
function followTelemetryRun(prev, run) {
  const base = Object.assign(followTelemetryInit(),
    prev && typeof prev === "object" ? prev : {});
  if (!run || typeof run !== "object") return base;
  const turns = followCountValue(run.turns);
  if (turns !== null && turns > 0) base.turns = turns;
  if (run.turn_limit !== undefined || run.turnLimit !== undefined) {
    base.turnLimit = followTurnLimitValue(
      run.turn_limit !== undefined ? run.turn_limit : run.turnLimit);
  }
  const subTurns = followCountValue(
    run.subagent_turns != null ? run.subagent_turns : run.subagentTurns);
  if (subTurns !== null) base.subagentTurns = subTurns;
  const turnId = run.turn_id == null ? "" : followCollapseSpace(run.turn_id);
  if (turnId) base.turnId = turnId;
  const turnSeed = followCountValue(
    run.turn_seed != null ? run.turn_seed : run.turnSeed);
  if (turnSeed !== null) base.turnSeed = turnSeed;
  if (run.usage && typeof run.usage === "object") {
    return followTelemetryUsage(base, run.usage);
  }
  return base;
}
// Prefer the server's current turn count when the payload carries one; else a
// numeric turnId is authoritative (the CLI numbers turns from 0, so show it
// 1-based) and the assistant.turn_start count is the last fallback.
function followTurnNumber(telemetry) {
  const state = telemetry && typeof telemetry === "object" ? telemetry : {};
  const serverTurns = followCountValue(state.turns);
  const seed = followCountValue(state.turnSeed) || 0;
  const raw = followCollapseSpace(state.turnId);
  const fromId = /^\d+$/.test(raw) ? parseInt(raw, 10) + 1 : 0;
  const starts = followCountValue(state.turnStarts) || 0;
  const folded = Math.max(fromId, starts) + seed;
  if (serverTurns !== null && serverTurns > 0) return Math.max(serverTurns, folded);
  return folded > 0 ? folded : null;
}
function progressHeaderModel(info) {
  const data = info && typeof info === "object" ? info : {};
  const rawStatus = String(data.status == null ? "" : data.status).trim().toLowerCase();
  const statusMeta = followStatusInfo(rawStatus);
  const durationMs = followDurationValue(data.durationMs);
  const elapsed = formatElapsedSeconds(durationMs !== null
    ? Math.round(durationMs / 1000)
    : followElapsedSeconds(data.startedMs, data.endedMs, data.nowMs));
  const apiWaitMs = followDurationValue(data.apiWaitMs);
  const toolMs = followDurationValue(data.toolMs);
  const phasesRaw = data.phases && typeof data.phases === "object" ? data.phases : null;
  const phaseBits = [];
  if (phasesRaw) {
    [["prompt", "promptAssemblyMs"], ["model", "modelWaitMs"],
     ["tools", "toolExecutionMs"], ["verify", "verifyMs"],
     ["settle", "settleMs"]].forEach((pair) => {
      const value = followDurationValue(phasesRaw[pair[1]]);
      if (value !== null) phaseBits.push(pair[0] + " " + followFormatMs(value));
    });
  }
  const turnBits = followTurnTimingParts(data.turnTiming);
  const completed = Math.max(0, Math.floor(Number(data.completed) || 0));
  const running = Math.max(0, Math.floor(Number(data.running) || 0));
  const failed = Math.max(0, Math.floor(Number(data.failed) || 0));
  let agentLabel = "no run";
  if (data.agent) agentLabel = "agent " + followCollapseSpace(data.agent);
  else if (data.runId) agentLabel = "run " + String(data.runId).slice(0, 12);
  const toolParts = [completed + " tool call" + (completed === 1 ? "" : "s")];
  if (running > 0) toolParts.push(running + " running");
  if (failed > 0) toolParts.push(failed + " failed");
  const active = statusMeta.cls === "running" || statusMeta.cls === "queued" || rawStatus === "";
  const actionActive = data.activeAction !== undefined ? Boolean(data.activeAction) : active;
  const lastAction = followCollapseSpace(data.lastAction || "");
  let action = "";
  if (lastAction) action = (actionActive ? "now: " : "last: ") + middleEllipsis(lastAction, FOLLOW_SUMMARY_MAX);
  else if (active) action = "waiting for activity…";
  const turnNumber = followCountValue(data.turn);
  const subagentTurns = followCountValue(data.subagentTurns) || 0;
  const mainTurns = turnNumber === null ? 0 : turnNumber;
  const totalTurns = mainTurns + subagentTurns;
  const hasTurns = turnNumber !== null || subagentTurns > 0;
  let turnLabel = "";
  if (subagentTurns > 0) {
    turnLabel = "turn " + mainTurns + " main · " + subagentTurns +
      " subagent turn" + (subagentTurns === 1 ? "" : "s") + " · " +
      totalTurns + " total turn" + (totalTurns === 1 ? "" : "s");
  } else if (turnNumber !== null) {
    turnLabel = "turn " + turnNumber;
  }
  const turnLimit = followTurnLimitValue(
    data.turnLimit !== undefined ? data.turnLimit : data.turn_limit);
  const turnUsed = mainTurns;
  const turnRatio = turnLimit ? turnUsed / turnLimit : 0;
  const turnColor = !turnLimit ? "neutral" : followTurnRampColor(turnRatio);
  const turnFillPct = turnLimit ? Math.max(0, Math.min(100, Math.round(turnRatio * 100))) : null;
  const turnTooltip = !hasTurns ? "" : (turnLimit
    ? turnUsed + "/" + turnLimit + " turns"
    : turnUsed + " turn" + (turnUsed === 1 ? "" : "s"));
  const turnAria = !hasTurns ? "" : "Turn " + turnUsed +
    (turnLimit ? " of " + turnLimit : "");
  const apiMs = apiWaitMs === null ? 0 : apiWaitMs;
  const toolRunMs = toolMs === null ? 0 : toolMs;
  const totalTimeMs = apiMs + toolRunMs;
  const timeBar = totalTimeMs > 0;
  const apiPercent = timeBar ? Math.round(apiMs / totalTimeMs * 100) : 0;
  const toolPercent = !timeBar ? 0 : (apiMs > 0 ? 100 - apiPercent : 100);
  const tokensTotal = followCountValue(data.tokensTotal);
  const lastCallTokens = followCountValue(data.lastCallTokens);
  const subject = followSubjectText(data.subject || "");
  return {
    subject: subject,
    agent: agentLabel,
    status: statusMeta.label,
    statusClass: statusMeta.cls,
    elapsed: elapsed,
    turn: turnLabel,
    turnNumber: turnNumber,
    mainTurns: hasTurns ? mainTurns : null,
    subagentTurns: subagentTurns,
    totalTurns: hasTurns ? totalTurns : null,
    turnUsed: hasTurns ? turnUsed : null,
    turnLimit: turnLimit,
    turnText: hasTurns ? String(turnUsed) : "",
    turnFillPct: turnFillPct,
    turnColor: turnColor,
    turnTooltip: turnTooltip,
    turnAria: turnAria,
    tokens: tokensTotal === null ? "" : "tokens " + tokensTotal + " total",
    tokensTotal: tokensTotal,
    lastCall: lastCallTokens === null ? "" : "last call " + lastCallTokens,
    lastCallTokens: lastCallTokens,
    tools: toolParts.join(" · "),
    durationMs: durationMs,
    apiWaitMs: apiWaitMs,
    toolMs: toolMs,
    apiWait: apiMs > 0 ? "api " + followBarTime(apiMs) : "",
    toolTime: toolRunMs > 0 ? "tools " + followBarTime(toolRunMs) : "",
    apiPercent: apiPercent,
    toolPercent: toolPercent,
    timeBar: timeBar,
    turnTiming: turnBits.length ? "this turn: " + turnBits.join(" · ") : "",
    phases: phaseBits.length ? "phases: " + phaseBits.join(" · ") : "",
    action: action,
    active: active,
    completed: completed,
    running: running,
    failed: failed,
  };
}
function progressHeaderText(model) {
  const info = model && typeof model === "object" ? model : {};
  return [info.subject, info.agent, info.status, info.elapsed, info.turn, info.tokens,
    info.lastCall, info.tools, info.apiWait, info.toolTime, info.turnTiming,
    info.phases, info.action]
    .filter((part) => part).join(" · ");
}
// --8<-- end follow-activity:pure
// --8<-- follow-activity:dom
const followActivity = {
  runId: "", subject: "", agent: "", status: "", startedMs: 0, endedMs: 0,
  completed: 0, running: 0, failed: 0, lastAction: "", activeAction: false,
  terminal: false, terminalReason: "", subagents: {},
  telemetry: followTelemetryInit(),
  timing: followTimingInit(),
  toolLabels: {}, progressAnonSeq: 0, progressAnonOpen: [],
  toolRows: {}, rowAnonSeq: 0, rowAnonOpen: [],
  timer: null,
};
function followElement(tag, className, text) {
  const el = document.createElement(tag);
  if (className) el.className = className;
  if (text !== undefined && text !== null) el.textContent = String(text);
  return el;
}
function followSetText(el, text) { if (el) el.textContent = String(text == null ? "" : text); }
function followSetField(el, text) {
  if (!el) return;
  const value = String(text == null ? "" : text);
  el.textContent = value; el.hidden = !value;
}
function followSubagentKeys(ev) {
  const d = ev && ev.data && typeof ev.data === "object" ? ev.data : {};
  const keys = [];
  [ev && ev.agentId, ev && ev.subagent, d.agentId, d.parentToolCallId,
   d.parent_tool_call_id, d.toolCallId, d.tool_call_id].forEach((value) => {
    const key = followCollapseSpace(value);
    if (key && keys.indexOf(key) < 0) keys.push(key);
  });
  return keys;
}
function followSubagentLookup(ev) {
  if (!followEventIsSubagent(ev)) return null;
  const map = followActivity.subagents || {};
  const keys = followSubagentKeys(ev);
  for (let i = 0; i < keys.length; i++) {
    if (map[keys[i]]) return map[keys[i]];
  }
  return null;
}
function followSubagentContext(ev) {
  if (!followEventIsSubagent(ev)) return null;
  const existing = followSubagentLookup(ev);
  if (existing) return noteFollowSubagentState(existing, ev);
  const d = ev && ev.data && typeof ev.data === "object" ? ev.data : {};
  const entry = {
    id: followCollapseSpace((ev && ev.agentId) || d.agentId || (ev && ev.subagent) || ""),
    display: "subagent", description: "", state: "running",
  };
  if (!followActivity.subagents) followActivity.subagents = {};
  const keys = followSubagentKeys(ev);
  keys.forEach((key) => { followActivity.subagents[key] = entry; });
  return noteFollowSubagentState(entry, ev);
}
function noteFollowSubagentState(entry, ev) {
  const d = ev && ev.data && typeof ev.data === "object" ? ev.data : {};
  const type = String(ev && ev.type || "");
  const display = followCollapseSpace(d.agentDisplayName || d.name || "");
  const name = followCollapseSpace(d.agentName || d.agentType || "");
  if (display || name) entry.display = middleEllipsis(display || name, 48);
  else if (!entry.display || entry.display === "subagent") {
    entry.display = middleEllipsis(entry.id || "subagent", 48);
  }
  const desc = followCollapseSpace(d.agentDescription || d.description || "");
  if (desc) entry.description = middleEllipsis(desc, 80);
  if (type === "subagent.started") entry.state = "running";
  else if (type === "subagent.completed") entry.state = "completed";
  else if (type === "subagent.failed") entry.state = "failed";
  else if (type === "subagent.cancelled" || type === "subagent.stopped") entry.state = "stopped";
  return entry;
}
function followSubagentBadge(entry) {
  return entry ? followElement("span", "ev-subagent", "subagent " + entry.display) : null;
}
function followSubagentLifecycleNode(ev, entry) {
  if (!entry) return null;
  const type = String(ev && ev.type || "");
  const state = type.indexOf("subagent.") === 0 ? type.slice("subagent.".length) : "";
  if (["started", "completed", "failed", "cancelled", "stopped"].indexOf(state) < 0) return null;
  const label = state === "cancelled" ? "stopped" : state;
  const el = followElement("div", "ev subagent " + label);
  el.appendChild(followElement("span", "k", "subagent " + label));
  el.appendChild(followElement("span", "ev-subagent-name", entry.display));
  if (entry.description && label === "started") {
    el.appendChild(followElement("span", "ev-subagent-desc", entry.description));
  }
  return el;
}
function clearFollowActivity() {
  followActivity.runId = "";
  followActivity.subject = "";
  followActivity.agent = "";
  followActivity.status = "";
  followActivity.startedMs = 0;
  followActivity.endedMs = 0;
  followActivity.completed = 0;
  followActivity.running = 0;
  followActivity.failed = 0;
  followActivity.lastAction = "";
  followActivity.activeAction = false;
  followActivity.terminal = false;
  followActivity.terminalReason = "";
  followActivity.subagents = {};
  followActivity.telemetry = followTelemetryInit();
  followActivity.timing = followTimingInit();
  followActivity.toolLabels = {};
  followActivity.progressAnonSeq = 0;
  followActivity.progressAnonOpen = [];
  followActivity.toolRows = {};
  followActivity.rowAnonSeq = 0;
  followActivity.rowAnonOpen = [];
  followActivity.thinkingNode = null;
  followActivity.thinkingBody = null;
  followActivity.thinkingPreview = null;
  followActivity.thinkingRaw = "";
  followActivity.thinkingStream = false;
  if (followActivity.timer != null) {
    clearInterval(followActivity.timer);
    followActivity.timer = null;
  }
  paintRunProgress();
}
function beginFollowRun(run) {
  const info = run && typeof run === "object" ? run : {};
  const transcriptEl = typeof $ === "function" ? $("#transcript") : null;
  if (transcriptEl && typeof setFileLinkBase === "function") {
    setFileLinkBase(transcriptEl,
      info.link_base || info.workdir || info.worktree || "");
  }
  if (followActivity.timer != null) {
    clearInterval(followActivity.timer);
    followActivity.timer = null;
  }
  followActivity.runId = String(info.id || info.run_id || state.runId || "");
  followActivity.subject = followSubjectText(info.subject || "");
  followActivity.agent = String(info.agent || "");
  followActivity.status = String(info.status || (followActivity.runId ? "running" : ""));
  followActivity.startedMs = followTimestampMs(info.started_at) || followTimestampMs(info.created_at) || 0;
  followActivity.endedMs = followTimestampMs(info.ended_at) || 0;
  followActivity.completed = 0;
  followActivity.running = 0;
  followActivity.failed = 0;
  followActivity.lastAction = "";
  followActivity.activeAction = false;
  followActivity.terminal = false;
  followActivity.terminalReason = "";
  followActivity.subagents = {};
  followActivity.telemetry = followTelemetryInit();
  followActivity.telemetry.turnLimit = followTurnLimitValue(info.turn_limit !== undefined ? info.turn_limit : info.turnLimit);
  const runSeed = followCountValue(info.turn_seed != null ? info.turn_seed : info.turnSeed);
  if (runSeed !== null) followActivity.telemetry.turnSeed = runSeed;
  const seedTiming = info.timing && typeof info.timing === "object"
    ? info.timing : (info.duration_ms != null ? { duration_ms: info.duration_ms } : null);
  followActivity.timing = followTimingSnapshot(followTimingInit(), seedTiming);
  followActivity.toolLabels = {};
  followActivity.progressAnonSeq = 0;
  followActivity.progressAnonOpen = [];
  followActivity.toolRows = {};
  followActivity.rowAnonSeq = 0;
  followActivity.rowAnonOpen = [];
  followActivity.thinkingNode = null;
  followActivity.thinkingBody = null;
  followActivity.thinkingPreview = null;
  followActivity.thinkingRaw = "";
  followActivity.thinkingStream = false;
  if (!followActivity.startedMs) followActivity.startedMs = Date.now();
  if (!followActivity.endedMs && followStatusInfo(followActivity.status).cls !== "running") {
    followActivity.endedMs = followActivity.startedMs;
  }
  paintRunProgress();
  syncFollowClock();
}
function syncFollowClock() {
  const running = followStatusInfo(followActivity.status).cls === "running";
  const need = !!followActivity.runId && running && !followActivity.endedMs &&
    !followActivity.terminal;
  if (need && followActivity.timer == null) {
    followActivity.timer = setInterval(paintRunProgress, 1000);
  } else if (!need && followActivity.timer != null) {
    clearInterval(followActivity.timer);
    followActivity.timer = null;
  }
}
function closeFollowRunningToolRows() {
  const rows = followActivity.toolRows || {};
  const text = "Stopped before tool finished";
  Object.keys(rows).forEach((key) => {
    const handle = rows[key];
    if (!handle || handle.done) return;
    handle.stopped = true;
    if (handle.row) handle.row.className = "ev tool stopped";
    if (handle.statusEl) { handle.statusEl.textContent = "•"; handle.statusEl.className = "ev-status stopped"; }
    if (handle.head && handle.head.setAttribute) handle.head.setAttribute("aria-label", "Stopped before finishing: " + handle.label);
    if (handle.preview) handle.preview.hidden = false;
    if (handle.previewLine) handle.previewLine.textContent = text;
    if (handle.moreEl) { handle.moreEl.hidden = true; handle.moreEl.textContent = ""; }
    if (handle.resultPre) handle.resultPre.textContent = text;
  });
}
function finalizeFollowTerminal(reason, endedAtMs) {
  followActivity.terminal = true;
  if (!followActivity.endedMs) followActivity.endedMs = followTimestampMs(endedAtMs) || Date.now();
  if (reason && !followActivity.terminalReason) followActivity.terminalReason = reason;
  if (followStatusInfo(followActivity.status).cls === "running") followActivity.status = "ended";
  followActivity.activeAction = false;
  followActivity.running = 0;
  closeFollowRunningToolRows();
  syncFollowClock();
  paintRunProgress();
}
function followPaintTurnTile(model) {
  const tile = $("#rp-turn");
  if (!tile) return;
  const m = model && typeof model === "object" ? model : {};
  const text = m.turnText || "";
  const fill = m.turnFillPct == null ? 0 : m.turnFillPct;
  const color = m.turnColor || "neutral";
  const neutral = color === "neutral";
  tile.hidden = !text; tile.textContent = text;
  tile.className = "rp-turn" + (neutral ? " neutral" : "");
  if (tile.setAttribute) {
    tile.setAttribute("title", text ? (m.turnTooltip || "") : "");
    tile.setAttribute("aria-label", text ? (m.turnAria || "") : "");
    tile.setAttribute("data-fill", String(fill));
  }
  if (tile.style && tile.style.setProperty) {
    tile.style.setProperty("--rp-turn-fill", fill + "%");
    tile.style.setProperty("--rp-turn-color", neutral ? "var(--dim)" : color);
  }
}
function followPaintTimeBar(model) {
  const bar = $("#rp-timing");
  if (!bar) return;
  const m = model && typeof model === "object" ? model : {};
  const show = !!m.timeBar;
  bar.hidden = !show;
  if (bar.setAttribute) bar.setAttribute("aria-label", show
    ? "Run time: " + [m.apiWait, m.toolTime].filter(Boolean).join(", ") : "");
  [["#rp-api", "#rp-api-label", m.apiWait, m.apiPercent],
   ["#rp-tooltime", "#rp-tooltime-label", m.toolTime, m.toolPercent]].forEach((row) => {
    const seg = $(row[0]);
    const labelEl = $(row[1]);
    const label = row[2] || "";
    const pct = show && label ? Math.max(0, Math.min(100, Math.round(Number(row[3]) || 0))) : 0;
    const title = label ? label + " · " + pct + "%" : "";
    if (seg) {
      seg.hidden = !(label && pct > 0);
      if (seg.style) seg.style.width = (label ? pct : 0) + "%";
      if (seg.setAttribute) seg.setAttribute("title", title);
    }
    if (labelEl) {
      labelEl.textContent = label;
      labelEl.hidden = !label;
      if (labelEl.setAttribute) labelEl.setAttribute("title", title);
    }
  });
}
function paintRunProgress() {
  if (typeof followSyncModelCalls === "function") followSyncModelCalls();
  const box = $("#run-progress");
  if (!box) return;
  if (!followActivity.runId) {
    box.hidden = true;
    followSetField($("#rp-subject"), "");
    followPaintTurnTile({});
    followPaintTimeBar({});
    followSetField($("#rp-tokens"), "");
    followSetField($("#rp-last"), "");
    followSetField($("#rp-turntiming"), "");
    followSetField($("#rp-phases"), "");
    return;
  }
  const telemetry = followActivity.telemetry || followTelemetryInit();
  const timing = followActivity.timing || followTimingInit();
  const model = progressHeaderModel({
    runId: followActivity.runId,
    subject: followActivity.subject,
    agent: followActivity.agent,
    status: followActivity.status,
    startedMs: followActivity.startedMs,
    endedMs: followActivity.endedMs,
    nowMs: Date.now(),
    completed: followActivity.completed,
    running: followActivity.running,
    failed: followActivity.failed,
    lastAction: followActivity.lastAction,
    activeAction: followActivity.activeAction,
    turn: followTurnNumber(telemetry),
    turnLimit: telemetry.turnLimit,
    subagentTurns: telemetry.subagentTurns,
    tokensTotal: telemetry.totalTokens,
    lastCallTokens: telemetry.lastCallTokens,
    durationMs: timing.durationMs,
    apiWaitMs: timing.modelWaitMs,
    toolMs: timing.toolMs,
    phases: timing.phases,
    turnTiming: followTurnTiming(timing, telemetry),
  });
  box.hidden = false;
  if (box.setAttribute) box.setAttribute("aria-label", "Run progress: " + progressHeaderText(model));
  followSetField($("#rp-subject"), model.subject);
  followSetText($("#rp-agent"), model.agent);
  const statusEl = $("#rp-status");
  if (statusEl) {
    statusEl.textContent = model.status;
    statusEl.className = "rp-status" + (model.statusClass ? " " + model.statusClass : "");
  }
  followSetText($("#rp-elapsed"), model.elapsed);
  followPaintTurnTile(model);
  followSetField($("#rp-tokens"), model.tokens);
  followSetField($("#rp-last"), model.lastCall);
  followSetText($("#rp-tools"), model.tools);
  followSetField($("#rp-turntiming"), model.turnTiming);
  followPaintTimeBar(model);
  followSetField($("#rp-phases"), model.phases);
  const actionEl = $("#rp-action");
  if (actionEl) {
    actionEl.textContent = model.action;
    actionEl.className = "rp-action" + (model.action ? "" : " dim");
  }
  return model;
}
function setFollowSubject(subject) {
  const next = followSubjectText(subject);
  if (!followActivity.runId || next === followActivity.subject) return;
  followActivity.subject = next;
  paintRunProgress();
}
// Overview polls refresh the followed run's subject and turn limit from its
// active row, so a run opened before the row existed catches up on both.
function syncFollowSubject(overview) {
  if (!followActivity.runId) return;
  const row = followActiveRow(overview, followActivity.runId);
  if (!row) return;
  const subject = followSubjectText(row.subject);
  if (subject) setFollowSubject(subject);
  const limit = followTurnLimitValue(
    row.turn_limit !== undefined ? row.turn_limit : row.turnLimit);
  if (limit !== null && followActivity.telemetry &&
      followActivity.telemetry.turnLimit !== limit) {
    followActivity.telemetry.turnLimit = limit; paintRunProgress();
  }
}
// Merge a server telemetry snapshot (run payload or SSE usage frame) into the
// followed run and repaint the header without reloading. A frame for another
// run is ignored so a closing stream cannot overwrite a newly opened run.
function applyFollowTelemetry(snapshot) {
  const data = snapshot && typeof snapshot === "object" ? snapshot : null;
  if (!data) return null;
  const runId = String(data.run_id || data.runId || data.id || "");
  if (runId && runId !== followActivity.runId) return null;
  const subject = followSubjectText(data.subject || "");
  if (subject) followActivity.subject = subject;
  followActivity.telemetry = followTelemetryRun(followActivity.telemetry, data);
  const timingSource = data.timing && typeof data.timing === "object"
    ? data.timing
    : (data.run && typeof data.run === "object" && data.run.timing &&
       typeof data.run.timing === "object" ? data.run.timing : null);
  if (timingSource) {
    followActivity.timing = followTimingSnapshot(followActivity.timing, timingSource);
  }
  const status = data.status == null ? "" : String(data.status).trim().toLowerCase();
  if (status && followTerminalStatus(status)) {
    const prevCls = followStatusInfo(followActivity.status).cls;
    followActivity.status = status;
    if (status === "restarted" && prevCls === "failed") {
      followActivity.lastAction = "Run restarted";
      followActivity.terminalReason = "Run restarted";
    }
    finalizeFollowTerminal("Run " + followStatusInfo(status).label,
      data.ended_at || data.endedAt || Date.now());
  } else if (status && !followActivity.terminal && status !== followActivity.status) {
    followActivity.status = status;
    if (followStatusInfo(status).cls !== "running" && !followActivity.endedMs) {
      followActivity.endedMs = Date.now();
    }
    syncFollowClock();
  }
  return paintRunProgress();
}
function finishFollowStream() {
  finalizeFollowTerminal("Run ended", Date.now());
}
function followExplicitKey(data) {
  const raw = data && data.toolCallId != null ? data.toolCallId : (data ? data.tool_call_id : null);
  const id = raw != null ? String(raw) : "";
  return id ? "id:" + id : "";
}
function noteFollowToolStart(data) {
  const explicit = followExplicitKey(data);
  let key = explicit;
  if (!key) {
    key = "anonP:" + (++followActivity.progressAnonSeq);
    followActivity.progressAnonOpen.push({ key: key, tool: followToolName(data) });
  } else if (Object.prototype.hasOwnProperty.call(followActivity.toolLabels, key)) { return; }
  const info = describeToolCall(followToolName(data), followArgsObject(data));
  followActivity.toolLabels[key] = info.action;
  followActivity.lastAction = info.action;
  followActivity.activeAction = !followActivity.terminal;
  if (!followActivity.terminal) followActivity.running += 1;
}
function matchFollowToolComplete(data) {
  const explicit = followExplicitKey(data);
  if (explicit) return explicit;
  const tool = followToolName(data);
  const open = followActivity.progressAnonOpen;
  let index = -1;
  for (let i = 0; i < open.length; i++) {
    if (open[i].tool === tool) { index = i; break; }
  }
  if (index < 0 && open.length) index = 0;
  if (index >= 0) return open.splice(index, 1)[0].key;
  return "";
}
function noteFollowEvent(ev) {
  if (!ev || !ev.type) return;
  const t = ev.type;
  const d = ev.data && typeof ev.data === "object" ? ev.data : {};
  const budgetNotice = followTurnBudgetNotice(ev);
  followSubagentContext(ev);
  if (t !== "assistant.thought_delta") {
    followActivity.thinkingNode = null;
    followActivity.thinkingBody = null;
    followActivity.thinkingPreview = null;
    followActivity.thinkingRaw = "";
    followActivity.thinkingStream = false;
  }
  if (!followActivity.runId && state.runId) followActivity.runId = String(state.runId);
  if (!followActivity.startedMs) followActivity.startedMs = followTimestampMs(ev.ts) || Date.now();
  if (t === "user.message") {
    followActivity.lastAction = "Prompt received";
    followActivity.activeAction = false;
  } else if (t === "session.steer") {
    if (budgetNotice) {
      followActivity.lastAction = "Stopped: turn budget reached";
      followActivity.activeAction = false;
      if (!followActivity.terminal) {
        finalizeFollowTerminal("Stopped: turn budget reached",
          followTimestampMs(ev.ts) || Date.now());
      }
    } else {
      followActivity.lastAction = "Steer received";
      followActivity.activeAction = false;
    }
  } else if (t === "assistant.message_start") {
    followActivity.lastAction = "Writing response";
    followActivity.activeAction = !followActivity.terminal;
  } else if (t === "assistant.message" || t === "assistant.message_delta") {
    const text = typeof d.content === "string" ? d.content.trim() : "";
    followActivity.lastAction = t === "assistant.message" && text ? "Wrote response" : "Writing response";
    followActivity.activeAction = !followActivity.terminal && !(t === "assistant.message" && text);
  } else if (t === "assistant.reasoning" || t === "assistant.thought_delta" ||
             t === "assistant.reasoning_delta") {
    followActivity.lastAction = "Thinking";
    followActivity.activeAction = !followActivity.terminal;
  } else if (t === "tool.execution_start") {
    noteFollowToolStart(d);
  } else if (t === "tool.execution_complete") {
    const ok = d.success !== false;
    const key = matchFollowToolComplete(d);
    const matched = !!key &&
      Object.prototype.hasOwnProperty.call(followActivity.toolLabels, key);
    const label = (matched && followActivity.toolLabels[key]) ||
      describeToolCall(followToolName(d), followArgsObject(d)).action;
    if (matched) delete followActivity.toolLabels[key];
    followActivity.completed += 1;
    if (!ok) followActivity.failed += 1;
    if (matched && followActivity.running > 0) followActivity.running -= 1;
    followActivity.lastAction = (ok ? "Completed: " : "Failed: ") + label;
    followActivity.activeAction = false;
  } else if (t === "tool.denied" || t === "tool.fail") {
    const key = matchFollowToolComplete(d);
    if (key) { if (followActivity.running > 0) followActivity.running -= 1;
      delete followActivity.toolLabels[key]; }
    followActivity.lastAction = "Tool failed";
    followActivity.activeAction = false;
  } else if (t === "session.warning") {
    if (budgetNotice) {
      followActivity.lastAction = "Stopped: turn budget reached";
      followActivity.activeAction = false;
      if (!followActivity.terminal) {
        finalizeFollowTerminal("Stopped: turn budget reached",
          followTimestampMs(ev.ts) || Date.now());
      }
    } else {
      followActivity.lastAction = "Warning: " + followCollapseSpace(d.message || "warning");
      followActivity.activeAction = false;
    }
  } else if (t === "session.error") {
    followActivity.lastAction = "Error: " + followCollapseSpace(d.message || "session error");
    followActivity.activeAction = false;
  } else if (t === "run.validating" || t === "run.repairing") {
    followActivity.lastAction = t === "run.validating"
      ? "Validating result.json" : "Repairing result.json";
    followActivity.activeAction = !followActivity.terminal;
  } else if (t === "result") {
    const exit = d.exitCode != null ? d.exitCode : d.exit_code;
    followActivity.activeAction = false;
    if (exit == null) {
      if (followStatusInfo(followActivity.status).cls === "running") followActivity.status = "ended";
      followActivity.lastAction = "Run finished";
    } else {
      const ok = String(exit) === "0";
      const restarted = !ok && (
        String(d.stop_cause || ev.stop_cause || "").trim().toLowerCase() === "restart" ||
        String(followActivity.status || "").trim().toLowerCase() === "restarted");
      followActivity.status = ok ? "completed" : (restarted ? "restarted" : "failed");
      followActivity.lastAction = (ok ? "Run completed"
        : (restarted ? "Run restarted" : "Run failed")) + " (exit " + exit + ")";
    }
    finalizeFollowTerminal(followActivity.lastAction, followTimestampMs(ev.ts) || Date.now());
  } else if (budgetNotice) {
    followActivity.lastAction = "Stopped: turn budget reached";
    followActivity.activeAction = false;
    if (!followActivity.terminal) {
      finalizeFollowTerminal("Stopped: turn budget reached",
        followTimestampMs(ev.ts) || Date.now());
    }
  }
  const stopCause = String(d.stop_cause || ev.stop_cause || "").trim().toLowerCase();
  if (stopCause && t !== "result" && !followActivity.terminal) {
    const restarted = stopCause === "restart";
    followActivity.lastAction = restarted ? "Run restarted" : "Stopped: " + stopCause;
    followActivity.activeAction = false;
    if (restarted) followActivity.status = "restarted";
    finalizeFollowTerminal(restarted ? "Run restarted" : "Stopped: " + stopCause,
      followTimestampMs(ev.ts) || Date.now());
  }
  followActivity.telemetry = followTelemetryEvent(followActivity.telemetry, ev);
  paintRunProgress();
  syncFollowClock();
}
function allocateToolRowKey(data) {
  const explicit = followExplicitKey(data);
  if (explicit) return explicit;
  const key = "anonR:" + (++followActivity.rowAnonSeq);
  followActivity.rowAnonOpen.push({ key: key, tool: followToolName(data) });
  return key;
}
function consumeToolRowKey(data) {
  const explicit = followExplicitKey(data);
  if (explicit) return followActivity.toolRows[explicit] ? explicit : "";
  const tool = followToolName(data);
  const open = followActivity.rowAnonOpen;
  let index = -1;
  for (let i = 0; i < open.length; i++) {
    if (open[i].tool === tool) { index = i; break; }
  }
  if (index < 0 && open.length) index = 0;
  if (index >= 0) return open.splice(index, 1)[0].key;
  return "";
}
function buildToolRow(info, argsText, ev, opts) {
  const running = !opts || opts.running !== false;
  const diff = info && info.kind === "edit" ? followEditDiff(opts && opts.args) : null;
  const row = document.createElement("div");
  row.className = "ev tool" + (running ? " running" : "");
  const head = document.createElement("button");
  head.type = "button";
  if (head.setAttribute) head.setAttribute("type", "button");
  head.className = "ev-tool-head";
  if (head.setAttribute) head.setAttribute("aria-expanded", "false");
  head.title = info.action || info.summary || "tool action";
  const statusEl = followElement("span", "ev-status", running ? "…" : "•");
  if (statusEl.setAttribute) statusEl.setAttribute("aria-hidden", "true");
  const actionEl = followElement("span", "ev-action", info.summary || info.action || "Tool call");
  const toggleLabel = followElement("span", "ev-toggle-label", "details");
  const durationEl = followElement("span", "ev-duration", "");
  durationEl.hidden = true;
  head.appendChild(statusEl);
  head.appendChild(actionEl);
  if (diff) head.appendChild(buildDiffStat(diff));
  head.appendChild(toggleLabel);
  head.appendChild(durationEl);
  const subagentBadge = opts && opts.subagent ? followSubagentBadge(opts.subagent) : null;
  if (subagentBadge) head.appendChild(subagentBadge);
  const preview = followElement("div", "ev-preview");
  preview.hidden = true;
  const previewLine = followElement("span", "ev-preview-line", "");
  const moreEl = followElement("span", "ev-more", "");
  preview.appendChild(previewLine);
  preview.appendChild(moreEl);
  const details = followElement("div", "ev-details");
  details.hidden = true;
  if (diff) {
    if (details.setAttribute) details.setAttribute("role", "region");
    details.appendChild(followElement("div", "ev-detail-label", "Changes"));
    details.appendChild(buildDiffView(diff));
  }
  details.appendChild(followElement("div", "ev-detail-label", "Arguments"));
  const argsPre = followElement("pre", "ev-detail-pre", argsText || "(no arguments)");
  details.appendChild(argsPre);
  details.appendChild(followElement("div", "ev-detail-label", "Result"));
  const resultPre = followElement("pre", "ev-detail-pre", running ? "(waiting for result)" : "(no output)");
  details.appendChild(resultPre);
  const handle = {
    row: row, head: head, statusEl: statusEl, actionEl: actionEl,
    toggleLabel: toggleLabel, durationEl: durationEl, preview: preview,
    previewLine: previewLine, moreEl: moreEl, details: details,
    argsPre: argsPre, resultPre: resultPre,
    done: false, label: info.action || info.summary || "tool", tool: info.tool || "tool",
  };
  head.addEventListener("click", () => {
    const open = details.hidden;
    details.hidden = !open;
    if (head.setAttribute) head.setAttribute("aria-expanded", open ? "true" : "false");
    toggleLabel.textContent = open ? "hide" : "details";
  });
  row.appendChild(head);
  row.appendChild(preview);
  row.appendChild(details);
  return handle;
}
function updateToolRowResult(handle, ev) {
  const d = ev.data && typeof ev.data === "object" ? ev.data : {};
  const ok = d.success !== false;
  const text = followResultText(d);
  const collapsed = collapseToolOutput(text);
  // Server-enriched duration_ms on tool.execution_complete; absent on older
  // payloads, in which case the step stays unchanged with no invented time.
  const durationText = followFormatMs(ev.duration_ms);
  handle.done = true;
  handle.row.className = "ev tool " + (ok ? "ok" : "bad");
  handle.statusEl.textContent = ok ? "✓" : "✗";
  handle.statusEl.className = "ev-status " + (ok ? "ok" : "bad");
  if (handle.durationEl) {
    handle.durationEl.textContent = durationText;
    handle.durationEl.hidden = !durationText;
  }
  if (handle.head.setAttribute) {
    handle.head.setAttribute("aria-label", (ok ? "Succeeded: " : "Failed: ") +
      handle.label + (durationText ? " in " + durationText : ""));
  }
  handle.preview.hidden = false;
  handle.previewLine.textContent = collapsed.preview || (ok ? "No output" : "Failed with no output");
  handle.moreEl.textContent = collapsed.extra
    ? "+" + collapsed.extra + " line" + (collapsed.extra === 1 ? "" : "s") : "";
  handle.moreEl.hidden = !collapsed.extra;
  handle.resultPre.textContent = text || "(no output)";
  return handle;
}
function followToolStartNode(ev) {
  const d = ev.data && typeof ev.data === "object" ? ev.data : {};
  const args = followArgsObject(d);
  const info = describeToolCall(followToolName(d), args);
  const key = allocateToolRowKey(d);
  const existing = key ? followActivity.toolRows[key] : null;
  if (existing) {
    if (existing.actionEl) existing.actionEl.textContent = info.summary || info.action || "Tool call";
    if (!existing.done) { existing.row.className = "ev tool" + (followActivity.terminal ? "" : " running"); existing.statusEl.textContent = followActivity.terminal ? "•" : "…"; existing.statusEl.className = "ev-status"; }
    return null; // duplicate toolCallId (retry/resume): reuse the open row
  }
  const handle = buildToolRow(info, followArgsText(args), ev, {
    running: !followActivity.terminal,
    subagent: followSubagentContext(ev),
    args: args,
  });
  followActivity.toolRows[key] = handle;
  return handle.row;
}
function followToolCompleteNode(ev) {
  const d = ev.data && typeof ev.data === "object" ? ev.data : {};
  const key = consumeToolRowKey(d);
  const handle = key ? followActivity.toolRows[key] : null;
  if (handle) {
    if (!handle.done) updateToolRowResult(handle, ev);
    return null;
  }
  const args = followArgsObject(d);
  const info = describeToolCall(followToolName(d), args);
  const fresh = buildToolRow(info, followArgsText(args), ev, {
    running: false,
    subagent: followSubagentContext(ev),
    args: args,
  });
  updateToolRowResult(fresh, ev);
  return fresh.row;
}
function followThinkingPreview(text) {
  return middleEllipsis(text, FOLLOW_SUMMARY_MAX);
}
function buildThinkingNode(text, subagent) {
  const el = document.createElement("div");
  el.className = "ev thinking";
  const head = document.createElement("button");
  head.type = "button";
  if (head.setAttribute) head.setAttribute("type", "button");
  head.className = "ev-thinking-head";
  if (head.setAttribute) head.setAttribute("aria-expanded", "false");
  head.title = "Thinking";
  const label = followElement("span", "k", "thinking");
  const preview = followElement("span", "ev-thinking-preview", followThinkingPreview(text));
  const toggle = followElement("span", "ev-toggle-label", "details");
  head.appendChild(label);
  head.appendChild(preview);
  head.appendChild(toggle);
  const subagentBadge = followSubagentBadge(subagent);
  if (subagentBadge) head.appendChild(subagentBadge);
  const body = followElement("div", "ev-thinking-text", text);
  body.hidden = true;
  if (body.setAttribute) {
    body.setAttribute("role", "region");
    body.setAttribute("aria-label", "Thinking");
  }
  head.addEventListener("click", () => {
    const open = body.hidden;
    body.hidden = !open;
    if (head.setAttribute) head.setAttribute("aria-expanded", open ? "true" : "false");
    toggle.textContent = open ? "hide" : "details";
  });
  el.appendChild(head);
  el.appendChild(body);
  return { el: el, preview: preview, body: body };
}
function followThinkingNode(ev) {
  const d = ev.data && typeof ev.data === "object" ? ev.data : {};
  const raw = d.content !== undefined ? d.content
    : (d.text !== undefined ? d.text : d.thinking);
  const text = String(raw == null ? "" : raw).trim();
  if (!text) return null;
  if (ev.type === "assistant.thought_delta" && followActivity.thinkingStream &&
      followActivity.thinkingNode) {
    followActivity.thinkingRaw += text;
    if (followActivity.thinkingBody) followActivity.thinkingBody.textContent = followActivity.thinkingRaw;
    if (followActivity.thinkingPreview) {
      followActivity.thinkingPreview.textContent = followThinkingPreview(followActivity.thinkingRaw);
    }
    return followActivity.thinkingNode;
  }
  const handle = buildThinkingNode(text, followSubagentContext(ev));
  if (ev.type === "assistant.thought_delta") {
    followActivity.thinkingNode = handle.el;
    followActivity.thinkingBody = handle.body;
    followActivity.thinkingPreview = handle.preview;
    followActivity.thinkingRaw = text;
    followActivity.thinkingStream = true;
  }
  return handle.el;
}
// Measured step timings from ops run telemetry: model/API wait per call and a
// turn-end rollup with the server's per-turn api wait and tool time. Rows are
// omitted when the event carries no server duration.
function followTimingEventNode(ev) {
  const d = ev && ev.data && typeof ev.data === "object" ? ev.data : {};
  const durationMs = followDurationValue(ev && ev.duration_ms);
  if (durationMs === null) return null;
  const subagent = followSubagentContext(ev);
  let label = "";
  let text = "";
  if (ev.type === "model.call_finished" || ev.type === "model.call_failure") {
    label = "api wait";
    text = followFormatMs(durationMs);
  } else if (ev.type === "assistant.turn_end") {
    const turnId = d.turnId == null ? "" : followCollapseSpace(d.turnId);
    const seed = subagent ? 0
      : (followCountValue(followActivity.telemetry && followActivity.telemetry.turnSeed) || 0);
    label = (subagent ? "subagent turn" : "turn") + (/^\d+$/.test(turnId)
      ? " " + (parseInt(turnId, 10) + 1 + seed) : "");
    const rollup = turnId && !subagent
      ? followTurnTiming(followActivity.timing, { turnId: turnId, turns: 0, turnSeed: seed })
      : null;
    text = [followFormatMs(durationMs)]
      .concat(followTurnTimingParts(rollup)).filter(Boolean).join(" · ");
  } else {
    return null;
  }
  if (!text) return null;
  const el = document.createElement("div");
  el.className = "ev timing";
  el.appendChild(followElement("span", "k", label));
  el.appendChild(followElement("span", "ev-text", text));
  const badge = followSubagentBadge(subagent);
  if (badge) el.appendChild(badge);
  return el;
}
// --8<-- end follow-activity:dom
