# Track 4 switch-on and rollback runbook: v2 router flags

Status: current, owner `ops`, author `ops`, 2026-12-24; closes the six rehearsal gaps in `docs/rewrite-track4-switch-rollback-rehearsal-2026-12-24.md` sec 6. Docs-only: flips no flag, edits no `copilot.env`, `org.json`, `rewrite.freeze` or SI row.

Summary: `AGENTS_GUARD_ENGINE_V2`, `AGENTS_PROMPT_BUILDER_V2` and `AGENTS_RUNNER_STAGES_V2` are `shadow` in `copilot.env:37-39`; the split panel `AGENTS_PANEL_STATIC_V2` is default-off
with no shadow mode and a zero-LLM canary. Flip to `on` only after the full host-day soak is green, as a host operator; the seven-day retirement clock starts at observed live pid/build, not file edit.

## 1. Flags, routers and current state

| Flag | Router / replacement | Modes | `copilot.env` | Current | Shadow evidence |
|---|---|---|---|---|---|
| `AGENTS_GUARD_ENGINE_V2` | `guard_router.py:27-40`; `guard_rules.py`; adapter `guard-tool.py:529,553-575` (`ROUTER_FLAG`, `_routed_evaluate`) | `off/shadow/on` | `:37` | `shadow` | `runtime/usage/shadow/guard_engine_v2.jsonl` |
| `AGENTS_PROMPT_BUILDER_V2` | `prompt_router.py:27-40`; `prompt_builder_v2.py` | `off/shadow/on` | `:38` | `shadow` | `runtime/usage/shadow/prompt_builder_v2.jsonl` |
| `AGENTS_RUNNER_STAGES_V2` | `runner_router.py:33-48`; `runner_stages_v2.py` | `off/shadow/on` | `:39` | `shadow` | `runtime/usage/shadow/runner_stages_v2.jsonl` |
| `AGENTS_PANEL_STATIC_V2` | `panel_router.py:24-26`; `web.py:605-623` | `off/on` | absent | `off` | canary `panel_shadow.py:1-20`; `runtime/usage/shadow/panel_static_v2.jsonl` |

- Snapshot 2026-12-24T15:37Z (partial window `ts>=Tfix`): guard 2,730/2,730, prompt 86/86, runner 958/958 matched, 0 `error` keys; panel canary 58/58 since 01:16:24Z, metrics 20/20 since 10:45:35Z. Shadow writes stop when a flag is `on` (`guard_router.py:7-10`, `prompt_router.py:7-13`, `runner_router.py:8-14`).
- Window: Tfix=2026-12-24T09:04:48Z (restart onto build `6b195f3`, guard-v2 fix `6b19534` / PR #1600) to 2026-12-25T09:04:48Z (`system/config/schedules.json:81-95`, `runtime/usage/shadow/track4_soak.window.json`); rows 03:54:44Z..Tfix excluded.
- `AGENTS_PANEL_STATIC_V2` has no shadow mode: stays `off`, legacy `static/index.html` served; `sched_panel_static_shadow` (`schedules.json:61-70`, 15m, home) runs the zero-LLM canary into `panel_static_v2.jsonl` without changing responses (`panel_shadow.py:3-19`, `docs/behaviour-contract.md:757-787`).
- No flag key in `system/config/org.json`; routers read process env. `AGENTS_METRICS_V2` (`metrics_router.py:30-40`) is separate/default-off, see [`docs/rewrite-switch-metrics-v2-runbook.md`](rewrite-switch-metrics-v2-runbook.md); canary `metrics_v2.jsonl` 20/20 `matched=true` `flag=off` since 10:45:35Z.

## 2. Prerequisites

1. **Full host-day soak green.** `sched_track4_soak_verify` fires 2026-12-25T09:17Z (`schedules.json:81-95`) and reports to `main`: flags still `shadow`,
   config/freeze hashes unchanged, each log over `ts >= Tfix` non-empty, every row `matched=true`, zero `error`, full-window coverage, panel canary rate.
   Any `matched=false`, `error`, missing log or short window is FAIL; rows before Tfix (guard-v2 regression 03:54:44Z..Tfix) are excluded. Re-check:
   ```bash
   cat runtime/usage/shadow/track4_soak.window.json
   grep "supervisor started" runtime/logs/supervisor.log | tail -3
   python3 - <<'PY'
   import json, pathlib
   T = "2026-12-24T09:04:48Z"
   for s in ("guard_engine_v2", "prompt_builder_v2", "runner_stages_v2"):
       rows = [json.loads(l) for l in pathlib.Path(f"runtime/usage/shadow/{s}.jsonl").read_text().splitlines() if l.strip()]
       w = [r for r in rows if r.get("ts", "") >= T]; bad = [r for r in w if r.get("matched") is not True or r.get("error")]
       print(s, "window_rows", len(w), "bad", len(bad), "first", w[0].get("ts") if w else None, "last", w[-1].get("ts") if w else None)
   PY
   ```
   Panel host-day: first `aa701db` row 01:16:24Z to 2026-12-25T01:16:24Z; `sched_panel_static_soak_verify` reports 2026-12-25T01:30Z; require `panel_static_v2.jsonl` rows `matched=true`, `differences=[]`, `flag=off` (58/58 at 15:37Z).
2. **Phase 5 merged.** `git merge-base --is-ancestor ae4f102 HEAD` (PR #1578).
3. **Tests pass.** `python3 -m unittest system.tests.test_guard_engine_v2 system.tests.test_prompt_builder_v2 system.tests.test_runner_stages_v2 system.tests.test_panel_shadow system.tests.test_web_panel_static system.tests.test_panel_split -v`;
   `./agentsctl config --json` (`ok=true`, `unread=0`).
4. **Config/env state.** `copilot.env` mode 600, lines 37-39 exactly `shadow`, no `AGENTS_PANEL_STATIC_V2` line; no flag key in `org.json`; no shell/unit
   override; `rewrite.freeze` stays `active=true; mode=rewrite-slices; resume=Track 4`. Only a host operator may edit `copilot.env` (`org/WORKFLOWS.md:200-202`);
   agents queue a restart, never restart the supervisor (`README.md:168-170`).

## 3. Flip steps and restart

1. **Operator edit** `/home/user/projects/agents/copilot.env` (never committed): lines 37-39 to `on`; add `AGENTS_PANEL_STATIC_V2=on` only after the panel
   canary is green (`AGENTS_GUARD_ENGINE_V2=on`, `AGENTS_PROMPT_BUILDER_V2=on`, `AGENTS_RUNNER_STAGES_V2=on`, `AGENTS_PANEL_STATIC_V2=on`).
2. **Restart so systemd reloads the env** (`agentsctl.service` and web unit set `EnvironmentFile=.../copilot.env`). From an agent run:
   ```bash
   ./agentsctl restart request --reason "Track 4 flags on" --by ops && ./agentsctl restart pending
   ```
   `restart pending` exits 1 with `no restart requested` when none is queued and 0 when queued (`cli.py:9911-9932`); exit 1 is not a failure.
   `restart status` exits 0 running, 1 stopped, 3 when state starts with `unknown` (`unknown_due_to_sandbox`; `cli.py:9917-9921`, `restart.py:242-267`).
   Operator may run `./agentsctl restart` or `systemctl --user restart agentsctl.service agentsctl-web.service`; confirm a new
   `supervisor started: pid=…, build=<sha>` line (`README.md:175-176`) and running status.
3. **Verify file, units, live env and behaviour.**
   - File: `grep -nE '^AGENTS_(GUARD_ENGINE_V2|PROMPT_BUILDER_V2|RUNNER_STAGES_V2|PANEL_STATIC_V2)=' copilot.env`.
   - **Operator-host-only live env**: sandbox hides the systemd user bus and `/proc/<pid>/environ`; `runtime/process.json` and `runtime/web.json` give pid/build only.
     Check both installed web units first (`~/.config/systemd/user/agentsctl-web.service:20` = `0.0.0.0:8787`, live per `runtime/web.json`; `agentsctl-web.user.service:20` = `127.0.0.1:8787`):
     ```bash
     systemctl --user is-active agentsctl.service agentsctl-web.service agentsctl-web.user.service
     cat runtime/web.json   # host 0.0.0.0:8787 => agentsctl-web.service is the live one
     for u in agentsctl.service agentsctl-web.service; do
       pid=$(systemctl --user show -p MainPID --value "$u"); echo "== $u $pid"
       tr '\0' '\n' < "/proc/$pid/environ" | grep -E '^AGENTS_(GUARD_ENGINE_V2|PROMPT_BUILDER_V2|RUNNER_STAGES_V2|PANEL_STATIC_V2)='
     done
     ```
   - Shadow-log stop: capture before the next run/tool call and after; `sha256sum` if rows may be rewritten (`on` must leave counts unchanged):
     ```bash
     wc -l runtime/usage/shadow/{guard_engine_v2,prompt_builder_v2,runner_stages_v2}.jsonl
     sha256sum runtime/usage/shadow/{guard_engine_v2,prompt_builder_v2,runner_stages_v2}.jsonl
     ```
   - Panel: `curl -fsS http://127.0.0.1:8787/ | grep -q '/static/panel/panel-core.js'` (exit 0 in `on`); `curl -fsS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8787/static/panel/panel-core.js` returns `200`; no token on loopback (`web.py:4-7,138-140`).
   - Tests: `python3 -m unittest system.tests.test_guard_engine_v2 -v` (and `test_prompt_builder_v2`, `test_runner_stages_v2`).
4. **Record the start** (seven-day clock starts at observed live pid/build, not the file edit):
   ```bash
   ./agentsctl memory note "Track 4 flags live: <flag>=on at <ts>, pid=<pid> build=<sha>"
   ```

## 4. Rollback to shadow or off

1. Operator edits `copilot.env`: lines 37-39 back to `shadow` (`off` is valid but stops the shadow comparison log), and removes `AGENTS_PANEL_STATIC_V2` or sets `off`.
2. Queue/perform the same restart as 3.2. Expected: new `supervisor started`, `restart status` running (exit 0), live env `shadow`/`off`, shadow logs resume,
   legacy panel restored. No code revert or flag removal is needed.
3. Verify on the operator host using 3.3 (file/env grep; `wc -l`/`sha256sum` of the three shadow logs must grow after the next run/tool call):
   ```bash
   curl -fsS http://127.0.0.1:8787/ | grep -q '/static/panel/panel-core.js'; echo "root_grep=$?"  # expect 1
   curl -s -o /dev/null -w 'legacy_index=%{http_code}\n' http://127.0.0.1:8787/static/index.html  # expect 200
   curl -s -o /dev/null -w 'panel_asset=%{http_code}\n' http://127.0.0.1:8787/static/panel/panel-core.js  # expect 404
   ```
   `/static/index.html` 200 is the `off`/`shadow` expectation; with `on`, `/` serves the split shell and legacy index 404s (`docs/behaviour-contract.md:757-787`).
4. On-mode failures fall back to legacy (`prompt_router.py:107-158`, fallback `:134-147`; `runner_router.py:97-143`, fallback `:116-130`; adapter catch `guard-tool.py:572-575` with `_record_router_fallback` `:536-550`).

## 5. Seven-day clock and retirement eligibility

- Requires the replacement flag `on` seven consecutive days with green differential and host-day shadow done (`docs/rewrite-module-map.md:34-35`,
  `docs/rewrite-retirement-audit.md:93-108`). Record the live timestamp per flag with the 3.4 command; earliest eligibility = live + 7x24h.
  `AGENTS_PANEL_STATIC_V2` has no shadow mode, so its canary host-day evidence and flip timestamp go together.
- Only then does `ops` remove an old module and flag in a separate retirement PR (`docs/rewrite-retirement-audit.md:93-108`); the SI re-enable gate waits
  on the same conditions (`docs/rewrite-si-loop-readiness-audit.md:20-62`).

## 6. Differential harness refresh and gate

- `sched_corpus_refresh` (`system/config/schedules.json`, `0 7 * * mon` UTC, home) runs the zero-LLM `corpus-refresh` job into `runtime/corpus`, verifies the
  manifest and audits `corpus.refresh` (`system/agentsctl/corpus_refresh.py`).
- Gate: `./agentsctl corpus verify` verifies the manifest then runs guard (`guard-tool.py` vs `guard_rules.py`), prompt (`prompt_differential`) and result
  classifier differentials; exits non-zero on compared differences/unclassified. Missing, tampered, empty or stale manifest exits 2 (default staleness
  `window_days+1`, override `--max-age-days`/`--now`). Fresh manifest 2026-12-26T10:33Z: `f28dbb82910f9d3b0fb2df49b0e5ba8e8532a0d770a7d65cf3ad70987eb23972`, window
  2026-12-19T10:32Z..2026-12-26T10:33Z, counts guard 55,133 / prompt 2,263 / result 1,630, `./agentsctl corpus verify` 0 differences / 0 unclassified (2026-12-26T10:33Z; supersedes the 2026-12-24T06:15Z manifest `fa4d7d63...`; on-week refresh evidence and 2027-01-01 re-run commands in `docs/rewrite-track4-onweek-corpus-refresh-2026-12-26.md`).

## Limits and follow-ups

- Covers the four Track 4 static/v2 switches only; `AGENTS_METRICS_V2` has its own runbook in
  [`docs/rewrite-switch-metrics-v2-runbook.md`](rewrite-switch-metrics-v2-runbook.md), and `AGENTS_EXPANSION_PROFILE`/deferred D2 deletions keep their own
  conditions. No edit to `copilot.env`, `org.json`, `rewrite.freeze` or SI rows.
- `ops` executes switch/rollback on the host when green; `main` receives verdicts and flip timestamps; `reviewer` audits differentials at the retirement check.
