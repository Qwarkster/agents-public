# Step 6 remaining doc/contract traces dry-run rehearsal (Track 4 pre-retirement)

Owner: `ops`, 2026-12-27 (validation run 2026-12-28T01:44-02:05Z UTC).
Docs-only report: no `docs/behaviour-contract.md`, `docs/rewrite-module-map.md`,
`docs/rewrite-parity-audit-readiness.md`, `docs/rewrite-retirement-audit.md`,
code, test, `copilot.env`, `system/config/org.json`,
`system/config/schedules.json`, `AGENTS_*_V2` flag, `rewrite.freeze`, SI row,
`KNOWN_STALL_GAPS`, static asset or 2027-01-01 gate change is landed in this
PR. Task: `msg_1798405585326010ce2`; branch
`agent/ops/msg-1798405585326010ce2`; plan
`docs/rewrite-retirement-pr-plan.md` Step 6 (lines 235-245) and findings
F14 (`:341-347`); contract `docs/behaviour-contract.md` sec 13 Panel UI
(`:815-890`) and sec 6 Schedules (`:446-566`); retirement plan
`docs/rewrite-retirement-audit.md` sec 6.4 (`:377-394`). Pattern followed:
Step 2 rehearsal (PR #1734), Step 3 rehearsal (PR #1736) and Step 4 rehearsal
(PR #1738).

Anchor refresh 2027-01-01 at `origin/main` `509f6ac` (docs-only; task `msg_1798815569406585ceb`): `STEP6-ANCHORS` block and prose anchors re-derived by symbol at `509f6ac` from the `5742b37` validation base; `STEP6-BASELINE-ANCHORS` (docs targets) is kept as the `5742b37` pre-edit evidence; no code, flag, config, `rewrite.freeze`, SI row or gate changed.

## 1. Method and validation base

- Assigned validation base is `origin/main`
  `5742b3712c3f8523f2fdb5d169632baf7e376848` (#1726, 2026-12-27T15:34:30-05:00,
  Step 1c). The task message names `5742b37`; during the run `origin/main`
  advanced to `1587510` (#1741) and then, across the queued supervisor
  restart (`deploy activate 5460a4242a5f`), to `5460a42`. The four target
  docs are unchanged between `5742b37` and `5460a42` (`git diff --stat
  5742b37 FETCH_HEAD -- docs/behaviour-contract.md docs/rewrite-module-map.md
  docs/rewrite-parity-audit-readiness.md docs/rewrite-retirement-audit.md`
  is empty), so every doc target anchor below is valid at both. Code/test
  anchors are validated at `5742b37` per the task and must be re-anchored at
  retirement-PR head (sec 5 item 5).
- Throwaway tree: private local clone
  `runtime/tmp/step6-dryrun` checked out at `5742b37` (a `git worktree add`
  is blocked by the read-only `.git` sandbox; same clone workaround as
  Step 2). The proposed edits were applied there with a local script and
  validated; the throwaway edits and scratch dir were discarded after the
  runs; no dry-run commit or branch was pushed.
- Measured panel line counts at `5742b37`: legacy
  `system/agentsctl/static/index.html` is **21,199 lines** (not 20,518 as in
  plan Step 6; 20,518 is the `bdd38f5` plan-base measurement; 21,212 at
  `1587510`; 21,598 at `5460a42`). The split panel is 10 files / **21,204
  lines** total (`static/panel/index.html` 594, `panel.css` 2,682,
  `panel-core.js` 2,999, `panel-dock.js` 2,999, `panel-history.js` 2,293,
  `panel-notes-mobile.js` 2,938, `panel-queue.js` 1,897,
  `panel-routines.js` 306, `panel-send-project.js` 1,599, `panel-views.js`
  2,897), every asset under 3,000. `web.py` is **2,489 lines** at `5742b37`
  (2,497 at `5460a42`).
- Contract sec 6 Schedules (`docs/behaviour-contract.md:446-566`) was
  re-read: Step 6 changes no schedules contract text. Its Track 4 on-week
  flag/canary description (`:524-535`) is code-retirement wording owned by
  Step 3/5 and the broader doc list in Step 3 rehearsal sec I, not Step 6.
- No unittest module asserts the contents of these four docs (`grep -rn` over
  `system/tests` and `system/agentsctl` finds only backlog fixtures/notes
  that mention the contract filename, not its text); validation is the
  line-anchor check plus the existing `./agentsctl selfcheck --json`
  doc-drift command (sec 4).

## 2. Re-verified targets and stale-anchor findings at `5742b37`

All "plan base" line numbers are from `docs/rewrite-retirement-pr-plan.md`
Step 6 (`bdd38f5`); all "measured" line numbers are at `5742b37`. Exact
pre-edit targets are pinned in the `STEP6-BASELINE-ANCHORS` block (sec 7).

| Target | Plan / base anchor | Measured anchor at `5742b37` | Finding and correction |
|---|---|---|---|
| `docs/behaviour-contract.md` sec 13 legacy index citations | `:827`, `:833` | `:827`, `:833` | Lines present, but cited legacy content is already wrong: `static/index.html:8059-8065,:7851` is dock-panel code (not `queueTitle`), and `:11089-11106` is queue list rendering (not selection). Replace with split-asset anchors (below). Test anchors at `:828` (`test_static_index.py:5455,5474,5487`) and `:834` (`:1050`) are likewise stale (dock/CSS tests, not title/selection). |
| sec 13 flag-off rollback paragraph | `:852-866` | full bullet `:844-885`; rollback wording `:845-858`; legacy shadow dual-compute phrase `:863-868` | Content of sec 13 is identical between `bdd38f5` and `5742b37`; the plan range was imprecise (starts inside `static/panel/index.html`, ends before the shadow canary sentence). Corrected full replacement range is `:844-885`. |
| sec 13 module-boundary sentence | `:888` | `:887-889` (`:888` names `static/index.html`) | Update `static/index.html` to `static/panel/` split shell/assets. |
| sec 13 asset list | `:852-855` (8 assets listed) | 8 assets listed; `panel_router.ASSETS` `:32-42` has 9 (`panel-routines.js` at `:41`, added by #1719) | Missing `panel-routines.js`; include all nine assets in the replacement bullet. |
| sec 13 panel metrics bullet | `:836-838` | `web.py:1089-1091` is routines/email routes, `:748-750` is email, `:1014` is a comment; actual `/api/metrics` `:749-751`, `/metrics` `:752-754`, snapshot call `:1018` | Stale anchors and stale `AGENTS_METRICS_V2=off/on` / canary wording. Step 3 rehearsal sec I deletes `metrics_router.py`/canary and re-points to direct `metrics_v2.snapshot`; update wording and re-anchor `web.py` after Step 3 edits. |
| sec 13 first bullet anchors (pre-existing stale) | not in F14 | `backlog.py:192-198` is blank; `cli.py:9484` is `item.transport`; `test_core.py:13478-13503` is restart tests | Correct anchors: `backlog.py:200-206`, `cli.py:10236`, `test_core.py:14556-14608`. |
| `docs/rewrite-module-map.md` summary | `:14` (not in F14 list) | `:14` says "Six files exceed 3,000 lines" | After deleting the legacy panel row, five source files exceed 3,000; split assets are all under 3,000. Change Six -> Five. |
| module-map row 6 | `:26` | `:26` has `web.py` (2,209), `static/index.html` (14,099) | Stale count and legacy file. Post-retirement: `web.py` (2,489), `static/panel/index.html` (594) + nine split assets (20,610; each under 3,000); add `test_panel_split.py` and `test_routines_panel.py` to row tests (both exist at `5742b37`). |
| module-map over-3,000 table row | `:42` | `:42` is the `static/index.html` (14,099) row | Delete the row; the panel is now split assets each under 3,000. |
| module-map file-check command | `:49` | `:49` includes `system/agentsctl/static/index.html`; `:50` total 70,812 at `b9ddbcd` | Post-retirement command replaces the legacy path with `system/agentsctl/static/panel/*` and returns **79,222** total lines at `5742b37` (pre-retirement legacy command returns 79,217 at `5742b37`). |
| readiness sec 6 risk 4 | base `:1148-1157` | `:1167-1173` (+19; risk 1 grew) | Anchors mostly valid; `test_panel_split.py:65` is blank (legacy test is `:58`) and `selfcheck.py:273-291` includes the next function (actual `_check_panel_origin` `:270-285`). Replace paragraph with closed wording (sec 3.3). |
| readiness sec 6 risk 6 | base `:1164-1169` | `:1183-1188` (+19) | `schedules.json:104` and `:90` anchors are valid. Replace paragraph with closed wording (sec 3.3). |
| readiness row `AGENTS_PANEL_STATIC_V2` (adjacent stale) | `:109` | `:109` cites `web.py:1012-1026` (actually `_same_origin`), `panel_router.py:46-100`, `test_panel_split.py:65` | Corrected adjacent anchors: `web.py:1045-1076`; `panel_router.py:25-43,45-67,70-102`; `test_panel_split.py:66`. |
| readiness sec 6 risk 5 (re-drift) | `:1174-1182` | says "Closed pre-retirement; no retirement-PR work remains here" | #1719 added `panel-routines.js` and shifted `web.py` routes after PR #1705; sec 13 drift re-opened and is refreshed by Step 6. Update the closure sentence. |
| `docs/rewrite-retirement-audit.md` old-file count | `:83` (`16,039`) | `:83` says `(16,039)`; measured 21,199 at `5742b37` | Refresh to `(21,199)` at `5742b37` (re-measure at retirement-PR head: 21,598 at `5460a42`). Audit sec 6.1 `:309` also says `(20,518 lines)`; refresh to `(21,199 lines at 5742b37)`. |

Missing references: no target file or target line is missing; the one missing
asset entry is `panel-routines.js` (above). The plan itself
(`docs/rewrite-retirement-pr-plan.md:105,:244,:346`) still says 20,518; it is
a pre-retirement rehearsal record and is not edited in Step 6 (re-measure at
retirement-PR head if refreshed).

## 3. Ordered edit list (validated at `5742b37`, pre-edit anchors)

All line anchors are pre-edit at `5742b37`; apply per file with exact string
replacements (order below is plan order: behaviour-contract, module map,
readiness, audit). Every replacement is a single exact occurrence; the full
dry-run script applied all 16 replacements with count assertions.

### 3.1 `docs/behaviour-contract.md` (sec 13 Panel UI)

1. `:820-822` — correct stale first-bullet anchors:
   `backlog.py:192-198` -> `backlog.py:200-206`;
   `cli.py:9484` -> `cli.py:10236`;
   `test_core.py:13478-13503` -> `test_core.py:14556-14608`.
2. `:827-828` — replace the legacy citation and stale test anchors:
   - old: ``(`system/agentsctl/static/index.html:8059-8065`, `:7851`; tests `system/tests/test_static_index.py:5455`, `:3819`, `:3832`)``
   - new: ``(`system/agentsctl/static/panel/panel-queue.js:1634`, `:1707`; tests `system/tests/test_static_index.py:5599`, `:3954`, `:3967`)``
   (`panel-queue.js:2514` is `document.title = queueTitle(data)` at `5742b37`;
   it is `:1708` at `1587510`/`5460a42`; re-anchor at retirement-PR head.)
3. `:833-834` — replace the legacy selection citation and stale test anchor:
   - old: ``(`system/agentsctl/static/index.html:11089-11106`; test `system/tests/test_static_index.py:1321`)``
   - new: ``(`system/agentsctl/static/panel/panel-views.js:969-986`, `:1486`; tests `system/tests/test_static_index.py:1352`, `:1399`)``
4. `:836-843` — refresh metrics-route anchors and post-retirement wording:
   `/api/metrics` `web.py:1095-1097`, `/metrics` `web.py:1098-1100`, direct
   `metrics_v2.snapshot` call `web.py:1421`; drop the
   `AGENTS_METRICS_V2=off/on` and metrics-canary sentences (Step 3 /
   Step 4 retirement); keep the `test_metrics_v2.py` fixture trace and
   `audit :199` trace. Re-anchor `web.py:1421` after the Step 3 re-point.
   Rehearsal replacement text:
   ```
   - **Panel metrics read the same SQL views**: `/api/metrics` (`web.py:1095-1097`)
     and `/metrics` (`web.py:1098-1100`) call `metrics_v2.snapshot` directly
     (`web.py:1421`), so the panel reads the same `metrics_*` temporary views as
     `./agentsctl metrics`; the JSON payload and Prometheus output keep the same
     keys on fixtures (`test_metrics_v2.py`). Trace: Track 3 Table 8
     (`audit :199`).
   ```
5. `:844-885` — replace the flag/default/rollback/canary bullet with the
   split-only post-retirement paragraph (all nine assets including
   `panel-routines.js`; `/static/index.html` route 404; no legacy shadow
   dual-compute). If Step 2 keeps a split-only canary instead of retiring
   `panel_shadow.py`, retain one split-only canary sentence; otherwise use:
   ```
   - **Split-panel static shell is the only panel path**: `/` and `/index.html`
     serve `static/panel/index.html` and whitelisted `/static/panel/` assets
     (`panel.css`, `panel-core.js`, `panel-dock.js`, `panel-queue.js`,
     `panel-history.js`, `panel-views.js`, `panel-send-project.js`,
     `panel-notes-mobile.js`, `panel-routines.js`) while unknown names 404;
     `/static/index.html` returns 404 after the legacy single-file shell and the
     `AGENTS_PANEL_STATIC_V2` off/rollback branch are retired (PR #1588 `cd8c77a`;
     split shell live since 2026-12-25T13:04:03Z). Test trace:
     `test_panel_split.py` (assets under 3,000 lines, shell asset order, boot) and
     `test_web_panel_static.py` (split shell and whitelisted assets, unknown
     assets and legacy index 404). Trace: Track 4 #1588 (commit `cd8c77a`), main
     task msg_1798069212243f3f36b (switch prep), re-baseline task
     msg_17980954360204b2c12 and on-week gate task msg_1798210471808488c6a.
   ```
6. `:887-889` — update the module-boundary sentence:
   - old: ``(`web.py` read API owned by `ops`, `static/index.html` markup/client JS owned by `frontend`)``
   - new: ``(`web.py` read API owned by `ops`, `static/panel/` split shell/assets owned by `frontend`)``

### 3.2 `docs/rewrite-module-map.md`

7. `:14` — `Six files exceed 3,000 lines` -> `Five files exceed 3,000 lines`.
8. `:26` — replace row 6 module cell and add split-only tests:
   - old: `` `system/agentsctl/web.py` (2,209), `static/index.html` (14,099) ``
   - new: `` `system/agentsctl/web.py` (2,489), `static/panel/index.html` (594) + nine split assets (20,610; each under 3,000) ``
   - add `` `test_panel_split.py` `` and `` `test_routines_panel.py` `` to
     the row's tests cell (both exist under `system/tests/` at `5742b37`).
9. `:42` — delete the over-3,000 row for `static/index.html` (14,099).
10. `:48-50` — update the file-check command and total: replace
    `system/agentsctl/static/index.html` with
    `system/agentsctl/static/panel/*`; state the command was run at
    `5742b37` and returned **79,222** total lines (pre-retirement legacy
    command returned 79,217 at `5742b37`; `b9ddbcd` returned 70,812).

### 3.3 `docs/rewrite-parity-audit-readiness.md` (sec 6)

11. `:109` (adjacent stale row) — correct panel route/test anchors:
    `web.py:1012-1026` -> `web.py:1045-1076`;
    `panel_router.py:46-100` -> `panel_router.py:25-43,45-67,70-102`;
    `test_panel_split.py:65` -> `:58`; note the retirement PR removes the
    legacy dependency and sec 13 now lists nine split assets.
12. `:1167-1173` — mark risk 4 closed:
    ```
    4. Panel retirement — closed by the retirement PR: `web.py:42-43`
       import-time legacy read, `panel_shadow.py:267,278`,
       `panel_drift.py:29,98-101`, `selfcheck.py:273-288`,
       `test_panel_split.py:66` and `test_static_index.py:23` changed together with
       deleting `static/index.html` per `docs/rewrite-retirement-audit.md` sec 6.2;
       the Step 6 doc traces (contract sec 13, module-map rows, audit line count)
       are refreshed in the same PR.
    ```
13. `:1174-1182` (adjacent stale risk 5) — append:
    ``Closed pre-retirement for PR #1705; #1719 added `panel-routines.js` and shifted `web.py` routes, so the retirement PR refreshes sec 13 again (Step 6).``
14. `:1183-1188` — mark risk 6 closed:
    ```
    6. `schedules.json` canary notes `:80` and `:90` and the 2026-12-25 verifier
       bodies — closed by the retirement PR: stale off-state wording refreshed per
       `docs/rewrite-retirement-audit.md` sec 6.3 and the dual-compute canaries
       retired or rewritten with their schedule rows per Step 4 after the
       2027-01-01T13:04:05Z gate.
    ```

### 3.4 `docs/rewrite-retirement-audit.md`

15. `:83` — `(16,039)` -> `(21,199)` (measured at `5742b37`; re-measure at
    retirement-PR head).
16. `:309` (adjacent stale 6.1 row) — `(20,518 lines)` ->
    `(21,199 lines at 5742b37)`.

## 4. Dry-run application and observed results (throwaway tree only)

The dry-run clone was at `5742b37`; all 16 replacements above were applied
there only. `git status --short` showed exactly the four target docs modified
and `git diff --check` exited 0; no code, test, config, flag or static asset
was touched. The edits and scratch tree were discarded after the runs.

### 4.1 Line-anchor validation at `5742b37`

The report's two anchor blocks (sec 7) hold every baseline target and every
replacement code/file anchor (pre-edit doc lines in `BASELINE-ANCHORS`;
replacement code/file lines in `ANCHORS`). Exact command run from the
throwaway tree:

```
python3 - <<'PY'
import pathlib, re, subprocess, sys
base = "5742b3712c3f8523f2fdb5d169632baf7e376848"
report = pathlib.Path("docs/rewrite-retirement-step6-rehearsal-2026-12-27.md")
text = report.read_text(encoding="utf-8")
items = []
for name in ("BASELINE-ANCHORS", "ANCHORS"):
    part = text.split(f"<!-- STEP6-{name}-BEGIN -->", 1)[1].split(
        f"<!-- STEP6-{name}-END -->", 1)[0]
    items += re.findall(r"^  ([^:\n]+):(\d+): (.+)$", part, re.M)
bad = []
for rel, line, needle in items:
    out = subprocess.run(["git", "show", f"{base}:{rel}"],
                         capture_output=True, text=True)
    lines = out.stdout.splitlines() if out.returncode == 0 else []
    n = int(line)
    if out.returncode != 0 or n < 1 or n > len(lines) or needle not in lines[n - 1]:
        bad.append(f"{rel}:{line}")
print(f"anchor check: {len(items) - len(bad)}/{len(items)} OK")
sys.exit(1 if bad else 0)
PY
```

Last line at `5742b37`: `anchor check: 71/71 OK` (0 bad; all cited
file:line targets resolve at the base, and the replacement code/file
anchors contain their expected text).

### 4.2 Line-count and structure checks

```
wc -l system/agentsctl/static/index.html
# 21199 system/agentsctl/static/index.html
wc -l system/agentsctl/static/panel/*
# 21204 total   (10 files; largest panel-core.js/panel-dock.js 2999)
wc -l system/agentsctl/{config,scheduler,freeze,backlog,guard_rules,deviation,runner,prompts,cli,metrics,web,inbox,supervisor,memory,db,models,replay,corpus,equivalence,context_budget,result_guard,stop_policy,worktree}.py system/hooks/guard-tool.py system/agentsctl/static/panel/* system/agentsctl/schema.sql | tail -1
# 79222 total
wc -l system/agentsctl/{config,scheduler,freeze,backlog,guard_rules,deviation,runner,prompts,cli,metrics,web,inbox,supervisor,memory,db,models,replay,corpus,equivalence,context_budget,result_guard,stop_policy,worktree}.py system/hooks/guard-tool.py system/agentsctl/static/index.html system/agentsctl/schema.sql | tail -1
# 79217 total
```

### 4.3 Existing selfcheck / doc-drift command

Baseline and post-edit runs in the throwaway tree (no doc failure; `doc-drift`
stayed `ok=true`; failures are pre-existing environment/throwaway-tree
conditions, not the doc edits):

```
./agentsctl selfcheck --json
```

- Baseline (`5742b37`, ambient `AGENTS_HOME`): exit 1; `ok=false`; failures
  `panel_origin` (live served legacy panel differs from origin/main) and
  `project-paths` (`towerrpg` path missing); `doc-drift` ok=true.
- Post-edit (same command, dirty throwaway tree): exit 1; same failure
  classes (`panel_origin`, `project-paths`); `doc-drift` ok=true.

```
env -u AGENTS_HOME ./agentsctl --home "$PWD" selfcheck --json
```

- Baseline (isolated throwaway home): exit 1; `ok=false`; failures
  `supervisor`/`panel` not running, `panel_origin` (clone at detached
  `5742b37` vs origin/main), `checkout` detached HEAD, `project-paths`;
  `doc-drift` ok=true.
- Post-edit (isolated): exit 1; the same environment failures plus
  dirty-tree `checkout`/`lock` notices from uncommitted dry-run doc edits;
  `doc-drift` ok=true. No failure names a doc, anchor or contract check.

## 5. Stale references, missing references and hidden dependencies

1. **Plan-base shifts:** readiness risks 4/6 moved +19 lines from
   `bdd38f5` (`:1148-1157`/`:1164-1169`) to `:1167-1173`/`:1183-1188` at
   `5742b37`; the plan Step 6 anchors for behaviour-contract sec 13 content
   are unchanged `:827-889`, but the `:852-866` range was imprecise (true
   bullet `:844-885`; rollback wording `:845-858`; shadow phrase
   `:863-868`).
2. **Pre-existing stale sec 13 anchors** (already stale before Step 6, still
   stale at `5742b37`): first-bullet `backlog.py:192-198`,
   `cli.py:9484`, `test_core.py:13478-13503`; title/selection test anchors
   `test_static_index.py:5455,5474,5487,1321`; metrics route anchors
   `web.py:1089-1096,1417`; router block `panel_router.py:43-65`; split/off
   branch `web.py:1043-1059,1060-1074`. The edit list fixes the ones in the
   touched paragraphs (first bullet, title/selection, metrics).
3. **#1719 drift regression:** `panel-routines.js` was added to
   `panel_router.ASSETS` (`:41`) and `web.py` routes shifted after PR #1705;
   sec 13's asset list had only 8 assets, readiness risk 5 claimed no
   retirement-PR work remained, and readiness row `:109` anchors moved.
   Corrections included in sec 3.
4. **Cross-step dependencies:** Step 3 deletes `metrics_router.py` and the
   metrics canary; sec 13's metrics bullet cannot keep `metrics_router` or
   the canary wording. Step 2 deletes `web.py:42-43`/`index_html`/off branch
   and changes tests; all replacement anchors in the edited docs that point
   at `web.py`, `test_*`, `panel-router`/split assets must be re-anchored at
   retirement-PR head after Steps 1-5 land. At `5460a42`,
   `web.py` is 2,497 lines, `static/index.html` is 21,598 lines, and
   `panel-queue.js` line 1707 has shifted (for example `:1708` at
   `1587510`); only the pre-edit targets in the baseline block are pinned to
   `5742b37`.
5. **Other doc traces outside this Step 6 list:** Step 2 rehearsal sec 5
   item 7 (`system/GUARDS.md:138`, `README.md:261,288`,
   `docs/rewrite-switch-runbook.md:19,91,94`, rollback/on-week reports and
   readiness sec 4 lines) and Step 3 rehearsal sec I (behaviour-contract
   other flag/router lines `:362,:421,:438-440,:653-671`, README/cli-ref,
   `system/config/README.md`, switch runbooks) still name retired modules,
   flags or the legacy shell. They are not duplicated here; the retirement
   PR must execute those lists too or those docs go stale when the code is
   deleted.
6. **Count drift:** 20,518 appears in the plan (`:105,:244,:346`) and audit
   `:309`; actual at `5742b37` is 21,199 (21,598 at `5460a42`). Audit `:83`
   and `:309` are refreshed in the proposed edits; the plan remains a
   rehearsal record.
7. **No missing Step 6 target files or line anchors; no blocker to Step 6.**
   F12 exception/fallback policy remains a separate retirement-PR decision
   (not duplicated here). The one Step 6 wording choice is whether a
   split-only panel canary survives Step 2/4; sec 3.1 item 5 states the
   retire path and the one-sentence fallback.

## 6. Verdict

**PASS for Step 6 readiness at `origin/main` `5742b37`**, with the exact
replacement wording and anchor corrections in sec 3. All target files and
lines exist at `5742b37`; the Python line-anchor check is
`anchor check: 71/71 OK`; `doc-drift` is `ok=true` before and after the
throwaway edits; the proposed 16 replacements apply cleanly and leave no
stale `16,039`/`20,518`/legacy panel-path text in the touched sections (the
remaining plan count is a rehearsal-record note). Required at
retirement-PR time: apply sec 3, re-anchor the replacement `web.py`/test/
split-asset line numbers to the retirement-PR head (current main `5460a42`
has further panel/web/test moves and a 21,598-line legacy file), and carry
the Step 2/Step 3 broader doc lists in sec 5 item 5. Landed PR contains the
report doc only; throwaway edits were discarded.

## 7. Anchor blocks (verified at `5742b37`)

<!-- STEP6-BASELINE-ANCHORS-BEGIN -->
  docs/behaviour-contract.md:827: static/index.html:8059-8065
  docs/behaviour-contract.md:833: static/index.html:11089-11106
  docs/behaviour-contract.md:916: Split-panel static switch is on
  docs/behaviour-contract.md:917: off stays the rollback
  docs/behaviour-contract.md:846: panel_router.py:43-65
  docs/behaviour-contract.md:850: web.py:1043-1059
  docs/behaviour-contract.md:926: static/panel/index.html
  docs/behaviour-contract.md:855: with it
  docs/behaviour-contract.md:856: web.py:1060-1074
  docs/behaviour-contract.md:932: /static/index.html
  docs/behaviour-contract.md:939: panel-static-shadow
  docs/behaviour-contract.md:940: panel_shadow.py:1
  docs/behaviour-contract.md:941: static/index.html
  docs/behaviour-contract.md:943: row to `runtime/usage/shadow/panel_static_v2.jsonl`
  docs/behaviour-contract.md:967: static/index.html
  docs/rewrite-module-map.md:14: Six files exceed 3,000 lines
  docs/rewrite-module-map.md:26: `static/index.html` (14,099)
  docs/rewrite-module-map.md:42: static/index.html` (14,099)
  docs/rewrite-module-map.md:49: system/agentsctl/static/index.html
  docs/rewrite-parity-audit-readiness.md:109: web.py:1012-1026
  docs/rewrite-parity-audit-readiness.md:1167: 4. Panel retirement touches
  docs/rewrite-parity-audit-readiness.md:1968: not fixed or deleted until the retirement PR lands
  docs/rewrite-parity-audit-readiness.md:1969: 5. Doc/contract drift
  docs/rewrite-parity-audit-readiness.md:1182: Closed pre-retirement; no retirement-PR work remains here.
  docs/rewrite-parity-audit-readiness.md:1183: canary notes
  docs/rewrite-parity-audit-readiness.md:1986: not fixed or deleted until the retirement PR lands
  docs/rewrite-retirement-audit.md:83: (16,039)
  docs/rewrite-retirement-audit.md:309: (20,518 lines)
  docs/rewrite-retirement-pr-plan.md:304: ### Step 6 - Remaining doc/contract traces
<!-- STEP6-BASELINE-ANCHORS-END -->
<!-- STEP6-ANCHORS-BEGIN -->
  system/agentsctl/backlog.py:200: def newest_first(items: list[dict]) -> list[dict]:
  system/agentsctl/backlog.py:206: return list(reversed(items))
  system/agentsctl/cli.py:10236: display_items = backlog_store.newest_first(items)
  system/tests/test_core.py:14556: def test_table_lists_newest_first_with_counts_and_next_ready_unchanged
  system/tests/test_core.py:14608: backlog.newest_first(items)[-1]
  system/agentsctl/static/panel/panel-queue.js:1634: function queueTitle(raw) {
  system/agentsctl/static/panel/panel-queue.js:2514: document.title = queueTitle(data);
  system/tests/test_static_index.py:5599: def test_tab_title_shows_mixed_queue_summary
  system/tests/test_static_index.py:5618: def test_tab_title_drops_zero_and_absent_parts
  system/tests/test_static_index.py:5631: def test_tab_title_coerces_values_and_stays_text
  system/agentsctl/static/panel/panel-views.js:969: the watched run is sticky and only a click changes it
  system/agentsctl/static/panel/panel-views.js:986: openRun(saved.runId
  system/agentsctl/static/panel/panel-views.js:1573: row.onclick = () => { openRun(r.id)
  system/tests/test_static_index.py:1352: def test_no_call_site_but_a_click_selects_a_ru
  system/tests/test_static_index.py:2126: def test_selection_is_remembered_and_restored
  system/agentsctl/web.py:1095: if parsed.path == "/api/metrics":
  system/agentsctl/web.py:1097: return self._json(self._metrics(days))
  system/agentsctl/web.py:1098: if parsed.path == "/metrics":
  system/agentsctl/web.py:1100: metrics_shared.render_prometheus
  system/agentsctl/web.py:1421: payload = metrics_router.snapshot(
  system/agentsctl/panel_router.py:25: ENV_FLAG = "AGENTS_PANEL_STATIC_V2"
  system/agentsctl/panel_router.py:32: ASSETS = (
  system/agentsctl/panel_router.py:41: "panel-routines.js",
  system/agentsctl/panel_router.py:45: _OFF_VALUES = frozenset
  system/agentsctl/panel_router.py:67: return flag_mode(env) == MODE_OFF
  system/agentsctl/panel_router.py:70: def asset_path(name: str) -> Path | None:
  system/agentsctl/panel_router.py:102: return text.replace("</head>", meta + "</head>", 1)
  system/agentsctl/web.py:1045: if panel_router.uses_split_assets():
  system/agentsctl/web.py:1076: return self._html(raw)
  system/agentsctl/web.py:42: STATIC_DIR = Path(__file__).with_name("static")
  system/agentsctl/web.py:43: INDEX_HTML = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
  system/agentsctl/panel_shadow.py:267: legacy_html = web.index_html(path)
  system/agentsctl/panel_shadow.py:278: raw_path = panel_router.STATIC_DIR / "index.html"
  system/agentsctl/panel_drift.py:29: REPO_PATH = "system/agentsctl/static/index.html"
  system/agentsctl/panel_drift.py:98: served_bytes = static_file.read_bytes()
  system/agentsctl/panel_drift.py:101: blob = _git(home, "show", f"origin/main:{repo_path}", text=False)
  system/agentsctl/selfcheck.py:273: def _check_panel_origin(settings: Settings) -> dict:
  system/agentsctl/selfcheck.py:288: )
  system/tests/test_panel_split.py:66: def test_legacy_index_is_still_present_for_d2_retirement
  system/tests/test_static_index.py:23: INDEX = Path(__file__).resolve().parents[1]
  system/config/schedules.json:104: AGENTS_PANEL_STATIC_V2 stays off
  system/config/schedules.json:114: AGENTS_METRICS_V2 stays off
<!-- STEP6-ANCHORS-END -->
