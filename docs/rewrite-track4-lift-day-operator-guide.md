# Track 4 lift-day operator guide (2027-01-01 freeze lift)

Status: current, owner `ops`, author `generalist`, 2026-12-31, base `origin/main` `7240c70`, message `msg_179874228114864ca1e`. Docs-only: this guide flips no flag, edits no `copilot.env`, `system/config/org.json`, `system/config/schedules.json`, `rewrite.freeze` or SI row. Companion audit: `docs/rewrite-track4-lift-day-audit-2026-12-31.md`; full procedure and rationale: `docs/rewrite-si-reenable-runbook.md`.

Summary: Run this checklist in order on 2027-01-01 from the org root. The earliest freeze lift is after 2027-01-01T13:04:05Z (panel 13:04:03Z), the gate tick fires 13:15Z and the G5 re-audit fires 13:20Z. Do not run the freeze-lift write until the pre-lift GO re-check prints `verdict=GO go=true blocking=[] G4=go G5=go`; roll back with the section 10 append if a trigger fires.

## 0. Slot guard (whole sequence)

Through 13:04:05Z no `./agentsctl update`, restart, deploy or merge in the quarter-hour canary slot windows (:00/:15/:30/:45, metrics dispatch :19, panel +1m05; avoid 30s before through 2m after). Do not edit flags, `copilot.env`, SI rows or budgets in this sequence (`docs/rewrite-si-reenable-runbook.md:127`, `docs/behaviour-contract.md:560-593`).

## 1. 12:45Z pre-closeout monitor (`sched_track4_precloseout_1245`)

Fires 2027-01-01T12:45Z (`cron: 45 12 1 1 *`, UTC, home, high priority, outside window); follow its body (`system/config/schedules.json:229-243`). Read-only checks:

```bash
./agentsctl track4 onweek --json   # exits 1 before 13:04:05Z by design; judge only the JSON fields
./agentsctl schedules --json       # confirm sched_metrics_v2_shadow last_run 12:45:19Z, next_run 13:00:19Z
```

Expected after the 12:45:25Z row lands: `canaries.metrics_v2.coverage.rows=659`, `last_ts` at/near 12:45:25Z, errors and differences 0, gap/first/last ok. Report `CLEAN|MISS` to `main` per the schedule body (`system/config/schedules.json:229-243`).

The 6h `sched_track4_onweek_health` report to `main` also echoes the informational `canaries.metrics_v2.coverage.missed_slots` list and `missed_slots_count` (nominal quarter-hour +25s grid, +/-90s tolerance, waived `KNOWN_STALL_GAPS` slots excluded); a named metrics_v2 miss is a zero-slack miss and triggers the pre-authorized zero-LLM catch-up row per `main.track4-gate-pregate-coverage-ruling-2026-12-31` before 2027-01-01T13:04:05Z:

```bash
# Gap-safe catch-up: no --now only if it runs before the next :15 row lands.
# Otherwise stamp the row inside the missed slot gap (missed nominal slot + 25s):
python3 -m system.agentsctl.scheduler_job --home /home/user/projects/agents \
  --job metrics-v2-shadow --schedule-id sched_metrics_v2_shadow \
  --slot <missed nominal slot> --now <missed nominal slot + 25s>
```

A catch-up appended after the next scheduled row has landed cannot repair `gap_ok` unless `--now` stamps it inside the gap: `metrics_shadow.run` uses the explicit `--now` as `record['ts']` (UTC `%Y-%m-%dT%H:%M:%SZ`) so the row splits the >1800s (`canary_gap:metrics_v2`) gap into two <=15m pairs. The manual `python3 -m` run imports the shared checkout code, so the merged change is live without a supervisor restart.

## 2. 13:02Z final in-window check (`sched_track4_precloseout_1302`)

Fires 2027-01-01T13:02Z (`cron: 2 13 1 1 *`, UTC, home, high priority, outside window); follow its body (`system/config/schedules.json:244-258`).

```bash
./agentsctl track4 onweek --json   # exits 1 before 13:04:05Z by design
# ONLY if the 13:00:25Z row has not landed (rows <= 659 or last ts before 13:00:00Z):
# main pre-authorizes this catch-up before the window closes at 13:04:05Z
python3 -m system.agentsctl.scheduler_job --home /home/user/projects/agents \
  --job metrics-v2-shadow --schedule-id sched_metrics_v2_shadow --slot 2027-01-01T13:00:19Z
# If the next scheduled row has already landed or the ledger shows a >1800s gap,
# add: --now 2027-01-01T13:00:50Z   (missed nominal slot 13:00:25Z + 25s)
```

A catch-up appended after the next scheduled row has landed cannot repair `gap_ok` unless the row is stamped inside the gap with `--now <missed nominal slot + 25s>` (the manual run imports the shared checkout code; no supervisor restart). The literal 659-row waiver applies only when `gap_ok=true` (`max_unwaived_gap_seconds<=1800`).

Expected final ledger: rows 660 with `last_ts` at/near 13:00:25Z, or 659 after the pre-authorized catch-up. Report `CLEAN|CAUGHT-UP|MISS` to `main` per the schedule body (`system/config/schedules.json:244-258`).

## 3. 13:04:05Z window close

The fixed canary window closes (last in-window slot 13:00:19Z, row at/near 13:00:25Z); the slot guard ends. If the final ledger is 659 rows, step 4's armed one-shot `sched_track4_g2_waiver` (ops, 13:06Z) records the G2 waiver before the 13:15Z gate tick (`docs/rewrite-si-reenable-runbook.md:127`, `docs/behaviour-contract.md:560-593`). The 6h on-week report names missed nominal metrics_v2 slots in `missed_slots`/`missed_slots_count`; a named miss before this close is remediated only by the pre-authorized catch-up row (`main.track4-gate-pregate-coverage-ruling-2026-12-31`).

## 4. G2 659-row coverage waiver (only if final metrics_v2 rows == 659)

Recording window: between 2027-01-01T13:04:05Z and the 13:15Z gate tick. The armed one-shot `sched_track4_g2_waiver` (ops, 13:06Z; annual cron `6 13 1 1 *` UTC, 2027-01-01 guard, location home, outside window, type task, priority high) makes the record in that window per `docs/rewrite-si-reenable-runbook.md:80-105`: it writes the shared fact only when `canaries.metrics_v2.coverage.rows == 659` and every ruling condition holds, skips when rows >= 660, and reports the ledger and drift to `main`. Manual `main` -> `ops` fallback if the one-shot misses or `main` is still to record it after a 13:15Z `no_go` report: run the paste-ready command below as `ops`:

```bash
./agentsctl memory write --agent ops --scope shared \
  --key rewrite.g2.waiver-2027-01-01 \
  --value 'stage=metrics_v2; rows=659; slots=672; min_rows=660; min_ratio=0.98; env_mode=post_closeout; panel_stage=panel_static_v2; gate=G2; ruling=main.track4-gate-pregate-coverage-ruling-2026-12-31; date=2027-01-01'
```

The runtime JSON alternative is `docs/rewrite-si-reenable-runbook.md:99-102`; verify at the gate tick per `docs/rewrite-si-reenable-runbook.md:105`. Skip when rows == 660 (`docs/rewrite-si-reenable-runbook.md:16`).

## 5. 13:15Z gate tick (`sched_track4_retirement_verify`)

The one-shot gate tick fires automatically (`cron: 15 13 1 1 *`, UTC, home, job `track4-onweek-verify`, outside window, 2027-01-01 UTC guard; `system/config/schedules.json:186-198`). It writes `runtime/usage/track4_onweek/report.json` and queues the at-gate report to `main` once; the 6h health job suppresses repeats after the lift (`docs/rewrite-si-reenable-runbook.md:127`, `docs/behaviour-contract.md:560-593`). Read-only confirmation:

```bash
./agentsctl track4 onweek --json
```

With 659 rows the step 4 record must show `canaries.metrics_v2.coverage.waived=true` (`docs/rewrite-si-reenable-runbook.md:105`).

## 5a. Dispatch the G4 reviewer parity audit (`sched_track4_g4_dispatch` 13:18Z; manual `main` fallback)

The armed one-shot `sched_track4_g4_dispatch` (`system/config/schedules.json:393-408`; reviewer, location home, tz UTC, `cron: 18 13 1 1 *`, 2027-01-01 UTC guard, outside window, type task, priority high, project `agents`) fires 2027-01-01T13:18Z, after the 13:15Z `sched_track4_retirement_verify` tick writes `runtime/usage/track4_onweek/report.json` and before the 13:20Z `sched_track4_g5_reaudit`, and dispatches a fresh `reviewer` task for the 2027-01-01 lift-day G4 independent parity audit (`docs/rewrite-si-reenable-runbook.md:18`). While `sched_track4_g4_dispatch` is armed, `main` does NOT send a second manual G4 task: manual `main` -> `reviewer` dispatch (same skeleton, `Trigger: risk:cutover` line kept) is the fallback only if the one-shot missed or was cancelled at enqueue (check `./agentsctl ls` for a cancelled `reviewer` row with `code=review_trigger`). The task must carry a `Trigger:` line (`Trigger: risk:cutover`; `risk:cut-over` also normalizes), else it is cancelled at enqueue with `code=review_trigger` (`org/ROLES.md:48-54`, `system/agentsctl/inbox.py:1171-1212`, `:1449-1479`, `system/agentsctl/preflight.py:352-384`, `:72`). Paste-ready skeleton: `docs/rewrite-parity-audit-readiness.md:2119-2130` (`docs/rewrite-parity-audit-readiness.md:2094-2153` sec 8; `Trigger: risk:cutover` at `:2125`).

`reviewer` runs Steps 0-7 of `docs/rewrite-parity-audit-readiness.md` sec 5 (`docs/rewrite-parity-audit-readiness.md:717-1930`) and sends the Step 7 report to `main` (`docs/rewrite-track4-parity-audit-step7-report-rehearsal-2026-12-28.md:148-181`). Only after that report does `main` record `rewrite.g4.parity-verdict-2027-01-01` in step 6 (`docs/rewrite-si-reenable-runbook.md:36-42`). G5 stays on the 13:20Z `sched_track4_g5_reaudit` task (`system/config/schedules.json:214-228`, `docs/rewrite-si-reenable-runbook.md:19`).

## 6. Record G4 and G5 verdicts (before the GO re-check)

Rules, accepted inputs, fail-closed cases and red forms: `docs/rewrite-si-reenable-runbook.md:25-56`. G4 is recorded by `main` after the reviewer Step 7 report from step 5a; G5 is recorded by `ops` after the 13:20Z `sched_track4_g5_reaudit` task (`system/config/schedules.json:214-228`, `docs/rewrite-si-reenable-runbook.md:19`). Paste-ready green commands (`docs/rewrite-si-reenable-runbook.md:36-56`):

```bash
./agentsctl memory write --agent main --scope shared \
  --key rewrite.g4.parity-verdict-2027-01-01 \
  --value 'verdict=green; gate=G4; owner=reviewer; date=2027-01-01; report=<message-id or path>'

./agentsctl memory write --agent ops --scope shared \
  --key rewrite.g5.retirement-reaudit-2027-01-01 \
  --value 'verdict=green; gate=G5; owner=ops; date=2027-01-01; audit=docs/rewrite-retirement-audit.md'
```

For a red verdict use the same keys with `verdict=red` (`docs/rewrite-si-reenable-runbook.md:44-45`); the G5 JSON alternative is `docs/rewrite-si-reenable-runbook.md:52-55`. The 13:15Z gate tick runs before the 13:20Z G5 re-audit; run the GO re-check below only after both G4 and G5 verdicts are recorded.

## 7. Pre-lift GO re-check (read-only, immediately before step 8)

Run the re-check in `docs/rewrite-si-reenable-runbook.md:58-64`:

```bash
./agentsctl track4 onweek --json | python3 -c 'import sys,json; g=json.load(sys.stdin)["lift_gates"]; print("verdict=%s go=%s blocking=%s G4=%s G5=%s" % (g["verdict"], str(g["go"]).lower(), g["blocking"], g["gates"]["G4"]["status"], g["gates"]["G5"]["status"]))'
```

Required output: `verdict=GO go=true blocking=[] G4=go G5=go` (`docs/rewrite-si-reenable-runbook.md:64`). If it is not GO, stop and record the blocking reason; do not lift. Also run the read-only pre-lift checks in `docs/rewrite-si-reenable-runbook.md:66-78` (v2 flags, freeze fact, config audit, schedule snippet).

Armed actor and manual fallback: the 13:45Z one-shot `sched_track4_lift_finalize` (ops, home, UTC, `cron: 45 13 1 1 *`, 2027-01-01 guard, outside window, type task, priority high; `system/config/schedules.json:378-392`) runs this re-check and lifts only on the exact `verdict=GO go=true blocking=[] G4=go G5=go` line; on any other output it writes no `rewrite.freeze` fact and reports the observed verdict, `go`, `blocking` and per-gate G4/G5 status to `main`, naming whether the blockers are pending manual records (G4/G5) or a `no_go` gate. Manual fallback when G4/G5 land after 13:45Z: `main` dispatches `ops` with `Track 4 lift: run pre-lift GO re-check and freeze-lift write` (steps 7-9 unchanged).

## 8. Freeze-lift write (`ops`)

Only after step 7 prints the required GO line. Paste from `docs/rewrite-si-reenable-runbook.md:107-118`:

```bash
./agentsctl memory write --agent ops --scope shared --key rewrite.freeze \
  --value 'active=false; decision=rewrite.option-c-scope-and-freeze-2026-12-22; since=2026-12-22; mode=rewrite-slices; resume=Track 4'
```

Last-wins: the appended `active=false` line overrides the older `active=true` line; do not remove the stale line and do not write a second conflicting state line in the same run (`docs/rewrite-si-reenable-runbook.md:118`).

The armed 13:45Z one-shot `sched_track4_lift_finalize` makes this write on the exact GO line and is idempotent: if `rewrite.freeze` already shows `active=false` when it fires, it appends no second state line and only runs step 9. Manual `main` -> `ops` dispatch (`Track 4 lift: run pre-lift GO re-check and freeze-lift write`) remains the fallback when G4/G5 land after 13:45Z.

## 9. Post-lift verification (paste outputs into the lift journal and report)

Run the six checks and match the expected result for each row in `docs/rewrite-si-reenable-runbook.md:129-139`:

```bash
./agentsctl memory page --key rewrite.freeze --max-chars 300                    # expected: runbook:133
./agentsctl work has-work --agent main --backlog-idle --backlog-max-in-progress 3 --json  # :134
./agentsctl config --json                                                        # :135
./agentsctl track4 onweek --json                                                 # :136
python3 - <<'PY'                                                                 # :137
import json
for s in json.load(open("system/config/schedules.json")):
    if s.get("id") in ("sched_self_improvement", "sched_expansion_week_verify", "sched_track4_retirement_verify", "sched_track4_g5_reaudit", "sched_track4_onweek_health", "sched_track4_retirement_reaudit"):
        print(s["id"], "every="+str(s.get("every")), "cron="+str(s.get("cron")), "enabled="+str(s.get("enabled")))
PY
./agentsctl backlog doctor --json                                                # :138
```

## 10. Rollback append (only if a trigger fires; do not run on a clean lift)

Trigger list: `docs/rewrite-si-reenable-runbook.md:226`. Paste from `docs/rewrite-si-reenable-runbook.md:213-226`:

```bash
./agentsctl memory write --agent ops --scope shared --key rewrite.freeze \
  --value 'active=true; decision=rewrite.option-c-scope-and-freeze-2026-12-22; since=2026-12-22; mode=rewrite-slices; resume=Track 4'
```

Verify per `docs/rewrite-si-reenable-runbook.md:224`: freeze fact shows `active=true`; guard JSON shows `rewrite_freeze=true` and `backlog_ready_floor_waived=true`; config remains `ok=true`/`unread=0`; `backlog add` refuses again without `--allow-during-freeze`. Rollback does not undo a recorded gate or clock (`docs/rewrite-si-reenable-runbook.md:226`).

## 11. Follow-on after the lift

Refill the 25-ready floor and close legacy uncited rows per `docs/rewrite-si-reenable-runbook.md:140-184`; resume the 15m/depth-3 tick and first-tick checklist per `docs/rewrite-si-reenable-runbook.md:186-211`.

## Limits and owner follow-ups

Docs-only checklist; the authoritative procedure remains `docs/rewrite-si-reenable-runbook.md`. Audit evidence and the code-side citation drift (since fixed in PR #1943, commit `083224e`; see the audit's follow-up status) are in `docs/rewrite-track4-lift-day-audit-2026-12-31.md`. `ops` owns the freeze fact, verdict records and post-lift checks; `main` owns the gate decision and G4 recording; `reviewer` owns the G4 verdict. Re-run the pre-lift GO re-check at lift time instead of relying on a stale report.
