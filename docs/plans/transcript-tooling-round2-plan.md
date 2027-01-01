# Runtime transcript tooling round 2 — implementation plan

Date: 2026-12-30 (UTC). Author: `triage`. Project: `agents`.
Plan id: `agents:docs/plans/transcript-tooling-round2-plan.md` (canonical path
`docs/plans/transcript-tooling-round2-plan.md`).
Source report: `agents/generalist/artifacts/2026-12-30-transcript-tooling-review-round2.md`
(scan JSONs alongside it: `2026-12-30-transcript-scan-round2.json`,
`2026-12-30-transcript-scan-round2-runs.json`; reproduction script
`2026-12-30-transcript-scan-round2.py`).
Human approval: `web`, `msg_1798647946252408cd5` — approved implementing all
report §5 recommendations (1–10) plus the small §3 residual cleanups.
Dispatch task: `main`, `msg_1798652295560b314c3` (root `msg_1798647946252408cd5`).

Prior round P1–P7 already shipped (`#1692`, `#1697`, `#1691`, `#1829`, `#1833`);
do not re-propose them (report §6). Only the §3 residual wording cleanups and
the new §5 findings are in scope.

## 1. Goal and definition of done

**Goal:** implement every recommendation of the 2026-12-30 runtime transcript
tooling review (report §5 items 1–10) so the `#1833` blocking-guard regime and
the per-turn context cap stop wasting agent calls, and align the force-push
policy across guard, docs and skills.

**Definition of done:**

- Report §5 recommendations **1–10** are each implemented, tested with targeted
  `system/tests/test_*.py` selectors, and merged to `main` by `pm` under policy.
- The small report §3 residual cleanups are merged:
  - **P1 residual:** the prompt skill index no longer says "read
    `shared/skills/.../SKILL.md`" when the skill is loaded; it points agents at
    the loaded skill (`skill` tool / materialized path).
  - **P6 residual:** the shell-safety line in skills/AGENTS notes covers
    **any double-quoted bash string, including grep patterns with literal
    backticks**; single-quote the pattern.
- Every PR body pastes the narrowest targeted test command it ran and its
  result; branches are `agent/<agent>/<slug>` from `origin/main`; `pm` merges.
- The plan checklist in §8 is updated by the final verification item and all
  rows are checked or have a dispatched fix task.
- No report §5 item is left without a merged change or a recorded deviation.

## 2. Assumptions and decisions recorded for this plan

1. **Force-push policy (report §4.5/§5.5 policy choice — decided, not a human
   gate):** keep the existing org-wide deny. Shared memory
   `org.force-push-forbidden-use-merge-commit` and
   `system/config/org.json` `tool_guards.deny_force_push=true` stay. Implement
   as:
   - the `deny_force_push` denial message (currently "force-push is forbidden:
     it can rewrite a shared branch" at
     `system/agentsctl/guard_rules.py:2209`, `:2262`, `:2392`) names the memory
     key `org.force-push-forbidden-use-merge-commit` and the merge-commit
     workaround (`git merge origin/main` instead of `--force-with-lease`);
   - `shared/skills/workflow/worktree-pr-loop/SKILL.md` (currently "Never
     force-push a shared branch" at line 33), agent AGENTS files and the
     preflight recipe state that **any** `--force`/`-f`/`--force-with-lease`
     push is denied, including on the agent's own task branch, and how to
     recover with a merge commit;
   - the leading `+HEAD:` refspec bypass (`git push origin +HEAD:...`, observed
     in `run_179861589946292faae`) is handled explicitly: **tighten**
     `_force_push` (`system/agentsctl/guard_rules.py:1525-1529`) to also match
     a leading `+` force refspec (e.g. `+HEAD:refs/heads/...`,
     `+refs/heads/x:refs/heads/x`) and document it as denied in the skill/AGENTS
     wording and the denial text.
2. **`docs/plans/` is a new directory in `Qwarkster/agents`.** Plan discovery in
   `system/agentsctl/plans.py` already accepts `docs/plans/*.md`
   (`PLAN_DIR_NAMES`), so the generalist PR creates the directory. `ops` pins it
   explicitly with `./agentsctl plan register ...` after merge, so discovery is
   not relied on.
3. **Anchors re-checked against `main` at `6e4a728` (2026-12-30):** all report
   anchors exist with at most small line drift:
   - `system/config/org.json:115` — `"context_max_bytes_per_turn": 8000`;
     `:411` reviewer `deny` includes `shell(git push)`.
   - `system/agentsctl/context_budget.py:1597-1614` — per-turn cap full-stub.
   - `system/agentsctl/guard_rules.py:1915-1960` — `_gh_api_merge` returns
     `True` on uninspectable `--input`/field before checking the endpoint;
     `:1052` `_read_body_file`, `:1125` `_body_texts`, `:1386`
     `_outbound_bodies`, `:1483` `_outbound_secret`, `:2054-2070`
     `_rule_kill_non_numeric_pid` (denial text), `:2145-2161`
     `_rule_outbound_secrets` (opaque "could not be inspected" denial).
   - `system/agentsctl/read_nudge.py:100` — `ReadNudge(threshold=2,
     max_hints=1)`.
   - `system/agentsctl/project.py:465-467` — template bootstrap commit uses
     `-c user.name=agentsctl` / `-c user.email=agentsctl@localhost` only, no
     repo-local config; `system/agentsctl/worktree.py:1671-1674` — same `-c`
     fallback for wip commits.
   - `system/agentsctl/finish.py` + `system/agentsctl/cli.py:1394` `cmd_finish`
     — current flags have no `--summary-file`, `--next-action-file`,
     `--from-json`/`--result-file`, `--verify-only` (confirmed via
     `agentsctl finish --help`).
   - `system/cli_plugin/notice_hook.py` — notice hook; fail-open/timeout and
     lock-contention check needed.
   - `shared/skills/workflow/worktree-pr-loop/SKILL.md:33,39-40`.
4. **Dispatch chain is linearized by the dispatch message:** the message
   mandates `depends_on_previous: true` + `gate_deadline: auto:+48h` on every
   link after the first, so the work slices run one link at a time (at most one
   active worker per link; within a link the owner may use at most 3 workers
   total, 1 lead + 3 workers org budget). File ownership per slice is disjoint
   (see §3), so the slices remain safe to re-parallelize later if desired.
5. **Report numbers are projections, not A/B measurements** (report §7). Each
   slice states concrete acceptance checks/tests instead of chasing the
   projected call counts.
6. **Optional item** (reusable doc-anchor refresh/check helper, report §4.11 /
   §5 item 10) is scheduled last before verification; it may be closed as
   "not needed" by its owner with a one-line rationale, but must not silently
   vanish from the checklist.

## 3. Concurrency and file ownership

- Max **3 workers in flight** org-wide; in this chain one link is active at a
  time. Each link is one PR slice owned by one agent.
- File ownership (do not cross these boundaries inside a slice):
  - **Ops slice 1 (budget + guard):** `system/agentsctl/context_budget.py`,
    `system/agentsctl/guard_rules.py`, `system/agentsctl/guard_legacy.py`,
    `system/agentsctl/guard_router.py`, `system/agentsctl/fileview.py`,
    `system/config/org.json`, guard/budget tests.
  - **Ops slice 2 (finish/nudge/identity/small):** `system/agentsctl/finish.py`,
    `system/agentsctl/cli.py`, `system/agentsctl/read_nudge.py`,
    `system/agentsctl/project.py`, `system/agentsctl/worktree.py`,
    `system/cli_plugin/notice_hook.py`, the `create` tool alias location, and
    their tests.
  - **Resources slice (docs/skills/prompt/preflight):**
    `shared/skills/**`, `agents/*/AGENTS.md`, `docs/cli-ref.md`,
    `system/agentsctl/prompt_builder_v2.py`, `system/agentsctl/prompt_blocks.py`
    prompt/preflight text, prompt/preflight tests.
- Landing place for every implementation slice: branch
  `agent/<agent>/<slug>` from `origin/main`, PR to `Qwarkster/agents`; `pm`
  merges under policy; contributors never merge. Artifacts/scratch files stay
  under `agents/<agent>/artifacts/` or `runtime/tmp`, never the checkout root.
- PR body must state: what changed and why, the narrowest targeted test command
  and its result, `git diff --stat`, limits, and that `pm` should merge.

## 4. Wave 0 — plan document, merge, activation (already dispatched by this run)

Owner chain: `generalist` → `pm` → `ops`. These links are emitted in
`result.json.next_actions` by the triage run `msg_1798652295560b314c3`.

- **WI-0 (generalist):** branch `agent/generalist/transcript-tooling-round2-plan`
  from `origin/main`, add `docs/plans/transcript-tooling-round2-plan.md` copied
  verbatim from
  `agents/triage/artifacts/transcript-tooling-round2-plan-2026-12-30.md`, open
  PR "docs: transcript tooling round-2 implementation plan". Docs only; hand to
  `pm`.
- **WI-1 (pm):** merge the plan doc PR (or verify already merged by the
  scheduled PR triage).
- **WI-2 (ops):** register and activate the plan after merge — ensure
  `/home/user/projects/agents` has the plan file, run
  `./agentsctl plan register --project agents --path docs/plans/transcript-tooling-round2-plan.md --state active --by web`
  and `./agentsctl plan set agents:docs/plans/transcript-tooling-round2-plan.md --state active --by web`;
  verify `./agentsctl plan list --project agents --json`,
  `/api/projects/plans?project=agents`, and
  `./agentsctl plan has-work --lead pm --json`; save evidence to
  `agents/ops/artifacts/transcript-tooling-round2-plan-activation-2026-12-30.json`.
  No repo commit.

## 5. Wave 1 — implementation slices

Each slice branches from `origin/main` **after WI-2 is done**, runs its
targeted tests, opens one PR to `Qwarkster/agents`, and hands to `pm`.

### WI-3 — Ops slice 1: per-turn cap + guard fixes (owner `ops`)

**Files:** `system/agentsctl/context_budget.py`, `system/config/org.json`,
`system/agentsctl/guard_rules.py`, `system/agentsctl/guard_legacy.py`
(parity if a rule is mirrored), `system/agentsctl/guard_router.py`,
`system/agentsctl/fileview.py`, and tests
`system/tests/test_context_per_turn_budget.py`,
`test_context_budget_per_verb.py`, `test_guard_rules.py`,
`test_guard_differential.py`, `test_guard_engine_v2.py`,
`test_guard_kill_pid.py`, `test_tool_guard_hook.py`,
`test_tool_pre_bash_guard.py`, `test_transcript_tooling_fixes.py`.

Sub-items (all in this one PR; one owner, disjoint from slice 2):

- **WI-3a — Report §5.1: raise/reconsider per-turn 8 KB cap.**
  - Anchors: `system/config/org.json:115`
    `"context_max_bytes_per_turn": 8000`; `system/agentsctl/context_budget.py:1597-1614`
    full-stub branch; `config.py:365,1893` and `context_budget.py:949-952`
    default/override plumbing; `DEFAULT_PER_TURN_BYTES` (8 KB) near
    `context_budget.py:100`.
  - Change: raise `limits.context_max_bytes_per_turn` to **24 KB** (config
    default and `org.json`, within the 512 KB context limit) and stop
    full-stubbing the 2nd–Nth call in a turn: when the turn budget is exhausted,
    keep a head/tail slice (or split the remaining budget across calls) rather
    than replacing the whole result with a marker; retain the full spill file.
    Make the stub/truncation hint name `agentsctl ctx digest <path>` and the
    spill path.
  - Acceptance: a turn with three 12 KB tool results keeps useful slices of all
    three under the 24 KB turn cap; spill path still written; stub hint includes
    `agentsctl ctx digest` and the spill path; existing per-call 20 KB and
    per-verb caps unchanged.
  - Tests: `system/tests/test_context_per_turn_budget.py`,
    `test_context_budget_per_verb.py`, `test_context_path_budget.py`,
    `test_context_run_budget.py`.
- **WI-3b — Report §5.2 (guard side): outbound body-file inspection + message.**
  - Anchors: `system/agentsctl/guard_rules.py:1052` `_read_body_file`, `:1125`
    `_body_texts`, `:1386` `_outbound_bodies`, `:1483` `_outbound_secret`,
    `:2145-2161` `_rule_outbound_secrets`; mirrored logic in
    `system/agentsctl/guard_legacy.py` if still routed.
  - Change: when the same command writes a heredoc/redirect body to the same
    `--body-file` path (e.g. `cat > f <<'EOF' ... ; gh pr create --body-file f`
    or `gh pr create --body-file "$TMPDIR/x" <<EOF` patterns found by parsing
    the command text/segments), inspect that inline text for secret patterns
    before denying; if the file is truly uninspectable, the denial names the
    resolved path, states the file was absent/unreadable at pre-hook time, and
    gives the one-line fix: "write the body in a separate bash call under
    `$TMPDIR`/`runtime/tmp`, not `/tmp`". Never fail closed with an opaque
    "unreadable or oversized file..." message alone.
  - Acceptance: heredoc-to-same-file send passes when secret-free and denies
    when the heredoc body contains a token-shaped secret; uninspectable case
    includes the resolved path and the `$TMPDIR` instruction in the denial
    reason; no regression for `$TMPDIR`/`$HOME` body-resolution tests.
  - Tests: `system/tests/test_guard_rules.py`,
    `test_transcript_tooling_fixes.py` (`test_guard_reads_body_file_through_tmpdir`),
    `test_tool_guard_hook.py`.
- **WI-3c — Report §5.4: `_gh_api_merge` false positives.**
  - Anchors: `system/agentsctl/guard_rules.py:1915-1960` `_gh_api_merge`
    (early `return True` on uninspectable `--input`/`-f` before endpoint check),
    `_deny_pr_merge` below it; GraphQL `_gh_api_graphql`.
  - Change: parse the command tokens for the endpoint/query first. Fail closed
    on an uninspectable `--input`/field **only** when the call can be a merge
    (`PULL_MERGE_PATH`, `mergePullRequest`, or a GraphQL mutation); otherwise
    allow non-merge `gh api` calls such as PR body `PATCH repos/.../pulls/<n>`
    and branch-protection `PUT .../branches/<b>/protection`. Hint/denial names
    the endpoint that triggered it.
  - Acceptance: body PATCH and branch-protection PUT with `--input <file>` from
    a non-lead are allowed; `PUT .../pulls/<n>/merge` and GraphQL
    `mergePullRequest` with unreadable input still deny with the endpoint named.
  - Tests: `system/tests/test_guard_rules.py`, `test_guard_differential.py`,
    `test_guard_engine_v2.py`.
- **WI-3d — Report §5.5 (guard side): force-push policy alignment.**
  - Anchors: `system/agentsctl/guard_rules.py:1525-1529` `_force_push`;
    denial strings `:2209`, `:2262`, `:2392`; `_no_git_gh_rule` force branch
    `:2255-2263`; config `system/config/org.json` `tool_guards.deny_force_push`
    stays `true`.
  - Change: keep the deny; reword the denial to name the shared-memory key
    `org.force-push-forbidden-use-merge-commit` and the merge-commit workaround
    (`git merge origin/main` into the branch, push without force). Tighten
    `_force_push` to also match a leading `+` force refspec argument (e.g.
    `git push origin +HEAD:refs/heads/x`, `+<src>:<dst>`) and note that in the
    hint. Keep docs wording in WI-5.
  - Acceptance: denial text contains the memory key and merge-commit workaround;
    `git push origin +HEAD:refs/heads/agent/x/y` is denied; plain
    `git push origin HEAD`, `--force-with-lease`, and `-f` behave as before
    (`--force*`/`-f` denied).
  - Tests: `system/tests/test_guard_rules.py`, `test_guard_differential.py`,
    `test_guard_engine_v2.py`.
- **WI-3e — Report §5.8: `deny_kill_non_numeric_pid` variable allowance/hint.**
  - Anchors: `system/agentsctl/guard_rules.py:1645-1695` (`_kill_bad_operand`,
    `_kill_preflight`), `:2054-2070` `_rule_kill_non_numeric_pid`; hint text in
    `system/config/org.json:98` and rule metadata `:2296-2302`.
  - Change: in the same script/compound command, allow `kill` of a variable
    assigned earlier from `$!` or `$(cat <file>)` (e.g. `pid=$!` / `SRV=$!` /
    `$(cat ...)`); when a variable cannot be resolved (pre-run), include an
    improved hint ("capture the numeric PID in a separate call, e.g. `pgrep -f`
    or write/read a pidfile, then `kill <pid>`") and avoid blocking
    side-effect-free compound commands where safe.
  - Acceptance: `server & pid=$!; curl ...; kill $pid` passes; bare
    `kill $unknown` still denied (or allowed only with the new hint where the
    script assigns it); existing `kill $(cat ...)` behavior tested.
  - Tests: `system/tests/test_guard_kill_pid.py`, `test_guard_rules.py`.
- **WI-3f — Report §5.3 (ops side): `view`/`create` error text suggests `$TMPDIR`.**
  - Anchors: `system/agentsctl/fileview.py:14,143,209,239`; the `view`/`create`
    "Outside the sandbox's readable/writable paths" messages (report §4.3 cites
    `run_17985039374075e5f77.jsonl:12156-12157`,
    `run_1798492494123d0ee6c.jsonl:18747`). Locate the exact emitters via grep
    for "Outside the sandbox".
  - Change: path-denial errors name the path, explain bash `/tmp` is private
    per call, and suggest `$TMPDIR` (`runtime/tmp`) or
    `agents/<agent>/artifacts/`. Optional cheap alternative (sandbox-consistent
    `/tmp` mount) may be scoped out with a note in the PR if not cheap.
  - Acceptance: error strings for `view`/`create` outside-visible-path include
    `$TMPDIR` suggestion; add/extend a unit test asserting the message text.
  - Tests: `system/tests/test_transcript_tooling_fixes.py`,
    `test_tool_pre_bash_guard.py` (or the file covering the view/create error).

Slice 1 test command (paste command + result in the PR body):

```bash
AGENTS_HOME="$PWD" python3 -m unittest \
  system.tests.test_context_per_turn_budget \
  system.tests.test_context_budget_per_verb \
  system.tests.test_context_path_budget \
  system.tests.test_context_run_budget \
  system.tests.test_guard_rules \
  system.tests.test_guard_differential \
  system.tests.test_guard_engine_v2 \
  system.tests.test_guard_kill_pid \
  system.tests.test_tool_guard_hook \
  system.tests.test_tool_pre_bash_guard \
  system.tests.test_transcript_tooling_fixes -q
```

### WI-4 — Ops slice 2: `finish` ergonomics, `read_nudge`, identity, small fixes (owner `ops`)

**Files:** `system/agentsctl/finish.py`, `system/agentsctl/cli.py`,
`system/agentsctl/read_nudge.py`, `system/agentsctl/project.py`,
`system/agentsctl/worktree.py`, `system/cli_plugin/notice_hook.py`, the
`create` alias implementation location, and tests
`system/tests/test_result_guard.py`, `test_result_verify_required.py`,
`test_read_nudge.py`, `test_project_setup.py`, `test_worktree_lifecycle.py`,
`test_guard_notice_delivery.py`, `test_transcript_tooling_fixes.py`.

Sub-items:

- **WI-4a — Report §5.6 (ops side): `finish` file-input friendly + verify-only.**
  - Anchors: `system/agentsctl/finish.py` (`build_payload`, `finish`,
    `parse_next_action`), `system/agentsctl/cli.py:1394` `cmd_finish` and its
    argparse block; current `--help` confirms flags
    `--status/--summary/--verify/--artifact/--journal/--outbox/--next-action/
    --memory/--question/--recommendation` and no file inputs.
  - Change: add `--summary-file`, `--next-action-file` (repeatable or JSON
    array/file), `--from-json`/`--result-file`, and `--verify-only` (re-run the
    verify command against the existing checkpoint without overwriting other
    fields); **omitting `--summary` preserves the existing summary** (fixes
    `--summary "noop"` overwrite); keep one-call edit-safe semantics and the
    verify validation. Note the checkpoint race rationale in the finish module
    docstring/help (supervisor refreshes the checkpoint between `view` and
    `edit`, so `finish` merge-writes instead of replacing the file).
  - Acceptance: `finish --summary-file <path>` writes the file contents as the
    summary without shell quoting; `finish --status done --verify-only` updates
    only verify fields; `finish --status done --verify ...` without `--summary`
    keeps the existing summary (not empty); `--from-json` merges a JSON object.
  - Tests: `system/tests/test_transcript_tooling_fixes.py` (finish tests),
    `system/tests/test_result_guard.py`, `test_result_verify_required.py`.
- **WI-4b — Report §5.7 (ops side): `read_nudge` effective after #1.**
  - Anchors: `system/agentsctl/read_nudge.py:100` `ReadNudge(threshold=2,
    max_hints=1)` and its hint emission/counters; runner/session wiring that
    installs it.
  - Change: allow 2–3 hints with a cooldown (e.g. `max_hints=3`,
    `cooldown_turns>=...` — pick smallest reversible default) or steer once per
    turn after repeated bash reads; keep hint text pointing at
    `view(path, view_range)` / the `grep` tool. Prompt wording for this item is
    in WI-5 (resources); native `grep`/`glob` surfacing decision recorded in
    WI-5.
  - Acceptance: second and later bash-read clusters after cooldown re-emit the
    hint up to `max_hints`; no hint storm within one turn; existing tests
    updated.
  - Tests: `system/tests/test_read_nudge.py`.
- **WI-4c — Report §5.9: new-project bootstrap git identity.**
  - Anchors: `system/agentsctl/project.py:465-467` (template bootstrap commit
    uses `-c` only), `system/agentsctl/worktree.py:1671-1674` (wip commit `-c`
    fallback).
  - Change: set repo-local `user.name`/`user.email` when `agentsctl project new`
    creates/bootstraps a project repo and during worktree setup when missing
    (e.g. `agentsctl` / `agentsctl@localhost` or the org identity used
    elsewhere), so `git commit` no longer exits 128 with `Author identity
    unknown` in towerrpg/chess-trainer-style repos. Only set when unset; do not
    override existing identity.
  - Acceptance: a freshly bootstrapped project/worktree repo has
    `git config --get user.name` and `user.email` set; existing configured
    identity is preserved.
  - Tests: `system/tests/test_project_setup.py`,
    `system/tests/test_worktree_lifecycle.py`.
- **WI-4d — Report §5.10 (ops side): notice hook fail-open + `create` `content` alias.**
  - Anchors: `system/cli_plugin/notice_hook.py` (hook catches exceptions and
    exits 0, yet CLI reported `Denied by preToolUse hook from
    "agents-runner-notices" (hook errored)` at
    `run_1798632460887aee9c6.jsonl:5692`,
    `run_179863454309346476e-verify.jsonl:1456`); `create` tool argument handling
    (report cites `create` sent `content` instead of `file_text` at
    `run_17984990618351b48f7.jsonl:2872`,
    `run_17986067814154bf155.jsonl:8161,20673`).
  - Change: make the notice hook truly fail-open (ensure non-deny exit contract,
    add timeout/`on_failure` guard in the hook config/plugin manifest, bound
    `fcntl.flock` waits so lock contention cannot hang the hook); investigate
    and note the root cause in the PR. Accept `content` as an alias for
    `file_text` for the `create` tool where arguments are handled (or map in
    the hook/runner; choose the smallest place), or if a CLI alias is not
    possible, coordinate the prompt note in WI-5.
  - Acceptance: hook timeout/exception does not deny the tool call (unit test);
    `create` with `{"path": ..., "content": ...}` succeeds or maps to
    `file_text`; lock wait is bounded.
  - Tests: `system/tests/test_guard_notice_delivery.py`,
    `system/tests/test_transcript_tooling_fixes.py`, and the create-tool test
    file located in the slice.

Slice 2 test command (paste command + result in the PR body):

```bash
AGENTS_HOME="$PWD" python3 -m unittest \
  system.tests.test_result_guard \
  system.tests.test_result_verify_required \
  system.tests.test_read_nudge \
  system.tests.test_project_setup \
  system.tests.test_worktree_lifecycle \
  system.tests.test_guard_notice_delivery \
  system.tests.test_transcript_tooling_fixes -q
```

### WI-5 — Resources slice: docs, skills, prompt/preflight wording (owner `resources`)

**Files:** `shared/skills/**/SKILL.md`, `agents/*/AGENTS.md` (including
`agents/reviewer/AGENTS.md`), `docs/cli-ref.md`, and prompt/preflight text in
`system/agentsctl/prompt_builder_v2.py` and `system/agentsctl/prompt_blocks.py`
(plus their tests). No ops code files (owned by WI-3/WI-4).

Sub-items:

- **WI-5a — Report §5.2/§5.3 docs: outbound body-file + `$TMPDIR` rules.**
  - Anchors: `shared/skills/workflow/worktree-pr-loop/SKILL.md:39-47` (shell
    safety + CLI recipes), `shared/skills/workflow/inbox-task-intake/SKILL.md`,
    other `shared/skills/workflow/*/SKILL.md` shell-safety lines, agent
    `AGENTS.md` shell-safety lines (e.g. `agents/main/AGENTS.md:181`,
    `agents/ops/AGENTS.md:120`), preflight/CLI recipes rendered at
    `system/agentsctl/prompt_builder_v2.py:261`.
  - Change: state explicitly (one line each):
    - "Bash sandbox `/tmp` is private per call; cross-call files (PR/mail
      bodies, scratch inputs, files `view`/`create`/guard/verify will read)
      must live under `$TMPDIR` (`runtime/tmp`) or `agents/<agent>/artifacts/`."
    - "Write a `--body-file` body in a separate call under
      `$TMPDIR`/`runtime/tmp`, not `/tmp`; a same-command heredoc may be
      inspected by the guard or denied if uninspectable."
- **WI-5b — Report §5.5 docs: force-push policy.**
  - Anchors: `shared/skills/workflow/worktree-pr-loop/SKILL.md:33` ("Never
    force-push a shared branch"), agent `AGENTS.md` git-push lines, preflight
    recipes.
  - Change: state that **any** `--force`/`-f`/`--force-with-lease` (and leading
    `+` refspec such as `+HEAD:...`) `git push` is denied by the guard, even on
    the agent's own `agent/<agent>/...` branch; recover by merging
    `origin/main` into the branch and pushing normally; cite shared memory key
    `org.force-push-forbidden-use-merge-commit`.
- **WI-5c — Report §5.6/§5.7 docs + prompt: `finish` first, read guidance.**
  - Anchors: output-contract / finish prompt text in
    `system/agentsctl/prompt_blocks.py` and `prompt_builder_v2.py` (grep for
    `finish` and `render_output_path`); preflight CLI recipes at
    `system/agentsctl/prompt_builder_v2.py:261`; `docs/cli-ref.md:54` finish
    row.
  - Change: output contract says **use `./agentsctl finish` first** (manual
    `edit` is fallback), mention file-input flags; preflight recipe lists all
    commonly used flags (`--artifact`, `--next-action`, `--memory`, `--question`,
    `--journal`, `--outbox`, `--verify-cwd`, plus the new `--summary-file`,
    `--next-action-file`, `--from-json`/`--result-file`, `--verify-only` once
    WI-4a lands); note omitting `--summary` preserves the existing summary and
    the checkpoint-race rationale in one sentence. Add prompt guidance: prefer
    `view(path, view_range)` for file reads and the `grep` tool for searches,
    keep parallel reads small; record the decision on whether native
    `grep`/`glob` stay surfaced (they had 7/0 uses in the cohort — keep them
    listed but not emphasized unless tests/keys require).
- **WI-5d — Report §5.10 docs: reviewer `shell(git push)` deny + `work has-work` exit 1.**
  - Anchors: `system/config/org.json:411` reviewer deny `shell(git push)`;
    `agents/reviewer/AGENTS.md`; `docs/cli-ref.md` / CLI recipes for `work
    has-work`; shared memory `runtime.git-push-denied-use-gh-api`.
  - Change: one line in `agents/reviewer/AGENTS.md` (and preflight note) that
    reviewer shell `git push` is CLI-denied — use `gh api` or hand off to the
    contributor; document that `agentsctl work has-work` exits 1 when
    `"work": false` (do not embed in `&&` chains without handling exit 1).
- **WI-5e — Report §3 residuals P1 + P6.**
  - P1 anchors: `system/agentsctl/prompt_blocks.py:212,1889` and the prompt
    skill index line that says "read `shared/skills/.../SKILL.md`" (grep
    `shared/skills` in prompt rendering; report §3 P1). Change wording to point
    at the loaded/materialized skill (e.g. "loaded via the `skill` tool; if not
    loaded, read the linked path"), so agents stop `cat`ing SKILL.md 72 times.
  - P6 anchors: shell-safety line in `shared/skills/workflow/*/SKILL.md` and
    `agents/*/AGENTS.md` ("blocks backticks and nested shell expansion inside
    double-quoted strings"). Change to cover **any double-quoted bash string,
    including grep patterns with literal backticks** (e.g. `grep "`foo`"`),
    and say single-quote the pattern.
  - Tests: if prompt text is snapshot/byte-tested
    (`system/tests/test_prompt_builder_v2.py`), update fixtures intentionally
    and show the updated expectation in the PR.

Slice 5 test command (paste command + result in the PR body):

```bash
AGENTS_HOME="$PWD" python3 -m unittest \
  system.tests.test_preflight \
  system.tests.test_prompt_builder_v2 \
  system.tests.test_prompt_skills \
  system.tests.test_prompt_limits \
  system.tests.test_config_prompt_keys -q
```

### WI-6 — Optional anchor helper (owner `generalist`)

- **Report §4.11 / §5.10 optional:** reusable doc-anchor refresh/check helper
  (path+branch aware, basename disambiguated) for the repeated Track 4 anchor
  scripting; report cites wrong-basename self-corrections at
  `run_1798478256075aac176.jsonl:1386`,
  `run_1798474997242b8fbfa.jsonl:26485`,
  `run_1798483647268f494b2.jsonl:4210`.
- Change: small helper script (e.g. under `system/agentsctl/` as a subcommand or
  `tools/`) or a documented recipe; `basename->path` resolution via `git
  ls-files`, anchor verification against a named branch. Owner may close as
  "not needed now" with a one-line rationale recorded in its result (item stays
  visible in the chain either way).
- Acceptance: helper/recipe resolves ambiguous basenames deterministically and
  reports stale line anchors; add a small unittest if code is added.

## 6. Wave 2 — final verification and closeout (owner `triage`)

- **WI-7 (triage):** after all implementation PRs are merged to `main`, audit
  report §5 items 1–10 and §3 residuals P1/P6 against merged `main`: confirm each
  change and its tests are present (`git log`, file anchors, run targeted
  selectors from WI-3/WI-4/WI-5), check the PR checklist in §8, update this
  plan's checklist via a `docs/plans/transcript-tooling-round2-plan.md` PR
  (`- [x]` rows for verified items, note deviations/assumptions), and dispatch
  follow-up fix tasks for anything missing or regressed. Verify plan state:
  `./agentsctl plan list --project agents --json` shows the plan active.
- Acceptance: every checklist row is either checked with a merged PR/commit
  reference or has a queued fix task; closeout result cites the merged PR
  numbers and the test command run.

## 7. Risks, unknowns, and human decisions

- **No human gates** (per dispatch message): the force-push policy choice is
  fixed in §2.1; all other items are implementation details.
- **Risk: guard_rules.py is dense and fail-closed by design (#1833).** Each
  guard change (outbound inspection, `_gh_api_merge`, force-push `+` refspec,
  kill variables) must keep fail-closed behavior for true secrets/merges and
  update `guard_legacy.py` parity only if it is still on the evaluation path;
  differential tests (`test_guard_differential.py`) must stay green.
- **Risk: prompt snapshot/byte tests** (`test_prompt_builder_v2.py`) may fail on
  wording changes; resources updates fixtures deliberately.
- **Risk: `--verify-only`/file inputs and prompt wording land in different
  PRs.** WI-5 runs after WI-4 in the chain, so the recipe can name the new flags;
  if ordering slips, WI-5 must only list flags that exist on `main` at its branch
  point.
- **Unknown: root cause of `agents-runner-notices` hook errors** (hook timeout
  vs lock contention vs CLI hook policy) — WI-4d investigates and makes it
  fail-open regardless; note findings in the PR.
- **Unknown: whether `project new`/worktree identity should also cover existing
  repos** — WI-4c fixes bootstrap/new worktree; existing repos can be fixed
  out-of-band by ops if observed again.

## 8. Progress checklist

One row per work item (mirrors the `result.json.next_actions` chain; the final
verification item ticks these and adds PR/commit references):

- [x] WI-0 `generalist`: plan doc committed verbatim as `docs/plans/transcript-tooling-round2-plan.md` and PR opened — `#1885` (merged `182fea1`; file byte-identical to the triage artifact, closeout `cmp -s` exit 0)
- [x] WI-1 `pm`: plan doc PR merged (or verified merged) — `#1885` merged 2026-12-30T18:27:36Z
- [x] WI-2 `ops`: plan registered and active for `agents`; evidence JSON saved — `./agentsctl plan list --project agents --json` shows `agents:docs/plans/transcript-tooling-round2-plan.md` state `active` (updated_by `web`, 2026-12-30T19:29:04Z); evidence `agents/ops/artifacts/transcript-tooling-round2-plan-activation-2026-12-30.json`
- [x] WI-3 `ops` slice 1 (budget + guard) PR merged — `#1887` (merged `ce71906`):
  - [x] WI-3a §5 item 1: per-turn cap raised/reworked; stub hint names `ctx digest` + spill path — verified `context_max_bytes_per_turn: 24000` (`system/config/org.json:115`, `context_budget.py:103`), per-turn head/tail slice and spill marker naming `./agentsctl ctx digest --path` (`context_budget.py:502`, `:1389`); `test_context_per_turn_budget`, `test_context_budget_per_verb`, `test_context_path_budget`, `test_context_run_budget` green.
  - [x] WI-3b §5 item 2 (guard): heredoc/same-file `--body-file` inspected; denial names path + `$TMPDIR` fix — verified heredoc/redirect same-file parsing (`guard_rules.py:1106`, `:1175`) and denial naming resolved path + `$TMPDIR (runtime/tmp)` fix (`guard_rules.py:1531`, `:1651`); `test_allow_heredoc_body_sent_in_same_command`, `test_deny_secret_in_heredoc_body_sent_in_same_command`, `test_uninspectable_body_denial_names_path_and_tmpdir_fix` green.
  - [x] WI-3c §5 item 4: `_gh_api_merge` fail-closed only for merge endpoints/GraphQL mutation; hint names endpoint — verified `guard_rules.py:2191-2243`; `test_allow_non_merge_gh_api_patch_with_unreadable_input`, `test_deny_merge_endpoint_with_unreadable_input_names_endpoint`, `test_deny_graphql_merge_with_unreadable_input_names_endpoint` green.
  - [x] WI-3d §5 item 5 (guard): deny kept; denial names memory key + merge-commit workaround; leading `+` refspec matched — verified `deny_force_push: true`, `FORCE_PUSH_REASON` names `org.force-push-forbidden-use-merge-commit` + merge-commit workaround (`guard_rules.py:88-96`), `_force_push` matches leading `+` refspec (`guard_rules.py:1694-1700`); `test_deny_leading_plus_refspec_names_memory_key_and_workaround` green.
  - [x] WI-3e §5 item 8: `kill` of same-script `$!`/`$(cat file)` variables allowed or improved hint; compound commands not blocked unnecessarily — verified `_pidfile_substitution` / `_kill_bad_operand` and improved hint (`guard_rules.py:1860-1934`); `test_allow_kill_of_job_pid_variable_in_same_script`, `test_allow_kill_of_pidfile_variable_and_cat`, `test_deny_unknown_kill_variable_with_improved_hint`, `test_guard_kill_pid` green.
  - [x] WI-3f §5 item 3 (ops): `view`/`create` path errors suggest `$TMPDIR`; optional `/tmp` mount scoped — verified repo `/api/view` emitter names the resolved path, `/tmp` privacy and `$TMPDIR (runtime/tmp)` / `agents/<agent>/artifacts/` suggestion (`fileview.py:88-93`; `test_outside_path_message_suggests_tmpdir_and_names_tmp_privacy` green). Deviation (recorded in `#1887`): the literal CLI tool message "Outside the sandbox's readable/writable paths." is emitted by the pinned CLI binary, not this repo; optional sandbox-consistent `/tmp` mount scoped out.
- [x] WI-4 `ops` slice 2 (finish/nudge/identity/small) PR merged — `#1890` (merged `430af41`):
  - [x] WI-4a §5 item 6 (ops): `finish` `--summary-file`, `--next-action-file`, `--from-json`/`--result-file`, `--verify-only`; omitted `--summary` preserves; race rationale noted — verified flags (`cli.py:10822-10860`) and module docstring/help race rationale (`finish.py:12-14`); `test_summary_file_writes_summary_without_shell_quoting`, `test_omitted_summary_preserves_existing_summary`, `test_verify_only_updates_only_verify_fields`, `test_from_json_merges_result_object` green.
  - [x] WI-4b §5 item 7 (ops): `read_nudge` allows 2–3 hints with cooldown or once-per-turn steer — verified `ReadNudge(threshold=2, max_hints=3, cooldown_turns=1)` (`read_nudge.py:103-180`); `test_hint_repeats_after_turn_cooldown_up_to_max_hints`, `test_no_hint_storm_within_one_turn` green.
  - [x] WI-4c §5 item 9: `project new`/worktree setup sets repo-local git user.name/email when unset — verified `ensure_git_identity` (`worktree.py:108`) called from project bootstrap (`project.py:516`) and worktree setup paths; `test_project_new_sets_repo_local_git_identity`, `test_worktree_setup_sets_identity_when_unset`, `test_worktree_setup_preserves_existing_identity`, `test_private_worktree_sets_identity_when_unset` green.
  - [x] WI-4d §5 item 10 (ops): notice hook fail-open + lock wait bounded; `create` accepts `content` alias for `file_text` — verified bounded non-blocking lock `LOCK_TIMEOUT_SECONDS=1.0` (`notice_hook.py:29`, `:111`), always exits 0 (`notice_hook.py:140-177`), `timeoutSec: 5` + `|| true` wrappers (`system/cli_plugin/hooks/hooks.json`), `create` `content`→`file_text` rewrite (`guard_hook.py:41`); `test_hook_proceeds_after_bounded_lock_wait`, `test_hook_always_exits_zero_on_bad_payload_and_missing_dir`, `test_hook_manifest_wrappers_are_fail_open`, `test_create_content_is_mapped_to_file_text` green. Deviation (recorded in `#1890`): the cited `agents-runner-notices` hook-errored denials were pre-hook `bwrap` start failures after the run worktree/`.git` vanished, not `notice_hook` crashes; the vanished-worktree lifecycle race remains outside this slice.
- [x] WI-5 `resources` docs/skills/prompt slice PR merged — `#1895` (merged `e78386b`):
  - [x] WI-5a §5 item 2/3 docs: `$TMPDIR` per-call `/tmp` + separate-call body-file rules in skills/AGENTS/preflight — verified all 12 `agents/*/AGENTS.md` and 4 `shared/skills/workflow/*/SKILL.md` plus `PREFLIGHT_NOTES_LINE` (`prompt_builder_v2.py:73`).
  - [x] WI-5b §5 item 5 docs: any force push (incl. own task branch and `+HEAD:`) denied; merge-commit workaround + memory key stated — verified same 16 docs state the rule and cite `org.force-push-forbidden-use-merge-commit`.
  - [x] WI-5c §5 item 6/7 docs/prompt: `finish` first + all common flags; prefer `view(view_range)`/`grep`; native grep/glob surfacing decision recorded — verified `finish` first + flags (`prompts.py:1763`, `prompt_blocks.py:29`, `docs/cli-ref.md:54`), `# File reads` guidance (`prompts.py:1060-1064`), native `grep`/`glob` decision (stay listed, secondary) recorded; WI-5 tests green. Note: report §5 item 10's `read`/`write` tool-name note is tracked as WI-5f below.
  - [x] WI-5d §5 item 10 docs: reviewer `shell(git push)` deny noted; `work has-work` exit 1 semantics documented — verified `agents/reviewer/AGENTS.md:60-61,94`, preflight note (`prompt_builder_v2.py:76`), `docs/cli-ref.md:109`.
  - [x] WI-5e §3 residuals: P1 skill-index pointer wording; P6 wording covers double-quoted grep/backtick patterns — verified P1 skill index says load via `skill` tool and read the linked path only if not loaded (`prompt_blocks.py:1968,1984`); P6 "any double-quoted string, including grep patterns with literal backticks" in all 16 docs; prompt tests green.
  - [x] WI-5f §5 item 10 residual: `read`/`write` tool-name note (or alias) — landed in `#1904` (merged `5035c52`): `# File reads` now states file tools are `view(path, view_range)` and `create(path, file_text)` with no `read`/`write` tool (`prompts.py:1065-1066`), covered by `test_file_tool_names_are_stated` (`test_prompt_limits.py:107-114`); WI-5 acceptance command `AGENTS_HOME="$PWD" python3 -m unittest system.tests.test_preflight system.tests.test_prompt_builder_v2 system.tests.test_prompt_skills system.tests.test_prompt_limits system.tests.test_config_prompt_keys -q` → `Ran 130 tests`, `OK (skipped=1)`.
- [x] WI-6 `generalist` (optional): reusable doc-anchor refresh/check helper delivered or explicitly waived with rationale — delivered in `#1897` (merged `2011f2d`): `system/tools/doc_anchors.py` (`check`/`resolve`/`refresh`, `--json`), `system/tools/README.md`, `system/tests/test_doc_anchors.py`; `python3 -m unittest system.tests.test_doc_anchors -q` ran 6 tests OK.
- [x] WI-7 `triage`: final audit of §5 items 1–10 + residuals against merged `main`, targeted tests run, checklist updated via PR, gaps dispatched — audited `main` at `f05ea65` (includes `#1885`, `#1887`, `#1890`, `#1895`, `#1897`); targeted selectors run: WI-3 `241 tests OK (skipped=2)`, WI-4 `197 tests OK` (with a temporary `copilot` stub on `PATH` and `TMPDIR=/tmp`, as documented in `#1890`), WI-5 `129 tests OK (skipped=1)`, WI-6 `6 tests OK`; one residual gap (WI-5f) dispatched to `resources`.

Closeout notes (2026-12-30, `main` `f05ea65`):

- Test environment: the WI-4 selector needs a `copilot` stub on `PATH` and `TMPDIR=/tmp` in this org sandbox (as recorded in `#1890`); without it, unrelated tests fail with `binary_missing: copilot binary not found on PATH`. No test/code changes were needed.
- Only open gap found: report §5 item 10's `read`/`write` tool-name note/alias; fix task queued to `resources` (WI-5f). All other §5 items 1–10 and §3 P1/P6 residuals are present on `main` and covered by passing targeted tests.
- P6 wording is present in all 16 docs; `#1895`'s PR-body verify grep `'any double-quoted string'` misses only because the phrase wraps across lines in markdown (`any**` / `double-quoted`), not an implementation gap.

## 9. Reference: report §5 → work item map

| Report §5 item | Summary | Work item(s) | Owner |
|---|---|---|---|
| 1 | Per-turn 8 KB cap → 24–32 KB and/or slice instead of full stub; stub hint | WI-3a | ops |
| 2 | Outbound body-file guard inbox heredoc/same-file; denial names path + `$TMPDIR` fix; docs | WI-3b, WI-5a | ops + resources |
| 3 | Teach `$TMPDIR`, stop `/tmp` assumptions; view/create error text; optional `/tmp` mount | WI-3f, WI-5a | ops + resources |
| 4 | `_gh_api_merge` false positives on uninspectable `--input` | WI-3c | ops |
| 5 | Force-push policy alignment (deny kept; message/skill/AGENTS/preflight; `+` refspec) | WI-3d, WI-5b | ops + resources |
| 6 | `finish` default + file-input friendly + `--verify-only`; contract/recipe wording | WI-4a, WI-5c | ops + resources |
| 7 | `read_nudge` effective after #1 (2–3 hints/cooldown); prompt read guidance | WI-4b, WI-5c | ops + resources |
| 8 | `deny_kill_non_numeric_pid` allow same-script pid variables or better hint | WI-3e | ops |
| 9 | New-project bootstrap git identity (`project.py`, `worktree.py`) | WI-4c | ops |
| 10 | Small fixes: `create` `content` alias; `read`/`write` prompt note; notice hook fail-open; reviewer `shell(git push)` doc; `work has-work` exit 1 doc; optional anchor helper | WI-4d, WI-5c, WI-5d, WI-5f, WI-6 | ops + resources + generalist |
| §3 residual | P1 prompt-index skill pointer wording; P6 double-quoted grep/backtick wording | WI-5e | resources |
