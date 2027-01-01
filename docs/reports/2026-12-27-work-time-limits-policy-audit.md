# Work-time limits policy audit: the 3,000-line rule and other limits

Status: decision-ready report for web, 2026-12-27. Read-only analysis; no policy
change applied. Author: `resources`. Request: web `msg_1798392383601279b41`, routed
by `main` (`msg_17983928191408a356f`). Evidence HEAD: `9339b46` (worktree
`agent/resources/msg-17983928191408a356f`).

## 1. Standalone summary

- The 3,000-line figure began as a documentation acceptance measure in the 2026-12-21
  rewrite audit: "no module over 3,000 lines without a stated reason"
  (`agents/main/notes/rewrite-audit/out/agents-system-rewrite-audit-2026-12-21.md:212`,
  `agents/main/notes/rewrite-audit/build_spec.py:200`). That was a plan rule with an
  explicit exception, not a code rule, and it cites no measurement for the number.
- It became a hard work-time cap on 2026-12-23: PR #1569 (module map, squash `426018b`)
  wrote planned splits "each under 3,000" (`docs/rewrite-module-map.md:39-44`); main's
  2026-12-23 dispatch to `frontend` said to split `static/index.html` into assets under
  3,000 lines (`agents/main/memory/journal/2026-12-23.md:691`); `frontend`'s PR #1583
  (squash `2f4fa08`) added `system/tests/test_panel_split.py` with `LIMIT = 3000` and
  `assertLess(lines, LIMIT)` for every `static/panel/*` file (`:33`, `:50-55`). PR #1596
  (squash `3591e7d`) only recorded that test as a trace in
  `docs/behaviour-contract.md:859`. No human decision, prompt, reviewer criterion, or
  other test added the rule.
- The cost is visible now: at HEAD four of the seven split JS assets sit at 2,938-2,999
  lines (`panel-core.js` 2,998, `panel-dock.js` 2,998, `panel-views.js` 2,999,
  `panel-notes-mobile.js` 2,938), while the legacy `static/index.html` is 20,635 lines
  and has no cap. `frontend` PRs re-route or compact code to stay under the cap
  (#1627 added a new `panel-send-project.js` chunk; #1679 "compacted panel-dock.js to
  2998 lines"; #1689 and #1714 report 2,998/2,999), and `frontend` memory tells agents
  to avoid the near-cap files (`agents/frontend/memory/facts.md:142,146`).
- No other hard source-line cap is enforced in the org. Every other work-time limit is
  mechanical, safety, or cost control (tool guards, read/context caps, prompt/memory
  caps, handoff caps, turn/credit/delegation budgets, result contract, PR
  local-test-evidence gate) or a small advisory/lint check (skill body 60 lines and 6
  frontmatter keys and ASCII, sprint-doc section 4,096 bytes, outbox subject 78 chars,
  reviewer "split if too large"). Inventory and proposals are in section 4.
- Recommendation: yes, make the panel 3,000-line rule an advisory refactor trigger and
  keep the mechanically required reassembly, boot, and router tests. Exact changes,
  owners, and trade-offs are in sections 5 and 6. No settled `decision.*` covers this
  rule, so nothing is reopened (section 7).

## 2. Answers to the four questions

1. **When and how did the rule come about?** 2026-12-21: a documentation acceptance
   measure in the rewrite audit ("no module over 3,000 lines without a stated reason").
   2026-12-23: the module map turned the planned splits into "each under 3,000"; main's
   dispatch told `frontend` to split the panel under 3,000; `frontend` added a test that
   asserts every split asset is strictly under 3,000; PR #1596 wrote the test trace into
   the behaviour contract. It was never a human instruction and was not measured.
   Timeline and citations: section 3.
2. **Does enforcing the cap during implementation cost more than letting files grow and
   triggering refactor tasks?** The evidence supports the preference. The test fails on
   line count, so panel PRs must keep every asset under 3,000 in-flight; `frontend` has
   compacted `panel-dock.js` to 2,998 lines (PR #1679), created an extra chunk to stay
   under (PR #1627), and recorded "put new code in panel-views.js or another lighter
   asset, not panel-core.js" (`agents/frontend/memory/facts.md:142,146`). The rule can
   become advisory/refactor-trigger while the byte-exact reassembly guard stays.
3. **Are other limits imposed the same way?** No other source-line/size cap is hard
   enforced. Two small lint/structure caps exist (shared skill body 60 lines / 6
   frontmatter keys / ASCII; sprint-doc section 4,096 bytes) and one judgment call
   (reviewer may request a split). All other enforced limits are mechanical, safety, or
   context/cost budgets. Full table: section 4.
4. **Who enforces these limits and at what point?** The 3,000 cap is enforced by a unit
   test (`test_panel_split`), run when the panel test slice or the full suite runs and
   reported in PR bodies; it is not in the run prompt, `reviewer` criteria, role
   instructions, or `org.json`. That is why it surfaces as in-flight implementation
   pressure on `frontend` runs rather than as a later review gate. Section 3 and the
   inventory in section 4 show the enforcement point of every other limit.

## 3. Origin, spread, and observed effect of the 3,000-line rule

### 3.1 Timeline (all citations verified)

| Date (UTC) | Event | Evidence |
|---|---|---|
| 2026-12-21 | Rewrite audit Table 9, Track 4 deliverable 1 (owner `resources`): "Module map and boundaries ... no module over 3,000 lines without a stated reason." Documentation acceptance measure only. | `agents/main/notes/rewrite-audit/build_spec.py:200`; `agents/main/notes/rewrite-audit/out/agents-system-rewrite-audit-2026-12-21.md:212` |
| 2026-12-23 11:00:43Z | PR #1569 (squash `426018b`) lands `docs/rewrite-module-map.md`. It keeps the stated-reason exception for six over-3,000 files (rows at `:39-44`), but its "Planned split" column says "each under 3,000" for the Track 3/4 rebuilds (cli, runner, metrics, static/index.html, prompts, deviation). | `docs/rewrite-module-map.md:14`, `:32-44`; https://github.com/Qwarkster/agents/pull/1569 |
| 2026-12-23 | Main's self-improvement tick dispatches Track 4 panel regeneration to `frontend`: "split static/index.html into markup/CSS/view scripts under 3,000 lines, contract sec 13 Panel UI". The "each under 3,000" plan becomes a task requirement. | `agents/main/memory/journal/2026-12-23.md:691`, `:698` |
| 2026-12-23 19:33:10Z | PR #1583 (squash `2f4fa08`, author `frontend`) adds `static/panel/*` and `system/tests/test_panel_split.py`: `LIMIT = 3000` (`:33`) and `test_every_split_asset_is_under_3000_lines` asserts `lines < 3000` for every file in `static/panel/` (`:50-55`). This is the hard cap; no stated-reason escape. The file also adds the legitimate byte-exact reassembly test (`:63-79`). | https://github.com/Qwarkster/agents/pull/1583 |
| 2026-12-24 03:55:45Z | PR #1596 (squash `3591e7d`) records the test trace in contract section 13: "`test_panel_split.py` (assets under 3,000 lines, ...)". It records an existing test; it adds no human rule. | `docs/behaviour-contract.md:859`; https://github.com/Qwarkster/agents/pull/1596 |
| 2026-12-24 to 2026-12-27 | Panel PR bodies repeat the "under the 3000-line split-asset limit" constraint; `frontend` memory records near-cap instructions and PR #1679 compacts `panel-dock.js` to 2,998 lines to stay under it. | PRs #1619, #1627, #1629, #1645, #1679, #1689, #1714 (bodies); `agents/frontend/memory/facts.md:93,109,110,139,142,146`; `agents/frontend/memory/journal/2026-12-27.md:34` |

### 3.2 What web saw

The "3000" mentions live in PR **bodies** (not review comments, and not prompts or
reviewer criteria). Searched with `gh api -X GET search/issues` for `3000`, `3,000`,
`3000-line`, `under 3,000` in PR bodies and comments: the matches are #1583, #1619,
#1627, #1629, #1645, #1679, #1689, #1714. Examples:

- #1679 body: "keeps `panel-dock.js` at 2998 lines (under the 3000-line split-asset limit)".
- #1714 body: "Split assets remain under 3000 lines (`panel-core.js` 2998, `panel-views.js` 2999)."
- #1629 body: "`panel-core.js` 2347 lines, `panel-views.js` 2907 lines (both < 3000 split-asset limit)."
- #1627 body: new `panel-send-project.js` chunk "(under the 3000-line limit)".
- #1619 body: "all split assets remain under 3,000 lines"; #1645 body: "every split asset stays under 3000 lines"; #1689 body: "every split asset is under 3000 lines".

### 3.3 Where the cap did and did not spread

- **In the test tree**: `system/tests/test_panel_split.py` is the only test asserting a
  source line cap. It runs in the full-suite discovery (and therefore the public mirror
  suite, `system/config/public-overlay/system/tests/run_public_suite.py:1-25`, which
  has no exclusion list). `TEST_MAP` (`system/agentsctl/cli.py:5324-5370`) has no
  `static/` entry, so `./agentsctl pr tests <n>` for a panel PR falls back to the full
  suite (`cli.py:6047`), which includes this test.
- **Not in the work-loop prompts**: no "3000" or "3,000" in `system/agentsctl/prompts.py`
  or any `agents/*/AGENTS.md`.
- **Not in reviewer criteria**: `agents/reviewer/AGENTS.md:1-88` has no line/size cap
  (only scope check at `:16` and "if the PR is too large to review responsibly, request
  a split" at `:62`).
- **Not in role or workflow policy**: `org/ROLES.md` and `org/WORKFLOWS.md` do not
  mention 3,000 lines.
- **Not in config**: `system/config/org.json` has no 3,000-line key.
- **Yes in the behaviour contract as a trace**: `docs/behaviour-contract.md:859` only.
- **Yes in `frontend` working memory**: facts lines 93, 109, 110, 139, 142, 146 and
  journal entries carry the cap as an implementation constraint.
- **Planned splits**: `docs/rewrite-module-map.md:39-44` states "each under 3,000" for
  the six Track 3/4 rebuild targets. Those are plans, not test-enforced; current v2
  rebuild modules are far below it (`prompt_builder_v2.py` 338 lines,
  `runner_stages_v2.py` 380, `metrics_v2.py` 849).

### 3.4 Observed effect at HEAD `9339b46`

```
2998 system/agentsctl/static/panel/panel-core.js
2998 system/agentsctl/static/panel/panel-dock.js
2108 system/agentsctl/static/panel/panel-history.js
2938 system/agentsctl/static/panel/panel-notes-mobile.js
1818 system/agentsctl/static/panel/panel-queue.js
1599 system/agentsctl/static/panel/panel-send-project.js
2999 system/agentsctl/static/panel/panel-views.js
2604 system/agentsctl/static/panel/panel.css
 577 system/agentsctl/static/panel/index.html
20635 system/agentsctl/static/index.html   (legacy shell, uncapped)
```

Four of the seven JS assets sit within 62 lines of the 3,000 ceiling. The split did not
reduce total code (20,639 lines in `static/panel` vs 20,635 in the legacy shell); it
only distributed it, and the distribution is now pinned at the ceiling.

## 4. Inventory of limits enforced during the work loop

Classification: (A) mechanical, contract, safety, or cost constraints that must stay
enforced at work time; (B) code-hygiene/style targets that can be advisory and trigger
a later refactor task; (C) adjacent structural guards that lock text or shape.

### 4.1 (A) Keep enforced at work time

| Limit | Where stated | Enforced by | When | Cost / failure mode | Proposal |
|---|---|---|---|---|---|
| Tool guard rules: deny force-push, git commit/checkout/switch in org root, merge non-lead, self-review, outbound secrets, `copilot.env` write, create-on-existing-path, non-numeric kill PID, bash read, send operator, guard approve; one deny or one one-shot approval | `system/config/org.json:74-99`; `docs/behaviour-contract.md:200-285`; `system/agentsctl/guard_rules.py`, `system/hooks/guard-tool.py` | `guard-tool` PreToolUse hook | edit/tool time | a denial costs one tool call; each rule encodes an incident | Keep |
| Read/context caps: `read_cap_bytes` 4,000; per-tool 20,000 B; per-turn 8,000 B; per-verb 4,000 B; per-path 16,000 B; compact after 10 turns; handoff 1,200 B | `org.json:108-122`; `system/agentsctl/context_budget.py:98-137,1723-1734`; contract sec 14 (`docs/behaviour-contract.md:891-980`) | `context_budget.py` and guard read cap | tool-result time | truncation forces follow-up reads; the active Track 3 expansion profile trial raises them (engages only via `AGENTS_EXPANSION_PROFILE`) | Keep; tune via expansion profile, not refactor trigger |
| Prompt injection caps: memory 4,000 B / index 600 B / 60 items / 2 full values; `journal_limit` 3; preflight 1,200 B; project notes 2,000 B; repo map 1,500 B; skills index 2,000 B; skill body 4,000 B warn-only; human answers 1,800/600/3 | `system/agentsctl/prompts.py:139-147,274-293,2071-2076`; `org.json:974-990`; shared fact `policy.memory-prompt-caps-frozen` | prompt assembly | prompt time | token cost per run; frozen by decision (raise only after re-measuring) | Keep |
| Handoff caps: `summary` 1,200 chars; `next_actions[].body` 4,000 chars; `questions` uncapped; overflow spilled to an artifact and named in a marker | `system/agentsctl/handoff_caps.py:16-17`; SI-044 (`org/SELF-IMPROVEMENT.md:273`); `prompts.py:3073-3140` | supervisor enqueue | result settle | content is preserved through the spill path, not lost | Keep |
| Run budgets: `turn_budget` 120; per-agent `max_credits`/`timeout`; delegation budget 5B tokens/7d and 50M child cap; chain guard depth 6; result-verify advisory | `org.json:100-107,1033-1055`; `system/agentsctl/delegation_budget.py:1-31`; contract sec 14 (`docs/behaviour-contract.md:891-980`) | runner `stop_policy`, enqueue, chain guard | prompt and run | over-scope tasks can be rejected at enqueue; cost control | Keep |
| Result contract: schema, D1/D3 durable artifact citation, `verify` for repo `done`, warn-only artifact lint | `system/agentsctl/result_guard.py:41,328`; `prompts.py:3073-3140` | runner settle / deviation guard | result settle | process shape; D3 catches url-less artifacts | Keep |
| PR readiness gate: local test evidence (test command + result line), draft, mergeable, `CHANGES_REQUESTED`; `require_ci=false`, Actions banned | `system/agentsctl/cli.py:5955-6020`; contract sec 10 (`docs/behaviour-contract.md:715-749`); `org/WORKFLOWS.md:251-300` | `agentsctl pr status` / `pm` merge | PR review and merge | docs-only PRs still need an evidence line (`pm` appends; memory `pm.docs-pr.evidence-2026-12-15`); no CI | Keep |
| Review trigger, one verdict per head sha, work hygiene (amend, bundle org-doc edits, close duplicates, guard change cites defect, merge scope), deviation reopen cap 3, worktree cleanup | `org/ROLES.md:42-72`; `org/WORKFLOWS.md:1336-1405,1492`; `org.json:104-107`; decisions `review-targeting-2026-12-08`, `merge-cap-and-review-retired-2026-12-05` | `inbox.enqueue` (`review_trigger`), `pm` triage, `reviewer`, deviation guard | dispatch, PR review, run end | low; trims churn; human retired the heavier merge cap and mandatory review on 2026-12-05 | Keep |

### 4.2 (B) Hygiene/style targets

| Limit | Where stated | Enforced by | When | Cost / failure mode | Proposal |
|---|---|---|---|---|---|
| Split panel assets strictly under 3,000 lines | `system/tests/test_panel_split.py:33,50-55`; trace `docs/behaviour-contract.md:859`; plan `docs/rewrite-module-map.md:39-44`; task `agents/main/memory/journal/2026-12-23.md:691` | `test_panel_split` (test suite; full-suite fallback for panel PRs) | test run / merge readiness | drives compaction and code re-routing in feature PRs; 4 of 7 JS assets at 2,938-2,999 lines | Move to refactor trigger (section 5) |
| Module-map planned splits "each under 3,000" | `docs/rewrite-module-map.md:14,32-44` (PR #1569) | none (plan for Track 3/4 rebuilds) | design time | none yet; v2 modules 338-849 lines | Advise: restore the audit's wording ("split; over 3,000 needs a stated reason"), no hard test |
| Shared skill lint: body max 60 lines; max 6 frontmatter keys; ASCII only; required keys; catalog sync | `system/agentsctl/skills.py:25-26,227-234,264-268`; `org/SKILLS.md:89-95`; tests `system/tests/test_skills_catalog.py:100,158-176` | `agentsctl skills lint` (manual command, `cli.py:11707`) and test suite | on edit/PR of skill files | small; skill bodies are prompt-injected, so 60 lines bounds on-demand load; SI-214 (raise the 6-key cap) was dropped 2026-12-22 | Keep as lint; static content, not context-loaded implementation work; no raise proposed |
| Sprint section max 4,096 bytes | `system/tests/test_sprint_doc.py:29,57-59` | test suite | test run | tiny; one section of `org/WORKFLOWS.md` | Keep (low impact; could be advisory) |
| Reviewer "PR too large to review responsibly -> request a split" | `agents/reviewer/AGENTS.md:62` | reviewer judgment | PR review | no numeric cap; reviewer discretion | Keep advisory |
| `doc-page-structure` skill: "Under ~120 lines; split" | `shared/skills/design/doc-page-structure/SKILL.md:25` | skill guidance only | doc authoring | none | Keep advisory |
| Outbox subject 78 chars + tag; result artifact lint; post-edit lint hook (unset in org.json) | `system/agentsctl/outbox.py:46-62`; `result_guard.py:328`; `hooks.py:476-502` | advisory / warn-only / opt-in | send, result, edit | non-blocking | Keep advisory |
| Docs ASCII/frontmatter check by `pm` for docs-only PRs | memory `pm.docs-pr.evidence-2026-12-15`; memory `pm.module-map-pr1569-merged-2026-12-23` | `pm` at merge | PR merge | cheap manual check; not a repo gate for general docs | Keep as documented convention |

### 4.3 (C) Adjacent structural guards (keep)

- Scout digest <= 100 lines / 1,200 bytes (`org/ROLES.md:178`, `org/WORKFLOWS.md:965`,
  `system/tests/test_scout_profile.py:36-37`): output-shape contract for low-context
  runs.
- Role output-contract paragraph pinned across all 12 role `AGENTS.md` files
  (`system/tests/test_role_output_contract.py`): text consistency.
- Memory prompt segment cap asserted in tests (`system/tests/test_prompt_memory_budget.py:24-25,88-94`):
  pins the mechanical cap from 4.1.

## 5. Recommendation for the 3,000-line cap

**Recommendation: make the panel 3,000-line rule an advisory refactor trigger; keep
the mechanically required reassembly, boot, and router guards. Restore the audit's
original exception in the module map. No prompt or reviewer change is needed.**

### 5.1 What exactly changes (if web approves)

1. **`system/tests/test_panel_split.py` (owner `frontend`; PR to `pm`)**:
   - Remove `LIMIT = 3000` (`:33`) and `test_every_split_asset_is_under_3000_lines`
     (`:50-55`). Replace with a non-failing advisory, for example a
     `test_split_asset_sizes_are_reported` that prints each asset's line count and a
     `WARN: <name> over 3000 lines` line but always passes. Update the module docstring
     (`:1-10`).
   - Keep unchanged: `test_split_assets_reassemble_the_legacy_panel_exactly` (`:63-79`),
     boot-as-classic-scripts, router default-off/whitelist, shell build-stamp tests,
     and the legacy-present test until Track 4 D2 retires `static/index.html`.
2. **Refactor trigger (owner `frontend`, with `main`/`ops` for the schedule if needed)**:
   - Threshold stays 3,000 lines per split panel asset.
   - The first crossing opens one low-priority refactor task to `frontend` ("refactor
     phase: split `<asset>` over 3,000 lines"), scope limited to splitting along the
     existing view boundaries plus byte-exact reassembly and tests. One open refactor
     task at a time; no action on feature PRs; no new role (`frontend` already owns
     `static/panel/*`; a general refactor lane is not justified).
   - Because `rewrite.freeze` is active (`active=true`, `mode=rewrite-slices`,
     `resume=Track 4`; human decision `rewrite.option-c-scope-and-freeze-2026-12-22`),
     do not add a row to the rewrite backlog now. Two implementation options:
     (a) a small zero-LLM check (existing schedule or a weekly schedule) that queues
     the task when a file crosses 3,000; recommended because it does not depend on
     someone noticing a warning; or (b) the test warning plus `frontend` noting it in
     the PR body and `main` opening the task at Track 4 resume; cheaper, but an asset
     can drift past 3,000 until someone acts.
3. **Docs (no prompts or reviewer criteria change)**:
   - `docs/behaviour-contract.md:859` (owner `ops`; contract trace): change "assets
     under 3,000 lines" to "asset sizes are advisory; crossing 3,000 lines opens a
     refactor task", or defer to the Track 4 retirement PR that rewrites section 13.
   - `docs/rewrite-module-map.md:14,32-44` (owner `resources`): change the planned
     splits from "each under 3,000" to "split along boundaries; a module over 3,000
     lines states a reason or schedules a refactor", restoring the audit's original
     wording.
   - `agents/frontend/memory/facts.md:109,110,139,142,146` and journal notes (owner
     `frontend`): replace "must stay under 3000" with "when an asset crosses 3,000
     lines, open/expect one refactor slice; do not compact or re-route code to stay
     under".
   - `frontend` PR body habit ("remains under 3000 lines"): stop reporting as a
     constraint.
4. **Settlement**: record the accepted decision in shared memory as `decision.*` with
   web's message id so later runs cite it; `pm` merges under the existing `agents`
   policy (no new gate). `ops` edits the contract trace; `resources` edits the module
   map and the memory decision; `frontend` edits the test, panel assets when a
   refactor task runs, and its facts.

### 5.2 What does not change

- The byte-exact legacy reassembly requirement (`static/panel/*` mirrors
  `static/index.html`, enforced by `test_panel_split:63-79`) stays: it is a real
  compatibility contract while both router branches exist (shared fact
  `panel-split-legacy-sync-2026-12-25`), not a hygiene preference.
- The Track 4 router flag, shadow job, soak/retirement gates, and `test_static_index`
  suite are unchanged.
- No prompt, role, reviewer, or merge-policy edit. Local test evidence remains the
  merge gate per the human decision of 2026-12-05.

### 5.3 Trade-offs

- **Gain**: feature PRs stop spending turns compacting code or choosing a worse file to
  stay under 3,000; `frontend` context stays on the user-facing task, and the split
  work happens in a scoped refactor task with fresh context (web's stated preference).
- **Cost/risk**: panel files may exceed 3,000 until the refactor task runs; with only a
  test warning, drift can be large before anyone acts (mitigate with option (a)). The
  number 3,000 itself has no measured basis in the audit; raising it or keeping it
  advisory has the same practical effect. No user-visible behaviour changes.
- **If web prefers to keep a hard guard**: the cheapest middle ground is to keep the
  test but allow a stated-reason waiver (for example a `# line-cap-waiver: reason`
  comment or a waiver list in the test), matching the audit's original wording. That
  still requires the author to touch the check during feature work, so the refactor
  trigger is the cleaner fit for web's preference.

## 6. Settled decisions checked (nothing reopened)

Searched `./agentsctl memory search` for `3000`, `line limit`, `file size`, `split`,
`review criteria`, `prompt cap`, `merge cap`, `skill line cap`:

- **No `decision.*` covers the 3,000-line rule.** The rule is a Track 4 test, not a
  human decision, so recommending a change does not reopen anything.
- `decision.merge-cap-and-review-retired-2026-12-05`: human retired the merge cap and
  mandatory review; local test evidence in the PR body is the gate. This proposal adds
  no review and no merge cap; the evidence gate stays.
- `decision.review-targeting-2026-12-08` (interim option A): untouched.
- `policy.memory-prompt-caps-frozen` (R8): memory caps stay explicit and are not raised
  here.
- `rewrite.option-c-scope-and-freeze-2026-12-22` / `rewrite.freeze`: untouched; the
  trigger respects the active rewrite freeze.
- `pm.docs-pr.evidence-2026-12-15`: docs-only PRs still need local test evidence; the
  PR for this report carries it.
- `skills.lint-link-2026-12-15`: skill lint is unchanged; the 60-line body and 6-key
  caps stay (SI-214 raising the key cap was dropped 2026-12-22).

## 7. Evidence index

- Origin: `agents/main/notes/rewrite-audit/out/agents-system-rewrite-audit-2026-12-21.md:212`;
  `agents/main/notes/rewrite-audit/build_spec.py:200`.
- Module map: `docs/rewrite-module-map.md:14,32-44`; PR #1569
  https://github.com/Qwarkster/agents/pull/1569 (squash `426018b`).
- Dispatch: `agents/main/memory/journal/2026-12-23.md:691,698`.
- Hard test: `system/tests/test_panel_split.py:33,50-55,63-79`; PR #1583
  https://github.com/Qwarkster/agents/pull/1583 (squash `2f4fa08`).
- Contract trace: `docs/behaviour-contract.md:859`; PR #1596
  https://github.com/Qwarkster/agents/pull/1596 (squash `3591e7d`).
- Effect: PRs #1619, #1627, #1629, #1645, #1679, #1689, #1714 (bodies);
  `agents/frontend/memory/facts.md:93,109,110,139,142,146`;
  `agents/frontend/memory/journal/2026-12-27.md:34`.
- Other limits: `system/config/org.json:74-122,974-990,1033-1055`;
  `system/agentsctl/prompts.py:139-147,274-293,2071-2076,3073-3140`;
  `system/agentsctl/context_budget.py:98-137,1723-1734`;
  `system/agentsctl/handoff_caps.py:16-17`;
  `system/agentsctl/skills.py:25-26,227-234,264-268`; `org/SKILLS.md:89-95`;
  `system/agentsctl/cli.py:5324,5955-6020`; `system/agentsctl/outbox.py:46-62`;
  `system/agentsctl/result_guard.py:41,328`; `agents/reviewer/AGENTS.md:16,62`;
  `org/ROLES.md:42-72,178`; `org/WORKFLOWS.md:251-300,965,1018-1058,1336-1405,1492`;
  `docs/behaviour-contract.md:200-285,715-749,778-812,815-890,891-980`;
  `system/tests/test_prompt_memory_budget.py:24-25,88-94`;
  `system/tests/test_skills_catalog.py:100,158-176`;
  `system/tests/test_sprint_doc.py:29,57-59`;
  `system/tests/test_scout_profile.py:36-37`.
- Repo facts: `system/agentsctl/static/index.html` 20,635 lines; `static/panel/*` line
  counts at `9339b46` (section 3.4).

## 8. Limits and follow-ups

- Token cost of the re-routing/compaction is not directly measured; there is no
  telemetry keyed to line-cap work. The evidence is qualitative and behavioral (PR
  bodies, `frontend` facts, `panel-dock.js` compaction to 2,998 lines).
- This audit is read-only. If web approves the recommendation, the work is one small
  `frontend` PR (test change), one `resources` docs update (module map) and shared
  memory decision, one `ops` line update in the contract trace, and a trigger
  (option (a) or (b) in section 5.1).
- If web prefers a different threshold or a stated-reason waiver instead, the same
  files apply with the threshold/waiver substituted.
