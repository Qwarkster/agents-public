# system/deploy

Unit templates for the supervisor and the web panel. `./agentsctl init` renders
the web unit into `runtime/deploy/`; the unit systemd actually loads is the copy
installed under `~/.config/systemd/user/` (system-level units under
`/etc/systemd/system`).

| File | Role |
|---|---|
| `agentsctl.service` | system-level supervisor unit (`/etc/systemd/system`) |
| `agentsctl.user.service` | user supervisor unit (`systemctl --user`) |
| `agentsctl-web.user.service` | user web panel unit, bound to loopback by default |
| `agentsctl-update.timer` | user timer: hourly host-side update check (no agent run) |
| `agentsctl-update.service` | oneshot the timer runs: `agents-update-tick` |
| `agents-update-tick` | idle/apply/alert logic for the hourly check |
| `agentsctl-watchdog.service` | oneshot host-side crash-loop watchdog (`./agentsctl watchdog --json`) |
| `agentsctl-watchdog.timer` | user timer: crash-loop check every 60s |

The panel bind is not a template constant: the reviewed value is
`system/config/org.json` → `web.host` / `web.port` (default `127.0.0.1:8787`),
and `./agentsctl init` renders it. Nothing in this directory ships `0.0.0.0`.

## Hourly update check (pull-based)

Work merged on the shared remote does not announce itself, and a per-commit
notification would be noise. Each host pulls on a timer instead: a
`systemd --user` timer, not an agent run, so detection costs no worker slot.

| Piece | Value |
| --- | --- |
| Timer | `agentsctl-update.timer` — `OnCalendar=hourly`, `RandomizedDelaySec=120` |
| Runner | `agentsctl-update.service` (oneshot) → `~/.local/bin/agents-update-tick` |
| Log | `~/.local/state/agents-update/tick.log` (rotated at 256 KiB to `tick.log.1`) |
| Updater | `./agentsctl update --json` — fast-forward, release+activate, restart; never push/merge/reset |

Behaviour per tick:

1. **Restart pending** — `runtime/restart.request` already exists: the tick logs
   `idle restart-pending` and exits 0 without fetching, building, activating
   another release or queueing a second restart. The supervisor has stopped new
   dispatch and drains in-flight runs; a second activation would only move the
   release under it.
2. **Up to date** — one log line (`idle head=… branch=… origin/main=…`) and exit 0. No
   agent run, no mail, no memory write. If the activated release or the running
   build is behind HEAD, the tick repairs it (release + activation) before going idle.
3. **Behind, fast-forward possible** — applies the merge, runs `init`/`doctor`/
   `status`/`metrics`, exports the merged commit into a release
   (`deploy release`), activates it (`deploy activate`), and queues a supervisor
   restart plus the panel restart. The supervisor stops new dispatch immediately,
   lets in-flight runs finish normally (or reach their handoff point), and consumes
   the restart once none are active; it never SIGTERMs them to satisfy a time cap.
   A fast-forward alone only moves the checkout; the release step is what makes
   the supervisor import the new code. Hosts without the Stage 2 release unit keep
   the old behaviour (systemd runs the checkout) and log `release: skipped`.
3. **Cannot apply** — divergence, non-fast-forward, dirty tracked file outside
   agent memory, failed `init`/`doctor`, or no remote access: a task is enqueued
   to `ops` from `scheduler` with subject `[UPDATE] <host> agents-update failed:
   <reason>` and the captured output. The failure fingerprint is stored only
   after a successful enqueue, so an alert that cannot be delivered retries on
   the next tick instead of silencing the failure. The same failure stays quiet
   until the fingerprint changes, a tick succeeds, or `AGENTS_TICK_REALERT_S`
   (default 21600s / 6h) elapses. Each alert uses `update-fail-<fp>-<epoch>` as
   its idempotency key: `agentsctl send` dedupes a repeated key even when the
   earlier message was cancelled or already done, so the epoch suffix is what
   lets a recurring failure re-alert as a new task instead of matching the old
   message. A `queued restart not observed` variant covers
   "checkout moved but the running build did not" after a 90-minute grace window.
4. **Panel false negative** — `agentsctl update` can report `agentsctl-web.service
   restart left pid …` although the panel is healthy. The tick verifies the unit
   independently (`systemctl --user show agentsctl-web.service -p MainPID -p
   ActiveEnterTimestamp`) and only alerts when the unit is actually inactive.

Install on a host (units are copied; the script is a copy of the repo file, so
re-run the script line after changing it):

```bash
install -m 0755 system/deploy/agents-update-tick ~/.local/bin/agents-update-tick
install -m 0644 system/deploy/agentsctl-update.{service,timer} ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now agentsctl-update.timer
systemctl --user list-timers agentsctl-update.timer   # next/last run
```

Pause it with `systemctl --user disable --now agentsctl-update.timer` (manual
updates still work: `./agentsctl update`), and run one tick by hand with
`systemctl --user start agentsctl-update.service` or `agents-update-tick` — both
write the same log.

### Restoring host GitHub credentials (fetch failure)

Symptom: `~/.local/state/agents-update/tick.log` shows
`update: git fetch --prune origin main failed: fatal: could not read Username for
'https://github.com': No such device or address`, and the tick queues an
`[UPDATE] <host> agents-update failed` task. The timer runs without a tty, so
`./agentsctl update`'s HTTPS fetch needs a stored credential for the host user
(`gh auth setup-git` writes the helper into `~/.gitconfig`). Setting `GH_TOKEN`
only in a shell or in `copilot.env` does not reach
`agentsctl-update.service`, which has no `EnvironmentFile`.

This is a host/operator step, not an agent step: agent runs cannot open a
browser or paste tokens, and tokens must never be committed, messaged or
pasted into logs. On the host, as the user that owns the checkout:

```bash
gh auth status                         # confirm login; if logged out:
gh auth login --web                    # or: gh auth login --with-token < token-file
gh auth setup-git                      # configure credential.helper for https://github.com
git -C /home/user/projects/agents fetch --prune origin main   # must not prompt
systemctl --user start agentsctl-update.service               # optional: retry now
tail -n 5 ~/.local/state/agents-update/tick.log               # expect idle/applied
```

Do not run the tick as an interactive `git` session with embedded credentials in
the remote URL or `~/.git-credentials`; keep the credential in `gh` and let
`gh auth setup-git` supply it. A successful tick logs `idle`/`applied` and
removes `failure.fingerprint`, so the next real failure alerts fresh; the alert
key's epoch suffix means a previously cancelled alert does not swallow it.

## Crash-loop watchdog (bounded rollback)

`agentsctl-update.timer` moves the checkout forward, but it cannot help when the
supervisor is crash-looping before bootstrap: the updater and the supervisor's own
`selfcheck` both need a running process. `agentsctl-watchdog.timer` is the host-side
path for that state. It runs `./agentsctl watchdog --json` from the checkout (not
`runtime/releases/current`) once a minute and takes at most one bounded action.

| Evidence | Action |
| --- | --- |
| fresh `runtime/tick.json` within `AGENTS_WATCHDOG_TICK_MAX_S` (300s) | healthy; no action |
| `NRestarts` rises by `AGENTS_WATCHDOG_THRESHOLD` (3) within `AGENTS_WATCHDOG_WINDOW_S` (600s), `Result=start-limit-hit`, a `failed` unit with cumulative `NRestarts` ≥ threshold, or ≥3 recent tracebacks | crash loop |
| cause is checkout drift (`CheckoutDriftError`, blocked bootstrap repair) | `checkout_guard.recover`; if the checkout is already on `main` and current, start the unit instead of escalating; **not** a rollback (a code rollback cannot fix the shared checkout) |
| cause is invalid shared config | escalate; a rollback does not revert config |
| anything else, retained previous-good release, activation ≤ 6h old | `./agentsctl deploy rollback`, then `reset-failed` + `start` |
| loop survives that rollback, release is old, or no previous-good release | escalate once; never ping-pong releases |
| down without crash-loop evidence (`state: down`) for `AGENTS_WATCHDOG_DOWN_ALERT_S` (default 600s) | escalate once over direct SMTP (`watchdog:down:<cause>`); no rollback |

The service units also set `StartLimitIntervalSec=300` and `StartLimitBurst=5`, so
systemd stops an infinite respawn (5 starts in 5 minutes) instead of repeating it for
hours. The watchdog clears the start-limit state with `systemctl --user reset-failed`
before starting the unit after a successful repair/rollback.

Install on a host:

```bash
install -m 0644 system/deploy/agentsctl-watchdog.{service,timer} ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now agentsctl-watchdog.timer
systemctl --user list-timers agentsctl-watchdog.timer
journalctl --user -u agentsctl-watchdog.service -n 50 --no-pager
```

Run one check by hand with `./agentsctl watchdog` (`--dry-run` explains without
writing; `--json` is one object). Exit codes: 0 healthy/no action, 1 crash loop
remediated (or a dry run would remediate), 2 remediation failed/escalated, 3 probe
error. State lives in `runtime/watchdog.json`; each action raises one deduplicated
mail (`notifier.alert_once` with `direct=True`) and an audit row
(`watchdog.crashloop`). The watchdog sends SMTP first instead of queueing to the
outbox: the outbox is drained by the supervisor, which is exactly the process that
is down during a crash loop.

The 2026-11-30 outage is the reference failure: an untracked `pr1037gate/` clone
blocked the bootstrap repair, the checkout fell three commits behind, and systemd
restarted the unit 4089 times in ~11h. With these guards it stops after five starts
and the timer repairs the checkout (or escalates the blocker) within a minute.
The 2026-12-28 outage was the same shape from a known output path: stray QA PNGs
under a root-level `artifacts/` directory blocked `checkout_guard.recover()` after
an hourly update, and systemd start-limited the supervisor. Root `/artifacts/` is
now gitignored and treated as bookkeeping, and the escalation names the exact
blocker plus the update/reset/start recovery commands.

## Checkout-root outputs (prevent drift outages)

Deliverables, screenshots, QA probes and scratch evidence belong under
`agents/<agent>/artifacts/` or `runtime/artifacts/`, never at the checkout root;
the agent prompt repeats this rule. Root-level `artifacts/` is ignored by git and
is in `checkout_guard.BOOKKEEPING_PREFIXES`, so a stray copy no longer blocks
`checkout_guard.recover()`, `agentsctl update` or supervisor bootstrap. Other
untracked top-level paths still block a fast-forward.

Detect strays before a restart or update:

```bash
./agentsctl doctor        # "root strays" row (warn, never blocks doctor exit 0)
./agentsctl health        # "root-strays" check (health exit 1 when non-empty)
```

Remedy (move the files under the owning agent or runtime store):

```bash
mkdir -p agents/<agent>/artifacts && mv artifacts/* agents/<agent>/artifacts/
./agentsctl update --json
systemctl --user reset-failed agentsctl.service
systemctl --user start agentsctl.service
```

## External dead-man's-switch monitoring (owner: operator)

The on-host `agentsctl-watchdog.timer` runs every 60s and alerts directly over
SMTP (`notifier.alert_once(..., direct=True)`) for a crash loop, a blocked
checkout repair, and a supervisor that stays down beyond
`AGENTS_WATCHDOG_DOWN_ALERT_S` (default 600s). It cannot alert if the host, the
systemd user session/timer, or the SMTP path itself is down; no external
monitor is configured in this repo today. The operator owns an external
dead-man's-switch (for example a healthchecks.io ping or a LAN uptime monitor)
that pages when the host-side probe stops arriving, e.g. every 5 minutes:

```bash
./agentsctl health --json      # exit 0 healthy, 1 unhealthy, 2 probe error
./agentsctl watchdog --dry-run # exit 0 healthy, 1 would remediate, 2 escalated
systemctl --user is-active agentsctl-watchdog.timer
```

A health-probe alert is queued on the outbox, which is drained by the
supervisor; the direct SMTP watchdog escalation is the path that works while the
supervisor is down. Check the local evidence with
`systemctl --user list-timers agentsctl-watchdog.timer`,
`journalctl --user -u agentsctl-watchdog.service -n 50 --no-pager`,
`runtime/watchdog.json` (`down_since`, `last_action`) and
`runtime/health-alerts.json` (alert watermark).

## The CLI pin is a trailing record

`system/config/copilot-version.txt` is asserted by `./agentsctl health`, it does
not select a binary: runs launch `AGENTS_COPILOT_BIN` (else `copilot` on
`PATH`), and that npm loader resolves its payload from the shared
`~/.cache/copilot/pkg/linux-x64` cache by highest version. The pin is therefore
a reviewed **trailing record** of what the fleet actually runs, refreshed by
review after a release — not a control the launcher obeys.

`./agentsctl health` follows that model:

- payload newer than the pin -> `ok`, with a note to refresh the pin after review;
- payload matching the pin -> `ok`;
- payload older than the pin -> `FAIL`, because the host is behind a pin someone
  already reviewed and no cache selection explains it.

There is nothing to do on a release tick. To refresh the record, bump the pin in
a reviewed PR once the new build is what the host runs:

```bash
./agentsctl health            # cli_version ok, names the payload it saw
# then edit system/config/copilot-version.txt to that payload version
```

Keep the cache clean without urgency: an off-pin payload only matters if it is
*older* than the pin (that is the failing direction). Moving it aside is still
the way to force an older payload back out of play:

```bash
mkdir -p ~/.cache/copilot/off-pin
mv ~/.cache/copilot/pkg/linux-x64/<older-version> ~/.cache/copilot/off-pin/
```


## Per-lane CLI version install (trial only)

Only needed when `system/config/org.json` names `agents.<name>.cli_version` (see
`system/config/README.md`). The install is a side-by-side npm prefix; the global
`copilot` launcher and `system/config/copilot-version.txt` are untouched. With no
lane configured the runner launches `AGENTS_COPILOT_BIN` (or `copilot` on `PATH`),
whose payload may be newer than the pin (that reports `ok`; the pin is a trailing
record). A host *older* than the pin fails `cli_version` until it catches up.

```bash
V=1.0.118-2   # the version named in org.json
npm install --prefix "$HOME/projects/agents/runtime/cli/$V" \
  --no-audit --no-fund @github/copilot@$V
"$HOME/projects/agents/runtime/cli/$V/node_modules/.bin/copilot" --version
./agentsctl health            # cli-lanes must report <agent>=<version>
```

Run this **before** merging the config change: a lane whose binary is absent
fails every run with `copilot binary not found`. Rollback is removing the
`cli_version` key (config-only); the version directory is inert afterwards and
can be deleted.

Install prefixes under `runtime/cli` are pruned automatically by
`./agentsctl prune` and the supervisor's daily retention cycle: the pinned
version plus the newest `retention.cli_versions.keep_previous` installs (default
3) stay, while agent-pinned versions are always kept (a warning is reported when
one is older than the window). Check what would go with
`./agentsctl prune --dry-run --json` (see the `cli_versions` block).

## Auditing a host that already exposes the panel

The opt-in LAN procedure lives in the top-level README, section "Exposing the
web panel on the LAN (opt-in)". A host configured before the reviewed bind
carries a hand-written `agentsctl-web.service.d/network.conf` that resets
`ExecStart` to `--host 0.0.0.0 --port 8787`. `./agentsctl deploy check` reports
that drop-in as untracked drift; the check is read-only and changes nothing.
Migrating the host to the reviewed bind is a deliberate operator decision —
never rewrite an operator's drop-in from here.

Firewall state for 8787 **cannot be verified from an unprivileged account**:
`ufw status` is root-only, so both the rule list and the default
incoming/outgoing policy are invisible to a normal user. Treat "8787 is allowed
/ reachable from the LAN" as unverified, not as clean. The one-line check, run
by whoever has root on that host:

```bash
sudo ufw status verbose | grep -E 'Status:|Default:|8787'
```

`verbose` is required: it reports the default incoming/outgoing policy as well
as the rules. A `grep -E 'Status:|8787'` on that output is an optional brevity
aid only — it hides the default policy, so do not substitute it for the full
output.

`Status: active` plus an ALLOW rule mentioning 8787 confirms only that such a
rule exists; read the rule's To/From columns to check it is `8787/tcp` from
`192.0.2.0/24`, and still treat it as unverified if the match is empty or the
status/port is ambiguous. This repository never runs that command and never
edits `/etc/ufw`, a unit file or a drop-in on any host.

The top-level README's "Local installations" section records office's
`0.0.0.0:8787` drop-in as a known, accepted exception; this page describes what
still has to be verified on such a host.

## Showcase site on :8790 (LAN access)

`showcase.service` runs the static snapshot server from the showcase checkout:

```ini
ExecStart=/usr/bin/python3 scripts/serve.py --public public --bind 127.0.0.1 --port 8790
```

The unit of record is `showcase/systemd/showcase.service`; `serve.py` reads
`public/current` per request, so a sync/release swap needs no restart. As of
2026-11-21 the served site is **localhost-only**: the startup banner in
`showcase/runtime/logs/web.log` reads
`[serve] http://127.0.0.1:8790/ ...`, every access-log client is `127.0.0.1`,
and no tunnel or reverse proxy is installed on the home host
(`tailscale`, `tailscaled`, `cloudflared`, `ngrok`, `caddy`, `nginx`, `frpc`,
`autossh` are all absent from `PATH`). There is no external URL today.

### Reaching it from another device on the LAN

Install the drop-in in `system/deploy/showcase/lan-bind.conf` (idempotent; the
same command re-run is a no-op):

```bash
install -Dm0644 system/deploy/showcase/lan-bind.conf \
  ~/.config/systemd/user/showcase.service.d/10-lan-bind.conf
systemctl --user daemon-reload
systemctl --user restart showcase.service
```

URL a remote device uses: `http://<home-lan-ip>:8790/`, where `<home-lan-ip>`
is `hostname -I | awk '{print $1}'` run on the host. This works only inside the
home network; off-LAN access needs option (b) below.

Authentication: **none**. `serve.py` is a read-only static snapshot server with
no token gate, so the LAN scope is the only control. Any device on the home
network can read the (private) showcase. Do not port-forward 8790 on the
router.

Verification:

- On the host: `showcase/runtime/logs/web.log` should log
  `[serve] http://0.0.0.0:8790/ ...` after the restart.
- From another LAN device: `curl -fsS http://<home-lan-ip>:8790/healthz`.
- If `ufw` is ever enabled, allow `8790/tcp` from the home subnet only
  (`sudo ufw status verbose` reports the current state; it needs root and is
  not run from agent runs).

Rollback (restores the repo unit's loopback bind; no content changes):

```bash
rm ~/.config/systemd/user/showcase.service.d/10-lan-bind.conf
systemctl --user daemon-reload
systemctl --user restart showcase.service
```

### Off-LAN options

- **(b) authenticated tunnel** — the preferred off-LAN path: a tailnet
  (`tailscale`) or a named `cloudflared` tunnel with an access policy. Both
  need an account/token and binaries that are not installed on this host, so
  this is an operator step, not a repo change.
- **(c) anonymous public tunnel** — deliberately not enabled. `example-org/showcase`
  is a PRIVATE repo, so a public URL exposes private content to anyone with the
  link; that needs the human's explicit sign-off.

`systemctl --user` is unreachable from agent run sandboxes
(`Failed to connect to bus`), so an agent cannot apply the drop-in; a host
operator has to run the install and restart commands.

The repo owns the drop-in source only. It is not scanned by
`agentsctl deploy check` (that scans `agentsctl*.service.d`), and installing or
removing it on a host is an operator action.

## Bring the org back up (post-restart runbook)

Every supervisor start runs a self-check and journals a loud failure. The same
checks are the local health probe, so no monitoring vendor is required:

```bash
./agentsctl health          # exit 0 healthy, 1 unhealthy, 2 probe error
./agentsctl health --json   # one object for an external monitor
./agentsctl health --fix    # apply only the safe repairs
```

Checks and the exact remedy for each failure:

| Check | Healthy means | On failure |
|---|---|---|
| `supervisor` | lock holder alive (sandbox pid invisibility does not read as down) | `./agentsctl restart` |
| `tick` | `runtime/tick.json` written within `AGENTS_HEALTH_TICK_MAX_S` (300)s | stuck loop: restart; check `runtime/logs/supervisor.log` |
| `panel` | `/api/health` answers and its build matches the checkout | `--fix` restarts/starts the panel; else `./agentsctl web` |
| `checkout` | on `main`, no detached HEAD, no merge conflict, no modified code | `--fix` switches a clean tree to `main`; dirty/conflicted trees are reported, never discarded |
| `root-strays` | no untracked checkout-root output (known root `artifacts/` is tolerated but still flagged) | move outputs under `agents/<agent>/artifacts/` or `runtime/artifacts/`; see *Checkout-root outputs* above |
| `backlog` | dead+failed ≤ `AGENTS_HEALTH_DEAD_MAX` (5), queued ≤ `AGENTS_HEALTH_QUEUED_MAX` (250) | `./agentsctl ls --state dead,queued` and triage; close bookkeeping-only rows whose work merged or was superseded with `./agentsctl dismiss <id> --reason-code obsolete`. `--fix` never dismisses: closing a dead letter needs a judgement call, and the row keeps its audit trail as `cancelled` |

The failure banner is printed to stderr, appended to
`runtime/logs/selfcheck.log`, and audited as `selfcheck.failed` (actor
`supervisor`). `runtime/selfcheck.json` holds the last report. Startup
verification can be tuned with `AGENTS_STARTUP_SELFCHECK=0` and the periodic
re-check with `AGENTS_SELFCHECK_SECONDS` (default 300, `0` disables).

Unhealthy checks raise one mail per incident: `notifier.alert_once` records the
key in `runtime/health-alerts.json` and suppresses repeats for
`AGENTS_HEALTH_ALERT_COOLDOWN_S` (default 6h). The mail is **queued on the
outbox**, not sent by the caller: a run sandbox has no SMTP/DNS egress, so a
direct send from `./agentsctl health` cannot be verified. The supervisor, a
host process, drains the outbox every loop and actually sends. Nothing to
configure beyond the usual `AGENTS_SMTP_*` / `AGENTS_EMAIL_TO`; inspect delivery
with `./agentsctl outbox list` and `./agentsctl outbox retry <id>`.

An external uptime monitor only needs to run `./agentsctl health` (exit code)
on a timer; it makes no outbound calls. Suggested bring-up order by hand:
`./agentsctl restart status` → `./agentsctl watchdog --dry-run` → `./agentsctl health --fix` → `./agentsctl status`
→ if still unhealthy, read `runtime/logs/selfcheck.log` and
`runtime/logs/supervisor.log`. The watchdog timer covers the case where the
supervisor cannot reach `health --fix` at all (see above).

### Monitored endpoints (probe inventory)

Two unrelated services answer an HTTP health probe on the office host. They are
not interchangeable, and `/api/health` belongs to the agents panel only:

| Service | Canonical probe | Where the definition lives |
|---|---|---|
| UpstreamApp production (`projectsv2`, :7001) | `GET http://127.0.0.1:7001/health` (LAN: `http://192.0.2.28:7001/health`) → 200 JSON `{status,version,git_sha,release,db}` | `routes/health.py` in `example-org/UpstreamApp`; post-deploy verify in its `scripts/deploy.sh` |
| Agents panel (:8787) | `GET http://127.0.0.1:8787/api/health` (token-gated) or `./agentsctl health` | `system/agentsctl/web.py`; probes in `system/agentsctl/selfcheck.py` and `restart.py` |
| Showcase snapshot (home LAN, :8790) | `GET http://<home-lan-ip>:8790/healthz` | `showcase` `serve.py` |

UpstreamApp has **no** `/api/health` (404) and no org-side monitor for it: no
schedule, systemd unit or cron entry in this repo or on the office host probes
:7001. Production monitoring is external/human-owned, so a monitor's probe URL
can only be confirmed on the monitoring service itself — point it at `/health`.

Drift check (the only in-scope `/api/health` must be the panel probe):

```bash
grep -rn "api/health" system/ --include=*.py --include=*.md | grep -iv "panel\|selfcheck\|restart\|web.py"
systemctl list-timers --all --no-pager; ls /etc/cron.d
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:7001/health      # expect 200
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:7001/api/health  # expect 404
```

Agents may run `deploy release`/`activate`/`apply`: since 2026-11-26 the org
owner granted agents full ability to update and restart the system, so the
unattended-shell refusal is gone. `host-stage2-setup.sh` (host unit install)
still refuses agent shells.
