# Step 3 flag-branch/fallback retirement dry-run rehearsal (Track 4 pre-retirement)

Owner: `ops`, 2026-12-27. Docs-only report: no Step 3 code change is landed in
this PR, and no `AGENTS_*_V2` flag, `copilot.env`,
`system/config/org.json`, `system/config/schedules.json`, `rewrite.freeze`, SI
row, `KNOWN_STALL_GAPS`, 2027-01-01 gate or legacy module is changed on
`main`. Task: `msg_1798401938727257eea`; branch
`agent/ops/msg_1798401938727257eea`; plan
`docs/rewrite-retirement-pr-plan.md` Step 3 (lines 171-196); contract
`docs/rewrite-retirement-audit.md` sec 6.1-6.4 and findings F12/F13.

Anchor refresh 2027-01-01 at `origin/main` `509f6ac` (docs-only; task `msg_1798815569406585ceb`): `STEP3-ANCHORS` block and prose anchors re-derived by symbol at `509f6ac` (`schedules.json:97-105`/`:107-115`/`:177-185`/`:187-198`, `track4_onweek.py:99,:121-122,:361-362,:1373,:1408,:3404,:3424,:3490,:3618`, `metrics_shadow.py:145,:235`, `metrics.py:273-1121`, `guard_legacy.py:1828`, `prompt_router.py:27`, `prompt_builder_v2.py:33`, `scheduler.py:24,455-458`); `68692e3` and earlier-HEAD labels kept; current-HEAD note: `schedules.json` gained `sched_track4_g4_dispatch`, `sched_track4_lift_finalize`, `sched_track4_g2_waiver` and `sched_track4_precloseout_1245`/`1302`, `sched_self_improvement` is every 15m, and the 250M token budget cap was removed 2026-12-31; recorded Step 3 outcome unchanged; no code, flag, config, `rewrite.freeze`, SI row or gate changed.

## 1. Method and validation base

- Rehearsal base is current `origin/main` `68692e3` (#1734, merged
  2026-12-27T23:24Z: the Step 2 panel rehearsal report). Task base/HEAD is
  `cebb631` (#1733). `git diff --stat HEAD origin/main` is exactly one docs
  file (`docs/rewrite-retirement-step2-rehearsal-2026-12-27.md`, +390); all
  code/config/test anchors below are identical at `68692e3` and `cebb631`,
  and the line-anchor check was run at both (sec 4).
- Pre-split state at `68692e3`: Step 1b merged (#1730, `f120f22`: legacy
  guard engine extracted to `system/agentsctl/guard_legacy.py`, 1,882 lines);
  Step 1c merged (#1726, `5742b37`: `metrics_shared.py`, 2,661 lines); Step
  1a OPEN (#1727, `prompt_blocks.py` split; touches `prompts.py`,
  `prompt_router.py`, `prompt_builder_v2.py` and will shift anchors by about
  +113 lines in `prompts.py`; re-anchor after it merges). F12 decision OPEN
  (#1731, branch `agent/ops/msg-1798396526553cc98fa`;
  `docs/rewrite-retirement-exception-policy.md` is not on `origin/main`
  yet; decision task `msg_1798396526553cc98fa`; do not re-decide it here).
  Step 2 rehearsal #1734 MERGED. `docs/rewrite-retirement-step2-rehearsal-2026-12-27.md`
  is the pattern followed.
- Re-anchored at current HEAD `53726a1` (after #1727 merged): `prompts.py`
  is 1,913 lines (import `:1733`, `prompt_router.decide` `:1781-1788`),
  `prompt_blocks.py` is 2,112 lines, `prompt_builder_v2.py` is 338 lines,
  `metrics.py` is 3,211 lines (legacy `snapshot` `:273-1101`) and
  `metrics_shared.py` is 2,695 lines (`render_prometheus` `:2509-2657`).
  Anchors recorded below at `68692e3` are historical for that rehearsal base.
- Re-anchored at HEAD `dcf16ef` (after #1783): `runner.py` is 9,689 lines; the
  `runner_router` call lines at `68692e3` are now
  `:588,4199,7408,7968,8087,8380,8534,8638,8648,8705,8903,8916` (sec 2.1);
  `cli.py` metrics snapshot is `:9383` (was `:9378`), `cmd_metrics_shadow` is
  `:9498` (was `:9493`) and its subcommand block is `:11388-11410` (was
  `:11383-11405`).
- Re-anchored at HEAD `fbc6d46` (after #1786): `runner.py` is 9,773 lines; the
  `runner_router` call lines are now
  `:588,4226,7472,8035,8156,8460,8614,8718,8728,8785,8987,9000` (was
  `:588,4199,7408,7968,8087,8380,8534,8638,8648,8705,8903,8916` at `dcf16ef`).
- Throwaway dry-run tree: `runtime/tmp/step3-dryrun`, extracted with
  `git archive origin/main | tar -x` (`git worktree add` is blocked by the
  read-only `.git` sandbox). All edits in sec 3 were applied there with
  `runtime/tmp/step3_patch.py`, tested, and the tree is discarded; no
  dry-run commit or branch was pushed. Clean baseline copy:
  `runtime/tmp/step3-baseline` (same archive, unedited).
- Tests ran with the five v2 flags unset (F13): `env -i PATH=... HOME=...
  TMPDIR=/tmp`, no `AGENTS_*_V2` in the environment, and
  `/home/user/projects/agents/runtime/cli/1.0.129/node_modules/.bin` (the
  `AGENTS_COPILOT_BIN` directory, `copilot.env:31`) prepended to PATH so
  runner subprocess tests find `copilot`. No flag or env file was edited.
- F12 was not re-decided. The dry-run applied provisional Option A (propagate
  the v2 exception to the existing caller boundary; retire
  `shadow.record_router_fallback`, the `router_fallback` stage and
  `test_router_fallback.py`) only so the rest of the edit list could be
  tested end to end. Every F12-dependent edit is marked **pending F12** in
  sec 3. If `main`/`reviewer` choose another option in `msg_1798396526553cc98fa`,
  only the **pending F12** blocks change; the rest of sec 3 stands.

## 2. Current-main re-inventory (at `68692e3`)

Module sizes at `68692e3` (plan/audit figures are stale where noted in sec 5):

| File | Lines | Key anchors at `68692e3` |
|---|---|---|
| `system/agentsctl/guard_router.py` | 122 | `ENV_FLAG` `:30`, fallback call `:95`, `decide` `:76-122` |
| `system/agentsctl/guard_legacy.py` | 1,882 | `evaluate` `:1587` (Step 1b extraction, not in plan Step 3 list) |
| `system/hooks/guard-tool.py` | 598 | imports `:152-161`, `evaluate` shim `:524-526`, router block `:529-576`, `main` `:578-597` (blanket `except` `:593-594`) |
| `system/agentsctl/prompt_router.py` | 158 | `ENV_FLAG` `:29`, `decide` `:107-158`, fallback call `:139` |
| `system/agentsctl/prompts.py` | 3,900 | import `:3720`, `prompt_router.decide` `:3768-3776` (pre-#1727; HEAD `:1733`, `:1781-1788`) |
| `system/agentsctl/prompt_builder_v2.py` | 380 | `BLOCK_INBOX_MESSAGE` budget `:62` (24,576) |
| `system/agentsctl/runner_router.py` | 332 | legacy import `:30`, `ENV_FLAG` `:34`, `decide` `:97-143`, fallback call `:121` |
| `system/agentsctl/runner_stages_legacy.py` | 303 | whole file |
| `system/agentsctl/runner.py` | 9,553 | import `:29`, 12 router calls (sec 2.1) |
| `system/agentsctl/metrics_router.py` | 154 | `ENV_FLAG` `:32`, `decide` `:99-137`, fallback call `:115`, `snapshot` `:140-154` |
| `system/agentsctl/metrics_shadow.py` | 253 | `build_record` `:140-204`, `run` `:205-253`, `metrics_router.*` at `:194,:201,:233` |
| `system/agentsctl/metrics.py` | 3,196 | legacy `snapshot` `:273-1088` (815 lines) |
| `system/agentsctl/panel_router.py` | 101 | `ENV_FLAG` `:25`, `MODE_*` `:26-27`, `flag_mode` `:48-56`, `uses_split_assets` `:59-61`, `legacy_reachable` `:64-66` |
| `system/agentsctl/panel_shadow.py` | 314 | `build_record` `:261-285`, `run` `:289-314`, `panel_router.flag_mode` `:235,:297` |
| `system/agentsctl/shadow.py` | 320 | `STAGE_ROUTER_FALLBACK` `:39`, `KNOWN_STAGES` entry `:51`, `record_router_fallback` `:118-149` |
| `system/agentsctl/scheduler.py` | 969 | import `:23`, `JOB_TIMEOUTS` `:433-435`, dispatch `:452-455` |
| `system/agentsctl/track4_onweek.py` | 946 | `FLAG_SPECS` `:61-67`, env hashes `:80-81`, Step 5 consts `:163-166`, `_check_router_fallback` `:511-545`, call `:734`, field `:753`, render `:788-793`, body `:849` |
| `system/config/schedules.json` | 279 | `sched_panel_static_shadow` `:73-81`, `sched_metrics_v2_shadow` `:83-91`, on-week rows `:153-161`, `:163-174` |

Inventory commands used (all from the tree root at `68692e3`):

```
grep -rn --include='*.py' --include='*.json' --include='*.md' --include='*.sh' \
  -E 'AGENTS_(GUARD_ENGINE|PROMPT_BUILDER|RUNNER_STAGES|PANEL_STATIC|METRICS)_V2' system/
# 125 hits in 32 files; production non-test files: the 8 routers/shadows,
# guard_legacy.py, guard_rules.py, prompt_builder_v2.py, runner_stages_v2.py,
# metrics_v2.py, track4_onweek.py, guard-tool.py, config/README.md,
# config/schedules.json + 13 test files.

grep -rn --include='*.py' -E '(import|from)[^#]*\b(guard_router|prompt_router|runner_router|runner_stages_legacy|metrics_router|metrics_shadow|panel_router|panel_shadow)\b|\b(guard_router|prompt_router|runner_router|runner_stages_legacy|metrics_router|metrics_shadow|panel_router|panel_shadow)\.' system/
# 148 hits: production callers are cli.py:9700 (call :9705; at 68692e3: :9378/:9383), web.py:1045-1061,1421,
# project_report.py:253, prompts.py:1799,1848 (at 68692e3: 3720,3768; earlier HEAD :1733,:1781), runner.py:29 + 12 calls (HEAD call lines in sec 2.1),
# scheduler.py:23,434,452-455, guard-tool.py:569-571, plus tests.
```

### 2.1 Runner call sites

The task body says "13 `runner.py` call sites" but lists 12 line numbers
(`:587,:3988,:7099,:7659,:7778,:8071,:8225,:8329,:8339,:8396,:8594,:8607`).
At `68692e3` there are **12 `runner_router.<fn>` calls plus the import at
`:29` = 13 references**; the plan's 12 line numbers are stale (shifted by
Step 1b/other merges; `runner.py` is 9,553 lines, not 8,598):

| Plan/task line | Current line | Call (`runner.py`) |
|---|---|---|
| `:587` | `:588` | `runner_router.answer_session_plan(` |
| `:3988` | `:4078` | `runner_router.question_event(` |
| `:7099` | `:7287` | `runner_router.select_turn_runner(` |
| `:7659` | `:7847` | `runner_router.fresh_after_missing_session(` |
| `:7778` | `:7966` | `runner_router.validate_result(` |
| `:8071` | `:8259` | `runner_router.classify_outcome(` |
| `:8225` | `:8413` | `runner_router.verify_gate(` |
| `:8329` | `:8517` | `runner_router.verify_outcome_status(` |
| `:8339` | `:8527` | `runner_router.verify_failure_reason(` |
| `:8396` | `:8584` | `runner_router.classify_stop(` |
| `:8594` | `:8782` | `runner_router.claim_enqueue(` |
| `:8607` | `:8795` | `runner_router.plan_retry(` |

At HEAD `dcf16ef` the 12 call lines are `:588,4199,7408,7968,8087,8380,8534,8638,8648,8705,8903,8916` (`runner.py` 9,689 lines); the table above records `68692e3`. At HEAD `fbc6d46` (after #1786) the 12 call lines are `:588,4226,7472,8035,8156,8460,8614,8718,8728,8785,8987,9000` (`runner.py` 9,773 lines).

Each call passes the router-only keywords `home=`, `agent=`, `run_id=`
(wrappers forward `**kwargs` to `runner_stages_v2`); direct v2 calls must
drop them. `validate_result` in v2 accepts `result_schema`, `repo_work`,
`verify_enforced` only; `select_turn_runner` accepts `requested_runner`,
`agent_runner`, `codex_pilot`; the other v2 signatures match the remaining
call arguments (checked by running `test_core`/`test_result_guard` after the
rewrite).

## 3. Ordered edit list (validated at `68692e3`, dry-run applied in full)

Order follows retirement-audit sec 6.4 and the plan Step 3 text. Steps 1a/1b/
1c pre-splits are not redone here (1b/1c are on main; 1a is #1727). Every
step was applied in the throwaway tree and the acceptance suite passed
(sec 4).

### A. `copilot.env` lines 37-41 (org root, not in git)

`/home/user/projects/agents/copilot.env` (43 lines, mode 600) is the live
file; current sha256 `044b4d58...` (expansion mode). The 2026-12-31T03:30Z
close-out (`sched_expansion_week_verify`) removes only line 43
(`AGENTS_EXPANSION_PROFILE=track3-expansion-2026-12`), leaving the comment
at `:42` and the five v2 flags `on`; that file's sha256 is `e998e9b1...`
(`track4_onweek.POST_CLOSEOUT_ENV_SHA256`).

- Remove only the five flag lines `copilot.env:37-41`
  (`AGENTS_GUARD_ENGINE_V2=on`, `AGENTS_PROMPT_BUILDER_V2=on`,
  `AGENTS_RUNNER_STAGES_V2=on`, `AGENTS_PANEL_STATIC_V2=on`,
  `AGENTS_METRICS_V2=on`). Leave `:35` comment, `:36` `AGENTS_ORG_ROOT`, and
  the post-closeout comment `:42`; line 43 is already gone after the
  close-out.
- **New post-retirement `copilot.env` sha256** (post-closeout file minus
  lines 37-41; 1,767 bytes):
  `ddd7eb80d06a6f1dd8f104a25248dff1251b07553446053ef8b5977ba33b385c`.
  Computed as `sha256(current file with line 43 removed, then lines 37-41
  removed)`. If `main` also wants the `:35` header comment removed the sha
  becomes `42e05c7c8e8e1c0ad33dc019ca023e6952cdcd240b86d9c0df7651615ce319ff`
  (1,693 bytes); recommend removing only the five lines so the diff stays
  the exact Step 3 text.
- Dry-run note: the repo tree was not edited for `copilot.env` (the live
  file is edited in the retirement PR after the close-out). `track4_onweek`
  still expects the old shas/flags — see step H.

### B. Guard (`AGENTS_GUARD_ENGINE_V2`)

- Delete `system/agentsctl/guard_router.py` (122 lines).
- Delete `system/agentsctl/guard_legacy.py` (1,882 lines; Step 1b extracted
  the legacy engine here; plan Step 3 names only `guard-tool.py` pre-split lines 2069-2249,
  which is now `guard_legacy.py:1828`). `guard_rules.py` exports every
  symbol `guard-tool.py` imports from it (`DEFAULTS` `:40`, `RULE_BASH_READ`
  `:74`, `RULE_GUARD_APPROVE` `:82`, `RULE_SHADOWED_PROGRAM` `:92`,
  `RULE_HINTS` `:94`, `SHADOWED_PROGRAM_MODES` `:103`, `_org_root` `:517`).
- `system/hooks/guard-tool.py` (598 lines): remove docstring mention `:132`;
  replace the `guard_legacy` imports `:152-161` with `guard_rules` imports
  of the same symbols; delete the `evaluate` shim `:524-526`, the router
  constants `:529-533`, `_record_router_fallback` `:536-551` (**pending
  F12**), and `_routed_evaluate` `:553-576`.
- `main` `:578-597`: call
  `guard_rules.evaluate(event, _load_rules())` directly. Per F12 Option A
  (**pending F12**) keep only a narrow stdin JSON parse guard and remove
  the outer `try`/`except Exception: return` (`:579,:593-594`, the
  "`guard-tool.py` line 2431 swallow" cited by the plan; now `:593-594`) so a
  `guard_rules.evaluate` exception exits non-zero with a traceback on
  stderr while `_load_rules`, `_consume_approval`, `_write_pending` and the
  print path stay unchanged. Keep the `system/config/org.json` hook
  entrypoint (`org.json:66-69`, `guard-tool.py:61`).
- Update the `guard_rules.py` docstring flag sentence `:27-30`.
- Tests: `system/tests/test_guard_engine_v2.py:373` `RouterFlagTests` class
  (flag/shadow/router + guard-tool mode tests, 6 tests) deleted with the
  router; `system/tests/test_guard_rules.py:34` import and router/shadow
  tests `:131-185` rewritten/deleted (2 tests); `test_router_fallback.py`
  (14 tests) deleted **pending F12**; add the F12-recommended regression
  that guard-tool does not swallow an `evaluate` exception
  (`test_tool_guard_hook.py` or `test_guard_engine_v2.py`) **pending F12**.

### C. Prompt (`AGENTS_PROMPT_BUILDER_V2`)

- Delete `system/agentsctl/prompt_router.py` (158 lines; flag `:29-49`,
  `decide` `:107-158`, fallback call `:139`). Or collapse it to a direct
  `prompt_builder_v2.compose` call; F12 Option A deletes it entirely.
- `system/agentsctl/prompts.py`: change `:1733` (`from . import prompt_builder_v2, prompt_router`)
  to import `prompt_builder_v2` only; replace `prompt = prompt_router.decide(...)`
  `:1781-1788` with
  `prompt = prompt_builder_v2.compose(_v2_blocks(), budgets).text`
  (`budgets` keeps `BLOCK_PREFLIGHT_CONTEXT: preflight_meta["preflight_cap"]`).
  The legacy string assembly `:1657-1731` is still computed and discarded
  by this minimal edit; deleting the legacy composition body is tracked by
  Step 1a (#1727, merged) and audit sec 6.1 (the Step 1a split re-exports the
  constants into `prompt_blocks.py`; the `68692e3` rehearsal anchors were
  `:3720,:3768-3776` and legacy assembly `:3690-3718`).
- Step 1a dependency: after #1727, `prompt_router.py:27` imports
  `prompt_blocks.CACHE_BREAKPOINT` and `prompt_builder_v2.py:33` imports
  `prompt_blocks`; the retirement PR must delete `prompt_router.py` and
  update `prompt_builder_v2.py`'s imports if they still point at
  `prompts.py`.
- **New behaviour finding (v2 inbox budget, sec 5 F-S8):** with v2
  unconditional, `prompt_builder_v2.DEFAULT_BUDGETS[BLOCK_INBOX_MESSAGE]`
  (`prompt_builder_v2.py:62`, 24,576 B) truncates large replayed histories:
  the `test_core` 20-turn fixture produces a **70,261-byte** `inbox_message`
  block and `compose` returns `truncated=('inbox_message',)` with
  `turn 19 reply` cut off, failing three tests that passed on the legacy
  path:
  `test_core.py:2531` (`assertIn("turn 19 reply", prompt)` `:2494`),
  `test_core.py:2605` (`:2590`),
  `test_core.py:8904` (`:8708`). The retirement PR must either raise the
  inbox budget (the dry-run passed `BLOCK_INBOX_MESSAGE: 98_304` in the
  `prompts.py` compose budgets and all three tests passed unchanged) or
  update the three tests to the bounded-composer expectation. This is a
  contract/behaviour choice, not re-decided here.
- Tests: `test_prompt_builder_v2.py:26` import and the 5 router tests
  `:150-270` deleted; flag-pinned prompt tests still pass because
  `build_prompt` now always composes v2; `test_prompt_differential.py` /
  `prompt_differential.py:28,783-835,901` consume the prompt shadow log
  (no writer after retirement; dry-run corpus test skips without
  `runtime/corpus`, so re-check at PR time with corpus).

### D. Runner (`AGENTS_RUNNER_STAGES_V2`)

- Delete `system/agentsctl/runner_router.py` (332 lines) and
  `system/agentsctl/runner_stages_legacy.py` (303 lines).
- `system/agentsctl/runner.py`: `:29` `from . import runner_router` ->
  `from . import runner_stages_v2`; replace the 12 calls in sec 2.1 with
  `runner_stages_v2.<fn>(...)` and drop `home=`, `agent=`, `run_id=` from
  each call. Keep `runner.py`, `context_budget.py`, `result_guard.py`,
  `stop_policy.py` (no sibling changes).
- Tests: `system/tests/test_runner_stages_v2.py:11` import
  `runner_router, runner_stages_legacy as legacy`; `:386` `RunnerRouterTests`
  (5 tests) deleted; the legacy differential comparisons `:50,:99-107,
  :138-141,:188-194,:288,:373,:381` removed (pure v2 assertions remain).

### E. Metrics (`AGENTS_METRICS_V2`)

- Delete `system/agentsctl/metrics_router.py` (154 lines; flag `:30-50`,
  `decide` `:99-137`, fallback call `:115`, `snapshot` `:140-154`).
- Re-point the three production callers to `metrics_v2.snapshot` and fix
  their imports: `cli.py:20` (import list) + `:9705` (was `:9383`; `:9378` at `68692e3`); `web.py:33`
  (import list) + `:1421`; `project_report.py:19` + `:253`.
- Delete `system/agentsctl/metrics_shadow.py` (288 lines; `build_record`
  `:145-233`, `run` `:235-288`) and the `sched_metrics_v2_shadow` row
  (`schedules.json:107-115`). At `origin/main` `aa964a4` (post-#1797; docs-only
  slice `msg_17984921534113569f4`) remove `metrics_shadow` and `panel_shadow`
  from `scheduler.py:24`, the `JOB_TIMEOUTS` block `:434-436` (leaving
  `JOB_TIMEOUTS: dict[str, float] = {}`), and the dispatch branches
  `:455-458` (was `:23`, `:433-435`, `:452-455` at `68692e3`). The canary rows are needed through the 2027-01-01T13:04:05Z
  gate; retire the row only after the gate (plan Step 4 / audit sec 6.3).
  `cli.py` `cmd_metrics_shadow` (`:9498`, subcommand `:11388-11410`; at `68692e3` `:9493`, `:11383-11405`) is
  `metrics.shadow_report`, not `metrics_shadow.py`; keep it.
- Delete legacy `metrics.snapshot` (`metrics.py:273-1121`, 829 lines;
  audit sec 6.1; Step 1c kept it until this step). It has no production
  caller after the router/canary deletions; re-point the **26 test files**
  that call `metrics.snapshot(` (58 hits) to `metrics_v2.snapshot(` and add
  the `metrics_v2` import: `test_cancel_coverage`, `test_concise_default_agent`,
  `test_core`, `test_cost_per_deliverable`, `test_memory_injection_bytes`,
  `test_metrics_project_scope`, `test_metrics`, `test_metrics_series`,
  `test_metrics_tokens`, `test_metrics_tool_failures`, `test_metrics_untagged`,
  `test_metrics_v2`, `test_metrics_window`, `test_peak_window`,
  `test_project_report`, `test_prompt_economy_report`, `test_retry_amplified`,
  `test_runs_failed`, `test_segment_cost_ledger`, `test_skill_adoption`,
  `test_skill_load_failures`, `test_subagent_tokens`, `test_task_stage_costs`,
  `test_tiers`, `test_tool_failure_classes`, `test_tool_output_by_tool`
  (all under `system/tests/`). If `main` prefers to keep
  `metrics.snapshot` as a thin compatibility alias, the 26-file port drops
  out; the plan Step 3 body names only the router branch and the canary,
  so confirm deletion in the retirement PR (F-S7).
- Tests: delete `test_metrics_shadow.py` (15 tests);
  `test_metrics_v2.py:30-31` imports and classes `MetricsRouterTests`
  `:268-353` (4 tests) and `MetricsShadowTests` `:355-588` (7 tests)
  deleted; `test_scheduler_jobs.py:545` patches `scheduler.metrics_shadow` (was `:274` at `68692e3`)
  (switch to `scheduler.corpus_refresh` and job `"corpus-refresh"`);
  `test_project_report.py:296` `test_report_snapshot_is_legacy_when_flag_off_or_unset`
  and `:339` `test_report_snapshot_is_legacy_in_shadow_mode` and `:356`
  `test_report_snapshot_falls_back_to_legacy_on_v2_error` deleted/rewritten
  (report always calls `metrics_v2.snapshot`; keep the `:315` v2 test with
  the flag wrapper removed). `test_metrics_v2.py` `metrics.snapshot` calls
  `:162,:212` also re-pointed.

### F. Panel (`AGENTS_PANEL_STATIC_V2`; shared with Step 2, do once)

- `system/agentsctl/panel_router.py`: make split-only — remove docstring
  flag text `:1-18`, `import os` `:22`, `ENV_FLAG`/`MODE_OFF`/`MODE_ON`
  `:25-27`, `_OFF_VALUES`/`_ON_VALUES` `:42-45`, `flag_mode` `:48-56`,
  `uses_split_assets` `:59-61`, `legacy_reachable` `:64-66`; keep
  `STATIC_DIR`/`PANEL_DIR` `:29-30`, `ASSETS` `:32-40`, `asset_path` `:69-77`,
  `asset_names` `:80-81`, `content_type` `:84-91`, `shell_html` `:94-101`.
  This duplicates `docs/rewrite-retirement-step2-rehearsal-2026-12-27.md`
  sec 3 (panel_router split-only); Step 2 and Step 3 touch the same block,
  so apply once in the combined retirement PR.
- `system/agentsctl/web.py`: drop the `panel_router.uses_split_assets()`
  gate `:701` and the off/legacy branch `:718-732` (shared with Step 2);
  `/static/index.html` returns 404. `INDEX_HTML`/`index_html` deletion and
  `static/index.html` removal belong to Step 2.
- Delete `system/agentsctl/panel_shadow.py` (314 lines; `build_record`
  `:261-285`, `run` `:289-314`) and the `sched_panel_static_shadow` row
  (`schedules.json:97-105`), plus the `scheduler.py:24,455-456` hookup
  (was `:23,452-453` at `68692e3`)
  (already removed with the `metrics_shadow` import/dispatch in step E).
  Canary rows are needed through 2027-01-01T13:04:03Z; retire only after
  the gate.
- Tests: delete `test_panel_shadow.py` (7 tests);
  `test_panel_split.py:157-165` flag-mode test deleted;
  `test_web_panel_static.py:79-103,:145-151` off-mode tests deleted and the
  `_flag` helper made a no-op (on-mode tests `:106-143,:153-158` remain);
  `test_web_answer.py:661-717` four legacy `/static/index.html` route tests
  now assert 404 (token test: 401 without token, 404 with token);
  `test_web_auth_loopback.py:27,135` drops the `panel_router.ENV_FLAG`
  patch; `test_panel_panel` readers in Step 2's list stay as documented
  there.
- **New miss beyond the Step 2 reader list:** `test_providers.py:328`
  asserts `function initProviders(` inside the served `/` HTML. With the
  split shell the function lives in `static/panel/panel-*.js`; this test
  already fails on the baseline when `AGENTS_PANEL_STATIC_V2=on` (proved
  at `68692e3`: same assertion failure with the live on-mode HTML). Update
  it to check the concatenated `panel_router.asset_names()` `.js` assets
  (dry-run passed after that change).

### G. Shadow `router_fallback` stage and `test_router_fallback` (**pending F12**)

Cite `msg_1798396526553cc98fa` / PR #1731; do not re-decide. If Option A is
confirmed:
- `shadow.py`: delete `STAGE_ROUTER_FALLBACK` `:39`, its `KNOWN_STAGES`
  entry `:51`, `record_router_fallback` `:118-149`, and the docstring
  mention `:15-16`. Keep the other stages in `KNOWN_STAGES` (frozen
  historical logs and `track4_onweek` static/canary checks still read
  them).
- Delete `system/tests/test_router_fallback.py` (14 tests).
- Per-router fallback tests calling deleted routers:
  `test_guard_engine_v2.py:462-530`, `test_prompt_builder_v2.py:180-214`,
  `test_runner_stages_v2.py:486-532`, `test_metrics_v2.py:322-352`
  (deleted or reduced to pure v2 assertions in the dry-run).
- `track4_onweek.py` (at `b4a74b2`, was `68692e3`): delete `ROUTER_FALLBACK_RELPATH` `:238`,
  `_check_router_fallback` `:648-682`, the call `:871`, the `"fallback"`
  report field `:890`, the render lines `:926-931`, the message body block
  `:986-991`, and the docstring bullet `:29-31`; keep `STEP5_WINDOW_START`
  `:237` and `_check_supervisor_log` `:683`. Delete the fallback tests
  `test_track4_onweek.py:836-883,:885-902,:1023-1041` and `_write_fallback`
  `:204-209` (was `:362-408,:410-426,:474-490` and `:203-208` at `68692e3`).

### H. Companion Step 4/5 edits the flag removal forces

Removing the five flags without these leaves the on-week gate drifting on
its next 6h tick (`flag_not_on:<NAME>`, `copilot_env_sha_mismatch`); plan
Steps 4-5 own the full detail and are not re-designed here:
- `track4_onweek.py`: `FLAG_SPECS` `:64-70`, `V2_FLAGS` `:71`,
  `LIVE_START_BY_STAGE` `:72` (keep historical live starts for the static
  shadow checks), `EXPECTED_ENV_SHA256` `:86`,
  `POST_CLOSEOUT_ENV_SHA256` `:87`, `EXPECTED_ENV_SHA256_BY_MODE` `:89-93`
  -> new post-retirement sha `ddd7eb80...` (step A); `_check_env`
  `:366-418` (was `:61-67,:68,:69,:80,:81,:82-85,:266-320` at `68692e3`).
- `test_track4_onweek.py`: `:724` env-sha reconciliation, `:754` time-bound
  env regression, `:954-1008` shipped-schedules/loader (was
  `:588,:618,:716-770` at `68692e3`).
- `schedules.json`: `sched_track4_onweek_health` `:153-161` note/sha and
  `enabled: false` (or retire the row) so the 6h job does not report the
  intentional flag removal as drift; keep `sched_track4_retirement_verify`
  `:163-174` as the historical record.
- `schedules.json` stale note refresh (`:104-105,:119-121,:134-135`) is
  plan Step 4 / audit sec 6.3; the dry-run removed the two canary rows
  `:73-81,:83-91` only.

### I. Doc and contract traces that must move with the code

Current-state docs (edit in the retirement PR):
- `docs/behaviour-contract.md`: `:362`, `:421`, `:438-440`, `:653-671`,
  `:837-846`, `:864-868` mention the five flags and the deleted
  routers/shadows (the full section list is in
  `docs/rewrite-retirement-exception-policy.md` sec 5 on branch
  `agent/ops/msg-1798396526553cc98fa`, pending F12 merge). Re-point
  `metrics_router.snapshot` at `:837-838` and `metrics_shadow.py` / canary
  refs at `:842,:864-868`.
- `README.md:295-297` and `docs/cli-ref.md:17-18` list the router/landing
  modules; drop the deleted ones.
- `system/config/README.md:14` says `AGENTS_PROMPT_BUILDER_V2` off/on
  compose; update to the single v2 composer.
- `system/GUARDS.md` has no flag/router hits (checked).
- `docs/rewrite-module-map.md` lists the old modules/line counts (see the
  Step 2 report's F14 for the legacy shell; the deleted routers/shadows
  are listed there too).
- Step/switch runbooks that describe current state (`docs/rewrite-switch-runbook.md`
  18 hits at `:5,:12-20,:41-50,:85,:95,:101,:116`;
  `docs/rewrite-switch-metrics-v2-runbook.md` 22 hits at `:1,:8-22,:31-37,
  :68-106,:114-129`): mark the flags retired or re-point to the post-retirement
  text rather than leaving instructions that read a deleted flag.
- Dated decision/rehearsal records need no edit (historical):
  `docs/rewrite-parity-audit-readiness.md` (68 hits),
  `docs/rewrite-retirement-audit.md` (31),
  `docs/rewrite-retirement-pr-plan.md` (28),
  `docs/rewrite-si-loop-readiness-audit.md` (8),
  `docs/rewrite-si-reenable-runbook.md` (2),
  `docs/rewrite-track4-expansion-closeout-rehearsal-2026-12-27.md` (5),
  `docs/rewrite-track4-onweek-corpus-refresh-2026-12-26.md` (5),
  `docs/rewrite-track4-switch-decision-packet.md` (16),
  `docs/rewrite-track4-switch-rollback-rehearsal-2026-12-24.md` (18).

## 4. Observed test results (exact commands and last lines)

All commands run from the tree root with the five v2 flags unset and the
copilot bin dir on PATH:

```
P="/home/user/projects/agents/runtime/cli/1.0.129/node_modules/.bin:$PATH"
env -i PATH="$P" HOME="$HOME" TMPDIR=/tmp python3 -m unittest <modules>
```

Line-anchor check (the same 89 targets are listed in the anchor block
below and were verified against both `68692e3` (origin/main archive) and
`cebb631` (HEAD worktree)):

```
python3 - <<'PY'
import pathlib, re, sys
root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".")
report = pathlib.Path("docs/rewrite-retirement-step3-rehearsal-2026-12-27.md").read_text()
if len(sys.argv) > 1:
    report = (root / "docs/rewrite-retirement-step3-rehearsal-2026-12-27.md").read_text()
block = report.rsplit("<!-- STEP3-ANCHORS-BEGIN -->", 1)[1].split("<!-- STEP3-ANCHORS-END -->", 1)[0]
items = re.findall(r"^  ([^:\n]+):(\d+): (.+)$", block, re.M)
bad = []
for rel, line, needle in items:
    lines = (root / rel).read_text(encoding="utf-8").splitlines()
    if int(line) > len(lines) or needle not in lines[int(line) - 1]:
        bad.append(f"{rel}:{line}")
print(f"anchor check: {len(items) - len(bad)}/{len(items)} OK")
sys.exit(1 if bad else 0)
PY
```

Last line at HEAD `cebb631` and at the `68692e3` archive: `anchor check: 89/89 OK`.

Retirement-PR test command list (v2 flags unset, per F13; includes
`system.tests.test_deviation`):

```
env -i PATH="$P" HOME="$HOME" TMPDIR=/tmp python3 -m unittest \
  system.tests.test_guard_engine_v2 system.tests.test_guard_rules \
  system.tests.test_guard_approval system.tests.test_tool_guard_hook \
  system.tests.test_prompt_builder_v2 system.tests.test_prompt_limits \
  system.tests.test_prompt_skills system.tests.test_prompt_repomap \
  system.tests.test_prompt_differential system.tests.test_prompt_shadow_stage \
  system.tests.test_prompt_shadow_remaining system.tests.test_runner_stages_v2 \
  system.tests.test_metrics_v2 system.tests.test_metrics \
  system.tests.test_metrics_untagged system.tests.test_metrics_series \
  system.tests.test_metrics_tokens system.tests.test_metrics_project_scope \
  system.tests.test_metrics_window system.tests.test_metrics_tool_failures \
  system.tests.test_panel_split system.tests.test_static_index \
  system.tests.test_web_panel_static system.tests.test_web_answer \
  system.tests.test_web_auth_loopback system.tests.test_panel_drift \
  system.tests.test_selfcheck system.tests.test_providers \
  system.tests.test_project_report system.tests.test_scheduler_jobs \
  system.tests.test_track4_onweek system.tests.test_core \
  system.tests.test_deviation
```

| Run | Result (last lines) |
|---|---|
| Dry-run tree, full acceptance list (flags unset) | `Ran 1761 tests in 110.506s` / `OK (skipped=34)` |
| Baseline `68692e3`, same list (flags unset) | `Ran 1800 tests in 114.700s` / `OK (skipped=34)` |
| Dry-run tree, `system.tests.test_deviation` alone | `Ran 187 tests in 0.545s` / `OK` |
| Dry-run tree, all `system/tests/test_*.py` modules (flags unset, copilot PATH) | `Ran 4455 tests in 336.748s` / `FAILED (failures=1, skipped=44)` — only pre-existing `test_tools_panel.ToolsRenderedTests.test_bundled_snapshot_renders_when_live_docs_are_unavailable` (`24 != 30`), which also fails on the clean baseline |

The 39-test reduction between baseline (1800) and dry-run (1761) is
intentional removals: `test_guard_engine_v2` -6, `test_guard_rules` -2,
`test_prompt_builder_v2` -5, `test_runner_stages_v2` -5, `test_metrics_v2`
-11, `test_panel_split` -1, `test_web_panel_static` -3, `test_track4_onweek`
-3, `test_project_report` -3. Whole files deleted outside the acceptance
list: `test_router_fallback.py` (14 tests), `test_metrics_shadow.py` (15),
`test_panel_shadow.py` (7). `test_web_answer` keeps all 19 tests (4 legacy
route tests rewritten from 200 to 404). F13 note: `test_core.py:32-40`
deletes ambient `AGENTS_*` at import, so the flags-unset run is the only
valid acceptance invocation; the live env run is for the web/panel suites
(`test_web_answer`, `test_web_panel_static`, `test_providers`).

## 5. Stale references, new findings and hidden dependencies

1. **F-S1 runner call-site count/lines.** Task says 13 call sites but lists
   12 numbers; the plan's 12 line numbers are stale (`:587,...` ->
   `:588,:4078,:7287,:7847,:7966,:8259,:8413,:8517,:8527,:8584,:8782,:8795`;
   the 13th reference is the import at `:29`). `runner.py` is 9,553 lines
   (audit 8,598).
2. **F-S2 guard-tool split moved everything.** `guard-tool.py` is 598
   lines (plan 1b 2,436; audit 2,409). The legacy engine is
   `guard_legacy.py` (1,882 lines), which must be deleted too (not named
   in plan Step 3). The blanket swallow is now `:593-594`, not `:2431`.
   Router constants are `:529-533`; `_routed_evaluate` `:553-576`.
3. **F-S3 signature/size drift.** `runner_router.py` is 332 lines (plan/
   audit 320); `metrics_shadow.py` is 253 lines (plan F3 183; audit 115;
   `build_record :140-204`, `run :205-253`); `metrics.py` is 3,196 lines
   with legacy `snapshot :273-1088` (plan/audit `:1937-2750`); Step 1c
   already moved the helpers to `metrics_shared.py` (2,661 lines at `68692e3`;
   2,695 at HEAD `53726a1`).
4. **F-S4 track4_onweek Step 5 anchors stale.** Plan Step 3 cites
   `:155,500-525,723,779`; at `68692e3` `STEP5_WINDOW_START`/`ROUTER_FALLBACK_RELPATH`
   were `:165-166`, `_check_router_fallback` `:511-545`, call `:734`, field
   `:753`, render `:788-793`, message body `:849`; at `b4a74b2` they are
   `:237-238`, `:648-682`, `:871`, `:890`, `:926-931`, `:986-991`
   (and plan F12's own `:511-544` at `5460a42` is `:648-681`).
5. **F-S5 F12 is pending, not landed.** `docs/rewrite-retirement-exception-policy.md`
   and its plan link are only on branch `agent/ops/msg-1798396526553cc98fa`
   (PR #1731 open at 2026-12-27T23:24Z-ish; verify before merge). All
   fallback/exception edits in steps B, C, G are marked **pending F12**;
   do not apply them as decided until `msg_1798396526553cc98fa` resolves.
6. **F-S6 Step 1a is still in flight.** PR #1727 (`prompt_blocks.py`) is
   OPEN and rewrites `prompts.py` (+113 lines), `prompt_router.py:27`,
   `prompt_builder_v2.py:33`. The 1a/3 anchors for prompts shift by about
   +113 lines after it merges; re-anchor at retirement-PR time. Step 1b
   (#1730) and 1c (#1726) are already on `origin/main`. Updated at HEAD
   `53726a1`: #1727 merged; `prompts.py` is 1,913 lines (import `:1733`,
   `decide` `:1781-1788`), `prompt_blocks.py` is 2,112 lines.
7. **F-S7 legacy `metrics.snapshot` deletion scope.** Plan Step 3 names
   the router branch, `metrics_shadow.py` and the schedule; audit sec 6.1
   and Step 1c's deferral imply deleting `metrics.snapshot`
   (`metrics.py:273-1121` at HEAD; `:273-1088` at `68692e3`) too. The dry-run deleted it and re-pointed 26
   test files (58 calls); if `main` keeps it as a shim, drop that block.
   Confirm in the retirement PR.
8. **F-S8 v2 inbox budget truncates large replayed history.** New
   behaviour finding, independent of F12: with `AGENTS_PROMPT_BUILDER_V2=on`
   the v2 composer caps `inbox_message` at 24,576 B
   (`prompt_builder_v2.py:62`). A 20-turn history fixture renders a
   70,261 B inbox block, so v2 drops `turn 19 reply` (`truncated=('inbox_message',)`),
   and 3 `test_core` tests fail that pass on the legacy path
   (`test_core.py:2549,:2590,:8708`). The dry-run passed
   `BLOCK_INBOX_MESSAGE: 98_304` in `prompts.py` and all 3 passed
   unchanged. The retirement PR must choose: raise/align the v2 inbox
   budget (contract sec 5) or update the 3 tests to the bounded-composer
   semantics.
9. **F-S9 panel split miss in `test_providers.py:328`.** It asserts the
   inline `function initProviders(` in `/` HTML; the split shell serves
   the JS from `static/panel/panel-*.js`. The test fails today with
   `AGENTS_PANEL_STATIC_V2=on` on the clean baseline (proved at
   `68692e3`), so it is both a Step 2 reader-list miss (F11 class) and an
   F13-class live-env failure. Dry-run updated it to concatenate
   `panel_router.asset_names()` `.js` assets and it passed.
10. **F-S10 Step 2/Step 3 overlap.** `panel_router.py` flag removal and
    `web.py:1045` split-only are in both rehearsal lists; `panel_shadow.py`
    and `sched_panel_static_shadow` are in both. Apply once, in the
    combined retirement PR, in Step 2-before-Step 3 order.
11. **F-S11 tests env isolation.** `test_core.py:32-40` strips ambient
    `AGENTS_*` at import, so the live-env F13 run cannot exercise the v2
    flags there; always run the acceptance list flags-unset. Conversely
    `test_web_answer`/`test_web_panel_static`/`test_providers` read the
    ambient env and previously had to be pinned; the dry-run tests use
    the split-only expectations.
12. **F-S12 schedules line anchors.** `sched_panel_static_shadow` is
    `schedules.json:97-105` and `sched_metrics_v2_shadow` `:107-115` (plan
    Step 4 `:80`/`:90` note lines match); the runbook text citing
    `schedules.json:73-82`/`:70-79` is stale (runbook edit in step I).

## 6. Verdict

**PASS for Step 3 readiness at current `main` `68692e3` (code identical to
HEAD `cebb631`)**, with five conditions the retirement PR must apply:
(1) F12 decision resolution (`msg_1798396526553cc98fa`) before applying the
**pending F12** edits; (2) resolve F-S8 (raise the v2 inbox budget or update
the 3 `test_core` tests); (3) re-anchor after Step 1a (#1727) merges;
(4) companion Step 4/5 updates (`track4_onweek.py`, `test_track4_onweek.py`,
`sched_track4_onweek_health`) so the 6h gate does not drift after the env
sha changes to `ddd7eb80...`; (5) de-duplicate the Step 2/Step 3 panel
edits. In the throwaway tree the full acceptance list is
`Ran 1761 tests / OK (skipped=34)` (baseline 1800/OK) and `test_deviation`
is `Ran 187 tests / OK`; the full suite has only the pre-existing
`test_tools_panel` failure.

## 7. Scope of this slice

Docs-only. No change to any `AGENTS_*_V2` flag, `copilot.env`,
`system/config/org.json`, `system/config/schedules.json`, `rewrite.freeze`,
SI row, `KNOWN_STALL_GAPS`, legacy module or the 2027-01-01 gate. Does not
duplicate Step 1a/1b/1c (in flight/landed) or F12/F13; the dry-run applied
provisional Option A only as rehearsal evidence.

Anchors in the block below were recorded at `68692e3` (code identical to
`cebb631`); the `prompts.py` import/decide anchors are re-anchored to HEAD
`53726a1` (formerly `:3720`/`:3768`). The `runner.py` call anchors are
re-anchored to HEAD `fbc6d46` (at `dcf16ef`: `:588,4199,7408,7968,8087,8380,8534,8638,8648,8705,8903,8916`;
at `68692e3`: `:4078,:7287,:7847,:7966,:8259,:8413,:8517,:8527,:8584,:8782,:8795`);
the `cli.py` metrics-snapshot anchor is re-anchored to HEAD `dcf16ef` (formerly
`:9378`). The `track4_onweek.py` / `test_track4_onweek.py` anchors are
re-anchored to HEAD `b4a74b2` (docs-only slice `msg_1798489339144e7025b`;
post-#1794/#1796; at `68692e3`: `:61,:80,:81,:165,:166,:511,:734,:753,:849`
and test `:362,:716`). The `scheduler.py` / `test_scheduler_jobs.py` anchors
are re-anchored to HEAD `aa964a4` (docs-only slice `msg_17984921534113569f4`;
post-#1797; at `68692e3`: import `:23`, `JOB_TIMEOUTS` `:433-435`, dispatch
`:452-455`, test patch `:274`; at `b4a74b2`: scheduler was 984 lines, test
422 lines).

<!-- STEP3-ANCHORS-BEGIN -->
  system/agentsctl/guard_router.py:30: ENV_FLAG = "AGENTS_GUARD_ENGINE_V2"
  system/agentsctl/guard_router.py:95: shadow.record_router_fallback(
  system/agentsctl/guard_legacy.py:1828: def evaluate(event: dict, load_rules)
  system/hooks/guard-tool.py:132: agentsctl.guard_legacy
  system/hooks/guard-tool.py:152: from agentsctl import guard_legacy
  system/hooks/guard-tool.py:524: def evaluate(event: dict) -> dict | None:
  system/hooks/guard-tool.py:529: ROUTER_FLAG = "AGENTS_GUARD_ENGINE_V2"
  system/hooks/guard-tool.py:536: def _record_router_fallback(
  system/hooks/guard-tool.py:553: def _routed_evaluate(
  system/hooks/guard-tool.py:578: def main() -> None:
  system/hooks/guard-tool.py:593: except Exception:
  system/agentsctl/prompt_router.py:29: ENV_FLAG = "AGENTS_PROMPT_BUILDER_V2"
  system/agentsctl/prompt_router.py:107: def decide(
  system/agentsctl/prompt_router.py:139: shadow.record_router_fallback(
  system/agentsctl/prompts.py:1799: from . import prompt_builder_v2, prompt_router
  system/agentsctl/prompts.py:1848: prompt = prompt_router.decide(
  system/agentsctl/prompt_builder_v2.py:62: BLOCK_INBOX_MESSAGE: 24_576,
  system/agentsctl/runner.py:29: from . import runner_router
  system/agentsctl/runner.py:590: answer_plan = runner_router.answer_session_plan(
  system/agentsctl/runner.py:4308: event = runner_router.question_event(
  system/agentsctl/runner.py:7939: turn_execution = runner_router.select_turn_runner(
  system/agentsctl/runner.py:8506: if runner_router.fresh_after_missing_session(
  system/agentsctl/runner.py:8673: validation = runner_router.validate_result(
  system/agentsctl/runner.py:8978: classification = runner_router.classify_outcome(
  system/agentsctl/runner.py:9132: if runner_router.verify_gate(
  system/agentsctl/runner.py:9236: verify_status = runner_router.verify_outcome_status(
  system/agentsctl/runner.py:9246: reason = runner_router.verify_failure_reason(
  system/agentsctl/runner.py:9303: stop_cause = runner_router.classify_stop(
  system/agentsctl/runner.py:9505: state_plan = runner_router.claim_enqueue(
  system/agentsctl/runner.py:9519: retry_plan = runner_router.plan_retry(
  system/agentsctl/runner_router.py:30: from . import runner_stages_legacy as legacy
  system/agentsctl/runner_router.py:34: ENV_FLAG = "AGENTS_RUNNER_STAGES_V2"
  system/agentsctl/runner_router.py:97: def decide(
  system/agentsctl/runner_router.py:121: shadow.record_router_fallback(
  system/agentsctl/metrics_router.py:32: ENV_FLAG = "AGENTS_METRICS_V2"
  system/agentsctl/metrics_router.py:99: def decide(
  system/agentsctl/metrics_router.py:115: shadow.record_router_fallback(
  system/agentsctl/metrics_router.py:140: def snapshot(
  system/agentsctl/metrics_shadow.py:145: def build_record(
  system/agentsctl/metrics_shadow.py:235: def run(conn, org, settings, now=None) -> dict:
  system/agentsctl/metrics.py:273: def snapshot(
  system/agentsctl/panel_router.py:25: ENV_FLAG = "AGENTS_PANEL_STATIC_V2"
  system/agentsctl/panel_router.py:49: def flag_mode(
  system/agentsctl/panel_router.py:60: def uses_split_assets(
  system/agentsctl/panel_router.py:65: def legacy_reachable(
  system/agentsctl/panel_shadow.py:261: def build_record(
  system/agentsctl/panel_shadow.py:289: def run(conn, org, settings, now=None) -> dict:
  system/agentsctl/scheduler.py:24: from . import branch_hygiene, corpus_refresh, dead_settle, maintenance, metrics_shadow, panel_hygiene, panel_shadow, routing, track4_onweek, worktree_lifecycle
  system/agentsctl/scheduler.py:435: metrics_shadow.JOB_NAME: 840.0,
  system/agentsctl/scheduler.py:455: if job == panel_shadow.JOB_NAME:
  system/agentsctl/scheduler.py:457: if job == metrics_shadow.JOB_NAME:
  system/agentsctl/shadow.py:39: STAGE_ROUTER_FALLBACK = "router_fallback"
  system/agentsctl/shadow.py:51: STAGE_ROUTER_FALLBACK,
  system/agentsctl/shadow.py:118: def record_router_fallback(
  system/agentsctl/track4_onweek.py:99: FLAG_SPECS = (
  system/agentsctl/track4_onweek.py:121: EXPECTED_ENV_SHA256 = "044b4d58
  system/agentsctl/track4_onweek.py:122: POST_CLOSEOUT_ENV_SHA256 = "e998e9b1
  system/agentsctl/track4_onweek.py:361: STEP5_WINDOW_START = "2026-12-25T13:04:05Z"
  system/agentsctl/track4_onweek.py:362: ROUTER_FALLBACK_RELPATH
  system/agentsctl/track4_onweek.py:1373: def _check_router_fallback(
  system/agentsctl/track4_onweek.py:3404: fallback = _check_router_fallback(home, drift)
  system/agentsctl/track4_onweek.py:3424: "fallback": fallback,
  system/agentsctl/track4_onweek.py:3618: fallback = report["fallback"]
  system/config/schedules.json:97: "id": "sched_panel_static_shadow",
  system/config/schedules.json:107: "id": "sched_metrics_v2_shadow",
  system/config/schedules.json:177: "id": "sched_track4_onweek_health",
  system/config/schedules.json:187: "id": "sched_track4_retirement_verify",
  system/tests/test_router_fallback.py:67: class OnModeFallbackTests(
  system/tests/test_track4_onweek.py:836: def test_post_flip_router_fallback_row_is_drift_without_payload_text(
  system/tests/test_track4_onweek.py:1368: def test_shipped_schedules_and_loader(
  system/tests/test_core.py:2549: self.assertIn("turn 19 reply", prompt)
  system/tests/test_core.py:2645: self.assertIn("turn 19 reply", prompt)
  system/tests/test_core.py:8962: self.assertIn("turn 19 reply", prompt)
  system/tests/test_providers.py:328: self.assertIn("function initProviders(", html)
  system/tests/test_metrics_v2.py:268: class MetricsRouterTests(
  system/tests/test_metrics_v2.py:355: class MetricsShadowTests(
  system/tests/test_runner_stages_v2.py:416: class RunnerRouterTests(
  system/tests/test_guard_engine_v2.py:373: class RouterFlagTests(
  system/tests/test_web_answer.py:667: AGENTS_PANEL_STATIC_V2": "off"
  system/tests/test_web_auth_loopback.py:135: panel_router.ENV_FLAG
  system/tests/test_scheduler_jobs.py:545: scheduler.metrics_shadow
  system/tests/test_project_report.py:296: def test_report_snapshot_is_legacy_when_flag_off_or_unset(
  system/tests/test_panel_split.py:157: self.assertEqual(panel_router.flag_mode({}), panel_router.MODE_OFF)
  system/agentsctl/cli.py:9700: data = metrics_router.snapshot(
  system/agentsctl/web.py:1421: payload = metrics_router.snapshot(
  system/agentsctl/project_report.py:253: snapshot = metrics_router.snapshot(
  docs/behaviour-contract.md:918: AGENTS_PANEL_STATIC_V2
  README.md:295: guard_router.py
  docs/cli-ref.md:17: guard_router.py
<!-- STEP3-ANCHORS-END -->
