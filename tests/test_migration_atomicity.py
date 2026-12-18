"""A failing SQLite migration must roll back completely.

Before the fix, executescript() committed each statement in autocommit mode, so
a failure part-way through left early DDL applied while PRAGMA user_version was
not advanced; a retry then failed on "duplicate column". Each migration now runs
as one explicit transaction that includes the version bump.
"""

from __future__ import annotations

import sqlite3
import unittest

from database.schema import SCHEMA_VERSION, _apply_one_migration, apply_migrations


def _tables(conn):
    return {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}


class MigrationAtomicityTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row

    def tearDown(self):
        self.conn.close()

    def test_failed_migration_leaves_no_partial_ddl(self):
        self.conn.execute("PRAGMA user_version=5")
        bad = ("CREATE TABLE half_applied (x INTEGER);\n"
               "THIS IS NOT VALID SQL;\n")
        with self.assertRaises(sqlite3.Error):
            _apply_one_migration(self.conn, 6, bad)
        self.assertNotIn("half_applied", _tables(self.conn))
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0], 5)
        self.assertFalse(self.conn.in_transaction)

    def test_successful_migration_applies_script_and_version_together(self):
        self.conn.execute("PRAGMA user_version=5")
        good = "CREATE TABLE whole_applied (x INTEGER);\n"
        _apply_one_migration(self.conn, 6, good)
        self.assertIn("whole_applied", _tables(self.conn))
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0], 6)
        self.assertFalse(self.conn.in_transaction)

    def test_fresh_database_reaches_current_schema_version(self):
        version = apply_migrations(self.conn)
        self.assertEqual(version, SCHEMA_VERSION)
        self.assertIn("stations", _tables(self.conn))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
