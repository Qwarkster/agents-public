-- Supervisor schema. Idempotent; safe to run on every start.
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS agents (
    name         TEXT PRIMARY KEY,
    role         TEXT NOT NULL DEFAULT '',
    profile_path TEXT NOT NULL DEFAULT '',
    state        TEXT NOT NULL DEFAULT 'idle',
    last_seen_at TEXT,
    updated_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS projects (
    slug              TEXT PRIMARY KEY,
    repo              TEXT,
    path              TEXT,
    lead              TEXT,
    contributors_json TEXT NOT NULL DEFAULT '[]',
    policy_json       TEXT NOT NULL DEFAULT '{}',
    updated_at        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    id              TEXT PRIMARY KEY,
    root_id         TEXT NOT NULL,
    reply_to        TEXT,
    sender          TEXT NOT NULL,
    recipient       TEXT NOT NULL,
    cc_json         TEXT NOT NULL DEFAULT '[]',
    type            TEXT NOT NULL,
    project         TEXT,
    priority        INTEGER NOT NULL DEFAULT 1,
    state           TEXT NOT NULL DEFAULT 'queued',
    subject         TEXT NOT NULL,
    body            TEXT NOT NULL DEFAULT '',
    refs_json       TEXT NOT NULL DEFAULT '{}',
    idempotency_key TEXT UNIQUE,
    expects_reply   INTEGER NOT NULL DEFAULT 0,
    session_id      TEXT,
    lane            TEXT,
    parent_id       TEXT,
    worktree        TEXT,
    branch          TEXT,
    attempts        INTEGER NOT NULL DEFAULT 0,
    max_attempts    INTEGER NOT NULL DEFAULT 2,
    lease_until     TEXT,
    claimed_at      TEXT,
    last_error      TEXT,
    not_before      TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    completed_at    TEXT,
    category        TEXT,
    cancel_reason   TEXT,
    cancel_detail   TEXT,
    notify_email    TEXT NOT NULL DEFAULT 'inherited'
);

-- Identity keys a dispatched message can be found by. ``messages.idempotency_key``
-- stores one key (and stays the authoritative explicit key when the caller
-- supplied one); dispatch dedupe must also be able to find that same message by
-- its scope, content and intent keys, whichever dispatch wrote it first.
CREATE TABLE IF NOT EXISTS dispatch_aliases (
    key        TEXT PRIMARY KEY,
    message_id TEXT NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_dispatch_aliases_message ON dispatch_aliases(message_id);
CREATE INDEX IF NOT EXISTS idx_messages_queue ON messages(recipient, state, priority DESC, created_at);
CREATE INDEX IF NOT EXISTS idx_messages_root ON messages(root_id, created_at);
CREATE INDEX IF NOT EXISTS idx_messages_state ON messages(state, updated_at);
-- idx_messages_parent is created by _migrate, not here: on an existing database
-- the CREATE TABLE above is a no-op, so an index over parent_id would run before
-- the column exists and abort the whole script.

CREATE TABLE IF NOT EXISTS runs (
    id              TEXT PRIMARY KEY,
    message_id      TEXT NOT NULL REFERENCES messages(id),
    agent           TEXT NOT NULL,
    project         TEXT,
    mode            TEXT NOT NULL DEFAULT 'job',
    session_id      TEXT,
    pid             INTEGER,
    status          TEXT NOT NULL DEFAULT 'running',
    exit_code       INTEGER,
    credits         REAL,
    tokens_json     TEXT,
    result_json     TEXT,
    transcript_path TEXT,
    workdir         TEXT,
    log_path        TEXT,
    error           TEXT,
    stop_cause      TEXT,
    loop_guard_json TEXT,
    pid_start       TEXT,
    stale_observations INTEGER NOT NULL DEFAULT 0,
    stale_since     TEXT,
    started_at      TEXT NOT NULL,
    heartbeat_at    TEXT,
    ended_at        TEXT,
    paused_at       TEXT
);

CREATE INDEX IF NOT EXISTS idx_runs_message ON runs(message_id, started_at);
CREATE INDEX IF NOT EXISTS idx_runs_status ON runs(status, heartbeat_at);

CREATE TABLE IF NOT EXISTS events (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id   TEXT NOT NULL REFERENCES runs(id),
    seq      INTEGER NOT NULL,
    ts       TEXT NOT NULL,
    type     TEXT NOT NULL,
    agent_id TEXT,
    payload  TEXT
);

CREATE INDEX IF NOT EXISTS idx_events_run ON events(run_id, seq);
-- Type-filtered event reads (metrics snapshots, retention) join runs on run_id;
-- without this index every events query scans the whole ~1GB table.
CREATE INDEX IF NOT EXISTS idx_events_type_run ON events(type, run_id);

-- Mid-turn steering requests for warm ACP runs. The run thread claims a row,
-- sends the text as a new session/prompt (which cancels the in-flight turn),
-- then records the outcome. Rows are never replayed after a run ends.
CREATE TABLE IF NOT EXISTS steering (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id       TEXT NOT NULL REFERENCES runs(id),
    message_id   TEXT,
    actor        TEXT NOT NULL DEFAULT 'web',
    text         TEXT NOT NULL,
    state        TEXT NOT NULL DEFAULT 'pending',
    error        TEXT,
    created_at   TEXT NOT NULL,
    delivered_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_steering_run ON steering(run_id, state);

CREATE TABLE IF NOT EXISTS schedules (
    id        TEXT PRIMARY KEY,
    agent     TEXT NOT NULL,
    spec_json TEXT NOT NULL,
    next_run  TEXT,
    last_run  TEXT,
    enabled   INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL,
    deferred_json TEXT
);

CREATE TABLE IF NOT EXISTS memories (
    id             TEXT PRIMARY KEY,
    scope          TEXT NOT NULL,
    agent          TEXT NOT NULL,
    key            TEXT NOT NULL,
    value          TEXT NOT NULL,
    confidence     REAL NOT NULL DEFAULT 0.7,
    source_message TEXT,
    source_run     TEXT,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    -- R7: optional TTL for time-scoped facts (trials, interim decisions).
    -- Garden deletes rows whose expires_at is in the past, except facts cited
    -- by an in_progress backlog row or a live message.
    expires_at     TEXT,
    UNIQUE(scope, agent, key)
);

-- Ordering index for the two hot fact queries (prompt fill and the key index):
-- ``WHERE scope = ... ORDER BY confidence DESC, updated_at DESC, key``. The
-- trailing key covers the tiebreak, so the per-scope query needs no temp
-- B-tree. Measured 13.3 ms -> 0.24 ms at ~6.9k rows; ~1 s would become ~10 ms
-- at 360k.
CREATE INDEX IF NOT EXISTS idx_memories_scope_confidence
    ON memories(scope, confidence DESC, updated_at DESC, key ASC);

-- Full-text memory index lives in db.MEMORY_FTS_SQL: it is created separately so a
-- SQLite build without FTS5 still runs, falling back to LIKE search.

CREATE TABLE IF NOT EXISTS audit (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          TEXT NOT NULL,
    actor       TEXT NOT NULL,
    action      TEXT NOT NULL,
    target      TEXT,
    detail_json TEXT
);

CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit(ts);

-- Inbound email threads bridged to inbox messages. The Message-ID is the
-- idempotency key; References/In-Reply-To map a human reply back to the
-- agent message (and its session) that produced the notification.
CREATE TABLE IF NOT EXISTS email_messages (
    message_id        TEXT PRIMARY KEY,
    thread_root_id    TEXT NOT NULL,
    reply_to          TEXT,
    agent_message_id  TEXT NOT NULL,
    sender            TEXT NOT NULL,
    recipient         TEXT NOT NULL,
    subject           TEXT,
    received_at       TEXT,
    status            TEXT NOT NULL DEFAULT 'accepted',
    error             TEXT,
    created_at        TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_email_messages_thread ON email_messages(thread_root_id, created_at);
CREATE INDEX IF NOT EXISTS idx_email_messages_created ON email_messages(created_at);

-- Inbound attachment metadata. Accepted rows point at a stored file under
-- inbox/attachments/<message-id>/; rejected rows keep the reason and no bytes.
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

-- Outbound email queue. Agents have no network, so they queue here and the
-- supervisor (host process) drains it. The Message-ID is allocated at enqueue
-- time and mirrored into email_messages so replies thread back to the agent.
CREATE TABLE IF NOT EXISTS outbox (
    id               TEXT PRIMARY KEY,
    kind             TEXT NOT NULL DEFAULT 'notification',
    agent            TEXT NOT NULL,
    sender           TEXT NOT NULL,
    recipients       TEXT NOT NULL,
    subject          TEXT NOT NULL,
    body             TEXT NOT NULL,
    message_id       TEXT NOT NULL,
    root_id          TEXT,
    agent_message_id TEXT,
    in_reply_to      TEXT,
    refs             TEXT,
    status           TEXT NOT NULL DEFAULT 'queued',
    attempts         INTEGER NOT NULL DEFAULT 0,
    error            TEXT,
    idempotency_key  TEXT,
    created_at       TEXT NOT NULL,
    sending_at       TEXT,
    sent_at          TEXT,
    attachments      TEXT,
    transport        TEXT NOT NULL DEFAULT 'email',
    next_attempt_at  TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_outbox_message_id ON outbox(message_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_outbox_idempotency ON outbox(idempotency_key) WHERE idempotency_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_outbox_status ON outbox(status, created_at);

-- Intent-fingerprint claims (SI-049). A claim is live while its message is
-- queued/claimed/running, so a failed or finished message frees the
-- fingerprint without any state-transition hook.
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
CREATE INDEX IF NOT EXISTS idx_intent_claims_fingerprint ON intent_claims(fingerprint, created_at);

-- Queued-supervisor-restart resume intents. One row per interrupted message:
-- the same task resumes in the same native session from the saved checkpoint
-- after the new supervisor boots instead of being requeued as new work.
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
CREATE INDEX IF NOT EXISTS idx_restart_resumes_state ON restart_resumes(state);
