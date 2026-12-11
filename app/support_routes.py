"""Routes for the support-person workspace. Role is read from the database."""
from typing import Literal

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel

from . import calls, push, support_portal
from .models import UserRole
from .routes import _user

router = APIRouter()


class AvailabilityBody(BaseModel):
    availability_status: Literal["AVAILABLE", "BUSY", "AWAY", "OFFLINE"]


class PushKeys(BaseModel):
    p256dh: str
    auth: str


class PushSubscribeBody(BaseModel):
    endpoint: str
    keys: PushKeys
    user_agent: str = ""


class PushUnsubscribeBody(BaseModel):
    endpoint: str


class InviteSpecialistBody(BaseModel):
    support_person_id: str
    reason: str = ""


class CancelInvitationBody(BaseModel):
    reason: str = "Invitation cancelled by support specialist"


def _support(authorization: str | None):
    return _user(authorization, UserRole.SUPPORT_PERSON.value)


def _call(fn):
    try:
        return fn()
    except support_portal.SupportError as exc:
        raise HTTPException(exc.status, str(exc))


@router.get("/api/support/dashboard")
def dashboard(authorization: str | None = Header(default=None)):
    user = _support(authorization)
    return _call(lambda: support_portal.dashboard(str(user.id)))


@router.get("/api/support/profile")
def profile(authorization: str | None = Header(default=None)):
    user = _support(authorization)
    return _call(lambda: support_portal.profile(str(user.id)))


@router.patch("/api/support/availability")
def availability(body: AvailabilityBody, authorization: str | None = Header(default=None)):
    user = _support(authorization)
    return _call(lambda: support_portal.set_availability(str(user.id), body.availability_status))


@router.get("/api/support/products")
def products(authorization: str | None = Header(default=None)):
    user = _support(authorization)
    return _call(lambda: support_portal.products(str(user.id)))


@router.get("/api/support/handoff-requests")
def handoffs(authorization: str | None = Header(default=None)):
    user = _support(authorization)
    return _call(lambda: support_portal.requests(str(user.id)))


@router.get("/api/support/handoff-requests/active")
def active_handoff(authorization: str | None = Header(default=None)):
    user = _support(authorization)
    return {"active_call": support_portal.active_incoming_call_for_user(str(user.id))}


@router.get("/api/support/handoff-requests/{escalation_id}")
def handoff_detail(escalation_id: str, authorization: str | None = Header(default=None)):
    user = _support(authorization)
    return _call(lambda: support_portal.get_invitation_for_user(str(user.id), escalation_id))


@router.post("/api/support/handoff-requests/{escalation_id}/accept")
async def accept(escalation_id: str, authorization: str | None = Header(default=None)):
    user = _support(authorization)
    try:
        return await calls.accept_call(str(user.id), escalation_id)
    except support_portal.SupportError as exc:
        raise HTTPException(exc.status, str(exc))


@router.post("/api/support/handoff-requests/{escalation_id}/decline")
async def decline(escalation_id: str, authorization: str | None = Header(default=None)):
    user = _support(authorization)
    try:
        return await calls.decline_call(str(user.id), escalation_id)
    except support_portal.SupportError as exc:
        raise HTTPException(exc.status, str(exc))


@router.get("/api/support/push/vapid-key")
def vapid_key(authorization: str | None = Header(default=None)):
    _support(authorization)
    return {"public_key": push.public_vapid_key()}


@router.post("/api/support/push/subscribe")
def subscribe_push(body: PushSubscribeBody, authorization: str | None = Header(default=None)):
    user = _support(authorization)
    try:
        return push.save_subscription(
            str(user.id),
            body.endpoint,
            body.keys.p256dh,
            body.keys.auth,
            body.user_agent,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@router.delete("/api/support/push/subscribe")
def unsubscribe_push(body: PushUnsubscribeBody, authorization: str | None = Header(default=None)):
    user = _support(authorization)
    push.remove_subscription(str(user.id), body.endpoint)
    return {"ok": True}


@router.get("/api/support/meetings")
def meetings(authorization: str | None = Header(default=None)):
    user = _support(authorization)
    return _call(lambda: support_portal.meetings(str(user.id)))


@router.get("/api/support/meetings/room/{room_name}/status")
def room_meeting_status(room_name: str, authorization: str | None = Header(default=None)):
    user = _support(authorization)
    return _call(lambda: support_portal.room_meeting_status(str(user.id), room_name))


@router.get("/api/support/meetings/{meeting_id}/transcript")
def transcript(meeting_id: str, authorization: str | None = Header(default=None)):
    user = _support(authorization)
    return _call(lambda: support_portal.transcript(str(user.id), meeting_id))


@router.get("/api/support/meetings/{meeting_id}/eligible-specialists")
def eligible_specialists(
    meeting_id: str,
    search: str = "",
    department: str = "",
    expertise: str = "",
    authorization: str | None = Header(default=None),
):
    user = _support(authorization)
    return _call(
        lambda: support_portal.eligible_specialists(
            str(user.id),
            meeting_id,
            search=search,
            department=department,
            expertise=expertise,
        )
    )


@router.get("/api/support/meetings/{meeting_id}/specialists")
def meeting_specialists(meeting_id: str, authorization: str | None = Header(default=None)):
    user = _support(authorization)
    return _call(lambda: support_portal.list_meeting_specialists(str(user.id), meeting_id))


@router.post("/api/support/meetings/{meeting_id}/invite-specialist")
async def invite_specialist(
    meeting_id: str,
    body: InviteSpecialistBody,
    authorization: str | None = Header(default=None),
):
    user = _support(authorization)
    try:
        return await calls.invite_specialist_call(
            str(user.id),
            meeting_id,
            body.support_person_id,
            body.reason,
        )
    except support_portal.SupportError as exc:
        raise HTTPException(exc.status, str(exc))


@router.post("/api/support/meetings/{meeting_id}/invitations/{invitation_id}/cancel")
async def cancel_specialist_invitation(
    meeting_id: str,
    invitation_id: str,
    body: CancelInvitationBody | None = None,
    authorization: str | None = Header(default=None),
):
    user = _support(authorization)
    reason = body.reason if body and body.reason else "Invitation cancelled by support specialist"
    try:
        return await calls.cancel_specialist_call(
            str(user.id),
            meeting_id,
            invitation_id,
            reason,
        )
    except support_portal.SupportError as exc:
        raise HTTPException(exc.status, str(exc))


@router.post("/api/support/meetings/{meeting_id}/leave")
async def leave_meeting(meeting_id: str, authorization: str | None = Header(default=None)):
    user = _support(authorization)
    try:
        return await calls.leave_meeting_call(str(user.id), meeting_id=meeting_id)
    except support_portal.SupportError as exc:
        raise HTTPException(exc.status, str(exc))


@router.post("/api/support/meetings/room/{room_name}/leave")
async def leave_meeting_by_room(room_name: str, authorization: str | None = Header(default=None)):
    user = _support(authorization)
    try:
        return await calls.leave_meeting_call(str(user.id), room_name=room_name)
    except support_portal.SupportError as exc:
        raise HTTPException(exc.status, str(exc))
