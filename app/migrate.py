"""Apply idempotent SQL that create_all cannot add to existing tables."""
from pathlib import Path

from sqlalchemy import text

from . import db

MIGRATION = Path(__file__).resolve().parent.parent / "migrations" / "001_admin_portal.sql"
MIGRATION_CALLS = Path(__file__).resolve().parent.parent / "migrations" / "002_incoming_calls.sql"
MIGRATION_MEETING = Path(__file__).resolve().parent.parent / "migrations" / "003_meeting_termination.sql"
MIGRATION_REPORTS = Path(__file__).resolve().parent.parent / "migrations" / "004_meeting_reports.sql"
MIGRATION_FEEDBACK = Path(__file__).resolve().parent.parent / "migrations" / "005_meeting_feedback.sql"
MIGRATION_RESERVATIONS = Path(__file__).resolve().parent.parent / "migrations" / "006_handoff_reservations.sql"
MIGRATION_MULTI_SPECIALIST = Path(__file__).resolve().parent.parent / "migrations" / "007_multi_specialist.sql"
MIGRATION_SCHEDULING = Path(__file__).resolve().parent.parent / "migrations" / "008_demo_scheduling.sql"


def apply_admin_migration() -> None:
    eng = db.engine()
    with eng.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        conn.execute(text("ALTER TYPE user_role ADD VALUE IF NOT EXISTS 'SUPPORT_PERSON'"))
        conn.execute(text("ALTER TYPE availability_status ADD VALUE IF NOT EXISTS 'AWAY'"))
        conn.execute(text("ALTER TYPE escalation_status ADD VALUE IF NOT EXISTS 'EXPIRED'"))
        conn.execute(text("ALTER TYPE escalation_status ADD VALUE IF NOT EXISTS 'CANCELLED'"))
        conn.execute(text("ALTER TYPE escalation_status ADD VALUE IF NOT EXISTS 'FAILED'"))
        conn.execute(text("ALTER TYPE session_status ADD VALUE IF NOT EXISTS 'ENDED'"))
        conn.execute(text("ALTER TYPE session_status ADD VALUE IF NOT EXISTS 'FAILED'"))
        has_report_status = conn.execute(text("SELECT 1 FROM pg_type WHERE typname = 'report_status'")).first()
        if has_report_status is None:
            conn.execute(text("CREATE TYPE report_status AS ENUM ('PENDING', 'GENERATING', 'COMPLETED', 'FAILED')"))
        has_booking_status = conn.execute(text("SELECT 1 FROM pg_type WHERE typname = 'booking_status'")).first()
        if has_booking_status is None:
            conn.execute(text(
                "CREATE TYPE booking_status AS ENUM ('PENDING', 'CONFIRMED', 'CANCELLED', 'RESCHEDULED', 'IN_PROGRESS', 'COMPLETED', 'NO_SHOW', 'FAILED')"
            ))
        has_email_status = conn.execute(text("SELECT 1 FROM pg_type WHERE typname = 'email_delivery_status'")).first()
        if has_email_status is None:
            conn.execute(text(
                "CREATE TYPE email_delivery_status AS ENUM ('PENDING', 'SENT', 'FAILED')"
            ))

    statements = _statements(MIGRATION.read_text(encoding="utf-8"))
    if MIGRATION_CALLS.exists():
        statements += _statements(MIGRATION_CALLS.read_text(encoding="utf-8"))
    if MIGRATION_MEETING.exists():
        statements += _statements(MIGRATION_MEETING.read_text(encoding="utf-8"))
    if MIGRATION_REPORTS.exists():
        statements += _statements(MIGRATION_REPORTS.read_text(encoding="utf-8"))
    if MIGRATION_FEEDBACK.exists():
        statements += _statements(MIGRATION_FEEDBACK.read_text(encoding="utf-8"))
    if MIGRATION_RESERVATIONS.exists():
        statements += _statements(MIGRATION_RESERVATIONS.read_text(encoding="utf-8"))
    if MIGRATION_MULTI_SPECIALIST.exists():
        statements += _statements(MIGRATION_MULTI_SPECIALIST.read_text(encoding="utf-8"))
    if MIGRATION_SCHEDULING.exists():
        statements += _statements(MIGRATION_SCHEDULING.read_text(encoding="utf-8"))
    with eng.begin() as conn:
        for statement in statements:
            conn.execute(text(statement))
        duplicate_urls = conn.execute(
            text("SELECT target_url FROM products GROUP BY target_url HAVING count(*) > 1")
        ).first()
        if duplicate_urls is None:
            conn.execute(text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_products_target_url ON products (target_url)"
            ))
        dup_pinged = conn.execute(
            text("SELECT teammate_id FROM escalations WHERE status = 'PINGED' AND teammate_id IS NOT NULL GROUP BY teammate_id HAVING count(*) > 1")
        ).first()
        if dup_pinged is None:
            conn.execute(text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_escalations_one_pinged_per_user ON escalations (teammate_id) WHERE status = 'PINGED' AND teammate_id IS NOT NULL"
            ))
        dup_session_active = conn.execute(
            text(
                "SELECT session_id, teammate_id FROM escalations "
                "WHERE (status = 'PINGED' OR (status = 'ACCEPTED' AND left_at IS NULL)) "
                "AND teammate_id IS NOT NULL "
                "GROUP BY session_id, teammate_id HAVING count(*) > 1"
            )
        ).first()
        if dup_session_active is None:
            conn.execute(text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_escalations_active_session_user "
                "ON escalations (session_id, teammate_id) "
                "WHERE (status = 'PINGED' OR (status = 'ACCEPTED' AND left_at IS NULL)) AND teammate_id IS NOT NULL"
            ))
    eng.dispose()


def _statements(script: str) -> list[str]:
    chunks: list[str] = []
    buffer: list[str] = []
    for line in script.splitlines():
        if line.strip().startswith("--"):
            continue
        buffer.append(line)
        if line.rstrip().endswith(";"):
            statement = "\n".join(buffer).strip().rstrip(";").strip()
            if statement:
                chunks.append(statement)
            buffer = []
    return chunks
