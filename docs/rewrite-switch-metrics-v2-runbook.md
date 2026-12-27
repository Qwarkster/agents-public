# AGENTS_METRICS_V2 switch-on and rollback runbook

Status: current, owner `ops`, author `generalist`, 2026-12-24. Docs-only: this
page flips no flag and edits no code, `org.json`, `copilot.env`,
`rewrite.freeze`, schedule or SI row. Companion to
`docs/rewrite-switch-runbook.md` (the four static/v2 Track 4 switches).

Summary: `AGENTS_METRICS_V2` stays unset/off until the `sched_metrics_v2_shadow`
canary host-day verdict at 2026-12-25T11:15Z is green; then only a host operator
may add `AGENTS_METRICS_V2=on` to `copilot.env` and queue a restart. Keep it `on`
for one week with a green comparison before any retirement, so the earliest
retirement is 2027-01-01 if flipped on 2026-12-25 after the verdict.

## 1. Flag, router and current state

| Item | Value |
|---|---|
| Flag / modes | `AGENTS_METRICS_V2`, `off` (default) / `shadow` / `on`; unset or malformed values normalize to `off` (`metrics_router.py:30-50`) |
| Current env | absent from `/home/user/projects/agents/copilot.env` (host-local, not committed), so `off`; no `org.json` key |
| Router | `metrics_router.py:97-129`; `on` calls `metrics_v2.snapshot` and falls back to legacy on exception (`:109-113`) |
| Callers | `./agentsctl metrics` (`cli.py:9054-9074`); panel `/api/metrics` and `/metrics` (`web.py:642-647`, `_metrics` `web.py:895-904`) |
| Shadow canary | `sched_metrics_v2_shadow` (`system/config/schedules.json:70-79`, job `metrics-v2-shadow`, every 15m, home, PR #1601 `53dca90`); code `metrics_shadow.py:1-27` |
| Canary log | `runtime/usage/shadow/metrics_v2.jsonl`, keys-and-hashes only (digests, byte sizes, `changed_blocks`, `matched`, `error`, `check`, `flag`, `ts`) |
| Window | host-day 2026-12-24T10:45:35Z..2026-12-25T10:45:35Z from the first live scheduled row (`runtime/usage/shadow/metrics_v2.window.json`); the 2026-12-24T05:30:09Z row is pre-schedule and excluded |
| Soak verdict | one-shot `sched_metrics_v2_soak_verify` (`system/config/schedules.json:110-124`, cron `15 11 25 12 *` UTC, 2026-12-25T11:15Z), added by ops slice `msg_17981188289176c8fa9` (PR #1608); reports to `main` |
| Old modules | `system/agentsctl/cli.py` and `system/agentsctl/metrics.py` stay live until retirement (`docs/rewrite-retirement-audit.md:75-76`, sec 3 `:91-108`) |
| Contract | `docs/behaviour-contract.md:568-595` (CLI/metrics v2), `:751-756` (panel reads the same views) |

At 2026-12-24T13:31Z the canary had 12 `matched=true` rows, 0 `matched=false`, 0
errors since 2026-12-24T10:45:35Z (`docs/rewrite-retirement-audit.md:48`).
Router `shadow` mode writes one row per metrics call (`metrics_router.py:114-129`);
the scheduled canary writes its rows regardless of flag (`metrics_shadow.py:81-115`).

## 2. Prerequisites (all must hold before the edit)

1. **`AGENTS_METRICS_V2` stays unset/off in `copilot.env`.** Confirm:
   `grep -n '^AGENTS_METRICS_V2=' /home/user/projects/agents/copilot.env || echo "unset (off)"`.
2. **Canary host-day green.** `sched_metrics_v2_soak_verify` fires
   2026-12-25T11:15Z and reports to `main`; require 0 `matched=false`, 0 `error`,
   empty `changed_blocks`, and full 15m coverage over `ts >= 2026-12-24T10:45:35Z`
   (missing, empty, unmatched, error or a cadence gap is FAIL). Re-check:
   ```bash
   python3 - <<'PY'
   import json, pathlib
   rows = [json.loads(l) for l in pathlib.Path("runtime/usage/shadow/metrics_v2.jsonl").read_text().splitlines() if l.strip()]
   win = [r for r in rows if r.get("ts", "") >= "2026-12-24T10:45:35Z"]
   bad = [r for r in win if r.get("matched") is not True or r.get("error")]
   print("window_rows", len(win), "bad", len(bad))
   PY
   ```
3. **No flip before the verdict.** After a green verdict the earliest legal flip
   is 2026-12-25T11:15Z; one week `on` with a green comparison is required before
   retirement, so the earliest retirement is 2027-01-01 if flipped on 2026-12-25
   (`docs/rewrite-retirement-audit.md:104-107`). Old `cli.py` and `metrics.py`
   stay live until that retirement PR.
4. **Tests and config.**
   ```bash
   python3 -m unittest system.tests.test_metrics_v2 -v
   ./agentsctl config --json   # expect ok=true, unread=0
   ```
   `copilot.env` is host-local and `chmod 600`; no shell/unit override of
   `AGENTS_METRICS_V2`; `rewrite.freeze` stays `active=true;
   mode=rewrite-slices; resume=Track 4`.

## 3. Flip steps and restart

1. **Operator edit only** `/home/user/projects/agents/copilot.env` (never
   committed): append `AGENTS_METRICS_V2=on`, mode 0600. Agent writes and shell
   redirects into `copilot.env` are denied (`org/WORKFLOWS.md:200-202`); an
   agent queues the restart instead (`README.md:168-170`).
2. **Queue a restart so both units reload the environment.** Both
   `agentsctl.service` and `agentsctl-web.service` use
   `EnvironmentFile=/home/user/projects/agents/copilot.env`; edits take effect
   only at process start (`docs/rewrite-switch-runbook.md` sec 3.2).
   ```bash
   ./agentsctl restart request --reason "metrics v2 on" --by ops
   ./agentsctl restart pending
   ```
   Confirm a new `supervisor started: pid=..., build=<sha>` line in
   `runtime/logs/supervisor.log` and `./agentsctl restart status` exits 0.
3. **Verify live env in `/proc/<pid>/environ`** for both units:
   ```bash
   for u in agentsctl.service agentsctl-web.service; do
     pid=$(systemctl --user show -p MainPID --value "$u")
     echo "== $u $pid"
     tr '\0' '\n' < "/proc/$pid/environ" | grep '^AGENTS_METRICS_V2='
   done
   ```
   Each must print `AGENTS_METRICS_V2=on`.
4. **Verify the three read paths answer from v2.** Run
   `./agentsctl metrics --format json > /dev/null`,
   `curl -fsS http://127.0.0.1:8787/api/metrics > /dev/null` and
   `curl -fsS http://127.0.0.1:8787/metrics | head -3`. `on` routes all three
   through `metrics_v2.snapshot` (`metrics_router.py:109-113`); a v2 exception
   silently falls back to legacy, so also run `system.tests.test_metrics_v2` and
   confirm the payload shape is unchanged. Record flip timestamp, new pid/build
   and output in the run journal.
5. **Watch the log.** In `on` mode the router no longer appends per-call shadow
   rows (`metrics_router.py:109-113` returns before the write at `:121-128`).
   `sched_metrics_v2_shadow` still appends 15m dual-compute rows tagged
   `flag:"on"` (`metrics_shadow.py:76-77,102`); that stream is the one-week
   comparison evidence, so expect the file to grow from the canary only.

## 4. Rollback to off (or shadow)

1. Operator edits `copilot.env`: set `AGENTS_METRICS_V2=off`, set `shadow`, or
   remove the line. All are valid; a malformed value normalizes to `off`
   (`metrics_router.py:40-50`). Use `shadow` only if per-call comparison rows
   are wanted again.
2. Queue or perform the same restart as step 3.2; the supervisor drains and the
   panel restarts.
3. Verify: new `supervisor started` line, `restart status` running, live env
   shows `off`/`shadow`/absent, and `./agentsctl metrics` plus `/api/metrics`
   and `/metrics` return the legacy payload (`metrics_router.py:107-108`). New
   canary rows then carry `flag:"off"` (or `"shadow"`); `shadow` also resumes
   per-call comparison rows (`:114-129`).
4. On-mode failures already fall back to legacy inside the router
   (`metrics_router.py:109-113`); rollback is still the flag edit plus restart.
   No code revert or flag removal is needed; old files stay until retirement.

## 5. Never touch and limits

This flip or its rollback must not edit `system/config/org.json`, any schedule
in `system/config/schedules.json`, `rewrite.freeze`, or SI rows. No `org.json`
key exists or is added; the router is the only flag reader and reads the process
environment. `sched_metrics_v2_soak_verify` and `sched_metrics_v2_shadow` stay
enabled as the evidence stream.

This page covers `AGENTS_METRICS_V2` only; the four static/v2 switches are in
`docs/rewrite-switch-runbook.md`, while `AGENTS_EXPANSION_PROFILE` and the
deferred D2 module deletions keep their own conditions. Follow-up: `ops` executes
the flip or rollback only after the 2026-12-25T11:15Z green verdict; `main`
receives the verdict and flip timestamp; `reviewer` audits parity at the
2027-01-01 retirement check.
