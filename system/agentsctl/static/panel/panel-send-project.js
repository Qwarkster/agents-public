// --8<-- send-project:pure
// Send work's project picker: a dropdown of the configured projects from
// GET /api/projects, plus two fixed entries that always stay in the list.
// "Unassigned" posts an empty project; "New Project" reveals a slug input and
// posts the typed slug. The last posted project is remembered under one
// versioned key, and a stored slug that is no longer configured (or storage
// that is blocked) falls back to "Unassigned" instead of stranding the form.
const SEND_PROJECT_KEY = "agents.send.project.v1";
const SEND_PROJECT_NEW = "__new__";
const SEND_PROJECT_UNASSIGNED = "";
const SEND_PROJECT_MAX = 64;

// A stored value is untrusted: only a trimmed string within the slug budget
// is kept, and everything else reads as Unassigned.
function sendProjectSlug(value) {
  if (typeof value !== "string") return "";
  return value.trim().slice(0, SEND_PROJECT_MAX);
}
// Rows for the same repository (for example a per-site slug and its canonical
// slug) collapse to one dropdown entry: keep the row that exists here first,
// then a non-maintenance scope, then the stable slug order. Rows without a
// repo stay distinct by slug.
function sendProjectRepo(project) {
  const repo = project && typeof project.repo === "string" ? project.repo.trim() : "";
  return repo.toLowerCase();
}
function sendProjectRank(project) {
  const exists = !!(project && project.exists === true);
  const scope = sendProjectSlug(project && project.scope).toLowerCase();
  const maintenance = scope === "maintenance";
  return (exists ? 2 : 0) + (maintenance ? 0 : 1);
}
function sendProjectKeep(projects) {
  const rows = Array.isArray(projects) ? projects : [];
  const kept = {};
  const order = [];
  rows.forEach((project) => {
    const slug = sendProjectSlug(project && project.slug);
    if (!slug) return;
    const repo = sendProjectRepo(project);
    const key = repo ? "repo:" + repo : "slug:" + slug;
    if (!Object.prototype.hasOwnProperty.call(kept, key)) {
      kept[key] = project;
      order.push(key);
      return;
    }
    const current = kept[key];
    const rank = sendProjectRank(current);
    const next = sendProjectRank(project);
    if (next > rank ||
        (next === rank && slug < sendProjectSlug(current.slug))) {
      kept[key] = project;
    }
  });
  return order.map((key) => kept[key]);
}
function sendProjectAliases(projects) {
  const rows = Array.isArray(projects) ? projects : [];
  const canonical = {};
  sendProjectKeep(rows).forEach((project) => {
    const repo = sendProjectRepo(project);
    if (repo) canonical[repo] = sendProjectSlug(project.slug);
  });
  const aliases = {};
  rows.forEach((project) => {
    const slug = sendProjectSlug(project && project.slug);
    const repo = sendProjectRepo(project);
    if (slug && repo && canonical[repo] && canonical[repo] !== slug) {
      aliases[slug] = canonical[repo];
    }
  });
  return aliases;
}
function sendProjectList(projects) {
  return sendProjectKeep(projects)
    .map((project) => sendProjectSlug(project.slug))
    .sort();
}
function sendProjectOptions(slugs) {
  return [SEND_PROJECT_UNASSIGNED, ...(Array.isArray(slugs) ? slugs : []),
          SEND_PROJECT_NEW];
}
// A remembered slug can be an alias folded into the kept row for the same
// repo; resolve it to the kept slug so an old choice stays usable.
function sendProjectDefault(slugs, stored, projects) {
  const safe = sendProjectSlug(stored);
  const aliases = sendProjectAliases(projects);
  const target = Object.prototype.hasOwnProperty.call(aliases, safe)
    ? aliases[safe] : safe;
  return target && slugs.indexOf(target) >= 0 ? target : SEND_PROJECT_UNASSIGNED;
}
// choice is the dropdown value: a listed slug, Unassigned, or New Project.
// Anything stale falls back to the remembered project, then Unassigned.
function sendProjectModel(projects, stored, choice, typed) {
  const slugs = sendProjectList(projects);
  const pick = choice === SEND_PROJECT_NEW || slugs.indexOf(choice) >= 0
    ? choice : sendProjectDefault(slugs, stored, projects);
  const creating = pick === SEND_PROJECT_NEW;
  return {
    slugs,
    options: sendProjectOptions(slugs),
    choice: pick,
    creating,
    typed: creating ? sendProjectSlug(typed) : "",
    project: creating ? sendProjectSlug(typed) : pick,
  };
}
// The posted slug is the model's value: the typed slug for New Project, the
// listed slug as-is, and "" for Unassigned. project_new is UI-only and never
// reaches the server body.
function sendFormBody(entries, projects) {
  const body = Object.assign({}, entries || {});
  const choice = typeof body.project === "string" ? body.project : "";
  const typed = typeof body.project_new === "string" ? body.project_new : "";
  delete body.project_new;
  const model = sendProjectModel(projects, "", choice, typed);
  body.project = model.project;
  return body;
}
// --8<-- end send-project:pure

// --8<-- send-priority:pure
// Send-work priority tones mirror the queue chips and legend. The select
// carries the tone in data-priority so the closed control matches the row
// colours, and its title spells out what each option does to the queue order.
const SEND_PRIORITY_TITLE = {
  normal: "Normal priority: default queue order",
  high: "High priority: runs before normal work",
  urgent: "Urgent priority: runs first",
  low: "Low priority: runs after normal work",
};
function sendPriorityKey(value) {
  const key = String(value == null ? "" : value).trim().toLowerCase();
  return key === "urgent" || key === "high" || key === "low" ? key : "normal";
}
function paintSendPriority(sel) {
  if (!sel) return "normal";
  const key = sendPriorityKey(sel.value);
  if (sel.dataset) sel.dataset.priority = key;
  sel.title = SEND_PRIORITY_TITLE[key];
  return key;
}
function resetSendPriority(sel) {
  if (!sel) return "normal";
  sel.value = "normal";
  return paintSendPriority(sel);
}
// --8<-- end send-priority:pure

// ---- Send work project picker: DOM wiring --------------------------------
// The pure model above decides the options, the default and the posted slug.
// This half paints the dropdown, reveals the slug input only for New Project,
// and remembers the last posted project. A failed /api/projects read keeps the
// picker usable (Unassigned plus New Project) so a send is never blocked.
function readSendProject() {
  try {
    return sendProjectSlug(localStorage.getItem(SEND_PROJECT_KEY));
  } catch (e) {
    return "";
  }
}
function writeSendProject(slug) {
  try {
    const safe = sendProjectSlug(slug);
    if (safe) localStorage.setItem(SEND_PROJECT_KEY, safe);
    else localStorage.removeItem(SEND_PROJECT_KEY);
  } catch (e) { /* storage blocked: the in-session choice still applies */ }
}
function renderSendProject(model) {
  const sel = $("#send-project");
  if (!sel) return model;
  sel.innerHTML = "";
  model.options.forEach((value) => {
    const opt = document.createElement("option");
    opt.value = value;
    opt.textContent = value === SEND_PROJECT_NEW ? "New Project"
      : value === SEND_PROJECT_UNASSIGNED ? "Unassigned" : value;
    sel.appendChild(opt);
  });
  sel.value = model.choice;
  const typed = $("#send-project-new");
  if (typed) {
    typed.hidden = !model.creating;
    typed.value = model.typed;
  }
  return model;
}
function sendProjectPicker() {
  const sel = $("#send-project");
  const typed = $("#send-project-new");
  const stored = readSendProject();
  return renderSendProject(sendProjectModel(state.sendProjects || [], stored,
    sel ? sel.value : "", typed ? typed.value : ""));
}
async function loadSendProjects() {
  if (!$("#send-project")) return;
  try {
    const data = await api("/api/projects");
    state.sendProjects = Array.isArray(data && data.projects) ? data.projects : [];
  } catch (err) {
    state.sendProjects = [];
  }
  sendProjectPicker();
}
function initSendPriority() {
  const sel = $('#send select[name="priority"]');
  if (!sel) return;
  paintSendPriority(sel);
  sel.addEventListener("change", () => paintSendPriority(sel));
}
function initSendProject() {
  const sel = $("#send-project");
  if (!sel) return;
  // Paint the fixed entries before the list arrives, then load the list.
  renderSendProject(sendProjectModel([], readSendProject(), "", ""));
  sel.addEventListener("change", () => {
    const model = sendProjectPicker();
    if (model.creating) {
      const typed = $("#send-project-new");
      if (typed) typed.focus();
    }
  });
  const typed = $("#send-project-new");
  if (typed) typed.addEventListener("input", () => { sendProjectPicker(); });
  loadSendProjects();
}
// After a successful send the dropdown shows the project just posted when it
// is configured; the remembered slug is the default the next load restores.
function resetSendProject(posted) {
  const slug = sendProjectSlug(posted);
  const projects = state.sendProjects || [];
  const listed = slug && sendProjectList(projects).indexOf(slug) >= 0;
  return renderSendProject(sendProjectModel(projects, readSendProject(),
    listed ? slug : SEND_PROJECT_UNASSIGNED, ""));
}


// ---- Project dashboards: dynamic dock panels keyed by project ----------
// A dashboard is a normal dock panel whose id is "project-dash:<slug>". None
// exist by default: the Projects panel spawner drags a provisional id onto a
// box or workspace, and only a drop (or an explicit click/keyboard choice of
// destination) turns it into a persisted panel. One dashboard per project:
// spawning an id that already exists reveals and focuses that panel. Removing
// a dashboard purges every stored reference so a reload leaves nothing stale.
// --8<-- project-dashboard:dock
const PROJECT_DASH_PREFIX = "project-dash:";
const PROJECT_DASH_SLUG_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/;
var DOCK_PROJECT_DASHES = [];
var dashSpawnDragId = null;
var projectDashSpawnSlug = "";
var projectDashChooserSlug = "";
function projectDashSlug(value) {
  const slug = typeof value === "string" ? value.trim() : "";
  return PROJECT_DASH_SLUG_RE.test(slug) ? slug : "";
}
function projectDashId(slug) {
  const clean = projectDashSlug(slug);
  return clean ? PROJECT_DASH_PREFIX + clean : "";
}
function isProjectDashId(id) {
  return typeof id === "string" &&
    id.indexOf(PROJECT_DASH_PREFIX) === 0 &&
    projectDashSlug(id.slice(PROJECT_DASH_PREFIX.length)) !== "";
}
function projectDashOf(id) {
  return isProjectDashId(id) ? id.slice(PROJECT_DASH_PREFIX.length) : "";
}
function projectDashPanelIds() {
  return DOCK_PROJECT_DASHES.slice();
}
function isDockPanelId(id) {
  return WORKSPACE_PANELS.indexOf(id) >= 0 || isProjectDashId(id);
}
function registerProjectDash(id) {
  if (!isProjectDashId(id)) return false;
  if (DOCK_PROJECT_DASHES.indexOf(id) < 0) DOCK_PROJECT_DASHES.push(id);
  return true;
}
function unregisterProjectDash(id) {
  DOCK_PROJECT_DASHES = DOCK_PROJECT_DASHES.filter((x) => x !== id);
}
function discoverProjectDashIds(raw) {
  const found = [];
  const add = (id) => {
    if (isProjectDashId(id) && found.indexOf(id) < 0) found.push(id);
  };
  if (raw && typeof raw === "object") {
    if (Array.isArray(raw.order)) raw.order.forEach(add);
    if (raw.placement && typeof raw.placement === "object") {
      Object.keys(raw.placement).forEach(add);
    }
    if (raw.boxParent && typeof raw.boxParent === "object") {
      Object.keys(raw.boxParent).forEach(add);
    }
    if (raw.hidden && typeof raw.hidden === "object") {
      Object.keys(raw.hidden).forEach(add);
    }
    if (raw.hiddenWs && typeof raw.hiddenWs === "object") {
      Object.keys(raw.hiddenWs).forEach((ws) => {
        const hidden = raw.hiddenWs[ws];
        if (hidden && typeof hidden === "object") Object.keys(hidden).forEach(add);
      });
    }
  }
  return found;
}
function clearProjectDashSpawnDrag() { dashSpawnDragId = null; }
function projectDashExists(id) {
  if (!isProjectDashId(id)) return false;
  if (DOCK_PROJECT_DASHES.indexOf(id) >= 0) return true;
  return !!(typeof dock !== "undefined" && dock && (
    (Array.isArray(dock.order) && dock.order.indexOf(id) >= 0) ||
    (dock.placement && dock.placement[id]) ||
    (dock.boxParent && dock.boxParent[id])));
}
function projectDashEl(idOrSlug) {
  const id = isProjectDashId(idOrSlug) ? idOrSlug : projectDashId(idOrSlug);
  if (!id || typeof panelEl !== "function") return null;
  return panelEl(id);
}
// --8<-- end project-dashboard:dock

// --8<-- project-dashboard:spawn
function projectDashDestList() {
  const out = [];
  const seen = {};
  const order = [dock.workspace].concat(
    WORKSPACES.filter((ws) => ws !== dock.workspace));
  order.forEach((wsId) => {
    const ws = workspaceById(wsId);
    const boxes = typeof workspaceBoxes === "function" ? workspaceBoxes(ws) : [];
    boxes.forEach((boxId) => {
      if (seen[boxId]) return;
      seen[boxId] = true;
      const name = typeof boxTitleSpoken === "function"
        ? boxTitleSpoken(boxId) : boxId;
      out.push({ boxId: boxId, ws: ws,
                 label: name + " \u00b7 Workspace " + workspaceLabel(ws) });
    });
    if (!boxes.length) {
      out.push({ boxId: "", ws: ws,
                 label: "Workspace " + workspaceLabel(ws) + " (new box)" });
    }
  });
  return out;
}
function closeProjectDashChooser() {
  const dests = $("#pb-dash-dests");
  const chip = $("#pb-dash-chip");
  if (dests) {
    dests.hidden = true;
    dests.innerHTML = "";
  }
  if (chip && chip.setAttribute) chip.setAttribute("aria-expanded", "false");
  projectDashChooserSlug = "";
}
function openProjectDashChooser(slug) {
  const clean = projectDashSlug(slug);
  const dests = $("#pb-dash-dests");
  const chip = $("#pb-dash-chip");
  if (!clean || !dests) return false;
  dests.innerHTML = "";
  const caption = document.createElement("span");
  caption.className = "pd-dest-label";
  caption.textContent = "Open " + clean + " dashboard in";
  dests.appendChild(caption);
  projectDashDestList().forEach((dest) => {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "pd-dest";
    btn.textContent = dest.label;
    btn.setAttribute("aria-label",
      "Open the " + clean + " dashboard in " + dest.label);
    btn.onclick = (ev) => {
      if (ev && ev.stopPropagation) ev.stopPropagation();
      closeProjectDashChooser();
      spawnProjectDashboard(clean, dest.boxId
        ? { boxId: dest.boxId } : { workspace: dest.ws });
    };
    dests.appendChild(btn);
  });
  const cancel = document.createElement("button");
  cancel.type = "button";
  cancel.className = "ghost pd-dest-cancel";
  cancel.textContent = "Cancel";
  cancel.setAttribute("aria-label", "Cancel opening the dashboard");
  cancel.onclick = (ev) => {
    if (ev && ev.stopPropagation) ev.stopPropagation();
    closeProjectDashChooser();
    if (chip && chip.focus) chip.focus();
  };
  dests.appendChild(cancel);
  dests.hidden = false;
  projectDashChooserSlug = clean;
  if (chip && chip.setAttribute) chip.setAttribute("aria-expanded", "true");
  const first = dests.querySelector ? dests.querySelector(".pd-dest") : null;
  if (first && first.focus) first.focus();
  return true;
}
function currentProjectDashSlug() {
  if (projectDashSpawnSlug) return projectDashSpawnSlug;
  const picker = $("#pb-project");
  return picker ? projectDashSlug(picker.value) : "";
}
function toggleProjectDashChooser() {
  const slug = currentProjectDashSlug();
  if (!slug) return false;
  if (projectDashExists(projectDashId(slug))) {
    revealProjectDashboard(slug, { focus: true });
    return true;
  }
  if (projectDashChooserSlug === slug) {
    closeProjectDashChooser();
    return true;
  }
  return openProjectDashChooser(slug);
}
function startProjectDashSpawnDrag(ev, slug, chip) {
  const clean = projectDashSlug(slug) || currentProjectDashSlug();
  if (!clean) {
    if (ev && ev.preventDefault) ev.preventDefault();
    return;
  }
  const id = projectDashId(clean);
  closeProjectDashChooser();
  dashSpawnDragId = id;
  if (typeof startChipDrag === "function") startChipDrag(ev, id, chip);
}
function focusProjectDashboard(slug) {
  const el = projectDashEl(slug);
  if (!el) return;
  if (typeof mobileShell === "object" && mobileShell && mobileShell.on &&
      typeof selectMobilePanel === "function") {
    const dashId = projectDashId(slug);
    const page = typeof mobilePageFor === "function" ? mobilePageFor(dashId) : "";
    if (page) selectMobilePanel(page);
  }
  if (el.scrollIntoView) {
    try { el.scrollIntoView({ block: "nearest" }); } catch (e) { /* ignore */ }
  }
  const head = el.querySelector ? el.querySelector("h2") : null;
  if (head && head.focus) {
    try { head.focus({ preventScroll: true }); } catch (e) { head.focus(); }
  }
}
function revealProjectDashboard(slug, opts) {
  const clean = projectDashSlug(slug);
  const id = projectDashId(clean);
  if (!id || !projectDashExists(id)) return false;
  if (typeof ensureProjectDashPanel === "function") ensureProjectDashPanel(id);
  const ws = typeof panelWorkspace === "function" ? panelWorkspace(id) : WORKSPACES[0];
  if (dock.workspace !== ws && typeof setWorkspace === "function") setWorkspace(ws);
  if (dock.hiddenWs) {
    WORKSPACES.forEach((w) => {
      if (dock.hiddenWs[w]) delete dock.hiddenWs[w][id];
    });
  }
  if (dock.hidden) delete dock.hidden[id];
  if (!(typeof boxForPanel === "function" && boxForPanel(id)) &&
      typeof ensureBoxFor === "function") {
    dock.boxParent = dock.boxParent || {};
    dock.boxParent[id] = ensureBoxFor(ws);
  }
  const ok = typeof selectDockPanel === "function" ? selectDockPanel(id) : false;
  if (ok) {
    if (!(opts && opts.focus === false)) focusProjectDashboard(clean);
    if (typeof loadProjectDashboard === "function") {
      loadProjectDashboard(clean, { force: false });
    }
  }
  return ok;
}
function spawnProjectDashboard(slug, opts) {
  const clean = projectDashSlug(slug);
  if (!clean) return "";
  const id = projectDashId(clean);
  const o = opts || {};
  if (projectDashExists(id)) {
    revealProjectDashboard(clean, o);
    return id;
  }
  const boxes = dock && Array.isArray(dock.boxes) ? dock.boxes : [];
  let boxId = o.boxId && boxes.indexOf(o.boxId) >= 0 ? o.boxId : "";
  let targetWs = boxId && typeof boxWorkspace === "function"
    ? boxWorkspace(boxId)
    : (o.workspace && typeof workspaceById === "function"
        ? workspaceById(o.workspace) : dock.workspace);
  registerProjectDash(id);
  if (typeof ensureProjectDashPanel === "function") ensureProjectDashPanel(id);
  if (!Array.isArray(dock.order)) dock.order = [];
  if (dock.order.indexOf(id) < 0) dock.order.push(id);
  dock.placement = dock.placement || {};
  dock.placement[id] = targetWs;
  if (!boxId && typeof ensureBoxFor === "function") boxId = ensureBoxFor(targetWs);
  if (!boxId) return "";
  dock.boxParent = dock.boxParent || {};
  dock.boxParent[id] = boxId;
  if (o.targetId && o.targetId !== id && Array.isArray(dock.order)) {
    const seq = dock.order.filter((x) => x !== id);
    const at = seq.indexOf(o.targetId);
    if (at >= 0) {
      seq.splice(at + (o.after ? 1 : 0), 0, id);
      dock.order = seq;
    }
  }
  WORKSPACES.forEach((ws) => {
    if (dock.hiddenWs && dock.hiddenWs[ws]) delete dock.hiddenWs[ws][id];
  });
  if (dock.hidden) delete dock.hidden[id];
  if (dock.workspace !== targetWs && typeof setWorkspace === "function") {
    setWorkspace(targetWs);
  } else {
    if (typeof saveDock === "function") saveDock();
    if (typeof applyDock === "function") applyDock();
  }
  if (typeof refreshMobileShell === "function") refreshMobileShell();
  if (currentProjectDashSlug() === clean) updateProjectDashControl(clean);
  if (typeof loadProjectDashboard === "function") {
    loadProjectDashboard(clean, { force: true });
  }
  if (o.focus !== false) focusProjectDashboard(clean);
  return id;
}
function spawnProjectDashboardByDrag(id, boxId, opts) {
  const slug = projectDashOf(id);
  if (!slug) return false;
  const o = opts || {};
  clearProjectDashSpawnDrag();
  if (projectDashExists(id)) {
    revealProjectDashboard(slug, { focus: true });
    return true;
  }
  if (boxId) {
    if (!dock.boxes || dock.boxes.indexOf(boxId) < 0) return false;
    spawnProjectDashboard(slug, Object.assign({}, o, { boxId: boxId, focus: true }));
    return true;
  }
  if (o.workspace) {
    spawnProjectDashboard(slug, Object.assign({}, o, { workspace: o.workspace, focus: true }));
    return true;
  }
  spawnProjectDashboard(slug, { workspace: dock.workspace, focus: true });
  return true;
}
function removeProjectDashboard(idOrSlug) {
  const id = isProjectDashId(idOrSlug) ? idOrSlug : projectDashId(idOrSlug);
  if (!isProjectDashId(id)) return false;
  const slug = projectDashOf(id);
  if (typeof projectDashState === "object" && projectDashState) {
    delete projectDashState[slug];
  }
  unregisterProjectDash(id);
  clearProjectDashSpawnDrag();
  if (typeof dock !== "undefined" && dock) {
    if (Array.isArray(dock.order)) dock.order = dock.order.filter((x) => x !== id);
    if (dock.placement) delete dock.placement[id];
    if (dock.boxParent) delete dock.boxParent[id];
    if (dock.hidden) delete dock.hidden[id];
    WORKSPACES.forEach((ws) => {
      if (dock.hiddenWs && dock.hiddenWs[ws]) delete dock.hiddenWs[ws][id];
    });
    if (id === dock.selected && typeof markDockSelection === "function") {
      markDockSelection("");
    }
  }
  if (typeof readMobilePanel === "function" && readMobilePanel() === id &&
      typeof saveMobilePanel === "function") {
    saveMobilePanel("");
  }
  if (typeof dockDragId !== "undefined" && dockDragId === id &&
      typeof clearDropMarks === "function") clearDropMarks();
  const el = typeof panelEl === "function" ? panelEl(id) : null;
  if (el && el.parentNode && el.parentNode.removeChild) {
    el.parentNode.removeChild(el);
  }
  if (typeof saveDock === "function") saveDock();
  if (typeof applyDock === "function") applyDock();
  if (typeof refreshMobileShell === "function") refreshMobileShell();
  if (currentProjectDashSlug() === slug) updateProjectDashControl(slug);
  return true;
}
// --8<-- end project-dashboard:spawn

// --8<-- project-dashboard:panel
var projectDashPollTimer = null;
var projectDashState = {};
const PD_DEFAULT_DAYS = 7;
const PD_DAYS = [1, 7, 30];

function pdError(err) {
  return String((err && err.message) || err || "request failed");
}
function pdCount(value) {
  const n = Number(value);
  if (!Number.isFinite(n)) return "\u2014";
  return Math.round(n).toString().replace(/\B(?=(\d{3})+(?!\d))/g, ",");
}
function pdSafeUrl(url) {
  const text = String(url == null ? "" : url).trim();
  return /^https?:\/\//i.test(text) ? text : "";
}
function projectDashAgeText(iso) {
  if (!iso) return "";
  const at = Date.parse(iso);
  if (!Number.isFinite(at)) return "";
  const secs = Math.max(0, (Date.now() - at) / 1000);
  if (secs < 60) return Math.floor(secs) + "s";
  if (secs < 3600) return Math.floor(secs / 60) + "m";
  if (secs < 86400) return Math.floor(secs / 3600) + "h";
  return Math.floor(secs / 86400) + "d";
}
function pdAgo(iso, suffix) {
  const label = iso ? projectDashAgeText(iso) + (suffix || "") : "";
  return '<span class="pd-age" data-ago="' + escHtml(iso || "") +
    '" data-ago-suffix="' + escHtml(suffix || "") + '">' +
    escHtml(label) + "</span>";
}
function pdErrorHtml(label, message) {
  return '<div class="pd-error ps-message bad" role="alert">' +
    escHtml(label + ": " + message) + "</div>";
}
function projectDashStateFor(slug) {
  const key = projectDashSlug(slug);
  if (!projectDashState[key]) {
    projectDashState[key] = {
      slug: key, loadedAt: 0, loading: false, generation: 0,
      projectsLoaded: false, project: null, projectError: "",
      running: [], runningTotal: 0, runningError: "",
      queued: [], queuedTotal: 0, queuedError: "",
      waiting: [], waitingTotal: 0, waitingError: "",
      recent: [], recentTotal: 0, recentError: "",
      metrics: null, metricsDays: PD_DEFAULT_DAYS, metricsError: "",
      services: null, servicesError: "", servicesBusy: {},
      servicesConfirm: null, servicesResults: {}, servicesActionError: {},
      prs: null, prsError: "",
      docPath: "", docData: null, docLoading: false, docError: "", docToken: 0,
    };
  }
  return projectDashState[key];
}
function projectDashKeyMove(id, e) {
  if (e.altKey && /^[1-4]$/.test(e.key)) {
    e.preventDefault();
    if (typeof movePanelToWorkspace === "function") {
      movePanelToWorkspace(id, "w" + e.key);
    }
    return;
  }
  const dir = (e.key === "ArrowLeft" || e.key === "ArrowUp") ? -1
    : (e.key === "ArrowRight" || e.key === "ArrowDown") ? 1 : 0;
  if (!dir) return;
  e.preventDefault();
  if (typeof boxForPanel === "function" && boxForPanel(id)) {
    if (typeof movePanelInBox === "function") movePanelInBox(id, dir);
  } else if (typeof movePanel === "function") {
    movePanel(id, dir);
  }
}
function wireProjectDashTools(id, el, h2) {
  if (!h2 || (h2.querySelector && h2.querySelector(".ph-tools"))) return;
  const name = el.dataset.name || id;
  h2.tabIndex = 0;
  h2.title = "Arrow keys reorder; Alt+1-4 sends this section to a workspace";
  h2.setAttribute("aria-label",
    name + ". Arrow keys reorder this section; Alt plus 1 to 4 moves it to a workspace.");
  h2.onkeydown = (e) => { projectDashKeyMove(id, e); };
  const tools = document.createElement("span");
  tools.className = "ph-tools";
  const grip = document.createElement("button");
  grip.type = "button";
  grip.className = "ph-grip";
  grip.textContent = "\u283f";
  grip.draggable = true;
  grip.title = "Drag to reorder; arrow keys move; Alt+1-4 sends to a workspace";
  grip.setAttribute("aria-label",
    "Reorder " + name + ". Drag, use the arrow keys, or press Alt plus 1 to 4 to move workspaces.");
  grip.onkeydown = (e) => { projectDashKeyMove(id, e); };
  grip.addEventListener("dragstart", (e) => {
    if (typeof startSectionDrag === "function") startSectionDrag(e, el, id, grip);
  });
  grip.addEventListener("dragend", () => {
    if (typeof endSectionDrag === "function") endSectionDrag();
  });
  tools.appendChild(grip);
  const prev = document.createElement("button");
  prev.type = "button";
  prev.className = "ph-box-move ph-box-prev";
  prev.textContent = "\u25B2";
  prev.onclick = (e) => {
    if (e && e.stopPropagation) e.stopPropagation();
    if (typeof movePanelInBox === "function") movePanelInBox(id, -1);
  };
  const next = document.createElement("button");
  next.type = "button";
  next.className = "ph-box-move ph-box-next";
  next.textContent = "\u25BC";
  next.onclick = (e) => {
    if (e && e.stopPropagation) e.stopPropagation();
    if (typeof movePanelInBox === "function") movePanelInBox(id, 1);
  };
  tools.appendChild(prev);
  tools.appendChild(next);
  const hide = document.createElement("button");
  hide.type = "button";
  hide.className = "ph-hide";
  hide.textContent = "\u00d7";
  hide.title = "Hide section";
  hide.setAttribute("aria-label", "Hide section");
  hide.onclick = (e) => {
    if (e && e.stopPropagation) e.stopPropagation();
    if (typeof hidePanel === "function") hidePanel(id);
  };
  tools.appendChild(hide);
  h2.appendChild(tools);
}
function wireProjectDashBody(slug, box) {
  if (!box || !box.addEventListener) return;
  box.addEventListener("click", (ev) => projectDashClick(slug, ev));
  box.addEventListener("change", (ev) => {
    const target = ev.target;
    if (!target || !target.getAttribute) return;
    const s = projectDashStateFor(slug);
    if (target.getAttribute("data-pd-doc") != null) {
      const path = String(target.value || "");
      if (path) loadProjectDashboardDoc(slug, path);
    } else if (target.getAttribute("data-pd-days") != null) {
      const days = Number(target.value);
      if (PD_DAYS.indexOf(days) >= 0 && days !== s.metricsDays) {
        s.metricsDays = days;
        loadProjectDashboardMetrics(slug);
      }
    }
  });
}
function buildProjectDashEl(slug) {
  const clean = projectDashSlug(slug);
  const id = projectDashId(clean);
  const el = document.createElement("div");
  el.className = "panel project-dashboard";
  el.id = "project-dash-panel-" + clean.replace(/[^A-Za-z0-9_-]/g, "-");
  el.dataset.panel = id;
  el.dataset.name = "Dashboard \u00b7 " + clean;
  el.setAttribute("aria-label", "Project dashboard for " + clean);
  const head = document.createElement("div");
  head.className = "panel-head";
  const h2 = document.createElement("h2");
  h2.appendChild(document.createTextNode("Dashboard \u00b7 "));
  const name = document.createElement("span");
  name.className = "pd-slug";
  name.textContent = clean;
  h2.appendChild(name);
  const actions = document.createElement("span");
  actions.className = "pd-head-actions";
  const refresh = document.createElement("button");
  refresh.type = "button";
  refresh.className = "ghost pd-refresh";
  refresh.textContent = "Refresh";
  refresh.title = "Reload this project dashboard";
  refresh.setAttribute("aria-label", "Reload the " + clean + " project dashboard");
  refresh.onclick = (e) => {
    if (e && e.stopPropagation) e.stopPropagation();
    loadProjectDashboard(clean, { force: true, silent: false });
  };
  actions.appendChild(refresh);
  const remove = document.createElement("button");
  remove.type = "button";
  remove.className = "ghost pd-remove";
  remove.textContent = "Remove";
  remove.title = "Close and remove this project dashboard";
  remove.setAttribute("aria-label", "Remove the " + clean + " project dashboard");
  remove.onclick = (e) => {
    if (e && e.stopPropagation) e.stopPropagation();
    removeProjectDashboard(id);
  };
  actions.appendChild(remove);
  head.appendChild(h2);
  head.appendChild(actions);
  const body = document.createElement("div");
  body.className = "panel-body pd-body";
  body.dataset.pdBody = clean;
  body.setAttribute("role", "region");
  body.setAttribute("aria-label", "Project dashboard for " + clean);
  el.appendChild(head);
  el.appendChild(body);
  wireProjectDashTools(id, el, h2);
  wireProjectDashBody(clean, body);
  return el;
}
function ensureProjectDashPanel(id) {
  const slug = projectDashOf(id);
  if (!slug) return null;
  const existing = typeof panelEl === "function" ? panelEl(id) : null;
  if (existing) return existing;
  const el = buildProjectDashEl(slug);
  const left = $("#left");
  if (left && left.appendChild) left.appendChild(el);
  return el;
}
function ensureProjectDashPanels() {
  projectDashPanelIds().forEach((id) => ensureProjectDashPanel(id));
}
function updateProjectDashControl(slug) {
  const chip = $("#pb-dash-chip");
  const label = $("#pb-dash-project");
  const hint = $("#pb-dash-hint");
  const row = $("#pb-dash");
  const clean = projectDashSlug(slug);
  projectDashSpawnSlug = clean;
  if (row) row.hidden = !clean;
  if (chip) {
    chip.disabled = !clean;
    chip.setAttribute("aria-disabled", clean ? "false" : "true");
    chip.setAttribute("aria-expanded", "false");
  }
  if (label) label.textContent = clean || "";
  if (hint) {
    hint.textContent = clean
      ? "Drag into a box or workspace, or press Enter to choose a destination"
      : "";
  }
  if (chip) {
    let title = "Pick a project to open its dashboard";
    if (clean) {
      title = projectDashExists(projectDashId(clean))
        ? "Dashboard is open for " + clean + "; click to reveal it or drag onto a box"
        : "Drag the dashboard control onto a box or workspace for " + clean +
          ", or press Enter to choose a destination";
    }
    chip.title = title;
    chip.setAttribute("aria-label", title);
  }
  closeProjectDashChooser();
}
// ---- Dashboard data ------------------------------------------------------
async function loadProjectDashboard(slug, opts) {
  const clean = projectDashSlug(slug);
  if (!clean) return;
  const s = projectDashStateFor(clean);
  const o = opts || {};
  if (s.loading && !o.force) return;
  s.loading = true;
  s.generation = (s.generation || 0) + 1;
  const generation = s.generation;
  if (!o.silent && !s.loadedAt) renderProjectDashboard(clean);
  const projectQ = "project=" + encodeURIComponent(clean);
  const messages = (state, limit, order) => api(
    "/api/messages?state=" + encodeURIComponent(state) +
    "&limit=" + encodeURIComponent(String(limit)) + "&" + projectQ +
    (order ? "&order=" + encodeURIComponent(order) : ""));
  const apply = (patch) => {
    if (s.generation === generation) Object.assign(s, patch);
  };
  const rows = (data) => ({
    rows: Array.isArray(data && data.messages) ? data.messages : [],
    total: Number(data && data.total) || 0,
  });
  await Promise.all([
    api("/api/projects").then((data) => {
      const list = Array.isArray(data && data.projects) ? data.projects : [];
      const project = list.find((p) => p && p.slug === clean) || null;
      apply({ projectsLoaded: true, project: project,
        projectError: project ? "" : "project not found in configuration" });
    }).catch((err) => {
      apply({ projectsLoaded: true, project: null, projectError: pdError(err) });
    }),
    messages("running,claimed", 50).then((data) => {
      const res = rows(data);
      apply({ running: res.rows, runningTotal: res.total, runningError: "" });
    }).catch((err) => {
      apply({ running: [], runningTotal: 0, runningError: pdError(err) });
    }),
    messages("queued", 50).then((data) => {
      const res = rows(data);
      apply({ queued: res.rows, queuedTotal: res.total, queuedError: "" });
    }).catch((err) => {
      apply({ queued: [], queuedTotal: 0, queuedError: pdError(err) });
    }),
    messages("needs_input,dead", 50).then((data) => {
      const res = rows(data);
      apply({ waiting: res.rows, waitingTotal: res.total, waitingError: "" });
    }).catch((err) => {
      apply({ waiting: [], waitingTotal: 0, waitingError: pdError(err) });
    }),
    messages("done,failed,dead,cancelled", 10, "history").then((data) => {
      const res = rows(data);
      apply({ recent: res.rows, recentTotal: res.total, recentError: "" });
    }).catch((err) => {
      apply({ recent: [], recentTotal: 0, recentError: pdError(err) });
    }),
    api("/api/metrics?days=" + encodeURIComponent(String(s.metricsDays))).then((raw) => {
      apply({ metrics: raw && typeof raw === "object" ? raw : null, metricsError: "" });
    }).catch((err) => {
      apply({ metrics: null, metricsError: pdError(err) });
    }),
    api("/api/projects/services?project=" + encodeURIComponent(clean)).then((data) => {
      const entry = projectServicesProjects(data)
        .filter((p) => projectServicesSlug(p) === clean)[0] || null;
      apply({ services: entry, servicesError: "" });
    }).catch((err) => {
      apply({ servicesError: pdError(err) });
    }),
    api("/api/prs?project=" + encodeURIComponent(clean)).then((data) => {
      const entry = prProjects(data).filter((p) => p.project === clean)[0] ||
        { project: clean, open: [] };
      apply({ prs: entry, prsError: "" });
    }).catch((err) => {
      apply({ prsError: pdError(err) });
    }),
  ]);
  if (s.generation !== generation) return;
  s.loading = false;
  s.loadedAt = Date.now();
  const docs = s.project && Array.isArray(s.project.docs) ? s.project.docs : [];
  if (docs.length) {
    if (!s.docPath || docs.indexOf(s.docPath) < 0) {
      const next = docs.find((p) => /^readme\.md$/i.test(p)) || docs[0];
      s.docPath = next;
      s.docData = null;
      s.docError = "";
      loadProjectDashboardDoc(clean, next, { quiet: true });
    } else if (!s.docData && !s.docLoading && !s.docError) {
      loadProjectDashboardDoc(clean, s.docPath, { quiet: true });
    }
  }
  renderProjectDashboard(clean, { silent: o.silent });
}
async function loadProjectDashboardMetrics(slug) {
  const clean = projectDashSlug(slug);
  const s = projectDashStateFor(clean);
  try {
    const raw = await api("/api/metrics?days=" + encodeURIComponent(String(s.metricsDays)));
    s.metrics = raw && typeof raw === "object" ? raw : null;
    s.metricsError = "";
  } catch (err) {
    s.metricsError = pdError(err);
  }
  renderProjectDashboard(clean);
}
async function loadProjectDashboardDoc(slug, path, opts) {
  const clean = projectDashSlug(slug);
  const s = projectDashStateFor(clean);
  const target = String(path || "").trim();
  if (!clean || !target) return;
  if (s.docPath !== target) {
    s.docData = null;
    s.docError = "";
  }
  s.docPath = target;
  const token = (s.docToken || 0) + 1;
  s.docToken = token;
  s.docLoading = true;
  s.docError = "";
  if (!(opts && opts.quiet)) renderProjectDashboard(clean);
  try {
    const data = await api("/api/project-doc?project=" + encodeURIComponent(clean) +
      "&path=" + encodeURIComponent(target));
    if (s.docToken !== token) return;
    s.docData = data && typeof data === "object" ? data : null;
    s.docLoading = false;
    s.docError = "";
  } catch (err) {
    if (s.docToken !== token) return;
    s.docLoading = false;
    s.docData = null;
    s.docError = pdError(err);
  }
  renderProjectDashboard(clean);
}
async function reloadProjectDashboardServices(slug) {
  const clean = projectDashSlug(slug);
  const s = projectDashStateFor(clean);
  try {
    const data = await api("/api/projects/services?project=" + encodeURIComponent(clean));
    s.services = projectServicesProjects(data)
      .filter((p) => projectServicesSlug(p) === clean)[0] || null;
    s.servicesError = "";
  } catch (err) {
    s.servicesError = pdError(err);
  }
  return s.services;
}
function refreshVisibleProjectDashboards() {
  if (typeof document !== "undefined" && document.hidden) return;
  projectDashPanelIds().forEach((id) => {
    if (typeof panelPaintsHere === "function" && !panelPaintsHere(id)) return;
    const slug = projectDashOf(id);
    const s = projectDashState[slug];
    if (!s || s.loading) return;
    if (Date.now() - (s.loadedAt || 0) < 8000) return;
    loadProjectDashboard(slug, { silent: true });
  });
}
// ---- Dashboard rendering -------------------------------------------------
function projectDashFact(label, value) {
  return '<div class="pd-fact"><dt>' + escHtml(label) + '</dt><dd>' +
    escHtml(value) + "</dd></div>";
}
function projectDashSummaryHtml(s) {
  if (s.projectError && !s.project) {
    return '<section class="pd-section pd-summary" aria-label="Project identity">' +
      pdErrorHtml("Project metadata unavailable", s.projectError) + "</section>";
  }
  const p = s.project;
  if (!p) {
    return '<section class="pd-section pd-summary" aria-label="Project identity">' +
      '<div class="empty pd-empty" role="status" aria-live="polite">loading project\u2026</div>' +
      "</section>";
  }
  const status = p.exists
    ? '<span class="ps-pill active">checkout ok</span>'
    : '<span class="ps-pill failed">checkout missing</span>';
  let html = '<section class="pd-section pd-summary" aria-label="Project identity">';
  html += '<div class="pd-ident"><span class="pd-name">' + escHtml(p.slug) +
    "</span>" + status + "</div>";
  html += '<dl class="pd-facts">';
  html += projectDashFact("Repo", p.repo || "\u2014");
  html += projectDashFact("Lead", p.lead || "\u2014");
  html += projectDashFact("Site", p.site || p.owner || "\u2014");
  if (p.scope) html += projectDashFact("Scope", p.scope);
  html += '<div class="pd-fact"><dt>Checkout</dt><dd class="pd-path" title="' +
    escHtml(p.path || "") + '">' +
    escHtml(p.exists ? (p.path || "available") : "missing") + "</dd></div>";
  html += "</dl></section>";
  return html;
}
function projectDashTaskRow(m, jump, slug) {
  const id = String((m && m.id) || "");
  const subject = String((m && m.subject) || id || "task");
  const agent = String((m && (m.recipient || m.agent)) || "");
  const state = String((m && m.state) || "");
  const when = m && (m.run_started_at || m.claimed_at || m.created_at);
  const bits = [];
  if (agent) bits.push('<span class="pd-agent">' + escHtml(agent) + "</span>");
  if (state) bits.push('<span class="pd-state">' + escHtml(state) + "</span>");
  const button = jump === "history"
    ? '<button type="button" class="ghost pd-jump" data-pd-history="' +
      escHtml(slug) + '" title="Open History filtered to this project">History</button>'
    : '<button type="button" class="ghost pd-jump" data-pd-follow="' +
      escHtml(id) + '" title="Open this task in Following">Follow</button>';
  return '<li class="pd-row"><span class="pd-subject" title="' + escHtml(subject) +
    '">' + escHtml(subject) + '</span><span class="pd-meta">' + bits.join("") +
    pdAgo(when, " ago") + "</span>" + button + "</li>";
}
function projectDashWaitingRow(m) {
  const id = String((m && m.id) || "");
  const subject = String((m && m.subject) || id || "task");
  const state = String((m && m.state) || "");
  const label = state === "dead" ? "blocked" : (state || "needs_input");
  const agent = String((m && (m.recipient || m.agent)) || "");
  const when = m && (m.created_at || m.updated_at);
  return '<li class="pd-row pd-wait-row"><span class="pd-subject" title="' +
    escHtml(subject) + '">' + escHtml(subject) + '</span><span class="pd-meta">' +
    (agent ? '<span class="pd-agent">' + escHtml(agent) + "</span>" : "") +
    '<span class="pd-state ' + escHtml(label) + '">' + escHtml(label) + "</span>" +
    pdAgo(when, " ago") + '</span><button type="button" class="ghost pd-jump"' +
    ' data-pd-follow="' + escHtml(id) + '" title="Open this task in Following">Open</button></li>';
}
function projectDashTasksHtml(slug, s) {
  let html = '<section class="pd-section pd-tasks" aria-label="Project tasks">';
  html += '<div class="pd-sec-head"><h3>Tasks</h3><span class="pd-counts">' +
    escHtml(s.running.length + " running \u00b7 " + s.queued.length + " queued") +
    '</span><button type="button" class="ghost pd-link" data-pd-panel="follow"' +
    ' title="Jump to the Following panel">Following</button>' +
    '<button type="button" class="ghost pd-link" data-pd-history="' + escHtml(slug) +
    '" title="Jump to History filtered to this project">History</button></div>';
  if (s.runningError) html += pdErrorHtml("Running tasks", s.runningError);
  if (s.queuedError) html += pdErrorHtml("Queued tasks", s.queuedError);
  html += '<h4 class="pd-subhead">Running</h4>';
  if (s.running.length) {
    html += '<ul class="pd-list">';
    s.running.forEach((m) => { html += projectDashTaskRow(m, "follow", slug); });
    html += "</ul>";
  } else {
    html += '<div class="empty pd-empty">No running tasks.</div>';
  }
  html += '<h4 class="pd-subhead">Queued</h4>';
  if (s.queued.length) {
    html += '<ul class="pd-list">';
    s.queued.forEach((m) => { html += projectDashTaskRow(m, "history", slug); });
    html += "</ul>";
  } else {
    html += '<div class="empty pd-empty">No queued tasks.</div>';
  }
  if (s.runningTotal > s.running.length || s.queuedTotal > s.queued.length) {
    html += '<div class="pd-more dim">showing ' +
      escHtml(s.running.length + "/" + s.runningTotal + " running, " +
              s.queued.length + "/" + s.queuedTotal + " queued") + "</div>";
  }
  html += "</section>";
  return html;
}
function projectDashWaitingHtml(s) {
  let html = '<section class="pd-section pd-waiting" aria-label="Waiting on you">';
  html += '<div class="pd-sec-head"><h3>Waiting on you</h3><span class="pd-counts">' +
    escHtml(String(s.waiting.length)) + "</span></div>";
  if (s.waitingError) html += pdErrorHtml("Waiting items", s.waitingError);
  if (s.waiting.length) {
    html += '<ul class="pd-list">';
    s.waiting.forEach((m) => { html += projectDashWaitingRow(m); });
    html += "</ul>";
  } else {
    html += '<div class="empty pd-empty">No needs_input or blocked items.</div>';
  }
  html += "</section>";
  return html;
}
function projectDashDocsHtml(slug, s) {
  const docs = s.project && Array.isArray(s.project.docs) ? s.project.docs : [];
  let html = '<section class="pd-section pd-docs" aria-label="Project docs">';
  html += '<div class="pd-sec-head"><h3>Docs</h3><span class="pd-counts">' +
    escHtml(String(docs.length) + " markdown") + "</span></div>";
  if (!docs.length) {
    html += '<div class="empty pd-empty">' +
      escHtml(s.project ? "No markdown docs found." : "Docs unavailable.") + "</div>";
    return html + "</section>";
  }
  const id = "pd-doc-" + slug.replace(/[^A-Za-z0-9_-]/g, "-");
  html += '<div class="pd-doc-controls"><label for="' + escHtml(id) +
    '">Doc</label><select class="select-ctl" id="' + escHtml(id) +
    '" data-pd-doc aria-label="Project doc">';
  docs.forEach((path) => {
    html += '<option value="' + escHtml(path) + '"' +
      (path === s.docPath ? " selected" : "") + ">" + escHtml(path) + "</option>";
  });
  html += '</select><span class="pd-doc-status dim" data-pd-doc-status role="status"' +
    ' aria-live="polite"></span></div>';
  html += '<article class="markdown pd-doc-body" data-pd-doc-body aria-label="' +
    escHtml("Doc " + (s.docPath || "")) + '"></article></section>';
  return html;
}
function projectDashMetricsHtml(slug, s) {
  let html = '<section class="pd-section pd-metrics" aria-label="Project metrics">';
  html += '<div class="pd-sec-head"><h3>Cost &amp; tasks</h3>' +
    '<label class="pd-window"><span class="dim">Window</span>' +
    '<select class="select-ctl" data-pd-days aria-label="Metrics window">';
  PD_DAYS.forEach((days) => {
    html += '<option value="' + days + '"' + (days === s.metricsDays ? " selected" : "") +
      ">" + days + "d</option>";
  });
  html += "</select></label></div>";
  if (s.metricsError) {
    return html + pdErrorHtml("Metrics", s.metricsError) + "</section>";
  }
  if (!s.metrics) {
    return html + '<div class="empty pd-empty">loading metrics\u2026</div></section>';
  }
  const projectRows = typeof metricsProjectRows === "function"
    ? metricsProjectRows(s.metrics) : [];
  const row = projectRows.filter((p) =>
    String(p.name || "").trim().toLowerCase() === slug.toLowerCase())[0] || null;
  const tasks = (typeof metricsTaskRows === "function" ? metricsTaskRows(s.metrics) : [])
    .filter((t) => String(t.project || "").trim().toLowerCase() === slug.toLowerCase());
  if (!row && !tasks.length) {
    return html + '<div class="empty pd-empty">No cost or task attribution for ' +
      escHtml(slug) + " in the last " + escHtml(String(s.metricsDays)) + "d.</div></section>";
  }
  const usd = row && row.estUsd != null
    ? (typeof formatUsd === "function" ? formatUsd(row.estUsd)
        : "$" + Number(row.estUsd).toFixed(4))
    : "\u2014";
  html += '<div class="pd-tiles">';
  html += '<div class="pd-tile"><span class="pd-tile-k">Tokens</span><span class="pd-tile-v">' +
    escHtml(row ? pdCount(row.total) : "\u2014") + "</span></div>";
  html += '<div class="pd-tile"><span class="pd-tile-k">Est. cost</span><span class="pd-tile-v">' +
    escHtml(usd) + "</span></div>";
  html += '<div class="pd-tile"><span class="pd-tile-k">Runs</span><span class="pd-tile-v">' +
    escHtml(row ? String(row.runs) : "0") + "</span></div>";
  html += '<div class="pd-tile"><span class="pd-tile-k">Tasks</span><span class="pd-tile-v">' +
    escHtml(row ? String(row.tasks) : String(tasks.length)) + "</span></div>";
  html += '<div class="pd-tile"><span class="pd-tile-k">Done / failed</span><span class="pd-tile-v">' +
    escHtml(row ? row.completed + " / " + row.failed : "\u2014") + "</span></div>";
  html += "</div>";
  if (row) {
    html += '<div class="pd-meta pd-token-meta">' +
      escHtml("input " + pdCount(row.input) + " \u00b7 output " + pdCount(row.output) +
              " \u00b7 cache read " + pdCount(row.cacheRead)) + "</div>";
  }
  if (tasks.length) {
    html += '<div class="pd-table-wrap"><table class="pd-table"><caption>Top tasks by tokens</caption>' +
      '<thead><tr><th scope="col">Task</th><th scope="col">Agent</th>' +
      '<th scope="col">Tokens</th><th scope="col">Runs</th><th scope="col">Duration</th>' +
      "</tr></thead><tbody>";
    tasks.slice(0, 5).forEach((t) => {
      const dur = t.duration && t.duration.timed && typeof formatDuration === "function"
        ? formatDuration(t.duration.p50) : "\u2014";
      html += '<tr><td class="pd-task-name" title="' + escHtml(t.name) + '">' +
        escHtml(t.name) + '</td><td>' + escHtml(t.agent || "\u2014") +
        '</td><td class="pd-num">' + escHtml(pdCount(t.total)) +
        '</td><td class="pd-num">' + escHtml(String(t.runs)) +
        '</td><td class="pd-num">' + escHtml(dur) + "</td></tr>";
    });
    html += "</tbody></table></div>";
  }
  html += "</section>";
  return html;
}
function projectDashServicesHtml(slug, s) {
  let html = '<section class="pd-section pd-services" aria-label="Project services">';
  html += '<div class="pd-sec-head"><h3>Services</h3></div>';
  if (s.servicesError) {
    return html + pdErrorHtml("Services", s.servicesError) + "</section>";
  }
  if (!s.services) {
    return html + '<div class="empty pd-empty">loading services\u2026</div></section>';
  }
  const project = s.services;
  const installed = projectServicesInstalledServices(project);
  if (!installed.length) {
    return html + '<div class="empty pd-empty">No installed services for this project.</div></section>';
  }
  const controllable = projectServicesControllable(project);
  const pending = Object.keys(s.servicesBusy || {}).some((k) => s.servicesBusy[k]);
  if (!controllable) {
    html += '<div class="ps-meta">Remote project \u00b7 controls disabled on this site</div>';
  }
  html += '<div class="ps-list pd-service-list">';
  installed.forEach((service) => {
    const key = projectServicesKey(project, service);
    const status = projectServicesStatus(service);
    const statusCls = PROJECT_SERVICE_STATUS.indexOf(status) >= 0 ? status : "unknown";
    const canAct = projectServicesCanAct(project, service);
    const serviceId = String(service.id || "");
    const unit = String(service.unit || service.id || "");
    const label = String(service.label || service.unit || service.id || "service");
    html += '<div class="ps-service pd-service" data-pd-service="' + escHtml(key) + '">' +
      '<span class="ps-service-label">' + escHtml(label) + "</span>" +
      '<span class="ps-service-unit">' + escHtml(unit) + "</span>" +
      '<span class="ps-pill ' + statusCls + '">' + escHtml(status) + "</span>" +
      (service.detail
        ? '<span class="ps-service-detail">' + escHtml(service.detail) + "</span>" : "");
    html += '<div class="ps-actions" role="group" aria-label="Service controls for ' +
      escHtml(label) + '">';
    PROJECT_SERVICE_ACTIONS.forEach((action) => {
      html += '<button type="button" data-pd-service-action="' + action + '"' +
        ' data-pd-service-id="' + escHtml(serviceId) + '" data-pd-unit="' + escHtml(unit) +
        '" data-pd-service-label="' + escHtml(label) + '" data-pd-key="' + escHtml(key) +
        '"' + (canAct && !pending ? "" : " disabled") +
        ' title="' + escHtml(action + " " + label) +
        '" aria-label="' + escHtml(action + " " + label) + '">' +
        escHtml(action[0].toUpperCase() + action.slice(1)) + "</button>";
    });
    html += "</div>";
    const error = s.servicesActionError[key];
    if (error) html += '<div class="ps-error" role="alert">' + escHtml(error) + "</div>";
    const confirm = s.servicesConfirm && s.servicesConfirm.key === key
      ? s.servicesConfirm : null;
    if (confirm) {
      html += '<div class="ps-confirm" role="group" aria-label="Confirm service action"' +
        ' data-pd-confirm-row="' + escHtml(key) + '">' +
        '<span class="ps-confirm-text" role="status">' +
        escHtml("Confirm " + confirm.action + " for " + slug + " \u00b7 " +
                confirm.label + "?") + "</span>" +
        '<button type="button" class="ps-confirm-go" data-pd-confirm="yes"' +
        (pending ? " disabled" : "") + ">Confirm " + escHtml(confirm.action) + "</button>" +
        '<button type="button" class="ghost" data-pd-confirm="no"' +
        (pending ? " disabled" : "") + ">Cancel</button></div>";
    }
    html += "</div>";
  });
  html += "</div>";
  const result = s.servicesResults[slug];
  if (result) {
    html += '<div class="ps-message ' + (result.ok ? "ok" : "bad") +
      '" role="status" aria-live="polite">' + escHtml(result.message) + "</div>";
  }
  html += "</section>";
  return html;
}
function projectDashPrsHtml(s, slug) {
  let html = '<section class="pd-section pd-prs" aria-label="Open pull requests">';
  html += '<div class="pd-sec-head"><h3>Open PRs</h3></div>';
  if (s.prsError) return html + pdErrorHtml("PRs", s.prsError) + "</section>";
  if (!s.prs) return html + '<div class="empty pd-empty">loading pull requests\u2026</div></section>';
  if (s.prs.error) {
    return html + '<div class="ps-message bad" role="alert">' +
      escHtml(String(s.prs.error)) + "</div></section>";
  }
  const open = Array.isArray(s.prs.open) ? s.prs.open : [];
  if (!open.length) {
    return html + '<div class="empty pd-empty">No open pull requests.</div></section>';
  }
  html += '<ul class="pd-list">';
  open.forEach((pr) => {
    const num = pr && pr.number != null ? pr.number : "?";
    const title = "#" + num + " " + String((pr && pr.title) || "");
    const url = typeof prSafeUrl === "function" ? prSafeUrl(pr && pr.url)
      : pdSafeUrl(pr && pr.url);
    const link = url
      ? '<a class="pr-link" href="' + escHtml(url) + '" target="_blank" rel="noopener">' +
        escHtml(title) + "</a>"
      : '<span class="pr-link">' + escHtml(title) + "</span>";
    const state = typeof prStateName === "function" ? prStateName(pr && pr.state)
      : String((pr && pr.state) || "open");
    const bits = [pr && pr.author ? String(pr.author) : "",
      typeof prAgeLabel === "function" ? prAgeLabel(pr && pr.age_hours) : ""].filter(Boolean);
    html += '<li class="pd-row pd-pr-row">' + link +
      '<span class="pr-meta">' + escHtml(bits.join(" \u00b7 ")) + "</span>" +
      '<span class="pr-chip ' + escHtml(state) + '">' + escHtml(state) + "</span></li>";
  });
  html += "</ul></section>";
  return html;
}
function projectDashRecentHtml(slug, s) {
  let html = '<section class="pd-section pd-recent" aria-label="Recent activity">';
  html += '<div class="pd-sec-head"><h3>Recent activity</h3><span class="pd-counts">' +
    escHtml(String(s.recent.length)) + '</span><button type="button" class="ghost pd-link"' +
    ' data-pd-history="' + escHtml(slug) + '" title="Open History filtered to this project">' +
    "History</button></div>";
  if (s.recentError) return html + pdErrorHtml("Recent activity", s.recentError) + "</section>";
  if (!s.recent.length) {
    return html + '<div class="empty pd-empty">No recent completed or failed tasks.</div></section>';
  }
  html += '<ul class="pd-list">';
  s.recent.forEach((m) => {
    const id = String((m && m.id) || "");
    const subject = String((m && m.subject) || id || "task");
    const state = String((m && m.state) || "");
    const agent = String((m && (m.recipient || m.agent)) || "");
    const when = m && (m.run_ended_at || m.completed_at || m.updated_at || m.created_at);
    html += '<li class="pd-row"><button type="button" class="ghost pd-link pd-subject-btn"' +
      ' data-pd-follow="' + escHtml(id) + '" title="Open in Following">' +
      escHtml(subject) + '</button><span class="pd-meta">' +
      (agent ? '<span class="pd-agent">' + escHtml(agent) + "</span>" : "") +
      (state ? '<span class="pd-state">' + escHtml(state) + "</span>" : "") +
      pdAgo(when, " ago") + "</span></li>";
  });
  html += "</ul></section>";
  return html;
}
function projectDashBodyHtml(slug, s) {
  if (!s.loadedAt && s.loading && !s.project) {
    return '<div class="empty pd-empty" role="status" aria-live="polite">loading dashboard\u2026</div>';
  }
  let html = projectDashSummaryHtml(s);
  html += projectDashTasksHtml(slug, s);
  html += projectDashWaitingHtml(s);
  html += projectDashDocsHtml(slug, s);
  html += projectDashMetricsHtml(slug, s);
  html += projectDashServicesHtml(slug, s);
  html += projectDashPrsHtml(s, slug);
  html += projectDashRecentHtml(slug, s);
  html += '<div class="pd-foot"><button type="button" class="ghost pd-remove-bottom"' +
    ' data-pd-remove="' + escHtml(slug) + '" aria-label="Remove the ' + escHtml(slug) +
    ' project dashboard">Remove dashboard</button></div>';
  return html;
}
function fillProjectDashDoc(slug, s, docBody) {
  if (!docBody) return;
  const host = docBody.closest ? docBody.closest(".pd-body") : null;
  const status = host && host.querySelector
    ? host.querySelector("[data-pd-doc-status]") : null;
  const setStatus = (text) => { if (status) status.textContent = text || ""; };
  docBody.innerHTML = "";
  if (s.docLoading) {
    docBody.textContent = "loading\u2026";
    setStatus("loading" + (s.docPath ? " " + s.docPath : "") + "\u2026");
    return;
  }
  if (s.docError) {
    docBody.textContent = "could not read " + (s.docPath || "doc") + ": " + s.docError;
    setStatus("error");
    return;
  }
  const data = s.docData;
  if (!data) {
    docBody.textContent = "Select a doc to read.";
    setStatus("");
    return;
  }
  if (data.format === "text") {
    docBody.classList.add("pb-text");
    const pre = document.createElement("pre");
    pre.className = "pb-text";
    pre.textContent = data.content || "";
    docBody.appendChild(pre);
  } else {
    // Server-rendered from escaped text only; doc HTML is never trusted raw.
    docBody.innerHTML = data.html || "";
  }
  const meta = [data.path || s.docPath, (data.bytes != null ? data.bytes : 0) + " bytes"];
  if (data.truncated) meta.push("truncated");
  setStatus(meta.join(" \u00b7 "));
}
function renderProjectDashboard(slug, opts) {
  const clean = projectDashSlug(slug);
  const el = projectDashEl(clean);
  if (!el) return;
  const box = el.querySelector ? el.querySelector(".pd-body") : null;
  if (!box) return;
  const s = projectDashStateFor(clean);
  const o = opts || {};
  if (o.silent && typeof document !== "undefined" && document.activeElement &&
      box.contains && box.contains(document.activeElement)) {
    return;
  }
  const prev = box.querySelector ? box.querySelector("[data-pd-doc-body]") : null;
  const docScroll = prev ? prev.scrollTop : 0;
  box.innerHTML = projectDashBodyHtml(clean, s);
  const docBody = box.querySelector ? box.querySelector("[data-pd-doc-body]") : null;
  if (docBody) {
    fillProjectDashDoc(clean, s, docBody);
    if (docScroll) docBody.scrollTop = docScroll;
  }
}
// ---- Dashboard interactions ----------------------------------------------
function focusProjectFollow() {
  const id = "follow";
  if (typeof selectDockPanel === "function") selectDockPanel(id);
  else if (typeof showPanel === "function") showPanel(id);
  const el = typeof panelEl === "function" ? panelEl(id) : $("#follow-dock");
  if (el && el.scrollIntoView) {
    try { el.scrollIntoView({ block: "nearest" }); } catch (e) { /* ignore */ }
  }
}
function jumpProjectFollow(messageId) {
  if (!messageId) return;
  if (typeof openMessage === "function") openMessage(messageId).catch(() => {});
  focusProjectFollow();
}
function jumpProjectHistory(slug) {
  const clean = projectDashSlug(slug);
  if (!clean) return;
  if (typeof historySetPrefs === "function") historySetPrefs({ project: clean });
  if (typeof selectDockPanel === "function") selectDockPanel("history");
  else if (typeof showPanel === "function") showPanel("history");
}
function projectDashServicePick(slug, btn) {
  const s = projectDashStateFor(slug);
  if (btn.disabled) return;
  if (Object.keys(s.servicesBusy || {}).some((k) => s.servicesBusy[k])) return;
  const key = btn.getAttribute("data-pd-key") || "";
  const action = btn.getAttribute("data-pd-service-action") || "";
  const unit = btn.getAttribute("data-pd-unit") || "";
  const service = btn.getAttribute("data-pd-service-id") || "";
  const label = btn.getAttribute("data-pd-service-label") || unit;
  if (!key || PROJECT_SERVICE_ACTIONS.indexOf(action) < 0 || (!unit && !service)) return;
  s.servicesConfirm = { key: key, action: action, unit: unit, service: service, label: label };
  s.servicesActionError[key] = "";
  renderProjectDashboard(slug);
  const el = projectDashEl(slug);
  const go = el && el.querySelector ? el.querySelector(".ps-confirm-go") : null;
  if (go && go.focus) go.focus();
}
function projectDashServiceConfirm(slug, yes) {
  const s = projectDashStateFor(slug);
  const c = s.servicesConfirm;
  if (!c) return;
  if (!yes) {
    s.servicesConfirm = null;
    renderProjectDashboard(slug);
    return;
  }
  if (Object.keys(s.servicesBusy || {}).some((k) => s.servicesBusy[k])) return;
  const key = c.key;
  s.servicesBusy[key] = true;
  s.servicesConfirm = null;
  s.servicesActionError[key] = "";
  renderProjectDashboard(slug);
  const body = { project: slug, unit: c.unit, action: c.action, confirm: true };
  if (c.service) body.service = c.service;
  post(PROJECT_SERVICES_ACTION_API, body).then(async (result) => {
    s.servicesBusy[key] = false;
    delete s.servicesActionError[key];
    const status = result && result.status != null
      ? String(typeof result.status === "object"
          ? (result.status.status || "") : result.status) : "";
    const message = result && result.message ? String(result.message)
      : c.action + " ok for " + c.label + (status ? " \u00b7 now " + status : "");
    s.servicesResults[slug] = { ok: true, message: message };
    await reloadProjectDashboardServices(slug);
    const latest = s.services;
    const match = latest && Array.isArray(latest.services)
      ? latest.services.filter((svc) =>
          (c.service ? svc.id === c.service : false) || (svc.unit || svc.id) === c.unit)[0]
      : null;
    if (match && match.status) {
      s.servicesResults[slug] = { ok: true,
        message: message + " \u00b7 now " + projectServicesStatus(match) };
    }
    renderProjectDashboard(slug);
  }).catch((err) => {
    s.servicesBusy[key] = false;
    s.servicesActionError[key] = pdError(err);
    renderProjectDashboard(slug);
  });
}
function cancelProjectDashServiceConfirm() {
  let changed = false;
  Object.keys(projectDashState).forEach((slug) => {
    const s = projectDashState[slug];
    if (s && s.servicesConfirm) {
      s.servicesConfirm = null;
      changed = true;
      renderProjectDashboard(slug);
    }
  });
  return changed;
}
function projectDashClick(slug, ev) {
  const target = ev.target && ev.target.closest ? ev.target.closest("button") : null;
  if (!target) return;
  if (target.getAttribute("data-pd-remove") != null) {
    removeProjectDashboard(slug);
    return;
  }
  if (target.getAttribute("data-pd-follow") != null) {
    jumpProjectFollow(target.getAttribute("data-pd-follow"));
    return;
  }
  if (target.getAttribute("data-pd-history") != null) {
    jumpProjectHistory(target.getAttribute("data-pd-history"));
    return;
  }
  if (target.getAttribute("data-pd-panel") === "follow") {
    focusProjectFollow();
    return;
  }
  if (target.getAttribute("data-pd-service-action") != null) {
    projectDashServicePick(slug, target);
    return;
  }
  if (target.getAttribute("data-pd-confirm") != null) {
    projectDashServiceConfirm(slug, target.getAttribute("data-pd-confirm") === "yes");
  }
}
function initProjectDashboards() {
  ensureProjectDashPanels();
  projectDashPanelIds().forEach((id) => {
    const slug = projectDashOf(id);
    if (slug) loadProjectDashboard(slug, { silent: true });
  });
  const chip = $("#pb-dash-chip");
  if (chip && chip.addEventListener) {
    chip.addEventListener("dragstart", (ev) => {
      startProjectDashSpawnDrag(ev, currentProjectDashSlug(), chip);
    });
    chip.addEventListener("dragend", () => {
      dashSpawnDragId = null;
      if (typeof endChipDrag === "function") endChipDrag();
    });
    chip.addEventListener("click", (ev) => {
      if (ev && ev.preventDefault) ev.preventDefault();
      toggleProjectDashChooser();
    });
    chip.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter" || ev.key === " ") {
        ev.preventDefault();
        toggleProjectDashChooser();
      } else if (ev.key === "Escape") {
        closeProjectDashChooser();
      }
    });
  }
  const left = $("#left");
  if (left && left.addEventListener) {
    // The active workspace itself is a valid destination for a dashboard
    // spawner drag (a drop outside every box lands in the workspace box).
    left.addEventListener("dragover", (ev) => {
      if (!dashSpawnDragId || typeof dockDragId === "undefined" || !dockDragId) return;
      if (ev.target && ev.target.closest && ev.target.closest(".box")) return;
      if (ev.preventDefault) ev.preventDefault();
      if (ev.dataTransfer) ev.dataTransfer.dropEffect = "move";
    });
    left.addEventListener("drop", (ev) => {
      if (!dashSpawnDragId || typeof dockDragId === "undefined" || !dockDragId) return;
      if (ev.target && ev.target.closest && ev.target.closest(".box")) return;
      const id = dockDragId;
      if (ev.preventDefault) ev.preventDefault();
      if (ev.stopPropagation) ev.stopPropagation();
      if (typeof clearDropMarks === "function") clearDropMarks();
      if (typeof spawnProjectDashboardByDrag === "function") {
        spawnProjectDashboardByDrag(id, null);
      }
      clearProjectDashSpawnDrag();
    });
  }
  if (typeof document !== "undefined" && document.addEventListener) {
    document.addEventListener("click", (ev) => {
      if (!projectDashChooserSlug) return;
      const host = $("#pb-dash");
      if (host && ev.target && host.contains && host.contains(ev.target)) return;
      closeProjectDashChooser();
    });
    document.addEventListener("keydown", (ev) => {
      if (ev.key !== "Escape") return;
      if (projectDashChooserSlug) {
        closeProjectDashChooser();
        if (chip && chip.focus) chip.focus();
      }
      cancelProjectDashServiceConfirm();
    });
  }
  const picker = $("#pb-project");
  updateProjectDashControl(picker ? picker.value : "");
  if (!projectDashPollTimer && typeof setInterval === "function") {
    projectDashPollTimer = setInterval(refreshVisibleProjectDashboards, 10000);
  }
}
// --8<-- end project-dashboard:panel
