# Track 4 G4 parity re-audit procedure dry-run rehearsal (2026-12-27)

Status: docs-only dry-run rehearsal of the repeatable 2027-01-01 parity
re-audit procedure (`docs/rewrite-parity-audit-readiness.md` sec 5 Steps 0-7),
owner `reviewer`, run at origin/main `68692e31912b4431f65e369b03c3c22a8ccc8b71`
(2026-12-27T23:25Z-23:52Z); the checkout used was the throwaway worktree
`agents.worktrees/msg-1798413772515ae1dd7`, fast-forwarded from the dispatch's
observed `cebb631` to `68692e3` (PR #1734, docs-only). No flag, `copilot.env`,
`system/config/org.json`, `system/config/schedules.json`, `rewrite.freeze`, SI
row, `KNOWN_STALL_GAPS`, static asset or the 2027-01-01 gate was changed; the
only write is this report. The readiness doc, retirement audit, SI-loop audit
and behaviour contract are unchanged in this PR.

Anchor refresh (docs-only slice `msg_17984921534113569f4`, 2026-12-28):
`scheduler.py`/`test_scheduler_jobs.py` anchors re-derived at `origin/main`
`aa964a4` (post-#1797; `68692e3` and `6f52e90` labels kept); no code, flag,
config, `rewrite.freeze`, SI row or gate changed.

Anchor refresh (docs-only slice, 2026-12-30 at `origin/main` `9e28a05`,
post-#1854/#1855 and re-derived after #1856/#1857): the
`track4_onweek.py`/`test_track4_onweek.py`/`schedules.json` anchors were
re-derived by symbol (`EXPECTED_ENV_SHA256`/`EXPECTED_ENV_SHA256_BY_MODE`
`:115-122`, `_check_env` `:519-571`, `_check_expansion` `:1089-1275`;
`test_shipped_schedules_and_loader` `:1151-1287`);
`sched_expansion_week_verify` `:149-163`, `sched_track4_onweek_health`
`:164-173`, `sched_track4_retirement_verify` `:174-186`,
`sched_track4_retirement_reaudit` `:187-201`, `sched_track4_g5_reaudit`
`:202-216`, `sched_self_improvement` `:228-239`); dated
`68692e3`/`b4a74b2`/`aa964a4` labels stay as history; no code, flag, config,
`rewrite.freeze`, SI row or gate changed.

**Verdict: PASS pre-gate with conditions (procedure executable end to end).**
The procedure's commands run and the on-path evidence is healthy, but the
rehearsal found: a new live `metrics_v2` canary error row at 23:27:28Z
(`LockTimeoutError`, the first since the flip) which adds `canary_error` and
`canary_unmatched` drift beside `canary_coverage_low`; stale/moved anchors in
the procedure's Step 5 router fallback prose and in the four relied-on docs
(most visibly `guard-tool.py:2409-2413` in readiness sec 5/6 and all
`guard-tool.py` rule anchors in contract sec 3 after the Step 1b split); and
the Step 2 baseline test count has grown from 464 to 480. The conditions are
listed in sec 6; none blocks the procedure's execution today.

## 1. Base and scope

| Item | Value |
|---|---|
| Origin/main checked out | `68692e31912b4431f65e369b03c3c22a8ccc8b71` (2026-12-27T23:25Z; PR #1734 docs-only on top of `cebb631`) |
| Head reported by `git rev-parse HEAD` (org checkout) | `cebb63115b104c7652bed1f8cb42cec0fb7758b7` (one docs-only commit behind) |
| Open PRs at the same time | #1727 (docs/split prompts, Step 1a) conflicting; #1731 (F12 proposal) mergeable, changes requested |
| Rehearsal checkout | `/home/user/projects/agents.worktrees/msg-1798413772515ae1dd7`, branch `agent/reviewer/track4-parity-audit-rehearsal-20261227` |
| Runtime inspected | `/home/user/projects/agents/runtime` (read-only) |

Commands below run from `/home/user/projects/agents` unless the worktree is
named. "Worktree" means the rehearsal checkout at `68692e3`. Raw command
outputs are summarized; no payload/token is copied.

## 2. Step 0 and Step 1 pre-eligibility checks (read-only)

### Step 0

```
git rev-parse HEAD
git fetch --quiet origin main && git log --oneline -1 origin/main
./agentsctl memory page --key rewrite.freeze --max-chars 300
./agentsctl track4 onweek --json
cat runtime/usage/track4_onweek/report.json 2>/dev/null || true
```

Observed:
- `git rev-parse HEAD` -> `cebb63115b104c7652bed1f8cb42cec0fb7758b7`.
- `origin/main` -> `68692e3 docs: Track 4 Step 2 panel retirement dry-run rehearsal report (#1734)`.
- `memory page rewrite.freeze` -> `active=true; decision=rewrite.option-c-scope-and-freeze-2026-12-22; since=2026-12-22; mode=rewrite-slices; resume=Track 4`.
- `track4 onweek --json` exits 1 pre-2027-01-01 by design (judge JSON). First
  run at 23:25:56Z: `ok=false`, `eligible=false`, `flags_eligible=false`,
  `clock_eligible=false`, `drift=["canary_coverage_low:metrics_v2"]`, five flags
  `mode=on`, `sha256_ok=true` (`044b4d58...`, `expected_mode=expansion`),
  metrics canary 222 post-flip / 222 matched / 0 errors / coverage
  `rows=222<min_rows=229`, panel canary 231/231 matched / 0 errors, shadow
  logs static, `fallback.present=false`, `supervisor.tracebacks_since_flip=0`,
  expansion `status=pending`.
- A later re-run at 23:47:21Z and 23:51:05Z now reads `drift=["canary_coverage_low:metrics_v2","canary_error:metrics_v2","canary_unmatched:metrics_v2"]`
  (metrics 225 post-flip / 224 matched / 1 error; see sec 4a). This is a live
  new event, not a procedure failure.
- `runtime/usage/track4_onweek/report.json` is the 6h job's last write (latest
  canary `last_ts=2026-12-27T22:00:24Z`); it is older than this run and is
  expected to update on the next 6h tick.

### Step 1

```
grep -nE '^AGENTS_(GUARD_ENGINE|PROMPT_BUILDER|RUNNER_STAGES|METRICS|PANEL_STATIC)_V2=' copilot.env
stat -c '%a' copilot.env; sha256sum copilot.env
grep -n 'supervisor started' runtime/logs/supervisor.log | tail -20
cat runtime/process.json; cat runtime/web.json
grep -nE 'AGENTS_EXPANSION_PROFILE' copilot.env || true
```

Observed: lines 37-41 all `=on` (`AGENTS_GUARD_ENGINE_V2`, `AGENTS_PROMPT_BUILDER_V2`,
`AGENTS_RUNNER_STAGES_V2`, `AGENTS_PANEL_STATIC_V2`, `AGENTS_METRICS_V2`),
`AGENTS_EXPANSION_PROFILE=track3-expansion-2026-12` at line 43; `mode 600`;
`sha256sum copilot.env` -> `044b4d585d7962fbe473d44d1c95784963ea7e97fea09f639427780843f2acaf` (expansion mode).
`grep 'supervisor started' | tail -20` shows restarts from `2026-12-27T04:03Z`
to `2026-12-27T23:03:26Z` (`build=cebb631`, pid 3771063); every one after the
flip ran with the five flags `on` (`runtime/process.json` build `cebb631`,
`runtime/web.json` build `cebb631` started 23:03:24Z). Shadow logs last rows:
guard 13:03:34Z, prompt 12:47:38Z, runner 13:03:55Z; zero rows after
2026-12-25T13:04:05Z (reported by onweek `shadow_static`).

### Config check (extra, not in the procedure text)

`./agentsctl config --json` -> `ok=true`, `counts.read=19`, `unread=0`,
`local_override=3`, `read_with_no_default=["agents"]`, `defaults_with_no_reader=[]`.
No unexpected key drift.

## 3. Step 2 on-path regression suites

Current sec 5 Step 2 list (16 modules) run per module and combined, both with
the six flags unset and with the live `copilot.env` env exported, with
`AGENTS_PROMPT_CORPUS=/home/user/projects/agents/runtime/corpus/prompt.jsonl`
and `TMPDIR=/tmp`:

```
env -u AGENTS_GUARD_ENGINE_V2 -u AGENTS_PROMPT_BUILDER_V2 \
    -u AGENTS_RUNNER_STAGES_V2 -u AGENTS_METRICS_V2 \
    -u AGENTS_PANEL_STATIC_V2 -u AGENTS_EXPANSION_PROFILE \
  AGENTS_PROMPT_CORPUS=/home/user/projects/agents/runtime/corpus/prompt.jsonl \
  TMPDIR=/tmp python3 -m unittest <16 modules>
```

| Module | Doc baseline (0c97ac1) | Unset | Live env | Match |
|---|---:|---:|---:|---|
| `test_guard_engine_v2` | 24 | 24 OK | 24 OK | |
| `test_prompt_builder_v2` | 15 | 15 OK | 15 OK | |
| `test_runner_stages_v2` | 11 | 11 OK | 11 OK | |
| `test_metrics_v2` | 17 | 17 OK | 17 OK | |
| `test_panel_split` | 9 | 9 OK | 9 OK | |
| `test_web_panel_static` | 7 | 7 OK | 7 OK | |
| `test_panel_shadow` | 7 | 7 OK | 7 OK | |
| `test_panel_drift` | 3 | 3 OK | 3 OK | |
| `test_guard_approval` | 11 | 11 OK | 11 OK | |
| `test_guard_rules` | 6 | 6 OK | 6 OK | |
| `test_expansion_profile` | 10 | 10 OK | 10 OK | |
| `test_static_index` | 270 | **280 OK** | **280 OK** | +10 since 0c97ac1 |
| `test_track4_onweek` | 25 | **31 OK** | **31 OK** | +6 since 0c97ac1 |
| `test_track0_freeze` | 23 | 23 OK | 23 OK | |
| `test_router_fallback` | 14 | 14 OK | 14 OK | |
| `test_project_report` | 12 | 12 OK | 12 OK | |
| **Total** | **464** | **480 OK**, 0 failures/errors, 0 skipped | **480 OK**, 0 failures/errors, 0 skipped | |

- Combined unset run: `Ran 480 tests in 59.026s` / `OK`; combined live run:
  `Ran 480 tests in 100.434s` / `OK`. No live-vs-unset mismatch on any module.
- The doc's "test count >= the 464 baseline at 0c97ac1" threshold is still
  satisfied (480 >= 464); the per-module counts for `test_static_index` (270 ->
  280) and `test_track4_onweek` (25 -> 31) in the procedure text are stale.
- Contract acceptance check: `TMPDIR=/tmp python3 -m unittest system.tests.test_deviation`
  -> `Ran 187 tests in 0.640s` / `OK`, exit 0 (also OK with the live env
  exported: 187 tests, `OK`).
- Historical F12 env-isolation (`d085f16`, PR #1732) holds: the live-env run is
  green across all 16 modules (no `AGENTS_PANEL_STATIC_V2` or expansion
  profile leakage).

## 4. Step 3 corpus differentials (read-only, no extract)

```
AGENTS_GUARD_CORPUS=/home/user/projects/agents/runtime/corpus/guard.jsonl \
  TMPDIR=/tmp python3 -m unittest system.tests.test_guard_differential -v
AGENTS_PROMPT_CORPUS=/home/user/projects/agents/runtime/corpus/prompt.jsonl \
  TMPDIR=/tmp python3 -m unittest system.tests.test_prompt_differential -v
./agentsctl corpus verify --json
```

Observed:
- Guard differential: `Ran 5 tests in 111.892s` / `OK`;
  `guard differential: compared=55133 differences=0` (0 skipped). Without
  `AGENTS_GUARD_CORPUS` the module skips 2/5 — the env is required for the
  gate, as the procedure says.
- Prompt differential: `Ran 7 tests in 142.939s` / `OK`;
  `prompt replay: compared=2202 identical=2202 differences=0`;
  `prompt baseline: cases=2202 skipped=61 sha256=6efdef37...`;
  recorded transcript comparison `compared=1942 identical=0 differences=1942
  missing_transcripts=260 unclassified=0` (classified under named sec 5
  rules). Zero skips.
- `./agentsctl corpus verify --json` exit 0: `ok=true`,
  `manifest_sha256=f28dbb82910f9d3b0fb2df49b0e5ba8e8532a0d770a7d65cf3ad70987eb23972`,
  `data_through=2026-12-26T10:33:33.963Z`, `window_days=7`,
  `max_age_days=8`; summary lines: guard `compared=55133 differences=0
  unclassified=0 verdict=pass`, prompt `baseline=2202 replay_compared=2202
  replay_differences=0 recorded_differences=1942 unclassified=0
  unnamed_rules=0 verdict=pass`, result `compared=1630 differences=0
  unclassified=0 verdict=pass`. Manifest `manifest_sha256` equals the file
  sha256 `d13bf4d6...`. `data_through` age at 2026-12-27T23:48Z is 1.55 days
  (< 8 max), fresh/non-stale; harness gate verdict `pass` for guard, prompt,
  result. `corpus extract` was not run.

## 5. Step 4 canary/shadow evidence and Step 5 fallback/supervisor

### 4a. Canary and shadow

The Step 4 JSONL script is hard-coded to the fixed seven-day window ending
2027-01-01T13:04:05Z, so before the gate it correctly FAILs `metrics-rows`,
`metrics-last`, `panel-rows`, `panel-last`; the live-safe scale is the
`track4 onweek --json` report, which scales `min_rows` to the elapsed slots.
Run at 2026-12-27T23:25:56Z:

| Check | metrics_v2 | panel_static_v2 |
|---|---:|---:|
| post-flip rows | 222 | 231 |
| matched | 222/222 | 231/231 |
| errors / differences | 0 / 0 | 0 / 0 |
| flag modes | `on: 222` | `on: 231` |
| cadence gaps (all waived-known) | 9 windows | 4 windows |
| max gap / max unwaived gap | 5075s / 1765s (<=1800s) | 2687s / 1792s (<=1800s) |
| first row / last row | 13:15:25Z / 23:00:23Z | 13:16:25Z / 23:16:37Z |
| coverage `rows` vs scaled `min_rows` | 222 < 229 (scaled; full-week 660) | 231 >= 229 |

Shadow logs: guard_engine_v2 `after_flip_rows=0` (last 13:03:34Z),
prompt_builder_v2 `after_flip_rows=0` (last 12:47:38Z), runner_stages_v2
`after_flip_rows=0` (last 13:03:55Z) — all static after the flip.

**New live event (2026-12-27T23:27:28Z):** a post-flip `metrics_v2` canary row
recorded `flag=on`, `matched=false`, `error=LockTimeoutError` (the first
matched/error event since the flip). At 23:47:21Z and 23:51:05Z
`track4 onweek --json` reads `drift=["canary_coverage_low:metrics_v2",
"canary_error:metrics_v2", "canary_unmatched:metrics_v2"]` (metrics 225
post-flip / 224 matched / 1 error). The next normal slot rows are matched
again: 23:34:55Z and 23:45:24Z `matched=true`, flag `on`, `changed_blocks=[]`.
This must be triaged/explained (or naturally exhausted if the gate re-run's
threshold window is reconsidered) before the 2027-01-01 gate; an unexplained
canary error row is a named difference per the procedure. The Step 4 script
also FAILs `metrics-matched`/`metrics-errors` on that row until it ages out or
is explained.

### 4b. Step 5 fallback and supervisor

`./agentsctl track4 onweek --json` reports `fallback`: `stage=router_fallback`,
`log=runtime/usage/shadow/router_fallback.jsonl`, `present=false`, `rows=0`,
`rows_since_flip=0`, `undated_rows=0`, `window_start=2026-12-25T13:04:05Z`,
`last_ts=""`, `sha256=""`, `ok=true`; `supervisor`: `present=true`,
`bytes_scanned=22021949`, `lines_scanned=309559`, `window_start=2026-12-25T13:04:05Z`,
`in_window=true`, `tracebacks_since_flip=0`, `first_ts=2026-12-25T13:04:05Z`,
`last_ts=2026-12-27T23:41:07Z`, `ok=true`. The manual Step 5 cross-checks
also pass: fallback JSON prints `PASS router-fallback-0`; the traceback scan
prints `PASS fallback-tracebacks`; `./agentsctl health --json --no-panel`
exits 0 (all shown checks ok, panel skipped).

## 6. Step 6 expansion close-out and Step 7 handoff

- `sched_expansion_week_verify` cron `30 3 31 12 *` UTC, location home,
  `outside_window=true`; `sched_track4_onweek_health` every 6h and
  `sched_track4_retirement_verify` cron `15 13 1 1 *` UTC are present in
  `system/config/schedules.json` (lines 138-151, 153-174). `expansion` block:
  `schedule_ok=true`, `window_ok=true`, `profile=track3-expansion-2026-12`,
  `window_end=2026-12-31T03:15:00Z`, `verify_at=2026-12-31T03:30:00Z`,
  `after_row_pending=true`, `status=pending`, `satisfied=false` — correct
  before 2026-12-31T03:30Z.
- The Step 6 read-only `ep.compare(...)` command runs now and returns
  baseline runs=3 / expansion runs=1035 over the tracked window (not a gate
  value until close-out; recorded here only to show the command executes).
  `docs/behaviour-contract.md:969` still carries `**After row: pending**` as
  expected.
- Step 7 handoff fields are all present in the onweek JSON: `fallback`
  (`present`, `rows`, `rows_since_flip`, `undated_rows`, `last_ts`) and
  `supervisor` (`present`, `lines_scanned`, `tracebacks_since_flip`,
  `first_ts`, `last_ts`); `env.sha_mode=expansion`, `env.expected_mode=expansion`,
  `env.sha256_ok=true`; five flags `on` with clock starts unchanged
  (13:04:05Z; panel 13:04:03Z).

## 7. Anchor and command validation at `68692e3`

Every `path:line` in readiness sec 5 Steps 0-7 was checked against the
checked-out head; every anchor in the four relied-on docs was checked against
its blamed base and mapped forward. Commands in Steps 0-7 all execute; the
only command-text gap is the Step 5 prose (below).

### 7a. Readiness procedure sec 5 (Steps 0-7)

| Anchor (doc) | Issue at `68692e3` | Corrected |
|---|---|---|
| `guard-tool.py:2409-2413` (readiness sec 5 Step 5 and sec 6 risk 1, lines 986/1139) | Moves to the Step 1b adapter `_routed_evaluate`; old lines now exceed the 598-line hook. `_record_router_fallback` is at `:536-550`. | `system/hooks/guard-tool.py:571-575` (record call `:574`) and `:536-550` |
| `guard_router.py:91-102`, `prompt_router.py:136-147`, `runner_router.py:118-130`, `metrics_router.py:112-121`, `shadow.py:118` | `guard_router.py:91-102`, `prompt_router.py:136-147`, `runner_router.py:118-130`, `metrics_router.py:112-121`, `shadow.py:118` are all at HEAD (`metrics_router` fallback block is `:111-121`). | unchanged (prose ranges still include the record call) |
| `track4_onweek.py:115-122,406-571` at `9e28a05` (Step 1) and `:115-122,505-571` (Step 6); was `80-81,258-320` / `80-87,243-320` | Present: env sha constants at 80-81, `_env_sha_mode` 248, `_env_expected_mode` 258, `_check_env` 266-320, `_env_sha256_by_mode` 181-186; the range covers the method. Fine. | unchanged |
| Step 2 suite list and 464 baseline | All 16 modules exist; counts now total 480: `test_static_index` 280, `test_track4_onweek` 31. Update the baseline sentence/lists. | 464 -> 480 baseline at `68692e3` |

Step 4 script thresholds are correct: `CANARY_MIN_ROWS`/`MIN_ROWS=660`,
`MAX_GAP=30m`, first row within 30m of 13:04:05Z/13:04:03Z, last within 30m
of 2027-01-01T13:04:05Z/13:04:03Z, 13 waived `KNOWN_STALL_GAPS` intervals (9
metrics + 4 panel) mirror `track4_onweek.py:105-107,141-159,160` exactly.
Step 3 commands are exact and pass. Step 6 depends on
`sched_expansion_week_verify`; the only pending fields are `status=pending`
and `after_row_pending=true` (expected).

### 7b. `docs/rewrite-retirement-audit.md` (base `6f52e90`)

Sec 6.1/6.2 anchors that moved at `68692e3`, right column re-anchored to
current HEAD `dcf16ef` after #1783 (left column = historical doc anchor at base
`6f52e90`; `68692e3` values remain labelled where changed):

| Historical doc anchor | Current |
|---|---|
| `guard-tool.py:2416-2432` `main` | `system/hooks/guard-tool.py:578-594` |
| `guard-tool.py:1531-1560` `_write_pending` | `:400-430` |
| `guard-tool.py:1582-1652` `_consume_approval` | `:451-521` |
| `guard-tool.py:405-491` `_load_rules` | `:188-274` |
| `guard-tool.py:392-402` expansion | `:175-185` |
| `guard-tool.py:2069-2249` legacy `evaluate` | `system/agentsctl/guard_legacy.py:1587-1866` |
| `guard-tool.py:2367-2374` flag read | `system/hooks/guard-tool.py:529-533` |
| `guard-tool.py:2391-2413` `_routed_evaluate` | `:553-575` |
| `guard_router.py` `decide` `:76-122`, flag `:30-50`, fallback `:91-102` | `system/agentsctl/guard_router.py:76-122`, `:30-50`, `:91-102` (unchanged) |
| `org.json:54-61` hook entry | `system/config/org.json:55-62` (`tool.pre` guard-tool at `:61`) |
| `prompts.py:33` | `system/agentsctl/prompt_blocks.py:25` (`CACHE_BREAKPOINT`, re-exported at `prompts.py:28`) / router `prompt_router.py:27`; v2 import `prompt_builder_v2.py:33` |
| `prompt_builder_v2.py:33` | unchanged |
| `runner.py` call sites `:32-33,5358-5361,5799-5822,6414-6417,6611-6634` | `:33-34,5600-5603,6081-6104,6759-6762,6958-6981` (moved by #1729; at `dcf16ef`: `:33-34,5569-5572,6050-6073,6712-6715,6911-6934`; at `68692e3`: `:33-34,5448-5451,~5920-5940,6591-6594,6790-6813`) |
| `runner.py` 12 router sites `:587,3988,7099,7659,7778,8071,8225,8329,8339,8396,8594,8607` | `:588,4226,7472,8035,8156,8460,8614,8718,8728,8785,8987,9000` (at `dcf16ef`: `:588,4199,7408,7968,8087,8380,8534,8638,8648,8705,8903,8916`; at `68692e3`: `:588,4078,7287,7847,7966,8259,8413,8517,8527,8584,8782,8795`) |
| `metrics_v2.py:22-56` imports | `system/agentsctl/metrics_v2.py:22-62` (now `metrics_shared`) |
| `metrics.py:4193-4341` `render_prometheus` | `system/agentsctl/metrics_shared.py:2509-2657` |
| `metrics.py:1937-2750` `snapshot` | `system/agentsctl/metrics.py:273-1101` |
| `hooks.py:845,889`, `corpus.py:29`, `low_power.py:163`, `task_budget.py:68`, `web.py:750`, `cli.py:9400`, `project_report.py:253`, `run-start.py:103` | `metrics_shared` importers: `hooks.py:845,889`; `corpus.py:29`; `low_power.py:163`; `task_budget.py:68`; `web.py:754`; `cli.py:9405` (was `:9400` at `68692e3`); `project_report.py:253`; `run-start.py:103` |
| `web.py:40-41,163-173,699-731` | `web.py:40-41,163-173,701-732` (`index_html` 163-173; split branch 701-717; off 718-732) |
| `panel_shadow.py:267,278` | `system/agentsctl/panel_shadow.py:267,278` (unchanged) |
| `panel_drift.py:29,98-101` | `system/agentsctl/panel_drift.py:29,103-108` (`REPO_PATH` 29) |
| `selfcheck.py:270-285` | `system/agentsctl/selfcheck.py:270-285` (unchanged) |
| `test_panel_split.py:57-61` | `system/tests/test_panel_split.py:58-65` |
| `test_web_answer.py:370-415` | `system/tests/test_web_answer.py:371-423` |
| `test_web_answer.py:371-415` | `:376-423` |
| `test_core.py:11798` | `system/tests/test_core.py:12165` (`web.INDEX_HTML`) |
| `test_panel_shadow.py:28,34,51,111` | `:34,40,57,117` |
| `test_track4_onweek.py:568-622` | `system/tests/test_track4_onweek.py:1151-1287` at `9e28a05` (was `:954-1008` at `b4a74b2`; `:716-770` at `68692e3`; `:884-938` at `fbc6d46`) |
| `test_panel_shadow.py:130-131,158` | `:136-137,164` |
| `test_metrics_shadow.py:85-97` | `system/tests/test_metrics_shadow.py:87-99` |

Also: `runner_stages_legacy.py` is 303 lines now (doc says 301);
`runner.py` line count in sec 1/2 (`8,598`) is stale; at HEAD `fbc6d46`
`runner.py` is 9,773 lines (9,689 at `dcf16ef`), `metrics.py` is 3,211 lines and `metrics_shared.py`
2,695 (3,196 / 2,661 at `68692e3` after Step 1c). Sec 6.3 schedule line
anchors `:80,:90,:104-105,:119-121,:134-135,:153-161,:163-174` still match
`system/config/schedules.json` (verified by grep at lines 73-174).

### 7c. `docs/rewrite-si-loop-readiness-audit.md` (base `e123a64`)

| Doc anchor | Current at HEAD `dcf16ef` (was `68692e3`) |
|---|---|
| `guard_router.py:1-18` | `system/agentsctl/guard_router.py:1-21` (docstring grew) |
| `prompt_router.py:1-18` | `system/agentsctl/prompt_router.py:1-20` |
| `runner_router.py:1-20` | `system/agentsctl/runner_router.py:1-21` |
| `metrics_router.py:30-40` | `system/agentsctl/metrics_router.py:32-42` |
| `docs/rewrite-retirement-audit.md:44-48` | `docs/rewrite-retirement-audit.md:49-53` (table rows shifted) |
| `docs/rewrite-retirement-audit.md:10-37` | `:12-42` |
| `docs/rewrite-retirement-audit.md:104-107` | `:111-114` |
| `cli.py:6742-6768` | `system/agentsctl/cli.py:6947-7005` (was `:6942-7000` at `68692e3`) |
| `selfcheck.py:469-534` | `system/agentsctl/selfcheck.py:506-583` |
| `cli.py:6676-6768` | `system/agentsctl/cli.py:6881-7005` (was `:6876-7000` at `68692e3`) |
| `backlog.py:185-199` | `system/agentsctl/backlog.py:193-207` |
| `backlog.py:1-120` | `:1-128` |
| `org/SELF-IMPROVEMENT.md:23-31` | `:23` still the directive start; section grew, range stale (verify at gate) |

### 7d. `docs/behaviour-contract.md` (base `3688b03`)

Sec 3 guard rules (all `guard-tool.py` rule anchors moved by the Step 1b
split; the legacy engine is now `system/agentsctl/guard_legacy.py`):

| Doc anchor | Current |
|---|---|
| `guard-tool.py:490` `_denial` | `guard_legacy.py:268` |
| `guard-tool.py:146-163` / `:146-160` DEFAULTS | `guard_legacy.py:22-39` / `:22-36` |
| `guard-tool.py:162-168` PR_SELF_REVIEW_REASON | `guard_legacy.py:38-44` |
| `guard-tool.py:182-186` SEND_OPERATOR_REASON | `guard_legacy.py:58-62` |
| `guard-tool.py:2191` deny_git_in_org_root | `guard_legacy.py:1729` |
| `guard-tool.py:1677` `_force_push` | `guard_legacy.py:1215` |
| `guard-tool.py:2297` `_deny_pr_merge` | `guard_legacy.py:1835` |
| `guard-tool.py:2315` `_pr_self_review_flag` | `guard_legacy.py:1853` |
| `guard-tool.py:1635` `_outbound_secret` | `guard_legacy.py:1173` |
| `guard-tool.py:1740` `_copilot_env_write` | `guard_legacy.py:1278` |
| `guard-tool.py:1880` `_create_existing_path_denial` | `guard_legacy.py:1418` |
| `guard-tool.py:1834` `_kill_preflight` | `guard_legacy.py:1372` |
| `guard-tool.py:1915` `_bash_read_verb` | `guard_legacy.py:1453` |
| `guard-tool.py:1413-1443` `_send_operator_denial` | `guard_legacy.py:1124-1154` |
| `guard-tool.py:1446` `_guard_approve_denial` | `guard_legacy.py:1157` |
| `guard-tool.py:809` `_shadowed_program_decision` | `guard_legacy.py:513` |
| `guard-tool.py:1562` `_consume_approval` | `system/hooks/guard-tool.py:451` |
| `guard-tool.py:2007` `_bash_read_route` | `guard_legacy.py:1545` |
| `system/config/org.json:73-77` deny_git_in_org_root | `system/config/org.json:75-79` |
| `system/config/org.json:67-70` run.end | `:69-72` |

Sec 5 prompt builder (historical doc anchors at base `3688b03` -> current HEAD
`53726a1` after the #1727 `prompt_blocks.py` split; the mapped `prompts.py`
lines recorded at `68692e3` were before that split): `prompts.py:2829`
`build_prompt` -> `prompts.py:943`; `prompts.py:87` CACHE_BREAKPOINT ->
`prompt_blocks.py:25`; `prompts.py:92` `split_cache_breakpoint` ->
`prompt_blocks.py:39`; `prompts.py:3551-3571` -> `prompts.py:1657-1706`;
`prompts.py:3572-3576` -> `prompts.py:1707-1711`; `prompts.py:2685`
`_memory_fact_rank` -> `prompts.py:799`; `prompts.py:89`
DEFAULT_JOURNAL_LIMIT -> `prompt_blocks.py:36`; `prompts.py:115-122`
`_context_journal_limit` -> `prompt_blocks.py:62-69`; `prompts.py:125-137` ->
`prompt_blocks.py:87-96`; `prompts.py:3210-3250` -> `prompts.py:1337-1358`;
`prompts.py:3577-3595` -> `prompts.py:1712-1730`; `memory.py:376`
`human_answers_tail` -> `memory.py:396`; `test_core.py:12514` ->
`system/tests/test_core.py:13872`; `prompts.py:195-280`
`_project_notes_limit` -> `prompt_blocks.py:233-244`; `prompts.py:3558` ->
`prompts.py:1691-1692`; `prompts.py:3553-3556` -> `prompts.py:1375-1379`.

Sec 6 schedules: `schedule_store.py:63-110` -> `:70-117`; `schedule_store.py:197-242`
-> `:205-250`; `config.py:1663-1665` -> `:1681-1683`; at `origin/main`
`aa964a4` (post-#1797; docs-only slice `msg_17984921534113569f4`; was
`:127,:102,:903,:237,:230,:78,:41,:392-416` at `b4a74b2`) `scheduler.py:121`
-> `:128`; `:96` -> `:103`; `:539` -> `:1067`; `:231` -> `:238`; `:224` ->
`:231`; `:72` -> `:79`; `:35` -> `:42`; `:386-410` -> `:393-417`;
`inbox.py:1601-1626` -> `:1612-1637`; `cli.py:6765-6781` -> `:6970-6986` (was `:6965-6981` at `68692e3`); `selfcheck.py:492-505` ->
`:530-543`; `cli.py:6784-6796` -> `:6989-7001` (was `:6984-6996` at `68692e3`); `cli.py:6797-6799` ->
`:7002-7004` (was `:6997-6999` at `68692e3`); `backlog.py:32` -> `:40`; `backlog.py:221-245` -> `:256-280`;
`system/config/schedules.json:122-132` -> `:268-278` (`sched_self_improvement` is `:228-239` at `9e28a05`).

Sec 13 panel: `backlog.py:192-198` -> `:200-206`; `cli.py:9162` -> `:9870` (was `:9865` at `68692e3`);
`test_core.py:12937-12962` -> `:14197-14222`; `static/index.html:7502-7508` ->
`:10562-10568`; `test_static_index.py:3800` -> `:3980`;
`static/index.html:11089-11106` -> `:14369-14387`; `test_static_index.py:1050`
-> `:1126`; `web.py:745-750` -> `web.py:749-754` (the earlier "stale
web.py:886 replaced by web.py:745-750" note in readiness sec 3.5/6 is itself
now stale: `web.py:890` is the log-ingest route, metrics routes are
`:749-754` and `metrics_router.snapshot` at `:1018`); `web.py:968-970` ->
`:1018-1020`; `web.py:1014` -> `:1018`; `panel_router.py:42-64` -> `:43-65`;
`web.py:699-715` -> `:701-717`; `web.py:716-730` -> `:718-732`;
`panel_shadow.py:1` unchanged.

Sec 14 limits/spend: `org.json:98-100` stop_policy -> `:100-103`;
`stop_policy.py:146-155` -> `:158-167`; `cli.py:4316` -> `:4586` (was `:4581` at `68692e3`);
`inbox.py:1781` -> `:1801`; `runner.py:3598-3613` -> `:3953-3968` (was `:3926-3941` at `dcf16ef`; `:3805-3820` at `68692e3`);
`test_core.py:6333` -> `:7034`; `org.json:124-153` spend -> `:127-156`;
`org.json:948-957` removed (schedules moved to `schedules.json`);
`context_budget.py:948` -> `:951`, `:969` -> `:973`; `prompts.py:116-148` ->
`prompt_blocks.py:62-96` (read sites `:69,94`; was `prompts.py:125-157` at `68692e3`);
`guard-tool.py:392-410` -> `:175-193`; `guard-tool.py:491` -> `:274`;
`guard_rules.py:382,396,489` -> `:382,396,494`; `runner.py:8382-8423` ->
`:9571-9612` (was `:9487-9528` at `dcf16ef`; `:9351-9392` at `68692e3`); `cli.py:6260` -> `:6465` (was `:6460` at `68692e3`); `org/WORKFLOWS.md:1626-1634` ->
`:1721-1729`; `org/SELF-IMPROVEMENT.md:15` guard row unchanged; `org.json:1005`
self-improvement row no longer in `org.json` (now `SELF-IMPROVEMENT.md:15`).

### 7e. Also stale in readiness sec 1/3/4/6 (called out, not changed here)

- Sec 3.1/3.6/6.1/6.5 cite `guard-tool.py:392-401,405-410,491`,
  `:2366-2386`, `:1575-1646`, `:1524-1555`, `:2062-2242` — all pre-Step-1b
  lines; the Step 1b split moved them into `guard_legacy.py` and the adapter
  (`:175-274`, `:553-575`, `:451-521`, `:400-430`, `guard_legacy.py:1587-1866`).
- Sec 3.4/6.3 `metrics_v2.py:22-56` is now `metrics_shared` import `:22-62`;
  `metrics.py:1937` is `:273-1101`; `render_prometheus` is in
  `metrics_shared.py:2509-2657`.
- Sec 3.2/3.3/6.1 `prompts.py` / `runner.py` / `cli.py` / `web.py` call-site
  line numbers moved with the pre-retirement slices (#1697, #1729, #1726).
- Sec 3.6 `guard-tool.py:392-401,405-410,491` -> `:175-193,274`.
- Sec 4a test count 464 -> 480 at `68692e3` (see sec 3).
- Sec 3.5/3.6/6.2 also cite `web.py:745-750` as the replacement for the stale
  `web.py:886`: at `68692e3` the metrics routes are `web.py:749-754`, so the
  "refreshed" value is itself 4 lines stale.
- Sec 6.6 `schedules.json:92` and `:102` (were `:80` and `:90`) still carry the pre-flip wording; the
  anchors are correct and the retirement PR should refresh them (already
  recorded in retirement audit sec 6.3).

## 8. Pre-gate readiness verdict

**PASS pre-gate (with the conditions below).**

Executable and green today: Step 0/1 commands and JSON checks; Step 2 all 16
suites 480 OK with flags unset and live env, plus `test_deviation` 187 OK;
Step 3 guard 55,133/0, prompt 2,202/2,202 replay 0 differences with 0 skips,
`corpus verify` ok with fresh `f28dbb82...`; Step 4 wait — the script's
fixed-window FAILs are expected pre-gate and the scaled onweek numbers are
within cadence bounds; Step 5 fallback/supervisor/traceback clean; Step 6
pending as scheduled; Step 7 fields present.

Expected pending items: seven-day clock (2027-01-01T13:04:05Z; panel
13:04:03Z), expansion window close-out (2026-12-31T03:30Z,
`after_row_pending=true`), scheduled 6h report older than this run.

Conditions to clear before the 2027-01-01 re-run:
1. **Live `metrics_v2` canary error at 2026-12-27T23:27:28Z**
   (`error=LockTimeoutError`, `matched=false`, `flag=on`): currently produces
   `canary_error:metrics_v2` and `canary_unmatched:metrics_v2` drift in
   `track4 onweek --json` and FAILs `metrics-matched`/`metrics-errors` in the
   Step 4 script. Triage/explain against a recorded cause (or confirm it is a
   bounded DB-lock wait, not a v2/legacy divergence) before the gate; the next
   rows are matched again.
2. **Stale anchors**: refresh the readiness sec 5 Step 5
   `guard-tool.py:2409-2413` (-> `:571-575`), readiness sec 6.1/6.5 and the
   retirement-audit/contract/si-loop anchors in sec 7b-7d in the retirement PR
   or a docs-only follow-up; the procedure itself still runs. The
   `track4_onweek.py`/`test_track4_onweek.py` anchors were refreshed at
   `b4a74b2` in docs-only slice `msg_1798489339144e7025b`; the
   `scheduler.py`/`test_scheduler_jobs.py` anchors were refreshed at
   `aa964a4` (post-#1797) in docs-only slice `msg_17984921534113569f4`.
3. **Step 2 baseline text**: update 464 -> 480 (`test_static_index` 280,
   `test_track4_onweek` 31); no command or test failure.

No broken command, missing evidence file or procedure gap was found that would
block the 2027-01-01 re-run; the conditional items above are evidence hygiene
and one live canary triage.
