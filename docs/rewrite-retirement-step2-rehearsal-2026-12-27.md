# Step 2 panel retirement dry-run rehearsal (Track 4 pre-retirement)

Owner: `ops`, 2026-12-27. Docs-only report: no Step 2 code change is landed in
this PR and `system/agentsctl/static/index.html` remains present on `main`.
Task: `msg_1798400306301b3b6e6`; branch
`agent/ops/msg-1798400306301b3b6e6`; plan
`docs/rewrite-retirement-pr-plan.md` Step 2 (lines 101-160), baseline sec 2
and findings F2/F4/F10/F11/F14.

Anchor refresh (docs-only slice `msg_17984921534113569f4`, 2026-12-28):
`scheduler.py` shadow import/dispatch anchors re-derived at `origin/main`
`aa964a4` (post-#1797; `cebb631` labels kept); no code, flag, config,
`rewrite.freeze`, SI row or gate changed.

Anchor refresh 2027-01-01 at `origin/main` `509f6ac` (docs-only; task `msg_1798815569406585ceb`): code/config/test path:line, line-count and named-symbol anchors re-derived from the `cebb631` validation base (e.g. `web.py:43`, `selfcheck.py:273-288`, `test_core.py:12517`, `test_web_answer.py:533`; scheduler shadow import/dispatch `scheduler.py:24,455-458`); `cebb631` labels kept; no code, flag, config, `rewrite.freeze`, SI row or gate changed.

## 1. Method and validation base

- Rehearsal base is current `origin/main` `cebb631` (#1733, 2026-12-27),
  newer than the plan's `bdd38f5` base by #1726, #1728, #1729, #1730, #1732
  and #1733. The first pass validated `d085f16` (#1732); after `origin/main`
  advanced to `cebb631` during the run, the throwaway copy was refreshed with
  #1733's `panel-queue.js`/`test_static_index.py` changes and every result
  below was re-run at `cebb631` (the d085f16 results were identical). The
  throwaway copy is a private local clone at `runtime/tmp/step2-dryrun` (a
  `git worktree add` is blocked by the read-only `.git` sandbox), edited and
  tested there, then discarded; no dry-run commit or branch was pushed.
- `system/agentsctl/static/index.html` is **21,201 lines** at `cebb631`
  (20,518 in plan Step 2; 21,208 at d085f16). All edits listed in section 3
  were applied, then all affected suites were run.
- The live env run means the `AGENTS_*` lines of
  `/home/user/projects/agents/copilot.env` were exported (`AGENTS_*_V2=on`,
  `AGENTS_EXPANSION_PROFILE=track3-expansion-2026-12`); the unset run used
  those five `AGENTS_*_V2` flags unset. No flag or env file was edited.

## 2. Current-main re-inventory

Primary inventory command (plan Step 2 verbatim pattern, extended regex):

```
grep -rn --include='*.py' --include='*.mjs' --include='*.js' --include='*.json' --include='*.md' --exclude-dir=__pycache__ -E 'static/index\.html|INDEX_HTML|index_html' system/agentsctl system/tests system/hooks | sort
```

That returns **49 hits** at `cebb631`:

```
system/agentsctl/email_html.py:35
system/agentsctl/panel_drift.py:1,10,12,29
system/agentsctl/panel_router.py:5,11,13
system/agentsctl/panel_shadow.py:4,135,136,137,267,278 (267 is web.index_html; raw path 278 split-form)
system/agentsctl/selfcheck.py:274
system/agentsctl/web.py:43,448,453,1066,1069,1070,1075
system/tests/add_panel_menu_shots.py:4
system/tests/compose_compact_shots.py:4,12
system/tests/panel_boot_harness.mjs:1
system/tests/panel_box_check.py:6
system/tests/panel_geometry_check.py:7,82
system/tests/panel_tab_switch_check.py:6
system/tests/panel_width_shots.py:4
system/tests/test_core.py:12517
system/tests/test_panel_drift.py:19
system/tests/test_panel_selection.py:36
system/tests/test_panel_shadow.py:34,57
system/tests/test_panel_split.py:3
system/tests/test_send_project_picker.py:14
system/tests/test_static_index.py:1
system/tests/test_web_answer.py:663,670,687,689,702,712,715
system/tests/test_web_panel_static.py:81,99,156
system/tests/tools_panel_shots.py:4
```

The primary pattern misses split-path-form readers (`"static" / "index.html"`,
`os.path.join(..., "static", "index.html")`, multi-line harness defaults); a
supplemental inventory found **18 more** path constants and the multi-line
harness/helper loads:

```
system/tests/dock_stale_repro.py:38
system/tests/test_dock_adjacent_drop.py:25
system/tests/test_dock_drop_bands.py:27
system/tests/test_help.py:23
system/tests/test_mobile_panel_selection.py:26
system/tests/test_notes_panel.py:45
system/tests/test_panel_boot.py:18
system/tests/test_panel_containers.py:20
system/tests/test_panel_selection.py:60
system/tests/test_project_services_panel.py:47
system/tests/test_routines_panel.py:45
system/tests/test_send_project_picker.py:34
system/tests/test_static_index.py:23
system/tests/test_tools_panel.py:46
system/tests/test_web_answer.py:29
system/tests/test_web_backlog.py:25
system/tests/test_web_projects.py:263
system/tests/tools_panel_shots.py:27
```

Plus comma/multi-line path forms the two greps above still do not show:
`add_panel_menu_shots.py:29`, `compose_compact_shots.py:32`,
`panel_box_check.py:51-52`, `panel_geometry_check.py:83-84`,
`panel_tab_switch_check.py:44-45`, `panel_width_shots.py:25`,
`history_controls_harness.mjs:19-21`, `test_web_projects.py:379-380`
(`root / "index.html"` with `root = .../static`), and the screenshot helpers'
read sites listed in section 3. This is the same class as F11: the plan's
reader list and the primary grep alone are not exhaustive; run the
supplemental views at retirement PR time.

## 3. Dry-run edit list (corrected anchors at cebb631)

All anchors are at `cebb631` before the dry-run edits (the panel anchors are identical to d085f16 except test_static_index line offsets).

### Production modules

- **Delete** `system/agentsctl/static/index.html` (21,201 lines). No
  import-time reader remains after the deletions below.
- `system/agentsctl/panel_router.py`: make split-only. Remove the flag
  docstring `:1-17`, `ENV_FLAG`/`MODE_OFF`/`MODE_ON` `:25-27`, `os` import
  `:22`, `_OFF_VALUES`/`_ON_VALUES` `:44-45`, `flag_mode` `:48-56`,
  `uses_split_assets` `:59-61`, `legacy_reachable` `:64-66`; keep
  `STATIC_DIR`/`PANEL_DIR` `:29-30`, assets `:32-42`, `asset_path` `:69-77`,
  `asset_names` `:80-81`, `content_type` `:84-91`, `shell_html` `:94-102`.
  Plan F2's `:47-55/:58-60/:63-65` are `:48-56/:59-61/:64-66` at cebb631.
- `system/agentsctl/web.py`: delete `STATIC_DIR`/`INDEX_HTML` `:40-41` and
  `index_html` `:163-173` (including embedded fallback `:168`); remove
  `uses_split_assets()` gate `:701`, dedent split branch `:701-717`, delete
  off/legacy branch `:718-732` (legacy call `:722`, raw route `:725-732`).
  `/static/index.html` now falls through to 404; `/` and `/index.html` serve
  `panel_router.shell_html(build_stamp(...))`.
- `system/agentsctl/panel_shadow.py`: rewritten split-only (no legacy v1).
  Base anchors: doc `:1-20`, legacy route model `:135-137`, `build_record`
  `:261-286` (`web.index_html` `:267`, raw `STATIC_DIR/"index.html"` `:278`),
  `flag_mode` `:235,:297`. Dry-run `compare_responses(shell_html, assets,
  *, stamp="")` validates style/script references, asset presence, build
  stamp, `/`+`/index.html` 200 shell, `/static/panel/*` 200 assets,
  `/static/index.html` 404; rows keep `flag="on"`, `matched`, `differences`
  for `track4_onweek`.
- `system/agentsctl/panel_drift.py`: re-point docstring `:1-19`,
  `REPO_PATH` `:29` and `DEFAULT_STATIC` `:31` to
  `system/agentsctl/static/panel/index.html`; `check` `:70-124` and
  `FIX` unchanged. Selfcheck `panel_origin` now compares the split shell only
  (not CSS/JS assets) by design.
- `system/agentsctl/selfcheck.py:273-288`: docstring wording at `:271` now
  says split panel shell; `_check_panel_origin` call `:1168` unchanged.
- `system/agentsctl/email_html.py:35`: comment now names
  `static/panel/panel.css`.

### Tests and harnesses

- `system/tests/panel_source.py` (**new, test-only helper**): reassembles the
  split shell `static/panel/index.html` + `panel.css` + the eight JS assets in
  `panel_router.ASSETS` order into the exact legacy-shaped single document
  (`<style>`/`<script>` inline). Verified byte-identical to the deleted
  21,201-line document before deletion. `html_from(override)` keeps
  `AGENTS_PANEL_INDEX`/`PANEL_INDEX` pre-fix overrides working.
- `system/tests/test_static_index.py` (13,548 lines; baseline runs **280**
  tests, not the plan's 270/F10 figure): `INDEX` docstring/constant `:1,:23`;
  reads at `:83,:5125,:11729,:12367,:12388,:12598,:12823` (the plan's
  `:4969,:10864,...` refs are stale; #1733 shifted these lines by -5 from
  d085f16); replace reads with `panel_source.combined_html()`, and pass
  `panel_source.SHELL` to the history harness at `:5125`.
- `system/tests/test_panel_split.py`: remove docstring legacy wording `:3-7`,
  `LEGACY_INDEX` `:28`, `self.legacy` `:48`,
  `test_legacy_index_is_still_present_for_d2_retirement` `:58-62` and
  `test_split_assets_reassemble_the_legacy_panel_exactly` `:64-80`; replace
  flag test `:125-134` with a split-only router invariant (no `ENV_FLAG`).
- `system/tests/test_web_panel_static.py`: remove `_flag` context `:69-76`
  and off-mode/legacy tests `:78-103,:144-150`; keep split root/assets tests
  `:105-142,:152-157`, update expected `/static/index.html` to 404, add
  tests that the retired route is 404 and `/` serves the split shell with
  `static/index.html` absent (`:110` holds the intentional absence check).
- `system/tests/test_web_answer.py`: remove `os` import `:9`, `INDEX`
  constant `:29`, `@mock.patch.dict` F13 decorators `:375,384,402,416`; the
  four legacy route tests `:369-425` become two 404 tests (incl. token
  handling). Also update the previously unlisted shared panel-answer test
  read at `:239` (`INDEX.read_text`) to `panel_source.combined_html()`.
- `system/tests/test_web_auth_loopback.py`: `:135` used
  `panel_router.ENV_FLAG: "on"` around the cookie/split-asset test; unwrap
  the context manager and drop the `panel_router` import (`:27`).
- `system/tests/test_panel_shadow.py`: replace helper `_responses`
  `:32-41` and compare tests `:44-85` for split-only API; expect `flag ==
  "on"`, `/static/index.html` 404, missing asset/stamp differences; job
  tests `:88-254` keep schedule/audit assertions and pass.
- `system/tests/test_panel_drift.py:19`: `REL` ->
  `system/agentsctl/static/panel/index.html`.
- `system/tests/test_core.py:12517`: `web.INDEX_HTML` ->
  `panel_source.combined_html()` (plan cited `:11798`; actual `:12165`).
- Legacy-index readers updated mechanically to `panel_source.combined_html()`
  (anchors at base): `test_help.py:23,157`, `test_notes_panel.py:45,74`,
  `test_panel_boot.py:18,27,51` (harness now takes split shell),
  `test_panel_containers.py:20` and reads `:59,360,495,587,642,823,928,1005,1168`,
  `test_tools_panel.py:46,62,828`, `test_project_services_panel.py:47,55,619`,
  `test_dock_adjacent_drop.py:25,141`, `test_dock_drop_bands.py:27,138`,
  `test_mobile_panel_selection.py:26-27,377` (override preserved),
  `test_panel_selection.py:36-37,60-61,801,846,1970` (override preserved),
  `test_send_project_picker.py:14,34-36,44,55,86,94,100`,
  `test_mobile_drive_shell.py:24-25,304`, `test_routines_panel.py:45,61`
  (new miss), `test_web_backlog.py:25,140,373,385`,
  `test_web_projects.py:263,379-380`.
- Harnesses/tooling updated to load split assets or combined HTML:
  `panel_boot_harness.mjs:1,20` and `history_controls_harness.mjs:19-21` load
  split shell JS when no inline `<script>`; `history_review_overlap_check.py:27,132,164-166`
  and `dock_stale_repro.py:38,73-86,118-128` default to
  `panel_source.combined_html()` while preserving `PANEL_INDEX`/`--html`
  overrides; screenshot/geometry helpers default to combined HTML/text
  (`add_panel_menu_shots.py:29,96`, `compose_compact_shots.py:32,112,121`,
  `panel_box_check.py:51-52,533,577`, `panel_geometry_check.py:83-84,1034`,
  `panel_tab_switch_check.py:44-45,267`, `panel_width_shots.py:25,70`,
  `tools_panel_shots.py:27,73`).

### Remaining intentional route/doc hits after the dry-run

`system/agentsctl/panel_router.py:3,6`, `panel_shadow.py:5,9,94`,
`panel_source.py:3`, `test_panel_split.py:3`, `test_panel_shadow.py:53`,
`test_web_answer.py:662-682` (404 assertions/comments) and
`test_web_panel_static.py:106,111` (404/absence assertions). These are
retirement assertions/docstrings, not live readers.

## 4. Observed test results (exact commands and last-line results)

Both trees use `TMPDIR=/tmp`, Python 3 `unittest`, from the tree root. Baseline
is the assigned clean checkout at `cebb631`; dry-run is the throwaway copy
(refreshed to `cebb631`). Failure names in the combined runs are identical
between baseline and dry-run (`diff` of `FAIL:`/`ERROR:` names is empty): all
29 failures and 3 errors are pre-existing `test_core` failures in
`RunFinishTests`, `ProviderFallbackModelTests` and `ProviderOverrideTests`;
no panel/web/selfcheck/track4 test failed.

### (1) Acceptance combined suites - dry-run tree

Command:

```
TMPDIR=/tmp python3 -m unittest system.tests.test_panel_split system.tests.test_web_panel_static system.tests.test_panel_shadow system.tests.test_panel_drift system.tests.test_web_answer system.tests.test_static_index system.tests.test_selfcheck system.tests.test_track4_onweek system.tests.test_core
```

- v2 flags unset (`env -i PATH HOME TMPDIR=/tmp`):

```
Ran 1232 tests in 58.949s
FAILED (failures=29, errors=3, skipped=30)
```

- live `copilot.env` `AGENTS_*` env:

```
Ran 1232 tests in 87.944s
FAILED (failures=29, errors=3, skipped=30)
```

- Same command without `system.tests.test_core` (panel/web/selfcheck/track4
  subset):
  - flags unset: `Ran 398 tests in 41.449s` / `OK`
  - live env: `Ran 398 tests in 41.187s` / `OK`

### (2) Acceptance combined suites - baseline current-main

Same command and env setup, in the clean `cebb631` checkout:

- v2 flags unset:

```
Ran 1238 tests in 60.730s
FAILED (failures=29, errors=3, skipped=30)
```

- live `copilot.env` `AGENTS_*` env:

```
Ran 1238 tests in 90.913s
FAILED (failures=29, errors=3, skipped=30)
```

- Panel/web/selfcheck/track4 subset (without `test_core`):
  - flags unset: `Ran 404 tests in 42.903s` / `OK`
  - live env: `Ran 404 tests in 42.853s` / `OK`

The 6-test reduction is intentional: `test_panel_split` 9 -> 7 (-2),
`test_web_panel_static` 7 -> 5 (-2), `test_web_answer` 19 -> 17 (-2). The
pre-existing `test_core` 29F/3E set is identical before and after Step 2.

### (3) Deviation acceptance command - dry-run tree

```
TMPDIR=/tmp python3 -m unittest system.tests.test_deviation
```

```
Ran 187 tests in 0.524s
OK
```

(Baseline current main also `Ran 187 tests` / `OK`.)

### (4) Additional affected readers (not in the acceptance list)

Command: the 16 modules `test_help test_notes_panel test_panel_boot
test_panel_containers test_tools_panel test_project_services_panel
test_dock_adjacent_drop test_dock_drop_bands test_mobile_panel_selection
test_panel_selection test_send_project_picker test_mobile_drive_shell
test_web_backlog test_web_projects test_routines_panel
test_web_auth_loopback` (prefix `system.tests.`).

- Dry-run, flags unset (re-run at cebb631): `Ran 262 tests in 48.000s` /
  `FAILED (failures=1)` with only `test_tools_panel.ToolsRenderedTests.test_bundled_snapshot_renders_when_live_docs_are_unavailable`
  (`24 != 30` recipes). Verified the same single failure on baseline current
  main (`test_tools_panel.py:872`); it is pre-existing and unrelated to the
  panel retirement. All `test_web_backlog` failures seen on the first dry-run
  attempt were a rehearsal-script import miss (fixed by importing
  `panel_source`); the final run is clean.

### F13 note

At `cebb631` #1732 already env-isolates the legacy static route and read-cap
tests. The only live-env legacy tests remaining in the Step 2 dry-run were
`test_web_answer`'s flag-pinned routes (now 404 tests with decorators removed)
and `test_web_panel_static` (rewritten split-only); `test_web_answer` also
had the unlisted `INDEX` read at `:239`. Both pass in live env after the
dry-run edits.

## 5. Findings, misses and hidden dependencies

1. **New misses beyond F11/plan Step 2:**
   - `system/tests/test_routines_panel.py:45,61` (split-path `INDEX`) was
     absent from the plan list and primary grep.
   - `system/tests/test_web_answer.py:533` reads `INDEX` in the shared
     panel-answer test; deleting the `INDEX` constant without updating it
     raises `NameError` (observed and fixed in dry-run).
   - `system/tests/test_web_auth_loopback.py:135` depends on
     `panel_router.ENV_FLAG`; removing the router flag breaks it unless
     unwrapped (observed and fixed).
   - Screenshot/geometry helpers and node harnesses (`panel_boot_harness.mjs:20`,
     `history_controls_harness.mjs:19-21`, `panel_box_check.py:51-52`,
     `panel_geometry_check.py:83-84`, `panel_tab_switch_check.py:44-45`,
     `add_panel_menu_shots.py:29`, `compose_compact_shots.py:32`,
     `panel_width_shots.py:25`, `tools_panel_shots.py:27`) point at the
     deleted file or load it over `file://`; file:// cannot resolve the
     split shell's `/static/panel/*` URLs without serving HTTP, so they need
     the combined helper or a local server.
   - The primary and split-form `grep` inventories still miss multi-line /
     `Path(...) / "static" / "index.html"` and `(root / "index.html")` forms;
     run all three views at retirement PR time.
2. **Line-ref corrections at cebb631:** static legacy file 21,201 lines (not
   20,518); `test_static_index` is 280 tests with reads at `:83,:5130,:11734,
   :12372,:12393,:12603,:12828` (not 270 / `:4969,:10864,...`); `test_core`
   `web.INDEX_HTML` is `:12165` (not `:11798`); `panel_router` ranges are
   `:25-27,:44-45,:48-56,:59-61,:64-66`; `test_web_answer` legacy block is
   `:369-425` at cebb631 (F13 decorators added by #1732); `test_panel_split`
   legacy tests are `:58-62,:64-80` and flag test `:125-134`.
3. **Schedules/canary dependency (Step 4):** `system/config/schedules.json`
   still has `sched_panel_static_shadow` `:73-81` note `:80` ("dual-computes
   legacy ..."), soak notes/bodies `:105,:120,:160,:173` referencing legacy
   `static/index.html` / `AGENTS_PANEL_STATIC_V2`. The dry-run kept the row
   and wrote split-only rows with `flag="on"` / `matched=true`; existing
   live rows through the 2027-01-01T13:04:03Z gate remain compatible with
   `track4_onweek` (`flag=on`, `matched`, no differences). If Step 4 chooses
   to retire rather than keep the rewritten canary, remove the schedule row
   together with `scheduler.py:24,455-458` (was `:23,452-453` at `cebb631`),
   `shadow.py:38,50` and
   `test_panel_shadow.py`; update `test_track4_onweek`/canary coverage
   expectations in the same change.
4. **Import-time reads cleared:** `web.py:43` no longer reads the legacy file
   at import; dry-run `web` import and all web tests pass with the legacy
   file absent. No other import-time reader found.
5. **Test-port choice (rehearsal implementation detail):** `panel_source.py`
   reconstructs the legacy-shaped document from split assets (verified
   byte-identical to the deleted 21,201-line file). This kept ~30 test files
   assertions unchanged; the retirement PR must carry that helper (or port
   assertions to split files directly). It is test-only.
6. **Selfcheck/drift scope:** `panel_drift`/`selfcheck` now hash only
   `static/panel/index.html`; JS/CSS asset changes are not covered by the
   `panel_origin` check. This matches Step 2's re-point instruction, but is
   a deliberate scope note for Step 6.
7. **Documentation traces beyond F14:** `system/GUARDS.md:138`, `README.md:261,288`,
   `docs/rewrite-switch-runbook.md:19,91,94`, `docs/rewrite-track4-onweek-corpus-refresh-2026-12-26.md:129`,
   `docs/rewrite-track4-switch-rollback-rehearsal-2026-12-24.md:72,120`,
   `docs/rewrite-parity-audit-readiness.md:109,320-371,979,1171-1179`,
   `docs/rewrite-retirement-audit.md:83,289,309,318-340`,
   `docs/rewrite-module-map.md:26,42,49` (plus `docs/behaviour-contract.md`
   sec 13 already in F14) still mention the legacy shell/route/line counts and
   need the Step 6/retirement PR cleanup. `org/SELF-IMPROVEMENT.md` historical
   rows also name the old file; historical rows need no edit.
8. **Design decision remains F12 only:** router exception/fallback policy is
   unchanged by Step 2 and remains the explicit retirement-PR decision
   tracked by the F12 slice (`docs/rewrite-retirement-exception-policy.md`,
   open PR #1731). No blocker found for Step 2 itself.

## 6. Verdict

**PASS** for Step 2 readiness at current `main` `cebb631`. With the complete
delete/edit list above, the legacy file can be deleted together with its
readers; the acceptance panel/web/selfcheck/track4 subset is `398 tests / OK`
in both flag-unset and live-env runs (baseline `404 tests / OK`), and
`test_deviation` is `187 / OK`.
The combined acceptance suite exits non-zero only because of the
pre-existing `test_core` 29 failures + 3 errors at cebb631, with an identical
failure set before and after Step 2. Required follow-ups before landing the
actual retirement PR: carry the test helper (or port tests directly), refresh
the Step 4 schedule notes/row decision, and complete the Step 6 doc traces.
