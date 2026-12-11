"""Admin onboarding for product URLs and the support people assigned to them."""
from __future__ import annotations

import re
import uuid
from datetime import datetime, timezone
from urllib.parse import urlparse

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from . import db
from .auth import hash_password
from .models import AdminAuditLog, Product, ProductSupportAssignment, RecordStatus, User, UserRole
from .store import _slug, init_and_seed, normalize_product_url

DEPARTMENTS = ("Sales", "Account Manager", "Business Analyst", "Pre-sales", "Product", "Technical Support")
LOGIN_TYPES = ("NONE", "EMAIL_PASSWORD", "USERNAME_PASSWORD", "SSO")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
PHONE_RE = re.compile(r"^[0-9+\-().\s]{7,40}$")


class PortalError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def dashboard() -> dict:
    init_and_seed()
    with db.session_scope() as s:
        total_urls = s.scalar(select(func.count()).select_from(Product)) or 0
        active_urls = s.scalar(
            select(func.count()).select_from(Product).where(Product.status == RecordStatus.ACTIVE.value)
        ) or 0
        active_support = s.scalar(
            select(func.count()).select_from(User).where(
                User.role == UserRole.SUPPORT_PERSON,
                User.account_status == RecordStatus.ACTIVE.value,
            )
        ) or 0
        active_assignments = s.scalar(
            select(func.count()).select_from(ProductSupportAssignment).where(
                ProductSupportAssignment.status == RecordStatus.ACTIVE.value
            )
        ) or 0
        audit_rows = s.scalars(
            select(AdminAuditLog).order_by(AdminAuditLog.created_at.desc()).limit(8)
        ).all()
        return {
            "total_urls": total_urls,
            "active_urls": active_urls,
            "active_support_persons": active_support,
            "active_assignments": active_assignments,
            "recent_audit": [_audit_out(s, row) for row in audit_rows],
        }


def list_support_persons(search: str = "", status: str | None = None) -> list[dict]:
    init_and_seed()
    with db.session_scope() as s:
        query = select(User).where(User.role == UserRole.SUPPORT_PERSON)
        if status:
            query = query.where(User.account_status == _status(status))
        if search.strip():
            term = search.strip().lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            like = f"%{term}%"
            query = query.where(
                func.lower(User.full_name).like(like, escape="\\") | func.lower(User.email).like(like, escape="\\")
            )
        rows = s.scalars(query.order_by(User.full_name)).all()
        return [_support_out(row) for row in rows]


def get_support_person(person_id: str) -> dict:
    init_and_seed()
    with db.session_scope() as s:
        user = _support_or_404(s, person_id)
        return _support_out(user)


def create_support_person(
    actor_id: str,
    full_name: str,
    email: str,
    password: str,
    department: str,
    designation: str = "",
    contact_number: str = "",
    status: str = RecordStatus.ACTIVE.value,
) -> dict:
    init_and_seed()
    email = _email(email)
    department = _department(department)
    phone = _phone(contact_number)
    if len(password) < 8:
        raise PortalError("Password must be at least 8 characters")
    with db.session_scope() as s:
        if s.scalar(select(User).where(User.email == email)):
            raise PortalError("An account with that email already exists", 409)
        user = User(
            email=email,
            password_hash=hash_password(password),
            full_name=full_name.strip(),
            role=UserRole.SUPPORT_PERSON,
            department=department,
            designation=designation.strip() or None,
            contact_number=phone,
            account_status=_status(status),
        )
        if not user.full_name:
            raise PortalError("Full name is required")
        s.add(user)
        s.flush()
        _audit(s, actor_id, "support_person_onboarded", "user", user.id, {"email": user.email})
        return _support_out(user)


def update_support_person(actor_id: str, person_id: str, fields: dict) -> dict:
    init_and_seed()
    with db.session_scope() as s:
        user = _support_or_404(s, person_id)
        if "full_name" in fields:
            name = (fields["full_name"] or "").strip()
            if not name:
                raise PortalError("Full name is required")
            user.full_name = name
        if "email" in fields and fields["email"] is not None:
            email = _email(fields["email"])
            taken = s.scalar(select(User).where(User.email == email, User.id != user.id))
            if taken:
                raise PortalError("An account with that email already exists", 409)
            user.email = email
        if "department" in fields and fields["department"] is not None:
            user.department = _department(fields["department"])
        if "designation" in fields:
            user.designation = (fields["designation"] or "").strip() or None
        if "contact_number" in fields:
            user.contact_number = _phone(fields["contact_number"] or "")
        if fields.get("password"):
            if len(fields["password"]) < 8:
                raise PortalError("Password must be at least 8 characters")
            user.password_hash = hash_password(fields["password"])
        _audit(s, actor_id, "support_person_updated", "user", user.id, {"email": user.email})
        s.flush()
        return _support_out(user)


def set_support_status(actor_id: str, person_id: str, status: str) -> dict:
    init_and_seed()
    new_status = _status(status)
    with db.session_scope() as s:
        user = _support_or_404(s, person_id)
        user.account_status = new_status
        action = "support_person_activated" if new_status == RecordStatus.ACTIVE.value else "support_person_deactivated"
        _audit(s, actor_id, action, "user", user.id, {"email": user.email, "status": new_status})
        s.flush()
        return _support_out(user)


def list_products() -> list[dict]:
    init_and_seed()
    with db.session_scope() as s:
        rows = s.scalars(select(Product).order_by(Product.created_at.desc())).all()
        return [_product_detail(s, row) for row in rows]


def get_product(product_id: str) -> dict:
    init_and_seed()
    with db.session_scope() as s:
        product = _product_or_404(s, product_id)
        return _product_detail(s, product)


def create_product(
    actor_id: str,
    name: str,
    url: str,
    description: str = "",
    status: str = RecordStatus.ACTIVE.value,
    support_person_ids: list[str] | None = None,
    demo_username: str = "",
    demo_password: str = "",
    login_type: str = "NONE",
    login_email: str = "",
    thumbnail_url: str = "",
    category: str = "",
) -> dict:
    init_and_seed()
    cleaned_url = _url(url)
    cleaned_thumb = _optional_url(thumbnail_url)
    cleaned_category = (category or "").strip()[:120] or None
    product_status = _status(status)
    name = name.strip()
    if not name:
        raise PortalError("Product name is required")
    ids = _unique_ids(support_person_ids or [])
    with db.session_scope() as s:
        _ensure_url_free(s, cleaned_url)
        slug = _free_slug(s, _slug(name))
        creds = _login_credentials(login_type, login_email or demo_username, demo_password)
        product = Product(
            owner_id=uuid.UUID(actor_id),
            name=name,
            slug=slug,
            target_url=cleaned_url,
            description=description.strip() or None,
            thumbnail_url=cleaned_thumb,
            category=cleaned_category,
            status=product_status,
            demo_credentials=creds,
            product_map={},
            escalation_rules={},
        )
        s.add(product)
        try:
            s.flush()
        except IntegrityError:
            raise PortalError("That product URL is already onboarded", 409)
        _assign_many(s, product, actor_id, ids)
        _audit(s, actor_id, "product_onboarded", "product", product.id, {
            "name": product.name,
            "url": product.target_url,
            "support_person_ids": [str(item) for item in ids],
        })
        return _product_detail(s, product)


def update_product(actor_id: str, product_id: str, fields: dict) -> dict:
    init_and_seed()
    with db.session_scope() as s:
        product = _product_or_404(s, product_id)
        previous_status = product.status
        if "name" in fields and fields["name"] is not None:
            name = fields["name"].strip()
            if not name:
                raise PortalError("Product name is required")
            product.name = name
        if "url" in fields and fields["url"] is not None:
            cleaned = _url(fields["url"])
            _ensure_url_free(s, cleaned, product.id)
            product.target_url = cleaned
        if "description" in fields:
            product.description = (fields["description"] or "").strip() or None
        if "thumbnail_url" in fields:
            product.thumbnail_url = _optional_url(fields["thumbnail_url"] or "")
        if "category" in fields:
            product.category = (fields["category"] or "").strip()[:120] or None
        if "status" in fields and fields["status"] is not None:
            product.status = _status(fields["status"])
        if any(key in fields for key in ("login_type", "login_email", "demo_password", "demo_username")):
            current = dict(product.demo_credentials or {})
            kind = fields.get("login_type") or current.get("login_type") or (
                "USERNAME_PASSWORD" if current.get("password") else "NONE"
            )
            identifier = fields.get("login_email")
            if identifier is None:
                identifier = fields.get("demo_username")
            if identifier is None:
                identifier = current.get("email") or current.get("username") or ""
            password = fields.get("demo_password") or current.get("password") or ""
            product.demo_credentials = _login_credentials(kind, identifier, password)
        try:
            s.flush()
        except IntegrityError:
            raise PortalError("That product URL is already onboarded", 409)
        _audit(s, actor_id, "product_updated", "product", product.id, {"name": product.name, "url": product.target_url})
        if product.status != previous_status:
            action = "product_activated" if product.status == RecordStatus.ACTIVE.value else "product_deactivated"
            _audit(s, actor_id, action, "product", product.id, {"name": product.name, "status": product.status})
        return _product_detail(s, product)


def set_product_status(actor_id: str, product_id: str, status: str) -> dict:
    init_and_seed()
    new_status = _status(status)
    with db.session_scope() as s:
        product = _product_or_404(s, product_id)
        product.status = new_status
        action = "product_activated" if new_status == RecordStatus.ACTIVE.value else "product_deactivated"
        _audit(s, actor_id, action, "product", product.id, {"name": product.name, "status": new_status})
        s.flush()
        return _product_detail(s, product)


def list_assignments(product_id: str) -> list[dict]:
    detail = get_product(product_id)
    return detail["support_persons"]


def add_assignments(actor_id: str, product_id: str, support_person_ids: list[str]) -> dict:
    init_and_seed()
    ids = _unique_ids(support_person_ids)
    if not ids:
        raise PortalError("Select at least one support person")
    with db.session_scope() as s:
        product = _product_or_404(s, product_id)
        _assign_many(s, product, actor_id, ids)
        return _product_detail(s, product)


def remove_assignment(actor_id: str, product_id: str, person_id: str) -> dict:
    """Mark the link inactive. The support person account and their other URLs stay."""
    init_and_seed()
    with db.session_scope() as s:
        product = _product_or_404(s, product_id)
        person = _support_or_404(s, person_id)
        row = s.scalar(
            select(ProductSupportAssignment).where(
                ProductSupportAssignment.product_id == product.id,
                ProductSupportAssignment.support_person_id == person.id,
            )
        )
        if row is None or row.status != RecordStatus.ACTIVE.value:
            raise PortalError("That support person is not assigned to this URL", 404)
        row.status = RecordStatus.INACTIVE.value
        row.removed_at = datetime.now(timezone.utc)
        _audit(s, actor_id, "support_person_removed", "product", product.id, {
            "support_person_id": str(person.id),
            "email": person.email,
        })
        s.flush()
        return _product_detail(s, product)


def _assign_many(s, product: Product, actor_id: str, ids: list[uuid.UUID]) -> None:
    for person_id in ids:
        person = s.get(User, person_id)
        if person is None or person.role != UserRole.SUPPORT_PERSON:
            raise PortalError("Support person not found", 404)
        if person.account_status != RecordStatus.ACTIVE.value:
            raise PortalError(f"{person.full_name} is inactive and cannot be assigned")
        existing = s.scalar(
            select(ProductSupportAssignment).where(
                ProductSupportAssignment.product_id == product.id,
                ProductSupportAssignment.support_person_id == person.id,
            )
        )
        if existing and existing.status == RecordStatus.ACTIVE.value:
            raise PortalError(f"{person.full_name} is already assigned to this URL", 409)
        if existing:
            existing.status = RecordStatus.ACTIVE.value
            existing.removed_at = None
            existing.assigned_by = uuid.UUID(actor_id)
            existing.assigned_at = datetime.now(timezone.utc)
        else:
            s.add(ProductSupportAssignment(
                product_id=product.id,
                support_person_id=person.id,
                assigned_by=uuid.UUID(actor_id),
                status=RecordStatus.ACTIVE.value,
            ))
        _audit(s, actor_id, "support_person_assigned", "product", product.id, {
            "support_person_id": str(person.id),
            "email": person.email,
        })
    try:
        s.flush()
    except IntegrityError:
        raise PortalError("That support person is already assigned to this URL", 409)


def _product_detail(s, product: Product) -> dict:
    rows = s.scalars(
        select(ProductSupportAssignment)
        .where(ProductSupportAssignment.product_id == product.id)
        .order_by(ProductSupportAssignment.assigned_at.desc())
    ).all()
    people = []
    active = 0
    for row in rows:
        person = s.get(User, row.support_person_id)
        if person is None:
            continue
        if row.status == RecordStatus.ACTIVE.value:
            active += 1
        people.append({
            **_support_out(person),
            "assignment_id": str(row.id),
            "assignment_status": row.status,
            "assigned_at": _iso(row.assigned_at),
            "removed_at": _iso(row.removed_at),
        })
    creds = product.demo_credentials or {}
    return {
        "id": str(product.id),
        "name": product.name,
        "url": product.target_url,
        "target_url": product.target_url,
        "slug": product.slug,
        "description": product.description or "",
        "thumbnail_url": product.thumbnail_url or "",
        "category": product.category or "",
        "status": product.status,
        "crawl_status": product.crawl_status.value,
        "has_credentials": bool(creds.get("password")),
        "login_type": creds.get("login_type") or ("USERNAME_PASSWORD" if creds.get("password") else "NONE"),
        "login_email": creds.get("email") or creds.get("username") or "",
        "demo_username": creds.get("username") or creds.get("email") or "",
        "assigned_support_count": active,
        "support_persons": people,
        "created_at": _iso(product.created_at),
        "updated_at": _iso(product.updated_at),
    }


def _support_out(user: User) -> dict:
    return {
        "id": str(user.id),
        "full_name": user.full_name,
        "email": user.email,
        "role": user.role.value,
        "department": user.department,
        "designation": user.designation,
        "contact_number": user.contact_number,
        "account_status": user.account_status or RecordStatus.ACTIVE.value,
    }


def _audit_out(s, row: AdminAuditLog) -> dict:
    actor = s.get(User, row.actor_id)
    return {
        "id": str(row.id),
        "action": row.action,
        "entity_type": row.entity_type,
        "entity_id": str(row.entity_id),
        "detail": row.detail or {},
        "actor_name": actor.full_name if actor else "",
        "created_at": _iso(row.created_at),
    }


def _audit(s, actor_id: str, action: str, entity_type: str, entity_id: uuid.UUID, detail: dict) -> None:
    s.add(AdminAuditLog(
        actor_id=uuid.UUID(actor_id),
        action=action,
        entity_type=entity_type,
        entity_id=entity_id,
        detail=detail,
    ))


def _support_or_404(s, person_id: str) -> User:
    try:
        user = s.get(User, uuid.UUID(person_id))
    except ValueError:
        raise PortalError("Invalid id")
    if user is None or user.role != UserRole.SUPPORT_PERSON:
        raise PortalError("Support person not found", 404)
    return user


def _product_or_404(s, product_id: str) -> Product:
    try:
        product = s.get(Product, uuid.UUID(product_id))
    except ValueError:
        raise PortalError("Invalid id")
    if product is None:
        raise PortalError("Product not found", 404)
    return product


def _ensure_url_free(s, url: str, ignore_id: uuid.UUID | None = None) -> None:
    norm = normalize_product_url(url) or url
    query = select(Product)
    if ignore_id is not None:
        query = query.where(Product.id != ignore_id)
    for row in s.scalars(query).all():
        if row.target_url == url or normalize_product_url(row.target_url) == norm:
            raise PortalError("That product URL is already onboarded", 409)


def _free_slug(s, base: str) -> str:
    slug = base or "product"
    if not s.scalar(select(Product).where(Product.slug == slug)):
        return slug
    number = 2
    while s.scalar(select(Product).where(Product.slug == f"{slug}-{number}")):
        number += 1
    return f"{slug}-{number}"


def _unique_ids(values: list[str]) -> list[uuid.UUID]:
    found: list[uuid.UUID] = []
    seen: set[uuid.UUID] = set()
    for value in values:
        try:
            parsed = uuid.UUID(value)
        except ValueError:
            raise PortalError("Invalid support person id")
        if parsed in seen:
            continue
        seen.add(parsed)
        found.append(parsed)
    return found


def _status(value: str) -> str:
    if value not in {RecordStatus.ACTIVE.value, RecordStatus.INACTIVE.value}:
        raise PortalError("Status must be Active or Inactive")
    return value


def _department(value: str) -> str:
    cleaned = (value or "").strip()
    if cleaned not in DEPARTMENTS:
        raise PortalError("Department must be Sales, Account Manager, Business Analyst, Pre-sales, Product, or Technical Support")
    return cleaned


def _email(value: str) -> str:
    email = (value or "").strip().lower()
    if not EMAIL_RE.match(email):
        raise PortalError("Enter a valid email address")
    return email


def _phone(value: str) -> str | None:
    phone = (value or "").strip()
    if not phone:
        return None
    if not PHONE_RE.match(phone):
        raise PortalError("Enter a valid contact number")
    return phone


def _login_credentials(login_type: str, identifier: str, password: str) -> dict | None:
    kind = (login_type or "NONE").strip().upper()
    if kind not in LOGIN_TYPES:
        raise PortalError("Login type must be Email and password, Username and password, SSO, or No login")
    identifier = (identifier or "").strip()
    if kind == "NONE":
        return None
    if kind == "SSO":
        if identifier and not EMAIL_RE.match(identifier):
            raise PortalError("Enter a valid login email")
        return {"login_type": kind, "email": identifier}
    if kind == "EMAIL_PASSWORD":
        if not EMAIL_RE.match(identifier):
            raise PortalError("Enter a valid login email")
        if not password:
            raise PortalError("Password is required for email login")
        return {"login_type": kind, "email": identifier, "username": identifier, "password": password}
    if not identifier:
        raise PortalError("Username is required for this login type")
    if not password:
        raise PortalError("Password is required for username login")
    return {"login_type": kind, "username": identifier, "password": password}


def _url(value: str) -> str:
    raw = (value or "").strip()
    parsed = urlparse(raw)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise PortalError("Product URL must start with http:// or https://")
    if parsed.username or parsed.password:
        raise PortalError("Product URL must not include a username or password")
    return normalize_product_url(raw) or f"{parsed.scheme.lower()}://{parsed.netloc.lower()}{parsed.path.rstrip('/')}"


def _optional_url(value: str) -> str | None:
    raw = (value or "").strip()
    if not raw:
        return None
    parsed = urlparse(raw)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise PortalError("Thumbnail URL must start with http:// or https://")
    return raw


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None
