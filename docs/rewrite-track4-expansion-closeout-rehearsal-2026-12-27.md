# Track 4 pre-retirement rehearsal: expansion close-out (`sched_expansion_week_verify`, 2026-12-31T03:30Z)

Status: current, owner `ops`, author `ops`, 2026-12-27. Docs-only and
read-only: this page edits no live `copilot.env`, `AGENTS_*` flag,
`system/config/org.json`, `system/config/schedules.json`, `rewrite.freeze`,
SI row or `KNOWN_STALL_GAPS`; no restart was queued. Rehearsal base: branch
`agent/ops/msg-1798384350543e78ec6`, task base origin/main `0c97ac1`
(2026-12-27T15:05Z), current origin/main `b0bb1f4` at rehearsal time (PRs
#1711/#1712/#1713 landed after the task snapshot); anchors are pinned at
`b0bb1f4` with the `0c97ac1` line numbers noted where they shifted.
Updated 2026-12-28 (docs-only post-#1794/#1796 anchor refresh, slice
`msg_1798489339144e7025b`): operational `track4_onweek.py` anchors in sec 2-4
and sec 7 were re-derived at `origin/main` `b4a74b2` (`EXPANSION_VERIFY_AT`
`:249`, `EXPANSION_AFTER_ROW_PENDING` `:250`, `POST_CLOSEOUT_ENV_SHA256`
`:87`, `_env_expected_mode`/`_check_env` `:352-418`, `_check_expansion`
`:747-839`, after-row check `:803-824`, `verify` `:842-895`, live-start
constants `:64-72`); historical `b0bb1f4`-labelled notes stay unchanged; no
code, flag, config, `rewrite.freeze`, SI row or runtime state changed.
Updated 2026-12-29 (docs-only G3 close-out fail-closed refresh): operational
`track4_onweek.py` anchors in sec 2-4, sec 7.2-7.3 were re-derived at
`origin/main` `2a8a261` (`EXPANSION_VERIFY_AT` `:325`,
`EXPANSION_AFTER_ROW_PENDING` `:326`, `POST_CLOSEOUT_ENV_SHA256` `:115`,
`_env_expected_mode`/`_check_env` `:472-538`, `_check_expansion`
`:1017-1243`, after-row/audit checks `:1142-1214`, `verify` `:2148-2220`,
live-start constants `:92-98`); sec 7.3 now names the required after-row and
audit-refresh marker formats; historical `b0bb1f4`/`b4a74b2`-labelled notes
stay unchanged.
Updated 2026-12-30 (gate-day slot protection, `msg_1798604952146013a61`):
`sched_expansion_week_verify` note/body now carry the step 5 restart/update
timing guard and the step 7 expected-drift ruling (sec 7.2-7.3);
`metrics_v2` has zero integer slack (12 missed slots, all before
2026-12-29T22:09Z) and active build `b7bf997` carries #1796/#1797/#1844. No
flag, env, freeze, SI or runtime state changed.

Updated 2026-12-30 (docs-only pre-gate anchor refresh at `origin/main`
`9e28a05`, post-#1854/#1855 and re-derived after #1856/#1857): the
operational `track4_onweek.py` anchors in sec 2-4 and sec 7 were re-derived
by symbol (`EXPANSION_VERIFY_AT` `:358`, `EXPANSION_AFTER_ROW_PENDING` `:359`,
`POST_CLOSEOUT_ENV_SHA256` `:116`, `_env_expected_mode` `:505-516`,
`_check_env` `:519-571`, `_check_expansion` `:1089-1275`, after-row check
`:1050-1060`/`:1063-1086`, `verify` `:2279-2352`, live-start constants
`:93-101`; `system/config/schedules.json:149-163` `sched_expansion_week_verify`);
historical `b0bb1f4`-labelled notes stay unchanged; no flag, env, freeze, SI
or runtime state changed.

Updated 2026-12-30 (G3 negated after-row wording fails closed,
`msg_1798622091853658207`; docs-only slice, code on branch
`agent/ops/msg-1798622091853658207` on top of `origin/main` `6d883ce`):
`_expansion_after_row_recorded` (`track4_onweek.py:1056-1068`) now rejects
negated / not-yet-recorded / unrecorded / missing / absent / awaiting /
unavailable after-row segments via `_EXPANSION_AFTER_ROW_NEGATED_RE`, while
recorded rows (`failures per run 0`, `0 failed`) still pass; operational
`track4_onweek.py` anchors re-derived at the new code HEAD:
`EXPANSION_VERIFY_AT` `:359`, `EXPANSION_AFTER_ROW_PENDING` `:360`,
`POST_CLOSEOUT_ENV_SHA256` `:117`, `_env_expected_mode` `:506-517`,
`_check_env` `:520-572`, `_check_expansion` `:1097-1283`, after-row/audit
checks `:1056-1094`, `verify` `:2287-2360`; historical `b0bb1f4`/`b4a74b2`/
`2a8a261`/`9e28a05`-labelled notes stay unchanged; no flag, env, freeze, SI
or runtime state changed.

Updated 2026-12-30 (G3 modal/prospective after-row wording fails closed,
`agent/ops/track4-afterrow-failclosed` on `origin/main` `d4bf54c`):
`_expansion_after_row_recorded` (`track4_onweek.py:1064-1080`) now also
rejects modal / prospective / conditional / uncertain / planned wording
(may, might, would, could, should, will, if, only if, whether, unknown,
unless, tentative, planned, prospective, future, conditional, expected,
upcoming, ...; `_EXPANSION_AFTER_ROW_UNCERTAIN_RE`) and interrogative
`After row ...?` segments, while recorded rows (`After row: baseline 0/0
vs expansion 0/0 recorded.` and the tracked-window lines) still pass;
operational `track4_onweek.py` anchors re-derived at the new code HEAD:
`_expansion_after_row_recorded` `:1064-1080`, `_check_expansion`
`:1109-1295`, after-row/audit checks `:1064-1106`, `verify` `:2433-2506`;
prior labelled notes stay unchanged; no flag, env, freeze, SI or runtime
state changed.

Updated 2026-12-30 (pre-gate parser hardening,
`agent/ops/msg-1798627208223672427` on `origin/main` `0357c01`; docs-only):
`_week_on_met` (`track4_onweek.py:1443-1460`) now rejects post-`met` denials
(`met = false`, `met? no`) and `_latest_audit_refresh_date` (`:1506-1522`,
helper `_audit_refresh_marker_positive` `:1489-1503`) rejects
negated/prospective refresh wording (not/never/pending/expected/planned/will
be/awaiting/yet to be/next) while positive markers such as
`Refreshed: 2027-01-01T13:20:00Z`, `Updated 2027-01-01` or
`week-on condition met` still pass; re-derived operational anchors `_recorded_gate_report` `:1536-1700`,
G5 fallback `:1629-1669`, `verify` `:2385-2458`; prior labelled notes stay
unchanged; no flag, env, freeze, SI or runtime state changed.

Summary: command-by-command read-only rehearsal of
`system/config/schedules.json:149-163` (`sched_expansion_week_verify`, cron
`30 3 31 12 *` UTC, date guard 2026-12-31, `next_run 2026-12-31T03:30:00Z`)
steps 1-7 against live home data at 2026-12-27T16:40-16:51Z. Every step
target still exists and its command runs at `b0bb1f4`; the env edit dry-run
proves `044b4d58...` -> `e998e9b1...` removing only `copilot.env:43` with
the five v2 flag lines `:37-41` unchanged; `track4_onweek` post-closeout
state is proven by 217 passing tests at `b0bb1f4` and a temp-home
simulation. Live
`metrics_v2` canary coverage/gap drift is present today (owned by the
running/queued slices, not this one) and must be cleared before step 7 can
claim a clean close-out.

## 1. Baseline and freeze verification

| Check | Command | Result (UTC) | Status |
|---|---|---|---|
| `copilot.env` hash | `sha256sum /home/user/projects/agents/copilot.env` | `044b4d585d7962fbe473d44d1c95784963ea7e97fea09f639427780843f2acaf` at 16:46Z | PASS |
| env file mode | `ls -l copilot.env` | `-rw-------` (600), 1,945 bytes, mtime 2026-12-25 21:46 -0500 at 16:46Z | PASS |
| flag lines | `grep -nE '^AGENTS_(GUARD_ENGINE_V2\|PROMPT_BUILDER_V2\|RUNNER_STAGES_V2\|PANEL_STATIC_V2\|METRICS_V2)=' copilot.env` | `:37-41` all `=on` at 16:46Z | PASS |
| expansion line | `grep -n AGENTS_EXPANSION_PROFILE copilot.env` | `:43 AGENTS_EXPANSION_PROFILE=track3-expansion-2026-12` at 16:46Z | PASS |
| window file | `cat runtime/usage/shadow/expansion_profile.window.json` | profile `track3-expansion-2026-12`, since `2026-12-24T03:15:00Z`, until `2026-12-31T03:15:00Z`, recorded_by `ops` at 16:46Z | PASS |
| schedule store | `sha256sum system/config/schedules.json` (live vs worktree) | both `1181d2f41257e16ea5873d553c043fe6504a1f4ef01e6ba1e309027334e3a291`; entry `:149-163` enabled (was `:137-151` at `b0bb1f4`), `cron 30 3 31 12 *`, `tz UTC`, `location home`, `outside_window true` at 16:46Z | PASS |
| schedule next run | `./agentsctl schedules --json` | `next_run 2026-12-31T03:30:00Z`, `last_run null`, enabled at 16:50Z | PASS |
| date guard | `python3 -c "import datetime,sys; sys.exit(0 if datetime.datetime.now(datetime.timezone.utc).date()==datetime.date(2026,12,31) else 1)"` | exit 1 today (expected; fires only 2026-12-31 UTC) at 16:49Z | PASS |
| `rewrite.freeze` | `./agentsctl memory page --key rewrite.freeze --max-chars 200` | `active=true; decision=rewrite.option-c-scope-and-freeze-2026-12-22; since=2026-12-22; mode=rewrite-slices; resume=Track 4` at 16:50Z | PASS |
| live root / build | `git -C /home/user/projects/agents log -1 --oneline`; `cat runtime/process.json` | root HEAD `bdd38f5`, supervisor build `bdd38f5`, pid 2794699, started 2026-12-27T15:57:03Z at 16:46Z | PASS (current main `b0bb1f4` is one docs/test commit ahead) |
| pre-window backup | `ls -l ~/.cache/ops-expansion-window-20261224/env.bak`; `sha256sum` | `-rw-------` 600, 1,772 bytes, sha256 `19c6e77d...`, 39 lines, flags `:37-39` still `shadow`, no panel/metrics/expansion line at 16:48Z | PASS (snapshot only; NOT a close-out restore source, see sec 6.1) |
| live on-week gate | `./agentsctl track4 onweek --json` | `ts 2026-12-27T16:51:10Z`, `drift=[canary_coverage_low:metrics_v2, canary_gap:metrics_v2]`, `env.sha_mode=expansion`, `sha256_ok=true`, all five flags `on`, expansion `pending` | PASS baseline; drift owned by running/queued slices (sec 6.2) |

## 2. Scheduled close-out steps 1-7 validated at `b0bb1f4`

| Step | Exact command / target (validated) | Rehearsal result (UTC) | Status |
|---|---|---|---|
| 1 flag grep | `grep -n AGENTS_EXPANSION_PROFILE copilot.env` (cwd `/home/user/projects/agents`) | `43:AGENTS_EXPANSION_PROFILE=track3-expansion-2026-12` at 16:46Z | PASS |
| 1 row counts | Python count of `runtime/usage/shadow/expansion_profile.jsonl` by `profile` in `2026-12-24T03:15:00Z..2026-12-31T03:15:00Z` (script in sec 7.1) | total 990 rows (0 malformed); all-time baseline 91 / expansion 899; **in-window baseline 3 / `track3-expansion-2026-12` 899**; first `2026-12-24T03:24:57Z`, last `2026-12-27T16:43:43Z` | PASS |
| 2 compare | `python3 -c "import sys,json; sys.path.insert(0,'system'); from agentsctl import expansion_profile as ep; print(json.dumps(ep.compare('/home/user/projects/agents', since='2026-12-24T03:15:00Z', until='2026-12-31T03:15:00Z'), indent=2))"` | exit 0; baseline runs=3 completed=2 failed=1 rate=0.6667 failures/run=0.3333 usd=1.3825 merges=0 cost/merge=null; expansion runs=899 completed=807 failed=92 rate=0.8977 failures/run=0.1023 usd=59.4602 merges=36 cost/merge=1.6517; **expansion runs > 0** at 16:46Z | PASS (partial window; final numbers only at 2026-12-31T03:15Z) |
| 3 contract after row | `docs/behaviour-contract.md:969` at `b0bb1f4` (`:965` at `0c97ac1`): the sentence `**After row: pending** until the window ends; no live expansion-week numbers are claimed before 2026-12-31T03:15Z.` (lines 960-970 context) | target present; `track4_onweek.EXPANSION_AFTER_ROW_PENDING = "**After row: pending**"` (`track4_onweek.py:360`, was `:326` at `9e28a05`, `:167` at `b0bb1f4`) is the exact literal that must be removed and replaced with the recorded after row (window since/until, baseline vs expansion runs, completion rate, failures per run, cost per merge with completed/failed/usd/merges) | PASS target; replacement NOT RUN (docs-only rehearsal) |
| 4 audit rows | `docs/rewrite-retirement-audit.md:52` (`AGENTS_EXPANSION_PROFILE` row, ends `after row pending window end`); `docs/rewrite-si-loop-readiness-audit.md:29` (`comparison pending window end; close-out required before SI re-enable`) | both targets present at the same lines as at `0c97ac1` | PASS target; refresh NOT RUN |
| 5 backup + remove + restart | `install -m 600 copilot.env ~/.cache/ops-expansion-closeout-20261231/env.pre-closeout.bak`; Python in-place removal of only the `AGENTS_EXPANSION_PROFILE=` line (command in sec 3, sec 7.2); `./agentsctl restart request --reason 'expansion window closed; baseline caps restored' --by ops` | dry-run sha proof PASS (sec 3); `restart request` options `--reason`/`--by` exist (`cli.py:11024-11025`, was `:11019-11020` at `b0bb1f4`; `restart --help` at 16:47Z); NOT RUN (read-only rehearsal; no restart queued) | PASS precondition; NOT RUN |
| 6 report to main | `next_actions` type `report`, subject `Track 3 phase 6 expansion week comparison recorded`, body carries the step 2 numbers and PR URL | NOT RUN until close-out | PASS precondition |
| 7 post-restart on-week gate | `./agentsctl track4 onweek --json` (run after the step 5 restart completes) | validated by 217 passing tests at `b0bb1f4` and temp-home simulation (sec 4): at/after `2026-12-31T03:30:00Z` with the post-closeout env and the after row recorded -> `env.sha_mode=post_closeout`, `env.expected_mode=post_closeout`, `env.sha256_ok=true`, `expected_sha256=e998e9b1...`, five flags `on` at unchanged live starts, `expansion.status=verified`, drift without `expansion_profile_still_set`/`copilot_env_sha_mismatch` | PASS (read-only); NOT RUN against live (env still has the line today) |

Scheduled-run gotchas validated:

- `./agentsctl track4 onweek --json` exits **1** at 2026-12-31T03:30Z even
  when every close-out field is PASS: `cmd_track4` (`cli.py:9978-10002`, was `:9783-9806` at `b0bb1f4`) returns
  `0 if report["ok"] else 1`, and `ok` requires `eligible`, which requires
  `clock_eligible` (false until 2027-01-01T13:04:05Z panel 13:04:03Z). Judge
  step 7 on the JSON fields, not the exit code.
- `track4_onweek._check_expansion` (`track4_onweek.py:1097-1283`, was
  `:1089-1275` at `9e28a05`, `:599-691` at `b0bb1f4`) reports
  `status=verified` only when `now >= EXPANSION_VERIFY_AT`
  (`track4_onweek.py:359`, `2026-12-31T03:30:00Z`), the literal
  `**After row: pending**` is gone (`track4_onweek.py:360`), a non-pending,
  non-negated `After row` sentence carrying a digit plus both `baseline` and
  `expansion` tokens is recorded (`track4_onweek.py:1056-1094`), and both
  audits carry a close-out refresh marker (`track4_onweek.py:1071-1094`);
  otherwise it adds
  `expansion_after_row_pending`, `expansion_after_row_missing`,
  `expansion_audit_refresh_missing:<doc>`,
  `expansion_audit_stale:<doc>:<date|missing>`,
  `expansion_audit_future:<doc>:<date>` and/or `expansion_closeout_missing`
  drift. Step 3's PR must be merged into the live checkout before step 7 runs.
- `track4_onweek._check_env` (`track4_onweek.py:520-572`) derives `sha_mode`
  from the expansion line and `expected_mode` from `now`; at/after 03:30Z a
  still-present profile line adds both `expansion_profile_still_set` and
  `copilot_env_sha_mismatch`, while a removed line with any other edit adds
  only `copilot_env_sha_mismatch`.

## 3. Env edit dry-run and sha proof

Performed on a temp copy only (`/tmp/track4-rehearse.Bj1eXp`); live
`copilot.env` untouched.

```text
cp /home/user/projects/agents/copilot.env /tmp/track4-rehearse.Bj1eXp/copilot.env.orig
grep -v '^AGENTS_EXPANSION_PROFILE=' .../copilot.env.orig > .../copilot.env.post
```

| Check | Result |
|---|---|
| original sha256 | `044b4d585d7962fbe473d44d1c95784963ea7e97fea09f639427780843f2acaf` |
| post-edit sha256 | `e998e9b12ace63d682db337fd75973328c816e431831d893ac2c0774d6fb7f3f` = `track4_onweek.POST_CLOSEOUT_ENV_SHA256` (`track4_onweek.py:117`, was `:116` at `9e28a05`, `:81` at `b0bb1f4`) |
| diff | only line 43 `-AGENTS_EXPANSION_PROFILE=track3-expansion-2026-12` removed; no other line changed |
| five v2 flags | `:37 AGENTS_GUARD_ENGINE_V2=on`, `:38 AGENTS_PROMPT_BUILDER_V2=on`, `:39 AGENTS_RUNNER_STAGES_V2=on`, `:40 AGENTS_PANEL_STATIC_V2=on`, `:41 AGENTS_METRICS_V2=on` unchanged |
| mode | original and post file 0600 (`-rw-------`) |

Exact step 5 removal command (agent-safe: `deny_copilot_env_write` blocks
shell redirects and `sed -i`/`cp`/`mv` destinations on `copilot.env`
(`guard_rules.py:2072-2084` `_rule_copilot_env_write` -> `:1588` `_copilot_env_write`; legacy `guard_legacy.py:1278`; adapter loader `guard-tool.py:188-274` `_load_rules`; `docs/behaviour-contract.md:241-243`); an inline
Python rewrite is the documented tripwire-exempt form and is how the
2026-12-24 window line was appended):

```bash
install -m 600 copilot.env ~/.cache/ops-expansion-closeout-20261231/env.pre-closeout.bak
python3 - <<'PY'
from pathlib import Path
p = Path('/home/user/projects/agents/copilot.env')
text = p.read_text()
removed = 'AGENTS_EXPANSION_PROFILE=track3-expansion-2026-12\n'
assert removed in text and text.count(removed) == 1
new = text.replace(removed, '', 1)
assert new.count('AGENTS_EXPANSION_PROFILE=') == 0
tmp = p.with_name('.copilot.env.closeout.tmp')
tmp.write_text(new)
tmp.chmod(p.stat().st_mode & 0o777)
tmp.replace(p)
PY
sha256sum copilot.env   # expect e998e9b12ace63d682db337fd75973328c816e431831d893ac2c0774d6fb7f3f
ls -l copilot.env       # expect -rw------- (600)
grep -nE '^AGENTS_(GUARD_ENGINE_V2|PROMPT_BUILDER_V2|RUNNER_STAGES_V2|PANEL_STATIC_V2|METRICS_V2)=' copilot.env
./agentsctl restart request --reason 'expansion window closed; baseline caps restored' --by ops
```

Backup path: new 0600 **`~/.cache/ops-expansion-closeout-20261231/env.pre-closeout.bak`**
(sha256 `044b4d58...`, 43 lines). The existing
`~/.cache/ops-expansion-window-20261224/env.bak` is the **pre-window** backup
(sha256 `19c6e77d...`, 39 lines, flags `:37-39=shadow`, no panel/metrics
lines) — keep it as history, never restore from it at close-out (see sec 6.1).

## 4. Post-closeout gate dry-run (read-only)

| Check | Command / method | Result (UTC) | Status |
|---|---|---|---|
| unit tests | `TMPDIR=/tmp python3 -m unittest system.tests.test_track4_onweek system.tests.test_deviation` | Ran 217 tests in 1.440s, OK at `b0bb1f4` (213 at pre-FF `bdd38f5`) at 17:00Z | PASS |
| track4 tests alone | `TMPDIR=/tmp python3 -m unittest system.tests.test_track4_onweek -v` | Ran 30 tests in 0.616s, OK at 16:47Z | PASS |
| code inspection | `system/agentsctl/track4_onweek.py:359-360,520-572,1097-1283,2385-2458` (was `:358-359,519-571,1089-1275,2279-2352` at `9e28a05`, `:166-167,247-309,599-691,694-747` at `b0bb1f4`) | time-bound `_env_expected_mode`, `_check_env` sha/drift markers, `_check_expansion` verified-vs-missing logic, `verify()` report fields as in sec 2 step 7 | PASS |
| temp-home simulation | copy live `copilot.env` minus line 43, `schedules.json`, `behaviour-contract.md` with `**After row: pending**` replaced, shadow logs, window json, `supervisor.log` to `/tmp/track4-postclose-ltejfquv`; run `track4_onweek.verify(home, now=...)` at `2026-12-31T03:29:59Z`, `03:30:00Z`, `2027-01-01T13:15:00Z` | pre-verify: `expected_mode=expansion`, drift `copilot_env_sha_mismatch` + `expansion_profile_missing_before_closeout`, status `awaiting_verify`; **at/after 03:30:00Z: `env.sha_mode=post_closeout`, `env.expected_mode=post_closeout`, `sha256_ok=true`, five flags `on` at 2026-12-25T13:04:05Z (panel 13:04:03Z), `expansion.status=verified`, `satisfied=true`, `after_row_pending=false`, `window_ok=true`, `schedule_ok=true`, drift without `expansion_profile_still_set`/`copilot_env_sha_mismatch`/`expansion_closeout_missing`** at 16:48Z | PASS; remaining drift `canary_coverage_low/stale_end:*` is the expected artifact of running 2026-12-27 logs against a 2026-12-31 clock, not a code defect |

## 5. Dated dry-run numbers (partial window)

Recorded 2026-12-27T16:46Z; **partial window — not final until
2026-12-31T03:15:00Z** (last expansion row at 16:43:43Z):

| Side | runs | completed | failed | completion rate | failures/run | usd | merges | cost/merge |
|---|---|---|---|---|---|---|---|---|
| baseline (in window) | 3 | 2 | 1 | 0.6667 | 0.3333 | 1.3825 | 0 | null |
| `track3-expansion-2026-12` | 899 | 807 | 92 | 0.8977 | 0.1023 | 59.4602 | 36 | 1.6517 |

Do not paste these as the after row; the scheduled run must re-run step 2 at
2026-12-31T03:30Z and record those values.

## 6. Exact doc edit anchors at `b0bb1f4` and stale-reference/blocker list

### 6.1 Numbered blockers and stale references

1. **Backup semantics (risk).** `~/.cache/ops-expansion-window-20261224/env.bak`
   is the pre-window backup (`19c6e77d...`, flags `:37-39=shadow`, 39 lines).
   Step 5 must take a fresh 0600 backup of the current 43-line env before
   editing; restoring the old backup would drop `AGENTS_PANEL_STATIC_V2`/`AGENTS_METRICS_V2`
   and reset the seven-day clock.
2. **Live canary drift at close-out (settled 2026-12-30).** At 16:51Z on
   2026-12-27 the gate reported `drift=[canary_coverage_low:metrics_v2,
   canary_gap:metrics_v2]` (rows 197 < 203; unwaived gaps
   `15:15:25Z->15:51:51Z` 2186s and `16:00:23Z->16:45:28Z` 2705s). The gap
   drift cleared; at 2026-12-30T05:04Z drift is exactly
   `canary_coverage_low:metrics_v2` with 436 post-flip rows (12 missed of the
   12 allowed slots, all before 2026-12-29T22:09Z; no new miss since;
   `projected_rows_at_window_end=659.99`, `rows_slack=-0.01`). At
   2026-12-31T03:30Z the scaled threshold still yields
   `canary_coverage_low:metrics_v2` (~525 rows vs `min_rows` 528,
   `rows_slack` ~-0.73). Ruling (in the schedule body and sec 7.3): that
   single expected token is non-blocking for the step 7 PASS fields when
   `rows_slack > -1.0`, all metrics rows are `flag=on`/`matched=true`/
   `errors=0`, `gap_ok`/`first_ok`/`last_ok` are true, `panel_static_v2` is
   green, and no other drift token exists; any other drift or
   `rows_slack <= -1.0` (a new missed slot) still finishes `needs_input`.
   Close-out only: the 2027-01-01T13:15Z gate still requires 660 rows
   (`rows_slack >= 0`) and `drift=[]`.
3. **Stale line references in docs (non-blocking; update when touching them).**
   At `b0bb1f4`: `docs/rewrite-parity-audit-readiness.md:110,111,399,436,686,1083,1170,1183`
   cite `track4_onweek.py:73-77,208-286`, `:73-74,173-180`, `:360-407`; the
   current ranges are constants `:80-88`, `_env_expected_mode` `:247`,
   `_check_env` `:255-300`, `_check_expansion` `:599-691`, `verify` `:694-747`.
   `docs/rewrite-retirement-audit.md:360` cites `track4_onweek.py:55-78`
   (currently `:61-88`). Also `docs/rewrite-parity-audit-readiness.md:110`
   snapshot says "379 expansion rows in window" (now 899) and `:111` says
   `drift=[]` (now canary drift above); these are dated snapshots.
4. **Line drift since the task snapshot.** The task named
   `docs/behaviour-contract.md:965`; that is correct at `0c97ac1`, but at
   current `b0bb1f4` the anchor is `:969`. Parity Step 6 moved `985 -> 1060`,
   sec 3.6 `371 -> 376`, risk 8 `1106 -> 1181`. Retirement audit `:52` and
   SI-loop `:29` did not move.
5. **Track4 exit code.** Step 7 exits 1 before 2027-01-01T13:04:05Z by design
   (`cmd_track4` `cli.py:9788-9811`, was `:9783-9806` at `b0bb1f4`); the scheduled run must record the PASS
   fields from the JSON, not treat exit 1 as failure.
6. **`**After row: pending**` literal.** Step 3 must remove that exact string
   from `docs/behaviour-contract.md` (it is the substring `track4_onweek`
   searches at `:167,659`); rewording around it without dropping the literal
   leaves `expansion.status=missing` + `expansion_closeout_missing`.
7. **Agent env-write guard.** `deny_copilot_env_write` rejects shell redirects
   and `sed -i`/`cp`/`mv` into `copilot.env`; use the Python in-place rewrite
   in sec 3 (and `install` to a `.bak` destination, which is allowed).

### 6.2 Doc edit anchors to replace at close-out

- `docs/behaviour-contract.md:960-970` (literal `**After row: pending**` at
  `:969`): replace the pending sentence with the live after row (sec 2 step 3).
- `docs/rewrite-retirement-audit.md:52` (`after row pending window end`);
  close-out sentences at `:41`, `:111`, `:123-137` (time-bound strict mode),
  `:205-206` (precondition reported by the gate), `:251-271` (hash proof).
- `docs/rewrite-si-loop-readiness-audit.md:29`, `:48-50`, `:66-68`, `:87-88`.
- `docs/rewrite-parity-audit-readiness.md:110-111`, `:376-412` (sec 3.6),
  `:1060-1085` (Step 6, including PASS line `no longer **After row: pending**`),
  `:1170-1194` (named risks 7-8).

## 7. Commands used (reproducible)

### 7.1 Step 1 row count

```python
import json, collections
since = '2026-12-24T03:15:00Z'; until = '2026-12-31T03:15:00Z'
all_c = collections.Counter(); win_c = collections.Counter()
for line in open('/home/user/projects/agents/runtime/usage/shadow/expansion_profile.jsonl'):
    line = line.strip()
    if not line: continue
    r = json.loads(line)
    p = r.get('profile') or r.get('expansion_profile') or 'missing'
    all_c[p] += 1
    if since <= r.get('ts', '') <= until:
        win_c[p] += 1
print(dict(all_c), dict(win_c))
```

### 7.2 Step 5 edit, backup and restart

Use the exact block in sec 3; verify `sha256sum` is `e998e9b1...`, mode 600,
five flags `:37-41=on`, then queue
`./agentsctl restart request --reason 'expansion window closed; baseline caps restored' --by ops`.
Confirm the restart with `./agentsctl restart pending` (exit 1 = none queued,
exit 0 = queued) and `runtime/process.json` / supervisor log start, and record
the live starts are unchanged (they are constants in
`track4_onweek.py:93-101`, so "unchanged" means the flags stayed `on` across
the restart).

Gate-day timing guard (2026-12-30; metrics_v2 zero slack): confirm
`runtime/process.json` and `runtime/web.json` builds carry #1796 (`b4a74b2`),
#1797 (`aa964a4`) and #1844 (`bd9eb5c`) via `git merge-base --is-ancestor`
(the live build is `b7bf997`, supervisor started 2026-12-30T04:59:37Z; if
not, stop with `needs_input`). Before editing `copilot.env`, confirm the
03:30:2xZ `metrics_v2` and 03:31:2xZ `panel_static_v2` rows have landed
(`tail -n 2 runtime/usage/shadow/metrics_v2.jsonl
runtime/usage/shadow/panel_static_v2.jsonl`). Queue the restart only after
both rows landed and by 03:40Z (<=120s grace + ~10s restart finishes well
before the 03:45:19Z/03:46:24Z slots); if not ready by 03:42Z, wait for the
03:45:2xZ/03:46:2xZ rows and queue in 03:47-03:56Z. Do not queue a restart,
run `./agentsctl update`, or merge during 03:29:30-03:31:40Z or
03:44:30-03:46:40Z. If the step 3-4 docs PR merges at/after 03:30Z, update
the checkout only just after a canary row lands (after the 03:46:2xZ row or
04:01:2xZ/04:16:2xZ) rather than letting the ~04:00Z hourly timer restart
overlap the 04:00:19Z/04:01:24Z slots.

### 7.3 Step 7 gate

```bash
./agentsctl track4 onweek --json
```

Require (2026-12-31T03:30Z run): `env.sha_mode=post_closeout`,
`env.expected_mode=post_closeout`, `env.sha256_ok=true`,
`env.expected_sha256=e998e9b12ace63d682db337fd75973328c816e431831d893ac2c0774d6fb7f3f`,
all five `env.flags[*].mode=on` with `live_start` 2026-12-25T13:04:05Z
(`AGENTS_PANEL_STATIC_V2` 13:04:03Z), `expansion.status=verified`,
`expansion.after_row_pending=false`, `expansion.after_row_recorded=true`,
`expansion.after_row_ok=true`, `expansion.window_ok=true`,
`expansion.schedule_ok=true`, `expansion.audits_refreshed=true`,
`expansion.closeout_evidence_ok=true`, `expansion.audits` entries for both
`docs/rewrite-retirement-audit.md` and
`docs/rewrite-si-loop-readiness-audit.md` with `present=true`, `ok=true` and
`refresh_date` at/after close-out, drift free of
`expansion_profile_still_set`, `copilot_env_sha_mismatch`,
`expansion_closeout_missing`, `expansion_after_row_pending`,
`expansion_after_row_missing`, `expansion_audit_refresh_missing:*`,
`expansion_audit_stale:*` and `expansion_audit_future:*`, and canary rows
`flag=on` `matched=true` `errors=0` with no >30m unwaived gap. After the
restart, wait for and verify the next `metrics_v2` row (e.g. the 03:45:2xZ
row) and `panel_static_v2` row (e.g. the 03:46:2xZ row) are `flag=on`
`matched=true` `errors=0` with no unwaived >30m gap, and include their `ts`
plus metrics_v2 `coverage.rows`/`min_rows`/`rows_slack` in the report to main.

Expected close-out drift (2026-12-30 ruling): at 03:30Z the scaled
`min_rows` is 528 while metrics_v2 has ~525 rows, so
`drift=['canary_coverage_low:metrics_v2']` is expected (zero slack: 12
pre-existing missed slots before 2026-12-29T22:09Z; shared fact
`track4.metrics-v2-zero-slack-2026-12-29`). Treat that exact single token as
non-blocking for the PASS fields when
`canaries.metrics_v2.coverage.rows_slack > -1.0` (>=525 rows at 03:30Z; one
new miss makes it <= -1.73), `gap_ok`/`first_ok`/`last_ok` are true,
`errors=0`/`differences=0`/all rows `flag=on`/`matched=true`,
`panel_static_v2` is `rows_ok=true`, and `drift` contains no other token.
This does not weaken the 2027-01-01T13:15Z gate (660 rows, `drift=[]`).

Close-out marker formats the step 3-4 edits must write (checked at/after
`EXPANSION_VERIFY_AT`, before which G3 stays pending with no close-out drift):

- **After row** (`docs/behaviour-contract.md` sec 14): delete the exact literal
  `**After row: pending**`; keep a non-pending, non-negated `After row`
  line/sentence that contains a digit and both `baseline` and `expansion`
  tokens, e.g. the minimum shape
  `After row: baseline 0/0 vs expansion 0/0 recorded.` (the live row carries
  the window since/until, baseline vs expansion runs, completion rate,
  failures per run, cost per merge with completed/failed/usd/merges). A
  sentence containing the word `pending` does not count, and neither does a
  negated sentence saying the after row is not recorded / not yet recorded /
  unrecorded / missing / absent / awaiting / unavailable (guard regex
  `_EXPANSION_AFTER_ROW_NEGATED_RE`, same family as the week-on negation
  guard; e.g. `After row: unrecorded; baseline 0/0 vs expansion 0/0.` fails
  closed with `expansion_after_row_missing`). Modal, prospective, conditional,
  uncertain or planned wording (may / might / would / could / should / will /
  if / only if / whether / unknown / unless / tentative / planned /
  prospective / future / conditional / expected / upcoming / ...) and
  interrogative segments ending in `?` also fail closed
  (`_EXPANSION_AFTER_ROW_UNCERTAIN_RE`; e.g. `After row may show baseline 10
  vs expansion 20.`, `After row baseline 10 vs expansion 20 only if the audit
  passes.` or `After row baseline 10 vs expansion 20?`).
- **Audit refresh markers** (`docs/rewrite-retirement-audit.md` and
  `docs/rewrite-si-loop-readiness-audit.md`): add or update a line matching
  `Refreshed <ISO>`, `Updated <ISO>` or `Refresh date <ISO>` (case-insensitive)
  with a timestamp at/after `2026-12-31T03:30:00Z` such as
  `Refreshed 2026-12-31T03:30:00Z`, or a date-only `2026-12-31` (date-only
  markers compare by day against 2026-12-31; timestamp markers compare against
  `EXPANSION_VERIFY_AT`). Negated or prospective wording
  (not/never/pending/expected/planned/will be/awaiting/yet to be/next) does
  not count as a refresh marker (`_audit_refresh_marker_positive`,
  `track4_onweek.py:1489-1503`; `_latest_audit_refresh_date` `:1506-1522`),
  so e.g. `not been refreshed 2027-01-15` or `will be refreshed on
  2027-01-02` fails closed as stale/missing. A marker dated later than the
  gate run's `now` adds
  `expansion_audit_future:<doc>:<date>`; no marker adds
  `expansion_audit_stale:<doc>:missing`; an absent/unreadable doc adds
  `expansion_audit_refresh_missing:<doc>`. Step 7's JSON (`system/agentsctl/track4_onweek.py:1097-1283`)
  exposes `expansion.after_row_recorded`, `expansion.after_row_ok`,
  `expansion.audits.<doc>.{path,present,refresh_date,ok}`,
  `expansion.audits_refreshed` and `expansion.closeout_evidence_ok` for this check.

## Limits and follow-ups

- Read-only rehearsal: no live env edit, restart, doc row edit or gate run
  was performed; only this rehearsal page was committed.
- Re-run step 2 at 2026-12-31T03:30Z for final numbers; the values in sec 5
  are a dated 2026-12-27T16:46Z partial-window snapshot.
- Live `metrics_v2` coverage drift at the 2026-12-31T03:30Z close-out is the
  expected zero-slack `canary_coverage_low:metrics_v2` sawtooth and is
  non-blocking under the sec 7.3 conditions (settled 2026-12-30); any new
  missed slot (`rows_slack <= -1.0`), gap, error, unmatched row, other drift
  token or failed close-out check still finishes `needs_input`.
