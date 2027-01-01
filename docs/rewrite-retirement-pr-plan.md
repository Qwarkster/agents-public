# Retirement PR validated change plan (Track 4 pre-retirement dry run)

Owner: `ops`, 2026-12-27. Pre-retirement, **docs-only**: this file records the
validated, ordered plan for the single retirement PR described in
`docs/rewrite-retirement-audit.md` sec 6.1-6.4 and
`docs/rewrite-parity-audit-readiness.md` sec 6 risks 3, 4 and 6. It changes
no code, flag, `copilot.env`, `system/config/org.json`,
`system/config/schedules.json`, `rewrite.freeze`, SI row or
`KNOWN_STALL_GAPS`, and it does not move the 2027-01-01 gate.

Updated 2026-12-27 (docs-only F12 slice): the post-retirement exception and
fallback policy for the four routers and the `guard-tool.py:593-594` swallow
is proposed in `docs/rewrite-retirement-exception-policy.md` (Option A:
propagate, retire `shadow.record_router_fallback` and
`test_router_fallback.py`; **Option A confirmed by `main` 2026-12-27**; PR
#1731 MERGED 2026-12-28T04:10Z with reviewer `Verdict: approve 5c933c5`, and
the retirement PR, including Option A, is deferred to the 2027-01-15T13:15Z re-audit unless that re-audit pulls it earlier; the 2027-01-01 gate/clock facts stand). No
code, flag or config changed.

Updated 2026-12-28 (docs-only post-#1794/#1796 onweek/test anchor refresh
slice `msg_1798489339144e7025b`): the `track4_onweek.py` and
`test_track4_onweek.py` anchors in Step 5 and findings F1/F5/F6/F12/F15 were
re-derived by symbol at `origin/main` `b4a74b2`; no code, flag, config,
`rewrite.freeze`, SI row or runtime state changed. Updated 2026-12-28 for the post-#1797 anchor refresh (docs-only slice `msg_17984921534113569f4`): the `scheduler.py` shadow import/dispatch anchors in Step 2 were re-derived at `origin/main` `aa964a4` (`scheduler.py:24,455-458`, was `:453-454`/`:23,452-453`); no code, flag, config, `rewrite.freeze`, SI row or runtime state changed. Anchors re-derived by symbol at `origin/main` `6f6bd57` on 2027-01-01 (docs-only slice `msg_17988047920892bba5c`; includes the post-#1965 `test_track4_onweek.py` shift); the retirement PR (including Option A) is deferred to the 2027-01-15T13:15Z re-audit unless that re-audit pulls it earlier; no code, flag, config, `rewrite.freeze`, SI row or runtime state changed.

## Validation base and preconditions

- Task base was `origin/main` `0c97ac1`; `origin/main` has since advanced to
  remote `b0bb1f4` (#1713; local `origin/main` and this worktree are `bdd38f5`
  = #1712, with #1711 and #1712 between `0c97ac1` and `bdd38f5`). Every
  file:line target below was re-verified at `bdd38f5` with a cross-check
  against `b0bb1f4`; #1713 only appends tests after
  `system/tests/test_track4_onweek.py:7684` (was `:1514` at `b4a74b2`, `:1044` at `bdd38f5`) and moves no sec 6 target
  (finding F1). F12 targets were re-verified at `origin/main` `60adc4f`
  (#1728; findings F12/F15) and re-anchored at `origin/main` `5460a42`
  (#1744) after Step 1a (#1727), 1b (#1730) and 1c (#1726) landed.
- `copilot.env` is at the org root (`/home/user/projects/agents/copilot.env`,
  sha256 `044b4d58...`): lines 37-41 are the five `AGENTS_*_V2=on` flags and
  line 43 is `AGENTS_EXPANSION_PROFILE=track3-expansion-2026-12`.
- Unchanged preconditions: 2026-12-31T03:30Z expansion close-out done;
  `sched_track4_retirement_verify` (`schedules.json:187-197`) reports
  eligibility at 2027-01-01T13:15Z; `ops` retirement re-audit and `reviewer`
  parity audit green; `rewrite.freeze` set `active=false` only after both.
  Earliest live-clock dates: guard/prompt/runner/metrics 2027-01-01T13:04:05Z,
  panel static 2027-01-01T13:04:03Z (retirement audit sec 3-4).

## 1. Ordered retirement-PR change plan

Order follows retirement-audit sec 6.4. Line numbers are at `bdd38f5`
(= current `0c97ac1` targets except where F2/F3 note the post-`0c97ac1`
commits changed the file). Each step must leave the on path and its tests
green before the next lands.

### Step 1 - Pre-splits (no behaviour change on the on path)

All three pre-splits landed: 1a (#1727), 1b (#1730) and 1c (#1726); the
retirement PR starts from the split modules. The 1b block below is refreshed
at `5460a42`; the 1a/1c line refs keep their original `bdd38f5`/`0c97ac1`
anchors.

**1a. Prompt block-producer split**

- `system/agentsctl/prompts.py` (1,980 lines; block producers split into `prompt_blocks.py`, 2,117 lines): the shared constants and rendering helpers that v2 imports (`CACHE_BREAKPOINT` `prompt_blocks.py:25`, `OUTPUT_PATH_FINISH_NOTE` `prompt_blocks.py:29`, skill/memory rendering helpers) live in prompt-block modules. `build_prompt` spans `:952-1919`; the legacy string composition body is `:952-1795`, while `:1801-1846` builds the v2 blocks and `:1848-1855` calls `prompt_router.decide`. Keep `build_prompt` only as
  a compatibility shim calling `prompt_builder_v2.compose`, or update callers.
- Importers to re-point: `prompt_builder_v2.py:33`,
  `prompt_router.py:27`, `runner.py:33-34,5963-5966,6516-6539,7210-7213,7421-7444`,
  `project_report.py:19,127`, `eval_suite.py:50,783-786,797,835,903`,
  `prompt_differential.py:28`, `selfcheck.py:1039,1049-1051`.
- Delete the legacy string composition and the `prompt_router.py`
  flag/off/shadow/fallback (`ENV_FLAG`/`flag_mode` `:29-49`, `decide`
  `:107-158`); keep `prompt_builder_v2.py`.
- Tests: `test_prompt_builder_v2.py`, `test_prompt_limits.py`,
  `test_prompt_skills.py`, `test_prompt_repomap.py`,
  `test_prompt_differential.py`, `test_prompt_shadow_stage.py`,
  `test_prompt_shadow_remaining.py`, `test_track4_onweek.py`.

**1b. Guard-tool adapter split (landed in #1730)**

- `system/hooks/guard-tool.py` (now 598 lines after #1730): kept as the
  stdin/stdout adapter over `guard_rules.evaluate`
  (`system/agentsctl/guard_rules.py:2869-2937`): keep `main` `:578-594`
  (re-point the `:583` call after deleting `_routed_evaluate`),
  `_write_pending` `:400-429`, `_consume_approval` `:451-521`,
  `_load_rules` `:188-274`, `_apply_expansion_profile` `:175-185`.
- Step 1b moved legacy `evaluate` to `guard_legacy.py:1828` (2,168 lines);
  the retirement PR deletes `guard_legacy.py` and the remaining adapter router
  pieces: `evaluate` wrapper `:524-526`, flag constants
  `ROUTER_FLAG`/`ROUTER_MODES`/`ROUTER_ON_MODES` `:529-533`,
  `_record_router_fallback` `:536-550` (retired per F12; see
  `docs/rewrite-retirement-exception-policy.md`), and `_routed_evaluate`
  `:553-575`.
- Delete `system/agentsctl/guard_router.py` (122 lines; `ENV_FLAG` `:30`,
  `decide` `:76-122`, on-mode fallback `:91-102`), or collapse it to a direct
  `guard_rules.evaluate` call.
- Keep `system/config/org.json:60-67` `hooks.tool.pre` entrypoint
  (`guard-tool.py` at `:66`; see F8).
- Tests: `test_guard_engine_v2.py`, `test_guard_approval.py`,
  `test_guard_rules.py`, `test_tool_guard_hook.py`, `test_router_fallback.py`
  (see F12), `test_track4_onweek.py`.

**1c. Metrics helper/rendering split**

- `system/agentsctl/metrics.py` (3,216 lines): the #1726 Step 1c split moved
  the shared helpers and constants imported by `metrics_v2.py`
  (`metrics_v2.py:22-62`, ~50 symbols; see F7) and `render_prometheus`
  (`metrics_shared.py:2528-2676`, formerly `metrics.py` lines 4193-4341 in the pre-split file) into
  `metrics_shared.py` (2,714 lines). Keep `metrics.snapshot`
  (`metrics.py:273-1106`) until Step 3.
- Re-point importers: `metrics_v2.py:22-62`, `runner.py:27,1445,9362-9368,10123-10124`, `hooks.py:845,889`, `corpus.py:29`,
  `low_power.py:163`, `task_budget.py:68`, `web.py:1100`, `cli.py:9722`,
  `system/hooks/run-start.py:103`, `project_report.py:253`.
- `system/agentsctl/metrics_router.py` (154 lines): flag/import `:30-32`,
  `decide` `:99-137`, `snapshot` `:140-154`; collapse to a direct
  `metrics_v2.snapshot` call in Step 3.
- `system/agentsctl/metrics_shadow.py` (now 288 lines; was 183 at `0c97ac1`'s #1711 era): `build_record` `:145-232`, `run` `:235-288` (see F3).
  Retire it with `sched_metrics_v2_shadow` (`schedules.json:107-115`) or
  rewrite it split-only.
- Tests: `test_metrics_v2.py`, `test_metrics_shadow.py`, `test_metrics.py`,
  other `test_metrics_*.py`, `test_track4_onweek.py`,
  `test_scheduler_jobs.py`.

### Step 2 - Risk 4 panel retirement (all files together + `static/index.html` delete)

Rehearsal dry-run (PR #1734):
[`docs/rewrite-retirement-step2-rehearsal-2026-12-27.md`](rewrite-retirement-step2-rehearsal-2026-12-27.md).

No partial delete: `web.py:42-43` reads the legacy file at import.

- Delete `system/agentsctl/static/index.html` (25,731 lines at `origin/main` `b0726c6`; 21,918 at HEAD `c65eb30`).
- `system/agentsctl/panel_router.py` (101 lines): remove `ENV_FLAG` and flag
  helpers (`ENV_FLAG` `:25`, constants `:25-31`, `flag_mode` `:49-57`,
  `uses_split_assets` `:60-62`, `legacy_reachable` `:65-67`; docstring `:1-17`);
  make it split-only. (Anchors refreshed at HEAD `c65eb30`; see F2.)
- `system/agentsctl/web.py`: delete `STATIC_DIR`/`INDEX_HTML` `:42-43`,
  `index_html` `:448-458`; make the split branch `:1045-1061` unconditional
  (drop `uses_split_assets()` at `:1045`); delete the off branch `:1062-1076`
  (`index_html` call `:1066`, `/static/index.html` raw route `:1069-1076`).
  `/static/index.html` remains 404 on the on-mode contract.
- `system/agentsctl/panel_shadow.py` (314 lines): `build_record` `:261-286`
  reads `web.index_html` `:267` and raw `STATIC_DIR/"index.html"` `:278`;
  routes model legacy `/static/index.html` `:135-137`. Retire it together
  with `scheduler.py:24,455-458`, `shadow.py:38,50`, the
  `sched_panel_static_shadow` row (`schedules.json:97-105`), and
  `test_panel_shadow.py` (legacy read now `:34`, raw read `:40`,
  differences `:51`, stage `:111`, `KNOWN_STAGES` `:117`; schedule/soak
  assertions `:125-160`), or rewrite it split-only.
- `system/agentsctl/panel_drift.py` (135 lines): re-point `REPO_PATH` `:29`
  and `DEFAULT_STATIC` `:31` to `system/agentsctl/static/panel/index.html`;
  keep the `in_sync`/`behind`/`unknown` contract, `FIX`, and the `check`
  `:70-124` logic (read `:98-101`, `static_file` `:79`); update docstring
  `:1-19`. `test_panel_drift.py:19` `REL` changes to the split shell.
- `system/agentsctl/selfcheck.py`: `_check_panel_origin` `:273-288`
  (docstring `:274`) wording only; called at `:1206`; keep the
  `panel_origin` name/behaviour (`test_selfcheck.py:114-142`, `:127`).
- `system/tests/test_panel_split.py`: delete `LEGACY_INDEX` `:30`,
  `self.legacy` `:51`, `test_legacy_index_is_still_present_for_d2_retirement`
  `:66-70`, and `test_split_assets_reassemble_the_legacy_panel_exactly`
  `:72-88`; update docstring `:3-6`; keep the asset size/order/boot tests.
- `system/tests/test_static_index.py`: `INDEX` `:23`, usages at
  `:83,6546,7887,9472,13972,14032,15080,16220-16221,16372-16373,16489,17127,17148,17369,17594,18330-18331,18513-18514,18635,18793-18794` at `origin/main` `b0726c6`
  (re-anchor at the retirement head); port the suite to the split source or
  retire cases covered by `test_panel_split.py` (361 tests at `origin/main` `b0726c6`; 295 at HEAD `c65eb30`,
  280 at `cebb631`; earlier count see F10).
- `system/tests/test_web_panel_static.py`: off-mode tests `:79-104`
  (`:81,:96,:99`), on-mode tests `:106-143`, off assets `:145-151`,
  legacy-404 `:153-158` (`:156,:158`); delete/update the off-mode tests and
  add a test that `/` serves the split shell with `static/index.html` absent.
- `system/tests/test_web_answer.py:668-715` (serves `:668-674`, embedded
  fallback `:709-715`) legacy-route tests become 404 or retire.
- `system/tests/test_core.py:12517` (`web.INDEX_HTML`; earlier `:12165`, `:11798`).
- Other legacy-index test readers already listed in sec 6.2 (all verified):
  `test_help.py:23`, `test_notes_panel.py:45`, `test_panel_boot.py:18`,
  `test_panel_containers.py:20`, `test_tools_panel.py:46`,
  `test_project_services_panel.py:47`, `test_dock_adjacent_drop.py:25`,
  `test_dock_drop_bands.py:27`, `test_mobile_panel_selection.py:26`,
  `test_panel_selection.py:60`, `test_send_project_picker.py:34-36`.
- Readers **omitted** from sec 6.2 at inventory time and still live (see
  F11): `system/tests/dock_stale_repro.py:38`,
  `system/tests/history_review_overlap_check.py:26`,
  `system/tests/test_mobile_drive_shell.py:24` (`SHELL` split at `:25`),
  `system/tests/test_web_backlog.py:25`,
  `system/tests/test_web_projects.py:263,335-336`,
  `system/agentsctl/email_html.py:35` (comment only). The standalone
  screenshot helpers naming the legacy path: `add_panel_menu_shots.py`,
  `compose_compact_shots.py`, `panel_box_check.py`,
  `panel_geometry_check.py`, `panel_tab_switch_check.py`,
  `panel_width_shots.py`, `tools_panel_shots.py` (all under
  `system/tests/`).
- Resolve every hit of
  `grep -rn "static/index.html\|INDEX_HTML\|index_html" system` and also
  the split-string form `static" / "index.html"` before deleting the file.
- Contract/module docs: `docs/behaviour-contract.md` sec 13 legacy-index
  citations `:895-897,:904-905` and legacy rollback wording `:916-941`, `:967`;
  `docs/rewrite-module-map.md:36,63` (see F14).
- Rehearsal new misses (report sec 5.1/5.2; verified at `cebb631`,
  re-anchor before deleting): `system/tests/test_routines_panel.py:45,61`
  (split-path `INDEX`); `system/tests/test_web_answer.py:239` (shared
  panel-answer `INDEX` read); `system/tests/test_web_auth_loopback.py:135`
  (`panel_router.ENV_FLAG`, unwrap); helper/harness default paths
  `panel_boot_harness.mjs:20`, `history_controls_harness.mjs:19-21`,
  `panel_box_check.py:51-52`, `panel_geometry_check.py:83-84`,
  `panel_tab_switch_check.py:44-45`, `add_panel_menu_shots.py:29`,
  `compose_compact_shots.py:32`, `panel_width_shots.py:25`,
  `tools_panel_shots.py:27` (file:// cannot resolve `/static/panel/*`; use
  the combined helper or a local server); the primary and split-form greps
  miss multi-line `Path(...) / "static" / "index.html"` and
  `(root / "index.html")` forms, so run all three views. The retirement PR
  needs a test helper reassembling the split assets into the legacy-shaped
  document (`system/tests/panel_source.py`, test-only; or a direct port of
  the assertions to split files).

### Step 3 - Delete legacy flag branches/fallbacks and the five `copilot.env` lines

- Remove `AGENTS_GUARD_ENGINE_V2`, `AGENTS_PROMPT_BUILDER_V2`,
  `AGENTS_RUNNER_STAGES_V2`, `AGENTS_PANEL_STATIC_V2`, `AGENTS_METRICS_V2`
  from `copilot.env` lines 37-41 at the org root. Leave `copilot.env` line 43
  (`AGENTS_EXPANSION_PROFILE`) to the 2026-12-31T03:30Z close-out; after
  close-out the env sha is `e998e9b1...`, and removing the five lines creates
  a new post-retirement sha (Step 5).
- Delete per Step 1/2: `guard_router.py`, `guard_legacy.py` (1,882 lines),
  `prompt_router.py` flag branch, `runner_router.py`
  (`runner_stages_legacy.py` 315 lines; `runner_router.py` `:30` legacy
  import, `:34` flag, `decide` `:97-143`; call sites in `runner.py` at
  `:590,4308,7939,8506,8673,8978,9132,9236,9246,9303,9505,9519`
  call `runner_stages_v2` directly), `metrics_router.py` flag branch (keep
  direct `metrics_v2.snapshot`), `metrics_shadow.py` + schedule,
  `panel_router.py` flag branch, `panel_shadow.py` + schedule.
- Apply the post-retirement exception policy (F12) proposed in
  `docs/rewrite-retirement-exception-policy.md` (docs-only; Option A
  confirmed by `main` 2026-12-27; PR #1731 MERGED 2026-12-28T04:10Z with
  reviewer `Verdict: approve 5c933c5`, and the retirement PR, including
  Option A, is deferred to the 2027-01-15T13:15Z re-audit unless pulled earlier): Option A propagates a v2 exception to
  the existing caller boundary at all four routers (`guard_rules.evaluate` via `guard-tool.py`,
  `prompt_builder_v2` via `runner.py`, direct `runner_stages_v2` calls, direct
  `metrics_v2.snapshot` calls), removes the `guard-tool.py:593-594` blanket
  swallow so the hook records `status="error"` under the fail-open plain-hook
  policy, retires `shadow.record_router_fallback` (`shadow.py:39,51,118-149`)
  and `test_router_fallback.py` (14 tests), and deletes the Step 5
  `_check_router_fallback` check while keeping `_check_supervisor_log`
  (retirement PR emits a worker-crash traceback so the `Traceback` scan sees
  supervisor exceptions; see policy sec 4). Today all four routers return the
  legacy answer on a v2 exception and
  `track4_onweek.py:361,1373-1408,3404,3424,3490-3494,3618-3622` (plus docstring
  `:38-43`/comment `:358-360`; task/old citations `:155,500-525,723,779`, see
  F15) consumes `router_fallback.jsonl` for Step 5.

### Step 4 - Schedules note refresh and canary retirement/rewrite

- Replace the exact stale sentences verified present in
  `system/config/schedules.json` (279 lines) using retirement-audit sec 6.3:
  `sched_panel_static_shadow` note `:104`; `sched_metrics_v2_shadow` note
  `:114`; `sched_track4_soak_verify` note/body `:128-129`;
  `sched_panel_static_soak_verify` note/body `:143-144`;
  `sched_metrics_v2_soak_verify` note/body `:158-159`.
- If a dual-compute canary is retired with its legacy module, delete the
  schedule row (`sched_panel_static_shadow` `:97-105` or
  `sched_metrics_v2_shadow` `:107-115`) instead of leaving stale wording;
  update `test_panel_shadow.py:129-200` or `test_metrics_shadow.py:87-107`.
  Canary rows are needed through 2027-01-01T13:04:05Z, so retire only after
  the gate.
- Keep `sched_track4_onweek_health` (`:177-185`, `job:
  track4-onweek-verify`, `every: 6h`, home, low) and
  `sched_track4_retirement_verify` (`:187-197`, same job,
  `cron: 15 13 1 1 *`, UTC, date guard 2027-01-01) fields/notes through the
  gate.

### Step 5 - Update `track4_onweek.py`/tests and the on-week schedule for post-retirement env

- `system/agentsctl/track4_onweek.py` (anchors re-derived at `origin/main`
  `b0726c6`): `FLAG_SPECS` `:99-105`, `V2_FLAGS` `:106`,
  `LIVE_START_BY_STAGE` `:107`, `EXPECTED_ENV_SHA256` `:121`,
  `POST_CLOSEOUT_ENV_SHA256` `:122`, `POST_RETIREMENT_ENV_SHA256` `:123`
  (`ddd7eb80...`), `EXPECTED_ENV_SHA256_BY_MODE` `:124-128` (see F5 for the old
  `:55-78` citation); `_env_sha256_by_mode` `:479-485`, `_env_flag_off`
  `:552-560`, `_env_flags_retired` `:563-565`, `_env_sha_mode` `:568-580`,
  `_env_expected_mode` `:583-594`, `_check_env` `:597-649` (new
  `post_retirement` env mode: at/after `EXPANSION_VERIFY_AT` with all five v2
  flags absent/off, expected sha `ddd7eb80...` and absent/off flags allowed;
  expansion/post_closeout paths unchanged); Step 5 `_check_router_fallback`
  `:1373-1408` (old `:500-525`, F15; retired per the F12 policy doc), the
  `fallback` report key `:3424` with both render blocks `:3490-3494` and
  `_message_body` `:3618-3622` (old `:779`), and the docstring bullet
  `:38-43`/comment `:358-360`; `STEP5_WINDOW_START` `:361` stays for
  `_check_supervisor_log` `:1472-1580`.
- `system/tests/test_track4_onweek.py` (anchors at the same post-edit tree):
  `test_shipped_schedules_and_loader` `:1368-1512` (old `:568-622` citation,
  F6; was `:954-1008` at `b4a74b2`), env-sha reconciliation `:1137-1165`,
  time-bound env regression `:1167-1224`, post-retirement mode pass/fail
  tests `:1226-1326` (flags absent/off pass; sha mismatch and partial flag
  removal fail), waiver/margin tests `:5798-6451`
  (`KnownStallGapWaiverTests` `:5798-6052`, `CanaryCoverageGateMarginTests`
  `:6204-6451`).
- The `post_retirement` env mode was added pre-retirement on 2026-12-28
  without changing the expansion/post_closeout on-path behavior or drift
  output. The deferred retirement PR still removes `FLAG_SPECS`/`V2_FLAGS`
  and the env sha coupling (empty `flags` map, per the Step 5 rehearsal), and
  updates `sched_track4_onweek_health` (`schedules.json:177-185`) to record
  the gate completed and set `enabled: false` (or retire the row) so the 6h
  job does not report the intentional removal as drift; keep
  `sched_track4_retirement_verify` as the 2027-01-01 historical record.
  Changing note text does not affect `test_shipped_schedules_and_loader` (it
  asserts fields, not note text).

### Step 6 - Remaining doc/contract traces

- `docs/behaviour-contract.md` sec 13: remove legacy `static/index.html`
  line-number citations (`:895-897,:904-905`) and the flag-off rollback paragraphs
  (`:916-941`), update the module-boundary sentence (`:967`).
- `docs/rewrite-module-map.md` rows `:36,:63`.
- Update `docs/rewrite-parity-audit-readiness.md` sec 6 risks 4 (`:1962-1968`)
  and 6 (`:1981-1986`) to closed once the retirement PR lands; also refresh
  the stale `16,039` panel line count at `docs/rewrite-retirement-audit.md:66`
  (actual 25,731 at `origin/main` `b0726c6`; 21,918 at HEAD `c65eb30`) when touching the audit.

## 2. Dry-run validation and baseline

Every file/symbol/line in sec 6.1-6.4 was checked in the private worktree at
`bdd38f5` with a Python line-anchor check against the working tree. All
listed files and symbols exist at `bdd38f5`; the stale references are
enumerated in section 3 and corrected in section 1.

Baseline commands (all run from the worktree with `TMPDIR=/tmp`, Python 3
`unittest`; required set first):

| Module | Command (prefix `TMPDIR=/tmp python3 -m unittest`) | Result |
|---|---|---|
| `test_metrics_v2` | `system.tests.test_metrics_v2 -v` | Ran 17, OK |
| `test_panel_split` | `system.tests.test_panel_split -v` | Ran 9, OK |
| `test_static_index` | `system.tests.test_static_index -v` | Ran 270, OK |
| `test_web_panel_static` | `system.tests.test_web_panel_static -v` | Ran 7, OK |
| `test_panel_shadow` | `system.tests.test_panel_shadow -v` | Ran 7, OK |
| `test_track4_onweek` | `system.tests.test_track4_onweek -v` | Ran 26, OK |
| `test_router_fallback` | `system.tests.test_router_fallback -v` | Ran 14, OK |
| `test_deviation` | `system.tests.test_deviation -v` | Ran 187, OK |

F12 re-run at `60adc4f` and again after the `5460a42` refresh (`TMPDIR=/tmp
python3 -m unittest system.tests.test_deviation
system.tests.test_track4_onweek system.tests.test_router_fallback`): Ran 232,
OK (per module 187 OK, 31 OK, 14 OK at both bases).

Additional retirement-adjacent modules run for the baseline, with the live
`AGENTS_*` env exported unless noted: `test_metrics_shadow` 10 OK,
`test_panel_drift` 3 OK, `test_selfcheck` 48 OK, `test_guard_engine_v2` 24 OK,
`test_guard_approval` 11 OK, `test_guard_rules` 6 OK,
`test_tool_guard_hook` 111 OK with `AGENTS_*` flags unset (1 failure with the
live env, F13), `test_prompt_builder_v2` 15 OK (skipped=1),
`test_prompt_limits` 7 OK, `test_prompt_skills` 24 OK, `test_prompt_repomap`
7 OK, `test_prompt_differential` 7 OK (skipped=3), `test_runner_stages_v2`
11 OK, `test_metrics` 23 OK, `test_web_answer` 19 OK with `AGENTS_*` flags
unset (3 failures + 1 error with the live env, F13), `test_scheduler_jobs`
11 OK.

## 3. Numbered findings (stale references, omissions, blockers)

1. **F1 base advance.** Remote `origin/main` is `b0bb1f4` (#1713); local
   `origin/main` and worktree are `bdd38f5` (#1712). Both are ahead of the
   task's `0c97ac1` by #1711/#1712/#1713. Validation is at `bdd38f5`;
   #1713 only appends a test class after
   `test_track4_onweek.py:7684` (was `:1514` at `b4a74b2`, `:1044` at `bdd38f5`), so no sec 6 target moved.
2. **F2 panel_router line refs stale (+1).** #1705 (`bd7f272`, before
   `0c97ac1`) added one docstring line: `flag_mode` is `:47-55` (cited
   `:46-54`), `uses_split_assets` `:58-60` (cited `:57-59`),
   `legacy_reachable` `:63-65` (cited `:62-64`), docstring `:5-16` (cited
   `:5-15`).
3. **F3 metrics_shadow.py changed after `0c97ac1`.** #1711 (`092ff2a`) grew
   it from 115 to 183 lines; at `origin/main` `b0726c6` it is 288 lines:
   `build_record` `:145-232`, `run` `:235-288`, bounded-wait helpers
   `_bounded_sqlite_wait` `:84-100` and `_deadlines` `:103-110`. The schedule deadline test still passes at
   `test_metrics_shadow.py:87-107`.
4. **F4 test_panel_shadow line refs stale (+6).** #1712 (`bdd38f5`) added six
   env-isolation lines at the top: legacy read is `:34` (cited `:28`), raw
   legacy read `:40` (cited `:34`; differences `:51` and stage `:111` still
   match, `KNOWN_STAGES` `:117`).
5. **F5 track4_onweek.py block shifted (+7).** #1709 (`0c97ac1`) moved
   `FLAG_SPECS` and env hashes down: the block is `:58-85` with `FLAG_SPECS`
   `:61-67` and hashes `:80-81` (cited `:55-78`). At `b4a74b2`: block
   `:64-93`, `FLAG_SPECS` `:64-70`, hashes `:86-88`. At `origin/main` `b0726c6`:
   `FLAG_SPECS` `:99-105`, hashes `:121-123`, mode map `:124-128`.
6. **F6 test_track4_onweek shipped-schedules ref stale (+148).** #1709 moved
   `test_shipped_schedules_and_loader` from `:568-622` to `:716-770` (now
   `:1368-1512` at `6f6bd57`; was `:1368-1504` at `b0726c6`, `:954-1008` at `b4a74b2`).
7. **F7 metrics_v2 import block is `:22-62`, not `:22-56`.** The import
   continues through `tool_failure_counts`, `turn_retry_counts`,
   `usage_cost`; the split must move all of them.
8. **F8 org.json hook entrypoint is `:60-67`, not `:54-61`.** Line 59 closes
   the previous key; `hooks.tool.pre` is `:64-67` with `guard-tool.py` `:66`.
9. **F9 prompts legacy-composition range is imprecise.** At `origin/main` `b0726c6` the
   legacy string composition body is `build_prompt` `:952-1795`, the v2 blocks are
   `:1801-1846` and `prompt_router.decide` is called at `:1848-1855`;
   split/delete against the actual body (the old `:3693-3768` / `:2930-3718` citations predate the #1727 split).
10. **F10 test_static_index suite count changed.** 270 tests ran at `bdd38f5`
    (271 `def test_` lines vs the cited "252-test" suite); at HEAD `c65eb30`
    the suite had 295 tests; at `origin/main` `b0726c6` it has 361 `def test_` lines and
    `INDEX` usages are `:23,83,6546,7887,9472,13972,14032,15080,16220-16221,16372-16373,16489,17127,17148,17369,17594,18330-18331,18513-18514,18635,18793-18794`
    (the earlier refs `:23,83,4969,10864,11502,11523,11733,11958` were valid at `bdd38f5`).
11. **F11 sec 6.2 reader list omissions.** Five test/helper modules plus
    `email_html.py` read/named legacy `static/index.html` already at
    `6f52e90`: `dock_stale_repro.py:38`,
    `history_review_overlap_check.py:26`, `test_mobile_drive_shell.py:24`,
    `test_web_backlog.py:25`, `test_web_projects.py:263,335-336`,
    `email_html.py:35`. They must be in the retirement PR delete checklist
    (section 1, Step 2).
12. **F12 router_fallback/exception policy is not in sec 6's edit list.**
    All four routers record `router_fallback` on a v2 exception, Step 5
    (`track4_onweek.py:1373-1408` at `b0726c6`; was `:648-681` at `b4a74b2`, `:511-544` at `5460a42`)
    enforces zero post-flip rows,
    and `test_router_fallback.py` (14 tests) drives all four routers.
    Deleting the routers removes the legacy fallback answer and the only
    writer of that stage. **Proposal recorded 2026-12-27** in
    `docs/rewrite-retirement-exception-policy.md` (Option A: propagate at
    each caller boundary, remove the `guard-tool.py:593-594` swallow, retire
    `shadow.py:39,51,118-149` and the 14-test module, delete the
    `track4_onweek` fallback check and keep `_check_supervisor_log`; contract
    sec 1, 2, 3, 5, 8, 13, 14 and readiness Step 5 edits listed there, plus
    the worker-crash traceback requirement so the retained `Traceback` scan
    sees supervisor exceptions). **Option A confirmed by `main` 2026-12-27**
    (PR #1731 comment; shared memory
    `main.f12-option-a-confirmed-2026-12-27`); PR #1731 MERGED 2026-12-28T04:10Z
    with reviewer `Verdict: approve 5c933c5`; the retirement PR, including
    Option A, is deferred to the 2027-01-15T13:15Z re-audit unless pulled earlier; not a blocker for the 2027-01-01 gate, which checks the
    pre-retirement on-mode path.
13. **F13 live-env test expectations.** With the host `copilot.env` flags
    exported to the test process, `test_web_answer` has 3 failures + 1 error
    (legacy `/static/index.html` now 404 with `AGENTS_PANEL_STATIC_V2=on`)
    and `test_tool_guard_hook` has 1 failure
    (`test_sed_n_is_routed_when_cap_active`, `16000 != 4000` under
    `AGENTS_EXPANSION_PROFILE=track3-expansion-2026-12`). Both modules pass
    completely with `AGENTS_*` flags unset. Run retirement-PR suites with
    the v2 flags unset (or update these tests in Step 2).
14. **F14 doc traces beyond the sec 6 list.**
    `docs/behaviour-contract.md:895-897,904-905` cite legacy
    `static/index.html:<line>` offsets that vanish with deletion;
    `docs/rewrite-module-map.md:36,63` name `static/index.html` (line
    count refreshed to 25,731 at `origin/main` `b0726c6`; 21,918 at HEAD `c65eb30`);
    `docs/rewrite-retirement-audit.md:66` states the old panel count vs actual 25,731.
15. **F15 F12-related line shifts at `60adc4f`, re-anchored at `b4a74b2`
    (was `5460a42`).**
    The Step 5 block cited as `track4_onweek.py:155,500-525,723,779` is at
    `origin/main` `b0726c6`: `STEP5_WINDOW_START` `:361`, `_check_router_fallback` `:1373-1408`, call
    `:3404`, report key `"fallback"` `:3424`, render blocks `:3490-3494` and
    `_message_body` `:3618-3622`, docstring bullet `:38-43`/comment `:358-360`
    (`_check_supervisor_log` `:1472-1580`; was `:237`, `:648-681`, `:871`, `:890`, `:926-931`, `:988-993`, `:29-34`/`:235`, `:683` at `b4a74b2`; at `5460a42`: `:165`, `:511-544`,
    `:734`, `:753`, `:788-793`, `:849-854`, `:26-31`/`:163`, `:546`);
    the `runner_router` call sites in
    `runner.py` are now
    `:590,4308,7939,8506,8673,8978,9132,9236,9246,9303,9505,9519`. At
    `5460a42` (`shadow.py:39,51,118-149` unchanged), Step 1b leaves the F12
    targets at `guard-tool.py:536-550,553-575,593-594` (guard-tool is 598
    lines; `main` `:578-594`); router fallback blocks are
    `guard_router.py:91-102`, `prompt_router.py:136-147`,
    `runner_router.py:118-130`, `metrics_router.py:111-121`; metric callers
    are `cli.py:9700`, `web.py:1421`, `project_report.py:253`; prompt callers
    are `prompts.py:952,1848` and `runner.py:8224`; the metrics fallback test
    is `test_metrics_v2.py` (router fallback tests at `origin/main` `b0726c6`).

Blockers to opening the retirement PR itself: none identified for the plan;
the retirement PR (including Option A) is deferred to the 2027-01-15T13:15Z
re-audit unless that re-audit pulls it earlier, while the 2027-01-01 gate/clock
facts (earliest 2027-01-01T13:04:03Z/05Z, five v2 flags on) stand. F12's design
decision (Option A) is confirmed by `main` and recorded in
`docs/rewrite-retirement-exception-policy.md`; PR #1731 is MERGED
(2026-12-28T04:10Z) with reviewer `Verdict: approve 5c933c5`; F13 requires a
flag-unset test command (or the updated tests) in that PR's test plan.

## 4. Scope of this slice

Docs-only. No change to any `AGENTS_*_V2` flag, `copilot.env`,
`system/config/org.json`, `system/config/schedules.json`, `rewrite.freeze`,
SI rows, `KNOWN_STALL_GAPS`, or the 2027-01-01 gate. Does not duplicate the
queued 17:45:30Z gate re-run (`msg_179836755059410bd46`), the timeout/waiver
fix (`msg_17983805372131789e3`), the coverage ETA/margin task
(`msg_1798381958379cacb3a`), or the Step 2 refresh PRs (#1710/#1712).
