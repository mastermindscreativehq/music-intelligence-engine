"""The test suite can never reach the production database.

Regression for the December 2026 audit follow-up. A plain test run loaded the
production ``MIE_PG_DSN`` from ``.env`` (``backend.app`` calls
``load_dotenv``), and the PostgreSQL parity tests created ``parity_*``
schemas in production. Live PostgreSQL tests now run ONLY against the
dedicated ``MIE_TEST_PG_DSN``, and the production variables are blanked for
the whole test process (``tests/_db_safety.py``).
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests import _db_safety
from tests._db_safety import PRODUCTION_DSN_VARS, pg_test_dsn

REPO = Path(__file__).resolve().parents[1]
PROD = "postgresql://prod-user:prod-secret@prod.example.invalid:5432/postgres"
DISPOSABLE = "postgresql://test:test@localhost:5432/mie_disposable"


class ProductionVariablesAreBlank(unittest.TestCase):
    def test_production_dsn_variables_are_blank_after_backend_import(self):
        import backend.app    # noqa: F401 - both call load_dotenv on import
        import backend.webapp  # noqa: F401
        for var in PRODUCTION_DSN_VARS:
            with self.subTest(var=var):
                self.assertFalse(os.environ.get(var))

    def test_dotenv_cannot_refill_a_blanked_variable(self):
        from dotenv import load_dotenv
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {}, clear=False):
            env_file = Path(tmp) / ".env"
            env_file.write_text(f"MIE_PG_DSN={PROD}\nDATABASE_URL={PROD}\n",
                                encoding="utf-8")
            os.environ["MIE_PG_DSN"] = PROD
            _db_safety.isolate_production_database()
            load_dotenv(env_file, override=False)
            for var in PRODUCTION_DSN_VARS:
                self.assertEqual(os.environ[var], "")

    def test_importing_the_tests_package_isolates_a_fresh_process(self):
        # A fresh interpreter with the production DSN in its environment:
        # importing ``tests`` (as unittest discovery and pytest do) and then
        # backend.app must leave both variables blank.
        env = dict(os.environ, MIE_PG_DSN=PROD, DATABASE_URL=PROD)
        env.pop("MIE_TEST_PG_DSN", None)
        code = ("import os, tests, backend.app; "
                "print(repr(os.environ.get('MIE_PG_DSN')), "
                "repr(os.environ.get('DATABASE_URL')))")
        out = subprocess.run([sys.executable, "-c", code], cwd=REPO, env=env,
                             capture_output=True, text=True, timeout=120)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.strip(), "'' ''")
        self.assertNotIn("prod-secret", out.stdout + out.stderr)


class TestDsnSelection(unittest.TestCase):
    def _env(self, **values):
        base = {var: "" for var in PRODUCTION_DSN_VARS}
        base[_db_safety.TEST_DSN_VAR] = ""
        base.update(values)
        return mock.patch.dict(os.environ, base)

    def test_skips_without_the_dedicated_variable(self):
        with self._env(MIE_PG_DSN=PROD, DATABASE_URL=PROD):
            self.assertIsNone(pg_test_dsn())

    def test_refuses_a_test_dsn_equal_to_the_production_environment(self):
        with self._env(MIE_TEST_PG_DSN=PROD, DATABASE_URL=PROD):
            self.assertIsNone(pg_test_dsn())

    def test_refuses_a_test_dsn_equal_to_the_dotenv_production_dsn(self):
        with tempfile.TemporaryDirectory() as tmp, \
                self._env(MIE_TEST_PG_DSN=PROD), \
                mock.patch.object(_db_safety, "_REPO_ROOT", Path(tmp)):
            (Path(tmp) / ".env").write_text(f"MIE_PG_DSN={PROD}\n",
                                            encoding="utf-8")
            self.assertIsNone(pg_test_dsn())

    def test_refuses_a_production_dsn_captured_before_blanking(self):
        with self._env(MIE_TEST_PG_DSN=PROD), \
                mock.patch.dict(_db_safety._captured, {"MIE_PG_DSN": PROD}):
            self.assertIsNone(pg_test_dsn())

    def test_returns_an_explicit_disposable_dsn(self):
        with tempfile.TemporaryDirectory() as tmp, \
                self._env(MIE_TEST_PG_DSN=DISPOSABLE, MIE_PG_DSN=PROD), \
                mock.patch.object(_db_safety, "_REPO_ROOT", Path(tmp)):
            self.assertEqual(pg_test_dsn(), DISPOSABLE)


class ParityTestsOnlyUseTheDedicatedDsn(unittest.TestCase):
    def _parity_case(self):
        from tests.test_phase6_database_api import TestPostgresParity
        name = unittest.TestLoader().getTestCaseNames(TestPostgresParity)[0]
        return TestPostgresParity(name)

    def test_parity_skips_and_never_connects_when_only_production_is_set(self):
        case = self._parity_case()
        with mock.patch.dict(os.environ, {"MIE_PG_DSN": PROD,
                                          "DATABASE_URL": PROD,
                                          "MIE_TEST_PG_DSN": ""}), \
                mock.patch("psycopg.connect",
                           side_effect=AssertionError("connected")) as connect:
            with self.assertRaises(unittest.SkipTest):
                case.setUp()
            connect.assert_not_called()

    def test_parity_connects_only_to_the_disposable_database(self):
        case = self._parity_case()
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(_db_safety, "_REPO_ROOT", Path(tmp)), \
                mock.patch.dict(os.environ, {"MIE_PG_DSN": PROD,
                                             "MIE_TEST_PG_DSN": DISPOSABLE}), \
                mock.patch("psycopg.connect") as connect:
            case.setUp()
            case.tearDown()
        self.assertTrue(connect.call_args_list)
        for call in connect.call_args_list:
            self.assertEqual(call.args[0], DISPOSABLE)

    def test_every_live_postgres_class_is_gated_on_the_dedicated_dsn(self):
        from tests.test_dj_affiliation_filters import \
            TestPostgresDjAffiliationFilters
        from tests.test_oauth_handoff_store import PostgresHandoffStoreTests
        from tests.test_phase6_database_api import TestPostgresParity
        if pg_test_dsn():
            self.skipTest("a disposable test database is configured")
        for cls in (TestPostgresParity, TestPostgresDjAffiliationFilters,
                    PostgresHandoffStoreTests):
            with self.subTest(cls=cls.__name__):
                self.assertTrue(getattr(cls, "__unittest_skip__", False))
                self.assertEqual(cls.__unittest_skip_why__,
                                 _db_safety.SKIP_REASON)


class NoTestReadsTheProductionDsn(unittest.TestCase):
    """Static guard: test code must never take a DSN from MIE_PG_DSN or
    DATABASE_URL in the environment (fixed strings passed as ``env=`` to
    config helpers are fine)."""

    ALLOWED = {
        # Restores a value it popped; never connects.
        ("test_station_requalify.py", 'os.environ["MIE_PG_DSN"] = previous'),
    }
    PATTERN = re.compile(
        r"""environ(?:\.get)?\s*[\[(]\s*["'](?:MIE_PG_DSN|DATABASE_URL)["']""")

    def test_no_test_module_reads_production_dsn_variables(self):
        offenders = []
        for path in sorted((REPO / "tests").glob("*.py")):
            if path.name in ("_db_safety.py", Path(__file__).name):
                continue
            for lineno, line in enumerate(
                    path.read_text(encoding="utf-8").splitlines(), 1):
                if self.PATTERN.search(line) and not any(
                        path.name == name and snippet in line
                        for name, snippet in self.ALLOWED):
                    offenders.append(f"{path.name}:{lineno}: {line.strip()}")
        self.assertEqual(offenders, [])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
