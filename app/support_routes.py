"""Routes for the support-person workspace. Role is read from the database."""
from typing import Literal

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel

from .models import UserRole
from .routes import _user
from . import support_portal

router = APIRouter()


class AvailabilityBody(BaseModel):
    availability_status: Literal["AVAILABLE", "BUSY", "AWAY", "OFFLINE"]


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


@router.post("/api/support/handoff-requests/{escalation_id}/accept")
def accept(escalation_id: str, authorization: str | None = Header(default=None)):
    user = _support(authorization)
    return _call(lambda: support_portal.accept(str(user.id), escalation_id))


@router.post("/api/support/handoff-requests/{escalation_id}/decline")
def decline(escalation_id: str, authorization: str | None = Header(default=None)):
    user = _support(authorization)
    return _call(lambda: support_portal.decline(str(user.id), escalation_id))


@router.get("/api/support/meetings")
def meetings(authorization: str | None = Header(default=None)):
    user = _support(authorization)
    return _call(lambda: support_portal.meetings(str(user.id)))


@router.get("/api/support/meetings/{meeting_id}/transcript")
def transcript(meeting_id: str, authorization: str | None = Header(default=None)):
    user = _support(authorization)
    return _call(lambda: support_portal.transcript(str(user.id), meeting_id))
