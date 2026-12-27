// --8<-- backlog-status:pure
// The backlog row's Status cell is free text ("done 2026-11-18 (msg_x)",
// "gated 2026-12-01"); the server's `state` is its first word lowercased.
// This order is the filter order, not file order.
const BACKLOG_STATUS_LABELS = [
  ["ready", "ready"], ["in_progress", "in progress"], ["pending", "pending"],
  ["gated", "gated"], ["blocked", "blocked"], ["done", "done"],
  ["dropped", "dropped"], ["unknown", "unknown"],
];
const BACKLOG_STATUS_KEYS = BACKLOG_STATUS_LABELS.map(([key]) => key);
function backlogStatusLabel(key) {
  const found = BACKLOG_STATUS_LABELS.find(([value]) => value === key);
  return found ? found[1] : "unknown";
}
function backlogStatus(item) {
  const raw = String((item && (item.state || item.status)) || "").trim().toLowerCase();
  const word = raw.split(/[\s:]/)[0];
  return BACKLOG_STATUS_KEYS.includes(word) ? word : "unknown";
}
// One entry per status that is actually present, in canonical order, so the
// strip never grows a zero-count chip for a state no row uses.
function backlogStatusCounts(items) {
  const totals = {};
  (Array.isArray(items) ? items : []).forEach((it) => {
    const key = backlogStatus(it);
    totals[key] = (totals[key] || 0) + 1;
  });
  return BACKLOG_STATUS_KEYS.filter((key) => totals[key]).reduce((out, key) => {
    out[key] = totals[key];
    return out;
  }, {});
}
function backlogStatusOn(filters, key) {
  return !filters || filters[key] !== false;
}
function anyBacklogStatusOn(filters, totals) {
  const keys = Object.keys(totals || {});
  return keys.length > 0 && keys.some((key) => backlogStatusOn(filters, key));
}
function backlogPassesStatusFilters(item, filters) {
  return backlogStatusOn(filters, backlogStatus(item));
}
function backlogNotesKey(item, index) {
  return String((item && item.id) || ("row-" + index));
}
// Chip selection is a client preference. The stored payload is the list of
// status keys that are on, because `null` already means "all on" in state and
// an empty array has to stay distinct: all-off must survive a reload instead
// of collapsing back to the default. Keys outside BACKLOG_STATUS_KEYS are
// dropped, and a payload naming no known status is treated as absent rather
// than as a deliberate all-off.
const BACKLOG_FILTERS_KEY = "agents:backlog-statuses:v1";
function defaultBacklogStatuses() {
  return null;
}
function normalizeBacklogStatuses(raw) {
  if (!Array.isArray(raw)) return defaultBacklogStatuses();
  const known = raw.map(String).filter((key) => BACKLOG_STATUS_KEYS.includes(key));
  if (!known.length && raw.length) return defaultBacklogStatuses();
  const out = {};
  BACKLOG_STATUS_KEYS.forEach((key) => { out[key] = known.includes(key); });
  return BACKLOG_STATUS_KEYS.every((key) => out[key]) ? null : out;
}
function loadBacklogStatuses() {
  try {
    return normalizeBacklogStatuses(JSON.parse(localStorage.getItem(BACKLOG_FILTERS_KEY) || "null"));
  } catch (e) {
    return defaultBacklogStatuses();
  }
}
function saveBacklogStatuses(filters) {
  try {
    if (!filters) {
      localStorage.removeItem(BACKLOG_FILTERS_KEY);
      return;
    }
    localStorage.setItem(BACKLOG_FILTERS_KEY, JSON.stringify(
      BACKLOG_STATUS_KEYS.filter((key) => backlogStatusOn(filters, key))));
  } catch (e) { /* localStorage blocked: the in-session choice still applies */ }
}
// --8<-- end backlog-status:pure

// --8<-- backlog-sprint:pure
// Sprint view: the Notes cell is the only place a row records its wave, owner
// and PR ("W2; owner frontend; PR #582 (agent/ops/x) merged de1031f"). These
// helpers read that prose; they never write it and never add a backend field.
// Links default to the org repo and switch to a repo named as "repo owner/name"
// in the same Notes cell, so project rows (retro-weather) link to their own PR.
const BACKLOG_REQUIRED_GROUPS = ["ready", "in_progress", "done"];
const BACKLOG_DEFAULT_REPO = "Qwarkster/agents";
const BACKLOG_SPRINT_RE = /\bW(\d{1,2})\b/i;
const BACKLOG_OWNER_RE = /\bowner\s*:?\s*([A-Za-z][A-Za-z0-9_-]*)/i;
const BACKLOG_PR_RE = /(?:PR\s*)?#(\d+)\b/g;
const BACKLOG_PR_HINT_RE = /agent\/|\bhead\s+[0-9a-f]{7}|merge|squash|opened|draft/i;
const BACKLOG_MERGE_RE = /\b(?:merged|merge\s+sha[:\s]+)\s*([0-9a-f]{7,40})\b/i;
const BACKLOG_REPO_RE = /\brepo\s+([A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+)/i;
function backlogSprintId(item) {
  const match = String((item && item.notes) || "").match(BACKLOG_SPRINT_RE);
  return match ? "W" + Number(match[1]) : "";
}
function backlogOwner(item) {
  const match = String((item && item.notes) || "").match(BACKLOG_OWNER_RE);
  return match ? match[1].toLowerCase() : "";
}
function backlogRepo(item) {
  const match = String((item && item.notes) || "").match(BACKLOG_REPO_RE);
  return match ? match[1] : BACKLOG_DEFAULT_REPO;
}
function backlogPrRef(item) {
  const notes = String((item && item.notes) || "");
  // A fresh regex per call: a module-level /g object keeps lastIndex between
  // rows and would silently skip a link on the second render.
  const re = new RegExp(BACKLOG_PR_RE.source, "g");
  let match;
  while ((match = re.exec(notes))) {
    const start = Math.max(0, match.index - 80);
    const end = Math.min(notes.length, match.index + match[0].length + 80);
    // A passing mention is not this row's PR: require branch/merge context.
    if (!BACKLOG_PR_HINT_RE.test(notes.slice(start, end))) continue;
    const number = Number(match[1]);
    return {
      number: number,
      label: "PR #" + number,
      url: "https://github.com/" + backlogRepo(item) + "/pull/" + number,
    };
  }
  return null;
}
function backlogMergeRef(item) {
  const match = String((item && item.notes) || "").match(BACKLOG_MERGE_RE);
  if (!match) return null;
  const sha = match[1].toLowerCase();
  return {
    sha: sha,
    label: "merge " + sha.slice(0, 7),
    url: "https://github.com/" + backlogRepo(item) + "/commit/" + sha,
  };
}
function backlogSprintIds(items, selected) {
  const seen = new Set();
  (Array.isArray(items) ? items : []).forEach((item) => {
    const id = backlogSprintId(item);
    if (id) seen.add(id);
  });
  if (selected) seen.add(selected);
  return Array.from(seen).sort((a, b) => Number(a.slice(1)) - Number(b.slice(1)));
}
function backlogSprintCounts(items) {
  const totals = {};
  (Array.isArray(items) ? items : []).forEach((item) => {
    const id = backlogSprintId(item) || "none";
    totals[id] = (totals[id] || 0) + 1;
  });
  return totals;
}
function backlogPassesSprint(item, sprint) {
  return !sprint || backlogSprintId(item) === sprint;
}
// `pending` rows are parked: the tick never picks them. They render in their
// own `parked` group with the dependency named in Notes ("Deps: SI-nnn",
// "depends on SI-nnn", "start after SI-nnn"), so a parked row is not mistaken
// for ready work. Status chips and /api/backlog counts keep the `pending` key.
const BACKLOG_PARKED_KEY = "parked";
const BACKLOG_DEPENDS_RE = /\b(?:depends\s+on|deps|start\s+after)\s*:?\s*([^.;\n]*)/i;
const BACKLOG_DEPENDENCY_RE = /\bSI-\d+\b/gi;
function backlogGroupKey(item) {
  const key = backlogStatus(item);
  return key === "pending" ? BACKLOG_PARKED_KEY : key;
}
function backlogGroupLabel(key) {
  return key === BACKLOG_PARKED_KEY ? "parked" : backlogStatusLabel(key);
}
function backlogDependsOn(item) {
  const match = String((item && item.notes) || "").match(BACKLOG_DEPENDS_RE);
  if (!match) return [];
  const ids = (match[1].match(BACKLOG_DEPENDENCY_RE) || [])
    .map((id) => id.toUpperCase());
  return ids.filter((id, index) => ids.indexOf(id) === index);
}
function backlogDependsLabel(item) {
  const ids = backlogDependsOn(item);
  return ids.length ? "depends on " + ids.join(", ") : "no named dependency";
}
function backlogGroupCounts(items) {
  const totals = { ready: 0, in_progress: 0, done: 0 };
  (Array.isArray(items) ? items : []).forEach((item) => {
    const key = backlogGroupKey(item);
    totals[key] = (totals[key] || 0) + 1;
  });
  return totals;
}
function backlogGroupOrder(items) {
  const totals = backlogGroupCounts(items);
  const order = BACKLOG_REQUIRED_GROUPS.slice();
  Object.keys(totals).forEach((key) => {
    if (totals[key] && order.indexOf(key) === -1) order.push(key);
  });
  return order;
}
function backlogSprintParam() {
  if (typeof location === "undefined" || !location.search) return null;
  const raw = new URLSearchParams(location.search).get("sprint") || "";
  return /^w\d{1,2}$/i.test(raw) ? raw.toUpperCase() : null;
}
function setBacklogSprint(sprint) {
  state.backlogSprint = sprint || null;
  try {
    if (typeof location !== "undefined" && typeof history !== "undefined") {
      const next = new URL(location.href);
      if (state.backlogSprint) next.searchParams.set("sprint", state.backlogSprint);
      else next.searchParams.delete("sprint");
      history.replaceState(null, "", next.pathname + next.search + next.hash);
    }
  } catch (err) { /* opaque origin: the filter still applies in-session */ }
  renderBacklog(state.backlogRaw);
}
// --8<-- end backlog-sprint:pure

function renderBacklogSprints(items) {
  const box = $("#backlog-sprints");
  if (!box) return;
  const selected = state.backlogSprint || null;
  const counts = backlogSprintCounts(items);
  const total = Array.isArray(items) ? items.length : 0;
  const chips = [["", "all", total]];
  backlogSprintIds(items, selected).forEach((id) => {
    chips.push([id, id, counts[id] || 0]);
  });
  box.replaceChildren();
  chips.forEach(([value, label, count]) => {
    const on = value === (selected || "");
    const chip = document.createElement("button");
    chip.type = "button";
    chip.className = "chip si-sprint" + (on ? " on" : "");
    chip.dataset.sprint = value;
    chip.setAttribute("aria-pressed", on ? "true" : "false");
    chip.title = value ? "Show only " + label + " rows" : "Show rows from every sprint";
    chip.innerHTML = escHtml(label) + '<span class="n">' + escHtml(count) + "</span>";
    chip.onclick = () => setBacklogSprint(value || null);
    box.append(chip);
  });
}

function renderBacklogFilters(items) {
  const box = $("#backlog-filters");
  if (!box) return;
  const totals = backlogStatusCounts(items);
  state.backlogTotals = totals;
  box.replaceChildren();
  Object.keys(totals).forEach((key) => {
    const on = backlogStatusOn(state.backlogStatuses, key);
    const chip = document.createElement("button");
    chip.type = "button";
    chip.className = "chip si-chip " + key + (on ? " on" : "");
    chip.dataset.status = key;
    chip.setAttribute("aria-pressed", on ? "true" : "false");
    chip.title = (on ? "Hide " : "Show ") + backlogStatusLabel(key) + " items";
    chip.innerHTML = escHtml(backlogStatusLabel(key)) +
      '<span class="n">' + escHtml(totals[key]) + "</span>";
    chip.onclick = () => {
      const next = Object.assign({}, state.backlogStatuses);
      next[key] = !backlogStatusOn(state.backlogStatuses, key);
      state.backlogStatuses = next;
      saveBacklogStatuses(state.backlogStatuses);
      renderBacklog(state.backlogRaw);
      const again = Array.prototype.find.call(
        $("#backlog-filters").children, (el) => el.dataset.status === key);
      if (again) again.focus({ preventScroll: true });
    };
    box.append(chip);
  });
}

// A failed fetch and an unreadable file must look the same: clear the status
// chips so no counts survive, then show one unavailable state in the body.
function renderBacklogUnavailable(reason) {
  state.backlogRaw = {};
  renderBacklogFilters([]);
  const sprintBox = $("#backlog-sprints");
  if (sprintBox) sprintBox.replaceChildren();
  const tickBox = $("#backlog-tick");
  if (tickBox) {
    tickBox.textContent = "backlog unavailable";
    tickBox.className = "dim";
  }
  const box = $("#backlog");
  if (!box) return;
  box.classList.remove("empty");
  box.replaceChildren();
  const err = document.createElement("div");
  err.className = "empty";
  err.textContent = reason ? "backlog unavailable: " + reason : "backlog unavailable";
  box.append(err);
}

// One backlog row: status, id, title, area/size, then a detail line with the
// owner, wave and PR/merge links parsed from Notes. Every value lands through
// textContent (or a digits/regex-built href); Notes prose is never parsed as
// markup.
function backlogRowNode(it, index) {
  const key = backlogStatus(it);
  const li = document.createElement("li");
  li.className = "si-row " + key;
  const statusEl = document.createElement("span");
  statusEl.className = "badge si-status " + key;
  statusEl.textContent = backlogStatusLabel(key);
  const id = document.createElement("span");
  id.className = "si-id";
  id.textContent = it.id || "?";
  const title = document.createElement("span");
  title.className = "si-title";
  title.textContent = it.item || "";
  title.title = it.item || "";
  const meta = document.createElement("span");
  meta.className = "si-meta";
  meta.textContent = [it.area, it.size].filter(Boolean).join(" · ");
  li.append(statusEl, id, title, meta);

  let btn = null;
  let notes = null;
  let notesKey = "";
  if (it.notes) {
    // Notes are collapsed by default: a long row must not become a wall of
    // text. The open/closed set lives on the panel state, so filtering or a
    // refresh does not silently close a row the human opened.
    notesKey = backlogNotesKey(it, index);
    const notesId = "si-notes-" + index;
    const expanded = state.backlogNotes.has(notesKey);
    btn = document.createElement("button");
    btn.type = "button";
    btn.className = "si-notes-btn";
    btn.textContent = "notes";
    btn.title = "Show notes for " + (it.id || "this row");
    btn.setAttribute("aria-expanded", expanded ? "true" : "false");
    btn.setAttribute("aria-controls", notesId);
    notes = document.createElement("p");
    notes.className = "si-notes";
    notes.id = notesId;
    notes.hidden = !expanded;
    notes.textContent = it.notes;
    btn.onclick = () => {
      const next = new Set(state.backlogNotes);
      if (next.has(notesKey)) next.delete(notesKey); else next.add(notesKey);
      state.backlogNotes = next;
      const open = next.has(notesKey);
      notes.hidden = !open;
      btn.setAttribute("aria-expanded", open ? "true" : "false");
    };
    li.append(btn);
  }

  const detail = document.createElement("div");
  detail.className = "si-detail";
  const ownerName = backlogOwner(it);
  const owner = document.createElement("span");
  owner.className = "si-owner" + (ownerName ? "" : " unowned");
  owner.textContent = ownerName ? "owner " + ownerName : "owner —";
  const waveName = backlogSprintId(it);
  const wave = document.createElement("span");
  wave.className = "si-wave";
  wave.textContent = waveName || "no wave";
  detail.append(owner, wave);
  if (key === "pending") {
    const depends = document.createElement("span");
    depends.className = "si-depends";
    depends.textContent = backlogDependsLabel(it);
    detail.append(depends);
  }
  const pr = backlogPrRef(it);
  if (pr) {
    const link = document.createElement("a");
    link.className = "si-pr";
    link.href = pr.url;
    link.rel = "noopener noreferrer";
    link.target = "_blank";
    link.textContent = pr.label;
    link.title = "Open " + pr.label;
    detail.append(link);
  }
  const merge = backlogMergeRef(it);
  if (merge) {
    const link = document.createElement("a");
    link.className = "si-merge";
    link.href = merge.url;
    link.rel = "noopener noreferrer";
    link.target = "_blank";
    link.textContent = merge.label;
    link.title = "Merge commit " + merge.sha;
    detail.append(link);
  }
  li.append(detail);
  if (notes) li.append(notes);
  return li;
}

// Self-improvement panel: GET /api/backlog feeds the org/SELF-IMPROVEMENT.md
// rows plus the last sched_self_improvement tick. Rows come from the file, so an
// empty or missing backlog renders an empty state instead of throwing. Rows are
// grouped by status; the sprint chips narrow every group and their counts.
const BACKLOG_TICK_ONELINER = 200;
// The tick badge: a glanceable one-liner plus, when the summary is longer, a
// details/summary disclosure holding the whole text. Nothing is ever clipped
// without a way to read it (title + aria-label + disclosure body).
function renderBacklogTick(tickBox, tick) {
  if (!tick) {
    tickBox.textContent = "no tick recorded";
    tickBox.className = "dim";
    return;
  }
  const tickState = tick.state || "unknown";
  const summary = tick.summary ? String(tick.summary) : "";
  const line = document.createElement("span");
  line.className = "tick-line";
  line.append(tickState + " · ");
  if (tick.started_at) {
    const when = document.createElement("span");
    line.append(stampAgo(when, tick.started_at, " ago"));
  } else {
    line.append("unknown time");
  }
  if (summary) {
    const clipped = summary.length > BACKLOG_TICK_ONELINER;
    line.append(" · " + (clipped ? summary.slice(0, BACKLOG_TICK_ONELINER) + "…" : summary));
    line.title = summary;
    line.setAttribute("aria-label", tickState + ": " + summary);
  }
  const parts = [line];
  if (summary.length > BACKLOG_TICK_ONELINER) {
    const more = document.createElement("details");
    more.className = "tick-more";
    const label = document.createElement("summary");
    label.textContent = "read full tick";
    const full = document.createElement("p");
    full.className = "tick-full";
    full.textContent = summary;
    more.append(label, full);
    parts.push(more);
  }
  tickBox.replaceChildren(...parts);
  tickBox.className = "badge " + (tick.state === "ok" ? "done" : "queued");
}

function renderBacklog(raw) {
  const data = raw && typeof raw === "object" ? raw : {};
  state.backlogRaw = data;
  const items = Array.isArray(data.items) ? data.items : [];
  if (state.backlogSprint === undefined) state.backlogSprint = backlogSprintParam();

  renderBacklogTick($("#backlog-tick"), data.last_tick);

  if (data.error) {
    renderBacklogUnavailable(String(data.error));
    return;
  }

  const box = $("#backlog");
  box.classList.remove("empty");
  box.replaceChildren();
  if (!items.length) {
    renderBacklogFilters([]);
    const sprintBox = $("#backlog-sprints");
    if (sprintBox) sprintBox.replaceChildren();
    const empty = document.createElement("div");
    empty.className = "empty";
    empty.textContent = "no backlog rows";
    box.append(empty);
    return;
  }
  renderBacklogSprints(items);
  const sprintItems = items.filter((it) => backlogPassesSprint(it, state.backlogSprint));
  renderBacklogFilters(sprintItems);
  if (!sprintItems.length) {
    // A sprint id with no rows is an answer, not an error: name the sprint and
    // show the three required counts at zero so the empty state cannot be
    // mistaken for a failed load.
    const empty = document.createElement("div");
    empty.className = "si-empty si-empty-sprint";
    empty.dataset.sprint = state.backlogSprint || "";
    empty.textContent = "sprint " + (state.backlogSprint || "") + " has no rows";
    const counts = document.createElement("span");
    counts.className = "si-empty-counts";
    counts.textContent = BACKLOG_REQUIRED_GROUPS.map(
      (key) => backlogStatusLabel(key) + " 0").join(" · ");
    empty.append(counts);
    box.append(empty);
    return;
  }
  const statusesOn = anyBacklogStatusOn(state.backlogStatuses, state.backlogTotals);
  if (!statusesOn) {
    const empty = document.createElement("div");
    empty.className = "si-empty";
    empty.textContent = "no filters selected — turn on a status filter";
    box.append(empty);
    return;
  }
  const shown = sprintItems.filter((it) => backlogPassesStatusFilters(it, state.backlogStatuses));
  backlogGroupOrder(shown).forEach((key) => {
    const rows = shown.filter((it) => backlogGroupKey(it) === key);
    // ready/in_progress/done always render so their per-group counts (zero
    // included) are visible; other statuses only when a row uses them.
    if (!rows.length && BACKLOG_REQUIRED_GROUPS.indexOf(key) === -1) return;
    const section = document.createElement("section");
    section.className = "si-group " + key;
    section.dataset.status = key;
    const head = document.createElement("div");
    head.className = "si-group-head";
    const badge = document.createElement("span");
    badge.className = "badge si-status " + key;
    badge.textContent = backlogGroupLabel(key);
    const count = document.createElement("span");
    count.className = "si-group-count";
    count.textContent = String(rows.length);
    count.title = rows.length + (rows.length === 1 ? " row" : " rows");
    head.append(badge, count);
    const list = document.createElement("ul");
    list.className = "si-list";
    rows.forEach((it) => list.append(backlogRowNode(it, items.indexOf(it))));
    section.append(head, list);
    box.append(section);
  });
}

async function loadBacklog() {
  try {
    renderBacklog(await api("/api/backlog"));
  } catch (err) {
    renderBacklogUnavailable(err && err.message ? String(err.message) : "");
  }
}

// Artifacts panel: read-only GET /api/artifacts, contract frozen in
// projects/agents/notes/ARTIFACT-WORKFLOW-PLAN.md §7. Previews are untrusted
// bytes, so a thumbnail is always an <img> from the panel's own endpoint and
// SVG (or any failed load) falls back to the type glyph.
// --8<-- artifacts:pure
const ARTIFACT_LIMIT = 24;
const ARTIFACT_GLYPHS = { image: "▧", document: "▤", model: "◈", audio: "♪", text: "≡" };
// Panel-scoped prefs. Unknown or legacy stored values normalize to the
// defaults below instead of blanking the panel.
const ARTIFACT_VIEW_KEY = "agents.artifacts.view.v1";
const ARTIFACT_TILE_KEY = "agents.artifacts.tile.v1";
const ARTIFACT_TAB_KEY = "agents.artifacts.tab.v1";
const ARTIFACT_DEFAULT_VIEW = "tiled";
const ARTIFACT_DEFAULT_TILE = "large";
const ARTIFACT_DEFAULT_TAB = "inbox";
const ARTIFACT_VIEW_ALIASES = { tiled: "tiled", tile: "tiled", grid: "tiled", cards: "tiled",
                                list: "list", rows: "list", compact: "list" };
const ARTIFACT_TILE_ALIASES = { small: "small", sm: "small", s: "small", compact: "small",
                                large: "large", lg: "large", l: "large", big: "large" };
const ARTIFACT_TAB_ALIASES = { inbox: "inbox", active: "inbox", archive: "archive",
                                archived: "archive" };
function artifactChoice(raw, aliases, fallback) {
  const key = String(raw == null ? "" : raw).trim().toLowerCase();
  return aliases[key] || fallback;
}
function artifactView(raw) {
  return artifactChoice(raw, ARTIFACT_VIEW_ALIASES, ARTIFACT_DEFAULT_VIEW);
}
function artifactTile(raw) {
  return artifactChoice(raw, ARTIFACT_TILE_ALIASES, ARTIFACT_DEFAULT_TILE);
}
function artifactTab(raw) {
  return artifactChoice(raw, ARTIFACT_TAB_ALIASES, ARTIFACT_DEFAULT_TAB);
}
function artifactIsArchived(item) { return Boolean(item && item.archived); }
// Tab counts come from the API; ``total`` stays the count of the collection on
// screen so an older server without the split still renders.
function artifactCounts(raw) {
  const counts = (raw && raw.counts) || {};
  const total = Number(counts.total);
  const inbox = Number(counts.inbox);
  const archived = Number(counts.archived);
  return {
    inbox: Number.isFinite(inbox) && inbox >= 0
      ? inbox : (Number.isFinite(total) && total >= 0 ? total : 0),
    archived: Number.isFinite(archived) && archived >= 0 ? archived : 0,
  };
}
function artifactGlyph(item) {
  const type = String((item && item.type) || "").toLowerCase();
  return ARTIFACT_GLYPHS[type] || "◇";
}
// <img src> and <a download href> cannot send X-Agents-Token, and do_GET
// _authorized() guards /api/artifacts/<id>/{thumbnail,download}. With
// AGENTS_WEB_TOKEN set, an un-tokened preview degrades to a glyph and Download
// 401s, so the token rides in the query string exactly like startStream's
// EventSource does.
function artifactAuthedUrl(url) {
  if (!url || !TOKEN) return url;
  return url + (url.indexOf("?") === -1 ? "?" : "&") + "token=" + encodeURIComponent(TOKEN);
}
const ARTIFACT_ID_RE = /^art-\d{8}-[0-9a-f]{6}$/;
function artifactThumbUrl(item) {
  if (!item) return "";
  const mime = String(item.mime || "").toLowerCase();
  const url = String(item.thumbnail_url || "");
  if (mime === "image/svg+xml" || /\.svg$/i.test(url)) return "";
  const m = /^\/api\/artifacts\/([^/?#]+)\/thumbnail$/.exec(url);
  return m && ARTIFACT_ID_RE.test(m[1]) ? artifactAuthedUrl(url) : "";
}
function artifactDownloadUrl(item) {
  const id = String((item && item.id) || "");
  return ARTIFACT_ID_RE.test(id) ? artifactAuthedUrl("/api/artifacts/" + id + "/download") : "";
}
function artifactSize(bytes) {
  const n = Number(bytes);
  if (!Number.isFinite(n) || n < 0) return "unknown size";
  if (n < 1024) return n + " B";
  const units = ["KB", "MB", "GB", "TB"];
  let value = n / 1024;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) { value /= 1024; unit += 1; }
  const shown = value >= 10 ? Math.round(value) : Math.round(value * 10) / 10;
  return shown + " " + units[unit];
}
function artifactDate(iso) {
  return fmtMBT(String(iso || ""), "long") || "unknown date";
}
function artifactTitle(item) {
  const title = String((item && item.title) || "").trim();
  return title || "Untitled artifact";
}
function artifactList(raw) {
  const items = raw && Array.isArray(raw.items)
    ? raw.items.filter((row) => row && typeof row === "object" && row.id) : [];
  const counts = (raw && raw.counts) || {};
  const total = Number(counts.total);
  return { items: items,
           total: Number.isFinite(total) && total >= 0 ? total : items.length,
           next: raw && raw.next ? String(raw.next) : "" };
}
// Cheap identity for a polled first page: cursor + count + id order. The poller
// compares it with the one on screen so an unchanged payload costs no DOM work
// (and no thumbnail re-request).
function artifactSignature(data) {
  const items = data && Array.isArray(data.items) ? data.items : [];
  return [String((data && data.next) || ""),
          String((data && data.total) || 0),
          items.map((item) => String((item && item.id) || "")).join(",")].join("|");
}
// Fold a polled first page over the rows already on screen: page one is
// replaced in place, extra pages reached with Load more are kept behind it.
// Returns false when nothing changed, so the caller can skip rendering.
function mergeArtifactPage(current, data) {
  const sig = artifactSignature(data);
  if (sig === current.sig) return false;
  const firstIds = new Set(data.items.map((row) => String(row.id)));
  const rest = current.items.filter((row) => !firstIds.has(String(row.id)));
  current.items = data.items.concat(rest);
  current.next = data.next;
  current.total = data.total;
  current.sig = sig;
  current.error = "";
  return true;
}
// --8<-- end artifacts:pure

// Panel prefs and actions. These touch localStorage, the DOM and POST, so they
// stay outside the pure block the node helper tests extract.
function artifactStored(key) {
  try { return localStorage.getItem(key) || ""; } catch (e) { return ""; }
}

function artifactPref(key, value) {
  try { localStorage.setItem(key, value); } catch (e) { /* blocked: in-session only */ }
}

function artifactRadioKey(ev, selector) {
  if (!ev) return;
  const keys = ["ArrowRight", "ArrowDown", "ArrowLeft", "ArrowUp"];
  if (keys.indexOf(ev.key) === -1) return;
  const nodes = Array.prototype.slice.call(document.querySelectorAll(selector));
  const at = nodes.indexOf(document.activeElement);
  if (at === -1) return;
  ev.preventDefault();
  const step = ev.key === "ArrowRight" || ev.key === "ArrowDown" ? 1 : -1;
  const next = nodes[(at + step + nodes.length) % nodes.length];
  if (!next) return;
  next.focus();
  next.click();
}

function artifactTabKey(ev) {
  if (!ev) return;
  const tabs = [$("#art-tab-inbox"), $("#art-tab-archive")].filter(Boolean);
  const at = tabs.indexOf(document.activeElement);
  if (at === -1) return;
  let next = null;
  if (ev.key === "ArrowRight") next = tabs[(at + 1) % tabs.length];
  else if (ev.key === "ArrowLeft") next = tabs[(at - 1 + tabs.length) % tabs.length];
  else if (ev.key === "Home") next = tabs[0];
  else if (ev.key === "End") next = tabs[tabs.length - 1];
  else return;
  ev.preventDefault();
  next.focus();
  applyArtifactTab(next.getAttribute("data-art-tab"));
}

function syncArtifactControls() {
  const st = state.artifacts;
  const view = artifactView(st.view);
  const tile = artifactTile(st.tile);
  const tab = artifactTab(st.tab);
  document.querySelectorAll("[data-art-view]").forEach((btn) => {
    const on = btn.getAttribute("data-art-view") === view;
    btn.setAttribute("aria-checked", on ? "true" : "false");
    btn.tabIndex = on ? 0 : -1;
  });
  const tiles = $("#art-tile-size");
  if (tiles) tiles.hidden = view !== "tiled";
  document.querySelectorAll("[data-art-tile]").forEach((btn) => {
    const on = btn.getAttribute("data-art-tile") === tile;
    btn.setAttribute("aria-checked", on ? "true" : "false");
    btn.tabIndex = on ? 0 : -1;
  });
  document.querySelectorAll("[data-art-tab]").forEach((btn) => {
    const on = btn.getAttribute("data-art-tab") === tab;
    btn.setAttribute("aria-selected", on ? "true" : "false");
    btn.tabIndex = on ? 0 : -1;
  });
  const panel = $("#artifacts");
  if (panel) {
    panel.setAttribute("aria-labelledby",
                        tab === "archive" ? "art-tab-archive" : "art-tab-inbox");
  }
  const counts = st.counts || artifactCounts({ counts: { total: st.total } });
  const inboxCount = $("#art-inbox-count");
  if (inboxCount) inboxCount.textContent = String(counts.inbox || 0);
  const archiveCount = $("#art-archive-count");
  if (archiveCount) archiveCount.textContent = String(counts.archived || 0);
}

function applyArtifactView(view) {
  state.artifacts.view = artifactView(view);
  artifactPref(ARTIFACT_VIEW_KEY, state.artifacts.view);
  syncArtifactControls();
  renderArtifacts();
}

function applyArtifactTile(tile) {
  state.artifacts.tile = artifactTile(tile);
  artifactPref(ARTIFACT_TILE_KEY, state.artifacts.tile);
  syncArtifactControls();
  renderArtifacts();
}

function applyArtifactTab(tab) {
  const next = artifactTab(tab);
  if (artifactTab(state.artifacts.tab) === next) {
    syncArtifactControls();
    return;
  }
  state.artifacts.tab = next;
  artifactPref(ARTIFACT_TAB_KEY, next);
  syncArtifactControls();
  loadArtifacts({ reset: true });
}

// Archive/unarchive one item, then drop it from the current collection in
// place: no reload, and the tab counts move by exactly one.
async function setArtifactArchived(item, archived) {
  const id = String((item && item.id) || "");
  if (!ARTIFACT_ID_RE.test(id)) return;
  const previous = state.artifacts.counts ||
    artifactCounts({ counts: { total: state.artifacts.total } });
  try {
    const res = await post("/api/artifacts/" + id + "/archive",
                           { archived: Boolean(archived) });
    const nowArchived = Boolean(res && res.archived);
    state.artifacts.items = state.artifacts.items.filter((row) => String(row.id) !== id);
    const inbox = Math.max(0, previous.inbox + (nowArchived ? -1 : 1));
    const archivedCount = Math.max(0, previous.archived + (nowArchived ? 1 : -1));
    state.artifacts.counts = { inbox: inbox, archived: archivedCount };
    state.artifacts.total = artifactTab(state.artifacts.tab) === "archive"
      ? archivedCount : inbox;
    state.artifacts.error = "";
    renderArtifacts();
    syncArtifactControls();
  } catch (err) {
    state.artifacts.error = "could not " + (archived ? "archive" : "unarchive") + " artifact";
    renderArtifacts();
  }
}

function initArtifactControls() {
  state.artifacts.view = artifactView(artifactStored(ARTIFACT_VIEW_KEY));
  state.artifacts.tile = artifactTile(artifactStored(ARTIFACT_TILE_KEY));
  state.artifacts.tab = artifactTab(artifactStored(ARTIFACT_TAB_KEY));
  document.querySelectorAll("[data-art-view]").forEach((btn) => {
    btn.addEventListener("click", () => applyArtifactView(btn.getAttribute("data-art-view")));
    btn.addEventListener("keydown", (ev) => artifactRadioKey(ev, "[data-art-view]"));
  });
  document.querySelectorAll("[data-art-tile]").forEach((btn) => {
    btn.addEventListener("click", () => applyArtifactTile(btn.getAttribute("data-art-tile")));
    btn.addEventListener("keydown", (ev) => artifactRadioKey(ev, "[data-art-tile]"));
  });
  document.querySelectorAll("[data-art-tab]").forEach((btn) => {
    btn.addEventListener("click", () => applyArtifactTab(btn.getAttribute("data-art-tab")));
    btn.addEventListener("keydown", artifactTabKey);
  });
  syncArtifactControls();
}

let artifactFocus = null;

function artifactNode(tag, cls, text) {
  const el = document.createElement(tag);
  if (cls) el.className = cls;
  if (text != null) el.textContent = text;
  return el;
}

function artifactPreview(item, contain) {
  const box = artifactNode("div", contain ? "art-preview" : "art-thumb");
  const src = artifactThumbUrl(item);
  if (!src) {
    box.append(artifactNode("span", "art-glyph", artifactGlyph(item)));
    return box;
  }
  const img = document.createElement("img");
  img.loading = "lazy";
  img.decoding = "async";
  img.alt = "";
  img.src = src;
  img.addEventListener("error", () => {
    img.remove();
    box.append(artifactNode("span", "art-glyph", artifactGlyph(item)));
  }, { once: true });
  box.append(img);
  return box;
}

function artifactArchiveButton(item) {
  const archived = artifactIsArchived(item);
  const label = archived ? "Unarchive" : "Archive";
  const btn = artifactNode("button", "art-archive", label);
  btn.type = "button";
  btn.dataset.artifactId = String(item.id);
  btn.setAttribute("aria-label", label + " " + artifactTitle(item));
  btn.onclick = (ev) => {
    if (ev && ev.stopPropagation) ev.stopPropagation();
    setArtifactArchived(item, !archived);
  };
  return btn;
}

function renderArtifactCard(item, tile) {
  const wrap = artifactNode("div", "art-tile");
  wrap.dataset.tile = artifactTile(tile);
  const card = artifactNode("button", "art-card");
  card.type = "button";
  card.dataset.artifactId = String(item.id);
  card.title = artifactTitle(item);
  card.setAttribute("aria-label", "Artifact: " + artifactTitle(item));
  const thumb = artifactPreview(item, false);
  thumb.append(artifactNode("span", "art-badge", String(item.type || "file")));
  const body = artifactNode("div", "art-body");
  const title = artifactNode("div", "art-title", artifactTitle(item));
  title.title = artifactTitle(item);
  const meta = artifactNode("div", "art-meta");
  meta.append(artifactNode("span", "", artifactDate(item.created_at)),
              artifactNode("span", "", artifactSize(item.size)));
  body.append(title, meta);
  card.append(thumb, body);
  card.onclick = () => openArtifact(item);
  wrap.append(card, artifactArchiveButton(item));
  return wrap;
}

function renderArtifactRow(item) {
  const row = artifactNode("div", "art-row");
  row.dataset.artifactId = String(item.id);
  row.append(artifactPreview(item, false));
  const open = artifactNode("button", "art-row-open");
  open.type = "button";
  open.title = artifactTitle(item);
  open.setAttribute("aria-label", "Open artifact: " + artifactTitle(item));
  open.append(
    artifactNode("span", "art-row-title", artifactTitle(item)),
    artifactNode("span", "art-row-meta",
                 [String(item.type || "file"), artifactDate(item.created_at),
                  artifactSize(item.size)].join(" · ")));
  open.onclick = () => openArtifact(item);
  const actions = artifactNode("div", "art-row-actions");
  const href = artifactDownloadUrl(item);
  if (href) {
    const link = artifactNode("a", "art-row-dl", "Download");
    link.href = href;
    link.setAttribute("download", "");
    link.setAttribute("aria-label", "Download " + artifactTitle(item));
    actions.append(link);
  }
  actions.append(artifactArchiveButton(item));
  row.append(open, actions);
  return row;
}

function renderArtifacts() {
  const box = $("#artifacts");
  if (!box) return;
  const st = state.artifacts || {};
  const view = artifactView(st.view);
  const tile = artifactTile(st.tile);
  const rows = Array.isArray(st.items) ? st.items : [];
  const count = $("#artifacts-count");
  if (count) count.textContent = st.total ? String(st.total) : "";
  box.classList.remove("empty");
  box.replaceChildren();
  if (st.error) {
    const wrap = artifactNode("div", "art-library");
    wrap.append(artifactNode("div", "art-empty", "Could not load artifacts (" +
      st.error + ")."));
    const retry = artifactNode("button", "art-retry", "Retry");
    retry.type = "button";
    retry.onclick = () => loadArtifacts({ reset: true });
    wrap.append(retry);
    box.append(wrap);
    return;
  }
  if (!rows.length) {
    if (st.loading) {
      box.append(artifactNode("div", "art-empty", "loading…"));
      return;
    }
    if (artifactTab(st.tab) === "archive") {
      box.append(artifactNode("div", "art-empty", "No archived artifacts."));
      return;
    }
    const empty = artifactNode("div", "art-empty");
    empty.append(document.createTextNode("No artifacts yet — email "));
    empty.append(artifactNode("code", "", "[ARTIFACT] <what you want>"));
    empty.append(document.createTextNode("."));
    box.append(empty);
    return;
  }
  const library = artifactNode("div", "art-library");
  library.dataset.view = view;
  library.dataset.tile = tile;
  const grid = artifactNode("div", view === "list" ? "art-list" : "art-grid");
  rows.forEach((item) => grid.append(
    view === "list" ? renderArtifactRow(item) : renderArtifactCard(item, tile)));
  library.append(grid);
  if (state.artifacts.next) {
    const more = artifactNode("div", "art-more");
    const btn = artifactNode("button", "", state.artifacts.loading ? "Loading…" : "Load more");
    btn.type = "button";
    btn.disabled = state.artifacts.loading;
    btn.onclick = () => loadArtifacts({ reset: false });
    more.append(btn);
    library.append(more);
  }
  box.append(library);
}

async function loadArtifacts(opts) {
  const reset = !opts || opts.reset !== false;
  // A silent load is the poller: it keeps the current page (and its scroll)
  // on screen and only paints when mergeArtifactPage reports a change.
  const silent = Boolean(opts && opts.silent);
  if (state.artifacts.loading) return;
  const cursor = reset ? "" : state.artifacts.next;
  if (!reset && !cursor) return;
  state.artifacts.loading = true;
  state.artifacts.error = "";
  if (reset && !silent) {
    state.artifacts.items = [];
    state.artifacts.next = "";
    state.artifacts.total = 0;
  }
  if (!silent) renderArtifacts();
  let painted = !silent;
  try {
    const query = new URLSearchParams({ limit: String(ARTIFACT_LIMIT) });
    if (cursor) query.set("cursor", cursor);
    if (artifactTab(state.artifacts.tab) === "archive") query.set("archived", "1");
    const raw = await api("/api/artifacts?" + query.toString());
    const data = artifactList(raw);
    state.artifacts.counts = artifactCounts(raw);
    if (reset && silent) {
      painted = mergeArtifactPage(state.artifacts, data);
    } else {
      const seen = new Set(state.artifacts.items.map((row) => row.id));
      data.items.forEach((item) => {
        if (!seen.has(item.id)) { state.artifacts.items.push(item); seen.add(item.id); }
      });
      state.artifacts.next = data.next;
      state.artifacts.total = data.total;
      if (reset) state.artifacts.sig = artifactSignature(data);
    }
  } catch (err) {
    // A failed request is an inline message, never an uncaught rejection. A
    // poll failure leaves the last good page on screen instead of blanking it.
    if (!silent) state.artifacts.error = "request failed";
  }
  state.artifacts.loading = false;
  if (painted) {
    renderArtifacts();
    syncArtifactControls();
    openArtifactFromHash();
  }
}

function openArtifact(item) {
  if (!item) return;
  artifactFocus = document.activeElement;
  const body = $("#art-drawer-body");
  body.replaceChildren();
  const title = artifactNode("h2", "", artifactTitle(item));
  title.id = "art-drawer-title";
  body.append(title, artifactPreview(item, true));
  const facts = artifactNode("dl", "art-facts");
  const fact = (label, value, cls) => {
    facts.append(artifactNode("dt", "", label), artifactNode("dd", cls || "", String(value)));
  };
  fact("Type", String(item.type || "file") + (item.mime ? " · " + item.mime : ""));
  fact("Size", artifactSize(item.size));
  fact("Created", artifactDate(item.created_at));
  if (item.requester) fact("Requester", item.requester);
  if (item.tool) fact("Tool", item.tool);
  if (item.retained_until) fact("Retained until", artifactDate(item.retained_until));
  if (item.sha256) fact("sha256", item.sha256, "art-hash");
  body.append(facts);
  const href = artifactDownloadUrl(item);
  if (href) {
    const link = artifactNode("a", "art-download", "Download");
    link.href = href;
    link.setAttribute("download", "");
    body.append(link);
  }
  $("#art-drawer").classList.add("open");
  const close = $("#art-close");
  if (close) close.focus();
  try {
    history.replaceState(null, "", "#artifacts/" + encodeURIComponent(item.id));
  } catch (e) { /* file:// or blocked history: the drawer still works */ }
}

function closeArtifact() {
  const drawer = $("#art-drawer");
  if (!drawer || !drawer.classList.contains("open")) return;
  drawer.classList.remove("open");
  const body = $("#art-drawer-body");
  if (body) body.replaceChildren();
  if (artifactFocus && artifactFocus.isConnected) artifactFocus.focus();
  artifactFocus = null;
  try {
    history.replaceState(null, "", location.pathname + location.search);
  } catch (e) { /* ignore */ }
}

function artifactIdFromHash() {
  const match = /^#artifacts\/([^/?#]+)$/.exec(location.hash || "");
  if (!match) return "";
  try { return decodeURIComponent(match[1]); } catch (e) { return ""; }
}

// Delivery emails the panel URL #artifacts/<id>, so a deep link opens the drawer
// once the page holding that id has loaded.
function openArtifactFromHash() {
  const id = artifactIdFromHash();
  if (!id) return;
  const item = state.artifacts.items.find((row) => row.id === id);
  if (item) { openArtifact(item); return; }
  // The loaded page cannot resolve every emailed id: say so instead of
  // silently doing nothing when the artifact sits past the current cursor.
  const box = $("#artifacts");
  if (!box || state.artifacts.loading) return;
  const note = artifactNode("div", "art-empty art-hash-miss");
  note.textContent = "Artifact " + id + " is not on this page" +
    (state.artifacts.next ? " — use Load more to find it."
                          : " — it may have been removed or retained.");
  box.prepend(note);
}

function initArtifacts() {
  initArtifactControls();
  const drawer = $("#art-drawer");
  if (!drawer) return;
  const close = $("#art-close");
  if (close) close.onclick = closeArtifact;
  drawer.querySelectorAll("[data-art-close]").forEach((el) => { el.onclick = closeArtifact; });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && drawer.classList.contains("open")) closeArtifact();
  });
}

// History panel: done items, newest first, capped like the inbox. The data is
// the existing read-only GET /api/messages?state=done (full rows, so
// completed_at/updated_at are available); no new endpoint is needed.
// Review rows lead the History panel, clearly above the completions, and are
// never mixed into them: the done list filters on state == "done" only.
function renderReviewSection(box, rows) {
  if (!rows.length) return;
  const head = document.createElement("div");
  head.className = "review-head";
  head.textContent = "Review";
  const hint = document.createElement("span");
  hint.className = "dim";
  hint.textContent = "no reply needed · press Done";
  head.append(hint);
  head.append(reviewClearButton(rows.map((m) => m.id)));
  box.append(head);
  const list = document.createElement("ul");
  list.className = "q-list";
  list.id = "review-list";
  rows.forEach((m) => {
    const li = document.createElement("li");
    li.className = "q-item";
    const title = document.createElement("span");
    title.className = "t";
    title.textContent = m.subject;
    const meta = document.createElement("span");
    meta.className = "q-meta";
    const state = document.createElement("span");
    state.className = "badge user_review";
    state.textContent = "user_review";
    meta.append(state);
    if (m.agent) {
      const agent = document.createElement("span");
      agent.textContent = "→ " + m.agent;
      meta.append(agent);
    }
    if (m.created_at) {
      const when = document.createElement("span");
      stampAgo(when, m.created_at, " ago");
      meta.append(when);
    }
    const duration = historyDurationNode(historyRowSeconds(m));
    if (duration) meta.append(duration);
    if (m.id) meta.append(reviewDoneButton(m.id));
    li.append(title, meta);
    if (m.id) {
      li.setAttribute("data-history-msg", m.id);
      li.onclick = () => openMessage(m.id, { trigger: li });
    }
    list.append(li);
  });
  box.append(list);
}

function historyPrefs() {
  if (!state.history.prefs) state.history.prefs = loadHistoryPrefs();
  return state.history.prefs;
}
// Filters are the single source of truth: every change is stored, the panel
// controls are re-synced and the first page is read again from the server.
function historySetPrefs(patch) {
  state.history.prefs = normalizeHistoryPrefs(Object.assign({}, historyPrefs(), patch));
  saveHistoryPrefs(state.history.prefs);
  historySyncControls();
  loadHistory();
}
function historyReset() {
  state.history.prefs = defaultHistoryPrefs();
  clearHistoryPrefs();
  state.history.rows = [];
  state.history.total = 0;
  state.history.served = 0;
  state.history.projects = null;
  state.history.sig = "";
  historySyncControls();
  loadHistory();
}
// Painting the saved filters back is what makes a reload look untouched. An
// element the reader is typing in keeps its live value.
function historySyncControls() {
  if (!state.history.prefs) return;
  const prefs = historyPrefs();
  const q = $("#history-q");
  if (q && document.activeElement !== q) q.value = prefs.q;
  const range = $("#history-range");
  if (range && range.value !== prefs.range) range.value = prefs.range;
  const agent = $("#history-agent");
  if (agent && agent.value !== prefs.agent) agent.value = prefs.agent;
  const project = $("#history-project");
  if (project && project.value !== prefs.project) project.value = prefs.project;
  const dates = $("#history-dates");
  if (dates) dates.hidden = prefs.range !== "custom";
  const from = $("#history-from");
  if (from && document.activeElement !== from) from.value = prefs.from;
  const to = $("#history-to");
  if (to && document.activeElement !== to) to.value = prefs.to;
}
// The agent dropdown is fed by the server's facet of the current scope. It is
// rebuilt only when the option set changed, so an open dropdown stays open.
function historyFillAgents(agents) {
  const select = $("#history-agent");
  if (!select) return;
  const known = (Array.isArray(agents) ? agents : [])
    .map((name) => String(name || "")).filter(Boolean);
  const current = select.value || "";
  if (current && !known.includes(current)) known.push(current);
  const options = select.options || [];
  const same = options.length === known.length + 1 &&
    known.every((name, index) => options[index + 1] && options[index + 1].value === name);
  if (same) return;
  while (options.length > 1) select.remove(options.length - 1);
  known.forEach((name) => {
    const option = document.createElement("option");
    option.value = name;
    option.textContent = name;
    select.append(option);
  });
  select.value = current;
}
// The project dropdown is fed by the server's project facet for the current
// scope, so a project with no rows on this page is still offered. The active
// choice stays listed even when the scope has no rows for it. It is rebuilt
// only when the option set changed, so an open dropdown stays open.
function historyFillProjects(facet, rows) {
  const select = $("#history-project");
  if (!select) return;
  const known = historyProjectOptions(facet, rows);
  const prefs = historyPrefs();
  const current = String(prefs.project || select.value || "").trim();
  if (current && !known.some((name) => name.toLowerCase() === current.toLowerCase())) {
    known.push(current);
  }
  const chosen = known.find((name) => name.toLowerCase() === current.toLowerCase()) || current;
  const options = select.options || [];
  const same = options.length === known.length + 1 &&
    known.every((name, index) => options[index + 1] && options[index + 1].value === name);
  if (same) {
    select.value = chosen;
    return;
  }
  while (options.length > 1) select.remove(options.length - 1);
  known.forEach((name) => {
    const option = document.createElement("option");
    option.value = name;
    option.textContent = name;
    select.append(option);
  });
  select.value = chosen;
}
function historyNote(text, bad) {
  const el = $("#history-status");
  if (!el) return;
  el.textContent = text || "";
  el.classList.toggle("bad", Boolean(bad));
}
function historyFiltered() {
  const prefs = historyPrefs();
  return Boolean(prefs.q || prefs.agent || prefs.project || prefs.range !== "all" ||
                 prefs.from || prefs.to);
}
function historyDurationNode(seconds) {
  const text = historyDurationText(seconds);
  if (!text) return null;
  const el = document.createElement("span");
  el.className = "q-duration";
  el.textContent = text;
  el.title = "Total run time";
  return el;
}
// The row payload may not carry timing yet; the panel remembers what the
// message read resolved for each message id and reuses it across repaints.
function historyTimingCache() {
  if (!state.history.timing) state.history.timing = {};
  return state.history.timing;
}
function historyRowSeconds(m) {
  const known = historyRunSeconds(m);
  if (known != null) return known;
  const id = historyId(m);
  if (!id) return null;
  const cache = state.history && state.history.timing;
  if (!cache || !Object.prototype.hasOwnProperty.call(cache, id)) return null;
  return cache[id];
}
const HISTORY_TIMING_CONCURRENCY = 4;
const historyTimingPending = new Set();
const historyTimingQueue = [];
let historyTimingActive = 0;
// Older history rows carry only the message id, so the panel fills the runtime
// from the same message read the Result panel uses: bounded concurrency, one
// read per message, and a miss stays hidden instead of retrying on repaint.
function historyFetchTimings(rows) {
  const cache = historyTimingCache();
  (Array.isArray(rows) ? rows : []).forEach((m) => {
    const id = historyId(m);
    if (!id) return;
    if (historyRunSeconds(m) != null) return;
    if (Object.prototype.hasOwnProperty.call(cache, id)) return;
    if (historyTimingPending.has(id)) return;
    historyTimingPending.add(id);
    historyTimingQueue.push({ messageId: id, runId: historyRunId(m) });
  });
  historyPumpTimings();
}
function historyPumpTimings() {
  while (historyTimingActive < HISTORY_TIMING_CONCURRENCY && historyTimingQueue.length) {
    const job = historyTimingQueue.shift();
    historyTimingActive += 1;
    api("/api/messages/" + encodeURIComponent(job.messageId))
      .then((data) => {
        historyTimingCache()[job.messageId] =
          historyRunSeconds({ run_id: job.runId, runs: data && data.runs });
        historyApplyTiming(job.messageId);
      })
      .catch(() => {
        historyTimingCache()[job.messageId] = null;
      })
      .finally(() => {
        historyTimingPending.delete(job.messageId);
        historyTimingActive -= 1;
        historyPumpTimings();
      });
  }
}
function historyApplyTiming(messageId) {
  const box = $("#history-rows");
  if (!box || typeof box.querySelectorAll !== "function") return;
  const seconds = historyTimingCache()[messageId];
  if (seconds == null) return;
  box.querySelectorAll("li[data-history-msg]").forEach((li) => {
    if (li.getAttribute("data-history-msg") !== messageId) return;
    const meta = li.querySelector(".q-meta");
    if (!meta || meta.querySelector(".q-duration")) return;
    const node = historyDurationNode(seconds);
    if (!node) return;
    const ref = meta.querySelector(".q-id") || meta.querySelector(".q-run") ||
                meta.querySelector(".q-done");
    if (ref) meta.insertBefore(node, ref);
    else meta.append(node);
  });
}
function historyRow(m) {
  const li = document.createElement("li");
  li.className = "q-item";
  const label = historyLabel(m);
  const id = historyId(m);
  const title = document.createElement("span");
  title.className = "t";
  title.textContent = label;
  const meta = document.createElement("span");
  meta.className = "q-meta";
  const state = document.createElement("span");
  state.className = "badge done";
  state.textContent = m.state || "done";
  const agent = document.createElement("span");
  agent.textContent = "→ " + (m.recipient || "?");
  meta.append(state, agent);
  // Untagged work is the default today, so the chip is only there when the row
  // names a project; the project filter reads the same field.
  const project = historyProject(m);
  if (project) {
    const proj = document.createElement("span");
    proj.textContent = project;
    meta.append(proj);
  }
  const when = document.createElement("span");
  const historyStamp = historyWhen(m);
  if (historyStamp) stampAgo(when, historyStamp, " ago");
  else when.textContent = "unknown time";
  meta.append(when);
  const duration = historyDurationNode(historyRowSeconds(m));
  if (duration) meta.append(duration);
  if (id) {
    const ref = document.createElement("span");
    ref.className = "q-id";
    ref.textContent = id;
    meta.append(ref);
    li.title = label + " · " + id;
    li.setAttribute("data-history-msg", id);
  }
  const runId = historyRunId(m);
  if (runId) {
    const run = document.createElement("button");
    run.type = "button";
    run.className = "q-run";
    run.textContent = "run";
    run.title = "Open " + runId;
    run.setAttribute("data-run-id", runId);
    run.onclick = (ev) => {
      if (ev && typeof ev.stopPropagation === "function") ev.stopPropagation();
      openRun(runId, { trigger: run });
    };
    meta.append(run);
  }
  li.append(title, meta);
  li.onclick = () => openMessage(m.id, { trigger: li });
  return li;
}

// Review rows come from the queue payload, the done rows from the history
// read. Either read can land first, so the review block repaints on its own
// whenever the queue payload changes instead of waiting for the next history
// repaint: a page whose history read resolved first used to show no reviews
// at all (the silent poll skips an unchanged page) until a full reload.
function historyReviewNode(rows) {
  const wrap = document.createElement("div");
  wrap.id = "history-review";
  wrap.className = "history-review";
  wrap.setAttribute("data-sig", rows.map((m) => m.id).join(","));
  renderReviewSection(wrap, rows);
  return wrap;
}
function historyPaintReviews() {
  const box = $("#history-rows") || $("#history");
  if (!box || typeof box.querySelector !== "function") return;
  const rows = reviewRows(state.queueRaw);
  const sig = rows.map((m) => m.id).join(",");
  const shown = box.querySelector("#history-review");
  if (shown && shown.getAttribute("data-sig") === sig) return;
  if (shown) shown.remove();
  if (!rows.length) return;
  // Review rows lead the panel, above every completed row.
  box.insertBefore(historyReviewNode(rows), box.firstChild || null);
  historyFetchTimings(rows);
}

// Painting is separate from reading, so the queue payload can repaint the
// review rows without another history read; the project filter itself is
// applied by the server and read again on change.
function historyPaint() {
  const box = $("#history");
  if (!box) return;
  box.classList.remove("empty");
  const rowsBox = $("#history-rows") || box;
  const history = state.history;
  // The server narrowed the page; the client guard keeps a mismatched row out.
  const prefs = historyPrefs();
  const shownRows = historyProjectRows(history.rows, prefs.project);
  rowsBox.replaceChildren();
  historyPaintReviews();
  if (!shownRows.length) {
    const empty = document.createElement("div");
    empty.className = "empty";
    empty.textContent = historyFiltered()
      ? "no completed items match these filters" : "no completed items yet";
    rowsBox.append(empty);
  } else {
    const list = document.createElement("ul");
    list.className = "q-list";
    list.id = "history-list";
    shownRows.forEach((m) => list.append(historyRow(m)));
    rowsBox.append(list);
    historyFetchTimings(shownRows);
  }
  if (history.served < history.total) {
    const more = document.createElement("button");
    more.type = "button";
    more.id = "history-more";
    more.className = "history-more";
    more.textContent = "Show more";
    more.title = "Load the next " + HISTORY_CAP + " completed items";
    more.onclick = () => loadHistory({ append: true });
    rowsBox.append(more);
  }
  historyNote(historyCount(shownRows.length, history.total));
}

function renderHistory(raw, append) {
  const box = $("#history");
  if (!box) return;
  box.classList.remove("empty");
  const history = state.history;
  // Defensive: even a mixed answer can never leak review rows into done. The
  // server already filtered and ordered the page; no cap re-applies here.
  const page = historyItems(raw && Array.isArray(raw.messages) ? raw.messages : [], 0);
  history.rows = append ? historyMerge(history.rows, page, 0) : page.slice();
  history.total = raw && raw.total != null
    ? Math.max(0, Number(raw.total) || 0) : history.rows.length;
  history.served = Math.max(0, Number(raw && raw.offset) || 0) + page.length;
  history.sig = history.rows.map(historyId).join(",") + "|" + history.total;
  if (raw && Array.isArray(raw.projects)) history.projects = raw.projects;
  historyFillProjects(history.projects, history.rows);
  historyPaint();
}

// A silent read is the poll: it re-reads every row already on screen and only
// repaints when the ids or the total changed, so paging and scroll survive.
// One server read is capped at HISTORY_PAGE_MAX, so a view paged deeper is
// refetched page by page instead of silently shrinking back to the cap.
async function loadHistory(opts) {
  const append = Boolean(opts && opts.append);
  const silent = Boolean(opts && opts.silent);
  const history = state.history;
  if (history.loading) {
    // A filter change during a poll must not be dropped; the in-flight read
    // runs this newest request as soon as it finishes.
    if (!silent) history.pending = opts || {};
    return;
  }
  history.loading = true;
  if (!silent) historyNote(append ? "loading more…" : "loading…");
  const before = history.sig;
  try {
    if (append) {
      const raw = await api(historyQuery(historyPrefs(), history.served, HISTORY_CAP));
      renderHistory(raw, true);
      historySyncControls();
      return;
    }
    const target = silent ? Math.max(HISTORY_CAP, history.served) : HISTORY_CAP;
    let collected = [];
    let raw = null;
    let offset = 0;
    do {
      const limit = Math.min(HISTORY_PAGE_MAX, target - offset);
      raw = await api(historyQuery(historyPrefs(), offset, limit) +
                      (offset ? "" : "&facets=1&by=project"));
      if (offset === 0 && raw && Array.isArray(raw.agents)) historyFillAgents(raw.agents);
      const page = raw && Array.isArray(raw.messages) ? raw.messages : [];
      collected = collected.concat(page);
      if (!page.length) break;
      offset += page.length;
      if (raw.total != null && offset >= Number(raw.total)) break;
    } while (silent && offset < target);
    const total = raw && raw.total != null
      ? Math.max(0, Number(raw.total) || 0) : collected.length;
    const sig = collected.map(historyId).join(",") + "|" + total;
    if (silent && sig === before) {
      historyNote(historyCount(historyProjectRows(history.rows, historyPrefs().project).length,
                               history.total));
      return;
    }
    renderHistory({ messages: collected, total, offset: 0,
                    projects: raw && Array.isArray(raw.projects)
                      ? raw.projects : null }, false);
    historySyncControls();
  } catch (err) {
    history.error = String((err && err.message) || err || "unknown error");
    if (append) {
      historyNote("could not load more: " + history.error, true);
      return;
    }
    const rowsBox = $("#history-rows") || $("#history");
    if (rowsBox && !silent) {
      rowsBox.replaceChildren();
      const empty = document.createElement("div");
      empty.className = "empty";
      empty.textContent = "history unavailable";
      rowsBox.append(empty);
    }
    historyNote("history unavailable", true);
  } finally {
    history.loading = false;
    const pending = history.pending;
    history.pending = null;
    if (pending) loadHistory(pending);
  }
}

// Saved filters are restored before the first history read, so a reload shows
// the same page; Reset is the only control that clears the stored key. Typing
// is debounced, Enter applies at once, and a date change implies "custom".
let historySearchTimer = 0;
function initHistory() {
  state.history.prefs = loadHistoryPrefs();
  historySyncControls();
  const q = $("#history-q");
  if (q) {
    q.addEventListener("input", () => {
      clearTimeout(historySearchTimer);
      historySearchTimer = setTimeout(() => historySetPrefs({ q: q.value }), 250);
    });
    q.addEventListener("keydown", (ev) => {
      if (ev.key !== "Enter") return;
      ev.preventDefault();
      clearTimeout(historySearchTimer);
      historySetPrefs({ q: q.value });
    });
  }
  const range = $("#history-range");
  if (range) range.addEventListener("change", () => historySetPrefs({ range: range.value }));
  const agent = $("#history-agent");
  if (agent) agent.addEventListener("change", () => historySetPrefs({ agent: agent.value }));
  const project = $("#history-project");
  if (project) {
    project.addEventListener("change",
      () => historySetPrefs({ project: project.value }));
  }
  const from = $("#history-from");
  if (from) from.addEventListener("change",
    () => historySetPrefs({ from: from.value, range: "custom" }));
  const to = $("#history-to");
  if (to) to.addEventListener("change", () => historySetPrefs({ to: to.value, range: "custom" }));
  const reset = $("#history-reset");
  if (reset) reset.addEventListener("click", historyReset);
}

// A 401 before the first successful render leaves the panels on "loading…".
// Replace the inbox placeholder with the actual reason and the escape hatch;
// a stale good render is never wiped by a later 401.
function markUnauthenticated() {
  if (state.overview) return;
  const list = $("#messages");
  if (!list) return;
  list.innerHTML = "";
  const empty = document.createElement("div");
  empty.className = "empty";
  empty.textContent = "not authorized — open the panel with ?token=…";
  list.appendChild(empty);
}

// Replace a panel's static "loading…" placeholder with the failure reason.
// Only the placeholder is replaced: a panel that already holds data keeps it.
function panelFailure(id, err, message) {
  const box = $("#" + id);
  // Only replace a real placeholder: a panel that already holds data (or a
  // minimal test double without querySelector) keeps what it has.
  if (!box || (typeof box.querySelector === "function" && !box.querySelector(".empty"))) return;
  const empty = document.createElement("div");
  empty.className = "empty";
  empty.textContent = message || ("could not load: " + String((err && err.message) || err || "unknown error"));
  box.innerHTML = "";
  box.appendChild(empty);
}

async function loadOverview() {
  try {
    state.overview = await api("/api/overview");
    // Refresh only: the watched run never changes here, but its task subject
    // follows the matching active overview row.
    syncFollowSubject(state.overview);
    // A narrowed status filter reads its own rows before the paint, so the
    // chip total and the list describe the same set.
    await loadInboxRows();
    renderOverview();
    renderOutbox();
    refreshMobileShell();
  } catch (err) {
    const h = $("#health");
    const unauthenticated = Boolean(err && err.status === 401);
    h.textContent = unauthenticated ? "token required" : "disconnected";
    h.className = "pill bad";
    if (unauthenticated) markUnauthenticated();
    // A failed first load must name the reason in its own panel; a permanent
    // "loading…" reads as a hang and hides the real error.
    if (!state.overview) {
      panelFailure("agents", err);
      panelFailure("messages", err,
        unauthenticated ? "not authorized — open the panel with ?token=…" : "");
    }
  }
  // Independent of /api/overview: the queue panel is useful on its own.
  loadOutboxAcks();
  loadQueue();
  loadBacklog();
  // A poll refreshes what is already on screen and never resets a paged view.
  loadHistory({ silent: Boolean(state.history && state.history.rows.length) });
  loadMetrics();
}

// ---- metrics panel -------------------------------------------------------
// One read of /api/metrics per minute (and on window/tab changes); the chart,
// tables and tiles are built with DOM nodes so payload strings are never
// interpreted as markup. Ops's per-task block is optional and only rendered
// when present.
function metricsBlock(title) {
  const wrap = document.createElement("section");
  wrap.className = "m-block";
  const head = document.createElement("h3");
  head.textContent = title;
  wrap.appendChild(head);
  return wrap;
}
function metricsText(tag, className, text) {
  const el = document.createElement(tag);
  if (className) el.className = className;
  if (text != null) el.textContent = text;
  return el;
}
function metricsBar(row) {
  const bar = metricsText("div", "m-bar");
  bar.setAttribute("aria-hidden", "true");
  const total = Math.max(1, row.total);
  [["cache", row.cacheRead], ["in", row.cacheMiss], ["out", row.output]].forEach(([cls, value]) => {
    if (!value) return;
    const part = document.createElement("span");
    part.className = cls;
    part.style.width = (value / total * 100).toFixed(1) + "%";
    part.title = formatTokens(value);
    bar.appendChild(part);
  });
  return bar;
}
function renderMetricsTiles(vm) {
  const wrap = document.createElement("div");
  wrap.className = "m-tiles";
  const tile = (value, label, sub) => {
    const el = metricsText("div", "m-tile");
    el.appendChild(metricsText("div", "m-val", value));
    el.appendChild(metricsText("div", "m-label", label));
    if (sub) el.appendChild(metricsText("div", "m-sub", sub));
    return el;
  };
  const statuses = Object.keys(vm.byStatus)
    .map((key) => key + " " + metricsNumber(vm.byStatus[key])).join(" · ");
  wrap.appendChild(tile(formatTokens(vm.tokens.total), "Total tokens",
    formatTokens(vm.tokens.cacheMiss) + " in (miss) + " +
    formatTokens(vm.tokens.cacheRead) + " cache hit + " +
    formatTokens(vm.tokens.output) + " out"));
  wrap.appendChild(tile(vm.cacheShare + "%", "Cache-read share",
    formatTokens(vm.tokens.cacheRead) + " cached"));
  if (vm.cost) {
    wrap.appendChild(tile(formatUsd(vm.cost.estUsd), "Est. cost",
      vm.cost.basis + " basis · off-peak " + formatUsd(vm.cost.offPeak) +
      " · peak " + formatUsd(vm.cost.peak)));
  }
  wrap.appendChild(tile(String(vm.runs), "Runs", statuses || "no runs in window"));
  wrap.appendChild(tile(String(vm.failures.entries.length), "Failure classes",
    vm.failures.total ? vm.failures.total + " failed runs" : "no failed runs"));
  if (vm.duration && vm.duration.timed) {
    wrap.appendChild(tile(formatDuration(vm.duration.p50), "Median run",
      "p90 " + formatDuration(vm.duration.p90) +
      (vm.duration.runs ? " · " + vm.duration.runs + " timed runs" : "")));
  }
  return wrap;
}
const METRICS_SVG = "http://www.w3.org/2000/svg";
function renderMetricsChart(vm) {
  const spec = metricsBucketSpec(vm.days);
  const buckets = Array.isArray(vm.chart) ? vm.chart : [];
  const { max, slot, bars } = metricsChartBars(buckets, 600, 130);
  const wrap = metricsBlock(metricsChartTitle(vm.days));
  const box = metricsText("div", "m-chart");
  const body = metricsText("div", "m-chart-body");
  // Magnitude gutter: HTML labels, because preserveAspectRatio=none would
  // stretch any SVG text horizontally.
  const yaxis = metricsText("div", "m-yaxis");
  yaxis.setAttribute("aria-hidden", "true");
  metricsChartYTicks(max).forEach((tick) => {
    const label = metricsText("span", tick.place, tick.label);
    label.style.top = ((1 - tick.frac) * 100).toFixed(2) + "%";
    yaxis.appendChild(label);
  });
  const plot = metricsText("div", "m-chart-plot");
  const svg = document.createElementNS(METRICS_SVG, "svg");
  svg.setAttribute("viewBox", "0 0 600 130");
  // Bars are rectangles, so stretching the box vertically is safe and keeps
  // one bar per bucket at any panel width.
  svg.setAttribute("preserveAspectRatio", "none");
  svg.setAttribute("role", "img");
  const peak = metricsChartPeak(buckets);
  // Daily bars print calendar dates, so the copy must not claim an MBT axis
  // for them; intraday buckets are instants and keep the zone label.
  const zone = spec.axis === "day" ? "" : " (" + METRICS_TZ_LABEL + ")";
  svg.setAttribute("aria-label", metricsChartTitle(vm.days) + ": " + buckets.length +
    (buckets.length === 1 ? " bucket" : " buckets") + ", peak " + formatTokens(peak) +
    " tokens per " + spec.unit +
    (spec.axis === "day" ? "." : ", times " + METRICS_TZ_LABEL + "."));
  const title = document.createElementNS(METRICS_SVG, "title");
  title.textContent = metricsChartTitle(vm.days) + zone;
  svg.appendChild(title);
  [0, 0.5, 1].forEach((frac) => {
    const grid = document.createElementNS(METRICS_SVG, "line");
    grid.setAttribute("class", "grid");
    grid.setAttribute("x1", "0"); grid.setAttribute("x2", "600");
    const y = String(Math.round(130 - frac * 129));
    grid.setAttribute("y1", y); grid.setAttribute("y2", y);
    svg.appendChild(grid);
  });
  if (max) {
    bars.forEach((bar) => {
      bar.segments.forEach((seg) => {
        if (seg.height <= 0) return;
        const rect = document.createElementNS(METRICS_SVG, "rect");
        rect.setAttribute("class", "bar bar-" + seg.key);
        rect.setAttribute("x", seg.x.toFixed(2));
        rect.setAttribute("y", seg.y.toFixed(2));
        rect.setAttribute("width", seg.width.toFixed(2));
        rect.setAttribute("height", seg.height.toFixed(2));
        svg.appendChild(rect);
      });
    });
  }
  plot.appendChild(svg);
  // Transparent hit targets make each bucket hoverable and keyboard
  // focusable; the tooltip is HTML so it can use the panel's number format.
  if (max) {
    const hits = metricsText("div", "m-hits");
    hits.style.gridTemplateColumns = "repeat(" + Math.max(1, buckets.length) +
      ", minmax(0, 1fr))";
    const tip = metricsText("div", "m-tip");
    tip.hidden = true;
    tip.setAttribute("role", "tooltip");
    tip.setAttribute("aria-hidden", "true");
    const tipWhen = metricsText("div", "m-tip-when");
    const tipTotal = metricsText("div", "m-tip-total");
    const tipRows = metricsText("div", "");
    const tipCost = metricsText("div", "m-tip-cost");
    tipCost.hidden = true;
    tip.appendChild(tipWhen);
    tip.appendChild(tipTotal);
    tip.appendChild(tipRows);
    tip.appendChild(tipCost);
    const hide = () => { tip.hidden = true; };
    const show = (bar) => {
      const info = metricsBarTooltip(bar, spec.axis);
      if (!info) { hide(); return; }
      tipWhen.textContent = info.when;
      tipTotal.textContent = info.totalText;
      tipRows.textContent = "";
      info.segments.forEach((seg) => {
        const row = metricsText("div", "m-tip-row");
        row.appendChild(metricsText("span", "", seg.label));
        row.appendChild(metricsText("span", "", seg.text));
        tipRows.appendChild(row);
      });
      tipCost.textContent = info.costText || "";
      tipCost.hidden = !info.costText;
      tip.className = "m-tip " + metricsTooltipAnchor(bar.index, buckets.length);
      tip.hidden = false;
    };
    bars.forEach((bar) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "m-hit";
      const when = metricsBarWhen(bar, spec.axis);
      btn.setAttribute("aria-label",
        metricsTooltipAria(metricsBarTooltip(bar, spec.axis), when));
      btn.addEventListener("mouseenter", () => show(bar));
      btn.addEventListener("mouseleave", () => {
        if (document.activeElement !== btn) hide();
      });
      btn.addEventListener("focus", () => show(bar));
      btn.addEventListener("blur", hide);
      hits.appendChild(btn);
    });
    plot.appendChild(hits);
    plot.appendChild(tip);
  }
  const axis = metricsText("div", "m-xaxis");
  axis.style.gridTemplateColumns = "repeat(" + Math.max(1, buckets.length) +
    ", minmax(0, 1fr))";
  metricsChartTicks(buckets, spec.axis).forEach((label) => {
    axis.appendChild(metricsText("span", "", label));
  });
  axis.setAttribute("aria-hidden", "true");
  plot.appendChild(axis);
  body.appendChild(yaxis);
  body.appendChild(plot);
  box.appendChild(body);
  const legend = metricsText("div", "m-legend");
  [["cache", "Input (cache hit)"], ["input", "Input (cache miss)"],
   ["output", "Output"]].forEach(([cls, label]) => {
    const item = metricsText("span", "");
    item.appendChild(metricsText("span", "sw " + cls));
    item.appendChild(document.createTextNode(label));
    legend.appendChild(item);
  });
  box.appendChild(legend);
  box.appendChild(metricsText("div", "m-chart-note",
    "Each bar is one " + spec.unit + " · peak " + formatTokens(peak) +
    (spec.axis === "day" ? "" : " · " + METRICS_TZ_LABEL) +
    (vm.cost ? " · est. " + formatUsd(vm.cost.estUsd) + " total" : "")));
  wrap.appendChild(box);
  return wrap;
}

function metricsSortHeader(label, key, current, onSort) {
  const th = document.createElement("th");
  th.scope = "col";
  th.setAttribute("aria-sort", current.key === key
    ? (current.dir < 0 ? "descending" : "ascending") : "none");
  const btn = metricsText("button", "m-sort", label);
  btn.type = "button";
  btn.onclick = () => onSort(key);
  th.appendChild(btn);
  return th;
}
function renderMetricsAgents(vm) {
  const wrap = metricsBlock("By agent");
  const sort = state.metrics.sort;
  const tableWrap = metricsText("div", "m-table-wrap");
  const table = document.createElement("table");
  table.className = "m-table";
  const caption = metricsText("caption", "dim", "Token split by agent; select a column to sort");
  table.appendChild(caption);
  const onSort = (key) => {
    sort.dir = sort.key === key ? -sort.dir : -1;
    sort.key = key;
    if (state.metrics.raw) renderMetrics(state.metrics.raw);
  };
  const thead = document.createElement("thead");
  const headRow = document.createElement("tr");
  [["Agent", "name"], ["Runs", "runs"], ["Input (miss)", "cacheMiss"],
   ["Input (hit)", "cacheRead"], ["Output", "output"], ["Total", "total"]].forEach(([label, key]) => {
    headRow.appendChild(metricsSortHeader(label, key, sort, onSort));
  });
  const durationHead = document.createElement("th");
  durationHead.scope = "col";
  durationHead.textContent = "p50";
  headRow.appendChild(durationHead);
  thead.appendChild(headRow);
  table.appendChild(thead);
  const body = document.createElement("tbody");
  metricsSortRows(vm.agents, sort.key, sort.dir).forEach((row) => {
    const tr = document.createElement("tr");
    const nameCell = document.createElement("td");
    nameCell.appendChild(metricsText("div", "m-name", row.name));
    const breakdown = metricsText("div", "m-breakdown");
    breakdown.appendChild(metricsBar(row));
    nameCell.appendChild(breakdown);
    tr.appendChild(nameCell);
    [row.runs, formatTokens(row.cacheMiss), formatTokens(row.cacheRead),
     formatTokens(row.output), formatTokens(row.total)].forEach((value) => {
      tr.appendChild(metricsText("td", "", String(value)));
    });
    tr.appendChild(metricsText("td", "dim",
      row.duration && row.duration.timed ? formatDuration(row.duration.p50) : "—"));
    body.appendChild(tr);
  });
  table.appendChild(body);
  tableWrap.appendChild(table);
  wrap.appendChild(tableWrap);
  return wrap;
}
function renderMetricsProjects(vm) {
  const wrap = metricsBlock("By project");
  const tableWrap = metricsText("div", "m-table-wrap");
  const table = document.createElement("table");
  table.className = "m-table";
  const hasUsd = vm.projects.some((row) => row.estUsd != null);
  table.appendChild(metricsText("caption", "dim",
    "Tokens, tasks, est. cost and wall-clock run duration per project" +
    (hasUsd && vm.cost ? " · est. " + formatUsd(vm.cost.estUsd) + " total" : "")));
  const thead = document.createElement("thead");
  const headRow = document.createElement("tr");
  ["Project", "Runs", "Input (miss)", "Input (hit)", "Output", "Total",
   "Est. cost", "p50", "p90"]
    .forEach((label) => {
    const th = document.createElement("th");
    th.scope = "col";
    th.textContent = label;
    headRow.appendChild(th);
  });
  thead.appendChild(headRow);
  table.appendChild(thead);
  const body = document.createElement("tbody");
  vm.projects.slice()
    .sort((a, b) => b.total - a.total || a.name.localeCompare(b.name))
    .forEach((row) => {
      const tr = document.createElement("tr");
      const nameCell = document.createElement("td");
      nameCell.appendChild(metricsText("div", "m-name", row.name));
      const meta = row.tasks + (row.tasks === 1 ? " task" : " tasks") +
        " · " + row.completed + " done" +
        (row.failed ? " · " + row.failed + " failed" : "");
      nameCell.appendChild(metricsText("div", "dim", meta));
      tr.appendChild(nameCell);
      [String(row.runs), formatTokens(row.cacheMiss), formatTokens(row.cacheRead),
       formatTokens(row.output), formatTokens(row.total)].forEach((value) => {
        tr.appendChild(metricsText("td", "", value));
      });
      const usd = row.estUsd == null ? "—" : formatUsd(row.estUsd);
      tr.appendChild(metricsText("td", row.estUsd == null ? "dim" : "", usd));
      const p50 = row.duration && row.duration.timed ? formatDuration(row.duration.p50) : "—";
      const p90 = row.duration && row.duration.timed ? formatDuration(row.duration.p90) : "—";
      tr.appendChild(metricsText("td", "dim", p50));
      tr.appendChild(metricsText("td", "dim", p90));
      body.appendChild(tr);
    });
  table.appendChild(body);
  tableWrap.appendChild(table);
  wrap.appendChild(tableWrap);
  return wrap;
}
function renderMetricsList(title, rows, labelOf, metaOf, note) {
  const wrap = metricsBlock(title);
  const list = metricsText("div", "m-list");
  if (note) list.appendChild(metricsText("div", "dim", note));
  rows.forEach((row) => {
    const item = metricsText("div", "m-row");
    item.appendChild(metricsText("div", "m-name", labelOf(row)));
    item.appendChild(metricsText("div", "dim", metaOf(row)));
    const breakdown = metricsText("div", "m-breakdown");
    breakdown.style.gridColumn = "1 / -1";
    breakdown.appendChild(metricsBar(row));
    breakdown.appendChild(metricsText("span", "dim",
      formatTokens(row.total) + " tokens"));
    item.appendChild(breakdown);
    list.appendChild(item);
  });
  wrap.appendChild(list);
  return wrap;
}
function renderMetricsFailures(vm) {
  const wrap = metricsBlock("Runs and failures");
  const list = metricsText("div", "m-list");
  const statuses = Object.keys(vm.byStatus)
    .map((key) => key + " " + metricsNumber(vm.byStatus[key]));
  list.appendChild(metricsText("div", "dim",
    statuses.length ? "Runs: " + statuses.join(" · ") : "No runs in window."));
  if (vm.failures.entries.length) {
    vm.failures.entries.forEach(([name, count]) => {
      const row = metricsText("div", "m-row");
      row.appendChild(metricsText("span", "m-name", name));
      row.appendChild(metricsText("span", "dim", count + (count === 1 ? " run" : " runs")));
      list.appendChild(row);
    });
  } else {
    list.appendChild(metricsText("div", "dim", "No failed runs."));
  }
  wrap.appendChild(list);
  return wrap;
}
function renderMetrics(raw) {
  const box = $("#metrics");
  if (!box) return;
  const vm = metricsViewModel(raw);
  state.metrics.raw = raw;
  box.classList.remove("empty");
  box.innerHTML = "";
  syncMetricsWindow(vm.days);
  if (vm.empty) {
    const empty = metricsText("div", "empty",
      "No token usage recorded in the last " + metricsDaysLabel(vm.days) + ".");
    empty.id = "metrics-empty";
    empty.setAttribute("role", "status");
    box.appendChild(empty);
    return;
  }
  box.appendChild(renderMetricsTiles(vm));
  if (vm.chart.length) box.appendChild(renderMetricsChart(vm));
  if (vm.segments) box.appendChild(renderMetricsSegments(vm.segments));
  if (vm.agents.length) box.appendChild(renderMetricsAgents(vm));
  if (vm.projects.length) box.appendChild(renderMetricsProjects(vm));
  if (vm.models.length) {
    box.appendChild(renderMetricsList("By model", vm.models,
      (row) => row.model + (row.tier ? " · " + row.tier : ""),
      (row) => row.runs + (row.runs === 1 ? " run" : " runs")));
  }
  if (vm.tasks.length) {
    box.appendChild(renderMetricsList("By task", vm.tasks,
      (row) => row.name,
      (row) => {
        const bits = [];
        if (row.project) bits.push(row.project);
        if (row.agent) bits.push(row.agent);
        bits.push(row.runs + (row.runs === 1 ? " run" : " runs"));
        if (row.failed) bits.push(row.failed + " failed");
        const duration = metricsDurationMeta(row.duration);
        if (duration) bits.push(duration);
        return bits.join(" · ");
      },
      vm.tasksTotal > vm.tasks.length
        ? "Top " + vm.tasks.length + " of " + vm.tasksTotal +
          " tasks by input+output tokens" : ""));
  }
  box.appendChild(renderMetricsFailures(vm));
}
function renderMetricsUnavailable(reason) {
  const box = $("#metrics");
  if (!box) return;
  box.innerHTML = "";
  const note = metricsText("div", "empty", "Metrics unavailable" +
    (reason ? " (" + reason + ")" : "") + ".");
  note.id = "metrics-empty";
  note.setAttribute("role", "status");
  box.appendChild(note);
}
function syncMetricsWindow(days) {
  const group = $("#metrics-window");
  const current = metricsDays(days);
  if (group) {
    group.querySelectorAll("button[data-days]").forEach((btn) => {
      const on = metricsDays(btn.dataset.days) === current;
      btn.classList.toggle("on", on);
      btn.setAttribute("aria-pressed", on ? "true" : "false");
    });
  }
  const label = $("#metrics-window-label");
  if (label) label.textContent = "last " + metricsDaysLabel(current);
}
function initMetricsWindow() {
  const group = $("#metrics-window");
  if (!group) return;
  state.metrics.days = metricsDays(new URLSearchParams(location.search).get("days"));
  syncMetricsWindow(state.metrics.days);
  group.querySelectorAll("button[data-days]").forEach((btn) => {
    btn.onclick = () => {
      state.metrics.days = metricsDays(btn.dataset.days);
      state.metrics.raw = null;
      state.metrics.at = 0;
      syncMetricsWindow(state.metrics.days);
      try {
        const next = new URL(location.href);
        next.searchParams.set("days", String(state.metrics.days));
        history.replaceState(null, "", next.pathname + next.search + next.hash);
      } catch (e) { /* opaque origin: the window still changes in-session */ }
      loadMetrics({ force: true });
    };
  });
}
async function loadMetrics(opts) {
  const force = opts === true || Boolean(opts && opts.force);
  const metrics = state.metrics;
  if (metrics.loading) return;
  if (!force && metrics.raw && Date.now() - metrics.at < 60000) return;
  metrics.loading = true;
  try {
    const raw = await api("/api/metrics?days=" + metrics.days);
    metrics.raw = raw;
    metrics.at = Date.now();
    metrics.error = "";
    renderMetrics(raw);
  } catch (err) {
    metrics.error = err && err.message ? String(err.message) : "unavailable";
    renderMetricsUnavailable(metrics.error);
  } finally {
    metrics.loading = false;
  }
}

