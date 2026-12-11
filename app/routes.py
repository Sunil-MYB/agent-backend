"""Authenticated routes for product owners and teammates."""
from typing import Literal

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field

from . import auth, store
from .models import UserRole

router = APIRouter()


class LoginBody(BaseModel):
    email: str
    password: str


class TeammateBody(BaseModel):
    email: str
    password: str = Field(min_length=8)
    full_name: str
    specialty: str = ""


class AvailabilityBody(BaseModel):
    availability_status: Literal["AVAILABLE", "BUSY", "OFFLINE"]


class ProductBody(BaseModel):
    name: str
    slug: str
    target_url: str
    demo_username: str = ""
    demo_password: str = ""
    escalation_rules: dict = {}


class DecisionBody(BaseModel):
    decision: Literal["ACCEPTED", "DECLINED"]


def _bearer(authorization: str | None) -> dict:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(401, "Login required")
    try:
        return auth.read_token(authorization.split(" ", 1)[1].strip())
    except Exception:
        raise HTTPException(401, "Login expired")


def _user(authorization: str | None, role: str | None = None):
    if not store.db.enabled():
        raise HTTPException(503, "DATABASE_URL is not set")
    claims = _bearer(authorization)
    user = store.user_by_id(claims["sub"])
    if user is None:
        raise HTTPException(401, "Account not found")
    if role and user.role.value != role:
        raise HTTPException(403, "You do not have access to that")
    return user


@router.post("/api/auth/support/login")
def support_login(body: LoginBody):
    result = login(body)
    if result["user"]["role"] != UserRole.SUPPORT_PERSON.value:
        raise HTTPException(403, "Only a support person can sign in here")
    return result


@router.post("/api/auth/admin/login")
def admin_login(body: LoginBody):
    """Same password check as /api/auth/login. Refuses every role except ADMIN."""
    result = login(body)
    if result["user"]["role"] != UserRole.ADMIN.value:
        raise HTTPException(403, "Only an administrator can sign in here")
    return result


@router.post("/api/auth/login")
def login(body: LoginBody):
    if not store.db.enabled():
        raise HTTPException(503, "DATABASE_URL is not set")
    try:
        store.init_and_seed()
    except Exception as exc:
        raise HTTPException(503, f"Database is not reachable: {exc}")
    user = store.user_by_email(body.email)
    if user is None or not auth.verify_password(body.password, user.password_hash):
        raise HTTPException(401, "Email or password is wrong")
    return {"token": auth.issue_token(str(user.id), user.role.value), "user": store.public_user(user)}


@router.get("/api/me")
def me(authorization: str | None = Header(default=None)):
    user = _user(authorization)
    if user.role == UserRole.SUPPORT_PERSON:
        from . import support_portal
        return support_portal.profile(str(user.id))
    return store.public_user(user)


@router.get("/api/products/public")
def public_products():
    try:
        return store.public_products()
    except Exception:
        return []


@router.get("/api/products/available")
@router.get("/products/available")
def available_products(
    search: str = "",
    category: str = "",
    page: int = 1,
    limit: int = 12,
):
    try:
        return store.available_products(search=search, category=category, page=page, limit=limit)
    except Exception as exc:
        raise HTTPException(500, f"Could not load available products: {exc}")


@router.get("/api/products")
def products(authorization: str | None = Header(default=None)):
    _user(authorization, UserRole.ADMIN.value)
    return store.list_products()


@router.post("/api/products")
def add_product(body: ProductBody, authorization: str | None = Header(default=None)):
    user = _user(authorization, UserRole.ADMIN.value)
    try:
        return store.create_product(
            str(user.id), body.name, body.slug, body.target_url,
            body.demo_username, body.demo_password, body.escalation_rules,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@router.get("/api/team")
def team(authorization: str | None = Header(default=None)):
    _user(authorization, UserRole.ADMIN.value)
    return store.list_team()


@router.post("/api/team")
def add_teammate(body: TeammateBody, authorization: str | None = Header(default=None)):
    _user(authorization, UserRole.ADMIN.value)
    try:
        return store.create_teammate(body.email, body.password, body.full_name, body.specialty)
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@router.patch("/api/team/me/availability")
def availability(body: AvailabilityBody, authorization: str | None = Header(default=None)):
    user = _user(authorization, UserRole.TEAMMATE.value)
    try:
        return store.set_availability(str(user.id), body.availability_status)
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@router.get("/api/escalations/mine")
def my_escalations(authorization: str | None = Header(default=None)):
    user = _user(authorization, UserRole.TEAMMATE.value)
    return store.list_escalations(str(user.id))


@router.post("/api/escalations/{escalation_id}/respond")
def respond(escalation_id: str, body: DecisionBody, authorization: str | None = Header(default=None)):
    user = _user(authorization, UserRole.TEAMMATE.value)
    try:
        return store.respond_escalation(escalation_id, str(user.id), body.decision)
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@router.get("/api/sessions")
def sessions(authorization: str | None = Header(default=None)):
    _user(authorization, UserRole.ADMIN.value)
    return store.list_sessions()


@router.get("/api/analytics")
def analytics(authorization: str | None = Header(default=None)):
    _user(authorization, UserRole.ADMIN.value)
    return store.list_analytics()
