-- 0023: manual settlement of stale SerpAPI reservations (append-only trail).
--
-- A discovery job reserves its search budget when it is queued; the row has
-- no completed_at until the run finishes. A process restart can leave such a
-- row unfinished forever, and its real search usage is then uncertain. The
-- budget keeps every unfinished reservation counted indefinitely; only an
-- administrator, supplying a VERIFIED actual search count and a reason, can
-- settle it. Each settlement is recorded here once and can never be changed:
-- UPDATE, DELETE and TRUNCATE are refused by triggers.
--
-- Additive and safe to re-run: IF NOT EXISTS / CREATE OR REPLACE / DROP
-- TRIGGER IF EXISTS throughout; no existing data is modified. Same
-- hardening as 0021/0022: RLS enabled (not forced), API roles hold nothing.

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
    actor_email        TEXT NOT NULL CHECK (length(btrim(actor_email)) > 0),
    reason             TEXT NOT NULL CHECK (length(btrim(reason)) > 0),
    settled_at         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_reservation_settlements_settled
    ON discovery_reservation_settlements(settled_at);

-- The budget reads unfinished reservations regardless of age and finished
-- rows by their finish time (see discovery/serpapi_budget.py).
CREATE INDEX IF NOT EXISTS idx_discovery_jobs_unfinished
    ON discovery_jobs(started_at)
    WHERE completed_at IS NULL OR completed_at = '';
CREATE INDEX IF NOT EXISTS idx_discovery_jobs_completed
    ON discovery_jobs(completed_at);

CREATE OR REPLACE FUNCTION mie_reservation_settlements_append_only()
RETURNS trigger LANGUAGE plpgsql AS $fn$
BEGIN
    RAISE EXCEPTION 'discovery_reservation_settlements is append-only (% refused)', TG_OP
        USING ERRCODE = 'insufficient_privilege';
END
$fn$;

DROP TRIGGER IF EXISTS trg_reservation_settlements_no_update_delete
    ON discovery_reservation_settlements;
CREATE TRIGGER trg_reservation_settlements_no_update_delete
    BEFORE UPDATE OR DELETE ON discovery_reservation_settlements
    FOR EACH ROW EXECUTE FUNCTION mie_reservation_settlements_append_only();

DROP TRIGGER IF EXISTS trg_reservation_settlements_no_truncate
    ON discovery_reservation_settlements;
CREATE TRIGGER trg_reservation_settlements_no_truncate
    BEFORE TRUNCATE ON discovery_reservation_settlements
    FOR EACH STATEMENT EXECUTE FUNCTION mie_reservation_settlements_append_only();

ALTER TABLE discovery_reservation_settlements ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON FUNCTION mie_reservation_settlements_append_only() FROM PUBLIC;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'anon') THEN
        REVOKE ALL ON TABLE discovery_reservation_settlements FROM anon;
        REVOKE ALL ON FUNCTION mie_reservation_settlements_append_only() FROM anon;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'authenticated') THEN
        REVOKE ALL ON TABLE discovery_reservation_settlements FROM authenticated;
        REVOKE ALL ON FUNCTION mie_reservation_settlements_append_only() FROM authenticated;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'service_role') THEN
        REVOKE ALL ON TABLE discovery_reservation_settlements FROM service_role;
        REVOKE ALL ON FUNCTION mie_reservation_settlements_append_only() FROM service_role;
    END IF;
END
$$;
