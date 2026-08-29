from __future__ import annotations

from master.db.store import Store

SCHEMA_VERSION = 8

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
    planner_claim_id TEXT,
    planner_claimed_at TEXT,
    worktree_path TEXT,
    target_ref TEXT,
    owner_client_id TEXT,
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

CREATE TABLE IF NOT EXISTS page_mappings (
    id TEXT PRIMARY KEY,
    origin TEXT NOT NULL,
    path_prefix TEXT NOT NULL,
    project TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS task_inputs (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK(kind IN ('initial', 'feedback')),
    source TEXT NOT NULL,
    text TEXT NOT NULL,
    data TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL CHECK(status IN ('pending', 'delivering', 'applied', 'failed')),
    delivery_id TEXT NOT NULL UNIQUE,
    delivery_attempts INTEGER NOT NULL DEFAULT 0,
    last_attempt_at TEXT,
    application TEXT,
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS eagle_submissions (
    id TEXT PRIMARY KEY,
    payload_sha256 TEXT NOT NULL,
    project TEXT NOT NULL,
    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    task_input_id TEXT NOT NULL UNIQUE REFERENCES task_inputs(id) ON DELETE CASCADE,
    route TEXT NOT NULL CHECK(route IN ('new_task', 'task_feedback')),
    mapping_id TEXT NOT NULL REFERENCES page_mappings(id),
    source_url TEXT NOT NULL,
    page_title TEXT NOT NULL,
    artifact_dir TEXT NOT NULL,
    screenshot_sha256 TEXT NOT NULL,
    screenshot_bytes INTEGER NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('accepted', 'applied', 'failed')),
    artifact_expires_at TEXT,
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS eagle_captures (
    id TEXT PRIMARY KEY,
    payload_sha256 TEXT NOT NULL,
    project TEXT NOT NULL,
    mapping_id TEXT NOT NULL,
    source_url TEXT NOT NULL,
    page_title TEXT NOT NULL,
    artifact_dir TEXT NOT NULL,
    screenshot_sha256 TEXT NOT NULL,
    screenshot_bytes INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'accepted',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS task_actions (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    action_key TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('plan_revision', 'review_invalidation', 'rework')),
    payload TEXT NOT NULL,
    status TEXT NOT NULL
        CHECK(status IN ('pending', 'running', 'completed', 'failed', 'superseded')),
    claim_token TEXT,
    claimed_at TEXT,
    worker_id TEXT REFERENCES workers(id) ON DELETE SET NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(task_id, action_key)
);

CREATE TABLE IF NOT EXISTS task_input_action_links (
    task_input_id TEXT NOT NULL REFERENCES task_inputs(id) ON DELETE CASCADE,
    task_action_id TEXT NOT NULL REFERENCES task_actions(id) ON DELETE CASCADE,
    PRIMARY KEY(task_input_id, task_action_id)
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
CREATE INDEX IF NOT EXISTS idx_page_mappings_origin ON page_mappings(origin);
CREATE UNIQUE INDEX IF NOT EXISTS idx_page_mappings_active_origin_prefix
    ON page_mappings(origin, path_prefix) WHERE deleted_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_task_inputs_pending ON task_inputs(task_id, status, created_at);
CREATE INDEX IF NOT EXISTS idx_eagle_submissions_task ON eagle_submissions(task_id, created_at);
CREATE INDEX IF NOT EXISTS idx_task_actions_pending ON task_actions(task_id, status, created_at);
CREATE INDEX IF NOT EXISTS idx_eagle_captures_project ON eagle_captures(project, created_at);
"""


def _split_statements(sql: str) -> list[str]:
    statements = []
    for statement in sql.strip().split(";"):
        statement = statement.strip()
        if statement:
            statements.append(statement)
    return statements


async def _add_column_if_missing(
    store: Store, table: str, column: str, ddl: str
) -> None:
    rows = await store.fetch_all(f"PRAGMA table_info({table})")
    if any(row["name"] == column for row in rows):
        return
    await store.execute(ddl)


_MigrationStep = str | tuple[str, str, str]

_MIGRATIONS: dict[int, list[_MigrationStep]] = {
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
    6: [
        "CREATE TABLE IF NOT EXISTS page_mappings ("
        "id TEXT PRIMARY KEY, origin TEXT NOT NULL, path_prefix TEXT NOT NULL, "
        "project TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, "
        "deleted_at TEXT)",
        "CREATE INDEX IF NOT EXISTS idx_page_mappings_origin ON page_mappings(origin)",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_page_mappings_active_origin_prefix "
        "ON page_mappings(origin, path_prefix) WHERE deleted_at IS NULL",
        "CREATE TABLE IF NOT EXISTS task_inputs ("
        "id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE, "
        "kind TEXT NOT NULL CHECK(kind IN ('initial', 'feedback')), "
        "source TEXT NOT NULL, text TEXT NOT NULL, data TEXT NOT NULL DEFAULT '{}', "
        "status TEXT NOT NULL CHECK(status IN ('pending', 'delivering', 'applied', 'failed')), "
        "delivery_id TEXT NOT NULL UNIQUE, delivery_attempts INTEGER NOT NULL DEFAULT 0, "
        "last_attempt_at TEXT, application TEXT, error TEXT, "
        "created_at TEXT NOT NULL, updated_at TEXT NOT NULL)",
        "CREATE INDEX IF NOT EXISTS idx_task_inputs_pending "
        "ON task_inputs(task_id, status, created_at)",
        "CREATE TABLE IF NOT EXISTS eagle_submissions ("
        "id TEXT PRIMARY KEY, payload_sha256 TEXT NOT NULL, project TEXT NOT NULL, "
        "task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE, "
        "task_input_id TEXT NOT NULL UNIQUE REFERENCES task_inputs(id) ON DELETE CASCADE, "
        "route TEXT NOT NULL CHECK(route IN ('new_task', 'task_feedback')), "
        "mapping_id TEXT NOT NULL REFERENCES page_mappings(id), "
        "source_url TEXT NOT NULL, page_title TEXT NOT NULL, artifact_dir TEXT NOT NULL, "
        "screenshot_sha256 TEXT NOT NULL, screenshot_bytes INTEGER NOT NULL, "
        "status TEXT NOT NULL CHECK(status IN ('accepted', 'applied', 'failed')), "
        "artifact_expires_at TEXT, error TEXT, "
        "created_at TEXT NOT NULL, updated_at TEXT NOT NULL)",
        "CREATE INDEX IF NOT EXISTS idx_eagle_submissions_task "
        "ON eagle_submissions(task_id, created_at)",
        "CREATE TABLE IF NOT EXISTS task_actions ("
        "id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE, "
        "action_key TEXT NOT NULL, "
        "kind TEXT NOT NULL CHECK(kind IN ('plan_revision', 'review_invalidation', 'rework')), "
        "payload TEXT NOT NULL, "
        "status TEXT NOT NULL CHECK(status IN "
        "('pending', 'running', 'completed', 'failed', 'superseded')), "
        "claim_token TEXT, claimed_at TEXT, "
        "worker_id TEXT REFERENCES workers(id) ON DELETE SET NULL, "
        "attempts INTEGER NOT NULL DEFAULT 0, error TEXT, "
        "created_at TEXT NOT NULL, updated_at TEXT NOT NULL, "
        "UNIQUE(task_id, action_key))",
        "CREATE INDEX IF NOT EXISTS idx_task_actions_pending "
        "ON task_actions(task_id, status, created_at)",
        "CREATE TABLE IF NOT EXISTS task_input_action_links ("
        "task_input_id TEXT NOT NULL REFERENCES task_inputs(id) ON DELETE CASCADE, "
        "task_action_id TEXT NOT NULL REFERENCES task_actions(id) ON DELETE CASCADE, "
        "PRIMARY KEY(task_input_id, task_action_id))",
        ("tasks", "planner_claim_id", "ALTER TABLE tasks ADD COLUMN planner_claim_id TEXT"),
        ("tasks", "planner_claimed_at", "ALTER TABLE tasks ADD COLUMN planner_claimed_at TEXT"),
    ],
    7: [
        "CREATE TABLE IF NOT EXISTS eagle_captures ("
        "id TEXT PRIMARY KEY, payload_sha256 TEXT NOT NULL, project TEXT NOT NULL, "
        "mapping_id TEXT NOT NULL, source_url TEXT NOT NULL, page_title TEXT NOT NULL, "
        "artifact_dir TEXT NOT NULL, screenshot_sha256 TEXT NOT NULL, "
        "screenshot_bytes INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'accepted', "
        "created_at TEXT NOT NULL, updated_at TEXT NOT NULL)",
        "CREATE INDEX IF NOT EXISTS idx_eagle_captures_project "
        "ON eagle_captures(project, created_at)",
    ],
    8: [
        ("tasks", "owner_client_id", "ALTER TABLE tasks ADD COLUMN owner_client_id TEXT"),
    ],
}


async def _run_migration_statement(store: Store, statement: _MigrationStep) -> None:
    if isinstance(statement, tuple):
        table, column, ddl = statement
        await _add_column_if_missing(store, table, column, ddl)
    else:
        await store.execute(statement)


async def initialize(store: Store) -> None:
    has_version_table = await store.fetch_val(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='schema_version'"
    )

    if not has_version_table:
        for statement in _split_statements(_TABLES):
            await store.execute(statement)
        await store.execute(
            "INSERT INTO schema_version (version) VALUES (?)", (SCHEMA_VERSION,)
        )
        return

    current = await check_version(store)
    if current > SCHEMA_VERSION:
        raise RuntimeError(
            f"database version {current} is newer than executable version {SCHEMA_VERSION}"
        )
    if current == SCHEMA_VERSION:
        return

    for version in sorted(_MIGRATIONS):
        if version <= current or version > SCHEMA_VERSION:
            continue
        async with store.transaction():
            for statement in _MIGRATIONS[version]:
                await _run_migration_statement(store, statement)
            await store.execute("UPDATE schema_version SET version = ?", (version,))


async def check_version(store: Store) -> int:
    row = await store.fetch_val("SELECT version FROM schema_version LIMIT 1")
    return int(row) if row is not None else 0
