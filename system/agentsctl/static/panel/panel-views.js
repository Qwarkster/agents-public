// --8<-- follow-diff:dom
function buildDiffSide(kind, label, lines) {
  const col = followElement("div", "ev-diff-col ev-diff-col-" + kind);
  col.appendChild(followElement("div", "ev-diff-col-head", label));
  const body = followElement("div", "ev-diff-lines");
  if (!lines.length) {
    const empty = followElement("div", "ev-diff-line empty");
    empty.appendChild(followElement("span", "ev-diff-gutter", ""));
    empty.appendChild(followElement("span", "ev-diff-text", "(empty)"));
    body.appendChild(empty);
  }
  lines.forEach((line) => {
    const rowEl = followElement("div", "ev-diff-line " + (line.kind || "context"));
    const gutter = followElement("span", "ev-diff-gutter",
      line.no === "" || line.no == null ? "" : String(line.no));
    if (gutter.setAttribute) gutter.setAttribute("aria-hidden", "true");
    rowEl.appendChild(gutter);
    rowEl.appendChild(followElement("span", "ev-diff-text", line.text));
    body.appendChild(rowEl);
  });
  col.appendChild(body);
  return col;
}
function buildDiffView(diff) {
  const wrap = followElement("div", "ev-diff");
  if (wrap.setAttribute) {
    wrap.setAttribute("role", "group");
    wrap.setAttribute("aria-label", "Split diff: +" + diff.added + " -" + diff.removed);
  }
  const cols = followElement("div", "ev-diff-cols");
  cols.appendChild(buildDiffSide("old", "Original", diff.oldLines));
  cols.appendChild(buildDiffSide("new", "New", diff.newLines));
  wrap.appendChild(cols);
  return wrap;
}
function buildDiffStat(diff) {
  const stat = followElement("span", "ev-diff-stat");
  stat.appendChild(followElement("span", "ev-diff-add", "+" + diff.added));
  stat.appendChild(followElement("span", "ev-diff-del", "-" + diff.removed));
  if (stat.setAttribute) {
    stat.setAttribute("aria-label", diff.added + " lines added, " + diff.removed + " lines removed");
  }
  return stat;
}
// --8<-- end follow-diff:dom

function eventNode(ev) {
  const t = ev.type;
  const d = ev.data || {};
  const subagent = followSubagentContext(ev);
  const lifecycle = followSubagentLifecycleNode(ev, subagent);
  if (lifecycle) return lifecycle;
  const el = document.createElement("div");
  el.className = "ev";
  const badge = followSubagentBadge(subagent);

  if (t === "user.message") {
    el.className += " user";
    el.appendChild(followElement("span", "k", "→ prompt"));
    el.appendChild(followElement("span", "txt",
      String(d.content || d.text || "").slice(0, 4000)));
    if (badge) el.appendChild(badge);
    return el;
  }
  if (t === "session.steer") {
    el.className += " user";
    el.appendChild(followElement("span", "k", "⚡ steer"));
    el.appendChild(followElement("span", "txt", d.text || ""));
    if (badge) el.appendChild(badge);
    return el;
  }
  if (t === "assistant.message") {
    const text = typeof d.content === "string" ? d.content.trim() : "";
    if (!text) return null;
    el.className += " agent";
    el.appendChild(followElement("span", "k", "agent"));
    el.appendChild(followElement("span", "txt", text.slice(0, 8000)));
    if (badge) el.appendChild(badge);
    return el;
  }
  if (t === "assistant.reasoning" || t === "assistant.thought_delta" ||
      t === "assistant.reasoning_delta") {
    return followThinkingNode(ev);
  }
  if (t === "model.call_start") {
    return followModelCallStartNode(ev);
  }
  if (t === "assistant.turn_end" || t === "model.call_finished" ||
      t === "model.call_failure") {
    return followTimingEventNode(ev);
  }
  if (t === "tool.execution_start") {
    return followToolStartNode(ev);
  }
  if (t === "tool.execution_complete") {
    return followToolCompleteNode(ev);
  }
  if (t === "session.warning") {
    el.className += " warn";
    el.appendChild(followElement("span", "k", "! warning"));
    el.appendChild(followElement("span", "txt", d.message || ""));
    if (badge) el.appendChild(badge);
    return el;
  }
  if (t === "run.validating" || t === "run.repairing") {
    el.className += " dim";
    const repairErrors = Array.isArray(d.errors) ? d.errors : [];
    el.appendChild(followElement("span", "k",
      t === "run.validating" ? "validating" : "repairing"));
    el.appendChild(followElement("span", "txt",
      t === "run.validating"
        ? String(d.phase || "result.json")
        : String(repairErrors[0] || "result.json")));
    if (badge) el.appendChild(badge);
    return el;
  }
  if (t === "result") {
    el.className += " result dim";
    const usage = d.usage || {};
    el.textContent = "done · exit " + (d.exitCode != null ? d.exitCode : "?") +
      (usage.totalApiDurationMs ? " · " + Math.round(usage.totalApiDurationMs / 1000) + "s api" : "");
    if (badge) el.appendChild(badge);
    return el;
  }
  return null;
}

function appendEvents(events) {
  const box = $("#transcript");
  let added = 0;
  (Array.isArray(events) ? events : []).forEach((ev) => {
    if (!ev) return;
    // Isolate each event so one malformed record cannot drop the batch tail.
    try {
      if (typeof followNoteModelCall === "function") followNoteModelCall(ev);
      noteFollowEvent(ev);
      const node = eventNode(ev);
      if (node) { box.appendChild(node); added++; }
    } catch (err) { /* keep the batch draining */ }
    const seq = Number(ev.seq);
    if (Number.isFinite(seq)) state.lastSeq = Math.max(state.lastSeq, seq);
  });
  if (added && state.follow) {
    box.scrollTop = box.scrollHeight;
  }
}

// --8<-- log-follower:pure
// A log source is just a name plus its configured scrollback. The picker never
// sees endpoints, tokens or commands: credentials stay server-side behind
// token_ref, so nothing here can leak one into the DOM or a client log.
const LOG_DEFAULT_SCROLLBACK = 200;
const LOG_LINE_CAP_MIN = 500;
const LOG_FIRST_PAINT_LINES = 500;
const LOG_SOURCE_KEY = "agents.logs.v1";
const LOG_STATUS = {
  connecting: { label: "connecting", cls: "warn" },
  live: { label: "live", cls: "ok" },
  paused: { label: "paused", cls: "dim" },
  reconnecting: { label: "reconnecting", cls: "warn" },
  error: { label: "error", cls: "bad" },
};

function logSafeText(value) {
  return String(value == null ? "" : value)
    .replace(/([?&](?:token|access_token|api_key|key|secret|password)=)[^&\s]+/gi,
             "$1redacted")
    .replace(/\bBearer\s+[A-Za-z0-9._~+/=-]+/gi, "Bearer redacted")
    .slice(0, 300);
}

function logScrollback(source) {
  const n = Number(source && (source.scrollback_lines || source.backlog_lines));
  if (!Number.isFinite(n) || n <= 0) return LOG_DEFAULT_SCROLLBACK;
  return Math.min(Math.floor(n), 5000);
}

function logLineCap(source) {
  return Math.max(LOG_LINE_CAP_MIN, logScrollback(source) * 4);
}

// First paint is capped so a huge source opens the panel immediately; older
// lines are loaded in the same 500-line pages on demand.
function logFirstPaint(source) {
  return LOG_FIRST_PAINT_LINES;
}

function logOldestSeq(items) {
  const seqs = (Array.isArray(items) ? items : [])
    .map((item) => item && item.seq != null ? Number(item.seq) : null)
    .filter((seq) => Number.isFinite(seq) && seq > 0);
  return seqs.length ? Math.min.apply(null, seqs) : null;
}

function logFirstPaintItems(items) {
  const list = (Array.isArray(items) ? items : []).filter((item) => item);
  if (list.length <= LOG_FIRST_PAINT_LINES) return list;
  return list.slice(-LOG_FIRST_PAINT_LINES);
}

function logOlderCursor(oldestSeq, drops, limit) {
  const oldest = Number(oldestSeq);
  const dropped = Math.max(0, Math.floor(Number(drops)) || 0);
  const n = Math.max(1, Math.floor(Number(limit)) || LOG_FIRST_PAINT_LINES);
  if (!Number.isFinite(oldest) || oldest <= dropped + 1) return null;
  return Math.max(0, oldest - 1 - n);
}

function logFirstPaintOlder(items, drops, limit) {
  const n = Math.max(1, Math.floor(Number(limit)) || LOG_FIRST_PAINT_LINES);
  const list = Array.isArray(items) ? items : [];
  if (list.length < n) return null;
  return logOlderCursor(logOldestSeq(list), drops, n);
}

function logOlderItems(items, oldestSeq, limit) {
  const oldest = Number(oldestSeq);
  const n = Math.max(1, Math.floor(Number(limit)) || LOG_FIRST_PAINT_LINES);
  return (Array.isArray(items) ? items : [])
    .filter((item) => item && item.seq != null &&
      Number(item.seq) < oldest && Number(item.seq) > 0)
    .sort((a, b) => Number(a.seq) - Number(b.seq))
    .slice(-n);
}

const LOG_STATUS_ALIAS = { ok: "live" };

function logStatusInfo(status, reason) {
  const key = LOG_STATUS_ALIAS[status] || status;
  const meta = LOG_STATUS[key] || LOG_STATUS.connecting;
  const text = logSafeText(reason);
  return {
    status: LOG_STATUS[key] ? key : "connecting",
    label: meta.label,
    cls: meta.cls,
    reason: key === "error" ? (text || "source unreachable") : "",
  };
}

function logSourceList(raw) {
  if (!Array.isArray(raw)) return [];
  const seen = [];
  return raw.reduce((out, item) => {
    const id = item && typeof item.id === "string" ? item.id.trim() : "";
    if (!id || seen.indexOf(id) >= 0) return out;
    seen.push(id);
    const label = item && typeof item.label === "string" && item.label.trim()
      ? item.label.trim() : id;
    out.push({
      id: id,
      label: label,
      scrollback_lines: logScrollback(item),
      state: typeof item.state === "string" ? item.state : "connecting",
      error: logSafeText(item.error),
      available_at: logSafeText(item.available_at),
      remote: item.remote === true,
    });
    return out;
  }, []);
}

// A site-scoped source owned by another site is listed as a display-only row:
// `remote`/`available_at` name where it can be read. There is no backend behind
// its id (a fetch is a 404 naming the owning site), so the panel explains it
// instead of attaching a follower.
function logSourcePlaceholder(source) {
  return !!(source && (source.remote === true || source.available_at));
}

function logSourceUnavailable(source) {
  const site = logSafeText(source && (source.available_at || source.site));
  return site ? "Log output is only available at site " + site + "."
    : "Log output is only available at another site.";
}

function rememberedLogSource(sources, remembered) {
  const list = Array.isArray(sources) ? sources : [];
  const match = list.filter((s) => s.id === remembered)[0];
  if (match && !logSourcePlaceholder(match)) return match.id;
  // Prefer a readable source, so a placeholder saved on another site never
  // sends this site's reader at a 404 while a local source is available.
  const readable = list.filter((s) => !logSourcePlaceholder(s))[0];
  if (readable) return readable.id;
  if (match) return match.id;
  return list[0] ? list[0].id : "";
}

function logAtBottom(box) {
  return box.scrollHeight - box.scrollTop - box.clientHeight < 40;
}

// The follower holds no DOM: it counts, trims and decides where to scroll, so
// the same transitions are exercised without a browser.
function createLogFollower(maxLines) {
  return {
    maxLines: Math.max(1, Number(maxLines) || LOG_DEFAULT_SCROLLBACK * 4),
    status: "connecting", reason: "", follow: true, pending: 0, lineCount: 0,
    setStatus(status, reason) {
      const info = logStatusInfo(status, reason);
      this.status = info.status;
      this.reason = info.reason;
      return info;
    },
    scroll(atBottom) {
      if (atBottom) { this.follow = true; this.pending = 0; }
      else { this.follow = false; }
      return this.follow;
    },
    resume() { this.follow = true; this.pending = 0; },
    toggle() {
      this.follow = !this.follow;
      if (this.follow) this.pending = 0;
      return this.follow;
    },
    append(count) {
      const n = Math.max(0, Math.floor(count) || 0);
      if (this.follow) this.pending = 0;
      else this.pending += n;
      this.lineCount += n;
      const dropped = Math.max(0, this.lineCount - this.maxLines);
      this.lineCount = Math.min(this.lineCount, this.maxLines);
      return { dropped: dropped, pending: this.pending };
    },
    resumeLabel() {
      if (this.follow) return "";
      if (!this.pending) return "Resume follow";
      return "Resume follow · " + this.pending + " new line" +
        (this.pending === 1 ? "" : "s");
    },
    gapMarker(dropped) {
      if (dropped === true) return "… earlier lines dropped …";
      const n = Math.max(0, Math.floor(dropped) || 0);
      if (!n) return "";
      return "… " + n + " line" + (n === 1 ? "" : "s") + " dropped …";
    },
  };
}

// GET /api/logs/<id>?cursor=C&limit=N → {lines:[{seq,text}], cursor, truncated}
// truncated is the backend's "lines were shed from the ring" signal.
function logBatch(data) {
  const raw = data && Array.isArray(data.lines) ? data.lines : [];
  const items = raw.map((item) => {
    if (typeof item === "string") return { text: item, seq: null };
    const seq = item && item.seq != null && Number.isFinite(Number(item.seq))
      ? Number(item.seq) : null;
    return {
      text: String(item && item.text != null ? item.text : ""),
      seq: seq,
    };
  });
  const lines = items.map((item) => item.text);
  let dropped = 0;
  if (data && data.truncated === true) dropped = true;
  else dropped = Math.max(0, Number(data && (data.dropped || data.gap)) || 0);
  const cursor = data && data.cursor != null ? data.cursor : null;
  return { lines: lines, items: items, dropped: dropped, cursor: cursor };
}
// GET /api/logs/<id>/stream speaks SSE. Comments (`: ping`) keep the socket
// warm and are skipped; one blank line ends a frame, so `rest` is the partial
// frame to prepend to the next chunk.
function logSseParse(buffer) {
  const text = String(buffer == null ? "" : buffer).replace(/\r\n?/g, "\n");
  const parts = text.split("\n\n");
  const rest = parts.pop();
  const frames = [];
  parts.forEach((block) => {
    const frame = { event: "message", data: [], id: "" };
    block.split("\n").forEach((line) => {
      if (!line || line.charAt(0) === ":") return;
      const at = line.indexOf(":");
      const field = at < 0 ? line : line.slice(0, at);
      let value = at < 0 ? "" : line.slice(at + 1);
      if (value.charAt(0) === " ") value = value.slice(1);
      if (field === "event") frame.event = value;
      else if (field === "data") frame.data.push(value);
      else if (field === "id") frame.id = value;
    });
    if (!frame.data.length && !frame.id) return;
    frames.push({ event: frame.event, data: frame.data.join("\n"), id: frame.id });
  });
  return { frames: frames, rest: rest };
}

// One frame becomes at most one panel action. Unknown events are ignored, so
// the backend may add events without breaking the panel.
function logStreamAction(frame) {
  const event = frame && frame.event ? frame.event : "message";
  const data = frame && frame.data != null ? frame.data : "";
  if (event === "line") {
    let item = null;
    try { item = JSON.parse(data); } catch (e) { item = null; }
    const text = typeof item === "string" ? item
      : String(item && item.text != null ? item.text
        : (item && item.line != null ? item.line : data));
    const seq = item && Number.isFinite(Number(item.seq)) ? Number(item.seq) : null;
    return { kind: "line", text: text, seq: seq };
  }
  if (event === "state") {
    let state = data.trim();
    try {
      const parsed = JSON.parse(data);
      if (parsed && parsed.state) state = String(parsed.state);
    } catch (e) { /* plain string state */ }
    return { kind: "state", state: state };
  }
  if (event === "error") {
    let message = data;
    try {
      const parsed = JSON.parse(data);
      if (parsed && parsed.error) message = String(parsed.error);
    } catch (e) { /* plain string error */ }
    return { kind: "error", message: logSafeText(message) || "source unreachable" };
  }
  return { kind: "ignore" };
}

// Last-Event-ID replay: the backend may resend the cursor line, so anything at
// or below it is already on screen and is dropped instead of duplicated.
function logStreamFresh(seq, cursor) {
  if (seq == null) return true;
  if (cursor == null) return true;
  return Number(seq) > Number(cursor);
}

function logBackoff(attempt, schedule) {
  const list = Array.isArray(schedule) && schedule.length ? schedule : [500, 1000, 2000, 5000];
  const i = Math.max(0, Math.min(Math.floor(Number(attempt)) || 0, list.length - 1));
  const wait = Number(list[i]);
  return Number.isFinite(wait) && wait > 0 ? wait : 1000;
}
// Per-source state belongs in the picker: a source that is down must be
// visible without selecting it, and its failure must never hide the others.
function logSourceStatusLabel(source) {
  if (!source) return "";
  const error = logSafeText(source.error);
  if (error) return " · " + error;
  if (source.state === "error") return " · error";
  if (source.state === "connecting") return " · connecting";
  if (source.state === "paused") return " · paused";
  return "";
}

function logSourceNote(sources) {
  const failing = (Array.isArray(sources) ? sources : [])
    .filter((s) => s && s.state === "error")
    .map((s) => {
      const error = logSafeText(s.error);
      return error ? s.label + " (" + error + ")" : s.label;
    });
  if (!failing.length) return "";
  return (failing.length === 1 ? "Unavailable source: " : "Unavailable sources: ")
    + failing.join("; ");
}

// --8<-- end log-follower:pure

// ---- log follower: configured sources -------------------------------------
// GET /api/logs/sources lists the configured sources (id/label/state/error);
// GET /api/logs/<id>?limit=N is the last-N scrollback on attach; and
// GET /api/logs/<id>/stream is SSE resumed with Last-Event-ID=<seq>. Auth is
// the panel header (X-Agents-Token), never a query token, so the stream is
// read with fetch() instead of EventSource. A failing source keeps its own
// error state; other sources and the rest of the panel are untouched.
const logState = {
  sources: [], current: "", follower: null, view: null, timer: null,
  stream: null, cursor: null, fails: 0, backoff: null, serverPaused: false,
  loadError: "", remote: false, oldest: null, drops: 0, more: false,
  loadingMore: false, moreError: "",
};

function logStoreSource(name) {
  try { localStorage.setItem(LOG_SOURCE_KEY, name); } catch (e) { /* storage unavailable */ }
}

function logSavedSource() {
  try { return localStorage.getItem(LOG_SOURCE_KEY) || ""; } catch (e) { return ""; }
}

function logErrorText(err) {
  const raw = err && (err.message || err.reason || err.statusText);
  return logSafeText(raw) || "unreachable";
}

function renderLogStatus() {
  const badge = $("#logs-status");
  const error = $("#logs-error");
  if (!badge || !logState.follower) return;
  const info = logStatusInfo(logState.follower.status, logState.follower.reason);
  badge.textContent = info.label;
  badge.className = "badge log-status " + info.cls;
  badge.title = info.reason || "log source status";
  if (error) {
    // A display-only placeholder already explains itself in the source note
    // and the viewport, so its status must not repeat the sentence as an error.
    error.hidden = info.status !== "error" || logState.remote;
    error.textContent = info.reason ? "Source error: " + info.reason : "";
  }
}

function renderLogFollow() {
  const button = $("#logs-follow");
  const resume = $("#logs-resume");
  if (!button || !logState.follower) return;
  button.disabled = logState.remote;
  button.textContent = logState.follower.follow ? "Pause" : "Follow";
  button.setAttribute("aria-pressed", String(logState.follower.follow));
  if (resume) {
    if (logState.remote) { resume.hidden = true; return; }
    const label = logState.follower.resumeLabel();
    resume.hidden = !label;
    resume.textContent = label || "Resume follow";
  }
}

function renderLogMore() {
  const more = $("#logs-more");
  if (!more) return;
  const cursor = !logState.more || logState.remote ? null
    : logOlderCursor(logState.oldest, logState.drops, LOG_FIRST_PAINT_LINES);
  more.hidden = cursor == null;
  more.disabled = cursor == null || !!logState.loadingMore;
  more.textContent = logState.loadingMore ? "Loading…" : "Load more";
  more.title = logState.moreError ||
    ("Load the previous " + LOG_FIRST_PAINT_LINES + " lines");
}

function renderLogSources() {
  const picker = $("#logs-source");
  const empty = $("#logs-empty");
  const view = $("#logs-view");
  if (!picker || !empty || !view) return;
  picker.innerHTML = "";
  logState.sources.forEach((source) => {
    const option = document.createElement("option");
    option.value = source.id;
    option.textContent = source.label + logSourceStatusLabel(source);
    option.title = source.error
      ? source.label + ": " + logSafeText(source.error) : source.label;
    picker.appendChild(option);
  });
  if (logState.current) picker.value = logState.current;
  picker.disabled = !logState.sources.length;
  const note = $("#logs-source-note");
  if (note) {
    const text = logSourceNote(logState.sources);
    note.textContent = text;
    note.hidden = !text;
  }
  empty.hidden = logState.sources.length > 0;
  if (!logState.sources.length) {
    view.classList.add("empty");
    view.textContent = "Log output appears here.";
  }
  // An empty source list keeps the panel painted with its own #logs-empty
  // copy instead of hiding it. A panel paints only as a container member, so
  // the old class-based display:none left the box painting an empty slot with
  // no explanation (2026-11-28 human report). A load error still renders
  // through #logs-error; both states live inside the panel the human added.
}

function setLogStatus(status, reason) {
  if (!logState.follower) return;
  logState.follower.setStatus(status, reason);
  renderLogStatus();
}

function stopLogStream() {
  if (logState.timer) { clearTimeout(logState.timer); logState.timer = null; }
  if (logState.stream) {
    try { logState.stream.abort(); } catch (e) { /* already closed */ }
    logState.stream = null;
  }
}

function appendLogLines(lines, dropped, seqs) {
  const view = $("#logs-view");
  const follower = logState.follower;
  if (!view || !follower) return;
  const fragment = document.createDocumentFragment();
  if (dropped) {
    const gap = document.createElement("div");
    gap.className = "ev gap";
    gap.textContent = follower.gapMarker(dropped);
    if (gap.textContent) fragment.appendChild(gap);
  }
  lines.forEach((text, index) => {
    const node = document.createElement("div");
    node.className = "ev log-line";
    const seq = seqs && seqs[index] != null ? seqs[index] : null;
    if (seq != null) node.dataset.seq = String(seq);
    node.textContent = text;
    fragment.appendChild(node);
  });
  view.appendChild(fragment);
  follower.append(lines.length);
  // Backpressure lives in the DOM: trim the oldest nodes from the top so a
  // fast producer can never grow the panel without bound.
  while (view.children.length > follower.maxLines) {
    view.removeChild(view.firstChild);
  }
  if (follower.follow) view.scrollTop = view.scrollHeight;
  renderLogFollow();
}

function prependLogLines(items) {
  const view = $("#logs-view");
  const follower = logState.follower;
  if (!view || !follower || !items.length) return;
  const beforeHeight = view.scrollHeight;
  const fragment = document.createDocumentFragment();
  items.forEach((item) => {
    const node = document.createElement("div");
    node.className = "ev log-line";
    if (item.seq != null) node.dataset.seq = String(item.seq);
    node.textContent = item.text;
    fragment.appendChild(node);
  });
  view.insertBefore(fragment, view.firstChild || null);
  follower.lineCount += items.length;
  follower.maxLines += items.length;
  if (!follower.follow) {
    view.scrollTop += Math.max(0, view.scrollHeight - beforeHeight);
  }
  renderLogFollow();
}

async function loadMoreLogLines() {
  if (logState.loadingMore || logState.remote || !logState.more) return;
  const source = logState.sources.filter((s) => s.id === logState.current)[0];
  const cursor = logOlderCursor(logState.oldest, logState.drops,
    LOG_FIRST_PAINT_LINES);
  if (!source || cursor == null) {
    logState.more = false;
    renderLogMore();
    return;
  }
  const wanted = logState.current;
  const limit = logFirstPaint(source);
  logState.loadingMore = true;
  logState.moreError = "";
  renderLogMore();
  try {
    const query = new URLSearchParams({
      cursor: String(cursor), limit: String(limit),
    });
    const data = await api("/api/logs/" + encodeURIComponent(source.id) +
      "?" + query.toString());
    if (logState.current !== wanted) return;
    const batch = logBatch(data);
    if (data && data.drops != null && Number.isFinite(Number(data.drops))) {
      logState.drops = Math.max(0, Math.floor(Number(data.drops)));
    }
    const items = logOlderItems(batch.items, logState.oldest, limit);
    if (items.length) {
      prependLogLines(items);
      logState.oldest = logOldestSeq(items);
      logState.more = items.length >= limit;
    } else {
      logState.more = false;
    }
  } catch (err) {
    if (logState.current === wanted) {
      logState.moreError = "Could not load older lines: " + logErrorText(err);
    }
  } finally {
    if (logState.current === wanted) {
      logState.loadingMore = false;
      renderLogMore();
    }
  }
}

function resumeLogFollow() {
  const view = logState.view || $("#logs-view");
  if (!view || !logState.follower) return;
  logState.follower.resume();
  view.scrollTop = view.scrollHeight;
  renderLogFollow();
}

function scheduleLogPoll(source, intervalMs) {
  stopLogStream();
  const delay = Math.max(500, Number(intervalMs) || 1500);
  logState.timer = setTimeout(() => pollLog(source), delay);
}

async function pollLog(source) {
  if (!logState.current || logState.current !== source.id) return;
  try {
    const query = new URLSearchParams({ limit: "500" });
    if (logState.cursor != null) query.set("cursor", String(logState.cursor));
    const data = await api("/api/logs/" + encodeURIComponent(source.id) +
      "?" + query.toString());
    if (logState.current !== source.id) return;
    const batch = logBatch(data);
    if (batch.cursor != null) logState.cursor = batch.cursor;
    if (batch.lines.length || batch.dropped) {
      appendLogLines(batch.lines, batch.dropped,
        batch.items.map((item) => item.seq));
    }
    logState.fails = 0;
    if (logState.follower.status !== "live") setLogStatus("live");
    scheduleLogPoll(source, data && data.poll_ms);
  } catch (err) {
    if (logState.current !== source.id) return;
    logState.fails += 1;
    if (logState.fails >= 3) setLogStatus("error", logErrorText(err));
    else setLogStatus("reconnecting", logErrorText(err));
    stopLogStream();
    logState.timer = setTimeout(() => pollLog(source),
      Math.min(15000, 1500 * logState.fails));
  }
}

async function loadLogScrollback(source) {
  try {
    const limit = logFirstPaint(source);
    const query = new URLSearchParams({ limit: String(limit) });
    const data = await api("/api/logs/" + encodeURIComponent(source.id) +
      "?" + query.toString());
    if (logState.current !== source.id) return;
    const batch = logBatch(data);
    logState.cursor = batch.cursor != null ? batch.cursor : null;
    logState.backoff = data && data.backoff_ms;
    logState.drops = Math.max(0, Math.floor(Number(data && data.drops)) || 0);
    const first = logFirstPaintItems(batch.items);
    logState.oldest = logOldestSeq(first);
    logState.more = logFirstPaintOlder(first, logState.drops, limit) != null;
    logState.moreError = "";
    appendLogLines(first.map((item) => item.text), batch.dropped,
      first.map((item) => item.seq));
    renderLogMore();
    const state = data && data.state;
    if (state === "paused") { logState.serverPaused = true; setLogStatus("paused"); }
    else setLogStatus("live");
    logState.fails = 0;
    startLogStream(source);
  } catch (err) {
    if (logState.current !== source.id) return;
    // The scrollback call failing is a source problem, not a panel problem:
    // keep retrying that one source with backoff and its own error state.
    retryLogStream(source, logErrorText(err));
  }
}

// SSE is the live path: ~<2s perceived latency, no duplicated line on resume,
// and a visible "reconnecting" while the reader is between connections.
function handleLogFrames(source, frames) {
  if (!frames.length) return;
  const lines = [];
  frames.forEach((frame) => {
    const action = logStreamAction(frame);
    if (action.kind === "line") {
      if (!logStreamFresh(action.seq, logState.cursor)) return;
      if (action.seq != null) logState.cursor = action.seq;
      lines.push(action.text);
    } else if (action.kind === "state") {
      logState.serverPaused = action.state === "paused";
      setLogStatus(action.state);
    } else if (action.kind === "error") {
      setLogStatus("error", action.message);
    }
  });
  if (lines.length) appendLogLines(lines, 0);
}

function retryLogStream(source, reason) {
  stopLogStream();
  logState.fails += 1;
  setLogStatus(logState.fails >= 3 ? "error" : "reconnecting", reason);
  const wait = logBackoff(logState.fails - 1, logState.backoff);
  logState.timer = setTimeout(() => startLogStream(source), wait);
}

async function startLogStream(source) {
  stopLogStream();
  if (logState.current !== source.id || typeof fetch !== "function") return;
  const controller = typeof AbortController === "function" ? new AbortController() : null;
  logState.stream = controller;
  const request = headers({ Accept: "text/event-stream" });
  if (logState.cursor != null) request["Last-Event-ID"] = String(logState.cursor);
  try {
    const res = await fetch("/api/logs/" + encodeURIComponent(source.id) + "/stream",
      { headers: request, cache: "no-store",
        signal: controller ? controller.signal : undefined });
    if (logState.current !== source.id) return;
    if (res.status === 401) setAuthNotice(AUTH_HELP);
    if (!res.ok || !res.body || typeof res.body.getReader !== "function") {
      // A backend without SSE yet still serves the cursor endpoint: fall back
      // to polling rather than showing an error the source does not have.
      if ([404, 405, 501].indexOf(res.status) >= 0) { scheduleLogPoll(source); return; }
      throw new Error("stream -> " + res.status);
    }
    logState.fails = 0;
    if (logState.follower.status !== "paused") setLogStatus("live");
    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    while (true) {
      const chunk = await reader.read();
      if (logState.current !== source.id) return;
      if (chunk.done) break;
      buffer += decoder.decode(chunk.value, { stream: true });
      const parsed = logSseParse(buffer);
      buffer = parsed.rest;
      handleLogFrames(source, parsed.frames);
    }
    if (logState.current === source.id) retryLogStream(source, "stream closed");
  } catch (err) {
    if (logState.current !== source.id) return;
    if (err && err.name === "AbortError") return;
    retryLogStream(source, logErrorText(err));
  }
}

// POST pause is the source's own pause, separate from the local follow pause:
// a paused source keeps its stream open and resumes without losing a line.
async function postLogPause(source, paused) {
  if (!source || logSourcePlaceholder(source)) return;
  logState.serverPaused = paused;
  try {
    const data = await post("/api/logs/" + encodeURIComponent(source.id) + "/pause",
      { paused: paused });
    setLogStatus(data && data.state ? data.state : (paused ? "paused" : "live"));
    if (data && typeof data.paused === "boolean") logState.serverPaused = data.paused;
  } catch (err) {
    // No pause endpoint: the panel still pauses locally instead of erroring.
    setLogStatus(paused ? "paused" : "live");
  }
}

function attachLogSource(name, fresh) {
  const source = logState.sources.filter((s) => s.id === name)[0];
  stopLogStream();
  logState.current = source ? source.id : "";
  logState.remote = logSourcePlaceholder(source);
  logState.cursor = null;
  logState.fails = 0;
  logState.backoff = null;
  logState.serverPaused = false;
  logState.oldest = null;
  logState.drops = 0;
  logState.more = false;
  logState.loadingMore = false;
  logState.moreError = "";
  const view = logState.view || $("#logs-view");
  const follower = logState.follower;
  if (view && source) {
    view.innerHTML = "";
    view.classList.remove("empty");
  }
  if (follower) { follower.lineCount = 0; follower.pending = 0; }
  if (!source) {
    renderLogFollow();
    return;
  }
  if (logState.remote) {
    // Display-only placeholder: no follower and no backend behind its id, so
    // say where the source lives instead of fetching a 404 forever.
    if (view) {
      view.classList.add("empty");
      view.textContent = logSourceUnavailable(source);
    }
    if (follower) { follower.follow = false; follower.pending = 0; }
    renderLogSources();
    renderLogFollow();
    renderLogMore();
    setLogStatus("error", source.error);
    return;
  }
  if (follower) { follower.follow = true; }
  logStoreSource(source.id);
  renderLogSources();
  renderLogFollow();
  renderLogMore();
  const state = source.state === "error" ? "error"
    : (source.state === "paused" ? "paused" : "connecting");
  setLogStatus(state, source.error);
  loadLogScrollback(source);
}

function initLogFollower() {
  const view = $("#logs-view");
  if (!view) return;
  logState.view = view;
  logState.follower = createLogFollower(LOG_DEFAULT_SCROLLBACK * 4);
  view.addEventListener("scroll", () => {
    const atBottom = logAtBottom(view);
    if (atBottom === logState.follower.follow) return;
    logState.follower.scroll(atBottom);
    renderLogFollow();
  });
  const follow = $("#logs-follow");
  if (follow) follow.addEventListener("click", () => {
    const on = logState.follower.toggle();
    if (on) {
      view.scrollTop = view.scrollHeight;
      if (logState.follower.status === "paused") setLogStatus("live");
    } else if (logState.follower.status === "live") {
      setLogStatus("paused");
    }
    renderLogFollow();
    const source = logState.sources.filter((s) => s.id === logState.current)[0];
    postLogPause(source, !on);
  });
  const resume = $("#logs-resume");
  if (resume) resume.addEventListener("click", resumeLogFollow);
  const more = $("#logs-more");
  if (more) more.addEventListener("click", loadMoreLogLines);
  const bottom = $("#logs-bottom");
  if (bottom) bottom.addEventListener("click", resumeLogFollow);
  const picker = $("#logs-source");
  if (picker) picker.addEventListener("change", () => attachLogSource(picker.value, true));
  renderLogStatus();
  renderLogFollow();
}

async function loadLogSources() {
  logState.loadError = "";
  try {
    const data = await api("/api/logs/sources");
    logState.sources = logSourceList(data && data.sources);
  } catch (err) {
    logState.sources = [];
    logState.loadError = logErrorText(err);
  }
  logState.current = rememberedLogSource(logState.sources, logSavedSource());
  logState.remote = false;
  renderLogSources();
  if (logState.loadError) {
    setLogStatus("error", logState.loadError);
    return;
  }
  if (logState.current) attachLogSource(logState.current, true);
}
// Selecting the Logs panel can happen long after boot, after a failed boot
// load or a source added while the panel was hidden. Fill the panel on demand:
// one load at a time, and only when there is nothing attached yet. A
// placeholder attaches no follower, so the next show retries the list and can
// pick up a source configured for this site since then.
let logsLoadInFlight = false;
function ensureLogsLoaded() {
  if (logsLoadInFlight || (logState.current && !logState.remote)) return;
  logsLoadInFlight = true;
  Promise.resolve(loadLogSources()).catch(() => {}).then(() => {
    logsLoadInFlight = false;
  });
}

// Auto-follow pins the transcript to the newest output; scrolling up pauses.
function setFollow(on) {
  state.follow = on;
  if (on) {
    const box = $("#transcript");
    box.scrollTop = box.scrollHeight;
  }
}

function initFollow() {
  const box = $("#transcript");
  box.addEventListener("scroll", () => {
    const atBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 40;
    if (atBottom !== state.follow) setFollow(atBottom);
  });
  setFollow(true);
}

// ---- the watched run is sticky and only a click changes it --------------
// Human decision 2026-11-21: nothing moves the watched run on its own.
// Polling, run start and run end only refresh the panel and the followed
// run's subject; they never call openRun()/openMessage(). A run the human
// opened is restored after a reload.
function rememberSelection() {
  try {
    localStorage.setItem(SELECTION_KEY, JSON.stringify({
      runId: state.runId, messageId: state.messageId,
    }));
  } catch (e) { /* storage unavailable */ }
}

function restoreSelection() {
  let saved = null;
  try { saved = JSON.parse(localStorage.getItem(SELECTION_KEY) || "null"); } catch (e) { saved = null; }
  if (!saved || !saved.runId) return;
  openRun(saved.runId, { reveal: false }).catch(() => {});
}

async function loadEvents(runId) {
  const data = await api("/api/runs/" + runId + "/events?after=0");
  // The events route pages at 1000 rows. Keep reading after the last seq so
  // a long or stopped run replays its history through the final event, not
  // only the first page.
  let events = Array.isArray(data.events) ? data.events.slice() : [];
  let after = 0;
  let pages = 1;
  const track = (ev) => {
    if (!ev) return;
    const seq = ev.seq != null ? Number(ev.seq) : 0;
    if (Number.isFinite(seq) && seq > after) after = seq;
  };
  events.forEach(track);
  let page = data;
  while (page && Array.isArray(page.events) && page.events.length === 1000 &&
         after > 0 && pages < 500) {
    let next;
    try {
      next = await api("/api/runs/" + runId + "/events?after=" +
        encodeURIComponent(String(after)));
    } catch (_) { break; }
    if (!next || !Array.isArray(next.events) || !next.events.length) break;
    const previous = after;
    next.events.forEach((ev) => {
      if (!ev) return;
      events.push(ev);
      track(ev);
    });
    pages += 1;
    if (after <= previous) break;
    page = next;
  }
  // Retry/repair phases reuse a run_id with seq restarting at 0, so stored
  // events can arrive with duplicate seqs or timestamps out of order. Keep
  // the server's seq order, breaking duplicate seqs by ts and preserving
  // original order on ties so neither duplicate row (e.g. the final assistant
  // message) is dropped or reordered away.
  const ordered = events.map((ev, index) => ({ ev: ev, index: index }));
  const eventMs = (ev) => {
    if (!ev) return 0;
    const raw = ev.ts !== undefined ? ev.ts : ev.timestamp;
    const parsed = Date.parse(String(raw == null ? "" : raw));
    return Number.isFinite(parsed) ? parsed : 0;
  };
  ordered.sort((a, b) => {
    const sa = a.ev && a.ev.seq != null ? Number(a.ev.seq) : NaN;
    const sb = b.ev && b.ev.seq != null ? Number(b.ev.seq) : NaN;
    if (Number.isFinite(sa) && Number.isFinite(sb) && sa !== sb) return sa - sb;
    if (Number.isFinite(sa) !== Number.isFinite(sb)) return Number.isFinite(sa) ? -1 : 1;
    const ta = eventMs(a.ev), tb = eventMs(b.ev);
    if (ta && tb && ta !== tb) return ta - tb;
    return a.index - b.index;
  });
  events = ordered.map((item) => item.ev);
  data.events = events;
  $("#transcript").innerHTML = "";
  $("#transcript").classList.remove("empty");
  // Seed the run timing snapshot before replaying events so turn-end rows can
  // show the server's per-turn api wait and tool time. The subject comes from
  // the matching active overview row when the run is live (openRun fills it
  // in from the message for runs that already finished).
  const runInfo = Object.assign({}, data.run || {}, { id: runId });
  if (!runInfo.timing && data.timing) runInfo.timing = data.timing;
  if (!runInfo.subject) runInfo.subject = followActiveSubject(state.overview, runId);
  beginFollowRun(runInfo);
  // Seed the base before replaying rows so the first linkify pass resolves in
  // context instead of re-scanning the transcript when openRun sets it again.
  if (runInfo.link_base && typeof setFileLinkBaseOn === "function") {
    setFileLinkBaseOn("#transcript", runInfo.link_base);
  }
  appendEvents(data.events);
  // The run payload's server telemetry (turns/turn_id/usage/timing, PR
  // #1642/#1648) is authoritative over the event-folded estimate. GET
  // /api/runs/<id>/usage covers payloads without usage; a missing route
  // leaves the event estimate and timing fields simply stay hidden.
  let usage = data.run && data.run.usage;
  if (!usage || typeof usage !== "object") {
    try { usage = await api("/api/runs/" + runId + "/usage"); } catch (_) { usage = null; }
  }
  applyFollowTelemetry({
    run_id: runId,
    status: data.run && data.run.status,
    turns: data.run && data.run.turns,
    subagent_turns: data.run && data.run.subagent_turns,
    turn_seed: data.run && data.run.turn_seed,
    turn_id: data.run && data.run.turn_id,
    turn_limit: data.run && data.run.turn_limit != null ? data.run.turn_limit
      : (data.run && data.run.turnLimit != null ? data.run.turnLimit
         : followActiveLimit(state.overview, runId)),
    usage: usage && typeof usage === "object" ? usage : null,
    timing: data.timing || (data.run && data.run.timing) || null,
  });
  followCloseTerminalTranscript(data.run, data.events);
  // Carry the batch to the run detail panel so failure classes come from the
  // same read instead of a second request.
  return Object.assign({}, data.run, {
    events: Array.isArray(data.events) ? data.events : [],
  });
}

function followTerminalRunStatus(run) {
  const status = String(run && run.status != null ? run.status : "").trim().toLowerCase();
  if (!status) return "";
  if (status === "dead") return status;
  return typeof followTerminalStatus === "function" && followTerminalStatus(status)
    ? status : "";
}

function followTerminalRowNode(run) {
  const info = run && typeof run === "object" ? run : {};
  const status = followTerminalRunStatus(info);
  if (!status) return null;
  const done = status === "completed" || status === "done";
  const cause = String((info.stop_cause !== undefined ? info.stop_cause : info.stopCause) || "").trim().toLowerCase();
  const restarted = status === "restarted" || cause === "restart";
  const label = done ? "done" : (restarted ? "restarted"
    : (typeof followStatusInfo === "function" ? followStatusInfo(status).label : status));
  const bits = [label || status];
  const exit = info.exit_code !== undefined ? info.exit_code : info.exitCode;
  if (exit !== undefined && exit !== null && exit !== "") bits.push("exit " + exit);
  const err = info.error == null ? "" : String(info.error).trim();
  if (!done && !restarted && status !== "cancelled" && status !== "canceled") {
    const klass = typeof runFailureClass === "function" ? runFailureClass(err) : "";
    if (klass && klass !== "unknown") bits.push(klass);
  }
  if (restarted && err) bits.push(err);
  const result = info.result && typeof info.result === "object" ? info.result : null;
  const summary = result && result.summary != null
    ? String(result.summary).replace(/\s+/g, " ").trim() : "";
  const row = document.createElement("div");
  row.className = "ev result dim run-terminal";
  row.textContent = bits.join(" · ") +
    (summary ? " · " + (summary.length > 400 ? summary.slice(0, 399) + "…" : summary) : "");
  return row;
}

// Terminal runs always end on a result row: an existing result event that
// closes the substantive transcript is left as today (trailing warning notices
// do not hide it); otherwise append a closing row from the run record (status,
// exit_code, failure class, result.summary).
function followTranscriptClosed(box) {
  const children = box.children || [];
  for (let i = children.length - 1; i >= 0; i--) {
    const cls = children[i] && children[i].className ? String(children[i].className) : "";
    if (!cls || /\bwarn\b/.test(cls)) continue;
    return /\bresult\b/.test(cls) && !/\brunning\b/.test(cls);
  }
  return false;
}

function followCloseTerminalTranscript(run, events) {
  if (!followTerminalRunStatus(run)) return null;
  const box = $("#transcript");
  if (!box) return null;
  if (followTranscriptClosed(box)) return null;
  const row = followTerminalRowNode(run);
  if (!row) return null;
  box.appendChild(row);
  if (state.follow && box.scrollTop !== undefined) box.scrollTop = box.scrollHeight;
  return row;
}

const FOLLOW_STREAM_RETRY_MS = 1000;
const FOLLOW_STREAM_RETRY_MAX_MS = 15000;

function stopStream() {
  if (state.es) { state.es.close(); state.es = null; }
  if (state.streamRetryTimer != null) { clearTimeout(state.streamRetryTimer); state.streamRetryTimer = null; }
  state.streamRetryMs = 0;
  state.streamToken = (state.streamToken || 0) + 1;
}

// /api/runs/<id> wraps the run as { run: {...} }; a SSE usage frame is the run.
function followStreamRun(data) {
  if (!data || typeof data !== "object") return null;
  if (data.run && typeof data.run === "object" && data.run.status != null) return data.run;
  return data;
}

function followStreamStatus(payload) {
  return payload && payload.status != null ? String(payload.status).trim().toLowerCase() : "";
}

// A closed/failed stream is not a stopped run: a terminal status finalizes; otherwise resync.
function resyncFollowStream() {
  const runId = state.runId;
  if (!runId) return Promise.resolve(null);
  const token = state.streamToken || 0;
  return api("/api/runs/" + runId + "/events?after=" +
    encodeURIComponent(String(state.lastSeq))).then((data) => {
    if (token !== (state.streamToken || 0) || state.runId !== runId) return null;
    if (data && Array.isArray(data.events) && data.events.length) appendEvents(data.events);
    const payload = followStreamRun(data);
    const status = followStreamStatus(payload);
    if (status && followTerminalStatus(status)) {
      applyFollowTelemetry(Object.assign({ run_id: runId, status: status },
        payload && (payload.ended_at != null || payload.endedAt != null) ? payload : {}));
      stopStream();
      finishFollowStream();
      followCloseTerminalTranscript(payload, data && data.events);
    }
    return data;
  });
}

function scheduleFollowReconnect(runId) {
  if (!runId || state.runId !== runId || state.streamRetryTimer != null) return;
  const delay = state.streamRetryMs
    ? Math.min(state.streamRetryMs * 2, FOLLOW_STREAM_RETRY_MAX_MS) : FOLLOW_STREAM_RETRY_MS;
  state.streamRetryMs = delay;
  state.streamRetryTimer = setTimeout(() => {
    state.streamRetryTimer = null;
    if (state.runId !== runId) return;
    resyncFollowStream().catch(() => {}).then(() => {
      if (state.runId === runId && !followActivity.terminal) startStream(runId);
    });
  }, delay);
}

function startStream(runId) {
  stopStream();
  const params = new URLSearchParams({ after: String(state.lastSeq) });
  if (TOKEN) params.set("token", TOKEN);
  const es = new EventSource("/api/runs/" + runId + "/stream?" + params.toString());
  state.es = es;
  const mine = () => state.es === es && state.runId === runId;
  es.onmessage = (msg) => {
    if (!mine()) return;
    let batch;
    try { batch = JSON.parse(msg.data); } catch (err) { return; }
    if (!Array.isArray(batch)) return;
    state.streamRetryMs = 0;
    appendEvents(batch);
  };
  // Named `usage` frames (PR #1642) update telemetry live.
  es.addEventListener("usage", (msg) => {
    if (!mine()) return;
    let frame;
    try { frame = JSON.parse(msg.data); } catch (err) { return; }
    const payload = followStreamRun(frame);
    if (payload) applyFollowTelemetry(payload);
  });
  es.addEventListener("end", () => {
    if (!mine()) return;
    stopStream();
    // Refresh lists/badges only; never reopen a message or steal the run.
    loadOverview();
    // End at the deadline or a non-running snapshot is not a terminal run.
    if (followActivity.terminal) { finishFollowStream(); return; }
    resyncFollowStream().then(() => {
      if (state.runId === runId && !followActivity.terminal) startStream(runId);
    }).catch(() => { scheduleFollowReconnect(runId); });
  });
  es.onerror = () => {
    if (!mine()) return;
    stopStream();
    scheduleFollowReconnect(runId);
  };
}

async function openMessage(id, opts) {
  const keepRun = opts && opts.keepRun;
  state.messageId = id;
  if (!keepRun) stopStream();
  const data = await api("/api/messages/" + id);
  const m = data.message;
  // The Result dock panel is retired: selecting a task flows into the
  // Following transcript/progress and, for a needs_input message, into the
  // Send work Respond tab. Selection never opens or reveals a panel (human
  // decision 2026-11-27, msg_17957540732581eb847).
  if (typeof rememberRespondMessage === "function") rememberRespondMessage(m);

  const actions = $("#d-actions"); if (actions) actions.innerHTML = "";
  if (actions && ["dead", "failed", "needs_input"].includes(m.state)) {
    const retry = document.createElement("button");
    retry.textContent = "Retry";
    retry.onclick = async () => { await post("/api/messages/" + m.id + "/retry", {}); loadOverview(); openMessage(m.id); };
    actions.appendChild(retry);
    const fresh = document.createElement("button");
    fresh.textContent = "Retry fresh session";
    fresh.onclick = async () => { await post("/api/messages/" + m.id + "/retry", { fresh: true }); loadOverview(); openMessage(m.id); };
    actions.appendChild(fresh);
    const dismiss = document.createElement("button");
    dismiss.textContent = "Dismiss";
    dismiss.className = "danger";
    dismiss.title = "Close this item: it was answered or superseded";
    dismiss.onclick = async () => {
      await post("/api/messages/" + m.id + "/dismiss", { reason: "answered or superseded" });
      loadOverview(); openMessage(m.id);
    };
    actions.appendChild(dismiss);
  }
  // Review-only items: Done and nothing else.
  if (actions && m.state === "user_review") {
    actions.appendChild(detailReviewDoneButton(m.id));
  }
  if (actions && m.state === "user_answer") actions.appendChild(detailAnswerDoneButton(m.id));

  const latest = data.runs[data.runs.length - 1];
  // Opening a message from the inbox is a click, so showing its newest run is
  // fine. A refresh that keeps the run (answer sent) must not steal it.
  if (latest && !keepRun) {
    await openRun(latest.id, { noFetchDetail: true,
                               trigger: opts && opts.trigger });
  } else if (!latest) {
    renderRunFailure(null, []);
    clearFollowActivity();
    $("#transcript").className = "empty";
    setFileLinkBaseOn("#transcript", (m && m.link_base) || "");
    $("#transcript").textContent = "no runs yet";
  }
  renderPreviousRuns(data.runs, latest && !keepRun ? latest.id : state.runId);
  renderOverview();
}

// --8<-- run-failure:pure
// Client mirror of metrics.classify_error: the first matching pattern wins so
// a specific cause (thinking_400) stays ahead of the generic exit bucket.
const RUN_ERROR_PATTERNS = [
  ["binary_missing", /binary_missing|copilot binary not found|no platform package found|platform package/i],
  ["thinking_400", /content\[\]\.thinking|must be passed back|\bthinking\b.{0,40}\b400\b|\b400\b.{0,40}\bthinking\b/i],
  ["session_in_use", /sessioninusee|session\b[^\n]{0,60}\b(?:is\s+)?(?:already\s+)?in\s+use/i],
  ["loop_guard", /tool call loop|loop guard|loop kill/i],
  ["budget_exhausted", /budget exhausted|stop[- ]loss|fresh input budget|run budget (?:exceeded|exhausted)/i],
  ["turn_budget", /turn budget (?:reached|exceeded)/i],
  ["result_missing", /result\.json|supervisor checkpoint|recovered from final message/i],
  ["worker_lost", /worker lost|worker disappeared|process lost|supervisor restart|\bstale\b/i],
  ["abandoned", /^abandoned:/i],
  ["create_exists", /already exists as a (?:file|directory)|\bfile exists\b|\bEEXIST\b/i],
  ["kill_pid", /'kill' command must specify at least one numeric PID/i],
  ["agent_load", /failed to load|malformed|custom agent|frontmatter|\.agent\.md/i],
  ["external_sigterm", /external_sigterm|sigterm|signal 15\b|exited with (?:code )?(?:-15|143)\b/i],
  ["provider", /provider|\bapi\b|rate limit|overloaded|quota|connection (?:reset|refused|error)|(?:http|status)\s*(?:401|403|429|5\d\d)/i],
  ["exit_timeout", /timed? ?out|timeout|deadline exceeded/i],
  ["exit_nonzero", /copilot exited with code \d+/i],
  ["exit_signal", /exited with code -\d+|\bsignal\b|killed|sigterm|sigkill/i],
];
function runFailureClass(text) {
  const raw = String(text == null ? "" : text).trim();
  if (!raw) return "unknown";
  for (const [name, pattern] of RUN_ERROR_PATTERNS) {
    if (pattern.test(raw)) return name;
  }
  return "unknown";
}

// Client mirror of metrics.classify_tool_error: the tool-error taxonomy names
// the failed call (e.g. edit), not the run, and keeps the same first-match
// order as the server so the panel and metrics agree on one class.
const TOOL_ERROR_CLASSES = [
  "already_exists", "result_checkpoint", "missing_path", "invalid_args", "denied",
  "timeout", "network", "exit_code", "unknown",
];
const TOOL_ERROR_PATTERNS = [
  ["result_checkpoint", /result\.json\b[^\n]{0,240}(?:checkpoint|already exists)|checkpoint[^\n]{0,240}result\.json\b/i],
  ["already_exists", /already exists|file exists|\bEEXIST\b|path\b[^\n]{0,80}\bexists\b/i],
  ["missing_path", /no such file or directory|\bENOENT\b|parent directory does not exist|path\b[^\n]{0,80}\b(?:not found|does not exist)\b|shell ?id\b[^\n]{0,40}\bnot found\b|unknown shell id|cannot find (?:the )?(?:file|path|directory)|\bENOTDIR\b/i],
  ["invalid_args", /invalid (?:argument|option|parameter|value|view_range)|unrecognized (?:argument|option)|unknown (?:option|argument)|must specify at least one numeric PID|\bEINVAL\b|no match found|multiple matches found|\brequired\s*$|usage:\s|\bmissing required\b/i],
  ["denied", /permission denied|operation not permitted|\bEACCES\b|\bEPERM\b|not allowed|denied|blocked|guard rule|policy/i],
  ["timeout", /timed? ?out|timeout|deadline exceeded|\bETIMEDOUT\b/i],
  ["network", /connection (?:reset|refused|closed|error|failed)|could not resolve|name resolution|network is unreachable|no route to host|\bECONNRESET\b|\bECONNREFUSED\b|\bENETUNREACH\b|\bEHOSTUNREACH\b|getaddrinfo|\bdns\b|tls handshake|socket (?:error|hang up)|failed to fetch|stream (?:error|closed)|rate limit|overloaded|quota|(?:http|status)(?: code)?\s*(?:429|5\d\d)/i],
  ["exit_code", /exit (?:status|code) -?\d+|exited with (?:code )?-?\d+|command failed with exit code|non-zero exit/i],
];
function classifyToolError(text, code, exitCode) {
  const name = String(code == null ? "" : code).trim();
  if (TOOL_ERROR_CLASSES.indexOf(name) !== -1 && name !== "unknown") return name;
  const raw = String(text == null ? "" : text).trim();
  if (raw) {
    for (const [klass, pattern] of TOOL_ERROR_PATTERNS) {
      if (pattern.test(raw)) return klass;
    }
  }
  if (exitCode != null && exitCode !== 0) return "exit_code";
  return "unknown";
}
function toolErrorMessage(data) {
  const d = data && typeof data === "object" ? data : {};
  const error = d.error;
  let code = "";
  let message = "";
  if (error && typeof error === "object" && !Array.isArray(error)) {
    code = String(error.code == null ? "" : error.code);
    let text = error.message;
    if (text == null || text === "") text = error.detail;
    message = text == null ? "" : String(text);
  } else if (typeof error === "string") {
    message = error;
  } else if (error != null && error !== "") {
    message = String(error);
  }
  if (!message) {
    const result = d.result;
    const holder = result && typeof result === "object" && !Array.isArray(result) ? result : d;
    if (typeof holder.content === "string") message = holder.content;
  }
  return { code, message };
}
function toolExitCode(data) {
  const d = data && typeof data === "object" ? data : {};
  const shell = d.shellExecution;
  if (shell && typeof shell === "object" && !Array.isArray(shell)) {
    const value = shell.exitCode;
    if (typeof value === "number" && Number.isInteger(value)) return value;
  }
  for (const key of ["exitCode", "exit_code"]) {
    const value = d[key];
    if (typeof value === "number" && Number.isInteger(value)) return value;
  }
  return null;
}
function toolFailurePairs(events) {
  const list = Array.isArray(events) ? events : [];
  const names = {};
  list.forEach((ev) => {
    if (!ev || ev.type !== "tool.execution_start") return;
    const d = ev.data && typeof ev.data === "object" ? ev.data : {};
    const callId = d.toolCallId || d.tool_call_id;
    const tool = d.toolName || d.name;
    if (callId && tool) names[String(callId)] = String(tool);
  });
  const pairs = [];
  const seen = {};
  list.forEach((ev, index) => {
    if (!ev || ev.type !== "tool.execution_complete") return;
    const d = ev.data && typeof ev.data === "object" ? ev.data : {};
    const failed = d.success === false ||
      (d.success === undefined && Boolean(d.error));
    if (!failed) return;
    const callId = d.toolCallId || d.tool_call_id;
    const key = callId ? String(callId) : "seq:" + String(ev.seq == null ? index : ev.seq);
    if (seen[key]) return;
    seen[key] = true;
    const tool = (callId && names[String(callId)]) || d.toolName || d.name || "tool";
    const err = toolErrorMessage(d);
    pairs.push({
      tool: String(tool),
      error_class: classifyToolError(err.message, err.code, toolExitCode(d)),
    });
  });
  return pairs;
}
// A completed run has no failure to show, even if an earlier tool call failed
// and the run recovered; a restart-interrupted run is not a failure either.
function runFailureModel(run, events) {
  const cause = run && (run.stop_cause !== undefined ? run.stop_cause : run.stopCause);
  if (!run || run.status !== "failed" ||
      String(cause || "").trim().toLowerCase() === "restart") return null;
  const text = run.error == null ? "" : String(run.error);
  return {
    failureClass: runFailureClass(text),
    toolErrors: toolFailurePairs(events),
    errorText: text.trim(),
  };
}
// --8<-- end run-failure:pure

function renderRunFailure(run, events) {
  const box = $("#d-failure");
  if (!box) return;
  box.innerHTML = "";
  box.hidden = true;
  const model = runFailureModel(run, events);
  if (!model) return;
  const add = (text, cls) => {
    const item = document.createElement("span");
    item.className = "badge " + cls;
    item.textContent = text;
    box.appendChild(item);
  };
  add(model.failureClass, "failure-class");
  model.toolErrors.forEach((item) => {
    add(item.tool + ":" + item.error_class, "tool-error");
  });
  if (model.errorText) {
    const text = document.createElement("div");
    text.className = "run-failure-text dim";
    text.textContent = model.errorText;
    box.appendChild(text);
  }
  box.hidden = false;
}

async function openRun(runId, opts) {
  state.runId = runId;
  state.lastSeq = 0;
  stopStream();
  setFollow(true);
  const run = await loadEvents(runId);
  // Drop a stale answer panel (form or "Answer sent" entry) when the run
  // belongs to another message; only clear on a message mismatch. The owner
  // tag covers the sent entry too, where answerMessageId is already null.
  const owner = answerPanelOwner();
  if (owner && run.message_id !== owner) {
    clearAnswerPanel();
  }
  renderRunFailure(run, run.events);
  const m = await api("/api/messages/" + run.message_id);
  if (!run.link_base && m && m.message) run.link_base = m.message.link_base || "";
  setFileLinkBaseOn("#transcript", run.link_base || "");
  renderPreviousRuns(m.runs, run.id); state.messageId = run.message_id;
  if (typeof rememberRespondMessage === "function") rememberRespondMessage(m.message);
  if (followActivity.runId === String(run.id)) setFollowSubject(m.message.subject);
  const actions = $("#d-actions"); if (actions) actions.innerHTML = "";
  const paused = run.paused === true || run.status === "paused";
  if (actions && (run.status === "running" || paused)) {
    const toggle = document.createElement("button");
    toggle.textContent = paused ? "Resume" : (run.pausing ? "Pausing…" : "Pause");
    toggle.title = paused ? "Requeue this paused task; it resumes the same session" : "Pause this run; resume later from Active";
    toggle.disabled = !paused && !!run.pausing;
    toggle.onclick = async () => {
      await post("/api/runs/" + run.id + (paused ? "/resume" : "/pause"), {});
      loadOverview();
      openRun(run.id);
    };
    actions.appendChild(toggle);
    if (!paused) {
      const kill = document.createElement("button");
      kill.className = "danger";
      kill.textContent = "Cancel run";
      kill.onclick = async () => { await post("/api/runs/" + run.id + "/cancel", {}); loadOverview(); };
      actions.appendChild(kill);
    }
    if (!paused && run.mode === "acp") {
      const steer = document.createElement("form");
      steer.className = "row";
      const input = document.createElement("input");
      input.placeholder = "steer this run mid-turn…";
      input.style.flex = "1";
      const send = document.createElement("button");
      send.textContent = "Steer";
      steer.append(input, send);
      steer.onsubmit = async (ev) => {
        ev.preventDefault();
        const text = input.value.trim();
        if (!text) return;
        try {
          await post("/api/runs/" + run.id + "/steer", { text });
          input.value = "";
        } catch (err) {
          alert(String(err.message || err));
        }
      };
      actions.appendChild(steer);
    }
  }
  // Stream even for a terminal run: the server replays any events written
  // after the /events page and then closes, so a stop never leaves a tail gap.
  startStream(run.id);
  // Opening a run rebuilds #d-actions, which used to drop the Done that
  // openMessage had just added for a user_review item. Re-add it here so the
  // review stays acknowledgeable while it is on screen.
  if (actions && m.message.state === "user_review") {
    actions.appendChild(detailReviewDoneButton(m.message.id));
  }
  if (actions && m.message.state === "user_answer") actions.appendChild(detailAnswerDoneButton(m.message.id));
  rememberSelection();
  renderOverview();
}

function previousRunsModel(runs, currentRunId) {
  const current = currentRunId == null ? "" : String(currentRunId);
  return (Array.isArray(runs) ? runs : []).filter((r) =>
    r && r.id != null && String(r.id) !== current)
    .sort((a, b) => String(b.started_at || "").localeCompare(String(a.started_at || "")));
}

function renderPreviousRuns(runs, currentRunId) {
  const box = $("#prev-runs"), listEl = $("#prev-runs-list"), summary = $("#prev-runs-summary");
  if (!box || !listEl) return;
  const previous = previousRunsModel(runs, currentRunId);
  listEl.innerHTML = "";
  box.hidden = !previous.length;
  if (summary) summary.textContent = "Previous runs (" + previous.length + ")";
  previous.forEach((r) => {
    const row = document.createElement("button");
    row.type = "button"; row.className = "prev-run"; row.title = "Open run " + r.id;
    const st = followStatusInfo(r.status);
    row.appendChild(followElement("span",
      "badge " + (st.cls === "completed" ? "done" : (st.cls || "queued")), st.label));
    row.appendChild(followElement("span", "prev-run-id", String(r.id)));
    const meta = followElement("span", "prev-run-meta");
    stampAgo(meta, r.started_at, " ago" + (r.exit_code == null ? "" : " · exit " + r.exit_code));
    row.appendChild(meta);
    row.onclick = () => { openRun(r.id).catch(() => {}); };
    listEl.appendChild(row);
  });
}

$("#send").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const form = new FormData(ev.target);
  const body = sendFormBody(Object.fromEntries(form.entries()), state.sendProjects || []);
  body.body = body.body || "";
  const refs = sendRefsPayload(state.sendRefs || []);
  if (refs) body.refs = refs;
  try {
    const res = await post("/api/messages", body);
    writeSendProject(body.project);
    ev.target.reset();
    clearSendRefs();
    resetSendPriority(ev.target.querySelector("#send-priority"));
    resetSendProject(body.project);
    await loadOverview();
    openMessage(res.id, { reveal: false });
  } catch (err) {
    alert(String(err.message || err));
  }
});

// ---- Help: browseable org README ----------------------------------------
// README.md is the single source of truth: /api/help is re-read per request
// and returns a heading tree plus escaped HTML bodies. The URL hash is the
// view state (#help/<slug>), so back/forward and direct links both work.
const HELP_HASH_RE = /^#help(?:\/([^/?#]+))?$/;
let helpState = null;
let helpLoad = null;

function helpHashSlug() {
  const match = HELP_HASH_RE.exec(String(location.hash || ""));
  if (!match) return null;
  return match[1] ? decodeURIComponent(match[1]) : "";
}
function helpSetOpen(open) {
  const view = $("#help-view");
  if (view) view.hidden = !open;
}
function helpViewOpen() {
  const view = $("#help-view");
  return !!(view && !view.hidden);
}
function helpEmpty(message) {
  const box = $("#help-empty");
  const doc = $("#help-doc");
  const nav = $("#help-nav");
  if (box) {
    box.textContent = String(message || "Help is unavailable.");
    box.hidden = false;
  }
  if (doc) doc.innerHTML = "";
  if (nav) nav.innerHTML = "";
}
function helpClearEmpty() {
  const box = $("#help-empty");
  if (box) { box.hidden = true; box.textContent = ""; }
}
function helpEnsure() {
  if (helpState) return Promise.resolve(helpState);
  if (helpLoad) return helpLoad;
  helpLoad = api("/api/help").then((data) => {
    const sections = data && Array.isArray(data.sections) ? data.sections : [];
    const map = new Map();
    sections.forEach((section) => map.set(section.slug, section));
    helpState = {
      data: data || {},
      sections: sections,
      map: map,
      active: "",
      query: "",
      expanded: new Set(),
    };
    helpLoad = null;
    return helpState;
  }).catch((err) => {
    helpLoad = null;
    helpEmpty("Help is unavailable: " + String((err && err.message) || err));
    helpSetOpen(true);
    return null;
  });
  return helpLoad;
}
function helpAncestors(state, slug) {
  const chain = [];
  let cursor = slug;
  const guard = new Set();
  while (cursor && state.map.has(cursor) && !guard.has(cursor)) {
    guard.add(cursor);
    chain.unshift(cursor);
    cursor = state.map.get(cursor).parent || "";
  }
  return chain;
}
function helpGo(slug, replace) {
  const target = "#help/" + encodeURIComponent(slug);
  helpSetOpen(true);
  if ((location.hash || "") === target) { helpRender(slug); return; }
  if (replace) {
    history.replaceState(null, "", location.pathname + location.search + target);
    helpRender(slug);
  } else {
    location.hash = target.slice(1);
  }
}
function helpClose() {
  const params = new URLSearchParams(location.search);
  params.delete("view");
  const qs = params.toString();
  history.replaceState(null, "", location.pathname + (qs ? "?" + qs : ""));
  helpSetOpen(false);
}
function helpRenderCrumbs(state) {
  const nav = $("#help-crumbs");
  if (!nav) return;
  const chain = helpAncestors(state, state.active);
  nav.textContent = "";
  chain.forEach((slug, index) => {
    if (index) {
      const sep = document.createElement("span");
      sep.className = "help-crumb-sep";
      sep.textContent = "›";
      nav.appendChild(sep);
    }
    const section = state.map.get(slug);
    const button = document.createElement("button");
    button.type = "button";
    button.className = "help-crumb";
    button.dataset.helpSlug = slug;
    button.textContent = section ? section.heading : slug;
    if (index === chain.length - 1) button.setAttribute("aria-current", "page");
    nav.appendChild(button);
  });
}
function helpRenderNav(state) {
  const nav = $("#help-nav");
  if (!nav) return;
  const query = String(state.query || "").trim().toLowerCase();
  const matched = new Set();
  if (query) {
    state.sections.forEach((section) => {
      const haystack = (section.heading + "\n" + (section.text || "")).toLowerCase();
      if (haystack.indexOf(query) >= 0) {
        matched.add(section.slug);
        helpAncestors(state, section.slug).forEach((slug) => matched.add(slug));
      }
    });
  }
  const expanded = new Set(state.expanded);
  helpAncestors(state, state.active).forEach((slug) => expanded.add(slug));

  function nodeHtml(node) {
    const section = state.map.get(node.slug);
    if (!section) return "";
    if (query && !matched.has(node.slug)) return "";
    const kids = Array.isArray(node.children) ? node.children : [];
    const open = query ? true : expanded.has(node.slug);
    let out = '<li><div class="help-node">';
    if (kids.length) {
      out += '<button type="button" class="help-toggle" data-help-toggle="' +
        escHtml(node.slug) + '" aria-expanded="' + (open ? "true" : "false") +
        '" aria-label="' + (open ? "Collapse " : "Expand ") +
        escHtml(node.heading) + '">' + (open ? "▾" : "▸") + "</button>";
    } else {
      out += '<span class="help-toggle" aria-hidden="true"></span>';
    }
    out += '<button type="button" class="help-link" data-help-slug="' +
      escHtml(node.slug) + '"' + (node.slug === state.active ? ' aria-current="page"' : "") +
      '><span class="help-lvl">H' + Number(section.level || 1) + "</span>" +
      escHtml(node.heading) + "</button></div>";
    if (kids.length && open) {
      out += "<ul>" + kids.map(nodeHtml).join("") + "</ul>";
    }
    return out + "</li>";
  }

  const tree = Array.isArray(state.data.tree) ? state.data.tree : [];
  let html = tree.length ? "<ul>" + tree.map(nodeHtml).join("") + "</ul>" : "";
  if (query) {
    html = '<div class="help-status">' + matched.size +
      " section" + (matched.size === 1 ? "" : "s") + ' match “' +
      escHtml(state.query.trim()) + '”</div>' + html;
    if (!matched.size) html += '<div class="help-status">No heading or body text matches.</div>';
  }
  nav.innerHTML = html;
}
function helpRenderDoc(state) {
  const doc = $("#help-doc");
  if (!doc) return;
  const section = state.map.get(state.active);
  if (!section) { doc.innerHTML = ""; return; }
  const children = state.sections.filter((item) => item.parent === section.slug);
  let html = '<h2 class="help-title">' + escHtml(section.heading) + "</h2>";
  html += section.html || '<p class="dim">This section has no body text.</p>';
  if (children.length) {
    html += '<nav class="help-subnav" aria-label="Subsections"><h3>In this section</h3><ul>';
    children.forEach((child) => {
      html += '<li><button type="button" class="help-link" data-help-slug="' +
        escHtml(child.slug) + '">' + escHtml(child.heading) + "</button></li>";
    });
    html += "</ul></nav>";
  }
  doc.innerHTML = html;
}
function helpRender(slug) {
  const state = helpState;
  if (!state) return;
  helpClearEmpty();
  helpSetOpen(true);
  if (!state.map.has(slug)) {
    helpEmpty('No help section named “' + slug + '”. Choose one from the list.');
    return;
  }
  if (state.active !== slug) {
    helpAncestors(state, slug).forEach((item) => state.expanded.add(item));
  }
  state.active = slug;
  helpRenderCrumbs(state);
  helpRenderNav(state);
  helpRenderDoc(state);
  const doc = $("#help-doc");
  if (doc && doc.focus) doc.focus({ preventScroll: true });
  if (doc) doc.scrollTop = 0;
}
function helpSync() {
  const slug = helpHashSlug();
  const wanted = slug !== null || /(?:^|[?&])view=help(?:&|$)/.test(String(location.search || ""));
  if (!wanted) { helpSetOpen(false); return; }
  helpSetOpen(true);
  helpEnsure().then((state) => {
    if (!state) return;
    if (!state.data.available || !state.sections.length) {
      helpEmpty(state.data.error || "README.md has no headings to browse yet.");
      return;
    }
    if (slug === null) {
      const target = state.sections[0].slug;
      const params = new URLSearchParams(location.search);
      params.delete("view");
      const qs = params.toString();
      history.replaceState(null, "", location.pathname + (qs ? "?" + qs : "") +
        "#help/" + encodeURIComponent(target));
      helpRender(target);
      return;
    }
    helpRender(slug || state.sections[0].slug);
  });
}
function helpOpen() {
  if (helpState) {
    const slug = helpHashSlug();
    helpGo(slug || helpState.sections[0].slug);
    return;
  }
  helpEnsure().then((state) => {
    if (!state) return;
    if (!state.data.available || !state.sections.length) {
      helpSetOpen(true);
      helpEmpty(state.data.error || "README.md has no headings to browse yet.");
      return;
    }
    helpGo(helpHashSlug() || state.sections[0].slug);
  });
}
function initHelp() {
  const open = $("#help-open");
  if (open) open.addEventListener("click", helpOpen);
  const close = $("#help-close");
  if (close) close.addEventListener("click", helpClose);
  const search = $("#help-search");
  if (search) {
    search.addEventListener("input", () => {
      if (!helpState) return;
      helpState.query = String(search.value || "");
      helpRenderNav(helpState);
    });
  }
  const nav = $("#help-nav");
  function sectionButton(event) {
    const target = event.target;
    if (!target || !target.closest) return null;
    return target.closest("[data-help-slug]");
  }
  if (nav) {
    nav.addEventListener("click", (event) => {
      const link = sectionButton(event);
      if (link) { helpGo(link.getAttribute("data-help-slug")); return; }
      const toggle = event.target && event.target.closest
        ? event.target.closest("[data-help-toggle]") : null;
      if (toggle && helpState) {
        const slug = toggle.getAttribute("data-help-toggle");
        if (helpState.expanded.has(slug)) helpState.expanded.delete(slug);
        else helpState.expanded.add(slug);
        helpRenderNav(helpState);
      }
    });
    nav.addEventListener("keydown", (event) => {
      if (["ArrowDown", "ArrowUp", "Home", "End"].indexOf(event.key) < 0) return;
      const links = Array.prototype.slice.call(nav.querySelectorAll(".help-link"))
        .filter((node) => node.offsetParent !== null || true);
      if (!links.length) return;
      const index = links.indexOf(document.activeElement);
      let next = index;
      if (event.key === "Home") next = 0;
      else if (event.key === "End") next = links.length - 1;
      else if (index < 0) next = 0;
      else next = (index + (event.key === "ArrowDown" ? 1 : -1) + links.length) % links.length;
      event.preventDefault();
      links[next].focus();
    });
  }
  const doc = $("#help-doc");
  if (doc) {
    doc.addEventListener("click", (event) => {
      const link = sectionButton(event);
      if (link) helpGo(link.getAttribute("data-help-slug"));
    });
  }
  const crumbs = $("#help-crumbs");
  if (crumbs) {
    crumbs.addEventListener("click", (event) => {
      const link = sectionButton(event);
      if (link) helpGo(link.getAttribute("data-help-slug"));
    });
  }
  if (typeof window !== "undefined" && window.addEventListener) {
    window.addEventListener("hashchange", helpSync);
  }
  if (typeof document !== "undefined" && document.addEventListener) {
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && helpViewOpen()) helpClose();
    });
  }
  helpSync();
}

// ---- PRs panel ---------------------------------------------------------
// One tab per project from GET /api/prs. The route is read-only and may be
// absent (404) or failing: a failed poll keeps the last good rows and shows
// the error instead of blanking the list.
// --8<-- prs:panel
const PR_POLL_MS = 60000;
const PR_STATES = ["ready", "blocked", "draft", "conflict"];
const prView = { payload: null, loading: false, error: "", at: 0 };
let prTimer = null;
function prStateName(value) {
  const name = String(value == null ? "" : value).toLowerCase();
  return PR_STATES.indexOf(name) >= 0 ? name : "ready";
}
// Only http(s) links become anchors. Anything else stays plain text rather
// than becoming a javascript: URL.
function prSafeUrl(value) {
  const raw = String(value == null ? "" : value).trim();
  return /^https?:\/\//i.test(raw) ? raw : "";
}
function prAgeLabel(hours) {
  const h = Number(hours);
  if (!Number.isFinite(h) || h < 0) return "";
  if (h < 1) return "<1h";
  if (h < 48) return Math.round(h) + "h";
  return Math.round(h / 24) + "d";
}
function prProjects(payload) {
  const list = payload && Array.isArray(payload.projects) ? payload.projects : [];
  return list.filter((p) => p && typeof p === "object" && p.project);
}
// Remembered tab first, then the first project: a project that disappears
// falls back cleanly instead of stranding the panel on a dead tab.
function prPickProject(projects, saved) {
  const slugs = projects.map((p) => p.project);
  if (saved && slugs.indexOf(saved) >= 0) return saved;
  return slugs.length ? slugs[0] : "";
}
function prTabsHtml(projects, active) {
  return projects.map((p) => {
    const on = p.project === active;
    const count = Array.isArray(p.open) ? p.open.length : 0;
    return '<button type="button" class="art-tab pr-tab' +
      (p.error ? " pr-tab-error" : "") + '" id="pr-tab-' + escHtml(p.project) +
      '" data-pr-tab="' + escHtml(p.project) + '" role="tab" aria-selected="' +
      (on ? "true" : "false") + '" aria-controls="prs" tabindex="' +
      (on ? "0" : "-1") + '">' + escHtml(p.label || p.project) +
      ' <span class="dim">' + count + "</span>" +
      (p.error ? '<span class="pr-dot" role="img" aria-label="error"></span>' : "") +
      "</button>";
  }).join("");
}
function prRowsHtml(project) {
  const open = project && Array.isArray(project.open) ? project.open : [];
  const note = project && project.error
    ? '<div class="empty pr-error">' + escHtml(project.error) + "</div>" : "";
  if (!open.length) return note + '<div class="empty">No open PRs</div>';
  return note + open.map((pr) => {
    const state = prStateName(pr && pr.state);
    const url = prSafeUrl(pr && pr.url);
    const number = pr && pr.number != null ? pr.number : "?";
    const title = "#" + number + " " + ((pr && pr.title) || "");
    const link = url
      ? '<a class="pr-link" href="' + escHtml(url) +
        '" target="_blank" rel="noopener">' + escHtml(title) + "</a>"
      : '<span class="pr-link">' + escHtml(title) + "</span>";
    const bits = [pr && pr.author ? String(pr.author) : "",
                  prAgeLabel(pr && pr.age_hours)].filter(Boolean);
    // A tooltip timestamp is still a timestamp: it carries the MBT label too.
    const created = pr && pr.created_at ? fmtMBT(pr.created_at, "datetime") : "";
    const tip = created ? "Opened " + created : "";
    return '<div class="pr-row" data-pr-number="' + escHtml(number) + '"' +
      (tip ? ' title="' + escHtml(tip) + '"' : "") + ">" +
      link + '<span class="pr-meta">' + escHtml(bits.join(" · ")) + "</span>" +
      '<span class="pr-chip ' + state + '"' +
      (pr && pr.reason ? ' title="' + escHtml(pr.reason) + '"' : "") + ">" +
      state + "</span></div>";
  }).join("");
}
function prRender() {
  const bar = $("#pr-tabs");
  const body = $("#prs");
  const stamp = $("#prs-updated");
  if (!bar || !body) return;
  const payload = prView.payload;
  const projects = prProjects(payload);
  if (stamp) {
    // The payload instant is UTC; print it on the same MBT wall clock the
    // header clock uses, never as a host-zone time.
    const when = payload && payload.updated_at
      ? fmtMBT(payload.updated_at, "datetime") : "";
    stamp.textContent = when ? "updated " + when : "";
  }
  const everyEmpty = projects.length > 0 &&
    projects.every((p) => !Array.isArray(p.open) || !p.open.length);
  if (!projects.length || everyEmpty) {
    bar.innerHTML = "";
    body.innerHTML = '<div class="empty">' +
      escHtml(prView.error ? "PRs unavailable" : "No open PRs") + "</div>";
    body.setAttribute("role", "tabpanel");
    return;
  }
  const saved = dock.prTab ? dock.prTab[dock.workspace] : "";
  const active = prPickProject(projects, saved);
  const project = projects.filter((p) => p.project === active)[0] || projects[0];
  bar.innerHTML = prTabsHtml(projects, project.project);
  body.innerHTML = prRowsHtml(project) +
    (prView.error ? '<div class="empty pr-error">' +
      escHtml(prView.error) + "</div>" : "");
  body.setAttribute("role", "tabpanel");
  body.setAttribute("aria-labelledby", "pr-tab-" + String(project.project || ""));
}
function prSetActive(slug) {
  const projects = prProjects(prView.payload);
  if (!projects.some((p) => p.project === slug)) return;
  if (!dock.prTab) dock.prTab = {};
  dock.prTab[dock.workspace] = slug;
  if (typeof saveDock === "function") saveDock();
  prRender();
}
// --8<-- end prs:panel

function prPolling() {
  if (typeof document !== "undefined" && document.hidden) return false;
  return typeof panelOnScreen === "function"
    ? panelOnScreen("prs") : panelVisible(dock.hidden, "prs");
}
// One timer at a time: becomes visible starts it and forces a read, hidden
// stops it. A workspace or tab switch that leaves the panel visible keeps the
// same cadence.
function syncPrPoller() {
  const on = prPolling();
  if (on && prTimer == null) {
    prTimer = setInterval(() => loadPrs({ force: true }), PR_POLL_MS);
    loadPrs({ force: true });
  } else if (!on && prTimer != null) {
    clearInterval(prTimer);
    prTimer = null;
  }
}
async function loadPrs(opts) {
  const force = Boolean(opts && opts.force);
  if (prView.loading) return;
  if (!force && prView.at && Date.now() - prView.at < PR_POLL_MS) return;
  prView.loading = true;
  try {
    const raw = await api("/api/prs");
    prView.payload = raw && typeof raw === "object" ? raw : null;
    prView.at = Date.now();
    prView.error = "";
  } catch (err) {
    // Keep prView.payload: a failed poll must not blank the last good rows.
    prView.error = err && err.status === 404
      ? "PRs endpoint not available yet"
      : "PRs unavailable";
  } finally {
    prView.loading = false;
    prRender();
  }
}
function initPrPanel() {
  const bar = $("#pr-tabs");
  if (bar) {
    bar.addEventListener("click", (e) => {
      const btn = e.target.closest("[data-pr-tab]");
      if (btn) prSetActive(btn.getAttribute("data-pr-tab"));
    });
    bar.addEventListener("keydown", (e) => {
      const btn = e.target.closest("[data-pr-tab]");
      if (!btn) return;
      const tabs = Array.prototype.slice.call(
        bar.querySelectorAll("[data-pr-tab]"));
      const index = tabs.indexOf(btn);
      const next = workspaceStep(index, e.key, tabs.length);
      if (index < 0 || next === index) return;
      e.preventDefault();
      prSetActive(tabs[next].getAttribute("data-pr-tab"));
      tabs[next].focus();
    });
  }
  document.addEventListener("visibilitychange", syncPrPoller);
  window.addEventListener("focus", syncPrPoller);
  syncPrPoller();
}

// ---- Providers panel -----------------------------------------------------
// The server never returns an API key: this view only ever sees `has_key`,
// and the key input is a write-only password field cleared after a save.
function providersFormDefaults(service) {
  return {
    id: service ? service.id : "",
    name: service ? service.name : "",
    provider_type: service ? service.provider_type : "anthropic",
    base_url: service ? service.base_url : "",
    model: service ? service.model : "",
    models: service ? (service.models || []).join(", ") : "",
    max_prompt_tokens: service ? service.max_prompt_tokens : 840000,
    max_output_tokens: service ? service.max_output_tokens : 32000,
  };
}
function providersAllModels(data) {
  const out = [];
  ((data && data.services) || []).forEach((svc) => {
    (svc.models || []).forEach((model) => {
      if (model && out.indexOf(model) < 0) out.push(model);
    });
  });
  return out;
}
function providersFindService(id) {
  const data = state.providers.data;
  return ((data && data.services) || []).find((item) => item.id === id) || null;
}
function providersTestHtml(id) {
  const result = state.providers.test[id];
  if (!result) return '<span id="prov-test-' + escHtml(id) + '" class="prov-status"></span>';
  if (result.loading) {
    return '<span id="prov-test-' + escHtml(id) + '" class="prov-status warn">testing…</span>';
  }
  const ok = Boolean(result.ok);
  const label = ok
    ? "connection ok" + (result.status != null ? " (HTTP " + escHtml(result.status) + ")" : "")
    : "connection failed" + (result.detail ? ": " + escHtml(result.detail) : "");
  return '<span id="prov-test-' + escHtml(id) + '" class="prov-status ' +
    (ok ? "ok" : "bad") + '">' + label + "</span>";
}
function providersServiceCard(service) {
  const badges = [];
  if (service.active) badges.push('<span class="prov-badge active">active</span>');
  badges.push(service.has_key
    ? '<span class="prov-badge">key set</span>'
    : '<span class="prov-badge missing">no key</span>');
  return '<div class="prov-card">' +
    '<div class="prov-title"><span class="name">' + escHtml(service.name) + "</span>" +
    badges.join("") + "</div>" +
    '<div class="prov-meta">' +
      '<div><div class="prov-k">Type</div><div class="prov-v">' + escHtml(service.provider_type) + "</div></div>" +
      '<div><div class="prov-k">Model</div><div class="prov-v">' + escHtml(service.model) + "</div></div>" +
      '<div><div class="prov-k">Base URL</div><div class="prov-v">' + escHtml(service.base_url) + "</div></div>" +
      '<div><div class="prov-k">Max prompt / output</div><div class="prov-v">' +
        escHtml(service.max_prompt_tokens) + " / " + escHtml(service.max_output_tokens) + "</div></div>" +
      '<div><div class="prov-k">API key</div><div class="prov-v">' +
        (service.has_key ? "•••••••• (stored host-side)" : "not set") + "</div></div>" +
    "</div>" +
    '<div class="prov-actions">' +
      '<button type="button" data-prov-action="edit" data-id="' + escHtml(service.id) + '">Edit</button>' +
      '<button type="button" data-prov-action="test" data-id="' + escHtml(service.id) + '">Test</button>' +
      '<button type="button" class="ghost" data-prov-action="delete" data-id="' + escHtml(service.id) + '"' +
        (service.active ? ' disabled title="Switch away before removing the active service"' : "") +
        ">Remove</button>" +
      providersTestHtml(service.id) +
    "</div>" +
    "</div>";
}
function providersFormHtml() {
  const editing = state.providers.editingId
    ? providersFindService(state.providers.editingId) : null;
  const form = state.providers.form || providersFormDefaults(editing);
  const allModels = providersAllModels(state.providers.data);
  (form.models || "").split(",").forEach((item) => {
    const model = item.trim();
    if (model && allModels.indexOf(model) < 0) allModels.push(model);
  });
  if (form.model && allModels.indexOf(form.model) < 0) allModels.push(form.model);
  const options = allModels.map((model) =>
    '<option value="' + escHtml(model) + '"></option>').join("");
  const types = ["anthropic", "openai"].map((type) =>
    '<option value="' + type + '"' + (form.provider_type === type ? " selected" : "") +
    ">" + type + "</option>").join("");
  const keyPlaceholder = editing && editing.has_key
    ? "leave blank to keep existing key"
    : "enter API key";
  return '<form id="prov-form" class="prov-card">' +
    '<div class="prov-title"><span class="name">' +
      (editing ? "Edit service: " + escHtml(editing.name) : "Add provider service") +
    "</span></div>" +
    '<div class="prov-form">' +
      '<div class="prov-field"><label for="prov-name">Name</label>' +
        '<input id="prov-name" name="name" type="text" autocomplete="off" value="' +
        escHtml(form.name) + '" required></div>' +
      '<div class="prov-field"><label for="prov-type">Provider type</label>' +
        '<select id="prov-type" name="provider_type" class="select-ctl">' + types + "</select></div>" +
      '<div class="prov-field"><label for="prov-base-url">Base URL</label>' +
        '<input id="prov-base-url" name="base_url" type="text" autocomplete="off" value="' +
        escHtml(form.base_url) + '" required></div>' +
      '<div class="prov-field"><label for="prov-model">Model</label>' +
        '<input id="prov-model" name="model" type="text" list="prov-models" autocomplete="off" value="' +
        escHtml(form.model) + '" required></div>' +
      '<div class="prov-field"><label for="prov-models">Model IDs (comma-separated, editable)</label>' +
        '<input id="prov-models" name="models" type="text" autocomplete="off" value="' +
        escHtml(form.models) + '"></div>' +
      '<div class="prov-field"><label for="prov-prompt">Max prompt tokens</label>' +
        '<input id="prov-prompt" name="max_prompt_tokens" type="number" min="1" value="' +
        escHtml(form.max_prompt_tokens) + '"></div>' +
      '<div class="prov-field"><label for="prov-output">Max output tokens</label>' +
        '<input id="prov-output" name="max_output_tokens" type="number" min="1" value="' +
        escHtml(form.max_output_tokens) + '"></div>' +
      '<div class="prov-field"><label for="prov-key">API key</label>' +
        '<input id="prov-key" name="api_key" type="password" autocomplete="off" value="" placeholder="' +
        escHtml(keyPlaceholder) + '"></div>' +
    "</div>" +
    '<datalist id="prov-models">' + options + "</datalist>" +
    (editing && editing.has_key
      ? '<label class="prov-row dim"><input id="prov-clear-key" type="checkbox" name="clear_key"> Clear stored key</label>'
      : "") +
    '<div class="prov-actions">' +
      '<button type="submit">' + (editing ? "Save changes" : "Add service") + "</button>" +
      '<button type="button" class="ghost" data-prov-action="cancel">Cancel</button>' +
      '<span id="prov-form-error" class="prov-status bad" role="status" aria-live="polite">' +
        escHtml(state.providers.error) + "</span>" +
    "</div>" +
    "</form>";
}
// One restart state for the Providers panel, derived from /api/providers so
// every surface agrees with the header #restart-indicator (which reads
// /api/state.restart_pending.queued):
//   queued: a restart is actually queued (pending_restart); show the queued
//     wording and never a contradiction.
//   appliedWaiting (apply_pending): copilot.env was rewritten by an apply
//     and no restart is queued, so the service is not active yet; the wording
//     says that instead of implying a restart is pending.
//   envDiffers (restart_required / !matches_active without apply_pending):
//     copilot.env was edited by hand and differs; informational only.
// Returns { queued, appliedWaiting, envDiffers } (also exercised by tests).
function providersRestartModel(data) {
  const d = data && typeof data === "object" ? data : {};
  const pending = d.restart_pending && typeof d.restart_pending === "object"
    ? d.restart_pending : {};
  const queued = pending.queued === true || d.state === "pending_restart";
  const appliedWaiting = !queued && d.state === "apply_pending";
  const envDiffers = !queued && !appliedWaiting &&
    (d.restart_required === true || d.matches_active === false);
  return { queued, appliedWaiting, envDiffers };
}
function providersRender() {
  const box = $("#providers");
  if (!box) return;
  const view = state.providers;
  const data = view.data;
  box.classList.remove("empty");
  if (!data) {
    box.innerHTML = '<div class="empty">' + escHtml(view.error || "loading…") + "</div>";
    return;
  }
  const eff = data.effective || {};
  const active = data.active;
  const pending = data.restart_pending || {};
  const rec = providersRestartModel(data);
  let stateText = "healthy";
  let stateClass = "ok";
  if (rec.queued) {
    stateText = "restart queued" + (pending.reason ? ": " + pending.reason : "");
    stateClass = "warn";
  } else if (rec.appliedWaiting) {
    // copilot.env was changed by an apply (a provider switch or rollback)
    // but no restart is queued: say so plainly and never paint a pending
    // badge beside a hidden header chip.
    stateText = "applied to copilot.env; not active until the next supervisor restart";
    stateClass = "warn";
  } else if (rec.envDiffers) {
    stateText = "edited copilot.env differs from the active service; not a queued restart";
    stateClass = "dim";
  } else if (active && !active.has_key) {
    stateText = "active service has no key";
    stateClass = "bad";
  }
  const allModels = providersAllModels(data);
  const serviceOptions = (data.services || []).map((svc) =>
    '<option value="' + escHtml(svc.id) + '"' +
    (svc.id === data.active_id ? " selected" : "") + ">" +
    escHtml(svc.name) + " (" + escHtml(svc.provider_type) + ")" +
    (svc.has_key ? "" : " — no key") + "</option>").join("");
  const datalist = allModels.map((model) =>
    '<option value="' + escHtml(model) + '"></option>').join("");
  const selectedService = providersFindService(data.active_id);
  const selectedModel = selectedService ? selectedService.model : (eff.model || "");
  const backups = (data.backups || []).map((backup) =>
    "<div>• " + escHtml(backup.created_at) + " — " + escHtml(backup.label || backup.id) + "</div>"
  ).join("");
  let html = "";
  if (view.message) {
    html += '<div class="prov-status ok" role="status" aria-live="polite">' +
      escHtml(view.message) + "</div>";
  }
  html += '<div class="prov-card">' +
    '<div class="prov-title"><span class="name">Global active provider</span>' +
      '<span class="prov-status ' + stateClass + '">' + escHtml(stateText) + "</span></div>" +
    '<div class="prov-meta">' +
      '<div><div class="prov-k">Effective provider type</div><div class="prov-v">' +
        escHtml(eff.provider_type || "—") + "</div></div>" +
      '<div><div class="prov-k">Effective model</div><div class="prov-v">' +
        escHtml(eff.model || "—") + "</div></div>" +
      '<div><div class="prov-k">Effective base URL</div><div class="prov-v">' +
        escHtml(eff.base_url || "—") + "</div></div>" +
      '<div><div class="prov-k">Effective max prompt / output</div><div class="prov-v">' +
        escHtml(eff.max_prompt_tokens || "—") + " / " + escHtml(eff.max_output_tokens || "—") + "</div></div>" +
      '<div><div class="prov-k">Effective key</div><div class="prov-v">' +
        (eff.has_key ? "set (host-side)" : "not set") + "</div></div>" +
    "</div>" +
    '<div class="prov-form">' +
      '<div class="prov-field"><label for="prov-active-service">Active service</label>' +
        '<select id="prov-active-service" class="select-ctl">' + serviceOptions + "</select></div>" +
      '<div class="prov-field"><label for="prov-active-model">Model (selectable or type a model ID)</label>' +
        '<input id="prov-active-model" type="text" list="prov-models-all" autocomplete="off" value="' +
        escHtml(selectedModel) + '"></div>' +
    "</div>" +
    '<datalist id="prov-models-all">' + datalist + "</datalist>" +
    '<div class="prov-actions">' +
      '<button type="button" data-prov-action="activate">Switch active provider</button>' +
      '<button type="button" data-prov-action="refresh" class="ghost">Refresh</button>' +
      '<button type="button" data-prov-action="add" class="ghost">Add service</button>' +
      '<button type="button" data-prov-action="rollback" class="ghost"' +
        ((data.backups || []).length ? "" : " disabled") +
        ' title="Restore the previous copilot.env backup and queue a supervisor restart">Rollback previous config</button>' +
    "</div>" +
    (backups ? '<div class="prov-meta"><div class="prov-k">Backups</div><div class="prov-v">' +
      backups + "</div></div>" : "") +
    "</div>";
  if (view.adding || view.editingId) html += providersFormHtml();
  (data.services || []).forEach((service) => {
    html += providersServiceCard(service);
  });
  box.innerHTML = html;
}
async function loadProviders(opts) {
  const view = state.providers;
  try {
    const data = await api("/api/providers");
    view.data = data;
    view.error = "";
    if (opts && opts.message) view.message = opts.message;
    providersRender();
  } catch (err) {
    view.error = "could not load providers: " + ((err && err.message) || err);
    if (!view.data) providersRender();
    else if (!view.adding && !view.editingId) providersRender();
  }
}
async function providersSubmit(ev) {
  ev.preventDefault();
  const view = state.providers;
  const form = ev.target;
  if (!form || form.id !== "prov-form") return;
  if (view.busy) return;
  const value = (name) => {
    const el = form.querySelector('[name="' + name + '"]');
    return el ? el.value : "";
  };
  const payload = {
    name: value("name").trim(),
    provider_type: value("provider_type"),
    base_url: value("base_url").trim(),
    model: value("model").trim(),
    models: value("models").split(",").map((s) => s.trim()).filter(Boolean),
    max_prompt_tokens: Number(value("max_prompt_tokens")),
    max_output_tokens: Number(value("max_output_tokens")),
  };
  const key = value("api_key");
  if (key) payload.api_key = key;
  const clearEl = form.querySelector('[name="clear_key"]');
  if (clearEl && clearEl.checked) payload.clear_key = true;
  const editingId = view.editingId;
  const path = editingId
    ? "/api/providers/services/" + encodeURIComponent(editingId)
    : "/api/providers/services";
  view.busy = true;
  view.error = "";
  try {
    await post(path, payload);
    view.busy = false;
    view.editingId = "";
    view.adding = false;
    view.form = null;
    await loadProviders({ message: editingId ? "Service updated." : "Service added." });
  } catch (err) {
    view.busy = false;
    view.error = String((err && err.message) || err || "save failed");
    const note = $("#prov-form-error");
    if (note) note.textContent = view.error;
    const keyEl = form.querySelector('[name="api_key"]');
    if (keyEl) keyEl.value = "";
  }
}
// A provider apply/rollback message that matches the real state: "restart
// queued" only when the server says a restart is actually queued, so the
// message never lingers after the restart completed.
function providersActionMessage(prefix, result) {
  const rec = providersRestartModel(result);
  if (rec.queued) return prefix + "; restart queued.";
  if (rec.appliedWaiting) {
    return prefix + "; applied to copilot.env. Activation waits for the next supervisor restart.";
  }
  if (rec.envDiffers) return prefix + "; copilot.env differs from the active service.";
  return prefix + "; active now.";
}
async function providersActivate() {
  const view = state.providers;
  if (view.busy) return;
  const select = $("#prov-active-service");
  const modelEl = $("#prov-active-model");
  const serviceId = select ? select.value : "";
  const model = modelEl ? modelEl.value.trim() : "";
  if (!serviceId) return;
  view.busy = true;
  view.error = "";
  view.message = "";
  try {
    const result = await post("/api/providers/activate", { service_id: serviceId, model: model });
    view.busy = false;
    view.data = result;
    view.message = providersActionMessage("Switched active provider", result);
    providersRender();
  } catch (err) {
    view.busy = false;
    view.message = "";
    view.error = String((err && err.message) || err || "activation failed");
    const note = $("#prov-form-error");
    if (note) note.textContent = view.error;
    providersRender();
    const box = $("#providers");
    if (box) {
      const alert = document.createElement("div");
      alert.className = "prov-status bad";
      alert.setAttribute("role", "alert");
      alert.textContent = view.error;
      box.insertBefore(alert, box.firstChild);
    }
  }
}
async function providersRollback() {
  const view = state.providers;
  if (view.busy) return;
  view.busy = true;
  view.error = "";
  try {
    const result = await post("/api/providers/rollback", {});
    view.busy = false;
    view.data = result;
    view.message = providersActionMessage("Restored previous copilot.env backup", result);
    providersRender();
  } catch (err) {
    view.busy = false;
    view.error = String((err && err.message) || err || "rollback failed");
    providersRender();
  }
}
async function providersTest(id) {
  const view = state.providers;
  view.test[id] = { loading: true };
  const spot = document.getElementById("prov-test-" + id);
  if (spot) spot.textContent = "testing…";
  try {
    const result = await post("/api/providers/services/" + encodeURIComponent(id) + "/test", {});
    view.test[id] = result;
  } catch (err) {
    view.test[id] = { ok: false, detail: String((err && err.message) || err) };
  }
  if (!view.adding && !view.editingId) providersRender();
  else {
    const el = document.getElementById("prov-test-" + id);
    if (el) el.outerHTML = providersTestHtml(id);
  }
}
async function providersDelete(id) {
  const view = state.providers;
  if (view.busy) return;
  view.busy = true;
  view.error = "";
  try {
    await post("/api/providers/services/" + encodeURIComponent(id) + "/delete", {});
    view.busy = false;
    await loadProviders({ message: "Service removed." });
  } catch (err) {
    view.busy = false;
    view.error = String((err && err.message) || err || "remove failed");
    providersRender();
  }
}
function providersClick(ev) {
  const button = ev.target.closest("[data-prov-action]");
  if (!button) return;
  const action = button.getAttribute("data-prov-action");
  const id = button.getAttribute("data-id") || "";
  const view = state.providers;
  if (action === "refresh") loadProviders();
  else if (action === "add") {
    view.adding = true;
    view.editingId = "";
    view.form = providersFormDefaults(null);
    view.error = "";
    view.message = "";
    providersRender();
  } else if (action === "edit") {
    const service = providersFindService(id);
    if (!service) return;
    view.adding = false;
    view.editingId = id;
    view.form = providersFormDefaults(service);
    view.error = "";
    view.message = "";
    providersRender();
  } else if (action === "cancel") {
    view.adding = false;
    view.editingId = "";
    view.form = null;
    view.error = "";
    providersRender();
  } else if (action === "activate") providersActivate();
  else if (action === "rollback") providersRollback();
  else if (action === "test") providersTest(id);
  else if (action === "delete") providersDelete(id);
}
function providersChange(ev) {
  const target = ev.target;
  if (!target || target.id !== "prov-active-service") return;
  const service = providersFindService(target.value);
  const modelEl = $("#prov-active-model");
  if (modelEl && service) {
    modelEl.value = service.model || "";
    const datalist = $("#prov-models-all");
    if (datalist) {
      datalist.innerHTML = (service.models || [service.model]).filter(Boolean).map((model) =>
        '<option value="' + escHtml(model) + '"></option>').join("");
    }
  }
}
function initProviders() {
  const box = $("#providers");
  if (!box) return;
  box.addEventListener("click", providersClick);
  box.addEventListener("submit", providersSubmit);
  box.addEventListener("change", providersChange);
  if (typeof panelOnScreen !== "function" || panelOnScreen("providers")) loadProviders();
}

// --8<-- project-services:pure
// ---- Project services panel ---------------------------------------------
// One project -> services view read from the frozen contract:
//   GET  /api/projects/services
//   POST /api/projects/services/action
// The payload names a unit and never a command or an env value, and actions
// are the fixed start/stop/restart set below. Every action is asked twice:
// the inline confirm names the project, the service and the action, and
// Cancel (or Escape) closes it with no request at all. A pending action
// disables every control in the panel and keeps the rows on screen; a
// failure paints the server's own message next to the affected service
// without repainting (or wiping) the rest of the panel.
const PROJECT_SERVICES_API = "/api/projects/services";
const PROJECT_SERVICES_ACTION_API = "/api/projects/services/action";
const PROJECT_SERVICE_ACTIONS = ["start", "stop", "restart"];
const PROJECT_SERVICE_STATUS = ["active", "failed", "inactive", "unknown"];

function projectServicesSlug(project) {
  if (project == null) return "";
  if (typeof project === "string") return project;
  const slug = project.slug != null ? project.slug : project.project;
  return slug == null ? "" : String(slug);
}
function projectServicesProjects(data) {
  const raw = data && data.projects;
  if (Array.isArray(raw)) return raw;
  if (!raw || typeof raw !== "object") return [];
  return Object.keys(raw).map((slug) => {
    const entry = raw[slug];
    if (!entry || typeof entry !== "object") return { slug };
    return Object.assign({ slug }, entry);
  });
}
function projectServicesInstalled(service) {
  if (!service || typeof service !== "object") return false;
  const loadState = String(service.load_state || service.loadState || "").trim().toLowerCase();
  if (loadState === "not-found" || loadState === "not_found") return false;
  const detail = String(service.detail || "").toLowerCase();
  if (detail.indexOf("unit not found") >= 0) return false;
  return true;
}
function projectServicesInstalledServices(project) {
  const services = project && Array.isArray(project.services) ? project.services : [];
  return services.filter(projectServicesInstalled);
}
function projectServicesLabel(project) {
  if (!project || typeof project !== "object") return projectServicesSlug(project);
  return String(project.label || project.name || project.slug || project.project || "");
}
function projectServicesSite(project) {
  if (!project || typeof project !== "object") return "";
  return String(project.site || project.location || "");
}
function projectServicesControllable(project) {
  return !!(project && typeof project === "object" && project.controllable === true);
}
function projectServicesStatus(service) {
  const status = String((service && service.status) || "unknown").toLowerCase();
  return status || "unknown";
}
function projectServicesKey(project, service) {
  return projectServicesSlug(project) + "/" + String((service && service.id) || "");
}
function projectServicesPort(service) {
  if (!service || typeof service !== "object") return null;
  const raw = service.port;
  if (typeof raw === "number") {
    return Number.isInteger(raw) && raw >= 1 && raw <= 65535 ? raw : null;
  }
  if (typeof raw === "string" && /^\s*\d+\s*$/.test(raw)) {
    const port = Number(raw);
    return port >= 1 && port <= 65535 ? port : null;
  }
  return null;
}
function projectServicesError(data) {
  if (!data) return "request failed";
  if (typeof data === "string") return data;
  if (data.error) return String(data.error);
  if (data.message) return String(data.message);
  return "request failed";
}
function projectServicesCanAct(project, service) {
  if (!projectServicesControllable(project)) return false;
  if (service && (service.controllable === false || service.remote === true)) return false;
  return true;
}
function projectServicesPending(view) {
  return Object.keys((view && view.busy) || {}).some((key) => view.busy[key]);
}
function projectServicesRender() {
  const box = $("#project-services");
  if (!box) return;
  const view = state.projectServices;
  const data = view.data;
  box.classList.remove("empty");
  if (!data) {
    const message = view.loading ? "loading…"
      : (view.error ? "Project services unavailable: " + view.error : "loading…");
    box.innerHTML = '<div class="empty" role="status" aria-live="polite">' +
      escHtml(message) + "</div>";
    return;
  }
  const allProjects = projectServicesProjects(data);
  const pending = projectServicesPending(view);
  const refresh = $("#ps-refresh");
  if (refresh) refresh.disabled = pending;
  let html = "";
  if (view.error) {
    html += '<div class="ps-message bad" role="alert">' +
      escHtml(view.error) + "</div>";
  }
  if (!allProjects.length) {
    html += '<div class="empty">No projects configured.</div>';
    box.innerHTML = html;
    return;
  }
  const projects = [];
  allProjects.forEach((project) => {
    const services = projectServicesInstalledServices(project);
    if (services.length) projects.push({ project, services });
  });
  if (!projects.length) {
    html += '<div class="empty">No installed project services.</div>';
    box.innerHTML = html;
    return;
  }
  projects.forEach((entry) => {
    const project = entry.project;
    const slug = projectServicesSlug(project);
    const label = projectServicesLabel(project);
    const site = projectServicesSite(project);
    const controllable = projectServicesControllable(project);
    const services = entry.services;
    html += '<div class="ps-project" data-project="' + escHtml(slug) + '">' +
      '<div class="ps-project-head">' +
        '<span class="ps-project-name">' + escHtml(label) + "</span>" +
        (site ? '<span class="ps-meta">' + escHtml(site) + "</span>" : "") +
        (!controllable
          ? '<span class="ps-pill remote">remote · unavailable</span>' : "") +
      "</div>";
    const result = view.results[slug];
    if (result) {
      html += '<div class="ps-message ' + (result.ok ? "ok" : "bad") +
        '" role="status" aria-live="polite">' + escHtml(result.message) + "</div>";
    }
    html += '<div class="ps-list">';
    services.forEach((service) => {
      const key = projectServicesKey(project, service);
      const status = projectServicesStatus(service);
      const statusClass = PROJECT_SERVICE_STATUS.indexOf(status) >= 0
        ? status : "unknown";
      const canAct = projectServicesCanAct(project, service);
      const serviceId = String(service.id || "");
      const port = projectServicesPort(service);
      html += '<div class="ps-service" data-service="' + escHtml(key) + '">' +
        '<span class="ps-service-label">' + escHtml(service.label || service.id || "service") +
          "</span>" +
        '<span class="ps-service-unit">' + escHtml(service.unit || service.id || "") +
          "</span>" +
        (port != null
          ? '<span class="ps-port" title="Listening port ' + port + '">' +
              '<span aria-hidden="true">:</span>' +
              '<span class="ps-sr-only">port </span>' + port + "</span>"
          : "") +
        '<span class="ps-pill ' + statusClass + '">' + escHtml(status) + "</span>" +
        (service.detail
          ? '<span class="ps-service-detail">' + escHtml(service.detail) + "</span>" : "");
      html += '<div class="ps-actions" role="group" aria-label="Service controls">';
      PROJECT_SERVICE_ACTIONS.forEach((action) => {
        html += '<button type="button" data-ps-action="' + action + '"' +
          ' data-project="' + escHtml(slug) + '" data-service-id="' +
          escHtml(serviceId) + '" data-unit="' +
          escHtml(service.unit || service.id || "") + '" data-label="' +
          escHtml(service.label || service.unit || service.id || "") + '"' +
          ' data-key="' + escHtml(key) + '"' +
          (canAct && !pending ? "" : " disabled") +
          ' title="' + escHtml(action + " " + (service.label || service.unit || "")) +
          '">' + escHtml(action[0].toUpperCase() + action.slice(1)) + "</button>";
      });
      html += "</div>";
      const error = view.actionError[key];
      if (error) {
        html += '<div class="ps-error" role="alert">' + escHtml(error) + "</div>";
      }
      const confirm = view.confirm[key];
      if (confirm) {
        html += '<div class="ps-confirm" role="group" aria-label="Confirm action"' +
          ' data-project="' + escHtml(slug) + '" data-unit="' +
          escHtml(service.unit || service.id || "") + '">' +
          '<span class="ps-confirm-text" role="status">' +
            escHtml("Confirm " + confirm.action + " for " + label + " · " +
                    (service.label || service.unit || service.id || "") + "?") +
          "</span>" +
          '<button type="button" class="ps-confirm-go" data-ps-confirm="yes"' +
            (pending ? " disabled" : "") + ">Confirm " +
            escHtml(confirm.action) + "</button>" +
          '<button type="button" class="ghost" data-ps-confirm="no"' +
            (pending ? " disabled" : "") + ">Cancel</button>" +
          "</div>";
      }
      html += "</div>";
    });
    html += "</div></div>";
  });
  box.innerHTML = html;
}
async function loadProjectServices(opts) {
  const view = state.projectServices;
  if (view.loading) return;
  view.loading = true;
  if (!view.data) projectServicesRender();
  try {
    const data = await api(PROJECT_SERVICES_API);
    view.data = data;
    view.error = "";
    view.loading = false;
    projectServicesRender();
  } catch (err) {
    view.loading = false;
    view.error = String((err && err.message) || err || "request failed");
    projectServicesRender();
  }
}
async function projectServicesSubmit(entry) {
  const view = state.projectServices;
  const key = entry.key;
  if (view.busy[key]) return;
  view.busy[key] = true;
  view.actionError[key] = "";
  view.confirm[key] = null;
  projectServicesRender();
  try {
    const result = await post(PROJECT_SERVICES_ACTION_API, {
      project: entry.project, service: entry.service || undefined,
      unit: entry.unit, action: entry.action, confirm: true,
    });
    view.busy[key] = false;
    delete view.actionError[key];
    const status = result && result.status != null
      ? String(typeof result.status === "object"
          ? (result.status.status || "") : result.status)
      : "";
    const message = (result && result.message) ? String(result.message)
      : entry.action + " ok for " + entry.label +
        (status ? " · now " + status : "");
    view.results[entry.project] = { ok: true, message };
    await loadProjectServices();
    const latest = projectServicesProjects(view.data)
      .filter((p) => projectServicesSlug(p) === entry.project)[0];
    const match = latest && (latest.services || [])
      .filter((s) => (entry.service ? s.id === entry.service : false) ||
                      (s.unit || s.id) === entry.unit)[0];
    if (match && match.status) {
      view.results[entry.project] = { ok: true,
        message: message + " · now " + projectServicesStatus(match) };
    }
    projectServicesRender();
  } catch (err) {
    view.busy[key] = false;
    view.actionError[key] = String((err && err.message) || err || "action failed");
    projectServicesRender();
  }
}
function projectServicesClick(ev) {
  const target = ev.target;
  if (!target || !target.closest) return;
  const confirmButton = target.closest("[data-ps-confirm]");
  const view = state.projectServices;
  if (confirmButton) {
    const rowEl = confirmButton.closest("[data-service]");
    const key = rowEl ? rowEl.getAttribute("data-service") : "";
    const confirmation = key ? view.confirm[key] : null;
    if (!confirmation) return;
    if (confirmButton.getAttribute("data-ps-confirm") === "no") {
      view.confirm[key] = null;
      projectServicesRender();
      return;
    }
    if (projectServicesPending(view)) return;
    projectServicesSubmit(confirmation);
    return;
  }
  const button = target.closest("[data-ps-action]");
  if (!button) return;
  const key = button.getAttribute("data-key") || "";
  const project = button.getAttribute("data-project") || "";
  const unit = button.getAttribute("data-unit") || "";
  const service = button.getAttribute("data-service-id") || "";
  const action = button.getAttribute("data-ps-action") || "";
  if (!key || !project || (!unit && !service)) return;
  if (PROJECT_SERVICE_ACTIONS.indexOf(action) < 0) return;
  if (button.disabled || projectServicesPending(view)) return;
  view.confirm = {};
  view.actionError[key] = "";
  view.confirm[key] = { key, project, service, unit, action,
                        label: button.getAttribute("data-label") || unit };
  projectServicesRender();
}
function projectServicesKeydown(ev) {
  if (ev.key !== "Escape") return;
  const view = state.projectServices;
  const keys = Object.keys(view.confirm || {}).filter((k) => view.confirm[k]);
  if (!keys.length) return;
  keys.forEach((k) => { view.confirm[k] = null; });
  projectServicesRender();
}
function initProjectServices() {
  const box = $("#project-services");
  if (!box) return;
  box.addEventListener("click", projectServicesClick);
  if (typeof document !== "undefined" && document.addEventListener) {
    document.addEventListener("keydown", projectServicesKeydown);
  }
  const refresh = $("#ps-refresh");
  if (refresh) {
    refresh.addEventListener("click", () => loadProjectServices({ force: true }));
  }
  box.addEventListener("focusin", () => {
    const view = state.projectServices;
    if (!view.data && !view.loading) loadProjectServices();
  });
  if (typeof panelOnScreen !== "function" || panelOnScreen("project-services")) {
    loadProjectServices();
  }
}
// --8<-- end project-services:pure

