-- Additive migration for post-call customer feedback linked to demo_sessions.

CREATE TABLE IF NOT EXISTS meeting_feedback (
    id UUID PRIMARY KEY,
    meeting_id UUID NOT NULL UNIQUE REFERENCES demo_sessions(id) ON DELETE CASCADE,
    status VARCHAR(24) NOT NULL DEFAULT 'SKIPPED',
    overall_rating INTEGER,
    demo_usefulness_rating INTEGER,
    ai_experience_rating INTEGER,
    support_experience_rating INTEGER,
    liked_about_demo TEXT,
    improvement_suggestions TEXT,
    additional_comments TEXT,
    support_participated BOOLEAN NOT NULL DEFAULT FALSE,
    submitted_at TIMESTAMPTZ,
    skipped_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS ix_meeting_feedback_meeting_id ON meeting_feedback (meeting_id);
CREATE INDEX IF NOT EXISTS ix_meeting_feedback_status ON meeting_feedback (status);
