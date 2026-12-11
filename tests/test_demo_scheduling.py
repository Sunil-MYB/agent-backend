"""Comprehensive end-to-end tests for MetaMate Demo Scheduling, Email Booking & Passwordless Demo Access."""
from __future__ import annotations

import concurrent.futures
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dotenv import load_dotenv
from fastapi.testclient import TestClient
from sqlalchemy import select, text

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
load_dotenv(ROOT / ".env")
os.environ["EMAIL_PROVIDER"] = "console"
os.environ["SCHEDULING_RATE_LIMIT_PER_MIN"] = "0"

from app import auth, db, email_service, feedback, reports, scheduling, store  # noqa: E402
from app.models import (  # noqa: E402
    BookingStatus,
    DemoBooking,
    DemoSession,
    EmailDeliveryStatus,
    Product,
    RecordStatus,
    SchedulingBlock,
    SchedulingConfig,
    SessionStatus,
    User,
    UserRole,
)
from app.server import app  # noqa: E402

FAILURES: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(("PASS " if ok else "FAIL ") + name + ("" if ok or not detail else f" — {detail}"))
    if not ok:
        FAILURES.append(name)


def _snapshot_config() -> dict:
    return scheduling.get_config()


def _restore_config(snap: dict) -> None:
    with db.session_scope() as s:
        cfg = s.scalar(select(SchedulingConfig))
        if cfg:
            cfg.working_days = snap["working_days"]
            cfg.work_start_time = snap["work_start_time"]
            cfg.work_end_time = snap["work_end_time"]
            cfg.timezone = snap["timezone"]
            cfg.demo_duration_minutes = snap["demo_duration_minutes"]
            cfg.buffer_minutes = snap["buffer_minutes"]
            cfg.min_advance_minutes = snap["min_advance_minutes"]
            cfg.max_advance_days = snap["max_advance_days"]
            cfg.max_concurrent_demos = snap["max_concurrent_demos"]
            cfg.early_join_minutes = snap["early_join_minutes"]
            cfg.late_join_grace_minutes = snap["late_join_grace_minutes"]
            cfg.holidays = snap["holidays"]
            cfg.reminder_24h_enabled = snap["reminder_24h_enabled"]
            cfg.reminder_10m_enabled = snap["reminder_10m_enabled"]


def _cleanup_test_artifacts(suffix: str = "") -> None:
    pat_email = f"%sched-{suffix}%" if suffix else "%-sched-%"
    pat_slug = f"sched-{suffix}%" if suffix else "sched-%"
    pat_blk = f"%sched-{suffix}%" if suffix else "%sched-%"
    with db.session_scope() as s:
        bookings = s.scalars(
            select(DemoBooking).where(DemoBooking.customer_email.like(pat_email))
        ).all()
        session_ids = [b.demo_session_id for b in bookings if b.demo_session_id]
        for b in bookings:
            s.delete(b)
        s.flush()
        # Also remove any instant regression sessions tied to test products
        extra_sids = s.scalars(
            select(DemoSession.id).where(
                DemoSession.product_id.in_(select(Product.id).where(Product.slug.like(pat_slug)))
            )
        ).all()
        for sid in list(dict.fromkeys([*session_ids, *extra_sids])):
            s.execute(text("DELETE FROM session_analytics WHERE session_id = :sid"), {"sid": sid})
            s.execute(text("DELETE FROM escalations WHERE session_id = :sid"), {"sid": sid})
            s.execute(text("DELETE FROM meeting_feedback WHERE meeting_id = :sid"), {"sid": sid})
            s.execute(text("DELETE FROM meeting_reports WHERE meeting_id = :sid"), {"sid": sid})
            s.execute(text("DELETE FROM meeting_screenshots WHERE session_id = :sid"), {"sid": sid})
            s.execute(text("DELETE FROM demo_sessions WHERE id = :sid"), {"sid": sid})
        s.execute(
            text("DELETE FROM scheduling_blocks WHERE title LIKE :pat"),
            {"pat": pat_blk},
        )
        s.execute(
            text("DELETE FROM products WHERE slug LIKE :pat"),
            {"pat": pat_slug},
        )


def run() -> int:
    store.init_and_seed()
    _cleanup_test_artifacts("")
    snap = _snapshot_config()
    suffix = uuid.uuid4().hex[:6]
    email_service.clear_dev_outbox()
    scheduling._rate_buckets.clear()

    client = TestClient(app)

    # Fetch seeded admin & teammate tokens for RBAC verification
    with db.session_scope() as s:
        admin_user = s.scalar(select(User).where(User.role == UserRole.ADMIN.value))
        support_user = s.scalar(select(User).where(User.role == UserRole.TEAMMATE.value))
        assert admin_user is not None
        admin_token = auth.issue_token(str(admin_user.id), admin_user.role)
        support_token = (
            auth.issue_token(str(support_user.id), support_user.role)
            if support_user
            else ""
        )
        prod = Product(
            owner_id=admin_user.id,
            slug=f"sched-{suffix}-app",
            name=f"SchedTest Product {suffix}",
            target_url=f"https://example.com/demo-{suffix}",
            status=RecordStatus.ACTIVE.value,
        )
        s.add(prod)
        s.flush()
        prod_id = str(prod.id)

    admin_hdr = {"Authorization": f"Bearer {admin_token}"}

    try:
        # 1. RBAC checks on admin scheduling endpoints
        r_unauth = client.get("/api/admin/scheduling/bookings")
        check("admin scheduling rejects unauthenticated caller", r_unauth.status_code == 401, str(r_unauth.status_code))
        if support_token:
            r_sup = client.get("/api/admin/scheduling/bookings", headers={"Authorization": f"Bearer {support_token}"})
            check("admin scheduling rejects non-admin support role", r_sup.status_code == 403, str(r_sup.status_code))

        # Configure deterministic 24/7 wide window for testing slots & capacity
        r_cfg = client.patch(
            "/api/admin/scheduling/config",
            headers=admin_hdr,
            json={
                "working_days": [0, 1, 2, 3, 4, 5, 6],
                "work_start_time": "08:00",
                "work_end_time": "20:00",
                "timezone": "UTC",
                "demo_duration_minutes": 30,
                "buffer_minutes": 15,
                "min_advance_minutes": 0,
                "max_advance_days": 14,
                "max_concurrent_demos": 1,
                "early_join_minutes": 10,
                "late_join_grace_minutes": 30,
                "holidays": [],
                "reminder_24h_enabled": True,
                "reminder_10m_enabled": True,
            },
        )
        check("admin updates scheduling config", r_cfg.status_code == 200, r_cfg.text)

        # 2. Availability & slot selection
        r_dates = client.get("/api/scheduling/dates?timezone=America/New_York")
        check("public available dates endpoint succeeds", r_dates.status_code == 200)
        dates_data = r_dates.json()
        open_dates = [d["date"] for d in dates_data["dates"] if d["available"]]
        check("future open dates returned", len(open_dates) >= 3)

        target_date = open_dates[2]
        r_slots = client.get(f"/api/scheduling/slots?date={target_date}&timezone=America/New_York")
        check("public available slots endpoint succeeds", r_slots.status_code == 200)
        slots = r_slots.json()["slots"]
        check("dynamic slots returned with capacity", len(slots) >= 3 and slots[0]["remaining_capacity"] == 1)

        chosen_slot = slots[1]["start_at"]

        # Past & out-of-window slot validation
        past_iso = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
        r_past = client.post(
            "/api/scheduling/bookings",
            json={
                "customer_name": "Past User",
                "customer_email": f"past-sched-{suffix}@example.com",
                "customer_timezone": "UTC",
                "scheduled_start_at": past_iso,
                "product_id": prod_id,
            },
        )
        check("booking past date rejected", r_past.status_code == 409, r_past.text)

        far_iso = (datetime.now(timezone.utc) + timedelta(days=45)).isoformat()
        r_far = client.post(
            "/api/scheduling/bookings",
            json={
                "customer_name": "Far User",
                "customer_email": f"far-sched-{suffix}@example.com",
                "customer_timezone": "UTC",
                "scheduled_start_at": far_iso,
                "product_id": prod_id,
            },
        )
        check("booking beyond window rejected", r_far.status_code == 409, r_far.text)

        r_bad_email = client.post(
            "/api/scheduling/bookings",
            json={
                "customer_name": "Bad Email",
                "customer_email": "not-an-email",
                "customer_timezone": "UTC",
                "scheduled_start_at": chosen_slot,
                "product_id": prod_id,
            },
        )
        check("invalid email rejected", r_bad_email.status_code == 400, r_bad_email.text)

        # 3. Book an available slot (passwordless!) + verify no LiveKit room created & confirmation email sent
        email_service.clear_dev_outbox()
        idem_key = f"idem-{suffix}-1"
        r_book = client.post(
            "/api/scheduling/bookings",
            json={
                "customer_name": "Alice Customer",
                "customer_email": f"alice-sched-{suffix}@example.com",
                "customer_timezone": "America/New_York",
                "scheduled_start_at": chosen_slot,
                "product_id": prod_id,
                "company_name": "Acme Inc",
                "phone_number": "+1 555 0101",
                "requirements": "Show billing dashboard",
                "idempotency_key": idem_key,
            },
        )
        check("create booking succeeds passwordlessly", r_book.status_code == 200, r_book.text)
        bk1 = r_book.json()
        tok1 = bk1["access_token"]
        check("booking ref generated", bk1["booking_ref"].startswith("MM-"))
        check("confirmation email status is SENT", bk1["email_status"] == "SENT")

        outbox = email_service.dev_outbox()
        check(
            "confirmation email includes ref, CTA, links and no-login note",
            len(outbox) == 1
            and bk1["booking_ref"] in outbox[0]["text_body"]
            and "JOIN YOUR DEMO" in outbox[0]["text_body"]
            and f"/demo/join/{tok1}" in outbox[0]["text_body"]
            and f"/demo/reschedule/{tok1}" in outbox[0]["text_body"]
            and f"/demo/cancel/{tok1}" in outbox[0]["text_body"]
            and "no account" in outbox[0]["text_body"].lower(),
        )
        check(
            "client-only mail trigger sends only 1 email to booking customer (no product member emails)",
            len(outbox) == 1 and outbox[0]["to"] == f"alice-sched-{suffix}@example.com",
        )

        # Explicit email trigger check for sunilkumar.s@metayb.ai
        email_service.clear_dev_outbox()
        sunil_slot = slots[5]["start_at"] if len(slots) > 5 else slots[-1]["start_at"]
        r_sunil = client.post(
            "/api/scheduling/bookings",
            json={
                "customer_name": "Sunilkumar S",
                "customer_email": "sunilkumar.s@metayb.ai",
                "customer_timezone": "Asia/Calcutta",
                "scheduled_start_at": sunil_slot,
                "product_id": prod_id,
            },
        )
        sunil_outbox = email_service.dev_outbox()
        check(
            "sunilkumar.s@metayb.ai receives single client-only confirmation email",
            r_sunil.status_code == 200
            and len(sunil_outbox) == 1
            and sunil_outbox[0]["to"] == "sunilkumar.s@metayb.ai"
            and sunil_outbox[0]["booking_ref"] == r_sunil.json()["booking_ref"],
        )
        if r_sunil.status_code == 200:
            with db.session_scope() as s:
                sb = s.scalar(select(DemoBooking).where(DemoBooking.booking_ref == r_sunil.json()["booking_ref"]))
                if sb:
                    s.delete(sb)

        # Confirm NO DemoSession was created & raw token is NOT in DB
        with db.session_scope() as s:
            db_bk = s.scalar(select(DemoBooking).where(DemoBooking.booking_ref == bk1["booking_ref"]))
            assert db_bk is not None
            check("no DemoSession created at booking time", db_bk.demo_session_id is None)
            check("only token hash stored in DB", db_bk.access_token_hash != tok1 and len(db_bk.access_token_hash) == 64)
            bk1_id = str(db_bk.id)

        # Duplicate idempotency key rejected
        r_idem = client.post(
            "/api/scheduling/bookings",
            json={
                "customer_name": "Alice Customer",
                "customer_email": f"alice-sched-{suffix}@example.com",
                "customer_timezone": "America/New_York",
                "scheduled_start_at": chosen_slot,
                "product_id": prod_id,
                "idempotency_key": idem_key,
            },
        )
        check("duplicate idempotency key returns 409", r_idem.status_code == 409, str(r_idem.status_code))

        # Unavailable slot (capacity=1 already booked) rejected
        r_full = client.post(
            "/api/scheduling/bookings",
            json={
                "customer_name": "Bob Customer",
                "customer_email": f"bob-sched-{suffix}@example.com",
                "customer_timezone": "America/New_York",
                "scheduled_start_at": chosen_slot,
                "product_id": prod_id,
            },
        )
        check("booking full slot returns 409 conflict", r_full.status_code == 409, r_full.text)

        # 4. Concurrent booking race on capacity=1 slot -> exactly 1 wins, 1 conflicts
        race_slot = slots[2]["start_at"]

        def _race_submit(idx: int) -> int:
            return scheduling.create_booking(
                customer_name=f"Racer {idx}",
                customer_email=f"racer{idx}-sched-{suffix}@example.com",
                customer_timezone="America/New_York",
                scheduled_start_at=race_slot,
                product_id=prod_id,
            )["status"] != "BAD" and 200 or 500

        def _race_status(idx: int) -> int:
            try:
                scheduling.create_booking(
                    customer_name=f"Racer {idx}",
                    customer_email=f"racer{idx}-sched-{suffix}@example.com",
                    customer_timezone="America/New_York",
                    scheduled_start_at=race_slot,
                    product_id=prod_id,
                )
                return 200
            except scheduling.SchedulingError as exc:
                return exc.status

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(_race_status, 1)
            f2 = pool.submit(_race_status, 2)
            statuses = sorted([f1.result(), f2.result()])
        check("concurrent race allows exactly one winner and rejects second", statuses == [200, 409], str(statuses))

        # 5. Blocked date & holiday rules
        block_date = open_dates[3]
        r_blk = client.post(
            "/api/admin/scheduling/blocks",
            headers=admin_hdr,
            json={"title": f"Team Offsite sched-{suffix}", "block_date": block_date, "is_all_day": True},
        )
        check("admin creates all-day block", r_blk.status_code == 200)
        r_blk_slots = client.get(f"/api/scheduling/slots?date={block_date}&timezone=UTC")
        check("blocked date returns zero slots", len(r_blk_slots.json()["slots"]) == 0)

        # 6. Email delivery failure preserves booking + admin retry without duplicate emails
        custom_slot = slots[3]["start_at"]
        prev_provider = os.environ.get("EMAIL_PROVIDER", "console")
        os.environ["EMAIL_PROVIDER"] = "disabled"
        r_fail_mail = client.post(
            "/api/scheduling/bookings",
            json={
                "customer_name": "MailFail User",
                "customer_email": f"mailfail-sched-{suffix}@example.com",
                "customer_timezone": "UTC",
                "scheduled_start_at": custom_slot,
                "custom_product_url": "https://example.com/custom-product",
            },
        )
        os.environ["EMAIL_PROVIDER"] = prev_provider
        check("booking still succeeds when SMTP fails", r_fail_mail.status_code == 200)
        mf = r_fail_mail.json()
        check("failed email sets email_status=FAILED", mf["email_status"] == "FAILED")

        with db.session_scope() as s:
            mf_row = s.scalar(select(DemoBooking).where(DemoBooking.booking_ref == mf["booking_ref"]))
            assert mf_row is not None
            mf_id = str(mf_row.id)

        email_service.clear_dev_outbox()
        r_retry1 = client.post(f"/api/admin/scheduling/bookings/{mf_id}/retry-email", headers=admin_hdr)
        check("admin retry sends email successfully", r_retry1.status_code == 200 and r_retry1.json()["booking"]["email_status"] == "SENT")
        check("retry produced 1 outbox email", len(email_service.dev_outbox()) == 1)
        r_retry2 = client.post(f"/api/admin/scheduling/bookings/{mf_id}/retry-email", headers=admin_hdr)
        check(
            "second admin retry does not send duplicate email",
            r_retry2.status_code == 200 and r_retry2.json()["booking"]["already_sent"] is True and len(email_service.dev_outbox()) == 1,
        )

        # 7. Access link validation: invalid, early waiting room, reschedule + old token invalidation, cancel
        r_invalid = client.get("/api/scheduling/access/invalid-token-xyz")
        check("invalid access token returns 404", r_invalid.status_code == 404)

        r_early = client.get(f"/api/scheduling/access/{tok1}")
        check("early access returns TOO_EARLY countdown", r_early.status_code == 200 and r_early.json()["join_state"] == "TOO_EARLY")
        check("customer email not exposed on public access endpoint", "customer_email" not in r_early.json())
        r_early_act = client.post(f"/api/scheduling/access/{tok1}/activate")
        check("cannot activate before join window", r_early_act.status_code == 409)

        # Reschedule bk1 -> invalidates tok1, issues new_tok
        resched_slot = slots[4]["start_at"]
        email_service.clear_dev_outbox()
        r_resched = client.post(
            f"/api/scheduling/access/{tok1}/reschedule",
            json={"new_start_at": resched_slot, "new_timezone": "America/New_York"},
        )
        check("reschedule by token succeeds", r_resched.status_code == 200, r_resched.text)
        new_tok = r_resched.json()["access_token"]
        check("old link rejected after rescheduling", client.get(f"/api/scheduling/access/{tok1}").status_code == 404)
        check("new link validates after rescheduling", client.get(f"/api/scheduling/access/{new_tok}").status_code == 200)
        check("reschedule confirmation email sent", len(email_service.dev_outbox()) == 1)

        # Cancel by token -> revokes token, releases slot capacity
        email_service.clear_dev_outbox()
        r_cancel = client.post(f"/api/scheduling/access/{new_tok}/cancel", json={"reason": "No longer needed"})
        check("cancel by token succeeds", r_cancel.status_code == 200 and r_cancel.json()["status"] == "CANCELLED")
        r_cancelled_chk = client.get(f"/api/scheduling/access/{new_tok}")
        check("cancelled booking shows CANCELLED state", r_cancelled_chk.status_code == 200 and r_cancelled_chk.json()["join_state"] == "CANCELLED")
        check("cancelled booking blocks activation", client.post(f"/api/scheduling/access/{new_tok}/activate").status_code == 409)
        check("cancellation email sent", len(email_service.dev_outbox()) == 1 and "Cancelled" in email_service.dev_outbox()[0]["subject"])

        # Original slot (chosen_slot) capacity was freed on reschedule; resched_slot freed on cancel -> re-bookable!
        r_rebook = client.post(
            "/api/scheduling/bookings",
            json={
                "customer_name": "Reuse Slot User",
                "customer_email": f"reuse-sched-{suffix}@example.com",
                "customer_timezone": "America/New_York",
                "scheduled_start_at": resched_slot,
                "product_id": prod_id,
            },
        )
        check("cancelled slot capacity immediately reusable", r_rebook.status_code == 200, r_rebook.text)

        # 8. Reminder processing (24h and 10m) & NO_SHOW expiration
        with db.session_scope() as s:
            b24 = DemoBooking(
                booking_ref=f"MM24{suffix.upper()}"[:12],
                customer_name="Remind 24h",
                customer_email=f"r24-sched-{suffix}@example.com",
                product_id=uuid.UUID(prod_id),
                product_name_snapshot="SchedTest Product",
                scheduled_start_at=datetime.now(timezone.utc) + timedelta(hours=12),
                scheduled_end_at=datetime.now(timezone.utc) + timedelta(hours=12, minutes=30),
                customer_timezone="UTC",
                duration_minutes=30,
                status=BookingStatus.CONFIRMED,
                access_token_hash=scheduling._hash_token(f"raw24-{suffix}"),
                access_token_expires_at=datetime.now(timezone.utc) + timedelta(hours=13),
                email_status=EmailDeliveryStatus.SENT,
            )
            b10 = DemoBooking(
                booking_ref=f"MM10{suffix.upper()}"[:12],
                customer_name="Remind 10m",
                customer_email=f"r10-sched-{suffix}@example.com",
                product_id=uuid.UUID(prod_id),
                product_name_snapshot="SchedTest Product",
                scheduled_start_at=datetime.now(timezone.utc) + timedelta(minutes=6),
                scheduled_end_at=datetime.now(timezone.utc) + timedelta(minutes=36),
                customer_timezone="UTC",
                duration_minutes=30,
                status=BookingStatus.CONFIRMED,
                access_token_hash=scheduling._hash_token(f"raw10-{suffix}"),
                access_token_expires_at=datetime.now(timezone.utc) + timedelta(minutes=66),
                email_status=EmailDeliveryStatus.SENT,
            )
            b_exp = DemoBooking(
                booking_ref=f"MMEX{suffix.upper()}"[:12],
                customer_name="Expired Guest",
                customer_email=f"exp-sched-{suffix}@example.com",
                product_id=uuid.UUID(prod_id),
                product_name_snapshot="SchedTest Product",
                scheduled_start_at=datetime.now(timezone.utc) - timedelta(hours=2),
                scheduled_end_at=datetime.now(timezone.utc) - timedelta(hours=1, minutes=30),
                customer_timezone="UTC",
                duration_minutes=30,
                status=BookingStatus.CONFIRMED,
                access_token_hash=scheduling._hash_token(f"rawexp-{suffix}"),
                access_token_expires_at=datetime.now(timezone.utc) - timedelta(minutes=30),
                email_status=EmailDeliveryStatus.SENT,
            )
            s.add_all([b24, b10, b_exp])

        email_service.clear_dev_outbox()
        rem1 = scheduling.process_due_reminders_and_noshows()
        check("24h & 10m reminders sent and expired marked no-show", rem1["sent_24h"] >= 1 and rem1["sent_10m"] >= 1 and rem1["noshows"] >= 1, str(rem1))
        rem2 = scheduling.process_due_reminders_and_noshows()
        check("duplicate reminders prevented on subsequent sweep", rem2["sent_24h"] == 0 and rem2["sent_10m"] == 0, str(rem2))

        # Expired token returns EXPIRED / 410 on activate
        r_exp_val = client.get(f"/api/scheduling/access/rawexp-{suffix}")
        check("expired token validates as EXPIRED", r_exp_val.status_code == 200 and r_exp_val.json()["join_state"] == "EXPIRED")
        check("expired token rejected on activate (410)", client.post(f"/api/scheduling/access/rawexp-{suffix}/activate").status_code == 410)

        # 9. Active window join -> service unavailable 503 check -> idempotent LiveKit activation -> transcript/end/feedback/report
        # Temporarily simulate service unavailable without mutating booking
        prev_svc = os.environ.get("DEMO_SERVICE_AVAILABLE", "true")
        os.environ["DEMO_SERVICE_AVAILABLE"] = "false"
        r_503 = client.post(f"/api/scheduling/access/raw10-{suffix}/activate")
        os.environ["DEMO_SERVICE_AVAILABLE"] = prev_svc
        check("service unavailable returns 503 and preserves booking", r_503.status_code == 503)

        r_act1 = client.post(f"/api/scheduling/access/raw10-{suffix}/activate")
        check("valid window activates scheduled demo", r_act1.status_code == 200, r_act1.text)
        act1 = r_act1.json()
        check("activation issues LiveKit room, token and guest_token", bool(act1["room"]) and bool(act1["token"]) and bool(act1["guest_token"]))

        r_act2 = client.post(f"/api/scheduling/access/raw10-{suffix}/activate")
        check(
            "duplicate activation/refresh reuses exact same DemoSession & room",
            r_act2.status_code == 200
            and r_act2.json()["session_id"] == act1["session_id"]
            and r_act2.json()["room"] == act1["room"]
            and r_act2.json()["already_active"] is True,
        )

        # Append transcript turn & end session using existing lifecycle -> marks DemoBooking COMPLETED + feedback + report!
        store.append_transcript(act1["room"], "prospect", "Remind 10m", "Walk me through the dashboard.")
        store.append_transcript(act1["room"], "agent", "MetaMate AI", "Here is the live product overview.")
        end_res = client.post(
            f"/api/session/{act1['session_id']}/end",
            json={"ended_by": "CUSTOMER", "reason": "CUSTOMER_ENDED", "guest_token": act1["guest_token"]},
        )
        check("existing end-session workflow ends scheduled demo cleanly", end_res.status_code == 200, end_res.text)

        with db.session_scope() as s:
            done_bk = s.scalar(select(DemoBooking).where(DemoBooking.demo_session_id == uuid.UUID(act1["session_id"])))
            check("linked DemoBooking transitions to COMPLETED when DemoSession ends", done_bk is not None and done_bk.status == BookingStatus.COMPLETED)

        fb_res = client.post(
            f"/api/session/{act1['session_id']}/feedback",
            json={
                "guest_token": act1["guest_token"],
                "overall_rating": 5,
                "liked_about_demo": "Seamless email join!",
            },
        )
        check("customer feedback saved for scheduled demo", fb_res.status_code == 200, fb_res.text)

        r_rpt = client.get(f"/api/admin/meetings/{act1['session_id']}/transcript", headers=admin_hdr)
        check("admin meeting transcript contains scheduled demo conversation", r_rpt.status_code == 200 and len(r_rpt.json()["messages"]) == 2)

        # 10. Regression check: instant demo endpoint & Explore Products still work
        r_avail = client.get("/api/products/available")
        check("regression: /api/products/available still works", r_avail.status_code == 200 and isinstance(r_avail.json().get("data"), list))

        r_instant = client.post(
            "/api/session",
            json={
                "product_id": prod_id,
                "name": "Instant Regression Guest",
                "email": f"inst-sched-{suffix}@example.com",
            },
        )
        check("regression: instant /api/session still works", r_instant.status_code == 200 and r_instant.json().get("room", "").startswith("demo-"))
        if r_instant.status_code == 200:
            inst = r_instant.json()
            client.post(
                f"/api/session/{inst['session_id']}/end",
                json={"ended_by": "CUSTOMER", "reason": "REGRESSION_TEST", "guest_token": inst["guest_token"]},
            )
            with db.session_scope() as s:
                sid_u = uuid.UUID(inst["session_id"])
                s.execute(text("DELETE FROM session_analytics WHERE session_id = :sid"), {"sid": sid_u})
                s.execute(text("DELETE FROM escalations WHERE session_id = :sid"), {"sid": sid_u})
                s.execute(text("DELETE FROM meeting_reports WHERE meeting_id = :sid"), {"sid": sid_u})
                s.execute(text("DELETE FROM demo_sessions WHERE id = :sid"), {"sid": sid_u})

        # Admin list & overview sanity
        r_admin_list = client.get(f"/api/admin/scheduling/bookings?search={suffix}", headers=admin_hdr)
        check(
            "admin scheduling bookings & overview returned",
            r_admin_list.status_code == 200
            and r_admin_list.json()["overview"]["total"] >= 4
            and len(r_admin_list.json()["bookings"]) >= 4,
        )

    finally:
        _cleanup_test_artifacts(suffix)
        _restore_config(snap)
        email_service.clear_dev_outbox()

    print(f"\nDemo scheduling tests completed with {len(FAILURES)} failure(s).")
    if FAILURES:
        print("Failed checks:", FAILURES)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
