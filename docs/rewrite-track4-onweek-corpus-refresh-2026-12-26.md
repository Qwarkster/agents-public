# Track 4 on-week corpus refresh and 2027-01-01 parity re-run commands

Status: current, owner `ops`, 2026-12-26 (on-week snapshot at `origin/main`
`158e047`; stale citations refreshed 2026-12-28 at `origin/main` `4ea221b`;
onweek/test anchors and test counts refreshed at `b4a74b2` after #1794/#1796).
Docs-only: no flag, `copilot.env`, `system/config/org.json`,
`system/config/schedules.json`, `rewrite.freeze`, SI row or old module change.

Summary: a fresh zero-LLM corpus refresh at 2026-12-26T10:33Z
(`manifest_sha256`
`f28dbb82910f9d3b0fb2df49b0e5ba8e8532a0d770a7d65cf3ad70987eb23972`, window
2026-12-19T10:32Z..2026-12-26T10:33Z, counts guard 55,133 / prompt 2,263 /
result 1,630) and `./agentsctl corpus verify` exit 0 with 0 compared
differences and 0 unclassified for guard, prompt and result. This supplies the
on-week guard/prompt/result differential that
`docs/rewrite-parity-audit-readiness.md` risk 9 (`:1314-1337`) leaves optional,
and the commands below are the Step 0-7 parity re-run for the
2027-01-01T13:04:05Z retirement gate. `./agentsctl track4 onweek --json`
still reports all five flags `on`, `drift=[]`, `clock_eligible=false`,
earliest retirement 2027-01-01T13:04:03Z.

## Fresh corpus evidence (2026-12-26)

Run from `/home/user/projects/agents`:

```bash
./agentsctl corpus extract --json
./agentsctl corpus verify --json
```

- Manifest `runtime/corpus/manifest.json`: `manifest_sha256`
  `f28dbb82910f9d3b0fb2df49b0e5ba8e8532a0d770a7d65cf3ad70987eb23972`,
  `window_days=7`, `data_through=2026-12-26T10:33:33.963Z`; windows guard
  `2026-12-19T10:33:33.963Z..2026-12-26T10:33:33.963Z`, prompt
  `2026-12-19T10:32:23.094Z..2026-12-26T10:32:23.094Z`, result
  `2026-12-19T10:32:18.000Z..2026-12-26T10:32:18.000Z`; counts guard 55,133 /
  prompt 2,263 / result 1,630.
- Verify exit 0: guard `compared=55133 differences=0 unclassified=0 pass`;
  prompt `baseline=2202 replay_compared=2202 replay_differences=0
  recorded_differences=2202 unclassified=0 unnamed_rules=0 pass`; result
  `compared=1630 differences=0 unclassified=0 pass`. The 61-record gap between
  the prompt corpus count (2,263) and replay baseline (2,202) is records
  without a replay baseline, not a difference (`verdict=pass`,
  `unclassified=0`).
- On-week gate at 2026-12-26T10:44Z: `./agentsctl track4 onweek --json` ->
  `ok=false eligible=false flags_eligible=false clock_eligible=false`
  (pre-eligibility; exit 1 by design, `cmd_track4` at
  `system/agentsctl/cli.py:9783-9806`),
  `drift=[]`, `earliest_retirement=2027-01-01T13:04:03Z`, all five flags `on`
  (`copilot.env` sha256 `044b4d58...`, `sha_mode=expansion`), expansion
  `pending` until `sched_expansion_week_verify` at 2026-12-31T03:30Z.

## 2027-01-01T13:04:05Z retirement parity re-run

Reuse `docs/rewrite-parity-audit-readiness.md` sec 5 Steps 0-7 (`:652-1229`
at `e70503e`; Step 4 heading `:792`); thresholds stay in
`system/agentsctl/track4_onweek.py:107-115` (`CANARY_MIN_ROWS=660` at `:113`,
98% of 672 15m slots, max gap 30m at `:115`, first/last within 30m) and the
Step 4 script at `docs/rewrite-parity-audit-readiness.md:792-1076` (embedded
Python `:801-976`); do not add another copy. The Step 4 script is
waiver-aware for `KNOWN_STALL_GAPS` and `KNOWN_CANARY_FALSE_POSITIVES`:
script-side `KNOWN_STALL_GAPS`/`KNOWN_FALSE_POSITIVES` and `waived_row`
(`docs/rewrite-parity-audit-readiness.md:833-897`) mirror
`system/agentsctl/track4_onweek.py`'s `KNOWN_STALL_GAPS` (`:149-167`) and
`KNOWN_CANARY_FALSE_POSITIVES` (`:208-232` at `b4a74b2`, was `:190-205` at
`4ea221b`); only the exact documented stall
intervals and the two exact false-positive metrics_v2 rows are excluded, so
a new gap >30m or a new unmatched/error row still fails.
Test-name note at `4ea221b`: all 16 modules in Steps 2-3 exist;
`system/tests/test_track4_onweek.py` has 32 tests
(`Track4OnWeekVerifyTests` `:266-881`, `Track4OnWeekScheduleAndJobTests`
`:883-1053`, `KnownStallGapWaiverTests` `:1056-1254`,
`CanaryCoverageGateMarginTests` `:1257-1393`; the false-positive waiver test
is `test_exact_metrics_v2_false_positive_rows_are_waived` `:364-412`).
At `b4a74b2` (after #1794/#1796): 39 tests (`Track4OnWeekVerifyTests`
`:266-951`, `Track4OnWeekScheduleAndJobTests` `:953-1124`,
`KnownStallGapWaiverTests` `:1126-1324`, `CanaryCoverageGateMarginTests`
`:1327-1512`; the waiver test is unchanged at `:364-412`).
Run from `/home/user/projects/agents` at or after 2027-01-01T13:04:05Z:

```bash
# Steps 0-1: base, freeze, flags/env continuity
git rev-parse HEAD
git fetch --quiet origin main && git log --oneline -1 origin/main
./agentsctl memory page --key rewrite.freeze --max-chars 300
./agentsctl track4 onweek --json
grep -nE '^AGENTS_(GUARD_ENGINE|PROMPT_BUILDER|RUNNER_STAGES|METRICS|PANEL_STATIC)_V2=' copilot.env
sha256sum copilot.env

# Step 2: on-path regression suites (flag env unset, prompt corpus path set)
env -u AGENTS_GUARD_ENGINE_V2 -u AGENTS_PROMPT_BUILDER_V2 \
    -u AGENTS_RUNNER_STAGES_V2 -u AGENTS_METRICS_V2 \
    -u AGENTS_PANEL_STATIC_V2 -u AGENTS_EXPANSION_PROFILE \
    AGENTS_PROMPT_CORPUS=/home/user/projects/agents/runtime/corpus/prompt.jsonl \
  python3 -m unittest \
    system.tests.test_guard_engine_v2 \
    system.tests.test_prompt_builder_v2 \
    system.tests.test_runner_stages_v2 \
    system.tests.test_metrics_v2 \
    system.tests.test_panel_split \
    system.tests.test_web_panel_static \
    system.tests.test_panel_shadow \
    system.tests.test_panel_drift \
    system.tests.test_guard_approval \
    system.tests.test_guard_rules \
    system.tests.test_expansion_profile \
    system.tests.test_static_index \
    system.tests.test_track4_onweek \
    system.tests.test_track0_freeze

# Step 3: corpus differentials against the fresh manifest
AGENTS_GUARD_CORPUS=/home/user/projects/agents/runtime/corpus/guard.jsonl \
  python3 -m unittest system.tests.test_guard_differential
AGENTS_PROMPT_CORPUS=/home/user/projects/agents/runtime/corpus/prompt.jsonl \
  python3 -m unittest system.tests.test_prompt_differential
./agentsctl corpus verify --json
# If the weekly sched_corpus_refresh (Mon 07:00Z) replaced the manifest,
# re-run ./agentsctl corpus extract --json && ./agentsctl corpus verify --json
# and record the new manifest_sha256/window/counts; verify must exit 0.

# Step 4: parity gate (metrics_v2/panel_static_v2 660-row / >=98% coverage,
# max gap <=30m, flag=on matched; shadow logs frozen; live web probes;
# waiver-aware for KNOWN_STALL_GAPS and KNOWN_CANARY_FALSE_POSITIVES)
./agentsctl track4 onweek --json
awk '/^### Step 4:/{f=1} f&&/^python3 - <<.PY.$/{g=1} g{print} g&&/^PY$/{exit}' \
  docs/rewrite-parity-audit-readiness.md | bash
curl -s --max-time 5 http://127.0.0.1:8787/ | grep -c '/static/panel/'
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8787/static/panel/panel.css
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8787/static/index.html
curl -s -o /dev/null -w '%{http_code}\n' 'http://127.0.0.1:8787/api/metrics?days=1'

# Steps 5-6: fallback/exception scan and expansion close-out check
./agentsctl health --json --no-panel
grep -n AGENTS_EXPANSION_PROFILE copilot.env || true
python3 -c "import sys,json; sys.path.insert(0,'system'); from agentsctl import expansion_profile as ep; print(json.dumps(ep.compare('/home/user/projects/agents', since='2026-12-24T03:15:00Z', until='2026-12-31T03:15:00Z'), indent=2))"
```

## Limits and follow-ups

- The Step 4 script fails Row/last checks until the fixed window ends at
  2027-01-01T13:04:05Z (panel 13:04:03Z); a 2026-12-26 dry run showed 87 rows
  per canary, max gap 26m43s, all `flag=on` and `matched=true`, shadow logs
  frozen. The gate requires the full-week run, not this partial snapshot.
  The `./agentsctl corpus verify && ./agentsctl track4 onweek --json`
  acceptance one-liner therefore exits 1 pre-eligibility on the onweek half;
  judge corpus verify's exit 0 and the onweek JSON separately until then.
- The Step 4 script is waiver-aware for `KNOWN_STALL_GAPS` and
  `KNOWN_CANARY_FALSE_POSITIVES` (readiness
  `docs/rewrite-parity-audit-readiness.md:833-897`, `:1043-1052`): only the
  exact documented stall intervals and exact false-positive rows are
  excluded; any new >30m gap or new unmatched/error row still fails the gate.
- No on-week live shadow exists for guard/prompt/runner; this refresh is a
  point-in-time corpus differential, and `reviewer` owns the parity verdict
  and retirement report (`docs/rewrite-parity-audit-readiness.md` Step 7,
  `:1210-1229`).
