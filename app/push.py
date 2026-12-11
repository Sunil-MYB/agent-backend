"""Web Push (VAPID) subscription storage and incoming-call push dispatch."""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import uuid
from pathlib import Path

from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from py_vapid import Vapid
from pywebpush import WebPushException, webpush
from sqlalchemy import delete, select

from . import db
from .models import PushSubscription

log = logging.getLogger("metamate.push")
VAPID_FILE = Path(__file__).resolve().parent.parent / ".vapid.json"
_cached_keys: tuple[str, str, str] | None = None


def vapid_keys() -> tuple[str, str, str]:
    """Return (public_b64, private_pem_or_b64, subject). Generates and caches local keys if unset."""
    global _cached_keys
    pub = os.getenv("VAPID_PUBLIC_KEY", "").strip()
    priv = os.getenv("VAPID_PRIVATE_KEY", "").strip()
    sub = os.getenv("VAPID_SUBJECT", "mailto:support@metamate.local").strip() or "mailto:support@metamate.local"
    if pub and priv:
        return pub, priv, sub
    if _cached_keys is not None:
        return _cached_keys
    if VAPID_FILE.exists():
        data = json.loads(VAPID_FILE.read_text(encoding="utf-8"))
        _cached_keys = (data["public"], data["private"], sub)
        return _cached_keys

    vapid = Vapid()
    vapid.generate_keys()
    raw_pub = vapid.public_key.public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
    pub = base64.urlsafe_b64encode(raw_pub).rstrip(b"=").decode("ascii")
    priv = vapid.private_pem().decode("utf-8")
    VAPID_FILE.write_text(json.dumps({"public": pub, "private": priv}), encoding="utf-8")
    _cached_keys = (pub, priv, sub)
    return _cached_keys


def public_vapid_key() -> str:
    return vapid_keys()[0]


def save_subscription(user_id: str, endpoint: str, p256dh: str, auth_secret: str, user_agent: str = "") -> dict:
    endpoint = endpoint.strip()
    if not endpoint or not p256dh or not auth_secret:
        raise ValueError("Invalid push subscription")
    uid = uuid.UUID(user_id)
    with db.session_scope() as s:
        existing = s.scalar(select(PushSubscription).where(PushSubscription.endpoint == endpoint))
        if existing is None:
            sub = PushSubscription(
                user_id=uid,
                endpoint=endpoint,
                p256dh=p256dh,
                auth=auth_secret,
                user_agent=(user_agent or "")[:255] or None,
            )
            s.add(sub)
            s.flush()
            return {"id": str(sub.id), "endpoint": sub.endpoint}
        existing.user_id = uid
        existing.p256dh = p256dh
        existing.auth = auth_secret
        existing.user_agent = (user_agent or "")[:255] or None
        s.flush()
        return {"id": str(existing.id), "endpoint": existing.endpoint}


def remove_subscription(user_id: str, endpoint: str) -> None:
    uid = uuid.UUID(user_id)
    with db.session_scope() as s:
        s.execute(
            delete(PushSubscription).where(
                PushSubscription.user_id == uid,
                PushSubscription.endpoint == endpoint.strip(),
            )
        )


def list_subscriptions(user_id: str) -> list[dict]:
    if not db.enabled():
        return []
    uid = uuid.UUID(user_id)
    with db.session_scope() as s:
        rows = s.scalars(select(PushSubscription).where(PushSubscription.user_id == uid)).all()
        return [
            {
                "id": str(r.id),
                "endpoint": r.endpoint,
                "keys": {"p256dh": r.p256dh, "auth": r.auth},
            }
            for r in rows
        ]


def _send_one(sub_info: dict, data: str, private_key: str, subject: str) -> str:
    try:
        webpush(
            subscription_info={"endpoint": sub_info["endpoint"], "keys": sub_info["keys"]},
            data=data,
            vapid_private_key=private_key,
            vapid_claims={"sub": subject},
            ttl=60,
        )
        return "ok"
    except WebPushException as exc:
        status = exc.response.status_code if exc.response is not None else 0
        if status in {404, 410}:
            return "gone"
        log.warning("web push failed (%s): %s", status, exc)
        return "err"
    except Exception as exc:
        log.warning("web push error: %s", exc)
        return "err"


async def send_incoming_call_push(user_id: str, payload: dict) -> int:
    """Best-effort Web Push notification when a support person receives an incoming call."""
    if not db.enabled() or not user_id:
        return 0
    subs = list_subscriptions(user_id)
    if not subs:
        return 0
    _, private_key, subject = vapid_keys()
    invitation_id = payload.get("invitation_id", "")
    product = payload.get("product_name") or "MetaMate"
    customer = payload.get("customer_name") or "Customer"
    question = payload.get("question") or payload.get("reason") or "Needs support assistance"
    inviter = payload.get("invited_by_name") or ""
    if payload.get("invitation_kind") == "SPECIALIST_INVITE" and inviter:
        title = f"Specialist Invite from {inviter} · {product}"
        body = f"{customer}: {question}"[:140]
    else:
        title = f"Incoming MetaMate Call · {product}"
        body = f"{customer}: {question}"[:140]
    push_body = json.dumps({
        "type": "call:incoming",
        "title": title,
        "body": body,
        "invitation_id": invitation_id,
        "room_name": payload.get("room_name", ""),
        "invitation_kind": payload.get("invitation_kind", "AI_HANDOFF"),
        "invited_by_name": inviter,
        "url": f"/support/dashboard?incoming={invitation_id}",
        "tag": f"metamate-call-{invitation_id}",
    })

    sent = 0
    gone_endpoints: list[str] = []
    for sub in subs:
        result = await asyncio.to_thread(_send_one, sub, push_body, private_key, subject)
        if result == "ok":
            sent += 1
        elif result == "gone":
            gone_endpoints.append(sub["endpoint"])

    if gone_endpoints:
        with db.session_scope() as s:
            s.execute(delete(PushSubscription).where(PushSubscription.endpoint.in_(gone_endpoints)))
    return sent
