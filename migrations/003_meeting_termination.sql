-- Authoritative meeting termination columns on demo_sessions.
-- Safe to run more than once.

ALTER TABLE demo_sessions ADD COLUMN IF NOT EXISTS ended_by VARCHAR(32);

ALTER TABLE demo_sessions ADD COLUMN IF NOT EXISTS end_reason VARCHAR(120);
