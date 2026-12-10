-- Incoming call lifecycle columns and Web Push subscriptions.
-- Safe to run more than once.

ALTER TABLE escalations ADD COLUMN IF NOT EXISTS expires_at TIMESTAMPTZ;

ALTER TABLE escalations ADD COLUMN IF NOT EXISTS responded_at TIMESTAMPTZ;

CREATE INDEX IF NOT EXISTS ix_escalations_status_expires
    ON escalations (status, expires_at);

CREATE TABLE IF NOT EXISTS push_subscriptions (
    id UUID PRIMARY KEY,
    user_id UUID NOT NULL REFERENCES users (id),
    endpoint TEXT NOT NULL UNIQUE,
    p256dh TEXT NOT NULL,
    auth TEXT NOT NULL,
    user_agent VARCHAR(255),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS ix_push_subscriptions_user
    ON push_subscriptions (user_id);
