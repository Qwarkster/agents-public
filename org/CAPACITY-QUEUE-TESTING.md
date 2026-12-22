# Capacity view: is test/QA a lane or a role?

Companion to ops's engine-side plan set (`notes/QUEUE-PLANS.md`) and to the human's
queue-management request (web `msg_17951458648080b9e7a`). Scope: the **workforce** side
of carving out a test/QA step. No roster change is made here; this is a recommendation
with a measurable trigger.

## Decision (2026-11-21, adopted by `main`)

`triage`'s memo `msg_1795317156873509aea` was adopted on 2026-11-21:

- **B — tiered/scoped testing: policy now.** Scoped tests locally via
  `./agentsctl pr tests <n>`; the full 291-test suite only at the lead's pre-merge gate;
  the scoped command goes in the PR body. CI is **not** a fallback and there is no
  release exception — GitHub Actions must not be used at all, including
  `workflow_dispatch` and tag/release triggers (human directive 2026-12-02).
- **E — network tests behind `AGENTS_NETWORK_TESTS` plus short timeouts: in flight** with
  `ops`.
- **D — dependency-aware dispatch: deferred, not rejected.** Revisit only if measured
  worker waits still exceed ~2 min per task after B and E land.
- **A (waiting state + async resume) and C (dedicated test-runner role): rejected for now.**
  C would reverse the 2026-11-19 staffing decision below.

Policy is in force once `generalist` resolves the `WORKFLOWS.md` contradiction (the
"scoped by default" section vs the full-suite-in-every-PR-body paragraph).

### Acceptance metrics

| Metric | Baseline | Target |
|---|---|---|
| Median worker wall-clock blocked on tests per task | ~4-5 min | <60s |
| Tasks/hour | current | No regression (measure 5 working days) |
| PR bodies showing a scoped command | unknown | >80% within 5 working days |


## Question

If a full-test step is handed off and results come back while ops keeps working, should
that be (1) no new role — re-route existing capacity, (2) a part-time lane on an existing
agent, or (3) a new tester role?

## Recommendation: (2) a named test lane on an idle existing agent — zero new roles

Specifically: a **`generalist` "run-and-report" lane**, with `reviewer` as the variant when
the test run must be independent of the author. `implementer` keeps writing the tests.

This is (2) over (1) only because a lane carries a contract (who runs, what comes back,
what it never does); the routing side lives in `ROLES.md` routing rule 12 and the
capacity used is identical to (1). It is not (3) because the
work is mechanical execution of a suite we already have, with no surface to own and no
merge authority — the bar in `org/ROLES.md` ("recurring, distinct skill set") is not met.

### Why not a tester role (`generalist` is free)

| Evidence (2026-11-19/20, `./agentsctl status`) | Implication |
|---|---|
| `ops` 9 queued / 1 running; every other worker idle (generalist, implementer, reviewer, frontend, clerk, researcher, triage) | The bottleneck is **one inbox and one in-flight slot**, not total worker count |
| 8 idle agents against 3 worker slots (`AGENTS_MAX_PARALLEL=4` on this host) | A new role adds a mailbox, not capacity |
| Test authoring already happens inside the change (PR #70: 10 tests for `/api/queue`, suite 234 OK) | The missing piece is *who runs and reports*, not new test skill |
| Serial suite cost measured this run on a busy host: `test_web_queue` 57s, `test_runs_failed` 49s, `test_web_backlog` 36s, `test_delivery_html` 27s, `test_core` >60s (truncated) | A full run occupies a whole worker slot for minutes — so the value is running it **on another agent**, in parallel with the next change |
| `frontend` is on probation until the 2026-12-19 review | Adding a second unvalidated role at the same time muddies both reviews |

A carved-out lane buys **parallelism**, not headcount. The correct conclusion from "idle
generalist + idle reviewer + 9-deep ops queue" is routing, not hiring.

### Lane definition (fits an existing role, no profile change)

- **Owner:** `generalist` by default (`reviewer` when independence from the author matters,
  e.g. control-plane or by-policy PRs). `main`/project leads route test requests there.
- **Inputs:** branch or PR ref, the command (`python3 -m unittest discover -s system/tests`),
  and the acceptance criteria to check.
- **Outputs:** pass/fail per file with counts, wall time, first failure verbatim, and a
  one-line verdict returned to the requester and the owning lead — not a fix.
- **Non-goals:** no test authoring (that stays with `implementer`), no fixes on the
  tested branch, no merge, no ownership of CI config (that is `ops`), no second opinion
  where `reviewer` already has one.
- **Boundary:** one lane request per run; if the suite grows past a single slot's budget,
  that is a sharding/hosting question and belongs to `ops`, not a new role.

## Requesting a test-lane run (operator syntax)

`messages.lane` is a routing label, not a role: `lane='test'` marks a **child**
message that an existing idle agent runs and reports on. A request is one command,
issued from the requester's own run while its parent message is still in flight:

```bash
./agentsctl test request \
  --parent <your message id> \
  --to generalist \
  --branch <branch> --pr <number> \
  --commands "python3 -m unittest system.tests.test_core -v" \
  --acceptance "suite green, no skips" \
  --json
```

Fields:

- `--parent` — the requester's own message id (the `- message id:` line of the run
  prompt; a unique prefix is accepted). It must not be terminal. Parking a live
  message is what frees the slot, so use your own.
- `--to` — `generalist` by default; `reviewer` when the run must be independent of
  the author (control-plane or by-policy PRs).
- `--branch`, `--pr`, `--commands`, `--acceptance` — copied into the child's `refs`.
  Repeat `--commands` for several commands. No supervisor config, org.json entry or
  runner identity is involved.

What the supervisor does, with no requester action:

1. The parent moves to `waiting`: the lease and claim are cleared, so **the worker
   slot is free immediately** (dispatch claims only `queued`). A `lane='test'` child
   is queued with `parent_id` set. Both rows change in one transaction.
2. The child is dispatched like any other task; the lane agent runs the commands and
   returns pass/fail with the log path in its result.
3. `resolve_waiting` requeues the parent once the child is terminal and writes
   `refs.test_result = {child_id, state, verdict, subject, summary, log_path, log_bytes}`.
   `verdict` is `pass` for `done`, `fail` for `failed`/`dead`. A green child whose run
   left a 0-byte or missing log is downgraded to `fail` with `log_empty: true` — an
   empty log cannot verify what the lane ran, so it is never pass evidence.
4. The parent is dispatched again; its prompt renders `refs:` including
   `test_result`, so the requester resumes with the outcome and never polls.

Failure modes and edges:

- **Deadline:** `AGENTS_TEST_DEADLINE` (default 2700s), measured from the moment the
  parent parks — so it includes queue wait. A parent past it is dead-lettered with
  `test lane deadline exceeded` and its child cancelled so a late return cannot
  resurrect it. A backlogged lane agent can eat the whole budget before the child is
  even claimed (observed 2026-11-22: a generalist child expired unclaimed at 45 min);
  route to an idle agent, or raise the deadline above the agent's expected backlog.
- **Retry:** `./agentsctl retry <parent>` cancels the outstanding child and clears
  `lane`; the next request creates a new attempt (the attempt counter is part of the
  child's idempotency key).
- **Double request:** an in-flight child is reused, so requesting twice parks once.
- **Inspect:** `./agentsctl show <parent>` (state + `refs.test_result`) and
  `./agentsctl logs <run id>` for the transcript.

## Trigger that would justify a role later

Propose a `tester`/QA role only if **any** of these holds, measured over two weeks (and
re-checked at the 2026-12-19 roster review, alongside `frontend`):

1. **Sustained saturation:** ≥3 test-lane requests queued (or >1 scheduling cycle of wait)
   on `generalist` *and* `reviewer` simultaneously, for 10 of 14 days — i.e. the lane
   competes with unrelated generalist work.
2. **Distinct recurring work appears:** a coverage/flakiness backlog (new tests, quarantine
   triage, suite runtime work) that survives three separate tickets — that is test
   *engineering*, and its first home should be a decision between `ops` (CI/hosting) and a
   role, not a default to "tester".
3. **Suite outgrows one slot:** full run consistently exceeds ~15 minutes, needing sharding
   or parallel hosts — likely `ops` infrastructure work before it is a role.
4. **Independence becomes policy:** merge policy starts requiring tests run by an agent that
   never touched the branch, at a frequency the `reviewer` cannot absorb.

If none holds by 2026-12-19, keep the lane and record it in `ROLES.md` routing rather than
the catalog.

## Measurement that would change this recommendation

| Metric | Baseline (2026-11-19/20) | Target if the lane works | What a miss means |
|---|---|---|---|
| `ops` queue depth (`./agentsctl status`) | 9 queued / 1 running | <4 sustained, and never >6 | Lane is aimed at the wrong constraint; fix routing, not roles |
| Test wait time (test request created → results posted) | Authors run their own, serially, after the code is done | <1 scheduling cycle (results in the same dispatch round) | Handoff overhead exceeds the parallelism gained → collapse lane to (1) |
| Throughput (PRs merged/day; open→merge time) | Recent days show multi-PR days (e.g. #69, #70, #97, #99) | No regression, with more changes in flight at once | Lane is stealing slots from implementation |
| Rework rate (PRs failing the suite after review) | Not tracked | Falling, because fixes start during implementation | Tests are being deferred, not parallelised |
| Lane utilisation split (`generalist` vs `reviewer`) | n/a | One agent absorbs it | Both saturated → trigger 1 is live; revisit the role question |

**The single number that would flip me to (3):** test-lane queue depth ≥3 with both lane
owners busy for two weeks while implementation work waits. That converts testing from a
scheduling problem into a capacity problem, and only then is a role cheaper than routing.
