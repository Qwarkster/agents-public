# `agentsctl` CLI reference (module areas)

Status: Track 4 (switch and retire) documentation regeneration from
`docs/rewrite-module-map.md`, owner `ops` for the CLI boundary. This page is
generated from the parser in `system/agentsctl/cli.py` at main and groups every
verb by the CLI v2 areas named in `docs/rewrite-module-map.md` row 5 (CLI and
metrics v2): inbox, worktree, memory, metrics, backlog and config, plus the
operator/system verbs that share the same boundary.

## Current module state at main

The CLI v2 split into thin per-area verb modules is still planned in the module
map (row 5, planned split) and is **not present on main at this head**; every
verb below currently lives in `system/agentsctl/cli.py`. The Track 3 phase 1
typed config and schedule store (`config.py`, `scheduler.py`,
`schedule_store.py`) is in use on main, while the switch probes
(`guard_router.py`, `prompt_builder_v2.py`, `prompt_router.py`,
`runner_router.py`, `runner_stages_v2.py`, `runner_stages_legacy.py`,
`expansion_profile.py`) are present behind default-off environment flags. The
old modules are not retired yet (Track 4 D2 deferred), so no retired module is
named here.

Module map: [`docs/rewrite-module-map.md`](rewrite-module-map.md). The contract
that these verbs implement is [`docs/behaviour-contract.md`](behaviour-contract.md).

## Areas, boundaries, owners and tests

| Area | Boundary | Module map | Owner | Tests |
|---|---|---|---|---|
| inbox | Message and run lifecycle, inbox/outbox/email, one-off artifacts, deviation review and read-only briefings. | rows 5, 8, 10 | `ops` (row 10 trigger wording with `resources`) | row 5 tests (`test_help.py`, `test_metrics.py`, `test_backlog.py`, `test_context_budget_per_verb.py`); row 8 tests (`test_inbound_coalesce.py`, `test_dispatch_idempotency.py`, `test_dispatch_routing.py`, `test_claims.py`, `test_cancel_coverage.py`, `test_gating.py`, `test_join.py`, `test_core.py`); row 10 tests (`test_deviation.py`, `test_citation_liveness.py`, `test_result_recovery.py`) |
| worktree | Private per-task worktrees, branch census/prune and sandbox directory grants. | row 8 | `ops` | `test_worktree_lifecycle.py`, `test_worktree_prune.py`, `test_worktree_cap_report.py`, `test_core.py` |
| memory | Durable fact table with FTS index, open loops, journal notes and bounded file digests. | row 9 | `ops` (`resources` for the section 7 journal record) | `test_memory_lifecycle.py`, `test_memory_index_cache.py`, `test_memory_injection_bytes.py`, `test_prompt_memory_budget.py`, `test_human_answer_capture.py`, `test_citation_liveness.py` |
| metrics | Read-only metrics, spend, budget, context-budget, corpus and tool-recipe queries; no mutations. | rows 5, 7 | `ops` | row 5 tests (`test_metrics.py`, `test_metrics_window.py`, `test_metrics_budget_headroom.py`, `test_cost_per_deliverable.py`, `test_task_stage_costs.py`, `test_segment_cost_ledger.py`); row 7 tests (`test_corpus.py`, `test_replay_history.py`, `test_equivalence.py`, `test_failure_corpus.py`) |
| backlog | Self-improvement backlog rows and cheap org work checks for schedule guards. | rows 1, 5 | `ops` | row 1 tests (`test_org_json_schema.py`, `test_track0_freeze.py`, `test_core.py`); row 5 test (`test_backlog.py`) |
| config | Typed org.json loader and audit, schedule store, agent profiles, location and guard pre-action checks. | rows 1, 2, 5 | `ops` | row 1 tests (`test_org_json_schema.py`, `test_config_prompt_keys.py`, `test_track0_freeze.py`, `test_peak_window.py`, `test_offpeak_dispatch.py`); row 2 tests (`test_tool_guard_hook.py`, `test_guard_differential.py`, `test_guard_approval.py`); row 5 test (`test_help.py`) |
| operator/system | Supervisor loop and restart, deploy/watchdog, web panel serving, retention/disk/backup, project setup, project plans state/API and PR policy views. | rows 1, 5, 6, 8 | `ops` (row 6 panel markup/client JS with `frontend`) | row 6 tests (`test_web_state.py`, `test_web_queue.py`, `test_web_prs.py`, `test_static_index.py`, `test_panel_selection.py`, `test_panel_boot.py`, `test_panel_drift.py`, `test_plans.py`); rows 5 and 8 tests as listed above |

Every row above names its boundary, owner and tests per
`docs/rewrite-module-map.md`; the module map row is the source when it changes.

## Verbs by area

### inbox

| Verb | Purpose | Subcommands |
|---|---|---|
| `send` | enqueue an inbox message | — |
| `submit` | authenticated external-caller ingress (contract v0 WS1) | — |
| `preflight` | check whether a message is a no-op or a PR dispatch is stale | — |
| `ls` | list messages | — |
| `inbox` | alias of `ls` (list messages) | — |
| `show` | show one message with runs and result, or one agent and its profile | — |
| `result` | print the canonical external payload bytes for one task (poll == callback) | — |
| `finish` | one-call edit-safe `result.json` writer; use it first (manual `edit` is the fallback): it merge-writes the checkpoint, validates the done repo-work `verify` rule before writing and can append journal/outbox; omitting `--summary` preserves the existing summary | `--status`, `--summary`, `--summary-file`, `--verify` (done repo work), `--verify-cwd`, `--verify-only`, `--artifact type\|url\|description`, `--next-action <json>`, `--next-action-file`, `--from-json`/`--result-file`, `--memory key=value`, `--question`, `--journal`, `--outbox to\|subject\|body` |
| `status` | agents, queues and costs | — |
| `ungate` | release a gated queued message by hand (audited) | — |
| `chain` | plan, apply or show a chain of gated messages (docs/gating.md) | `apply`: create every link in order or none; `plan`: validate a chain file; create nothing; `show`: ordered chain containing one link |
| `waits` | zero-model snapshot: queues, open PRs and stale loopbacks | — |
| `digest` | one bounded cross-queue brief for one agent (read-only, no model call) | — |
| `report` | cheap read-only briefings | `pr`: one pull request with checks; `sprint`: one row per sprint id with live PR state (zero model calls); `status`: queues, PRs and loopbacks; `thread`: one message and its replies |
| `runs` | list runs, optionally only failed ones | `answer`: requeue a needs_input run with an answer, resuming its session; `explain`: one ordered timeline for a single run (read-only); `restore`: dry-run or restore files from a run's latest WIP checkpoint; `tree`: one root task's messages and runs with totals (read-only) |
| `logs` | tail a run transcript | — |
| `retry` | requeue a failed or dead message | — |
| `dismiss` | close needs_input/dead messages that need no answer | — |
| `acknowledge` | close user_review reports or mark user_answer answers read (idempotent) | — |
| `ack` | alias of `acknowledge` | — |
| `cancel` | cancel a queued or running message | — |
| `claims` | list live intent claims and the runs they produced (SI-049) | — |
| `brief` | fetch a named org brief by key (SI-053) | `get`: print one checked-in brief |
| `attachment` | list or locate attachments received by email | `list`: show attachment metadata for a message-id; `path`: print stored paths for a message-id (one per line) |
| `snapshot` | send, verify and materialize peer DB snapshots over email | `materialize`: verify and write the snapshot to an explicit output file; `prune`: remove old stored snapshots from inbox/snapshots; `send`: chunk and queue a snapshot for a configured peer; `status`: list received snapshots (incomplete or complete); `verify`: rehash every chunk and the whole snapshot against its manifest |
| `artifact` | one-off artifact store: add, list, show, deliver | `add`: store one artifact and write meta.json; `annotate`: correct the recorded tool/command or attach a thumbnail to an existing artifact (audited); `deliver`: email one artifact (wraps outbox send); `list`: list retained artifacts; `prune`: remove expired artifacts and enforce budget; `show`: print one meta.json |
| `deviation` | inspect and close deviation reviews | `close`: record a verdict and close one review; `list`: open deviation reviews; `sweep`: open retroactive cases and escalate overdue reviews |
| `email` | inspect or poll the inbound email channel | `poll`: process unread inbox email once; `status`: show non-secret IMAP configuration; `summary`: show email and outbox state |
| `outbox` | queue, inspect and deliver outbound email | `cancel`: cancel a queued item; `drain`: deliver queued mail now (host only); `list`: list queued and sent mail; `loopback`: send a peer loopback ping, or `loopback status` for round-trip health; `retry`: requeue a failed item; `send`: queue an email (agents have no SMTP egress); `status`: show outbox configuration and queue counts |
| `notify` | inspect or test email notifications | `status`: show non-secret SMTP configuration; `test`: send a test email |

### worktree

| Verb | Purpose | Subcommands |
|---|---|---|
| `worktree` | manage per-task git worktrees | `ensure`: create a worktree/branch for a project (bootstrap); `inventory`: list every checkout, including standalone clones; `list`: list task worktrees; `private`: create a run-owned worktree under agents/<agent>/worktrees/<task>; `prune`: remove worktrees for finished, old messages; `remove`: remove one task worktree; `report`: dry-run sweep report: worktree counts and bytes by age and per agent; `request`: queue a worktree removal for the supervisor (works inside the sandbox); `requests`: show queued worktree cleanups; `scrub-clones`: drain standalone clone checkouts: rm reachable tips, bundle the rest; `sweep`: reclaim terminal messages' worktrees: purge build output and queue removal |
| `branch` | census local agent/** refs or prune the provably-safe pile | `census`: classify every local agent/** ref against the base branch; `prune`: delete safe, unheld refs (dry run unless --apply); `stale`: audit remote origin heads with evidence classes and delete only proven-safe agent/* refs (dry run unless --apply) |
| `workspace` | manage sandbox access to sibling directories | `add`: grant read/write access to a directory; `list`: show configured and resolvable paths; `remove`: revoke a directory grant |

### memory

| Verb | Purpose | Subcommands |
|---|---|---|
| `memory` | search and write agent memory | `context`: show facts selected for a message query; `facts`: print the facts file; `forget`: retract a fact from the DB and facts.md mirrors; `garden`: dedupe facts, promote consensus, compact markdown; `keys`: list facts as key plus one-line summary; `note`: append to today's journal; `page`: print one full fact by key; `search`: search facts and journals; `state`: read or update open loops and focus; `write`: write a durable fact |
| `ctx` | bounded file digest or tail for worker handoffs (SI-035) | `digest`: head+tail digest of one file (default <=100 lines and <=1200 bytes); `tail`: last N lines of one file, byte-capped (default 50 lines, 4000 bytes) |

### metrics

| Verb | Purpose | Subcommands |
|---|---|---|
| `metrics` | print operational metrics; tokens stay the unit, with est. USD from the deepseek-flash price table | `budget`: guard: exit nonzero when a schedule's or agent's token spend exceeds a cap; `cache`: cache hit ratio per schedule and agent with top-N miss runs (warn-only); `shadow`: would-change/miss report for one shadow prompt/memory stage (SI-247); `tests`: read-only acceptance metrics for the 2026-11-28 test-runner review; `thinking400`: failed runs that died on the provider thinking-block 400, with the SI-113 recovery counts (read-only); `verify`: failed result.verify commands in the window, including run ids whose verify failed with attempts=1 (read-only) |
| `context` | inspect per-tool and per-run tool-output budgets | `report`: recent runs where tool output was capped, elided or deduped |
| `corpus` | read-only decision-point corpus extractor for the differential harness | `extract`: write per-decision-point JSONL corpora and manifest |
| `tools` | tool-recipe catalog: read-only index and advisory handoff lint | `index`: print the preferred command per task; `lint`: advisory: flag handoff scriptlets that re-invent a catalogued recipe; `repeats`: mine repeated tool sequences across runs (read-only, zero-LLM) |
| `eval` | org eval suites with pass^k (SI-133, SI-152) | `run`: run a suite and report pass^1 and pass^4 per role |
| `ci` | poll CI checks for a pull request | `verify`: require a completed green run on an exact commit SHA; `wait`: wait for checks; exit 0 ok, 1 failure, 2 timeout, 3 unreadable |

### backlog

| Verb | Purpose | Subcommands |
|---|---|---|
| `backlog` | show or update the self-improvement backlog | `add`: append one new backlog row (refuses an existing id); `doctor`: report backlog drift (read-only: stale gates, merged PRs behind open rows, duplicate item rows); `list`: list backlog rows; `set-status`: update one existing backlog row in place (never adds rows) |
| `work` | cheap org work checks for schedule guards | `clean-completed`: dismiss dead/failed messages whose linked run is done or cited PR is MERGED; `coalesce`: cancel queued tasks that repeat the same deploy target; `doctor`: report queued messages whose gate can never release (walks queued blockers recursively; also asks gh about pr:/repo: blockers); `has-work`: exit 0 when queue/blockers need attention and exit 1 when `work=false` (do not chain in `&&` without handling exit 1); `join`: show a parent's fan-in state and its one roll-up report; `retry-root`: requeue the terminal root of a deadlocked gated chain once (audited) |

### config

| Verb | Purpose | Subcommands |
|---|---|---|
| `init` | create runtime dirs, seed agents and schedules | — |
| `doctor` | check host, config and provider readiness | — |
| `schedules` | list schedules | — |
| `agents` | list agents and their profiles | — |
| `config` | inspect org.json usage (read-only audit) | — |
| `location` | show this host's location and peer sites | — |
| `guard` | pre-action checks for steps that cannot be undone | `approve`: turn one pending guard denial into a one-use approval token (SI-245); `merge`: exit 0 only when a lead may merge the PR now (ready=true, read live) |
| `skills` | lint the shared on-demand skills catalog against org/SKILLS.md | `lint`: check shared skill files, frontmatter, cap and catalog rows |
| `track4` | Track 4 lift-day read-only gate checks (zero-LLM, no network or writes) | `onweek`: verify the five v2 flags, post-flip canaries, shadow-log stasis and expansion close-out, and print the additive `lift_gates` G1-G7 `go\|pending\|no_go\|manual` status with overall `GO\|NO-GO\|PENDING` verdict and blocking list |

### operator/system

| Verb | Purpose | Subcommands |
|---|---|---|
| `wave` | coalesced sprint wave kickoff (SI-057) | `send`: enqueue one kickoff envelope for N items; `status`: one row per item id for a wave key |
| `tick` | process due work once and exit | — |
| `daemon` | run the supervisor until stopped | — |
| `update` | fast-forward main, refresh deps, rebuild+activate the release and queue a restart | — |
| `restart` | restart the supervisor (systemd unit or bare daemon) | `pending`: print the queued restart request; exit 1 when none is pending; `request`: queue a restart for the supervisor to perform; `status`: show how the supervisor is running |
| `health` | post-restart self-check and local health probe (exit 0 healthy, 1 unhealthy) | — |
| `selfcheck` | alias of `health` | — |
| `watchdog` | host-side crash-loop detector: repair checkout drift or roll back a bad release | — |
| `panel-drift` | compare the served static panel to origin/main (exit 1 on drift) | — |
| `deploy` | read-only status, immutable releases and rollback | `activate`: point current at a release and queue a restart (needs Stage 2); `apply`: human-only: release, activate, health-gate and roll back on failure; `check`: read-only: list untracked agentsctl*.service.d drop-ins; `gate`: human-only: finish a deferred health gate; rolls back on failure; `gc`: delete old releases, never active or previous; `list`: retained releases; `release`: export a tracked-code snapshot into runtime/releases/<sha>/; `render`: render the panel unit with the reviewed bind; `rollback`: return to the retained previous-good release only; `status`: read-only: unit, checkout, releases, tick and drift |
| `peer` | tailscale peer transport (status/serve) | `serve`: listen on the tailscale peer endpoint; `status`: show peer transport config and queued rows |
| `web` | serve the dashboard, JSON API and event stream | — |
| `prune` | delete old finished messages, runs and runtime files | — |
| `gc` | report or reclaim runtime evidence, never referenced files | — |
| `disk` | report temp/cache file hotspots or reclaim the trigram cache | `growth`: measure project dirs and flag size/growth anomalies; `prune`: reclaim retired trigram generations and a stale over-cap index; `report`: flag single files at or above the size cap; `space`: report free/total space for configured disk roots |
| `backup` | create, list, check, prune, put and restore durable-state backups; common area is `runtime/backups/<project>/` (see docs/backup-area.md) | `create`: write a backup archive; `list`: list local backups; `restore`: extract or install a backup; `check`: list latest backup per project and freshness (`--project`, `--max-age-hours`, `--json`, exit 1 if stale/missing); `prune`: keep newest backups per series and drop stale sidecars (dry-run unless `--apply`, `--keep N`, `--project`); `put`: store a backup file/dir in the common area and prune; `migrate`: move scattered legacy backup dirs into the common area (dry-run unless `--apply`) |
| `project` | bootstrap a new project from a stack template | `backfill`: infer missing message projects from paths, refs, branch and worktree; `doctor`: run each project's configured setup commands (bypasses the stamp); `new`: scaffold, create the repo, register policy and grant |
| `plan` | discover project plan docs, persist active/inactive state, guard and record the plan tick | `has-work`: exit 0 only when an active plan lacks a covering queued/claimed/running task (schedule guard; `--skip-queued` skips while a plan-tick task is in flight); `ignore`: set a plan's state to `ignored`; `list`: list plan documents and state (`--project <slug>`, `--json`); `record`: record plan-tick run and task-creation evidence (`plan.tick.record` audit + `runtime/usage/plan_tick.jsonl`); `register`: pin an existing markdown doc as a plan; `set`: set a plan `active`, `inactive` or `ignored` (persisted in `runtime/plans.json`; audited) |
| `test` | test-lane routing (lane='test') | `request`: enqueue a test run and park the parent (frees its slot) |
| `pr` | inspect pull requests against project policy | `event`: handle a PR submission event (opened/reopened/synchronize/ready_for_review) and enqueue pm triage promptly; `has-work`: exit 0 when open PRs exist, exit 1 otherwise (schedule guard); `overlap`: report PRs whose changed paths and title intent overlap (advisory); `status`: list PRs and evaluate merge readiness; `submitted`: alias of `event`; `tests`: show the scoped test command for a PR's changed files |
