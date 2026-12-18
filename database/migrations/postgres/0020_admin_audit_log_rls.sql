-- Phase 1 risk remediation: keep the admin audit log private on Supabase.
--
-- Why: Supabase publishes every table in the public schema through its
-- auto-generated REST API (PostgREST) to the "anon" and "authenticated"
-- roles. MIE never uses that API (the backend connects with a direct
-- PostgreSQL DSN), but admin_audit_log holds admin e-mail addresses and
-- before/after snapshots, so it must not be reachable through it.
--
-- What this does (repo convention, database/migrations/supabase/
-- 0001_full_schema.sql section E.1: RLS on, NO policies = deny by default):
--   * enables row-level security with no policy, so roles subject to RLS
--     see no rows and can write none;
--   * revokes all table privileges from "anon" and "authenticated" when
--     those roles exist (Supabase); plain PostgreSQL has no such roles and
--     the guarded block skips them.
--
-- What keeps working: the table OWNER (the role that ran the migrations,
-- i.e. the backend's DSN role) is exempt from RLS because FORCE ROW LEVEL
-- SECURITY is deliberately NOT set, and Supabase's "service_role" has
-- BYPASSRLS. No existing table, row or privilege of any other table changes.
--
-- Safe to re-run: ENABLE ROW LEVEL SECURITY and REVOKE are idempotent.
-- A separate file (not an edit to 0019) because 0019 may already be recorded
-- as applied on some database, and an applied migration never runs again.

ALTER TABLE admin_audit_log ENABLE ROW LEVEL SECURITY;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'anon') THEN
        REVOKE ALL ON TABLE admin_audit_log FROM anon;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'authenticated') THEN
        REVOKE ALL ON TABLE admin_audit_log FROM authenticated;
    END IF;
END
$$;
