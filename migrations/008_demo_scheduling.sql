-- Additive migration for Demo Scheduling, Email Booking & Passwordless Access.

CREATE TABLE IF NOT EXISTS scheduling_configs (
    id UUID PRIMARY KEY,
    config_key VARCHAR(64) NOT NULL UNIQUE DEFAULT 'default',
    working_days JSONB NOT NULL DEFAULT '[0,1,2,3,4]'::jsonb,
    work_start_time VARCHAR(8) NOT NULL DEFAULT '09:00',
    work_end_time VARCHAR(8) NOT NULL DEFAULT '18:00',
    timezone VARCHAR(80) NOT NULL DEFAULT 'UTC',
    demo_duration_minutes INTEGER NOT NULL DEFAULT 30,
    buffer_minutes INTEGER NOT NULL DEFAULT 10,
    min_advance_minutes INTEGER NOT NULL DEFAULT 30,
    max_advance_days INTEGER NOT NULL DEFAULT 30,
    max_concurrent_demos INTEGER NOT NULL DEFAULT 2,
    early_join_minutes INTEGER NOT NULL DEFAULT 10,
    late_join_grace_minutes INTEGER NOT NULL DEFAULT 30,
    holidays JSONB NOT NULL DEFAULT '[]'::jsonb,
    reminder_24h_enabled BOOLEAN NOT NULL DEFAULT true,
    reminder_10m_enabled BOOLEAN NOT NULL DEFAULT true,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS scheduling_blocks (
    id UUID PRIMARY KEY,
    title VARCHAR(255) NOT NULL DEFAULT 'Blocked period',
    block_date VARCHAR(16),
    start_at TIMESTAMPTZ,
    end_at TIMESTAMPTZ,
    is_all_day BOOLEAN NOT NULL DEFAULT false,
    created_by UUID REFERENCES users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS ix_scheduling_blocks_block_date ON scheduling_blocks (block_date);
CREATE INDEX IF NOT EXISTS ix_scheduling_blocks_range ON scheduling_blocks (start_at, end_at);

CREATE TABLE IF NOT EXISTS demo_bookings (
    id UUID PRIMARY KEY,
    booking_ref VARCHAR(24) NOT NULL UNIQUE,
    customer_name VARCHAR(255) NOT NULL,
    customer_email VARCHAR(255) NOT NULL,
    company_name VARCHAR(255),
    phone_number VARCHAR(40),
    requirements TEXT,
    product_id UUID REFERENCES products(id),
    custom_product_url TEXT,
    product_name_snapshot VARCHAR(255) NOT NULL DEFAULT '',
    scheduled_start_at TIMESTAMPTZ NOT NULL,
    scheduled_end_at TIMESTAMPTZ NOT NULL,
    customer_timezone VARCHAR(80) NOT NULL DEFAULT 'UTC',
    duration_minutes INTEGER NOT NULL DEFAULT 30,
    status booking_status NOT NULL DEFAULT 'CONFIRMED',
    access_token_hash VARCHAR(128) NOT NULL UNIQUE,
    reminder_24h_token_hash VARCHAR(128),
    reminder_10m_token_hash VARCHAR(128),
    access_token_expires_at TIMESTAMPTZ NOT NULL,
    access_token_revoked_at TIMESTAMPTZ,
    email_status email_delivery_status NOT NULL DEFAULT 'PENDING',
    email_error TEXT,
    email_sent_at TIMESTAMPTZ,
    email_attempts INTEGER NOT NULL DEFAULT 0,
    reminder_24h_sent_at TIMESTAMPTZ,
    reminder_10m_sent_at TIMESTAMPTZ,
    reminder_last_error TEXT,
    demo_session_id UUID UNIQUE REFERENCES demo_sessions(id),
    activated_at TIMESTAMPTZ,
    completed_at TIMESTAMPTZ,
    cancelled_at TIMESTAMPTZ,
    cancellation_reason TEXT,
    rescheduled_from_id UUID REFERENCES demo_bookings(id),
    reschedule_history JSONB NOT NULL DEFAULT '[]'::jsonb,
    idempotency_key VARCHAR(128) UNIQUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS ix_demo_bookings_customer_email ON demo_bookings (customer_email);
CREATE INDEX IF NOT EXISTS ix_demo_bookings_scheduled_start_at ON demo_bookings (scheduled_start_at);
CREATE INDEX IF NOT EXISTS ix_demo_bookings_status ON demo_bookings (status);
CREATE INDEX IF NOT EXISTS ix_demo_bookings_reminder_hashes ON demo_bookings (reminder_24h_token_hash, reminder_10m_token_hash);
