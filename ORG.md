
## Runtime retention (SI-056)

`system/config/org.json` → `retention` bounds the runtime tree. Defaults are
deliberately conservative: no age limit may be set below 7 days (the loader
clamps it), so nothing fresh is ever reclaimed.

| category | age | size cap | keep last |
|----------|-----|----------|-----------|
| events (`runtime/runs/*/events.jsonl`) | 14d | 200 MiB | 200 |
| traces (other run files, `runtime/transcripts`) | 14d | 1 GiB | 200 |
| worktrees (`runtime/worktrees`, `agents/*/worktrees`, `.worktrees`) | 7d | 5 GiB | 20 |
| logs (`runtime/logs/process-*`, `run_*`) | 14d | 100 MiB | 100 |
| other (`runtime/out/*`) | 14d | 512 MiB | 50 |

`never_remove` is a hard-protect list: `runtime/db`, `runtime/mail`,
`runtime/artifacts`, `runtime/backups`, `runtime/web.json`, `copilot.env`,
`agents/*/memory`, `.git`.

`./agentsctl gc --dry-run` prints reclaimable bytes per category and a total,
and deletes nothing. `--dry-run --json` also lists every planned deletion in
`would_remove[]` (`path`, `category`, `bytes`, `age_days`, `reason`), and
`--list` prints that same set as a table; neither ever deletes. `./agentsctl gc`
(real prune) refuses a live or queued run,
evidence named by a live claim (SI-049), a path referenced by a run row or
retained artifact, and a run/message id that appears in an open branch name
(local `git for-each-ref`, plus the optional `runtime/gc-refs.json` cache of
open-PR text). Every skip is listed with its reason. `agentsctl prune` passes
the same protected set to its file deleter.
