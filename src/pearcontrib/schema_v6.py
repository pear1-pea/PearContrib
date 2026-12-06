"""Schema migration 6: reusable historical baselines for repeated results.

Version 5 made both baseline and result receipt IDs unique. A baseline is an
immutable reproduction and may legitimately support more than one later result
receipt (for example a repeated final checkpoint or a post-commit rerun). This
migration rebuilds the pairing table so only the result side stays unique while
preserving every existing pairing and the immutability triggers.
"""

from __future__ import annotations

STATEMENTS: tuple[str, ...] = (
    "DROP TRIGGER IF EXISTS check_pairings_no_update",
    "DROP TRIGGER IF EXISTS check_pairings_no_delete",
    """
    CREATE TABLE check_pairings_v6 (
        id TEXT PRIMARY KEY,
        task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
        plan_id TEXT REFERENCES plans(id) ON DELETE SET NULL,
        baseline_check_id TEXT NOT NULL REFERENCES checks(id) ON DELETE CASCADE,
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
    """
    INSERT INTO check_pairings_v6(
        id, task_id, plan_id, baseline_check_id, result_check_id, pairing_kind,
        baseline_fingerprint, result_fingerprint, command_fingerprint,
        environment_fingerprint, created_by, created_at, metadata_json)
    SELECT
        id, task_id, plan_id, baseline_check_id, result_check_id, pairing_kind,
        baseline_fingerprint, result_fingerprint, command_fingerprint,
        environment_fingerprint, created_by, created_at, metadata_json
    FROM check_pairings
    """,
    "DROP TABLE check_pairings",
    "ALTER TABLE check_pairings_v6 RENAME TO check_pairings",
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
)
