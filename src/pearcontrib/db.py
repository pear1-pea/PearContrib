"""SQLite storage with explicit versioning, transactions, and migration safety."""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Sequence

from . import schema
from .config import StatePaths
from .errors import MigrationError, SchemaVersionError
from .fsutil import fsync_directory
from .ids import Clock, file_stamp, format_time, new_id, normalize_time, utcnow


class Store:
    """A single SQLite connection with nested transaction support."""

    def __init__(
        self,
        database_path: str | Path,
        *,
        clock: Clock | None = None,
        backups_dir: str | Path | None = None,
        create: bool = True,
    ) -> None:
        self.path = Path(database_path).expanduser().resolve()
        self.clock = clock or utcnow
        self.backups_dir = (
            Path(backups_dir).expanduser().resolve()
            if backups_dir is not None
            else self.path.parent / "backups"
        )
        self.migration_backup: Path | None = None
        self._depth = 0
        self._closed = False
        if create:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        elif not self.path.exists():
            raise FileNotFoundError(self.path)
        self.conn = sqlite3.connect(
            str(self.path),
            isolation_level=None,
            timeout=30.0,
            check_same_thread=False,
        )
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.execute("PRAGMA busy_timeout = 30000")
        self.conn.execute("PRAGMA journal_mode = WAL")
        self.conn.execute("PRAGMA synchronous = NORMAL")
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass
        try:
            self._migrate()
        except BaseException:
            self.conn.close()
            self._closed = True
            raise

    @classmethod
    def for_paths(cls, paths: StatePaths, *, clock: Clock | None = None) -> "Store":
        return cls(paths.database, clock=clock, backups_dir=paths.backups)

    # -- time ---------------------------------------------------------------
    def now(self):
        return normalize_time(self.clock())

    def now_text(self) -> str:
        return format_time(self.now())

    # -- transactions -------------------------------------------------------
    @contextmanager
    def tx(self, immediate: bool = False) -> Iterator["Store"]:
        """Run statements atomically; nested calls use savepoints."""
        if self._closed:
            raise RuntimeError("store is closed")
        if self._depth:
            name = f"pc_sp_{self._depth}"
            self.conn.execute(f"SAVEPOINT {name}")
            self._depth += 1
            try:
                yield self
            except BaseException:
                self.conn.execute(f"ROLLBACK TO {name}")
                self.conn.execute(f"RELEASE {name}")
                raise
            else:
                self.conn.execute(f"RELEASE {name}")
            finally:
                self._depth -= 1
            return
        self.conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
        self._depth = 1
        try:
            yield self
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        else:
            self.conn.execute("COMMIT")
        finally:
            self._depth = 0

    # -- query helpers ------------------------------------------------------
    def execute(self, sql: str, parameters: Sequence[Any] = ()) -> sqlite3.Cursor:
        return self.conn.execute(sql, tuple(parameters))

    def one(self, sql: str, parameters: Sequence[Any] = ()) -> sqlite3.Row | None:
        return self.conn.execute(sql, tuple(parameters)).fetchone()

    def all(self, sql: str, parameters: Sequence[Any] = ()) -> list[sqlite3.Row]:
        return list(self.conn.execute(sql, tuple(parameters)).fetchall())

    def scalar(self, sql: str, parameters: Sequence[Any] = ()):
        row = self.one(sql, parameters)
        return None if row is None else row[0]

    def close(self) -> None:
        if not self._closed:
            self.conn.close()
            self._closed = True

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    # -- migrations ---------------------------------------------------------
    def _schema_version(self) -> int:
        exists = self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'meta'"
        ).fetchone()
        if not exists:
            return 0
        row = self.conn.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'"
        ).fetchone()
        if row is None:
            raise MigrationError("meta table exists without schema_version")
        try:
            return int(row[0])
        except (TypeError, ValueError) as exc:
            raise MigrationError(f"invalid schema_version value: {row[0]!r}") from exc

    def _apply_migrations(self, current: int, target: int) -> None:
        for version in range(current + 1, target + 1):
            statements = schema.MIGRATIONS.get(version)
            if statements is None:
                raise MigrationError(f"missing migration for version {version}")
            for statement in statements:
                self.conn.execute(statement)
        self.conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_version', ?)",
            (str(target),),
        )
        self.conn.execute(f"PRAGMA user_version = {target}")

    def _backup_before_migration(self, version: int) -> Path:
        self.backups_dir.mkdir(parents=True, exist_ok=True)
        stamp = file_stamp(self.now())
        destination = self.backups_dir / (
            f"pre-migration-v{version}-{stamp}-{new_id('bak')}.db"
        )
        temporary = destination.with_suffix(".tmp")
        target = sqlite3.connect(str(temporary))
        try:
            self.conn.backup(target)
            target.commit()
        finally:
            target.close()
        os.chmod(temporary, 0o600)
        os.replace(temporary, destination)
        fsync_directory(destination.parent)
        self.migration_backup = destination
        return destination

    def _migrate(self) -> None:
        version = self._schema_version()
        if version > schema.SCHEMA_VERSION:
            raise SchemaVersionError(
                f"database schema version {version} is newer than supported "
                f"version {schema.SCHEMA_VERSION}"
            )
        if version == schema.SCHEMA_VERSION:
            return
        if version > 0:
            self._backup_before_migration(version)
        with self.tx(immediate=True):
            latest = self._schema_version()
            if latest > schema.SCHEMA_VERSION:
                raise SchemaVersionError(
                    f"database schema version {latest} is newer than supported "
                    f"version {schema.SCHEMA_VERSION}"
                )
            if latest < schema.SCHEMA_VERSION:
                self._apply_migrations(latest, schema.SCHEMA_VERSION)
