# Post-retirement router exception and fallback policy (F12 decision proposal)

Owner: `ops`, 2026-12-27. Pre-retirement, **docs-only proposal** for finding F12
in `docs/rewrite-retirement-pr-plan.md` (sec 3 F12 and Step 3) and
`docs/rewrite-parity-audit-readiness.md` sec 6 risk 1. It records the decision
the retirement PR must apply; it changes no code, flag, `copilot.env`,
`system/config/org.json`, `system/config/schedules.json`, `rewrite.freeze`, SI
row, `KNOWN_STALL_GAPS`, static asset or the 2027-01-01 gate. Step 1a/1b/1c
(#1727, #1730, #1726) merged before this refresh; this revision only
re-anchors line citations and status at current `origin/main`.

Status: **Option A confirmed by `main` (2026-12-27, PR #1731 comment and shared
memory `main.f12-option-a-confirmed-2026-12-27`); PR #1731 MERGED
2026-12-28T04:10Z with reviewer `Verdict: approve 5c933c5`. The retirement PR,
including Option A, is deferred to the 2027-01-15T13:15Z re-audit unless that
re-audit pulls it earlier; the 2027-01-01 gate/clock facts stand.** Not applied by this slice.

Validation base: `origin/main` `5460a42` (#1744; #1730/#1726/#1727/#1732 and
later docs/panel merges also in history). Line numbers below are refreshed at
this base: `guard-tool.py` is now 598 lines with `main` at `:578` and the
blanket swallow at `:593-594`; Step 1b moved the legacy engine to
`guard_legacy.py` and the v2 rules to `guard_rules.py`. The line numbers cited
in the task/plan for the `track4_onweek.py` Step 5 block
(`:155,500-525,723,779`) are stale by +10/+11 at this base; current lines are
used below and the shifts are recorded as F15 in the plan.
Updated 2026-12-28: the `track4_onweek.py` `_check_supervisor_log` anchors
were refreshed from `:640` to `:652` at `origin/main` `b4a74b2` (post-#1796;
docs-only slice `msg_1798489339144e7025b`); no code, flag, config,
`rewrite.freeze`, SI row or runtime state changed.
Updated 2026-12-28 for the post-#1797 anchor refresh (docs-only slice
`msg_17984921534113569f4`; sec 1 and sec 4): the `supervisor.py` anchors were
re-derived at `origin/main` `aa964a4` (`_on_done` `:655-669`, worker-crash
print `:663`, `_release_crashed` `:586-653`; was `:651-665`, `:659`,
`:582-649` at `5460a42`/`b4a74b2`); no code, flag, config, `rewrite.freeze`,
SI row or runtime state changed. Anchors re-derived by symbol at `origin/main` `6f6bd57` on 2027-01-01 (docs-only slice `msg_17988047920892bba5c`; includes the post-#1965 `test_track4_onweek.py` shift); the retirement PR (including Option A) is deferred to the 2027-01-15T13:15Z re-audit unless pulled earlier; no code, flag, config, `rewrite.freeze`, SI row or runtime state changed.

## 1. What exists today (on mode, pre-retirement)

All four supervisor routers return the legacy answer when the v2
implementation raises in `on` mode and write one bounded `router_fallback`
row (`shadow.record_router_fallback`, `shadow.py:118-149`):

| Site | On-mode v2 exception today | Caller boundary today |
|---|---|---|
| `guard_router.decide` + `guard-tool.py` | `guard_router.py:91-102` records the row and returns `legacy(event)`; `guard-tool.py:553-575` `_routed_evaluate` catches router errors the same way; `guard-tool.py:593-594` `main` also swallows any remaining exception and exits 0 with no stdout (silent allow) | `HookRunner.fire` (`hooks.py:1060`) records the hook result; `hooks.parse_denial` (`hooks.py:1431-1486`) only denies on exit-0 stdout for plain string hooks (`org.json:60-67` lists plain commands, so `on_failure` defaults to `allow`) |
| `prompt_router.decide` | `prompt_router.py:136-147` records the row and returns the legacy prompt | `prompts.build_prompt` (`prompts.py:952`, `prompt_router.decide` call at `:1848`) called from `runner.py:8224`; no local try/except |
| `runner_router.decide` | `runner_router.py:118-130` records the row and returns `legacy_call()` | 12 wrappers called from `runner.py` (`:590,4308,7939,8506,8673,8978,9132,9236,9246,9303,9505,9519`); `_run_message` has no catch around them; `answer_run` (`:564`, router call `:590`) is called from the CLI |
| `metrics_router.decide` | `metrics_router.py:111-121` records the row and returns `legacy_call()` | `cli.py:9700` (`cmd_metrics`), `web.py:1421` (inside `_metrics_snapshot`; generic handler `_error(500, ...)` at `:1367`), `project_report.py:253` |

`guard-tool.py:593-594` is the only blanket swallow in this set: with the
legacy answer gone, keeping it would turn a guard-engine bug into a silent
allow with no trace error status.

## 2. Recommended option

**Option A - propagate exceptions to the existing caller boundaries and retire
the fallback signal.**

- Deleting the legacy modules leaves no second answer. Any fallback would be
  a newly invented default, i.e. a hidden behaviour change. Let the exception
  reach the boundary each caller already has, where it is recorded and handled
  cleanly.
- Retire `shadow.record_router_fallback`, the `router_fallback` stage and
  `test_router_fallback.py`; there is no writer after the routers are deleted.
- Do **not** add a new catch-and-default wrapper at any of the four sites.

Rationale: every boundary already prevents a v2 exception from corrupting
state silently; keeping the routers or a fallback stage would add back code
the retirement PR is deleting and keep an inaccurate "fallback" signal (there
is no fallback answer post-retirement).

### 2.1 Per-site behaviour on a v2 exception (exact)

1. **Guard (`guard_router.py` and `guard_legacy.py` deleted; `guard-tool.py`
   adapter kept per Step 1b, already landed in #1730).**
   - `guard-tool.py` `main` (`:578`) calls `guard_rules.evaluate(event,
     _load_rules())` (or the equivalent one-line helper) and keeps
     `_load_rules` (`:188-274`), `_consume_approval` (`:451-521`),
     `_write_pending` (`:400-429`) and the approval/print path (`:585-592`)
     unchanged; today `main` calls `_routed_evaluate(event)` (`:583`), which
     falls through to the legacy `evaluate` wrapper (`:524-526` ->
     `guard_legacy.evaluate`).
   - Replace the outer `try` (`:579`) and blanket `except Exception: return`
     (`:593-594`, the "`guard-tool.py:593-594` swallow") with a narrow stdin
     parse guard (bad/empty JSON returns without output), so the
     `guard_rules.evaluate` call in `main` is outside any try/except.
   - If `guard_rules.evaluate` raises: guard-tool exits non-zero with the
     traceback on stderr. `HookRunner._finish_process` (`hooks.py:1312`)
     records the hook result with `status="error"`, `exit_code=1` and the
     clipped stderr; `hooks.parse_denial` returns `None` for a plain string
     hook, so the tool call is allowed (documented fail-open, "a failing hook
     never aborts a run", `hooks.py:22,143,212-215,1436`) and the run
     continues. The runner trace carries the hook `status="error"` row for
     triage.
   - Explicit verdict for the `guard-tool.py:593-594` swallow: **remove it** so
     the failure is visible; do not keep a silent allow and do not add a new
     fail-closed `deny` rule. Fail-closed would require setting `on_failure:
     "block"` on the `tool.pre` entry in `org.json` (or emitting an explicit
     deny on exception) and would block all tool calls on a guard bug - a
     separate config decision, not part of retirement.
   - Scope of the removed `try`: removing the outer `try`/`except` also lets
     exceptions from `_load_rules`, `_consume_approval` and `_write_pending`
     surface as non-zero hook errors, not only `guard_rules.evaluate` bugs;
     that is acceptable under the same fail-open plain-hook policy. Update the
     module docstring (`guard-tool.py:29-33`, "Every failure path ... also
     exits 0") to state the exception path.

2. **Prompt (`prompt_router.py` deleted per Step 1a/3).**
   - `prompt_builder_v2.compose` is the sole composer; `prompts.build_prompt`
     (`prompts.py:952`, `prompt_router.decide` call at `:1848`) if kept as a
     compatibility shim must not catch `compose` errors.
   - If `compose` raises: the exception propagates out of `runner.py:8224`
     (`_run_message`, `:7842`) to `Supervisor._on_done` (`supervisor.py:808-822`,
     was `:655-669` at `b4a74b2`/`aa964a4`), which prints only `worker crashed: <exc>` at
     `supervisor.py:816` (today no `Traceback` line is written) and
     `_release_crashed` (`supervisor.py:673-806`) marks the run `failed` and
     calls `inbox.fail`
     (normal retry/dead-letter policy). The retirement PR must emit a
     traceback on the worker-crash path so the retained Step 5
     `_check_supervisor_log` scan (`track4_onweek.py:1514`, counts only
     `Traceback` lines) sees it; see sec 4.
   - This is an explicit handled result at the supervisor boundary; no local
     catch in `build_prompt`.

3. **Runner (`runner_router.py` and `runner_stages_legacy.py` deleted per Step
   3).**
   - The 12 wrapper call sites in `runner.py` call the matching
     `runner_stages_v2` functions directly (dropping the wrappers'
     `home`/`agent`/`run_id`/`env` shadow parameters along with the router).
   - If a v2 stage raises: the exception propagates to the same
     `Supervisor._on_done` / `_release_crashed` boundary (run `failed`,
     message `failed`/retry or dead), and the retirement-PR traceback
     emission from sec 4 makes it visible to `_check_supervisor_log`.
   - For `answer_session_plan` called from `answer_run` (`runner.py:564`,
     router call `:590`), the exception propagates to the CLI `main`
     (`cli.py:13054-13061`, which only formats `ConfigError`/`ValidationError`)
     and the command exits non-zero with a traceback.
   - Accept the consequence: an exception in a finalization stage
     (`claim_enqueue`/`plan_retry` at `:9505`/`:9519`) fails the run as
     `worker crashed` after the agent produced a result instead of guessing a
     message state; do not add a fallback plan.

4. **Metrics (`metrics_router.py` deleted per Step 1c/3).**
   - Callers `cli.py:9700` (inside `cmd_metrics`, `:9682`), `web.py:1421` and
     `project_report.py:253` call `metrics_v2.snapshot(conn, ...)` directly;
     `metrics_v2.snapshot` installs the views itself (`metrics_v2.py:77`).
   - If `metrics_v2.snapshot` raises: the web handler returns HTTP 500
     (`_error(500, "<Class>: <message>")` at `web.py:1367`, inside the generic
     `except Exception` at `:1366`); `cmd_metrics` /
     `agentsctl report` exit non-zero with a traceback (no catch in
     `cmd_metrics`/`cmd_report`; `main` catches only ConfigError/
     ValidationError).
   - Mechanical note: `metrics_router.shadow_record` and
     `metrics_router.flag_mode` are still used by `metrics_shadow.py:224,231,263`. The canary must run through 2027-01-01T13:04:05Z (Step 4), so
     the retirement PR either moves those two helpers into
     `metrics_shadow.py`/`metrics_shared.py` or retires `metrics_shadow` with
     its schedule per F3.

## 3. `shadow.record_router_fallback` and `test_router_fallback.py`

Recommended: **retire both with the routers.**

- `system/agentsctl/shadow.py`: delete `record_router_fallback` (`:118-149`),
  `STAGE_ROUTER_FALLBACK` (`:39`), its `KNOWN_STAGES` entry (`:51`), the
  docstring mention (`:15-16`), and the now-dead
  `_ROUTER_FALLBACK_FIELD_MAX` (`:111`) and `_bounded_field` (`:114-115`).
  `write_record`/`read_records` and the other stages stay.
- Delete `system/tests/test_router_fallback.py` (14 tests: 5 on-mode fallback,
  1 stage-known, 4 off/shadow no-write, 4 write-failure; the router objects it
  imports no longer exist).
- Update the per-router fallback tests that call the deleted routers:
  `test_guard_engine_v2.py:462-530` (two tests),
  `test_prompt_builder_v2.py:180-214`, `test_runner_stages_v2.py:486-532`,
  `test_metrics_v2.py:322-352`; delete them or keep only pure v2 assertions.
  Add one focused regression test for the only new behaviour (guard-tool does
  not swallow an evaluate exception: exit non-zero, stderr names the exception,
  and the hook runner records `status="error"` while allowing the call) in
  `test_tool_guard_hook.py` or `test_guard_engine_v2.py`.
- Historical `runtime/usage/shadow/router_fallback.jsonl` stays on disk as
  evidence (0 rows since the flip per readiness sec 4a); it simply has no
  writer or gate reader after retirement.
- Rejected alternative: keep `record_router_fallback` and catch/re-raise in a
  direct-call wrapper to keep a bounded post-retirement exception row. It
  re-adds a wrapper layer at all four sites and the stage name would be false.

## 4. `track4_onweek.py` Step 5 fallback check

At `origin/main` `b0726c6`: `STEP5_WINDOW_START` `:361`, `ROUTER_FALLBACK_RELPATH`
`:362`, `_check_router_fallback` `:1373-1408`, call `:3404`, report key
`"fallback"` `:3424`, render block `:3490-3494` and `_message_body` block
`:3618-3622`, docstring bullet `:38-43` and comment `:358-360`; drift tokens
`router_fallback:<N>` and `router_fallback_undated`. The supervisor half
(`_check_supervisor_log` `:1472-1580` using `STEP5_WINDOW_START` at `:1508`,
`supervisor` report field, tokens `supervisor_traceback:<N>` and
`supervisor_log_missing`) is separate and matches only lines containing
`Traceback` (`:1514`), whose sole current producer is `scheduler_job.py:119-120`.

Recommended post-retirement form:

- Delete `_check_router_fallback`, `ROUTER_FALLBACK_RELPATH`, the `fallback`
  report field, both render blocks (`:3490-3494` in the text renderer and
  `:3618-3622` in `_message_body`, which would raise `KeyError` if left), the
  docstring bullet `:38-43`/comment `:358-360`, and the two drift tokens
  `router_fallback:<N>` / `router_fallback_undated`.
- Keep `_check_supervisor_log` and the `supervisor` report field as the single
  post-retirement exception signal, with `STEP5_WINDOW_START` `:361` and its
  `window_start` field unchanged; keep `supervisor_traceback:<N>` and
  `supervisor_log_missing`.
- **Worker-crash boundary gap (retirement-PR requirement):** worker crashes do
  not write a `Traceback` line to `runtime/logs/supervisor.log` today.
  `Supervisor._on_done` (`supervisor.py:815-816`) prints only
  `worker crashed: <exc>` and `_release_crashed` prints `crashed -> <state>`;
  `_check_supervisor_log` (`track4_onweek.py:1514`) counts only `Traceback`
  lines, whose only current producer is `scheduler_job.py:119-120`. So a
  `prompt_builder_v2.compose` or `runner_stages_v2` exception would be
  invisible after `router_fallback` retires. The retirement PR must emit a
  traceback from `Supervisor._on_done`/`_run_one` on worker crash (preferred;
  for example `traceback.print_exc()` in the `except` at
  `supervisor.py:815-817`) so the existing
  `Traceback` scan catches it. If
  `main` prefers not to add a traceback line, the alternative is to extend
  `_check_supervisor_log` at `track4_onweek.py:1514` to count
  `worker crashed:` lines under its own drift token. **Chosen: emit the
  traceback** (reviewer-preferred), keeping `_check_supervisor_log` as the
  sole signal with no new token; update readiness Step 5
  (`docs/rewrite-parity-audit-readiness.md:1778-1872`) and
  `docs/behaviour-contract.md` sec 5 with the same requirement in the
  retirement PR.
- Tests (`system/tests/test_track4_onweek.py`): delete `_write_fallback`
  (`:535-542`) and the three fallback tests `:836-883`, `:885-901`, `:1023-1040`;
  keep the three supervisor-log tests `:903-934`, `:1010-1021`; remove the `fallback` key
  from any report-shape assertion in those tests.
- Scheduled job: per plan Step 5, once the five flags leave `copilot.env`,
  `sched_track4_onweek_health` (`schedules.json:177-185`) is disabled/retired
  so the 6h job does not report the intentional flag removal as drift;
  `sched_track4_retirement_verify` (`:187-197`) stays as the 2027-01-01
  historical record. The gate criteria (`eligible`) are unchanged for the
  pre-retirement tick.
- Accepted trade-off: the pre-retirement `router_fallback.jsonl` evidence is
  no longer read by the job after retirement; it is frozen and cited by the
  gate journal/audit. If `main` prefers, `_check_router_fallback` can be kept
  unchanged as a static-evidence assertion (it reads a frozen file and still
  reports `rows_since_flip`), at the cost of keeping a dead field; not
  recommended.

## 5. Behaviour-contract sections touched

Retirement PR must update these `docs/behaviour-contract.md` sections in the
same change; no section is edited by this proposal:

- **sec 1 Message lifecycle** (`:51-153`): the "run finishes a message into a
  terminal state" bullet (`:83-92`) and the stage ownership text now assume
  the `runner_router` fallback. Note that `claim_enqueue`/`plan_retry`/
  `question_answer_resume` are direct `runner_stages_v2` calls and a stage
  exception propagates to the supervisor worker-crash failure path
  (`runner failed`, `inbox.fail`), not a legacy stage answer.
- **sec 2 Result shape** (`:154-220`): `validate_result` and
  `verify_retry_fail` are direct v2 calls; a v2 exception follows the same
  worker-crash failure path instead of a legacy validation/verify decision.
  The fatal-shape and optional-field rules are unchanged.
- **sec 3 Guard rules** (`:221-314`): state the post-retirement adapter
  behaviour (direct `guard_rules.evaluate`, exception -> non-zero hook exit
  with traceback in the hook result, fail-open allow because `tool.pre`
  entries are plain string hooks). Also re-point the rule-list citations that
  name legacy `guard-tool.py` rule lines (contract `:223-292` rule list cites `guard_legacy.py` and retained adapter lines `:242,286,290`, and the expansion bullet at `:1020-1024` cites the adapter and v2 engine):
  Step 1b (#1730) has already moved the legacy `evaluate` to
  `guard_legacy.py:1828` (2,168 lines) and the rule bodies to
  `guard_rules.py` (2,937 lines), leaving `guard-tool.py` a 598-line adapter,
  so those `guard-tool.py:<line>` citations no longer resolve to rule bodies;
  re-point each to `guard_rules.py` (or the retained adapter, e.g.
  `guard-tool.py:188-274`, `:400-429`, `:451-521`) in the retirement PR.
- **sec 5 Memory injection (prompt composition)** (`:360-474`): the
  "Prompt builder v2" bullet (`:440-457`) drops the `AGENTS_PROMPT_BUILDER_V2`
  off/shadow/on flag and shadow log, makes `prompt_builder_v2.compose` the
  only composer, and records that a `compose` exception propagates to the
  supervisor crash handler (run failed). The "Runner stages v2" bullet
  (`:458-474`) drops `AGENTS_RUNNER_STAGES_V2`, `runner_router.py` and
  `runner_stages_legacy.py`, states the direct v2 calls and exception
  propagation, and retires the `runner_stages_v2.jsonl` shadow stage with the
  router. Record the worker-crash traceback emission from sec 4 so a
  `compose` or runner-stage exception appears as a `Traceback` line in
  `supervisor.log`; update readiness Step 5
  (`docs/rewrite-parity-audit-readiness.md:1778-1872`) with the same
  requirement. The P3 bullet (`:376-391`) says both composers render the
  block; update to the single composer.
- **sec 14 Limits, spend and provider** (`:970-1083`): the "Named shadow
  expansion profile" bullet (`:1011-1082`) cites guard-tool `_load_rules`
  (`guard-tool.py:175-185`
  `_apply_expansion_profile` and `:188-274` `_load_rules`, while
  `guard_rules.py:389-400`, `:403-493`, `:496-502` is unchanged) and the on-week gate; keep the
  cap read sites (they survive in the adapter) and update the on-week gate
  sentence (`:1054-1082`) for the disabled 6h job and the Step 5 report change
  (no `fallback` field; supervisor check retained). Re-point the remaining
  `guard-tool.py:<line>` contract citations (sec 3 rule list and sec 14) in
  the retirement PR now that Step 1b has landed.
- **sec 8 Rewrite-phase freeze and org.json audit** (`:659-767`, not in the
  task's list): the "CLI and metrics v2" bullet (`:705-761`) is the metrics
  router's main contract text. Update the `AGENTS_METRICS_V2` flag/fallback
  description (`:713-716`) to direct `metrics_v2.snapshot` and record the
  exception behaviour (web HTTP 500 / CLI non-zero) and the
  `metrics_router.py` deletion.
- **sec 13 Panel UI** (`:883-969`, also not in the task's list): the panel
  metrics bullet (`:908-915`) cites `metrics_router.snapshot`; re-point it to
  `metrics_v2.snapshot` and keep the unchanged payload/Prometheus contract.

## 6. Decisions confirmed by `main` and approved by `reviewer`

`main` confirmed all three decisions on 2026-12-27
(https://github.com/Qwarkster/agents/pull/1731#issuecomment-8131636073;
shared memory `main.f12-option-a-confirmed-2026-12-27`); `reviewer` approved
head `5c933c5` (`Verdict: approve 5c933c5`) and PR #1731 MERGED 2026-12-28T04:10Z.
The retirement PR, including Option A, is deferred to the 2027-01-15T13:15Z
re-audit unless that re-audit pulls it earlier; the 2027-01-01 gate/clock facts stand:

1. Accept Option A: propagate v2 exceptions at guard/prompt/runner/metrics
   and retire `shadow.record_router_fallback` + `test_router_fallback.py`.
2. Accept removing the `guard-tool.py:593-594` blanket swallow so guard-engine
   errors surface as a `status="error"` hook trace (fail-open allow under the
   existing plain-hook policy), not a fail-closed deny.
3. Accept deleting `_check_router_fallback` from `track4_onweek.py` and
   keeping `_check_supervisor_log` as the sole post-retirement exception
   check, with the retirement PR emitting a traceback on the worker-crash
   path (`Supervisor._on_done`, sec 4) so a prompt/runner exception is visible
   to the existing `Traceback` scan; accept the contract edits in sec 1, 2, 3,
   5, 8, 13 and 14 and the readiness Step 5 update in the same retirement PR.

## 7. Scope of this slice

Docs-only new file linked from `docs/rewrite-retirement-pr-plan.md`. No code,
flag, `copilot.env`, `org.json`, `schedules.json`, `rewrite.freeze`, SI row,
`KNOWN_STALL_GAPS`, static asset or gate change. Step 1a (#1727), 1b (#1730)
and 1c (#1726) landed before this citation/status refresh; the doc is
re-anchored at `origin/main` `6f6bd57` on 2027-01-01 (previous refreshes `b0726c6`, `5460a42`).
