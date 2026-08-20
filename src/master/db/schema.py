from __future__ import annotations

from master.db.store import Store

SCHEMA_VERSION = 5

_TABLES = """
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now')),
    type TEXT NOT NULL,
    task_id TEXT,
    worker_id TEXT,
    project TEXT,
    data TEXT
);

CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    project TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    kind TEXT NOT NULL DEFAULT 'feature',
    summary TEXT NOT NULL DEFAULT '',
    output_tokens INTEGER NOT NULL DEFAULT 0,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    scope TEXT NOT NULL DEFAULT '',
    planner_session TEXT,
    worktree_path TEXT,
    target_ref TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now'))
);

CREATE TABLE IF NOT EXISTS workers (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    status TEXT NOT NULL DEFAULT 'starting',
    brief_summary TEXT NOT NULL DEFAULT '',
    session_id TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now'))
);

CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    role TEXT NOT NULL,
    pid INTEGER,
    port INTEGER,
    status TEXT NOT NULL DEFAULT 'warming',
    task_id TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now'))
);

CREATE TABLE IF NOT EXISTS inbox (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    questions TEXT NOT NULL DEFAULT '[]',
    answers TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    context TEXT NOT NULL DEFAULT '',
    source_type TEXT NOT NULL DEFAULT 'task',
    session_id TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now'))
);

CREATE TABLE IF NOT EXISTS brainstorm_sessions (
    id TEXT PRIMARY KEY,
    project TEXT NOT NULL,
    topic TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'researching',
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now'))
);

CREATE TABLE IF NOT EXISTS brainstorm_rounds (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES brainstorm_sessions(id),
    round_number INTEGER NOT NULL,
    context TEXT NOT NULL DEFAULT '',
    questions TEXT NOT NULL DEFAULT '[]',
    answers TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now')),
    answered_at TEXT
);

CREATE TABLE IF NOT EXISTS review_cards (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES brainstorm_sessions(id),
    section_title TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL DEFAULT '',
    feedback TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now'))
);

CREATE TABLE IF NOT EXISTS experiences (
    id TEXT PRIMARY KEY,
    project TEXT NOT NULL,
    role TEXT NOT NULL,
    category TEXT NOT NULL,
    content TEXT NOT NULL,
    source_task_id TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now'))
);

CREATE TABLE IF NOT EXISTS learnings (
    id TEXT PRIMARY KEY,
    project TEXT,
    role TEXT,
    content TEXT NOT NULL,
    confirmed INTEGER NOT NULL DEFAULT 0,
    source_experience_ids TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now'))
);

CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_events_type ON events(type);
CREATE INDEX IF NOT EXISTS idx_events_task_id ON events(task_id);
CREATE INDEX IF NOT EXISTS idx_events_timestamp ON events(timestamp);
CREATE INDEX IF NOT EXISTS idx_workers_task_id ON workers(task_id);
CREATE INDEX IF NOT EXISTS idx_inbox_task_id ON inbox(task_id);
CREATE INDEX IF NOT EXISTS idx_inbox_status ON inbox(status);
CREATE INDEX IF NOT EXISTS idx_experiences_project ON experiences(project);
CREATE INDEX IF NOT EXISTS idx_experiences_role ON experiences(role);
CREATE INDEX IF NOT EXISTS idx_learnings_confirmed ON learnings(confirmed);
CREATE INDEX IF NOT EXISTS idx_brainstorm_rounds_session ON brainstorm_rounds(session_id);
CREATE INDEX IF NOT EXISTS idx_review_cards_session ON review_cards(session_id);
CREATE INDEX IF NOT EXISTS idx_review_cards_status ON review_cards(status);
"""


_MIGRATIONS = {
    2: ["ALTER TABLE tasks ADD COLUMN output_tokens INTEGER NOT NULL DEFAULT 0"],
    3: [
        "CREATE TABLE IF NOT EXISTS brainstorm_sessions ("
        "id TEXT PRIMARY KEY, project TEXT NOT NULL, topic TEXT NOT NULL, "
        "status TEXT NOT NULL DEFAULT 'researching', "
        "created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now')), "
        "updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now')))",
        "CREATE TABLE IF NOT EXISTS brainstorm_rounds ("
        "id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES brainstorm_sessions(id), "
        "round_number INTEGER NOT NULL, context TEXT NOT NULL DEFAULT '', "
        "questions TEXT NOT NULL DEFAULT '[]', answers TEXT, "
        "created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now')), "
        "answered_at TEXT)",
        "CREATE TABLE IF NOT EXISTS review_cards ("
        "id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES brainstorm_sessions(id), "
        "section_title TEXT NOT NULL DEFAULT '', content TEXT NOT NULL DEFAULT '', "
        "feedback TEXT, status TEXT NOT NULL DEFAULT 'pending', "
        "created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now')), "
        "updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now')))",
        "CREATE INDEX IF NOT EXISTS idx_brainstorm_rounds_session ON brainstorm_rounds(session_id)",
        "CREATE INDEX IF NOT EXISTS idx_review_cards_session ON review_cards(session_id)",
        "CREATE INDEX IF NOT EXISTS idx_review_cards_status ON review_cards(status)",
        "ALTER TABLE inbox ADD COLUMN context TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE inbox ADD COLUMN source_type TEXT NOT NULL DEFAULT 'task'",
        "ALTER TABLE inbox ADD COLUMN session_id TEXT",
        "ALTER TABLE tasks ADD COLUMN target_ref TEXT",
        "UPDATE tasks SET kind = 'research' WHERE kind = 'investigation'",
    ],
    4: ["ALTER TABLE tasks ADD COLUMN input_tokens INTEGER NOT NULL DEFAULT 0"],
    5: ["ALTER TABLE tasks ADD COLUMN scope TEXT NOT NULL DEFAULT ''"],
}


async def initialize(store: Store) -> None:
    for statement in _TABLES.strip().split(";"):
        statement = statement.strip()
        if statement:
            await store.db.execute(statement)
    existing = await store.fetch_val("SELECT version FROM schema_version LIMIT 1")

    # Migrations run unconditionally on every call (not just when upgrading from
    # an older stored version) so data-fixup migrations reliably converge even
    # if they're introduced after a DB is already stamped at SCHEMA_VERSION.
    # Each statement must be safe to re-run: ALTER TABLE errors (column already
    # exists) are swallowed, and data UPDATEs are naturally idempotent.
    for version in sorted(_MIGRATIONS):
        if version > SCHEMA_VERSION:
            continue
        for sql in _MIGRATIONS[version]:
            try:
                await store.db.execute(sql)
            except Exception:
                pass

    if existing is None:
        await store.db.execute(
            "INSERT INTO schema_version (version) VALUES (?)", (SCHEMA_VERSION,)
        )
    elif int(existing) < SCHEMA_VERSION:
        await store.db.execute(
            "UPDATE schema_version SET version = ?", (SCHEMA_VERSION,)
        )
    await store.db.commit()


async def check_version(store: Store) -> int:
    row = await store.fetch_val("SELECT version FROM schema_version LIMIT 1")
    return int(row) if row is not None else 0
