"""SQLite schema and versioned migrations for the Phase 4 storage boundary.

Deliberate scope: persist the intelligence ALREADY produced by the Phase 3
enrichment engine (RadioIntelligenceRecord dicts). This is the minimum clean
structure required for that — no speculative tables.

Design notes:

- SQLite (stdlib) keeps the zero-dependency policy; PostgreSQL/Supabase
  remains the documented future target (docs/data-model.md) and is NOT
  implemented here. The schema maps 1:1 onto it (TEXT/REAL/INTEGER only,
  JSON columns portable to JSONB).
- Station identity reuses enrichment.dedupe.identity_key() so storage-level
  deduplication matches discovery-level deduplication exactly:
      "domain:<registrable-domain>"  or  "namegeo:<slug>"
- FACT / INFERENCE / UNKNOWN are preserved structurally, never flattened:
  emails/phones keep their full Fact dicts; the submission payload keeps
  its inference-labeled methods bundle; absent evidence stays NULL.
- Deterministic upserts make repeated ingestion safe (idempotent).

Migration mechanism: ordered list applied inside a transaction; applied
version tracked via PRAGMA user_version. Simple, auditable, dependency-free.
"""

from __future__ import annotations

import sqlite3

SCHEMA_VERSION = 23

MIGRATIONS: list[tuple[int, str]] = [
    (1, """
CREATE TABLE IF NOT EXISTS stations (
    identity_key              TEXT PRIMARY KEY,   -- 'domain:x' | 'namegeo:y'
    identity_kind             TEXT NOT NULL,      -- 'domain' | 'namegeo'
    name                      TEXT NOT NULL,
    organization_type         TEXT,
    website                   TEXT,
    domain                    TEXT,
    country                   TEXT,
    state_or_region           TEXT,
    city                      TEXT,
    market_area               TEXT,
    station_type              TEXT,
    classification_confidence REAL,
    classification_evidence   TEXT,               -- JSON array
    formats                   TEXT,               -- JSON array
    genres                    TEXT,               -- JSON array
    genre_evidence            TEXT,               -- JSON object
    language                  TEXT,
    description               TEXT,
    social_urls               TEXT,               -- JSON object
    source_urls               TEXT,               -- JSON array
    discovered_at             TEXT,
    last_verified_at          TEXT,
    last_observed_at          TEXT,
    confidence_score          REAL,
    confidence_reasons        TEXT,               -- JSON array
    status                    TEXT,
    raw_metadata              TEXT,               -- JSON object
    first_stored_at           TEXT NOT NULL,
    last_stored_at            TEXT NOT NULL
);

-- Email Facts, one row per distinct value; the full Fact dict (provenance)
-- is stored verbatim so FACT metadata never degrades.
CREATE TABLE IF NOT EXISTS station_emails (
    identity_key TEXT NOT NULL REFERENCES stations(identity_key) ON DELETE CASCADE,
    value        TEXT NOT NULL,
    fact         TEXT NOT NULL,                 -- Fact dict JSON
    PRIMARY KEY (identity_key, value)
);

CREATE TABLE IF NOT EXISTS station_phones (
    identity_key TEXT NOT NULL REFERENCES stations(identity_key) ON DELETE CASCADE,
    value        TEXT NOT NULL,
    fact         TEXT NOT NULL,                 -- Fact dict JSON
    PRIMARY KEY (identity_key, value)
);

-- Contact identity is a content hash of the stable business fields, so the
-- engine's per-run UUIDs cannot create duplicates across ingestions.
CREATE TABLE IF NOT EXISTS contacts (
    contact_uid               TEXT PRIMARY KEY,  -- sha256(...)[:32]
    identity_key              TEXT NOT NULL REFERENCES stations(identity_key) ON DELETE CASCADE,
    engine_contact_id         TEXT,
    name                      TEXT,
    role                      TEXT,
    email                     TEXT,
    phone                     TEXT,
    source_url                TEXT,
    confidence_score          REAL,
    confidence_reasons        TEXT,              -- JSON array
    preferred_for_submissions INTEGER NOT NULL DEFAULT 0,
    verified_at               TEXT,
    provenance                TEXT,              -- JSON array
    first_stored_at           TEXT NOT NULL,
    last_stored_at            TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_contacts_station ON contacts(identity_key);

-- One submission path per station (1:1), stored verbatim as produced by the
-- intelligence engine — including its inference-labeled methods bundle.
CREATE TABLE IF NOT EXISTS submission_paths (
    identity_key    TEXT PRIMARY KEY REFERENCES stations(identity_key) ON DELETE CASCADE,
    payload         TEXT NOT NULL,             -- SubmissionPath.to_dict() JSON
    first_stored_at TEXT NOT NULL,
    last_stored_at  TEXT NOT NULL
);

-- Enrichment-time fetch outcomes per station; final state mirrors the last
-- ingestion for that station (delete-then-insert within one transaction).
CREATE TABLE IF NOT EXISTS source_fetches (
    fetch_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    identity_key TEXT NOT NULL REFERENCES stations(identity_key) ON DELETE CASCADE,
    url         TEXT NOT NULL,
    ok          INTEGER,
    status      INTEGER,
    error_kind  TEXT,
    fetched_at  TEXT
);
CREATE INDEX IF NOT EXISTS idx_fetches_station ON source_fetches(identity_key);

-- Ingestion audit ledger (mirrors EnrichmentResult + Failure).
CREATE TABLE IF NOT EXISTS ingestion_runs (
    run_id           TEXT PRIMARY KEY,
    source           TEXT NOT NULL,
    started_at       TEXT NOT NULL,
    completed_at     TEXT,
    records_accepted INTEGER,
    records_failed   INTEGER
);

CREATE TABLE IF NOT EXISTS ingestion_failures (
    failure_id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id     TEXT NOT NULL REFERENCES ingestion_runs(run_id),
    stage      TEXT,
    error_kind TEXT,
    message    TEXT,
    url        TEXT
);
"""),

    # Phase 6: append-only persistence for Phase 5 verification output.
    # Status vocabulary is the reconciled six-value contract
    # (docs/data-model.md): unverified|verified|failed|stale|
    # conflicting|unsupported. Results are INSERT-only history; a repeated
    # verification run appends new rows and never rewrites old ones.
    (2, """
CREATE TABLE IF NOT EXISTS verification_runs (
    run_id       TEXT PRIMARY KEY,
    started_at   TEXT NOT NULL,
    completed_at TEXT,
    summary      TEXT,               -- JSON object: counts per status
    source       TEXT
);

CREATE TABLE IF NOT EXISTS verification_results (
    result_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id       TEXT NOT NULL REFERENCES verification_runs(run_id) ON DELETE CASCADE,
    identity_key TEXT NOT NULL REFERENCES stations(identity_key) ON DELETE CASCADE,
    claim        TEXT NOT NULL,      -- verbatim from enrichment.verify output
    status       TEXT NOT NULL CHECK (status IN (
                     'unverified', 'verified', 'failed', 'stale',
                     'conflicting', 'unsupported')),
    method       TEXT,
    verifier     TEXT,
    evidence     TEXT,               -- JSON array (provenance preserved)
    reasons      TEXT,               -- JSON array
    checked_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_verification_station
    ON verification_results(identity_key);
"""),

    # Phase 8: music submission assets + submission-link accessibility.
    # tracks: content-addressed library entries. track_id is the OPAQUE
    # public asset identifier ('sha256:<hex>'); no filesystem paths are
    # ever persisted — the storage backend owns the key->location mapping.
    # Blobs themselves live outside the database and are immutable.
    (3, """
CREATE TABLE IF NOT EXISTS tracks (
    track_id          TEXT PRIMARY KEY,   -- 'sha256:<hex>' (opaque)
    sha256            TEXT NOT NULL UNIQUE,
    original_filename TEXT,
    size_bytes        INTEGER NOT NULL CHECK (size_bytes > 0),
    content_type      TEXT NOT NULL DEFAULT 'audio/mpeg',
    status            TEXT NOT NULL CHECK (status IN
                         ('ready', 'quarantined', 'archived')),
    reject_reason     TEXT,
    notes             TEXT,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);

-- Append-only accessibility history per checked URL; mirrors the
-- SourceFetchRecord vocabulary so failure kinds stay comparable.
CREATE TABLE IF NOT EXISTS submission_link_checks (
    check_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    identity_key TEXT NOT NULL REFERENCES stations(identity_key)
                 ON DELETE CASCADE,
    url          TEXT NOT NULL,
    target_kind  TEXT NOT NULL CHECK (target_kind IN
                    ('submission_url', 'instructions_page')),
    ok           INTEGER NOT NULL,
    status       INTEGER,
    error_kind   TEXT,
    latency_ms   INTEGER,
    checked_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_link_checks_station
    ON submission_link_checks(identity_key);
"""),

    # Phase 9: outreach messages + attempt ledger. A message row is the
    # operator's outreach draft/record; attempts append every delivery
    # handoff/event so history is traceable. Status is the explicit
    # vocabulary draft|opened_in_email|sent|failed and is NEVER set to
    # 'sent' merely because a mail client opened. track references are
    # stored by opaque track_id (a foreign key into tracks) but a message
    # may also carry freeform track metadata captured at compose time.
    (4, """
CREATE TABLE IF NOT EXISTS outreach_messages (
    outreach_id      TEXT PRIMARY KEY,   -- 'om_<hex>'
    contact_uid      TEXT,
    identity_key     TEXT,
    recipient_name   TEXT,
    recipient_role   TEXT,
    organization     TEXT,
    email            TEXT NOT NULL,
    source_url       TEXT,
    track_id         TEXT,
    track            TEXT,               -- JSON object (track metadata)
    context          TEXT,               -- JSON object (artist/track context)
    subject          TEXT,
    message          TEXT,
    from_email       TEXT,
    sharing          TEXT,               -- JSON object (sharing options)
    status           TEXT NOT NULL CHECK (status IN
                       ('draft', 'opened_in_email', 'sent', 'failed')),
    provider         TEXT NOT NULL DEFAULT 'local',
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_outreach_contact
    ON outreach_messages(contact_uid);
CREATE INDEX IF NOT EXISTS idx_outreach_status
    ON outreach_messages(status);

CREATE TABLE IF NOT EXISTS outreach_attempts (
    attempt_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    outreach_id   TEXT NOT NULL REFERENCES outreach_messages(outreach_id)
                  ON DELETE CASCADE,
    event         TEXT NOT NULL CHECK (event IN
                    ('opened_in_email', 'sent', 'failed')),
    provider      TEXT NOT NULL DEFAULT 'local',
    at            TEXT NOT NULL,
    meta          TEXT                -- JSON object
);
CREATE INDEX IF NOT EXISTS idx_outreach_attempts_msg
    ON outreach_attempts(outreach_id);
"""),
    (5, """
ALTER TABLE outreach_messages
    ADD COLUMN outreach_class TEXT NOT NULL DEFAULT 'email';
ALTER TABLE outreach_messages
    ADD COLUMN submission_url TEXT;
"""),

    # Stabilization 2026-09: adopt the canonical outreach lifecycle
    # ready -> sent -> responded -> follow_up -> closed (plus the honest
    # terminal 'failed'). Non-destructive: legacy values are REMAPPED in
    # place, never deleted ('draft' and 'opened_in_email' both become
    # 'ready'; the mail-client handoff nuance is preserved verbatim in the
    # attempts ledger, whose event vocabulary now covers the full set).
    # SQLite cannot alter a CHECK constraint, so both tables are rebuilt
    # with their full current shape (v4 columns + v5 additions) and a
    # relaxed constraint, then the data is copied verbatim modulo the
    # status/event remap.
    (6, """
PRAGMA foreign_keys=OFF;

CREATE TABLE outreach_attempts_v6 (
    attempt_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    outreach_id   TEXT NOT NULL REFERENCES outreach_messages(outreach_id)
                  ON DELETE CASCADE,
    event         TEXT NOT NULL CHECK (event IN
                    ('opened_in_email', 'sent', 'responded', 'follow_up',
                     'failed', 'closed')),
    provider      TEXT NOT NULL DEFAULT 'local',
    at            TEXT NOT NULL,
    meta          TEXT                -- JSON object
);
INSERT INTO outreach_attempts_v6
    (attempt_id, outreach_id, event, provider, at, meta)
    SELECT attempt_id, outreach_id, event, provider, at, meta
    FROM outreach_attempts;
DROP TABLE outreach_attempts;
ALTER TABLE outreach_attempts_v6 RENAME TO outreach_attempts;
CREATE INDEX IF NOT EXISTS idx_outreach_attempts_msg
    ON outreach_attempts(outreach_id);

CREATE TABLE outreach_messages_v6 (
    outreach_id      TEXT PRIMARY KEY,   -- 'om_<hex>'
    contact_uid      TEXT,
    identity_key     TEXT,
    recipient_name   TEXT,
    recipient_role   TEXT,
    organization     TEXT,
    email            TEXT NOT NULL,
    source_url       TEXT,
    track_id         TEXT,
    track            TEXT,               -- JSON object (track metadata)
    context          TEXT,               -- JSON object (artist/track context)
    subject          TEXT,
    message          TEXT,
    from_email       TEXT,
    sharing          TEXT,               -- JSON object (sharing options)
    status           TEXT NOT NULL CHECK (status IN
                       ('ready', 'sent', 'responded', 'follow_up',
                        'failed', 'closed')),
    provider         TEXT NOT NULL DEFAULT 'local',
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL,
    outreach_class   TEXT NOT NULL DEFAULT 'email',
    submission_url   TEXT
);
INSERT INTO outreach_messages_v6
    (outreach_id, contact_uid, identity_key, recipient_name, recipient_role,
     organization, email, source_url, track_id, track, context, subject,
     message, from_email, sharing, status, provider, created_at, updated_at,
     outreach_class, submission_url)
    SELECT outreach_id, contact_uid, identity_key, recipient_name,
           recipient_role, organization, email, source_url, track_id, track,
           context, subject, message, from_email, sharing,
           CASE status
               WHEN 'draft' THEN 'ready'
               WHEN 'opened_in_email' THEN 'ready'
               ELSE status
           END,
           provider, created_at, updated_at, outreach_class, submission_url
    FROM outreach_messages;
DROP TABLE outreach_messages;
ALTER TABLE outreach_messages_v6 RENAME TO outreach_messages;
CREATE INDEX IF NOT EXISTS idx_outreach_contact
    ON outreach_messages(contact_uid);
CREATE INDEX IF NOT EXISTS idx_outreach_status
    ON outreach_messages(status);

PRAGMA foreign_keys=ON;
"""),

    # Phase 4: DJ intelligence. DJs are discrete, source-backed outreach
    # subjects, independent of the station registry (station links are an
    # optional reference, never a required FK). Channels are per-fact rows
    # with provenance (source_url) so nothing is ever invented: a value is
    # stored only when observed. contact/submission routes distinguish a
    # verified direct DJ contact (email), an official submission route,
    # a generic contact route, and social routes — all presence-derived.
    # Fully additive: existing tables are untouched.
    (7, """
CREATE TABLE IF NOT EXISTS djs (
    dj_id            TEXT PRIMARY KEY,   -- 'dj_<24hex>' (opaque)
    name             TEXT NOT NULL,
    stage_name       TEXT,
    role             TEXT,
    program          TEXT,
    station_key      TEXT,               -- stations.identity_key when mapped
    station_name     TEXT,
    platform         TEXT,
    country          TEXT,
    state_or_region  TEXT,
    city             TEXT,
    genres           TEXT,               -- JSON array
    formats          TEXT,               -- JSON array
    source_urls      TEXT,               -- JSON array (provenance)
    verification     TEXT,               -- JSON object
    discovered_at    TEXT,
    last_observed_at TEXT,
    first_stored_at  TEXT NOT NULL,
    last_stored_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_djs_station ON djs(station_key);
CREATE INDEX IF NOT EXISTS idx_djs_country ON djs(country);
CREATE INDEX IF NOT EXISTS idx_djs_genres  ON djs(genres);

CREATE TABLE IF NOT EXISTS dj_channels (
    dj_id       TEXT NOT NULL REFERENCES djs(dj_id) ON DELETE CASCADE,
    channel     TEXT NOT NULL CHECK (channel IN
                  ('email', 'website', 'instagram', 'x', 'facebook',
                   'youtube', 'submission_email', 'submission_page',
                   'contact_page')),
    value       TEXT NOT NULL,
    source_url  TEXT NOT NULL,
    verified_at TEXT,
    PRIMARY KEY (dj_id, channel, value)
);
CREATE INDEX IF NOT EXISTS idx_dj_channels_dj ON dj_channels(dj_id);

-- Outreach targets now identify their kind so DJ outreach stays isolated
-- from station / opportunity history. Additive: existing rows default to
-- the historic behavior ('station').
ALTER TABLE outreach_messages
    ADD COLUMN target_type TEXT NOT NULL DEFAULT 'station';
"""),

    # Phase 11: automation discovery jobs. One row per scheduled/automation
    # discovery run so operators can answer WHEN a job ran, on what
    # configuration, through which provider, and with what outcome — without
    # re-deriving it from logs. Additive: no existing table is touched.
    (8, """
CREATE TABLE IF NOT EXISTS discovery_jobs (
    run_id             TEXT PRIMARY KEY,   -- 'job_<24hex>' (opaque)
    organization_type  TEXT NOT NULL,      -- 'dj' today; future target types
    config             TEXT NOT NULL,      -- JSON job configuration
    provider           TEXT,               -- 'serpapi_google' | 'djs_http_search:<host>' | ...
    status             TEXT NOT NULL,      -- queued | running | completed |
                                           -- completed_with_failures |
                                           -- not_configured | failed
    queries_run        INTEGER NOT NULL DEFAULT 0,
    candidates_found   INTEGER NOT NULL DEFAULT 0,
    records_ingested   INTEGER NOT NULL DEFAULT 0,
    duplicates         INTEGER NOT NULL DEFAULT 0,
    failures           INTEGER NOT NULL DEFAULT 0,
    error_message      TEXT,
    started_at         TEXT NOT NULL,
    completed_at       TEXT
);
CREATE INDEX IF NOT EXISTS idx_discovery_jobs_started
    ON discovery_jobs(started_at);
CREATE INDEX IF NOT EXISTS idx_discovery_jobs_org
    ON discovery_jobs(organization_type);
"""),

    # Auth + Google Gmail integration (minimal vertical slice)
    (9, """
CREATE TABLE IF NOT EXISTS users (
    user_id           TEXT PRIMARY KEY,
    email             TEXT UNIQUE NOT NULL,
    name              TEXT,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL,
    last_login_at     TEXT
);

CREATE TABLE IF NOT EXISTS user_google_accounts (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id           TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    google_id         TEXT UNIQUE,
    email             TEXT NOT NULL,
    picture           TEXT,
    access_token      TEXT,
    refresh_token     TEXT,
    token_expiry      TEXT,
    scopes            TEXT,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL,
    UNIQUE(user_id, email)
);
CREATE INDEX IF NOT EXISTS idx_uga_user ON user_google_accounts(user_id);

CREATE TABLE IF NOT EXISTS user_sessions (
    session_token     TEXT PRIMARY KEY,
    user_id           TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    created_at        TEXT NOT NULL,
    expires_at        TEXT NOT NULL,
    revoked_at        TEXT
);
CREATE INDEX IF NOT EXISTS idx_us_user ON user_sessions(user_id);
"""),

    # OAuth CSRF state for the Google connect flow. A row is minted by
    # /auth/google/start, embedded in the authorization URL, and consumed
    # once by /auth/google/callback (single-use, short-lived). ``state`` is
    # cryptographically random and only ever lives server-side; the callback
    # requires a match against this table, so a third party can never splice
    # an authorization code into another user's flow. ``user_id`` is the
    # logged-in operator who started the flow (NULL lets an anonymous
    # operator connect Gmail; the callback then creates their user + session).
    (10, """
CREATE TABLE IF NOT EXISTS oauth_state (
    state          TEXT PRIMARY KEY,
    user_id        TEXT REFERENCES users(user_id) ON DELETE CASCADE,
    created_at     TEXT NOT NULL,
    expires_at     TEXT NOT NULL,
    consumed_at    TEXT
);
CREATE INDEX IF NOT EXISTS idx_oauth_state_user
    ON oauth_state(user_id);
"""),

    # PKCE code verifier for the Google connect flow. google-auth-oauthlib
    # generates the verifier inside Flow.authorization_url() and puts the
    # matching challenge in the authorization URL; the token exchange in the
    # callback must replay the SAME verifier or Google answers
    # ``invalid_grant: Missing code verifier``. The verifier is bound to the
    # single-use ``state`` row (never a cookie), so it survives the redirect
    # identically for local HTTP and production HTTPS, and concurrent login
    # attempts each keep their own verifier.
    (11, """
ALTER TABLE oauth_state ADD COLUMN code_verifier TEXT;
"""),

    # Persistent official listening URL per release (My Music). The blob is
    # still content-addressed and opaque; this adds the ONE operator-owned
    # piece of presentation metadata the outreach handoff needs: where the
    # release can be heard. It is editable after upload and defaults to NULL,
    # so an unset link is honestly absent rather than invented at compose
    # time. Additive: no existing column or row is touched.
    (12, """
ALTER TABLE tracks ADD COLUMN listen_url TEXT;
"""),

    # Song story / creative brief per release, plus first-class ownership.
    # ``song_story`` is the operator's own account of the song (inspiration,
    # meaning, themes, audience) used as source material when composing
    # recipient-specific outreach; it is free text and defaults to NULL, so
    # the writer can honestly say no story was provided rather than invent
    # one. ``owner_user_id`` records which authenticated user uploaded the
    # release; it is NULL for legacy/anonymous uploads (shared, single-
    # operator behavior preserved) and is never exposed in the public track
    # projection. Additive: no existing column or row is touched.
    (13, """
ALTER TABLE tracks ADD COLUMN song_story TEXT;
ALTER TABLE tracks ADD COLUMN owner_user_id TEXT;
"""),

    # Release metadata (My Music). ``title`` and ``artist_name`` are the
    # operator-authored identity of a release; ``genre`` is an optional
    # classification. They let My Music create a release from metadata alone
    # (no binary upload) while the legacy content-addressed blob columns stay
    # intact for existing rows. All three default to NULL, so an existing
    # upload is honestly "untitled" rather than mislabeled, and the read path
    # falls back to the stored filename when no title was entered. Additive:
    # no existing column or row is touched.
    (14, """
ALTER TABLE tracks ADD COLUMN title TEXT;
ALTER TABLE tracks ADD COLUMN artist_name TEXT;
ALTER TABLE tracks ADD COLUMN genre TEXT;
"""),

    # First-class ownership for outreach records, mirroring ``tracks``
    # (schema v13). ``owner_user_id`` records which authenticated operator
    # created/sent the outreach; it is NULL for legacy/anonymous records, so
    # the historical shared single-operator behavior is preserved and those
    # rows stay visible to everyone. Additive: no existing column or row is
    # touched, and the value is never exposed in the public projection.
    (15, """
-- ensure outreach_messages exists (defensive)
CREATE TABLE IF NOT EXISTS outreach_messages (
    outreach_id TEXT PRIMARY KEY,
    track_id TEXT,
    dj_id TEXT,
    station_key TEXT,
    recipient TEXT NOT NULL,
    subject TEXT NOT NULL,
    message TEXT NOT NULL,
    from_email TEXT,
    sharing TEXT,
    status TEXT NOT NULL,
    provider TEXT NOT NULL DEFAULT 'local',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
ALTER TABLE outreach_messages ADD COLUMN owner_user_id TEXT;
CREATE INDEX IF NOT EXISTS idx_outreach_owner
    ON outreach_messages(owner_user_id);
"""),
    (16, """
CREATE TABLE IF NOT EXISTS dj_affiliations (
    aff_id TEXT PRIMARY KEY,
    dj_id TEXT NOT NULL REFERENCES djs(dj_id) ON DELETE CASCADE,
    station_key TEXT,
    station_name TEXT,
    role TEXT,
    source_url TEXT,
    verification_status TEXT NOT NULL DEFAULT 'unverified',
    evidence TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_dj_affil_dj ON dj_affiliations(dj_id);
CREATE INDEX IF NOT EXISTS idx_dj_affil_station ON dj_affiliations(station_key);
"""),
    # One-time OAuth sign-in handoff (mirror: postgres/0016). Holds a SHA-256
    # hash of the code, never the code or a session token. A row is removed by
    # the same statement that redeems it (DELETE ... RETURNING), so a replayed
    # or concurrent redemption from another process gets nothing.
    (17, """
CREATE TABLE IF NOT EXISTS oauth_handoff (
    code_hash  TEXT PRIMARY KEY,
    user_id    TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_oauth_handoff_expires
    ON oauth_handoff(expires_at);
"""),
    (18, """
CREATE TABLE IF NOT EXISTS industry_targets (
    target_id        TEXT PRIMARY KEY,
    category         TEXT NOT NULL CHECK (category IN (
                       'playlist_curator',
                       'music_blog',
                       'label_ar',
                       'festival_event',
                       'influencer_creator',
                       'other_target'
                     )),
    name             TEXT NOT NULL,
    role             TEXT,
    organization     TEXT,
    platform         TEXT,
    country          TEXT NOT NULL DEFAULT 'US',
    state_or_region  TEXT,
    city             TEXT,
    genres           TEXT,
    formats          TEXT,
    source_urls      TEXT,
    verification     TEXT,
    discovered_at    TEXT,
    last_observed_at TEXT,
    first_stored_at  TEXT NOT NULL,
    last_stored_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_industry_targets_category
    ON industry_targets(category);
CREATE INDEX IF NOT EXISTS idx_industry_targets_country
    ON industry_targets(country);

CREATE TABLE IF NOT EXISTS industry_target_channels (
    target_id   TEXT NOT NULL REFERENCES industry_targets(target_id) ON DELETE CASCADE,
    channel     TEXT NOT NULL CHECK (channel IN (
                  'email', 'website', 'instagram', 'x', 'facebook',
                  'youtube', 'spotify', 'submission_email', 'submission_page',
                  'contact_page')),
    value       TEXT NOT NULL,
    source_url  TEXT NOT NULL,
    verified_at TEXT,
    PRIMARY KEY (target_id, channel, value)
);
CREATE INDEX IF NOT EXISTS idx_industry_target_channels_target
    ON industry_target_channels(target_id);
"""),
    (19, """
CREATE TABLE IF NOT EXISTS users (
    user_id TEXT PRIMARY KEY,
    email TEXT UNIQUE NOT NULL,
    name TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_login_at TEXT
);
CREATE TABLE IF NOT EXISTS stations (
    identity_key TEXT PRIMARY KEY,
    name TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS djs (
    dj_id TEXT PRIMARY KEY,
    name TEXT NOT NULL
);
ALTER TABLE users ADD COLUMN is_admin INTEGER NOT NULL DEFAULT 0;
ALTER TABLE users ADD COLUMN plan TEXT NOT NULL DEFAULT 'free' CHECK (plan IN ('free','pro','label'));
ALTER TABLE users ADD COLUMN station_limit INTEGER NOT NULL DEFAULT 100;
ALTER TABLE users ADD COLUMN dj_limit INTEGER NOT NULL DEFAULT 100;
ALTER TABLE users ADD COLUMN industry_target_limit INTEGER NOT NULL DEFAULT 100;
ALTER TABLE stations ADD COLUMN visibility_tier TEXT NOT NULL DEFAULT 'vault_only' CHECK (visibility_tier IN ('vault_only','free_pool','pro_pool'));
ALTER TABLE stations ADD COLUMN assigned_user_id TEXT;
ALTER TABLE djs ADD COLUMN visibility_tier TEXT NOT NULL DEFAULT 'vault_only' CHECK (visibility_tier IN ('vault_only','free_pool','pro_pool'));
ALTER TABLE djs ADD COLUMN assigned_user_id TEXT;
ALTER TABLE industry_targets ADD COLUMN visibility_tier TEXT NOT NULL DEFAULT 'vault_only' CHECK (visibility_tier IN ('vault_only','free_pool','pro_pool'));
ALTER TABLE industry_targets ADD COLUMN assigned_user_id TEXT;
UPDATE stations SET visibility_tier='free_pool' WHERE rowid IN (SELECT rowid FROM stations ORDER BY rowid LIMIT 100);
UPDATE djs SET visibility_tier='free_pool' WHERE rowid IN (SELECT rowid FROM djs ORDER BY rowid LIMIT 100);
UPDATE industry_targets SET visibility_tier='free_pool' WHERE rowid IN (SELECT rowid FROM industry_targets ORDER BY rowid LIMIT 100);
UPDATE users SET is_admin=1, plan='label' WHERE LOWER(email)='mastermindscreativehq@gmail.com';
CREATE TABLE IF NOT EXISTS discovery_requests (
    request_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    user_email TEXT NOT NULL,
    category TEXT NOT NULL,
    genre TEXT,
    region TEXT,
    notes TEXT,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','approved','fulfilled','declined')),
    admin_notes TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_discovery_requests_user ON discovery_requests(user_id);
CREATE INDEX IF NOT EXISTS idx_discovery_requests_status ON discovery_requests(status);
"""),
    # Phase 1: every privileged action leaves an attributable trail.
    (20, """
CREATE TABLE IF NOT EXISTS admin_audit_log (
    audit_id     TEXT PRIMARY KEY,
    actor_id     TEXT,
    actor_email  TEXT,
    action       TEXT NOT NULL,
    target_type  TEXT,
    target_id    TEXT,
    before_state TEXT,
    after_state  TEXT,
    created_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_admin_audit_created ON admin_audit_log(created_at);
CREATE INDEX IF NOT EXISTS idx_admin_audit_action ON admin_audit_log(action);
"""),
    # Radio Station Intelligence v2: additive assessment columns, SerpAPI
    # attempt ledger and query cache (mirrors postgres 0022).
    (21, """
ALTER TABLE stations ADD COLUMN intelligence_assessment TEXT;
ALTER TABLE stations ADD COLUMN assessment_status TEXT;
ALTER TABLE stations ADD COLUMN assessed_at TEXT;
CREATE INDEX IF NOT EXISTS idx_stations_assessment_status
    ON stations(assessment_status);
CREATE TABLE IF NOT EXISTS serpapi_usage (
    usage_id      TEXT PRIMARY KEY,
    occurred_at   TEXT NOT NULL,
    day           TEXT NOT NULL,
    category      TEXT NOT NULL,
    run_id        TEXT,
    query_hash    TEXT NOT NULL,
    rotation_cell TEXT,
    attempt       INTEGER NOT NULL DEFAULT 0,
    outcome       TEXT NOT NULL CHECK (outcome IN
                      ('live_ok', 'live_error', 'retry', 'cache_hit')),
    http_status   INTEGER,
    error_kind    TEXT
);
CREATE INDEX IF NOT EXISTS idx_serpapi_usage_day ON serpapi_usage(day);
CREATE INDEX IF NOT EXISTS idx_serpapi_usage_cell ON serpapi_usage(rotation_cell);
CREATE TABLE IF NOT EXISTS serpapi_query_cache (
    cache_key   TEXT PRIMARY KEY,
    query       TEXT NOT NULL,
    params      TEXT NOT NULL,
    results     TEXT NOT NULL,
    fetched_at  TEXT NOT NULL,
    expires_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_serpapi_cache_expires ON serpapi_query_cache(expires_at);
"""),
    # Manual settlement of stale SerpAPI reservations (mirrors postgres
    # 0023). Append-only: UPDATE and DELETE are refused by triggers.
    (22, """
CREATE TABLE IF NOT EXISTS discovery_reservation_settlements (
    settlement_id      TEXT PRIMARY KEY,
    run_id             TEXT NOT NULL UNIQUE,
    organization_type  TEXT NOT NULL,
    prior_status       TEXT NOT NULL,
    started_at         TEXT NOT NULL,
    reserved_requests  INTEGER NOT NULL CHECK (reserved_requests >= 0),
    actual_requests    INTEGER NOT NULL CHECK (actual_requests >= 0
                           AND actual_requests <= reserved_requests),
    actor_id           TEXT,
    actor_email        TEXT NOT NULL CHECK (length(trim(actor_email)) > 0),
    reason             TEXT NOT NULL CHECK (length(trim(reason)) > 0),
    settled_at         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_reservation_settlements_settled
    ON discovery_reservation_settlements(settled_at);
-- Same definition as v8 (a no-op on any real database), so a partial
-- database that never had the ledger still migrates.
CREATE TABLE IF NOT EXISTS discovery_jobs (
    run_id             TEXT PRIMARY KEY,   -- 'job_<24hex>' (opaque)
    organization_type  TEXT NOT NULL,      -- 'dj' today; future target types
    config             TEXT NOT NULL,      -- JSON job configuration
    provider           TEXT,               -- 'serpapi_google' | 'djs_http_search:<host>' | ...
    status             TEXT NOT NULL,      -- queued | running | completed |
                                           -- completed_with_failures |
                                           -- not_configured | failed
    queries_run        INTEGER NOT NULL DEFAULT 0,
    candidates_found   INTEGER NOT NULL DEFAULT 0,
    records_ingested   INTEGER NOT NULL DEFAULT 0,
    duplicates         INTEGER NOT NULL DEFAULT 0,
    failures           INTEGER NOT NULL DEFAULT 0,
    error_message      TEXT,
    started_at         TEXT NOT NULL,
    completed_at       TEXT
);
CREATE INDEX IF NOT EXISTS idx_discovery_jobs_unfinished
    ON discovery_jobs(started_at)
    WHERE completed_at IS NULL OR completed_at = '';
CREATE INDEX IF NOT EXISTS idx_discovery_jobs_completed
    ON discovery_jobs(completed_at);
CREATE TRIGGER IF NOT EXISTS trg_reservation_settlements_no_update
    BEFORE UPDATE ON discovery_reservation_settlements
BEGIN
    SELECT RAISE(ABORT, 'discovery_reservation_settlements is append-only');
END;
CREATE TRIGGER IF NOT EXISTS trg_reservation_settlements_no_delete
    BEFORE DELETE ON discovery_reservation_settlements
BEGIN
    SELECT RAISE(ABORT, 'discovery_reservation_settlements is append-only');
END;
"""),
    # SerpAPI key cutovers (mirrors postgres 0024). Append-only; stores a
    # truncated one-way fingerprint, never the key.
    (23, """
CREATE TABLE IF NOT EXISTS serpapi_key_first_seen (
    key_fingerprint  TEXT PRIMARY KEY NOT NULL
                         CHECK (length(key_fingerprint) = 12 AND
                                key_fingerprint NOT GLOB '*[^0-9a-f]*'),
    first_seen_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS serpapi_key_cutovers (
    cutover_id              TEXT PRIMARY KEY,
    cutover_at              TEXT NOT NULL UNIQUE,
    key_fingerprint         TEXT NOT NULL UNIQUE
                                CHECK (length(key_fingerprint) = 12 AND
                                       key_fingerprint NOT GLOB '*[^0-9a-f]*'),
    account_searches_left   INTEGER NOT NULL CHECK (account_searches_left >= 0),
    account_plan_allowance  INTEGER,
    account_renewal_date    TEXT,
    account_checked_at      TEXT NOT NULL,
    actor_id                TEXT,
    actor_email             TEXT NOT NULL CHECK (length(trim(actor_email)) > 0),
    reason                  TEXT NOT NULL CHECK (length(trim(reason)) > 0),
    recorded_at             TEXT NOT NULL,
    key_first_seen_at       TEXT,
    late_reason             TEXT,
    CONSTRAINT serpapi_key_cutovers_late_needs_reason CHECK (
        (key_first_seen_at IS NOT NULL AND cutover_at <= key_first_seen_at)
        OR (late_reason IS NOT NULL AND length(trim(late_reason)) > 0))
);
CREATE TRIGGER IF NOT EXISTS trg_serpapi_key_first_seen_no_update
    BEFORE UPDATE ON serpapi_key_first_seen
BEGIN
    SELECT RAISE(ABORT, 'serpapi_key_first_seen is append-only');
END;
CREATE TRIGGER IF NOT EXISTS trg_serpapi_key_first_seen_no_delete
    BEFORE DELETE ON serpapi_key_first_seen
BEGIN
    SELECT RAISE(ABORT, 'serpapi_key_first_seen is append-only');
END;
CREATE TRIGGER IF NOT EXISTS trg_serpapi_key_cutovers_no_update
    BEFORE UPDATE ON serpapi_key_cutovers
BEGIN
    SELECT RAISE(ABORT, 'serpapi_key_cutovers is append-only');
END;
CREATE TRIGGER IF NOT EXISTS trg_serpapi_key_cutovers_no_delete
    BEFORE DELETE ON serpapi_key_cutovers
BEGIN
    SELECT RAISE(ABORT, 'serpapi_key_cutovers is append-only');
END;
"""),
]


def _apply_one_migration(conn: sqlite3.Connection, version: int, sql: str) -> None:
    """Apply one migration atomically.

    ``executescript()`` commits any open transaction before it runs and then
    executes each statement in autocommit mode, so a surrounding ``with conn:``
    cannot roll back a partially applied migration (a failure mid-way left the
    early DDL applied while ``user_version`` stayed behind). Instead the script,
    the version bump, and COMMIT run in one explicit transaction; any failure
    rolls the whole migration back.

    ``PRAGMA foreign_keys`` is a no-op inside a transaction, so table-rebuild
    migrations that switch it off must do so BEFORE ``BEGIN``.
    """
    turn_fk_off = "foreign_keys=off" in sql.lower().replace(" ", "")
    if turn_fk_off:
        conn.execute("PRAGMA foreign_keys=OFF")
    try:
        conn.executescript(
            "BEGIN IMMEDIATE;\n" + sql
            + f"\nPRAGMA user_version={int(version)};\nCOMMIT;")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.execute("PRAGMA foreign_keys=ON")


def apply_migrations(conn: sqlite3.Connection) -> int:
    """Bring *conn* up to SCHEMA_VERSION; returns the resulting version."""
    conn.execute("PRAGMA foreign_keys=ON")
    current = conn.execute("PRAGMA user_version").fetchone()[0]
    for version, sql in MIGRATIONS:
        if version <= current:
            continue
        _apply_one_migration(conn, version, sql)
    # Environment-provided admins are applied after DDL because SQLite SQL
    # cannot portably read process environment variables.
    from auth.admins import bootstrap_admin_emails
    admins = set(bootstrap_admin_emails())
    if admins:
        marks = ",".join("?" for _ in admins)
        conn.execute(f"UPDATE users SET is_admin=1, plan='label' WHERE LOWER(email) IN ({marks})", tuple(admins))
        conn.commit()
    return conn.execute("PRAGMA user_version").fetchone()[0]
