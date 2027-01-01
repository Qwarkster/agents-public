# Track 4 post-lift SI re-enable rehearsal: Steps 7-10 PASS in a throwaway fixture (2026-12-28)

Status: current rehearsal report (docs-only), owner `ops`, 2026-12-28 at
`origin/main` `a0eaa4c` (branch `agent/ops/msg-17984947909679b7533`, task
`msg_17984947909679b7533`). Companion:
`docs/rewrite-track4-lift-decision-packet.md` sec 2 rows 7-10
(`:48-51`), `docs/rewrite-si-reenable-runbook.md` sec 3-4 (`:67-136`).
Docs-only: this PR changes no flag, `copilot.env`,
`system/config/org.json`, `system/config/schedules.json`,
`rewrite.freeze`, shared memory fact, SI row, schedule or runtime state.

Summary: dry-running Steps 7-10 in a throwaway fixture copied from
`a0eaa4c` gives **PASS for every step** (mechanics only): a 25-row cited
stand-in researcher findings doc restores the 25-ready floor, 25/25 cited
rows are accepted by `backlog add` only after the lift (a pre-lift attempt
correctly exits 1), resources staffing metadata validates for 25/25 rows
with the 20 parked `pending` and 1 `gated` row untouched, and the first SI
tick fits exactly 2 new picks (`SI-900`, `SI-901`) beside `SI-221`
`in_progress` at depth 3. The lift flips `rewrite_freeze=true` to `false`
and `backlog_ready_floor_waived=true` to `false` without a restart; gaps are
documentation/CLI limits listed in sec 5, not blockers.

## 1. Live read-only baseline at `a0eaa4c` (unchanged after rehearsal)

From `/home/user/projects/agents` before and after the fixture run:

```text
$ git rev-parse origin/main
a0eaa4cd9be4639f8b3c8d935d0155a8a3496ee2
$ ./agentsctl memory page --key rewrite.freeze --max-chars 300
active=true; decision=rewrite.option-c-scope-and-freeze-2026-12-22; since=2026-12-22; mode=rewrite-slices; resume=Track 4
$ ./agentsctl backlog list --json   # counts
done 219, pending 20, dropped 8, in_progress 1 (SI-221), gated 1, ready 0; SI-9xx rows 0
$ ./agentsctl work has-work --agent main --backlog-idle --backlog-max-in-progress 3 --json
work=false (agent_free=false: main busy), backlog_idle=true, backlog_in_progress=['SI-221'],
backlog_ready=0, backlog_ready_floor_ok=false, backlog_ready_floor_waived=true,
rewrite_freeze=true, rewrite_freeze_source=state, backlog_uncited_contract_count=0
```

`shared/memory/facts.md` still has one `rewrite.freeze` line (`:3631`,
`active=true`), no live SI-9xx row exists and `origin/main` is unchanged.

## 2. Fixture method and setup caveat

Fixture `$FIX` =
`$TMPDIR/track4-postlift-rehearsal-msg-17984947909679b7533` (`TMPDIR` =
`/home/user/projects/agents/runtime/tmp`): copied `a0eaa4c`
`system/config/org.json`, `system/config/schedules.json`,
`org/SELF-IMPROVEMENT.md` and the live `shared/memory/facts.md` (read-only),
then ran every command from the worktree at `a0eaa4c` with
`--home "$FIX"`; the fixture was removed after the run.

Caveat: `metrics budget --schedule sched_self_improvement` reads the
`schedule` table in the fixture runtime DB. Before seeding that table the
schedule guard's second half exits 2 `unknown schedule:
sched_self_improvement` even though `system/config/schedules.json` is
valid; `./agentsctl --home "$FIX" schedules --json` seeds it (the live
supervisor seeds schedules automatically), after which the guard runs
normally. This is fixture setup only, not a live blocker.

## 3. Step-by-step verification (PASS/FAIL)

| Step | Verdict | Evidence summary |
|---|---|---|
| 7 researcher bounded refill doc | **PASS** (stand-in doc) | 25 paste-ready cited rows; `standin_rows=25 cited=25 sections_valid=25`; ready=0 needs exactly 25 to floor (`system/agentsctl/backlog.py:32`) |
| 8 ops `backlog add` after lift | **PASS** | Frozen add exit 1; lift flips guard; 25/25 adds exit 0 (`added=25 failed=0`); uncited/duplicate refused; doctor `ok=true` 0 findings |
| 9 resources classify/staff | **PASS** (validation) | 25/25 staffed, owners `{'ops': 14, 'implementer': 5, 'generalist': 6}`; parked counts unchanged `pending=20, gated=1, in_progress=1` |
| 10 first SI tick at depth 3 | **PASS** | `sched_self_improvement every=15m enabled=True`, cadence problems `[]`; guard exit 0 at 25 ready; only `SI-900`/`SI-901` picked, exit 1 at depth 3 (ready=23 warning) |

### 3.1 Step 7: researcher bounded refill doc - PASS (stand-in)

Fixture stand-in `$FIX/researcher-findings-rehearsal.md` contains one
bounded pass of 25 `area | item | size | owner` rows (`SI-900`..`SI-924`),
each citing an existing `docs/behaviour-contract.md` section. Validation
output:

```text
standin_rows=25 cited=25 sections_valid=25
owners={'ops': 14, 'implementer': 5, 'generalist': 6}  sizes={'S': 25}
```

Gap: `org/SELF-IMPROVEMENT.md:575` still says `ops` writes 3-6 `S` rows,
while `:166-175` and `docs/rewrite-si-reenable-runbook.md:136` require
enough rows to bring `ready` back to 25; with `ready=0` that is 25 rows, not
3-6. The stand-in is not a real `researcher` run (limits, sec 5).

### 3.2 Step 8: ops adds accepted cited rows - PASS

Frozen refusal (before the lift), no `--allow-during-freeze`:

```text
$ ./agentsctl --home "$FIX" backlog add --id SI-900 --area tooling \
    --item 'Rehearsal refill SI-900: freeze refusal probe (docs/behaviour-contract.md §8)' --size S --note 'owner ops; rehearsal'
exit=1
error: rewrite-phase freeze is active (option C, msg_17979008016207e7298): new SI rows and new org.json keys are paused ...
```

With `--allow-during-freeze` the same style add succeeds (`SI-899: ready`,
exit 0) but was restored; the lift makes the flag unnecessary.

Lift command (`docs/rewrite-si-reenable-runbook.md:39-42`, facts append is
last-wins since PR #1765, `system/agentsctl/freeze.py:48-62`):

```text
$ ./agentsctl --home "$FIX" memory write --agent ops --scope shared --key rewrite.freeze \
    --value 'active=false; decision=rewrite.option-c-scope-and-freeze-2026-12-22; since=2026-12-22; mode=rewrite-slices; resume=Track 4'
wrote shared memory: rewrite.freeze   exit=0
$ grep -nE '^- \[[0-9-]+\] rewrite\.freeze — ' "$FIX/shared/memory/facts.md"
3631:- [2026-12-22] rewrite.freeze — active=true; ... (from cli)
4077:- [2026-12-28] rewrite.freeze — active=false; ... (from cli)
$ ./agentsctl --home "$FIX" memory page --key rewrite.freeze --max-chars 300
active=false; decision=rewrite.option-c-scope-and-freeze-2026-12-22; since=2026-12-22; mode=rewrite-slices; resume=Track 4
```

Guard JSON flip and post-lift verification (`docs/rewrite-si-reenable-runbook.md:59-65`):

| Check | Before lift (frozen) | After lift, 0 ready | After 25 adds |
|---|---|---|---|
| `work has-work ... --json` exit | 0 (fixture main free) | 0 | 0 |
| `backlog_in_progress` | `['SI-221']` | `['SI-221']` | `['SI-221']` |
| `backlog_ready` / floor | 0, floor_ok=false, floor_waived=true | 0, floor_ok=false, floor_waived=false, warning set | 25, floor_ok=true, floor_waived=false, no warning |
| `rewrite_freeze` / source | true / state, `rewrite_freeze_next` present | false / state, next absent | false / state, next absent |
| `backlog_uncited_contract_count` | 0 | 0 | 0 |

`config --json` -> `{'ok': True, 'unread': 0, 'freeze': False, 'freeze_source': 'state', 'freeze_resume': 'Track 4'}`;
`backlog doctor --json` -> exit 0, `{'ok': True, 'findings_n': 0, 'unchecked': []}`.

Citation edge checks after the lift:

- bare filename, no section: exit 1 `error: SI-990 must cite a docs/behaviour-contract.md section in the Item or Notes cell (e.g. 'docs/behaviour-contract.md §6')`.
- duplicate id: exit 1 `error: backlog id 'SI-221' already exists`.
- citation only in Notes: accepted, `SI-925: ready`, `cited=True` (restored).
- 25 adds from the Step 7 doc via `./agentsctl --home "$FIX" backlog add --id SI-90N ... --size S --note "owner ...; source researcher-findings-rehearsal.md; rehearsal"` -> `added=25 failed=0`; first `SI-900: ready`, last `SI-924: ready`; counts `ready 25, pending 20, in_progress 1 (SI-221), gated 1, done 219, dropped 8`.

### 3.3 Step 9: resources classifies and staffs - PASS (validation)

Fixture validation of all 25 new rows (owner carried from the findings
doc into Notes at add time; no row padding):

```text
new_rows=25 staffed=25 bad=[]
owners={'ops': 14, 'implementer': 5, 'generalist': 6}
areas={'tooling': 5, 'comms': 3, 'performance': 3, 'memory': 1, 'docs': 1, 'ops': 2,
       'verification': 2, 'review': 2, 'ui': 2, 'observability': 2, 'skills': 2}
counts={'ready': 25, 'pending': 20, 'in_progress': 1, 'gated': 1, 'blocked': 0, 'done': 219, 'dropped': 8}
parked_untouched=True   all_cited=True
```

The 20 parked `pending` rows and `SI-006` (`gated 2027-01-15`) stay
untouched; no parked row is promoted without a staffing decision
(`docs/rewrite-si-reenable-runbook.md:136`).

Gap: the backlog has no owner/classification field or CLI verb for
resources. `owner` lives only as free-text in Notes, and `backlog
set-status --state ready` is rejected because `ready` is not in
`WRITABLE_STATES` (`system/agentsctl/backlog.py:38`,
`system/agentsctl/cli.py:11994-12009`, current HEAD):

```text
$ ./agentsctl --home "$FIX" backlog set-status --id SI-900 --state ready --note 'owner ops; rehearsal re-staff'
agentsctl backlog set-status: error: argument --state: invalid choice: 'ready' (choose from 'pending', 'in_progress', 'done', 'blocked')
exit=2
```

At rehearsal time ops had to carry the findings doc's owner column into
`--note` at add time and resources could revise staffing only when a row moved
to `in_progress`, in a direct row edit, or in its staffing plan. **Gap #4 is
closed by PR #1928:** `ready` is in `WRITABLE_STATES`
(`system/agentsctl/backlog.py:38`, parser
`system/agentsctl/cli.py:11994-12009`), so the command above now exits 0 and
rewrites only the row (`set_status` `:667-745`).

### 3.4 Step 10: first SI tick under the every:15m depth-3 guard - PASS

Schedule/cadence check (`system/config/schedules.json:217-227`,
`system/agentsctl/schedule_store.py:217-244`):

```text
sched={'id': 'sched_self_improvement', 'agent': 'main', 'every': '15m', 'cron': None, 'enabled': True, 'priority': 'low', ...}
cadence_problems=[]   (self_improvement_cadence_problems returned [])
```

Full schedule guard after seeding schedules and before the tick
(`AGENTS_HOME="$FIX"` so the exact schedule command targets the fixture):

```text
$ AGENTS_HOME="$FIX" bash -c './agentsctl work has-work --agent main --backlog-idle --backlog-max-in-progress 3 && ./agentsctl metrics budget --schedule sched_self_improvement --max-tokens 250000000 --days 7 --warn-at 0.8 --override-tokens 250000000 --escalate'
exit=0
work: ... agent=main, agent_free=true, backlog_idle=true, backlog_max_in_progress=3 (in_progress: SI-221), backlog_ready=25/25, backlog_uncited_contract=0, rewrite_freeze=false
no ticks: sched_self_improvement has no runs in 7d (cap 250.00M); not over budget; headroom: used 0 / cap 250.00M (0.0%), remaining 250.00M, override cap 250.00M
```

First tick pick at depth 3 (only 2 new picks because `SI-221` is already
`in_progress`; prefer `ops`-owned, skip `blocked`; see
`docs/rewrite-si-reenable-runbook.md:146`):

```text
before in_progress=['SI-221'] slots=2 picks=['SI-900', 'SI-901']
$ ./agentsctl --home "$FIX" backlog set-status --id SI-900 --state in_progress \
    --note 'owner ops; source researcher-findings-rehearsal.md; rehearsal ticket msg_rehearsal; PR rehearsal'
SI-900: in_progress  ($FIX/org/SELF-IMPROVEMENT.md)   exit=0
$ ./agentsctl --home "$FIX" backlog set-status --id SI-901 --state in_progress \
    --note 'owner ops; source researcher-findings-rehearsal.md; rehearsal ticket msg_rehearsal; PR rehearsal'
SI-901: in_progress  ($FIX/org/SELF-IMPROVEMENT.md)   exit=0
after in_progress=['SI-221', 'SI-900', 'SI-901'] ready_n=23 next_ready=['SI-902', 'SI-903'] third_not_picked=True
SI-900 state=in_progress cited=True   SI-901 state=in_progress cited=True
```

Post-pick guard (`work has-work ... --json` and the full schedule guard both
exit 1, so the next slot is skipped while depth 3 is full):

```text
guard_exit=1
work=false, agent_free=true, backlog_idle=false, backlog_in_progress=['SI-221','SI-900','SI-901'],
backlog_ready=23, backlog_ready_floor_ok=false, backlog_ready_floor_waived=false,
backlog_ready_floor_warning='backlog has 23 ready row(s), below the 25-ready floor (org/SELF-IMPROVEMENT.md); the tick must refill via researcher -> ops backlog add',
rewrite_freeze=false, rewrite_freeze_source=state, backlog_uncited_contract_count=0
full guard: exit=1, work: ... backlog_idle=false ... backlog_ready=23/25 (below_floor), rewrite_freeze=false
```

Watch item: picking 2 rows drops `ready` from 25 to 23, so the floor
warning appears until the next eligible tick runs the refill pass
(`org/SELF-IMPROVEMENT.md:166-175`). That is expected after picking, but it
means the 25-ready floor is only held at refill time, not after picks.

## 4. Corrected anchors at `origin/main` `a0eaa4c`

- `docs/rewrite-track4-lift-decision-packet.md:36-52` sec 2: rows 7-10 are
  `:48-51` (valid). Row 10's
  `docs/rewrite-track4-silift-rehearsal-2026-12-27.md:76` is **stale**:
  at `a0eaa4c` line 76 is the closure bullet; the depth-3/2-pick evidence
  is `:79-83` (line 83).
- `docs/rewrite-si-reenable-runbook.md:94-163` sec 3-4 valid; lift command
  `:39-42`, post-lift table `:59-65`, acceptance `:69`/`:109`, cadence cite
  `:113`, first-tick checklist `:115-121`, rollback `:138-153`.
- `docs/rewrite-si-loop-readiness-audit.md:75-92` valid (retirement-check
  entries and `ops` then `reviewer` audits before `active=false`).
- `docs/rewrite-track4-g6-closure-decision-packet.md:12-20` (G6 GREEN via
  `rewrite.g6.deferral-2026-12-28`) and `:166-180` (recorded fact and write
  command) valid; no gate action in this rehearsal.
- `docs/behaviour-contract.md:446-566` sec 6 Schedules and `:607-699` sec 8
  Rewrite-phase freeze valid; `:543-550` self-improvement tick and
  `:636-644` `backlog add` refusal valid.
- `system/config/schedules.json:217-227` `sched_self_improvement` valid
  (guard `:225`).
- `system/agentsctl/schedule_store.py`: `every_minutes` `:197-206`,
  `self_improvement_cadence_problems` `:217-244` (contract `:479` cites
  `:197-242`; end should be `:244`).
- `system/agentsctl/cli.py`: `cmd_work` `:6849-7087`, cadence/error
  `:6970-6988` (contract `:480` cites `:6970-6986`), floor/depth
  `:6989-7005`, JSON `:7021-7052`, exit `:7087`, `cmd_backlog_add`
  `:9917-9948` (refusal `:9921-9929`), parser flag `:11758-11763`; floor
  text ends `:7076` (contract `:482` cites `:7072-7075`).
- `system/agentsctl/freeze.py`: last-wins `_fact_value` `:48-62`,
  `parse_state` `:65-93`, `read` `:96-128`, `reason` `:136-148`,
  `backlog_add_refusal` `:151-155`. Contract sec 8 (`:613-621`) still cites
  the pre-#1765 offsets `:57-85`/`:88-120`/`:128-140`/`:143-147`; use the
  corrected ranges (documentation drift only).
- `system/agentsctl/backlog.py`: `READY_FLOOR=25` `:32`, citation regex
  `:34-37`, `WRITABLE_STATES` `:38`, `contract_citation`/`uncited_contract`
  `:221-245`, doctor findings `:549-565`, `set_status` `:667-691`,
  `add_item` `:760-835`, citation refusal `:829-833` all valid.
- `org/SELF-IMPROVEMENT.md`: floor/refill split `:29-31` and `:144-151`,
  freeze behavior `:56-88`, bounded review pass `:166-178`, depth-3/floor
  rules `:189-216`, completion email `:551-568`; `:575` has the stale
  3-6-row wording noted in sec 3.1.

## 5. Blockers, gaps and limits

No blocker in Steps 7-10 once the Step 6 lift has written `active=false`.
Gaps/follow-ups (none blocks the lift):

1. `backlog add` refuses while frozen (exit 1, freeze reason); Steps 7-10
   must run after Step 6. `--allow-during-freeze` works but is the explicit
   Track 3 override, not needed after lift.
2. `org/SELF-IMPROVEMENT.md:575` "3-6 S rows" conflicts with restoring a
   25-ready floor from 0; align the wording with `:166-175` / runbook `:109`.
3. **Closed by Qwarkster/agents#1927**: contract citation validation is now
   semantic. `backlog.add_item` reads the numbered headings of
   `docs/behaviour-contract.md` at check time and refuses a fabricated section
   such as `§99` with the valid range (`backlog.py:238-300`, `:942-959`), and
   `backlog doctor` reports open rows citing a non-existent section as
   `invalid_contract_citation` (`:606-671`); a contract read failure fails
   closed for both (the rehearsal stand-in check did `sections_valid=25`).
4. CLOSED by PR #1928: `set-status --state ready` is supported
   (`backlog.py:38`, `:667-745`; parser `cli.py:11994-12009`), so resources
   can revise a ready row's owner in place, for example
   `./agentsctl backlog set-status --id SI-NNN --state ready --note 'owner <agent>; ...'`,
   without changing state or editing the row directly. `gated` stays
   read-only through `set-status`.
5. After the first tick picks 2 rows, `ready=23` and the guard skips at
   depth 3 until a slot frees; the next eligible tick must refill. Watch
   this on lift day.
6. Doc anchors: lift packet row 10 `silift:76` -> `silift:79-83`; contract
   sec 8 `freeze.py` offsets; contract sec 6
   `schedule_store.py:197-242`/`cli.py:6970-6986`/`cli.py:7072-7075`
   minor ends. A docs-only anchor refresh is follow-up, not a gate blocker.

Limits: this is a fixture dry run only. No `researcher`, `resources` or
`main` agent was invoked; the findings doc and staffing validation are
stand-ins. No delegation/`next_actions` dispatch, completion email or
row-close happened, no blocked-ready row path was exercised, and no live
gate was run. The fixture was removed; live `rewrite.freeze`, backlog rows,
schedules and runtime state are untouched (sec 1).
