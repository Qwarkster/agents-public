---
name: worktree-pr-loop
description: Private worktree, task branch, narrow test, commit, push and PR with evidence - without touching the shared checkout. Load when a run must deliver repo work.
when-to-load: An inbox task asks for a file change, PR or branch in a repo checkout.
inputs: Worktree path and branch from the run prompt, the change, the narrow test command.
outputs: A pushed agent/<role>/<task> branch, a PR with evidence, and its URL.
triggers:
  keywords: ["worktree", "work tree", "pull request", "open a pr", "task branch"]
---

# Worktree PR loop

1. Use the private worktree and branch named in the run prompt. Never edit or
   commit in the shared checkout; its HEAD moves under other runs.
2. If the prompt says `(none)`, do not touch a project checkout: report the gap
   instead of guessing a path.
3. Make the change, then run the narrowest test that covers it and keep the exact
   command plus result line.
4. Commit one logical change with the trailer:

   ```text
   Co-authored-by: Copilot <223556219+Copilot@users.noreply.github.com>
   ```

5. Push only your own branch, never `main` and never another run's branch:

   ```bash
   git push origin HEAD
   gh pr create --base main --head agent/<role>/<task> --title "..." --body "..."
   ```

6. PR body: what changed and why, command plus result, `git diff --stat`, limits,
   and the trigger when a review was requested. Never force-push a shared branch.
7. Leave the private worktree clean: no uncommitted edits (revert pure tracked
   deletions), or queue its removal with `./agentsctl worktree remove <message-id>
   --branch` / `./agentsctl worktree request`. Never leave a dirty tree behind.
8. Do not merge. The project lead merges under policy; report the PR URL upward.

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

Example: branch `agent/generalist/docs-skills-catalog`, one commit, `gh pr create`
returns `https://github.com/Qwarkster/agents/pull/<n>`.
