# Step 4 schedules note refresh and canary retirement dry-run rehearsal (Track 4 pre-retirement)

Owner: `ops`, 2026-12-27 (validation run 2026-12-28T00:40-00:44Z UTC).
Docs-only report: no `system/config/schedules.json`, `copilot.env`, `AGENTS_*_V2`
flag, `system/config/org.json`, `rewrite.freeze`, SI row, `KNOWN_STALL_GAPS`,
2027-01-01 gate, code or test change is landed in this PR. Task:
`msg_1798403922721970e5c`; branch `agent/ops/msg_1798403922721970e5c`; plan
`docs/rewrite-retirement-pr-plan.md` Step 4 (lines 197-216); retirement change
plan `docs/rewrite-retirement-audit.md` sec 6.3 (lines 343-375); contract
`docs/behaviour-contract.md` sec 6 Schedules (`:446-566`) and sec 13 Panel UI
(`:815-890`). Pattern followed: Step 2 rehearsal
`docs/rewrite-retirement-step2-rehearsal-2026-12-27.md` (PR #1734) and Step 3
rehearsal (branch `agent/ops/msg-1798401938727257eea`, not on `main`).
Anchor refresh (docs-only slice `msg_1798489339144e7025b`, 2026-12-28):
`track4_onweek.py`/`test_track4_onweek.py` anchors were re-derived at
`origin/main` `b4a74b2` (post-#1794/#1796) with the 2026-12-27 validation
base `9678202` kept labelled; no code, flag, config, `rewrite.freeze`, SI row
or gate changed. Post-#1797 (`origin/main` `aa964a4`, docs-only slice
`msg_17984921534113569f4`): `scheduler.py`/`test_scheduler_jobs.py` anchors
re-derived by symbol (`scheduler.py:24`, `:434-436`, `:455-456`, `:457-458`;
test fixture `:509-564`, patch `:541-542`), `9678202` labels kept.

Anchor refresh 2027-01-01 at `origin/main` `509f6ac` (docs-only; task `msg_1798815569406585ceb`): `schedules.json` rows re-derived by symbol to `:97-105`/`:107-115`/`:177-185`/`:187-198` (soak rows `:128-129`/`:143-144`/`:158-159`), `metrics_shadow.py` is 288 lines (`build_record :145-233`, `run :235-288`), `track4_onweek.py:144,154-167,873-1390`, `test_track4_onweek.py:1368-1510`; `9678202` labels kept. Current-HEAD note: schedules added since 2026-12-27 (`sched_track4_g4_dispatch`, `sched_track4_lift_finalize`, `sched_track4_g2_waiver`, `sched_track4_precloseout_1245`/`1302`), `sched_self_improvement` now every 15m, and the 250M token budget cap removed 2026-12-31 shift later row offsets; the recorded Step 4 canary verdict and decision list are unchanged; no code, flag, config, `rewrite.freeze`, SI row or gate changed.

## 1. Method and validation base

- Validation base is current `origin/main`
  `96782025adde8a3807fa9efc12c5098e536844f2` (#1735, 2026-12-27T19:15:37-05:00,
  the Track 4 G4 parity re-audit dry-run rehearsal), fetched immediately before
  the run. Task/assigned worktree HEAD is the same commit, so no rebase is
  needed. `system/config/schedules.json` is **279 lines** and 24 rows at this
  base (same line count as audit 6.3's `6f52e90` base). Between `6f52e90` and
  `9678202` only the non-Step-4 `sched_expansion_week_verify` note/body
  (`f4c48fa`, #1724, lines 149-150) changed; no line shift, and every Step 4
  row/anchor is identical.
- Throwaway dry-run trees:
  `runtime/tmp/step4-dryrun` (edited and tested) and
  `runtime/tmp/step4-baseline` (unedited), both extracted with
  `git archive origin/main | tar -x` because `git worktree add` is blocked by
  the read-only `.git` sandbox (same workaround as Step 2/3 rehearsals). Both
  trees were discarded after the runs; no dry-run commit or branch was pushed.
- Validation script checked every quoted target sentence occurs **exactly once**
  in its schedule field and **exactly once** in the whole file at `9678202`,
  applied the replacements, and verified `json.loads` succeeds with 24 rows and
  no target remains. All 12 target substrings pass.
- Tests: baseline/verbatim/amended runs used the exact acceptance command with
  `TMPDIR=/tmp`. The amended variant was run both with this run's ambient env
  (all five `AGENTS_*_V2=on`, `AGENTS_EXPANSION_PROFILE` set) and with the five
  v2 flags unset (`env -i PATH=/usr/local/bin:/usr/bin:/bin HOME=$HOME
  TMPDIR=/tmp`). No flag or env file was edited.

## 2. Re-verified anchors and exact replacement sentences at `9678202`

All anchors below are verified at `system/config/schedules.json` on `origin/main`
`9678202`. Every target occurs once in the named field. The audit 6.3
replacement wording is valid for the note/step targets; for the three body
"sentence" targets an amendment is required so existing test assertions stay
green (sec 2.2).

### 2.1 Anchors and targets

| Row (range) | Field (line) | Stale targets (occurrences: field/file) |
|---|---|---|
| `sched_panel_static_shadow` (`:73-81`) | note (`:80`) | 1 target: "AGENTS_PANEL_STATIC_V2 stays off..." (1/1) |
| `sched_metrics_v2_shadow` (`:83-91`) | note (`:90`) | 2 targets: "without setting AGENTS_METRICS_V2", "AGENTS_METRICS_V2 stays off..." (1/1 each) |
| `sched_track4_soak_verify` (`:93-106`) | note (`:104`) | 1 target: "Verification only; flags stay as they are..." (1/1) |
| `sched_track4_soak_verify` (`:93-106`) | body (`:105`) | 2 targets: the "This tick is verification only..." sentence and the "Steps: (1) Confirm flags are still shadow..." sentence (1/1 each; exact strings in sec 2.2) |
| `sched_panel_static_soak_verify` (`:108-121`) | note (`:119`) | 1 target: "Verification only; the flag stays off..." (1/1) |
| `sched_panel_static_soak_verify` (`:108-121`) | body (`:120`) | 2 targets: the "This tick is verification only..." sentence and the "Steps: (1) Confirm ..." sentence (1/1 each; exact strings in sec 2.2) |
| `sched_metrics_v2_soak_verify` (`:123-136`) | note (`:134`) | 1 target: "Verification only (zero-LLM); AGENTS_METRICS_V2 stays unset/off..." (1/1) |
| `sched_metrics_v2_soak_verify` (`:123-136`) | body (`:135`) | 2 targets: the "This tick is verification only (zero-LLM)..." sentence and the "Steps: (1) Confirm ..." sentence (1/1 each; exact strings in sec 2.2) |

Exact stale targets and replacements are given verbatim in sec 2.2. The
validation script asserted each of the 12 target substrings occurs exactly once
in its schedule field and once in the whole file at `9678202`.

Line-reference correction: the `sched_panel_static_soak_verify` body is at `:120`
(the row ends at `:121`); audit 6.3 line 347's `:119-121` is the row tail and
includes the closing `},`. Audit 6.3 line 356 says "Body (`:121`)" but the body
field is `:120`.

Verified flag lines in `copilot.env` for the replacement text:
`AGENTS_PANEL_STATIC_V2=on` at `:40`, `AGENTS_METRICS_V2=on` at `:41`
(`:37-41` hold the five v2 flags on). `copilot.env` was not edited.

### 2.2 Exact validated replacement sentences

These are the audit 6.3 sentences plus, for the three body sentences marked
**amended**, one required trailing sentence that keeps the existing schedule
test assertions green (sec 2.3). Use these exact strings in the retirement PR;
the audit 6.3 sentence alone is shown first where an amendment applies so the
delta is explicit. The exact strings below are plain text between fence markers
(backticks inside the strings are literal).

1. `sched_panel_static_shadow` note (`schedules.json:104`).

Target:
```
AGENTS_PANEL_STATIC_V2 stays off; the canary changes no served response.
```
Replacement:
```
AGENTS_PANEL_STATIC_V2 is on since 2026-12-25T13:04:03Z (copilot.env:40); post-flip rows record flag=on matched=true and the canary changes no served response.
```

2. `sched_metrics_v2_shadow` note (`schedules.json:114`).

Target 1:
```
without setting AGENTS_METRICS_V2
```
Replacement 1:
```
independent of the router flag (on since 2026-12-25T13:04:05Z, copilot.env:41)
```
Target 2:
```
AGENTS_METRICS_V2 stays off; the canary changes no metrics response.
```
Replacement 2:
```
AGENTS_METRICS_V2 is on since 2026-12-25T13:04:05Z; post-flip rows record flag=on matched=true and the canary changes no metrics response.
```

3. `sched_track4_soak_verify` note (`schedules.json:128`) and body (`schedules.json:129`).

Note target:
```
Verification only; flags stay as they are and main performs any flip after the report.
```
Note replacement:
```
Verification only; this 2026-12-25T09:17Z tick ran before the flip with guard/prompt/runner shadow and panel off; main flipped all five v2 flags on at 2026-12-25T12:53:32Z (live 13:04:03Z/13:04:05Z).
```
Body target 1:
```
This tick is verification only: do NOT flip any flag on and do NOT edit copilot.env, org.json, schedules.json, rewrite.freeze or runtime DB; main performs the flip after the report.
```
Body replacement 1 (audit 6.3 sentence + **amended** trailing sentence):
```
Historical one-shot tick (fired 2026-12-25T09:17Z before the 2026-12-25T12:53:32Z flip): it flipped no flag; AGENTS_GUARD_ENGINE_V2=AGENTS_PROMPT_BUILDER_V2=AGENTS_RUNNER_STAGES_V2=shadow and AGENTS_PANEL_STATIC_V2 absent/off at the tick, and main flipped all five v2 flags on at 2026-12-25T12:53:32Z (live 13:04:03Z/13:04:05Z). The tick's instruction was do NOT flip any flag and it did not edit copilot.env, org.json, schedules.json, rewrite.freeze or the runtime DB.
```
Body target 2:
```
Steps: (1) Confirm flags are still shadow in `copilot.env`: `AGENTS_GUARD_ENGINE_V2=shadow`, `AGENTS_PROMPT_BUILDER_V2=shadow`, `AGENTS_RUNNER_STAGES_V2=shadow` (not `on` or `off`), `AGENTS_EXPANSION_PROFILE=track3-expansion-2026-12` (the ops-owned Track 3 phase 6 one-week shadow window, not `off`/`baseline`), and `AGENTS_PANEL_STATIC_V2` is absent/off.
```
Body replacement 2:
```
Steps (historical record): (1) Record that at this tick `AGENTS_GUARD_ENGINE_V2=shadow`, `AGENTS_PROMPT_BUILDER_V2=shadow`, `AGENTS_RUNNER_STAGES_V2=shadow`, `AGENTS_EXPANSION_PROFILE=track3-expansion-2026-12`, and `AGENTS_PANEL_STATIC_V2` was absent/off.
```

4. `sched_panel_static_soak_verify` note (`schedules.json:143`) and body (`schedules.json:144`).

Note target:
```
Verification only; the flag stays off and main decides any flip after the report.
```
Note replacement:
```
Verification only; this 2026-12-25T01:30Z tick ran before the flip with AGENTS_PANEL_STATIC_V2 absent/off; main flipped all five v2 flags on at 2026-12-25T12:53:32Z (panel live 13:04:03Z).
```
Body target 1:
```
This tick is verification only: do NOT flip any flag on and do NOT edit copilot.env, org.json, schedules.json, rewrite.freeze or the runtime DB; main decides any flip after the report.
```
Body replacement 1 (audit 6.3 sentence + **amended** trailing sentence):
```
Historical one-shot tick (fired 2026-12-25T01:30Z before the 2026-12-25T12:53:32Z flip): no flag was flipped; `AGENTS_PANEL_STATIC_V2` was absent/off at the tick and all five v2 flags are on since 2026-12-25T12:53:32Z (panel live 13:04:03Z). The tick's instruction was do NOT flip any flag and it did not edit copilot.env, org.json, schedules.json, rewrite.freeze or the runtime DB.
```
Body target 2:
```
Steps: (1) Confirm `AGENTS_PANEL_STATIC_V2` is still absent/off in `copilot.env`, and confirm the served build stamp matches the canary rows' `build_stamp` (report both exact values).
```
Body replacement 2:
```
Steps (historical record): (1) Record that `AGENTS_PANEL_STATIC_V2` was absent/off in `copilot.env` at the tick, and confirm the served build stamp matches the canary rows' `build_stamp` (report both exact values).
```

5. `sched_metrics_v2_soak_verify` note (`schedules.json:158`) and body (`schedules.json:159`).

Note target:
```
Verification only (zero-LLM); AGENTS_METRICS_V2 stays unset/off and main decides any flip after the report.
```
Note replacement:
```
Verification only (zero-LLM); this 2026-12-25T11:15Z tick ran before the flip with AGENTS_METRICS_V2 unset/off; main flipped all five v2 flags on at 2026-12-25T12:53:32Z (metrics live 13:04:05Z).
```
Body target 1:
```
This tick is verification only (zero-LLM): do NOT flip any flag on and do NOT edit copilot.env, system/config/org.json, schedules.json, rewrite.freeze or the runtime DB; main decides any flip after the report.
```
Body replacement 1 (audit 6.3 sentence + **amended** trailing sentence):
```
Historical one-shot tick (fired 2026-12-25T11:15Z before the 2026-12-25T12:53:32Z flip; zero-LLM): no flag was flipped; `AGENTS_METRICS_V2` was unset/off at the tick and all five v2 flags are on since 2026-12-25T12:53:32Z (live 13:04:05Z). The tick's instruction was do NOT flip any flag and it did not edit copilot.env, system/config/org.json, schedules.json, rewrite.freeze or the runtime DB.
```
Body target 2:
```
Steps: (1) Confirm `AGENTS_METRICS_V2` is still unset/off in `copilot.env` and report its state.
```
Body replacement 2:
```
Steps (historical record): (1) Record that `AGENTS_METRICS_V2` was unset/off in `copilot.env` at the tick and report its state.
```

### 2.3 Why the three body sentences need the trailing clause

The verbatim audit 6.3 body replacements delete two marker substrings asserted by
existing tests (the assertions existed at the audit's own `6f52e90` base too, so
this is a missed dependency, not drift):

- `system/tests/test_panel_shadow.py:152` asserts `do NOT flip any flag` in
  `sched_track4_soak_verify["body"]`, and `:176` asserts `rewrite.freeze` in
  `sched_panel_static_soak_verify["body"]`.
- `system/tests/test_metrics_v2.py:574` asserts `rewrite.freeze` in
  `sched_metrics_v2_soak_verify["body"] + " " + note`.

The appended clause preserves both markers in each body while removing the
stale pre-flip instructions. All other assertions (`AGENTS_GUARD_ENGINE_V2=shadow`,
`never flip`, `pre-baseline`, `6b195f3`, `Tfix=...`, window markers) already
survive verbatim (the soak body still contains `rewrite.freeze` through the
`memory page --key rewrite.freeze` step, so only `:152`, `:176` and the metrics
assertion were actually missing). Alternative to the amendment: use the audit
6.3 sentences verbatim and change those three assertions in the same retirement
PR (`test_panel_shadow.py:152,176`; `test_metrics_v2.py:574`). The amendment
keeps the schedule-note change test-neutral; either is acceptable, but do not
land the verbatim body sentences without one of the two.

## 3. Dry-run application and observed results (throwaway tree only)

The dry-run tree `runtime/tmp/step4-dryrun` was created from `origin/main`
`9678202`; the edit was applied only there with a local script; all edits and
the throwaway trees were discarded after the runs. No committed file changed.

### 3.1 Baseline current-main (unedited throwaway tree at `9678202`)

Command:

```
TMPDIR=/tmp python3 -m unittest system.tests.test_track4_onweek system.tests.test_scheduler_jobs system.tests.test_panel_shadow system.tests.test_metrics_shadow system.tests.test_deviation
```

Last lines:

```
Ran 251 tests in 4.883s
OK
```

Additional note-body coverage:

```
TMPDIR=/tmp python3 -m unittest system.tests.test_metrics_v2
```

```
Ran 17 tests in 2.038s
OK
```

### 3.2 Audit 6.3 verbatim (12 targets, no marker clause)

Same acceptance command:

```
Ran 251 tests in 4.670s
FAILED (failures=1)
```

The failure is `system.tests.test_panel_shadow.PanelShadowJobTests.test_shipped_schedules_arm_canary_and_soak_verification`
at `test_panel_shadow.py:152` (`'do NOT flip any flag'` not found in
`sched_track4_soak_verify["body"]`); `:176` (`rewrite.freeze`) is the next
missing marker in the same test method (the test stops at the first assertion).

```
TMPDIR=/tmp python3 -m unittest system.tests.test_metrics_v2
```

```
Ran 17 tests in 1.932s
FAILED (failures=1)
```

Failure: `MetricsShadowTests.test_shipped_schedule_arms_metrics_v2_soak_verify`
at `test_metrics_v2.py:574` (`'rewrite.freeze'` not found). `test_metrics_shadow`
and `test_track4_onweek` passed because they assert canary/on-week fields, not
the removed pre-flip body markers.

### 3.3 Validated replacement sentences (audit + trailing clause)

Same acceptance command, ambient live env (all five `AGENTS_*_V2=on`):

```
Ran 251 tests in 4.660s
OK
```

```
TMPDIR=/tmp python3 -m unittest system.tests.test_metrics_v2
```

```
Ran 17 tests in 1.960s
OK
```

Same two commands with the five v2 flags unset
(`env -i PATH=/usr/local/bin:/usr/bin:/bin HOME=$HOME TMPDIR=/tmp python3 -m
unittest ...`):

```
Ran 251 tests in 4.788s
OK
```

```
Ran 17 tests in 1.385s
OK
```

### 3.4 Canary-row deletion simulation (throwaway tree, no code edits)

Deleting only `sched_panel_static_shadow` and `sched_metrics_v2_shadow` from the
throwaway `schedules.json` (row count 24 -> 22) and running the combined
acceptance command plus `test_metrics_v2`:

```
Ran 268 tests in 6.919s
FAILED (errors=3)
```

Errors (exactly the three schedule tests that read the canary rows):

- `test_panel_shadow.PanelShadowJobTests.test_shipped_schedules_arm_canary_and_soak_verification` (`test_panel_shadow.py:136`)
- `test_metrics_shadow.MetricsShadowDeadlineTests.test_shipped_metrics_shadow_job_has_per_job_deadline_below_cadence` (`test_metrics_shadow.py:93-95`)
- `test_metrics_v2.MetricsShadowTests.test_shipped_schedule_arms_canary_every_15m_on_home` (`test_metrics_v2.py:527`)

`test_track4_onweek` (including `test_shipped_schedules_and_loader`
`:716-770`), `test_scheduler_jobs` and `test_deviation` still pass because they
assert on-week fields or use synthetic fixtures. This confirms the canary row
deletion is a small, well-bounded test update only when done post-gate; deleting
the canary modules as well adds the import/dispatch test updates in sec 4.

## 4. Canary retirement decision list (after the 2027-01-01T13:04:05Z gate)

### 4.1 Pre-gate: keep both canary rows and on-week rows intact

- Both canary rows must stay enabled and firing through the gate:
  `sched_panel_static_shadow` (`schedules.json:97-105`: job `panel-static-shadow`,
  `every: 15m`, `location: home`, `enabled: true`, `priority: low`) and
  `sched_metrics_v2_shadow` (`schedules.json:107-115`: job `metrics-v2-shadow`,
  same cadence/site/enabled/priority). At `9678202`, `scheduler.next_fire` from
  2026-12-28T00:00Z gives 2026-12-28T00:15:00Z for both; they remain
  scheduled.
- The 2027-01-01T13:15Z gate tick runs `track4_onweek`, which reads
  `runtime/usage/shadow/metrics_v2.jsonl` and `panel_static_v2.jsonl`
  (`track4_onweek.CANARY_STAGES` `:89`; window ends `:99-102` at
  `2027-01-01T13:04:05Z` metrics / `2027-01-01T13:04:03Z` panel; `_check_canary`
  `:323-403` requires `flag=on`, `matched=true`, zero errors and full-week 15m
  coverage). Deleting either row before the gate causes `canary_missing` /
  `canary_coverage_low` drift at the gate. Canary rows are therefore needed
  through `2027-01-01T13:04:05Z`; retire/rewrite only after the gate PASS and
  both audits (audit sec 4/6.1). The three one-shot 2026-12-25 soak-verify rows
  (`sched_track4_soak_verify` `:93-106`, `sched_panel_static_soak_verify`
  `:108-121`, `sched_metrics_v2_soak_verify` `:123-136`) stay as historical
  records with the sec 2 note refresh; no row deletion is required for them.
- On-week rows keep their fields and notes unchanged through the gate:
  - `sched_track4_onweek_health` (`schedules.json:177-185`): `job: track4-onweek-verify`, `agent: ops`, `every: 6h`, `location: home`,
    `enabled: true`, `priority: low`, note `:160` (044b4d58.../e998e9b1... env
    pair and clock starts). `test_track4_onweek.py:1368-1510` asserts these
    fields (was `:716-770` at `9678202`); it passes with the sec 2 note
    refresh and with canary rows deleted.
  - `sched_track4_retirement_verify` (`schedules.json:187-198`): same job/agent,
    `cron: 15 13 1 1 *`, `tz: UTC`, `location: home`, `outside_window: true`,
    `enabled: true`, `priority: normal`, guard date 2027-01-01 (`:172`), note
    `:173`. Keep as the 2027-01-01 historical record. Only after the retirement
    PR removes the five flags from `copilot.env` does Step 5 set
    `sched_track4_onweek_health` `enabled: false` (or retire it) so the 6h job
    does not report intentional flag removal as drift.

### 4.2 Post-gate decision per dual-compute canary

| Canary | Schedule row | Module / legacy dependency | Recommended post-gate decision | Delete/change list after gate | Tests to change/delete |
|---|---|---|---|---|---|
| Panel static v2 | `sched_panel_static_shadow` (`schedules.json:97-105`) | `system/agentsctl/panel_shadow.py` (314 lines) dual-computes legacy `web.index_html` (`panel_shadow.py:267`) and raw `static/index.html` (`:278`), with `flag_mode` `:235,:297`. Legacy shell is deleted by Step 2. | **Retire** with the legacy panel baseline (Step 2). If kept instead, rewrite split-only (prototype in Step 2 rehearsal sec 3); a dual-compute legacy comparison is no longer possible. | Delete the row `:97-105`; delete `panel_shadow.py`; remove `panel_shadow` from `scheduler.py:24` and the dispatch at `scheduler.py:455-456` (was `:23`, `:452-453` at `9678202`); remove `STAGE_PANEL_STATIC_V2` from `shadow.py:38,50` if the stage is retired (or keep for historical logs); optional `routines.py:34` label; Step 5 `track4_onweek.py:144,154-167,873-1390` canary handling (was `:89,99-102,323-403` at `9678202`); contract sec 13 `:863-882` wording. | Row-deletion-only errors: `test_panel_shadow.py:136-140,:185` (`test_shipped_schedules_arm_canary_and_soak_verification`, currently `:129-185`) and dispatch test `:220-253`; `PanelShadowCompareTests :44-85` and the `PanelShadowJobTests` job-run tests `:88-127` delete with the module (or rewrite if split-only). If `test_panel_shadow.py` is deleted, move the soak-row assertions `:141-181,:187-218` to `test_scheduler_jobs.py`/`test_track4_onweek.py` so they are not lost. |
| Metrics v2 | `sched_metrics_v2_shadow` (`schedules.json:107-115`) | `system/agentsctl/metrics_shadow.py` (288 lines) `build_record :145-233`/`run :235-288` dual-computes legacy `metrics.snapshot` (`:187`) and `metrics_v2.snapshot` (`:201`), recording `flag_mode` `:231,:263`. Legacy `metrics.snapshot` is deleted by the retirement PR. | **Retire** with the legacy metrics snapshot. If kept instead, rewrite split-only (self-check); dual-compute legacy comparison is no longer possible. | Delete the row `:107-115`; delete `metrics_shadow.py`; remove `metrics_shadow` from `scheduler.py:24`, the `JOB_TIMEOUTS` entry `:434-436`, dispatch `:457-458` (was `:23`, `:433-435`, `:454-455` at `9678202`); remove `STAGE_METRICS_V2` from `shadow.py:37,49` if retired; optional `routines.py:35` label; Step 5 `track4_onweek.py` canary handling; contract sec 6 `:665-681` and sec 13 `:836-843` wording. | Row-deletion-only errors: `test_metrics_shadow.py:93-95` (test `:87-107`) and `test_metrics_v2.py:527` (test `:520-542`). With module deletion also update: `test_metrics_shadow.py` whole suite (`:86-385`: deadline `:87-153`, failure surfacing `:155-222`, emission `:224-318`, scheduler deadline `:335-380`; delete or retarget to another job); `test_metrics_v2.py` import `:31`, `MetricsShadowTests :355-474`, dispatch test `:475-517`, canary row test `:520-542`; keep/update soak test `:544-588`; `test_scheduler_jobs.py:512-567` synthetic fixture patches `scheduler.metrics_shadow.run` at `:545` (was `:541-542`; `:273-274` at `9678202`); `test_track4_onweek.py` canary coverage tests if the stage is retired. |

Observation: deleting the two canary rows alone produced only 3 test errors
(sec 3.4); module deletion adds the import/dispatch/CLI-label updates above.
`test_scheduler_jobs.py` does not fail on row deletion because it inserts a
synthetic `sched_metrics_v2_shadow` spec; it fails only if
`scheduler.metrics_shadow` is removed.

## 5. Contract, stale references and blockers

- Contract sec 6 (`docs/behaviour-contract.md:446-566`): the on-week rows
  (`:519-542`) already describe the on-state clock starts, env hashes and
  earliest retirement; no on-week answer is stale. The one-shot verifier rows
  are historical; their wording is not repeated in sec 6 beyond
  `sched_expansion_week_verify` (not Step 4 scope).
- Contract sec 13 (`docs/behaviour-contract.md:815-890`): `:838-843` says the
  metrics canary/schedule covers the panel read path; `:863-882` describes the
  dual-compute panel canary and the 2026-12-25 one-shots and the on-week gate.
  Line `:877` ("flag still off, verification only") is a historical description
  of the 2026-12-25T01:30Z tick, not stale live state; the retirement PR still
  updates sec 13's legacy-shell/dual-compute wording when the canary is retired
  or rewritten (Step 2 rehearsal sec 5 item 7 already lists the doc traces).
- Stale references found for the retirement PR / main (not edited here):
  1. Audit 6.3 line 356 says `sched_panel_static_soak_verify` "Body (`:121`)";
     body is `:120`, close brace `:121` (row `:108-121`).
  2. Audit 6.3 lines 366/373 cite `test_track4_onweek.py:568-622`; the
     schedule/loader test is `:716-770` at `9678202` (now `:954-1008` at
     `b4a74b2`; Step 5 plan also says old `:568-622`; Step 3 rehearsal sec 2
     recorded `:716-770`).
  3. Audit 6.3 line 375 cites `test_panel_shadow.py:130-131,158` /
     `test_metrics_shadow.py:85-97` for canary-row deletion; actual current
     anchors are `test_panel_shadow.py:136-140,:185` (canary details) and
     `test_metrics_shadow.py:87-107` (deadline test). The deletion list also
     misses `test_metrics_v2.py:520-542`, which our row-deletion simulation
     showed is the third error.
  4. Audit 6.3 line 372-375 says schedule note changes do not alter tests; the
     body replacements actually delete markers asserted at
     `test_panel_shadow.py:152,176` and `test_metrics_v2.py:574`. Use the
     amended body sentences (sec 2.2) or update those three assertions in the
     retirement PR.
  5. Audit 6.1 (row `AGENTS_METRICS_V2`) still describes `metrics_shadow.py` as
     "115 lines, `run` `:81-115`"; at `9678202` it is 253 lines with
     `build_record :140-204` and `run :205-253` (Step 3 rehearsal sec 2 already
     recorded this). Audit 6.1 panel row's `panel_shadow.py` anchors `:267,278`
     and `:135-137` are still valid (`:235,:297` are `flag_mode` call sites);
     check `:135-137` against the route model before editing.
  6. `docs/rewrite-switch-metrics-v2-runbook.md:8,19,36` still says
     `AGENTS_METRICS_V2` "stays unset/off" and its table cites old
     `schedules.json:70-79` / `:110-124` (`:22,:25`) and `metrics_shadow.py:81-115`
     (`:32,:101`); it is a pre-switch runbook, outside Step 4's note-refresh
     scope, and should be refreshed with the Step 6/retirement doc cleanup.
  7. Module docstrings `panel_shadow.py:3-5` (`"flag stays off"`) and
     `metrics_shadow.py:3-6` (`"stays unset/off"`) are pre-flip wording; they
     disappear when the canary modules are deleted/rewritten, not in Step 4.
- No blocker to Step 4 itself. The only required correction at retirement-PR
  time is sec 2.3: adopt the trailing marker clause or update the three marker
  assertions. Canary row/module retirement is post-gate only and bounded as
  listed in sec 4; no schedule row is deleted before `2027-01-01T13:04:05Z`.

## 6. Verdict

**PASS for Step 4 readiness at current `main` `9678202`**, with one required
wording correction (sec 2.3). All twelve stale target strings in the five Step 4
schedule rows were re-verified present exactly once at the cited anchors
(`schedules.json:104,:90,:104,:105,:119,:120,:134,:135`); the explicit
replacement sentences in sec 2.2 produce valid JSON and pass the acceptance
command in the throwaway tree:

- `TMPDIR=/tmp python3 -m unittest system.tests.test_track4_onweek system.tests.test_scheduler_jobs system.tests.test_panel_shadow system.tests.test_metrics_shadow system.tests.test_deviation` -> `Ran 251 tests in 4.660s` / `OK` (ambient live env) and `Ran 251 tests in 4.788s` / `OK` (five v2 flags unset).
- `TMPDIR=/tmp python3 -m unittest system.tests.test_metrics_v2` -> `Ran 17 tests in 1.960s` / `OK` (ambient) and `Ran 17 tests in 1.385s` / `OK` (flags unset).
- Baseline at `9678202`: `Ran 251 tests in 4.883s` / `OK`; `test_metrics_v2` `Ran 17 tests in 2.038s` / `OK`.
- Audit 6.3 verbatim (no marker clause) fails `test_panel_shadow.py:152` and `test_metrics_v2.py:574` (`251 / FAILED (failures=1)`; `17 / FAILED (failures=1)`), which is why sec 2.2 appends the marker-preserving sentence.
- Canary retirement is post-gate: both canary rows stay enabled through `2027-01-01T13:04:05Z`; `sched_track4_onweek_health` (`:153-161`) and `sched_track4_retirement_verify` (`:163-174`) fields/notes stay intact; deleting the two canary rows alone errors exactly the three schedule tests in sec 3.4.

Zero landed code/config change: only this report doc is added; `schedules.json`,
flags, `copilot.env`, `org.json`, freeze, SI rows, `KNOWN_STALL_GAPS` and the gate
are untouched on `main`. The dry-run trees were discarded.
