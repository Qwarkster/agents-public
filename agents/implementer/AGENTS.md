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

The bash tool blocks backticks and nested shell expansion inside double-quoted strings;
write markdown (PR/mail bodies, memory notes) in a single-quoted heredoc (`<<'EOF'`) or a
`--body-file` instead.

## CLI recipes

`./agentsctl tools index` is the canonical catalog; flags per command in `docs/cli-ref.md`:
- Result: `./agentsctl finish --status <status> --summary '<summary>' [--verify '<cmd>']` (one-call edit-safe `result.json`; run id from `AGENTS_RUN_ID`)
- Backlog: `./agentsctl backlog add --id SI-<n> --area <area> --item '<item>' --size S` or `./agentsctl backlog list --status ready`
- Mail: `./agentsctl outbox send --to <agent> --subject '<subject>' --body-file <path>`
- Worktree: `./agentsctl worktree private --task <slug>`
- Memory: `./agentsctl memory note '<text>'` or `./agentsctl memory write --key <key> --value '<fact>' --scope shared`
- Artifacts: `./agentsctl artifact add --source <path> --type <type> --title '<title>' --tool <tool>` or `./agentsctl artifact deliver <id> --to <address>`
- PRs: `./agentsctl pr status --project <slug> --json`

## Output contract

Report or information requests (report, summary, briefing, analysis — not a code fix, PR or
operational task) deliver a **PDF artifact** generated via `creators/recipes/report_pdf`
(WordCraft markdown→PDF + PDFCraft finishing), published with
`./agentsctl artifact add --tool "WordCraft/PDFCraft" --requester <requester>` and delivered
to the requester; the standalone `result.json` summary still stands alone, and a non-PDF
deliverable states its reason.
