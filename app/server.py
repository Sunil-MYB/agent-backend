"""HTTP API for the frontend: creates demo rooms and LiveKit join tokens.

Run:  uvicorn app.server:app --port 8000
"""
import hashlib
import hmac
import json
import os
import secrets
from contextlib import asynccontextmanager
import time

from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from .admin_routes import router as admin_router
from . import calls, store
from .routes import router
from .support_routes import router as support_router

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
            if not url.startswith(("http://", "https://")):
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
            room, body.name, body.email, body.product_slug, guest_token, product_id=pid
        )
    except Exception:
        saved = None
    if pid and saved is None:
        raise HTTPException(500, "Could not create demo session for selected product.")
    if saved:
        meta["product_slug"] = saved["product_slug"]
        product_name = saved.get("product_name") or product_name
    token = _token(room, f"prospect-{secrets.token_hex(3)}", body.name or "Guest", meta)
    return {
        "room": room,
        "token": token,
        "url": os.getenv("LIVEKIT_URL"),
        "guest_token": guest_token if saved else None,
        "product_name": product_name or None,
    }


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


@app.post("/api/internal/calls/participant")
async def internal_participant_event(body: InternalParticipantBody, x_internal_key: str | None = Header(default=None)):
    _require_internal(x_internal_key)
    await calls.notify_participant_event(body.room_name, body.event, body.identity, body.name, body.role)
    return {"ok": True}


@app.get("/api/token")
def join(room: str, role: str = "teammate", name: str = "Teammate"):
    """Join link for the human teammate (or a prospect rejoining)."""
    if not room.startswith("demo-"):
        raise HTTPException(400, "unknown room")
    role = "teammate" if role == "teammate" else "prospect"
    token = _token(room, f"{role}-{secrets.token_hex(3)}", name, {"role": role, "name": name})
    return {"room": room, "token": token, "url": os.getenv("LIVEKIT_URL")}
