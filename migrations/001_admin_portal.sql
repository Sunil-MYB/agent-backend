-- Admin portal columns, support assignments, and audit log.
-- Safe to run more than once. Existing rows are kept.
-- The SUPPORT_PERSON enum value is applied separately so it can commit on its own.

ALTER TABLE users ADD COLUMN IF NOT EXISTS department VARCHAR(100);

ALTER TABLE users ADD COLUMN IF NOT EXISTS designation VARCHAR(100);

ALTER TABLE users ADD COLUMN IF NOT EXISTS contact_number VARCHAR(40);

ALTER TABLE users ADD COLUMN IF NOT EXISTS account_status VARCHAR(16) DEFAULT 'ACTIVE';

UPDATE users SET account_status = 'ACTIVE' WHERE account_status IS NULL;

ALTER TABLE users ALTER COLUMN account_status SET DEFAULT 'ACTIVE';

ALTER TABLE users ALTER COLUMN account_status SET NOT NULL;

ALTER TABLE products ADD COLUMN IF NOT EXISTS description TEXT;

ALTER TABLE products ADD COLUMN IF NOT EXISTS thumbnail_url TEXT;

ALTER TABLE products ADD COLUMN IF NOT EXISTS category VARCHAR(120);

ALTER TABLE products ADD COLUMN IF NOT EXISTS status VARCHAR(16) DEFAULT 'ACTIVE';

UPDATE products SET status = 'ACTIVE' WHERE status IS NULL;

ALTER TABLE products ALTER COLUMN status SET DEFAULT 'ACTIVE';

ALTER TABLE products ALTER COLUMN status SET NOT NULL;

CREATE TABLE IF NOT EXISTS product_support_assignments (
    id UUID PRIMARY KEY,
    product_id UUID NOT NULL REFERENCES products (id),
    support_person_id UUID NOT NULL REFERENCES users (id),
    assigned_by UUID NOT NULL REFERENCES users (id),
    assigned_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    status VARCHAR(16) NOT NULL DEFAULT 'ACTIVE',
    removed_at TIMESTAMPTZ
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_product_support_person
    ON product_support_assignments (product_id, support_person_id);

CREATE INDEX IF NOT EXISTS ix_product_support_product
    ON product_support_assignments (product_id);

CREATE INDEX IF NOT EXISTS ix_product_support_person
    ON product_support_assignments (support_person_id);

CREATE TABLE IF NOT EXISTS admin_audit_logs (
    id UUID PRIMARY KEY,
    actor_id UUID NOT NULL REFERENCES users (id),
    action VARCHAR(64) NOT NULL,
    entity_type VARCHAR(64) NOT NULL,
    entity_id UUID NOT NULL,
    detail JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS ix_admin_audit_created
    ON admin_audit_logs (created_at);

CREATE INDEX IF NOT EXISTS ix_admin_audit_actor
    ON admin_audit_logs (actor_id);

CREATE INDEX IF NOT EXISTS ix_products_status
    ON products (status);
