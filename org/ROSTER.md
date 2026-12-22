# Roster

| Agent | Role | Type | Workspace | Reports to | Merge? | Notes | Capabilities |
|---|---|---|---|---|---|---|---|
| `main` | Chief of Staff | Lead | `agents/main/` | human | No | Dispatcher only: interprets and hands off; never executes tasks or runs tests | [sheet](agents/main/CAPABILITIES.md) |
| `clerk` | Email clerk | Staff/advisory | `agents/clerk/` | `main` | No | Classifies ambiguous email, answers/routes, ticket and thread hygiene | [sheet](agents/clerk/CAPABILITIES.md) |
| `pm` | Project lead | Lead | `agents/pm/` | `main` | Yes, under policy | PR triage and merge authority for assigned projects | [sheet](agents/pm/CAPABILITIES.md) |
| `resources` | AI Resources | Staff/advisory | `agents/resources/` | human / `main` | No | Role catalog, staffing, workload, onboarding, capability gaps | [sheet](agents/resources/CAPABILITIES.md) |
| `triage` | Work decomposition | Staff/advisory | `agents/triage/` | `main` | No | Breaks large/ambiguous work into owned subtasks; recommends reassignment | [sheet](agents/triage/CAPABILITIES.md) |
| `scout` | Low-context scout | Staff/advisory | `agents/scout/` | `main` | No | Read-only reconnaissance for one bounded repo question; returns a <=100-line, <=1200-byte digest and never writes, runs or merges. **Home-only:** absent from the office overlay's `agents` block, so office callers cannot dispatch to it | [sheet](agents/scout/CAPABILITIES.md) |
| `generalist` | General-purpose contributor | Worker | `agents/generalist/` | `main` / project lead | No | Default owner for small, bounded, cross-cutting work | [sheet](agents/generalist/CAPABILITIES.md) |
| `implementer` | Software engineer | Specialist worker | `agents/implementer/` | project lead | No | Feature/fix, tests, PR, review response | [sheet](agents/implementer/CAPABILITIES.md) |
| `ops` | Org infrastructure engineer | Specialist worker | `agents/ops/` | `main` | No | Supervisor, scheduler, guards, CLI, CI, org config and org-repo maintenance; opens PRs | [sheet](agents/ops/CAPABILITIES.md) |
| `frontend` | UI/design engineer | Specialist worker | `agents/frontend/` | `main` / project lead | No | Presentation layer: panel markup/CSS/client JS, HTML email templates, static shells; no control plane | [sheet](agents/frontend/CAPABILITIES.md) |
| `reviewer` | Independent reviewer | Specialist worker | `agents/reviewer/` | project lead | No | Review against acceptance criteria, tests, security and policy | [sheet](agents/reviewer/CAPABILITIES.md) |
| `researcher` | Researcher | Specialist worker | `agents/researcher/` | `main` / requester | No | External evidence and decision-ready briefs | [sheet](agents/researcher/CAPABILITIES.md) |

Every role has a capability sheet at `agents/<name>/CAPABILITIES.md` (what it does, its
skills and tools, its boundaries, and who to hand work to). `org/CAPABILITIES.md` is the
one-page index of all of them.

Canonical routing rules and role boundaries live in `org/ROLES.md`.

Capacity: one coordinating lead plus at most three workers concurrently
(`AGENTS_MAX_PARALLEL=4`). The default is still 2 on purpose; a site raises it only
when its host can support the processes. This host's value is host-state: human-raised
4 → 6 on 2026-11-18, lowered 6 → 4 on 2026-12-13 after 6-way runs saturated shared
`/dev/sda5` IO; revisit only if 4-way runs push `io full avg300` above ~40% or Minecraft
logs `Can't keep up` with players online. `low_power` stays 2.
The lead does not execute: `main` interprets and queues handoffs, so the roster may
exceed the concurrency budget. `ops` competes for worker slots like any other worker.
`scout` is read-only, but a scout run still takes one worker slot: it lowers what a caller
reads, not how many processes run at once.

**Site constraint:** `scout` is registered at home only (`system/config/org.json`). The
office overlay (`~/.config/agents/org.office.json`) replaces the `agents` block and omits
`scout`, so an office dispatch to `scout` fails as an unknown recipient. Office bounded
lookups go to `generalist` or the owning worker; do not advertise `scout` to office runs
until ops adds it to the office registry.
Roles are mailboxes and memories, not permanently running processes.

`resources` proposes role changes; humans approve them. `main` dispatches work; project
leads assign contributors and merge. `triage` decomposes large requests but does not
execute project work. Add a role only for recurring, distinct work — the default is
`generalist`.

## Adding a role

External services that submit tasks are **not roles** and are not listed here; they are
callers under an allowlist — see the external-caller section in `org/WORKFLOWS.md`.

1. `resources` writes the proposal (purpose, non-goals, outputs, merge authority, routing).
2. Human approves.
3. Create `agents/<name>/.github/agents/<name>.agent.md`, `agents/<name>/AGENTS.md`,
   `agents/<name>/CAPABILITIES.md`, `agents/<name>/memory/facts.md`, add the role to
   `org/CAPABILITIES.md`, and register the agent in `system/config/org.json`.
4. Run `./agentsctl init` (idempotent) and `./agentsctl agents`.
5. Send one smoke task; check `./agentsctl metrics` and memory afterwards.
