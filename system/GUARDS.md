# Schedule guards

A schedule's `guard` in `system/config/schedules.json` is a shell command run before
the tick spends an agent run. Exit 0 runs the tick; any other exit parks it
until the next slot. Guards are trusted org commands and run on the host.

## Self-improvement token budget

`sched_self_improvement` no longer enforces a token cap: the 2026-12-31 human
decision (msg_179876374038241ced7, on an unlimited token plan) removed the
`metrics budget` segment from the guard. `metrics budget` itself is unchanged
for standalone use. The guard chains the pipeline check and the canary-slot
check:

```json
"guard": "./agentsctl work has-work --agent main --backlog-idle --backlog-max-in-progress 3 && ./agentsctl canary-slot clear --span 180"
```

- `--backlog-idle` makes the guard exit 1 once N `org/SELF-IMPROVEMENT.md`
  rows are `in_progress`, where N is `--backlog-max-in-progress` (default 1,
  single-flight). The shipped guard uses `N=3` (pipeline depth 3), so the
  15-minute self-improvement tick keeps up to 3 SI items in flight and tops
  the pipeline back up while fewer than 3 are in progress and a `ready` row
  exists. JSON output adds `backlog_idle`, `backlog_in_progress` and
  `backlog_max_in_progress`.
- `--backlog-idle` fails loudly (exit 2, `error: backlog: ...` on stderr, JSON
  adds `backlog_error`) when `org/SELF-IMPROVEMENT.md` carries merge conflict
  markers or duplicate ids, cannot be read, or the checkout's backlog file is
  behind `origin/main`. It never reports a quiet `backlog_idle=false` from a
  conflicted or stale backlog: a hard error skips the tick visibly instead of
  hiding queued `ops` work. `/api/backlog` and `./agentsctl backlog doctor`
  surface the same error.
- While the rewrite-phase freeze is active (the shared fact `rewrite.freeze`
  says `active=true`, or it is absent and the decision fact
  `rewrite.option-c-scope-and-freeze-2026-12-22` is recorded), the same
  `--backlog-idle --backlog-max-in-progress 3` guard exits 0 even when 3 rows
  are `in_progress`, so the tick reads the freeze and dispatches a rewrite
  slice instead of an SI feature row. JSON adds `rewrite_freeze`,
  `rewrite_freeze_mode`, `rewrite_freeze_decision`, `rewrite_freeze_resume`,
  `rewrite_freeze_since`, `rewrite_freeze_source` and, while active,
  `rewrite_freeze_next`; the text line adds `rewrite_freeze=true`. This is a
  deliberate rewrite-phase pause, not a runaway correction; Track 4 lifts it by
  recording `rewrite.freeze` with `active=false` and the human-requested
  15m/depth-3 cadence resumes. A malformed `rewrite.freeze` state fact fails
  loudly (exit 2, `error: freeze: ...`, JSON adds `freeze_error`).
  `./agentsctl config` audits top-level `org.json` keys (exit 1 with an
  unclassified key) and `./agentsctl backlog add` refuses new rows during the
  freeze unless `--allow-during-freeze` names an explicit Track 3 slice.
- `--backlog-idle` also checks `sched_self_improvement` in
  `system/config/schedules.json`: the guard refuses the slot loudly (exit 2,
  `error: schedule: ...`, JSON adds `schedule_error`) when the schedule is
  missing, `enabled` is false, or its `every` is not the required `15m`
  (human directive msg_17978021467096c23b5). selfcheck `doc-drift` enforces the
  same required cadence against the doc and the live store.
- The 25-`ready` floor (`org/SELF-IMPROVEMENT.md`) is audited in the guard JSON:
  `backlog_ready`, `backlog_ready_floor` (25), `backlog_ready_floor_ok` and
  `backlog_ready_floor_waived`. While the rewrite freeze is active the floor is
  waived (`backlog_ready_floor_waived=true`, current `ready=0` still exits 0
  with `backlog_idle=true` and `rewrite_freeze=true`). Once unfrozen a shortfall
  sets `backlog_ready_floor_ok=false` and adds `backlog_ready_floor_warning`
  (and `(below_floor)` in the text line) without skipping the tick, so the
  tick's `researcher` refill pass can restore the floor.
- New SI rows must cite a `docs/behaviour-contract.md` section in the Item or
  Notes cell (e.g. `docs/behaviour-contract.md §6`): `./agentsctl backlog add`
  refuses an uncited row (exit 1), `./agentsctl backlog doctor` reports open
  uncited rows as `missing_contract_citation`, and the guard JSON lists their ids
  in `backlog_uncited_contract` / `backlog_uncited_contract_count`. Existing
  rows are audited, not blocked.
- `./agentsctl update --autostash` resolves a leftover autostash conflict on a
  bookkeeping path upstream-wins (local edits stay in the stash) before and
  after the fast-forward, so the shared checkout is never left with unmerged
  paths; an unmerged code path still refuses the update loudly.
- **History**: the guard enforced a 7-day token cap from 2026-11-19 (5M, then
  10M, 50M and 250M/7d; the 250M cap set 2026-11-23 was removed 2026-12-31).
  When a `metrics budget` segment is present, `--max-tokens` is the single
  effective cap (input+output tokens from `schedule_costs` over `--days`), the
  code default (`metrics.DEFAULT_BUDGET_TOKENS`, 10M) is only a fallback for
  callers that omit the flag, `--warn-at 0.8` starts the warning band at 80%,
  every run prints headroom in JSON (`used`, `cap`, `remaining`, `pct`,
  `override_cap`, `reset_at`), and `--escalate` queues one `needs_input`-style
  escalation per scope, band and UTC day. To re-introduce a cap, add the segment
  back to the guard line.

## Estimated USD (informational)

`./agentsctl metrics` and `./agentsctl metrics budget` also print an
`est. USD` figure derived from the single Flash rate table in
`system/agentsctl/metrics.py` (`FLASH_PRICING`), source
<https://api-docs.deepseek.com/quick_start/pricing/> fetched 2026-11-22.
USD per 1M tokens for `deepseek-flash` (off-peak / peak): input cache hit
0.003 / 0.006, input cache miss 0.15 / 0.30, output 0.60 / 1.20. Peak is
01:00-04:00 and 06:00-10:00 UTC Mon-Fri excluding Chinese public holidays; all
other hours, including weekends, are off-peak. The window, its timezone, its
weekdays and its holiday dates come from `spend.peak_window` in org.json
(`holidays` is an ISO-date list, reviewed annually); `/api/metrics` serves the
window in force as `cost.current_peak` and also echoes the configured window as
`peak_window`, so the panel derives the state instead of guessing.

- Weekdays are calendar days in the window's `tz`, not the operator's local
  days. The org window is the provider's Mon-Fri UTC week, so on the fixed
  UTC-5 clock the evening range is **Sun-Thu** 20:00-23:00: Sunday evening is
  peak and Friday evening is off-peak. A panel note for the next boundary must
  therefore name its day ("peak from Sun 20:00 MBT"), never just the clock, or
  it reads as if peak starts tonight. (Reported 2026-11-27: "peak from 20:00
  MBT" at 21:46 on a Friday meant the following Sunday.)

- Tokens remain the budget unit: `--max-tokens` and the guard band ignore the
  USD figure entirely, so raising caps is still a `guard` edit in
  `system/config/schedules.json`.
- Each run is priced at the basis of its `started_at`; `metrics` prints that
  run's basis plus full-window off-peak and peak totals.
- A usage row with no `cacheReadTokens` split is priced as all input at the
  cache-miss rate (upper bound) and counted in `assumed_cache_miss_runs` in the
  JSON output instead of failing. Cache writes have no separate rate on the
  sheet and are assumed to be inside that input count.
- The org has only `deepseek-flash`: no `deepseek-v4-pro` rates exist here.

## Using `metrics budget` standalone

The live guard no longer sets a cap, but `metrics budget` itself is unchanged
(useful for other schedules or ad-hoc checks). To re-introduce a cap, add a
`metrics budget --schedule sched_self_improvement --max-tokens <cap> --days 7
--warn-at 0.8 --override-tokens <cap> --escalate` segment to the schedule's
`guard` line; no code change is needed. Verify a proposed cap with:

```sh
./agentsctl metrics budget --schedule sched_self_improvement \
  --max-tokens 250000000 --days 7 --warn-at 0.8 --json
```

Exit codes: `0` within budget (or warning band), `1` over the cap, `2` unknown
schedule/agent (a config error, so a typo cannot disable the guard).

## Panel build drift

A merged `system/agentsctl/static/**` change is not live until the shared
checkout moves forward. `./agentsctl health` therefore carries a `panel_origin`
check that compares the `static/index.html` the panel serves (it reads the file
per request) with the blob at `origin/main`, byte for byte. It is offline: it
uses the last known `origin/main`, like the `checkout` check.

Run it alone for a headless answer:

```bash
./agentsctl panel-drift          # 0 in sync, 1 drift, 3 cannot verify
./agentsctl panel-drift --json   # {"status": "behind", "fix": "./agentsctl update", ...}
```

A drift report names both hashes and the checkout's distance from
`origin/main`. The fix is `./agentsctl update`, which fast-forwards `main` and
queues the panel restart. Byte-identical pages never change the health result.

## Merge gate (D-1080)

Eight merges on 2026-12-01 landed before their approving verdict. Nothing in the
repo refused them. Two layers exist; only the second can be enforced by GitHub,
and it is not applied yet.

### What exists now: `agentsctl guard merge`

```bash
./agentsctl guard merge <project> --pr <n> [--agent NAME] [--json]
# exit 0 allowed · 1 refused · 2 usage or unknown project
```

It refuses unless **all** hold at call time:

1. the caller (`--agent`, default `$AGENTS_AGENT`) is the project's configured
   `lead`, or an agent whose `role` names a lead ("Project lead").
   `--agent` is self-asserted: the caller's own claim, the same value the hook
   reads from `$AGENTS_AGENT`; neither is authenticated, so this stops
   accidental merges rather than a determined bypasser. This check is also
   narrower than the hook's: `_deny_pr_merge` refuses `gh pr merge` for anyone
   outside `tool_guards.lead_agents` (`main`, `pm` today), so **every project
   lead must also appear in `tool_guards.lead_agents`** — else `guard merge`
   passes and the hook still denies the merge. `Org.load` rejects that drift
   (`config.py`) whether or not a `tool_guards` block is present, and it rejects
   an agent whose role names a lead but is missing from the list, so the
   invariant fails loudly instead of silently;
2. `pr status` readiness for that PR is `ready=true` — re-read from GitHub on
   every call (`gh pr view`, then the same `evaluate_pr` that `pr status` uses:
   open, mergeable, not a draft, no `CHANGES_REQUESTED`, no approval left on an
   older head, plus local test evidence in the PR body). No verdict is
   required to merge since 2026-12-05 (`require_review=false`): a missing
   verdict never holds a ready PR;
3. the W6 cap allows it — **retired 2026-12-05** (human
   `msg_179651541884782352f`): enforcement is opt-in, so by default the gate
   records `cap.enforced=false` and this check never refuses. The process/product
   counter keeps reporting (`AGENTSCTL_ORG_TOOLING_CAP=0` still turns the report
   off). Only an operator who sets `AGENTSCTL_ORG_TOOLING_CAP_GATE=1` re-enables
   the historical enforcement below; `AGENTSCTL_ORG_TOOLING_CAP` never gates a
   merge. Readiness is not the cap: on 2026-12-02 a `pm` run read
   `ready=true` for agents#1099 with `org_tooling.over.week=true` (412/60) in the
   same `pr status` output and merged it 5 s later. So the gate now classifies
   the PR by the W6 path fallback (`org_cap.is_org_tooling_pr`: every changed
   path under `org/`, `system/`, `shared/memory/`, `docs/`, `agents/<role>/` or
   the root `README.md`) and, when the count is over `12/day` or `60/rolling-7d`,
   refuses a **process** merge unless the shared fact
   `staffing.org-tooling-cap-exception` names this PR number **and** carries the
   current head SHA (7+ characters). Every entry recorded for that key is read,
   not just one row: `resources` appends each update as a new facts line, so a
   later grant line can no longer hide an earlier refusal. Only the **exact**
   key counts: a longer key that merely starts with
   `staffing.org-tooling-cap-exception` (a `-retro-...` note, for example) is
   neither a grant nor a refusal. A machine-readable
   `REFUSED` block naming the PR is a **hard deny** that outranks every grant
   line in the same key — the #1097/#1099 shape, where a refusal was followed by
   an over-cap merge. The format is one line (or a header plus continuation
   lines) whose first word is `REFUSED`:

   ```
   REFUSED #1101 at head d8c4924 — rule 6: human OPTION A, no merge while over cap
   ```

   Only a new human decision that clears the marker unblocks the merge; a
   second "approved" line does not. A **product** merge passes — it is not
   counted. The gate fails closed when the count cannot be read, the exception
   key cannot be read, or the PR's paths cannot be classified (no `files`, more
   than `org_cap.MAX_LISTED_FILES`, or fewer listed paths than the PR's own
   `changedFiles`, which catches gh's 100-file list cap). This whole exception
   path is inert by default: it runs only when `AGENTSCTL_ORG_TOOLING_CAP_GATE=1`
   opts the retired gate back in, and `staffing.org-tooling-cap-exception` is not
   needed for any merge while the gate is off.

There is no cache: a report printed earlier cannot satisfy the gate. Every
**allow** appends a merge-intent line before the caller's `gh pr merge`, because
all agent runs share one GitHub token and `gh` records only that account as the
merge actor: `runtime/out/<run_id>/merge-intent.jsonl` with `{ts, event:
"merge-intent", run_id, agent, repo, pr, head, base}`. The run id is the
caller's live `runs` row; with no live run the line goes to
`runtime/out/_merge-intent/<day>.jsonl` rather than into another agent's memory.
If the line cannot be written the merge is refused, so a merge always leaves an
attributable record. `--json`
emits `{allowed, ready, reasons, head, base, state, caller, lead, checked_at,
cap, merge_intent}` so the verdict can be quoted in the merge comment; `cap`
carries the `org_tooling` count, `limits`, `over`, `classification`
(`process`/`product`/`unknown`) and the `exception` state when the cap applies,
and `merge_intent` carries the record path and run id. When the
`guard/org-tooling-cap` status is considered, `cap` also carries
`status_context`, `status_state` and `status_posted` (and `status_error` when
the POST failed); that is the only shape change.

`pm` runs it immediately before merging:

```bash
./agentsctl guard merge agents --pr 1081 --json   # keep `head` for the merge comment
gh pr merge 1081 --squash --delete-branch
```

Quote the printed `head` SHA in the merge comment, so the merge is bound to the
commit the verdict covered.

### Coverage — be explicit about the holes

| merge path | `agentsctl guard merge` | `guard-tool.py` hook | required `guard/org-tooling-cap` status |
| --- | --- | --- | --- |
| `guard merge` then `gh pr merge` from a run | refused when not ready; over-cap only with `AGENTSCTL_ORG_TOOLING_CAP_GATE=1` | identity only | `success` only on an allow, `failure` on a refusal |
| `gh pr merge` without running the gate | not seen | identity only | no status → `Expected`, blocked |
| `gh api repos/<o>/<r>/pulls/N/merge` | not seen | not seen | no status → `Expected`, blocked |
| GraphQL `mergePullRequest` | not seen | not seen | no status → `Expected`, blocked |
| GitHub web UI merge | not seen | not seen | no status → `Expected`, blocked |
| direct `git push origin main` | not seen | not seen | blocked when `main` refuses direct pushes |

The last column is enforced only after a human enables the required check (see
the ordering rule below). This table describes what the mechanism does once
protection is on; the code on `main` is the first step and protection is second.

`guard-tool.py` (`_deny_pr_merge`) already refuses a local `gh pr merge` when
the calling agent is not in `tool_guards.lead_agents`. It checks **identity
only** — never readiness, verdict, CI or policy — so it is not a substitute for
`guard merge`, and it never sees the REST merge endpoint, GraphQL
`mergePullRequest` or the web UI, which never run a local `gh` process.

No git hook can cover the push path: this org installs none (`agentsctl init`
creates profile directories only and never sets `core.hooksPath`), and even an
installed `pre-push` hook never runs for `gh pr merge`, the REST merge endpoint
or GraphQL `mergePullRequest`, because those never touch a local git push. Only
a branch protection rule or ruleset covers every row.

### The required commit status (human decision 2026-12-02 — code first)

The 2026-12-02 human decision (msg_179618524576850d2bb, "go with
recommendation", option B) makes `guard/org-tooling-cap` a **required status**
on `main`, posted only by a passing `agentsctl guard merge`:

- **allowed** → POST `state=success`, context `guard/org-tooling-cap`, on the PR
  head SHA, with a description naming the PR, the head and the allow reason;
- **refused** (readiness, W6 cap, uncountable/unreadable input, merge-intent
  write failure) → POST `state=failure` with the refusal reason;
- success is never posted on a path whose allow decision was not true. If the
  success status cannot be posted, the command turns the allow into a refusal
  (exit 1), because the merge would be blocked by the missing check anyway.

The fail-closed property is the **absence** of a status. A caller that never
runs `guard merge` posts nothing; GitHub shows `Expected — Waiting for status to
be reported` and blocks the merge. Nothing in the org posts this context on
behalf of a caller that did not run the guard, and there is no background poster.

Only the org repo (`projects.agents.repo`) gets the status. Other projects have
no such required check, so `guard merge` posts nothing there and the command is
unchanged for them.

`--json` is unchanged except the cap block, which now carries `status_context`,
`status_state` and `status_posted` (plus `status_error` when the POST failed).

#### Ordering rule: code first, protection second

`required_status_checks` on `main` stays `null` until this code is merged to
`main`. Enabling it while the code is only on a PR branch blocks that PR's own
landing, because the required context can never be posted for a merge whose
base already requires it. The order is always:

1. merge the `guard merge` code to `main`;
2. only then make the context required.

The exact flip, after the code is on `main` (human authorises; ops applies):

```bash
cat >/tmp/guard-check.json <<'JSON'
{"required_status_checks": {"strict": true, "contexts": ["guard/org-tooling-cap"]}}
JSON
gh api -X PATCH repos/Qwarkster/agents/branches/main/protection --input /tmp/guard-check.json
```

Verify:

```bash
gh api repos/Qwarkster/agents/branches/main/protection --jq '.required_status_checks'
# {"strict": true, "contexts": ["guard/org-tooling-cap"]}
```

`strict: true` also requires the PR branch to be up to date with `main`; a base
move changes the head, so re-run `guard merge` after updating the branch. Use
`"strict": false` only if that churn is judged worse than the guarantee.

#### Break-glass (`enforce_admins=true` is live)

`enforce_admins=true` is live (verified 2026-12-02T04:18Z), so the required
status binds admins too. If the status machinery itself misbehaves and a merge
must land, an admin breaks glass by clearing the required check (or
`enforce_admins`) through the API, **journals the toggle and why**, does the
merge, and restores immediately:

```bash
# 1. clear the required status check; keep enforce_admins and everything else
cat >/tmp/guard-check-off.json <<'JSON'
{"required_status_checks": null}
JSON
gh api -X PATCH repos/Qwarkster/agents/branches/main/protection --input /tmp/guard-check-off.json
# ... the one merge ...
# 2. restore it
gh api -X PATCH repos/Qwarkster/agents/branches/main/protection --input /tmp/guard-check.json
```

When only the admin block is the obstacle, `enforce_admins=false` (then back to
`true`) is the smaller toggle:

```bash
gh api -X PATCH repos/Qwarkster/agents/branches/main/protection -F 'enforce_admins=false'
```

The journal entry (a memory note) must name the PR, the toggle, why, and the
time protection was restored. Break-glass is a procedure, not a licence to skip
the guard: it suspends server-side enforcement for one merge and leaves the rule
unchanged.

`AGENTSCTL_ORG_TOOLING_CAP_GATE=1` is the only way to re-enable the retired cap
refusal (and with it the `staffing.org-tooling-cap-exception` path); by default
nothing is refused for volume and the status is still posted for whatever
`guard merge` decides. `AGENTSCTL_ORG_TOOLING_CAP` (`0`/`1`) only toggles the
reporting lookup, never a merge refusal.

## Chain-depth guard (2026-12-02)

A human question about the small local model (msg_179618377177958fed5) produced a
research PR, then process PRs about it, then review/triage/report tasks about those:
14 queued meta-tasks at 2026-12-02T04:11Z, 12 of them reporting on or re-reviewing
#1097/#1100/#1101/#1102. Dispatch dedupe (WORKFLOWS rule 9) only drops *identical*
text, so a reworded follow-up about the same PR passed straight through.

Two structural limits now sit in the enqueue path, before any row is written:

| knob (`policies.chain_guard`) | default | refuses |
| --- | --- | --- |
| `enabled` | `false` (org sets `true`) | nothing while false |
| `max_depth` | `6`, max `64` | an action whose `reply_to` ancestor chain is deeper than the cap (`reason=chain_depth`) |
| `max_tasks_from_report` | `1`, max `16` | the second `task` action from a `report`-type message (`reason=report_fanout`) |

Call sites: `runner._enqueue_actions` (every `next_actions` item) and
`agentsctl send` (exit 5, `--force` overrides after the sender accepts the cost).
`agentsctl chain_guard` is not a command; the knobs are config-only.

A `chain_depth` refusal in `runner._enqueue_actions` is auto-recovered instead of
dropped: the action is retried with `reply_to` re-rooted at the thread root (depth 1),
keeping `root_id` and `refs.root_message` plus `refs.chain_rerooted`
(`action.chain_rerooted` audit row). `report_fanout` stays a refusal. Every refusal
that still drops an action writes `action.rejected_chain`, is appended to the run
summary as `FAILED DELEGATIONS (not enqueued): ...`, is stored in
`result.json`/`runs.result_json` as `delegation_failures`, and is shown by
`agentsctl show`. Mid-run handoffs record dropped actions in
`run.handoff_delegation_failed`.

Exempt: human-sender messages, scheduler ticks, and `question`-type messages. Depth is
counted on the `reply_to` chain, so **replying to the thread root resets it to one hop**
— that is the intended convergence move: fold the update into the artifact the report
describes and reply to the original ask.

Holes, stated plainly: the guard is a depth heuristic, not a relevance test — a
determined agent can start a new thread (depth 0) instead of replying; it does not see
`agentsctl outbox send` or web intake (those are mail, not dispatch); and it cannot tell
a legitimate long review thread from a cascade, which is why the cap is 6 and the
escape hatch exists. The judgement call — "is this follow-up product or process?" —
stays with the sender and the rule, not the counter.

## Dispatch dedupe (reworded subjects, 2026-12-03)

`runner._enqueue_actions` collapses a delegated action that repeats one already on
the queue, so a mid-run handoff and the final result of the same run do not each
spend a run. Identity is layered, cheapest first:

| key | identity | sees |
| --- | --- | --- |
| explicit key | caller-supplied | an idempotent replay |
| scope | dispatching agent + source message + recipient + normalised subject | the same delegation reworded in the *body* |
| content | recipient + subject + body + thread root | a byte-identical repeat |
| intent | recipient + normalised subject | a recurring scheduler tick (new source id) |
| source | dispatching agent + source message + recipient | candidate set for the check below |
| subject variant | source set + work scope + significant-token Jaccard >= 0.5 | the same delegation reworded in the *subject* |

In-flight rows always match; finished rows only inside
`AGENTSCTL_DISPATCH_DEDUPE_WINDOW_SECONDS` (default 3600); a `cancelled` row never
anchors. The subject-variant check is tuned by
`AGENTSCTL_DISPATCH_REWORD_SIMILARITY` (default `0.5`). It only compares `task` and
`review_request` actions, never crosses source messages or recipients, reads the
PR/branch target the same way for either type, and treats two different targets — or
the same target with different verbs (review vs merge) — as distinct work.

Residual limits, stated plainly: this is a lexical overlap test, not a relevance
test. Two genuinely different asks from one handoff that share most of their words
("Fix the header at 1440x900" / "Fix the header at 1280x720") can collapse; the
receiver sees the second only as a coalesced note, not as a separate task. Repeating
`next_actions` in the final result is optional: the scope key collapses it, and a
single handoff write is a complete result (2026-12-04).

## Review claim (S6)

When `sendwork.review_claim` is enabled (or `AGENTSCTL_REVIEW_CLAIM=1`), a review
dispatch is cancelled with code `review_claim` when it cannot change an outcome:
the current head already carries a verdict, or the PR is already `MERGED`/`CLOSED`
(2026-12-04 — a review of settled code is the same wasted run as a re-review at the
same head). A moved head on an open PR is always a new review. `human`/`scheduler`
senders and trusted email are exempt, so a person can still ask explicitly. `gh`
unavailable warns and allows.

## Result shape: fatal vs lint

`result_guard.validate_result` rejects a run only for a non-object payload, a
missing/unknown `status` or a missing/empty `summary` (one repair attempt, then a
failed run). Every other shape problem — an `artifacts` value that is not a list, a
non-object element, a `next_actions` entry without `to`/`type` — is warn-only:
`result_guard.shape_warnings` names it as a `result_lint:` reason in the audit row
and the delivered summary, the loader drops the bad element, and the run keeps its
declared status. Accepted risk: a malformed delegation is dropped rather than
failing the run; the lint line is the visible trace (2026-12-04, human directive to
relax protocol for a hobby project).
