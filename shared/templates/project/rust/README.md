# {{slug}}

{{purpose}}

## Stack

Rust (edition 2021) with a Cargo workspace and no third-party crates in the
scaffold. `core` is pure and deterministic; `server` is the HTTP entry point.
There is no GitHub Actions workflow: the org bans workflows, so the test command
below is the gate.

## Commands

```bash
cargo test --workspace              # unit + integration tests (the gate)
cargo run -p {{slug}}-server        # serve http://127.0.0.1:8080/health
```

`BIND_ADDR` overrides the listen address (see `.env.example`). A fresh checkout
needs no install step beyond a Rust toolchain.

## Layout

- `Cargo.toml` — the workspace (`core` and `server` members).
- `core/` — pure domain logic: no I/O, no clock, no OS randomness. Same seed,
  same result.
- `server/` — minimal HTTP surface; the scaffold ships only `/` and `/health`.
- `notes/INTAKE.md` — what this project is, why it exists and its policy.
- `Cargo.lock` — committed, because the workspace produces a binary.

## Conventions

See `AGENTS.md`. Work happens on `agent/<agent>/<task>` branches and lands through a
pull request; `main` is protected.
