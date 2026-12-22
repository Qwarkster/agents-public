# Projects

A project is a repository the org is allowed to work on, plus the policy for doing so.
The registry is `system/config/org.json` (JSON, validated at load); this folder holds
notes that agents read as prose.

Add a project:

0. From scratch? `./agentsctl project new --slug <slug> --template python|node|static|godot|rust`
   (dry run; add `--apply`) does steps 1–3 below plus the scaffold, the GitHub repo,
   branch protection and the sandbox grant. See `org/WORKFLOWS.md`.
1. Register it in `system/config/org.json`:

```json
"projects": {
  "my-app": {
    "repo": "github.com/example-org/my-app",
    "path": "../my-app",
    "lead": "pm-my-app",
    "contributors": ["implementer"],
    "worktrees": "projects/my-app/worktrees",
    "branch_prefix": "agent/{agent}/{task}",
    "worktree_base": "HEAD",
    "setup": ["npm ci"],
    "allow": ["write", "shell(git:*)", "shell(gh:*)", "shell(pnpm:*)"],
    "deny": ["shell(gh pr merge)", "shell(git push --force)"],
    "max_credits": 150,
    "merge_policy": {
      "require_ci": false,
      "require_lead_approval": true,
      "protected_paths": ["infra/**", ".github/**"],
      "definition_of_done": ["tests pass", "docs updated"]
    }
  }
}
```

2. Create `projects/my-app/notes/` for context an agent should read before working.
3. Send work with `--project my-app` so the policy, cwd and prompt context apply.

Rules of the road:

- Exactly one `lead`; only the lead merges. `lead` and `contributors` must be configured
  agents or `org.json` fails to load.
- Contributors branch as `agent/<agent>/<task>`, push, and open a PR. Never push to
  `main`.
- A project's `allow` replaces the agent's `allow`; `deny` is unioned. Deny always wins.
- `path` is the checkout the project lives in; a relative path resolves against the
  org home (the checkout root), so `../<slug>` is the site-neutral sibling layout.
  Each task thread gets its own git
  worktree under `worktrees` (default `<repo>.worktrees/`) on branch
  `branch_prefix` (default `agent/{agent}/{task}`), so several agents can work at once.
- `worktree_base` is the ref new worktrees start from (default `HEAD`).
- `setup` lists shell commands that prepare the checkout (`"setup": ["npm ci"]`).
  They run once per checkout before the agent starts, sequentially and with a
  per-command timeout, and a failing command fails the run naming the command and its
  exit code. A stamp under `runtime/setup/` (keyed by project, command list and
  checkout) skips an unchanged second run. `./agentsctl project doctor`
  `[--project <slug>] [--json]` re-runs it on demand and exits nonzero on failure.
- If `path` is missing or does not exist, the run still starts from the org root, but
  the prompt flags it as `MISSING on this host` and the checkout is **not** added as an
  allowed dir. Do not do code work in that state; fix the checkout on the host first.
- Sandboxed shell commands only see the cwd, the project checkout and
  `workspace.extra_dirs` (top-level in `org.json`). Add a parent such as
  `/home/user/projects` there to make sibling project folders visible to every run.
  The grant is read/write, so only add folders you trust.
- `isolation` is `host` today; `container` is reserved for when a container runtime is
  available.
