-- Additive migration for atomic handoff reservations, support departure release, and unregistered URL demos.

ALTER TABLE demo_sessions ALTER COLUMN product_id DROP NOT NULL;
ALTER TABLE meeting_screenshots ALTER COLUMN product_id DROP NOT NULL;
ALTER TABLE escalations ADD COLUMN IF NOT EXISTS left_at TIMESTAMPTZ;
