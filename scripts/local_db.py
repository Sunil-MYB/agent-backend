"""Create and start a local Postgres cluster on port 5433 for MetaMate.

The machine already has PostgreSQL 18 on port 5432, with a password this app
does not have. This cluster is separate and only listens on localhost.
"""
import secrets
import subprocess
import sys
from pathlib import Path
from urllib.parse import quote

ROOT = Path(__file__).resolve().parent.parent
BIN = Path(r"C:\Program Files\PostgreSQL\18\bin")
DATA = ROOT / ".pgdata"
SECRET = ROOT / ".pg-secret"


def init() -> None:
    if (DATA / "PG_VERSION").exists():
        print("cluster-exists")
        return
    password = secrets.token_urlsafe(18)
    pwfile = ROOT / ".pgpass-init"
    pwfile.write_text(password + "\n", encoding="utf-8")
    subprocess.check_call([
        str(BIN / "initdb.exe"), "-D", str(DATA), "-U", "metamate",
        "--auth=scram-sha-256", f"--pwfile={pwfile}", "--encoding=UTF8", "--locale=C",
    ])
    pwfile.unlink(missing_ok=True)
    SECRET.write_text(password, encoding="utf-8")
    conf = DATA / "postgresql.conf"
    text = conf.read_text(encoding="utf-8")
    text = text.replace("#port = 5432", "port = 5433", 1)
    conf.write_text(text, encoding="utf-8")
    print("initdb-ok")


def start() -> None:
    subprocess.check_call([
        str(BIN / "pg_ctl.exe"), "-D", str(DATA), "-l", str(ROOT / ".pgdata.log"),
        "-o", "-p 5433", "start",
    ])
    print("started")


def create_database() -> None:
    import os
    import psycopg
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env", override=True)
    url = os.environ["DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
    admin = url.rsplit("/", 1)[0] + "/postgres"
    with psycopg.connect(admin, autocommit=True) as conn:
        exists = conn.execute("SELECT 1 FROM pg_database WHERE datname = 'metamate'").fetchone()
        if not exists:
            conn.execute("CREATE DATABASE metamate")
            print("database-created")
        else:
            print("database-exists")


def _database_url_password() -> str | None:
    """Password from DATABASE_URL when the app user is postgres. Never printed."""
    from urllib.parse import unquote, urlparse

    env = ROOT / ".env"
    if not env.exists():
        return None
    for line in env.read_text(encoding="utf-8").splitlines():
        if not line.startswith("DATABASE_URL="):
            continue
        raw = line.split("=", 1)[1].strip().strip('"').strip("'")
        raw = raw.replace("postgresql+psycopg://", "postgresql://")
        parsed = urlparse(raw)
        if parsed.username != "postgres" or not parsed.password:
            return None
        return unquote(parsed.password)
    return None


def ensure_postgres_role() -> None:
    """The cluster was bootstrapped as metamate. Add the postgres login the app expects."""
    import psycopg
    from psycopg import sql

    bootstrap = SECRET.read_text(encoding="utf-8").strip()
    password = _database_url_password() or bootstrap
    admin = f"postgresql://metamate:{quote(bootstrap, safe='')}@127.0.0.1:5433/postgres"
    with psycopg.connect(admin, autocommit=True) as conn:
        exists = conn.execute("SELECT 1 FROM pg_roles WHERE rolname = 'postgres'").fetchone()
        statement = "ALTER ROLE postgres WITH LOGIN SUPERUSER PASSWORD {}" if exists else (
            "CREATE ROLE postgres WITH LOGIN SUPERUSER PASSWORD {}"
        )
        conn.execute(sql.SQL(statement).format(sql.Literal(password)))
    print("postgres-role-ready")


def write_env() -> None:
    """Write DATABASE_URL only when it is missing. Leave a postgres URL the user set."""
    env = ROOT / ".env"
    lines = env.read_text(encoding="utf-8").splitlines() if env.exists() else []
    if any(line.startswith("DATABASE_URL=") for line in lines):
        print("env-kept")
        return
    password = SECRET.read_text(encoding="utf-8").strip()
    url = f"postgresql+psycopg://postgres:{quote(password, safe='')}@127.0.0.1:5433/metamate"
    lines.append("DATABASE_URL=" + url)
    env.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("env-updated")


if __name__ == "__main__":
    command = sys.argv[1] if len(sys.argv) > 1 else "up"
    if command in {"init", "up"}:
        init()
    if command in {"start", "up"}:
        start()
    if command in {"env", "up"}:
        ensure_postgres_role()
        write_env()
        create_database()
