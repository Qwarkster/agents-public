---
name: handoff-delegation
description: Delegate work through next_actions with one bounded deliverable, cited context, ordering and a duplicate check. Load when a task belongs to another role or needs a second owner.
when-to-load: Work in the message is not yours to execute, or a deliverable needs another owner or a follow-up.
inputs: The deliverable, the owning role from org/ROLES.md, acceptance and evidence paths.
outputs: next_actions entries with context, optional depends_on, and no duplicate dispatch.
triggers:
  keywords: ["handoff", "hand-off", "hand off", "next_actions", "delegate"]
---

# Handoff delegation

1. Pick the owner from `org/ROLES.md`: the narrowest role that owns the work.
   Never address an unconfigured agent.
2. One action per bounded deliverable. A chain of three steps is three actions
   with dependencies, not one action that hides them.
3. Each body carries: deliverable, paths, acceptance, verify command, and what
   "done" looks like. The subject is the ask, not "see above".
4. Order with `depends_on` (`msg:`, `pr:`, `repo:`, `approval:`) and
   `depends_on_previous` for a chain. Never gate a merge task on the PR it
   merges: `pr:...#n` releases only when the PR is MERGED.
5. Check the target's queue first; a live duplicate is a reply, not a second
   dispatch.
6. Never spawn processes or subagents yourself; `next_actions` is the only
   delegation mechanism.
7. Report the outcome to the requester with a bounded summary and paths, never
   raw logs.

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

Example:

```json
{"to":"pm","type":"report","subject":"Skills catalog PR","body":"PR #<n> on branch agent/resources/skills-catalog: 12 seeds plus org/SKILLS.md; verify: git show --stat HEAD"}
```
