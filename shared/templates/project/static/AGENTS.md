# Agent conventions — {{slug}}

Read this before changing anything in this repository.

## Workflow

- Never commit directly to `main`; it is protected. Branch as `agent/<agent>/<task>`,
  push, and open a pull request.
- Only the project lead merges, and only when CI is green.
- Keep changes small and reviewable; one concern per pull request.

## Build and test

There is no build step. Tests are plain `node:test` files that read the HTML and
assets from disk:

```bash
npm test
```

CI runs exactly that command. A pull request is not ready while it fails.

## Secrets

- Never commit credentials. `.env.example` documents the variables; real values live in
  the org's `copilot.env` or the host environment.
- Do not edit `copilot.env` from a run.

## Notes

- `notes/INTAKE.md` — what/why/policy (written at intake).
- `notes/OVERVIEW.md` — stack, build/test, CI and secrets (written by the first survey).
