"""Storage selection: PostgreSQL preferred, SQLite only for intentional local use,
and never on a hosted deployment (no silent fallback)."""

from __future__ import annotations

import os
import tempfile
import unittest
from unittest import mock

from backend import storage_config as sc


class ResolveStorageTests(unittest.TestCase):
    def test_dsn_is_preferred_and_local_path_is_ignored(self):
        with mock.patch("database.pg_store.PostgresStorage") as pg, \
                mock.patch("database.service.PersistenceService") as sqlite:
            result = sc.resolve_storage(db_path="local.db",
                                        pg_dsn="postgresql://pg.example/db",
                                        env={})
        pg.assert_called_once_with(dsn="postgresql://pg.example/db")
        sqlite.assert_not_called()
        self.assertIs(result, pg.return_value)

    def test_hosted_without_dsn_fails_explicitly_even_with_a_path(self):
        env = {"RAILWAY_ENVIRONMENT_NAME": "production"}
        with mock.patch("database.service.PersistenceService") as sqlite:
            with self.assertRaises(sc.StorageConfigError) as ctx:
                sc.resolve_storage(db_path="local.db", pg_dsn=None, env=env)
        sqlite.assert_not_called()
        self.assertIn("never used on a hosted deployment", str(ctx.exception))

    def test_every_hosted_marker_forbids_sqlite(self):
        for marker in sc.HOSTED_MARKERS:
            with self.subTest(marker=marker), \
                    mock.patch("database.service.PersistenceService") as sqlite:
                with self.assertRaises(sc.StorageConfigError):
                    sc.resolve_storage(db_path="local.db", pg_dsn=None,
                                       env={marker: "x"})
                sqlite.assert_not_called()

    def test_mie_environment_production_forbids_sqlite(self):
        with mock.patch("database.service.PersistenceService") as sqlite:
            with self.assertRaises(sc.StorageConfigError):
                sc.resolve_storage(db_path="local.db", pg_dsn=None,
                                   env={"MIE_ENVIRONMENT": "production"})
        sqlite.assert_not_called()

    def test_local_sqlite_is_used_when_not_hosted(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = sc.resolve_storage(db_path=os.path.join(tmp, "a.db"),
                                         pg_dsn=None, env={})
            try:
                self.assertEqual(type(storage).__name__, "PersistenceService")
            finally:
                storage.close()

    def test_nothing_configured_fails_explicitly(self):
        with self.assertRaises(sc.StorageConfigError):
            sc.resolve_storage(db_path=None, pg_dsn=None, env={})

    def test_env_helpers_fall_back_to_database_url(self):
        self.assertEqual(sc.env_dsn(env={"DATABASE_URL": "postgresql://d"}),
                         "postgresql://d")
        self.assertEqual(sc.env_dsn(env={"MIE_PG_DSN": "postgresql://m",
                                         "DATABASE_URL": "postgresql://d"}),
                         "postgresql://m")
        self.assertIsNone(sc.env_dsn(env={}))


class EntrypointTests(unittest.TestCase):
    def test_uvicorn_entrypoint_fails_on_hosted_without_dsn(self):
        from backend import app as app_module
        env = {"RAILWAY_PROJECT_ID": "p", "MIE_DATABASE_PATH": "local.db"}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch("database.service.PersistenceService") as sqlite:
            with self.assertRaises(sc.StorageConfigError):
                app_module._resolve_uvicorn_storage()
        sqlite.assert_not_called()

    def test_uvicorn_entrypoint_prefers_database_url(self):
        from backend import app as app_module
        env = {"DATABASE_URL": "postgresql://railway.example/db",
               "MIE_DATABASE_PATH": "local.db",
               "RAILWAY_ENVIRONMENT_NAME": "production"}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch("database.pg_store.PostgresStorage") as pg:
            result = app_module._resolve_uvicorn_storage()
        pg.assert_called_once_with(dsn="postgresql://railway.example/db")
        self.assertIs(result, pg.return_value)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
