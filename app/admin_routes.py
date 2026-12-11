"""ADMIN-only routes for URL onboarding and support-person management."""
from typing import Literal

from fastapi import APIRouter, Header, HTTPException, Response
from pydantic import BaseModel, Field

from . import admin_portal, reports, screenshots
from .routes import _user
from .models import UserRole

router = APIRouter()


class SupportBody(BaseModel):
    full_name: str = Field(min_length=1, max_length=255)
    email: str
    password: str = ""
    department: str
    designation: str = ""
    contact_number: str = ""
    status: Literal["ACTIVE", "INACTIVE"] = "ACTIVE"


class SupportUpdate(BaseModel):
    full_name: str | None = None
    email: str | None = None
    password: str | None = None
    department: str | None = None
    designation: str | None = None
    contact_number: str | None = None


class StatusBody(BaseModel):
    status: Literal["ACTIVE", "INACTIVE"]


class ProductBody(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    url: str
    description: str = ""
    status: Literal["ACTIVE", "INACTIVE"] = "ACTIVE"
    support_person_ids: list[str] = []
    demo_username: str = ""
    demo_password: str = ""
    login_type: Literal["NONE", "EMAIL_PASSWORD", "USERNAME_PASSWORD", "SSO"] = "NONE"
    login_email: str = ""
    thumbnail_url: str = ""
    category: str = ""


class ProductUpdate(BaseModel):
    name: str | None = None
    url: str | None = None
    description: str | None = None
    status: Literal["ACTIVE", "INACTIVE"] | None = None
    demo_username: str | None = None
    demo_password: str | None = None
    login_type: Literal["NONE", "EMAIL_PASSWORD", "USERNAME_PASSWORD", "SSO"] | None = None
    login_email: str | None = None
    thumbnail_url: str | None = None
    category: str | None = None


class AssignBody(BaseModel):
    support_person_ids: list[str] = Field(min_length=1)


def _admin(authorization: str | None):
    return _user(authorization, UserRole.ADMIN.value)


def _call(fn):
    try:
        return fn()
    except admin_portal.PortalError as exc:
        raise HTTPException(exc.status, str(exc))


@router.get("/api/admin/dashboard")
def dashboard(authorization: str | None = Header(default=None)):
    _admin(authorization)
    return _call(admin_portal.dashboard)


@router.get("/api/admin/support-persons")
def support_persons(
    search: str = "",
    status: str | None = None,
    authorization: str | None = Header(default=None),
):
    _admin(authorization)
    return _call(lambda: admin_portal.list_support_persons(search, status))


@router.post("/api/admin/support-persons")
def add_support(body: SupportBody, authorization: str | None = Header(default=None)):
    user = _admin(authorization)
    return _call(lambda: admin_portal.create_support_person(
        str(user.id), body.full_name, body.email, body.password, body.department,
        body.designation, body.contact_number, body.status,
    ))


@router.get("/api/admin/support-persons/{person_id}")
def support_person(person_id: str, authorization: str | None = Header(default=None)):
    _admin(authorization)
    return _call(lambda: admin_portal.get_support_person(person_id))


@router.patch("/api/admin/support-persons/{person_id}")
def edit_support(person_id: str, body: SupportUpdate, authorization: str | None = Header(default=None)):
    user = _admin(authorization)
    return _call(lambda: admin_portal.update_support_person(str(user.id), person_id, body.model_dump(exclude_unset=True)))


@router.patch("/api/admin/support-persons/{person_id}/status")
def support_status(person_id: str, body: StatusBody, authorization: str | None = Header(default=None)):
    user = _admin(authorization)
    return _call(lambda: admin_portal.set_support_status(str(user.id), person_id, body.status))


@router.get("/api/admin/products")
def products(authorization: str | None = Header(default=None)):
    _admin(authorization)
    return _call(admin_portal.list_products)


@router.post("/api/admin/products")
def add_product(body: ProductBody, authorization: str | None = Header(default=None)):
    user = _admin(authorization)
    return _call(lambda: admin_portal.create_product(
        str(user.id), body.name, body.url, body.description, body.status,
        body.support_person_ids,
        login_type=body.login_type,
        login_email=body.login_email or body.demo_username,
        demo_password=body.demo_password,
        thumbnail_url=body.thumbnail_url,
        category=body.category,
    ))


@router.get("/api/admin/products/{product_id}")
def product(product_id: str, authorization: str | None = Header(default=None)):
    _admin(authorization)
    return _call(lambda: admin_portal.get_product(product_id))


@router.patch("/api/admin/products/{product_id}")
def edit_product(product_id: str, body: ProductUpdate, authorization: str | None = Header(default=None)):
    user = _admin(authorization)
    return _call(lambda: admin_portal.update_product(str(user.id), product_id, body.model_dump(exclude_unset=True)))


@router.patch("/api/admin/products/{product_id}/status")
def product_status(product_id: str, body: StatusBody, authorization: str | None = Header(default=None)):
    user = _admin(authorization)
    return _call(lambda: admin_portal.set_product_status(str(user.id), product_id, body.status))


@router.get("/api/admin/products/{product_id}/support-persons")
def product_support(product_id: str, authorization: str | None = Header(default=None)):
    _admin(authorization)
    return _call(lambda: admin_portal.list_assignments(product_id))


@router.post("/api/admin/products/{product_id}/support-persons")
def assign_support(product_id: str, body: AssignBody, authorization: str | None = Header(default=None)):
    user = _admin(authorization)
    return _call(lambda: admin_portal.add_assignments(str(user.id), product_id, body.support_person_ids))


@router.delete("/api/admin/products/{product_id}/support-persons/{person_id}")
def unassign_support(product_id: str, person_id: str, authorization: str | None = Header(default=None)):
    user = _admin(authorization)
    return _call(lambda: admin_portal.remove_assignment(str(user.id), product_id, person_id))


@router.get("/api/admin/reports")
def list_reports(
    search: str = "",
    product: str = "",
    customer: str = "",
    status: str = "",
    support_person: str = "",
    date_from: str = "",
    date_to: str = "",
    page: int = 1,
    limit: int = 20,
    authorization: str | None = Header(default=None),
):
    _admin(authorization)
    return reports.list_reports_for_admin(
        search=search,
        product_id=product,
        customer=customer,
        status=status,
        support_person_id=support_person,
        date_from=date_from,
        date_to=date_to,
        page=page,
        limit=limit,
    )


@router.get("/api/admin/meetings/{meeting_id}/report")
def get_meeting_report(meeting_id: str, authorization: str | None = Header(default=None)):
    _admin(authorization)
    detail = reports.get_report_detail(meeting_id)
    if detail is None:
        raise HTTPException(404, "Meeting report not found")
    return detail


@router.get("/api/admin/meetings/{meeting_id}/report/pdf")
def download_meeting_report_pdf(meeting_id: str, authorization: str | None = Header(default=None)):
    _admin(authorization)
    loaded = reports.get_report_pdf_bytes(meeting_id)
    if loaded is None:
        raise HTTPException(404, "Generated PDF is not available yet")
    pdf_bytes, filename = loaded
    safe_name = "".join(c if c.isalnum() or c in "-_." else "-" for c in filename) or "metamate-report.pdf"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{safe_name}"',
            "Cache-Control": "no-store",
        },
    )


@router.post("/api/admin/meetings/{meeting_id}/report/retry")
async def retry_meeting_report(meeting_id: str, authorization: str | None = Header(default=None)):
    _admin(authorization)
    detail = reports.get_report_detail(meeting_id)
    if detail is None:
        raise HTTPException(404, "Meeting not found")
    if detail["meeting_status"] not in {"ENDED", "COMPLETED", "FAILED"}:
        raise HTTPException(409, "Cannot generate a report while the meeting is still active")
    if detail["status"] == "GENERATING":
        raise HTTPException(409, "Report generation is already in progress")
    if detail["status"] == "COMPLETED":
        if detail["pdf_status"] != "COMPLETED":
            return await reports.regenerate_pdf_only(meeting_id)
        raise HTTPException(409, "Report is already completed")
    return await reports.generate_report_for_meeting(meeting_id, force_retry=True)


@router.post("/api/admin/meetings/{meeting_id}/report/pdf/retry")
async def retry_meeting_pdf(meeting_id: str, authorization: str | None = Header(default=None)):
    _admin(authorization)
    detail = reports.get_report_detail(meeting_id)
    if detail is None:
        raise HTTPException(404, "Meeting not found")
    if detail["status"] != "COMPLETED" or not detail.get("report_data"):
        raise HTTPException(409, "Structured report must be completed before generating PDF")
    return await reports.regenerate_pdf_only(meeting_id)


@router.get("/api/admin/meetings/{meeting_id}/transcript")
def get_meeting_transcript(meeting_id: str, authorization: str | None = Header(default=None)):
    _admin(authorization)
    detail = reports.get_report_detail(meeting_id)
    if detail is None:
        raise HTTPException(404, "Meeting not found")
    return {
        "meeting_id": detail["meeting_id"],
        "room_name": detail["room_name"],
        "product_name": detail["product_name"],
        "customer_name": detail["customer_name"],
        "support_person_name": detail["support_person_name"],
        "meeting_status": detail["meeting_status"],
        "started_at": detail["started_at"],
        "ended_at": detail["ended_at"],
        "messages": detail["transcript"],
    }


@router.get("/api/admin/meetings/{meeting_id}/screenshots/{screenshot_id}/image")
def get_meeting_screenshot_image(
    meeting_id: str,
    screenshot_id: str,
    authorization: str | None = Header(default=None),
):
    _admin(authorization)
    try:
        loaded = screenshots.get_screenshot_bytes(meeting_id, screenshot_id)
    except ValueError:
        raise HTTPException(404, "Screenshot not found")
    except Exception:
        loaded = None
    if loaded is None:
        raise HTTPException(404, "Screenshot not found")
    data, mime = loaded
    return Response(
        content=data,
        media_type=mime,
        headers={"Cache-Control": "private, max-age=300"},
    )
