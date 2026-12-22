---
name: ops-actions-policy
description: GitHub Actions release-only policy audit commands (local, remote, per-repo trigger minutes). Load before touching CI or after merging a CI change.
---

# GitHub Actions policy audit

Run before touching CI or after merging a CI change:

```bash
python3 system/tools/check_actions_policy.py          # local checkouts + registry
python3 system/tools/check_actions_policy.py --remote # + GitHub triggers/protection
python3 -m unittest system.tests.test_actions_policy -v
```

Exit 1 lists each violating repo/workflow. Minutes per repo/trigger, last 14 days:

```bash
gh api "repos/example-org/<repo>/actions/runs?created=%3E%3D$(date -u -d '14 days ago' +%FT%TZ)&per_page=100" \
  --jq '.workflow_runs[] | [.event, .created_at, .conclusion] | @tsv'
```

Runs whose actor is the shared `example-org` account and whose event is `push` or
`pull_request` are automatic: they are not human dispatches and that is the "without
auth" pattern. `schedule` runs would mean a cron trigger exists in a workflow file.
