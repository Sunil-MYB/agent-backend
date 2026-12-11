"""Backend-authoritative demo scheduling engine, availability calculation, token access, and reminders."""
from __future__ import annotations

import hashlib
import logging
import os
import re
import secrets
import time
import uuid
from datetime import date, datetime, time as dt_time, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import func, or_, select

from . import db, email_service, store
from .explore import is_public_http_url
from .models import (
    AdminAuditLog,
    BookingStatus,
    DemoBooking,
    DemoSession,
    EmailDeliveryStatus,
    Product,
    RecordStatus,
    SchedulingBlock,
    SchedulingConfig,
    SessionStatus,
)

log = logging.getLogger("metamate.scheduling")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_rate_buckets: dict[str, list[float]] = {}


class SchedulingError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def check_rate_limit(key: str, *, limit: int | None = None, window_seconds: int = 60) -> None:
    max_req = limit if limit is not None else int(os.getenv("SCHEDULING_RATE_LIMIT_PER_MIN", "60"))
    if max_req <= 0:
        return
    now = time.monotonic()
    cutoff = now - window_seconds
    bucket = [t for t in _rate_buckets.get(key, []) if t > cutoff]
    if len(bucket) >= max_req:
        raise SchedulingError("Too many requests. Please wait a moment and try again.", 429)
    bucket.append(now)
    _rate_buckets[key] = bucket


def _hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def _new_token() -> tuple[str, str]:
    raw = secrets.token_urlsafe(32)
    return raw, _hash_token(raw)


def _new_booking_ref(s) -> str:
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    for _ in range(10):
        code = "MM-" + "".join(secrets.choice(alphabet) for _ in range(6))
        if s.scalar(select(DemoBooking.id).where(DemoBooking.booking_ref == code)) is None:
            return code
    return "MM-" + secrets.token_hex(4).upper()


def _valid_tz(tz_name: str) -> ZoneInfo:
    try:
        return ZoneInfo((tz_name or "UTC").strip())
    except Exception:
        raise SchedulingError("Invalid time zone", 400)


def _parse_hhmm(value: str) -> dt_time:
    m = TIME_RE.match((value or "").strip())
    if not m:
        raise SchedulingError("Time must be in HH:MM 24-hour format", 400)
    return dt_time(int(m.group(1)), int(m.group(2)))


def _parse_date(value: str) -> date:
    if not DATE_RE.match((value or "").strip()):
        raise SchedulingError("Date must be in YYYY-MM-DD format", 400)
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        raise SchedulingError("Invalid calendar date", 400)


def _ensure_config(s, *, for_update: bool = False) -> SchedulingConfig:
    stmt = select(SchedulingConfig).where(SchedulingConfig.config_key == "default")
    if for_update:
        stmt = stmt.with_for_update()
    cfg = s.scalar(stmt)
    if cfg is None:
        cfg = SchedulingConfig(
            config_key="default",
            working_days=[0, 1, 2, 3, 4],
            work_start_time="09:00",
            work_end_time="18:00",
            timezone=os.getenv("SCHEDULING_DEFAULT_TIMEZONE", "UTC").strip() or "UTC",
            demo_duration_minutes=30,
            buffer_minutes=10,
            min_advance_minutes=30,
            max_advance_days=30,
            max_concurrent_demos=2,
            early_join_minutes=10,
            late_join_grace_minutes=30,
            holidays=[],
            reminder_24h_enabled=True,
            reminder_10m_enabled=True,
        )
        s.add(cfg)
        s.flush()
        if for_update:
            cfg = s.scalar(stmt)
            assert cfg is not None
    return cfg


def service_availability() -> dict:
    """Check whether instant AI demo service is currently available."""
    explicit = os.getenv("DEMO_SERVICE_AVAILABLE", "true").strip().lower() in {"1", "true", "yes"}
    has_livekit = bool(
        os.getenv("LIVEKIT_URL", "").strip()
        and os.getenv("LIVEKIT_API_KEY", "").strip()
        and os.getenv("LIVEKIT_API_SECRET", "").strip()
    )
    active_sessions = 0
    max_concurrent = 2
    if db.enabled():
        try:
            store.init_and_seed()
            with db.session_scope() as s:
                cfg = _ensure_config(s)
                max_concurrent = cfg.max_concurrent_demos
                active_sessions = s.scalar(
                    select(func.count()).select_from(DemoSession).where(
                        DemoSession.status.in_([SessionStatus.WAITING, SessionStatus.ACTIVE, SessionStatus.ESCALATED])
                    )
                ) or 0
        except Exception:
            pass
    available = explicit and has_livekit
    reason = None
    if not explicit:
        reason = "Live AI demo service is currently paused. You can schedule a demo for an upcoming slot."
    elif not has_livekit:
        reason = "Live video service is not configured right now. You can schedule a demo instead."
    return {
        "available": available,
        "reason": reason,
        "active_sessions": active_sessions,
        "max_concurrent_demos": max_concurrent,
    }


def _config_out(cfg: SchedulingConfig) -> dict:
    return {
        "id": str(cfg.id),
        "working_days": list(cfg.working_days or [0, 1, 2, 3, 4]),
        "work_start_time": cfg.work_start_time,
        "work_end_time": cfg.work_end_time,
        "timezone": cfg.timezone,
        "demo_duration_minutes": cfg.demo_duration_minutes,
        "buffer_minutes": cfg.buffer_minutes,
        "min_advance_minutes": cfg.min_advance_minutes,
        "max_advance_days": cfg.max_advance_days,
        "max_concurrent_demos": cfg.max_concurrent_demos,
        "early_join_minutes": cfg.early_join_minutes,
        "late_join_grace_minutes": cfg.late_join_grace_minutes,
        "holidays": list(cfg.holidays or []),
        "reminder_24h_enabled": bool(cfg.reminder_24h_enabled),
        "reminder_10m_enabled": bool(cfg.reminder_10m_enabled),
        "updated_at": cfg.updated_at.isoformat() if cfg.updated_at else None,
    }


def get_config() -> dict:
    store.init_and_seed()
    with db.session_scope() as s:
        return _config_out(_ensure_config(s))


def update_config(actor_id: str, fields: dict) -> dict:
    store.init_and_seed()
    with db.session_scope() as s:
        cfg = _ensure_config(s, for_update=True)
        if "working_days" in fields and fields["working_days"] is not None:
            days = sorted({int(d) for d in fields["working_days"] if 0 <= int(d) <= 6})
            if not days:
                raise SchedulingError("Select at least one working day")
            cfg.working_days = days
        if "timezone" in fields and fields["timezone"] is not None:
            _valid_tz(fields["timezone"])
            cfg.timezone = fields["timezone"].strip()
        start_str = fields.get("work_start_time", cfg.work_start_time)
        end_str = fields.get("work_end_time", cfg.work_end_time)
        if _parse_hhmm(start_str) >= _parse_hhmm(end_str):
            raise SchedulingError("Working end time must be after start time")
        cfg.work_start_time = start_str.strip()
        cfg.work_end_time = end_str.strip()

        int_bounds = {
            "demo_duration_minutes": (10, 180),
            "buffer_minutes": (0, 120),
            "min_advance_minutes": (0, 10080),
            "max_advance_days": (1, 365),
            "max_concurrent_demos": (1, 50),
            "early_join_minutes": (0, 60),
            "late_join_grace_minutes": (5, 240),
        }
        for key, (lo, hi) in int_bounds.items():
            if key in fields and fields[key] is not None:
                val = int(fields[key])
                if val < lo or val > hi:
                    raise SchedulingError(f"{key} must be between {lo} and {hi}")
                setattr(cfg, key, val)

        if "holidays" in fields and fields["holidays"] is not None:
            cleaned = sorted({_parse_date(d).isoformat() for d in fields["holidays"] if str(d).strip()})
            cfg.holidays = cleaned
        for bkey in ("reminder_24h_enabled", "reminder_10m_enabled"):
            if bkey in fields and fields[bkey] is not None:
                setattr(cfg, bkey, bool(fields[bkey]))

        s.add(AdminAuditLog(
            actor_id=uuid.UUID(actor_id),
            action="scheduling_config_updated",
            entity_type="scheduling_config",
            entity_id=cfg.id,
            detail={"timezone": cfg.timezone, "demo_duration_minutes": cfg.demo_duration_minutes},
        ))
        s.flush()
        return _config_out(cfg)


def list_blocks() -> list[dict]:
    store.init_and_seed()
    with db.session_scope() as s:
        rows = s.scalars(select(SchedulingBlock).order_by(SchedulingBlock.created_at.desc())).all()
        return [_block_out(r) for r in rows]


def _block_out(row: SchedulingBlock) -> dict:
    return {
        "id": str(row.id),
        "title": row.title,
        "block_date": row.block_date,
        "start_at": row.start_at.isoformat() if row.start_at else None,
        "end_at": row.end_at.isoformat() if row.end_at else None,
        "is_all_day": bool(row.is_all_day),
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


def create_block(
    actor_id: str,
    *,
    title: str,
    block_date: str | None = None,
    start_at: str | None = None,
    end_at: str | None = None,
    is_all_day: bool = False,
) -> dict:
    store.init_and_seed()
    bdate = _parse_date(block_date).isoformat() if block_date else None
    s_dt = datetime.fromisoformat(start_at) if start_at else None
    e_dt = datetime.fromisoformat(end_at) if end_at else None
    if s_dt and s_dt.tzinfo is None:
        s_dt = s_dt.replace(tzinfo=timezone.utc)
    if e_dt and e_dt.tzinfo is None:
        e_dt = e_dt.replace(tzinfo=timezone.utc)
    if is_all_day and not bdate:
        raise SchedulingError("block_date is required for all-day blocks")
    if not is_all_day:
        if s_dt is None or e_dt is None or s_dt >= e_dt:
            raise SchedulingError("Valid start_at and end_at are required for time-range blocks")
        bdate = bdate or s_dt.date().isoformat()
    with db.session_scope() as s:
        row = SchedulingBlock(
            title=(title or "Blocked period").strip()[:255],
            block_date=bdate,
            start_at=s_dt,
            end_at=e_dt,
            is_all_day=is_all_day,
            created_by=uuid.UUID(actor_id),
        )
        s.add(row)
        s.flush()
        return _block_out(row)


def delete_block(block_id: str) -> None:
    store.init_and_seed()
    try:
        bid = uuid.UUID(block_id)
    except ValueError:
        raise SchedulingError("Invalid block id", 404)
    with db.session_scope() as s:
        row = s.get(SchedulingBlock, bid)
        if row is None:
            raise SchedulingError("Block not found", 404)
        s.delete(row)


def _candidate_slots_for_config_day(
    cfg: SchedulingConfig,
    cfg_day: date,
    cfg_tz: ZoneInfo,
    holidays: set[str],
    blocks: list[SchedulingBlock],
) -> list[tuple[datetime, datetime]]:
    if cfg_day.weekday() not in set(cfg.working_days or [0, 1, 2, 3, 4]):
        return []
    day_iso = cfg_day.isoformat()
    if day_iso in holidays:
        return []
    if any(b.is_all_day and b.block_date == day_iso for b in blocks):
        return []

    w_start = _parse_hhmm(cfg.work_start_time)
    w_end = _parse_hhmm(cfg.work_end_time)
    cursor = datetime.combine(cfg_day, w_start, tzinfo=cfg_tz)
    limit = datetime.combine(cfg_day, w_end, tzinfo=cfg_tz)
    dur = timedelta(minutes=cfg.demo_duration_minutes)
    step = timedelta(minutes=cfg.demo_duration_minutes + cfg.buffer_minutes)
    slots: list[tuple[datetime, datetime]] = []

    while cursor + dur <= limit:
        slot_s = cursor.astimezone(timezone.utc)
        slot_e = (cursor + dur).astimezone(timezone.utc)
        blocked = any(
            (not b.is_all_day and b.start_at and b.end_at and b.start_at < slot_e and slot_s < b.end_at)
            for b in blocks
        )
        if not blocked:
            slots.append((slot_s, slot_e))
        cursor += step
    return slots


def _count_overlaps(
    s,
    cfg: SchedulingConfig,
    slot_start: datetime,
    slot_end: datetime,
    *,
    exclude_booking_id: uuid.UUID | None = None,
) -> int:
    buf = timedelta(minutes=cfg.buffer_minutes)
    win_s = slot_start - buf
    win_e = slot_end + buf
    stmt = select(func.count()).select_from(DemoBooking).where(
        DemoBooking.status.in_([BookingStatus.CONFIRMED, BookingStatus.IN_PROGRESS]),
        DemoBooking.scheduled_start_at < win_e,
        DemoBooking.scheduled_end_at > win_s,
    )
    if exclude_booking_id is not None:
        stmt = stmt.where(DemoBooking.id != exclude_booking_id)
    booking_count = s.scalar(stmt) or 0

    now = datetime.now(timezone.utc)
    if slot_start <= now + timedelta(minutes=cfg.demo_duration_minutes) and slot_end >= now:
        linked_session_ids = select(DemoBooking.demo_session_id).where(DemoBooking.demo_session_id.is_not(None))
        instant_active = s.scalar(
            select(func.count()).select_from(DemoSession).where(
                DemoSession.status.in_([SessionStatus.WAITING, SessionStatus.ACTIVE, SessionStatus.ESCALATED]),
                ~DemoSession.id.in_(linked_session_ids),
            )
        ) or 0
        booking_count += instant_active
    return int(booking_count)


def _compute_slots_for_customer_date(
    s,
    cfg: SchedulingConfig,
    target_date: date,
    customer_tz: ZoneInfo,
    *,
    exclude_booking_id: uuid.UUID | None = None,
) -> list[dict]:
    now = datetime.now(timezone.utc)
    min_start = now + timedelta(minutes=cfg.min_advance_minutes)
    max_start = now + timedelta(days=cfg.max_advance_days)
    cfg_tz = _valid_tz(cfg.timezone)
    holidays = {str(h).strip() for h in (cfg.holidays or []) if str(h).strip()}
    blocks = list(s.scalars(select(SchedulingBlock)).all())

    # Convert customer date range [00:00, 23:59:59] to config timezone days so timezone shifts never miss slots.
    cust_start = datetime.combine(target_date, dt_time(0, 0), tzinfo=customer_tz)
    cust_end = cust_start + timedelta(days=1)
    cfg_d0 = cust_start.astimezone(cfg_tz).date() - timedelta(days=1)
    cfg_d1 = cust_end.astimezone(cfg_tz).date() + timedelta(days=1)

    candidates: list[tuple[datetime, datetime]] = []
    d = cfg_d0
    while d <= cfg_d1:
        candidates.extend(_candidate_slots_for_config_day(cfg, d, cfg_tz, holidays, blocks))
        d += timedelta(days=1)

    out: list[dict] = []
    for slot_s, slot_e in sorted(candidates, key=lambda pair: pair[0]):
        local_s = slot_s.astimezone(customer_tz)
        local_e = slot_e.astimezone(customer_tz)
        if local_s.date() != target_date:
            continue
        if slot_s < min_start or slot_s > max_start:
            continue
        used = _count_overlaps(s, cfg, slot_start=slot_s, slot_end=slot_e, exclude_booking_id=exclude_booking_id)
        remaining = max(0, cfg.max_concurrent_demos - used)
        if remaining <= 0:
            continue
        out.append({
            "start_at": slot_s.isoformat(),
            "end_at": slot_e.isoformat(),
            "local_start": local_s.strftime("%H:%M"),
            "local_end": local_e.strftime("%H:%M"),
            "label": f"{local_s.strftime('%I:%M %p').lstrip('0')} – {local_e.strftime('%I:%M %p').lstrip('0')}",
            "duration_minutes": cfg.demo_duration_minutes,
            "remaining_capacity": remaining,
        })
    return out


def available_slots(date_str: str, timezone_name: str = "UTC") -> dict:
    store.init_and_seed()
    target_date = _parse_date(date_str)
    cust_tz = _valid_tz(timezone_name)
    with db.session_scope() as s:
        cfg = _ensure_config(s)
        slots = _compute_slots_for_customer_date(s, cfg, target_date, cust_tz)
        return {
            "date": target_date.isoformat(),
            "timezone": cust_tz.key,
            "demo_duration_minutes": cfg.demo_duration_minutes,
            "buffer_minutes": cfg.buffer_minutes,
            "min_advance_minutes": cfg.min_advance_minutes,
            "max_advance_days": cfg.max_advance_days,
            "slots": slots,
        }


def available_dates(timezone_name: str = "UTC") -> dict:
    store.init_and_seed()
    cust_tz = _valid_tz(timezone_name)
    now = datetime.now(timezone.utc)
    with db.session_scope() as s:
        cfg = _ensure_config(s)
        today_local = now.astimezone(cust_tz).date()
        dates_out: list[dict] = []
        for offset in range(cfg.max_advance_days + 1):
            d = today_local + timedelta(days=offset)
            slots = _compute_slots_for_customer_date(s, cfg, d, cust_tz)
            dates_out.append({
                "date": d.isoformat(),
                "available": len(slots) > 0,
                "slot_count": len(slots),
            })
        return {
            "timezone": cust_tz.key,
            "demo_duration_minutes": cfg.demo_duration_minutes,
            "min_advance_minutes": cfg.min_advance_minutes,
            "max_advance_days": cfg.max_advance_days,
            "working_days": list(cfg.working_days or [0, 1, 2, 3, 4]),
            "holidays": list(cfg.holidays or []),
            "dates": dates_out,
        }


def _resolve_booking_product(s, product_id: str | None, custom_url: str | None) -> tuple[Product | None, str | None, str]:
    pid = (product_id or "").strip()
    curl = (custom_url or "").strip()
    if pid:
        try:
            uid = uuid.UUID(pid)
        except ValueError:
            raise SchedulingError("Invalid product selection", 400)
        prod = s.get(Product, uid)
        if prod is None or prod.status != RecordStatus.ACTIVE.value:
            raise SchedulingError("Selected product was not found or is inactive", 404)
        return prod, None, prod.name

    if curl:
        if not curl.lower().startswith(("http://", "https://")):
            curl = "https://" + curl
        if os.getenv("ALLOW_UNREGISTERED_PRODUCT_URLS", "true").strip().lower() != "true":
            raise SchedulingError("Custom product URLs are disabled. Please select a registered product.", 400)
        if not is_public_http_url(curl):
            raise SchedulingError("Please enter a valid public product URL (http or https).", 400)
        from urllib.parse import urlparse
        host = (urlparse(curl).hostname or "").removeprefix("www.")
        name = host.split(".")[0].replace("-", " ").title() if host else "Custom Product"
        return None, curl, name

    raise SchedulingError("Please select a product or enter a valid product URL.", 400)


def _validate_slot_is_bookable(
    s,
    cfg: SchedulingConfig,
    start_at: datetime,
    cust_tz: ZoneInfo,
    *,
    exclude_booking_id: uuid.UUID | None = None,
) -> tuple[datetime, datetime]:
    if start_at.tzinfo is None:
        start_at = start_at.replace(tzinfo=timezone.utc)
    start_utc = start_at.astimezone(timezone.utc)
    local_date = start_utc.astimezone(cust_tz).date()
    matching = [
        sl for sl in _compute_slots_for_customer_date(
            s, cfg, local_date, cust_tz, exclude_booking_id=exclude_booking_id
        )
        if datetime.fromisoformat(sl["start_at"]) == start_utc
    ]
    if not matching:
        raise SchedulingError(
            "Selected time slot is unavailable or outside permitted booking hours.",
            409,
        )
    end_utc = start_utc + timedelta(minutes=cfg.demo_duration_minutes)
    return start_utc, end_utc


def create_booking(
    *,
    customer_name: str,
    customer_email: str,
    customer_timezone: str,
    scheduled_start_at: str,
    product_id: str | None = None,
    custom_product_url: str | None = None,
    company_name: str | None = None,
    phone_number: str | None = None,
    requirements: str | None = None,
    idempotency_key: str | None = None,
) -> dict:
    store.init_and_seed()
    name = (customer_name or "").strip()
    if not name or len(name) > 255:
        raise SchedulingError("Customer full name is required", 400)
    email = (customer_email or "").strip().lower()
    if not EMAIL_RE.match(email):
        raise SchedulingError("Please enter a valid email address", 400)
    cust_tz = _valid_tz(customer_timezone)
    try:
        parsed_start = datetime.fromisoformat((scheduled_start_at or "").strip())
    except ValueError:
        raise SchedulingError("Invalid scheduled start time", 400)
    if parsed_start.tzinfo is None:
        parsed_start = parsed_start.replace(tzinfo=cust_tz)

    idem = (idempotency_key or "").strip()[:128] or None
    booking_id_str = ""
    raw_token = ""
    email_payload: dict = {}

    with db.session_scope() as s:
        cfg = _ensure_config(s, for_update=True)
        if idem:
            existing_idem = s.scalar(select(DemoBooking).where(DemoBooking.idempotency_key == idem))
            if existing_idem is not None:
                raise SchedulingError(
                    f"This booking request was already submitted (reference {existing_idem.booking_ref}).",
                    409,
                )

        prod, custom_url, prod_name = _resolve_booking_product(s, product_id, custom_product_url)
        start_utc, end_utc = _validate_slot_is_bookable(s, cfg, parsed_start, cust_tz)

        dup_slot = s.scalar(
            select(DemoBooking).where(
                DemoBooking.customer_email == email,
                DemoBooking.scheduled_start_at == start_utc,
                DemoBooking.status.in_([BookingStatus.CONFIRMED, BookingStatus.IN_PROGRESS]),
            )
        )
        if dup_slot is not None:
            raise SchedulingError(
                f"You already have a confirmed booking for this time slot (reference {dup_slot.booking_ref}).",
                409,
            )

        raw_token, token_hash = _new_token()
        ref = _new_booking_ref(s)
        expires_at = end_utc + timedelta(minutes=cfg.late_join_grace_minutes)

        row = DemoBooking(
            booking_ref=ref,
            customer_name=name,
            customer_email=email,
            company_name=(company_name or "").strip()[:255] or None,
            phone_number=(phone_number or "").strip()[:40] or None,
            requirements=(requirements or "").strip()[:2000] or None,
            product_id=prod.id if prod else None,
            custom_product_url=custom_url,
            product_name_snapshot=prod_name,
            scheduled_start_at=start_utc,
            scheduled_end_at=end_utc,
            customer_timezone=cust_tz.key,
            duration_minutes=cfg.demo_duration_minutes,
            status=BookingStatus.CONFIRMED,
            access_token_hash=token_hash,
            access_token_expires_at=expires_at,
            email_status=EmailDeliveryStatus.PENDING,
            reschedule_history=[],
            idempotency_key=idem,
        )
        s.add(row)
        s.flush()
        booking_id_str = str(row.id)
        email_payload = {
            "to_email": row.customer_email,
            "customer_name": row.customer_name,
            "product_name": row.product_name_snapshot,
            "booking_ref": row.booking_ref,
            "scheduled_start_at": row.scheduled_start_at,
            "customer_timezone": row.customer_timezone,
            "duration_minutes": row.duration_minutes,
            "raw_token": raw_token,
        }

    # Send email outside DB transaction; booking remains saved even if SMTP fails.
    email_err = ""
    email_ok = False
    try:
        email_service.send_booking_confirmation(**email_payload)
        email_ok = True
    except Exception as exc:
        email_err = str(exc)[:500]

    with db.session_scope() as s:
        row = s.get(DemoBooking, uuid.UUID(booking_id_str))
        assert row is not None
        row.email_attempts = (row.email_attempts or 0) + 1
        if email_ok:
            row.email_status = EmailDeliveryStatus.SENT
            row.email_sent_at = datetime.now(timezone.utc)
            row.email_error = None
        else:
            row.email_status = EmailDeliveryStatus.FAILED
            row.email_error = email_err
        s.flush()
        out = _public_booking_out(row)
        out["access_token"] = raw_token
        out["join_path"] = f"/demo/join/{raw_token}"
        out["reschedule_path"] = f"/demo/reschedule/{raw_token}"
        out["cancel_path"] = f"/demo/cancel/{raw_token}"
        return out


def _find_by_raw_token(s, raw_token: str, *, for_update: bool = False) -> DemoBooking | None:
    cleaned = (raw_token or "").strip()
    if not cleaned:
        return None
    h = _hash_token(cleaned)
    stmt = select(DemoBooking).where(
        or_(
            DemoBooking.access_token_hash == h,
            DemoBooking.reminder_24h_token_hash == h,
            DemoBooking.reminder_10m_token_hash == h,
        )
    )
    if for_update:
        stmt = stmt.with_for_update()
    return s.scalar(stmt)


def _join_state_for_booking(booking: DemoBooking, cfg: SchedulingConfig, now: datetime) -> dict:
    if booking.status == BookingStatus.CANCELLED or booking.access_token_revoked_at is not None:
        return {
            "join_state": "CANCELLED",
            "can_join": False,
            "can_reschedule": False,
            "can_cancel": False,
            "seconds_until_join_window": 0,
            "message": "This demo booking has been cancelled.",
        }
    if booking.status == BookingStatus.COMPLETED:
        return {
            "join_state": "COMPLETED",
            "can_join": False,
            "can_reschedule": False,
            "can_cancel": False,
            "seconds_until_join_window": 0,
            "message": "This scheduled demo has already been completed.",
        }
    if booking.status == BookingStatus.NO_SHOW or now > booking.access_token_expires_at:
        return {
            "join_state": "EXPIRED",
            "can_join": False,
            "can_reschedule": True,
            "can_cancel": False,
            "seconds_until_join_window": 0,
            "message": "This scheduled demo window has expired. You can reschedule for a new time.",
        }
    join_opens_at = booking.scheduled_start_at - timedelta(minutes=cfg.early_join_minutes)
    if now < join_opens_at:
        secs = max(1, int((join_opens_at - now).total_seconds()))
        return {
            "join_state": "TOO_EARLY",
            "can_join": False,
            "can_reschedule": booking.status == BookingStatus.CONFIRMED,
            "can_cancel": booking.status == BookingStatus.CONFIRMED,
            "seconds_until_join_window": secs,
            "join_opens_at": join_opens_at.isoformat(),
            "message": f"Your demo room opens {cfg.early_join_minutes} minutes before the scheduled start time.",
        }
    if booking.status == BookingStatus.IN_PROGRESS:
        return {
            "join_state": "IN_PROGRESS",
            "can_join": True,
            "can_reschedule": False,
            "can_cancel": False,
            "seconds_until_join_window": 0,
            "message": "Your live demo is ready. Click Join Demo to enter the room.",
        }
    return {
        "join_state": "READY",
        "can_join": True,
        "can_reschedule": True,
        "can_cancel": True,
        "seconds_until_join_window": 0,
        "message": "Your demo room is open. Click Join Demo to start.",
    }


def validate_access_token(raw_token: str) -> dict:
    store.init_and_seed()
    now = datetime.now(timezone.utc)
    with db.session_scope() as s:
        cfg = _ensure_config(s)
        booking = _find_by_raw_token(s, raw_token, for_update=True)
        if booking is None:
            raise SchedulingError("This demo access link is invalid.", 404)
        if booking.status == BookingStatus.CONFIRMED and now > booking.access_token_expires_at:
            booking.status = BookingStatus.NO_SHOW
        state = _join_state_for_booking(booking, cfg, now)
        out = _public_booking_out(booking)
        out.update(state)
        out["early_join_minutes"] = cfg.early_join_minutes
        return out


def activate_scheduled_demo(raw_token: str) -> dict:
    """Atomically and idempotently activate a scheduled demo session and issue a LiveKit token."""
    from . import calls

    store.init_and_seed()
    now = datetime.now(timezone.utc)
    svc = service_availability()
    if not svc["available"]:
        raise SchedulingError(
            svc["reason"] or "Demo service is temporarily unavailable. Your booking has been preserved.",
            503,
        )

    with db.session_scope() as s:
        cfg = _ensure_config(s)
        booking = _find_by_raw_token(s, raw_token, for_update=True)
        if booking is None:
            raise SchedulingError("This demo access link is invalid.", 404)
        if booking.status == BookingStatus.CANCELLED or booking.access_token_revoked_at is not None:
            raise SchedulingError("This booking has been cancelled.", 409)
        if booking.status == BookingStatus.COMPLETED:
            raise SchedulingError("This scheduled demo has already ended.", 409)
        if booking.status == BookingStatus.CONFIRMED and now > booking.access_token_expires_at:
            booking.status = BookingStatus.NO_SHOW
            s.flush()
            raise SchedulingError("This booking has expired. Please reschedule for a new time slot.", 410)
        if booking.status == BookingStatus.NO_SHOW:
            raise SchedulingError("This booking has expired. Please reschedule for a new time slot.", 410)

        join_opens_at = booking.scheduled_start_at - timedelta(minutes=cfg.early_join_minutes)
        if now < join_opens_at:
            raise SchedulingError(
                f"Too early to join. Your demo room opens {cfg.early_join_minutes} minutes before the scheduled time.",
                409,
            )

        # Idempotent reuse when already activated (refreshes or double-clicks never create a second LiveKit room).
        if booking.demo_session_id is not None:
            existing_demo = s.get(DemoSession, booking.demo_session_id)
            if existing_demo is not None and existing_demo.status not in {
                SessionStatus.ENDED, SessionStatus.COMPLETED, SessionStatus.FAILED
            }:
                prod = s.get(Product, existing_demo.product_id) if existing_demo.product_id else None
                meta = {
                    "role": "prospect",
                    "name": booking.customer_name,
                    "email": booking.customer_email,
                    "company": booking.company_name or "",
                    "interest": booking.requirements or "",
                    "product_url": booking.custom_product_url or "",
                    "product_name": prod.name if prod else booking.product_name_snapshot,
                }
                if prod:
                    meta["product_slug"] = prod.slug
                    meta["product_id"] = str(prod.id)
                token = calls.issue_livekit_token(
                    existing_demo.room_name,
                    f"prospect-{secrets.token_hex(3)}",
                    booking.customer_name or "Guest",
                    meta,
                )
                return {
                    "session_id": str(existing_demo.id),
                    "room": existing_demo.room_name,
                    "token": token,
                    "url": os.getenv("LIVEKIT_URL"),
                    "guest_token": existing_demo.guest_token,
                    "product_name": prod.name if prod else booking.product_name_snapshot,
                    "booking_ref": booking.booking_ref,
                    "already_active": True,
                }
            if existing_demo is not None:
                booking.status = BookingStatus.COMPLETED
                booking.completed_at = existing_demo.ended_at or now
                raise SchedulingError("This scheduled demo has already ended.", 409)

        # First-time activation: create ONE DemoSession using the exact existing lifecycle.
        room = f"demo-{secrets.token_hex(4)}"
        guest_token = secrets.token_urlsafe(24)
        prod = s.get(Product, booking.product_id) if booking.product_id else None
        if prod and prod.status != RecordStatus.ACTIVE.value:
            prod = None
        demo = DemoSession(
            product_id=prod.id if prod else None,
            room_name=room,
            prospect_name=booking.customer_name or "Guest",
            prospect_email=booking.customer_email,
            guest_token=guest_token,
            mode=store.SessionMode.AI_ONLY,
            status=SessionStatus.WAITING,
            transcript=[],
        )
        s.add(demo)
        s.flush()

        booking.demo_session_id = demo.id
        booking.status = BookingStatus.IN_PROGRESS
        booking.activated_at = now
        s.flush()

        meta = {
            "role": "prospect",
            "name": booking.customer_name,
            "email": booking.customer_email,
            "company": booking.company_name or "",
            "interest": booking.requirements or "",
            "product_url": booking.custom_product_url or "",
            "product_name": prod.name if prod else booking.product_name_snapshot,
        }
        if prod:
            meta["product_slug"] = prod.slug
            meta["product_id"] = str(prod.id)

        token = calls.issue_livekit_token(
            room,
            f"prospect-{secrets.token_hex(3)}",
            booking.customer_name or "Guest",
            meta,
        )
        return {
            "session_id": str(demo.id),
            "room": room,
            "token": token,
            "url": os.getenv("LIVEKIT_URL"),
            "guest_token": guest_token,
            "product_name": prod.name if prod else booking.product_name_snapshot,
            "booking_ref": booking.booking_ref,
            "already_active": False,
        }


def reschedule_by_token(
    raw_token: str,
    *,
    new_start_at: str,
    new_timezone: str | None = None,
) -> dict:
    store.init_and_seed()
    now = datetime.now(timezone.utc)
    new_raw = ""
    email_payload: dict = {}
    booking_id_str = ""

    with db.session_scope() as s:
        cfg = _ensure_config(s, for_update=True)
        booking = _find_by_raw_token(s, raw_token, for_update=True)
        if booking is None:
            raise SchedulingError("This booking link is invalid.", 404)
        if booking.status == BookingStatus.CANCELLED or booking.access_token_revoked_at is not None:
            raise SchedulingError("Cancelled bookings cannot be rescheduled.", 409)
        if booking.status in {BookingStatus.IN_PROGRESS, BookingStatus.COMPLETED}:
            raise SchedulingError("This demo has already started or completed.", 409)

        cust_tz = _valid_tz(new_timezone or booking.customer_timezone)
        try:
            parsed = datetime.fromisoformat((new_start_at or "").strip())
        except ValueError:
            raise SchedulingError("Invalid new start time", 400)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=cust_tz)

        start_utc, end_utc = _validate_slot_is_bookable(
            s, cfg, parsed, cust_tz, exclude_booking_id=booking.id
        )
        new_raw, new_hash = _new_token()
        history = list(booking.reschedule_history or [])
        history.append({
            "from_start": booking.scheduled_start_at.isoformat(),
            "to_start": start_utc.isoformat(),
            "at": now.isoformat(),
            "by": "CUSTOMER",
        })
        booking.reschedule_history = history
        booking.scheduled_start_at = start_utc
        booking.scheduled_end_at = end_utc
        booking.customer_timezone = cust_tz.key
        booking.duration_minutes = cfg.demo_duration_minutes
        booking.status = BookingStatus.CONFIRMED
        booking.access_token_hash = new_hash
        booking.reminder_24h_token_hash = None
        booking.reminder_10m_token_hash = None
        booking.access_token_expires_at = end_utc + timedelta(minutes=cfg.late_join_grace_minutes)
        booking.reminder_24h_sent_at = None
        booking.reminder_10m_sent_at = None
        booking.email_status = EmailDeliveryStatus.PENDING
        s.flush()
        booking_id_str = str(booking.id)
        email_payload = {
            "to_email": booking.customer_email,
            "customer_name": booking.customer_name,
            "product_name": booking.product_name_snapshot,
            "booking_ref": booking.booking_ref,
            "scheduled_start_at": booking.scheduled_start_at,
            "customer_timezone": booking.customer_timezone,
            "duration_minutes": booking.duration_minutes,
            "raw_token": new_raw,
            "rescheduled": True,
        }

    email_ok = False
    email_err = ""
    try:
        email_service.send_booking_confirmation(**email_payload)
        email_ok = True
    except Exception as exc:
        email_err = str(exc)[:500]

    with db.session_scope() as s:
        booking = s.get(DemoBooking, uuid.UUID(booking_id_str))
        assert booking is not None
        booking.email_attempts = (booking.email_attempts or 0) + 1
        if email_ok:
            booking.email_status = EmailDeliveryStatus.SENT
            booking.email_sent_at = datetime.now(timezone.utc)
            booking.email_error = None
        else:
            booking.email_status = EmailDeliveryStatus.FAILED
            booking.email_error = email_err
        s.flush()
        out = _public_booking_out(booking)
        out["access_token"] = new_raw
        out["join_path"] = f"/demo/join/{new_raw}"
        out["reschedule_path"] = f"/demo/reschedule/{new_raw}"
        out["cancel_path"] = f"/demo/cancel/{new_raw}"
        return out


def cancel_by_token(raw_token: str, reason: str = "") -> dict:
    store.init_and_seed()
    now = datetime.now(timezone.utc)
    cleaned_reason = (reason or "").strip()[:500]
    email_payload: dict | None = None

    with db.session_scope() as s:
        booking = _find_by_raw_token(s, raw_token, for_update=True)
        if booking is None:
            raise SchedulingError("This booking link is invalid.", 404)
        if booking.status == BookingStatus.CANCELLED:
            out = _public_booking_out(booking)
            out["already_cancelled"] = True
            return out
        if booking.status in {BookingStatus.IN_PROGRESS, BookingStatus.COMPLETED}:
            raise SchedulingError("A demo that is in progress or completed cannot be cancelled here.", 409)

        booking.status = BookingStatus.CANCELLED
        booking.cancelled_at = now
        booking.cancellation_reason = cleaned_reason or "Cancelled by customer"
        booking.access_token_revoked_at = now
        booking.reminder_24h_token_hash = None
        booking.reminder_10m_token_hash = None
        s.flush()
        email_payload = {
            "to_email": booking.customer_email,
            "customer_name": booking.customer_name,
            "product_name": booking.product_name_snapshot,
            "booking_ref": booking.booking_ref,
            "scheduled_start_at": booking.scheduled_start_at,
            "customer_timezone": booking.customer_timezone,
            "duration_minutes": booking.duration_minutes,
            "reason": cleaned_reason,
        }
        out = _public_booking_out(booking)
        out["already_cancelled"] = False

    if email_payload:
        try:
            email_service.send_booking_cancellation(**email_payload)
        except Exception as exc:
            log.warning("cancellation email failed for %s: %s", email_payload["booking_ref"], exc)
    return out


# ---------------- Admin management ----------------

def admin_list_bookings(
    *,
    search: str = "",
    status: str = "",
    date_filter: str = "",
) -> dict:
    store.init_and_seed()
    now = datetime.now(timezone.utc)
    with db.session_scope() as s:
        _expire_noshows_in_tx(s, now)
        all_rows = s.scalars(select(DemoBooking).order_by(DemoBooking.scheduled_start_at.desc())).all()
        overview = {
            "total": len(all_rows),
            "upcoming": sum(1 for b in all_rows if b.status == BookingStatus.CONFIRMED and b.scheduled_start_at >= now),
            "in_progress": sum(1 for b in all_rows if b.status == BookingStatus.IN_PROGRESS),
            "completed": sum(1 for b in all_rows if b.status == BookingStatus.COMPLETED),
            "cancelled": sum(1 for b in all_rows if b.status == BookingStatus.CANCELLED),
            "no_show": sum(1 for b in all_rows if b.status == BookingStatus.NO_SHOW),
        }

        q = search.strip().lower()
        st = status.strip().upper()
        d_filt = date_filter.strip()
        filtered: list[dict] = []
        for b in all_rows:
            if st and b.status.value != st:
                continue
            if d_filt:
                try:
                    tz = ZoneInfo(b.customer_timezone or "UTC")
                except Exception:
                    tz = timezone.utc
                if b.scheduled_start_at.astimezone(tz).date().isoformat() != d_filt:
                    continue
            if q:
                hay = f"{b.booking_ref} {b.customer_name} {b.customer_email} {b.product_name_snapshot} {b.company_name or ''}".lower()
                if q not in hay:
                    continue
            filtered.append(_admin_booking_out(b))

        return {"overview": overview, "bookings": filtered}


def admin_get_booking(booking_id: str) -> dict:
    store.init_and_seed()
    try:
        bid = uuid.UUID(booking_id)
    except ValueError:
        raise SchedulingError("Invalid booking id", 404)
    with db.session_scope() as s:
        b = s.get(DemoBooking, bid)
        if b is None:
            raise SchedulingError("Booking not found", 404)
        return _admin_booking_out(b)


def admin_cancel_booking(actor_id: str, booking_id: str, reason: str = "") -> dict:
    store.init_and_seed()
    try:
        bid = uuid.UUID(booking_id)
    except ValueError:
        raise SchedulingError("Invalid booking id", 404)
    now = datetime.now(timezone.utc)
    cleaned = (reason or "").strip()[:500] or "Cancelled by administrator"
    email_payload: dict | None = None
    with db.session_scope() as s:
        b = s.scalar(select(DemoBooking).where(DemoBooking.id == bid).with_for_update())
        if b is None:
            raise SchedulingError("Booking not found", 404)
        if b.status in {BookingStatus.COMPLETED, BookingStatus.IN_PROGRESS}:
            raise SchedulingError("Cannot cancel an in-progress or completed demo", 409)
        if b.status != BookingStatus.CANCELLED:
            b.status = BookingStatus.CANCELLED
            b.cancelled_at = now
            b.cancellation_reason = cleaned
            b.access_token_revoked_at = now
            b.reminder_24h_token_hash = None
            b.reminder_10m_token_hash = None
            s.add(AdminAuditLog(
                actor_id=uuid.UUID(actor_id),
                action="booking_cancelled",
                entity_type="demo_booking",
                entity_id=b.id,
                detail={"booking_ref": b.booking_ref, "reason": cleaned},
            ))
            email_payload = {
                "to_email": b.customer_email,
                "customer_name": b.customer_name,
                "product_name": b.product_name_snapshot,
                "booking_ref": b.booking_ref,
                "scheduled_start_at": b.scheduled_start_at,
                "customer_timezone": b.customer_timezone,
                "duration_minutes": b.duration_minutes,
                "reason": cleaned,
            }
        out = _admin_booking_out(b)
    if email_payload:
        try:
            email_service.send_booking_cancellation(**email_payload)
        except Exception as exc:
            log.warning("admin cancellation email failed for %s: %s", email_payload["booking_ref"], exc)
    return out


def admin_reschedule_booking(
    actor_id: str,
    booking_id: str,
    *,
    new_start_at: str,
    new_timezone: str | None = None,
) -> dict:
    store.init_and_seed()
    try:
        bid = uuid.UUID(booking_id)
    except ValueError:
        raise SchedulingError("Invalid booking id", 404)
    now = datetime.now(timezone.utc)
    new_raw = ""
    email_payload: dict = {}

    with db.session_scope() as s:
        cfg = _ensure_config(s, for_update=True)
        b = s.scalar(select(DemoBooking).where(DemoBooking.id == bid).with_for_update())
        if b is None:
            raise SchedulingError("Booking not found", 404)
        if b.status in {BookingStatus.CANCELLED, BookingStatus.IN_PROGRESS, BookingStatus.COMPLETED}:
            raise SchedulingError(f"Cannot reschedule a {b.status.value.lower()} booking", 409)
        cust_tz = _valid_tz(new_timezone or b.customer_timezone)
        parsed = datetime.fromisoformat(new_start_at.strip())
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=cust_tz)
        start_utc, end_utc = _validate_slot_is_bookable(s, cfg, parsed, cust_tz, exclude_booking_id=b.id)
        new_raw, new_hash = _new_token()
        history = list(b.reschedule_history or [])
        history.append({
            "from_start": b.scheduled_start_at.isoformat(),
            "to_start": start_utc.isoformat(),
            "at": now.isoformat(),
            "by": "ADMIN",
        })
        b.reschedule_history = history
        b.scheduled_start_at = start_utc
        b.scheduled_end_at = end_utc
        b.customer_timezone = cust_tz.key
        b.duration_minutes = cfg.demo_duration_minutes
        b.status = BookingStatus.CONFIRMED
        b.access_token_hash = new_hash
        b.reminder_24h_token_hash = None
        b.reminder_10m_token_hash = None
        b.access_token_expires_at = end_utc + timedelta(minutes=cfg.late_join_grace_minutes)
        b.reminder_24h_sent_at = None
        b.reminder_10m_sent_at = None
        b.email_status = EmailDeliveryStatus.PENDING
        s.add(AdminAuditLog(
            actor_id=uuid.UUID(actor_id),
            action="booking_rescheduled",
            entity_type="demo_booking",
            entity_id=b.id,
            detail={"booking_ref": b.booking_ref, "to": start_utc.isoformat()},
        ))
        email_payload = {
            "to_email": b.customer_email,
            "customer_name": b.customer_name,
            "product_name": b.product_name_snapshot,
            "booking_ref": b.booking_ref,
            "scheduled_start_at": b.scheduled_start_at,
            "customer_timezone": b.customer_timezone,
            "duration_minutes": b.duration_minutes,
            "raw_token": new_raw,
            "rescheduled": True,
        }

    email_ok = False
    email_err = ""
    try:
        email_service.send_booking_confirmation(**email_payload)
        email_ok = True
    except Exception as exc:
        email_err = str(exc)[:500]

    with db.session_scope() as s:
        b = s.get(DemoBooking, bid)
        assert b is not None
        b.email_attempts = (b.email_attempts or 0) + 1
        if email_ok:
            b.email_status = EmailDeliveryStatus.SENT
            b.email_sent_at = datetime.now(timezone.utc)
            b.email_error = None
        else:
            b.email_status = EmailDeliveryStatus.FAILED
            b.email_error = email_err
        return _admin_booking_out(b)


def admin_update_status(actor_id: str, booking_id: str, new_status: str) -> dict:
    store.init_and_seed()
    try:
        bid = uuid.UUID(booking_id)
        target_st = BookingStatus(new_status.strip().upper())
    except ValueError:
        raise SchedulingError("Invalid booking id or status", 400)
    with db.session_scope() as s:
        b = s.scalar(select(DemoBooking).where(DemoBooking.id == bid).with_for_update())
        if b is None:
            raise SchedulingError("Booking not found", 404)
        b.status = target_st
        if target_st == BookingStatus.CANCELLED:
            b.cancelled_at = b.cancelled_at or datetime.now(timezone.utc)
            b.access_token_revoked_at = b.access_token_revoked_at or datetime.now(timezone.utc)
        elif target_st == BookingStatus.COMPLETED:
            b.completed_at = b.completed_at or datetime.now(timezone.utc)
        s.add(AdminAuditLog(
            actor_id=uuid.UUID(actor_id),
            action="booking_status_updated",
            entity_type="demo_booking",
            entity_id=b.id,
            detail={"booking_ref": b.booking_ref, "status": target_st.value},
        ))
        return _admin_booking_out(b)


def admin_retry_email(actor_id: str, booking_id: str) -> dict:
    """Retry failed confirmation email without sending duplicates for already-SENT bookings."""
    store.init_and_seed()
    try:
        bid = uuid.UUID(booking_id)
    except ValueError:
        raise SchedulingError("Invalid booking id", 404)

    email_payload: dict | None = None
    with db.session_scope() as s:
        b = s.scalar(select(DemoBooking).where(DemoBooking.id == bid).with_for_update())
        if b is None:
            raise SchedulingError("Booking not found", 404)
        if b.status == BookingStatus.CANCELLED:
            raise SchedulingError("Cannot send confirmation for a cancelled booking", 409)
        if b.email_status == EmailDeliveryStatus.SENT:
            out = _admin_booking_out(b)
            out["already_sent"] = True
            return out

        # Rotate token on retry so the customer receives a valid link while keeping only its hash in DB.
        new_raw, new_hash = _new_token()
        b.access_token_hash = new_hash
        b.email_status = EmailDeliveryStatus.PENDING
        b.email_error = None
        email_payload = {
            "to_email": b.customer_email,
            "customer_name": b.customer_name,
            "product_name": b.product_name_snapshot,
            "booking_ref": b.booking_ref,
            "scheduled_start_at": b.scheduled_start_at,
            "customer_timezone": b.customer_timezone,
            "duration_minutes": b.duration_minutes,
            "raw_token": new_raw,
            "rescheduled": bool(b.reschedule_history),
        }
        s.add(AdminAuditLog(
            actor_id=uuid.UUID(actor_id),
            action="booking_email_retried",
            entity_type="demo_booking",
            entity_id=b.id,
            detail={"booking_ref": b.booking_ref},
        ))

    assert email_payload is not None
    email_ok = False
    email_err = ""
    try:
        email_service.send_booking_confirmation(**email_payload)
        email_ok = True
    except Exception as exc:
        email_err = str(exc)[:500]

    with db.session_scope() as s:
        b = s.get(DemoBooking, bid)
        assert b is not None
        b.email_attempts = (b.email_attempts or 0) + 1
        if email_ok:
            b.email_status = EmailDeliveryStatus.SENT
            b.email_sent_at = datetime.now(timezone.utc)
            b.email_error = None
        else:
            b.email_status = EmailDeliveryStatus.FAILED
            b.email_error = email_err
        out = _admin_booking_out(b)
        out["already_sent"] = False
        return out


# ---------------- Reminders & No-show background processing ----------------

def _expire_noshows_in_tx(s, now: datetime) -> int:
    rows = s.scalars(
        select(DemoBooking).where(
            DemoBooking.status == BookingStatus.CONFIRMED,
            DemoBooking.access_token_expires_at < now,
        )
    ).all()
    for row in rows:
        row.status = BookingStatus.NO_SHOW
    return len(rows)


def process_due_reminders_and_noshows() -> dict:
    """Process 24h & 10m booking reminders and expire overdue CONFIRMED bookings as NO_SHOW."""
    if not db.enabled():
        return {"noshows": 0, "sent_24h": 0, "sent_10m": 0}
    store.init_and_seed()
    now = datetime.now(timezone.utc)
    noshows = 0
    jobs: list[dict] = []

    with db.session_scope() as s:
        cfg = _ensure_config(s)
        noshows = _expire_noshows_in_tx(s, now)

        confirmed = s.scalars(
            select(DemoBooking)
            .where(
                DemoBooking.status == BookingStatus.CONFIRMED,
                DemoBooking.access_token_revoked_at.is_(None),
                DemoBooking.scheduled_start_at > now,
            )
            .with_for_update(skip_locked=True)
        ).all()

        for b in confirmed:
            remaining_secs = (b.scheduled_start_at - now).total_seconds()
            if cfg.reminder_10m_enabled and b.reminder_10m_sent_at is None and 0 < remaining_secs <= 10 * 60:
                raw_r, hash_r = _new_token()
                b.reminder_10m_token_hash = hash_r
                b.reminder_10m_sent_at = now
                jobs.append({
                    "kind": "10m",
                    "booking_id": str(b.id),
                    "window_label": "10 Minutes",
                    "to_email": b.customer_email,
                    "customer_name": b.customer_name,
                    "product_name": b.product_name_snapshot,
                    "booking_ref": b.booking_ref,
                    "scheduled_start_at": b.scheduled_start_at,
                    "customer_timezone": b.customer_timezone,
                    "duration_minutes": b.duration_minutes,
                    "raw_token": raw_r,
                })
            elif (
                cfg.reminder_24h_enabled
                and b.reminder_24h_sent_at is None
                and 10 * 60 < remaining_secs <= 24 * 3600
            ):
                raw_r, hash_r = _new_token()
                b.reminder_24h_token_hash = hash_r
                b.reminder_24h_sent_at = now
                jobs.append({
                    "kind": "24h",
                    "booking_id": str(b.id),
                    "window_label": "24 Hours",
                    "to_email": b.customer_email,
                    "customer_name": b.customer_name,
                    "product_name": b.product_name_snapshot,
                    "booking_ref": b.booking_ref,
                    "scheduled_start_at": b.scheduled_start_at,
                    "customer_timezone": b.customer_timezone,
                    "duration_minutes": b.duration_minutes,
                    "raw_token": raw_r,
                })

    sent_24h = 0
    sent_10m = 0
    for job in jobs:
        try:
            email_service.send_booking_reminder(
                to_email=job["to_email"],
                customer_name=job["customer_name"],
                product_name=job["product_name"],
                booking_ref=job["booking_ref"],
                scheduled_start_at=job["scheduled_start_at"],
                customer_timezone=job["customer_timezone"],
                duration_minutes=job["duration_minutes"],
                raw_token=job["raw_token"],
                window_label=job["window_label"],
            )
            if job["kind"] == "24h":
                sent_24h += 1
            else:
                sent_10m += 1
        except Exception as exc:
            # Clear sent_at so reminder remains retryable on next sweep.
            with db.session_scope() as s:
                b = s.get(DemoBooking, uuid.UUID(job["booking_id"]))
                if b:
                    if job["kind"] == "24h":
                        b.reminder_24h_sent_at = None
                    else:
                        b.reminder_10m_sent_at = None
                    b.reminder_last_error = str(exc)[:500]

    return {"noshows": noshows, "sent_24h": sent_24h, "sent_10m": sent_10m}


def _public_booking_out(b: DemoBooking) -> dict:
    return {
        "booking_ref": b.booking_ref,
        "customer_name": b.customer_name,
        "company_name": b.company_name,
        "product_id": str(b.product_id) if b.product_id else None,
        "product_name": b.product_name_snapshot,
        "custom_product_url": b.custom_product_url,
        "scheduled_start_at": b.scheduled_start_at.isoformat(),
        "scheduled_end_at": b.scheduled_end_at.isoformat(),
        "customer_timezone": b.customer_timezone,
        "duration_minutes": b.duration_minutes,
        "status": b.status.value,
        "email_status": b.email_status.value,
        "created_at": b.created_at.isoformat() if b.created_at else None,
    }


def _admin_booking_out(b: DemoBooking) -> dict:
    out = _public_booking_out(b)
    out.update({
        "id": str(b.id),
        "customer_email": b.customer_email,
        "phone_number": b.phone_number,
        "requirements": b.requirements,
        "email_error": b.email_error,
        "email_sent_at": b.email_sent_at.isoformat() if b.email_sent_at else None,
        "email_attempts": b.email_attempts,
        "reminder_24h_sent_at": b.reminder_24h_sent_at.isoformat() if b.reminder_24h_sent_at else None,
        "reminder_10m_sent_at": b.reminder_10m_sent_at.isoformat() if b.reminder_10m_sent_at else None,
        "reminder_last_error": b.reminder_last_error,
        "demo_session_id": str(b.demo_session_id) if b.demo_session_id else None,
        "activated_at": b.activated_at.isoformat() if b.activated_at else None,
        "completed_at": b.completed_at.isoformat() if b.completed_at else None,
        "cancelled_at": b.cancelled_at.isoformat() if b.cancelled_at else None,
        "cancellation_reason": b.cancellation_reason,
        "reschedule_history": b.reschedule_history or [],
    })
    return out
