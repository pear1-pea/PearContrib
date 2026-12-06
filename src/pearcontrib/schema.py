"""Explicit SQLite schema migrations.

Version 1 is the durable domain core. Version 2 adds the content-addressed
artifact catalog; artifact bytes live outside SQLite under the state root.
Each migration is applied inside a transaction after a pre-migration backup.
"""

from __future__ import annotations

from . import (
    schema_v1_control,
    schema_v1_core,
    schema_v1_workflow,
    schema_v2,
    schema_v3,
    schema_v4,
    schema_v5,
    schema_v6,
)

SCHEMA_VERSION = 6

MIGRATIONS: dict[int, tuple[str, ...]] = {
    1: (
        schema_v1_core.STATEMENTS
        + schema_v1_workflow.STATEMENTS
        + schema_v1_control.STATEMENTS
    ),
    2: schema_v2.STATEMENTS,
    3: schema_v3.STATEMENTS,
    4: schema_v4.STATEMENTS,
    5: schema_v5.STATEMENTS,
    6: schema_v6.STATEMENTS,
}


def latest_version() -> int:
    return max(MIGRATIONS)
