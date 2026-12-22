# {{slug}}

{{purpose}}

## Stack

Python 3.10+ with the standard library only. Tests use `unittest`, so a fresh
checkout needs no install step.

## Commands

```bash
python3 -m unittest discover -s tests -v   # tests (what CI runs)
python3 -m {{module}}                      # run the program
```

## Layout

- `{{module}}/` — package source.
- `tests/` — `unittest` suite.
- No GitHub Actions: the org bans all workflows. The test command above is the local gate.
- `notes/INTAKE.md` — what this project is, why it exists and its policy.

## Conventions

See `AGENTS.md`. Work happens on `agent/<agent>/<task>` branches and lands through a
pull request; `main` is protected.
