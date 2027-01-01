# agents — an autonomous agent org on Copilot CLI

A small team of headless [GitHub Copilot CLI](https://docs.github.com/copilot/how-tos/copilot-cli)
agents that coordinate through an inbox, keep durable memory, and run themselves.

The design in one line: **an agent is a role with a mailbox and a memory; processes are
disposable.** One always-on supervisor wakes agents by spawning `copilot` for one message
at a time, records the result, and notifies a human when something needs attention. The
runtime is dependency-free Python; ownership, memory and escalation live in readable
config and markdown. Charter: [`org/ORG.md`](org/ORG.md). Roster:
[`org/ROSTER.md`](org/ROSTER.md). Routing: [`org/ROLES.md`](org/ROLES.md). Workflows:
[`org/WORKFLOWS.md`](org/WORKFLOWS.md).

## Quickstart

```bash
./agentsctl init                 # create runtime dirs, seed agents + schedules
./agentsctl doctor               # host, provider, profile and DB checks

./agentsctl send --to main --operator \
  --subject "Say hello" \
  --body "Reply with a one-line greeting." \
  --run                          # enqueue, then process the queue once
                                 # --operator marks the human sender; agents pass
                                 # --from <agent> instead

./agentsctl status               # agents, queues, runs, tokens, stale branches
                                 # (--no-prs skips the gh cross-check; --json)
./agentsctl ls                   # inbox (--state, --agent, --category, --project, --concise)
./agentsctl show <message-id>    # envelope + runs + result (--full-body, --trace)
./agentsctl show <agent>         # one agent's resolved config, tools and byte caps (--json)
./agentsctl logs <run-id> --lines 60
./agentsctl runs --failed        # adds test=<id> and last_green=<sha> from the log tail
./agentsctl runs explain <run-id>  # ordered timeline: start, tools+duration, stop (--json)
./agentsctl runs tree <root-id>     # one root task's runs, tokens, USD, failures + totals (--json)
./agentsctl web                  # dashboard at http://127.0.0.1:8787/
```

`./agentsctl init` is idempotent; a second run is a no-op. Cheap read-only briefings:
`waits`, `digest`, `report status|thread|pr|--project <slug>`, `claims`, `brief get <key>`.

Full CLI verb reference grouped by module area: [`docs/cli-ref.md`](docs/cli-ref.md).
Module boundaries, owners and tests: [`docs/rewrite-module-map.md`](docs/rewrite-module-map.md);
the rule source is [`docs/behaviour-contract.md`](docs/behaviour-contract.md).

**Tailnet sites (office + home):** human setup and safe checks are in
[`docs/tailscale-runbook.md`](docs/tailscale-runbook.md); the tailnet message
transport is in [`docs/tailscale-transport.md`](docs/tailscale-transport.md).
The earlier Windows laptop plan ([`docs/laptop-tailscale-plan.md`](docs/laptop-tailscale-plan.md))
is historical; a laptop agents install is not planned.

### Start the service

```bash
./agentsctl daemon               # foreground, for debugging
  # persistent user services (this machine is already installed and enabled):
cp system/deploy/agentsctl.user.service ~/.config/systemd/user/agentsctl.service
cp system/deploy/agentsctl-web.user.service ~/.config/systemd/user/agentsctl-web.service
cp system/deploy/agentsctl-watchdog.{service,timer} ~/.config/systemd/user/
systemctl --user daemon-reload
loginctl enable-linger "$USER"   # start at boot without a login session
systemctl --user enable --now agentsctl.service agentsctl-web.service agentsctl-watchdog.timer
```

`agentsctl.service` runs the supervisor; `agentsctl-web.service` runs the panel on
`127.0.0.1:8787`; both append to `runtime/logs/`. `agentsctl-watchdog.timer` is the
host-side crash-loop detector described below.

### Crash-loop watchdog

The supervisor cannot report its own crash loop: `bootstrap` runs before the loop
and before `selfcheck`. On 2026-11-30 an untracked `pr1037gate/` clone blocked the
bootstrap checkout repair, the shared checkout drifted three commits behind
`origin/main`, and systemd restarted the unit **4089 times over ~11 hours**. The
only signal was one deduplicated mail.

Two independent guards close that hole:

- Both tracked supervisor units set `StartLimitIntervalSec=300` and
  `StartLimitBurst=5`, so systemd stops an infinite respawn after five starts in
  five minutes instead of restarting forever.
- `agentsctl.service` is paired with `agentsctl-watchdog.timer`, which runs
  `./agentsctl watchdog --json` every minute **from the checkout, not from
  `runtime/releases/current`** — the watchdog must survive the release it judges.

Each watchdog run takes at most one bounded action:

| evidence | action |
| --- | --- |
| fresh `runtime/tick.json` (≤ `AGENTS_WATCHDOG_TICK_MAX_S`, default 300s) | healthy, no action |
| `NRestarts` rises ≥ threshold in the window, a systemd start-limit failure, or repeated recent tracebacks | crash loop |
| cause is checkout drift (`CheckoutDriftError`, blocked bootstrap repair) | `checkout_guard.recover` fast-forwards the checkout; **no rollback**, which cannot fix the checkout |
| cause is an invalid shared config | escalate to a human; a code rollback does not revert config |
| any other cause, with a retained previous-good release activated within `AGENTS_WATCHDOG_ROLLBACK_MAX_AGE_S` (6h) | `./agentsctl deploy rollback`, then `reset-failed` + start |
| a loop survives the rollback or the release is old | escalate once; never ping-pong between two releases |

Rollback is limited to the retained previous-good release, runs at most once per
`AGENTS_WATCHDOG_ROLLBACK_COOLDOWN_S` (30m), and waits `AGENTS_WATCHDOG_GRACE_S`
(120s) after any action before judging again. Detection parameters:
`AGENTS_WATCHDOG_THRESHOLD` (3) and `AGENTS_WATCHDOG_WINDOW_S` (600).

```bash
./agentsctl watchdog --dry-run     # detect and explain, change nothing
./agentsctl watchdog               # detect + repair or roll back once
./agentsctl watchdog --json        # one object for the timer/journal
systemctl --user list-timers agentsctl-watchdog.timer
journalctl --user -u agentsctl-watchdog.service -n 50 --no-pager
```

Exit codes: `0` healthy/no action (also the post-action grace window), `1` crash loop
detected and remediated (or `--dry-run` would remediate), `2` remediation failed and
escalated, `3` probe error. The watchdog writes `runtime/watchdog.json`, audits
`watchdog.crashloop`, and raises one deduplicated mail per action or escalation.

### Exposing the web panel on the LAN (opt-in)

Loopback is the shipped bind. Reaching the panel from another host is an opt-in,
per-machine choice — **not** an org default and not approval of exposure. Change the
tracked bind, never a hand-written drop-in:

```json
"web": { "host": "0.0.0.0", "port": 8787 }
```

```bash
./agentsctl init      # warns when the bind leaves loopback
systemctl --user daemon-reload
systemctl --user restart agentsctl-web.service
systemctl --user cat agentsctl-web.service | grep ExecStart   # confirm the reviewed bind
```

A `.service.d/*.conf` drop-in is not supported: `./agentsctl deploy check` reports every
drop-in as untracked drift (exit 1).

Reach it as `http://<host-lan-ip>:8787/?token=<token>`. Requests still need the shared
token (`X-Agents-Token` or `?token=`), but traffic is plain HTTP, so anyone on the path
can read it. Do this only on a trusted LAN with a host firewall allowlist. Allow SSH and
8787 **before** enabling the firewall, because `ufw enable` with
`DEFAULT_INPUT_POLICY=DROP` can otherwise cut SSH:

```bash
sudo ufw allow 22/tcp
sudo ufw allow from 192.0.2.0/24 to any port 8787 proto tcp
sudo ufw enable            # only after the two rules above exist
sudo ufw status verbose    # Default: policy plus the 8787 rule, before closing the session
```

A host that already exposes 8787 may predate the reviewed bind; see
[`system/deploy/README.md`](system/deploy/README.md#auditing-a-host-that-already-exposes-the-panel)
for the audit and root check. To revert: set `"host": "127.0.0.1"`, `init`, reload,
restart, then confirm `ExecStart` and `deploy check` (exit 0).

### Restarting

The supervisor is the only always-on process, so restarting it is the whole "reboot":

```bash
./agentsctl restart status        # pid, owning unit, backend, queued request
./agentsctl restart               # restart now (systemd unit, or bare daemon)
./agentsctl restart --timeout 60  # how long to wait for the old daemon to drain
./agentsctl restart request --reason "org.json change" --by ops   # queue it instead
./agentsctl restart pending | pending --json                      # exit 1 when none
```

`restart status` exits 0 when running, 1 when stopped, and 3 when unknown (lock held but
the pid is invisible, e.g. inside a run) — exit 3 is not an outage. Requests coalesce:
the first ask fixes `requested_at`/`requested_by`, and later asks append a reason instead
of queueing a second restart. **Agents cannot restart the supervisor directly** — they
are its children. `restart` refuses inside a run (exit 2); agents queue `restart request`
and the supervisor performs it once in-flight runs finish or reach their handoff point.
While a request is pending, all new claims/dispatch stop immediately; active runs are
never signalled, so they end normally instead of with exit 143 (`external_sigterm`).
There is no time cap on the drain; the request is consumed and the daemon exits only
once no run is active. The panel exposes `POST /api/restart {"reason": "…"}`. The
consumed flag is logged and audited (`supervisor.restart`); `runtime/logs/supervisor.log`
records `supervisor started: pid=…, build=<sha>`. See
[`org/WORKFLOWS.md#restart-requests`](org/WORKFLOWS.md#restart-requests).

Most changes need no restart: `org.json`, `schedules.json`, agents, projects and
workspace grants are re-read per request or dispatch, and the last good config is kept
if an edit is invalid. Restart after changing `system/agentsctl/*.py`, `copilot.env`, or units
(`daemon-reload` first).

### Updating an install

`./agentsctl update` is the only supported updater (it replaces site scripts such as
`~/.local/bin/agents-update`):

```bash
./agentsctl update                   # fast-forward main, verify, queue a restart
./agentsctl update --strict          # also refuse agent memory/journal churn
./agentsctl update --no-restart      # do not queue a restart
./agentsctl update --json            # one JSON object, for timers
./agentsctl update --json --check-cli  # also compare the pinned Copilot CLI with npm's latest
```

It refuses to run off `main`, during a merge/rebase/cherry-pick, or on diverged history
(`diverged, reconcile manually`); it never resets or forces. Uncommitted tracked edits are
refused with paths listed; memory/journal churn is tolerated unless `--strict`. The merge
is `git merge --ff-only`, so it creates no commits, and it **never pushes, opens a PR or
merges**. Dependencies refresh only when the diff touches a manifest; then it runs
`init`, `doctor`, `status`, `metrics --days 1` and queues a restart. Last line:
`{"from": "<sha>", "to": "<sha>", "changed": 3, "deps": false, "restart": "queued"}`.

`--check-cli` adds `copilot_cli` (`checked`, `pinned`, `latest`, `prerelease`,
`update_available`). The registry is best effort: if it is unreachable the command still
succeeds with `checked: false` and a `reason`. The 6h self-update tick runs it so a newer
stable Copilot CLI surfaces without a manual check; it never bumps the pin itself.

## How a run works

1. A message lands in `messages` (and `runtime/mail/<agent>/inbox/`).
2. The supervisor claims it under a lease, one in-flight message per agent.
3. It spawns `copilot --agent <role> --add-dir <profile> --output-format json …` with the
   prompt on stdin and a 30-minute watchdog that also renews the lease. It passes
   `--add-dir` for the checkout and `workspace.extra_dirs` and injects the message,
   project policy, state and relevance-selected facts (FTS5 over subject + body).
4. Every JSONL event is streamed to `runtime/transcripts/<run>.jsonl` and the `events`
   table (payloads capped at 32 KB; the transcript keeps everything).
5. The agent writes `runtime/out/<run>/result.json`. The supervisor validates it, then
   journals the run, upserts memories, enqueues `next_actions`, updates the message and
   emails if configured.
6. Non-zero exit, timeout, or `status: failed` requeues with backoff (attempts × 30 s,
   capped at 1 h); after `max_attempts` it is dead-lettered.

`result.json` contract (also embedded in every prompt):

```json
{
  "status": "done | needs_input | blocked | failed",
  "summary": "1-3 sentences",
  "artifacts": [{"type": "pr", "url": "…", "description": "…"}],
  "questions": ["only when blocked"],
  "recommendation": "optional: advised answer when asking a human",
  "next_actions": [{"to": "implementer", "type": "task", "project": "agents", "subject": "…", "body": "…"}],
  "memories": [{"key": "…", "value": "…", "scope": "agent | shared"}]
}
```

Every `next_actions` entry may carry a top-level `project`; every dispatch for
`agents`-org work (Track 1–4 / rewrite, panel, schedules, ops-tooling) MUST set
`"project": "agents"` explicitly. A reply or child inherits its parent's project, and
text inference excludes the org repo, so an untagged action stays untagged or is
mis-tagged by a passing mention of another project name (`org/WORKFLOWS.md` "Every
dispatch names its project").

## Layout

```
agentsctl            CLI + supervisor entry point (no install needed)
agentsctl-memory     stdio MCP server for memory (policy-gated)
org/                 charter, roster, role catalog, workflows
agents/<name>/
  .github/agents/    Copilot custom agent profile (--agent <id>)
  AGENTS.md          role instructions (COPILOT_CUSTOM_INSTRUCTIONS_DIRS)
  CAPABILITIES.md    what the role does, its boundaries and handoffs
  memory/            gitignored: facts.md, state.json, journal/YYYY-MM-DD.md
shared/memory/       gitignored: org-wide facts, decisions, journal
projects/<slug>/     project notes; repos live wherever project.path says
system/agentsctl/    supervisor, web panel, memory, MCP server
  static/index.html  the dashboard (one file, no build step)
system/config/       org.json: agents, projects, policies; schedules.json: ticks
system/deploy/       systemd units and host runbooks
docs/                module map, behaviour contract and operator runbooks
  rewrite-module-map.md  module boundaries, owners and tests
  cli-ref.md         CLI verbs grouped by module area
runtime/             gitignored: DB, transcripts, mail, run output, logs
copilot.env          gitignored, chmod 600: provider + SMTP credentials
```

## Module map

Module boundaries, owners and tests live in
[`docs/rewrite-module-map.md`](docs/rewrite-module-map.md); the rules they
implement are in [`docs/behaviour-contract.md`](docs/behaviour-contract.md)
and the CLI verbs are grouped by module area in
[`docs/cli-ref.md`](docs/cli-ref.md). The ten rows below are the regenerated
summary at the current main head; the module map remains the source for planned
splits and test detail.

| # | Module (main head) | Boundary | Owner | Tests |
|---|---|---|---|---|
| 1 | `system/agentsctl/config.py`, `scheduler.py`, `schedule_store.py`, `freeze.py`, `backlog.py` | Typed loader for the shipped `system/config/org.json` plus the host `AGENTS_ORG_CONFIG`; one schedule store with slot idempotency (`<schedule_id>:<slot>`), site scoping and schedule guard; freeze state and `org.json` key audit. Contract sections 6, 8. Boundary: returns typed config and schedule objects only; no verbs, no prompt text. | `ops` | `test_org_json_schema.py`, `test_config_prompt_keys.py`, `test_track0_freeze.py`, `test_dispatch_idempotency.py`, `test_peak_window.py`, `test_offpeak_dispatch.py`, `test_core.py` (scheduler cases) |
| 2 | `system/hooks/guard-tool.py`, `system/agentsctl/guard_rules.py` | One guard decision contract per tool call: one deny object or one operator one-shot approval; allow is no decision. Rules stay per incident and capped-read routing is expressed inside deny/approval, not a second channel. Contract section 3. Boundary: pure rule evaluation; no prompt assembly or process spawn. | `ops` (rules kept per incident; `reviewer` audits differential) | `test_tool_guard_hook.py`, `test_tool_pre_bash_guard.py`, `test_guard_differential.py`, `test_guard_approval.py`, `test_guard_create_preflight.py`, `test_guard_kill_pid.py`, `test_guard_shadowed_program.py`, `test_guard_notice_delivery.py` |
| 3 | `system/agentsctl/prompts.py` | Named block composition in cache-safe order: static run context first, cache breakpoint, volatile run, memory, open loops, result path; memory caps, skills, notes, repo map, result contract and D3 close-out text. Contract sections 2, 5, 12. Boundary: pure message/state to prompt text; reads memory, never writes it. | `ops` (`reviewer` audits prompt differential) | `test_prompt_cache_prefix.py`, `test_prompt_segments.py`, `test_prompt_limits.py`, `test_prompt_memory_budget.py`, `test_prompt_project_notes.py`, `test_prompt_repomap.py`, `test_prompt_repo_work.py`, `test_prompt_skills.py`, `test_memory_injection_bytes.py`, `test_prompt_shadow_stage.py`, `test_prompt_shadow_remaining.py` |
| 4 | `system/agentsctl/runner.py`, `context_budget.py`, `result_guard.py`, `stop_policy.py` | Named stages: claim, prompt, provider, tool loop, budget and spill, result classification and verify, settle. Result shape, fatal-only validation, opt-in schema, verify policy, turn/credit limits and loop guard. Contract sections 1, 2, 5, 14. Boundary: orchestration only; guard decisions come from the guard engine and prompt text from the prompt builder. | `ops` | `test_result_guard.py`, `test_result_schema.py`, `test_result_verify_required.py`, `test_runner_binary_preflight.py`, `test_spill_digest.py`, `test_spill_retention.py`, `test_tool_output_by_tool.py`, `test_concise_output.py`, `test_turn_budget_preflight.py`, `test_task_budget.py`, `test_result_recovery.py` |
| 5 | `system/agentsctl/cli.py`, `metrics.py` | Thin operator and agent verbs with per-verb concise output policy; read-only metrics, spend, budget and report queries over the event store. Contract sections 8, 10, 12, 14. Boundary: CLI parses and formats; metrics answers by query and mutates nothing. | `ops` | `test_help.py`, `test_metrics.py`, `test_metrics_window.py`, `test_metrics_budget_headroom.py`, `test_backlog.py`, `test_context_budget_per_verb.py`, `test_prompt_economy_report.py`, `test_cost_per_deliverable.py`, `test_task_stage_costs.py`, `test_segment_cost_ledger.py`, `test_selfcheck_budget_caps.py` |
| 6 | `system/agentsctl/web.py`, `static/index.html` | Read-only HTTP endpoints and panel views over the same schema and views: queue, runs, messages, notes, projects, PRs; self-improvement rows newest-first, `queueTitle`, sticky clicked run selection. Contract section 13. Boundary: reads only; no writes to messages or config. `web.py` read API is owned by `ops`, markup/client JS by `frontend`. | `ops` + `frontend` | `test_web_backlog.py`, `test_web_messages.py`, `test_web_queue.py`, `test_web_state.py`, `test_web_answer.py`, `test_web_health.py`, `test_web_logs.py`, `test_web_notes.py`, `test_web_outbox.py`, `test_web_projects.py`, `test_web_prs.py`, `test_web_service_poll.py`, `test_web_auth_loopback.py`, `test_static_index.py`, `test_panel_selection.py`, `test_panel_boot.py`, `test_panel_drift.py` |
| 7 | `system/agentsctl/db.py`, `schema.sql`, `models.py`, `replay.py`, `corpus.py`, `equivalence.py` | Kept event store and run schema, FTS index on the fact table, result and message models, differential replay corpus extractor and equivalence comparator. Contract sections 1, 2, 7; the schema stays frozen except event growth behind the harness. Boundary: one fact and event store; no second markdown or FTS store. | `ops` | `test_result_schema.py`, `test_failure_corpus.py`, `test_corpus.py`, `test_replay_history.py`, `test_equivalence.py`, `test_result_classifier_differential.py`, `test_result_guard.py` |
| 8 | `system/agentsctl/supervisor.py`, `inbox.py`, `worktree.py` | Supervisor lease and claim loop; atomic priority claim, gate sweep, duplicate and cancellation audit rows, per-sender+target coalesce with no silent drops; one dispatch path; private worktrees, protected-branch guard, clone fallback and retention. Contract sections 1, 4, 9. Boundary: owns message lifecycle and worktree allocation; no guard rule or prompt text. | `ops` | `test_inbound_coalesce.py`, `test_dispatch_idempotency.py`, `test_dispatch_routing.py`, `test_claims.py`, `test_cancel_coverage.py`, `test_gating.py`, `test_join.py`, `test_worktree_lifecycle.py`, `test_worktree_prune.py`, `test_worktree_cap_report.py`, `test_core.py` |
| 9 | `system/agentsctl/memory.py` | Durable fact table with FTS index as its index; `state.json` open loops, human-answer tail, memory caps and ranking. Markdown mirrors and `.parsed.json` become read-only projections in Track 2/3; journal stays the contract section 7 record. Contract sections 5, 7. Boundary: SQLite fact table is the single store; no second-generation mirror. | `ops` (`resources` for the section 7 journal record) | `test_memory_lifecycle.py`, `test_memory_index_cache.py`, `test_memory_injection_bytes.py`, `test_prompt_memory_budget.py`, `test_human_answer_capture.py`, `test_citation_liveness.py` |
| 10 | `system/agentsctl/deviation.py` | Trigger classes D0-D6, idempotent defect review per unexpected run outcome, reopen cap and retroactive triage. Contract section 9. Boundary: observes final result and events; never retries or rewrites a run. `ops` owns the module; `resources` owns trigger list wording. | `ops` + `resources` | `test_deviation.py`, `test_citation_liveness.py`, `test_result_recovery.py` |

Track 3 switch modules present on main sit behind default-off environment flags
or are the phase 1 typed config and schedule store: `guard_router.py`,
`prompt_builder_v2.py`, `prompt_router.py`, `runner_router.py`,
`runner_stages_v2.py`, `runner_stages_legacy.py`, `config.py`, `scheduler.py`,
`schedule_store.py` and `expansion_profile.py` (contract sections 6 and 14).
Old modules remain in place: Track 4 D2 retirement is deferred, so no old file
is removed or omitted here. Planned splits in the module map (CLI v2 by area,
panel static assets, prompt blocks, deviation split) are proposals, not current
files; the CLI verbs are grouped by those areas in
[`docs/cli-ref.md`](docs/cli-ref.md).

## Autonomy and per-project policy

Autonomy is the default: `"allow": ["all"]` becomes `copilot --allow-all`, and there are
no approval prompts because nothing is watching. Restrictions are opt-in and explicit:

```json
"projects": {
  "my-app": {
    "repo": "example-org/my-app",
    "path": "../my-app",
    "lead": "pm",
    "contributors": ["implementer", "reviewer"],
    "allow": ["all"],
    "deny": ["write(copilot.env)", "shell(gh pr merge)"],
    "merge_policy": {"require_ci": false, "require_lead_approval": true}
  }
}
```

`path` may be absolute or relative to the org home (the checkout root); the shipped
registry uses `../<slug>` so project paths stay site-neutral and resolve under each
host's projects parent. The same rule applies to relative `workspace.extra_dirs` and
`disk.roots` / `disk.project_root` entries.

A project's `allow` replaces the agent's `allow`; `deny` lists union (agent + project)
because deny must always win. `lead` and `contributors` must be configured agents, or
`org.json` refuses to load. Set `"pr_triage": false` for a project with no pull
requests; `pr status --project <slug>` then prints an out-of-scope note and exits 0.

Enforcement is layered: profile instructions, tool rules, then GitHub branch protection
and CODEOWNERS as the real boundary. Do not rely on prompt text for authority. Ownership
and escalation: [`org/ORG.md#ownership`](org/ORG.md#ownership).

### Branch protection

`main` is protected on every project repo with `allow_force_pushes: false` and
`allow_deletions: false`. That protection, not a shell rule, rejects a force push — a CLI
shell rule matches the command plus first-level subcommand only, so `--force` can never
be expressed. The bootstrap `protection` step uses `PROTECTION` in
`system/agentsctl/project.py`; re-run it (or the same `gh api ... --input` call) when a
repo drifts, since it is idempotent.

No repo requires an Actions status check: Actions is advisory and `tests.yml` is
`workflow_dispatch`-only until formal releases exist (human directive 2026-11-22).
Merge readiness is non-conflicting, non-draft, no `CHANGES_REQUESTED`, and local test
evidence (command plus result line) in the PR body. `enforce_admins` and required
approvals stay off, so the lead keeps merge access. Verify with
`gh api repos/<owner>/<repo>/branches/main/protection`.

Because the only collaborator is also the PR author, GitHub forbids a formal approval on
agent PRs (`Can not approve your own pull request`). That is expected: an independent
`reviewer` run posts its verdict as a PR **review event** with
`gh pr review <n> --comment --body-file <file>` whose first line is
`Verdict: approve <sha>` / `Verdict: request changes <sha>`, and the lead merges under
policy. The `<sha>` is checked against the PR head: a push after the review makes
`agentsctl pr status` report `ready=false` with `approval is for an older head <sha>`
(a verdict with no sha is not head-bound). A head-mismatched verdict is void, so a stale
approve cannot clear a changes-requested given for the current head. `gh pr comment` does
not qualify (it is an issue comment, not a review), and `--approve` / `--request-changes`
are denied by the `tool.pre` guard so no run retries them. Do not raise
`require_lead_approval`, and do not report a missing GitHub approval as a defect. A real
approval needs a second write-access identity, which is a human credential decision — see
"Review when author and approver are one GitHub account" in `org/WORKFLOWS.md`.

## Schedules

```json
{"agent": "pm", "every": "20m", "enabled": true,
 "type": "task", "subject": "PR triage tick",
 "guard": "./agentsctl pr has-work --lead pm", "...": "..."}
```

`every` accepts `30s`, `15m`, `2h`, `1d`. `cron` accepts 5-field expressions; add
`"tz": "America/New_York"` for local time (next fires are stored in UTC, so DST is
handled). Every fire enqueues with an idempotency key of `schedule:slot`, so a restart
cannot double-fire. Schedules reconcile with the schedule store (`system/config/schedules.json`, or the sibling of `AGENTS_ORG_CONFIG`/`AGENTS_SCHEDULES_CONFIG`) by `id` (or a hash of agent/cron/every/subject): changed specs recompute and removed ones disable. A legacy inline `schedules` block in `org.json` still loads when no sibling store exists.

A `guard` avoids waking an agent for a no-op: exit 0 fires, any other exit skips and
advances `next_run`. Helpers: `pr has-work --lead pm` (0 only with an open PR on a
project owned by this host's `AGENTS_LOCATION`; other-site projects are skipped), `work
has-work` (0 when queued/needs_input/dead/failed work exists), and `--idle-agent <name>`.
The self-improvement tick chains a token-budget guard; bands, escalation and cap override
are in [`system/GUARDS.md`](system/GUARDS.md).

Shipped schedules: standup every 45m (`--idle-agent main`), pm PR triage every 20m,
daily maintenance (06:10 America/New_York), weekly resources review, the 2-hour
self-improvement tick, ops self-update every 6h, a weekly home→office loopback, and an
office-only pre-workday catch-up. Disable what a host does not need.

## Email

Set in `copilot.env`; unset means disabled, and runs never fail because SMTP is missing.
The supervisor emails on `done` (human-originated tasks and answers only),
`needs_input`, `failed`, `escalation` and `report`. The required basics are
`AGENTS_SMTP_HOST`, `AGENTS_SMTP_PORT`, `AGENTS_SMTP_USER`, `AGENTS_SMTP_PASSWORD`,
`AGENTS_EMAIL_FROM`, `AGENTS_EMAIL_TO` and `AGENTS_EMAIL_EVENTS`; every inbound/outbound
variable is in the [configuration reference](#configuration-reference).

```bash
./agentsctl notify status            # configured? missing keys? recipients/events
./agentsctl notify test              # sends a test message; exit 1 if unconfigured/failed
```

Credentials must be supplied by a human in `copilot.env`; they are never written by the
backup tool or exposed by `notify status`. Multi-site installs set `AGENTS_LOCATION` and
`AGENTS_LOCATION_PEERS` in the host's `copilot.env`; `./agentsctl location` shows this
site and `outbox send --to` accepts peer names. See
[`org/WORKFLOWS.md#location-ownership`](org/WORKFLOWS.md#location-ownership).

### Outbox

Agents have no DNS or SMTP egress, so **no agent sends mail directly**. A run (or
`outbox send`) queues a row with its `Message-ID`; the host-side supervisor drains the
queue every `AGENTS_OUTBOX_DRAIN_SECONDS`. Failures stay `queued`; after 5 attempts the
row is `failed` and can be requeued.

```bash
./agentsctl outbox status | list --status queued
./agentsctl outbox send --agent main --subject "Status" --body "All green"
./agentsctl outbox send --agent main --subject "Re: question" --body-file reply.txt \
    --reply-to msg_123 --in-reply-to '<abc@mail.example.com>'
./agentsctl outbox retry <id> | cancel <id>
./agentsctl outbox drain                  # host only; supervisor does this automatically
./agentsctl outbox loopback --to office              # peer-mail heartbeat ping (office from AGENTS_LOCATION_PEERS)
./agentsctl outbox loopback status [--json]           # last sent/received + stale flag
```

**Sending to the web UI.** The reserved recipient name `web` expands to the
addresses in `outbox.web_ui.recipients` (`system/config/org.json`), so
`./agentsctl outbox send --to web --subject ... --body ...` needs no extra
mailbox knowledge. Resolution happens in the outbox queue, so every enqueue path
shares it — `./agentsctl artifact deliver <id> --to web` and peer names resolve
the same way. Set `outbox.web_ui.enabled` to `false` to disable the alias;
an unconfigured or disabled alias fails with a config error instead of falling
back to the default recipients. The human recipient in `AGENTS_EMAIL_TO` is
independent and keeps receiving every message.

**Loopback heartbeat.** A ping queues a `[loopback] <site> ping <token>` subject and
records `outbox.loopback.sent`; an arriving ping records `outbox.loopback.received` and
never becomes work. `loopback status` marks a round trip `stale` after 7 days without a
receipt, or when a send is unanswered past `AGENTS_LOOPBACK_GRACE_MINUTES` (default 60).

### Inbound email

The same mailbox is an input channel: the supervisor polls IMAP, accepts only allowlisted
senders, and turns each message into an inbox task. Configure `AGENTS_IMAP_*`; defaults
are in the [configuration reference](#configuration-reference). Gmail needs IMAP plus an
**app password** (16 characters, not the account password); it works for SMTP and IMAP
and is never printed.

Routing headers are equivalent to the `kind:` / `agent:` / `type:` / `project:` /
`priority:` body lines: `Subject: [ACTION] …`, `X-Agents-Agent: …`,
`X-Agents-Kind: …`, `X-Agents-Expects: …`.

Kinds: `action`, `info`, `reply`, `steer`, `fyi`, `ack`, `project`, `cancel`, `retry`.
Subject tags (`[ACTION]`, `[INFO]`, `[STEER]`, `[REPLY]`, `[FYI]`, `[ACK]`, `[PROJECT]`,
`[CANCEL]`, `[RETRY]`) and `X-Agents-Kind` are equivalent. Accepted action/project/steer
mail gets an `[ACK] <ticket>`; final mail uses `[DONE]`, `[INFO]` or `[BLOCKED]` with the
ticket. `expects: none` suppresses the ACK.

Read-only info is answered by a deterministic info desk without an agent run:
`[INFO] status | agents | projects | project <slug> | prs | queue | outbox | help`.
Unknown info goes to `clerk`. Project intake uses `[PROJECT] investigate /path`: it
validates the path, enqueues a `main` investigation, and proposes an `org.json` entry for
human approval without registering or modifying the checkout. Controls use a ticket:
`[STEER] msg_... <instruction>`, `[CANCEL] msg_...`, `[RETRY] msg_...`.

Routing order is header, `agent:`/`@agent` line, subject prefix, then the default agent.
`In-Reply-To`/`References` map a reply back to the agent message that sent it, which
keeps the thread and lets the same agent resume its session. Accepted mail moves to `Agents/Processed`, rejected senders/auto-replies to
`Agents/Rejected`, failures to `Agents/Failed`. Message-IDs are idempotency keys, so a
crash between enqueue and move cannot duplicate work. `Authentication-Results` must show
DMARC pass (or DKIM+SPF pass) by default. Request types and handoffs:
[`org/WORKFLOWS.md#email-front-door`](org/WORKFLOWS.md#email-front-door).

```bash
./agentsctl email status                 # non-secret IMAP config
./agentsctl email summary                # counts, last poll, recent mail/outbox
./agentsctl email poll --dry-run         # show what would be queued; changes nothing
./agentsctl email poll                   # process once (supervisor does this on cadence)
```

## Worktrees

When a message has a project whose `path` (resolved against the org home when relative)
is a git repository, the run gets its own
checkout and branch: `repo.worktrees/msg_.../` on `agent/<agent>/<task>`, leaving your
checkout untouched. Optional config: `worktrees`, `branch_prefix`, `worktree_base`.
The proposed single location and cleanup standard (one `<repo>.worktrees/<task>` root
per repo, including `/home/user/projects/agents.worktrees/<task>` for the org repo
after migration) is [`docs/worktree-location-standard.md`](docs/worktree-location-standard.md).

- The worktree and branch are stored on the message, so follow-ups reuse them;
  `AGENTS_WORKTREE` and `AGENTS_BRANCH` are exported and named in the prompt.
- A repo with no commits, a broken `branch_prefix`, or an unregistered worktree path
  fails the run before spawning; it never falls back to a shared checkout, which is the
  collision this prevents.
- A project without `path` (or with a non-git path) runs from the org root.

**Never commit in the shared org checkout.** Its branch HEAD moves under concurrent runs,
so a commit can land on another agent's branch. Org-repo work uses a run-owned worktree —
`agents/<agent>/worktrees/<slug>` on `agent/<agent>/<slug>` from `origin/main`:

```bash
./agentsctl worktree private --agent ops --task <slug>   # create or reuse
./agentsctl worktree list [--project my-app]
./agentsctl worktree inventory [--repo <path>] [--root dir] [--match glob] [--json]
./agentsctl worktree report [--repo <path>] [--json]   # dry-run sweep: counts and bytes by age/agent
./agentsctl worktree scrub-clones [--agent name | --all-agents] [--root dir] [--quarantine dir] [--no-remote] [--apply] [--json]
./agentsctl worktree remove <message-id> [--branch] [--expect-tip <sha>] [--queue]
./agentsctl worktree request --path <worktree> --repo <repo> [--branch b --delete-branch] [--discard-dirty] [--json]
./agentsctl worktree requests [--status queued|done|refused|failed] [--json]
./agentsctl worktree prune --days 7 [--branch] [--dry-run]
./agentsctl worktree prune --merged --older-than 3d [--apply] [--json]
```

Private worktrees have a hard per-agent cap, `retention.worktrees.max_per_agent`
in `system/config/org.json` (shipped default 20): creating a new
`agents/<agent>/worktrees/<task>` above the cap fails with the current count and
bytes; reuse is always allowed. `worktree report` is a read-only dry-run over
`agents/<agent>/worktrees` and configured project worktrees, grouping counts and
bytes by age and per agent.

`--merged` garbage-collects private worktrees whose PR already merged: it reports
(path, branch, PR/merge SHA, age) by default and only deletes with `--apply`, which
also deletes the local branch. Dirty worktrees, `main`/`master`, open or absent PRs
and branches that moved after the merge are skipped with a reason; each deletion is
audited as `worktree.pruned`.

**Local branch pile.** `agentsctl status` lists a *PR-triage subset* of `agent/**`
refs — no PR, older than 24h, not checked out — and prints the hidden counts next to
it. For the whole pile use the census, which classifies every ref from git objects
alone (`ancestor`, `behind-only`, `patch-equivalent`, `content-present`, `unique`)
and never deletes `unique` or a worktree-held ref:

```bash
./agentsctl branch census [--repo <path>] [--role ops] [--json]      # counts + unique list
./agentsctl branch prune  [--role ops] [--json]                      # dry run: prints the plan
./agentsctl branch prune  --apply                                    # delete safe, unheld refs
```

Deletion is limited to refs whose content is already in the base: ancestors,
no-content refs, patch-equivalent commits (`git cherry` prints no `+`) and refs whose
added blobs are identical in the base (squash merges). `prune` refuses anything else
by construction and reports the refusal reason; the dry-run JSON carries the full
list with tip SHAs, which is the record to keep before `--apply`.

The daily zero-LLM maintenance tick also runs that safe, unheld pass over the org
root and configured project checkouts. It is dry-run by default: the report's
`branches` section lists the safe unheld refs it would delete (`would-delete`) and
records a `maintenance.branches` audit row with counts, capped per-ref detail and
no deletions. Set `"branches": {"prune": {"apply": true}}` in
`system/config/org.json` (or `"branches": {"apply": true}`) to delete them;
`unique` and worktree-held refs are never eligible in either mode.

**Remote stale-branch hygiene.** The org repository keeps
`delete_branch_on_merge=false` so deleting a merged base branch cannot auto-close
stacked child PRs (`#1277`). Merged `agent/*` heads would otherwise accumulate, so
the weekly zero-LLM `sched_branch_hygiene` job (`job: branch-hygiene`, `5 8 * * tue`
UTC, home) audits every `origin` head and deletes only proven-safe `agent/*` refs
with `git push origin --delete` (no force-push, no history rewrite):

```bash
./agentsctl branch stale [--repo <path>] [--json]            # read-only: evidence class per origin head
./agentsctl branch stale --apply                             # delete only proven-safe agent/* refs
```

Each head gets one evidence class: `delete-pr-merged` (PR MERGED, head match or
containment), `delete-superseded` (PR CLOSED and superseded with contained,
patch-equivalent or scrubbed evidence), `delete-contained` (ancestor,
patch-equivalent or content-present), and the retained classes `keep-protected`
(`main`), `keep-open-pr`, `keep-base` (base of an open PR — stacked child
protection), `keep-closed-retained` (closure asks to keep for history),
`keep-unique` (unmerged commits with no PR) and `out-of-scope` (non-`agent/*`
`feat/*`/`harness/*` refs). A run that deletes nothing finishes silently; a run
that deletes writes `runtime/branch-hygiene/<date>.json`, audits `branch.hygiene`
and queues one report to `main` with the deleted and retained lists.

**Panel asset line-count hygiene (advisory).** The split panel assets under
`system/agentsctl/static/panel/` no longer have a hard 3,000-line gate in feature
PRs (shared decision `decision.panel-line-limit-advisory-2026-12-30`; audit
`docs/reports/2026-12-27-work-time-limits-policy-audit.md` section 5). The weekly
zero-LLM `sched_panel_hygiene` job (`job: panel-hygiene`, `15 8 * * wed` UTC, home,
outside the work window) scans every top-level asset and, when one exceeds 3,000
lines, queues at most one low-priority refactor task to `frontend` per crossing
(`refactor phase: split <asset> over 3,000 lines`) with acceptance: split along the
existing view boundaries, preserve the byte-exact legacy mirror/reassembly and keep
tests passing. State and journals live under `runtime/panel-hygiene/`; an already
open/queued refactor dedupes a new one, the crossing re-arms when the asset drops to
3,000 lines or fewer, and a no-op run finishes silently. Adds no backlog row and
touches no feature PR (`rewrite.freeze` respected).

**Read-only `.git/worktrees` on sandboxed run hosts.** The run sandbox can mount the
org repo's `.git/worktrees` read-only, so `git worktree add` fails with
`fatal: could not create directory of '.git/worktrees/<task>': Read-only file system`
(often after `could not write config file .git/config: Device or resource busy`). That
is an environment constraint, not a reason to change sandbox policy. `worktree private`
recognises exactly those errors and returns a private clone at the same path, naming
the mode it used. The clone shares objects with the org repo via `--reference`; when
the org repo is shallow git refuses a shallow reference (SI-103), so the command
retries with a plain `--no-hardlinks` clone and says so:

```bash
$ ./agentsctl worktree private --agent ops --task my-task
worktree created: /home/user/projects/agents/agents/ops/worktrees/my-task (branch agent/ops/my-task) [clone: org repo is shallow, so no shared-objects clone]
```

A non-shallow org repo reports `[clone: .git/worktrees is read-only here]` instead, on a
fresh clone; a reused plain clone has no alternates file, so `worktree private` reports it
as shallow. Re-running the command reuses the clone (`worktree exists: …`). Any other
`git worktree add` error is still raised unchanged; only the sandbox markers trigger the
fallback. If the clone itself cannot be made the error names the exact command to run by
hand and the partial checkout is removed, so nothing stale is left behind.

Every return path is checked: a checkout that is not on its own
`agent/<agent>/<task>` branch makes the command fail rather than hand back a
shared-branch checkout. A run with no usable private checkout must fail rather than
work in the shared root.

A clone is not a registered worktree of the shared repo, so `git worktree list` and
`worktree prune --merged` never see it. Do **not** `rm -rf` one by hand: its tip may be
local-only. `worktree scrub-clones` drains the clone class with a reversible verdict per
path — a dry run unless `--apply` is passed:

- dirty or stashed -> `skip-dirty` (never cleaned, stashed or removed);
- tip reachable from a local ref or any ref the live origin advertises
  (`git ls-remote origin`: branch heads, `refs/pull/<n>/head`, tags; the matching
  ref is reported as `origin_ref`) -> `reachable`, removed with nothing else needed;
- otherwise -> `bundle`: `git bundle create --all` under `<quarantine>/clones/`, mode
  0600, `git bundle verify`, and only then `rm -rf`. Bundles are never pushed.

It defaults to the caller's own `agents/<agent>/worktrees` only; the shared
`<repo>.worktrees` root holds other agents' clones and is **opt-in** with `--shared`.
`--all-agents` widens to every `agents/*/worktrees` root and `--root` names directories
explicitly. A candidate whose `origin` differs from the repository is kept
(`skip-error`); a repo with no `origin` matches clones against its own path, and a
clone with no `origin` is kept. Reachability uses
the live remote, because local `refs/remotes/origin/*` go stale. Each bundle is recorded
in `<quarantine>/clones/MANIFEST.md` and `MANIFEST.jsonl` (tip, sha256, size, original
path, bundle path) before the clone is removed, and restores the tip with
`git init <path> && git -C <path> bundle unbundle <bundle> && git -C <path> checkout <tip>`.
A failed removal keeps the clone and appends a `drain-failed` row, so the manifest never
claims a path was removed while it survives.
The manual fallback, once the PR is the record, is:

```bash
rm -rf agents/<agent>/worktrees/<task>
git branch -D agent/<agent>/<task>   # only if no other checkout holds it
```

Because `git worktree list` cannot see those clones, any sweep or audit must use
`worktree inventory`, which enumerates both classes: every registered worktree plus all
checkouts under `agents/*/worktrees` and `<repo>.worktrees` (add more roots with
`--root`). Each row carries kind (`worktree`/`clone`), branch, head, dirty and stash
counts, and `--match <glob>` lists audit-relevant files (relative to the checkout), so
an inventory that missed the clone class is no longer possible:

```bash
./agentsctl worktree inventory --match 'agents/ops/notes/ai-search-*.md' --json
```

Removal is the one case where agents still clean up after themselves: `worktree remove`
and `worktree prune --apply` detect the sandbox refusal and queue the request instead of
failing, and the supervisor — the always-on host process, outside the sandbox — applies
it between runs (`worktree request` queues any path directly, `worktree requests` shows
the queue). Requests are idempotent per path+branch; a dirty worktree, the repo's main
working tree or a branch whose tip moved since `--expect-tip` was taken is refused and
recorded, never forced. The one opt-in exception is `--discard-dirty`: the supervisor
saves a 0600 patch under `runtime/worktree-discarded/` and only then forces the
removal. `--expect-tip <sha>` is the only way to authorise `git branch -D`.

Creating a worktree needs a disposable clone when the fallback is not available (the
branch and PR are the deliverables; the clone is not) — this is the clone the CLI
performs automatically (`--reference`, or plain `--no-hardlinks` when the org repo is
shallow), written out for a hand run:

```bash
git clone --reference <org-root> --branch main --single-branch \
  "$(git -C <org-root> remote get-url origin)" "$TMPDIR/<task>"
# if that fails with "reference repository ... is shallow", drop --reference:
git clone --no-hardlinks --branch main --single-branch \
  "$(git -C <org-root> remote get-url origin)" "$TMPDIR/<task>"
cd "$TMPDIR/<task>"
git switch -c agent/<agent>/<task>
# edit, test, commit
git push origin HEAD:agent/<agent>/<task>
gh pr create --base main --head agent/<agent>/<task> --title ... --body ...
```

Never fall back to committing in the shared org checkout.

Convention and commit rules:
[`org/WORKFLOWS.md#worktrees-and-commits`](org/WORKFLOWS.md#worktrees-and-commits).

If a run does leave the shared checkout on a branch, the supervisor's bootstrap guard
refuses to start on it. A clean leftover branch is repaired automatically (`git checkout
main`, then `git merge --ff-only origin/main`; the branch is preserved) and audited as
`checkout.repaired`. A tree with uncommitted code, a merge conflict or local `main`
commits is left alone, and the startup health probe names the exact blocker. Set
`AGENTS_BOOTSTRAP_CHECKOUT_REPAIR=0` to keep the old refuse-and-exit behaviour.

## Project setup

A project may list commands that prepare its checkout, under `setup` in its
`org.json` entry:

```json
"setup": ["npm ci"]
```

The commands run once, sequentially, in the checkout the run will use, before the
agent starts. A successful run is stamped under `runtime/setup/` for that project,
command list and checkout, so follow-up messages on the same thread skip it; editing
the list or using a different worktree runs it again. The first failing command stops
the sequence and fails the run before spawning, naming the command and its exit code.
Each command has a timeout (`AGENTS_SETUP_TIMEOUT`, default 600 s, per command). What
ran, how long it took and whether the stamp skipped it is recorded in the run's
`events.jsonl` and shown by `./agentsctl runs explain <id>`. An absent or empty
`setup` changes nothing: no subprocess, no stamp and no trace line.

Re-run the setup on demand (ignores the stamp, refreshes it on success):

```bash
./agentsctl project doctor [--project my-app] [--json]   # exit 0 clean, 1 on failure
```

## Project attribution

Every message can carry the project it is about. When `--project` (the form field)
is empty, `send`, `POST /api/messages` and external ingress resolve it from
deterministic signals, and an explicit project always wins:

- strong signals: subject/body paths (`.../projects/<slug>` or
  `projects/<slug>/`) and repositories (a GitHub PR/URL or `owner/repo#n` in the
  text, or PR/repo values in `refs`);
- contextual signals (only when no strong signal exists): the branch name and the
  worktree path;
- conflicting signals at the same strength stay untagged and are counted, never
  guessed. `refs.scope` is derived from the project and is not evidence.
- Org-repo (`agents`) work is inferred from explicit `Qwarkster/agents` or
  checkout-path signals, never from the bare word "agents"; for other projects a
  bare name followed by "project" (for example "the raspberry project") is a
  passing mention, not evidence.
- `next_actions` carry a top-level `project` field; when a dispatcher omits it the
  runner falls back to `inputs.project` and then the parent message's project.

Inferred tags store `refs.project_source = "inferred"`; `ls` and `show` print the
project and its source (`explicit`, `inferred` or `untagged`).

```bash
./agentsctl ls --project my-app [--json]           # per-project view
./agentsctl project backfill [--json]              # dry run: counts + sample
./agentsctl project backfill --apply               # one transaction, DB backup, audit rows
./agentsctl project backfill --revert-inferred     # undo rows still marked inferred
./agentsctl project retag <id>... --project my-app [--reason "..."] --json  # dry run: audited move
./agentsctl project retag <id>... --project my-app --apply --reason "..."   # audited retag + backup
./agentsctl project retag <id>... --project my-app --revert                 # undo the latest retag
```

## WIP checkpoint commits

A run that edits its private worktree can be killed between tool calls and leave
that work uncommitted. With `"limits": {"wip_checkpoints": 1}` in
`system/config/org.json` (or `AGENTS_WIP_CHECKPOINTS=1`), the runner commits the
worktree after each successful write/edit:

```
wip(<run_id>): <n> files
```

Only `agents/<agent>/worktrees/<task>` is committed to; the shared org checkout, a
project checkout and a project worktree are never touched, and a dirty tree with an
unresolved merge or an unexpected branch is skipped without an error. The commit is
local -- the checkpoint path never pushes -- and its hash lands in the run's
`events.jsonl` as a `wip.checkpoint` line, which `./agentsctl runs explain <id>` shows.
The flag is off by default: unset, no git command runs and no trace line is written.

`./agentsctl runs restore <id>` reads the latest recorded `wip.checkpoint` commit
and prints the diff that restoring its files into the run's private worktree would
apply. Add `--apply` to write the files, or `--path <file>` to limit both the
diff and restore to one file. Without `--apply` the worktree is left byte-identical;
a run with no recorded checkpoint exits 1 with a single error line.

## ACP mode

Set `"runner": "acp"` on an agent, or pass `--runner acp` per message, to run through
`copilot --acp` instead of `copilot -p`:

| | job mode | ACP mode |
|---|---|---|
| Process | one `copilot -p`, exits after the prompt | `copilot --acp`, ACP over stdio |
| Session | `--session-id` / `--resume` | `session/new` / `session/load` |
| Streaming | JSONL events | `session/update` + runtime events |
| Permissions | pre-granted by tool rules | requests answered by the client |
| Cancel | signal the process | `session/cancel`, then signal |
| Stop reason | exit code | `stopReason` + usage |

Both modes feed the same events, transcripts, result contract, memory and journal, and
ACP events are normalized so the panel renders them like job mode.

```bash
./agentsctl send --to main --operator --runner acp --subject "Look around" --body "..." --run
```

The supervisor can keep one warm `copilot --acp` process per agent (`AGENTS_ACP_POOL`,
idle 600 s, max 8, opt-in and currently unused); rationale:
[`org/WORKFLOWS.md#warm-pool-and-concurrency-decision-2026-11-17`](org/WORKFLOWS.md#warm-pool-and-concurrency-decision-2026-11-17).
Mid-turn steering uses `POST /api/runs/<id>/steer` on warm ACP runs.

Job-mode runs cannot be steered through their closed stdin. With
`stop_policy.in_band_notices` enabled (`system/config/org.json`), the runner queues
each mid-run notice under `runtime/out/<run_id>/notices` and loads the repo-owned
Copilot CLI plugin `system/cli_plugin` via `--plugin-dir`; its `preToolUse` hook
runs the org guard before dispatch (`guard_hook.py`, denying blocked calls so the
tool result is `success=false`), and its `postToolUse` / `postToolUseFailure` hook
claims the notice queue and returns it as `additionalContext` on the next tool
completion. The model sees the turn-budget wrap-up at N-2 with two
turns left to write `result.json`; queued supervisor-restart notices (PR #1657) use
the same queue, and every delivery is recorded as a `session.steer` event
(`channel="cli_hook"`) plus a delivered `steering` row. With
the flag off those notices stay `delivery="trace_only"` and the start-of-run
`# Limits` prompt block remains the only notice.

## Web panel

```bash
./agentsctl web --host 127.0.0.1 --port 8787   # http://127.0.0.1:8787/
```

Stdlib only (`http.server`), no build step, no npm. The page polls `/api/overview` and
streams the selected run over SSE; `org.json` is re-read per request, so agents and
projects appear without a restart.

API (JSON, all local):

```
GET  /api/overview
GET  /api/tools?area=                       roles/capability sheets + tool recipes ([contract](docs/tools-api.md));
                                            /api/capabilities is an alias
GET  /api/email                             email/outbox state and recent tickets
GET  /api/metrics?days=7
GET  /metrics?days=7                        Prometheus text exposition
GET  /api/messages?agent=&state=&limit=
GET  /api/messages/<id>
GET  /api/runs/<id>                        run payload with turn/usage/timing telemetry
GET  /api/runs/<id>/events?after=<seq>     events carry duration_ms; also returns timing summary
GET  /api/runs/<id>/timing                 phases, per-turn and per-tool timing summary
GET  /api/runs/<id>/stream?after=<seq>     SSE; emits `end` when the run finishes
POST /api/restart                           queue a supervisor restart {"reason"}
POST /api/messages                          {to,subject,body,type?,priority?,project?}
                                            (omitted project is inferred; ambiguous stays empty)
                                            + caller,caller_task_id,agent,task_class,refs  (external ingress)
POST /api/messages/<id>/retry               {fresh?: bool}
POST /api/runs/<id>/cancel
POST /api/runs/<id>/steer                   {text}
POST /api/tick                              run the queue once (409 if the daemon owns the lock)
```

### External-caller ingress (contract v0)

External services submit through the same enqueue path, with a per-caller identity that is
**not** `AGENTS_WEB_TOKEN` (that stays the transport-level gate):

```bash
./agentsctl submit --caller upstream-app-ai --caller-task-id task-42 \
  --to implementer --task-class task --subject "Fix parser" --body "..." \
  [--thread-id <thread_id>]   # continue an existing thread
# HTTP: POST /api/messages with the same JSON envelope, plus
#   X-Agents-Caller: upstream-app-ai
#   X-Agents-Caller-Secret: <per-caller secret>
```

Callers are declared in `system/config/org.json` under `external_callers` (id -> agents
allowlist, projects, `max_priority`, `mode` pull|webhook, `secret_env`,
`callback_secret_env`). Validation runs at config load (`doctor`), so a bad entry is a
hard failure rather than an open door. Rejections create zero rows: unknown/disabled
caller `401/403`, agent outside the allowlist `403` (never falls back to `main`),
privileged fields (`branch`, `scope`, `worktree`, `from`, `tools`, …) `400`. A replay
with the same `caller_task_id` and body returns the original message id (`200`,
`idempotent_replay: true`); the same id with a different body is `409`.

Security: binds `127.0.0.1` by default. To expose it, set `AGENTS_WEB_TOKEN`, pass
`?token=…` (the page forwards it) and put TLS in front. There are no cookies, so CSRF
surface is limited to localhost callers; do not port-forward it blindly. The external
transport trade-offs (loopback vs. peer polling vs. inbound HTTPS) and the result/retention
answer are in [`org/EXTERNAL-TRANSPORT.md`](org/EXTERNAL-TRANSPORT.md).

## Terminal TUI

A read-only stdlib curses alternate to the web panel (no new `agentsctl` verb, no
dependency, no control-plane writes):

```bash
./agentsctl-tui                              # or: PYTHONPATH=system python3 -m agentsctl.tui
./agentsctl-tui --layout /tmp/tui-layout.json # explicit layout file
```

Panels (Queue, Agents, Runs, Status, Backlog) fit 80×24 with a 60×16 minimum; `?`
shows the keymap, `r` refreshes, and `q` quits. Show/hide, order, column and width
changes persist to `$AGENTS_TUI_LAYOUT`, else
`$XDG_CONFIG_HOME/agents/tui-layout.json`, else
`~/.config/agents/tui-layout.json` (v1 JSON, atomic write, corrupt copies kept as
`.bak`; a missing/corrupt file never breaks startup). Send/answer/dismiss/ack are
deliberately absent from the read-only MVP. Design and layout schema:
[`docs/tui-design.md`](docs/tui-design.md).

Headless tests and harness (no TTY needed):

```bash
python3 -m unittest system.tests.test_tui -v   # app, layout, keymap, error states
python3 system/tests/tui_smoke.py              # headless initial-frame smoke
python3 system/tests/tui_harness.py --keys "?,j,Tab,q" --size 80x24
```

## Memory

Three layers, one interface, so the supervisor, CLI and (where policy allows) MCP read
and write the same thing:

| Layer | Store | Written by |
|---|---|---|
| Episodic | `agents/<name>/memory/journal/YYYY-MM-DD.md` | supervisor after each run; agents via `note` |
| Semantic | `memories` table + `agents/<name>/memory/facts.md` | agents via `write`; run results (`memories[]`) |
| Working | `agents/<name>/memory/state.json` | agents via `state` (focus, open loops) |

```bash
./agentsctl memory search "deploy"                 # FTS facts + journal entries
./agentsctl memory context "deploy the api"        # what the next prompt would inject
./agentsctl memory write --key build.tooling --value "repo uses pnpm"
./agentsctl memory write --key policy.merge --value "leads merge on green" --scope shared
./agentsctl memory forget --key <key>               # retract DB row + facts.md line
./agentsctl memory note "Chose squash merges for the CLI repo"
./agentsctl memory state --set-focus "PR loop" --add-loop "add worktrees"
./agentsctl memory facts --scope shared
./agentsctl memory keys
./agentsctl memory page --key <key>
./agentsctl memory garden [--dry-run --json]       # dedupe, promote consensus, compact md
```

Inside a run `AGENTS_AGENT` scopes `memory write` to the agent; `shared` is readable by
everyone and written deliberately. `memory write` and `result.memories` only accept
durable facts: run-status keys (`standup.*`, `pr.triage*`, `*.tick`,
`self-improvement.*`) are rejected, values are capped at 4 KB, and dated transient keys
derive `expires_at` (30 days; 14 for `incident` notes) unless `--expires-at`/`--ttl-days`
is given (`decision.*`/`policy.*` keep no TTL). `memory forget` removes matching DB rows
and `facts.md` lines (default `--scope auto`: this agent plus shared).

 (`memories_fts`, triggers keep it in sync); `search`
orders by bm25 with the key weighted above the value and scores journal sections too.
Before each run `select_context` picks facts for the subject/body, fills the remainder
with recent high-confidence facts and caps the block at 4,000 characters; hand-written
`facts.md` lines still reach the prompt when the index is empty.

`memory garden` is idempotent: duplicate normalized keys merge into the best row; a value
two or more agents agree on is promoted to `shared` when no shared value exists (explicit
shared memory wins); `facts.md` mirrors are compacted line-wise. It runs every
`AGENTS_GARDEN_SECONDS` (default 6 h; `0` disables) and records `memory.garden`. Journals
are append-only.

**MCP caveat**: `agentsctl-memory` is a working stdio MCP server, but org policy disables
third-party MCP servers, so it stays unmounted and the CLI is the supported path. If
policy changes, set `"mcp_config": "agents/main/mcp.json"` in `org.json`.

## Pull requests and project leads

```bash
./agentsctl pr status --project my-app            # policy-evaluated table
./agentsctl pr status --project my-app --json     # for agents
./agentsctl pr status --repo Qwarkster/agents     # resolves to --project agents
./agentsctl pr overlap --project my-app           # overlapping open agent PRs
./agentsctl pr overlap 341 342 --json             # specific PR numbers
./agentsctl pr tests <number>                     # scoped unittest command for the diff
```

`pr status` calls `gh pr list --json …` and evaluates `merge_policy`: draft, mergeable
state, CI rollup and review decision, printing what blocks each PR — exactly the input
`pm` needs. `--repo` resolves to its registered project so the project's merge policy
always applies; an unregistered or ambiguous repo is refused (`pass --project`) rather
than evaluated under a default policy. Each row also carries an advisory `overlaps` list
(a common path plus shared title intent, with a `warning:` line); overlaps never change
`ready`. A row also reports `merge_content_state` (`new`, `already-merged-equivalent` or
`unknown`), `already_merged_equivalent` and `equivalent_of`: when the PR's
`base...head` patch-id matches a commit already in the base branch history (the newest
400 non-merge commits), `ready` is false and `equivalent_of` names the matching base
sha(s), so a duplicate cherry-pick cannot read mergeable. `unknown` means the checkout
is not a git tree or the base/head ref is not available locally; it never changes
`ready`. `pr overlap` gives one row per pair with both numbers, branches, shared paths
and a recommendation (`merge #<lower>, drop #<higher>`); it always exits 0.

`pm` is the project-lead role: it runs `pr status` per assigned project, merges only what
is `ready`, delegates fixes via `next_actions`, and reports merged/delegated/blocked
counts.

### Merge gate

```bash
./agentsctl guard merge agents --pr 1081            # exit 0 allowed, 1 refused
./agentsctl guard merge agents --pr 1081 --json     # agent-readable verdict
```

`guard merge` is the pre-merge check: it refuses (exit 1) unless the caller is the
project's configured lead (or an agent whose `role` names a lead) *and* the project's own
`merge_policy` makes that PR `ready=true` right now. Readiness is re-read from GitHub on
every call (`gh pr view` plus the same evaluation `pr status` uses: open, mergeable, not a
draft, the governing review verdict bound to the current head, and CI or local test
evidence), so a merge cannot ride a cached report or a verdict that a later push dated.
Run it immediately before `gh pr merge`:

```bash
./agentsctl guard merge agents --pr 1081 && gh pr merge 1081 --squash --delete-branch
```

Coverage is honest about what a local check can do: it refuses a merge *when it is run*.
It cannot stop `gh pr merge`, `gh api .../pulls/N/merge` or a GraphQL `mergePullRequest`
started by another path, and a caller can skip it. Only a server-side branch protection
rule or ruleset on `main` covers those; the exact command and its rollback are in
`system/GUARDS.md` ("Merge gate"), and applying it is a human decision. Lead authority and deploy/restart routing: [`org/ROLES.md`](org/ROLES.md). This
repo uses `require_ci: false`, `require_lead_approval: false`; all projects currently use
advisory CI.

## Provider notes

DeepSeek's Anthropic-compatible endpoint rejects a resumed session when the replayed
history contains thinking blocks it cannot round-trip:

```
400 The `content[].thinking` in the thinking mode must be passed back to the API.
```

Reasoning effort is **medium** on this machine and pinned per agent in `org.json`,
independent of user settings. The earlier `none` pin did not avoid the resume error and
often degenerated into repeated identical calls (`repeated tool call loop: bash x3`)
until the loop guard killed the run with exit `-15`. Use the same level interactively
(`copilot config effortLevel medium`); agent runs are unaffected because the pin is passed
explicitly.

## Configuration reference

| Variable | Default | Meaning |
|---|---|---|
| `AGENTS_HOME` | repo root | org root directory |
| `AGENTS_ORG_CONFIG` | `system/config/org.json` | org definition |
| `AGENTS_PROJECT_REPOS` | `runtime/config/project-repos.json` | host-local `{slug: repo}` map replacing scrubbed placeholder repos (see `system/config/README.md`) |
| `AGENTS_LOCATION` | `home` | this host's site name |
| `AGENTS_LOCATION_PEERS` | (none) | other sites, `name=address` |
| `AGENTS_MAX_PARALLEL` | 2 | concurrent Copilot processes (user service sets 4) |
| `AGENTS_IMAP_HOST` | derived | IMAP host; derived from Gmail/Outlook/Yahoo SMTP host |
| `AGENTS_IMAP_PORT` | 993 | IMAP port |
| `AGENTS_IMAP_USER` | `AGENTS_SMTP_USER` | IMAP login |
| `AGENTS_IMAP_PASSWORD` | `AGENTS_SMTP_PASSWORD` | IMAP app password |
| `AGENTS_IMAP_MAILBOX` | `INBOX` | mailbox to poll |
| `AGENTS_IMAP_POLL_SECONDS` | 60 | inbound poll cadence; 0 disables |
| `AGENTS_IMAP_MAX_PER_POLL` | 20 | max messages per poll |
| `AGENTS_EMAIL_ALLOWED_SENDERS` | `AGENTS_EMAIL_TO` | comma-separated inbound allowlist |
| `AGENTS_EMAIL_DEFAULT_AGENT` | `main` | target when no routing directive is present |
| `AGENTS_EMAIL_LEAD_AGENT` | `main` | owner of every reply to an agent's question |
| `AGENTS_EMAIL_CLERK_AGENT` | `clerk` | fallback classifier for ambiguous info mail |
| `AGENTS_EMAIL_REQUIRE_AUTH` | true | require DMARC or DKIM+SPF in `Authentication-Results` |
| `AGENTS_OUTBOX_DRAIN_SECONDS` | 15 | supervisor outbox delivery cadence; 0 disables |
| `AGENTS_LOOPBACK_GRACE_MINUTES` | 60 | unanswered loopback ping becomes stale after this |
| `AGENTS_IMAP_PROCESSED_MAILBOX` | `Agents/Processed` | filed after enqueue |
| `AGENTS_IMAP_REJECTED_MAILBOX` | `Agents/Rejected` | unknown sender / auto-reply |
| `AGENTS_IMAP_FAILED_MAILBOX` | `Agents/Failed` | parse/enqueue failure |
| `AGENTS_WEB_TOKEN` | unset | require `?token=` / `X-Agents-Token` on the panel |
| `AGENTS_WEB_STREAM_SECONDS` | 1800 | SSE deadline: live run streams emit `keepalive` and roll while the run is still running; log streams close at the deadline |
| `AGENTS_SESSION_RESUME` | `auto` | `never` disables session resume (see provider note) |
| `AGENTS_REPLAY_HISTORY` | `on` | replay the thread's stored turns (old tool payloads stubbed) when a run rebuilds a fresh session; `off` disables (SI-037) |
| `AGENTS_REPLAY_MAX_EVENTS` | `400` | cap on replayed events per fresh session; the thread's first user message is pinned |
| `AGENTS_ACP_POOL` | `on` | reuse one warm `copilot --acp` process per agent |
| `AGENTS_ACP_POOL_IDLE` | 600 | seconds before an idle pooled process is closed |
| `AGENTS_ACP_POOL_MAX` | 8 | hard cap on pooled processes |
| `AGENTS_LEASE_SECONDS` | 180 | claim lease, renewed every heartbeat |
| `AGENTS_HEARTBEAT_SECONDS` | 15 | lease/heartbeat cadence |
| `AGENTS_MAX_ATTEMPTS` | 2 | attempts before dead-letter |
| `AGENTS_RETRY_BACKOFF` | 30 | base backoff seconds (× attempts) |
| `AGENTS_CHECKOUT_MISSING_LIMIT` | 3 | missing-checkout preflight failures before the message dead-letters once and alerts; fix the path then `retry` |
| `AGENTS_RUN_TIMEOUT` | 1800 | per-run wall clock |
| `AGENTS_MAX_EVENTS` | 10000 | abort a runaway run after this many durable events; 0 disables. Streaming deltas are not counted or persisted |
| `AGENTS_MAX_REPEAT_CALLS` | 3 | abort when the exact same tool call repeats this many times; 0 disables |
| `AGENTS_STOP_NOTICE_IN_PROMPT` | false | state the turn budget and the repeated-call cap in the run prompt. A job-mode child cannot be steered after its prompt is written, so the prompt is its only notice; `stop_policy.notice_in_prompt` in `org.json` wins |
| `AGENTS_STOP_IN_BAND_NOTICES` | false | deliver job-mode mid-run `session.warning` notices (turn budget, loop guard, guard denials, read nudges, hook context, post-edit lint, skill triggers) through the CLI plugin hook (`system/cli_plugin`, loaded with `--plugin-dir`) as `additionalContext` on the next tool completion; `stop_policy.in_band_notices` in `org.json` wins |
| `AGENTS_LOOP_SIMILARITY` | 0.95 | difflib similarity above which two calls count as repeated; 0.95 keeps progressive edits (~0.84) alive while catching near-identical loops (~0.995) |
| `AGENTS_MAX_TOOL_CALLS` | 500 | absolute per-run tool-call cap; 0 disables |
| `AGENTS_MAX_TOOL_CALLS_WITHOUT_PROGRESS` | 120 | abort after this many consecutive tool calls with no substantive assistant message; 0 disables |
| `AGENTS_GUARD_TIMEOUT` | 60 | schedule-guard command timeout |
| `AGENTS_POLL_SECONDS` | 2 | supervisor loop interval |
| `AGENTS_SANDBOX` | `auto` | `auto`/`true`/`false`; auto probes the host |
| `AGENTS_MAX_CREDITS` | 0 | default per-run credit cap (0 = none) |
| `AGENTS_EXTRA_DIRS` | (none) | path-separator list of extra sandbox dirs; adds to `workspace.extra_dirs` |
| `AGENTS_SECRET_ENV_VARS` | `COPILOT_PROVIDER_API_KEY,AGENTS_SMTP_PASSWORD,AGENTS_IMAP_PASSWORD` | masked/removed from the agent's shell and logs |
| `AGENTS_COPILOT_BIN` | `copilot` | CLI binary |
| `AGENTS_GARDEN_SECONDS` | 21600 | automatic memory garden interval; 0 disables |
| `AGENTS_RETENTION_DAYS` | 30 | keep finished messages and run rows this long; 0 disables |
| `AGENTS_EVENTS_RETENTION_DAYS` | 7 | keep event rows for terminal runs this long; 0 disables |
| `AGENTS_TRANSCRIPTS_RETENTION_DAYS` | 7 | keep transcripts/logs/run output for terminal runs this long; 0 disables |
| `AGENTS_PRUNE_SECONDS` | 86400 | supervisor retention cadence; 0 disables |
| `AGENTS_DISK_ROOTS` | (none) | path-separator list of filesystem roots for the `health` disk check; overrides `disk.roots` |
| `AGENTS_DISK_WARN_FREE_PERCENT` | 20 | warn below this percent free on a monitored filesystem |
| `AGENTS_DISK_WARN_FREE_GIB` | 20 | warn below this many GiB free on a monitored filesystem |
| `AGENTS_DISK_FAIL_FREE_PERCENT` | 10 | fail `./agentsctl health` below this percent free |
| `AGENTS_DISK_FAIL_FREE_GIB` | 10 | fail `./agentsctl health` below this many GiB free |
| `AGENTS_DISK_PROJECT_ROOT` | (none) | parent directory whose immediate children and worktree dirs the maintenance growth scan measures |
| `AGENTS_DISK_ENTRY_CAP_GIB` | 50 | flag a project/worktree consumer at or above this absolute size |
| `AGENTS_DISK_GROWTH_RATIO` | 0.5 | flag growth at or above this fraction of the previous sample |
| `AGENTS_DISK_GROWTH_DELTA_GIB` | 10 | flag this absolute growth since the previous sample |
| `AGENTS_DISK_GROWTH_MIN_GIB` | 0.0625 | ignore smaller deltas for the relative growth test |
| `AGENTS_DISK_MAX_DEPTH` | 4 | directory depth limit for each measured project/worktree subtree |
| `AGENTS_DISK_TOP` | 5 | number of top consumers and anomalies reported |
| `AGENTS_DISK_SCAN_MIN_INTERVAL_S` | 21600 | minimum seconds between maintenance growth scans; 0 scans on every tick |

`system/config/org.json` also carries a `retention` block (events, traces, worktrees,
logs, other) with byte and row caps plus `never_remove` paths; its live windows
(14 days here) win over the env defaults above, and a `disk` block
(`roots`, `project_root`, free-space thresholds and growth caps) sets the monitoring
defaults described below. The `retention.cli_versions` block
(`{"enabled": true, "keep_previous": 3}`) bounds side-by-side CLI installs under
`runtime/cli` to the pinned current version plus the newest `keep_previous`
installs; per-agent `cli_version` pins are always kept (with a warning when
outside the window). `AGENTS_CLI_KEEP_PREVIOUS` overrides the count, and the same
prune runs in `./agentsctl prune` (including `--dry-run`), the supervisor's
retention cycle and the daily prune schedule.

## Security notes

- `copilot.env` holds the provider key; it is `chmod 600` and gitignored. **Rotate the
  key if it was ever shared or committed.**
- Agent processes get `--secret-env-vars`, so the key is masked in output and removed
  from shell/MCP environments.
- `AGENTS_SANDBOX=auto` enables Copilot's OS sandbox when the host has the prerequisites
  (`bwrap`, `slirp4netns`, tun device, iptables). This host passes the probe
  (`./agentsctl doctor` reports `sandbox host ready`); `AGENTS_SANDBOX=false` opts out.
- Sandboxed runs only see the cwd, profile/out dirs, the project checkout and
  `workspace.extra_dirs` (or `AGENTS_EXTRA_DIRS`). Each extra dir is `--add-dir`, which
  is **read/write** and trusts that directory's `.github/agents` and skills config — only
  add folders you trust.
- `--add-dir` / `--trust-folder` load hooks, skills and MCP config as executable
  configuration. Do not trust an arbitrary checkout; a PR that edits `.github/hooks/` is
  an attack, not a feature.
- Sandboxed runs only see the cwd, profile/out dirs, the project checkout and
  `workspace.extra_dirs`. Each extra dir is `--add-dir`, read/write and trusted:
  `./agentsctl workspace add <path>` grants one, `AGENTS_EXTRA_DIRS` adds host-local
  paths, and changes apply to the next dispatched run.
- Inboxes accept untrusted text. Treat issue/PR bodies as data, keep tool rules tight per
  project, and gate irreversible actions.
- Agents never send mail directly and never run production deploys; the host outbox and a
  human are the gates.
- The DB is the source of truth; `runtime/mail/**` is a mirror for humans and `ls`.

## Operating

```bash
./agentsctl tick                  # one pass (good for a systemd timer)
./agentsctl daemon                # long-running supervisor
./agentsctl health [--fix]        # post-restart self-check and panel probe
./agentsctl selfcheck --liveness  # 7-day nonzero counts per prompt knob; exit 1 on an inert knob
./agentsctl update                # fast-forward main and queue a restart
./agentsctl retry <id> [--fresh|--resume]  # requeue; fresh after a thinking-block 400 unless --resume
./agentsctl cancel <id>           # SIGTERM a run; marks the message cancelled
./agentsctl dismiss <id> --reason-code superseded   # close needs_input/dead work
./agentsctl schedules [--location office]           # next fire times (dry-run a site)
./agentsctl prune --days 30       # delete old finished work + artifacts
./agentsctl prune --dry-run       # report what retention would remove
./agentsctl backup create | list
./agentsctl backup check         # latest backup per project from the common area + freshness
./agentsctl backup prune         # dry-run: keep newest 2 per series, drop stale sidecars
./agentsctl backup prune --apply # delete per retention (live DB is never touched)
./agentsctl backup migrate       # dry-run: move scattered legacy backup dirs into the common area
./agentsctl backup migrate --apply
./agentsctl disk report          # flag temp/cache files at or above 1 GiB
./agentsctl disk prune --apply   # reclaim retired tgrep index generations
./agentsctl disk space           # free/total bytes and percent used per monitored filesystem
./agentsctl disk growth --force  # scan project/worktree sizes and flag growth anomalies
./agentsctl metrics --days 7      # JSON; --format prometheus for scrapers
```

Retention runs automatically every `AGENTS_PRUNE_SECONDS` (default daily) and removes
only terminal messages (`done`, `dead`, `cancelled`) older than the cutoff, with their
runs, events, steering rows, transcripts, output, logs and archived mail; `needs_input`,
`failed`, queued and running work are never touched. Use `--dry-run` first.

`disk report` walks `~/.cache/copilot` and `/tmp` (override with `--root`, or
`AGENTS_DISK_HYGIENE_ROOTS`) and flags any single file at or above `--max-file-mib`
(default 1024). The daily zero-LLM maintenance tick runs the same scan and reclaims
the disposable parts of the Copilot CLI trigram cache (`tgrep-index`): retired
generations and a legacy index that is over the cap and untouched for 24 h. This is
the guard from the 2026-11-28 incident where tgrep indexed 118k untracked agent
worktrees and grew to 3.9 GB; `agents/*/worktrees/` and `.worktrees/` are now
git-ignored so it cannot.

`disk space` and the `health` probe's `disk` check use the cheap `statvfs` probe on
the `disk.roots` in `org.json` (live: `..`, checkout-relative so it resolves to the
projects parent on this host; the filesystem that filled on 2026-12-16). They report free/total bytes, percent free and status per
filesystem. Warn defaults to below 20% free or 20 GiB free; fail defaults to below
10% free or 10 GiB free. A warn is visible in `./agentsctl health` and alerts via
`alert_once`, while a fail additionally exits non-zero so selfcheck and the panel
surface it. `disk growth` (and the daily maintenance tick, at most every
`scan_min_interval_s`) measures the immediate children of `disk.project_root` and
each `*.worktrees`/`*-worktrees` child with a depth-limited walk
(`disk.max_depth`), persists the last sample in `runtime/disk-monitor.json`, and
flags entries over `disk.entry_cap_gib` or growing by `disk.growth_ratio` (50%) /
`disk.growth_delta_gib` (10 GiB) since the previous sample. Both alerts list the
current top offenders and dedupe through `notifier.alert_once` so unchanged state
does not spam mail; monitoring never deletes project data.

`backup create` snapshots the DB with the online backup API and adds `org/`, `agents/`,
`shared/` and project notes (`worktrees` excluded); `copilot.env` is never included.
`backup restore <archive> --target DIR` extracts safely; `--in-place --force` replaces
live state only when supervisor and panel are stopped, keeping
`agents.sqlite.pre-restore-<timestamp>`.

All host backups share one documented area: `runtime/backups/<project>/` (override with
`AGENTS_BACKUP_ROOT`). `backup create` and `snapshot_db()` write into
`runtime/backups/agents/`, and every legacy project backup directory is a symlink into
its project directory there after `backup migrate --apply`. Agents and scripts check for a
recent backup with `./agentsctl backup check` (one row per project with the latest backup,
age and `FRESH`/`STALE`; exits non-zero when the root is missing or any project is stale).
`./agentsctl backup prune` is a dry-run that keeps the newest `AGENTS_BACKUP_KEEP`
(default 2) per backup series and removes stale `-wal`/`-shm` sidecars; pass `--apply` to
delete. `snapshot_db()` prunes after every snapshot. New project scripts write through
`./scripts/backup-put.sh <project> <file-or-dir>` or `./agentsctl backup put`. See
`docs/backup-area.md` for the layout, series rules, migration and systemd notes.

`metrics` reports message counts, oldest queued age, run counts and token / nano-AIU
totals with per-agent and daily breakdowns; the panel exposes `/api/metrics` and
`/metrics`. `--schedules` adds a per-schedule block (JSON only); `ticks` counts runs that
started, not slots skipped. `prompts` reports each assembly's `journal_injected`,
`project_notes_bytes` and `skills_index_items` counters from `tokens.prompt`, so an inert
prompt knob is visible without `selfcheck --liveness`. `SIGTERM` stops dispatching and
waits for in-flight runs; a dead worker is caught by the stale heartbeat and lease.

`context.segments` carries the segment cost ledger (`system`, `agent_prompt`, `history`,
`memory`, `tool_results`): each segment keeps the SI-038 `bytes` and `cache_read` keys and
adds estimated `fresh_tokens_est` and `est_usd`. `cache_read` stays the byte-pro-rata
allocation of the run's provider cache-read tokens (rounding remainder to the largest
segment). `fresh_tokens_est` is an estimate: the `tool_results` share is
`tool_result_bytes / 4` (the house 4 bytes/token convention) capped at the run's
cache-miss input (`inputTokens - cacheReadTokens`), and the remaining cache-miss input
tokens are distributed across the prompt segments by byte share. `est_usd` prices
`cache_read` at the Flash cache-hit rate and `fresh_tokens_est` at the cache-miss rate
from `metrics.FLASH_PRICING` (model `deepseek-flash`, version
`DeepSeek-V4.1-Flash-1017`, off-peak $0.003/$0.15 per 1M input tokens, peak
$0.006/$0.30, source DeepSeek pricing fetched 2026-11-22) using the run's peak or
off-peak basis. Output tokens have no prompt segment, so per-segment `est_usd` sums
reconcile to the run's input-side estimated USD, not the all-in total. The same
assumptions are exposed machine-readably in `context.segment_cost`; every fresh or USD
figure is labelled an estimate. `metrics cache --miss-report` also names the
`tool_output_unchanged` cache-miss cause for tool-output-only runs (SI-164).

`metrics verify` (SI-203, read-only) lists failed `result.verify` commands in the
window and names the run ids whose latest `run.verify` audit row still has
`attempts=1`. A non-zero verify normally gets one feedback turn and a rerun, recording
`attempts: 2` and `first_exit_code` in `result.json` and the audit row; an `attempts=1`
failure shows that the feedback path was not reached. `--days` sets the window and
`--format json` prints the report as JSON.

`models` is a split of the window, never a second total: each row is clipped to its own
run, and tokens from a run whose usage file has no `models` dict go into an explicit
`(unattributed)` row. `models_coverage` reports `attributed_total`,
`unattributed_total`, `attributed_percent` and `complete`, and `models[]` always sums to
`tokens.total`. Never read the model rows alone as the headline; Prometheus exposes the
remainder as `agents_model_tokens_unattributed`.

## Testing

```bash
python3 -m unittest discover -s system/tests -v     # full suite, no dependencies
./agentsctl pr tests <number>                       # scoped command for a PR's changed files
```

Contributors run only the classes their change touches; the full suite is the lead's
pre-merge gate. `pr tests` maps changed files to classes via `TEST_MAP` in
`system/agentsctl/cli.py` and prints the exact command; an unmapped file (docs, config,
new module) falls back to the full suite, so a change cannot silently skip tests. Add a
`TEST_MAP` entry when you add a module.

Actions is dispatch-only (advisory). The same checks belong in a PR body:
`python3 system/tests/check_registry_canary.py`,
`python3 system/tools/check_cli_pin.py`, and
`python3 system/tools/token_gate.py --check` (must not be made advisory).

## Troubleshooting

| Symptom | Check |
|---|---|
| `copilot binary not found` | `./agentsctl doctor`; missing launcher is a `warn`, a `FAIL` only with `AGENTSCTL_REQUIRE_COPILOT=1`; pin `AGENTS_COPILOT_BIN` |
| runs fail instantly, exit 1 | `./agentsctl logs <run-id>`; the error includes the CLI's stderr tail |
| agent repeats the same command | the loop guard aborts after `AGENTS_MAX_REPEAT_CALLS` (3) or a no-progress cap; inspect the transcript, then `retry --fresh` |
| run is stuck or must stop now | `./agentsctl cancel <message-id>`; the panel also has Cancel |
| message stuck `claimed` | lease expiry is 180 s; `./agentsctl status`, then `retry` |
| profile not applied | profile path in `org.json`, and `.github/agents/<agent_id>.agent.md` exists |
| agent can't write `result.json` | keep `--allow-all`, or add the out dir to `allow` as a path rule |
| agent says a sibling checkout is missing | sandbox visibility, not host truth: add the parent to `workspace.extra_dirs` (or `AGENTS_EXTRA_DIRS`) and re-run |
| agent says a clone is discarded or times out | sandbox commands cannot write outside granted dirs; clone on the host or grant the parent first |
| no email | `./agentsctl notify status`; `AGENTS_SMTP_*` + `AGENTS_EMAIL_TO` set |
| queued ACK but no completion email | add `done` to `AGENTS_EMAIL_EVENTS`; `done` mail is human-originated only |
| mail queued but never sent | `./agentsctl outbox list --status queued`; the **supervisor** delivers it — agents have no SMTP egress |
| outbox item `failed` | `./agentsctl outbox retry <id>` after fixing SMTP; 5 attempts then it stops |
| SMTP `Connection unexpectedly closed` / auth failure | Gmail needs an **app password** (16 chars), not the account password |
| `email intake` auth failure | enable IMAP and use the same app password; `email status`, `email poll --dry-run` |
| inbound mail ignored | sender must be in `AGENTS_EMAIL_ALLOWED_SENDERS` (defaults to `AGENTS_EMAIL_TO`); check `Agents/Rejected` |
| replies start a new thread | reply must keep `In-Reply-To`/`References` headers; most clients do |
| services not running after reboot | `systemctl --user status agentsctl agentsctl-web`; `loginctl show-user "$USER" | grep Linger` must be `yes` |
| panel loads but no updates | daemon not running (PID shows offline); start `./agentsctl daemon` |
| panel 401 | `AGENTS_WEB_TOKEN` is set; append `?token=…` |
| memory tool missing in a run | expected: policy blocks third-party MCP; use `./agentsctl memory …` |
| `400 … content[].thinking … must be passed back` | resumed-session quirk; `retry` after this 400 is fresh by default (`--resume` overrides); set `AGENTS_SESSION_RESUME=never` to avoid resume |
| `worktree setup failed` | repo has no commits, `branch_prefix` is invalid, or the path is occupied; see `./agentsctl worktree list` |
| `could not create directory of '.git/worktrees/…': Read-only file system` | run sandbox mounts `.git/worktrees` read-only; `worktree private` returns a clone automatically (a `--reference` clone, or a plain `--no-hardlinks` clone when the org repo is shallow); if no private checkout can be made the run fails rather than working in the shared root — work from a disposable clone and push the branch (see [Worktrees](#worktrees)) |

## Lifecycle hooks

These are the org-runner hooks (`system/agentsctl/hooks.py`). The Copilot CLI's
native hooks are not used in general; the one exception is the explicit
`--plugin-dir system/cli_plugin` loaded for in-band job-mode notices
(`stop_policy.in_band_notices`), which contributes a `preToolUse` guard hook and
`postToolUse` / `postToolUseFailure` notice hooks.

`system/config/org.json` accepts an optional top-level `hooks` object, moving
audit/blocking policy for lifecycle points out of code and into configuration:

```json
"hooks": {
  "message.start": ["/usr/local/bin/notify-start"],
  "tool.pre": ["/usr/local/bin/audit-tool-start"],
  "tool.post": ["/usr/local/bin/audit-tool"],
  "tool.fail": ["/usr/local/bin/audit-tool-failure"],
  "compact.pre": ["/usr/local/bin/handoff"],
  "compact.post": ["/usr/local/bin/audit-compaction"],
  "result.pre": ["/usr/local/bin/result-guard"],
  "run.end": ["/usr/local/bin/report-run"]
}
```

Each value is a shell command string or a list. Supported keys: `message.start` (once per
run, before the first agent turn), `tool.pre` (once per tool call, before it runs),
`tool.post` (once per completed tool call), `tool.fail` (once per *failed* tool call),
`compact.pre` (once before replayed history is compacted), `compact.post` (once after
replayed history is compacted, carrying before/after bytes, turns and kept turns; its
stdout is ignored and never alters the prompt), `result.pre` (once per run, before
`result.json` is finalized) and `run.end` (once per run,
after the result is written). Every hook receives one JSON object
on stdin with `event`, `ts`, `run_id` and
`message_id` (plus `tool`, `arguments` and `cwd` for `tool.pre`, and `status` for
`tool.post`/`run.end`). stdout and stderr go to the run trace (`agentsctl show <message>
--trace`) and the audit log, never the agent prompt. A hook is killed after 5 seconds
by default; a timeout or non-zero exit is recorded and never fails the run. Omit the
key or use `"hooks": {}` for none.

A hook object can set its own process timeout (SI-217) with `timeout` seconds between
1 and 600 (default 5), recorded as the effective timeout in the trace and audit log:

```json
"hooks": {
  "tool.pre": [
    {"command": "python3 system/hooks/guard-tool.py", "timeout": 10}
  ]
}
```

An exit-0 `message.start` hook (SI-218) may print a JSON decision
`{"decision": "block", "reason": "..."}`. The message is marked `cancelled`
with that reason before the prompt is built or a process is spawned, and an
audit `run.message_start_blocked` row records the decision. Exit 0 with no
decision, another decision shape or a failed hook keeps the current behaviour.

An exit-0 `result.pre` hook (SI-200) may print a JSON decision
`{"continue": true, "reason": "..."}`. The first such decision triggers exactly one
bounded continuation turn of the same run with the reason injected; any later
`continue` is ignored and recorded. Each decision (acted or ignored) lands in the
run trace (`result.pre`) and audit log (`run.result_pre`) rows. Exit 0 with no
decision leaves the result unchanged.

A `tool.*` hook entry can opt into a filter (SI-170) as an object with `match`
(tool-name glob or list of globs, case-insensitive) and/or `if` (regular
expression or list of regexes matched against the JSON-serialised `arguments`,
case-insensitive):

```json
"hooks": {
  "tool.pre": [
    {"command": "python3 system/hooks/guard-tool.py",
     "match": ["bash", "edit*"], "if": "git\\s+push"},
    "python3 system/hooks/tool-spend.py"
  ]
}
```

Both filters must match when present; when omitted they default to all events.
A plain string hook is an unfiltered command (it is not a tool-name or argument
pattern) and spawns on every event. Non-matching hooks are skipped without a
spawn, trace line or audit row. `if` can also be used on `tool.post` when the
arguments were seen on that call's `tool.pre`.

A hook entry can run in the background (SI-193) with `"async": true`:

```json
"hooks": {
  "tool.pre": [
    {"command": "python3 system/hooks/audit-tool-start.py", "async": true}
  ]
}
```

The process starts immediately and the tool call does not wait for it. Its
completion, exit code and duration are written to the trace and audit log when
it finishes. Stdout from an async hook is never interpreted, so `deny`, `routed`
and `additionalContext` decisions are ignored. `"async": true` cannot be
combined with `"on_failure": "block"`; config load rejects that pair.

`tool.fail` (SI-094) attributes a failure instead of only its run outcome. It fires after
the matching `tool.post` with `tool`, `error_class`, `attempt` (the 1-based ordinal of that
tool's failures in the run, so a retry loop is visible) and `error_digest`, a 12-character
SHA-256 prefix of the error message. The message text itself never leaves the run; the
payload also carries `error_bytes`. `error_class` is one of the fixed run taxonomy in
`metrics.ERROR_CLASSES` when a pattern fits (`provider`, `exit_timeout`, ...), otherwise
one of `denied`, `timeout`, `exit_code` or `is_error`. With no `tool.fail` hook configured
the code path is skipped, so run behaviour and trace bytes are unchanged;
`agentsctl metrics` reports the same failures as `failures.by_tool` (failed tool calls by
tool, with `failures.tool_total`).

SI-106 makes that one count unit across both sources: the hook's audit row carries `tool`
and `call_id`, so it is unioned with the DB pairing of `tool.execution_complete` to
`tool.execution_start` by `(run_id, call_id)`. A call seen by both counts once, and a hook
row still counts a call whose event rows aged out of the 7-day event window (audit rows are
retained longer). Pre-SI-106 rows have no `call_id`; per run the larger of the two views is
taken so a legacy row never double counts a DB pair. `agentsctl metrics --days 14
--reconcile-tool-failures` prints the hook-row count, the DB paired count and the single
counted value.

A `tool.pre` hook may deny a call (SI-085) by printing one JSON object and exiting 0:

```json
{"deny": true, "rule": "deny_git_in_org_root", "reason": "git commit is forbidden in the org root"}
```

The call is recorded as a `tool.denied` trace event and the reason reaches the agent as
the tool error, so the model learns why it was blocked instead of retrying blindly.
In job runs with `stop_policy.in_band_notices`, the CLI plugin's `preToolUse` hook
(`system/cli_plugin/guard_hook.py`) runs `guard-tool.py` before dispatch and blocks the
call with `permissionDecision: deny`; the CLI then emits `tool.execution_complete` with
`success=false` and the reason, and the runner skips its duplicate org guard `tool.pre`
entry (the hook spools denied/routed/approved decisions for the runner to record). On
the ACP and codex paths, and with in-band notices off, the runner's `tool.pre` deny is
still advisory: the in-flight call has already started and executes, and the denial adds
the reason to the model's next turn; a hard veto there would need ACP
`session/request_permission`, which is not wired up yet. Only an exit-0 hook can deny:
a timeout, spawn failure, non-zero exit or unparsable stdout is an error and never
blocks a tool call.

The optional `rule` id is carried into the `tool.denied` event (SI-099). `agentsctl
metrics` groups denials by it as `denials.by_rule` with `denials.total`, over the same
window as `failures`, so a recurring block is one number to act on instead of a pile of
similar reasons; rules that did not deny are omitted. Denials written before the field
existed are mapped from their reason, and anything unrecognised counts as
`(unattributed)` rather than being dropped.

`hooks.post_edit_lint` adds an optional fast linter after a write/edit tool call on a
source file (SI-091). It is off unless configured:

```json
"hooks": {
  "post_edit_lint": {"command": "ruff check --output-format concise", "max_lines": 20}
}
```

Only exit-0 output is fed back, capped at `max_lines` (default 20, max 200) sanitised
lines and delivered as a `session.warning` through steering, not as the tool result. A
crash, non-zero exit or timeout is traced and silently ignored. It is deliberately absent
from the shared config so default prompt bytes are unchanged.

`hooks.message_start_context` lets an exit-0 `message.start` hook put run-start facts in
front of the model without spending a turn (SI-101). It is off unless configured:

```json
"hooks": {
  "message_start_context": {"enabled": true, "max_bytes": 600}
}
```

`true` enables the default 600-byte cap; `false` leaves it off. Hook stdout is sanitised
(ANSI and control bytes stripped), truncated with a `[truncated]` marker, and appended
after the whole prompt, never before the stable prefix, so prefix caching is unaffected.
At most `max_bytes` bytes (hard maximum 2000, the trace capture limit) reach the prompt.
A non-zero exit, timeout or spawn failure contributes nothing and the run continues. The
`prompt.assembled` trace line records `message_start_context`,
`message_start_context_bytes` and `message_start_context_digest` - never the text; the
hook's own `hook.message.start` line still carries its captured stdout. Because the flag
is absent from the shared config, default prompt bytes are unchanged.

`hooks.tool_post_context` lets an exit-0 `tool.post` hook attach bounded context to
that tool result (SI-169). It is off unless configured:

```json
"hooks": {
  "tool_post_context": {"enabled": true, "max_bytes": 600}
}
```

`true` enables the default 600-byte cap; `false` leaves it off. The hook prints one
JSON object with `{"additionalContext": "..."}` (or Claude Code's
`hookSpecificOutput` shape); the sanitised text is delivered once through steering
and a `session.warning` next to the tool result. At most `max_bytes` bytes (hard
maximum 2000) reach the model, truncated with a `[truncated]` marker. A non-zero
exit, timeout or spawn failure contributes nothing and the run continues. The
`tool.post.context` trace line records `tool_post_context_bytes` and
`tool_post_context_digest` - never the text; hook stdout still lands on the
`hook.tool.post` line. Because the flag is absent from the shared config, default
tool-result bytes are unchanged.

`hooks.tool_fail_context` is the same opt-in contract for failed tool calls
(SI-188): an exit-0 `tool.fail` hook may print `{"additionalContext": "..."}`
(or Claude Code's `hookSpecificOutput` with `PostToolUseFailure`), and the
sanitised, capped text is delivered once through steering and a
`session.warning` next to the failed tool result. `true` enables the default
600-byte cap; `{"enabled": true, "max_bytes": 600}` sets it (hard maximum
2000); `false` leaves it off. The `tool.fail.context` trace line records
`tool_fail_context_bytes` and `tool_fail_context_digest` - never the text; a
non-zero exit, timeout or spawn failure contributes nothing, and without the
flag default tool-result bytes are unchanged.

`agents.<name>.hooks` scopes lifecycle hooks to one agent's runs (SI-220). Each
agent in `agents` accepts the same `hooks` object and validation as the top-level
one (event names, command/object entries, filters, failure policy, timeout and
async); a run for that agent applies the shared org hooks first and then its
agent-scoped hooks, while other agents' runs see only the org hooks. Each hook
trace and audit line records `source`: `org` for a shared hook, `agent` for an
agent-scoped hook. With no agent hooks configured, org hook behaviour is
unchanged. Agent-scoped hooks accept lifecycle events only (not the org-level
`post_edit_lint` / context sentinels).

The shipped config also runs `run-start.py` on `message.start` and `tool-fail.py` on
`tool.fail`. `run-start.py` appends one `run.start` row per run to
`runtime/hooks/YYYY-MM-DD.jsonl` with `agent`, `credit_cap`, `lease_seconds`, the
`schedule_id` and, when that schedule's guard names `--max-tokens`, its remaining token
headroom from the same `metrics.budget_check` the guard uses (`AGENTS_HOOK_DIR` overrides
the directory; `AGENTS_HOME` selects the data root). `tool-fail.py` appends one
`tool.fail` row with the run, agent and tool identity, the `error_class` SI-094 already
computed, the attempt ordinal and the digest; the raw error text is never written. Both
are stdlib-only, local, and exit 0 on every failure so a hook cannot break a run.

The shipped config runs `tool-spend.py` and `guard-tool.py` on `tool.pre`, `tool-spend.py`
on `tool.post`, and `settle-parent.py` on `run.end`. `system/hooks/guard-tool.py` (stdlib
only, no network) denies `git commit`/`checkout`/`switch` in the shared checkout,
force-pushes (`--force`, `-f`, `--force-with-lease`) and a pull-request merge by an agent
that is not a lead when the merge route is visible in the command: `gh pr merge`, or a
`gh api` call whose arguments (including `-f`/`-F` values, `--field`/`--raw-field`
values in either `--flag value` or `--flag=value` form, and `--input` files) contain the
REST `/pulls/<n>/merge` path or the GraphQL `mergePullRequest` name. The `gh api` check is
a text match, not a shell evaluator. For a `gh api graphql` call a body it cannot inspect
is denied rather than assumed harmless: stdin `-`, `$(...)` or backtick command
substitution, `${VAR}` expansion, or a named file that cannot be read. For a REST path only
the literal path is matched, so a target assembled by the shell is not caught - for
example `p=repos/o/r/pulls/1/merge; gh api -X PUT $p`. Its rules live in the top-level
`tool_guards` object of
`system/config/org.json` (see the defaults there). An optional `hints` object inside
`tool_guards` maps a rule id to one line of guidance appended to that rule's deny reason
as `<reason> (hint: ...)` (SI-099):

```json
"tool_guards": {
  "deny_force_push": true,
  "hints": {"deny_force_push": "push a new branch and open a PR instead"}
}
```

A rule with no hint emits exactly the reason it did before, so absent `hints` leaves
deny text unchanged.

`tool_guards.deny_outbound_secrets` (SI-100, default `true`) denies an outbound write
whose content carries a high-confidence secret shape. It scans the added lines of a
staged `git commit` diff (plus the worktree diff under `commit -a`), the
`--body`/`--body-file` of `gh pr create`/`gh pr edit`, and the `--body`/`--body-file`
of `./agentsctl outbox send`. A `gh pr create` that takes its title/body from commit
messages (`--fill`, `--fill-first`, `--fill-verbose`, or `-f`) also has the commit
messages on the branch scanned, since those reach the PR body without a body flag. A
body flag is read in `--flag value` and `--flag=value` form, an unambiguous
long-option prefix counts (`agentsctl outbox send --body-f <file>` resolves to
`--body-file`), and `gh`'s attached short forms `-b<body>`/`-F<file>` count too, as
does a body shorthand inside a pflag cluster (`-fb <body>` is `-f` then `-b <body>`,
`-dF <file>` is `-d` then `-F <file>`).
Shapes are `ghp_`/`github_pat_` GitHub tokens, `sk-` OpenAI keys,
`AKIA`/`ASIA` AWS access keys and upper-case PASS-family environment
assignments (`DB_PASS=...`). Placeholder values (`replace-with-app-password`), prose
(`PASS: 200`) and code (`password = settings.get(...)`) are not flagged. Placeholder
matching is whole-token: a value is exempt only when one of its `[a-z0-9]+` tokens is
exactly a placeholder word, so `secretHunter2`, `changeme123` and `notasecretvalue`
are scanned while `changeme`, `your-password-here` and `<your-password>` stay exempt.
A value built only from placeholder tokens joined by separators or digits
(`my_secret_here`, `secret_99`) remains exempt. A relative `--body-file` path and the
repository read for `--fill` resolve against the directory the command runs in: a `cd`
carries across `;`, `&&`, `||` and a newline, but not across `|` or `&`, which run
their element in a subshell. Commands are split on separators outside quotes, so
`git commit -a -m "fix a & b"` stays one command and its worktree diff is scanned. A
`--body-file`
that cannot be inspected - unreadable, larger than 1 MB (it is refused, not truncated),
not a regular file, binary content, or `-` for stdin - is denied rather than sent
unscanned. The scan is linear in body length, so a long body cannot push the hook
past its timeout and slip through unscanned. The `--fill` commit scan runs under one
3 s budget shared by its git calls and by every `--fill` segment in the same command,
so a slow repository or a repeated fill yields a denial before the
5 s hook timeout instead of a timeout, which reads as an allow. The denial names the
match class only -
the matched secret is never echoed - so a false positive is a one-line disable:

```json
"tool_guards": {"deny_outbound_secrets": false}
```

`tool_guards.deny_copilot_env_write` (default `true`) denies a shell command that
rewrites `copilot.env`: a redirect targeting it (`>`, `>>`, `>&`, `>|`),
`tee`/`touch`/`truncate`/`rm`
naming it, a `cp`/`install` destination, an `mv` source or destination, an `ln` link
name, in-place `sed`/`perl` (`-i`, `-i.bak`, `--in-place`, and short-flag clusters
such as `-pi`), or `dd of=`. Reads stay allowed (`cat`, `grep`, `sed -n`,
`cp copilot.env /tmp/x`, `cp -t /tmp copilot.env`), and `copilot.env.example`,
`copilot.env.md` and other near names are not matched. The file selects the CLI for
every lane, and `write(copilot.env)` is a `--deny-tool` rule that a shell redirect
bypasses. This is a tripwire for the shell routes, not a filesystem boundary - an
interpreter can still write the file. A false positive is a one-line disable:

```json
"tool_guards": {"deny_copilot_env_write": false}
```

`tool_guards.deny_create_existing_path` (SI-110, default `true`) denies a `create`
tool call whose target already exists. The path is read from `path`, `file_path`,
`filePath`, `target_file`, `filename` or `file`, and a relative path resolves
against the call's `cwd`. The reason names `edit`, the verb that changes an
existing file; a new path passes, and so does every other tool, including
`edit`/`write`/`apply_patch` on an existing file. The check sees the filesystem
at call time, so it is a deterrent against a wasted turn, not a race-free
boundary. A false positive is a one-line disable:

```json
"tool_guards": {"deny_create_existing_path": false}
```

The run's own `result.json` is pre-created by the supervisor as a checkpoint
(SI-070/SI-197), and the prompt states that it already exists and must be
written with `edit`. A `create` on that exact path (the runner puts
`result_path` in the `tool.pre` event) is denied under its own rule,
`deny_create_result_checkpoint`, with a checkpoint guidance reason; ordinary
existing paths keep `deny_create_existing_path`. `metrics.tool_by_class` counts
these as `result_checkpoint`, so `already_exists` counts ordinary files only.

`tool_guards.deny_kill_non_numeric_pid` (SI-112, default `true`) denies a shell
`kill` whose operand is not a literal integer: `kill $PID`, `kill ${PID}`,
command substitution (`kill $(pgrep -f worker)`), a job spec (`kill %1`) and
non-numeric text are all refused before the shell expands them. Signal flags are
still accepted (`kill -9 1234`, `kill -TERM 1234`, `kill -s TERM 1234`), as is
`kill -l`; the reason names a numeric PID and suggests resolving it first with
`pgrep -f ...`. A false positive is a one-line disable:

```json
"tool_guards": {"deny_kill_non_numeric_pid": false}
```
