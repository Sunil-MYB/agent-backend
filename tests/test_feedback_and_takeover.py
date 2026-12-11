"""End-to-end tests for post-call customer feedback, report/PDF refresh, and Support Person departure + AI takeover."""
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
from pathlib import Path
from unittest.mock import patch

import httpx
import uvicorn
from dotenv import load_dotenv
from sqlalchemy import func, select, text

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
load_dotenv(ROOT / ".env")

from app import calls, db, pdf_report, reports, store  # noqa: E402
from app.models import MeetingFeedback  # noqa: E402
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
    params = {"email": f"fb-test-{suffix}%", "url": f"%fb-test-{suffix}%"}
    with db.session_scope() as s:
        s.execute(text("""
            DELETE FROM meeting_feedback WHERE meeting_id IN (
                SELECT id FROM demo_sessions WHERE product_id IN (SELECT id FROM products WHERE target_url LIKE :url)
            )
        """), params)
        s.execute(text("""
            DELETE FROM meeting_screenshots WHERE session_id IN (
                SELECT id FROM demo_sessions WHERE product_id IN (SELECT id FROM products WHERE target_url LIKE :url)
            )
        """), params)
        s.execute(text("""
            DELETE FROM meeting_reports WHERE meeting_id IN (
                SELECT id FROM demo_sessions WHERE product_id IN (SELECT id FROM products WHERE target_url LIKE :url)
            )
        """), params)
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
    shutil.rmtree(storage_dir, ignore_errors=True)


async def test_takeover_unit_scenarios(prod_id: str, sp_id: str) -> None:
    # A. Explicit departure & reconnect cancellation & idempotency & AI resume failure
    room_a = f"demo-tk-{uuid.uuid4().hex[:6]}"
    saved = store.open_demo_session(room_a, "Maya Buyer", "maya@example.com", "demo", "gt-maya", product_id=prod_id)
    assert saved is not None
    store.mark_session_active(room_a)
    store.append_transcript(room_a, "PROSPECT", "Can I customize billing rules?")
    store.append_transcript(room_a, "AGENT", "Let me bring in our billing specialist.")
    store.record_escalation(room_a, sp_id, "billing rules", "Can I customize billing rules?")
    store.mark_teammate_joined(room_a, "TK Support")
    store.append_transcript(room_a, "TEAMMATE", "TK Support joined the call", "participant_joined")
    store.append_transcript(room_a, "TEAMMATE", "Yes, custom billing rules are configurable per plan.")

    left_events: list[tuple[str, str]] = []
    media_resumed = 0
    ai_resumes: list[tuple[str, str]] = []
    succeeded: list[str] = []
    failed: list[str] = []

    async def notify_left(identity: str, name: str):
        left_events.append((identity, name))

    async def mark_left_db(name: str):
        return store.mark_teammate_left(room_a, name)

    async def is_active():
        st = store.session_status_by_room(room_a)
        return bool(st and st["status"] not in {"ENDED", "COMPLETED", "FAILED"})

    async def resume_media():
        nonlocal media_resumed
        media_resumed += 1

    async def get_context():
        return store.recent_conversation_context(room_a)

    async def resume_ai(name: str, ctx_txt: str):
        ai_resumes.append((name, ctx_txt))

    async def on_ok(name: str):
        succeeded.append(name)
        store.append_transcript(room_a, "SYSTEM", "MetaMate AI resumed the conversation", "ai_resumed")

    async def on_fail(name: str, exc: Exception):
        failed.append(f"{name}:{exc}")
        store.append_transcript(room_a, "SYSTEM", "AI failed to resume", "ai_resume_failed")

    # 1. Temporary network disconnect + reconnect with NEW LiveKit identity for same user_id
    coord = SupportTakeoverCoordinator(
        room_name=room_a,
        grace_seconds=0.35,
        notify_left_fn=notify_left,
        mark_left_db_fn=mark_left_db,
        is_meeting_active_fn=is_active,
        resume_media_fn=resume_media,
        get_context_fn=get_context,
        resume_ai_fn=resume_ai,
        on_resume_succeeded_fn=on_ok,
        on_resume_failed_fn=on_fail,
    )
    await coord.handle_join("teammate-111", "TK Support", sp_id)
    await coord.handle_disconnect("teammate-111", "TK Support", user_id=sp_id, disconnect_reason="TRANSPORT_FAILURE")
    reconnected = await coord.handle_join("teammate-222", "TK Support", sp_id)
    await asyncio.sleep(0.45)
    check("reconnect during grace cancels takeover", reconnected is True and len(ai_resumes) == 0 and len(left_events) == 0, str(ai_resumes))

    # 2. Explicit Leave Call + duplicate disconnect events -> single idempotent takeover with conversation context
    await coord.mark_explicit_leaving("teammate-222", sp_id)
    await coord.handle_disconnect("teammate-222", "TK Support", user_id=sp_id, disconnect_reason="CLIENT_INITIATED")
    await coord.handle_disconnect("teammate-222", "TK Support", user_id=sp_id, disconnect_reason="UNKNOWN")
    check("explicit leave triggers immediate single idempotent AI takeover", media_resumed == 1 and len(ai_resumes) == 1 and len(succeeded) == 1, f"resumes={len(ai_resumes)}")
    check("takeover receives persisted conversation context including support dialogue", "custom billing rules" in ai_resumes[0][1].lower(), ai_resumes[0][1])

    st_after = store.session_status_by_room(room_a)
    check("customer session stays ACTIVE (not ended) after support leaves", st_after is not None and st_after["status"] == "ACTIVE", str(st_after))

    # Subsequent dialogue after takeover saved cleanly
    store.append_transcript(room_a, "PROSPECT", "Great, how do exports work?")
    store.append_transcript(room_a, "AGENT", "Let me show you the CSV export button right here.")

    # Verify timeline and dialogue extraction on ended session
    store.end_demo_session(room_name=room_a, ended_by="CUSTOMER", reason="CUSTOMER_ENDED", guest_token="gt-maya", require_guest_token=True)
    raw = store.session_for_room(room_a)
    tl = reports.extract_meeting_timeline(raw.transcript if raw else [])
    events = [e["event"] for e in tl]
    check("timeline records joined -> support_left -> ai_resumed -> meeting_ended", events == ["participant_joined", "support_left", "ai_resumed", "meeting_ended"], str(events))

    # 3. Support leaves AFTER customer ended -> NO AI resume
    ai_calls_ended = 0

    async def resume_should_not_run(_name: str, _ctx: str):
        nonlocal ai_calls_ended
        ai_calls_ended += 1

    coord_ended = SupportTakeoverCoordinator(
        room_name=room_a,
        grace_seconds=0.0,
        notify_left_fn=notify_left,
        mark_left_db_fn=mark_left_db,
        is_meeting_active_fn=is_active,
        resume_media_fn=resume_media,
        get_context_fn=get_context,
        resume_ai_fn=resume_should_not_run,
        on_resume_succeeded_fn=on_ok,
        on_resume_failed_fn=on_fail,
    )
    await coord_ended.handle_join("teammate-333", "TK Support", sp_id)
    await coord_ended.handle_disconnect("teammate-333", "TK Support", user_id=sp_id, disconnect_reason="CLIENT_INITIATED")
    check("support departure after ended meeting skips AI takeover", ai_calls_ended == 0)

    # 4. Customer ends while support grace timer is running -> cancel_all prevents takeover
    room_race = f"demo-tk-race-{uuid.uuid4().hex[:5]}"
    store.open_demo_session(room_race, "Race Buyer", "", "demo", "gt-race", product_id=prod_id)
    store.mark_session_active(room_race)
    race_ai_called = 0

    async def race_ai(_name: str, _ctx: str):
        nonlocal race_ai_called
        race_ai_called += 1

    coord_race = SupportTakeoverCoordinator(
        room_name=room_race,
        grace_seconds=0.3,
        notify_left_fn=notify_left,
        mark_left_db_fn=lambda name: asyncio.to_thread(store.mark_teammate_left, room_race, name),
        is_meeting_active_fn=lambda: asyncio.to_thread(lambda: (store.session_status_by_room(room_race) or {}).get("status") not in {"ENDED", "COMPLETED", "FAILED"}),
        resume_media_fn=resume_media,
        get_context_fn=lambda: asyncio.sleep(0, result=""),
        resume_ai_fn=race_ai,
        on_resume_succeeded_fn=on_ok,
        on_resume_failed_fn=on_fail,
    )
    await coord_race.handle_join("teammate-r1", "TK Support", sp_id)
    await coord_race.handle_disconnect("teammate-r1", "TK Support", user_id=sp_id, disconnect_reason="UNKNOWN")
    await coord_race.cancel_all()
    await asyncio.sleep(0.35)
    check("customer ending cancels pending support grace takeover", race_ai_called == 0)

    # 5. AI Agent resume failure handled gracefully with ai_resume_failed timeline
    room_fail = f"demo-tk-fail-{uuid.uuid4().hex[:5]}"
    store.open_demo_session(room_fail, "Fail Buyer", "", "demo", "gt-fail", product_id=prod_id)
    store.mark_session_active(room_fail)
    fail_recorded: list[str] = []

    async def failing_ai(_name: str, _ctx: str):
        raise RuntimeError("Groq 503 temporary outage")

    async def fail_hook(name: str, exc: Exception):
        fail_recorded.append(str(exc))
        store.append_transcript(room_fail, "SYSTEM", "AI takeover failed", "ai_resume_failed")

    coord_fail = SupportTakeoverCoordinator(
        room_name=room_fail,
        grace_seconds=0.05,
        notify_left_fn=notify_left,
        mark_left_db_fn=lambda name: asyncio.to_thread(store.mark_teammate_left, room_fail, name),
        is_meeting_active_fn=lambda: asyncio.to_thread(lambda: (store.session_status_by_room(room_fail) or {}).get("status") not in {"ENDED", "COMPLETED", "FAILED"}),
        resume_media_fn=resume_media,
        get_context_fn=lambda: asyncio.sleep(0, result="Customer: Hello"),
        resume_ai_fn=failing_ai,
        on_resume_succeeded_fn=on_ok,
        on_resume_failed_fn=fail_hook,
    )
    await coord_fail.handle_join("teammate-f1", "TK Support", sp_id)
    await coord_fail.handle_disconnect("teammate-f1", "TK Support", user_id=sp_id, disconnect_reason="TRANSPORT_FAILURE")
    await asyncio.sleep(0.15)
    raw_fail = store.session_for_room(room_fail)
    tl_fail = reports.extract_meeting_timeline(raw_fail.transcript if raw_fail else [])
    check("AI resume failure handled gracefully and logs ai_resume_failed", len(fail_recorded) == 1 and any(e["event"] == "ai_resume_failed" for e in tl_fail))


async def run_suite(base_url: str, suffix: str) -> None:
    llm_calls = 0

    async def fake_llm(context: dict, validation_error: str = "") -> tuple[str, str, str]:
        nonlocal llm_calls
        llm_calls += 1
        comms = context.get("communication") or []
        seq = comms[0]["seq"] if comms else 1
        payload = {
            "executive_summary": {
                "why_customer_joined": "Evaluate MetaMate product workflow",
                "main_topics_discussed": ["Demo features"],
                "product_features_demonstrated": ["Dashboard"],
                "important_customer_questions": ["How does export work?"],
                "main_explanations_provided": ["Demonstrated CSV export"],
                "overall_outcome": "Customer completed the demo",
                "not_discussed": ["Custom pricing"],
            },
            "customer_requirements": [],
            "product_features_demonstrated": [],
            "questions_and_answers": [],
            "support_person_communication": (
                {
                    "support_person_name": context.get("support_name") or "Support",
                    "reason_for_assistance": "Billing customization",
                    "explanation_provided": "Explained custom billing rules",
                    "follow_up_clarifications": "Not discussed",
                    "question_resolved": "Yes",
                    "conversation_refs": [seq],
                }
                if context.get("support_participated")
                else None
            ),
            "unanswered_questions": [],
            "customer_feedback": {
                "positive_feedback": [],
                "concerns": [],
                "objections": [],
                "feature_requests": [],
                "complaints": [],
                "summary_note": "Not enough information",
            },
            "follow_up_actions": [],
        }
        return json.dumps(payload), "groq", "mock-llm"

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

    async with httpx.AsyncClient(base_url=base_url, timeout=30) as http:
        admin_res = await http.post("/api/auth/admin/login", json={
            "email": os.getenv("ADMIN_EMAIL", "admin@metamate.local"),
            "password": os.getenv("ADMIN_PASSWORD", "metamate-admin"),
        })
        assert admin_res.status_code == 200, admin_res.text
        admin_hdr = {"authorization": f"Bearer {admin_res.json()['token']}"}

        sp_email = f"fb-test-{suffix}@example.com"
        sp_res = await http.post("/api/admin/support-persons", headers=admin_hdr, json={
            "full_name": "FB Support One",
            "email": sp_email,
            "password": "support-pass",
            "department": "Pre-sales",
        })
        assert sp_res.status_code == 200, sp_res.text
        sp_id = sp_res.json()["id"]

        prod_res = await http.post("/api/admin/products", headers=admin_hdr, json={
            "name": f"FB Product {suffix}",
            "url": f"https://example.com/fb-test-{suffix}",
            "support_person_ids": [sp_id],
        })
        assert prod_res.status_code == 200, prod_res.text
        prod_id = prod_res.json()["id"]

        # Run takeover coordinator unit & DB integration checks
        await test_takeover_unit_scenarios(prod_id, sp_id)

        # ------------------------------------------------------------------
        # Feedback Scenario 1: Active session rejects feedback + bad token rejected
        # ------------------------------------------------------------------
        s1 = (await http.post("/api/session", json={"name": "Alice Review", "product_id": prod_id})).json()
        sid1, room1, gt1 = s1["session_id"], s1["room"], s1["guest_token"]
        store.mark_session_active(room1)
        store.append_transcript(room1, "PROSPECT", "Can you explain reports?")
        store.append_transcript(room1, "AGENT", "Yes, reports export directly to PDF.")
        store.mark_teammate_joined(room1, "FB Support One")
        store.append_transcript(room1, "TEAMMATE", "Happy to clarify report permissions.")
        store.mark_teammate_left(room1, "FB Support One")
        store.append_transcript(room1, "SYSTEM", "MetaMate AI resumed the conversation", "ai_resumed")
        store.append_transcript(room1, "PROSPECT", "Thanks, looks great!")

        active_fb = await http.post(f"/api/session/{sid1}/feedback", json={"guest_token": gt1, "overall_rating": 5})
        check("blocks feedback while meeting is ACTIVE (409)", active_fb.status_code == 409, active_fb.text)

        bad_tok = await http.get(f"/api/session/{sid1}/feedback", params={"guest_token": "invalid-tok"})
        check("blocks unauthorized feedback context read (403)", bad_tok.status_code == 403, str(bad_tok.status_code))

        # End meeting & let report + PDF complete BEFORE submitting feedback
        with patch.object(calls.api, "LiveKitAPI", _StubLiveKitAPI), patch.object(reports, "_invoke_llm_json", side_effect=fake_llm):
            end1 = await http.post(f"/api/session/{sid1}/end", json={"guest_token": gt1})
            check("session ends cleanly", end1.status_code == 200 and end1.json()["status"] == "ENDED")
            rep1 = None
            for _ in range(75):
                r = await http.get(f"/api/admin/meetings/{sid1}/report", headers=admin_hdr)
                if r.status_code == 200 and r.json()["status"] == "COMPLETED" and r.json()["pdf_status"] == "COMPLETED":
                    rep1 = r.json()
                    break
                await asyncio.sleep(0.2)
            check("report + PDF generated before feedback submitted", rep1 is not None)

            # Validation checks: out-of-range rating & empty body
            bad_rate = await http.post(f"/api/session/{sid1}/feedback", json={"guest_token": gt1, "overall_rating": 6})
            check("rejects out-of-range rating 6 (422)", bad_rate.status_code == 422, bad_rate.text)

            empty_fb = await http.post(f"/api/session/{sid1}/feedback", json={"guest_token": gt1, "liked_about_demo": "   "})
            check("rejects empty submission without ratings or text (400)", empty_fb.status_code == 400, empty_fb.text)

            # Refresh check BEFORE submitting -> support_participated=True, status=NOT_SUBMITTED
            ctx1 = await http.get(f"/api/session/{sid1}/feedback", params={"guest_token": gt1})
            check("feedback context shows support_participated=True before submit", ctx1.status_code == 200 and ctx1.json()["support_participated"] is True and ctx1.json()["feedback"]["status"] == "NOT_SUBMITTED", ctx1.text)

            # Submit ALL feedback fields after report already exists -> refreshes PDF WITHOUT calling LLM again
            llm_before = llm_calls
            sub1 = await http.post(f"/api/session/{sid1}/feedback", json={
                "guest_token": gt1,
                "overall_rating": 5,
                "demo_usefulness_rating": 4,
                "ai_experience_rating": 5,
                "support_experience_rating": 5,
                "liked_about_demo": "  Very clear live product screen and quick support answers! \x07 ",
                "improvement_suggestions": "Add dark mode export theme.",
                "additional_comments": "Looking forward to next week's trial.",
            })
            check("submit all feedback fields returns SUBMITTED", sub1.status_code == 200 and sub1.json()["feedback"]["status"] == "SUBMITTED", sub1.text)

            # Retry / duplicate submission -> idempotent, single DB row
            dup1 = await http.post(f"/api/session/{sid1}/feedback", json={
                "guest_token": gt1,
                "overall_rating": 1,
                "additional_comments": "Overwrite attempt",
            })
            check("duplicate feedback submission is idempotent (already_submitted=True, keeps original)", dup1.status_code == 200 and dup1.json()["already_submitted"] is True and dup1.json()["feedback"]["overall_rating"] == 5, dup1.text)

            with db.session_scope() as s:
                row_count = s.scalar(select(func.count()).select_from(MeetingFeedback).where(MeetingFeedback.meeting_id == uuid.UUID(sid1)))
            check("exactly 1 MeetingFeedback row stored for session", row_count == 1, str(row_count))

            # Wait briefly for async PDF refresh after feedback
            refreshed = None
            for _ in range(40):
                r = await http.get(f"/api/admin/meetings/{sid1}/report", headers=admin_hdr)
                fb_sub = ((r.json().get("report_data") or {}).get("customer_feedback_submission") or {})
                if fb_sub.get("status") == "SUBMITTED" and r.json().get("pdf_status") == "COMPLETED":
                    refreshed = r.json()
                    break
                await asyncio.sleep(0.15)
            check("feedback synced into existing report + PDF refreshed without calling LLM again", refreshed is not None and llm_calls == llm_before, f"llm_before={llm_before} llm_now={llm_calls}")

            # Refresh check AFTER submitting -> returns existing SUBMITTED feedback
            ctx1_after = await http.get(f"/api/session/{sid1}/feedback", params={"guest_token": gt1})
            check("page refresh after submit retains SUBMITTED status", ctx1_after.json()["feedback"]["status"] == "SUBMITTED" and "Add dark mode" in (ctx1_after.json()["feedback"]["improvement_suggestions"] or ""))

            # Verify PDF downloadable & HTML includes ratings/comments + timeline
            pdf_res = await http.get(f"/api/admin/meetings/{sid1}/report/pdf", headers=admin_hdr)
            check("admin downloads refreshed PDF with feedback", pdf_res.status_code == 200 and pdf_res.content.startswith(b"%PDF"))
            html1 = pdf_report.build_report_html(refreshed["report_data"], include_images=False)
            check("PDF HTML includes ratings, comments, and takeover timeline", "5/5" in html1 and "Add dark mode export theme." in html1 and "ai_resumed" in html1)

        # ------------------------------------------------------------------
        # Feedback Scenario 2: Ratings-only submission (AI-only meeting strips support rating)
        # ------------------------------------------------------------------
        s2 = (await http.post("/api/session", json={"name": "Ratings Only", "product_id": prod_id})).json()
        sid2, gt2 = s2["session_id"], s2["guest_token"]
        with patch.object(calls.api, "LiveKitAPI", _StubLiveKitAPI), patch.object(reports, "_invoke_llm_json", side_effect=fake_llm):
            await http.post(f"/api/session/{sid2}/end", json={"guest_token": gt2})
            r2 = await http.post(f"/api/session/{sid2}/feedback", json={
                "guest_token": gt2,
                "overall_rating": 4,
                "demo_usefulness_rating": 5,
                "ai_experience_rating": 4,
                "support_experience_rating": 5,  # should be cleared because AI-only
            })
            check("ratings-only submitted and ignores support rating on AI-only demo", r2.status_code == 200 and r2.json()["feedback"]["overall_rating"] == 4 and r2.json()["feedback"]["support_experience_rating"] is None, r2.text)

        # ------------------------------------------------------------------
        # Feedback Scenario 3: Comments-only without ratings
        # ------------------------------------------------------------------
        s3 = (await http.post("/api/session", json={"name": "Comments Only", "product_id": prod_id})).json()
        sid3, gt3 = s3["session_id"], s3["guest_token"]
        with patch.object(calls.api, "LiveKitAPI", _StubLiveKitAPI), patch.object(reports, "_invoke_llm_json", side_effect=fake_llm):
            await http.post(f"/api/session/{sid3}/end", json={"guest_token": gt3})
            r3 = await http.post(f"/api/session/{sid3}/feedback", json={
                "guest_token": gt3,
                "liked_about_demo": "Liked the quick automated navigation",
            })
            check("comments-only feedback without ratings succeeds", r3.status_code == 200 and r3.json()["feedback"]["status"] == "SUBMITTED" and r3.json()["feedback"]["overall_rating"] is None, r3.text)

        # ------------------------------------------------------------------
        # Feedback Scenario 4: Skip feedback + report shows 'Customer did not submit feedback.'
        # ------------------------------------------------------------------
        s4 = (await http.post("/api/session", json={"name": "Skip User", "product_id": prod_id})).json()
        sid4, gt4 = s4["session_id"], s4["guest_token"]
        with patch.object(calls.api, "LiveKitAPI", _StubLiveKitAPI), patch.object(reports, "_invoke_llm_json", side_effect=fake_llm):
            await http.post(f"/api/session/{sid4}/end", json={"guest_token": gt4})
            sk = await http.post(f"/api/session/{sid4}/feedback/skip", json={"guest_token": gt4})
            check("skip feedback records status=SKIPPED without fake ratings", sk.status_code == 200 and sk.json()["feedback"]["status"] == "SKIPPED" and sk.json()["feedback"]["overall_rating"] is None, sk.text)
            rep4 = None
            for _ in range(75):
                r = await http.get(f"/api/admin/meetings/{sid4}/report", headers=admin_hdr)
                if r.status_code == 200 and r.json()["status"] == "COMPLETED" and r.json()["pdf_status"] == "COMPLETED":
                    rep4 = r.json()
                    break
                await asyncio.sleep(0.2)
            check("report completes normally when feedback skipped", rep4 is not None)
            if rep4:
                html4 = pdf_report.build_report_html(rep4["report_data"], include_images=False)
                check("skipped feedback report HTML displays 'Customer did not submit feedback.'", "Customer did not submit feedback." in html4)

        list_res = await http.get("/api/admin/reports", headers=admin_hdr, params={"search": "Alice Review"})
        check("admin reports table exposes feedback_status", any(x["meeting_id"] == sid1 and x.get("feedback_status") == "SUBMITTED" for x in list_res.json().get("data", [])))


def main() -> int:
    suffix = uuid.uuid4().hex[:6]
    storage_dir = ROOT / f"storage_fb_test_{suffix}"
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
