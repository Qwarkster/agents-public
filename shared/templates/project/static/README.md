# {{slug}}

{{purpose}}

## Stack

Static HTML/CSS/JS. No build step; tests use the built-in `node:test` runner.

## Commands

```bash
npm test          # tests (what CI runs)
python3 -m http.server 8000   # preview at http://localhost:8000
```

## Layout

- `index.html` — the page.
- `assets/` — styles and scripts.
- `test/` — `node:test` suite.
- No GitHub Actions: the org bans all workflows. The test command above is the local gate.
- `notes/INTAKE.md` — what this project is, why it exists and its policy.

## Conventions

See `AGENTS.md`. Work happens on `agent/<agent>/<task>` branches and lands through a
pull request; `main` is protected.
