# SI loop re-enable runbook (Track 4 deliverable 3)

Status: current, owner `ops` (freeze lift and backlog closure) with `main` (gate decision), author `generalist`, 2026-12-25. Docs-only: flips no flag, edits no `copilot.env`, `system/config/org.json`, `system/config/schedules.json`, `rewrite.freeze` or SI row. Companion to `docs/rewrite-si-loop-readiness-audit.md` and `docs/rewrite-retirement-audit.md`.

Summary: `rewrite.freeze` stays `active=true` until every gate in section 1 is green; the earliest eligible lift is after 2027-01-01T13:04:05Z (panel 13:04:03Z) and after the 2026-12-31T03:30Z expansion close-out. Then `ops` records `rewrite.freeze` with `active=false` (decision preserved), restores the 25-ready floor through researcher -> ops -> resources, and `main` resumes the 15m/depth-3 SI tick.

## 1. Gate checklist before lifting the freeze

The readiness audit records the eligibility gates as unmet and the current freeze state (`docs/rewrite-si-loop-readiness-audit.md:18-68`, `:122-131`). Every gate below must be green in one recorded check before `ops` lifts the freeze; any fail means no lift and a recorded deferral.

| Gate | Owner | Pass threshold | Evidence / check |
|---|---|---|---|
| G1 five v2 flags plus panel `on` continuously for 7x24h | `ops` | `AGENTS_GUARD_ENGINE_V2`, `AGENTS_PROMPT_BUILDER_V2`, `AGENTS_RUNNER_STAGES_V2`, `AGENTS_METRICS_V2`, `AGENTS_PANEL_STATIC_V2` all `on` in `copilot.env:37-41`; supervisor-served flags live since 2026-12-25T13:04:05Z, panel since 13:04:03Z; no rollback or restart that drops a flag through 2027-01-01T13:04:05Z (panel 13:04:03Z). Any rollback restarts the clock | `docs/rewrite-si-loop-readiness-audit.md:20-50`, `docs/rewrite-retirement-audit.md:19-20`, `:44-48`; live proof is the restart records (`runtime/process.json`, `runtime/web.json`, `runtime/logs/supervisor.log`) plus `flag=on` matched canary rows, not `/proc` (`/proc` and the systemd user bus are hidden in the sandbox) |
| G2 green differential, shadow and canary evidence | `ops` (verdicts), `reviewer` (parity) | All five replacements green: guard corpus 45,230/45,230 differences=0 and host-day 9,327 rows / 9,326 matched / 1 waived ruling, 0 errors; prompt 1,903/1,903 byte-identical and host-day 252/252 matched; runner host-day 2,888/2,888 matched; panel host-day 96/96 and verdict 112/112; metrics 99/99 (97/97 slots, 0 errors); post-flip canary rows `flag=on` matched; week-`on` canaries show 0 errors and 0 unmatched rows (an unmatched row needs an explicit main ruling or is FAIL) | Gate verdicts `msg_1798175178341e5af89`, `msg_179819203033555d907`, `msg_17981976185092f7408`; `docs/rewrite-retirement-audit.md:44-48`; re-check `runtime/usage/shadow/{metrics_v2,panel_static_v2}.jsonl` at lift time |
| G3 expansion window close-out green | `ops` | Tracked window 2026-12-24T03:15Z..2026-12-31T03:15Z closes and `sched_expansion_week_verify` fires 2026-12-31T03:30Z; `expansion_profile.compare` shows expansion runs > 0; the after row is recorded in `docs/behaviour-contract.md` sec 14 and both audits are refreshed; baseline caps restored per the schedule body. `runs=0` or a missing window is FAIL/needs_input, not green | `docs/behaviour-contract.md:832-875`, `system/config/schedules.json:138-151`, `docs/rewrite-si-loop-readiness-audit.md:29`, `:48-50`; gate cannot pass before 2026-12-31T03:30Z |
| G4 reviewer parity audit green | `reviewer` | Independent parity audit (msg_179821174650089b957, in flight) completes with an explicit green verdict: no unexplained divergence on the five routers, corpus/shadow evidence or canary streams | Reviewer report/verdict; any unexplained divergence blocks the lift |
| G5 ops retirement re-audit green | `ops` | `docs/rewrite-retirement-audit.md` refreshed at/after 2027-01-01T13:04:05Z states the week-`on` condition is met for every flag and the deferred-reason column is resolved | `docs/rewrite-retirement-audit.md:91-108` |
| G6 retirement PR merged or explicit deferral decision | `main` with human if asked | Readiness audit Condition 2 requires either (a) a follow-up retirement PR merged removing the flags and old modules named in the audit, or (b) an explicit deferral decision recorded as a shared memory fact and in the retirement audit, by the human or `main`, naming the deferred scope and re-audit date. The current deferred audit alone does not count | `docs/rewrite-si-loop-readiness-audit.md:52-68`; `docs/rewrite-retirement-audit.md:103-108` |
| G7 state hygiene and no hidden drift | `ops` | `./agentsctl memory page --key rewrite.freeze` still shows `active=true` with decision/mode/resume unchanged; `./agentsctl config --json` shows `ok=true`, `unread=0`; `sched_self_improvement` is `every=15m`, `enabled=true`; no malformed freeze state, backlog conflict/stale file or cadence drift | `system/agentsctl/freeze.py:57-120`, `system/agentsctl/cli.py:6745-6781`, `system/agentsctl/schedule_store.py:217-243` |

Read-only pre-lift checks (run from the org root; current observed output is in the PR body):

```bash
grep -nE '^AGENTS_(GUARD_ENGINE_V2|PROMPT_BUILDER_V2|RUNNER_STAGES_V2|PANEL_STATIC_V2|METRICS_V2)=' copilot.env
./agentsctl memory page --key rewrite.freeze --max-chars 300
./agentsctl config --json | python3 -c 'import sys,json; d=json.load(sys.stdin); print({"ok":d["ok"],"unread":d["unread"],"counts":d["counts"]})'
python3 - <<'PY'
import json
for s in json.load(open("system/config/schedules.json")):
    if s.get("id") in ("sched_self_improvement", "sched_expansion_week_verify"):
        print(s["id"], "every="+str(s.get("every")), "cron="+str(s.get("cron")), "enabled="+str(s.get("enabled")))
PY
```

## 2. Freeze-lift mechanics

Perform only after G1-G7 are green, in the same recorded run/thread:

```bash
./agentsctl memory write --agent ops --scope shared --key rewrite.freeze \
  --value 'active=false; decision=rewrite.option-c-scope-and-freeze-2026-12-22; since=2026-12-22; mode=rewrite-slices; resume=Track 4'
```

Keep `decision=rewrite.option-c-scope-and-freeze-2026-12-22`, `mode=rewrite-slices` and `resume=Track 4`; `since` is informational only (`system/agentsctl/freeze.py:57-85`, `:124-126`; `system/agentsctl/cli.py:6840`). No restart is needed: `freeze.read` reads the shared facts file on each guard call (`system/agentsctl/freeze.py:88-120`, called at `system/agentsctl/cli.py:6745`). The fact write is the only state change; it adds no flag, schedule, `org.json` key or SI row.

How the guard behaves once unfrozen (validate against these paths):

- `freeze.read` returns `active=false` from the state fact (`system/agentsctl/freeze.py:88-120`); `backlog_add_refusal` returns empty so `backlog add` is allowed again without `--allow-during-freeze` (`system/agentsctl/freeze.py:143-147`, `system/agentsctl/cli.py:9634-9666`), though a row still needs a contract citation (`system/agentsctl/backlog.py:829-833`).
- `work has-work` still exits 2 on a malformed freeze state, backlog error, stale checkout or `sched_self_improvement` cadence/disabled drift (`system/agentsctl/cli.py:6745-6781`, `system/agentsctl/schedule_store.py:217-243`).
- With `freeze_active=false`, the 25-ready floor is no longer waived: a shortfall sets `backlog_ready_floor_ok=false` and `backlog_ready_floor_warning` but does not skip the tick (`system/agentsctl/backlog.py:32`, `system/agentsctl/cli.py:6784-6796`, `:6822-6831`). The pipeline depth cap applies again: `work = work and (backlog_idle or freeze_active)` (`system/agentsctl/cli.py:6800`), so exit 0 while fewer than 3 rows are `in_progress` and `main` is free, exit 1 at depth 3 or while `main` is busy (`system/agentsctl/cli.py:6882`).
- JSON reports `rewrite_freeze=false`, `rewrite_freeze_source=state`, the floor fields and `backlog_uncited_contract`; `rewrite_freeze_next` is omitted (`system/agentsctl/cli.py:6794-6799`, `:6820-6845`).

Post-lift verification (paste the exact outputs into the lift journal and report):

| Check | Command | Expected result / threshold |
|---|---|---|
| Freeze fact | `./agentsctl memory page --key rewrite.freeze --max-chars 300` | `active=false; decision=rewrite.option-c-scope-and-freeze-2026-12-22; since=2026-12-22; mode=rewrite-slices; resume=Track 4` |
| Guard state | `./agentsctl work has-work --agent main --backlog-idle --backlog-max-in-progress 3 --json` | `rewrite_freeze=false`, `rewrite_freeze_source=state`, `backlog_ready=0`, `backlog_ready_floor=25`, `backlog_ready_floor_ok=false`, `backlog_ready_floor_waived=false`, non-empty `backlog_ready_floor_warning`, no `rewrite_freeze_next`; exit 0 or 1 is informational (depends on `main` busy/depth) |
| Config audit | `./agentsctl config --json` | `ok=true`, `unread=0` (`counts` read=19, local_override=3) |
| Schedule store | schedule snippet in section 1 | `sched_self_improvement every=15m cron=None enabled=True`; `sched_expansion_week_verify every=None cron=30 3 31 12 * enabled=True` |
| Backlog doctor | `./agentsctl backlog doctor --json` | `ok=true`, 0 findings after closure; before closure it exits 1 with the 22 `missing_contract_citation` findings |

## 3. Restoring the 25-ready floor and closing the legacy uncited rows

Normal split (never bypassed): `researcher` writes a cited findings doc of paste-ready `area | item | size | owner` rows -> `ops` adds accepted rows with `./agentsctl backlog add` (the only row writer) -> `resources` classifies and staffs them; `main` never writes rows (`org/SELF-IMPROVEMENT.md:166-178`, `:200-216`; `docs/behaviour-contract.md:407-470`). New rows must cite a contract section or `backlog add` refuses them (`system/agentsctl/backlog.py:760-835`, `:829-833`).

### Bounded closure plan for the 22 legacy rows (`backlog_uncited_contract`)

Closure owner is `ops` for every row. No row is edited in this slice. `ops` updates each open row's Notes cell with the exact citation `docs/behaviour-contract.md section N` while preserving its existing Notes and status; citation closure does not promote a parked `pending` row to `ready`:

```bash
./agentsctl backlog set-status --id SI-223 --state pending \
  --note "<existing Notes text> Cites docs/behaviour-contract.md section 1."
```

`--note` replaces the Notes cell, so re-include the existing text (`org/SELF-IMPROVEMENT.md:161-165`). `pending` and `in_progress` are writable states (`system/agentsctl/backlog.py:38`, `:667-691`); use `--state in_progress` for SI-221. SI-006 is `gated 2027-01-15` and `gated` is not writable through `set-status`, so `ops` preserves the gate date in the row-close PR edit (or restores it when the gate date is reached) instead of passing `--state pending`.

| Row | What it is | Contract section / schedule |
|---|---|---|
| SI-006 | Weekly digest of SI items instead of one mail per item | section 6 Schedules; weekly digest schedule, gated 2027-01-15, only if >3 items/week |
| SI-158 | Flaky-verify report (`metrics verify` flips) | section 2 Result shape (verify receipts); report, no schedule |
| SI-177 | JSON-aware tool-result summarizer | section 5 Memory injection (prompt composition); no schedule |
| SI-179 | `view` output cap with outline fallback | section 5 Memory injection (prompt composition); no schedule |
| SI-221 | Typed handoff inputs on `next_actions` | section 1 Message lifecycle; in_progress, no schedule |
| SI-223 | Root-task state ledger | section 1 Message lifecycle (prompt excerpt also section 5); parked pending |
| SI-224 | Root chain max messages (`chain_guard`) | section 1 Message lifecycle; parked pending |
| SI-225 | Required env-key preflight | section 11 Role config (config key audit also section 8); parked pending |
| SI-226 | Edit secret scan | section 3 Guard rules; parked pending |
| SI-227 | Tool-result secret redaction | section 3 Guard rules; parked pending |
| SI-228 | Result output secret guard | section 2 Result shape; parked pending |
| SI-229 | Verify-feedback stage model | section 2 Result shape (spend also section 14); parked pending |
| SI-230 | Task-level ask mode | section 3 Guard rules; parked pending |
| SI-233 | Agent profile prompt cap | section 11 Role config; parked pending |
| SI-234 | Root chain graph | section 1 Message lifecycle; parked pending |
| SI-235 | Task message variables | section 1 Message lifecycle; parked pending |
| SI-236 | Repo-map cache | section 5 Memory injection (prompt composition); parked pending |
| SI-237 | Repo-map relevance order | section 5 Memory injection (prompt composition); parked pending |
| SI-240 | Per-task tool subset | section 3 Guard rules; parked pending |
| SI-241 | Conditional `next_actions` | section 1 Message lifecycle; parked pending |
| SI-242 | Memory forget | section 5 Memory injection (memory store); parked pending |
| SI-244 | Per-project post-edit lint | section 3 Guard rules (project hooks/post_edit_lint); parked pending |

Closure acceptance: `./agentsctl backlog doctor --json` returns `ok=true` with 0 findings (baseline: 22 `missing_contract_citation`), and the guard JSON shows `backlog_uncited_contract_count=0`. Refill acceptance: researcher findings doc is cited and bounded to one pass; `ops` adds rows with `backlog add` (no `--allow-during-freeze` needed after lift); `resources` classifies/staffs; stop when `backlog_ready >= 25` (`backlog_ready_floor_ok=true`). If nothing is worth doing, record that the backlog stays below the floor rather than padding it (`org/SELF-IMPROVEMENT.md:200-203`). Do not promote the 20 parked `pending` rows to inflate the floor without a staffing decision.

## 4. Resuming the 15m/depth-3 cadence and first tick

`sched_self_improvement` is already configured at `every: 15m`, `enabled: true` (`system/config/schedules.json:163-174`); `work has-work --backlog-idle` refuses the slot (exit 2, `schedule_error`) if the cadence or enabled flag drifts (`system/agentsctl/schedule_store.py:217-243`, `system/agentsctl/cli.py:6765-6781`). The schedule guard is `work has-work --agent main --backlog-idle --backlog-max-in-progress 3 && metrics budget ...` (`system/config/schedules.json:172`), enforcing pipeline depth 3 and the 250M/7d cap (`docs/behaviour-contract.md:407-470`, `org/SELF-IMPROVEMENT.md:189-216`).

First-tick checklist after the lift:

1. Read `./agentsctl memory page --key rewrite.freeze` and confirm `active=false`; confirm the guard JSON has `rewrite_freeze=false`, no `backlog_error`, `freeze_error` or `schedule_error`.
2. If `backlog_ready < 25`, launch the bounded refill pass (researcher -> ops `backlog add` -> resources); do not pick a parked `pending` row unless it was staffed and marked `ready`.
3. Count `in_progress` rows: at 3, report them and stop (depth 3); while fewer than 3 and a `ready` row exists, pick up to 3 total (prefer `ops`-owned, skip `blocked`), mark each `in_progress` with `./agentsctl backlog set-status --id SI-00N --state in_progress --note "<existing Notes> <ticket/PR ref>"`, and delegate via `next_actions` to the owning worker (`ops` system/CLI/config, `implementer` project code, `generalist` docs/glue) with paths and acceptance criteria.
4. If an item needs a human decision, mark it `blocked` with the exact question and take the next `ready` row. Never exceed 3 in flight in one tick; follow-up issues go to `ops` at priority high.
5. After the delegate finishes, update the row with the PR/result and send the human report (`org/SELF-IMPROVEMENT.md:554-568`):

```bash
./agentsctl outbox send --agent main --subject '[SELF-IMPROVE] <id> <title>' --body-file <file>
```

```text
Subject: [SELF-IMPROVE] SI-00N <short title>

What changed: <one or two sentences>
Where: <PR link / file path / config key>
Why it matters: <the user-visible or org-visible benefit>
Please test: <the exact thing to try, or "nothing to test - informational">
Feedback: reply to this mail with "keep", "drop", or what to change.
Next: <the next backlog item, or "backlog empty - next tick is a review pass">
```

## 5. Rollback path and limits

Rollback is one shared-fact update; `freeze.read` reads it immediately on the next guard call, with no restart or code/config edit (`system/agentsctl/freeze.py:88-120`, `system/agentsctl/cli.py:6745`):

```bash
./agentsctl memory write --agent ops --scope shared --key rewrite.freeze \
  --value 'active=true; decision=rewrite.option-c-scope-and-freeze-2026-12-22; since=2026-12-22; mode=rewrite-slices; resume=Track 4'
```

Rollback verification: `./agentsctl memory page --key rewrite.freeze --max-chars 300` shows `active=true`; `./agentsctl work has-work --agent main --backlog-idle --backlog-max-in-progress 3 --json` shows `rewrite_freeze=true`, `backlog_ready_floor_waived=true`, and still allows the rewrite tick at depth 3 (`system/agentsctl/cli.py:6786`, `:6800`, `:6835`); `./agentsctl config --json` remains `ok=true`, `unread=0`; `sched_self_improvement` stays `every=15m`, `enabled=true`; `./agentsctl backlog add` refuses again with the freeze reason unless `--allow-during-freeze` (`system/agentsctl/freeze.py:143-147`, `system/agentsctl/cli.py:9634-9666`). In-progress rows finish under their owners; no row is deleted and no old module is removed.

Trigger rollback on any post-lift regression: a flag/canary failure, a failed parity or retirement re-audit, a malformed freeze state, or a gate found false before the tick resumes. Rollback returns the loop to rewrite-slice dispatch; it does not undo any gate or clock already recorded.

Limits: this runbook adds no flag, `copilot.env` line, `org.json` key, schedule, SI row or code change. It does not cover the retirement PR or old-module deletion; `ops` owns the freeze fact, row closure and refill writes, `main` owns the gate decision and tick dispatch, `reviewer` owns the parity verdict, and the human receives the completion email only after a real SI item finishes.
