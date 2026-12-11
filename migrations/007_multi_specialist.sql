-- Additive migration for Support-to-Support multi-specialist escalation.

ALTER TABLE escalations ADD COLUMN IF NOT EXISTS invited_by_user_id UUID REFERENCES users(id);
ALTER TABLE escalations ADD COLUMN IF NOT EXISTS invitation_kind VARCHAR(32) NOT NULL DEFAULT 'AI_HANDOFF';
CREATE INDEX IF NOT EXISTS ix_escalations_invited_by_user_id ON escalations (invited_by_user_id);
