"""Schema migration 3: phase-2 worktrees, snapshots, checks, sync, review items."""

from __future__ import annotations

STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE worktree_registrations (
        id TEXT PRIMARY KEY,
        task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
        repository_id TEXT NOT NULL REFERENCES repositories(id) ON DELETE CASCADE,
        path TEXT NOT NULL UNIQUE,
        owner TEXT NOT NULL,
        base_ref TEXT,
        base_sha TEXT,
        created_at TEXT NOT NULL,
        released_at TEXT,
        metadata_json TEXT NOT NULL DEFAULT '{}'
    )
    """,
    "CREATE INDEX idx_worktree_registrations_task ON worktree_registrations(task_id, released_at)",
    """
    CREATE TABLE remote_snapshots (
        id TEXT PRIMARY KEY,
        repository_id TEXT NOT NULL REFERENCES repositories(id) ON DELETE CASCADE,
        task_id TEXT REFERENCES tasks(id) ON DELETE SET NULL,
        kind TEXT NOT NULL,
        source_ref TEXT,
        query TEXT,
        source TEXT NOT NULL,
        fetched_at TEXT NOT NULL,
        page_count INTEGER NOT NULL DEFAULT 0,
        item_count INTEGER NOT NULL DEFAULT 0,
        complete INTEGER NOT NULL DEFAULT 0 CHECK (complete IN (0, 1)),
        truncated INTEGER NOT NULL DEFAULT 0 CHECK (truncated IN (0, 1)),
        unknown_reason TEXT,
        payload_json TEXT NOT NULL DEFAULT '{}',
        metadata_json TEXT NOT NULL DEFAULT '{}'
    )
    """,
    "CREATE INDEX idx_remote_snapshots_task ON remote_snapshots(task_id, kind, fetched_at)",
    """
    CREATE TABLE check_definitions (
        id TEXT PRIMARY KEY,
        task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
        name TEXT NOT NULL,
        kind TEXT NOT NULL,
        command_json TEXT NOT NULL,
        cwd TEXT,
        timeout_seconds INTEGER NOT NULL DEFAULT 300 CHECK (timeout_seconds > 0),
        environment_json TEXT NOT NULL DEFAULT '{}',
        expected TEXT NOT NULL DEFAULT 'pass' CHECK (expected IN ('pass','fail','record')),
        required INTEGER NOT NULL DEFAULT 1 CHECK (required IN (0, 1)),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        UNIQUE (task_id, name)
    )
    """,
    """
    CREATE TABLE review_items (
        id TEXT PRIMARY KEY,
        task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
        pull_request_id TEXT REFERENCES pull_requests(id) ON DELETE CASCADE,
        source_kind TEXT NOT NULL,
        source_id TEXT NOT NULL,
        path TEXT,
        line INTEGER,
        code_sha TEXT,
        state TEXT NOT NULL CHECK (state IN ('open','code_addressed','reply_pending','upstream_resolved')),
        statement TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        UNIQUE (task_id, source_kind, source_id)
    )
    """,
    "CREATE INDEX idx_review_items_task ON review_items(task_id, state)",
    """
    CREATE TABLE monitor_claims (
        scope TEXT PRIMARY KEY,
        owner TEXT NOT NULL,
        claimed_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        released_at TEXT
    )
    """,
    """
    CREATE TABLE overlap_dispositions (
        id TEXT PRIMARY KEY,
        task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
        source TEXT NOT NULL,
        disposition TEXT NOT NULL CHECK (disposition IN ('duplicate','partial','continue_with_reason')),
        reason TEXT NOT NULL,
        evidence_id TEXT REFERENCES evidence(id) ON DELETE SET NULL,
        created_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX idx_overlap_dispositions_task ON overlap_dispositions(task_id, created_at)",
)
