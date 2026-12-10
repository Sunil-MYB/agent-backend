"""Support-person workspace: assigned products, availability, and product handoffs."""
from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select

from . import db
from .models import (
    Availability,
    DemoSession,
    Escalation,
    EscalationStatus,
    Product,
    ProductSupportAssignment,
    RecordStatus,
    SessionStatus,
    User,
    UserRole,
)
from .store import init_and_seed, list_escalations, public_user, respond_escalation

INVITE_SECONDS = int(os.getenv("HANDOFF_TIMEOUT_SECONDS", "60"))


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
                DemoSession.status == SessionStatus.COMPLETED,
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
    for row in rows:
        pinged = row.get("pinged_at")
        if pinged:
            moment = datetime.fromisoformat(pinged)
            row["expires_at"] = (moment + timedelta(seconds=INVITE_SECONDS)).isoformat()
    return rows


def accept(user_id: str, escalation_id: str) -> dict:
    init_and_seed()
    with db.session_scope() as s:
        _expire(s)
    try:
        result = respond_escalation(escalation_id, user_id, "ACCEPTED")
    except ValueError as exc:
        raise SupportError(str(exc), 409)
    return result


def decline(user_id: str, escalation_id: str) -> dict:
    init_and_seed()
    with db.session_scope() as s:
        _expire(s)
        esc = s.get(Escalation, _uuid(escalation_id))
        room = ""
        if esc is not None:
            demo = s.get(DemoSession, esc.session_id)
            room = demo.room_name if demo else ""
    try:
        result = respond_escalation(escalation_id, user_id, "DECLINED")
    except ValueError as exc:
        raise SupportError(str(exc), 409)
    if room:
        invite_next(room)
    return result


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
    return record_escalation(room, str(person.id), "Previous specialist was unavailable", "")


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
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=INVITE_SECONDS)
    rows = s.scalars(
        select(Escalation).where(
            Escalation.status == EscalationStatus.PINGED,
            Escalation.pinged_at < cutoff,
        )
    ).all()
    for row in rows:
        row.status = EscalationStatus.TIMEOUT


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
