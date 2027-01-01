# Track 4 gate-day canary slot-collision audit (2026-12-31)

Status: current, owner `ops`, date 2026-12-31 (task msg_179874608244371aa51).

Summary: every enabled schedule in `system/config/schedules.json` and both host
systemd timers were audited against the gate-day quarter-hour canary slot
windows (UTC :59:30..:02:00, :14:30..:17:00, :29:30..:32:00, :44:30..:47:00)
through 2027-01-01T13:04:05Z. Real collisions were found in the hourly
`agentsctl-update.timer` (fires :00:00..:02:00 by construction and was observed
applying/restarting in-window) and in update-triggering/merge-path schedules;
`system/agentsctl/canary_slot.py`, `./agentsctl canary-slot clear`, `update.py`
and `supervisor.py` now guard them without changing G7-pinned schedules.

## Policy source

- `docs/behaviour-contract.md:589` and `docs/rewrite-si-reenable-runbook.md:127`:
  no restart/update/merge/deploy in guarded windows until 2027-01-01T13:04:05Z.
- Cadence/phase verified from `system/agentsctl/scheduler.py` (`parse_every`,
  `next_fire`) and live `./agentsctl schedules --json` next_run values at
  2026-12-31T19:45Z.

## Audit table

| schedule / timer | cadence / phase UTC | restart / merge / deploy risk | in-window verdict | fix |
|---|---|---|---|---|
| `sched_metrics_v2_shadow` | every 15m; :00:19,:15:19,:30:19,:45:19 | canary producer (zero-LLM, off-loop) | intentional in-window; G7-pinned | unchanged |
| `sched_panel_static_shadow` | every 15m; :01:24,:16:24,:31:24,:46:24 | canary producer (zero-LLM, off-loop) | intentional in-window; G7-pinned | unchanged |
| `sched_track4_onweek_health` | every 6h; :09:25 (04:09:25,10:09:25) | zero-LLM audit ~2s, off-loop | outside windows; G7-pinned | unchanged |
| `sched_track4_retirement_verify` | cron `15 13 1 1 *` UTC | gate tick at 13:15Z | after pre-close; G7-pinned | unchanged |
| `sched_track4_g5_reaudit` | cron `20 13 1 1 *` UTC | task at 13:20Z | after pre-close; G7-pinned | unchanged |
| `sched_track4_precloseout_1245` | cron `45 12 1 1 *` UTC | one-shot read-only monitor at 12:45:00Z | intentional in-window boundary; tests pin body | unchanged |
| `sched_track4_precloseout_1302` | cron `2 13 1 1 *` UTC | one-shot monitor/catch-up at 13:02:00Z | intentional window-end boundary | unchanged |
| `sched_self_update` | every 6h; :17:24 (00:17:24,06:17:24,12:17:24 Jan 1) | runs `./agentsctl update --check-cli` which queues supervisor+web restart | slot starts :17:24 outside, but update/restart can land in-window if slow/delayed | guard extended `&& ./agentsctl canary-slot clear --span 180`; `update.py` defers in-window; supervisor defers application |
| pm PR triage tick (anonymous) | every 20m; :17:24,:37:24,:57:24 | pm run can merge ready PRs; :57:24 run crosses :59:30 | :57:24 slot is in-window risk | guard extended `&& ./agentsctl canary-slot clear --span 240` (skips :57:24 pre-close); event-driven `pr_events` dispatch has no phase and remains unguarded |
| `sched_self_improvement` | every 15m; :02:24,:17:24,:32:24,:47:24 | dispatches slices whose later updates/merges execute asynchronously | dispatch slots outside, downstream actions can hit window | guard extended `--span 180`; downstream update/restart guarded |
| `sched_plan_tick` | every 20m; :07:31,:27:31,:47:31 | task creation only | outside windows | no guard needed |
| `sched_worktree_lifecycle` | every 30m; :17:24,:47:24 | zero-LLM worktree git cleanup | outside windows | no guard needed |
| `sched_dead_settle` | every 30m; :01:24,:31:24 | zero-LLM DB settle, off-loop | in-window but no restart/merge/deploy | no guard needed |
| `sched_maintenance` | cron `10 6 * * *` America/New_York = 11:10Z | zero-LLM maintenance job | outside windows | no guard needed |
| `sched_runtime_prune` | cron `20 6 * * *` America/New_York = 11:20Z | prune task, no restart per body | outside windows | no guard needed |
| `sched_public_sync` | every 15m; :00:54,:15:54,:30:54,:45:54 | zero-LLM public-repo squash merge only; no home restart/deploy (~11s observed) | in-window, off-loop, no private restart/merge/deploy | no guard needed (audited) |
| `sched_ops_loopback_weekly` | cron `0 6 * * *` UTC = 06:00Z | outbox loopback task, read-only/outbox | in-window :00 boundary, no restart/merge/deploy | no guard needed |
| `sched_office_catch_up` | cron `30 7 * * mon-fri` America/New_York = 12:30Z, location office | runs `./agentsctl update` on office host | in-window | `update.py` defers in-window (global guard) |
| `sched_corpus_refresh` | cron `0 7 * * mon` UTC | zero-LLM, next 2027-01-04 | after gate | unchanged |
| `sched_resources_weekly` | cron `0 9 * * mon` America/New_York, next 2027-01-04 14:00Z | task, after gate | after gate | unchanged |
| `sched_branch_hygiene` | cron `5 8 * * tue` UTC, next 2027-01-05 | zero-LLM, after gate | after gate | unchanged |
| `sched_panel_hygiene` | cron `15 8 * * wed` UTC, next 2027-01-06 | zero-LLM, after gate | after gate | unchanged |
| `sched_track4_retirement_reaudit` | cron `15 13 15 1 *` UTC, 2027-01-15 | task, after gate | after gate | unchanged |
| annual soak/expansion schedules | Dec 2027 / 2026-12-31 03:30Z | previous/past or after gate | irrelevant to Jan 1 pre-close | unchanged |
| host `agentsctl-update.timer` | OnCalendar=hourly + RandomizedDelaySec=120 = :00:00..:02:00 every hour | runs `agents-update-tick` -> `./agentsctl update` (release activate + restart queue) | real in-window collision; tick.log observed applied/restarted at 18:45/18:47 and 20:00Z Dec 31 | `update.py` defers in-window (`changed=0`, `deferred:canary-slot`); scheduled `sched_self_update` at :17:24 remains the safe deploy path |
| host `agentsctl-watchdog.timer` | OnUnitActiveSec=60s every minute | crash-loop repair/rollback restarts only when supervisor unhealthy | routine tick no restart; remedial action can occur any minute | safety path, not guarded |
| host `agentsctl.service` | systemd `Restart=always` | respawn on crash | unscheduled | not guarded |

## Guard implementation

- `system/agentsctl/canary_slot.py`: active from `2026-12-25T13:04:05Z` to
  `2027-01-01T13:04:05Z`; guarded window = quarter-hour -30s..+120s;
  `operation_overlap(now, span_seconds)` reports any overlap; inert after gate.
- `./agentsctl canary-slot status|clear [--span N] [--now ISO] [--json]`:
  read-only CLI used by schedule guards; `clear` exits 0 safe / 1 guarded.
- `system/config/schedules.json`: `sched_self_update` and
  `sched_self_improvement` guards append `&& ./agentsctl canary-slot clear
  --span 180`; pm PR Triage tick guard appends `--span 240`.
- `system/agentsctl/update.py`: when `[now, now+120s]` overlaps a guarded
  window, return `changed=0`, `restart=web=deferred:canary-slot` before any
  fetch/release/activate/restart-queue (no production mutation).
- `system/agentsctl/supervisor.py`: `_restart_if_requested` and
  `_drain_web_request` keep queued restart/web requests pending during a
  guarded window (dispatch paused, scheduler jobs still fire) and apply them
  once the window closes.
- Regression tests: `system/tests/test_track4_slot_guard.py`.

## Limits

- Event-driven pr_events triage has no schedule phase; an event can enqueue pm
  any minute. Its merge action is still subject to the policy prose; the
  scheduler guard only covers the 20m backstop tick.
- Manual `./agentsctl deploy apply/activate` swaps the release symlink inside a
  window if an operator runs it then; the supervisor restart application is
  still deferred by the guard.
- The host `agentsctl-watchdog.timer` and systemd crash respawn remain safety
  paths and are not suppressed.
