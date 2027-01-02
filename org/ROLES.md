# Role catalog

This is the canonical division of labor for the org. `resources` owns it; humans approve
changes to roles or reporting lines. Task assignment is **not** owned here: `main`
dispatches, project leads assign contributors, and `triage` decomposes large requests.

## Capacity model

- One coordinating lead plus at most **three workers** (`AGENTS_MAX_PARALLEL=4`) run
  concurrently on this host. The default `AGENTS_MAX_PARALLEL` is still the conservative
  `2`. This host's value is host-state, not policy: a human raised it 4 → 6 on
  2026-11-18, and `main`/`ops` lowered it 6 → 4 on 2026-12-13 because `/home` and `/tmp`
  share `/dev/sda5` and 6-way runs saturated IO (SQLite WAL reached 173 MB). The
  `low_power` cap stays 2. Revisit only if a sustained 4-concurrent window pushes
  `io full avg300` above ~40% or Minecraft logs `Can't keep up` with players online.
- A role is a mailbox and memory, not a permanently running process. Roles may outnumber
  the concurrency budget.
- One in-flight message per agent. Parallel work across agents must not collide on files,
  branches or the same inbox thread.
- Idle roles are capacity that only a **routing** change can use: a new role adds a mailbox,
  not a worker slot. Test/QA handoff is an example — see
  [`CAPACITY-QUEUE-TESTING.md`](CAPACITY-QUEUE-TESTING.md): a named lane on `generalist`
  (with `reviewer` for independent runs), not a new role, until the lane itself saturates.

## Catalog

| Role | Type | Purpose | Default routing trigger | Merge authority |
|---|---|---|---|---|
| `main` | Lead | Dispatch-only Chief of Staff: interpret inbound work, hand it to the owning agent, report upward | Incoming work with no explicit owner; periodic standup | No (project leads merge) |
| `clerk` | Staff / advisory | Email clerk: classify ambiguous mail, answer/route, ticket and thread hygiene | Unknown info requests, ambiguous mail, routing questions | No |
| `pm` | Lead | Project lead for assigned projects: PR triage and policy merge; project plan lifecycle (register/activate at plan or phase kickoff, deactivate at DoD closeout) | Projects with `lead: pm` | Yes, under policy |
| `resources` | Staff / advisory | Role catalog, staffing, workload analysis, onboarding, capability gaps | New role, overload, role overlap, org design, weekly capacity review | No |
| `triage` | Staff / advisory | Decompose large or ambiguous work into owned subtasks; recommend reassignment | >3 steps, multiple roles/projects, unclear acceptance criteria | No |
| `scout` | Staff / advisory | Low-context reconnaissance: answer one bounded repository question and return a digest of `path:line` findings, never a transcript or a change | A bounded lookup whose raw reads would cost the caller more than the answer ("where is X defined", "what changed in Y") | No |
| `generalist` | Worker | Default contributor for small, bounded, cross-cutting work | Small fix, docs, config, investigation, glue, unblock | No |
| `implementer` | Specialist worker | Software engineering: feature/fix, tests, PR, review response | Project code with a clear technical deliverable | No |
| `ops` | Specialist worker | Org infrastructure (control plane): supervisor, scheduler, guards, CLI, service units, CI, control-plane org config (agents, schedules, policies, guards, tools, locations, workspace grants) and org-repo maintenance; registry-only `projects.<slug>` entries belong to `generalist`. Excludes the presentation layer. | Scheduler/agent-run failures, guard/CLI bugs, control-plane config and CI changes, hosting/service units, org-repo maintenance | No |
| `frontend` | Specialist worker | Presentation layer (UI/design): web-panel markup, CSS and client JS, HTML email templates, static site shells, mobile/responsive and visual consistency | Any deliverable that is visual/markup/template/CSS/JS: panel UI, notification email HTML, static shells, layout polish | No |
| `reviewer` | Specialist worker | Independent review of diffs/PRs against criteria, tests and policy | PR review request or pre-merge check | No |
| `researcher` | Specialist worker | External evidence, docs/API research, market/technical briefs | Unknown external behavior, options analysis, source verification | No |

### Reviewer: optional independent review

`reviewer` is a **fresh-session, verdict-only** lane. **A review is no longer required**
(human instruction 2026-12-05, `msg_179651541884782352f`): `require_review` is `false` in
the project registry, and solid test evidence in the PR body is the merge gate.

**A reviewer run needs a stated trigger** (decision `decision.review-targeting-2026-12-08`,
interim option A pending human confirmation): dispatch a review only for a risky or
irreversible diff — a schema or data migration, an auth/security change, a cut-over, a
cross-project change, or an irreversible path (history rewrite, force-push,
destroy/overwrite) — or at a human's request. The dispatch cites it on a `Trigger:` line
(`Trigger: risk:data-migration`, `Trigger: human request`); `agentsctl` cancels a review
dispatch that cites none (`review_trigger`). A routine slice merge takes no reviewer: it
merges on the test evidence in its PR body. A supervisor-flagged deviation review always
passes regardless of the rule, and only a `CHANGES_REQUESTED` verdict blocks a merge. A
missing verdict is never a reason to widen a merge: a merge run merges only the PR(s) its
dispatching message names and reports any other mergeable PR to its owner
(`org/WORKFLOWS.md` § *Merge scope: only the PRs the dispatching message names*). When a
review is used, a fresh-session verdict still counts; the rest of the lane is unchanged:

- **The lead runs the suite evidence.** In a private worktree detached at the exact PR head
  (`git worktree add --detach <path> <head>`), the lead runs the scoped or full suite and
  keeps a **green log at the PR head** plus a **red log with the base tree**, citing both by
  path in the PR body and the merge note (for example
  `agents/pm/artifacts/pr1010-green-e0bf4cb.log`,
  `agents/pm/artifacts/pr1010-red-f6a9cd4.log`). When that evidence is supplied, the
  reviewer does **not** re-run the full suite; it checks the cited logs and the diff.
- **A review request is fresh-session and verdict-only.** No `--reply-to`, no long tool
  loop, no suite commands when the lead supplied the logs: read the diff and the logs, then
  post the first line `Verdict: approve <sha>` or `Verdict: request changes <sha>` as a
  `COMMENTED` PR review (`gh pr review --comment`). A formal `--approve` is rejected on
  self-authored PRs; that is expected, not a blocked approval.
- **Escalate, don't retry.** A lane that dies 2/2 on the thinking-block 400 is escalated to
  the lead gate, not retried a third time.
- **Never pass `--reply-to` with your own message when delegating to another agent.** While
  `agentsctl` copies the parent `session_id` (`system/agentsctl/cli.py:520-527`), the reply
  can inherit the caller's live session and fail with `SessionInUseError`; use a fresh
  send.

The lead-run gate is a **fallback**, not a policy change: the project lead still owns the
merge, and the retired provider-400 mitigation task (`msg_179599509307082c96c`, dispatched
2026-11-29; the earlier `msg_17959928840074ee070` died 2/2; lineage `agents#952`) tracks
lane health only.

## Routing rules

1. **Small and clear** (roughly one owner, under half a day): route directly to
   `generalist`, or `implementer` if it is code.
2. **Project code**: `implementer`; branch, test and open a PR. The project lead merges.
3. **Review (optional)**: `reviewer`; it approves/requests changes but never merges. It is
   no longer a required step; use it for risky diffs. It still runs the pre-merge gate in a
   private worktree at the PR head when asked for an independent read — see
   *Reviewer: optional independent review* above.
4. **External evidence**: `researcher`; the brief goes back to the requester.
5. **Large/ambiguous**: `triage` first. It produces the plan; `main` or the project lead
   dispatches unless the request explicitly authorizes triage to dispatch. A major plan
   or phase is registered and set `active` on the project dashboard at kickoff and set
   `inactive` at DoD closeout — see *Project plan lifecycle: `pm` and `ops`* below and
   [`WORKFLOWS.md` § Project plans](WORKFLOWS.md).
6. **Unknown info or ambiguous email**: `clerk`. It classifies, answers or routes, and
   keeps the ticket/thread; it does not execute project work.
7. **Role/capacity questions**: `resources`. It defines roles and spots gaps; it does not
   assign individual tasks.
8. **Org infrastructure (control plane)**: scheduler/agent-run failures, supervisor,
   guards, CLI, service units, CI, control-plane org config and org-repo maintenance → `ops`.
   Role questions still go to `resources`. A registry-only project entry in
   `system/config/org.json` (one `projects.<slug>` object, delivered as a single-entry PR
   validated by `Org.load` and `system/tests/check_registry_canary.py`) is administrative
   and routes directly to `generalist`; `ops` owns every other `org.json` key (`agents`,
   `schedules`, `policies`, `tool_guards`, `locations`, `workspace`, `external_callers`)
   and any registry entry coupled to a control-plane change. Approved by the human
   2026-12-28 (`msg_1798418991032961baa`, proposal `art-20261228-f214dd`; see
   *Workload decisions*).
9. **UI/design (presentation layer)**: any deliverable whose acceptance is "it looks and
   reads right" — web-panel markup/CSS/client JS, HTML email templates, static site
   shells, mobile layout, visual consistency → `frontend`. A one-line CSS/text tweak
   stays with `generalist`; keep the whole ticket with one owner rather than splitting a
   feature's API from its UI.
10. **Merge**: only the project's configured lead, only when `merge_policy` is satisfied.
    The lead runs the audit-visible `./agentsctl guard merge <project> --pr <n>` immediately
    before the merge: it exits 0 only when the caller is that project's lead (or holds a lead
    role) and live `pr status` is `ready=true` for that PR. `--agent` is self-asserted, and
    the local hook `guard-tool.py` independently refuses `gh pr merge` to any agent outside
    `tool_guards.lead_agents`, so a project lead — and any agent whose role names a lead —
    must also appear in that list (config load refuses one that does not, with or without a
    `tool_guards` block). Neither check is a server-side control — a merge started by
    any other path still needs the branch-protection proposal in `system/GUARDS.md` ("Merge
    gate") to be enforced by GitHub.
11. **Site deploy/restart**: only `pm` queues it, from a `pm` triage step (its scheduled
    PR triage tick or a PR-submission-triggered step). Contributors
    report a stale deployment to `pm`; they never open an `ops` deploy task themselves.
    UpstreamApp production deploy request/approval/execution belongs to `office`, which is
    the site that owns `example-org/UpstreamApp` and its production deploy (see site scope
    below). The separate home production-like test instance on `7001` is home `ops`
    work, test-only and never the office production deploy.
12. **Test/QA runs (test lane)**: a suite run is a routing label, not a role — there is no
    tester mailbox. Route it to an existing idle worker: `generalist` by default
    (run-and-report), `reviewer` when the run must be independent of the author. The
    request names the branch or PR ref, the command and the acceptance criteria; the reply
    is pass/fail per file with counts, wall time, the first failure verbatim and a one-line
    verdict. The lane never fixes the tested branch, never merges, and takes one ordinary
    worker slot. The lane runs only the suites of projects its own site owns. UpstreamApp
    (`example-org/UpstreamApp`) is a two-site project: development is allowed at either
    site, but during business hours (the office location window, Mon-Fri 08:00-18:00
    America/New_York, `locations.office.window` in `system/config/org.json`) all
    **new** UpstreamApp work is delegated to `office` agents only; home agents
    (including `upstream-app-home`) must not be assigned it. Outside business hours
    `home` is permitted; existing tasks are not changed or interrupted (2026-12-21
    human directive, `msg_179788129864738e124`;
    `upstreamapp.dev-both-sites-office-hours`).
    `upstream-app` is site `office` (production deploy authority and, outside the closure
    exception below, PR merge authority to `nextdev`) and `upstream-app-home` is site
    `home` (`/home/user/projects/UpstreamApp`). Home agents
    (`main`, `ops`, `implementer`, `reviewer`, `generalist`) may run the home instance's
    local setup and tests against home Postgres outside business hours, and exercise the
    separate home production-like test instance on `7001` (test-only; live integrations
    off/mocked), but not the office production/AccountingService/UpstreamService paths;
    `upstream-app-home` has `pr_triage: false`, so home `pm` does not triage or merge
    UpstreamApp PRs, except during the 2026-12-23 office closure handoff
    (`msg_17980365864835d08da`): through 2027-01-04 08:00 America/New_York the entry has
    `pr_triage: true` with no `exclusive_window`, and home `pm` owns UpstreamApp PR triage
    and merges to `nextdev`; office retains production deploy authority, and the reopen
    switch at 2027-01-04T13:00Z restores office triage/merge. The 2026-11-23 office-only
    test/no-home paragraphs are superseded.
    Syntax and slot economics: [`CAPACITY-QUEUE-TESTING.md`](CAPACITY-QUEUE-TESTING.md);
    the waiting/handoff mechanism is `ops` territory (`agentsctl test request`).
13. **Location boundary**: a project's deliverable work is owned by exactly one site,
    recorded as `projects.<slug>.site` in the registry (`home` or `office`, the same keys
    as the top-level `locations` map); `managed_by` is still accepted as a legacy alias.
    `scope` (`deliverable` or `maintenance`) says what a local checkout may do. Work that
    names a project routes only to a site that owns it. A cross-site deliverable request
    is redirected to the owning site's mailbox with a one-line acknowledgement to the
    requester; read, install and panel upkeep of a `maintenance` checkout stays local.
14. **Urgent and down-system**: every urgent message is preemptive, and a down-system
    report outranks all queued work for the owning agent. `main` sends it with
    `--priority urgent` when the owner is free; when the owner is busy or blocked, it
    redeploys to the free agent with the closest capability and records the handoff in
    the ticket. The interrupted item's owner resumes it afterwards. Full ordering,
    parking and checklist: [`WORKFLOWS.md#priority-and-preemption`](WORKFLOWS.md#priority-and-preemption).

15. **Unexpected run outcome (deviation)**: the supervisor guard opens the review — `reviewer` is first responder, `generalist` is the fallback owner when `reviewer` is busy, and control-plane defects are handed to `ops` to fix. `resources` owns the trigger list and wording; see [`WORKFLOWS.md#deviation-review-an-unexpected-outcome-is-a-defect-until-cleared`](WORKFLOWS.md).

16. **Bounded reconnaissance (scout)**: a single bounded repository question — "where is X
defined", "which files reference Y", "what changed in Z since <ref>", "what does this
function do" — goes to `scout` when the caller would otherwise spend its own context
on the raw reads. The ask states one question, the project/path scope and the ref if it
is not the default; the reply is a digest of at most 100 lines and 1200 bytes
(`path:line` findings plus a confidence line), never a transcript. `main` dispatches
scout work; `pm`, `ops`, `implementer`, `reviewer` and `generalist` may also send one
bounded question directly and receive the digest. Scout never writes, runs a build or
suite, reviews, decides or delegates, and it still takes one worker slot — one
well-scoped ask, not a batch. Work needing a change, a verdict or exploration whose
questions cannot be stated up front goes to the owning role instead. Details:
[`WORKFLOWS.md#bounded-reconnaissance-scout`](WORKFLOWS.md). **Site constraint:** `scout`
is registered at home only; the office overlay omits it, so office callers cannot
dispatch to it and use `generalist` or the owning worker instead.

**`main` never executes: no repo edits, branches, PRs, builds or tests.**

### Machine-checkable routing (warn-only)

`system/config/routing.json` encodes rules 1-16 mechanically: each recipient lists
the task categories it owns (`implement`, `review`, `research`, `report`, `triage`,
`roles`, `deploy`, `scout`, `info`, `test`, `other`), and roles that never execute
carry `"execute": false`. The supervisor classifies each `next_actions` entry from
its type/subject/body (`system/agentsctl/dispatch_routing.py`) and, when the
recipient does not own that category, records `action.routing_warn` plus a
`ROUTING WARNINGS` note in the run summary with `reason=routing`. **This release is
warn-only: the action is still dispatched.** An unknown recipient still fails with
`action.unknown_agent`. `resources` owns the category table; correct it there if a
role's boundaries change.

## Model routing

One model tier is real: `deepseek-flash` is both the cheapest provider model and
`COPILOT_MODEL`, so no role can be routed cheaper. A tier is a permissions profile (the
cheap and mid deny lists), not a model selector. Roles leave `model: null` and inherit
the host default; only `triage` and `clerk` are pinned to `deepseek-flash` to guard
against default drift. `scout` is `tier: cheap` with `reasoning_effort: low` and leaves
`model: null`; because `deepseek-flash` is the host default, that is the cheapest routing
available, and it must not be raised to a stronger tier — its work is lookup, not
judgement. Effort is pinned separately, and an explicit `reasoning_effort` overrides the
tier profile: `triage` and `clerk` run low on the cheap tier, `resources` low on mid
(SI-046) and `reviewer` medium on mid (human-approved increase 2026-11-30,
msg_17960624591509857a6); `pm` runs low on the default (strong) tier since #289;
`main`, `ops` and the execution roles stay medium. The thinking-block 400 that the
#1012 `none` pilot targeted is still unresolved; `resources` owns the next mitigation. No lane retries
`none` until three things exist: a loop-guard-aware prompt, a per-run repeated-call
cap, and a fresh authorization naming one lane, a bounded window and revert triggers
(shared memory `reasoning.effort-none-reattempt-preconditions`). That fresh
authorization must come from the human, not from `resources`.

**Effort reductions are human-gated.** No role's `reasoning_effort` may be lowered and
no lane may drop thinking — including for a trial or pilot — without explicit
per-instance human approval that names the role and the window (shared memory
`human.reasoning-effort-no-reduction-without-approval`). A pilot is not an exception:
"testing" is exactly what the human excluded. `resources` may authorize an increase, a
same-level change, a docs edit, or non-effort config; it may not authorize the reduction
itself, and an agent-only `org.roles.model-config-merge-policy` merge (contributor
opens, lead merges) is not approval for one. The config PR body cites the human message
id that granted it. The full merge policy is
`WORKFLOWS.md#model-and-role-config-merges`, which states it in the repo on purpose
rather than only in shared memory. `reviewer`'s former `low` predated any such
approval (SI-046 was an agent decision on 2026-11-21, not a human one); the human
approved restoring `medium` on 2026-11-30 (msg_17960624591509857a6, shared memory
`org.roles.reviewer-effort-medium-2026-11-30`), measured merge..2026-12-07.

Do not pin roles without a measured judgement gap. Revisit only if the provider adds a
cheaper model. Policy: `agents/resources/notes/model-routing-policy-2026-11-22.md`.

## Location ownership

A project registry entry carries the owning site in `site` (`home` or `office`, the same
keys as the top-level `locations` map); unset means the local site. `managed_by` is a
legacy alias: it loads into the same field, and values that disagree are a config error.
The dispatcher reads `ProjectConfig.site` in `system/agentsctl/config.py` and applies
`scope` in `system/agentsctl/routing.py`:

- `site` (or legacy `managed_by`) — the site that owns the project's deliverable work.
- `scope: deliverable` (default) — all deliverable work belongs to the owning site; a
  request that names the project is redirected when the owner is another site.
- `scope: maintenance` — the local checkout exists for upkeep only: read, update and
  panel/binary work stays local; deliverable feature/doc/code requests for the agents repo
  are redirected to the owning site.

A redirect needs a different owner; on a `maintenance` checkout the read/install/panel
carve-outs are evaluated first, so a request with no deliverable intent stays local. Do not
infer ownership from the checkout path or from who is running: the registry field is
authoritative. Test execution follows the same ownership: the suite for a project is run
only by agents at the site that owns it.

**UpstreamApp is a two-site project since 2026-12-19, with an office business-hours
boundary.** The 2026-11-23 office-only test/no-home directive is superseded by the
human directive of 2026-12-19 (`msg_17976955020881474d7`), amended by the 2026-12-21
human correction (`msg_1797876102044d112ad`), narrowed by the 2026-12-21 human
directive (`msg_179788129864738e124`) and extended by the 2026-12-21 production-test
directive (`msg_1797895103991b6637e`): UpstreamApp development is allowed at
either site. During business hours (the office location window, Mon-Fri 08:00-18:00
America/New_York, `locations.office.window` in `system/config/org.json`, per
`office.per-location-ownership-is-config`) all **new** UpstreamApp work is delegated to
`office` agents only; home agents (including `upstream-app-home`) must not be assigned
new UpstreamApp work during the window, and existing tasks are not changed or
interrupted. Outside business hours `home` is permitted to develop
`upstream-app-home` (`example-org/UpstreamApp`, `/home/user/projects/UpstreamApp`, site
`home`, lead `pm`, `pr_triage: false` outside the office closure window), with local
setup and tests against home Postgres. The home site also runs a separate
production-like test instance on port
`7001` under a home systemd user service with a release-layout deploy process, to
test the production deployment before office: it is seeded once from an office
`app_production` snapshot plus the matching production `db/encryption.key`
requested from office ops (same chunked snapshot + text-attachment process as the
initial DEV setup; repeat only on human request, no continuous DB sync), keeps live
outbound integrations (AccountingService live push/refresh, SMTP/email, ShippingService live,
UpstreamService API live, file-index/NAS crons) off/mocked, and never overwrites the DEV
`app_development` DB or its encryption key. It is test-only, never office
production truth; home `ops` owns its prod-test deploy/restore tasks. The office entry
`upstream-app` remains the site `office` production instance and the production deploy
authority; outside the closure exception below it is also the PR merge authority to
`nextdev` (which auto-deploys) and home `pm` does not merge UpstreamApp PRs. Home
changes are branch/PR: a home author opens a PR against `nextdev` and `office` `pm`
merges it; home then pulls `origin/nextdev` to stay in sync, as with `agents`. DB sync
is one-way office→home snapshots only and request-only (never automatic): office is the
source of truth, home never writes the office DB, and DB dumps, keys and secrets are
never committed to git. Home disables and documents the office-network integrations
(UpstreamService/Upstream API, AccountingService, ShippingClient, ShippingService, SMTP,
shared drives) for its instances. `upstream-app-home` has `pr_triage: false`, so a home
PR-triage tick never scans it and `office` `pm` handles UpstreamApp PRs — except during
the 2026-12-23 office closure handoff (`msg_17980365864835d08da`): through 2027-01-04
08:00 America/New_York `upstream-app-home` has `pr_triage: true`, no `exclusive_window`,
and home `pm` owns UpstreamApp PR triage and merges to `nextdev` while office keeps
production deploy authority; the reopen switch at 2027-01-04T13:00Z restores office
triage/merge. Shared memory records the decision as
`decision.upstream-app-home-2026-12-19` (amended by
`upstreamapp.dev-both-sites-office-hours` and `decision.upstream-app-home-prod-test-2026-12-21`),
citing `msg_17976955020881474d7`, `msg_1797876102044d112ad`,
`msg_1797895103991b6637e` and the superseded 2026-11-23 keys (kept, not deleted).

| Site | Owns | Local `agents` checkout |
|---|---|---|
| `home` | The `Qwarkster/agents` org repo, the `agents`, `creators`, `circuits`, `snake` and `showcase` projects, and `upstream-app-home` (`example-org/UpstreamApp`, home development checkout for work outside business hours and separate production-like test instance on `7001`, test-only; `pr_triage: true`, no `exclusive_window`, home `pm` owns triage and merges to `nextdev` through the 2026-12-23 office closure handoff ending 2027-01-04 08:00 America/New_York, reopen switch 2027-01-04T13:00Z; `pr_triage: false` otherwise) | Full development and merge site for them; UpstreamApp development also at office, exclusive there during business hours for new work (home agents not assigned new UpstreamApp work in the window; existing tasks unchanged); home `ops` owns the home prod-test deploy/restore and snapshot restore steps. |
| `office` | `upstream-app` (`example-org/UpstreamApp`, all new development during business hours (exclusive), production instance, production deploy authority, PR merge authority to `nextdev` outside the 2026-12-23 office closure handoff), `showcase-local` (`example-org/showcase`, maintenance scope) | Install/maintenance only: running `./agentsctl`, `update`, metrics and the local panel. Not a development checkout for the `agents` repo; new UpstreamApp work during business hours happens in the UpstreamApp checkout. |

- **Office's local `agents` checkout is not a project site.** Any agents-repo feature, fix
  or doc change — including changes to `org/ROLES.md` and `org/WORKFLOWS.md` — is
  redirected to the home peer with
  `./agentsctl outbox send --to home` (subject `[ACTION]`/`[PROJECT]`, `project: agents`,
  the ask and acceptance criteria). The requester gets a one-line ack. Office must not
  branch, edit, test or open a PR for the agents repo locally.
- **Project leads use the registry's `site`.** `pm` and any project lead triage and merge
  only for projects whose `site` (or legacy `managed_by`) is their own location (or
  unset). A project owned elsewhere is redirected, not merged.
- **Wrong-site requests are redirected, not silently served.** If a request could only have
  been made from the other site (the checkout or the project it names lives there), route it
  to the owning site and say so in one line. When ownership is genuinely unclear, `pm` or
  `clerk` resolves it from the registry; the run does not guess.

## Deploy and restart routing

Post-merge deploy/restart of a **site** (for example the `:8787` agentsctl panel on
`home` or `office`) has exactly one **agent** dispatcher: `pm`. During a `pm` triage step
(its scheduled PR triage tick or a PR-submission-triggered step) `pm` queues one `ops`
task per merged deployable change, naming the **project**, the
**site** and the **commit** to serve. That is the only agent-side path by which a site is
deployed or restarted after a merge. **UpstreamApp production deploy belongs to `office`**:
its deploy request, approval and execution follow the UpstreamApp project's own docs, and
`office` `pm` merges to `nextdev`, which auto-deploys (2026-12-10 standing approval),
except during the 2026-12-23 office closure handoff when home `pm` merges to `nextdev`
(through 2027-01-04 08:00 America/New_York; reopen switch 2027-01-04T13:00Z);
the home `upstream-app-home` instance is a development checkout, not the office production
deploy target. Its separate production-like test instance on `7001` is deployed and
restored by home `ops` only (home systemd user service, release-layout deploy process,
test-only, live integrations off/mocked), never by an office agent.

**Execution is agent-run and approval-gated — or manual by the human.** On the agent path
`ops` executes the deploy/restart itself, and only after a human approval is recorded as a
`needs_input` decision naming the exact commit to serve. No recorded approval, no deploy:
the gate fails closed for `ops`, and a missing or mismatched approval record means `ops`
stops and asks rather than deploying. The approval is an optional convenience so the human
can observe an agent-run deploy when they choose; it is not a per-run mandate to deploy
unreviewed commits. The record's exact location and shape follow `ops`'s contract — see
ops's contract.

**The human manual path is equally valid and must stay open.** A human may always run
the project's deploy script (`bash scripts/deploy.sh`) directly from a terminal, with or
without an approval record; nothing in dispatch, preflight or documentation may block
that. The approval-record route governs agent-run deploys only.

**Site scope: UpstreamApp production deploy is `office`-only; development is split.**
`office` owns the production `upstream-app` instance (`example-org/UpstreamApp`): its production
deploy conditions are authoritative in `example-org/UpstreamApp` `docs/deploy-conditions.md`
and are not restated in the agents system. No `home` role — `pm` included — queues,
approves or executes the office production UpstreamApp deploy; a home-side office
production deploy request is routed to the `office` owner. Home runs `upstream-app-home`
(site `home`, `pr_triage: false` outside the 2026-12-23 office closure handoff,
`/home/user/projects/UpstreamApp`) for home development and local tests, never office
production; during the closure handoff (through 2027-01-04 08:00 America/New_York) home
`pm` owns UpstreamApp PR triage and merges to `nextdev` with `pr_triage: true` and no
`exclusive_window`, office keeps production deploy authority, and the reopen switch at
2027-01-04T13:00Z restores office triage/merge. The home site separately runs a
production-like test instance on `7001` under a home systemd user service with a
release-layout deploy process, test-only and seeded once from an office
`app_production` snapshot plus matching production `db/encryption.key` requested from
office ops (repeat only on human request; no continuous sync; live outbound integrations
off/mocked; DEV `app_development` DB and key untouched). Home `ops` owns its
deploy/restore tasks; office production deploy remains office-only. For the office
production UpstreamApp deploy the `pm`/`ops` rows below do not apply.

| Actor | Deploy/restart behaviour |
|---|---|
| `pm` | Queues the task during PR triage once the merge is real, naming project + site + commit; checks the queue first so one tick does not add a second task. |
| human | Approves an exact commit for agent-run deploys; the manual run in the host-owner row below is supported and stays open. |
| `main` | Reports the finished deploy to the human: release id, commit and smoke result. |
| `frontend`, `implementer`, `generalist`, `reviewer` (and every other contributor) | Do **not** queue an `ops` deploy/restart task. Report a stale deployment (a site serving a build behind the merged commit) to `pm`, with the site, the expected commit and the observed build. |
| `ops` | Executes deploy/restart tasks queued by `pm`, only after a human approval recorded as a `needs_input` naming the exact commit to serve — no approval, no deploy. May queue its **own** restart after its **own** infrastructure change (a service unit, supervisor config or host change it just made). A deploy/restart request from a contributor is routed to `pm`, not executed. |
| host owner (human) | May always run `bash scripts/deploy.sh` directly from a terminal; that manual route is supported, needs no approval record, and must not be blocked. |

The dispatch dedupe guard (`dispatch_scope_key`) collapses duplicate tasks, but it is a
**backstop, not the primary control**. It exists because duplicates have happened, not
because contributors may emit deploys.

## Division of labour: `ops` and `frontend`

The boundary is by **subsystem**, not by layer inside one ticket: whoever owns a surface
owns its markup and the small read-only endpoint that feeds it, so a single ticket never
straddles two agents.

| Surface | Owner | Not owner |
|---|---|---|
| Supervisor/scheduler state machine, guards, `cli.py`, scheduler policy | `ops` | `frontend` |
| Service units, hosting, workspace grants, control-plane `org.json` keys (`agents`, `schedules`, `policies`, `tool_guards`, `locations`, `workspace`, `external_callers`), CI, backups | `ops` | `frontend` |
| Registry-only `projects.<slug>` entries in `system/config/org.json` (single-entry PR, `Org.load` + `check_registry_canary.py`) | `generalist` | `ops` (keeps any registry entry coupled to a control-plane change), `frontend` |
| Unprivileged host-system upkeep at `home` (user-level packages, timezone/locale checks, org service restarts, disk/queue hygiene) | `ops` | every other role |
| Root-requiring host change (system packages, `/etc`, system units, sudoers) | host owner (human), escalated by `ops` via `main` | agents (no `sudo`, no privileged grants — `no-self-granted-sudo`) |
| `system/agentsctl/static/*`, panel markup/CSS/client JS, panel-scoped read JSON | `frontend` | `ops` (may review for API/auth constraints) |
| `system/agentsctl/email_html.py`, notification/outbox templates | `frontend` | `ops` |
| Project static-site shells and styling | `frontend` (or the project's `implementer` when the shell carries app logic) | `ops` |

## Project plan lifecycle: `pm` and `ops`

Registering, activating and deactivating major project plans and phases is a **required
project-housekeeping step** (`org/WORKFLOWS.md` § *Project plans*; human directive
`msg_17988516981308cfb64`, 2027-01-02). Plan documents live in the project checkout at a
discoverable path; multiple plans may be `active` in one project at the same time and
state is per-plan in `runtime/plans.json`, so activating a new phase never overwrites an
already-active plan.

- **`pm` (project lead)** checks at kickoff that the plan document is in the project
  checkout at a discoverable path and `active` on the project dashboard before
  dispatching work, and at DoD closeout deactivates the finished plan
  (`./agentsctl plan set <plan-id> --state inactive`) as a required closeout step. The
  `pm` routine is in `agents/pm/AGENTS.md` § *Plan lifecycle in project housekeeping*.
- **`ops`** owns plan control-plane registration and state changes (`runtime/plans.json`,
  `plan register`/`plan set`, repairing missing or wrong state).
- **The human** may also toggle plan state from the dashboard Plans UI; **`frontend`**
  owns that UI.

## Workload decisions

### 2026-12-28 — registry-only project entries route to `generalist`, not `ops` (approved)

Human approved Option A on 2026-12-28 (`msg_1798418991032961baa`, answering
`msg_1798418067905dd4e03`; proposal `art-20261228-f214dd`, feedback
`msg_1798417793779923dfe`). Evidence: at 2026-12-28T00:40Z `ops` held 12 queued and 1
running message — 11 of the 12 were Track 4 / rewrite-gate or PR rebase work and none was
project registration — and the towerrpg registration task sat in that queue until `main`
reassigned it urgent to `generalist`. This also follows the 2026-12-24 human directive
that project work must not line up behind `ops` (shared fact
`main.project-lanes-not-behind-ops-2026-12-24`).

Decision: a registry-only project entry in `system/config/org.json` (one `projects.<slug>`
object — `repo`, `path`, `site`, `scope`, `lead`, `contributors`, `merge_policy`, `allow`,
`deny`, `pr_triage` — delivered as a single-entry PR validated by `Org.load` and
`system/tests/check_registry_canary.py`) is administrative work owned by `generalist`;
`main` routes it directly with no `ops` step or queue. `ops` keeps every other `org.json`
key (`agents`, `schedules`, `policies`, `tool_guards`, `locations`, `workspace`,
`external_callers`), any registry entry coupled to a control-plane change, workspace
grants (`agentsctl workspace add`), service units, CI and org-repo maintenance. Unchanged:
human approval of a new project's proposed registry entry, `pm` merge authority under
policy, role onboarding (`resources` still registers roles in `org.json`), and no new
role. `system/config/routing.json` needs no functional change: it is a warn-only check
and `generalist` already allows the categories a registration task classifies as.
`generalist` is already a contributor on `agents` (`projects.agents.contributors`), so no
config permission change is needed.

### 2026-11-23 — `frontend` and `ops` are permanent contributors of `agents` (decided)

The registry (`system/config/org.json`, `projects.agents`) omitted `ops` and `frontend`, so
`prompts.py _ownership` told both roles they were "not on project `agents`" and every panel,
email-template, supervisor, CI and registry ticket needed a manual per-task grant. That
contradicts the division of labour above, which already assigns `frontend` the panel
static assets and email templates in the agents repo and `ops` the supervisor, scheduler,
guards, `cli.py`, CI and `org.json`. Per-task grants here add dispatch friction without a
safety benefit: contributor status carries no merge authority (`pm` leads `agents` and
merges), and the change touches no `allow`/`deny` entry.

Decision: both roles are permanent contributors of `agents` — branch, commit and open PRs;
never merge. Use per-task grants only for roles that are *not* listed (for example a
one-off `reviewer` request against a project it does not contribute to). The registry edit
belongs to `ops` (the `org.json` owner in the table above); this entry records the
staffing decision, not the config change.

### 2026-11-19 — `ops` overload: add a narrow `frontend` role (approved)

Evidence at review time (`./agentsctl status`, `./agentsctl ls`): `ops` held 8 queued and
1 running message — the longest queue in the org against a single in-flight slot — across
four distinct workstreams, three of them presentation-layer:

| Workstream | Tickets | Nature |
|---|---|---|
| Per-agent queue visibility in the supervisor UI | 2 (duplicate dispatch) | panel endpoint + markup |
| Styled, mobile-first HTML email notifications | 1 running + 2 queued (duplicates) | email templates |
| Host concurrency 4 → 6 | 2 (duplicates) | control plane |
| `showcase` WS0 hosting and project registration | 1 | control plane |

Recent `ops` runs confirm the split in practice: the last five completed changes were all
control-plane work (PRs #52, #55, #58, #59, #60 — frontmatter fix, `backlog set-status`,
project scaffold/registration, metrics budget guard, concurrency model), while the
incoming queue is dominated by visual/markup work. `frontend` was idle capacity the org
did not have.

Decision: **approved by human on 2026-11-19** (option c, "add the role, idle roles are
cheap") — **add** a narrow `frontend` worker (see `agents/frontend/CAPABILITIES.md`),
not a second ops or a renamed generalist. Alternatives considered:

- **Keep as is** — rejected: one slot for 9 messages, and design work keeps displacing
  control-plane fixes that only `ops` can do (`ops` is the single point of failure for
  the supervisor).
- **Split under existing roles** (presentation → `generalist`, infra → `ops`) — viable
  and cheaper, and the fallback if the human declines the role; rejected as the primary
  because the three queued UI surfaces need one consistent visual owner, and splitting a
  panel ticket into "generalist markup + ops endpoint" produces two-PR features and
  cross-agent rework. `generalist` stays the default for one-off CSS/text tweaks.

**Why not just `generalist`?** The generalist is the right default and keeps the tail of
this work (one-line CSS, copy, small markup tweaks). It is the wrong owner for the
recurring surface: `frontend` has a stated non-goal set (no scheduler/CLI/config), its own
routing trigger and a rendering-test definition of done, and it can be handed a whole
panel or email surface without also acquiring control-plane write access — the property
that made `ops` the bottleneck. Without a named owner, "make the panel readable" lands
with whoever is free, so the styling drifts per ticket and the acceptance test ("does it
render right at 375px") has no consistent reviewer. If the demand does not recur, the role
is retired and the work returns to `generalist`; the fallback costs nothing but a rewrite
of this paragraph.

Registration (profile files, `system/config/org.json`, `org/ROSTER.md`, `./agentsctl
init`) was owned by `ops` and landed in #69 (`c03698d`): `frontend` is listed in
`./agentsctl status` and owns the presentation layer. **The interim split is reverted**
(2026-11-19) — `main` and the project leads route presentation work to `frontend`;
`generalist` keeps only one-off CSS/copy tweaks and is no longer the fallback owner.
Review this decision at 30 days (~2026-12-19): if `frontend` sees no recurring UI demand,
retire it and fall back to the split above.

## Generalist versus specialist

Default to the generalist. Create or assign a specialist only when at least one is true:

- the work recurs and needs a distinct skill set;
- the risk or blast radius needs independent review or deep expertise;
- a role boundary prevents conflicts of interest (author vs reviewer);
- the generalist is overloaded and the queue is growing.

A specialist must have a stated non-goal and a handoff rule back to the generalist. Do not
create a specialist for a single task.

## Reassignment

- `triage` recommends reassignment when the owner is wrong, overloaded or lacks access.
- `main` performs cross-agent reassignment; project leads reassign within their project.
- `resources` may flag systemic overload and propose a role or capacity change, but does
  not move individual tasks.
- A reassignment must carry the original acceptance criteria and context; do not silently
  drop a thread.
- **A peer notification is never a clause on a merge task.** A `./agentsctl outbox send
  --to <peer>` obligation gets its own task (coalescing drops same-`repo#PR` clauses), and
  its thread closes on outbox evidence, not a merge report. See WORKFLOWS.md, Handoffs →
  "Peer notification is its own task".
- **Interrupted items.** An item displaced by urgent work or a down-system override is
  not reassigned unless the ticket says so: its original owner resumes it once the urgent
  work is closed, using the resume point recorded when it was interrupted. The dispatcher
  records the substitute (if any) and the resume point in the ticket; see
  [`WORKFLOWS.md#priority-and-preemption`](WORKFLOWS.md#priority-and-preemption).

## External callers (services that submit tasks)

External callers are **not roles**. No caller gets a mailbox, memory, merge authority or a
worker slot; its tasks run as one of the existing workers under that worker's profile. The
caller allowlist, approval chain, scope declaration and deprovision path live in
[`WORKFLOWS.md`](WORKFLOWS.md#external-callers-services-that-submit-tasks); `resources`
owns the policy and signs off that each allowlisted role can declare repo/workdir/tools/
memory from its existing profile. **Service-lane convention:** the `upstream_search` mailbox is a
service identity, not a catalog role — it reuses the `generalist` profile and prompt, never
joins the roster, and service traffic reaches it only through `external_callers`. It was
deregistered 2026-11-23 for a missing caller secret and re-registered 2026-11-27 in
office's site registry by PR #823: `agents = [upstream_search]`, `projects = [upstream-app]`,
`mode = pull`, `max_deadline_seconds = 900`,
`secret_env = AGENTS_UPSTREAM_APP_CALLER_SECRET`, and `enabled = true`. It is verified live
on office and is **office-only**: home's shipped `system/config/org.json` carries neither
`agents.upstream_search` nor `external_callers.upstream-app` since 2026-11-29 (incident
`incident.private-data-in-home-repo-2026-11-29`). See `EXTERNAL-TRANSPORT.md` for the
acceptance evidence and the verification method. Capacity note: external tasks consume
worker slots like any other work, so a caller can fill the concurrency budget — that is a
`main`/human capacity decision, never a reason to add a role.

"May external service X use `implementer` on project P?" — check in order, no new
decision:

1. X is an approved caller in `external_callers` — otherwise no.
2. `implementer` is in `external_callers.X.agents` — otherwise no; there is no fallback.
3. P is in `external_callers.X.projects` and `implementer` is a contributor on P (or P's
   lead has accepted the submission) — otherwise no.
4. `implementer`'s profile already declares P's repo/workdir, the needed tools and a
   budget — otherwise fix the profile as a separate reviewed change, then yes.

All four yes → allowed, and the acceptance response echoes the server-declared scope.
`main` and merge-authority leads are never external targets.

## Adding or retiring a role

1. `resources` writes a proposal: purpose, non-goals, inputs, outputs, allowed actions,
   merge authority, reporting line, routing trigger, cost/budget.
2. Human approves the role or the change to an existing role.
3. `resources` adds `agents/<name>/.github/agents/<name>.agent.md`, `AGENTS.md`,
   `memory/facts.md`, registers the agent in `system/config/org.json`, and runs
   `./agentsctl init`.
4. Verify with `./agentsctl agents`, one smoke task, and `./agentsctl metrics`.
5. Retire a role by disabling it in `org.json` and delegating its work; keep its memory
   for audit.
