"""Schema migration 1, part B: plans, attempts, workspaces, evidence, checks."""

from __future__ import annotations

from .schema_constants import CHECK_STATUSES

STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE plans (
        id TEXT PRIMARY KEY,
        task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
        version INTEGER NOT NULL CHECK (version > 0),
        status TEXT NOT NULL CHECK (status IN ('draft','accepted','superseded','rejected')),
        scope TEXT NOT NULL CHECK (trim(scope) <> ''),
        summary TEXT,
        created_at TEXT NOT NULL,
        accepted_at TEXT,
        accepted_by TEXT,
        superseded_by TEXT REFERENCES plans(id),
        UNIQUE (task_id, version)
    )
    """,
    "CREATE UNIQUE INDEX idx_plans_one_accepted ON plans(task_id) WHERE status = 'accepted'",
    """
    CREATE TABLE acceptance_criteria (
        id TEXT PRIMARY KEY,
        plan_id TEXT NOT NULL REFERENCES plans(id) ON DELETE CASCADE,
        position INTEGER NOT NULL CHECK (position >= 0),
        statement TEXT NOT NULL CHECK (trim(statement) <> ''),
        check_kind TEXT,
        required INTEGER NOT NULL DEFAULT 1 CHECK (required IN (0, 1)),
        UNIQUE (plan_id, position)
    )
    """,
    """
    CREATE TABLE execution_attempts (
        id TEXT PRIMARY KEY,
        task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
        plan_id TEXT REFERENCES plans(id) ON DELETE SET NULL,
        number INTEGER NOT NULL CHECK (number > 0),
        status TEXT NOT NULL CHECK (status IN ('running','succeeded','failed','interrupted','abandoned')),
        lease_id TEXT,
        subject_fingerprint TEXT,
        started_at TEXT NOT NULL,
        finished_at TEXT,
        notes TEXT,
        metadata_json TEXT NOT NULL DEFAULT '{}',
        UNIQUE (task_id, number)
    )
    """,
    "CREATE INDEX idx_attempts_task ON execution_attempts(task_id, number)",
    """
    CREATE TABLE workspaces (
        id TEXT PRIMARY KEY,
        task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
        path TEXT NOT NULL,
        base_ref TEXT,
        base_sha TEXT NOT NULL,
        head_sha TEXT NOT NULL,
        dirty INTEGER NOT NULL DEFAULT 0 CHECK (dirty IN (0, 1)),
        untracked_fingerprint TEXT NOT NULL,
        environment_fingerprint TEXT NOT NULL,
        fingerprint TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX idx_workspaces_task ON workspaces(task_id, created_at)",
    """
    CREATE TABLE evidence (
        id TEXT PRIMARY KEY,
        task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
        plan_id TEXT REFERENCES plans(id) ON DELETE SET NULL,
        kind TEXT NOT NULL CHECK (kind IN ('observation','conclusion','unknown')),
        category TEXT CHECK (category IS NULL OR category IN ('dedup','policy','environment','reproduction','review','other')),
        statement TEXT NOT NULL CHECK (trim(statement) <> ''),
        source TEXT NOT NULL,
        snapshot TEXT,
        subject_fingerprint TEXT,
        observed_at TEXT NOT NULL,
        current INTEGER NOT NULL DEFAULT 1 CHECK (current IN (0, 1)),
        superseded_at TEXT,
        supersede_reason TEXT,
        metadata_json TEXT NOT NULL DEFAULT '{}'
    )
    """,
    "CREATE INDEX idx_evidence_task_current ON evidence(task_id, kind, current)",
    f"""
    CREATE TABLE checks (
        id TEXT PRIMARY KEY,
        task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
        plan_id TEXT REFERENCES plans(id) ON DELETE SET NULL,
        attempt_id TEXT REFERENCES execution_attempts(id) ON DELETE SET NULL,
        name TEXT NOT NULL CHECK (trim(name) <> ''),
        kind TEXT NOT NULL,
        expected TEXT NOT NULL DEFAULT 'pass' CHECK (expected IN ('pass','fail','record')),
        status TEXT NOT NULL CHECK (status IN ({CHECK_STATUSES})),
        command_json TEXT,
        exit_code INTEGER,
        log_artifact_id TEXT,
        environment_failure INTEGER NOT NULL DEFAULT 0 CHECK (environment_failure IN (0, 1)),
        status_reason TEXT,
        subject_fingerprint TEXT,
        started_at TEXT,
        finished_at TEXT,
        metadata_json TEXT NOT NULL DEFAULT '{{}}',
        created_at TEXT NOT NULL,
        CHECK (status NOT IN ('passed','failed') OR
               (command_json IS NOT NULL AND command_json <> '[]' AND exit_code IS NOT NULL AND log_artifact_id IS NOT NULL)),
        CHECK (status NOT IN ('blocked','stale','not_applicable') OR status_reason IS NOT NULL),
        CHECK (status <> 'passed' OR exit_code = 0),
        CHECK (status <> 'failed' OR exit_code <> 0)
    )
    """,
    "CREATE INDEX idx_checks_task_status ON checks(task_id, status, kind)",
    """
    CREATE TABLE reviews (
        id TEXT PRIMARY KEY,
        task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
        plan_id TEXT NOT NULL REFERENCES plans(id) ON DELETE CASCADE,
        reviewer TEXT NOT NULL,
        decision TEXT NOT NULL CHECK (decision IN ('approved','changes_requested')),
        summary TEXT,
        subject_fingerprint TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'current' CHECK (status IN ('current','stale')),
        created_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX idx_reviews_task ON reviews(task_id, status, created_at)",
)
