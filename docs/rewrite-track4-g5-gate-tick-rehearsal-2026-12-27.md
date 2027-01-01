# Track 4 G5 retirement re-audit and 2027-01-01T13:15Z gate-tick dry run

Status: current rehearsal report, owner `ops`, 2026-12-28 at `origin/main`
`5855b67ba629aaa5d4730a432b48d003d40e9398` (#1758). Docs-only: no flag,
`copilot.env`, `system/config/org.json`, `system/config/schedules.json`,
`rewrite.freeze`, SI row, `KNOWN_STALL_GAPS`, static asset or 2027-01-01 gate
changed. Task: `msg_1798420976868fa53e2`.

Summary: the one-shot `sched_track4_retirement_verify` tick and the G5
retirement re-audit refresh were dry-run at simulated clocks in a throwaway
tree and temp home. Cron, date guard, `next_run`, job dispatch, report.json
and the report to `main` behave as documented and the tick cannot fire on any
other day. Base gate-day readiness verdict at 2026-12-28T06:14Z: **FAIL (not
yet ready)** - three blockers (sec 4) and date-gated preconditions then
remained; the mechanism rehearsal itself is PASS. Re-check at
2026-12-28T23:27Z (sec 4a): blockers 1-3 cleared/resolved and the verdict is
restated **FAIL (not yet ready)** only for date-gated preconditions; G6 green
via `rewrite.g6.deferral-2026-12-28`.

Anchor refresh (docs-only slice `msg_17984921534113569f4`, 2026-12-28):
`scheduler.py` dispatch anchors re-derived at `origin/main` `aa964a4`
(post-#1797; `5855b67` labels kept).

Gate-day readiness re-check (docs-only slice `msg_179850014929178cfc5`,
2026-12-28T23:27Z, `origin/main` `2a3d33e` #1802): blockers cleared/resolved
and Track 4 anchors re-derived; no code, flag, `copilot.env`, config,
`rewrite.freeze`, SI row or gate changed. Details in sec 4a.

G5 schedule-body refresh (docs-only slice `msg_1798607522936084bdf`,
2026-12-30, `origin/main` `b7bf997`): `system/config/schedules.json` row
anchors moved to `sched_track4_onweek_health` `:165-174`,
`sched_track4_retirement_verify` `:175-187`, `sched_track4_retirement_reaudit`
`:188-202` and `sched_track4_g5_reaudit` `:203-216` (the old `:153-174` labels
in sec 2.1 stay as the `5855b67` rehearsal base). Only the `sched_track4_g5_reaudit`
note and task body changed: they now name the lift_gates-consumable verdict
recording (`rewrite.g5.retirement-reaudit-2027-01-01` or
`runtime/usage/track4_lift/g5.json`, per the runbook "Recording G4 and G5
verdicts" section), the durable refreshed-audit fallback requirements, and
the G5-fatal vs expected `canary_coverage_low:metrics_v2` sawtooth drift
WATCH rule; no flag, `copilot.env`, `rewrite.freeze`, SI row, schedule
field or gate changed.

Anchor refresh 2026-12-30 at `origin/main` `cac0a8e` (code base `9e28a05`;
docs-only, pre-gate; post-#1854/#1855/#1856/#1857): Track 4 anchors re-derived
by symbol: `track4_onweek.py` `POST_CLOSEOUT_ENV_SHA256` `:116`, `verify`
`:2279-2352`, `render` `:2364-2452`, `_message_body` `:2455-2577`,
`_report_message` `:2600-2649`, `run` `:2652-2678`; `schedules.json`
`sched_expansion_week_verify` `:149-163`, `sched_track4_onweek_health`
`:164-173`, `sched_track4_retirement_verify` `:174-186`,
`sched_track4_retirement_reaudit` `:187-201`, `sched_track4_g5_reaudit`
`:202-216`; `docs/behaviour-contract.md` sec 6 `:475-606` (on-week/retirement
tick `:548-582`), sec 14 `:946-1052` (named expansion profile `:987-1052`,
`**After row: pending**` `:1029-1030`). Dated
`5855b67`/`b4a74b2`/`aa964a4`/`2a3d33e`/`b7bf997` labels stay as history; no
code, flag, config, `rewrite.freeze`, SI row or gate changed.

Parser hardening 2026-12-30 (docs-only; code slice
`agent/ops/msg-1798627208223672427` at `origin/main` `0357c01`): the G5
refreshed-audit fallback now fails closed on negated/prospective refresh
wording (`_audit_refresh_marker_positive` `track4_onweek.py:1489-1503`,
`_latest_audit_refresh_date` `:1506-1522`) and on post-`met` week-on denial
(`_week_on_met` `:1443-1460`), while positive markers such as
`Refreshed: 2027-01-01T13:20:00Z`, `Updated 2027-01-01` or
`week-on condition met` still pass; re-derived anchors `_audit_unresolved_flag_rows` `:1525-1533`,
`_recorded_gate_report` `:1536-1700`, G5 fallback `:1629-1669`, `verify`
`:2385-2458`, `render` `:2470-2558`, `_message_body` `:2561-2683`,
`_report_message` `:2706-2755`, `run` `:2758-2784`; dated
`5855b67`/`b4a74b2`/`aa964a4`/`2a3d33e`/`b7bf997`/`cac0a8e` labels stay as
history; no flag, config, `rewrite.freeze`, SI row or gate changed.

## 1. Method and validation base

- Base tree: `git archive origin/main | tar -x` of `5855b67` into a throwaway
  directory under `runtime/tmp/g5-gate-rehearsal-fR9Fre` (discarded after the
  run; `git worktree add` is still blocked by the read-only `.git` sandbox, as
  noted in the composed rehearsal sec 1).
- Temp home: `copilot.env` = live env read-only minus only
  `AGENTS_EXPANSION_PROFILE` (42 lines, sha256 `e998e9b1...`, exactly
  `track4_onweek.POST_CLOSEOUT_ENV_SHA256` at `track4_onweek.py:116` (`origin/main` `cac0a8e`; was `:87` at `2a3d33e`/`b4a74b2`, `:81` at `5855b67`);
  `schedules.json` and `org.json` copied verbatim from `5855b67`;
  `docs/behaviour-contract.md` with `**After row: pending**` replaced by a
  simulated after row; `expansion_profile.window.json` copied from live;
  synthetic full-week canary logs (672 `flag=on` `matched=true` rows per
  stage, 15m cadence, `metrics_v2` 2026-12-25T13:15:25Z..2027-01-01T13:00:25Z
  and `panel_static_v2` 13:16:25Z..13:01:25Z); static guard/prompt/runner
  shadow logs; clean `supervisor.log`.
- Simulated clock: a `sitecustomize.py` shim honours `AGENTS_FAKE_NOW` so the
  exact guard command and `scheduler.fire_due` see the simulated UTC clock.
  Live files were never written; all temp writes used Python inline writes
  (the `deny_copilot_env_write` guard blocks shell `cp`/redirects to a
  `copilot.env` basename).
- Acceptance suites at `5855b67`:
  `TMPDIR=/tmp python3 -m unittest system.tests.test_deviation` -> `Ran 187
  tests in 0.541s` / `OK`; `TMPDIR=/tmp python3 -m unittest
  system.tests.test_track4_onweek` -> `Ran 31 tests in 0.579s` / `OK`;
  `TMPDIR=/tmp python3 -m unittest system.tests.test_scheduler_jobs` ->
  `Ran 11 tests in 0.769s` / `OK`.

## 2. Scheduled retirement-gate tick validation

### 2.1 Schedule rows and dispatch

- `system/config/schedules.json:164-173` `sched_track4_onweek_health`
  (`job: track4-onweek-verify`, `agent: ops`, `every: 6h`, home, low,
  enabled; at `origin/main` `cac0a8e`, was `:152-161` at `5855b67`);
  `:174-186` `sched_track4_retirement_verify` (`job:
  track4-onweek-verify`, `agent: ops`, `cron: 15 13 1 1 *`, `tz: UTC`,
  `location: home`, `outside_window: true`, enabled, normal, guard
  `date(2027,1,1)`).
- Loaded via `Org.load` + `schedule_store` (source `store`): both entries
  carry the same `job: track4-onweek-verify`. `scheduler.run_job`
  (`system/agentsctl/scheduler.py:440-467`, was `:439-465` at `5855b67`)
  dispatches both to the zero-LLM `track4_onweek.run(conn, org, settings,
  now=now)` at `:461-462` (was `:460-461`).

### 2.2 Cron, guard and next_run proof

- `cron_next("15 13 1 1 *", after, "UTC")` (same as `next_fire`):
  `2026-12-25T00:00:00Z -> 2027-01-01T13:15:00Z`;
  `2026-12-31T13:14:59Z -> 2027-01-01T13:15:00Z`;
  `2027-01-01T13:14:59Z -> 2027-01-01T13:15:00Z`;
  `2027-01-01T13:15:00Z -> 2028-01-01T13:15:00Z`;
  `2027-01-01T13:15:01Z -> 2028-01-01T13:15:00Z`;
  `2027-01-02T13:15:00Z -> 2028-01-01T13:15:00Z`.
- All occurrences enumerated 2026-12-26..2031-12-31:
  `2027-01-01T13:15:00Z`, `2028-01-01T13:15:00Z`, `2029-01-01T13:15:00Z`,
  `2030-01-01T13:15:00Z`, `2031-01-01T13:15:00Z` - Jan 1 13:15 UTC only.
- Exact guard command through `scheduler._run_guard` under the fake clock:
  `2026-12-31T13:14:59Z exit 1`; `2027-01-01T00:00:00Z exit 0`;
  `2027-01-01T13:14:59Z exit 0`; `2027-01-01T13:15:01Z exit 0`;
  `2027-01-01T23:59:59Z exit 0`; `2027-01-02T00:00:00Z exit 1`;
  `2027-01-02T13:15:00Z exit 1`. Daily sweep 2026-12-25..2028-01-10:
  passing days `['2027-01-01']` only.
- Seed at simulated `2026-12-28T00:00:00Z`: retirement
  `next_run=2027-01-01T13:15:00Z`, health `next_run=2026-12-28T06:00:00Z`.
  `scheduler.plan` at `2026-12-31T13:14:59Z`, `2027-01-01T13:14:59Z` ->
  retire `2027-01-01T13:15:00Z`; at `2027-01-01T13:15:01Z` and
  `2027-01-02T13:15:00Z` -> `2028-01-01T13:15:00Z`.
- Misarmed-date proof (guard alone blocks other days):
  next_run `2026-12-31T13:15:00Z` at `2026-12-31T13:15:01Z` ->
  `schedule.skipped` (guard exit 1), rearmed `2027-01-01T13:15:00Z`;
  next_run `2028-01-01T13:15:00Z` at `2028-01-01T13:15:01Z` ->
  `schedule.skipped`, rearmed `2029-01-01T13:15:00Z`.

### 2.3 Four simulated clocks

Commands run from the throwaway tree (`$REH` is the temp root):

```bash
PYTHONPATH="$REH/base/system" python3 -m agentsctl.cli --home "$REH/home" \
  track4 onweek --now <CLOCK>
PYTHONPATH="$REH/base/system" python3 -m agentsctl.cli --home "$REH/home" \
  track4 onweek --json --now <CLOCK>
PYTHONPATH="$REH/base/system" python3 -m agentsctl.scheduler_job \
  --home "$REH/home_gate" --job track4-onweek-verify \
  --schedule-id sched_track4_retirement_verify \
  --slot 2027-01-01T13:15:00Z --now <CLOCK>
```

| Clock (UTC) | guard | CLI `--json` exit / report | CLI render last line | sequential `fire_due` |
|---|---|---|---|---|
| 2026-12-31T13:14:59Z | exit 1 | exit 1; `ok=false eligible=false flags_eligible=false clock_eligible=false drift=[]`; env `expected_mode=post_closeout sha256_ok=true`; expansion `verified` | `  expansion: status=verified window_end=2026-12-31T03:15:00Z verify_at=2026-12-31T03:30:00Z schedule_ok=True` | not due (`next_run=2027-01-01T13:15:00Z`, no audit) |
| 2027-01-01T13:14:59Z | exit 0 | exit 0; `ok=true eligible=true flags_eligible=true clock_eligible=true drift=[]` | same expansion line | not due (`next_run` unchanged) |
| 2027-01-01T13:15:01Z | exit 0 | exit 0; `ok=true eligible=true flags_eligible=true clock_eligible=true drift=[]` | same expansion line | fires: `message.enqueued`, `track4.onweek`, `schedule.job`; `last_run=2027-01-01T13:15:00Z`; `next_run=2028-01-01T13:15:00Z` |
| 2027-01-02T13:15:00Z | exit 1 | exit 0; `ok=true eligible=true flags_eligible=true clock_eligible=true drift=[]` | same expansion line | not due (`next_run=2028-01-01T13:15:00Z`, no audit) |

Raw `--json` output ends with `}`; the JSON summary above is the parsed
fields. Gate tick at `2027-01-01T13:15:01Z` wrote
`runtime/usage/track4_onweek/report.json` (`ts=2027-01-01T13:15:01Z`,
`ok=true`, `eligible=true`, `flags_eligible=true`, `clock_eligible=true`,
`earliest_retirement=2027-01-01T13:04:03Z`, `drift=[]`), audited
`track4.onweek` + `schedule.job` with `message_id`, and queued one report to
`main`: sender `ops`, recipient `main`, type `report`, subject `Track 4
on-week gate: retirement eligible (5/5 flags on for 7x24h)`, body first line
`Track 4 on-week gate report at 2027-01-01T13:15:01Z (zero-LLM job
track4-onweek-verify).`, last line `No flag, copilot.env or rewrite.freeze was
changed by this job. Reviewer parity audit is still required before
rewrite.freeze active=false; the retirement PR is separate and only after
2027-01-01T13:04:05Z (panel static 13:04:03Z) and the expansion close-out.`
- Exit-code gotcha: the scheduler child `scheduler_job` exits 0 on a
  completed run even when the report is not eligible - at
  `2026-12-31T13:14:59Z` it printed `{"job": "track4-onweek-verify", "ok":
  true}`, exit 0, `report ok=false`, 0 messages; at `2027-01-01T13:15:01Z` the
  same last line, exit 0, `report ok=true`, 1 message. Manual `track4 onweek
  --json` exits 1 on `ok=false` (including pre-eligibility), so judge the
  report fields, not the CLI exit code (`track4_onweek.py:2455-2577`,
  `:2600-2649`, `:2652-2678` at `origin/main` `cac0a8e`; was `:949-1016`,
  `:1019-1057`, `:1060-1085` at `b4a74b2`; was `:811-878`, `:880-919`,
  `:921-946` at `5855b67`; `scheduler_job.py:82-118`, print at `:97`, returns at
  `:113` and `:118`).
- After the gate the annual cron re-arms to `2028-01-01T13:15:00Z`; the guard
  returns exit 1 in 2028+, so later annual occurrences audit
  `schedule.skipped` and advance one year (harmless; no duplicate report).

### 2.4 Corrected anchors at `5855b67`

- Task cited `docs/rewrite-retirement-audit.md:91-108` for sec 1 rows and the
  deferred-reason column: at `5855b67` that range is the end of sec 2 plus
  sec 3. Sec 1 table is `:46-53` (header `:46`, `none` `:48`, guard `:49`,
  prompt `:50`, runner `:51`, expansion `:52`, metrics `:53`; deferred-reason
  column is the last column of those rows); sec 3 decision `:96-113`; G6
  deferral note `:115-123`; sec 4 scheduled tick status `:125-223`; sec 4a
  `:252-283`; sec 5 `:284-321`; sec 6 `:322-442`.
- Task cited `system/agentsctl/track4_onweek.py:888-960`; the file has 946
  lines at `5855b67`. `_report_message` is `:880-919`, `run` `:921-946`,
  `verify` `:705-758`, `render` `:760-809`, `_message_body` `:811-878`.
  At `b4a74b2` (post-#1794/#1796; 1085 lines): `verify` `:842-895`, `render`
  `:897-946`, `_message_body` `:949-1016`, `_report_message` `:1019-1057`,
  `run` `:1060-1085`, `POST_CLOSEOUT_ENV_SHA256` `:87` (`:81` at `5855b67`).
  At `origin/main` `cac0a8e` (2678 lines): `verify` `:2279-2352`, `render`
  `:2364-2452`, `_message_body` `:2455-2577`, `_report_message` `:2600-2649`,
  `run` `:2652-2678`, `POST_CLOSEOUT_ENV_SHA256` `:116`.
- Task cited `system/agentsctl/scheduler.py:455-462`; at `aa964a4` (post-#1797)
  the track4 dispatch is `:461-462` inside `run_job` `:440-466` (was `:460-461`
  inside `:439-465` at `5855b67`/`b4a74b2`).
- `schedules.json:153-174` and `docs/behaviour-contract.md:446-566` (on-week
  `:519-542`) are correct at `origin/main` `2a3d33e`. Sec 14 is `:901-995`
  (was `:891-980` at `5855b67`): the named expansion profile paragraph is
  `:939-995` and `**After row: pending**` is `:981` (was `:929-980` / `:969`).
  At `origin/main` `cac0a8e`: `schedules.json` expansion `:149-163`, health
  `:164-173`, retirement verify `:174-186`, retirement re-audit `:187-201`,
  g5 re-audit `:202-216`; `docs/behaviour-contract.md` sec 6 `:475-606`
  (on-week/retirement tick `:548-582`), sec 14 `:946-1052` (named expansion
  profile `:987-1052`, `**After row: pending**` `:1029-1030`).
- Runbook gate evidence anchors are stale at `5855b67`: G1/G2
  `docs/rewrite-retirement-audit.md:44-48` -> `:49-53`; G3
  `docs/behaviour-contract.md:832-875` (now panel UI sec 13) -> sec 14
  `:891-980`, expansion `:929-980`; G5 `:91-108` -> `:46-53` + `:96-113`;
  G6 `:103-108` -> `:115-123`; G7 `system/agentsctl/cli.py:6745-6781` ->
  `cmd_work` at `:6844`, cadence/floor JSON `:6965-7044` at `5855b67`
  (`freeze.py:48-54`, `:88-120`, `schedule_store.py:217-243` unchanged); at
  HEAD `fbc6d46` (after #1783): `cmd_work` `:6849-7087`, cadence/floor JSON
  `:6970-7049`.

## 3. G5 retirement re-audit mapping

Report fields available at the gate tick (keys/hashes only; top-level `job`,
`ts`, `ok`, `eligible`, `flags_eligible`, `clock_eligible`,
`earliest_retirement`, `drift`, `env`, `canaries`, `shadow_static`,
`fallback`, `supervisor`, `expansion`).

| Audit row (`docs/rewrite-retirement-audit.md`) | Report fields proving the week-`on` condition | `ops` can mark green after tick + close-out | Still needs G4 / G6 / manual doc refresh or not emitted |
|---|---|---|---|
| `none` (`:57`, no router flag) | none (no flag in `env.flags`) | not a week-`on` row; no retirement PR | phase 1 live files (`config.py`, `scheduler.py`, `freeze.py`, `backlog.py`) untouched; not emitted |
| `AGENTS_GUARD_ENGINE_V2` (`:58`; old files `:82-83`) | `env.flags.AGENTS_GUARD_ENGINE_V2` `mode=on on=true live_start=2026-12-25T13:04:05Z earliest_eligible=2027-01-01T13:04:05Z clock_eligible=true eligible=true seconds_to_eligible=0`; `env.sha256_ok/mode=post_closeout`; `shadow_static.guard_engine_v2` `present rows last_ts after_flip_rows=0 static=true sha256`; `fallback.ok`; `supervisor.ok` | week `on` 7x24h met; env sha unchanged; guard shadow static; no fallback; no supervisor traceback; blocked/error/diff counts | corpus differential re-run in week and host-day soak are pre-flip evidence (not emitted by job); old guard approval/hook side effects and deletion scope not emitted; G4 parity verdict needed; G6 deferral owns removal |
| `AGENTS_PROMPT_BUILDER_V2` (`:59`; old files `:84`) | `env.flags.AGENTS_PROMPT_BUILDER_V2` (same fields, `live_start=13:04:05Z`); `shadow_static.prompt_builder_v2 static=true after_flip_rows=0` | week `on` met; shadow static | prompt corpus byte-identical re-run and post-flip prompt match counts not emitted; G4; G6 |
| `AGENTS_RUNNER_STAGES_V2` (`:60`; old files `:85-86`) | `env.flags.AGENTS_RUNNER_STAGES_V2`; `shadow_static.runner_stages_v2 static=true after_flip_rows=0` | week `on` met; shadow static | per-stage router decisions/matches not emitted; sibling modules (`context_budget.py`, `result_guard.py`, `stop_policy.py`) deletion scope not emitted; G4; G6 |
| `AGENTS_EXPANSION_PROFILE` (`:61`) | `expansion` `schedule_present=true schedule_ok=true cron=30 3 31 12 * window_present=true window_ok=true profile=track3-expansion-2026-12 until=2026-12-31T03:15:00Z verify_at=2026-12-31T03:30:00Z after_row_pending=false status=verified satisfied=true` | close-out dependency verified; after row recorded; window metadata intact | actual `ep.compare` baseline-vs-expansion numbers, baseline cap restore, backup file, both audit refreshes not emitted; G3 owner evidence |
| `AGENTS_METRICS_V2` (`:62`; old files `:90-91`) | `env.flags.AGENTS_METRICS_V2`; `canaries.metrics_v2` `rows post_flip_rows post_flip_threshold matched matched_rate errors differences flag_modes undated_rows first_ts last_ts sha256 ok` + `coverage` `{window_start,window_end,rows,min_rows,min_rows_full_week,rows_ok,max_gap_seconds,max_unwaived_gap_seconds,max_gap_limit_seconds,waived_gaps,gap_ok,first_ts,first_ok,last_ts,last_ok,ok}`; `fallback.ok`; `supervisor.ok` | week `on` canary stream matched/error-free/gap-free per coverage thresholds; flag still `on`; clock met | per-row mismatch/error reasons, `changed_blocks`, per-row waiver identifiers and exact error rows not emitted (only counts and `waived_gaps` intervals); metrics router parity is G4; G6 |
| `AGENTS_PANEL_STATIC_V2` (no sec 1 row; sec 2 `web.py`/`static/index.html` `:92-93`) | `env.flags.AGENTS_PANEL_STATIC_V2` `live_start=2026-12-25T13:04:03Z earliest_eligible=2027-01-01T13:04:03Z eligible=true`; `canaries.panel_static_v2` fields + coverage; `fallback`; `supervisor` | week `on` met for panel static; canary stream green; web/static rows in sec 2 can be resolved | sec 1 has no panel static row: G5 refresh must add/map it; panel static verdict/parity is pre-flip evidence + G4; old shell deletion owned by G6 deferral |
| sec 4 scheduled tick (`:140-257`) | `job=track4-onweek-verify ts=2027-01-01T13:15:01Z ok=true eligible=true flags_eligible=true clock_eligible=true drift=[]`; `schedule.job` + `track4.onweek` audit; report message id to `main` | tick fired, report.json written, main report queued | sec 4 "next check" (`:249-257`) and sec 3 decision (`:106-124`) must be refreshed by the `ops` G5 doc PR; job never edits docs |

Gates G5/G6 (`docs/rewrite-si-reenable-runbook.md:17-18`):

- G5 (`:17`): the report gives the per-flag week-`on` evidence (`eligible=true`
  and `seconds_to_eligible=0` for all five flags, `env` post-closeout sha/on
  state, canary streams, static shadow logs, expansion `verified`, `drift=[]`,
  `ts` at/after 2027-01-01T13:04:05Z) after the tick and G3 close-out. `ops`
  can mark the week-`on` condition green for guard/prompt/runner/metrics and
  panel static once that report is captured and `docs/rewrite-retirement-audit.md`
  is refreshed at/after 13:04:05Z with the deferred-reason column resolved
  (week `on` met; removal deferred under the G6 fact below). The refresh PR is
  a manual `ops` step; the job does not update the audit.
- G6 (`:18`): already green by explicit deferral: shared fact
  `rewrite.g6.deferral-2026-12-28` (owner `main`) recorded in the audit
  `:125-138`, deferring the retirement PR to re-audit 2027-01-15T13:15Z. The
  report emits no G6 field; the deferral decision belongs to `main` with the
  human if asked, and `ops` must not remove flags or old modules.
- Missing evidence the job does not emit: reviewer parity verdict (G4),
  `rewrite.freeze`/G6/G7 state, `runtime/process.json`/`runtime/web.json`
  restart records (only `supervisor.log` traceback scan and first/last ts),
  per-row canary detail/reasons/`changed_blocks`/row waivers, corpus
  differential re-run, expansion comparison numbers/cap restore, old-file
  deletion scope/line counts, and the audit doc refresh itself.

## 4. Gate-day ops sequence readiness verdict

Sequence under review: 13:15Z scheduled tick -> G5 re-audit -> G4 reviewer
parity audit -> `rewrite.freeze active=false` lift.

**Verdict: FAIL (not yet ready) at 2026-12-28T06:14Z** (superseded by sec 4a
for blockers; date-gated preconditions remain). The rehearsal proves the
tick, guard, report and G5 evidence path work; the gate-day sequence was
blocked by the open items below.

Pending preconditions (date-gated, not defects):

- G3 expansion close-out 2026-12-31T03:30Z (`sched_expansion_week_verify`):
  not yet run; live contract still `**After row: pending**`
  (`docs/behaviour-contract.md:981`) and live `copilot.env` still `044b4d58...`
  with the expansion line.
- G1 seven-day clock completion 2027-01-01T13:04:03Z / 13:04:05Z: before the
  gate; flags still `on` at recorded clock starts.
- G5 manual re-audit refresh at/after 2027-01-01T13:04:05Z: `ops` docs PR after
  the tick; the job only writes `report.json` and the report to `main`.
- G4 reviewer parity audit: manual dispatch after the 13:15Z tick
  (`docs/rewrite-track4-lift-decision-packet.md:20`, `:45`); pre-flip on-path
  verdicts PASS, the 2027-01-01 independent audit is still pending.
- G6: green via recorded deferral `rewrite.g6.deferral-2026-12-28`; no new
  human decision required unless a gate is red. G7 re-check must run in the
  lift run.

Blockers:

1. `metrics_v2` literal canary drift: live `./agentsctl track4 onweek --json`
   at 2026-12-28T06:14:02Z exited 1 with `drift=["canary_coverage_low:metrics_v2",
   "canary_error:metrics_v2", "canary_unmatched:metrics_v2"]` (250 post-flip
   rows, 248 matched, 1 error, coverage 250/256; panel static `ok=true`). The
   exact-row waivers/input freeze from ops task `msg_1798435424051da1ebb` must
   merge before the tick can report drift-free `eligible=true` (G2 literal
   green).
2. Freeze state-fact first-match append bug (`freeze._fact_value`
   `system/agentsctl/freeze.py:48-62`): `memory write` appends a second line
   and `freeze.read` uses the first match. Until fix `msg_1798429294954085335`
   merges, the lift write must leave one state line and be verified with
   `work has-work ... --json` showing `rewrite_freeze=false`,
   `backlog_ready_floor_waived=false` and no `rewrite_freeze_next`.
3. Live seeding/build not verified in this rehearsal (temp state only): before
   the gate confirm the live schedules DB has `sched_track4_retirement_verify`
   armed at `2027-01-01T13:15:00Z` and the deployed build carries
   `track4_onweek.py` + `schedules.json:174-186` at `origin/main` `cac0a8e` (was `:162-174` at `5855b67`). The job never changes a flag.

Non-blocking notes: `sched_track4_onweek_health` stays enabled and should be
disabled or retired in the retirement PR to avoid post-removal drift
(`docs/rewrite-retirement-audit.md:453-455`); later annual ticks (2028+) are
skipped by the date guard and audit `schedule.skipped`; `sched_track4_onweek_health`
reports to `main` only on drift before eligibility, while the 13:15Z tick
always reports at/after `earliest_retirement`.

## 4a. Gate-day readiness re-check (2026-12-28T23:27Z)

Read-only docs-only re-check at `origin/main`
`2a3d33e01a3a887303361d873b96d5922e44c3d8` (#1802). It supersedes the 06:14Z
blocker list in sec 4; the 06:14Z verdict text above stays as the dated base.
No flag, `copilot.env`, `org.json`, `schedules.json`, `rewrite.freeze`, SI
row, code or test changed; live state was only read.

### Blocker closure

| # | 06:14Z blocker | Closure evidence at 2026-12-28T23:27Z | Status |
|---|---|---|---|
| 1 | `metrics_v2` literal canary drift until the exact-row waiver/input freeze lands | PR #1768 merged 2026-12-28T09:19:29Z (`9df95c5`): waives the two false-positive `metrics_v2` rows (`2026-12-27T23:27:28Z`, `2026-12-28T05:00:25Z`) and freezes deliverables inputs. Live read-only `./agentsctl track4 onweek --json` at 2026-12-28T23:29:21Z (exit 1 pre-eligibility): `drift=["canary_coverage_low:metrics_v2"]` only; `metrics_v2` 426 rows / 319 post-flip / 317 matched / `matched_rate=1.0` / 0 errors / 0 differences / 0 undated; coverage 319 of `min_rows` 323 (`rows_ok=false`) with `projected_rows_at_window_end` 661.31 >= `min_rows_full_week` 660 (expected scaled-`min_rows` sawtooth, not unmatched/error drift); `panel_static_v2` coverage `ok=true`. | CLEARED |
| 2 | Freeze state-fact first-match append bug | PR #1765 merged 2026-12-28T08:41:22Z (`462e4a6`): `freeze._fact_value` (`system/agentsctl/freeze.py:48-62`) returns the newest (last) value; `memory._parse_markdown_facts` (`system/agentsctl/memory.py:1520-1546`) keeps the newest line per normalized key; `memory.append_fact` (`system/agentsctl/memory.py:596-626`, latest-value guard `:609-620`) only skips a repeat of the latest value. Regression tests in `system/tests/test_track0_freeze.py`. | CLEARED |
| 3 | Live schedules DB arming not verified in the throwaway rehearsal | Live read-only `./agentsctl schedules --json` at 2026-12-28T23:23Z: all four one-shot rows enabled (`state=scheduled`) at exact `next_run`: `sched_expansion_week_verify` `2026-12-31T03:30:00Z`; `sched_track4_retirement_verify` `2027-01-01T13:15:00Z`; `sched_track4_g5_reaudit` `2027-01-01T13:20:00Z`; `sched_track4_retirement_reaudit` `2027-01-15T13:15:00Z` (recurring `sched_track4_onweek_health` enabled, `next_run` `2026-12-29T04:09:25Z`). `runtime/process.json` build is `2a3d33e`, matching `origin/main`. | RESOLVED |

### Verdict restated (2026-12-28T23:27Z)

**Verdict: FAIL (not yet ready)** only for date-gated preconditions; the
mechanism rehearsal is PASS and no mechanism blocker remains. Live
`./agentsctl track4 onweek --json` reports
`earliest_retirement=2027-01-01T13:04:03Z`; all five flags are `on` at their
recorded clock starts. The lone live drift `canary_coverage_low:metrics_v2` is
the expected time-scaled `min_rows` sawtooth (projected 661.31 >= 660 at window
end), not a canary error: `metrics_v2` is `matched_rate=1.0` with 0 errors and
0 differences.

- G3 expansion close-out `2026-12-31T03:30:00Z` (`sched_expansion_week_verify`
  armed): `ops` close-out before the gate; the live contract still has
  `**After row: pending**` (`docs/behaviour-contract.md:981`) until then.
- G1 seven-day clock `2027-01-01T13:04:03Z` (panel static) / `13:04:05Z`
  (guard/prompt/runner/metrics): not yet elapsed.
- G4 reviewer parity audit: manual dispatch after the `13:15:00Z` gate tick
  (`docs/rewrite-track4-lift-decision-packet.md:20`, `:45`).
- G5 ops manual audit refresh at/after `2027-01-01T13:04:05Z`; the one-shot
  `sched_track4_g5_reaudit` fires `13:20:00Z`, but the doc refresh remains a
  manual `ops` PR.
- G7 state-hygiene re-check in the lift run (`rewrite.freeze` still
  `active=true`; `work has-work --json` and config/cadence checks then).
- G6 is green via explicit deferral fact `rewrite.g6.deferral-2026-12-28`
  (deferred retirement PR; re-audit armed `2027-01-15T13:15:00Z`).

### Live-state proof (read-only, 2026-12-28T23:27Z)

- `./agentsctl memory page --key rewrite.freeze --max-chars 300` ->
  `active=true; decision=rewrite.option-c-scope-and-freeze-2026-12-22;
  since=2026-12-22; mode=rewrite-slices; resume=Track 4`.
- `./agentsctl backlog doctor --json` -> `ok=true`, `findings=[]`,
  `unchecked=[]`.
- Open agents PRs: 0 at the 2026-12-28T23:18:11Z preflight snapshot; live
  `gh pr list` at 23:29Z shows only ops #1803 (branch
  `agent/ops/msg-1798499294950fcfb33`,
  `docs/rewrite-track4-g6-reaudit-rehearsal-2026-12-28.md`), the disjoint G6
  re-audit rehearsal not duplicated here.
- State untouched: no live file, DB, flag, config, freeze fact or gate was
  written by this re-check.

### Anchor re-derivation at origin/main `2a3d33e`

Every Track 4 anchor cited above was spot-checked with
`git show origin/main:<path>`; stale current-anchor ranges were refreshed in
place, and base-commit labels (`5855b67`, `b4a74b2`, `aa964a4`, `fbc6d46`)
kept where they describe that snapshot.

| Target | Current anchor at `2a3d33e` |
|---|---|
| `docs/rewrite-si-reenable-runbook.md` gate rows | G1-G7 `:13-19`; G5/G6 `:17-18` (unchanged) |
| `docs/rewrite-retirement-audit.md` sec 1 rows | table `:55-62`: none `:57`, guard `:58`, prompt `:59`, runner `:60`, expansion `:61`, metrics `:62`; old-file rows guard-tool `:82`, guard_rules `:83`, prompts `:84`, runner `:85`, runner_stages_legacy `:86`, cli `:90`, metrics `:91`, web `:92`, static/index.html `:93` |
| `docs/rewrite-retirement-audit.md` sections | sec 3 decision `:106-124`; G6 deferral `:125-138`; sec 4 `:140-257`; next check `:249-257`; sec 4a `:285-316`; sec 5 `:317-356`; sec 6 `:357-497`; health-disable note `:453-455` |
| `system/agentsctl/cli.py` | `cmd_work` `:6849`; has-work branch `:6852-7087`; cadence/floor JSON `:6970-7053` (`work = work and ...` `:7005`); unchanged since `fbc6d46` |
| `system/agentsctl/schedule_store.py` | `self_improvement_cadence_problems` `:217-244` (unchanged; runbook cites `:217-243`) |
| `system/agentsctl/freeze.py` | `_fact_value` `:48-62`; `parse_state` `:65-93`; `read` `:96-128`; `active` `:131` |
| `system/agentsctl/memory.py` | `append_fact` `:596-626` (latest-value guard `:609-620`); `_parse_markdown_facts` `:1520-1546` |
| `system/agentsctl/scheduler.py` | `run_job` `:440-467`; `track4_onweek` dispatch `:461-462` |
| `system/agentsctl/track4_onweek.py` | `POST_CLOSEOUT_ENV_SHA256` `:87`; `verify` `:842-895`; `render` `:897-946`; `_message_body` `:949-1016`; `_report_message` `:1019-1057`; `run` `:1060-1085` (unchanged since `b4a74b2`) |
| `docs/behaviour-contract.md` | sec 6 `:446-566`, on-week/retirement tick `:519-542`; sec 8 `:607-699`; sec 14 `:901-995`, named expansion profile `:939-995`, `**After row: pending**` `:981` |
| `system/config/schedules.json` | expansion `:137-151`; health `:152-161`; retirement verify `:162-174`; retirement reaudit `:175-189`; g5 reaudit `:190-204` |
| `docs/rewrite-track4-lift-decision-packet.md` | G4 gate row `:20`; step 4 manual dispatch `:45` |

## Limits and follow-ups

- Read-only rehearsal: throwaway tree/temp home only; discarded after the
  run. No live env, flag, config, schedule, runtime DB, freeze fact or gate
  state changed.
- Next actions: `ops` closes G3 at 2026-12-31T03:30Z (expansion close-out and
  after-row refresh); `ops` captures the live gate tick report at
  2027-01-01T13:15Z and opens the G5 audit refresh with the anchors re-derived
  in sec 4a; `main` dispatches the G4 reviewer parity audit after the tick;
  only green G1-G5+G7 plus the G6 deferral authorizes the freeze lift.
- G4/G5 future-date fail-closed (code slice `msg_1798619115452359d6c`,
  2026-12-30, `origin/main` `cac0a8e`): `lift_gates` G4/G5 record freshness
  now has a `now` ceiling (`_record_freshness_status`, date-only future when
  day > `now.date()`, timestamps/mtime when parsed > `now`), so a pre-written
  `rewrite.g4.*`/`rewrite.g5.*` fact, `g4.json`/`g5.json`, or
  `Refreshed 2027-01-01` retirement-audit marker dated ahead of `now` stays
  `manual` with `G4:manual:record_future`/`G5:manual:record_future` instead
  of `go`; a fact/report `gate=` naming another gate fails closed as
  `gate_mismatch`. Today's record (`date=2027-01-01` on `2027-01-01`) still
  passes. Rehearsal anchors in sec 1-2 keep their `5855b67`/`b4a74b2` base
  labels; current-head G4/G5 anchors are in
  `docs/rewrite-si-reenable-runbook.md:18-34` and
  `docs/rewrite-track4-lift-decision-packet.md:38-39`.
- G5 refresh/week-on parser fail-closed (code slice
  `msg_1798627208223672427`, 2026-12-30, `origin/main` `0357c01`): the G5
  refreshed-audit fallback rejects negated/prospective refresh markers
  (`not`/`never`/`pending`/`expected`/`planned`/`will be`/`awaiting`/`yet to
  be`/`next`; `_latest_audit_refresh_date` `track4_onweek.py:1506-1522`,
  helper `_audit_refresh_marker_positive` `:1489-1503`) and post-`met`
  week-on denial (`met = false`, `met? no`, `not met`; `_week_on_met`
  `:1443-1460`), so an audit whose only refresh wording is negated or merely
  planned, or whose week-on line is denied after `met`, stays `manual`; real
  positive markers (`Refreshed: 2027-01-01T13:20:00Z`, `Updated 2027-01-01`,
  `week-on condition met for every flag`) still pass. Regression tests are in
  `system/tests/test_track4_onweek.py` (`AuditParserFailClosedTests`).
