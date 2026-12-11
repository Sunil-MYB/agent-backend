"""Admin portal checks against the local MetaMate database. Creates rows, then deletes them."""
from __future__ import annotations

import os
import sys
import uuid
from pathlib import Path

from dotenv import load_dotenv
from sqlalchemy import text

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
load_dotenv(ROOT / ".env")

from app import db  # noqa: E402
from app.auth import hash_password  # noqa: E402
from app.models import Availability, User, UserRole  # noqa: E402
from app.server import app  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402


FAILURES: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(("PASS " if ok else "FAIL ") + name + ("" if ok or not detail else f" — {detail}"))
    if not ok:
        FAILURES.append(name)


def detail_of(response) -> str:
    try:
        body = response.json()
    except Exception:
        return response.text[:180]
    if isinstance(body, dict) and isinstance(body.get("detail"), str):
        return body["detail"][:180]
    return f"status {response.status_code}"


def cleanup(suffix: str) -> None:
    email_like = f"portal-test-{suffix}%"
    url_like = f"%portal-test-{suffix}%"
    params = {"email": email_like, "url": url_like}
    with db.session_scope() as s:
        s.execute(text("""
            DELETE FROM admin_audit_logs
            WHERE entity_id IN (SELECT id FROM products WHERE target_url LIKE :url)
               OR entity_id IN (SELECT id FROM users WHERE email LIKE :email)
               OR actor_id IN (SELECT id FROM users WHERE email LIKE :email)
        """), params)
        s.execute(text("""
            DELETE FROM product_support_assignments
            WHERE product_id IN (SELECT id FROM products WHERE target_url LIKE :url)
               OR support_person_id IN (SELECT id FROM users WHERE email LIKE :email)
        """), params)
        s.execute(text("DELETE FROM products WHERE target_url LIKE :url"), params)
        s.execute(text("DELETE FROM users WHERE email LIKE :email"), params)


def main() -> int:
    suffix = uuid.uuid4().hex[:8]
    admin_email = os.getenv("ADMIN_EMAIL", "admin@metamate.local")
    admin_password = os.getenv("ADMIN_PASSWORD", "metamate-admin")
    teammate_password = os.getenv("TEAMMATE_SEED_PASSWORD", "teammate-dev")
    try:
        with TestClient(app) as client:
            run(client, suffix, admin_email, admin_password, teammate_password)
    finally:
        cleanup(suffix)
    print(f"{len(FAILURES)} failed" if FAILURES else "all checks passed")
    return 1 if FAILURES else 0


def run(client, suffix: str, admin_email: str, admin_password: str, teammate_password: str) -> None:
    bad = client.post("/api/auth/admin/login", json={"email": admin_email, "password": "not-the-password"})
    check("admin login rejects a wrong password", bad.status_code == 401, detail_of(bad))

    teammate_email = f"portal-test-{suffix}-teammate@example.com"
    with db.session_scope() as s:
        s.add(User(
            email=teammate_email,
            password_hash=hash_password(teammate_password),
            full_name="Portal Test Teammate",
            role=UserRole.TEAMMATE,
            availability_status=Availability.OFFLINE,
        ))
    teammate = client.post("/api/auth/login", json={"email": teammate_email, "password": teammate_password})
    check("teammate can still log in", teammate.status_code == 200, detail_of(teammate))
    if teammate.status_code == 200:
        blocked = client.get("/api/admin/products", headers={"authorization": f"Bearer {teammate.json()['token']}"})
        check("teammate cannot open admin APIs", blocked.status_code == 403, detail_of(blocked))
        admin_form = client.post("/api/auth/admin/login", json={"email": teammate_email, "password": teammate_password})
        check("teammate cannot use admin login", admin_form.status_code == 403, detail_of(admin_form))

    missing = client.get("/api/admin/products")
    check("admin API requires a login", missing.status_code == 401, detail_of(missing))

    admin = client.post("/api/auth/admin/login", json={"email": admin_email, "password": admin_password})
    check("admin login succeeds", admin.status_code == 200 and admin.json().get("user", {}).get("role") == "ADMIN", detail_of(admin))
    if admin.status_code != 200:
        return
    headers = {"authorization": f"Bearer {admin.json()['token']}"}

    def person(label: str, department: str = "Sales") -> dict:
        response = client.post("/api/admin/support-persons", headers=headers, json={
            "full_name": f"Portal Test {label}",
            "email": f"portal-test-{suffix}-{label}@example.com",
            "password": "support-pass",
            "department": department,
            "designation": "Analyst",
            "contact_number": "9876543210",
            "status": "ACTIVE",
        })
        check(f"onboard support person {label}", response.status_code == 200 and "password" not in response.text, detail_of(response))
        return response.json() if response.status_code == 200 else {}

    first = person("a", "Pre-sales")
    second = person("b", "Technical Support")
    duplicate = client.post("/api/admin/support-persons", headers=headers, json={
        "full_name": "Portal Test A again",
        "email": f"portal-test-{suffix}-a@example.com",
        "password": "support-pass",
        "department": "Sales",
    })
    check("duplicate support email is rejected", duplicate.status_code == 409, detail_of(duplicate))
    if not first.get("id") or not second.get("id"):
        return

    unsafe = client.post("/api/admin/products", headers=headers, json={
        "name": "Portal Test unsafe",
        "url": "javascript:alert(1)",
        "support_person_ids": [],
    })
    check("dangerous URL schemes are rejected", unsafe.status_code == 400, detail_of(unsafe))

    empty = client.post("/api/admin/products", headers=headers, json={
        "name": "Portal Test empty",
        "url": f"https://portal-test-{suffix}-empty.example.com",
        "description": "No support yet",
        "status": "ACTIVE",
        "support_person_ids": [],
    })
    check("URL can be saved with no support person", empty.status_code == 200 and empty.json().get("assigned_support_count") == 0, detail_of(empty))

    both = client.post("/api/admin/products", headers=headers, json={
        "name": "Portal Test both",
        "url": f"https://portal-test-{suffix}-both.example.com/demo/",
        "description": "Two support persons",
        "status": "ACTIVE",
        "support_person_ids": [first["id"], second["id"]],
    })
    check("URL saves with two support persons", both.status_code == 200 and both.json().get("assigned_support_count") == 2, detail_of(both))
    again = client.post("/api/admin/products", headers=headers, json={
        "name": "Portal Test duplicate",
        "url": f"https://portal-test-{suffix}-both.example.com/demo",
        "support_person_ids": [],
    })
    check("duplicate URL is rejected", again.status_code == 409, detail_of(again))
    if both.status_code != 200 or empty.status_code != 200:
        return

    other = client.post("/api/admin/products", headers=headers, json={
        "name": "Portal Test other",
        "url": f"https://portal-test-{suffix}-other.example.com",
        "support_person_ids": [first["id"]],
    })
    check("one support person can be assigned to a second URL", other.status_code == 200 and other.json().get("assigned_support_count") == 1, detail_of(other))

    dup_assign = client.post(f"/api/admin/products/{both.json()['id']}/support-persons", headers=headers, json={"support_person_ids": [first["id"]]})
    check("duplicate assignment is rejected", dup_assign.status_code == 409, detail_of(dup_assign))

    client.patch(f"/api/admin/support-persons/{second['id']}/status", headers=headers, json={"status": "INACTIVE"})
    inactive_assign = client.post(f"/api/admin/products/{empty.json()['id']}/support-persons", headers=headers, json={"support_person_ids": [second["id"]]})
    check("inactive support person cannot be newly assigned", inactive_assign.status_code == 400, detail_of(inactive_assign))
    still_there = client.get(f"/api/admin/support-persons/{second['id']}", headers=headers)
    check("deactivating a support person keeps the account", still_there.status_code == 200 and still_there.json().get("account_status") == "INACTIVE", detail_of(still_there))

    removed = client.delete(f"/api/admin/products/{both.json()['id']}/support-persons/{second['id']}", headers=headers)
    kept = [row for row in removed.json().get("support_persons", []) if row["id"] == second["id"]] if removed.status_code == 200 else []
    check(
        "removing an assignment keeps the person and the history",
        removed.status_code == 200 and removed.json().get("assigned_support_count") == 1 and kept and kept[0]["assignment_status"] == "INACTIVE",
        detail_of(removed),
    )
    other_after = client.get(f"/api/admin/products/{other.json()['id']}", headers=headers) if other.status_code == 200 else None
    check(
        "removal does not change the person's other URL",
        bool(other_after) and other_after.status_code == 200 and other_after.json().get("assigned_support_count") == 1,
        detail_of(other_after) if other_after else "missing product",
    )

    paused = client.patch(f"/api/admin/products/{both.json()['id']}/status", headers=headers, json={"status": "INACTIVE"})
    check(
        "deactivating a URL keeps its assignments",
        paused.status_code == 200 and paused.json().get("status") == "INACTIVE" and paused.json().get("assigned_support_count") == 1,
        detail_of(paused),
    )

    dash = client.get("/api/admin/dashboard", headers=headers)
    actions = {row.get("action") for row in dash.json().get("recent_audit", [])} if dash.status_code == 200 else set()
    check("dashboard and audit log are available", dash.status_code == 200 and "product_onboarded" in actions, detail_of(dash))

    public = client.get("/api/products/public")
    names = [row.get("name") for row in public.json()] if public.status_code == 200 else []
    check("public demo list hides inactive URLs", public.status_code == 200 and "Portal Test both" not in names, detail_of(public))


if __name__ == "__main__":
    raise SystemExit(main())
