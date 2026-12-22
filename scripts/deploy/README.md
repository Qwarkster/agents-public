# Deploy: what User runs once per host

Stage 2 is a one-time change per machine (home and office), not part of each
deploy. You run it once, after Stage 1 has produced at least one release.

## 1. Prerequisites (run in this order)

From the checkout root on `main`:

1. `git pull --ff-only` — release and activate only accept commits reachable
   from `origin/main`.
2. `./agentsctl deploy release` — exports the tracked tree at `HEAD` into
   `runtime/releases/<sha>/`. **Mandatory:** without a release the setup script
   exits 3 with `Run ./agentsctl deploy release first, then re-run this script.`
   The command also refuses any ref outside `origin/main`. Re-run it after
   every `git pull` so the release sha matches `HEAD`; otherwise the unit keeps
   executing the older snapshot.
3. `mkdir -p ~/.config/systemd/user` — the user-unit directory the script
   installs into.
4. `systemctl --user stop agentsctl.service` — stop the running unit before it
   is replaced; the script starts it again after installing the new unit.

## 2. Run it

With no arguments first (dry run, changes nothing):

```bash
scripts/deploy/host-stage2-setup.sh
```

If the output looks right, run the same command with `--apply`:

```bash
scripts/deploy/host-stage2-setup.sh --apply
```

No sudo. It only touches your user unit
(`~/.config/systemd/user/agentsctl.service`) and `runtime/releases/current`.

## 3. Verify

```bash
./agentsctl health
./agentsctl deploy status --json
```

`deploy status` should show `current -> <sha>` and `stage2_ready` true.

## 4. What you should see

The dry run prints `host: home (home-host)` or `host: office (office-host)`, the
checkout root, the release it would use, and the three rendered lines
(`WorkingDirectory`, `EnvironmentFile`, `ExecStart`). It ends with `DRY RUN` and
the `Undo if applied:` line you would get after a real run.

The `--apply` run backs up the unit to
`runtime/deploy/units/agentsctl.user.service.<timestamp>`, installs the
rendered unit, reloads systemd, restarts, and polls `health --json` for up to a
minute. Success ends with:

```
DONE: unit now runs runtime/releases/current (<sha>); health ok.
Undo: cp '<backup>' '<unit>' && systemctl --user daemon-reload && systemctl --user restart agentsctl
```

The backup is created and verified before anything is changed; if it cannot be
created the script exits 5 with the live unit untouched. Every mutating step
(`ln`, `mv`, `install`, `cp -p` during restore) is checked. Any later failure
restores both the previous unit and `runtime/releases/current`, reloads,
restarts, re-checks health, and exits 5; it never prints `DONE` for a failed
run. If the restore itself cannot complete, it says so on stderr, prints the
manual `Undo:` line, and still exits 5 rather than deleting the live unit.

## 5. How to undo

Copy the one `Undo:` line printed at the end and run it. It puts the old unit
back, reloads and restarts. If `current` itself is broken, that line is still
the way back: the old unit executes the checkout directly.

## Notes

- The rendered unit pins `Environment=AGENTS_HOME=<checkout>`. The release tree
  supplies code via `PYTHONPATH`; the DB, logs, mail and release ledger stay in
  the checkout. Without that pin, `find_home()` resolves to the release tree and
  the supervisor silently starts on an empty database.
- The script refuses to run when `AGENTS_AGENT`, `AGENTS_AGENT_NAME`, `CI`,
  `COPILOT_AGENT_ID` or any `GITHUB_COPILOT_*` variable is set. That refusal has
  no override.
- After Stage 2, agents may use `./agentsctl deploy activate <sha>` and
  `./agentsctl deploy rollback`; both refuse until the unit points through
  `runtime/releases/current`.
- After the edit, `./agentsctl deploy status` should show
  `current: -> <sha>  stage2 ready`.

## Stage 3: apply a release on each host (human only)

`deploy apply` is the only command that releases, activates and health-gates in
one step. It is a **human-login-shell** action: run it yourself on the host, once
per host when that host should move to the current `origin/main`. Nothing to
install and no timer exists; agents, cron and systemd units are refused.

Prerequisite: Stage 2 is installed on that host
(`./agentsctl deploy status` shows `current: -> <sha>  stage2 ready`).

From the checkout root in a normal shell:

```bash
./agentsctl deploy apply            # release+activate origin/main, then gate
./agentsctl deploy apply <sha>      # only commits reachable from origin/main
./agentsctl deploy gate             # finish a deferred gate later
```

What apply does, in order: release the ref into `runtime/releases/<sha>/`, hold
`runtime/deploy/apply.lock` and the hourly update tick's lock for the whole
transaction, activate the release through `runtime/releases/current`, queue a
supervisor restart (the supervisor performs it between runs), then poll
`health --json` for up to `--timeout` seconds (default 180). A failed gate rolls
back to the retained previous-good release and exits non-zero. A passing apply
runs `deploy gc` (active and previous are always protected).

- **Guard.** Refused when `AGENTS_AGENT`, `AGENTS_AGENT_NAME`, `CI`,
  `COPILOT_AGENT_ID` or any `GITHUB_COPILOT_*` variable is set. There is no
  override; a terminal is *not* required (the TTY check was withdrawn in #644),
  so a normal non-interactive shell works, but do not wire it into cron or a
  unit.
- **Locked.** Refuses while another apply/rollback holds `apply.lock`, while the
  hourly update tick is running, while an unrelated supervisor restart is
  pending, or while a health gate from an earlier apply is still pending.
- **Deferred gate.** If a restart is still pending after activation, the gate is
  persisted as `deferred` (never a pass, never a rollback). Let the queue drain,
  then run `./agentsctl deploy gate`; the deferral expires after
  `AGENTS_DEPLOY_DEFER_MAX_SECONDS` (24h) and blocks the next apply until the
  active release is re-gated or rolled back.
- **Verify.** `./agentsctl deploy status` shows the last apply status and any
  pending/deferred gate; `./agentsctl health` proves the host is healthy.
- **Undo.** `./agentsctl deploy rollback` returns to the retained previous-good
  release only, or rerun `apply <previous-sha>`.

Roll out home first (`home-host`), confirm health, then run the same commands on
office. `--json` prints the full report; the exit code is non-zero on refusal or
a failed gate.

## Release rule (Stage 1)

Only commits reachable from `origin/main` may be released or activated.
`./agentsctl deploy release` refuses a ref outside `origin/main` (posting
`--help` runs candidate code with a scrubbed environment: no tokens, no
agent/CI markers), records `in_main` in `release.json`, and `activate` refuses
a release without that proof. Merge the branch first; then release.

## Stage 3: `deploy apply` (refused under an agent/CI environment)

After Stage 2, one foreground command releases a merged commit, activates it,
gates on health and rolls back automatically:

```bash
./agentsctl deploy apply            # origin/main (default)
./agentsctl deploy apply <sha>      # a ref reachable from origin/main
./agentsctl deploy apply --timeout 300 --json
```

`apply` (and `gate`/standalone `rollback`) refuses to start when `AGENTS_AGENT`,
`AGENTS_AGENT_NAME`, `CI`, `COPILOT_AGENT_ID` or any `GITHUB_COPILOT_*`
variable is set (the same environment gate as `host-stage2-setup.sh`; no
override). It also refuses a ref outside `origin/main`, refuses while another
health gate is pending or deferred, and refuses while a supervisor restart is
already pending.
It then runs, in order: `release`, `activate` (symlink swap plus a
queued supervisor restart), and the health gate. The gate runs `agentsctl
health --json` from the released tree with `AGENTS_HOME` pinned to the
checkout, and requires a supervisor start at or after the activation before it
trusts the result.

* Healthy release: `deploy apply: ok (ok)`.
* Unhealthy release: the retained previous release is activated again
  (`rolled_back: True`) and the command exits 1. `state.json` records the
  rejected sha as `last_gate.blocked` (shown by `deploy status`), and the
  auto-rollback keeps the *pre-apply* previous, so `deploy rollback` never
  rolls forward onto the rejected sha. `--no-rollback` keeps the bad release
  active. Rollback is code-only: it flips `runtime/releases/current` back and
  restarts, never touching data or the unit.
* Restart still queued after `--timeout`, or a restart request that appears
  after activation: the gate resolves to a **persisted deferred** state — never
  a pass, never a rollback and never a bare refusal. `apply.json` records
  `status:"deferred"` (plus `defer_reason`, `deferred_at`, `defer_expires_at`,
  `observed_new_pid`), the ledger row is `gate-deferred`, and `deploy status`
  renders the apply as **not passed**. A later human `./agentsctl deploy gate`
  finishes it and rolls back if the release never becomes healthy. The deferred
  state expires after `AGENTS_DEPLOY_DEFER_MAX_SECONDS` (default 24 h); nothing
  auto-rolls-back, `deploy status` then shows `deferred-expired`, and a new
  `apply` refuses until the active release is re-gated or rolled back.
* A standalone `./agentsctl deploy rollback` that moves `current` off the
  release a pending gate belongs to drops `pending_gate` and marks
  `apply.json` `status:"rolled-back"` (ledger row `gate-cleared`), so the stale
  deferred apply cannot block the next `apply`. `./agentsctl deploy gate` also
  refuses, and clears, a pending gate whose release is no longer the active
  release instead of recording a pass for it.
* Locking: `apply`, `gate` and standalone `rollback` hold
  `runtime/deploy/apply.lock` for the whole transaction, and `apply` also holds
  a non-blocking flock on the hourly update tick's `$AGENTS_TICK_STATE/tick.lock`
  (default `~/.local/state/agents-update/tick.lock`) from preflight through the
  gate and any rollback. The tick lock is re-verified immediately before
  activation; a held or replaced lock refuses before the live release changes.
* `./agentsctl deploy rollback` is refused under an agent/CI environment
  (`AGENTS_AGENT`/`AGENTS_AGENT_NAME`/`CI`/`COPILOT_AGENT_ID`/`GITHUB_COPILOT_*`)
  or while a live `apply`/`gate` holds `apply.lock`.

There is no timer, cron entry or agent path that applies a release. The hourly
`agentsctl-update.timer` only fast-forwards the checkout and queues a restart;
it never runs `apply`. `./agentsctl deploy status` shows a pending gate, a
`blocked:` sha after a gate failure, and the last apply (passed or not
passed). A successful `deploy apply` runs `deploy gc` (`DEFAULT_KEEP`, with the
active and previous releases always protected), so release trees do not
accumulate toward the 200 MB disk preflight.

Stage 3 prerequisite P1 is **not** in this change: `runtime/process.json`
(written by the supervisor at startup with the release sha, surfaced in
`health --json` and `tick.json`) lands first as a separate small PR. Until it
does, the gate proves a supervisor restart from the supervisor log rather than
`process.json.release`.
