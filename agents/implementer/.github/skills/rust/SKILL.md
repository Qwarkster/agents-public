---
name: rust
description: Rust service work — cargo workspace layout, axum/askama/sqlx patterns, auth/session safety, migrations, error handling, clippy/fmt and scoped test commands.
---

# Rust delivery loop

One lane: a Rust service in a cargo workspace, verified with `fmt`, `clippy` and scoped
tests. The stack below uses axum + sqlx + server-rendered templates as the default
example; the plan still decides the open choices (see §8).

## 0. Entry check and pinned toolchain

```sh
rustc --version
cargo --version
grep -A2 '\[toolchain\]' rust-toolchain.toml 2>/dev/null || echo "no rust-toolchain.toml"
```

- Every repo pins its toolchain in `rust-toolchain.toml` (channel plus `rustfmt` and
  `clippy` components). Do not install, upgrade or switch toolchains in a task branch.
- If the pin does not resolve, stop and report to `ops`; never edit `.cargo/config.toml`,
  `RUSTUP_HOME` or a global toolchain to make a build pass.

## 1. Workspace and crate boundaries

```
Cargo.toml            # [workspace] members, shared [workspace.dependencies], lints
rust-toolchain.toml   # pinned channel, rustfmt + clippy
crates/app/           # binary: router, handlers, templates
crates/domain/        # pure types and business rules; no I/O
crates/store/         # sqlx queries, migrations/, repositories
crates/auth/          # password hashing, sessions, CSRF
migrations/           # sqlx migrations; path pinned in sqlx config
tests/                # integration tests per crate (tests/*.rs)
```

- Put a dependency in `[workspace.dependencies]` once and inherit it with
  `{ workspace = true }`; two versions of the same crate is a defect.
- `domain` must not depend on axum, sqlx or a template engine; it stays testable without a
  database or a socket.
- Keep handlers thin: parse and validate input, call domain/store, render a response. SQL
  in a handler or HTML in a service is a review finding.
- Do not create a new crate for one module; add a module inside the owning crate.

## 2. Error handling

- Handlers return `Result<Response, AppError>`; `AppError` implements `IntoResponse` and
  maps each variant to a status, a log line and a user-safe body.
- No `unwrap()`, `expect()` or panic on request data, database results or IO — use `?`.
  `expect` is acceptable only on a startup invariant (bind address, config parse) that
  must abort the process.
- Use a typed error enum per crate (`thiserror`) and keep the source chain; do not return
  `anyhow::Error` across a public API boundary.
- Log the internal error with its source; return a generic message and correlation id to
  the client. Never echo SQL, paths or backend text into a response.

## 3. sqlx migration discipline

- Migrations live in `migrations/`, named `YYYYMMDDHHMMSS_description.sql`, forward-only.
  One logical change per migration; never edit an applied migration.
- Run `sqlx migrate run` before tests against a throwaway database; tests build from a
  clean schema, not from production data.
- Use explicitly typed queries (`query!`, `query_as!`) or hand-written row structs; never
  string-format SQL. Bind every value as a parameter — a `format!` into SQL is an
  injection defect.
- Make migrations reversible where the plan asks for it (a down script or a paired
  rollback note); state schema and data changes separately.
- Destructive changes (drop column/table, rewrite) need a plan and a backup step; do not
  ship them in the same migration as feature work.

## 4. Auth and sessions

- Passwords: argon2id via `argon2` (`PasswordHasher`/`PasswordVerifier`); store the PHC
  string, never the plaintext or a fast hash. Compare with the verifier's constant-time
  check, not `==`.
- Session tokens are random (OS CSPRNG), opaque, and stored hashed server-side; rotate on
  privilege change and delete on logout.
- Cookies: `HttpOnly`, `Secure`, `SameSite=Lax` (or `Strict`), scoped `Path=/`, and a
  bounded `Max-Age`. Do not put roles or user ids in an unsigned cookie.
- CSRF: state-changing requests carry a per-session token checked server-side, or use a
  `SameSite` cookie plus an origin/`Sec-Fetch-Site` check. Never trust `Referer` alone.
- Authorization is checked server-side on every request that touches another user's data;
  never rely on hiding a control in a template.

## 5. HTTP hardening (tower)

- Apply `tower_http::timeout::TimeoutLayer` to the router and a request body limit
  (`RequestBodyLimitLayer` or `DefaultBodyLimit`) — a handler never reads an unbounded body.
- Set response headers for clickjacking and content type; put rate limiting on login and
  other credential endpoints.
- Bind to the configured address. Do not add `--allow-all-paths`-style relaxations or
  disable certificate/peer checks to make a local run pass.

## 6. Verification commands (run from the workspace root)

```sh
cargo fmt --check
cargo clippy --workspace --all-targets -- -D warnings
cargo test -p <crate>
```

- Run `fmt` and `clippy` over the workspace; run tests scoped to the changed crate first,
  then the workspace suite when the change crosses crate boundaries.
- Integration tests that need a database use a disposable instance started by the test
  harness/config; they must not fetch from the network.
- Paste exact commands, pass/fail counts and exit codes in the PR body.

## 7. Secrets

- Config and secrets come from the environment or a gitignored `.env` provisioned by
  `ops`; never commit keys, tokens, credentialed database URLs or session secrets.
- Do not log secrets, password fields, full cookies, session ids, or SQL parameters that
  carry credentials. Log identifiers, not values.
- A test fixture secret must be obviously fake and scoped to the test.

## 8. Plan decisions (do not pre-empt)

The product plan is not accepted yet. Treat these as decisions, not defaults:

- **Database:** SQLite vs Postgres. Both use sqlx; the plan picks the URL scheme, migration
  dialect and test fixture.
- **Templates:** server-rendered askama vs an SPA. The default example is askama; do not
  add a frontend build toolchain or a JS framework before the plan chooses.
- **Auth/session mechanism** beyond the constraints in §4, and any admin bootstrap flow.

## 9. Do not

- Do not add a new global dependency, a new crate or a build script without plan approval.
- Do not run `cargo add` against the workspace; propose the dependency in the PR instead.
- Do not use `--allow-all-paths` or any flag that disables path/sandbox checks.
- Do not write tests that fetch from the network; no live third-party calls.
- Do not `unwrap()` request/data paths, add `#[allow]` for a clippy lint without a stated
  reason, or commit a failing `fmt`.
- Do not merge; the project lead merges under policy.

## 10. Hand off

- Toolchain, runner or database service problems → `ops`.
- Independent review → `reviewer` (auth/migration checklist in its capability sheet).
- Merge → project lead (`pm`).
