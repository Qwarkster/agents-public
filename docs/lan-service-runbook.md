# LAN service runbook (home host user services)

Status: current - org-wide pattern | Owner: `ops` | Date: 2026-12-30

## Summary

Every org LAN service on the home host (`powerdesk`, user `dave`, LAN IP
`192.168.100.204`, subnet `192.168.100.0/24`) runs as a systemd `--user` unit under
`~/.config/systemd/user/`, binds the LAN IP or `0.0.0.0`, holds a unique port
registered in `system/config/org.json` `projects.<slug>.services`, is health-probed
and backed up by timers, and is reachable only from the home LAN. No public endpoint,
no router port-forward, no GitHub Actions, no `sudo` for user units. Project runbooks
stay authoritative for per-service details; this page is the shared checklist and
trust boundary.

## 1. Port allocation

- Registry is the source of truth: `projects.<slug>.services[]` in
  `system/config/org.json` (`port`, `unit`, `label`; an entry without `port` is a
  oneshot/timer, not a listener). The panel port is `web.port` (8787).
- Registered home listeners (2026-12-30 snapshot): 8787 agents panel (`web.host=0.0.0.0`),
  8788 labyrinth-web (disabled, port stays reserved), 8789 minecraft-webui, 8790 showcase,
  8791 chess-trainer, 8792 towerrpg, 8090 delve, 25565 minecraft. Re-read the registry
  before assigning; do not reuse a port whose unit is merely stopped.
- Prove the candidate is free on the host before registering it:

```bash
ss -ltn | grep -E ':(<port>|87[0-9][0-9])\b'
# agent sandbox has a private netns; run in the host namespace:
systemd-run --user --wait --pipe --collect /bin/ss -ltn
```

- Pick the lowest free port in the project range 8791-8799 (8793 is the free alternate
  port used for restore drills; 8792 is TowerRPG). Register the port in
  `projects.<slug>.services` in the same PR as the unit; never bind an unregistered port.
  Precedents: chess-trainer `docs/DEPLOY.md` (8791 chosen, fallback 8791-8799 via
  `tools/probe-env.sh`), TowerRPG 8792.

## 2. LAN bind and systemd drop-in

- Bind the LAN IP (`192.168.100.204`) or `0.0.0.0`; loopback is unreachable from another
  device. Prefer the explicit LAN IP for unauthenticated services (chess-trainer
  `CHESS_HOST=192.168.100.204`; `docs/DEPLOY.md` says do not use `0.0.0.0` unless a
  LAN-only firewall rule is in place). `0.0.0.0` is the TowerRPG/office LAN precedent.
- Never widen the panel `:8787` beyond the reviewed `web.host` value: `./agentsctl init`
  renders it and reports a hand-written drop-in as drift (`system/deploy/README.md`).
- For a repo unit that binds loopback, add a drop-in instead of editing the repo unit.
  Showcase precedent `system/deploy/showcase/lan-bind.conf`:

```ini
# ~/.config/systemd/user/<unit>.service.d/10-lan-bind.conf
[Service]
ExecStart=
ExecStart=/usr/bin/python3 scripts/serve.py --public public --bind 0.0.0.0 --port 8790
```

  The empty `ExecStart=` clears the inherited command before the replacement. Apply:
  `systemctl --user daemon-reload && systemctl --user restart <unit>`. Verify the actual
  listener with `ss -ltnp | grep :<port>` (or `systemd-run --user --wait --pipe --collect
  /bin/ss -ltnp`). Rollback: delete the drop-in, daemon-reload, restart.
- Record any reviewed bind change in the service repo too. Tailscale rules stay in
  `docs/tailscale-runbook.md`: peer transport 8789 binds the tailnet IP only (`0.0.0.0`
  is a defect until the human approves), 8787 stays LAN, no `0.0.0.0` tailnet expose,
  no Funnel, exit node, subnet router or public firewall pinhole.

## 3. User unit, install script and linger

- Repo layout: `deploy/systemd/<svc>.service`, `<svc>-backup.service`,
  `<svc>-backup.timer` (and a health timer when used), installed to
  `~/.config/systemd/user/`. Harden like chess-trainer `deploy/systemd/chess-trainer.service`:
  `NoNewPrivileges=yes`, `PrivateTmp=yes`, `ProtectSystem=strict`,
  `ProtectHome=read-only`, `ReadWritePaths=...`, `UMask=0077`, `Restart=always`,
  `RestartSec=5`, `StartLimitBurst=5`, `MemoryMax`/`CPUQuota`/`TasksMax`. journald is not
  running on powerdesk; log with `StandardOutput=append:<state>/logs/<svc>.log` and make
  sure the directory exists first (`append:` opens before `ExecStartPre`).
- Install script pattern (idempotent, no sudo, host operator):

```bash
install -d -m 0700 ~/.local/share/<svc> ~/.config/systemd/user
install -m 0644 deploy/systemd/<svc>.service deploy/systemd/<svc>-backup.{service,timer} \
  ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now <svc>.service <svc>-backup.timer
```

- Linger operator note: user units survive logout and boot only with
  `loginctl enable-linger "$USER"`. Check `loginctl show-user dave -p Linger`
  (`Linger=yes` observed on powerdesk 2026-12-30); if `no`, the human/operator runs
  `loginctl enable-linger dave` once. Never use sudo for user units.
- Sandbox operator note: the agent sandbox usually cannot reach the systemd user bus
  (`systemctl --user` and `loginctl` fail with "Failed to connect to bus") and its
  `/home/user/.local/share` may be a private tmpfs. Run control commands in the host
  namespace with `systemd-run --user --wait --pipe --collect <cmd>` (for example
  `/bin/systemctl --user daemon-reload`), and create host dirs with `systemd-run --user
  --wait --pipe --collect /bin/mkdir -p ...`. A missing log dir failed chess-trainer with
  `status=209/STDOUT` until `reset-failed` plus host dir creation.

## 4. Health probe, backup timer, restore drill

- Health: `/healthz` is the source of truth (HTTP 200, JSON `status:"ok"`, plus database
  and dependency fields). Ship a probe script plus a host timer: TowerRPG
  `scripts/health-probe.mjs` with `towerrpg-health.timer` (60s, alerts after 2
  consecutive failures to `~/.local/share/towerrpg/alerts.jsonl`); chess-trainer
  `tools/lan-smoke.sh` (fails on non-200, bad status/db, or a listener that does not
  match the bind) with `tools/probe-env.sh` for preflight. Never silence a failure by
  disabling the timer.
- Backup: daily user timer (`Persistent=true`, `RandomizedDelaySec`, off-peak local time)
  to a oneshot unit. SQLite: WAL checkpoint, `VACUUM INTO`, `PRAGMA integrity_check`,
  retention, mandatory verified second copy (chess-trainer `tools/backup.sh` +
  `chess-trainer-backup.timer`, second copy `~/backups/chess-trainer/`). File state:
  encrypted archive with the key outside git (TowerRPG `towerrpg-backup.timer`, key
  `~/.config/towerrpg/backup.key` mode 0600). Never commit snapshots, keys or credentials.
- Common backup area: every host backup lands in the org home's
  `runtime/backups/<project>/` (legacy backup dirs are symlinks into it); check the latest
  per project and freshness with `./agentsctl backup check`, prune dry-run with
  `./agentsctl backup prune`, apply with `--apply` (see `docs/backup-area.md`).
- Restore drill: required after backup plumbing, after any schema migration and before
  DoD sign-off. Restore the newest snapshot into scratch on a free alternate port
  (`8793` on powerdesk; 8792 is TowerRPG), check `/healthz` plus a real data read and
  one API/engine action, then stop and remove scratch. Precedents: chess-trainer
  `tools/restore-drill.sh` (drill table in `docs/RUNBOOK.md`; 2409 ms v3 drill and
  5417 ms v2->v3 migration drill on 2026-12-30) and TowerRPG
  `npm run backup:drill -- --latest` (`docs/RUNBOOK.md`). Real restore: stop the service,
  copy current state aside, copy the snapshot in, remove stale `-wal`/`-shm` files, start,
  smoke, record the drill.

## 5. Firewall, rollback/stop, LAN trust boundary

- UFW on powerdesk: not enabled today (root-free evidence `/etc/ufw/ufw.conf:6`
  `ENABLED=no`; audit
  `shared/artifacts/2026-12/art-20261229-bbcf21/powerdesk-ufw-lan-audit-2026-12-29.md`),
  so no rule is needed while it stays off. Agents cannot read `/etc/ufw/user.rules` or run
  `ufw status verbose` (root-only) and must not call the host firewalled from inference.
  If UFW is enabled, the human adds home-subnet-only rules before enabling (`sudo ufw
  allow 22/tcp` first, then `sudo ufw allow from 192.168.100.0/24 to any port <port> proto
  tcp`), never world-open rules and never a router port-forward. On office-host ufw is
  human-only (`org/WORKFLOWS.md` "Service installs: bind and firewall",
  `org/EXTERNAL-TRANSPORT.md`).
- Rollback/stop: versioned releases use a `current` symlink flip plus unit restart
  (chess-trainer `docs/DEPLOY.md` "Rollback and stop"); unit changes use `daemon-reload`;
  drop-in rollback deletes the drop-in. Stop/disable with `systemctl --user disable --now
  <unit>`. Migrations are forward-only: retain the pre-migration snapshot and restore it
  before rolling back code that changed the schema. Re-run the health probe after every
  rollback.
- LAN trust boundary: the home subnet `192.168.100.0/24` is trusted; services are plain
  HTTP (no TLS), bound to LAN only, with no public endpoint, no router port-forward and no
  tunnel/Funnel. Auth is per-service (token/session where implemented; chess-trainer v1 is
  unauthenticated household LAN, so LAN scope is not authentication). Tailnet access is
  separate and human-managed (`docs/tailscale-runbook.md`); no Funnel, exit node, subnet
  router or public pinhole. Second-device `/healthz` and reboot/linger confirmation are
  operator steps (a headless run cannot drive another device or reboot).

## Precedents and evidence

- `shared/artifacts/2026-12/art-20261229-bbcf21/powerdesk-ufw-lan-audit-2026-12-29.md`
  (UFW state, registered-port probes, root-only limits)
- `docs/tailscale-runbook.md` (tailnet ACL/bind rules, no public exposure)
- `system/config/org.json` (`projects.*.services`, `web.host`/`web.port`)
- `system/deploy/showcase/lan-bind.conf`, `system/deploy/README.md`
- `org/WORKFLOWS.md`, `org/EXTERNAL-TRANSPORT.md` (bind and firewall policy)
- chess-trainer `docs/DEPLOY.md`, `docs/RUNBOOK.md`, `deploy/systemd/*`,
  `tools/{lan-smoke,backup,restore-drill,probe-env,install-stockfish}.sh`
- TowerRPG `docs/DEPLOY.md`, `docs/RUNBOOK.md`, `deploy/systemd/*`,
  `scripts/{health-probe,backup-state,restore-drill}.mjs`
- `agents/resources/artifacts/chess-trainer-capability-learning-plan-2026-12-29.md` (L6)

## Limits

This page does not replace per-service runbooks, does not authorize Tailscale
enrollment/ACLs, office-host firewall changes or host package installs (all human/operator
steps), and does not cover service data models. Follow-ups: the human confirms `sudo ufw
status verbose` and the second-device/reboot checks; project owners keep their own drill
tables current.
