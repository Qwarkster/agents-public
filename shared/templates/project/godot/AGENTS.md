# Agent conventions — {{slug}}

Read this before changing anything in this repository. Godot projects fail in
ways that plain code does not, so the rules below are not optional.

## Workflow

- Never commit directly to `main`; it is protected. Branch as `agent/<agent>/<task>`,
  push, and open a pull request.
- Only the project lead merges, and only when the gate is green.
- Keep changes small and reviewable; one concern per pull request.
- Run `bash tools/verify.sh` before every push. It needs no display and no network.

## Build and test

```bash
bash tools/verify.sh            # import + parse + tests; the gate
bash tools/verify.sh --check    # parse only, fastest feedback
bash tools/verify.sh --export   # also produce build/linux/{{slug}}.x86_64
```

`verify.sh` imports only when there are importable assets, runs `--check-only` on
every tracked `.gd`, then runs `tests/run_tests.gd` with `--seed=1234`. A parse
error or a failing test is a non-zero exit; so is any `SCRIPT ERROR` in the log,
because Godot can exit 0 after a script error.

## Scenes and assets

- Keep `main.tscn` a single root node and build nodes in code. Every hand-edited
  node name, `parent` path or `uid://` reference is a future breakage.
- If you must touch a `.tscn`, let Godot write it (open it in the editor or run
  `--import`); never hand-rename nodes or hand-edit `uid://` values.
- No binary art, audio or font files. Draw from data and synthesize SFX at load
  (`AudioStreamWAV`) so the repository stays reviewable and license-clean.
- No `.github/workflows/` — the org bans GitHub Actions.

## Determinism

- `src/core/` holds pure logic: no scene nodes, no `Time`, no `OS.get_ticks_*`,
  no `RandomNumberGenerator`, no `Input` reads.
- Pass an input snapshot into a fixed-tick `step(input)`; the render layer adapts it.
- Tests must not depend on wall-clock time or frame rate.

## Secrets

- Never commit credentials. `.env.example` documents the variables; real values
  live in the org's `copilot.env` or the host environment.
- `GODOT_BIN` and `XDG_DATA_HOME` are host paths, never repository files.
- Do not edit `copilot.env` from a run.

## Notes

- `notes/INTAKE.md` — what/why/policy (written at intake).
- `notes/OVERVIEW.md` — stack, build/test, CI and secrets (written by the first survey).
