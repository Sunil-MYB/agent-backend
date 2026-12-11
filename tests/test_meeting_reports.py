"""End-to-end tests for AI meeting reports, Playwright/masked screenshots, PDF generation, retry flows, and RBAC."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import io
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
from PIL import Image
from sqlalchemy import text

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
load_dotenv(ROOT / ".env")

from app import calls, db, pdf_report, reports, screenshots, storage, store  # noqa: E402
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


def _internal_headers() -> dict[str, str]:
    key = hashlib.sha256(("metamate-internal:" + os.getenv("LIVEKIT_API_SECRET", "")).encode()).hexdigest()
    return {"x-internal-key": key}


def _sample_jpeg(color: tuple[int, int, int]) -> bytes:
    buf = io.BytesIO()
    img = Image.new("RGB", (640, 360), color=color)
    img.save(buf, format="JPEG")
    return buf.getvalue()


def cleanup(suffix: str, storage_dir: Path) -> None:
    params = {"email": f"rpt-test-{suffix}%", "url": f"%rpt-test-{suffix}%"}
    with db.session_scope() as s:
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


async def run_suite(base_url: str, suffix: str) -> None:
    llm_calls = 0

    async def fake_llm(context: dict, validation_error: str = "") -> tuple[str, str, str]:
        nonlocal llm_calls
        llm_calls += 1
        shots = context.get("screenshots") or []
        shot_ids = [s["id"] for s in shots]
        comms = context.get("communication") or []
        support_joined = context.get("support_participated", False)
        first_seq = comms[0]["seq"] if comms else 1
        last_seq = comms[-1]["seq"] if comms else 1

        payload = {
            "executive_summary": {
                "why_customer_joined": "Evaluate warehouse inventory tracking workflows",
                "main_topics_discussed": ["Inventory overview", "Warehouse filtering"],
                "product_features_demonstrated": ["Inventory Dashboard"],
                "important_customer_questions": ["Can this product track inventory by warehouse?"],
                "main_explanations_provided": ["Explained multi-warehouse filtering in the live dashboard"],
                "overall_outcome": "Customer completed the live demonstration cleanly",
                "not_discussed": ["Enterprise pricing tiers", "SLA commitments"],
            },
            "customer_requirements": [
                {
                    "description": "Filter inventory stock levels by warehouse",
                    "related_feature": "Inventory Dashboard",
                    "stated_priority": "Not discussed",
                    "conversation_refs": [first_seq, 9999],
                }
            ],
            "product_features_demonstrated": [
                {
                    "feature_name": "Inventory Dashboard",
                    "what_was_demonstrated": "Showed real-time stock breakdown",
                    "related_question": "Can this product track inventory?",
                    "screenshot_refs": shot_ids + ["invalid-shot-id"],
                    "conversation_refs": [first_seq],
                }
            ],
            "questions_and_answers": [
                {
                    "customer_question": "Can this product track inventory?",
                    "answer_provided": "Yes, it supports real-time stock views.",
                    "answered_by": "SUPPORT_PERSON" if support_joined else "AI_AGENT",
                    "resolution_status": "RESOLVED",
                    "conversation_refs": [first_seq, last_seq],
                }
            ],
            "support_person_communication": (
                {
                    "support_person_name": "Someone Else" if not support_joined else context.get("support_name") or "Support",
                    "reason_for_assistance": "Customer asked for custom warehouse filtering",
                    "explanation_provided": "Explained how warehouse filters work per region",
                    "follow_up_clarifications": "Not discussed",
                    "question_resolved": "Yes",
                    "conversation_refs": [last_seq],
                }
            ),
            "unanswered_questions": [],
            "customer_feedback": {
                "positive_feedback": ["Clear live product walkthrough"],
                "concerns": [],
                "objections": [],
                "feature_requests": [],
                "complaints": [],
                "summary_note": "Positive initial walkthrough feedback",
            },
            "follow_up_actions": [
                {
                    "action_description": "Share warehouse filter documentation",
                    "related_item": "Warehouse filtering",
                    "responsible_team": "Support Team",
                    "priority": "Not discussed",
                    "status": "OPEN",
                    "assigned_owner": "Invented Employee",
                }
            ],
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

    # Unit checks: storage traversal & URL sanitization
    traversals_blocked = False
    try:
        storage.LocalStorageBackend().save_bytes("../escape.txt", b"bad")
    except storage.StorageError:
        traversals_blocked = True
    check("storage rejects path traversal", traversals_blocked)

    sanitized = screenshots.sanitize_url("https://example.com/app/leave?token=secret123&tab=overview&api_key=xyz#frag")
    check(
        "screenshot URL redacts sensitive query params & fragments",
        "secret123" not in sanitized and "xyz" not in sanitized and "tab=overview" in sanitized and "#" not in sanitized,
        sanitized,
    )

    async with httpx.AsyncClient(base_url=base_url, timeout=30) as http:
        admin_res = await http.post("/api/auth/admin/login", json={
            "email": os.getenv("ADMIN_EMAIL", "admin@metamate.local"),
            "password": os.getenv("ADMIN_PASSWORD", "metamate-admin"),
        })
        check("admin login", admin_res.status_code == 200, admin_res.text)
        admin_hdr = {"authorization": f"Bearer {admin_res.json()['token']}"}

        # Create support person and product
        sp_email = f"rpt-test-{suffix}@example.com"
        sp_res = await http.post("/api/admin/support-persons", headers=admin_hdr, json={
            "full_name": "RPT Support Spec",
            "email": sp_email,
            "password": "support-pass",
            "department": "Pre-sales",
        })
        assert sp_res.status_code == 200, sp_res.text
        sp_id = sp_res.json()["id"]
        sp_login = await http.post("/api/auth/support/login", json={"email": sp_email, "password": "support-pass"})
        sp_hdr = {"authorization": f"Bearer {sp_login.json()['token']}"}

        prod_res = await http.post("/api/admin/products", headers=admin_hdr, json={
            "name": f"RPT Warehouse {suffix}",
            "url": f"https://example.com/rpt-test-{suffix}",
            "support_person_ids": [sp_id],
        })
        assert prod_res.status_code == 200, prod_res.text
        prod_id = prod_res.json()["id"]

        # ------------------------------------------------------------------
        # Scenario A: Customer + AI only with real screenshots + real PDF
        # ------------------------------------------------------------------
        s1_res = await http.post("/api/session", json={
            "name": "John Customer",
            "email": "john@example.com",
            "company": "Northwind",
            "interest": "Inventory tracking",
            "product_id": prod_id,
        })
        s1 = s1_res.json()
        sid1, room1, gt1 = s1["session_id"], s1["room"], s1["guest_token"]

        store.mark_session_active(room1)
        store.append_transcript(room1, "PROSPECT", "Can this product track inventory?")
        store.append_transcript(room1, "AGENT", "Yes, it supports real-time inventory tracking across bins.")

        # Cannot generate report while active
        active_retry = await http.post(f"/api/admin/meetings/{sid1}/report/retry", headers=admin_hdr)
        check("blocks report generation while meeting is ACTIVE (409)", active_retry.status_code == 409, active_retry.text)

        # Upload real JPEG screenshot + duplicate check
        jpg1 = base64.b64encode(_sample_jpeg((45, 90, 180))).decode("ascii")
        up1 = await http.post(f"/api/internal/meetings/{room1}/screenshots", headers=_internal_headers(), json={
            "image_base64": jpg1,
            "page_title": "Inventory Dashboard",
            "page_url": "https://example.com/inventory?token=secret999&view=stock",
            "feature_name": "Inventory Dashboard",
            "description": "Main inventory overview table",
            "captured_by": "AI_AGENT",
            "category": "DASHBOARD",
        })
        check("screenshot saved via internal upload", up1.status_code == 200 and up1.json().get("ok") is True, up1.text)
        shot1_id = up1.json()["screenshot"]["id"]

        up_dup = await http.post(f"/api/internal/meetings/{room1}/screenshots", headers=_internal_headers(), json={
            "image_base64": jpg1,
            "page_title": "Inventory Dashboard",
            "page_url": "https://example.com/inventory",
            "feature_name": "Inventory Dashboard",
            "description": "Duplicate frame should skip",
            "captured_by": "AI_AGENT",
            "category": "DASHBOARD",
        })
        check("identical screenshot deduplicated", up_dup.status_code == 200 and up_dup.json().get("ok") is False, up_dup.text)

        # End meeting -> triggers async report + PDF generation
        with patch.object(calls.api, "LiveKitAPI", _StubLiveKitAPI), patch.object(reports, "_invoke_llm_json", side_effect=fake_llm):
            end1 = await http.post(f"/api/session/{sid1}/end", json={"guest_token": gt1})
            check("scenario A customer ends meeting cleanly", end1.status_code == 200 and end1.json()["status"] == "ENDED", end1.text)

            # Wait up to 15s for background LLM + Chromium PDF completion
            rep1 = None
            for _ in range(75):
                r = await http.get(f"/api/admin/meetings/{sid1}/report", headers=admin_hdr)
                if r.status_code == 200 and r.json()["status"] == "COMPLETED" and r.json()["pdf_status"] == "COMPLETED":
                    rep1 = r.json()
                    break
                await asyncio.sleep(0.2)

        check("scenario A auto-generated COMPLETED report and PDF", rep1 is not None, str(rep1 and rep1.get("error_message")))
        if rep1:
            rd = rep1["report_data"]
            check("scenario A omits Support Person section when none joined", rd["support_person_communication"] is None)
            roles = [m["speaker_role"] for m in rd["chronological_communication"]]
            check("scenario A chronological communication has only CUSTOMER and AI_AGENT (no SYSTEM)", roles == ["CUSTOMER", "AI_AGENT"], str(roles))
            check("validator strips invalid conversation_refs & screenshot_refs", rd["customer_requirements"][0]["conversation_refs"] == [1] and rd["product_features_demonstrated"][0]["screenshot_refs"] == [shot1_id], str(rd["customer_requirements"]))
            check("validator strips hallucinated assigned_owner", rd["follow_up_actions"][0]["assigned_owner"] is None, str(rd["follow_up_actions"]))
            check("screenshot metadata has no leaked secret token or raw filesystem path", "secret999" not in str(rd) and "storage_key" not in rd["demonstration_screenshots"][0])

        # Download real PDF & fetch protected screenshot image & list/search reports
        pdf_res = await http.get(f"/api/admin/meetings/{sid1}/report/pdf", headers=admin_hdr)
        check("scenario A PDF downloadable with application/pdf & %PDF header", pdf_res.status_code == 200 and pdf_res.headers.get("content-type", "").startswith("application/pdf") and pdf_res.content.startswith(b"%PDF"), f"status={pdf_res.status_code}")

        img_res = await http.get(f"/api/admin/meetings/{sid1}/screenshots/{shot1_id}/image", headers=admin_hdr)
        check("admin retrieves private screenshot image", img_res.status_code == 200 and img_res.content[:2] == b"\xff\xd8", str(img_res.status_code))

        list_res = await http.get("/api/admin/reports", headers=admin_hdr, params={"search": "John Customer", "status": "COMPLETED"})
        check("admin report list search/filter returns scenario A", list_res.status_code == 200 and any(x["meeting_id"] == sid1 for x in list_res.json().get("data", [])), list_res.text)

        # ------------------------------------------------------------------
        # Scenario B: Customer + AI + Support Person
        # ------------------------------------------------------------------
        s2_res = await http.post("/api/session", json={"name": "Sara Buyer", "product_id": prod_id})
        s2 = s2_res.json()
        sid2, room2, gt2 = s2["session_id"], s2["room"], s2["guest_token"]
        store.mark_session_active(room2)
        store.append_transcript(room2, "PROSPECT", "Can I filter by warehouse?")
        esc2 = store.record_escalation(room2, sp_id, "warehouse filtering", "Can I filter by warehouse?")
        store.mark_teammate_joined(room2, "RPT Support Spec")
        store.append_transcript(room2, "TEAMMATE", "RPT Support Spec joined the call", "participant_joined")
        store.append_transcript(room2, "TEAMMATE", "Yes, select any warehouse in the top filter dropdown.")

        with patch.object(calls.api, "LiveKitAPI", _StubLiveKitAPI), patch.object(reports, "_invoke_llm_json", side_effect=fake_llm):
            await http.post(f"/api/session/{sid2}/end", json={"guest_token": gt2})
            rep2 = None
            for _ in range(75):
                r = await http.get(f"/api/admin/meetings/{sid2}/report", headers=admin_hdr)
                if r.status_code == 200 and r.json()["status"] == "COMPLETED" and r.json()["pdf_status"] == "COMPLETED":
                    rep2 = r.json()
                    break
                await asyncio.sleep(0.2)

        check("scenario B generated report with Support Person", rep2 is not None and rep2["report_data"]["support_person_communication"] is not None)
        if rep2:
            roles2 = [m["speaker_role"] for m in rep2["report_data"]["chronological_communication"]]
            check("scenario B chronological communication includes CUSTOMER & SUPPORT_PERSON, skips join event", roles2 == ["CUSTOMER", "SUPPORT_PERSON"], str(roles2))

        # ------------------------------------------------------------------
        # Scenario C: Meeting with NO screenshots
        # ------------------------------------------------------------------
        s3_res = await http.post("/api/session", json={"name": "Zero Shot", "product_id": prod_id})
        s3 = s3_res.json()
        sid3, room3, gt3 = s3["session_id"], s3["room"], s3["guest_token"]
        store.append_transcript(room3, "PROSPECT", "Does it integrate with ERP?")
        store.append_transcript(room3, "AGENT", "Let me connect our specialist.")
        with patch.object(calls.api, "LiveKitAPI", _StubLiveKitAPI), patch.object(reports, "_invoke_llm_json", side_effect=fake_llm):
            await http.post(f"/api/session/{sid3}/end", json={"guest_token": gt3})
            rep3 = None
            for _ in range(75):
                r = await http.get(f"/api/admin/meetings/{sid3}/report", headers=admin_hdr)
                if r.status_code == 200 and r.json()["status"] == "COMPLETED" and r.json()["pdf_status"] == "COMPLETED":
                    rep3 = r.json()
                    break
                await asyncio.sleep(0.2)
        check("scenario C no-screenshots report + PDF complete", rep3 is not None and len(rep3["screenshots"]) == 0)
        if rep3:
            html3 = pdf_report.build_report_html(rep3["report_data"], include_images=False)
            check("scenario C HTML/PDF displays no-screenshots message", "No demonstration screenshots are available for this meeting." in html3)

        # ------------------------------------------------------------------
        # Scenario D: Report failure -> transcript preserved -> Admin retry succeeds
        # ------------------------------------------------------------------
        s4_res = await http.post("/api/session", json={"name": "Retry User", "product_id": prod_id})
        s4 = s4_res.json()
        sid4, room4, gt4 = s4["session_id"], s4["room"], s4["guest_token"]
        store.append_transcript(room4, "PROSPECT", "What about audit logs?")

        async def broken_llm(_ctx, validation_error: str = ""):
            return "{not valid json", "groq", "mock-llm"

        with patch.object(calls.api, "LiveKitAPI", _StubLiveKitAPI), patch.object(reports, "_invoke_llm_json", side_effect=broken_llm):
            await http.post(f"/api/session/{sid4}/end", json={"guest_token": gt4})
            rep4_fail = None
            for _ in range(40):
                r = await http.get(f"/api/admin/meetings/{sid4}/report", headers=admin_hdr)
                if r.status_code == 200 and r.json()["status"] == "FAILED":
                    rep4_fail = r.json()
                    break
                await asyncio.sleep(0.15)
        check("scenario D report marked FAILED on invalid LLM output while keeping transcript", rep4_fail is not None and len(rep4_fail["transcript"]) == 1, str(rep4_fail and rep4_fail.get("status")))

        with patch.object(reports, "_invoke_llm_json", side_effect=fake_llm):
            retried = await http.post(f"/api/admin/meetings/{sid4}/report/retry", headers=admin_hdr)
        check("scenario D admin retry recovers to COMPLETED + PDF", retried.status_code == 200 and retried.json()["status"] == "COMPLETED" and retried.json()["pdf_status"] == "COMPLETED", retried.text)

        # ------------------------------------------------------------------
        # Scenario E: PDF failure -> report kept COMPLETED -> independent PDF retry
        # ------------------------------------------------------------------
        s5_res = await http.post("/api/session", json={"name": "Pdf Retry", "product_id": prod_id})
        s5 = s5_res.json()
        sid5, room5, gt5 = s5["session_id"], s5["room"], s5["guest_token"]
        store.append_transcript(room5, "PROSPECT", "Show me leave reports.")

        async def broken_pdf(_mid, _data):
            raise RuntimeError("Chromium printer crashed")

        with patch.object(calls.api, "LiveKitAPI", _StubLiveKitAPI), patch.object(reports, "_invoke_llm_json", side_effect=fake_llm), patch.object(pdf_report, "generate_and_store_pdf", side_effect=broken_pdf):
            await http.post(f"/api/session/{sid5}/end", json={"guest_token": gt5})
            rep5_fail = None
            for _ in range(40):
                r = await http.get(f"/api/admin/meetings/{sid5}/report", headers=admin_hdr)
                if r.status_code == 200 and r.json()["status"] == "COMPLETED" and r.json()["pdf_status"] == "FAILED":
                    rep5_fail = r.json()
                    break
                await asyncio.sleep(0.15)
        check("scenario E keeps COMPLETED report when PDF fails", rep5_fail is not None and rep5_fail["report_data"] is not None)

        llm_calls_before = llm_calls
        with patch.object(reports, "_invoke_llm_json", side_effect=fake_llm):
            pdf_retry = await http.post(f"/api/admin/meetings/{sid5}/report/pdf/retry", headers=admin_hdr)
        check("scenario E PDF retry succeeds without calling LLM again", pdf_retry.status_code == 200 and pdf_retry.json()["pdf_status"] == "COMPLETED" and llm_calls == llm_calls_before, pdf_retry.text)

        # ------------------------------------------------------------------
        # Scenario F: Security & RBAC
        # ------------------------------------------------------------------
        for ep in [
            "/api/admin/reports",
            f"/api/admin/meetings/{sid1}/report",
            f"/api/admin/meetings/{sid1}/report/pdf",
            f"/api/admin/meetings/{sid1}/transcript",
            f"/api/admin/meetings/{sid1}/screenshots/{shot1_id}/image",
        ]:
            unauth = await http.get(ep)
            forbidden = await http.get(ep, headers=sp_hdr)
            check(f"RBAC rejects unauthenticated & support role on {ep}", unauth.status_code == 401 and forbidden.status_code == 403, f"{unauth.status_code}/{forbidden.status_code}")


def main() -> int:
    suffix = uuid.uuid4().hex[:6]
    storage_dir = ROOT / f"storage_test_{suffix}"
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
