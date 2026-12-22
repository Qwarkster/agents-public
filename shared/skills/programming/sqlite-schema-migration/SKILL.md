---
name: sqlite-schema-migration
description: Apply an additive SQLite schema change safely under WAL, with a bounded backfill and a verify query. Load before adding a table, column or index to a live database.
when-to-load: A change adds a table/column/index, or old rows need a backfill, in a SQLite store this repo runs.
inputs: Database path, current schema, the new column/table, the rollback rule.
outputs: The additive DDL, the bounded backfill, a verify query with its output, and the rollback note.
triggers:
  keywords: ["schema migration", "sqlite migration", "schema change", "backfill"]
paths:
  - "**/migrations/**"
  - "**/*.sql"
---

# SQLite schema migration

1. Read the real schema first; never guess column names:

   ```bash
   sqlite3 <db> '.schema <table>'
   ```

2. Keep the change additive: `ALTER TABLE <t> ADD COLUMN <c> <type> DEFAULT <v>`.
   A rewrite, `DROP COLUMN`, or type change on a live file stops and reports to
   the owner instead.
3. Choose a default that makes old rows readable and true: `NOT NULL DEFAULT 0`,
   or nullable when "unknown" is the honest value.
4. Backfill in bounded batches so writers are not starved:

   ```bash
   sqlite3 <db> 'PRAGMA busy_timeout=5000; UPDATE <t> SET <c>=<v> WHERE <c> IS NULL LIMIT 500;'
   ```

   Repeat until the count stops moving; never one unbounded `UPDATE`.
5. Verify the shape and the residue, and paste both outputs in the PR body:

   ```bash
   sqlite3 <db> 'PRAGMA table_info(<t>);'
   sqlite3 <db> 'SELECT COUNT(*) FROM <t> WHERE <c> IS NULL;'
   ```

6. Never run this against `runtime/` data owned by a live supervisor; copy the
   file to `$TMPDIR` and migrate the copy.
7. State the rollback: drop the column (new table) or leave it unused (old code).

Example: `PRAGMA table_info(runs)` lists `project TEXT` after the `ADD COLUMN`,
and the residue query returns `0`.
