# Track 4 Step 7 parity re-audit report and handoff rehearsal (2026-12-28)

Status: docs-only pre-gate rehearsal of the Step 7 report stanza and GO/NO-GO
handoff, owner `reviewer`, run at `origin/main`
`a0eaa4cd9be4639f8b3c8d935d0155a8a3496ee2` (PR #1799, 2026-12-28T21:41Z),
branch `agent/reviewer/track4-step7-report-rehearsal-20261228`. Contract:
`docs/rewrite-parity-audit-readiness.md:1245-1264` (Step 7; the task's
`:1236-1259` anchor is at the earlier `e34b8ee` head), sec 6 named risks
`:1266`, and `docs/rewrite-track4-lift-decision-packet.md:20` (G4) and
`:54-58` (sec 3 GO/NO-GO). G4 dispatch `Trigger:`-line note added 2026-12-29 at `origin/main` `45d614a` (docs-only; no gate status changed). No flag, `copilot.env`, `system/config/org.json`,
`system/config/schedules.json`, `rewrite.freeze`, SI row or code/test changed;
the only write is this note (plus the docs-only `Trigger:`-line refresh at `45d614a`).
Anchor refresh 2026-12-30 at `origin/main` `9e28a05` (docs-only, pre-gate;
post-#1856/#1857): `schedules.json` ranges re-derived by symbol
(`sched_track4_retirement_verify` `:174-186`, `sched_track4_g5_reaudit`
`:202-216`; was `:162-174`/`:190-204`) and the `45d614a`-labelled readiness
sec 8 range is `:1426-1465` (`:1449-1460` skeleton) at `9e28a05`; no code,
flag, config, `rewrite.freeze`, SI row or gate changed.

Summary: the prior G4 rehearsal
(`docs/rewrite-track4-parity-audit-rehearsal-2026-12-27.md`, PR #1735) walked
the procedure and confirmed the Step 7 caller fields exist in the onweek JSON,
but it did not write the paste-ready Step 7 report stanza nor the GO/NO-GO
handoff wording. This note supplies the exact reviewer-to-`main` Step 7 stanza
(sec 2), fills it from live pre-gate evidence observed at
2026-12-28T21:41:54Z, and marks every post-gate field PENDING with the job or
command that will supply it. It also lists the PASS acceptance checks beyond
field presence (sec 3), the exact NO-GO/needs_input/deferral wording
(packet sec 3; sec 4), and the matching `main`-side routing step (sec 5). The
only live drift is `canary_coverage_low:metrics_v2` (rows 312 < min_rows 316
at 21:41:54Z; `gap_ok=true`, max unwaived gap 1765s <= 1800s); the report
cannot be PASS until the 2027-01-01T13:15Z tick and the manual at/after
2027-01-01T13:04:05Z re-run. No post-gate value is fabricated here.

## 1. Base, scope and live pre-gate observations

| Item | Observed value |
|---|---|
| `origin/main` (fetched 2026-12-28T21:40Z) | `a0eaa4cd9be4639f8b3c8d935d0155a8a3496ee2` (PR #1799 docs anchor refresh) |
| Org checkout HEAD (`git rev-parse HEAD`) | `aa964a4d5a0c65958f1e4f1e5e68500d234306e3` (#1797; one docs refresh behind `origin/main`) |
| Branch base | `origin/main` `a0eaa4c`; this PR is docs-only |
| Read-only host inspected | `/home/user/projects/agents/runtime` and `copilot.env` |
| Live re-run of `./agentsctl track4 onweek --json` | 2026-12-28T21:41:54Z, exit 1 (correct pre-eligibility judge exit) |
| Step 0 freeze check | `./agentsctl memory page --key rewrite.freeze --max-chars 300` -> `active=true; decision=rewrite.option-c-scope-and-freeze-2026-12-22; since=2026-12-22; mode=rewrite-slices; resume=Track 4` |
| `./agentsctl config --json` | `ok=true`, `counts.read=19`, `unread=0`, `local_override=3` |
| Tracked 6h report `runtime/usage/track4_onweek/report.json` | `ts=2026-12-28T16:09:26Z`, `ok=false`, `drift=["canary_coverage_low:metrics_v2"]`, metrics rows 290/294, panel rows 298/294 |

Observed live `track4 onweek --json` at 2026-12-28T21:41:54Z:

- Top level: `job=track4-onweek-verify`, `ts=2026-12-28T21:41:54Z`,
  `ok=false`, `eligible=false`, `flags_eligible=false`,
  `clock_eligible=false`, `earliest_retirement=2027-01-01T13:04:03Z`,
  `drift=["canary_coverage_low:metrics_v2"]`.
- `env`: `present=true`, `sha256=044b4d585d7962fbe473d44d1c95784963ea7e97fea09f639427780843f2acaf`,
  `expected_sha256` the same, `expected_mode=expansion`, `sha_mode=expansion`,
  `sha256_ok=true`, `expansion_profile_set=true`; expected by mode:
  `expansion=044b4d58...`, `post_closeout=e998e9b1...`,
  `post_retirement=ddd7eb80...`. All five flags `mode=on`; live starts
  guard/prompt/runner/metrics `2026-12-25T13:04:05Z` (`earliest_eligible`
  2027-01-01T13:04:05Z, `seconds_to_eligible=314530`), panel
  `2026-12-25T13:04:03Z` (2027-01-01T13:04:03Z, `seconds_to_eligible=314528`);
  `clock_eligible=false` on all five pre-gate.
- `canaries.metrics_v2`: `present=true`, `rows=419`, `post_flip_rows=312`,
  `matched=310`, `matched_rate=1.0`, `waived_rows=["2026-12-27T23:27:28Z","2026-12-28T05:00:25Z"]`,
  `errors=0`, `differences=0`, `flag_modes={"on":312}`, `undated_rows=0`,
  `first_ts=2026-12-25T13:15:25Z`, `last_ts=2026-12-28T21:30:25Z`,
  `sha256=71486c61...`, `ok=false`. Coverage: `window_start=2026-12-25T13:04:05Z`,
  `window_end=2026-12-28T21:41:54Z`, `rows=312`, `min_rows=316`,
  `min_rows_full_week=660`, `rows_ok=false`,
  `projected_rows_at_window_end=661.48`, `rows_slack=1.48`,
  `max_gap_seconds=5075`, `max_unwaived_gap_seconds=1765`
  (`max_gap_limit_seconds=1800`), `waived_gaps=9` (metrics), `gap_ok=true`,
  `first_ok=true`, `last_ok=true`, `ok=false`.
  The dispatch's 21:34Z run observed the same drift and metrics `312/316`,
  `max_unwaived=1765`; `min_rows` scales with elapsed 15m slots.
- `canaries.panel_static_v2`: `present=true`, `rows=465`, `post_flip_rows=320`,
  `matched=312`, `matched_rate=1.0`, `waived_rows=8`
  (`2026-12-28T16:16:25Z`..`2026-12-28T18:01:25Z`, PR #1794 `b920f8a`
  bounded false-positive rows), `errors=0`, `differences=0`,
  `flag_modes={"on":320}`, `undated_rows=0`,
  `first_ts=2026-12-25T13:16:25Z`, `last_ts=2026-12-28T21:31:24Z`,
  `sha256=9e940ac6...`, `ok=true`. Coverage: `rows=320` >= `min_rows=316`
  (`rows_ok=true`), `projected_rows_at_window_end=669.48` (`slack=9.48`),
  `max_gap_seconds=2687`, `max_unwaived_gap_seconds=1792`, `waived_gaps=4`,
  `gap_ok=true`, `first_ok=true`, `last_ok=true`, `ok=true`.
  The dispatch observed panel `320/315` at 21:34Z; identical rows, scaled
  `min_rows`.
- `shadow_static`: `guard_engine_v2` `rows=14066`,
  `last_ts=2026-12-25T13:03:34Z`, `after_flip_rows=0`, `static=true`;
  `prompt_builder_v2` `rows=382`, `last_ts=2026-12-25T12:47:38Z`,
  `after_flip_rows=0`, `static=true`; `runner_stages_v2` `rows=4386`,
  `last_ts=2026-12-25T13:03:55Z`, `after_flip_rows=0`, `static=true`.
- `fallback`: `present=false`, `rows=0`, `rows_since_flip=0`,
  `undated_rows=0`, `last_ts=""`, `window_start=2026-12-25T13:04:05Z`,
  `sha256=""`, `ok=true`; `runtime/usage/shadow/router_fallback.jsonl` is
  absent on disk.
- `supervisor`: `present=true`, `bytes_scanned=22112450`,
  `lines_scanned=310740`, `window_start=2026-12-25T13:04:05Z`,
  `in_window=true`, `tracebacks_since_flip=0`,
  `first_ts=2026-12-25T13:04:05Z`, `last_ts=2026-12-28T21:41:49Z`,
  `sha256=f479b5a8...`, `ok=true`.
- `expansion`: `schedule_id=sched_expansion_week_verify`,
  `schedule_present=true`, `schedule_ok=true`, `cron="30 3 31 12 *"`,
  `window_end=2026-12-31T03:15:00Z`, `verify_at=2026-12-31T03:30:00Z`,
  `window_present=true`, `window_ok=true`, `profile=track3-expansion-2026-12`,
  `until=2026-12-31T03:15:00Z`, `after_row_pending=true`, `status=pending`,
  `satisfied=false`.

Other read-only checks at 2026-12-28T21:40Z-21:44Z:

- `copilot.env`: mode `600`; sha256
  `044b4d585d7962fbe473d44d1c95784963ea7e97fea09f639427780843f2acaf`
  (`expansion` mode); lines 37-41 all `on` (guard, prompt, runner, panel,
  metrics); line 43 `AGENTS_EXPANSION_PROFILE=track3-expansion-2026-12`.
- `runtime/process.json`: build `aa964a4`, pid 2370275, started
  2026-12-28T21:02:58Z; `runtime/web.json`: build `aa964a4`, pid 2370276,
  started 2026-12-28T21:02:56Z. `supervisor started` tail shows the 2026-12-28
  restarts `14:04:16Z` (`2042c97`), `15:03:53Z` (`dcf16ef`), `16:02:53Z`
  (`0826862`), `17:04:04Z` (`356bc8b`), `18:03:17Z` (`9552011`),
  `19:03:46Z` (`b920f8a`), `20:03:31Z` (`1bb60b6`), `21:02:59Z` (`aa964a4`).
- `./agentsctl corpus verify --json` at 21:44Z: exit 0, `ok=true`,
  `manifest_sha256=f28dbb82910f9d3b0fb2df49b0e5ba8e8532a0d770a7d65cf3ad70987eb23972`,
  `data_through=2026-12-26T10:33:33.963Z` (age 2.46 days <
  `max_age_days=8`), `window_days=7`; summary guard
  `compared=55133 differences=0 unclassified=0 verdict=pass`, prompt
  `baseline=2202 replay_compared=2202 replay_differences=0
  recorded_differences=1741 unclassified=0 unnamed_rules=0 verdict=pass`,
  result `compared=1630 differences=0 unclassified=0 verdict=pass`.
- Live web probe: `/` has 9 `/static/panel/` asset refs (>= 8);
  `/static/panel/panel.css` 200; `/static/index.html` 404;
  `/api/metrics?days=1` 200.

Watch note: the tracked 6h `report.json` (16:09:26Z) was written before PR
#1794 deployed (build `b920f8a` at 19:03:46Z), so it shows panel
`waived_rows=0` and `matched=298` (`rows=298/294`); the live 21:41:54Z
`track4 onweek --json` is the current evidence and the 13:15Z tick report is
the gate authority.

## 2. Paste-ready Step 7 report stanza (reviewer -> main)

This is the exact stanza the gate re-run sends as `next_actions` type
`report` to `main`. It lists every field named at
`docs/rewrite-parity-audit-readiness.md:1248-1257`; every `PENDING` item names
the command/job that supplies it at the gate. At gate time replace each
`PENDING` marker with the observed value; the `observed pre-gate` text is
rehearsal context and is not a gate verdict.

```text
Subject: Track 4 retirement parity re-audit 2027-01-01
Type: report (reviewer -> main)

Verdict: <PASS|FAIL|NEEDS_INPUT> — gate run <YYYY-MM-DDTHH:MM:SSZ>; <one-line basis>
Gate run/base: PENDING — reviewer manual dispatch at/after 2027-01-01T13:04:05Z (not replaced by the 13:15Z tick; readiness:689-696, packet:45). Record HEAD via `git rev-parse HEAD` and origin/main via `git fetch --quiet origin main && git log --oneline -1 origin/main`. Rehearsal base origin/main=a0eaa4c, org HEAD=aa964a4.

Per-flag PASS/FAIL (PENDING — `./agentsctl track4 onweek --json` at gate: env.flags.<flag>, canaries.*, shadow_static.*, fallback.ok, supervisor.ok, eligible, drift):
- AGENTS_GUARD_ENGINE_V2: PENDING; observed pre-gate mode=on, live_start=2026-12-25T13:04:05Z, earliest_eligible=2027-01-01T13:04:05Z, clock_eligible=false; shadow_static.guard_engine_v2 static=true after_flip_rows=0.
- AGENTS_PROMPT_BUILDER_V2: PENDING; observed pre-gate mode=on, live_start=2026-12-25T13:04:05Z, earliest_eligible=2027-01-01T13:04:05Z, clock_eligible=false; shadow_static.prompt_builder_v2 static=true after_flip_rows=0.
- AGENTS_RUNNER_STAGES_V2: PENDING; observed pre-gate mode=on, live_start=2026-12-25T13:04:05Z, earliest_eligible=2027-01-01T13:04:05Z, clock_eligible=false; shadow_static.runner_stages_v2 static=true after_flip_rows=0.
- AGENTS_METRICS_V2: PENDING; observed pre-gate mode=on, live_start=2026-12-25T13:04:05Z, clock_eligible=false; WATCH coverage rows=312 < min_rows=316, projected_rows_at_window_end=661.48, gap_ok=true, max_unwaived_gap_seconds=1765 <= 1800, 0 errors/differences, 2 waived rows; drift=["canary_coverage_low:metrics_v2"].
- AGENTS_PANEL_STATIC_V2: PENDING; observed pre-gate mode=on, live_start=2026-12-25T13:04:03Z, clock_eligible=false; coverage rows=320 >= min_rows=316, projected 669.48, gap_ok=true, max_unwaived 1792 <= 1800, 0 errors/differences, 8 waived rows.

Step 0 freeze check: observed 2026-12-28T21:40Z via `./agentsctl memory page --key rewrite.freeze --max-chars 300`: active=true; decision=rewrite.option-c-scope-and-freeze-2026-12-22; since=2026-12-22; mode=rewrite-slices; resume=Track 4. Re-check at gate: PENDING — same command.

Step 0 track4 onweek report: observed 2026-12-28T21:41:54Z via `./agentsctl track4 onweek --json`: ts=2026-12-28T21:41:54Z; ok=false; eligible=false; flags_eligible=false; clock_eligible=false; earliest_retirement=2027-01-01T13:04:03Z; drift=["canary_coverage_low:metrics_v2"]. Gate report: PENDING — `./agentsctl track4 onweek --json` at/after 2027-01-01T13:04:05Z, required ok=true eligible=true flags_eligible=true clock_eligible=true drift=[].

Step 0 tracked report.json and scheduled 13:15Z tick report: tracked file observed 2026-12-28T16:09:26Z (ok=false; drift=["canary_coverage_low:metrics_v2"]; metrics rows 290/294; panel rows 298/294). Scheduled 13:15Z tick report: PENDING — `sched_track4_retirement_verify` (job track4-onweek-verify, one-shot 2027-01-01T13:15Z) writes `runtime/usage/track4_onweek/report.json` and queues the ops report to main; read with `cat runtime/usage/track4_onweek/report.json`; required ts=2027-01-01T13:15:0xZ, ok=true, eligible=true, flags_eligible=true, clock_eligible=true, drift=[].

Step 1 flag/env/live-start continuity and sha: observed pre-gate 2026-12-28T21:40-21:41Z: all five flags =on (`copilot.env:37-41`; mode 600); sha256=044b4d585d7962fbe473d44d1c95784963ea7e97fea09f639427780843f2acaf, sha_mode=expansion, expected_mode=expansion, sha256_ok=true, expansion_profile_set=true, AGENTS_EXPANSION_PROFILE=track3-expansion-2026-12 at :43; live_start guard/prompt/runner/metrics=2026-12-25T13:04:05Z, panel=2026-12-25T13:04:03Z; clock_eligible=false (seconds_to_eligible 314530 / panel 314528); process.json build aa964a4 pid 2370275 started 2026-12-28T21:02:58Z, web.json build aa964a4 pid 2370276 started 2026-12-28T21:02:56Z; supervisor restarts 2026-12-28T14:04Z..21:02:59Z all on. Gate values: PENDING — `grep -nE '^AGENTS_(GUARD_ENGINE|PROMPT_BUILDER|RUNNER_STAGES|METRICS|PANEL_STATIC)_V2=' copilot.env`; `stat -c '%a' copilot.env; sha256sum copilot.env`; `grep -n 'supervisor started' runtime/logs/supervisor.log | tail -20`; `cat runtime/process.json; cat runtime/web.json`; `grep -nE 'AGENTS_EXPANSION_PROFILE' copilot.env || true`; plus the onweek env block at gate. Expected post-closeout sha e998e9b1... with sha_mode=post_closeout, expected_mode=post_closeout, sha256_ok=true (post-retirement ddd7eb80... only after the retirement PR); any other sha is copilot_env_sha_mismatch. If dispatched later than 2027-01-01T13:04:05Z, confirm the five flags are still on here.

Step 2 test counts: PENDING — reviewer gate re-run of the 16-module `env -u AGENTS_GUARD_ENGINE_V2 -u AGENTS_PROMPT_BUILDER_V2 -u AGENTS_RUNNER_STAGES_V2 -u AGENTS_METRICS_V2 -u AGENTS_PANEL_STATIC_V2 -u AGENTS_EXPANSION_PROFILE python3 -m unittest ...` suite with flags unset and with the live env exported (set AGENTS_PROMPT_CORPUS=/home/user/projects/agents/runtime/corpus/prompt.jsonl), plus `TMPDIR=/tmp python3 -m unittest system.tests.test_deviation` (readiness:751-796). Rehearsal baseline 2026-12-27 at 68692e3: 480 OK (0 failures/errors/skips) in both envs (24 guard_engine_v2 + 15 prompt_builder_v2 + 11 runner_stages_v2 + 17 metrics_v2 + 9 panel_split + 7 web_panel_static + 7 panel_shadow + 3 panel_drift + 11 guard_approval + 6 guard_rules + 10 expansion_profile + 280 static_index + 31 track4_onweek + 23 track0_freeze + 14 router_fallback + 12 project_report); test_deviation 187 OK. PASS requires rc=0, no failures/errors, count >= 480, zero skips (any skip is FAIL).

Step 3 differential counts and manifest: PENDING — reviewer gate re-run of `AGENTS_GUARD_CORPUS=/home/user/projects/agents/runtime/corpus/guard.jsonl python3 -m unittest system.tests.test_guard_differential`, `AGENTS_PROMPT_CORPUS=/home/user/projects/agents/runtime/corpus/prompt.jsonl python3 -m unittest system.tests.test_prompt_differential`, and `./agentsctl corpus verify --json` (readiness:797-826). Live pre-gate `corpus verify --json` at 2026-12-28T21:44Z: rc=0, ok=true, manifest_sha256=f28dbb82910f9d3b0fb2df49b0e5ba8e8532a0d770a7d65cf3ad70987eb23972, data_through=2026-12-26T10:33:33.963Z (age 2.46d < max_age_days=8), guard compared=55133 differences=0, prompt baseline=2202 replay_compared=2202 replay_differences=0 recorded_differences=1741 unclassified=0, result compared=1630 differences=0, all verdict=pass. Differential replay counts at gate: PENDING — same commands (rehearsal 2026-12-27: guard compared=55133 differences=0; prompt compared=2202 identical=2202 differences=0, 0 skips). PASS requires differences=0, not skipped, count matches the current manifest and > 0, fresh non-stale manifest.

Step 4 canary row counts/gaps and shadow-freeze results: PENDING at gate — the Step 4 fixed-window script (readiness:827-1112; window 2026-12-25T13:04:05Z..2027-01-01T13:04:05Z, panel 13:04:03Z), `./agentsctl track4 onweek --json`, and `runtime/usage/shadow/{metrics_v2,panel_static_v2}.jsonl` plus the three shadow logs. Observed pre-gate 2026-12-28T21:41:54Z: metrics_v2 post_flip_rows=312; matched=310; waived_rows=2 (2026-12-27T23:27:28Z, 2026-12-28T05:00:25Z); errors=0; differences=0; flag_modes={"on":312}; undated_rows=0; first_ts=2026-12-25T13:15:25Z; last_ts=2026-12-28T21:30:25Z; coverage rows=312 < min_rows=316 (rows_ok=false), projected_rows_at_window_end=661.48 (slack 1.48 vs full-week 660), max_gap_seconds=5075, max_unwaived_gap_seconds=1765 (<=1800), waived_gaps=9, gap_ok=true, first_ok=true, last_ok=true, ok=false. panel_static_v2 post_flip_rows=320; matched=312; waived_rows=8 (2026-12-28T16:16:25Z..18:01:25Z, PR #1794); errors=0; differences=0; flag_modes={"on":320}; undated_rows=0; first_ts=2026-12-25T13:16:25Z; last_ts=2026-12-28T21:31:24Z; coverage rows=320 >= min_rows=316 (rows_ok=true), projected 669.48 (slack 9.48), max_gap_seconds=2687, max_unwaived_gap_seconds=1792 (<=1800), waived_gaps=4, gap_ok=true, first_ok=true, last_ok=true, ok=true. shadow-freeze: guard_engine_v2 rows=14066 last_ts=2026-12-25T13:03:34Z after_flip_rows=0 static=true; prompt_builder_v2 rows=382 last_ts=2026-12-25T12:47:38Z after_flip_rows=0 static=true; runner_stages_v2 rows=4386 last_ts=2026-12-25T13:03:55Z after_flip_rows=0 static=true. Live web probe: / panel asset refs=9 (>=8); panel.css 200; static/index.html 404; /api/metrics?days=1 200. PASS at gate requires: metrics >=660 rows and panel >=660 rows in the fixed window; all flag=on; all matched=true except exact waived rows; 0 errors; changed_blocks/differences empty; max unwaived gap <=1800s (only the 13 exact KNOWN_STALL_GAPS waivers: 9 metrics + 4 panel); first row within 30m of start; last row within 30m of window end; shadow logs zero rows after 2026-12-25T13:04:05Z.

Step 5 fallback scan and named risk: PENDING at gate — fields from the Step 0 `./agentsctl track4 onweek --json` report and the scheduled 13:15Z tick report (`runtime/usage/track4_onweek/report.json`, written by sched_track4_retirement_verify). Observed pre-gate 2026-12-28T21:41:54Z: fallback present=false; rows=0; rows_since_flip=0; undated_rows=0; last_ts=""; supervisor present=true; lines_scanned=310740; tracebacks_since_flip=0; first_ts=2026-12-25T13:04:05Z; last_ts=2026-12-28T21:41:49Z (fallback.ok=true; supervisor.ok=true; router_fallback.jsonl absent; supervisor bytes_scanned=22112450; in_window=true). Named risk (readiness sec 6.1, on-mode fallback): all four routers return the legacy answer on a v2 exception and record a bounded router_fallback row (`router`, `shadow_stage`, `error`, identifiers); post-flip rows must be 0, or every row explained and matched to a recorded cause before retirement; drift tokens router_fallback:<N>, router_fallback_undated, supervisor_traceback:<N>, supervisor_log_missing each make eligible=false. Manual cross-checks at gate: fallback JSON script (`PASS router-fallback-0`), traceback scan (`PASS fallback-tracebacks`), `./agentsctl health --json --no-panel` exit 0. FAIL on any unexplained router_fallback row, any supervisor traceback, or any off/shadow flag value in a restart.

Step 6 expansion close-out status: PENDING until 2026-12-31T03:30Z and gate — supplied by `sched_expansion_week_verify` (cron `30 3 31 12 *` UTC), `grep -n AGENTS_EXPANSION_PROFILE copilot.env || true`, `ep.compare('/home/user/projects/agents', since='2026-12-24T03:15:00Z', until='2026-12-31T03:15:00Z')`, `./agentsctl track4 onweek --json`, and the after-row/docs updates in `docs/behaviour-contract.md` sec 14 and the Track 4 audits. Observed pre-gate 2026-12-28T21:41:54Z: schedule_ok=true; window_ok=true; profile=track3-expansion-2026-12; window_end=2026-12-31T03:15:00Z; verify_at=2026-12-31T03:30:00Z; after_row_pending=true; status=pending; satisfied=false; AGENTS_EXPANSION_PROFILE=track3-expansion-2026-12 still at `copilot.env:43`; sha 044b4d58... (expansion mode). PASS requires status=verified, after_row_pending=false, after row recorded (no `**After row: pending**`), expansion runs > 0 with baseline-vs-expansion numbers recorded, profile line gone, sha e998e9b1... with sha_mode=post_closeout, expected_mode=post_closeout, sha256_ok=true, drift contains neither expansion_profile_still_set nor copilot_env_sha_mismatch, and the five flags still on with unchanged clock starts. If expansion runs = 0 or close-out is unrecorded, report needs_input to main, not green.

Handoff/eligibility: retirement PR / freeze flip is eligible only when this report is PASS and the ops retirement re-audit (`docs/rewrite-retirement-audit.md` sec 4) is also green; then `main`/`ops` set `rewrite.freeze` active=false under a separate eligible record and the retirement PR applies the per-flag splits in section 3 (readiness:1260-1264). If dispatched later than 2027-01-01T13:04:05Z, this report confirms the five flags are still on in Step 1; the Step 4 window remains the fixed seven-day gate interval 2026-12-25T13:04:05Z..2027-01-01T13:04:05Z (panel 13:04:03Z).
```

## 3. PASS acceptance checks (beyond field presence)

The stanza is necessary but not sufficient: a PASS verdict requires every
threshold below, evaluated on the live gate run, not on a partial field set or
this pre-gate snapshot. "Observed pre-gate" is context only.

| Step | PASS threshold (gate) | FAIL / named difference conditions | Observed pre-gate 2026-12-28 |
|---|---|---|---|
| Step 0 base/inputs | HEAD and `origin/main` recorded; freeze still `active=true; mode=rewrite-slices; resume=Track 4`; at/after 2027-01-01T13:04:05Z `track4 onweek` reads `ok=true eligible=true flags_eligible=true clock_eligible=true drift=[]`; 13:15Z tick report reviewed in `report.json`; no unrelated flag/config change since `eb6b0ae` | any unexpected change to flags, `org.json`, schedules or freeze is a named difference to report to `main`; an explained `copilot_env_sha_mismatch` after the 2026-12-31 close-out is a named difference, not a rollback (Step 6) | origin/main `a0eaa4c`, org HEAD `aa964a4`; freeze `active=true`; onweek `ok=false` with drift `canary_coverage_low:metrics_v2` (pre-eligibility) |
| Step 1 flag/env | all five flags `=on`; `now >= 2027-01-01T13:04:05Z` (panel 13:04:03Z); continuous `on` >= 7x24h from 2026-12-25T13:04:05Z (panel 13:04:03Z); every supervisor/web restart after the flip ran with flags `on`; shadow logs zero rows after 2026-12-25T13:04:05Z; env sha `e998e9b1...` (post-closeout) with `env.sha_mode=post_closeout`, `env.expected_mode=post_closeout`, `env.sha256_ok=true`; `expansion_profile_still_set` false | flag `off`/`shadow` or any shadow log write after the flip restarts the 7x24h clock and FAILs Step 1; any other sha is `copilot_env_sha_mismatch` drift; re-confirm flags on if run is dispatched > 13:04:05Z | all five `on`, mode 600, sha `044b4d58...` (`expansion` mode still correct pre-closeout), clocks unchanged, process/web build `aa964a4`; `clock_eligible=false` |
| Step 2 tests | 16-module suite exit 0 in both unset and live flag envs; no failures/errors; count >= 480 baseline (per-module baseline at `68692e3`); zero skips with `AGENTS_PROMPT_CORPUS` set; `test_deviation` 187 OK | any failure/error, count < 480, or any skip is FAIL; a skip caused by missing corpus env is FAIL | not re-run in this note; rehearsal 2026-12-27: 480 OK both envs, `test_deviation` 187 OK |
| Step 3 differentials | `test_guard_differential` prints `differences=0`, compared count matches current manifest and > 0, not skipped; `test_prompt_differential` prints `differences=0`, not skipped; `./agentsctl corpus verify --json` exits 0 with fresh manifest (age < `max_age_days=8`), all sub-verdicts `differences=0 unclassified=0 verdict=pass` | any nonzero differences, any skip, count mismatch, missing corpus, or stale manifest (> max age) is FAIL, not green | `corpus verify --json` at 21:44Z: ok=true, manifest `f28dbb82...`, `data_through=2026-12-26T10:33:33.963Z`, guard 55133/0, prompt replay 2202/2202/0, result 1630/0, all pass; differential replay not re-run here (PENDING) |
| Step 4 canaries/shadow | metrics and panel each >= 660 rows in fixed 2026-12-25T13:04:05Z..2027-01-01T13:04:05Z (panel start/end 13:04:03Z); all `flag=on`; all `matched=true` excluding the exact waived rows (2 metrics false positives, 8 panel false positives under PR #1794); 0 errors; changed_blocks/differences empty; max unwaived gap <= 30m; only the 13 exact KNOWN_STALL_GAPS (9 metrics + 4 panel) waived; first row within 30m of start, last within 30m of window end; shadow logs frozen; web probes 9 asset refs / 200 / 404 / 200 | any unmatched row not explicitly waived by main ruling is FAIL; any new >1800s unwaived gap fails `gap_ok`; coverage rows < 660 fails `rows_ok` (three more missed metrics slots from the current 662 projection fail); any shadow write after flip fails | metrics 312/316 (`rows_ok=false`, projected 661.48, slack 1.48; gap_ok=true, 1765s max unwaived, 9 waived gaps, 2 waived rows, 0 errors/diffs); panel 320/316 (`rows_ok=true`, projected 669.48, 1792s, 4 waived gaps, 8 waived rows, 0 errors/diffs); shadow after_flip_rows=0 for guard/prompt/runner; web probe PASS |
| Step 5 fallback/risk | fallback `present=false, rows=0, rows_since_flip=0, undated_rows=0, last_ts=""`, `fallback.ok=true`; supervisor `present=true, lines_scanned=310740+, tracebacks_since_flip=0, first_ts=2026-12-25T13:04:05Z, last_ts=gate time`, `supervisor.ok=true`; no `router_fallback`/`router_fallback_undated`/`supervisor_traceback`/`supervisor_log_missing` drift; manual `PASS router-fallback-0`, `PASS fallback-tracebacks`; `health --json --no-panel` exit 0 | any `router_fallback` row requires triage to a recorded cause before retirement (unexplained row is FAIL); any supervisor traceback in window fails; missing supervisor log fails `supervisor_log_missing`; any off/shadow restart value fails | fallback absent/0/0/0/""; supervisor present, 310740 lines, 0 tracebacks, first 2026-12-25T13:04:05Z, last 2026-12-28T21:41:49Z; risk signal active, no rows |
| Step 6 expansion | `sched_expansion_week_verify` fired 2026-12-31T03:30Z; after row recorded in `docs/behaviour-contract.md` sec 14 and both audits; onweek `expansion.status=verified`, `after_row_pending=false`; `ep.compare` expansion runs > 0 with baseline-vs-expansion numbers recorded; profile line gone; sha `e998e9b1...`; `sha_mode/expected_mode=post_closeout`, `sha256_ok=true`; no `expansion_profile_still_set`/`copilot_env_sha_mismatch` drift; all five flags `on` with clock starts unchanged | any `expansion_profile_still_set`, sha mismatch, flag off/shadow, coverage/canary gap or stale edge is FAIL (record exact drift and list to `main`); expansion runs = 0 or unrecorded close-out is `needs_input` to `main`, not green | status=pending, after_row_pending=true, profile line still at `copilot.env:43`, sha `044b4d58...`; `sched_expansion_week_verify` `30 3 31 12 *` armed |
| Step 7 report/handoff | exact subject `Track 4 retirement parity re-audit 2027-01-01`, type `report`, every field above present and resolved; explicit per-flag PASS/FAIL; PASS only if all Step 0-6 checks PASS and no unexplained drift; `eligible=true`, `drift=[]`; `next_actions` to `main`; handoff states retirement PR / freeze flip requires this PASS plus green G5 ops re-audit | any placeholder/PENDING left, any missing field (`present`/`rows`/`rows_since_flip`/`undated_rows`/`last_ts`; supervisor `present`/`lines_scanned`/`tracebacks_since_flip`/`first_ts`/`last_ts`), or PASS declared while any gate is red → NO-GO wording (sec 4); judge report fields, not the CLI exit code (the scheduled `scheduler_job` exits 0 even when not eligible; manual `track4 onweek --json` exits 1 on `ok=false`) | this rehearsal supplies the stanza; gate fields PENDING |

## 4. GO/NO-GO, needs_input and deferral wording (packet sec 3)

Rule (`docs/rewrite-track4-lift-decision-packet.md:56-58`): **GO** only when
G1-G5 and G7 are green in one recorded check (the same lift run/thread) and
the G6 deferral is recorded; record the check, gate evidence and the lift
timestamp. **NO-GO**: any red gate means no lift and a recorded deferral
naming the exact failing gate and its evidence; do not lift on a partial set,
an unexplained canary row or an unrefreshed audit. **No new human approval**
is required under option C and the accepted G6 deferral
(`rewrite.g6.deferral-2026-12-28`) unless a gate is red and a decision is
needed or a human decision is explicitly requested; the retirement PR stays
deferred to the 2027-01-15T13:15Z re-audit (`sched_track4_retirement_reaudit`). **G4 dispatch trigger**: the manual `main` -> `reviewer` dispatch must carry `Trigger: risk:cutover` (`docs/rewrite-parity-audit-readiness.md:1449-1460`; `system/agentsctl/inbox.py:1137`) or it is cancelled at enqueue (`review_trigger`; `org/ROLES.md:48-54`).
If the expansion comparison has expansion runs = 0 or close-out is
unrecorded, treat the gate as not met and report `needs_input` to `main`, not
green (`docs/rewrite-parity-audit-readiness.md:1241-1243`).

Exact paste-ready wording when any gate is red (reviewer -> `main`):

```text
Subject: Track 4 retirement parity re-audit 2027-01-01
Type: report (reviewer -> main)

Verdict: FAIL — NO-GO at <YYYY-MM-DDTHH:MM:SSZ>
Failing gate: <G1|G2|G3|G4|G5|G7> — <exact failing gate and its evidence path:line>
Observed: <field=value; drift=["..."]; rows=.../...; errors=...; exit=...>
Required: <threshold from readiness sec 5 Step N / runbook gate table>
Step 0 freeze check: active=true; decision=rewrite.option-c-scope-and-freeze-2026-12-22; since=2026-12-22; mode=rewrite-slices; resume=Track 4
Deferral: No lift at <ts>: <gate> is red because <exact failing gate and its evidence>. rewrite.freeze remains active=true; the retirement PR remains deferred under rewrite.g6.deferral-2026-12-28 (re-audit 2027-01-15T13:15Z). Do not lift on a partial set, an unexplained canary row or an unrefreshed audit.
Requested decision (needs_input, only if a human decision is needed): <one clearly identifiable decision question>
```

Exact paste-ready wording when the gate is not met for missing evidence
(e.g. missing 13:15Z tick report, `expansion` runs = 0, close-out
unrecorded, missing/stale corpus):

```text
Subject: Track 4 retirement parity re-audit 2027-01-01
Type: report (reviewer -> main)

Verdict: NEEDS_INPUT — gate not met at <YYYY-MM-DDTHH:MM:SSZ>
Missing / unrecorded: <missing evidence, e.g. expansion runs=0 or after row pending>
Evidence: <command output or path:line>
Deferral: No lift at <ts>: gate <Gx> is not met because <missing evidence>. rewrite.freeze remains active=true (mode=rewrite-slices, resume=Track 4); re-check <tick/date>.
Question: <one clearly identifiable decision question for main or the human>
```

When the report is green, the verdict line is
`Verdict: PASS — <ts>`; the GO decision itself is the single recorded check in
packet sec 3 by `main`/`ops` (sec 5), not the reviewer's report alone.

## 5. Matching main-side routing step and gate-day sequence

The report's path matches the packet timeline
(`docs/rewrite-track4-lift-decision-packet.md:42-47`, `:54-58`) and the G5
tick rehearsal (`docs/rewrite-track4-g5-gate-tick-rehearsal-2026-12-27.md:112-130`):

| UTC/order | Actor | Action | Dependency / evidence |
|---|---|---|---|
| 2027-01-01T13:15Z | `ops` job `sched_track4_retirement_verify` (track4-onweek-verify) | Runs `track4_onweek`, writes `runtime/usage/track4_onweek/report.json`, queues one report to `main` with subject `Track 4 on-week gate: retirement eligible (5/5 flags on for 7x24h)`; last line states reviewer parity audit is still required before `rewrite.freeze active=false` and the retirement PR is separate | Packet :44; G5 rehearsal :112-130; schedule `system/config/schedules.json:174-186` (armed 2027-01-01T13:15:00Z) |
| after 13:15Z report | `main` -> `reviewer` | `main` dispatches the G4 independent parity audit manually at/after 2027-01-01T13:04:05Z (the tick does not replace it) with a `Trigger:` line (`Trigger: risk:cutover`; readiness sec 8 skeleton `:1449-1460`) so the task is not cancelled as `review_trigger`; route the G4 report to `main` | Packet :45; readiness:689-696, sec 8 `:1426-1463`; packet :20 G4; `org/ROLES.md:48-54`; `system/agentsctl/inbox.py:1137`, `:1415-1436` |
| G4 audit | `reviewer` | Runs readiness sec 5 Steps 0-7 and sends this Step 7 report to `main` (`next_actions` type `report`, subject `Track 4 retirement parity re-audit 2027-01-01`) | Readiness:1245-1264; this note sec 2; packet :20 |
| 2027-01-01T13:20Z | `ops` (one-shot `sched_track4_g5_reaudit`) | G5 retirement re-audit: refresh `docs/rewrite-retirement-audit.md` at/after 2027-01-01T13:04:05Z with week-`on` met per flag and deferred-reason column resolved under `rewrite.g6.deferral-2026-12-28`, open a docs-only PR, report to `main`; finishes `needs_input` on missing report, ineligible flag or non-empty drift. Manual `ops` fallback if the schedule misses | Packet :46; schedule `system/config/schedules.json:202-216`; task `msg_1798441064628f29c44`; runbook :17 |
| after G4 and G5 reports green | `main` | Single go/no-go check in packet sec 3 in one recorded check/thread: G1-G5 and G7 green + G6 deferral recorded; record the check, gate evidence and lift timestamp | Packet :47, :54-58; runbook :9, :37 |
| if GO | `ops` | Rewrite the single authoritative `rewrite.freeze` state fact `active=false` preserving decision/mode/resume; verify post-lift (`memory page` shows active=false; `work has-work ... --json` shows `rewrite_freeze=false`, `backlog_ready_floor_waived=false`, no `rewrite_freeze_next`); then start the refill-to-first-tick sequence | Packet :47; runbook :39-42, :57-65; post-lift rehearsal `docs/rewrite-track4-silift-rehearsal-2026-12-27.md:114-122` |
| if NO-GO | `main`/`ops` | No lift; recorded deferral naming the exact failing gate and its evidence; `rewrite.freeze` stays `active=true`; do not lift on a partial set, an unexplained canary row or an unrefreshed audit | Packet :57; runbook :9, :151 |

G6 is already green via the recorded deferral (`rewrite.g6.deferral-2026-12-28`,
owner `main`, re-audit 2027-01-15T13:15Z) and needs no reviewer action; the
retirement PR and flag/old-module deletion stay deferred (`docs/rewrite-retirement-audit.md`).

## 6. Limits, watch items and anchor notes

- This is an observed-values rehearsal at the pre-gate snapshot; no post-gate
  number is invented. Every `PENDING` entry in sec 2 must be replaced by the
  named gate command/job output before the report is sent. The report is not
  PASS while the live pre-gate drift is non-empty.
- Current `metrics_v2` coverage is the one watch: 312 rows vs scaled
  `min_rows=316` at 21:41:54Z (`rows_ok=false`), with `projected_rows_at_window_end=661.48`
  versus the full-week 660 requirement (slack 1.48 rows; the G2 rehearsal at
  09:23Z projected 662 rows / 2-row margin at the gate). `gap_ok=true` with
  1765s max unwaived (<=1800s) and 9 waived gaps; any new unwaived gap >1800s
  or three more missed metrics slots fails the gate. Panel is `ok=true`
  (320/316, projected 669.48, 1792s max unwaived, 4 waived gaps, 8 waived
  rows from PR #1794).
- The tracked 6h `report.json` at 2026-12-28T16:09:26Z predates PR #1794 and
  today's later rows; the scheduled 13:15Z tick report is authoritative for
  the gate. Do not treat the 16:09:26Z file as the gate tick report.
- Anchor traceability: at branch head `a0eaa4c`, Step 7 is
  `docs/rewrite-parity-audit-readiness.md:1245-1264` (field list `:1248-1257`,
  sec 6 starts `:1266`); `e34b8ee` had `:1236-1255`, and the task's
  `:1236-1259` / `:1240-1257` anchors are at the earlier head. Step 0 is
  `:698`, Step 1 `:719`, Step 2 `:751`, Step 3 `:797`, Step 4 `:827`,
  Step 5 `:1113`, Step 6 `:1209`. Packet G4 is `:20`, sec 3 is `:54-58`
  (GO `:56`, NO-GO `:57`, no-new-human-approval `:58`), timeline
  `:42-47`. The `45d614a` refresh adds the G4 dispatch `Trigger:`-line requirement only (readiness sec 8 `:1426-1463` (at `45d614a`; `:1426-1465` at `7503bfc`); prior anchors re-checked unchanged). Prior rehearsal conditions 2-3 (anchor/baseline hygiene) remain
  docs hygiene; this note changes no gate procedure.
- Scope: no flag, `copilot.env`, `system/config/org.json`,
  `system/config/schedules.json`, `rewrite.freeze`, SI row or code/test
  change. Only this docs note is added.
