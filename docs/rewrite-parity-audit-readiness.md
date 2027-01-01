# Track 4 retirement-readiness parity audit (pre-retirement pass)

Status: read-only parity-audit readiness slice for the Track 4 retirement gate,
owner `reviewer`, 2026-12-25 at `origin/main` `eb6b0ae` (audited source and runtime
evidence observed 2026-12-25T15:15Z-16:17Z). This document changes no flag,
`copilot.env`, `system/config/org.json`, `system/config/schedules.json`,
`rewrite.freeze`, SI row or old module, and does not edit
`docs/rewrite-retirement-audit.md` or `docs/rewrite-si-loop-readiness-audit.md`.
Updated 2026-12-26 for the operator CLI-bin edit (`AGENTS_COPILOT_BIN`
1.0.120 -> 1.0.129 at 2026-12-26T02:46:54Z): `copilot.env` sha256 became
`044b4d58...` (post-close-out base `e998e9b1...`; post-retirement base
`ddd7eb80...` after the retirement PR removes the five v2 flags), superseding
the `33e053a5...` / `eee587d0...` 1.0.120-base pair observed at this pass; no
flag or clock start changed (`docs/rewrite-retirement-audit.md` sec 5).
Updated 2026-12-27 for the panel doc/contract drift fix (docs-only
pre-retirement slice msg_1798365866735acbf89; sec 3.5 and sec 6 risk 5):
`panel_router.py` docstring and `docs/behaviour-contract.md` sec 13 asset list
and metrics-route citations refreshed; no flag, config, clock start or runtime
state changed.
Updated 2026-12-27 for the on-week Step 3 re-verification (docs-only slice
`msg_1798369564274347d2a`; sec 3.1, 3.2, sec 5 Step 3 and sec 6 risk 9): at
head `bd7f272` with all five v2 flags `on`, guard differential `compared=55133
differences=0`, prompt replay `compared=2202 identical=2202 differences=0`,
and `./agentsctl corpus verify` exit 0 on manifest
`f28dbb82910f9d3b0fb2df49b0e5ba8e8532a0d770a7d65cf3ad70987eb23972` (fresh,
data through 2026-12-26T10:33:33.963Z); no code, flag, config or runtime
state changed.
Updated 2026-12-27 for the mid-week Step 5 fallback and Step 4 live
re-verification (pre-retirement slice `msg_1798373312703e0e878`; sec 4a): at
head `76cf4b7` with all five v2 flags `on`, 0 `router_fallback` rows since
the flip (file absent), 0 post-flip supervisor tracebacks, the four live web
probes pass, partial-window canaries all `flag=on`/`matched=true` with 0
errors, and new `test_router_fallback.py` pins all four routers' fallback
signal; no flag, config or runtime state changed.
Updated 2026-12-27 for the Step 5 gate automation (pre-retirement slice
`msg_1798375035467264eec`; sec 4a addendum, sec 5 Step 5/Step 7 and sec 6
risk 1): `system/agentsctl/track4_onweek.py` now enforces Step 5 in the 6h
`sched_track4_onweek_health` job and the 2027-01-01T13:15Z
`sched_track4_retirement_verify` gate via `fallback` / `supervisor` report
fields and drift tokens `router_fallback:<N>`, `router_fallback_undated`,
`supervisor_traceback:<N>` and `supervisor_log_missing`; a read-only run with
this slice at base `origin/main` `3b33886` shows `router_fallback` absent
(0 rows), 0 post-flip supervisor tracebacks and drift unchanged
(`canary_coverage_low:metrics_v2` rounding only); no flag, config or runtime
state changed.
Updated 2026-12-27 for the Step 2 baseline refresh (pre-retirement slice
`msg_1798375980943eb918b`; sec 4a addendum, sec 5 Step 2, sec 7): the on-path
suite list now includes `test_router_fallback` and `test_project_report` and
the current-head baseline is 464 tests, 0 failures, 0 skips in both the unset
and the live flag env; no flag, config or runtime state changed.
Updated 2026-12-28 for the parity-rehearsal stale-anchor and baseline refresh
(docs-only; sec 5 Step 2/5 and sec 6 risk 1): the Step 2 baseline is 480 tests
at `68692e3` (`test_static_index` 280, `test_track4_onweek` 31) and the guard
fallback exception check cites `guard-tool.py:572-575` (was `:2409-2413`,
pre-Step-1b); no flag, config or runtime state changed.
Updated 2026-12-28 for the Step 5 post-retirement env doc traces
(pre-retirement docs-only slice; contract sec 6/13/14, readiness sha and
post-retirement status, retirement audit sec 4-6.3): the retirement PR
removes the five v2 flags from `copilot.env` (post-retirement sha256
`ddd7eb80...`, superseding the post-closeout `e998e9b1...`), sets
`sched_track4_onweek_health` `enabled: false` after the 2027-01-01T13:15Z
gate and keeps `sched_track4_retirement_verify` as the 2027-01-01 historical
record; no code, flag, config or runtime state changed.
Updated 2026-12-28 for the pre-Step-1b guard anchor refresh (docs-only slice
`msg_1798484306366a8b32e`; sec 1, sec 3.1, sec 3.6, sec 5 Step 5 and sec 6
risk 1): the `guard-tool.py` (598-line Step 1b adapter), `guard_rules.py`,
`guard_router.py` and `guard_legacy.py` path:line anchors were verified at
`origin/main` `b920f8a` (`guard-tool.py:553-575` `_routed_evaluate`,
`:578-594` `main`, `:400-429` `_write_pending`, `:451-521` `_consume_approval`;
`guard_rules.py:2869-2937` `evaluate`, `:2759-2802` `approval_decision`;
`guard_router.py:76-122` `decide`; `guard_legacy.py:1828` `evaluate`); dated
historical rehearsal anchors stay labelled with their base commits; no code,
flag, config, `rewrite.freeze`, SI row or runtime state changed.
Updated 2026-12-28 for the post-#1794/#1796 onweek/test anchor refresh
(docs-only slice `msg_1798489339144e7025b`; sec 1 and sec 5): the
`track4_onweek.py`/`scheduler.py` anchors were verified at `origin/main`
`b4a74b2` (`track4_onweek.py:811-863`, was `:799-851` at `b920f8a`;
`_check_expansion` `:747-839`, `verify` `:842-895`; env helpers
`:86-88,253-259,316-418`/`:332-418`; scheduler dispatch `:452-455`,
`:460-461`, was `:506-509`, `:514-515`); post-#1797 (`aa964a4`; slice
`msg_17984921534113569f4`) scheduler dispatch is `:453-456`/`:461-462`;
dated anchors keep base labels; no code, flag, config or state changed.
Updated 2026-12-30 for the post-#1854/#1855 `track4_onweek.py`/`schedules.json`
anchor refresh (docs-only slice; pre-gate docs anchor refresh at `origin/main`
`9e28a05`, post-#1856/#1857): the `system/agentsctl/track4_onweek.py` and
`system/config/schedules.json` anchors were re-derived by symbol; the ranges
below supersede those historical values. No code, flag, config,
`rewrite.freeze`, SI row or runtime state changed. Updated 2026-12-31 pre-gate
at `origin/main` `d7c5095` (docs-only; no flag, config, `rewrite.freeze`, SI
row or gate changed): gate-facing `track4_onweek.py` anchors re-derived by
symbol after #1922-#1929; superseded by the 2027-01-01 pre-gate refresh below.
Updated 2027-01-01 pre-gate at `origin/main` `614102c`, merged `b8704df`
(docs-only, task msg_179878100312801315c; no flag, `copilot.env`, config,
`rewrite.freeze`, SI row, gate or code changed): Step 4 script and anchors
re-derived by symbol at the merged head. `system/agentsctl/track4_onweek.py`: `EXPECTED_ENV_SHA256`/
`EXPECTED_ENV_SHA256_BY_MODE` `:121-128`, `KNOWN_STALL_GAPS` `:223-244`,
`PANEL_STATIC_V2_WAIVED_TS` `:275-284`, `KNOWN_CANARY_FALSE_POSITIVES`
`:285-323`, `GATE_DAY_659_COVERAGE_WAIVER` `:343-352`, `_check_env` `:597-649`,
`_check_canary` `:667-765`, `_canary_coverage` `:816-931`,
`_validate_coverage_waiver_record` `:934-964`, `_data_coverage_waiver`
`:1022-1166`, `_apply_coverage_waiver` `:1197-1295`, `_check_expansion`
`:1653-1842`, `_check_g7_state_hygiene` `:2607-2754`, `_lift_gates`
`:3049-3356`, `verify` `:3359-3444`; `system/config/schedules.json`:
`sched_expansion_week_verify` `:161-175`, `sched_track4_onweek_health`
`:176-185`, `sched_track4_retirement_verify` `:186-198`,
`sched_track4_retirement_reaudit` `:199-213`, `sched_track4_g5_reaudit`
`:214-228`, `sched_self_improvement` `:270-281`; `schedule_store.load_schedules`
`:150-169`. The Step 4 script now mirrors `track4_onweek.py` (scaled
`min_rows`, duplicate-ts fail-closed, exact-signature metrics and panel
waivers, and the recorded 659-row fail-closed coverage waiver) and cross-checks
`./agentsctl track4 onweek --json`.

Contract: `docs/behaviour-contract.md` sec 3 (guard rules/hooks), sec 5
(prompt builder and runner stages), sec 6 (schedules), sec 13 (panel/metrics)
and sec 14 (expansion profile). Gate inputs:
`docs/rewrite-retirement-audit.md` sec 1-4,
`docs/rewrite-si-loop-readiness-audit.md` sec 1,
`docs/rewrite-module-map.md`, `docs/rewrite-switch-runbook.md` sec 5-6.

Summary: all five Track 4 v2 flags were live `on` at this audit
(`copilot.env` lines 37-41, mode 600, sha256 `044b4d58...` on the 1.0.129 base;
`33e053a5...` was observed at this pass before the 2026-12-26T02:46:54Z
operator CLI-bin edit; `AGENTS_EXPANSION_PROFILE` at `copilot.env` lines 43), and
are retired by the retirement PR (post-retirement sha256 `ddd7eb80...`). Each
flag's on-path routes to its v2 implementation and has an explicit verdict below:
guard PASS, prompt PASS, runner PASS, metrics PASS on the routed surfaces,
panel static PASS; every verdict carries a named retirement risk that the
retirement PR must handle before deleting an old file. The seven-day clock
started at observed live starts 2026-12-25T13:04:05Z (supervisor) and
13:04:03Z (web), so earliest eligibility is 2027-01-01T13:04:05Z (panel
2027-01-01T13:04:03Z); a later deploy restart at 14:10:41Z
(`runtime/logs/supervisor.log` lines 307056, build `00afdb0`) kept the flags on.
Post-flip live proof at this pass: metrics canary 13/13 `flag=on` `matched=true`
and panel canary 13/13 `flag=on` `matched=true`, 0 errors; the three shadow
logs stopped at 13:03:34Z / 12:47:38Z / 13:03:55Z. The merged on-week gate job
(`system/agentsctl/track4_onweek.py`, `./agentsctl track4 onweek --json`,
`docs/rewrite-retirement-audit.md` sec 4) reports `ok=false eligible=false
drift=[]` before eligibility with all five flags on, 13/13 canary rows per
stage and expansion pending; it accepts the 1.0.129-base expansion sha
`044b4d58...` and, post-retirement, the post-closeout sha `ddd7eb80...` (the
pre-retirement post-closeout `e998e9b1...` is superseded when the retirement
PR removes the five v2 flags), so the 2026-12-31T03:30Z close-out env edit no
longer conflicts with it (sec 6 risk 7, reconciled 2026-12-26). Regression evidence at `eb6b0ae`: 397 targeted tests OK with the
flag env unset and the prompt corpus path set (362 v2/panel/guard/legacy-shell
tests plus 35 new on-week gate and freeze tests), guard corpus differential
45,230 compared / 0 differences, prompt differential replay 2,009/2,009
identical / 0 differences. On-week Step 3 re-verification at head `bd7f272`
(2026-12-27, all five v2 flags `on`; `msg_1798369564274347d2a`): guard
`compared=55133 differences=0`, prompt replay `compared=2202 identical=2202
differences=0` (0 skipped; 61 corpus records without a replay baseline),
`./agentsctl corpus verify` exit 0 on the fresh corpus manifest `f28dbb82...`
(data through 2026-12-26T10:33:33.963Z) with harness gate pass; these
supersede the pre-flip counts above and close the sec 6 risk 9 point-in-time
gap. Section 5 is the repeatable 2027-01-01 re-run procedure with
machine-checkable pass/fail thresholds.

Contract line-number drift: `docs/behaviour-contract.md` still cites older
builds at several points (for example `guard_rules.py:382` is now
`guard_rules.py:389`, `prompts.py:943` is `prompts.py:952`, the panel routes
`web.py:745-750` are `web.py:1095-1100`, and `metrics_router.snapshot` at
`web.py:1014` is now `web.py:1421`). The sec 2/4/5 prompt citations and sec 13
panel/metrics citations were refreshed 2026-12-28 after the #1726/#1727
splits (`prompts.build_prompt` at `prompts.py:952`, shared block
helpers/constants in `prompt_blocks.py`, `render_prometheus` at
`metrics_shared.py:2528`; the panel metrics route citations were refreshed
2026-12-27: `web.py:1095-1100` routes, `metrics_router.snapshot` at
`web.py:1421`, previously stale `web.py:886`) and the panel doc/contract drift
in sec 3.5 is fixed. The runner.py/cli.py line anchors below were refreshed
2026-12-28 at `dcf16ef`, and the guard-tool.py/guard_rules.py/guard_router.py
anchors in sec 1, sec 3.1, sec 3.6 and sec 6 risk 1 were verified 2026-12-28 at
`b920f8a`; all other path:line evidence below is at `eb6b0ae`; the retirement
PR should refresh the remaining contract traces in the same change that
deletes old code.

## 1. Verdict summary

| Flag | On-path route | Parity verdict | Named retirement risk |
|---|---|---|---|
| `AGENTS_GUARD_ENGINE_V2` | `org.json:60-67` hook -> `guard-tool.py:553-575` -> `guard_router.py:76-122` -> `guard_rules.py:2869` | **PASS** (22 tests OK; corpus 45,230/0; pre-flip soak 9,327/9,326 matched + 1 waived) | `guard-tool.py` must stay as the hook host for approval/pending side effects (`:400-429`, `:451-521`, `:578-594`); legacy `evaluate` (`:524-526`, delegating to `guard_legacy.py:1828`) and duplicate approval matching (`guard_rules.py:2759-2802`) remain; silent exception fallback `:572-575` |
| `AGENTS_PROMPT_BUILDER_V2` | `prompts.py:1799-1855` -> `prompt_router.py:107-158` -> `prompt_builder_v2.py:309-349` | **PASS** (10 tests OK; corpus replay byte-identical; pre-flip soak 252/252) | `prompts.py` (1,980 lines) still builds all blocks and the full legacy prompt before the router returns; shared constants/helpers live in `prompt_blocks.py` (#1727, 2,117 lines) and `prompt_builder_v2.py:33` imports `CACHE_BREAKPOINT` from `prompt_blocks.py`; many live callers; silent fallback `prompt_router.py:139-147` |
| `AGENTS_RUNNER_STAGES_V2` | `runner.py:29` and 12 router call sites -> `runner_router.py:97-143` -> `runner_stages_v2.py` | **PASS** (10 tests OK; pre-flip soak 2,888/2,888) | `runner.py:7842-9802` orchestration and `context_budget.py`/`result_guard.py`/`stop_policy.py` remain live; `runner_stages_legacy.py` imported at `runner_router.py:30` and used as silent fallback `:118-130` |
| `AGENTS_METRICS_V2` | `cli.py:9682-9706`, `web.py:1464-1469`, `project_report.py:252-253` -> `metrics_router.py:99-154` -> `metrics_v2.py:65` | **PASS on routed surfaces** (16 tests OK; canary 13/13 `flag=on` matched, 0 errors) | `metrics_v2.py:22-62` imports ~40 helpers from `metrics_shared.py` (split landed in #1726; `metrics.py` is 3,216 lines; project_report routed through the router pre-retirement); many live callers; silent fallback `metrics_router.py:114-121` |
| `AGENTS_PANEL_STATIC_V2` | `web.py:1045-1061` -> `panel_router.py:60-102` serving `static/panel/` | **PASS** (22 panel tests OK; canary 13/13 `flag=on` matched; live `/` serves split assets, `/static/index.html` 404) | `web.py:43` reads `static/index.html` at import; `panel_shadow.py:267,278`, `panel_drift.py:29,98-101`, `selfcheck.py:273-288`, `test_panel_split.py:66` and `test_static_index.py:23` still depend on the legacy file (router docstring `:13` and contract sec 13 asset list/metrics-route drift fixed 2026-12-27) |
| `AGENTS_EXPANSION_PROFILE` (trial, not a router) | read sites in sec 3.6 | **PASS as trial; window open, after row pending** (10 tests OK clean env; 379 expansion rows in window) | `sched_expansion_week_verify` (2026-12-31T03:30Z) must remove only its own env line and keep the five v2 flags `on`, otherwise the seven-day clock resets; removing the line changes `copilot.env` sha256 from `044b4d58...` to `e998e9b1...` (post-closeout, pre-retirement), and the retirement PR removing the five v2 flags yields post-retirement `ddd7eb80...`; `track4_onweek.py:121-128,275-323,597-649` accepts `044b4d58...` pre-close-out and `ddd7eb80...` post-retirement (`e998e9b1...` at the gate before the retirement PR) |
| On-week gate (support; not a flag) | `track4_onweek.py:3049-3356`; `cli.py:10105-10129`; `scheduler.py:463-464`; schedules `:176-198` | **runs clean pre-eligibility** (`ok=false`, `drift=[]`, flags on, canary 13/13 per stage, expansion pending) | Expected `copilot.env` sha pair at `track4_onweek.py:121-128` in the post-retirement state is the 1.0.129 base `044b4d58...` / `ddd7eb80...` (`e998e9b1...` was the post-closeout value before the retirement PR removes the five v2 flags; reconciled with the expansion close-out; supersedes the 1.0.120 base at this pass); canary coverage/gap thresholds are enforced by #1640 |

## 2. Method and limits

Read-only audit of the live `on` path at `eb6b0ae`: routing code inspection
against contract sec 3/5/6/13/14, targeted regression suites and corpus
differentials executed from the org checkout, and analysis of the live runtime
files under `runtime/usage/shadow/`, `runtime/logs/supervisor.log`,
`runtime/process.json` and `runtime/web.json`. This pass changed no code,
config, schedule, flag, freeze state or runtime DB. Sandbox limits inherited
from `docs/rewrite-retirement-audit.md:48-51`: host `/proc/<pid>/environ` and
the systemd user bus are not readable, `./agentsctl restart status` exits 3
`unknown_due_to_sandbox`, and live-env proof is the restart log/process records
plus the `flag=on` canary rows. The 397-test clean-env result and the corpus
differentials below are reproducible commands recorded in sec 5.

## 3. Per-flag on-path audit and legacy remnants

### 3.1 `AGENTS_GUARD_ENGINE_V2` (guard rules and hooks, contract sec 3)

On path: `system/config/org.json:60-67` wires `tool.pre` to
`python3 system/hooks/guard-tool.py`. `guard-tool.py:553-575`
(`_routed_evaluate`) reads `AGENTS_GUARD_ENGINE_V2`, sees `on`
(`ROUTER_FLAG` at `:529`, `ROUTER_MODES` at `:530-532`), imports
`agentsctl.guard_router` (`:569`) and calls `guard_router.decide` (`:571`).
`guard_router.decide` (`system/agentsctl/guard_router.py:76-122`) calls
`guard_rules.evaluate` (`system/agentsctl/guard_rules.py:2869`) with rules
built by `rules_from_config` (`:403-494`)/`_load_rules` (`:496-502`) and the
expansion profile (`:389-400`). The v2 engine covers the sec 3 rule list in
`RULES` (`:2640-2717`), `PRE_BASH_RULES` (`:2584-2617`) and `POST_BASH_READ_RULES`
(`:2619-2638`), with read routing (`guard_routed`) and the pure one-shot approval
matcher `approval_decision` (`:2759-2802`). The engine is side-effect free by
contract (`evaluate` at `:2869-2937`).

What remains live in the old file (retirement PR must keep or split):

- `system/hooks/guard-tool.py` is still the hook entrypoint and owns the host
  side effects: `main` (`:578-594`) loads the effective rules (`:586`),
  consumes a one-shot approval token (`:587`, `_consume_approval` at
  `:451-521`) and writes pending approvals (`:591`, `_write_pending` at
  `:400-429`).
- The old `evaluate` (`:524-526`, delegating to `guard_legacy.evaluate` at
  `system/agentsctl/guard_legacy.py:1828`), `_apply_expansion_profile`
  (`:175-186`) and `_load_rules` (`:188-274`) remain compiled in
  `guard-tool.py`; `evaluate` is the `off`/`shadow` path and the silent
  exception fallback at `:572-575`.
- Approval token matching is duplicated between `guard-tool._consume_approval`
  (`:451-521`) and `guard_rules.approval_decision` (`:2759-2802`).

Parity evidence: `test_guard_engine_v2.py` 22 tests OK, `test_guard_approval.py`,
`test_guard_rules.py` (included in the 20-test run) and the guard corpus
differential `compared=45230 differences=0` on the refreshed manifest at
`runtime/corpus`; pre-flip host-day soak 9,327 rows / 9,326 matched / 1 waived
(`docs/rewrite-retirement-audit.md:61`). On-week re-verification at head
`bd7f272` (2026-12-27, all five v2 flags `on`, on-week corpus manifest
`f28dbb82910f9d3b0fb2df49b0e5ba8e8532a0d770a7d65cf3ad70987eb23972`, window
2026-12-19T10:33:33.963Z..2026-12-26T10:33:33.963Z, 55,133 guard records):
`AGENTS_GUARD_CORPUS=/home/user/projects/agents/runtime/corpus/guard.jsonl
python3 -m unittest system.tests.test_guard_differential` ran 5 tests OK and
printed `guard differential: compared=55133 differences=0` (supersedes the
pre-flip 45,230 on manifest `fa4d7d63...`; count matches the manifest and is
> 0, not skipped). Shadow log
`runtime/usage/shadow/guard_engine_v2.jsonl` stopped at 13:03:34Z.

Retirement PR split: keep `guard-tool.py` as a thin stdin/stdout hook adapter
over `guard_rules.evaluate` plus the approval-token consume and pending-write
side effects; delete the legacy `evaluate`, duplicated rule tables and
duplicate approval matcher from it, or move the host glue to a named module;
remove `AGENTS_GUARD_ENGINE_V2` and its shadow stage only after the on-week is
green. Do not delete `guard-tool.py` from `org.json:60-67` wholesale.

### 3.2 `AGENTS_PROMPT_BUILDER_V2` (prompt composition, contract sec 5)

On path: `prompts.build_prompt` (`system/agentsctl/prompts.py:952`) still
computes the static prefix and every block string, constructs the legacy prompt
(`prompts.py:1019-1796`), then passes a `PromptBlocks` callable
(`:1799-1846`) and the legacy string to `prompt_router.decide` (`:1848-1855`).
`prompt_router.decide` (`system/agentsctl/prompt_router.py:107-158`) returns
`prompt_builder_v2.compose(...).text` when the flag is `on`
(`prompt_builder_v2.py:309-349`); block order and budgets are explicit
(`prompt_builder_v2.py:35-67`, `:138-349`).

What remains live in the old file (retirement PR must split):

- The legacy block assembly still lives in `prompts.py`: static run context,
  volatile run, inbox, memory, output path and the legacy template are built
  inside `prompts.build_prompt` before the router returns; the on path
  therefore executes the full legacy builder and discards the legacy string
  after the router call (`prompts.py:952-1855`). Shared block constants and
  rendering helpers (`CACHE_BREAKPOINT`, `OUTPUT_PATH_FINISH_NOTE`,
  `split_cache_breakpoint`, memory/skill/repo-map helpers) moved to
  `system/agentsctl/prompt_blocks.py` in #1727 (2,112 lines) and are
  re-exported by `prompts.py` for the legacy composer.
- `prompt_builder_v2.py:33` and `prompt_router.py:27` import `CACHE_BREAKPOINT`
  from `prompt_blocks.py`.
- Other live importers of `prompts.py`/`prompt_blocks.py`: `runner.py:33-34`
  plus `prompt_blocks` helpers at `runner.py:5963-5966`, `:6516-6539`,
  `:7210-7213`, `:7421-7444` and `build_prompt` call at `:8224`;
  `project_report.py:19,127`; `eval_suite.py:50,783-835,903`;
  `prompt_differential.py:28`; `selfcheck.py:1001-1022`.
- `prompt_router.py:139-147` silently falls back to the legacy string if v2
  composition raises.

Parity evidence: `test_prompt_builder_v2.py` 10 tests OK (compose order,
budgets, off/on router, shadow hashes, byte-identical off/on sample and corpus
test); prompt differential replay `compared=2009 identical=2009 differences=0`
(the recorded historical baseline comparison is reported separately by that
test; the replay comparison is the current-baseline-vs-v2 result); pre-flip
soak 252/252 matched. On-week re-verification at head `bd7f272` (2026-12-27,
all five v2 flags `on`, same on-week manifest `f28dbb82...`, prompt corpus
2,263 records / baseline 2,202 cases / 61 skipped records):
`AGENTS_PROMPT_CORPUS=/home/user/projects/agents/runtime/corpus/prompt.jsonl
python3 -m unittest system.tests.test_prompt_differential` ran 7 tests OK, 0
skipped, and printed baseline cases=2202 skipped=61
sha256=`6efdef37...`; replay `compared=2202 identical=2202 differences=0`
(supersedes the pre-flip 2,009 replay on manifest `fa4d7d63...`); recorded
historical comparison 2,186 compared / 2,186 classified differences,
unclassified=0. Shadow log `runtime/usage/shadow/prompt_builder_v2.jsonl`
stopped at 12:47:38Z.

Retirement PR split: #1727 already moved the shared constants and helpers
(`CACHE_BREAKPOINT`, budgets, skill/memory/repo-map rendering helpers) from
`prompts.py` into `prompt_blocks.py` and re-pointed the `runner.py`,
`project_report.py`, `eval_suite.py`, `prompt_differential.py` and
`selfcheck.py` imports; the retirement PR removes the legacy inline block
assembly and string composition (`prompts.py:1019-1796`), keeps
`prompts.build_prompt` only as a compatibility shim if any caller remains,
then removes `AGENTS_PROMPT_BUILDER_V2`, the legacy builder and the silent
fallback. `prompt_builder_v2.py` and `prompt_blocks.py` stay.

### 3.3 `AGENTS_RUNNER_STAGES_V2` (runner stages, contract sec 5)

On path: `runner.py:29` imports `runner_router`; the six named stage decisions
are routed at 12 call sites: `question_event` `runner.py:4308` and
`answer_session_plan` `:590`; `select_turn_runner` `:7939` and
`fresh_after_missing_session` `:8506`; `validate_result` `:8673`;
`classify_outcome` `:8978` and `classify_stop` `:9303`; `verify_gate` `:9132`,
`verify_outcome_status` `:9236` and `verify_failure_reason` `:9246`;
`claim_enqueue` `:9505` and `plan_retry` `:9519`. With the flag `on`,
`runner_router.decide` (`system/agentsctl/runner_router.py:97-143`) calls the
pure stages in `runner_stages_v2.py` (module docstring `:1-19`).

What remains live in the old files (retirement PR must keep or split):

- `runner.py` (10,306 lines) is still the orchestration layer (claim, provider,
  tool loop, budget/spill, settle) and is not a deletion target as a whole;
  only the six decisions moved.
- `system/agentsctl/runner_stages_legacy.py` (301 lines) is imported at
  `runner_router.py:30` and is called on the `off`/`shadow` path and as the
  silent exception fallback at `runner_router.py:118-130`.
- Sibling modules with no replacement flag stay live: `context_budget.py`
  (2,207 lines), `result_guard.py` (663) and `stop_policy.py` (418); see
  `docs/rewrite-retirement-audit.md:90-92`.
- `runner.py` also consumes `prompts_store`/`build_prompt` (`:33-34`, `:7757`),
  `metrics` helpers (`:9362-9368`, `:10123`) and records the expansion profile
  (`:9607`).

Parity evidence: `test_runner_stages_v2.py` 10 tests OK (one class per stage
plus router); pre-flip soak 2,888/2,888 matched, 0 errors; shadow log
`runtime/usage/shadow/runner_stages_v2.jsonl` stopped at 13:03:55Z.

Retirement PR: delete `runner_stages_legacy.py` with the flag and fallback;
keep `runner.py` and the three sibling modules; if `runner.py` is later split
into stage modules that is a separate refactor, not part of this flag's
retirement.

### 3.4 `AGENTS_METRICS_V2` (CLI/metrics, contract sec 13)

On path: `cli.py:9682-9706` (`cmd_metrics`) and `web.py:1464-1469` (`_metrics`,
serving `/api/metrics` at `:1095-1097` and `/metrics` at `:1098-1100`) call
`metrics_router.snapshot` (`system/agentsctl/metrics_router.py:140-154`). With
the flag `on`, `decide` (`:99-137`) returns `metrics_v2.snapshot`
(`system/agentsctl/metrics_v2.py:65`), which installs temporary SQL views via
`metrics_views.install` (`metrics_views.py:116-122`) and reads them. The
Prometheus output renders through `metrics_shared.render_prometheus`
(`metrics_shared.py:2528-2676`; re-exported by `metrics.py:128` for existing
imports, called at `web.py:1100` and `cli.py:9722`). `project_report.py:252-253`
(`build_brief`, called by `cmd_report`) also routes through
`metrics_router.snapshot`: `./agentsctl report --project <slug>` returns v2
with the flag `on`, legacy unchanged with the flag `off` or `shadow` (normal
shadow record written), and the legacy answer on an on-mode v2 exception.

What remains live in the old file (retirement PR must keep or split):

- `metrics_v2.py:22-62` imports about 40 helpers and constants from
  `metrics_shared.py`; `metrics.py` re-exports the shared helpers for existing
  imports (`metrics.py:19-21`). The #1726 helper/rendering split already landed;
  the remaining retirement-PR item is to delete the legacy `metrics.snapshot`
  (`metrics.py:273-1106`), the flag/fallback and the dual-compute canary.
- Live importers of `metrics_shared.py` symbols: `runner.py:27` and uses at
  `:9362-9368`, `:10123-10124`; `hooks.py:845,889`;
  `corpus.py:29`; `low_power.py:163`; `task_budget.py:68`; `web.py:1100,1420`;
  `cli.py:9722`; `system/hooks/run-start.py:103`; `project_report.py:19,252`.
- `metrics_router.py:114-121` silently falls back to `metrics.snapshot` if v2
  raises; the legacy `snapshot` is at `metrics.py:273-1106`.

Parity evidence: `test_metrics_v2.py` 16 tests OK with flag env unset; live
canary `runtime/usage/shadow/metrics_v2.jsonl` post-flip 13/13 `flag=on`
`matched=true`, `changed_blocks=[]`, 0 errors (first 13:15:25Z, last
16:15:33Z); pre-flip verdict 99/99, 97/97 in-window slots. The canary
(`metrics_shadow.py:145-232`) continues to dual-compute legacy vs v2 every 15m
during the on-week, so it remains a live differential through the gate.

Retirement PR: the shared helpers/constants and rendering functions moved to
`metrics_shared.py` in #1726 and the importers were re-pointed (above); the
retirement PR then deletes the legacy `snapshot` (`metrics.py:273-1106`), the
flag/fallback (`metrics_router.py:114-121`) and the canary
(`project_report.py` is already routed through `metrics_router`).

### 3.5 `AGENTS_PANEL_STATIC_V2` (panel UI, contract sec 13)

On path: `web.py:1045-1061` checks `panel_router.uses_split_assets()`
(`panel_router.py:60-62`); with `on`, `/` and `/index.html` serve
`panel_router.shell_html` (split `static/panel/index.html` plus the build
stamp) and `/static/panel/<name>` serves the whitelisted assets
(`panel_router.py:32-43`: `panel.css`, `panel-core.js`, `panel-dock.js`,
`panel-queue.js`, `panel-history.js`, `panel-views.js`,
`panel-send-project.js`, `panel-notes-mobile.js`), unknown names 404. Live
probe at 15:43Z: the root page references all eight `/static/panel/` assets,
`/static/panel/panel.css` returns 200, and `/static/index.html` returns 404.

What remains live/off-path in the old file (retirement PR must keep or split):

- `web.py:42-43` reads `static/index.html` at module import unconditionally
  (`INDEX_HTML = ...read_text()`); deleting the legacy file without changing
  this line breaks web startup even with the flag `on`.
- The legacy off/rollback branch (`web.py:1062-1076`) uses `index_html`
  (`web.py:448-458`) and serves `/static/index.html`; both are unreachable
  with the flag `on` except through the flag's off branch.
- The 15m canary still reads the legacy file every run:
  `panel_shadow.py:267` (`web.index_html`), `:278` (raw `static/index.html`)
  and models the `/static/index.html` legacy route (`:135-137`); its post-flip
  rows are `flag=on` because the scheduler process env is `on`.
- `panel_drift.py:29,98-101` compares the on-disk
  `static/index.html` with `origin/main:system/agentsctl/static/index.html`,
  and `selfcheck.py:273-288` fails the `panel_origin` health check on drift
  (health at 15:43Z reported the legacy file in sync with `origin/main`
  `a9dabe3`; remote main advanced to `eb6b0ae` later); both must change when
  the legacy file is deleted.
- Tests that read the legacy file directly: `test_panel_split.py:66-70`
  (legacy shell present) and `test_static_index.py:23` (10,243-line shell
  suite, 252 tests at this pass); `test_web_panel_static.py:79-105` covers the
  off path and `:132-143`, `:153-160` assert the on-mode 404 for the legacy
  index.
- Doc drift found at `eb6b0ae`, fixed 2026-12-27 (docs-only pre-retirement
  slice msg_1798365866735acbf89, no behavior change): `panel_router.py:13-16`
  said `/static/index.html` "remains the legacy raw-asset staleness probe"
  but `web.py:1062-1076` is inside the off branch and
  `test_web_panel_static.py:132-143` asserts 404 when `on` — the docstring now
  states the route is served only in the off/rollback branch and 404 with the
  flag `on` (live since 2026-12-25T13:04:03Z) while legacy shadow/drift
  tooling still reads the file on disk; the split asset list is at
  `docs/behaviour-contract.md:927-929`; `docs/behaviour-contract.md` cited
  `web.py:886` while the routes are `web.py:1095-1100` and
  `metrics_router.snapshot` is `web.py:1421`; the stale `web.py:605-623` panel
  routing citation is now `web.py:1045-1076`. Retirement-PR work remaining here
  is the risk 4 code/file moves and the risk 6 `schedules.json` canary notes.

Parity evidence: `test_panel_split.py` 8 tests OK, `test_web_panel_static.py`
7 tests OK, `test_panel_shadow.py` 7 tests OK, `test_panel_drift.py` included
OK, `test_static_index.py` 252 tests OK; pre-flip verdict 112/112 and host-day
96/96; live canary `runtime/usage/shadow/panel_static_v2.jsonl` post-flip
13/13 `flag=on` `matched=true`, `differences=[]`, 0 errors (first 13:16:25Z,
last 16:16:26Z, build stamp `00afdb0`).

Retirement PR: remove `web.py:42-43` and `index_html`, drop the off branch,
update or retire `panel_shadow.py`, `panel_drift.py` and the `panel_origin`
selfcheck, update `test_panel_split.py`, `test_web_panel_static.py` and port
`test_static_index.py` to the split source; delete `static/index.html` only
after those move together. (The `panel_router.py` docstring and
`docs/behaviour-contract.md` sec 13 asset list and line citations were fixed
2026-12-27, so this PR carries only the code/file moves.)

### 3.6 `AGENTS_EXPANSION_PROFILE` (trial flag, contract sec 14) and schedules (sec 6)

Expansion profile: `copilot.env` line 43 sets
`AGENTS_EXPANSION_PROFILE=track3-expansion-2026-12`; the flag and profile name
are defined in `expansion_profile.py:31-35` and the raised caps in `:97-152`.
Read sites match contract sec 14: `prompt_blocks.py:69,94`;
`context_budget.py:948,969`; `guard-tool.py:175-185,188-274`;
`guard_rules.py:389-400,403-494,496-502`; merge-intent tag `cli.py:6520-6545`; run
instrumentation `runner.py:10126`. It replaces no old module and is not a
retirement router (`docs/rewrite-retirement-audit.md:64`). Tests:
`test_expansion_profile.py` 10 tests OK with flag env unset. Tracked window
`runtime/usage/shadow/expansion_profile.window.json`: 2026-12-24T03:15Z to
2026-12-31T03:15Z; rows in window at 16:17Z: 379
`track3-expansion-2026-12` + 3 `baseline`.

Close-out dependency: `system/config/schedules.json:161-175`
(`sched_expansion_week_verify`, cron `30 3 31 12 *` UTC, date guard for
2026-12-31 only) fires 2026-12-31T03:30Z, records the live comparison in
contract sec 14 and the two Track 4 audits, removes the
`AGENTS_EXPANSION_PROFILE` line from `copilot.env` and queues a restart. Named
risk: the close-out must remove only that line and keep the five v2 flags
`on`; restoring an older env backup would silently drop the flags and restart
the seven-day clock. Removing the line also changes `copilot.env` sha256 from
`044b4d58...` to `e998e9b1...` (pre-retirement post-closeout; the retirement
PR removes the five v2 flags for post-retirement `ddd7eb80...`);
`track4_onweek.py:121-128,275-284,413-426,597-649` makes the env mode time-bound and strict:
before the 2026-12-31T03:30Z verify time (`EXPANSION_VERIFY_AT`) it requires
expansion mode (`AGENTS_EXPANSION_PROFILE` present with its profile value and
sha256 `044b4d58...`), at/after it requires post_closeout mode (line
absent/off and sha256 `e998e9b1...` pre-retirement / `ddd7eb80...`
post-retirement) regardless of the after row, with explicit
`expansion_profile_still_set` /
`expansion_profile_missing_before_closeout` drift markers rather than only
`copilot_env_sha_mismatch`. The earlier 1.0.120-base pair `33e053a5...` /
`eee587d0...` is superseded by the 2026-12-26T02:46:54Z operator CLI-bin edit
(`docs/rewrite-retirement-audit.md` sec 5), and any other content is drift.
Re-run must re-check the five flag lines and the canary rows after
2026-12-31T03:30Z; `sched_expansion_week_verify` step 7 runs
`./agentsctl track4 onweek --json` after the post-close restart.

Schedules parity (contract sec 6): `config.py:1701-1703` loads schedules
through `schedule_store.load_schedules` (`schedule_store.py:150-169`), which
prefers the sibling store `system/config/schedules.json` and uses the inline
`org.json` block only when the store is absent; `system/config/org.json:1144`
has `"schedules": []`, so the live source is the store. The two canaries
(`sched_panel_static_shadow` `schedules.json:96-105`, `sched_metrics_v2_shadow`
`:106-115`) are enabled `every: 15m` on home and dispatch
`panel_shadow.run`/`metrics_shadow.run` (`scheduler.py:455-458`). The one-shot
verifiers (`:116-160`) are date-guarded and do not recur after 2026-12-25;
`sched_self_improvement` (`:270-281`) keeps its 15m cadence guard. The
2027-01-01 retirement check now has dated ticks per
`docs/rewrite-retirement-audit.md` sec 4 and contract sec 6
(`docs/behaviour-contract.md:560-563`): `sched_track4_onweek_health`
(`schedules.json:176-185`, `job: track4-onweek-verify`, `every: 6h`, home,
low) and `sched_track4_retirement_verify` (`:186-198`, same job,
`cron: 15 13 1 1 *`, UTC, date guard 2027-01-01) fire 13:15Z on 2027-01-01
and report per-flag eligibility to `main`. Both dispatch `track4_onweek.run`
(`scheduler.py:463-464`) via `./agentsctl track4 onweek [--json]`
(`cli.py:10105-10129`, parser `:12149-12158`) and write keys-and-hashes-only JSON
to `runtime/usage/track4_onweek/report.json`. The job checks the env sha, all
five flags on and per-flag 7x24h eligibility, post-flip canary rows
(`flag=on`, `matched=true`, 0 errors, 0 differences, at least one row per
stage), static guard/prompt/runner shadow logs, and the expansion dependency
(`track4_onweek.py:3049-3356`); it is necessary but not sufficient for this
parity gate because its canary check has no full-week coverage or cadence-gap
threshold (Step 4 script adds that). At this pass it reported `ok=false
eligible=false drift=[]` (pre-eligibility, 13/13 per canary, expansion
pending). Stale text only: the canary schedule notes `:80` and `:90` and the
2026-12-25 verifier notes/bodies still say the flags stay off/unset; they were
written pre-flip. The reviewer parity audit and the `ops` retirement re-audit
remain manual dispatches after 2027-01-01T13:04:05Z (the scheduled tick only
reports eligibility).

## 4. Live evidence observed at this pass (2026-12-25T15:15Z-16:17Z)

- Flags/env: `copilot.env` lines 37-41 all `on`, `:43` expansion profile;
  `stat -c '%a'` is `600`, sha256
  `33e053a5b5cb5a868a62dece14144b6b598685654c0017681f50865b2fc9d433` at
  this pass (1.0.120 base; `044b4d58...` on the 1.0.129 base after the
  2026-12-26T02:46:54Z operator CLI-bin edit, superseded by the
  post-retirement `ddd7eb80...` once the five v2 flags are removed,
  `docs/rewrite-retirement-audit.md` sec 5).
- Observed live start: `runtime/logs/supervisor.log` line 307039
  `2026-12-25T13:04:05Z supervisor started: pid=2461058, build=e123a64`; web
  live at 13:04:03Z (`docs/rewrite-retirement-audit.md:32-34`). Later deploy
  restart at `runtime/logs/supervisor.log` line 307056 (14:10:41Z, pid=2566565,
  build `00afdb0`; `runtime/process.json` started 14:10:40Z; `runtime/web.json`
  started 14:10:38Z). No `Traceback` lines after log line 307039; the env file
  was not changed by the restart, so the on-week continues from 13:04:05Z.
- Canary rows after the flip: `metrics_v2.jsonl` 13 rows, all `flag=on`,
  `matched=true`, 0 errors, `changed_blocks=[]` (13:15:25Z-16:15:33Z);
  `panel_static_v2.jsonl` 13 rows, all `flag=on`, `matched=true`, 0 errors,
  `differences=[]` (13:16:25Z-16:16:26Z).
- On-week gate: `track4_onweek.verify('/home/user/projects/agents')` at
  16:16Z reports `ok=false eligible=false flags_eligible=false
  clock_eligible=false drift=[]` (pre-eligibility is expected before
  2027-01-01), env sha `33e053a5...` matching at this pass (later
  `044b4d58...` matching the 1.0.129-base expectation, and post-retirement
  `ddd7eb80...` matching the post-retirement expectation), all five flags `on`, canary
  posts 12/12 at that moment, shadow logs static, expansion `pending`.
- Shadow logs frozen at the flip: `guard_engine_v2.jsonl` last row 13:03:34Z
  (14,066 rows), `prompt_builder_v2.jsonl` last 12:47:38Z (382 rows),
  `runner_stages_v2.jsonl` last 13:03:55Z (4,386 rows).
- Freeze unchanged: `./agentsctl memory page --key rewrite.freeze` returns
  `active=true; decision=rewrite.option-c-scope-and-freeze-2026-12-22;
  since=2026-12-22; mode=rewrite-slices; resume=Track 4`.
- Tests at `eb6b0ae` with the six flag env vars unset:
  `test_guard_engine_v2` 22, `test_prompt_builder_v2` 10 (with
  `AGENTS_PROMPT_CORPUS` set; one corpus skip otherwise when run from a
  worktree without `runtime/corpus`), `test_runner_stages_v2` 10,
  `test_metrics_v2` 16, `test_panel_split` 8, `test_web_panel_static` 7,
  `test_panel_shadow` 7, `test_expansion_profile` 10, `test_panel_drift` +
  `test_guard_approval` + `test_guard_rules` 20, `test_static_index` 252,
  `test_track4_onweek` 12, `test_track0_freeze` 23: all OK (397 targeted
  tests). Guard differential `compared=45230 differences=0`; prompt replay
  `compared=2009 identical=2009 differences=0`.
- Test-lane finding: when run with the live exported env, `test_metrics_v2`
  fails 2 tests that assert `AGENTS_METRICS_V2` is absent
  (`test_metrics_v2.py:365-366,460-462`; one also sees `flag_mode() == "on"`), and
  `test_expansion_profile` fails 2 tests that assert baseline caps with no
  explicit env (`test_expansion_profile.py:59,82`). These are test-isolation
  assumptions, not parity failures: all pass with the flag env unset. Fix the
  four tests (or the suite env handling) before retirement so the gate command
  is not environment-sensitive; the sec 5 command unsets the flags.

### 4a. Mid-week Step 5 fallback and Step 4 live re-verification (2026-12-27T12:13Z, head `76cf4b7`)

Read-only checks at current `origin/main` `76cf4b7`
(`76cf4b738deb77b4175ce564ab318589f173c1ca`; shared checkout HEAD same) with
all five v2 flags `on` (`copilot.env` lines 37-41), observed 2026-12-27T12:13Z.
This is mid-week evidence only, not the 2027-01-01 gate verdict: the sec 5
Step 4 and Step 5 procedures re-run at the gate (the 7-day window closes
2027-01-01T13:04:05Z / panel 13:04:03Z). No synthetic production exception
was injected to exercise the live fallback file.

- On-mode fallback signal (Step 5): `runtime/usage/shadow/router_fallback.jsonl`
  is absent (`exists= False`) and 0 rows have `ts >= 2026-12-25T13:04:05Z`
  (`rows_since_flip= 0`); the Step 5 read-only
  `grep -c '"event": "on_fallback"' runtime/usage/shadow/router_fallback.jsonl`
  prints nothing/0 because the file is absent.
- Supervisor traceback scan (Step 5): `runtime/logs/supervisor.log` has
  309,088 lines, the post-flip window starts at 2026-12-25T13:04:05Z
  (`in_window= True`) and `tracebacks_since_flip= 0`; the bounded
  `grep -nE 'guard_router|prompt_router|runner_router|metrics_router'`
  tail prints no lines.
- `./agentsctl health --json --no-panel`: exit 0, `"build": "76cf4b7"`,
  `"checked_at": "2026-12-27T12:13:38Z"`, `"ok": true`, `"failures": []`,
  `"release": "76cf4b738deb77b4175ce564ab318589f173c1ca"`; checks all ok
  (supervisor, tick last completed 1s ago, panel skipped, panel_origin
  served `static/index.html` matches origin/main, checkout on main `76cf4b7`
  with 68 untracked ignored, disk 80.1 GiB free of 317.7 GiB, CLI 1.0.129
  pinned, backlog dead/failed 2 queued 9, actions-policy, project-paths 17
  resolve, doc-drift); non-failing warnings `facts_bytes > 1048576` and
  `routing-warn` 216 in 7d.
- Step 4 live web probes on `127.0.0.1:8787`: `curl -s http://127.0.0.1:8787/ | grep -c '/static/panel/'`
  -> `8`; `/static/panel/panel.css` -> `200`; `/static/index.html` -> `404`;
  `/api/metrics?days=1` -> `200`.
- Partial-window canary counts since the flip (not the 660-row 7-day gate
  threshold): `metrics_v2.jsonl` 183 rows (`ts >= 2026-12-25T13:04:05Z`,
  first 2026-12-25T13:15:25Z, last 2026-12-27T12:00:23Z), all `flag=on`,
  183 `matched=true`, 0 errors; `panel_static_v2.jsonl` 186 rows
  (`ts >= 2026-12-25T13:04:03Z`, first 2026-12-25T13:16:25Z, last
  2026-12-27T12:01:26Z), all `flag=on`, 186 `matched=true`, 0 errors.
- Router fallback regression tests (pre-retirement slice
  `msg_1798373312703e0e878`): new `system/tests/test_router_fallback.py`
  (14 tests) pins each of the four routers (guard, prompt, runner, metrics)
  writing exactly one bounded `router_fallback` row in `on` mode when its v2
  implementation raises (`event=on_fallback`, router, `shadow_stage`,
  exception class and bounded identifiers only, no payloads), no row in
  `off`/`shadow` modes, and the legacy answer unchanged on a log write
  failure. With the live `copilot.env` lines 37-43 flags exported and with the
  flags unset: `python3 -m unittest system.tests.test_guard_engine_v2
  system.tests.test_prompt_builder_v2 system.tests.test_runner_stages_v2
  system.tests.test_metrics_v2 system.tests.test_router_fallback` -> 81
  tests OK (skipped=1, the worktree corpus skip) both ways;
  `TMPDIR=/tmp python3 -m unittest system.tests.test_deviation` -> 187
  tests OK both ways.

No flag, `copilot.env`, `org.json`, `schedules.json`, `rewrite.freeze`, SI
row, `track4_onweek.py` or production runtime state changed by this evidence
slice; the only code addition is `system/tests/test_router_fallback.py`.

#### 4a addendum: Step 5 automation and read-only check (2026-12-27T12:43Z, base `3b33886`)

The evidence above was observed before Step 5 was automated: the
`track4_onweek.py` gate did not check `router_fallback` rows or supervisor
tracebacks, so the 6h health job and the 2027-01-01T13:15Z gate did not
enforce Step 5. The pre-retirement slice `msg_1798375035467264eec` adds those
checks to `track4_onweek.py` (sec 5 Step 5). A read-only
`./agentsctl track4 onweek --json` run with the new code at base `origin/main`
`3b33886` and all five v2 flags `on` at 2026-12-27T12:43:40Z reports:

- `fallback` (`runtime/usage/shadow/router_fallback.jsonl`):
  `present=false`, `rows=0`, `rows_since_flip=0`, `undated_rows=0`,
  `last_ts=""`, `sha256=""`, `ok=true`.
- `supervisor` (`runtime/logs/supervisor.log`): `present=true`,
  `lines_scanned=309092`, `bytes_scanned=21985091`,
  `tracebacks_since_flip=0`, `first_ts=2026-12-25T13:04:05Z`,
  `last_ts=2026-12-27T12:37:18Z`, `sha256=0f046a82...`, `ok=true`; no raw
  log lines in the report.
- `drift=["canary_coverage_low:metrics_v2"]` (partial-window rounding only,
  unchanged); `ok=false eligible=false` before the 7-day clock and expansion
  close-out, CLI exit 1 as before eligibility; no `router_fallback`,
  `supervisor_traceback` or `supervisor_log_missing` drift token.

No flag, `copilot.env`, `org.json`, `schedules.json`, `rewrite.freeze`, SI row
or production runtime state changed by this slice; the only code changes are
`system/agentsctl/track4_onweek.py` and
`system/tests/test_track4_onweek.py`.

#### 4a addendum: Step 2 suite list and baseline refresh (2026-12-27T13:10Z, base `0c97ac1`)

The sec 5 Step 2 baseline at `eb6b0ae` (397 tests, 14 suites) was stale at
`origin/main` `0c97ac1`: `test_router_fallback` (PR #1708) and
`test_project_report` (risk 3, PR #1704) are on-path suites not in the list,
and `test_track4_onweek`, `test_metrics_v2` and others have grown. Pre-retirement
slice `msg_1798375980943eb918b` ran the full 16-suite set at `0c97ac1` twice,
each with `TMPDIR=/tmp` and
`AGENTS_PROMPT_CORPUS=/home/user/projects/agents/runtime/corpus/prompt.jsonl`:

- (a) six flag env vars unset (`AGENTS_GUARD_ENGINE_V2`,
  `AGENTS_PROMPT_BUILDER_V2`, `AGENTS_RUNNER_STAGES_V2`, `AGENTS_METRICS_V2`,
  `AGENTS_PANEL_STATIC_V2`, `AGENTS_EXPANSION_PROFILE`): combined `Ran 464
  tests in 41.534s`, `OK (skipped=1)` in the first pass before the isolation
  fix below, then `Ran 464 tests in 54.895s`, `OK` (0 skipped) after it.
- (b) live exported flags from `copilot.env` lines 37-43 (all five `AGENTS_*_V2=on`
  plus `AGENTS_EXPANSION_PROFILE=track3-expansion-2026-12`): combined `Ran
  464 tests in 41.446s`, `OK (skipped=1)` before the fix, then `Ran 464 tests
  in 54.635s`, `OK` (0 skipped) after it.

Per-suite counts (identical in both envs; each suite `rc=0` `OK`; failures 0,
errors 0, skips 0): `test_guard_engine_v2` 24, `test_prompt_builder_v2` 15,
`test_runner_stages_v2` 11, `test_metrics_v2` 17, `test_panel_split` 9,
`test_web_panel_static` 7, `test_panel_shadow` 7, `test_panel_drift` 3,
`test_guard_approval` 11, `test_guard_rules` 6, `test_expansion_profile` 10,
`test_static_index` 270, `test_track4_onweek` 25, `test_track0_freeze` 23,
`test_router_fallback` 14, `test_project_report` 12; total 464.

Two test-isolation defects surfaced on this home host and were fixed in-scope
(no production change):

- `system/tests/panel_chrome.py` ran headless Chrome with the ambient
  `DISPLAY=:0`; `--single-process` headless_shell then hangs, so
  `test_static_index.StaticIndexTests.test_history_review_block_does_not_overlap_done_rows`
  failed (120s SIGKILL, no DOM dump) in both envs. `panel_chrome.run` now
  drops `DISPLAY` from the child env; the harness prints `HISTORY OVERLAP OK`
  and `test_static_index` passes 270/270 in both envs.
- `system/tests/test_panel_shadow.py` deleted every ambient `AGENTS_*` at
  import; under whichever unittest loads the suites first that removed
  `AGENTS_PROMPT_CORPUS` (and `AGENTS_CORPUS_DIR`) for later modules, so the
  prompt-builder corpus test skipped even with the path set. The module now
  restores those two keys after the strip; the combined run has 0 skips.

`TMPDIR=/tmp python3 -m unittest system.tests.test_deviation` -> 187 tests OK.
No flag, `copilot.env`, `org.json`, `schedules.json`, `rewrite.freeze` or
production runtime state changed by this slice; changed files are
`docs/rewrite-parity-audit-readiness.md`, `system/tests/panel_chrome.py` and
`system/tests/test_panel_shadow.py`.

## 5. Repeatable parity-audit procedure for the 2027-01-01 re-run

Gate: manual dispatch at or after 2027-01-01T13:04:05Z (panel static
2027-01-01T13:04:03Z), owner `reviewer` with `ops` retirement re-audit
(`docs/rewrite-retirement-audit.md` sec 4). The dispatch to `reviewer` must carry
a `Trigger:` line (`Trigger: risk:cutover`), else the task is cancelled at
enqueue with `code=review_trigger` (`org/ROLES.md:48-54`,
`system/agentsctl/inbox.py:1171`, `:1456-1479`, `system/agentsctl/preflight.py:352-384`); paste-ready skeleton: sec 8.
The scheduled `sched_track4_retirement_verify` tick fires 2027-01-01T13:15Z and reports per-flag eligibility to `main`, but it does not replace this manual parity audit.
Any FAIL below leaves `rewrite.freeze` `active=true` and blocks the retirement PR. All commands run from `/home/user/projects/agents` unless a worktree is named; none mutates state.

### Step 0: record base and inputs

```
git rev-parse HEAD
git fetch --quiet origin main && git log --oneline -1 origin/main
./agentsctl memory page --key rewrite.freeze --max-chars 300
./agentsctl track4 onweek --json
cat runtime/usage/track4_onweek/report.json 2>/dev/null || true
```

PASS: record HEAD/`origin/main`; freeze still `active=true; mode=rewrite-slices;
resume=Track 4`; at/after 2027-01-01T13:04:05Z the `track4 onweek` report has
`ok=true eligible=true flags_eligible=true clock_eligible=true` and `drift=[]`
(before eligibility it correctly reads `ok=false` with `drift=[]`); confirm no
unrelated flag/config change since `eb6b0ae` in `copilot.env` and the
retirement audits, and review the scheduled 13:15Z tick report in
`runtime/usage/track4_onweek/report.json`. Any unexpected change to flags,
`org.json`, schedules or freeze is a named difference to report to `main`; an
explained `copilot_env_sha_mismatch` after the 2026-12-31 close-out is a named
difference, not a flag rollback (Step 6).

### Step 1: flag env, observed live start and continuity

```
grep -nE '^AGENTS_(GUARD_ENGINE|PROMPT_BUILDER|RUNNER_STAGES|METRICS|PANEL_STATIC)_V2=' copilot.env
stat -c '%a' copilot.env; sha256sum copilot.env
grep -n 'supervisor started' runtime/logs/supervisor.log | tail -20
cat runtime/process.json; cat runtime/web.json
grep -nE 'AGENTS_EXPANSION_PROFILE' copilot.env || true
```

PASS thresholds: all five flags read `=on`; at re-run time
`now >= 2027-01-01T13:04:05Z` (panel 13:04:03Z) and the continuous `on`
interval is >= 7x24h from the recorded live start 2026-12-25T13:04:05Z
(panel 13:04:03Z); every supervisor/web restart after 2026-12-25T13:04:05Z
ran with the five flags `on` (confirmed by continuous `flag=on` canary rows
in Step 4 and unbroken env lines); `runtime/usage/shadow/guard_engine_v2.jsonl`,
`prompt_builder_v2.jsonl` and `runner_stages_v2.jsonl` have no rows with
`ts > 2026-12-25T13:04:05Z` (shadow writes stop when `on`). The pre-close-out
`copilot.env` sha on the 1.0.129 base is `044b4d58...` (the 1.0.120-base
`33e053a5...` observed at this pass is superseded by the documented
2026-12-26T02:46:54Z operator CLI-bin edit; `docs/rewrite-retirement-audit.md`
sec 5). It changes to `e998e9b1...` only after the 2026-12-31T03:30Z expansion
close-out removes only the `AGENTS_EXPANSION_PROFILE` line, and to the
post-retirement `ddd7eb80...` after the retirement PR removes the five v2
flags; `track4_onweek.py:121-128,275-323,597-649` accepts `044b4d58...` pre-close-out
and `ddd7eb80...` post-retirement (`e998e9b1...` at the gate before the
retirement PR), and any other sha is `copilot_env_sha_mismatch` drift.
Verify the five flag lines are still `on` before treating the documented pair
as non-rollback. If a flag ever read
`off`/`shadow` or a shadow log resumed after the flip, compute the earliest
continuous-`on` start and FAIL the seven-day check until that start + 7x24h.

### Step 2: on-path regression suites (flag env unset)

```
env -u AGENTS_GUARD_ENGINE_V2 -u AGENTS_PROMPT_BUILDER_V2 \
    -u AGENTS_RUNNER_STAGES_V2 -u AGENTS_METRICS_V2 \
    -u AGENTS_PANEL_STATIC_V2 -u AGENTS_EXPANSION_PROFILE \
  python3 -m unittest \
    system.tests.test_guard_engine_v2 \
    system.tests.test_prompt_builder_v2 \
    system.tests.test_runner_stages_v2 \
    system.tests.test_metrics_v2 \
    system.tests.test_panel_split \
    system.tests.test_web_panel_static \
    system.tests.test_panel_shadow \
    system.tests.test_panel_drift \
    system.tests.test_guard_approval \
    system.tests.test_guard_rules \
    system.tests.test_expansion_profile \
    system.tests.test_static_index \
    system.tests.test_track4_onweek \
    system.tests.test_track0_freeze \
    system.tests.test_router_fallback \
    system.tests.test_project_report
```

Also set `AGENTS_PROMPT_CORPUS=/home/user/projects/agents/runtime/corpus/prompt.jsonl`
when running from a worktree that has no `runtime/corpus` so the prompt-builder
corpus test does not skip.

PASS: exit 0; no failures/errors; test count >= the 480 baseline at
`68692e3` (2026-12-27, observed in both the unset and the live flag env; the
earlier `eb6b0ae` baseline was 397 tests over 14 suites and `0c97ac1` was
464); the observed count at `origin/main` `7503bfc` (2026-12-30, `--collect-only`
sum, flags unset, `AGENTS_PROMPT_CORPUS` set) is 636: 24
(`test_guard_engine_v2`) + 15 (`test_prompt_builder_v2`) + 11
(`test_runner_stages_v2`) + 19 (`test_metrics_v2`) + 9 (`test_panel_split`) +
13 (`test_web_panel_static`) + 7 (`test_panel_shadow`) + 3
(`test_panel_drift`) + 11 (`test_guard_approval`) + 6 (`test_guard_rules`) +
10 (`test_expansion_profile`) + 329 (`test_static_index`) + 127
(`test_track4_onweek`) + 26 (`test_track0_freeze`) + 14
(`test_router_fallback`) + 12 (`test_project_report`). With
`AGENTS_PROMPT_CORPUS` set, 1 skip is expected (`test_prompt_builder_v2` corpus case when the event store is absent in the run); any other skip is FAIL.
Observed at `origin/main` `7503bfc` on 2026-12-30 (read-only preflight): two
pre-existing host-state vs unit-test mismatches in the org-root run, not gate
failures and not caused by the anchor refresh — `test_prompt_builder_v2.
test_shadow_comparison_matches_legacy_on_the_prompt_corpus` asserts
`matched=True` against the live event store while the stored prompt corpus
manifest predates later runtime rows, and `test_panel_drift.
test_not_a_checkout_is_unknown` returns `behind` when the org-root checkout
has an upstream; both are independent of the Step 2 code path. The
four env-assumption tests (sec 6 risk 2) and the two host-isolation fixes
(`panel_chrome.py` DISPLAY strip, `test_panel_shadow.py` corpus env preserve,
sec 4a) are fixed: the suite passes both with the live flag env exported and
with the env unset.

### Step 3: corpus differentials on the on-path code

```
AGENTS_GUARD_CORPUS=/home/user/projects/agents/runtime/corpus/guard.jsonl \
  python3 -m unittest system.tests.test_guard_differential
AGENTS_PROMPT_CORPUS=/home/user/projects/agents/runtime/corpus/prompt.jsonl \
  python3 -m unittest system.tests.test_prompt_differential
./agentsctl corpus verify
```

PASS: guard differential prints `differences=0` (observed
`compared=45230 differences=0` at this pass; the count must match the current
manifest and be > 0, not skipped); prompt replay prints
`differences=0` (observed `compared=2009 identical=2009 differences=0`; a
corpus skip is FAIL for the gate); `./agentsctl corpus verify` exits 0 with a
fresh, non-stale manifest (runbook sec 6). A missing or stale corpus is FAIL,
not green.

On-week re-verification at head `bd7f272` (2026-12-27, all five v2 flags `on`,
manifest `f28dbb82...`, `data_through=2026-12-26T10:33:33.963Z`, window
2026-12-19T10:32Z..2026-12-26T10:33Z, counts guard 55,133 / prompt 2,263 /
result 1,630): guard differential prints `compared=55133 differences=0`
(5 tests OK); prompt replay prints `compared=2202 identical=2202
differences=0` (7 tests OK, 0 skipped; baseline cases=2202 skipped=61
sha256 `6efdef37...`; recorded 2,186 compared / 2,186 classified differences,
unclassified=0); `./agentsctl corpus verify --json` exits 0 with
`ok=true`, `max_age_days=8`, guard 55,133 / prompt baseline 2,202 replay /
result 1,630 compared, all `differences=0 unclassified=0 verdict=pass`,
`harness gate: pass` (fresh, non-stale manifest; runbook sec 6).

### Step 4: live canary and shadow evidence across the week

The on-week job (`./agentsctl track4 onweek --json`) enforces the same
canary/coverage/gap checks; this read-only script mirrors
`system/agentsctl/track4_onweek.py` at the PR base (scaled `min_rows` before
the window end, 660-row full-week floor, duplicate-timestamp fail-closed,
exact-signature waivers, and the recorded gate-day 659-row coverage waiver) and
cross-checks the job's `canaries.metrics_v2`/`canaries.panel_static_v2`
coverage and `lift_gates.gates.G2` status from `./agentsctl track4 onweek
--json` as the authoritative mirror. It prints one PASS/FAIL line per check
and exits nonzero on any FAIL. Run from `/home/user/projects/agents`; an
optional ISO-8601 UTC argument overrides the wall clock for deterministic
fixture checks (`python3 - 2027-01-01T13:04:10Z <<'PY'`), still read-only.

```
python3 - <<'PY'
import hashlib, json, re, subprocess, sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(".")
G1_CLOCK_END = "2027-01-01T13:04:05Z"
V2_FLAGS = (
    "AGENTS_GUARD_ENGINE_V2",
    "AGENTS_PROMPT_BUILDER_V2",
    "AGENTS_RUNNER_STAGES_V2",
    "AGENTS_METRICS_V2",
    "AGENTS_PANEL_STATIC_V2",
)
EXPANSION_FLAG = "AGENTS_EXPANSION_PROFILE"
EXPANSION_VERIFY_AT = "2026-12-31T03:30:00Z"
EXPECTED_ENV_SHA256 = {
    "expansion": "044b4d585d7962fbe473d44d1c95784963ea7e97fea09f639427780843f2acaf",
    "post_closeout": "e998e9b12ace63d682db337fd75973328c816e431831d893ac2c0774d6fb7f3f",
    "post_retirement": "ddd7eb80d06a6f1dd8f104a25248dff1251b07553446053ef8b5977ba33b385c",
}

def _ts(value):
    return datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone(timezone.utc)

def _parse_ts(value):
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return _ts(text)
    except ValueError:
        return None

def _iso(moment):
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

NOW = _ts(sys.argv[1]) if len(sys.argv) > 1 else datetime.now(timezone.utc)

START = _ts("2026-12-25T13:04:05Z")
START_PANEL = _ts("2026-12-25T13:04:03Z")
END = _ts("2027-01-01T13:04:05Z")
END_PANEL = _ts("2027-01-01T13:04:03Z")
START_BY_STAGE = {"metrics_v2": START, "panel_static_v2": START_PANEL}
END_BY_STAGE = {"metrics_v2": END, "panel_static_v2": END_PANEL}
MAX_GAP = 1800
EDGE = 1800
SLOTS_PER_WEEK = 672
MIN_ROWS = 660
COVERAGE_RATIO = MIN_ROWS / SLOTS_PER_WEEK

KNOWN_STALL_GAPS = {
    "metrics_v2": (
        ("2026-12-26T12:30:27Z", "2026-12-26T13:01:20Z"),
        ("2026-12-26T16:15:28Z", "2026-12-26T17:01:09Z"),
        ("2026-12-26T23:00:26Z", "2026-12-26T23:33:56Z"),
        ("2026-12-27T02:00:31Z", "2026-12-27T02:36:36Z"),
        ("2026-12-27T05:00:35Z", "2026-12-27T05:43:08Z"),
        ("2026-12-27T06:00:42Z", "2026-12-27T07:25:17Z"),
        ("2026-12-27T13:00:24Z", "2026-12-27T13:52:18Z"),
        ("2026-12-27T15:15:25Z", "2026-12-27T15:51:51Z"),
        ("2026-12-27T16:00:23Z", "2026-12-27T16:45:28Z"),
        ("2026-12-29T14:45:23Z", "2026-12-29T15:15:24Z"),
        ("2026-12-29T21:30:26Z", "2026-12-29T22:00:26Z"),
    ),
    "panel_static_v2": (
        ("2026-12-26T16:16:24Z", "2026-12-26T17:01:11Z"),
        ("2026-12-26T23:01:25Z", "2026-12-26T23:34:23Z"),
        ("2026-12-27T02:02:10Z", "2026-12-27T02:36:53Z"),
        ("2026-12-27T05:01:32Z", "2026-12-27T05:43:37Z"),
        ("2026-12-29T21:31:25Z", "2026-12-29T22:01:26Z"),
    ),
}
PANEL_STATIC_V2_WAIVED_TS = (
    "2026-12-28T16:16:25Z",
    "2026-12-28T16:31:25Z",
    "2026-12-28T16:46:25Z",
    "2026-12-28T17:01:24Z",
    "2026-12-28T17:16:24Z",
    "2026-12-28T17:31:25Z",
    "2026-12-28T17:46:26Z",
    "2026-12-28T18:01:25Z",
)
KNOWN_CANARY_FALSE_POSITIVES = {
    "metrics_v2": {
        "2026-12-27T23:27:28Z": {
            "flag": "on", "matched": False, "error": "LockTimeoutError",
            "changed_blocks": (),
        },
        "2026-12-28T05:00:25Z": {
            "flag": "on", "matched": False, "error": "",
            "changed_blocks": ("cost_per_merge", "deliverables"),
        },
        # Clock-stability false positive, root cause fixed by freezing the
        # snapshot clock in metrics_shadow.build_record (#1953):
        # 2026-12-31T23:00:24Z cancellation on the 7-day boundary.
        "2026-12-31T23:00:24Z": {
            "flag": "on", "matched": False, "error": "",
            "changed_blocks": ("cancellations",),
        },
    },
    "panel_static_v2": {
        stamp: {
            "flag": "on", "matched": False, "error": "",
            "differences": ("script",),
        }
        for stamp in PANEL_STATIC_V2_WAIVED_TS
    },
}

def _row_matches_waiver(row, waiver):
    if (
        str(row.get("flag") or "") != waiver["flag"]
        or row.get("matched") is not waiver["matched"]
        or str(row.get("error") or "") != waiver["error"]
    ):
        return False
    if "changed_blocks" in waiver:
        return tuple(sorted(row.get("changed_blocks") or ())) == tuple(
            sorted(waiver["changed_blocks"])
        )
    return list(row.get("differences") or ()) == list(waiver["differences"])

def _env_profile_set(values):
    return str(values.get(EXPANSION_FLAG, "") or "").strip() not in (
        "", "off", "0", "false", "no", "baseline"
    )

def _env_flag_off(value):
    return str(value or "").strip().lower() in ("", "off", "0", "false", "no", "baseline")

def _env_flags_retired(values):
    return all(_env_flag_off(values.get(name, "")) for name in V2_FLAGS)

def _env_sha_mode(values):
    if _env_profile_set(values):
        return "expansion"
    if _env_flags_retired(values):
        return "post_retirement"
    return "post_closeout"

def _env_expected_mode(now, values):
    if now >= _ts(EXPANSION_VERIFY_AT):
        if _env_flags_retired(values):
            return "post_retirement"
        return "post_closeout"
    return "expansion"

def _read_env(path):
    values = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key:
            values[key] = value
    return values

def _read_jsonl(path):
    records, malformed = [], 0
    if not path.is_file():
        return records, False, malformed
    for raw in path.read_text(encoding="utf-8").splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            item = json.loads(raw)
        except json.JSONDecodeError:
            malformed += 1
            continue
        if isinstance(item, dict):
            records.append(item)
        else:
            malformed += 1
    return records, True, malformed

def _load_env(home):
    env_path = home / "copilot.env"
    present = env_path.is_file()
    actual = hashlib.sha256(env_path.read_bytes()).hexdigest() if present else ""
    values = _read_env(env_path) if present else {}
    expected_mode = _env_expected_mode(NOW, values)
    expected_sha = EXPECTED_ENV_SHA256[expected_mode]
    flags = {}
    for name in V2_FLAGS:
        mode = str(values.get(name, "") or "").strip()
        flags[name] = {"mode": mode, "on": mode.lower() == "on"}
    return {
        "present": present,
        "sha256": actual,
        "sha_mode": _env_sha_mode(values),
        "expected_mode": expected_mode,
        "expected_sha256": expected_sha,
        "sha256_ok": present and actual == expected_sha,
        "flags": flags,
    }

def _coverage(stage, post, start_dt):
    end_dt = END_BY_STAGE[stage]
    window_end = min(NOW, end_dt)
    in_window = sorted(
        t for t in (_parse_ts(row.get("ts")) for row in post)
        if t is not None and (start_dt is None or t >= start_dt) and t <= window_end
    )
    stamp_counts = {}
    for t in in_window:
        stamp_counts[t] = stamp_counts.get(t, 0) + 1
    duplicate_stamps = sorted(t for t, count in stamp_counts.items() if count > 1)
    stamps = sorted(stamp_counts)
    rows_raw = len(in_window)
    waived_pairs = {
        (_parse_ts(a), _parse_ts(b)) for a, b in KNOWN_STALL_GAPS.get(stage, ())
    }
    pairs = list(zip(stamps, stamps[1:]))
    gaps = [int((b - a).total_seconds()) for a, b in pairs]
    max_gap = max(gaps) if gaps else 0
    waived, unwaived = [], []
    for a, b in pairs:
        seconds = int((b - a).total_seconds())
        if (a, b) in waived_pairs:
            waived.append({"start": _iso(a), "end": _iso(b), "seconds": seconds})
        else:
            unwaived.append(seconds)
    max_unwaived = max(unwaived) if unwaived else 0
    first_ok = bool(stamps and start_dt and stamps[0] <= start_dt + timedelta(seconds=EDGE))
    last_ok = bool(stamps and stamps[-1] >= window_end - timedelta(seconds=EDGE))
    gap_ok = not unwaived or max_unwaived <= MAX_GAP
    rows = len(stamps)
    elapsed_slots = 0.0
    total_slots = 0.0
    if start_dt:
        elapsed_slots = max(0.0, (window_end - start_dt).total_seconds()) / 900.0
        total_slots = max(0.0, (end_dt - start_dt).total_seconds()) / 900.0
    scaled = int(elapsed_slots * COVERAGE_RATIO)
    min_rows = MIN_ROWS if elapsed_slots >= SLOTS_PER_WEEK else scaled
    remaining_slots = max(0.0, total_slots - elapsed_slots)
    projected_rows = rows + remaining_slots
    return {
        "window_start": _iso(start_dt) if start_dt else "",
        "window_end": _iso(window_end),
        "rows": rows,
        "rows_raw": rows_raw,
        "duplicate_ts": len(duplicate_stamps),
        "duplicate_rows": rows_raw - rows,
        "duplicate_ts_list": [_iso(t) for t in duplicate_stamps],
        "duplicate_ok": not duplicate_stamps,
        "min_rows": min_rows,
        "min_rows_full_week": MIN_ROWS,
        "rows_ok": rows >= min_rows,
        "waived": False,
        "waiver": {},
        "projected_rows_at_window_end": round(projected_rows, 2),
        "rows_slack": round(projected_rows - MIN_ROWS, 2),
        "max_gap_seconds": max_gap,
        "max_unwaived_gap_seconds": max_unwaived,
        "max_gap_limit_seconds": MAX_GAP,
        "waived_gaps": waived,
        "gap_ok": gap_ok,
        "first_ts": _iso(stamps[0]) if stamps else "",
        "first_ok": first_ok,
        "last_ts": _iso(stamps[-1]) if stamps else "",
        "last_ok": last_ok,
        "ok": rows >= min_rows and gap_ok and first_ok and last_ok and not duplicate_stamps,
    }

def _eval_canary(stage, home):
    path = home / "runtime" / "usage" / "shadow" / (stage + ".jsonl")
    records, present, malformed = _read_jsonl(path)
    threshold = START_BY_STAGE[stage]
    post, undated = [], 0
    for row in records:
        t = _parse_ts(row.get("ts"))
        if t is None:
            undated += 1
            continue
        if t >= threshold:
            post.append(row)
    waivers = KNOWN_CANARY_FALSE_POSITIVES.get(stage, {})
    waived_flags, waived_rows = [], []
    for row in post:
        stamp = str(row.get("ts") or "")
        waiver = waivers.get(stamp)
        is_waived = waiver is not None and _row_matches_waiver(row, waiver)
        waived_flags.append(is_waived)
        if is_waived:
            waived_rows.append(stamp)
    unwaived = [row for row, waived in zip(post, waived_flags) if not waived]
    matched = sum(1 for row in unwaived if row.get("matched") is True)
    errors = sum(1 for row in unwaived if row.get("error"))
    differences = sum(1 for row, waived in zip(post, waived_flags)
                      if not waived and row.get("differences"))
    flag_modes = {}
    for row in post:
        mode = str(row.get("flag") or "missing")
        flag_modes[mode] = flag_modes.get(mode, 0) + 1
    coverage = _coverage(stage, post, threshold)
    drift = []
    if not present:
        drift.append(f"canary_missing:{stage}")
    elif not post:
        drift.append(f"canary_no_post_flip_rows:{stage}")
    else:
        if flag_modes != {"on": len(post)}:
            drift.append(f"canary_flag_not_on:{stage}")
        if matched != len(unwaived):
            drift.append(f"canary_unmatched:{stage}")
        if errors:
            drift.append(f"canary_error:{stage}")
        if differences:
            drift.append(f"canary_differences:{stage}")
    if undated:
        drift.append(f"canary_undated:{stage}")
    if malformed:
        drift.append(f"canary_malformed:{stage}")
    if post:
        if not coverage["rows_ok"]:
            drift.append(f"canary_coverage_low:{stage}")
        if not coverage["gap_ok"]:
            drift.append(f"canary_gap:{stage}")
        if not coverage["first_ok"]:
            drift.append(f"canary_stale_start:{stage}")
        if not coverage["last_ok"]:
            drift.append(f"canary_stale_end:{stage}")
        if not coverage["duplicate_ok"]:
            drift.append(f"canary_duplicate_ts:{stage}")
    timestamps = sorted(str(row.get("ts") or "") for row in post if _parse_ts(row.get("ts")))
    report = {
        "stage": stage,
        "present": present,
        "post_flip_rows": len(post),
        "matched": matched,
        "waived_rows": sorted(waived_rows),
        "errors": errors,
        "differences": differences,
        "flag_modes": flag_modes,
        "undated_rows": undated,
        "malformed_lines": malformed,
        "first_ts": timestamps[0] if timestamps else "",
        "last_ts": timestamps[-1] if timestamps else "",
        "coverage": coverage,
        "ok": present and bool(post) and matched == len(unwaived) and errors == 0
        and differences == 0 and undated == 0 and malformed == 0
        and flag_modes == {"on": len(post)} and coverage["ok"],
    }
    return report, drift

_FACT_LINE_RE = re.compile(r"^-\s*\[([0-9-]+)\]\s*(.+?)\s+—\s+(.*)$")
_FACT_FROM_RE = re.compile(r"\s+\(from\s+[^)]*\)\s*$")
_UNCERTAIN_RE = re.compile(
    r"\b(?:pending|awaiting|unless|if|whether|only\s+if|may|might|would|could|"
    r"should|shall|will|can|tentative|tentatively|prospective|prospectively|"
    r"provisional|provisionally|preliminary|preliminarily|draft|interim|"
    r"unofficial|unofficially|so\s+far|for\s+now|subject\s+to|disputed|"
    r"with\s+caveats?|in\s+spirit|partial|partially|once|when|after|"
    r"conditional|conditionally|unknown|unsure|uncertain|unclear|planned|plan|"
    r"expected|expect|proposed|proposal|likely|possibly|probably|future|"
    r"to\s+be|going\s+to|yet|not|never|no|none|without|unmet|unconfirmed|"
    r"unverified)\b|n['’]t\b|\b(?:on|from|by|as\s+of|starting|effective)\s+"
    r"\d{4}-\d{2}-\d{2}\b",
    re.IGNORECASE,
)
_REQUIRED_WAIVER_FIELDS = (
    "stage", "ruling", "rows", "slots", "min_rows", "min_ratio", "env_mode",
    "panel_stage",
)

def _date_prefix(value):
    text = str(value or "").strip()
    match = re.match(r"^(\d{4}-\d{2}-\d{2})", text)
    if not match:
        return ""
    day = match.group(1)
    try:
        datetime.strptime(day, "%Y-%m-%d")
    except ValueError:
        return ""
    return day

def _freshness(value, now):
    clock = _parse_ts(G1_CLOCK_END)
    text = str(value or "").strip()
    if clock is None or not text:
        return "stale"
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        day = _date_prefix(text)
        if not day:
            return "stale"
        if datetime.strptime(day, "%Y-%m-%d").date() > now.date():
            return "future"
        if day < clock.date().isoformat():
            return "stale"
        return "ok"
    parsed = _parse_ts(text)
    if parsed is None:
        return "stale"
    if parsed > now:
        return "future"
    if parsed < clock:
        return "stale"
    return "ok"

def _validate_waiver_record(stage, record):
    if stage != "metrics_v2" or not isinstance(record, dict):
        return None
    if str(record.get("stage") or "") != stage:
        return None
    if not str(record.get("ruling") or "").strip():
        return None
    try:
        rows = int(record.get("rows"))
        slots = int(record.get("slots"))
        min_rows = int(record.get("min_rows"))
        min_ratio = float(record.get("min_ratio"))
    except (TypeError, ValueError):
        return None
    if rows != 659 or slots != SLOTS_PER_WEEK or min_rows != MIN_ROWS:
        return None
    if rows / slots < min_ratio or min_ratio < 0.98:
        return None
    if str(record.get("env_mode") or "") != "post_closeout":
        return None
    if str(record.get("panel_stage") or "") != "panel_static_v2":
        return None
    return record

def _waiver_from_fields(stage, raw_fields, hedge_text=""):
    if stage != "metrics_v2":
        return None, "stage mismatch"
    normalized = {}
    for name in _REQUIRED_WAIVER_FIELDS:
        value = raw_fields.get(name)
        if value is None:
            return None, f"missing field {name}"
        if isinstance(value, (dict, list, tuple, bool)):
            return None, f"invalid field {name}"
        text = str(value).strip()
        if not text:
            return None, f"empty field {name}"
        normalized[name] = text
    if normalized["stage"] != stage:
        return None, "stage mismatch"
    for text in [hedge_text] + [normalized[name] for name in normalized]:
        if text and ("?" in text or _UNCERTAIN_RE.search(text)):
            return None, "hedged wording"
    if _validate_waiver_record(stage, normalized) is None:
        return None, "invalid waiver terms"
    return normalized, ""

def _data_coverage_waiver(stage, home):
    if stage != "metrics_v2":
        return None, "", ""
    facts = {}
    facts_path = home / "shared" / "memory" / "facts.md"
    try:
        text = facts_path.read_text(encoding="utf-8")
    except OSError:
        text = ""
    for line in text.splitlines():
        match = _FACT_LINE_RE.match(line.strip())
        if not match:
            continue
        line_date = match.group(1).strip()
        key = match.group(2).strip()
        value = _FACT_FROM_RE.sub("", match.group(3)).strip()
        facts.pop(key, None)
        facts[key] = (line_date, value)
    candidate_key = None
    for key in reversed(list(facts)):
        low = key.lower()
        if (low == "rewrite.g2" or low.startswith("rewrite.g2.")
                or low.startswith("rewrite.g2-") or low.startswith("rewrite.g2_")):
            candidate_key = key
            break
    if candidate_key is not None:
        line_date, value = facts[candidate_key]
        pointer = f"shared/memory/facts.md:{candidate_key}"
        fields = {}
        seen = {}
        for part in (value or "").split(";"):
            if "=" not in part:
                continue
            name, raw = part.split("=", 1)
            name = name.strip().lower()
            val = raw.strip().strip("`\"'")
            fields[name] = val
            values = seen.setdefault(name, [])
            if val not in values:
                values.append(val)
        conflicts = {k: v for k, v in seen.items() if len(v) > 1}
        if conflicts:
            if "gate" in conflicts:
                return None, pointer, "gate_mismatch"
            return None, pointer, "fact_field_conflict"
        declared = fields.get("gate", "").strip().upper()
        if declared and declared != "G2":
            return None, pointer, "gate_mismatch"
        record_date = _date_prefix(line_date) or _date_prefix(fields.get("date", ""))
        fresh = _freshness(record_date, NOW)
        if fresh != "ok":
            return None, pointer, "record_future" if fresh == "future" else "stale_record"
        record, detail = _waiver_from_fields(stage, fields, hedge_text=value)
        if record is not None:
            return record, pointer, ""
        return None, pointer, "invalid_record"
    for rel in (("runtime", "usage", "track4_lift", "g2_waiver.json"),):
        path = home.joinpath(*rel)
        if not path.is_file():
            continue
        pointer = "/".join(rel)
        calls = []
        def hook(items):
            calls.append(items)
            return dict(items)
        try:
            data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=hook)
        except (OSError, json.JSONDecodeError):
            return None, pointer, "invalid_record"
        if not isinstance(data, dict):
            return None, pointer, "invalid_record"
        seen = {}
        for key, value in calls[-1]:
            values = seen.setdefault(key, [])
            if not any(type(existing) is type(value) and existing == value for existing in values):
                values.append(value)
        conflicts = {k: v for k, v in seen.items() if len(v) > 1}
        if conflicts:
            if "gate" in conflicts:
                return None, pointer, "gate_mismatch"
            return None, pointer, "invalid_record"
        declared = str(data.get("gate") or "").strip().upper()
        if declared and declared != "G2":
            return None, pointer, "gate_mismatch"
        record_date = str(data.get("date") or "").strip()
        if not record_date:
            try:
                record_date = _iso(datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc))
            except OSError:
                record_date = ""
        fresh = _freshness(record_date, NOW)
        if fresh != "ok":
            return None, pointer, "record_future" if fresh == "future" else "stale_record"
        raw_fields = {str(k).strip().lower(): v for k, v in data.items()}
        record, detail = _waiver_from_fields(stage, raw_fields)
        if record is not None:
            return record, pointer, ""
        return None, pointer, "invalid_record"
    return None, "", ""

def _apply_coverage_waiver(stage, canary, drift, env, canaries, home):
    record, pointer, reason = _data_coverage_waiver(stage, home)
    coverage = canary.get("coverage") if isinstance(canary, dict) else None
    if not isinstance(coverage, dict):
        return
    if record is None:
        if pointer:
            coverage["waiver_rejected"] = {"reason": reason or "invalid_record", "evidence": pointer}
        return
    token = f"canary_coverage_low:{stage}"
    if token not in drift or [item for item in drift if item != token]:
        return
    if canary.get("present") is not True or not canary.get("post_flip_rows"):
        return
    if coverage.get("min_rows") != MIN_ROWS or coverage.get("min_rows_full_week") != MIN_ROWS:
        return
    rows = int(coverage.get("rows", 0))
    if rows != int(record["rows"]):
        return
    slots = int(record["slots"])
    ratio = rows / slots
    if ratio < float(record["min_ratio"]):
        return
    if not (coverage.get("gap_ok") is True and coverage.get("first_ok") is True
            and coverage.get("last_ok") is True):
        return
    post_rows = int(canary.get("post_flip_rows", 0))
    waived_rows = len(canary.get("waived_rows") or [])
    if canary.get("errors") != 0 or canary.get("differences") != 0:
        return
    if canary.get("undated_rows") != 0:
        return
    if canary.get("matched") != post_rows - waived_rows:
        return
    if canary.get("flag_modes") != {"on": post_rows}:
        return
    panel = canaries.get(str(record.get("panel_stage") or "")) or {}
    if panel.get("ok") is not True:
        return
    env_mode = str(record.get("env_mode") or "")
    if str(env.get("sha_mode") or "") != env_mode:
        return
    if str(env.get("expected_mode") or "") != env_mode:
        return
    if env.get("sha256_ok") is not True:
        return
    flags = env.get("flags") or {}
    if set(flags) != set(V2_FLAGS):
        return
    if not all(info.get("on") is True and str(info.get("mode") or "").strip().lower() == "on"
               for info in flags.values()):
        return
    coverage["waived"] = True
    coverage["waiver"] = {
        "stage": stage,
        "rows": rows,
        "min_rows": MIN_ROWS,
        "slots": slots,
        "ratio": round(ratio, 4),
        "ruling": record["ruling"],
        "env_mode": env_mode,
        "panel_stage": record.get("panel_stage", "panel_static_v2"),
    }
    coverage["rows_ok"] = True
    coverage["ok"] = True
    canary["ok"] = True
    drift.remove(token)

fails = []

def check(name, ok, detail):
    print(("PASS " if ok else "FAIL ") + name + ": " + detail)
    if not ok:
        fails.append(name)

home = ROOT
env = _load_env(home)
canaries = {}
canary_drift = {}
for stage in ("metrics_v2", "panel_static_v2"):
    canaries[stage], canary_drift[stage] = _eval_canary(stage, home)
_apply_coverage_waiver("metrics_v2", canaries["metrics_v2"], canary_drift["metrics_v2"],
                       env, canaries, home)

for stage in ("metrics_v2", "panel_static_v2"):
    canary = canaries[stage]
    cov = canary["coverage"]
    start = START_BY_STAGE[stage]
    end = END_BY_STAGE[stage]
    waived_n = len(canary["waived_rows"])
    check(stage + "-rows", cov["rows_ok"],
          f"rows={cov['rows']} min_rows={cov['min_rows']} full_week={cov['min_rows_full_week']}"
          f" waived={cov['waived']}")
    check(stage + "-duplicates", cov["duplicate_ok"],
          f"duplicate_ts={cov['duplicate_ts']} rows_raw={cov['rows_raw']}")
    check(stage + "-first", cov["first_ok"],
          f"first={cov['first_ts']} start={_iso(start)}")
    check(stage + "-last", cov["last_ok"],
          f"last={cov['last_ts']} end={_iso(end)}")
    waived_text = "".join(
        f" waived-known={g['start']}->{g['end']} ({g['seconds']}s)" for g in cov["waived_gaps"])
    check(stage + "-gap", cov["gap_ok"],
          f"max unwaived gap={cov['max_unwaived_gap_seconds']}s"
          f"{waived_text}")
    check(stage + "-flag", canary["flag_modes"] == {"on": canary["post_flip_rows"]},
          f"flag_modes={canary['flag_modes']}")
    check(stage + "-matched", canary["matched"] == canary["post_flip_rows"] - waived_n,
          f"matched_true={canary['matched']}/{canary['post_flip_rows'] - waived_n}"
          f" waived_exact_rows={waived_n}")
    check(stage + "-errors", canary["errors"] == 0,
          f"errors={canary['errors']} waived_exact_rows={waived_n}")
    change_key = "changed_blocks" if stage == "metrics_v2" else "differences"
    check(stage + ("-changed" if stage == "metrics_v2" else "-diffs"),
          canary["differences"] == 0,
          f"{change_key} empty (exact waived rows excluded)")
    rejected = cov.get("waiver_rejected")
    if cov["waived"] or rejected:
        check(stage + "-coverage-waiver", cov["waived"],
              f"waived={cov['waived']} waiver={cov.get('waiver') or {}}"
              f" rejected={rejected or {}}")

mirror = None
try:
    proc = subprocess.run(["./agentsctl", "track4", "onweek", "--json"],
                          capture_output=True, text=True, timeout=180)
    mirror = json.loads(proc.stdout)
    if not isinstance(mirror, dict):
        mirror = None
except Exception:
    mirror = None
if mirror is not None:
    mirror_gates = mirror.get("lift_gates") or {}
    gates = mirror_gates.get("gates") or {}
    g2 = gates.get("G2") or {}
    for stage in ("metrics_v2", "panel_static_v2"):
        remote = ((mirror.get("canaries") or {}).get(stage) or {}).get("coverage") or {}
        local = canaries[stage]["coverage"]
        keys = ("rows", "rows_raw", "duplicate_ts", "duplicate_ok", "min_rows",
                "min_rows_full_week", "rows_ok", "gap_ok", "first_ok", "last_ok",
                "ok", "waived", "waiver", "first_ts", "last_ts")
        mismatches = [k for k in keys if remote.get(k) != local.get(k)]
        check("track4-mirror-" + stage, not mismatches,
              f"coverage mismatches={mismatches or 'none'}")
    check("track4-g2", g2.get("status") == "go",
          f"lift_gates.gates.G2.status={g2.get('status')} reasons={g2.get('reasons')}"
          f" drift={g2.get('drift')}")
else:
    check("track4-mirror", False, "./agentsctl track4 onweek --json unavailable/unparseable")

for name in ("guard_engine_v2", "prompt_builder_v2", "runner_stages_v2"):
    rows, present, _malformed = _read_jsonl(home / "runtime" / "usage" / "shadow" / (name + ".jsonl"))
    after = [r for r in rows if _parse_ts(r.get("ts")) and _parse_ts(r["ts"]) > START]
    check(name + "-frozen", not after,
          f"rows after flip={len(after)}; last={rows[-1].get('ts') if rows else None}")

print("RESULT:", "PASS" if not fails else "FAIL " + ",".join(fails))
sys.exit(0 if not fails else 1)
PY
```

PASS thresholds (also encoded above): the script mirrors
`system/agentsctl/track4_onweek.py` at the PR base and cross-checks the
authoritative `./agentsctl track4 onweek --json` report:

- metrics_v2: distinct in-window rows >= `min_rows` in
  2026-12-25T13:04:05Z..2027-01-01T13:04:05Z (672 15m slots expected), where
  `min_rows` scales to elapsed 15m slots before the window end
  (`int(elapsed_slots * 660/672)`) and is exactly 660 at/after 13:04:05Z;
  duplicate timestamps fail closed (`duplicate_ts`/`duplicate_ok`); all
  `flag="on"`, all unwaived `matched=true`, 0 `error`, `changed_blocks` empty,
  max unwaived gap <= 30m except the exact waived pairs below, first row
  within 30m of the live start and last within 30m of the window end. 660
  rows pass strictly; 659 rows pass only when a valid fresh recorded coverage
  waiver is present (below); 658 rows, duplicates, gap/first/last failures and
  unflagged/unmatched/error rows still fail closed.
- panel_static_v2: distinct rows >= `min_rows` (same elapsed-slot scaling and
  660 full-week floor) in 2026-12-25T13:04:03Z..2027-01-01T13:04:03Z with all
  `flag="on"`, all unwaived `matched=true`, 0 errors, `differences` empty
  (exact waived rows excluded), duplicates fail closed and the same cadence
  bounds.
- guard, prompt and runner shadow logs have zero rows after
  2026-12-25T13:04:05Z.

Known historical supervisor-stall anomalies (2026-12-26/27 and 2026-12-29,
documented waivers; not flag or canary mismatches): before the durable fix,
zero-LLM scheduler jobs ran synchronously inside the supervisor main loop.
`sched_metrics_v2_shadow` dual-computed legacy+v2 7-day snapshots and each
snapshot issued six events queries whose plan was `SCAN events` (no
`events(type)` index; 7-day retention is the whole ~1GB table), so under
cold/contended I/O the job stalled the loop for 14-26 minutes and skipped the
next 15m canary slots. The first three observed gaps (2026-12-26) are metrics
`2026-12-26T12:30:27Z -> 2026-12-26T13:01:20Z` (1853s) and
`2026-12-26T16:15:28Z -> 2026-12-26T17:01:09Z` (2741s), and panel static
`2026-12-26T16:16:24Z -> 2026-12-26T17:01:11Z` (2687s); note the 12:31-13:01
panel gap (1792s) stays under the 30m threshold. Six later windows sit in the
same fixed window and pre-date the fix (builds aa3139b, 8806af4 and 53e475f
all pre-date a29174e; every in-window row is `flag=on` matched=true with 0
errors/differences and no flag rollback or canary mismatch, and the windows
overlap supervisor update/restart records in runtime/logs/supervisor.log):
metrics `2026-12-26T23:00:26Z -> 2026-12-26T23:33:56Z` (2010s),
`2026-12-27T02:00:31Z -> 2026-12-27T02:36:36Z` (2165s) and
`2026-12-27T05:00:35Z -> 2026-12-27T05:43:08Z` (2553s); panel static
`2026-12-26T23:01:25Z -> 2026-12-26T23:34:23Z` (1978s),
`2026-12-27T02:02:10Z -> 2026-12-27T02:36:53Z` (2083s) and
`2026-12-27T05:01:32Z -> 2026-12-27T05:43:37Z` (2525s). One further metrics
window, `2026-12-27T06:00:42Z -> 2026-12-27T07:25:17Z` (5075s), is attributed
in run_179836040185237bd08 (#1699): after a29174e the off-loop
`sched_metrics_v2_shadow` job exceeded its 600s `AGENTS_SCHED_JOB_TIMEOUT` on
four slots during a 06:15-07:25Z host/DB contention window and was killed; the
07:15Z slot completed at 07:25:17Z. All five v2 flags stayed on and every row
is `flag=on`, `matched=true` with 0 errors (no canary mismatch); it is a
post-a29174e scheduler-job deadline defect fixed by the per-job 840s deadline
in #1699, and only this exact observed window is waived.
A second metrics window, `2026-12-27T13:00:24Z -> 2026-12-27T13:52:18Z`
(3114s), is attributed in run_1798382869696d7e448: the 13:15:31Z and 13:30:19Z
`sched_metrics_v2_shadow` slots each ran past the 840s per-job deadline and
were killed at 13:29:46Z and 13:44:21Z (runtime/logs/supervisor.log
309103-309104) while a long read transaction held the WAL read-mark and the
job's unbounded busy-retry waited; the 13:45:20Z slot completed at 13:52:18Z.
All five v2 flags stayed on and every row is `flag=on`, `matched=true` with 0
errors. `metrics_shadow` now bounds its connect/audit waits and snapshot
read-mark wait inside the deadline and still appends a row on timeout; only
this exact observed window is waived.
Two further metrics windows follow the same exact-pair rule. The pre-deploy
`2026-12-27T15:15:25Z -> 2026-12-27T15:51:51Z` gap (2186s): the 15:30:39Z
`sched_metrics_v2_shadow` slot ran on build 0c97ac1 and was killed at 15:44:52Z
after 842.9s (`runtime/logs/supervisor.log` line 309121) with no row; the 15:45:36Z
retry on deployed bdd38f5 logged its row at 15:51:51Z. The post-deploy
`2026-12-27T16:00:23Z -> 2026-12-27T16:45:28Z` gap (2705s): the 16:18:40Z slot
dispatch (delayed by database-is-locked loop errors at 16:16-16:18Z) was
killed by `schedule.timeout` at 16:33:10Z after 859.9s with no row, and the
16:45:23Z dispatch logged its row at 16:45:28Z; all rows in both windows are
`flag=on`, `matched=true` with 0 errors, and the post-deploy timeout is
tracked as a residual bounded-wait follow-up. Durable fix: zero-LLM
jobs now run off the main loop via `scheduler.BackgroundJobs` with `next_run`
advanced before launch and a 600s deadline (`AGENTS_SCHED_JOB_TIMEOUT`), the
`idx_events_type_run` index removes the full events scans, periodic selfcheck
runs in a daemon thread, and `check_actions_policy.py` bounds its git probes
with a 30s timeout. The Step 4 script and `track4_onweek.py` waive the sixteen
exact intervals in `KNOWN_STALL_GAPS` (`track4_onweek.py:223-244`; eleven
metrics_v2 and five panel_static_v2, reported under `coverage.waived_gaps`);
the Step 4 gate re-run must still show zero unwaived gaps >30m and any new gap
still fails.
Three later 2026-12-29 windows are waived in `KNOWN_STALL_GAPS` under the
same exact-pair rule (main rulings on the 2026-12-29 Track 4 reports). The
`2026-12-29T14:45:23Z -> 2026-12-29T15:15:24Z` metrics_v2 gap (1801s) is a
deploy/config-version-skew scheduler failure: the 15:00Z
`sched_metrics_v2_shadow` slot ran while supervisor build a16cf4e was older
than the shared checkout 996aa8c, exited 1 after 2.2s with a `ConfigError`
(`projects.minecraft.services[0] has unknown keys: port`, optional `port` added
by PR #1830 / 996aa8c), and produced no row; deploy activated 996aa8c at
15:02:32Z, the supervisor restarted on it at 15:02:44Z and the next slot
(15:15:24Z) logged matched=true (every post-flip row `flag=on`/`matched=true`,
0 errors). The `2026-12-29T21:30:26Z -> 2026-12-29T22:00:26Z` metrics_v2 pair
(1800s) and `2026-12-29T21:31:25Z -> 2026-12-29T22:01:26Z` panel_static_v2 pair
(1801s) are the same config-skew class from the host-local `project-repos` map
(`chess-trainer` added before registry PR #1842 (2f6ab78) merged at
21:59:06Z and deployed at 22:01:28Z/22:03:46Z): the 21:45:21Z and 21:46:26Z
slots exited 1 with `ConfigError runtime/config/project-repos.json: unknown
project 'chess-trainer'`; every other row in both windows is `flag=on`,
`matched=true` with 0 errors and 0 differences. The durable fix makes an
unknown host-map slug a warning instead of a ConfigError
(`config.py:_apply_host_project_repos` at `config.py:2109-2146`), so a future
registration cannot repeat the skew. Only these exact observed pairs are
waived; any new gap >30m still fails.
Exact-signature false-positive rows are waived by main rulings on the G4
condition-1 triage under the same literal-canary policy (blocks are still
compared; flags and thresholds unchanged): the Step 4 script's
`KNOWN_CANARY_FALSE_POSITIVES` and `track4_onweek.py`'s
`KNOWN_CANARY_FALSE_POSITIVES` (`track4_onweek.py:285-323`) match only the
exact timestamp plus observed signature (`flag`, `matched`, `error` and
`changed_blocks` for metrics_v2; `flag`, `matched`, `error` and `differences`
for panel_static_v2). `2026-12-27T23:27:28Z` is the snapshot-deadline
LockTimeoutError row (dispatched 23:15:22Z, row appended 23:27:29Z = 726.5s vs
`SNAPSHOT_BUDGET_SECONDS` 720 at `metrics_shadow.py:69-73`; legacy raised at
the deadline so v2 never ran, legacy_bytes=v2_bytes=0, empty sha256 digests,
changed_blocks=[], divergence impossible; recovery slots 23:30:21Z->23:34:56Z
and 23:45:24Z matched=true). `2026-12-28T05:00:25Z` is the deliverables
filesystem race: `deliverables()` (`metrics_shared.py:1822-1851`) read
`runtime/out/*/merge-intent.jsonl` and `shared/artifacts/**/meta.json` outside
the SQLite read transaction, and
`runtime/out/run_17984338596287530fa/merge-intent.jsonl` recorded
Qwarkster/towerrpg#4 at 2026-12-28T05:00:22Z (dispatch 05:00:20Z), so legacy
counted 101 merges and v2 102 (equal bytes 595463, differing sha256). Durable
fix in `metrics_shadow.build_record` (`metrics_shadow.py:145-232`): the
filesystem-derived deliverables inputs are captured once per snapshot pair
before both legacy and v2 renders (`freeze_deliverables` at
`metrics_shared.py:1815-1819`) and the same frozen inputs are passed to both
snapshot implementations, so concurrent merges cannot produce an unmatched
pair again. `2026-12-31T23:00:24Z` is the clock-stability false positive from
#1953 (926c230): clock-reading helpers such as `metrics_shared.cancellations`
recomputed `since` from each snapshot's own `db.utcnow()`, so in the
sequential legacy-then-v2 dual read two messages cancelled at
2026-12-24T23:00:22Z (exactly 7 days before the row) entered legacy
cancellations only (`flag=on`, `matched=false`, `error=""`,
`changed_blocks=("cancellations",)`); the fix freezes one snapshot clock in
`metrics_shadow.build_record` and threads it through both snapshots and the
shared helpers. The eight `panel_static_v2` rows
`2026-12-28T16:16:25Z`, `16:31:25Z`, `16:46:25Z`, `17:01:24Z`, `17:16:24Z`,
`17:31:25Z`, `17:46:26Z`, `18:01:25Z` (`PANEL_STATIC_V2_WAIVED_TS`,
`track4_onweek.py:275-284`; `flag=on`, `matched=false`, `error=""`,
`differences=("script",)`) are waived by the main ruling recorded in the
2026-12-28T17:50Z journal note under G2 of
`docs/rewrite-track4-lift-decision-packet.md:16`: PR #1786 (d6d15a0) added
the `run.validating`/`run.repairing` branches only to the legacy
`static/index.html` before the split panel JS fix in #1793 (9552011, merged
2026-12-28T17:58:35Z; the canary matched=true again from 18:16:25Z).
Gate-day 659-row metrics_v2 coverage waiver (pre-authorized by main ruling
`main.track4-gate-pregate-coverage-ruling-2026-12-31`, recorded as DATA only
at gate time): default-off while no record is recorded. A literal waiver
record in a shared fact key matching prefix `rewrite.g2` (e.g.
`rewrite.g2.waiver-2027-01-01`, newest matching key last-wins) or in
`runtime/usage/track4_lift/g2_waiver.json` carries `stage=metrics_v2`,
`gate=G2`, `ruling`, `rows=659`, `slots=672`, `min_rows=660`, `min_ratio=0.98`,
`env_mode=post_closeout` and `panel_stage=panel_static_v2`; the record date
must be at/after the 2027-01-01T13:04:05Z gate clock and not future-dated, and
hedged/prospective wording or conflicting fields reject it fail-closed
(`_validate_coverage_waiver_record` `track4_onweek.py:934-964`,
`_data_coverage_waiver` `:1022-1166`, `_apply_coverage_waiver` `:1197-1295`).
It applies only in the full-week window (`min_rows=660`), when rows == 659
(ratio 0.9807 >= min_ratio), `gap_ok`/`first_ok`/`last_ok` hold, 0 unwaived
error/unmatched rows, all five v2 flags are `on`, env mode is `post_closeout`
with `sha256_ok=true` (`e998e9b1...` pre-retirement, `ddd7eb80...`
post-retirement) and `panel_static_v2` is ok; any other condition (658 rows,
duplicates, a new gap, an unmatched/error row, panel not ok, a flag off,
expansion mode, stale/invalid record) fails closed with
`canary_coverage_low:metrics_v2`. The Step 4 script mirrors the same reader,
validator and conditions and prints `metrics_v2-coverage-waiver` when a
waiver is applied or rejected.
Also probe the live web on-path once:

```
curl -s --max-time 5 http://127.0.0.1:8787/ | grep -c '/static/panel/'   # >= 8 asset refs
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8787/static/panel/panel.css  # 200
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8787/static/index.html      # 404
curl -s -o /dev/null -w '%{http_code}\n' 'http://127.0.0.1:8787/api/metrics?days=1'   # 200
```

### Step 5: unexpected fallback-to-legacy and exception check

Each of the four supervisor routers still returns the legacy answer on a v2
exception in `on` mode: `guard_router.py:91-102` (with `guard-tool.py:572-575`
recording router-level exceptions), `prompt_router.py:136-147`,
`runner_router.py:118-130` and `metrics_router.py:112-121`. Every fallback is
now recorded before the legacy answer is returned by
`shadow.record_router_fallback` (`shadow.py:118`), which appends one bounded
keys-and-exception-class-only JSONL row (`stage: "router_fallback"`,
`event: "on_fallback"`, `router`, `shadow_stage`, `error`, and
`agent`/`message_id`/`run_id`/`op` when available; never prompt, event, result
or metric payloads) to `runtime/usage/shadow/router_fallback.jsonl`. The gate
measures falls directly: rows with `ts >= 2026-12-25T13:04:05Z` must be 0, or
every row must be explained and matched to a recorded cause before retirement.

Enforced by `track4_onweek.py` since 2026-12-27 (pre-retirement slice
`msg_1798375035467264eec`): the recurring 6h `sched_track4_onweek_health` job
and the 2027-01-01T13:15Z `sched_track4_retirement_verify` gate now run the
same window checks automatically. The job reads
`runtime/usage/shadow/router_fallback.jsonl` via
`shadow.shadow_log_path(home, shadow.STAGE_ROUTER_FALLBACK)` and streams
`runtime/logs/supervisor.log` line by line with the same `[YYYY-MM-DDTHH:MM:SSZ]`
window logic as the script below. The keys-and-hashes-only report carries a
`fallback` field (`log`, `present`, `rows`, `rows_since_flip`, `undated_rows`,
`window_start`, `last_ts`, `sha256`, `ok`) and a `supervisor` field (`log`,
`present`, `bytes_scanned`, `lines_scanned`, `window_start`, `in_window`,
`tracebacks_since_flip`, `first_ts`, `last_ts`, `sha256`, `ok`), never raw
log lines, error text or message/agent payloads. Drift tokens (each makes
`eligible=false`): `router_fallback:<N>` for N post-flip rows,
`router_fallback_undated` for a row with no parseable `ts`,
`supervisor_traceback:<N>` for N post-flip `Traceback` lines, and
`supervisor_log_missing` when the log is absent (the gate must not pass
without that evidence). The script below remains the manual cross-check and
triage path because it also prints the row/line detail the automated report
omits by design:

```
# on-mode fallback signal: zero router_fallback rows since the flip
python3 - <<'PY'
from pathlib import Path
import json, sys
start = "2026-12-25T13:04:05Z"
path = Path("runtime/usage/shadow/router_fallback.jsonl")
rows = []
if path.is_file():
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict) and str(row.get("ts") or "") >= start:
            rows.append(row)
ok = not rows
if ok:
    print("PASS router-fallback-0")
else:
    print(f"FAIL router-fallback={len(rows)}: " + "; ".join(
        f"{r.get('ts')} {r.get('router')} {r.get('error')}" for r in rows[-5:]))
sys.exit(0 if ok else 1)
PY
# equivalent read-only grep: count fallback rows (must be 0, or each explained)
grep -c '"event": "on_fallback"' runtime/usage/shadow/router_fallback.jsonl 2>/dev/null || true
# zero supervisor tracebacks from the flip to the gate
python3 - <<'PY'
from pathlib import Path
import re, sys
start = "2026-12-25T13:04:05Z"
bad = []
in_window = False
for line in Path("runtime/logs/supervisor.log").read_text().splitlines():
    m = re.match(r"\[(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ)\]", line)
    if m and m.group(1) >= start:
        in_window = True
    if in_window and "Traceback" in line:
        bad.append(line[:160])
ok = in_window and not bad
print("PASS fallback-tracebacks" if ok else "FAIL fallback-tracebacks: " + ("; ".join(bad) or "no post-flip log lines found"))
sys.exit(0 if ok else 1)
PY
# no router/fallback error text in recent logs (bounded)
grep -nE 'guard_router|prompt_router|runner_router|metrics_router' runtime/logs/supervisor.log | tail -5 || true
./agentsctl health --json --no-panel
```

PASS: zero `router_fallback` rows with `ts >= 2026-12-25T13:04:05Z` (or every
row explained and matched to a recorded cause), zero tracebacks/timestamped
exceptions in the window (observed 0 at this pass); no `AGENTS_..._V2`
off/shadow value in any restart; canaries and shadow-freeze checks in Step 4
pass. Any `router_fallback` row or router exception is a fall to triage: FAIL
and record the router, exception class and count from the signal (the legacy
answer is unchanged, so a matched explanation does not block retirement, but
an unexplained row does).

### Step 6: expansion window close-out dependency (before the gate)

After 2026-12-31T03:15Z, before claiming the gate:

```
grep -n AGENTS_EXPANSION_PROFILE copilot.env || true
python3 -c "import sys,json; sys.path.insert(0,'system'); from agentsctl import expansion_profile as ep; print(json.dumps(ep.compare('/home/user/projects/agents', since='2026-12-24T03:15:00Z', until='2026-12-31T03:15:00Z'), indent=2))"
```

After the post-close restart completes, run the on-week gate job:

```
./agentsctl track4 onweek --json
```

PASS: `sched_expansion_week_verify` (2026-12-31T03:30Z) closed out the window
and its after row is recorded in `docs/behaviour-contract.md` sec 14 and the
Track 4 audits (no longer `**After row: pending**`; `track4_onweek` reports
expansion status `verified`, not `missing`/`awaiting_verify`); `ep.compare(...)`
shows expansion runs > 0 with the baseline-vs-expansion numbers recorded; the
`AGENTS_EXPANSION_PROFILE` line is gone; the post-close `copilot.env` sha is
`e998e9b1...` before the retirement PR (post-retirement `ddd7eb80...` after
the five v2 flags are removed) with `env.sha_mode=post_closeout`,
`env.expected_mode=post_closeout` and `env.sha256_ok=true` (strict time-bound
check at `track4_onweek.py:121-128,275-284,413-426,597-649`), and drift contains neither
`expansion_profile_still_set` nor `copilot_env_sha_mismatch`; all five
`AGENTS_*_V2` flags are still `on` with clock starts unchanged
(2026-12-25T13:04:05Z, panel 13:04:03Z) and the canary/flag checks in Steps
1 and 4 still pass (the post-close restart did not reset the clock).
Post-restart canary rows continue `flag=on`, `matched=true` with zero errors
and no >30m unwaived gap. Any `expansion_profile_still_set`, sha mismatch,
flag off/shadow, coverage/canary gap or stale edge is FAIL: record the exact
drift and list it to `main`. If the comparison has expansion runs = 0 or
close-out is unrecorded, treat the gate as not met (report `needs_input` to
`main`), not as green.

### Step 7: report and handoff

Report to `main` with `next_actions` type `report`, subject
`Track 4 retirement parity re-audit 2027-01-01` (or the run date): per-flag
PASS/FAIL, Step 1 flag/env/live-start continuity and sha, Step 2 test counts,
Step 3 differential counts and manifest, Step 4 canary row counts/gaps and
shadow-freeze results, Step 5 fallback scan (the `fallback` fields
`present`/`rows`/`rows_since_flip`/`undated_rows`/`last_ts` and the
`supervisor` fields `present`/`lines_scanned`/`tracebacks_since_flip`/
`first_ts`/`last_ts` from the Step 0 and scheduled 13:15Z `track4 onweek`
reports) and named risk, Step 6 expansion
close-out status, the Step 0 `track4 onweek` report and the scheduled 13:15Z
tick report, and the Step 0 freeze check. If the re-run is dispatched
later than 2027-01-01T13:04:05Z, also confirm the current env still has the
five flags `on` (Step 1); the Step 4 window remains the fixed seven-day gate
interval 2026-12-25T13:04:05Z..2027-01-01T13:04:05Z. Retirement PR / freeze flip is
eligible only when this report is PASS and `ops` retirement re-audit
(`docs/rewrite-retirement-audit.md` sec 4) is also green; then `main`/`ops`
set `rewrite.freeze` `active=false` under a separate eligible record and the
retirement PR applies the per-flag splits in section 3.

## 6. Named risks and pre-retirement follow-ups

1. On-mode fallback (signal added pre-retirement): all four supervisor routers
   still return the legacy answer on a v2 exception (`guard_router.py:91-102`
   with `guard-tool.py:572-575`, `prompt_router.py:136-147`,
   `runner_router.py:118-130`, `metrics_router.py:112-121`), but each now
   records the fall via `shadow.record_router_fallback` (`shadow.py:118`) to
   `runtime/usage/shadow/router_fallback.jsonl` (bounded keys and exception
   class only: `router`, `shadow_stage`, `error`, identifiers). Step 5's gate
   counts rows since the flip: 0, or every row explained and matched to a
   recorded cause before retirement. As of 2026-12-27 (pre-retirement slice
   `msg_1798375035467264eec`) the check is auto-enforced by
   `track4_onweek.py` in both the 6h `sched_track4_onweek_health` job and the
   2027-01-01T13:15Z `sched_track4_retirement_verify` gate: post-flip rows
   emit `router_fallback:<N>`, undated rows `router_fallback_undated`,
   post-flip `supervisor.log` tracebacks `supervisor_traceback:<N>` and a
   missing log `supervisor_log_missing`, each making `eligible=false`. An
   explained `router_fallback` row still requires triage to the named cause
   before retirement, not a silent pass. The record is a signal, not a fix;
   the legacy answer is unchanged.
2. Test env isolation: fixed. The four env-assumption assertions
   (`test_metrics_v2.py:365-366,460-462`, `test_expansion_profile.py:59,82`) now pass
   explicit empty envs or clear the flag with `mock.patch.dict` under test, so
   the suite passes both with the live flags exported and with the env unset.
3. Pre-retirement half closed: `project_report.py:253` now routes through
   `metrics_router.snapshot`, so `./agentsctl report --project <slug>` follows
   `AGENTS_METRICS_V2` (`test_project_report.py` covers off/unset, on, shadow
   and on-mode fallback). The #1726 split moved the shared helpers/constants and
   rendering to `metrics_shared.py` and re-pointed `metrics_v2.py:22-62` and the
   other importers; the remaining retirement-PR item is to delete the legacy
   `snapshot` (`metrics.py:273-1106`) and the flag/fallback.
4. Panel retirement touches `web.py:42-43` (import-time legacy read),
   `panel_shadow.py:267,278`, `panel_drift.py:29,98-101`,
   `selfcheck.py:273-288`, `test_panel_split.py:66` and
   `test_static_index.py:23`; those must change together with deleting
   `static/index.html`. Change plan recorded in
   `docs/rewrite-retirement-audit.md` sec 6 (inventory at `6f52e90`,
   2026-12-27); not fixed or deleted until the retirement PR lands.
5. Doc/contract drift in sec 13 and `panel_router.py` — fixed 2026-12-27
   (docs-only pre-retirement slice msg_1798365866735acbf89): the sec 13 asset
   list now lists the split assets at `docs/behaviour-contract.md:927-929`
   (the whitelist at `panel_router.py:32-43` has ten including
   `panel-links.js`, which the contract list does not yet include); the stale
   `web.py:886` citations were replaced with the `web.py:1095-1100` routes and
   `metrics_router.snapshot` at `web.py:1421`; the `panel_router.py`
   docstring now states `/static/index.html` is served only in the
   off/rollback branch and 404 with the flag `on` (live since
   2026-12-25T13:04:03Z) while legacy shadow/drift tooling still reads the
   file on disk. Closed pre-retirement; no retirement-PR work remains here
   (the contract asset-list catch-up is a docs follow-up).
6. `schedules.json` canary notes `:104` and `:114` (were `:92` and `:102`, and `:80`/`:90` before that before the 2026-12-27/30 schedule rows shifted the file) and the 2026-12-25 verifier
   bodies still say flags stay off; the new on-week rows are accurate. Ops
   owns schedules and should refresh the stale notes with the retirement PR.
   Change plan and exact replacement wording recorded in
   `docs/rewrite-retirement-audit.md` sec 6 (inventory at `6f52e90`,
   2026-12-27); not fixed or deleted until the retirement PR lands.
7. On-week gate vs close-out: reconciled 2026-12-26. `track4_onweek.py:121-128`
   expects the 1.0.129-base pair `044b4d58...` (expansion line present) /
   `ddd7eb80...` (post-retirement post-closeout after
   `sched_expansion_week_verify` removes only the `AGENTS_EXPANSION_PROFILE`
   line at 2026-12-31T03:30Z and the retirement PR removes the five v2 flags;
   `e998e9b1...` was the post-closeout value before the retirement PR), so
   the 6h health job and the 2027-01-01T13:15Z retirement tick no longer flag the documented
   close-out as drift. The earlier 1.0.120-base pair `33e053a5...` /
   `eee587d0...` observed at this pass is superseded by the 2026-12-26T02:46:54Z
   operator CLI-bin edit (no flag changed; clock start unchanged;
   `docs/rewrite-retirement-audit.md` sec 5). #1640 also added the full-week
   660-row/cadence canary coverage thresholds to the job, so the Step 4 script
   is no longer the only check.
8. Expansion close-out (2026-12-31T03:30Z) must preserve the five v2 flags on
   the restart, or the seven-day clock resets; re-check after the restart.
   `track4_onweek.py:121-128,275-284,413-426,597-649` now enforces a time-bound env mode: before
   `EXPANSION_VERIFY_AT` (2026-12-31T03:30:00Z) the `AGENTS_EXPANSION_PROFILE`
   line must be present with its profile value and sha256 `044b4d58...`, and
   at/after it the line must be absent/off with sha256 `e998e9b1...` before
   the retirement PR (`ddd7eb80...` post-retirement after the five v2 flags
   are removed)
   regardless of the recorded after row (explicit
   `expansion_profile_still_set` / `expansion_profile_missing_before_closeout`
   drift markers, not only `copilot_env_sha_mismatch`).
   `sched_expansion_week_verify` step 7 runs `./agentsctl track4 onweek --json`
   after the post-close restart and requires `env.sha_mode=post_closeout`,
   five flags `on` with unchanged clock starts, `expansion.status=verified`
   and canary continuity, finishing `needs_input` on any drift instead of
   claiming a clean close-out.
9. No live differential during the on-week for guard/prompt/runner (shadow
   logs stop at `on`); the gate relies on the pre-flip soak, the per-flag
   suites and the Step 3 corpus differentials at 2027-01-01, while metrics and
   panel keep 15m live differential canaries (`flag=on` rows). If `main`
   requires live on-week guard/prompt/runner differential, schedule a bounded
   shadow/corpus run during the week.
   Re-verified on-week (bounded read-only Step 3 run at head `bd7f272`,
   2026-12-27, all five v2 flags `on`; `msg_1798369564274347d2a`): guard
   `compared=55133 differences=0` (5 tests OK, no skip), prompt replay
   `compared=2202 identical=2202 differences=0` (7 tests OK, 0 skipped;
   baseline 2,202 cases, 61 skipped records), `./agentsctl corpus verify`
   exit 0 (`ok=true`, `max_age_days=8`, corpus manifest
   `f28dbb82910f9d3b0fb2df49b0e5ba8e8532a0d770a7d65cf3ad70987eb23972`,
   `data_through=2026-12-26T10:33:33.963Z`, window
   2026-12-19T10:32Z..2026-12-26T10:33Z, guard 55,133 / prompt 2,263 / result
   1,630 records; prompt baseline 2,202, result compared 1,630, all
   `differences=0 unclassified=0 verdict=pass`, harness gate pass; the prompt
   recorded-comparison 2,186 differences are historical transcript drift
   classified under named sec 5 rules, unclassified=0). Fresh,
   non-stale corpus, difference=0 and compared > 0, so this closes the
   point-in-time on-week corpus differential gap; there is still no live
   shadow log for guard/prompt/runner during the on-week, and the 2027-01-01
   gate re-runs Step 3 on the then-current manifest. Supersedes the pre-flip
   counts (guard 45,230, prompt 2,009, manifest `fa4d7d63...`).

## 7. Acceptance evidence index

- Each of the five flags has an explicit on-path verdict and named risks:
  section 1 table and sections 3.1-3.5, with contract section and path:line
  for every live legacy dependency.
- Repeatable 2027-01-01 procedure with commands and pass/fail thresholds:
  section 5 Steps 0-7 (machine-checkable canary/shadow script in Step 4,
  differentials in Step 3, regression suites in Step 2).
- Live observation at this pass and test results: section 4; evidence files:
  `copilot.env` lines 37-43, `runtime/logs/supervisor.log` lines 307039,307054-307056,
  `runtime/process.json`, `runtime/web.json`,
  `runtime/usage/shadow/metrics_v2.jsonl`,
  `runtime/usage/shadow/panel_static_v2.jsonl`,
  `runtime/usage/shadow/guard_engine_v2.jsonl`,
  `runtime/usage/shadow/prompt_builder_v2.jsonl`,
  `runtime/usage/shadow/runner_stages_v2.jsonl`,
  `runtime/usage/shadow/expansion_profile.jsonl`,
  `runtime/usage/shadow/expansion_profile.window.json`,
  `runtime/usage/track4_onweek/report.json` (written by the on-week job),
  `system/agentsctl/track4_onweek.py`, `system/config/schedules.json:176-198`,
  `docs/rewrite-retirement-audit.md` sec 4 and sec 5,
  `docs/rewrite-si-loop-readiness-audit.md` sec 1.
- On-week Step 3 re-verification at head `bd7f272` (2026-12-27):
  `runtime/corpus/manifest.json` (`f28dbb82...`, data through
  2026-12-26T10:33:33.963Z), guard differential `compared=55133
  differences=0`, prompt replay `compared=2202 identical=2202
  differences=0`, `./agentsctl corpus verify --json` exit 0 (harness gate
  pass).
- Mid-week Step 5/Step 4 evidence at head `76cf4b7` (2026-12-27T12:13Z):
  sec 4a — 0 `router_fallback` rows since the flip (file absent), 0 post-flip
  supervisor tracebacks, four live web probes pass, partial-window canaries
  183/183 metrics and 186/186 panel `flag=on`/`matched=true` with 0 errors,
  and `system/tests/test_router_fallback.py` 14 tests green.
- Step 5 automation read-only check at base `3b33886` (2026-12-27T12:43Z):
  sec 4a addendum — `fallback.present=false`/`rows_since_flip=0`,
  `supervisor.tracebacks_since_flip=0` (309,092 lines scanned), drift only
  `canary_coverage_low:metrics_v2`; `test_track4_onweek` 25 tests green and
  `test_track4_onweek`+`test_deviation` 212 tests OK with the live flags
  exported and with them unset.
- Step 2 on-path regression suites at head `0c97ac1` (2026-12-27,
  `msg_17983794098135d4b83`): sec 4a addendum — suite list refreshed with
  `test_router_fallback` (14, #1708) and `test_project_report` (12, #1704);
  464 tests OK, 0 failures/errors, 0 skipped both with the live
  `copilot.env` lines 37-43 flags exported and with all six flags unset;
  `TMPDIR=/tmp python3 -m unittest system.tests.test_deviation` 187 tests OK
  in both env states.
- Base note: audited at remote `origin/main` `eb6b0ae` (PR #1636 merged the
  on-week gate job and dated schedules after the local checkout's `a9dabe3`);
  the worktree branch was reset onto `eb6b0ae` before this file was committed.
- Scope respected: docs-only addition of this file; no flag, `copilot.env`,
  `org.json`, schedule, `rewrite.freeze`, SI row or old module changed; the
  existing Track 4 audit docs were not edited.

## 8. Gate-day G4 reviewer dispatch (`Trigger:` line required, added 2026-12-29 at `45d614a`)

`main` dispatches (or the armed 13:18Z one-shot `sched_track4_g4_dispatch`) the G4
independent parity audit to `reviewer` after the 2027-01-01T13:15Z tick report (`docs/rewrite-track4-lift-decision-packet.md:45`,
`docs/rewrite-si-reenable-runbook.md:18`). The section spans `:2094-2153`
(`:2119-2130` skeleton; `Trigger: risk:cutover` at `:2125`); the 2026-12-29
addition was `:1426-1465` (`:1449-1460` skeleton) at `45d614a`. A `task` addressed to `reviewer` is a
review dispatch (`system/agentsctl/inbox.py:1062-1078`), so `inbox.enqueue` calls
`_review_trigger` (`system/agentsctl/inbox.py:1171-1211`) and cancels the
message at enqueue with `code=review_trigger` when it cites no trigger
(`system/agentsctl/inbox.py:1456-1479`). The trigger is a `Trigger:` line in the
subject or body (`system/agentsctl/preflight.py:55-57`, `:352-384`); the valid
risk classes are at `system/agentsctl/preflight.py:45-52` and the policy is
`org/ROLES.md:48-54`. Precedent 2026-12-29T01:27Z: the TowerRPG Phase 2
exit-verification reviewer task `msg_17985045913264187e7` was cancelled at
enqueue for citing no `Trigger:` line, while `msg_17984959335829b62c9` passed
by citing `Trigger: human request ... risk:cutover`
(`agents/main/memory/journal/2026-12-29.md` lines 124).

The 2027-01-01 Track 4 retirement gate is a cut-over and is framed by the human
option-C decision `msg_17979008016207e7298` (`docs/behaviour-contract.md:643-652`),
so `Trigger: risk:cutover` is the primary form (`Trigger: human request` is also
accepted). Paste-ready `next_actions` skeleton (used by the armed one-shot `sched_track4_g4_dispatch`
and the manual `main` -> `reviewer` fallback; `project` is the action-level field):

```text
to: reviewer
type: task
project: agents
subject: Track 4 retirement parity re-audit 2027-01-01
body:
Trigger: risk:cutover

G4 reviewer parity audit for the Track 4 retirement gate (2027-01-01). Dispatch required by G4 (docs/rewrite-si-reenable-runbook.md:18; docs/rewrite-track4-lift-decision-packet.md:18) and authorized under the human option-C freeze decision msg_17979008016207e7298 (docs/behaviour-contract.md:643-652); no new human approval is needed (docs/rewrite-track4-lift-decision-packet.md:54-58).
Run the parity-audit procedure in docs/rewrite-parity-audit-readiness.md sec 5 Steps 0-7 (docs/rewrite-parity-audit-readiness.md:717-1930) at/after 2027-01-01T13:04:05Z (panel 13:04:03Z), after reviewing the 13:15Z sched_track4_retirement_verify tick report in runtime/usage/track4_onweek/report.json.
Send the Step 7 report stanza to main as next_actions type report, subject Track 4 retirement parity re-audit 2027-01-01, using the paste-ready stanza at docs/rewrite-track4-parity-audit-step7-report-rehearsal-2026-12-28.md:148-181 (PASS checks :183-199; GO/NO-GO wording :200-249). This audit is read-only: do not flip any flag or edit copilot.env, do not write rewrite.freeze, do not merge, open a PR or deploy, and do not restart or update. Dispatched by the 2027-01-01T13:18Z gate-day one-shot schedule sched_track4_g4_dispatch (docs/rewrite-parity-audit-readiness.md sec 8 :2094-2153; docs/rewrite-track4-lift-day-operator-guide.md step 5a).
```

After the reviewer sends the Step 7 report to `main`, `main` records the G4 verdict as the shared fact `rewrite.g4.parity-verdict-2027-01-01` (`./agentsctl memory write --agent main --scope shared --key rewrite.g4.parity-verdict-2027-01-01 --value 'verdict=green; gate=G4; ...'`; procedure `docs/rewrite-si-reenable-runbook.md` sec 1, "Recording G4 and G5 verdicts") so `./agentsctl track4 onweek --json` reports `lift_gates.gates.G4.status=go` (the reviewer task itself must still carry the `Trigger: risk:cutover` line above).

Keep the `Trigger: risk:cutover` line when re-sending: a cancelled dispatch runs
no work and must be re-sent with the line (TowerRPG precedent above).

Armed 2027-01-01 one-shot: `sched_track4_g4_dispatch`
(`system/config/schedules.json:393-408`; `reviewer`, home, UTC, `cron: 18 13 1 1 *`,
2027-01-01 UTC guard, outside window, type task, priority high, project `agents`,
subject `Track 4 retirement parity re-audit 2027-01-01`) fires 2027-01-01T13:18Z,
after the 13:15Z `sched_track4_retirement_verify` tick writes
`runtime/usage/track4_onweek/report.json` and before the 13:20Z
`sched_track4_g5_reaudit`, and enqueues the paste-ready skeleton above (leading
`Trigger: risk:cutover` line kept, else `inbox.enqueue` cancels it with
`code=review_trigger`). Named in `docs/rewrite-track4-lift-day-operator-guide.md`
step 5a and `docs/rewrite-si-reenable-runbook.md` G4 row (`:18`) and "Recording
G4 and G5 verdicts" (`:25-56`).

When `sched_track4_g4_dispatch` is armed, `main` does NOT send a second manual
G4 task. Manual `main` -> `reviewer` dispatch (same skeleton, `Trigger:
risk:cutover` line kept) is the fallback only if the one-shot missed or was
cancelled at enqueue: check `./agentsctl ls` for a cancelled `reviewer` row
with `code=review_trigger`.
