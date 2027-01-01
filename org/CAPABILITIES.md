# Agent capabilities

One-line summary of every role, with a link to its full capability sheet. Each agent's
sheet lives at `agents/<name>/CAPABILITIES.md` and is the quickest way to see what a role
can do, what it must not do, and who to hand work to.

| Agent | Role | Type | Summary | Full sheet |
|---|---|---|---|---|
| `main` | Chief of Staff | Lead | Interprets inbound work and dispatches it to the owning agent; reports to humans; never executes or tests. | [main](agents/main/CAPABILITIES.md) |
| `pm` | Project lead | Lead | Runs PR triage ticks and merges ready PRs under the project merge policy; delegates fixes. | [pm](agents/pm/CAPABILITIES.md) |
| `resources` | AI Resources | Staff/advisory | Owns roles, roster, workflows, staffing and capacity reviews; proposes role changes. | [resources](agents/resources/CAPABILITIES.md) |
| `triage` | Work decomposition | Staff/advisory | Splits large or ambiguous work into owned subtasks with dependencies and acceptance checks. | [triage](agents/triage/CAPABILITIES.md) |
| `scout` | Low-context scout | Staff/advisory | Read-only reconnaissance for bounded repo questions: returns a <=100-line, <=1200-byte digest instead of a transcript; never writes. **Home-only** (not registered at office). | [scout](agents/scout/CAPABILITIES.md) |
| `generalist` | General-purpose contributor | Worker | Default worker for small fixes, docs, config, tests, investigation and glue work; owns registry-only `projects.<slug>` entries in `system/config/org.json`. | [generalist](agents/generalist/CAPABILITIES.md) |
| `implementer` | Software engineer | Specialist worker | Implements features and fixes on a task branch with tests and a PR; responds to review. | [implementer](agents/implementer/CAPABILITIES.md) |
| `ops` | Org infrastructure engineer | Specialist worker | Maintains the supervisor, scheduler, guards, CLI, service units, CI and control-plane org config (registry-only `projects.<slug>` entries belong to `generalist`); opens PRs, never merges. | [ops](agents/ops/CAPABILITIES.md) |
| `frontend` | UI/design engineer | Specialist worker | Owns the presentation layer — panel markup/CSS/client JS, HTML email templates, static shells, mobile and visual consistency — with rendering tests and a PR; never merges. | [frontend](agents/frontend/CAPABILITIES.md) |
| `reviewer` | Independent reviewer | Specialist worker | Reviews diffs and PRs against criteria, correctness, tests, security and policy, and is first responder for supervisor-flagged deviation reviews; never merges. | [reviewer](agents/reviewer/CAPABILITIES.md) |
| `researcher` | Researcher | Specialist worker | Produces decision-ready external evidence with citations, confidence and unknowns. | [researcher](agents/researcher/CAPABILITIES.md) |
| `clerk` | Email clerk | Staff/advisory | Classifies ambiguous mail, answers or routes it, and keeps ticket and thread hygiene. | [clerk](agents/clerk/CAPABILITIES.md) |

Routing rules and role boundaries: `org/ROLES.md`. Reporting lines and merge authority:
`org/ROSTER.md`. Request workflows: `org/WORKFLOWS.md`.

## Site scoping: scout is home-only

`scout` is registered at home only (`agents.scout` in `system/config/org.json`). The
office overlay replaces the `agents` block and does not include `scout`, so office callers
must not route work to it (it resolves as an unknown recipient). Office bounded lookups
go to `generalist` or the owning worker. Registering `scout` at office is an `ops`
registry change, not a catalog edit.

## Site scoping: UpstreamApp is a two-site project with an office business-hours boundary

Capabilities are bounded by project site, not just by role. The human directive of
2026-12-19 (`msg_17976955020881474d7`), amended by the 2026-12-21 human correction
(`msg_1797876102044d112ad`), narrowed by the 2026-12-21 human directive
(`msg_179788129864738e124`) and extended by the 2026-12-21 production-test
directive (`msg_1797895103991b6637e`), supersedes the 2026-11-23 office-only
test/no-home directive and registers `upstream-app-home` at `home`. UpstreamApp development
is allowed at either site, but during business hours (the office location window,
Mon-Fri 08:00-18:00 America/New_York, `locations.office.window` in
`system/config/org.json`) all **new** UpstreamApp work is delegated to `office` agents
only; home agents (including `upstream-app-home`) must not be assigned it, and existing
tasks are not changed or interrupted. Outside business hours `home` is permitted
(`upstreamapp.dev-both-sites-office-hours`).

- `upstream-app-home` (site `home`, `example-org/UpstreamApp`, `/home/user/projects/UpstreamApp`,
  lead `pm`, `pr_triage: false` outside the 2026-12-23 office closure handoff, when it
  is `pr_triage: true` with no `exclusive_window`) is the home development checkout for
  work outside business hours. Home agents (`main`, `ops`, `implementer`, `reviewer`, `generalist`
  and any other) do local setup and tests against home Postgres for it outside
  business hours. The home site also runs a separate production-like test instance
  on port `7001` under a home systemd user service with a release-layout deploy
  process, for testing the production deployment before office. It is seeded once
  from an office `app_production` snapshot plus the matching production
  `db/encryption.key` requested from office ops (same chunked snapshot +
  text-attachment process as the initial DEV setup; repeat only on human request,
  no continuous DB sync), keeps live outbound integrations (AccountingService live push/refresh,
  SMTP/email, ShippingService live, UpstreamService API live, file-index/NAS crons) off/mocked,
  and never overwrites the DEV `app_development` DB or its encryption key. It is
  test-only, never office production truth. It has `pr_triage: false`, so home `pm`
  does not triage or merge UpstreamApp PRs — except during the 2026-12-23 office
  closure handoff (`msg_17980365864835d08da`): through 2027-01-04 08:00 America/New_York
  it has `pr_triage: true` with no `exclusive_window`, home `pm` owns UpstreamApp PR
  triage and merges to `nextdev`, and office keeps production deploy authority; the
  reopen switch at 2027-01-04T13:00Z restores office triage/merge.
- `upstream-app` (site `office`) is the office development checkout, exclusive during
  business hours, and remains the production instance, the production deploy authority
  and (outside the closure handoff above) the PR merge authority to `nextdev`
  (auto-deploy). `office` `pm` merges UpstreamApp PRs outside the closure handoff;
  home changes go through a branch/PR and home pulls `origin/nextdev` to stay in sync,
  as with `agents`.
- DB sync is one-way office→home snapshots only, request-only (never automatic):
  office is truth, home never writes the office DB, and DB dumps, keys and secrets
  are never in git. Only a one-time office snapshot is allowed on human/office
  request — the initial DEV `app_development` transfer, or the production
  `app_production` seed for the home production-like test instance with its
  matching production encryption key — repeated only on human request, with no
  continuous sync. Home disables and documents the office-network integrations
  (UpstreamService/Upstream API, AccountingService, ShippingClient, ShippingService, SMTP, shared drives) for its
  instances.

## Keeping this current

A capability sheet is part of a role's definition. When a role's purpose, boundaries or
handoffs change, update its `CAPABILITIES.md` in the same change as `org/ROLES.md` and
`org/ROSTER.md`. `resources` owns the catalog; report a stale sheet to `resources` rather
than correcting it.
