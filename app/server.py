"""HTTP API for the frontend: creates demo rooms and LiveKit join tokens.

Run:  uvicorn app.server:app --port 8000
"""
import json
import os
import secrets
from contextlib import asynccontextmanager

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from livekit import api
from pydantic import BaseModel

from .admin_routes import router as admin_router
from .routes import router
from .support_routes import router as support_router
from . import store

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
        .to_jwt()
    )


class StartDemo(BaseModel):
    name: str
    email: str = ""
    company: str = ""
    interest: str = ""
    product_slug: str = ""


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
    guest_token = secrets.token_urlsafe(24)
    saved = None
    try:
        saved = store.open_demo_session(room, body.name, body.email, body.product_slug, guest_token)
    except Exception:
        saved = None
    meta = {"role": "prospect", **body.model_dump()}
    if saved:
        meta["product_slug"] = saved["product_slug"]
    token = _token(room, f"prospect-{secrets.token_hex(3)}", body.name or "Guest", meta)
    return {
        "room": room,
        "token": token,
        "url": os.getenv("LIVEKIT_URL"),
        "guest_token": guest_token if saved else None,
    }


@app.get("/api/token")
def join(room: str, role: str = "teammate", name: str = "Teammate"):
    """Join link for the human teammate (or a prospect rejoining)."""
    if not room.startswith("demo-"):
        raise HTTPException(400, "unknown room")
    role = "teammate" if role == "teammate" else "prospect"
    token = _token(room, f"{role}-{secrets.token_hex(3)}", name, {"role": role, "name": name})
    return {"room": room, "token": token, "url": os.getenv("LIVEKIT_URL")}
