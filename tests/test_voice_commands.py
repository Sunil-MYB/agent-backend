"""Voice & typed command tests: intent classification, live LLM tool calls, handoff deduplication, cancellation, and termination."""
from __future__ import annotations

import asyncio
import os
import shutil
import socket
import sys
import threading
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import socketio
import uvicorn
from dotenv import load_dotenv
from livekit.agents import llm as lk_llm
from sqlalchemy import select, text

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
load_dotenv(ROOT / ".env")

from app import calls, db, explore, store  # noqa: E402
from app.agent import MetaMate, _post_internal, build_llm, classify_voice_intent  # noqa: E402
from app.models import DemoSession, Escalation, EscalationStatus  # noqa: E402
from app.server import app  # noqa: E402

FAILURES: list[str] = []
_REAL_GETADDRINFO = socket.getaddrinfo


def _deterministic_getaddrinfo(host, port, *args, **kwargs):
    if isinstance(host, str) and host.lower() == "example.com":
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]
    return _REAL_GETADDRINFO(host, port, *args, **kwargs)


def check(name: str, ok: bool, detail: str = "") -> None:
    print(("PASS " if ok else "FAIL ") + name + ("" if ok or not detail else f" — {detail}"))
    if not ok:
        FAILURES.append(name)


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def cleanup(suffix: str, storage_dir: Path) -> None:
    params = {"email": f"vc-test-{suffix}%", "url": f"%vc-test-{suffix}%", "room": f"demo-vc-{suffix}%"}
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

    # 1. Structured intent classification across all 6 intents + ambiguous/negated utterances
    human_phrases = [
        "I need to talk to a person.",
        "Can someone from your team help me?",
        "I want to speak with your support team.",
        "Can I talk to a human?",
        "I need technical assistance.",
        "Please connect me with someone.",
        "I want to speak to your team.",
        "I need a human",
        "Connect me to support",
        "I need a person",
    ]
    for phrase in human_phrases:
        res = classify_voice_intent(phrase)
        check(f"Intent REQUEST_HUMAN: {phrase}", res.intent == "REQUEST_HUMAN" and not res.is_ambiguous, str(res))

    end_phrases = [
        "End the call.",
        "Please end this meeting.",
        "I'm done.",
        "I want to leave.",
        "That's all, thank you.",
        "You can end the meeting now.",
    ]
    for phrase in end_phrases:
        res = classify_voice_intent(phrase)
        check(f"Intent END_MEETING: {phrase}", res.intent == "END_MEETING" and not res.is_ambiguous, str(res))

    ambiguous_phrases = [
        "I don't want to end the call yet.",
        "Can we discuss when to end the call?",
        "I am not ready to leave.",
        "I already talked with support person.",
    ]
    for phrase in ambiguous_phrases:
        res = classify_voice_intent(phrase)
        check(f"Ambiguous/negated ignored: {phrase}", res.intent not in {"END_MEETING", "REQUEST_HUMAN"} and res.is_ambiguous, str(res))

    cancel_res = classify_voice_intent("Cancel the support request")
    check("Intent CANCEL_HANDOFF", cancel_res.intent == "CANCEL_HANDOFF", str(cancel_res))
    cont_res = classify_voice_intent("Continue the demo and show me reports")
    check("Intent CONTINUE_DEMO", cont_res.intent == "CONTINUE_DEMO", str(cont_res))
    gen_res = classify_voice_intent("How does inventory tracking work?")
    check("Intent GENERAL_QUESTION (not misclassified as human handoff)", gen_res.intent == "GENERAL_QUESTION", str(gen_res))

    # 2. Live LLM tool calling verification (when API keys are available)
    if os.getenv("GROQ_API_KEY") or os.getenv("GOOGLE_API_KEY"):
        llm_inst = build_llm()
        sample_bot = MetaMate(SimpleNamespace(), SimpleNamespace(name="r"), {"name": "Sunil"}, "ParaBank")

        async def _llm_tools(prompt: str) -> list[str]:
            ctx = lk_llm.ChatContext()
            ctx.add_message(role="system", content=sample_bot.instructions)
            ctx.add_message(role="user", content=prompt)
            async with llm_inst.chat(chat_ctx=ctx, tools=sample_bot.tools) as st:
                chunks = [c async for c in st]
            return [getattr(tc, "name", "") for c in chunks if c.delta for tc in (c.delta.tool_calls or [])]

        for label, prompt, expected in [
            ("Voice: I need a human", "I need a human", "bring_in_human"),
            ("Voice: Connect me to support", "Connect me to support", "bring_in_human"),
            ("Voice: End the call", "End the call.", "end_meeting"),
            ("Voice: I'm done", "I'm done.", "end_meeting"),
            ("Typed: I need a person", "I need a person", "bring_in_human"),
        ]:
            try:
                called = await _llm_tools(prompt)
                check(f"LLM tool call [{label}]", expected in called, str(called))
            except Exception as exc:
                check(f"LLM tool call [{label}]", False, str(exc))

    # 3. End-to-end tool registration, handoff deduplication, CANCEL_HANDOFF, no available specialist, backend error handling, & termination
    async with httpx.AsyncClient(base_url=base_url, timeout=30) as http:
        admin_res = await http.post("/api/auth/admin/login", json={
            "email": os.getenv("ADMIN_EMAIL", "admin@metamate.local"),
            "password": os.getenv("ADMIN_PASSWORD", "metamate-admin"),
        })
        assert admin_res.status_code == 200, admin_res.text
        admin_hdr = {"authorization": f"Bearer {admin_res.json()['token']}"}

        sp_email = f"vc-test-{suffix}-sp@example.com"
        sp = (await http.post("/api/admin/support-persons", headers=admin_hdr, json={
            "full_name": f"VC Support {suffix}",
            "email": sp_email,
            "password": "support-pass",
            "department": "Technical Support",
        })).json()
        sp_tok = (await http.post("/api/auth/support/login", json={"email": sp_email, "password": "support-pass"})).json()["token"]
        sp_hdr = {"authorization": f"Bearer {sp_tok}"}
        await http.patch("/api/support/availability", headers=sp_hdr, json={"availability_status": "AVAILABLE"})

        prod = (await http.post("/api/admin/products", headers=admin_hdr, json={
            "name": f"VC Product {suffix}",
            "url": f"https://example.com/vc-test-{suffix}/app",
            "support_person_ids": [sp["id"]],
        })).json()

        with patch.object(explore.socket, "getaddrinfo", _deterministic_getaddrinfo):
            sess = (await http.post("/api/session", json={
                "name": "Voice Customer",
                "email": "voice@example.com",
                "product_url": f"https://example.com/vc-test-{suffix}/app",
            })).json()
        room, sid, gt = sess["room"], sess["session_id"], sess["guest_token"]
        store.mark_session_active(room)

        sio_sp = socketio.AsyncClient()
        incoming: list[dict] = []
        cancelled: list[dict] = []
        ended_events: list[dict] = []
        sio_sp.on("call:incoming", lambda d: incoming.append(d))
        sio_sp.on("call:cancelled", lambda d: cancelled.append(d))
        sio_sp.on("meeting:ended", lambda d: ended_events.append(d))
        await sio_sp.connect(base_url, auth={"token": sp_tok}, transports=["websocket", "polling"])

        async def _shutdown_cb(ended_by: str, reason: str):
            with patch.object(calls.api, "LiveKitAPI", _StubLiveKitAPI):
                await _post_internal("/api/internal/calls/end", {
                    "room_name": room,
                    "ended_by": ended_by,
                    "reason": reason,
                })

        fake_room = SimpleNamespace(
            name=room,
            local_participant=SimpleNamespace(publish_data=lambda *_a, **_kw: asyncio.sleep(0)),
        )
        bot = MetaMate(SimpleNamespace(), fake_room, {"name": "Voice Customer"}, prod["name"], end_meeting_cb=_shutdown_cb)

        tool_names = {getattr(getattr(t, "info", None), "name", "") for t in bot.tools}
        check("Registered MetaMate tools include bring_in_human and end_meeting", {"bring_in_human", "end_meeting"}.issubset(tool_names), str(tool_names))

        # Trigger handoff via bring_in_human twice concurrently/sequentially -> deduplicates!
        r1, r2 = await asyncio.gather(
            bot.bring_in_human(None, "support", "I need a human"),
            bot.bring_in_human(None, "support", "I need a human"),
        )
        check("Duplicate voice command produces only 1 Socket.IO call:incoming", len(incoming) == 1, f"count={len(incoming)}")
        check("Second call acknowledges already pending specialist cleanly", "already been alerted" in (r1 + r2).lower() or "alerted" in (r1 + r2).lower(), f"{r1} | {r2}")

        with db.session_scope() as s:
            esc_count = len(s.scalars(select(Escalation).where(Escalation.session_id == uuid.UUID(sid))).all())
            check("Exactly 1 Escalation created for duplicate command", esc_count == 1, f"esc_count={esc_count}")

        # Cancel pending handoff cleanly
        ok_cancel, st_cancel, body_cancel = await _post_internal("/api/internal/calls/cancel", {
            "room_name": room,
            "reason": "Customer cancelled support request",
        })
        check("CANCEL_HANDOFF cancels pending escalation cleanly", ok_cancel and st_cancel == 200 and (body_cancel or {}).get("cancelled") == 1, str(body_cancel))

        # No available specialist -> graceful message
        await http.patch("/api/support/availability", headers=sp_hdr, json={"availability_status": "OFFLINE"})
        none_msg = await bot.bring_in_human(None, "support", "Connect me to support")
        check("No available specialist returns honest message", "no assigned specialist is available" in none_msg.lower(), none_msg)

        # Backend API failure handling without crashing
        ok_fail, st_fail, _ = await _post_internal("/api/internal/calls/end", {"room_name": ""})
        check("Backend internal API validation failure handled gracefully without raising", not ok_fail and st_fail == 400, f"ok={ok_fail} st={st_fail}")

        # End call via voice tool + repeat idempotently
        end_msg = await bot.end_meeting(None, "CUSTOMER_ENDED")
        check("Voice end_meeting confirms briefly", "ending the meeting" in end_msg.lower(), end_msg)
        for _ in range(30):
            if (store.session_status_by_room(room) or {}).get("status") == "ENDED":
                break
            await asyncio.sleep(0.15)
        check("Meeting ended cleanly via voice end_meeting", (store.session_status_by_room(room) or {}).get("status") == "ENDED")

        # Repeated end request is idempotent
        again = await http.post(f"/api/session/{sid}/end", json={"guest_token": gt})
        check("Already-ended repeat termination returns alreadyEnded=True", again.status_code == 200 and again.json().get("alreadyEnded") is True, again.text)
        await sio_sp.disconnect()


def main() -> int:
    suffix = uuid.uuid4().hex[:6]
    storage_dir = ROOT / f"storage_vc_test_{suffix}"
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
