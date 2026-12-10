"""Support workspace login, assignment visibility, and handoff discovery."""
from __future__ import annotations

import os
import sys
import uuid
from pathlib import Path

from dotenv import load_dotenv
from fastapi.testclient import TestClient
from sqlalchemy import text

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
load_dotenv(ROOT / ".env")

from app import db  # noqa: E402
from app.server import app  # noqa: E402
from app.store import open_demo_session  # noqa: E402
from app.support_portal import handoff_owner  # noqa: E402

FAILURES: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(("PASS " if ok else "FAIL ") + name + ("" if ok or not detail else f" — {detail}"))
    if not ok:
        FAILURES.append(name)


def detail_of(response) -> str:
    try:
        body = response.json()
    except Exception:
        return response.text[:160]
    if isinstance(body, dict) and isinstance(body.get("detail"), str):
        return body["detail"][:160]
    return f"status {response.status_code}"


def cleanup(suffix: str) -> None:
    params = {"email": f"support-test-{suffix}%", "url": f"%support-test-{suffix}%"}
    with db.session_scope() as s:
        s.execute(text("""
            DELETE FROM escalations WHERE session_id IN (
                SELECT id FROM demo_sessions WHERE product_id IN (SELECT id FROM products WHERE target_url LIKE :url)
            )
        """), params)
        s.execute(text("DELETE FROM demo_sessions WHERE product_id IN (SELECT id FROM products WHERE target_url LIKE :url)"), params)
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
    try:
        with TestClient(app) as client:
            run(client, suffix)
    finally:
        cleanup(suffix)
    print(f"{len(FAILURES)} failed" if FAILURES else "all checks passed")
    return 1 if FAILURES else 0


def run(client: TestClient, suffix: str) -> None:
    admin = client.post("/api/auth/admin/login", json={
        "email": os.getenv("ADMIN_EMAIL", "admin@metamate.local"),
        "password": os.getenv("ADMIN_PASSWORD", "metamate-admin"),
    })
    check("admin can sign in", admin.status_code == 200, detail_of(admin))
    if admin.status_code != 200:
        return
    headers = {"authorization": f"Bearer {admin.json()['token']}"}

    def person(label: str) -> dict:
        response = client.post("/api/admin/support-persons", headers=headers, json={
            "full_name": f"Support {label}",
            "email": f"support-test-{suffix}-{label}@example.com",
            "password": "support-pass",
            "department": "Pre-sales",
        })
        check(f"create support {label}", response.status_code == 200, detail_of(response))
        return response.json() if response.status_code == 200 else {}

    first = person("a")
    second = person("b")
    if not first.get("id"):
        return
    product = client.post("/api/admin/products", headers=headers, json={
        "name": f"Support Test {suffix}",
        "url": f"https://support-test-{suffix}.example.com",
        "description": "Assigned product",
        "support_person_ids": [first["id"], second["id"]],
    })
    check("product assigned to both", product.status_code == 200 and product.json().get("assigned_support_count") == 2, detail_of(product))

    blocked = client.post("/api/auth/support/login", json={
        "email": os.getenv("ADMIN_EMAIL", "admin@metamate.local"),
        "password": os.getenv("ADMIN_PASSWORD", "metamate-admin"),
    })
    check("admin cannot use support login", blocked.status_code == 403, detail_of(blocked))

    signed = client.post("/api/auth/support/login", json={
        "email": f"support-test-{suffix}-b@example.com",
        "password": "support-pass",
    })
    check("support person can sign in", signed.status_code == 200, detail_of(signed))
    if signed.status_code != 200:
        return
    support_headers = {"authorization": f"Bearer {signed.json()['token']}"}
    admin_page = client.get("/api/admin/products", headers=support_headers)
    check("support person cannot open admin APIs", admin_page.status_code == 403, detail_of(admin_page))

    client.patch("/api/support/availability", headers=support_headers, json={"availability_status": "AVAILABLE"})
    other = client.post("/api/auth/support/login", json={
        "email": f"support-test-{suffix}-a@example.com",
        "password": "support-pass",
    })
    if other.status_code == 200:
        client.patch("/api/support/availability", headers={"authorization": f"Bearer {other.json()['token']}"}, json={"availability_status": "BUSY"})

    dash = client.get("/api/support/dashboard", headers=support_headers)
    check(
        "dashboard counts come from the database",
        dash.status_code == 200 and dash.json().get("total_assigned_products") == 1,
        detail_of(dash),
    )
    products = client.get("/api/support/products", headers=support_headers)
    check("assigned product is visible", products.status_code == 200 and len(products.json()) == 1, detail_of(products))

    saved = open_demo_session(f"demo-support-{suffix}", "Guest", "guest@example.com", product.json().get("slug", ""), "guest")
    kind, owner = handoff_owner(f"demo-support-{suffix}")
    check(
        "only the available assigned person is chosen",
        kind == "owner" and owner is not None and str(owner.id) == second["id"],
        kind,
    )
    foreign = client.get(f"/api/support/meetings/{saved['session_id']}/transcript", headers=support_headers) if saved else None
    check(
        "uninvolved support person cannot read the transcript",
        foreign is not None and foreign.status_code == 404,
        detail_of(foreign) if foreign else "no session",
    )


if __name__ == "__main__":
    raise SystemExit(main())
