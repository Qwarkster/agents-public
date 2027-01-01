# Track 4 G6 closure decision packet: retirement PR at 2027-01-01 vs explicit deferral

Status: current (decision recorded 2026-12-28; docs-only), owner `main` (with
human if asked), author `generalist`, 2026-12-28. Base `origin/main`
`e70503e` (2026-12-28). Records the decided option (b) deferral
(`rewrite.g6.deferral-2026-12-28`; shared fact owner `main`, recorded
2026-12-28) and its retirement-audit note; writes no shared memory fact,
flips no `rewrite.freeze`, edits no retirement audit, asks no human, and
changes no flag, `copilot.env`, `system/config/org.json`,
`system/config/schedules.json`, SI row or the 2027-01-01 gate.

Summary: G6 is GREEN via an explicit deferral decision (option (b)) recorded
2026-12-28 as shared memory fact `rewrite.g6.deferral-2026-12-28`
(`status=deferred`; deferred scope = retirement PR removing the five v2
router flags and old modules named in `docs/rewrite-retirement-audit.md`
sec 1-2; re-audit 2027-01-15T13:15Z; owner `main`; basis
`docs/rewrite-si-loop-readiness-audit.md` Condition 2(b)) and in the
retirement audit (`docs/rewrite-retirement-audit.md:116-129`, PR #1755 with
the re-audit schedule note from PR #1772). The retirement PR itself stays
deferred to the 2027-01-15T13:15Z re-audit (one-shot
`sched_track4_retirement_reaudit`, `system/config/schedules.json:175-189`;
schedule task msg_17984398770278389c8), and `ops` may lift `rewrite.freeze`
only once G1-G5+G7 are green in one recorded check after 2027-01-01T13:04:05Z
(panel 13:04:03Z), after the 2026-12-31T03:15Z expansion window and 03:30Z
`sched_expansion_week_verify` close-out.

## 1. G6 gate as it stands

- **Gate row**: `docs/rewrite-si-reenable-runbook.md:18` (G6, owner `main`
  with human if asked): Condition 2 requires either (a) a follow-up
  retirement PR merged removing the flags and old modules named in the audit,
  or (b) an explicit deferral decision recorded as a shared memory fact and
  in the retirement audit, by the human or `main`, naming the deferred scope
  and re-audit date. The current deferred audit alone does not count.
- **Condition 2**: `docs/rewrite-si-loop-readiness-audit.md:52-92` (not
  `:52-68`; the first paragraph ends at `:62`). The deferred retirement audit
  (PR #1581) removed zero flags/modules and does not count (`:54-62`);
  earliest loop re-enable is 2027-01-01T13:04:05Z (`:64-73`), after the
  2026-12-31T03:15Z expansion window end and `sched_expansion_week_verify`
  close-out at 2026-12-31T03:30Z, seven consecutive days `on`
  (2026-12-25T13:04:05Z; panel 13:04:03Z), and a follow-up retirement PR
  removing flags and old modules; `sched_track4_retirement_verify` fires
  2027-01-01T13:15Z (`:75-92`; `system/config/schedules.json:163-174`).
  Documentation note: the runbook G6 row places the (a)/(b) deferral choice
  on Condition 2, while the readiness-audit text itself only says a deferred
  audit does not count; the runbook row is the operative (b) wording.
- **Retirement audit**: `docs/rewrite-retirement-audit.md:97-114` (sec 3
  Decision), `:116-129` (### G6 deferral decision (2026-12-28)) and
  `:131-274` (sec 4): zero flags/modules removed in the audit, clock starts
  2026-12-25T13:04:05Z (panel 13:04:03Z), earliest retirement
  2027-01-01T13:04:05Z (panel 13:04:03Z), re-audit at/after that date
  (`:113-114`), expansion close-out 2026-12-31T03:30Z a precondition; the
  deferred retirement PR removes the five v2 router flags and old modules
  named in sec 1-2 (`:45-60`, `:61-96`).
- **Lift ordering**: `docs/rewrite-si-reenable-runbook.md:5-9`: every gate
  G1-G7 must be green in one recorded check before `ops` lifts the freeze;
  G6 must be green before the lift and is checked with G1-G5+G7.
- **Plan preconditions**: `docs/rewrite-retirement-pr-plan.md:20-39`:
  expansion close-out done; retirement-gate tick 2027-01-01T13:15Z; `ops`
  retirement re-audit and `reviewer` parity audit green; `rewrite.freeze`
  `active=false` only after both audits.
- **Recorded decision (2026-12-28, verified at `e70503e`)**:
  `./agentsctl memory page --key rewrite.g6.deferral-2026-12-28 --max-chars
  500` returns `status=deferred; deferred_scope=retirement PR removing the
  five v2 router flags (AGENTS_GUARD_ENGINE_V2, AGENTS_PROMPT_BUILDER_V2,
  AGENTS_RUNNER_STAGES_V2, AGENTS_PANEL_STATIC_V2, AGENTS_METRICS_V2) and
  the old modules named in docs/rewrite-retirement-audit.md sec 1-2;
  re-audit=2027-01-15T13:15Z; owner=main;
  basis=docs/rewrite-si-loop-readiness-audit.md Condition 2(b);
  recorded=2026-12-28`; the named retirement-audit note is at
  `docs/rewrite-retirement-audit.md:116-129`. The retirement PR stays
  deferred to 2027-01-15T13:15Z, scheduled as
  `sched_track4_retirement_reaudit` (`system/config/schedules.json:175-189`)
  by ops task msg_17984398770278389c8 (PR #1772).
- **Current state (2026-12-28 read-only check at `e70503e`)**: G6 GREEN via
  the recorded deferral above (the pre-decision `PENDING` row at
  `docs/rewrite-track4-silift-rehearsal-2026-12-27.md:16` is historical at
  `5460a42`). `rewrite.freeze` is `active=true`; `work has-work` reports
  `rewrite_freeze=true`, `backlog_ready=0`, `backlog_ready_floor_waived=true`;
  `backlog doctor --json` is `ok=true` with 0 findings.

## 2. Decision options (option (b) chosen 2026-12-28)

### (a) Land the retirement PR at earliest 2027-01-01T13:04:05Z

Not chosen; kept as background. Prerequisites: the plan preconditions above,
plus the full retirement change plan
(`docs/rewrite-retirement-audit.md:348-486`;
`docs/rewrite-retirement-pr-plan.md:41-297`, Steps 1-6):

- Steps 1a/1b/1c pre-splits all landed (#1727, #1730, #1726)
  (`docs/rewrite-retirement-pr-plan.md:48-53`).
- Step 2 panel retirement (delete `static/index.html` and all readers):
  rehearsal PASS, PR #1734
  (`docs/rewrite-retirement-step2-rehearsal-2026-12-27.md:379-385`).
- Step 3 flag/fallback removal plus the five `copilot.env:37-41` lines:
  rehearsal PASS with five conditions, PR #1736
  (`docs/rewrite-retirement-step3-rehearsal-2026-12-27.md:553-566`).
  F12 policy is Option A, confirmed by `main` 2026-12-27 and approved by
  `reviewer` (`Verdict: approve 5c933c5`); PR #1731 merged 2026-12-28 and
  the retirement PR still must apply Option A
  (`docs/rewrite-retirement-exception-policy.md:12-15`, `:295-314`;
  `docs/rewrite-retirement-pr-plan.md:384-401`). F13 live-env test
  expectations require the flag-unset command
  (`docs/rewrite-retirement-pr-plan.md:402-409`).
- Step 4 schedules notes/canaries: rehearsal PASS with one wording
  correction, PR #1738
  (`docs/rewrite-retirement-step4-rehearsal-2026-12-27.md:433-440`).
- Step 5 `track4_onweek` env update: rehearsal PASS with two conditions,
  PR #1742 (`docs/rewrite-retirement-step5-rehearsal-2026-12-27.md:423-426`).
- Step 6 doc/contract traces: rehearsal PR #1745 merged 2026-12-28
  (`543433c`); the composed retirement-PR dry run merged as PR #1752
  (`dd703d1`), and the Step 2/4/5 rehearsal reports are merged (#1734,
  #1736, #1738, #1742).

F13 flag-unset test command (retirement-PR acceptance list, five v2 flags
unset; `docs/rewrite-retirement-step3-rehearsal-2026-12-27.md:410-411`,
`:439-460`):

```bash
P="/home/user/projects/agents/runtime/cli/1.0.129/node_modules/.bin:$PATH"
env -i PATH="$P" HOME="$HOME" TMPDIR=/tmp python3 -m unittest \
  system.tests.test_guard_engine_v2 system.tests.test_guard_rules \
  system.tests.test_guard_approval system.tests.test_tool_guard_hook \
  system.tests.test_prompt_builder_v2 system.tests.test_prompt_limits \
  system.tests.test_prompt_skills system.tests.test_prompt_repomap \
  system.tests.test_prompt_differential system.tests.test_prompt_shadow_stage \
  system.tests.test_prompt_shadow_remaining system.tests.test_runner_stages_v2 \
  system.tests.test_metrics_v2 system.tests.test_metrics \
  system.tests.test_metrics_untagged system.tests.test_metrics_series \
  system.tests.test_metrics_tokens system.tests.test_metrics_project_scope \
  system.tests.test_metrics_window system.tests.test_metrics_tool_failures \
  system.tests.test_panel_split system.tests.test_static_index \
  system.tests.test_web_panel_static system.tests.test_web_answer \
  system.tests.test_web_auth_loopback system.tests.test_panel_drift \
  system.tests.test_selfcheck system.tests.test_providers \
  system.tests.test_project_report system.tests.test_scheduler_jobs \
  system.tests.test_track4_onweek system.tests.test_core \
  system.tests.test_deviation
```

Rehearsal result: `Ran 1761 tests` / `OK (skipped=34)` and `test_deviation`
`Ran 187 tests` / `OK` (`:465-466`, `:563-566`).

Acceptance evidence after merge: `grep -nE
'^AGENTS_(GUARD_ENGINE_V2|PROMPT_BUILDER_V2|RUNNER_STAGES_V2|PANEL_STATIC_V2|METRICS_V2)='
copilot.env` returns no output; the PR is merged on `main` (`gh pr view <n>
--json state,mergedAt`); old modules are deleted and the flag-unset test
command above is green; then the post-lift checks in sec 3 show
`rewrite_freeze=false` and `backlog doctor` `ok=true`.

Risks and reversibility: the multi-file deletion PR had to be opened and
merged after the 2027-01-01T13:15Z gate tick, ops re-audit and reviewer
parity audit, while Step 6 PR #1745, the composed dry run, Step 2/4/5
follow-ups and the F12 reviewer verdict were still landing; missing that
window leaves G6 red and blocks the lift. Removing flags/old modules drops
the rollback fallback and changes the env sha (Step 5). Reversible by
`git revert` plus restoring `copilot.env:37-41` and restarting; a rollback or
restart restarts the seven-day clock and delays retirement
(`docs/rewrite-si-loop-readiness-audit.md:68-73`,
`docs/rewrite-retirement-audit.md:113-114`).

### (b) Record an explicit deferral decision (chosen 2026-12-28)

Recorded shared memory fact (`./agentsctl memory page --key
rewrite.g6.deferral-2026-12-28 --max-chars 500`; scope `shared`, owner
`main`, recorded 2026-12-28):

- Key: `rewrite.g6.deferral-2026-12-28`
- Scope: `shared`; owner `main` (recorded by `main` 2026-12-28)
- Value string (exact recorded value):

```text
status=deferred; deferred_scope=retirement PR removing the five v2 router flags (AGENTS_GUARD_ENGINE_V2, AGENTS_PROMPT_BUILDER_V2, AGENTS_RUNNER_STAGES_V2, AGENTS_PANEL_STATIC_V2, AGENTS_METRICS_V2) and the old modules named in docs/rewrite-retirement-audit.md sec 1-2; re-audit=2027-01-15T13:15Z; owner=main; basis=docs/rewrite-si-loop-readiness-audit.md Condition 2(b); recorded=2026-12-28
```

- Recorded write command:

```bash
./agentsctl memory write --agent main --scope shared --key rewrite.g6.deferral-2026-12-28 --value '<value string above>'
```

- Named retirement-audit note (landed in PR #1755, extended with the
  re-audit schedule note in PR #1772): `docs/rewrite-retirement-audit.md:116-129`
  subsection `### G6 deferral decision (2026-12-28)` states: "G6 is met by an
  explicit deferral decision under `docs/rewrite-si-loop-readiness-audit.md`
  Condition 2(b) and `docs/rewrite-si-reenable-runbook.md:18`: shared memory
  fact `rewrite.g6.deferral-2026-12-28` (scope shared, owner `main`) defers
  the retirement PR removing the five v2 router flags and the old modules
  named in sec 1-2; re-audit 2027-01-15T13:15Z; the retirement PR stays
  deferred and `ops` may lift `rewrite.freeze` once G1-G5+G7 are green. The
  re-audit is scheduled as one-shot `sched_track4_retirement_reaudit` in
  `system/config/schedules.json` (annual cron `15 13 15 1 *` UTC date-guarded
  to 2027-01-15, `agent: ops`, `location: home`, `outside_window: true`)."
- If the human supersedes the decision, sec 7 human-decision record needs all
  three places: shared memory fact (`shared/memory/facts.md`), journal entry
  (`agents/<agent>/memory/journal/YYYY-MM-DD.md`) and the 60-day index
  (`docs/behaviour-contract.md:567-573`; contract cites
  `agents/resources/memory/reports/2026-12-22-human-decision-index.md`, current
  file observed at org root
  `agents/resources/artifacts/reports/2026-12-22-human-decision-index.md`,
  kept by `resources`).

Recorded 2026-12-28 (decision and both records in place; this packet does not
re-open it). Remaining lift prerequisites: G1-G5+G7 green in the recorded
check; expansion close-out 2026-12-31T03:30Z and clock 2027-01-01T13:04:05Z;
the freeze-lift mechanics blocker is fixed (PR #1765 `462e4a6`:
`freeze._fact_value` resolves the newest/last value,
`system/agentsctl/freeze.py:48-62`; the PR #1747 first-match verdict at
`docs/rewrite-track4-silift-rehearsal-2026-12-27.md:44-51`, `:112` is
historical).

Acceptance evidence (decision records verified 2026-12-28 at `e70503e`): the
sec 3 commands below show `memory page --key rewrite.g6.deferral-2026-12-28`
with the exact value and the retirement audit note at `:116`; after lift
`work has-work --json` must show `rewrite_freeze=false`,
`backlog_ready_floor_waived=false` and no errors.

Risks: flags and old modules stay live longer (dual paths, canary jobs,
pre-retirement F12 fallback semantics remain until the PR); the current
deferred audit alone does not count, so both the fact and the audit note are
required; the re-audit date could slip (mitigated by the scheduled one-shot
`sched_track4_retirement_reaudit`, `system/config/schedules.json:175-189`).
Low code risk; the decision itself changes no code or config. Reversible:
supersede the fact/note; the freeze lift rolls back in one shared-fact write
(sec 4); the retirement PR remains available later.

### (c) Lift with deferral (b) now and schedule the retirement PR at a later named date (not chosen)

Same fact and retirement-audit note as (b), plus a committed calendar date
for the retirement PR (for example 2027-01-15T13:15Z) owned by `ops`, gated
on Step 6 PR #1745, the composed dry run msg_17984111872463c5d44, Step 2/4/5
follow-ups and the F12 reviewer verdict. G6 passes via (b) and the lift still
waits for G1-G5+G7 and the date guard. Prerequisites, acceptance evidence and
rollback as (b). Risks: (b) risks plus a hard retirement-PR date that may
slip if the deletion PR is not ready; chosen only if the queue can absorb
that date. Reversible as (b).

## 3. Post-decision verification commands (run from the org root)

| Check | Command | Expected at pass |
|---|---|---|
| Freeze fact | `./agentsctl memory page --key rewrite.freeze --max-chars 300` | before lift `active=true; decision=rewrite.option-c-scope-and-freeze-2026-12-22; since=2026-12-22; mode=rewrite-slices; resume=Track 4`; after lift the same with `active=false` |
| Deferral fact (b/c, recorded) | `./agentsctl memory page --key rewrite.g6.deferral-2026-12-28 --max-chars 500` | exact value string: `status=deferred`, deferred scope, re-audit 2027-01-15T13:15Z, owner `main` (live 2026-12-28: matches) |
| Retirement-audit note (b/c, recorded) | `grep -n 'G6 deferral decision' docs/rewrite-retirement-audit.md` | `116:### G6 deferral decision (2026-12-28)` naming the fact key, deferred scope and re-audit date (live 2026-12-28: `:116`) |
| Re-audit schedule | `grep -n '"id": "sched_track4_retirement_reaudit"' system/config/schedules.json` | `176:    "id": "sched_track4_retirement_reaudit",` (fires 2027-01-15T13:15Z; task msg_17984398770278389c8 / PR #1772) |
| Guard state (authoritative) | `./agentsctl work has-work --agent main --backlog-idle --backlog-max-in-progress 3 --json` | before lift `rewrite_freeze=true`, `backlog_ready_floor_waived=true`; after lift `rewrite_freeze=false`, `rewrite_freeze_source=state`, `backlog_ready_floor_waived=false`, no `rewrite_freeze_next`, no `errors` |
| Backlog doctor | `./agentsctl backlog doctor --json` | `ok=true`, 0 findings (live 2026-12-28: `ok=true`, `findings=[]`) |
| Config audit | `./agentsctl config --json` | `ok=true`, `unread=0`; after lift `freeze=false`, `freeze_source=state` |

Use the `work has-work` JSON as the authoritative freeze read. `freeze.read`
resolves the newest (last) `rewrite.freeze` fact at `e70503e`
(`_fact_value` last-wins, `system/agentsctl/freeze.py:48-62`, PR #1765
`462e4a6`); the PR #1747 first-match blocker
(`docs/rewrite-track4-silift-rehearsal-2026-12-27.md:44-51`, `:112`) is
historical.

## 4. Rollback path

- Freeze lift rollback (one shared-fact write, no restart;
  `docs/rewrite-si-reenable-runbook.md:159-170`):

```bash
./agentsctl memory write --agent ops --scope shared --key rewrite.freeze \
  --value 'active=true; decision=rewrite.option-c-scope-and-freeze-2026-12-22; since=2026-12-22; mode=rewrite-slices; resume=Track 4'
```

  Verify with `memory page --key rewrite.freeze --max-chars 300`
  (`active=true`) and `work has-work ... --json` (`rewrite_freeze=true`,
  `backlog_ready_floor_waived=true`). `_fact_value` is last-wins
  (`system/agentsctl/freeze.py:48-62`, PR #1765), so the appended rollback
  line is authoritative; the PR #1747 first-match blocker
  (`docs/rewrite-track4-silift-rehearsal-2026-12-27.md:44-51`) is fixed.
- Retirement PR rollback (after option (a) merges): `git revert <merge SHA>`
  restoring the five `copilot.env:37-41` lines and the old modules, restart
  supervisor/web, then roll the freeze fact back if needed. A rollback or
  restart restarts the seven-day clock and delays retirement; verify flags
  `on`, `work has-work`, and `backlog doctor`.
- Deferral decision rollback (b/c): supersede the shared fact and audit note;
  if the freeze is not yet lifted G6 returns to PENDING; if lifted, use the
  freeze rollback above.

## 5. Decided recommendation and human-decision note

Decided 2026-12-28: **(b) explicit deferral** -- shared fact
`rewrite.g6.deferral-2026-12-28` recorded and the retirement-audit note
landed (`docs/rewrite-retirement-audit.md:116-129`), deferred scope as
above, re-audit 2027-01-15T13:15Z, scheduled as
`sched_track4_retirement_reaudit` (`system/config/schedules.json:175-189`).
Reason: G6 had to be green before the 2027-01-01T13:04:05Z lift after the
2026-12-31T03:30Z expansion close-out; option (a) needed the full deletion PR
merged after the 2027-01-01T13:15Z gate tick, ops re-audit, reviewer parity
audit and the remaining follow-ups, plus the freeze-lift blocker fix.
Deferral meets G6 by Condition 2(b), keeps the retirement PR as the named
follow-up at the 2027-01-15T13:15Z re-audit, preserves flags/old modules as
rollback safety and is reversible. Option (c) was (b) plus an immediate
committed retirement-PR date; not chosen. This packet records the decision
and does not re-open it.

The decision question prepared for the human (now moot, kept for reference
only; `main` recorded the decision):

> Should G6 be closed by an explicit deferral (shared fact `rewrite.g6.deferral-2026-12-28`, deferred scope: retirement PR removing the five v2 router flags and old modules, re-audit 2027-01-15T13:15Z) so `ops` can lift `rewrite.freeze` once G1-G5+G7 are green after 2027-01-01T13:04:05Z, instead of requiring the retirement PR merged before the lift?

Advised answer on the human record: yes -- record the deferral fact and the
retirement-audit note (already recorded by `main`); if the human supersedes
the decision, record it in the three places required by
`docs/behaviour-contract.md:567-573` (shared memory fact, journal entry,
60-day index).

## 6. Evidence anchors, limits and follow-ups

Anchor check at branch base `origin/main` `e70503e`: a Python check over
every `path:line` anchor in this page reports all checks OK (command and
count in the PR body). Corrected anchors (source docs' own citations are
stale or partial):

- Runbook G6 row cites `docs/rewrite-si-loop-readiness-audit.md:52-68`;
  Condition 2 spans `:52-92` (first paragraph ends `:62`; earliest-date
  conditions `:64-73`). Runbook G6 row cites
  `docs/rewrite-retirement-audit.md:103-108`; sec 3 Decision spans `:97-114`
  with the G6 deferral note at `:116-129`, sec 4 spans `:131-274`, and sec 6
  change plan spans `:348-486` (PR plan
  `docs/rewrite-retirement-pr-plan.md:41-297`).
- Runbook sec 1/2 code cites (`system/agentsctl/cli.py:6745-6781` etc.)
  had moved with `cmd_work` at base `e70503e`: `cmd_work` was
  `system/agentsctl/cli.py:6844-7082`, `freeze.read` in has-work
  `:6943-6964`, floor `:6984-6993`, exit `:7082`. At HEAD `fbc6d46` (after
  #1783): `cmd_work` `:6849-7087`, `freeze.read` in has-work `:6948-6969`,
  floor `:6989-6998`, exit `:7087`;
  `system/agentsctl/freeze.py:48-62` is the newest/last-value helper
  (`_fact_value`, PR #1765 last-wins; the old first-match `:48-54` anchor is
  historical); `system/agentsctl/backlog.py:32` is `READY_FLOOR = 25`.
- The 60-day human-decision index is at org root
  `agents/resources/artifacts/reports/2026-12-22-human-decision-index.md`;
  the contract (`docs/behaviour-contract.md:567-573`) cites
  `agents/resources/memory/reports/...` -- `resources` to confirm.

Limits: docs-only; no shared memory fact written by this slice,
`rewrite.freeze` flip, retirement-audit edit, human mail,
flag/config/SI-row/2027-01-01 gate change. Non-duplication: does not duplicate
PR #1745 (Step 6 rehearsal, merged), PR #1747 (freeze-lift rehearsal, FAIL,
fixed by PR #1765), PR #1772 (re-audit schedule), PR #1731 (F12 policy,
merged), or the other Track 4 slices.

Follow-up owners: `main` (owns the recorded deferral and the 2027-01-15T13:15Z
re-audit decision), `ops` (scheduled re-audit tick
`sched_track4_retirement_reaudit` from task msg_17984398770278389c8 / PR
#1772; freeze lift after G1-G5+G7), `reviewer` (parity audit), `resources`
(60-day index entry if the human records a decision), `ops`/`generalist`
(retirement PR after the re-audit date).
