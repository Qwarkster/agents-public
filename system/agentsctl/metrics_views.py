"""Read-only SQL views over the existing event store for metrics v2.

Track 3 phase 5 moves SQL metric reads onto named views over the existing
``messages``, ``runs``, ``events``, ``audit``, ``agents``, ``schedules``,
``memories``, ``steering`` and ``projects`` tables. The views are temporary
views on the caller's connection: they add no table, column or index and leave
the stored event-store schema untouched.

``install`` builds a semantic view per table (for example ``metrics_runs`` with
the message project/subject projection) and then installs temporary views under
the base table names that select from those semantic views. Legacy query text in
``metrics.py`` therefore resolves through the same views without rewriting its
SQL, and the v2 snapshot reads the semantic views directly. A table that is
missing (minimal fixtures or a pre-migration database) is skipped, so the
existing missing-table fallbacks keep their shape.
"""

from __future__ import annotations

import sqlite3

from . import db

BASE_TABLES = (
    "messages",
    "runs",
    "events",
    "audit",
    "agents",
    "schedules",
    "memories",
    "steering",
    "projects",
)

SEMANTIC_VIEWS = {
    "messages": "metrics_messages",
    "runs": "metrics_runs",
    "events": "metrics_events",
    "audit": "metrics_audit",
    "agents": "metrics_agents",
    "schedules": "metrics_schedules",
    "memories": "metrics_memories",
    "steering": "metrics_steering",
    "projects": "metrics_projects",
}


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    try:
        return (
            conn.execute(
                "SELECT 1 FROM main.sqlite_master"
                " WHERE type IN ('table', 'view') AND name = ?",
                (table,),
            ).fetchone()
            is not None
        )
    except sqlite3.OperationalError:
        return False


def _main_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        return {
            str(row[1])
            for row in conn.execute(f"PRAGMA main.table_info({table})")
        }
    except sqlite3.OperationalError:
        return set()


def _runs_select(conn: sqlite3.Connection) -> str:
    """One row per run, with the message project/subject projection."""
    run_columns = _main_columns(conn, "runs")
    message_columns = _main_columns(conn, "messages")
    parts = ["r.*"]
    for name, fallback in (
        ("ended_at", "NULL AS ended_at"),
        ("project", "NULL AS project"),
        ("message_id", "NULL AS message_id"),
        ("error", "'' AS error"),
    ):
        if name not in run_columns:
            parts.append(fallback)
    if "message_id" in run_columns and _table_exists(conn, "messages"):
        join = " LEFT JOIN main.messages AS m ON m.id = r.message_id"
        project = "m.project AS message_project" if "project" in message_columns else "NULL AS message_project"
        subject = "m.subject AS message_subject" if "subject" in message_columns else "NULL AS message_subject"
    else:
        join = ""
        project = "NULL AS message_project"
        subject = "NULL AS message_subject"
    parts.extend((project, subject))
    return "SELECT " + ", ".join(parts) + " FROM main.runs AS r" + join


def view_sql(conn: sqlite3.Connection) -> dict[str, str]:
    """Return the temp-view DDL for every core table present on ``conn``."""
    sql: dict[str, str] = {}
    for table in BASE_TABLES:
        if not _table_exists(conn, table):
            continue
        semantic = SEMANTIC_VIEWS[table]
        if table == "runs":
            body = _runs_select(conn)
        else:
            body = f"SELECT * FROM main.{table}"
        sql[semantic] = f"CREATE TEMP VIEW IF NOT EXISTS {semantic} AS {body}"
        sql[table] = (
            f"CREATE TEMP VIEW IF NOT EXISTS {table} AS SELECT * FROM {semantic}"
        )
    return sql


def install(conn: sqlite3.Connection) -> list[str]:
    """Install the temporary views on ``conn`` and return their names."""
    installed: list[str] = []
    for name, statement in view_sql(conn).items():
        conn.execute(statement)
        installed.append(name)
    return installed


def window_run_rows(conn: sqlite3.Connection, since: str) -> list[sqlite3.Row]:
    """Run rows started since ``since``, projected by the ``metrics_runs`` view."""
    if not _table_exists(conn, "runs"):
        return []
    return conn.execute(
        "SELECT id AS run_id, agent, status, tokens_json, credits, started_at,"
        " ended_at, project, message_id, message_project, message_subject,"
        " error FROM metrics_runs WHERE started_at >= ?",
        (since,),
    ).fetchall()


def message_counts(conn: sqlite3.Connection, since: str) -> dict[str, int]:
    if not _table_exists(conn, "messages"):
        return {}
    return {
        row["state"]: int(row["n"])
        for row in conn.execute(
            "SELECT state, COUNT(*) AS n FROM metrics_messages"
            " WHERE created_at >= ? GROUP BY state",
            (since,),
        )
    }


def queue_counts(conn: sqlite3.Connection) -> dict[str, int]:
    if not _table_exists(conn, "messages"):
        return {}
    return {
        row["state"]: int(row["n"])
        for row in conn.execute(
            "SELECT state, COUNT(*) AS n FROM metrics_messages GROUP BY state"
        )
    }


def oldest_queued(conn: sqlite3.Connection, now=None):
    """Oldest queued row eligible to run now; deferred rows are held, not aged."""
    if not _table_exists(conn, "messages"):
        return None
    sql = (
        "SELECT created_at FROM metrics_messages"
        " WHERE state = 'queued'"
    )
    params: tuple = ()
    if "not_before" in _main_columns(conn, "messages"):
        sql += " AND (not_before IS NULL OR not_before <= ?)"
        params = (db.iso(now),)
    return conn.execute(sql + " ORDER BY created_at LIMIT 1", params).fetchone()


def agent_rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    if not _table_exists(conn, "agents"):
        return []
    return conn.execute(
        "SELECT name, role, state FROM metrics_agents ORDER BY name"
    ).fetchall()


def agent_message_counts(conn: sqlite3.Connection, since: str) -> list[sqlite3.Row]:
    if not _table_exists(conn, "messages"):
        return []
    return conn.execute(
        "SELECT recipient, state, COUNT(*) AS n FROM metrics_messages"
        " WHERE created_at >= ? GROUP BY recipient, state",
        (since,),
    ).fetchall()
