"""Consistent local backups, verification, and restore."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from . import schema
from .artifacts import ArtifactStore
from .config import StatePaths, assert_outside_source_tree
from .db import Store
from .errors import BackupError
from .fsutil import atomic_write_bytes, atomic_write_text, fsync_directory
from .ids import canonical_json, file_stamp, new_id, sha256_bytes


@dataclass(frozen=True)
class BackupResult:
    path: Path
    manifest: dict[str, Any]


def _readonly_uri(database: Path) -> str:
    return f"{database.resolve().as_uri()}?mode=ro"


def _database_integrity(database: Path) -> list[str]:
    connection = sqlite3.connect(_readonly_uri(database), uri=True)
    try:
        rows = connection.execute("PRAGMA integrity_check").fetchall()
        return [str(row[0]) for row in rows]
    finally:
        connection.close()


def _backup_database_rows(database: Path, sql: str) -> list:
    connection = sqlite3.connect(_readonly_uri(database), uri=True)
    connection.row_factory = sqlite3.Row
    try:
        return list(connection.execute(sql).fetchall())
    finally:
        connection.close()


def _safe_join(root: Path, relative: str) -> Path:
    pure = PurePosixPath(relative)
    if pure.is_absolute() or any(part == ".." for part in pure.parts):
        raise BackupError(f"unsafe relative path in backup: {relative!r}")
    target = (root / Path(*pure.parts)).resolve()
    if not target.is_relative_to(root.resolve()):
        raise BackupError(f"path escapes backup root: {relative!r}")
    return target


class BackupVerifier:
    """Verify backup bytes and metadata without opening the live database."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def verify(self) -> dict[str, Any]:
        problems: list[str] = []
        try:
            manifest = json.loads(
                (self.root / "manifest.json").read_text(encoding="utf-8")
            )
        except (OSError, json.JSONDecodeError) as exc:
            return {"ok": False, "problems": [f"invalid manifest: {exc}"]}
        database = self.root / "state.db"
        if not database.is_file():
            return {"ok": False, "problems": ["state.db is missing"]}
        integrity = _database_integrity(database)
        if integrity != ["ok"]:
            problems.extend(f"integrity: {item}" for item in integrity)
        if sha256_bytes(database.read_bytes()) != manifest.get("database_sha256"):
            problems.append("database hash does not match manifest")
        try:
            schema_row = _backup_database_rows(
                database, "SELECT value FROM meta WHERE key = 'schema_version'"
            )[0]["value"]
            schema_version = int(schema_row)
            if schema_version != int(manifest.get("schema_version", -1)):
                problems.append("schema version does not match manifest")
            if schema_version > schema.SCHEMA_VERSION:
                problems.append("backup schema is newer than this code supports")
            rows = _backup_database_rows(database, "SELECT * FROM artifacts ORDER BY id")
            if len(rows) != int(manifest.get("artifact_count", -1)):
                problems.append("artifact count does not match manifest")
            event_count = int(
                _backup_database_rows(
                    database, "SELECT COUNT(*) AS n FROM events"
                )[0]["n"]
            )
            if event_count != int(manifest.get("event_count", -1)):
                problems.append("event count does not match manifest")
            for row in rows:
                target = _safe_join(self.root / "artifacts", str(row["relative_path"]))
                if not target.is_file():
                    problems.append(f"artifact bytes missing: {row['id']}")
                elif sha256_bytes(target.read_bytes()) != row["sha256"]:
                    problems.append(f"artifact hash mismatch: {row['id']}")
        except (IndexError, ValueError, sqlite3.Error) as exc:
            problems.append(f"cannot verify backup database: {exc}")
        return {"ok": not problems, "problems": problems, "manifest": manifest}


class BackupManager:
    def __init__(self, store: Store, artifacts: ArtifactStore, backups_dir: Path) -> None:
        self.store = store
        self.artifacts = artifacts
        self.backups_dir = Path(backups_dir).resolve()

    def create(self) -> BackupResult:
        self.backups_dir.mkdir(parents=True, exist_ok=True)
        stamp = file_stamp(self.store.now())
        final = self.backups_dir / f"backup-{stamp}-{new_id('b')}"
        partial = self.backups_dir / f".partial-{final.name}"
        if partial.exists():
            shutil.rmtree(partial)
        partial.mkdir(parents=True)
        try:
            backup_db = partial / "state.db"
            target = sqlite3.connect(str(backup_db))
            try:
                self.store.conn.backup(target)
                target.commit()
            finally:
                target.close()
            os.chmod(backup_db, 0o600)
            integrity = _database_integrity(backup_db)
            if integrity != ["ok"]:
                raise BackupError(f"backup database failed integrity_check: {integrity}")
            artifact_rows = _backup_database_rows(
                backup_db, "SELECT * FROM artifacts ORDER BY id"
            )
            for row in artifact_rows:
                data = self.artifacts.read_bytes(str(row["id"]))
                destination = _safe_join(partial / "artifacts", str(row["relative_path"]))
                atomic_write_bytes(destination, data)
            event_count = int(
                _backup_database_rows(backup_db, "SELECT COUNT(*) AS n FROM events")[0]["n"]
            )
            manifest = {
                "format_version": 1,
                "schema_version": int(
                    _backup_database_rows(
                        backup_db,
                        "SELECT value FROM meta WHERE key = 'schema_version'",
                    )[0]["value"]
                ),
                "created_at": self.store.now_text(),
                "database_sha256": sha256_bytes(backup_db.read_bytes()),
                "event_count": event_count,
                "artifact_count": len(artifact_rows),
                "artifacts": {
                    str(row["id"]): str(row["sha256"]) for row in artifact_rows
                },
            }
            atomic_write_text(partial / "manifest.json", canonical_json(manifest) + "\n")
            fsync_directory(partial)
            os.replace(partial, final)
            fsync_directory(final.parent)
            return BackupResult(final, manifest)
        except BaseException:
            shutil.rmtree(partial, ignore_errors=True)
            raise

    def verify(self, backup_path: str | Path) -> dict[str, Any]:
        return BackupVerifier(Path(backup_path).resolve()).verify()


def restore_backup(backup_path: str | Path, target_root: str | Path) -> StatePaths:
    """Restore a verified backup into an empty target state root."""
    source = Path(backup_path).resolve()
    target_root = Path(target_root).resolve()
    assert_outside_source_tree(target_root)
    if not (source / "manifest.json").is_file() or not (source / "state.db").is_file():
        raise BackupError(f"not a PearContrib backup: {source}")
    report = BackupVerifier(source).verify()
    if not report["ok"]:
        raise BackupError(f"backup verification failed: {report['problems']}")
    if target_root.exists() and any(target_root.iterdir()):
        raise BackupError(f"restore target is not empty: {target_root}")
    target_root.parent.mkdir(parents=True, exist_ok=True)
    stage = target_root.parent / f".restore-{new_id('stage')}"
    stage.mkdir(parents=True)
    try:
        atomic_write_bytes(stage / "state.db", (source / "state.db").read_bytes())
        artifact_root = stage / "artifacts"
        artifact_root.mkdir(parents=True)
        for row in _backup_database_rows(
            source / "state.db", "SELECT * FROM artifacts ORDER BY id"
        ):
            source_file = _safe_join(source / "artifacts", str(row["relative_path"]))
            destination = _safe_join(artifact_root, str(row["relative_path"]))
            atomic_write_bytes(destination, source_file.read_bytes())
        atomic_write_bytes(
            stage / "manifest.json", (source / "manifest.json").read_bytes()
        )
        (stage / "backups").mkdir()
        if target_root.exists():
            target_root.rmdir()
        os.replace(stage, target_root)
        fsync_directory(target_root.parent)
    except BaseException:
        shutil.rmtree(stage, ignore_errors=True)
        raise
    return StatePaths.for_root(target_root).create()
