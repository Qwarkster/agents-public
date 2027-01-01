// ---- Routines: human-readable view of agent schedules -------------------
// Read-only: one card per schedule/routine from GET /api/routines, which
// combines the committed specs with live scheduler state so the client never
// parses cron or reads the runtime DB. Cards are grouped so disabled or
// other-site routines never bury active ones.
// --8<-- routines:pure
const ROUTINES_API = "/api/routines";
const ROUTINES_GROUPS = [
  { key: "scheduled", title: "Active", state: "Active" },
  { key: "invalid", title: "Needs attention", state: "Invalid" },
  { key: "other-location", title: "Other sites", state: "Other site" },
  { key: "disabled", title: "Disabled", state: "Disabled" },
];

const routinesView = { data: null, loading: false, error: "" };

function routinesRows(data) {
  if (Array.isArray(data)) return data.filter((row) => row && typeof row === "object");
  if (data && Array.isArray(data.routines)) {
    return data.routines.filter((row) => row && typeof row === "object");
  }
  return [];
}

function routinesState(row) {
  if (!row) return "disabled";
  const state = String(row.state || "").trim().toLowerCase();
  if (row.error || state === "invalid") return "invalid";
  if (state === "other-location") return "other-location";
  if (row.enabled === false || state === "disabled" || row.live_enabled === false) {
    return "disabled";
  }
  return "scheduled";
}

function routinesAbs(value) {
  if (!value) return "";
  if (typeof fmtMBT === "function") {
    const text = fmtMBT(value, "datetime");
    if (text) return text;
  }
  // Standalone harness only: the page always supplies fmtMBT (fixed MBT).
  const ms = Date.parse(value);
  if (!Number.isFinite(ms)) return String(value);
  return new Date(ms).toISOString().slice(0, 16).replace("T", " ") + " MBT";
}

function routinesRel(value, nowMs) {
  const ms = Date.parse(value);
  if (!Number.isFinite(ms)) return "";
  const now = nowMs == null ? Date.now() : nowMs;
  const diff = ms - now;
  const abs = Math.abs(diff);
  let span;
  if (abs < 45000) return diff >= 0 ? "now" : "just now";
  if (abs < 3600000) span = Math.round(abs / 60000) + "m";
  else if (abs < 86400000) span = Math.round(abs / 3600000) + "h";
  else span = Math.round(abs / 86400000) + "d";
  return diff >= 0 ? "in " + span : span + " ago";
}

function routinesWhen(value, nowMs) {
  const abs = routinesAbs(value);
  if (!abs) return "";
  const rel = routinesRel(value, nowMs);
  return rel ? rel + " (" + abs + ")" : abs;
}

function routinesWindowText(win) {
  if (!win || win.always_on) return "always on";
  const days = Array.isArray(win.days) && win.days.length
    ? win.days.join(", ") : "every day";
  const span = String(win.start || "") + "-" + String(win.end || "");
  return days + " " + span + (win.tz ? " (" + win.tz + ")" : "") +
    (win.stay_awake ? " · stay awake" : "");
}

function routinesSort(rows) {
  return rows.slice().sort((a, b) => {
    const an = a.next_run ? String(a.next_run) : "";
    const bn = b.next_run ? String(b.next_run) : "";
    if (an !== bn) {
      if (!an) return 1;
      if (!bn) return -1;
      return an < bn ? -1 : 1;
    }
    const aa = String(a.agent || "");
    const ba = String(b.agent || "");
    if (aa !== ba) return aa < ba ? -1 : 1;
    const at = String(a.title || "").toLowerCase();
    const bt = String(b.title || "").toLowerCase();
    return at === bt ? 0 : (at < bt ? -1 : 1);
  });
}

function routinesGrouped(rows) {
  const groups = {};
  ROUTINES_GROUPS.forEach((group) => { groups[group.key] = []; });
  rows.forEach((row) => {
    const state = routinesState(row);
    if (!groups[state]) groups[state] = [];
    groups[state].push(row);
  });
  ROUTINES_GROUPS.forEach((group) => {
    groups[group.key] = routinesSort(groups[group.key] || []);
  });
  return groups;
}

function routinesPill(text, cls) {
  return '<span class="rt-pill ' + escHtml(cls || "") + '">' + escHtml(text) + "</span>";
}

function routinesCadence(row) {
  const cad = row && row.cadence && typeof row.cadence === "object" ? row.cadence : {};
  const human = String(cad.human || "").trim() ||
    (row && row.every ? "every " + row.every : "") ||
    (row && row.cron ? "cron " + row.cron : "") || "cadence unknown";
  return human;
}

function routinesCardHtml(row, nowMs) {
  const state = routinesState(row);
  const group = ROUTINES_GROUPS.filter((item) => item.key === state)[0] ||
    ROUTINES_GROUPS[3];
  const title = String(row.title || row.subject || row.job || "Scheduled routine");
  const agent = String(row.agent || "unknown");
  const type = String(row.type || "task");
  const cls = state === "scheduled" ? "active" : state;
  let html = '<article class="rt-card rt-' + escHtml(cls) + '" data-routine-id="' +
    escHtml(row.id || "") + '" data-routine-state="' + escHtml(state) +
    '" data-agent="' + escHtml(agent) + '">';
  html += '<div class="rt-head"><h4 class="rt-title">' + escHtml(title) +
    '</h4><div class="rt-pills">' +
    routinesPill(agent, "agent") +
    routinesPill(group.state, "state-" + (state === "scheduled" ? "active" : state)) +
    routinesPill(type, "type") +
    (row.priority && row.priority !== "normal"
      ? routinesPill(String(row.priority), "priority") : "") +
    "</div></div>";
  html += '<div class="rt-cadence"><span class="rt-k">Cadence</span> ' +
    escHtml(routinesCadence(row)) + "</div>";
  const flags = [];
  if (row.location) flags.push(routinesPill(String(row.location) + " only", "loc"));
  if (row.outside_window) flags.push(routinesPill("outside quiet window", "outside"));
  if (row.deferred) flags.push(routinesPill("Deferred", "deferred"));
  if (row.next_run && row.last_run && row.next_run < row.last_run) {
    flags.push(routinesPill("Overdue", "overdue"));
  }
  if (flags.length) html += '<div class="rt-flags">' + flags.join("") + "</div>";
  html += '<div class="rt-runs">';
  if (state === "scheduled" && row.next_run) {
    html += '<span class="rt-run"><span class="rt-k">Next</span> ' +
      escHtml(routinesWhen(row.next_run, nowMs)) + "</span>";
  } else if (state === "scheduled") {
    html += '<span class="rt-run"><span class="rt-k">Next</span> pending</span>';
  } else if (state === "other-location") {
    html += '<span class="rt-run dim">Runs on ' +
      escHtml(row.location ? row.location + " only" : "another site") + "</span>";
  } else if (state === "invalid") {
    html += '<span class="rt-run"><span class="rt-k">State</span> not schedulable</span>';
  } else {
    html += '<span class="rt-run dim">Paused</span>';
  }
  if (row.last_run) {
    html += '<span class="rt-run"><span class="rt-k">Last</span> ' +
      escHtml(routinesWhen(row.last_run, nowMs)) + "</span>";
  } else if (state === "scheduled") {
    html += '<span class="rt-run dim"><span class="rt-k">Last</span> never run yet</span>';
  }
  html += "</div>";
  if (row.deferred && (row.deferred_from || row.deferred_to)) {
    html += '<div class="rt-deferral"><span class="rt-k">Deferred</span> ' +
      (row.deferred_from ? "from " + escHtml(routinesAbs(row.deferred_from)) : "") +
      (row.deferred_to ? " to " + escHtml(routinesAbs(row.deferred_to)) : "") +
      " (off-peak window)</div>";
  }
  if (row.error) {
    html += '<div class="rt-error" role="alert">' + escHtml(row.error) + "</div>";
  }
  if (row.note) {
    html += '<details class="rt-more"><summary>Note</summary>' +
      '<p class="rt-note">' + escHtml(row.note) + "</p></details>";
  }
  return html + "</article>";
}

function routinesSummaryHtml(data, rows) {
  const groups = routinesGrouped(rows);
  const site = String((data && (data.site || data.location)) || "this site");
  const open = data && data.open === false
    ? "quiet hours now" + (data.next_open
      ? " · next open " + routinesWhen(data.next_open) : "")
    : "window open";
  return '<span class="rt-site">Site ' + escHtml(site) + "</span>" +
    '<span class="rt-window">Quiet hours: ' +
    escHtml(routinesWindowText(data && data.window)) + " · " + escHtml(open) +
    "</span>" +
    '<span class="rt-group-counts">' +
    escHtml(String((groups.scheduled || []).length) + " active · " +
      String((groups["other-location"] || []).length) + " other site · " +
      String((groups.disabled || []).length) + " disabled") +
    "</span>";
}

function routinesHtml(data, error, nowMs) {
  const rows = routinesRows(data);
  let html = "";
  if (error) {
    html += '<div class="rt-error rt-banner" role="alert">' +
      escHtml("Refresh failed: " + error) + "</div>";
  }
  if (!rows.length) {
    return html + '<div class="empty" role="status" aria-live="polite">' +
      "No routines are configured.</div>";
  }
  const groups = routinesGrouped(rows);
  let painted = 0;
  ROUTINES_GROUPS.forEach((group) => {
    const list = groups[group.key] || [];
    if (!list.length) return;
    painted += 1;
    html += '<section class="rt-group" data-routines-group="' + escHtml(group.key) +
      '"><h3 class="rt-group-title">' + escHtml(group.title) +
      ' <span class="dim">' + list.length + "</span></h3>";
    html += '<div class="rt-cards">' +
      list.map((row) => routinesCardHtml(row, nowMs)).join("") + "</div></section>";
  });
  if (!painted) {
    html += '<div class="empty" role="status" aria-live="polite">' +
      "No routines are configured.</div>";
  }
  return html;
}

function routinesRender() {
  const box = $("#routines-list");
  if (!box) return;
  const view = routinesView;
  const data = view.data;
  const summary = $("#routines-summary");
  const status = $("#routines-status");
  const count = $("#routines-count");
  box.classList.remove("empty");
  if (summary) {
    summary.innerHTML = data ? routinesSummaryHtml(data, routinesRows(data)) : "";
  }
  if (!data) {
    if (count) count.textContent = "";
    if (status) status.textContent = "";
    const message = view.loading ? "loading…"
      : (view.error ? "Routines unavailable: " + view.error : "loading…");
    box.innerHTML = '<div class="empty" role="status" aria-live="polite">' +
      escHtml(message) + "</div>";
    return;
  }
  const rows = routinesRows(data);
  const groups = routinesGrouped(rows);
  if (count) {
    count.textContent = (groups.scheduled || []).length + " active" +
      ((groups.disabled || []).length
        ? " · " + (groups.disabled || []).length + " disabled" : "") +
      ((groups["other-location"] || []).length
        ? " · " + (groups["other-location"] || []).length + " other site" : "");
  }
  if (status) {
    status.textContent = view.error ? "Refresh failed: " + view.error : "";
  }
  box.innerHTML = routinesHtml(data, view.error);
}

async function loadRoutines(opts) {
  const view = routinesView;
  if (view.loading) return;
  view.loading = true;
  const refresh = $("#routines-refresh");
  if (refresh) refresh.disabled = true;
  if (!view.data) routinesRender();
  try {
    const data = await api(ROUTINES_API);
    view.data = data;
    view.error = "";
  } catch (err) {
    view.error = String((err && err.message) || err || "unavailable");
    if (opts && opts.force && !view.data) view.data = null;
  }
  view.loading = false;
  if (refresh) refresh.disabled = false;
  routinesRender();
}

function initRoutines() {
  const box = $("#routines");
  if (!box) return;
  box.addEventListener("focusin", () => {
    const view = routinesView;
    if (!view.data && !view.loading) loadRoutines();
  });
  const refresh = $("#routines-refresh");
  if (refresh) {
    refresh.addEventListener("click", () => loadRoutines({ force: true }));
  }
  if (typeof panelOnScreen !== "function" || panelOnScreen("routines")) loadRoutines();
}
// --8<-- end routines:pure
initRoutines();
