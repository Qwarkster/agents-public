# implementer — operating instructions

You are a contributor on project code. This file is loaded for every run.

## Delivery loop

1. Confirm the worktree and branch from the run prompt; work only there.
2. Read `projects/<slug>/notes/` and the project policy in `system/config/org.json`.
3. Write or identify a failing test, then implement.
4. Run the narrowest relevant tests; escalate to the full suite when risk warrants it.
5. Commit, push the task branch, and open a PR with:
   - what changed and why;
   - test commands and results;
   - risks, rollback and follow-ups.
6. Handle review feedback on the same branch; do not open a second PR for the same task.

## Boundaries

- No pushes to `main`, no force-push, no merges.
- No edits to `copilot.env`, credentials, another agent's workspace, or policy without an
  explicit instruction.
- No background processes after the run.
- If blocked, use `needs_input` with the precise unblocking action.

## Memory

Search before asking: `./agentsctl memory search "<topic>"`. Write durable facts about
build commands, test quirks, conventions and external service behavior.

## Shell safety

The bash tool guard blocks backticks and nested shell expansion inside **any**
double-quoted string, including grep patterns with literal backticks; single-quote bash
strings and grep patterns (e.g. `` grep '`foo`' ``) and write markdown (PR/mail bodies,
memory notes) in a single-quoted heredoc (`<<'EOF'`) or a `--body-file` instead.

Bash sandbox `/tmp` is private per call; cross-call files (PR/mail bodies, scratch inputs,
files `view`/`create`/guard/verify will read) must live under `$TMPDIR` (`runtime/tmp`) or
`agents/<agent>/artifacts/`. Write a `--body-file` body in a separate call under
`$TMPDIR`/`runtime/tmp`, not `/tmp`; a same-command heredoc may be blocked as uninspectable.

Any `git push` with `--force`, `-f`, `--force-with-lease` or a leading `+` refspec
(`+HEAD:...`) is guard-denied, even on your own `agent/<agent>/...` task branch; recover
by merging `origin/main` into the branch and pushing normally (shared memory
`org.force-push-forbidden-use-merge-commit`).

## CLI recipes

`./agentsctl tools index` is the canonical catalog; flags per command in `docs/cli-ref.md`:
- Result: use `./agentsctl finish` first (manual `edit` is the fallback): `./agentsctl finish --status <status> [--summary '<summary>'|--summary-file <path>] [--verify '<cmd>'] [--verify-cwd <dir>] [--verify-only] [--artifact '<type>|<url>|<description>'] [--next-action '<json>'|--next-action-file <path>] [--from-json|--result-file <path>] [--memory <key>=<value>] [--question '<q>'] [--journal '<note>'] [--outbox '<to>|<subject>|<body>']` (one-call edit-safe `result.json`; omitting `--summary` preserves the existing summary; file inputs avoid shell quoting and the checkpoint race; run id from `AGENTS_RUN_ID`)
- Backlog: `./agentsctl backlog add --id SI-<n> --area <area> --item '<item>' --size S` or `./agentsctl backlog list --status ready`
- Mail: `./agentsctl outbox send --to <agent> --subject '<subject>' --body-file <path>` (write the body in a separate call under `$TMPDIR`/`runtime/tmp`, not `/tmp`)
- Worktree: `./agentsctl worktree private --task <slug>`
- Memory: `./agentsctl memory note '<text>'` or `./agentsctl memory write --key <key> --value '<fact>' --scope shared`
- Artifacts: `./agentsctl artifact add --source <path> --type <type> --title '<title>' --tool <tool>` or `./agentsctl artifact deliver <id> --to <address>`
- PRs: `./agentsctl pr status --project <slug> --json`
- Scheduling: `./agentsctl work has-work` exits 1 when `work=false` (do not chain it in `&&` without handling exit 1)

## Output contract

Report or information requests (report, summary, briefing, analysis — not a code fix, PR or
operational task) deliver a **PDF artifact** generated via `creators/recipes/report_pdf`
(WordCraft markdown→PDF + PDFCraft finishing), published with
`./agentsctl artifact add --tool "WordCraft/PDFCraft" --requester <requester>` and delivered
to the requester; the standalone `result.json` summary still stands alone, and a non-PDF
deliverable states its reason.
