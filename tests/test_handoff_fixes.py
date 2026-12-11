"""Comprehensive tests for role/fallback selection, product URL matching, reservation cleanup, concurrency, calendar policy, and end-to-end voice handoff/termination."""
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
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import socketio
import uvicorn
from dotenv import load_dotenv
from sqlalchemy import select, text

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
load_dotenv(ROOT / ".env")

from app import calls, db, escalation, explore, gcal, reports, store, support_portal  # noqa: E402
from app.agent import MetaMate, is_voice_end_meeting_request, is_voice_human_handoff_request  # noqa: E402
from app.models import DemoSession, Escalation, EscalationStatus, RecordStatus, SessionStatus, User, UserRole  # noqa: E402
from app.server import app  # noqa: E402

_REAL_GETADDRINFO = socket.getaddrinfo


def _deterministic_getaddrinfo(host, port, *args, **kwargs):
    if isinstance(host, str) and host.lower() == "example.com":
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]
    return _REAL_GETADDRINFO(host, port, *args, **kwargs)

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
    params = {"email": f"hf-test-{suffix}%", "url": f"%hf-test-{suffix}%", "room": f"demo-hf-{suffix}%"}
    with db.session_scope() as s:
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
    os.environ["ALLOW_UNREGISTERED_PRODUCT_URLS"] = "true"
    os.environ["LIVE_CALL_RESPECT_CALENDAR_BUSY"] = "false"

    class _StubRoomClient:
        async def delete_room(self, req):
            return None

        async def send_data(self, req):
            return None

    class _StubLiveKitAPI:
        def __init__(self, *_a, **_kw):
            self.room = _StubRoomClient()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

    with patch.object(explore.socket, "getaddrinfo", _deterministic_getaddrinfo):
        await _run_suite_inner(base_url, suffix, _StubLiveKitAPI)


async def _run_suite_inner(base_url: str, suffix: str, _StubLiveKitAPI) -> None:
    async with httpx.AsyncClient(base_url=base_url, timeout=30) as http:
        admin_res = await http.post("/api/auth/admin/login", json={
            "email": os.getenv("ADMIN_EMAIL", "admin@metamate.local"),
            "password": os.getenv("ADMIN_PASSWORD", "metamate-admin"),
        })
        assert admin_res.status_code == 200, admin_res.text
        admin_hdr = {"authorization": f"Bearer {admin_res.json()['token']}"}

        async def mk_support(tag: str, dept: str = "Pre-sales") -> tuple[dict, str, dict]:
            email = f"hf-test-{suffix}-{tag}@example.com"
            r = await http.post("/api/admin/support-persons", headers=admin_hdr, json={
                "full_name": f"HF Support {tag.upper()}",
                "email": email,
                "password": "support-pass",
                "department": dept,
            })
            assert r.status_code == 200, r.text
            login = await http.post("/api/auth/support/login", json={"email": email, "password": "support-pass"})
            tok = login.json()["token"]
            hdr = {"authorization": f"Bearer {tok}"}
            await http.patch("/api/support/availability", headers=hdr, json={"availability_status": "AVAILABLE"})
            return r.json(), tok, hdr

        sp_a, tok_a, hdr_a = await mk_support("a", "Technical Support")
        sp_b, tok_b, hdr_b = await mk_support("b", "Sales")

        # ------------------------------------------------------------------
        # B. Product URL Matching & Normalization
        # ------------------------------------------------------------------
        prod_1 = (await http.post("/api/admin/products", headers=admin_hdr, json={
            "name": f"HF Alpha {suffix}",
            "url": f"https://example.com/hf-test-{suffix}/alpha/?tier=pro&tenant=acme",
            "support_person_ids": [sp_a["id"]],
        })).json()
        prod_2 = (await http.post("/api/admin/products", headers=admin_hdr, json={
            "name": f"HF Beta {suffix}",
            "url": f"https://example.com/hf-test-{suffix}/beta/",
            "support_person_ids": [sp_b["id"]],
        })).json()
        prod_no_support = (await http.post("/api/admin/products", headers=admin_hdr, json={
            "name": f"HF Fallback {suffix}",
            "url": f"https://example.com/hf-test-{suffix}/fallback",
            "support_person_ids": [],
        })).json()

        # Homepage normalized URL match (uppercase host, :443, reordered query params, no trailing slash)
        hp_sess = await http.post("/api/session", json={
            "name": "HP Match",
            "product_url": f"HTTPS://EXAMPLE.COM:443/hf-test-{suffix}/alpha?tenant=acme&tier=pro",
        })
        check("B1/B3/B4 homepage normalized URL resolves exact product_id", hp_sess.status_code == 200 and hp_sess.json().get("product_name") == prod_1["name"], hp_sess.text)
        hp_demo = store.session_for_room(hp_sess.json()["room"])
        check("B1 DemoSession.product_id stores prod_1 (not oldest OrangeHRM)", hp_demo is not None and str(hp_demo.product_id) == prod_1["id"])

        # Different query param must NOT match prod_1 (tenant/query isolation)
        other_q = await http.post("/api/session", json={
            "name": "Other Tenant Query",
            "product_url": f"https://example.com/hf-test-{suffix}/alpha?tenant=other&tier=pro",
        })
        other_q_demo = store.session_for_room(other_q.json()["room"])
        check("B4/B5 differing query parameter does NOT misbind to prod_1 or OrangeHRM", other_q.status_code == 200 and other_q_demo is not None and other_q_demo.product_id is None, str(other_q_demo and other_q_demo.product_id))

        # Unregistered URL strict mode returns 400 rather than attaching oldest product
        with patch.dict(os.environ, {"ALLOW_UNREGISTERED_PRODUCT_URLS": "false"}):
            strict_unreg = await http.post("/api/session", json={
                "name": "Unregistered Strict",
                "product_url": f"https://example.com/hf-test-{suffix}/unknown-site",
            })
            check("B5 strict unregistered URL rejected instead of attaching oldest product", strict_unreg.status_code == 400, strict_unreg.text)

        # Clean up probe sessions before reservation checks
        for rname in [hp_sess.json()["room"], other_q.json()["room"]]:
            store.complete_session(rname)

        # ------------------------------------------------------------------
        # A. Role Eligibility & Fallback Selection & Topic Prioritization
        # ------------------------------------------------------------------
        # Unrelated topic on product with no assignments -> fallback still selects AVAILABLE SUPPORT_PERSON
        room_fb = f"demo-hf-{suffix}-fb"
        store.open_demo_session(room_fb, "FB Prospect", "", "", "gt-fb", product_id=prod_no_support["id"])
        store.mark_session_active(room_fb)
        # Ensure sp_b is BUSY so sp_a is selected despite unrelated topic
        await http.patch("/api/support/availability", headers=hdr_b, json={"availability_status": "BUSY"})
        fb_members = store.team_members() or []
        check("A1/A2 store.team_members() includes AVAILABLE SUPPORT_PERSON", any(m["user_id"] == sp_a["id"] for m in fb_members))
        fb_res = await escalation.request_human(
            topic="obscure_unmatched_topic",
            reason="Completely general question without keywords",
            room=room_fb,
            prospect={"name": "FB Prospect"},
        )
        fb_selected_user = None
        if fb_res.get("escalation_id"):
            with db.session_scope() as s:
                fb_esc = s.get(Escalation, uuid.UUID(fb_res["escalation_id"]))
                if fb_esc and fb_esc.teammate_id:
                    fb_selected_user = s.get(User, fb_esc.teammate_id)
                    if fb_selected_user:
                        s.expunge(fb_selected_user)
        check(
            "A2/A6 fallback selects AVAILABLE SUPPORT_PERSON even without matching topic keyword",
            fb_res["mode"] == "live" and fb_selected_user is not None and fb_selected_user.role == UserRole.SUPPORT_PERSON,
            str(fb_res),
        )
        store.complete_session(room_fb)
        await http.patch("/api/support/availability", headers=hdr_b, json={"availability_status": "AVAILABLE"})

        # Offline & Busy excluded
        await http.patch("/api/support/availability", headers=hdr_a, json={"availability_status": "OFFLINE"})
        room_off = f"demo-hf-{suffix}-off"
        store.open_demo_session(room_off, "Off Prospect", "", "", "gt-off", product_id=prod_1["id"])
        store.mark_session_active(room_off)
        off_res = await escalation.request_human(topic="tech", reason="bug", room=room_off, prospect={"name": "Off Prospect"})
        check("A4 OFFLINE Support Person excluded for assigned product", off_res["mode"] == "none", str(off_res))
        store.complete_session(room_off)
        await http.patch("/api/support/availability", headers=hdr_a, json={"availability_status": "AVAILABLE"})

        # ------------------------------------------------------------------
        # C. Reservation Cleanup: Decline, Expiry, Cancel, Early Leave, Failed Dispatch, Zombie Reconcile
        # ------------------------------------------------------------------
        # 1. Decline restores ACTIVE and releases reservation
        room_dec = f"demo-hf-{suffix}-dec"
        store.open_demo_session(room_dec, "Decline Cust", "", "", "gt-dec", product_id=prod_1["id"])
        store.mark_session_active(room_dec)
        dec_call = await escalation.request_human(topic="bug", reason="Need support", room=room_dec, prospect={"name": "Decline Cust"})
        check("C5 escalation initially ESCALATED", (store.session_status_by_room(room_dec) or {}).get("status") == "ESCALATED")
        await http.post(f"/api/support/handoff-requests/{dec_call['escalation_id']}/decline", headers=hdr_a)
        check("C5 decline restores parent session to ACTIVE & frees sp_a", (store.session_status_by_room(room_dec) or {}).get("status") == "ACTIVE")
        with db.session_scope() as s:
            check("C5 sp_a is no longer in _reserved_ids after decline", uuid.UUID(sp_a["id"]) not in support_portal._reserved_ids(s))
        # D2: a declined earlier invitation does NOT permanently block a fresh explicit customer request
        reinv_call = await escalation.request_human(topic="bug", reason="Please try again", room=room_dec, prospect={"name": "Decline Cust"})
        check("D2 fresh request can re-invite previously declined Support Person", reinv_call["mode"] == "live" and reinv_call["owner"] == sp_a["full_name"], str(reinv_call))
        store.complete_session(room_dec)

        # 2. Failed webhook dispatch marks FAILED, restores ACTIVE, frees reservation
        room_fail = f"demo-hf-{suffix}-fail"
        store.open_demo_session(room_fail, "Fail Hook", "", "", "gt-fh", product_id=prod_1["id"])
        store.mark_session_active(room_fail)
        with patch.object(escalation, "_notify_incoming_call", return_value=False):
            fail_res = await escalation.request_human(topic="tech", reason="Test webhook fail", room=room_fail, prospect={"name": "Fail Hook"})
        check("C8 failed webhook returns none and does not falsely claim notified", fail_res["mode"] == "none", str(fail_res))
        check("C8 failed webhook restores parent session to ACTIVE", (store.session_status_by_room(room_fail) or {}).get("status") == "ACTIVE")
        with db.session_scope() as s:
            esc_row = s.scalar(select(Escalation).join(DemoSession).where(DemoSession.room_name == room_fail))
            check("C8 escalation marked FAILED & sp_a freed", esc_row is not None and esc_row.status == EscalationStatus.FAILED and uuid.UUID(sp_a["id"]) not in support_portal._reserved_ids(s))
        store.complete_session(room_fail)

        # 3. Early Leave frees Support Person for Customer B while Customer A stays ACTIVE & preserves history
        room_cust_a = f"demo-hf-{suffix}-ca"
        sess_a = (await http.post("/api/session", json={"name": "Customer A", "product_url": f"https://example.com/hf-test-{suffix}/alpha?tenant=acme&tier=pro"})).json()
        room_cust_a = sess_a["room"]
        sid_a, gt_a = sess_a["session_id"], sess_a["guest_token"]
        store.mark_session_active(room_cust_a)
        call_a = await escalation.request_human(topic="bug", reason="Help A", room=room_cust_a, prospect={"name": "Customer A"})
        dash_ring = (await http.get("/api/support/dashboard", headers=hdr_a)).json()
        check("K1 dashboard shows RINGING while PINGED invitation is pending", dash_ring.get("effective_availability") == "RINGING" and dash_ring.get("in_active_call") is False, str(dash_ring))
        acc_a = await http.post(f"/api/support/handoff-requests/{call_a['escalation_id']}/accept", headers=hdr_a)
        check("C1 Support A accepted Customer A", acc_a.status_code == 200)
        dash_busy = (await http.get("/api/support/dashboard", headers=hdr_a)).json()
        check("K2 dashboard shows effective BUSY & in_active_call while Support A is in meeting", dash_busy.get("effective_availability") == "BUSY" and dash_busy.get("in_active_call") is True, str(dash_busy))
        with db.session_scope() as s:
            check("C1 sp_a is reserved while active in Customer A", uuid.UUID(sp_a["id"]) in support_portal._reserved_ids(s))

        # Support A leaves while Customer A continues demo!
        store.mark_teammate_left(room_cust_a, sp_a["full_name"], user_id=sp_a["id"])
        dash_free = (await http.get("/api/support/dashboard", headers=hdr_a)).json()
        check("K3 dashboard restores effective AVAILABLE after Support A leaves", dash_free.get("effective_availability") == "AVAILABLE" and dash_free.get("in_active_call") is False, str(dash_free))
        reqs_a = (await http.get("/api/support/handoff-requests", headers=hdr_a)).json()
        req_a_row = next((r for r in reqs_a if r["id"] == call_a["escalation_id"]), None)
        check("K4 handoff-requests exposes left_at so left calls are not shown as active", req_a_row is not None and bool(req_a_row.get("left_at")), str(req_a_row))
        check("C2 Customer A stays ACTIVE & preserves assigned_teammate_id for history", (store.session_status_by_room(room_cust_a) or {}).get("status") == "ACTIVE" and (store.session_status_by_room(room_cust_a) or {}).get("assignedTeammateId") == sp_a["id"])
        with db.session_scope() as s:
            check("C2/C3 sp_a reservation immediately released after leaving", uuid.UUID(sp_a["id"]) not in support_portal._reserved_ids(s))

        # Customer C requests sp_a while Customer A is STILL ACTIVE -> succeeds!
        room_cust_c = f"demo-hf-{suffix}-cc"
        store.open_demo_session(room_cust_c, "Customer C", "", "", "gt-cc", product_id=prod_1["id"])
        store.mark_session_active(room_cust_c)
        call_c = await escalation.request_human(topic="bug", reason="Help C", room=room_cust_c, prospect={"name": "Customer C"})
        check("C3 departed Support A immediately available for Customer C", call_c["mode"] == "live" and call_c["owner"] == sp_a["full_name"], str(call_c))
        store.complete_session(room_cust_c)

        # End Customer A and verify historical assigned_teammate_id still in report!
        with patch.object(calls.api, "LiveKitAPI", _StubLiveKitAPI):
            await http.post(f"/api/session/{sid_a}/end", json={"guest_token": gt_a})
        rep_a = (await http.get(f"/api/admin/meetings/{sid_a}/report", headers=admin_hdr)).json()
        check("C4 original Customer A report retains Support A historical name", rep_a.get("support_person_name") == sp_a["full_name"], str(rep_a.get("support_person_name")))

        # 4. Zombie reconciliation vs active long-running call
        room_z = f"demo-hf-{suffix}-zombie"
        s_z = store.open_demo_session(room_z, "Zombie", "", "", "gt-z", product_id=prod_1["id"])
        store.mark_session_active(room_z)
        z_call = await escalation.request_human(topic="bug", reason="Zombie test", room=room_z, prospect={"name": "Zombie"})
        await http.post(f"/api/support/handoff-requests/{z_call['escalation_id']}/accept", headers=hdr_a)
        # Backdate joined_at past stale threshold
        with db.session_scope() as s:
            esc_z = s.scalar(select(Escalation).where(Escalation.id == uuid.UUID(z_call["escalation_id"])))
            esc_z.joined_at = datetime.now(timezone.utc) - timedelta(minutes=10)
        # Active presence in LiveKit -> MUST NOT expire long-running call!
        kept = support_portal.reconcile_stale_reservations(
            room_presence={room_z: {sp_a["id"]}},
            heartbeats={sp_a["id"]: time.time()},
            stale_seconds=60.0,
        )
        check("C10 long-running active session NOT expired when LiveKit participant present", kept == 0)
        # Absent in LiveKit & stale heartbeat -> MUST release zombie reservation!
        released = support_portal.reconcile_stale_reservations(
            room_presence={room_z: None},
            heartbeats={},
            stale_seconds=60.0,
        )
        with db.session_scope() as s:
            check("C9 zombie reconciliation releases orphan reservation when room absent in LiveKit", released == 1 and uuid.UUID(sp_a["id"]) not in support_portal._reserved_ids(s))
        store.complete_session(room_z)

        # ------------------------------------------------------------------
        # D. Concurrency: Simultaneous Requests for One Support Person
        # ------------------------------------------------------------------
        room_d1 = f"demo-hf-{suffix}-d1"
        room_d2 = f"demo-hf-{suffix}-d2"
        store.open_demo_session(room_d1, "Conc 1", "", "", "gt-d1", product_id=prod_1["id"])
        store.open_demo_session(room_d2, "Conc 2", "", "", "gt-d2", product_id=prod_1["id"])
        store.mark_session_active(room_d1)
        store.mark_session_active(room_d2)

        r_d1, r_d2 = await asyncio.gather(
            escalation.request_human(topic="tech", reason="Concurrent 1", room=room_d1, prospect={"name": "Conc 1"}),
            escalation.request_human(topic="tech", reason="Concurrent 2", room=room_d2, prospect={"name": "Conc 2"}),
        )
        modes = sorted([r_d1["mode"], r_d2["mode"]])
        check("D1/D2 simultaneous requests reserve sp_a for ONLY ONE customer", modes == ["live", "none"], f"{r_d1} | {r_d2}")
        store.complete_session(room_d1)
        store.complete_session(room_d2)

        # ------------------------------------------------------------------
        # E. Calendar Policy Verification
        # ------------------------------------------------------------------
        now = datetime.now(timezone.utc)
        busy_blocks = [(now - timedelta(minutes=5), now + timedelta(minutes=25))]
        room_cal = f"demo-hf-{suffix}-cal"
        store.open_demo_session(room_cal, "Cal Cust", "", "", "gt-cal", product_id=prod_1["id"])
        store.mark_session_active(room_cal)
        with patch.object(gcal, "connected", return_value=True), patch.object(gcal, "busy_blocks", return_value=busy_blocks):
            # Default policy (LIVE_CALL_RESPECT_CALENDAR_BUSY=false): AVAILABLE dashboard still rings live!
            with patch.dict(os.environ, {"LIVE_CALL_RESPECT_CALENDAR_BUSY": "false"}):
                cal_live = await escalation.request_human(topic="tech", reason="Cal live", room=room_cal, prospect={"name": "Cal Cust"})
            check("E3/E4 overlapping gcal event does NOT suppress live call when LIVE_CALL_RESPECT_CALENDAR_BUSY=false", cal_live["mode"] == "live", str(cal_live))
            store.complete_session(room_cal)

            # Explicit blocking policy (LIVE_CALL_RESPECT_CALENDAR_BUSY=true): books follow-up & releases reservation!
            room_cal2 = f"demo-hf-{suffix}-cal2"
            store.open_demo_session(room_cal2, "Cal Block", "", "", "gt-cal2", product_id=prod_1["id"])
            store.mark_session_active(room_cal2)
            with patch.dict(os.environ, {"LIVE_CALL_RESPECT_CALENDAR_BUSY": "true"}):
                cal_sched = await escalation.request_human(topic="tech", reason="Cal sched", room=room_cal2, prospect={"name": "Cal Block"})
            with db.session_scope() as s:
                check("E3/E5 calendar-blocking policy schedules follow-up AND releases PINGED reservation", cal_sched["mode"] == "scheduled" and uuid.UUID(sp_a["id"]) not in support_portal._reserved_ids(s), str(cal_sched))
            store.complete_session(room_cal2)

        # ------------------------------------------------------------------
        # F. End-to-End Voice Flow + Voice end_meeting Tool + Socket.IO + Report
        # ------------------------------------------------------------------
        sio_sp = socketio.AsyncClient()
        incoming_events: list[dict] = []
        sio_sp.on("call:incoming", lambda d: incoming_events.append(d))
        await sio_sp.connect(base_url, auth={"token": tok_b}, transports=["websocket", "polling"])

        pos_sess = (await http.post("/api/session", json={
            "name": "Journey Prospect",
            "email": "journey@example.com",
            "product_url": f"https://example.com/hf-test-{suffix}/beta",
        })).json()
        pos_room, pos_sid, pos_gt = pos_sess["room"], pos_sess["session_id"], pos_sess["guest_token"]
        store.mark_session_active(pos_room)
        store.append_transcript(pos_room, "PROSPECT", "I need to talk to a real person")

        ended_via_voice: list[tuple[str, str]] = []

        async def _fake_shutdown(ended_by: str, reason: str):
            with patch.object(calls.api, "LiveKitAPI", _StubLiveKitAPI):
                await calls.terminate_meeting(room_name=pos_room, ended_by=ended_by, reason=reason)
            ended_via_voice.append((ended_by, reason))

        fake_room = SimpleNamespace(
            name=pos_room,
            local_participant=SimpleNamespace(publish_data=lambda *_a, **_kw: asyncio.sleep(0)),
        )
        fake_browser = SimpleNamespace()
        bot = MetaMate(fake_browser, fake_room, {"name": "Journey Prospect"}, prod_2["name"], end_meeting_cb=_fake_shutdown)
        check(
            "F5b voice intent detector catches direct human requests & ignores past/negative",
            is_voice_human_handoff_request("No. No. I want to talk with support person now.")
            and is_voice_human_handoff_request("Again, connect with support person.")
            and not is_voice_human_handoff_request("I already talked with support person.")
            and not is_voice_human_handoff_request("I don't want to talk to support yet")
            and not is_voice_human_handoff_request("Let's talk with the AI agent about accounts"),
        )
        check(
            "F13b voice end detector catches explicit end & ignores ambiguous/negated remarks",
            is_voice_end_meeting_request("Okay. End the call.")
            and not is_voice_end_meeting_request("I don't want to end the demo yet.")
            and not is_voice_end_meeting_request("Should we end the call?"),
        )
        esc_msg = await bot.escalate("sales", "Customer asked to talk to a real person")
        check("F5/F6 voice bring_in_human selects Beta Support B & dispatches live incoming call", bot.last_escalation is not None and bot.last_escalation["mode"] == "live" and sp_b["full_name"] in esc_msg, esc_msg)

        for _ in range(25):
            if incoming_events:
                break
            await asyncio.sleep(0.05)
        check("F6 Support B received Socket.IO call:incoming", len(incoming_events) == 1 and incoming_events[0]["room_name"] == pos_room, str(incoming_events))

        acc_b = await sio_sp.call("call:accept", {"invitation_id": bot.last_escalation["escalation_id"]})
        check("F7 Support B accepts invitation into same LiveKit room", acc_b.get("ok") is True and acc_b.get("room_name") == pos_room)
        store.append_transcript(pos_room, "TEAMMATE", "Sure, I shared my screen to walk through Beta pricing.")

        # F10-F12 Support B leaves early -> freed cleanly while customer continues with AI
        store.mark_teammate_left(pos_room, sp_b["full_name"], user_id=sp_b["id"])
        store.append_transcript(pos_room, "SYSTEM", "MetaMate AI resumed the conversation", "ai_resumed")

        # F12b Customer requests support AGAIN on the same call -> support person can accept cleanly!
        store.append_transcript(pos_room, "PROSPECT", "Again, I want to talk with support team")
        esc_round2 = await bot.escalate("sales", "Again, I want to talk with support team")
        check("F12b re-escalation after support left succeeds", bot.last_escalation is not None and bot.last_escalation["mode"] == "live", esc_round2)
        acc_b_round2 = await sio_sp.call("call:accept", {"invitation_id": bot.last_escalation["escalation_id"]})
        check("F12c support person can accept Round 2 call without false conflict", acc_b_round2.get("ok") is True and acc_b_round2.get("room_name") == pos_room, str(acc_b_round2))
        store.mark_teammate_left(pos_room, sp_b["full_name"], user_id=sp_b["id"])
        store.append_transcript(pos_room, "SYSTEM", "MetaMate AI resumed the conversation", "ai_resumed")
        store.append_transcript(pos_room, "PROSPECT", "End the call")

        # F13 Voice end_meeting tool triggers termination pipeline
        confirm_txt = await bot.end_meeting(None, "CUSTOMER_ENDED")
        check("F13 voice end_meeting confirms briefly", "ending the meeting" in confirm_txt.lower(), confirm_txt)
        for _ in range(30):
            if ended_via_voice:
                break
            await asyncio.sleep(0.15)
        check("F14 voice end_meeting ended session cleanly", (store.session_status_by_room(pos_room) or {}).get("status") == "ENDED")

        fb_submit = await http.post(f"/api/session/{pos_sid}/feedback", json={
            "guest_token": pos_gt,
            "overall_rating": 5,
            "demo_usefulness_rating": 5,
            "ai_experience_rating": 5,
            "support_experience_rating": 5,
            "liked_about_demo": "Seamless AI and Support B handover!",
        })
        check("F15 customer submits post-call feedback after voice termination", fb_submit.status_code == 200 and fb_submit.json()["feedback"]["status"] == "SUBMITTED")
        await sio_sp.disconnect()


def main() -> int:
    suffix = uuid.uuid4().hex[:6]
    storage_dir = ROOT / f"storage_hf_test_{suffix}"
    os.environ["STORAGE_ROOT"] = str(storage_dir)
    store.init_and_seed()
    cleanup(suffix, storage_dir)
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
        cleanup(suffix, storage_dir)
    return 1 if FAILURES else 0


if __name__ == "__main__":
    raise SystemExit(main())

