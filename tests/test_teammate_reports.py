"""Teammate (developer) read-only report access, with customer contact details masked.

Runs against the local MetaMate database. Creates rows, then deletes them.
"""
from __future__ import annotations

import json
import os
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv
from sqlalchemy import text

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
load_dotenv(ROOT / ".env")

from app import db, store  # noqa: E402
from app.auth import hash_password  # noqa: E402
from app.models import Availability, DemoSession, SessionStatus, User, UserRole  # noqa: E402
from app.server import app  # noqa: E402
from app.teammate_routes import mask_contacts  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

FAILURES: list[str] = []
CUSTOMER_EMAIL = "real.customer@acme-corp.com"
CUSTOMER_PHONE = "+91 98765 43210"


def check(name: str, ok: bool, detail: str = "") -> None:
    print(("PASS " if ok else "FAIL ") + name + ("" if ok or not detail else f" — {detail}"))
    if not ok:
        FAILURES.append(name)


def cleanup(suffix: str) -> None:
    params = {"email": f"tm-test-{suffix}%", "room": f"tm-test-{suffix}%"}
    with db.session_scope() as s:
        for table, col in (("meeting_reports", "meeting_id"), ("meeting_screenshots", "session_id"),
                           ("session_analytics", "session_id"), ("escalations", "session_id")):
            s.execute(text(f"DELETE FROM {table} WHERE {col} IN (SELECT id FROM demo_sessions WHERE room_name LIKE :room)"), params)
        s.execute(text("DELETE FROM demo_sessions WHERE room_name LIKE :room"), params)
        s.execute(text("DELETE FROM users WHERE email LIKE :email"), params)


def main() -> int:
    suffix = uuid.uuid4().hex[:8]
    try:
        with TestClient(app) as client:
            run(client, suffix)
    finally:
        cleanup(suffix)
    print(f"{len(FAILURES)} failed" if FAILURES else "all checks passed")
    return 1 if FAILURES else 0


def run(client, suffix: str) -> None:
    # Pure masking rules.
    masked = mask_contacts({
        "customer_email": CUSTOMER_EMAIL,
        "contact_number": CUSTOMER_PHONE,
        "started_at": "2026-12-11 10:30:00",
        "meeting_id": "12345678901234",
        "text": f"Mail me at {CUSTOMER_EMAIL} or call {CUSTOMER_PHONE}, budget 25000 for 2026.",
        "image_url": "/api/admin/meetings/abc/screenshots/def/image",
    })
    check("email field is hidden", masked["customer_email"] == "Hidden")
    check("contact number field is hidden", masked["contact_number"] == "Hidden")
    check("timestamps are left untouched", masked["started_at"] == "2026-12-11 10:30:00")
    check("ids are left untouched", masked["meeting_id"] == "12345678901234")
    check("email inside free text is hidden", CUSTOMER_EMAIL not in masked["text"] and "[email hidden]" in masked["text"])
    check("phone inside free text is hidden", "98765" not in masked["text"] and "[phone hidden]" in masked["text"])
    check("short numbers in free text are kept", "25000" in masked["text"] and "2026" in masked["text"])
    check("screenshot urls point at the teammate API", masked["image_url"].startswith("/api/team/meetings/"))

    password = "tm-pass-123"
    teammate_email = f"tm-test-{suffix}-dev@example.com"
    support_email = f"tm-test-{suffix}-sp@example.com"
    room = f"tm-test-{suffix}-room"
    with db.session_scope() as s:
        s.add(User(email=teammate_email, password_hash=hash_password(password), full_name="TM Test Dev",
                   role=UserRole.TEAMMATE, availability_status=Availability.OFFLINE))
        s.add(User(email=support_email, password_hash=hash_password(password), full_name="TM Test Support",
                   role=UserRole.SUPPORT_PERSON, department="Sales", availability_status=Availability.OFFLINE))
        demo = DemoSession(room_name=room, prospect_name="TM Test Customer", prospect_email=CUSTOMER_EMAIL,
                           guest_token=uuid.uuid4().hex, status=SessionStatus.ENDED, transcript=[],
                           ended_at=datetime.now(timezone.utc))
        s.add(demo)
        s.flush()
        meeting_id = str(demo.id)
    store.append_transcript(room, "PROSPECT", f"Can you send pricing to {CUSTOMER_EMAIL}? My number is {CUSTOMER_PHONE}.")
    store.append_transcript(room, "AGENT", "Sure, a specialist will follow up with the pricing details.")

    def login(path: str, email: str, pw: str) -> dict:
        r = client.post(path, json={"email": email, "password": pw})
        return {"authorization": f"Bearer {r.json()['token']}"} if r.status_code == 200 else {}

    team_h = login("/api/auth/login", teammate_email, password)
    support_h = login("/api/auth/support/login", support_email, password)
    admin_h = login("/api/auth/admin/login", os.getenv("ADMIN_EMAIL", "admin@metamate.local"),
                    os.getenv("ADMIN_PASSWORD", "metamate-admin"))
    check("test accounts can log in", bool(team_h and support_h and admin_h))
    if not (team_h and support_h and admin_h):
        return

    # Access control.
    check("teammate reports need a login", client.get("/api/team/reports").status_code == 401)
    check("admin cannot use teammate report API", client.get("/api/team/reports", headers=admin_h).status_code == 403)
    check("support person cannot use teammate report API", client.get("/api/team/reports", headers=support_h).status_code == 403)
    check("teammate cannot open admin reports", client.get("/api/admin/reports", headers=team_h).status_code == 403)
    check("teammate cannot retry a report",
          client.post(f"/api/admin/meetings/{meeting_id}/report/retry", headers=team_h).status_code == 403)
    check("teammate cannot download the stored admin PDF",
          client.get(f"/api/admin/meetings/{meeting_id}/report/pdf", headers=team_h).status_code == 403)

    # Teammate reads, with contacts hidden.
    listing = client.get("/api/team/reports", headers=team_h, params={"search": room})
    rows = listing.json().get("data", []) if listing.status_code == 200 else []
    row = next((r for r in rows if r["meeting_id"] == meeting_id), None)
    check("teammate sees the meeting in reports", row is not None, f"status {listing.status_code}")
    if row:
        check("list hides the customer email", row["customer_email"] == "Hidden")
        check("list keeps the customer name", row["customer_name"] == "TM Test Customer")

    detail = client.get(f"/api/team/meetings/{meeting_id}/report", headers=team_h)
    check("teammate can open the report detail", detail.status_code == 200, f"status {detail.status_code}")
    if detail.status_code == 200:
        body = json.dumps(detail.json())
        check("detail hides the customer email everywhere", CUSTOMER_EMAIL not in body)
        check("detail hides the customer phone everywhere", "98765" not in body)
        check("detail keeps the customer's question", "Can you send pricing to" in body)

    transcript = client.get(f"/api/team/meetings/{meeting_id}/transcript", headers=team_h)
    check("teammate can open the transcript", transcript.status_code == 200, f"status {transcript.status_code}")
    if transcript.status_code == 200:
        body = json.dumps(transcript.json())
        check("transcript hides contact details", CUSTOMER_EMAIL not in body and "98765" not in body)
        check("transcript keeps the conversation", "a specialist will follow up" in body)

    filters = client.get("/api/team/report-filters", headers=team_h)
    check("teammate report filters load", filters.status_code == 200, f"status {filters.status_code}")
    if filters.status_code == 200:
        people = filters.json()["support_persons"]
        check("filters expose only id and name of support persons", all(set(p) == {"id", "full_name"} for p in people))

    check("teammate PDF waits for a completed report",
          client.get(f"/api/team/meetings/{meeting_id}/report/pdf", headers=team_h).status_code == 404)


if __name__ == "__main__":
    sys.exit(main())
