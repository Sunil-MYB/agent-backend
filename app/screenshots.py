"""Screenshot sanitization, privacy masking helpers, and private storage persistence."""
from __future__ import annotations

import hashlib
import logging
import re
import uuid
from datetime import datetime, timezone
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from sqlalchemy import select

from . import db, storage
from .models import DemoSession, MeetingScreenshot

log = logging.getLogger("metamate.screenshots")

VALID_CATEGORIES = {
    "PRODUCT_OVERVIEW",
    "DASHBOARD",
    "FEATURE_DEMO",
    "WORKFLOW",
    "CUSTOMER_QUESTION",
    "SUPPORT_EXPLANATION",
    "FINAL_RESULT",
}

_SENSITIVE_QUERY_KEYS = re.compile(
    r"(token|secret|key|pass|pwd|auth|session|sid|code|sig|signature|cred|jwt|bearer|otp|pin)",
    re.I,
)

# Temporarily blur/mask sensitive input fields while taking Playwright evidence screenshots.
MASK_SENSITIVE_JS = """
() => {
  const masked = [];
  const sensitiveRe = /(pass(word)?|secret|token|otp|pin|api[-_]?key|auth|ssn|cvv|card)/i;
  for (const el of document.querySelectorAll('input, textarea')) {
    const type = (el.getAttribute('type') || '').toLowerCase();
    const hint = [
      el.getAttribute('name') || '',
      el.getAttribute('id') || '',
      el.getAttribute('autocomplete') || '',
      el.getAttribute('aria-label') || '',
      el.getAttribute('placeholder') || '',
    ].join(' ');
    if (type === 'password' || sensitiveRe.test(hint)) {
      masked.push({
        el,
        filter: el.style.filter,
        webkitTextSecurity: el.style.webkitTextSecurity || '',
        value: el.value,
      });
      el.style.filter = 'blur(8px)';
      if (el.value && type !== 'password') {
        el.setAttribute('data-mm-orig-val', el.value);
        el.value = '••••••••';
      }
    }
  }
  return masked.length;
}
"""

UNMASK_SENSITIVE_JS = """
() => {
  for (const el of document.querySelectorAll('input, textarea')) {
    if (el.hasAttribute('data-mm-orig-val')) {
      el.value = el.getAttribute('data-mm-orig-val') || '';
      el.removeAttribute('data-mm-orig-val');
    }
    if (el.style.filter === 'blur(8px)') {
      el.style.filter = '';
    }
  }
}
"""


def sanitize_url(raw_url: str) -> str:
    """Strip URL fragments and redact sensitive query parameters before saving metadata."""
    if not raw_url:
        return ""
    try:
        parsed = urlparse(raw_url.strip())
        if not parsed.scheme or not parsed.netloc:
            return raw_url.split("?")[0].split("#")[0][:500]
        clean_params: list[tuple[str, str]] = []
        for k, v in parse_qsl(parsed.query, keep_blank_values=True):
            if _SENSITIVE_QUERY_KEYS.search(k):
                clean_params.append((k, "REDACTED"))
            else:
                clean_params.append((k, v[:80]))
        rebuilt = urlunparse((
            parsed.scheme,
            parsed.netloc,
            parsed.path or "/",
            parsed.params,
            urlencode(clean_params),
            "",
        ))
        return rebuilt[:1000]
    except Exception:
        return raw_url.split("?")[0].split("#")[0][:500]


def infer_feature_and_category(
    page_title: str,
    page_url: str,
    action_label: str = "",
    category: str | None = None,
) -> tuple[str, str]:
    clean_path = urlparse(page_url or "").path.strip("/")
    last_seg = clean_path.split("/")[-1].replace("-", " ").replace("_", " ").strip() if clean_path else ""
    feature = (action_label or page_title or last_seg or "Product Screen").strip()[:200]
    if category and category in VALID_CATEGORIES:
        return feature, category
    haystack = f"{page_title} {clean_path} {action_label}".lower()
    if "login" in haystack or "sign in" in haystack:
        return feature or "Sign-in Screen", "PRODUCT_OVERVIEW"
    if "dashboard" in haystack or "overview" in haystack or "home" in haystack:
        return feature or "Main Dashboard", "DASHBOARD"
    return feature or "Product View", "FEATURE_DEMO"


def next_transcript_seq(transcript: list | None) -> int | None:
    if not transcript:
        return None
    seq = 0
    for item in transcript:
        speaker = str(item.get("speaker") or "").upper()
        action = str(item.get("action") or "")
        text = str(item.get("text") or "").strip()
        if not text or speaker == "SYSTEM" or action in {"meeting_ended", "participant_joined"}:
            continue
        if speaker in {"TEAMMATE", "SUPPORT_PERSON"} and text.endswith("joined the call"):
            continue
        seq += 1
    return seq or None


def save_screenshot_for_room(
    room_name: str,
    image_bytes: bytes,
    *,
    page_title: str = "",
    page_url: str = "",
    feature_name: str | None = None,
    description: str = "",
    captured_by: str = "AI_AGENT",
    category: str = "FEATURE_DEMO",
    transcript_seq: int | None = None,
    mime_type: str = "image/jpeg",
) -> dict | None:
    """Save screenshot bytes into private storage and record metadata on MeetingScreenshot."""
    if not db.enabled() or not image_bytes:
        return None
    digest = hashlib.sha256(image_bytes).hexdigest()
    clean_url = sanitize_url(page_url)
    clean_category = category if category in VALID_CATEGORIES else "FEATURE_DEMO"
    clean_actor = "SUPPORT_PERSON" if captured_by == "SUPPORT_PERSON" else "AI_AGENT"
    ext = "png" if "png" in mime_type.lower() else "jpg"

    with db.session_scope() as s:
        demo = s.scalar(select(DemoSession).where(DemoSession.room_name == room_name))
        if demo is None:
            return None

        # Avoid storing identical consecutive screenshots for the same session.
        latest = s.scalar(
            select(MeetingScreenshot)
            .where(MeetingScreenshot.session_id == demo.id)
            .order_by(MeetingScreenshot.captured_at.desc())
            .limit(1)
        )
        if latest and latest.image_hash == digest:
            return None

        shot_id = uuid.uuid4()
        key = f"screenshots/{demo.id}/{shot_id}.{ext}"
        stored_key = storage.get_storage().save_bytes(key, image_bytes)

        inferred_feature, inferred_cat = infer_feature_and_category(page_title, clean_url, feature_name or "", clean_category)
        seq = transcript_seq if transcript_seq is not None else next_transcript_seq(demo.transcript)

        row = MeetingScreenshot(
            id=shot_id,
            session_id=demo.id,
            product_id=demo.product_id,
            storage_key=stored_key,
            page_title=(page_title or "")[:255],
            page_url=clean_url,
            feature_name=(feature_name or inferred_feature)[:255],
            description=(description or f"{inferred_feature} captured during demonstration").strip(),
            captured_at=datetime.now(timezone.utc),
            transcript_seq=seq,
            captured_by=clean_actor,
            category=inferred_cat,
            image_hash=digest,
            file_size=len(image_bytes),
            mime_type=mime_type,
        )
        s.add(row)
        s.flush()
        return screenshot_out(row)


def list_screenshots(meeting_id: str | uuid.UUID) -> list[dict]:
    if not db.enabled():
        return []
    mid = uuid.UUID(str(meeting_id))
    with db.session_scope() as s:
        rows = s.scalars(
            select(MeetingScreenshot)
            .where(MeetingScreenshot.session_id == mid)
            .order_by(MeetingScreenshot.captured_at.asc())
        ).all()
        return [screenshot_out(r) for r in rows]


def get_screenshot_bytes(meeting_id: str | uuid.UUID, screenshot_id: str | uuid.UUID) -> tuple[bytes, str] | None:
    if not db.enabled():
        return None
    mid = uuid.UUID(str(meeting_id))
    sid = uuid.UUID(str(screenshot_id))
    with db.session_scope() as s:
        row = s.scalar(
            select(MeetingScreenshot).where(
                MeetingScreenshot.id == sid,
                MeetingScreenshot.session_id == mid,
            )
        )
        if row is None:
            return None
        data = storage.get_storage().read_bytes(row.storage_key)
        return data, row.mime_type or "image/jpeg"


def screenshot_out(row: MeetingScreenshot) -> dict:
    return {
        "id": str(row.id),
        "session_id": str(row.session_id),
        "product_id": str(row.product_id) if row.product_id else "",
        "page_title": row.page_title,
        "page_url": row.page_url,
        "feature_name": row.feature_name,
        "description": row.description,
        "captured_at": row.captured_at.isoformat() if row.captured_at else None,
        "transcript_seq": row.transcript_seq,
        "captured_by": row.captured_by,
        "category": row.category,
        "file_size": row.file_size,
        "mime_type": row.mime_type,
        "image_url": f"/api/admin/meetings/{row.session_id}/screenshots/{row.id}/image",
    }
