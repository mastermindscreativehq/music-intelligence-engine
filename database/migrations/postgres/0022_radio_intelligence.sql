-- 0022: Radio Station Intelligence v2 (additive only).
--
-- 1. organizations gains three NULLABLE assessment columns. Existing rows
--    keep every value; a NULL assessment means "not yet reassessed".
-- 2. serpapi_usage: one row per SerpAPI attempt made by radio runs
--    (live_ok / live_error / retry / cache_hit). Reporting only; spend
--    reservations still live in discovery_jobs.
-- 3. serpapi_query_cache: organic results keyed by a hash of the query and
--    geo parameters. The API key is never part of the key or the row.
--
-- New tables get RLS with no policy (deny by default for API roles), the
-- repo convention from 0020/0021. No existing table, row, policy or grant
-- is changed or removed. Safe to re-run.

ALTER TABLE organizations ADD COLUMN IF NOT EXISTS intelligence_assessment JSONB;
ALTER TABLE organizations ADD COLUMN IF NOT EXISTS assessment_status TEXT;
ALTER TABLE organizations ADD COLUMN IF NOT EXISTS assessed_at TEXT;
CREATE INDEX IF NOT EXISTS idx_organizations_assessment_status
    ON organizations(assessment_status);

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
    params      JSONB NOT NULL,
    results     JSONB NOT NULL,
    fetched_at  TEXT NOT NULL,
    expires_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_serpapi_cache_expires ON serpapi_query_cache(expires_at);

ALTER TABLE serpapi_usage ENABLE ROW LEVEL SECURITY;
ALTER TABLE serpapi_query_cache ENABLE ROW LEVEL SECURITY;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'anon') THEN
        REVOKE ALL ON TABLE serpapi_usage FROM anon;
        REVOKE ALL ON TABLE serpapi_query_cache FROM anon;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'authenticated') THEN
        REVOKE ALL ON TABLE serpapi_usage FROM authenticated;
        REVOKE ALL ON TABLE serpapi_query_cache FROM authenticated;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'service_role') THEN
        REVOKE ALL ON TABLE serpapi_usage FROM service_role;
        REVOKE ALL ON TABLE serpapi_query_cache FROM service_role;
    END IF;
END
$$;
