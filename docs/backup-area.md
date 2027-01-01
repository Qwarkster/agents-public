# Common backup area

Every host backup lives under one root:

```
runtime/backups/<project>/
```

`runtime/backups` is the org home's runtime directory (`/home/user/projects/agents/runtime/backups`
on this host). Override the root with `AGENTS_BACKUP_ROOT` or `--root <dir>`; override the
retention count with `AGENTS_BACKUP_KEEP` (default **2**) and the freshness window with
`AGENTS_BACKUP_MAX_AGE_HOURS` (default **36**).

Any agent can check whether a recent backup exists:

```bash
cd /home/user/projects/agents
./agentsctl backup check                 # one line per project: latest backup, age, FRESH/STALE
./agentsctl backup check --json          # same data for scripts
./agentsctl backup check --project delve # one project
```

`backup check` exits `0` when every project with backups has a backup newer than the
freshness window and `1` when the root is missing or any project is missing/stale. A
project directory holds the backups for that project; the newest entry (by mtime) is the
latest backup. Sidecars (`-wal`, `-shm`, `-journal`) are not counted as backups.

## Layout and writers

| project | contents | writer |
|---|---|---|
| `agents` | `agents.sqlite.pre-<label>-<ts>.sqlite` snapshots, `agents-<ts>.tar.gz` archives | `snapshot_db()` (`system/agentsctl/attribution.py`), `agentsctl backup create` |
| `delve` | `delve-<ts>.db` | `delve-backup.service` (`delve-server backup`) via old path symlink |
| `minecraft` | `world-<ts>.tar.gz` | `minecraft/scripts/backup.sh` via old path symlink |
| `ot-python-production` | `otsys_production_<ts>.dump`, `config-<ts>/` | old `backups/` path symlink |
| `ot-python-snapshots` | `otsys_production.dump`, `otsys_development.dump` | moved files, old paths symlinked for restore scripts |
| `towerrpg` / `towerrpg-mirror` | `towerrpg-state-<ts>.trpgbak` | `towerrpg-backup.service` primary + configured mirror symlinks |
| `agents-config` | `copilot.env.<ts>-<id>` | old `~/.config/agents/backups` symlink |
| `chess-trainer` | `chess-<date>.db` | chess-trainer backup script via symlink when present |

Project scripts that have not adopted the helper continue to work because each legacy
backup directory is a symlink into `runtime/backups/<project>/` (created by
`agentsctl backup migrate --apply`). New scripts should write through the helper instead:

```bash
# copy or move a file/dir into runtime/backups/<project>/ and prune the project
./scripts/backup-put.sh <project> <file-or-dir> [--name NAME] [--move] [--keep N] [--dry-run]
./agentsctl backup put <project> <file-or-dir> [--name NAME] [--move] [--keep N] [--dry-run]
```

`backup put` copies atomically (temp file + rename), sets `0600` on files / `0700` on
directories, refuses to overwrite a different existing backup with the same name, and
prunes the project after storing. `snapshot_db()` writes directly into
`runtime/backups/agents/` through `backup_area.snapshot_store()` and prunes after every
snapshot, so the per-series retention always leaves at most the newest two snapshots.

## Retention and prune

```bash
./agentsctl backup prune                                  # dry-run: show what would be deleted
./agentsctl backup prune --project agents --keep 2        # dry-run one project
./agentsctl backup prune --project agents --keep 2 --apply # delete (irreversible)
```

Retention is per **series**: names that differ only by a timestamp (for example
`world-20261231T090000Z.tar.gz` and `world-20261230T090000Z.tar.gz`) form one series and
keep the newest `--keep` entries (default 2). SQLite `*.pre-*` snapshots share one series
(`agents.sqlite.pre-snapshot.sqlite`) regardless of label. Different kinds in one project
directory (database dumps vs `config-*` directories) prune independently.

Prune also removes:

- sidecars of deleted backups (`<name>-wal`, `<name>-shm`, `<name>-journal`);
- orphan sidecars whose base backup is gone;
- empty-WAL sidecars left beside kept snapshots;
- **never** a non-empty `-wal` (pending frames stay with their database).

Prune only touches paths inside the common backup root. The live database
(`runtime/db/agents.sqlite` and its sidecars) is not inside the root and is never
considered. `--keep` must be >= 1. The default dry-run makes the deletion reviewable
before `--apply` is run.

## Migration of scattered locations

`agentsctl backup migrate` moves the legacy scattered backup locations into the common
root. It is a dry-run unless `--apply` is passed and is idempotent (already-migrated
symlinks are reported as `already`):

- loose files directly in `runtime/backups/` move to `runtime/backups/agents/`;
- `runtime/db/agents.sqlite.pre-init-*` moves to `runtime/backups/agents/`;
- legacy directories (`delve-deploy/backups`, `minecraft/backups`,
  `ot-python-production/{backups,db-backups,shared/db/backups}`,
  `~/.local/share/towerrpg-backups`, `~/towerrpg-backups-mirror`,
  `~/.local/share/chess-trainer/backups`, `~/backups/chess-trainer`,
  `~/.config/agents/backups`) are merged into `runtime/backups/<project>/` and the old
  directory becomes a symlink to the common directory;
- `ot-python-snapshots/*.dump` files move into `runtime/backups/ot-python-snapshots/`
  with the old file paths symlinked so restore scripts keep working.

`delve-backup.service` runs with `ProtectSystem=strict` and `ProtectHome=read-only`;
its unit must list the common target in `ReadWritePaths` (`/home/user/projects/agents/runtime/backups/delve`
on this host) for writes through the old path symlink to succeed.
