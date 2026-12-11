"""Support-person workspace: assigned products, availability, and product handoffs."""
from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError

from . import db
from .models import (
    Availability,
    DemoSession,
    Escalation,
    EscalationStatus,
    Product,
    ProductSupportAssignment,
    RecordStatus,
    SessionMode,
    SessionStatus,
    User,
    UserRole,
)
from .store import init_and_seed, list_escalations, public_user, respond_escalation


def timeout_seconds() -> int:
    try:
        return max(1, int(os.getenv("HANDOFF_TIMEOUT_SECONDS", "60")))
    except ValueError:
        return 60


def max_meeting_participants() -> int:
    try:
        return max(3, int(os.getenv("MAX_MEETING_PARTICIPANTS", "6")))
    except ValueError:
        return 6


def max_specialists_per_meeting() -> int:
    raw = os.getenv("MAX_SPECIALISTS_PER_MEETING", "").strip()
    if raw:
        try:
            return max(1, int(raw))
        except ValueError:
            pass
    return max(1, max_meeting_participants() - 2)


def _allow_general_support_escalation() -> bool:
    return os.getenv("ALLOW_GENERAL_SUPPORT_ESCALATION", "false").strip().lower() in {"1", "true", "yes"}


def _require_product_assignment() -> bool:
    return os.getenv("REQUIRE_PRODUCT_ASSIGNMENT", "false").strip().lower() in {"1", "true", "yes"}


def _general_support_departments() -> set[str]:
    raw = os.getenv("GENERAL_SUPPORT_DEPARTMENTS", "")
    return {part.strip().lower() for part in raw.split(",") if part.strip()}


class SupportError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _effective_availability_info(s, user: User) -> dict:
    """Compute backend-authoritative live availability including active reservations and calendar policy."""
    now = datetime.now(timezone.utc)
    terminal = {SessionStatus.ENDED, SessionStatus.COMPLETED, SessionStatus.FAILED}
    in_active_call = s.scalar(
        select(Escalation.id)
        .join(DemoSession, Escalation.session_id == DemoSession.id)
        .where(
            Escalation.teammate_id == user.id,
            Escalation.status == EscalationStatus.ACCEPTED,
            Escalation.left_at.is_(None),
            ~DemoSession.status.in_(terminal),
        )
    ) is not None
    pending_calls = s.scalar(
        select(func.count())
        .select_from(Escalation)
        .join(DemoSession, Escalation.session_id == DemoSession.id)
        .where(
            Escalation.teammate_id == user.id,
            Escalation.status == EscalationStatus.PINGED,
            ~DemoSession.status.in_(terminal),
            or_(Escalation.expires_at.is_(None), Escalation.expires_at > now),
        )
    ) or 0
    respect_calendar = os.getenv("LIVE_CALL_RESPECT_CALENDAR_BUSY", "false").strip().lower() in {"1", "true", "yes"}
    calendar_busy = False
    if respect_calendar and user.availability_status == Availability.AVAILABLE and not in_active_call:
        try:
            from . import gcal
            if gcal.connected() and gcal.busy_blocks(now, now + timedelta(minutes=1)):
                calendar_busy = True
        except Exception:
            calendar_busy = False

    if user.account_status != RecordStatus.ACTIVE.value:
        effective = "INACTIVE"
    elif in_active_call or user.availability_status == Availability.BUSY:
        effective = Availability.BUSY.value
    elif pending_calls > 0 and user.availability_status == Availability.AVAILABLE:
        effective = "RINGING"
    elif calendar_busy:
        effective = "CALENDAR_BUSY"
    else:
        effective = user.availability_status.value

    return {
        "effective_availability": effective,
        "in_active_call": in_active_call,
        "pending_calls": pending_calls,
        "calendar_blocking_live_calls": respect_calendar,
    }


def dashboard(user_id: str) -> dict:
    init_and_seed()
    with db.session_scope() as s:
        _expire(s)
        user = _support(s, user_id)
        assigned = _active_assignments(s, user.id)
        avail = _effective_availability_info(s, user)
        pending = avail["pending_calls"]
        start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        today = s.scalar(
            select(func.count()).select_from(DemoSession).where(
                DemoSession.assigned_teammate_id == user.id,
                DemoSession.started_at >= start,
            )
        ) or 0
        completed = s.scalar(
            select(func.count()).select_from(DemoSession).where(
                DemoSession.assigned_teammate_id == user.id,
                DemoSession.status.in_([SessionStatus.COMPLETED, SessionStatus.ENDED]),
            )
        ) or 0
        return {
            "profile": _profile(user, s),
            "effective_availability": avail["effective_availability"],
            "in_active_call": avail["in_active_call"],
            "calendar_blocking_live_calls": avail["calendar_blocking_live_calls"],
            "total_assigned_products": len(assigned),
            "todays_meetings": today,
            "pending_requests": pending,
            "completed_sessions": completed,
        }


def profile(user_id: str) -> dict:
    init_and_seed()
    with db.session_scope() as s:
        _expire(s)
        return _profile(_support(s, user_id), s)


def products(user_id: str) -> list[dict]:
    init_and_seed()
    with db.session_scope() as s:
        user = _support(s, user_id)
        return [_assignment_out(s, row) for row in _active_assignments(s, user.id)]


def set_availability(user_id: str, status: str) -> dict:
    if status not in {item.value for item in Availability}:
        raise SupportError("Status must be Available, Busy, Away, or Offline")
    init_and_seed()
    with db.session_scope() as s:
        user = _support(s, user_id)
        user.availability_status = Availability(status)
        s.flush()
        return _profile(user, s)


def requests(user_id: str) -> list[dict]:
    init_and_seed()
    with db.session_scope() as s:
        _expire(s)
    rows = list_escalations(user_id)
    secs = timeout_seconds()
    for row in rows:
        if not row.get("expires_at") and row.get("pinged_at"):
            moment = datetime.fromisoformat(row["pinged_at"])
            row["expires_at"] = (moment + timedelta(seconds=secs)).isoformat()
    return rows


def incoming_call_payload(escalation_id: str) -> dict | None:
    if not db.enabled() or not escalation_id:
        return None
    init_and_seed()
    with db.session_scope() as s:
        esc = s.get(Escalation, _uuid(escalation_id))
        if esc is None:
            return None
        demo = s.get(DemoSession, esc.session_id)
        if demo is None:
            return None
        product = s.get(Product, demo.product_id) if demo.product_id else None
        person = s.get(User, esc.teammate_id) if esc.teammate_id else None
        inviter = s.get(User, esc.invited_by_user_id) if esc.invited_by_user_id else None
        return _incoming_out(esc, demo, product, person, inviter)


def active_incoming_call_for_user(user_id: str) -> dict | None:
    if not db.enabled() or not user_id:
        return None
    init_and_seed()
    uid = _uuid(user_id)
    with db.session_scope() as s:
        _expire(s)
        esc = s.scalar(
            select(Escalation)
            .where(
                Escalation.teammate_id == uid,
                Escalation.status == EscalationStatus.PINGED,
            )
            .order_by(Escalation.pinged_at.desc())
        )
        if esc is None:
            return None
        demo = s.get(DemoSession, esc.session_id)
        if demo is None or demo.status in {SessionStatus.COMPLETED, SessionStatus.ENDED, SessionStatus.FAILED}:
            return None
        product = s.get(Product, demo.product_id) if demo.product_id else None
        person = s.get(User, esc.teammate_id) if esc.teammate_id else None
        inviter = s.get(User, esc.invited_by_user_id) if esc.invited_by_user_id else None
        return _incoming_out(esc, demo, product, person, inviter)


def get_invitation_for_user(user_id: str, escalation_id: str) -> dict:
    init_and_seed()
    uid = _uuid(user_id)
    eid = _uuid(escalation_id)
    with db.session_scope() as s:
        _expire(s)
        esc = s.get(Escalation, eid)
        if esc is None or esc.teammate_id != uid:
            raise SupportError("Invitation not found", 404)
        demo = s.get(DemoSession, esc.session_id)
        if demo is None:
            raise SupportError("Meeting not found", 404)
        product = s.get(Product, demo.product_id) if demo.product_id else None
        person = s.get(User, uid)
        inviter = s.get(User, esc.invited_by_user_id) if esc.invited_by_user_id else None
        return _incoming_out(esc, demo, product, person, inviter)


def accept_invitation(user_id: str, escalation_id: str) -> dict:
    """Atomically verify and accept a pending handoff or specialist invitation."""
    init_and_seed()
    uid = _uuid(user_id)
    eid = _uuid(escalation_id)
    now = datetime.now(timezone.utc)
    expired_hit = False
    limit_hit = False

    with db.session_scope() as s:
        esc = s.scalar(select(Escalation).where(Escalation.id == eid).with_for_update())
        if esc is None:
            raise SupportError("Call invitation not found", 404)
        if esc.teammate_id != uid:
            raise SupportError("You are not assigned to this call invitation", 403)
        demo = s.scalar(select(DemoSession).where(DemoSession.id == esc.session_id).with_for_update())
        if demo is None:
            raise SupportError("Meeting not found", 404)
        if demo.status in {SessionStatus.COMPLETED, SessionStatus.ENDED, SessionStatus.FAILED}:
            raise SupportError("The customer has already ended this meeting", 409)

        exp = esc.expires_at or (esc.pinged_at + timedelta(seconds=timeout_seconds()))
        if esc.status == EscalationStatus.PINGED and exp <= now:
            esc.status = EscalationStatus.EXPIRED
            esc.responded_at = now
            _restore_active_if_unaccepted(s, demo)
            expired_hit = True
        elif esc.status != EscalationStatus.PINGED:
            raise SupportError(f"This call is already {esc.status.value.lower()}", 409)
        else:
            is_specialist_invite = (esc.invitation_kind or "AI_HANDOFF") == "SPECIALIST_INVITE"
            active_accepted = s.scalars(
                select(Escalation).where(
                    Escalation.session_id == demo.id,
                    Escalation.status == EscalationStatus.ACCEPTED,
                    Escalation.left_at.is_(None),
                    Escalation.id != esc.id,
                )
            ).all()
            if not is_specialist_invite and active_accepted:
                raise SupportError("Another support person has already joined this call", 409)
            if is_specialist_invite and len(active_accepted) >= max_specialists_per_meeting():
                esc.status = EscalationStatus.FAILED
                esc.responded_at = now
                _restore_active_if_unaccepted(s, demo)
                limit_hit = True
            else:
                user = s.get(User, uid)
                if user is None or user.account_status != RecordStatus.ACTIVE.value:
                    raise SupportError("Account is not active", 403)

                prev_assigned = str(demo.assigned_teammate_id) if demo.assigned_teammate_id else None
                esc.status = EscalationStatus.ACCEPTED
                esc.joined_at = now
                esc.responded_at = now
                if demo.assigned_teammate_id is None:
                    demo.assigned_teammate_id = uid
                demo.mode = SessionMode.AI_WITH_HUMAN
                demo.status = SessionStatus.ESCALATED
                product = s.get(Product, demo.product_id) if demo.product_id else None
                inviter = s.get(User, esc.invited_by_user_id) if esc.invited_by_user_id else None
                s.flush()
                return {
                    "invitation": _incoming_out(esc, demo, product, user, inviter),
                    "room_name": demo.room_name,
                    "user_name": user.full_name,
                    "user_role": user.role.value,
                    "department": user.department or "",
                    "specialty": user.specialty or "",
                    "designation": user.designation or "",
                    "previous_assigned_teammate_id": prev_assigned,
                }

    if expired_hit:
        raise SupportError("This call invitation has expired", 409)
    if limit_hit:
        raise SupportError("Meeting participant limit reached", 409)
    raise SupportError("Could not accept this call", 409)


def rollback_failed_accept(
    user_id: str,
    escalation_id: str,
    reason: str = "Failed to generate meeting access token",
    previous_assigned_teammate_id: str | None = None,
) -> dict | None:
    """Release reservation if token generation fails immediately after accept."""
    if not db.enabled():
        return None
    uid = _uuid(user_id)
    eid = _uuid(escalation_id)
    now = datetime.now(timezone.utc)
    with db.session_scope() as s:
        esc = s.scalar(select(Escalation).where(Escalation.id == eid).with_for_update())
        if esc is None or esc.teammate_id != uid:
            return None
        demo = s.scalar(select(DemoSession).where(DemoSession.id == esc.session_id).with_for_update())
        if esc.status == EscalationStatus.ACCEPTED and esc.left_at is None:
            esc.status = EscalationStatus.FAILED
            esc.joined_at = None
            esc.responded_at = now
        if demo:
            if previous_assigned_teammate_id is None and demo.assigned_teammate_id == uid:
                prior = s.scalar(
                    select(Escalation.id).where(
                        Escalation.session_id == demo.id,
                        Escalation.teammate_id == uid,
                        Escalation.status == EscalationStatus.ACCEPTED,
                        Escalation.id != esc.id,
                    )
                )
                if prior is None:
                    demo.assigned_teammate_id = None
            _restore_active_if_unaccepted(s, demo)
            remaining = s.scalar(
                select(Escalation.id).where(
                    Escalation.session_id == demo.id,
                    Escalation.status == EscalationStatus.ACCEPTED,
                    Escalation.left_at.is_(None),
                )
            )
            if remaining is None:
                demo.mode = SessionMode.AI_ONLY
        return {
            "invitation_id": str(esc.id),
            "user_id": str(uid),
            "room_name": demo.room_name if demo else "",
            "reason": reason,
        }


def decline_invitation(user_id: str, escalation_id: str) -> tuple[dict, str]:
    """Atomically decline a pending invitation and release the support reservation."""
    init_and_seed()
    uid = _uuid(user_id)
    eid = _uuid(escalation_id)
    now = datetime.now(timezone.utc)
    with db.session_scope() as s:
        esc = s.scalar(select(Escalation).where(Escalation.id == eid).with_for_update())
        if esc is None:
            raise SupportError("Call invitation not found", 404)
        if esc.teammate_id != uid:
            raise SupportError("You are not assigned to this call invitation", 403)
        if esc.status != EscalationStatus.PINGED:
            raise SupportError(f"This invitation is already {esc.status.value.lower()}", 409)
        demo = s.get(DemoSession, esc.session_id)
        if demo:
            demo = s.scalar(select(DemoSession).where(DemoSession.id == demo.id).with_for_update())
        product = s.get(Product, demo.product_id) if demo and demo.product_id else None
        user = s.get(User, uid)
        inviter = s.get(User, esc.invited_by_user_id) if esc.invited_by_user_id else None
        esc.status = EscalationStatus.DECLINED
        esc.responded_at = now
        if demo:
            _restore_active_if_unaccepted(s, demo)
        s.flush()
        room = demo.room_name if demo else ""
        payload = (
            _incoming_out(esc, demo, product, user, inviter)
            if demo
            else {
                "invitation_id": str(esc.id),
                "status": "DECLINED",
                "invitation_kind": esc.invitation_kind or "AI_HANDOFF",
                "invited_by_user_id": str(esc.invited_by_user_id) if esc.invited_by_user_id else "",
            }
        )
        return payload, room


def expire_due_invitations() -> list[dict]:
    """Expire overdue PINGED invitations in PostgreSQL, restore ACTIVE meetings, and return expired items."""
    if not db.enabled():
        return []
    init_and_seed()
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(seconds=timeout_seconds())
    expired: list[dict] = []
    touched_sessions: set[uuid.UUID] = set()
    with db.session_scope() as s:
        rows = s.scalars(
            select(Escalation)
            .where(
                Escalation.status == EscalationStatus.PINGED,
                or_(
                    Escalation.expires_at <= now,
                    (Escalation.expires_at.is_(None)) & (Escalation.pinged_at < cutoff),
                ),
            )
            .with_for_update(skip_locked=True)
        ).all()
        for row in rows:
            row.status = EscalationStatus.EXPIRED
            row.responded_at = now
            touched_sessions.add(row.session_id)
            demo = s.get(DemoSession, row.session_id)
            person = s.get(User, row.teammate_id) if row.teammate_id else None
            expired.append({
                "invitation_id": str(row.id),
                "session_id": str(row.session_id),
                "user_id": str(row.teammate_id) if row.teammate_id else "",
                "teammate_name": person.full_name if person else "",
                "room_name": demo.room_name if demo else "",
                "invitation_kind": row.invitation_kind or "AI_HANDOFF",
                "invited_by_user_id": str(row.invited_by_user_id) if row.invited_by_user_id else "",
            })
        for sid in touched_sessions:
            demo = s.scalar(select(DemoSession).where(DemoSession.id == sid).with_for_update())
            if demo:
                _restore_active_if_unaccepted(s, demo)
    return expired


def cancel_pending_invitations(room: str, reason: str = "Customer ended the meeting") -> list[dict]:
    """Cancel all pending invitations for a room and restore ACTIVE if meeting did not end."""
    if not db.enabled() or not room:
        return []
    init_and_seed()
    now = datetime.now(timezone.utc)
    cancelled: list[dict] = []
    with db.session_scope() as s:
        demo = s.scalar(select(DemoSession).where(DemoSession.room_name == room).with_for_update())
        if demo is None:
            return []
        rows = s.scalars(
            select(Escalation)
            .where(Escalation.session_id == demo.id, Escalation.status == EscalationStatus.PINGED)
            .with_for_update()
        ).all()
        for row in rows:
            row.status = EscalationStatus.CANCELLED
            row.responded_at = now
            cancelled.append({
                "invitation_id": str(row.id),
                "user_id": str(row.teammate_id) if row.teammate_id else "",
                "room_name": room,
                "reason": reason,
                "status": "CANCELLED",
            })
        _restore_active_if_unaccepted(s, demo)
    return cancelled


def mark_escalation_failed(escalation_id: str, reason: str = "Incoming call dispatch failed") -> dict | None:
    """Mark a PINGED escalation FAILED if notification dispatch fails, releasing reservation."""
    if not db.enabled() or not escalation_id:
        return None
    try:
        eid = _uuid(escalation_id)
    except SupportError:
        return None
    now = datetime.now(timezone.utc)
    with db.session_scope() as s:
        esc = s.scalar(select(Escalation).where(Escalation.id == eid).with_for_update())
        if esc is None or esc.status != EscalationStatus.PINGED:
            return None
        esc.status = EscalationStatus.FAILED
        esc.responded_at = now
        demo = s.scalar(select(DemoSession).where(DemoSession.id == esc.session_id).with_for_update())
        if demo:
            _restore_active_if_unaccepted(s, demo)
        return {
            "invitation_id": str(esc.id),
            "user_id": str(esc.teammate_id) if esc.teammate_id else "",
            "room_name": demo.room_name if demo else "",
            "reason": reason,
        }


def accept(user_id: str, escalation_id: str) -> dict:
    accepted = accept_invitation(user_id, escalation_id)
    return accepted["invitation"]


def decline(user_id: str, escalation_id: str) -> dict:
    payload, room = decline_invitation(user_id, escalation_id)
    if room and payload.get("invitation_kind") != "SPECIALIST_INVITE":
        invite_next(room)
    return payload


def room_meeting_status(user_id: str, room_name: str) -> dict:
    """Authoritative meeting status check for an authorized support person."""
    init_and_seed()
    uid = _uuid(user_id)
    with db.session_scope() as s:
        _expire(s)
        _support(s, user_id)
        demo = s.scalar(select(DemoSession).where(DemoSession.room_name == room_name))
        if demo is None:
            raise SupportError("Meeting not found", 404)
        allowed = demo.assigned_teammate_id == uid
        if not allowed:
            allowed = s.scalar(
                select(Escalation.id).where(Escalation.session_id == demo.id, Escalation.teammate_id == uid)
            ) is not None
        if not allowed and demo.product_id:
            allowed = s.scalar(
                select(ProductSupportAssignment.id).where(
                    ProductSupportAssignment.product_id == demo.product_id,
                    ProductSupportAssignment.support_person_id == uid,
                    ProductSupportAssignment.status == RecordStatus.ACTIVE.value,
                )
            ) is not None
        if not allowed:
            raise SupportError("You do not have access to this meeting", 403)
        active_specs = s.scalar(
            select(func.count()).select_from(Escalation).where(
                Escalation.session_id == demo.id,
                Escalation.status == EscalationStatus.ACCEPTED,
                Escalation.left_at.is_(None),
            )
        ) or 0
        pending_specs = s.scalar(
            select(func.count()).select_from(Escalation).where(
                Escalation.session_id == demo.id,
                Escalation.status == EscalationStatus.PINGED,
            )
        ) or 0
        product = s.get(Product, demo.product_id) if demo.product_id else None
        return {
            "sessionId": str(demo.id),
            "roomName": demo.room_name,
            "productName": product.name if product else "",
            "status": demo.status.value,
            "endedBy": demo.ended_by,
            "reason": demo.end_reason,
            "endedAt": _iso(demo.ended_at),
            "activeSpecialistCount": active_specs,
            "pendingSpecialistCount": pending_specs,
            "maxSpecialists": max_specialists_per_meeting(),
            "maxParticipants": max_meeting_participants(),
        }


def meetings(user_id: str) -> list[dict]:
    init_and_seed()
    with db.session_scope() as s:
        user = _support(s, user_id)
        joined_session_ids = select(Escalation.session_id).where(
            Escalation.teammate_id == user.id,
            Escalation.status == EscalationStatus.ACCEPTED,
        )
        rows = s.scalars(
            select(DemoSession)
            .where(
                or_(
                    DemoSession.assigned_teammate_id == user.id,
                    DemoSession.id.in_(joined_session_ids),
                )
            )
            .order_by(DemoSession.started_at.desc())
        ).all()
        return [_meeting_out(s, row) for row in rows]


def transcript(user_id: str, meeting_id: str) -> dict:
    init_and_seed()
    with db.session_scope() as s:
        user = _support(s, user_id)
        demo = s.get(DemoSession, _uuid(meeting_id))
        if demo is None or not _can_read(s, user.id, demo):
            raise SupportError("Meeting not found", 404)
        product = s.get(Product, demo.product_id) if demo.product_id else None
        primary = s.get(User, demo.assigned_teammate_id) if demo.assigned_teammate_id else None
        esc_rows = s.scalars(
            select(Escalation)
            .where(Escalation.session_id == demo.id, Escalation.status == EscalationStatus.ACCEPTED)
            .order_by(Escalation.joined_at.asc(), Escalation.pinged_at.asc())
        ).all()
        user_cache: dict[uuid.UUID, User] = {}
        for esc in esc_rows:
            if esc.teammate_id and esc.teammate_id not in user_cache:
                u = s.get(User, esc.teammate_id)
                if u:
                    user_cache[esc.teammate_id] = u
        messages = []
        for index, item in enumerate(demo.transcript or []):
            sp_type = _speaker(item.get("speaker"))
            sp_name = str(item.get("speaker_name") or "").strip()
            if not sp_name:
                uid_raw = str(item.get("user_id") or "").strip()
                if uid_raw:
                    try:
                        u = user_cache.get(uuid.UUID(uid_raw)) or s.get(User, uuid.UUID(uid_raw))
                        if u:
                            sp_name = u.full_name
                    except ValueError:
                        pass
            if not sp_name:
                if sp_type == "CUSTOMER":
                    sp_name = demo.prospect_name or "Customer"
                elif sp_type == "AI":
                    sp_name = "MetaMate AI"
                elif sp_type == "SUPPORT_PERSON":
                    sp_name = (primary.full_name if primary else None) or "Support Person"
                else:
                    sp_name = "System"
            messages.append({
                "id": f"{demo.id}-{index}",
                "speaker_type": sp_type,
                "speaker_name": sp_name,
                "content": item.get("text") or "",
                "created_at": item.get("timestamp"),
            })
        participants = []
        seen_names: list[str] = []
        for esc in esc_rows:
            u = user_cache.get(esc.teammate_id) if esc.teammate_id else None
            if u and u.full_name not in seen_names:
                seen_names.append(u.full_name)
            inviter = s.get(User, esc.invited_by_user_id) if esc.invited_by_user_id else None
            dur_s = None
            if esc.joined_at:
                end_ref = esc.left_at or demo.ended_at
                if end_ref:
                    dur_s = max(0, int((end_ref - esc.joined_at).total_seconds()))
            participants.append({
                "support_person_id": str(esc.teammate_id) if esc.teammate_id else "",
                "name": u.full_name if u else "Support Person",
                "department": u.department if u else None,
                "expertise": u.specialty if u else None,
                "joined_at": _iso(esc.joined_at),
                "left_at": _iso(esc.left_at),
                "duration_seconds": dur_s,
                "invitation_status": "LEFT" if esc.left_at else esc.status.value,
                "invited_by": inviter.full_name if inviter else ("MetaMate AI" if esc.invitation_kind == "AI_HANDOFF" else None),
                "invitation_reason": esc.trigger_reason,
            })
        return {
            "meeting_id": str(demo.id),
            "room_name": demo.room_name,
            "product_name": product.name if product else "",
            "customer_name": demo.prospect_name,
            "status": demo.status.value,
            "started_at": _iso(demo.started_at),
            "ended_at": _iso(demo.ended_at),
            "support_person": ", ".join(seen_names) if seen_names else user.full_name,
            "participants": participants,
            "total_messages": len(messages),
            "messages": messages,
        }


def _candidate_score(person: User, topic: str, reason: str) -> int:
    text = f"{topic} {reason}".lower()
    if not text.strip():
        return 0
    tokens = [part.strip().lower() for part in (person.specialty or "").split(",") if part.strip()]
    if person.department:
        tokens.append(person.department.strip().lower())
    return sum(1 for tok in dict.fromkeys(tokens) if tok and tok in text)


def _select_candidates(s, demo: DemoSession, topic: str, reason: str) -> tuple[str, list[User]]:
    """Return ('assigned'|'fallback', locked User rows ordered by priority)."""
    assignments: list[ProductSupportAssignment] = []
    if demo.product_id:
        prod = s.get(Product, demo.product_id)
        if prod and prod.status == RecordStatus.ACTIVE.value:
            assignments = _active_assignments_for_product(s, demo.product_id)

    if assignments:
        cand_ids = sorted({row.support_person_id for row in assignments}, key=str)
        people = list(
            s.scalars(select(User).where(User.id.in_(cand_ids)).order_by(User.id).with_for_update()).all()
        )
        # Preserve assignment order as tie-breaker, boosted by topic match when present.
        order_map = {row.support_person_id: idx for idx, row in enumerate(assignments)}
        people.sort(key=lambda u: (-_candidate_score(u, topic, reason), order_map.get(u.id, 9999)))
        return "assigned", people

    # Fallback: include BOTH SUPPORT_PERSON and TEAMMATE; topic keywords prioritize without excluding.
    fallback_people = list(
        s.scalars(
            select(User)
            .where(
                User.role.in_([UserRole.SUPPORT_PERSON, UserRole.TEAMMATE]),
                User.account_status == RecordStatus.ACTIVE.value,
                User.availability_status == Availability.AVAILABLE,
            )
            .order_by(User.id)
            .with_for_update()
        ).all()
    )
    fallback_people.sort(
        key=lambda u: (
            -_candidate_score(u, topic, reason),
            0 if u.role == UserRole.SUPPORT_PERSON else 1,
            u.full_name.lower(),
        )
    )
    return "fallback", fallback_people


def handoff_owner(room: str, topic: str = "", reason: str = ""):
    """Inspect eligible available support person for this call without reserving yet."""
    if not db.enabled():
        return "fallback", None
    init_and_seed()
    with db.session_scope() as s:
        _expire(s)
        demo = s.scalar(select(DemoSession).where(DemoSession.room_name == room))
        if demo is None:
            return "fallback", None
        kind, candidates = _select_candidates(s, demo, topic, reason)
        if not candidates and kind == "assigned":
            return "fallback", None
        if not candidates:
            return "none", None
        busy = _reserved_ids(s)
        already = _excluded_for_session(s, demo.id)
        for person in candidates:
            if person.id in busy or person.id in already:
                continue
            if person.account_status != RecordStatus.ACTIVE.value:
                continue
            if person.availability_status != Availability.AVAILABLE:
                continue
            s.expunge(person)
            return "owner", person
        return "none", None


def handoff_and_reserve(
    room: str,
    *,
    reason: str,
    question: str = "",
    topic: str = "",
    timeout_seconds_override: int | None = None,
    cascade: bool = False,
    exclude_user_ids: set[uuid.UUID] | None = None,
) -> tuple[str, dict | None, str | None]:
    """Atomically select an eligible support person and create their PINGED reservation in one transaction."""
    if not db.enabled():
        return "fallback", None, None
    init_and_seed()
    timeout = (
        timeout_seconds_override
        if timeout_seconds_override is not None
        else timeout_seconds()
    )
    now = datetime.now(timezone.utc)
    terminal = {SessionStatus.COMPLETED, SessionStatus.ENDED, SessionStatus.FAILED}

    with db.session_scope() as s:
        _expire(s)
        demo = s.scalar(select(DemoSession).where(DemoSession.room_name == room).with_for_update())
        if demo is None or demo.status in terminal:
            return "ended", None, None

        existing_pinged = s.scalar(
            select(Escalation)
            .where(
                Escalation.session_id == demo.id,
                Escalation.status == EscalationStatus.PINGED,
                or_(Escalation.expires_at.is_(None), Escalation.expires_at > now),
            )
            .order_by(Escalation.pinged_at.desc())
        )
        if existing_pinged is not None:
            existing_user = s.get(User, existing_pinged.teammate_id) if existing_pinged.teammate_id else None
            return (
                "already_pending",
                {
                    "user_id": str(existing_user.id) if existing_user else "",
                    "name": existing_user.full_name if existing_user else "Support",
                    "email": existing_user.email if existing_user else "",
                    "role": (existing_user.department or existing_user.role.value) if existing_user else "Support",
                },
                str(existing_pinged.id),
            )

        existing_joined = s.scalar(
            select(Escalation)
            .where(
                Escalation.session_id == demo.id,
                Escalation.status == EscalationStatus.ACCEPTED,
                Escalation.left_at.is_(None),
            )
            .order_by(Escalation.joined_at.desc())
        )
        if existing_joined is not None:
            existing_user = s.get(User, existing_joined.teammate_id) if existing_joined.teammate_id else None
            return (
                "already_joined",
                {
                    "user_id": str(existing_user.id) if existing_user else "",
                    "name": existing_user.full_name if existing_user else "Support",
                    "email": existing_user.email if existing_user else "",
                    "role": (existing_user.department or existing_user.role.value) if existing_user else "Support",
                },
                str(existing_joined.id),
            )

        _, candidates = _select_candidates(s, demo, topic, reason)
        if not candidates:
            return "none", None, None

        busy = _reserved_ids(s)
        already = _excluded_for_session(s, demo.id, cascade=cascade)
        if exclude_user_ids:
            already |= set(exclude_user_ids)
        if not cascade:
            prior_rejects = _prior_rejection_counts(s, demo.id)
            candidates.sort(key=lambda u: prior_rejects.get(u.id, 0))

        for person in candidates:
            if person.id in busy or person.id in already:
                continue
            if person.account_status != RecordStatus.ACTIVE.value:
                continue
            if person.availability_status != Availability.AVAILABLE:
                continue

            esc = Escalation(
                session_id=demo.id,
                teammate_id=person.id,
                trigger_reason=reason,
                prospect_question=question or reason,
                status=EscalationStatus.PINGED,
                pinged_at=now,
                expires_at=now + timedelta(seconds=timeout),
            )
            demo.status = SessionStatus.ESCALATED
            try:
                with s.begin_nested():
                    s.add(esc)
                    s.flush()
            except IntegrityError:
                # Concurrent transaction reserved this person between select and insert; try next candidate.
                continue

            person_out = {
                "user_id": str(person.id),
                "name": person.full_name,
                "email": person.email,
                "role": person.department or person.role.value,
            }
            return "owner", person_out, str(esc.id)

        _restore_active_if_unaccepted(s, demo)
        return "none", None, None


def invite_next(room: str) -> str | None:
    """After decline, expiry, or dispatch failure, atomically reserve the next free eligible support person."""
    kind, _person, escalation_id = handoff_and_reserve(
        room,
        reason="Previous specialist was unavailable",
        question="",
        topic="",
        cascade=True,
    )
    if kind != "owner":
        return None
    return escalation_id


def _active_assignments(s, user_id: uuid.UUID) -> list[ProductSupportAssignment]:
    return list(s.scalars(
        select(ProductSupportAssignment)
        .where(
            ProductSupportAssignment.support_person_id == user_id,
            ProductSupportAssignment.status == RecordStatus.ACTIVE.value,
        )
        .order_by(ProductSupportAssignment.assigned_at.desc())
    ).all())


def _active_assignments_for_product(s, product_id: uuid.UUID) -> list[ProductSupportAssignment]:
    return list(s.scalars(
        select(ProductSupportAssignment)
        .where(
            ProductSupportAssignment.product_id == product_id,
            ProductSupportAssignment.status == RecordStatus.ACTIVE.value,
        )
        .order_by(ProductSupportAssignment.assigned_at.asc())
    ).all())


def _excluded_for_session(s, session_id: uuid.UUID, *, cascade: bool = False) -> set[uuid.UUID]:
    """Prevent duplicate active invitations; skip recent declines/timeouts only during an active cascade."""
    cascade_statuses = {
        EscalationStatus.DECLINED,
        EscalationStatus.EXPIRED,
        EscalationStatus.TIMEOUT,
        EscalationStatus.FAILED,
    }
    excluded: set[uuid.UUID] = set()
    for row in s.scalars(select(Escalation).where(Escalation.session_id == session_id)).all():
        if not row.teammate_id:
            continue
        if row.status == EscalationStatus.PINGED or (
            row.status == EscalationStatus.ACCEPTED and row.left_at is None
        ):
            excluded.add(row.teammate_id)
        elif cascade and row.status in cascade_statuses:
            excluded.add(row.teammate_id)
    return excluded


def _prior_rejection_counts(s, session_id: uuid.UUID) -> dict[uuid.UUID, int]:
    """Deprioritize candidates who previously declined/expired earlier in the meeting without permanently blocking them."""
    counts: dict[uuid.UUID, int] = {}
    for row in s.scalars(
        select(Escalation).where(
            Escalation.session_id == session_id,
            Escalation.status.in_([
                EscalationStatus.DECLINED,
                EscalationStatus.EXPIRED,
                EscalationStatus.TIMEOUT,
                EscalationStatus.FAILED,
            ]),
        )
    ).all():
        if row.teammate_id:
            counts[row.teammate_id] = counts.get(row.teammate_id, 0) + 1
    return counts


def _restore_active_if_unaccepted(s, demo: DemoSession) -> None:
    if demo.status != SessionStatus.ESCALATED:
        return
    still_busy = s.scalar(
        select(Escalation.id).where(
            Escalation.session_id == demo.id,
            or_(
                Escalation.status == EscalationStatus.PINGED,
                (Escalation.status == EscalationStatus.ACCEPTED) & (Escalation.left_at.is_(None)),
            ),
        )
    )
    if still_busy is None:
        demo.status = SessionStatus.ACTIVE


def _reserved_ids(s) -> set[uuid.UUID]:
    """Only genuinely active reservations (pending PINGED calls and ACCEPTED participants who have not left)."""
    reserved: set[uuid.UUID] = set()
    now = datetime.now(timezone.utc)
    terminal = {SessionStatus.ENDED, SessionStatus.COMPLETED, SessionStatus.FAILED}

    pinged_rows = s.execute(
        select(Escalation.teammate_id)
        .join(DemoSession, Escalation.session_id == DemoSession.id)
        .where(
            Escalation.status == EscalationStatus.PINGED,
            Escalation.teammate_id.is_not(None),
            ~DemoSession.status.in_(terminal),
            or_(Escalation.expires_at.is_(None), Escalation.expires_at > now),
        )
    ).all()
    for (uid,) in pinged_rows:
        if uid:
            reserved.add(uid)

    active_rows = s.execute(
        select(Escalation.teammate_id)
        .join(DemoSession, Escalation.session_id == DemoSession.id)
        .where(
            Escalation.status == EscalationStatus.ACCEPTED,
            Escalation.left_at.is_(None),
            Escalation.teammate_id.is_not(None),
            DemoSession.status.in_([SessionStatus.ACTIVE, SessionStatus.ESCALATED]),
        )
    ).all()
    for (uid,) in active_rows:
        if uid:
            reserved.add(uid)

    return reserved


def open_accepted_rooms() -> list[str]:
    if not db.enabled():
        return []
    with db.session_scope() as s:
        rows = s.execute(
            select(DemoSession.room_name)
            .join(Escalation, Escalation.session_id == DemoSession.id)
            .where(
                Escalation.status == EscalationStatus.ACCEPTED,
                Escalation.left_at.is_(None),
            )
            .distinct()
        ).all()
        return [r[0] for r in rows if r[0]]


def reconcile_stale_reservations(
    *,
    room_presence: dict[str, set[str] | None] | None = None,
    heartbeats: dict[str, float] | None = None,
    stale_seconds: float | None = None,
) -> int:
    """Reconcile orphan ACCEPTED/PINGED reservations from crashed/absent rooms without killing active long calls."""
    if not db.enabled():
        return 0
    init_and_seed()
    now = datetime.now(timezone.utc)
    now_ts = now.timestamp()
    stale_threshold = stale_seconds if stale_seconds is not None else max(
        60.0, float(os.getenv("STALE_RESERVATION_SECONDS", "120"))
    )
    terminal = {SessionStatus.ENDED, SessionStatus.COMPLETED, SessionStatus.FAILED}
    released = 0

    with db.session_scope() as s:
        _expire(s)
        open_accepted = s.scalars(
            select(Escalation).where(
                Escalation.status == EscalationStatus.ACCEPTED,
                Escalation.left_at.is_(None),
            ).with_for_update()
        ).all()
        for esc in open_accepted:
            demo = s.scalar(select(DemoSession).where(DemoSession.id == esc.session_id).with_for_update())
            if demo is None or demo.status in terminal:
                esc.left_at = (demo.ended_at if demo and demo.ended_at else now)
                released += 1
                continue

            # If caller supplied authoritative LiveKit room presence (`None` means room deleted/missing):
            if room_presence is not None and demo.room_name in room_presence:
                present_ids = room_presence[demo.room_name]
                uid_str = str(esc.teammate_id) if esc.teammate_id else ""
                last_hb = (heartbeats or {}).get(uid_str)
                hb_stale = (last_hb is None) or ((now_ts - last_hb) > stale_threshold)
                if present_ids is None:
                    # Room confirmed deleted/absent in LiveKit
                    if (now - (esc.joined_at or esc.pinged_at)).total_seconds() > stale_threshold:
                        esc.left_at = now
                        _restore_active_if_unaccepted(s, demo)
                        released += 1
                elif uid_str and uid_str not in present_ids and hb_stale:
                    if (now - (esc.joined_at or esc.pinged_at)).total_seconds() > stale_threshold:
                        esc.left_at = now
                        _restore_active_if_unaccepted(s, demo)
                        released += 1
    return released


def _expire(s) -> None:
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(seconds=timeout_seconds())
    rows = s.scalars(
        select(Escalation).where(
            Escalation.status == EscalationStatus.PINGED,
            or_(
                Escalation.expires_at <= now,
                (Escalation.expires_at.is_(None)) & (Escalation.pinged_at < cutoff),
            ),
        )
    ).all()
    touched: set[uuid.UUID] = set()
    for row in rows:
        row.status = EscalationStatus.EXPIRED
        row.responded_at = now
        touched.add(row.session_id)
    for sid in touched:
        demo = s.scalar(select(DemoSession).where(DemoSession.id == sid).with_for_update())
        if demo:
            _restore_active_if_unaccepted(s, demo)


def _support(s, user_id: str) -> User:
    try:
        user = s.get(User, uuid.UUID(user_id))
    except ValueError:
        raise SupportError("Invalid id")
    if user is None or user.role != UserRole.SUPPORT_PERSON:
        raise SupportError("Support person not found", 403)
    return user


def _can_read(s, user_id: uuid.UUID, demo: DemoSession) -> bool:
    if demo.assigned_teammate_id == user_id:
        return True
    esc = s.scalar(
        select(Escalation).where(
            Escalation.session_id == demo.id,
            Escalation.teammate_id == user_id,
        )
    )
    return esc is not None


def _incoming_out(
    esc: Escalation,
    demo: DemoSession,
    product: Product | None,
    person: User | None,
    inviter: User | None = None,
) -> dict:
    secs = timeout_seconds()
    expires = esc.expires_at or (esc.pinged_at + timedelta(seconds=secs))
    kind = esc.invitation_kind or "AI_HANDOFF"
    inviter_name = inviter.full_name if inviter else ""
    caller = f"{inviter_name} (Support)" if (kind == "SPECIALIST_INVITE" and inviter_name) else "MetaMate AI"
    if esc.status == EscalationStatus.PINGED:
        status_out = "PENDING"
    elif esc.status == EscalationStatus.ACCEPTED and esc.left_at is not None:
        status_out = "LEFT"
    else:
        status_out = esc.status.value
    return {
        "invitation_id": str(esc.id),
        "escalation_id": str(esc.id),
        "session_id": str(demo.id),
        "room_name": demo.room_name,
        "caller_identity": caller,
        "invitation_kind": kind,
        "invited_by_user_id": str(esc.invited_by_user_id) if esc.invited_by_user_id else "",
        "invited_by_name": inviter_name,
        "product_id": str(product.id) if product else "",
        "product_name": product.name if product else (os.getenv("DEMO_PRODUCT_NAME") or "MetaMate Product"),
        "customer_name": demo.prospect_name or "Customer",
        "reason": esc.trigger_reason,
        "question": esc.prospect_question or esc.trigger_reason,
        "received_at": _iso(esc.pinged_at),
        "expires_at": _iso(expires),
        "timeout_seconds": secs,
        "status": status_out,
        "teammate_id": str(esc.teammate_id) if esc.teammate_id else "",
        "teammate_name": person.full_name if person else "",
    }


def _assignment_out(s, row: ProductSupportAssignment) -> dict:
    product = s.get(Product, row.product_id)
    return {
        "assignment_id": str(row.id),
        "assignment_status": row.status,
        "product_id": str(row.product_id),
        "name": product.name if product else "",
        "url": product.target_url if product else "",
        "description": (product.description or "") if product else "",
        "status": product.status if product else "",
    }


def _meeting_out(s, row: DemoSession) -> dict:
    product = s.get(Product, row.product_id) if row.product_id else None
    return {
        "id": str(row.id),
        "room_name": row.room_name,
        "product_name": product.name if product else "",
        "customer_name": row.prospect_name,
        "status": row.status.value,
        "started_at": _iso(row.started_at),
        "ended_at": _iso(row.ended_at),
    }


def _profile(user: User, s=None) -> dict:
    data = public_user(user)
    data["initials"] = "".join(part[:1] for part in user.full_name.split()[:2]).upper() or "S"
    if s is not None and user.role == UserRole.SUPPORT_PERSON:
        avail = _effective_availability_info(s, user)
        data.update(avail)
    else:
        data.setdefault("effective_availability", user.availability_status.value)
        data.setdefault("in_active_call", False)
        data.setdefault("calendar_blocking_live_calls", False)
    return data


def _speaker(value: str | None) -> str:
    speaker = (value or "").upper()
    if speaker in {"PROSPECT", "CUSTOMER"}:
        return "CUSTOMER"
    if speaker in {"AGENT", "AI", "METAMATE"}:
        return "AI"
    if speaker in {"TEAMMATE", "SUPPORT", "SUPPORT_PERSON", "HUMAN"}:
        return "SUPPORT_PERSON"
    return "SYSTEM"


def _uuid(value: str) -> uuid.UUID:
    try:
        return uuid.UUID(value)
    except ValueError:
        raise SupportError("Invalid id")


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _resolve_meeting(s, meeting_id_or_room: str, *, for_update: bool = False) -> DemoSession:
    raw = (meeting_id_or_room or "").strip()
    if not raw:
        raise SupportError("Meeting not found", 404)
    stmt = None
    try:
        mid = uuid.UUID(raw)
        stmt = select(DemoSession).where(DemoSession.id == mid)
    except ValueError:
        stmt = select(DemoSession).where(DemoSession.room_name == raw)
    if for_update:
        stmt = stmt.with_for_update()
    demo = s.scalar(stmt)
    if demo is None:
        raise SupportError("Meeting not found", 404)
    return demo


def _require_joined_support(s, demo: DemoSession, requester_id: uuid.UUID) -> User:
    user = s.get(User, requester_id)
    if (
        user is None
        or user.role != UserRole.SUPPORT_PERSON
        or user.account_status != RecordStatus.ACTIVE.value
    ):
        raise SupportError("Active support person account required", 403)
    joined = s.scalar(
        select(Escalation.id).where(
            Escalation.session_id == demo.id,
            Escalation.teammate_id == requester_id,
            Escalation.status == EscalationStatus.ACCEPTED,
            Escalation.left_at.is_(None),
        )
    )
    if joined is None:
        raise SupportError("Only a Support Person currently joined in this meeting can perform this action", 403)
    return user


def _qualified_specialists_for_meeting(s, demo: DemoSession) -> tuple[bool, set[uuid.UUID], list[User]]:
    """Return (has_product_assignments, assigned_ids, qualified_active_support_users)."""
    assigned_ids: set[uuid.UUID] = set()
    has_assignments = False
    if demo.product_id:
        prod = s.get(Product, demo.product_id)
        if prod and prod.status == RecordStatus.ACTIVE.value:
            assignments = _active_assignments_for_product(s, demo.product_id)
            if assignments:
                has_assignments = True
                assigned_ids = {row.support_person_id for row in assignments}

    all_active = list(
        s.scalars(
            select(User)
            .where(
                User.role == UserRole.SUPPORT_PERSON,
                User.account_status == RecordStatus.ACTIVE.value,
            )
            .order_by(User.full_name.asc(), User.id.asc())
        ).all()
    )

    if has_assignments:
        if _allow_general_support_escalation():
            return True, assigned_ids, all_active
        general_depts = _general_support_departments()
        qualified = [
            u for u in all_active
            if u.id in assigned_ids or (u.department and u.department.strip().lower() in general_depts)
        ]
        return True, assigned_ids, qualified

    if demo.product_id and _require_product_assignment():
        return False, assigned_ids, []
    return False, assigned_ids, all_active


def _meeting_specialist_counts(s, session_id: uuid.UUID) -> tuple[set[uuid.UUID], set[uuid.UUID]]:
    """Return (active_user_ids, pending_user_ids) for this meeting."""
    now = datetime.now(timezone.utc)
    active_ids = {
        uid for uid in s.scalars(
            select(Escalation.teammate_id).where(
                Escalation.session_id == session_id,
                Escalation.status == EscalationStatus.ACCEPTED,
                Escalation.left_at.is_(None),
                Escalation.teammate_id.is_not(None),
            )
        ).all() if uid
    }
    pending_ids = {
        uid for uid in s.scalars(
            select(Escalation.teammate_id).where(
                Escalation.session_id == session_id,
                Escalation.status == EscalationStatus.PINGED,
                Escalation.teammate_id.is_not(None),
                or_(Escalation.expires_at.is_(None), Escalation.expires_at > now),
            )
        ).all() if uid
    }
    return active_ids, pending_ids


def _specialist_directory_item(
    s,
    person: User,
    *,
    product_name: str,
    product_assigned: bool,
    active_in_meeting: bool,
    pending_in_meeting: bool,
    reserved_elsewhere: bool,
    remaining_slots: int,
) -> dict:
    avail_info = _effective_availability_info(s, person)
    raw_effective = avail_info["effective_availability"]

    if active_in_meeting or avail_info["in_active_call"] or avail_info["pending_calls"] > 0 or raw_effective == "RINGING":
        effective = Availability.BUSY.value
    elif raw_effective == "CALENDAR_BUSY":
        effective = Availability.BUSY.value
    elif raw_effective in {Availability.AVAILABLE.value, Availability.BUSY.value, Availability.AWAY.value, Availability.OFFLINE.value}:
        effective = raw_effective
    else:
        effective = person.availability_status.value

    unavailable_reason: str | None = None
    if active_in_meeting:
        unavailable_reason = "Already in this meeting"
    elif pending_in_meeting:
        unavailable_reason = "Invitation pending for this meeting"
    elif avail_info["in_active_call"] or reserved_elsewhere:
        unavailable_reason = "Currently in another active call or reserved"
    elif avail_info["pending_calls"] > 0 or raw_effective == "RINGING":
        unavailable_reason = "Responding to another call"
    elif raw_effective == "CALENDAR_BUSY":
        unavailable_reason = "Busy on calendar"
    elif person.availability_status != Availability.AVAILABLE:
        unavailable_reason = f"Status is {person.availability_status.value}"
    elif remaining_slots <= 0:
        unavailable_reason = "Meeting participant limit reached"

    can_invite = (
        effective == Availability.AVAILABLE.value
        and raw_effective == Availability.AVAILABLE.value
        and not active_in_meeting
        and not pending_in_meeting
        and not reserved_elsewhere
        and not avail_info["in_active_call"]
        and avail_info["pending_calls"] == 0
        and remaining_slots > 0
    )
    initials = "".join(part[:1] for part in (person.full_name or "").split()[:2]).upper() or "S"
    return {
        "id": str(person.id),
        "full_name": person.full_name,
        "initials": initials,
        "department": person.department or "",
        "designation": person.designation or "",
        "expertise": person.specialty or "",
        "availability_status": person.availability_status.value,
        "effective_availability": effective,
        "product_assigned": product_assigned,
        "product_name": product_name if product_assigned else "",
        "in_this_meeting": active_in_meeting,
        "pending_in_this_meeting": pending_in_meeting,
        "can_invite": can_invite,
        "unavailable_reason": unavailable_reason,
    }


def _meeting_invitations_out(s, demo: DemoSession) -> list[dict]:
    now = datetime.now(timezone.utc)
    rows = s.scalars(
        select(Escalation)
        .where(Escalation.session_id == demo.id)
        .order_by(Escalation.pinged_at.desc())
    ).all()
    product = s.get(Product, demo.product_id) if demo.product_id else None
    out: list[dict] = []
    for row in rows:
        person = s.get(User, row.teammate_id) if row.teammate_id else None
        inviter = s.get(User, row.invited_by_user_id) if row.invited_by_user_id else None
        item = _incoming_out(row, demo, product, person, inviter)
        item["department"] = person.department if person else ""
        item["expertise"] = person.specialty if person else ""
        item["joined_at"] = _iso(row.joined_at)
        item["left_at"] = _iso(row.left_at)
        item["responded_at"] = _iso(row.responded_at)
        item["is_expired"] = bool(row.status == EscalationStatus.PINGED and row.expires_at and row.expires_at <= now)
        out.append(item)
    return out


def eligible_specialists(
    requester_id: str,
    meeting_id: str,
    *,
    search: str = "",
    department: str = "",
    expertise: str = "",
) -> dict:
    """List eligible specialists for an active meeting, verified for an already-joined Support Person."""
    init_and_seed()
    requester_uid = _uuid(requester_id)
    terminal = {SessionStatus.COMPLETED, SessionStatus.ENDED, SessionStatus.FAILED}

    with db.session_scope() as s:
        _expire(s)
        demo = _resolve_meeting(s, meeting_id)
        if demo.status in terminal:
            raise SupportError("This meeting has already ended", 409)
        _require_joined_support(s, demo, requester_uid)

        product = s.get(Product, demo.product_id) if demo.product_id else None
        product_name = product.name if product else (os.getenv("DEMO_PRODUCT_NAME") or "General Support")
        has_assignments, assigned_ids, qualified = _qualified_specialists_for_meeting(s, demo)
        active_ids, pending_ids = _meeting_specialist_counts(s, demo.id)
        max_specs = max_specialists_per_meeting()
        used_slots = len(active_ids) + len(pending_ids)
        remaining_slots = max(0, max_specs - used_slots)
        reserved_all = _reserved_ids(s)

        departments: list[str] = sorted({
            u.department.strip()
            for u in qualified
            if u.id != requester_uid and u.department and u.department.strip()
        })

        search_q = search.strip().lower()
        dept_q = department.strip().lower()
        exp_q = expertise.strip().lower()

        items: list[dict] = []
        for person in qualified:
            if person.id == requester_uid:
                continue
            item = _specialist_directory_item(
                s,
                person,
                product_name=product_name,
                product_assigned=(person.id in assigned_ids) if has_assignments else True,
                active_in_meeting=(person.id in active_ids),
                pending_in_meeting=(person.id in pending_ids),
                reserved_elsewhere=(person.id in reserved_all and person.id not in active_ids and person.id not in pending_ids),
                remaining_slots=remaining_slots,
            )
            if dept_q and item["department"].lower() != dept_q:
                continue
            if exp_q and exp_q not in item["expertise"].lower():
                continue
            if search_q:
                haystack = f"{item['full_name']} {item['department']} {item['designation']} {item['expertise']}".lower()
                if search_q not in haystack:
                    continue
            items.append(item)

        items.sort(key=lambda it: (
            0 if it["can_invite"] else (1 if it["effective_availability"] == "AVAILABLE" else 2),
            it["full_name"].lower(),
        ))
        return {
            "meeting_id": str(demo.id),
            "room_name": demo.room_name,
            "product_name": product_name,
            "active_specialist_count": len(active_ids),
            "pending_invitation_count": len(pending_ids),
            "max_specialists": max_specs,
            "max_participants": max_meeting_participants(),
            "remaining_slots": remaining_slots,
            "departments": departments,
            "specialists": items,
            "invitations": _meeting_invitations_out(s, demo),
        }


def list_meeting_specialists(requester_id: str, meeting_id: str) -> dict:
    """Return active specialists and invitation statuses for an authorized Support Person."""
    init_and_seed()
    requester_uid = _uuid(requester_id)
    with db.session_scope() as s:
        _expire(s)
        demo = _resolve_meeting(s, meeting_id)
        _require_joined_support(s, demo, requester_uid)
        active_ids, pending_ids = _meeting_specialist_counts(s, demo.id)
        max_specs = max_specialists_per_meeting()
        return {
            "meeting_id": str(demo.id),
            "room_name": demo.room_name,
            "meeting_status": demo.status.value,
            "active_specialist_count": len(active_ids),
            "pending_invitation_count": len(pending_ids),
            "max_specialists": max_specs,
            "max_participants": max_meeting_participants(),
            "remaining_slots": max(0, max_specs - len(active_ids) - len(pending_ids)),
            "invitations": _meeting_invitations_out(s, demo),
        }


def invite_specialist(
    requester_id: str,
    meeting_id: str,
    target_user_id: str,
    reason: str = "",
) -> dict:
    """Atomically verify eligibility, reserve target specialist, and create a SPECIALIST_INVITE."""
    init_and_seed()
    requester_uid = _uuid(requester_id)
    target_uid = _uuid(target_user_id)
    if requester_uid == target_uid:
        raise SupportError("You cannot invite yourself to this meeting", 400)

    cleaned_reason = (reason or "").strip()[:500] or "Additional specialist assistance requested"
    terminal = {SessionStatus.COMPLETED, SessionStatus.ENDED, SessionStatus.FAILED}
    now = datetime.now(timezone.utc)
    timeout = timeout_seconds()

    with db.session_scope() as s:
        _expire(s)
        demo = _resolve_meeting(s, meeting_id, for_update=True)
        if demo.status in terminal:
            raise SupportError("Cannot invite a specialist because the meeting has ended", 409)

        requester = _require_joined_support(s, demo, requester_uid)

        target = s.scalar(select(User).where(User.id == target_uid).with_for_update())
        if target is None or target.role != UserRole.SUPPORT_PERSON:
            raise SupportError("Target support specialist not found", 404)
        if target.account_status != RecordStatus.ACTIVE.value:
            raise SupportError("Selected specialist account is inactive", 409)

        has_assignments, assigned_ids, qualified = _qualified_specialists_for_meeting(s, demo)
        if target.id not in {u.id for u in qualified}:
            if has_assignments and target.id not in assigned_ids:
                raise SupportError("Selected specialist is not assigned to this product", 403)
            raise SupportError("Selected specialist is not eligible for this meeting", 403)

        active_ids, pending_ids = _meeting_specialist_counts(s, demo.id)
        if target.id in active_ids:
            raise SupportError("This specialist is already in the meeting", 409)
        if target.id in pending_ids:
            raise SupportError("This specialist already has a pending invitation for this meeting", 409)

        if len(active_ids) + len(pending_ids) >= max_specialists_per_meeting():
            raise SupportError("Meeting participant limit reached", 409)

        if target.availability_status != Availability.AVAILABLE:
            raise SupportError(f"{target.full_name} is currently {target.availability_status.value}", 409)

        reserved = _reserved_ids(s)
        if target.id in reserved:
            raise SupportError(f"{target.full_name} is already busy or has an active reservation", 409)

        esc = Escalation(
            session_id=demo.id,
            teammate_id=target.id,
            invited_by_user_id=requester.id,
            invitation_kind="SPECIALIST_INVITE",
            trigger_reason=cleaned_reason,
            prospect_question=cleaned_reason,
            status=EscalationStatus.PINGED,
            pinged_at=now,
            expires_at=now + timedelta(seconds=timeout),
        )
        demo.status = SessionStatus.ESCALATED
        try:
            with s.begin_nested():
                s.add(esc)
                s.flush()
        except IntegrityError:
            raise SupportError(f"{target.full_name} already has an active invitation or reservation", 409)

        product = s.get(Product, demo.product_id) if demo.product_id else None
        payload = _incoming_out(esc, demo, product, target, requester)
        return {
            "invitation_id": str(esc.id),
            "session_id": str(demo.id),
            "room_name": demo.room_name,
            "target_user_id": str(target.id),
            "target_name": target.full_name,
            "invited_by_user_id": str(requester.id),
            "invited_by_name": requester.full_name,
            "invitation": payload,
        }


def cancel_specialist_invitation(
    requester_id: str,
    meeting_id: str,
    invitation_id: str,
    reason: str = "Invitation cancelled by support specialist",
) -> dict:
    """Cancel a pending specialist invitation for a meeting and release the reservation."""
    init_and_seed()
    requester_uid = _uuid(requester_id)
    eid = _uuid(invitation_id)
    now = datetime.now(timezone.utc)

    with db.session_scope() as s:
        demo = _resolve_meeting(s, meeting_id, for_update=True)
        _require_joined_support(s, demo, requester_uid)
        esc = s.scalar(
            select(Escalation)
            .where(Escalation.id == eid, Escalation.session_id == demo.id)
            .with_for_update()
        )
        if esc is None:
            raise SupportError("Invitation not found for this meeting", 404)
        product = s.get(Product, demo.product_id) if demo.product_id else None
        person = s.get(User, esc.teammate_id) if esc.teammate_id else None
        inviter = s.get(User, esc.invited_by_user_id) if esc.invited_by_user_id else None

        if esc.status == EscalationStatus.CANCELLED:
            return {
                "already_cancelled": True,
                "invitation_id": str(esc.id),
                "user_id": str(esc.teammate_id) if esc.teammate_id else "",
                "room_name": demo.room_name,
                "reason": reason,
                "status": "CANCELLED",
                "invitation": _incoming_out(esc, demo, product, person, inviter),
            }
        if esc.status != EscalationStatus.PINGED:
            raise SupportError(f"Cannot cancel invitation because it is already {esc.status.value.lower()}", 409)

        esc.status = EscalationStatus.CANCELLED
        esc.responded_at = now
        _restore_active_if_unaccepted(s, demo)
        s.flush()
        return {
            "already_cancelled": False,
            "invitation_id": str(esc.id),
            "user_id": str(esc.teammate_id) if esc.teammate_id else "",
            "room_name": demo.room_name,
            "reason": reason,
            "status": "CANCELLED",
            "invitation": _incoming_out(esc, demo, product, person, inviter),
        }


def leave_meeting(user_id: str, *, meeting_id: str = "", room_name: str = "") -> dict:
    """Explicitly mark a Support Person as LEFT for one meeting without affecting other participants."""
    from . import store

    init_and_seed()
    uid = _uuid(user_id)
    with db.session_scope() as s:
        user = _support(s, user_id)
        demo = _resolve_meeting(s, meeting_id or room_name)
        allowed = (
            demo.assigned_teammate_id == uid
            or s.scalar(
                select(Escalation.id).where(Escalation.session_id == demo.id, Escalation.teammate_id == uid)
            ) is not None
        )
        if not allowed:
            raise SupportError("You are not a participant in this meeting", 403)
        rname = demo.room_name
        sid = str(demo.id)
        uname = user.full_name
    active_after = store.mark_teammate_left(rname, uname, user_id=user_id)
    return {
        "ok": True,
        "session_id": sid,
        "room_name": rname,
        "user_id": user_id,
        "status": "LEFT",
        "meeting_active": active_after,
    }
