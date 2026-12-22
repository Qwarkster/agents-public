# Terminal agents TUI — design (T1)

Status: design + read-only adapter (T1) and read-only curses app (T2,
`agent/implementer/tui-app`). Owner: implementer.

A terminal alternate to the web panel: one Python stdlib process, no new
dependency, no new `agentsctl` verb, no endpoint, no control-plane edit.
It renders existing read-only JSON surfaces:

| Surface | Source |
| --- | --- |
| CLI | `python3 -m agentsctl.cli … --json` — `status`, `ls`, `waits`, `report status`, `runs`, `metrics --format json`, `backlog` |
| Web | `GET http://127.0.0.1:8787/api/{queue,backlog,metrics,health}` (read-only) |

The adapter is `system/agentsctl/tui_data.py`; tests are
`system/tests/test_tui_data.py`.

## 1. Scope (read-only MVP)

Allowed: read the JSON surfaces above, render, scroll, switch panels, show a
help overlay, persist layout (a local config file), refresh.

Not in this MVP: `send`, `answer`, `dismiss`, `ack`, `retry`, `cancel`,
`ungate`, `defer`, `backlog set-status/add`, any `POST`/`PATCH`, any DB
write, any `agentsctl` edit. Writes are a separate follow-up with an explicit
confirmation prompt; the TUI never lists a write key today.

## 2. Panels (minimum set)

| Panel | Primary source | Fallback | Shows |
| --- | --- | --- | --- |
| **Queue** | web `/api/queue?limit=50` | `status --json --no-prs` | per agent: state, queued/running/needs_input/user_review/dead counts and up to 50 queued items (id, type, project, subject, deferred until) |
| **Agents** | `status --json --no-prs` | — | agent, role, state, queue counters (`status.agent_message_counts`) |
| **Runs** | `runs --json --limit 50` | — | run id, agent, status, exit, stop cause, error class, one-line error, started |
| **Status** | `status --json --no-prs` + `metrics --format json` | — | message counts, today's tokens, location window, deviations, schedule count; metrics: runs completed/failed, failures by class, tokens in/out, est. USD, 7d window |
| **Backlog** | `backlog --json` | — | counts (`ready`, `pending`, `in_progress`, `gated`, `blocked`, `done`, `dropped`), `next_ready`, item rows (id, area, size, state, item) |

Extras if cheap: `waits --json --no-prs` (queue/PR/loopback counters) and
web `/api/health` (build + stale chip in the header). Both are optional
sources; their state never fails a panel that has its primary source.

Panel names are stable ids (lowercase): `queue`, `agents`, `runs`, `status`,
`backlog`.

## 3. 80×24 wireframe (default layout)

```
┌─────────────────────────────── status/header ────────────────────────────────┐
│ agentsctl tui   home  build 0ca9aea   web: ok   refreshed 01:20:24         │ 2
├──────────────────────────┬───────────────────────────────────────────────────┤
│>[1] Queue                │  pm  Project lead        running                  │
│ [2] Agents               │   Q 2  R 1  N 0  U 0  D 0                         │
│ [3] Runs                 │ >msg_1797…  task  delve   deliver x               │
│ [4] Status               │  msg_1797…  task  -       review y                │
│ [5] Backlog              │  ops  Org infrastructure engineer                 │
│                          │   Q 1  R 0  N 0  U 0  D 0                         │
│                          │  msg_1797…  task  -       provider                │
│                          │  main  Chief of Staff      idle                   │
│                          │   Q 1  R 0  N 0  U 0  D 0                         │
│                          │  …                                                │
│                          │                                                   │
│                          │                                                   │
│                          │                                                   │
│                          │                                                   │
│                          │                                                   │
│                          │                                                   │
│                          │                                                   │
│                          │                                                   │
├──────────────────────────┴───────────────────────────────────────────────────┤
│ panel Queue  source web  state ok  12 agents  14 items                    │ 23
│ ? help  r refresh  / filter  q quit  Tab panel                            │ 24
└──────────────────────────────────────────────────────────────────────────────┘
```

Columns: line 1 title bar; lines 2..21 content; line 22 status bar; line 23
key hints; line 24 edge. With the default layout at 80×24 the left panel is
24 cols and the right panel is 56 cols; the panel border is a single box.
On wider terminals the left column stays 24 cols and the right column grows.

### Resize behavior

- On `KEY_RESIZE` the app re-reads `getmaxyx(stdscr)`, redraws, keeps the
  active panel, the scroll offset clamped to the new content height, and the
  filter text.
- Minimum size is **60×16**. Below that the app draws one centered line
  `terminal too small: 80x24 needed (have WxH)` and ignores keys except
  `q`, `?` and `KEY_RESIZE`.
- Panel geometry is recomputed from the current size, not cached: a stored
  width is clamped to `20 <= w <= cols - 20`, and a stored height/column is
  clamped to the screen. No layout file is rewritten on resize.
- Below 80 cols the item subject is truncated with `…`; below 72 cols the
  right panel stacks under the left one. Nothing wraps mid-word.

## 4. Keymap (keyboard-first)

| Key | Action |
| --- | --- |
| `1` `2` `3` `4` `5` | focus panel Queue / Agents / Runs / Status / Backlog |
| `Tab` / `Shift-Tab` | next / previous visible panel |
| `j` / `k` or `↓` / `↑` | next / previous row |
| `PgDn` / `PgUp`, `Space` / `b` | page down / up |
| `g` / `G` | first / last row |
| `Enter` | expand/collapse the selected row (agent queue items, backlog notes) |
| `/` | filter the active panel (substring on id/subject/agent); `Esc` clears |
| `n` / `N` | next / previous filter match |
| `x` | hide the active panel (persists; Queue/Agents/Runs/Status/Backlog) |
| `o` | show the hidden panel picker (`↑/↓`, `Enter` shows; `Esc` cancels) |
| `K` / `J` | move the active panel up / down in the panel order |
| `[` / `]` | move the active panel left / right in its column |
| `w` | cycle column width (`24`, `32`, `40`, `half`) |
| `r` | refresh all visible panels now |
| `?` | toggle the help overlay |
| `q` | quit (never writes anything) |

Every action is read-only except `x`, `o`, `K`, `J`, `[`, `]`, `w` which
write only the local layout file (§5). `Q` (uppercase) is reserved: quit
confirmation is the only place it would ever be used, and a write action is
not in this MVP.

### Help overlay (`?`)

Centered box `?` toggles; `Esc`, `?` or `q` closes it (it never quits the
app). Content is two columns, fits 80×24:

```
                agentsctl tui — help
  1-5  focus panel        Tab/Shift-Tab  next/prev panel
  j/k  move row           PgDn/PgUp      page
  g/G  first/last         Enter          expand/collapse
  /    filter             Esc            clear filter
  x    hide panel         o              show hidden panel
  K/J  move panel         [ ]            move column
  w    column width       r              refresh
  ?    close help         q              quit
  Read-only: no send, answer, dismiss, ack, retry or cancel.
  Layout: ~/.config/agents/tui-layout.json (XDG_CONFIG_HOME/agents/…)
```

## 5. Layout config

Path resolution (first match wins, no file is created unless the user
saves a change):

1. `$AGENTS_TUI_LAYOUT` (explicit file)
2. `$XDG_CONFIG_HOME/agents/tui-layout.json`
3. `~/.config/agents/tui-layout.json` (existing agents host config dir)

Format: JSON object, version 1.

```json
{
  "version": 1,
  "columns": 2,
  "panels": [
    { "id": "queue",  "visible": true, "order": 1, "column": 1, "width": 24 },
    { "id": "agents", "visible": true, "order": 2, "column": 1, "width": 24 },
    { "id": "runs",   "visible": true, "order": 3, "column": 2, "width": 0 },
    { "id": "status", "visible": true, "order": 4, "column": 2, "width": 0 },
    { "id": "backlog","visible": true, "order": 5, "column": 2, "width": 0 }
  ]
}
```

- `id` must be one of the five panel ids. Unknown ids are dropped.
- `visible` toggles show/hide (`x` hides, `o` shows).
- `order` is the global row order (`K`/`J` swap). Duplicates are resolved
  by stable sort on `(order, id)`.
- `column` is `1` (left) or `2` (right); `[`/`]` move between them.
- `width` is a column width in cells; `0` means auto (grow).
- `columns` is `1` or `2`.

Default layout when the file is missing, unreadable, not JSON, has an
unknown `version`, or fails any check above: the five panels all visible in
the order `queue, agents, runs, status, backlog`, two columns as in §3.
A corrupt file is **never rewritten** on read; the next explicit key that
changes the layout writes a fresh valid v1 file atomically (temp file +
rename) and keeps the corrupt copy as `tui-layout.json.bak`.

## 6. Empty / error states

The adapter returns a named state per panel; the TUI renders it instead of
raising:

| State | Meaning | Render |
| --- | --- | --- |
| `ok` | data parsed | the rows |
| `empty` | surface answered, nothing to show | `(empty) — <detail>` in the panel body; not counted as degraded |
| `cli_unavailable` | `python3 -m agentsctl.cli` missing, non-zero exit, or timed out | `cli unavailable — <last stderr line>`; panel keeps last good data if any, header shows `cli: down` |
| `web_unavailable` | `127.0.0.1:8787` refused or timed out | Queue falls back to `status --json --no-prs` (`source: cli-status`); header shows `web: down` |
| `malformed_json` | body is not JSON or the wrong shape (missing id, wrong type) | `malformed json — <first 80 chars of detail>`; Queue falls back to CLI once, then reports the web error |

Rules:

- A transport exception never escapes the adapter; it becomes
  `cli_unavailable` or `web_unavailable` with the exception name.
- Header line 2 always shows `web: ok|down|unknown`, `cli: ok|down|unknown`
  and the refresh time; degraded panels are counted in line 23.
- A panel that is `empty` draws its body normally and is not an error.
- If every surface is down the app stays usable: focus, help, layout and
  quit all still work; `r` retries.
- Refresh is synchronous per panel with a 20 s CLI timeout and a 5 s web
  timeout; the app never blocks on a dead surface longer than that and
  never launches a background process.

## 7. Adapter contract (`system/agentsctl/tui_data.py`)

- stdlib only: `json`, `subprocess`, `urllib.request`, `dataclasses`.
- `collect(home=..., web_base=..., cli_runner=..., web_fetcher=...) -> Snapshot`
  never raises; `Snapshot.panels` has the five panel ids above.
- `Surface(state, detail, data)`; `state` is one of the six states in §6.
- CLI invocation is always `[sys.executable, "-m", "agentsctl.cli", (--home H,)
  <existing verb> …, --json]`; `metrics` is called as
  `metrics --format json` (it already prints JSON, and a trailing `--json` is
  rejected by argparse). Only these four read-only calls exist:
  `status --no-prs`, `runs --limit 50`, `metrics --format json`, `backlog`.
- Web calls are `GET` only against `127.0.0.1:8787`; loopback is added to
  `NO_PROXY` for the web transport because the sandbox routes `HTTP_PROXY`
  through a proxy that refuses loopback.
- No file is opened for writing and no subprocess other than the listed
  read-only verbs is started (`test_tui_data.py` guards both).

## 8. T2 entry point (documented, no CLI verb)

The curses app lives at `system/agentsctl/tui.py` and is run without an
`agentsctl` verb:

```
./agentsctl-tui                 # or: PYTHONPATH=system python3 -m agentsctl.tui
```

`agentsctl tui` remains an ops/main decision; T2 does not add it and does not
edit `system/agentsctl/cli.py`.

Headless verification (no TTY, no browser):

```
python3 -m unittest system.tests.test_tui -v    # app/layout/keymap/error-state tests
python3 system/tests/tui_smoke.py               # headless 80x24/resize/help/layout smoke
python3 system/tests/tui_harness.py --keys "?,j,Tab,q" --size 80x24
```

`TuiApp` in `system/agentsctl/tui.py` is the curses-independent state machine;
`system/tests/tui_harness.py` drives it key by key and renders plain-text frames.
