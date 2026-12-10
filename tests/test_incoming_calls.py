"""End-to-end Socket.IO, atomic accept, timeout cascade, cancellation, and Web Push tests."""
from __future__ import annotations

import asyncio
import hashlib
import os
import socket
import sys
import threading
import time
import uuid
from pathlib import Path
from unittest.mock import patch

import httpx
import socketio
import uvicorn
from dotenv import load_dotenv
from sqlalchemy import text

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
load_dotenv(ROOT / ".env")

from app import db, push, store  # noqa: E402
from app.server import app  # noqa: E402

FAILURES: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(("PASS " if ok else "FAIL ") + name + ("" if ok or not detail else f" — {detail}"))
    if not ok:
        FAILURES.append(name)


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def cleanup(suffix: str) -> None:
    params = {"email": f"ic-test-{suffix}%", "url": f"%ic-test-{suffix}%"}
    with db.session_scope() as s:
        s.execute(text("DELETE FROM push_subscriptions WHERE user_id IN (SELECT id FROM users WHERE email LIKE :email)"), params)
        s.execute(text("""
            DELETE FROM session_analytics WHERE session_id IN (
                SELECT id FROM demo_sessions WHERE product_id IN (SELECT id FROM products WHERE target_url LIKE :url)
            )
        """), params)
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


def _internal_headers() -> dict[str, str]:
    key = hashlib.sha256(("metamate-internal:" + os.getenv("LIVEKIT_API_SECRET", "")).encode()).hexdigest()
    return {"x-internal-key": key}


async def run_suite(base_url: str, suffix: str) -> None:
    async with httpx.AsyncClient(base_url=base_url, timeout=10) as http:
        admin_res = await http.post("/api/auth/admin/login", json={
            "email": os.getenv("ADMIN_EMAIL", "admin@metamate.local"),
            "password": os.getenv("ADMIN_PASSWORD", "metamate-admin"),
        })
        check("admin login", admin_res.status_code == 200, admin_res.text)
        if admin_res.status_code != 200:
            return
        admin_hdr = {"authorization": f"Bearer {admin_res.json()['token']}"}

        async def mk_support(tag: str) -> tuple[dict, str]:
            email = f"ic-test-{suffix}-{tag}@example.com"
            r = await http.post("/api/admin/support-persons", headers=admin_hdr, json={
                "full_name": f"IC Support {tag.upper()}",
                "email": email,
                "password": "support-pass",
                "department": "Pre-sales",
            })
            assert r.status_code == 200, r.text
            login = await http.post("/api/auth/support/login", json={"email": email, "password": "support-pass"})
            assert login.status_code == 200, login.text
            tok = login.json()["token"]
            await http.patch("/api/support/availability", headers={"authorization": f"Bearer {tok}"}, json={"availability_status": "AVAILABLE"})
            return r.json(), tok

        s1, tok1 = await mk_support("a")
        s2, tok2 = await mk_support("b")

        prod = await http.post("/api/admin/products", headers=admin_hdr, json={
            "name": f"IC Product {suffix}",
            "url": f"https://ic-test-{suffix}.example.com",
            "support_person_ids": [s1["id"], s2["id"]],
        })
        check("product onboarded with 2 support persons", prod.status_code == 200, prod.text)
        slug = prod.json()["slug"]

        # 1. Unauthenticated Socket.IO connection is rejected
        unauth = socketio.AsyncClient()
        rejected = False
        try:
            await unauth.connect(base_url, auth={"token": "bad-token"})
        except Exception:
            rejected = True
        finally:
            if unauth.connected:
                await unauth.disconnect()
        check("unauthenticated socket rejected", rejected)

        # Connect authenticated support clients
        c1 = socketio.AsyncClient()
        c2 = socketio.AsyncClient()
        ev1: dict[str, list] = {"incoming": [], "accepted": [], "declined": [], "timeout": [], "cancelled": []}
        ev2: dict[str, list] = {"incoming": [], "accepted": [], "declined": [], "timeout": [], "cancelled": []}

        def bind(client: socketio.AsyncClient, store_map: dict[str, list]):
            client.on("call:incoming", lambda d: store_map["incoming"].append(d))
            client.on("call:accepted", lambda d: store_map["accepted"].append(d))
            client.on("call:declined", lambda d: store_map["declined"].append(d))
            client.on("call:timeout", lambda d: store_map["timeout"].append(d))
            client.on("call:cancelled", lambda d: store_map["cancelled"].append(d))

        bind(c1, ev1)
        bind(c2, ev2)
        await c1.connect(base_url, auth={"token": tok1})
        await c2.connect(base_url, auth={"token": tok2})
        check("authenticated sockets connected", c1.connected and c2.connected)

        # Web Push subscription registration & push dispatch test
        vapid = await http.get("/api/support/push/vapid-key", headers={"authorization": f"Bearer {tok1}"})
        check("vapid public key returned", vapid.status_code == 200 and bool(vapid.json().get("public_key")))
        sub_res = await http.post("/api/support/push/subscribe", headers={"authorization": f"Bearer {tok1}"}, json={
            "endpoint": f"https://push.example.test/{suffix}",
            "keys": {"p256dh": "test-p256dh-key", "auth": "test-auth-secret"},
            "user_agent": "TestBrowser/1.0",
        })
        check("push subscription stored", sub_res.status_code == 200)

        sent_pushes: list[dict] = []

        def fake_webpush(subscription_info, data, **_kwargs):
            sent_pushes.append({"endpoint": subscription_info["endpoint"], "data": data})

        # Flow A: Incoming call -> Decline -> Cascade to second support person -> Accept + Anti-race
        room_a = f"demo-ic-a-{suffix}"
        store.open_demo_session(room_a, "Alice Customer", "alice@example.com", slug, "guest-a")
        esc_a = store.record_escalation(room_a, s1["id"], "Needs pricing help", "What is enterprise pricing?", timeout_seconds=30)
        assert esc_a is not None

        with patch.object(push, "webpush", side_effect=fake_webpush):
            trig = await http.post("/api/internal/calls/incoming", headers=_internal_headers(), json={"invitation_id": esc_a})
            check("internal incoming trigger succeeded", trig.status_code == 200 and trig.json().get("ok"))
            await asyncio.sleep(0.35)

        check("support 1 receives call:incoming", len(ev1["incoming"]) == 1 and ev1["incoming"][0]["invitation_id"] == esc_a)
        check("support 1 receives Web Push payload", len(sent_pushes) >= 1 and esc_a in sent_pushes[0]["data"])

        # Reconnect & heartbeat state sync
        c1_re = socketio.AsyncClient()
        ev1_re: list = []
        c1_re.on("call:incoming", lambda d: ev1_re.append(d))
        await c1_re.connect(base_url, auth={"token": tok1})
        await asyncio.sleep(0.2)
        hb = await c1_re.call("call:heartbeat", {}, timeout=5)
        check("reconnect syncs active incoming call", len(ev1_re) == 1 and ev1_re[0]["invitation_id"] == esc_a)
        check("heartbeat returns active_call", hb.get("ok") and (hb.get("active_call") or {}).get("invitation_id") == esc_a)
        await c1_re.disconnect()

        # Decline by support 1 -> cascades to support 2
        dec_res = await c1.call("call:decline", {"invitation_id": esc_a, "user_id": s2["id"]}, timeout=5)
        await asyncio.sleep(0.35)
        check("decline ack ok and cascaded", dec_res.get("ok") and bool(dec_res.get("next_invitation_id")))
        check("support 1 received call:declined", len(ev1["declined"]) == 1)
        check("support 2 received cascaded call:incoming", len(ev2["incoming"]) == 1)

        esc_a2 = ev2["incoming"][0]["invitation_id"]

        # Unassigned user (s1) cannot accept s2's invitation
        hijack = await c1.call("call:accept", {"invitation_id": esc_a2, "user_id": s2["id"]}, timeout=5)
        check("other support person blocked from accepting", not hijack.get("ok"))

        # Concurrent accept race by s2 (or double accept) -> only 1 succeeds
        r_a, r_b = await asyncio.gather(
            c2.call("call:accept", {"invitation_id": esc_a2}, timeout=5),
            c2.call("call:accept", {"invitation_id": esc_a2}, timeout=5),
        )
        ok_count = int(bool(r_a.get("ok"))) + int(bool(r_b.get("ok")))
        winner = r_a if r_a.get("ok") else r_b
        check("atomic accept allows exactly 1 winner", ok_count == 1 and bool(winner.get("token")))
        await asyncio.sleep(0.2)
        check("call:accepted emitted with LiveKit token", len(ev2["accepted"]) == 1 and bool(ev2["accepted"][0].get("token")))

        # Verify invitation detail endpoint for push deep-link validation
        detail = await http.get(f"/api/support/handoff-requests/{esc_a2}", headers={"authorization": f"Bearer {tok2}"})
        check("invitation validation endpoint returns ACCEPTED", detail.status_code == 200 and detail.json()["status"] == "ACCEPTED")

        # Flow B: Backend-managed timeout -> EXPIRED -> cascade to next support person
        ev1["incoming"].clear()
        ev1["timeout"].clear()
        ev2["incoming"].clear()
        # Reset s2 back to AVAILABLE for new room test (and complete room_a)
        store.complete_session(room_a)
        await http.patch("/api/support/availability", headers={"authorization": f"Bearer {tok2}"}, json={"availability_status": "AVAILABLE"})

        os.environ["HANDOFF_TIMEOUT_SECONDS"] = "1"
        room_b = f"demo-ic-b-{suffix}"
        store.open_demo_session(room_b, "Bob Customer", "bob@example.com", slug, "guest-b")
        esc_b = store.record_escalation(room_b, s1["id"], "API question", "Do you have webhooks?", timeout_seconds=1)
        assert esc_b is not None
        await http.post("/api/internal/calls/incoming", headers=_internal_headers(), json={"invitation_id": esc_b})
        os.environ["HANDOFF_TIMEOUT_SECONDS"] = "30"
        await asyncio.sleep(1.4)
        check("backend timeout emitted call:timeout to s1", len(ev1["timeout"]) == 1 and ev1["timeout"][0]["status"] == "EXPIRED")
        check("timeout cascaded call:incoming to s2", len(ev2["incoming"]) == 1)

        # Flow C: Customer cancellation stops ringing
        ev2["cancelled"].clear()
        cancel_res = await http.post("/api/internal/calls/cancel", headers=_internal_headers(), json={
            "room_name": room_b,
            "reason": "Customer left the call",
        })
        await asyncio.sleep(0.25)
        check("customer cancel returns cancelled=1", cancel_res.status_code == 200 and cancel_res.json().get("cancelled") == 1)
        check("support 2 received call:cancelled", len(ev2["cancelled"]) == 1 and ev2["cancelled"][0]["room_name"] == room_b)

        await c1.disconnect()
        await c2.disconnect()


def main() -> int:
    suffix = uuid.uuid4().hex[:8]
    port = free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.05)

    try:
        asyncio.run(run_suite(f"http://127.0.0.1:{port}", suffix))
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        cleanup(suffix)

    print(f"{len(FAILURES)} failed" if FAILURES else "all checks passed")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    raise SystemExit(main())
