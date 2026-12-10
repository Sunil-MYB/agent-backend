"""Apply idempotent SQL that create_all cannot add to existing tables."""
from pathlib import Path

from sqlalchemy import text

from . import db

MIGRATION = Path(__file__).resolve().parent.parent / "migrations" / "001_admin_portal.sql"
MIGRATION_CALLS = Path(__file__).resolve().parent.parent / "migrations" / "002_incoming_calls.sql"


def apply_admin_migration() -> None:
    eng = db.engine()
    with eng.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        conn.execute(text("ALTER TYPE user_role ADD VALUE IF NOT EXISTS 'SUPPORT_PERSON'"))
        conn.execute(text("ALTER TYPE availability_status ADD VALUE IF NOT EXISTS 'AWAY'"))
        conn.execute(text("ALTER TYPE escalation_status ADD VALUE IF NOT EXISTS 'EXPIRED'"))
        conn.execute(text("ALTER TYPE escalation_status ADD VALUE IF NOT EXISTS 'CANCELLED'"))

    statements = _statements(MIGRATION.read_text(encoding="utf-8"))
    if MIGRATION_CALLS.exists():
        statements += _statements(MIGRATION_CALLS.read_text(encoding="utf-8"))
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
