-- Phase 12: US music-industry targets on PostgreSQL/Supabase.
--
-- Supports playlist curators, music blogs/publications, labels/A&R,
-- festivals/events, influencers/creators, and other music-industry targets
-- with per-channel source_url provenance and zero fabricated facts.

CREATE TABLE IF NOT EXISTS industry_targets (
    target_id        TEXT PRIMARY KEY,   -- 'tgt_<24hex>' (opaque)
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
    genres           JSONB,              -- array
    formats          JSONB,              -- array
    source_urls      JSONB,              -- array (provenance)
    verification     JSONB,              -- object
    discovered_at    TEXT,
    last_observed_at TEXT,
    first_stored_at  TEXT NOT NULL,
    last_stored_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_industry_targets_category ON industry_targets(category);
CREATE INDEX IF NOT EXISTS idx_industry_targets_country ON industry_targets(country);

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
CREATE INDEX IF NOT EXISTS idx_industry_target_channels_target ON industry_target_channels(target_id);
