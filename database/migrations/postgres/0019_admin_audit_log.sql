-- Phase 1: every privileged action (plan or role change, vault release,
-- request decision, delete, admin discovery launch) leaves an attributable
-- trail. Additive only: no existing table or row is touched.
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
