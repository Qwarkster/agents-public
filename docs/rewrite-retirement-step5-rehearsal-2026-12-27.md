# Step 5 post-retirement env dry-run rehearsal (Track 4 pre-retirement)

Owner: `ops`, 2026-12-27 (validation run 2026-12-28T01:00-01:20Z UTC).
Docs-only report: no `system/agentsctl/track4_onweek.py`,
`system/tests/test_track4_onweek.py`, `system/config/schedules.json`,
`copilot.env`, `AGENTS_*_V2` flag, `system/config/org.json`, `rewrite.freeze`,
SI row, `KNOWN_STALL_GAPS`, `2027-01-01` gate or static asset is changed on
`main`. Task: `msg_1798404666589ee9d92`; branch
`agent/ops/msg-1798404666589ee9d92`; plan `docs/rewrite-retirement-pr-plan.md`
Step 5 (lines 217-234), findings F5/F6/F12 (lines 279-360); retirement change
plan `docs/rewrite-retirement-audit.md` sec 6.2-6.4 (lines 315-400); contract
`docs/behaviour-contract.md` sec 6 Schedules (`:446-566`) and sec 13 Panel UI
(`:815-890`). Pattern followed: Step 2 rehearsal
`docs/rewrite-retirement-step2-rehearsal-2026-12-27.md` (PR #1734), Step 3
rehearsal `docs/rewrite-retirement-step3-rehearsal-2026-12-27.md` (PR #1736)
and Step 4 rehearsal `docs/rewrite-retirement-step4-rehearsal-2026-12-27.md`
(PR #1738).

Anchor refresh (docs-only slice `msg_17984921534113569f4`, 2026-12-28):
`scheduler.py` anchors re-derived at `origin/main` `aa964a4` (post-#1797;
`b4a74b2`/`febba30b` labels kept); no code, flag, config, `rewrite.freeze`,
SI row or gate changed.

Anchor refresh 2027-01-01 at `origin/main` `509f6ac` (docs-only; task `msg_1798815569406585ceb`): `STEP5-ANCHORS` block re-derived by symbol at `509f6ac` (`track4_onweek.py:99,:121-122,:361-362,:1373-1408,:1472,:3404,:3424,:3490,:3618-3620`; `test_track4_onweek.py:43-51,:1368-1510,:5798,:6204,:6273` — `test_waiver_accounting_has_sixteen_exact_pairs` renamed from `thirteen`; `schedules.json:177-198`; `docs/behaviour-contract.md:560,569-570,954-955,1054-1055`); `febba30b`/prior-HEAD labels kept; no code, flag, config, `rewrite.freeze`, SI row or gate changed.

## 1. Method and validation base

- Validation base is `origin/main`
  `febba30b855afe352cb821c477af15ada4846410` (#1738, fetched 2026-12-28T01:02Z).
  The worktree branch fast-forwarded from `9678202` to `origin/main`; during
  the run `origin/main` advanced to `1587510` (#1741, org/agent docs only).
  `git diff febba30b..1587510` is empty for `track4_onweek.py`,
  `test_track4_onweek.py`, `schedules.json` and `behaviour-contract.md`, and
  the line counts are identical (946 / 1229 / 279), so every anchor holds at
  both commits. Step 5 files are also identical at `9678202` (no rebase
  needed for the edits).
- Throwaway trees (same workaround as Step 2/3/4 because `git worktree add`
  is blocked by the read-only `.git` sandbox): `runtime/tmp/step5-baseline`
  and `runtime/tmp/step5-dryrun`, both extracted with
  `git archive origin/main | tar -x`, plus `runtime/tmp/step5-dryrun-f12a`
  for the pending-F12 Option A variant. All edits were applied and tested in
  the throwaway trees only and discarded after the runs (sec 4).
- Post-retirement `copilot.env` sha256 recomputed read-only on
  `/home/user/projects/agents/copilot.env` (43 lines, 1945 bytes, sha256
  `044b4d585d7962fbe473d44d1c95784963ea7e97fea09f639427780843f2acaf`):
  - post-closeout (drop line 43, `AGENTS_EXPANSION_PROFILE`): 42 lines,
    1895 bytes, `e998e9b12ace63d682db337fd75973328c816e431831d893ac2c0774d6fb7f3f`
    (`track4_onweek.POST_CLOSEOUT_ENV_SHA256` before retirement);
  - post-retirement (also drop lines 37-41, the five v2 flags): 37 lines,
    1767 bytes, **`ddd7eb80d06a6f1dd8f104a25248dff1251b07553446053ef8b5977ba33b385c`**
    (matches Step 3 rehearsal `msg_1798401938727257eea`).
  If `main` also removed the `:35` header comment the sha would be
  `42e05c7c8e8e1c0ad33dc019ca023e6952cdcd240b86d9c0df7651615ce319ff`; Step 3
  recommends removing only the five flag lines. `copilot.env` was not edited.
- F12 policy status: PR #1731 (`agent/ops/msg-1798396526553cc98fa`, docs-only
  proposal) is **OPEN** at 2026-12-28T01:08Z and recommends Option A
  (propagate exceptions; retire `shadow.record_router_fallback`,
  `test_router_fallback.py` and the `router_fallback` stage). It is not
  confirmed or merged, so every fallback edit below is **pending F12** and not
  re-decided here.

## 2. Re-verified anchors and corrections

`system/agentsctl/track4_onweek.py` (1085 lines at `b4a74b2`, was 946 at
`febba30b` / `1587510`; re-anchored at `origin/main` `b4a74b2` after
#1794/#1796 in docs-only slice `msg_1798489339144e7025b`, with the
`febba30b` line numbers kept where they changed):

- Plan Step 5 / F5 block: block `:64-93`, `FLAG_SPECS` `:64-70`, `V2_FLAGS`
  `:71`, `LIVE_START_BY_STAGE` `:72`, `EXPECTED_ENV_SHA256` `:86`,
  `POST_CLOSEOUT_ENV_SHA256` `:87`, `POST_RETIREMENT_ENV_SHA256` `:88`,
  `EXPECTED_ENV_SHA256_BY_MODE` `:89-93` (was `:58-85`, `:61-67`, `:68`,
  `:69`, `:80`, `:81`, `:82-85` at `febba30`). All match the plan; F5's `+7`
  shift is confirmed (old `:55-78`).
- Task body stale anchors:
  - `_check_router_fallback` is `:648-680` (def `:648`, closing `}` `:680`;
    blank `:681-682`; next def `_check_supervisor_log` `:683`; was `:511-543`
    with blanks `:544-545` and next def `:546` at `febba30`), not `:500-525`.
    Step 3 F-S4's `:511-545` includes the two blank lines (`:648-682` now).
  - The fallback render output is `:926-931` (line `:928`; was `:788-793` line
    `:790`), not `:779`; the fallback message-body block is `:988-992` (line
    `:990`; was `:849-853` line `:851`). Call in `verify` is `:871`; report
    field `"fallback"` `:890`; docstring bullet `:29-31`; `STEP5_WINDOW_START`
    `:237`; `ROUTER_FALLBACK_RELPATH` `:238` (was `:734`, `:753`, `:26-28`,
    `:165`, `:166` at `febba30`).
- `EXPECTED_ENV_SHA256_BY_MODE` (`:89-93`, was `:82-85`) is **dead code**: no
  reader anywhere in `system/`, `docs/` or tests. The report's
  `expected_sha256_by_mode` comes from `_env_sha256_by_mode()` (`:253-259`,
  was `:181-186`), which rebuilds the mapping from the three sha constants.
- `_check_env` `:366-418` (was `:266-320`); the flag loop is `:388-406` (was
  `:291-308`) after `flags = {}` at `:387` (was `:290`); `flags_eligible` /
  `clock_eligible` are computed at `:875-876` (was `:738-739`).

`system/tests/test_track4_onweek.py` (1516 lines at `b4a74b2`, was 1229 at `febba30`):

- F6 confirmed: `test_shipped_schedules_and_loader` is `:954-1008` (was
  `:716-770` at `febba30`, not `:568-622`);
  `test_selfcheck_doc_drift_still_passes_with_new_schedules` `:1010`,
  scheduler dispatch `:1015`, health-check tests `:1071`, `:1094`.
- `test_env_sha_reconciles_with_expansion_closeout` `:724-752`;
  `test_time_bound_env_mode_regression` `:754-811`;
  `test_cli_exit_codes_and_keys_only_json` `:915-951`;
  `test_health_check_before_eligibility_is_clean_but_not_ok` `:267-283`;
  `test_eligibility_boundaries_per_flag_and_retirement_ok` `:285-306`;
  `test_flag_rollback_and_env_hash_mismatch_are_drift` `:308-328`
  (was `:588-616`, `:618-675`, `:677-713`, `:251-267`, `:269-290`, `:292-312`
  at `febba30`).
- Waiver range correction: `KnownStallGapWaiverTests` spans `:1126-1326`
  (five methods `:1127`, `:1178`, `:1212`, `:1247`, `:1282`); the plan/task
  `:1126-1282` stops at the start of the last method. `CanaryCoverageGateMarginTests`
  follows at `:1327-1513`, including
  `test_waiver_accounting_has_thirteen_exact_pairs` `:1391` and
  `test_2027_gate_has_two_row_margin` `:1441`. Full waiver/margin coverage is
  `:1126-1513` (was `:888-1088`, `:889`, `:940`, `:974`, `:1009`, `:1044`,
  `:1089-1226`, `:1153`, `:1203`, `:888-1226` at `febba30`).
- Fixture `ENV_LINES` `:36-43`, `POST_CLOSEOUT_ENV_LINES` `:44-46`;
  `_write_fallback` `:204-211`; fallback tests `:498-544`, `:546-562`,
  `:610-626`; `test_cli...` flag assertion `:931` (was `:203-210`,
  `:362-408`, `:410-426`, `:474-490`, `:693` at `febba30`).

`system/config/schedules.json` (279 lines, 24 rows):
`sched_track4_onweek_health` `:153-161` (`enabled: true` `:158`, note `:160`);
`sched_track4_retirement_verify` `:163-174` (`enabled: true` `:170`, guard
`:172`, note `:173`). Both match the task and audit 6.3.

The verification script below (same pattern as Step 3) reads the anchor block
at the end of this report:

```
python3 - <<'PY'
import pathlib, re, sys
root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".")
report = (root / "docs/rewrite-retirement-step5-rehearsal-2026-12-27.md").read_text()
block = report.rsplit("<!-- STEP5-ANCHORS-BEGIN -->", 1)[1].split("<!-- STEP5-ANCHORS-END -->", 1)[0]
items = re.findall(r"^  ([^:\n]+):(\d+): (.+)$", block, re.M)
bad = []
for rel, line, needle in items:
    lines = (root / rel).read_text(encoding="utf-8").splitlines()
    if int(line) > len(lines) or needle not in lines[int(line) - 1]:
        bad.append(f"{rel}:{line}")
print(f"anchor check: {len(items) - len(bad)}/{len(items)} OK")
sys.exit(1 if bad else 0)
PY
```

## 3. Ordered edit list (validated at `febba30b` / `1587510`, applied in the throwaway tree)

Order follows retirement-audit 6.4 step (5) after steps (3)-(4): code and its
tests change in the same retirement PR; the schedule row is disabled in the
same PR, after the `2027-01-01T13:15Z` gate PASS. The whole Step 5 change lands
only after the gate PASS and the two audits (plan preconditions).

### 1. `system/agentsctl/track4_onweek.py` lines 64-72 (was 58-69 at `febba30`)

Replace the `FLAG_SPECS`/`V2_FLAGS`/derived `LIVE_START_BY_STAGE` block with the
explicit historical stage starts (Step 3 step H: keep historical live starts
for the canary and static-shadow thresholds):

```python
# Historical observed live clock starts recorded in
# docs/rewrite-retirement-audit.md sec 3 and
# docs/rewrite-si-loop-readiness-audit.md sec 1. The five v2 flags were removed
# from copilot.env by the retirement PR after the 2027-01-01 gate; these starts
# stay as the canary and static-shadow thresholds only.
LIVE_START_BY_STAGE = {
    "guard_engine_v2": "2026-12-25T13:04:05Z",
    "prompt_builder_v2": "2026-12-25T13:04:05Z",
    "runner_stages_v2": "2026-12-25T13:04:05Z",
    "metrics_v2": "2026-12-25T13:04:05Z",
    "panel_static_v2": "2026-12-25T13:04:03Z",
}
```

`FLAG_SPECS` and `V2_FLAGS` are deleted. `V2_FLAGS` is referenced only by
`test_track4_onweek.py:1344` (edit 6g). `EARLIEST_RETIREMENT` `:95` stays as a
historical report field.

### 2. `system/agentsctl/track4_onweek.py` lines 73-93 (env sha block; was 70-85 at `febba30`)

Replace the comment and hash block with:

```python
# Time-bound env modes (EXPANSION_VERIFY_AT = 2026-12-31T03:30:00Z): before
# the close-out verify time copilot.env must be in expansion mode (the
# AGENTS_EXPANSION_PROFILE line present with its profile value and historical
# sha256 044b4d58...); at/after it copilot.env must be in post_closeout mode
# (that line absent/off), regardless of the after row. Before the retirement
# PR the post_closeout sha256 was e998e9b1...; after the five v2 flag lines are
# removed it is ddd7eb80... (post-retirement env; any other content is drift).
# Both hashes are on the 1.0.129 CLI-bin base (the 2026-12-26T02:46:54Z
# operator 1.0.120->1.0.129 edit superseded 33e053a5... / eee587d0...;
# reverting to that older bin base is drift).
EXPECTED_ENV_SHA256 = "044b4d585d7962fbe473d44d1c95784963ea7e97fea09f639427780843f2acaf"
POST_CLOSEOUT_ENV_SHA256 = "ddd7eb80d06a6f1dd8f104a25248dff1251b07553446053ef8b5977ba33b385c"
```

`EXPECTED_ENV_SHA256` stays the historical pre-closeout expansion hash
(`044b4d58...`); only the post-closeout/post-retirement hash changes from
`e998e9b1...` to `ddd7eb80...`. Delete the dead `EXPECTED_ENV_SHA256_BY_MODE`
`:89-93` (was `:82-85` at `febba30`; or, if kept for compatibility, it
follows the constants automatically; no reader exists today).

### 3. `system/agentsctl/track4_onweek.py` `_check_env` lines 387-406 (was 290-308 at `febba30`)

The five v2 flags are no longer in `copilot.env`, so remove the `FLAG_SPECS`
loop and the `flag_not_on:<NAME>` drift it appends; keep an empty flags map:

```python
    # The five v2 flags were removed from copilot.env by the retirement PR;
    # per-flag verification is retired and the report keeps an empty flags map.
    flags: dict[str, dict] = {}
```

The rest of `_check_env` (`:366-386`, `:407-418`; was `:266-289`,
`:309-320` at `febba30`) is unchanged. In `verify`,
`flags_eligible` / `clock_eligible` (`:875-876`; was `:738-739`) are `all(...)` over the empty
map and therefore `True`; `eligible` still requires `expansion["satisfied"]`
and no drift, so the pre-gate behavior (expansion pending -> not eligible) is
retained. The report/render keeps the `flags` key, `flags_eligible`,
`clock_eligible` and `earliest_retirement` fields for schema compatibility.

### 4. Pending F12 - `router_fallback` check and render/body lines

Do **not** apply until `msg_1798396526553cc98fa` / PR #1731 is confirmed; do
not re-decide it. If Option A is confirmed (recommended by the proposal), the
retirement PR deletes (same list as Step 3 sec 3.G; re-verified here at
`febba30b`):

- docstring bullet `:29-31` (keep the supervisor half `:32-34`; was `:26-28`
  and `:29-31` at `febba30`);
- `ROUTER_FALLBACK_RELPATH` `:238` (was `:166`);
- `_check_router_fallback` `:648-680` (with the blank lines `:681-682`; was
  `:511-543` and `:544-545`);
- call `:871`, report field `"fallback": fallback` `:890` (was `:734`, `:753`);
- render block `:926-931` (the `fallback = report["fallback"]` line and the
  three-line append; was `:788-793`);
- message-body block `:988-992` (the `fallback = report["fallback"]` line and
  the three-line append; was `:849-853`);
- optionally reword the `:234-236` comment to drop "router_fallback rows and"
  (was `:162-164`);
- `tests/test_track4_onweek.py`: delete `_write_fallback` `:204-211` and the
  three tests `:498-544`, `:546-562`, `:610-626` (was `:203-210`, `:362-408`,
  `:410-426`, `:474-490` at `febba30`; pending F12; drops the
  command count 229 -> 226, verified in the variant tree).

Keep `STEP5_WINDOW_START` `:237` and `_check_supervisor_log` `:683` (was
`:165` and `:546`) as the
single post-retirement exception signal. If F12 instead keeps the fallback
stage as a static-evidence assertion, skip this step and leave the fallback
check/tests unchanged; the dry-run validated both variants (sec 4).

### 5. `system/tests/test_track4_onweek.py` fixture and flag-dependent tests

The fixture and five tests above the plan's list assert the removed flags and
must change with the code. Exact edits applied in the throwaway tree:

- **6a - fixture `ENV_LINES` `:36-43`** (unchanged at `b4a74b2`): drop the five v2 flag lines, keep a
  non-flag line plus the expansion profile line so the time-bound mode tests
  still exercise expansion/post-closeout:

```python
ENV_LINES = (
    "AGENTS_ORG_ROOT=/home/user/projects/agents\n"
    "AGENTS_EXPANSION_PROFILE=track3-expansion-2026-12\n"
)
```

  `POST_CLOSEOUT_ENV_LINES` (`:44-46`) is unchanged (it still strips only the
  `AGENTS_EXPANSION_PROFILE` line).
- **6b - `test_health_check_before_eligibility_is_clean_but_not_ok` `:267-283`** (was `:251-267` at `febba30`):
  replace the two `assertFalse` eligibility assertions and the two per-flag
  `all(...)` assertions with `assertTrue(report["flags_eligible"])`,
  `assertTrue(report["clock_eligible"])`, `assertEqual(report["env"]["flags"], {})`.
  `ok` and `eligible` stay `False` at `2026-12-30T23:00:00Z` because the
  expansion window is still pending.
- **6c - `test_eligibility_boundaries_per_flag_and_retirement_ok` `:285-306`** (was `:269-290` at `febba30`):
  the per-flag clock boundaries no longer exist. Rewrite as
  `test_retirement_ok_with_retired_flags`: `_write_doc(pending=False)`,
  `_full_week()`, `_enter_post_closeout()`, verify at `2027-01-01T13:04:05Z`,
  assert `env["flags"] == {}`, `flags_eligible`/`clock_eligible`/`ok`/`eligible`
  true, `drift == []`, `expansion["status"] == "verified"`.
- **6d - `test_flag_rollback_and_env_hash_mismatch_are_drift` `:308-328`** (was `:292-312` at `febba30`):
  flags are retired; rewrite as `test_env_hash_mismatch_is_drift`: write
  `POST_CLOSEOUT_ENV_LINES + "AGENTS_GUARD_ENGINE_V2=shadow\n"` and assert
  `drift == ["copilot_env_sha_mismatch"]`, `sha256_ok`/`ok` false (a leftover
  flag line is still drift, via the sha, with no `flag_not_on` token).
- **6e - `test_env_sha_reconciles_with_expansion_closeout` `:724-752`** (was `:588-616` at `febba30`):
  keep the `still_set`, `_enter_post_closeout()` clean-path assertions
  unchanged; replace the final "any other edit" block's
  `AGENTS_METRICS_V2=on -> shadow` replace with
  `POST_CLOSEOUT_ENV_LINES + "AGENTS_METRICS_V2=on\n"` and assert
  `drift == ["copilot_env_sha_mismatch"]` (drop the `flag_not_on` assertion).
- **6f - `test_time_bound_env_mode_regression` `:754-811`** (was `:618-675` at `febba30`):
  the early pre-closeout, boundary `03:29:59Z`, profile-still-set and clean
  post-closeout assertions pass unchanged. Replace only the final
  "removal also flips a v2 flag off" block: write
  `POST_CLOSEOUT_ENV_LINES + "AGENTS_METRICS_V2=on\n"`, verify at
  `2027-01-01T13:15:00Z`, assert `copilot_env_sha_mismatch` in drift,
  `expansion_profile_still_set` not in drift, and `ok` false.
- **6g - `test_cli_exit_codes_and_keys_only_json` `:915-951`** (line `:931`; was `:677-713` line `:693` at `febba30`):
  replace `set(payload["env"]["flags"]), set(track4_onweek.V2_FLAGS)` with
  `payload["env"]["flags"], {}`. The exit-code assertions (1 before eligibility,
  0 after the after-row) are unchanged.
- **6h - `test_shipped_schedules_and_loader` `:954-1008`** (F6 anchor; was
  `:716-770` at `febba30`):
  with edit 7, line `:966` (was `:728`) becomes `self.assertFalse(health["enabled"])` and
  line `:1007` (was `:769`) expects `planned["sched_track4_onweek_health"]["state"] ==
  "disabled"` (`scheduler.plan` marks `enabled: false` rows `disabled`,
  `scheduler.py:1104-1109`; was `:953-958` at `b4a74b2`, `:938-943` at
  `febba30`). The retirement-row assertions (`:979`
  `enabled` true, cron/tz/guard/next_fire 2027 and 2028, loader, planned
  `scheduled`; was `:741`) stay unchanged. Audit 6.3's "note text does not affect this
  test" is true for the note only; `enabled: false` does require the two
  edits above.
- **6i - waiver tests `:1126-1282` (full `:1126-1513`; was `:888-1044` / `:888-1226` at `febba30`)**: **no edit needed**;
  they call `track4_onweek._canary_coverage` directly and pass in both variants
  (9 metrics + 4 panel = 13 exact pairs, margin tests). `KNOWN_STALL_GAPS` is
  untouched per scope.

### 6. Pending F12 in `test_track4_onweek.py`

See edit 4: delete `_write_fallback` `:204-211` and the fallback tests
`:498-544`, `:546-562`, `:610-626` (was `:203-210`, `:362-408`, `:410-426`,
`:474-490` at `febba30`) only if F12 Option A is confirmed.

### 7. `system/config/schedules.json` `sched_track4_onweek_health` `:153-161`

Apply only in the retirement PR, after the `2027-01-01T13:15Z`
`sched_track4_retirement_verify` tick has passed:

- set `"enabled": false` at `:158` (recurring 6h row stops firing so it does
  not report the intentional flag removal as `flag_not_on`/
  `copilot_env_sha_mismatch` drift);
- append to the note at `:160` a retirement record (exact sentence to use
  after the observed gate result; do not claim a result before the tick):

```
 Retirement (post-gate): sched_track4_retirement_verify fired the 2027-01-01T13:15Z gate and recorded the result in runtime/usage/track4_onweek/report.json; the retirement PR removed the five v2 flags from copilot.env (post-retirement sha256 ddd7eb80d06a6f1dd8f104a25248dff1251b07553446053ef8b5977ba33b385c), so this recurring row is set enabled: false to avoid reporting the intentional removal as flag_not_on/copilot_env_sha_mismatch drift; sched_track4_retirement_verify stays as the 2027-01-01 historical record.
```

- keep `sched_track4_retirement_verify` `:163-174` completely unchanged as the
  `2027-01-01` historical record.
- Alternative considered: retire (delete) the health row `:152-161` instead of
  `enabled: false`. It also requires deleting the health-row assertions and
  loader/plan lookups in `test_shipped_schedules_and_loader` (`:963-969`,
  `:999-1007`; was `:725-731`, `:761-769` at `febba30`); `sched_track4_onweek_health` is referenced only by that test
  and contract `docs/behaviour-contract.md:560,954,1054` (grep), so there is no
  other code/test dependency. Preferred: `enabled: false` (smaller diff, keeps
  the row's historical fields and loader coverage; reversible). The dry-run
  tree applied `enabled: false` plus a note wording edit; the note text is not
  asserted by any test.

### 8. Doc/contract traces the retirement PR must update (not in this slice)

- `docs/behaviour-contract.md` sec 6 `:519-542` describes the on-week gate
  verifying the five v2 flags `on`, the `044b4d58...`/`e998e9b1...` pair and
  the recurring 6h check; sec 13 `:877-882` repeats the on-week gate/panel
  retirement sentence; sec 14 `:971-979` repeats the 6h/retirement rows and
  per-flag eligibility tick. Update these in the retirement PR (Step 6 / F12
  sec 5) to: flags retired, post-retirement sha `ddd7eb80...`, recurring row
  `enabled: false` after the gate, retirement row historical.
- Other stale `044b4d58...`/`e998e9b1...` references (docs only, not Step 5
  runtime): `docs/rewrite-parity-audit-readiness.md`
  `:11,59,77,110-111,399-403,451,469,680-683,1100,1190-1191,1204-1205`;
  `docs/rewrite-retirement-audit.md` `:124-126,276-277,364,368`;
  `docs/rewrite-track4-expansion-closeout-rehearsal-2026-12-27.md`
  `:17,53,88,114,121,225,242`; `docs/rewrite-track4-onweek-corpus-refresh-2026-12-26.md`
  `:47`; `docs/rewrite-track4-parity-audit-rehearsal-2026-12-27.md` `:58,83`.
- `track4_onweek.py` module docstring `:1-44` (was `:1-35` at `febba30`; "After the 2026-12-25 switch
  all five v2 flags are on", `e998e9b1...`, "all five v2 flags stay on",
  fallback bullet pending F12) and the render/message headings "Per-flag
  eligibility", "flags eligible", "OK (retirement eligible)" become
  historical/stale; recommend updating them in the retirement PR (not needed
  for tests; the dry-run left the docstring unchanged except the pending-F12
  deletion variant).

## 4. Dry-run test results (exact commands and last lines)

All commands were run from each throwaway tree root with `TMPDIR=/tmp`. The
five v2 flags were unset via `env -i`; the live-env run sourced the
`AGENTS_*` lines of `/home/user/projects/agents/copilot.env` in a subshell
(confirmed `v2_flags_on=5`). No env file or flag was edited.

Flags-unset command:

```
env -i PATH=/usr/local/bin:/usr/bin:/bin HOME="$HOME" TMPDIR=/tmp \
  python3 -m unittest system.tests.test_track4_onweek \
  system.tests.test_scheduler_jobs system.tests.test_deviation
```

Live `copilot.env` command:

```
( set -a; . /home/user/projects/agents/copilot.env; set +a; \
  TMPDIR=/tmp python3 -m unittest system.tests.test_track4_onweek \
  system.tests.test_scheduler_jobs system.tests.test_deviation )
```

| Tree | Five v2 flags unset (last lines) | Live `copilot.env` (last lines) |
|---|---|---|
| `step5-baseline` (`febba30b`, unedited) | `Ran 229 tests in 1.893s` / `OK` | `Ran 229 tests in 1.919s` / `OK` |
| `step5-dryrun` (edits 1-3, 5, 7; fallback retained pending F12) | `Ran 229 tests in 1.880s` / `OK` | `Ran 229 tests in 1.899s` / `OK` |
| `step5-dryrun-f12a` (above + edits 4, 6: F12 Option A fallback deletion) | `Ran 226 tests in 1.808s` / `OK` | `Ran 226 tests in 1.847s` / `OK` |

The 229 -> 226 delta is exactly the three deleted fallback tests (edit 6);
no other test was deleted or skipped. The source diff between baseline and
dry-run is only `system/agentsctl/track4_onweek.py`,
`system/tests/test_track4_onweek.py` and `system/config/schedules.json`; the
throwaway trees were discarded after the runs.

## 5. Stale references, F6 corrections, blockers and hidden dependencies

1. **Task anchors corrected**: `_check_router_fallback` `:500-525` ->
   `:648-680` (next def `:683`; was `:511-543` / `:546` at `febba30`);
   fallback report line `:779` -> render `:926-931` (line `:928`), body
   `:988-992`; call `:871`; field `:890` (was `:788-793`/`:790`, `:849-853`,
   `:734`, `:753`).
2. **F6 confirmed/corrected**: `test_shipped_schedules_and_loader` `:954-1008`
   (was `:716-770`); F5 block `:64-93` / `FLAG_SPECS` `:64-70` / hashes
   `:86-88` (was `:58-85`, `:61-67`, `:80-81`). Waiver tests `:1126-1282` ->
   `KnownStallGapWaiverTests` `:1126-1326` plus
   `CanaryCoverageGateMarginTests` `:1327-1513` (full `:1126-1513`; was
   `:888-1044`, `:888-1088`, `:1089-1226`, `:888-1226` at `febba30`).
3. **Dead constant**: `EXPECTED_ENV_SHA256_BY_MODE` (`:89-93`, was `:82-85`)
   has no reader anywhere; delete it or keep it (it mirrors the constants).
4. **Two hash boundaries**: `EXPECTED_ENV_SHA256` (`044b4d58...`) stays the
   historical expansion-mode hash; `POST_CLOSEOUT_ENV_SHA256` moves
   `e998e9b1...` -> `ddd7eb80...` (post-retirement). The `2027-01-01T13:15Z`
   gate tick runs **before** the retirement PR and still expects
   `e998e9b1...` and the five flags `on`; landing the retirement edits before
   that tick would make the historical tick report drift.
5. **Test-dependency gap in the plan**: Step 5's test list names env-sha,
   time-bound, shipped schedules and waiver tests only, but the fixture and
   four other tests (`:267`, `:285`, `:308`, `:915/:931`; was `:251`, `:269`,
   `:292`, `:677/:693`) also assert flags,
   and `test_shipped_schedules_and_loader` (`:966`, `:1007`; was `:728`, `:769`) asserts the health
   row `enabled`/planned state, so `enabled: false` requires test edits
   (audit 6.3's "note text only" note does not cover the field change).
6. **F12 is pending, not landed**: PR #1731 is OPEN; all fallback edits
   (edit 4/6) are pending `msg_1798396526553cc98fa` and were validated both
   ways (keep: 229 OK; Option A delete: 226 OK). Do not apply before
   confirmation; do not re-decide F12 here.
7. **No other code/test dependency on the health row**: `sched_track4_onweek_health`
   is referenced only by `test_track4_onweek.py` and
   `docs/behaviour-contract.md:560,954,1054`; `sched_track4_retirement_verify`
   stays as the historical record. `selfcheck._check_doc_drift` and
   `test_scheduler_jobs`/`test_deviation` pass with `enabled: false`.
8. **Doc traces** in sec 3.8 (contract sec 6/13/14, audit/readiness/closeout
   docs, module docstring/render wording) remain for the retirement PR.
9. **No blocker to Step 5 readiness**: the retirement PR is gated only on the
   2027-01-01T13:15Z gate PASS, the two audits, and (for edit 4/6) the F12
   confirmation.

## 6. Verdict

**PASS for Step 5 readiness at `febba30b` (unchanged at `1587510`)**, with
two conditions: (a) apply the edits only after the 2027-01-01T13:15Z gate
PASS and the Step 3 `copilot.env:37-41` removal; (b) the `router_fallback`
edits (edit 4/6) remain pending the F12 decision in PR #1731 /
`msg_1798396526553cc98fa`. All anchors re-verified; the dry-run proposed edits
pass the acceptance command both with the five v2 flags unset and with the
live `copilot.env` env (`Ran 229 tests` / `OK`; F12 Option A variant `Ran 226
tests` / `OK`), and the baseline is `Ran 229 tests` / `OK`. Zero landed
code/config change: this report doc only; `schedules.json`, flags,
`copilot.env`, `org.json`, freeze, SI rows, `KNOWN_STALL_GAPS` and the gate
are untouched on `main`; the throwaway trees were discarded.

<!-- STEP5-ANCHORS-BEGIN -->
  system/agentsctl/track4_onweek.py:38: * Step 5 unexpected fallbacks: ``runtime/usage/shadow/router_fallback.jsonl``
  system/agentsctl/track4_onweek.py:40: markers ``router_fallback:<N>`` / ``router_fallback_undated``), and
  system/agentsctl/track4_onweek.py:99: FLAG_SPECS = (
  system/agentsctl/track4_onweek.py:100: ("AGENTS_GUARD_ENGINE_V2", "2026-12-25T13:04:05Z", "2027-01-01T13:04:05Z", "guard_engine_v2"),
  system/agentsctl/track4_onweek.py:105: )
  system/agentsctl/track4_onweek.py:106: V2_FLAGS = tuple(spec[0] for spec in FLAG_SPECS)
  system/agentsctl/track4_onweek.py:107: LIVE_START_BY_STAGE = {spec[3]: spec[1] for spec in FLAG_SPECS}
  system/agentsctl/track4_onweek.py:121: EXPECTED_ENV_SHA256 = "044b4d585d7962fbe473d44d1c95784963ea7e97fea09f639427780843f2acaf"
  system/agentsctl/track4_onweek.py:122: POST_CLOSEOUT_ENV_SHA256 = "e998e9b12ace63d682db337fd75973328c816e431831d893ac2c0774d6fb7f3f"
  system/agentsctl/track4_onweek.py:124: EXPECTED_ENV_SHA256_BY_MODE = {
  system/agentsctl/track4_onweek.py:128: }
  system/agentsctl/track4_onweek.py:361: STEP5_WINDOW_START = "2026-12-25T13:04:05Z"
  system/agentsctl/track4_onweek.py:362: ROUTER_FALLBACK_RELPATH = ("runtime", "usage", "shadow", "router_fallback.jsonl")
  system/agentsctl/track4_onweek.py:479: def _env_sha256_by_mode() -> dict[str, str]:
  system/agentsctl/track4_onweek.py:597: def _check_env(home: Path, now: datetime, drift: list[str]) -> dict:
  system/agentsctl/track4_onweek.py:618: flags: dict[str, dict] = {}
  system/agentsctl/track4_onweek.py:619: for name, live_start, earliest, stage in FLAG_SPECS:
  system/agentsctl/track4_onweek.py:1373: def _check_router_fallback(home: Path, drift: list[str]) -> dict:
  system/agentsctl/track4_onweek.py:1408: }
  system/agentsctl/track4_onweek.py:1472: def _check_supervisor_log(home: Path, now: datetime, drift: list[str]) -> dict:
  system/agentsctl/track4_onweek.py:3404: fallback = _check_router_fallback(home, drift)
  system/agentsctl/track4_onweek.py:3409: flags_eligible = all(item["eligible"] for item in env["flags"].values())
  system/agentsctl/track4_onweek.py:3410: clock_eligible = all(item["clock_eligible"] for item in env["flags"].values())
  system/agentsctl/track4_onweek.py:3424: "fallback": fallback,
  system/agentsctl/track4_onweek.py:3490: fallback = report["fallback"]
  system/agentsctl/track4_onweek.py:3492: f"  fallback router_fallback: present={fallback['present']} rows={fallback['rows']} "
  system/agentsctl/track4_onweek.py:3618: fallback = report["fallback"]
  system/agentsctl/track4_onweek.py:3620: f"Step 5 fallback signal: present={fallback['present']} rows={fallback['rows']} "
  system/tests/test_track4_onweek.py:43: ENV_LINES = (
  system/tests/test_track4_onweek.py:50: )
  system/tests/test_track4_onweek.py:51: POST_CLOSEOUT_ENV_LINES = ENV_LINES.replace(
  system/tests/test_track4_onweek.py:535: def _write_fallback(self, rows: list[dict]) -> None:
  system/tests/test_track4_onweek.py:605: def test_health_check_before_eligibility_is_clean_but_not_ok(self) -> None:
  system/tests/test_track4_onweek.py:623: def test_eligibility_boundaries_per_flag_and_retirement_ok(self) -> None:
  system/tests/test_track4_onweek.py:646: def test_flag_rollback_and_env_hash_mismatch_are_drift(self) -> None:
  system/tests/test_track4_onweek.py:836: def test_post_flip_router_fallback_row_is_drift_without_payload_text(self) -> None:
  system/tests/test_track4_onweek.py:885: def test_pre_flip_router_fallback_row_is_ignored(self) -> None:
  system/tests/test_track4_onweek.py:1023: def test_undated_router_fallback_row_is_drift(self) -> None:
  system/tests/test_track4_onweek.py:1137: def test_env_sha_reconciles_with_expansion_closeout(self) -> None:
  system/tests/test_track4_onweek.py:1167: def test_time_bound_env_mode_regression(self) -> None:
  system/tests/test_track4_onweek.py:1328: def test_cli_exit_codes_and_keys_only_json(self) -> None:
  system/tests/test_track4_onweek.py:1344: set(payload["env"]["flags"]), set(track4_onweek.V2_FLAGS)
  system/tests/test_track4_onweek.py:1368: def test_shipped_schedules_and_loader(self) -> None:
  system/tests/test_track4_onweek.py:1380: self.assertTrue(health["enabled"])
  system/tests/test_track4_onweek.py:1393: self.assertTrue(retirement["enabled"])
  system/tests/test_track4_onweek.py:1509: self.assertEqual(planned["sched_track4_onweek_health"]["state"], "scheduled")
  system/tests/test_track4_onweek.py:1510: self.assertEqual(planned["sched_track4_retirement_verify"]["state"], "scheduled")
  system/tests/test_track4_onweek.py:5798: class KnownStallGapWaiverTests(unittest.TestCase):
  system/tests/test_track4_onweek.py:5954: def test_2026_12_27_1515_and_1600_timeout_gaps_are_waived_but_new_gap_fails(self) -> None:
  system/tests/test_track4_onweek.py:6204: class CanaryCoverageGateMarginTests(unittest.TestCase):
  system/tests/test_track4_onweek.py:6273: def test_waiver_accounting_has_sixteen_exact_pairs(self) -> None:
  system/tests/test_track4_onweek.py:7685: if __name__ == "__main__":
  system/config/schedules.json:177: "id": "sched_track4_onweek_health",
  system/config/schedules.json:182: "enabled": true,
  system/config/schedules.json:184: "note": "Recurring zero-LLM on-week gate health check for the five Track 4 v2 router flags:
  system/config/schedules.json:187: "id": "sched_track4_retirement_verify",
  system/config/schedules.json:194: "enabled": true,
  system/config/schedules.json:196: "guard": "python3 -c
  system/config/schedules.json:197: "note": "One-shot retirement-gate tick at/after 2027-01-01T13:04:05Z
  system/config/schedules.json:198: },
  docs/behaviour-contract.md:560: `sched_track4_onweek_health` (`job: track4-onweek-verify`, `
  docs/behaviour-contract.md:569: 13:04:03Z), with the post-retirement 1.0.129-base `copilot.env` sha256
  docs/behaviour-contract.md:570: `ddd7eb80...`. It checks the post-flip `flag=on` canary rows in
  docs/behaviour-contract.md:954: static `on` live since 13:04:03Z) the on-week gate job
  docs/behaviour-contract.md:955: (`sched_track4_onweek_health` every 6h and the one-shot
  docs/behaviour-contract.md:1054: The zero-LLM on-week gate job (`sched_track4_onweek_health`
  docs/behaviour-contract.md:1055: `sched_track4_retirement_verify` at 2027-01-01T13:15Z, `trac
<!-- STEP5-ANCHORS-END -->
