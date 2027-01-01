# Track 4 switch decision packet: v2 router flags after the 2026-12-25 verdicts

Status: current, owner `main` (for the human host operator), author `generalist`,
2026-12-24. Docs-only: this page flips no flag and edits no code, `copilot.env`,
`system/config/org.json`, `system/config/schedules.json`, `rewrite.freeze` or SI
row. Command executability is covered by the read-only switch/rollback rehearsal,
ops task `msg_17981317289639a0bcf` (queued at 2026-12-24T18:13Z), not re-tested
here.

Summary: five default-off Track 4 v2 router flags can move to `on` only after
their 2026-12-25 host-day verdicts are green. Only a host operator may edit
`copilot.env` (switch runbook sec 2.4); an agent may queue the restart. Nothing
is retired, `rewrite.freeze` stays active, and no `org.json`, schedule or SI row
is touched.

## 1. Flags, gates and evidence

| Flag | Phase / PR | Current state (`copilot.env`) | Gating verdict (UTC) | Contract citation |
|---|---|---|---|---|
| `AGENTS_GUARD_ENGINE_V2` | Track 3 phase 2, PR #1574; `guard_router.py` | `shadow` at `copilot.env:37` | `sched_track4_soak_verify` 2026-12-25T09:17Z, window Tfix=2026-12-24T09:04:48Z..2026-12-25T09:04:48Z | `docs/behaviour-contract.md:200-285` (sec 3 guard rules/hooks), `:948-952` (guard engine v2 caps) |
| `AGENTS_PROMPT_BUILDER_V2` | Track 3 phase 3, PR #1576; `prompt_router.py` | `shadow` at `copilot.env:38` | same 2026-12-25T09:17Z soak verdict | `docs/behaviour-contract.md:411-428` (sec 5 prompt builder v2) |
| `AGENTS_RUNNER_STAGES_V2` | Track 3 phase 4, PR #1577; `runner_router.py` | `shadow` at `copilot.env:39` | same 2026-12-25T09:17Z soak verdict | `docs/behaviour-contract.md:429-444` (sec 5 runner stages v2) |
| `AGENTS_PANEL_STATIC_V2` | Track 3 phase 6 switch prep, PR #1588 `cd8c77a`; `panel_router.py` | absent, default `off` (no `copilot.env` line) | `sched_panel_static_soak_verify` 2026-12-25T01:30Z, host-day 2026-12-24T01:16:24Z..2026-12-25T01:16:24Z | `docs/behaviour-contract.md:848-895` (sec 13 split panel) |
| `AGENTS_METRICS_V2` | Track 3 phase 5, PR #1578 `ae4f102`; `metrics_router.py` | unset/off (no `copilot.env` line) | `sched_metrics_v2_soak_verify` 2026-12-25T11:15Z, window 2026-12-24T10:45:35Z..2026-12-25T10:45:35Z | `docs/behaviour-contract.md:645-681`, `:840-847` (CLI/metrics v2, sec 13 panel metrics) |

Verdict schedule specs are `system/config/schedules.json:92-136`; schedule
semantics are `docs/behaviour-contract.md:446-566` (sec 6). The phase 6
expansion close-out (`sched_expansion_week_verify`, 2026-12-31T03:30Z) is a
trial cap profile, not a retirement router, and is outside this decision
(`docs/rewrite-retirement-audit.md:54`).

## 2. Exact decision requested from the human

**Question:** if the 2026-12-25 verdicts are green, do you approve flipping the
three Track 3 shadow flags to `on` after the 09:17Z soak verdict and, separately
per verdict, `AGENTS_PANEL_STATIC_V2` and `AGENTS_METRICS_V2` to `on`, then
restarting the supervisor to start the seven-day `on` clock?

Only a host operator (not an agent run) may edit `copilot.env`
(`docs/rewrite-switch-runbook.md:43-45`, `org/WORKFLOWS.md:200-202`; guard rule
`docs/behaviour-contract.md:241-243`). The exact edit to `/home/user/projects/agents/copilot.env`
(host-local, `chmod 600`, never committed) is:

- Change lines 37-39 from `shadow` to `on`:
  ```text
  37 AGENTS_GUARD_ENGINE_V2=on
  38 AGENTS_PROMPT_BUILDER_V2=on
  39 AGENTS_RUNNER_STAGES_V2=on
  ```
- Optional, only if the 2026-12-25T01:30Z panel verdict is green: add after
  line 39 (switch runbook sec 3.1, `docs/rewrite-switch-runbook.md:49-50`):
  ```text
  AGENTS_PANEL_STATIC_V2=on
  ```
- Optional, only if the 2026-12-25T11:15Z metrics verdict is green: append
  (metrics runbook sec 3.1, `docs/rewrite-switch-metrics-v2-runbook.md:73-76`):
  ```text
  AGENTS_METRICS_V2=on
  ```

## 3. Flip, smoke-check and rollback commands

Cited from the runbooks; no command here was executed by this slice.

1. **Restart request/pending** after the operator edit (switch runbook sec 3.2,
   `docs/rewrite-switch-runbook.md:51-58`; `README.md:168-170`):
   ```bash
   ./agentsctl restart request --reason "Track 4 flags on" --by ops
   ./agentsctl restart pending
   ```
   A host operator may run `./agentsctl restart` outside a run or
   `systemctl --user restart agentsctl.service agentsctl-web.service`. Confirm
   a new `supervisor started: pid=..., build=<sha>` in
   `runtime/logs/supervisor.log` and `./agentsctl restart status` exits 0.
2. **Live-env / unit check** (switch runbook sec 3.3,
   `docs/rewrite-switch-runbook.md:60-70`):
   ```bash
   grep -nE '^AGENTS_(GUARD_ENGINE_V2|PROMPT_BUILDER_V2|RUNNER_STAGES_V2|PANEL_STATIC_V2|METRICS_V2)=' copilot.env
   for u in agentsctl.service agentsctl-web.service; do
     pid=$(systemctl --user show -p MainPID --value "$u")
     echo "== $u $pid"
     tr '\0' '\n' < "/proc/$pid/environ" | grep -E '^AGENTS_(GUARD_ENGINE_V2|PROMPT_BUILDER_V2|RUNNER_STAGES_V2|PANEL_STATIC_V2|METRICS_V2)='
   done
   ```
3. **Per-flag behaviour checks** (switch runbook sec 3.3,
   `docs/rewrite-switch-runbook.md:71-77`; metrics runbook sec 3.3-3.5,
   `docs/rewrite-switch-metrics-v2-runbook.md:87-108`):
   - Guard: live env `on`; `guard_engine_v2.jsonl` unchanged after tool calls;
     `python3 -m unittest system.tests.test_guard_engine_v2 -v`.
   - Prompt: live env `on`; `prompt_builder_v2.jsonl` unchanged after the next
     run; `python3 -m unittest system.tests.test_prompt_builder_v2 -v`.
   - Runner: live env `on`; `runner_stages_v2.jsonl` unchanged after the next
     run; `python3 -m unittest system.tests.test_runner_stages_v2 -v`.
   - Panel: live env `on`; `curl -fsS http://127.0.0.1:8787/ | grep -q '/static/panel/panel-core.js'`;
     `/static/panel/panel-core.js` returns `200`.
   - Metrics: live env `on`; `./agentsctl metrics --format json > /dev/null`,
     `curl -fsS http://127.0.0.1:8787/api/metrics > /dev/null`,
     `curl -fsS http://127.0.0.1:8787/metrics | head -3`; `test_metrics_v2`.
4. **Rollback** (switch runbook sec 4, `docs/rewrite-switch-runbook.md:83-95`;
   metrics runbook sec 4, `docs/rewrite-switch-metrics-v2-runbook.md:110-125`):
   set lines 37-39 back to `shadow`, remove or set `off` the
   `AGENTS_PANEL_STATIC_V2` line, set `AGENTS_METRICS_V2` to `off`/`shadow`/remove,
   then run the same restart. Verify live env shows `shadow`/`off`, the three
   shadow logs resume, the panel serves the legacy shell, and metrics returns
   the legacy payload. On-mode failures already fall back to legacy; no code
   revert or flag removal is needed.
5. **Record the start** (switch runbook sec 3.4,
   `docs/rewrite-switch-runbook.md:78-81`; seven-day clock sec 5 `:99-101`):
   flip timestamp per flag, new
   pid/build and verification output; the seven-day clock starts when the
   restarted process is observed with the flag live, not when the file is
   edited.

## 4. Explicit non-requests

- No retirement deletion and no flag removal: earliest 2027-01-01 only after a
  full week `on` with green differential and host-day shadow done, in a separate
  retirement PR (`docs/rewrite-retirement-audit.md:99-116`,
  `docs/rewrite-module-map.md:41-43`).
- No `rewrite.freeze` lift: it stays `active=true; mode=rewrite-slices;
  resume=Track 4` (`docs/rewrite-si-loop-readiness-audit.md:18-93`).
- No `system/config/org.json`, `schedules.json` or SI-row edits; no flag key in
  `org.json`; no code changes; no `AGENTS_EXPANSION_PROFILE` change.
- No agent edits `copilot.env` or restarts the supervisor; only a host operator
  edits and restarts (or an agent queues the restart).

## 5. Dated evidence snapshot and verdict results

Verdict-results snapshot at 2026-12-25T11:53Z, `origin/main` `a8b41ec`;
supervisor pid `2372072`, build `a8b41ec` (`runtime/process.json`). Window rows
below are the verdict windows from the three accepted ops reports (full host-day
windows; 0 `error` rows, no `differences` or `changed_blocks`):

| Stage | Log | Window rows | First / last in window | Total rows (11:53Z) |
|---|---|---|---|---|
| Guard v2 (Tfix window) | `runtime/usage/shadow/guard_engine_v2.jsonl` | 9,327 / 9,326 matched (1 `matched=false`, waived) | 09:05:23Z / 09:04:36Z | 13,817 |
| Prompt builder v2 (Tfix window) | `runtime/usage/shadow/prompt_builder_v2.jsonl` | 252 / 252 | 09:04:57Z / 08:57:39Z | 375 |
| Runner stages v2 (Tfix window) | `runtime/usage/shadow/runner_stages_v2.jsonl` | 2,888 / 2,888 | 09:04:52Z / 09:01:06Z | 4,297 |
| Panel static v2 canary | `runtime/usage/shadow/panel_static_v2.jsonl` | 112 / 112 (host-day 96 / 96 through 01:16:24Z) | 01:16:24Z / 05:01:37Z | 140 |
| Metrics v2 canary | `runtime/usage/shadow/metrics_v2.jsonl` | 97 / 97 in-window slots (99 / 99 rows through 11:15Z) | 10:45:35Z / 10:45:26Z | 102 |

State hashes at the same snapshot (prefixes): `copilot.env`
`259269dd9770f4f0e3c3f854c88b731136337ce4abcaa65156f2a49e02519694`,
`system/config/org.json`
`b08ee453b20f9ea05613079e5bb4aac68efa82d54b658660f0c5f962901311c0`, `system/config/schedules.json`
`e2e9eed9ddc0`; `rewrite.freeze` `active=true`. The `org.json` prefix
`b08ee453` differs from the schedule literal `6c5d01c7`: explained by merged PR
#1617 (`58bbb5e`, raspberry project) per main ruling
`msg_17981846314388dad01`, not a FAIL. Tests were not rerun (docs-only slice).

| Verdict | Fires (UTC) | Result | Gates |
|---|---|---|---|
| `sched_panel_static_soak_verify` | 2026-12-25T01:30Z | PASS: 112/112 matched, host-day 96/96, 0 errors, `flag=off`; report `msg_1798175178341e5af89` | `AGENTS_PANEL_STATIC_V2` only |
| `sched_track4_soak_verify` | 2026-12-25T09:17Z | Effective PASS for guard/prompt/runner: guard 9,327 rows / 9,326 matched / 1 `matched=false` at 00:13:15Z (bash `deny_outbound_secrets` vs `guard_routed`) waived by main ruling `msg_17981846314388dad01`; prompt 252/252; runner 2,888/2,888; 0 errors. Literal rule FAIL on the waived row, not a flip blocker per that ruling; report `msg_179819203033555d907` | guard, prompt, runner flags |
| `sched_metrics_v2_soak_verify` | 2026-12-25T11:15Z | PASS: 99/99 matched, 97/97 in-window slots, 0 errors; report `msg_17981976185092f7408` | `AGENTS_METRICS_V2` only |

## Limits and follow-ups

- This packet covers the five Track 4 router flags only. It does not replace the
  read-only switch/rollback rehearsal queued to `ops`
  (`msg_17981317289639a0bcf`), and it changes no code, env, config, schedule,
  freeze or SI row.
- Follow-up: the three verdict reports are in (`msg_1798175178341e5af89`,
  `msg_179819203033555d907`, `msg_17981976185092f7408`) and their results are
  filled in above; `main` sends this packet with the decision question to the
  human; after approval, `ops` executes the host-operator flip and records the
  flip timestamps; `reviewer` audits the seven-day parity before any retirement
  PR.
