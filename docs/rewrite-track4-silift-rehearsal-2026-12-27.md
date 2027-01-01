# Track 4 freeze-lift and SI-loop re-enable dry-run rehearsal: state-fact append blocks the lift as written (2026-12-27)

Status: current rehearsal report (docs-only), owner `ops`, 2026-12-28T02:35Z at origin/main `5460a42` (worktree branch `agent/ops/msg-17984073767084ff180`); blocker closure appended 2026-12-28 after PR #1765 merged (`462e4a6`). Companion: `docs/rewrite-si-reenable-runbook.md` sec 1-4. No flag, `copilot.env`, `system/config/org.json`, `system/config/schedules.json`, `rewrite.freeze`, SI row, `KNOWN_STALL_GAPS`, static asset or the 2027-01-01 gate changed by this PR; only this report is added.
Anchor refresh 2026-12-30 at `origin/main` `9e28a05` (docs-only, pre-gate; post-#1856/#1857): the `schedules.json` anchors in sec 2 were re-derived (`sched_expansion_week_verify` `:149-163`, was `:138-151`; `sched_track4_retirement_verify` `:174-186`, was `:163-174`; `sched_self_improvement` `:228-239`, was `:186-197`), with the historical `5460a42` labels kept; no flag, config, `rewrite.freeze`, SI row or gate changed.

Summary: Dry-run only in a throwaway `/tmp` fixture with `TMPDIR=/tmp`. Gates at `5460a42`: G7 PASS today; G1/G3/G5/G6 PENDING at their dates (2026-12-31T03:30Z, 2027-01-01T13:04:05Z); G2 green now with one watch item (`canary_coverage_low:metrics_v2` in `runtime/usage/track4_onweek/report.json` ts 2026-12-27T22:09:25Z, 0 errors/0 unmatched); G4 independent parity verdict not recorded yet. **Lift-mechanics finding at `5460a42`: FAIL as written** because the runbook sec 2 `memory write` appends a second `rewrite.freeze` fact line while `freeze.read` returned the first match (`system/agentsctl/freeze.py:48-54`, `:108-110` at `5460a42`): `freeze.read`/`work has-work` stayed `rewrite_freeze=true` (floor waived, no warning, `backlog add` refused) even though `memory page` showed `active=false`. At `5460a42`, with the stale `active=true` markdown line removed (one authoritative state fact), every sec 2-4 expectation PASSES in the fixture. Live state after the rehearsal still shows `active=true`/`rewrite_freeze=true`. **Blocker RESOLVED (2026-12-28)** by PR #1765 (merged 2026-12-28T08:41:22Z, commit `462e4a6`): `freeze._fact_value` and `memory._parse_markdown_facts` resolve duplicate `rewrite.freeze` lines last-wins and `memory.append_fact` dedupes only against the latest value for the key, so the runbook sec 2 appended `active=false` line flips `freeze.read`/`work has-work --json` (`rewrite_freeze=false`, `source=state`, `floor_waived=false`, warning set, no `rewrite_freeze_next`) and rollback appends `active=true` symmetrically; no stale-line removal workaround is needed. Post-fix fixture re-run with the appended two-line state: `REHEARSAL SUMMARY: 26/26 PASS; failed=[]` (see Closure (2026-12-28)).

## 1. Gate status G1-G7 at origin/main `5460a42`

| Gate | Owner | Status | Evidence / note |
|---|---|---|---|
| G1 7x24h five flags on | `ops` | PENDING (expected unmet until 2027-01-01T13:04:05Z; panel 13:04:03Z) | `copilot.env:37-41` all `on`; live starts 2026-12-25T13:04:05Z / 13:04:03Z (`docs/rewrite-si-loop-readiness-audit.md:32-50`, `docs/rewrite-retirement-audit.md:20-25`); current `copilot.env` sha256 `044b4d58...` matches the expansion-mode expected value; `runtime/process.json` started_at 2026-12-28T02:02:59Z build `5460a42` and `runtime/web.json` 02:02:58Z kept every flag `on`; `track4_onweek` report flags `on=true` with unchanged `live_start`; clock ends 2027-01-01 (no rollback found) |
| G2 differential/shadow/canary evidence | `ops`/`reviewer` | PASS on current evidence; WATCH | Post-flip canaries: `metrics_v2.jsonl` 342 rows and `panel_static_v2.jsonl` 388 rows, last rows `flag=on` `matched=true`, diff 0 errors 0; `track4_onweek` report ts 2026-12-27T22:09:25Z has `drift=['canary_coverage_low:metrics_v2']`: metrics coverage `ok=false` rows 218 < min_rows 224 (max unwaived gap 1765s <= 1800s), differences 0 errors 0; panel coverage `ok=true` rows 226, differences 0 errors 0; router fallback absent/0 rows ok; guard/prompt/runner shadow logs static after the switch. Watch: coverage must be green at lift time; G2 gate verdicts msg_1798175178341e5af89 / msg_179819203033555d907 / msg_17981976185092f7408 remain the pre-flip verdicts (`docs/rewrite-retirement-audit.md:25-32`) |
| G3 expansion window close-out | `ops` | PENDING (cannot pass before 2026-12-31T03:30Z) | Tracked window 2026-12-24T03:15Z..2026-12-31T03:15Z (`runtime/usage/shadow/expansion_profile.window.json` intact, `expansion_profile.jsonl` 1,182 rows); after row still pending (`docs/behaviour-contract.md:959-970`); `sched_expansion_week_verify` present/enabled `cron=30 3 31 12 *` (`system/config/schedules.json:138-151`); `track4_onweek` report `expansion.status=pending, schedule_ok=true`; close-out rehearsal read-only, not re-run here |
| G4 reviewer parity audit | `reviewer` | PENDING | `docs/rewrite-parity-audit-readiness.md:103-110` gives per-flag on-path PASS verdicts (2026-12-25 pass, updated 2026-12-27) and rehearsal PR #1735; no recorded green verdict for the independent parity audit msg_179821174650089b957 exists at `5460a42` |
| G5 retirement re-audit | `ops` | PENDING (date) | `docs/rewrite-retirement-audit.md:215-245` (sec 4a) is a 2026-12-27 mid-week re-verification; sec 3 `:96-113` says re-audit at/after 2027-01-01T13:04:05Z; deferred-reason column `:46-53` still populated |
| G6 retirement PR or deferral decision | `main` (+human) | PENDING | No retirement PR merged and no explicit deferral shared fact; change plan is `docs/rewrite-retirement-audit.md:285-394` |
| G7 state hygiene, no drift | `ops` | PASS at `5460a42` | `memory page --key rewrite.freeze --max-chars 300` -> `active=true; decision=rewrite.option-c-scope-and-freeze-2026-12-22; since=2026-12-22; mode=rewrite-slices; resume=Track 4`; `config --json` `ok=true, unread=0, counts read=19 local_override=3`; `sched_self_improvement every=15m enabled=True`; guard JSON no `backlog_error`/`freeze_error`/`schedule_error`; shared HEAD == origin/main `5460a42`, backlog behind 0; live `backlog doctor --json` `ok=true` 0 findings and guard `backlog_uncited_contract=[]` (PR #1670 `b2de9a0` already cited the 22 legacy rows) |

## 2. Anchor verification at `5460a42` (cited -> current)

| Cited anchor | Status | Corrected current lines |
|---|---|---|
| `docs/rewrite-si-loop-readiness-audit.md:18-68` | VALID | unchanged (Condition 1 table `:20-50`, Condition 2 `:52-68`) |
| `docs/rewrite-si-loop-readiness-audit.md:122-131` | VALID | content intact; internal `cli.py:6742-6768` is stale -> `system/agentsctl/cli.py:6844-7082` |
| `docs/rewrite-retirement-audit.md:19-20` | PARTIAL | live-start/restart proof now `:19-25` |
| `docs/rewrite-retirement-audit.md:44-48` | VALID | sec 1 header/table; deferred-reason column `:46-53` |
| `docs/rewrite-retirement-audit.md:91-108` | MOVED | sec 3 Decision `:96-113`; sec 4a `:215-245`; sec 6 `:285-394` |
| `docs/behaviour-contract.md:832-875` | MOVED | now sec 13 panel text; G3 expansion close-out is sec 14 `:929-979` (window `:959-967`, after row pending `:969-970`) |
| `docs/behaviour-contract.md:446-566` | VALID | sec 6 Schedules unchanged; internal code cites stale (below) |
| contract sec 6 code cites | STALE | `cli.py:6765-6781` -> `:6965-6983`; `:6784-6796` -> `:6984-6993`; `:6822-6831` -> `:7016-7031`; `:6797-6799` -> `:6994-6996`; `:6831-6833` -> `:7026-7028`; `:6867-6870` -> `:7045-7047`; `:6872` -> `:7072`; `schedule_store.py:197-242` -> `:217-243`; `backlog.py:221-245` and `:549-565` VALID; contract `:407-470` -> guard bullet `:470-485` (sec 5 ends `:445`), 250M cap `:920-923` |
| `system/agentsctl/freeze.py:57-120`, `:143-147` | VALID | `parse_state` `:57-85`, `read` `:88-120`, `backlog_add_refusal` `:143-147`; the first-match bug is in `_fact_value` `:48-54` |
| `system/agentsctl/cli.py:6745-6799` | MOVED | now `cmd_guard_approve`; has-work guard is `cmd_work` `:6844-7082` (backlog `:6906-6942`, `freeze.read` `:6943-6964`, cadence `:6965-6983`, floor `:6984-6993`, uncited `:6994-6996`, depth cap `:7000`, JSON `:7016-7047`, exit `:7082`) |
| `system/agentsctl/cli.py:6820-6845`, `:9634-9666` | MOVED | `:6820-6845` -> guard-approve tail + `cmd_work` `:6844-6845`; `:9634-9666` -> `cmd_ctx`; `backlog add` refusal is `:9912-9943` (refusal `:9915-9924`), parser flag `:11754` |
| `system/agentsctl/schedule_store.py:217-243` | VALID | `self_improvement_cadence_problems` `:217-243` |
| `system/agentsctl/backlog.py:32`, `:829-833` | VALID | `READY_FLOOR=25` `:32`; citation check `:829-833`; doctor contract findings `:549-565`; `set_status` `:667-745`; `WRITABLE_STATES` `:38` excludes `gated` |
| `system/config/schedules.json:138-151` (now `:149-163` at `9e28a05`) | VALID | `sched_expansion_week_verify` enabled, `cron=30 3 31 12 *`, tz UTC, date guard 2026-12-31 |
| `system/config/schedules.json:163-174` (now `:174-186` at `9e28a05`) | MOVED | now `sched_track4_retirement_verify`; `sched_self_improvement` is `:228-239` at `9e28a05` (was `:186-197`: every `:189`, enabled `:190`, guard `:195`, acceptance `test_deviation` `:196`) |
| `org/SELF-IMPROVEMENT.md:166-178`, `:23-31` | VALID | review/replenish and 2026-12-20 floor directive intact; `:200-216` -> `:200-217`; `:161-165` -> `:162-164`; `:554-568` covered by `:551-568`; `:188-191` -> `:189-191` |

At HEAD `fbc6d46` (after #1783, `cli.py` +5): `cmd_work` is
`system/agentsctl/cli.py:6849-7087` (backlog `:6911-6947`, `freeze.read`
`:6948-6969`, cadence `:6970-6988`, floor `:6989-6998`, uncited `:6999-7001`,
depth cap `:7005`, JSON `:7021-7052`, exit `:7087`); `backlog add` refusal is
`:9917-9948` (refusal `:9920-9929`), parser flag `:11759`; `outbox send` flags
are `:11304-11312`.

## 3. Dry-run mechanics (throwaway fixture, `TMPDIR=/tmp`)

Fixture: `FIX=$(mktemp -d /tmp/track4-silift-rehearsal2-XXXXXX)` with copies of `system/config/org.json`, `system/config/schedules.json`, `org/SELF-IMPROVEMENT.md` and the live `shared/memory/facts.md`; invoked as `TMPDIR=/tmp ./agentsctl --home "$FIX" ...`; removed on exit. Run from the worktree at `5460a42`.

### 3.1 Blocker: the runbook sec 2 lift write does not change `freeze.read`

```bash
TMPDIR=/tmp ./agentsctl --home "$FIX" memory write --agent ops --scope shared --key rewrite.freeze \
  --value 'active=false; decision=rewrite.option-c-scope-and-freeze-2026-12-22; since=2026-12-22; mode=rewrite-slices; resume=Track 4'
```

Last line: `wrote shared memory: rewrite.freeze` (exit 0). The facts file then carries two state lines (append-only log from `memory.append_fact`, `system/agentsctl/memory.py:596-620`): the original `3631: ... rewrite.freeze - active=true; ...` and the appended `4026: ... rewrite.freeze - active=false; ...`. Because `freeze._fact_value` returns the first match (`system/agentsctl/freeze.py:48-54`), `freeze.read` returns `active=True, source=state`; `memory page --key rewrite.freeze --max-chars 300` returns `active=false; ...` (DB row wins in page); `work has-work ... --json` still reports `rewrite_freeze=true, rewrite_freeze_source=state, backlog_ready_floor_waived=true, backlog_ready_floor_ok=false, backlog_ready=0`, no warning, `rewrite_freeze_next` present. Existing tests lift from a facts file with no prior `rewrite.freeze` line (`system/tests/test_track0_freeze.py:258-289`), so they miss this case. After dropping the stale `active=true` markdown line in the throwaway facts (single authoritative state fact), `freeze.read` returns `active=False, source=state` and every sec 2 expectation below holds.

### 3.2 Sec 2 post-lift expectations (single state fact)

| Check | Command (with `--home "$FIX"`, `TMPDIR=/tmp`) | Last-line output / result |
|---|---|---|
| Freeze fact | `memory page --key rewrite.freeze --max-chars 300` | `active=false; decision=rewrite.option-c-scope-and-freeze-2026-12-22; since=2026-12-22; mode=rewrite-slices; resume=Track 4` |
| Guard state | `work has-work --agent main --backlog-idle --backlog-max-in-progress 3 --json` | exit 0; `rewrite_freeze=false`, `rewrite_freeze_source=state`, `backlog_ready=0`, `backlog_ready_floor=25`, `backlog_ready_floor_ok=false`, `backlog_ready_floor_waived=false`, `backlog_ready_floor_warning='backlog has 0 ready row(s), below the 25-ready floor (org/SELF-IMPROVEMENT.md); the tick must refill via researcher -> ops backlog add'`, no `rewrite_freeze_next`, no errors (`work=true, agent_free=true, backlog_idle=true` in fixture) |
| Backlog add | `backlog add --id SI-900 --area tooling --item 'Rehearsal refill 900 cites docs/behaviour-contract.md section 6' --size S --note 'rehearsal refill'` (no `--allow-during-freeze`) | exit 0; `SI-900: ready  ($FIX/org/SELF-IMPROVEMENT.md)` |
| Uncited add | `backlog add --id SI-990 --area tooling --item 'Rehearsal uncited row' --size S --note 'no citation'` | exit 1; `error: SI-990 must cite a docs/behaviour-contract.md section in the Item or Notes cell (e.g. 'docs/behaviour-contract.md sec. 6')` |
| Config audit | `config --json` | `{'ok': True, 'unread': 0, 'counts': {'read': 19, 'unread': 0, 'local_override': 3}, 'freeze': False, 'freeze_source': 'state'}` |
| Schedule store | section 1 python snippet on `$FIX/system/config/schedules.json` | `sched_expansion_week_verify every=None cron=30 3 31 12 * enabled=True`; `sched_self_improvement every=15m cron=None enabled=True` |

### 3.3 Doctor before/after the 22 legacy rows (sec 3 closure)

Live `5460a42` already has PR #1670 (`b2de9a0`), so live `backlog doctor --json` is `ok=true` 0 findings and the guard reports `backlog_uncited_contract=[]`. The closure was rehearsed against the authentic pre-citation baseline in the fixture (`git show 31245c7:org/SELF-IMPROVEMENT.md` -> `$FIX/org/SELF-IMPROVEMENT.md`):

- Before: `TMPDIR=/tmp ./agentsctl --home "$FIX" backlog doctor --json` -> exit 1; `ok=False findings=22 kinds=['missing_contract_citation'] unchecked=0`; ids `SI-006, SI-158, SI-177, SI-179, SI-221, SI-223, SI-224, SI-225, SI-226, SI-227, SI-228, SI-229, SI-230, SI-233, SI-234, SI-235, SI-236, SI-237, SI-240, SI-241, SI-242, SI-244`.
- Closure: 21 rows via `backlog set-status --id <SI> --state <pending|in_progress> --note "<existing Notes> Cites docs/behaviour-contract.md section N."` (SI-221 `in_progress`; all exit 0; sample `SI-223: pending  (...)` and `SI-221: in_progress  (...)`), plus SI-006 kept `gated 2027-01-15` by the row-close file edit (gated is not in `WRITABLE_STATES`, `system/agentsctl/backlog.py:38`) appending `Cites docs/behaviour-contract.md section 6.`. Status and existing Notes preserved (`SI-006 state=gated cited=True`, `SI-221 in_progress cited=True`, `SI-223 pending cited=True`).
- After: doctor -> exit 0; `ok=True findings=0 unchecked=0`; guard `backlog_uncited_contract=[] count=0`; counts unchanged `{ready:0, pending:20, in_progress:1, gated:1, blocked:0, done:219, dropped:8}`.

### 3.4 Sec 4 first-tick checklist dry-run

1. PASS: `memory page` `active=false`; guard `rewrite_freeze=false`; no `backlog_error`/`freeze_error`/`schedule_error`.
2. PASS: 25 cited adds `SI-900..SI-924` without `--allow-during-freeze`, failures 0 -> guard `backlog_ready=25, backlog_ready_floor_ok=True, backlog_ready_floor_waived=False`, warning absent.
3. PASS with a wording gap: SI-221 is already `in_progress`, so only 2 new picks fit depth 3. Marked SI-900 and SI-901 `in_progress` with `set-status --note "<existing> ticket msg_rehearsal; PR rehearsal"` (existing Notes preserved, `cited=True`); guard at total 3 -> exit 1, `backlog_idle=False, work=False, backlog_in_progress=['SI-221','SI-900','SI-901']`, errors []. Runbook sec 4 item 3 should say "pick up to 3 in_flight total (2 new when SI-221 is in progress)".
4. Not exercised: no `blocked` ready row; `--state blocked` is writable (`backlog.py:38`).
5. PASS: `outbox send --agent main --subject '[SELF-IMPROVE] SI-990 rehearsal dry-run' --body-file "$FIX/body.txt"` -> exit 0, `queued out_1798425243979bcb0a0 -> ... (delivered by the supervisor)` in the fixture; flags exist at `system/agentsctl/cli.py:11304-11312` (at `5460a42`: `:11299-11307`); template matches `org/SELF-IMPROVEMENT.md:551-568`.

### 3.5 Doc/command gaps flagged

- Blocker 3.1: runbook sec 2 `memory write` does not flip `freeze.read` when an `active=true` state line already exists; `rewrite_freeze_next` remains, floor stays waived, `backlog add` stays refused.
- Stale anchors in sec 2 table (cli.py, behaviour-contract sec 6/14, schedules.json `sched_self_improvement`, retirement audit).
- Gated status is not writable through `set-status` (documented workaround is a row-close file edit; verified `backlog.py:38`).
- Sec 2/3 baseline "22 `missing_contract_citation` findings" is historical: live main already has #1670 (`b2de9a0`), so live `backlog doctor` is `ok=true` 0 findings.
- Sec 4 depth wording ("up to 3 total") is ambiguous when SI-221 is already in progress.

## 4. Live state proof (unchanged)

From `/home/user/projects/agents` after the rehearsal:

```text
$ ./agentsctl memory page --key rewrite.freeze --max-chars 300
active=true; decision=rewrite.option-c-scope-and-freeze-2026-12-22; since=2026-12-22; mode=rewrite-slices; resume=Track 4
$ ./agentsctl work has-work --agent main --backlog-idle --backlog-max-in-progress 3 --json
exit=1; work=false (agent_free=false: main busy), backlog_idle=true, backlog_in_progress=['SI-221'],
backlog_ready=0, backlog_ready_floor_ok=false, backlog_ready_floor_waived=true,
rewrite_freeze=true, rewrite_freeze_source=state, backlog_uncited_contract_count=0; no errors
```

`shared/memory/facts.md` has one `rewrite.freeze` line (line 3631, `active=true`). Disclosure: a fixture-path slip in the first attempt ran the sec 2 lift write once against the live org home; it was restored with the runbook sec 5 rollback value (`active=true`) and the appended `active=false` markdown line removed, returning the file to the single `active=true` line and the DB row to `active=true` (updated_at refreshed). No other live state changed; no tracked file in the org checkout changed.

## 5. Acceptance tests and verdict

Run in the worktree at `5460a42` with `TMPDIR=/tmp`:

- `python3 -m unittest system.tests.test_deviation` -> `Ran 187 tests ... OK`
- `python3 -m unittest system.tests.test_selfcheck` -> `Ran 48 tests ... OK`
- `python3 -m unittest system.tests.test_scheduler_jobs` -> `Ran 11 tests ... OK`
- `python3 -m unittest system.tests.test_track0_freeze` -> `Ran 23 tests ... OK` (does not cover append after an existing state line)

**Verdict at `5460a42`: FAIL as written for the freeze-lift mechanics** (one blocker, sec 3.1). **Blocker RESOLVED (2026-12-28) by PR #1765** (merged 2026-12-28T08:41:22Z, commit `462e4a6`): `freeze._fact_value` and `memory._parse_markdown_facts` resolve duplicate `rewrite.freeze` lines last-wins and `memory.append_fact` dedupes only against the latest value for the key, so the runbook sec 2 appended `active=false` line flips `freeze.read`/`work has-work --json` (`rewrite_freeze=false`, `source=state`, `floor_waived=false`, warning set, no `rewrite_freeze_next`) and rollback appends `active=true` symmetrically; no stale-line removal workaround is needed. With a single authoritative `rewrite.freeze` state fact the rest of the sec 2-4 mechanics PASS in the throwaway fixture, and the post-fix re-run with the appended two-line state is `REHEARSAL SUMMARY: 26/26 PASS; failed=[]` (Closure (2026-12-28)). Regression tests on current origin/main: `system/tests/test_track0_freeze.py:249` (lift appended after an existing state line wins everywhere), `:302` (memory write lift then rollback round trip), `:358`, `:390`; `python3 -m unittest system.tests.test_track0_freeze` -> `Ran 26 tests ... OK`. Gate readiness: G7 PASS now; G1/G3/G5/G6 PENDING at their dates; G2 evidence green with the metrics coverage watch item; G4 parity verdict outstanding. Limits: no live gate re-run, no landed state change (only this report); fixture removed; live fact unchanged (sec 4).

## Closure (2026-12-28)

Blocker resolved: PR #1765 (merged 2026-12-28T08:41:22Z, commit `462e4a6`) made duplicate `rewrite.freeze` state facts resolve last-wins: `freeze._fact_value` returns the newest line (`system/agentsctl/freeze.py:48-62`), `memory._parse_markdown_facts` keeps the newest line per normalized key (`system/agentsctl/memory.py:1520-1546`), and `memory.append_fact` dedupes only against the latest value for the key (`system/agentsctl/memory.py:596-626`, check `:619-620`). The runbook sec 2 lift write therefore works by plain append: `active=false` after the live `active=true` line flips `freeze.read`/`work has-work --json` (`rewrite_freeze=false`, `source=state`, `floor_waived=false`, warning set, no `rewrite_freeze_next`), and rollback appends `active=true` symmetrically; no stale-line removal workaround is needed.

Post-fix fixture re-run (same PR #1747 sec 2-4 rehearsal fixture, appended two-line `rewrite.freeze` state, current origin/main): `REHEARSAL SUMMARY: 26/26 PASS; failed=[]`. Regression tests: `system/tests/test_track0_freeze.py:249`, `:302`, `:358`, `:390`; `python3 -m unittest system.tests.test_track0_freeze` -> `Ran 26 tests ... OK`.

Wording note (sec 3.2 Uncited add row): the observed error was transcribed as `(e.g. 'docs/behaviour-contract.md sec. 6')`; the CLI's actual text at `5460a42` and current origin/main is `error: SI-990 must cite a docs/behaviour-contract.md section in the Item or Notes cell (e.g. 'docs/behaviour-contract.md §6')` (`system/agentsctl/backlog.py:829-833`; citation regex `:34-37`). The historical row above is left unchanged.

No live state changed by this closure PR: `memory page --key rewrite.freeze` remains `active=true`; no flag, `copilot.env`, `org.json`, `schedules.json`, shared memory, SI row or static asset touched. Limits: verification is PR #1765's regression suite plus the re-run fixture; the lift itself remains gated on G1/G3/G5/G6 at their dates.
