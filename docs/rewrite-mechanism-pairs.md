# One mechanism per pair (Track 1 deliverable 2)

Status: Track 1 (prune vocabulary and dead code) deliverable 2, owner
`resources`, 2026-12-22. Inputs: audit F6 and Table 6
(`shared/artifacts/2026-12/art-20261222-89b623/agents-system-rewrite-audit-2026-12-21.pdf`)
and `docs/behaviour-contract.md` sections 4 (worktree rules), 5 (memory
injection), 6 (schedules) and 8 (rewrite-phase freeze and org.json audit).
This document decides the survivor for each leftover pair; it deletes no code
and changes no `system/config/org.json` key.

Rule: every pair has exactly one survivor, a named owner for the survivor and
an owner for retiring the other mechanism(s). A retirement is either a Track 1
deletion (unreferenced code, no behaviour change) or a Track 2/3 behaviour
change (live path, contract section or recorded data; requires the differential
harness and/or the module rebuild before the old path is removed).

| # | Pair | Mechanisms | Survivor | Survivor owner | Retiring owner | Retirement | Evidence |
|---|---|---|---|---|---|---|---|
| 1 | Run triggers | Time-based ticks (`schedules` in `system/config/org.json:947`: standup `:948-957`, PR triage `:958-967`, self-improvement `:998`, hourly summary `:1069`; `scheduler.py:295,417`) vs event-based dispatch (`pr_events.py:405,644`; `ingress.py:628`; one claim path `supervisor.py:503`) | Event-based dispatch: every trigger enqueues one inbox message and the supervisor claims it | `ops` | `ops` (scheduler and typed schedule store); policy wording with `main` | Track 2/3 behaviour change | Contract §6; audit F6; `pr_events.py:1-20` calls the 20m PR-triage tick a fallback backstop only |
| 2 | Guard decision channels | `guard_routed` capped-read routing (`system/agentsctl/guard_rules.py:90` `RULE_GUARD_ROUTED`, routed return `:2631-2643` (`guard_routed` `:2635`); legacy `guard_legacy.py:1756-1758`; `hooks.py:1489`; trace `guard.routed`) vs the `deny` (`guard_rules.py:507-514` `_denial` / `guard_legacy.py:268-276`; `hooks.py:1431`; `tool.denied`) and one-shot-approval (`system/hooks/guard-tool.py:451-521` `_consume_approval` + `:578-594` `main`; `guard_rules.py:2466` `approval_decision`; `hooks.py:1528`) decision contract | Deny/approval decision contract (one deny object or one operator approval; allow is no decision) | `ops` (guard engine v2; rules kept per incident) | `ops` | Track 2/3 behaviour change: the read-cap rule in contract §3 stays, but `guard_routed` is expressed inside the deny/approval engine instead of as a second decision channel | Contract §3; audit F6 and Table 4 "keep rules, rebuild engine"; 17,488 routed calls in 14 days |
| 3 | Tool-output history rewriting | Spill (`context_budget.py:1173` `tool-<n>.log`; `runner.py:2058` `reclaim_spills`; `context_budget.py:2183` `history-<n>.log`) vs compact (`context_budget.py:1921` `compact_history`; `:1757` `compact_after_turns`) vs truncate (`context_budget.py:767` `truncate_tool_event`; `runner.py:4879` `tool_post_context_truncated`) | Spill: elided bytes go to one recoverable spill file referenced by a marker | `ops` | `ops` (runner stages v2); `reviewer` audits the prompt differential | Track 2/3 behaviour change: compact folds into the spill-on-budget stage and truncate is replaced by spill; prompt bytes change (5,436 truncated outputs in 14 days) and contract §5 must be remeasured | Audit F6 and F5; contract §5; `runner.py:1930-1945` |
| 4 | Memory stores | Fact table (`memory.py:720` `upsert`; `schema.sql:147`; `memories`) vs FTS index (`db.py:88-107` `memories_fts`; `memory.py:897`) vs per-agent markdown mirrors (`memory.py:596` `append_fact`; `:1537` `_markdown_facts`; `shared/memory/facts.md`) vs journal (`memory.py:1748` `journal_append`; `digests.json`) vs sync mirror (facts.md written beside SQLite; parsed `.parsed.json` mirror at `memory.py:1456-1477`) | SQLite fact table (`memories`), with `memories_fts` as its index | `ops` | `ops` (mirrors/sync in `memory.py`); `resources` for the contract §7 journal record | Track 2/3 behaviour change: markdown mirrors and the sync mirror become read-only projections rebuilt from the table; FTS folds into the survivor as its index; journal search/injection retires while the journal files stay as the contract §7 human-decision record | Audit F6 and Table 4 "one fact table with FTS; drop the second-generation mirror or make it a projection"; contract §5 and §7 |

## Module map cross-reference (Track 4 regeneration)

The module boundaries, owners and tests for every pair's survivor and retiring
mechanism are in [`docs/rewrite-module-map.md`](rewrite-module-map.md); the
rules are in [`docs/behaviour-contract.md`](behaviour-contract.md). The evidence
column above still names legacy files, which exist on main until Track 4 D2
retires them; nothing in this document deletes or retires a file.

| Pair | Module map rows | Boundary | Owner | Tests |
|---|---|---|---|---|
| 1 Run triggers | rows 1, 8 | Typed config and schedule store (`config.py`, `scheduler.py`, `schedule_store.py`, `freeze.py`, `backlog.py`) plus the supervisor/inbox claim path (`supervisor.py`, `inbox.py`, `worktree.py`). Contract sections 6 and 1. | `ops` (policy wording with `main`) | row 1: `test_org_json_schema.py`, `test_config_prompt_keys.py`, `test_track0_freeze.py`, `test_dispatch_idempotency.py`, `test_peak_window.py`, `test_offpeak_dispatch.py`, `test_core.py`; row 8: `test_inbound_coalesce.py`, `test_dispatch_idempotency.py`, `test_dispatch_routing.py`, `test_claims.py`, `test_cancel_coverage.py`, `test_gating.py`, `test_join.py`, `test_core.py` |
| 2 Guard decision channels | row 2 | One guard decision contract per tool call in `system/hooks/guard-tool.py` and `system/agentsctl/guard_rules.py`; pure rule evaluation, no prompt assembly or process spawn. Contract section 3. | `ops` (rules kept per incident; `reviewer` audits differential) | `test_tool_guard_hook.py`, `test_tool_pre_bash_guard.py`, `test_guard_differential.py`, `test_guard_approval.py`, `test_guard_create_preflight.py`, `test_guard_kill_pid.py`, `test_guard_shadowed_program.py`, `test_guard_notice_delivery.py` |
| 3 Tool-output history rewriting | row 4 | Named runner stages with budget and spill in `runner.py`, `context_budget.py`, `result_guard.py` and `stop_policy.py`; orchestration only. Contract sections 1, 2, 5 and 14. | `ops` (`reviewer` audits prompt differential) | `test_result_guard.py`, `test_result_schema.py`, `test_result_verify_required.py`, `test_runner_binary_preflight.py`, `test_spill_digest.py`, `test_spill_retention.py`, `test_tool_output_by_tool.py`, `test_concise_output.py`, `test_turn_budget_preflight.py`, `test_task_budget.py`, `test_result_recovery.py` |
| 4 Memory stores | rows 9, 7 | One fact and event store: `memory.py` (durable fact table with FTS index as its index) and the kept event store (`db.py`, `schema.sql`, `models.py`, `replay.py`, `corpus.py`, `equivalence.py`); no second markdown or FTS store. Contract sections 5 and 7. | `ops` (`resources` for the section 7 journal record) | row 9: `test_memory_lifecycle.py`, `test_memory_index_cache.py`, `test_memory_injection_bytes.py`, `test_prompt_memory_budget.py`, `test_human_answer_capture.py`, `test_citation_liveness.py`; row 7: `test_result_schema.py`, `test_failure_corpus.py`, `test_corpus.py`, `test_replay_history.py`, `test_equivalence.py`, `test_result_classifier_differential.py`, `test_result_guard.py` |

## Mechanism ledger

Every mechanism named above has a disposition and an owner; no cell is empty.

| Mechanism | Disposition | Owner | Track |
|---|---|---|---|
| Time-based ticks (`schedules`) | Retired as a second dispatch generation; schedules remain producers of one inbox message in the Track 3 schedule store | `ops` | Track 2/3 |
| Event-based dispatch (`pr_events`, `ingress`, supervisor claim) | Survivor for run triggers | `ops` | Keep |
| `guard_routed` capped-read route | Retired as a separate decision channel; rule kept in contract §3 and rebuilt in guard engine v2 | `ops` | Track 2/3 |
| Deny and one-shot approval | Survivor for guard decisions | `ops` | Track 3 rules |
| Tool-output spill | Survivor for history rewriting | `ops` | Keep |
| Tool-output compact | Retired into the spill-on-budget stage | `ops` | Track 2/3 |
| Tool-output truncate | Retired in favour of spill | `ops` | Track 2/3 |
| Memory fact table (`memories`) | Survivor for memory storage/search | `ops` | Keep |
| FTS index (`memories_fts`) | Kept as the survivor's index, not a second store | `ops` | Keep as index |
| Per-agent markdown mirrors | Retired as a second store; read-only projection rebuilt from the table | `ops` | Track 2/3 |
| Journal | Retired as a searchable memory source; files stay as contract §7 human-decision record | `resources` (contract record), `ops` (code) | Track 2/3 |
| Sync mirror (`.parsed.json` parsed mirror and dual write) | Retired with the projection; no second-generation mirror | `ops` | Track 2/3 |

## What stays in this slice

No code is deleted and no `org.json` key is changed here. The parked Track 3
SI rows are not touched. The table is the Track 1 record of the decision; the
actual deletions and behaviour changes land only with the Track 2 differential
harness and the Track 3 module rebuild named above (audit Table 6: this
deliverable is the short table, not the refactor). Worktree rules in contract
§4 are unchanged; a live worktree or branch mentioned by a pair is not removed
by this document.
