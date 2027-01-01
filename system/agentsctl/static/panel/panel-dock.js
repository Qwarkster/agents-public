function loadDock() {
  let migrated = false;
  try {
    const raw = JSON.parse(localStorage.getItem(DOCK_KEY) || "null");
    if (typeof discoverProjectDashIds === "function") {
      DOCK_PROJECT_DASHES = discoverProjectDashIds(raw);
    }
    if (!raw || typeof raw !== "object") {
      // Fresh browser: seed the box-only layout so the panel is never blank.
      // The seed also includes the panels introduced after 1.0 that a stored
      // payload has to opt into (Notes); see applyDefaultBoxes().
      dock.notesSeen = true;
      dock.projectServicesSeen = true; dock.routinesSeen = true;
      if (applyDefaultBoxes()) saveDock();
      return;
    }
    // The Projects panel is retired: its id is no longer a known panel, so the
    // normalisers below drop it from order, placement, boxParent, hidden and
    // hiddenWs, and a container that held only it is pruned. Flag the rewrite
    // explicitly so the cleaned payload is saved even when the retired id
    // appeared only in placement or a hide map.
    const retiredProjects = "projects";
    const retiredKeys = (raw.selected === retiredProjects) ||
      (Array.isArray(raw.order) && raw.order.indexOf(retiredProjects) >= 0) ||
      (raw.placement && typeof raw.placement === "object" &&
        Object.prototype.hasOwnProperty.call(raw.placement, retiredProjects)) ||
      (raw.boxParent && typeof raw.boxParent === "object" &&
        Object.prototype.hasOwnProperty.call(raw.boxParent, retiredProjects)) ||
      (raw.hidden && typeof raw.hidden === "object" &&
        Object.prototype.hasOwnProperty.call(raw.hidden, retiredProjects)) ||
      (raw.hiddenWs && typeof raw.hiddenWs === "object" &&
        WORKSPACES.some((ws) => raw.hiddenWs[ws] &&
          typeof raw.hiddenWs[ws] === "object" &&
          Object.prototype.hasOwnProperty.call(raw.hiddenWs[ws], retiredProjects)));
    if (retiredKeys) migrated = true;
    if (WORKSPACES.indexOf(raw.workspace) >= 0) {
      dock.workspace = raw.workspace;
    } else if (raw.workspace) { dock.workspace = "w1"; migrated = true; }
    // Layout containers are additive state: an old payload simply has none.
    dock.boxes = normaliseBoxes(raw.boxes);
    dock.boxPlacement = {};
    dock.boxWidth = {};
    dock.boxes.forEach((id) => {
      dock.boxPlacement[id] =
        workspaceById(raw.boxPlacement && raw.boxPlacement[id]);
      dock.boxWidth[id] = composeWidthValue(raw.boxWidth && raw.boxWidth[id]);
    });
    dock.boxParent = normaliseBoxParents(raw.boxParent, dock.boxes);
    if (Array.isArray(raw.order)) {
      // A stored order can repeat an id (a hand-edited payload, or one written
      // before the order was guaranteed unique). Keep the first slot of each
      // panel: the paint is keyed by panel id, so the repeat is invisible on
      // the panel's own workspace but dockOrder() walks the order as sections,
      // which emitted one menu chip per repeat on the other three (2026-11-28
      // human report: duplicated chips on workspaces 2, 3, 4).
      const stored = raw.order.filter((id) =>
        PANELS.includes(id) ||
        (typeof isProjectDashId === "function" && isProjectDashId(id)));
      const seen = [];
      stored.forEach((id) => { if (seen.indexOf(id) < 0) seen.push(id); });
      PANELS.forEach((id) => { if (seen.indexOf(id) < 0) seen.push(id); });
      if (seen.length !== stored.length) migrated = true;
      dock.order = seen;
    }
    if (typeof projectDashPanelIds === "function") {
      const extra = projectDashPanelIds().filter((id) => dock.order.indexOf(id) < 0);
      if (extra.length) { dock.order = dock.order.concat(extra); migrated = true; }
    }
    if (Number.isInteger(raw.composeAt)) {
      dock.composeAt = Math.max(0, Math.min(dock.order.length, raw.composeAt));
    }
    // Container renames and slots are additive state: an old payload has
    // neither, so a box keeps its default title and joins the tail. Slots are
    // read against the restored panel order, so they stay inside it.
    dock.boxTitle = normaliseBoxTitles(raw.boxTitle, dock.boxes);
    dock.boxAt = normaliseBoxSlots(raw.boxAt, dock.boxes, dock.order.length);
    // Preferences added after 1.0 are additive: an old payload with no key
    // keeps the default instead of being migrated or reset. Legacy
    // followPlace/followSide (and followFlip before it) are ignored on
    // purpose: the console stands alone now, so an old value must fall back
    // to the default instead of moving a panel that no longer has an
    // above/below or left/right variant. A legacy heights map is ignored too:
    // heights were dropped with the toggle, so every panel loads full height.
    if (raw.followWidth !== undefined) dock.followWidth = composeWidthValue(raw.followWidth);
    // Per-workspace active PR tab: only workspace keys with a string value are
    // restored, so a hand-edited payload cannot point a tab at nothing.
    if (raw.prTab && typeof raw.prTab === "object") {
      WORKSPACES.forEach((ws) => {
        if (typeof raw.prTab[ws] === "string") dock.prTab[ws] = raw.prTab[ws];
      });
    }
    // Height state was dropped with the toggle: a payload that still carries
    // a heights map is rewritten once without it, so no half height can
    // survive a reload.
    if ("heights" in raw) migrated = true;
    // Placement is the partition. A modern payload stores it; an older one
    // stored overlapping workspace panel sets, which migrate to first-wins.
    if (raw.placement && typeof raw.placement === "object") {
      dock.placement = normalisePlacement(raw.placement);
    } else if (raw.hiddenWs && typeof raw.hiddenWs === "object") {
      dock.placement = legacyPlacement();
      migrated = true;
    }
    // A container member's home is the container's workspace. A stale payload
    // could hold a boxParent on one workspace and the panel's placement on
    // another; panelVisible() then hid the member while the box still painted
    // its header, so the slot looked empty (2026-11-28 human report). Repair
    // the pair on load instead of waiting for the next drop.
    Object.keys(dock.boxParent || {}).forEach((id) => {
      const ws = dock.boxPlacement[dock.boxParent[id]];
      if (ws && dock.placement[id] !== ws) {
        dock.placement[id] = ws;
        migrated = true;
      }
    });
    // A saved payload can name a panel this build retired (the Result dock
    // panel, later Projects). normaliseBoxParents() drops the unknown id; if
    // the container held nothing else, drop the now-empty container too
    // instead of painting an empty pane in the dock.
    if (raw.boxParent && typeof raw.boxParent === "object") {
      const rawBoxes = {};
      Object.keys(raw.boxParent).forEach((pid) => {
        const box = String(raw.boxParent[pid] == null ? "" : raw.boxParent[pid]);
        rawBoxes[box] = true;
      });
      const liveBoxes = {};
      Object.keys(dock.boxParent || {}).forEach((pid) => {
        liveBoxes[dock.boxParent[pid]] = true;
      });
      const orphans = (dock.boxes || []).filter((id) => rawBoxes[id] && !liveBoxes[id]);
      if (orphans.length) {
        dock.boxes = dock.boxes.filter((id) => orphans.indexOf(id) < 0);
        orphans.forEach((id) => {
          delete dock.boxPlacement[id];
          delete dock.boxWidth[id];
          if (dock.boxAt) delete dock.boxAt[id];
          if (dock.boxTitle) delete dock.boxTitle[id];
        });
        migrated = true;
      }
    }
    if (raw.hiddenWs && typeof raw.hiddenWs === "object") {
      WORKSPACES.forEach((ws) => { dock.hiddenWs[ws] = normaliseHidden(raw.hiddenWs[ws]); });
    } else if (raw.hidden && typeof raw.hidden === "object") {
      // The pre-workspace payload had one hidden map: keep each hidden panel
      // hidden in the workspace it actually landed in.
      const legacyHidden = normaliseHidden(raw.hidden);
      Object.keys(legacyHidden).forEach((id) => {
        dock.hiddenWs[panelWorkspace(id)][id] = true;
      });
      migrated = true;
    }
    // A hide is meaningful only inside the workspace that owns the panel:
    // placement is a single home, so a flag recorded anywhere else is orphaned
    // state from an older partition. Drop it instead of moving it, because a
    // moved flag hides the panel on its home and suppresses its tab, leaving
    // only the Add Panel menu chip as the entry point.
    const kept = { w1: {}, w2: {}, w3: {}, w4: {} };
    WORKSPACES.forEach((ws) => {
      Object.keys(dock.hiddenWs[ws] || {}).forEach((id) => {
        if (panelWorkspace(id) !== ws) { migrated = true; return; }
        kept[ws][id] = true;
      });
    });
    dock.hiddenWs = kept;
    // The logs section is introduced without a visible panel. `logsSeen`
    // marks a payload written after the section joined the dock set, so a
    // human who later shows it keeps that choice across reloads. A payload
    // that stacks Logs in a container already made that choice: reading only
    // the flag painted the box header with an invisible member on every
    // reload (2026-11-28 human report).
    dock.logsSeen = raw.logsSeen === true ||
                    !!(raw.boxParent && raw.boxParent.logs);
    // Notes follows the same rule: a payload written before the panel existed
    // has neither flag nor membership, so its box seed (rev < 3 only) leaves
    // Notes out and the Add Panel menu offers it. A stored membership is the
    // human's opt-in already.
    dock.notesSeen = raw.notesSeen === true ||
                     !!(raw.boxParent && raw.boxParent.notes);
    // Project services follows the same one-time opt-in rule as Notes: a
    // payload written before the panel existed has no flag and no membership,
    // so the seed leaves it in the Add Panel menu until the human adds it.
    dock.projectServicesSeen = raw.projectServicesSeen === true ||
                               !!(raw.boxParent &&
                                  raw.boxParent["project-services"]);
    // Tools is introduced hidden like Logs: a stored flag or a container
    // membership is the human's opt-in; every other payload keeps it in the
    // Add Panel menu until it is added.
    dock.toolsSeen = raw.toolsSeen === true ||
                     !!(raw.boxParent && raw.boxParent.tools);
    dock.routinesSeen = raw.routinesSeen === true || // same opt-in as tools
                        !!(raw.boxParent && raw.boxParent.routines);
    // A stored selection is never restored. Choosing a chip paints the panel,
    // so a persisted id could only re-mark a chip after the panel moved away
    // from this workspace: History is off workspace 1 by default, so a stale
    // `selected: "history"` kept its pull tab outlined on every reload while
    // its siblings stayed neutral (2026-11-28 human report). A payload that
    // still carries one is rewritten once, like any other retired key.
    dock.selected = "";
    if (raw.selected) migrated = true;
    // One-time repair for payloads written before rev 2: a stale Outbox hide
    // survived the enable/disable workaround, so workspace 1 had no outbox
    // entry. Unhide it here instead of asking the human to toggle elsewhere.
    const dockRev = typeof DOCK_REV === "number" ? DOCK_REV : 4;
    if ((raw.rev || 0) < dockRev &&
        dock.hiddenWs[panelWorkspace("outbox")].outbox) {
      delete dock.hiddenWs[panelWorkspace("outbox")].outbox;
      // Workspace 1 is the outbox's default home and where the human looks for
      // it; rev-1 payloads could leave it hidden on another workspace.
      dock.placement.outbox = DEFAULT_PLACEMENT.outbox;
      migrated = true;
    }
    // Rev 3, box-only layout. A payload from before containers existed has no
    // boxParent at all, so every panel would drop out of the paint with
    // nothing to drag it back into: box it once, in its stored order, so the
    // upgrade is a visible layout rather than an empty panel. Payloads that
    // already carry the container model are left alone - an unboxed id there
    // stays stored (placement, order slot, hide) but is not painted, and its
    // Add Panel menu chip is the way back. A later rev only stamps the payload:
    // human may have removed every container on purpose, so no revision bump
    // may re-seed a layout. Stamping the current rev keeps the pass idempotent.
    if ((raw.rev || 0) < dockRev) {
      if ((raw.rev || 0) < 3) applyDefaultBoxes();
      // The rev stamp itself needs one write, so the next load is silent.
      migrated = true;
    }
    // A hide flag left by an older payload, or by a desktop close click, must
    // survive: the Add Panel menu offers the hidden panel as a chip (2026-11-29),
    // so placement and the hide map both decide what a workspace shows.
    dock.hidden = dock.hiddenWs[dock.workspace] || {};
  } catch (e) { /* localStorage blocked: defaults are fine */ }
  if (migrated) saveDock();
}
function saveDock() {
  dock.hiddenWs[dock.workspace] = dock.hidden;
  if (typeof DOCK_REV === "number") dock.rev = DOCK_REV;
  // The selection is an activation, not layout: the payload is written with it
  // empty (the in-memory id stays) so a reload can never bring a
  // chosen-looking chip back.
  const payload = Object.assign({}, dock, { selected: "" });
  try { localStorage.setItem(DOCK_KEY, JSON.stringify(payload)); } catch (e) { /* ignore */ }
}
// A panel renders only on the one workspace that owns it, and only when it is
// not hidden there. Send work follows the same rule, so hiding it removes it
// from the UI on every workspace. Logs is not special-cased here: it paints
// only as a container member, and the default seed leaves it unboxed until the
// human opts in, so membership already answers "did they ask for it?".
function panelVisible(hidden, id, workspace) {
  return panelWorkspace(id) === workspaceById(workspace || dock.workspace) &&
         !hidden[id];
}
// The one paint condition: a panel paints only as a member of a container on
// the workspace that owns it, while its workspace hide map says it is visible.
// Send work has no container slot of its own and paints on the workspace/hide
// rule alone. applyDock() and the Add Panel menu both read this, so "already
// on screen" and "offered as addable" cannot disagree (2026-11-29).
function panelPaintsHere(id) {
  if (!panelVisible(dock.hidden, id)) return false;
  return id === COMPOSE || !!boxForPanel(id);
}
// A panel whose data loaders may run now: painted on the active workspace, or
// the selected page while the mobile swipe shell is active.
function panelOnScreen(id) {
  try {
    if (typeof mobileShell !== "undefined" && mobileShell && mobileShell.on) {
      return mobileShell.selected === id;
    }
  } catch (e) { /* mobileShell is still in its TDZ during early boot */ }
  return panelPaintsHere(id);
}
// ---- Layout containers ("boxes") ---------------------------------------
// A box is a dock section that stacks other sections in a column. Boxes are
// not singleton: any workspace may hold any number of them, and they coexist
// with plain full-height panels. Membership lives in boxParent, so a panel
// keeps one home workspace and at most one container on it.
// --8<-- dock-boxes:pure
const BOX_ID = /^box[0-9]+$/;
function boxIsContainer(id) {
  return BOX_ID.test(String(id == null ? "" : id));
}
function normaliseBoxes(raw) {
  const out = [];
  if (Array.isArray(raw)) {
    raw.forEach((id) => {
      const value = String(id == null ? "" : id);
      if (boxIsContainer(value) && out.indexOf(value) < 0) out.push(value);
    });
  }
  return out;
}
function normaliseBoxParents(raw, boxes) {
  const out = {};
  if (raw && typeof raw === "object") {
    Object.keys(raw).forEach((pid) => {
      const box = String(raw[pid] == null ? "" : raw[pid]);
      // Send work is a stack member like any other panel: it is dropped here
      // only when its container is gone, never on its own identity. A dynamic
      // project dashboard id is a normal member too.
      if ((WORKSPACE_PANELS.indexOf(pid) >= 0 ||
           (typeof isProjectDashId === "function" && isProjectDashId(pid))) &&
          boxes.indexOf(box) >= 0) {
        out[pid] = box;
      }
    });
  }
  return out;
}
// A container's label: the human rename when one is stored, otherwise the
// generated "Box N". A stored key wins even when its value is empty: a blank
// title is a choice the human made, not a missing one, so it must survive
// saveDock()/reload instead of silently reverting to the default.
function boxTitleDefault(id) { return "Box " + String(id == null ? "" : id).slice(3); }
function normaliseBoxTitles(raw, boxes) {
  const out = {};
  if (raw && typeof raw === "object") {
    Object.keys(raw).forEach((id) => {
      if (boxes.indexOf(id) < 0) return;
      // A null/undefined value is how an unset key reads: nothing to store.
      if (raw[id] == null) return;
      const value = String(raw[id]).trim().slice(0, 60);
      // Only the generated default is dropped, because "no key" already
      // paints it. An empty value is kept as a present key (explicit blank).
      if (value === boxTitleDefault(id)) return;
      out[id] = value;
    });
  }
  return out;
}
function normaliseBoxSlots(raw, boxes, panels) {
  const out = {};
  const max = Math.max(0, Number(panels) || 0);
  if (raw && typeof raw === "object") {
    Object.keys(raw).forEach((id) => {
      if (boxes.indexOf(id) < 0) return;
      const value = Number(raw[id]);
      if (!Number.isFinite(value)) return;
      out[id] = Math.max(0, Math.min(max, Math.round(value)));
    });
  }
  return out;
}
function boxTitle(id) {
  // Presence, not truthiness: an explicit "" must beat the default here, or
  // a cleared title would repaint as "Box N" on the very next render.
  const titles = dock.boxTitle;
  if (titles && Object.prototype.hasOwnProperty.call(titles, id)) {
    return String(titles[id] == null ? "" : titles[id]);
  }
  return boxTitleDefault(id);
}
// The name every spoken string falls back on: a blank title renders as no
// visible text, but screen readers, tooltips and drag-over wording still need
// a name, so they read "Box N" instead of a dangling prefix.
function boxTitleSpoken(id) { return boxTitle(id) || boxTitleDefault(id); }
function boxForPanel(id) {
  const box = dock.boxParent && dock.boxParent[id];
  return box && (dock.boxes || []).indexOf(box) >= 0 ? box : null;
}
function boxWorkspace(id) {
  const ws = dock.boxPlacement && dock.boxPlacement[id];
  return workspaceById(ws);
}
function workspaceBoxes(wsId) {
  const ws = workspaceById(wsId);
  return (dock.boxes || []).filter((id) => boxWorkspace(id) === ws);
}
function panelsInBox(box, order) {
  return (order || dock.order).filter((pid) => boxForPanel(pid) === box);
}
function boxWidth(id) {
  return composeWidthValue((dock.boxWidth || {})[id]);
}
function nextBoxId() {
  let n = 1;
  (dock.boxes || []).forEach((id) => {
    const v = Number(String(id).slice(3));
    if (Number.isFinite(v) && v >= n) n = v + 1;
  });
  return "box" + n;
}
// A panel paints only as a container member, so every path that reveals one
// needs a container on that workspace. Reuse the workspace's first box (the
// stored order decides where the member lands inside it) and create one only
// when the workspace has none.
function ensureBoxFor(wsId) {
  const ws = workspaceById(wsId);
  const existing = workspaceBoxes(ws)[0];
  if (existing) return existing;
  const id = nextBoxId();
  dock.boxes = (dock.boxes || []).concat([id]);
  dock.boxPlacement[id] = ws;
  dock.boxWidth[id] = "flex";
  dock.boxAt = dock.boxAt || {};
  dock.boxAt[id] = 0;
  return id;
}
// The stored order plus Send work at its slot. This mirrors dockOrder(), but
// the seed lives in the container block so it can be exercised on its own.
function boxSeedSequence() {
  const seq = (dock.order || []).slice();
  const at = Math.max(0, Math.min(seq.length, dock.composeAt || 0));
  seq.splice(at, 0, COMPOSE);
  return seq;
}
// The rev-3 default layout, also used as the seed for a fresh browser: one
// container per workspace holding that workspace's panels in the current dock
// order, so nothing is left without a box and no workspace opens blank. Send
// work is the one non-panel section: it keeps its own dock slot (the human's
// side-by-side composer), and a human may still drag it into a container.
// Hide flags and placement are untouched - a hidden member stays hidden inside
// its container. Only a payload with no containers is boxed; a payload that
// already has boxes keeps its unboxed panels in the unrendered state, listed
// in the Add Panel menu so a chip can drag them back.
function applyDefaultBoxes() {
  if ((dock.boxes || []).length) return false;
  WORKSPACES.forEach((ws) => {
    // Logs is introduced hidden: the seed must not box a panel the human never
    // opted into, or a fresh browser would paint a box member nobody asked
    // for. `logsSeen` is the gate; an unboxed Logs stays reachable from the
    // Add Panel menu. Notes uses the same gate for the opposite case: a fresh
    // browser seeds it (notesSeen is set when there is no stored payload), but
    // a layout written before the panel existed keeps it in the menu.
    const members = boxSeedSequence().filter((id) =>
      id !== COMPOSE && !(id === "logs" && !dock.logsSeen) &&
      !(id === "notes" && !dock.notesSeen) &&
      !(id === "project-services" && !dock.projectServicesSeen) &&
      !(id === "tools" && !dock.toolsSeen) && !(id === "routines" && !dock.routinesSeen) &&
      panelWorkspace(id) === ws && !boxForPanel(id));
    if (!members.length) return;
    const id = nextBoxId();
    dock.boxes = (dock.boxes || []).concat([id]);
    dock.boxPlacement[id] = ws;
    dock.boxWidth[id] = "flex";
    dock.boxAt = dock.boxAt || {};
    dock.boxAt[id] = 0;
    members.forEach((pid) => { dock.boxParent[pid] = id; });
  });
  return (dock.boxes || []).length > 0;
}
function addBox(wsId) {
  const id = nextBoxId();
  dock.boxes = (dock.boxes || []).concat([id]);
  dock.boxPlacement[id] = workspaceById(wsId);
  dock.boxWidth[id] = "flex";
  saveDock();
  applyDock();
  return id;
}
// Dropping a panel into a box gives the panel that box's workspace: a box is
// a placement like any other, and a panel has exactly one home. Like every
// other drag path this writes membership/order only; the selected panel
// (dock.selected) is untouched, so a drop inserts without changing what is
// selected.
function movePanelIntoBox(panelId, boxId) {
  const known = WORKSPACE_PANELS.indexOf(panelId) >= 0 ||
    (typeof isProjectDashId === "function" && isProjectDashId(panelId));
  if (!known) return false;
  // Send work is a dock section that lives outside #left, but it stacks like
  // any other panel: the container is one home, so the single composer node
  // moves (draft intact) and the one-workspace cap still holds.
  if (!dock.boxes || dock.boxes.indexOf(boxId) < 0) return false;
  // A project-dashboard spawner drag carries a provisional id: the drop
  // creates the dashboard here, or reveals the one dashboard the project
  // already has instead of ever creating a second.
  if (typeof isProjectDashId === "function" && isProjectDashId(panelId) &&
      typeof dashSpawnDragId !== "undefined" && dashSpawnDragId === panelId &&
      typeof spawnProjectDashboardByDrag === "function") {
    return spawnProjectDashboardByDrag(panelId, boxId);
  }
  dock.boxParent[panelId] = boxId;
  dock.placement[panelId] = boxWorkspace(boxId);
  WORKSPACES.forEach((ws) => { delete dock.hiddenWs[ws][panelId]; });
  delete dock.hidden[panelId];
  // A drop is a reveal: if the boot load failed or the panel was hidden while
  // a source appeared, fill it now instead of offering an empty slot.
  if (panelId === "logs" && typeof ensureLogsLoaded === "function") {
    ensureLogsLoaded();
  }
  if (panelId === "project-services") dock.projectServicesSeen = true;
  if (panelId === "tools") dock.toolsSeen = true; if (panelId === "routines") dock.routinesSeen = true;
  saveDock();
  applyDock();
  return true;
}
// Closing a container unboxes its members instead of refusing: each panel keeps
// its workspace, order slot and hide flag and becomes reachable again from the
// Add Panel menu (the menu is the add/drag entry point while unboxed) so it can
// be dragged into another container. Nothing is deleted or hidden, so a
// populated container is as removable as an empty one (2026-11-28 human
// report).
function removeBox(boxId) {
  if (!dock.boxes || dock.boxes.indexOf(boxId) < 0) return false;
  // Membership is read off boxParent: the composer is not in dock.order, and a
  // box that holds only Send work is still populated.
  Object.keys(dock.boxParent || {}).forEach((pid) => {
    if (dock.boxParent[pid] === boxId) delete dock.boxParent[pid];
  });
  dock.boxes = dock.boxes.filter((id) => id !== boxId);
  delete dock.boxPlacement[boxId];
  delete dock.boxWidth[boxId];
  if (dock.boxAt) delete dock.boxAt[boxId];
  if (dock.boxTitle) delete dock.boxTitle[boxId];
  saveDock();
  applyDock();
  return true;
}
// Arrow-key reorder for a container. Boxes are not in dock.order, and the ids
// of the panels stacked inside them are not sections any more, so a container
// steps between its sibling containers on the same workspace instead of past
// invisible panel slots. The two containers exchange slots (and list order,
// which is the tie-break for a shared slot), so a later reload paints the same
// order the key press showed.
function moveBox(boxId, delta) {
  const boxes = dock.boxes || [];
  const ws = boxWorkspace(boxId);
  const panels = (dock.order || []).length;
  const slotOf = (id) => {
    const at = dock.boxAt ? dock.boxAt[id] : undefined;
    return Number.isInteger(at) ? Math.max(0, Math.min(panels, at)) : panels;
  };
  const siblings = boxes.map((id, index) => ({ id, index, before: slotOf(id) }))
    .filter((entry) => boxWorkspace(entry.id) === ws)
    .sort((a, b) => a.before - b.before || a.index - b.index)
    .map((entry) => entry.id);
  const from = siblings.indexOf(boxId);
  const to = from + delta;
  if (from < 0 || !delta || to < 0 || to >= siblings.length) return false;
  const target = siblings[to];
  const fromSlot = slotOf(boxId);
  const toSlot = slotOf(target);
  dock.boxAt = dock.boxAt || {};
  dock.boxAt[boxId] = toSlot;
  dock.boxAt[target] = fromSlot;
  const swapped = siblings.slice();
  swapped.splice(to, 0, swapped.splice(from, 1)[0]);
  let k = 0;
  dock.boxes = boxes.map((id) => (boxWorkspace(id) === ws ? swapped[k++] : id));
  saveDock();
  applyDock();
  return true;
}
function setBoxWidth(boxId, value) {
  if (!dock.boxes || dock.boxes.indexOf(boxId) < 0) return;
  dock.boxWidth[boxId] = composeWidthValue(value);
  saveDock();
  applyDock();
}
function setBoxTitle(boxId, value) {
  if (!dock.boxes || dock.boxes.indexOf(boxId) < 0) return;
  dock.boxTitle = dock.boxTitle || {};
  const text = String(value == null ? "" : value).trim().slice(0, 60);
  // An empty rename is stored as a present "" (a real blank title), not
  // deleted: deleting would fall back to "Box N". Only the generated default
  // is dropped, because "no key" already paints exactly that.
  if (text === boxTitleDefault(boxId)) delete dock.boxTitle[boxId];
  else dock.boxTitle[boxId] = text;
  saveDock();
  applyDock();
}
function boxVisible(boxId) {
  return (dock.boxes || []).indexOf(boxId) >= 0 &&
         boxWorkspace(boxId) === workspaceById(dock.workspace);
}
// --8<-- end dock-boxes
// --8<-- end dock-state

// Send work lives outside #left (it is the left column in tabs mode), so its
// position is spliced into the observation order instead of being stored in it.
// --8<-- dock-order:pure
function dockOrder() {
  // The order is a list of sections, so an id may occupy exactly one slot.
  // A repeated id would paint the same panel node once but become a separate
  // section for every chip producer; keep its first slot (loadDock() repairs
  // the stored payload, this guards an in-memory/hand-edited one).
  const seq = [];
  dock.order.forEach((id) => {
    if (id !== "compose" && seq.indexOf(id) < 0) seq.push(id);
  });
  const at = Math.max(0, Math.min(seq.length, dock.composeAt || 0));
  seq.splice(at, 0, "compose");
  return seq;
}
// The single order every drop target and every paint reads: panels (with Send
// work) plus containers, each box inserted at the number of panels that
// precede it. Boxes sharing a slot keep dock.boxes order, and a box with no
// stored slot sits past every panel (where a new container used to land).
// Boxes on other workspaces are carried too, so document order stays stable
// between renders instead of re-appending (and detaching) focused controls.
function dockSections() {
  const seq = dockOrder();
  const boxes = (dock.boxes || []).map((id, index) => {
    const stored = dock.boxAt ? dock.boxAt[id] : undefined;
    const before = Number.isInteger(stored)
      ? Math.max(0, Math.min(seq.length, stored)) : seq.length;
    return { id, index, before };
  }).sort((a, b) => a.before - b.before || a.index - b.index);
  if (!boxes.length) return seq;
  const out = [];
  let k = 0;
  for (let i = 0; i <= seq.length; i += 1) {
    while (k < boxes.length && boxes[k].before <= i) { out.push(boxes[k].id); k += 1; }
    if (i < seq.length) out.push(seq[i]);
  }
  while (k < boxes.length) { out.push(boxes[k].id); k += 1; }
  return out;
}
// The painted sequence: a panel has no standalone slot any more, so its id is
// a section only while a container owns it. Unboxed ids stay in dock.order
// (their position and hide are kept so a chip can drag them back) but never
// become a slot, a gap or a page. Containers always paint.
function dockRenderSections() {
  return dockSections().filter((id) =>
    boxIsContainer(id) || !!(typeof boxForPanel === "function" && boxForPanel(id)));
}

// A boxed panel's neighbour in dockSections() is usually not a member of its
// box, so the global one-slot swap leaves the body order untouched and the
// click reads as a no-op. A child move therefore permutes the members across
// the dock.order slots they already own: outside panels, compose and every
// box's stored slot keep their positions, so only the box's own stack changes
// and no new persisted key is needed.
function movePanelInBox(panelId, delta) {
  const box = boxForPanel(panelId);
  if (!box || !delta) return false;
  const seq = dockOrder();
  const members = panelsInBox(box, seq);
  const from = members.indexOf(panelId);
  const to = from + delta;
  if (from < 0 || to < 0 || to >= members.length) return false;
  const slots = [];
  seq.forEach((pid, index) => { if (members.indexOf(pid) >= 0) slots.push(index); });
  const values = slots.map((index) => seq[index]);
  values.splice(to, 0, values.splice(from, 1)[0]);
  slots.forEach((index, k) => { seq[index] = values[k]; });
  setDockSequence(seq);
  return true;
}
// A drop between two children of a box, or past the last one. The target is
// always a member, so inserting relative to it lands exactly at the painted
// gap; a panel dragged in from outside joins the box in that same write.
function reorderInBox(panelId, boxId, targetId, after) {
  const boxes = dock.boxes || [];
  if (!panelId || !boxId || boxes.indexOf(boxId) < 0) return false;
  if (boxIsContainer(panelId) || boxForPanel(targetId) !== boxId) return false;
  if (typeof isProjectDashId === "function" && isProjectDashId(panelId) &&
      typeof dashSpawnDragId !== "undefined" && dashSpawnDragId === panelId &&
      typeof spawnProjectDashboardByDrag === "function") {
    return spawnProjectDashboardByDrag(panelId, boxId, { targetId, after });
  }
  if (dock.boxParent[panelId] === boxId && panelId === targetId) return false;
  const seq = insertInOrder(dockSections(), panelId, targetId, after);
  if (!seq) return false;
  if (boxForPanel(panelId) !== boxId) {
    dock.boxParent[panelId] = boxId;
    dock.placement[panelId] = boxWorkspace(boxId);
    WORKSPACES.forEach((ws) => { delete dock.hiddenWs[ws][panelId]; });
    delete dock.hidden[panelId];
  }
  setDockSections(seq);
  return true;
}

// A panel node is found by its dock id, wherever it currently paints; the
// accessible name comes from the served markup.
function panelEl(id) {
  return document.querySelector('#left .panel[data-panel="' + id + '"]') ||
         document.querySelector('[data-dock="' + id + '"]');
}
function panelName(id) {
  const el = panelEl(id);
  return el ? (el.dataset.name || id) : id;
}
// Every mode lays the sections out in document order, so dock.order alone does
// nothing visible: the panels themselves have to be re-appended in that order.
// Skip the moves when the order already matches so a focused header button is
// not detached on every render.
function applyPanelOrder(container, order, find) {
  // A boxed panel is a child of its container, never of #left: the container
  // moves as one dock section and its body owns the stack order.
  // The block is exercised on its own by the dock-order tests, so the
  // container lookup stays optional here.
  const boxed = (id) => (typeof boxForPanel === "function" ? boxForPanel(id) : null);
  const wanted = order.filter((id) => !boxed(id)).map(find).filter(Boolean);
  // A container is a .panel child of #left that is never in dock.order. Count
  // it out on both sides, otherwise `current` can never line up with `wanted`
  // and every poll tick re-appends (detaching) all the non-boxed panels.
  const current = Array.prototype.filter.call(
    container.children,
    (el) => el.classList.contains("panel") && !el.classList.contains("box") &&
            !boxed(el.dataset && el.dataset.panel));
  if (!wanted.some((el, index) => current[index] !== el)) return false;
  wanted.forEach((el) => container.appendChild(el));
  return true;
}

// Containers are dock sections, so document order has to include them. The
// same comparison applyPanelOrder makes keeps a settled dock from re-appending
// (and detaching a focused control) on every poll tick.
function applySectionOrder(container, sections) {
  if (!container || !sections) return false;
  const wanted = sections.filter((id) => !boxForPanel(id)).map(panelEl)
    .filter((el) => el && el.parentNode === container);
  if (!wanted.length) return false;
  const current = Array.prototype.filter.call(container.children, (el) =>
    el.classList.contains("panel") &&
    !boxForPanel(el.dataset && el.dataset.panel));
  if (current.length === wanted.length &&
      !wanted.some((el, index) => current[index] !== el)) return false;
  wanted.forEach((el) => container.appendChild(el));
  return true;
}
// ---- Container titles and insertion gaps --------------------------------
// The title label mirrors the stored name into the head row. While an input is
// live the label carries .editing and is skipped, so a poll tick cannot wipe
// the text the human is typing.
function applyBoxTitles() {
  (dock.boxes || []).forEach((id) => {
    const el = panelEl(id);
    if (!el) return;
    const name = boxTitle(id);
    const spoken = boxTitleSpoken(id);
    // Visible text may legitimately be empty; every spoken string keeps the
    // default name so nothing reads as " layout container" or "Remove ;".
    el.dataset.name = spoken;
    el.setAttribute("aria-label", spoken + " layout container");
    const label = el.querySelector(".box-title");
    if (label && !label.classList.contains("editing")) {
      label.textContent = name;
      label.setAttribute("aria-label",
        spoken + ". Rename this container; press Enter to edit.");
      label.title = "Click to rename this container";
    }
    const bodyEl = el.querySelector(".box-body");
    if (bodyEl) bodyEl.setAttribute("aria-label", spoken + " contents");
    // The × is live on every container: closing a populated one unboxes its
    // members into the Add Panel menu, so the control is never a dead one.
    const remove = el.querySelector(".ph-box-remove");
    if (remove) {
      remove.disabled = false;
      remove.title = "Remove " + spoken + "; its panels move to the Add Panel menu";
      remove.setAttribute("aria-label", remove.title);
    }
  });
}
// Single click (or Enter on the focused label) swaps the label for an input.
// Enter/blur commits, Esc cancels. A committed empty value is a stored blank
// title (setBoxTitle keeps the key), so a cleared box can be re-titled the
// same way; the default name is only the input's placeholder.
function startBoxTitleEdit(el, id) {
  const h2 = el.querySelector(".panel-head h2");
  const label = h2 && h2.querySelector(".box-title");
  if (!label || h2.querySelector(".box-title-edit")) return;
  const input = document.createElement("input");
  input.type = "text";
  input.className = "box-title-edit";
  input.value = boxTitle(id);
  input.placeholder = boxTitleDefault(id);
  input.maxLength = 60;
  input.setAttribute("aria-label", "Container title");
  let done = false;
  const finish = (commit) => {
    if (done) return;
    done = true;
    const value = input.value;
    if (input.parentNode) input.parentNode.removeChild(input);
    label.hidden = false;
    label.classList.remove("editing");
    if (commit) setBoxTitle(id, value);
    else applyBoxTitles();
    if (label.focus) label.focus({ preventScroll: true });
  };
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter") { e.preventDefault(); finish(true); }
    else if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); finish(false); }
  });
  input.addEventListener("blur", () => finish(true));
  input.addEventListener("click", (e) => e.stopPropagation());
  label.hidden = true;
  label.classList.add("editing");
  h2.insertBefore(input, label.nextSibling);
  input.focus();
  if (input.select) input.select();
}
function clearDockGaps() {
  const left = $("#left");
  if (!left) return;
  Array.prototype.forEach.call(left.querySelectorAll(".dock-gap"), (el) => {
    if (el.parentNode) el.parentNode.removeChild(el);
  });
}
// Explicit insertion slot between two members of one box (or past the last
// one). Rendered only while a panel drag is live, so the resting layout is
// untouched. A panel never crosses a container boundary, so there is no
// global counterpart: a bar between boxes would advertise a drop that is not
// allowed. `order` stays in the signature for the in-box host's own order.
function dockGapEl(before, after, order, boxId) {
  const gap = document.createElement("div");
  gap.className = "dock-gap";
  gap.setAttribute("aria-hidden", "true");
  if (before) gap.dataset.gapBefore = before;
  if (after) gap.dataset.gapAfter = after;
  if (boxId) gap.dataset.gapBox = boxId;
  if (Number.isFinite(order)) gap.style.order = String(order);
  const target = before || after;
  gap.addEventListener("dragover", (e) => {
    if (!dockDragId || boxIsContainer(dockDragId)) return;
    e.preventDefault();
    e.stopPropagation();
    if (e.dataTransfer) e.dataTransfer.dropEffect = "move";
    gap.classList.add("on");
  });
  gap.addEventListener("dragleave", () => gap.classList.remove("on"));
  gap.addEventListener("drop", (e) => {
    if (!dockDragId || boxIsContainer(dockDragId)) return;
    e.preventDefault();
    e.stopPropagation();
    gap.classList.remove("on");
    const dragged = dockDragId;
    clearDropMarks();
    // The target is a sibling member, so the drop resolves against the box's
    // own child list instead of the global sequence.
    reorderInBox(dragged, boxId, target, !before);
  });
  return gap;
}
// A gap is identified by the boundary it targets, so a repaint can find the
// node it already owns instead of building a new one. Only container bodies
// own slots now, so the key always names the box.
function dockGapKey(el) {
  const data = el && el.dataset;
  if (!data || !data.gapBox) return "";
  const anchor = data.gapBefore
    ? "b:" + data.gapBefore : "a:" + data.gapAfter;
  return "i:" + data.gapBox + ":" + anchor;
}
// One gap node per boundary for the whole drag, moved into place (never
// replaced). Replacing the gap under the pointer detaches the node the browser
// is dispatching dragover to, so the release lands on nothing, dragend reverts
// the preview and the section snaps back - the snap-back the human reported.
function renderDockGaps(container) {
  const left = container || $("#left");
  if (!left) return;
  // A container inserts among containers; it never enters a stack, so it has
  // no insertion slot at all. Only a panel (or a header chip, which drags a
  // panel) paints slots, and those live inside box bodies only.
  if (!dockDragId || boxIsContainer(dockDragId)) { clearDockGaps(); return; }
  // Pool the gaps this drag already owns by target; duplicates and orphans
  // are dropped. A gap's container is part of its key, so two boxes can never
  // collide.
  const pool = {};
  Array.prototype.forEach.call(left.querySelectorAll(".dock-gap"), (el) => {
    const key = dockGapKey(el);
    const host = el.parentNode;
    const inBody = host && host.dataset && host.dataset.boxBody;
    if (key && !pool[key] && inBody) pool[key] = el;
    else if (host) host.removeChild(el);
  });
  const used = {};
  const slot = (key, before, after, order, boxId) => {
    const gap = pool[key] || dockGapEl(before, after, order, boxId);
    used[key] = gap;
    if (gap.style && Number.isFinite(order)) gap.style.order = String(order);
    return gap;
  };
  // Inside a box the insert targets are the container's own children (and the
  // slot past the last one), so a drop is positional within the stack instead
  // of somewhere in the global sequence.
  const boxIds = (typeof dock !== "undefined" && dock && dock.boxes) || [];
  boxIds.forEach((boxId) => {
    const box = panelEl(boxId);
    const body = box && box.querySelector(".box-body");
    if (!body) return;
    const kids = Array.prototype.filter.call(body.children,
      (el) => el.classList.contains("panel") &&
              !el.classList.contains("hidden-panel") &&
              !el.classList.contains("dock-gap"));
    let lastChild = null;
    kids.forEach((child) => {
      const cid = child.dataset.panel || child.dataset.dock;
      if (!cid) return;
      lastChild = cid;
      const gap = slot("i:" + boxId + ":b:" + cid, cid, null, null, boxId);
      if (child.previousElementSibling !== gap) body.insertBefore(gap, child);
    });
    if (lastChild) {
      const gap = slot("i:" + boxId + ":a:" + lastChild, null, lastChild, null, boxId);
      if (body.lastElementChild !== gap) body.appendChild(gap);
    }
  });
  Object.keys(pool).forEach((key) => {
    if (used[key]) return;
    const el = pool[key];
    if (el.parentNode) el.parentNode.removeChild(el);
  });
}
// Shared drag source for a panel or a container grip. A panel drag paints the
// insertion slots inside boxes; a container drag paints the dock's end state
// under the pointer instead (live reflow, no slot and no marker), so no
// element is resized. No drag image is painted: a translucent copy of the
// section under the pointer reads as a second one, so a 1px proxy is the only
// image.
function startSectionDrag(e, el, id, grip) {
  dockDragId = id;
  dockPreview = null;
  dockDropCellId = null;
  const isBox = boxIsContainer(id);
  // A container insert resolves before/after on the dock's own axis, so the
  // sibling boxes are measured once here; reading live rects mid-drag would
  // move the threshold along with the preview.
  dockDragBoxes = isBox
    ? dockDropBoxes(dockSections().filter((pid) =>
        boxIsContainer(pid) && boxWorkspace(pid) === dock.workspace), panelEl)
    : null;
  el.classList.add("dragging");
  if (document && document.body) {
    document.body.classList.add("dock-dragging");
    document.body.classList.toggle("dock-dragging-box", isBox);
    document.body.classList.toggle("dock-dragging-panel", !isBox);
  }
  renderDockGaps($("#left"));
  if (!e.dataTransfer) return;
  e.dataTransfer.effectAllowed = "move";
  try { e.dataTransfer.setData("text/plain", id); } catch (err) { /* ignore */ }
  try { e.dataTransfer.setDragImage(dragGhostProxy(), 0, 0); } catch (err) { /* ignore */ }
}
// A 1px, near-invisible, in-DOM node used as the drag image. Browsers only
// honour a rendered element, so it stays in the document; at one pixel it can
// never read as a panel. One node is reused for every drag.
let dragGhostNode = null;
function dragGhostProxy() {
  if (dragGhostNode && dragGhostNode.isConnected) return dragGhostNode;
  const node = document.createElement("div");
  node.setAttribute("aria-hidden", "true");
  node.style.cssText =
    "position:fixed;top:0;left:0;width:1px;height:1px;opacity:0.01;" +
    "pointer-events:none;z-index:-1;";
  document.body.appendChild(node);
  dragGhostNode = node;
  return node;
}
function endSectionDrag() {
  revertDockPreview();
  clearDropMarks();
  if (typeof clearProjectDashSpawnDrag === "function") clearProjectDashSpawnDrag();
}
// Add Panel chips (#dock-pull) are drag sources for sections that have no
// painted grip here: a panel whose home is another workspace or that has no
// container paints nothing, and a hidden workspace panel - Send work included -
// is an Add Panel menu chip. The id is the same dockDragId the grips use, so
// the container drop targets are shared; the chip flag keeps every global
// (outside-a-box) target inert for the gesture.
let chipDragId = null;
let chipDragEl = null;
function startChipDrag(e, id, chip) {
  const known = WORKSPACE_PANELS.indexOf(id) >= 0 ||
    (typeof isProjectDashId === "function" && isProjectDashId(id));
  if (!known) return;
  // Logs is introduced without a visible panel: dragging its chip in is the
  // opt-in, exactly like showPanelOn's keyboard path.
  if (id === "logs") dock.logsSeen = true;
  if (id === "project-services") dock.projectServicesSeen = true;
  if (id === "tools") dock.toolsSeen = true; if (id === "routines") dock.routinesSeen = true;
  chipDragId = id;
  chipDragEl = chip || null;
  dockDragId = id;
  dockPreview = null;
  dockDragBoxes = null;
  if (chip && chip.setAttribute) chip.setAttribute("aria-grabbed", "true");
  if (document && document.body) {
    document.body.classList.add("dock-dragging", "dock-dragging-panel");
  }
  renderDockGaps($("#left"));
  if (!e.dataTransfer) return;
  e.dataTransfer.effectAllowed = "move";
  try { e.dataTransfer.setData("text/plain", id); } catch (err) { /* ignore */ }
  try { e.dataTransfer.setDragImage(dragGhostProxy(), 0, 0); } catch (err) { /* ignore */ }
}
function endChipDrag() {
  endSectionDrag();
}
// One header chip: a grab target that also takes keyboard activation. A pointer
// click must add nothing (2026-11-28 human report) - dragging the chip into a
// container is the only pointer path that places a panel. Enter/Space keeps the
// strips operable without a pointer and places the panel the same way. A drag
// writes placement only: dock.selected is keyed by panel id and written only by
// selectDockPanel()/markDockSelection(), so dropping a panel never silently
// moves the selection to it. Neither path can put a panel beside a box: a
// selection with no container gives the panel one.
function wirePanelChip(host, id, opts) {
  const o = opts || {};
  const chip = document.createElement("button");
  chip.type = "button";
  chip.className = o.className || "pull-tab";
  chip.draggable = true;
  const name = panelName(id);
  const needs = o.badge || 0;
  chip.textContent = needs ? name + " \u00b7 " + needs : name;
  chip.title = o.title || ("Drag " + name + " into a box to show it");
  if (chip.dataset) {
    chip.dataset.panel = id;
  }
  chip.setAttribute("aria-label", chip.title);
  if (needs) chip.classList.add("needs");
  // No selected paint: a chip is a control, never a state indicator.
  if (chip.addEventListener) {
    chip.addEventListener("dragstart", (e) => startChipDrag(e, id, chip));
    chip.addEventListener("dragend", endChipDrag);
    // No click listener by design: a pointer click on a chip must not add the
    // panel. The drop inside a box is the only pointer path.
    chip.addEventListener("keydown", (e) => {
      if (e.key !== "Enter" && e.key !== " ") return;
      e.preventDefault();
      if (typeof selectDockPanel === "function") selectDockPanel(id);
    });
  }
  host.appendChild(chip);
  return chip;
}
// Container drop target: insertion with a live end-state reflow. While the
// pointer is over a sibling the dragged box is painted where it would land
// (before or after that sibling, picked on the dock axis), so the release can
// commit the very picture under the pointer. Nothing is resized, no ghost,
// placeholder, destination highlight or insertion bar is painted, and nothing
// is written until the drop: Escape, leaving the dock or an out-of-zone
// release repaints the stored order. A panel or header chip is ignored here:
// its targets are inside a box body.
function wireSectionReorder(el, id) {
  const candidate = (dragged, e) =>
    insertInOrder(dockSections(), dragged, id, dropAfter(el, e));
  el.addEventListener("dragover", (e) => {
    if (!dockDragId || !boxIsContainer(dockDragId)) return;
    // The source is not its own target; holding it keeps the current preview.
    if (dockDragId === id) return;
    if (boxWorkspace(dockDragId) !== boxWorkspace(id)) {
      if (e.dataTransfer) e.dataTransfer.dropEffect = "none";
      return;
    }
    e.preventDefault();
    e.stopPropagation();
    if (e.dataTransfer) e.dataTransfer.dropEffect = "move";
    const seq = candidate(dockDragId, e);
    if (seq) previewDockDrop(dockDragId, seq);
  });
  el.addEventListener("dragleave", (e) => {
    if (e.relatedTarget && el.contains(e.relatedTarget)) return;
    if (!dockDragId || !boxIsContainer(dockDragId)) return;
    // Moving to another box previews there; leaving the dock altogether puts
    // the stored order back instead of stranding a preview nobody targets. The
    // pointer bounds decide, because relatedTarget is null in some browsers
    // even while the pointer stays inside the dock.
    const left = $("#left");
    const rect = left && left.getBoundingClientRect ? left.getBoundingClientRect() : null;
    const inside = rect && e.clientX >= rect.left && e.clientX <= rect.right &&
      e.clientY >= rect.top && e.clientY <= rect.bottom;
    if (!inside) revertDockPreview();
  });
  el.addEventListener("drop", (e) => {
    const dragged = dockDragId;
    if (!dragged || !boxIsContainer(dragged)) return;
    e.preventDefault();
    e.stopPropagation();
    // Commit the candidate the drop resolves; it is the same computation the
    // last dragover previewed, so the release cannot land differently.
    const seq = candidate(dragged, e);
    clearDropMarks();
    if (seq) commitDockPreview(seq);
  });
}

// ---- Layout container rendering ---------------------------------------
// The width control mirrors the existing panel set exactly (COMPOSE_WIDTHS),
// so a container offers the same flex/30/40/50 choice as Send work and
// Following. Every value is a literal from that list, never panel text.
function boxWidthMarkup() {
  return COMPOSE_WIDTHS.map((value) => {
    const label = value === "flex" ? "Flex" : value + "%";
    const title = value === "flex"
      ? "Share the panel row with the other panels"
      : "Pin this container to " + value + "% of the panel row";
    return '<button type="button" data-width="' + value + '"' +
      (value === "flex" ? ' class="on" aria-pressed="true"'
                        : ' aria-pressed="false"') +
      ' title="' + title + '">' + label + '</button>';
  }).join("");
}
function buildBoxEl(id) {
  const name = boxTitle(id);
  // A blank title paints no text, but the container, its width set, its grip
  // and its body still need a spoken name: those read the default "Box N".
  const spoken = boxTitleSpoken(id);
  const el = document.createElement("div");
  el.className = "panel box";
  el.dataset.panel = id;
  el.dataset.name = spoken;
  el.setAttribute("aria-label", spoken + " layout container");
  const head = document.createElement("div");
  head.className = "panel-head";
  const h2 = document.createElement("h2");
  // The label is the rename control, never the whole head: clicking the body
  // or dragging the grip must not start an edit.
  const label = document.createElement("span");
  label.className = "box-title";
  label.tabIndex = 0;
  label.setAttribute("role", "button");
  label.textContent = name;
  label.setAttribute("aria-label",
    spoken + ". Rename this container; press Enter to edit.");
  label.title = "Click to rename this container";
  label.addEventListener("click", (e) => {
    e.stopPropagation();
    startBoxTitleEdit(el, id);
  });
  label.addEventListener("keydown", (e) => {
    if (e.key !== "Enter" && e.key !== " ") return;
    e.preventDefault();
    startBoxTitleEdit(el, id);
  });
  h2.appendChild(label);
  const seg = document.createElement("span");
  seg.className = "seg box-width";
  seg.dataset.panelWidth = id;
  seg.setAttribute("role", "group");
  seg.setAttribute("aria-label", spoken + " width");
  seg.innerHTML = boxWidthMarkup();
  const tools = document.createElement("span");
  tools.className = "ph-tools";
  // A container needs its own grab handle: without one it could never be
  // rearranged relative to other boxes or plain panels. Its head stays the
  // keyboard control too, exactly like a plain panel's.
  h2.tabIndex = 0;
  h2.title = "Arrow keys move this container between boxes; drag it onto another box to insert it there";
  h2.setAttribute("aria-label", spoken + ". Arrow keys move this container between boxes.");
  h2.onkeydown = (e) => {
    const dir = (e.key === "ArrowLeft" || e.key === "ArrowUp") ? -1
      : (e.key === "ArrowRight" || e.key === "ArrowDown") ? 1 : 0;
    if (!dir) return;
    e.preventDefault();
    movePanel(id, dir);
  };
  const grip = document.createElement("button");
  grip.type = "button";
  grip.className = "ph-grip";
  grip.textContent = "\u28ff";
  grip.draggable = true;
  grip.title = "Drag onto another box to insert it there; arrow keys move it";
  grip.setAttribute("aria-label",
    "Reorder " + spoken + ". Drag onto another box to insert it there, or use the arrow keys to move it.");
  grip.onkeydown = (e) => {
    const dir = (e.key === "ArrowLeft" || e.key === "ArrowUp") ? -1
      : (e.key === "ArrowRight" || e.key === "ArrowDown") ? 1 : 0;
    if (!dir) return;
    e.preventDefault();
    movePanel(id, dir);
  };
  grip.addEventListener("dragstart", (e) => startSectionDrag(e, el, id, grip));
  grip.addEventListener("dragend", endSectionDrag);
  const remove = document.createElement("button");
  remove.type = "button";
  remove.className = "ph-box-remove";
  remove.textContent = "\u00d7";
  remove.title = "Remove " + spoken + "; its panels move to the Add Panel menu";
  remove.setAttribute("aria-label", remove.title);
  remove.onclick = (e) => { e.stopPropagation(); removeBox(id); };
  tools.appendChild(grip);
  tools.appendChild(remove);
  head.appendChild(h2);
  head.appendChild(seg);
  head.appendChild(tools);
  const body = document.createElement("div");
  body.className = "box-body";
  body.dataset.boxBody = id;
  body.setAttribute("aria-label", spoken + " contents");
  el.appendChild(head);
  el.appendChild(body);
  seg.querySelectorAll("[data-width]").forEach((btn) => {
    btn.onclick = (e) => { e.stopPropagation(); setBoxWidth(id, btn.dataset.width); };
  });
  wireBoxDrop(el, body, id);
  wireSectionReorder(el, id);
  return el;
}
function syncBoxes() {
  const left = $("#left");
  if (!left || !document.createElement) return;
  const keep = {};
  Array.prototype.forEach.call(left.children, (el) => {
    if (el.classList && el.classList.contains("box") && el.dataset) {
      keep[el.dataset.panel] = el;
    }
  });
  (dock.boxes || []).forEach((id) => {
    if (keep[id]) { delete keep[id]; return; }
    left.appendChild(buildBoxEl(id));
  });
  Object.keys(keep).forEach((id) => {
    const el = keep[id];
    if (el.parentNode) el.parentNode.removeChild(el);
  });
}
// Send work is a direct child of main; every other dock section lives in #left.
// A body never owns a panel on its own, so this is also where an unstacked
// composer goes back.
function panelHome(id) {
  return id === COMPOSE ? document.querySelector("main") : $("#left");
}
// A panel sits in a body only while boxParent says so. Pull the rest back to
// its home *before* syncBoxes drops a stale container wholesale, so a removed
// box cannot take its children (Send work included) out of the document.
function restorePanelHomes() {
  Array.prototype.forEach.call(
    document.querySelectorAll(".box-body > .panel"), (el) => {
      const id = el.dataset.panel || el.dataset.dock;
      const body = el.parentNode;
      const box = body && body.dataset ? body.dataset.boxBody : null;
      if (!id || boxForPanel(id) === box) return;
      const home = panelHome(id);
      if (home && el.parentNode !== home) home.appendChild(el);
    });
}
// Route every boxed panel into its own container body, in dock order. A
// container that lost all its panels keeps an empty drop hint. The `.empty`
// state is read off the DOM here, after the move, so a populated box stops
// painting the "Drop a panel here" hint whichever layout is active.
function applyBoxMembership() {
  let changed = false;
  (dock.boxes || []).forEach((id) => {
    const box = panelEl(id);
    const body = box && box.querySelector(".box-body");
    if (!body) return;
    // Membership must use the combined sequence: Send work is spliced into
    // dockOrder(), never stored in dock.order, so filtering the stored list
    // highlighted the box but never appended the composer.
    // Append whenever the body disagrees with the projected order, so a
    // child-scoped move repaints without detaching a settled stack.
    const wanted = panelsInBox(id, dockOrder()).map(panelEl).filter(Boolean);
    const current = Array.prototype.filter.call(body.children,
      (el) => (el.classList.contains("panel") ||
              el.classList.contains("composer")) &&
              !el.classList.contains("dock-gap"));
    if (wanted.some((el, index) => current[index] !== el)) {
      wanted.forEach((el) => body.appendChild(el));
      changed = true;
    }
    const kids = Array.prototype.filter.call(body.children,
      (el) => el.classList.contains("panel") &&
              !el.classList.contains("hidden-panel"));
    box.classList.toggle("empty", kids.length === 0);
  });
  return changed;
}
// Box-child arrows sit in every panel head but paint only inside a container:
// the CSS reveals them under .box-body, so no per-render show/hide is needed.
// The pair is disabled at the first/last slot. A .box-body always stacks its
// children (flex-direction: column) in every layout, so the move axis is always
// vertical and the wording is always up/down.
function syncBoxChildMoveTools() {
  const all = typeof projectDashPanelIds === "function"
    ? WORKSPACE_PANELS.concat(projectDashPanelIds()) : WORKSPACE_PANELS;
  all.forEach((id) => {
    const el = panelEl(id);
    if (!el) return;
    const prev = el.querySelector(".ph-box-prev");
    const next = el.querySelector(".ph-box-next");
    if (!prev || !next) return;
    const box = boxForPanel(id);
    const members = box ? panelsInBox(box, dockOrder()) : [];
    const at = members.indexOf(id);
    prev.disabled = !box || at <= 0;
    next.disabled = !box || at < 0 || at >= members.length - 1;
    prev.textContent = "\u25B2";
    next.textContent = "\u25BC";
    if (!box) return;
    const name = el.dataset.name || panelName(id);
    const boxName = boxTitleSpoken(box);
    prev.title = "Move " + name + " up within " + boxName;
    next.title = "Move " + name + " down within " + boxName;
    prev.setAttribute("aria-label", prev.title);
    next.setAttribute("aria-label", next.title);
  });
}
function wireBoxDrop(boxEl, body, id) {
  // Every dock section stacks, Send work included: a box is one placement
  // like any other, so the panel is offered as a target before any hover.
  // The box neither paints a target outline nor toggles a class: the in-box
  // .dock-gap caret is the only drop cue, and a hovered box keeps its
  // ordinary border.
  const stackable = (panel) =>
    panel && panel !== id && !boxIsContainer(panel);
  [boxEl, body].forEach((host) => {
    host.addEventListener("dragover", (e) => {
      if (!dockDragId || !stackable(dockDragId)) return;
      e.preventDefault();
      e.stopPropagation();
      if (e.dataTransfer) e.dataTransfer.dropEffect = "move";
    });
    host.addEventListener("drop", (e) => {
      const dragged = dockDragId ||
        (e.dataTransfer && e.dataTransfer.getData("text/plain"));
      if (!stackable(dragged)) return;
      e.preventDefault();
      e.stopPropagation();
      clearDropMarks();
      revertDockPreview();
      movePanelIntoBox(dragged, id);
    });
  });
}
function movePanel(id, delta) {
  // A container moves among its sibling containers; panel ids inside boxes
  // are not sections, so stepping the global sequence would cross invisible
  // slots and read as a stuck control.
  if (typeof boxIsContainer === "function" && boxIsContainer(id)) {
    return moveBox(id, delta);
  }
  // One click moves one *visible* slot, so swap inside the combined sequence
  // (panels plus Send work) and derive both keys from it afterwards. Splicing
  // dock.order and shifting composeAt for the same crossing moved the section
  // past its neighbour as well as past Send work, hence the double step.
  const seq = dockSections();
  const index = seq.indexOf(id);
  const next = index + delta;
  if (index < 0 || delta === 0 || next < 0 || next >= seq.length) return;
  seq.splice(next, 0, seq.splice(index, 1)[0]);
  // One write path for both members: panels fill dock.order/composeAt and each
  // box keeps the number of panels that precede it, so a later keyboard move
  // cannot shift a container out of the slot the drop put it in. The block is
  // self-contained because the dock-order tests extract this function alone.
  const boxes = dock.boxes || [];
  const panels = seq.filter((pid) => boxes.indexOf(pid) < 0);
  dock.composeAt = Math.max(0, panels.indexOf("compose"));
  dock.order = panels.filter((pid) => pid !== "compose");
  dock.boxAt = dock.boxAt || {};
  let before = 0;
  seq.forEach((pid) => {
    if (boxes.indexOf(pid) >= 0) dock.boxAt[pid] = before;
    else before += 1;
  });
  saveDock();
  applyDock();
}
// Write a combined sequence back to dock state. Every reorder path (drop,
// preview commit, workspace move) funnels through it so the stored order can
// never drift from the painted one.
function setDockSequence(seq) {
  const at = seq.indexOf("compose");
  dock.composeAt = at < 0 ? 0 : at;
  dock.order = seq.filter((pid) => pid !== "compose");
  saveDock();
  applyDock();
}
// Write a combined section sequence (panels plus boxes) back to dock state.
// Panels keep dock.order/composeAt; every box records how many panels precede
// it, which is what dockSections() replays. One path, so a drag can never
// leave the stored panel list and box slots describing different pictures.
function setDockSections(seq) {
  const boxes = dock.boxes || [];
  const panels = seq.filter((pid) => boxes.indexOf(pid) < 0);
  const at = panels.indexOf("compose");
  dock.composeAt = at < 0 ? 0 : at;
  dock.order = panels.filter((pid) => pid !== "compose");
  dock.boxAt = dock.boxAt || {};
  let before = 0;
  seq.forEach((pid) => {
    if (boxes.indexOf(pid) >= 0) dock.boxAt[pid] = before;
    else before += 1;
  });
  // Slots alone cannot express two containers in the same gap (both record the
  // same panel count), so the sequence also becomes the container list order -
  // that is the tie-break dockSections() reads, and what lets a box drag past
  // a sibling stick.
  if (boxes.length) dock.boxes = seq.filter((pid) => boxes.indexOf(pid) >= 0);
  saveDock();
  applyDock();
}
// Insert id before/after targetId in a combined sequence. Removing id first
// keeps "after the immediate right neighbour" a one-slot move; resolving the
// target in the post-splice list is what makes left and right symmetric.
function insertInOrder(seq, id, targetId, after) {
  if (!id || !targetId || id === targetId) return null;
  const from = seq.indexOf(id);
  const target = seq.indexOf(targetId);
  if (from < 0 || target < 0) return null;
  const rest = seq.slice();
  rest.splice(from, 1);
  const at = rest.indexOf(targetId) + (after ? 1 : 0);
  rest.splice(at, 0, id);
  return rest;
}
// A gap on the dragged section's own boundary asks for the slot it already
// owns, so committing it would be a no-op and the section would snap back. A
// drop on that boundary means crossing it, so seat the section on the far
// side instead of leaving it where it was.
function insertAcrossOrder(seq, id, targetId, after) {
  const next = insertInOrder(seq, id, targetId, after);
  if (!next) return null;
  if (next.some((pid, index) => pid !== seq[index])) return next;
  return insertInOrder(seq, id, targetId, !after) || next;
}
// Drop a dragged section before or after another section. The target is
// resolved inside the combined sequence (panels plus Send work) and both keys
// are derived after the splice, exactly like movePanel, so one drop moves one
// section and never shifts Send work twice.
function movePanelTo(id, targetId, after) {
  // Targets are resolved in the section sequence, so a panel can land between
  // or past containers, not only relative to other panels.
  const seq = insertInOrder(dockSections(), id, targetId, after);
  if (!seq) return false;
  setDockSections(seq);
  return true;
}
// The grip's Alt+1-4 keyboard move assigns a section to a workspace. This is
// not drag-and-drop: the tab strip has no drop targets, so only the keyboard
// (and the pull strip) rehomes a panel. On the active workspace it moves the
// section to the end instead of off the page.
function movePanelToWorkspace(id, wsId) {
  if (!id) return false;
  const ws = workspaceById(wsId);
  if (panelWorkspace(id) !== ws) {
    assignPanel(id, ws);
    return true;
  }
  const visible = dockOrder().filter((pid) => panelWorkspace(pid) === ws);
  if (visible[visible.length - 1] === id) return false;
  const seq = dockOrder();
  const from = seq.indexOf(id);
  if (from < 0) return false;
  seq.splice(seq.length, 0, seq.splice(from, 1)[0]);
  setDockSequence(seq);
  return true;
}
// --8<-- end dock-order
// ---- dock drag and drop ---------------------------------------------------
// The grip is the only drag source so text selection, scrolling and the
// composer textarea keep working. dockDragId survives dragover (dataTransfer
// data is not readable until drop) and is cleared on dragend/drop.
let dockDragId = null;
// Live reorder preview: while a section is dragged over the dock it is moved
// into the slot it would land in, so the picture at mouse-release is exactly
// the resulting dock.order. dock.order stays untouched until drop; dragend,
// Escape or leaving the dock repaints the stored order.
let dockPreview = null;   // combined dockOrder() sequence currently painted
function clearDropMarks() {
  document.querySelectorAll(".panel.dragging")
    .forEach((el) => {
      el.classList.remove("dragging");
    });
  if (typeof clearDockGaps === "function") clearDockGaps();
  if (typeof document !== "undefined" && document.body) {
    document.body.classList.remove("dock-dragging", "dock-dragging-box",
      "dock-dragging-panel");
  }
  // A chip drag uses the same dockDragId; clear its extra state here so a drop
  // can never leave the strip stuck in "dragging" or an in-box slot live.
  if (typeof chipDragEl !== "undefined" && chipDragEl &&
      chipDragEl.setAttribute) {
    chipDragEl.setAttribute("aria-grabbed", "false");
  }
  if (typeof chipDragEl !== "undefined") chipDragEl = null;
  if (typeof chipDragId !== "undefined") chipDragId = null;
  dockDragId = null;
  dockPreview = null;
  dockDragBoxes = null;
  dockDropCellId = null;
}
// Which coordinate separates the dock's slots. The layout decides, not each
// panel's own aspect ratio: the default dock is one column of full-width
// panels, so every x midpoint coincides and counting them could only ever
// answer "front" or "end". Compare the spread of the visible section centres
// once per drag; a column separates along y, a row along x.
function dockDropAxis(rects) {
  const list = (rects || []).filter((rect) => rect &&
    (rect.width > 0 || rect.height > 0));
  if (!list.length) return "y";
  const span = (values) => Math.max.apply(null, values) - Math.min.apply(null, values);
  const x = span(list.map((rect) => rect.left + rect.width / 2));
  const y = span(list.map((rect) => rect.top + rect.height / 2));
  if (x !== y) return x > y ? "x" : "y";
  // One box (or coincident centres): fall back to the whole group's extent.
  const width = Math.max.apply(null, list.map((rect) => rect.left + rect.width))
    - Math.min.apply(null, list.map((rect) => rect.left));
  const height = Math.max.apply(null, list.map((rect) => rect.top + rect.height))
    - Math.min.apply(null, list.map((rect) => rect.top));
  return width > height ? "x" : "y";
}
// Visible sections and the pointer coordinate that counts as "past" them,
// frozen when the drag starts. Measuring live boxes made the two directions
// unequal: a rightward preview shifted the next section left, so the next
// right step needed a whole extra section while leftward still swapped on
// first contact. Frozen midpoints give every boundary one threshold.
let dockDragBoxes = null;
function dockDropBoxes(seq, find) {
  const found = [];
  (seq || []).forEach((pid) => {
    const el = find ? find(pid) : null;
    if (!el || !el.getBoundingClientRect) return;
    const rect = el.getBoundingClientRect();
    if (!rect || !(rect.width > 0 || rect.height > 0)) return;
    found.push({ id: pid, rect });
  });
  const axis = dockDropAxis(found.map((entry) => entry.rect));
  return found.map(({ id, rect }) => ({
    id,
    rect,
    axis,
    horizontal: axis === "x",
    mid: axis === "x" ? rect.left + rect.width / 2 : rect.top + rect.height / 2,
  }));
}
// A two-row dock is read row by row, so the pointer picks a row first and a
// slot inside it second. Grouping the frozen boxes by their top edge (a
// full-height panel starts at its row's top) gives that reading order even
// when a row is ragged or a panel spans both rows.
const DOCK_ROW_SLOP = 24;
function dockDropRows(boxes) {
  const rows = [];
  (boxes || []).slice().sort((a, b) => a.rect.top - b.rect.top).forEach((box) => {
    const last = rows[rows.length - 1];
    if (last && Math.abs(box.rect.top - last.top) <= DOCK_ROW_SLOP) {
      last.boxes.push(box);
    } else {
      rows.push({ top: box.rect.top, bottom: box.rect.top + box.rect.height,
                  boxes: [box] });
    }
    const row = rows[rows.length - 1];
    row.bottom = Math.max(row.bottom, box.rect.top + box.rect.height);
  });
  rows.forEach((row) => row.boxes.sort((a, b) => a.rect.left - b.rect.left));
  return rows;
}
// Bands instead of midpoints. A cell's extent is the slot it owns, so the
// pointer dropping anywhere inside the 2nd column takes the 2nd slot and
// entering the 3rd column commits 2->3 - there is no strip between two cells
// that answers nothing, and no band depends on where the dragged section
// used to sit. #890's midpoint plus its "seat past the hovered section"
// repair still needed the pointer past ~50% of the target while the excluded
// source ate the neighbouring band, which is the pixel precision the human
// reported (2nd slot "almost impossible", 2->3 "doesn't seem to catch").
//
// The dragged section keeps its own frozen cell. It resolves to the slot it
// already has (the cancel band) and, because it is measured like any other
// cell, it never narrows a neighbour's band: the travel to each neighbour is
// identical whether the source sits left or right of it.
//
// One hysteresis rule keeps a boundary from flickering: the cell the pointer
// already owns is held for DOCK_BAND_MARGIN past either edge, so leaving a
// cell costs the same distance as leaving it the other way.
const DOCK_BAND_MARGIN = 12;
let dockDropCellId = null;

function dockCellSpan(box, axis) {
  const rect = box.rect;
  const start = axis === "x" ? rect.left : rect.top;
  const size = axis === "x" ? rect.width : rect.height;
  return { start, end: start + size, size };
}
// The row whose extent contains the pointer; a pointer in the gap between two
// rows still picks the nearer row instead of a band that answers nothing.
function dockDropRow(rows, y) {
  let best = rows[0];
  let bestGap = Infinity;
  rows.forEach((row) => {
    const gap = y < row.top ? row.top - y : y > row.bottom ? y - row.bottom : 0;
    if (gap < bestGap) { best = row; bestGap = gap; }
  });
  return best;
}
// The cell whose extent contains the pointer. A gap between two cells belongs
// to the later cell, so the boundary is the earlier cell's trailing edge and
// crossing it commits the neighbour. The held cell wins for one margin past
// its own edges.
function dockCellUnder(cells, axis, pos) {
  let under = null;
  let underGap = Infinity;
  let underStart = -Infinity;
  cells.forEach((cell) => {
    const span = dockCellSpan(cell, axis);
    const gap = pos < span.start ? span.start - pos
      : pos > span.end ? pos - span.end : 0;
    // Later cells win a tie, so an inter-cell gap is the next slot's band.
    if (gap < underGap || (gap === underGap && span.start >= underStart)) {
      under = cell;
      underGap = gap;
      underStart = span.start;
    }
  });
  let last = null;
  cells.forEach((cell) => { if (cell.id === dockDropCellId) last = cell; });
  if (last && under && under.id !== last.id) {
    const span = dockCellSpan(last, axis);
    if (pos > span.start - DOCK_BAND_MARGIN &&
        pos < span.end + DOCK_BAND_MARGIN) return last;
  }
  return under;
}
// The source takes the target cell's place: a cell before the source means
// "before it", a cell after the source means "after it", and the source's own
// cell resolves to the slot it already owns (seat against the neighbour so
// the resolved position is the current one, not "unset").
function dockAnchorForCell(cellId, boxes, id) {
  const at = (wanted) => {
    for (let i = 0; i < boxes.length; i += 1) {
      if (boxes[i].id === wanted) return i;
    }
    return -1;
  };
  const from = at(id);
  const target = at(cellId);
  if (from < 0 || target < 0) return null;
  if (target === from) {
    if (from + 1 < boxes.length) {
      return { targetId: boxes[from + 1].id, after: false };
    }
    if (from > 0) return { targetId: boxes[from - 1].id, after: true };
    return null;
  }
  return { targetId: cellId, after: target > from };
}
// Pointer -> insertion anchor against the frozen boxes. The pointer's row is
// the one that contains it; inside that row the layout picks the axis, so
// several cells split on x while a single stacked cell splits on y. Dropping
// below a half-height panel in the first row therefore anchors into the
// second row; a single-axis rule would ignore y entirely on a wide dock.
function dockDropAnchor(pointer, boxes, id) {
  const all = (boxes || []).filter((box) => box && box.rect &&
    (box.rect.width > 0 || box.rect.height > 0));
  if (all.length < 2) return null;
  const rows = dockDropRows(all);
  if (!rows.length) return null;
  const x = Number(pointer && pointer.x) || 0;
  const y = Number(pointer && pointer.y) || 0;
  const row = dockDropRow(rows, y);
  const inRow = row.boxes;
  // Two cells sharing a row are side by side, so x splits them. A row with a
  // single cell takes the dock's own axis: a wide panel in a stacked column
  // still resolves on y, exactly like the single-column dock.
  const axis = inRow.length > 1 ? "x"
    : dockDropAxis(all.map((box) => box.rect));
  const cell = dockCellUnder(inRow, axis, axis === "x" ? x : y);
  if (!cell) return null;
  dockDropCellId = cell.id;
  return dockAnchorForCell(cell.id, all, id);
}
// Columns at desktop, stacked under 900px: the insert side uses the same axis
// the drag froze (falling back to the layout helper when no drag is live), so
// a wide panel in a column splits on y and in a row on x.
function dropAfter(el, e) {
  const rect = el.getBoundingClientRect();
  const frozen = dockDragBoxes || [];
  const axis = frozen.length ? frozen[0].axis : dockDropAxis([rect]);
  if (axis === "x") return e.clientX > rect.left + rect.width / 2;
  return e.clientY > rect.top + rect.height / 2;
}
// Paint a combined order without touching dock state. Panels move in the DOM
// (the default grid and the stacked layout read document order) and
// --dock-order is refreshed for the flex columns layout; Send work is ordered
// by CSS only, so its textarea is never detached.
function paintDockOrder(seq) {
  const left = $("#left");
  if (!left) return false;
  const boxed = (id) => (typeof boxForPanel === "function" ? boxForPanel(id) : null);
  // A panel stacked in a container previews inside its own body; everything
  // else keeps previewing as a direct child of #left.
  seq.forEach((id) => {
    const box = boxed(id);
    const el = box ? panelEl(id) : null;
    const body = box
      ? document.querySelector('#left .box[data-panel="' + box + '"] .box-body')
      : null;
    if (el && body && el.parentNode === left) body.appendChild(el);
  });
  // Containers are sections too: the preview paints the one unified sequence,
  // so dropping a panel past a box moves the box to its new neighbour as well.
  const wanted = seq.filter((id) => !boxed(id)).map(panelEl)
    .filter((el) => el && el.parentNode === left);
  if (!wanted.length) return false;
  wanted.forEach((el) => left.appendChild(el));
  seq.forEach((id, index) => {
    if (boxed(id)) return;
    const el = panelEl(id);
    if (el) el.style.setProperty("--dock-order", String(index));
  });
  if (dockDragId) renderDockGaps(left);
  return true;
}
// Move the dragged section into its candidate slot. Re-inserting only when
// the candidate sequence changes keeps dragover from thrashing the DOM. The
// dragged section itself is no longer a drop target (it now sits under the
// pointer), so hovering it holds the current preview instead of oscillating
// between "before" and "after".
function previewDockDrop(id, seq) {
  if (!seq || !seq.length) return false;
  if (dockPreview && dockPreview.join("\u0000") === seq.join("\u0000")) return true;
  if (!paintDockOrder(seq)) return false;
  dockPreview = seq;
  return true;
}
function revertDockPreview() {
  const seq = dockSections();
  if (dockPreview) {
    dockPreview = null;
    paintDockOrder(seq);
  }
}
// Commit exactly what the preview showed. Unchanged previews cannot reach
// here (drop skips them) but the guard keeps a stray save out of storage.
function commitDockPreview(seq) {
  const current = dockSections();
  if (!seq || seq.length !== current.length) return;
  if (seq.every((id, index) => id === current[index])) return;
  setDockSections(seq.slice());
}
// Switching workspaces keeps each set's hidden map, so hiding Inbox in the
// Inbox workspace does not also hide it in Projects.
function setWorkspace(id) {
  const ws = workspaceById(id);
  dock.hiddenWs[dock.workspace] = dock.hidden;
  dock.workspace = ws;
  dock.hidden = dock.hiddenWs[ws] || (dock.hiddenWs[ws] = {});
  saveDock();
  applyDock();
  // A switch is a page change, not a scroll: a dock left scrolled keeps the
  // previous workspace's rows under the pointer and reads as a stale panel.
  if (typeof document !== "undefined") {
    const scroller = document.querySelector("main");
    if (scroller) { scroller.scrollTop = 0; scroller.scrollLeft = 0; }
    if (typeof refreshMobileShell === "function") refreshMobileShell();
  }
  loadWorkspacePanels(ws);
}
// A workspace that reveals a lazy panel gets one fresh page, not a poll.
function loadWorkspacePanels(wsId) {
  if (typeof syncVisiblePanelsSoon === "function") { syncVisiblePanelsSoon(); return; }
  const panels = workspacePanels(wsId);
  if (panels.indexOf("artifacts") !== -1) loadArtifacts({ reset: true });
  if (panels.indexOf("metrics") !== -1) loadMetrics({ force: true });
}
// Assign a panel to a workspace: one call moves it there and out of its old
// workspace, because placement is a single home, not per-workspace booleans.
// Send work uses this path too, which is what caps it at one workspace.
function assignPanel(id, wsId) {
  if (WORKSPACE_PANELS.indexOf(id) < 0 &&
      !(typeof isProjectDashId === "function" && isProjectDashId(id))) return;
  if (typeof isProjectDashId === "function" && isProjectDashId(id) &&
      typeof ensureProjectDashPanel === "function") {
    ensureProjectDashPanel(id);
  }
  const ws = workspaceById(wsId);
  if (panelWorkspace(id) === ws) return;
  dock.placement[id] = ws;
  // A panel has exactly one home. Rehoming it must release its container, or
  // it would stay parented in a box that now belongs to another workspace
  // (hidden, so the panel vanishes from its new home). Its new home needs a
  // container too: a panel paints only as a box member.
  if (dock.boxParent && dock.boxParent[id]) delete dock.boxParent[id];
  if (id !== COMPOSE) dock.boxParent[id] = ensureBoxFor(ws);
  // Bringing the logs section into a workspace is the opt-in that makes it
  // render there (the default for a workspace that never opted in is none).
  if (id === "logs") dock.logsSeen = true;
  if (id === "project-services") dock.projectServicesSeen = true;
  if (id === "tools") dock.toolsSeen = true; if (id === "routines") dock.routinesSeen = true;
  // The moved panel appears in its new home; drop any stale hide flag so the
  // assignment is visible immediately.
  WORKSPACES.forEach((other) => { delete dock.hiddenWs[other][id]; });
  delete dock.hidden[id];
  saveDock();
  applyDock();
  loadWorkspacePanels(ws);
}
// One width control for Following and every layout container: flex/30/40/50
// is stored and painted the same way.
function applyPanelWidth(id, value) {
  const el = panelEl(id);
  const width = composeWidthValue(value);
  if (el) {
    el.classList.toggle("ws-fixed", width !== "flex");
    if (width === "flex") el.style.removeProperty("--compose-w");
    else el.style.setProperty("--compose-w", composeWidthCss(width));
  }
  document.querySelectorAll('[data-panel-width="' + id + '"] [data-width]')
    .forEach((btn) => {
      const on = composeWidthValue(btn.dataset.width) === width;
      btn.classList.toggle("on", on);
      btn.setAttribute("aria-pressed", on ? "true" : "false");
    });
}
function applyFollowWidth() {
  dock.followWidth = composeWidthValue(dock.followWidth);
  applyPanelWidth("follow", dock.followWidth);
}
function setFollowWidth(value) {
  dock.followWidth = composeWidthValue(value);
  saveDock();
  applyDock();
}
function hidePanel(id) {
  if (WORKSPACE_PANELS.indexOf(id) < 0 &&
      !(typeof isProjectDashId === "function" && isProjectDashId(id))) return;
  dock.hidden[id] = true;
  saveDock();
  applyDock();
}
// A panel hidden on another workspace opens here: assignment moves its single
// placement to the active workspace and clears the hide everywhere, so it
// appears on this workspace and leaves the hidden list.
// Show a panel on a named workspace: a panel that lives elsewhere moves here
// (assignPanel clears every hide), a panel already here just loses its hide.
function showPanelOn(id, wsId) {
  const known = WORKSPACE_PANELS.indexOf(id) >= 0 ||
    (typeof isProjectDashId === "function" && isProjectDashId(id));
  if (!known) return;
  if (typeof isProjectDashId === "function" && isProjectDashId(id)) {
    if (typeof registerProjectDash === "function") registerProjectDash(id);
    if (typeof ensureProjectDashPanel === "function") ensureProjectDashPanel(id);
  }
  const ws = workspaceById(wsId);
  if (id === "logs") {
    dock.logsSeen = true;
    if (typeof ensureLogsLoaded === "function") ensureLogsLoaded();
  }
  if (id === "project-services") dock.projectServicesSeen = true;
  if (id === "tools") dock.toolsSeen = true; if (id === "routines") dock.routinesSeen = true;
  if (panelWorkspace(id) !== ws) { assignPanel(id, ws); return; }
  delete (dock.hiddenWs[ws] || {})[id];
  delete dock.hidden[id];
  // Showing a panel is not enough any more: it paints only inside a container,
  // so give it one on this workspace (the stored order keeps its slot).
  if (id !== COMPOSE && !boxForPanel(id)) dock.boxParent[id] = ensureBoxFor(ws);
  saveDock();
  applyDock();
}
function showPanel(id) {
  showPanelOn(id, dock.workspace);
}
// The last-activated panel is held by id, never by its position in the strip:
// the strip is rebuilt on every applyDock(), so a slot would name a different
// panel after an add, remove or rehome. An unknown id means none. Nothing is
// painted from it - it is an activation record, not a resting state.
function selectedDockPanel() {
  return dock.selected && (WORKSPACE_PANELS.indexOf(dock.selected) >= 0 ||
    (typeof isProjectDashId === "function" && isProjectDashId(dock.selected)))
    ? dock.selected : "";
}
// Record the activation by panel id (never a strip slot, so a rebuilt strip
// cannot point it at a neighbour) and mirror it onto the dock bar. No chip is
// painted: the panel the selection reveals is the cue, and a resting mark on a
// chip read as a selected option on every reload (2026-11-28 human report).
// Any mark an older build left in the DOM is cleared here.
function markDockSelection(id) {
  const known = WORKSPACE_PANELS.indexOf(id) >= 0 ||
    (typeof isProjectDashId === "function" && isProjectDashId(id));
  dock.selected = known ? id : "";
  const bar = $("#dock-bar");
  if (bar && bar.dataset) bar.dataset.selectedPanel = dock.selected;
  document.querySelectorAll("#dock-pull [data-panel]")
    .forEach((chip) => {
      chip.classList.remove("on");
      chip.removeAttribute("aria-current");
    });
}
// The header strips place a panel only from a drop or the keyboard; a pointer
// click does nothing, and a chip never places a panel beside a box. A
// selection is a reveal inside a container on the active workspace: a panel
// that lives elsewhere is rehomed (assignPanel also boxes it), an unboxed one
// gets a container, and a hidden one loses its hide. Everything goes through
// saveDock()/applyDock(), so the painted order and the stored payload agree
// and a reload shows the same panel inside the same box.
function selectDockPanel(id) {
  const known = WORKSPACE_PANELS.indexOf(id) >= 0 ||
    (typeof isProjectDashId === "function" && isProjectDashId(id));
  if (!known) return false;
  if (typeof isProjectDashId === "function" && isProjectDashId(id) &&
      typeof ensureProjectDashPanel === "function") {
    ensureProjectDashPanel(id);
  }
  const ws = workspaceById(dock.workspace);
  if (id === "logs") {
    dock.logsSeen = true;
    if (typeof ensureLogsLoaded === "function") ensureLogsLoaded();
  }
  if (id === "project-services") dock.projectServicesSeen = true;
  if (id === "tools") dock.toolsSeen = true; if (id === "routines") dock.routinesSeen = true;
  if (panelWorkspace(id) !== ws) {
    assignPanel(id, ws);
  } else {
    delete (dock.hiddenWs[ws] || {})[id];
    delete dock.hidden[id];
    // A panel paints only inside a container, so an unboxed selection needs
    // the workspace container before it can be revealed.
    if (id !== COMPOSE && !boxForPanel(id)) dock.boxParent[id] = ensureBoxFor(ws);
  }
  dock.selected = id;
  saveDock();
  applyDock();
  markDockSelection(id);
  // The mobile shell's pages are containers; land on the page that shows this
  // panel and keep the tab highlight on that page id.
  if (typeof mobileShell === "object" && mobileShell && mobileShell.on &&
      typeof selectMobilePanel === "function") {
    const page = mobilePageFor(id);
    if (page) selectMobilePanel(page, { noScroll: false });
  }
  return true;
}
// The four workspace buttons are served in the markup; this only mirrors the
// active state into the DOM (aria-selected plus roving tabindex), so the
// header names the active workspace even before the first paint.
// The button is only its number; the title and the header caption describe
// what currently lives there, generated from the real panel set.
function workspaceSummary(id) {
  const names = workspaceSections(id).map(panelName);
  return names.length ? names.join(", ") : "no panels";
}
function renderWorkspaces() {
  document.querySelectorAll("#dock-workspaces [data-workspace]").forEach((btn) => {
    const id = workspaceById(btn.dataset.workspace);
    const on = id === dock.workspace;
    const title = "Workspace " + workspaceLabel(id) + ": " + workspaceSummary(id);
    btn.textContent = workspaceLabel(id);
    btn.title = title;
    btn.setAttribute("aria-label", title);
    btn.classList.toggle("on", on);
    // A needs_input in an outbox (or Send work's Respond tab) that lives on
    // another workspace raises that workspace's tab, so the question is
    // reachable without hunting panels.
    btn.classList.toggle("needs",
      typeof workspaceNeedsFlag === "function" && workspaceNeedsFlag(id));
    btn.setAttribute("aria-selected", on ? "true" : "false");
    btn.tabIndex = on ? 0 : -1;
  });
}
// The Add Panel menu is the desktop header's only panel selector. Its button
// is a disclosure, not a menu button: #dock-pull is a group of draggable
// buttons, so the control advertises aria-expanded/aria-controls only (an
// aria-haspopup would promise menu keyboard semantics the group does not
// have). The button is fixed-size, so the header never grows with the panel
// set. Only the button, Escape and a click outside write the hidden
// attribute: a drop rebuilds the chips in place (renderPullTabs) and can never
// close the menu, so several panels can be dragged in without reopening it.
function panelMenuOpen() {
  const menu = $("#dock-pull");
  return !!menu && !menu.hidden;
}
function setPanelMenuOpen(open) {
  const menu = $("#dock-pull");
  const button = $("#dock-add-panel");
  if (!menu) return;
  menu.hidden = !open;
  if (button) button.setAttribute("aria-expanded", open ? "true" : "false");
}
// One chip per section that is NOT painted on the active workspace. A panel
// already on screen has no add action left, so it is not offered again; a
// panel hidden here, unboxed, or homed on another workspace is exactly what
// the menu is for: its chip drags it into a box on this workspace, which
// rehomes and unhides it (human 2026-11-29: "add panel menu should not show
// already visible panels"). Send work is a dock section like any other: the
// PANELS-only filter predated the general menu and left it unreachable on
// workspaces 2-4, so it is offered by the same paint rule now (human
// 2026-11-29). A hidden Send work is a menu chip too - never a standalone
// restore control - so the menu is the only panel badge surface
// in the header; '+ Dashboard' is a separate control for project dashboards
// (human 2027-01-01). Dynamic project-dash:* panels are never chips here:
// the header +Dashboard menu is the only dashboard selector outside the
// layouts they already sit in.
function renderPullTabs() {
  const box = $("#dock-pull");
  if (!box) return;
  const seq = typeof dockOrder === "function" ? dockOrder() : dock.order;
  const panels = seq.filter((id) => WORKSPACE_PANELS.indexOf(id) >= 0);
  const paints = typeof panelPaintsHere === "function"
    ? panelPaintsHere
    : (id) => panelVisible(dock.hidden, id) &&
             (id === COMPOSE || !!boxForPanel(id));
  const tabs = panels.filter((id) => !paints(id));
  const unseenNeeds = typeof outboxUnseenNeeds === "function"
    ? outboxUnseenNeeds().length : 0;
  const waitingAnswers = typeof respondPendingCount === "function"
    ? respondPendingCount() : 0;
  box.innerHTML = "";
  // Every panel can already be on this workspace: the disclosure stays, so
  // the header never shifts, and the menu says why it is empty instead of
  // reading as a broken control.
  if (!tabs.length) {
    const note = document.createElement("span");
    note.className = "pull-empty";
    note.textContent = "Every panel is on this workspace";
    box.appendChild(note);
    return;
  }
  tabs.forEach((id) => {
    const name = panelName(id);
    const home = panelWorkspace(id);
    // A chip is a drag source for a panel that has no painted grip here; the
    // drop is what rehomes it, into the container it is released on.
    wirePanelChip(box, id, {
      className: "pull-tab",
      badge: id === "outbox" ? unseenNeeds : (id === COMPOSE ? waitingAnswers : 0),
      title: home === dock.workspace
        ? "Drag " + name + " into a box to show it"
        : "Drag " + name + " from workspace " +
          workspaceLabel(home) + " into a box here",
    });
  });
}
function renderDock() {
  renderWorkspaces();
  renderPullTabs();
  // The strip is rebuilt here, so the chosen id is re-marked after every
  // render instead of being carried by a node that no longer exists.
  if (typeof markDockSelection === "function") markDockSelection(dock.selected);
  applyOutboxAttention();
  if (typeof applyRespondAttention === "function") applyRespondAttention();
}
let syncVisibleQueued = false;
// applyDock runs on every layout change (workspace switch, show/hide, drag);
// coalesce to one microtask so one gesture never fires a load twice.
function syncVisiblePanelsSoon() {
  if (syncVisibleQueued) return;
  syncVisibleQueued = true;
  Promise.resolve().then(() => {
    syncVisibleQueued = false;
    if (typeof syncVisiblePanels === "function") syncVisiblePanels();
  });
}
function applyDock() {
  const left = $("#left");
  // Keyboard users activate an arrow with Enter/Space; moving the section must
  // not drop focus to the page so the next press still reorders.
  const active = document.activeElement;
  const keepFocus = active && left.contains(active) && active.closest(".ph-tools") ? active : null;
  restorePanelHomes();
  syncBoxes();
  const reordered = applyPanelOrder(left, dock.order, panelEl);
  // Containers are dock sections too: one unified order (panels plus boxes at
  // their stored slots) paints document order for the stacked page and
  // --dock-order for the flex columns layout, so a box can sit between or past
  // plain panels and that same order survives a reload.
  const sections = dockRenderSections();
  applySectionOrder(left, sections);
  sections.forEach((id, index) => {
    const el = panelEl(id);
    if (el) el.style.setProperty("--dock-order", String(index));
  });
  // Every panel is considered, not only the ids a stored order happens to
  // list: a payload that dropped an id kept that panel painted on every
  // workspace, so its old neighbours squeezed the selected workspace into a
  // narrow column. Placement is the partition, so it decides visibility.
  // (dock.order itself is completed with every PANEL at load, so this loop is
  // the belt to that braces; Send work is not in order and is handled below.)
  WORKSPACE_PANELS.forEach((id) => {
    const el = panelEl(id);
    if (!el) return;
    // Panel paint lives in one helper: box membership on the panel's own
    // workspace plus its hide map. A panel with no container has no home
    // anywhere, so it is hidden on every workspace until an Add Panel chip
    // drags it into one (placement and hide stay stored meanwhile). Send work
    // is the one non-panel section: it lives in its own dock slot (or inside a
    // container when the human drags it there), so it paints on the
    // workspace/hide rule alone.
    el.classList.toggle("hidden-panel", !panelPaintsHere(id));
  });
  if (typeof projectDashPanelIds === "function") {
    projectDashPanelIds().forEach((id) => {
      const el = panelEl(id);
      if (!el) return;
      el.classList.toggle("hidden-panel", !panelPaintsHere(id));
    });
  }
  // Containers: one section per box on this workspace, its width control in
  // sync with the stored choice, and an empty hint when nothing is stacked.
  (dock.boxes || []).forEach((id) => {
    const el = panelEl(id);
    if (!el) return;
    el.classList.toggle("hidden-panel", !boxVisible(id));
    applyPanelWidth(id, boxWidth(id));
  });
  const boxMoved = applyBoxMembership();
  syncBoxChildMoveTools();
  applyBoxTitles();
  // A drag may still be in flight while a poll re-renders: keep the live
  // preview painted instead of snapping panels back under the pointer.
  if (dockPreview) paintDockOrder(dockPreview);
  if (dockDragId) renderDockGaps(left);
  const empty = $("#ws-empty");
  if (empty) {
    const none = workspacePanels(dock.workspace).length === 0 &&
                 workspaceBoxes(dock.workspace).length === 0 &&
                 !(panelWorkspace(COMPOSE) === workspaceById(dock.workspace) &&
                   !dock.hidden[COMPOSE]);
    empty.hidden = !none;
    if (none) {
      empty.textContent = "Workspace " + workspaceLabel(dock.workspace) +
        " has no boxes. Drag a panel from the header into a box, or add one " +
        "with + Box.";
    }
  }
  const compose = panelEl("compose");
  if (compose) {
    compose.classList.toggle("hidden-panel",
      !panelVisible(dock.hidden, COMPOSE));
  }
  applyFollowWidth();
  renderDock();
  syncPanelPoller();
  if (typeof syncPrPoller === "function") syncPrPoller();
  if (typeof syncVisiblePanelsSoon === "function") syncVisiblePanelsSoon();
  if ((reordered || boxMoved) && keepFocus && keepFocus.isConnected) keepFocus.focus({ preventScroll: true });
}
function initDock() {
  loadDock();
  if (typeof ensureProjectDashPanels === "function") ensureProjectDashPanels();
  const wireIds = typeof projectDashPanelIds === "function"
    ? WORKSPACE_PANELS.concat(projectDashPanelIds()) : WORKSPACE_PANELS;
  wireIds.forEach((id) => {
    const el = panelEl(id);
    if (!el) return;
    const h2 = el.querySelector("h2");
    if (!h2 || h2.querySelector(".ph-tools")) return;
    const tools = document.createElement("span");
    tools.className = "ph-tools";
    // No drag handle and no close control: a panel is permanent. The head
    // itself is the keyboard control, so reorder (arrows) and workspace move
    // (Alt+1-4) survive without a grab affordance.
    h2.tabIndex = 0;
    h2.title = "Arrow keys reorder; Alt+1-4 sends this section to a workspace";
    h2.setAttribute("aria-label",
      (el.dataset.name || id) +
      ". Arrow keys reorder this section; Alt plus 1 to 4 moves it to a workspace.");
    h2.onkeydown = (e) => {
      if (e.altKey && /^[1-4]$/.test(e.key)) {
        e.preventDefault();
        movePanelToWorkspace(id, "w" + e.key);
        return;
      }
      const dir = (e.key === "ArrowLeft" || e.key === "ArrowUp") ? -1
        : (e.key === "ArrowRight" || e.key === "ArrowDown") ? 1 : 0;
      if (!dir) return;
      e.preventDefault();
      // A boxed panel is confined to its siblings: the global neighbour is
      // usually a non-member, which made the arrow look broken.
      if (boxForPanel(id)) movePanelInBox(id, dir);
      else movePanel(id, dir);
    };
    // One drag handle per section. Entering drag mode from the grip (not the
    // whole panel) keeps text selection, scrolling and the composer textarea
    // usable; the grip is also the keyboard control. The mobile gate hides it.
    const grip = document.createElement("button");
    grip.type = "button";
    grip.className = "ph-grip";
    grip.textContent = "⠿";
    grip.draggable = true;
    grip.title = "Drag to reorder; arrow keys move; Alt+1-4 sends to a workspace";
    grip.setAttribute("aria-label",
      "Reorder " + (el.dataset.name || id) +
      ". Drag, use the arrow keys, or press Alt plus 1 to 4 to move workspaces.");
    grip.onkeydown = (e) => {
      if (e.altKey && /^[1-4]$/.test(e.key)) {
        e.preventDefault();
        movePanelToWorkspace(id, "w" + e.key);
        return;
      }
      const dir = (e.key === "ArrowLeft" || e.key === "ArrowUp") ? -1
        : (e.key === "ArrowRight" || e.key === "ArrowDown") ? 1 : 0;
      if (!dir) return;
      e.preventDefault();
      if (boxForPanel(id)) movePanelInBox(id, dir);
      else movePanel(id, dir);
    };
    // Cancelled drag (Escape, drop outside, leaving the dock) is handled by
    // endSectionDrag: it repaints the stored order and drops every mark.
    grip.addEventListener("dragstart", (e) => startSectionDrag(e, el, id, grip));
    grip.addEventListener("dragend", endSectionDrag);
    // No drag handler on a member panel: its only targets are the containing
    // box's body and the insertion slots inside that body, and both are wired
    // by buildBoxEl. A panel (or a box) released on the page background, the
    // header or another panel therefore changes nothing.
    tools.append(grip);
    // Child-scoped move buttons: CSS reveals them only while the panel sits
    // in a .box-body, which always stacks, so the direction is always up/down
    // and syncBoxChildMoveTools() keeps their wording and bounds in step.
    const movePrev = document.createElement("button");
    movePrev.type = "button";
    movePrev.className = "ph-box-move ph-box-prev";
    movePrev.textContent = "\u25B2";
    movePrev.onclick = (e) => { e.stopPropagation(); movePanelInBox(id, -1); };
    const moveNext = document.createElement("button");
    moveNext.type = "button";
    moveNext.className = "ph-box-move ph-box-next";
    moveNext.textContent = "\u25BC";
    moveNext.onclick = (e) => { e.stopPropagation(); movePanelInBox(id, 1); };
    tools.append(movePrev, moveNext);
    const hide = document.createElement("button");
    hide.type = "button";
    hide.className = "ph-hide";
    hide.textContent = "×";
    hide.title = "Hide section";
    hide.setAttribute("aria-label", "Hide section");
    hide.onclick = (e) => { e.stopPropagation(); hidePanel(id); };
    tools.append(hide);
    // Artifacts/PRs keep their controls in the head row and Send work keeps
    // its tabs there: drop the tools onto that row so one control cluster
    // sits top-right of the header, pushed right by the row's own flex
    // (.ph-tools margin-left:auto), instead of crowding the title.
    const toolHost = h2.parentElement &&
      (h2.parentElement.classList.contains("art-head-row") ||
       h2.parentElement.classList.contains("compose-head")) ? h2.parentElement : h2;
    toolHost.appendChild(tools);
  });
  document.querySelectorAll("#dock-workspaces [data-workspace]").forEach((btn, index) => {
    btn.onclick = () => {
      setWorkspace(btn.dataset.workspace);
      if (btn.dataset.workspace === panelWorkspace("outbox") && outboxUnseenNeeds().length) {
        focusOutbox();
      }
    };
    btn.onkeydown = (e) => {
      const next = workspaceStep(index, e.key, WORKSPACES.length);
      if (next === index) return;
      e.preventDefault();
      setWorkspace(WORKSPACES[next].id);
      const buttons = document.querySelectorAll("#dock-workspaces [data-workspace]");
      if (buttons[next]) buttons[next].focus();
    };
  });
  document.querySelectorAll("#follow-width [data-width]").forEach((btn) => {
    btn.onclick = () => setFollowWidth(btn.dataset.width);
  });
  // The dock background is not a drop target: a container inserts only when
  // it is released on another container, and a panel only inside a box body.
  // The gutter between boxes therefore leaves the browser's default (no-drop)
  // cursor and a release there changes nothing.
  const addBoxButton = $("#dock-add-box");
  if (addBoxButton) addBoxButton.onclick = () => addBox(dock.workspace);
  // The Add Panel button toggles its menu. A chip click, a chip drag and a
  // drop inside the menu never reach the outside-click handler, so a drop
  // leaves the menu open for the next panel.
  const addPanelButton = $("#dock-add-panel");
  if (addPanelButton) {
    addPanelButton.onclick = (e) => {
      if (e && e.stopPropagation) e.stopPropagation();
      setPanelMenuOpen(!panelMenuOpen());
    };
  }
  if (document.addEventListener) {
    document.addEventListener("click", (e) => {
      if (!panelMenuOpen()) return;
      const host = $("#dock-add");
      if (host && e.target && host.contains && host.contains(e.target)) return;
      setPanelMenuOpen(false);
    });
    document.addEventListener("keydown", (e) => {
      if (e.key !== "Escape" || !panelMenuOpen()) return;
      setPanelMenuOpen(false);
      const button = $("#dock-add-panel");
      if (button && button.focus) button.focus();
    });
  }
  // Escape cancels the gesture: the live preview is reverted to the pre-drag
  // layout and every drop mark is cleared. A cancelled or off-window release
  // is covered by dragend.
  if (document.addEventListener) {
    document.addEventListener("keydown", (e) => {
      if (e.key !== "Escape" || !dockDragId) return;
      revertDockPreview();
      clearDropMarks();
    });
  }
  if (typeof initComposeTabs === "function") initComposeTabs();
  applyDock();
}

// ---- Following panel: width
// Following is an ordinary dock section: the shared flex/30/40/50 width
// control, no height control, and it fills the two-row dock.
function initFollowPanel() {
  applyFollowWidth();
  measureChrome();
}
// The header height feeds the sticky offset; the old bottom-bar row that
// needed a reserved height is a normal grid item now.
function measureChrome() {
  const header = document.querySelector("header");
  const root = document.documentElement;
  if (header && root) root.style.setProperty("--header-h", header.offsetHeight + "px");
}
if (typeof window !== "undefined") window.addEventListener("resize", measureChrome);
// initDock() is called at the bottom with the rest of the boot sequence: it
// reaches syncPanelPoller(), whose `let panelPollKey` is declared further down
// the file. Calling it here read that binding before initialization, threw
// ReferenceError, and aborted the script before the first fetch — every panel
// stayed on its static "loading…" placeholder.

// ---- answer a needs_input message from the panel ----------------------
let answerMessageId = null;
// Unsent answers survive a re-render, keyed by message id.
const answerDrafts = new Map();
// Questions seen for a needs_input message, kept so a run that has no result
// yet cannot blank the answer box.
const answerDetails = new Map();
// The control that held focus before a re-render, so it can be handed back.
let answerFocus = null; // { id, field: "input" | "send" }
// Messages answered from this tab. The POST response is authoritative, so a
// poll that still reports needs_input must not bring the answer form back.
const answeredMessages = new Map(); // id -> { text }

function answerWrap() {
  const box = $("#d-answer");
  return box ? box.querySelector(".answer-box") : null;
}
// #d-answer belongs to exactly one message at a time. The owner tag lets a run
// switch drop a panel (form or "Answer sent" entry) that belongs elsewhere.
function answerPanelOwner() {
  const box = $("#d-answer");
  return box ? (box.dataset.messageId || "") : "";
}
function clearAnswerPanel() {
  const box = $("#d-answer");
  if (!box) return;
  captureAnswerDraft();
  box.innerHTML = "";
  box.dataset.messageId = "";
  answerMessageId = null;
  answerFocus = null;
}
function setAnswerSelection(input, draft) {
  if (!draft) return;
  try {
    input.setSelectionRange(draft.start, draft.end);
  } catch (e) { /* textarea not ready */ }
}
function captureAnswerDraft() {
  const wrap = answerWrap();
  if (!wrap || !answerMessageId) return;
  const input = wrap.querySelector("textarea");
  const active = document.activeElement;
  if (input) {
    answerDrafts.set(answerMessageId, {
      value: input.value,
      start: input.selectionStart,
      end: input.selectionEnd,
      scroll: input.scrollTop,
    });
  }
  const focused = !!(active && wrap.contains(active));
  answerFocus = focused
    ? { id: answerMessageId, field: active.tagName === "BUTTON" ? "send" : "input" }
    : null;
}
// Auto-follow must not tear down an answer the human is writing: block while
// the form has focus, and while it holds unsaved text even after a blur.
function answerBlocksFollow() {
  const wrap = answerWrap();
  if (!wrap || !answerMessageId) return false;
  const active = document.activeElement;
  if (active && wrap.contains(active)) return true;
  const input = wrap.querySelector("textarea");
  return !!(input && input.value.trim());
}
function answerStatus(text, kind) {
  const box = $("#d-answer");
  const wrap = box.querySelector(".answer-box");
  if (!wrap) return;
  let status = wrap.querySelector(".answer-status");
  if (!status) {
    status = document.createElement("div");
    wrap.appendChild(status);
  }
  status.className = "answer-status " + (kind || "");
  status.textContent = text;
}
// The questions a run actually reported, or null when it reported no result
// yet. An empty array is a real answer ("the run asked nothing") and must
// never be confused with "no result", or a stale list would replay.
function reportedQuestions(result) {
  if (!result || !Array.isArray(result.questions)) return null;
  return result.questions.filter((q) => typeof q === "string" && q.trim());
}

// Keep the questions of the last run that reported a result, so a run that
// just started (no result yet) cannot leave an empty answer box. A run that
// reports questions: [] clears the memo: its questionless state is current.
function rememberAnswerDetail(m, result) {
  if (!m) return;
  if (m.state !== "needs_input") {
    answerDetails.delete(m.id);
    return;
  }
  const qs = reportedQuestions(result);
  if (qs === null) return;
  if (qs.length) answerDetails.set(m.id, { questions: qs.slice() });
  else answerDetails.delete(m.id);
}

// The answer replaced the form locally as soon as the POST succeeded. Keep a
// history entry in its place until the message leaves the detail view.
function renderAnsweredEntry(id) {
  const box = $("#d-answer");
  if (!box) return;
  const note = answeredMessages.get(id);
  box.innerHTML = "";
  answerMessageId = null;
  box.dataset.messageId = id;
  const entry = document.createElement("div");
  entry.className = "answer-box answered";
  entry.dataset.id = id;
  const head = document.createElement("h3");
  head.textContent = "Answer sent";
  entry.appendChild(head);
  const sent = document.createElement("div");
  sent.className = "answer-msg answer-sent";
  sent.textContent = (note && note.text) || "";
  entry.appendChild(sent);
  box.appendChild(entry);
}

// The local "Answer sent" entry yields to a newer server attempt: a message
// that comes back needing input with more attempts is a new question, so the
// sent entry must not mask its form on every later render.
function answerEntry(m) {
  const note = answeredMessages.get(m.id);
  if (!note) return null;
  const attempts = Number(m.attempts);
  if (Number.isFinite(attempts) && Number.isFinite(note.attempts) && attempts > note.attempts) {
    answeredMessages.delete(m.id);
    return null;
  }
  return note;
}

function renderAnswerBox(m, result) {
  const box = $("#d-answer");
  rememberAnswerDetail(m, result);
  // A form the human is writing in is never rebuilt: same message, focused or
  // still holding unsaved text. Rebuilding would reset selection and scroll.
  const sameMessage = !!(answerMessageId && m && m.id === answerMessageId);
  if (sameMessage && answerBlocksFollow()) return;
  const answered = m ? answerEntry(m) : null;
  if (answered) {
    answerFocus = null;
    renderAnsweredEntry(m.id);
    return;
  }
  captureAnswerDraft(); // read the old form before this render replaces it
  box.innerHTML = "";
  box.dataset.messageId = m ? m.id : "";
  answerMessageId = null;
  const restore = !!(m && answerFocus && answerFocus.id === m.id);
  if (!m || m.state !== "needs_input") {
    answerFocus = null;
    return;
  }
  answerMessageId = m.id;
  const form = answerFormElement(m, result, {
    onSent: (answeredId) => {
      answerFocus = null;
      respondSelectedId = answeredId;
      respondSelectedMessage = m;
      // Show the confirmation in the still-open Respond tab, then refresh
      // the tab before the next poll: other waiting items keep it open with
      // the decremented count, while the last answer hides it and falls
      // back to New at once instead of persisting until a reload.
      renderAnsweredEntry(answeredId);
      if (typeof applyRespondAttention === "function") applyRespondAttention();
      loadOverview();
      // Adopt the server state once, and only while this message is still the
      // one on screen. A delayed re-open used to pull the human back to the
      // answered task seconds after they had selected another one.
      if (state.messageId === m.id) {
        openMessage(m.id, { keepRun: true, reveal: false }).catch(() => {});
      }
    },
  });
  box.appendChild(form.wrap);
  if (restore) {
    const target = answerFocus.field === "send" ? form.send : form.input;
    requestAnimationFrame(() => {
      if (!box.contains(target)) return;
      target.focus();
      if (target === form.input) {
        setAnswerSelection(form.input, form.draft);
        form.input.scrollTop = (form.draft && form.draft.scroll) || 0;
      }
    });
  } else {
    answerFocus = null;
  }
}

// The answer form (human request 2026-12-26): one clearly stated question up
// front, the run's optional recommendation with an "Accept recommendation"
// control beside the textarea for the human's own answer, and only the extra
// reasoning behind a collapsed disclosure. Older runs bury the ask in a
// paragraph or pack a numbered decision into one cell ("(1) Approve … —
// recommended: approve; alternatives: amend / hold"): the ask is lifted out
// and each numbered option becomes a row with its advice. A plain question
// string is shown in full, never cut to a teaser.
const ANSWER_DETAIL_MAX = 600;
function answerCollapse(text) {
  return String(text == null ? "" : text).replace(/\s+/g, " ").trim();
}
function answerSentences(text) {
  const clean = answerCollapse(text).replace(/^(?:[-*\u2022]|\d+[.)])\s+/, "");
  const out = [];
  let rest = clean;
  while (rest) {
    const hit = rest.match(/^.*?[.!?](?=\s|$)/);
    if (!hit) { out.push(rest); break; }
    if (hit[0].trim()) out.push(hit[0].trim());
    rest = rest.slice(hit[0].length).trim();
  }
  return out;
}
// Split a prose question into its ask and its context; a one-sentence
// question or one without an ask stays whole (never cut short).
function answerQuestionParts(text) {
  const clean = answerCollapse(text);
  if (!clean) return { ask: "", detail: "" };
  const sentences = answerSentences(clean);
  if (sentences.length <= 1) return { ask: clean, detail: "" };
  const tail = sentences[sentences.length - 1];
  const picked = /\?\s*$/.test(tail) ? tail
    : sentences.filter((s) => /\?\s*$/.test(s))[0];
  if (!picked) return { ask: clean, detail: "" };
  const detail = sentences.filter((s) => s !== picked).join(" ").trim();
  return { ask: picked, detail };
}
// A numbered all-in-one decision string: lead-in, then "(1) … (2) …" cells
// with each cell's option text, advice and alternatives. Returns
// { preamble, rows } or null for ordinary prose.
function answerDecisionParts(text) {
  const clean = answerCollapse(text);
  if (!clean || !/\(\s*1\s*\)/.test(clean)) return null;
  const marks = [];
  const re = /\(\s*(\d{1,2})\s*\)\s*/g;
  let m;
  while ((m = re.exec(clean))) marks.push({ at: m.index, end: re.lastIndex, n: Number(m[1]) });
  let expect = 1;
  for (const mark of marks) { if (mark.n !== expect) return null; expect += 1; }
  const preamble = clean.slice(0, marks[0].at).replace(/[\s;:,-]+$/, "").trim();
  const rows = [];
  marks.forEach((mark, i) => {
    const stop = i + 1 < marks.length ? marks[i + 1].at : clean.length;
    const cell = clean.slice(mark.end, stop).trim();
    if (!cell) return;
    const advice = cell.match(/\s+[\u2014\u2013-]{1,2}\s*recommended\s*:\s*(.+?)(?=;\s*alternatives?\s*:|\s*$)/i)
      || cell.match(/\s*\(\s*recommended\s*(?:[;:]\s*([^)]*))?\)/i);
    const alt = cell.match(/(?:;\s*|\s+)alternatives?\s*:\s*(.+?)(?=\.\s*$|\s*$)/i);
    let option = advice ? cell.slice(0, advice.index) : (alt ? cell.slice(0, alt.index) : cell);
    option = option.replace(/[.;,\s]+$/, "").trim() || cell.replace(/[.;,\s]+$/, "").trim();
    const row = { option };
    if (advice) {
      const rec = (advice[1] || "").replace(/\.$/, "").trim();
      if (rec && rec.toLowerCase() !== option.toLowerCase()) row.recommendation = rec;
      else row.recommended = true;
    }
    if (alt) {
      const choices = alt[1].replace(/\.$/, "").split(/\s*(?:\/|,\s*or\s+|,\s*|\s+or\s+)\s*/i)
        .map((s) => s.trim()).filter(Boolean);
      if (choices.length) row.alternatives = choices;
    }
    rows.push(row);
  });
  return rows.length ? { preamble, rows } : null;
}
// Optional result.recommendation, else a legacy "recommended: X" tail in a
// single question, stripped from the ask so it still reads as a question.
function answerRecommendation(result, questions) {
  const direct = result && typeof result.recommendation === "string"
    ? result.recommendation.trim() : "";
  if (direct) return { text: direct };
  const qs = Array.isArray(questions) ? questions : [];
  if (qs.length === 1) {
    const clean = answerCollapse(qs[0]);
    const hit = clean.match(/\s*\(?\s*[\u2014\u2013-]*\s*recommended\s*:\s*([^;)]+?)\s*\)?\s*$/i);
    if (hit && hit[1]) {
      return { text: hit[1].trim(), stripped: clean.slice(0, hit.index).trim() };
    }
  }
  return { text: "" };
}
function answerMessageFirstLine(m) {
  const body = m && typeof m.body === "string" ? m.body.trim() : "";
  const first = body ? body.split(/\r?\n/).map((s) => s.trim()).filter(Boolean)[0] : "";
  return first || (m && (m.subject || m.id)) || "";
}
// Clean one detail paragraph; drop it when it restates the ask or the
// recommendation. A block identical to the original prompt is dropped.
function answerDetailText(text, seen) {
  const clean = answerCollapse(text);
  if (!clean) return "";
  const low = clean.toLowerCase();
  if ((seen.ask && low === seen.ask.toLowerCase()) ||
      (seen.recommendation && low === seen.recommendation.toLowerCase()) ||
      (seen.body && low === seen.body.toLowerCase())) return "";
  if (clean.length > ANSWER_DETAIL_MAX) return clean.slice(0, ANSWER_DETAIL_MAX - 1).trimEnd() + "\u2026";
  return clean;
}
function answerEl(tag, className, text) {
  const el = document.createElement(tag);
  if (className) el.className = className;
  if (text != null) el.textContent = text;
  return el;
}
// One needs_input answer control, shared by the Send work Respond tab
// (#d-answer) and the outbox panel: fields, aria labels, question
// presentation and POST route live here so the two cannot drift.
function answerFormElement(m, result, opts) {
  const options = opts || {};
  const wrap = answerEl("div", "answer-box");
  wrap.dataset.id = m.id;
  // A blocked run can end without questions: neutral heading, summary as the
  // reason, no "answer was never asked" list.
  const reported = reportedQuestions(result);
  const known = answerDetails.get(m.id);
  const questions = reported !== null ? reported : (known ? known.questions : []);
  const asks = questions.length > 0;
  const summary = result && typeof result.summary === "string" ? result.summary.trim() : "";
  const explanation = result && typeof result.explanation === "string"
    ? result.explanation.trim() : "";
  const bodyText = m && typeof m.body === "string" ? m.body.trim() : "";
  // The original task prompt repeats the summary on older runs: drop it from
  // the details entirely; the summary/explanation carry the reasoning.
  const promptBody = bodyText;
  wrap.appendChild(answerEl("h3", "", asks ? "Answer required" : "Response needed"));

  // 1. One clearly stated question up front, in full.
  const ask = answerEl("div", "answer-ask");
  ask.setAttribute("role", "heading");
  ask.setAttribute("aria-level", "4");
  const extra = [];
  const advice = answerRecommendation(result, questions);
  const decision = asks ? answerDecisionParts(questions[0]) : null;
  const bare = advice.stripped && asks && questions.length === 1 ? advice.stripped : questions[0];
  const parts = asks && !decision ? answerQuestionParts(bare) : null;
  let lead;
  if (asks) {
    lead = decision ? (decision.preamble || "Question") : (parts.ask || "Answer required");
    if (parts && parts.detail) extra.push(parts.detail);
  } else {
    lead = summary || answerMessageFirstLine(m);
  }
  ask.textContent = lead;
  wrap.appendChild(ask);
  // A numbered decision shows one row per option with its advice; otherwise
  // every other reported question stays visible in full.
  if (asks && decision) {
    const list = answerEl("div", "answer-decisions");
    decision.rows.forEach((row, i) => {
      const item = answerEl("div", "answer-decision");
      item.appendChild(answerEl("div", "answer-decision-q",
        (i + 1) + ". " + row.option + "?"));
      if (row.recommendation || row.recommended) {
        item.appendChild(answerEl("div", "answer-decision-rec", row.recommendation
          ? "Recommended: " + row.recommendation : "Recommended: this option"));
      }
      if (row.alternatives && row.alternatives.length) {
        item.appendChild(answerEl("div", "answer-decision-alt",
          "Alternatives: " + row.alternatives.join(" / ")));
      }
      list.appendChild(item);
    });
    wrap.appendChild(list);
  } else if (asks && questions.length > 1) {
    const more = answerEl("ol", "answer-more");
    more.start = 2;
    questions.slice(1).forEach((q) => more.appendChild(answerEl("li", "", q)));
    wrap.appendChild(more);
  }

  // 2. The optional recommendation, shown with an Accept control beside the
  // textarea for the human's own answer.
  const recText = advice.text;
  if (recText) {
    const recBox = answerEl("div", "answer-rec");
    recBox.appendChild(answerEl("div", "answer-rec-label", "Recommendation"));
    recBox.appendChild(answerEl("div", "answer-rec-text", recText));
    wrap.appendChild(recBox);
  }

  // 3. The extra reasoning only, collapsed by default: the lead-in context
  // that sets up a question and result.explanation when it adds something.
  // A summary on a question run repeats the proposal, so it stays up front
  // only when there are no questions.
  const seen = { ask: lead, recommendation: recText, body: promptBody };
  const detail = [];
  const push = (text) => {
    const t = answerDetailText(text, seen);
    if (t && detail.indexOf(t) < 0) detail.push(t);
  };
  extra.forEach(push);
  push(explanation);
  if (!asks && summary) push(summary);
  // Never offer the original prompt body itself as a detail block.
  if (promptBody) {
    const pc = answerCollapse(promptBody).toLowerCase();
    for (let i = detail.length - 1; i >= 0; i -= 1) {
      if (answerCollapse(detail[i]).toLowerCase() === pc) detail.splice(i, 1);
    }
  }
  if (detail.length) {
    const details = answerEl("details", "answer-details");
    details.appendChild(answerEl("summary", "", "More details"));
    detail.forEach((t) => details.appendChild(answerEl("div", "answer-msg", t)));
    wrap.appendChild(details);
  }

  const input = document.createElement("textarea");
  input.placeholder = recText
    ? "Or type your own answer\u2026" : "Type the answer this task is waiting on\u2026";
  input.setAttribute("aria-label", "Answer for " + m.id);
  const draft = answerDrafts.get(m.id);
  if (draft) {
    input.value = draft.value;
    setAnswerSelection(input, draft);
    input.scrollTop = draft.scroll || 0;
  }
  input.addEventListener("input", () => {
    answerDrafts.set(m.id, {
      value: input.value,
      start: input.selectionStart,
      end: input.selectionEnd,
      scroll: input.scrollTop,
    });
  });
  // The submit box lives beside the textarea, mirroring Send work (#814).
  const sendRow = document.createElement("div");
  sendRow.className = "answer-send";
  sendRow.appendChild(input);
  const status = (text, kind) => {
    let line = wrap.querySelector(".answer-status");
    if (!line) { line = answerEl("div"); wrap.appendChild(line); }
    line.className = "answer-status " + (kind || "");
    line.textContent = text;
  };
  const postAnswer = async (text, button) => {
    button.disabled = true;
    try {
      const done = await post("/api/messages/" + m.id + "/answer", { body: text });
      const answeredId = (done && done.id) || m.id;
      answeredMessages.set(answeredId, { text, attempts: Number(m.attempts) });
      answerDrafts.delete(answeredId);
      if (options.onSent) options.onSent(answeredId, text);
    } catch (err) {
      button.disabled = false;
      const why = err.status === 404
        ? "This message no longer exists; refreshing the list."
        : String(err.message || err);
      if (options.onError) options.onError(why, err, status);
      else answerStatus(why, "bad");
      if (err.status === 404) loadOverview();
    }
  };
  if (recText) {
    const accept = document.createElement("button");
    accept.type = "button";
    accept.className = "answer-accept";
    accept.textContent = "Accept recommendation";
    accept.title = "Send the recommendation as your answer";
    accept.onclick = () => postAnswer(recText, accept);
    sendRow.appendChild(accept);
  }
  const send = document.createElement("button");
  send.type = "button";
  send.textContent = "Send answer";
  sendRow.appendChild(send);
  wrap.appendChild(sendRow);
  send.onclick = () => {
    const text = input.value.trim();
    if (!text) {
      status("Write an answer before sending.", "bad");
      return;
    }
    postAnswer(text, send);
  };
  return { wrap, input, send, status, draft, rec: recText };
}


// ---- Send work tabs: Send work | Respond -------------------------------
// The Respond tab hosts the needs-input question and the shared answer form
// (answerFormElement) the Outbox panel also uses. The Send work tab is the
// unchanged composer.
const COMPOSE_TABS = ["send", "respond", "review", "answer"];
let composeTab = "send";
let respondSelectedId = "";
// The needs_input message a task click selected, kept so the Respond tab can
// show it even before the overview poll lists it.
let respondSelectedMessage = null;
// Cached GET /api/messages/<id> detail (full message + latest run result).
const respondDetails = new Map();
const respondLoads = new Map();

function composeEl() {
  return $("#compose-panel");
}
function composeVisibleHere() {
  const el = composeEl();
  return !!el && !el.classList.contains("hidden-panel") &&
         panelWorkspace(COMPOSE) === dock.workspace &&
         !(dock.hidden && dock.hidden[COMPOSE]);
}
// Every needs_input message still waiting on an answer, newest first. Locally
// answered messages drop out as soon as the POST succeeds (answerEntry), so a
// poll that still reports needs_input does not keep the badge lit.
function respondWaiting() {
  const rows = (state.overview && state.overview.messages) || [];
  const seen = {};
  const out = [];
  const add = (m) => {
    if (!m || !m.id || seen[m.id]) return;
    if (m.state !== "needs_input") return;
    if (typeof answerEntry === "function" && answerEntry(m)) return;
    seen[m.id] = true;
    out.push(m);
  };
  rows.forEach(add);
  add(respondSelectedMessage);
  return out.sort((a, b) =>
    String(b.created_at || "").localeCompare(String(a.created_at || "")));
}
function respondPendingCount() {
  return respondWaiting().length;
}
// True when a waiting answer cannot be seen in the panel: Send work is hidden
// on this workspace or homed on another one, so the header must carry the cue.
function respondHiddenAttention() {
  return respondPendingCount() > 0 && !composeVisibleHere();
}
// The workspace tab whose panels need a human (Outbox unseen mail or Send
// work's Respond tab waiting on an answer).
function workspaceNeedsFlag(id) {
  const ws = workspaceById(id);
  if (ws === workspaceById(dock.workspace)) return false;
  const unseen = typeof outboxUnseenNeeds === "function" ? outboxUnseenNeeds().length : 0;
  if (unseen > 0 && panelWorkspace("outbox") === ws) return true;
  return respondPendingCount() > 0 && panelWorkspace(COMPOSE) === ws;
}
function respondActiveMessage() {
  const waiting = respondWaiting();
  if (respondSelectedId) {
    const hit = waiting.filter((m) => m.id === respondSelectedId)[0];
    if (hit) return { m: hit };
  }
  if (waiting.length) return { m: waiting[0] };
  return null;
}
// Shown only while a question waits: the just-answered "Answer sent" entry
// does not keep the tab alive once the last waiting item is answered.
function respondTabVisible() {
  return respondPendingCount() > 0;
}
function respondDetailFor(m) {
  const cached = respondDetails.get(m.id);
  if (!cached) return null;
  const attempts = Number(m.attempts);
  if (Number.isFinite(attempts) && cached.attempts !== null &&
      cached.attempts !== attempts) {
    return null;
  }
  return cached;
}
function loadRespondDetail(m) {
  const id = m.id;
  if (respondLoads.has(id)) return respondLoads.get(id);
  const attempts = Number.isFinite(Number(m.attempts)) ? Number(m.attempts) : null;
  const p = api("/api/messages/" + encodeURIComponent(id)).then((data) => {
    const full = (data && data.message) || m;
    const runs = (data && data.runs) || [];
    const last = runs.length ? runs[runs.length - 1] : null;
    const result = last ? last.result : null;
    rememberAnswerDetail(full, result);
    const detail = { attempts, full, result };
    respondDetails.set(id, detail);
    return detail;
  }).catch((err) => {
    const detail = {
      attempts, full: m, result: null,
      error: String((err && err.message) || err),
    };
    respondDetails.set(id, detail);
    return detail;
  }).finally(() => { respondLoads.delete(id); });
  respondLoads.set(id, p);
  return p;
}
function applyRespondAttention() {
  const count = respondPendingCount();
  const tab = $("#compose-tab-respond");
  const badge = $("#respond-badge");
  const cue = $("#respond-cue");
  const panel = composeEl();
  if (badge) { badge.textContent = count ? String(count) : ""; badge.hidden = !count; }
  if (tab) {
    tab.hidden = !respondTabVisible();
    tab.classList.toggle("needs", count > 0);
    if (count > 0) tab.setAttribute("aria-current", "true");
    else tab.removeAttribute("aria-current");
    tab.setAttribute("aria-label", count
      ? "Respond, " + count + (count === 1 ? " question" : " questions") +
        " waiting for an answer"
      : "Respond");
  }
  if (cue) {
    cue.textContent = count ? count + " waiting for an answer" : "";
    cue.hidden = !count;
  }
  if (panel) panel.classList.toggle("needs-alert", count > 0);
  // The Add Panel button mirrors the cue whenever Send work is not on screen
  // here (the menu chip carries the count too when it is offered).
  const addButton = $("#dock-add-panel");
  if (addButton && typeof outboxUnseenNeeds === "function") {
    const outboxHidden = outboxUnseenNeeds().length > 0 &&
      !(typeof outboxVisibleHere === "function" && outboxVisibleHere());
    addButton.classList.toggle("needs", outboxHidden || respondHiddenAttention());
  }
  if (tab && tab.hidden && composeTab === "respond" && typeof setComposeTab === "function") setComposeTab("send");
}
function setComposeTab(tab, opts) {
  const pickEl = document.querySelector('#compose-tabs [data-compose-tab="' + tab + '"]');
  if (tab === "respond" && pickEl) pickEl.hidden = !respondTabVisible();
  const next = COMPOSE_TABS.indexOf(tab) >= 0 && pickEl && !pickEl.hidden ? tab : "send";
  const changed = composeTab !== next;
  composeTab = next;
  const tabs = document.querySelectorAll("#compose-tabs [data-compose-tab]");
  Array.prototype.forEach.call(tabs, (btn) => {
    const on = btn.dataset.composeTab === composeTab;
    btn.classList.toggle("on", on);
    btn.setAttribute("aria-selected", on ? "true" : "false");
    btn.tabIndex = on ? 0 : -1;
  });
  ["send", "respond", "review", "answer"].forEach((t) => { const pane = $("#compose-pane-" + t); if (pane) pane.hidden = composeTab !== t; });
  if (changed && composeTab === "respond") renderRespond();
  else if (changed && composeTab !== "send" && typeof renderComposeExtra === "function") renderComposeExtra();
  else if (changed) applyRespondAttention();
  if (opts && opts.focus) {
    const active = document.querySelector('#compose-tabs [data-compose-tab="' + composeTab + '"]');
    if (active && active.focus) active.focus();
  }
  return changed;
}
function initComposeTabs() {
  const tabs = Array.prototype.slice.call(document.querySelectorAll("#compose-tabs [data-compose-tab]"));
  tabs.forEach((btn) => {
    btn.onclick = () => setComposeTab(btn.dataset.composeTab);
    btn.onkeydown = (e) => {
      const vis = tabs.filter((b) => !b.hidden), at = vis.indexOf(btn);
      if (at < 0) return;
      let next = at;
      if (e.key === "ArrowRight" || e.key === "ArrowDown") next = (at + 1) % vis.length;
      else if (e.key === "ArrowLeft" || e.key === "ArrowUp") next = (at - 1 + vis.length) % vis.length;
      else if (e.key === "Home") next = 0;
      else if (e.key === "End") next = vis.length - 1;
      else return;
      e.preventDefault(); setComposeTab(vis[next].dataset.composeTab, { focus: true });
    };
  });
  setComposeTab(composeTab);
}
// A task click selected a message. A needs_input message becomes the Respond
// tab's active question and brings its tab forward without opening or moving
// any dock panel.
function rememberRespondMessage(m) {
  if (!m || !m.id) return;
  if (m.state === "needs_input") {
    respondSelectedMessage = m;
    respondSelectedId = m.id;
    setComposeTab("respond");
  } else if (respondSelectedId === m.id) {
    respondSelectedMessage = m;
  }
  renderRespond();
}
function renderRespond() {
  const box = $("#d-answer");
  if (!box) return;
  const waiting = respondWaiting();
  const count = waiting.length;
  applyRespondAttention();
  const active = respondActiveMessage();
  const empty = $("#respond-empty");
  const list = $("#respond-list");
  if (list) {
    list.hidden = count < 2;
    if (count >= 2) {
      const sig = waiting.map((m) => m.id + ":" + (m.subject || "")).join("|");
      if (list.dataset.sig !== sig) {
        list.dataset.sig = sig;
        list.innerHTML = "";
        waiting.forEach((m) => {
          const btn = document.createElement("button");
          btn.type = "button";
          btn.className = "respond-pick";
          btn.textContent = m.subject || m.id;
          btn.title = m.subject || m.id;
          btn.onclick = () => {
            respondSelectedId = m.id;
            renderRespond();
          };
          list.appendChild(btn);
        });
      }
      Array.prototype.forEach.call(list.children, (btn, i) => {
        const on = !!(active && waiting[i] && active.m.id === waiting[i].id);
        btn.classList.toggle("on", on);
        if (on) btn.setAttribute("aria-pressed", "true");
        else btn.removeAttribute("aria-pressed");
      });
    }
  }
  if (!active) {
    if (empty) empty.hidden = false;
    if (typeof clearAnswerPanel === "function" && (answerMessageId || box.dataset.messageId)) {
      clearAnswerPanel();
    } else {
      box.innerHTML = "";
      box.dataset.messageId = "";
    }
    return;
  }
  if (empty) empty.hidden = true;
  const m = active.m;
  const cached = respondDetailFor(m);
  if (cached) {
    renderAnswerBox(cached.full || m, cached.result);
    return;
  }
  if (!box.querySelector(".respond-loading")) {
    box.innerHTML = "";
    box.dataset.messageId = "";
    const loading = document.createElement("div");
    loading.className = "empty respond-loading";
    loading.textContent = "Loading question…";
    box.appendChild(loading);
  }
  loadRespondDetail(m).then(() => { renderRespond(); });
}
