"""Schema migration 1, part A: repositories, candidates, and tasks."""

from __future__ import annotations

from .schema_constants import EXECUTION_STATUSES, STAGES

STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE repositories (
        id TEXT PRIMARY KEY,
        provider TEXT NOT NULL DEFAULT 'github',
        github_id TEXT,
        owner TEXT NOT NULL,
        name TEXT NOT NULL,
        default_branch TEXT,
        is_fork INTEGER NOT NULL DEFAULT 0 CHECK (is_fork IN (0, 1)),
        metadata_json TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        UNIQUE (provider, owner, name)
    )
    """,
    "CREATE UNIQUE INDEX idx_repositories_identity ON repositories(provider, github_id) WHERE github_id IS NOT NULL",
    """
    CREATE TABLE candidates (
        id TEXT PRIMARY KEY,
        repository_id TEXT NOT NULL REFERENCES repositories(id) ON DELETE CASCADE,
        source TEXT NOT NULL,
        source_ref TEXT,
        title TEXT NOT NULL,
        url TEXT,
        status TEXT NOT NULL CHECK (status IN ('new','assessing','ready','rejected','revisit','archived')),
        rejection_reason TEXT,
        revisit_after TEXT,
        metadata_json TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX idx_candidates_repo_status ON candidates(repository_id, status)",
    """
    CREATE TABLE candidate_assessments (
        id TEXT PRIMARY KEY,
        candidate_id TEXT NOT NULL REFERENCES candidates(id) ON DELETE CASCADE,
        verdict TEXT NOT NULL CHECK (verdict IN ('ready','reject','revisit','needs_investigation')),
        rationale TEXT NOT NULL,
        source TEXT,
        created_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX idx_candidate_assessments_candidate ON candidate_assessments(candidate_id, created_at)",
    f"""
    CREATE TABLE tasks (
        id TEXT PRIMARY KEY,
        repository_id TEXT NOT NULL REFERENCES repositories(id) ON DELETE CASCADE,
        candidate_id TEXT REFERENCES candidates(id) ON DELETE SET NULL,
        kind TEXT NOT NULL CHECK (kind IN ('bug','feature','docs','perf','chore')),
        title TEXT NOT NULL,
        stage TEXT NOT NULL CHECK (stage IN ({STAGES})),
        execution_status TEXT NOT NULL CHECK (execution_status IN ({EXECUTION_STATUSES})),
        outcome TEXT CHECK (outcome IS NULL OR outcome IN ('merged','closed_unmerged','duplicate','unsuitable','withdrawn')),
        blocked_reason TEXT,
        waiting_reason TEXT,
        wake_at TEXT,
        next_action TEXT,
        priority INTEGER NOT NULL DEFAULT 100,
        attempts_used INTEGER NOT NULL DEFAULT 0,
        max_attempts INTEGER NOT NULL DEFAULT 3 CHECK (max_attempts > 0),
        budget_cents INTEGER CHECK (budget_cents IS NULL OR budget_cents >= 0),
        spent_cents INTEGER NOT NULL DEFAULT 0 CHECK (spent_cents >= 0),
        metadata_json TEXT NOT NULL DEFAULT '{{}}',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        CHECK (
            (stage = 'archived' AND outcome IS NOT NULL AND execution_status IN ('completed','cancelled'))
            OR
            (stage <> 'archived' AND outcome IS NULL AND execution_status NOT IN ('completed','cancelled')
                AND (next_action IS NOT NULL OR blocked_reason IS NOT NULL OR waiting_reason IS NOT NULL))
        ),
        CHECK (execution_status <> 'blocked' OR blocked_reason IS NOT NULL),
        CHECK (execution_status <> 'waiting' OR waiting_reason IS NOT NULL)
    )
    """,
    "CREATE INDEX idx_tasks_repo_stage ON tasks(repository_id, stage, execution_status)",
    "CREATE INDEX idx_tasks_queue ON tasks(execution_status, priority, created_at)",
)
