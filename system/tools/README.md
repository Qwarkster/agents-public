# system/tools

Operational gates and reports that run outside the supervisor loop.

## token_gate.py — prompt token/cost regression gate (SI-040)

`token_gate.py` guards the assembled prompt against silent growth. It tokenizes a
committed set of representative prompts, compares the counts with a committed
baseline, and fails when any scenario — or the whole set — grows by more than
**10%** over the baseline.

```bash
python3 system/tools/token_gate.py --check          # gate (exit 1 on regression)
python3 system/tools/token_gate.py --check --json   # machine-readable report
```

The run is offline and deterministic: no network, no model call and no tokenizer
download. The counter (`offline-bpe-approx-v1`) approximates a BPE tokenizer —
ASCII word runs become one token per four characters, punctuation one token
each — which is enough to detect relative prompt growth on any machine, including
a fresh CI runner without `tiktoken` or its cached encoding files. Counts are a
regression signal, not a billing figure; cost tracks tokens monotonically.

Exit codes: `0` pass, `1` regression, `2` missing/invalid fixture or baseline.
A scenario with no baseline entry fails closed, so a new prompt cannot enter the
set unmeasured.

### Fixtures

| Path | Purpose |
| --- | --- |
| `system/tests/fixtures/token_gate/scenarios.json` | Representative assembled prompts (system, agent prompt, project facts, memory, history, message, result contract) for generalist, implementer, reviewer, handoff and pm-digest runs. Paraphrased from real prompt sections; no credentials, inbox bodies or personal data. |
| `system/tests/fixtures/token_gate/baseline.json` | Per-scenario, per-segment and total token counts, plus the tokenizer id and default tolerance. Contains no timestamps, so regeneration is byte-stable. |

### Refreshing the baseline

Change the fixtures (or accept a prompt change), then regenerate and commit the
baseline in the same pull request:

```bash
python3 system/tools/token_gate.py --update-baseline
python3 system/tools/token_gate.py --check
```

`--update-baseline` prints a reminder; the file is written to
`system/tests/fixtures/token_gate/baseline.json`.

**Baseline bump rule:** a pull request that changes `baseline.json` must state in
its body which scenario grew, by how much (`+N tokens, +X%`) and why the growth
is intentional — for example new mandatory instructions, a new memory block, or a
new scenario. A baseline bump without that note is a review blocker; the gate
itself cannot tell an intended growth from a regression.

Never edit `baseline.json` by hand, and never raise the gate tolerance to make a
pull request pass.

### CI wiring

There is no CI step: GitHub Actions is banned org-wide (human directive
2026-12-02, `shared.ci-release-only-supersedes-require-ci-scope` superseded), so
no workflow file may exist. The gate runs in `system/tests/test_token_gate.py` on
every local suite run; that result is what contributors paste into the PR body as
local test evidence, and `system/tools/check_actions_policy.py` fails if any
workflow reappears.

Tests:

```bash
python3 -m pytest system/tests/test_token_gate.py
python3 -m unittest system.tests.test_token_gate -v
```

## agentsctl concise responses (SI-059)

The noisy read verbs accept an opt-in compact mode, requested per call with
`--concise` (or `--format concise` for `backlog` and `metrics`):

```bash
./agentsctl ls --concise
./agentsctl backlog --format concise
./agentsctl show <id> --concise
./agentsctl metrics --format concise
./agentsctl memory search <query> --concise
./agentsctl memory keys --concise
```

Default output is unchanged: only an explicit flag switches modes, so hooks and
existing scripts keep working. A concise record keeps the fields an agent acts on
(state, owner/assignee, subject/title, PR/branch reference and a `next:` command)
and drops timestamps, absolute paths and table padding. Error text names the next
corrective command (for example `unknown id 'SI-999'; run ./agentsctl backlog to
list ids`).

`system/tests/fixtures/token_gate/responses.json` holds canned verb payloads, and
`python3 system/tools/token_gate.py --responses` measures detailed versus concise
bytes per verb, failing when the median per-verb reduction drops below 30% or when
a stored detailed byte count drifts. `--check` still guards prompt tokens
independently, so this mode does not change the SI-040 baseline.

## run_length_stats.py — per-run run-length distribution (SI-060 phase 1)

`run_length_stats.py` reports p50/p95/max fresh input tokens (non-cached prompt
tokens), wall time and turn count per run over a stated window, plus an advisory
stop-loss threshold. It is read-only and offline, and it enforces nothing:
phase 1 is measurement, the threshold is a pm/main decision.

```bash
python3 system/tools/run_length_stats.py --days 7        # table
python3 system/tools/run_length_stats.py --days 7 --json # machine-readable
```

## check_bearing.py — tracked-tree Upstream bearing guard

`check_bearing.py` fails when a tracked file still matches the Upstream sweep
pattern set, so a redaction regression cannot reach `main` unnoticed. The pattern
set is a host-local, mode-0600 file and is never committed; when it is absent the
guard prints `skipped` and exits 0, so CI and fresh clones stay green.

```bash
python3 system/tools/check_bearing.py             # working tree
python3 system/tools/check_bearing.py --ref HEAD  # one commit
python3 system/tools/check_bearing.py --json      # machine-readable report
```

The pattern file defaults to `~/.cache/private-quarantine/sweep-patterns.txt`
and can be overridden with `--patterns` or `$PRIVATE_SWEEP_PATTERNS`.

Exit codes: `0` clean or skipped, `1` at least one bearing file, `2` git or
pattern error.

### Known-benign exclusions

A file that matches the pattern set without holding an identifier may be listed
in `KNOWN_BENIGN` with a one-line reason. A real identifier is redacted or
quarantined, never excluded.

Tests:

```bash
python3 -m pytest system/tests/test_bearing_guard.py
python3 -m unittest system.tests.test_bearing_guard -v
```

## doc_anchors.py — doc-anchor check, resolve and refresh helper

`doc_anchors.py` replaces the ad-hoc python scripts that refreshed `path:line`
anchors in Track 4 docs. It resolves names against the git-tracked file list for
a named ref (`git ls-files` for `worktree`, `git ls-tree` for a branch/commit),
never against a working-tree walk, so an ambiguous basename such as
`index.html` resolves the same way every time.

```bash
python3 system/tools/doc_anchors.py check docs/foo.md --ref origin/main
python3 system/tools/doc_anchors.py resolve index.html --ref origin/main
python3 system/tools/doc_anchors.py refresh docs/foo.md --base-ref <old-ref> [--write]
```

Resolution rule: an exact repo-relative tracked path wins; otherwise the matching
suffix candidates (`<name>` or `*/<name>`) are ranked by fewest path components,
then shortest path, then lexicographic order. The chosen path is printed with the
full candidate list so an ambiguous pick stays visible.

`check` flags unresolved targets and line ranges outside the target file at
`--ref` (exit 1 when stale). `refresh` maps anchors from `--base-ref` to `--ref`
using a line diff, reports moved/gone anchors, and rewrites markdown only with
`--write`. All commands accept `--json`.

Tests:

```bash
python3 -m unittest system.tests.test_doc_anchors -v
```
