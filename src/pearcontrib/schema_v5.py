"""Schema migration 5: worker sessions, contribution destinations, pairings."""

from __future__ import annotations

STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE worker_sessions (
        session_id TEXT PRIMARY KEY,
        task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
        attempt_id TEXT REFERENCES execution_attempts(id) ON DELETE SET NULL,
        workspace_path TEXT NOT NULL,
        model TEXT NOT NULL,
        created_at TEXT NOT NULL,
        last_used_at TEXT NOT NULL,
        metadata_json TEXT NOT NULL DEFAULT '{}'
    )
    """,
    "CREATE INDEX idx_worker_sessions_task ON worker_sessions(task_id, last_used_at)",
    """
    CREATE TABLE contribution_destinations (
        task_id TEXT PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
        repository_id TEXT NOT NULL REFERENCES repositories(id) ON DELETE CASCADE,
        head_owner TEXT,
        head_repository TEXT,
        remote TEXT NOT NULL DEFAULT 'origin',
        branch TEXT NOT NULL,
        base_branch TEXT,
        workspace_path TEXT NOT NULL,
        metadata_json TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE check_pairings (
        id TEXT PRIMARY KEY,
        task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
        plan_id TEXT REFERENCES plans(id) ON DELETE SET NULL,
        baseline_check_id TEXT NOT NULL UNIQUE REFERENCES checks(id) ON DELETE CASCADE,
        result_check_id TEXT NOT NULL UNIQUE REFERENCES checks(id) ON DELETE CASCADE,
        pairing_kind TEXT NOT NULL CHECK (pairing_kind IN ('bug','perf')),
        baseline_fingerprint TEXT NOT NULL,
        result_fingerprint TEXT NOT NULL,
        command_fingerprint TEXT,
        environment_fingerprint TEXT,
        created_by TEXT NOT NULL,
        created_at TEXT NOT NULL,
        metadata_json TEXT NOT NULL DEFAULT '{}'
    )
    """,
    "CREATE INDEX idx_check_pairings_task ON check_pairings(task_id, pairing_kind)",
    """
    CREATE TRIGGER check_pairings_no_update BEFORE UPDATE ON check_pairings
    BEGIN
        SELECT RAISE(ABORT, 'check pairings are immutable');
    END
    """,
    """
    CREATE TRIGGER check_pairings_no_delete BEFORE DELETE ON check_pairings
    BEGIN
        SELECT RAISE(ABORT, 'check pairings are immutable');
    END
    """,
    """
    ALTER TABLE pull_requests
      ADD COLUMN draft INTEGER NOT NULL DEFAULT 0 CHECK (draft IN (0, 1))
    """,
    "ALTER TABLE execution_attempts ADD COLUMN exit_code INTEGER",
    "ALTER TABLE execution_attempts ADD COLUMN worker_session_id TEXT",
    "ALTER TABLE execution_attempts ADD COLUMN log_path TEXT",
)
