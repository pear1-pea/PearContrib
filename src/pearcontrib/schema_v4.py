"""Schema migration 4: content-complete workspace checkpoints.

Version 1 checkpoints only stored a dirty boolean plus untracked content. They
cannot certify tracked or staged modifications, so the upgrade marks prior
check evidence and reviews stale. New rows explicitly carry tracked/index
hashes, a completeness flag, and a checkpoint version.
"""

from __future__ import annotations

STATEMENTS: tuple[str, ...] = (
    "ALTER TABLE workspaces ADD COLUMN tracked_diff_hash TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE workspaces ADD COLUMN index_diff_hash TEXT NOT NULL DEFAULT ''",
    """
    ALTER TABLE workspaces
      ADD COLUMN content_complete INTEGER NOT NULL DEFAULT 0
      CHECK (content_complete IN (0, 1))
    """,
    """
    ALTER TABLE workspaces
      ADD COLUMN checkpoint_version INTEGER NOT NULL DEFAULT 1
      CHECK (checkpoint_version > 0)
    """,
    """
    UPDATE checks
       SET status = 'stale',
           status_reason = 'workspace checkpoint predates content-complete fingerprint'
     WHERE status IN ('passed', 'failed', 'running')
    """,
    """
    UPDATE evidence
       SET current = 0,
           supersede_reason = 'workspace checkpoint predates content-complete fingerprint'
     WHERE current = 1 AND subject_fingerprint IS NOT NULL
    """,
    "UPDATE reviews SET status = 'stale' WHERE status = 'current'",
)
