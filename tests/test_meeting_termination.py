"""End-to-end tests for synchronized meeting termination, authorization, LiveKit cleanup, and reconnect blocks."""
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

from app import calls, db, store  # noqa: E402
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
    params = {"email": f"mt-test-{suffix}%", "url": f"%mt-test-{suffix}%"}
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


class _StubRoomClient:
    deleted_rooms: list[str] = []
    sent_data: list[tuple[str, bytes]] = []

    async def delete_room(self, req):
        self.deleted_rooms.append(req.room)
        return None

    async def send_data(self, req):
        self.sent_data.append((req.room, req.data))
        return None


class _StubLiveKitAPI:
    def __init__(self, *_args, **_kwargs):
        self.room = _StubRoomClient()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False


async def run_suite(base_url: str, suffix: str) -> None:
    _StubRoomClient.deleted_rooms.clear()
    _StubRoomClient.sent_data.clear()

    async with httpx.AsyncClient(base_url=base_url, timeout=10) as http:
        admin_res = await http.post("/api/auth/admin/login", json={
            "email": os.getenv("ADMIN_EMAIL", "admin@metamate.local"),
            "password": os.getenv("ADMIN_PASSWORD", "metamate-admin"),
        })
        check("admin login", admin_res.status_code == 200, admin_res.text)
        if admin_res.status_code != 200:
            return
        admin_hdr = {"authorization": f"Bearer {admin_res.json()['token']}"}

        # Create support user and product
        sp_email = f"mt-test-{suffix}@example.com"
        sp_res = await http.post("/api/admin/support-persons", headers=admin_hdr, json={
            "full_name": "MT Support One",
            "email": sp_email,
            "password": "support-pass",
            "department": "Pre-sales",
        })
        assert sp_res.status_code == 200, sp_res.text
        sp_id = sp_res.json()["id"]

        login_res = await http.post("/api/auth/support/login", json={"email": sp_email, "password": "support-pass"})
        assert login_res.status_code == 200, login_res.text
        sp_tok = login_res.json()["token"]
        sp_hdr = {"authorization": f"Bearer {sp_tok}"}

        avail = await http.patch("/api/support/availability", headers=sp_hdr, json={"availability_status": "AVAILABLE"})
        assert avail.status_code == 200, avail.text

        prod_res = await http.post("/api/admin/products", headers=admin_hdr, json={
            "name": f"MT Product {suffix}",
            "url": f"https://example.com/mt-test-{suffix}",
            "support_person_ids": [sp_id],
        })
        assert prod_res.status_code == 200, prod_res.text
        prod_id = prod_res.json()["id"]

        # 1. Start customer session -> gets session_id and guest_token
        sess_res = await http.post("/api/session", json={
            "name": "Customer Alpha",
            "email": "alpha@example.com",
            "company": "Acme",
            "interest": "Full tour",
            "product_id": prod_id,
        })
        check("session returns session_id + guest_token", sess_res.status_code == 200 and bool(sess_res.json().get("session_id")) and bool(sess_res.json().get("guest_token")), sess_res.text)
        sess_data = sess_res.json()
        room = sess_data["room"]
        session_id = sess_data["session_id"]
        guest_token = sess_data["guest_token"]

        store.append_transcript(room, "PROSPECT", "Can you share your screen to explain reports?")
        store.append_transcript(room, "AGENT", "I will bring in a specialist to show you.")

        # Connect support person over Socket.IO
        sio_client = socketio.AsyncClient()
        received_ended: list[dict] = []
        received_cancelled: list[dict] = []

        @sio_client.on("meeting:ended")
        async def _on_ended(data):
            received_ended.append(data)

        @sio_client.on("call:cancelled")
        async def _on_cancelled(data):
            received_cancelled.append(data)

        await sio_client.connect(base_url, auth={"token": sp_tok}, transports=["websocket", "polling"])

        # Escalate & accept via Socket.IO
        esc_id = store.record_escalation(room, sp_id, "customer question", "Need live screen demo")
        assert esc_id
        accepted_ack = await sio_client.call("call:accept", {"invitation_id": esc_id})
        check("support accepts invitation", accepted_ack.get("ok") is True and accepted_ack.get("session_id") == session_id, str(accepted_ack))

        # Verify session remains ESCALATED if support simply disconnects from LiveKit without ending customer meeting
        status_mid = await http.get(f"/api/support/meetings/room/{room}/status", headers=sp_hdr)
        check("support room status is ESCALATED before customer ends", status_mid.status_code == 200 and status_mid.json()["status"] == "ESCALATED", status_mid.text)

        # 2. Security checks on POST /api/session/{session_id}/end
        bad_tok = await http.post(f"/api/session/{session_id}/end", json={"guest_token": "wrong-token"})
        check("wrong guest_token rejected 403", bad_tok.status_code == 403, str(bad_tok.status_code))

        sp_end = await http.post(f"/api/session/{session_id}/end", headers=sp_hdr, json={"guest_token": guest_token})
        check("support person cannot end customer meeting (403)", sp_end.status_code == 403, str(sp_end.status_code))

        # 3. Customer ends meeting while patching LiveKitAPI
        with patch.object(calls.api, "LiveKitAPI", _StubLiveKitAPI):
            # Test concurrent termination idempotency
            res_a, res_b = await asyncio.gather(
                http.post(f"/api/session/{session_id}/end", json={"guest_token": guest_token, "reason": "CUSTOMER_ENDED"}),
                http.post(f"/api/session/{session_id}/end", json={"guest_token": guest_token, "reason": "CUSTOMER_ENDED"}),
            )

        check("customer end returns 200 ENDED", res_a.status_code == 200 and res_a.json()["status"] == "ENDED" and res_b.status_code == 200 and res_b.json()["status"] == "ENDED", f"{res_a.text} / {res_b.text}")
        check("concurrent end requests are idempotent (exactly one sets alreadyEnded=False)", {res_a.json()["alreadyEnded"], res_b.json()["alreadyEnded"]} == {False, True}, f"{res_a.json()} / {res_b.json()}")

        # Wait briefly for Socket.IO delivery
        for _ in range(25):
            if received_ended:
                break
            await asyncio.sleep(0.05)

        check("support receives real-time meeting:ended Socket.IO event", len(received_ended) >= 1 and received_ended[0]["roomName"] == room and received_ended[0]["endedBy"] == "CUSTOMER", str(received_ended))
        check("LiveKit RoomService.delete_room called for exact room", room in _StubRoomClient.deleted_rooms, str(_StubRoomClient.deleted_rooms))
        check("LiveKit room.send_data sent meeting_ended packet", any(r == room and b"meeting_ended" in d for r, d in _StubRoomClient.sent_data), str(_StubRoomClient.sent_data))

        # 4. Reconnect / late-join guards after ENDED
        tok_after = await http.get(f"/api/token", params={"room": room, "role": "teammate", "name": "Support"})
        check("GET /api/token blocks joining ENDED meeting (409)", tok_after.status_code == 409, f"{tok_after.status_code} {tok_after.text}")

        hb_res = await sio_client.call("call:heartbeat", {"room_name": room, "session_id": session_id})
        check("heartbeat sync returns ENDED meeting_status on reconnect", hb_res.get("ok") is True and (hb_res.get("meeting_status") or {}).get("status") == "ENDED", str(hb_res))

        room_st = await http.get(f"/api/support/meetings/room/{room}/status", headers=sp_hdr)
        check("support room status endpoint reports ENDED", room_st.status_code == 200 and room_st.json()["status"] == "ENDED", room_st.text)

        cust_st = await http.get(f"/api/session/{session_id}/status", params={"guest_token": guest_token})
        check("customer session status reports ENDED without guest_token", cust_st.status_code == 200 and cust_st.json()["status"] == "ENDED" and "guest_token" not in cust_st.json(), cust_st.text)

        # 5. Transcript & analytics preservation
        meetings_res = await http.get("/api/support/meetings", headers=sp_hdr)
        m_row = next((m for m in meetings_res.json() if m["id"] == session_id), None)
        check("meeting present in support history as ENDED", m_row is not None and m_row["status"] == "ENDED", str(m_row))

        tr_res = await http.get(f"/api/support/meetings/{session_id}/transcript", headers=sp_hdr)
        msgs = tr_res.json().get("messages", []) if tr_res.status_code == 200 else []
        raw_demo = store.session_for_room(room)
        raw_tr = list(raw_demo.transcript or []) if raw_demo else []
        end_events = [item for item in raw_tr if item.get("action") == "meeting_ended"]
        check(
            "transcript preserved with single SYSTEM meeting_ended event",
            len(msgs) >= 3
            and any("Meeting ended by customer" in m.get("content", "") for m in msgs)
            and len(end_events) == 1
            and end_events[0]["speaker"] == "SYSTEM",
            f"msgs={msgs} raw={raw_tr}",
        )

        # 6. Pending PINGED invitation cancelled when customer ends before accept
        sess2 = await http.post("/api/session", json={"name": "Customer Beta", "product_id": prod_id})
        s2 = sess2.json()
        esc2 = store.record_escalation(s2["room"], sp_id, "pricing", "Pending question")
        assert esc2
        received_cancelled.clear()
        with patch.object(calls.api, "LiveKitAPI", _StubLiveKitAPI):
            end2 = await http.post(f"/api/session/{s2['session_id']}/end", json={"guest_token": s2["guest_token"]})
        check("ending session cancels pending PINGED escalation", end2.status_code == 200 and end2.json()["status"] == "ENDED", end2.text)
        for _ in range(20):
            if received_cancelled:
                break
            await asyncio.sleep(0.05)
        check("call:cancelled emitted for pending invitation", any(c.get("invitation_id") == esc2 for c in received_cancelled), str(received_cancelled))

        acc_ended = await http.post(f"/api/support/handoff-requests/{esc2}/accept", headers=sp_hdr)
        check("accepting invitation for ENDED meeting rejected", acc_ended.status_code in {400, 409}, f"{acc_ended.status_code} {acc_ended.text}")

        await sio_client.disconnect()


def main() -> int:
    suffix = uuid.uuid4().hex[:6]
    cleanup(suffix)
    port = free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(50):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                break
        except OSError:
            time.sleep(0.1)
    try:
        asyncio.run(run_suite(f"http://127.0.0.1:{port}", suffix))
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        cleanup(suffix)
    return 1 if FAILURES else 0


if __name__ == "__main__":
    raise SystemExit(main())
