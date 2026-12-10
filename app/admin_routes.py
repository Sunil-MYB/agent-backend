"""ADMIN-only routes for URL onboarding and support-person management."""
from typing import Literal

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field

from . import admin_portal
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
