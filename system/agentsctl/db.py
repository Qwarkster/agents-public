"""SQLite helpers and time utilities."""

from __future__ import annotations

import json
import secrets
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator

SCHEMA_PATH = Path(__file__).with_name("schema.sql")

# Bump when schema.sql or _migrate adds something an existing database needs.
SCHEMA_VERSION = 17

# Streamed reasoning/tool deltas are useful in the transcript but not in the
# events table: they are ~90% of all rows and turn every long run into a write
# amplifier. Keep the transcript complete; persist only durable events.
# Ephemeral filtering is by event type, not by a payload's ``ephemeral`` flag:
# ``assistant.turn_retry`` carries ``"ephemeral": true`` but stays durable so
# metrics can count provider retries (SI-195).
EPHEMERAL_EVENT_TYPES = frozenset({"session.background_tasks_changed"})


def is_ephemeral_event(event: dict) -> bool:
    event_type = str(event.get("type") or "")
    return event_type.endswith("_delta") or event_type in EPHEMERAL_EVENT_TYPES

#: Largest event payload stored in ``events``. Bigger events are compacted, not
#: dropped: the stored row has to stay replayable, and the live guard's decisions
#: are only auditable if a replay sees the same fields it did.
EVENT_PAYLOAD_LIMIT = 32_000
#: Assistant text kept from an oversized event; enough for a loop-guard replay and
#: for a reader to see what the model said.
COMPACT_TEXT_LIMIT = 4_000


def event_payload(event: dict, limit: int = EVENT_PAYLOAD_LIMIT) -> str:
    """JSON for one ``events`` row, compacted instead of dropped when oversized.

    Storing only ``{"truncated": true, "preview": ...}`` discarded ``data``, so a
    stored ``assistant.message`` replayed as empty. That made
    run_1795878404795771c5a (123 tool calls, no kill) look like a guard escape:
    the substantive message that reset its no-progress streak was oversized and
    was stored contentless, while the live guard saw it. Keep the envelope fields
    and ``data``, cap long strings, and mark bulky nested structures as omitted.
    """
    raw = json.dumps(event, ensure_ascii=False, default=str)
    if len(raw) <= limit:
        return raw
    compact: dict = {"truncated": True, "bytes": len(raw)}
    for key in ("type", "ts", "timestamp", "id"):
        value = event.get(key)
        if isinstance(value, str):
            compact[key] = value
    data = event.get("data")
    if isinstance(data, dict):
        slim: dict = {}
        for key, value in data.items():
            if isinstance(value, str):
                slim[key] = (
                    value
                    if len(value) <= COMPACT_TEXT_LIMIT
                    else value[:COMPACT_TEXT_LIMIT] + "\u2026[truncated]"
                )
            elif value is None or isinstance(value, (bool, int, float)):
                slim[key] = value
            elif isinstance(value, (list, dict)):
                slim[key] = {"omitted": type(value).__name__, "count": len(value)}
        compact["data"] = slim
    payload = json.dumps(compact, ensure_ascii=False)
    if len(payload) <= limit:
        return payload
    preview = raw
    while preview:
        payload = json.dumps(
            {"truncated": True, "bytes": len(raw), "preview": preview}, ensure_ascii=False
        )
        if len(payload) <= limit:
            return payload
        preview = preview[: len(preview) * 3 // 4]
    return json.dumps({"truncated": True, "bytes": len(raw)}, ensure_ascii=False)

MEMORY_FTS_SQL = """
CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
    key, value,
    content='memories',
    content_rowid='rowid',
    tokenize='porter unicode61'
);

CREATE TRIGGER IF NOT EXISTS memories_fts_ai AFTER INSERT ON memories BEGIN
    INSERT INTO memories_fts(rowid, key, value) VALUES (new.rowid, new.key, new.value);
END;

CREATE TRIGGER IF NOT EXISTS memories_fts_ad AFTER DELETE ON memories BEGIN
    INSERT INTO memories_fts(memories_fts, rowid, key, value)
    VALUES ('delete', old.rowid, old.key, old.value);
END;

CREATE TRIGGER IF NOT EXISTS memories_fts_au AFTER UPDATE ON memories BEGIN
    INSERT INTO memories_fts(memories_fts, rowid, key, value)
    VALUES ('delete', old.rowid, old.key, old.value);
    INSERT INTO memories_fts(rowid, key, value) VALUES (new.rowid, new.key, new.value);
END;
"""


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(moment: datetime | None = None) -> str:
    """UTC timestamp used everywhere, sortable and JSON friendly."""
    return (moment or utcnow()).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def iso_shift(seconds: int) -> str:
    return iso(utcnow() + timedelta(seconds=seconds))


def new_id(prefix: str) -> str:
    """Time-sortable identifier: prefix + millisecond clock + randomness."""
    return f"{prefix}_{int(time.time() * 1000):013d}{secrets.token_hex(3)}"


def dumps(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def loads(value: str | None, default: object = None) -> object:
    if not value:
        return default
    try:
        return json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return default


# A busy_timeout alone is not enough to survive lock contention on a large
# runtime DB: it bounds a single statement's wait, but a checkpoint, a long
# retention delete or a journal_mode change can hold the write lock past it.
# Every connection therefore also retries SQLITE_BUSY/SQLITE_LOCKED with
# exponential backoff up to BUSY_RETRY_SECONDS before failing.
BUSY_TIMEOUT_MS = 30000
BUSY_RETRY_SECONDS = 120.0
BUSY_BACKOFF_START = 0.05
BUSY_BACKOFF_CAP = 2.0

# Optional process-wide monotonic deadline every busy_retry loop stops at.
# A caller with a total wall-clock budget (a scheduled job child, the
# metrics-v2 shadow snapshot) sets it so many statements cannot each spend a
# fresh BUSY_RETRY_SECONDS and sum past the caller's deadline.
BUSY_RETRY_DEADLINE: float | None = None

# Incremented once per retried operation; surfaced in tests and by selfcheck.
BUSY_RETRY_COUNT = 0


def is_busy_error(exc: BaseException) -> bool:
    """True for transient lock contention, false for real SQLite errors."""
    if not isinstance(exc, sqlite3.Error):
        return False
    message = str(exc).lower()
    return "locked" in message or "database is busy" in message


def busy_retry(operation, *args, **kwargs):
    """Call ``operation`` and retry it while SQLite reports lock contention.

    Retrying is safe for the errors we care about: SQLITE_BUSY rolls the
    failing statement back, so a retry either restarts it or (for a failed
    BEGIN IMMEDIATE/COMMIT) leaves the transaction state unchanged. The bound
    keeps a genuinely stuck writer from hanging a run forever.
    """
    global BUSY_RETRY_COUNT
    deadline = time.monotonic() + BUSY_RETRY_SECONDS
    if BUSY_RETRY_DEADLINE is not None:
        deadline = min(deadline, BUSY_RETRY_DEADLINE)
    delay = BUSY_BACKOFF_START
    while True:
        try:
            return operation(*args, **kwargs)
        except sqlite3.Error as exc:
            remaining = deadline - time.monotonic()
            if not is_busy_error(exc) or remaining <= 0:
                raise
            BUSY_RETRY_COUNT += 1
            time.sleep(min(delay, BUSY_BACKOFF_CAP, remaining))
            delay = min(delay * 2, BUSY_BACKOFF_CAP)


class _BusyTolerantConnection(sqlite3.Connection):
    """Connection whose writes retry transient locks instead of raising."""

    def execute(self, sql, parameters=(), /):  # type: ignore[override]
        return busy_retry(super().execute, sql, parameters)

    def executemany(self, sql, parameters, /):  # type: ignore[override]
        return busy_retry(super().executemany, sql, parameters)

    def executescript(self, script, /):  # type: ignore[override]
        return busy_retry(super().executescript, script)

    def commit(self):  # type: ignore[override]
        return busy_retry(super().commit)


def connect(path: Path | str, *, timeout: float = BUSY_TIMEOUT_MS / 1000) -> sqlite3.Connection:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(
        str(path),
        timeout=timeout,
        isolation_level=None,
        check_same_thread=False,
        factory=_BusyTolerantConnection,
    )
    conn.row_factory = sqlite3.Row
    # busy_timeout first: the journal_mode probe below may need the write lock.
    busy_wait = max(0, min(int(timeout * 1000), BUSY_TIMEOUT_MS))
    conn.execute(f"PRAGMA busy_timeout={busy_wait}")
    # Setting journal_mode on every connect contends for the write lock even when
    # the database is already in WAL mode. Read it first and change it only once.
    try:
        mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
    except sqlite3.Error:
        mode = ""
    if mode != "wal":
        conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db(conn: sqlite3.Connection, *, fast: bool = False) -> None:
    """Create or upgrade the schema.

    Every CLI invocation calls this. ``fast=True`` skips the schema script once
    the database is stamped with the current version, so read-only commands stop
    taking schema locks on a large database.
    """
    if fast:
        try:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
        except sqlite3.Error:
            version = 0
        if version >= SCHEMA_VERSION:
            return
    _executescript_atomically(conn, SCHEMA_PATH.read_text(encoding="utf-8"))
    _migrate(conn)
    _ensure_memory_fts(conn)
    try:
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    except sqlite3.Error:
        pass


def _ensure_memory_fts(conn: sqlite3.Connection) -> None:
    """Create the memory FTS index and backfill it when needed.

    Wrapped because FTS5 is optional in SQLite builds; without it, memory search
    falls back to LIKE and the rest of the system is unaffected.
    """
    try:
        _executescript_atomically(conn, MEMORY_FTS_SQL)
    except sqlite3.Error:
        return
    try:
        memory_count = conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
        fts_count = conn.execute("SELECT COUNT(*) FROM memories_fts").fetchone()[0]
        if memory_count != fts_count:
            conn.execute("INSERT INTO memories_fts(memories_fts) VALUES('rebuild')")
    except sqlite3.Error:
        pass


def _executescript_atomically(conn: sqlite3.Connection, script: str) -> None:
    """Run ``script`` in one transaction instead of one commit per statement.

    ``executescript`` autocommits, so entering the schema used to fsync once per
    DDL statement: seconds on a busy host and the dominant cost of every test
    ``setUp``. A single transaction makes it one fsync. Clear it after a failure
    so the connection stays usable.
    """
    if conn.in_transaction:
        conn.executescript(script)
        return
    try:
        conn.executescript("BEGIN IMMEDIATE;\n" + script + "\nCOMMIT;")
    except sqlite3.Error:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


def _migrate(conn: sqlite3.Connection) -> None:
    """Additive migrations for databases created by older versions."""
    # R7: fact TTL. Nullable, so every existing row keeps no expiry.
    memory_columns = {row["name"] for row in conn.execute("PRAGMA table_info(memories)")}
    if "expires_at" not in memory_columns:
        conn.execute("ALTER TABLE memories ADD COLUMN expires_at TEXT")
    message_columns = {row["name"] for row in conn.execute("PRAGMA table_info(messages)")}
    if "not_before" not in message_columns:
        conn.execute("ALTER TABLE messages ADD COLUMN not_before TEXT")
    if "worktree" not in message_columns:
        conn.execute("ALTER TABLE messages ADD COLUMN worktree TEXT")
    if "branch" not in message_columns:
        conn.execute("ALTER TABLE messages ADD COLUMN branch TEXT")
    if "category" not in message_columns:
        conn.execute("ALTER TABLE messages ADD COLUMN category TEXT")
    if "cancel_reason" not in message_columns:
        conn.execute("ALTER TABLE messages ADD COLUMN cancel_reason TEXT")
    if "cancel_detail" not in message_columns:
        conn.execute("ALTER TABLE messages ADD COLUMN cancel_detail TEXT")
    if "notify_email" not in message_columns:
        conn.execute(
            "ALTER TABLE messages ADD COLUMN notify_email TEXT NOT NULL DEFAULT 'inherited'"
        )
    if "lane" not in message_columns:
        conn.execute("ALTER TABLE messages ADD COLUMN lane TEXT")
    if "parent_id" not in message_columns:
        conn.execute("ALTER TABLE messages ADD COLUMN parent_id TEXT")
    # outside the branch: schema.sql cannot create it before the column exists
    conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_parent ON messages(parent_id, state)")
    # Covering index for /api/overview's category/state chip counts, which run
    # on every poll; created here for the same pre-column reason.
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_messages_category_state ON messages(category, state)"
    )
    run_columns = {row["name"] for row in conn.execute("PRAGMA table_info(runs)")}
    if "workdir" not in run_columns:
        conn.execute("ALTER TABLE runs ADD COLUMN workdir TEXT")
    if "stop_cause" not in run_columns:
        conn.execute("ALTER TABLE runs ADD COLUMN stop_cause TEXT")
    if "loop_guard_json" not in run_columns:
        conn.execute("ALTER TABLE runs ADD COLUMN loop_guard_json TEXT")
    if "pid_start" not in run_columns:
        conn.execute("ALTER TABLE runs ADD COLUMN pid_start TEXT")
    if "stale_observations" not in run_columns:
        conn.execute("ALTER TABLE runs ADD COLUMN stale_observations INTEGER NOT NULL DEFAULT 0")
    if "stale_since" not in run_columns:
        conn.execute("ALTER TABLE runs ADD COLUMN stale_since TEXT")
    if "paused_at" not in run_columns:
        conn.execute("ALTER TABLE runs ADD COLUMN paused_at TEXT")
    schedule_columns = {row["name"] for row in conn.execute("PRAGMA table_info(schedules)")}
    if "deferred_json" not in schedule_columns:
        conn.execute("ALTER TABLE schedules ADD COLUMN deferred_json TEXT")
    outbox_columns = {row["name"] for row in conn.execute("PRAGMA table_info(outbox)")}
    if "sending_at" not in outbox_columns:
        conn.execute("ALTER TABLE outbox ADD COLUMN sending_at TEXT")
    if "attachments" not in outbox_columns:
        conn.execute("ALTER TABLE outbox ADD COLUMN attachments TEXT")
    if "transport" not in outbox_columns:
        conn.execute(
            "ALTER TABLE outbox ADD COLUMN transport TEXT NOT NULL DEFAULT 'email'"
        )
    if "next_attempt_at" not in outbox_columns:
        conn.execute("ALTER TABLE outbox ADD COLUMN next_attempt_at TEXT")
    # dispatch_aliases is created without ON DELETE CASCADE on older databases:
    # CREATE TABLE IF NOT EXISTS never rewrote it, so deleting a message failed
    # with FOREIGN KEY constraint failed during retention. Rebuild the table once
    # in place (preserving rows) so its FK cascades like a fresh database's.
    alias_fks = conn.execute("PRAGMA foreign_key_list(dispatch_aliases)").fetchall()
    has_cascade = any(
        row["table"] == "messages"
        and row["from"] == "message_id"
        and str(row["on_delete"]).upper() == "CASCADE"
        for row in alias_fks
    )
    if not has_cascade:
        _executescript_atomically(
            conn,
            """
            DROP TABLE IF EXISTS dispatch_aliases_new;
            CREATE TABLE dispatch_aliases_new (
                key        TEXT PRIMARY KEY,
                message_id TEXT NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
                created_at TEXT NOT NULL
            );
            INSERT INTO dispatch_aliases_new(key, message_id, created_at)
                SELECT key, message_id, created_at FROM dispatch_aliases;
            DROP TABLE dispatch_aliases;
            ALTER TABLE dispatch_aliases_new RENAME TO dispatch_aliases;
            CREATE INDEX IF NOT EXISTS idx_dispatch_aliases_message
                ON dispatch_aliases(message_id);
            """,
        )
    # R6: the memories ordering index. schema.sql also creates it, but an
    # existing DB stamped at version 9 skips that script under init_db(fast=True).
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_memories_scope_confidence "
        "ON memories(scope, confidence DESC, updated_at DESC, key ASC)"
    )
    # SI-049: intent-claim registry. Created here as well as in schema.sql so
    # an existing runtime DB picks it up on the next connect().
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS email_attachments (
            id            TEXT PRIMARY KEY,
            message_id    TEXT NOT NULL,
            filename      TEXT NOT NULL,
            declared_mime TEXT,
            mime          TEXT,
            size          INTEGER NOT NULL DEFAULT 0,
            sha256        TEXT,
            stored_path   TEXT,
            status        TEXT NOT NULL,
            reason        TEXT,
            created_at    TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_email_attachments_message
            ON email_attachments(message_id, created_at);

        CREATE TABLE IF NOT EXISTS intent_claims (
            id          TEXT PRIMARY KEY,
            fingerprint TEXT NOT NULL,
            message_id  TEXT NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
            root_id     TEXT NOT NULL,
            recipient   TEXT NOT NULL,
            project     TEXT,
            target_json TEXT NOT NULL DEFAULT '{}',
            created_at  TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_intent_claims_fingerprint
            ON intent_claims(fingerprint, created_at);

        CREATE TABLE IF NOT EXISTS restart_resumes (
            message_id      TEXT PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
            run_id          TEXT,
            agent           TEXT,
            session_id      TEXT,
            checkpoint_path TEXT,
            checkpoint_json TEXT,
            state           TEXT NOT NULL DEFAULT 'pending',
            reason          TEXT,
            requested_at    TEXT,
            created_at      TEXT NOT NULL,
            updated_at      TEXT NOT NULL,
            resumed_at      TEXT,
            kind            TEXT NOT NULL DEFAULT 'restart'
        );
        CREATE INDEX IF NOT EXISTS idx_restart_resumes_state
            ON restart_resumes(state);
        """
    )
    resume_columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(restart_resumes)")
    }
    if "kind" not in resume_columns:
        conn.execute(
            "ALTER TABLE restart_resumes ADD COLUMN kind TEXT NOT NULL DEFAULT 'restart'"
        )
    _repair_acknowledged_completion_times(conn)


def _repair_acknowledged_completion_times(conn: sqlite3.Connection) -> int:
    """Restore the original finish time on rows acknowledged from user_review.

    Before ``set_state`` preserved the user_review completion stamp, every
    ``user_review -> done`` acknowledgement overwrote ``completed_at`` with the
    clear time, collapsing a batch of cleared reports onto one History stamp.
    The audit trail still records the user_review entry and the reviewed
    acknowledgement; use the entry time (falling back to the latest run's
    ``ended_at`` for rows that predate that audit) when it precedes the stored
    acknowledgement time. Only rows whose latest lifecycle audit is
    ``message.reviewed`` are candidates, so a row requeued and run again is left
    untouched. Idempotent: a repaired timestamp is never moved again.
    """
    actions = (
        "message.enqueued",
        "message.queued",
        "message.running",
        "message.done",
        "message.reviewed",
        "message.user_review",
        "message.cancelled",
        "message.dead",
        "message.needs_input",
        "message.requeued",
        "message.waiting",
    )
    marks = ",".join("?" for _ in actions)
    latest_id: dict[str, int] = {}
    latest_action: dict[str, str] = {}
    user_review_id: dict[str, int] = {}
    user_review_ts: dict[str, str] = {}
    reviewed_id: dict[str, int] = {}
    for row in conn.execute(
        f"SELECT id, ts, action, target FROM audit WHERE action IN ({marks})",
        actions,
    ):
        target = row["target"]
        if not target:
            continue
        audit_id = int(row["id"])
        if audit_id >= latest_id.get(target, 0):
            latest_id[target] = audit_id
            latest_action[target] = row["action"]
        if row["action"] == "message.user_review":
            if audit_id >= user_review_id.get(target, 0):
                user_review_id[target] = audit_id
                user_review_ts[target] = row["ts"]
        elif row["action"] == "message.reviewed":
            if audit_id >= reviewed_id.get(target, 0):
                reviewed_id[target] = audit_id
    originals = {
        target: user_review_ts[target]
        for target in reviewed_id
        if latest_action.get(target) == "message.reviewed" and target in user_review_ts
    }
    missing = [
        target
        for target in reviewed_id
        if latest_action.get(target) == "message.reviewed" and target not in originals
    ]
    for start in range(0, len(missing), 500):
        chunk = missing[start : start + 500]
        chunk_marks = ",".join("?" for _ in chunk)
        for row in conn.execute(
            f"SELECT message_id, MAX(ended_at) AS ended_at FROM runs"
            f" WHERE message_id IN ({chunk_marks}) AND ended_at IS NOT NULL"
            " GROUP BY message_id",
            chunk,
        ):
            if row["ended_at"]:
                originals[row["message_id"]] = row["ended_at"]
    updates: list[tuple[str, str]] = []
    for target, original in originals.items():
        row = conn.execute(
            "SELECT state, completed_at FROM messages WHERE id = ?", (target,)
        ).fetchone()
        if row is None or row["state"] != "done":
            continue
        current = row["completed_at"]
        if current is not None and current <= original:
            continue
        updates.append((original, target))
    if not updates:
        return 0
    started = not conn.in_transaction
    if started:
        conn.execute("BEGIN IMMEDIATE")
    try:
        conn.executemany(
            "UPDATE messages SET completed_at = ? WHERE id = ?", updates
        )
        if started:
            conn.execute("COMMIT")
    except BaseException:
        if started:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
        raise
    return len(updates)


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def next_event_seq(conn: sqlite3.Connection, run_id: str) -> int:
    """Next unused ``events.seq`` for ``run_id`` (``MAX(seq) + 1``).

    Repair, retry, fallback and verify phases reuse one run id. Every phase
    must continue the run's sequence rather than restart at 1, or duplicate
    ``(run_id, seq)`` rows sort the terminal events above the transcript.
    """
    try:
        row = conn.execute(
            "SELECT COALESCE(MAX(seq), 0) AS max_seq FROM events WHERE run_id = ?",
            (str(run_id),),
        ).fetchone()
        return int(row["max_seq"] or 0) + 1
    except (sqlite3.Error, TypeError, ValueError):
        return 1


def audit(
    conn: sqlite3.Connection,
    actor: str,
    action: str,
    target: str | None = None,
    detail: object | None = None,
) -> None:
    conn.execute(
        "INSERT INTO audit(ts, actor, action, target, detail_json) VALUES (?, ?, ?, ?, ?)",
        (iso(), actor, action, target, dumps(detail or {})),
    )


def row_to_dict(row: sqlite3.Row) -> dict:
    return {key: row[key] for key in row.keys()}


_AGENT_UPSERT = """
    INSERT INTO agents(name, role, profile_path, updated_at)
    VALUES (?, ?, ?, ?)
    ON CONFLICT(name) DO UPDATE SET
        role = excluded.role,
        profile_path = excluded.profile_path,
        updated_at = excluded.updated_at
    WHERE agents.role IS NOT excluded.role
       OR agents.profile_path IS NOT excluded.profile_path
"""

_PROJECT_UPSERT = """
    INSERT INTO projects(slug, repo, path, lead, contributors_json, policy_json, updated_at)
    VALUES (?, ?, ?, ?, ?, ?, ?)
    ON CONFLICT(slug) DO UPDATE SET
        repo = excluded.repo,
        path = excluded.path,
        lead = excluded.lead,
        contributors_json = excluded.contributors_json,
        policy_json = excluded.policy_json,
        updated_at = excluded.updated_at
    WHERE projects.repo IS NOT excluded.repo
       OR projects.path IS NOT excluded.path
       OR projects.lead IS NOT excluded.lead
       OR projects.contributors_json IS NOT excluded.contributors_json
       OR projects.policy_json IS NOT excluded.policy_json
"""


def _apply_registry_upserts(conn: sqlite3.Connection, changes: list[tuple[str, tuple]]) -> None:
    """Apply registry changes in one transaction: one write-lock wait, not N."""
    if not changes:
        return
    if conn.in_transaction:
        for sql, params in changes:
            conn.execute(sql, params)
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        for sql, params in changes:
            conn.execute(sql, params)
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
        raise


def register_agents(conn: sqlite3.Connection, org, home: Path) -> None:
    """Register the roster, writing only when a row actually differs.

    Every CLI invocation opens the DB through this. Running an upsert per agent
    unconditionally took the write lock even when nothing changed, so a smoke
    check such as ``update``'s ``status --no-prs`` stalled behind the
    supervisor's writes on the multi-GB runtime DB (and timed out at 300s).
    """
    existing = {
        row["name"]: (row["role"], row["profile_path"])
        for row in conn.execute("SELECT name, role, profile_path FROM agents")
    }
    now = iso()
    changes: list[tuple[str, tuple]] = []
    for agent in org.agents.values():
        profile_path = str(agent.profile_dir(home))
        if existing.get(agent.name) == (agent.role, profile_path):
            continue
        changes.append((_AGENT_UPSERT, (agent.name, agent.role, profile_path, now)))
    _apply_registry_upserts(conn, changes)


def register_projects(conn: sqlite3.Connection, org) -> None:
    existing = {
        row["slug"]: (
            row["repo"],
            row["path"],
            row["lead"],
            row["contributors_json"],
            row["policy_json"],
        )
        for row in conn.execute(
            "SELECT slug, repo, path, lead, contributors_json, policy_json FROM projects"
        )
    }
    now = iso()
    changes: list[tuple[str, tuple]] = []
    for project in org.projects.values():
        contributors_json = dumps(project.contributors)
        policy_json = dumps(
            {
                "merge_policy": project.merge_policy,
                "allow": project.allow,
                "deny": project.deny,
                "max_credits": project.max_credits,
                "sandbox": project.sandbox,
            }
        )
        desired = (
            project.repo,
            project.path,
            project.lead,
            contributors_json,
            policy_json,
        )
        if existing.get(project.slug) == desired:
            continue
        changes.append(
            (_PROJECT_UPSERT, (project.slug, *desired, now))
        )
    _apply_registry_upserts(conn, changes)
