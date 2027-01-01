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
      outboxId: r.id == null ? "" : String(r.id),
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
let outboxDetailSeq = 0;
let outboxDetailFocus = null;
let outboxDetailRowId = "";
let outboxDetailAbort = null;
const outboxDetailCache = new Map();
const OUTBOX_DETAIL_CACHE_MAX = 40;
// A slow or killed panel connection used to leave the drawer on "Loading
// message…" forever. Bound the wait, abort the previous request when another
// row opens or the drawer closes, and let a repeat open paint from cache.
const OUTBOX_DETAIL_TIMEOUT_MS = 12000;
const OUTBOX_DETAIL_TIMEOUT_NOTE = "The panel did not get an answer in time; another panel request may be holding the browser's connections. Try again.";

function outboxDetailCancel() {
  const controller = outboxDetailAbort;
  outboxDetailAbort = null;
  if (controller && typeof controller.abort === "function") {
    try { controller.abort(); } catch (e) { /* already settled */ }
  }
}
function outboxDetailRemember(outboxId, item) {
  if (!outboxId || !item || typeof item !== "object") return;
  if (outboxDetailCache.size >= OUTBOX_DETAIL_CACHE_MAX) {
    const oldest = outboxDetailCache.keys().next();
    if (!oldest.done) outboxDetailCache.delete(oldest.value);
  }
  outboxDetailCache.set(String(outboxId), item);
}

function outboxNode(tag, cls, text) {
  const el = document.createElement(tag);
  if (cls) el.className = cls;
  if (text != null) el.textContent = text;
  return el;
}
function outboxStamp(iso) {
  const raw = String(iso || "").trim();
  if (!raw) return "";
  if (typeof fmtMBT === "function") {
    const formatted = fmtMBT(raw, "long");
    if (formatted) return formatted;
  }
  return raw;
}
function outboxRelatedMessageId(row) {
  if (!row) return "";
  if (row.delivery) return typeof row.messageId === "string" ? row.messageId : "";
  return typeof row.id === "string" ? row.id : "";
}
// Resolve the outbox row a panel row points at. Delivery rows carry their own
// outbox id; message rows (needs_input, ack) link to a delivery through
// agent_message_id when one exists, preferring the notification over the ack.
function outboxIdForRow(row) {
  if (!row) return "";
  if (row.delivery) {
    if (row.outboxId) return String(row.outboxId);
    const id = String(row.id || "");
    return id && id.indexOf("outbox:") !== 0 ? id : "";
  }
  const rows = Array.isArray(state.outboxAcks) ? state.outboxAcks : [];
  let fallback = "";
  for (let i = 0; i < rows.length; i += 1) {
    const r = rows[i];
    if (!r || typeof r !== "object" || r.id == null) continue;
    if (r.agent_message_id !== row.id) continue;
    if (r.kind !== "ack") return String(r.id);
    if (!fallback) fallback = String(r.id);
  }
  return fallback;
}
function outboxDetailReset() {
  outboxDetailSeq += 1;
  outboxDetailRowId = "";
  outboxDetailCancel();
  const body = $("#ob-drawer-body");
  if (body) body.replaceChildren();
}
function closeOutboxDetail() {
  const drawer = $("#ob-drawer");
  if (!drawer || !drawer.classList.contains("open")) return;
  drawer.classList.remove("open");
  const rowId = outboxDetailRowId;
  const focus = outboxDetailFocus;
  outboxDetailFocus = null;
  outboxDetailReset();
  if (focus && focus.isConnected) { focus.focus(); return; }
  if (!rowId) return;
  Array.prototype.forEach.call(document.querySelectorAll("#outbox .ob-item"), (row) => {
    if (row.dataset && row.dataset.id === rowId && typeof row.focus === "function") {
      row.focus();
    }
  });
}
function outboxDetailFacts(body, pairs) {
  const facts = outboxNode("dl", "art-facts ob-facts");
  pairs.forEach((entry) => {
    const value = entry[1];
    if (value == null || value === "") return;
    facts.append(outboxNode("dt", "", entry[0]), outboxNode("dd", entry[2] || "", String(value)));
  });
  body.append(facts);
}
function outboxDetailBody(body, text) {
  body.append(outboxNode("h3", "ob-detail-label", "Body"));
  const raw = typeof text === "string" ? text : "";
  if (raw.trim()) body.append(outboxNode("pre", "ob-body", raw));
  else body.append(outboxNode("p", "ob-detail-note", "No body stored for this message."));
}
function outboxDetailAttachments(body, attachments) {
  const names = (Array.isArray(attachments) ? attachments : [])
    .filter((name) => typeof name === "string" && name.trim())
    .map((name) => name.trim().split(/[\\/]/).pop());
  if (!names.length) return;
  body.append(outboxNode("h3", "ob-detail-label", "Attachments"));
  const list = outboxNode("ul", "ob-attachments");
  names.forEach((name) => list.append(outboxNode("li", "", name)));
  body.append(list);
}
function outboxDetailRelated(body, related) {
  if (!related) return;
  const link = outboxNode("a", "art-download ob-related-link", "Open message");
  link.href = "#message=" + encodeURIComponent(related);
  link.onclick = (e) => {
    if (e && typeof e.preventDefault === "function") e.preventDefault();
    closeOutboxDetail();
    openOutboxMessage(related, null);
  };
  body.append(link);
}
function renderOutboxItemDetail(item, row) {
  const body = $("#ob-drawer-body");
  if (!body) return;
  body.replaceChildren();
  if (typeof setFileLinkBase === "function") setFileLinkBase(body, (item && item.base) || "");
  const subject = String(item.subject || (row && (row.subject || row.id)) || item.id || "Outbox message");
  const title = outboxNode("h2", "ob-drawer-title", subject);
  title.id = "ob-drawer-title";
  body.append(title);
  const kind = String(item.kind || (row && row.kind) || "").trim();
  const recipients = Array.isArray(item.recipients)
    ? item.recipients.filter((v) => typeof v === "string" && v.trim()).join(", ") : "";
  outboxDetailFacts(body, [
    ["Kind", kind || (row && row.delivery ? "outbox" : "")],
    ["Status", String(item.status || (row && row.state) || "").trim()],
    ["Agent", item.agent || (row && row.recipient) || ""],
    ["Sender", item.sender || ""],
    ["Recipients", recipients],
    ["Created", outboxStamp(item.created_at || (row && row.created_at) || "")],
    ["Sent", outboxStamp(item.sent_at || "")],
    ["Attempts", item.attempts != null && Number(item.attempts) > 0 ? String(item.attempts) : ""],
    ["Transport", item.transport && item.transport !== "email" ? String(item.transport) : ""],
    ["Outbox id", item.id || (row && row.id) || "", "art-hash"],
  ]);
  const related = String(item.agent_message_id || outboxRelatedMessageId(row) || "");
  outboxDetailBody(body, item.body);
  outboxDetailAttachments(body, item.attachments);
  if (item.error) {
    body.append(outboxNode("h3", "ob-detail-label", "Error"));
    body.append(outboxNode("pre", "ob-error", String(item.error)));
  }
  outboxDetailRelated(body, related);
}
function renderOutboxMessageDetail(message, row, note) {
  const body = $("#ob-drawer-body");
  if (!body) return;
  body.replaceChildren();
  if (typeof setFileLinkBase === "function") {
    setFileLinkBase(body, (message && message.link_base) || "");
  }
  const subject = String((message && message.subject) || (row && (row.subject || row.id)) || "Message");
  const title = outboxNode("h2", "ob-drawer-title", subject);
  title.id = "ob-drawer-title";
  body.append(title);
  if (note) body.append(outboxNode("p", "ob-detail-note ob-detail-fallback", note));
  outboxDetailFacts(body, [
    ["Kind", String((message && (message.kind || message.category || message.type)) ||
                    (row && row.kind) || "message")],
    ["Status", String((message && message.state) || (row && row.state) || "")],
    ["Recipient", String((message && (message.recipient || message.agent)) ||
                         (row && row.recipient) || "")],
    ["Sender", String((message && message.sender) || "")],
    ["Created", outboxStamp((message && message.created_at) || (row && row.created_at) || "")],
    ["Message id", String((message && message.id) || (row && row.id) || ""), "art-hash"],
  ]);
  outboxDetailBody(body, message && message.body);
  const related = outboxRelatedMessageId(row) || (message && message.id) || "";
  outboxDetailRelated(body, related);
}
function renderOutboxDetailError(row, status, detail, retry) {
  const body = $("#ob-drawer-body");
  if (!body) return;
  body.replaceChildren();
  const subject = String((row && (row.subject || row.id)) || "Outbox message");
  const title = outboxNode("h2", "ob-drawer-title", subject);
  title.id = "ob-drawer-title";
  body.append(title);
  const box = outboxNode("div", "ob-detail-error");
  box.setAttribute("role", "alert");
  box.append(outboxNode("p", "", status === 404
    ? "This outbox message could not be found (404). It may have been removed, or the outbox detail route is not available yet."
    : "Could not load this outbox message" + (status ? " (HTTP " + status + ")." : ".")));
  if (detail) box.append(outboxNode("p", "ob-detail-note", String(detail)));
  body.append(box);
  if (retry && row) {
    const again = outboxNode("button", "art-download ob-retry", "Try again");
    again.type = "button";
    again.onclick = () => { openOutboxDetail(row, again); };
    body.append(again);
  }
  outboxDetailRelated(body, outboxRelatedMessageId(row));
}
async function loadOutboxMessageFallback(seq, messageId, row, note, requestOpts) {
  try {
    const data = await api("/api/messages/" + encodeURIComponent(messageId), requestOpts);
    if (seq !== outboxDetailSeq) return;
    renderOutboxMessageDetail((data && data.message) || row || {}, row, note);
  } catch (err) {
    if (seq !== outboxDetailSeq) return;
    if (err && err.name === "AbortError") {
      renderOutboxDetailError(row, 0, OUTBOX_DETAIL_TIMEOUT_NOTE, true);
      return;
    }
    renderOutboxDetailError(row, err && err.status, err && err.message);
  }
}
async function openOutboxDetail(row, trigger) {
  if (!row) return;
  const drawer = $("#ob-drawer");
  const body = $("#ob-drawer-body");
  if (!drawer || !body) return;
  markOutboxSeen([row.id]);
  outboxDetailFocus = trigger || document.activeElement || null;
  outboxDetailCancel();
  const seq = ++outboxDetailSeq;
  outboxDetailRowId = String(row.id || "");
  const outboxId = outboxIdForRow(row);
  const related = outboxRelatedMessageId(row);
  const cached = outboxId ? outboxDetailCache.get(String(outboxId)) : null;
  body.replaceChildren();
  const loadingTitle = outboxNode("h2", "ob-drawer-title", row.subject || row.id || "Outbox message");
  loadingTitle.id = "ob-drawer-title";
  body.append(loadingTitle, outboxNode("div", "empty ob-detail-loading", "Loading message…"));
  drawer.classList.add("open");
  const close = $("#ob-close");
  if (close && typeof close.focus === "function") close.focus();
  renderOutbox();
  if (cached) {
    renderOutboxItemDetail(cached, row);
    return;
  }
  if (!outboxId && !related) {
    renderOutboxDetailError(row, 404, "This row has no outbox id or related message.");
    return;
  }
  const controller = typeof AbortController === "function" ? new AbortController() : null;
  outboxDetailAbort = controller;
  const requestOpts = controller ? { signal: controller.signal } : undefined;
  let timer = null;
  if (controller && typeof setTimeout === "function") {
    timer = setTimeout(() => {
      if (outboxDetailAbort === controller && typeof controller.abort === "function") {
        try { controller.abort(); } catch (e) { /* already settled */ }
      }
    }, OUTBOX_DETAIL_TIMEOUT_MS);
  }
  try {
    if (outboxId) {
      try {
        const data = await api("/api/outbox/" + encodeURIComponent(outboxId), requestOpts);
        if (seq !== outboxDetailSeq) return;
        const item = data && data.item;
        if (!item || typeof item !== "object") {
          renderOutboxDetailError(row, 0, "The outbox detail response was empty.");
          return;
        }
        outboxDetailRemember(outboxId, item);
        renderOutboxItemDetail(item, row);
      } catch (err) {
        if (seq !== outboxDetailSeq) return;
        if (err && err.name === "AbortError") {
          renderOutboxDetailError(row, 0, OUTBOX_DETAIL_TIMEOUT_NOTE, true);
          return;
        }
        const status = err && err.status;
        // A message row's outbox delivery can be gone while the message remains;
        // delivery rows report the 404 themselves so the human sees it is gone.
        if (status === 404 && related && !row.delivery) {
          await loadOutboxMessageFallback(seq, related, row,
            "The outbox delivery row was not found (404); showing the agent message instead.", requestOpts);
          return;
        }
        renderOutboxDetailError(row, status, err && err.message);
      }
      return;
    }
    await loadOutboxMessageFallback(seq, related, row, "", requestOpts);
  } finally {
    if (timer != null && typeof clearTimeout === "function") clearTimeout(timer);
    if (outboxDetailAbort === controller) outboxDetailAbort = null;
  }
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
  const target = m.delivery ? (m.outboxId || m.id) : m.id;
  const related = m.delivery ? m.messageId : m.id;
  row.className = "ob-item" + (m.state === "needs_input" ? " needs" : "") +
                  (m.delivery ? " delivery" : (seen.has(m.id) ? "" : " unread"));
  row.dataset.id = m.id;
  if (target) row.tabIndex = 0;
  const subj = document.createElement("div");
  subj.className = "ob-subj";
  subj.textContent = m.subject || m.id;
  subj.title = m.subject || m.id || "";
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
    link.className = "ob-link ob-view";
    link.href = "#outbox=" + encodeURIComponent(target);
    link.textContent = "View";
    link.onclick = (e) => { e.preventDefault(); e.stopPropagation(); openOutboxDetail(m, row); };
    meta.appendChild(link);
  }
  if (related) {
    const open = document.createElement("a");
    open.className = "ob-link ob-open-message";
    open.href = "#message=" + encodeURIComponent(related);
    open.textContent = "Open message";
    open.onclick = (e) => { e.preventDefault(); e.stopPropagation(); openOutboxMessage(related, row); };
    meta.appendChild(open);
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
  row.onclick = target ? () => openOutboxDetail(m, row) : null;
  row.onkeydown = (e) => {
    if (!target || (e.key !== "Enter" && e.key !== " ")) return;
    e.preventDefault();
    openOutboxDetail(m, row);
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
  const drawer = $("#ob-drawer");
  if (drawer) {
    const close = $("#ob-close");
    if (close) close.onclick = closeOutboxDetail;
    drawer.querySelectorAll("[data-ob-close]").forEach((el) => { el.onclick = closeOutboxDetail; });
    if (typeof document.addEventListener === "function") {
      document.addEventListener("keydown", (e) => {
        if (e.key === "Escape" && drawer.classList.contains("open")) closeOutboxDetail();
      });
    }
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
  done: 1, user_review: 1, needs_input: 1, failed: 1, dead: 1, cancelled: 1, restarted: 1,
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
// "live" renders (including a paused run waiting to resume); "finished" and
// "stale" are counted but hidden.
function activeRunState(run, staleAfter, states) {
  if (!run) return "finished";
  if (run.paused === true || run.status === "paused") return "live";
  if (run.status && run.status !== "running") return "finished";
  const message = run.message_state || (states ? states[run.message_id] : undefined);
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
    const paused = r.paused === true || r.status === "paused";
    const pausing = r.pausing === true;
    const el = document.createElement("div");
    el.className = "active-run" + (paused ? " paused" : "");
    el.title = r.subject || r.message_id || "";
    el.innerHTML = '<span class="t">' + escHtml(r.agent) + "</span> · " + escHtml(r.subject || r.message_id) + " ";
    const age = document.createElement("span");
    age.className = "dim";
    el.append(stampAgo(age, r.started_at));
    // Iconified pause/resume at the top right; clicking it never opens the run.
    const ctl = document.createElement("button");
    ctl.type = "button";
    ctl.className = "active-ctl " + (paused ? "play" : "pause");
    const label = paused ? "Resume run" : (pausing ? "Pausing…" : "Pause run");
    ctl.title = label;
    ctl.setAttribute("aria-label", label);
    ctl.disabled = !paused && pausing;
    ctl.innerHTML = paused
      ? '<svg viewBox="0 0 24 24" aria-hidden="true" fill="currentColor"><path d="M7 5.2v13.6L19 12z"/></svg>'
      : '<svg viewBox="0 0 24 24" aria-hidden="true" fill="currentColor"><rect x="6.5" y="5" width="3.6" height="14" rx="1"/><rect x="13.9" y="5" width="3.6" height="14" rx="1"/></svg>';
    ctl.onclick = (ev) => {
      if (ev && ev.stopPropagation) ev.stopPropagation();
      ctl.disabled = true;
      post("/api/runs/" + encodeURIComponent(r.run_id) + (paused ? "/resume" : "/pause"), {})
        .then(() => { loadOverview(); if (typeof loadQueue === "function") loadQueue(); })
        .catch((err) => { ctl.disabled = false; alert(String((err && err.message) || err)); });
    };
    // Pause and the turn budget ride together at the top right; the tile sits
    // to the right of the pause button at the same height and never opens the
    // run or toggles pause on click.
    const ctls = document.createElement("span");
    ctls.className = "run-ctls";
    ctls.append(ctl);
    if (typeof liveTurnTile === "function") {
      const turnTile = liveTurnTile(r);
      if (turnTile) ctls.append(turnTile);
    }
    el.append(ctls);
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
  // A narrowed filter (or a hidden category) reads its own /api/messages set;
  // the default active filter reuses the active-only overview slice.
  const narrowed = inboxUsesFetched(state.statuses, state.categories);
  const base = inboxSource(o.messages, state.statuses, state.inbox.rows, state.categories);
  const shown = statusesOn
    ? base.filter((m) => messagePassesFilters(m, state.statuses) &&
                         messagePassesCategory(m, state.categories))
    : [];
  shown.forEach((m) => {
    const el = document.createElement("div");
    el.className = "msg" + (m.id === state.messageId ? " sel" : "") +
      (m.state === "needs_input" ? " needs-input" : "") +
      (m.state === "user_review" ? " user-review" : "") +
      (m.state === "user_answer" ? " user-answer" : "");
    if (typeof setFileLinkBase === "function") setFileLinkBase(el, m.link_base || "");
    const subj = document.createElement("div");
    subj.className = "subj";
    subj.textContent = m.subject;
    subj.title = m.subject || "";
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
    meta.append(to);
    const project = historyProject(m);
    if (project) {
      const proj = document.createElement("span");
      proj.textContent = project;
      meta.append(proj);
    }
    const when = document.createElement("span");
    stampAgo(when, m.created_at, " ago");
    meta.append(when);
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
  // One click restores the default active-only chip set once any chip differs.
  if (!statusesAtDefault(state.statuses)) {
    const reset = document.createElement("button");
    reset.type = "button";
    reset.className = "chip status reset";
    reset.dataset.statusReset = "all";
    reset.textContent = "Reset";
    reset.title = "Restore the default active-only filters";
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
// Queue deferral display (S3 contract, isolated here). Defer is an agent-driven
// action, not a human control: a held row carries `deferred_until` (ISO-8601
// UTC) and/or `deferred: true`, and `defer_reason` is the server's short
// explanation. The queue shows the Deferred badge and its hold countdown, with
// no human defer/clear buttons.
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
// A deferred row is intentionally held, so it is still counted as queued but
// does not age the queue until its hold lapses (same held semantics as the
// claim query: flagged deferred, or `deferred_until` still in the future).
function queueAgeRowHeld(m, nowMs) {
  if (!m || m.state !== "queued") return false;
  if (m.deferred === true) return true;
  const raw = m.deferred_until != null ? m.deferred_until : m.defer_until;
  if (raw == null || raw === "") return false;
  const at = Date.parse(String(raw));
  return Number.isFinite(at) && at > nowMs;
}
// The header names the oldest eligible queued age as `oldest_queued_seconds`
// (the gauge /api/metrics already reports). A payload with null/absent
// metric still lists each agent's items oldest-first, so the oldest non-held
// queued row's `created_at` gives the same figure. No eligible queued row
// anywhere means no age to show (null, never 0).
function oldestQueuedSeconds(queue, metricsRaw) {
  for (const source of [queue, metricsRaw]) {
    const sent = source && source.oldest_queued_seconds != null
      ? Number(source.oldest_queued_seconds) : NaN;
    if (Number.isFinite(sent)) return Math.max(0, Math.floor(sent));
  }
  const now = Date.now();
  let oldest = null;
  const agents = Array.isArray(queue && queue.agents) ? queue.agents : [];
  agents.forEach((a) => {
    (Array.isArray(a && a.items) ? a.items : []).forEach((m) => {
      if (!m || m.state !== "queued") return;
      if (queueAgeRowHeld(m, now)) return;
      const at = Date.parse(String(m.created_at || ""));
      if (Number.isFinite(at) && (oldest == null || at < oldest)) oldest = at;
    });
  });
  return oldest == null ? null : Math.max(0, Math.floor((now - oldest) / 1000));
}
// --8<-- end queue-age:pure
function queueDeferredBadge(m) {
  const model = queueDeferModel(m);
  if (!model.deferred) return null;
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
  return chip;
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
    if (!["queued", "claimed", "needs_input", "user_review", "user_answer"].includes(m.state)) return;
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
      user_answer: a.user_answer || 0,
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
const QUEUE_NON_RUNNABLE = ["needs_input", "user_review", "user_answer", "dead", "claimed"];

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
    if (state === "running" || state === "paused") {
      // Running or paused mid-run: pinned above every queued row, oldest first.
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
  if (state === "paused") return "q-item q-running q-paused state-paused";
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

// Shared numbers for the queue panel, the header strip and the tab title.
// One normalisation path, so they can never disagree.
function queueCounts(raw) {
  const data = normalizeQueue(raw);
  const sum = (key) => data.agents.reduce((n, a) => n + (Number(a[key]) || 0), 0);
  return {
    data: data,
    total: sum("queued"),
    running: sum("running"),
    attention: sum("needs_input"),
    review: sum("user_review"),
    answer: sum("user_answer"),
    dead: sum("dead"),
  };
}

// A card earns a row only when it has work to show: queued items, a running
// slot, or any listed row (input/review/dead). Idle agents stay in the
// /api/queue payload — the panel is a work list, not a roster — and come back
// on the next poll as soon as one item lands.
function queueAgentHasWork(agent) {
  if (!agent || typeof agent !== "object") return false;
  const busy = ["queued", "running", "needs_input", "user_review", "user_answer", "dead"]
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
  // Newest review first. Undated/unparseable rows sort after every dated row;
  // equal timestamps fall back to id descending so the order is deterministic.
  // The comparator is stable, so an all-undated payload keeps payload order.
  rows.sort((a, b) => {
    const ta = Date.parse(a.created_at);
    const tb = Date.parse(b.created_at);
    const va = !Number.isNaN(ta);
    const vb = !Number.isNaN(tb);
    if (!va && !vb) return 0;
    if (!va) return 1;
    if (!vb) return -1;
    if (ta !== tb) return tb - ta;
    if (a.id === b.id) return 0;
    return a.id < b.id ? 1 : -1;
  });
  return rows;
}
// --8<-- end user-review

// One inline check icon shared by the per-row Done control and the bulk All
// control. aria-hidden: both buttons carry their own accessible name.
const REVIEW_ACK_SVG = '<svg class="q-ack-icon" viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M4.5 12.5 9.5 17.5 19.5 6.5"/></svg>';

function reviewDoneButton(id) {
  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = "q-done q-ack";
  btn.innerHTML = REVIEW_ACK_SVG;
  btn.title = "Acknowledge this review";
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
  // Icon controls keep their glyph while busy (aria-busy swaps the visual
  // state via CSS); text Done buttons still show the in-flight ellipsis.
  const iconOnly = !!(btn && btn.classList && btn.classList.contains("q-ack"));
  if (btn) {
    btn.disabled = true;
    btn.setAttribute("aria-busy", "true");
    if (!iconOnly) btn.textContent = "…";
  }
  try {
    await post("/api/messages/" + encodeURIComponent(id) + "/review", {});
  } catch (err) {
    if (btn) {
      btn.disabled = false;
      btn.removeAttribute("aria-busy");
      if (!iconOnly) btn.textContent = "Done";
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
// rendered, using the same idempotent per-message POST as Done. Same check
// icon as the row control plus the visible label "All"; the count lives in
// the accessible name. No new endpoint; every row keeps its own Done.
function reviewClearButton(ids) {
  const list = (ids || []).filter(Boolean);
  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = "q-done review-clear q-ack";
  btn.innerHTML = REVIEW_ACK_SVG + '<span class="q-ack-label">All</span>';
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
  // The [icon][All] label stays put; disabled + aria-busy carry the state.
  if (btn) {
    btn.disabled = true;
    btn.setAttribute("aria-busy", "true");
  }
  let cleared = 0;
  try {
    for (const id of list) {
      await post("/api/messages/" + encodeURIComponent(id) + "/review", {});
      cleared += 1;
    }
  } catch (err) {
    if (btn) {
      btn.disabled = false;
      btn.removeAttribute("aria-busy");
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
  }
  await loadQueue();
  loadOverview();
  loadHistory({ silent: true });
}

// ---- Interact Review and Answer tabs -----------------------------------
// Review rows come from the queue payload the panel already polls. Dedicated
// answers come from GET /api/messages?state=user_answer and clear through the
// idempotent POST /api/messages/<id>/answer/read. Both tabs stay hidden while
// their list is empty and neither hosts a reply form.
let composeAnswerRows = [];
let composeAnswerError = "";
let composeAnswerLoading = null;

function composeReviewList() {
  return reviewRows(state.queueRaw);
}
function composeAnswerList() {
  return Array.isArray(composeAnswerRows) ? composeAnswerRows : [];
}
function answerData(answer) {
  const a = typeof answer === "string" ? { body: answer, format: "markdown" }
    : (answer && typeof answer === "object" ? answer : {});
  const body = a.body == null ? "" : String(a.body);
  const fmt = String(a.format || "markdown").trim().toLowerCase() === "text" ? "text" : "markdown";
  const points = (Array.isArray(a.key_points) ? a.key_points : [])
    .map((p) => String(p == null ? "" : p).trim()).filter(Boolean).slice(0, 10);
  return { body: body, format: fmt, key_points: points };
}
function answerBodyHtml(answer) {
  const a = answerData(answer);
  if (!a.body.trim()) return '<div class="answer-body answer-empty-body dim">(no answer body)</div>';
  if (a.format === "text") {
    return '<div class="answer-body answer-text">' +
      escHtml(a.body).replace(/\n/g, "<br>") + "</div>";
  }
  if (typeof artifactMarkdownHtml === "function") {
    return '<div class="answer-body markdown">' + artifactMarkdownHtml(a.body) + "</div>";
  }
  return '<div class="answer-body">' +
    escHtml(a.body).replace(/\n/g, "<br>") + "</div>";
}
function answerPointsNode(answer) {
  const points = answerData(answer).key_points;
  if (!points.length) return null;
  const ul = document.createElement("ul");
  ul.className = "answer-points";
  points.forEach((p) => {
    const li = document.createElement("li");
    li.textContent = p;
    ul.appendChild(li);
  });
  return ul;
}
function answerDoneButton(id) {
  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = "q-done";
  btn.textContent = "Done";
  btn.title = "Mark this answer read; no reply needed";
  btn.setAttribute("aria-label", "Mark " + id + " answer read");
  btn.onclick = (ev) => markAnswerRead(id, btn, ev);
  return btn;
}
function detailAnswerDoneButton(id) {
  const btn = document.createElement("button");
  btn.type = "button";
  btn.textContent = "Done";
  btn.title = "Mark this answer read; no reply needed";
  btn.setAttribute("aria-label", "Mark " + id + " answer read");
  btn.onclick = (ev) => markAnswerRead(id, btn, ev);
  return btn;
}
async function markAnswerRead(id, btn, ev) {
  if (ev && ev.stopPropagation) ev.stopPropagation();
  if (btn) {
    btn.disabled = true;
    btn.textContent = "…";
    btn.setAttribute("aria-busy", "true");
  }
  try {
    await post("/api/messages/" + encodeURIComponent(id) + "/answer/read", {});
  } catch (err) {
    if (btn) {
      btn.disabled = false;
      btn.textContent = "Done";
      btn.removeAttribute("aria-busy");
      btn.title = "Could not mark read: " + String((err && err.message) || err);
    }
    return;
  }
  if (btn) {
    btn.disabled = true;
    btn.textContent = "Read";
    btn.setAttribute("data-read", "true");
    btn.removeAttribute("aria-busy");
    btn.title = "Marked read";
  }
  await loadAnswers();
  await loadQueue();
  loadOverview();
  if (state.messageId === id && typeof openMessage === "function") {
    await openMessage(id, { keepRun: true });
  }
}
function answerClearButton(ids, label) {
  const list = (ids || []).filter(Boolean);
  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = "q-done review-clear";
  btn.textContent = label || "Clear answers";
  btn.title = "Clear answers: mark all " + list.length + " answers read";
  btn.setAttribute("aria-label", btn.title);
  btn.onclick = (ev) => clearAnswers(list, btn, ev);
  return btn;
}
async function clearAnswers(ids, btn, ev) {
  if (ev && ev.stopPropagation) ev.stopPropagation();
  const list = (ids || []).filter(Boolean);
  if (!list.length) return;
  const original = btn ? btn.textContent : "";
  if (btn) {
    btn.disabled = true;
    btn.setAttribute("aria-busy", "true");
  }
  let cleared = 0;
  try {
    for (const id of list) {
      if (btn) {
        btn.textContent = "Clearing " + (cleared + 1) + "/" + list.length + "…";
        btn.title = "Clear answers: clearing " + (cleared + 1) + " of " + list.length + "…";
        btn.setAttribute("aria-label", btn.title);
      }
      await post("/api/messages/" + encodeURIComponent(id) + "/answer/read", {});
      cleared += 1;
    }
  } catch (err) {
    if (btn) {
      btn.disabled = false;
      btn.removeAttribute("aria-busy");
      btn.textContent = original;
      btn.title = "Cleared " + cleared + " of " + list.length + ": " +
        String((err && err.message) || err);
      btn.setAttribute("aria-label", btn.title);
    }
    if (cleared) {
      await loadAnswers();
      await loadQueue();
      loadOverview();
    }
    return;
  }
  if (btn) {
    btn.disabled = false;
    btn.removeAttribute("aria-busy");
    btn.textContent = original;
  }
  await loadAnswers();
  await loadQueue();
  loadOverview();
}
async function loadAnswers() {
  if (composeAnswerLoading) return composeAnswerLoading;
  composeAnswerLoading = api("/api/messages?state=user_answer&limit=50")
    .then((data) => {
      const rows = Array.isArray(data && data.messages) ? data.messages : [];
      composeAnswerRows = rows.filter((m) => m && m.state === "user_answer").map((m) => ({
        id: String(m.id || ""),
        subject: m.subject || m.id || "(no subject)",
        agent: m.recipient || m.agent || "",
        project: m.project,
        created_at: m.created_at,
        completed_at: m.completed_at,
        body: m.body == null ? "" : String(m.body),
        answer: m.answer == null ? null : answerData(m.answer),
      }));
      composeAnswerError = "";
    })
    .catch((err) => {
      composeAnswerError = String((err && err.message) || err || "Could not load answers");
    })
    .finally(() => {
      composeAnswerLoading = null;
      syncComposeExtraTabs();
    });
  return composeAnswerLoading;
}
// --8<-- review-expand:pure
// Review rows expand inline to the latest run's result.summary, fetched lazily
// from GET /api/messages/<id> and cached per id; expanding never acknowledges.
let reviewExpanded = {}, reviewSummaryCache = {}, reviewRowEls = {};
function reviewPrune(rows) {
  const alive = {};
  (Array.isArray(rows) ? rows : []).forEach((m) => { if (m && m.id) alive[String(m.id)] = true; });
  [reviewExpanded, reviewSummaryCache].forEach((map) => Object.keys(map).forEach((id) => {
    if (!alive[id]) delete map[id]; }));
}
function reviewSummaryHtml(text) {
  const body = String(text == null ? "" : text);
  if (!body.trim()) return '<div class="review-summary-empty dim">No summary recorded for this review</div>';
  if (typeof artifactMarkdownHtml === "function") {
    return '<div class="review-summary-body markdown">' + artifactMarkdownHtml(body) + "</div>";
  }
  return '<div class="review-summary-body review-summary-text">' +
    escHtml(body).replace(/\n/g, "<br>") + "</div>";
}
function fillReviewSummary(section, key) {
  if (!section) return;
  const entry = reviewSummaryCache[key];
  section.innerHTML = "";
  if (!entry || entry.status === "loading") {
    const wait = document.createElement("div");
    wait.className = "review-summary-status dim"; wait.setAttribute("role", "status");
    wait.textContent = "Loading summary…"; section.append(wait); return;
  }
  if (entry.status === "error") {
    const err = document.createElement("div"), retry = document.createElement("button");
    err.className = "review-summary-status bad"; err.setAttribute("role", "alert");
    err.textContent = "Could not load summary: " + (entry.error || "request failed");
    retry.type = "button"; retry.className = "review-summary-retry"; retry.textContent = "Retry";
    retry.setAttribute("aria-label", "Retry loading summary");
    retry.onclick = (ev) => { if (ev && ev.stopPropagation) ev.stopPropagation();
      delete reviewSummaryCache[key]; loadReviewSummary(key); fillReviewSummary(section, key); };
    section.append(err, retry); return;
  }
  section.innerHTML = reviewSummaryHtml(entry.summary);
}
function loadReviewSummary(id) {
  const key = String(id == null ? "" : id);
  if (!key) return null;
  if (reviewSummaryCache[key]) return reviewSummaryCache[key];
  const entry = reviewSummaryCache[key] = { status: "loading", summary: "", error: "" };
  api("/api/messages/" + encodeURIComponent(key)).then((data) => {
    if (reviewSummaryCache[key] !== entry) return;
    const runs = data && Array.isArray(data.runs) ? data.runs : [];
    const result = runs.length ? runs[runs.length - 1].result : null;
    const value = typeof result === "string" ? result
      : (result && typeof result === "object" && result.summary != null ? result.summary : "");
    entry.summary = value == null ? "" : String(value); entry.status = "ready";
  }).catch((err) => {
    if (reviewSummaryCache[key] !== entry) return;
    entry.error = String((err && err.message) || err || "Could not load summary");
    entry.status = "error";
  }).finally(() => {
    const els = reviewRowEls[key];
    if (reviewSummaryCache[key] === entry && els && reviewExpanded[key]) fillReviewSummary(els.section, key);
  });
  return entry;
}
function toggleReviewRow(id) {
  const key = String(id == null ? "" : id), els = reviewRowEls[key];
  if (!key) return;
  const expand = !reviewExpanded[key];
  if (expand) reviewExpanded[key] = true; else delete reviewExpanded[key];
  if (!els) return;
  els.toggle.setAttribute("aria-expanded", expand ? "true" : "false");
  els.toggle.setAttribute("aria-label", (expand ? "Hide" : "Show") + " summary for " + els.subject);
  els.section.hidden = !expand;
  if (expand) { loadReviewSummary(key); fillReviewSummary(els.section, key); }
  else els.section.innerHTML = "";
}
// --8<-- end review-expand:pure
function renderReviewPane() {
  const box = $("#review-pane-list");
  const empty = $("#review-empty");
  if (!box) return;
  const rows = composeReviewList();
  reviewPrune(rows); reviewRowEls = {};
  box.innerHTML = "";
  box.hidden = !rows.length;
  if (empty) empty.hidden = rows.length > 0;
  if (!rows.length) return;
  const head = document.createElement("div");
  head.className = "review-head";
  head.textContent = "Review";
  head.append(reviewClearButton(rows.map((m) => m.id)));
  box.append(head);
  const list = document.createElement("ul");
  list.className = "q-list";
  rows.forEach((m) => {
    const li = document.createElement("li");
    li.className = "q-item review-item";
    const key = m.id == null ? "" : String(m.id);
    const expanded = Boolean(key && reviewExpanded[key]);
    const title = document.createElement("button");
    title.type = "button"; title.className = "t review-toggle";
    title.textContent = m.subject; title.title = m.subject || "";
    title.id = "review-toggle-" + key;
    title.setAttribute("aria-expanded", expanded ? "true" : "false");
    title.setAttribute("aria-controls", "review-summary-" + key);
    title.setAttribute("aria-label", (expanded ? "Hide" : "Show") + " summary for " + (m.subject || key));
    const meta = document.createElement("span");
    meta.className = "q-meta";
    if (m.agent) {
      const agent = document.createElement("span");
      agent.textContent = "→ " + m.agent;
      meta.append(agent);
    }
    if (m.project) {
      const project = document.createElement("span");
      project.textContent = m.project;
      meta.append(project);
    }
    if (m.created_at) {
      const when = document.createElement("span");
      stampAgo(when, m.created_at, " ago");
      meta.append(when);
    }
    if (m.id) meta.append(reviewDoneButton(m.id));
    const section = document.createElement("div");
    section.className = "review-summary"; section.id = "review-summary-" + key;
    section.setAttribute("role", "region"); section.setAttribute("aria-labelledby", title.id);
    section.hidden = !expanded;
    li.append(title, meta, section);
    if (key) {
      reviewRowEls[key] = { toggle: title, section: section, subject: m.subject || key };
      if (expanded) { loadReviewSummary(key); fillReviewSummary(section, key); }
      li.onclick = (ev) => {
        const t = ev && ev.target;
        if (t && t.closest && (t.closest(".review-summary") || t.closest(".q-done"))) return;
        toggleReviewRow(key);
      };
    }
    list.append(li);
  });
  box.append(list);
}
function renderAnswerPane() {
  const box = $("#answer-pane-list");
  const empty = $("#answer-empty");
  if (!box) return;
  const rows = composeAnswerList();
  const err = composeAnswerError ? String(composeAnswerError) : "";
  box.innerHTML = "";
  box.hidden = !rows.length && !err;
  if (empty) empty.hidden = rows.length > 0 || Boolean(err);
  if (err) {
    const alert = document.createElement("div");
    alert.className = "answer-error bad";
    alert.setAttribute("role", "alert");
    alert.textContent = "Could not load answers: " + err;
    box.append(alert);
  }
  if (!rows.length) return;
  const head = document.createElement("div");
  head.className = "review-head";
  head.textContent = "Answer";
  const hint = document.createElement("span");
  hint.className = "dim";
  hint.textContent = "no reply needed · press Done";
  head.append(hint);
  head.append(answerClearButton(rows.map((m) => m.id)));
  box.append(head);
  rows.forEach((m) => {
    const card = document.createElement("article");
    card.className = "answer-card";
    card.setAttribute("data-answer-id", m.id);
    if (typeof setFileLinkBase === "function") setFileLinkBase(card, m.link_base || "");
    const title = document.createElement("div");
    title.className = "answer-subject";
    title.textContent = m.subject;
    title.title = m.subject || "";
    const meta = document.createElement("div");
    meta.className = "q-meta";
    const stateBadge = document.createElement("span");
    stateBadge.className = "badge user_answer";
    stateBadge.textContent = "user_answer";
    meta.append(stateBadge);
    if (m.agent) {
      const agent = document.createElement("span");
      agent.textContent = "→ " + m.agent;
      meta.append(agent);
    }
    if (m.project) {
      const project = document.createElement("span");
      project.textContent = m.project;
      meta.append(project);
    }
    if (m.created_at) {
      const when = document.createElement("span");
      stampAgo(when, m.created_at, " ago");
      meta.append(when);
    }
    if (m.id) meta.append(answerDoneButton(m.id));
    card.append(title, meta);
    if (m.body && m.body.trim()) {
      const context = document.createElement("div");
      context.className = "answer-context dim";
      context.textContent = m.body;
      card.append(context);
    }
    const bodyWrap = document.createElement("div");
    bodyWrap.className = "answer-body-wrap";
    bodyWrap.innerHTML = answerBodyHtml(m.answer);
    card.append(bodyWrap);
    const points = answerPointsNode(m.answer);
    if (points) card.append(points);
    if (m.id) card.onclick = () => openMessage(m.id, { trigger: card });
    box.append(card);
  });
}
function composeTabCountText(name, n) {
  const one = name === "review" ? "review" : "answer";
  const many = one + "s";
  return n ? name.charAt(0).toUpperCase() + name.slice(1) + ", " + n + " " +
    (n === 1 ? one : many) + " waiting" : name.charAt(0).toUpperCase() + name.slice(1);
}
function syncComposeExtraTabs() {
  if (typeof document === "undefined" || !document.querySelector) return;
  const reviewTab = $("#compose-tab-review");
  const reviewBadge = $("#review-badge");
  const answerTab = $("#compose-tab-answer");
  const answerBadge = $("#answer-badge");
  const reviews = composeReviewList();
  const answers = composeAnswerList();
  const answerError = Boolean(composeAnswerError);
  reviewPrune(reviews);
  [[reviewTab, reviewBadge, "review", reviews.length],
   [answerTab, answerBadge, "answer", answers.length]].forEach(([tab, badge, name, count]) => {
    if (tab) {
      tab.hidden = !count && !(name === "answer" && answerError);
      tab.setAttribute("aria-label", composeTabCountText(name, count));
    }
    if (badge) {
      badge.textContent = count ? String(count) : "";
      badge.hidden = !count;
    }
  });
  const active = document.querySelector("#compose-tabs [data-compose-tab].on");
  const activeTab = active ? active.dataset.composeTab : "";
  if ((activeTab === "review" && !reviews.length) ||
      (activeTab === "answer" && !answers.length && !answerError)) {
    if (typeof setComposeTab === "function") setComposeTab("send");
  }
  const stillActive = document.querySelector("#compose-tabs [data-compose-tab].on");
  const tab = stillActive ? stillActive.dataset.composeTab : "";
  if (tab === "review") renderReviewPane();
  else if (tab === "answer") renderAnswerPane();
}
function renderComposeExtra() {
  if (typeof document === "undefined" || !document.querySelector) return;
  const active = document.querySelector("#compose-tabs [data-compose-tab].on");
  const tab = active ? active.dataset.composeTab : "";
  if (tab === "review") renderReviewPane();
  else if (tab === "answer") renderAnswerPane();
}

// Status counts in a card header are bare numbers/icons with a hover/assistive
// label: no text label and no badge outline. Running reuses the Following
// panel's spinner on its own (the count stays in the title/aria-label);
// warning/attention/dead counts carry a small icon. The label stays out of
// the visible text (a title plus aria-label) so the header reads as "3  1"
// rather than "3 queued  1 urgent". The page-header strip passes
// withSpinner=false so its running count stays a bare number.
// --8<-- queue-count:pure
const QCOUNT_ICON = { warn: "⚠", review: "◆", answer: "✉", bad: "✕" };
const QCOUNT_LABEL = { running: "running", queued: "queued", zero: "queued",
  urgent: "urgent", warn: "needs input", review: "review", answer: "answer", bad: "dead" };
function qcount(n, cls, label, withSpinner) {
  const el = document.createElement("span");
  el.className = "q-count " + cls;
  const count = Number(n);
  const text = Number.isFinite(count) ? String(count) : String(n == null ? "" : n);
  el.setAttribute("aria-label", text + " " + label);
  el.title = text + " " + label;
  if (cls === "running" && withSpinner !== false) {
    const spinner = document.createElement("span");
    spinner.className = "q-spinner";
    spinner.setAttribute("aria-hidden", "true");
    el.append(spinner);
    return el;
  }
  const icon = QCOUNT_ICON[cls];
  if (icon) {
    const glyph = document.createElement("span");
    glyph.className = "q-count-icon";
    glyph.textContent = icon;
    glyph.setAttribute("aria-hidden", "true");
    el.append(glyph, document.createTextNode(text));
    return el;
  }
  el.textContent = text;
  return el;
}

// Per-agent status counts for the card header: running never renders when
// zero; the queued number is the non-urgent remainder of the server count
// and renders as a bare 0 (dimmed) when empty; the urgent number counts
// queued rows whose priority is urgent, so three normal plus one urgent
// reads "3  1" instead of "4 queued". No text labels.
function queueUrgentCount(a) {
  const items = Array.isArray(a && a.items) ? a.items : [];
  return items.filter((m) => m && String(m.state || "queued") === "queued"
    && queuePriorityKey(m.priority) === "urgent").length;
}
function queueStatusParts(a) {
  const running = Number(a && a.running) || 0;
  const queued = Number(a && a.queued) || 0;
  const urgent = queueUrgentCount(a);
  const normalQueued = Math.max(0, queued - urgent);
  const needs = Number(a && a.needs_input) || 0;
  const review = Number(a && a.user_review) || 0;
  const answer = Number(a && a.user_answer) || 0;
  const dead = Number(a && a.dead) || 0;
  const parts = [];
  if (running) parts.push(["running", running]);
  if (normalQueued || !urgent) {
    parts.push([normalQueued ? "queued" : "zero", normalQueued]);
  }
  if (urgent) parts.push(["urgent", urgent]);
  if (needs) parts.push(["warn", needs]);
  if (review) parts.push(["review", review]);
  if (answer) parts.push(["answer", answer]);
  if (dead) parts.push(["bad", dead]);
  return parts;
}
// --8<-- end queue-count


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
  if (typeof syncComposeExtraTabs === "function") syncComposeExtraTabs();
  // Idle groups are dropped at render time only: the payload keeps them for
  // the header totals and the Interact Review section.
  const agents = orderQueueAgents(data.agents, queuePrefs.order).filter(queueAgentHasWork);
  // The strip shows bare queue/running counts (no "queued"/"running" words)
  // plus any non-label bits; the title attribute and aria-label carry the
  // plain-language meaning for hover and assistive tech. The queued count
  // takes the panel's ready/queued tone, running keeps its bare number in
  // the accent tone, and review/needs-input/dead reuse qcount()'s icon chips
  // only when nonzero.
  const parts = [qcount(counts.total, "queued", QCOUNT_LABEL.queued)];
  const labels = [counts.total + " queued"];
  if (counts.running) {
    parts.push(qcount(counts.running, "running", QCOUNT_LABEL.running, false));
    labels.push(counts.running + " running");
  }
  [
    ["review", counts.review],
    ["answer", counts.answer],
    ["warn", counts.attention],
    ["bad", counts.dead],
  ].forEach(([cls, n]) => {
    if (!n) return;
    parts.push(qcount(n, cls, QCOUNT_LABEL[cls] || cls));
    labels.push(n + " " + (QCOUNT_LABEL[cls] || cls));
  });
  // `oldest_queued_seconds` answers "is this queue moving?": a deferred or
  // starved queue is visible from the header without expanding a card.
  const oldestQueued = oldestQueuedSeconds(data, state.metrics && state.metrics.raw);
  if (counts.total && oldestQueued != null) {
    parts.push("oldest " + queueAgeLabel(oldestQueued));
    labels.push("oldest " + queueAgeLabel(oldestQueued));
  }
  if (data.derived) {
    parts.push("basic view");
    labels.push("basic view");
  }
  const totalEl = $("#queue-total");
  totalEl.textContent = "";
  parts.forEach((part, index) => {
    if (index) totalEl.append(" · ");
    totalEl.append(part);
  });
  totalEl.setAttribute("aria-label", labels.join(" · "));
  totalEl.title = labels.join(" · ");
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
    // A collapsed card hides its running row, so surface that run's
    // pause/resume control in the header itself; expanded cards keep it on
    // the running row.
    let headerRun = null;
    if (collapsed) {
      for (let i = 0; i < allItems.length; i += 1) {
        headerRun = queueLiveRun(allItems[i], agentName);
        if (headerRun) break;
      }
    }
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
    if (typeof queueStatusParts === "function") {
      queueStatusParts(a).forEach(([cls, n]) => counts.append(qcount(n, cls, QCOUNT_LABEL[cls] || cls)));
    } else {
      // Tests extract renderQueue alone: degrade to the inline shape.
      if (running) counts.append(qcount(running, "running", "running"));
      counts.append(qcount(queued, queued ? "queued" : "zero", "queued"));
      if (a.needs_input) counts.append(qcount(a.needs_input, "warn", "input"));
      if (a.user_review) counts.append(qcount(a.user_review, "review", "review"));
      if (a.user_answer) counts.append(qcount(a.user_answer, "answer", "answer"));
      if (a.dead) counts.append(qcount(a.dead, "bad", "dead"));
    }
    head.append(counts);
    // Kept outside the q-toggle hit target so it stays clickable while
    // collapsed and never expands the card. The turn tile sits directly right
    // of the pause button, scaled to the button height.
    if (headerRun) {
      head.append(queueRunControl(headerRun, "q-head-ctl"));
      const headerTile = liveTurnTile(headerRun);
      if (headerTile) head.append(headerTile);
    }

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
        t.title = m.subject || m.id || "";
        const meta = document.createElement("span");
        meta.className = "q-meta";
        const stateKey = String(m.state || "queued");
        // Running is already shown by the row's side colour (li.q-running);
        // only non-running states carry a text badge.
        if (stateKey !== "running") {
          const state = document.createElement("span");
          state.className = "badge " + stateKey;
          state.textContent = stateKey;
          meta.append(state);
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
        meta.append(when);
        if (m.project) {
          const proj = document.createElement("span");
          proj.textContent = m.project;
          meta.append(proj);
        }
        // Review and answer rows carry their one action inline; no textarea anywhere.
        if (m.state === "user_review") meta.append(reviewDoneButton(m.id));
        if (m.state === "user_answer" && m.id) meta.append(answerDoneButton(m.id));
        const deferredBadge = queueDeferredBadge(m);
        if (deferredBadge) meta.append(deferredBadge);
        if (m.state === "queued" && m.editable === true) {
          const edit = document.createElement("button");
          edit.type = "button";
          edit.className = "q-edit";
          edit.textContent = "View / edit";
          edit.title = "View and edit this queued message before it starts";
          edit.setAttribute("aria-label",
            "View or edit queued message: " + (m.subject || m.id));
          edit.onclick = (ev) => {
            ev.stopPropagation();
            openMessageEdit(m.id);
          };
          meta.append(edit);
        }
        li.append(t, meta);
        if (stateKey === "queued" && m.id) {
          // Iconified top-right cancel for unstarted queued work only; the
          // click never opens the message.
          li.className += " q-cancellable";
          const cancel = document.createElement("button");
          cancel.type = "button";
          cancel.className = "q-cancel";
          cancel.title = "Cancel queued task";
          cancel.setAttribute("aria-label", "Cancel queued task");
          cancel.setAttribute("data-msg-id", m.id);
          cancel.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round"><path d="M6 6l12 12M18 6 6 18"/></svg>';
          cancel.onclick = (ev) => {
            if (ev && ev.stopPropagation) ev.stopPropagation();
            if (cancel.disabled) return;
            cancel.disabled = true;
            post("/api/messages/" + encodeURIComponent(m.id) + "/cancel",
              { reason: "cancelled from panel", reason_code: "operator" })
              .then(() => { if (typeof loadQueue === "function") loadQueue(); loadOverview(); })
              .catch((err) => {
                cancel.disabled = false;
                cancel.title = "Could not cancel: " + String((err && err.message) || err);
              });
          };
          li.append(cancel);
        }
        const liveRun = queueLiveRun(m, agentName);
        if (liveRun) {
          // Running rows get the Active panel's pause/resume control at the
          // right edge; stopPropagation keeps the row's open click out of it.
          li.className += " q-pausable";
          if (liveRun.paused && (" " + li.className + " ").indexOf(" q-paused ") < 0) {
            li.className += " q-paused";
          }
          const ctls = document.createElement("span");
          ctls.className = "q-row-ctls";
          ctls.append(queueRunControl(liveRun, "q-pause-ctl"));
          const turnTile = liveTurnTile(liveRun);
          if (turnTile) ctls.append(turnTile);
          li.append(ctls);
        }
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

// A queue row is a live run when the supervisor still owns it: executing
// (state running) or paused mid-run (state paused / paused flag). /api/queue
// carries run_id and paused on the row; the overview's live Active list fills
// in pausing/paused when the row predates the pause request.
function queueLiveRun(m, agentName) {
  if (!m || typeof m !== "object") return null;
  const stateKey = String(m.state || "queued");
  if (stateKey !== "running" && stateKey !== "paused" && m.paused !== true) return null;
  const active = state && state.overview && Array.isArray(state.overview.active)
    ? state.overview.active : [];
  const ov = active.find((r) => r && (
    (m.run_id && (r.run_id === m.run_id || r.id === m.run_id)) ||
    (m.id && r.message_id === m.id) ||
    (!m.id && !m.run_id && agentName && r.agent === agentName)
  )) || null;
  const runId = m.run_id || (ov && (ov.run_id || ov.id)) || "";
  if (!runId) return null;
  const paused = m.paused === true || stateKey === "paused" ||
    !!(ov && (ov.paused === true || ov.status === "paused"));
  // /api/queue rows carry no turn fields; the overview's live Active row (when
  // matched above) supplies main turns and the configured limit. Row fields win
  // when a payload carries them directly.
  const turns = m.turns !== undefined ? m.turns : (ov ? ov.turns : undefined);
  const turnLimit = m.turn_limit !== undefined ? m.turn_limit
    : (m.turnLimit !== undefined ? m.turnLimit
      : (ov ? (ov.turn_limit !== undefined ? ov.turn_limit : ov.turnLimit) : undefined));
  return {
    run_id: String(runId),
    paused: paused,
    pausing: m.pausing === true || !!(ov && ov.pausing === true),
    turns: turns,
    turn_limit: turnLimit,
  };
}

// Compact turn-budget tile for live runs beside the pause button (Active and
// Queue rows/headers). Reuses the Following tile's continuous ramp model and
// the shared border/tint/fill CSS at pause-button height; a separate element
// outside the pause and open-run click targets.
function liveTurnTile(run) {
  if (typeof followTurnTileModel !== "function") return null;
  const model = followTurnTileModel(run);
  if (!model.turnText) return null;
  const neutral = model.turnColor === "neutral";
  const fill = model.turnFillPct == null ? 0 : model.turnFillPct;
  const tile = document.createElement("span");
  tile.className = "turn-tile" + (neutral ? " neutral" : "");
  tile.textContent = model.turnText;
  tile.setAttribute("role", "img");
  tile.setAttribute("title", model.turnTooltip || "");
  tile.setAttribute("aria-label", model.turnAria || "");
  tile.setAttribute("data-fill", String(fill));
  if (tile.style && tile.style.setProperty) {
    tile.style.setProperty("--rp-turn-fill", fill + "%");
    tile.style.setProperty("--rp-turn-color", neutral ? "var(--dim)" : model.turnColor);
  }
  tile.onclick = (ev) => { if (ev && ev.stopPropagation) ev.stopPropagation(); };
  return tile;
}

// Iconified pause/resume for queue rows and collapsed headers. Mirrors the
// Active panel's .active-ctl: same SVG/labels/disabled-while-pausing state,
// POSTs /api/runs/<run_id>/pause|resume, and never opens the run.
function queueRunControl(run, extraClass) {
  const paused = run.paused === true;
  const pausing = run.pausing === true;
  const ctl = document.createElement("button");
  ctl.type = "button";
  ctl.className = "active-ctl " + (extraClass ? extraClass + " " : "") +
    (paused ? "play" : "pause");
  const label = paused ? "Resume run" : (pausing ? "Pausing…" : "Pause run");
  ctl.title = label;
  ctl.setAttribute("aria-label", label);
  ctl.disabled = !paused && pausing;
  ctl.innerHTML = paused
    ? '<svg viewBox="0 0 24 24" aria-hidden="true" fill="currentColor"><path d="M7 5.2v13.6L19 12z"/></svg>'
    : '<svg viewBox="0 0 24 24" aria-hidden="true" fill="currentColor"><rect x="6.5" y="5" width="3.6" height="14" rx="1"/><rect x="13.9" y="5" width="3.6" height="14" rx="1"/></svg>';
  ctl.onclick = (ev) => {
    if (ev && ev.stopPropagation) ev.stopPropagation();
    if (ctl.disabled) return;
    ctl.disabled = true;
    post("/api/runs/" + encodeURIComponent(run.run_id) + (paused ? "/resume" : "/pause"), {})
      .then(() => { loadOverview(); if (typeof loadQueue === "function") loadQueue(); })
      .catch((err) => {
        ctl.disabled = false;
        const message = String((err && err.message) || err);
        if (typeof alert === "function") alert(message);
        else ctl.title = "Could not update run: " + message;
      });
  };
  return ctl;
}

let queueLoading = false;
async function loadQueue() {
  if (queueLoading) return;
  queueLoading = true;
  try {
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
    if (typeof loadAnswers === "function") loadAnswers();
  } finally {
    queueLoading = false;
  }
}

// --8<-- inbox-slice:pure
// /api/overview only carries the newest 150 messages, so it is the right source
// for the all-on inbox and the wrong one for a narrowed status filter: the chip
// total comes from an all-history GROUP BY, while the rows would come from that
// 150-row slice (Queued 13 but 4 rows). The read-only /api/messages route
// already takes state=, category= and limit=, so a narrowed filter reads its
// own set and the two agree.
function inboxStatusesNarrowed(statuses) {
  return anyStatusOn(statuses) && !statusesAtDefault(statuses);
}
// The default active filter (and all categories) can reuse the active-only
// overview slice; any other selection or hidden category reads /api/messages.
function inboxUsesFetched(statuses, categories) {
  if (!anyStatusOn(statuses)) return false;
  if (!statusesAtDefault(statuses)) return true;
  return !allCategoriesOn(categories);
}
function inboxFetchStates(statuses) {
  const out = [];
  STATUS_FILTERS.forEach(([key]) => {
    if (!statusOn(statuses, key)) return;
    STATUS_STATES[key].forEach((state) => {
      if (!out.includes(state)) out.push(state);
    });
  });
  return out;
}
// SQL `category IN (...)` cannot match a NULL category, which the client reads
// as "other". Send the category param only while "other" is hidden (those rows
// are hidden anyway) and keep the client filter authoritative otherwise, so a
// narrowed status filter never drops NULL-category rows from view.
function inboxFetchCategories(categories) {
  if (categoryOn(categories, "other")) return [];
  return INBOX_CATS.filter((key) => categoryOn(categories, key));
}
function inboxQuery(statuses, categories, cap) {
  if (!inboxUsesFetched(statuses, categories)) return "";
  const parts = [];
  const states = inboxFetchStates(statuses);
  if (states.length) parts.push("state=" + encodeURIComponent(states.join(",")));
  const cats = inboxFetchCategories(categories);
  if (cats.length) parts.push("category=" + encodeURIComponent(cats.join(",")));
  parts.push("limit=" + String(Math.max(1, Number(cap) || INBOX_CAP)));
  return "/api/messages?" + parts.join("&");
}
// The list source: the overview slice for the all-on view, the fetched set for
// a narrowed one. Keeping this in one helper is what makes the two paths
// testable without a DOM.
function inboxSource(overviewMessages, statuses, fetched, categories) {
  if (inboxUsesFetched(statuses, categories)) {
    return Array.isArray(fetched) ? fetched : [];
  }
  return Array.isArray(overviewMessages) ? overviewMessages : [];
}
// How many rows match the active status and category filters: the same
// all-history GROUP BY that feeds the chips, summed over the visible axes.
function inboxMatchTotal(categories, statuses, catFilters) {
  return (Array.isArray(categories) ? categories : []).reduce((total, row) => {
    const key = statusKey(row && row.state);
    if (!key || !statusOn(statuses, key)) return total;
    if (!categoryOn(catFilters, row.category)) return total;
    return total + (Number(row.n) || 0);
  }, 0);
}
// The cap is never silent: a narrowed filter that matched more rows than it
// can show says so instead of looking complete.
function inboxSliceNote(inbox, shown) {
  if (!inbox || !inbox.rows) return "";
  if (inbox.error && !inbox.rows.length) return "could not load matching messages";
  if (inbox.total > shown) return "showing " + shown + " of " + inbox.total + " matching";
  if (inbox.error) return "could not refresh — showing the last loaded list";
  return "";
}
// --8<-- end inbox-slice:pure

// ---- queued message view/edit before dispatch ----------------------------
// Only a queued panel/human-origin message (server `editable`) can be edited;
// the server re-checks state and provenance inside its transaction so a race
// with the supervisor claim fails cleanly with 409.
// --8<-- message-edit:pure
function messageEditEligible(item) {
  return !!(item && item.id && item.state === "queued" && item.editable === true);
}
function messageEditPayload(subject, body) {
  let clean = String(subject == null ? "" : subject).trim();
  if (!clean) return { ok: false, error: "Subject is required." };
  clean = clean.replace(/[\r\n]+/g, " ");
  if (clean.length > 200) {
    return { ok: false, error: "Subject must be 200 characters or fewer." };
  }
  const text = String(body == null ? "" : body);
  if (text.length > 100000) {
    return { ok: false, error: "Body must be 100000 characters or fewer." };
  }
  return { ok: true, body: { subject: clean, body: text } };
}
// --8<-- end message-edit:pure
let msgEditId = null;
let msgEditReturn = null;
let msgEditBusy = false;
let msgEditToastTimer = null;

function msgEditEls() {
  return {
    modal: $("#msg-edit"), subject: $("#msg-edit-subject"), body: $("#msg-edit-body"),
    loading: $("#msg-edit-loading"), error: $("#msg-edit-error"),
    save: $("#msg-edit-save"), cancel: $("#msg-edit-cancel")
  };
}
function msgEditSetError(message) {
  const p = msgEditEls();
  if (!p.error) return;
  p.error.textContent = message || "";
  p.error.hidden = !message;
}
function msgEditSetBusy(busy, label) {
  msgEditBusy = !!busy;
  const p = msgEditEls();
  if (p.save) {
    p.save.disabled = msgEditBusy || !msgEditId;
    p.save.textContent = msgEditBusy && label ? label : "Save";
  }
  if (p.subject) p.subject.disabled = msgEditBusy;
  if (p.body) p.body.disabled = msgEditBusy;
}
function msgEditToast(text) {
  const el = $("#msg-edit-toast");
  if (!el) return;
  el.textContent = String(text || "");
  el.classList.add("show");
  clearTimeout(msgEditToastTimer);
  msgEditToastTimer = setTimeout(() => el.classList.remove("show"), 2600);
}
function closeMessageEdit() {
  const p = msgEditEls();
  if (!p.modal || p.modal.hidden) return;
  p.modal.hidden = true;
  msgEditId = null;
  msgEditBusy = false;
  msgEditSetError("");
  if (p.loading) p.loading.hidden = true;
  const back = msgEditReturn;
  msgEditReturn = null;
  if (back && typeof back.focus === "function" && document.contains(back)) back.focus();
}
async function openMessageEdit(id) {
  const p = msgEditEls();
  if (!p.modal || !id) return;
  msgEditReturn = document.activeElement;
  msgEditId = String(id);
  msgEditSetError("");
  if (p.subject) p.subject.value = "";
  if (p.body) p.body.value = "";
  if (p.loading) p.loading.hidden = false;
  p.modal.hidden = false;
  msgEditSetBusy(false);
  if (p.subject) p.subject.disabled = true;
  if (p.body) p.body.disabled = true;
  if (p.save) { p.save.disabled = true; p.save.textContent = "Save"; }
  if (p.cancel) p.cancel.focus();
  try {
    const res = await fetch("/api/messages/" + encodeURIComponent(msgEditId),
                            { headers: headers() });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || ("Could not load message (" + res.status + ")"));
    if (msgEditId !== String(id)) return;
    const m = data.message || {};
    if (m.state !== "queued" || m.editable === false) {
      throw new Error("This message is no longer an editable queued message.");
    }
    if (p.subject) p.subject.value = String(m.subject == null ? "" : m.subject);
    if (p.body) p.body.value = String(m.body == null ? "" : m.body);
    if (p.loading) p.loading.hidden = true;
    if (p.subject) p.subject.disabled = false;
    if (p.body) p.body.disabled = false;
    if (p.save) { p.save.disabled = false; p.save.textContent = "Save"; }
    if (p.subject) p.subject.focus();
  } catch (err) {
    if (msgEditId !== String(id)) return;
    if (p.loading) p.loading.hidden = true;
    msgEditSetError(String((err && err.message) || err || "Could not load message"));
    if (p.cancel) p.cancel.focus();
  }
}
async function saveMessageEdit() {
  if (msgEditBusy || !msgEditId) return;
  const p = msgEditEls();
  const model = messageEditPayload(
    p.subject ? p.subject.value : "", p.body ? p.body.value : "");
  if (!model.ok) {
    msgEditSetError(model.error);
    if (p.subject) p.subject.focus();
    return;
  }
  const id = msgEditId;
  msgEditSetError("");
  msgEditSetBusy(true, "Saving…");
  try {
    const res = await fetch("/api/messages/" + encodeURIComponent(id), {
      method: "PUT",
      headers: headers({ "Content-Type": "application/json" }),
      body: JSON.stringify(model.body)
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || ("Save failed (" + res.status + ")"));
    if (msgEditId === id) closeMessageEdit();
    msgEditToast("Message updated");
    if (typeof loadQueue === "function") loadQueue().catch(() => {});
    if (typeof loadOverview === "function") loadOverview();
    if (typeof msRefresh === "function" && typeof msDrive !== "undefined" && msDrive.on) {
      msRefresh(true);
    }
  } catch (err) {
    msgEditSetError(String((err && err.message) || err || "Save failed"));
    msgEditSetBusy(false);
  }
}
function msgEditKeydown(ev) {
  const p = msgEditEls();
  if (!p.modal || p.modal.hidden) return;
  if (ev.key === "Escape") { ev.preventDefault(); closeMessageEdit(); return; }
  if (ev.key !== "Tab") return;
  const focusables = Array.prototype.slice.call(p.modal.querySelectorAll(
    "button:not([hidden]):not([disabled]), input:not([hidden]):not([disabled])," +
    " textarea:not([hidden]):not([disabled])"));
  if (!focusables.length) return;
  const idx = focusables.indexOf(document.activeElement);
  if (ev.shiftKey && idx <= 0) {
    ev.preventDefault();
    focusables[focusables.length - 1].focus();
  } else if (!ev.shiftKey && idx >= focusables.length - 1) {
    ev.preventDefault();
    focusables[0].focus();
  }
}
function initMessageEdit() {
  const modal = $("#msg-edit");
  if (!modal) return;
  modal.addEventListener("keydown", msgEditKeydown);
  const wire = (sel, fn) => {
    const el = $(sel);
    if (el) el.addEventListener("click", fn);
  };
  wire("#msg-edit-backdrop", () => closeMessageEdit());
  wire("#msg-edit-cancel", () => closeMessageEdit());
  wire("#msg-edit-save", () => saveMessageEdit());
  const subject = $("#msg-edit-subject");
  if (subject) {
    subject.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter") { ev.preventDefault(); saveMessageEdit(); }
    });
  }
}
initMessageEdit();
