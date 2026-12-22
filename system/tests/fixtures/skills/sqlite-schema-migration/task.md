---
skill: sqlite-schema-migration
agent: ops
surface: shared
trigger: Apply an additive SQLite schema change safely under WAL, with a bounded backfill and a verify query. Load before adding a table, column or index to a live database.
when-to-load: A change adds a table/column/index, or old rows need a backfill, in a SQLite store this repo runs.
---

Subject: Apply an additive SQLite schema migration

Body: Before adding a table, column or index to a live database, apply an additive SQLite schema change safely under WAL with a bounded backfill and a verify query.
