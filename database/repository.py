"""Backend-agnostic storage surface (Phase 6).

Both persistence implementations satisfy this protocol structurally:

- ``PersistenceService``   (SQLite, stdlib) — the Phase 4/5 reference
  implementation powering all offline tests and development.
- ``PostgresStorage``      (database/pg_store.py, psycopg) — the
  PostgreSQL/Supabase implementation; identical payloads, JSONB columns.

The contract: intelligence goes IN as ``RadioIntelligenceRecord`` dicts
(through the same validation gate), comes OUT as plain decoded dicts with
FACT provenance verbatim and INFERENCE labels intact. Neither backend is
allowed to reinterpret, promote, or drop evidence.

Operator auth (users, sessions, OAuth CSRF state, connected Google/Gmail
accounts) is a separate cross-backend surface: both storage classes also mix
in :class:`database.auth_store.AuthStoreMixin`, whose ``auth_*`` methods speak
one dialect-neutral SQL for SQLite and PostgreSQL alike.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable


@runtime_checkable
class IntelligenceRepository(Protocol):

    def ingest_intelligence(self, records: list[dict], *,
                            source: str = ...) -> object:
        """Idempotent upsert of validated intelligence records."""
        ...

    def list_stations(self, limit: int = ..., offset: int = ...,
                      q: str | None = ...,
                      status: str | None = ...,
                      genre: str | None = ...,
                      format_filter: str | None = ...,
                      country: str | None = ...,
                       min_confidence: float | None = ...,
                       exclude_dev: bool = ...,
                       exclude_quarantined: bool = ...,
                       station_type: str | None = ...,
                       category: str | None = ...,
                       qualification_status: str | None = ...,
                       review_status: str | None = ...,
                       visibility: object = ...,
                       ) -> tuple[list[dict], int] | tuple[list[dict], int, int] \
                            | tuple[list[dict], int, int, int]:
        """Filtered listing; returns (rows, total[, dev_excluded]).
        When ``exclude_quarantined`` is set, stations whose post-fetch hard
        gate verdict is ``needs_review``/``rejected`` are hidden (kept for
        review, disabled from outreach), as are stations carrying an active
        operator-audited ``raw_metadata.exclusion``. Nothing is ever deleted.
        ``visibility`` (an ``auth.entitlements.Scope``) restricts the rows AND
        every count to what one caller may see; omitted means unrestricted."""
        ...

    def get_station(self, identity_key: str) -> dict | None: ...
    def get_station_emails(self, identity_key: str) -> list[dict]: ...
    def get_station_phones(self, identity_key: str) -> list[dict]: ...
    def get_station_contacts(self, identity_key: str) -> list[dict]: ...
    def get_submission(self, identity_key: str) -> dict | None: ...
    def get_fetches(self, identity_key: str) -> list[dict]: ...

    def persist_verification(self, records: list[dict], report: dict, *,
                             source: str = ...) -> dict:
        """Append-only persistence of a verify_records() report."""
        ...

    def get_verification(self, identity_key: str) -> dict | None: ...
    def get_ingestion_run(self, run_id: str) -> dict | None: ...

    # -- Phase 11: automation discovery jobs -----------------------------------

    def record_discovery_job(self, report: dict) -> str:
        """Persist one automation discovery job run; returns its run_id.

        ``report`` is the same shape the discovery job endpoint returns so
        stored metadata and API responses stay in sync.
        """
        ...

    def clone(self):
        """A new independent storage bound to the same database.

        The background discovery worker runs on its own connection so an
        in-flight job never blocks polling status reads.
        """
        ...

    def get_discovery_job(self, run_id: str) -> dict | None:
        """One stored automation discovery job run (or None)."""
        ...

    def list_discovery_jobs_for_budget(self, *, started_since: str,
                                       completed_since: str,
                                       limit: int) -> list[dict]:
        """Ledger rows the SerpAPI budget needs: started since the scan date,
        every unfinished reservation, and rows finished since the window
        day (shared SQL in :class:`database.vault_store.VaultStoreMixin`)."""
        ...

    def list_unsettled_discovery_reservations(self, limit: int = 200
                                              ) -> list[dict]:
        """Unfinished reservations, oldest first."""
        ...

    def settle_discovery_reservation(self, run_id: str, *,
                                     actual_requests: int, reason: str,
                                     actor: dict,
                                     settled_at: str | None = None) -> dict:
        """Admin-only settlement with a verified count (append-only trail)."""
        ...

    def note_serpapi_key_first_seen(self, key_fingerprint: str, *,
                                    seen_at=None) -> None:
        """Remember when a backend first ran with this key (first call wins)."""
        ...

    def serpapi_key_first_seen(self, key_fingerprint: str) -> str | None: ...

    def list_serpapi_key_cutovers(self, limit: int = 50) -> list[dict]:
        """Recorded SerpAPI key rotations, newest first (append-only)."""
        ...

    def latest_serpapi_key_cutover(self) -> dict | None: ...

    def record_serpapi_key_cutover(self, *, cutover_at, key_fingerprint: str,
                                   searches_left: int,
                                   plan_allowance: int | None,
                                   renewal_date: str | None, checked_at: str,
                                   reason: str, actor: dict,
                                   late_reason: str | None = None) -> dict:
        """Admin-only record of one key rotation; never holds the key."""
        ...

    # -- Phase 8: submission assets + link accessibility ----------------------

    def save_track(self, track: dict) -> dict:
        """Insert or update a track row; returns the stored projection.

        ``track_id`` ('sha256:<hex>') is the only asset identifier; no
        filesystem paths cross this boundary. ``listen_url`` (official
        listening URL) and ``song_story`` (operator's creative brief) are
        operator-owned presentation fields, mutable alongside
        status/reject_reason/notes. A mutable field ABSENT from the input is
        carried forward from the existing row (an identical-byte re-upload
        never wipes them); an explicit ``None`` clears it. ``owner_user_id``
        is set on first upload when authenticated and preserved thereafter;
        it is internal and never part of the public projection.
        """
        ...

    def get_track(self, track_id: str,
                  owner_user_id: str | None = ...) -> dict | None: ...
    def delete_track(self, track_id: str) -> str | None:
        """Delete one stored asset record; returns the deleted id or None.

        Only the database record is removed — never the uploaded file bytes
        in the asset store (the existing app defines no file-level removal).
        """
        ...
    def list_tracks(self, limit: int = ..., offset: int = ...,
                    status: str | None = ...,
                    owner_user_id: str | None = ...) -> tuple[list[dict], int]:
        """Listing; returns (rows, total), newest first."""
        ...

    def record_link_check(self, identity_key: str, entry: dict) -> None:
        """Append one accessibility check row (never rewrites history)."""
        ...

    def get_link_checks(self, identity_key: str,
                        limit: int = ...) -> list[dict]:
        """Most recent checks first."""
        ...

    # -- Phase 9: outreach records + attempt ledger ---------------------------

    def save_outreach(self, record: dict) -> dict:
        """Insert or overwrite one outreach message row.

        ``record`` may carry ``owner_user_id`` for the authenticated creator;
        it is NULL for legacy/anonymous records.
        """
        ...

    def get_outreach(self, outreach_id: str,
                     owner_user_id: str | None = ...) -> dict | None:
        """Fetch one record; when ``owner_user_id`` is given, a record owned
        by a DIFFERENT user is treated as absent (legacy NULL rows remain
        visible to all).
        """
        ...

    def delete_outreach(self, outreach_id: str) -> str | None:
        """Delete one outreach record; returns the deleted id or None.

        Any attempt history for the record is removed with it; the raw
        station/contact data that produced the record is untouched.
        """
        ...

    def list_outreach(self, limit: int = ..., offset: int = ...,
                      status: str | None = ...,
                      exclude_dev: bool = ...,
                      owner_user_id: str | None = ...) \
            -> tuple[list[dict], int]:
        """Listing; returns (rows, total), newest first.

        With ``owner_user_id`` the listing shows that operator's records plus
        legacy/anonymous rows (owner NULL). With ``exclude_dev`` the tuple
        becomes ``(rows, visible_total, dev_fixtures_excluded)``.
        """
        ...

    def append_outreach_attempt(self, outreach_id: str,
                                attempt: dict) -> None:
        """Append one traceable delivery event (never rewrites history)."""
        ...

    def set_outreach_status(self, outreach_id: str, status: str,
                            at: str | None = ...) -> None:
        """Advance a message's status with an explicit timestamp."""
        ...

    def get_outreach_attempts(self, outreach_id: str) -> list[dict]:
        """All recorded events for a message, oldest first."""
        ...

    # -- Phase 4: DJ intelligence ---------------------------------------------

    def list_djs(self, limit: int = ..., offset: int = ...,
                 q: str | None = ..., genre: str | None = ...,
                 country: str | None = ..., location: str | None = ...,
                 station: str | None = ..., dj_type: str | None = ...,
                 platform: str | None = ...,
                 has_contact: bool | None = ...,
                 sort: str | None = ...,
                 order: str | None = ...,
                  affiliation: str | None = ...,
                  verification_status: str | None = ...,
                  review_status: str | None = ...,
                  source: str | None = ...,
                  exclude_dev: bool = ...,
                  exclude_rejected: bool = ...,
                  visibility: object = ...) \
            -> tuple[list[dict], int, int, int]:
        """Filtered DJ listing; returns (rows, total), default order by name.

        With ``exclude_dev`` the tuple becomes
        ``(rows, visible_total, dev_fixtures_excluded)``; with
        ``exclude_rejected`` also set it becomes
        ``(rows, visible_total, dev_fixtures_excluded,
        rejected_excluded)``. ``rejected_excluded`` counts rows whose
        ``verification.classification.verdict`` is ``rejected`` (NOT a DJ) —
        they never surface in the normal listing.

        ``station`` matches the optional station AFFILIATION metadata only;
        ``has_contact`` requires/excludes profiles with at least one stored
        channel; rows include the read-path ``has_contact`` flag.
        """
        ...

    def update_dj_verification(self, dj_id: str, verification: dict) -> bool:
        """Replace one DJ's ``verification`` JSON (touch ``last_stored_at``).

        Used by data cleanup to persist classification verdicts without
        touching any other DJ column. Returns True when the row existed.
        """
        ...

    def get_dj(self, dj_id: str) -> dict | None:
        """One DJ row (JSON columns decoded) or None."""
        ...

    def update_station_qualification(self, identity_key: str,
                                     qualification: dict | None) -> bool:
        """Persist (or clear) one station's post-fetch qualification verdict.

Writes ``raw_metadata.qualification`` (keeping every other stored
        fact) and touches ``last_stored_at``; ``None`` removes the key
        (cleanup reversal). Rows are flagged — never deleted. Returns True
        when the row existed.
        """
        ...

    def set_station_exclusion(self, identity_key: str,
                              exclusion: dict | None) -> bool:
        """Persist (or clear) one station's operator-audited exclusion.

        Writes ``raw_metadata.exclusion`` (keeping every other stored fact,
        including ``raw_metadata.qualification``) and touches
        ``last_stored_at``; ``None`` removes the key (reversal). The marker
        is stored separately from ``qualification`` so requalification can
        neither overwrite nor undo it. Rows are flagged — never deleted, and
        no contact/submission/fetch/outreach row is touched. Returns True
        when the row existed.
        """
        ...

    def set_station_overrides(self, identity_key: str,
                              overrides: dict | None) -> bool:
        """Persist (or clear) operator field overrides for one station.

        Writes ``raw_metadata.operator_overrides`` (keeping every other stored
        fact, including ``exclusion`` and ``qualification``) and touches
        ``last_stored_at``. Each entry stores structured metadata only —
        ``value``, ``mode`` for lists, optional ``actor``, ``set_at``,
        ``cleared_at``, and ``previous`` (the automated value snapshotted at
        override time so releasing the lock restores it). There is no
        free-form note field: station_detail publishes raw_metadata verbatim.

        Only ``OVERRIDABLE_FIELDS`` are accepted; engine telemetry
        (confidence, timestamps, evidence) can never be pinned. ``None`` for a
        field clears that override and reinstates the snapshot; ``None`` for
        the whole argument clears every override. Rows are flagged — never
        deleted, and no contact/submission/fetch/outreach row is touched.
        Returns True when the row existed.

        Independent of ``set_station_exclusion``: exclusion controls listing
        and selection visibility, overrides control which field values win.
        """
        ...

    def get_dj_channels(self, dj_id: str) -> list[dict]:
        """Source-backed channels for one DJ, grouped by channel name."""
        ...

    def save_dj(self, record: dict, channels: list[dict] | None = ...) -> None:
        """Upsert one DJ row and replace its channel rows (transactional)."""
        ...

    def delete_dj(self, dj_id: str) -> str | None:
        """Delete one DJ (channels cascade); returns the id or None.

        Outreach records created for the DJ are preserved (target_type dj).
        """
        ...

    def close(self) -> None: ...
