# Gating: work does not start on an unmet prerequisite

Status: proposed by `ops` 2026-12-05 (PR to `Qwarkster/agents`; slice 1 implemented;
chain declarations, `agentsctl chain` and release-anchored deadlines added 2026-12-05).
Owners: `ops` owns the mechanism, `resources` owns the dispatch/workflow policy
(`org/WORKFLOWS.md`), `pm` merges. This note is decision-ready, not final policy.

## Why

The falling-blocks intake (2026-12-05) is the worked example. `W2/M0` — bootstrap the
`example-org/falling-blocks` repo (msg_1796445863620ee9f97) — sat queued, while `M1`–`M4`
were dispatched to `implementer` anyway. Each dependent burned a run to discover the
repo/checkout absent (shared facts `project.falling-blocks-m1-gate`, `-m2-gate`,
`-m3-gate`). Nothing was wrong with the ordering intent: the wave table's `deps` column
said M1 depended on M0. The defect is that **nothing enforced it** — the dependency was
rendered, never read at dispatch.

Gating turns "please run these in order" into a scheduler fact: a dependent that declares
a prerequisite is not claimable until that prerequisite is satisfied, so the first thing
it can spend is zero runs — not one wasted run.

### What gating should have done for falling-blocks

- `W2/M0` (repo bootstrap) is a **prerequisite item** and outranks its dependents.
- `M1`–`M4` are created with `depends_on: ["repo:example-org/falling-blocks"]` (or
  `msg:<W2/M0 id>`). They sit `gated` in `queued`, with no lease and no run, visible as
  `gated on repo:example-org/falling-blocks`.
- The tick that makes the repo exist (and the bootstrap message end `done`) releases all
  four exactly once; they become claimable in the same dispatch pass, no manual retry.
- If bootstrap had failed, each dependent escalates at its deadline as `needs_input`
  naming the blocker, instead of hanging behind a dead prerequisite.
- If a `msg:` prerequisite is `cancelled` (for example a coalesced duplicate), it can
  never reach `done`, so its dependents escalate to `needs_input` on the next claim
  sweep instead of waiting out `gate_deadline`. Re-dispatch the work before releasing
  them.

This does not rewrite that live wave. It states what the mechanism would have done and
what the next intake should declare.

## Where a dependency is declared

One canonical shape, stored once, consumed by every layer:

```json
"refs": {
  "depends_on": ["msg_1796445863620ee9f97", "repo:example-org/falling-blocks"],
  "gate_deadline": "2026-12-06T05:00:00Z"
}
```

- **Message enqueue/dispatch** (slice 1, shipped): `refs.depends_on` on the envelope.
  CLI: `./agentsctl send … --depends-on <precondition>` (repeatable),
  `--gate-deadline <ISO UTC|auto:+48h>` (optional, see *Release-anchored deadlines*),
  `--gate-slack <48h|2d>` (shorthand for `auto:+48h`).
- **Delegated actions** (`result.json` `next_actions`): the same declaration, plus
  `depends_on_previous` so a lead can build a successor without knowing ids that do not
  exist yet (see *Chains*).
- **Chain file** (`agentsctl chain apply --file`): a whole chain in one act (see *Chains*).
- **Backlog row** (phase 2): a `deps` cell/column on `org/SELF-IMPROVEMENT.md` rows, same
  strings. `backlog.next_ready()` returns the first `ready` row whose preconditions are
  met; a row whose precondition is a `repo:`/`pr:` is skipped until then.
- **Wave item** (phase 2): the existing `deps` field in the `--items` JSON is already the
  same column; kickoff validates it and does not enqueue a dependent whose declaration
  names an unmet or unknown precondition.

Why `refs.depends_on` for messages: `refs_json` is already free-form, versioned with the
row and surfaced by `show --json`, so no `messages` column and no `SCHEMA_VERSION` bump is
needed. A message without `depends_on` is byte-identical to pre-gating behaviour.

## Named preconditions

| Form | Satisfied when | Notes |
|---|---|---|
| `msg:<id>` or bare `msg_<id>` | that message's state is `done` | local SQL only; cheapest |
| `pr:<owner/repo>#<n>` | that PR is `MERGED` | explicit repo; required on a project message |
| `pr:<n>` | PR `#n` in the default repo `Qwarkster/agents` is `MERGED` | untagged/ops messages only; `CLOSED` = failed. Rejected at enqueue on a project message and unevaluable (fail closed) if already stored |
| `repo:<owner/name>` | the repository exists | `gh repo view`; 404 = failed |
| `approval:<key>` | shared memory `gate.approval.<key>` reads `approved…` | human sign-off record |

**Unevaluable fails closed.** An unknown kind, a missing `gh`, a timeout, or a row we
cannot read yields no "done"; the dependent stays gated and escalates at its deadline.
Gating must never start work on a guess. Because of that, `agentsctl send` rejects a
malformed declaration and an unknown `msg:` id at enqueue time — a typo should fail at
the sender, not hang until the deadline.

**Bare `pr:<n>` is never project-scoped.** A bare `pr:<n>` names the default repo
`Qwarkster/agents`, not the message's project. Since 2026-12-23 a message with a
`project` set must spell the repo: `agentsctl send`, `agentsctl chain` and
`next_actions` validation reject bare `pr:<n>` at the sender, and an already stored
bare `pr:<n>` on a project message evaluates `unknown` (fail closed until its
deadline) rather than resolving against the default repo. The gate release audit
(`message.gate_released`, `message.gate_escalated`, `message.gate_override`) records
the repository each `pr:` dep resolved to under `resolved`.

### Gating a merge on a review verdict

**Never gate a merge task on its own PR.** `pr:<repo>#<n>` is satisfied only when `#n` is
`MERGED`, so a message whose subject or body orders the merge of `#n` cannot depend on
`pr:…#n`: it would wait on the merge it must perform and escalate at its deadline. Since
2026-12-11 `agentsctl send`, `agentsctl chain` and `next_actions` validation refuse that
declaration with a message naming the fix (drop the dep, or gate on the reviewer
`msg:<id>` and read the verdict in the merge run). The showcase#52 deadlock (2026-12-11:
`merge showcase PR #52` gated on `pr:example-org/showcase#52`) is the worked example.

`msg:<id>` becomes satisfied only when the predecessor message reaches state `done` —
after its run ended and wrote a result. It never fires on dispatch, and a dependent stays
gated for the whole run, however long. What it does **not** prove is that the reviewer
approved: the run ends `done` whether it posted approve or request changes. Gate the merge
task on the reviewer message so it cannot start early, and read the verdict in the merge
run.

The verdict itself is read where the merge happens, not by the dependency: `pr status` and
`guard merge` read `review_verdict` from `gh pr view --json reviews`, so a
`CHANGES_REQUESTED` verdict blocks regardless of policy and an approval naming an older
head is void. Review is optional since 2026-12-05 (`require_review` is `false` org-wide),
so a missing verdict is not a block; and a requested review cites its trigger — a named
risk class or a human request — because `inbox.enqueue` cancels a review dispatch that
cites none (`review_trigger`, `decision.review-targeting-2026-12-08`). Neither a gate nor
a verdict widens what a merge run may merge — it merges only the PR(s) its dispatching
message names
(`org/WORKFLOWS.md` § *Merge scope: only the PRs the dispatching message names*). The
labyrinth#9 pre-verdict merge (2026-12-07: merge 04:28:23Z, review 6215688083 at
04:34:45Z) came from an ungated run merging a PR outside its dispatch, not from a missing
`require_review`.

Network-backed preconditions (`pr:`, `repo:`) are evaluated at most once per minute per
precondition (process cache) and never in `status`/`ls`; those commands name the
declaration only, so a read-only status tick cannot block on GitHub.

## Chains

A chain is **N messages enqueued once, in one act**, each link gated on the link before
it. No link invents its successor at run time, so no agent has to remember the chain.
The milestone model (falling-blocks, 2026-12-05) ships **two links per milestone**:

1. **deliver** (`implementer`): PR open, targeted tests green on the branch.
2. **release** (`pm`): PR merged to main, green on main, merge commit recorded.

The next `deliver` gates on the previous `release`, never on the implementer's own
message: implementer `done` means "PR open", not "on main", and a branch cut from an
unmerged base is exactly the M1/M2 defect. Only the release link proves the new base.
A terminal human acceptance is its own link (or an `approval:<key>` gate) so it pauses
only the last step. On failure, successors stay gated and escalate at their deadlines;
the chain owner cancels the remaining links and reports the failing id.

### From `result.json`

Every `next_actions` entry accepts three optional, additive fields:

```json
{
  "to": "pm", "type": "task", "subject": "release M3", "body": "merge + verify on main",
  "depends_on": ["pr:example-org/falling-blocks#7"],
  "depends_on_previous": true,
  "gate_deadline": "auto:+48h"
}
```

- `depends_on` — explicit preconditions, validated by `gates.py` at enqueue. A malformed
  value, an unknown `msg:` id or a bare `pr:<n>` on a project action drops **that action
  only**, through the same failures path as an unknown recipient; the rest of the list
  still enqueues and the drop is reported in the run summary and `action.invalid_gate`
  audit row. Use `pr:<owner/repo>#<n>` on project work.
- `depends_on_previous: true` — resolved at enqueue to the id of the action created
  immediately before this one in the same `next_actions` list. If that predecessor was
  not created (unknown recipient, budget rejection, rejected chain, or itself dropped)
  this action is refused rather than gated on an older unrelated link. A dedupe match
  counts as created: the row exists and its id is known. The first action in a list
  cannot use it.
- `gate_deadline` — absolute ISO UTC or `auto:+48h` (below).

Each action carrying either field gets an `action.gated` audit row naming its resolved
deps and deadline. Actions without the fields are byte-identical to pre-chain behaviour.

### Chain file

For an agent that does not need to write a `result.json` (or a planner that wants ids
before dispatch), `chain` builds the same rows from a file. The file is a JSON list of
links, or `{"links": [...], "idempotency_key": "..."}` when the plan is to be re-runnable:

```json
[
  {"to": "implementer", "subject": "M3 deliver", "body": "…", "gate_deadline": "auto:+48h"},
  {"to": "pm", "subject": "M3 release", "body": "…", "gate": "previous", "gate_deadline": "auto:+48h"},
  {"to": "implementer", "subject": "M4 deliver", "body": "…", "gate": "previous"}
]
```

Link keys: `to`, `type` (default `task`), `subject`, `body`, `project`, `priority`
(default `normal`), `gate`, `depends_on`, `gate_deadline`, `depends_on_previous`.
`gate: "previous"` is `depends_on_previous` for that link; both are refused on the first
link, because a chain head has no predecessor to gate on. `depends_on_previous` must be
`true`/`false`, never a truthy string. Unknown keys and an unknown recipient are refused,
not ignored.

- `./agentsctl chain plan --file chain.json` — validate only, create nothing.
- `./agentsctl chain apply --file chain.json` — create every link in order and print the
  ordered ids. Every link is born unclaimable and becomes eligible only when the apply's
  final transaction writes all links' deps at once, so the dispatcher can never start a
  half-built chain; if any link fails, the rows this attempt created are cancelled with
  their idempotency keys released for a corrected retry.
- **Idempotency**: `apply` keys each link `<key>#<n>` from `--idempotency-key`, the chain
  file's `idempotency_key`, or a hash of the file. Re-running an applied chain creates
  nothing and prints `replayed: true` with the original ids; a partly applied or
  deliberately cancelled chain is refused rather than duplicated.
- `./agentsctl chain show <any-link-id>` — print the ordered chain containing that link
  (`[state]`, gate state, blocker and deadline), walking message preconditions in both
  directions. `--json` gives `{head, links: [...]}`.

## Release-anchored deadlines

An absolute `gate_deadline` is fixed at enqueue, so a successor created today with the
`+24h` default escalates before an upstream link that legitimately takes two days.
`gate_deadline: "auto:+48h"` (CLI: `--gate-slack 48h`) stores the slack instead:

- **Unanchored**: the gate has no absolute deadline; it stays `gated` and never
  escalates early, however long the predecessor takes. `show` prints the declaration
  (`deadline auto:+48h`).
- **Anchored**: the first claim sweep that observes the whole gate resolve sets
  `refs.gate_deadline = <that moment> + slack` with one conditional UPDATE and a
  `message.gate_deadline_anchored` audit row. *Resolved* means **every** dependency is
  `done` (release), or **any** dependency is `failed`/`dead`/`cancelled` (broken); a gate
  with one predecessor done and another still pending has not resolved, so it neither
  anchors nor escalates early. From then on escalation is exactly the absolute form
  above. Because this happens in the same sweep that releases the successor, a chain's
  deadlines track the chain, not its enqueue time.
- Absolute deadlines and their escalation semantics are unchanged. `auto:` never
  overwrites an already-anchored deadline.

## States and releases

A gated message stays `state='queued'`. Two extra `refs` fields carry the gate
lifecycle, so `messages.state` does not grow new values (backlog `gated`, test-lane
`waiting` and the general gate stay distinct concepts):

- `gate_released_at` — set once, by the auto-release or an override. Its presence is the
  claimability check. Deadline escalation leaves it unset: the row leaves `queued` for
  `needs_input`, so no claim can reach it.
- `gate_deadline` — optional ISO UTC, or `auto:+48h` to anchor it to the gate's
  release; absent means `created_at + 24h`.

Behaviour:

1. **gated**: not claimable, no lease, `attempts` stays 0, no run row. `status`/`ls`/
   `show` print `gated on <precondition>[, …]` and the deadline.
2. **auto-release, exactly once**: `inbox.claim()` sweeps gates before selecting a row.
   When the last prerequisite reads `done`, one conditional `UPDATE … WHERE
   gate_released_at IS NULL` sets the marker; only `rowcount == 1` writes the
   `message.gate_released` audit row. The same transaction then sees the released row and
   may claim it. No manual retry, no second release.
3. **deadline escalation**: at/after `gate_deadline`, a still-blocked dependent moves to
   `needs_input` with `last_error` = `gated on <precondition> (<result>): prerequisite not
   met by deadline <ts>; a human must ungate, fix or cancel`, plus a
   `message.gate_escalated` audit row. This is the anti-hang guarantee for failed, dead,
   cancelled, or unevaluable prerequisites. A prerequisite that fails *before* the
   deadline leaves the dependent gated (recoverable) until the deadline. An `auto:`
   deadline cannot escalate while unanchored; its clock starts when its predecessor
   resolves (see *Release-anchored deadlines*).
4. **override**: `human`, `main`, the message's recipient or its sender may release by
   hand: `./agentsctl ungate <id> --as <actor> --reason "<why>"`. Writes
   `gate_released_at`, `gate_overridden_by`, `gate_override_reason` and a
   `message.gate_override` audit row (actor, reason, deps). Anything else is refused.
   This is a coordination guard, not a security boundary: `--as` is a free-text label and
   any agent shell can name an allowed actor, exactly like the `--operator` marker
   (#1128); likewise any shared-memory write satisfies an `approval:<key>` gate.

## Detecting a permanently blocked queue

A dependency that is `failed`/`dead`/`cancelled` (or a `msg:` id that no longer exists)
can never reach `done`, so its dependent only moves when its deadline escalates it. A
standup that reads a plain queue count cannot tell that row apart from ordinary pending
work, and 2026-12-12 lost two wave batches to a coalesce into a finished task that way.

- `./agentsctl work has-work --json` excludes these rows from `states.queued` and lists
  them under `stranded` (`stranded_count`, and `blocker_ids` naming the terminal
  dependency). `work` stays true: they need an operator, not a schedule tick.
- `./agentsctl work doctor` prints one row per stranded message with the blocker reason
  and exits 1. It also asks `gh` about `pr:`/`repo:` blockers (a closed PR or a missing
  repo); `has-work` stays database-only so a guard costs no network.
- `./agentsctl doctor` carries the same probe as the non-critical `queued gates` check.

## Priority interaction

A prerequisite must outrank its dependents so the blocker cannot be starved:

- A dependent's priority is never raised above its prerequisite. Phase 2 enforces this in
  the wave/backlog planner: if a prerequisite item is not `done`, it is scheduled first,
  and a dependent that declares it is not enqueued at all in that wave.
- In the message layer (slice 1), a released dependent keeps its declared priority; the
  ordering guarantee is the gate itself — it cannot be claimed early at any priority —
  and the prerequisite is already in the queue/claimed by the time the dependent can run.
  A dependent that would otherwise win `priority DESC` simply loses to the gate.
- Queued dependents cannot "defeat" ordering by flooding the queue: they consume no slot
  and no run while gated.

## Visibility

- `./agentsctl status` — `gated: N message(s)` plus one line per dependent naming the
  blocker and deadline; JSON gains `"gated": [{id, agent, on, deadline}]`.
- `./agentsctl ls` — a `gated: <id> on <dep>` line after the table; `--json` rows gain a
  `gate` object only when gated.
- `./agentsctl show <id>` — a `gate:` line (`gated`/`released`/`ready`) with blocker,
  deadline and override actor; JSON gains `gate`.
- `ctx digest`/`status` must never evaluate a network precondition; they name it.

## Backlog and wave extension (phase 2, follow-up PRs)

Same declaration strings, same evaluator (`system/agentsctl/gates.py`), different writer:

1. **Backlog**: add a `deps` column (or a `deps: …` suffix in Notes, whichever stays a
   single-row diff). `backlog.next_ready(items)` gains an optional evaluator argument and
   skips a `ready` row whose preconditions are unmet; `backlog doctor` reports
   `ready_gated` rows. `gated <date>` remains the manual park; it is not the same as a
   declared dependency and does not auto-release.
2. **Wave**: `wave.send` validates each item's `deps` against the message/backlog
   evaluators and refuses to include a dependent whose declaration names an unmet
   precondition that is *not* itself an item in this wave (a wave cannot satisfy a
   precondition it does not ship). Items shipped together in one wave keep using `seq`;
   the gate is for cross-wave prerequisites (repo bootstrap, merged schema PR).
3. **New-project intake**: the intake flow's first item is always the prerequisite
   producer (`bootstrap repo`, `registry entry`, `template`), and every later item
   declares `repo:<owner/name>`; nothing starts on an unmet precondition.

Phasing: slice 1 (this PR) = message layer + docs; phase 2a = backlog `next_ready`;
phase 2b = wave kickoff preflight.

## `org/WORKFLOWS.md` policy (resources-owned, PR #1141)

`resources` signed off the policy as `org/WORKFLOWS.md` PR #1141 (top-level
*Prerequisites and gating* section), so the patch previously proposed here is retired.
Three points from that sign-off this document must state plainly:

1. Ungating records the actor: `./agentsctl ungate <id> --as <actor> --reason "<why>"`.
2. **Enforcement today is message-layer only.** `refs.depends_on` gates are enforced by
   `inbox.claim()`; wave-item `deps` remain policy until the phase-2b kickoff preflight
   lands, because `wave.send` does not yet map item deps to `refs.depends_on`. Until then
   the lead must not enqueue a dependent item early.
3. **New-project intake:** repository creation (step 2) alone is the first prerequisite
   producer. Bundling the `org.json` entry, scaffold, green tools and `verify.sh` into the
   first item is circular: `verify.sh` needs the scaffold. Later items declare
   `repo:<owner/name>`; the first item ships as its own wave.

## Rollback

Delete or leave the declaration unset (`refs.depends_on` absent): behaviour is the
pre-gating claim path byte-for-byte. Disabling enforcement on existing rows is a data fix,
not a deploy: unset `depends_on` (or set `gate_released_at`) on the affected rows; the
`claim` SQL treats a row without a non-empty `depends_on` array as ordinary queued work.
There is no schema migration and no flag to forget. An escalated row is different: it is
`needs_input` with `gate_released_at` still unset (see *deadline escalation* above), so
roll it back by fixing the declaration and re-queueing it, not by looking for the marker.

## Intentionally deferred

- Backlog `next_ready` and wave-kickoff enforcement (phase 2, above).
- Priority re-sorting of dependents above/below prerequisites beyond the gate itself.
- Cross-prerequisite fan-in waves (many-to-one) beyond "all declared deps must be done".
- Notification mail on release/escalation: `needs_input` already surfaces the escalation;
  a dedicated notification can follow if it proves too quiet.
