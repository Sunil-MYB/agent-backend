"""Read and write the five MetaMate tables. Every function no-ops when DATABASE_URL is unset."""
from __future__ import annotations

import json
import logging
import os
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import func, select

from . import db
from .auth import hash_password
from .models import (
    Availability,
    Base,
    CrawlStatus,
    DemoSession,
    Escalation,
    EscalationStatus,
    Product,
    SessionAnalytics,
    SessionMode,
    SessionStatus,
    User,
    UserRole,
)

log = logging.getLogger("metamate.store")
TEAM_FILE = Path(__file__).resolve().parent.parent / "team.json"
_ready = False


def init_and_seed() -> bool:
    """Create tables and the first admin, product, and teammates. Safe to call twice."""
    global _ready
    if not db.enabled():
        return False
    if not _ready:
        Base.metadata.create_all(db.engine())
        from .migrate import apply_admin_migration
        apply_admin_migration()
        _ready = True
    with db.session_scope() as s:
        _seed(s)
    return True


def _seed(s) -> None:
    admin_email = os.getenv("ADMIN_EMAIL", "admin@metamate.local").strip().lower()
    admin = s.scalar(select(User).where(User.email == admin_email))
    if admin is None:
        admin = User(
            email=admin_email,
            password_hash=hash_password(os.getenv("ADMIN_PASSWORD", "metamate-admin")),
            full_name=os.getenv("ADMIN_NAME", "MetaMate Admin"),
            role=UserRole.ADMIN,
            availability_status=Availability.OFFLINE,
        )
        s.add(admin)
        s.flush()

    if TEAM_FILE.exists():
        seed_password = os.getenv("TEAMMATE_SEED_PASSWORD", "teammate-dev")
        for row in json.loads(TEAM_FILE.read_text(encoding="utf-8")):
            email = row["email"].strip().lower()
            user = s.scalar(select(User).where(User.email == email))
            specialty = ", ".join(row.get("topics") or [])
            if user is None:
                s.add(User(
                    email=email,
                    password_hash=hash_password(seed_password),
                    full_name=row["name"],
                    role=UserRole.TEAMMATE,
                    specialty=specialty,
                    availability_status=Availability.AVAILABLE,
                ))
            elif user.role == UserRole.TEAMMATE and not user.specialty:
                user.specialty = specialty

    slug = _slug(os.getenv("DEMO_PRODUCT_NAME", "orangehrm"))
    product = s.scalar(select(Product).where(Product.slug == slug))
    if product is None and os.getenv("DEMO_URL"):
        creds = None
        if os.getenv("DEMO_USERNAME") or os.getenv("DEMO_PASSWORD"):
            creds = {"username": os.getenv("DEMO_USERNAME", ""), "password": os.getenv("DEMO_PASSWORD", "")}
        s.add(Product(
            owner_id=admin.id,
            name=os.getenv("DEMO_PRODUCT_NAME", "OrangeHRM"),
            slug=slug,
            target_url=os.getenv("DEMO_URL", ""),
            demo_credentials=creds,
            crawl_status=CrawlStatus.READY,
            product_map={},
            escalation_rules={
                "triggers": ["pricing", "contract", "security", "integration", "roadmap"],
                "default_role": "sales",
            },
        ))


def _slug(value: str) -> str:
    cleaned = "".join(ch.lower() if ch.isalnum() else "-" for ch in value.strip())
    while "--" in cleaned:
        cleaned = cleaned.replace("--", "-")
    return cleaned.strip("-") or "product"


def public_products() -> list[dict]:
    if not db.enabled():
        return []
    init_and_seed()
    with db.session_scope() as s:
        rows = s.scalars(
            select(Product).where(Product.status == "ACTIVE").order_by(Product.name)
        ).all()
        return [{"slug": p.slug, "name": p.name, "crawl_status": p.crawl_status.value} for p in rows]


def available_products(search: str = "", category: str = "", page: int = 1, limit: int = 12) -> dict:
    """Customer-facing active product catalog. Excludes internal URLs, credentials, and support details."""
    safe_page = max(1, page)
    safe_limit = max(1, min(limit, 50))
    if not db.enabled():
        return {"data": [], "total": 0, "page": safe_page, "limit": safe_limit, "categories": []}
    init_and_seed()
    with db.session_scope() as s:
        base = select(Product).where(Product.status == "ACTIVE")
        if category.strip():
            base = base.where(func.lower(Product.category) == category.strip().lower())
        if search.strip():
            term = search.strip().lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            like = f"%{term}%"
            base = base.where(
                func.lower(Product.name).like(like, escape="\\")
                | func.lower(func.coalesce(Product.description, "")).like(like, escape="\\")
            )
        total = s.scalar(select(func.count()).select_from(base.subquery())) or 0
        rows = s.scalars(
            base.order_by(Product.name).offset((safe_page - 1) * safe_limit).limit(safe_limit)
        ).all()
        cats = s.scalars(
            select(Product.category)
            .where(Product.status == "ACTIVE", Product.category.is_not(None), Product.category != "")
            .distinct()
            .order_by(Product.category)
        ).all()
        return {
            "data": [
                {
                    "id": str(p.id),
                    "name": p.name,
                    "slug": p.slug,
                    "description": p.description or "",
                    "thumbnailUrl": p.thumbnail_url or "",
                    "category": p.category or "",
                    "crawl_status": p.crawl_status.value,
                }
                for p in rows
            ],
            "total": total,
            "page": safe_page,
            "limit": safe_limit,
            "categories": [c for c in cats if c],
        }


def resolve_active_product(product_id: str) -> dict | None:
    """Look up an active product by UUID for server-side demo initiation."""
    if not db.enabled():
        return None
    init_and_seed()
    try:
        uid = uuid.UUID(product_id)
    except ValueError:
        return None
    with db.session_scope() as s:
        p = s.get(Product, uid)
        if p is None or p.status != "ACTIVE":
            return None
        return {
            "id": str(p.id),
            "name": p.name,
            "slug": p.slug,
            "target_url": p.target_url,
        }


def user_by_email(email: str) -> User | None:
    init_and_seed()
    with db.session_scope() as s:
        user = s.scalar(select(User).where(User.email == email.strip().lower()))
        if user:
            s.expunge(user)
        return user


def user_by_id(user_id: str) -> User | None:
    init_and_seed()
    with db.session_scope() as s:
        user = s.get(User, uuid.UUID(user_id))
        if user:
            s.expunge(user)
        return user


def public_user(user: User) -> dict:
    return {
        "id": str(user.id),
        "email": user.email,
        "full_name": user.full_name,
        "role": user.role.value,
        "specialty": user.specialty,
        "availability_status": user.availability_status.value,
        "department": user.department,
        "designation": user.designation,
        "contact_number": user.contact_number,
        "account_status": user.account_status or "ACTIVE",
    }


def list_team() -> list[dict]:
    init_and_seed()
    with db.session_scope() as s:
        rows = s.scalars(select(User).where(User.role == UserRole.TEAMMATE).order_by(User.full_name)).all()
        return [public_user(u) for u in rows]


def create_teammate(email: str, password: str, full_name: str, specialty: str) -> dict:
    init_and_seed()
    with db.session_scope() as s:
        email = email.strip().lower()
        if s.scalar(select(User).where(User.email == email)):
            raise ValueError("An account with that email already exists")
        user = User(
            email=email,
            password_hash=hash_password(password),
            full_name=full_name.strip(),
            role=UserRole.TEAMMATE,
            specialty=specialty.strip() or None,
            availability_status=Availability.OFFLINE,
        )
        s.add(user)
        s.flush()
        return public_user(user)


def set_availability(user_id: str, status: str) -> dict:
    init_and_seed()
    with db.session_scope() as s:
        user = s.get(User, uuid.UUID(user_id))
        if user is None or user.role != UserRole.TEAMMATE:
            raise ValueError("Teammate not found")
        user.availability_status = Availability(status)
        s.flush()
        return public_user(user)


def list_products() -> list[dict]:
    init_and_seed()
    with db.session_scope() as s:
        rows = s.scalars(select(Product).order_by(Product.created_at.desc())).all()
        return [_product_out(p) for p in rows]


def create_product(owner_id: str, name: str, slug: str, target_url: str, username: str, password: str, rules: dict) -> dict:
    init_and_seed()
    with db.session_scope() as s:
        slug = _slug(slug)
        if s.scalar(select(Product).where(Product.slug == slug)):
            raise ValueError("That slug is already used")
        creds = {"username": username, "password": password} if username or password else None
        product = Product(
            owner_id=uuid.UUID(owner_id),
            name=name.strip(),
            slug=slug,
            target_url=target_url.strip(),
            demo_credentials=creds,
            crawl_status=CrawlStatus.PENDING,
            product_map={},
            escalation_rules=rules or {},
        )
        s.add(product)
        s.flush()
        return _product_out(product)


def _product_out(p: Product) -> dict:
    creds = p.demo_credentials or {}
    return {
        "id": str(p.id),
        "name": p.name,
        "slug": p.slug,
        "target_url": p.target_url,
        "description": p.description or "",
        "status": p.status or "ACTIVE",
        "crawl_status": p.crawl_status.value,
        "has_credentials": bool(creds.get("password")),
        "demo_username": creds.get("username") or "",
        "product_map": p.product_map or {},
        "escalation_rules": p.escalation_rules or {},
    }


def open_demo_session(
    room: str,
    name: str,
    email: str,
    slug: str,
    guest_token: str,
    product_id: str = "",
) -> dict | None:
    """Insert a demo_sessions row. Returns None when the database is off."""
    if not db.enabled():
        return None
    init_and_seed()
    with db.session_scope() as s:
        product = None
        if product_id:
            try:
                product = s.scalar(
                    select(Product).where(Product.id == uuid.UUID(product_id), Product.status == "ACTIVE")
                )
            except ValueError:
                product = None
        if product is None and slug:
            product = s.scalar(select(Product).where(Product.slug == _slug(slug), Product.status == "ACTIVE"))
        if product is None and not product_id:
            product = s.scalar(select(Product).where(Product.status == "ACTIVE").order_by(Product.created_at))
        if product is None:
            return None
        row = DemoSession(
            product_id=product.id,
            room_name=room,
            prospect_name=name or "Guest",
            prospect_email=email or None,
            guest_token=guest_token,
            mode=SessionMode.AI_ONLY,
            status=SessionStatus.WAITING,
            transcript=[],
        )
        s.add(row)
        s.flush()
        return {
            "session_id": str(row.id),
            "product_slug": product.slug,
            "product_name": product.name,
            "guest_token": guest_token,
        }


def session_for_room(room: str) -> DemoSession | None:
    if not db.enabled():
        return None
    with db.session_scope() as s:
        row = s.scalar(select(DemoSession).where(DemoSession.room_name == room))
        if row:
            s.expunge(row)
        return row


def product_login_for_room(room: str) -> tuple[str, str | None, str | None, str] | None:
    """URL, username, password, product name. Password stays on the server."""
    if not db.enabled():
        return None
    init_and_seed()
    with db.session_scope() as s:
        row = s.scalar(select(DemoSession).where(DemoSession.room_name == room))
        if row is None:
            return None
        product = s.get(Product, row.product_id)
        if product is None:
            return None
        creds = product.demo_credentials or {}
        return product.target_url, creds.get("username") or None, creds.get("password") or None, product.name


def mark_session_active(room: str) -> None:
    if not db.enabled():
        return
    with db.session_scope() as s:
        row = s.scalar(select(DemoSession).where(DemoSession.room_name == room))
        if row and row.status == SessionStatus.WAITING:
            row.status = SessionStatus.ACTIVE


def append_transcript(room: str, speaker: str, text: str, action: str = "") -> None:
    if not db.enabled() or not text:
        return
    with db.session_scope() as s:
        row = s.scalar(select(DemoSession).where(DemoSession.room_name == room))
        if row is None:
            return
        items = list(row.transcript or [])
        items.append({
            "speaker": speaker,
            "text": text,
            "action": action,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        })
        row.transcript = items[-200:]


def team_members() -> list[dict] | None:
    """AVAILABLE teammates, or None when the database is not configured."""
    if not db.enabled():
        return None
    init_and_seed()
    with db.session_scope() as s:
        rows = s.scalars(
            select(User).where(User.role == UserRole.TEAMMATE, User.availability_status == Availability.AVAILABLE)
        ).all()
        return [_member_out(row) for row in rows]


def _member_out(row: User) -> dict:
    """First specialty value is the job title. The rest are the only words that can select this person."""
    parts = [part.strip() for part in (row.specialty or "").split(",") if part.strip()]
    title = parts[0] if parts else "Teammate"
    keywords = parts[1:] if len(parts) > 1 else []
    return {
        "id": title.lower(),
        "user_id": str(row.id),
        "name": row.full_name,
        "role": title,
        "email": row.email,
        "topics": [part.lower() for part in keywords],
        "ignore_hours": True,
    }


def record_escalation(
    room: str,
    user_id: str,
    reason: str,
    question: str,
    timeout_seconds: int | None = None,
) -> str | None:
    if not db.enabled() or not user_id:
        return None
    timeout = timeout_seconds if timeout_seconds is not None else max(1, int(os.getenv("HANDOFF_TIMEOUT_SECONDS", "60")))
    now = datetime.now(timezone.utc)
    with db.session_scope() as s:
        row = s.scalar(select(DemoSession).where(DemoSession.room_name == room))
        if row is None:
            return None
        row.status = SessionStatus.ESCALATED
        esc = Escalation(
            session_id=row.id,
            teammate_id=uuid.UUID(user_id),
            trigger_reason=reason,
            prospect_question=question,
            status=EscalationStatus.PINGED,
            pinged_at=now,
            expires_at=now + timedelta(seconds=timeout),
        )
        s.add(esc)
        s.flush()
        return str(esc.id)


def list_escalations(user_id: str) -> list[dict]:
    init_and_seed()
    with db.session_scope() as s:
        rows = s.scalars(
            select(Escalation)
            .where(Escalation.teammate_id == uuid.UUID(user_id))
            .order_by(Escalation.pinged_at.desc())
        ).all()
        out = []
        for esc in rows:
            demo = s.get(DemoSession, esc.session_id)
            out.append(_escalation_out(esc, demo))
        return out


def respond_escalation(escalation_id: str, user_id: str, decision: str) -> dict:
    init_and_seed()
    with db.session_scope() as s:
        esc = s.get(Escalation, uuid.UUID(escalation_id))
        if esc is None or str(esc.teammate_id) != user_id:
            raise ValueError("Escalation not found")
        if esc.status != EscalationStatus.PINGED:
            raise ValueError("This invitation was already answered")
        demo = s.get(DemoSession, esc.session_id)
        if decision == "ACCEPTED":
            esc.status = EscalationStatus.ACCEPTED
            esc.joined_at = datetime.now(timezone.utc)
            if demo:
                demo.assigned_teammate_id = esc.teammate_id
                demo.mode = SessionMode.AI_WITH_HUMAN
                demo.status = SessionStatus.ESCALATED
        else:
            esc.status = EscalationStatus.DECLINED
        s.flush()
        return _escalation_out(esc, demo)


def mark_teammate_joined(room: str, name: str) -> None:
    if not db.enabled():
        return
    with db.session_scope() as s:
        demo = s.scalar(select(DemoSession).where(DemoSession.room_name == room))
        if demo is None:
            return
        user = s.scalar(
            select(User).where(
                User.full_name == name,
                User.role.in_([UserRole.TEAMMATE, UserRole.SUPPORT_PERSON]),
            )
        )
        esc = s.scalar(
            select(Escalation)
            .where(Escalation.session_id == demo.id, Escalation.status == EscalationStatus.PINGED)
            .order_by(Escalation.pinged_at.desc())
        )
        if esc and (user is None or esc.teammate_id == user.id):
            now = datetime.now(timezone.utc)
            esc.status = EscalationStatus.ACCEPTED
            esc.joined_at = now
            esc.responded_at = esc.responded_at or now
            demo.assigned_teammate_id = esc.teammate_id
            demo.mode = SessionMode.AI_WITH_HUMAN


def list_sessions() -> list[dict]:
    init_and_seed()
    with db.session_scope() as s:
        rows = s.scalars(select(DemoSession).order_by(DemoSession.started_at.desc())).all()
        return [_session_out(s, row) for row in rows]


def list_analytics() -> list[dict]:
    init_and_seed()
    with db.session_scope() as s:
        rows = s.scalars(select(SessionAnalytics).order_by(SessionAnalytics.created_at.desc())).all()
        out = []
        for row in rows:
            demo = s.get(DemoSession, row.session_id)
            out.append({
                "id": str(row.id),
                "session_id": str(row.session_id),
                "room_name": demo.room_name if demo else "",
                "prospect_name": demo.prospect_name if demo else "",
                "lead_score": row.lead_score,
                "summary": row.summary,
                "questions_asked": row.questions_asked or [],
                "friction_points": row.friction_points or [],
                "action_items": row.action_items or [],
                "created_at": row.created_at.isoformat() if row.created_at else None,
            })
        return out


def complete_session(room: str) -> None:
    if not db.enabled():
        return
    with db.session_scope() as s:
        demo = s.scalar(select(DemoSession).where(DemoSession.room_name == room))
        if demo is None or demo.status == SessionStatus.COMPLETED:
            return
        demo.status = SessionStatus.COMPLETED
        demo.ended_at = datetime.now(timezone.utc)
        if s.scalar(select(SessionAnalytics).where(SessionAnalytics.session_id == demo.id)):
            return
        transcript = list(demo.transcript or [])
        questions = [
            {"question": item.get("text", ""), "answered_by": "HUMAN" if demo.mode == SessionMode.AI_WITH_HUMAN else "AI", "sentiment": ""}
            for item in transcript
            if item.get("speaker") == "PROSPECT" and "?" in (item.get("text") or "")
        ]
        prospect_turns = sum(1 for item in transcript if item.get("speaker") == "PROSPECT")
        score = min(100, 35 + prospect_turns * 10 + (15 if demo.mode == SessionMode.AI_WITH_HUMAN else 0))
        summary = _summary(demo.prospect_name, transcript, demo.mode == SessionMode.AI_WITH_HUMAN)
        s.add(SessionAnalytics(
            session_id=demo.id,
            lead_score=score,
            summary=summary,
            questions_asked=questions,
            friction_points=[q["question"] for q in questions[:5]],
            action_items=["Follow up with the prospect"] if demo.mode == SessionMode.AI_WITH_HUMAN else ["Send a recap of the AI demo"],
        ))


def _summary(name: str, transcript: list, human: bool) -> str:
    lines = [item.get("text", "") for item in transcript if item.get("text")]
    tail = " ".join(lines[-3:])[:500]
    who = "A teammate joined the call." if human else "The AI ran the demo without a teammate."
    if tail:
        return f"{name} joined a live demo. {who} Recent conversation: {tail}"
    return f"{name} joined a live demo. {who}"


def _session_out(s, row: DemoSession) -> dict:
    product = s.get(Product, row.product_id)
    teammate = s.get(User, row.assigned_teammate_id) if row.assigned_teammate_id else None
    return {
        "id": str(row.id),
        "room_name": row.room_name,
        "product": product.name if product else "",
        "prospect_name": row.prospect_name,
        "prospect_email": row.prospect_email,
        "mode": row.mode.value,
        "status": row.status.value,
        "assigned_teammate": teammate.full_name if teammate else None,
        "started_at": row.started_at.isoformat() if row.started_at else None,
        "ended_at": row.ended_at.isoformat() if row.ended_at else None,
    }


def _escalation_out(esc: Escalation, demo: DemoSession | None) -> dict:
    return {
        "id": str(esc.id),
        "session_id": str(esc.session_id),
        "room_name": demo.room_name if demo else "",
        "prospect_name": demo.prospect_name if demo else "",
        "trigger_reason": esc.trigger_reason,
        "prospect_question": esc.prospect_question,
        "status": esc.status.value,
        "pinged_at": esc.pinged_at.isoformat() if esc.pinged_at else None,
        "expires_at": esc.expires_at.isoformat() if esc.expires_at else None,
        "joined_at": esc.joined_at.isoformat() if esc.joined_at else None,
    }
