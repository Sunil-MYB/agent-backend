-- Additive migration for AI meeting reports and demonstration screenshots.

CREATE TABLE IF NOT EXISTS meeting_reports (
    id UUID PRIMARY KEY,
    meeting_id UUID NOT NULL UNIQUE REFERENCES demo_sessions(id) ON DELETE CASCADE,
    status report_status NOT NULL DEFAULT 'PENDING',
    report_data JSONB,
    summary TEXT,
    pdf_file_path TEXT,
    pdf_file_name TEXT,
    pdf_generated_at TIMESTAMPTZ,
    pdf_status VARCHAR(24) NOT NULL DEFAULT 'PENDING',
    pdf_file_size INTEGER,
    generated_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    error_message TEXT,
    generation_attempts INTEGER NOT NULL DEFAULT 0,
    model_provider VARCHAR(64),
    model_name VARCHAR(128)
);

CREATE INDEX IF NOT EXISTS ix_meeting_reports_meeting_id ON meeting_reports (meeting_id);
CREATE INDEX IF NOT EXISTS ix_meeting_reports_status ON meeting_reports (status);

CREATE TABLE IF NOT EXISTS meeting_screenshots (
    id UUID PRIMARY KEY,
    session_id UUID NOT NULL REFERENCES demo_sessions(id) ON DELETE CASCADE,
    product_id UUID NOT NULL REFERENCES products(id) ON DELETE CASCADE,
    storage_key TEXT NOT NULL,
    page_title VARCHAR(255) NOT NULL DEFAULT '',
    page_url TEXT NOT NULL DEFAULT '',
    feature_name VARCHAR(255),
    description TEXT NOT NULL DEFAULT '',
    captured_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    transcript_seq INTEGER,
    captured_by VARCHAR(32) NOT NULL DEFAULT 'AI_AGENT',
    category VARCHAR(40) NOT NULL DEFAULT 'FEATURE_DEMO',
    image_hash VARCHAR(64),
    file_size INTEGER,
    mime_type VARCHAR(64) NOT NULL DEFAULT 'image/jpeg'
);

CREATE INDEX IF NOT EXISTS ix_meeting_screenshots_session_id ON meeting_screenshots (session_id);
CREATE INDEX IF NOT EXISTS ix_meeting_screenshots_captured_at ON meeting_screenshots (captured_at);
