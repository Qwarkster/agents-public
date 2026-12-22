# Agent conventions — {{slug}}

Read this before changing anything in this repository.

## Workflow

- Never commit directly to `main`; it is protected. Branch as `agent/<agent>/<task>`,
  push, and open a pull request.
- Only the project lead merges, and only when the gate is green.
- Keep changes small and reviewable; one concern per pull request.

## Build and test

```bash
cargo test --workspace
```

Run it before every push. A pull request is not ready while it fails. The
workspace has no third-party crates yet, so the test run needs no network.

## Crates

- `core` is pure: no filesystem, network, clock or OS randomness. Pass inputs in
  and return values; the same seed must always produce the same state.
- `server` owns all I/O and the HTTP surface. Keep handlers thin and route them
  into `core` logic.
- No `.github/workflows/` — the org bans GitHub Actions.

## Secrets

- Never commit credentials. `.env.example` documents the variables; real values
  live in the org's `copilot.env` or the host environment.
- Do not edit `copilot.env` from a run.

## Notes

- `notes/INTAKE.md` — what/why/policy (written at intake).
- `notes/OVERVIEW.md` — stack, build/test, CI and secrets (written by the first survey).
