# Track 4 retirement-readiness parity audit (pre-retirement pass)

Status: read-only parity-audit readiness slice for the Track 4 retirement gate,
owner `reviewer`, 2026-12-25 at `origin/main` `eb6b0ae` (audited source and runtime
evidence observed 2026-12-25T15:15Z-16:17Z). This document changes no flag,
`copilot.env`, `system/config/org.json`, `system/config/schedules.json`,
`rewrite.freeze`, SI row or old module, and does not edit
`docs/rewrite-retirement-audit.md` or `docs/rewrite-si-loop-readiness-audit.md`.
Updated 2026-12-26 for the operator CLI-bin edit (`AGENTS_COPILOT_BIN`
1.0.120 -> 1.0.129 at 2026-12-26T02:46:54Z): current `copilot.env` sha256 is
`044b4d58...` (post-close-out base `e998e9b1...`), superseding the
`33e053a5...` / `eee587d0...` 1.0.120-base pair observed at this pass; no flag
or clock start changed (`docs/rewrite-retirement-audit.md` sec 5).

Contract: `docs/behaviour-contract.md` sec 3 (guard rules/hooks), sec 5
(prompt builder and runner stages), sec 6 (schedules), sec 13 (panel/metrics)
and sec 14 (expansion profile). Gate inputs:
`docs/rewrite-retirement-audit.md` sec 1-4,
`docs/rewrite-si-loop-readiness-audit.md` sec 1,
`docs/rewrite-module-map.md`, `docs/rewrite-switch-runbook.md` sec 5-6.

Summary: all five Track 4 v2 flags are live `on` (`copilot.env:37-41`, mode 600,
sha256 `044b4d58...` on the 1.0.129 base; `33e053a5...` was observed at this
pass before the 2026-12-26T02:46:54Z operator CLI-bin edit;
`AGENTS_EXPANSION_PROFILE` at `copilot.env:43`). Each
flag's on-path routes to its v2 implementation and has an explicit verdict below:
guard PASS, prompt PASS, runner PASS, metrics PASS on the routed surfaces,
panel static PASS; every verdict carries a named retirement risk that the
retirement PR must handle before deleting an old file. The seven-day clock
started at observed live starts 2026-12-25T13:04:05Z (supervisor) and
13:04:03Z (web), so earliest eligibility is 2027-01-01T13:04:05Z (panel
2027-01-01T13:04:03Z); a later deploy restart at 14:10:41Z
(`runtime/logs/supervisor.log:307056`, build `00afdb0`) kept the flags on.
Post-flip live proof at this pass: metrics canary 13/13 `flag=on` `matched=true`
and panel canary 13/13 `flag=on` `matched=true`, 0 errors; the three shadow
logs stopped at 13:03:34Z / 12:47:38Z / 13:03:55Z. The merged on-week gate job
(`system/agentsctl/track4_onweek.py`, `./agentsctl track4 onweek --json`,
`docs/rewrite-retirement-audit.md` sec 4) reports `ok=false eligible=false
drift=[]` before eligibility with all five flags on, 13/13 canary rows per
stage and expansion pending; it now accepts the 1.0.129-base pair
`044b4d58...` / `e998e9b1...` so the 2026-12-31T03:30Z close-out env edit no
longer conflicts with it (sec 6 risk 7, reconciled 2026-12-26). Regression evidence at `eb6b0ae`: 397 targeted tests OK with the
flag env unset and the prompt corpus path set (362 v2/panel/guard/legacy-shell
tests plus 35 new on-week gate and freeze tests), guard corpus differential
45,230 compared / 0 differences, prompt differential replay 2,009/2,009
identical / 0 differences. Section 5 is the repeatable 2027-01-01 re-run
procedure with machine-checkable pass/fail thresholds.

Contract line-number drift: `docs/behaviour-contract.md` still cites older
builds at several points (for example `guard-tool.py:490` `_denial` is at
`:503`, `prompts.py:2829` `build_prompt` is at `:2832`, `web.py:886` metrics
routing is at `web.py:968`; contract sec 13 cites it at `:614` and `:785`).
All path:line evidence below is at `eb6b0ae`; the retirement PR should refresh
the contract traces in the same change that deletes old code.

## 1. Verdict summary

| Flag | On-path route | Parity verdict | Named retirement risk |
|---|---|---|---|
| `AGENTS_GUARD_ENGINE_V2` | `org.json:58-61` hook -> `guard-tool.py:2366-2384` -> `guard_router.py:77-109` -> `guard_rules.py:2572` | **PASS** (22 tests OK; corpus 45,230/0; pre-flip soak 9,327/9,326 matched + 1 waived) | `guard-tool.py` must stay as the hook host for approval/pending side effects (`:1524`, `:1575`, `:2389-2403`); legacy `evaluate` and duplicate approval matching remain; silent exception fallback `:2385-2386` |
| `AGENTS_PROMPT_BUILDER_V2` | `prompts.py:3602-3656` -> `prompt_router.py:105-134` -> `prompt_builder_v2.py:229` | **PASS** (10 tests OK; corpus replay byte-identical; pre-flip soak 252/252) | `prompts.py` still builds all blocks and the full legacy prompt before the router returns; `prompt_builder_v2.py:31` imports `CACHE_BREAKPOINT` from `prompts.py`; many live callers; silent fallback `prompt_router.py:131-134` |
| `AGENTS_RUNNER_STAGES_V2` | `runner.py:28` and 12 router call sites -> `runner_router.py:96-118` -> `runner_stages_v2.py` | **PASS** (10 tests OK; pre-flip soak 2,888/2,888) | `runner.py:8598` orchestration and `context_budget.py`/`result_guard.py`/`stop_policy.py` remain live; `runner_stages_legacy.py` imported at `runner_router.py:29` and used as silent fallback `:117-118` |
| `AGENTS_METRICS_V2` | `cli.py:9125-9136`, `web.py:968-970` -> `metrics_router.py:97-146` -> `metrics_v2.py:65` | **PASS on routed surfaces** (16 tests OK; canary 13/13 `flag=on` matched, 0 errors) | `project_report.py:252-253` calls legacy `metrics.snapshot` directly, bypassing the flag; `metrics_v2.py:22-56` imports ~40 helpers from `metrics.py`; many live callers; silent fallback `metrics_router.py:109-113` |
| `AGENTS_PANEL_STATIC_V2` | `web.py:668-682` -> `panel_router.py:45-99` serving `static/panel/` | **PASS** (22 panel tests OK; canary 13/13 `flag=on` matched; live `/` serves split assets, `/static/index.html` 404) | `web.py:41` reads `static/index.html` at import; `panel_shadow.py:267,278`, `panel_drift.py:29,98-101`, `selfcheck.py:270-288`, `test_panel_split.py:57` and `test_static_index.py:23` still depend on the legacy file; router docstring `:13` and contract sec 13 asset list drift |
| `AGENTS_EXPANSION_PROFILE` (trial, not a router) | read sites in sec 3.6 | **PASS as trial; window open, after row pending** (10 tests OK clean env; 379 expansion rows in window) | `sched_expansion_week_verify` (2026-12-31T03:30Z) must remove only its own env line and keep the five v2 flags `on`, otherwise the seven-day clock resets; removing the line changes `copilot.env` sha256 from `044b4d58...` to `e998e9b1...`, both accepted by `track4_onweek.py:73-74,173-180` |
| On-week gate (support; not a flag) | `track4_onweek.py:360-407`; `cli.py:9531-9555`; `scheduler.py:514-515`; schedules `:153-174` | **runs clean pre-eligibility** (`ok=false`, `drift=[]`, flags on, canary 13/13 per stage, expansion pending) | Expected `copilot.env` sha pair at `track4_onweek.py:73-74` is the 1.0.129 base `044b4d58...` / `e998e9b1...` (reconciled with the expansion close-out; supersedes the 1.0.120 base at this pass); canary coverage/gap thresholds are enforced by #1640 |

## 2. Method and limits

Read-only audit of the live `on` path at `eb6b0ae`: routing code inspection
against contract sec 3/5/6/13/14, targeted regression suites and corpus
differentials executed from the org checkout, and analysis of the live runtime
files under `runtime/usage/shadow/`, `runtime/logs/supervisor.log`,
`runtime/process.json` and `runtime/web.json`. This pass changed no code,
config, schedule, flag, freeze state or runtime DB. Sandbox limits inherited
from `docs/rewrite-retirement-audit.md:29-33`: host `/proc/<pid>/environ` and
the systemd user bus are not readable, `./agentsctl restart status` exits 3
`unknown_due_to_sandbox`, and live-env proof is the restart log/process records
plus the `flag=on` canary rows. The 397-test clean-env result and the corpus
differentials below are reproducible commands recorded in sec 5.

## 3. Per-flag on-path audit and legacy remnants

### 3.1 `AGENTS_GUARD_ENGINE_V2` (guard rules and hooks, contract sec 3)

On path: `system/config/org.json:54-61` wires `tool.pre` to
`python3 system/hooks/guard-tool.py`. `guard-tool.py:2366-2386`
(`_routed_evaluate`) reads `AGENTS_GUARD_ENGINE_V2`, sees `on`
(`ROUTER_MODES` at `:2360-2363`), imports `agentsctl.guard_router` (`:2382`) and
calls `guard_router.decide` (`:2384`). `guard_router.decide`
(`system/agentsctl/guard_router.py:77-109`) calls `guard_rules.evaluate`
(`system/agentsctl/guard_rules.py:2572`) with rules built by
`rules_from_config`/`_load_rules` (`:396-494`) and the expansion profile
(`:382-394`). The v2 engine covers the sec 3 rule list in `RULES` (`:2343`),
`PRE_BASH_RULES` (`:2289`) and `POST_BASH_READ_RULES` (`:2322`), with read
routing (`guard_routed`) and the pure one-shot approval matcher
`approval_decision` (`:2462`). The engine is side-effect free by contract
(`:2572-2577`).

What remains live in the old file (retirement PR must keep or split):

- `system/hooks/guard-tool.py` is still the hook entrypoint and owns the host
  side effects: `main` (`:2389-2405`) loads the effective rules (`:2397`),
  consumes a one-shot approval token (`:2398`, `_consume_approval` at
  `:1575-1646`) and writes pending approvals (`:2402`, `_write_pending` at
  `:1524-1555`).
- The old `evaluate` (`:2062-2242`), `_apply_expansion_profile` (`:392-403`)
  and `_load_rules` (`:405-410`, `:491`) remain compiled in `guard-tool.py`;
  `evaluate` is the `off`/`shadow` path and the silent exception fallback at
  `:2385-2386`.
- Approval token matching is duplicated between `guard-tool._consume_approval`
  (`:1575-1646`) and `guard_rules.approval_decision` (`:2462-2510`).

Parity evidence: `test_guard_engine_v2.py` 22 tests OK, `test_guard_approval.py`,
`test_guard_rules.py` (included in the 20-test run) and the guard corpus
differential `compared=45230 differences=0` on the refreshed manifest at
`runtime/corpus`; pre-flip host-day soak 9,327 rows / 9,326 matched / 1 waived
(`docs/rewrite-retirement-audit.md:47-48`). Shadow log
`runtime/usage/shadow/guard_engine_v2.jsonl` stopped at 13:03:34Z.

Retirement PR split: keep `guard-tool.py` as a thin stdin/stdout hook adapter
over `guard_rules.evaluate` plus the approval-token consume and pending-write
side effects; delete the legacy `evaluate`, duplicated rule tables and
duplicate approval matcher from it, or move the host glue to a named module;
remove `AGENTS_GUARD_ENGINE_V2` and its shadow stage only after the on-week is
green. Do not delete `guard-tool.py` from `org.json:58-61` wholesale.

### 3.2 `AGENTS_PROMPT_BUILDER_V2` (prompt composition, contract sec 5)

On path: `prompts.build_prompt` (`system/agentsctl/prompts.py:2832`) still
computes the static prefix and every block string, constructs the legacy prompt
(`:3575-3599`), then passes a `PromptBlocks` callable (`:3602-3647`) and the
legacy string to `prompt_router.decide` (`:3649-3656`).
`prompt_router.decide` (`system/agentsctl/prompt_router.py:105-134`) returns
`prompt_builder_v2.compose(...).text` when the flag is `on`
(`prompt_builder_v2.py:229-268`); block order and budgets are explicit
(`prompt_builder_v2.py:41-60`, `:133-226`).

What remains live in the old file (retirement PR must split):

- All block producers still live in `prompts.py`: static run context, volatile
  run, inbox, memory, output path, skill helpers and memory/state rendering;
  the on path therefore executes the full legacy builder and discards the
  legacy string after the router call (`prompts.py:3575-3656`).
- `prompt_builder_v2.py:31` and `prompt_router.py:25` import `CACHE_BREAKPOINT`
  from `prompts.py`.
- Other live importers of `prompts.py`: `runner.py:32-33` and prompts-store
  helpers at `runner.py:4921-5257`, `:5805-6025`, `build_prompt` call at
  `:6702`; `project_report.py:19`; `eval_suite.py:50`;
  `prompt_differential.py:28`; `selfcheck.py:963`.
- `prompt_router.py:131-134` silently falls back to the legacy string if v2
  composition raises.

Parity evidence: `test_prompt_builder_v2.py` 10 tests OK (compose order,
budgets, off/on router, shadow hashes, byte-identical off/on sample and corpus
test); prompt differential replay `compared=2009 identical=2009 differences=0`
(the recorded historical baseline comparison is reported separately by that
test; the replay comparison is the current-baseline-vs-v2 result); pre-flip
soak 252/252 matched. Shadow log `runtime/usage/shadow/prompt_builder_v2.jsonl`
stopped at 12:47:38Z.

Retirement PR split: move the block producers and shared constants
(`CACHE_BREAKPOINT`, budgets, skill/memory rendering helpers) from
`prompts.py` into prompt-block modules and a thin `prompt_builder.py`; update
the `runner.py`, `project_report.py`, `eval_suite.py`, `prompt_differential.py`
and `selfcheck.py` imports; keep `prompts.build_prompt` only as a compatibility
shim if any caller remains; then remove `AGENTS_PROMPT_BUILDER_V2`, the legacy
builder and the silent fallback.

### 3.3 `AGENTS_RUNNER_STAGES_V2` (runner stages, contract sec 5)

On path: `runner.py:28` imports `runner_router`; the six named stage decisions
are routed at 12 call sites: `question_event` `runner.py:3910` and
`answer_session_plan` `:587`; `select_turn_runner` `:6457` and
`fresh_after_missing_session` `:6934`; `validate_result` `:7036`;
`classify_outcome` `:7329` and `classify_stop` `:7654`; `verify_gate` `:7483`,
`verify_outcome_status` `:7587` and `verify_failure_reason` `:7597`;
`claim_enqueue` `:7848` and `plan_retry` `:7861`. With the flag `on`,
`runner_router.decide` (`system/agentsctl/runner_router.py:96-118`) calls the
pure stages in `runner_stages_v2.py` (module docstring `:1-19`).

What remains live in the old files (retirement PR must keep or split):

- `runner.py` (8,598 lines) is still the orchestration layer (claim, provider,
  tool loop, budget/spill, settle) and is not a deletion target as a whole;
  only the six decisions moved.
- `system/agentsctl/runner_stages_legacy.py` (301 lines) is imported at
  `runner_router.py:29` and is called on the `off`/`shadow` path and as the
  silent exception fallback at `runner_router.py:117-118`.
- Sibling modules with no replacement flag stay live: `context_budget.py`
  (2,207 lines), `result_guard.py` (663) and `stop_policy.py` (418); see
  `docs/rewrite-retirement-audit.md:69-71`.
- `runner.py` also consumes `prompts_store`/`build_prompt` (`:32-33`, `:6702`),
  `metrics` helpers (`:7709-7715`, `:8429`) and records the expansion profile
  (`:8432`).

Parity evidence: `test_runner_stages_v2.py` 10 tests OK (one class per stage
plus router); pre-flip soak 2,888/2,888 matched, 0 errors; shadow log
`runtime/usage/shadow/runner_stages_v2.jsonl` stopped at 13:03:55Z.

Retirement PR: delete `runner_stages_legacy.py` with the flag and fallback;
keep `runner.py` and the three sibling modules; if `runner.py` is later split
into stage modules that is a separate refactor, not part of this flag's
retirement.

### 3.4 `AGENTS_METRICS_V2` (CLI/metrics, contract sec 13)

On path: `cli.py:9125-9136` (`cmd_metrics`) and `web.py:968-970` (`_metrics`,
serving `/api/metrics` at `:708-710` and `/metrics` at `:711-713`) call
`metrics_router.snapshot` (`system/agentsctl/metrics_router.py:132-146`). With
the flag `on`, `decide` (`:97-129`) returns `metrics_v2.snapshot`
(`system/agentsctl/metrics_v2.py:65`), which installs temporary SQL views via
`metrics_views.install` (`metrics_views.py:1-30`) and reads them. The
Prometheus output still renders through `metrics.render_prometheus`
(`web.py:713`, `cli.py:9148`).

What remains live in the old file (retirement PR must keep or split):

- `project_report.py:252-253` calls legacy `metrics.snapshot` directly,
  bypassing `metrics_router`, so `./agentsctl report --project <slug>` still
  reads the old implementation with the flag `on`.
- `metrics_v2.py:22-56` imports about 40 helpers and constants from
  `metrics.py`; the old file is a dependency of the v2 implementation itself.
- Live importers of `metrics.py` symbols: `runner.py:26` and helper calls at
  `:7709-7715`, `:8429`; `hooks.py:845,889`; `corpus.py:29`;
  `low_power.py:117`; `task_budget.py:68`; `web.py:713`;
  `cli.py:9134-9155`; `system/hooks/run-start.py:103`.
- `metrics_router.py:109-113` silently falls back to `metrics.snapshot` if v2
  raises; the legacy `snapshot` is at `metrics.py:1937`.

Parity evidence: `test_metrics_v2.py` 16 tests OK with flag env unset; live
canary `runtime/usage/shadow/metrics_v2.jsonl` post-flip 13/13 `flag=on`
`matched=true`, `changed_blocks=[]`, 0 errors (first 13:15:25Z, last
16:15:33Z); pre-flip verdict 99/99, 97/97 in-window slots. The canary
(`metrics_shadow.py:59-77`) continues to dual-compute legacy vs v2 every 15m
during the on-week, so it remains a live differential through the gate.

Retirement PR: move the shared helpers/constants and rendering functions out of
`metrics.py` into a shared module (or into `metrics_v2.py`), route
`project_report.py` through `metrics_router` or keep the needed helper slice,
update the other importers, and only then delete the legacy `snapshot` and the
flag/fallback.

### 3.5 `AGENTS_PANEL_STATIC_V2` (panel UI, contract sec 13)

On path: `web.py:668-682` checks `panel_router.uses_split_assets()`
(`panel_router.py:45-52`); with `on`, `/` and `/index.html` serve
`panel_router.shell_html` (split `static/panel/index.html` plus the build
stamp) and `/static/panel/<name>` serves the whitelisted assets
(`panel_router.py:31-40`: `panel.css`, `panel-core.js`, `panel-dock.js`,
`panel-queue.js`, `panel-history.js`, `panel-views.js`,
`panel-send-project.js`, `panel-notes-mobile.js`), unknown names 404. Live
probe at 15:43Z: the root page references all eight `/static/panel/` assets,
`/static/panel/panel.css` returns 200, and `/static/index.html` returns 404.

What remains live/off-path in the old file (retirement PR must keep or split):

- `web.py:40-41` reads `static/index.html` at module import unconditionally
  (`INDEX_HTML = ...read_text()`); deleting the legacy file without changing
  this line breaks web startup even with the flag `on`.
- The legacy off/rollback branch (`web.py:683-693`) uses `index_html`
  (`web.py:159-166`) and serves `/static/index.html`; both are unreachable
  with the flag `on` except through the flag's off branch.
- The 15m canary still reads the legacy file every run:
  `panel_shadow.py:267` (`web.index_html`), `:278` (raw `static/index.html`)
  and models the `/static/index.html` legacy route (`:135-137`); its post-flip
  rows are `flag=on` because the scheduler process env is `on`.
- `panel_drift.py:29,98-101` compares the on-disk
  `static/index.html` with `origin/main:system/agentsctl/static/index.html`,
  and `selfcheck.py:270-288` fails the `panel_origin` health check on drift
  (health at 15:43Z reported the legacy file in sync with `origin/main`
  `a9dabe3`; remote main advanced to `eb6b0ae` later); both must change when
  the legacy file is deleted.
- Tests that read the legacy file directly: `test_panel_split.py:57-61`
  (legacy shell present) and `test_static_index.py:23,76` (10,243-line shell
  suite, 252 tests at this pass); `test_web_panel_static.py:78-102` covers the
  off path and `:131-141`, `:152-156` assert the on-mode 404 for the legacy
  index.
- Doc drift found at `eb6b0ae`: `panel_router.py:13-15` says
  `/static/index.html` "remains the legacy raw-asset staleness probe" but
  `web.py:686-693` is inside the off branch and `test_web_panel_static.py:131`
  asserts 404 when `on`; `docs/behaviour-contract.md:797-799` lists seven
  split assets and omits `panel-send-project.js`; `docs/behaviour-contract.md`
  cites `web.py:886` at `:614` and `:785` while the route is `web.py:708-713`
  and `:968`.

Parity evidence: `test_panel_split.py` 8 tests OK, `test_web_panel_static.py`
7 tests OK, `test_panel_shadow.py` 7 tests OK, `test_panel_drift.py` included
OK, `test_static_index.py` 252 tests OK; pre-flip verdict 112/112 and host-day
96/96; live canary `runtime/usage/shadow/panel_static_v2.jsonl` post-flip
13/13 `flag=on` `matched=true`, `differences=[]`, 0 errors (first 13:16:25Z,
last 16:16:26Z, build stamp `00afdb0`).

Retirement PR: remove `web.py:40-41` and `index_html`, drop the off branch,
update or retire `panel_shadow.py`, `panel_drift.py` and the `panel_origin`
selfcheck, update `test_panel_split.py`, `test_web_panel_static.py` and port
`test_static_index.py` to the split source; fix the `panel_router.py` docstring
and `docs/behaviour-contract.md` sec 13 asset list and line citations in the
same PR; delete `static/index.html` only after those move together.

### 3.6 `AGENTS_EXPANSION_PROFILE` (trial flag, contract sec 14) and schedules (sec 6)

Expansion profile: `copilot.env:43` sets
`AGENTS_EXPANSION_PROFILE=track3-expansion-2026-12`; the flag and profile name
are defined in `expansion_profile.py:31-35` and the raised caps in `:97-152`.
Read sites match contract sec 14: `prompts.py:123,148`;
`context_budget.py:948,969`; `guard-tool.py:392-401,405-410,491`;
`guard_rules.py:382-394,486,494`; merge-intent tag `cli.py:6265-6277`; run
instrumentation `runner.py:8432`. It replaces no old module and is not a
retirement router (`docs/rewrite-retirement-audit.md:44`). Tests:
`test_expansion_profile.py` 10 tests OK with flag env unset. Tracked window
`runtime/usage/shadow/expansion_profile.window.json`: 2026-12-24T03:15Z to
2026-12-31T03:15Z; rows in window at 16:17Z: 379
`track3-expansion-2026-12` + 3 `baseline`.

Close-out dependency: `system/config/schedules.json:138-151`
(`sched_expansion_week_verify`, cron `30 3 31 12 *` UTC, date guard for
2026-12-31 only) fires 2026-12-31T03:30Z, records the live comparison in
contract sec 14 and the two Track 4 audits, removes the
`AGENTS_EXPANSION_PROFILE` line from `copilot.env` and queues a restart. Named
risk: the close-out must remove only that line and keep the five v2 flags
`on`; restoring an older env backup would silently drop the flags and restart
the seven-day clock. Removing the line also changes `copilot.env` sha256 from
`044b4d58...` to `e998e9b1...`; `track4_onweek.py:73-74,173-180` accepts both
(the earlier 1.0.120-base pair `33e053a5...` / `eee587d0...` is superseded by
the 2026-12-26T02:46:54Z operator CLI-bin edit,
`docs/rewrite-retirement-audit.md` sec 5), so any other sha is
`copilot_env_sha_mismatch` drift. Re-run must re-check the five flag lines and
the canary rows after 2026-12-31T03:30Z.

Schedules parity (contract sec 6): `config.py:1679-1681` loads schedules
through `schedule_store.load_schedules` (`schedule_store.py:150-166`), which
prefers the sibling store `system/config/schedules.json` and uses the inline
`org.json` block only when the store is absent; `system/config/org.json:971`
has `"schedules": []`, so the live source is the store. The two canaries
(`sched_panel_static_shadow` `schedules.json:73-81`, `sched_metrics_v2_shadow`
`:83-91`) are enabled `every: 15m` on home and dispatch
`panel_shadow.run`/`metrics_shadow.run` (`scheduler.py:506-509`). The one-shot
verifiers (`:93-137`) are date-guarded and do not recur after 2026-12-25;
`sched_self_improvement` (`:187-195`) keeps its 15m cadence guard. The
2027-01-01 retirement check now has dated ticks per
`docs/rewrite-retirement-audit.md` sec 4 and contract sec 6
(`docs/behaviour-contract.md:480-496`): `sched_track4_onweek_health`
(`schedules.json:153-161`, `job: track4-onweek-verify`, `every: 6h`, home,
low) and `sched_track4_retirement_verify` (`:163-174`, same job,
`cron: 15 13 1 1 *`, UTC, date guard 2027-01-01) fire 13:15Z on 2027-01-01
and report per-flag eligibility to `main`. Both dispatch `track4_onweek.run`
(`scheduler.py:514-515`) via `./agentsctl track4 onweek [--json]`
(`cli.py:9531-9555`, parser `:11383-11398`) and write keys-and-hashes-only JSON
to `runtime/usage/track4_onweek/report.json`. The job checks the env sha, all
five flags on and per-flag 7x24h eligibility, post-flip canary rows
(`flag=on`, `matched=true`, 0 errors, 0 differences, at least one row per
stage), static guard/prompt/runner shadow logs, and the expansion dependency
(`track4_onweek.py:360-407`); it is necessary but not sufficient for this
parity gate because its canary check has no full-week coverage or cadence-gap
threshold (Step 4 script adds that). At this pass it reported `ok=false
eligible=false drift=[]` (pre-eligibility, 13/13 per canary, expansion
pending). Stale text only: the canary schedule notes `:80` and `:90` and the
2026-12-25 verifier notes/bodies still say the flags stay off/unset; they were
written pre-flip. The reviewer parity audit and the `ops` retirement re-audit
remain manual dispatches after 2027-01-01T13:04:05Z (the scheduled tick only
reports eligibility).

## 4. Live evidence observed at this pass (2026-12-25T15:15Z-16:17Z)

- Flags/env: `copilot.env:37-41` all `on`, `:43` expansion profile;
  `stat -c '%a'` is `600`, sha256
  `33e053a5b5cb5a868a62dece14144b6b598685654c0017681f50865b2fc9d433` at
  this pass (1.0.120 base; current `044b4d58...` on the 1.0.129 base after
  the 2026-12-26T02:46:54Z operator CLI-bin edit,
  `docs/rewrite-retirement-audit.md` sec 5).
- Observed live start: `runtime/logs/supervisor.log:307039`
  `2026-12-25T13:04:05Z supervisor started: pid=2461058, build=e123a64`; web
  live at 13:04:03Z (`docs/rewrite-retirement-audit.md:17-27`). Later deploy
  restart at `runtime/logs/supervisor.log:307056` (14:10:41Z, pid=2566565,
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
  2027-01-01), env sha `33e053a5...` matching at this pass (now
  `044b4d58...` matching the 1.0.129-base expectation), all five flags `on`, canary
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
  (`test_metrics_v2.py:375,386`; one also sees `flag_mode() == "on"`), and
  `test_expansion_profile` fails 2 tests that assert baseline caps with no
  explicit env (`test_expansion_profile.py:59,82`). These are test-isolation
  assumptions, not parity failures: all pass with the flag env unset. Fix the
  four tests (or the suite env handling) before retirement so the gate command
  is not environment-sensitive; the sec 5 command unsets the flags.

## 5. Repeatable parity-audit procedure for the 2027-01-01 re-run

Gate: manual dispatch at or after 2027-01-01T13:04:05Z (panel static
2027-01-01T13:04:03Z), owner `reviewer` with `ops` retirement re-audit
(`docs/rewrite-retirement-audit.md` sec 4). The scheduled
`sched_track4_retirement_verify` tick fires 2027-01-01T13:15Z and reports
per-flag eligibility to `main`, but it does not replace this manual parity
audit. Any FAIL below leaves `rewrite.freeze` `active=true` and blocks the
retirement PR. All commands run from `/home/user/projects/agents` unless a
worktree is named; none mutates state.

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
`ts > 2026-12-25T13:04:05Z` (shadow writes stop when `on`). The current
pre-close-out `copilot.env` sha on the 1.0.129 base is `044b4d58...` (the
1.0.120-base `33e053a5...` observed at this pass is superseded by the
documented 2026-12-26T02:46:54Z operator CLI-bin edit;
`docs/rewrite-retirement-audit.md` sec 5). It may change to `e998e9b1...`
only after the 2026-12-31T03:30Z expansion close-out removes only the
`AGENTS_EXPANSION_PROFILE` line; both values are accepted by
`track4_onweek.py:73-74,173-180`, and any other sha is
`copilot_env_sha_mismatch` drift. Verify the five flag lines are still `on`
before treating the documented pair as non-rollback. If a flag ever read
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
    system.tests.test_track0_freeze
```

Also set `AGENTS_PROMPT_CORPUS=/home/user/projects/agents/runtime/corpus/prompt.jsonl`
when running from a worktree that has no `runtime/corpus` so the prompt-builder
corpus test does not skip.

PASS: exit 0; no failures/errors; test count >= the 397 baseline at
`eb6b0ae`: 22 (`test_guard_engine_v2`) + 10 (`test_prompt_builder_v2`) + 10
(`test_runner_stages_v2`) + 16 (`test_metrics_v2`) + 8 (`test_panel_split`) +
7 (`test_web_panel_static`) + 7 (`test_panel_shadow`) + 20
(`test_panel_drift` + `test_guard_approval` + `test_guard_rules`) + 10
(`test_expansion_profile`) + 252 (`test_static_index`) + 12
(`test_track4_onweek`) + 23 (`test_track0_freeze`). At most the one prompt
corpus skip is allowed and must be cleared with `AGENTS_PROMPT_CORPUS`; any
other skip is FAIL. Do not run this with the live flag env exported; the four
env-assumption tests listed in sec 4 will fail and must be fixed or run clean.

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

### Step 4: live canary and shadow evidence across the week

The on-week job (`./agentsctl track4 onweek --json`) checks the same canary
logs for at least one post-flip `flag=on` matched row and zero errors/differences
per stage, but it has no coverage or cadence-gap threshold. Run this additional
read-only check (prints one PASS/FAIL line per check and exits nonzero on any
FAIL; thresholds are the gate):

```
python3 - <<'PY'
import json, sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

def ts(v):
    return datetime.strptime(v, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)

START = ts("2026-12-25T13:04:05Z")
START_PANEL = ts("2026-12-25T13:04:03Z")
END = ts("2027-01-01T13:04:05Z")
END_PANEL = ts("2027-01-01T13:04:03Z")
MAX_GAP = timedelta(minutes=30)
# 15m cadence over 7 days = 672 slots; require >= 98% = 660 rows
MIN_ROWS = 660
# Known 2026-12-26 supervisor main-loop stall anomalies (documented below):
# zero-LLM jobs ran synchronously and cold/contended scans of the ~1GB events
# table blocked the loop, skipping the next 15m canary slot. Only these exact
# historical gaps are waived; any new gap >30m fails as before.
KNOWN_STALL_GAPS = {
    "metrics": [
        ("2026-12-26T12:30:27Z", "2026-12-26T13:01:20Z"),  # 1853s
        ("2026-12-26T16:15:28Z", "2026-12-26T17:01:09Z"),  # 2741s
    ],
    "panel": [
        ("2026-12-26T16:16:24Z", "2026-12-26T17:01:11Z"),  # 2687s
    ],
}
def known_gap(name, a, b):
    return any(ts(start) == a and ts(end) == b
               for start, end in KNOWN_STALL_GAPS.get(name, []))
fails = []

def check(name, ok, detail):
    print(("PASS " if ok else "FAIL ") + name + ": " + detail)
    if not ok:
        fails.append(name)

def load(path):
    out = []
    for line in Path(path).read_text().splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out

def window_rows(rows, start, end):
    return [r for r in rows if str(r.get("ts", "")) and
            ts(r["ts"]) >= start and ts(r["ts"]) <= end]

def cadence(name, rows, start, end, min_rows=MIN_ROWS):
    got = window_rows(rows, start, end)
    stamps = sorted(ts(r["ts"]) for r in got)
    gaps = [(a, b) for a, b in zip(stamps, stamps[1:]) if b - a > MAX_GAP]
    waived = [(a, b) for a, b in gaps if known_gap(name, a, b)]
    over = [b - a for a, b in gaps if not known_gap(name, a, b)]
    check(name + "-rows", len(got) >= min_rows,
          f"{len(got)} rows in window (need >= {min_rows})")
    check(name + "-first", bool(stamps) and stamps[0] <= start + timedelta(minutes=30),
          f"first={stamps[0].isoformat() if stamps else None} start={start.isoformat()}")
    check(name + "-last", bool(stamps) and stamps[-1] >= end - timedelta(minutes=30),
          f"last={stamps[-1].isoformat() if stamps else None} end={end.isoformat()}")
    waived_text = "".join(
        f" waived-known={a.isoformat()}->{b.isoformat()} ({int((b - a).total_seconds())}s)"
        for a, b in waived)
    check(name + "-gap", not over,
          f"max unwaived gap={max(over) if over else 'n/a'} (need <= {MAX_GAP}){waived_text}")

# metrics canary: flag=on, matched=true, 0 errors, changed_blocks=[]
m = load("runtime/usage/shadow/metrics_v2.jsonl")
cadence("metrics", m, START, END)
wm = window_rows(m, START, END)
check("metrics-flag", bool(wm) and all(r.get("flag") == "on" for r in wm),
      "all flag=on" if wm else "no rows")
check("metrics-matched", bool(wm) and all(r.get("matched") is True for r in wm),
      f"matched_true={sum(1 for r in wm if r.get('matched') is True)}/{len(wm)}")
check("metrics-errors", bool(wm) and not any(r.get("error") for r in wm),
      f"errors={sum(1 for r in wm if r.get('error'))}")
check("metrics-changed", bool(wm) and not any(r.get("changed_blocks") for r in wm),
      "changed_blocks empty")

# panel canary: flag=on, matched=true, 0 errors/differences
p = load("runtime/usage/shadow/panel_static_v2.jsonl")
cadence("panel", p, START_PANEL, END_PANEL)
wp = window_rows(p, START_PANEL, END_PANEL)
check("panel-flag", bool(wp) and all(r.get("flag") == "on" for r in wp),
      "all flag=on" if wp else "no rows")
check("panel-matched", bool(wp) and all(r.get("matched") is True for r in wp),
      f"matched_true={sum(1 for r in wp if r.get('matched') is True)}/{len(wp)}")
check("panel-errors", bool(wp) and not any(r.get("error") for r in wp),
      f"errors={sum(1 for r in wp if r.get('error'))}")
check("panel-diffs", bool(wp) and not any(r.get("differences") for r in wp),
      "differences empty")

# shadow logs must stay frozen after the flip (on mode stops shadow writes)
for name in ("guard_engine_v2", "prompt_builder_v2", "runner_stages_v2"):
    rows = load(f"runtime/usage/shadow/{name}.jsonl")
    after = [r for r in rows if r.get("ts") and ts(r["ts"]) > START]
    check(name + "-frozen", not after,
          f"rows after flip={len(after)}; last={rows[-1].get('ts') if rows else None}")

print("RESULT:", "PASS" if not fails else "FAIL " + ",".join(fails))
sys.exit(0 if not fails else 1)
PY
```

PASS thresholds (also encoded above): metrics canary >= 660 rows in
2026-12-25T13:04:05Z..2027-01-01T13:04:05Z (672 15m slots expected), all
`flag="on"`, all `matched=true`, 0 `error`, `changed_blocks` empty, max gap
<= 30m except the documented 2026-12-26 supervisor-stall anomalies below,
first row within 30m of the live start and last within 30m of the
window end; panel canary >= 660 rows in
2026-12-25T13:04:03Z..2027-01-01T13:04:03Z with all `flag="on"`,
`matched=true`, 0 errors, `differences` empty, same cadence bounds; guard,
prompt and runner shadow logs have zero rows after 2026-12-25T13:04:05Z.

Known historical supervisor-stall anomalies (2026-12-26, documented waiver;
not flag or canary mismatches): before the durable fix, zero-LLM scheduler
jobs ran synchronously inside the supervisor main loop. `sched_metrics_v2_shadow`
dual-computed legacy+v2 7-day snapshots and each snapshot issued six events
queries whose plan was `SCAN events` (no `events(type)` index; 7-day retention
is the whole ~1GB table), so under cold/contended I/O the job stalled the loop
for 14-26 minutes and skipped the next 15m canary slots. On 2026-12-26 the
observed gaps are metrics `2026-12-26T12:30:27Z -> 2026-12-26T13:01:20Z`
(1853s) and `2026-12-26T16:15:28Z -> 2026-12-26T17:01:09Z` (2741s), and panel
static `2026-12-26T16:16:24Z -> 2026-12-26T17:01:11Z` (2687s); note the
12:31-13:01 panel gap (1792s) stays under the 30m threshold. All rows in the
window are `flag=on`, `matched=true` with 0 errors/differences, and cadence
has been clean since 2026-12-26T17:01:37Z (no gap >1800s). Durable fix: zero-LLM
jobs now run off the main loop via `scheduler.BackgroundJobs` with `next_run`
advanced before launch and a 600s deadline (`AGENTS_SCHED_JOB_TIMEOUT`), the
`idx_events_type_run` index removes the full events scans, periodic selfcheck
runs in a daemon thread, and `check_actions_policy.py` bounds its git probes
with a 30s timeout. The Step 4 script and `track4_onweek.py` waive only the
three exact intervals above via `KNOWN_STALL_GAPS` (the job reports them under
`coverage.waived_gaps`); the Step 4 gate re-run must still show zero unwaived
gaps >30m and any new gap still fails.
Also probe the live web on-path once:

```
curl -s --max-time 5 http://127.0.0.1:8787/ | grep -c '/static/panel/'   # >= 8 asset refs
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8787/static/panel/panel.css  # 200
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8787/static/index.html      # 404
curl -s -o /dev/null -w '%{http_code}\n' 'http://127.0.0.1:8787/api/metrics?days=1'   # 200
```

### Step 5: unexpected fallback-to-legacy and exception check

The four supervisor routers fall back to legacy silently on a v2 exception:
`guard-tool.py:2385-2386` (`except Exception: return legacy(event)`),
`prompt_router.py:131-134`, `runner_router.py:117-118` and
`metrics_router.py:109-113`. No counter or log records that event, so the gate
uses these checks and records the limitation as a named risk:

```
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

PASS: zero tracebacks/timestamped exceptions in the window (observed 0 at this
pass); no `AGENTS_..._V2` off/shadow value in any restart; canaries and
shadow-freeze checks in Step 4 pass. If any router exception is found, FAIL
and record the fallback count; note that on-mode fallback remains a silent
rollback path until the retirement PR removes it. Recommend `ops` add a
one-line fallback counter or log before deleting the flag so the next gate can
measure falls directly.

### Step 6: expansion window close-out dependency (before the gate)

After 2026-12-31T03:15Z, before claiming the gate:

```
grep -n AGENTS_EXPANSION_PROFILE copilot.env || true
python3 -c "import sys,json; sys.path.insert(0,'system'); from agentsctl import expansion_profile as ep; print(json.dumps(ep.compare('/home/user/projects/agents', since='2026-12-24T03:15:00Z', until='2026-12-31T03:15:00Z'), indent=2))"
```

PASS: `sched_expansion_week_verify` (2026-12-31T03:30Z) closed out the window
and its after row is recorded in `docs/behaviour-contract.md` sec 14 and the
Track 4 audits (no longer `**After row: pending**`; `track4_onweek` reports
expansion status `verified`, not `missing`/`awaiting_verify`); `ep.compare(...)`
shows expansion runs > 0 with the baseline-vs-expansion numbers recorded; the
`AGENTS_EXPANSION_PROFILE` line is gone or the named difference is explained
by ops; the five v2 flags are still `on` and the canary/flag checks in Steps
1 and 4 still pass (the post-close restart did not reset the clock). The
post-close `copilot.env` sha is expected to be `e998e9b1...` (accepted by
`track4_onweek.py:73-74,173-180`); a different sha with
`copilot_env_sha_mismatch` is a named difference to record and list to `main`,
and flags or canary drift also FAIL. If the comparison
has expansion runs = 0 or close-out is unrecorded, treat the gate as not met
(report `needs_input` to `main`), not as green.

### Step 7: report and handoff

Report to `main` with `next_actions` type `report`, subject
`Track 4 retirement parity re-audit 2027-01-01` (or the run date): per-flag
PASS/FAIL, Step 1 flag/env/live-start continuity and sha, Step 2 test counts,
Step 3 differential counts and manifest, Step 4 canary row counts/gaps and
shadow-freeze results, Step 5 fallback scan and named risk, Step 6 expansion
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

1. Silent on-mode fallback: all four supervisor routers return the legacy
   answer on an exception without a counter or log (`guard-tool.py:2385-2386`,
   `prompt_router.py:131-134`, `runner_router.py:117-118`,
   `metrics_router.py:109-113`). The gate cannot distinguish a fallback from
   a normal v2 answer from logs alone; the on-week recommendation is a counter
   or log line before retirement, or explicit acceptance of the residual gap.
2. Test env isolation: four tests assume flags unset or baseline caps
   (`test_metrics_v2.py:375,386`, `test_expansion_profile.py:59,82`) and fail
   when the live exported env has the flags `on`; fix the tests or gate with
   the unset command so the suite is deterministic.
3. `project_report.py:252-253` bypasses `AGENTS_METRICS_V2` and the
   `metrics_v2.py:22-56` imports keep `metrics.py` as a dependency of v2;
   `metrics.py` cannot be deleted until the shared helpers/rendering and that
   caller are split or routed.
4. Panel retirement touches `web.py:40-41` (import-time legacy read),
   `panel_shadow.py:267,278`, `panel_drift.py:29,98-101`,
   `selfcheck.py:270-288`, `test_panel_split.py:57` and
   `test_static_index.py:23`; those must change together with deleting
   `static/index.html`.
5. Doc/contract drift in sec 13 and `panel_router.py` (assets list omits
   `panel-send-project.js`; stale `web.py:886`; `/static/index.html` probe
   wording contradicts the on-mode 404) should be fixed in the retirement PR.
6. `schedules.json` canary notes `:80` and `:90` and the 2026-12-25 verifier
   bodies still say flags stay off; the new on-week rows are accurate. Ops
   owns schedules and should refresh the stale notes with the retirement PR.
7. On-week gate vs close-out: reconciled 2026-12-26. `track4_onweek.py:73-74`
   expects the 1.0.129-base pair `044b4d58...` (expansion line present) /
   `e998e9b1...` (after `sched_expansion_week_verify` removes only the
   `AGENTS_EXPANSION_PROFILE` line at 2026-12-31T03:30Z), so the 6h health job
   and the 2027-01-01T13:15Z retirement tick no longer flag the documented
   close-out as drift. The earlier 1.0.120-base pair `33e053a5...` /
   `eee587d0...` observed at this pass is superseded by the 2026-12-26T02:46:54Z
   operator CLI-bin edit (no flag changed; clock start unchanged;
   `docs/rewrite-retirement-audit.md` sec 5). #1640 also added the full-week
   660-row/cadence canary coverage thresholds to the job, so the Step 4 script
   is no longer the only check.
8. Expansion close-out (2026-12-31T03:30Z) must preserve the five v2 flags on
   the restart, or the seven-day clock resets; re-check after the restart.
9. No live differential during the on-week for guard/prompt/runner (shadow
   logs stop at `on`); the gate relies on the pre-flip soak, the per-flag
   suites and the Step 3 corpus differentials at 2027-01-01, while metrics and
   panel keep 15m live differential canaries (`flag=on` rows). If `main`
   requires live on-week guard/prompt/runner differential, schedule a bounded
   shadow/corpus run during the week.

## 7. Acceptance evidence index

- Each of the five flags has an explicit on-path verdict and named risks:
  section 1 table and sections 3.1-3.5, with contract section and path:line
  for every live legacy dependency.
- Repeatable 2027-01-01 procedure with commands and pass/fail thresholds:
  section 5 Steps 0-7 (machine-checkable canary/shadow script in Step 4,
  differentials in Step 3, regression suites in Step 2).
- Live observation at this pass and test results: section 4; evidence files:
  `copilot.env:37-43`, `runtime/logs/supervisor.log:307039,307054-307056`,
  `runtime/process.json`, `runtime/web.json`,
  `runtime/usage/shadow/metrics_v2.jsonl`,
  `runtime/usage/shadow/panel_static_v2.jsonl`,
  `runtime/usage/shadow/guard_engine_v2.jsonl`,
  `runtime/usage/shadow/prompt_builder_v2.jsonl`,
  `runtime/usage/shadow/runner_stages_v2.jsonl`,
  `runtime/usage/shadow/expansion_profile.jsonl`,
  `runtime/usage/shadow/expansion_profile.window.json`,
  `runtime/usage/track4_onweek/report.json` (written by the on-week job),
  `system/agentsctl/track4_onweek.py`, `system/config/schedules.json:153-174`,
  `docs/rewrite-retirement-audit.md` sec 4 and sec 5,
  `docs/rewrite-si-loop-readiness-audit.md` sec 1.
- Base note: audited at remote `origin/main` `eb6b0ae` (PR #1636 merged the
  on-week gate job and dated schedules after the local checkout's `a9dabe3`);
  the worktree branch was reset onto `eb6b0ae` before this file was committed.
- Scope respected: docs-only addition of this file; no flag, `copilot.env`,
  `org.json`, schedule, `rewrite.freeze`, SI row or old module changed; the
  existing Track 4 audit docs were not edited.
