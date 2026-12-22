# {{slug}} — intake

## What

{{purpose}}

## Why

Requested by the human through the org's `[PROJECT] new` workflow.

## Stack

Godot 4.7-stable, GDScript, `gl_compatibility` renderer. Headless verification
with `bash tools/verify.sh`; no GitHub Actions.

## Policy

- Repo: `{{repo}}` ({{visibility}}), default branch `main`.
- Lead: `pm`. Contributors: `main`, `implementer`, `reviewer`, `generalist`.
- Merge policy: CI required, lead approval not required.
- The scaffold commit is the only commit made directly on `main`; everything after
  goes through `agent/<agent>/<task>` branches and pull requests.

## Secrets

None committed. `.env.example` lists the variables; real values live in
`copilot.env` or the host environment. `GODOT_BIN` and `XDG_DATA_HOME` are host
paths.

## Verify

```bash
bash tools/verify.sh    # import, parse every .gd, run tests; no display needed
```

## Next

First task: a read-only survey that writes `notes/OVERVIEW.md` (build/test
commands, CI, secrets) and proposes the first feature.
