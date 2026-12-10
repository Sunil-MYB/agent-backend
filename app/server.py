"""HTTP API for the frontend: creates demo rooms and LiveKit join tokens.

Run:  uvicorn app.server:app --port 8000
"""
import json
import os
import secrets

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from livekit import api
from pydantic import BaseModel

load_dotenv()

app = FastAPI(title="MetaMate API")
app.add_middleware(
    CORSMiddleware,
    allow_origins=[os.getenv("FRONTEND_URL", "http://localhost:3000"), "http://localhost:3000"],
    allow_methods=["*"],
    allow_headers=["*"],
)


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


@app.get("/api/health")
def health():
    return {"ok": True}


@app.post("/api/session")
def start_demo(body: StartDemo):
    """'Start Demo': new room straight away. The MetaMate agent auto-joins every new room."""
    room = f"demo-{secrets.token_hex(4)}"
    meta = {"role": "prospect", **body.model_dump()}
    token = _token(room, f"prospect-{secrets.token_hex(3)}", body.name or "Guest", meta)
    return {"room": room, "token": token, "url": os.getenv("LIVEKIT_URL")}


@app.get("/api/token")
def join(room: str, role: str = "teammate", name: str = "Teammate"):
    """Join link for the human teammate (or a prospect rejoining)."""
    if not room.startswith("demo-"):
        raise HTTPException(400, "unknown room")
    role = "teammate" if role == "teammate" else "prospect"
    token = _token(room, f"{role}-{secrets.token_hex(3)}", name, {"role": role, "name": name})
    return {"room": room, "token": token, "url": os.getenv("LIVEKIT_URL")}
