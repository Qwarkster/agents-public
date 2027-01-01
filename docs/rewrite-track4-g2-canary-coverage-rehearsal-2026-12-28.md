# Track 4 G2 canary/coverage verification rehearsal (pre-retirement)

Status: current, owner `ops`, 2026-12-28 (live run 2026-12-28T09:23:51Z-09:32:45Z UTC,
post-closeout `origin/main` `11fbfe2`, task base `c3c4991`). Docs-only report: no
`system/agentsctl/*.py`, test, `system/config/schedules.json`, `system/config/org.json`,
`copilot.env`, `AGENTS_*_V2` flag, `rewrite.freeze`, SI row, schedule or restart change
is landed in this PR. Task: `msg_1798437306529cd39a0`; branch
`agent/ops/msg-1798437306529cd39a0`. Contract refs: `docs/rewrite-parity-audit-readiness.md`
sec 5 Step 4 (`:767` at `c3c4991`, `:786` at `11fbfe2`: the script's Step 4 block grew
in #1768), risk 9 (`:1214-1331`); `docs/rewrite-track4-onweek-corpus-refresh-2026-12-26.md`
(`:50`, `:115`); `docs/rewrite-retirement-audit.md:25-32` and `:215-245`;
`docs/rewrite-track4-expansion-closeout-rehearsal-2026-12-27.md` sec 6.2 (`:192-202`);
`docs/rewrite-retirement-step4-rehearsal-2026-12-27.md` sec 4 (`:334-381`).

Summary: the live `./agentsctl track4 onweek --json` at `c3c4991` reads `ok=false`,
`drift=[canary_coverage_low:metrics_v2, canary_error:metrics_v2, canary_unmatched:metrics_v2]`
with 263 post-flip metrics rows (2 unwaived false-positive rows, 0 differences,
`max_unwaived_gap_seconds=1765`, `gap_ok=true`) and 271 panel rows (all matched).
`panel_static_v2` is already `ok=true` and at the gate keeps it. `metrics_v2` coverage is
purely cadence + elapsed time: under the scheduled 15m canary it is expected `ok=true`
continuously from 2026-12-31T05:30:25Z (first transient `rows_ok` 2026-12-30T15:45:25Z)
with 662 rows vs `min_rows=660` at 2027-01-01T13:04:05Z. The merged waiver/fix PR #1768
does not change coverage; it only removes the two matched/error drifts when live picks up
`9df95c5`/`11fbfe2`. No new unwaived gap > 1800s is expected; any new one is drift. 2026-12-30 update (task msg_1798610268757e012a6): the live `metrics_v2` ledger is zero-slack: 442 post-flip rows at 2026-12-30T06:34Z against 454 elapsed 15m slots (17 missed slots, 5 catch-up rows, 12 rows net short of 672), so under uninterrupted cadence through 2027-01-01T13:00:25Z the gate projects 660 rows = `min_rows_full_week` (slack 0; one further missed slot gives 659 -> G2 `no_go` `canary_coverage_low:metrics_v2`). The gate-day quarter-hour canary slot guard and overlap checks are in `docs/behaviour-contract.md` sec 6/8 and `docs/rewrite-si-reenable-runbook.md:14`/`:98`. 2026-12-31 update (gate-day pre-authorized 659-row literal coverage waiver, main ruling 2026-12-31T05:25Z, shared fact `main.track4-gate-pregate-coverage-ruling-2026-12-31`): `track4_onweek.py` defines `GATE_DAY_659_COVERAGE_WAIVER` and `KNOWN_COVERAGE_WAIVERS` (empty by default = default-off until recorded). A recorded `KNOWN_COVERAGE_WAIVERS["metrics_v2"]` entry applies ONLY in the full-week window when rows == 659 (659/672 = 98.07% >= 98% ratio behind `CANARY_MIN_ROWS=660`), gap_ok, first_ok, last_ok, 0 unwaived error rows and 0 unmatched rows, `panel_static_v2` ok, all five v2 flags `on`, and env mode `post_closeout` (sha_ok); 658 rows, gap/first/last fail, any error/unmatched row, panel not ok, a v2 flag off, env expansion/post_retirement, a partial window or a record under another stage fails closed with `canary_coverage_low:metrics_v2`/G2 `no_go`. The applied waiver is exposed in `canaries.metrics_v2.coverage.waived`/`.waiver` (`stage`, `rows`, `min_rows`, `ratio`) and G2 evidence (`waived=true/stage=metrics_v2/rows=659/min_rows=660/ratio=0.9807`); with `KNOWN_COVERAGE_WAIVERS` empty, 659 rows still yields G2 `no_go` `canary_coverage_low:metrics_v2`. 2026-12-31 update at `origin/main` `f23a2f7`: coverage counts distinct 15m slot timestamps only (report exposes `rows_raw` vs distinct `rows`, `duplicate_ts`/`duplicate_rows`/`duplicate_ts_list` and `duplicate_ok`), and any duplicate post-flip timestamp inside the coverage window fails closed as `canary_duplicate_ts:<stage>` (coverage `ok=false`, G2 `no_go`), so a repeated row cannot mask a missed slot at the 660-row zero-slack gate. 2026-12-31 update at `origin/main` `0d22149`: `_read_jsonl` ignores blank lines but counts non-blank malformed JSON and non-object JSONL lines as `malformed_lines`; a present canary, static shadow, router_fallback or expansion ledger log with `malformed_lines > 0` fails closed as `canary_malformed:<stage>` (`ok=false`), `shadow_malformed:<stage>` (`evidence_ok=false`), `router_fallback_malformed` (`ok=false`) or `expansion_ledger_malformed` (G3 `no_go`), with keys-only `malformed_lines` in report JSON, so a corrupt line can no longer hide an unmatched/error/flag-off row at the zero-slack gate.

Anchor refresh 2026-12-30 at `origin/main` `cac0a8e` (code base `9e28a05`;
docs-only, pre-gate; post-#1854/#1855/#1856/#1857): Track 4 anchors re-derived
by symbol at `cac0a8e`: `track4_onweek.py` `KNOWN_CANARY_FALSE_POSITIVES`
`:269-293`, `_canary_coverage` `:684-764`, coverage thresholds `:140-148`
(`CANARY_MIN_ROWS=660` at `:146`, `CANARY_COVERAGE_RATIO` at `:147`, max gap
`:148`), `_g7_canary_schedule_problems` `:1597-1614`, G7 canary validation in
`_check_g7_state_hygiene` `:1795-1810`; `test_track4_onweek.py`
`test_2027_gate_has_two_row_margin` `:3952-3980`; `schedules.json`
`sched_metrics_v2_shadow` `:94-103`; prior `11fbfe2`/`c3c4991`/`b4a74b2`
labels stay as dated base anchors; no code, flag, config, `rewrite.freeze`, SI
row or gate changed.

## 1. Live Step 4 canary computation at `c3c4991` (2026-12-28T09:23:51Z)

Commands (read-only, from `/home/user/projects/agents`):

```bash
./agentsctl track4 onweek --json               # exit 1 (ok=false); ts 2026-12-28T09:23:51Z
awk '/^### Step 4:/{f=1} f&&/^python3 - <<.PY.$/{g=1} g{print} g&&/^PY$/{exit}' \
  <(git -C /home/user/projects/agents.worktrees/msg-1798437306529cd39a0 \
    show c3c4991:docs/rewrite-parity-audit-readiness.md) | bash   # exit 1
```

Observed `onweek --json` (`drift=[canary_coverage_low:metrics_v2, canary_error:metrics_v2,
canary_unmatched:metrics_v2]`, `env.sha_mode=expansion`, `sha256_ok=true`, five flags `on`,
`expansion.status=pending`, `earliest_retirement=2027-01-01T13:04:03Z`):

| stage | post-flip rows | matched | errors | diffs | coverage rows / min_rows | first / last | max gap / max unwaived | ok |
|---|---|---|---|---|---|---|---|---|
| metrics_v2 | 263 (of 370) | 261 | 1 | 0 | 263 / 268 (`rows_ok=false`) | 13:15:25Z / 09:15:24Z | 5075s / 1765s | false |
| panel_static_v2 | 271 (of 416) | 271 | 0 | 0 | 271 / 268 (`rows_ok=true`) | 13:16:25Z / 09:16:25Z | 2687s / 1792s | true |

Detailed canary rows are in `agents/ops` journal `2026-12-28.md` (this run). The two row
anomalies behind `canary_unmatched`/`canary_error` are the known exact-signature pairs
waived by `KNOWN_CANARY_FALSE_POSITIVES` (`system/agentsctl/track4_onweek.py:269-293` at
`origin/main` `cac0a8e`, was `:182-197` at `11fbfe2`): `metrics_v2.jsonl` line 330 `ts=2026-12-27T23:27:28Z` `matched=false`
`error=LockTimeoutError` (snapshot-deadline timeout), and line 353 `ts=2026-12-28T05:00:25Z`
`matched=false` `error=""` `changed_blocks=[cost_per_merge,deliverables]` (deliverables
filesystem race, fixed by freezing deliverables inputs in `metrics_shadow.build_record`).
Both rows remain `flag=on` with 0 differences; #1768 matches each waiver by exact
timestamp + signature and excludes it from the `matched`/`error` counters, so
`canary_unmatched`/`canary_error` drop out of `drift` once the live supervisor/web
runs the merged code. No other unmatched, error, difference,
undated or non-`on` row exists in the fixed window. The Step 4 script
(extracted from `c3c4991`) prints the same overall `RESULT: FAIL
metrics-rows,metrics-last,metrics-matched,metrics-errors,metrics-changed,panel-rows,panel-last`
because it requires the full 660 rows and the window end; row 330/353 matched/error
checks pass `waived_row` only after #1768's Step 4 script change.

## 2. Coverage path to `canary_coverage_low:metrics_v2` green before the gate tick

- Formula: `system/agentsctl/track4_onweek.py:684-764` at `origin/main` `cac0a8e`
  (was `:406-475` at `c3c4991`; `:466-535` at `11fbfe2`). `elapsed_slots = (window_end - start_dt).total_seconds()/900`
  (`:735-739`; was `:451-454` at `c3c4991`), `scaled = int(elapsed_slots * CANARY_COVERAGE_RATIO)` (`:741`; was `:455`),
  `min_rows = CANARY_MIN_ROWS (660) if elapsed_slots >= 672 else scaled` (`:742`; was `:456`),
  `rows_ok = rows >= min_rows` (`:751`; was `:463`); `ok = rows_ok and gap_ok and first_ok and last_ok` (`:763`).
  2026-12-31 update at `origin/main` `f23a2f7` (`_canary_coverage` `:689-789`): `rows` counts distinct
  slot timestamps in the coverage window and duplicate timestamps fail closed, so
  `ok = rows >= min_rows and gap_ok and first_ok and last_ok and not duplicate_stamps`; a duplicate
  in-window post-flip timestamp reports `rows_raw` > `rows`, `duplicate_ts` > 0, `duplicate_rows` > 0,
  `duplicate_ts_list` non-empty and `duplicate_ok=false`, and adds the drift token
  `canary_duplicate_ts:<stage>` (coverage `ok=false`, G2 `no_go`); duplicate timestamps before
  `start_dt` or after `window_end` are outside the coverage window and do not count.
  While the window is partial (`now < CANARY_WINDOW_END`, `:140-144`, `:702-705`; was `:99-103`, `:418`) `min_rows`
  rises continuously, so `rows_ok` oscillates after each 15m slot lands until
  `elapsed_slots >= 672` (the window end 13:04:05Z metrics / 13:04:03Z panel).
- Is it purely cadence + elapsed time or does the waiver/fix PR change it? Purely
  `sched_metrics_v2_shadow` (`system/config/schedules.json:94-103` at `origin/main` `cac0a8e`, was `:83-91`; `every: 15m`,
  `enabled: true`, `location: home`, job `metrics-v2-shadow`) cadence (15m rows) plus
  elapsed time. #1768's `KNOWN_CANARY_FALSE_POSITIVES` waiver removes unmatched/error
  flags only; it does not change `CANARY_MIN_ROWS`, ratio, window, or the 263-row count
  (waived rows still count as rows). The #1768 deliverables freeze only prevents new
  false-positive unmatched rows. No waiver/fix PR can make `rows_ok` true earlier.
- Earliest UTC coverage `ok=true` (metrics):

| checkpoint | rows / min_rows | rows_ok | ok |
|---|---|---|---|
| 2026-12-28T09:23:51Z (live) | 263 / 268 | false | false |
| 2026-12-29T11:35Z (fallback `msg_179838759406652cbbb`) | 368 / 371 | false | false |
| 2026-12-30T15:45:25Z (first transient row) | 481 / 481 | true | true (transient) |
| 2026-12-31T04:30:25Z | 532 / 532 | true | true |
| 2026-12-31T05:30:25Z (continuous from here) | 536 / 536 | true | true |
| 2027-01-01T13:04:05Z (gate window end) | 662 / 660 | true | true (slack 2) |

  The projection assumes an uninterrupted 15m cadence from `2026-12-28T09:30:25Z`
  (264 rows now) through `2027-01-01T13:00:25Z` with no new missed slot; the 2-row slack
  matches `CanaryCoverageGateMarginTests.test_2027_gate_has_two_row_margin`
  (`system/tests/test_track4_onweek.py:3952-3980` at `origin/main` `cac0a8e`; was `:1441-1469` at `b4a74b2`, `:1203-1225` at `c3c4991`, `:1253-1274` at `11fbfe2`). `gap_ok` stays true (max unwaived
  1765s, <= 1800); `first_ok` and `last_ok` become true at the end (`last_ok` true once
  the last row is >= window_end - 30m). Panel `ok=true` continuously (271/268 now; 670/660
  at gate).
- The 13-task ops queue does NOT threaten this: the canary runs are supervisor-owned
  scheduled zero-LLM jobs (`sched_metrics_v2_shadow`, `sched_panel_static_shadow`), not
  agent inbox tasks, and were firing at 09:15/09:30Z. The fallback confirmation task is
  `msg_179838759406652cbbb` ("Track 4 gate: clean drift=[] confirmation re-run at/after
  2026-12-29T11:35Z"; `queued`, `ops`, deferred). It is a confirmation re-run only; its
  `rows_ok` expectation (371/371 at 11:30:25Z) is already stale against the live projection
  (368/371, `rows_ok=false`) - flag this in close-out; do not expect `drift=[]` there until
  the 2026-12-31T05:30:25Z continuous point (or a covered projection correction).
- Any unwaived gap > 1800s remains expected? No. Current `max_unwaived_gap_seconds` is
  1765s (metrics 2026-12-26T17:30:28Z->17:59:53Z) and 1792s (panel 2026-12-26T12:31Z
  window), both <= 1800; the 13 exact pairs in `KNOWN_STALL_GAPS` are waived. Any new
  > 1800s gap is drift (gap_ok false).

## 3. Corpus-refresh `2027-01-01T13:04:05Z` re-run plan at `c3c4991`

The plan is in `docs/rewrite-track4-onweek-corpus-refresh-2026-12-26.md:50-113` (created
at `158e047`). Commands were re-read at `c3c4991`/`11fbfe2` and the read-only parts ran
at 2026-12-28T09:30-09:33Z:

- Step 0-1 anchors: `git rev-parse HEAD`, `memory page --key rewrite.freeze` returns
  `active=true; decision=rewrite.option-c-scope-and-freeze-2026-12-22; since=2026-12-22;
  mode=rewrite-slices; resume=Track 4`; `grep -nE '^AGENTS_..._V2=' copilot.env` shows
  `:37-41` all `on` plus `:43 AGENTS_EXPANSION_PROFILE=track3-expansion-2026-12`;
  `sha256sum copilot.env` `044b4d585d7962fbe473d44d1c95784963ea7e97fea09f639427780843f2acaf`
  (`sha_mode=expansion`). All runnable read-only; the only mutation is the
  `git fetch origin main` and the expected `onweek` exit 1 pre-eligibility.
- Step 2-3: all 16 test module names exist at `c3c4991` (checked with
  `git cat-file -e c3c4991:system/tests/<name>.py`); corpus files
  `runtime/corpus/{guard,prompt,result}.jsonl` + `manifest.json` (mtime 2026-12-26 05:40)
  are present; `./agentsctl corpus verify --json` exits 0 at 09:32Z with the manifest
  `f28dbb82...` (max_age_days=8). `AGENTS_PROMPT_CORPUS` /
  `AGENTS_GUARD_CORPUS` paths exist. Step 3 differential test names exist.
- Step 4: the `awk '/^### Step 4:/...' docs/rewrite-parity-audit-readiness.md | bash`
  extractor works at `c3c4991` (line 767 is the Step 4 heading; extracted block runs and
  shows expected `FAIL rows/last` pre-window-end plus the 2 unmatched/error checks before
  the waiver-aware Step 4 script change).
- Step 5-6: `./agentsctl health --json --no-panel` exits 0 at 09:32:45Z (build `c65eb30`);
  `grep -n AGENTS_EXPANSION_PROFILE copilot.env` -> `43:AGENTS_EXPANSION_PROFILE=...`;
  `expansion_profile.compare(...)` exits 0 at 09:32Z with expansion runs=1219
  completed=1095 failed=124 usd=84.2512 merges=72 cost_per_merge=1.1702 (baseline runs=3).
- Live web probes at 09:30Z: `/` 200, `grep -c '/static/panel/'` = 9 (>= 8), panel.css
  200, `/static/index.html` 404, `/api/metrics?days=1` 200.

Stale file:line / test-name corrections at `c3c4991` (all documented here, none edited):

| Doc cite | Stale at `c3c4991` | Correct at `c3c4991` | Correct at `11fbfe2` |
|---|---|---|---|
| readiness sec 5 Steps 0-7 `:425-718` (`corpus doc:52`) | actual `:630-1134` (shifted by #1700-era sections) | `:630-1134` | `:647-1224` |
| `track4_onweek.py:84-105` (`corpus doc:53`) | `:84-105` is expected-sha tail + thresholds; thresholds are `:89-107`, `CANARY_MIN_ROWS=660` at `:105`, `CANARY_COVERAGE_RATIO` at `:106` | `:89-107` | `:89-107` |
| Step 4 script `docs/rewrite-parity-audit-readiness.md:540-625` (`corpus doc:56`) | script is `:775-903` (Step 4 heading `:767`) | `:767-904` | `:786-1067` (Step 4 heading `:786`) |
| `system/agentsctl/cli.py:9605-9629` (`corpus doc:45`) | `cmd_track4` is `:9783-9806`; `:9605-9629` is `cmd_metrics_cache`/`cmd_context_report` | `:9783-9806` | `:9783-9806` |
| readiness risk 9 `:764-769` (`corpus doc:14`) | risk 9 is `:1214-1331` (Step 3 re-verification appended) | `:1214-1331` | `:1308-1425` |

At `origin/main` `cac0a8e` (code base `9e28a05`): the expected-sha constants are
`:115-122` and the coverage thresholds are `:130-148` (`CANARY_MIN_ROWS=660`
at `:146`, `CANARY_COVERAGE_RATIO` at `:147`, max gap `:148`); the
`c3c4991`/`11fbfe2` table columns above stay as dated base anchors.

At HEAD `fbc6d46` (after #1783): `cmd_track4` is `system/agentsctl/cli.py:9788-9811`
(`:9783-9806` at `c3c4991`/`11fbfe2`); `cmd_metrics_cache` starts `:9605` and
`cmd_context_report` at `:9629`. At `origin/main` `cac0a8e` (code base
`9e28a05`, 2678 lines; was `b4a74b2` after #1794/#1796):
`KNOWN_CANARY_FALSE_POSITIVES` is `system/agentsctl/track4_onweek.py:269-293`
(was `:208-232` at `b4a74b2`; `:182-197` at `11fbfe2`), `_canary_coverage` is
`:684-764` (was `:531-613` at `b4a74b2`; `:406-475` at `c3c4991`; `:466-535`
at `11fbfe2`), the coverage thresholds are `:140-148` (`CANARY_MIN_ROWS=660`
at `:146`, `CANARY_COVERAGE_RATIO` `:147`, max gap `:148`; was `:107-115`
with `:113`/`:114`/`:115` at `b4a74b2`), and
`test_2027_gate_has_two_row_margin` is
`system/tests/test_track4_onweek.py:3952-3980` (was `:1441-1469` at
`b4a74b2`; `:1203-1225` at `c3c4991`, `:1253-1274` at `11fbfe2`); docs-only,
no code or gate change.

Test-name corrections: `system/tests/test_track4_onweek.py` still has 31 tests at
`c3c4991` (`CanaryCoverageGateMarginTests` at `:1089-1225`; step 4 rehearsal quoted 25;
`test_metrics_v2.py` current canary test `test_shipped_schedule_arms_canary_every_15m_on_home`
`:520-542` as recorded in `ops.track4-audit-anchors-c3c4991`); all module names in the
Step 2 command resolve. The corpus doc's `track4 onweek` snapshot was `drift=[]` on
2026-12-26; at `c3c4991` the live drift is the three `metrics_v2` entries above.

## 4. Limits and follow-ups (what the gate tick could still see red)

- Before G3 close-out (2026-12-31T03:30Z): if only the 2026-12-31T03:30Z close-out removes
  `AGENTS_EXPANSION_PROFILE` and `copilot.env` reaches sha `e998e9b1...`, `env.sha_mode`
  moves `expansion` -> `post_closeout`; until then at/after 03:30Z a still-set profile line
  adds `expansion_profile_still_set` + `copilot_env_sha_mismatch` (and
  `expansion_closeout_missing` if the after row is absent, `docs/rewrite-track4-expansion-closeout-rehearsal-2026-12-27.md:62-73`).
  The real 13:15Z gate tick runs live; `--now 2027-01-01T13:15:00Z` today's copy shows
  `expansion_profile_still_set`, `copilot_env_sha_mismatch`, `expansion_closeout_missing`,
  `canary_coverage_low:metrics_v2,panel_static_v2`, `canary_stale_end:*`, `canary_error:metrics_v2`,
  `canary_unmatched:metrics_v2` because the future clock sees the pre-closeout env and
  the partial logs.
- `canary_error`/`canary_unmatched` on `metrics_v2` remain in `drift` until the waiver/fix
  PR #1768 (`9df95c5` then `11fbfe2`) is deployed live (supervisor at `c65eb30` at 09:23Z
  predates it); after deployment those two exact rows are waived and the drift list drops
  to `canary_coverage_low:metrics_v2` (and to `[]` after 2026-12-31T05:30:25Z with no new
  gap).
- `panel_static_v2` is `ok=true` now; its `last_ok` requires a row >= `2027-01-01T12:34:03Z`
  (window_end - 30m) and `rows_ok` 660; keep `sched_panel_static_shadow` enabled.
- Router fallback: `runtime/usage/shadow/router_fallback.jsonl` is absent (`present=false`,
  0 rows) and `supervisor.log` has 0 in-window tracebacks at 09:23:51Z; any post-flip row
  emits `router_fallback:<N>` and makes `eligible=false` (`readiness sec 6 risk 1`).
- `sched_metrics_v2_shadow` / `sched_panel_static_shadow` must stay enabled through the
  gate (do not delete before 13:04:05Z; `docs/rewrite-retirement-step4-rehearsal-2026-12-27.md:334-381`);
  any new > 1800s unwaived gap fails `gap_ok`, and three more missed metrics slots fail
  `rows_ok` (662 - 3 = 659 < 660); 2026-12-30 update: the live ledger is zero-slack (442 rows at 06:34Z, 17 missed slots, 5 catch-up rows, 12 net short of 672), so one further missed slot (660 - 1 = 659 < 660) now fails `rows_ok` and G2 reports `canary_coverage_low:metrics_v2`. `lift_gates` G7 now validates both producer schedules
  and fails closed with `canary_schedule_missing:<id>` / `canary_schedule_changed:<id>:<problems>`
  (`docs/rewrite-si-reenable-runbook.md:19`, `system/agentsctl/track4_onweek.py:1597-1614`, `:1795-1810` at `origin/main` `cac0a8e`; was `:1625-1779`).
- The gate reports per-flag eligibility at 13:15Z (`sched_track4_retirement_verify`);
  `ops` retirement re-audit + `reviewer` parity audit still gate `rewrite.freeze`
  `active=false` (`docs/rewrite-retirement-audit.md:215-223`). This rehearsal does not
  change any of those.

## 5. Validation

```
git diff --check && python3 -m unittest system.tests.test_track4_onweek
```
