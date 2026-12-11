"""FastAPI routes for public passwordless demo scheduling and Admin scheduling management."""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel

from . import scheduling
from .models import UserRole
from .routes import _user

log = logging.getLogger("metamate.scheduling_routes")
router = APIRouter()


def _admin(authorization: str | None = Header(None)) -> dict:
    return _user(authorization, UserRole.ADMIN.value)


def _client_key(request: Request, scope: str) -> str:
    forwarded = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    host = forwarded or (request.client.host if request.client else "unknown")
    return f"{scope}:{host}"


def _raise(exc: scheduling.SchedulingError) -> None:
    raise HTTPException(status_code=exc.status, detail=str(exc))


# ---------------- Pydantic Request Bodies ----------------

class CreateBookingBody(BaseModel):
    customer_name: str
    customer_email: str
    customer_timezone: str = "UTC"
    scheduled_start_at: str
    product_id: str | None = None
    custom_product_url: str | None = None
    company_name: str | None = None
    phone_number: str | None = None
    requirements: str | None = None
    idempotency_key: str | None = None


class RescheduleBookingBody(BaseModel):
    new_start_at: str
    new_timezone: str | None = None


class CancelBookingBody(BaseModel):
    reason: str = ""


class SchedulingConfigBody(BaseModel):
    working_days: list[int] | None = None
    work_start_time: str | None = None
    work_end_time: str | None = None
    timezone: str | None = None
    demo_duration_minutes: int | None = None
    buffer_minutes: int | None = None
    min_advance_minutes: int | None = None
    max_advance_days: int | None = None
    max_concurrent_demos: int | None = None
    early_join_minutes: int | None = None
    late_join_grace_minutes: int | None = None
    holidays: list[str] | None = None
    reminder_24h_enabled: bool | None = None
    reminder_10m_enabled: bool | None = None


class CreateBlockBody(BaseModel):
    title: str
    block_date: str | None = None
    start_at: str | None = None
    end_at: str | None = None
    is_all_day: bool = False


class UpdateStatusBody(BaseModel):
    status: str


# ---------------- Public Scheduling Endpoints (Passwordless) ----------------

@router.get("/api/scheduling/service-status")
def api_scheduling_service_status():
    return scheduling.service_availability()


@router.get("/api/scheduling/dates")
def api_scheduling_dates(request: Request, timezone: str = "UTC"):
    try:
        scheduling.check_rate_limit(_client_key(request, "sched_read"))
        return scheduling.available_dates(timezone)
    except scheduling.SchedulingError as exc:
        _raise(exc)


@router.get("/api/scheduling/slots")
def api_scheduling_slots(request: Request, date: str, timezone: str = "UTC"):
    try:
        scheduling.check_rate_limit(_client_key(request, "sched_read"))
        return scheduling.available_slots(date, timezone)
    except scheduling.SchedulingError as exc:
        _raise(exc)


@router.post("/api/scheduling/bookings")
def api_create_booking(request: Request, body: CreateBookingBody):
    try:
        scheduling.check_rate_limit(_client_key(request, "sched_write"), limit=20)
        return scheduling.create_booking(
            customer_name=body.customer_name,
            customer_email=body.customer_email,
            customer_timezone=body.customer_timezone,
            scheduled_start_at=body.scheduled_start_at,
            product_id=body.product_id,
            custom_product_url=body.custom_product_url,
            company_name=body.company_name,
            phone_number=body.phone_number,
            requirements=body.requirements,
            idempotency_key=body.idempotency_key,
        )
    except scheduling.SchedulingError as exc:
        _raise(exc)


@router.get("/api/scheduling/access/{token}")
def api_validate_access_token(request: Request, token: str):
    try:
        scheduling.check_rate_limit(_client_key(request, "sched_token"), limit=40)
        return scheduling.validate_access_token(token)
    except scheduling.SchedulingError as exc:
        _raise(exc)


@router.post("/api/scheduling/access/{token}/activate")
def api_activate_scheduled_demo(request: Request, token: str):
    try:
        scheduling.check_rate_limit(_client_key(request, "sched_activate"), limit=30)
        return scheduling.activate_scheduled_demo(token)
    except scheduling.SchedulingError as exc:
        _raise(exc)


@router.post("/api/scheduling/access/{token}/reschedule")
def api_reschedule_by_token(request: Request, token: str, body: RescheduleBookingBody):
    try:
        scheduling.check_rate_limit(_client_key(request, "sched_write"), limit=20)
        return scheduling.reschedule_by_token(
            token,
            new_start_at=body.new_start_at,
            new_timezone=body.new_timezone,
        )
    except scheduling.SchedulingError as exc:
        _raise(exc)


@router.post("/api/scheduling/access/{token}/cancel")
def api_cancel_by_token(request: Request, token: str, body: CancelBookingBody | None = None):
    try:
        scheduling.check_rate_limit(_client_key(request, "sched_write"), limit=20)
        return scheduling.cancel_by_token(token, reason=body.reason if body else "")
    except scheduling.SchedulingError as exc:
        _raise(exc)


# ---------------- Admin Scheduling Endpoints ----------------

@router.get("/api/admin/scheduling/config")
def api_admin_get_config(_user_ctx: dict = Depends(_admin)):
    return scheduling.get_config()


@router.patch("/api/admin/scheduling/config")
def api_admin_update_config(body: SchedulingConfigBody, user_ctx=Depends(_admin)):
    try:
        fields = body.model_dump(exclude_unset=True)
        return scheduling.update_config(str(user_ctx.id), fields)
    except scheduling.SchedulingError as exc:
        _raise(exc)


@router.get("/api/admin/scheduling/blocks")
def api_admin_list_blocks(_user_ctx=Depends(_admin)):
    return {"blocks": scheduling.list_blocks()}


@router.post("/api/admin/scheduling/blocks")
def api_admin_create_block(body: CreateBlockBody, user_ctx=Depends(_admin)):
    try:
        block = scheduling.create_block(
            str(user_ctx.id),
            title=body.title,
            block_date=body.block_date,
            start_at=body.start_at,
            end_at=body.end_at,
            is_all_day=body.is_all_day,
        )
        return {"block": block}
    except scheduling.SchedulingError as exc:
        _raise(exc)


@router.delete("/api/admin/scheduling/blocks/{block_id}")
def api_admin_delete_block(block_id: str, _user_ctx=Depends(_admin)):
    try:
        scheduling.delete_block(block_id)
        return {"deleted": True}
    except scheduling.SchedulingError as exc:
        _raise(exc)


@router.get("/api/admin/scheduling/bookings")
def api_admin_list_bookings(
    search: str = "",
    status: str = "",
    date: str = "",
    _user_ctx=Depends(_admin),
):
    return scheduling.admin_list_bookings(search=search, status=status, date_filter=date)


@router.get("/api/admin/scheduling/bookings/{booking_id}")
def api_admin_get_booking(booking_id: str, _user_ctx=Depends(_admin)):
    try:
        return {"booking": scheduling.admin_get_booking(booking_id)}
    except scheduling.SchedulingError as exc:
        _raise(exc)


@router.patch("/api/admin/scheduling/bookings/{booking_id}/status")
def api_admin_update_status(booking_id: str, body: UpdateStatusBody, user_ctx=Depends(_admin)):
    try:
        return {"booking": scheduling.admin_update_status(str(user_ctx.id), booking_id, body.status)}
    except scheduling.SchedulingError as exc:
        _raise(exc)


@router.post("/api/admin/scheduling/bookings/{booking_id}/cancel")
def api_admin_cancel_booking(
    booking_id: str,
    body: CancelBookingBody | None = None,
    user_ctx=Depends(_admin),
):
    try:
        return {
            "booking": scheduling.admin_cancel_booking(
                str(user_ctx.id),
                booking_id,
                reason=body.reason if body else "",
            )
        }
    except scheduling.SchedulingError as exc:
        _raise(exc)


@router.post("/api/admin/scheduling/bookings/{booking_id}/reschedule")
def api_admin_reschedule_booking(
    booking_id: str,
    body: RescheduleBookingBody,
    user_ctx=Depends(_admin),
):
    try:
        return {
            "booking": scheduling.admin_reschedule_booking(
                str(user_ctx.id),
                booking_id,
                new_start_at=body.new_start_at,
                new_timezone=body.new_timezone,
            )
        }
    except scheduling.SchedulingError as exc:
        _raise(exc)


@router.post("/api/admin/scheduling/bookings/{booking_id}/retry-email")
def api_admin_retry_email(booking_id: str, user_ctx=Depends(_admin)):
    try:
        return {"booking": scheduling.admin_retry_email(str(user_ctx.id), booking_id)}
    except scheduling.SchedulingError as exc:
        _raise(exc)
