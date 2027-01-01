# Skills catalog

Status: current (seed catalog). Owner: `resources`. Date: 2026-12-15.

A skill is a procedure a run loads **only when its task needs it**, not a rule that
fires on every run. This page indexes the shared on-demand library under
`shared/skills/<category>/<skill>/SKILL.md`, keeps the existing per-agent skills
visible, and states how a skill is proposed, approved and retired. Design rationale
and open gaps: `agents/resources/notes/skills-library-2026-12-15.md`.

## Shared on-demand skills (12 seeds)

| Skill | Category | When to use | Provenance | Owner | Status |
|---|---|---|---|---|---|
| `python-test-slice` | programming | A Python change needs a regression test or a fast targeted loop | human `msg_17973029950348e88a2`, seed 2026-12-15 | `implementer` | seed |
| `sqlite-schema-migration` | programming | Adding a table/column/index or backfilling a live SQLite store | human `msg_17973029950348e88a2`, seed 2026-12-15 | `ops` | seed |
| `config-file-edit` | programming | Editing a tracked JSON/TOML/YAML config value | human `msg_17973029950348e88a2`, seed 2026-12-15 | `generalist` | seed |
| `shell-script-hardening` | programming | Adding or running a script that deletes, moves or publishes | human `msg_17973029950348e88a2`, seed 2026-12-15 | `ops` | seed |
| `prd-one-pager` | design | A request is vague, large or contested and needs agreed scope | human `msg_17973029950348e88a2`, seed 2026-12-15 | `triage` | seed |
| `ascii-architecture-diagram` | design | A note, PR or doc must show how parts connect | human `msg_17973029950348e88a2`, seed 2026-12-15 | `generalist` | seed |
| `doc-page-structure` | design | Writing or restructuring a note, report or reference page | human `msg_17973029950348e88a2`, seed 2026-12-15 | `resources` | seed |
| `pdf-report-publish` | design | A human asks for a report, briefing, summary or analysis | human `msg_17973029950348e88a2`, seed 2026-12-15 | `generalist` | seed |
| `worktree-pr-loop` | workflow | A run must deliver repo work on a branch and PR | human `msg_17973029950348e88a2`, seed 2026-12-15 | `generalist` | seed |
| `inbox-task-intake` | workflow | Start of every task message; scope is unclear | human `msg_17973029950348e88a2`, seed 2026-12-15 | `main` | seed |
| `handoff-delegation` | workflow | Work is not yours to execute or needs a second owner | human `msg_17973029950348e88a2`, seed 2026-12-15 | `resources` | seed |
| `dead-letter-triage` | workflow | A queue stops draining or one agent's work dies repeatedly | human `msg_17973029950348e88a2`, seed 2026-12-15 | `ops` | seed |
| `visual-a11y-qa-run` | workflow | A UI change needs local headless-Chromium screenshots, axe serious/critical 0, keyboard/focus and baseline evidence | `msg_1798582216457b82644` / `msg_1798591933270728dde`, 2026-12-29 | `frontend` | proposed |
| `creators-glb-pipeline` | programming | A task creates or changes a 3D chess piece or board GLB and needs a deterministic SolidCraft recipe, GLB inspect, offline preview or provenance manifest | `msg_1798582216457b82644`, 2026-12-29 | `frontend` | proposed |

## Always-on profiles (catalogued, not relocatable)

These fire with no trigger, so they stay in the role's scoped `.github/skills`
profile. They are **not** duplicated in the shared library; a shared skill that
restates one is rejected at review.

| Skill | Agent | Why always-on |
|---|---|---|
| `main-deviation-escalation` | `main` | An inbound `[DEVIATION] escalate` must be handled on arrival, before any lookup |
| `ops-actions-policy` | `ops` | No CI change ships without the policy audit; the trigger is "touching CI" |

## Per-agent scoped skills (existing, unchanged)

| Skill | Agent | Trigger |
|---|---|---|
| `reviewer-deviation` | `reviewer` | Inbox subject starts with `[DEVIATION]` |
| `reviewer-verdict-only` | `reviewer` | A lead requests a verdict-only review, or lanes are degraded |
| `frontend-delivery` | `frontend` | Starting or finishing a UI, markup, CSS, JS or email change |
| `pm-test-lane` | `pm` | Before queueing a suite or verification run |
| `godot` | `implementer` | Before editing a Godot project, scene or resource |
| `rust` | `implementer` | Rust service work in a cargo workspace |

These are loaded by path, on their trigger, exactly like a shared skill. Moving one
into `shared/skills/` is a separate proposal; it is not part of this catalog.

## How the loader sees skills today

`system/agentsctl/prompts.py:154-311` scans `agents/<agent>/.github/skills/<name>/SKILL.md`
and injects **one index line per skill**, capped by `prompt.skills_bytes` (default
2000) with a truncation marker. When the cap truncates the index, the lines are
ordered by each body's last read time (atime) first, so the skills a run read most
recently stay visible; ties keep directory order. Nothing under `shared/skills/` is on that path, so no
shared skill is injected into any prompt: a run reads
`shared/skills/<category>/<skill>/SKILL.md` only when its task matches
`when-to-load`.

The body itself is never inlined, however large; `./agentsctl doctor` flags any
body over `prompt.skill_bytes` (default 4000) as a `skill bodies` warning, naming
the profile and skill so its owner trims it. The flag changes neither the index
line nor the way the body loads.

Each run also meters the bodies it actually loads: a `skill` tool invocation (or
an explicit `view`/`read` of a `SKILL.md`) records its bytes as a `skill.loaded`
trace line and the run's `prompt.skill_bytes`, and loads over the same 4000-byte
cap emit one advisory `session.warning` per skill. The warning never blocks the
load or changes the index line.

## Adoption policy

- **Progressive disclosure, three levels.** Index line, then frontmatter
  (`when-to-load`, `inputs`, `outputs`), then the body. Load one skill, never a
  category; a body that needs another skill cites its path.
- **Opt-in per task.** A skill loads because the task names it or matches
  `when-to-load`. Never wire a shared skill into a prompt prefix, a role's
  `AGENTS.md` or an always-on profile, and never load a whole category.
- **Never duplicate an always-on rule.** If a rule must fire without a trigger it
  belongs in the role's scoped profile, not here.
- **Propose.** A run opens a `next_actions` task to `resources` with name, category,
  `when-to-load`, provenance (message id and date) and the file path. A new skill is
  never committed straight to `main` by its author.
- **Approve.** `resources` checks (a) recurring, distinct work, not a one-off,
  (b) no overlap with an existing skill or always-on rule, (c) body at most 60 lines
  and ASCII only, (d) at least one concrete command or `path:line`, (e) one example.
  A human approves a skill that changes a role's task inputs or boundaries.
- **Retire.** When the trigger has not appeared in 90 days, or the procedure moved
  into code, the owner sets status `retired`, keeps the file one release, then
  deletes it and records the reason in shared memory.
- **Size and provenance.** Frontmatter at most six keys; body at most 60 lines; no
  raw tool output, no secrets or credentials, no customer data. Every row cites the
  request that asked for it; a seed with no request is not adopted.

## Known gaps (not in this catalog change)

1. Per-agent linking: no way to subscribe one agent to a shared skill without
   copying it.
2. Lint and sync: no check that a shared skill stays ASCII, small, and free of
   duplicated always-on rules.
3. Eval harness: no measure that loading a skill improves a run, or that the index
   cost stays under the cap.
