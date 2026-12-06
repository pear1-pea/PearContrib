"""Schema migration 1, part C: authority, operations, leases, PRs, events."""

from __future__ import annotations

from .schema_constants import ACTIONS

STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE grants (
        id TEXT PRIMARY KEY,
        identity TEXT NOT NULL,
        repository_id TEXT NOT NULL REFERENCES repositories(id) ON DELETE CASCADE,
        task_id TEXT REFERENCES tasks(id) ON DELETE CASCADE,
        repository_fingerprint TEXT NOT NULL,
        plan_id TEXT REFERENCES plans(id) ON DELETE SET NULL,
        subject_fingerprint TEXT,
        target_json TEXT,
        expires_at TEXT,
        revoked_at TEXT,
        created_by TEXT,
        reason TEXT,
        created_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX idx_grants_lookup ON grants(identity, repository_id, revoked_at)",
    f"""
    CREATE TABLE grant_actions (
        grant_id TEXT NOT NULL REFERENCES grants(id) ON DELETE CASCADE,
        action TEXT NOT NULL CHECK (action IN ({ACTIONS})),
        PRIMARY KEY (grant_id, action)
    )
    """,
    """
    CREATE TABLE operations (
        id TEXT PRIMARY KEY,
        task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
        plan_id TEXT REFERENCES plans(id) ON DELETE SET NULL,
        action TEXT NOT NULL,
        target TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        payload_hash TEXT NOT NULL,
        idempotency_key TEXT NOT NULL UNIQUE,
        state TEXT NOT NULL CHECK (state IN ('prepared','running','succeeded','failed','unknown','reconciled')),
        authorization_id TEXT REFERENCES grants(id) ON DELETE SET NULL,
        lease_id TEXT,
        lease_generation INTEGER,
        subject_fingerprint TEXT,
        attempts INTEGER NOT NULL DEFAULT 0,
        max_attempts INTEGER NOT NULL DEFAULT 3 CHECK (max_attempts > 0),
        prepared_at TEXT NOT NULL,
        started_at TEXT,
        finished_at TEXT,
        reconciled_at TEXT,
        receipt_json TEXT,
        error TEXT,
        unknown_reason TEXT,
        updated_at TEXT NOT NULL,
        CHECK (state NOT IN ('succeeded','reconciled') OR receipt_json IS NOT NULL),
        CHECK (state <> 'failed' OR error IS NOT NULL)
    )
    """,
    "CREATE INDEX idx_operations_task ON operations(task_id, state)",
    "CREATE INDEX idx_operations_state ON operations(state)",
    """
    CREATE TABLE resources (
        name TEXT PRIMARY KEY,
        description TEXT
    )
    """,
    "INSERT INTO resources(name, description) VALUES ('heavy-worker', 'One heavy worker, including its child processes')",
    """
    CREATE TABLE resource_leases (
        id TEXT PRIMARY KEY,
        resource TEXT NOT NULL REFERENCES resources(name) ON DELETE CASCADE,
        owner TEXT NOT NULL,
        generation INTEGER NOT NULL CHECK (generation > 0),
        acquired_at TEXT NOT NULL,
        heartbeat_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        released_at TEXT,
        status TEXT NOT NULL CHECK (status IN ('active','released','expired')),
        previous_lease_id TEXT,
        metadata_json TEXT NOT NULL DEFAULT '{}',
        UNIQUE (resource, generation)
    )
    """,
    "CREATE UNIQUE INDEX idx_leases_one_active ON resource_leases(resource) WHERE status = 'active'",
    "CREATE INDEX idx_leases_expiry ON resource_leases(status, expires_at)",
    """
    CREATE TABLE pull_requests (
        id TEXT PRIMARY KEY,
        task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
        repository_id TEXT NOT NULL REFERENCES repositories(id) ON DELETE CASCADE,
        number INTEGER NOT NULL CHECK (number > 0),
        url TEXT,
        state TEXT NOT NULL CHECK (state IN ('open','closed','merged')),
        head_sha TEXT,
        base_branch TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        UNIQUE (repository_id, number)
    )
    """,
    """
    CREATE TABLE pr_reviews (
        id TEXT PRIMARY KEY,
        pull_request_id TEXT NOT NULL REFERENCES pull_requests(id) ON DELETE CASCADE,
        reviewer TEXT NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('approved','changes_requested','commented','pending')),
        commit_sha TEXT,
        submitted_at TEXT,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE reconciliation_items (
        id TEXT PRIMARY KEY,
        kind TEXT NOT NULL CHECK (kind IN ('operation','lease','workspace')),
        reference_id TEXT NOT NULL,
        reason TEXT NOT NULL,
        created_at TEXT NOT NULL,
        resolved_at TEXT,
        resolution TEXT,
        metadata_json TEXT NOT NULL DEFAULT '{}'
    )
    """,
    "CREATE INDEX idx_reconciliation_pending ON reconciliation_items(resolved_at, created_at)",
    """
    CREATE TABLE events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        entity_type TEXT NOT NULL,
        entity_id TEXT NOT NULL,
        task_id TEXT,
        event_type TEXT NOT NULL,
        payload_json TEXT NOT NULL DEFAULT '{}',
        actor TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX idx_events_entity ON events(entity_type, entity_id, id)",
    "CREATE INDEX idx_events_task ON events(task_id, id)",
    """
    CREATE TRIGGER events_no_update BEFORE UPDATE ON events
    BEGIN
        SELECT RAISE(ABORT, 'events are append-only');
    END
    """,
    """
    CREATE TRIGGER events_no_delete BEFORE DELETE ON events
    BEGIN
        SELECT RAISE(ABORT, 'events are append-only');
    END
    """,
)
