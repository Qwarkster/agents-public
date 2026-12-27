// ---- outbox panel: agent mail and needs_input in one dock panel ----------
// The panel is a normal dock section (drag grip, hide/restore), so a
// task acknowledgement and a needs_input land in the same movable place. It
// reads the rows /api/overview already returns (no extra poll); opening an
// answer fetches GET /api/messages/<id> for the body and questions.
const OUTBOX_SEEN_KEY = "agents.outbox.seen.v1";
let outboxExpanded = null;
let outboxSig = "";
const outboxAnswerLoads = new Set();

// --8<-- outbox-status:pure
// The outbox panel mixes needs_input task rows with delivery rows from
// GET /api/outbox (kind mail|ack). Chips filter on what a row IS, not on how a
// delivery is going: "Needs input" must isolate the questions in one click.
const OUTBOX_TYPES = ["needs_input", "mail", "ack"];
const OUTBOX_TYPE_LABELS = { needs_input: "Needs input", mail: "Mail", ack: "Acks" };
// Visibility is a client preference kept apart from agents.inbox.filters.v1 so
// the two panels never toggle each other. Absent or unknown keys read visible.
// v2 is a fresh key on purpose: the retired v1 status payload (queued/sent/…)
// is ignored rather than translated, so a stale all-off map cannot hide the
// panel after the upgrade.
const OUTBOX_FILTERS_KEY = "agents.outbox.filters.v2";
const OUTBOX_FILTERS_V1_KEY = "agents.outbox.filters.v1";
function outboxTypeText(key) {
  const text = String(key || "").replace(/_/g, " ");
  return text ? text.charAt(0).toUpperCase() + text.slice(1) : "";
}
function outboxTypeLabel(key) {
  return OUTBOX_TYPE_LABELS[key] || outboxTypeText(key);
}
// Exactly one type per row. A needs_input row wins even when it also carries an
// ack category; ack deliveries and ack message rows are receipts; everything
// else the panel lists is agent mail.
function outboxItemType(m) {
  if (!m) return null;
  if (m.state === "needs_input") return "needs_input";
  const kind = String(m.kind || m.category || m.type || "").trim().toLowerCase();
  return kind === "ack" ? "ack" : "mail";
}
function outboxTypeOn(types, key) {
  return !types || types[key] !== false;
}
function anyOutboxTypeOn(types) {
  return OUTBOX_TYPES.some((key) => outboxTypeOn(types, key));
}
function allOutboxTypeOn(types) {
  return OUTBOX_TYPES.every((key) => outboxTypeOn(types, key));
}
function defaultOutboxTypes() {
  const out = {};
  OUTBOX_TYPES.forEach((key) => { out[key] = true; });
  return out;
}
// Corrupt JSON, arrays and primitives fall back to everything visible; unknown
// keys are dropped so a retired type cannot linger in the stored payload.
function normalizeOutboxTypes(raw) {
  const saved = raw && typeof raw === "object" && !Array.isArray(raw) ? raw : {};
  const out = defaultOutboxTypes();
  OUTBOX_TYPES.forEach((key) => { out[key] = saved[key] !== false; });
  return out;
}
// Only the v2 payload is read here; v1 status filters are never consulted.
function loadOutboxFilters() {
  try {
    return normalizeOutboxTypes(JSON.parse(localStorage.getItem(OUTBOX_FILTERS_KEY) || "null"));
  } catch (e) {
    return defaultOutboxTypes();
  }
}
function saveOutboxFilters(types) {
  try {
    localStorage.setItem(OUTBOX_FILTERS_KEY, JSON.stringify(types));
    if (typeof localStorage.removeItem === "function") {
      localStorage.removeItem(OUTBOX_FILTERS_V1_KEY);
    }
  }
  catch (e) { /* localStorage blocked: the in-session choice still applies */ }
}
function outboxItemPassesFilters(m, types) {
  if (!m) return false;
  return outboxTypeOn(types, outboxItemType(m));
}
// Counts come from the fetched rows, never a server round trip. "Show all"
// exists only while at least one type is hidden.
function renderOutboxFilters(items) {
  const box = $("#outbox-filters");
  if (!box) return;
  const totals = {};
  (items || []).forEach((m) => {
    const key = outboxItemType(m);
    if (key) totals[key] = (totals[key] || 0) + 1;
  });
  box.innerHTML = "";
  OUTBOX_TYPES.forEach((key) => {
    const on = outboxTypeOn(state.outboxTypes, key);
    const chip = document.createElement("button");
    chip.type = "button";
    chip.className = "chip ob-chip " + key + (on ? " on" : "");
    chip.dataset.type = key;
    chip.setAttribute("aria-pressed", on ? "true" : "false");
    chip.title = (on ? "Hide " : "Show ") + outboxTypeLabel(key) + " rows";
    chip.textContent = outboxTypeLabel(key);
    const n = document.createElement("span");
    n.className = "n";
    n.textContent = String(totals[key] || 0);
    chip.appendChild(n);
    chip.onclick = () => {
      state.outboxTypes = normalizeOutboxTypes(state.outboxTypes);
      state.outboxTypes[key] = !on;
      saveOutboxFilters(state.outboxTypes);
      outboxSig = "";
      renderOutbox();
    };
    box.appendChild(chip);
  });
  if (!allOutboxTypeOn(state.outboxTypes)) {
    const reset = document.createElement("button");
    reset.type = "button";
    reset.className = "chip status reset";
    reset.dataset.typeReset = "all";
    reset.textContent = "Show all";
    reset.title = "Show every outbox row again";
    reset.onclick = () => {
      state.outboxTypes = defaultOutboxTypes();
      saveOutboxFilters(state.outboxTypes);
      outboxSig = "";
      renderOutbox();
    };
    box.appendChild(reset);
  }
}
// --8<-- end outbox-status:pure
state.outboxTypes = loadOutboxFilters();
// Applied before the first render, so saved chips paint directly and hidden
// delivery rows never flash on screen first.
state.outboxTypes = loadOutboxFilters();

// Delivery acks (kind "ack") live in the outbox table, not in messages, so
// the panel reads them from GET /api/outbox. A queued ack turns sent minutes
// after the answer, not seconds, so one read per 15s is plenty; the first
// call is immediate.
const OUTBOX_ACK_POLL_MS = 15000;
let outboxAcksAt = 0;
let outboxAcksPending = false;

function outboxAckRows() {
  const rows = Array.isArray(state.outboxAcks) ? state.outboxAcks : [];
  const seen = new Set();
  const out = [];
  rows.forEach((r) => {
    if (!r || typeof r !== "object") return;
    const messageId = typeof r.agent_message_id === "string" ? r.agent_message_id : "";
    // Every outbox row is one distinct email (ack vs completion notification);
    // retries update that row in place, so the outbox id keys each delivery.
    const rowId = r.id == null ? "outbox:" + (messageId || String(out.length)) : String(r.id);
    if (seen.has(rowId)) return;
    seen.add(rowId);
    const status = typeof r.status === "string" && /^[a-z][a-z0-9_]*$/.test(r.status)
      ? r.status : "ack";
    const kind = typeof r.kind === "string" ? r.kind : "";
    out.push({
      id: rowId,
      delivery: true,
      messageId: messageId || null,
      state: status,
      kind: kind,
      subject: typeof r.subject === "string" && r.subject
        ? r.subject : (kind === "ack" ? "delivery ack" : "outbox item"),
      recipient: typeof r.agent === "string" ? r.agent : "",
      created_at: typeof r.created_at === "string" ? r.created_at : "",
    });
  });
  return out;
}

async function loadOutboxAcks(force) {
  const now = Date.now();
  if (!force && now - outboxAcksAt < OUTBOX_ACK_POLL_MS) return;
  if (outboxAcksPending) return;
  outboxAcksPending = true;
  outboxAcksAt = now;
  try {
    const data = await api("/api/outbox?limit=50");
    state.outboxAcks = Array.isArray(data && data.items) ? data.items : [];
    renderOutbox();
  } catch (err) {
    // Retry on the next tick; a build without the route keeps its message rows.
    outboxAcksAt = 0;
    if (!state.outboxAcks.length && (!err || err.status !== 404)) {
      console.warn("outbox delivery acks unavailable: " + String((err && err.message) || err));
    }
  } finally {
    outboxAcksPending = false;
  }
}

function outboxItems() {
  const rows = (state.overview && state.overview.messages) || [];
  const items = rows.filter((m) => m && (m.state === "needs_input" ||
    m.category === "ack" || m.type === "ack"));
  // A message row already covers its own ack; add delivery-only rows once.
  const have = new Set(items.map((m) => m.id));
  outboxAckRows().forEach((r) => {
    if (have.has(r.id)) return;
    have.add(r.id);
    items.push(r);
  });
  return items.sort((a, b) =>
    String(b.created_at || "").localeCompare(String(a.created_at || "")));
}
function outboxSeen() {
  try {
    const raw = JSON.parse(localStorage.getItem(OUTBOX_SEEN_KEY) || "[]");
    return new Set(Array.isArray(raw) ? raw.filter((id) => typeof id === "string") : []);
  } catch (e) {
    return new Set();
  }
}
function markOutboxSeen(ids) {
  const seen = outboxSeen();
  (ids || []).forEach((id) => { if (id) seen.add(id); });
  try { localStorage.setItem(OUTBOX_SEEN_KEY, JSON.stringify(Array.from(seen).slice(-200))); }
  catch (e) { /* storage blocked: in-session emphasis only */ }
  outboxSig = ""; // seen changes repaint unread emphasis even with no new mail
}
function outboxUnseenNeeds() {
  const seen = outboxSeen();
  return outboxItems().filter((m) => m.state === "needs_input" && !seen.has(m.id));
}
function outboxVisibleHere() {
  const panel = $("#outbox-panel");
  return !!panel && !panel.classList.contains("hidden-panel") &&
         panelWorkspace("outbox") === dock.workspace;
}
// Attention has three destinations: the panel when it is on screen, the
// workspace tab when the panel lives elsewhere, and - when it is hidden or
// off this workspace - its Add Panel chip plus the menu button, which carries
// the same unseen-needs badge while the menu is closed. All are painted from
// the one unseen-needs list.
function applyOutboxAttention() {
  const needs = outboxUnseenNeeds().length;
  const home = panelWorkspace("outbox");
  const panel = $("#outbox-panel");
  if (panel) panel.classList.toggle("needs-alert", needs > 0 && outboxVisibleHere());
  document.querySelectorAll("#dock-workspaces [data-workspace]").forEach((btn) => {
    const flag = typeof workspaceNeedsFlag === "function"
      ? workspaceNeedsFlag(btn.dataset.workspace)
      : (needs > 0 && btn.dataset.workspace === home && dock.workspace !== home);
    btn.classList.toggle("needs", flag);
  });
  // The Add Panel menu carries the badge whenever Outbox is offered there;
  // the closed button mirrors it so a hidden Outbox cannot swallow the signal.
  const menuChip = Array.prototype.slice
    .call(document.querySelectorAll("#dock-pull .pull-tab"))
    .filter((el) => el.dataset.panel === "outbox")[0];
  if (menuChip) {
    menuChip.classList.toggle("needs", needs > 0);
    menuChip.textContent = needs
      ? panelName("outbox") + " · " + needs
      : panelName("outbox");
  }
  const addButton = $("#dock-add-panel");
  if (addButton) {
    const respondHidden = typeof respondHiddenAttention === "function" &&
      respondHiddenAttention();
    addButton.classList.toggle("needs", (needs > 0 && !outboxVisibleHere()) ||
                                         respondHidden);
  }
}
function focusOutbox() {
  // The outbox chip is global: the panel may be hidden on another workspace or
  // live there entirely. showPanel rehomes it here and clears the hide, so the
  // chip is never a no-op on stale layout state.
  showPanel("outbox");
  const panel = $("#outbox-panel");
  if (!panel) return;
  markOutboxSeen(outboxUnseenNeeds().map((m) => m.id));
  panel.classList.remove("needs-alert");
  if (typeof panel.scrollIntoView === "function") panel.scrollIntoView({ block: "nearest" });
  const first = panel.querySelector(".ob-item.needs") || panel.querySelector(".ob-item");
  if (first && typeof first.focus === "function") first.focus({ preventScroll: true });
  renderOutbox();
}
// Polling must never rebuild the list under a human who is typing an answer
// or has left unsaved text in it.
function outboxFocusHeld() {
  const panel = $("#outbox-panel");
  if (!panel) return false;
  const active = document.activeElement;
  if (active && panel.contains(active)) return true;
  const input = panel.querySelector(".ob-answer textarea");
  return !!(input && input.value.trim());
}
function openOutboxMessage(id, trigger) {
  markOutboxSeen([id]);
  openMessage(id, { trigger }).catch(() => {});
  renderOutbox();
}
function toggleOutboxAnswer(id) {
  outboxExpanded = outboxExpanded === id ? null : id;
  if (outboxExpanded) markOutboxSeen([id]);
  outboxSig = "";
  renderOutbox({ force: true });
}
async function loadOutboxAnswer(m) {
  const holder = document.querySelector('#outbox .ob-answer[data-id="' + m.id + '"]');
  if (!holder || outboxAnswerLoads.has(m.id)) return;
  outboxAnswerLoads.add(m.id);
  try {
    const data = await api("/api/messages/" + encodeURIComponent(m.id));
    if (outboxExpanded !== m.id) return;
    const full = (data && data.message) || m;
    const runs = (data && data.runs) || [];
    const result = runs.length ? runs[runs.length - 1].result : null;
    rememberAnswerDetail(full, result);
    holder.textContent = "";
    const form = answerFormElement(full, result, {
      onSent: (answeredId) => {
        outboxExpanded = null;
        markOutboxSeen([answeredId]);
        holder.textContent = "";
        const note = document.createElement("div");
        note.className = "ob-sent";
        note.textContent = "Answer sent";
        holder.appendChild(note);
        loadOverview();
      },
    });
    holder.appendChild(form.wrap);
  } catch (err) {
    holder.textContent = "could not load the question: " + String(err.message || err);
  } finally {
    outboxAnswerLoads.delete(m.id);
  }
}
function renderOutboxRow(m, seen) {
  const row = document.createElement("div");
  const target = m.delivery ? m.messageId : m.id;
  row.className = "ob-item" + (m.state === "needs_input" ? " needs" : "") +
                  (m.delivery ? " delivery" : (seen.has(m.id) ? "" : " unread"));
  row.dataset.id = m.id;
  if (target) row.tabIndex = 0;
  const subj = document.createElement("div");
  subj.className = "ob-subj";
  subj.textContent = m.subject || m.id;
  const meta = document.createElement("div");
  meta.className = "ob-meta";
  meta.appendChild(badge(m.state));
  const who = document.createElement("span");
  who.textContent = m.delivery
    ? (m.kind === "ack" ? "ack" : (m.kind || "outbox")) + (m.recipient ? " · " + m.recipient : "")
    : (m.recipient || "");
  meta.appendChild(who);
  const stamp = document.createElement("span");
  stamp.className = "spacer";
  stampAgo(stamp, m.created_at, "");
  meta.appendChild(stamp);
  if (target) {
    const link = document.createElement("a");
    link.className = "ob-link";
    link.href = "#message=" + encodeURIComponent(target);
    link.textContent = "Open";
    link.onclick = (e) => { e.preventDefault(); e.stopPropagation(); openOutboxMessage(target, row); };
    meta.appendChild(link);
  }
  row.append(subj, meta);
  if (m.state === "needs_input") {
    const answer = document.createElement("button");
    answer.type = "button";
    answer.className = "ob-answer-btn";
    answer.textContent = outboxExpanded === m.id ? "Close answer" : "Answer";
    answer.setAttribute("aria-expanded", outboxExpanded === m.id ? "true" : "false");
    answer.onclick = (e) => { e.stopPropagation(); toggleOutboxAnswer(m.id); };
    row.appendChild(answer);
    if (outboxExpanded === m.id) {
      const holder = document.createElement("div");
      holder.className = "ob-answer";
      holder.dataset.id = m.id;
      row.appendChild(holder);
    }
  }
  row.onclick = target ? () => openOutboxMessage(target, row) : null;
  row.onkeydown = (e) => {
    if (!target || (e.key !== "Enter" && e.key !== " ")) return;
    e.preventDefault();
    openOutboxMessage(target, row);
  };
  return row;
}
function outboxEmptyText(items, shown) {
  if (!items.length) return "no outbox mail yet";
  if (!anyOutboxTypeOn(state.outboxTypes)) {
    return "no filters selected — turn on a type filter";
  }
  return "no outbox mail for the selected types";
}
// Filtering never rebuilds rows, so an open answer form and anything typed in
// it survive a chip click; only the rendered rows and the empty hint change.
function applyOutboxFilterView(box, items, shown) {
  const ids = new Set((shown || []).map((m) => m.id));
  Array.prototype.forEach.call(box.querySelectorAll(".ob-item"), (row) => {
    row.hidden = !ids.has(row.dataset.id);
  });
  const old = box.querySelector(".ob-filter-empty");
  if (old) old.remove();
  if (!items.length || shown.length) return;
  const empty = document.createElement("div");
  empty.className = "empty ob-filter-empty";
  empty.textContent = outboxEmptyText(items, shown);
  box.appendChild(empty);
}
function renderOutbox(opts) {
  const force = !!(opts && opts.force);
  const box = $("#outbox");
  if (!box) return;
  applyOutboxAttention();
  const items = outboxItems();
  renderOutboxFilters(items);
  const shown = items.filter((m) => outboxItemPassesFilters(m, state.outboxTypes));
  const needs = items.filter((m) => m.state === "needs_input").length;
  const count = $("#outbox-count");
  if (count) {
    count.textContent = needs ? needs + " needs input" :
      (items.length ? items.length + " recent" : "");
  }
  const sig = items.map((m) => m.id + ":" + m.state + ":" + outboxItemType(m) +
                              ":" + (m.subject || "")).join("|");
  // Never rebuild under a form the human is using, and keep an open answer
  // form alive across polls while the row set is unchanged; the filtered view
  // still applies to the rows that are already in the DOM. An explicit open or
  // close click clears outboxSig, so it rebuilds and paints the answer slot.
  if (!force && (outboxFocusHeld() || (outboxExpanded && sig === outboxSig))) {
    applyOutboxFilterView(box, items, shown);
    return;
  }
  if (sig === outboxSig && !outboxExpanded) {
    applyOutboxFilterView(box, items, shown);
    return;
  }
  outboxSig = sig;
  const seen = outboxSeen();
  box.innerHTML = "";
  box.classList.remove("empty");
  if (!items.length) {
    const empty = document.createElement("div");
    empty.className = "empty";
    empty.textContent = "no outbox mail yet";
    box.appendChild(empty);
    return;
  }
  const shownIds = new Set(shown.map((m) => m.id));
  items.forEach((m) => {
    const row = renderOutboxRow(m, seen);
    if (!shownIds.has(m.id)) row.hidden = true;
    box.appendChild(row);
    if (outboxExpanded === m.id) loadOutboxAnswer(m);
  });
  applyOutboxFilterView(box, items, shown);
}
function initOutbox() {
  const head = document.querySelector("#outbox-panel .panel-head");
  if (head) {
    head.addEventListener("click", (e) => {
      if (e.target.closest("button, select, a")) return;
      if (outboxUnseenNeeds().length) focusOutbox();
    });
  }
  renderOutbox();
}

function ago(iso) {
  if (!iso) return "";
  const secs = Math.max(0, (Date.now() - Date.parse(iso)) / 1000);
  if (secs < 60) return Math.floor(secs) + "s";
  if (secs < 3600) return Math.floor(secs / 60) + "m";
  if (secs < 86400) return Math.floor(secs / 3600) + "h";
  return Math.floor(secs / 86400) + "d";
}

// Relative times stay live without a second data path: render the source ISO
// stamp into the node and let the 1s ticker re-format it from the DOM.
function stampAgo(el, iso, suffix) {
  suffix = suffix || "";
  if (iso) {
    el.dataset.ago = iso;
    el.dataset.agoSuffix = suffix;
    el.textContent = ago(iso) + suffix;
  } else {
    el.textContent = suffix;
  }
  return el;
}

function tickTimes() {
  const clock = $("#clock");
  if (clock) {
    clock.textContent = metricsZoneClock(new Date());
    // The first clock text can wrap the header onto another row; remeasure so
    // --header-h matches the painted header from the first second on.
    if (!tickTimes.measured) { tickTimes.measured = true; measureChrome(); }
  }
  document.querySelectorAll("[data-ago]").forEach((el) => {
    el.textContent = ago(el.dataset.ago) + (el.dataset.agoSuffix || "");
  });
  // Deferral countdowns tick the same way: the hold chip re-reads its
  // `not_before` instead of waiting for the next queue poll.
  document.querySelectorAll("[data-countdown]").forEach((el) => {
    el.textContent = queueHoldLabel(el.dataset.countdown, el.dataset.wake || "");
  });
}

// One ticker for the page: loadOverview may re-render nodes but never re-arms
// this, so polling cannot stack intervals.
let timeTicker = null;
function ensureTimeTicker() {
  tickTimes();
  if (!timeTicker) timeTicker = setInterval(tickTimes, 1000);
  return timeTicker;
}

// --8<-- restart-chip:pure
// Seconds -> the compact "12s"/"3m"/"2h"/"1d" used by the rest of the page.
function restartAge(seconds) {
  const secs = Math.max(0, Number(seconds) || 0);
  if (secs < 60) return Math.floor(secs) + "s";
  if (secs < 3600) return Math.floor(secs / 60) + "m";
  if (secs < 86400) return Math.floor(secs / 3600) + "h";
  return Math.floor(secs / 86400) + "d";
}

// Header chip fed by restart_pending on GET /api/state. A missing field (an
// older panel or a deploy that predates the API) and queued:false both mean
// "say nothing": the element is hidden, never emptied into a visible gap.
function renderRestartIndicator(pending) {
  const el = $("#restart-indicator");
  if (!el) return;
  if (!pending || pending.queued !== true) {
    el.hidden = true;
    el.textContent = "";
    el.title = "";
    return;
  }
  const target = String(pending.target || "supervisor");
  const reason = String(pending.reason || "no reason given");
  let age = "";
  if (pending.requested_at) {
    age = restartAge((Date.now() - Date.parse(pending.requested_at)) / 1000) + " ago";
  } else if (typeof pending.age_seconds === "number") {
    age = restartAge(pending.age_seconds) + " ago";
  }
  // Target and age are on the visible label: a title tooltip is unreachable
  // on touch, and the header must still say which restart and how long.
  el.textContent = "Restart queued · " + target + (age ? " · " + age : "");
  el.title = "Restart queued for the " + target + ": " + reason +
             (age ? " (" + age + ")" : "");
  el.hidden = false;
}
// --8<-- end restart-chip:pure

// --8<-- deploy-release:pure
// Header chip fed by `deploy` on GET /api/state. Deployed identity is the
// live release from runtime/releases/current; in_progress is true only while
// a real apply/rollback holds the apply lock. Failed or missing state clears
// the deploying tone and falls back to the live release (or hides the chip).
function deployReleaseShort(value) {
  const text = String(value || "");
  return text ? text.slice(0, 7) : "";
}

function deployReleaseView(deploy) {
  if (!deploy || typeof deploy !== "object") return null;
  const deployed = deploy.deployed || null;
  const apply = deploy.deploy || null;
  const live = deployed && deployed.release ? String(deployed.release) : "";
  const target = apply && apply.release ? String(apply.release) : "";
  if (deploy.in_progress || deploy.state === "in_progress") {
    const operation = apply && apply.operation === "rollback"
      ? "rolling back " : "deploying ";
    const name = deployReleaseShort(target) || "…";
    const parts = [];
    if (apply && apply.started_at) parts.push("started " + apply.started_at);
    if (apply && apply.status) parts.push("status " + apply.status);
    if (apply && apply.activated_at) parts.push("activated " + apply.activated_at);
    const title = (operation + (target || "release")).trim() +
      (parts.length ? " · " + parts.join(" · ") : "");
    return { text: operation + name, title, deploying: true };
  }
  if (live) {
    const details = [];
    if (deployed.sha && deployed.sha !== live) {
      details.push("commit " + deployed.sha);
    }
    if (deployed.activated_at) details.push("activated " + deployed.activated_at);
    if (deployed.created_at) details.push("created " + deployed.created_at);
    const title = "Deployed release " + live +
      (details.length ? " · " + details.join(" · ") : "");
    return { text: "release " + deployReleaseShort(live), title,
             deploying: false };
  }
  return null;
}

function renderDeployRelease(deploy) {
  const el = $("#deploy-release");
  if (!el) return;
  const view = deployReleaseView(deploy);
  if (!view) {
    el.hidden = true;
    el.textContent = "";
    el.title = "";
    el.removeAttribute("aria-label");
    if (el.classList) el.classList.remove("deploying");
    return;
  }
  el.textContent = view.text;
  el.title = view.title;
  el.setAttribute("aria-label", view.title);
  if (el.classList) el.classList.toggle("deploying", view.deploying === true);
  el.hidden = false;
}
// --8<-- end deploy-release:pure

// The chips ride the same 3s cadence as the overview poll. A failed or absent
// /api/state keeps the last known chip instead of flickering it away.
async function loadState() {
  try {
    const data = await api("/api/state");
    renderRestartIndicator(data && data.restart_pending);
    renderDeployRelease(data && data.deploy);
  } catch (err) {
    /* advisory only: an older panel may not serve /api/state at all */
  }
}

function badge(text) {
  const el = document.createElement("span");
  el.className = "badge " + esc(text);
  el.textContent = text;
  return el;
}

// --8<-- agent-row:pure
// o.active is ordered by the server, most recently started first, so the first
// entry for an agent is the run a click should open when several are running.
function activeRunFor(name, active) {
  return (active || []).find((r) => r.agent === name && r.run_id) || null;
}

function renderAgentRow(a, active) {
  const row = document.createElement("div");
  row.className = "agent";
  const name = document.createElement("div");
  name.className = "name";
  name.textContent = a.name;
  const role = document.createElement("div");
  role.className = "role";
  role.textContent = a.role || "agent";
  const st = document.createElement("div");
  st.className = "state s-" + a.state;
  st.textContent = a.state + (a.queued ? " · " + a.queued + " queued" : "");
  row.append(name, role, st);
  // Only a human click on a row with a running run opens it; polling never
  // links a row to a run (see the sticky selection block below).
  const run = activeRunFor(a.name, active);
  if (run) {
    const open = () => openRun(run.run_id, { trigger: row });
    row.classList.add("has-run");
    row.setAttribute("role", "button");
    row.tabIndex = 0;
    row.title = "Open run: " + (run.subject || run.message_id || run.run_id);
    row.onclick = open;
    row.onkeydown = (ev) => {
      if (ev.key === "Enter" || ev.key === " " || ev.key === "Spacebar") {
        ev.preventDefault();
        open();
      }
    };
  }
  return row;
}
// --8<-- end agent-row:pure

// --8<-- active-summary:pure
// Active lists RUNS, one row per live run; the queue header's "N running"
// counts AGENTS whose message state is 'running'. An agent can hold more than
// one live run while it finishes a previous turn, so the numbers legitimately
// differ. Spell both out so neither count looks like a miscount.
// A run row can outlive its work: the message may already be terminal while
// the row still says status='running'. The overview window carries the message
// state, so that state is the authority whenever the message is known. A row
// whose message is not in the window (or that has no message_id) falls back to
// the reaper's cutoff (stale_after): an old or missing heartbeat means the
// worker is gone. Neither kind is live work, so both are dropped from Active;
// the header still counts them so the total is never silently wrong.
const FINISHED_MESSAGE_STATES = {
  done: 1, user_review: 1, needs_input: 1, failed: 1, dead: 1, cancelled: 1,
};
function messageStates(messages) {
  const out = {};
  (messages || []).forEach((m) => {
    if (m && m.id) out[m.id] = m.state;
  });
  return out;
}
function isStaleRun(run, staleAfter) {
  if (!staleAfter) return false;
  return !run.heartbeat_at || run.heartbeat_at < staleAfter;
}
// "live" renders; "finished" and "stale" are counted but hidden.
function activeRunState(run, staleAfter, states) {
  if (!run) return "finished";
  if (run.status && run.status !== "running") return "finished";
  const message = states ? states[run.message_id] : undefined;
  if (message && FINISHED_MESSAGE_STATES[message]) return "finished";
  if (isStaleRun(run, staleAfter)) return "stale";
  return "live";
}
function activeLiveRows(active, staleAfter, messages) {
  const states = messageStates(messages);
  return (active || []).filter((r) => activeRunState(r, staleAfter, states) === "live");
}
function activeSummary(active, staleAfter, messages) {
  const states = messageStates(messages);
  const rows = active || [];
  const live = [];
  let finished = 0;
  let stale = 0;
  rows.forEach((r) => {
    const s = activeRunState(r, staleAfter, states);
    if (s === "live") live.push(r);
    else if (s === "finished") finished += 1;
    else stale += 1;
  });
  const hidden = (finished ? " · " + finished + " finished" : "") +
                 (stale ? " · " + stale + " stale" : "");
  if (!live.length) return (finished || stale) ? "0 runs" + hidden : "";
  const agents = new Set(live.map((r) => r.agent)).size;
  return live.length + (live.length === 1 ? " run" : " runs") + " · " +
         agents + (agents === 1 ? " agent" : " agents") + hidden;
}
// --8<-- end active-summary:pure

// --8<-- inbox-load:pure
// Read the rows a narrowed status filter needs. Every call bumps seq, so a
// response whose filter is no longer active is dropped instead of painting a
// stale list; on error the last good rows stay put. Resolves true when the
// fetched set is the one the current filters asked for.
async function loadInboxRows() {
  const statuses = state.statuses;
  const categories = state.categories;
  const seq = ++state.inbox.seq;
  const query = inboxQuery(statuses, categories, INBOX_CAP);
  if (!query) {
    state.inbox.rows = null;
    state.inbox.total = 0;
    state.inbox.error = false;
    return false;
  }
  try {
    const data = await api(query);
    if (seq !== state.inbox.seq) return false;
    state.inbox.rows = Array.isArray(data && data.messages) ? data.messages : [];
    state.inbox.total = inboxMatchTotal(
      state.overview && state.overview.categories, statuses, categories);
    state.inbox.error = false;
    return true;
  } catch (err) {
    if (seq !== state.inbox.seq) return false;
    state.inbox.error = true;
    return false;
  }
}
// One path for every filter gesture: paint what is already on screen (the
// rows are re-filtered client-side), then reconcile with the route. The
// poll calls loadInboxRows directly, so neither path owns the other.
function applyInboxFilters() {
  loadInboxRows().then((applied) => {
    if (applied) renderOverview();
  }).catch(() => { /* loadInboxRows keeps the last good list */ });
  renderOverview();
}
// --8<-- end inbox-load:pure

function renderOverview() {
  const o = state.overview;
  if (!o) return;
  const health = $("#health");
  health.textContent = o.supervisor.pid ? "supervisor " + o.supervisor.pid : "supervisor offline";
  health.className = "pill " + (o.supervisor.pid ? "ok" : "bad");

  const live = activeLiveRows(o.active, o.stale_after, o.messages);
  const agents = $("#agents");
  agents.innerHTML = "";
  o.agents.forEach((a) => agents.appendChild(renderAgentRow(a, live)));
  if (!o.agents.length) agents.innerHTML = '<div class="empty">no agents</div>';

  const active = $("#active");
  const activeTotal = $("#active-total");
  if (activeTotal) activeTotal.textContent = activeSummary(o.active, o.stale_after, o.messages);
  active.innerHTML = "";
  live.forEach((r) => {
    const el = document.createElement("div");
    el.className = "active-run";
    el.innerHTML = '<span class="t">' + escHtml(r.agent) + "</span> · " + escHtml(r.subject || r.message_id) + " ";
    const age = document.createElement("span");
    age.className = "dim";
    el.append(stampAgo(age, r.started_at));
    el.onclick = () => openRun(r.run_id, { trigger: el });
    active.appendChild(el);
  });
  if (!live.length) active.innerHTML = '<div class="empty">nothing running</div>';

  renderFilters();

  const list = $("#messages");
  list.innerHTML = "";
  // With every status off the list says so instead of falling back to
  // "everything"; category visibility composes with the status axis.
  const statusesOn = anyStatusOn(state.statuses);
  const narrowed = inboxStatusesNarrowed(state.statuses);
  // A narrowed filter reads its own /api/messages set; the all-on view keeps
  // the newest-150 overview slice.
  const base = inboxSource(o.messages, state.statuses, state.inbox.rows);
  const shown = statusesOn
    ? base.filter((m) => messagePassesFilters(m, state.statuses) &&
                         messagePassesCategory(m, state.categories))
    : [];
  shown.forEach((m) => {
    const el = document.createElement("div");
    el.className = "msg" + (m.id === state.messageId ? " sel" : "") +
      (m.state === "needs_input" ? " needs-input" : "") +
      (m.state === "user_review" ? " user-review" : "");
    const subj = document.createElement("div");
    subj.className = "subj";
    subj.textContent = m.subject;
    const meta = document.createElement("div");
    meta.className = "meta";
    meta.append(badge(m.state));
    const catKey = categoryKey(m.category);
    const cat = badge(catKey);
    cat.className += " cat " + catKey;
    // The badge is the hide control: clicking it hides that category and the
    // row leaves the list. Keyboard gets the same toggle.
    cat.setAttribute("role", "button");
    cat.tabIndex = 0;
    cat.title = "Hide " + catKey + " messages";
    cat.setAttribute("aria-label", "Hide " + catKey + " messages");
    const toggleCategory = () => {
      state.categories[catKey] = !categoryOn(state.categories, catKey);
      saveCategoryFilters(state.categories);
      applyInboxFilters();
    };
    cat.onclick = (ev) => { ev.stopPropagation(); toggleCategory(); };
    cat.onkeydown = (ev) => {
      if (ev.key !== "Enter" && ev.key !== " ") return;
      ev.preventDefault();
      ev.stopPropagation();
      toggleCategory();
    };
    meta.append(cat);
    const to = document.createElement("span");
    to.textContent = "→ " + m.recipient;
    const when = document.createElement("span");
    stampAgo(when, m.created_at, " ago");
    meta.append(to, when);
    el.append(subj, meta);
    el.onclick = () => openMessage(m.id, { trigger: el });
    list.appendChild(el);
  });
  if (!shown.length) {
    const empty = document.createElement("div");
    empty.className = "empty";
    empty.textContent = !statusesOn
      ? "no filters selected — turn on a status filter"
      : narrowed && !state.inbox.rows
        ? (state.inbox.error
            ? "could not load matching messages"
            : "loading matching messages…")
        : !base.length
          ? "inbox empty"
          : !allCategoriesOn(state.categories)
            ? "no categories visible — restore categories"
            : "inbox empty";
    list.appendChild(empty);
  }
  // Never truncate silently: a narrowed filter that matched more rows than the
  // cap renders says how many it is showing of how many matched.
  const noteText = statusesOn && narrowed ? inboxSliceNote(state.inbox, shown.length) : "";
  if (noteText) {
    const note = document.createElement("div");
    note.className = "inbox-note";
    note.textContent = noteText;
    list.appendChild(note);
  }

  const to = $("#to");
  if (to.options.length !== o.agents.length) {
    to.innerHTML = "";
    o.agents.forEach((a) => {
      const opt = document.createElement("option");
      opt.value = a.name;
      opt.textContent = a.name;
      to.appendChild(opt);
    });
  }
  ensureTimeTicker();
  if (typeof renderRespond === "function") renderRespond();
}

function renderFilters() {
  const o = state.overview;
  const box = $("#filters");
  if (!o) return;
  const statusTotals = {};
  (o.categories || []).forEach((c) => {
    const key = statusKey(c.state);
    if (key) statusTotals[key] = (statusTotals[key] || 0) + c.n;
  });
  box.innerHTML = "";
  // Status toggles: independent of each other.
  STATUS_FILTERS.forEach(([key, label]) => {
    const chip = document.createElement("button");
    chip.type = "button";
    chip.className = "chip status" + (statusOn(state.statuses, key) ? " on" : "");
    chip.dataset.status = key;
    chip.setAttribute("aria-pressed", statusOn(state.statuses, key) ? "true" : "false");
    chip.innerHTML = escHtml(label) + '<span class="n">' + escHtml(statusTotals[key] || 0) + "</span>";
    chip.onclick = () => {
      state.statuses[key] = !statusOn(state.statuses, key);
      saveStatusFilters(state.statuses);
      applyInboxFilters();
    };
    box.appendChild(chip);
  });
  // Only once something is hidden: one click restores the default chip set.
  if (!allStatusOn(state.statuses)) {
    const reset = document.createElement("button");
    reset.type = "button";
    reset.className = "chip status reset";
    reset.dataset.statusReset = "all";
    reset.textContent = "Show all";
    reset.title = "Show every status again";
    reset.onclick = () => {
      state.statuses = defaultStatuses();
      saveStatusFilters(state.statuses);
      applyInboxFilters();
    };
    box.appendChild(reset);
  }
  // Category rows are hidden from their badges, so there is no chip bar: the
  // single restore control exists only while at least one category is hidden.
  const hiddenCats = hiddenCategories(state.categories);
  if (hiddenCats.length) {
    const restore = document.createElement("button");
    restore.type = "button";
    restore.className = "chip category-restore";
    restore.dataset.catRestore = "all";
    restore.textContent = hiddenCats.length + " hidden";
    restore.title = "Show every category again";
    restore.onclick = () => {
      state.categories = defaultCategories();
      saveCategoryFilters(state.categories);
      applyInboxFilters();
    };
    box.appendChild(restore);
  }
}

// --8<-- queue-defer:pure
// Per-task "Defer to Non-Peak Time" (S3 contract, isolated here). The queue
// payload advertises support once: `defer: true` (or capabilities.defer), or
// any item carrying `deferrable: true` / `deferred_until`. A queued item that
// is held carries `deferred_until` (ISO-8601 UTC) and/or `deferred: true`;
// `defer_reason` is the server's short explanation. `deferrable: false` means
// the server refuses the action for that row. No advertised support => older
// server => no defer button anywhere.
function queueDeferSupported(data) {
  if (!data || typeof data !== "object") return false;
  if (data.defer === true) return true;
  const caps = data.capabilities && typeof data.capabilities === "object"
    ? data.capabilities : {};
  if (caps.defer === true || caps.deferred === true) return true;
  return (Array.isArray(data.agents) ? data.agents : []).some((a) =>
    a && (Array.isArray(a.items) ? a.items : []).some(
      (m) => m && (m.deferrable === true || m.deferred === true ||
        m.deferred_until != null)));
}
function queueDeferWake(value) {
  return value ? fmtMBT(value, "datetime") : "";
}
function queueDeferModel(item) {
  const m = item && typeof item === "object" ? item : {};
  const raw = String(m.deferred_until || m.defer_until || "");
  const deferred = !!raw || m.deferred === true;
  return {
    actionable: m.deferrable !== false,
    deferred: deferred,
    // The raw instant is kept so the chip can count down against it.
    notBefore: raw,
    wake: queueDeferWake(raw),
    reason: deferred ? String(m.defer_reason || "") : "",
  };
}
// --8<-- end queue-defer:pure

// --8<-- queue-age:pure
// A deferred queue must read as deferred: a held row counts down to its
// `not_before` (the payload's `deferred_until`) and the header strip carries
// the oldest queued age, so a queue that is waiting looks like one.
function queueAgeLabel(seconds) {
  const secs = Math.max(0, Math.floor(Number(seconds) || 0));
  if (secs < 60) return secs + "s";
  if (secs < 3600) return Math.floor(secs / 60) + "m";
  if (secs < 86400) return Math.floor(secs / 3600) + "h";
  return Math.floor(secs / 86400) + "d";
}
// `in 45s` / `in 3m` / `in 2h 05m` / `in 1d 03h`; a past or unparsable
// instant has nothing to count down to, so it renders nothing.
function queueCountdown(notBefore, now) {
  const at = Date.parse(String(notBefore || ""));
  if (!Number.isFinite(at)) return "";
  const from = now == null ? Date.now() : Number(now);
  if (!Number.isFinite(from)) return "";
  const secs = Math.ceil((at - from) / 1000);
  if (secs <= 0) return "";
  if (secs < 60) return "in " + secs + "s";
  if (secs < 3600) return "in " + Math.ceil(secs / 60) + "m";
  if (secs < 86400) {
    const mins = Math.floor((secs % 3600) / 60);
    return "in " + Math.floor(secs / 3600) + "h" + (mins ? " " + String(mins).padStart(2, "0") + "m" : "");
  }
  const hours = Math.floor((secs % 86400) / 3600);
  return "in " + Math.floor(secs / 86400) + "d" + (hours ? " " + hours + "h" : "");
}
function queueHoldLabel(notBefore, wake, now) {
  const when = queueCountdown(notBefore, now) || String(wake || "");
  return when ? "deferred · " + when : "deferred";
}
// The header names the oldest queued age as `oldest_queued_seconds` (the
// gauge /api/metrics already reports). A payload without it still lists each
// agent's items oldest-first, so the first queued row's `created_at` gives
// the same figure. No queued row anywhere means no age to show.
function oldestQueuedSeconds(queue, metricsRaw) {
  for (const source of [queue, metricsRaw]) {
    const sent = source && source.oldest_queued_seconds != null
      ? Number(source.oldest_queued_seconds) : NaN;
    if (Number.isFinite(sent)) return Math.max(0, Math.floor(sent));
  }
  let oldest = null;
  const agents = Array.isArray(queue && queue.agents) ? queue.agents : [];
  agents.forEach((a) => {
    (Array.isArray(a && a.items) ? a.items : []).forEach((m) => {
      if (!m || m.state !== "queued") return;
      const at = Date.parse(String(m.created_at || ""));
      if (Number.isFinite(at) && (oldest == null || at < oldest)) oldest = at;
    });
  });
  return oldest == null ? null : Math.max(0, Math.floor((Date.now() - oldest) / 1000));
}
// --8<-- end queue-age:pure
const queueDeferEndpoint = (id) =>
  "/api/queue/" + encodeURIComponent(String(id)) + "/defer";
function queueDeferControl(m) {
  const model = queueDeferModel(m);
  if (model.deferred) {
    const wrap = document.createElement("span");
    wrap.className = "q-defer-wrap";
    const chip = document.createElement("span");
    chip.className = "badge deferred";
    chip.textContent = queueHoldLabel(model.notBefore, model.wake);
    // A held row counts down against its `not_before`; the 1s ticker
    // re-formats the chip from the DOM instead of a second queue read.
    if (queueCountdown(model.notBefore)) {
      chip.dataset.countdown = model.notBefore;
      if (model.wake) chip.dataset.wake = model.wake;
    }
    chip.title = model.reason ||
      ("Held until the next off-peak window" + (model.wake ? " (" + model.wake + ")" : ""));
    const clear = document.createElement("button");
    clear.type = "button";
    clear.className = "q-defer";
    clear.textContent = "Clear defer";
    clear.title = "Release this task into the normal queue";
    clear.onclick = (e) => { e.stopPropagation(); setQueueDefer(m.id, false, clear); };
    wrap.append(chip, clear);
    return wrap;
  }
  if (!model.actionable || m.state !== "queued") return null;
  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = "q-defer";
  btn.textContent = "Defer to non-peak";
  btn.title = "Hold this task until the next off-peak window";
  btn.onclick = (e) => { e.stopPropagation(); setQueueDefer(m.id, true, btn); };
  return btn;
}
async function setQueueDefer(id, defer, btn) {
  if (!id) return;
  if (btn) btn.disabled = true;
  try {
    await post(queueDeferEndpoint(id), { deferred: !!defer });
  } catch (err) {
    if (btn) {
      btn.disabled = false;
      btn.title = "Defer update failed: " + (err.message || err);
    }
    return;
  }
  await loadQueue();
}
// Queue visibility panel. The supervisor exposes read-only GET /api/queue
// (ops-owned, contract frozen):
//   {ts, capacity, agents: [{name, role, state, limit, running, queued,
//     needs_input, dead, items: [{id, subject, state, type, priority,
//     project, created_at}]}]}
// `items` is oldest-first (default 20 per agent, per-agent limit 1). One fetch
// feeds the whole panel: no per-agent fan-out. When the endpoint is absent, or
// answers an older shape, we normalise what we got and fall back to deriving
// the same shape from /api/overview so the panel is never blank.
function queueFromOverview(o) {
  const items = {};
  (o.messages || []).forEach((m) => {
    if (!["queued", "claimed", "needs_input", "user_review"].includes(m.state)) return;
    (items[m.recipient] = items[m.recipient] || []).push(m);
  });
  return {
    derived: true,
    agents: (o.agents || []).map((a) => ({
      name: a.name,
      role: a.role,
      state: a.state,
      limit: 1,
      running: activeLiveRows(o.active, o.stale_after, o.messages)
        .filter((r) => r.agent === a.name).length,
      queued: a.queued || 0,
      needs_input: a.needs_input || 0,
      dead: a.dead || 0,
      items: (items[a.name] || []).slice().sort((x, y) => Date.parse(x.created_at) - Date.parse(y.created_at)),
    })),
  };
}

// --8<-- queue-run-order:pure
// Queued rows read in the order the supervisor will claim them
// (inbox.claim_next: priority DESC, created_at ASC, skipping rows whose
// not_before lies in the future). A running row is pinned first: it is already
// executing, not waiting in the queue. Deferred rows sort after ready work,
// soonest wake first. Other non-queued rows (needs_input, user_review, dead)
// keep their trailing group and stay styled apart.
const QUEUE_PRIORITY_RANK = { urgent: 3, high: 2, normal: 1, low: 0 };
const QUEUE_PRIORITY_NUM = { 0: "low", 1: "normal", 2: "high", 3: "urgent" };
const QUEUE_PRIORITY_CHIP = { urgent: "Urgent", high: "High", low: "Low" };
const QUEUE_NON_RUNNABLE = ["needs_input", "user_review", "dead", "claimed"];

// API rows carry priority as an integer (0 low .. 3 urgent); name strings are
// accepted too. Absent or unknown values fall back to normal.
function queuePriorityKey(value) {
  if (typeof value === "number" || (typeof value === "string" && /^\s*\d+\s*$/.test(value))) {
    const mapped = QUEUE_PRIORITY_NUM[Number(value)];
    if (mapped) return mapped;
  }
  const key = String(value == null ? "" : value).trim().toLowerCase();
  return key && Object.prototype.hasOwnProperty.call(QUEUE_PRIORITY_RANK, key)
    ? key : "normal";
}
function queuePriorityChip(m) {
  const key = queuePriorityKey(m && m.priority);
  const label = QUEUE_PRIORITY_CHIP[key] || "";
  const rank = QUEUE_PRIORITY_RANK[key];
  return {
    key: key,
    rank: rank,
    label: label,
    className: label ? "q-pri " + key : "q-pri",
    title: rank > 1 ? label + " priority" : (rank < 1 ? "Low priority" : "Normal priority"),
  };
}
function queueWakeMs(m) {
  const raw = m && (m.deferred_until != null ? m.deferred_until : m.defer_until);
  if (raw == null || raw === "") return null;
  const at = Date.parse(String(raw));
  return Number.isFinite(at) ? at : null;
}
function queueIsHeld(m, nowMs) {
  if (!m || m.state !== "queued") return false;
  const wake = queueWakeMs(m);
  if (wake == null || wake <= nowMs) return false;
  return true;
}
function queueOrderItems(items, now) {
  const nowMs = now == null ? Date.now() : Number(now);
  const rows = (Array.isArray(items) ? items : []).filter((m) => m && typeof m === "object");
  const indexed = rows.map((m, index) => ({ m: m, index: index }));
  const key = (row) => {
    const m = row.m;
    const state = String(m.state || "queued");
    const rank = QUEUE_PRIORITY_RANK[queuePriorityKey(m.priority)];
    const created = Date.parse(String(m.created_at || ""));
    const ts = Number.isFinite(created) ? created : Number.MAX_SAFE_INTEGER;
    const id = String(m.id || "");
    if (state === "running") {
      // Already executing: pinned above every queued row, oldest start first.
      return [0, ts, id, row.index];
    }
    let bucket = 3;
    if (state === "queued") bucket = queueIsHeld(m, nowMs) ? 2 : 1;
    if (bucket === 2) {
      // Held rows wake in not_before order; priority breaks ties only.
      return [bucket, queueWakeMs(m), -rank, ts, id, row.index];
    }
    return [bucket, bucket === 1 ? -rank : 0, ts, id, row.index];
  };
  return indexed
    .map((row) => ({ row: row, k: key(row) }))
    .sort((a, b) => {
      const len = Math.max(a.k.length, b.k.length);
      for (let i = 0; i < len; i += 1) {
        const av = a.k[i], bv = b.k[i];
        if (av === bv) continue;
        if (typeof av === "number" && typeof bv === "number") return av - bv;
        return String(av).localeCompare(String(bv));
      }
      return a.row.index - b.row.index;
    })
    .map((entry) => entry.row.m);
}
function queueRunOrder(agent, now) {
  const queued = Number(agent && agent.queued) || 0;
  return queueOrderItems((agent && Array.isArray(agent.items)) ? agent.items : [], now)
    .filter((m) => String(m.state || "queued") === "queued").length;
}
function queueItemClass(m, now) {
  const state = String((m && m.state) || "queued");
  if (state === "running") return "q-item q-running state-running";
  if (QUEUE_NON_RUNNABLE.includes(state)) return "q-item q-non-runnable state-" + state;
  if (queueIsHeld(m, now == null ? Date.now() : Number(now))) return "q-item q-deferred";
  return "q-item q-runnable";
}
// --8<-- end queue-run-order:pure
// --8<-- queue-summary:pure
// Tolerate older/partial /api/queue answers: an agents map (name -> count), a
// bare array, or rows missing `items`/`queued`. Everything read below is
// coerced, so an unforeseen shape renders as counts instead of throwing.
function normalizeQueue(raw) {
  const data = raw && typeof raw === "object" ? raw : {};
  let agents = data.agents;
  if (agents && !Array.isArray(agents) && typeof agents === "object") {
    agents = Object.entries(agents).map(([name, value]) => (
      value && typeof value === "object" ? Object.assign({ name }, value)
                                         : { name, queued: Number(value) || 0 }
    ));
  }
  return {
    ts: data.ts,
    capacity: num(data.capacity, 0),
    agents: (Array.isArray(agents) ? agents : []).filter((a) => a && typeof a === "object").map((a) => {
      const items = Array.isArray(a.items) ? a.items : [];
      return Object.assign({}, a, {
        items: items,
        queued: Number.isFinite(Number(a.queued)) ? Number(a.queued) : items.length,
      });
    }),
  };
}

// Shared numbers for the queue panel and the tab title. One normalisation
// path, so the two can never disagree.
function queueCounts(raw) {
  const data = normalizeQueue(raw);
  return {
    data: data,
    total: data.agents.reduce((n, a) => n + (Number(a.queued) || 0), 0),
    running: data.agents.reduce((n, a) => n + (Number(a.running) || 0), 0),
    attention: data.agents.reduce((n, a) => n + (Number(a.needs_input) || 0), 0),
  };
}

// A card earns a row only when it has work to show: queued items, a running
// slot, or any listed row (input/review/dead). Idle agents stay in the
// /api/queue payload — the panel is a work list, not a roster — and come back
// on the next poll as soon as one item lands.
function queueAgentHasWork(agent) {
  if (!agent || typeof agent !== "object") return false;
  const busy = ["queued", "running", "needs_input", "user_review", "dead"]
    .some((key) => (Number(agent[key]) || 0) > 0);
  return busy || (Array.isArray(agent.items) && agent.items.length > 0);
}

// Tab title: the queue panel summary on one line so the tab is useful at a
// glance while the page is inactive. Zero parts are dropped (a clear queue
// must never read "0 queued"), so the suffix never dangles a separator.
// Capacity counts agent slots, not tasks, so it is deliberately absent here
// and in the header strip; the /api/queue payload still carries it.
// Values are numbers only and assigned as text, never interpolated as HTML.
function queueTitle(raw) {
  const counts = queueCounts(raw);
  const parts = [];
  if (counts.total) parts.push(counts.total + " queued");
  if (counts.running) parts.push(counts.running + " running");
  if (counts.attention) parts.push(counts.attention + " needs input");
  return parts.length ? "Agent Supervisor - " + parts.join(" · ") : "Agent Supervisor";
}
// --8<-- end queue-summary

// --8<-- queue-order:pure
// Per-agent queue layout lives apart from the panel dock state: collapsing or
// moving one agent must never touch dock.order. Both keys are additive, so a
// profile without them keeps today's queued-desc sort and every group open.
const QUEUE_ORDER_KEY = "agents.queue-order.v1";
const QUEUE_COLLAPSED_KEY = "agents.queue-collapsed.v1";

// Saved order is a plain list of agent names. Anything else degrades to "no
// manual order"; blanks and duplicates are dropped so one bad write cannot
// shadow an agent forever.
function queueOrderList(raw) {
  if (!Array.isArray(raw)) return [];
  const out = [];
  raw.forEach((value) => {
    const name = typeof value === "string" ? value.trim() : "";
    if (name && !out.includes(name)) out.push(name);
  });
  return out;
}

// Manual order wins for the agents it names; the rest keep the familiar
// queued-desc, then name order, and append below them.
function orderQueueAgents(agents, order) {
  const rows = (Array.isArray(agents) ? agents : []).filter((a) => a && typeof a === "object");
  const rank = queueOrderList(order);
  const taken = [];
  const out = [];
  rank.forEach((name) => {
    const hit = rows.find((a) => String(a.name) === name);
    if (hit && !taken.includes(hit)) { out.push(hit); taken.push(hit); }
  });
  rows.filter((a) => !taken.includes(a))
      .sort((a, b) => (Number(b.queued) || 0) - (Number(a.queued) || 0) ||
                       String(a.name).localeCompare(String(b.name)))
      .forEach((a) => out.push(a));
  return out;
}

function queueCollapsedMap(raw) {
  const out = {};
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return out;
  Object.keys(raw).forEach((name) => { if (raw[name] === true) out[name] = true; });
  return out;
}

function queueIsCollapsed(map, name) {
  return !!(map && map[String(name)] === true);
}

// Expansion state is per-agent and follows the agent across redraws. The list
// now renders every returned item; the state is kept for older callers.
function queueIsExpanded(name) {
  return !!(state.queueExpanded && state.queueExpanded[String(name)] === true);
}

// The reorder buttons work on the names currently on screen, so a move can
// never jump over an agent that is not rendered. Boundaries are a no-op.
function moveQueueName(names, name, delta) {
  const seq = queueOrderList(names);
  const index = seq.indexOf(name);
  const next = index + delta;
  if (index < 0 || next < 0 || next >= seq.length) return seq;
  seq.splice(next, 0, seq.splice(index, 1)[0]);
  return seq;
}
// --8<-- end queue-order

const queuePrefs = { order: [], collapsed: {} };
function loadQueuePrefs() {
  try {
    queuePrefs.order = queueOrderList(JSON.parse(localStorage.getItem(QUEUE_ORDER_KEY) || "null"));
    queuePrefs.collapsed = queueCollapsedMap(JSON.parse(localStorage.getItem(QUEUE_COLLAPSED_KEY) || "null"));
  } catch (e) { /* localStorage blocked: defaults keep the old sort */ }
}
function saveQueuePrefs() {
  try {
    localStorage.setItem(QUEUE_ORDER_KEY, JSON.stringify(queuePrefs.order));
    localStorage.setItem(QUEUE_COLLAPSED_KEY, JSON.stringify(queuePrefs.collapsed));
  } catch (e) { /* ignore */ }
}
function queueCard(name) {
  const box = $("#queue");
  if (!box) return null;
  return Array.prototype.find.call(box.querySelectorAll(".q-agent"),
    (el) => el.dataset.agent === name) || null;
}
// Re-rendering is how count chips and residual notes stay truthful; put focus
// back on the control the keyboard user just pressed, falling back to the
// card toggle instead of dropping focus to <body>.
function queueRedraw(focusName, focusClass) {
  if (state.queueRaw) renderQueue(state.queueRaw);
  if (!focusName || !focusClass) return;
  const card = queueCard(focusName);
  if (!card) return;
  const chain = [focusClass, ".q-toggle"];
  for (let i = 0; i < chain.length; i += 1) {
    const btn = card.querySelector(chain[i]);
    if (btn && !btn.disabled) { btn.focus({ preventScroll: true }); return; }
  }
}
function queueNames() {
  const box = $("#queue");
  if (!box) return [];
  return Array.prototype.map.call(box.querySelectorAll(".q-agent"), (el) => el.dataset.agent);
}
function dropQueueAgent(source, target) {
  const names = queueNames();
  if (!source || source === target || !names.includes(source) || !names.includes(target)) return;
  // Insert after the target when dragging downward and before it when dragging
  // upward, so the card lands where the pointer released it.
  const downward = names.indexOf(source) < names.indexOf(target);
  const seq = names.filter((n) => n !== source);
  const at = seq.indexOf(target) + (downward ? 1 : 0);
  seq.splice(at, 0, source);
  queuePrefs.order = seq;
  saveQueuePrefs();
  queueRedraw(source, ".q-toggle");
}
function toggleQueueAgent(name) {
  if (queueIsCollapsed(queuePrefs.collapsed, name)) delete queuePrefs.collapsed[name];
  else queuePrefs.collapsed[name] = true;
  saveQueuePrefs();
  queueRedraw(name, ".q-toggle");
}
function toggleQueueExpanded(name) {
  if (!state.queueExpanded) state.queueExpanded = {};
  if (queueIsExpanded(name)) delete state.queueExpanded[String(name)];
  else state.queueExpanded[String(name)] = true;
  queueRedraw(name, ".q-more");
}
let queueDragName = "";

// --8<-- user-review:pure
// user_review rows are terminal but not completed: the only action is Done and
// there is never a reply form. They are collected from the one /api/queue
// payload the panel already holds, so the History panel and the queue cards
// cannot disagree.
function reviewRows(raw) {
  const data = raw && typeof raw === "object" ? raw : {};
  const rows = [];
  (Array.isArray(data.agents) ? data.agents : []).forEach((a) => {
    if (!a || typeof a !== "object") return;
    (Array.isArray(a.items) ? a.items : []).forEach((m) => {
      if (!m || m.state !== "user_review") return;
      rows.push({
        id: String(m.id || ""),
        subject: m.subject || m.id || "(no subject)",
        agent: a.name || m.recipient || "",
        created_at: m.created_at,
        project: m.project,
        run_id: m.run_id,
        duration_seconds: m.duration_seconds,
        run_started_at: m.run_started_at,
        run_ended_at: m.run_ended_at,
      });
    });
  });
  return rows;
}
// --8<-- end user-review

function reviewDoneButton(id) {
  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = "q-done";
  btn.textContent = "Done";
  btn.title = "Acknowledge this review; no reply needed";
  btn.setAttribute("aria-label", "Mark " + id + " reviewed");
  btn.onclick = (ev) => markReviewed(id, btn, ev);
  return btn;
}

// The Result panel keeps its own Done for the item it is showing, so a
// user_review message is acknowledged right after reading without hunting for
// its row. Same idempotent POST and markReviewed() handler as every row; the
// row control stays as-is, this is a deliberate second entry point.
function detailReviewDoneButton(id) {
  const btn = document.createElement("button");
  btn.type = "button";
  btn.textContent = "Done";
  btn.title = "Acknowledge this review; no reply needed";
  btn.setAttribute("aria-label", "Mark " + id + " reviewed");
  btn.onclick = (ev) => markReviewed(id, btn, ev);
  return btn;
}

// The POST is idempotent server-side (repeat calls stay 200), so a double-click
// or retry is safe. The button is disabled only while the request is in
// flight; on failure it restores and says why instead of dropping the row.
async function markReviewed(id, btn, ev) {
  if (ev && ev.stopPropagation) ev.stopPropagation();
  if (btn) {
    btn.disabled = true;
    btn.textContent = "…";
    btn.setAttribute("aria-busy", "true");
  }
  try {
    await post("/api/messages/" + encodeURIComponent(id) + "/review", {});
  } catch (err) {
    if (btn) {
      btn.disabled = false;
      btn.textContent = "Done";
      btn.removeAttribute("aria-busy");
      btn.title = "Could not acknowledge: " + err.message;
    }
    return;
  }
  // Refetch instead of mutating rows: the queue is authoritative, and a poll
  // that started before the POST must not resurrect the row.
  await loadQueue();
  loadOverview();
  loadHistory({ silent: true });
  // The Following actions strip can show the same review item's Done.
  // Re-open the message in place so its Done disappears with the acknowledged
  // row instead of lingering in the in-flight state; keepRun leaves the open
  // transcript alone.
  if (state.messageId === id) await openMessage(id, { keepRun: true });
}

// Bulk acknowledgement: one control over the review ids the panel already
// rendered, using the same idempotent per-message POST as Done. No new
// endpoint and no change to review semantics; every row keeps its own Done.
function reviewClearButton(ids, label) {
  const list = (ids || []).filter(Boolean);
  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = "q-done review-clear";
  btn.textContent = label || "Clear reviews";
  btn.title = "Acknowledge all " + list.length + " review rows";
  btn.setAttribute("aria-label", btn.title);
  btn.onclick = (ev) => clearReviews(list, btn, ev);
  return btn;
}

async function clearReviews(ids, btn, ev) {
  if (ev && ev.stopPropagation) ev.stopPropagation();
  const list = (ids || []).filter(Boolean);
  if (!list.length) return;
  // Clearing has no dialog: it only marks rows reviewed and never deletes.
  const original = btn ? btn.textContent : "";
  if (btn) {
    btn.disabled = true;
    btn.setAttribute("aria-busy", "true");
  }
  let cleared = 0;
  try {
    for (const id of list) {
      if (btn) btn.textContent = "Clearing " + (cleared + 1) + "/" + list.length + "…";
      await post("/api/messages/" + encodeURIComponent(id) + "/review", {});
      cleared += 1;
    }
  } catch (err) {
    if (btn) {
      btn.disabled = false;
      btn.removeAttribute("aria-busy");
      btn.textContent = original;
      btn.title = "Cleared " + cleared + " of " + list.length + ": " + err.message;
    }
    // Keep the rows that did clear from reappearing on the next poll.
    if (cleared) {
      await loadQueue();
      loadOverview();
      loadHistory({ silent: true });
    }
    return;
  }
  if (btn) {
    btn.disabled = false;
    btn.removeAttribute("aria-busy");
    btn.textContent = original;
  }
  await loadQueue();
  loadOverview();
  loadHistory({ silent: true });
}

function qcount(n, cls, label) {
  const el = document.createElement("span");
  el.className = "q-count " + cls;
  el.textContent = n + " " + label;
  return el;
}


function renderQueue(raw) {
  const box = $("#queue");
  if (!box) return;
  // Drop only the loading placeholder's "empty" class: the panel root must
  // keep panel-body, which tabs mode uses as the panel's scroll container.
  box.classList.remove("empty");
  const counts = queueCounts(raw);
  const data = counts.data;
  // Kept so the collapse/reorder controls can redraw without a refetch.
  state.queueRaw = data;
  // Review rows live in the History panel and are read from this payload, so
  // a queue read that lands after the history read still populates them. The
  // queue tests extract this function alone, so the gate degrades to a no-op
  // when the helper is not in scope rather than throwing.
  if (typeof historyPaintReviews === "function") historyPaintReviews();
  // Queue tests extract this function alone, so the gate must degrade to off
  // when the helper is not in scope rather than throw.
  state.queueDefer = typeof queueDeferSupported === "function"
    ? queueDeferSupported(data) : false;
  // The panel-head bulk control mirrors the rows the queue payload holds, so
  // it never offers to clear a review that is no longer rendered.
  const clearIds = reviewRows(data).map((m) => m.id).filter(Boolean);
  const clearBtn = $("#queue-clear-reviews");
  if (clearBtn) {
    clearBtn.hidden = !clearIds.length;
    clearBtn.textContent = "Clear reviews" + (clearIds.length ? " (" + clearIds.length + ")" : "");
    clearBtn.title = clearIds.length
      ? "Acknowledge all " + clearIds.length + " review rows"
      : "No reviews to clear";
    clearBtn.onclick = () => clearReviews(clearIds, clearBtn);
  }
  // Idle groups are dropped at render time only: the payload keeps them for
  // the header totals, the review section and the History panel.
  const agents = orderQueueAgents(data.agents, queuePrefs.order).filter(queueAgentHasWork);
  const parts = [counts.total + " queued"];
  if (counts.running) parts.push(counts.running + " running");
  // `oldest_queued_seconds` answers "is this queue moving?": a deferred or
  // starved queue is visible from the header without expanding a card.
  const oldestQueued = oldestQueuedSeconds(data, state.metrics && state.metrics.raw);
  if (counts.total && oldestQueued != null) {
    parts.push("oldest " + queueAgeLabel(oldestQueued));
  }
  if (data.derived) parts.push("basic view");
  $("#queue-total").textContent = parts.join(" · ");
  document.title = queueTitle(data);
  box.innerHTML = "";
  if (!agents.length) {
    // One message instead of a stack of empty headers; "no agents" only when
    // the org has none at all.
    box.innerHTML = data.agents.length
      ? '<div class="q-empty">Queue is empty</div>'
      : '<div class="empty">no agents</div>';
    return;
  }

  agents.forEach((a, index) => {
    const limit = Math.max(1, Number(a.limit || 1));
    const running = Number(a.running || 0);
    const queued = Number(a.queued || 0);
    const agentName = String(a.name);
    const allItems = queueOrderItems(a.items || []);
    // Every returned item renders: the panel no longer truncates at four and
    // the 100-per-agent endpoint clamp is the only remaining cap.
    const shown = allItems;
    const hasBody = !!(running || shown.length);
    const collapsed = queueIsCollapsed(queuePrefs.collapsed, agentName);
    const bodyId = "q-body-" + index;
    const listId = bodyId + "-list";
    const card = document.createElement("div");
    card.className = "q-agent" + (collapsed ? " collapsed" : "");
    card.dataset.agent = agentName;

    const head = document.createElement("div");
    head.className = "q-head";
    // The toggle wraps the name so the whole label is the hit target; counts
    // stay outside it and remain readable while collapsed.
    const toggle = document.createElement("button");
    toggle.type = "button";
    toggle.className = "q-toggle";
    // A disabled toggle controls nothing, so it must not advertise an
    // expanded/collapsed state to assistive tech.
    if (hasBody) toggle.setAttribute("aria-expanded", collapsed ? "false" : "true");
    toggle.setAttribute("aria-controls", bodyId);
    toggle.disabled = !hasBody;
    toggle.title = hasBody ? (collapsed ? "Expand " : "Collapse ") + agentName
                           : "No queued items";
    const chev = document.createElement("span");
    chev.className = "q-chev";
    chev.textContent = collapsed ? "▸" : "▾";
    chev.setAttribute("aria-hidden", "true");
    const name = document.createElement("span");
    name.className = "q-name";
    name.textContent = a.name;
    toggle.append(chev, name);
    toggle.onclick = () => toggleQueueAgent(agentName);
    head.append(toggle);

    const counts = document.createElement("span");
    counts.className = "q-counts";
    if (running) counts.append(qcount(running, "running", "running"));
    counts.append(qcount(queued, queued ? "queued" : "zero", "queued"));
    if (a.needs_input) counts.append(qcount(a.needs_input, "warn", "input"));
    if (a.user_review) counts.append(qcount(a.user_review, "review", "review"));
    if (a.dead) counts.append(qcount(a.dead, "bad", "dead"));
    head.append(counts);

    // Reorder is drag on the card header, never on the item rows (those open
    // messages); the resulting order persists in queuePrefs.order.
    card.append(head);

    head.draggable = agents.length > 1;
    head.addEventListener("dragstart", (e) => {
      queueDragName = agentName;
      card.classList.add("dragging");
      if (e.dataTransfer) {
        e.dataTransfer.effectAllowed = "move";
        e.dataTransfer.setData("text/plain", agentName);
      }
    });
    head.addEventListener("dragend", () => {
      queueDragName = "";
      card.classList.remove("dragging");
    });
    card.addEventListener("dragover", (e) => {
      if (!queueDragName || queueDragName === agentName) return;
      e.preventDefault();
      card.classList.add("drop-target");
    });
    card.addEventListener("dragleave", () => card.classList.remove("drop-target"));
    card.addEventListener("drop", (e) => {
      e.preventDefault();
      card.classList.remove("drop-target");
      dropQueueAgent(queueDragName, agentName);
      queueDragName = "";
    });

    // "0 queued" in the header already says the queue is empty: an idle agent
    // gets no body content, so its card is effectively its header.
    const body = document.createElement("div");
    body.className = "q-body";
    body.id = bodyId;
    card.append(body);
    if (running || shown.length) {
      const bar = document.createElement("div");
      bar.className = "q-bar" + (running > limit ? " hot" : "");
      const fill = document.createElement("span");
      fill.style.width = Math.min(100, Math.round((running / limit) * 100)) + "%";
      bar.append(fill);
      body.append(bar);
    }
    if (shown.length) {
      const list = document.createElement("ul");
      list.className = "q-list";
      list.id = listId;
      shown.forEach((m) => {
        const li = document.createElement("li");
        li.className = queueItemClass(m);
        const t = document.createElement("span");
        t.className = "t";
        t.textContent = m.subject || m.id;
        const meta = document.createElement("span");
        meta.className = "q-meta";
        const stateKey = String(m.state || "queued");
        const state = document.createElement("span");
        state.className = "badge " + stateKey + (stateKey === "running" ? " q-running-badge" : "");
        state.textContent = stateKey === "running" ? "Running" : stateKey;
        if (stateKey === "running") {
          state.title = "Running now — pinned above queued work";
          state.setAttribute("aria-label", "Status: Running — pinned above queued work");
        }
        const chip = queuePriorityChip(m);
        if (chip.label) {
          const pri = document.createElement("span");
          pri.className = chip.className;
          pri.textContent = chip.label;
          pri.title = chip.title;
          pri.setAttribute("role", "img");
          pri.setAttribute("aria-label", chip.title);
          meta.append(pri);
        }
        const when = document.createElement("span");
        stampAgo(when, m.created_at, " ago");
        meta.append(state, when);
        if (m.project) {
          const proj = document.createElement("span");
          proj.textContent = m.project;
          meta.append(proj);
        }
        // Review rows carry their one action inline; no textarea anywhere.
        if (m.state === "user_review") meta.append(reviewDoneButton(m.id));
        if (state.queueDefer) {
          const defer = queueDeferControl(m);
          if (defer) meta.append(defer);
        }
        li.append(t, meta);
        li.onclick = () => openMessage(m.id, { trigger: li });
        list.append(li);
      });
      body.append(list);
      // `queued` is the server's true count; it can exceed the rows returned
      // only when the 100-per-agent endpoint clamp is hit. The cards show the
      // first 100 in run order, so say so instead of pretending it is all.
      const missing = Math.max(0, queued - queueRunOrder(a));
      if (missing) {
        const note = document.createElement("div");
        note.className = "q-residual dim";
        note.textContent = "+" + missing + " more queued (showing the first " +
          Math.min(shown.length, 100) + " in run order; API cap 100 per agent)";
        note.title = "The queue API returns at most 100 items per agent; " +
          queued + " are queued.";
        body.append(note);
      }
    }
    box.append(card);
  });
}

async function loadQueue() {
  try {
    renderQueue(await api("/api/queue?limit=100"));
  } catch (err) {
    // Endpoint absent (older supervisor) or errored: derive from overview.
    if (state.overview) renderQueue(queueFromOverview(state.overview));
    else {
      $("#queue-total").textContent = "queue unavailable";
      document.title = "Agent Supervisor";
    }
  }
}

