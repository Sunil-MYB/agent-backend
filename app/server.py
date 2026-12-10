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
from livekit import api
from pydantic import BaseModel

from .admin_routes import router as admin_router
from .routes import router
from .support_routes import router as support_router
from . import store

from .explore import is_public_http_url
from .naming import agent_name

load_dotenv()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    try:
        store.init_and_seed()
    except Exception:
        # The call still starts from env and team.json when Postgres is down.
        pass
    yield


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


def _token(room: str, identity: str, name: str, metadata: dict) -> str:
    key, secret = os.getenv("LIVEKIT_API_KEY"), os.getenv("LIVEKIT_API_SECRET")
    if not key or not secret:
        raise HTTPException(500, "LIVEKIT_API_KEY / LIVEKIT_API_SECRET missing in backend/.env")
    return (
        api.AccessToken(key, secret)
        .with_identity(identity)
        .with_name(name)
        .with_metadata(json.dumps(metadata))
        .with_grants(api.VideoGrants(room_join=True, room=room, can_publish=True,
                                     can_subscribe=True, can_publish_data=True))
        # send the room to THIS machine's agent only (see app/naming.py)
        .with_room_config(api.RoomConfiguration(agents=[api.RoomAgentDispatch(agent_name=agent_name())]))
        .to_jwt()
    )


class StartDemo(BaseModel):
    name: str
    email: str = ""
    company: str = ""
    interest: str = ""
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
def start_demo(body: StartDemo):
    """'Start Demo': new room straight away. The MetaMate agent auto-joins every new room."""
    room = f"demo-{secrets.token_hex(4)}"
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
    guest_token = secrets.token_urlsafe(24)
    saved = None
    try:
        saved = store.open_demo_session(room, body.name, body.email, body.product_slug, guest_token)
    except Exception:
        saved = None
    if saved:
        meta["product_slug"] = saved["product_slug"]
    token = _token(room, f"prospect-{secrets.token_hex(3)}", body.name or "Guest", meta)
    return {
        "room": room,
        "token": token,
        "url": os.getenv("LIVEKIT_URL"),
        "guest_token": guest_token if saved else None,
    }


@app.get("/api/internal/creds/{room}")
def take_creds(room: str, x_internal_key: str | None = Header(default=None)):
    """One-time read of a room's product login, for the MetaMate agent only."""
    if not x_internal_key or not hmac.compare_digest(x_internal_key, _internal_key()):
        raise HTTPException(403, "forbidden")
    c = _CREDS.pop(room, None)
    return {"username": c["username"], "password": c["password"]} if c else {}


@app.get("/api/token")
def join(room: str, role: str = "teammate", name: str = "Teammate"):
    """Join link for the human teammate (or a prospect rejoining)."""
    if not room.startswith("demo-"):
        raise HTTPException(400, "unknown room")
    role = "teammate" if role == "teammate" else "prospect"
    token = _token(room, f"{role}-{secrets.token_hex(3)}", name, {"role": role, "name": name})
    return {"room": room, "token": token, "url": os.getenv("LIVEKIT_URL")}
