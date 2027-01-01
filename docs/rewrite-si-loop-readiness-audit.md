# SI loop re-enable readiness audit (Track 4 deliverable 3)

Status: **deferred** (eligibility gates); guard/row-rule gaps closed, owner `ops`
(with `main`), refreshed 2026-12-25 at origin/main `e123a64`. The deferred slice
made no state change, no freeze flip, no schedule, `org.json`, backlog-row,
schema or failure-corpus change. Section 3
gaps 1-3 (15m cadence guard, freeze-aware 25-ready floor audit, contract citation
rule) are closed by the Track 4 slice on branch `agent/ops/si-guard-gaps` (PR #1595); the
eligibility gates in section 1 remain unmet and `rewrite.freeze` stays
`active=true` even after the five v2 flags went `on` at 2026-12-25T12:53:32Z (live 13:04:05Z).
Updated 2026-12-31T03:30:00Z for the Track 3 phase 6 expansion-week close-out: the one-week shadow comparison is recorded in `docs/behaviour-contract.md` sec 14 and in the `AGENTS_EXPANSION_PROFILE` row below; baseline caps restored (expansion line removed, `copilot.env` sha `e998e9b1...`, supervisor restart 2026-12-31T03:35:52Z).

Decision: the Track 4 deliverable 3 gate is **not met**. `rewrite.freeze` stays
`active=true` (`mode=rewrite-slices`, `resume=Track 4`) and the SI loop stays on
rewrite-slice dispatch at the already-configured `every: 15m` cadence. All five v2
flags are now `on`; the seven-day clock runs to 2027-01-01T13:04:05Z. The two
gating conditions are audited in section 1; the cadence, 25-ready floor and contract-citation gaps are in sections 2-3.

## 1. Eligibility gates (unmet)

### Condition 1: every Track 3 replacement router flag landed and has been `on` for a week with green differential and shadow comparison

| Track 3 phase | PR / merge time | Flag on main | State | Differential / shadow | Met? |
|---|---|---|---|---|---|
| 1 typed config and schedule store | #1570 merged 2026-12-23T11:21:25Z | none (direct store, inline fallback) | live | config/schedule tests pass; no flag to shadow | n/a, no router flag |
| 2 guard engine v2 | #1574 merged 2026-12-23T13:17:37Z | `AGENTS_GUARD_ENGINE_V2` | default `off` (`system/agentsctl/guard_router.py:1-21`); `on` live since 2026-12-25T13:04:05Z (flipped 12:53:32Z; supervisor pid 2461058 build `e123a64`) | corpus differential on refreshed manifest `fa4d7d63...` (guard 45,230 / prompt 2,051 / result 1,639) compared=45,230 differences=0; host-day soak window Tfix=2026-12-24T09:04:48Z..2026-12-25T09:04:48Z (PR #1603 `7e88aeb`, `runtime/usage/shadow/track4_soak.window.json`); `runtime/usage/shadow/guard_engine_v2.jsonl` 9,327 rows / 9,326 `matched=true` / 1 `matched=false` at 2026-12-25T00:13:15Z waived by ruling `msg_17981846314388dad01`, 0 errors; `sched_track4_soak_verify` 2026-12-25T09:17Z effective PASS `msg_179819203033555d907` (literal FAIL on waived row); shadow log stopped 13:03:34Z (14,066 rows) | **no** (earliest 2027-01-01T13:04:05Z) |
| 3 prompt builder v2 | #1576 merged 2026-12-23T13:58:11Z | `AGENTS_PROMPT_BUILDER_V2` | default `off` (`system/agentsctl/prompt_router.py:1-20`); `on` live since 2026-12-25T13:04:05Z (flipped 12:53:32Z; supervisor pid 2461058) | corpus shadow on refreshed manifest `fa4d7d63...` (guard 45,230 / prompt 2,051 / result 1,639): 1,903/1,903 byte-identical; Tfix window `runtime/usage/shadow/prompt_builder_v2.jsonl` 252/252 `matched=true`, 0 errors; `sched_track4_soak_verify` 2026-12-25T09:17Z effective PASS `msg_179819203033555d907`; shadow log stopped 12:47:38Z (382 rows) | **no** (earliest 2027-01-01T13:04:05Z) |
| 4 runner stages v2 | #1577 merged 2026-12-23T15:59:16Z | `AGENTS_RUNNER_STAGES_V2` | default `off` (`system/agentsctl/runner_router.py:1-21`); `on` live since 2026-12-25T13:04:05Z (flipped 12:53:32Z; supervisor pid 2461058) | per-stage/router tests green; Tfix window `runtime/usage/shadow/runner_stages_v2.jsonl` 2,888/2,888 `matched=true`, 0 errors; `sched_track4_soak_verify` 2026-12-25T09:17Z effective PASS `msg_179819203033555d907`; shadow log stopped 13:03:55Z (4,386 rows) | **no** (earliest 2027-01-01T13:04:05Z) |
| 5 CLI/metrics v2 | #1578 merged 2026-12-23T21:20:51Z (`ae4f102`) | `AGENTS_METRICS_V2` | default `off` (`system/agentsctl/metrics_router.py:32-42`); `on` live since 2026-12-25T13:04:05Z (flipped 12:53:32Z; supervisor pid 2461058) | `test_metrics_v2` and `test_concise_policy` green; canary `sched_metrics_v2_shadow` since 2026-12-24T10:45:35Z (PR #1601 `53dca90`): in-window 97/97 `matched=true` `flag=off`, 0 `matched=false`, 0 errors, `changed_blocks` empty; `sched_metrics_v2_soak_verify` 2026-12-25T11:15Z PASS 99/99, 97/97 slots, 0 errors (`msg_17981976185092f7408`); post-flip canary row 2026-12-25T13:15:25Z `flag=on` `matched=true` | **no** (earliest 2027-01-01T13:04:05Z) |
| 6 expansion profile trial | #1579 merged 2026-12-23T18:15:21Z | `AGENTS_EXPANSION_PROFILE` | baseline default; trial cap profile, not a retirement router | tracked live expansion window 2026-12-24T03:15Z..2026-12-31T03:15Z under `AGENTS_EXPANSION_PROFILE=track3-expansion-2026-12` (`docs/behaviour-contract.md` sec 14, `runtime/usage/shadow/expansion_profile.window.json`, `sched_expansion_week_verify` 2026-12-31T03:30Z); one-week shadow close-out recorded 2026-12-31T03:30Z: window 2026-12-24T03:15Z..2026-12-31T03:15Z baseline 3 runs (2 completed, 1 failed; completion rate 0.6667; 0.3333 failures per run; $1.3825; 0 merges; cost per merge null) vs expansion 2,204 runs (1,989 completed, 189 failed; completion rate 0.9025; 0.0858 failures per run; $158.8177; 120 merges; $1.3235 per merge); baseline caps restored 2026-12-31T03:35Z; close-out complete before SI re-enable | **no** (earliest 2027-01-01T13:04:05Z; expansion close-out recorded 2026-12-31T03:30Z) |
| 6 web panel static v2 (switch prep) | #1588 merged 2026-12-23T21:40:03Z (`cd8c77a`) | `AGENTS_PANEL_STATIC_V2` | default `off` (split `static/panel/` shell/assets); `on` live since 2026-12-25T13:04:03Z (flipped 12:53:32Z; web pid 2461061 build `e123a64`); canary `sched_panel_static_shadow` every 15m on home | `runtime/usage/shadow/panel_static_v2.jsonl` host-day 96/96 and verdict 112/112 `matched=true`, 0 errors, `flag=off` (`sched_panel_static_soak_verify` 2026-12-25T01:30Z PASS `msg_1798175178341e5af89`); post-flip canary row 2026-12-25T13:16:25Z `flag=on` `matched=true` | **no** (earliest 2027-01-01T13:04:03Z) |

All five v2 router flags are now `on`: the four supervisor-served flags
(`AGENTS_GUARD_ENGINE_V2`, `AGENTS_PROMPT_BUILDER_V2`,
`AGENTS_RUNNER_STAGES_V2`, `AGENTS_METRICS_V2`) flipped in `copilot.env:37-41`
at 2026-12-25T12:53:32Z and were observed live with the restarted supervisor
(pid 2461058, build `e123a64`, `runtime/process.json` started 13:04:04Z and
`runtime/logs/supervisor.log:307039` started 13:04:05Z); `AGENTS_PANEL_STATIC_V2`
was observed live with the restarted web process (pid 2461061,
`runtime/web.json` started 2026-12-25T13:04:03Z). Live proof is the restart
records plus `flag=on` matched canary rows at 13:15:25Z (metrics) and
13:16:25Z (panel), while the three shadow logs stopped writing at 13:03:34Z /
12:47:38Z / 13:03:55Z; the sandbox hides host `/proc/<pid>/environ` and the
systemd user bus and `./agentsctl restart status` exits 3
`unknown_due_to_sandbox`, so the live env itself is not read back. The
seven-day clock starts at the observed live starts, not the file edit:
2026-12-25T13:04:05Z for the four supervisor flags and 13:04:03Z for panel
static, so each earliest retirement date is 2027-01-01T13:04:05Z (panel
2027-01-01T13:04:03Z). The phase 6 expansion window still ends
2026-12-31T03:15Z (`sched_expansion_week_verify` 2026-12-31T03:30Z) and is a
precondition dependency for re-enable; the Track 3 condition cannot be met before 2027-01-01T13:04:05Z (`docs/rewrite-retirement-audit.md:50-54` records the same dates).

### Condition 2: Track 4 D2 actually retired the old modules (zero router flags left)

Track 4 D2 PR #1581 merged 2026-12-23T19:34:39Z as `35a3ef6` and delivered
`docs/rewrite-retirement-audit.md`, a **deferred retirement audit**: zero router
flags removed and zero old modules deleted (refreshed 2026-12-25 at origin/main
`e123a64`; anchors refreshed 2026-12-28: `docs/rewrite-retirement-audit.md:13-43`, `:99-114`).
The five `on` router flags and their old files remain in the tree
(`system/hooks/guard-tool.py`, `system/agentsctl/prompts.py`,
`system/agentsctl/runner.py`, `system/agentsctl/cli.py`,
`system/agentsctl/metrics.py`, `system/agentsctl/static/index.html`). Per the
Track 4 deliverable 3 gate, a deferred retirement audit does not count. **Not met.**

Earliest eligible date for the loop re-enable: **2027-01-01T13:04:05Z** at the
earliest (matching `docs/rewrite-retirement-audit.md:50-54`, `:113-114`), and
only after (a) the 2026-12-31T03:15Z expansion window end and
`sched_expansion_week_verify` close-out at 2026-12-31T03:30Z are recorded green,
(b) each flag completes seven consecutive days `on` from its observed live
start (2026-12-25T13:04:05Z; panel 2026-12-25T13:04:03Z) with green differential
and shadow comparison, and (c) a follow-up retirement PR actually removes the
flags and old modules and `rewrite.freeze` is flipped under a separate eligible
record. The post-verdict flip happened on 2026-12-25 at 12:53:32Z with live
proof; any later rollback restarts the clock and delays the date.

The 2027-01-01 retirement check now has two zero-LLM scheduler entries in
`system/config/schedules.json` for the 2027-01-01 retirement check:
`sched_track4_onweek_health` (`job: track4-onweek-verify`, `every: 6h`, home,
low priority) catches a flag rollback or post-flip canary mismatch early,
and the one-shot `sched_track4_retirement_verify` (`cron: 15 13 1 1 *`, UTC,
`outside_window: true`, date guard 2027-01-01) fires 2027-01-01T13:15Z and
reports per-flag eligibility to `main`. Both run `track4_onweek.py`, checking
the five flags still `on` at their live starts (guard/prompt/runner/metrics
2026-12-25T13:04:05Z, panel static 13:04:03Z; earliest eligibility
2027-01-01T13:04:05Z / panel 13:04:03Z), the `copilot.env` sha256 unchanged,
post-flip `flag=on` canary rows in `metrics_v2.jsonl` and
`panel_static_v2.jsonl` matched with zero errors, static guard/prompt/runner
shadow logs, and the 2026-12-31T03:15Z expansion close-out /
`sched_expansion_week_verify` 03:30Z dependency. `ops` then runs the
retirement re-audit (`docs/rewrite-retirement-audit.md` sec 4) and `reviewer`
runs a parity audit. `rewrite.freeze` is set `active=false` (shared fact,
keeping decision/mode/resume) only after both audits are green; only then
does the SI loop re-enable and resume `every: 15m` picking.

## 2. Current cadence, freeze and backlog state (dated 2026-12-23 snapshot; re-checked 2026-12-24 and 2026-12-25)

Dated 2026-12-23 snapshot: command output, run from the org checkout at `35a3ef6`:

```
$ ./agentsctl memory page --key rewrite.freeze --max-chars 300
active=true; decision=rewrite.option-c-scope-and-freeze-2026-12-22; since=2026-12-22; mode=rewrite-slices; resume=Track 4

$ ./agentsctl work has-work --agent main --backlog-idle --backlog-max-in-progress 3 --json
backlog_idle=true, backlog_in_progress=[SI-221], backlog_max_in_progress=3,
rewrite_freeze=true, rewrite_freeze_source=state, rewrite_freeze_resume=Track 4

$ python3 -c "import json; [print(s['id'], s['every'], s['enabled']) for s in json.load(open('system/config/schedules.json')) if s.get('id')=='sched_self_improvement']"
sched_self_improvement 15m True

$ ./agentsctl backlog --json
counts: ready=0, pending=20, in_progress=1, gated=1, blocked=0, done=219, dropped=8
next_ready: null

$ ./agentsctl config --json
ok=true, unread=0 (read=19, local_override=3)
```

- **Cadence**: `sched_self_improvement` is already `every: 15m` and
  `enabled: true` in `system/config/schedules.json`; `doc-drift` passes
  (`docs match registry: every 15m, --max-tokens 250000000,
  --override-tokens 250000000`).
- **Freeze**: `rewrite.freeze` is `active=true`; the guard reports
  `rewrite_freeze=true` and `backlog_idle=true` (`system/agentsctl/cli.py:6947-7005`).
- **Backlog ready count**: **0 `ready`** rows against the 25-`ready` floor
  (`org/SELF-IMPROVEMENT.md:23`, `:188-191`). 20 rows are parked `pending`,
  1 is `in_progress` (SI-221), 1 is `gated`. The floor is short by 25 rows.
- **Contract citation**: 0 of 249 backlog rows cite `docs/behaviour-contract.md`
  or a contract section in the Item or Notes cell (`grep -c behaviour-contract
  org/SELF-IMPROVEMENT.md` = 3 at 2026-12-25, all rule prose at `:204-206`;
  the 2026-12-23 snapshot had 0 and one "contract section" hit at `:64`).

Re-check at 2026-12-24T14:35Z (origin/main `506f33e`): `rewrite.freeze` is still
`active=true` with the same decision/mode/resume; `work has-work --agent main
--backlog-idle --backlog-max-in-progress 3 --json` still reports
`backlog_idle=true`, `backlog_in_progress=[SI-221]`, `backlog_ready=0`,
`backlog_ready_floor=25`, `backlog_ready_floor_ok=false`,
`backlog_ready_floor_waived=true`; `sched_self_improvement` is still
`every: 15m`, `enabled: true`; `backlog --json` still counts `ready=0,
pending=20, in_progress=1, gated=1, blocked=0, done=219, dropped=8`;
`./agentsctl config --json` reports `ok=true, unread=0` (`read=19,
local_override=3`).

Re-check at 2026-12-25T13:15Z (origin/main `e123a64`): `rewrite.freeze` is still
`active=true` with the same decision/mode/resume; `work has-work --agent main
--backlog-idle --backlog-max-in-progress 3 --json` reports `backlog_idle=true`,
`backlog_in_progress=[SI-221]`, `backlog_ready=0`, `backlog_ready_floor=25`,
`backlog_ready_floor_ok=false`, `backlog_ready_floor_waived=true`, and 22 open
uncited rows in `backlog_uncited_contract`; `sched_self_improvement` is still
`every: 15m`, `enabled: true`; `backlog --json` still counts `ready=0, pending=20,
in_progress=1, gated=1, blocked=0, done=219, dropped=8` (249 rows total);
`./agentsctl config --json` reports `ok=true, unread=0` (`read=19, local_override=3`).

## 3. Guard and row-rule gaps closed in the Track 4 guard-gaps slice

Closed 2026-12-23 on branch `agent/ops/si-guard-gaps` (PR #1595); the deferred audit below
records the pre-slice state. The freezes, schedules and backlog rows are
unchanged.

1. **15m cadence is not enforced by the guard.** `system/agentsctl/selfcheck.py:506-583`
   (`doc-drift`, lines 437-534) only compares the cadence/caps documented in
   `org/SELF-IMPROVEMENT.md` with the live schedule store; it is a documentation
   check, not a guard refusal. `work has-work` (`system/agentsctl/cli.py:6881-7005`)
   does not check `sched_self_improvement.every == 15m` or `enabled == true`. Gap:
   the eligible slice must make the guard check the 15m cadence and `enabled` in
   `system/config/schedules.json` (and keep `doc-drift` in agreement).
2. **25-ready floor is not enforced.** `backlog.counts()` reports `ready`
   (`system/agentsctl/backlog.py:193-207`) and `next_ready()` picks the first ready
   row (`:201-211`), but `work has-work` counts only `in_progress` rows for
   `--backlog-max-in-progress` and has no floor refusal/audit
   (`system/agentsctl/cli.py:6947-7005`); `backlog add`/`set-status` do not enforce
   a floor either. Gap: the guard must check that the backlog holds at least 25
   `ready` rows (the floor in `org/SELF-IMPROVEMENT.md:23`, `:188-191`).
3. **Contract citation rule is absent.** `backlog.py` parse/counts/next_ready/add
   (`system/agentsctl/backlog.py:1-128`, `185-211`, `701-760`) have no check for a
   `docs/behaviour-contract.md` section reference in the row or Notes; there is no
   guard that refuses or audits an uncited row. Gap: add the explicit rule that SI
   rows must cite a contract section (a section reference in the row/Notes) and a
   guard that refuses or audits an uncited row.
4. **Freeze flip mechanics (when eligible only).** Record shared fact
   `rewrite.freeze` with `active=false`, keeping
   `decision=rewrite.option-c-scope-and-freeze-2026-12-22`, `mode=rewrite-slices`,
   `resume=Track 4`, so `system/agentsctl/freeze.py` accepts SI picks again and
   `work has-work ... --json` reports `rewrite_freeze=false`. Not done here.

Closure notes: `work has-work --backlog-idle` now refuses (exit 2,
`schedule_error`) when `sched_self_improvement` is missing/disabled/off `every:
15m`, with `selfcheck` doc-drift requiring the same cadence; the guard JSON
audits `backlog_ready` against the 25-ready floor, waived while `rewrite.freeze`
is active and warning-only when unfrozen so the tick can still run the
`researcher` refill pass; `backlog add` refuses an uncited row, `backlog doctor`
reports open rows as `missing_contract_citation`, and the guard lists open
uncited ids in `backlog_uncited_contract` without editing existing rows.

## 4. Acceptance check for this deferred slice

- `./agentsctl memory page --key rewrite.freeze` still reads `active=true`
  (unchanged).
- `./agentsctl work has-work --agent main --backlog-idle --backlog-max-in-progress 3 --json`
  still reports `rewrite_freeze=true` and `backlog_idle=true` (unchanged).
- `system/config/schedules.json` keeps `sched_self_improvement` `every=15m`,
  `enabled=true` (unchanged).
- `./agentsctl config --json` shows `ok=true`, `unread=0`.
- `python3 -m unittest system.tests.test_track0_freeze system.tests.test_backlog
  system.tests.test_selfcheck system.tests.test_selfcheck_budget_caps
  system.tests.test_org_json_schema` passes (`Ran 95 tests ... OK`).
- No code, guard, schedule, `org.json` key, SI row, event-store schema or
  `system/agentsctl/failure_corpus.py` changed.
