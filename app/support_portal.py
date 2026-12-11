"""Support-person workspace: assigned products, availability, and product handoffs."""
from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, or_, select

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


class SupportError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def dashboard(user_id: str) -> dict:
    init_and_seed()
    with db.session_scope() as s:
        _expire(s)
        user = _support(s, user_id)
        assigned = _active_assignments(s, user.id)
        pending = s.scalar(
            select(func.count()).select_from(Escalation).where(
                Escalation.teammate_id == user.id,
                Escalation.status == EscalationStatus.PINGED,
            )
        ) or 0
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
            "profile": _profile(user),
            "total_assigned_products": len(assigned),
            "todays_meetings": today,
            "pending_requests": pending,
            "completed_sessions": completed,
        }


def profile(user_id: str) -> dict:
    init_and_seed()
    with db.session_scope() as s:
        return _profile(_support(s, user_id))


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
        return _profile(user)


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
        product = s.get(Product, demo.product_id)
        person = s.get(User, esc.teammate_id) if esc.teammate_id else None
        return _incoming_out(esc, demo, product, person)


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
        product = s.get(Product, demo.product_id)
        person = s.get(User, esc.teammate_id) if esc.teammate_id else None
        return _incoming_out(esc, demo, product, person)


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
        product = s.get(Product, demo.product_id)
        person = s.get(User, uid)
        return _incoming_out(esc, demo, product, person)


def accept_invitation(user_id: str, escalation_id: str) -> dict:
    """Atomically verify and accept a pending handoff invitation.

    Prevents two support persons from accepting the same meeting or expired/cancelled calls.
    """
    init_and_seed()
    uid = _uuid(user_id)
    eid = _uuid(escalation_id)
    now = datetime.now(timezone.utc)
    expired_hit = False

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
            expired_hit = True
        elif esc.status != EscalationStatus.PINGED:
            raise SupportError(f"This call is already {esc.status.value.lower()}", 409)
        else:
            other_accepted = s.scalar(
                select(Escalation.id).where(
                    Escalation.session_id == demo.id,
                    Escalation.status == EscalationStatus.ACCEPTED,
                    Escalation.id != esc.id,
                )
            )
            if other_accepted is not None or (
                demo.assigned_teammate_id is not None and demo.assigned_teammate_id != uid
            ):
                raise SupportError("Another support person has already joined this call", 409)

            user = s.get(User, uid)
            if user is None or user.account_status != RecordStatus.ACTIVE.value:
                raise SupportError("Account is not active", 403)

            esc.status = EscalationStatus.ACCEPTED
            esc.joined_at = now
            esc.responded_at = now
            demo.assigned_teammate_id = uid
            demo.mode = SessionMode.AI_WITH_HUMAN
            demo.status = SessionStatus.ESCALATED
            product = s.get(Product, demo.product_id)
            s.flush()
            return {
                "invitation": _incoming_out(esc, demo, product, user),
                "room_name": demo.room_name,
                "user_name": user.full_name,
                "user_role": user.role.value,
            }

    if expired_hit:
        raise SupportError("This call invitation has expired", 409)
    raise SupportError("Could not accept this call", 409)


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
        product = s.get(Product, demo.product_id) if demo else None
        user = s.get(User, uid)
        esc.status = EscalationStatus.DECLINED
        esc.responded_at = now
        s.flush()
        room = demo.room_name if demo else ""
        payload = _incoming_out(esc, demo, product, user) if demo else {"invitation_id": str(esc.id), "status": "DECLINED"}
        return payload, room


def expire_due_invitations() -> list[dict]:
    """Expire overdue PINGED invitations in PostgreSQL and return details for socket/cascade dispatch."""
    if not db.enabled():
        return []
    init_and_seed()
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(seconds=timeout_seconds())
    expired: list[dict] = []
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
            demo = s.get(DemoSession, row.session_id)
            expired.append({
                "invitation_id": str(row.id),
                "user_id": str(row.teammate_id) if row.teammate_id else "",
                "room_name": demo.room_name if demo else "",
            })
    return expired


def cancel_pending_invitations(room: str, reason: str = "Customer ended the meeting") -> list[dict]:
    """Cancel all pending invitations for a room when customer disconnects or AI cancels."""
    if not db.enabled() or not room:
        return []
    init_and_seed()
    now = datetime.now(timezone.utc)
    cancelled: list[dict] = []
    with db.session_scope() as s:
        demo = s.scalar(select(DemoSession).where(DemoSession.room_name == room))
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
    return cancelled


def accept(user_id: str, escalation_id: str) -> dict:
    accepted = accept_invitation(user_id, escalation_id)
    return accepted["invitation"]


def decline(user_id: str, escalation_id: str) -> dict:
    payload, room = decline_invitation(user_id, escalation_id)
    if room:
        invite_next(room)
    return payload


def room_meeting_status(user_id: str, room_name: str) -> dict:
    """Authoritative meeting status check for an authorized support person."""
    init_and_seed()
    uid = _uuid(user_id)
    with db.session_scope() as s:
        _support(s, user_id)
        demo = s.scalar(select(DemoSession).where(DemoSession.room_name == room_name))
        if demo is None:
            raise SupportError("Meeting not found", 404)
        allowed = demo.assigned_teammate_id == uid
        if not allowed:
            allowed = s.scalar(
                select(Escalation.id).where(Escalation.session_id == demo.id, Escalation.teammate_id == uid)
            ) is not None
        if not allowed:
            allowed = s.scalar(
                select(ProductSupportAssignment.id).where(
                    ProductSupportAssignment.product_id == demo.product_id,
                    ProductSupportAssignment.support_person_id == uid,
                    ProductSupportAssignment.status == RecordStatus.ACTIVE.value,
                )
            ) is not None
        if not allowed:
            raise SupportError("You do not have access to this meeting", 403)
        return {
            "sessionId": str(demo.id),
            "roomName": demo.room_name,
            "status": demo.status.value,
            "endedBy": demo.ended_by,
            "reason": demo.end_reason,
            "endedAt": _iso(demo.ended_at),
        }


def meetings(user_id: str) -> list[dict]:
    init_and_seed()
    with db.session_scope() as s:
        user = _support(s, user_id)
        rows = s.scalars(
            select(DemoSession)
            .where(DemoSession.assigned_teammate_id == user.id)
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
        product = s.get(Product, demo.product_id)
        messages = []
        for index, item in enumerate(demo.transcript or []):
            messages.append({
                "id": f"{demo.id}-{index}",
                "speaker_type": _speaker(item.get("speaker")),
                "speaker_name": item.get("speaker") or "System",
                "content": item.get("text") or "",
                "created_at": item.get("timestamp"),
            })
        return {
            "meeting_id": str(demo.id),
            "room_name": demo.room_name,
            "product_name": product.name if product else "",
            "customer_name": demo.prospect_name,
            "status": demo.status.value,
            "started_at": _iso(demo.started_at),
            "ended_at": _iso(demo.ended_at),
            "support_person": user.full_name,
            "total_messages": len(messages),
            "messages": messages,
        }


def handoff_owner(room: str):
    """Pick an available support person assigned to this call's product.

    Returns fallback when the product has no support assignments, none when
    people are assigned but nobody is free, or the chosen user id and profile.
    """
    if not db.enabled():
        return "fallback", None
    init_and_seed()
    with db.session_scope() as s:
        _expire(s)
        demo = s.scalar(select(DemoSession).where(DemoSession.room_name == room))
        if demo is None:
            return "fallback", None
        assignments = _active_assignments_for_product(s, demo.product_id)
        if not assignments:
            return "fallback", None
        busy = _reserved_ids(s)
        already = {
            row.teammate_id
            for row in s.scalars(select(Escalation).where(Escalation.session_id == demo.id)).all()
            if row.teammate_id and row.status != EscalationStatus.PINGED
        }
        chosen = None
        for row in assignments:
            person = s.get(User, row.support_person_id)
            if person is None or person.id in busy or person.id in already:
                continue
            if person.account_status != RecordStatus.ACTIVE.value:
                continue
            if person.availability_status != Availability.AVAILABLE:
                continue
            chosen = person
            break
        if chosen is None:
            return "none", None
        s.expunge(chosen)
        return "owner", chosen


def invite_next(room: str) -> str | None:
    """After a decline or expiry, invite the next free support person on the product."""
    kind, person = handoff_owner(room)
    if kind != "owner" or person is None:
        return None
    from .store import record_escalation
    return record_escalation(
        room,
        str(person.id),
        "Previous specialist was unavailable",
        "",
        timeout_seconds=timeout_seconds(),
    )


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


def _reserved_ids(s) -> set[uuid.UUID]:
    reserved: set[uuid.UUID] = set()
    pinged = s.scalars(select(Escalation).where(Escalation.status == EscalationStatus.PINGED)).all()
    for row in pinged:
        if row.teammate_id:
            reserved.add(row.teammate_id)
    active = s.scalars(
        select(DemoSession).where(DemoSession.status.in_([SessionStatus.ACTIVE, SessionStatus.ESCALATED]))
    ).all()
    for row in active:
        if row.assigned_teammate_id:
            reserved.add(row.assigned_teammate_id)
    return reserved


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
    for row in rows:
        row.status = EscalationStatus.EXPIRED
        row.responded_at = now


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


def _incoming_out(esc: Escalation, demo: DemoSession, product: Product | None, person: User | None) -> dict:
    secs = timeout_seconds()
    expires = esc.expires_at or (esc.pinged_at + timedelta(seconds=secs))
    return {
        "invitation_id": str(esc.id),
        "escalation_id": str(esc.id),
        "session_id": str(demo.id),
        "room_name": demo.room_name,
        "caller_identity": "MetaMate AI",
        "product_id": str(product.id) if product else "",
        "product_name": product.name if product else (os.getenv("DEMO_PRODUCT_NAME") or "MetaMate Product"),
        "customer_name": demo.prospect_name or "Customer",
        "reason": esc.trigger_reason,
        "question": esc.prospect_question or esc.trigger_reason,
        "received_at": _iso(esc.pinged_at),
        "expires_at": _iso(expires),
        "timeout_seconds": secs,
        "status": "PENDING" if esc.status == EscalationStatus.PINGED else esc.status.value,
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
    product = s.get(Product, row.product_id)
    return {
        "id": str(row.id),
        "room_name": row.room_name,
        "product_name": product.name if product else "",
        "customer_name": row.prospect_name,
        "status": row.status.value,
        "started_at": _iso(row.started_at),
        "ended_at": _iso(row.ended_at),
    }


def _profile(user: User) -> dict:
    data = public_user(user)
    data["initials"] = "".join(part[:1] for part in user.full_name.split()[:2]).upper() or "S"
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
