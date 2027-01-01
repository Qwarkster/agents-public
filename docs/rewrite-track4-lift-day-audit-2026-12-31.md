# Track 4 lift-day guide consistency audit (2026-12-31)

Status: current, owner `ops` with `generalist`, 2026-12-31, base `origin/main` `7240c70`, message `msg_179874228114864ca1e`. Docs-only: this audit changes no flag, config, `rewrite.freeze`, SI row, schedule or code.

Summary: Adversarial read-only audit of `docs/rewrite-si-reenable-runbook.md` and `docs/rewrite-track4-lift-day-operator-guide.md` against code at `7240c70` found no functional command/flag/JSON-field mismatch that blocks the 2027-01-01T13:04:05Z+ lift. Seven doc-only stale line anchors were corrected in the runbook. Ten code-side runbook line citations in `system/agentsctl/track4_onweek.py` are stale (evidence strings/comments only, no gate logic); they are reported here for a follow-up code PR. `TMPDIR=/tmp python3 -m unittest system.tests.test_track4_onweek` passed (209 tests).

## Scope and method

Read-only audit at `origin/main` `7240c70` of every command flag and asserted JSON field/key in the runbook's pre-lift checks, G4/G5 and G2 recording commands, freeze-lift write, post-lift verification table, rollback path and backlog frozen-behaviour wording against `system/agentsctl/cli.py`, `freeze.py`, `backlog.py`, `track4_onweek.py` and `schedule_store.py`. Parsers and pure validators were probed from the worktree by import; live reads were read-only (`org/SELF-IMPROVEMENT.md`, `copilot.env`, `system/config/org.json`, `system/config/schedules.json`). No production state was written.

## Verified consistent (no mismatch)

| Area | Code evidence | Result |
|---|---|---|
| Command flags: `memory write --agent/--scope/--key/--value`; `memory page --key/--max-chars`; `work has-work --agent/--backlog-idle/--backlog-max-in-progress/--json`; `config --json`; `track4 onweek --json`; `backlog doctor --json`; `backlog set-status --id/--state/--note`; `backlog add`; `outbox send --agent/--subject/--body-file`; catch-up `scheduler_job --home/--job/--schedule-id/--slot` | `cli.py:12517-12532`, `12560-12565`, `12116-12147`, `11302-11308`, `11970-11978`, `12002-12050`, `11577-11601`, `system/agentsctl/scheduler_job.py:66-72` | OK |
| Guard JSON keys: `rewrite_freeze`, `rewrite_freeze_source=state`, `backlog_ready_floor`, `_ok`, `_waived`, `_warning` (only when unfrozen and below floor), `rewrite_freeze_next` only when frozen (absent when lifted), `backlog_uncited_contract` | `cli.py:7051-7067`, `7083-7115`, `7149`; live backlog `ready=0` read-only | OK |
| `lift_gates` fields: `verdict` (`GO / NO-GO / PENDING / LIFTED`), `go`, `lifted`, `freeze_state`, `blocking`, `gates.G7.status`; G7 `freeze_state=lifted` evidence and `freeze_state_mismatch` reason; post-lift gate-report suppression | `track4_onweek.py:3248-3271`, `2469-2519`, `2522-2669`, `3608-3657` | OK |
| Post-lift expected values: freeze fact, guard floor fields, config `ok=true`/`unread=0` and `counts` read=19/local_override=3, schedule snippet values, backlog doctor `ok=true` 0 findings | `cli.py:7083-7115`; `backlog.py:32`, `1025-1072`; `schedules.json:176-185`, `186-198`, `199-213`, `214-228`, `270-281`; live org.json audit read-only = 19/3/0 | OK |
| Backlog frozen behaviour: floor waived while frozen; unfrozen shortfall sets `backlog_ready_floor_ok=false` and warning without skipping; depth cap `work = work and (backlog_idle or freeze_active)`; exit 0/1; `backlog add` refusal and `--allow-during-freeze`; contract-citation refusal | `freeze.py:96-128`, `151-155`; `cli.py:6911-7149`, `7032-7051`, `7051-7067`, `7149`, `10141-10153`, `12032-12036`; `backlog.py:32`, `38`, `942-959`; `schedule_store.py:217-244` | OK |
| G4/G5 recording commands and G2 waiver command values parse and validate as written (green; date `2027-01-01` accepted by date-only freshness) | `track4_onweek.py:410-429`, `849-934`, `1835-1869`, `1891-1919`, `1922-1994`, `2200-2375` | OK |
| G7 schedule validation matches actual schedules and runbook table; 12:45Z/13:02Z precloseout schedules match the guide | `track4_onweek.py:2380-2466`, `2600-2660`; `schedules.json:229-258` | OK |

## Mismatches

### Doc-only anchors fixed in `docs/rewrite-si-reenable-runbook.md`

| # | Location | Mismatch | Resolution |
|---|---|---|---|
| 1 | runbook `:27`, `:64` | `_recorded_gate_report` cited `:2200-2405`; actual function is `track4_onweek.py:2200-2375` | corrected both to `:2200-2375` |
| 2 | runbook `:31` | `_key_matches_prefix` cited `:2026-2029`; actual `track4_onweek.py:2002-2005` | corrected to `:2002-2005` |
| 3 | runbook `:34` | `_week_on_met` cited `:2053-2146`; actual `track4_onweek.py:2053-2097` (`_AUDIT_UNRESOLVED_RE :2123-2146` is correct) | corrected to `:2053-2097` |
| 4 | runbook `:118` | `memory.py:1520-1548` and `:596-628`; actual `_parse_markdown_facts` 1520-1546 and `append_fact` 596-626 | corrected both |
| 5 | runbook `:144` | set-status parser cited `cli.py:12002-12015`; actual parser `12002-12017` | corrected to `:12002-12017` |
| 6 | runbook `:157` | `set_status` cited `backlog.py:776-859`; actual 776-854 | corrected to `:776-854` |
| 7 | runbook `:127`, `:142`, `:188` | `behaviour-contract.md` anchors `578-580`, `583-590`, `681-689` moved with contract growth; actual health/historical `590-591`, self-improvement tick `595-602`, backlog-add refusal `696-704` | corrected all three references |

### Code-side runbook citations (reported, not edited in this docs-only slice)

All are evidence strings or comments in `system/agentsctl/track4_onweek.py` that point at the runbook G1-G7 gate table; the table is now lines 15-21 (G1 15, G2 16, G3 17, G4 18, G5 19, G6 20, G7 21), not `:13-19`. No gate logic, JSON field name or verdict changes.

| Location | Current citation | Corrected citation |
|---|---|---|
| `track4_onweek.py:404` | comment `:13-19` | `:15-21` |
| `track4_onweek.py:2379` | comment `:19, :98` (line 98 is blank) | `:21`, G2 waiver section `:80-105` |
| `track4_onweek.py:2666` | G7 evidence `:19` | `:21` |
| `track4_onweek.py:3014` | G1 evidence `:13` | `:15` |
| `track4_onweek.py:3082` | G2 evidence `:14` | `:16` |
| `track4_onweek.py:3109` | G3 evidence `:15` | `:17` |
| `track4_onweek.py:3143` | G4 evidence `:16` | `:18` |
| `track4_onweek.py:3159` | G5 evidence `:17` | `:19` |
| `track4_onweek.py:3183` | G6 evidence (deferral) `:18` | `:20` |
| `track4_onweek.py:3224` | G6 evidence (missing fact) `:18` | `:20` |

Resolution: cosmetic evidence-text drift only; report to `ops`/`main` for a follow-up code PR (not needed for the 2027-01-01 lift, which performs no code edit or deploy). Until fixed, the cited content remains in the runbook at lines 15-21 and 80-105.

Follow-up status (verified at `origin/main` `b8704df`, 2027-01-01): all ten code-side runbook citations in the table above were fixed by PR #1943 (commit `083224e`, merged 2026-12-31); `system/agentsctl/track4_onweek.py` now cites the gate rows `:15-21` and the G2 waiver section `:80-105`. The same PR fixed the `docs/behaviour-contract.md:699` `--allow-during-freeze` anchor to `cli.py:12032-12036`; after later `cli.py` growth that anchor now reads `cli.py:12245-12249` (current parser, re-anchored by PR #1953, commit `926c230`). The tables above remain the historical record at base `7240c70`.

### Out-of-scope observation (not edited)

- `docs/behaviour-contract.md:699` cites `--allow-during-freeze` at `cli.py:11766-11771`; the actual parser is `cli.py:12032-12036`. Reported only because the contract is audited separately; no contract edit in this slice.

## Validation and limits

- Gate: `TMPDIR=/tmp python3 -m unittest system.tests.test_track4_onweek` -> `Ran 209 tests in 8.380s` / `OK` at `7240c70` in the worktree.
- Read-only state probes at 2026-12-31: live backlog ready=0; `system/config/org.json` audit `ok=true`, counts read=19/local_override=3/unread=0; `/home/user/projects/agents/copilot.env` V2 flags lines 37-41 all `on`; schedules match the G7 validator. Values can change before lift day; the guide cites the runbook's expected values.
- Limits: this audit does not re-run parity/retirement audits, does not touch SI rows/flags/`copilot.env`/`shared/memory/facts.md`/`runtime/usage/**`, and does not validate external document anchors outside the five code modules except the noted contract citation. Code-side citation drift was left for a follow-up code PR and has since been fixed (see Follow-up status above).
