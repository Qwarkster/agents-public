# Retirement audit: router flags and old modules (Track 4 deliverable 2)

Status: Track 4 (switch and retire) deliverable 2, owner `ops`, refreshed
2026-12-25 at origin/main `e123a64`; `copilot.env` sha baseline reconciled
2026-12-26 for the operator CLI-bin edit (sec 5); on-week Step 3 re-verification
recorded 2026-12-27 at head `bd7f272` (sec 4a); Step 5 post-retirement env doc
traces refreshed 2026-12-28 (sec 4, sec 5, sec 6.3-6.4).
Anchors outside sec 1-2 rows were re-derived by symbol at `origin/main` `6f6bd57` on 2027-01-01 (docs-only slice `msg_17988047920892bba5c`; includes the post-#1965 `test_track4_onweek.py` shift); the retirement PR (including Option A) is deferred to the 2027-01-15T13:15Z re-audit unless that re-audit pulls it earlier; sec 1-2 per-flag row wording and the Refreshed marker are left to the armed 13:20Z G5 re-audit.

Refreshed 2027-01-01T13:25:00Z: G5 retirement re-audit after the 2027-01-01T13:15:00Z gate tick (`sched_track4_retirement_verify`; report `runtime/usage/track4_onweek/report.json`). The week-on condition is met for all five Track 4 v2 flags. Gate-tick facts at 2027-01-01T13:15:00Z (keys and hashes only): job=track4-onweek-verify, ts=2027-01-01T13:15:00Z, ok=true, eligible=true, flags_eligible=true, clock_eligible=true, earliest_retirement=2027-01-01T13:04:03Z, drift=[], env mode=post_closeout sha256_ok=true sha256=e998e9b1..., expansion status=verified satisfied=true, canaries.metrics_v2 ok=true coverage ok=true, canaries.panel_static_v2 ok=true coverage ok=true, shadow_static guard/prompt/runner static=true after_flip_rows=0, fallback.ok=true, supervisor.ok=true; verdict green recorded in sec 3a. Removal of the five v2 flags and old modules follows the G6 deferral fact `rewrite.g6.deferral-2026-12-28` (owner `main`): deferred-reason resolved in sec 1-2, week-on met; flags and old modules stay in place until the 2027-01-15T13:15Z re-audit.
Updated 2026-12-28 for the post-#1794/#1796 onweek/test anchor refresh
(docs-only slice `msg_1798489339144e7025b`; sec 6.3-6.4): the
`test_track4_onweek.py` anchors were re-derived by symbol at `origin/main`
`b4a74b2` (`test_shipped_schedules_and_loader` `:954-1008`, enabled assertion
`:966`, planned state `:1252`, CLI flag assertion `:931`, env-sha/time-bound
tests `:724-752`/`:754-811`); no code, flag, config, `rewrite.freeze`, SI row
or runtime state changed. Updated 2026-12-28 for the post-#1797 anchor refresh (docs-only slice `msg_17984921534113569f4`; sec 6.2): the `scheduler.py` shadow import and dispatch anchors were re-derived at `origin/main` `aa964a4` (`scheduler.py:24` import, panel dispatch `:455-458`; was `:453-454` at `aa964a4`, `:23`, `:452-453`); line counts in sec 1-2 remain at their recorded bases; no code, flag, config, `rewrite.freeze`, SI row or runtime state changed. Updated 2026-12-30 for Track 4 post-lift hardening (`agent/ops/msg-179860563239049a02c`): G7 accepts `active=false` with canonical decision/mode/resume as `freeze_state=lifted` (`system/agentsctl/track4_onweek.py:2607-2754`; was `:1701-1848`), `lift_gates` reports `LIFTED`/`go=false`/`lifted=true` after the lift, and at-gate eligibility reports are queued once and suppressed after emission or lift (`:3701-3750`; was `:2580-2649`); no flag, config, `rewrite.freeze`, schedule or runtime state changed.
Updated 2026-12-30 for the pre-gate anchor refresh at `origin/main` `9e28a05` (docs-only; post-#1856/#1857): the `track4_onweek.py`/`test_track4_onweek.py`/`schedules.json` anchors in sec 4 and sec 6.3-6.4 were re-derived by symbol at `9e28a05` (`_check_g7_state_hygiene` `:1701-1848`, `_report_message` `:2600-2649`, `_g7_freeze_state` `:1658-1698`, `_lift_gates` `:1998-2276`; `test_shipped_schedules_and_loader` `:1151-1287`, enabled assertion `:1163`, planned state `:1284`, CLI flag assertion `:1127`, env-sha/time-bound tests `:920-948`/`:950-1007`; `schedules.json:164-173`/`:174-186`); prior values (`:1658-1850`, `:2569-2638`, `:954-1008`, `:966`, `:1252`, `:931`, `:724-752`/`:754-811`, `:153-161`/`:163-174`) are kept as dated base labels in the refresh notes; no flag, config, `rewrite.freeze`, schedule or runtime state changed.
Updated 2026-12-30 for Track 4 pre-gate parser hardening (`agent/ops/msg-1798627208223672427`; docs-only, code base `origin/main` `0357c01`): `_week_on_met` (`system/agentsctl/track4_onweek.py:2138-2182`) rejects post-`met` denials (`met = false`, `met? no`), and `_latest_audit_refresh_date` (`:2255-2271`, helper `_audit_refresh_marker_positive` `:2234-2252`) rejects negated/prospective refresh wording while positive markers still pass; G5 fallback `:2417-2459`; no flag, config, `rewrite.freeze`, schedule or runtime state changed.
Updated 2026-12-31T03:30:00Z for the Track 3 phase 6 expansion-week close-out: the one-week shadow comparison is recorded in `docs/behaviour-contract.md` sec 14 and in the `AGENTS_EXPANSION_PROFILE` row below; baseline caps restored (expansion line removed, `copilot.env` sha `e998e9b1...`, supervisor restart 2026-12-31T03:35:52Z). Updated 2026-12-31 pre-gate (docs-only, `origin/main` `d7c5095`; no flag, config, `rewrite.freeze`, SI row or gate changed): gate-facing `track4_onweek.py` anchors re-derived by symbol after #1922-#1929: `_gate_report_already_emitted`/`_report_message` `:3682-3698,3701-3750`, `_g7_freeze_state` `:2554-2604`, `_check_g7_state_hygiene` `:2607-2754`, `lift_gates` verdict return `:3330-3355` (was `:3589-3657`, `:2469-2519`, `:2522-2669`, `:3255-3271`).
Inputs: `docs/rewrite-module-map.md`, audit Tables 8 and 9
(`agents/main/notes/rewrite-audit/out/agents-system-rewrite-audit-2026-12-21.md` lines 183-213)
and `docs/behaviour-contract.md` sections 3, 5, 6, 8, 12, 13 and 14. Line counts
are at HEAD `e123a64` (2026-12-25), with the guard/panel rows re-verified at
`d16a452` (2026-12-28); the module map counted at `b9ddbcd`.

Summary: no old module is eligible for deletion until its replacement flag
has been `on` for a full week; no router flag has been removed. All five
Track 4 v2 flags are live `on` after the 2026-12-25 switch: `copilot.env` lines 37-41
flipped at 2026-12-25T12:53:32Z (mode 600, sha256 `33e053a5...` on the 1.0.120
CLI-bin base; backup `~/.cache/ops-track4-flip-20261225/env.bak`). The host
operator redirected only `AGENTS_COPILOT_BIN` at `copilot.env` lines 31 from 1.0.120
to 1.0.129 at 2026-12-26T02:46:54Z (sha256 now `044b4d58...`; all five v2
flags still `on`, expansion line still at `:43`; sec 5), and the restarted
processes were observed live at 2026-12-25T13:04:05Z (supervisor pid 2461058, build `e123a64`,
`runtime/process.json` / `runtime/logs/supervisor.log` line 307039) and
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
| `AGENTS_GUARD_ENGINE_V2` | Track 3 phase 2, PR #1574 merged 2026-12-23T13:17:37Z | default `off` (`off`/`shadow`/`on`); `guard_router.py` (122); switched `on` 2026-12-25T12:53:32Z, live 13:04:05Z | `guard_rules.py` (2,644) v2 engine through `guard_router.py`; `guard-tool.py` (598-line adapter) routes at `:553-575` through `guard_router.decide` (`guard_rules.evaluate` at `guard_router.py:93,106`) | guard differential on refreshed corpus manifest `fa4d7d63...` (guard 45,230 / prompt 2,051 / result 1,639, window 2026-12-17T06:12Z..2026-12-24T06:14Z) compared=45,230 differences=0; host-day soak Tfix=2026-12-24T09:04:48Z..2026-12-25T09:04:48Z (PR #1603; pre-baseline 03:54:44Z..Tfix excluded): `runtime/usage/shadow/guard_engine_v2.jsonl` 9,327 rows / 9,326 `matched=true` / 1 `matched=false` at 2026-12-25T00:13:15Z (bash `deny_outbound_secrets` vs `guard_routed`) waived by main ruling `msg_17981846314388dad01`, 0 errors; `sched_track4_soak_verify` 2026-12-25T09:17Z effective PASS `msg_179819203033555d907` (literal rule FAIL on the waived row); shadow log stopped 13:03:34Z (14,066 rows) | `guard-tool.py` (598); host glue for approval writes, queued approvals and one-shot consumption also lives there | week-on condition met (live 2026-12-25T13:04:05Z + 7x24h, earliest 2027-01-01T13:04:05Z) | deferred-reason resolved under G6 (`rewrite.g6.deferral-2026-12-28`, owner `main`): week-on met, flag and old guard module stay in place until the 2027-01-15T13:15Z re-audit; the old guard still supplies hook/approval side effects |
| `AGENTS_PROMPT_BUILDER_V2` | Track 3 phase 3, PR #1576 merged 2026-12-23T13:58:11Z | default `off` (`off`/`shadow`/`on`); `prompt_router.py` (158); switched `on` 2026-12-25T12:53:32Z, live 13:04:05Z | `prompt_builder_v2.py` (338) through `prompt_router.py`; wired in `prompts.py:1735-1788` with shared helpers in `prompt_blocks.py` (#1727, 2,112 lines) | corpus shadow on `runtime/corpus/prompt.jsonl` (2,051 cases in refreshed manifest `fa4d7d63...`): 1,903 of 1,903 composed cases byte-identical, 0 truncated/errors (`docs/behaviour-contract.md:333-346`); host-day soak Tfix window: `runtime/usage/shadow/prompt_builder_v2.jsonl` 252/252 `matched=true`, 0 errors; verdict 2026-12-25T09:17Z effective PASS `msg_179819203033555d907`; shadow log stopped 12:47:38Z (382 rows) | `prompts.py` (1,913), `prompt_blocks.py` (2,112) | week-on condition met (live 2026-12-25T13:04:05Z + 7x24h, earliest 2027-01-01T13:04:05Z) | deferred-reason resolved under G6 (`rewrite.g6.deferral-2026-12-28`, owner `main`): week-on met, flag and `prompts.py` stay in place until the 2027-01-15T13:15Z re-audit |
| `AGENTS_RUNNER_STAGES_V2` | Track 3 phase 4, PR #1577 merged 2026-12-23T15:59:16Z | default `off` (`off`/`shadow`/`on`); `runner_router.py` (320); switched `on` 2026-12-25T12:53:32Z, live 13:04:05Z | `runner_stages_v2.py` (378) through `runner_router.py`; `runner.py` calls the router at six stage points | per-stage and router tests green; host-day soak Tfix window: `runtime/usage/shadow/runner_stages_v2.jsonl` 2,888/2,888 `matched=true`, 0 errors; verdict 2026-12-25T09:17Z effective PASS `msg_179819203033555d907`; shadow log stopped 13:03:55Z (4,386 rows) | `runner.py` (9,553), `runner_stages_legacy.py` (303), plus `context_budget.py` (2,207), `result_guard.py` (663), `stop_policy.py` (418) not replaced | week-on condition met (live 2026-12-25T13:04:05Z + 7x24h, earliest 2027-01-01T13:04:05Z) | deferred-reason resolved under G6 (`rewrite.g6.deferral-2026-12-28`, owner `main`): week-on met, flag and old modules stay in place until the 2027-01-15T13:15Z re-audit; only six stage decisions moved, so `runner.py` and the three sibling modules stay in place for orchestration |
| `AGENTS_EXPANSION_PROFILE` | Track 3 phase 6, PR #1579 merged 2026-12-23T18:15:21Z | trial profile flag, baseline by default; `expansion_profile.py` (341) | raises caps only (per-tool 20->100 KB, read/verb 4->16 KB, journal 3->6, memory values 2->4); no old module is replaced | live baseline week recorded; tracked live expansion window 2026-12-24T03:15Z..2026-12-31T03:15Z under `AGENTS_EXPANSION_PROFILE=track3-expansion-2026-12` (`docs/behaviour-contract.md` sec 14, `runtime/usage/shadow/expansion_profile.window.json`, `sched_expansion_week_verify` 2026-12-31T03:30Z); one-week shadow close-out recorded 2026-12-31T03:30Z: window 2026-12-24T03:15Z..2026-12-31T03:15Z baseline 3 runs (2 completed, 1 failed; completion rate 0.6667; 0.3333 failures per run; $1.3825; 0 merges; cost per merge null) vs expansion 2,204 runs (1,989 completed, 189 failed; completion rate 0.9025; 0.0858 failures per run; $158.8177; 120 merges; $1.3235 per merge); baseline caps restored 2026-12-31T03:35Z (expansion line removed, `copilot.env` sha `e998e9b1...`) | read sites only in `context_budget.py`, `prompts.py`, `runner.py`, `cli.py`, `guard-tool.py`, `guard_rules.py` | no retirement date: trial flag, not a retire router; close-out dependency 2026-12-31T03:15Z, verify 03:30Z | not a replacement router and no old file belongs to it; the live one-week expansion comparison is recorded and baseline caps restored 2026-12-31T03:35Z; kept as history |
| `AGENTS_METRICS_V2` | Track 3 phase 5, PR #1578 merged 2026-12-23T21:20:51Z (`ae4f102`) | default `off` (`off`/`shadow`/`on`); `metrics_router.py` (146), `metrics_v2.py` (849), `metrics_views.py` (183); switched `on` 2026-12-25T12:53:32Z, live 13:04:05Z | SQL temporary views (`metrics_views.py`) and `metrics_v2.snapshot` through `metrics_router.snapshot`; wired in `cli.py` and `web.py:886` (`/api/metrics`, `/metrics`) | `test_metrics_v2` and `test_concise_policy` green; live zero-LLM canary `sched_metrics_v2_shadow` (PR #1601 `53dca90`, every 15m home) logs keys-and-hashes-only rows to `runtime/usage/shadow/metrics_v2.jsonl`: in-window 97/97 `matched=true` `flag=off`, 0 `matched=false`, 0 errors, `changed_blocks` empty over `ts >= 2026-12-24T10:45:35Z` (108 rows at 13:15:25Z); `sched_metrics_v2_soak_verify` 2026-12-25T11:15Z PASS 99/99, 97/97 slots, 0 errors (`msg_17981976185092f7408`); post-flip canary row 2026-12-25T13:15:25Z `flag=on` `matched=true` | `cli.py` (12,124), `metrics.py` (3,196), `metrics_shared.py` (2,661), `web.py` (2,276) | week-on condition met (live 2026-12-25T13:04:05Z + 7x24h, earliest 2027-01-01T13:04:05Z) | deferred-reason resolved under G6 (`rewrite.g6.deferral-2026-12-28`, owner `main`): week-on met, flag and old CLI/metrics modules stay in place until the 2027-01-15T13:15Z re-audit |
| `AGENTS_PANEL_STATIC_V2` | Track 3 panel split, PR #1588 `cd8c77a`; switched `on` 2026-12-25T12:53:32Z, live 13:04:03Z | default `off` (`off`/`shadow`/`on`); `panel_router.py` | split shell/assets served from `static/panel/` through `panel_router.py` (on live since 2026-12-25T13:04:03Z); single-file `static/index.html` stays as the off/rollback fallback | pre-flip panel PASS 112/112 (host-day 96/96, flag off, `msg_1798175178341e5af89`); gate-tick `env.flags.AGENTS_PANEL_STATIC_V2` live_start=2026-12-25T13:04:03Z earliest_eligible=2027-01-01T13:04:03Z eligible=true clock_eligible=true seconds_to_eligible=0; gate-tick `canaries.panel_static_v2` ok=true present=true rows=814 post_flip_rows=669 post_flip_threshold=2026-12-25T13:04:03Z matched=661 matched_rate=1.0 errors=0 differences=0 flag_modes on=669 undated_rows=0 first_ts=2026-12-25T13:16:25Z last_ts=2027-01-01T13:01:25Z; coverage window_start=2026-12-25T13:04:03Z window_end=2027-01-01T13:04:03Z rows=669 min_rows=660 min_rows_full_week=660 rows_ok=true max_gap_seconds=2687 max_unwaived_gap_seconds=1792 max_gap_limit_seconds=1800 gap_ok=true first_ts=2026-12-25T13:16:25Z first_ok=true last_ts=2027-01-01T13:01:25Z last_ok=true ok=true; `fallback.ok=true`; `supervisor.ok=true` | `web.py` (2,276), `static/index.html` (21,918 at the recorded base) | week-on condition met (live 2026-12-25T13:04:03Z + 7x24h, earliest 2027-01-01T13:04:03Z) | deferred-reason resolved under G6 (`rewrite.g6.deferral-2026-12-28`, owner `main`): week-on met, flag and old panel shell stay in place until the 2027-01-15T13:15Z re-audit |

Guard flag modes and shadow paths are defined in `system/agentsctl/guard_router.py:1-21`,
`prompt_router.py:1-20` and `runner_router.py:1-21`; panel static v2 is `panel_router.py:25-27` (sec 2). A flag becomes eligible for
retirement only after its replacement flag has been `on` for one week with the
differential green and a host-day shadow done (`docs/rewrite-module-map.md:33-35`).

## 2. Old files audit

Line counts at `e123a64`, with the guard/panel rows re-verified at `d16a452`
(2026-12-28); every file named in
`docs/rewrite-module-map.md` is listed, plus the legacy extraction
`runner_stages_legacy.py` that now holds old runner branches.

| Boundary | Old file (lines) | Replacement / flag | Eligible date | Deferred reason |
|---|---|---|---|---|
| 1 typed config and schedules | `system/agentsctl/config.py` (2,314) | typed loader in place; no router flag | not eligible | loader is the live config path, not deleted code |
| 1 | `system/agentsctl/scheduler.py` (637) | `schedule_store.py` feeds it; no router flag | not eligible | scheduler still runs ticks for the store |
| 1 | `system/agentsctl/freeze.py` (158) | no replacement flag | not eligible | freeze state audit is live |
| 1 | `system/agentsctl/backlog.py` (1,018) | no replacement flag | not eligible | `org.json` audit is live |
| 2 guard | `system/hooks/guard-tool.py` (598) | `AGENTS_GUARD_ENGINE_V2` -> `guard_rules.py` | week-on condition met (live 2026-12-25T13:04:05Z + 7x24h, earliest 2027-01-01T13:04:05Z) | deferred-reason resolved under G6 (`rewrite.g6.deferral-2026-12-28`): week-on met; host-day soak effective PASS (9,327 rows / 9,326 matched + 1 waived; verdict 09:17Z) and gate-tick shadow_static.guard_engine_v2 static=true after_flip_rows=0; approval/hook side effects stay in `guard-tool.py` until the 2027-01-15T13:15Z re-audit |
| 2 guard | `system/agentsctl/guard_rules.py` (2,644) | not an old file: this is the rebuilt v2 engine behind the flag | not a deletion target | retained replacement engine |
| 3 prompt builder | `system/agentsctl/prompts.py` (3,778) | `AGENTS_PROMPT_BUILDER_V2` -> `prompt_builder_v2.py` | week-on condition met (live 2026-12-25T13:04:05Z + 7x24h, earliest 2027-01-01T13:04:05Z) | deferred-reason resolved under G6 (`rewrite.g6.deferral-2026-12-28`): week-on met; corpus shadow 1,903/1,903 byte-identical plus host-day soak 252/252 matched (verdict 09:17Z) and gate-tick shadow_static.prompt_builder_v2 static=true after_flip_rows=0 |
| 4 runner stages | `system/agentsctl/runner.py` (9,553) | `AGENTS_RUNNER_STAGES_V2` -> `runner_stages_v2.py` | week-on condition met (live 2026-12-25T13:04:05Z + 7x24h, earliest 2027-01-01T13:04:05Z) | deferred-reason resolved under G6 (`rewrite.g6.deferral-2026-12-28`): week-on met; host-day soak 2,888/2,888 matched (verdict 09:17Z) and gate-tick shadow_static.runner_stages_v2 static=true after_flip_rows=0; orchestration stays in `runner.py` until the 2027-01-15T13:15Z re-audit |
| 4 | `system/agentsctl/runner_stages_legacy.py` (303) | `AGENTS_RUNNER_STAGES_V2` -> `runner_stages_v2.py` | week-on condition met (same as `runner.py`; live 2026-12-25T13:04:05Z + 7x24h, earliest 2027-01-01T13:04:05Z) | deferred-reason resolved under G6 (`rewrite.g6.deferral-2026-12-28`): extracted old branches retire with `runner.py` in the retirement PR after the 2027-01-15T13:15Z re-audit |
| 4 | `system/agentsctl/context_budget.py` (2,207) | no replacement flag | not eligible | live budget module; only read caps are touched by the expansion profile |
| 4 | `system/agentsctl/result_guard.py` (663) | no replacement flag | not eligible | live result guard |
| 4 | `system/agentsctl/stop_policy.py` (418) | no replacement flag | not eligible | live stop policy |
| 5 CLI and metrics | `system/agentsctl/cli.py` (12,124) | `AGENTS_METRICS_V2` (on live since 2026-12-25T13:04:05Z; router merged #1578 `ae4f102`) | week-on condition met (live 2026-12-25T13:04:05Z + 7x24h, earliest 2027-01-01T13:04:05Z) | deferred-reason resolved under G6 (`rewrite.g6.deferral-2026-12-28`): week-on met; canary PASS 99/99 (97/97 slots, verdict 11:15Z; post-flip row 13:15:25Z flag=on) and gate-tick metrics_v2 ok=true coverage ok=true rows=660 min_rows=660 rows_ok=true errors=0 differences=0; legacy CLI/metrics stay in place until the 2027-01-15T13:15Z re-audit |
| 5 | `system/agentsctl/metrics.py` (5,709) | `AGENTS_METRICS_V2` -> `metrics_v2.py`/`metrics_views.py` | week-on condition met (same as `cli.py`; live 2026-12-25T13:04:05Z + 7x24h, earliest 2027-01-01T13:04:05Z) | deferred-reason resolved under G6 (`rewrite.g6.deferral-2026-12-28`): week-on met; legacy reader stays as the fallback behind the on router until the 2027-01-15T13:15Z re-audit |
| 6 web panel | `system/agentsctl/web.py` (2,276) | `AGENTS_METRICS_V2` metrics reads (on live since 2026-12-25T13:04:05Z) and `AGENTS_PANEL_STATIC_V2` split shell/assets (on live since 2026-12-25T13:04:03Z, #1588 `cd8c77a`) | not eligible as a whole: read API stays in place; panel shell week-on condition met (web live 2026-12-25T13:04:03Z + 7x24h, earliest 2027-01-01T13:04:03Z) | deferred-reason resolved under G6 (`rewrite.g6.deferral-2026-12-28`): read API stays in place for non-retired routes; panel static router on since web restart 13:04:03Z with week-on condition met (canary PASS 112/112, host-day 96/96 flag off, post-flip row 13:16:25Z flag=on; gate-tick panel_static_v2 ok=true coverage ok=true rows=669 min_rows=660 rows_ok=true errors=0 differences=0); panel shell rows retire after the 2027-01-15T13:15Z re-audit |
| 6 | `system/agentsctl/static/index.html` (21,918) | `AGENTS_PANEL_STATIC_V2` -> `static/panel/` split shell/assets (on live since 2026-12-25T13:04:03Z, #1588) | week-on condition met (web live 2026-12-25T13:04:03Z + 7x24h, earliest 2027-01-01T13:04:03Z) | deferred-reason resolved under G6 (`rewrite.g6.deferral-2026-12-28`): single-file panel stays as the off/rollback fallback while the split router is on since 2026-12-25T13:04:03Z; drop in the retirement PR after the 2027-01-15T13:15Z re-audit |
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
Track 4 v2 flags flipped on in `copilot.env` lines 37-41 at 2026-12-25T12:53:32Z
and were observed live at 2026-12-25T13:04:05Z (supervisor pid 2461058,
build `e123a64`; web pid 2461061 at 13:04:03Z), after the 2026-12-25 verdicts
(panel PASS; soak effective PASS with the waived guard row; metrics PASS).
Per-flag seven-day clock start, live + 7x24h: guard/prompt/runner/metrics
2026-12-25T13:04:05Z -> earliest 2027-01-01T13:04:05Z; panel static
2026-12-25T13:04:03Z -> earliest 2027-01-01T13:04:03Z. The phase 6 expansion
comparison remains a trial-flag dependency: window ends 2026-12-31T03:15Z and
`sched_expansion_week_verify` closes it 2026-12-31T03:30Z before SI re-enable.
Re-audit at/after 2027-01-01T13:04:05Z; the retirement PR removing the old
modules and their flags is deferred to the 2027-01-15T13:15Z re-audit unless
that re-audit pulls it earlier, and the 2027-01-01 gate/clock facts stand.
The 2027-01-01T13:20Z G5 re-audit is recorded green in sec 3a: the week-on
condition is met for all five v2 flags and removal stays deferred under G6.

### G6 deferral decision (2026-12-28)

G6 is met by an explicit deferral decision under
`docs/rewrite-si-loop-readiness-audit.md` Condition 2(b) and
`docs/rewrite-si-reenable-runbook.md:20`: shared memory fact
`rewrite.g6.deferral-2026-12-28` (scope shared, owner `main`) defers the
retirement PR removing the five v2 router flags and the old modules named in
sec 1-2; re-audit 2027-01-15T13:15Z; the retirement PR stays deferred and `ops`
may lift `rewrite.freeze` once G1-G5+G7 are green. The re-audit is scheduled as
one-shot `sched_track4_retirement_reaudit` in `system/config/schedules.json`
(annual cron `15 13 15 1 *` UTC date-guarded to 2027-01-15, `agent: ops`,
`location: home`, `outside_window: true`), which refreshes the week-on evidence
and reports the kickoff-or-extend decision to `main` and restores SI-006
(`docs/rewrite-si-reenable-runbook.md:157` gated not writable via `set-status`, preserve gate date; `:161` SI-006 row).

### G5 retirement re-audit verdict (2027-01-01T13:20Z)

Verdict: green. Gate G5, owner `ops`, date 2027-01-01, recorded as shared fact
`rewrite.g5.retirement-reaudit-2027-01-01` with value
`verdict=green; gate=G5; owner=ops; date=2027-01-01; audit=docs/rewrite-retirement-audit.md`
(`docs/rewrite-si-reenable-runbook.md` sec "Recording G4 and G5 verdicts").

Gate tick: `sched_track4_retirement_verify` fired at 2027-01-01T13:15:00Z and wrote
`runtime/usage/track4_onweek/report.json` with job=track4-onweek-verify,
ts=2027-01-01T13:15:00Z, ok=true, eligible=true, flags_eligible=true,
clock_eligible=true, earliest_retirement=2027-01-01T13:04:03Z, drift=[],
env mode=post_closeout sha256_ok=true (sha256 `e998e9b1...`), expansion
status=verified satisfied=true, fallback.ok=true, supervisor.ok=true
(tracebacks_effective=0, tracebacks_waived=10), shadow_static
guard_engine_v2 / prompt_builder_v2 / runner_stages_v2 present static=true
after_flip_rows=0. All five flags carry env.flags.<FLAG> mode=on, on=true,
clock_eligible=true, eligible=true, seconds_to_eligible=0.

| Flag | env.flags live_start -> earliest_eligible | Gate-tick canary / shadow evidence |
|---|---|---|
| `AGENTS_GUARD_ENGINE_V2` | 2026-12-25T13:04:05Z -> 2027-01-01T13:04:05Z, eligible=true, clock_eligible=true | `shadow_static.guard_engine_v2` present=true rows=14066 matched_rows=12442 pre_flip_rows=14066 after_flip_rows=0 static=true last_ts=2026-12-25T13:03:34Z; `fallback.ok=true`; `supervisor.ok=true` |
| `AGENTS_PROMPT_BUILDER_V2` | 2026-12-25T13:04:05Z -> 2027-01-01T13:04:05Z, eligible=true, clock_eligible=true | `shadow_static.prompt_builder_v2` present=true rows=382 matched_rows=382 pre_flip_rows=382 after_flip_rows=0 static=true last_ts=2026-12-25T12:47:38Z; `fallback.ok=true`; `supervisor.ok=true` |
| `AGENTS_RUNNER_STAGES_V2` | 2026-12-25T13:04:05Z -> 2027-01-01T13:04:05Z, eligible=true, clock_eligible=true | `shadow_static.runner_stages_v2` present=true rows=4386 matched_rows=4386 pre_flip_rows=4386 after_flip_rows=0 static=true last_ts=2026-12-25T13:03:55Z; `fallback.ok=true`; `supervisor.ok=true` |
| `AGENTS_METRICS_V2` | 2026-12-25T13:04:05Z -> 2027-01-01T13:04:05Z, eligible=true, clock_eligible=true | `canaries.metrics_v2` ok=true present=true rows=767 post_flip_rows=660 matched=657 matched_rate=1.0 errors=0 differences=0 flag_modes on=660 undated_rows=0 first_ts=2026-12-25T13:15:25Z last_ts=2027-01-01T13:00:20Z (3 waived false-positive rows); `coverage` window_start=2026-12-25T13:04:05Z window_end=2027-01-01T13:04:05Z rows=660 min_rows=660 min_rows_full_week=660 rows_ok=true max_gap_seconds=5075 max_unwaived_gap_seconds=1765 max_gap_limit_seconds=1800 gap_ok=true first_ok=true last_ok=true ok=true; `fallback.ok=true`; `supervisor.ok=true` |
| `AGENTS_PANEL_STATIC_V2` | 2026-12-25T13:04:03Z -> 2027-01-01T13:04:03Z, eligible=true, clock_eligible=true | `canaries.panel_static_v2` ok=true present=true rows=814 post_flip_rows=669 matched=661 matched_rate=1.0 errors=0 differences=0 flag_modes on=669 undated_rows=0 first_ts=2026-12-25T13:16:25Z last_ts=2027-01-01T13:01:25Z (8 waived rows); `coverage` window_start=2026-12-25T13:04:03Z window_end=2027-01-01T13:04:03Z rows=669 min_rows=660 min_rows_full_week=660 rows_ok=true max_gap_seconds=2687 max_unwaived_gap_seconds=1792 max_gap_limit_seconds=1800 gap_ok=true first_ok=true last_ok=true ok=true; `fallback.ok=true`; `supervisor.ok=true` |

Expected-drift rule: `eligible = flags_eligible and expansion['satisfied'] and not drift`,
so the expected scaled-min_rows sawtooth drift `canary_coverage_low:metrics_v2`
would be carried as a WATCH line and is not G5-fatal when it is the only drift.
At this tick drift=[] and `canaries.metrics_v2.coverage` reports rows=660 with
rows_ok=true, so no WATCH line was recorded.

Deferred-reason column (sec 1-2) resolved under the G6 deferral shared fact
`rewrite.g6.deferral-2026-12-28` (scope shared, owner `main`): the week-on
condition is met for all five v2 flags; flags and old modules stay in place
until the 2027-01-15T13:15Z re-audit (`sched_track4_retirement_reaudit`).

Limits: no flag, `copilot.env`, schedule, `rewrite.freeze`, SI row or code
changed by this G5 refresh; flag and old-module removal stays with the
2027-01-15T13:15Z G6 re-audit and G4 parity remains `reviewer`-owned.

## 4. Scheduled tick status

The 2027-01-01 retirement check now has two scheduler entries in
`system/config/schedules.json` (Track 3 phase 1 store):

- `sched_track4_onweek_health` (`job: track4-onweek-verify`, `agent: ops`,
  `every: 6h`, `location: home`, `priority: low`; set `enabled: false` after
  the 2027-01-01T13:15Z gate): recurring zero-LLM on-week health check that
  catches a flag rollback or post-flip canary mismatch early. It verifies
  `copilot.env` matches the 1.0.129-base sha256
  `044b4d585d7962fbe473d44d1c95784963ea7e97fea09f639427780843f2acaf` before
  the 2026-12-31T03:30Z close-out verify time, and the post-retirement
  `ddd7eb80d06a6f1dd8f104a25248dff1251b07553446053ef8b5977ba33b385c` with
  `AGENTS_EXPANSION_PROFILE` absent after it (time-bound strict mode: at/after
  03:30Z the old expansion-line sha is `expansion_profile_still_set` +
  `copilot_env_sha_mismatch` drift, regardless of the after row; the
  retirement PR removed the five v2 flags, so the report's `flags` map is
  empty and the historical live clock starts guard/prompt/runner/metrics
  2026-12-25T13:04:05Z, panel static 13:04:03Z stay as canary/shadow
  thresholds; earliest retirement 2027-01-01T13:04:05Z / panel 13:04:03Z),
  the post-flip `flag=on` canary rows in
  `runtime/usage/shadow/metrics_v2.jsonl` and `panel_static_v2.jsonl` matched
  with zero errors, the guard/prompt/runner shadow logs static after the
  switch, and the 2026-12-31T03:15Z expansion close-out /
  `sched_expansion_week_verify` 03:30Z dependency. It writes
  keys-and-hashes-only JSON to `runtime/usage/track4_onweek/report.json`,
  audits `track4.onweek`, reports to `main` on drift/rollback and once with
  the at-gate retirement report at 2027-01-01T13:15Z (repeated 6h gate
  reports are suppressed once emitted or after the freeze is lifted,
  `system/agentsctl/track4_onweek.py:3682-3698,3701-3750`), and exits non-zero
  via `./agentsctl track4 onweek [--json]` on drift/rollback or before
  eligibility. No flag, `copilot.env` or `rewrite.freeze` is changed by the
  job.
- `sched_track4_retirement_verify` (`job: track4-onweek-verify`,
  `agent: ops`, `cron: 15 13 1 1 *`, `tz: UTC`, `location: home`,
  `outside_window: true`, enabled, annual cron date-guarded to 2027-01-01,
  unchanged as the 2027-01-01 historical record):
  one-shot retirement-gate tick at 2027-01-01T13:15Z, at/after earliest
  retirement 2027-01-01T13:04:05Z (panel 13:04:03Z). It runs the same job and
  queues a report to `main` with per-flag eligibility, the env hash/flag
  check, post-flip canary rows, static shadow logs and the expansion
  dependency status. `lift_gates` G7 state hygiene (`system/agentsctl/track4_onweek.py:2607-2754`) validates all three lift-day schedule entries (`sched_track4_onweek_health`, `sched_track4_retirement_verify`, `sched_track4_g5_reaudit`): present, enabled, job/agent/type, cron/every cadence (tz UTC, location home, outside_window true), and the 2027-01-01 UTC date guard; drift reports `schedule_track4_onweek_health_missing`/`_changed`, `schedule_track4_retirement_verify_missing`/`_changed` or `schedule_track4_g5_reaudit_missing`/`_changed` in G7 and turns `lift_gates` `NO-GO`. G7 also accepts the post-lift `rewrite.freeze` state `active=false` with the canonical decision/mode/resume as `freeze_state=lifted` (no G7 reason), keeps the pre-lift `active=true` check strict, and fails closed on missing/mismatched/unreadable freeze facts; once lifted, `lift_gates` reports `verdict=LIFTED`, `go=false`, `lifted=true`, `freeze_state=lifted` so the 2027-01-15 re-audit does not present the lift gates as still `GO` (`system/agentsctl/track4_onweek.py:2554-2604`, `:3330-3355`).

Known historical canary anomalies (2026-12-26/27 supervisor-stall gaps, not
flag/rollback or canary mismatches): before the durable fix, zero-LLM
scheduler jobs ran synchronously in the supervisor main loop. The
`metrics-v2-shadow` canary's legacy+v2 7-day snapshots each ran six `events`
queries planned as `SCAN events` (no `events(type)` index; 7-day retention is
the whole ~1GB table), so cold/contended I/O stalled the loop 14-26 minutes
and skipped 15m slots. The first three metrics canary gaps are
`2026-12-26T12:30:27Z -> 2026-12-26T13:01:20Z` (1853s) and
`2026-12-26T16:15:28Z -> 2026-12-26T17:01:09Z` (2741s); the first panel static
canary gap is `2026-12-26T16:16:24Z -> 2026-12-26T17:01:11Z` (2687s) (the
12:31:30Z -> 13:01:22Z panel gap, 1792s, is under the 30m threshold). Six
later windows of the same pre-fix class sit in the fixed window (builds
aa3139b, 8806af4 and 53e475f all pre-date the a29174e release; every row is
`flag=on` matched=true with 0 errors/differences): metrics
`2026-12-26T23:00:26Z -> 2026-12-26T23:33:56Z` (2010s),
`2026-12-27T02:00:31Z -> 2026-12-27T02:36:36Z` (2165s) and
`2026-12-27T05:00:35Z -> 2026-12-27T05:43:08Z` (2553s); panel static
`2026-12-26T23:01:25Z -> 2026-12-26T23:34:23Z` (1978s),
`2026-12-27T02:02:10Z -> 2026-12-27T02:36:53Z` (2083s) and
`2026-12-27T05:01:32Z -> 2026-12-27T05:43:37Z` (2525s). One further metrics
window, `2026-12-27T06:00:42Z -> 2026-12-27T07:25:17Z` (5075s), is attributed
in run_179836040185237bd08 (#1699): the off-loop `sched_metrics_v2_shadow`
job exceeded its 600s `AGENTS_SCHED_JOB_TIMEOUT` on four slots during a
06:15-07:25Z host/DB contention window and was killed, the 07:15Z slot
completing at 07:25:17Z; all five v2 flags stayed on and every row is
`flag=on` `matched=true` with 0 errors (no canary mismatch). That is a
post-a29174e scheduler-job deadline defect fixed by the per-job 840s deadline
in #1699, and only this exact observed window is waived. A second metrics
window, `2026-12-27T13:00:24Z -> 2026-12-27T13:52:18Z` (3114s), is attributed
in run_1798382869696d7e448: the 13:15:31Z and 13:30:19Z `sched_metrics_v2_shadow`
slots were killed at the 840s per-job deadline while an unbounded busy-retry
waited on a held WAL read-mark; the 13:45:20Z slot completed at 13:52:18Z.
Every in-window row is `flag=on` `matched=true` with 0 errors; `metrics_shadow`
now bounds its waits inside the deadline and only this exact observed window
is waived. Two further metrics windows are waived by exact pair: the
pre-deploy `2026-12-27T15:15:25Z -> 2026-12-27T15:51:51Z` gap (2186s, 15:30:39Z
slot on build 0c97ac1 killed at 15:44:52Z after 842.9s with no row; 15:45:36Z
retry on bdd38f5 logged at 15:51:51Z) and the post-deploy
`2026-12-27T16:00:23Z -> 2026-12-27T16:45:28Z` gap (2705s, 16:18:40Z dispatch
killed by `schedule.timeout` at 16:33:10Z after 859.9s during the 16:16-16:18Z
database-is-locked contention; 16:45:23Z dispatch logged at 16:45:28Z, residual
bounded-wait follow-up). All in-window rows remain `flag=on` and `matched=true`
with 0 errors. Gate handling: the Step 4 script in
`docs/rewrite-parity-audit-readiness.md` waives only these exact intervals via
`KNOWN_STALL_GAPS`; the re-run gate must still show zero unwaived gaps >30m.
Two exact `metrics_v2` rows are separately waived as false positives under the
same literal-canary policy by the main ruling on the accepted G4 condition-1
triage (`msg_17984351156975044c5`, 2026-12-28): `2026-12-27T23:27:28Z`
(snapshot-deadline LockTimeoutError, 726.5s vs `SNAPSHOT_BUDGET_SECONDS` 720;
legacy raised at the deadline so v2 never ran, divergence impossible) and
`2026-12-28T05:00:25Z` (deliverables filesystem race: merge-intent.jsonl for
Qwarkster/towerrpg#4 landed at 05:00:22Z between legacy and v2 reads of
`deliverables()`, 101 vs 102 merges). `track4_onweek.py` waives only those
exact rows and signatures via `KNOWN_CANARY_FALSE_POSITIVES` (the Step 4
script carries the same `KNOWN_FALSE_POSITIVES` pairing), and the durable fix
freezes the deliverables inputs once per snapshot pair in
`metrics_shadow.build_record` so concurrent merges cannot produce an unmatched
pair again.
`track4_onweek.py` carries the same thirteen exact intervals as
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
That 2027-01-01T13:15:00Z tick has fired (`ok=true`, `eligible=true`, `drift=[]`)
and the G5 retirement re-audit is recorded green in sec 3a; `ops` completed the
per-flag seven-day `on` evidence and deletion-scope refresh, and `reviewer`
runs the G4 parity audit on lift day. `rewrite.freeze` is set
`active=false` (shared fact, keeping decision/mode/resume) only after both
audits are green; only then is the follow-up retirement PR / SI re-enable
eligible, with the retirement PR itself held by the G6 deferral to the
2027-01-15T13:15Z re-audit. `sched_expansion_week_verify` (2026-12-31T03:30Z)
closed the expansion window before the gate.

### Canary retirement decision list (Step 4 rehearsal, 2026-12-27)

Recorded from `docs/rewrite-retirement-step4-rehearsal-2026-12-27.md` sec 4;
anchors re-verified at origin/main `c3c4991` (`.py` edits stay in the
retirement PR):

- Keep `sched_panel_static_shadow` (`schedules.json:97-105`) and
  `sched_metrics_v2_shadow` (`schedules.json:107-115`) enabled through the
  2027-01-01T13:04:05Z gate (panel 13:04:03Z): the gate job reads both canary
  logs for full-week coverage, so deleting either row before the gate causes
  `canary_missing` / `canary_coverage_low` drift.
- Post-gate (after 2027-01-01T13:04:05Z and the gate PASS) retire both canaries
  with their legacy baselines: delete both schedule rows, `panel_shadow.py` and
  `metrics_shadow.py`, and update `test_panel_shadow.py`,
  `test_metrics_shadow.py` and `test_metrics_v2.py`. Row deletion alone errors
  exactly `test_panel_shadow.py:136`, `test_metrics_shadow.py:93-95` and
  `test_metrics_v2.py:527` (`test_shipped_schedule_arms_canary_every_15m_on_home`
  `:520-542`; it was `:477` in the rehearsal base `9678202`, shifted by #1740).
  Module deletion adds the import/dispatch updates listed in the Step 4
  rehearsal sec 4.2.
- `sched_track4_onweek_health` (`schedules.json:177-185`) and
  `sched_track4_retirement_verify` (`schedules.json:187-197`) stay intact; their
  fields and notes are unchanged through the gate (sec 6.3).
- Retirement-PR note: `panel_shadow.py:3-6` and `metrics_shadow.py:3-6`
  docstrings still say the flag "stays off" / "stays unset/off"; leave those
  `.py` edits to the retirement PR (this Step 4 refresh is docs-only).

## 4a. On-week re-verification (2026-12-27, head `bd7f272`)

Bounded read-only Step 3 corpus differential run at the current merged head
`bd7f2720cd5d063b7be33e1cac7ceb920366396f` with all five v2 flags `on`
(`copilot.env` lines 37-41), on the fresh on-week corpus manifest
`runtime/corpus/manifest.json` `manifest_sha256`
`f28dbb82910f9d3b0fb2df49b0e5ba8e8532a0d770a7d65cf3ad70987eb23972`
(window 2026-12-19T10:32Z..2026-12-26T10:33Z, `data_through`
2026-12-26T10:33:33.963Z; counts guard 55,133 / prompt 2,263 / result 1,630):

- Guard differential (`AGENTS_GUARD_CORPUS=/home/user/projects/agents/runtime/corpus/guard.jsonl
  python3 -m unittest system.tests.test_guard_differential -v`): 5 tests OK,
  `guard differential: compared=55133 differences=0` (no skip).
- Prompt differential (`AGENTS_PROMPT_CORPUS=/home/user/projects/agents/runtime/corpus/prompt.jsonl
  python3 -m unittest system.tests.test_prompt_differential -v`): 7 tests OK,
  0 skipped; baseline cases=2202 skipped=61 sha256 `6efdef37...`; replay
  `compared=2202 identical=2202 differences=0`; recorded comparison 2,186
  compared / 2,186 classified differences / 0 unclassified.
- `./agentsctl corpus verify --json`: exit 0, `ok=true`,
  `max_age_days=8`, guard 55,133 compared / 0 differences / 0 unclassified,
  prompt baseline 2,202 replay compared / 0 replay differences / 0
  unclassified (recorded-difference 2,186 all under named sec 5 rules),
  result 1,630 compared / 0 differences / 0 unclassified,
  `harness gate: pass` (fresh, non-stale corpus).

This supersedes the pre-flip soak counts (guard 45,230 compared / 0
differences, prompt 2,009 compared / 0 differences on manifest `fa4d7d63...`)
as fresh mid-week evidence for the 2027-01-01 retirement gate. No code, flag,
`copilot.env`, `org.json`, schedule, `rewrite.freeze` or SI row changed; the
Step 3 commands in `docs/rewrite-parity-audit-readiness.md` sec 5 remain the
gate re-run.

## 5. Env edit audit trail

- **2026-12-26T02:46:54Z operator CLI-bin edit (host operator, outside an agent
  run; task `msg_1798273926802758d45` / `msg_1798258166841769434`).** Only
  `copilot.env` lines 31 changed: `AGENTS_COPILOT_BIN` from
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
  remain `on` at `copilot.env` lines 37-41, and `AGENTS_EXPANSION_PROFILE` remains
  at `copilot.env` lines 43. Because no flag changed, the seven-day clock keeps its
  start 2026-12-25T13:04:05Z (panel static 2026-12-25T13:04:03Z); no rollback
  and no canary reset.
- **Restart observed.** Supervisor started 2026-12-26T02:47:20Z pid 3555308
  build `1f51c3a` (`runtime/logs/supervisor.log` line 307719); later restarts for
  merged releases kept the env unchanged (for example 2026-12-26T08:04:09Z pid
  3962906 build `cb20329`, `runtime/logs/supervisor.log` line 307844; current
  `runtime/process.json`).
- **Reconciliation.** `system/agentsctl/track4_onweek.py` expects the
  1.0.129-base pair `044b4d58...` / `ddd7eb80...` time-bound: `044b4d58...`
  while the expansion line is present before 2026-12-31T03:30Z, and the
  post-retirement `ddd7eb80...` after it with the line removed and the five
  v2 flags removed by the retirement PR (the pre-retirement post-closeout
  value was `e998e9b1...`); the 1.0.120-base pair `33e053a5...` /
  `eee587d0...` is superseded (reverting to it is drift by design).
  `system/config/schedules.json` `sched_track4_onweek_health` note,
  `docs/rewrite-parity-audit-readiness.md` and
  `docs/behaviour-contract.md` sec 6 follow the same post-retirement pair.
  This change touches no flag, no `copilot.env` and no `rewrite.freeze`.

## 6. Retirement PR change plan (pre-retirement inventory)

Status: current change plan, owner `ops`, 2026-12-27 at `origin/main`
`6f52e90`; pre-retirement only (docs-only). No old module, flag,
`static/index.html`, `copilot.env`, `system/config/schedules.json`,
`rewrite.freeze` or SI row changes until the retirement PR runs after the
2027-01-01 gate PASS and earliest eligibility (guard/prompt/runner/metrics
2027-01-01T13:04:05Z, panel static 2027-01-01T13:04:03Z; sec 3-4).
Preconditions: the 2026-12-31T03:30Z expansion close-out is done,
`sched_track4_retirement_verify` reports eligibility at 2027-01-01T13:15Z,
`ops` refreshes the retirement re-audit (sec 1-5), `reviewer` runs the parity
audit, and `rewrite.freeze` is set `active=false` only after both audits are
green (sec 4). All line numbers below were refreshed and re-verified against
merged main `11fbfe2` on 2026-12-28 (after #1727 Step 1a, #1758, #1763 and
#1768). This section is the recorded change plan for `docs/rewrite-parity-audit-readiness.md`
sec 6 risks 4 and 6.

### 6.1 Per-flag retirement edit list

| Flag (`copilot.env`) | Old file(s) | Retirement PR edit list (path:line; keep / split / delete) | Tests | Dependency order |
|---|---|---|---|---|
| `AGENTS_GUARD_ENGINE_V2` (`copilot.env` lines 37) | `system/hooks/guard-tool.py` legacy engine; `system/agentsctl/guard_router.py` off/shadow dispatch | Keep `guard-tool.py` as the stdin/stdout hook adapter over `guard_rules.evaluate` (`guard_rules.py:2869-2937`): keep `main` (`guard-tool.py:578-594`), approval side effects `_write_pending` (`:400-429`) and `_consume_approval` (`:451-521`), rule load `_load_rules` (`:188-274`), expansion `_apply_expansion_profile` (`:175-185`). Delete legacy `evaluate` (`system/agentsctl/guard_legacy.py:1828-2006`), flag read `ROUTER_FLAG`/`ROUTER_MODES` (`:529-533`) and `_routed_evaluate` (`:553-575`); re-point `main` to `guard_rules.evaluate`. Delete `guard_router.py` (`decide` `:76-122`, flag `:30-50`, fallback `:91-102`) or collapse it to a direct call. Remove `AGENTS_GUARD_ENGINE_V2` (`copilot.env` lines 37). Keep `guard_rules.py` and the `system/config/org.json:60-67` hook entrypoint. | `test_guard_engine_v2.py`, `test_guard_approval.py`, `test_guard_rules.py`, `test_tool_guard_hook.py` updated for the no-flag path; `test_track4_onweek.py` after flag removal. | After the guard clock is 7x24h live and the gate PASS; update `guard-tool.py` before deleting `guard_router.py`; independent of panel/metrics. |
| `AGENTS_PROMPT_BUILDER_V2` (`copilot.env` lines 38) | `system/agentsctl/prompts.py` legacy builder and block producers; `system/agentsctl/prompt_router.py` off/shadow dispatch | Split the block producers and shared constants (`CACHE_BREAKPOINT` `prompt_blocks.py:25`, `OUTPUT_PATH_FINISH_NOTE` `prompt_blocks.py:29`, skill/memory rendering helpers; `prompt_blocks.py` is 2,117 lines) out of `prompts.py` into prompt-block modules; keep `prompts.build_prompt` (`prompts.py:952-1919`) only as a compatibility shim calling `prompt_builder_v2.compose`, or update callers. Update importers: `prompt_builder_v2.py:33`, `prompt_router.py:27`, `runner.py:33-34,5963-5966,6516-6539,7210-7213,7421-7444`, `project_report.py:19,127`, `eval_suite.py:50,783-786,797,835,903`, `prompt_differential.py:28`, `selfcheck.py:1039,1049-1051`. Delete legacy string composition (`prompts.py:952-1795`, router call `:1848-1855`) and the `prompt_router.py` flag/off/shadow/fallback (`:29-50,107-158`); keep `prompt_builder_v2.py` and `prompt_blocks.py`, and remove `AGENTS_PROMPT_BUILDER_V2` (`copilot.env` lines 38). | `test_prompt_builder_v2.py`, `test_prompt_limits.py`, `test_prompt_skills.py`, `test_prompt_repomap.py`, `test_prompt_differential.py`, `test_prompt_shadow_stage.py`, `test_prompt_shadow_remaining.py`, `test_track4_onweek.py`. | Split producers/constants first (v2 imports `prompt_blocks` at `prompt_builder_v2.py:33`); update callers in the same PR; delete router/flag last after clock+gate. |
| `AGENTS_RUNNER_STAGES_V2` (`copilot.env` lines 39) | `system/agentsctl/runner_stages_legacy.py` (303 lines); `system/agentsctl/runner_router.py` off/shadow dispatch | Delete `runner_stages_legacy.py`; collapse `runner_router.py` (`:30` legacy import, `:34` flag, `decide` `:97-143`) to direct `runner_stages_v2` calls, or delete the router and call `runner_stages_v2` at the 12 call sites (`runner.py:588,4226,7472,8035,8156,8460,8614,8718,8728,8785,8987,9000`). Keep `runner.py`, `context_budget.py`, `result_guard.py`, `stop_policy.py` (their later split is a separate refactor). Remove `AGENTS_RUNNER_STAGES_V2` (`copilot.env` lines 39). | `test_runner_stages_v2.py`, `test_track4_onweek.py`. | Delete legacy only with router/flag removal after clock+gate; no change to sibling modules. |
| `AGENTS_METRICS_V2` (`copilot.env` lines 41) | `system/agentsctl/metrics.py` legacy snapshot; `system/agentsctl/metrics_router.py` off/shadow dispatch; `system/agentsctl/metrics_shadow.py` dual-compute canary | Split the shared helpers/constants (`metrics_v2.py:22-62` imports about 40 symbols) and rendering (`metrics_shared.py:2528-2676` `render_prometheus`) out of `metrics.py` into a shared module (risk 3 item, queued `msg_1798364173110bb172d`, stays retirement-PR scope); re-point `metrics_v2.py:22-62`, `runner.py`, `hooks.py:845,889`, `corpus.py:29`, `low_power.py:163`, `task_budget.py:68`, `web.py:1100`, `cli.py:9722`, `system/hooks/run-start.py:103`, `project_report.py:253`; then delete legacy `metrics.snapshot` (`metrics.py:273-1106`) and `metrics_router.py` flag/off/shadow (`:32-39,99-154`), calling `metrics_v2.snapshot` directly. Retire the dual-compute canary `metrics_shadow.py` (288 lines at `origin/main` `b0726c6`, `build_record` `:145-232`, `run` `:235-288`; it was 267 lines at `11fbfe2`, 253 at `c3c4991` and 115 at `6f52e90`) and `sched_metrics_v2_shadow` (`schedules.json:107-115`) with the legacy snapshot, or rewrite it split-only; remove `AGENTS_METRICS_V2` (`copilot.env` lines 41). | `test_metrics_v2.py`, `test_metrics_shadow.py`, `test_metrics.py`, other `test_metrics_*.py`, `test_track4_onweek.py`, `test_scheduler_jobs.py`. | Helper split before legacy snapshot deletion; canary/schedule retire only after the gate (on-week canary rows are needed through 2027-01-01T13:04:05Z); router/flag last. |
| `AGENTS_PANEL_STATIC_V2` (`copilot.env` lines 40) | `system/agentsctl/static/index.html` (25,731 lines at `b0726c6`; 21,918 at `c65eb30`); `panel_router.py` off branch; `web.py` legacy read/off branch; `panel_shadow.py`; `panel_drift.py` | Change every risk 4 touchpoint in 6.2 together with deleting `static/index.html`; make `panel_router` split-only (remove `flag_mode` `:49-57`, `uses_split_assets` `:60-62`, `legacy_reachable` `:65-67`, legacy docstring `:1-17`); retire `panel_shadow.py` with `sched_panel_static_shadow`, or rewrite it split-only; re-point `panel_drift`/`selfcheck` to the split shell; update `docs/behaviour-contract.md` sec 13 legacy wording in the retirement PR (risk 5 PR #1705 fixes the current drift); remove `AGENTS_PANEL_STATIC_V2` (`copilot.env` lines 40). | `test_panel_split.py`, `test_static_index.py`, `test_web_panel_static.py`, `test_web_answer.py`, `test_panel_shadow.py`, `test_panel_drift.py`, `test_core.py`, and the other legacy-index test readers named in 6.2. | All risk 4 files change together with deleting `static/index.html`; after the panel clock is 7x24h live (2027-01-01T13:04:03Z) and the gate PASS; delete the files together in one PR. |

`AGENTS_EXPANSION_PROFILE` is a trial flag, not a retirement target: the
2026-12-31T03:30Z close-out removes its line (`copilot.env` lines 43) and keeps
these five flags `on` (sec 1, readiness sec 3.6).

### 6.2 Risk 4 panel touchpoint verification at `11fbfe2`

All six cited touchpoints are present at the cited lines; the legacy
`static/index.html` still exists and is read at import today.

| Touchpoint at `11fbfe2` | Current behavior | Retirement PR change | Tests that prove it |
|---|---|---|---|
| `system/agentsctl/web.py:42-43` | `STATIC_DIR` and `INDEX_HTML = (STATIC_DIR / "index.html").read_text(...)` run at import; deleting the file without this edit breaks web startup even with the flag `on`. | Delete `INDEX_HTML` (and `STATIC_DIR`, used only at `:42-43,452,1073`) so import reads no legacy file. | Import/boot under `test_web_panel_static.py` plus a test that `/` serves the split shell with `static/index.html` absent. |
| `system/agentsctl/web.py:448-458` (`index_html`), `:1045-1076` (split/off branch) | `index_html` reads legacy `static/index.html` with `INDEX_HTML` fallback; `:1062-1076` is the off branch (`/` -> `index_html` `:1066`; `/static/index.html` raw bytes `:1069-1076`). | Delete `index_html`; make the split branch (`:1045-1061`) unconditional (drop `uses_split_assets()` `:1045`); delete the off branch; `/static/index.html` stays 404 (on-mode contract). | `test_web_panel_static.py`: on-mode tests `:106-143`, `:153-158`; delete/update off tests `:79-104`, `:145-151`. `system/tests/test_web_answer.py:668-715` legacy route tests become 404 or retire. |
| `system/agentsctl/panel_shadow.py:267,278` (also `:135-137`) | `build_record` reads `web.index_html(path)` (`:267`) and raw `panel_router.STATIC_DIR / "index.html"` (`:278`); routes model legacy `/static/index.html` (`:135-137`). | Retire `panel_shadow.py`, `test_panel_shadow.py`, `scheduler.py:24,455-458` dispatch and the `sched_panel_static_shadow` row (`schedules.json:97-105`) with the legacy baseline, or rewrite as a split-only check; if the stage is removed, update `shadow.py:38,50` and `system/tests/test_panel_shadow.py:34,40,57,117`. | `test_panel_shadow.py` after retirement/rewrite; `test_track4_onweek.py` if the schedule row changes. |
| `system/agentsctl/panel_drift.py:29,98-101` (also `:31,79` `DEFAULT_STATIC`) | `REPO_PATH = "system/agentsctl/static/index.html"` and `DEFAULT_STATIC` read the legacy file; `check` (`:70-124`) compares served bytes against `origin/main:<REPO_PATH>`. | Re-point `REPO_PATH` and `DEFAULT_STATIC` to `system/agentsctl/static/panel/index.html` (split shell), keep the `in_sync`/`behind`/`unknown` contract and `FIX`; update module docstring `:1-18`. | `test_panel_drift.py` with `REL` (`:19`) changed to the split shell path; `test_selfcheck.py:127` keeps `panel_origin`. |
| `system/agentsctl/selfcheck.py:273-288` (`_check_panel_origin`; called `:1206`) | Docstring says `static/index.html`; delegates to `panel_drift.check` and reports `panel_origin`. | Update docstring/wording to the split shell `static/panel/index.html`; keep the check and its `panel_origin` name/behavior. | `test_selfcheck.py:115-130` (`panel_origin` in the check list) and `test_panel_drift.py`. |
| `system/tests/test_panel_split.py:72-88` (also `:30,51,66-70`) | `test_legacy_index_is_still_present_for_d2_retirement` asserts `<script>`/`<style>` in `LEGACY_INDEX`; `setUp` reads `LEGACY_INDEX` (`:51`) and `test_split_assets_reassemble_the_legacy_panel_exactly` (`:72-88`) compares split assets to legacy. | Delete `LEGACY_INDEX` (`:30`), `self.legacy` (`:51`), the legacy-present test (`:66-70`) and the legacy reassembly test (`:72-88`); keep asset size/order/boot tests and update module docstring `:3-6`. | `test_panel_split.py` (remaining tests). |
| `system/tests/test_static_index.py:23` (read at `:83,6546,7887,9472,13972,14032,15080,16220,16221,16372,16373,16489,17127,17148,17369,17594,18330,18331,18513,18514,18635,18793,18794`) | The legacy-shell suite reads `static/index.html` as one file. | Port the suite to the split source (`static/panel/index.html` plus `panel.css` and split JS assets; block-slicing helpers use the split files), or retire cases covered by `test_panel_split.py`; never leave `INDEX` pointing at the deleted file. | `test_static_index.py` after port; `test_panel_split.py` for the split invariants. |

Other `static/index.html` readers that must re-point or retire in the same
PR (re-verified at `11fbfe2`): `test_web_panel_static.py:81,96,99,156,158`,
`system/tests/test_web_answer.py:668-715`, `system/tests/test_core.py:12517` (`web.INDEX_HTML`),
`system/tests/test_panel_shadow.py:34,40,57`, `test_panel_drift.py:19`, `test_help.py:23`,
`test_notes_panel.py:45`, `test_panel_boot.py:18`,
`test_panel_containers.py:20`, `test_tools_panel.py:46`,
`test_project_services_panel.py:47`, `test_dock_adjacent_drop.py:25`,
`test_dock_drop_bands.py:27`, `test_mobile_panel_selection.py:26`,
`test_panel_selection.py:60`, `test_send_project_picker.py:34-36`, and the
standalone screenshot helpers under `system/tests/` that name the same path.
Run `grep -rn "static/index.html\|INDEX_HTML\|index_html" system` at PR time
and resolve every hit before deleting the file.

### 6.3 Risk 6 schedules stale wording and exact retirement-PR replacement

Verified at `6f52e90`, re-verified at origin/main `c3c4991` and merged main `11fbfe2` in
`system/config/schedules.json` (394 lines at `origin/main` `b0726c6`). Only the
two canary notes `:104` and `:114` and the three date-guarded 2026-12-25
verifier notes/bodies `:128-129`, `:143-144`, `:158-159` carry pre-flip
"stays off/stays shadow" wording. In the retirement PR replace the quoted
sentence in each with the replacement wording below; the three body sentences
include the marker-preserving trailing clause validated in the Step 4 rehearsal
(`docs/rewrite-retirement-step4-rehearsal-2026-12-27.md` sec 2.2/2.3) so the
existing test markers (`do NOT flip any flag`, `rewrite.freeze`) stay green; do
not land the verbatim audit wording without that clause or update the marker
assertions in the same PR. If that PR deletes a dual-compute canary row with
its legacy module (the post-gate decision in sec 4), delete the schedule row
instead of leaving the stale sentence (never leave "stays off").

- `sched_panel_static_shadow` note (`:104`): replace "AGENTS_PANEL_STATIC_V2 stays off; the canary changes no served response." with "AGENTS_PANEL_STATIC_V2 is on since 2026-12-25T13:04:03Z (`copilot.env` lines 40); post-flip rows record flag=on matched=true and the canary changes no served response."
- `sched_metrics_v2_shadow` note (`:114`): replace "without setting AGENTS_METRICS_V2" with "independent of the router flag (on since 2026-12-25T13:04:05Z, `copilot.env` lines 41)" and replace "AGENTS_METRICS_V2 stays off; the canary changes no metrics response." with "AGENTS_METRICS_V2 is on since 2026-12-25T13:04:05Z; post-flip rows record flag=on matched=true and the canary changes no metrics response."
- `sched_track4_soak_verify` note (`:128`): replace "Verification only; flags stay as they are and main performs any flip after the report." with "Verification only; this 2026-12-25T09:17Z tick ran before the flip with guard/prompt/runner shadow and panel off; main flipped all five v2 flags on at 2026-12-25T12:53:32Z (live 13:04:03Z/13:04:05Z)." Body (`:129`): replace "This tick is verification only: do NOT flip any flag on and do NOT edit copilot.env, org.json, schedules.json, rewrite.freeze or runtime DB; main performs the flip after the report." with "Historical one-shot tick (fired 2026-12-25T09:17Z before the 2026-12-25T12:53:32Z flip): it flipped no flag; AGENTS_GUARD_ENGINE_V2=AGENTS_PROMPT_BUILDER_V2=AGENTS_RUNNER_STAGES_V2=shadow and AGENTS_PANEL_STATIC_V2 absent/off at the tick, and main flipped all five v2 flags on at 2026-12-25T12:53:32Z (live 13:04:03Z/13:04:05Z). The tick's instruction was do NOT flip any flag and it did not edit copilot.env, org.json, schedules.json, rewrite.freeze or the runtime DB." and replace "Steps: (1) Confirm flags are still shadow in `copilot.env`: `AGENTS_GUARD_ENGINE_V2=shadow`, `AGENTS_PROMPT_BUILDER_V2=shadow`, `AGENTS_RUNNER_STAGES_V2=shadow` (not `on` or `off`), `AGENTS_EXPANSION_PROFILE=track3-expansion-2026-12` (the ops-owned Track 3 phase 6 one-week shadow window, not `off`/`baseline`), and `AGENTS_PANEL_STATIC_V2` is absent/off." with "Steps (historical record): (1) Record that at this tick `AGENTS_GUARD_ENGINE_V2=shadow`, `AGENTS_PROMPT_BUILDER_V2=shadow`, `AGENTS_RUNNER_STAGES_V2=shadow`, `AGENTS_EXPANSION_PROFILE=track3-expansion-2026-12`, and `AGENTS_PANEL_STATIC_V2` was absent/off."
- `sched_panel_static_soak_verify` note (`:143`): replace "Verification only; the flag stays off and main decides any flip after the report." with "Verification only; this 2026-12-25T01:30Z tick ran before the flip with AGENTS_PANEL_STATIC_V2 absent/off; main flipped all five v2 flags on at 2026-12-25T12:53:32Z (panel live 13:04:03Z)." Body (`:144`): replace "This tick is verification only: do NOT flip any flag on and do NOT edit copilot.env, org.json, schedules.json, rewrite.freeze or the runtime DB; main decides any flip after the report." with "Historical one-shot tick (fired 2026-12-25T01:30Z before the 2026-12-25T12:53:32Z flip): no flag was flipped; `AGENTS_PANEL_STATIC_V2` was absent/off at the tick and all five v2 flags are on since 2026-12-25T12:53:32Z (panel live 13:04:03Z). The tick's instruction was do NOT flip any flag and it did not edit copilot.env, org.json, schedules.json, rewrite.freeze or the runtime DB." and replace "Steps: (1) Confirm `AGENTS_PANEL_STATIC_V2` is still absent/off in `copilot.env`, and confirm the served build stamp matches the canary rows' `build_stamp` (report both exact values)." with "Steps (historical record): (1) Record that `AGENTS_PANEL_STATIC_V2` was absent/off in `copilot.env` at the tick, and confirm the served build stamp matches the canary rows' `build_stamp` (report both exact values)."
- `sched_metrics_v2_soak_verify` note (`:158`): replace "Verification only (zero-LLM); AGENTS_METRICS_V2 stays unset/off and main decides any flip after the report." with "Verification only (zero-LLM); this 2026-12-25T11:15Z tick ran before the flip with AGENTS_METRICS_V2 unset/off; main flipped all five v2 flags on at 2026-12-25T12:53:32Z (metrics live 13:04:05Z)." Body (`:159`): replace "This tick is verification only (zero-LLM): do NOT flip any flag on and do NOT edit copilot.env, system/config/org.json, schedules.json, rewrite.freeze or the runtime DB; main decides any flip after the report." with "Historical one-shot tick (fired 2026-12-25T11:15Z before the 2026-12-25T12:53:32Z flip; zero-LLM): no flag was flipped; `AGENTS_METRICS_V2` was unset/off at the tick and all five v2 flags are on since 2026-12-25T12:53:32Z (live 13:04:05Z). The tick's instruction was do NOT flip any flag and it did not edit copilot.env, system/config/org.json, schedules.json, rewrite.freeze or the runtime DB." and replace "Steps: (1) Confirm `AGENTS_METRICS_V2` is still unset/off in `copilot.env` and report its state." with "Steps (historical record): (1) Record that `AGENTS_METRICS_V2` was unset/off in `copilot.env` at the tick and report its state."

On-week rows stay accurate and are not rewritten to off wording:
`sched_track4_onweek_health` (`:177-185`, `job: track4-onweek-verify`,
`every: 6h`, home, low) and `sched_track4_retirement_verify` (`:187-197`,
same job, `cron: 15 13 1 1 *`, UTC, date guard 2027-01-01) already carry the
on-state clock starts (panel 2026-12-25T13:04:03Z, others 13:04:05Z), the
`044b4d58...` / `e998e9b1...` env pair and the earliest dates; keep their
fields and notes through the 2027-01-01T13:15Z gate
(`system/tests/test_track4_onweek.py:1368-1512` asserts their fields; was
`:1151-1287` at `9e28a05`, `:884-938` at `fbc6d46`); the retirement PR's
note update on the health row records the post-retirement `ddd7eb80...` sha.
Step 5 rehearsal (`docs/rewrite-retirement-step5-rehearsal-2026-12-27.md`
sec 3.5/3.7): when the retirement PR removes the five flags from
`copilot.env`, `track4_onweek.py:99-105,121-128` (`FLAG_SPECS`, env sha) no
longer matches: update `track4_onweek.py` (`LIVE_START_BY_STAGE` historical,
empty `flags` map, `POST_CLOSEOUT_ENV_SHA256` `ddd7eb80...`, dead
`EXPECTED_ENV_SHA256_BY_MODE` deleted), set `sched_track4_onweek_health`
(`:177-185`) `enabled: false` after the gate with the retirement record in
its note, and keep `sched_track4_retirement_verify` (`:187-197`) completely
unchanged as the 2027-01-01 historical record. `enabled: false` is a field
change, not note text: it requires editing `system/tests/test_track4_onweek.py:1380`
(`self.assertFalse(health["enabled"])`; was `:1163` at `9e28a05`, `:896` at `fbc6d46`) and `:1509`
(planned state `disabled`; was `:937`), and the fixture and four flag tests the
plan test list omits
(`system/tests/test_track4_onweek.py:43-50` `ENV_LINES`, `:605-621`, `:623-644`,
`:646-666`, `:1328-1362` with `V2_FLAGS` assertion `:1344`; the env-sha and
time-bound tests `:1137-1165` and `:1167-1224` already in the plan list also need
their flag-flip blocks updated per Step 5 sec 3.5 6e/6f). Note/body changes do
not alter `test_shipped_schedules_and_loader` (`system/tests/test_track4_onweek.py:1368-1512`)
for note text; the body trailing clauses preserve the
`do NOT flip any flag` and `rewrite.freeze` markers asserted at
`system/tests/test_panel_shadow.py:151-152,176` and `system/tests/test_metrics_v2.py:574` (was `:524` at
`9678202`, shifted by #1740). If a canary row is deleted post-gate (sec 4),
update `system/tests/test_panel_shadow.py:136-140,185`, `system/tests/test_metrics_shadow.py:87-107`
(canary lookup `:93-95`) and `system/tests/test_metrics_v2.py:520-542` (canary lookup `:527`; was
`:470-492,:477` at `9678202`).

### 6.4 Dependency order and limits

One retirement PR (or stacked PRs in this order): (1) land the prompt
block-producer split, the `guard-tool.py` adapter split and the `metrics.py`
helper/rendering split (risk 3, queued `msg_1798364173110bb172d`) first,
keeping the on path and tests green; (2) apply every risk 4 file change in
6.2 together with deleting `system/agentsctl/static/index.html` and the
`panel_router.py` off branch (no partial delete: `web.py:42-43` reads the
file at import); (3) delete the legacy flag branches/fallbacks and the five
flag lines in `copilot.env` lines 37-41; (4) refresh the stale schedule notes and
bodies per 6.3 and retire or rewrite the dual-compute canaries with their
schedules; (5) update `track4_onweek.py`/`test_track4_onweek.py` for the
post-retirement env per Step 5 (`LIVE_START_BY_STAGE` historical, empty
`flags` map, `POST_CLOSEOUT_ENV_SHA256` `ddd7eb80...`; fixture `:43-50` and
flag tests `:605-621`, `:623-644`, `:646-666`, `:1328-1362` plus `:1137-1165`,
`:1167-1224`) and set `sched_track4_onweek_health` (`:177-185`) `enabled: false`
after the gate, which requires editing `test_track4_onweek.py:1380/:1509`
(field assertion, not note text) and keeping `sched_track4_retirement_verify`
(`:187-197`) unchanged; (6) fix remaining
doc/contract traces (`docs/behaviour-contract.md` sec 13; risk 5 PR #1705
covers the current drift). Limits: this plan edits no code, flag,
`schedules.json` or `copilot.env`; it records the verified inventory at
`6f52e90` only. `docs/rewrite-parity-audit-readiness.md` sec 6 risks 4 and 6
point here; neither risk is fixed or deleted until the retirement PR lands.
