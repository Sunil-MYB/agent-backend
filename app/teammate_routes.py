"""Read-only meeting report access for TEAMMATE accounts.

Teammates (developers) read customer conversations to understand real user queries.
They get the same reports as the admin, but read-only, and with every customer
contact detail (email addresses and phone numbers) masked, including inside the PDF.
"""
from __future__ import annotations

import asyncio
import re
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Response

from . import admin_portal, pdf_report, reports, screenshots
from .models import UserRole
from .routes import _user

router = APIRouter()

HIDDEN = "Hidden"
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_PHONE = re.compile(r"\+?\d[\d\s().-]{8,}\d")
_CONTACT_KEYS = ("email", "phone", "contact_number", "mobile")
# Keys whose values are dates, ids, sizes or paths: never treat their digits as phone numbers.
_NO_PHONE_SUFFIXES = ("_at", "_id", "id", "date", "time", "duration", "size", "url", "path", "name")


def _mask_text(text: str, key: str) -> str:
    text = _EMAIL.sub("[email hidden]", text)
    if key.lower().endswith(_NO_PHONE_SUFFIXES):
        return text

    def _phone(match: re.Match) -> str:
        digits = sum(ch.isdigit() for ch in match.group(0))
        return "[phone hidden]" if digits >= 10 else match.group(0)

    return _PHONE.sub(_phone, text)


def mask_contacts(value: Any, key: str = "") -> Any:
    """Recursively hide customer contact details in report data."""
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            lowered = str(k).lower()
            if v and any(part in lowered for part in _CONTACT_KEYS) and not isinstance(v, (dict, list)):
                out[k] = HIDDEN
            else:
                out[k] = mask_contacts(v, str(k))
        return out
    if isinstance(value, list):
        return [mask_contacts(v, key) for v in value]
    if isinstance(value, str):
        if key == "image_url":
            return value.replace("/api/admin/meetings/", "/api/team/meetings/", 1)
        return _mask_text(value, key)
    return value


def _teammate(authorization: str | None):
    return _user(authorization, UserRole.TEAMMATE.value)


def _detail_or_404(meeting_id: str) -> dict:
    detail = reports.get_report_detail(meeting_id)
    if detail is None:
        raise HTTPException(404, "Meeting report not found")
    return detail


@router.get("/api/team/report-filters")
def report_filters(authorization: str | None = Header(default=None)):
    _teammate(authorization)
    products = [{"id": p["id"], "name": p["name"]} for p in admin_portal.list_products()]
    people = [{"id": p["id"], "full_name": p["full_name"]} for p in admin_portal.list_support_persons()]
    return {"products": products, "support_persons": people}


@router.get("/api/team/reports")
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
    _teammate(authorization)
    return mask_contacts(reports.list_reports_for_admin(
        search=search,
        product_id=product,
        customer=customer,
        status=status,
        support_person_id=support_person,
        date_from=date_from,
        date_to=date_to,
        page=page,
        limit=limit,
    ))


@router.get("/api/team/meetings/{meeting_id}/report")
def get_meeting_report(meeting_id: str, authorization: str | None = Header(default=None)):
    _teammate(authorization)
    return mask_contacts(_detail_or_404(meeting_id))


@router.get("/api/team/meetings/{meeting_id}/transcript")
def get_meeting_transcript(meeting_id: str, authorization: str | None = Header(default=None)):
    _teammate(authorization)
    detail = _detail_or_404(meeting_id)
    return mask_contacts({
        "meeting_id": detail["meeting_id"],
        "room_name": detail["room_name"],
        "product_name": detail["product_name"],
        "customer_name": detail["customer_name"],
        "support_person_name": detail["support_person_name"],
        "meeting_status": detail["meeting_status"],
        "started_at": detail["started_at"],
        "ended_at": detail["ended_at"],
        "messages": detail["transcript"],
    })


@router.get("/api/team/meetings/{meeting_id}/report/pdf")
async def download_meeting_report_pdf(meeting_id: str, authorization: str | None = Header(default=None)):
    """Render a fresh PDF from the masked report, so the stored admin PDF never reaches a teammate."""
    _teammate(authorization)
    detail = _detail_or_404(meeting_id)
    if detail.get("status") != "COMPLETED" or not detail.get("report_data"):
        raise HTTPException(404, "Report PDF is not available yet")
    masked = mask_contacts(detail["report_data"])
    title = str(detail.get("room_name") or meeting_id)
    html_doc = pdf_report.build_report_html(masked, include_images=True)
    pdf_bytes = await asyncio.to_thread(pdf_report._render_sync_in_thread, html_doc, title)
    safe_room = "".join(c if c.isalnum() or c in "-_" else "-" for c in title)[:64]
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="metamate-report-{safe_room}.pdf"',
            "Cache-Control": "no-store",
        },
    )


@router.get("/api/team/meetings/{meeting_id}/screenshots/{screenshot_id}/image")
def get_meeting_screenshot_image(
    meeting_id: str,
    screenshot_id: str,
    authorization: str | None = Header(default=None),
):
    _teammate(authorization)
    try:
        loaded = screenshots.get_screenshot_bytes(meeting_id, screenshot_id)
    except ValueError:
        raise HTTPException(404, "Screenshot not found")
    except Exception:
        loaded = None
    if loaded is None:
        raise HTTPException(404, "Screenshot not found")
    data, mime = loaded
    return Response(content=data, media_type=mime, headers={"Cache-Control": "private, max-age=300"})
