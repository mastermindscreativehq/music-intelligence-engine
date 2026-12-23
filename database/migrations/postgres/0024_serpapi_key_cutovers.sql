-- 0024: SerpAPI key cutovers (append-only trail).
--
-- When the SerpAPI key is rotated, usage that FINISHED before the rotation
-- belongs to the old key. An administrator records the rotation here once:
-- when it happened, who authorized it, why, and what SerpAPI's own Account
-- API said the new key had left. The budget (discovery/serpapi_budget.py)
-- then stops counting that older finished usage against the new key.
-- discovery_jobs is never changed.
--
-- serpapi_key_first_seen holds, once per key, when a backend first started
-- with it: the evidence of when the key went live. A cutover timed later than
-- that (or with no such evidence) would leave some of the new key's own usage
-- uncounted, so it needs a separate, recorded late_reason.
--
-- The API key itself is NEVER stored: key_fingerprint is the first 12 hex
-- characters of its SHA-256, and the CHECK makes a full key impossible here.
--
-- Additive and safe to re-run. Same hardening as 0021-0023: RLS enabled (not
-- forced), API roles hold nothing, UPDATE/DELETE/TRUNCATE refused.

CREATE TABLE IF NOT EXISTS serpapi_key_first_seen (
    key_fingerprint  TEXT PRIMARY KEY CHECK (key_fingerprint ~ '^[0-9a-f]{12}$'),
    first_seen_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS serpapi_key_cutovers (
    cutover_id              TEXT PRIMARY KEY,
    cutover_at              TEXT NOT NULL UNIQUE,
    key_fingerprint         TEXT NOT NULL UNIQUE
                                CHECK (key_fingerprint ~ '^[0-9a-f]{12}$'),
    account_searches_left   INTEGER NOT NULL CHECK (account_searches_left >= 0),
    account_plan_allowance  INTEGER,
    account_renewal_date    TEXT,
    account_checked_at      TEXT NOT NULL,
    actor_id                TEXT,
    actor_email             TEXT NOT NULL CHECK (length(btrim(actor_email)) > 0),
    reason                  TEXT NOT NULL CHECK (length(btrim(reason)) > 0),
    recorded_at             TEXT NOT NULL,
    key_first_seen_at       TEXT,
    late_reason             TEXT,
    -- Both times are fixed-width UTC text, so "C" order is time order.
    CONSTRAINT serpapi_key_cutovers_late_needs_reason CHECK (
        (key_first_seen_at IS NOT NULL
             AND cutover_at COLLATE "C" <= key_first_seen_at COLLATE "C")
        OR (late_reason IS NOT NULL AND length(btrim(late_reason)) > 0))
);

CREATE OR REPLACE FUNCTION mie_serpapi_key_cutovers_append_only()
RETURNS trigger LANGUAGE plpgsql AS $fn$
BEGIN
    RAISE EXCEPTION '% is append-only (% refused)', TG_TABLE_NAME, TG_OP
        USING ERRCODE = 'insufficient_privilege';
END
$fn$;

DROP TRIGGER IF EXISTS trg_serpapi_key_cutovers_no_update_delete
    ON serpapi_key_cutovers;
CREATE TRIGGER trg_serpapi_key_cutovers_no_update_delete
    BEFORE UPDATE OR DELETE ON serpapi_key_cutovers
    FOR EACH ROW EXECUTE FUNCTION mie_serpapi_key_cutovers_append_only();

DROP TRIGGER IF EXISTS trg_serpapi_key_cutovers_no_truncate
    ON serpapi_key_cutovers;
CREATE TRIGGER trg_serpapi_key_cutovers_no_truncate
    BEFORE TRUNCATE ON serpapi_key_cutovers
    FOR EACH STATEMENT EXECUTE FUNCTION mie_serpapi_key_cutovers_append_only();

DROP TRIGGER IF EXISTS trg_serpapi_key_first_seen_no_update_delete
    ON serpapi_key_first_seen;
CREATE TRIGGER trg_serpapi_key_first_seen_no_update_delete
    BEFORE UPDATE OR DELETE ON serpapi_key_first_seen
    FOR EACH ROW EXECUTE FUNCTION mie_serpapi_key_cutovers_append_only();

DROP TRIGGER IF EXISTS trg_serpapi_key_first_seen_no_truncate
    ON serpapi_key_first_seen;
CREATE TRIGGER trg_serpapi_key_first_seen_no_truncate
    BEFORE TRUNCATE ON serpapi_key_first_seen
    FOR EACH STATEMENT EXECUTE FUNCTION mie_serpapi_key_cutovers_append_only();

ALTER TABLE serpapi_key_cutovers ENABLE ROW LEVEL SECURITY;
ALTER TABLE serpapi_key_first_seen ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON FUNCTION mie_serpapi_key_cutovers_append_only() FROM PUBLIC;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'anon') THEN
        REVOKE ALL ON TABLE serpapi_key_cutovers FROM anon;
        REVOKE ALL ON TABLE serpapi_key_first_seen FROM anon;
        REVOKE ALL ON FUNCTION mie_serpapi_key_cutovers_append_only() FROM anon;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'authenticated') THEN
        REVOKE ALL ON TABLE serpapi_key_cutovers FROM authenticated;
        REVOKE ALL ON TABLE serpapi_key_first_seen FROM authenticated;
        REVOKE ALL ON FUNCTION mie_serpapi_key_cutovers_append_only() FROM authenticated;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'service_role') THEN
        REVOKE ALL ON TABLE serpapi_key_cutovers FROM service_role;
        REVOKE ALL ON TABLE serpapi_key_first_seen FROM service_role;
        REVOKE ALL ON FUNCTION mie_serpapi_key_cutovers_append_only() FROM service_role;
    END IF;
END
$$;
