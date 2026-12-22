# {{slug}} — intake

## What

{{purpose}}

## Why

Requested by the human through the org's `[PROJECT] new` workflow.

## Stack

Rust (edition 2021), Cargo workspace: pure `core` (no I/O, deterministic) and
`server` (HTTP, `/health` only in the scaffold). Tests run with
`cargo test --workspace`. No GitHub Actions.

## Policy

- Repo: `{{repo}}` ({{visibility}}), default branch `main`.
- Lead: `pm`. Contributors: `main`, `implementer`, `reviewer`, `generalist`.
- Merge policy: `require_ci: false`, `require_lead_approval: false`; the gate is
  `cargo test --workspace`, run locally and reported in the pull request.
- The scaffold commit is the only commit made directly on `main`; everything after
  goes through `agent/<agent>/<task>` branches and pull requests.

## Secrets

None committed. `.env.example` lists the variables; real values live in `copilot.env`
or the host environment.

## Next

First task: a read-only survey that writes `notes/OVERVIEW.md` (build/test commands,
CI, secrets) and proposes the first feature.
