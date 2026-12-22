# Canonical eval suite (SI-133)

`agentsctl eval run --suite canonical` measures the shipped org mechanisms on
twenty canonical tasks, five categories by four tasks each:

| Category | Mechanism |
|---|---|
| dispatch | `dispatch_routing` classification against `system/config/routing.json` |
| gate | `gates.verdict` and `gates.validate_deps` on a seeded SQLite DB |
| create/edit | `system/hooks/guard-tool.py` create preflight |
| result contract | `result_guard.validate_result`, `shape_warnings`, `lint_artifacts` |
| merge scope | `cli.evaluate_pr` merge-readiness policy |

Every role on the roster owns at least one task, so the report has a row per
role.

## Commands

    ./agentsctl eval run --suite canonical --json
    ./agentsctl eval run --suite canonical --trials 4
    python3 -m unittest system.tests.test_eval_suite -v

The JSON report carries top-level `pass^1` and `pass^4` plus `by_role` and
`by_category` blocks with the same two values. The command exits 1 when either
metric is below 1.0 unless `--allow-failures` is passed. CI stays advisory per
`org.ci-advisory-not-gating`.

## pass^k

`pass^k` is the tau-bench estimator `C(c, k) / C(n, k)`: with `c` successes in
`n` trials, it is the probability that all `k` trials of a task succeed. With
the default `n = k = 4` a task scores `pass^4 = 1` only when all four trials
pass. `pass^1` is the per-task success rate. Both are macro means over the
tasks in scope (overall, per role, per category).

`--trials` below 4 leaves `pass^4` unset (`null`); it is never weakened to a
pass^1-only number.

## Determinism and the fixture repo

Each trial builds a seeded fixture repo from `seed + trial` (default base seed
`133000`): PR numbers, message ids, file names and content move with the seed,
and the repo is committed with fixed identities and a fixed date, so the same
seed gives the same fixture digest and commit hash. Two runs with the same
`--seed` are directly comparable; changing the seed changes the comparison
basis, so record it with every report.

The suite is offline. It runs the local guard and local `git init` only; no
`gh`, no network. `test_eval_suite` runs the whole suite with Python sockets
patched to raise.

## Schedule

`sched_eval_weekly` is registered in `system/config/org.json` but **disabled**.
Enabling a recurring spend is a human call: this row follows the same rule as
`sched_self_improvement`, which is enabled at `every: 15m` per the 2026-12-20
human directive (msg_17978021467096c23b5). Run the weekly suite on demand until
a human says otherwise.
