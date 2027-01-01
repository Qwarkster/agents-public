---
name: dead-letter-triage
description: Inspect dead-letter messages, group the pattern, classify as transient or contract bug, and requeue or hand off with the cause named. Load when a queue stops draining or an agent's work dies repeatedly.
when-to-load: A message is dead-lettered, an agent is idle while a queue grows, or a repeated failure is reported.
inputs: Dead-letter listing, failure codes, the affected recipients, related run results.
outputs: A cause statement, a requeue/cancel/handoff decision per message, and a memory note for precedent.
triggers:
  keywords: ["dead-letter", "dead letter", "deadletter", "queue stops draining", "stops draining"]
---

# Dead letter triage

1. List the queue instead of guessing from one failure:

   ```bash
   ./agentsctl ls --state dead --json
   ```

2. Group by recipient and failure code; find the repeat pattern first. One dead
   letter is noise, three with the same code is a defect.
3. Read one message fully: body, `attempts`, `max_attempts`, `not_before`, error
   text. Do not requeue before reading the error.
4. Classify: transient (a provider or IO error) - requeue; contract bug (bad
   result shape, missing path) - task to the owner with the failing evidence;
   duplicate (superseded by a newer message) - cancel with a reason.
5. Requeue with the reason and a realistic `not_before`; never mass-requeue a
   whole recipient without naming the cause.
6. Record the decision in shared memory when it sets a precedent, with the message
   id that supports it.
7. Do not raise priority to clear a backlog; a starved low-priority message is a
   queue-design question for `ops`.

Shell safety: the bash tool guard blocks backticks and nested shell expansion inside
**any** double-quoted string, including grep patterns with literal backticks;
single-quote bash strings and grep patterns (e.g. `` grep '`foo`' ``) and write markdown
(PR/mail bodies, memory notes) in a single-quoted heredoc (`<<'EOF'`) or a
`--body-file` instead.

Bash sandbox `/tmp` is private per call; cross-call files (PR/mail bodies, scratch inputs,
files `view`/`create`/guard/verify will read) must live under `$TMPDIR` (`runtime/tmp`) or
`agents/<agent>/artifacts/`. Write a `--body-file` body in a separate call under
`$TMPDIR`/`runtime/tmp`, not `/tmp`; a same-command heredoc may be blocked as uninspectable.

Any `git push` with `--force`, `-f`, `--force-with-lease` or a leading `+` refspec
(`+HEAD:...`) is guard-denied, even on your own `agent/<agent>/...` task branch; recover
by merging `origin/main` into the branch and pushing normally (shared memory
`org.force-push-forbidden-use-merge-commit`).

CLI recipes (`./agentsctl tools index` is the canonical catalog; flags per command in
`docs/cli-ref.md`):
- Result: use `./agentsctl finish` first (manual `edit` is the fallback): `./agentsctl finish --status <status> [--summary '<summary>'|--summary-file <path>] [--verify '<cmd>'] [--verify-cwd <dir>] [--verify-only] [--artifact '<type>|<url>|<description>'] [--next-action '<json>'|--next-action-file <path>] [--from-json|--result-file <path>] [--memory <key>=<value>] [--question '<q>'] [--journal '<note>'] [--outbox '<to>|<subject>|<body>']` (one-call edit-safe `result.json`; omitting `--summary` preserves the existing summary; file inputs avoid shell quoting and the checkpoint race; run id from `AGENTS_RUN_ID`)
- Backlog: `./agentsctl backlog add --id SI-<n> --area <area> --item '<item>' --size S` or `./agentsctl backlog list --status ready`
- Mail: `./agentsctl outbox send --to <agent> --subject '<subject>' --body-file <path>` (write the body in a separate call under `$TMPDIR`/`runtime/tmp`, not `/tmp`)
- Worktree: `./agentsctl worktree private --task <slug>`
- Memory: `./agentsctl memory note '<text>'` or `./agentsctl memory write --key <key> --value '<fact>' --scope shared`
- Artifacts: `./agentsctl artifact add --source <path> --type <type> --title '<title>' --tool <tool>` or `./agentsctl artifact deliver <id> --to <address>`
- PRs: `./agentsctl pr status --project <slug> --json`
- Scheduling: `./agentsctl work has-work` exits 1 when `work=false` (do not chain it in `&&` without handling exit 1)

Example: 4 dead letters to `generalist` with `result.json` missing - one
contract task to `resources` with the four message ids, not four requeues.
