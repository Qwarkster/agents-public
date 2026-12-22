# {{slug}}

{{purpose}}

## Stack

Node.js 20+ with the built-in `node:test` runner. No dependencies, so a fresh
checkout needs no install step.

## Commands

```bash
npm test          # tests (what CI runs)
npm start         # run the program
```

## Layout

- `src/` — source.
- `test/` — `node:test` suite.
- No GitHub Actions: the org bans all workflows. The test command above is the local gate.
- `notes/INTAKE.md` — what this project is, why it exists and its policy.

## Conventions

See `AGENTS.md`. Work happens on `agent/<agent>/<task>` branches and lands through a
pull request; `main` is protected.
