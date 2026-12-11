"""End-to-end tests for Support-to-Support Escalation (Multi-Specialist Meeting)."""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import httpx
import socketio
import uvicorn
from dotenv import load_dotenv
from sqlalchemy import select, text

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
load_dotenv(ROOT / ".env")

from app import calls, db, pdf_report, push, reports, store, support_portal  # noqa: E402
from app.models import DemoSession, Escalation, EscalationStatus, SessionStatus, User  # noqa: E402
from app.server import app  # noqa: E402
from app.takeover import SupportTakeoverCoordinator  # noqa: E402

FAILURES: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(("PASS " if ok else "FAIL ") + name + ("" if ok or not detail else f" — {detail}"))
    if not ok:
        FAILURES.append(name)


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def cleanup(suffix: str, storage_dir: Path) -> None:
    params = {"email": f"ms-test-{suffix}%", "url": f"%ms-test-{suffix}%", "room": f"demo-ms-{suffix}%"}
    with db.session_scope() as s:
        s.execute(text("""
            DELETE FROM push_subscriptions WHERE user_id IN (SELECT id FROM users WHERE email LIKE :email)
        """), params)
        s.execute(text("""
            DELETE FROM meeting_feedback WHERE meeting_id IN (
                SELECT id FROM demo_sessions WHERE room_name LIKE :room
                   OR product_id IN (SELECT id FROM products WHERE target_url LIKE :url)
            )
        """), params)
        s.execute(text("""
            DELETE FROM meeting_screenshots WHERE session_id IN (
                SELECT id FROM demo_sessions WHERE room_name LIKE :room
                   OR product_id IN (SELECT id FROM products WHERE target_url LIKE :url)
            )
        """), params)
        s.execute(text("""
            DELETE FROM meeting_reports WHERE meeting_id IN (
                SELECT id FROM demo_sessions WHERE room_name LIKE :room
                   OR product_id IN (SELECT id FROM products WHERE target_url LIKE :url)
            )
        """), params)
        s.execute(text("""
            DELETE FROM session_analytics WHERE session_id IN (
                SELECT id FROM demo_sessions WHERE room_name LIKE :room
                   OR product_id IN (SELECT id FROM products WHERE target_url LIKE :url)
            )
        """), params)
        s.execute(text("""
            DELETE FROM escalations WHERE session_id IN (
                SELECT id FROM demo_sessions WHERE room_name LIKE :room
                   OR product_id IN (SELECT id FROM products WHERE target_url LIKE :url)
            )
        """), params)
        s.execute(text("""
            DELETE FROM demo_sessions WHERE room_name LIKE :room
               OR product_id IN (SELECT id FROM products WHERE target_url LIKE :url)
        """), params)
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
    shutil.rmtree(storage_dir, ignore_errors=True)


async def run_suite(base_url: str, suffix: str) -> None:
    os.environ["BACKEND_INTERNAL_URL"] = base_url
    os.environ["MAX_SPECIALISTS_PER_MEETING"] = "3"
    os.environ["HANDOFF_TIMEOUT_SECONDS"] = "60"

    class _StubRoomClient:
        async def delete_room(self, req):
            return None

        async def send_data(self, req):
            return None

        async def list_participants(self, req):
            return type("Resp", (), {"participants": []})()

    class _StubLiveKitAPI:
        def __init__(self):
            self.room = _StubRoomClient()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    async with httpx.AsyncClient(base_url=base_url, timeout=15) as http:
        admin_res = await http.post("/api/auth/admin/login", json={
            "email": os.getenv("ADMIN_EMAIL", "admin@metamate.local"),
            "password": os.getenv("ADMIN_PASSWORD", "metamate-admin"),
        })
        check("admin login", admin_res.status_code == 200, admin_res.text)
        admin_hdr = {"authorization": f"Bearer {admin_res.json()['token']}"}

        async def mk_support(tag: str, dept: str = "Technical Support", avail: str = "AVAILABLE") -> tuple[dict, str]:
            email = f"ms-test-{suffix}-{tag}@example.com"
            r = await http.post("/api/admin/support-persons", headers=admin_hdr, json={
                "full_name": f"MS Support {tag.upper()}",
                "email": email,
                "password": "support-pass",
                "department": dept,
                "designation": "Senior Specialist",
            })
            assert r.status_code == 200, r.text
            sp = r.json()
            login = await http.post("/api/auth/support/login", json={"email": email, "password": "support-pass"})
            assert login.status_code == 200, login.text
            tok = login.json()["token"]
            await http.patch("/api/support/availability", headers={"authorization": f"Bearer {tok}"}, json={"availability_status": avail})
            return sp, tok

        sp_a, tok_a = await mk_support("a", "Sales")
        sp_b, tok_b = await mk_support("b", "Technical Support")
        sp_c, tok_c = await mk_support("c", "Product")
        sp_busy, tok_busy = await mk_support("busy", "Business Analyst", avail="BUSY")
        sp_unassigned, tok_unassigned = await mk_support("unassigned", "Pre-sales")

        prod = await http.post("/api/admin/products", headers=admin_hdr, json={
            "name": f"MS Product {suffix}",
            "url": f"https://ms-test-{suffix}.example.com",
            "support_person_ids": [sp_a["id"], sp_b["id"], sp_c["id"], sp_busy["id"]],
        })
        check("product onboarded with 4 assigned specialists", prod.status_code == 200, prod.text)
        prod_id = prod.json()["id"]
        prod_slug = prod.json()["slug"]

        # Helper to start a meeting and join Support Person A via initial handoff
        async def start_meeting_with_a(label: str) -> tuple[str, str, str]:
            sess = await http.post("/api/session", json={
                "name": f"Customer {label}",
                "email": f"cust-{label}@example.com",
                "product_slug": prod_slug,
            })
            assert sess.status_code == 200, sess.text
            sdata = sess.json()
            room_name = sdata["room"]
            session_id = sdata["session_id"]
            guest_token = sdata["guest_token"]
            store.mark_session_active(room_name)

            # Force handoff reservation specifically to A first (by temporarily keeping only A available or recording escalation for A)
            esc_id = store.record_escalation(room_name, sp_a["id"], "Customer needs pricing & technical help", "Help me")
            assert esc_id is not None
            acc_a = await http.post(f"/api/support/handoff-requests/{esc_id}/accept", headers={"authorization": f"Bearer {tok_a}"})
            assert acc_a.status_code == 200, acc_a.text
            return session_id, room_name, guest_token

        # 1. Connect Socket.IO clients for A and B
        sio_a = socketio.AsyncClient()
        sio_b = socketio.AsyncClient()
        b_events: list[tuple[str, dict]] = []
        a_events: list[tuple[str, dict]] = []

        @sio_b.on("call:incoming")
        async def _b_inc(data):
            b_events.append(("call:incoming", data))

        @sio_b.on("call:cancelled")
        async def _b_can(data):
            b_events.append(("call:cancelled", data))

        @sio_b.on("meeting:ended")
        async def _b_end(data):
            b_events.append(("meeting:ended", data))

        @sio_a.on("specialist:invite_updated")
        async def _a_upd(data):
            a_events.append(("specialist:invite_updated", data))

        @sio_a.on("meeting:ended")
        async def _a_end(data):
            a_events.append(("meeting:ended", data))

        await sio_a.connect(base_url, auth={"token": tok_a})
        await sio_b.connect(base_url, auth={"token": tok_b})

        session_id, room_name, guest_token = await start_meeting_with_a("m1")
        # Ensure A joins room group via heartbeat
        await sio_a.emit("call:heartbeat", {"room_name": room_name, "session_id": session_id})

        # 2. Security: unauthorized user (C not in meeting, or customer/unauthenticated) cannot list or invite
        unauth_list = await http.get(f"/api/support/meetings/{session_id}/eligible-specialists")
        check("unauthenticated eligible-specialists rejected", unauth_list.status_code in {401, 403})
        c_list = await http.get(f"/api/support/meetings/{session_id}/eligible-specialists", headers={"authorization": f"Bearer {tok_c}"})
        check("non-joined support person C cannot list eligible specialists", c_list.status_code == 403)
        c_inv = await http.post(
            f"/api/support/meetings/{session_id}/invite-specialist",
            headers={"authorization": f"Bearer {tok_c}"},
            json={"support_person_id": sp_b["id"], "reason": "test"},
        )
        check("non-joined support person C cannot invite specialist", c_inv.status_code == 403)

        # 3. A lists eligible specialists; verify B is AVAILABLE & can_invite, BUSY is disabled, unassigned excluded
        elig = await http.get(f"/api/support/meetings/{session_id}/eligible-specialists", headers={"authorization": f"Bearer {tok_a}"})
        check("A fetches eligible specialists", elig.status_code == 200, elig.text)
        specs = {s["id"]: s for s in elig.json()["specialists"]}
        check("B is listed as AVAILABLE and can_invite", specs[sp_b["id"]]["can_invite"] is True and specs[sp_b["id"]]["effective_availability"] == "AVAILABLE")
        check("BUSY person cannot be invited", specs[sp_busy["id"]]["can_invite"] is False and specs[sp_busy["id"]]["effective_availability"] == "BUSY")
        check("unassigned specialist excluded by product isolation", sp_unassigned["id"] not in specs)

        # 4. A cannot invite BUSY person or unassigned person via API
        inv_busy = await http.post(
            f"/api/support/meetings/{session_id}/invite-specialist",
            headers={"authorization": f"Bearer {tok_a}"},
            json={"support_person_id": sp_busy["id"], "reason": "Need BA"},
        )
        check("inviting BUSY specialist rejected with 409", inv_busy.status_code == 409)
        inv_unassigned = await http.post(
            f"/api/support/meetings/{session_id}/invite-specialist",
            headers={"authorization": f"Bearer {tok_a}"},
            json={"support_person_id": sp_unassigned["id"], "reason": "Need security"},
        )
        check("inviting unassigned specialist rejected with 403", inv_unassigned.status_code == 403)

        # 5. A invites B -> B receives call:incoming with inviter metadata; B declines -> A remains connected, no cascade to C
        b_events.clear()
        a_events.clear()
        inv_b1 = await http.post(
            f"/api/support/meetings/{session_id}/invite-specialist",
            headers={"authorization": f"Bearer {tok_a}"},
            json={"support_person_id": sp_b["id"], "reason": "Need deep-dive on SSO"},
        )
        check("A invites B successfully", inv_b1.status_code == 200, inv_b1.text)
        inv1_id = inv_b1.json()["invitation_id"]
        await asyncio.sleep(0.25)
        inc_evs = [p for ev, p in b_events if ev == "call:incoming" and p["invitation_id"] == inv1_id]
        check("B received incoming specialist invite via Socket.IO with inviter name", len(inc_evs) == 1 and inc_evs[0].get("invited_by_name") == "MS Support A")

        # Duplicate invite to B while pending is rejected
        dup_b = await http.post(
            f"/api/support/meetings/{session_id}/invite-specialist",
            headers={"authorization": f"Bearer {tok_a}"},
            json={"support_person_id": sp_b["id"], "reason": "Duplicate"},
        )
        check("duplicate pending invite to B rejected with 409", dup_b.status_code == 409)

        dec_b1 = await http.post(f"/api/support/handoff-requests/{inv1_id}/decline", headers={"authorization": f"Bearer {tok_b}"})
        check("B declines invitation cleanly", dec_b1.status_code == 200 and dec_b1.json().get("next_invitation_id") is None, dec_b1.text)
        await asyncio.sleep(0.2)
        check("A notified of decline and stays in active meeting", any(p.get("status") == "DECLINED" for _, p in a_events))
        st_after_dec = store.session_status_by_room(room_name)
        check("meeting still ESCALATED with A active after B declines", st_after_dec is not None and st_after_dec["status"] == "ESCALATED")

        # 6. A invites B again, invitation expires -> reservation released, no cascade
        inv_b2 = await http.post(
            f"/api/support/meetings/{session_id}/invite-specialist",
            headers={"authorization": f"Bearer {tok_a}"},
            json={"support_person_id": sp_b["id"], "reason": "Retry SSO invite"},
        )
        assert inv_b2.status_code == 200, inv_b2.text
        inv2_id = inv_b2.json()["invitation_id"]
        with db.session_scope() as s:
            row = s.get(Escalation, uuid.UUID(inv2_id))
            assert row is not None
            row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=5)
        expired_items = await calls.sweep_expired_calls()
        check("expired specialist invite swept and released", any(it["invitation_id"] == inv2_id for it in expired_items))
        with db.session_scope() as s:
            row = s.get(Escalation, uuid.UUID(inv2_id))
            check("expired invite marked EXPIRED", row is not None and row.status == EscalationStatus.EXPIRED)
            c_ping = s.scalar(select(Escalation).where(Escalation.session_id == uuid.UUID(session_id), Escalation.teammate_id == uuid.UUID(sp_c["id"])))
            check("declined/expired specialist invite does NOT auto-cascade to C", c_ping is None)

        # 7. A invites B and cancels -> B receives call:cancelled and reservation released
        b_events.clear()
        inv_b3 = await http.post(
            f"/api/support/meetings/{session_id}/invite-specialist",
            headers={"authorization": f"Bearer {tok_a}"},
            json={"support_person_id": sp_b["id"], "reason": "Cancel test"},
        )
        assert inv_b3.status_code == 200
        inv3_id = inv_b3.json()["invitation_id"]
        can_res = await http.post(
            f"/api/support/meetings/{session_id}/invitations/{inv3_id}/cancel",
            headers={"authorization": f"Bearer {tok_a}"},
        )
        check("A cancels pending invitation", can_res.status_code == 200 and can_res.json()["status"] == "CANCELLED")
        await asyncio.sleep(0.2)
        check("B received call:cancelled", any(ev == "call:cancelled" and p["invitation_id"] == inv3_id for ev, p in b_events))

        # 8. LiveKit token generation failure releases reservation!
        inv_b4 = await http.post(
            f"/api/support/meetings/{session_id}/invite-specialist",
            headers={"authorization": f"Bearer {tok_a}"},
            json={"support_person_id": sp_b["id"], "reason": "Token failure test"},
        )
        assert inv_b4.status_code == 200
        inv4_id = inv_b4.json()["invitation_id"]
        with patch.object(calls, "issue_livekit_token", side_effect=RuntimeError("livekit key error")):
            acc_fail = await http.post(f"/api/support/handoff-requests/{inv4_id}/accept", headers={"authorization": f"Bearer {tok_b}"})
        check("LiveKit token generation failure returns 500", acc_fail.status_code == 500)
        with db.session_scope() as s:
            row4 = s.get(Escalation, uuid.UUID(inv4_id))
            check("failed accept sets FAILED and releases reservation", row4 is not None and row4.status == EscalationStatus.FAILED)

        # 9. Socket.IO disconnect for B does NOT mark invitation failed; B can sync on reconnect/active API and accept into SAME room!
        await sio_b.disconnect()
        await asyncio.sleep(0.15)
        inv_b5 = await http.post(
            f"/api/support/meetings/{session_id}/invite-specialist",
            headers={"authorization": f"Bearer {tok_a}"},
            json={"support_person_id": sp_b["id"], "reason": "Offline Socket.IO sync test"},
        )
        check("invite succeeds while B Socket.IO is disconnected", inv_b5.status_code == 200, inv_b5.text)
        inv5_id = inv_b5.json()["invitation_id"]
        active_b = await http.get("/api/support/handoff-requests/active", headers={"authorization": f"Bearer {tok_b}"})
        check(
            "B recovers pending invite via /active while Socket.IO was offline",
            active_b.status_code == 200 and (active_b.json().get("active_call") or {}).get("invitation_id") == inv5_id,
        )
        await sio_b.connect(base_url, auth={"token": tok_b})
        await asyncio.sleep(0.2)
        acc_b5 = await http.post(f"/api/support/handoff-requests/{inv5_id}/accept", headers={"authorization": f"Bearer {tok_b}"})
        check(
            "B accepts and joins the EXACT SAME LiveKit room",
            acc_b5.status_code == 200 and acc_b5.json()["room_name"] == room_name and bool(acc_b5.json()["token"]),
            acc_b5.text,
        )

        # Duplicate accept prevented
        dup_acc_b5 = await http.post(f"/api/support/handoff-requests/{inv5_id}/accept", headers={"authorization": f"Bearer {tok_b}"})
        check("duplicate invitation acceptance rejected", dup_acc_b5.status_code == 409)

        # Already-in-meeting specialist B cannot be invited again
        inv_b_dup = await http.post(
            f"/api/support/meetings/{session_id}/invite-specialist",
            headers={"authorization": f"Bearer {tok_a}"},
            json={"support_person_id": sp_b["id"], "reason": "Already joined"},
        )
        check("already-joined specialist B cannot be invited again", inv_b_dup.status_code == 409)

        # B also appears in /api/support/meetings
        b_meetings = await http.get("/api/support/meetings", headers={"authorization": f"Bearer {tok_b}"})
        check("B sees shared meeting in /api/support/meetings", any(m["id"] == session_id for m in b_meetings.json()))

        # 10. Participant limit check (MAX_SPECIALISTS_PER_MEETING=3 -> A + B active, invite C fills 3rd slot, 4th blocked!)
        inv_c = await http.post(
            f"/api/support/meetings/{session_id}/invite-specialist",
            headers={"authorization": f"Bearer {tok_a}"},
            json={"support_person_id": sp_c["id"], "reason": "Product question"},
        )
        check("C invited as 3rd specialist within limit", inv_c.status_code == 200)
        inv_c_id = inv_c.json()["invitation_id"]
        # Cancel C so C stays free for concurrent test, after checking 4th slot limit
        await http.patch("/api/support/availability", headers={"authorization": f"Bearer {tok_busy}"}, json={"availability_status": "AVAILABLE"})
        inv_over = await http.post(
            f"/api/support/meetings/{session_id}/invite-specialist",
            headers={"authorization": f"Bearer {tok_a}"},
            json={"support_person_id": sp_busy["id"], "reason": "Over limit"},
        )
        check("4th specialist invite blocked when limit reached", inv_over.status_code == 409)
        await http.post(f"/api/support/meetings/{session_id}/invitations/{inv_c_id}/cancel", headers={"authorization": f"Bearer {tok_a}"})

        # 11. Two concurrent meetings cannot reserve the same specialist C simultaneously
        sess2 = await http.post("/api/session", json={"name": "Concurrent Customer", "product_slug": prod_slug})
        assert sess2.status_code == 200
        s2_id = sess2.json()["session_id"]
        s2_room = sess2.json()["room"]
        s2_gt = sess2.json()["guest_token"]
        store.mark_session_active(s2_room)
        # Join sp_busy into meeting 2 as initiator
        esc_m2 = store.record_escalation(s2_room, sp_busy["id"], "M2 help", "M2 help")
        assert esc_m2 is not None
        acc_m2 = await http.post(f"/api/support/handoff-requests/{esc_m2}/accept", headers={"authorization": f"Bearer {tok_busy}"})
        assert acc_m2.status_code == 200

        r_conc1, r_conc2 = await asyncio.gather(
            http.post(f"/api/support/meetings/{session_id}/invite-specialist", headers={"authorization": f"Bearer {tok_a}"}, json={"support_person_id": sp_c["id"], "reason": "Race 1"}),
            http.post(f"/api/support/meetings/{s2_id}/invite-specialist", headers={"authorization": f"Bearer {tok_busy}"}, json={"support_person_id": sp_c["id"], "reason": "Race 2"}),
        )
        statuses = sorted([r_conc1.status_code, r_conc2.status_code])
        check("concurrent invites to same specialist allow exactly one 200 and one 409", statuses == [200, 409], str(statuses))
        # Clean up meeting 2
        with patch.object(calls.api, "LiveKitAPI", return_value=_StubLiveKitAPI()):
            await http.post(f"/api/session/{s2_id}/end", json={"guest_token": s2_gt, "reason": "CUSTOMER_ENDED"})
            if r_conc1.status_code == 200:
                await http.post(f"/api/support/meetings/{session_id}/invitations/{r_conc1.json()['invitation_id']}/cancel", headers={"authorization": f"Bearer {tok_a}"})

        # 12. Independent departure + AI pause/resume via SupportTakeoverCoordinator
        ai_resumes: list[tuple[str, str]] = []
        mode_changes: list[str] = []

        async def _noop_left(_ident, _name):
            return None

        async def _mark_left(name: str, user_id: str = ""):
            return store.mark_teammate_left(room_name, name, user_id=user_id)

        async def _is_active():
            st = store.session_status_by_room(room_name)
            return bool(st and st["status"] not in {"ENDED", "COMPLETED", "FAILED"})

        async def _resume_media():
            mode_changes.append("active")

        async def _get_ctx():
            return store.recent_conversation_context(room_name)

        async def _resume_ai(name: str, ctx_txt: str):
            ai_resumes.append((name, ctx_txt))

        async def _ok(_name: str):
            return None

        async def _fail(_name: str, _exc: Exception):
            return None

        coord = SupportTakeoverCoordinator(
            room_name=room_name,
            grace_seconds=0.0,
            notify_left_fn=_noop_left,
            mark_left_db_fn=_mark_left,
            is_meeting_active_fn=_is_active,
            resume_media_fn=_resume_media,
            get_context_fn=_get_ctx,
            resume_ai_fn=_resume_ai,
            on_resume_succeeded_fn=_ok,
            on_resume_failed_fn=_fail,
        )
        # Add actual conversation messages from Customer, AI, A, and B
        store.append_transcript(room_name, "PROSPECT", "How does SSO role mapping work?", speaker_name="Customer m1")
        store.append_transcript(room_name, "AGENT", "Let me bring in our specialist to walk through SSO.", speaker_name="MetaMate AI")
        store.append_transcript(room_name, "SUPPORT_PERSON", "Hi, I am Support A. Let me invite Support B for SAML claims.", speaker_name="MS Support A", user_id=sp_a["id"])
        store.append_transcript(room_name, "SUPPORT_PERSON", "Hi, I am Support B. SAML groups map directly to roles.", speaker_name="MS Support B", user_id=sp_b["id"])
        store.append_transcript(room_name, "TEAMMATE", "open sso settings", "teammate_command", speaker_name="MS Support B", user_id=sp_b["id"])

        await coord.handle_join("teammate-a", "MS Support A", sp_a["id"])
        await coord.handle_join("teammate-b", "MS Support B", sp_b["id"])

        # A leaves while B and customer remain -> AI stays paused, B stays active!
        await coord.mark_explicit_leaving("teammate-a", sp_a["id"])
        await coord.handle_disconnect("teammate-a", "MS Support A", user_id=sp_a["id"], disconnect_reason="CLIENT_INITIATED")
        check("when A leaves while B present, AI does NOT resume", len(ai_resumes) == 0)
        st_mid = store.session_status_by_room(room_name)
        check("when A leaves while B present, meeting stays ESCALATED", st_mid is not None and st_mid["status"] == "ESCALATED")
        with db.session_scope() as s:
            b_open = s.scalar(select(Escalation).where(Escalation.session_id == uuid.UUID(session_id), Escalation.teammate_id == uuid.UUID(sp_b["id"]), Escalation.left_at.is_(None)))
            a_closed = s.scalar(select(Escalation).where(Escalation.session_id == uuid.UUID(session_id), Escalation.teammate_id == uuid.UUID(sp_a["id"]), Escalation.left_at.is_not(None)))
            check("A reservation released while B reservation stays open", a_closed is not None and b_open is not None)

        # B leaves -> AI resumes with persisted conversation context!
        await coord.mark_explicit_leaving("teammate-b", sp_b["id"])
        await coord.handle_disconnect("teammate-b", "MS Support B", user_id=sp_b["id"], disconnect_reason="CLIENT_INITIATED")
        check("when last specialist B leaves, AI resumes automatically", len(ai_resumes) == 1)
        check("AI resume context includes A and B dialogue", "MS Support A" in ai_resumes[0][1] and "SAML groups" in ai_resumes[0][1], ai_resumes[0][1])
        st_ai = store.session_status_by_room(room_name)
        check("meeting returns to ACTIVE after all specialists leave", st_ai is not None and st_ai["status"] == "ACTIVE")

        # 13. Re-inviting A after A left works (historical record kept, A is available again!)
        inv_a_again = await http.post(
            f"/api/support/meetings/{session_id}/invite-specialist",
            headers={"authorization": f"Bearer {tok_a}"},
            json={"support_person_id": sp_b["id"], "reason": "A is not in meeting now"},
        )
        check("A cannot invite after A has left the meeting", inv_a_again.status_code == 403)

        # 14. Customer ends meeting -> disconnects everyone, cancels pending invites, prevents post-end invites
        a_events.clear()
        b_events.clear()
        with patch.object(calls.api, "LiveKitAPI", return_value=_StubLiveKitAPI()):
            end_res = await http.post(f"/api/session/{session_id}/end", json={"guest_token": guest_token, "reason": "CUSTOMER_ENDED"})
        check("customer ends meeting cleanly", end_res.status_code == 200 and end_res.json()["status"] == "ENDED")

        post_end_inv = await http.post(
            f"/api/support/meetings/{session_id}/invite-specialist",
            headers={"authorization": f"Bearer {tok_a}"},
            json={"support_person_id": sp_b["id"], "reason": "Too late"},
        )
        check("cannot invite after meeting ends", post_end_inv.status_code == 409)

        # 15. Transcript & Admin report & PDF include BOTH A and B with metadata, without internal commands/logs
        tr_res = await http.get(f"/api/support/meetings/{session_id}/transcript", headers={"authorization": f"Bearer {tok_b}"})
        check("B can read meeting transcript", tr_res.status_code == 200)
        tr_msgs = tr_res.json()["messages"]
        tr_speakers = {m["speaker_name"] for m in tr_msgs}
        check("transcript records A and B distinct speaker names", "MS Support A" in tr_speakers and "MS Support B" in tr_speakers, str(tr_speakers))

        # Generate report deterministically
        fake_llm_json = json.dumps({
            "executive_summary": {
                "why_customer_joined": "Evaluate SSO role mapping",
                "main_topics_discussed": ["SSO role mapping"],
                "product_features_demonstrated": ["SSO Settings"],
                "important_customer_questions": ["How does SSO role mapping work?"],
                "main_explanations_provided": ["SAML groups map directly to roles."],
                "overall_outcome": "Customer question answered by A and B.",
                "not_discussed": [],
            },
            "customer_requirements": [],
            "product_features_demonstrated": [],
            "questions_and_answers": [
                {
                    "customer_question": "How does SSO role mapping work?",
                    "answer_provided": "SAML groups map directly to roles.",
                    "answered_by": "SUPPORT_PERSON",
                    "resolution_status": "RESOLVED",
                    "conversation_refs": [1, 3, 4],
                }
            ],
            "support_person_communication": {
                "support_person_name": "MS Support A, MS Support B",
                "reason_for_assistance": "SSO configuration",
                "explanation_provided": "A brought in B who explained SAML group mapping.",
                "follow_up_clarifications": "None needed",
                "question_resolved": "Yes",
                "conversation_refs": [3, 4],
            },
            "support_person_contributions": [
                {
                    "support_person_name": "MS Support A",
                    "reason_for_assistance": "Initial escalation",
                    "explanation_provided": "Triaged SSO request and escalated to Support B.",
                    "follow_up_clarifications": "Not discussed",
                    "question_resolved": "Yes",
                    "conversation_refs": [3],
                },
                {
                    "support_person_name": "MS Support B",
                    "reason_for_assistance": "Need deep-dive on SSO",
                    "explanation_provided": "Explained that SAML groups map directly to roles.",
                    "follow_up_clarifications": "Not discussed",
                    "question_resolved": "Yes",
                    "conversation_refs": [4],
                },
            ],
            "unanswered_questions": [],
            "customer_feedback": {"summary_note": "Positive"},
            "follow_up_actions": [],
        })
        with patch.object(reports, "_invoke_llm_json", return_value=(fake_llm_json, "mock", "mock-model")), \
             patch.object(pdf_report, "generate_and_store_pdf", return_value=("mock-key.pdf", "mock.pdf", 1234)):
            await reports.generate_report_for_meeting(session_id, force_retry=True)

        rep_res = await http.get(f"/api/admin/meetings/{session_id}/report", headers=admin_hdr)
        check("admin report endpoint returns 200", rep_res.status_code == 200, rep_res.text)
        rep_data = rep_res.json()
        comm_texts = [c["text"] for c in rep_data["transcript"]]
        check("admin transcript excludes internal teammate_command", "open sso settings" not in comm_texts)
        sp_list = rep_data.get("support_participants") or []
        sp_names = [p["name"] for p in sp_list]
        check("admin report includes both MS Support A and MS Support B", "MS Support A" in sp_names and "MS Support B" in sp_names, str(sp_names))
        b_meta = next((p for p in sp_list if p["name"] == "MS Support B"), {})
        check("B report metadata preserves inviter, reason, join/leave times", b_meta.get("invited_by") == "MS Support A" and bool(b_meta.get("joined_at")) and bool(b_meta.get("left_at")), str(b_meta))

        html_out = pdf_report.build_report_html(rep_data["report_data"], include_images=False)
        check("PDF HTML includes Participating Support Specialists and both A and B", "Participating Support Specialists" in html_out and "MS Support A" in html_out and "MS Support B" in html_out)

        # Admin filter by support_person finds meetings where B joined as invited specialist
        filtered_reports = await http.get(f"/api/admin/reports?support_person={sp_b['id']}", headers=admin_hdr)
        check("admin reports filter by B finds multi-specialist meeting", any(r["meeting_id"] == session_id for r in filtered_reports.json()["data"]))

        await sio_a.disconnect()
        await sio_b.disconnect()


def main() -> int:
    if not db.enabled():
        print("SKIP multi-specialist tests: DATABASE_URL not set")
        return 0
    suffix = uuid.uuid4().hex[:8]
    storage_dir = ROOT / f".test-storage-ms-{suffix}"
    os.environ["STORAGE_ROOT"] = str(storage_dir)
    store.init_and_seed()
    port = free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.05)

    try:
        asyncio.run(run_suite(f"http://127.0.0.1:{port}", suffix))
    finally:
        server.should_exit = True
        t.join(timeout=5)
        cleanup(suffix, storage_dir)

    if FAILURES:
        print(f"\n{len(FAILURES)} failure(s): {', '.join(FAILURES)}")
        return 1
    print("\nAll multi-specialist escalation tests passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
