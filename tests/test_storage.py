from __future__ import annotations

import sqlite3
import stat
import tempfile
import unittest
from pathlib import Path

from pearcontrib import schema
from pearcontrib.config import (
    assert_outside_source_tree,
    resolve_state_root,
)
from pearcontrib.db import Store
from pearcontrib.errors import ConfigError, SchemaVersionError
from pearcontrib.events import list_events, record_event
from pearcontrib.service import Core
from support import FakeClock, make_repository


def create_version_one_database(path: Path) -> None:
    connection = sqlite3.connect(str(path))
    try:
        for statement in schema.MIGRATIONS[1]:
            connection.execute(statement)
        connection.execute(
            "INSERT INTO meta(key, value) VALUES ('schema_version', '1')"
        )
        connection.execute(
            """
            INSERT INTO repositories(id, provider, github_id, owner, name,
                                     default_branch, is_fork, metadata_json,
                                     created_at, updated_at)
            VALUES ('repo_old', 'github', '77', 'legacy', 'project', 'main', 0, '{}',
                    '2026-01-01T00:00:00.000000+00:00',
                    '2026-01-01T00:00:00.000000+00:00')
            """
        )
        connection.execute(
            """
            INSERT INTO events(entity_type, entity_id, event_type, payload_json, actor, created_at)
            VALUES ('repository', 'repo_old', 'repository.created', '{}', 'test',
                    '2026-01-01T00:00:00.000000+00:00')
            """
        )
        connection.commit()
    finally:
        connection.close()


def create_version_five_pairing_database(path: Path) -> None:
    create_version_one_database(path)
    connection = sqlite3.connect(str(path))
    try:
        for version in range(2, 6):
            for statement in schema.MIGRATIONS[version]:
                connection.execute(statement)
        connection.execute(
            "UPDATE meta SET value = '5' WHERE key = 'schema_version'"
        )
        connection.execute("PRAGMA user_version = 5")
        connection.execute(
            """
            INSERT INTO tasks(id, repository_id, kind, title, stage,
                              execution_status, next_action, created_at, updated_at)
            VALUES ('task_old', 'repo_old', 'bug', 'Old bug', 'verifying',
                    'idle', 'verify', '2026-01-01T00:00:00.000000+00:00',
                    '2026-01-01T00:00:00.000000+00:00')
            """
        )
        connection.execute(
            """
            INSERT INTO plans(id, task_id, version, status, scope, created_at,
                              accepted_at, accepted_by)
            VALUES ('plan_old', 'task_old', 1, 'accepted', 'bounded',
                    '2026-01-01T00:00:00.000000+00:00',
                    '2026-01-01T00:00:00.000000+00:00', 'maintainer')
            """
        )
        for check_id, kind, status, expected, exit_code in (
            ("baseline_old", "baseline", "failed", "fail", 1),
            ("result_old", "fixed", "passed", "pass", 0),
            ("result_two", "fixed", "passed", "pass", 0),
        ):
            connection.execute(
                """
                INSERT INTO checks(id, task_id, plan_id, name, kind, expected,
                                   status, command_json, exit_code,
                                   log_artifact_id, subject_fingerprint,
                                   created_at)
                VALUES (?, 'task_old', 'plan_old', ?, ?, ?, ?, '["python3", "test"]',
                        ?, ?, 'fp', '2026-01-01T00:00:00.000000+00:00')
                """,
                (check_id, check_id, kind, expected, status, exit_code,
                 f"log-{check_id}"),
            )
        connection.execute(
            """
            INSERT INTO check_pairings(id, task_id, plan_id, baseline_check_id,
                                       result_check_id, pairing_kind,
                                       baseline_fingerprint, result_fingerprint,
                                       command_fingerprint, environment_fingerprint,
                                       created_by, created_at, metadata_json)
            VALUES ('pair_old', 'task_old', 'plan_old', 'baseline_old',
                    'result_old', 'bug', 'fp', 'fp', 'cmd', '{}',
                    'test', '2026-01-01T00:00:00.000000+00:00', '{}')
            """
        )
        connection.commit()
    finally:
        connection.close()


class StateRootTests(unittest.TestCase):
    def test_resolution_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            explicit = base / "explicit"
            env_home = base / "env-home"
            xdg = base / "xdg"
            self.assertEqual(
                resolve_state_root(explicit, env={"PEARCONTRIB_HOME": str(env_home)}),
                explicit.resolve(),
            )
            self.assertEqual(
                resolve_state_root(
                    None,
                    env={"PEARCONTRIB_HOME": str(env_home), "XDG_DATA_HOME": str(xdg)},
                ),
                env_home.resolve(),
            )
            self.assertEqual(
                resolve_state_root(None, env={"XDG_DATA_HOME": str(xdg)}),
                (xdg / "pearcontrib").resolve(),
            )

    def test_source_tree_is_rejected(self) -> None:
        repository_root = Path(__file__).resolve().parents[1]
        with self.assertRaises(ConfigError):
            assert_outside_source_tree(repository_root / "state")

    def test_fresh_store_layout_and_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "state"
            core = Core.open(root, clock=FakeClock(), recover_on_open=False)
            try:
                self.assertTrue(core.paths.database.is_file())
                self.assertTrue(core.paths.artifacts.is_dir())
                self.assertTrue(core.paths.backups.is_dir())
                self.assertEqual(
                    int(core.store.scalar("PRAGMA user_version")), schema.SCHEMA_VERSION
                )
                mode = stat.S_IMODE(core.paths.database.stat().st_mode)
                self.assertEqual(mode, 0o600)
                self.assertIsNotNone(
                    core.store.one("SELECT * FROM resources WHERE name = 'heavy-worker'")
                )
            finally:
                core.close()

    def test_foreign_keys_are_enforced(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            core = Core.open(Path(temporary) / "state", clock=FakeClock())
            try:
                with self.assertRaises(sqlite3.IntegrityError):
                    core.store.execute(
                        """
                        INSERT INTO candidates(id, repository_id, source, title, status,
                                               metadata_json, created_at, updated_at)
                        VALUES ('cand_bad', 'repo_missing', 'issue', 'bad', 'new', '{}', 'x', 'x')
                        """
                    )
            finally:
                core.close()


class MigrationTests(unittest.TestCase):
    def test_refuses_newer_schema(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "state.db"
            store = Store(path)
            store.execute("UPDATE meta SET value = '999' WHERE key = 'schema_version'")
            store.close()
            with self.assertRaises(SchemaVersionError):
                Store(path)

    def test_migration_backs_up_and_preserves_version_one_data(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "state"
            root.mkdir()
            database = root / "state.db"
            create_version_one_database(database)
            store = Store(database, backups_dir=root / "backups")
            try:
                self.assertEqual(
                    int(store.scalar("SELECT value FROM meta WHERE key='schema_version'")),
                    schema.SCHEMA_VERSION,
                )
                self.assertIsNotNone(store.one("SELECT * FROM repositories WHERE id='repo_old'"))
                self.assertEqual(len(list_events(store)), 1)
                self.assertIsNotNone(store.one("SELECT * FROM resources WHERE name='heavy-worker'"))
                self.assertIsNotNone(store.one("SELECT name FROM sqlite_master WHERE name='artifacts'"))
                self.assertIsNotNone(store.migration_backup)
                self.assertTrue(store.migration_backup.is_file())
                backup = sqlite3.connect(str(store.migration_backup))
                try:
                    self.assertEqual(
                        backup.execute(
                            "SELECT value FROM meta WHERE key='schema_version'"
                        ).fetchone()[0],
                        "1",
                    )
                    self.assertEqual(
                        backup.execute(
                            "SELECT COUNT(*) FROM repositories WHERE id='repo_old'"
                        ).fetchone()[0],
                        1,
                    )
                finally:
                    backup.close()
            finally:
                store.close()

    def test_pairing_migration_preserves_history_and_allows_baseline_reuse(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "state"
            root.mkdir()
            database = root / "state.db"
            create_version_five_pairing_database(database)
            store = Store(database, backups_dir=root / "backups")
            try:
                self.assertEqual(
                    int(store.scalar("SELECT value FROM meta WHERE key='schema_version'")),
                    6,
                )
                self.assertIsNotNone(
                    store.one("SELECT * FROM check_pairings WHERE id='pair_old'")
                )
                store.execute(
                    """
                    INSERT INTO check_pairings(
                        id, task_id, plan_id, baseline_check_id, result_check_id,
                        pairing_kind, baseline_fingerprint, result_fingerprint,
                        command_fingerprint, environment_fingerprint, created_by,
                        created_at, metadata_json)
                    VALUES ('pair_new', 'task_old', 'plan_old', 'baseline_old',
                            'result_two', 'bug', 'fp', 'fp', 'cmd', '{}',
                            'test', '2026-01-02T00:00:00.000000+00:00', '{}')
                    """
                )
                self.assertEqual(
                    int(
                        store.scalar(
                            "SELECT COUNT(*) FROM check_pairings "
                            "WHERE baseline_check_id='baseline_old'"
                        )
                    ),
                    2,
                )
                with self.assertRaises(sqlite3.IntegrityError):
                    store.execute(
                        "UPDATE check_pairings SET created_by='tampered' "
                        "WHERE id='pair_old'"
                    )
                self.assertIsNotNone(store.migration_backup)
                backup = sqlite3.connect(str(store.migration_backup))
                try:
                    self.assertEqual(
                        backup.execute(
                            "SELECT value FROM meta WHERE key='schema_version'"
                        ).fetchone()[0],
                        "5",
                    )
                    self.assertEqual(
                        backup.execute(
                            "SELECT COUNT(*) FROM check_pairings"
                        ).fetchone()[0],
                        1,
                    )
                finally:
                    backup.close()
            finally:
                store.close()

    def test_events_are_append_only(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            core = Core.open(Path(temporary) / "state", clock=FakeClock())
            try:
                repository_id = make_repository(core)
                record_event(
                    core.store,
                    "repository",
                    repository_id,
                    "repository.touched",
                )
                with self.assertRaises(sqlite3.IntegrityError):
                    core.store.execute("UPDATE events SET actor = 'tampered'")
                with self.assertRaises(sqlite3.IntegrityError):
                    core.store.execute("DELETE FROM events")
                self.assertGreaterEqual(len(list_events(core.store)), 2)
            finally:
                core.close()


if __name__ == "__main__":
    unittest.main()
