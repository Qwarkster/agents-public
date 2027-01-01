# Composed retirement-PR dry-run rehearsal (Track 4 pre-retirement)

Owner: `ops`, 2026-12-27 (validation run 2026-12-28T03:11-04:45Z UTC). **Docs-only
report**: no retirement code change is landed in this PR; `system/agentsctl/static/index.html`,
all legacy modules, `copilot.env`, `system/config/org.json`,
`system/config/schedules.json`, `AGENTS_*_V2` flags, `rewrite.freeze`, SI rows,
`KNOWN_STALL_GAPS`, static assets and the 2027-01-01 gate are unchanged on
`main`. Task: `msg_17984111872463c5d44`; branch
`agent/ops/msg-17984111872463c5d44`; plan `docs/rewrite-retirement-pr-plan.md`
sec 1-3, audit `docs/rewrite-retirement-audit.md` sec 6.1-6.4, contract
`docs/behaviour-contract.md` sec 3, 5, 6 (`:446-566`), 13 (`:815-890`), 14.

Anchor refresh (docs-only slice `msg_17984921534113569f4`, 2026-12-28):
`supervisor.py` real-HEAD anchors re-derived at `origin/main` `aa964a4`
(post-#1797; `treeA`/`5460a42` composed-tree anchors kept labelled); no code,
flag, config, `rewrite.freeze`, SI row or gate changed.

Anchor refresh 2027-01-01 at `origin/main` `509f6ac` (docs-only; task `msg_1798815569406585ceb`): prose path:line anchors re-derived by symbol at `509f6ac` (`prompts.py:952` build_prompt, `test_core.py:2531/:2605/:8904`, `track4_onweek.py:1472`, `test_track4_onweek.py:1368-1510`, `schedules.json:117/:129`); the `COMPOSED-ANCHORS` block and `treeA`/`5460a42` composed-tree numbers stay labelled as `treeA` evidence (the block's `system/tests/panel_source.py` test-only helper exists only in the dry-run trees, not on `origin/main`); no code, flag, config, `rewrite.freeze`, SI row or gate changed.

**Verdict: PASS for composed-retirement-PR readiness at `origin/main` `5460a42`**
(dry-run composition applied end to end; see sec 5 for every pending item). The
composed edit list applies cleanly as one patch and the acceptance suites pass
at the composed tree with F12 Option A applied provisionally; the only failures
are pre-existing at clean `5460a42` (`test_tools_panel` 24 != 30 and live-env
`ProviderOverrideTests`/`test_prompt_shadow_stage`/`test_metrics_project_scope`).
Pending before the real retirement PR at rehearsal time: the 2026-12-31T03:30Z
expansion close-out, the 2027-01-01T13:04:03Z/13:04:05Z seven-day gate and
13:15Z `sched_track4_retirement_verify` tick, the `ops` retirement re-audit and
`reviewer` parity audit, and the F-S8 inbox-budget and F-S7 snapshot-deletion
decisions. F12 PR #1731 is now **merged** (`89ec30c`, 2026-12-28T04:10Z,
reviewer `Verdict: approve 5c933c5`, Option A confirmed by `main`), not pending;
the retirement PR must still apply Option A. Step 1a PR #1727 is **already
merged** (`2e7b12b`, 2026-12-28T01:44Z, on `origin/main` before this run), not
pending.

## 1. Method and validation base

- Base: `origin/main` `5460a4242a5f208fe5cf38b1360aa51d5e870aae` (#1744, fetched
  during the run). Base history includes Step 1b #1730 `f120f22`, Step 1c #1726
  `5742b37`, F13 #1732 `d085f16`, Step 1a #1727 `2e7b12b` and the Step 2-5
  rehearsal reports (#1734, #1736, #1738, #1742) and panel changes #1743/#1744.
- **Base correction vs the task text:** PR #1727 (Step 1a prompt split) is
  MERGED as `2e7b12b` (2026-12-28T01:44Z), not in review. The base therefore
  already has `system/agentsctl/prompt_blocks.py` (2,112 lines) and `prompts.py`
  at 1,913 lines (not 3,900); Step 1a's remaining deletion of the legacy
  `build_prompt` string assembly and the `prompt_router` flag branch is applied
  in this composition.
- F12 PR #1731 (`agent/ops/msg-1798396526553cc98fa`, docs-only
  `docs/rewrite-retirement-exception-policy.md`) was **OPEN** during this
  rehearsal (updated 2026-12-28T03:16Z, MERGEABLE) and is now **MERGED**
  (2026-12-28T04:10Z, `89ec30c`) with reviewer `Verdict: approve 5c933c5`;
  Option A is confirmed by `main`. Per the task, F12-dependent edits are marked
  pending PR #1731 and not re-decided here; the retirement PR must still apply
  Option A. Step 6 rehearsal PR #1745
  (`agent/ops/msg-1798405585326010ce2`) is also OPEN, so its report is not on
  `main`; its validated edit list was re-anchored at current main.
- Throwaway trees (private, discarded after the runs; no dry-run commit or
  branch pushed): extracted with `git archive origin/main | tar -x` into
  `runtime/tmp/compose-rehearsal/base` (clean), `tree` (Steps 2-6 composed,
  F12-dependent edits left pending) and `treeA` (`tree` + provisional F12
  Option A edits, used for the green acceptance evidence). `git worktree add`
  is still blocked by the read-only `.git` sandbox, the same workaround used by
  the Step 2-6 rehearsals. `system/agentsctl/static/index.html` is 21,598 lines
  at `5460a42` (21,201 at the Step 2 base).
- Live `copilot.env` at `/home/user/projects/agents/copilot.env` was read only
  (43 lines, sha256 `044b4d58...`; lines 37-41 are the five `AGENTS_*_V2=on`
  flags, line 43 is `AGENTS_EXPANSION_PROFILE`). Not edited. The post-closeout
  gate tick (2027-01-01T13:15Z) still expects the 42-line `e998e9b1...` file
  with the five flags on; the retirement PR's removal of the five lines yields
  a 37-line, 1,767-byte file with sha256
  `ddd7eb80...` (`ddd7eb80d06a6f1dd8f104a25248dff1251b07553446053ef8b5977ba33b385c`).
- No unittest asserts these doc contents (same as Step 6); validation is the
  composed tests, `test_selfcheck` and `test_track4_onweek` doc-drift tests and
  the Python line-anchor check in sec 3.6.

## 2. Composed apply checklist (ordered, at `5460a42`)

Status legend: **APPLIED** = applied in the throwaway composition; **PENDING
#1731** = F12-dependent, not applied in `tree`, applied provisionally in
`treeA`; **BASE** = already merged.

### Step 1a - prompt block-producer split (BASE + APPLIED remainder)

- **BASE**: `2e7b12b` adds `prompt_blocks.py` and re-points
  `prompt_builder_v2`, `prompt_router`, `runner`, `project_report`, `eval_suite`,
  `prompt_differential`, `selfcheck` and `cli`.
- **APPLIED**: delete `system/agentsctl/prompt_router.py`; `system/agentsctl/prompts.py:1799`
  imports `prompt_builder_v2` only; `system/agentsctl/prompts.py:1848` replaces
  `prompt_router.decide(...)` with
  `prompt_builder_v2.compose(_v2_blocks(), budgets).text`, with budgets
  `BLOCK_PREFLIGHT_CONTEXT: preflight_meta["preflight_cap"]` and (F-S8 fix)
  `BLOCK_INBOX_MESSAGE: 98_304` at `system/agentsctl/prompts.py:1856`.
- Remaining cleanup (not needed for tests): the legacy string assembly inside
  `build_prompt` (`system/agentsctl/prompts.py:952`) is still computed and discarded; deleting
  it is the rest of Step 1a's text and should land in the retirement PR.

### Step 2 - panel retirement (APPLIED)

- Delete `system/agentsctl/static/index.html` (21,598 lines; no import-time
  reader remains after the edits below).
- `system/agentsctl/panel_router.py`: rewritten split-only - removed
  `ENV_FLAG`/`MODE_OFF`/`MODE_ON`/`_OFF_VALUES`/`_ON_VALUES`, `import os`,
  `flag_mode`, `uses_split_assets`, `legacy_reachable` and the flag docstring;
  kept `STATIC_DIR`, `PANEL_DIR`, `ASSETS` (nine files including
  `panel-routines.js`), `asset_path`, `asset_names`, `content_type`,
  `shell_html`.
- `system/agentsctl/web.py`: deleted `STATIC_DIR`/`INDEX_HTML` (import-time
  read) and `index_html`; made the split branch unconditional; `/` and
  `/index.html` serve `panel_router.shell_html(build_stamp(...))`;
  `/static/panel/*` serves whitelisted assets; `/static/index.html` falls
  through to 404.
- `system/agentsctl/panel_drift.py`: `REPO_PATH` and `DEFAULT_STATIC` re-pointed
  to `system/agentsctl/static/panel/index.html`; docstring updated; `check`,
  `FIX`, `in_sync`/`behind`/`unknown` contract unchanged.
- `system/agentsctl/selfcheck.py`: `_check_panel_origin` docstring names the
  split shell; `panel_origin` name/behaviour unchanged. `email_html.py` palette
  comment updated to `panel.css`.
- `system/agentsctl/panel_shadow.py`: deleted (Step 3 canary retirement; it
  read `web.index_html`, deleted in this step).
- New test-only helper `system/tests/panel_source.py`
  (`combined_html` :33, `materialized` :41) reassembles
  `static/panel/index.html` + `panel.css` + the eight JS assets in order into
  the exact retired single document (verified byte-identical before deletion).
- Tests/harnesses updated: `test_panel_split.py` (legacy tests removed,
  split-only router invariant), `test_web_panel_static.py` (split-only, 5 tests;
  `test_static_index_route_is_retired` :103), `test_web_answer.py` (panel answer
  uses combined HTML; legacy route tests replaced by 404 tests at :374),
  `test_panel_drift.py` (`REL` split shell), `test_core.py` (`WebUiFollowTests`
  uses `panel_source.combined_html()`), `test_web_auth_loopback.py` (dropped
  `panel_router.ENV_FLAG` patch), `test_providers.py` (`initProviders` checked
  across split JS assets), `test_panel_shadow.py` deleted, and every reader
  listed in plan Step 2 + F11 + newly found `test_routines_panel.py`,
  `test_web_answer.py` shared read, screenshot/geometry helpers,
  `dock_stale_repro.py`, `history_review_overlap_check.py`,
  `panel_boot_harness.mjs` and `history_controls_harness.mjs` (default to the
  combined/split document).

### Step 3 - delete legacy flag branches, fallbacks and the five env lines (APPLIED; F12 pending)

- Guard: deleted `guard_router.py` and `guard_legacy.py`; `guard-tool.py`
  imports `guard_rules` directly and `main` (:523) calls
  `guard_rules.evaluate(event, _load_rules())` (:530); docstrings updated.
  Guard test classes/imports driving the deleted router removed
  (`test_guard_engine_v2.RouterFlagTests`, `test_guard_rules` router/shadow
  tests; parity check now compares implicit rules vs adapter `_load_rules()`).
- Prompt: deleted `prompt_router.py` (see Step 1a); router tests in
  `test_prompt_builder_v2.py` removed.
- Runner: deleted `runner_router.py` and `runner_stages_legacy.py`; `runner.py`
  imports `runner_stages_v2` and its 12 call sites call it directly, dropping
  the router-only `home`/`agent`/`run_id` kwargs; `test_runner_stages_v2.py`
  drops the legacy differential comparisons and `RunnerRouterTests`.
- Metrics: deleted `metrics_router.py`, `metrics_shadow.py`; `cli.py`,
  `web.py` (:987) and `project_report.py` call `metrics_v2.snapshot` directly;
  deleted legacy `metrics.snapshot` from `metrics.py` (`metrics.py` 3,206 ->
  2,364 lines); re-pointed 24 test files plus `test_metrics_v2.py` (57 calls)
  and added the `metrics_v2` import to each; `test_metrics_v2.py` keeps
  `MetricsV2SnapshotTests` (:148) and `MetricsV2CliTests` (:256); deleted
  `test_metrics_shadow.py`; `scheduler.py` drops the shadow imports,
  `JOB_TIMEOUTS` entry and dispatch branches; `test_scheduler_jobs.py` patches
  `scheduler.corpus_refresh` with job `corpus-refresh`;
  `test_project_report.py` keeps only the v2 report test.
- `copilot.env`: NOT edited in the tree; the dry-run models removing lines 37-41
  only (post-closeout `e998e9b1...` minus the five lines = `ddd7eb80...`).
- **PENDING #1731 (F12)**: `shadow.py` `STAGE_ROUTER_FALLBACK` +
  `record_router_fallback`, `guard-tool.py` outer `try/except` swallow (`:526`
  in the composed tree is the narrow stdin parse guard in `treeA`; in `tree` it
  is still the outer swallow), `supervisor.py` crash traceback, `track4_onweek`
  fallback check/report/render/message body, `test_router_fallback.py` deletion,
  `test_track4_onweek` `_write_fallback` + three fallback tests, and contract
  sec 1/2/3/5/8/14 + readiness Step 5 edits. `treeA` applies these
  provisionally: deletes `test_router_fallback.py`, removes `record_router_fallback`,
  narrows the stdin guard, adds `traceback.print_exc()` at `system/agentsctl/supervisor.py:660` (treeA; real HEAD insertion `:664` at `aa964a4`; current-HEAD note 2027-01-01 at `509f6ac`: `_on_done` `:808-817`, worker-crash print `:816`, no separate `traceback.print_exc()` line),
  and deletes `_check_router_fallback`/fallback fields from `track4_onweek.py`
  (the remaining mention at `:156` is a historical comment).

### Step 4 - schedules note refresh and canary retirement (APPLIED)

- `system/config/schedules.json`: deleted `sched_panel_static_shadow` and
  `sched_metrics_v2_shadow` rows (22 rows remain); replaced the 12 stale target
  strings in the three soak-verify rows `sched_track4_soak_verify` (:73),
  `sched_panel_static_soak_verify` (:88), `sched_metrics_v2_soak_verify` (:103)
  with the validated Step 4 sec 2.2 replacement sentences (the amended trailing
  clause is retained; see F-C9); `sched_track4_onweek_health` (:133) set
  `"enabled": false` (:138) with the post-gate retirement note; kept
  `sched_track4_retirement_verify` (:143) unchanged; JSON validates with 22 rows.

### Step 5 - post-retirement env (`track4_onweek.py`, tests, schedule) (APPLIED)

- `system/agentsctl/track4_onweek.py`: replaced `FLAG_SPECS`/`V2_FLAGS` with the
  explicit `LIVE_START_BY_STAGE` (:60); deleted dead
  `EXPECTED_ENV_SHA256_BY_MODE`; `POST_CLOSEOUT_ENV_SHA256` is
  `ddd7eb80...` (:78); `_check_env` (:258) returns an empty flags map (:282).
- `system/tests/test_track4_onweek.py`: `ENV_LINES` fixture drops the five
  flags; rewrote/updated `test_retirement_ok_with_retired_flags` (:255),
  `test_env_hash_mismatch_is_drift` (:268),
  `test_env_sha_reconciles_with_expansion_closeout` (:470),
  `test_time_bound_env_mode_regression` (:498),
  `test_shipped_schedules_and_loader` (:590, health `enabled=false` and planned
  state `disabled`), and the CLI flags assertion (`== {}`).

### Step 6 - doc/contract traces (APPLIED at composed tree)

- `docs/behaviour-contract.md` sec 13: refreshed newest-first anchors, split
  title/selection citations and tests, metrics bullet to direct
  `metrics_v2.snapshot` (:836), replaced the flag/rollback/canary bullet with
  the split-only nine-asset paragraph (:842), module boundary to
  `static/panel/` (:857).
- `docs/rewrite-module-map.md`: over-3,000 count now three files (:14); row 6
  refreshed (`web.py` 2,466, `static/panel/index.html` 594 + nine split assets,
  21,603 total; added `test_panel_split.py`/`test_routines_panel.py`) (:26);
  deleted the retired metrics/static/prompts over-3,000 rows; file-check
  command updated to `static/panel/*` with composed total 74,988 (:48).
- `docs/rewrite-parity-audit-readiness.md`: row `AGENTS_PANEL_STATIC_V2`
  anchors corrected; risk 4 closed (:1167); risk 5 #1719 note appended (:1182);
  risk 6 closed (:1186).
- `docs/rewrite-retirement-audit.md`: legacy count 21,598 at `:83` and `:309`.

## 3. Observed test results (exact commands and last lines)

### 3.1 Commands

Flags-unset (per suite; exact command, run from the throwaway tree root):

```
env -i PATH="/home/user/projects/agents/runtime/cli/1.0.129/node_modules/.bin:/usr/local/bin:/usr/bin:/bin" HOME="$HOME" TMPDIR=/tmp python3 -m unittest system.tests.<suite>
```

Live `copilot.env` (per suite; sources the live env file read-only):

```
( set -a; PATH="/home/user/projects/agents/runtime/cli/1.0.129/node_modules/.bin:/usr/local/bin:/usr/bin:/bin"; . /home/user/projects/agents/copilot.env; set +a; TMPDIR=/tmp python3 -m unittest system.tests.<suite> )
```

The `.../runtime/cli/1.0.129/node_modules/.bin` PATH entry (the
`AGENTS_COPILOT_BIN` directory) is required: without it `test_core` reports
~31 failures + 3 errors from the spawn preflight, unrelated to retirement.
Combined acceptance runs used the same PATH/TMPDIR with the 48-module list
(all Step 1-5 suites plus the Step 2 reader list, `test_core` and
`test_deviation`) in one `python3 -m unittest` invocation per environment.

### 3.2 Per-suite results at composed tree with F12 Option A provisional (`treeA`)

Each cell is the exact last `Ran N tests ...` line plus verdict.

| Suite | five v2 flags unset | live `copilot.env` |
|---|---|---|
| `test_prompt_builder_v2` | Ran 10 tests in 0.039s / OK (skipped=1) | Ran 10 tests in 0.043s / OK (skipped=1) |
| `test_prompt_limits` | Ran 7 tests in 0.018s / OK | Ran 7 tests in 0.018s / OK |
| `test_prompt_skills` | Ran 24 tests in 2.088s / OK | Ran 24 tests in 2.087s / OK |
| `test_prompt_repomap` | Ran 7 tests in 0.035s / OK | Ran 7 tests in 0.038s / OK |
| `test_prompt_differential` | Ran 7 tests in 0.009s / OK (skipped=3) | Ran 7 tests in 0.008s / OK (skipped=3) |
| `test_prompt_shadow_stage` | Ran 5 tests in 0.090s / OK | Ran 5 tests in 0.107s / FAILED (failures=1) |
| `test_prompt_shadow_remaining` | Ran 7 tests in 0.198s / OK | Ran 7 tests in 0.249s / OK |
| `test_guard_engine_v2` | Ran 18 tests in 0.017s / OK | Ran 18 tests in 0.033s / OK |
| `test_guard_approval` | Ran 11 tests in 1.227s / OK | Ran 11 tests in 1.177s / OK |
| `test_guard_rules` | Ran 4 tests in 0.008s / OK | Ran 4 tests in 0.011s / OK |
| `test_tool_guard_hook` | Ran 111 tests in 21.050s / OK | Ran 111 tests in 20.586s / OK |
| `test_runner_stages_v2` | Ran 6 tests in 0.001s / OK | Ran 6 tests in 0.001s / OK |
| `test_metrics_v2` | Ran 8 tests in 1.258s / OK | Ran 8 tests in 1.656s / OK |
| `test_metrics` | Ran 23 tests in 0.631s / OK | Ran 23 tests in 0.663s / OK |
| `test_metrics_untagged` | Ran 12 tests in 0.253s / OK | Ran 12 tests in 0.278s / OK |
| `test_metrics_series` | Ran 12 tests in 0.082s / OK | Ran 12 tests in 0.085s / OK |
| `test_metrics_tokens` | Ran 9 tests in 0.040s / OK | Ran 9 tests in 0.042s / OK |
| `test_metrics_project_scope` | Ran 10 tests in 0.201s / OK | Ran 10 tests in 9.803s / FAILED (errors=1) |
| `test_metrics_window` | Ran 10 tests in 0.081s / OK | Ran 10 tests in 0.100s / OK |
| `test_metrics_tool_failures` | Ran 12 tests in 0.058s / OK | Ran 12 tests in 0.054s / OK |
| `test_panel_split` | Ran 7 tests in 2.913s / OK | Ran 7 tests in 2.967s / OK |
| `test_static_index` | Ran 286 tests in 27.072s / OK | Ran 286 tests in 34.164s / OK |
| `test_web_panel_static` | Ran 5 tests in 2.741s / OK | Ran 5 tests in 2.744s / OK |
| `test_web_answer` | Ran 17 tests in 9.236s / OK | Ran 17 tests in 9.284s / OK |
| `test_web_auth_loopback` | Ran 10 tests in 1.095s / OK | Ran 10 tests in 1.075s / OK |
| `test_panel_drift` | Ran 3 tests in 0.155s / OK | Ran 3 tests in 0.142s / OK |
| `test_selfcheck` | Ran 48 tests in 7.225s / OK | Ran 48 tests in 9.308s / OK |
| `test_providers` | Ran 11 tests in 3.257s / OK | Ran 11 tests in 3.294s / OK |
| `test_project_report` | Ran 9 tests in 0.438s / OK | Ran 9 tests in 0.754s / OK |
| `test_scheduler_jobs` | Ran 11 tests in 0.765s / OK | Ran 11 tests in 0.770s / OK |
| `test_track4_onweek` | Ran 28 tests in 0.541s / OK | Ran 28 tests in 0.503s / OK |
| `test_help` | Ran 11 tests in 2.123s / OK | Ran 11 tests in 2.126s / OK |
| `test_notes_panel` | Ran 22 tests in 2.020s / OK | Ran 22 tests in 2.485s / OK |
| `test_panel_boot` | Ran 2 tests in 2.912s / OK | Ran 2 tests in 2.975s / OK |
| `test_panel_containers` | Ran 55 tests in 2.575s / OK | Ran 55 tests in 3.379s / OK |
| `test_tools_panel` | Ran 15 tests in 3.538s / FAILED (failures=1) | Ran 15 tests in 3.473s / FAILED (failures=1) |
| `test_project_services_panel` | Ran 19 tests in 1.822s / OK | Ran 19 tests in 2.502s / OK |
| `test_dock_adjacent_drop` | Ran 4 tests in 0.661s / OK | Ran 4 tests in 0.799s / OK |
| `test_dock_drop_bands` | Ran 6 tests in 5.325s / OK | Ran 6 tests in 7.060s / OK |
| `test_mobile_panel_selection` | Ran 1 test in 1.468s / OK | Ran 1 test in 1.511s / OK |
| `test_panel_selection` | Ran 27 tests in 18.045s / OK | Ran 27 tests in 17.319s / OK |
| `test_send_project_picker` | Ran 22 tests in 2.198s / OK | Ran 22 tests in 2.846s / OK |
| `test_mobile_drive_shell` | Ran 20 tests in 0.151s / OK | Ran 20 tests in 0.210s / OK |
| `test_web_backlog` | Ran 18 tests in 1.690s / OK | Ran 18 tests in 1.968s / OK |
| `test_web_projects` | Ran 18 tests in 2.105s / OK | Ran 18 tests in 2.177s / OK |
| `test_routines_panel` | Ran 15 tests in 2.172s / OK | Ran 15 tests in 2.372s / OK |
| `test_core` | Ran 834 tests in 35.728s / OK (skipped=30) | Ran 834 tests in 44.451s / FAILED (failures=4, skipped=30) |
| `test_deviation` | Ran 187 tests in 0.533s / OK | Ran 187 tests in 0.537s / OK |

Deleted by the composed edit list: `test_metrics_shadow` (baseline 15 tests,
`OK`), `test_panel_shadow` (baseline 7 tests, `OK`), `test_router_fallback`
(F12 Option A deletes it; baseline 14 tests `OK`). In the F12-pending tree
(`tree`) `test_router_fallback` fails:

```
env -i PATH=/usr/local/bin:/usr/bin:/bin HOME="$HOME" TMPDIR=/tmp python3 -m unittest system.tests.test_router_fallback
ImportError: cannot import name 'guard_router' from 'agentsctl' (...)
Ran 1 test in 0.000s
FAILED (errors=1)
```

(tested without the copilot-bin PATH because the import fails before any test
runs; see F-C2).

### 3.3 Combined acceptance list (all 48 modules in one process)

| Tree / env | Last lines |
|---|---|
| `tree` (F12 pending), flags unset | Ran 2027 tests in 162.247s / FAILED (failures=1, skipped=34) |
| `tree` (F12 pending), live `copilot.env` | Ran 2027 tests in 203.769s / FAILED (failures=5, skipped=34) |
| `treeA` (F12 Option A), flags unset | Ran 2024 tests in 168.736s / FAILED (failures=1, skipped=34) |
| `treeA` (F12 Option A), live `copilot.env` | Ran 2024 tests in 205.987s / FAILED (failures=5, skipped=34) |

`tree` and `treeA` combined failures: `test_tools_panel` pre-existing
(`test_bundled_snapshot_renders_when_live_docs_are_unavailable`, 24 != 30,
fails identically on clean `base`); live combined adds the 4
`test_core.ProviderOverrideTests` failures caused by the live `COPILOT_MODEL`
and baseline-identical. Combined live is **not** the live-env proof for later
modules: `system/tests/test_core.py:32-40` deletes ambient `AGENTS_*` at import, so once
`test_core` is loaded in one process the other modules see flags unset
(F-C11); sec 3.2 per-suite results are authoritative.

### 3.4 Baseline at clean `5460a42` and intentional test deltas

Baseline per-suite counts (same flags-unset command, clean `base`):
`test_guard_engine_v2` 24 OK, `test_guard_rules` 6 OK, `test_prompt_builder_v2`
15 OK (skipped=1), `test_runner_stages_v2` 11 OK, `test_metrics_v2` 19 OK,
`test_panel_split` 9 OK, `test_web_panel_static` 7 OK, `test_web_answer` 19 OK,
`test_project_report` 12 OK, `test_track4_onweek` 31 OK, `test_static_index`
286 OK, `test_core` 834 OK (skipped=30), `test_deviation` 187 OK,
`test_selfcheck` 48 OK, `test_scheduler_jobs` 11 OK, `test_router_fallback` 14
OK, `test_metrics_shadow` 15 OK, `test_panel_shadow` 7 OK, `test_tools_panel`
15 FAILED (failures=1).

Intentional reductions at `treeA`: guard_engine_v2 -6, guard_rules -2,
prompt_builder_v2 -5, runner_stages_v2 -5, metrics_v2 -11 (4 router + 7
shadow), panel_split -2, web_panel_static -2, web_answer -2, project_report -3,
track4_onweek -3 (F12 fallback tests; `tree` still 31), plus the three deleted
whole files. `test_static_index` keeps 286 tests.

Baseline live-env checks (same live command on clean `base`):
`test_prompt_shadow_stage` `Ran 5 tests / FAILED (failures=1)` (`would_change`
false), `test_metrics_project_scope` `Ran 10 tests / FAILED (errors=1)` (CLI
JSON empty), `test_core.ProviderOverrideTests` `Ran 11 tests / FAILED
(failures=4)` - all three are pre-existing at `5460a42` and identical at
`treeA`.

### 3.5 F-S8 no-budget variant (evidence for the required decision)

```
env -i PATH="/home/user/projects/agents/runtime/cli/1.0.129/node_modules/.bin:/usr/local/bin:/usr/bin:/bin" HOME="$HOME" TMPDIR=/tmp python3 -m unittest system.tests.test_core
```

With the F-S8 `BLOCK_INBOX_MESSAGE: 98_304` line removed from
`system/agentsctl/prompts.py:1856`: `Ran 834 tests in 35.259s` / `FAILED (failures=3,
skipped=30)`; failing tests
`test_prompt_injects_compacted_history_and_records_metrics` (`system/tests/test_core.py:2531`),
`test_fresh_session_replay_emits_history_turns_and_a_compacted_stub`
(`system/tests/test_core.py:2605`), `test_fresh_rebuild_replays_the_prior_attempt_history`
(`system/tests/test_core.py:8904`). With the budget line present: `Ran 834 tests / OK
(skipped=30)`. Kept budget is `system/agentsctl/prompt_builder_v2.py:62` = 24,576 B.

### 3.6 Python line-anchor check at the composed tree

Anchor block at the end of this report; run from the throwaway tree root:

```
python3 - <<'PY'
import pathlib, re, sys
root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".")
report = (root / "docs/rewrite-retirement-composition-rehearsal-2026-12-27.md").read_text()
block = report.rsplit("<!-- COMPOSED-ANCHORS-BEGIN -->", 1)[1].split("<!-- COMPOSED-ANCHORS-END -->", 1)[0]
items = re.findall(r"^  ([^:\n]+):(\d+): (.+)$", block, re.M)
bad = []
for rel, line, needle in items:
    p = root / rel
    lines = p.read_text(encoding="utf-8").splitlines() if p.is_file() else []
    n = int(line)
    if n < 1 or n > len(lines) or needle not in lines[n - 1]:
        bad.append(f"{rel}:{line}")
print(f"anchor check: {len(items) - len(bad)}/{len(items)} OK")
sys.exit(1 if bad else 0)
PY
```

Result at the composed tree `treeA`: `anchor check: 60/60 OK`.
The composed-tree line numbers above and in the block below are kept as the
`treeA` evidence. Real-HEAD equivalents on clean `origin/main` `b4a74b2`
(post-#1794/#1796; docs-only slice `msg_1798489339144e7025b`):
`_check_supervisor_log` is `system/agentsctl/track4_onweek.py:1472` (treeA
`:487`), `_check_env` `:597` (treeA `:258`), `FLAG_SPECS` `:99-105` (treeA
`:60-72`);
`test_shipped_schedules_and_loader` is
`system/tests/test_track4_onweek.py:1368-1510` (treeA `:590`),
`test_env_sha_reconciles_with_expansion_closeout` `:1137-1165` (treeA `:470`),
`test_time_bound_env_mode_regression` `:1167-1224` (treeA `:498`); the
`treeA`-only renamed tests (`test_retirement_ok_with_retired_flags`,
`test_env_hash_mismatch_is_drift`) have no HEAD equivalent. The post-#1797
refresh (`origin/main` `aa964a4`, docs-only slice `msg_17984921534113569f4`)
re-derives the `supervisor.py` equivalents: `_on_done` `:655-669`,
worker-crash print `:663`, traceback insertion point `:664` (treeA `:660`),
`_release_crashed` `:586-653` (treeA `:582-649`). No code, flag,
config, `rewrite.freeze`, SI row or gate changed.

## 4. Integration conflicts, missed readers and ordering constraints

1. **F-C1 Step 1a already merged; anchors shifted.** PR #1727 = `2e7b12b` on
   `origin/main`; `prompts.py` is 1,913 lines, not the 3,900 assumed by the
   Step 1a/3 rehearsals. Composed anchors are `system/agentsctl/prompts.py:952` (build_prompt),
   `:1733` (import), `:1781` (compose), `:1789` (F-S8 budget). The legacy
   string assembly is still computed and discarded; delete it in the retirement
   PR or accept dead work.
2. **F-C2 Deleting routers with F12 pending breaks `test_router_fallback`.**
   In `tree`, Step 3 deletes `guard_router`/`prompt_router`/`runner_router`/
   `metrics_router` while `test_router_fallback.py` (drives all four) and
   `shadow.record_router_fallback` remain: `test_router_fallback` fails
   `ImportError: cannot import name 'guard_router'` (`Ran 1 test / FAILED
   (errors=1)`). Ordering constraint: the retirement PR must apply F12 Option A
   (delete `test_router_fallback.py`, `shadow.py` stage/record function, the
   per-router fallback tests already deleted with their router test classes,
   track4 fallback check/tests, and the guard-tool swallow) when PR #1731's
   reviewer verdict lands, or rewrite the test. `treeA` proves the Option A
   form passes.
3. **F-C3 Worker-crash traceback gap under F12 Option A.** With
   `record_router_fallback` retired and `guard-tool` no longer swallowing
   exceptions, `_check_supervisor_log` (`system/agentsctl/track4_onweek.py:1472`) is the only
   post-retirement exception signal and counts only `Traceback` lines.
   `Supervisor._on_done` previously printed only `worker crashed: <exc>`, so a
   `prompt_builder_v2.compose` or `runner_stages_v2` exception would be
   invisible. Fix applied in `treeA`: `traceback.print_exc()` at
   `system/agentsctl/supervisor.py:660` (treeA; current-HEAD note 2027-01-01 at `509f6ac`: `_on_done` `:808-817`, worker-crash print `:816`, no separate `traceback.print_exc()` line); contract sec 5 / readiness Step 5 updates stay pending
   PR #1731.
4. **F-C4 F-S8 inbox budget truncation (behaviour decision).** Deleting
   `prompt_router` makes `prompt_builder_v2.compose` unconditional; its
   `BLOCK_INBOX_MESSAGE` default 24,576 B (`system/agentsctl/prompt_builder_v2.py:62`) truncates
   large replayed histories and fails the three `test_core` tests at
   `system/tests/test_core.py:2531`, `:2605`, `:8904` (exact run in sec 3.5
   `failures=3`). Rehearsal applies `BLOCK_INBOX_MESSAGE: 98_304` at
   `system/agentsctl/prompts.py:1856`; alternative is updating the three tests to the bounded
   composer expectation. Must be chosen in the retirement PR (contract sec 5).
5. **F-C5 F-S7 legacy `metrics.snapshot` deletion scope.** Plan Step 3's body
   names the router branch, shadow module and schedule; audit 6.1 says delete
   legacy `metrics.snapshot` too. The composition deletes it: production
   callers now call `metrics_v2.snapshot` (`system/agentsctl/web.py:1379`, `cli.py`,
   `project_report.py`) and 24 test files + `test_metrics_v2.py` were
   re-pointed. If `main` prefers keeping a thin alias, drop that block; confirm
   in the retirement PR.
6. **F-C6 `panel_shadow.py` cannot outlive Step 2's `web.index_html`.** It
   reads `web.index_html` and `panel_router.STATIC_DIR/"index.html"`; Step 2
   deletes both the legacy file and `web.index_html`, so the module must be
   deleted (or rewritten split-only) in the same PR as Step 2 (it was
   initially missed when only `scheduler.py`'s import/dispatch was cleaned).
   The composition deletes `panel_shadow.py`, `test_panel_shadow.py` and the
   `sched_panel_static_shadow` row together.
7. **F-C7 Step 2/Step 3 overlap de-duplicated.** `panel_router.py`, `web.py`
   split branch, `panel_shadow.py` and `sched_panel_static_shadow` appear in
   both steps; apply once in Step 2-before-Step 3 order (done).
8. **F-C8 Canary-row deletion test coupling.** Deleting both canary rows in
   the composed PR forces: `test_panel_shadow.py` / `test_metrics_shadow.py`
   deleted with their modules; `test_metrics_v2.py` `MetricsRouterTests` /
   `MetricsShadowTests` removed (leaving `MetricsV2SnapshotTests` :148 and
   `MetricsV2CliTests` :256); `test_scheduler_jobs.py`'s
   `scheduler.metrics_shadow` patch switched to `scheduler.corpus_refresh`
   with job `corpus-refresh`; optionally `sched_metrics_v2_shadow` id in that
   fixture renamed (done). Step 4 rehearsal only saw three schedule test
   errors from row deletion.
9. **F-C9 Step 4 marker clause is optional in the composed tree.** The marker
   assertions (the marker assertions in the deleted `test_panel_shadow.py` and `test_metrics_v2.py` classes) live
   in tests deleted with the canary modules in the composed PR, so audit 6.3
   verbatim body wording is now test-neutral; the composition keeps the
   amended sentences (test-neutral either way).
10. **F-C10 Current-main test-count drift.** At `5460a42` `test_static_index`
    has 286 tests (not 270/280), `test_track4_onweek` 31 (not 26/29),
    `test_metrics_v2` 19 (not 17), `test_project_report` 12 (not 11), and
    `test_tools_panel` has the pre-existing `24 != 30` failure. Plan F10 and
    Step 2/3 rehearsal counts are stale at this base; use the composed counts
    in sec 3.
11. **F-C11 Live-env acceptance must be per-suite; PATH needs the copilot bin.**
    `system/tests/test_core.py:32-40` deletes ambient `AGENTS_*` at import, so a combined
    live-env process turns later modules into flags-unset runs (F-S11).
    Per-suite live runs surface three pre-existing, baseline-identical live-env
    failures: `test_prompt_shadow_stage` (1F), `test_metrics_project_scope`
    (1E), `test_core.ProviderOverrideTests` (4F from `COPILOT_MODEL` in the
    live env). Without the `AGENTS_COPILOT_BIN` directory on PATH `test_core`
    fails ~34 tests (spawn preflight), not a retirement issue.
12. **F-C12 Step 6 doc count/anchor drift.** At the composed tree only **three**
    files exceed 3,000 lines (`cli.py` 12,500, `runner.py` 9,520,
    `deviation.py` 3,164), not five as the Step 6 rehearsal measured at
    `5742b37` (`metrics.py` is 2,364 after legacy snapshot deletion,
    `prompts.py` 1,913 after Step 1a); module-map row 6 and file-check total
    are re-measured (74,988 composed vs 75,936 pre-retirement legacy command;
    docs `rewrite-module-map.md:14,26,48`). The retired metrics/static/prompts
    over-3,000 rows were removed.
13. **F-C13 Stale deleted-test name in a schedule body.**
    `system/config/schedules.json:129` (`sched_track4_soak_verify` body) still names
    `test_0354z_regression_under_expansion_profile_shadows_matched`, which the
    guard test rewrite deletes. Historical tick text; recommend updating the
    test reference in the retirement PR.
14. **F-C14 Dead flag env in tests.** After Step 3 no production module reads
    the five flags, but tests still pin them: `test_prompt_builder_v2.py`
    `AGENTS_PROMPT_BUILDER_V2` off/on/shadow patches, `test_project_report.py`
    `_metrics_flag`, `test_metrics_v2.py` CLI/web env patches, and
    `test_guard_rules.py` pops `AGENTS_GUARD_ENGINE_V2`. All pass; clean up in
    the retirement PR to avoid implying flag routing remains.
15. **F-C15 Remaining doc traces outside Step 6.** Step 3 sec I and F12 sec 5
    lists remain for the retirement PR: `README.md`, `docs/cli-ref.md`,
    `system/config/README.md`, `docs/switch` runbooks, and
    `docs/behaviour-contract.md` sec 1/2/3/5/8/14 (flag/router/fallback text
    and guard-tool line citations). Step 6's four docs were applied here.

## 5. Pending items and verdict

**PASS** - composed retirement-PR readiness at current `origin/main` `5460a42`.
The Steps 2-6 edit list applies cleanly in one pass, the complete F13
acceptance list passes at the composed tree (pre-existing failures only), the
line-anchor check passes, and no code/config outside this report is changed on
`main`. Pending items before the retirement PR can land:

1. **Step 1a PR #1727**: RESOLVED - merged as `2e7b12b` and in the base; only
   the legacy prompt string-composition cleanup remains (F-C1).
2. **F12 PR #1731** (`docs/rewrite-retirement-exception-policy.md`): MERGED
   2026-12-28T04:10Z (`89ec30c`), Option A confirmed by `main`, reviewer
   `Verdict: approve 5c933c5`. The retirement PR must still apply Option A
   (F-C2/F-C3); with F12 edits unapplied (as in `tree`) `test_router_fallback`
   errors.
3. **2026-12-31T03:30Z expansion close-out** (`sched_expansion_week_verify`):
   removes only `AGENTS_EXPANSION_PROFILE`; `copilot.env` becomes 42 lines,
   sha `e998e9b1...`. Do not remove the five v2 flags before this close-out.
4. **2027-01-01 gate**: panel static 7x24h live since 2026-12-25T13:04:03Z
   (earliest 2027-01-01T13:04:03Z), others since 13:04:05Z; the one-shot
   `sched_track4_retirement_verify` tick fires 2027-01-01T13:15Z and must
   record PASS while the five flags are still `on` and sha is `e998e9b1...`;
   land the retirement PR after that tick (its `ddd7eb80...` sha and empty
   flags map would make the historical tick report drift if landed earlier).
5. **Both audits**: `ops` retirement re-audit and `reviewer` parity audit green
   before `rewrite.freeze` is set `active=false` (plan preconditions).
6. **Decisions in the retirement PR**: F-S8 inbox budget (raise to >= 98,304 B
   or update the three `test_core` tests; F-C4) and F-S7 legacy
   `metrics.snapshot` deletion vs thin alias (F-C5).
7. **Follow-ups**: remaining Step 3 sec I / F12 sec 5 doc traces (F-C15),
   legacy `build_prompt` assembly cleanup (F-C1), deleted-test name in
   `system/config/schedules.json:129` (F-C13), dead flag test env cleanup (F-C14).

## 6. Scope of this slice

Docs-only PR: this report file is the only change on `main`. The composed edits
were applied in throwaway trees (`tree`, `treeA`) and discarded; no static file,
legacy module, `copilot.env`, `org.json`, `schedules.json`, `AGENTS_*_V2` flag,
`rewrite.freeze`, SI row, `KNOWN_STALL_GAPS`, static asset or 2027-01-01 gate is
changed here. Does not duplicate Step 1a/1b/1c, F12 msg_1798396526553cc98fa, F13
msg_179839745902539c328, the Step 2-6 rehearsals, the freeze-lift rehearsal,
PR #1731 rebase/change-request tasks, PR #1727 rebase or the gate re-runs.

<!-- COMPOSED-ANCHORS-BEGIN -->
  system/agentsctl/prompts.py:943: def build_prompt(
  system/agentsctl/prompts.py:1733: from . import prompt_builder_v2
  system/agentsctl/prompts.py:1781: prompt = prompt_builder_v2.compose(
  system/agentsctl/prompts.py:1789: BLOCK_INBOX_MESSAGE: 98_304
  system/agentsctl/prompt_builder_v2.py:62: BLOCK_INBOX_MESSAGE: 24_576
  system/hooks/guard-tool.py:523: def main() -> None:
  system/hooks/guard-tool.py:526: except Exception:
  system/hooks/guard-tool.py:530: decision = guard_rules.evaluate(event, _load_rules())
  system/agentsctl/supervisor.py:660: traceback.print_exc()
  system/agentsctl/track4_onweek.py:60: LIVE_START_BY_STAGE = {
  system/agentsctl/track4_onweek.py:78: POST_CLOSEOUT_ENV_SHA256 = "ddd7eb80d06a6f1dd8f104a25248dff1251b07553446053ef8b5977ba33b385c"
  system/agentsctl/track4_onweek.py:156: router_fallback rows and supervisor.log
  system/agentsctl/track4_onweek.py:258: def _check_env(home: Path, now: datetime, drift: list[str]) -> dict:
  system/agentsctl/track4_onweek.py:282: # The five v2 flags were removed from copilot.env by the retirement PR;
  system/agentsctl/track4_onweek.py:487: def _check_supervisor_log(home: Path, drift: list[str]) -> dict:
  system/config/schedules.json:73: "id": "sched_track4_soak_verify"
  system/config/schedules.json:85: test_0354z_regression_under_expansion_profile_shadows_matched
  system/config/schedules.json:88: "id": "sched_panel_static_soak_verify"
  system/config/schedules.json:103: "id": "sched_metrics_v2_soak_verify"
  system/config/schedules.json:133: "id": "sched_track4_onweek_health"
  system/config/schedules.json:138: "enabled": false
  system/config/schedules.json:143: "id": "sched_track4_retirement_verify"
  system/tests/test_track4_onweek.py:255: def test_retirement_ok_with_retired_flags
  system/tests/test_track4_onweek.py:268: def test_env_hash_mismatch_is_drift
  system/tests/test_track4_onweek.py:470: def test_env_sha_reconciles_with_expansion_closeout
  system/tests/test_track4_onweek.py:498: def test_time_bound_env_mode_regression
  system/tests/test_track4_onweek.py:590: def test_shipped_schedules_and_loader
  system/tests/test_metrics_v2.py:148: class MetricsV2SnapshotTests
  system/tests/test_metrics_v2.py:256: class MetricsV2CliTests
  system/tests/test_web_panel_static.py:24: class WebPanelStaticTests
  system/tests/test_web_panel_static.py:103: def test_static_index_route_is_retired
  system/tests/test_web_answer.py:374: def test_static_index_route_is_retired
  system/tests/test_core.py:2495: turn 19 reply
  system/tests/test_core.py:2591: turn 19 reply
  system/tests/test_core.py:8709: turn 19 reply
  system/tests/panel_source.py:33: def combined_html() -> str:
  system/tests/panel_source.py:41: def materialized() -> Path:
  system/agentsctl/web.py:718: if parsed.path == "/api/metrics":
  system/agentsctl/web.py:987: payload = metrics_v2.snapshot(
  system/agentsctl/static/panel/panel-queue.js:1309: function queueTitle(raw) {
  system/agentsctl/static/panel/panel-queue.js:1722: document.title = queueTitle(data);
  system/agentsctl/static/panel/panel-views.js:1486: row.onclick = () => { openRun(r.id)
  system/agentsctl/backlog.py:200: def newest_first(items: list[dict]) -> list[dict]:
  system/agentsctl/cli.py:9865: display_items = backlog_store.newest_first(items)
  system/tests/test_static_index.py:1164: def test_no_call_site_but_a_click_selects_a_run
  system/tests/test_static_index.py:1482: def test_selection_is_remembered_and_restored
  system/tests/test_static_index.py:4018: def test_tab_title_shows_mixed_queue_summary
  system/tests/test_static_index.py:4037: def test_tab_title_drops_zero_and_absent_parts
  system/tests/test_static_index.py:4050: def test_tab_title_coerces_values_and_stays_text
  docs/behaviour-contract.md:836: Panel metrics read the same SQL views
  docs/behaviour-contract.md:842: Split-panel static shell is the only panel path
  docs/behaviour-contract.md:857: static/panel/` split shell/assets owned by
  docs/rewrite-module-map.md:14: Three files exceed 3,000 lines
  docs/rewrite-module-map.md:26: static/panel/index.html` (594) + nine split assets (21,603 total; each under 3,000)
  docs/rewrite-module-map.md:48: returned 74,988 total lines in the composed retirement tree at `5460a42`
  docs/rewrite-parity-audit-readiness.md:1167: Panel retirement — closed by the retirement PR
  docs/rewrite-parity-audit-readiness.md:1182: Closed pre-retirement for PR #1705; #1719 added
  docs/rewrite-parity-audit-readiness.md:1186: closed by the retirement PR: stale off-state wording refreshed per
  docs/rewrite-retirement-audit.md:83: (21,598)
  docs/rewrite-retirement-audit.md:309: (21,598 lines at 5460a42)
<!-- COMPOSED-ANCHORS-END -->
