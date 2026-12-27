# Memory cleanup plan — 2026-12-23

Status: **executed 2026-12-23** under recorded human approval
`gate.approval.memory-cleanup-2026-12-23` (human answer `msg_1798023611530d9ce73`);
closeout verified by `resources` on 2026-12-24. Owner: `resources` (policy and
plan); execution owner: `ops`. Source: memory policy task msg_1797994080502cf0a50,
office request msg_1797995839629d0e5dc and the read-only audit
`shared/artifacts/2026-12/art-20261223-296275/memory-system-audit-2026-12-23.md`
(art-20261223-296275). Policy: office shared `org.memory-policy`,
`org/WORKFLOWS.md` § *Memory hygiene: durable facts only*, `org/ORG.md` § Memory
and `docs/behaviour-contract.md` § 5.

No memory fact was deleted, edited or expired; only the shared policy fact
`policy.memory-durable-facts-only` was updated to the reconciled rule below.
Execution evidence lives in `runtime/artifacts/memory-cleanup-2026-12-23/`:
`expiry-backfill.log`, `strays-clean.log`, `strays-moved.json` and
`main-human_answers.json`.

## 1. Stray files under `agents/*/memory` (move, never delete)

`agents/*/memory` is gitignored and listed in `retention.never_remove`
(`system/config/org.json:1123-1131`), so prune never reclaims anything there. It
holds durable memory only: `facts.md`, `human_answers.json`, `state.json`,
`journal/YYYY-MM-DD.md` and `briefs/`; the parsed `facts.md.parsed.json` cache
lives under `runtime/cache/memory/`. Move each other item with `mv` to the agent's
own gitignored artifacts directory after checking the destination does not exist.

| Source | Size | Why not memory | Destination |
|---|---|---|---|
| `agents/main/memory/` 9 `si-*-row-close.patch`, `si-247-completion-email.txt`, 6 contract/personalizer docs (`chain-design-2026-12-05.md`, `frozen-contract-personalizer-*` x3, `personalizer-*` x2) — 16 files | 105 KB | scratch patches, email draft and one-off contract docs; none is read by memory search, prompt injection, state or garden | `agents/main/artifacts/memory-cleanup-2026-12-23/` |
| `agents/ops/memory/` scratch: `loop-guard-2026-11-28.md`, `stop-cause-baseline-2026-11-30.md`, `thinking-400-root-cause.md`, `ot-logs-sweep-2026-11-30.txt`, `ot-memory-scan-r6-2026-11-30.md`, `ot-worktree-stale-2026-11-30.txt`, `si-085-pre-ff-740-stash.patch` — 7 files | 63 KB | one-off investigation notes, sweep text and a stash patch | `agents/ops/artifacts/memory-cleanup-2026-12-23/` |
| `agents/researcher/memory/review-pass-2026-11-{24,26,27,29}.md` — 4 files | 49 KB | review-pass notes | `agents/researcher/artifacts/memory-cleanup-2026-12-23/` |
| `agents/frontend/memory/human-retest-0150238.md` | 637 B | retest note | `agents/frontend/artifacts/memory-cleanup-2026-12-23/` |
| `agents/ops/memory/deploys/` | 4.7 MB | deploy work outputs | `agents/ops/artifacts/deploys/` |
| `agents/ops/memory/branch-retirements/` | 1.8 MB | branch-retirement work outputs | `agents/ops/artifacts/branch-retirements/` |
| `agents/ops/memory/artifacts/` | 94 KB | work outputs | `agents/ops/artifacts/memory-artifacts/` |
| `agents/ops/memory/evidence/` and `agents/ops/memory/reports/` | 24 KB + 22 KB | work outputs | `agents/ops/artifacts/{evidence,reports}/` |
| `agents/frontend/memory/evidence/` | 5.7 MB | screenshots and probe evidence | `agents/frontend/artifacts/evidence/` |
| `agents/generalist/memory/reports/` | 2.2 MB | project work reports | `agents/generalist/artifacts/reports/` |

**Executed 2026-12-23.** `strays-clean.log` / `strays-moved.json` record 42 groups,
190 files and 15,199,141 bytes moved to the per-agent artifacts directories;
nothing was deleted. Verification after the moves: `find agents/*/memory -maxdepth
1 -type f` lists `facts.md`, `human_answers.json` and `state.json`, plus six
legacy `facts.md.parsed.json` cache strays (`clerk`, `generalist`, `implementer`,
`researcher`, `scout`, `triage`). Under the new layout the parsed cache lives in
`runtime/cache/memory/` (`memory.py:1464-1479`), and `memory.py:1579` unlinks the
legacy file the next time that agent parses facts. No patches, completion emails,
reports, evidence or deploy outputs remain under `agents/*/memory`; the artifacts
directories are still gitignored and excluded from the repo.

## 2. Stale timestamped status rows (archive, backfill `expires_at`; no direct SQLite edits)

Reconciled rule (office `org.memory-policy`, 2026-12-23): timestamped status keys
require `expires_at`, default TTL 90 days from `updated_at`; non-status dated keys
stay durable. The earlier home draft (30 days / 14 days for dated/incident facts) is
superseded. Selection is read-only first:

```sql
SELECT id, scope, agent, key, value, source_message, source_run, created_at,
       updated_at, expires_at
FROM memories
WHERE lower(key) LIKE 'standup.%'
   OR lower(key) LIKE '%triage%'
   OR lower(key) LIKE '%tick%'
   OR lower(key) LIKE 'self-improvement%'
ORDER BY key;
```

The audit counted about 1,730 stale status rows; the 2026-12-23 recheck returned
1,843 (shared 1,224, agent 619), all with `expires_at IS NULL`. **Decision:
archive the rows, then backfill `expires_at` = `updated_at` + 90 days through the
write path or an audited backfill script; remove with `memory forget` only if the
approval separately authorizes it.** After human approval:

1. Take a database backup before any change (ops' normal backup path under
   `runtime/backups/`).
2. Write the selected rows to
   `runtime/artifacts/memory-cleanup-2026-12-23/status-rows.jsonl` with the
   query's column names; record count and sha256.
3. Backfill `expires_at` from `updated_at` + 90 days on every timestamped status
   row, never with direct SQLite `UPDATE`; cited rows still get a TTL because
   garden keeps a row cited by a live ticket or in-progress backlog row
   (`memory.py:1731-1770`).
4. If the approval separately authorizes removal, remove only uncited keys with
   `./agentsctl memory forget --key <key>` one per key (or `--keys-file` if ops
   ships it), never with direct SQLite `DELETE`.
5. Verify count before/after and that status-dated keys have no NULL `expires_at`;
   append the count to the journal.

**Executed 2026-12-23.** `expiry-backfill.log` records 1,241 candidates backfilled
in 5 batches (250 + 250 + 250 + 250 + 241), 0 skipped for invalid `updated_at`;
backup at `runtime/backups/agents.sqlite.pre-memory-expiry-20261223.sqlite` and
per-row rollback in `expiry-backfill-rollback.json`. No rows were removed. Live DB
recheck 2026-12-24T10:12Z: 10,886 rows, 1,384 `expires_at` non-null, 9,502 null —
600 of the nulls are undated status keys left durable by design (391
`self-improvement.*`) and the rest are durable non-status keys; no timestamped
status key is missing `expires_at` (`is_status_dated_key`: 1,241 rows, 0 null).
Counts drift with live runs; the cleanup-close snapshot recorded 10,881 rows,
1,380 non-null and 614 status-like null keys (`status-keys-summary.json`).

## 3. Non-status dated keys stay durable

No TTL is seeded on non-status dated keys under the reconciled rule. Durable
`decision.*`, `policy.*`, `org.roles.*`, `staffing.*` facts and other dated notes
keep no expiry even though their keys carry a date. The earlier 30-day / 14-day
dated/incident seed is withdrawn; only timestamped status keys get `expires_at` as
in section 2.

- Re-run `./agentsctl memory garden --dry-run --json` and confirm `expired` only
  reports rows whose expiry has passed and are not cited.

At the audit, 0 of 10,660 rows had `expires_at`; the 2026-12-23 recheck still showed
0 and 4,009 dated keys. Office reported 241 status-dated keys backfilled to now +
90 days and 44 undated status keys left durable. The home backfill was applied
under the approval as recorded in section 2, not in the planning run;
`./agentsctl memory garden --dry-run --json` on 2026-12-24 reported `expired: 0`.

## 4. Main `human_answers.json`

`agents/main/memory/human_answers.json` holds 75 candidates / 35 KB (oldest
2026-11-21); `memory.human_answers` shows only the last 3 entries (max 3 entries,
1,800 bytes, `system/config/org.json:1089-1094`). **Decision: archive the full
snapshot, then trim `candidates` to the newest 10 after human approval**, keeping
the prompt-visible entries and a small margin; do not rewrite it in this run.
Archive path: `runtime/artifacts/memory-cleanup-2026-12-23/main-human_answers.json`.
This file is candidate capture, not a memory fact; the trim is still gated on the
same human approval so the change is reviewed.

**Executed 2026-12-24.** Full snapshot (77 candidates, 36,841 bytes, sha256
`d77c110c03f92c254cc3d3dc37bf2ef0a36e7cfdafd2aa4a2c8d30dff6919f2d`) archived to
`runtime/artifacts/memory-cleanup-2026-12-23/main-human_answers.json`.
`agents/main/memory/human_answers.json` is now valid JSON with the 10 newest
candidates (4,496 bytes; 2026-12-19T23:23:48Z through 2026-12-24T08:31:57Z).
`memory.load_human_answers` returns all 10; the newest 3
(`msg_1798101117011e83d51`, `msg_1798034880219f03d06`, `msg_1797965310879a931f0`)
resolve as `main` answer rows in the messages table and are already recorded in
explicit memory, so `human_answers_tail` suppresses them by design. Caveat:
`capture_human_answers` re-scans all `main` answer messages and keeps up to 100
(`HUMAN_ANSWER_STORE_LIMIT = 100`), so the 74 human-answer rows not in the trimmed
file will be re-added on the next prompt build unless the store limit or source
messages change.

## 5. Approval and verification

Human approval key: `gate.approval.memory-cleanup-2026-12-23` (written by the human,
not by an agent). Cleanup ticket is sent to `ops` with that gate and the code ticket
as context. Before approval, the only work done is this plan and the policy docs.
After execution, ops reports archive paths, counts before/after and the commands
run; `resources` verifies the policy files and the memory-dir allowlist.

**Verified 2026-12-24:**
- `find agents/*/memory -maxdepth 1 -type f` — 40 files: `facts.md`,
  `human_answers.json`, `state.json` and the six legacy `facts.md.parsed.json`
  caches noted in section 1; no other strays. `runtime/cache/memory/` holds 7
  current parsed caches.
- Status expiry — `is_status_dated_key` 1,241 rows all have `expires_at`
  (0 missing); 600 undated status keys remain null (intentional durable per the
  reconciled rule; the cleanup snapshot logged 609).
- `./agentsctl memory garden --dry-run --json` — `expired: 0`, `scanned: 10,884`;
  the only warning is the shared `facts.md` size warning.
- `docs/memory-cleanup-plan-2026-12-23.md`, `org/ORG.md`, `org/WORKFLOWS.md` and
  `docs/behaviour-contract.md` now state the cache lives under
  `runtime/cache/memory/`.
