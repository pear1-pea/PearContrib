"""Facade wiring storage, artifacts, authorization, backup, and recovery."""

from __future__ import annotations

from pathlib import Path

from .artifacts import ArtifactStore
from .authorization import Authorizer
from .backup import BackupManager, BackupResult
from .config import StatePaths, paths_for
from .db import Store
from .doctor import run_doctor
from .ids import Clock, utcnow
from .recovery import RecoveryReport, recover


class Core:
    """Phase-1 durable core. Feature modules remain importable independently."""

    def __init__(
        self,
        paths: StatePaths,
        store: Store,
        artifacts: ArtifactStore,
        *,
        clock: Clock,
    ) -> None:
        self.paths = paths
        self.store = store
        self.artifacts = artifacts
        self.authorizer = Authorizer(store)
        self.backup = BackupManager(store, artifacts, paths.backups)
        self.clock = clock
        self.recovery_report: RecoveryReport | None = None

    @classmethod
    def open(
        cls,
        root: str | Path | None = None,
        *,
        clock: Clock | None = None,
        recover_on_open: bool = True,
    ) -> "Core":
        paths = paths_for(root)
        actual_clock = clock or utcnow
        store = Store.for_paths(paths, clock=actual_clock)
        artifacts = ArtifactStore(store, paths.artifacts)
        core = cls(paths, store, artifacts, clock=actual_clock)
        if recover_on_open:
            try:
                core.recovery_report = recover(store)
            except BaseException:
                core.close()
                raise
        return core

    @property
    def state_root(self) -> Path:
        return self.paths.root

    def recover(self) -> RecoveryReport:
        self.recovery_report = recover(self.store)
        return self.recovery_report

    def doctor(self) -> dict:
        return run_doctor(self.store, self.artifacts)

    def backup_now(self) -> BackupResult:
        return self.backup.create()

    def close(self) -> None:
        self.store.close()

    def __enter__(self) -> "Core":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()
