"""Read and write the five MetaMate tables. Every function no-ops when DATABASE_URL is unset."""
from __future__ import annotations

import hmac
import json
import logging
import os
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlparse

from sqlalchemy import func, select

from . import db
from .auth import hash_password
from .models import (
    Availability,
    Base,
    BookingStatus,
    CrawlStatus,
    DemoBooking,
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

    # team.json holds sample teammates. Real teammates come from the admin portal,
    # so the file is only seeded when SEED_TEAM_FROM_FILE is turned on.
    if TEAM_FILE.exists() and os.getenv("SEED_TEAM_FROM_FILE", "false").strip().lower() in {"1", "true", "yes"}:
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


def normalize_product_url(raw_url: str) -> str:
    """Canonical URL normalization preserving scheme, host, custom port, path, and query params."""
    raw = (raw_url or "").strip()
    if not raw:
        return ""
    parsed = urlparse(raw)
    scheme = (parsed.scheme or "").lower()
    if scheme not in {"http", "https"} or not parsed.hostname:
        return ""
    host = parsed.hostname.lower()
    try:
        port = parsed.port
    except ValueError:
        port = None
    if port is None or (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        netloc = host
    else:
        netloc = f"{host}:{port}"
    path = (parsed.path or "").rstrip("/")
    pairs = sorted(parse_qsl(parsed.query, keep_blank_values=True))
    query = f"?{urlencode(pairs)}" if pairs else ""
    return f"{scheme}://{netloc}{path}{query}"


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
    product_url: str = "",
) -> dict | None:
    """Insert a demo_sessions row. Returns None when the database is off or explicit product_id/slug is missing."""
    if not db.enabled():
        return None
    init_and_seed()
    with db.session_scope() as s:
        product = None
        pid_clean = (product_id or "").strip()
        slug_clean = (slug or "").strip()
        url_clean = normalize_product_url(product_url)

        if pid_clean:
            try:
                product = s.scalar(
                    select(Product).where(Product.id == uuid.UUID(pid_clean), Product.status == "ACTIVE")
                )
            except ValueError:
                product = None
            if product is None:
                return None
        elif slug_clean:
            product = s.scalar(select(Product).where(Product.slug == _slug(slug_clean), Product.status == "ACTIVE"))
            if product is None:
                return None
        elif url_clean:
            active_products = s.scalars(select(Product).where(Product.status == "ACTIVE")).all()
            matches = [p for p in active_products if normalize_product_url(p.target_url) == url_clean]
            if len(matches) > 1:
                raise ValueError("Multiple active products matched this URL. Please pick one from Explore Products.")
            if len(matches) == 1:
                product = matches[0]
            else:
                if os.getenv("ALLOW_UNREGISTERED_PRODUCT_URLS", "true").lower() != "true":
                    raise ValueError("Selected product URL is not registered. Please choose a product from Explore Products.")
                product = None
        else:
            # Generic default demo only when neither product_id, slug, nor product_url was supplied.
            product = s.scalar(select(Product).where(Product.status == "ACTIVE").order_by(Product.created_at))

        row = DemoSession(
            product_id=product.id if product else None,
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
            "product_id": str(product.id) if product else None,
            "product_slug": product.slug if product else "",
            "product_name": product.name if product else "",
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
        if row is None or row.product_id is None:
            return None
        product = s.get(Product, row.product_id)
        if product is None or product.status != "ACTIVE":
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


def append_transcript(
    room: str,
    speaker: str,
    text: str,
    action: str = "",
    *,
    speaker_name: str = "",
    user_id: str = "",
) -> None:
    if not db.enabled() or not text:
        return
    with db.session_scope() as s:
        row = s.scalar(select(DemoSession).where(DemoSession.room_name == room).with_for_update())
        if row is None:
            return
        items = list(row.transcript or [])
        entry: dict = {
            "speaker": speaker,
            "text": text,
            "action": action,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        if speaker_name:
            entry["speaker_name"] = speaker_name
        if user_id:
            entry["user_id"] = user_id
        items.append(entry)
        row.transcript = items[-1000:]


def team_members() -> list[dict] | None:
    """AVAILABLE support persons, or None when the database is not configured. Teammates are not handed calls."""
    if not db.enabled():
        return None
    init_and_seed()
    with db.session_scope() as s:
        rows = s.scalars(
            select(User).where(
                User.role == UserRole.SUPPORT_PERSON,
                User.account_status == "ACTIVE",
                User.availability_status == Availability.AVAILABLE,
            )
        ).all()
        return [_member_out(row) for row in rows]


def _member_out(row: User) -> dict:
    """First specialty value is the job title. The rest are prioritization keywords."""
    parts = [part.strip() for part in (row.specialty or row.department or "").split(",") if part.strip()]
    title = parts[0] if parts else (row.department or "Support")
    keywords = parts[1:] if len(parts) > 1 else ([] if row.specialty else [])
    return {
        "id": title.lower(),
        "user_id": str(row.id),
        "name": row.full_name,
        "role": row.department or title,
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
        row = s.scalar(select(DemoSession).where(DemoSession.room_name == room).with_for_update())
        if row is None or row.status in {SessionStatus.ENDED, SessionStatus.COMPLETED, SessionStatus.FAILED}:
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


def mark_teammate_joined(room: str, name: str, user_id: str = "") -> None:
    if not db.enabled():
        return
    uid: uuid.UUID | None = None
    if user_id:
        try:
            uid = uuid.UUID(user_id)
        except ValueError:
            uid = None
    with db.session_scope() as s:
        demo = s.scalar(select(DemoSession).where(DemoSession.room_name == room).with_for_update())
        if demo is None:
            return
        user = s.get(User, uid) if uid is not None else None
        if user is None and name:
            user = s.scalar(
                select(User).where(
                    User.full_name == name,
                    User.role.in_([UserRole.TEAMMATE, UserRole.SUPPORT_PERSON]),
                )
            )
        esc_stmt = select(Escalation).where(
            Escalation.session_id == demo.id,
            Escalation.status == EscalationStatus.PINGED,
        )
        if user is not None:
            esc_stmt = esc_stmt.where(Escalation.teammate_id == user.id)
        esc = s.scalar(esc_stmt.order_by(Escalation.pinged_at.desc()).with_for_update())
        if esc and (user is None or esc.teammate_id == user.id):
            now = datetime.now(timezone.utc)
            esc.status = EscalationStatus.ACCEPTED
            esc.joined_at = now
            esc.responded_at = esc.responded_at or now
            if demo.assigned_teammate_id is None:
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
    session_id_str: str | None = None
    now = datetime.now(timezone.utc)
    with db.session_scope() as s:
        demo = s.scalar(select(DemoSession).where(DemoSession.room_name == room).with_for_update())
        if demo is None:
            return
        if demo.status not in {SessionStatus.COMPLETED, SessionStatus.ENDED, SessionStatus.FAILED}:
            demo.status = SessionStatus.COMPLETED
            demo.ended_at = now
        active_escs = s.scalars(
            select(Escalation).where(
                Escalation.session_id == demo.id,
                Escalation.status.in_([EscalationStatus.PINGED, EscalationStatus.ACCEPTED]),
            ).with_for_update()
        ).all()
        for esc in active_escs:
            if esc.status == EscalationStatus.PINGED:
                esc.status = EscalationStatus.CANCELLED
                esc.responded_at = now
            elif esc.status == EscalationStatus.ACCEPTED and esc.left_at is None:
                esc.left_at = demo.ended_at or now
        _write_analytics_if_missing(s, demo)
        linked_booking = s.scalar(
            select(DemoBooking).where(DemoBooking.demo_session_id == demo.id).with_for_update()
        )
        if linked_booking and linked_booking.status == BookingStatus.IN_PROGRESS:
            linked_booking.status = BookingStatus.COMPLETED
            linked_booking.completed_at = demo.ended_at or now
        session_id_str = str(demo.id)
    if session_id_str:
        try:
            from . import reports
            reports.schedule_meeting_report(session_id_str)
        except Exception:
            pass


def _write_analytics_if_missing(s, demo: DemoSession) -> None:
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


def _end_note(ended_by: str, reason: str) -> str:
    if ended_by == "CUSTOMER":
        return "Meeting ended by customer"
    if reason == "CUSTOMER_DISCONNECTED":
        return "Meeting ended after customer disconnected"
    return f"Meeting ended ({reason})"


def end_demo_session(
    *,
    session_id: str | None = None,
    room_name: str | None = None,
    ended_by: str = "CUSTOMER",
    reason: str = "CUSTOMER_ENDED",
    guest_token: str | None = None,
    require_guest_token: bool = False,
) -> dict | None:
    """Atomically and idempotently transition a meeting to ENDED and finalize transcript/analytics."""
    if not db.enabled():
        return None
    init_and_seed()
    with db.session_scope() as s:
        if session_id:
            try:
                sid = uuid.UUID(session_id)
            except ValueError:
                return None
            demo = s.scalar(select(DemoSession).where(DemoSession.id == sid).with_for_update())
        elif room_name:
            demo = s.scalar(select(DemoSession).where(DemoSession.room_name == room_name).with_for_update())
        else:
            return None
        if demo is None:
            return None
        if require_guest_token:
            if not guest_token or not demo.guest_token or not hmac.compare_digest(guest_token, demo.guest_token):
                raise PermissionError("Not authorized to end this meeting")

        terminal = {SessionStatus.ENDED, SessionStatus.COMPLETED, SessionStatus.FAILED}
        if demo.status in terminal:
            _write_analytics_if_missing(s, demo)
            return {
                "already_ended": True,
                "session_id": str(demo.id),
                "room_name": demo.room_name,
                "status": demo.status.value,
                "ended_by": demo.ended_by or ended_by,
                "reason": demo.end_reason or reason,
                "ended_at": (demo.ended_at or datetime.now(timezone.utc)).isoformat(),
                "assigned_teammate_id": str(demo.assigned_teammate_id) if demo.assigned_teammate_id else None,
                "cancelled": [],
            }

        now = datetime.now(timezone.utc)
        demo.status = SessionStatus.ENDED
        demo.ended_at = now
        demo.ended_by = ended_by
        demo.end_reason = reason

        items = list(demo.transcript or [])
        items.append({
            "speaker": "SYSTEM",
            "text": _end_note(ended_by, reason),
            "action": "meeting_ended",
            "timestamp": now.isoformat(),
        })
        demo.transcript = items[-1000:]

        pending = s.scalars(
            select(Escalation)
            .where(Escalation.session_id == demo.id, Escalation.status == EscalationStatus.PINGED)
            .with_for_update()
        ).all()
        cancelled = []
        for esc in pending:
            esc.status = EscalationStatus.CANCELLED
            esc.responded_at = now
            cancelled.append({
                "invitation_id": str(esc.id),
                "user_id": str(esc.teammate_id) if esc.teammate_id else "",
                "room_name": demo.room_name,
                "reason": _end_note(ended_by, reason),
                "status": "CANCELLED",
            })

        joined_active = s.scalars(
            select(Escalation).where(
                Escalation.session_id == demo.id,
                Escalation.status == EscalationStatus.ACCEPTED,
                Escalation.left_at.is_(None),
            ).with_for_update()
        ).all()
        active_teammate_ids: list[str] = []
        for esc in joined_active:
            esc.left_at = now
            if esc.teammate_id:
                uid_s = str(esc.teammate_id)
                if uid_s not in active_teammate_ids:
                    active_teammate_ids.append(uid_s)
        if demo.assigned_teammate_id:
            primary_s = str(demo.assigned_teammate_id)
            if primary_s not in active_teammate_ids:
                active_teammate_ids.append(primary_s)

        _write_analytics_if_missing(s, demo)
        linked_booking = s.scalar(
            select(DemoBooking).where(DemoBooking.demo_session_id == demo.id).with_for_update()
        )
        if linked_booking and linked_booking.status == BookingStatus.IN_PROGRESS:
            linked_booking.status = BookingStatus.COMPLETED
            linked_booking.completed_at = now
        s.flush()
        return {
            "already_ended": False,
            "session_id": str(demo.id),
            "room_name": demo.room_name,
            "status": demo.status.value,
            "ended_by": ended_by,
            "reason": reason,
            "ended_at": now.isoformat(),
            "assigned_teammate_id": str(demo.assigned_teammate_id) if demo.assigned_teammate_id else None,
            "active_teammate_ids": active_teammate_ids,
            "cancelled": cancelled,
        }


def session_status_by_id(session_id: str) -> dict | None:
    if not db.enabled():
        return None
    try:
        sid = uuid.UUID(session_id)
    except ValueError:
        return None
    with db.session_scope() as s:
        demo = s.get(DemoSession, sid)
        return _status_payload(demo) if demo else None


def session_status_by_room(room_name: str) -> dict | None:
    if not db.enabled() or not room_name:
        return None
    with db.session_scope() as s:
        demo = s.scalar(select(DemoSession).where(DemoSession.room_name == room_name))
        return _status_payload(demo) if demo else None


def _status_payload(demo: DemoSession) -> dict:
    return {
        "sessionId": str(demo.id),
        "roomName": demo.room_name,
        "status": demo.status.value,
        "endedBy": demo.ended_by,
        "reason": demo.end_reason,
        "endedAt": demo.ended_at.isoformat() if demo.ended_at else None,
        "assignedTeammateId": str(demo.assigned_teammate_id) if demo.assigned_teammate_id else None,
    }


def mark_teammate_left(room: str, name: str = "", user_id: str = "") -> bool:
    """Release active reservation on leave while keeping historical assigned_teammate_id for reports."""
    if not db.enabled():
        return True
    now = datetime.now(timezone.utc)
    uid: uuid.UUID | None = None
    if user_id:
        try:
            uid = uuid.UUID(user_id)
        except ValueError:
            uid = None
    with db.session_scope() as s:
        demo = s.scalar(select(DemoSession).where(DemoSession.room_name == room).with_for_update())
        if demo is None:
            return False
        if uid is None and name.strip():
            matched = s.scalar(
                select(User).where(
                    User.full_name == name.strip(),
                    User.role.in_([UserRole.TEAMMATE, UserRole.SUPPORT_PERSON]),
                )
            )
            if matched is not None:
                uid = matched.id
        esc_stmt = select(Escalation).where(
            Escalation.session_id == demo.id,
            Escalation.status == EscalationStatus.ACCEPTED,
            Escalation.left_at.is_(None),
        )
        if uid is not None:
            esc_stmt = esc_stmt.where(Escalation.teammate_id == uid)
        to_close = s.scalars(esc_stmt.with_for_update()).all()
        for esc in to_close:
            esc.left_at = now

        if demo.status in {SessionStatus.ENDED, SessionStatus.COMPLETED, SessionStatus.FAILED}:
            return False

        # If this user already has a closed ACCEPTED row and no open row, avoid appending a duplicate transcript line.
        already_closed = False
        if not to_close and uid is not None:
            already_closed = s.scalar(
                select(Escalation.id).where(
                    Escalation.session_id == demo.id,
                    Escalation.teammate_id == uid,
                    Escalation.status == EscalationStatus.ACCEPTED,
                    Escalation.left_at.is_not(None),
                )
            ) is not None

        remaining_active = s.scalar(
            select(Escalation.id).where(
                Escalation.session_id == demo.id,
                Escalation.status == EscalationStatus.ACCEPTED,
                Escalation.left_at.is_(None),
            )
        )
        pending_pinged = s.scalar(
            select(Escalation.id).where(
                Escalation.session_id == demo.id,
                Escalation.status == EscalationStatus.PINGED,
            )
        )
        if remaining_active is None:
            demo.mode = SessionMode.AI_ONLY
            if demo.status == SessionStatus.ESCALATED and pending_pinged is None:
                demo.status = SessionStatus.ACTIVE
        if not already_closed:
            items = list(demo.transcript or [])
            label = (name or "Support specialist").strip()
            entry: dict = {
                "speaker": "SYSTEM",
                "text": f"{label} left the call",
                "action": "support_left",
                "timestamp": now.isoformat(),
            }
            if uid is not None:
                entry["user_id"] = str(uid)
            if label:
                entry["speaker_name"] = label
            items.append(entry)
            demo.transcript = items[-1000:]
        return True


def recent_conversation_context(room: str, limit: int = 12) -> str:
    """Summarize recent customer/AI/support conversation lines so AI takeover continues smoothly."""
    if not db.enabled():
        return ""
    with db.session_scope() as s:
        demo = s.scalar(select(DemoSession).where(DemoSession.room_name == room))
        if demo is None:
            return ""
        lines: list[str] = []
        for item in demo.transcript or []:
            if not isinstance(item, dict):
                continue
            sp = str(item.get("speaker") or "").upper()
            action = str(item.get("action") or "")
            txt = str(item.get("text") or "").strip()
            if not txt or sp == "SYSTEM" or action in {"meeting_ended", "participant_joined", "support_left", "ai_resumed"}:
                continue
            if sp == "PROSPECT":
                lines.append(f"Customer: {txt}")
            elif sp == "AGENT":
                lines.append(f"MetaMate: {txt}")
            elif sp in {"TEAMMATE", "SUPPORT_PERSON"}:
                who = str(item.get("speaker_name") or "Support").strip() or "Support"
                lines.append(f"{who}: {txt}")
        return "\n".join(lines[-limit:])


def _summary(name: str, transcript: list, human: bool) -> str:
    lines = [item.get("text", "") for item in transcript if item.get("text")]
    tail = " ".join(lines[-3:])[:500]
    who = "A teammate joined the call." if human else "The AI ran the demo without a teammate."
    if tail:
        return f"{name} joined a live demo. {who} Recent conversation: {tail}"
    return f"{name} joined a live demo. {who}"


def _session_out(s, row: DemoSession) -> dict:
    product = s.get(Product, row.product_id) if row.product_id else None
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
        "left_at": esc.left_at.isoformat() if esc.left_at else None,
        "meeting_status": demo.status.value if demo else None,
    }
