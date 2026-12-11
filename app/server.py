"""HTTP API for the frontend: creates demo rooms and LiveKit join tokens.

Run:  uvicorn app.server:app --port 8000
"""
import base64
import hashlib
import hmac
import json
import os
import secrets
from contextlib import asynccontextmanager
import time

from dotenv import load_dotenv
from fastapi import Body, FastAPI, Header, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from .admin_routes import router as admin_router
from . import calls, feedback, reports, screenshots, store, support_portal
from .models import UserRole
from .routes import _user, router
from .support_routes import router as support_router
from .scheduling_routes import router as scheduling_router
from .teammate_routes import router as teammate_router

from .explore import is_public_http_url

load_dotenv()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    try:
        store.init_and_seed()
    except Exception:
        # The call still starts from env and team.json when Postgres is down.
        pass
    calls.start_sweeper()
    try:
        yield
    finally:
        calls.stop_sweeper()


app = FastAPI(title="MetaMate API", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[os.getenv("FRONTEND_URL", "http://localhost:3000"), "http://localhost:3000"],
    allow_methods=["*"],
    allow_headers=["*"],
)
app.include_router(router)
app.include_router(admin_router)
app.include_router(support_router)
app.include_router(scheduling_router)
app.include_router(teammate_router)
app.mount("/socket.io", calls.socket_app)


def _token(room: str, identity: str, name: str, metadata: dict) -> str:
    try:
        return calls.issue_livekit_token(room, identity, name, metadata)
    except RuntimeError as exc:
        raise HTTPException(500, str(exc))


class StartDemo(BaseModel):
    name: str
    email: str = ""
    company: str = ""
    interest: str = ""
    product_id: str = ""
    product_slug: str = ""
    product_url: str = ""
    product_username: str = ""
    product_password: str = ""


# Product logins typed by the prospect. Kept only in this process's memory, never in room metadata
# (which every participant can read) and never sent to the LLM. The agent reads them once, then they are deleted.
_CREDS: dict[str, dict] = {}
_CREDS_TTL = 15 * 60


def _internal_key() -> str:
    return hashlib.sha256(("metamate-internal:" + os.getenv("LIVEKIT_API_SECRET", "")).encode()).hexdigest()


@app.get("/api/health")
def health():
    database = False
    if store.db.enabled():
        try:
            store.init_and_seed()
            database = True
        except Exception:
            database = False
    return {"ok": True, "database": database}


@app.post("/api/session")
@app.post("/api/demo/sessions")
@app.post("/demo/sessions")
def start_demo(body: StartDemo):
    """'Start Demo': new room straight away. The MetaMate agent auto-joins every new room."""
    room = f"demo-{secrets.token_hex(4)}"
    pid = body.product_id.strip()
    url = ""
    product_name = ""

    if pid:
        resolved = store.resolve_active_product(pid)
        if resolved is None:
            raise HTTPException(404, "Selected product was not found or is inactive.")
        if not is_public_http_url(resolved["target_url"]):
            raise HTTPException(400, "Registered product URL failed security validation.")
        product_name = resolved["name"]
    else:
        url = body.product_url.strip()
        if url:
            if not url.lower().startswith(("http://", "https://")):
                url = "https://" + url
            if not is_public_http_url(url):
                raise HTTPException(400, "Please enter a public website address (http or https).")
        if url and body.product_password:
            now = time.time()
            for k in [k for k, v in _CREDS.items() if v["at"] < now - _CREDS_TTL]:
                _CREDS.pop(k, None)
            _CREDS[room] = {"username": body.product_username, "password": body.product_password, "at": now}

    meta = {
        "role": "prospect", "name": body.name, "email": body.email, "company": body.company,
        "interest": body.interest, "product_url": url,
    }
    if product_name:
        meta["product_name"] = product_name
    guest_token = secrets.token_urlsafe(24)
    saved = None
    try:
        saved = store.open_demo_session(
            room,
            body.name,
            body.email,
            body.product_slug,
            guest_token,
            product_id=pid,
            product_url=url,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except Exception:
        saved = None
    if pid and saved is None:
        raise HTTPException(404, "Selected product was not found or is inactive.")
    if saved:
        if saved.get("product_slug"):
            meta["product_slug"] = saved["product_slug"]
        if saved.get("product_id"):
            meta["product_id"] = saved["product_id"]
        product_name = saved.get("product_name") or product_name
        if product_name and not meta.get("product_name"):
            meta["product_name"] = product_name
    token = _token(room, f"prospect-{secrets.token_hex(3)}", body.name or "Guest", meta)
    return {
        "session_id": saved["session_id"] if saved else None,
        "room": room,
        "token": token,
        "url": os.getenv("LIVEKIT_URL"),
        "guest_token": guest_token if saved else None,
        "product_name": product_name or None,
    }


class EndSessionBody(BaseModel):
    guest_token: str | None = None
    reason: str = "CUSTOMER_ENDED"


@app.post("/api/session/{session_id}/end")
async def end_session(
    session_id: str,
    body: EndSessionBody | None = Body(default=None),
    authorization: str | None = Header(default=None),
    x_guest_token: str | None = Header(default=None),
):
    """Customer-authorized endpoint to authoritatively end a meeting and disconnect all participants."""
    if authorization:
        user = _user(authorization)
        if user.role in {UserRole.SUPPORT_PERSON, UserRole.TEAMMATE}:
            raise HTTPException(403, "Support persons cannot end the customer's meeting")
    gt = (body.guest_token if body and body.guest_token else None) or x_guest_token
    reason = (body.reason if body and body.reason else None) or "CUSTOMER_ENDED"
    try:
        res = await calls.terminate_meeting(
            session_id=session_id,
            ended_by="CUSTOMER",
            reason=reason,
            guest_token=gt,
            require_guest_token=True,
        )
    except PermissionError as exc:
        raise HTTPException(403, str(exc))
    if res is None:
        raise HTTPException(404, "Meeting session not found")
    return {
        "ok": True,
        "sessionId": res["session_id"],
        "roomName": res["room_name"],
        "status": res["status"],
        "endedBy": res["ended_by"],
        "reason": res["reason"],
        "endedAt": res["ended_at"],
        "alreadyEnded": res["already_ended"],
    }


@app.get("/api/session/{session_id}/status")
def session_status(
    session_id: str,
    guest_token: str | None = Query(default=None),
    x_guest_token: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
):
    """Authoritative meeting status for reconnection checks."""
    st = store.session_status_by_id(session_id)
    if st is None:
        raise HTTPException(404, "Meeting session not found")
    gt = guest_token or x_guest_token
    authorized = False
    if gt:
        demo = store.session_for_room(st["roomName"])
        if demo and demo.guest_token and hmac.compare_digest(gt, demo.guest_token):
            authorized = True
    elif authorization:
        user = _user(authorization)
        if user.role in {UserRole.SUPPORT_PERSON, UserRole.TEAMMATE}:
            try:
                support_portal.room_meeting_status(str(user.id), st["roomName"])
                authorized = True
            except support_portal.SupportError as exc:
                raise HTTPException(exc.status, str(exc))
        else:
            authorized = True
    if not authorized:
        raise HTTPException(403, "Not authorized to view this meeting status")
    return st


class FeedbackBody(BaseModel):
    guest_token: str | None = None
    overall_rating: int | None = None
    demo_usefulness_rating: int | None = None
    ai_experience_rating: int | None = None
    support_experience_rating: int | None = None
    liked_about_demo: str | None = None
    improvement_suggestions: str | None = None
    additional_comments: str | None = None


class SkipFeedbackBody(BaseModel):
    guest_token: str | None = None


@app.get("/api/session/{session_id}/feedback")
def get_session_feedback(
    session_id: str,
    guest_token: str | None = Query(default=None),
    x_guest_token: str | None = Header(default=None),
):
    gt = guest_token or x_guest_token
    try:
        return feedback.get_feedback_context(session_id, gt)
    except feedback.FeedbackError as exc:
        raise HTTPException(exc.status, str(exc))


@app.post("/api/session/{session_id}/feedback")
async def post_session_feedback(
    session_id: str,
    body: FeedbackBody,
    x_guest_token: str | None = Header(default=None),
):
    gt = body.guest_token or x_guest_token
    try:
        res = feedback.submit_feedback(
            session_id,
            gt,
            overall_rating=body.overall_rating,
            demo_usefulness_rating=body.demo_usefulness_rating,
            ai_experience_rating=body.ai_experience_rating,
            support_experience_rating=body.support_experience_rating,
            liked_about_demo=body.liked_about_demo,
            improvement_suggestions=body.improvement_suggestions,
            additional_comments=body.additional_comments,
        )
    except feedback.FeedbackError as exc:
        raise HTTPException(exc.status, str(exc))
    if not res.get("already_submitted"):
        reports.schedule_feedback_report_sync(session_id)
    return res


@app.post("/api/session/{session_id}/feedback/skip")
async def skip_session_feedback(
    session_id: str,
    body: SkipFeedbackBody | None = Body(default=None),
    x_guest_token: str | None = Header(default=None),
):
    gt = (body.guest_token if body and body.guest_token else None) or x_guest_token
    try:
        res = feedback.skip_feedback(session_id, gt)
    except feedback.FeedbackError as exc:
        raise HTTPException(exc.status, str(exc))
    if not res.get("already_recorded"):
        reports.schedule_feedback_report_sync(session_id)
    return res


@app.get("/api/internal/creds/{room}")
def take_creds(room: str, x_internal_key: str | None = Header(default=None)):
    """One-time read of a room's product login, for the MetaMate agent only."""
    if not x_internal_key or not hmac.compare_digest(x_internal_key, _internal_key()):
        raise HTTPException(403, "forbidden")
    c = _CREDS.pop(room, None)
    return {"username": c["username"], "password": c["password"]} if c else {}


class InternalIncomingBody(BaseModel):
    invitation_id: str


class InternalCancelBody(BaseModel):
    room_name: str
    reason: str = "Customer ended the meeting"


class InternalEndBody(BaseModel):
    room_name: str | None = None
    session_id: str | None = None
    ended_by: str = "SYSTEM"
    reason: str = "CUSTOMER_DISCONNECTED"


class InternalParticipantBody(BaseModel):
    room_name: str
    event: str
    identity: str
    name: str = ""
    role: str = ""


def _require_internal(x_internal_key: str | None) -> None:
    if not x_internal_key or not hmac.compare_digest(x_internal_key, _internal_key()):
        raise HTTPException(403, "forbidden")


@app.post("/api/internal/calls/incoming")
async def internal_incoming_call(body: InternalIncomingBody, x_internal_key: str | None = Header(default=None)):
    _require_internal(x_internal_key)
    payload = await calls.dispatch_incoming_call(body.invitation_id)
    return {"ok": bool(payload), "payload": payload}


@app.post("/api/internal/calls/cancel")
async def internal_cancel_call(body: InternalCancelBody, x_internal_key: str | None = Header(default=None)):
    _require_internal(x_internal_key)
    cancelled = await calls.cancel_room_calls(body.room_name, body.reason)
    return {"ok": True, "cancelled": len(cancelled)}


@app.post("/api/internal/calls/end")
async def internal_end_meeting(body: InternalEndBody, x_internal_key: str | None = Header(default=None)):
    _require_internal(x_internal_key)
    if not body.room_name and not body.session_id:
        raise HTTPException(400, "room_name or session_id is required")
    res = await calls.terminate_meeting(
        session_id=body.session_id,
        room_name=body.room_name,
        ended_by=body.ended_by,
        reason=body.reason,
        require_guest_token=False,
    )
    return {"ok": bool(res), "result": res}


class InternalScreenshotBody(BaseModel):
    image_base64: str
    page_title: str = ""
    page_url: str = ""
    feature_name: str = ""
    description: str = ""
    captured_by: str = "AI_AGENT"
    category: str = "FEATURE_DEMO"


@app.post("/api/internal/calls/participant")
async def internal_participant_event(body: InternalParticipantBody, x_internal_key: str | None = Header(default=None)):
    _require_internal(x_internal_key)
    await calls.notify_participant_event(body.room_name, body.event, body.identity, body.name, body.role)
    return {"ok": True}


@app.post("/api/internal/meetings/{room_name}/screenshots")
def internal_upload_screenshot(
    room_name: str,
    body: InternalScreenshotBody,
    x_internal_key: str | None = Header(default=None),
):
    _require_internal(x_internal_key)
    try:
        image_bytes = base64.b64decode(body.image_base64)
    except Exception:
        raise HTTPException(400, "invalid image payload")
    saved = screenshots.save_screenshot_for_room(
        room_name,
        image_bytes,
        page_title=body.page_title,
        page_url=body.page_url,
        feature_name=body.feature_name or None,
        description=body.description,
        captured_by=body.captured_by,
        category=body.category,
    )
    return {"ok": bool(saved), "screenshot": saved}


@app.get("/api/token")
def join(room: str, role: str = "teammate", name: str = "Teammate"):
    """Join link for the human teammate (or a prospect rejoining)."""
    if not room.startswith("demo-"):
        raise HTTPException(400, "unknown room")
    try:
        st = store.session_status_by_room(room)
    except Exception:
        st = None
    if st and st.get("status") in {"ENDED", "COMPLETED", "FAILED"}:
        raise HTTPException(409, "This meeting has already ended")
    role = "teammate" if role == "teammate" else "prospect"
    token = _token(room, f"{role}-{secrets.token_hex(3)}", name, {"role": role, "name": name})
    return {"room": room, "token": token, "url": os.getenv("LIVEKIT_URL")}
