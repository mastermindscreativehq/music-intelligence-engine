"""DJ affiliation filter regression tests (SQLite + PostgreSQL).

Contract (identical on both backends):

- ``independent``: affirmative independence evidence in ``verification`` AND
  no confirmed station affiliation. A NULL / missing JSON key is NEVER
  evidence.
- ``unknown``: NOT affirmatively independent AND no confirmed station
  affiliation. Every DJ without affiliation evidence is unknown, including
  DJs whose verification JSON is NULL or missing the independence keys.
- ``station``: a confirmed station (non-empty ``station_key`` or
  ``station_name``, or at least one ``dj_affiliations`` row) and fewer than
  two ``dj_affiliations`` rows.
- ``multiple``: two or more ``dj_affiliations`` rows.
- Unknown filter values raise ``ValueError``.

The SQLite classes run anywhere. The PostgreSQL live class runs only when
``MIE_TEST_PG_DSN`` points at a DISPOSABLE database (never production); it
creates and drops an ephemeral schema. ``MIE_PG_DSN`` is deliberately not
used here.
"""
from __future__ import annotations

import os
import tempfile
import threading
import unittest
import uuid

from database.pg_store import PostgresStorage
from database.service import PersistenceService


def _record(dj_id: str, name: str, verification, *, station_key=None,
            station_name=None) -> dict:
    return {
        "dj_id": dj_id,
        "name": name,
        "stage_name": None,
        "role": None,
        "program": None,
        "station_key": station_key,
        "station_name": station_name,
        "platform": None,
        "country": "US",
        "state_or_region": None,
        "city": None,
        "genres": [],
        "formats": [],
        "source_urls": [f"https://example.com/{dj_id}"],
        "verification": verification,
        "discovered_at": "2026-10-01T00:00:00+00:00",
        "last_observed_at": "2026-10-01T00:00:00+00:00",
        "last_stored_at": "2026-10-01T00:00:00+00:00",
    }


def _base_verification(**extra) -> dict:
    """Shape written by discovery/djs/pipeline.py (no independence keys)."""
    v = {
        "discovered": True,
        "discovered_from": "serpapi_google",
        "page_fetch": "ok",
        "classification": {"verdict": "qualified"},
    }
    v.update(extra)
    return v


class _AffiliationContract:
    """Backend-agnostic assertions. Subclasses provide the storage hooks."""

    # Subclasses implement:
    #   _save(record), _add_affiliation(dj_id, station_key, station_name),
    #   _set_null_verification(dj_id), list_djs(**kw) -> tuple

    def _seed(self) -> None:
        self.ids: dict[str, str] = {}

        def add(key, name, verification, station_key=None, station_name=None,
                affiliation_rows=0):
            dj_id = "dj_" + uuid.uuid4().hex[:24]
            self._save(_record(dj_id, name, verification,
                               station_key=station_key,
                               station_name=station_name))
            for n in range(affiliation_rows):
                self._add_affiliation(dj_id, f"domain:station{n}.org",
                                      f"Station {n}")
            self.ids[key] = dj_id

        add("unknown", "Unknown DJ", _base_verification())
        add("null_verification", "Null verification DJ", None)
        add("independent_status", "Independent by status",
            _base_verification(independence_status="independent"))
        add("independent_bool", "Independent by boolean",
            _base_verification(independent=True))
        add("independent_affiliation", "Independent by affiliation key",
            _base_verification(affiliation="independent"))
        add("explicit_unknown", "Explicit unknown status",
            _base_verification(independence_status="unknown"))
        add("station_key_only", "Station key only",
            _base_verification(), station_key="domain:kexp.org")
        add("station_name_only", "Station name only",
            _base_verification(), station_name="KEXP")
        add("station_one_row", "One affiliation row",
            _base_verification(), affiliation_rows=1)
        add("multiple_rows", "Two affiliation rows",
            _base_verification(), affiliation_rows=2)
        add("independent_with_station", "Independent claim plus station",
            _base_verification(independence_status="independent"),
            station_key="domain:kexp.org")
        add("empty_station_strings", "Empty station strings",
            _base_verification(), station_key="", station_name="")
        add("rejected_unknown", "Rejected unknown",
            _base_verification(classification={"verdict": "rejected"}))

    def _keys(self, dj_ids) -> set[str]:
        by_id = {v: k for k, v in self.ids.items()}
        return {by_id[i] for i in dj_ids}

    def _filter(self, affiliation, **kw) -> set[str]:
        rows, _total = self.list_djs(limit=500, affiliation=affiliation, **kw)[:2]
        return self._keys(r["dj_id"] for r in rows)

    UNKNOWN = {"unknown", "null_verification", "explicit_unknown",
               "empty_station_strings", "rejected_unknown"}
    INDEPENDENT = {"independent_status", "independent_bool",
                   "independent_affiliation"}
    STATION = {"station_key_only", "station_name_only", "station_one_row",
               "independent_with_station"}
    MULTIPLE = {"multiple_rows"}

    def test_unknown_includes_every_dj_without_affirmative_evidence(self):
        self.assertEqual(self._filter("unknown"), self.UNKNOWN)

    def test_null_verification_is_unknown_never_independent(self):
        self.assertIn("null_verification", self._filter("unknown"))
        self.assertNotIn("null_verification", self._filter("independent"))

    def test_independent_requires_affirmative_evidence(self):
        self.assertEqual(self._filter("independent"), self.INDEPENDENT)

    def test_station_single_confirmed_affiliation(self):
        self.assertEqual(self._filter("station"), self.STATION)

    def test_multiple_requires_two_or_more_affiliation_rows(self):
        self.assertEqual(self._filter("multiple"), self.MULTIPLE)

    def test_station_and_multiple_are_disjoint(self):
        self.assertFalse(self._filter("station") & self._filter("multiple"))

    def test_unknown_and_independent_partition_unaffiliated_djs(self):
        unknown = self._filter("unknown")
        independent = self._filter("independent")
        station = self._filter("station")
        multiple = self._filter("multiple")
        self.assertFalse(unknown & independent)
        self.assertFalse(station & multiple)
        self.assertEqual(unknown | independent | station | multiple,
                         set(self.ids))

    def test_empty_and_null_station_fields_are_not_affiliations(self):
        self.assertNotIn("empty_station_strings", self._filter("station"))
        self.assertIn("empty_station_strings", self._filter("unknown"))

    def test_sql_null_verification_is_unknown(self):
        self._set_null_verification(self.ids["unknown"])
        self.assertIn("unknown", self._filter("unknown"))
        self.assertNotIn("unknown", self._filter("independent"))

    def test_independent_with_station_is_station_not_independent(self):
        self.assertNotIn("independent_with_station",
                         self._filter("independent"))
        self.assertNotIn("independent_with_station", self._filter("unknown"))

    def test_invalid_affiliation_value_raises(self):
        with self.assertRaises(ValueError):
            self.list_djs(limit=10, affiliation="not_a_filter")

    def test_combined_unknown_with_verification_status(self):
        self.assertEqual(
            self._filter("unknown", verification_status="qualified"),
            {"unknown", "explicit_unknown", "empty_station_strings"})

    def test_combined_independent_with_source(self):
        self.assertEqual(
            self._filter("independent", source="serpapi"),
            self.INDEPENDENT)

    def test_combined_unknown_excludes_rejected(self):
        rows, visible_total, rejected_excluded = self.list_djs(
            limit=500, affiliation="unknown", exclude_rejected=True)[:3]
        self.assertEqual(visible_total, len(self.UNKNOWN) - 1)
        self.assertEqual(rejected_excluded, 1)
        self.assertNotIn(self.ids["rejected_unknown"],
                         {r["dj_id"] for r in rows})

    def test_affiliation_rows_never_duplicate_dj_records(self):
        _rows, total = self.list_djs(limit=500)[:2]
        self.assertEqual(total, len(self.ids))


class TestSqliteDjAffiliationFilters(_AffiliationContract, unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.mkdtemp()
        self.store = PersistenceService(os.path.join(self._tmp, "aff.db"))
        self._seed()

    def tearDown(self):
        self.store.close()

    def list_djs(self, **kw):
        return self.store.list_djs(**kw)

    def _save(self, record):
        self.store.save_dj(record, channels=[])

    def _add_affiliation(self, dj_id, station_key, station_name):
        with self.store._lock, self.store._conn:
            self.store._conn.execute(
                "INSERT INTO dj_affiliations(aff_id, dj_id, station_key, "
                "station_name, role, source_url, verification_status, "
                "evidence, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, NULL, NULL, 'unverified', NULL, "
                "'2026-10-01T00:00:00+00:00', '2026-10-01T00:00:00+00:00')",
                ("aff_" + uuid.uuid4().hex[:20], dj_id, station_key,
                 station_name))

    def _set_null_verification(self, dj_id):
        with self.store._lock, self.store._conn:
            self.store._conn.execute(
                "UPDATE djs SET verification = NULL WHERE dj_id = ?", (dj_id,))

    def test_malformed_verification_text_is_not_evidence(self):
        dj_id = "dj_" + uuid.uuid4().hex[:24]
        self._save(_record(dj_id, "Malformed", None))
        with self.store._lock, self.store._conn:
            self.store._conn.execute(
                "UPDATE djs SET verification = '{not json' WHERE dj_id = ?",
                (dj_id,))
        self.assertIn(dj_id, {r["dj_id"] for r in
                              self.store.list_djs(limit=500,
                                                  affiliation="unknown")[0]})
        self.assertNotIn(dj_id, {r["dj_id"] for r in
                                 self.store.list_djs(limit=500,
                                                     affiliation="independent")[0]})


class _SqlRecorder:
    """Minimal cursor/connection double that records executed SQL."""

    def __init__(self):
        self.statements: list[str] = []

    def cursor(self):
        return self

    def execute(self, sql, params=None):
        self.statements.append(" ".join(sql.split()))
        return self

    def fetchone(self):
        return {"n": 0}

    def fetchall(self):
        return []


class TestPostgresAffiliationSqlShape(unittest.TestCase):
    """Always-run guard on the PostgreSQL predicate shape (no server needed).

    Asserts the independence evidence is wrapped in COALESCE(..., FALSE), so
    NOT(...) is two-valued. Without this, a missing JSON key yields NULL and
    the row is silently dropped from ``unknown``.
    """

    def _store(self):
        st = PostgresStorage.__new__(PostgresStorage)
        st._lock = threading.RLock()
        st._owns_conn = False
        st._dsn = None
        st._search_path = None
        st._conn = _SqlRecorder()
        return st

    def _where_sql(self, affiliation):
        st = self._store()
        st.list_djs(limit=10, affiliation=affiliation)
        return st._conn.statements[0]

    def test_unknown_negates_a_two_valued_evidence_predicate(self):
        sql = self._where_sql("unknown")
        self.assertIn("NOT COALESCE((", sql)
        self.assertIn(", FALSE)", sql)
        self.assertNotIn("NOT ((COALESCE", sql)

    def test_independent_uses_the_same_two_valued_evidence_predicate(self):
        sql = self._where_sql("independent")
        self.assertIn("COALESCE((", sql)
        self.assertIn(", FALSE)", sql)
        self.assertNotIn("NOT COALESCE((", sql)

    def test_invalid_value_raises_before_any_sql(self):
        st = self._store()
        with self.assertRaises(ValueError):
            st.list_djs(limit=10, affiliation="bogus")
        self.assertEqual(st._conn.statements, [])


@unittest.skipUnless(os.environ.get("MIE_TEST_PG_DSN"),
                     "requires MIE_TEST_PG_DSN pointing at a DISPOSABLE "
                     "PostgreSQL database (never production)")
class TestPostgresDjAffiliationFilters(_AffiliationContract,
                                       unittest.TestCase):
    def setUp(self):
        import psycopg

        dsn = os.environ["MIE_TEST_PG_DSN"]
        self.schema = "affil_" + uuid.uuid4().hex[:12]
        admin = psycopg.connect(dsn)
        try:
            admin.execute(f'CREATE SCHEMA "{self.schema}"')
            admin.commit()
        finally:
            admin.close()
        self.store = PostgresStorage(dsn=dsn, search_path=self.schema)
        self._seed()

    def tearDown(self):
        import psycopg

        try:
            self.store._conn.close()
        except Exception:
            pass
        admin = psycopg.connect(os.environ["MIE_TEST_PG_DSN"])
        try:
            admin.execute(f'DROP SCHEMA IF EXISTS "{self.schema}" CASCADE')
            admin.commit()
        finally:
            admin.close()

    def list_djs(self, **kw):
        return self.store.list_djs(**kw)

    def _save(self, record):
        self.store.save_dj(record, channels=[])

    def _add_affiliation(self, dj_id, station_key, station_name):
        conn = self.store._conn
        conn.execute(
            "INSERT INTO dj_affiliations(aff_id, dj_id, station_key, "
            "station_name, role, source_url, verification_status, evidence, "
            "created_at, updated_at) "
            "VALUES (%s, %s, %s, %s, NULL, NULL, 'unverified', NULL, "
            "'2026-10-01T00:00:00+00:00', '2026-10-01T00:00:00+00:00')",
            ("aff_" + uuid.uuid4().hex[:20], dj_id, station_key, station_name))
        conn.commit()

    def _set_null_verification(self, dj_id):
        conn = self.store._conn
        conn.execute("UPDATE djs SET verification = NULL WHERE dj_id = %s",
                     (dj_id,))
        conn.commit()


if __name__ == "__main__":
    unittest.main()
