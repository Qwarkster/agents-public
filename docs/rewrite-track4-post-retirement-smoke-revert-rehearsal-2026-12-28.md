# Post-retirement smoke check and no-flag revert dry-run rehearsal (Track 4)

Status: current rehearsal report, owner `ops`, 2026-12-28 at `origin/main`
`8343150` (#1760). Docs-only: no flag, code, `copilot.env`,
`system/config/org.json`, `system/config/schedules.json`, `rewrite.freeze`,
SI row, static asset or 2027-01-01 gate change. Task:
`msg_179842188955130eca4`. Covers
`docs/rewrite-parity-audit-readiness.md` sec 5 Steps 6-7 (`:1079-1134`) /
sec 6 (`:1135-1238`), `docs/rewrite-retirement-audit.md` sec 6.1-6.4
(`:338,:352,:380,:425`), `docs/rewrite-retirement-pr-plan.md` Steps 2-6
(`:120,:210,:244,:264,:286`), `docs/rewrite-si-reenable-runbook.md` sec 1-4
(`:7-131`, G6/G7 `:18-19`), and `docs/behaviour-contract.md` sec 3 (`:200-285`),
6 (`:446-566`), 13 (`:815-890`), 14 (`:891-980`). Does not duplicate the
Step 6 report, freeze-lift rehearsal, composed retirement-PR dry run, G5
re-audit/gate-tick rehearsal or G4 anchor refresh.
Anchor refresh (docs-only slice `msg_1798489339144e7025b`, 2026-12-28):
`track4_onweek.py` / `test_track4_onweek.py` anchors were re-derived at
`origin/main` `b4a74b2` (post-#1794/#1796) with the `8343150` line numbers
kept labelled; no code, flag, config, `rewrite.freeze`, SI row or gate
changed.

**Verdict: PASS with conditions.** The post-retirement static smoke checks
fail on current `origin/main` and pass on a post-retirement-shaped throwaway
tree (env sha `ddd7eb80...`, 12 legacy files absent, 22 schedule rows, F12
checks, split panel live). The no-flag revert path is git revert + manual
`copilot.env` restore + deploy/restart, with the restart records and evidence
listed in sec 3. Conditions: two pre-existing baseline test failures (gap 1-2),
G6 defers the retirement PR to the 2027-01-15 re-audit (gap 5), and
`copilot.env` is untracked so `git revert` cannot restore the five flags
(gap 7).

## 1. Method and validation base

- Base: `origin/main` `8343150` (`#1760`, fetched 2026-12-28T07:0xZ);
  `#1760` adds `web.py:2048` and two unrelated test modules, no retirement
  target moves. Throwaway trees `runtime/tmp/ops-smoke-rehearsal/{tree,post}`
  were extracted with `git archive 8343150 | tar -x` and discarded after the
  run; `git worktree add` remains sandbox-blocked. `post` is a static
  post-retirement-shaped simulation (deleted legacy files, 22-row schedules,
  post-retirement `copilot.env`, F12 edit strings, retired-symbol rename); it
  is not a full composed retirement tree and no test suite was run in it.
- Live read-only state at 2026-12-28T07:00-07:16Z: `runtime/process.json`
  build `8343150` pid 919756 started 07:03:28Z; `runtime/web.json` build
  `8343150` pid 919757 started 07:03:27Z; `/api/health` `ok=true`,
  `process_build=8343150`, `stale=false`; `/` serves the split shell
  (`/static/panel/panel-core.js` plus 9 assets), `/static/index.html` 404,
  `/static/panel/panel-core.js` 200; canary rows `flag=on matched=true`
  (metrics 362 rows last `2026-12-28T07:15:24Z`, panel 408 rows last
  `2026-12-28T07:16:24Z`). `runtime/deploy/state.json` active `8343150`
  previous `4fd6b24`; `tick.log` applied `4fd6b24 -> 8343150
  restart=queued`.
- Live `/home/user/projects/agents/copilot.env` (read-only): 43 lines, sha256
  `044b4d585d7962fbe473d44d1c95784963ea7e97fea09f639427780843f2acaf`; lines
  37-41 are the five `AGENTS_*_V2=on` flags, line 43 is
  `AGENTS_EXPANSION_PROFILE=track3-expansion-2026-12`. Removing only the
  expansion line yields the 42-line, 1,895-byte post-closeout file sha256
  `e998e9b12ace63d682db337fd75973328c816e431831d893ac2c0774d6fb7f3f`; then
  removing the five v2 lines yields the 37-line, 1,767-byte post-retirement
  file sha256
  `ddd7eb80d06a6f1dd8f104a25248dff1251b07553446053ef8b5977ba33b385c`.
- Repeated checks: `runtime/tmp/ops-smoke-rehearsal/smoke.sh tree
  /home/user/projects/agents/copilot.env` -> exit 1 (every check fails
  pre-retirement); `smoke.sh post` -> exit 0 (S1-S5 pass). The test-list
  counts below are observed at `8343150`; post-retirement counts are derived
  from the composed rehearsal deltas at `5460a42` (see sec 5) and must be
  re-confirmed when the real retirement PR runs.

## 2. Post-retirement smoke checklist (ordered)

Run after the retirement PR (merge commit `M`) is merged and deployed. Do not
run against a stale build.

0. **Confirm the build and merge.** `gh pr view <n> --json state,mergedAt`
   (`MERGED`); `cat runtime/process.json runtime/web.json` both show build
   `M` and a `started_at` after the merge; `/api/health` shows
   `process_build=M`, `stale=false`; `runtime/logs/supervisor.log` has a
   `supervisor started: pid=..., build=M` line after the merge.
1. **Env flags gone.** `grep -nE
   '^AGENTS_(GUARD_ENGINE_V2|PROMPT_BUILDER_V2|RUNNER_STAGES_V2|PANEL_STATIC_V2|METRICS_V2|EXPANSION_PROFILE)='
   copilot.env` -> no output; `wc -l copilot.env` -> `37`; `sha256sum
   copilot.env` -> `ddd7eb80...`. Confirm the live unit env too
   (operator-host only: `systemctl --user show`/`/proc/<pid>/environ`).
2. **Legacy files absent.** `for f in system/agentsctl/static/index.html
   system/agentsctl/guard_router.py system/agentsctl/guard_legacy.py
   system/agentsctl/prompt_router.py system/agentsctl/runner_router.py
   system/agentsctl/runner_stages_legacy.py system/agentsctl/metrics_router.py
   system/agentsctl/metrics_shadow.py system/agentsctl/panel_shadow.py
   system/tests/test_router_fallback.py system/tests/test_metrics_shadow.py
   system/tests/test_panel_shadow.py; do test ! -e "$f" || echo "PRESENT $f";
   done` -> no output.
3. **No retired-module/flag-branch references in production code.**
   `grep -rnE
   '(guard_router|guard_legacy|prompt_router|runner_router|metrics_router|metrics_shadow|panel_shadow|uses_split_assets|legacy_reachable|flag_mode|_routed_evaluate|_record_router_fallback|_check_router_fallback|record_router_fallback|STAGE_ROUTER_FALLBACK|ROUTER_FALLBACK_RELPATH|INDEX_HTML|index_html)'
   system --include='*.py' | grep -v '^system/tests/'` -> no output. Also
   `grep -rn 'static/index.html' system --include='*.py' | grep -v
   '^system/tests/'` -> no output outside docs/email comments.
4. **F12 exception policy applied (Option A).** `grep -n
   'traceback.print_exc' system/agentsctl/supervisor.py` -> present in the
   `_on_done` worker-crash handler. `grep -nE
   'record_router_fallback|STAGE_ROUTER_FALLBACK' system/agentsctl/shadow.py`
   -> no output. `grep -nE
   '_check_router_fallback|ROUTER_FALLBACK_RELPATH'
   system/agentsctl/track4_onweek.py` -> no output; `grep -n
   '_check_supervisor_log' system/agentsctl/track4_onweek.py` -> present.
   `grep -n 'guard_rules.evaluate(event, _load_rules())'
   system/hooks/guard-tool.py` -> present and `_routed_evaluate` absent; the
   outer blanket `except Exception: return` is replaced by the narrow stdin
   parse guard (`guard-tool.py:578-594` `main` before; policy sec 2.1).
   `grep -n 'ddd7eb80' system/agentsctl/track4_onweek.py` -> present (Step 5
   env sha; current `:86-93` at `b4a74b2` still carries `044b4d58`/`e998e9b1`).
5. **Schedules state.** Python JSON check on `system/config/schedules.json`:
   22 rows; `sched_panel_static_shadow` and `sched_metrics_v2_shadow` absent;
   `sched_track4_onweek_health` (`:153-161` before) present with `enabled:
   false`; `sched_track4_retirement_verify` (`:163-174` before) present and
   `enabled: true`; the three soak-verify bodies carry the Step 4 replacement
   wording. Record canary log row counts/sha before and after the next 15m
   slot; both `runtime/usage/shadow/{metrics_v2,panel_static_v2}.jsonl` must
   stop growing (canaries retired).
6. **Split panel served.** `curl -fsS http://127.0.0.1:8787/ | grep -q
   '/static/panel/panel-core.js'` exit 0 (nine assets including
   `panel-routines.js`; `panel_router.py:32-42`); `/static/panel/panel-core.js`
   200; `/static/index.html` 404; `/api/health` `process_build=M`,
   `stale=false`; `test_panel_drift`/`test_selfcheck` green (drift re-pointed
   to `system/agentsctl/static/panel/index.html`).
7. **Tests green (five v2 flags unset).** Use the flag-unset env and the
   copilot-bin PATH:

   ```bash
   P="/home/user/projects/agents/runtime/cli/1.0.129/node_modules/.bin:/usr/local/bin:/usr/bin:/bin"
   env -i PATH="$P" HOME="$HOME" TMPDIR=/tmp python3 -m unittest \
     system.tests.test_prompt_builder_v2 system.tests.test_prompt_limits \
     system.tests.test_prompt_skills system.tests.test_prompt_repomap \
     system.tests.test_prompt_differential system.tests.test_prompt_shadow_stage \
     system.tests.test_prompt_shadow_remaining system.tests.test_guard_engine_v2 \
     system.tests.test_guard_approval system.tests.test_guard_rules \
     system.tests.test_tool_guard_hook system.tests.test_runner_stages_v2 \
     system.tests.test_metrics_v2 system.tests.test_metrics \
     system.tests.test_metrics_untagged system.tests.test_metrics_series \
     system.tests.test_metrics_tokens system.tests.test_metrics_project_scope \
     system.tests.test_metrics_window system.tests.test_metrics_tool_failures \
     system.tests.test_panel_split system.tests.test_static_index \
     system.tests.test_web_panel_static system.tests.test_web_answer \
     system.tests.test_web_auth_loopback system.tests.test_panel_drift \
     system.tests.test_selfcheck system.tests.test_providers \
     system.tests.test_project_report system.tests.test_scheduler_jobs \
     system.tests.test_track4_onweek system.tests.test_help \
     system.tests.test_notes_panel system.tests.test_panel_boot \
     system.tests.test_panel_containers system.tests.test_tools_panel \
     system.tests.test_project_services_panel system.tests.test_dock_adjacent_drop \
     system.tests.test_dock_drop_bands system.tests.test_mobile_panel_selection \
     system.tests.test_panel_selection system.tests.test_send_project_picker \
     system.tests.test_mobile_drive_shell system.tests.test_web_backlog \
     system.tests.test_web_projects system.tests.test_routines_panel \
     system.tests.test_core system.tests.test_deviation
   TMPDIR=/tmp python3 -m unittest system.tests.test_deviation
   ```

   Baseline at `8343150` (observed): `Ran 2074 tests in 160.350s` /
   `FAILED (failures=2, skipped=34)` - `test_panel_split` asset line limit and
   `test_tools_panel` bundled-snapshot count (gaps 1-2); `test_deviation` alone
   `Ran 187 tests in 0.539s` / `OK`. Expected post-retirement (derived from
   the `5460a42` composed rehearsal deltas, re-confirm at PR head): `Ran 2033
   tests` / `OK (skipped=34)` once gaps 1-2 are fixed; per-module expected
   counts are in sec 5. Deleted modules `test_metrics_shadow` (15),
   `test_panel_shadow` (7) and `test_router_fallback` (14) are no longer
   collected.
8. **Record.** Journal note with `M`, env sha, schedule/test counts, canary
   freeze, and any gap; report to `main`. No flag or gate is changed by the
   smoke run.

## 3. No-flag revert path (if a post-retirement regression appears)

There is no flag to flip post-retirement: the five flags and their routers
are deleted. Rollback is a revert of the retirement PR plus a manual env
restore and a deploy/restart.

1. **Triage first.** Capture the failing run IDs, `supervisor.log`/`web.log`
   lines and the exact smoke/test command output; confirm the regression
   reproduces on `M` and is attributable to the retirement PR (not a
   pre-existing gap 1-2). Notify `main`; stop further merges touching the
   retired paths.
2. **Open the revert PR.** From a branch off current `main`, apply
   `git revert <M>` (`git revert -m 1 <M>` for a merge commit; plain
   `git revert <M>` for a squash commit); resolve conflicts; run the
   flag-unset test list on the revert tree before merge. Do not edit any flag,
   schedule, `rewrite.freeze` or gate in the revert PR beyond the revert
   itself.
3. **Restore `copilot.env` manually (mandatory; not tracked).** `git ls-files
   copilot.env` is empty (`copilot.env` is ignored, `.gitignore:2`), so
   `git revert` cannot restore the five flag lines. The operator puts back the
   five `AGENTS_*_V2=on` lines in place (lines 37-41 in the post-closeout
   file; do NOT restore `AGENTS_EXPANSION_PROFILE`, already removed by the
   2026-12-31 close-out). Expected post-restore file: 42 lines, sha256
   `e998e9b1...` (`system/agentsctl/track4_onweek.py:87` post-closeout sha at `b4a74b2`; was `:81` at `8343150`).
   Agent shells cannot write `copilot.env` (`deny_copilot_env_write`).
4. **Merge and restart.** `pm` merges the revert PR. The host hourly
   `agentsctl-update.timer` (`agents-update-tick` -> `./agentsctl update
   --json`) fast-forwards `main`, builds/activates the release and queues the
   restart; the human/operator may run `./agentsctl update` directly. The
   supervisor drains in-flight runs and restarts; the web unit follows
   (`PartOf=agentsctl.service`). For an emergency before a revert merge, the
   human may run `./agentsctl deploy rollback` (retained previous-good release
   only) and still land the revert PR so `main` matches the served build.
5. **Restart records that must all show the revert build `R`** (new
   `started_at` after the revert merge):
   - `runtime/process.json`: `build`/`release` = `R`;
     `runtime/web.json`: `build` = `R`.
   - `runtime/logs/supervisor.log`: new `supervisor started: pid=..., build=R`
     after `restart requested (deploy activate R...)`; web restart marker; no
     crash loop.
   - `runtime/deploy/state.json`: `active=R`, `previous=M`;
     `runtime/deploy/ledger.tsv`: `released`/`activated` rows for `R`;
     `~/.local/state/agents-update/tick.log`: `applied M -> R ... restart=queued`
     and a later `restart-observed build=R`.
   - `./agentsctl restart status` running (exit 0) or
     `unknown_due_to_sandbox` (exit 3, not an outage), no pending request;
     `/api/health` `process_build=R`, `stale=false`.
6. **Rollback smoke checks.**
   - Env: five flag lines `on`, expansion line absent, `sha256sum
     copilot.env` = `e998e9b1...`; operator live env shows the flags `on`.
   - Files restored: `system/agentsctl/static/index.html` and the 12
     legacy/test files from sec 2 step 2 exist again.
   - Schedules restored: 24 rows; both canary rows enabled;
     `sched_track4_onweek_health` enabled true.
   - Split panel still served (flags are restored `on`, so `/` serves the
     split shell and `/static/index.html` stays 404 - do not use the flag-off
     expectation); `/api/health` build `R`.
   - Canary logs resume: new rows after `R` in
     `runtime/usage/shadow/{metrics_v2,panel_static_v2}.jsonl` with `flag=on`
     `matched=true`.
   - Tests: flag-unset list and `test_deviation` at `R` green apart from the
     pre-existing `test_tools_panel`/`test_panel_split` baseline failures
     (gaps 1-2); record them.
   - `./agentsctl track4 onweek --json` shows flags `on`, env sha match and
     no new drift; `./agentsctl config --json` `ok=true`, `unread=0`;
     `./agentsctl backlog doctor --json` `ok=true`; `rewrite.freeze` is
     unchanged (do not flip it on a code rollback).
7. **Evidence required before declaring rollback complete.** (a) revert PR
   merged URL/SHA and `git merge-base --is-ancestor R origin/main`; (b) every
   restart record in step 5 on `R` and no pending restart; (c) env restored
   sha `e998e9b1...` plus operator live-env proof; (d) restored files and
   24-row schedules; (e) the failing check now passes and no new
   `Traceback`/error spike in `supervisor.log`; (f) at least two consecutive
   post-revert `flag=on matched=true` canary rows per canary; (g) the
   clock/reset note below. Only then journal and report to `main`; refresh
   the audits if the retirement is reverted.
8. **Clock/reset caveat for any second retirement attempt.** The runbook G1
   row (`docs/rewrite-si-reenable-runbook.md:13`) says any rollback or
   restart restarts the seven-day clock, but the restored
   `track4_onweek.py:64-72` at `b4a74b2` (was `:61-69` at `8343150`) still hardcodes live starts `2026-12-25T13:04:05Z`
   (panel 13:04:03Z) and earliest `2027-01-01T13:04:05Z`, so it will report
   `eligible=true` immediately after the revert restart. Record the observed
   revert/restart timestamp and require a fresh 7x24h window (update the
   live-start expectations or re-audit) before re-attempting retirement; do
   not cite the pre-retirement eligibility as post-revert week evidence.

## 4. Numbered gaps (stale anchors and blockers at `8343150`)

**Status at HEAD (`53726a1`, 2026-12-28).** Gaps 1-2 below are resolved:
`#1762` (`08e37cd`) trimmed `panel-core.js` to 2,941 lines so
`test_panel_split` passes, and `#1764` (`ab94ce1`) resynced the bundled tools
snapshot to 30 recipes so `test_tools_panel` passes
(`python3 -m unittest system.tests.test_panel_split
system.tests.test_tools_panel`: 24 tests OK). The `8343150` observations in
gaps 1-2 stand as dated evidence. In gap 3, `system/agentsctl/static/index.html`
is 21,918 lines at HEAD (21,912 at `8343150`). Still open at HEAD: gap 7
(`copilot.env` untracked; `git ls-files copilot.env` empty), gap 8 (hardcoded
live starts in `system/agentsctl/track4_onweek.py:64-72` at `b4a74b2`, was `:61-70`), and gap 10
(post-retirement counts derived, not re-run). Gap 9 is closed by `#1776`
(`POST_RETIREMENT_ENV_SHA256` at `track4_onweek.py:88` at `b4a74b2`). Gaps 4-6 are
anchor/status items owned by the contract/anchor refresh PRs (#1767,
#1774, #1777-#1780) and are not re-audited here.

1. **BLOCKER - `test_panel_split` fails at baseline.** `panel-core.js` is
   3,008 lines (`system/agentsctl/static/panel/panel-core.js:1-3008`);
   `system/tests/test_panel_split.py:51-56` asserts every split asset is under
   3,000. The baseline 48-module run fails this test (`3008 not less than
   3000`). The retirement PR keeps the asset-size test, so the post-retirement
   smoke is not green until `panel-core.js` is trimmed below 3,000 or the
   split/limit is updated in the same PR. `test_panel_split.py` legacy tests
   are now at `:58-61` and `:64-80` (plan/audit cite `:57-61`/`:63-80`).
2. **BLOCKER - `test_tools_panel` pre-existing failure.**
   `system/tests/test_tools_panel.py:871,923-924` expects 30 recipes in the
   bundled snapshot and gets 24 (`24 != 30`); it failed identically at
   `5460a42`. Fix or explicitly record it as an accepted baseline failure,
   otherwise the smoke's `OK` acceptance is false.
3. **Stale counts/anchors in the plan and audit.** `static/index.html` is
   21,912 lines at `8343150` (`system/agentsctl/static/index.html`), not
   20,518 (`docs/rewrite-retirement-pr-plan.md:127,:295`;
   `docs/rewrite-retirement-audit.md:346`), nor 16,039
   (`docs/rewrite-retirement-audit.md:83`), nor 14,099
   (`docs/rewrite-module-map.md:26,:42`). `test_static_index.py` now has 295
   tests, not 270/252/286 (plan F10; audit `:365`), and its reads moved
   (`system/tests/test_static_index.py:23,83,5197,10975,12864,13034,13672,
   14154`). `panel_router.py` lines moved: `ENV_FLAG` `:25`, `flag_mode`
   `:48-57`, `uses_split_assets` `:59-62`, `legacy_reachable` `:64-67`,
   docstring `:5-20` (plan/audit cite `:46-54/:57-59/:62-64/:5-15`).
   `test_web_answer.py` legacy-route tests are `:370-423`;
   `test_web_panel_static.py` off/on checks are `:78-102,:105-142,:144-157`;
   `test_web_projects.py:335-336` reads both `index.html` and
   `panel/index.html`.
4. **Stale F12 status.** `docs/rewrite-retirement-exception-policy.md:12-14`,
   `docs/rewrite-retirement-pr-plan.md:16,:228,:394` and
   `docs/rewrite-retirement-composition-rehearsal-2026-12-27.md:19,:499`
   still say the reviewer verdict is pending / PR #1731 is open. PR #1731 is
   MERGED (2026-12-28T04:10Z) with reviewer `Verdict: approve 5c933c5`; the
   retirement PR still must apply Option A, but the status text is stale.
5. **G6 deferral changes the timeline and runbook anchors.** The recorded
   fact `rewrite.g6.deferral-2026-12-28` (`docs/rewrite-retirement-audit.md:115-123`)
   defers the retirement PR to the 2027-01-15T13:15Z re-audit, so the
   post-retirement phase does not begin at the 2027-01-01 gate; this checklist
   is date-agnostic. The runbook's G6 row
   (`docs/rewrite-si-reenable-runbook.md:18`) still says "the current
   deferred audit alone does not count" without naming the fact/re-audit date,
   and cites `docs/rewrite-retirement-audit.md:103-108` for the deferred
   column (now `:46-53` table, `:96-113` sec 3, `:115-123` G6 note).
6. **Stale runbook and contract anchors (G6/G7, sec 3/6/13/14).**
   `docs/rewrite-si-reenable-runbook.md:15` G3 cites
   `docs/behaviour-contract.md:832-875`, which is now panel UI sec 13; the
   expansion profile is sec 14 `:891-980` (`:929-980`, after row `:969`).
   `:17` G5 cites audit `:91-108` (actual table `:46-53`, sec 3 `:96-113`);
   `:19,:44,:49,:51,:134,:141` cite `cli.py:6745-6781` etc., but at `8343150`
   `cmd_work` is `cli.py:6844`, cadence `:6965-6983`, floor `:7023-7031`,
   JSON `:7035-7044`, exit `:7082`; at HEAD `fbc6d46` (after #1783):
   `cmd_work` `:6849`, cadence `:6970-6988`, floor `:7028-7036`, JSON
   `:7040-7049`, exit `:7087`; `:107` attributes
   `sched_self_improvement` to `schedules.json:163-174` (those are
   `sched_track4_retirement_verify`; self-improvement is `:187-197`, guard
   `:195`). `docs/behaviour-contract.md` sec 3 cites `guard-tool.py` lines
   beyond its current 598 lines (`:204-263` cite `:431-437,:490,:809,
   :1413-1443,:1562,:1635,:1677,:1740,:1834,:1880,:1915,:2007,:2022,:2131,
   :2191,:2198,:2220,:2297,:2315`); the rule bodies are in
   `guard_rules.py` (`_denial` `:507`) / `guard_legacy.py`, and the adapter
   keeps `_apply_expansion_profile` `:175-185` and `_load_rules` `:188-274`
   (F12 sec 5 requires re-pointing). Sec 13 `:827,:833` cite legacy
   `static/index.html` offsets that no longer match (`:837` cites
   `metrics_router.snapshot`, now deleted); `:850-858` lists eight assets and
   omits `panel-routines.js` (`panel_router.py:32-42`, live). Sec 6 `:563`
   cites `schedules.json:122-132`; the hourly-work-update row is now
   `:258-268`. Sec 14 `:939` cites `guard-tool.py:392-410,491`; after Step 1b
   the cap read sites are adapter `:175-185,:188-274` and `guard_rules.py:382,
   396,489` (re-verified at HEAD `fbc6d46`: cap-read sites unchanged,
   `guard-tool.py` still 598 lines).
7. **`copilot.env` is untracked - revert needs a manual restore.** `.gitignore:2`
   ignores it (`git ls-files copilot.env` empty). `git revert` restores code,
   files and `schedules.json` but not the five flag lines; without the manual
   restore (sec 3 step 3) the restored `track4_onweek` reports
   `copilot_env_sha_mismatch`/flags off and the rollback is not complete.
8. **Revert clock semantics.** `track4_onweek.py:64-72` at `b4a74b2` (was `:61-69` at `8343150`) hardcodes the
   pre-flip live starts/earliest dates; after revert+restart it reports
   eligible immediately while runbook `:13` says the clock restarts. Record
   the restart time and require a fresh window before re-retiring (sec 3
   step 8).
9. **`track4_onweek` post-retirement env sha is not yet updated.** Current
   `system/agentsctl/track4_onweek.py:86-93` still expects `044b4d58...` /
   `e998e9b1...` (was `:80-85` at `8343150`); the retirement PR must set
   `ddd7eb80...` and update `test_track4_onweek` (`:267-1008` relevant
   env/schedule tests at `b4a74b2`, was `:252-770` at `8343150`; expected
   count 28 at `8343150`). Smoke step 4 checks the string.
10. **Expected post-retirement test counts are derived, not re-run.** At
    `8343150` the 48-module baseline is 2074 tests (2 failures). Applying the
    composed-rehearsal deltas (guard_engine_v2 -6 -> 18, guard_rules -2 -> 4,
    prompt_builder_v2 -5 -> 10, runner_stages_v2 -5 -> 6, metrics_v2 -11 ->
    8, panel_split -2 -> 7, web_panel_static -2 -> 5, web_answer -2 -> 17,
    project_report -3 -> 9, track4_onweek -3 -> 28) gives 2033;
    `test_static_index` is expected to keep 295 after porting to the split
    source (286 at `5460a42` + 9 from `#1751`), and `test_core` 834
    (skipped=30) / `test_deviation` 187 are unchanged. Re-measure at the real
    retirement PR head; if a legacy-only static-index case is retired, record
    the lower count. The composed rehearsal at `5460a42` (`treeA`) is the
    precedent for the deltas; no composed tree was rebuilt at `8343150`.

## 5. Observed test evidence (exact commands, last lines)

- `env -i PATH="/home/user/projects/agents/runtime/cli/1.0.129/node_modules/.bin:/usr/local/bin:/usr/bin:/bin" HOME="$HOME" TMPDIR=/tmp python3 -m unittest <48 modules in sec 2 step 7>` at `8343150`: `Ran 2074 tests in 160.350s` / `FAILED (failures=2, skipped=34)`; failures `test_every_split_asset_is_under_3000_lines` (`test_panel_split.py:56`, 3008) and `test_bundled_snapshot_renders_when_live_docs_are_unavailable` (`test_tools_panel.py:147`, 24 != 30).
- `env -i PATH=... TMPDIR=/tmp python3 -m unittest system.tests.test_deviation` at `8343150`: `Ran 187 tests in 0.539s` / `OK`.
- Per-suite baseline at `68fa3df` (same 48 modules, flags unset; `#1760` only adds tests outside this list): all pass except `test_panel_split` (9 tests, 1F) and `test_tools_panel` (15 tests, 1F); key counts `test_static_index` 295, `test_track4_onweek` 31, `test_metrics_v2` 19, `test_core` 834 (skipped=30), `test_deviation` 187; deleted-module pre-retirement counts `test_metrics_shadow` 15, `test_panel_shadow` 7, `test_router_fallback` 14.
- Live smoke subset at 07:00-07:16Z: split panel 200/404 checks and `/api/health` pass; both canaries `flag=on matched=true`; `smoke.sh post` exit 0; `smoke.sh tree` exit 1.

## Limits and follow-ups

- Docs-only; the post-shaped tree was a static simulation and no composed
  retirement PR was rebuilt or merged. `ops` owns the retirement PR (after the
  2027-01-15 re-audit) and the smoke run; `frontend` owns trimming
  `panel-core.js` (gap 1) or the limit; `pm` owns the revert merge and the
  hourly deploy/restart record; the human/operator owns the `copilot.env`
  restore. The 2027-01-01 gate and `rewrite.freeze` are untouched.
