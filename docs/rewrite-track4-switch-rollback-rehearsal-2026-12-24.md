# Track 4 switch/rollback rehearsal: four v2 router flags

Status: current, owner `ops`, author `ops`, 2026-12-24. Docs-only and read-only:
this page flips no flag and edits no `copilot.env`, `system/config/org.json`,
`system/config/schedules.json`, `rewrite.freeze` or SI row; no restart was
queued or performed. Rehearsal base: branch `agent/ops/switch-rollback-rehearsal`
at origin/main `8851fa1`; live host build `1c8c68f` (supervisor pid 832673,
web pid 832675).

Summary: command-by-command rehearsal at 2026-12-24T18:42-18:52Z against
`docs/rewrite-switch-runbook.md:107-171` and
`docs/behaviour-contract.md:184-256,311-405,407-489,729-792` at base `8851fa1`
(current HEAD: runbook `:47-95`; contract `:200-285,331-445,446-566,815-900`). Baseline checks
PASS (hashes, flags, freeze, 64 router/panel tests, 0 bad shadow rows in the
partial windows), and the current `shadow`/`off` state already matches the
rollback target. No flip step is executable yet: the panel 01:30Z, soak 09:17Z
and metrics-v2 11:15Z verdicts are PENDING, and operator-only env edits plus
live-env/unit checks are not executable from an agent sandbox.

## 1. Baseline and freeze verification

| Check | Command | Result (UTC) | Status |
|---|---|---|---|
| `copilot.env` hash | `sha256sum copilot.env` | `259269dd9770f4f0e3c3f854c88b731136337ce4abcaa65156f2a49e02519694` at 18:51:57Z | PASS |
| `org.json` hash | `sha256sum system/config/org.json` | `6c5d01c70097b7454a0fc4581730b068972d973d5ed0db4bc21b7a0e0abce1d8` at 18:51:57Z | PASS |
| schedules hash | `sha256sum system/config/schedules.json` | `4f6d98f6fc297115c107fcc91ebea7f6ec8f051e80130e1c36d82f41a56b24a6` at 18:51:57Z | PASS |
| `rewrite.freeze` | `./agentsctl memory page --key rewrite.freeze --max-chars 500` | `active=true; decision=rewrite.option-c-scope-and-freeze-2026-12-22; since=2026-12-22; mode=rewrite-slices; resume=Track 4` at 18:51:58Z | PASS |
| flag lines | `grep -nE '^AGENTS_(GUARD_ENGINE_V2\|PROMPT_BUILDER_V2\|RUNNER_STAGES_V2\|PANEL_STATIC_V2)=' copilot.env` | `37=shadow`, `38=shadow`, `39=shadow`; no panel line at 18:51:57Z | PASS |
| no flag key in org.json | `grep -nE 'AGENTS_(GUARD_ENGINE_V2\|PROMPT_BUILDER_V2\|RUNNER_STAGES_V2\|PANEL_STATIC_V2)' system/config/org.json` | exit 1, no match at 18:42Z | PASS |
| env file mode | `ls -l copilot.env` | `-rw-------` (600) at 18:42Z | PASS |
| phase 5 ancestor | `git merge-base --is-ancestor ae4f102 HEAD` | exit 0 at 18:42Z | PASS |
| unit wiring | `grep -nE 'EnvironmentFile\|PartOf' ~/.config/systemd/user/agentsctl*.service`; `grep -nE 'AGENTS_(GUARD_ENGINE_V2\|PROMPT_BUILDER_V2\|RUNNER_STAGES_V2\|PANEL_STATIC_V2)' ~/.config/systemd/user/agentsctl*.service` | both units use `EnvironmentFile=.../copilot.env`; web has `PartOf=agentsctl.service`; no flag override or `.service.d` drop-in (exit 1, dirs absent) at 18:42Z | PASS |
| live build | `cat runtime/process.json`, `cat runtime/web.json`, `grep "supervisor started" runtime/logs/supervisor.log \| tail -3` | supervisor pid 832673 build `1c8c68f` 17:12:46Z (log 17:12:47Z); web pid 832675 `0.0.0.0:8787` 17:12:35Z at 18:48Z | PASS |
| systemd bus / proc | `systemctl --user is-active agentsctl.service agentsctl-web.service`; `ls /proc/832673/environ` | `Failed to connect to bus: No data available`; `/proc/832673/environ` absent at 18:42Z | FAIL (agent sandbox; operator host checks still required) |

## 2. Prerequisites (all gated or partial)

| Gate | Command | Result (UTC) | Status |
|---|---|---|---|
| guard soak (partial) | runbook sec 2.1 Python block (`docs/rewrite-switch-runbook.md:27-38`; at base `8851fa1`: `:65-77`) | window `ts>=2026-12-24T09:04:48Z`: 4,367/4,367 matched, 0 bad; first 09:05:23Z, last 18:42:55Z; total 8,235 at 18:42:56Z | PASS partial; verdict 09:17Z PENDING (window ends 09:04:48Z) |
| prompt soak (partial) | same block | 124/124 matched, 0 bad; first 09:04:57Z, last 18:38:19Z; total 223 at 18:42:56Z | PASS partial; verdict 09:17Z PENDING |
| runner soak (partial) | same block | 1,386/1,386 matched, 0 bad; first 09:04:52Z, last 18:38:16Z; total 2,521 at 18:42:56Z | PASS partial; verdict 09:17Z PENDING |
| panel canary | same Python block (`panel_static_v2.jsonl`, `ts>=2026-12-24T01:16:24Z`) | 70/70 matched, 0 bad, all `flag=off`; first 01:16:24Z, last 18:31:24Z; total 71 at 18:42:56Z | PASS partial; verdict 01:30Z PENDING (host-day ends 01:16:24Z) |
| metrics-v2 canary | same Python block (`metrics_v2.jsonl`, `ts>=2026-12-24T10:45:35Z`) | 32/32 matched, 0 bad; last 18:30:28Z at 18:42:56Z | PASS partial; verdict 11:15Z PENDING; separate runbook |
| router/panel tests | `python3 -m unittest system.tests.test_guard_engine_v2 system.tests.test_prompt_builder_v2 system.tests.test_runner_stages_v2 system.tests.test_panel_shadow system.tests.test_web_panel_static system.tests.test_panel_split -v` | 64 tests OK (`skipped=1`) at 18:51:57-18:52:06Z in worktree `8851fa1` | PASS |
| config audit | `./agentsctl config --json` | exit 0, `ok=true`, `unread=0` at 18:51Z | PASS |

## 3. Flip steps (runbook sec 3, `docs/rewrite-switch-runbook.md:47-81`; at base `8851fa1`: `:107-155`)

| Step | Exact command / action | Executable on home today | Rehearsal result (UTC) |
|---|---|---|---|
| 3.1 set 37-39 `on` | Operator edits `/home/user/projects/agents/copilot.env`: `AGENTS_GUARD_ENGINE_V2=on`, `AGENTS_PROMPT_BUILDER_V2=on`, `AGENTS_RUNNER_STAGES_V2=on` | Operator host only; agent write denied (`docs/behaviour-contract.md:241-243`, `docs/rewrite-switch-runbook.md:43-45`; at base `8851fa1`: contract `:221`, runbook `:102-105`) | PASS precondition (current shadow, hashes match at 18:51:57Z); NOT RUN, gated on 09:17Z verdict |
| 3.1 add panel `on` | Operator adds `AGENTS_PANEL_STATIC_V2=on` after line 39 | Operator host only; agent write denied | PASS precondition (line absent now); NOT RUN, gated on 01:30Z verdict |
| 3.2 queue restart | `./agentsctl restart request --reason "Track 4 flags on" --by ops` | CLI options `--reason`/`--by` exist (`--help`, 18:43Z); NOT RUN (would queue a restart; read-only rehearsal) | PASS precondition (`restart pending` reports none); NOT RUN, gated on verdicts + operator edit |
| 3.2 inspect queue | `./agentsctl restart pending` | Yes (agent run) | PASS at 18:48:27Z: exit 1, `no restart requested` (exit 1 = none queued; exit 0 = queued) |
| 3.2 restart proof | `grep "supervisor started" runtime/logs/supervisor.log \| tail -3` | Yes (agent run) | PASS at 18:42Z: last line 17:12:47Z pid 832673 build `1c8c68f`; no new start (expected, no restart) |
| 3.2 status check | `./agentsctl restart status` | Agent sandbox limited (systemd bus hidden); operator host yes | FAIL in agent sandbox at 18:48:27Z: exit 3, `unknown_due_to_sandbox`, pid 832673, requested False; operator host expects running/exit 0 after restart |
| 3.3 file env grep | `grep -nE '^AGENTS_(GUARD_ENGINE_V2\|PROMPT_BUILDER_V2\|RUNNER_STAGES_V2\|PANEL_STATIC_V2)=' copilot.env` | Yes (agent run) | PASS baseline at 18:51:57Z: three `shadow` lines, no panel line; on-state reading gated |
| 3.3 live env + unit PIDs | `for u in agentsctl.service agentsctl-web.service; do pid=$(systemctl --user show -p MainPID --value "$u"); echo "== $u $pid"; tr '\0' '\n' < "/proc/$pid/environ" \| grep -E '^AGENTS_(GUARD_ENGINE_V2\|PROMPT_BUILDER_V2\|RUNNER_STAGES_V2\|PANEL_STATIC_V2)='; done` | NO in agent sandbox (`systemctl` bus unavailable; `/proc/<pid>` hidden); operator host yes | FAIL in agent sandbox, NOT RUN; static unit wiring PASS; on-state gated on verdicts + restart |
| 3.3 guard behaviour | `python3 -m unittest system.tests.test_guard_engine_v2 -v`; log-stop check needs `wc -l runtime/usage/shadow/guard_engine_v2.jsonl` before/after tool calls | Yes (agent run) | Test PASS (64-test run 18:52Z); log currently 8,235 lines, last 18:42:55Z (still growing under shadow); on-state log-stop gated on 09:17Z |
| 3.3 prompt behaviour | `python3 -m unittest system.tests.test_prompt_builder_v2 -v`; `wc -l runtime/usage/shadow/prompt_builder_v2.jsonl` before/after next run | Yes (agent run) | Test PASS (18:52Z); log 223 lines, last 18:38:19Z (growing under shadow); on-state check gated on 09:17Z |
| 3.3 runner behaviour | `python3 -m unittest system.tests.test_runner_stages_v2 -v`; `wc -l runtime/usage/shadow/runner_stages_v2.jsonl` before/after next run | Yes (agent run) | Test PASS (18:52Z); log 2,521 lines, last 18:38:16Z (growing under shadow); on-state check gated on 09:17Z |
| 3.3 panel behaviour | `curl -fsS http://127.0.0.1:8787/ \| grep -q '/static/panel/panel-core.js'`; `curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8787/static/panel/panel-core.js` | Yes (agent run) | Unit tests PASS (18:52Z). On-checks at 18:51:57Z: grep exit 1, asset `404` (expected while `off`); on-state expected grep 0 and `200` gated on 01:30Z verdict |
| 3.4 record start | `./agentsctl memory note "Track 4 flags live: <flag>=on at <ts>, pid=<pid> build=<sha>"` (proposed; runbook gives no command) | Yes (agent run) | NOT RUN, gated on all verdicts + flipped supervisor; seven-day clock starts at observed live pid/build, not file edit (`docs/rewrite-switch-runbook.md:6,99-101`; at base `8851fa1`: `:172-182`) |

## 4. Rollback steps (runbook sec 4, `docs/rewrite-switch-runbook.md:83-95`; at base `8851fa1`: `:156-170`)

| Step | Exact command / action | Executable on home today | Rehearsal result (UTC) |
|---|---|---|---|
| 4.1 restore shadow/off | Operator edits lines 37-39 back to `shadow` and removes `AGENTS_PANEL_STATIC_V2` (or sets `off`) | Operator host only; agent write denied | PASS precondition: current state is already lines 37-39 `shadow` + panel absent; hashes match at 18:51:57Z; NOT RUN (read-only) |
| 4.2 restart queue/status | Same `./agentsctl restart request ...` / `pending` / `status` as 3.2 | Same as 3.2 | `pending` PASS (exit 1 none at 18:48:27Z); `status` FAIL in agent sandbox (exit 3, unknown); NOT RUN, no verdict gate |
| 4.2 shadow logs resume | `wc -l runtime/usage/shadow/{guard_engine_v2,prompt_builder_v2,runner_stages_v2}.jsonl` before/after next run | Yes (agent run) | PASS current baseline at 18:42:56Z: all three logs actively growing (last rows 18:42:55Z / 18:38:19Z / 18:38:16Z); resume check operator-host after rollback |
| 4.2 legacy panel restored | `curl -fsS http://127.0.0.1:8787/ \| grep -q '/static/panel/panel-core.js'` (expect exit 1); `curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8787/static/index.html` (expect 200) | Yes (agent run) | PASS at 18:51:57Z: root grep exit 1, legacy index `200`; `/static/panel/panel-core.js` `404` (matches `docs/behaviour-contract.md:848-870`; at base `8851fa1`: `:757-766`) |
| 4.3 on-mode fallback in code | Static inspection at the 2026-12-24 base `8851fa1` (historical pre-split anchors: `prompt_router.py:131-134`, `runner_router.py:117-118`, `guard-tool.py:2384-2386`); current HEAD: `prompt_router.py:107-158` (fallback `:134-147`), `runner_router.py:97-143` (fallback `:116-130`), adapter catch `guard-tool.py:572-575` (rule engine `guard_rules.py:2576-2644`; guard router fallback `guard_router.py:91-102`) | Yes (read-only) | PASS static check 18:50Z: exception paths return legacy prompt/decision |

## 5. Verdict gates and exact eligible flip set

| Verdict schedule (`system/config/schedules.json:92-136`; at base `8851fa1`: `:81-124`) | Fires (UTC) | Status | Gates |
|---|---|---|---|
| `sched_panel_static_soak_verify` | 2026-12-25T01:30Z | PENDING | `AGENTS_PANEL_STATIC_V2` |
| `sched_track4_soak_verify` | 2026-12-25T09:17Z | PENDING | `AGENTS_GUARD_ENGINE_V2`, `AGENTS_PROMPT_BUILDER_V2`, `AGENTS_RUNNER_STAGES_V2` |
| `sched_metrics_v2_soak_verify` | 2026-12-25T11:15Z | PENDING | `AGENTS_METRICS_V2` (phase 5, separate runbook) |

The four-flag Track 4 flip set becomes eligible only after the panel and soak
verdicts are PASS (and human/operator approval):

```text
AGENTS_GUARD_ENGINE_V2=on
AGENTS_PROMPT_BUILDER_V2=on
AGENTS_RUNNER_STAGES_V2=on
AGENTS_PANEL_STATIC_V2=on
```

If `main` holds one combined flip until all three verdicts are PASS, the
combined eligible set adds the phase 5 line `AGENTS_METRICS_V2=on` (metrics-v2
runbook; 11:15Z verdict). Earliest retirement clock is live timestamp + 7x24h
(`docs/rewrite-switch-runbook.md:97-103`; at base `8851fa1`: `:172-186`); no retirement PR is eligible now.

## 6. Runbook gaps and corrections

1. Shadow-log stop/resume has no command (`docs/rewrite-switch-runbook.md:71-75`;
   at base `8851fa1`: `:143-144`, `:163`): capture `wc -l runtime/usage/shadow/<stage>.jsonl` before and after
   the next run/tool call; use `sha256sum` if rows may be rewritten.
2. Exit codes are unstated (`docs/rewrite-switch-runbook.md:52-56`; at base `8851fa1`: `:123-133`):
   `restart pending` exits 1 with `no restart requested` when none is queued and
   0 when one is queued (verified 18:48:27Z); `restart status` exits 3 when the
   state is `unknown_due_to_sandbox`. Document expected codes so scripts do not
   treat "none pre-queued" as a failure.
3. The live-env loop (`docs/rewrite-switch-runbook.md:61-70`; at base `8851fa1`: `:137-141`) needs the host
   systemd user bus and readable `/proc/<pid>/environ`; from the agent sandbox it
   fails (`Failed to connect to bus`; `/proc/832673/environ` absent). Mark it
   operator-host-only. `runtime/process.json` and `runtime/web.json` give pid and
   build from the sandbox, but not the live environment.
4. Two web units are installed: `agentsctl-web.service` (`0.0.0.0:8787`) and
   `agentsctl-web.user.service` (`127.0.0.1:8787`). Current `runtime/web.json`
   host `0.0.0.0:8787`, pid 832675 confirms `agentsctl-web.service`; add an
   explicit active-unit check before the `systemctl --user show` loop
   (`docs/rewrite-switch-runbook.md:62-64`; at base `8851fa1`: `:118-120,137-138`).
5. Rollback sec 4 gives prose edits but no verification commands
   (`docs/rewrite-switch-runbook.md:83-95`; at base `8851fa1`: `:156-166`): reuse the sec 3.3 file/env checks
   and the legacy panel checks above. State explicitly that `/static/index.html`
   returning 200 is the `off`/`shadow` expectation; with `on` the split shell
   serves `/` and legacy index 404s (`docs/behaviour-contract.md:848-895`; at base `8851fa1`: `:757-787`).
6. No command is given to record the flip start (`docs/rewrite-switch-runbook.md:78-81`; at base `8851fa1`: `:153-154`);
   add the `./agentsctl memory note "Track 4 flags live ..."` form above.

## Limits and follow-ups

- This rehearsal is read-only: no operator edit, restart request, flag flip or
  on-state behaviour was executed. Re-run the on-state checks after the operator
  flip and record each live timestamp; verdicts must be green first.
- The WordCraft/PDFCraft recipe `creators/recipes/report_pdf` named by the ops
  report contract is not present in this checkout, so the deliverable is this
  committed markdown page and its PR (non-PDF reason: recipe absent).
