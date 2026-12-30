# Retirement audit: router flags and old modules (Track 4 deliverable 2)

Status: Track 4 (switch and retire) deliverable 2, owner `ops`, refreshed
2026-12-25 at origin/main `e123a64`; `copilot.env` sha baseline reconciled
2026-12-26 for the operator CLI-bin edit (sec 5).
Inputs: `docs/rewrite-module-map.md`, audit Tables 8 and 9
(`agents/main/notes/rewrite-audit/out/agents-system-rewrite-audit-2026-12-21.md:183-213`)
and `docs/behaviour-contract.md` sections 3, 5, 6, 8, 12, 13 and 14. Line counts
are at HEAD `e123a64` (2026-12-25); the module map counted at `b9ddbcd`.

Summary: no old module is eligible for deletion until its replacement flag
has been `on` for a full week; no router flag has been removed. All five
Track 4 v2 flags are live `on` after the 2026-12-25 switch: `copilot.env:37-41`
flipped at 2026-12-25T12:53:32Z (mode 600, sha256 `33e053a5...` on the 1.0.120
CLI-bin base; backup `~/.cache/ops-track4-flip-20261225/env.bak`). The host
operator redirected only `AGENTS_COPILOT_BIN` at `copilot.env:31` from 1.0.120
to 1.0.129 at 2026-12-26T02:46:54Z (sha256 now `044b4d58...`; all five v2
flags still `on`, expansion line still at `:43`; sec 5), and the restarted
processes were observed live at 2026-12-25T13:04:05Z (supervisor pid 2461058, build `e123a64`,
`runtime/process.json` / `runtime/logs/supervisor.log:307039`) and
2026-12-25T13:04:03Z (web pid 2461061, build `e123a64`, `runtime/web.json`).
The seven-day clock starts at the observed live starts, not the file edit:
guard/prompt/runner/metrics earliest retirement 2027-01-01T13:04:05Z, panel
static earliest 2027-01-01T13:04:03Z. Gate verdicts before the flip: panel
static PASS 112/112 (host-day 96/96, flag off, `msg_1798175178341e5af89`);
Track 4 soak effective PASS for guard/prompt/runner
(`msg_179819203033555d907`; guard 9,327 rows / 9,326 matched / 1 waived
`matched=false` at 2026-12-25T00:13:15Z per ruling `msg_17981846314388dad01`,
prompt 252/252, runner 2,888/2,888, 0 errors; literal rule FAIL on the
waived row only); metrics v2 PASS 99/99 (97/97 in-window slots, 0 errors,
`msg_17981976185092f7408`); PR #1633 MERGED 2026-12-25T12:08:41Z and human
approval `msg_1798137280954b67409`. Post-restart live proof: metrics canary
row 2026-12-25T13:15:25Z `flag=on` matched and panel canary row
2026-12-25T13:16:25Z `flag=on` matched; the three shadow logs stopped at
13:03:34Z / 12:47:38Z / 13:03:55Z (`on` stops shadow writes). The sandbox
hides host `/proc/<pid>/environ` and the systemd user bus and `./agentsctl
restart status` exits 3 `unknown_due_to_sandbox`, so live-env proof is
`runtime/process.json`, `runtime/web.json`, the supervisor log and the
`flag=on` canary rows, not `/proc`. The phase 6 expansion window ends 2026-12-31T03:15Z;
`sched_expansion_week_verify` closes it 2026-12-31T03:30Z (SI re-enable
dependency); rows 7-10 have no replacement flag. Docs-only: no code, flag, `org.json`, schedule, `rewrite.freeze` or SI row changed.

## 1. Router flags audit

| Flag | Phase / PR | State on main | Replacement and switch | Differential / shadow state | Old files (lines) | Eligible date | Deferred reason |
|---|---|---|---|---|---|---|---|
| none | Track 3 phase 1, PR #1570 merged 2026-12-23 | typed loader and schedule store in use; no router flag | `schedule_store.py` (244) is loaded by `config.py`; inline `schedules` remains the legacy fallback (`docs/behaviour-contract.md:329-336`) | shipped/host config and schedule tests pass; no flag to shadow | `config.py` (2,314), `scheduler.py` (637), `freeze.py` (158), `backlog.py` (1,018) | not eligible: no retirement flag | phase 1 moved the store directly and kept the inline fallback, so these old files are still live reads, not a flag-routed replacement |
| `AGENTS_GUARD_ENGINE_V2` | Track 3 phase 2, PR #1574 merged 2026-12-23T13:17:37Z | default `off` (`off`/`shadow`/`on`); `guard_router.py` (109); switched `on` 2026-12-25T12:53:32Z, live 13:04:05Z | `guard_rules.py` (2,640) v2 engine through `guard_router.py`; `guard-tool.py` routes at `:2360-2386` | guard differential on refreshed corpus manifest `fa4d7d63...` (guard 45,230 / prompt 2,051 / result 1,639, window 2026-12-17T06:12Z..2026-12-24T06:14Z) compared=45,230 differences=0; host-day soak Tfix=2026-12-24T09:04:48Z..2026-12-25T09:04:48Z (PR #1603; pre-baseline 03:54:44Z..Tfix excluded): `runtime/usage/shadow/guard_engine_v2.jsonl` 9,327 rows / 9,326 `matched=true` / 1 `matched=false` at 2026-12-25T00:13:15Z (bash `deny_outbound_secrets` vs `guard_routed`) waived by main ruling `msg_17981846314388dad01`, 0 errors; `sched_track4_soak_verify` 2026-12-25T09:17Z effective PASS `msg_179819203033555d907` (literal rule FAIL on the waived row); shadow log stopped 13:03:34Z (14,066 rows) | `guard-tool.py` (2,409); host glue for approval writes, pending approvals and one-shot consumption also lives there | earliest 2027-01-01T13:04:05Z (live + 7x24h), if the week `on` stays green | flag `on` only since 2026-12-25T13:04:05Z; the old guard still supplies hook/approval side effects; retirement PR separate |
| `AGENTS_PROMPT_BUILDER_V2` | Track 3 phase 3, PR #1576 merged 2026-12-23T13:58:11Z | default `off` (`off`/`shadow`/`on`); `prompt_router.py` (145); switched `on` 2026-12-25T12:53:32Z, live 13:04:05Z | `prompt_builder_v2.py` (268) through `prompt_router.py`; wired in `prompts.py:3600-3660` | corpus shadow on `runtime/corpus/prompt.jsonl` (2,051 cases in refreshed manifest `fa4d7d63...`): 1,903 of 1,903 composed cases byte-identical, 0 truncated/errors (`docs/behaviour-contract.md:333-346`); host-day soak Tfix window: `runtime/usage/shadow/prompt_builder_v2.jsonl` 252/252 `matched=true`, 0 errors; verdict 2026-12-25T09:17Z effective PASS `msg_179819203033555d907`; shadow log stopped 12:47:38Z (382 rows) | `prompts.py` (3,778) | earliest 2027-01-01T13:04:05Z (live + 7x24h), if the week `on` stays green | flag `on` only since 2026-12-25T13:04:05Z; `prompts.py` stays live until the retirement PR |
| `AGENTS_RUNNER_STAGES_V2` | Track 3 phase 4, PR #1577 merged 2026-12-23T15:59:16Z | default `off` (`off`/`shadow`/`on`); `runner_router.py` (320); switched `on` 2026-12-25T12:53:32Z, live 13:04:05Z | `runner_stages_v2.py` (378) through `runner_router.py`; `runner.py` calls the router at six stage points | per-stage and router tests green; host-day soak Tfix window: `runtime/usage/shadow/runner_stages_v2.jsonl` 2,888/2,888 `matched=true`, 0 errors; verdict 2026-12-25T09:17Z effective PASS `msg_179819203033555d907`; shadow log stopped 13:03:55Z (4,386 rows) | `runner.py` (8,598), `runner_stages_legacy.py` (301), plus `context_budget.py` (2,207), `result_guard.py` (663), `stop_policy.py` (418) not replaced | earliest 2027-01-01T13:04:05Z (live + 7x24h), if the week `on` stays green | flag `on` only since 2026-12-25T13:04:05Z; only six stage decisions moved, so `runner.py` and the three sibling modules are still live orchestration |
| `AGENTS_EXPANSION_PROFILE` | Track 3 phase 6, PR #1579 merged 2026-12-23T18:15:21Z | trial profile flag, baseline by default; `expansion_profile.py` (341) | raises caps only (per-tool 20->100 KB, read/verb 4->16 KB, journal 3->6, memory values 2->4); no old module is replaced | live baseline week recorded; tracked live expansion window 2026-12-24T03:15Z..2026-12-31T03:15Z under `AGENTS_EXPANSION_PROFILE=track3-expansion-2026-12` (`docs/behaviour-contract.md` sec 14, `runtime/usage/shadow/expansion_profile.window.json`, `sched_expansion_week_verify` 2026-12-31T03:30Z); after row pending window end | read sites only in `context_budget.py`, `prompts.py`, `runner.py`, `cli.py`, `guard-tool.py`, `guard_rules.py` | no retirement date: trial flag, not a retire router; close-out dependency 2026-12-31T03:15Z, verify 03:30Z | not a replacement router and no old file belongs to it; keep until the live one-week expansion comparison is recorded and baseline caps restored |
| `AGENTS_METRICS_V2` | Track 3 phase 5, PR #1578 merged 2026-12-23T21:20:51Z (`ae4f102`) | default `off` (`off`/`shadow`/`on`); `metrics_router.py` (146), `metrics_v2.py` (849), `metrics_views.py` (183); switched `on` 2026-12-25T12:53:32Z, live 13:04:05Z | SQL temporary views (`metrics_views.py`) and `metrics_v2.snapshot` through `metrics_router.snapshot`; wired in `cli.py` and `web.py:886` (`/api/metrics`, `/metrics`) | `test_metrics_v2` and `test_concise_policy` green; live zero-LLM canary `sched_metrics_v2_shadow` (PR #1601 `53dca90`, every 15m home) logs keys-and-hashes-only rows to `runtime/usage/shadow/metrics_v2.jsonl`: in-window 97/97 `matched=true` `flag=off`, 0 `matched=false`, 0 errors, `changed_blocks` empty over `ts >= 2026-12-24T10:45:35Z` (108 rows at 13:15:25Z); `sched_metrics_v2_soak_verify` 2026-12-25T11:15Z PASS 99/99, 97/97 slots, 0 errors (`msg_17981976185092f7408`); post-flip canary row 2026-12-25T13:15:25Z `flag=on` `matched=true` | `cli.py` (12,124), `metrics.py` (5,709), `web.py` (2,276) | earliest 2027-01-01T13:04:05Z (live + 7x24h), if the week `on` stays green | flag `on` only since 2026-12-25T13:04:05Z; old CLI and metrics remain live/fallback until the retirement PR |

Guard flag modes and shadow paths are defined in `system/agentsctl/guard_router.py:1-18`,
`prompt_router.py:1-18` and `runner_router.py:1-20`; panel static v2 is `panel_router.py:24-26` (sec 2). A flag becomes eligible for
retirement only after its replacement flag has been `on` for one week with the
differential green and a host-day shadow done (`docs/rewrite-module-map.md:33-35`).

## 2. Old files audit

Current line counts at `e123a64`; every file named in
`docs/rewrite-module-map.md` is listed, plus the legacy extraction
`runner_stages_legacy.py` that now holds old runner branches.

| Boundary | Old file (lines) | Replacement / flag | Eligible date | Deferred reason |
|---|---|---|---|---|
| 1 typed config and schedules | `system/agentsctl/config.py` (2,314) | typed loader in place; no router flag | not eligible | loader is the live config path, not deleted code |
| 1 | `system/agentsctl/scheduler.py` (637) | `schedule_store.py` feeds it; no router flag | not eligible | scheduler still runs ticks for the store |
| 1 | `system/agentsctl/freeze.py` (158) | no replacement flag | not eligible | freeze state audit is live |
| 1 | `system/agentsctl/backlog.py` (1,018) | no replacement flag | not eligible | `org.json` audit is live |
| 2 guard | `system/hooks/guard-tool.py` (2,409) | `AGENTS_GUARD_ENGINE_V2` -> `guard_rules.py` | earliest 2027-01-01T13:04:05Z (live + 7x24h); flag on since 2026-12-25T13:04:05Z | flag on since 13:04:05Z only, host-day soak effective PASS (9,327 rows / 9,326 matched + 1 waived; verdict 09:17Z), no full week on; approval/hook side effects still live here |
| 2 guard | `system/agentsctl/guard_rules.py` (2,640) | not an old file: this is the rebuilt v2 engine behind the flag | not a deletion target | retained replacement engine |
| 3 prompt builder | `system/agentsctl/prompts.py` (3,778) | `AGENTS_PROMPT_BUILDER_V2` -> `prompt_builder_v2.py` | earliest 2027-01-01T13:04:05Z (live + 7x24h); flag on since 2026-12-25T13:04:05Z | flag on since 13:04:05Z only, corpus shadow 1,903/1,903 byte-identical plus host-day soak 252/252 matched (verdict 09:17Z), no full week on |
| 4 runner stages | `system/agentsctl/runner.py` (8,598) | `AGENTS_RUNNER_STAGES_V2` -> `runner_stages_v2.py` | earliest 2027-01-01T13:04:05Z (live + 7x24h); flag on since 2026-12-25T13:04:05Z | flag on since 13:04:05Z only, host-day soak 2,888/2,888 matched (verdict 09:17Z), no full week on; orchestration remains here |
| 4 | `system/agentsctl/runner_stages_legacy.py` (301) | `AGENTS_RUNNER_STAGES_V2` -> `runner_stages_v2.py` | same as `runner.py`; earliest 2027-01-01T13:04:05Z (live + 7x24h); flag on since 2026-12-25T13:04:05Z | extracted old branches must retire with `runner.py` |
| 4 | `system/agentsctl/context_budget.py` (2,207) | no replacement flag | not eligible | live budget module; only read caps are touched by the expansion profile |
| 4 | `system/agentsctl/result_guard.py` (663) | no replacement flag | not eligible | live result guard |
| 4 | `system/agentsctl/stop_policy.py` (418) | no replacement flag | not eligible | live stop policy |
| 5 CLI and metrics | `system/agentsctl/cli.py` (12,124) | `AGENTS_METRICS_V2` (on live since 2026-12-25T13:04:05Z; router merged #1578 `ae4f102`) | earliest 2027-01-01T13:04:05Z (live + 7x24h), if the week on stays green | flag on since 13:04:05Z only; canary PASS 99/99 (97/97 slots, verdict 11:15Z; post-flip row 13:15:25Z flag=on); no full week on; legacy CLI/metrics remain live/fallback |
| 5 | `system/agentsctl/metrics.py` (5,709) | `AGENTS_METRICS_V2` -> `metrics_v2.py`/`metrics_views.py` | same as `cli.py`; earliest 2027-01-01T13:04:05Z (live + 7x24h) | legacy reader remains live fallback behind the on router until the retirement PR |
| 6 web panel | `system/agentsctl/web.py` (2,276) | `AGENTS_METRICS_V2` metrics reads (on live since 2026-12-25T13:04:05Z) and `AGENTS_PANEL_STATIC_V2` split shell/assets (on live since 2026-12-25T13:04:03Z, #1588 `cd8c77a`) | not eligible as a whole: read API remains live; panel shell earliest 2027-01-01T13:04:03Z (web live + 7x24h) | read API still live for non-retired routes; panel static router on since web restart 13:04:03Z (canary PASS 112/112, host-day 96/96 flag off, post-flip row 13:16:25Z flag=on), no full week on |
| 6 | `system/agentsctl/static/index.html` (16,039) | `AGENTS_PANEL_STATIC_V2` -> `static/panel/` split shell/assets (on live since 2026-12-25T13:04:03Z, #1588) | earliest 2027-01-01T13:04:03Z (web live + 7x24h) | single-file panel remains the off/rollback fallback while the split router is on since 2026-12-25T13:04:03Z; drop only in a retirement PR after a full week on green |
| 7 event store | `system/agentsctl/db.py` (611) | kept module; no replacement flag | not eligible | event store stays as is |
| 7 | `system/agentsctl/schema.sql` (270) | kept module; no replacement flag | not eligible | schema stays frozen except event growth behind the harness |
| 7 | `system/agentsctl/models.py` (519) | kept module; no replacement flag | not eligible | result and message models stay live |
| 7 | `system/agentsctl/replay.py` (100) | kept module; no replacement flag | not eligible | differential replay stays live |
| 7 | `system/agentsctl/corpus.py` (584) | kept module; no replacement flag | not eligible | corpus extractor stays live; weekly `sched_corpus_refresh` refreshes `runtime/corpus` and `./agentsctl corpus verify` gates the differentials (`docs/rewrite-switch-runbook.md` sec 6) |
| 7 | `system/agentsctl/equivalence.py` (166) | kept module; no replacement flag | not eligible | comparator stays live |
| 8 supervisor and inbox | `system/agentsctl/supervisor.py` (1,028) | kept module; no replacement flag | not eligible | supervisor lease/claim loop stays live |
| 8 | `system/agentsctl/inbox.py` (2,279) | kept module; no replacement flag | not eligible | message lifecycle stays live |
| 8 | `system/agentsctl/worktree.py` (1,891) | kept module; no replacement flag | not eligible | worktree allocation stays live |
| 9 memory | `system/agentsctl/memory.py` (2,313) | kept module; no replacement flag | not eligible | SQLite fact store stays the single store |
| 10 deviation | `system/agentsctl/deviation.py` (3,164) | no replacement flag; split after guard/runner switch | not eligible | retained as the contract section 9 differential reference |

## 3. Decision

Zero router flags removed and zero old modules deleted in this docs-only refresh;
deleting any of them before the seven-day clock would remove the `on` path, rollback
fallback or code ahead of its week, or delete a live module with no replacement. The next retirement check is
after a flag has been `on` for seven consecutive days from its observed live
start with its differential green and host-day shadow completed. All five
Track 4 v2 flags flipped on in `copilot.env:37-41` at 2026-12-25T12:53:32Z
and were observed live at 2026-12-25T13:04:05Z (supervisor pid 2461058,
build `e123a64`; web pid 2461061 at 13:04:03Z), after the 2026-12-25 verdicts
(panel PASS; soak effective PASS with the waived guard row; metrics PASS).
Per-flag seven-day clock start, live + 7x24h: guard/prompt/runner/metrics
2026-12-25T13:04:05Z -> earliest 2027-01-01T13:04:05Z; panel static
2026-12-25T13:04:03Z -> earliest 2027-01-01T13:04:03Z. The phase 6 expansion
comparison remains a trial-flag dependency: window ends 2026-12-31T03:15Z and
`sched_expansion_week_verify` closes it 2026-12-31T03:30Z before SI re-enable.
Re-audit at/after 2027-01-01T13:04:05Z, and remove each old module and its flag
in a separate retirement PR only when that condition is met.

## 4. Scheduled tick status

The 2027-01-01 retirement check now has two scheduler entries in
`system/config/schedules.json` (Track 3 phase 1 store):

- `sched_track4_onweek_health` (`job: track4-onweek-verify`, `agent: ops`,
  `every: 6h`, `location: home`, `priority: low`, enabled): recurring
  zero-LLM on-week health check that catches a flag rollback or post-flip
  canary mismatch early. It verifies `copilot.env` still matches the
  1.0.129-base sha256 `044b4d585d7962fbe473d44d1c95784963ea7e97fea09f639427780843f2acaf`
  (or `e998e9b12ace63d682db337fd75973328c816e431831d893ac2c0774d6fb7f3f`
  after the close-out removes only `AGENTS_EXPANSION_PROFILE`) with
  all five v2 flags `on` at the recorded live clock starts (guard/prompt/runner/
  metrics 2026-12-25T13:04:05Z, panel static 13:04:03Z; earliest retirement
  2027-01-01T13:04:05Z / panel 13:04:03Z), the post-flip `flag=on` canary rows
  in `runtime/usage/shadow/metrics_v2.jsonl` and `panel_static_v2.jsonl`
  matched with zero errors, the guard/prompt/runner shadow logs static after
  the switch, and the 2026-12-31T03:15Z expansion close-out /
  `sched_expansion_week_verify` 03:30Z dependency. It writes
  keys-and-hashes-only JSON to `runtime/usage/track4_onweek/report.json`,
  audits `track4.onweek`, reports to `main` only on drift, and exits non-zero
  via `./agentsctl track4 onweek [--json]` on drift/rollback or before
  eligibility. No flag, `copilot.env` or `rewrite.freeze` is changed.
- `sched_track4_retirement_verify` (`job: track4-onweek-verify`,
  `agent: ops`, `cron: 15 13 1 1 *`, `tz: UTC`, `location: home`,
  `outside_window: true`, enabled, annual cron date-guarded to 2027-01-01):
  one-shot retirement-gate tick at 2027-01-01T13:15Z, at/after earliest
  retirement 2027-01-01T13:04:05Z (panel 13:04:03Z). It runs the same job and
  queues a report to `main` with per-flag eligibility, the env hash/flag
  check, post-flip canary rows, static shadow logs and the expansion
  dependency status.

Known historical canary anomalies (2026-12-26 supervisor-stall gaps, not
flag/rollback or canary mismatches): before the durable fix, zero-LLM
scheduler jobs ran synchronously in the supervisor main loop. The
`metrics-v2-shadow` canary's legacy+v2 7-day snapshots each ran six `events`
queries planned as `SCAN events` (no `events(type)` index; 7-day retention is
the whole ~1GB table), so cold/contended I/O stalled the loop 14-26 minutes
and skipped 15m slots. The metrics canary gaps are
`2026-12-26T12:30:27Z -> 2026-12-26T13:01:20Z` (1853s) and
`2026-12-26T16:15:28Z -> 2026-12-26T17:01:09Z` (2741s); the panel static
canary gap is `2026-12-26T16:16:24Z -> 2026-12-26T17:01:11Z` (2687s) (the
12:31:30Z -> 13:01:22Z panel gap, 1792s, is under the 30m threshold). All
in-window rows remain `flag=on` and `matched=true` with 0 errors, and cadence
has been clean since 17:01:37Z. Gate handling: the Step 4 script in
`docs/rewrite-parity-audit-readiness.md` waives only these exact intervals via
`KNOWN_STALL_GAPS`; the re-run gate must still show zero unwaived gaps >30m.
`track4_onweek.py` carries the same three exact intervals as
`KNOWN_STALL_GAPS` and reports them under `coverage.waived_gaps` (with
`max_unwaived_gap_seconds`), so the fixed 2026-12-25T13:04:05Z..2027-01-01T13:04:05Z
window no longer reports `canary_gap:metrics_v2` / `canary_gap:panel_static_v2`
drift for these known anomalies while any new gap >30m still fails. Durable fix landed
in this repo change: `scheduler.BackgroundJobs` runs zero-LLM jobs off the main
loop with `next_run` persisted before launch and a 600s timeout, the
`idx_events_type_run` index replaces the full events scans, periodic selfcheck
runs in a daemon thread, and `check_actions_policy.py` bounds its git probes
with a 30s timeout.

The next check is no longer a manual-only dispatch: `sched_track4_retirement_verify`
fires the job and reports per-flag eligibility to `main` at 2027-01-01T13:15Z.
`ops` then runs this retirement re-audit (per-flag seven-day `on` evidence and
deletion scope) and `reviewer` runs a parity audit. `rewrite.freeze` is set
`active=false` (shared fact, keeping decision/mode/resume) only after both
audits are green; only then is the follow-up retirement PR / SI re-enable
eligible. `sched_expansion_week_verify` (2026-12-31T03:30Z) remains a
precondition reported by the gate.

## 5. Env edit audit trail

- **2026-12-26T02:46:54Z operator CLI-bin edit (host operator, outside an agent
  run; task `msg_1798273926802758d45` / `msg_1798258166841769434`).** Only
  `copilot.env:31` changed: `AGENTS_COPILOT_BIN` from
  `/home/user/projects/agents/runtime/cli/1.0.120/node_modules/.bin/copilot`
  to `/home/user/projects/agents/runtime/cli/1.0.129/node_modules/.bin/copilot`.
  File mode stayed 600; mtime `2026-12-25 21:46:54 -0500` =
  2026-12-26T02:46:54Z. The 1.0.129 pin was already deployed on 2026-12-19
  (`system/config/copilot-version.txt`; PR #1434/#1435); this edit only
  repointed the launcher path.
- **Hash proof (expansion-line mode).** Before: `33e053a5...` (1.0.120 base).
  After: `044b4d58...` (1.0.129 base, current `copilot.env`). Replacing
  1.0.129 with 1.0.120 in the current content reproduces `33e053a5...`
  exactly; no other line differs. Post-close-out base (removing only the
  `AGENTS_EXPANSION_PROFILE` line) moves from `eee587d0...` to
  `e998e9b1...`.
- **Flags and clock ruling.** `AGENTS_GUARD_ENGINE_V2`, `AGENTS_PROMPT_BUILDER_V2`,
  `AGENTS_RUNNER_STAGES_V2`, `AGENTS_PANEL_STATIC_V2` and `AGENTS_METRICS_V2`
  remain `on` at `copilot.env:37-41`, and `AGENTS_EXPANSION_PROFILE` remains
  at `copilot.env:43`. Because no flag changed, the seven-day clock keeps its
  start 2026-12-25T13:04:05Z (panel static 2026-12-25T13:04:03Z); no rollback
  and no canary reset.
- **Restart observed.** Supervisor started 2026-12-26T02:47:20Z pid 3555308
  build `1f51c3a` (`runtime/logs/supervisor.log:307719`); later restarts for
  merged releases kept the env unchanged (for example 2026-12-26T08:04:09Z pid
  3962906 build `cb20329`, `runtime/logs/supervisor.log:307844`; current
  `runtime/process.json`).
- **Reconciliation.** `system/agentsctl/track4_onweek.py` now expects the
  1.0.129-base pair `044b4d58...` / `e998e9b1...`; the 1.0.120-base pair
  `33e053a5...` / `eee587d0...` is superseded (reverting to it is drift by
  design). `system/config/schedules.json` `sched_track4_onweek_health` note,
  `docs/rewrite-parity-audit-readiness.md` and
  `docs/behaviour-contract.md` sec 6 carry the same pair. This change touches
  no flag, no `copilot.env` and no `rewrite.freeze`.
