---
name: inbox-task-intake
description: Read an inbox task fully, restate its deliverable, check decisions and claims, then write result.json once. Load at the start of every task message.
when-to-load: A run receives a task message, or a request's scope is unclear before any work starts.
inputs: The inbox message body and refs, the agent's rules, the workspace paths.
outputs: A restated deliverable in the summary, the work done, and one result.json with next_actions.
triggers:
  keywords: ["inbox task", "task message", "inbox message", "result.json"]
---

# Inbox task intake

1. Read the whole body and its refs before acting. A subject line is not the
   task; the body carries the acceptance conditions.
2. Restate the deliverable in one sentence and list the paths it touches. If you
   cannot name both, ask in the result instead of widening scope.
3. Check prior decisions before a design or policy choice:

   ```bash
   ./agentsctl memory search "<topic>"
   ```

   A `decision.*` entry blocks re-opening without new cited evidence.
4. Check live claims before queueing a PR, branch or action task:

   ```bash
   ./agentsctl claims
   ```

   Reply with the claim id instead of enqueuing a duplicate.
5. Do only what the message asks. Do not add refactors, formatting or "while I am
   here" changes; note them as follow-ups with an owner.
6. Write `result.json` once, status first (`done`, `blocked`, `needs_input`,
   `failed`), a standalone summary citing `path:line`, and artifacts with durable
   paths or URLs.
7. A task that cannot be done is still written: name the blocker, what you tried
   and how to resume, rather than ending silent.

Shell safety: the bash tool blocks backticks and nested shell expansion inside
double-quoted strings; write markdown (PR/mail bodies, memory notes) in a single-quoted
heredoc (`<<'EOF'`) or a `--body-file` instead.

CLI recipes (`./agentsctl tools index` is the canonical catalog; flags per command in
`docs/cli-ref.md`):
- Result: `./agentsctl finish --status <status> --summary '<summary>' [--verify '<cmd>']` (one-call edit-safe `result.json`; run id from `AGENTS_RUN_ID`)
- Backlog: `./agentsctl backlog add --id SI-<n> --area <area> --item '<item>' --size S` or `./agentsctl backlog list --status ready`
- Mail: `./agentsctl outbox send --to <agent> --subject '<subject>' --body-file <path>`
- Worktree: `./agentsctl worktree private --task <slug>`
- Memory: `./agentsctl memory note '<text>'` or `./agentsctl memory write --key <key> --value '<fact>' --scope shared`
- Artifacts: `./agentsctl artifact add --source <path> --type <type> --title '<title>' --tool <tool>` or `./agentsctl artifact deliver <id> --to <address>`
- PRs: `./agentsctl pr status --project <slug> --json`

Example: a docs task restates "add 12 skill files and a catalog", checks
`memory search skills`, writes one `result.json` with the PR URL.
