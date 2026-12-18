-- Curated vault, tiered plans, and user discovery requests.
ALTER TABLE users ADD COLUMN IF NOT EXISTS is_admin BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE users ADD COLUMN IF NOT EXISTS plan TEXT NOT NULL DEFAULT 'free';
ALTER TABLE users ADD COLUMN IF NOT EXISTS station_limit INTEGER NOT NULL DEFAULT 100;
ALTER TABLE users ADD COLUMN IF NOT EXISTS dj_limit INTEGER NOT NULL DEFAULT 100;
ALTER TABLE users ADD COLUMN IF NOT EXISTS industry_target_limit INTEGER NOT NULL DEFAULT 100;
ALTER TABLE users ADD CONSTRAINT users_plan_check CHECK (plan IN ('free','pro','label'));
ALTER TABLE organizations ADD COLUMN IF NOT EXISTS visibility_tier TEXT NOT NULL DEFAULT 'vault_only';
ALTER TABLE organizations ADD COLUMN IF NOT EXISTS assigned_user_id TEXT;
ALTER TABLE djs ADD COLUMN IF NOT EXISTS visibility_tier TEXT NOT NULL DEFAULT 'vault_only';
ALTER TABLE djs ADD COLUMN IF NOT EXISTS assigned_user_id TEXT;
ALTER TABLE industry_targets ADD COLUMN IF NOT EXISTS visibility_tier TEXT NOT NULL DEFAULT 'vault_only';
ALTER TABLE industry_targets ADD COLUMN IF NOT EXISTS assigned_user_id TEXT;
ALTER TABLE organizations ADD CONSTRAINT organizations_visibility_tier_check CHECK (visibility_tier IN ('vault_only','free_pool','pro_pool'));
ALTER TABLE djs ADD CONSTRAINT djs_visibility_tier_check CHECK (visibility_tier IN ('vault_only','free_pool','pro_pool'));
ALTER TABLE industry_targets ADD CONSTRAINT industry_targets_visibility_tier_check CHECK (visibility_tier IN ('vault_only','free_pool','pro_pool'));
UPDATE organizations SET visibility_tier='free_pool' WHERE identity_key IN (SELECT identity_key FROM organizations ORDER BY identity_key LIMIT 100);
UPDATE djs SET visibility_tier='free_pool' WHERE dj_id IN (SELECT dj_id FROM djs ORDER BY dj_id LIMIT 100);
UPDATE industry_targets SET visibility_tier='free_pool' WHERE target_id IN (SELECT target_id FROM industry_targets ORDER BY target_id LIMIT 100);
UPDATE users SET is_admin=TRUE, plan='label' WHERE LOWER(email)='mastermindscreativehq@gmail.com';
CREATE TABLE IF NOT EXISTS discovery_requests (
    request_id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    user_email TEXT NOT NULL, category TEXT NOT NULL, genre TEXT, region TEXT, notes TEXT,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','approved','fulfilled','declined')),
    admin_notes TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_discovery_requests_user ON discovery_requests(user_id);
CREATE INDEX IF NOT EXISTS idx_discovery_requests_status ON discovery_requests(status);
