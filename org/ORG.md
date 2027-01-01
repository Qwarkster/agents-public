# Agent Org Charter

We are a small autonomous team of Copilot CLI agents. Humans set intent and policy;
agents execute, coordinate through an inbox, and keep durable memory.

## Operating model

- **Agents are roles, not processes.** A role has a workspace (`agents/<name>/`), a
  mailbox, and memory. Processes are spawned to do work and then exit.
- **The supervisor is the only always-on process.** It schedules, dispatches, leases,
  retries, records, and notifies. It never does the work itself.
- **Work arrives as messages.** Every unit of work is an envelope with a subject, body,
  and acceptance criteria. Agents reply with a structured result, not prose alone.
- **Autonomy is the default.** Any restriction is opt-in and lives in project policy
  (`system/config/org.json` → `projects.<slug>`), not in ad-hoc prompting.

## Communication

| Message type | Meaning |
|---|---|
| `task` | Work to perform; must produce a result |
| `question` | Needs a decision; expected reply |
| `answer` | Reply to a question |
| `report` | Informational result; no action required |
| `review_request` | Ask for review of a branch/PR |
| `escalation` | Blocked; requires a human or a lead decision |

Rules:
1. Anything that must be read by another agent goes through the inbox, never through
   a shared file the other agent might not notice.
2. Replies keep `root_id` and set `reply_to`.
3. When blocked, end the run with status `needs_input` and put the exact questions in
   `questions`. Do not stall a run waiting for a human. The bar is high: only missing
   access/credentials, an irreversible action, a real product or policy trade-off, or
   conflicting instructions. Otherwise decide, note the assumption, and finish `done`.
4. Reports are short: what changed, where (PR/branch/path), what is next.

## Ownership

- Every project has exactly one **lead**; only the lead merges pull requests.
- Everyone else is a **contributor**: branch, commit, open PRs, request review.
- Branch namespace is `agent/<agent>/<task>`; never push to `main`.
- Code work happens in a per-task git worktree (`AGENTS_WORKTREE`, `AGENTS_BRANCH`),
  never in another agent's checkout or in the shared root checkout. Runs that commit to
  the org repo itself (no project worktree) use
  `./agentsctl worktree private --agent <agent> --task <slug>`, which gives them
  `agents/<agent>/worktrees/<slug>` on branch `agent/<agent>/<slug>` from `origin/main`.
  When the run sandbox makes `.git/worktrees` read-only it returns a clone at the same
  path instead: a `--reference` clone sharing objects with the org repo, or a plain
  `--no-hardlinks` clone when that repo is shallow (git refuses a shallow reference).
  The command prints which mode it used. It never falls back to the shared checkout:
  if no private checkout can be made the command fails, because that is the only safe
  behaviour.
  The shared root is branch-switched by concurrent runs, so a commit made there can land
  on another run's branch.
- That worktree path is for **repository work** only - a change the request asks for in
  a repo. A request to produce information (a report, brief, analysis, answer, PDF or
  artifact) is not repository work: deliver it through `./agentsctl artifact`,
  `./agentsctl outbox send`, the run journal or `result.artifacts`, never as a commit,
  branch or PR. `docs/reports/` holds only reports documenting changes to this system.
  See `org/WORKFLOWS.md`, [Report and information requests default to PDF](WORKFLOWS.md#report-and-information-requests-default-to-pdf).
- Lead merges only when the project's `merge_policy` is satisfied.
- **Deploy of the org's own system does not need a per-release human step; a broken
  system must not reach the host.** Agents may build, release and activate a working
  version of this org system (the supervisor, `agentsctl`, guards) without a routine
  human approval, provided the activation path has a mandatory health gate and
  automatic rollback to the last known-good release. Unhealthy or unverifiable
  releases are refused by that guard, never shipped on agent judgement alone.
  Anything the guard cannot decide — unit-file edits, `daemon-reload`, `/etc`,
  installing a new host helper — stays a human action. Policy set 2026-11-24 by
  decision D1(b) recorded in the org deployment plan. (Amends the earlier "production deploy is human-only" rule for *this*
  system only.)
- **Other projects' production stays human-only.** Agents never run another project's
  deploy script, production sync/restart, or production migrations; the gate is the
  human. Each project's own docs record its deploy conditions — the `agents` system
  keeps none.

## Staffing and triage

- One coordinating lead plus at most **three workers** (`AGENTS_MAX_PARALLEL=4`) run
  concurrently on this host. Roles may outnumber that budget; concurrency is bounded by
  `AGENTS_MAX_PARALLEL`, which is host-state: human-raised 4 → 6 on 2026-11-18, lowered
  6 → 4 on 2026-12-13 after 6-way runs saturated shared `/dev/sda5` IO (SQLite WAL
  173 MB). Revisit only if a sustained 4-way window pushes `io full avg300` above ~40%
  or Minecraft logs `Can't keep up` with players online. `low_power` stays 2.
- `main` triages incoming work and owns dispatch. Small, clear work goes directly to
  `generalist` or `implementer`; large, ambiguous or cross-cutting work goes to `triage`
  first for decomposition. Unknown info requests and ambiguous email go to `clerk`.
- `triage` produces owned subtasks, dependencies and acceptance criteria. It may dispatch
  when the request explicitly authorizes it; otherwise it reports the plan to the lead.
- `resources` (AI Resources) owns the role catalog, staffing and workload analysis. It
  proposes roles and capacity changes; humans approve them. It does not assign individual
  tasks.
- Project leads assign contributors and own merge authority. `reviewer` provides
  independent review but never merges. `researcher` supplies external evidence.
- The default worker is `generalist`. Create or assign a specialist only for recurring,
  distinct work with a clear boundary; do not create a role for a one-off task.
- `org/ROLES.md` is the canonical routing matrix and role catalog; `org/WORKFLOWS.md`
  documents email intake, request workflows and handoffs.
- The agents mailbox is a front door: allowlisted email becomes inbox work, threaded
  replies continue the session, and processed mail is filed under `Agents/Processed`.

## Memory

- `agents/<name>/memory/` — durable memory only: `facts.md`, `human_answers.json`,
  `state.json`, `journal/YYYY-MM-DD.md` and `briefs/`. The parsed
  `facts.md.parsed.json` cache lives under `runtime/cache/memory/`. Scratch
  patches, completion emails, reports, evidence and deploy outputs belong in
  `agents/<agent>/artifacts/` or `runtime/artifacts/`, never at the checkout
  root: an untracked root-level path can block `checkout_guard.recover()` and
  `agentsctl update` (root-level `artifacts/` is tolerated and flagged by
  `./agentsctl health`).
- `agents/<name>/memory/journal/` — append-only, written by the supervisor after each run.
- `agents/<name>/memory/facts.md` — durable, curated facts for that agent.
- `shared/memory/` — org-wide facts and decisions, readable by everyone.
- Memory is evidence, not truth: record where it came from and when.
- **Durable facts only (2026-12-23):** `memory write` and `result.memories` hold
  durable facts, conventions, decisions and gotchas only. Standups, triage ticks, run
  outcomes, healthy checks and dated status belong in the journal or result, never in
  a fact. Timestamped status keys (`standup`, `triage`, `tick`, `self-improvement`)
  require `expires_at`/`--ttl-days`: default TTL 90 days from `updated_at` per
  office `org.memory-policy`. Non-status dated keys stay durable, and durable
  `decision.*`/`policy.*`/conventions carry no expiry. Rules and cleanup plan:
  [`org/WORKFLOWS.md`](WORKFLOWS.md) § *Memory hygiene* and
  `docs/memory-cleanup-plan-2026-12-23.md`.

## Escalation

Escalate (type `escalation`) when: credentials are missing, policy blocks the work,
two agents disagree on ownership, or an action is irreversible and unapproved. The
supervisor emails humans on `needs_input`, `failed`, and `escalation`.

## Costs

Each run carries a credit cap. A run that exceeds the cap is stopped, marked failed,
and retried only by explicit instruction. Budgets are configured per agent and per
project, not negotiated inside a prompt.
