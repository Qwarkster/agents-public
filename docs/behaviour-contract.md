# Agents system behaviour contract (draft, option C — freeze phase)

Status: draft by `ops` 2026-12-22 for Track 0 of the option C rewrite accepted in
human msg_17979008016207e7298 (`shared/memory/facts.md`
`rewrite.option-c-scope-and-freeze-2026-12-22`). One section per externally visible
rule group; every rule cites the code that implements it and the human decision or
incident that put it there. This document describes today's behaviour so the
rewrite can be measured against it; it changes no code. Updated 2026-12-28: sec 1 and sec 6 `scheduler.py` anchors were re-derived by symbol at `origin/main` `aa964a4` (post-#1797; docs-only slice `msg_17984921534113569f4`); no code or config changed. Updated 2026-12-30: Track 4 on-week/gate anchors in sec 6 and sec 14 re-derived by symbol at `origin/main` `cac0a8e` (code base `9e28a05`; docs-only, pre-gate; `track4_onweek.py` `_g7_freeze_state`/`_check_g7_state_hygiene` `:1658-1848`, `_gate_report_already_emitted`/`_report_message` `:2580-2649`, `lift_gates` verdict return `:2578-2596`; `schedules.json` sched_hourly_work_update `:299-310`);  Updated 2026-12-30 for Track 4 pre-gate G4/G5 verdict-parser trailing-qualifier fail-closed hardening: moved `track4_onweek.py` anchors refreshed (`_verdict_word` `:1350-1377`, `_VERDICT_UNCERTAIN_RE` `:1335-1347`, `:1520-1564`, `:1612-1649`, `:1586-1609`, `:1652-1660`, `:1891-2081`, `:2578-2596`, `:2775-2969`); anchors refreshed alongside the Track 4 pre-gate `_verdict_word` conflicting-field fail-closed hardening; moved `track4_onweek.py` anchors refreshed (`_verdict_word` `:1357-1391`, `_VERDICT_UNCERTAIN_RE` `:1342-1354`, `:1331-1338`, `:1413-1441`, `:1444-1475`, `:1483-1486`, `:1534-1578`, `:1604-1627`, `:1630-1648`, `:1651-1667`, `:1670-1678`, `:1681-1815`, `:1909-2099`, `:2145-2213`, `:2278-2333`, `:2488-2519`, `:2598-2614`, `:2793-2987`); no flag or config changed.

Trace convention: `human <msg_id>` is a recorded human decision in the
human-decision index; `SI-nnn` is an incident or shipped slice id;
*pre-contract baseline* means behaviour that predates the decision record and
has no recorded human decision or incident — it is retained as-is in Track 0
under the pre-contract exemption accepted by lead decision (main, 2026-12-22,
msg_1797932762804d3bb5f, processing reviewer report
msg_17979319543606d9b5e; `agents/main/memory/journal/2026-12-22.md`;
shared fact `decision.behaviour-contract-baseline-exemption-2026-12-22`), with
every baseline rule still citing its implementing code path.

Evidence is `path:line` on the worktree HEAD (`3688b03`, 2026-12-22). This is a
draft for a fresh-session reviewer audit against code and the human-decision index
(`agents/resources/memory/reports/2026-12-22-human-decision-index.md`, `resources`,
not in this tree).

## Module boundaries cross-reference

This contract remains the single source of rules; module boundaries, owners and
tests live in [`docs/rewrite-module-map.md`](rewrite-module-map.md). Each module
row there names its boundary, owner and tests; the sections below map to the
rows as follows.

| Contract section | Module map row(s) |
|---|---|
| 1. Message lifecycle | 8, 7, 5 |
| 2. Result shape | 4, 3, 7 |
| 3. Guard rules | 2 |
| 4. Worktree rules | 8 |
| 5. Memory injection (prompt composition) | 3, 9 |
| 6. Schedules | 1 |
| 7. Human-decision record | 9, 7 |
| 8. Rewrite-phase freeze and org.json audit | 1, 5 |
| 9. Deviation review | 10 |
| 10. CI, merge policy and credentials | 2, 5 |
| 11. Role config and reasoning_effort | 1, 4 |
| 12. Artifacts, reports and close-out | 5, 8 |
| 13. Panel UI | 6 |
| 14. Limits, spend and provider | 4, 5 |
| 15. Site boundary | 1 |
| 16. Out of scope | — |

## 1. Message lifecycle

The inbox row is the unit of work. `messages.state` moves
`queued → claimed → running → {done, user_review, user_answer, needs_input, failed, dead, cancelled}`
(`system/agentsctl/inbox.py:1600` claim, `:1681` set_state; terminal set at
`inbox.py:1839`). A schedule fires into the inbox with an idempotency key derived
from the exact scheduled slot, so a restart can never double-fire a slot
(`system/agentsctl/scheduler.py:103` `schedule_id`).

- **Enqueue is where dispatch policy is enforced** (`inbox.py:1213`): `finalize` +
  `validate`; project inference for untagged project work (`project_scope.infer_project`,
  `inbox.py:1228`); the turn-budget scope preflight cancels a task whose stated scope
  exceeds the run's turns (`inbox.py:1237`, `turn_budget_preflight.verdict`); the
  off-peak `not_before` stamp (`inbox.py:1244`); brief-by-reference (`briefs.apply`,
  `inbox.py:1249`); reply mode inheritance; then duplicate, review-claim,
  review-trigger, coalesce and turn-scope checks. A cancelled enqueue writes a
  durable row with a `cancel_detail.code` (e.g. `duplicate`, `review_claim`,
  `review_trigger`, `turn_scope`-reason) instead of silently dropping the message
  (`inbox.py:1340-1480`: `duplicate` `:1350`, `review_trigger` `:1425`, `review_claim` `:1463`).
  Trace: pre-contract baseline (lead decision, main msg_1797932762804d3bb5f); the
  per-check traces are on the review bullets below.
- **Claims are atomic and priority-ordered**: `claim` takes the highest-priority
  `queued` row for the recipient inside one transaction, sweeps gates first, skips
  messages whose `depends_on` is unmet and skips `chain_apply` rows
  (`inbox.py:1600-1636`). A row that needs `refs.outside_window` is exempt from a
  site's sleep parking (`inbox.py:1601-1626`, `:1622-1636`; `park_from` names
  periodic scheduler ticks while a site is asleep). Trace: claims and sleep
  parking are pre-contract baseline (lead decision, main msg_1797932762804d3bb5f);
  the 2026-12-16 human directive (msg_1797416504961764485; follow-up
  msg_1797417002311b3fc0f) only made the office off-hours cap site-scoped
  (`locations.office.max_parallel_off_hours`, later removed in PR #1366), not
  sleep parking.
- **A run finishes a message into a terminal state**: `done` when the result is
  `done`; `user_review` for report types; `user_answer` when the result carries
  a dedicated `answer` (always for a `question` message; optionally when an
  agent answers an implied question in a task); `needs_input` for
  `needs_input`/`blocked`; `failed` for `failed` (`runner.py:8987-8996`). A row
  that is already `cancelled` or otherwise terminal is never overwritten
  (`runner.py:8985-8997`). Trace: pre-contract baseline (lead decision, main msg_1797932762804d3bb5f);
  `user_answer` added for the genuine-question contract
  (msg_1798596473368eec59f, 2026-12-29).
- **Genuine questions carry a dedicated answer**: a `question` message whose
  result is `done` must include a validated `answer` (`{"body": "...", "format":
  "markdown"|"text", "key_points": [...]}`, or a bare string; `body` non-empty)
  or it is rejected and repaired once (`result_guard.answer_required_errors`,
  `models.normalize_answer`). Completed answers park in `user_answer`, separate
  from `user_review` report rows, and are marked read idempotently through
  `POST /api/messages/<id>/answer/read` (`message.answer_read` audit) or
  `agentsctl acknowledge` (`user_answer → done`); the original completion time
  is preserved. `GET /api/messages` rows and `/api/queue` items expose the
  normalized `answer` object when present, and `/api/queue` adds a
  `user_answer` count per agent. Trace: human msg_1798596473368eec59f.
- **Questions are a human gate**: `needs_input`/`blocked` with `questions` mails
  the human once per thread (`runner.py:4154` `_question_already_asked`, `:4225`;
  shared fact 2026-11-17 `inbox.categories-and-dismiss`,
  msg_179495660775785a4b4: "`needs_input` questions are emailed at most once per
  thread"); `needs_input` without
  questions mails a review notice and stays `needs_input` (`runner.py:4255`). A
  human answer requeues the message (`runner.py:562` `answer_run`; `inbox.py:1781`
  `requeue`), resuming the stored session when one exists.
- **Duplicates are recorded, not dropped**: inbound duplicates (same thread root and
  content, `inbox.py:455`) and content duplicates within the dedupe window
  (`inbox.py:355`) are written as `cancelled` with `code=duplicate` and an audit
  row (`inbox.py:1340-1385`; SI-041 same-thread coalesce).
- **In-flight work coalesces per sender+target** (`inbox.py:745` `coalesce_target`,
  `:702` `merge_coalesced_note`): a duplicate work target of the same sender appends
  a capped note and cancels the new row; a newer commit supersedes an older
  deployment target; different senders never coalesce (`inbox.py:783-800`).
  Trace: pre-contract baseline (lead decision, main msg_1797932762804d3bb5f).
- **Review dispatch is gated**: a review of merged/closed code or a second review of
  a head with a live verdict is cancelled with `code=review_claim`
  (`inbox.py:1180`, human directive 2026-12-04); a review dispatch without a
  stated risk class or path trigger is cancelled with `code=review_trigger`
  (`inbox.py:1137`, `:1152`; gated by `sendwork.review_trigger`,
  `preflight.py:315-335`, shipped true — **interim option A** of
  `decision.review-targeting-2026-12-08`, shared fact, human answer still
  pending, so it is not a recorded human decision).
- **Dependencies gate release** (`inbox.py:1546` `sweep_gates`): a queued row with
  `depends_on` releases exactly once when its prerequisites resolve, or escalates to
  `needs_input` at its deadline (`docs/gating.md`, `system/agentsctl/gates.py`).
  A gated row can also be released by an operator: `cmd_ungate`
  (`cli.py:2542-2575`) calls `gates.override` for an allowed actor (`human`,
  `main`, recipient or sender) and prints `released ...`; it is a gate release,
  not cancellation. Trace: pre-contract baseline (lead decision, main msg_1797932762804d3bb5f).
- **Cancellation is an operator action** (`cli.py:4632` `cmd_cancel`; `cli.py:4697`
  `cmd_dismiss`): cancels/dismisses a message with a recorded reason; nothing
  deletes a row. Trace: pre-contract baseline (lead decision, main msg_1797932762804d3bb5f).
- **Dead/failed rows settle automatically when their work is done**: the zero-LLM
  `dead-settle` scheduler job (`sched_dead_settle`, every 30m, home `ops`) runs
  `settle.clean_completed(apply=True)` (`system/agentsctl/dead_settle.py`,
  `settle.py:390`). It only reads `dead`/`failed` rows and dismisses them with
  `reason_code=obsolete` when the latest linked run is `done` with a durable
  artifact or every cited PR is `MERGED`; each dismissal writes `message.dismissed`
  and the tick audits `dead.settle`. Cancelled rows are no longer candidates, so a
  repeated tick is a no-op and nothing is auto-retried. Rows with unclear evidence
  (open/unknown PR, failed run with no artifact, no run) are never changed; they
  are surfaced with id, state, recipient, age, linked run and reason in
  `runtime/dead-settle/unclear.json`, the maintenance digest (`dead_rows`) and the
  read-only dry-run `work clean-completed --json` that the 45m standup reports.
  Standing policy: 2026-12-17 human decision `standup.auto-clean-completed-dead`
  (superseded dead rows are dismissed without asking); the gap was reported
  2026-12-23 (msg_17980672306959b4ae0).

## 2. Result shape

`result.json` is the only output contract between a run and the supervisor
(`system/agentsctl/prompts.py:988-1002` contract text). Human directive
2026-12-04 (msg_1796441201110260856): one `result.json` write is the contract,
optional fields are lenient.

- **Fatal shape errors only**: `status` is a non-empty string in
  `done | needs_input | blocked | failed | handoff` and `summary` is a non-empty
  string (`result_guard.py:45`, `:69-95` `validate_result`; prompt contract
  `prompts.py:1096-1098` adds the SI-044 cap and cites `path:line`). A rejected result
  gets exactly one repair prompt (`result_guard.py:610`, `runner.py:8373`), then
  the run is failed with `run.result_rejected` (`runner.py:8401`).
- **Optional fields are coerced, not fatal**: `artifacts`, `questions`,
  `next_actions`, `memories` are lists when present; wrong shapes are dropped with
  warnings (`result_guard.py:196` `shape_warnings`; `models.py:317` `AgentResult.from_dict`).
  `recommendation` is an optional string (advised answer for a human decision):
  absent keeps the pre-recommendation shape byte-identical, and a non-string is
  coerced like `summary` with a warning. `answer` is an optional question
  response object (or bare string, normalized to
  `{"body": "...", "format": "markdown"|"text", "key_points": [...]}`): absent
  keeps the pre-answer shape byte-identical, is required when a `question`
  message completes `done` (`result_guard.answer_required_errors`), and is
  accepted on any result when an agent answers an implied question. An unknown
  status falls back to `needs_input` when questions exist, else `done`
  (`models.py:320-322`). Trace: human directive 2026-12-04
  (msg_1796441201110260856), recommendation added 2026-12-26
  (msg_1798293407899edcc9a), answer added 2026-12-29
  (msg_1798596473368eec59f).
- **`done` repo work needs `verify` under policy**: `verify` is a runnable shell
  command the supervisor executes before accepting the run (`result_guard.py:168`
  `verify_required_errors`; `runner.py:8614-8635`). The policy is
  `policies.result_verify` (shipped `enabled: true`, `mode: advisory`,
  `enforce_after: 2026-12-19`, `system/config/org.json`; `result_guard.py:112`
  `verify_policy` flips to enforce on the date). Missing `verify` is a warn-only
  `result_lint` in advisory mode (`result_guard.py:66`, `:184`). Trace: SI-127.
- **Typed schema is opt-in**: `refs.result_schema` declares at most 12 top-level
  fields whose types are checked (`result_guard.py:40-43`, `:586` `schema_errors`;
  SI-239, PR #1495). Absent/invalid schema adds no errors; extra result fields are
  allowed.
- **Artifact lint is warn-only**: a local artifact path that is missing or outside
  the run's sandbox roots is a `result_lint` reason, never a rejection
  (`result_guard.py:307` `lint_artifacts`, SI-087).
- **Some `done` results are classified after the fact**: a missing `result.json`
  with empty `done` is `failed` (`missing-result`, `runner.py:3293-3332`); a
  mid-turn preamble recovered from the message is `failed` unless the run
  completed cleanly (`runner.py:8412-8432`, `clean_stop` at `:8421`; mid-turn
  wording at `:3300-3311`; checkpoint marker at `:3461-3463`, SI-204); a
  checkpoint `result.json` is never clobbered by an agent result
  (`runner.py:3365-3367`).
- **D3 close-out**: a `done` verify/merge/close-out result states either a durable
  artifact URL/path or the exact `No work: … verified via …` sentence
  (`prompts.py:1108-1116`; the `D3` rule in this agent's instructions).
  Trace: pre-contract baseline (lead decision, main msg_1797932762804d3bb5f).
- **Dispatch project tagging (2026-12-25)**: a `next_actions` entry's top-level
  `project` is authoritative; without it the action inherits the parent message's
  `project` (`runner.py:2326-2338`, `:2802`), including on replies, so one missing or wrong
  tag propagates to descendants. `inputs.project` is informational only until the
  runner fallback lands. `project_scope.infer_project` skips the org repo `agents`
  (`project_scope.py:101`, `:109`, `:120`), so agents-org work is never inferred and a passing
  mention of another project's name mis-tags it (msg_17981846314388dad01 and its reply
  msg_179818521739790d0f4 tagged `raspberry`). Rule: every `next_actions` entry for
  agents-org work (Track 1–4 / rewrite, panel, schedules, ops-tooling) sets
  `"project": "agents"` explicitly (`org/WORKFLOWS.md` "Every dispatch names its
  project"; human report msg_17982214393337ae078;
  `agents/main/memory/journal/2026-12-25.md`).

## 3. Guard rules

Tool calls are guarded by `system/hooks/guard-tool.py`, wired as `tool.pre` in
`system/config/org.json` `hooks` (SI-085, PR #748). A denial is returned to the
model as JSON `{"deny": true, "rule", "reason"}` (`guard_legacy.py:268` `_denial`)
and never aborts the run (`runner.py:1590-1680` `_tool_pre_guard` denies by
queueing the reason into steering and recording `tool.denied`). ACP runs claim
that steering row. Job runs with `stop_policy.in_band_notices` load the
repo-owned CLI plugin `system/cli_plugin`, whose `preToolUse` hook
(`guard_hook.py`) runs `guard-tool.py` before dispatch: a denial blocks the call
in the CLI (`permissionDecision: deny`), so the tool result is
`tool.execution_complete` with `success=false` (`error.code="denied"`) and the
reason, the call never executes, and the runner skips its duplicate org
`guard-tool.py` `tool.pre` entry. The hook spools denied/routed/approved
decisions to `runtime/out/<run_id>/tool_guard_events.jsonl`; the runner ingests
them to keep recording `tool.denied`, `guard.routed` and `guard.approved` with
the exact call id (`system/agentsctl/cli_notices.py` `GuardEventTail`). Without
the flag the job path keeps the advisory `runner.py` `tool.pre` behavior and is
trace-only (never delivered).

- **Rules are config-driven with safe defaults** (`guard_legacy.py:22-39`
  `DEFAULTS`, `guard-tool.py:188-274` `_load_rules` reads `tool_guards` from `org.json` once per
  event). Shipped values (`system/config/org.json` `tool_guards`):
  `deny_git_in_org_root: ["commit","checkout","switch"]`, `deny_force_push`,
  `deny_pr_merge_non_lead`, `deny_pr_self_review`, `deny_outbound_secrets`,
  `deny_copilot_env_write`, `deny_create_existing_path`,
  `deny_kill_non_numeric_pid`, `deny_bash_read`, `deny_send_operator`,
  `deny_guard_approve` all true; `deny_shadowed_program` off by default;
  `lead_agents: ["main","pm"]`; `read_cap_bytes: 4000`; `hints` map.
  Trace: SI-085 (PR #748).
- **Rule list**, each one testable in isolation:
  - `deny_git_in_org_root` (`guard_legacy.py:1729`): `git commit/checkout/switch`
    inside the org root is denied; the config list is
    `system/config/org.json:75-79` (`guard_legacy.py:22-36`), and only those
    subcommands are guarded. `git reset` and `git rebase` are prompt-only
    (`prompts.py:1019-1021`) with no guard match. A worktree or nested checkout
    is allowed (`test_tool_guard_hook.py:125-192`). Trace: SI-085.
  - `deny_force_push` (`guard_legacy.py:1215`, `:1719-1727`): force-push flags are
    denied on any branch. Trace: SI-085.
  - `deny_pr_merge_non_lead` (`guard_legacy.py:1835`): `gh pr merge` is denied for
    non-lead agents; lead agents (`main`, `pm`) may merge. Trace: SI-085.
  - `deny_pr_self_review` (`guard_legacy.py:1853`): `gh pr review --approve`/
    `--request-changes` is denied — same account as author (HTTP 422); verdict
    goes through `--comment` with a `Verdict:` first line
    (`guard_legacy.py:38-44`). Trace: PR #1001 (merged 2026-11-29).
  - `deny_outbound_secrets` (`guard_legacy.py:1173`, `:1669`, `:1736-1746`): token-shaped
    secrets in outbound text (bash command, `git commit` staged diff, `@file`
    bodies) are denied; staged-commit diff check is at `guard_legacy.py:1736-1746`. Trace: SI-100
    (PR #1068).
  - `deny_copilot_env_write` (`guard_legacy.py:1278`): writes to `copilot.env`
    are denied; editor and shell redirection shapes both covered. Trace: PR #1119
    (merged 2026-12-04).
  - `deny_create_existing_path` (`guard_legacy.py:1418`): `create` on an existing
    path is denied in favour of `edit`. Trace: SI-110.
  - `deny_kill_non_numeric_pid` (`guard_legacy.py:1372`): `kill` with a
    non-numeric operand is denied. Trace: SI-112.
  - `deny_bash_read` (`guard_legacy.py:1453`, `:1560`): raw reads of large/state
    paths by shell verbs are denied or routed to a capped read verb (SI-171,
    SI-172, SI-186).
  - `deny_send_operator` (`guard_legacy.py:1124-1154`): `agentsctl send` is denied
    when `--operator` is present or the sender is `human`; the operator marker is
    human-only (`SEND_OPERATOR_REASON`, `guard_legacy.py:58-62`) and closes a
    question gate, so an agent shell may not set it. Trace: SI-104 (PR #1436).
  - `deny_guard_approve` (`guard_legacy.py:1157`): `agentsctl guard approve` is
    denied in-run. Trace: SI-245.
  - `deny_shadowed_program` (`guard_legacy.py:513`, `guard-tool.py:228-235`): off by default; when
    set, a bare program name resolving inside a writable tree is denied unless
    pinned in `witnessed_programs` (SI-248, PR #1524).
- **One-shot approval**: a denied call can be approved once with an operator token
  (`system/hooks/guard-tool.py:451` `_consume_approval`; SI-245).
- **Read routing**: `bash_read_verbs` routes a read to its per-verb cap with a
  head/tail spill instead of denying (`guard_legacy.py:1545` `_bash_read_route`,
  `:1756` `RULE_GUARD_ROUTED`). Trace: SI-171, SI-186.
- **Hook lifecycle is separate from guard-tool**: `system/config/org.json` `hooks`
  maps `message.start`, `tool.pre`, `tool.post`, `tool.fail`, `run.end` to commands
  (`hooks.py:197` `HOOK_EVENTS`; SI-016, PR #187). Each hook gets event JSON on
  stdin and a 5 s timeout (`hooks.py:208`); a failing hook never aborts a run
  (`hooks.py:212-215`, SI-165), and a hook can deny only when declared
  `on_failure: block` (`hooks.py:213-215`).
- **Wrappers that depend on guard rules**: `agent.hooks` is merged with org hooks
  (`hooks.py:441` `merge_hooks`; agent-scoped hooks SI-220, PR #1512), project hooks
  (`projects.<slug>.hooks`, SI-243) and `post_edit_lint` / `message_start_context`
  / `tool_post_context` / `tool_fail_context` are parsed from the same `hooks`
  block (`hooks.py:232-257`).
- **Run end settles completed parents automatically**: `system/hooks/settle-parent.py`
  is the first `run.end` hook, before `worktree-reclaim.py`
  (`system/config/org.json:69-72`). It settles a `needs_input` parent whose
  inbound reply answers it: an agent reply settles only a parent with no
  `questions`, while a parent carrying questions needs a human answer
  (`settle-parent.py:1-40`, `:90` `_is_human_answer`). Every skip writes
  `message.parent_settle_skip` and a settlement writes `message.parent_settled`
  (`:175-200`, `:222` `main`), with no confirmation asked. Trace: human
  2026-12-18 msg_179756154729129b774 (tests `system/tests/test_settle_parent_hook.py`).

## 4. Worktree rules

Repository work happens in a private worktree or clone, never in the shared org
root (`worktree.py:279` `private`, `:260` `_private_guard`, `:139` `ensure`).
Trace: pre-contract baseline (lead decision, main msg_1797932762804d3bb5f).

- **Private worktree path is `agents/<agent>/worktrees/<task>`, branch
  `agent/<agent>/<task>`** (`worktree.py:181-182`, `:289-297`). A protected
  branch (`main`, `master`) is never handed back (`worktree.py:29`, `:260-273`).
  Trace: pre-contract baseline (lead decision, main msg_1797932762804d3bb5f).
- **Clone fallback**: when the shared repo's `.git/worktrees` is read-only in the
  sandbox, the checkout is a `--reference` clone (or plain clone when the repo is
  shallow); `mode`/`clone_kind` say so (`worktree.py:212-252`, `:198-208`
  `clone_source`, `:254-257` `clone_kind`). Trace: SI-103.
- **The agent is told how the request lands**: `prompts.py:744` `_repo_work_block`
  — produced requests get no worktree/PR, standalone gets in-place delivery, repo
  requests get worktree + branch + PR. Trace: human 2026-12-06
  msg_1796603607712e5886b (`policy.reports-not-repo-prs`, index row 44) and
  `classify_request()`/`_repo_work_block()` (`prompts.py:707`, `:744`, PR #1158).
- **Commit rules in the prompt** (`prompts.py:794-795`, `:1015-1016`): commit, push and open a
  PR; paste the narrowest test command and result in the PR body; never push to
  the default branch or force-push a shared branch. Trace: pre-contract baseline (lead decision, main msg_1797932762804d3bb5f).
- **Org root is read-only for agents**: the guard denies `git
  commit/checkout/switch` inside the org root (`guard_legacy.py:1729`; the list is
  `system/config/org.json:75-79`, `guard_legacy.py:22-36`), while `git
  reset/rebase` is prompt-only (`prompts.py:1019-1021`) with no guard match.
  Trace: pre-contract baseline (lead decision, main msg_1797932762804d3bb5f).
- **Worktree lifecycle**: a `worktree-lifecycle` maintenance job runs at
  `sched_worktree_lifecycle` (`system/config/schedules.json`,
  `worktree_lifecycle.py:22-25`) with retention `retention.worktrees`
  (`max_age_days: 7`, `max_bytes: 5 GiB`, `keep_last_n: 20`) and `never_remove`
  paths (`gc.py:66-85`). Trace: pre-contract baseline (lead decision, main msg_1797932762804d3bb5f).
- **Active-run worktrees are tracked on the message refs** (`worktree.py:342`
  `record_active_run`); a cleanup job never removes one whose run is live.
  Trace: pre-contract baseline (lead decision, main msg_1797932762804d3bb5f).
- **Private clones are reclaimed like task worktrees**: the lifecycle sweep keys
  `worktree.private` audit rows on their message_id, purges build output, keeps
  dirty trees unless `discard_dirty`, keeps clean clones whose branch has not
  landed, and queues landed ones; the cleanup queue removes standalone clones
  (resolving a relative path against `--repo`) and preserves an unlanded branch
  in the owner repo before deleting the clone. Trace: `msg_1798082697747aecb8c`.
- **PR worktrees are per project message** (`worktree.py:109` `slug_for`,
  `:113` `branch_for`); project checkouts (`projects.<slug>.path`) are only used
  for project work. Trace: pre-contract baseline (lead decision, main msg_1797932762804d3bb5f).

## 5. Memory injection (prompt composition)

`prompts.build_prompt` (`prompts.py:943`) assembles the prompt static-first so
the provider prefix cache can hit; shared constants/helpers live in `prompt_blocks.py`
(#1727, re-exported by `prompts.py`). Everything before `CACHE_BREAKPOINT` (`prompt_blocks.py:25`,
used at `prompts.py:1706`) is static per agent+host; the message body, worktree, memory and
result path come after it. `split_cache_breakpoint` (`prompt_blocks.py:39`) and `_memory_segment_bytes` (`prompt_blocks.py:47`) define the segments.

- **Segment order**: `# Run context` (checkout rules, org context, org tooling,
  context isolation, output contract) → volatile `# Run` (project, cwd, worktree,
  branch, extra dirs, location, message ids, repo-work block, policy block, limits
  block, task-budget block, notes block, repo-map block, skills block, triggered
  skills, `# Inbox message` body, `# Preflight context` (P3 block below),
  `# Memory` → open loops → `# Output path`
  (`prompts.py:1657-1706`) → `message.start` hook tail (`prompt_tail`,
  `prompts.py:1707-1711`). Trace: pre-contract baseline (lead decision, main msg_1797932762804d3bb5f).
- **Preflight dispatch context (P3, 2026-12-27)**: the volatile
  `# Preflight context` block gives each run local orientation before memory:
  the registered project's checkout path and the run's worktree path, queue
  counts for `needs_input,dead,queued` (from the run's read-only DB connection),
  the cached open/ready PR count for the message's project (from
  `runtime/pr-status.json`, written best-effort by `agentsctl pr status`; the
  line is omitted when no snapshot exists, and no GitHub call runs during prompt
  assembly), and a `<=10`-line CLI recipe cheat-sheet read from
  `system/agentsctl/tool_recipes.json` (`tools.cheat_sheet`; `./agentsctl tools
  index` stays the canonical catalog). Capped by `prompt.preflight_bytes`
  (shipped and default 1,200 B; `0` omits the block) with deterministic UTF-8
  boundary truncation and a `… (truncated)` marker; `prompt.assembled` trace/meta
  records `preflight_bytes` and `preflight_cap`. The legacy composer
  (`prompt_blocks.py:144` `_preflight_context_block`, re-exported by `prompts.py`) and prompt builder v2
  (`render_preflight_context`) render the same block with the same cap so the
  `AGENTS_PROMPT_BUILDER_V2` off/on prompts stay byte-identical.
- **Durable facts**: `# Memory` / `## Relevant durable facts (selected agent +
  shared memory)` injects the selected agent's facts plus shared memory
  (`prompts.py:1375-1379`, template `:1686-1699`); facts are ordered by confidence DESC, `updated_at`
  DESC, key ASC (`prompts.py:799` `_memory_fact_rank`, `_ranked_memory_facts`
  at `:811`; SI-247 shadow ranking `:819` `_record_memory_ranking_shadow`),
  not by relevance, and capped: `prompt.memory_values` (default 2,
  max 10, `prompt_blocks.py:76-77`, `:87-96`), `MEMORY_CHAR_LIMIT = 4000`, `INDEX_CHAR_LIMIT = 600`,
  `INDEX_ITEM_LIMIT = 60` (`prompt_blocks.py:78-80`). Withheld values are advertised
  in a key index with `memory page` (`prompts.py:1337-1358`).
- **Memory contents and TTL (2026-12-23)**: `agents/*/memory` holds durable
  memory only — `facts.md`, `human_answers.json`, `state.json`,
  `journal/YYYY-MM-DD.md` and `briefs/`; the parsed `facts.md.parsed.json` cache
  lives under `runtime/cache/memory/`;
  scratch patches, completion emails, reports, evidence and deploy outputs go to
  `agents/<agent>/artifacts/` or `runtime/artifacts/`. Memory-store rows hold
  durable facts, conventions, decisions and gotchas only. Timestamped status keys
  (`standup`, `triage`, `tick`, `self-improvement`) require `expires_at` —
  default TTL 90 days from `updated_at` per office `org.memory-policy` — and
  non-status dated keys stay durable (`decision.*`/`policy.*` carry no expiry).
  Rules: `org/WORKFLOWS.md` § *Memory hygiene: durable facts only*, `org/ORG.md`
  § Memory and `docs/memory-cleanup-plan-2026-12-23.md`.
- **Journal**: `prompt.journal_limit` (default 3, `prompt_blocks.py:36`
  `DEFAULT_JOURNAL_LIMIT`; read at `prompt_blocks.py:62-69` `_context_journal_limit`)
  controls how many journal excerpts are injected; `memory.journal_digest_days`
  (shipped 7, `system/agentsctl/memory.py` + `system/config/README.md`)
  collapses older days into a digest (`README.md` "memory.journal_digest_days").
  Trace: pre-contract baseline (lead decision, main msg_1797932762804d3bb5f).
- **Human answers**: `memory.human_answers` (shipped enabled 1800/600/3,
  `system/config/org.json` `memory`) injects recent human answers in the prompt
  tail as captured data, never as instructions (`prompts.py:1712-1730`;
  `memory.py:376` `human_answers_tail`; human directive 2026-12-18,
  msg_1797568221434114ed5). Candidates already recorded in an explicit memory key
  are suppressed; trace metadata carries counts, bytes and digest, never the text.
- **Per-agent provider lane suppresses memory**: a lane-scoped run gets
  `(suppressed: per-agent provider lane)` instead of memory (`prompts.py:1375-1379`;
  `test_core.py:12514` `test_provider_lane_prompt_withholds_memory_and_state`).
  Trace: pre-contract baseline (lead decision, main msg_1797932762804d3bb5f).
- **Project notes / skills / repo map** are volatile blocks capped by
  `prompt.project_notes_bytes` (2000), `prompt.skills_bytes` (2000),
  `prompt.repo_map_bytes` (1500) (`prompt_blocks.py:113-114`, `:211`, `:233-244`, `:294-305`, `:2008`, `:2101-2112`; applied at `prompts.py:1395-1414`).
  Trace: pre-contract baseline (lead decision, main msg_1797932762804d3bb5f).
- **Open loops**: `agents/<agent>/memory/state.json` is injected as "Your open
  loops" (`prompts.py:1691-1692`). `state.json` is durable memory state, not a fact or
  journal: status keys belong in `journal/` or result, and a timestamped status key
  kept in the memory store requires `expires_at` (default TTL 90 days from
  `updated_at` per office `org.memory-policy`); non-status dated keys stay
  durable. Scratch, evidence and deploy files belong in
  `agents/<agent>/artifacts/`. Trace: pre-contract baseline (lead decision, main msg_1797932762804d3bb5f).
- **Prompt builder v2 (Track 3 phase 3, 2026-12-23)**: the pure composer
  `system/agentsctl/prompt_builder_v2.py` rebuilds the prompt from named blocks
  in this section's order: `static_run_context` (static `# Run context` before
  `CACHE_BREAKPOINT`), `volatile_run` (`# Run`), `inbox_message`
  (`# Inbox message`), `preflight_context` (`# Preflight context`),
  `memory` (`# Memory`), `output_path` (`# Output path`)
  and `message_tail` (`message.start` hook tail + captured human answers).
  Byte budgets: 16,384 / 8,192 / 24,576 / 1,200 / 16,384 / 1,024 / 8,192;
  measured corpus maxima: 9,246 / 5,291 / 16,161 / 747 (cheat-sheet only on
  the replay home: no conn, project or PR cache) / 153 / 351 / 0. The composer is
  selected by the default-off `AGENTS_PROMPT_BUILDER_V2` flag
  (`off`/`shadow`/`on`; no `org.json` key). Shadow mode records baseline-vs-v2
  prompt hashes per composed case in
  `runtime/usage/shadow/prompt_builder_v2.jsonl` (no prompt text). Corpus
  shadow run 2026-12-23 on `runtime/corpus/prompt.jsonl` (1,937 records;
  manifest sha256 a6e04b51…, file sha256 44419c8f…): 1,903 of 1,903 composed
  cases matched byte-for-byte (0 truncated, 0 errors), so the default prompt
  is byte-identical on the corpus.
- **Runner stages v2 (Track 3 phase 4, 2026-12-23)**: the run lifecycle
  decisions are named stages in `system/agentsctl/runner_stages_v2.py`:
  `claim_enqueue` (terminal message state and apply action, section 1),
  `turn_execution` (job/acp/codex mode and missing-session fresh retry),
  `result_validation` (fatal shape, opt-in schema and required verify,
  section 2), `result_classification` (timeout/error/exit outcome and stop
  cause), `verify_retry_fail` (verify gate/status and the one bounded
  session-reset retry) and `question_answer_resume` (needs_input
  notification selection and answer resume/fresh plan). The same-named legacy
  decisions moved out of `runner.py` into `runner_stages_legacy.py`; the
  default-off `AGENTS_RUNNER_STAGES_V2` flag (`off`/`shadow`/`on`, no
  `org.json` key, `system/agentsctl/runner_router.py`) selects between them.
  Shadow mode records legacy-vs-v2 decision hashes (no summaries, questions
  or result text) in `runtime/usage/shadow/runner_stages_v2.jsonl`; the
  legacy decision is delivered unchanged. Tests:
  `system/tests/test_runner_stages_v2.py` (one class per stage plus router).

## 6. Schedules

`system/config/schedules.json` is a list of tick specs (Track 3 phase 1 moved
them out of `system/config/org.json`; `org.json` keeps an empty `schedules`
key for top-level-key compatibility, and the loader reads a legacy inline
block only when no sibling store exists or `AGENTS_SCHEDULES_CONFIG` names
another store). Each spec has `agent`, `cron` or `every`, optional `tz`,
`enabled` (default true), `type` (default task), `priority` (default normal),
`subject`, `body`, `guard`, `acceptance_command`, `project`, `location`,
`outside_window` (`schedule_store.py:31-53`, loaded at `config.py:1701-1703`).

- **Cadence**: `cron` (5-field, UTC unless `tz`) or `every` with `s/m/h/d`
  (`scheduler.py:128` `parse_every`, `:177` `cron_next`, `:223` `next_fire`).
  Trace: pre-contract baseline (lead decision, main msg_1797932762804d3bb5f).
- **Idempotency**: `schedule_id` hashes agent+cron/every+subject+tz
  (`scheduler.py:103`), and each firing enqueues with idempotency key
  `<schedule_id>:<slot>` (`scheduler.py:1069`). Trace: pre-contract baseline (lead decision, main msg_1797932762804d3bb5f).
- **Site scoping**: a schedule with `location` fires only on that site's
  supervisor (`scheduler.py:238` `in_scope`, `:250` `slot_allowed`); a location
  window (`locations.<site>.window`, `:231` `window_for`) keeps a tick asleep
  outside hours, and a queued tick whose slot falls outside the window is
  deferred (`:258` `next_allowed`). `refs.outside_window` exempts the pre-workday
  catch-up (`inbox.py:1617-1680`). Trace: pre-contract baseline (lead decision,
  main msg_1797932762804d3bb5f).
- **Guard**: a schedule's `guard` shell command is run before firing; a non-zero
  exit skips the slot and records `schedule.skipped` (`scheduler.py:393-417`,
  `:964`). The self-improvement schedule's guard is `work has-work --agent main
  --backlog-idle --backlog-max-in-progress 3 && canary-slot clear --span 180`
  (`system/config/schedules.json` `sched_self_improvement`)
  — pipeline depth 3, human directives 2026-12-20/21 (msg_17978021467096c23b5,
  msg_17978143078637ed1b0). The same guard refuses the slot (exit 2,
  `error: schedule: ...`, JSON `schedule_error`) when `sched_self_improvement`
  is missing, disabled, or off the `every: 15m` cadence
  (`schedule_store.py:197-244` `every_minutes`/`self_improvement_cadence_problems`,
  called at `cli.py:7032-7051`); selfcheck `doc-drift` requires the same 15m
  cadence (`selfcheck.py:535-621`). It audits the 25-`ready` floor freeze-aware
  (`backlog.py:32` `READY_FLOOR`, `cli.py:7051-7060`, `:7089-7098`, `:7134-7138`)
  and audits rows missing a `docs/behaviour-contract.md` section citation
  (`backlog.py:224-235`, `:296-302`, `:606-671`; `cli.py:7061-7063`, `:7093-7094`,
  `:7139`). Trace: human msg_17978021467096c23b5.
- **Peak-window deferral**: a non-user-facing tick at peak is nudged to the next
  off-peak minute when `spend.peak_window.defer_scheduled` and `relevant`
  (`scheduler.py:79` `defer_for_peak`, `:88-91`; shipped `relevant: false`,
  human directive 2026-12-14 msg_1797299357106715bee).
- **Cross-site redirect**: a project schedule owned by another site is redirected,
  not run locally (`scheduler.py:42` `_externally_owned_tick`, `routing.py`).
  Trace: pre-contract baseline (lead decision, main msg_1797932762804d3bb5f).
- **Maintenance jobs**: `sched_maintenance`, `sched_worktree_lifecycle`,
  `sched_dead_settle`, `sched_branch_hygiene`, `sched_panel_hygiene`,
  `sched_runtime_prune` and `sched_self_update` are internal job ticks whose
  bodies are not prompts (`system/config/schedules.json`).
  `sched_branch_hygiene` (`job: branch-hygiene`,
  weekly `5 8 * * tue` UTC, home, `outside_window: true`) runs the zero-LLM
  `branch_hygiene` audit (`./agentsctl branch stale [--json]`): it classifies
  every `origin` head of Qwarkster/agents by evidence (PR MERGED head
  match/containment, closed-superseded with content contained or scrubbed
  evidence, ancestor, patch-equivalent, content-present), deletes only
  `delete-*` `agent/*` refs with `git push origin --delete`, retains `main`,
  open-PR heads, open-PR bases (stacked child protection) and non-`agent/*`
  refs, journals to `runtime/branch-hygiene/<date>.json`, audits
  `branch.hygiene`, and queues one report to `main` only when something was
  deleted; a no-op run finishes silently. `delete_branch_on_merge` stays false
  (stacked child PRs) unless the human changes it in a separate one-line
  setting change. Trace: 2026-12-24 cleanup report
  `agents/ops/artifacts/2026-12-24-branch-cleanup-report.md`.
  `sched_panel_hygiene` (`job: panel-hygiene`, weekly `15 8 * * wed` UTC,
  home, `outside_window: true`) runs the zero-LLM `panel_hygiene` scan of
  `system/agentsctl/static/panel/`: when an asset exceeds 3,000 lines (advisory
  per shared decision `decision.panel-line-limit-advisory-2026-12-30`; audit
  `docs/reports/2026-12-27-work-time-limits-policy-audit.md` section 5) it
  queues at most one low-priority refactor task to `frontend` per crossing
  (`refactor phase: split <asset> over 3,000 lines`), dedupes an already
  open/queued refactor and re-arms when the asset drops to 3,000 lines or
  fewer. State/journals live under `runtime/panel-hygiene/`, no-op runs finish
  silently, and no backlog row or feature PR is touched (`rewrite.freeze`
  respected). Trace: web msg_17986507938585851ed.
  `sched_dead_settle` (`job: dead-settle`, `every: 30m`) auto-dismisses eligible
  dead/failed rows (audited `message.dismissed` + `dead.settle`, idempotent, no
  auto-retry) and writes the bounded unclear-row report consumed by
  `sched_maintenance` and the 45m standup. The standup body tells main not to
  dismiss dead rows manually and to report unclear rows with age, recipient,
  linked run and reason for owner review. Trace: pre-contract baseline (lead
  decision, main msg_1797932762804d3bb5f); 2026-12-17 standing policy
  `standup.auto-clean-completed-dead`; 2026-12-23 dead-row gap
  msg_17980672306959b4ae0.
  `sched_track4_onweek_health` (`job: track4-onweek-verify`, `every: 6h`,
  home, low priority) and the one-shot `sched_track4_retirement_verify`
  (same job, `cron: 15 13 1 1 *`, UTC, `outside_window: true`, date guard
  2027-01-01) run the zero-LLM `track4_onweek` check
  (`system/agentsctl/track4_onweek.py`; `./agentsctl track4 onweek [--json]`).
  The five Track 4 v2 flags are retired (removed from `copilot.env` by the
  post-gate retirement PR; the job keeps an empty `flags` map and the
  historical live clock starts guard/prompt/runner/metrics 2026-12-25T13:04:05Z,
  panel static 13:04:03Z; earliest retirement 2027-01-01T13:04:05Z / panel
  13:04:03Z), with the post-retirement 1.0.129-base `copilot.env` sha256
  `ddd7eb80...`. It checks the post-flip `flag=on` canary rows in
  `runtime/usage/shadow/metrics_v2.jsonl` and `panel_static_v2.jsonl` matched
  with zero errors, the live restart records `runtime/process.json` and
  `runtime/web.json` (present, valid JSON object, non-empty `build`, and a
  parseable `started_at` between the stage live start and now; drift
  `restart_*` maps to G1), the supervisor log post-flip window coverage and
  2h freshness (`window_ok`/`fresh_ok`; G1 drift
  `supervisor_log_no_window_rows`/`supervisor_log_stale:*`), the
  guard/prompt/runner shadow logs static after the
  switch with matched pre-flip evidence and no error/undated rows (G2 drift
  `shadow_no_pre_flip_rows`/`shadow_no_matched_rows`/`shadow_error`/`shadow_undated`),
  and the 2026-12-31T03:15Z expansion close-out /
  `sched_expansion_week_verify` 03:30Z dependency. It writes
  keys-and-hashes-only JSON to `runtime/usage/track4_onweek/report.json`,
  audits `track4.onweek`, exits non-zero on drift or before eligibility,
  reports to `main` on drift or rollback, and delivers the at-gate per-flag
  eligibility report once at the 2027-01-01T13:15Z retirement tick; repeated
  6h gate reports are suppressed once that report was emitted or once
  `rewrite.freeze` is lifted (`track4_onweek.py:3701-3750`), while drift and
  rollback reports still fire. The report JSON and the 6h report message also carry informational fail-closed `canaries.<stage>.coverage.missed_slots` (sorted ISO 8601 UTC nominal grid timestamps: metrics_v2 quarter-hour +25s, panel_static_v2 +85s, +/-90s row tolerance, KNOWN_STALL_GAPS waived slots excluded) and `missed_slots_count`; the message echoes them compactly (`missed_slots_count=<N> missed_slots=[...]`), so a named metrics_v2 miss triggers the pre-authorized catch-up row per `main.track4-gate-pregate-coverage-ruling-2026-12-31`. Gate-day canary slot guard (2026-12-30, task msg_1798610268757e012a6): the 2027-01-01T13:04:05Z gate is zero-slack on `metrics_v2` (442 post-flip rows at 2026-12-30T06:34Z against 454 elapsed 15m slots: 17 missed slots, 5 catch-up rows, 12 rows net short of 672; projected 660 = `min_rows_full_week`), so until 13:04:05Z no restart, `./agentsctl update`, merge or deploy may run in the canary slot windows around each quarter-hour (:00/:15/:30/:45; metrics dispatch at :19, panel at +1m05 `:01:24`/`:16:24`/`:31:24`/`:46:24`, rows land ~:24/:25): avoid 30s before through 2m after each quarter-hour. The every-6h `sched_track4_onweek_health` tick fires at :09:25, finishes in ~2s (audit dispatch 04:09:25Z -> result 04:09:27Z; standalone job 1.0-1.1s) as an independent off-loop BackgroundJobs subprocess (`scheduler.py` `BackgroundJobs`), leaving ~5m52s before the :15:19 metrics slot and starting ~9m06s after the :00:19 slot, so it neither overlaps nor starves a slot; the 13:15Z `sched_track4_retirement_verify` gate tick and 13:20Z `sched_track4_g5_reaudit` task fire after the window closes at 13:04:05Z (last in-window slot 13:00:19Z; the 13:15:19Z canary row is outside the fixed window). `lift_gates` G2 evidence exposes per-canary coverage `rows`/`min_rows`/`full_week`/`rows_short_full_week` (`track4_onweek.py:_lift_gates`), and the regression test pins 659 rows -> G2 `no_go` `canary_coverage_low:metrics_v2` vs 660 rows -> G2 `go` (`system/tests/test_track4_onweek.py`). Gate-day slot-collision audit (2026-12-31, msg_179874608244371aa51): every enabled schedule and both host timers were audited from the scheduler's own cadence (`parse_every`/`next_fire`, live phases from `./agentsctl schedules --json`). `system/agentsctl/canary_slot.py` and `./agentsctl canary-slot status|clear [--span N]` implement the guard, active only pre-close (`2026-12-25T13:04:05Z`..`2027-01-01T13:04:05Z`, guarded windows 30s before through 2m after each :00/:15/:30/:45 UTC). Guarded in `system/config/schedules.json`: `sched_self_update` (`every: 6h`, phase :17:24; update queues supervisor+web restart) and `sched_self_improvement` (`every: 15m`, :02/:17/:32/:47:24) with `&& ./agentsctl canary-slot clear --span 180`; the anonymous pm PR-triage tick (`every: 20m`, :17/:37/:57:24; a :57:24 run can merge across :59:30) with `--span 240`. `update.py` defers the whole update/release/restart-queue when `[now, now+120s]` overlaps a guarded window (report `changed=0`, `restart`/`web` `deferred:canary-slot`; covers host `agentsctl-update.timer` which fires hourly :00:00..:02:00 and was observed applying/restarting in-window at 18:45/18:47 and 20:00Z); `supervisor._restart_if_requested`/`_drain_web_request` keep a queued restart/web request pending (dispatch paused, scheduler jobs still firing) until the window closes. Canary producers (`sched_metrics_v2_shadow` :00:19, `sched_panel_static_shadow` :01:24), `sched_track4_onweek_health` (:09:25), the 13:15/13:20 gate ticks and the one-shot pre-closeout monitors are unchanged (G7-pinned); `sched_worktree_lifecycle` (:17/:47:24), `sched_plan_tick` (:07/:27/:47:31), `sched_maintenance` (11:10Z), `sched_runtime_prune` (11:20Z) fall outside windows; `sched_dead_settle` (:01/:31:24) and `sched_public_sync` (:00:54 etc, public-repo merge only) are in-window zero-LLM off-loop jobs with no private restart/merge/deploy; `sched_ops_loopback_weekly` (06:00Z) is read-only; `sched_office_catch_up` (12:30Z, location office) defers via update.py; `agentsctl-watchdog.timer` (60s) and systemd `Restart=always` act only on an unhealthy daemon. Regression tests: `system/tests/test_track4_slot_guard.py`; audit table `docs/reports/2026-12-31-track4-slot-audit.md` Gap-safe catch-up (2026-12-31): `metrics_shadow.run(now=...)` stamps an explicit `--now` UTC `%Y-%m-%dT%H:%M:%SZ` `ts` on the appended row and `shadow.write_record` keeps it via `setdefault` (scheduled runs pass `now`~=wall clock, so output is unchanged), so a manual `scheduler_job --job metrics-v2-shadow --slot <missed nominal slot> --now <missed nominal slot + 25s>` catch-up appended after the next scheduled row still splits a >1800s `canary_gap:<stage>` gap into two <=15m pairs and restores `gap_ok=true` (`system/tests/test_track4_onweek.py`, `system/tests/test_metrics_shadow.py`). Clock-stability canary waiver (2026-12-31T23:00:24Z): `metrics_shadow.build_record` captures one frozen snapshot clock (`snapshot_now`) before the dual read and passes it to both `metrics.snapshot` and `metrics_v2.snapshot` (`frozen_now=`), and every shared helper they call that previously read its own `db.utcnow()` (`metrics_shared.cancellations`, `deferred_by_window`, `schedule_costs`, `_seconds_since`, `cost_summary`/`current_peak`/`_peak_description_utc`) now takes that clock, so a cancellation on the 7-day window edge cannot enter legacy only; the single observed unmatched row `2026-12-31T23:00:24Z` (`flag=on`, `matched=false`, `error=""`, `changed_blocks=["cancellations"]`; two messages cancelled 2026-12-24T23:00:22Z) is waived by exact signature in `KNOWN_CANARY_FALSE_POSITIVES["metrics_v2"]` without adding blocks to `VOLATILE_FIELDS`, so G2 reports only `canary_coverage_low:metrics_v2` when coverage is short and any other timestamp or changed_blocks still drifts `canary_unmatched:metrics_v2` (fail-closed).
  `sched_track4_onweek_health` is set `enabled: false` after that gate and
  `sched_track4_retirement_verify` stays as the 2027-01-01 historical record.
  Reviewer parity audit is still required before `rewrite.freeze` is set
  `active=false`; no flag is changed by the job. Trace: main task
  msg_1798210471808488c6a. `lift_gates` G7 state hygiene validates `sched_track4_retirement_verify`, `sched_track4_g5_reaudit` and `sched_track4_onweek_health` from the schedule store (present, enabled, job/agent/type, cron/every, tz UTC, location home, outside_window true, 2027-01-01 UTC guard), reporting `schedule_track4_*_missing`/`_changed` and each schedule's status in the G7 evidence (`track4_onweek.py:2554-2754`); disabling or retargeting a lift-day tick turns G7 `no_go`. G7 keeps the pre-lift `active=true` freeze check strict, accepts the lifted `active=false` state with unchanged decision/mode/resume as `freeze_state=lifted` (no G7 reason), and fails closed on missing/mismatched/unreadable freeze facts or conflicting duplicate state fields (`active=true; active=false`, conflicting `decision=`/`mode=`/`resume=`, reported as `freeze_field_conflict` alongside `freeze_state_mismatch`); once lifted, `lift_gates` reports `verdict=LIFTED` with `go=false`, `lifted=true` and `freeze_state=lifted` so a post-lift re-audit does not pretend the lift gates are still GO (`track4_onweek.py:2554-2604`, `:3340-3356`). The one-shot `sched_track4_g5_reaudit` task body (2027-01-01T13:20Z) records the G5 verdict per the runbook "Recording G4 and G5 verdicts" section via shared fact `rewrite.g5.retirement-reaudit-2027-01-01` (`verdict=green; gate=G5; owner=ops; date=2027-01-01; audit=docs/rewrite-retirement-audit.md`, or red; a hedged/provisional verdict word such as `verdict=green; subject to review`, `go (provisional)` or `go on 2027-01-02`, or conflicting populated verdict fields such as `status=green; verdict=red` or `verdict=ok; result=fail`, fails closed via `_verdict_word` (`track4_onweek.py:1920-1954`, `_VERDICT_UNCERTAIN_RE` `:1905-1917`); a report JSON whose populated verdict signals conflict (`green`/`ok` booleans disagreeing with each other or with a string verdict field) or whose duplicate top-level keys disagree (`verdict`/`status`/`result`/`decision`, `gate`, `date`, `green`, `ok`; identical repeated keys stay accepted) fails closed via `_report_json`/`_report_file_record` (`track4_onweek.py:2007-2029`, `:2039-2079`) and leaves the gate `manual` with `report_field_conflict` or `gate_mismatch` for a disagreeing duplicate `gate=`; repeated field names in one fact value whose values disagree (`verdict=red; verdict=green`, `status=red; status=green`, `owner=a; owner=b`) fail closed as `fact_field_conflict` and a conflicting duplicate `gate=` as `gate_mismatch` via `_fact_field_conflicts` (`track4_onweek.py:1888-1895`), while identical repeats pass) or `runtime/usage/track4_lift/g5.json`, or the durable refreshed-audit fallback (in-document Refreshed marker at/after 2027-01-01T13:04:05Z parsed fail-closed: negated/prospective/modal/conditional/uncertain/provisional/hedged wording and `?` are ignored (`provisional(ly)`/`draft`/`preliminary`/`interim`/`unofficial`/`unconfirmed`/`subject to`/`so far`/`for now`/`estimated`/`approx`/`TBD`/`placeholder`/`unverified`/`unvetted`/`caveat(s)`/`indicative`/`hedged`), `_audit_refresh_marker_positive` `track4_onweek.py:2234-2252`, `_latest_audit_refresh_date` `:2255-2271`; positive week-on condition met wording for every flag including `AGENTS_PANEL_STATIC_V2` (`_week_on_met` `track4_onweek.py:2138-2182` fails closed on prospective `once`/`will`/`until`/`after` wording, post-`met` ISO dates such as `met on 2027-01-02`, hedges/qualifiers `subject to`/`in spirit`/`partially`/`5/7`/`by the panel`/`still open`, opinion framing `think`/`expect`/`believe`, and trailing `?`), and no per-flag row still carrying deferred/unmet/awaiting/prospective/partial/unknown wording, checked by `_AUDIT_UNRESOLVED_RE` `:2208-2231` / `_audit_unresolved_flag_rows` `:2274-2282`); it treats expected scaled-min_rows `canary_coverage_low:metrics_v2` sawtooth drift (top-level `ok`/`eligible` false when that is the only drift) as a WATCH line in the verdict report to `main` rather than G5-fatal, while keeping flags/clock ineligibility, missing/stale report, unverified expansion and real audit/canary failures fail-closed. `lift_gates` G6 validates the shared deferral fact (`rewrite.g6.deferral-2026-12-28`) and fails closed as `deferral_audit_record_missing` unless `docs/rewrite-retirement-audit.md` affirmatively records the deferral decision marker/key and the matching re-audit date in the same paragraph/section; negated, pending, withdrawn, tentative, proposed, conditional, `whether`, modal or interrogative wording is rejected; G6 also fails closed on a missing/blank `owner=` as `deferral_owner_missing` (owner must be `main` or `human`, else `deferral_owner_invalid`), on occupied verdict fields (`status`/`verdict`/`result`/`decision`) disagreeing with the accepted status as `deferral_status_conflict`, and on differing populated alias values for re-audit (`re-audit`/`reaudit`/`re_audit`) as `deferral_reaudit_conflict` or scope (`deferred_scope`/`scope`) as `deferral_scope_conflict` (`_g6_deferral_validation_reasons` `track4_onweek.py:2974-3046`, helpers `:2802-2870`); repeated field names in the deferral fact whose values disagree (`status=no_go; status=deferred`, conflicting `re-audit=`/`owner=`/`deferred_scope=`) fail closed as `deferral_fact_conflict` via `_fact_field_conflicts` (`track4_onweek.py:1888-1895`), while identical repeats pass.
- **Self-improvement tick** is `sched_self_improvement` (`agent: main`,
  `every: 15m`, home-only, office disables it in its local schedule store (or
  legacy `AGENTS_ORG_CONFIG` inline block);
  `org/SELF-IMPROVEMENT.md` lines 10-100). During the rewrite-phase freeze the
  guard exits 0 at depth 3 and the tick reads `rewrite.freeze` to dispatch a
  rewrite slice instead of an SI feature row (`system/GUARDS.md`). Trace: human
  directives 2026-12-15 (msg_17973485903631d7495), 2026-12-20
  (msg_17978021467096c23b5) and 2026-12-21 (msg_17978143078637ed1b0).
- **Schedule resume (2026-11-17)**: after the permission pause, the standup
  (`agent: main`, `every: 45m`), `pm` PR triage (`agent: pm`, `every: 20m`) and
  `resources` weekly (`agent: resources`, `cron: 0 9 * * mon`) schedules are
  enabled again (`system/config/schedules.json:1-11`, `:12-22`, `:259-269`).
  Trace: human PR #17 (CLI directive; message id not recorded, index
  2026-11-17 row).
- **Hourly work-summary email (disabled/retired)**: `sched_hourly_work_update`
  (`agent: main`, `cron: 0 8-17 * * mon-fri`, `tz: Etc/GMT+5`, `location: home`,
  `type: report`, `enabled: false`) used to send one plain-text `[HOURLY]`
  summary through `./agentsctl outbox send` while the human was at the office;
  the tick is read-only and must not edit, create worktrees, dispatch work,
  open/merge PRs or run tests/builds
  (`system/config/schedules.json:341-352`). Retired 2026-12-23 as superseded
  by Tailscale comms. Trace: human 2026-12-15 msg_1797334799807cea31a;
  human 2026-12-23 msg_17980549178353fac20.

## 7. Human-decision record

Human directives that change behaviour are recorded in three places: a shared
memory fact (`shared/memory/facts.md`), a journal entry
(`agents/<agent>/memory/journal/YYYY-MM-DD.md`), and the 60-day index
(`agents/resources/memory/reports/2026-12-22-human-decision-index.md`, kept by
`resources`). The code path that enforces a directive cites its message id where
it can (e.g. `system/config/README.md:74` cites `msg_17976955020881474d7`;
`system/agentsctl/cli.py:6133` cites `msg_179618524576850d2bb`;
`system/agentsctl/org_cap.py:84` cites `msg_179651541884782352f`;
`system/agentsctl/deviation.py:351` cites `msg_1795658670010e0dba6`), while
some paths cite only the directive date without an id (`result_guard.py:13`,
human directive 2026-12-04).

- **Where a decision lives**: `system/config/org.json` for standing policy
  (schedules, limits, tool_guards); `org/*.md` for workflow rules; shared memory
  for the recorded decision. A host-local override lives in
  `AGENTS_ORG_CONFIG` (`~/.config/agents/org.office.json`), which replaces the
  shipped `agents`, `projects` and `schedules` blocks (`system/config/README.md`
  "Site registry override"). Trace: pre-contract baseline (lead decision, main msg_1797932762804d3bb5f).
- **Open directives** (not yet enforced, tracked by the rewrite addendum,
  2026-12-22): clean private info from the repo before making it public and
  enable CI after (msg_17979011767838afbd3); close stale or unneeded open
  issues (msg_179790225582392a4eb).
- **This freeze** (option C, msg_17979008016207e7298): the self-improvement
  loop is paused on *new* rows while the contract is written; the 3 `in_progress`
  rows finish under their owners; the 17 parked `pending` rows are Track 3
  candidates. The pause is a deliberate rewrite-phase pause, **not** a runaway
  fix — the high cadence was human-requested (2026-12-15 hourly
  msg_17973485903631d7495; 2026-12-20 15m/min 25 ready msg_17978021467096c23b5)
  and resumes at that cadence in Track 4 (`shared/memory/facts.md`
  `rewrite.option-c-scope-and-freeze-2026-12-22`; state fact `rewrite.freeze`
  `active=true|false`; `org/SELF-IMPROVEMENT.md` "Rewrite-phase freeze
  (2026-12-22, option C)"). Gate-day freeze-lift coverage guard (2026-12-30, task msg_1798610268757e012a6): the freeze lift still requires the 2027-01-01T13:15Z gate tick to report `metrics_v2` coverage rows >= 660 (`min_rows_full_week`) and `drift=[]`; at 2026-12-30T06:34Z the rows were 442 with 17 missed 15m slots and 5 catch-up rows (12 net short of 672, projected 660), so the quarter-hour canary slot guard in sec 6 applies through 13:04:05Z and a single further missed slot turns G2 `no_go` (`canary_coverage_low:metrics_v2`), blocking the freeze lift. A gap-safe catch-up row stamped inside a missed slot gap via the explicit `--now` path restores `gap_ok=true` for the 659-row waiver (`metrics_shadow.py` `run`, `track4_onweek.py:_apply_coverage_waiver`).
- **Review rule**: this document is audited by a fresh-session reviewer against
  code and the human decisions (Trigger: risk:cut-over); a rule with no traceable
  code path, or neither a human decision/incident nor the lead-decision
  pre-contract baseline exemption (main msg_1797932762804d3bb5f, processing
  report msg_17979319543606d9b5e), is a defect.

## 8. Rewrite-phase freeze and org.json audit (Track 0)

The option C rewrite-phase freeze (human msg_17979008016207e7298) is read from
the shared memory facts, not from a config flag (`system/agentsctl/freeze.py:31-33`
`FACT_KEY`/`STATE_KEY`).

- **Freeze state parsing**: `parse_state` splits the `rewrite.freeze` fact on
  `;` into `key=value` fields (`freeze.py:65-93`); a field without `=` raises
  `FreezeError` (`:72-73`), a missing `active` raises (`:77-78`) and an `active`
  value other than `true|false` raises (`:79-85`). `read` (`:96-128`) lets the
  state fact override the recorded decision fact (`:116-118`), treats the
  recorded decision fact as active (`:119-127`), and an absent/unreadable file as
  inactive (`:102-115`, `:128`); `source` is `state`, `decision` or `absent`.
  `reason` returns the one-line refusal text (`:136-148`) and
  `backlog_add_refusal` applies `allow` (`:151-155`). For Track 4, the on-week
  gate's G7 check (`track4_onweek._g7_freeze_state`, `track4_onweek.py:2554-2604`)
  requires the canonical `active=true` state before the lift, accepts
  `active=false` with the same decision/mode/resume as `freeze_state=lifted`
  after it, and fails closed (`freeze_state_mismatch` / `freeze_state:<error>`)
  when a state fact omits decision/mode/resume, repeats a field name with a
  disagreeing value (`active=true; active=false`, conflicting
  `decision=`/`mode=`/`resume=`, also reported as `freeze_field_conflict`), or
  the facts are unreadable; identical repeats pass.
  Trace: human msg_17979008016207e7298 (option C).
- **`work has-work` during the freeze**: `cmd_work`'s has-work branch
  (`cli.py:6914-7149`) reads the freeze state (`:7010-7015`); a malformed state
  exits 2 with `freeze_error` (JSON `work:false`, `error`, `freeze_error`,
  `:7016-7030`). While frozen the pipeline-depth cap applies to SI picks only:
  `work = work and (backlog_idle or freeze_active)` (`:7067`), so the tick
  exits 0 at depth 3. JSON fields are `rewrite_freeze`, `_mode`, `_decision`,
  `_resume`, `_since`, `_source` and (when active) `_next` (`:7099-7114`); the
  text line is `:7140-7147` and the exit status is `0 if work else 1` (`:7149`).
  While frozen the 25-`ready` floor is waived (`backlog_ready_floor_waived=true`)
  with no warning; once the freeze is inactive a shortfall sets
  `backlog_ready_floor_ok=false` and `backlog_ready_floor_warning` without
  skipping the tick (`cli.py:7051-7060`, `:7089-7098`). Trace: human
  msg_17979008016207e7298 (option C).
- **`backlog add` refusal**: `cmd_backlog_add` (`cli.py:10283-10322`) calls
  `backlog_add_refusal` (`:10287-10289`), exits 2 on a malformed freeze state
  (`:10290-10292`) and exits 1 with the freeze reason while frozen (`:10293-10295`).
  `--allow-during-freeze` (`cli.py:12245-12249`) is the explicit human Track 3
  slice override. Independently of the freeze, `backlog.add_item` refuses a row
  whose Item or Notes cell cites no `docs/behaviour-contract.md` section
  (`backlog.py:224-235` `contract_citation`, `:942-959`), and
  `backlog doctor` reports open uncited rows as `missing_contract_citation`
  (`:606-671`). Trace: human msg_17979008016207e7298 (option C).
- **CLI and metrics v2 (Track 3 phase 5, 2026-12-23)**: the read-only SQL
  views in `system/agentsctl/metrics_views.py` are temporary views over the
  existing event store: `install` (`:116`) creates `metrics_*` projections
  (including `metrics_runs` with `message_project`/`message_subject`,
  `:71-95`) and temporary views under the base table names (`:98-113`) so the
  legacy secondary reports also resolve through them. No table, column, index,
  `org.json` key or stored schema changes. The v2 snapshot
  (`metrics_v2.py:65`) reads those views and reproduces the legacy payload on
  fixtures. `AGENTS_METRICS_V2` (`metrics_router.py:32`) defaults to `off`
  (legacy), `shadow` compares baseline-v2 payload hashes only in
  `runtime/usage/shadow/metrics_v2.jsonl` (`:75-96`), and `on` answers from v2
  with legacy fallback (`:99-137`). `cmd_metrics` (`cli.py:9682`) and the
  panel's `/api/metrics` (`web.py:1095-1097`) and `/metrics` (`web.py:1098-1100`)
  read through the same router (`metrics_router.snapshot` at `web.py:1421-1423`).
  Concise output is an explicit per-verb policy in
  `concise.VERB_POLICY` (`concise.py:38-55`): `ls`, `show`, `status`, `runs`,
  `metrics`, `backlog`, `pr status`, `outbox status/list` and `memory
  search/keys` are concise by default for agent processes, `brief get` is
  always returned whole, and an unlisted verb gets no concise default
  (`concise.enabled`, `:90-116`); parser flags set `concise_verb`
  (`cli.py:10754-13051`). The zero-LLM `metrics-v2-shadow` job
  (`system/agentsctl/metrics_shadow.py:1`) dual-computes the legacy and v2
  snapshots over the live home runtime without setting `AGENTS_METRICS_V2`
  (one read transaction, one frozen snapshot clock shared by both renders
  via `frozen_now=` so window-edge helpers like `cancellations` cannot straddle
  the wall clock, and only the two clock-derived fields `generated_at` /
  `oldest_queued_seconds` normalised) and appends
  keys-and-hashes-only rows (window, digests, sizes, changed block names,
  matched bool, exception class) to
  `runtime/usage/shadow/metrics_v2.jsonl`; `sched_metrics_v2_shadow`
  (`system/config/schedules.json`) runs it every 15m on home under an 840s
  per-job deadline (`scheduler.JOB_TIMEOUTS`, below the 15m/900s cadence, so a
  contended 596-644s snapshot still lands its row). Every wait inside the job
  is bounded below that deadline: the dedicated connection uses a 2s busy
  timeout, the snapshot's WAL read-mark wait is capped at 60s, and the audit
  write retries for at most 5s; on a timeout the job still appends a
  keys-and-hashes-only `error="LockTimeoutError"` row. A non-zero exit or
  timeout records the job output tail in `schedule.error`/`schedule.timeout`
  and `runtime/logs/supervisor.log` instead of failing silently. Exact-signature
  false-positive rows waived in `track4_onweek.KNOWN_CANARY_FALSE_POSITIVES`
  are the 2026-12-27T23:27:28Z `LockTimeoutError`, the 2026-12-28T05:00:25Z
  deliverables race, and the 2026-12-31T23:00:24Z `cancellations` clock-edge
  row (frozen snapshot clock; tests `system/tests/test_metrics_shadow.py`,
  `system/tests/test_track4_onweek.py`). Trace: Track 3
  Table 8 (`audit :199`).
- **`agentsctl config` org.json audit**: `cmd_config` (`cli.py:244-314`) parses
  the config (exit 2 on invalid JSON, `:252-254`), exits 2 on a malformed freeze
  state (`:257-261`), reports `freeze`, `freeze_source` and `freeze_resume`
  (`:262-264`), validates the typed loader on the shipped and host config
  (`:267-299`), reports `read_with_no_default` and `defaults_with_no_reader`,
  and exits 1 when any top-level key is unclassified or the loader fails
  (`:314`). The static classification is `ORG_CONFIG_CALLERS` /
  `ORG_CONFIG_CONSUMERS` (`backlog.py:979-1004`),
  `ORG_CONFIG_LOCAL_OVERRIDES` (`:1010-1014`),
  `ORG_CONFIG_READ_WITHOUT_DEFAULT` (`:1020-1022`), `org_config_audit`
  (`:1025-1072`) and its render (`:1075-1088`). Trace: human
  msg_17979008016207e7298 (option C).

Module boundary, owner and tests: `docs/rewrite-module-map.md` row 1
(`config.py`, `freeze.py`, `backlog.py`; owner `ops`) and row 5 (`cli.py`
`config`, `work has-work` and `backlog add` verbs; owner `ops`); the test lists
are in those rows.

## 9. Deviation review

An unexpected run outcome opens a defect review automatically; a deviation is
never accepted as a normal outcome or only journaled (`org/WORKFLOWS.md:1400-1405`).
The supervisor calls `deviation.guard` after the result is final and its handoff
enqueued; it opens the review idempotently per run and never rewrites or retries
the run (`system/agentsctl/runner.py:9157-9186`). Trigger classes D0-D6 are
documented at `system/agentsctl/deviation.py:1-19`, with the trigger text at
`:69-72` (`TRIGGERS`); the guard entry point is `:2465`, and the retroactive
triage case is `:342` (`RETROACTIVE_CASES`, swept at `:2972`). The reopen cap
`deviation.max_reopens` defaults 3 (`system/config/org.json:102-104`; workflow
text `org/WORKFLOWS.md:1619-1623`). Trace: human 2026-11-26
msg_1795658670010e0dba6 (`policy.deviation-defect-review`; tests
`system/tests/test_deviation.py`).

## 10. CI, merge policy and credentials

- **No CI gating and no Actions workflows**: every `merge_policy` ships
  `require_ci: false`, `require_review: false` and `require_lead_approval: false`
  (agents `system/config/org.json:553-557`; project entries likewise, e.g.
  `:514-516`). `agentsctl pr status` evaluates a missing block under
  `DEFAULT_MERGE_POLICY` (`system/agentsctl/cli.py:5973`, used at `:6683`,
  `:7563`). GitHub Actions is banned: no workflow file may exist and
  repositories have Actions disabled (`org/WORKFLOWS.md:335-343`);
  `system/tools/check_actions_policy.py` fails on a workflow file or an
  Actions-enabled repository (`:60` `triggers`, `:87` `workflow_violations`,
  `:99` `registry_violations`, `:149` `local_violations`, `:210` `main`).
  Trace: human 2026-11-22 msg_17953204158383ddb9b and msg_1795320254990819906
  (CI advisory, no CI gating; the 2026-12-02 Actions ban date is recorded in
  `org/WORKFLOWS.md:335-336`).
- **The org-tooling merge cap and mandatory review are retired**:
  `cap_enforced` is off by default and only `AGENTSCTL_ORG_TOOLING_CAP_GATE=1`
  re-enables it (`system/agentsctl/org_cap.py:81-92`); the cap is history
  (`org/WORKFLOWS.md:1369`) and `require_review` stays false org-wide
  (`org/WORKFLOWS.md:2008-2015`). A merge action merges only the PRs its
  dispatch message names (`org/WORKFLOWS.md:1991-2006`). Trace: human
  2026-12-05 msg_179651541884782352f (retire cap and mandatory review).
- **No `GH_TOKEN` expansion for the merge guard check**: branch protection
  `required_status_checks` stays `null` (`system/GUARDS.md:294-300`); enabling
  `guard/org-tooling-cap` as a required context is a separate human-authorised
  step and was not taken (`system/GUARDS.md:302-318`). Trace: human 2026-12-05
  msg_17964737397786d4992 (no credential expansion; shared memory
  `decision.guard-required-check-no-token-expansion-2026-12-05`).

Module boundary, owner and tests: `docs/rewrite-module-map.md` row 5
(`cli.py` `pr status` and merge-policy verbs; owner `ops`) and row 2
(`guard_rules.py` merge-risk rules; owner `ops`, `reviewer` audits
differential); `system/tools/check_actions_policy.py` is outside the module-map
rows.

## 11. Role config and `reasoning_effort`

Role entries in `system/config/org.json` carry `reasoning_effort` plus optional
`tier`/`model`; `system/agentsctl/config.py:1400-1401` fills an unset effort
from the tier default (`system/agentsctl/tiers.py:30-32`: default/mid `medium`,
cheap `low`), and the runner passes `--reasoning-effort` for the agent
(`system/agentsctl/runner.py:979-980`, `:4640-4641`).

- **Effort reductions are human-gated**: no role's `reasoning_effort` may be
  lowered, including `none` pilots, without explicit per-instance human approval
  naming the role and window (`org/ROLES.md:217-231`; `org/WORKFLOWS.md:1309-1312`
  rule 8; the role-config merge rule at `:1112-1125` requires the PR body to
  cite the human message id and `ops` to refuse the config write without it).
  Trace: human 2026-11-30 msg_1796018030800991b11
  (`human.reasoning-effort-no-reduction-without-approval`).
- **`reviewer` is back at medium**: `system/config/org.json:339-353` sets
  `reasoning_effort: medium` on `tier: mid` (`:346-347`), and the tier test
  pins `reviewer` medium while `resources`/`triage` stay low
  (`system/tests/test_tiers.py:113-114`; `org/ROLES.md:208-215`). Trace: human
  2026-11-30 msg_17960624591509857a6
  (`org.roles.reviewer-effort-medium-2026-11-30`).
- **`frontend` is a permanent contributor role**: its config block is at
  `system/config/org.json:480-500` (`enabled: true`, `reasoning_effort: medium`,
  presentation-layer description); the role table names it at `org/ROLES.md:38`
  and the approval decision is at `org/ROLES.md:407-455`; the project
  contributor list includes it at `system/config/org.json:542-552`. Trace:
  human 2026-11-19 msg_1795057585646f3a8af and msg_1795057610713024599.

## 12. Artifacts, reports and close-out

- **One-off artifacts**: `[ARTIFACT]` mail is an `action` routed to `generalist`
  with `ops` owning the control plane (`org/WORKFLOWS.md:47`, `:959`,
  `:2172-2221`); `meta.json` provenance requires a non-empty `tool` naming the
  real writing toolchain (never the agent name) and optional `command`, fixed
  with `artifact annotate` (`org/WORKFLOWS.md:2199-2214`). Trace: human
  2026-11-29 msg_179596361435110b14d.
- **Reports default to a PDF artifact**: a report or information request
  defaults to a styled PDF artifact in the panel, rendered through the
  `creators/recipes/report_pdf` recipe (example-org/creators: WordCraft →
  PDFCraft), registered with `artifact add --tool ... --requester` and
  delivered with `artifact deliver`; a non-PDF output is allowed only when
  `[DONE]` states why (`org/WORKFLOWS.md:47`, `:2223-2248`). Trace: human
  2026-11-29 msg_179597060690147e71c and msg_1795970861842b50c24
  (`policy.report-default-pdf-artifact`).
- **A requested report is delivered, not committed or PR'd**: report and
  information requests go through `artifact`/`outbox`/journal/`result.artifacts`,
  never a private worktree, commit, branch or PR; `docs/reports/` holds only
  reports documenting changes to the agents system itself
  (`org/WORKFLOWS.md:2250-2269`). Trace: human 2026-12-06
  msg_1796603607712e5886b (`policy.reports-not-repo-prs`).
- **Major-task close-out is opt-in**: the four "major" criteria and the opt-in
  rule are at `org/WORKFLOWS.md:2272-2300` (explicitly-not-major cases at
  `:2295-2298`; only a human-requested report/closeout gets the ceremony).
  When requested, both a PDF artifact and an emailed `[DONE]` work-complete
  report are required (`:2300-2340`; PDF `:2314-2326`, email `:2328-2333`), and
  `result.json` cites both — the artifact `meta.json` path/URL in
  `artifacts[]` and the outbox message id in `summary` — as a documentation
  convention with no supervisor check (`org/WORKFLOWS.md:2335-2340`). Trace: human 2026-12-04
  msg_1796441201110260856 (opt-in) and human 2026-12-12 msg_1797080662337f55627
  (PDF plus email close-out).

Module boundary, owner and tests: `docs/rewrite-module-map.md` row 5
(`cli.py` artifact/outbox verbs; owner `ops`) and row 8 (`inbox.py` message
lifecycle; owner `ops`); the row entries carry the full boundary and test lists.

## 13. Panel UI

- **Self-improvement rows display newest-first**: `backlog.newest_first`
  reverses file order for display only, while `counts`/`next_ready` keep file
  order so the tick still picks the first ready row
  (`system/agentsctl/backlog.py:200-206`); `cmd_backlog` builds
  `display_items` with it (`system/agentsctl/cli.py:10094`; tests
  `system/tests/test_core.py:14295-14330` assert the newest-first display
  order). Trace: human 2026-11-20 msg_1795185008159820dbe.
- **Tab title shows the queue summary**: `queueTitle` renders
  `Agent Supervisor - <N> queued · <N> running · <N> needs input`, dropping
  zero/absent parts and capacity; the page sets `document.title = queueTitle(data)`
  on each refresh (`system/agentsctl/static/panel/panel-queue.js:1312-1319`
  `queueTitle`, `:1725`; legacy off/rollback
  `system/agentsctl/static/index.html:10606-10613`, `:11019`; tests
  `system/tests/test_static_index.py:4016-4066`). Trace:
  human 2026-11-20 msg_17951929547994aaa6c.
- **Run selection is sticky and click-only**: polling, run start and run end
  only refresh badges and never open a run; `rememberSelection` saves the
  clicked run and message in `localStorage`, `restoreSelection` reopens it after
  reload, and only click handlers select
  (`system/agentsctl/static/panel/panel-views.js:962-975`; legacy off/rollback
  `system/agentsctl/static/index.html:15071-15084`;
  test `system/tests/test_static_index.py:1480-1488`). Trace: human 2026-11-21
  msg_1795226223824a3c807.
- **Panel metrics read the same SQL views**: `/api/metrics` (`web.py:749-751`)
  and `/metrics` (`web.py:752-754`) call `metrics_router.snapshot`
  (`web.py:1018`), so with `AGENTS_METRICS_V2=off` the
  panel is unchanged and with `on` it reads the same `metrics_*` temporary
  views as `./agentsctl metrics`; the JSON payload and Prometheus output keep
  the same keys on fixtures (`test_metrics_v2.py`). The same
  `metrics-v2-shadow` canary and `sched_metrics_v2_shadow` schedule cover this
  read path. Trace: Track 3 Table 8 (`audit :199`).
- **Split-panel static switch is on while the host-day canary logs `flag=on`
  rows; off stays the rollback**:
  `AGENTS_PANEL_STATIC_V2` defaults to `off` (`system/agentsctl/panel_router.py:25`
  `ENV_FLAG`, `:48-56` `flag_mode`, `:59-61` `uses_split_assets`, `:64-66`
  `legacy_reachable`; docstring `:1-17`; unset/`off`/unknown and legacy
  spellings keep `off`, only explicit `on` values select the split shell). The
  flag has been `on` since
  2026-12-25T12:53:32Z and live in the web process since 13:04:03Z, with the
  canary logging `flag=on` rows. With the flag `on`, `web.py:701-717` routes
  `/` and `/index.html` to the split shell
  `static/panel/index.html` and serves whitelisted `/static/panel/` assets
  (`system/agentsctl/panel_router.py:32-42`: `panel.css`, `panel-core.js`,
  `panel-dock.js`, `panel-queue.js`, `panel-history.js`, `panel-views.js`,
  `panel-send-project.js`, `panel-notes-mobile.js`, `panel-routines.js`)
  while unknown names 404; with it `off` (the rollback) `web.py:718-732`
  serves the legacy single-file `static/index.html`
  shell (and its `/static/index.html` raw asset) and `/static/panel/` is not
  routed (PR #1588 `cd8c77a`). Test trace:
  `test_panel_split.py` (asset sizes are advisory; crossing 3,000 lines opens
  a refactor task, split assets reassemble the legacy shell, shell asset order,
  router default-off and whitelist) and
  `test_web_panel_static.py` (flag off serves the legacy shell/raw probe, flag
  on serves the split shell and whitelisted assets, unknown assets and legacy
  index 404). The zero-LLM `panel-static-shadow` job
  (`system/agentsctl/panel_shadow.py:1`) dual-computes the legacy
  `static/index.html` response and the split `static/panel/` shell/assets,
  checks reassembly/asset/route equivalence, and appends a keys-and-hashes-only
  row to `runtime/usage/shadow/panel_static_v2.jsonl`; it never changes the
  served response. `sched_panel_static_shadow` runs it every 15m on home, and
  the re-baselined `sched_track4_soak_verify` checks the Track 3 shadow logs
  over the re-baselined host-day window (window start Tfix=2026-12-24T09:04:48Z,
  the supervisor restart onto build 6b195f3 carrying guard-v2 fix commit
  `6b19534` / PR #1600; pre-baseline regression rows 2026-12-24T03:54:44Z..Tfix
  are excluded) and the flag/hash baselines at 2026-12-25T09:17Z
  (`system/config/schedules.json`), and the one-shot
  `sched_panel_static_soak_verify` reports the full panel host-day verdict at
  2026-12-25T01:30Z (host-day 2026-12-24T01:16:24Z to 2026-12-25T01:16:24Z,
  flag still off, verification only). After the 2026-12-25 switch (panel
  static `on` live since 13:04:03Z) the on-week gate job
  (`sched_track4_onweek_health` every 6h, set `enabled: false` after the gate,
  and the one-shot `sched_track4_retirement_verify` at 2027-01-01T13:15Z,
  kept as the 2027-01-01 historical record) required post-flip
  `panel_static_v2.jsonl` rows to stay `flag=on` and matched with zero errors
  until the earliest panel retirement 2027-01-01T13:04:03Z; the five Track 4
  v2 flags are retired with the post-retirement `copilot.env` sha256
  `ddd7eb80...`. Trace: Track 4
  #1588 (commit `cd8c77a`), main task msg_1798069212243f3f36b (switch prep),
  re-baseline task msg_17980954360204b2c12 and on-week gate task
  msg_1798210471808488c6a.

Module boundary, owner and tests: `docs/rewrite-module-map.md` row 6
(`web.py` read API owned by `ops`, `static/index.html` markup/client JS owned by
`frontend`); panel tests are listed in that row.

## 14. Limits, spend and provider

- **Run limits and delegation budget are raised 10x**: `stop_policy.turn_budget`
  is 120 (`system/config/org.json:104-107`; PR #1456); agent `max_credits` and
  `timeout` are 10x (e.g. `main` 2000/18000 at `:173-174`, `reviewer`
  1000/15000 at `:362-363`); `policies.delegation_budget` is 5B tokens per 7-day
  window with a 50M child cap (`:1176-1185`; PR #1418). `turn_budget_for` reads
  the limit (`system/agentsctl/stop_policy.py:162-173`), the enqueue scope
  preflight cancels a task whose stated scope exceeds the budget
  (`org/WORKFLOWS.md:1626-1634`), and `agentsctl retry` requeues a failed or
  dead message (`system/agentsctl/cli.py:4638-4672`; `system/agentsctl/inbox.py:1808-1823`
  `requeue`) while the loop guard treats a new call signature or edit content
  as progress that resets the no-progress count
  (`system/agentsctl/runner.py:3991-4009`; tests
  `system/tests/test_core.py:7155`, `:7226`). Trace: human 2026-12-18
  msg_1797560148126715971 (PR #1418, PR #1456).
- **In-band job-mode notices**: `stop_policy.in_band_notices` (default off,
  enabled in `system/config/org.json`) queues mid-run notices (turn budget at
  N-2, loop guard, guard denials, read nudges, hook context, post-edit lint,
  skill triggers, queued supervisor restarts) for the repo-owned CLI plugin
  `system/cli_plugin`, whose
  `postToolUse`/`postToolUseFailure` hook returns them to the model as
  `additionalContext` (`system/agentsctl/cli_notices.py`,
  `system/cli_plugin/notice_hook.py`; `runner.py:build_argv` adds
  `--plugin-dir`); the same plugin's `preToolUse` hook
  (`system/cli_plugin/guard_hook.py`) runs the org guard before dispatch so a
  denied call is a failed tool result (`success=false`) and never executes.
  Each hand-off is recorded as a `session.steer` event
  (`channel="cli_hook"`) and a delivered `steering` row; with the flag off the
  job path keeps `delivery="trace_only"` and the `# Limits` prompt block
  (`stop_policy.notice_in_prompt`) stays the only notice. Trace: web report
  msg_1798235105068bbdf63 (2026-12-26).
- **Self-improvement token cap removed (2026-12-31)**: the `sched_self_improvement`
  guard no longer chains `metrics budget` and has no `--max-tokens` cap; the
  250M/7d cap was removed on the unlimited token plan (`system/config/schedules.json:279`).
  Trace: human 2026-11-24 msg_179549396775719eaf0, 2026-12-31 msg_179876374038241ced7.
- **Model provider/spend: $0 extra, no purchase**: the `spend` block records
  the peak window with `relevant: false` and a cache-hit warning
  (`system/config/org.json:132-161`), and `provider_lanes.allow` is empty
  (`:163-165`); no provider purchase config exists. Trace: human 2026-11-29
  msg_1795977897443542682 (shared memory `decision.model-provider-2026-11-29`).
- **Named shadow expansion profile (Track 3 phase 6, 2026-12-23)**: the named
  profile `track3-expansion-2026-12` is chosen only by
  `AGENTS_EXPANSION_PROFILE` (`system/agentsctl/expansion_profile.py:32`):
  unset/`off`/`baseline`/unknown keeps the shipped caps, and the profile name
  or `shadow` raises them. It adds no `org.json` key and changes no default:
  `limits.context_max_bytes_per_tool` 20 KB -> 100 KB,
  `limits.context_max_bytes_by_verb` and `tool_guards.read_cap_bytes`
  4 KB -> 16 KB, `prompt.journal_limit` 3 -> 6, and `prompt.memory_values`
  2 -> 4 (a configured 0 stays disabled). The caps are applied at the read
  sites (`context_budget.py:964-966,986-991`, `prompt_blocks.py:64-71,91-97`,
  `system/hooks/guard-tool.py:175-185` `_apply_expansion_profile` and
  `:188-274` `_load_rules`, and `system/agentsctl/guard_rules.py:389-400`
  `_apply_expansion_profile`, `:403-493` `rules_from_config`, `:496-502`
  `_load_rules` so the guard engine v2 decides on the same effective caps),
  and concise
  output keeps its explicit per-verb policy unchanged. Trial instrumentation is
  keys-only: each `_finish_run` appends one row to
  `runtime/usage/shadow/expansion_profile.jsonl` (`profile`, `status`,
  `completed`/`failed`, `usd`, `tokens_total`, no prompt text or message
  bodies; `runner.py:10126-10133`) and `_record_merge_intent` tags each merge
  line with `expansion_profile` (`cli.py:6520-6559`). `expansion_profile.compare`
  (`expansion_profile.py:317`) joins those over a one-week window and reports
  completion rate, failures per run and cost per merge for baseline and
  expansion side by side (`system/tests/test_expansion_profile.py`).
  Numbers recorded: audit baseline (14d to 2026-12-21) 1,934 of 2,421 runs
  completed (79.9%), 0.201 failures per run, 60 merges, $71.66 -> $1.19 per
  merge; live baseline week (2026-12-16T16:30Z..2026-12-23T16:30Z, baseline
  caps) 2,915 runs, 1,250 completed (42.9%), 1,664 failed (0.571 failures per
  run), $71.26 over 62 merges -> $1.15 per merge; one-week shadow comparison
  fixture (instrumentation check, `test_expansion_profile.py`) baseline
  3/4 completed (75.0%), 0.25 failures per run, $6.00/2 merges -> $3.00 per
  merge vs expansion 2/3 completed (66.7%), 0.333 failures per run,
  $3.00/1 merge -> $3.00 per merge. **Tracked live one-week shadow window**:
  started 2026-12-24T03:15Z and ends 2026-12-31T03:15Z with
  `AGENTS_EXPANSION_PROFILE=track3-expansion-2026-12` in the ops-owned host
  env (`copilot.env`, backup `~/.cache/ops-expansion-window-20261224/env.bak`),
  recorded in `runtime/usage/shadow/expansion_profile.window.json` and in the
  one-shot `sched_expansion_week_verify` schedule (`system/config/schedules.json`,
  fires 2026-12-31T03:30Z). That follow-up runs
  `expansion_profile.compare(since="2026-12-24T03:15:00Z",
  until="2026-12-31T03:15:00Z")` and records the live one-week shadow after
  row here (baseline vs expansion completion rate, failures per run and cost
  per merge) once expansion runs > 0. **After row (recorded at the 2026-12-31T03:30Z close-out; window 2026-12-24T03:15:00Z..2026-12-31T03:15:00Z)**: baseline 3 runs (2 completed, 1 failed; completion rate 0.6667; 0.3333 failures per run; $1.3825; 0 merges; cost per merge null) vs expansion `track3-expansion-2026-12` 2,204 runs (1,989 completed, 189 failed; completion rate 0.9025; 0.0858 failures per run; $158.8177; 120 merges; $1.3235 per merge); baseline caps restored 2026-12-31T03:35Z.
  The zero-LLM on-week gate job (`sched_track4_onweek_health` every 6h and
  `sched_track4_retirement_verify` at 2027-01-01T13:15Z, `track4_onweek.py`)
  treats this 2026-12-31T03:15Z window end and the `sched_expansion_week_verify`
  03:30Z close-out as a dependency: at/after 03:30Z the pending after-row text
  must be replaced with a final, non-negated, non-modal, non-provisional/hedged
  record before retirement eligibility is reported (qualifiers such as
  `subject to`, `provisional`, `preliminary`, `draft`, `interim`, `unofficial`,
  `so far`, `for now`, `unconfirmed`, `disputed`, `with caveats`, or
  hedged/provisional/reported/unverified wording such as `estimated`,
  `reportedly`, `supposed to`, `in theory`, `roughly`, `seems`, `appears`,
  `apparently`, `believed`, `under review`, `we think`, `TBD`, `assumption`,
  `reported`, `approximately` or `unverified` fail closed as missing), and the
  G3 gate requires at least one in-window
  `expansion_profile.jsonl` run with
  `profile=track3-expansion-2026-12` (`ts` in
  2026-12-24T03:15:00Z..2026-12-31T03:15:00Z): a recorded after row with
  `runs=0` sets G3 `no_go` reason `expansion_runs_zero` (evidence
  `runs=0 window=2026-12-24T03:15:00Z..2026-12-31T03:15:00Z`), not green.
  The one-shot retirement tick reports per-flag eligibility to `main` (the
  6h health job suppresses repeated gate-eligibility reports after that
  emission or once the freeze is lifted; drift/rollback reports still fire,
  `track4_onweek.py:3701-3750`). The five
  Track 4 v2 flags are retired with the post-retirement `copilot.env` sha256
  `ddd7eb80...`; after the gate `sched_track4_onweek_health` is set
  `enabled: false` and `sched_track4_retirement_verify` stays as the
  2027-01-01 historical record. Trace:
  Track 3 Table 8 (`audit :200`), human option C msg_17979008016207e7298,
  main task msg_1798072896072a4feb0 and on-week gate task
  msg_1798210471808488c6a.

## 15. Site boundary: office registry drift

`office_registry_drift` compares the office-local `AGENTS_ORG_CONFIG` registry
with the shipped `projects` table (`system/agentsctl/config.py:2176-2221`): the
allowlist is the shipped projects whose `site` is `office` plus the shipped
checkout itself; an office row is accepted for that checkout by `repo` or, when
`repo` is absent, by matching `path`, so a repo-less `agents-local` maintenance
row is allowed only at the shipped checkout path and the guard is not widened
otherwise. Test: `system/tests/test_core.py:458-494`
(`test_accepts_a_repo_less_row_only_at_the_shipped_checkout_path`). Trace:
human 2026-12-11 msg_1796994734798a0094a and msg_1797028063553527ef4.

## 16. Out of scope: project and site rows

The OT-Python project/site directives are **out of scope** for this contract:
the 2026-11-20 deploy-sync option A (msg_1795202729194d09ecb), the 2026-11-23
and 2026-12-04 office-only testing/site rules (msg_1795450044359056c6b,
msg_1796411879912c1e7f0), the 2026-12-19 `ot-python-home` registration
(msg_17976955020881474d7), and the 2026-12-19/21 home dev/deploy directives
(msg_1797721008107c69228, msg_1797721026101fbe383, msg_1797895103991b6637e).
They configure the project's own checkout and site (Qwarkster/OT-Python
`docs/deploy-conditions.md`) through the site-local registry override
(`AGENTS_ORG_CONFIG`, `system/config/README.md:37-40`), not the shipped agents
system; the project rows are not present in the shipped `system/config/org.json`
after the privacy scrub. No rule in sections 1-15 applies to them.
