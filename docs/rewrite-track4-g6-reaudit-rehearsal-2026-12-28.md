# Track 4 G6 deferred retirement re-audit dry run (2027-01-15T13:15Z)

Status: current rehearsal report, owner `ops`, 2026-12-28 at `origin/main`
`2a3d33e01a3a887303361d873b96d5922e44c3d8` (#1802). Docs-only: no flag,
`copilot.env`, `system/config/org.json`, `system/config/schedules.json`,
`rewrite.freeze`, SI row or code/test changed. Task: `msg_1798499294950fcfb33`.
Anchor refresh 2026-12-30 at `origin/main` `9e28a05` (docs-only, pre-gate;
post-#1856/#1857): `sched_track4_retirement_reaudit` `:187-201` (was
`:175-189`; schedule note `:174-186` `sched_track4_retirement_verify` and
`:202-216` `sched_track4_g5_reaudit`), `_check_expansion` `:1089-1275` (was
`:747`), `verify` `:2279-2352`, `_report_message` `:2600-2649`, `run`
`:2652-2678`, `test_shipped_schedules_and_loader` `:1151-1287` (was
`:954-1008`); no code, flag, config, `rewrite.freeze`, SI row or gate
changed.

Summary: the one-shot `sched_track4_retirement_reaudit` row is armed at
`2027-01-15T13:15:00Z`, cannot fire before that date, and its guard exits 0
only on 2027-01-15 UTC (exit 1 today). A throwaway fixture fired the task
through `scheduler.fire_due` into one `ops` task message with the row subject,
body, normal priority, idempotency key and `outside_window` refs. Every body
step is executable read-only at `2a3d33e`; verdict **PASS** with one
non-blocking test gap and anchor corrections below.

## 1. Method and validation base

- Base tree: `origin/main` `2a3d33e` (worktree HEAD equal). Throwaway fixture
  under `runtime/tmp/g6-rehearsal-*` and `runtime/tmp/si006-rehearsal-*`,
  removed after each run. Live files were read only; the live schedules row
  kept `next_run=2027-01-15T13:15:00Z`, `last_run=NULL`, `enabled=1` and its
  spec unchanged (`./agentsctl schedules --json` seeds the row in place, so
  only `updated_at` is refreshed).
- Simulated clock: `sitecustomize.py` in the fixture honoured
  `AGENTS_FAKE_NOW` for the exact guard command subprocess and for
  `scheduler.fire_due`; no live file was written.
- Tests at `2a3d33e`: `TMPDIR=/tmp python3 -m unittest
  system.tests.test_track4_onweek system.tests.test_scheduler_jobs` ->
  `Ran 56 tests in 2.097s` / `OK`.
- Live state check: `rewrite.freeze` `active=true; ... mode=rewrite-slices;
  resume=Track 4`; backlog `ready=0`, `SI-221` `in_progress`, `SI-006`
  `gated 2027-01-15`; `./agentsctl backlog doctor --json` `ok=true`,
  `findings=[]`.

## 2. Schedule, cron, guard and dispatch validation

### 2.1 Row and loader

- `system/config/schedules.json:187-201` `sched_track4_retirement_reaudit` (was `:175-189`):
  `agent: ops`, `cron: 15 13 15 1 *`, `tz: UTC`, `location: home`,
  `outside_window: true`, `enabled: true`, `type: task`, `priority: normal`,
  `subject: Track 4 G6 deferred retirement re-audit (2027-01-15T13:15Z)`,
  `guard: ... date(2027,1,15) ...`, no `job` field (task path, not a zero-LLM
  job).
- Live `./agentsctl schedules --json` row: `id=sched_track4_retirement_reaudit`,
  `agent=ops`, `next_run=2027-01-15T13:15:00Z`, `last_run=None`, `enabled=1`,
  `state=scheduled`. `Org.load` + `schedule_store` (`schedule_store.py:150`,
  `:172`, `:209`) returned the same spec.

### 2.2 Cron, guard and next_run proof

- `scheduler.cron_next` (`scheduler.py:177`) and `next_fire` (`:223`) on
  `15 13 15 1 *` UTC: `2026-12-27T23:59:59Z -> 2027-01-15T13:15:00Z`;
  `2026-12-28T00:00:00Z -> 2027-01-15T13:15:00Z`;
  `2027-01-01T13:15:00Z -> 2027-01-15T13:15:00Z`;
  `2027-01-14T13:15:00Z -> 2027-01-15T13:15:00Z`;
  `2027-01-15T13:14:59Z -> 2027-01-15T13:15:00Z`;
  `2027-01-15T13:15:00Z -> 2028-01-15T13:15:00Z`;
  `2027-01-15T13:15:01Z -> 2028-01-15T13:15:00Z`;
  `2027-01-16T13:15:00Z -> 2028-01-15T13:15:00Z`.
- Enumerating `cron_next` from `2026-12-28T00:00:00Z` through
  `2027-01-14T23:59:59Z`: `[]` (no earlier fire). `scheduler.plan` at
  `2026-12-28T18:00Z` returned `state=scheduled`,
  `next_run=2027-01-15T13:15:00Z`.
- Exact guard command at the real clock (2026-12-28): exit `1`.
- Guard sweep through `scheduler._run_guard` (`scheduler.py:393-417`) under
  the fake clock: `2026-12-28T18:00Z exit 1`, `2026-12-31T13:15:01Z exit 1`,
  `2027-01-01T13:15:00Z exit 1`, `2027-01-14T23:59:59Z exit 1`,
  `2027-01-15T00:00:00Z exit 0`, `2027-01-15T13:15:01Z exit 0`,
  `2027-01-15T23:59:59Z exit 0`, `2027-01-16T00:00:00Z exit 1`,
  `2028-01-15T13:15:00Z exit 1` - only 2027-01-15 passes.
- Throwaway fixture (only this schedule in the temp store): `fire_due`
  (`scheduler.py:883`) at `2026-12-28T18:00:00Z` and `2027-01-14T23:59:59Z`
  returned `fired=[]` (`next_run` unchanged, no audit); at
  `2027-01-15T13:15:01Z` with the guard passing it enqueued one message
  (`msg_...`), updated `last_run=2027-01-15T13:15:00Z`,
  `next_run=2028-01-15T13:15:00Z`; a second `fire_due` at the same instant
  returned `fired=[]` (idempotent).
- Misarmed-date proof (guard alone blocks other days): with `next_run` forced
  to `2026-12-31T13:15:00Z` at `2026-12-31T13:15:01Z` -> no message, audit
  `schedule.skipped` with `exit=1`, rearmed `2027-01-15T13:15:00Z`; with
  `next_run=2028-01-15T13:15:00Z` at `2028-01-15T13:15:01Z` -> no message,
  `schedule.skipped` `exit=1`, rearmed `2029-01-15T13:15:00Z`.

### 2.3 Dispatch fields reach the message path

`fire_due` (`scheduler.py:1048-1072`, `Envelope.from_dict` at `:1058`) created
one row: `sender=scheduler`, `recipient=ops`, `type=task`,
`subject=Track 4 G6 deferred retirement re-audit (2027-01-15T13:15Z)`,
`priority=1` (normal, `models.py:81`), `idempotency_key=
sched_track4_retirement_reaudit:2027-01-15T13:15:00Z`, `refs=
{"schedule_id":"sched_track4_retirement_reaudit","outside_window":true}`,
body prefix `Track 4 G6 deferred retirement re-audit` (2304 chars). The guard
was executed for the row; the task path is taken because the row has no
`job` field and no `project` (`scheduler.py:1036-1072`). This is
lift-timeline step 11 (`docs/rewrite-track4-lift-decision-packet.md:52`).

### 2.4 Test gap

`system/tests/test_track4_onweek.py:1151-1287`
(`test_shipped_schedules_and_loader`; was `:954-1008`) asserts only
`sched_track4_onweek_health` and `sched_track4_retirement_verify` (fields,
guard `date(2027,1,1)`, `next_fire`); `grep -rn
"sched_track4_retirement_reaudit\|sched_track4_g5_reaudit" system/tests
system/agentsctl` returned no hit, and `test_scheduler_jobs.py` does not
mention either row. No test guards the re-audit row's cron/guard/next_fire
or task dispatch fields. Follow-up (not a blocker): extend
`test_shipped_schedules_and_loader` for both one-shots (guard date, next_fire
`2027-01-15T13:15:00Z`, type task, no `job`).

## 3. Body step 1: live week-on evidence at 2a3d33e

`./agentsctl track4 onweek --json` at `2026-12-28T23:10:51Z` exited `1`
(read-only; `cli.py:9788-9811`):
- `ts=2026-12-28T23:10:51Z`, `ok=false`, `eligible=false`,
  `flags_eligible=false`, `clock_eligible=false`,
  `drift=["canary_coverage_low:metrics_v2"]` - the expected pre-closeout
  sawtooth, not a mismatch. `env.sha_mode=expansion`,
  `env.expected_mode=expansion`, `env.sha256_ok=true`,
  `env.expected_sha256=044b4d58...`; all five flags `mode=on` with live
  starts guard/prompt/runner/metrics `2026-12-25T13:04:05Z` and panel static
  `2026-12-25T13:04:03Z`, `eligible=false` (clock not complete).
- `expansion.status=pending`, `after_row_pending=true`, `satisfied=false`,
  window `until=2026-12-31T03:15:00Z`, `verify_at=2026-12-31T03:30:00Z`,
  `schedule_ok=true`, `window_ok=true` (`_check_expansion`
  `track4_onweek.py:1089-1275`; schedule row `schedules.json:149-163`).
- `canaries.metrics_v2`: `ok=false` only on coverage `rows=318 < min_rows=322`
  (`min_rows_full_week=660`, `projected_rows_at_window_end=661.55`,
  `gap_ok=true`, `errors=0`); `canaries.panel_static_v2.ok=true`.
  `shadow_static` all three `static=true`, `after_flip_rows=0`; `fallback.ok=
  true`; `supervisor.ok=true`.

Exact `runtime/usage/track4_onweek/report.json` fields the 2027-01-15 step
reads (schema `track4_onweek.py:59`, `:2279` `verify`, `:2600`
`_report_message`, `:2652` `run`): top-level `job`, `ts`, `ok`, `eligible`,
`flags_eligible`, `clock_eligible`, `earliest_retirement`, `drift`, `env`,
`expansion`, `canaries`, `shadow_static`, `fallback`, `supervisor`;
`env.{sha_mode,expected_mode,sha256_ok,sha256,expected_sha256,
expected_sha256_by_mode,expansion_profile_set,flags.<flag>.{mode,on,live_start,
earliest_eligible,eligible,clock_eligible,seconds_to_eligible},path,present}`;
`expansion.{status,satisfied,after_row_pending,window_end,verify_at,
schedule_present,schedule_ok,window_present,window_ok,profile,until,cron,
schedule_id}`; per-canary `canaries.<metrics_v2|panel_static_v2>.{ok,rows,
matched,matched_rate,errors,differences,post_flip_rows,post_flip_threshold,
flag_modes,first_ts,last_ts,undated_rows,waived_rows,coverage.{...}}`
(`_canary_coverage` `:531`); `shadow_static.<stage>.{present,rows,last_ts,
after_flip_rows,static,sha256}` (`:614`); `fallback.{ok,present,rows,
rows_since_flip,last_ts}` (`_check_router_fallback` `:648`);
`supervisor.{ok,in_window,first_ts,last_ts,lines_scanned,bytes_scanned,
tracebacks_since_flip}` (`:683`).

Expected at 2027-01-15: `env.sha_mode=post_closeout`,
`expected_mode=post_closeout`, `sha256_ok=true` with
`e998e9b12ace63d682db337fd75973328c816e431831d893ac2c0774d6fb7f3f` (only
the `AGENTS_EXPANSION_PROFILE` line removed), all five flags `on` with
unchanged live starts, `expansion.status=verified`,
`after_row_pending=false`, `satisfied=true`, `drift=[]`, canaries
`ok=true`/`gap_ok=true`. Confirm the 2026-12-31T03:30Z close-out from
`docs/behaviour-contract.md` sec 14 after row (`:901-996` section), the
close-out PR, and `runtime/usage/shadow/expansion_profile.window.json`; the
`report.json` is a single live file overwritten by each 6h
`sched_track4_onweek_health` tick, so confirm the 2027-01-01T13:15Z gate
result from the `audit` `schedule.job`/report-to-`main` message and the G5
refreshed `docs/rewrite-retirement-audit.md:140-178` as well as any current
`report.json` `ts >= 2027-01-01T13:04:05Z`, `ok=true`, `eligible=true`,
`drift=[]`.

## 4. Body step 2: flags and old modules

Commands and expected output shapes at `origin/main`:
- `grep -n 'AGENTS_.*_V2' copilot.env` -> now 5 lines
  `copilot.env:37-41` all `=on`; after retirement (Step 3) the same command
  returns no output.
- Old files named in `docs/rewrite-retirement-audit.md` sec 1-2
  (`:53-67` router-flag table rows `:57-62`; `:69-104` old-files table
  `:78-104`): check existence with
  `for f in <list>; do test -e "$f" && echo PRESENT $f || echo ABSENT $f; done`.
  At `2a3d33e` observed `PRESENT` for every deletion target and kept module:
  `system/agentsctl/config.py` (2336), `scheduler.py` (1133), `freeze.py`
  (166), `backlog.py` (1018), `system/hooks/guard-tool.py` (598),
  `guard_rules.py` (2644), `prompts.py` (1913), `runner.py` (9773),
  `runner_stages_legacy.py` (303), `context_budget.py` (2207),
  `result_guard.py` (671), `stop_policy.py` (724), `cli.py` (12505),
  `metrics.py` (3211), `web.py` (2498), `static/index.html` (21928),
  `guard_router.py` (122), `guard_legacy.py` (1882), `prompt_router.py` (158),
  `runner_router.py` (332), `metrics_router.py` (154), `metrics_shadow.py`
  (267), `panel_shadow.py` (314), plus the tests `test_router_fallback.py`
  (426), `test_metrics_shadow.py` (418), `test_panel_shadow.py` (257).
  Expected after the retirement PR (Step 2/3/6): the deletion set
  `static/index.html`, `guard_router.py`, `guard_legacy.py`,
  `prompt_router.py`, `runner_router.py`, `runner_stages_legacy.py`,
  `metrics_router.py`, `metrics_shadow.py`, `panel_shadow.py` and the three
  retired test files are `ABSENT`; kept modules (`config.py`, `scheduler.py`,
  `freeze.py`, `backlog.py`, `guard_rules.py`, `prompts.py`, `runner.py`,
  `context_budget.py`, `result_guard.py`, `stop_policy.py`, `cli.py`,
  `metrics.py`, `web.py`, `guard-tool.py`, `db.py`, `schema.sql`,
  `models.py`, `replay.py`, `corpus.py`, `equivalence.py`, `supervisor.py`,
  `inbox.py`, `worktree.py`, `memory.py`, `deviation.py`) stay `PRESENT`.

## 5. Body step 3: kickoff-or-extend decision paths

Kickoff (retirement PR per `docs/rewrite-retirement-pr-plan.md`,
`origin/main` anchors):
- Prerequisite: F12 policy
  `docs/rewrite-retirement-exception-policy.md:12-15` and `:307-327` records
  Option A confirmed by `main` (2026-12-27), `reviewer` `Verdict: approve
  5c933c5`, PR #1731 MERGED 2026-12-28T04:10Z; the retirement PR must still
  apply Option A (propagate v2 exceptions at guard/prompt/runner/metrics,
  retire `shadow.record_router_fallback` + `test_router_fallback.py`, remove
  the `guard-tool.py:593-594` swallow, delete `_check_router_fallback` and
  emit a supervisor traceback on worker crash; policy `:55-69`, `:316-326`).
- Steps 2-6 (one branch+PR for the step, `gh pr create`, no merge by `ops`):
  Step 2 `:129-218` Risk 4 panel retirement (delete `static/index.html`, make
  `panel_router.py` split-only, clean `web.py`, retire `panel_shadow.py` +
  `sched_panel_static_shadow`, re-point `panel_drift`/`selfcheck`, update
  `test_panel_split/test_static_index/test_web_panel_static/test_web_answer/
  test_core`); Step 3 `:219-253` remove the five `copilot.env:37-41` lines
  and delete legacy routers/fallbacks (`guard_router.py`, `guard_legacy.py`,
  `prompt_router.py` flag branch, `runner_router.py` +
  `runner_stages_legacy.py`, `metrics_router.py`, `metrics_shadow.py` +
  `sched_metrics_v2_shadow`, `panel_router.py` flag branch, `panel_shadow.py`
  + schedule) applying Option A; Step 4 `:254-273` refresh stale schedule
  notes per audit sec 6.3 and retire/rewrite dual-compute canaries after the
  gate (keep `sched_track4_onweek_health`/`sched_track4_retirement_verify`
  through the gate); Step 5 `:274-310` update `track4_onweek.py`/tests and
  the on-week schedule for post-retirement env (`FLAG_SPECS`/`V2_FLAGS`, sha
  `ddd7eb80...`, disable `sched_track4_onweek_health`, remove
  `_check_router_fallback`, keep `_check_supervisor_log`); Step 6 `:311-321`
  remaining doc/contract traces (contract sec 13, module map, parity audit
  readiness risks 4/6, audit panel line count).
- Cross-reference the post-retirement smoke checklist
  (`docs/rewrite-track4-post-retirement-smoke-revert-rehearsal-2026-12-28.md:
  68-169`, steps 0-8) and the no-flag revert path (`:171-255`: revert PR,
  manual `copilot.env` restore `e998e9b1...`, merge/restart, restart records,
  rollback smoke checks, clock/reset caveat).

Extend deferral (if the deletion PR is not ready or evidence is not green):
```bash
./agentsctl memory write --agent ops --scope shared \
  --key rewrite.g6.deferral-2026-12-28 \
  --value 'status=deferred; deferred_scope=retirement PR removing the five v2 router flags (AGENTS_GUARD_ENGINE_V2, AGENTS_PROMPT_BUILDER_V2, AGENTS_RUNNER_STAGES_V2, AGENTS_PANEL_STATIC_V2, AGENTS_METRICS_V2) and the old modules named in docs/rewrite-retirement-audit.md sec 1-2; re-audit=<NEW-UTC-DATE>T13:15Z; owner=main; basis=docs/rewrite-si-loop-readiness-audit.md Condition 2(b); recorded=2027-01-15; previous_re-audit=2027-01-15T13:15Z'
```
Then edit the G6 note (`docs/rewrite-retirement-audit.md:125-138`) with the
new date and record the extension in a docs-only PR on an `agent/ops/` branch
(`git checkout --no-track -b agent/ops/<slug> origin/main`, edit, commit,
`gh pr create`). If a fresh one-shot is needed, update the
`sched_track4_retirement_reaudit` row in `system/config/schedules.json` (new
date in `cron` and the `date(YYYY,M,D)` guard, `next_run` reseeded) in the
same PR; re-run the cron/guard checks above for the new date. Report to `main`
via `next_actions` (type `report`, subject `Track 4 G6 deferred retirement
re-audit verdict 2027-01-15T13:15Z`).

## 6. Body step 5: SI-006 restore path rehearsal

- Live row `org/SELF-IMPROVEMENT.md:235`: `| SI-006 | comms | Weekly digest...
| S | gated 2027-01-15 | Only if >3 items/week Cites
docs/behaviour-contract.md section 6. |` (untouched).
- `WRITABLE_STATES = ("pending", "in_progress", "done", "blocked")`
  (`system/agentsctl/backlog.py:38`); `set_status` rejects other states at
  `:690-691`. Throwaway fixture on a copy of `org/SELF-IMPROVEMENT.md`:
  `backlog.set_status(text, "SI-006", "gated")` raised `BacklogError:
  unknown state 'gated'; choose from pending, in_progress, done, blocked`;
  `--state pending` succeeded but rewrote the Status cell from `gated
  2027-01-15` to `pending`, dropping the gate date (one-line diff,
  notes/citation kept).
- Row-close file edit path works in the throwaway copy: replacing only the
  `gated 2027-01-15` cell on line 235 with `ready` or `done 2027-01-15` kept
  line count, changed only line 235, parsed the new status, retained the
  `docs/behaviour-contract.md section 6` citation and returned empty
  `conflict_problems`. Live `backlog doctor --json` stayed `ok=true`, 0
  findings. At gate date reached, use a branch+PR direct edit (the runbook
  `docs/rewrite-si-reenable-runbook.md:109` says `ops` preserves the gate
  date in the row-close PR edit or restores it when the gate date is
  reached; SI-006 table row is `:86`). A fixture variation can instead call
  `./agentsctl backlog set-status --id SI-006 --state pending --note
  'Only if >3 items/week Cites docs/behaviour-contract.md section 6.'` only
  when closing/parking, and must re-add the gate date if it should survive.
- Contract basis: `docs/behaviour-contract.md` sec 6 Schedules `:446-566`
  and sec 8 Rewrite-phase freeze `:607-699`; SI-006 gate
  `docs/rewrite-si-reenable-runbook.md:113`; audit G6 note
  `docs/rewrite-retirement-audit.md:125-138`.

## 7. Verdict, blockers and paste-ready corrections

**Verdict: PASS.** No missing job wiring (task path, not job), the guard is
present and blocks all non-2027-01-15 dates, the row cannot fire in
2026-12-28..2027-01-14, dispatch fields reach the scheduler message path,
and body steps 1-5 are executable read-only at `origin/main` `2a3d33e`.

Non-blocking items:
1. Test gap: no assertion on `sched_track4_retirement_reaudit` (or
   `sched_track4_g5_reaudit`) in `system/tests/test_track4_onweek.py:1151-1287`
   or `system/tests/test_scheduler_jobs.py`; add the row/guard/next_fire
   assertion as an ops follow-up.
2. Anchor corrections (paste-ready): in `docs/rewrite-retirement-audit.md`
   the G6 deferral section is `:125-138` (not `:116-137`) and its
   `docs/rewrite-si-reenable-runbook.md:76` citation should read `:82`
   (gated not writable / preserve gate date) and `:86` (SI-006 row); the
   `sched_track4_retirement_verify` bullet is `:170-178` (canary anomalies
   start `:180`). In the `sched_track4_retirement_reaudit` body step 5, the
   same `docs/rewrite-si-reenable-runbook.md:76` reference should read `:82`
   and `:86`.
3. `runtime/usage/track4_onweek/report.json` is overwritten by the 6h
   health tick; at 2027-01-15 confirm the 2027-01-01 gate result from the
   audit/message and refreshed audit doc, not only the current report.json.

## Limits and follow-ups

- Read-only rehearsal: throwaway fixtures removed; no live flag,
  `copilot.env`, `system/config/org.json`, `schedules.json`,
  `rewrite.freeze`, SI row or code/test changed.
- Follow-up owner `ops`: add the re-audit row assertion to
  `test_track4_onweek.py`; apply the `:82`/`:86` anchor corrections in the
  next docs-only slice. `main` receives this report with the PR URL.
