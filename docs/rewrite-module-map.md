# Module map and boundaries (Track 4 deliverable 1)

Status: Track 4 (switch and retire) deliverable 1, owner `resources`, 2026-12-23.
Inputs: audit Table 4 (`agents/main/notes/rewrite-audit/out/agents-system-rewrite-audit-2026-12-21.md:116-131`),
Table 9 (`:208-213`) and `docs/behaviour-contract.md` sections 1-16. Counts are
current lines at HEAD `b9ddbcd` (2026-12-23). This page maps the option C
rebuilt modules and their boundaries; it changes no code, no `org.json` key, no
SI row, no worktree, no guard behaviour, no prompt output and not the frozen
SI-132 fixture corpus `system/agentsctl/failure_corpus.py`.

Summary: ten boundaries cover typed config and schedules, guard engine v2,
prompt builder v2, runner stages v2, CLI and metrics v2, panel reads, the
event store, supervisor and inbox, memory, and deviation review. Every row names
the module, its responsibility, owner and tests. Six files exceed 3,000 lines
today; each has a stated reason and planned split below. Track 3 switches these
modules behind a router flag; Track 4 retires the old files once history has the
replacement.

| # | Module (lines at b9ddbcd) | Responsibility and boundary | Owner | Tests |
|---|---|---|---|---|
| 1 | `system/agentsctl/config.py` (2,319), `scheduler.py` (625), `freeze.py` (158), `backlog.py` (935) | Typed loader for shipped `system/config/org.json` plus host `AGENTS_ORG_CONFIG`; one schedule store with slot idempotency (`<schedule_id>:<slot>`), site scoping and schedule guard; freeze state and `org.json` key audit. Contract sections 6, 8. Boundary: returns typed config and schedule objects only; no verbs, no prompt text. | `ops` | `test_org_json_schema.py`, `test_config_prompt_keys.py`, `test_track0_freeze.py`, `test_dispatch_idempotency.py`, `test_peak_window.py`, `test_offpeak_dispatch.py`, `test_core.py` (scheduler cases) |
| 2 | `system/hooks/guard-tool.py` (2,367), `system/agentsctl/guard_rules.py` (2,315) | One guard decision contract per tool call: one deny object or one operator one-shot approval; allow is no decision. Rules stay per incident and capped-read routing is expressed inside deny/approval, not a second channel. Contract section 3. Boundary: pure rule evaluation; no prompt assembly or process spawn. | `ops` (rules kept per incident; `reviewer` audits differential) | `test_tool_guard_hook.py`, `test_tool_pre_bash_guard.py`, `test_guard_differential.py`, `test_guard_approval.py`, `test_guard_create_preflight.py`, `test_guard_kill_pid.py`, `test_guard_shadowed_program.py`, `test_guard_notice_delivery.py` |
| 3 | `system/agentsctl/prompts.py` (3,717) | Named block composition in cache-safe order: static run context first, cache breakpoint, volatile run, memory, open loops, result path; memory caps, skills, notes, repo map, result contract and D3 close-out text. Contract sections 2, 5, 12. Boundary: pure message/state to prompt text; reads memory, never writes it. | `ops` (`reviewer` audits prompt differential) | `test_prompt_cache_prefix.py`, `test_prompt_segments.py`, `test_prompt_limits.py`, `test_prompt_memory_budget.py`, `test_prompt_project_notes.py`, `test_prompt_repomap.py`, `test_prompt_repo_work.py`, `test_prompt_skills.py`, `test_memory_injection_bytes.py`, `test_prompt_shadow_stage.py`, `test_prompt_shadow_remaining.py` |
| 4 | `system/agentsctl/runner.py` (8,590), `context_budget.py` (2,203), `result_guard.py` (659), `stop_policy.py` (418) | Named stages: claim, prompt, provider, tool loop, budget and spill, result classification and verify, settle. Result shape, fatal-only validation, opt-in schema, verify policy, turn/credit limits and loop guard. Contract sections 1, 2, 5, 14. Boundary: orchestration only; guard decisions come from the guard engine and prompt text from the prompt builder. | `ops` | `test_result_guard.py`, `test_result_schema.py`, `test_result_verify_required.py`, `test_runner_binary_preflight.py`, `test_spill_digest.py`, `test_spill_retention.py`, `test_tool_output_by_tool.py`, `test_concise_output.py`, `test_turn_budget_preflight.py`, `test_task_budget.py`, `test_result_recovery.py` |
| 5 | `system/agentsctl/cli.py` (11,912), `metrics.py` (5,709) | Thin operator and agent verbs with per-verb concise output policy; read-only metrics, spend, budget and report queries over the event store. Contract sections 8, 10, 12, 14. Boundary: CLI parses and formats; metrics answers by query and mutates nothing. | `ops` | `test_help.py`, `test_metrics.py`, `test_metrics_window.py`, `test_metrics_budget_headroom.py`, `test_backlog.py`, `test_context_budget_per_verb.py`, `test_prompt_economy_report.py`, `test_cost_per_deliverable.py`, `test_task_stage_costs.py`, `test_segment_cost_ledger.py`, `test_selfcheck_budget_caps.py` |
| 6 | `system/agentsctl/web.py` (2,209), `static/index.html` (14,099) | Read-only HTTP endpoints and panel views over the same schema and views: queue, runs, messages, notes, projects, PRs; self-improvement rows newest-first, `queueTitle`, sticky clicked run selection. Contract section 13. Boundary: reads only; no writes to messages or config. `web.py` read API is owned by `ops`, markup/client JS by `frontend`. | `ops` + `frontend` | `test_web_backlog.py`, `test_web_messages.py`, `test_web_queue.py`, `test_web_state.py`, `test_web_answer.py`, `test_web_health.py`, `test_web_logs.py`, `test_web_notes.py`, `test_web_outbox.py`, `test_web_projects.py`, `test_web_prs.py`, `test_web_service_poll.py`, `test_web_auth_loopback.py`, `test_static_index.py`, `test_panel_selection.py`, `test_panel_boot.py`, `test_panel_drift.py` |
| 7 | `system/agentsctl/db.py` (507), `schema.sql` (270), `models.py` (519), `replay.py` (100), `corpus.py` (584), `equivalence.py` (166) | Kept event store and run schema, FTS index on the fact table, result and message models, differential replay corpus extractor and equivalence comparator. Contract sections 1, 2, 7; audit says schema stays frozen except event growth behind the harness. Boundary: one fact and event store; no second markdown or FTS store. | `ops` | `test_result_schema.py`, `test_failure_corpus.py`, `test_corpus.py`, `test_replay_history.py`, `test_equivalence.py`, `test_result_classifier_differential.py`, `test_result_guard.py` |
| 8 | `system/agentsctl/supervisor.py` (1,013), `inbox.py` (2,261), `worktree.py` (1,715) | Supervisor lease and claim loop; atomic priority claim, gate sweep, duplicate and cancellation audit rows, per-sender+target coalesce with no silent drops; one dispatch path; private worktrees, protected-branch guard, clone fallback and retention. Contract sections 1, 4, 9. Boundary: owns message lifecycle and worktree allocation; no guard rule or prompt text. | `ops` | `test_inbound_coalesce.py`, `test_dispatch_idempotency.py`, `test_dispatch_routing.py`, `test_claims.py`, `test_cancel_coverage.py`, `test_gating.py`, `test_join.py`, `test_worktree_lifecycle.py`, `test_worktree_prune.py`, `test_worktree_cap_report.py`, `test_core.py` |
| 9 | `system/agentsctl/memory.py` (2,313) | Durable fact table with FTS index as its index; `state.json` open loops, human-answer tail, memory caps and ranking. Markdown mirrors and `.parsed.json` become read-only projections in Track 2/3; journal stays the contract section 7 record. Contract sections 5, 7. Boundary: SQLite fact table is the single store; no second-generation mirror. | `ops` (`resources` for the section 7 journal record) | `test_memory_lifecycle.py`, `test_memory_index_cache.py`, `test_memory_injection_bytes.py`, `test_prompt_memory_budget.py`, `test_human_answer_capture.py`, `test_citation_liveness.py` |
| 10 | `system/agentsctl/deviation.py` (3,129) | Trigger classes D0-D6, idempotent defect review per unexpected run outcome, reopen cap and retroactive triage. Contract section 9. Boundary: observes final result and events; never retries or rewrites a run. `ops` owns the module; `resources` owns trigger list wording. | `ops` + `resources` | `test_deviation.py`, `test_citation_liveness.py`, `test_result_recovery.py` |

## Modules over 3,000 lines: reason and planned split

Track 3 rebuild terms are Table 8 (`agents/main/notes/rewrite-audit/out/agents-system-rewrite-audit-2026-12-21.md:183-200`);
old files are deleted only in Track 4 once the router flag has been on for a week.

| Module (lines) | Stated reason | Planned split (Track 3/4 switch) |
|---|---|---|
| `system/agentsctl/cli.py` (11,912) | Legacy single file with verbs and presentation interleaved; kept in place while the differential harness covers verbs. | CLI v2 thin verb modules under `system/agentsctl/cli/` by area (inbox, worktree, memory, metrics, backlog, config), each under 3,000, plus shared formatting; old file removed with the flag. |
| `system/agentsctl/runner.py` (8,590) | Legacy stage stack with stacked branches; kept as the differential baseline until stages are independently testable. | Runner stages v2 split into claim, prompt/provider, tool loop, budget/spill, result and settle modules, each under 3,000; old file removed with the flag. |
| `system/agentsctl/metrics.py` (5,709) | Recomputes answers the event store can already give; kept until SQL views match the differential corpus. | Metrics v2 replaces it with read-only SQL views (split under 3,000 each) plus a thin query module; old file removed with the flag. |
| `system/agentsctl/static/index.html` (14,099) | Single-file read-only panel shell; frozen through Track 3 so panel behaviour stays stable while reads move. | Track 4 regenerates the panel from the new module map as split static assets (markup, CSS, view scripts), each under 3,000; old file removed after the panel read switch. |
| `system/agentsctl/prompts.py` (3,717) | One builder holds named blocks and the shadow stage; kept until the byte-identical differential is green. | Prompt builder v2 splits blocks into `prompt_blocks` modules plus a thin `prompt_builder.py`, each under 3,000; old file removed with the flag. |
| `system/agentsctl/deviation.py` (3,129) | Retained intact during Track 3 as the contract section 9 differential reference. | Split after the guard/runner switch into trigger rules and retro triage (`deviation_triage.py`), each under 3,000; old file removed with the flag. |

## Check, limits and follow-ups

- File check command run at `b9ddbcd`:
  `wc -l system/agentsctl/{config,scheduler,freeze,backlog,guard_rules,deviation,runner,prompts,cli,metrics,web,inbox,supervisor,memory,db,models,replay,corpus,equivalence,context_budget,result_guard,stop_policy,worktree}.py system/hooks/guard-tool.py system/agentsctl/static/index.html system/agentsctl/schema.sql`
  returned 70,812 total lines; `system/hooks/guard-tool.py` is outside `system/agentsctl`.
- Every test path in the table exists under `system/tests/` at `b9ddbcd`.
- Limits: this page states boundaries and planned splits only. It changes no code,
  `org.json` key, SI row, worktree, guard behaviour or prompt output, and does not
  touch `system/agentsctl/failure_corpus.py`. It names the Track 3 switch terms
  but implements none of them.
- Follow-ups: `ops` delivers the Track 3 module switches and the Track 4
  retire-old-modules deliverable; `pm` merges this page under policy;
  `reviewer` performs the differential audits named in Table 8, not a review of
  this docs-only page (no review trigger stated).
