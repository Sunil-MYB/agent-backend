"""Post-call customer feedback validation, idempotent persistence, and skip handling."""
from __future__ import annotations

import hmac
import re
import uuid
from datetime import datetime, timezone

from sqlalchemy import select

from . import db
from .models import (
    DemoSession,
    Escalation,
    EscalationStatus,
    MeetingFeedback,
    Product,
    SessionMode,
    SessionStatus,
    User,
)

TERMINAL_STATUSES = {SessionStatus.ENDED, SessionStatus.COMPLETED, SessionStatus.FAILED}
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


class FeedbackError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def sanitize_text(value: str | None, max_len: int = 2000) -> str | None:
    if value is None:
        return None
    cleaned = _CTRL_RE.sub("", str(value)).strip()
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    if not cleaned:
        return None
    return cleaned[:max_len]


def _validate_rating(value: int | None, field: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1 or value > 5:
        raise FeedbackError(f"{field} must be an integer between 1 and 5", 422)
    return value


def _did_support_participate(s, demo: DemoSession) -> tuple[bool, str | None]:
    accepted_rows = s.scalars(
        select(Escalation)
        .where(Escalation.session_id == demo.id, Escalation.status == EscalationStatus.ACCEPTED)
        .order_by(Escalation.joined_at.asc(), Escalation.pinged_at.asc())
    ).all()
    names: list[str] = []
    for esc in accepted_rows:
        if esc.teammate_id:
            u = s.get(User, esc.teammate_id)
            if u and u.full_name not in names:
                names.append(u.full_name)
    if not names and demo.assigned_teammate_id:
        teammate = s.get(User, demo.assigned_teammate_id)
        if teammate:
            names.append(teammate.full_name)
    has_support_msg = any(
        isinstance(item, dict)
        and str(item.get("speaker") or "").upper() in {"TEAMMATE", "SUPPORT_PERSON"}
        and str(item.get("action") or "") != "participant_joined"
        for item in (demo.transcript or [])
    )
    participated = bool(
        demo.mode == SessionMode.AI_WITH_HUMAN
        or demo.assigned_teammate_id is not None
        or len(accepted_rows) > 0
        or has_support_msg
    )
    return participated, (", ".join(names) if participated and names else None)


def _authorize_customer_session(s, session_id: str, guest_token: str | None, *, for_update: bool = False) -> DemoSession:
    try:
        sid = uuid.UUID(session_id)
    except ValueError:
        raise FeedbackError("Meeting session not found", 404)
    stmt = select(DemoSession).where(DemoSession.id == sid)
    if for_update:
        stmt = stmt.with_for_update()
    demo = s.scalar(stmt)
    if demo is None:
        raise FeedbackError("Meeting session not found", 404)
    if not guest_token or not demo.guest_token or not hmac.compare_digest(guest_token, demo.guest_token):
        raise FeedbackError("Not authorized to submit feedback for this meeting", 403)
    return demo


def feedback_out(row: MeetingFeedback | None, *, support_participated: bool = False) -> dict:
    if row is None:
        return {
            "status": "NOT_SUBMITTED",
            "overall_rating": None,
            "demo_usefulness_rating": None,
            "ai_experience_rating": None,
            "support_experience_rating": None,
            "liked_about_demo": None,
            "improvement_suggestions": None,
            "additional_comments": None,
            "support_participated": support_participated,
            "submitted_at": None,
            "skipped_at": None,
        }
    return {
        "id": str(row.id),
        "meeting_id": str(row.meeting_id),
        "status": row.status,
        "overall_rating": row.overall_rating,
        "demo_usefulness_rating": row.demo_usefulness_rating,
        "ai_experience_rating": row.ai_experience_rating,
        "support_experience_rating": row.support_experience_rating if row.support_participated else None,
        "liked_about_demo": row.liked_about_demo,
        "improvement_suggestions": row.improvement_suggestions,
        "additional_comments": row.additional_comments,
        "support_participated": row.support_participated,
        "submitted_at": row.submitted_at.isoformat() if row.submitted_at else None,
        "skipped_at": row.skipped_at.isoformat() if row.skipped_at else None,
    }


def get_feedback_context(session_id: str, guest_token: str | None) -> dict:
    if not db.enabled():
        raise FeedbackError("Database is not configured", 503)
    with db.session_scope() as s:
        demo = _authorize_customer_session(s, session_id, guest_token)
        product = s.get(Product, demo.product_id) if demo.product_id else None
        support_participated, support_name = _did_support_participate(s, demo)
        existing = s.scalar(select(MeetingFeedback).where(MeetingFeedback.meeting_id == demo.id))
        return {
            "meeting_id": str(demo.id),
            "room_name": demo.room_name,
            "product_name": product.name if product else "",
            "customer_name": demo.prospect_name,
            "meeting_status": demo.status.value,
            "can_submit": demo.status in TERMINAL_STATUSES,
            "support_participated": support_participated,
            "support_person_name": support_name,
            "feedback": feedback_out(existing, support_participated=support_participated),
        }


def submit_feedback(
    session_id: str,
    guest_token: str | None,
    *,
    overall_rating: int | None = None,
    demo_usefulness_rating: int | None = None,
    ai_experience_rating: int | None = None,
    support_experience_rating: int | None = None,
    liked_about_demo: str | None = None,
    improvement_suggestions: str | None = None,
    additional_comments: str | None = None,
) -> dict:
    if not db.enabled():
        raise FeedbackError("Database is not configured", 503)

    overall = _validate_rating(overall_rating, "overall_rating")
    usefulness = _validate_rating(demo_usefulness_rating, "demo_usefulness_rating")
    ai_exp = _validate_rating(ai_experience_rating, "ai_experience_rating")
    support_exp = _validate_rating(support_experience_rating, "support_experience_rating")

    liked = sanitize_text(liked_about_demo)
    improve = sanitize_text(improvement_suggestions)
    comments = sanitize_text(additional_comments)

    with db.session_scope() as s:
        demo = _authorize_customer_session(s, session_id, guest_token, for_update=True)
        if demo.status not in TERMINAL_STATUSES:
            raise FeedbackError("Feedback can only be submitted after the meeting has ended", 409)

        support_participated, _ = _did_support_participate(s, demo)
        if not support_participated:
            support_exp = None

        existing = s.scalar(
            select(MeetingFeedback).where(MeetingFeedback.meeting_id == demo.id).with_for_update()
        )
        if existing and existing.status == "SUBMITTED":
            # Idempotent handling: prevent duplicate rows or overwriting a completed submission.
            return {
                "ok": True,
                "already_submitted": True,
                "feedback": feedback_out(existing, support_participated=support_participated),
            }

        if not any(r is not None for r in (overall, usefulness, ai_exp, support_exp)) and not any(
            c is not None for c in (liked, improve, comments)
        ):
            raise FeedbackError("Please provide at least one rating or comment, or choose Skip feedback.", 400)

        now = datetime.now(timezone.utc)
        if existing is None:
            existing = MeetingFeedback(meeting_id=demo.id)
            s.add(existing)

        existing.status = "SUBMITTED"
        existing.overall_rating = overall
        existing.demo_usefulness_rating = usefulness
        existing.ai_experience_rating = ai_exp
        existing.support_experience_rating = support_exp
        existing.liked_about_demo = liked
        existing.improvement_suggestions = improve
        existing.additional_comments = comments
        existing.support_participated = support_participated
        existing.submitted_at = now
        existing.skipped_at = None
        s.flush()
        return {
            "ok": True,
            "already_submitted": False,
            "feedback": feedback_out(existing, support_participated=support_participated),
        }


def skip_feedback(session_id: str, guest_token: str | None) -> dict:
    if not db.enabled():
        raise FeedbackError("Database is not configured", 503)
    with db.session_scope() as s:
        demo = _authorize_customer_session(s, session_id, guest_token, for_update=True)
        if demo.status not in TERMINAL_STATUSES:
            raise FeedbackError("Feedback can only be skipped after the meeting has ended", 409)

        support_participated, _ = _did_support_participate(s, demo)
        existing = s.scalar(
            select(MeetingFeedback).where(MeetingFeedback.meeting_id == demo.id).with_for_update()
        )
        if existing:
            return {
                "ok": True,
                "already_recorded": True,
                "feedback": feedback_out(existing, support_participated=support_participated),
            }

        now = datetime.now(timezone.utc)
        row = MeetingFeedback(
            meeting_id=demo.id,
            status="SKIPPED",
            support_participated=support_participated,
            skipped_at=now,
        )
        s.add(row)
        s.flush()
        return {
            "ok": True,
            "already_recorded": False,
            "feedback": feedback_out(row, support_participated=support_participated),
        }


def get_feedback_for_meeting(session_id: str | uuid.UUID) -> dict:
    if not db.enabled():
        return feedback_out(None)
    mid = uuid.UUID(str(session_id))
    with db.session_scope() as s:
        demo = s.get(DemoSession, mid)
        if demo is None:
            return feedback_out(None)
        support_participated, _ = _did_support_participate(s, demo)
        row = s.scalar(select(MeetingFeedback).where(MeetingFeedback.meeting_id == mid))
        return feedback_out(row, support_participated=support_participated)
