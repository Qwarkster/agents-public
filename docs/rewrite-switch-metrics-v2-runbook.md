# AGENTS_METRICS_V2 switch-on and rollback runbook

Status: current (refreshed 2026-12-28 against origin/main `c3c4991`), owner
`ops`, author `generalist`, 2026-12-24. Docs-only: this page flips no flag and
edits no code, `org.json`, `copilot.env`, `rewrite.freeze`, schedule or SI row.
Companion to `docs/rewrite-switch-runbook.md` (the four static/v2 Track 4
switches).

Summary: `AGENTS_METRICS_V2` is `on` since 2026-12-25T12:53:32Z (live
2026-12-25T13:04:05Z, `copilot.env:41`) after the green 2026-12-25T11:15Z
`sched_metrics_v2_shadow` host-day verdict (99/99, 97/97 slots). Keep it `on`
for one week with a green comparison before any retirement; earliest retirement
is 2027-01-01T13:04:05Z. The pre-switch prerequisites and the flip/rollback
steps below remain as the record.

## 1. Flag, router and current state

| Item | Value |
|---|---|
| Flag / modes | `AGENTS_METRICS_V2`, `off` (default) / `shadow` / `on`; unset or malformed values normalize to `off` (`metrics_router.py:42-52`) |
| Current env | `AGENTS_METRICS_V2=on` at `/home/user/projects/agents/copilot.env:41` (host-local, not committed; flipped 2026-12-25T12:53:32Z, live 13:04:05Z); no `org.json` key |
| Router | `metrics_router.py:99-137` (`decide`) and `:140-154` (`snapshot`); `on` calls `metrics_v2.snapshot` and falls back to legacy on exception (`:111-121`) |
| Callers | `./agentsctl metrics` (`cli.py:9360-9384`); panel `/api/metrics` and `/metrics` (`web.py:749-754`, `_metrics` `web.py:1011-1020`) |
| Shadow canary | `sched_metrics_v2_shadow` (`system/config/schedules.json:83-91`, job `metrics-v2-shadow`, every 15m, home, PR #1601 `53dca90`); code `metrics_shadow.py:140-253` (`build_record` `:140-204`, `run` `:205-253`) |
| Canary log | `runtime/usage/shadow/metrics_v2.jsonl`, keys-and-hashes only (digests, byte sizes, `changed_blocks`, `matched`, `error`, `check`, `flag`, `ts`) |
| Window | host-day 2026-12-24T10:45:35Z..2026-12-25T10:45:35Z from the first live scheduled row (`runtime/usage/shadow/metrics_v2.window.json`); the 2026-12-24T05:30:09Z row is pre-schedule and excluded |
| Soak verdict | one-shot `sched_metrics_v2_soak_verify` (`system/config/schedules.json:123-136`, cron `15 11 25 12 *` UTC, 2026-12-25T11:15Z), added by ops slice `msg_17981188289176c8fa9` (PR #1608); reports to `main` |
| Old modules | `system/agentsctl/cli.py` and `system/agentsctl/metrics.py` stay live until retirement (`docs/rewrite-retirement-audit.md:80-81`, sec 3 `:96-112`) |
| Contract | `docs/behaviour-contract.md:645-681` (CLI/metrics v2), `:836-843` (panel reads the same views) |

At 2026-12-24T13:31Z the canary had 12 `matched=true` rows, 0 `matched=false`, 0
errors since 2026-12-24T10:45:35Z (`docs/rewrite-retirement-audit.md:53`; the
pre-flip baseline; post-flip rows carry `flag=on` `matched=true`).
Router `shadow` mode writes one row per metrics call (`metrics_router.py:122-137`);
the scheduled canary writes its rows regardless of flag, stamping the current
mode in the row (`metrics_shadow.py:201,233`; `run` `:205-253`).

## 2. Prerequisites (pre-flip record; the flip landed 2026-12-25T12:53:32Z)

1. **Pre-flip state: `AGENTS_METRICS_V2` was unset/off in `copilot.env` until
   the 2026-12-25T12:53:32Z flip; it is now `on` at `copilot.env:41`.** Confirm
   the current state:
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
   retirement, so the earliest retirement is 2027-01-01T13:04:05Z after a flip
   on 2026-12-25 (`docs/rewrite-retirement-audit.md:103-112`). Old `cli.py` and
   `metrics.py` stay live until that retirement PR.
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
   redirects into `copilot.env` are denied (`org/WORKFLOWS.md:201-203`); an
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
   through `metrics_v2.snapshot` (`metrics_router.py:111-113`); a v2 exception
   silently falls back to legacy, so also run `system.tests.test_metrics_v2` and
   confirm the payload shape is unchanged. Record flip timestamp, new pid/build
   and output in the run journal.
5. **Watch the log.** In `on` mode the router no longer appends per-call shadow
   rows (`metrics_router.py:111-113` returns before the shadow write at
   `:122-137`). `sched_metrics_v2_shadow` still appends 15m dual-compute rows
   tagged `flag:"on"` (`metrics_shadow.py:201,233`); that stream is the one-week
   comparison evidence, so expect the file to grow from the canary only.

## 4. Rollback to off (or shadow)

1. Operator edits `copilot.env`: set `AGENTS_METRICS_V2=off`, set `shadow`, or
   remove the line. All are valid; a malformed value normalizes to `off`
   (`metrics_router.py:42-52`). Use `shadow` only if per-call comparison rows
   are wanted again.
2. Queue or perform the same restart as step 3.2; the supervisor drains and the
   panel restarts.
3. Verify: new `supervisor started` line, `restart status` running, live env
   shows `off`/`shadow`/absent, and `./agentsctl metrics` plus `/api/metrics`
   and `/metrics` return the legacy payload (`metrics_router.py:109-110`). New
   canary rows then carry `flag:"off"` (or `"shadow"`); `shadow` also resumes
   per-call comparison rows (`:122-137`).
4. On-mode failures already fall back to legacy inside the router
   (`metrics_router.py:111-121`); rollback is still the flag edit plus restart.
   No code revert or flag removal is needed; old files stay until retirement.

## 5. Never touch and limits

This flip or its rollback must not edit `system/config/org.json`, any schedule
in `system/config/schedules.json`, `rewrite.freeze`, or SI rows. No `org.json`
key exists or is added; the router is the only flag reader and reads the process
environment. Both rows are enabled at origin/main `c3c4991`: the one-shot
`sched_metrics_v2_soak_verify` (`schedules.json:123-136`) is the historical
2026-12-25T11:15Z record, and the 15m `sched_metrics_v2_shadow` canary
(`schedules.json:83-91`) stays enabled through the 2027-01-01T13:04:05Z gate
and retires post-gate with its legacy baseline (audit sec 4 canary retirement
decision list).

This page covers `AGENTS_METRICS_V2` only; the four static/v2 switches are in
`docs/rewrite-switch-runbook.md`, while `AGENTS_EXPANSION_PROFILE` and the
deferred D2 module deletions keep their own conditions. Follow-up: `ops` executes
the flip or rollback only after the 2026-12-25T11:15Z green verdict; `main`
receives the verdict and flip timestamp; `reviewer` audits parity at the
2027-01-01 retirement check.
