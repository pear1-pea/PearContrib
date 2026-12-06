"""Content-addressed artifact storage with integrity checks."""

from __future__ import annotations

import os
from pathlib import Path, PurePosixPath
from typing import Any

from .db import Store
from .errors import ArtifactCorruptionError, ArtifactPathError, NotFoundError
from .fsutil import atomic_write_bytes, fsync_directory
from .ids import canonical_json, sha256_bytes


class ArtifactStore:
    """Store bytes by SHA-256; SQLite holds only metadata."""

    def __init__(self, store: Store, root: str | Path) -> None:
        self.store = store
        self.root = Path(root).expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.root, 0o700)
        except OSError:
            pass

    # -- path safety --------------------------------------------------------
    def resolve_relative(self, relative: str) -> Path:
        """Resolve a relative artifact path, refusing escapes and symlink exits."""
        if not relative or "\x00" in relative:
            raise ArtifactPathError("artifact path is empty or invalid")
        pure = PurePosixPath(relative)
        if pure.is_absolute() or any(part == ".." for part in pure.parts):
            raise ArtifactPathError(f"artifact path escapes the state root: {relative!r}")
        try:
            target = (self.root / Path(*pure.parts)).resolve()
        except OSError as exc:
            raise ArtifactPathError(f"cannot resolve artifact path: {relative!r}") from exc
        if not target.is_relative_to(self.root):
            raise ArtifactPathError(f"artifact path escapes the state root: {relative!r}")
        return target

    def _path_for_row(self, row) -> Path:
        return self.resolve_relative(str(row["relative_path"]))

    # -- writes -------------------------------------------------------------
    def put_bytes(
        self,
        data: bytes,
        *,
        media_type: str | None = None,
        original_name: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> str:
        digest = sha256_bytes(data)
        artifact_id = f"art_{digest}"
        relative = f"sha256/{digest[:2]}/{digest[2:]}"
        existing = self.store.one(
            "SELECT * FROM artifacts WHERE id = ? OR sha256 = ?", (artifact_id, digest)
        )
        if existing is not None:
            self.verify(artifact_id)
            return str(existing["id"])
        target = self.resolve_relative(relative)
        # Write bytes before publishing metadata. An unused file is harmless;
        # metadata without bytes is not.
        if target.exists():
            self._verify_file(target, digest, len(data))
        else:
            atomic_write_bytes(target, data)
            fsync_directory(target.parent)
        with self.store.tx(immediate=True):
            racing = self.store.one(
                "SELECT * FROM artifacts WHERE id = ? OR sha256 = ?",
                (artifact_id, digest),
            )
            if racing is not None:
                return str(racing["id"])
            self.store.execute(
                """
                INSERT INTO artifacts(id, sha256, relative_path, byte_size,
                                      media_type, original_name, created_at, metadata_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    artifact_id,
                    digest,
                    relative,
                    len(data),
                    media_type,
                    original_name,
                    self.store.now_text(),
                    canonical_json(metadata or {}),
                ),
            )
        return artifact_id

    def put_file(
        self,
        source: str | Path,
        *,
        media_type: str | None = None,
        original_name: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> str:
        source_path = Path(source)
        return self.put_bytes(
            source_path.read_bytes(),
            media_type=media_type,
            original_name=original_name or source_path.name,
            metadata=metadata,
        )

    # -- reads --------------------------------------------------------------
    def get(self, artifact_id: str):
        row = self.store.one("SELECT * FROM artifacts WHERE id = ?", (artifact_id,))
        if row is None:
            raise NotFoundError(f"artifact not found: {artifact_id}")
        return row

    def read_bytes(self, artifact_id: str) -> bytes:
        row = self.get(artifact_id)
        target = self._path_for_row(row)
        if not target.is_file():
            raise ArtifactCorruptionError(f"artifact bytes missing: {artifact_id}")
        data = target.read_bytes()
        self._verify_payload(artifact_id, row, data)
        return data

    def verify(self, artifact_id: str) -> bool:
        row = self.get(artifact_id)
        target = self._path_for_row(row)
        if not target.is_file():
            raise ArtifactCorruptionError(f"artifact bytes missing: {artifact_id}")
        data = target.read_bytes()
        self._verify_payload(artifact_id, row, data)
        return True

    def _verify_file(self, target: Path, digest: str, size: int) -> None:
        if not target.is_file():
            raise ArtifactCorruptionError(f"artifact bytes missing: {target}")
        data = target.read_bytes()
        if len(data) != size or sha256_bytes(data) != digest:
            raise ArtifactCorruptionError(f"artifact bytes do not match hash: {target}")

    def _verify_payload(self, artifact_id: str, row, data: bytes) -> None:
        digest = sha256_bytes(data)
        if digest != row["sha256"] or len(data) != row["byte_size"]:
            raise ArtifactCorruptionError(
                f"artifact {artifact_id} does not match its recorded hash or size"
            )

    def verify_all(self) -> dict[str, Any]:
        rows = self.store.all("SELECT * FROM artifacts ORDER BY id")
        missing: list[str] = []
        corrupt: list[str] = []
        path_errors: list[str] = []
        for row in rows:
            try:
                target = self._path_for_row(row)
            except ArtifactPathError:
                path_errors.append(str(row["id"]))
                continue
            if not target.is_file():
                missing.append(str(row["id"]))
                continue
            data = target.read_bytes()
            if sha256_bytes(data) != row["sha256"] or len(data) != row["byte_size"]:
                corrupt.append(str(row["id"]))
        return {
            "checked": len(rows),
            "missing": missing,
            "corrupt": corrupt,
            "path_errors": path_errors,
            "ok": not missing and not corrupt and not path_errors,
        }
