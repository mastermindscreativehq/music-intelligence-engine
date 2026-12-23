"""PostgreSQL/Supabase persistence (Phase 6).

Second implementation of the storage surface documented in
``database/repository.py``, mirroring the tested SQLite
``PersistenceService`` semantics exactly:

- SAME validation gate and normalization (imported from database.service);
- SAME merge policy: literally the same functions
  (``PersistenceService._merge_station_row``, ``_merge_provenance``,
  ``contact_uid``), so both backends merge identically by construction;
- SAME payload shapes on every read;
- DIFFERENT only in driver details: ``%s`` placeholders, JSONB columns
  (written as json.dumps text with an explicit ``::jsonb`` cast, returned
  pre-decoded by psycopg's dict_row factory), BOOLEAN instead of INTEGER.

psycopg is imported LAZILY inside :class:`PostgresStorage.__init__`, so
Phases 1-5 modules and their tests never require it. Integration against a
live server is env-gated (MIE_PG_DSN); everything else here is exercised
structurally offline.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import threading
import time
import uuid
from contextlib import contextmanager

# A plain PostgreSQL identifier used as an isolated schema name; anything
# with quotes/dots/whitespace would be a SQL-injection vector if inlined into
# ``SET search_path TO "..."``, so only these are accepted.
_SQL_IDENT_FULLMATCH = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\Z")

from discovery.events import get_logger, log_event
from discovery.models import utc_now_iso

from database.auth_store import AuthStoreMixin
from auth.entitlements import scope_sql
from database.vault_store import VaultStoreMixin
from database.schema_migrations import apply_pg_migrations
from database.service import (
    EVENT_INGESTION_COMPLETED,
    EVENT_INGESTION_STARTED,
    EVENT_RECORD_REJECTED,
    EVENT_RECORD_STORED,
    IngestionReport,
    PersistenceService,
    ValidationError,
    _merge_provenance,
    _preserve_verified_readiness,
    contact_uid,
    load_records_file,
    normalize_intelligence_record,
    validate_intelligence_record,
    _dj_dev_fixture_exclusion_sql,
    _OPERATOR_OVERRIDES_KEY,
    _OVERRIDABLE_LISTS,
    _OVERRIDABLE_SCALARS,
    OVERRIDABLE_FIELDS,
    _outreach_dev_fixture_exclusion_sql,
)

# Development-fixture quarantine, mirroring database.service so the
# PostgreSQL stack hides the same artifacts from production display. A row is
# a dev artifact when its identity is a geo-name seed, or when its host lives
# on a reserved-TLD suffix or is absent.
_DEV_HOST_SUFFIXES = (".example", ".test", ".invalid", ".localhost", ".local")
_DEV_HOST = "LOWER(COALESCE(NULLIF(domain, ''), NULLIF(website, '')))"
# psycopg parses ``%`` in statement text as a placeholder marker; a literal
# LIKE wildcard must be escaped as ``%%`` (which psycopg passes through as a
# single ``%`` to the server). The SQLite twin in database.service carries the
# same patterns with single ``%`` because sqlite3 has no placeholder grammar.
_DEV_FIXTURE_EXCLUSION_SQL = (
    "identity_key NOT LIKE 'namegeo:%%' AND "
    + " AND ".join(
        f"{_DEV_HOST} IS NOT NULL AND {_DEV_HOST} NOT LIKE '%%{suffix}' "
        "ESCAPE '\\'"
        for suffix in _DEV_HOST_SUFFIXES))

# DJ and outreach read-path quarantines mirror the station rule; psycopg
# placeholder grammar requires the ``%%`` wildcard (see note above).
_DEV_DJ_FIXTURE_EXCLUSION_SQL = _dj_dev_fixture_exclusion_sql("%%")
_DEV_OUTREACH_FIXTURE_EXCLUSION_SQL = _outreach_dev_fixture_exclusion_sql("%%")

# Read-path exclusion for DJs deterministically classified as NOT a DJ
# (rejected once, hidden from the normal listing forever).
_DJ_REJECTED_SQL = (
    "COALESCE(verification::jsonb->'classification'->>'verdict', '') "
    "= 'rejected'")

# Read-path exclusion for stations the post-fetch hard gate decided are not
# (verifiably) radio stations. Mirror of database.service._STATION_QUARANTINED_SQL.
_STATION_QUARANTINED_SQL = (
    "COALESCE(raw_metadata::jsonb->'qualification'->>'verdict', '') "
    "IN ('needs_review', 'rejected')")

# Operator-audited exclusion, stored under ``raw_metadata.exclusion`` (see
# ``PostgresStorage.set_station_exclusion``). Mirror of
# database.service._STATION_EXCLUDED_SQL — a SEPARATE marker from
# ``qualification``, so requalification can neither overwrite nor undo it.
# Only the boolean ``active`` field is read here; the reason and audit-source
# fields are provenance only.
_STATION_EXCLUDED_SQL = (
    "COALESCE(raw_metadata::jsonb->'exclusion'->>'active', 'false') "
    "IN ('true', '1')")

# Hidden from the normal listing AND from outreach/opportunity selection:
# the post-fetch gate could not confirm the station, OR an operator excluded it.
_STATION_HIDDEN_SQL = (
    "(" + _STATION_QUARANTINED_SQL + " OR " + _STATION_EXCLUDED_SQL + ")")

# Mirror of database.service._QUARANTINE_FILTER_VALUES: qualification filter
# values that ask FOR quarantined rows, so that part of the hide is dropped.
_QUARANTINE_FILTER_VALUES = (
    "needs_review", "review", "needs-review", "rejected", "reject")

_JSON = frozenset({
    "classification_evidence", "formats", "genres", "genre_evidence",
    "social_urls", "source_urls", "confidence_reasons", "raw_metadata",
})

_ORG_COLUMNS = (
    "identity_kind", "name", "organization_type", "website", "domain",
    "country", "state_or_region", "city", "market_area", "station_type",
    "classification_confidence", "classification_evidence", "formats",
    "genres", "genre_evidence", "language", "description", "social_urls",
    "source_urls", "discovered_at", "last_verified_at", "last_observed_at",
    "confidence_score", "confidence_reasons", "status", "raw_metadata",
    "first_stored_at", "last_stored_at",
)


def _j(value, default):
    """JSONB columns arrive decoded from psycopg; NULL becomes default."""
    return value if value is not None else default


def _dumps(value):
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False)


def _org_from_row(row: dict) -> dict:
    """Payload keys identical to PersistenceService._station_from_row."""
    return {
        "identity_key": row["identity_key"],
        "identity_kind": row["identity_kind"],
        "name": row["name"],
        "organization_type": row["organization_type"],
        "website": row["website"],
        "domain": row["domain"],
        "country": row["country"],
        "state_or_region": row["state_or_region"],
        "city": row["city"],
        "market_area": row["market_area"],
        "station_type": row["station_type"],
        "classification_confidence": row["classification_confidence"],
        "classification_evidence": _j(row["classification_evidence"], None),
        "formats": _j(row["formats"], None),
        "genres": _j(row["genres"], None),
        "genre_evidence": _j(row["genre_evidence"], {}),
        "language": row["language"],
        "description": row["description"],
        "social_urls": _j(row["social_urls"], {}),
        "source_urls": _j(row["source_urls"], None),
        "discovered_at": row["discovered_at"],
        "last_verified_at": row["last_verified_at"],
        "last_observed_at": row["last_observed_at"],
        "confidence_score": row["confidence_score"],
        "confidence_reasons": _j(row["confidence_reasons"], None),
        "status": row["status"],
        "raw_metadata": _j(row["raw_metadata"], {}),
        "first_stored_at": row["first_stored_at"],
        "last_stored_at": row["last_stored_at"],
        **({"intelligence_assessment": (
                _j(row["intelligence_assessment"], {})
                if row["intelligence_assessment"] is not None else None),
            "assessment_status": row["assessment_status"],
            "assessed_at": row["assessed_at"]}
           if "intelligence_assessment" in row else {}),
    }


def _contact_from_row(row: dict) -> dict:
    return {
        "contact_uid": row["contact_uid"],
        "engine_contact_id": row["engine_contact_id"],
        "name": row["name"],
        "role": row["role"],
        "email": row["email"],
        "phone": row["phone"],
        "source_url": row["source_url"],
        "confidence_score": row["confidence_score"],
        "confidence_reasons": _j(row["confidence_reasons"], None),
        "preferred_for_submissions": bool(row["preferred_for_submissions"]),
        "verified_at": row["verified_at"],
        "provenance": _j(row["provenance"], None),
    }


def _dj_from_row(row: dict) -> dict:
    """Payload keys identical to PersistenceService._dj_from_row."""
    return {
        "dj_id": row["dj_id"],
        "name": row["name"],
        "stage_name": row["stage_name"],
        "role": row["role"],
        "program": row["program"],
        "station_key": row["station_key"],
        "station_name": row["station_name"],
        "platform": row["platform"],
        "country": row["country"],
        "state_or_region": row["state_or_region"],
        "city": row["city"],
        "genres": _j(row["genres"], None),
        "formats": _j(row["formats"], None),
        "source_urls": _j(row["source_urls"], None),
        "verification": _j(row["verification"], {}),
        "discovered_at": row["discovered_at"],
        "last_observed_at": row["last_observed_at"],
        "first_stored_at": row["first_stored_at"],
        "last_stored_at": row["last_stored_at"],
    }


def _dj_channel_from_row(row: dict) -> dict:
    return {
        "channel": row["channel"],
        "value": row["value"],
        "source_url": row["source_url"],
        "verified_at": row["verified_at"],
    }


def _industry_target_from_row(row: dict) -> dict:
    """Payload keys and JSON defaults identical to the SQLite backend."""
    item = dict(row)
    for column in ("genres", "formats", "source_urls"):
        item[column] = _j(item[column], [])
    item["verification"] = _j(item["verification"], {})
    return item


class PostgresStorage(VaultStoreMixin, AuthStoreMixin):
    """PostgreSQL backend for the shared intelligence repository surface."""

    # psycopg uses ``%s`` placeholders (sqlite3 uses ``?``); the shared auth
    # SQL in database.auth_store is otherwise identical across both backends.
    _AUTH_PLACEHOLDER = "%s"
    _is_postgres = True

    # Statement/network guard: production connections are created with a
    # finite statement_timeout so a single slow or client-aborted query can
    # never block the whole API forever. Because all storage operations share
    # one connection and a coarse lock, a query that never returns would
    # otherwise hang every subsequent request (observed as the frontend
    # sitting on "connecting..."). A bounded timeout lets the server abort the
    # stuck query, release the lock, and recover instead of wedging the API.
    _STATEMENT_TIMEOUT_MS = 8000

    def __init__(self, dsn: str | None = None, conn=None, logger=None,
                 search_path: str | None = None) -> None:
        self.logger = logger or get_logger("mie.storage.pg")
        self._lock = threading.RLock()
        # Only a connection created from *dsn* is "owned": it may be closed and
        # replaced to recover from a poisoned/aborted transaction. Injected
        # connections (structural tests) are never auto-closed so the
        # connection-reuse contracts hold unchanged.
        self._owns_conn = conn is None
        self._dsn = dsn
        if search_path is not None:
            if not _SQL_IDENT_FULLMATCH.search(search_path):
                raise ValueError(
                    "search_path must be a plain SQL identifier "
                    f"(got {search_path!r})")
        self._search_path = search_path
        if conn is not None:            # injectable for structural tests
            self._conn = conn
        else:
            self._conn = self._connect()
        self.version = apply_pg_migrations(self._conn)

    def _connect(self):
        """Open a new production connection (owned connections only)."""
        try:
            import psycopg
            from psycopg.rows import dict_row
        except ImportError as exc:  # pragma: no cover - env-dependent
            raise ImportError(
                "psycopg is required for the PostgreSQL backend "
                '(pip install "psycopg[binary]"); configure it via '
                "MIE_PG_DSN or pass an existing connection") from exc
        if not self._dsn:
            raise ValueError("PostgresStorage requires a DSN")
        # The connect-time ``-c`` option is honored by self-hosted PostgreSQL
        # but silently IGNORED by Supabase's transaction pooler (which pins
        # its own 2-minute default). Because every read shares one connection
        # and one coarse lock, this guard is the only thing that prevents a
        # single stuck query from wedging the whole API; so instead of
        # relying on the startup option we issue an explicit ``SET`` after
        # connecting, which the pooler *does* honor (verified live). The ``-c``
        # option is kept as a belt-and-suspenders for direct connections.
        opts = f"-c statement_timeout={self._STATEMENT_TIMEOUT_MS}"
        conn = psycopg.connect(self._dsn, row_factory=dict_row, options=opts)
        try:
            cur = conn.cursor()
            # SET does not accept bind parameters, so the timeout is inlined
            # as a literal; it is a fixed integer constant, not user input.
            cur.execute(
                f"SET statement_timeout = {self._STATEMENT_TIMEOUT_MS}")
            if self._search_path:
                # Scope every unqualified table reference to the isolated
                # schema (persists on this connection across transactions;
                # verified live on Supabase). Used to run parity tests / ad-
                # hoc ingestion against an ephemeral schema instead of public.
                cur.execute(f'SET search_path TO "{self._search_path}"')
            conn.commit()
        except Exception:
            # A host that forbids client-side SET (rare) still has the ``-c``
            # option and the pooler's own default as fallback; do not let the
            # guard setup itself break connection creation.
            try:
                conn.rollback()
            except Exception:
                pass
        return conn

    def _recover_connection(self) -> None:
        """Discard a poisoned connection and reopen a fresh one.

        Only owned (production) connections are replaced. Injected test
        connections are left untouched so the connection-reuse tests
        continue to assert the persistent-connection contract. Called from
        operation error paths so a single bad/failed query can never leave
        the shared connection stuck for every later request.
        """
        if not self._owns_conn or self._conn is None:
            return
        try:
            self._conn.close()
        except Exception:
            pass
        try:
            self._conn = self._connect()
        except Exception:
            self._conn = None

    def _ensure_connection(self) -> None:
        """Verify the connection is alive; recover transparently if stale.

        Runs a lightweight ``SELECT 1`` under the coarse lock. If the
        connection is closed or the server has dropped it (idle-timeout,
        PgBouncer reclaim, network blip), ``_recover_connection`` opens a
        fresh one so the caller never sees a 500 on the first request.
        Must be called with ``self._lock`` held.
        """
        if not self._owns_conn or self._conn is None:
            return
        try:
            cur = self._conn.cursor()
            cur.execute("SELECT 1")
            cur.fetchone()
        except Exception:
            self._recover_connection()

    @contextmanager
    def _guard(self):
        """Run an operation under the coarse lock, recovering on any error.

        Every read currently shares the single connection and the single
        coarse lock. If one query errors (a dropped connection, an aborted
        transaction from an earlier failure, a statement-timeout abort), the
        connection can become poisoned and — because all reads share it —
        every subsequent request blocks forever under the lock (the frontend
        site on "connecting..."). This guard recovers an owned connection on
        any exception so the API degrades to a fast error instead of a
        permanent hang. Injected connections (tests) are never touched.

        A proactive ``SELECT 1`` health check runs *before* yielding the
        connection so stale/idle connections (e.g. Supabase/PgBouncer idle
        timeouts) are recovered transparently instead of causing a first-
        request 500.
        """
        with self._lock:
            if self._in_privileged_transaction():
                # Mid-transaction: never health-check or silently reconnect.
                # A reconnect here would run the rest of the operation on a
                # fresh connection and commit it without the statements
                # already executed. Errors propagate to
                # privileged_transaction(), which rolls the whole block back.
                yield self._conn
                return
        try:
            with self._lock:
                self._ensure_connection()
                yield self._conn
        except Exception:
            self._recover_connection()
            raise

    @contextmanager
    def _write_block(self):
        """One committed unit of work on the shared connection.

        Commits when the block succeeds and rolls back when it raises. The
        connection stays OPEN either way: psycopg's own ``with conn:`` also
        closes the connection on exit, which forced a full reconnect
        (TCP + TLS + session SETs) on the next call after every write, and
        left an injected connection closed for good.

        Inside ``privileged_transaction()`` it neither commits nor rolls back:
        the enclosing transaction owns that decision, so a write made through
        this helper can never commit half of an admin operation.

        Call with ``self._lock`` held (every caller is).
        """
        if self._in_privileged_transaction():
            yield self._conn
            return
        conn = self._conn
        try:
            yield conn
        except BaseException:
            try:
                conn.rollback()
            except Exception:
                # Closing an uncommitted connection discards its work too.
                self._recover_connection()
            raise
        try:
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                self._recover_connection()
            raise

    # -- auth persistence hooks (see database.auth_store.AuthStoreMixin) ------
    # PostgreSQL routes every auth statement through _guard so a failed query
    # recovers the shared connection instead of poisoning it for later calls.

    def _auth_read_one(self, sql, params=()):
        with self._guard() as conn:
            row = conn.execute(sql, params).fetchone()
        return dict(row) if row is not None else None

    def _auth_read_all(self, sql, params=()):
        with self._guard() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    def _auth_write(self, sql, params=()) -> int:
        with self._guard() as conn, self._write_block():
            return conn.execute(sql, params).rowcount

    def _auth_write_returning(self, sql, params=()):
        with self._guard() as conn, self._write_block():
            row = conn.execute(sql, params).fetchone()
            return dict(row) if row is not None else None

    # -- privileged transactions (see AuthStoreMixin.privileged_transaction) --
    # psycopg runs with autocommit off, so every statement of the block joins
    # one server transaction; it is committed once, or rolled back on error.

    def _privileged_tx_begin(self) -> None:
        self._ensure_connection()
        # Settle anything an earlier code path left uncommitted, so it is
        # neither folded into nor undone by this operation.
        self._conn.commit()

    def _privileged_tx_commit(self) -> None:
        try:
            self._conn.commit()
        except Exception:
            self._recover_connection()
            raise

    def _privileged_tx_rollback(self) -> None:
        try:
            self._conn.rollback()
        except Exception:
            # Closing an uncommitted connection discards its transaction too.
            self._recover_connection()

    # -- ingestion -------------------------------------------------------------

    def ingest_intelligence(self, records: list[dict], *,
                            source: str = "api") -> IngestionReport:
        if not isinstance(records, list):
            raise TypeError("records must be a list of intelligence dicts")
        report = IngestionReport(run_id=str(uuid.uuid4()), source=str(source),
                                 started_at=utc_now_iso())
        log_event(self.logger, EVENT_INGESTION_STARTED,
                  run_id=report.run_id, count=len(records), source=source)
        with self._lock:
            self._ensure_connection()
            with self._write_block():
                cur = self._conn.cursor()
                cur.execute(
                    "INSERT INTO ingestion_runs(run_id, source, started_at) "
                    "VALUES (%s, %s, %s)",
                    (report.run_id, report.source, report.started_at))
                for position, raw in enumerate(records):
                    try:
                        self._ingest_one(cur, validate_intelligence_record(raw),
                                         report)
                        report.records_accepted += 1
                    except Exception as exc:
                        report.records_failed += 1
                        report.failures.append({
                            "stage": "validation"
                            if isinstance(exc, ValidationError) else "storage",
                            "error_kind": type(exc).__name__,
                            "message": str(exc),
                            "url": (raw.get("website")
                                    if isinstance(raw, dict) else None),
                            "position": position,
                        })
                        log_event(self.logger, EVENT_RECORD_REJECTED,
                                  run_id=report.run_id,
                                  reason=f"{type(exc).__name__}: {exc}")
                cur.execute(
                    "UPDATE ingestion_runs SET completed_at=%s, "
                    "records_accepted=%s, records_failed=%s WHERE run_id=%s",
                    (utc_now_iso(), report.records_accepted,
                     report.records_failed, report.run_id))
        report.completed_at = utc_now_iso()
        log_event(self.logger, EVENT_INGESTION_COMPLETED,
                  run_id=report.run_id, accepted=report.records_accepted,
                  failed=report.records_failed)
        return report

    def _ingest_one(self, cur, record: dict, report: IngestionReport) -> None:
        clean, stable_id, kind = normalize_intelligence_record(record)
        now = utc_now_iso()
        cur.execute("SELECT * FROM organizations WHERE identity_key=%s",
                    (stable_id,))
        row = cur.fetchone()
        existing = _org_from_row(row) if row else None
        preserve = _preserve_verified_readiness(existing, clean)
        merged = PersistenceService._merge_station_row(
            existing, clean, now, preserve_verified=preserve)
        self._upsert_org(cur, stable_id, kind, merged)
        self._sync_facts(cur, stable_id, clean.get("emails") or [],
                         table="organization_emails")
        self._sync_facts(cur, stable_id, clean.get("phone_numbers") or [],
                         table="organization_phones")
        report.contacts_upserted += self._upsert_contacts(
            cur, stable_id, clean.get("contacts") or [], now,
            reconcile=not preserve)
        if PersistenceService._should_upsert_submission(existing, clean):
            self._upsert_submission(cur, stable_id, clean["submission"], now)
            report.submissions_stored += 1
        self._replace_fetches(cur, stable_id, clean.get("fetches") or [])
        report.stations_upserted += 1
        log_event(self.logger, EVENT_RECORD_STORED, run_id=report.run_id,
                  station=stable_id,
                  contacts=len(clean.get("contacts") or []))

    def _upsert_org(self, cur, stable_id: str, kind: str, row: dict) -> None:
        """Column-for-column mirror of PersistenceService._upsert_station.

        On conflict every column is overwritten from the merged row except
        identity_key and first_stored_at — exactly like SQLite. ``kind``
        is authoritative for identity_kind (mirrors the SQLite param
        order stable_id, kind, row...).
        """
        row = dict(row)
        row["identity_kind"] = kind
        columns = ["identity_key", *_ORG_COLUMNS]
        params: list = [stable_id]
        for col in _ORG_COLUMNS:
            value = row.get(col)
            params.append(_dumps(value) if col in _JSON else value)
        placeholders = ", ".join(
            "%s::jsonb" if col in _JSON else "%s" for col in columns)
        updates = ", ".join(
            f"{col}=EXCLUDED.{col}" for col in columns[1:]
            if col != "first_stored_at")
        cur.execute(
            f"INSERT INTO organizations ({', '.join(columns)}) "
            f"VALUES ({placeholders}) "
            f"ON CONFLICT(identity_key) DO UPDATE SET {updates}",
            params)

    def _sync_facts(self, cur, stable_id: str, facts: list[dict],
                    table: str) -> None:
        for fact in facts:
            value = fact.get("value")
            if value is None:
                continue
            cur.execute(
                f"INSERT INTO {table}(identity_key, value, fact) "
                f"VALUES (%s, %s, %s::jsonb) "
                f"ON CONFLICT(identity_key, value) DO UPDATE SET "
                f"fact=EXCLUDED.fact",
                (stable_id, str(value), _dumps(fact)))

    def _upsert_contacts(self, cur, stable_id: str, contacts: list[dict],
                         now: str, *, reconcile: bool = True) -> int:
        count = 0
        incoming_uids: list[str] = []
        for contact in contacts:
            uid = contact_uid(stable_id, contact)
            incoming_uids.append(uid)
            cur.execute(
                "SELECT provenance, first_stored_at FROM contacts "
                "WHERE contact_uid=%s", (uid,))
            existing = cur.fetchone()
            provenance = _merge_provenance(
                _j(existing["provenance"], []) if existing else [],
                contact.get("provenance") or [])
            first_stored = existing["first_stored_at"] if existing else now
            cur.execute(
                """
                INSERT INTO contacts (
                    contact_uid, identity_key, engine_contact_id, name, role,
                    email, phone, source_url, confidence_score,
                    confidence_reasons, preferred_for_submissions,
                    verified_at, provenance, first_stored_at, last_stored_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb,
                          %s, %s, %s::jsonb, %s, %s)
                ON CONFLICT(contact_uid) DO UPDATE SET
                    engine_contact_id=EXCLUDED.engine_contact_id,
                    name=EXCLUDED.name,
                    role=EXCLUDED.role,
                    email=EXCLUDED.email,
                    phone=EXCLUDED.phone,
                    source_url=EXCLUDED.source_url,
                    confidence_score=EXCLUDED.confidence_score,
                    confidence_reasons=EXCLUDED.confidence_reasons,
                    preferred_for_submissions=
                        EXCLUDED.preferred_for_submissions,
                    verified_at=COALESCE(EXCLUDED.verified_at,
                                         contacts.verified_at),
                    provenance=EXCLUDED.provenance,
                    last_stored_at=EXCLUDED.last_stored_at
                """,
                (uid, stable_id, str(contact.get("id") or "") or None,
                 contact.get("name"), contact.get("role"),
                 contact.get("email"), contact.get("phone"),
                 contact.get("source_url"),
                 contact.get("confidence_score"),
                 _dumps(contact.get("confidence_reasons")),
                 bool(contact.get("preferred_for_submissions")),
                 contact.get("verified_at"), _dumps(provenance),
                 first_stored, now))
            count += 1

        # Reconciliation preserves stored facts: an intake delivers the
        # COMPLETE, freshly enriched contact set, so any contact_uid already
        # stored for this station that is NOT in the fresh result is stale
        # (superseded extraction, garbage from older code, a DJ-list flood)
        # and is removed — but ONLY when the fresh set is non-empty. A
        # partial/empty intake (fetch failure, robots-blocked page, budget
        # limit) must NEVER erase previously stored contact facts; if the
        # intake genuinely has zero contacts it simply leaves the stored set
        # untouched. On a transient re-observation of an already verified
        # station (``reconcile=False``) no deletion runs at all: the partial
        # fresh set is not authoritative. Mirrors
        # PersistenceService._upsert_contacts exactly.
        if incoming_uids and reconcile:
            cur.execute(
                "DELETE FROM contacts WHERE identity_key=%s "
                "AND contact_uid != ALL(%s::text[])",
                (stable_id, incoming_uids))
        return count

    def _upsert_submission(self, cur, stable_id: str, payload: dict,
                           now: str) -> None:
        cur.execute(
            "SELECT first_stored_at FROM submission_paths "
            "WHERE identity_key=%s", (stable_id,))
        existing = cur.fetchone()
        first_stored = existing["first_stored_at"] if existing else now
        cur.execute(
            "INSERT INTO submission_paths "
            "(identity_key, payload, first_stored_at, last_stored_at) "
            "VALUES (%s, %s::jsonb, %s, %s) "
            "ON CONFLICT(identity_key) DO UPDATE SET payload=EXCLUDED.payload,"
            " last_stored_at=EXCLUDED.last_stored_at",
            (stable_id, _dumps(payload), first_stored, now))

    def _replace_fetches(self, cur, stable_id: str,
                         fetches: list[dict]) -> None:
        cur.execute("DELETE FROM source_fetches WHERE identity_key=%s",
                    (stable_id,))
        for fetch in fetches:
            cur.execute(
                "INSERT INTO source_fetches(identity_key, url, ok, status, "
                "error_kind, fetched_at) VALUES (%s, %s, %s, %s, %s, %s)",
                (stable_id, fetch.get("url"),
                 bool(fetch["ok"]) if fetch.get("ok") is not None else None,
                 fetch.get("status"), fetch.get("error_kind"),
                 fetch.get("fetched_at")))

    # -- read side ---------------------------------------------------------------

    def list_stations_audit(self, limit: int = 500, offset: int = 0) \
            -> tuple[list[dict], int]:
        """Return only columns required by the read-only discovery audit."""
        with self._guard() as conn:
            cur = conn.cursor()
            cur.execute("SELECT COUNT(*) AS n FROM organizations")
            total = int(cur.fetchone()["n"])
            cur.execute(
                """SELECT identity_key, name, website, domain, identity_kind,
                        status, first_stored_at,
                        COALESCE(raw_metadata::jsonb->'qualification'->>'verdict','')
                            AS qualification_verdict,
                        COALESCE(raw_metadata::jsonb->'exclusion'->>'active','false')
                            AS exclusion_active,
                        (source_urls IS NOT NULL AND source_urls <> '[]'::jsonb)
                            AS has_source_urls
                   FROM organizations
                  ORDER BY identity_key
                  LIMIT %s OFFSET %s""", (int(limit), int(offset)))
            rows = []
            for row in cur.fetchall():
                rows.append({
                    "identity_key": row["identity_key"],
                    "name": row["name"], "website": row["website"],
                    "domain": row["domain"],
                    "identity_kind": row["identity_kind"],
                    "status": row["status"],
                    "source_urls": ["__present__"]
                        if row["has_source_urls"] else [],
                    "raw_metadata": {
                        "qualification": {"verdict": row["qualification_verdict"]},
                        "exclusion": {"active": row["exclusion_active"]},
                    },
                    "first_stored_at": row["first_stored_at"],
                })
        return rows, total

    def audit_station_visibility(self) -> tuple[int, int, int]:
        """Count the audit listing buckets without sorting or selecting rows."""
        visible_sql = (
            f"({_DEV_FIXTURE_EXCLUSION_SQL}) AND "
            f"NOT ({_STATION_HIDDEN_SQL})")
        with self._guard() as conn:
            cur = conn.cursor()
            cur.execute(f"SELECT COUNT(*) AS n FROM organizations WHERE {visible_sql}")
            visible = int(cur.fetchone()["n"])
            cur.execute(
                f"SELECT COUNT(*) AS n FROM organizations "
                f"WHERE NOT ({_DEV_FIXTURE_EXCLUSION_SQL})")
            fixtures = int(cur.fetchone()["n"])
            cur.execute(
                f"SELECT COUNT(*) AS n FROM organizations "
                f"WHERE ({_STATION_HIDDEN_SQL})")
            hidden = int(cur.fetchone()["n"])
        return visible, fixtures, hidden

    def list_stations(self, limit: int = 50, offset: int = 0,
                      q: str | None = None,
                      status: str | None = None,
                      genre: str | None = None,
                      format_filter: str | None = None,
                      country: str | None = None,
                      min_confidence: float | None = None,
                      exclude_dev: bool = False,
                      exclude_quarantined: bool = False,
                      station_type: str | None = None,
                      category: str | None = None,
                      qualification_status: str | None = None,
                      review_status: str | None = None,
                      visibility=None
                      ) -> tuple[list[dict], int] | tuple[list[dict], int, int] \
                            | tuple[list[dict], int, int, int]:
        clauses, params = [], []

        # Entitlement scope (auth.entitlements): part of the BASE clauses, so
        # totals and every excluded-count are scoped to what the caller may see.
        _vis = scope_sql(visibility, "%s", "organizations")
        if _vis is not None:
            clauses.append(_vis[0])
            params.extend(_vis[1])
        if q:
            clauses.append("name ILIKE %s")
            params.append(f"%{q}%")
        if status:
            clauses.append("status = %s")
            params.append(status)
        if station_type or category:
            st = (station_type or category)
            clauses.append("(LOWER(COALESCE(station_type,'')) = LOWER(%s) OR LOWER(COALESCE(station_type,'')) ILIKE %s)")
            params.append(st)
            params.append(f"%{st}%")
        if genre:
            clauses.append("genres::text ILIKE %s")
            params.append(f"%{genre}%")
        if format_filter:
            clauses.append("formats::text ILIKE %s")
            params.append(f"%{format_filter}%")
        if country:
            clauses.append("LOWER(COALESCE(country,'')) = LOWER(%s)")
            params.append(country)
        if min_confidence is not None:
            clauses.append("confidence_score >= %s")
            params.append(float(min_confidence))
        if qualification_status:
            qs = str(qualification_status).strip().lower()
            if qs in ('qualified', 'qual'):
                clauses.append("COALESCE(raw_metadata::jsonb->'qualification'->>'verdict','') = 'qualified'")
            elif qs in ('needs_review', 'review', 'needs-review'):
                clauses.append("COALESCE(raw_metadata::jsonb->'qualification'->>'verdict','') = 'needs_review'")
            elif qs in ('rejected', 'reject'):
                clauses.append("COALESCE(raw_metadata::jsonb->'qualification'->>'verdict','') = 'rejected'")
            else:
                clauses.append("COALESCE(raw_metadata::jsonb->'qualification'->>'verdict','') ILIKE %s")
                params.append(f"%{qs}%")
        if review_status:
            rs = str(review_status).strip().lower()
            if rs in ('needs_review', 'review'):
                clauses.append("COALESCE(raw_metadata::jsonb->'qualification'->>'verdict','') = 'needs_review'")
            elif rs in ('reviewed', 'done'):
                clauses.append("COALESCE(raw_metadata::jsonb->'qualification'->>'verdict','') <> 'needs_review'")
            elif rs in ('excluded',):
                clauses.append("COALESCE(raw_metadata::jsonb->'exclusion'->>'active','false') IN ('true','1')")
            else:
                clauses.append("(COALESCE(raw_metadata::jsonb->'qualification'->>'verdict','') ILIKE %s OR COALESCE(raw_metadata::jsonb->'exclusion'->>'active','false') ILIKE %s)")
                params.extend([f"%{rs}%", f"%{rs}%"])
        base_where = " AND ".join(clauses)
        where = f"WHERE {base_where}" if base_where else ""

        # Mirror of the SQLite filter: an explicit quarantine filter or an
        # explicit "excluded" review filter drops only its own part of the hide.
        qs_norm = str(qualification_status or "").strip().lower()
        rs_norm = str(review_status or "").strip().lower()
        hide_parts = []
        if exclude_quarantined:
            if qs_norm not in _QUARANTINE_FILTER_VALUES \
                    and rs_norm not in ("needs_review", "review"):
                hide_parts.append(_STATION_QUARANTINED_SQL)
            if rs_norm != "excluded":
                hide_parts.append(_STATION_EXCLUDED_SQL)
        hide_sql = " OR ".join(hide_parts)

        visible_clauses = list(clauses)
        if exclude_dev:
            visible_clauses.append("(" + _DEV_FIXTURE_EXCLUSION_SQL + ")")
        if hide_sql:
            visible_clauses.append("NOT (" + hide_sql + ")")
        visible_where = (
            "WHERE " + " AND ".join(visible_clauses)
            if visible_clauses else "")

        with self._guard() as conn:
            cur = conn.cursor()
            cur.execute(f"SELECT COUNT(*) AS n FROM organizations {where}",
                        params)
            full_total = int(cur.fetchone()["n"])
            cur.execute(
                f"SELECT COUNT(*) AS n FROM organizations {visible_where}",
                params)
            visible_total = int(cur.fetchone()["n"])
            cur.execute(
                f"SELECT * FROM organizations {visible_where} "
                "ORDER BY lower(name), identity_key LIMIT %s OFFSET %s",
                [*params, int(limit), int(offset)])
            rows = [_org_from_row(r) for r in cur.fetchall()]
            dev_excluded = 0
            if exclude_dev:
                dev_where = (
                    f"WHERE {base_where} AND NOT ({_DEV_FIXTURE_EXCLUSION_SQL})"
                    if base_where
                    else f"WHERE NOT ({_DEV_FIXTURE_EXCLUSION_SQL})")
                cur.execute(
                    f"SELECT COUNT(*) AS n FROM organizations {dev_where}",
                    params)
                dev_excluded = int(cur.fetchone()["n"])
            quarantined_excluded = 0
            if hide_sql:
                q_where = (
                    f"WHERE {base_where} AND ({hide_sql})"
                    if base_where
                    else f"WHERE ({hide_sql})")
                cur.execute(
                    f"SELECT COUNT(*) AS n FROM organizations {q_where}",
                    params)
                quarantined_excluded = int(cur.fetchone()["n"])
        if exclude_dev and exclude_quarantined:
            return rows, int(visible_total), int(dev_excluded), \
                int(quarantined_excluded)
        if exclude_quarantined:
            return rows, int(visible_total), int(quarantined_excluded)
        if exclude_dev:
            return rows, int(visible_total), int(dev_excluded)
        return rows, int(visible_total)

    def get_station(self, identity_key: str) -> dict | None:
        with self._guard() as conn:
            cur = conn.cursor()
            cur.execute("SELECT * FROM organizations WHERE identity_key=%s",
                        (identity_key,))
            row = cur.fetchone()
        return _org_from_row(row) if row else None

    def _facts(self, table: str, identity_key: str) -> list[dict]:
        with self._guard() as conn:
            cur = conn.cursor()
            cur.execute(
                f"SELECT fact FROM {table} WHERE identity_key=%s "
                "ORDER BY value", (identity_key,))
            return [_j(r["fact"], {}) for r in cur.fetchall()]

    def get_station_emails(self, identity_key: str) -> list[dict]:
        return self._facts("organization_emails", identity_key)

    def get_station_phones(self, identity_key: str) -> list[dict]:
        return self._facts("organization_phones", identity_key)

    def get_station_contacts(self, identity_key: str) -> list[dict]:
        with self._guard() as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT * FROM contacts WHERE identity_key=%s "
                "ORDER BY role, lower(name)", (identity_key,))
            return [_contact_from_row(r) for r in cur.fetchall()]

    def get_submission(self, identity_key: str) -> dict | None:
        with self._guard() as conn:
            cur = conn.cursor()
            cur.execute("SELECT payload FROM submission_paths "
                        "WHERE identity_key=%s", (identity_key,))
            row = cur.fetchone()
        return _j(row["payload"], None) if row else None

    def get_fetches(self, identity_key: str) -> list[dict]:
        with self._guard() as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT url, ok, status, error_kind, fetched_at "
                "FROM source_fetches WHERE identity_key=%s ORDER BY fetch_id",
                (identity_key,))
            return [{
                "url": r["url"],
                "ok": bool(r["ok"]) if r["ok"] is not None else False,
                "status": r["status"], "error_kind": r["error_kind"],
                "fetched_at": r["fetched_at"],
            } for r in cur.fetchall()]

    # -- verification persistence (append-only) ---------------------------------

    def persist_verification(self, records: list[dict], report: dict, *,
                              source: str = "api") -> dict:
        if not isinstance(report, dict) \
                or not isinstance(report.get("records"), list):
            raise TypeError("report must be a verify_records() report dict")
        run_id = str(uuid.uuid4())
        stored = skipped = 0
        dict_records = [r for r in records if isinstance(r, dict)]
        with self._lock:
            self._ensure_connection()
            with self._write_block():
                cur = self._conn.cursor()
                cur.execute(
                    "INSERT INTO verification_runs(run_id, started_at, "
                    "completed_at, summary, source) VALUES (%s, %s, %s, "
                    "%s::jsonb, %s)",
                    (run_id, str(report.get("started_at") or utc_now_iso()),
                     str(report.get("completed_at") or ""),
                     _dumps(report.get("summary") or {}), str(source)))
                for entry, record in zip(report["records"], dict_records):
                    try:
                        _, stable_id, _ = normalize_intelligence_record(record)
                    except Exception:
                        skipped += len(entry.get("results") or [])
                        continue
                    cur.execute("SELECT 1 FROM organizations "
                                "WHERE identity_key=%s", (stable_id,))
                    if not cur.fetchone():
                        skipped += len(entry.get("results") or [])
                        continue
                    for result in entry.get("results") or []:
                        cur.execute(
                            "INSERT INTO verification_results(run_id, "
                            "identity_key, claim, status, method, verifier, "
                            "evidence, reasons, checked_at) "
                            "VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, "
                            "%s::jsonb, %s)",
                            (run_id, stable_id, str(result.get("claim")),
                             str(result.get("status")),
                             result.get("method"), result.get("verifier"),
                             _dumps(result.get("evidence") or []),
                             _dumps(result.get("reasons") or []),
                             str(result.get("checked_at") or "")))
                        stored += 1
                cur.execute(
                    "UPDATE verification_runs SET completed_at=%s "
                    "WHERE run_id=%s",
                    (str(report.get("completed_at") or utc_now_iso()),
                     run_id))
        return {"run_id": run_id, "stored": stored, "skipped": skipped}

    def get_verification(self, identity_key: str) -> dict | None:
        with self._lock:
            self._ensure_connection()
            cur = self._conn.cursor()
            cur.execute(
                "SELECT * FROM verification_runs WHERE run_id IN "
                "(SELECT DISTINCT run_id FROM verification_results "
                "WHERE identity_key=%s) ORDER BY started_at DESC",
                (identity_key,))
            runs = cur.fetchall()
            if not runs:
                return None
            cur.execute(
                "SELECT * FROM verification_results WHERE identity_key=%s "
                "ORDER BY checked_at DESC, result_id DESC", (identity_key,))
            results = cur.fetchall()
        return {
            "runs": [{
                "run_id": r["run_id"], "started_at": r["started_at"],
                "completed_at": r["completed_at"],
                "summary": _j(r["summary"], {}), "source": r["source"],
            } for r in runs],
            "results": [{
                "claim": r["claim"], "status": r["status"],
                "method": r["method"], "verifier": r["verifier"],
                "evidence": _j(r["evidence"], []),
                "reasons": _j(r["reasons"], []),
                "checked_at": r["checked_at"], "run_id": r["run_id"],
            } for r in results],
        }

    def get_ingestion_run(self, run_id: str) -> dict | None:
        with self._lock:
            self._ensure_connection()
            cur = self._conn.cursor()
            cur.execute("SELECT * FROM ingestion_runs WHERE run_id=%s",
                        (run_id,))
            row = cur.fetchone()
            if not row:
                return None
            cur.execute(
                "SELECT stage, error_kind, message, url FROM "
                "ingestion_failures WHERE run_id=%s ORDER BY failure_id",
                (run_id,))
            failures = cur.fetchall()
        return {
            "run_id": row["run_id"], "source": row["source"],
            "started_at": row["started_at"],
            "completed_at": row["completed_at"],
            "records_accepted": row["records_accepted"],
            "records_failed": row["records_failed"],
            "failures": [dict(f) for f in failures],
        }

    # -- Phase 11: automation discovery jobs ----------------------------------

    def record_discovery_job(self, report: dict) -> str:
        """Persist (upsert by run_id) one automation discovery job run.

        Upserting on the PRIMARY KEY ``run_id`` lets the async worker
        transition one row through queued -> running -> terminal without
        leaving duplicate ledger rows.

        Inside the spend guard, a reservation is never written on a
        connection other than the one holding the advisory lock: if that
        connection was lost or replaced, :class:`SpendLockLost` is raised and
        nothing is written (the run is refused).
        """
        with self._lock:
            self._ensure_connection()
            self._check_spend_lock()
            cur = self._conn.cursor()
            cur.execute(
                """
                INSERT INTO discovery_jobs (
                    run_id, organization_type, config, provider, status,
                    queries_run, candidates_found, records_ingested,
                    duplicates, failures, error_message, started_at,
                    completed_at
                ) VALUES (%s, %s, %s::jsonb, %s, %s, %s, %s, %s, %s, %s,
                          %s, %s, %s)
                ON CONFLICT (run_id) DO UPDATE SET
                    organization_type = EXCLUDED.organization_type,
                    config = EXCLUDED.config,
                    provider = EXCLUDED.provider,
                    status = EXCLUDED.status,
                    queries_run = EXCLUDED.queries_run,
                    candidates_found = EXCLUDED.candidates_found,
                    records_ingested = EXCLUDED.records_ingested,
                    duplicates = EXCLUDED.duplicates,
                    failures = EXCLUDED.failures,
                    error_message = EXCLUDED.error_message,
                    started_at = EXCLUDED.started_at,
                    completed_at = EXCLUDED.completed_at
                -- A reservation an admin settled is final: a late
                -- worker write never overwrites the verified count.
                WHERE discovery_jobs.status <> 'settled'
                """,
                (str(report["run_id"]),
                 str(report.get("organization_type") or "dj"),
                 _dumps(report.get("config") or {}),
                 report.get("provider"),
                 str(report.get("status") or "failed"),
                 int(report.get("queries_run") or 0),
                 int(report.get("candidates_found") or 0),
                 int(report.get("records_ingested") or 0),
                 int(report.get("duplicates") or 0),
                 int(report.get("failures") or 0),
                 report.get("error"),
                 str(report.get("started_at") or utc_now_iso()),
                 str(report.get("completed_at") or "")))
            self._conn.commit()
        return str(report["run_id"])

    def clone(self) -> "PostgresStorage":
        """An independent storage bound to the same database (own connection).

        Used by the background discovery worker so an in-flight job never
        holds the shared request-thread connection.
        """
        if not self._dsn:
            raise ValueError(
                "cannot clone connection-injected storage; a DSN is required")
        return PostgresStorage(dsn=self._dsn)

    def get_discovery_job(self, run_id: str) -> dict | None:
        """One stored automation discovery job run (or None)."""
        with self._lock:
            self._ensure_connection()
            cur = self._conn.cursor()
            cur.execute("SELECT * FROM discovery_jobs WHERE run_id=%s",
                        (run_id,))
            row = cur.fetchone()
            self._conn.commit()
        if not row:
            return None
        return {
            "run_id": row["run_id"],
            "organization_type": row["organization_type"],
            "config": _j(row["config"], {}),
            "provider": row["provider"],
            "status": row["status"],
            "queries_run": int(row["queries_run"]),
            "candidates_found": int(row["candidates_found"]),
            "records_ingested": int(row["records_ingested"]),
            "duplicates": int(row["duplicates"]),
            "failures": int(row["failures"]),
            "error": row["error_message"],
            "started_at": row["started_at"],
            "completed_at": row["completed_at"] or None,
        }

    def list_discovery_jobs(self, limit: int = 200) -> list[dict]:
        """Newest-first stored discovery job runs (read-only, for audit)."""
        with self._lock:
            self._ensure_connection()
            cur = self._conn.cursor()
            cur.execute(
                "SELECT * FROM discovery_jobs ORDER BY started_at DESC, "
                "run_id DESC LIMIT %s", (int(limit),))
            rows = cur.fetchall()
            self._conn.commit()
        return [{
            "run_id": row["run_id"],
            "organization_type": row["organization_type"],
            "provider": row["provider"],
            "status": row["status"],
            "queries_run": int(row["queries_run"]),
            "candidates_found": int(row["candidates_found"]),
            "records_ingested": int(row["records_ingested"]),
            "duplicates": int(row["duplicates"]),
            "failures": int(row["failures"]),
            "error": row["error_message"],
            "started_at": row["started_at"],
            "completed_at": row["completed_at"] or None,
        } for row in rows]

    def list_ingestion_runs(self, limit: int = 200) -> list[dict]:
        """Newest-first ingestion runs with their source (read-only, audit)."""
        with self._lock:
            self._ensure_connection()
            cur = self._conn.cursor()
            cur.execute(
                "SELECT run_id, source, started_at, completed_at, "
                "records_accepted, records_failed FROM ingestion_runs "
                "ORDER BY started_at DESC, run_id DESC LIMIT %s",
                (int(limit),))
            rows = cur.fetchall()
            self._conn.commit()
        return [dict(row) for row in rows]

    # -- submission assets + link accessibility (Phase 8) -----------------------

    @staticmethod
    def _track_from_row(row: dict) -> dict:
        return {
            "track_id": row["track_id"],
            "sha256": row["sha256"],
            "original_filename": row["original_filename"],
            "size_bytes": int(row["size_bytes"]),
            "content_type": row["content_type"],
            "status": row["status"],
            "reject_reason": row["reject_reason"],
            "notes": row["notes"],
            "title": row["title"],
            "artist_name": row["artist_name"],
            "genre": row["genre"],
            "listen_url": row["listen_url"],
            "song_story": row["song_story"],
            "owner_user_id": row["owner_user_id"],
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
        }

    def save_track(self, track: dict) -> dict:
        """Insert or update one track row (mirrors the SQLite repository).

        A mutable field ABSENT from *track* is carried forward from the
        existing row, so an identical-byte re-upload never wipes the
        operator's listening URL or song story; an explicitly-present
        ``None`` clears it. ``owner_user_id`` is set on first upload and
        preserved thereafter.
        """
        now = utc_now_iso()
        with self._lock:
            self._ensure_connection()
            with self._write_block():
                cur = self._conn.cursor()
                cur.execute("SELECT * FROM tracks WHERE track_id=%s",
                            (track["track_id"],))
                existing = cur.fetchone()

                def _keep(key):
                    if key in track:
                        return track[key]
                    return existing[key] if existing else None

                created = existing["created_at"] if existing \
                    else str(track.get("created_at") or now)
                cur.execute(
                    """
                    INSERT INTO tracks(track_id, sha256, original_filename,
                                       size_bytes, content_type, status,
                                       reject_reason, notes, title,
                                       artist_name, genre, listen_url,
                                       song_story, owner_user_id, created_at,
                                       updated_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT(track_id) DO UPDATE SET
                        original_filename=EXCLUDED.original_filename,
                        content_type=EXCLUDED.content_type,
                        status=EXCLUDED.status,
                        reject_reason=EXCLUDED.reject_reason,
                        notes=EXCLUDED.notes,
                        title=EXCLUDED.title,
                        artist_name=EXCLUDED.artist_name,
                        genre=EXCLUDED.genre,
                        listen_url=EXCLUDED.listen_url,
                        song_story=EXCLUDED.song_story,
                        owner_user_id=EXCLUDED.owner_user_id,
                        updated_at=EXCLUDED.updated_at
                    """,
                    (track["track_id"], track["sha256"],
                     track.get("original_filename"),
                     int(track["size_bytes"]),
                     track.get("content_type") or "audio/mpeg",
                     track["status"], track.get("reject_reason"),
                     track.get("notes"), _keep("title"), _keep("artist_name"),
                     _keep("genre"), _keep("listen_url"),
                     _keep("song_story"), _keep("owner_user_id"), created,
                     str(track.get("updated_at") or now)))
        return self.get_track(track["track_id"])

    def get_track(self, track_id: str,
                  owner_user_id: str | None = None) -> dict | None:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("SELECT * FROM tracks WHERE track_id=%s",
                        (track_id,))
            row = cur.fetchone()
        record = self._track_from_row(row) if row else None
        if record is not None and owner_user_id:
            owner = record.get("owner_user_id")
            if owner and owner != owner_user_id:
                return None
        return record

    def list_tracks(self, limit: int = 50, offset: int = 0,
                    status: str | None = None,
                    owner_user_id: str | None = None
                    ) -> tuple[list[dict], int]:
        clauses, params = [], []
        if status:
            clauses.append("status = %s")
            params.append(status)
        if owner_user_id:
            # This operator's records plus legacy/anonymous (owner NULL) rows.
            clauses.append("(owner_user_id = %s OR owner_user_id IS NULL)")
            params.append(owner_user_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            self._ensure_connection()
            cur = self._conn.cursor()
            cur.execute(f"SELECT COUNT(*) AS n FROM tracks {where}", params)
            total = int(cur.fetchone()["n"])
            cur.execute(
                f"SELECT * FROM tracks {where} "
                "ORDER BY created_at DESC, track_id LIMIT %s OFFSET %s",
                [*params, int(limit), int(offset)])
            rows = [self._track_from_row(r) for r in cur.fetchall()]
        return rows, total

    def delete_track(self, track_id: str) -> str | None:
        """Delete one stored asset RECORD; returns the deleted id or None.

        Only the database record is removed — never the uploaded file bytes
        in the asset store (the existing app defines no file-level removal).
        """
        with self._lock:
            self._ensure_connection()
            with self._write_block():
                cur = self._conn.cursor()
                cur.execute("DELETE FROM tracks WHERE track_id=%s", (track_id,))
        return track_id if cur.rowcount else None

    def record_link_check(self, identity_key: str, entry: dict) -> None:
        with self._lock:
            self._ensure_connection()
            with self._write_block():
                cur = self._conn.cursor()
                cur.execute(
                    "INSERT INTO submission_link_checks(identity_key, url, "
                    "target_kind, ok, status, error_kind, latency_ms, "
                    "checked_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                    (identity_key, entry["url"], entry["target_kind"],
                     bool(entry.get("ok")), entry.get("status"),
                     entry.get("error_kind"), entry.get("latency_ms"),
                     str(entry.get("checked_at") or utc_now_iso())))

    def get_link_checks(self, identity_key: str,
                        limit: int = 50) -> list[dict]:
        with self._lock:
            self._ensure_connection()
            cur = self._conn.cursor()
            cur.execute(
                "SELECT url, target_kind, ok, status, error_kind, "
                "latency_ms, checked_at FROM submission_link_checks "
                "WHERE identity_key=%s ORDER BY check_id DESC LIMIT %s",
                (identity_key, int(limit)))
            return [{
                "url": r["url"], "target_kind": r["target_kind"],
                "ok": bool(r["ok"]), "status": r["status"],
                "error_kind": r["error_kind"],
                "latency_ms": r["latency_ms"],
                "checked_at": r["checked_at"],
            } for r in cur.fetchall()]

    # -- outreach messages + attempts (Phase 9) --------------------------------

    @staticmethod
    def _outreach_from_row(row: dict) -> dict:
        """Keys identical to PersistenceService._outreach_from_row; JSONB
        columns arrive pre-decoded from psycopg, so _j keeps NULL as None."""
        return {
            "outreach_id": row["outreach_id"],
            "contact_uid": row["contact_uid"],
            "identity_key": row["identity_key"],
            "recipient_name": row["recipient_name"],
            "recipient_role": row["recipient_role"],
            "organization": row["organization"],
            "email": row["email"],
            "source_url": row["source_url"],
            "outreach_class": row["outreach_class"],
            "submission_url": row["submission_url"],
            "target_type": row.get("target_type") or "station",
            "track_id": row["track_id"],
            "track": _j(row["track"], None),
            "context": _j(row["context"], None),
            "subject": row["subject"],
            "message": row["message"],
            "from_email": row["from_email"],
            "sharing": _j(row["sharing"], None),
            "status": row["status"],
            "provider": row["provider"],
            "owner_user_id": row["owner_user_id"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def save_outreach(self, record: dict) -> dict:
        """Insert or overwrite one outreach message row."""
        now = utc_now_iso()
        with self._lock:
            self._ensure_connection()
            with self._write_block():
                cur = self._conn.cursor()
                cur.execute(
                    "SELECT * FROM outreach_messages "
                    "WHERE outreach_id=%s",
                    (record["outreach_id"],))
                existing = cur.fetchone()
                created = existing["created_at"] if existing \
                    else str(record.get("created_at") or now)
                owner = record["owner_user_id"] \
                    if "owner_user_id" in record \
                    else (existing["owner_user_id"] if existing else None)
                cur.execute(
                    """
                    INSERT INTO outreach_messages(
                        outreach_id, contact_uid, identity_key,
                        recipient_name, recipient_role, organization,
                        email, source_url, outreach_class, submission_url,
                        target_type, track_id, track, context,
                        subject, message, from_email, sharing,
                        status, provider, created_at, updated_at,
                        owner_user_id)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                            %s, %s, %s::jsonb, %s::jsonb, %s, %s, %s,
                            %s::jsonb, %s, %s, %s, %s, %s)
                    ON CONFLICT(outreach_id) DO UPDATE SET
                        contact_uid=EXCLUDED.contact_uid,
                        identity_key=EXCLUDED.identity_key,
                        recipient_name=EXCLUDED.recipient_name,
                        recipient_role=EXCLUDED.recipient_role,
                        organization=EXCLUDED.organization,
                        email=EXCLUDED.email,
                        source_url=EXCLUDED.source_url,
                        outreach_class=EXCLUDED.outreach_class,
                        submission_url=EXCLUDED.submission_url,
                        target_type=EXCLUDED.target_type,
                        track_id=EXCLUDED.track_id,
                        track=EXCLUDED.track,
                        context=EXCLUDED.context,
                        subject=EXCLUDED.subject,
                        message=EXCLUDED.message,
                        from_email=EXCLUDED.from_email,
                        sharing=EXCLUDED.sharing,
                        status=EXCLUDED.status,
                        provider=EXCLUDED.provider,
                        owner_user_id=EXCLUDED.owner_user_id,
                        updated_at=EXCLUDED.updated_at
                    """,
                    (record["outreach_id"], record.get("contact_uid"),
                     record.get("identity_key"), record.get("recipient_name"),
                     record.get("recipient_role"), record.get("organization"),
                     record["email"], record.get("source_url"),
                     record.get("outreach_class") or "email",
                     record.get("submission_url"),
                     record.get("target_type") or "station",
                     record.get("track_id"),
                     _dumps(record.get("track")),
                     _dumps(record.get("context")),
                     record.get("subject"), record.get("message"),
                     record.get("from_email"),
                     _dumps(record.get("sharing")),
                     record["status"], record.get("provider") or "local",
                     created, str(record.get("updated_at") or now), owner))
        return self.get_outreach(record["outreach_id"])

    def get_outreach(self, outreach_id: str,
                     owner_user_id: str | None = None) -> dict | None:
        with self._lock:
            self._ensure_connection()
            cur = self._conn.cursor()
            cur.execute(
                "SELECT * FROM outreach_messages WHERE outreach_id=%s",
                (outreach_id,))
            row = cur.fetchone()
        record = self._outreach_from_row(row) if row else None
        if record is not None and owner_user_id:
            owner = record.get("owner_user_id")
            if owner and owner != owner_user_id:
                return None
        return record

    def list_outreach(self, limit: int = 50, offset: int = 0,
                      status: str | None = None,
                      exclude_dev: bool = False,
                      owner_user_id: str | None = None
                      ) -> tuple[list[dict], int] | tuple[list[dict], int, int]:
        clauses, params = [], []
        if status:
            clauses.append("status = %s")
            params.append(status)
        if owner_user_id:
            clauses.append("(owner_user_id = %s OR owner_user_id IS NULL)")
            params.append(owner_user_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        if exclude_dev:
            dev_clause = "(" + _DEV_OUTREACH_FIXTURE_EXCLUSION_SQL + ")"
            dev_where = (f"WHERE {' AND '.join(clauses)} AND {dev_clause}"
                         if clauses else f"WHERE {dev_clause}")
            with self._lock:
                self._ensure_connection()
                cur = self._conn.cursor()
                cur.execute(
                    f"SELECT COUNT(*) AS n FROM outreach_messages {dev_where}",
                    params)
                visible_total = int(cur.fetchone()["n"])
                cur.execute(
                    f"SELECT COUNT(*) AS n FROM outreach_messages {where}",
                    params)
                full_total = int(cur.fetchone()["n"])
                cur.execute(
                    f"SELECT * FROM outreach_messages {dev_where} "
                    "ORDER BY created_at DESC, outreach_id LIMIT %s OFFSET %s",
                    [*params, int(limit), int(offset)])
                rows = [self._outreach_from_row(r) for r in cur.fetchall()]
            return rows, visible_total, full_total - visible_total
        with self._lock:
            self._ensure_connection()
            cur = self._conn.cursor()
            cur.execute(
                f"SELECT COUNT(*) AS n FROM outreach_messages {where}",
                params)
            total = int(cur.fetchone()["n"])
            cur.execute(
                f"SELECT * FROM outreach_messages {where} "
                "ORDER BY created_at DESC, outreach_id LIMIT %s OFFSET %s",
                [*params, int(limit), int(offset)])
            rows = [self._outreach_from_row(r) for r in cur.fetchall()]
        return rows, total

    def append_outreach_attempt(self, outreach_id: str,
                                attempt: dict) -> None:
        with self._lock:
            self._ensure_connection()
            with self._write_block():
                cur = self._conn.cursor()
                cur.execute(
                    "INSERT INTO outreach_attempts(outreach_id, event, "
                    "provider, \"at\", meta) VALUES (%s, %s, %s, %s, %s)",
                    (outreach_id, attempt["event"],
                     attempt.get("provider") or "local",
                     str(attempt.get("at") or utc_now_iso()),
                     _dumps(attempt.get("meta"))))

    def set_outreach_status(self, outreach_id: str, status: str,
                            at: str | None = None) -> None:
        with self._lock:
            self._ensure_connection()
            with self._write_block():
                cur = self._conn.cursor()
                cur.execute(
                    "UPDATE outreach_messages SET status=%s, updated_at=%s "
                    "WHERE outreach_id=%s",
                    (status, at or utc_now_iso(), outreach_id))

    def get_outreach_attempts(self, outreach_id: str) -> list[dict]:
        with self._lock:
            self._ensure_connection()
            cur = self._conn.cursor()
            cur.execute(
                "SELECT event, provider, \"at\" AS at, meta "
                "FROM outreach_attempts WHERE outreach_id=%s "
                "ORDER BY attempt_id ASC",
                (outreach_id,))
            rows = cur.fetchall()
        return [{
            "event": r["event"], "provider": r["provider"],
            "at": r["at"], "meta": _j(r["meta"], None),
        } for r in rows]

    def delete_outreach(self, outreach_id: str) -> str | None:
        """Delete one outreach record; returns the deleted id or None.

        The connected schema cascades the delete to the record's attempt
        history (``outreach_attempts`` → ``outreach_messages``); the raw
        station/contact data that produced the record is untouched.
        """
        with self._lock:
            self._ensure_connection()
            with self._write_block():
                cur = self._conn.cursor()
                cur.execute(
                    "DELETE FROM outreach_messages WHERE outreach_id=%s",
                    (outreach_id,))
        return outreach_id if cur.rowcount else None

    # -- Phase 4: DJ intelligence ---------------------------------------------

    def list_djs_audit(self, limit: int = 500, offset: int = 0) \
            -> tuple[list[dict], int]:
        """Return only columns required by the read-only discovery audit."""
        with self._guard() as conn:
            cur = conn.cursor()
            cur.execute("SELECT COUNT(*) AS n FROM djs")
            total = int(cur.fetchone()["n"])
            cur.execute(
                """SELECT dj_id, name, station_name, platform, first_stored_at,
                        COALESCE(verification::jsonb->'classification'->>'verdict','')
                            AS classification_verdict,
                        COALESCE(verification::jsonb->>'discovered_from','')
                            AS discovered_from,
                        COALESCE(verification::jsonb->>'fixture','false')
                            AS fixture,
                        (source_urls IS NOT NULL AND source_urls <> '[]'::jsonb)
                            AS has_source_urls
                   FROM djs
                  ORDER BY dj_id
                  LIMIT %s OFFSET %s""", (int(limit), int(offset)))
            rows = [{
                "dj_id": row["dj_id"], "name": row["name"],
                "station_name": row["station_name"],
                "platform": row["platform"],
                "source_urls": ["__present__"]
                    if row["has_source_urls"] else [],
                "verification": {
                    "classification": {"verdict": row["classification_verdict"]},
                    "discovered_from": row["discovered_from"],
                    "fixture": row["fixture"] == "true",
                },
                "first_stored_at": row["first_stored_at"],
            } for row in cur.fetchall()]
        return rows, total

    def audit_dj_visibility(self) -> tuple[int, int, int]:
        """Count the DJ audit listing buckets without sorting or selecting rows."""
        with self._guard() as conn:
            cur = conn.cursor()
            cur.execute(
                f"SELECT COUNT(*) AS n FROM djs WHERE "
                f"({_DEV_DJ_FIXTURE_EXCLUSION_SQL}) AND "
                f"NOT ({_DJ_REJECTED_SQL})")
            visible = int(cur.fetchone()["n"])
            cur.execute(
                f"SELECT COUNT(*) AS n FROM djs "
                f"WHERE NOT ({_DEV_DJ_FIXTURE_EXCLUSION_SQL})")
            fixtures = int(cur.fetchone()["n"])
            cur.execute(
                f"SELECT COUNT(*) AS n FROM djs WHERE {_DJ_REJECTED_SQL}")
            rejected = int(cur.fetchone()["n"])
        return visible, fixtures, rejected

    def list_djs(self, limit: int = 50, offset: int = 0,
                 q: str | None = None,
                 genre: str | None = None,
                 country: str | None = None,
                 location: str | None = None,
                 station: str | None = None,
                 dj_type: str | None = None,
                 platform: str | None = None,
                 has_contact: bool | None = None,
                 sort: str | None = None,
                 order: str | None = None,
                 exclude_dev: bool = False,
                 exclude_rejected: bool = False,
                 affiliation: str | None = None,
                 verification_status: str | None = None,
                 review_status: str | None = None,
                 source: str | None = None,
                 visibility=None
                 ) -> tuple[list[dict], int] | tuple[list[dict], int, int] \
                   | tuple[list[dict], int, int, int]:
        clauses, params = [], []

        # Entitlement scope (auth.entitlements): part of the BASE clauses, so
        # totals and every excluded-count are scoped to what the caller may see.
        _vis = scope_sql(visibility, "%s", "djs")
        if _vis is not None:
            clauses.append(_vis[0])
            params.extend(_vis[1])
        if q:
            clauses.append(
                "(lower(name) ILIKE lower(%s) "
                "OR lower(coalesce(stage_name,'')) ILIKE lower(%s) "
                "OR lower(coalesce(program,'')) ILIKE lower(%s) "
                "OR lower(coalesce(station_name,'')) ILIKE lower(%s))")
            like = f"%{q}%"
            params.extend([like, like, like, like])
        if genre:
            clauses.append("genres::text ILIKE %s")
            params.append(f"%{genre}%")
        if country:
            clauses.append("country = %s")
            params.append(country)
        if location:
            clauses.append(
                "(lower(coalesce(city,'')) ILIKE lower(%s) "
                "OR lower(coalesce(state_or_region,'')) ILIKE lower(%s))")
            like = f"%{location}%"
            params.extend([like, like])
        if station:
            # Station affiliation is optional metadata on an INDEPENDENT DJ
            # record — searching it never adds or implies radio-station links.
            clauses.append(
                "(lower(coalesce(station_key,'')) ILIKE lower(%s) "
                "OR lower(coalesce(station_name,'')) ILIKE lower(%s))")
            like = f"%{station}%"
            params.extend([like, like])
        if dj_type:
            clauses.append("lower(coalesce(role,'')) ILIKE lower(%s)")
            params.append(f"%{dj_type}%")
        if platform:
            clauses.append("lower(coalesce(platform,'')) ILIKE lower(%s)")
            params.append(f"%{platform}%")
        if affiliation:
            aff = str(affiliation).strip().lower().replace("-", "_")
            # Explicit semantics - do not infer independent from NULLs alone
            has_aff_subq = "EXISTS (SELECT 1 FROM dj_affiliations da WHERE da.dj_id = djs.dj_id)"
            has_confirmed_aff = "((" + has_aff_subq + ") OR (station_key IS NOT NULL AND station_key <> '') OR (station_name IS NOT NULL AND station_name <> ''))"
            v = "COALESCE(verification::jsonb, '{}'::jsonb)"
            # Affirmative independence evidence, TWO-VALUED: COALESCE(..., FALSE)
            # maps a missing/NULL JSON key to "no evidence", so NOT(...) is never
            # NULL. Without it, NOT(NULL) AND TRUE drops the row from ``unknown``.
            indep_evidence = (
                "COALESCE(("
                f"{v}->>'independence_status') = 'independent' OR ("
                f"{v}->>'independent') = 'true' OR ("
                f"{v}->>'affiliation') = 'independent', FALSE)")
            if aff in ("radio_affiliated", "radioaffiliated", "affiliated", "radio", "station", "station_affiliated"):
                clauses.append(has_confirmed_aff)
                clauses.append("NOT EXISTS (SELECT 1 FROM dj_affiliations da2 WHERE da2.dj_id = djs.dj_id GROUP BY da2.dj_id HAVING COUNT(*) >= 2)")
            elif aff in ("multiple", "multi", "multiple_stations"):
                clauses.append("EXISTS (SELECT 1 FROM dj_affiliations da2 WHERE da2.dj_id = djs.dj_id GROUP BY da2.dj_id HAVING COUNT(*) >= 2)")
            elif aff in ("independent", "indep", "solo", "unaffiliated"):
                clauses.append(indep_evidence + " AND NOT " + has_confirmed_aff)
            elif aff in ("unknown", "affiliation_unknown", "unconfirmed"):
                clauses.append("(NOT " + indep_evidence + ") AND NOT " + has_confirmed_aff)
            elif aff in ("needs_review", "needs review"):
                clauses.append("COALESCE(verification::jsonb->>'review_status','') ILIKE %s")
                params.append("%needs_review%")
            else:
                raise ValueError(f"Invalid affiliation filter: {affiliation}")
        if verification_status:
            vs = str(verification_status).strip().lower()
            # support aliases: verified/needs_verification/not_qualified
            if vs in ("verified", "verified_status"):
                clauses.append("(COALESCE(verification::jsonb->'classification'->>'verdict','') = 'qualified')")
            elif vs in ("needs_verification", "needs verification", "unverified"):
                clauses.append("(COALESCE(verification::jsonb->'classification'->>'verdict','') <> 'qualified' OR verification::jsonb->'classification' IS NULL)")
            elif vs in ("not_qualified", "rejected"):
                clauses.append("(COALESCE(verification::jsonb->'classification'->>'verdict','') = 'rejected')")
            else:
                # try both paths
                clauses.append("(COALESCE(verification::jsonb->'classification'->>'verdict','') ILIKE %s OR COALESCE(verification::jsonb->>'status','') ILIKE %s)")
                params.extend([f"%{verification_status}%", f"%{verification_status}%"])
        if review_status:
            rs = str(review_status).strip().lower()
            if rs in ("needs_review", "needs review", "review_required"):
                clauses.append("(COALESCE(verification::jsonb->>'review_status','') ILIKE %s OR COALESCE(verification::jsonb->'classification'->>'review_status','') ILIKE %s)")
                params.extend(["%needs_review%", "%needs_review%"])
            elif rs in ("reviewed", "done", "complete"):
                clauses.append("(COALESCE(verification::jsonb->>'review_status','') ILIKE %s OR COALESCE(verification::jsonb->'classification'->>'review_status','') ILIKE %s)")
                params.extend(["%reviewed%", "%reviewed%"])
            else:
                clauses.append("(COALESCE(verification::jsonb->>'review_status','') ILIKE %s OR COALESCE(verification::jsonb->'classification'->>'review_status','') ILIKE %s OR COALESCE(verification::jsonb->>'status','') ILIKE %s)")
                params.extend([f"%{review_status}%", f"%{review_status}%", f"%{review_status}%"])
        if source:
            clauses.append("COALESCE(verification::jsonb->>'discovered_from','') ILIKE %s")
            params.append(f"%{source}%")
        has_contact_sql = (
            "EXISTS (SELECT 1 FROM dj_channels c WHERE c.dj_id = djs.dj_id)")
        if has_contact is True:
            clauses.append(has_contact_sql)
        elif has_contact is False:
            clauses.append("NOT " + has_contact_sql)
        order_by = "lower(name), dj_id"
        if sort == "station":
            order_by = "lower(coalesce(station_name,'')), lower(name), dj_id"
        elif sort == "discovered":
            order_by = "discovered_at, dj_id"
        direction = "DESC" if order == "desc" else "ASC"
        order_clause = ", ".join(
            f"{col} {direction}" for col in order_by.split(", "))
        where = " AND ".join(clauses)
        where_sql = f"WHERE {where}" if where else ""
        visible_clauses = list(clauses)
        if exclude_dev:
            visible_clauses.append("(" + _DEV_DJ_FIXTURE_EXCLUSION_SQL + ")")
        if exclude_rejected:
            visible_clauses.append("NOT (" + _DJ_REJECTED_SQL + ")")
        visible_where = (
            "WHERE " + " AND ".join(visible_clauses)
            if visible_clauses else "")

        with self._guard() as conn:
            cur = conn.cursor()

            def _count_where(where_fragment: str) -> int:
                cur.execute(
                    f"SELECT COUNT(*) AS n FROM djs {where_fragment}", params)
                return int(cur.fetchone()["n"])

            full_total = _count_where(where_sql)
            visible_total = _count_where(visible_where)
            cur.execute(
                f"SELECT * FROM djs {visible_where} "
                f"ORDER BY {order_clause} LIMIT %s OFFSET %s",
                [*params, int(limit), int(offset)])
            rows = [_dj_from_row(r) for r in cur.fetchall()]
            dev_excluded = 0
            if exclude_dev:
                dev_where = (
                    f"WHERE {where} AND NOT ("
                    f"{_DEV_DJ_FIXTURE_EXCLUSION_SQL})"
                    if where
                    else f"WHERE NOT ({_DEV_DJ_FIXTURE_EXCLUSION_SQL})")
                dev_excluded = _count_where(dev_where)
            rejected_excluded = 0
            if exclude_rejected:
                rej_where = (
                    f"WHERE {where} AND {_DJ_REJECTED_SQL}"
                    if where else f"WHERE {_DJ_REJECTED_SQL}")
                rejected_excluded = _count_where(rej_where)
        self._decorate_dj_contact_flag(rows)
        if exclude_dev and exclude_rejected:
            return (rows, visible_total, int(dev_excluded or 0),
                    int(rejected_excluded or 0))
        if exclude_rejected:
            return rows, visible_total, int(rejected_excluded or 0)
        if exclude_dev:
            return rows, visible_total, int(dev_excluded or 0)
        return rows, visible_total

    def get_dj(self, dj_id: str) -> dict | None:
        with self._guard() as conn:
            cur = conn.cursor()
            cur.execute("SELECT * FROM djs WHERE dj_id=%s", (dj_id,))
            row = cur.fetchone()
        return _dj_from_row(row) if row else None

    def get_industry_target_channels(self, target_id: str) -> list[dict]:
        with self._guard() as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT channel, value, source_url, verified_at "
                "FROM industry_target_channels WHERE target_id=%s "
                "ORDER BY channel, value", (target_id,))
            return [{
                "channel": row["channel"],
                "value": row["value"],
                "source_url": row["source_url"],
                "verified_at": row["verified_at"],
            } for row in cur.fetchall()]

    def list_industry_targets(
        self, *, category: str | None = None, country: str | None = None,
        limit: int = 100, offset: int = 0, visibility=None,
        q: str | None = None, genre: str | None = None,
        platform: str | None = None, state_or_region: str | None = None,
        has_contact: bool | None = None,
    ) -> tuple[list[dict], int]:
        clauses: list[str] = []
        params: list[object] = []

        # Entitlement scope (auth.entitlements): part of the BASE clauses, so
        # totals and every excluded-count are scoped to what the caller may see.
        _vis = scope_sql(visibility, "%s", "industry_targets")
        if _vis is not None:
            clauses.append(_vis[0])
            params.extend(_vis[1])
        if category:
            clauses.append("category = %s")
            params.append(category.strip().lower())
        if country:
            clauses.append("UPPER(COALESCE(country, '')) = %s")
            params.append(country.strip().upper())
        from database.target_filters import industry_target_clauses
        extra, extra_params = industry_target_clauses(
            "%s", q=q, genre=genre, platform=platform,
            state_or_region=state_or_region, has_contact=has_contact)
        clauses += extra
        params += extra_params
        where_sql = " WHERE " + " AND ".join(clauses) if clauses else ""
        with self._guard() as conn:
            cur = conn.cursor()
            cur.execute(
                f"SELECT COUNT(*) AS n FROM industry_targets{where_sql}",
                params)
            total = int(cur.fetchone()["n"])
            cur.execute(
                f"SELECT * FROM industry_targets{where_sql} "
                "ORDER BY first_stored_at DESC, target_id ASC "
                "LIMIT %s OFFSET %s", [*params, int(limit), int(offset)])
            items = [_industry_target_from_row(row) for row in cur.fetchall()]
        return items, total

    def get_industry_target(self, target_id: str) -> dict | None:
        """One industry target by id (no visibility check: callers gate it)."""
        with self._guard() as conn:
            cur = conn.cursor()
            cur.execute("SELECT * FROM industry_targets WHERE target_id=%s",
                        (target_id,))
            row = cur.fetchone()
        return _industry_target_from_row(row) if row is not None else None

    def save_industry_target(
        self, record: dict, channels: list[dict] | None = None
    ) -> None:
        """Upsert one industry target and replace its source-backed channels."""
        now = utc_now_iso()
        channels = channels or []
        target_id = record["target_id"]
        with self._lock:
            self._ensure_connection()
            with self._write_block():
                cur = self._conn.cursor()
                cur.execute(
                    "SELECT first_stored_at FROM industry_targets "
                    "WHERE target_id=%s", (target_id,))
                existing = cur.fetchone()
                first_stored = existing["first_stored_at"] if existing else now
                cur.execute(
                    """
                    INSERT INTO industry_targets(
                        target_id, category, name, role, organization, platform,
                        country, state_or_region, city, genres, formats,
                        source_urls, verification, discovered_at,
                        last_observed_at, first_stored_at, last_stored_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s,
                            %s::jsonb, %s::jsonb, %s::jsonb, %s::jsonb,
                            %s, %s, %s, %s)
                    ON CONFLICT(target_id) DO UPDATE SET
                        category=EXCLUDED.category, name=EXCLUDED.name,
                        role=EXCLUDED.role, organization=EXCLUDED.organization,
                        platform=EXCLUDED.platform, country=EXCLUDED.country,
                        state_or_region=EXCLUDED.state_or_region,
                        city=EXCLUDED.city, genres=EXCLUDED.genres,
                        formats=EXCLUDED.formats, source_urls=EXCLUDED.source_urls,
                        verification=EXCLUDED.verification,
                        discovered_at=EXCLUDED.discovered_at,
                        last_observed_at=EXCLUDED.last_observed_at,
                        first_stored_at=EXCLUDED.first_stored_at,
                        last_stored_at=EXCLUDED.last_stored_at
                    """,
                    (target_id, record["category"], record["name"],
                     record.get("role"), record.get("organization"),
                     record.get("platform"),
                     (record.get("country") or "US").strip().upper(),
                     record.get("state_or_region"), record.get("city"),
                     _dumps(record.get("genres") or []),
                     _dumps(record.get("formats") or []),
                     _dumps(record.get("source_urls") or []),
                     _dumps(record.get("verification") or {}),
                     record.get("discovered_at") or now,
                     record.get("last_observed_at") or now,
                     first_stored, str(record.get("last_stored_at") or now)))
                cur.execute(
                    "DELETE FROM industry_target_channels WHERE target_id=%s",
                    (target_id,))
                for channel in channels:
                    value = (channel.get("value") or "").strip()
                    source_url = (channel.get("source_url") or "").strip()
                    if not value or not source_url:
                        continue
                    cur.execute(
                        "INSERT INTO industry_target_channels(" 
                        "target_id, channel, value, source_url, verified_at) "
                        "VALUES (%s, %s, %s, %s, %s)",
                        (target_id, channel.get("channel"), value, source_url,
                         channel.get("verified_at")))

    def delete_industry_target(self, target_id: str) -> str | None:
        with self._lock:
            self._ensure_connection()
            with self._write_block():
                cur = self._conn.cursor()
                cur.execute(
                    "DELETE FROM industry_targets WHERE target_id=%s", (target_id,))
        return target_id if cur.rowcount else None

    def get_dj_channels(self, dj_id: str) -> list[dict]:
        with self._guard() as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT channel, value, source_url, verified_at "
                "FROM dj_channels WHERE dj_id=%s "
                "ORDER BY channel, value", (dj_id,))
            return [_dj_channel_from_row(r) for r in cur.fetchall()]

    def _decorate_dj_contact_flag(self, djs: list[dict]) -> None:
        """Set ``has_contact`` on each list row (batched, read-path only)."""
        if not djs:
            return
        seen = [row["dj_id"] for row in djs]
        with self._guard() as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT DISTINCT dj_id FROM dj_channels "
                "WHERE dj_id = ANY(%s)", (seen,))
            contact_ids = {row["dj_id"] for row in cur.fetchall()}
        for row in djs:
            row["has_contact"] = row["dj_id"] in contact_ids

    def save_dj(self, record: dict, channels: list[dict] | None = None) -> None:
        now = utc_now_iso()
        channels = channels or []
        with self._lock:
            self._ensure_connection()
            with self._write_block():
                cur = self._conn.cursor()
                cur.execute(
                    "SELECT first_stored_at FROM djs WHERE dj_id=%s",
                    (record["dj_id"],))
                existing = cur.fetchone()
                first_stored = existing["first_stored_at"] if existing else now
                cur.execute(
                    """
                    INSERT INTO djs(
                        dj_id, name, stage_name, role, program, station_key,
                        station_name, platform, country, state_or_region, city,
                        genres, formats, source_urls, verification,
                        discovered_at, last_observed_at,
                        first_stored_at, last_stored_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                            %s::jsonb, %s::jsonb, %s::jsonb, %s::jsonb,
                            %s, %s, %s, %s)
                    ON CONFLICT(dj_id) DO UPDATE SET
                        name=EXCLUDED.name, stage_name=EXCLUDED.stage_name,
                        role=EXCLUDED.role, program=EXCLUDED.program,
                        station_key=EXCLUDED.station_key,
                        station_name=EXCLUDED.station_name,
                        platform=EXCLUDED.platform, country=EXCLUDED.country,
                        state_or_region=EXCLUDED.state_or_region,
                        city=EXCLUDED.city, genres=EXCLUDED.genres,
                        formats=EXCLUDED.formats,
                        source_urls=EXCLUDED.source_urls,
                        verification=EXCLUDED.verification,
                        discovered_at=EXCLUDED.discovered_at,
                        last_observed_at=EXCLUDED.last_observed_at,
                        first_stored_at=EXCLUDED.first_stored_at,
                        last_stored_at=EXCLUDED.last_stored_at
                    """,
                    (record["dj_id"], record.get("name"),
                     record.get("stage_name"), record.get("role"),
                     record.get("program"), record.get("station_key"),
                     record.get("station_name"), record.get("platform"),
                     record.get("country"), record.get("state_or_region"),
                     record.get("city"), _dumps(record.get("genres") or []),
                     _dumps(record.get("formats") or []),
                     _dumps(record.get("source_urls") or []),
                     _dumps(record.get("verification")),
                     record.get("discovered_at") or now,
                     record.get("last_observed_at") or now,
                     first_stored, str(record.get("last_stored_at") or now)))
                cur.execute(
                    "DELETE FROM dj_channels WHERE dj_id=%s",
                    (record["dj_id"],))
                for ch in channels:
                    cur.execute(
                        "INSERT INTO dj_channels(dj_id, channel, value, "
                        "source_url, verified_at) VALUES (%s, %s, %s, %s, %s)",
                        (record["dj_id"], ch.get("channel"),
                         ch.get("value"), ch.get("source_url"),
                         ch.get("verified_at")))

    def delete_dj(self, dj_id: str) -> str | None:
        with self._lock:
            self._ensure_connection()
            with self._write_block():
                cur = self._conn.cursor()
                cur.execute("DELETE FROM djs WHERE dj_id=%s", (dj_id,))
        return dj_id if cur.rowcount else None

    def update_dj_verification(self, dj_id: str, verification: dict) -> bool:
        """Replace one DJ's ``verification`` JSON; touch ``last_stored_at``.

        Narrow update used by data cleanup to persist classification
        verdicts — no other DJ column is touched. Returns False for an
        unknown dj_id.
        """
        with self._lock:
            self._ensure_connection()
            cur = self._conn.cursor()
            cur.execute(
                "UPDATE djs SET verification=%s::jsonb, last_stored_at=%s "
                "WHERE dj_id=%s",
                (_dumps(verification), utc_now_iso(), dj_id))
            self._conn.commit()
            return cur.rowcount > 0

    def update_station_qualification(self, identity_key: str,
                                     qualification: dict | None) -> bool:
        """Persist (or clear) one station's post-fetch qualification verdict.

        Adds ``qualification`` onto (or removes it from) the stored
        ``raw_metadata`` JSON, keeping every other stored fact, and touches
        ``last_stored_at``. Rows are flagged, never deleted. Returns False
        for an unknown identity_key.
        """
        with self._lock:
            self._ensure_connection()
            cur = self._conn.cursor()
            cur.execute(
                "SELECT raw_metadata FROM organizations "
                "WHERE identity_key=%s",
                (identity_key,))
            row = cur.fetchone()
            if row is None:
                return False
            meta = _j(row["raw_metadata"], {})
            if qualification is None:
                meta.pop("qualification", None)
            else:
                meta["qualification"] = qualification
            cur.execute(
                "UPDATE organizations SET raw_metadata=%s::jsonb, "
                "last_stored_at=%s WHERE identity_key=%s",
                (_dumps(meta), utc_now_iso(), identity_key))
            self._conn.commit()
            return cur.rowcount > 0

    def set_station_exclusion(self, identity_key: str,
                              exclusion: dict | None) -> bool:
        """Persist (or clear) one station's operator-audited exclusion.

        Writes ``raw_metadata.exclusion`` (keeping every other stored fact,
        including ``raw_metadata.qualification``) and touches
        ``last_stored_at``; ``None`` removes the key (reversal). Rows are
        flagged, never deleted, and no contact/submission/fetch/outreach row
        is touched. Returns False for an unknown identity_key.

        The marker is stored on its own rather than as a qualification
        verdict so requalification can neither overwrite nor undo it.
        """
        with self._lock:
            self._ensure_connection()
            cur = self._conn.cursor()
            cur.execute(
                "SELECT raw_metadata FROM organizations "
                "WHERE identity_key=%s",
                (identity_key,))
            row = cur.fetchone()
            if row is None:
                return False
            meta = _j(row["raw_metadata"], {})
            if exclusion is None:
                meta.pop("exclusion", None)
            else:
                meta["exclusion"] = exclusion
            cur.execute(
                "UPDATE organizations SET raw_metadata=%s::jsonb, "
                "last_stored_at=%s WHERE identity_key=%s",
                (_dumps(meta), utc_now_iso(), identity_key))
            self._conn.commit()
            return cur.rowcount > 0

    # -- Radio Station Intelligence v2 ---------------------------------------

    # Fixed key for the cross-process SerpAPI spend lock (pg_advisory_lock).
    _SPEND_LOCK_KEY = 0x4D49455350454E44 & 0x7FFFFFFFFFFFFFFF  # "MIESPEND"

    # Spend-lock state: the connection that holds the advisory lock and the
    # thread that took it (one guard at a time per process: LEDGER_LOCK).
    _spend_lock_conn = None
    _spend_lock_owner = None
    _SPEND_LOCK_POLL_MAX = 0.5

    def _check_spend_lock(self) -> None:
        """Raise SpendLockLost if THIS thread holds the spend lock but the
        connection that holds it is gone. Call with ``self._lock`` held."""
        if (self._spend_lock_conn is not None
                and self._spend_lock_owner == threading.get_ident()
                and self._conn is not self._spend_lock_conn):
            from discovery.spend import SpendLockLost
            raise SpendLockLost(
                "database connection holding the SerpAPI spend lock was "
                "lost; the reservation was not written and no provider call "
                "was made")

    @contextmanager
    def spend_ledger_lock(self, timeout_seconds: float = 10.0):
        """Session advisory lock serialising budget reserve-and-record
        across server processes that share this database.

        Bounded wait: ``pg_try_advisory_lock`` is polled (the coarse
        connection lock is released between polls, so other requests on this
        process keep working) until ``timeout_seconds``, then
        :class:`SpendLockTimeout`. If the connection is unavailable,
        :class:`SpendLockLost`. On exit the lock is released; if the holding
        connection died, the server already released it with the session.
        """
        from discovery.spend import SpendLockLost, SpendLockTimeout
        deadline = time.monotonic() + max(0.0, float(timeout_seconds))
        delay = 0.02
        while True:
            with self._lock:
                self._ensure_connection()
                if self._conn is None:
                    raise SpendLockLost(
                        "database connection unavailable; no SerpAPI "
                        "reservation was made")
                try:
                    cur = self._conn.cursor()
                    cur.execute("SELECT pg_try_advisory_lock(%s) AS got",
                                (self._SPEND_LOCK_KEY,))
                    row = cur.fetchone()
                    self._conn.commit()
                except Exception as exc:
                    self._recover_connection()
                    raise SpendLockLost(
                        "could not take the SerpAPI spend lock "
                        f"({type(exc).__name__}); no reservation was made"
                    ) from exc
                got = row["got"] if isinstance(row, dict) else row[0]
                if got:
                    self._spend_lock_conn = self._conn
                    self._spend_lock_owner = threading.get_ident()
                    break
            if time.monotonic() >= deadline:
                raise SpendLockTimeout(
                    f"SerpAPI spend lock busy for more than "
                    f"{timeout_seconds:g}s; no provider call was made "
                    "(retry later)")
            time.sleep(delay)
            delay = min(delay * 2, self._SPEND_LOCK_POLL_MAX)
        try:
            yield
        finally:
            with self._lock:
                held = self._spend_lock_conn
                self._spend_lock_conn = None
                self._spend_lock_owner = None
                if held is not None and held is self._conn:
                    try:
                        cur = self._conn.cursor()
                        cur.execute("SELECT pg_advisory_unlock(%s)",
                                    (self._SPEND_LOCK_KEY,))
                        self._conn.commit()
                    except Exception:
                        # Dropping the session releases the lock server-side.
                        self._recover_connection()

    def set_station_assessment(self, identity_key: str, assessment: dict,
                               status: str, assessed_at: str) -> bool:
        with self._lock:
            self._ensure_connection()
            cur = self._conn.cursor()
            cur.execute(
                "UPDATE organizations SET intelligence_assessment=%s::jsonb, "
                "assessment_status=%s, assessed_at=%s WHERE identity_key=%s",
                (_dumps(assessment), status, assessed_at, identity_key))
            self._conn.commit()
            return cur.rowcount > 0

    def set_station_meta_key(self, identity_key: str, key: str,
                             value: dict | None) -> bool:
        with self._lock:
            self._ensure_connection()
            cur = self._conn.cursor()
            cur.execute(
                "SELECT raw_metadata FROM organizations WHERE identity_key=%s",
                (identity_key,))
            row = cur.fetchone()
            if row is None:
                self._conn.commit()
                return False
            meta = _j(row["raw_metadata"], {})
            if not isinstance(meta, dict):
                meta = {}
            if value is None:
                meta.pop(key, None)
            else:
                meta[key] = value
            cur.execute(
                "UPDATE organizations SET raw_metadata=%s::jsonb, "
                "last_stored_at=%s WHERE identity_key=%s",
                (_dumps(meta), utc_now_iso(), identity_key))
            self._conn.commit()
            return cur.rowcount > 0

    def list_station_assessment_rows(self, limit: int = 5000) -> list[dict]:
        with self._guard() as conn:
            cur = conn.cursor()
            cur.execute("SELECT * FROM organizations ORDER BY identity_key "
                        "LIMIT %s", (int(limit),))
            rows = cur.fetchall()
        out = []
        for row in rows:
            data = _org_from_row(row)
            data["visibility_tier"] = row.get("visibility_tier")
            data["assigned_user_id"] = row.get("assigned_user_id")
            out.append(data)
        return out

    def record_serpapi_usage(self, row: dict) -> None:
        with self._lock:
            self._ensure_connection()
            cur = self._conn.cursor()
            cur.execute(
                "INSERT INTO serpapi_usage (usage_id, occurred_at, day, "
                "category, run_id, query_hash, rotation_cell, attempt, "
                "outcome, http_status, error_kind) VALUES "
                "(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (row["usage_id"], row["occurred_at"], row["day"],
                 row["category"], row.get("run_id"), row["query_hash"],
                 row.get("rotation_cell"), int(row.get("attempt") or 0),
                 row["outcome"], row.get("http_status"),
                 row.get("error_kind")))
            self._conn.commit()

    def serpapi_usage_summary(self, since_day: str) -> dict:
        from database.service import _usage_summary
        with self._guard() as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT day, category, outcome, COUNT(*) AS n "
                "FROM serpapi_usage WHERE day >= %s "
                "GROUP BY day, category, outcome ORDER BY day", (since_day,))
            rows = [dict(r) for r in cur.fetchall()]
        return _usage_summary(rows)

    def serpapi_cells_last_used(self) -> dict[str, str]:
        with self._guard() as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT rotation_cell, MAX(occurred_at) AS last "
                "FROM serpapi_usage WHERE rotation_cell IS NOT NULL "
                "GROUP BY rotation_cell")
            return {r["rotation_cell"]: r["last"] for r in cur.fetchall()}

    def get_serpapi_cache(self, cache_key: str, now_iso: str) -> dict | None:
        with self._guard() as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT * FROM serpapi_query_cache WHERE cache_key=%s "
                "AND expires_at > %s", (cache_key, now_iso))
            row = cur.fetchone()
        if not row:
            return None
        return {"cache_key": row["cache_key"], "query": row["query"],
                "params": _j(row["params"], {}),
                "results": _j(row["results"], []),
                "fetched_at": row["fetched_at"],
                "expires_at": row["expires_at"]}

    def put_serpapi_cache(self, entry: dict) -> None:
        with self._lock:
            self._ensure_connection()
            cur = self._conn.cursor()
            cur.execute(
                "INSERT INTO serpapi_query_cache (cache_key, query, params, "
                "results, fetched_at, expires_at) VALUES "
                "(%s, %s, %s::jsonb, %s::jsonb, %s, %s) "
                "ON CONFLICT (cache_key) DO UPDATE SET query=EXCLUDED.query, "
                "params=EXCLUDED.params, results=EXCLUDED.results, "
                "fetched_at=EXCLUDED.fetched_at, "
                "expires_at=EXCLUDED.expires_at",
                (entry["cache_key"], entry["query"], _dumps(entry["params"]),
                 _dumps(entry["results"]), entry["fetched_at"],
                 entry["expires_at"]))
            self._conn.commit()

    def set_station_overrides(self, identity_key: str,
                              overrides: dict | None) -> bool:
        """Persist (or clear) operator field overrides for one station.

        Column-for-column behavioural mirror of
        ``PersistenceService.set_station_overrides``: read-modify-write of
        ``raw_metadata.operator_overrides`` preserving every sibling fact
        (including ``exclusion`` and ``qualification``), ``None`` releases the
        lock and restores the snapshotted automated value, unknown identity
        returns False, ``last_stored_at`` is touched, and no
        contact/submission/fetch/outreach row is modified.

        Only ``OVERRIDABLE_FIELDS`` are accepted. No schema change and no
        migration: the map lives in the existing ``raw_metadata`` jsonb column.
        """
        now = utc_now_iso()
        with self._lock:
            self._ensure_connection()
            cur = self._conn.cursor()
            cur.execute(
                "SELECT * FROM organizations WHERE identity_key=%s",
                (identity_key,))
            row = cur.fetchone()
            if row is None:
                return False
            meta = _j(row["raw_metadata"], {})
            if not isinstance(meta, dict):
                meta = {}
            stored = meta.get(_OPERATOR_OVERRIDES_KEY)
            stored = dict(stored) if isinstance(stored, dict) else {}
            current = _org_from_row(row)

            def restore(field: str, entry: dict) -> None:
                """Release one lock, reinstating the snapshotted value."""
                previous = entry.get("previous")
                if field in _OVERRIDABLE_SCALARS:
                    cur.execute(
                        f"UPDATE organizations SET {field}=%s "
                        f"WHERE identity_key=%s",
                        (previous, identity_key))
                elif field in _OVERRIDABLE_LISTS:
                    cur.execute(
                        f"UPDATE organizations SET {field}=%s::jsonb "
                        f"WHERE identity_key=%s",
                        (_dumps(previous) if previous is not None else None,
                         identity_key))

            if overrides is None:
                for field, entry in list(stored.items()):
                    if isinstance(entry, dict) and entry.get("cleared_at") is None:
                        restore(field, entry)
                        entry["cleared_at"] = now
                        entry.pop("value", None)
                        entry.pop("mode", None)
                meta[_OPERATOR_OVERRIDES_KEY] = stored
            else:
                for field, value in overrides.items():
                    if field not in OVERRIDABLE_FIELDS:
                        continue
                    if value is None:
                        entry = stored.get(field)
                        if isinstance(entry, dict) \
                                and entry.get("cleared_at") is None:
                            restore(field, entry)
                            entry["cleared_at"] = now
                            entry.pop("value", None)
                            entry.pop("mode", None)
                        continue
                    if isinstance(value, dict) and "value" in value:
                        new_value = value["value"]
                        mode = value.get("mode")
                        actor = value.get("actor")
                    else:
                        new_value = value
                        mode = None
                        actor = None
                    prior = stored.get(field)
                    if isinstance(prior, dict) and prior.get("cleared_at") is None:
                        snapshot = prior.get("previous")
                        set_at = prior.get("set_at") or now
                    else:
                        snapshot = current.get(field)
                        set_at = now
                    entry = {"value": new_value, "set_at": set_at,
                             "cleared_at": None, "previous": snapshot}
                    if mode:
                        entry["mode"] = mode
                    elif field in _OVERRIDABLE_LISTS:
                        entry["mode"] = "replace"
                    if actor:
                        entry["actor"] = actor
                    stored[field] = entry
                    # The correction becomes the stored column value NOW, so
                    # every read path reports it immediately without waiting
                    # for a merge. Re-ingestion cannot undo it: the column is
                    # already the operator value and the lock holds it.
                    if field in _OVERRIDABLE_SCALARS:
                        cur.execute(
                            f"UPDATE organizations SET {field}=%s "
                            f"WHERE identity_key=%s",
                            (new_value, identity_key))
                    elif field in _OVERRIDABLE_LISTS:
                        cur.execute(
                            f"UPDATE organizations SET {field}=%s::jsonb "
                            f"WHERE identity_key=%s",
                            (_dumps(new_value), identity_key))
                meta[_OPERATOR_OVERRIDES_KEY] = stored

            cur.execute(
                "UPDATE organizations SET raw_metadata=%s::jsonb, "
                "last_stored_at=%s WHERE identity_key=%s",
                (_dumps(meta), now, identity_key))
            self._conn.commit()
            return cur.rowcount > 0

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.rollback()   # release any idle read transaction
            except Exception:
                pass
            self._conn.close()


def main(argv: list[str] | None = None,
         storage: "PostgresStorage | None" = None) -> int:
    """CLI twin of ``python -m database.service`` for PostgreSQL/Supabase.

    The DSN comes from --dsn or the MIE_PG_DSN environment variable. The
    optional *storage* parameter is an injection seam for offline tests
    (mirrors PostgresStorage(conn=...)); production callers never pass it.
    """
    parser = argparse.ArgumentParser(
        prog="python -m database.pg_store",
        description="Initialize the PostgreSQL/Supabase schema and/or "
                    "ingest produced intelligence JSON.")
    parser.add_argument(
        "--dsn", default=os.environ.get("MIE_PG_DSN"),
        help="PostgreSQL DSN (defaults to MIE_PG_DSN)")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init", help="apply pending migrations, then exit")
    ingest = sub.add_parser("ingest", help="ingest intelligence JSON")
    ingest.add_argument("input", help="path to enrichment output JSON")
    ingest.add_argument("--source", default="cli")
    ls = sub.add_parser("list", help="list stored organizations and contacts")
    ls.add_argument("--limit", type=int, default=50,
                    help="max organizations to show (default 50)")
    ls.add_argument("--contacts", action="store_true", default=False,
                    help="also list contacts per organization")
    args = parser.parse_args(argv)

    if storage is None:
        if not args.dsn:
            parser.error("--dsn or MIE_PG_DSN is required")
        storage = PostgresStorage(dsn=args.dsn)
    try:
        if args.command == "init":
            print(json.dumps({"database": "ready",
                              "schema_version": storage.version}))
            return 0
        if args.command == "list":
            rows, total = storage.list_stations(limit=args.limit)
            result = {"total": total, "stations": []}
            for row in rows:
                entry = {
                    "identity_key": row["identity_key"],
                    "name": row.get("name"),
                    "status": row.get("status"),
                    "country": row.get("country"),
                }
                if args.contacts:
                    entry["contacts"] = storage.get_station_contacts(
                        row["identity_key"])
                result["stations"].append(entry)
            print(json.dumps(result, indent=2, ensure_ascii=False))
            return 0
        records = load_records_file(args.input)
        report = storage.ingest_intelligence(records, source=args.source)
        print(json.dumps(report.to_dict(), indent=2, ensure_ascii=False))
        return 0 if report.records_failed == 0 else 1
    finally:
        storage.close()


if __name__ == "__main__":
    sys.exit(main())
