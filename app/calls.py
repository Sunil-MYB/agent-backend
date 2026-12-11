"""Real-time Socket.IO incoming-call server, backend timeout manager, and LiveKit token issuer."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import time
from datetime import datetime, timedelta, timezone

import socketio
from livekit import api

from . import auth, push, reports, store, support_portal
from .models import RecordStatus, UserRole
from .naming import agent_name

log = logging.getLogger("metamate.calls")

sio = socketio.AsyncServer(async_mode="asgi", cors_allowed_origins="*")
socket_app = socketio.ASGIApp(sio, socketio_path="")

_timeout_tasks: dict[str, asyncio.Task] = {}
_sweeper_task: asyncio.Task | None = None
_heartbeats: dict[str, float] = {}
_user_sids: dict[str, set[str]] = {}


def user_room(user_id: str) -> str:
    return f"user:{user_id}"


def room_group(room_name: str) -> str:
    return f"room:{room_name}"


def issue_livekit_token(
    room: str,
    identity: str,
    name: str,
    metadata: dict,
    *,
    ttl_minutes: int | None = None,
    include_agent_dispatch: bool = True,
) -> str:
    key, secret = os.getenv("LIVEKIT_API_KEY"), os.getenv("LIVEKIT_API_SECRET")
    if not key or not secret:
        raise RuntimeError("LIVEKIT_API_KEY / LIVEKIT_API_SECRET missing in backend/.env")
    token = (
        api.AccessToken(key, secret)
        .with_identity(identity)
        .with_name(name)
        .with_metadata(json.dumps(metadata))
        .with_grants(api.VideoGrants(
            room_join=True,
            room=room,
            can_publish=True,
            can_subscribe=True,
            can_publish_data=True,
        ))
    )
    if include_agent_dispatch:
        token = token.with_room_config(api.RoomConfiguration(agents=[api.RoomAgentDispatch(agent_name=agent_name())]))
    if ttl_minutes is not None:
        token = token.with_ttl(timedelta(minutes=ttl_minutes))
    return token.to_jwt()


def _extract_token(environ: dict, auth_data: object) -> str:
    if isinstance(auth_data, dict) and auth_data.get("token"):
        return str(auth_data["token"]).strip()
    header = str(environ.get("HTTP_AUTHORIZATION") or "")
    if header.lower().startswith("bearer "):
        return header.split(" ", 1)[1].strip()
    query = str(environ.get("QUERY_STRING") or "")
    for part in query.split("&"):
        if part.startswith("token="):
            return part.split("=", 1)[1].strip()
    return ""


@sio.event
async def connect(sid: str, environ: dict, auth_data: object = None):
    token = _extract_token(environ, auth_data)
    if not token:
        raise socketio.exceptions.ConnectionRefusedError("authentication required")
    try:
        claims = auth.read_token(token)
        user = await asyncio.to_thread(store.user_by_id, claims["sub"])
    except Exception:
        raise socketio.exceptions.ConnectionRefusedError("invalid token")
    if user is None or user.account_status != RecordStatus.ACTIVE.value:
        raise socketio.exceptions.ConnectionRefusedError("account inactive")
    if user.role not in {UserRole.SUPPORT_PERSON, UserRole.TEAMMATE}:
        raise socketio.exceptions.ConnectionRefusedError("role not permitted")

    uid = str(user.id)
    await sio.save_session(sid, {"user_id": uid, "role": user.role.value, "name": user.full_name})
    await sio.enter_room(sid, user_room(uid))
    _user_sids.setdefault(uid, set()).add(sid)
    _heartbeats[uid] = time.time()

    try:
        active = await asyncio.to_thread(support_portal.active_incoming_call_for_user, uid)
        if active:
            await sio.emit("call:incoming", active, to=sid)
    except Exception as exc:
        log.warning("could not sync active incoming call for %s: %s", uid, exc)

    try:
        user_meetings = await asyncio.to_thread(support_portal.meetings, uid)
        for m in user_meetings:
            if m.get("status") in {"ACTIVE", "ESCALATED"} and m.get("room_name"):
                await sio.enter_room(sid, room_group(m["room_name"]))
    except Exception as exc:
        log.debug("could not sync active meeting rooms for %s: %s", uid, exc)


@sio.event
async def disconnect(sid: str):
    session = await sio.get_session(sid)
    uid = (session or {}).get("user_id")
    if uid:
        sids = _user_sids.get(uid)
        if sids:
            sids.discard(sid)
            if not sids:
                _user_sids.pop(uid, None)
        log.debug("socket disconnected for user %s", uid)


@sio.on("call:accept")
async def on_call_accept(sid: str, data: dict | None = None):
    session = await sio.get_session(sid)
    uid = (session or {}).get("user_id")
    if not uid:
        return {"ok": False, "error": "unauthorized"}
    invitation_id = str((data or {}).get("invitation_id") or (data or {}).get("escalation_id") or "").strip()
    if not invitation_id:
        return {"ok": False, "error": "invitation_id is required"}
    try:
        result = await accept_call(uid, invitation_id)
        return {"ok": True, **result}
    except support_portal.SupportError as exc:
        return {"ok": False, "error": str(exc), "status": exc.status}
    except Exception as exc:
        log.exception("call:accept failed")
        return {"ok": False, "error": str(exc)}


@sio.on("call:decline")
async def on_call_decline(sid: str, data: dict | None = None):
    return await _handle_socket_decline(sid, data)


@sio.on("call:reject")
async def on_call_reject(sid: str, data: dict | None = None):
    return await _handle_socket_decline(sid, data)


async def _handle_socket_decline(sid: str, data: dict | None = None):
    session = await sio.get_session(sid)
    uid = (session or {}).get("user_id")
    if not uid:
        return {"ok": False, "error": "unauthorized"}
    invitation_id = str((data or {}).get("invitation_id") or (data or {}).get("escalation_id") or "").strip()
    if not invitation_id:
        return {"ok": False, "error": "invitation_id is required"}
    try:
        result = await decline_call(uid, invitation_id)
        return {"ok": True, **result}
    except support_portal.SupportError as exc:
        return {"ok": False, "error": str(exc), "status": exc.status}
    except Exception as exc:
        log.exception("call:decline failed")
        return {"ok": False, "error": str(exc)}


@sio.on("call:heartbeat")
async def on_call_heartbeat(sid: str, data: dict | None = None):
    session = await sio.get_session(sid)
    uid = (session or {}).get("user_id")
    if not uid:
        return {"ok": False, "error": "unauthorized"}
    _heartbeats[uid] = time.time()
    active = await asyncio.to_thread(support_portal.active_incoming_call_for_user, uid)

    meeting_status = None
    payload = data or {}
    room_name = str(payload.get("room_name") or "").strip()
    session_id = str(payload.get("session_id") or "").strip()
    if not room_name and session_id:
        st = await asyncio.to_thread(store.session_status_by_id, session_id)
        if st:
            room_name = st["roomName"]
    if room_name:
        try:
            meeting_status = await asyncio.to_thread(support_portal.room_meeting_status, uid, room_name)
            if meeting_status.get("status") in {"ACTIVE", "ESCALATED"}:
                await sio.enter_room(sid, room_group(room_name))
        except support_portal.SupportError:
            meeting_status = None

    return {
        "ok": True,
        "server_time": datetime.now(timezone.utc).isoformat(),
        "active_call": active,
        "meeting_status": meeting_status,
    }


def _cancel_timer(invitation_id: str) -> None:
    task = _timeout_tasks.pop(invitation_id, None)
    if task and not task.done():
        try:
            current = asyncio.current_task()
        except RuntimeError:
            current = None
        if task is not current:
            task.cancel()


def _schedule_timeout(invitation_id: str, expires_at_iso: str | None) -> None:
    _cancel_timer(invitation_id)
    delay = float(support_portal.timeout_seconds())
    if expires_at_iso:
        try:
            expires_at = datetime.fromisoformat(expires_at_iso)
            delay = max(0.2, (expires_at - datetime.now(timezone.utc)).total_seconds())
        except Exception:
            pass

    async def _wait_and_expire():
        try:
            await asyncio.sleep(delay)
            await sweep_expired_calls()
        except asyncio.CancelledError:
            return
        except Exception:
            log.exception("timeout handler failed for %s", invitation_id)

    try:
        loop = asyncio.get_running_loop()
        _timeout_tasks[invitation_id] = loop.create_task(_wait_and_expire())
    except RuntimeError:
        pass


async def dispatch_incoming_call(escalation_id: str) -> dict | None:
    """Emit call:incoming to the selected support person, start backend timer, and send Web Push."""
    payload = await asyncio.to_thread(support_portal.incoming_call_payload, escalation_id)
    if not payload or payload.get("status") != "PENDING":
        return payload
    uid = payload.get("teammate_id")
    if uid:
        await sio.emit("call:incoming", payload, room=user_room(uid))
        _schedule_timeout(payload["invitation_id"], payload.get("expires_at"))
        asyncio.create_task(_safe_push(uid, payload))
    return payload


async def _safe_push(user_id: str, payload: dict) -> None:
    try:
        await push.send_incoming_call_push(user_id, payload)
    except Exception as exc:
        log.warning("push dispatch error for %s: %s", user_id, exc)


async def accept_call(user_id: str, escalation_id: str) -> dict:
    accepted = await asyncio.to_thread(support_portal.accept_invitation, user_id, escalation_id)
    _cancel_timer(escalation_id)
    room_name = accepted["room_name"]
    name = accepted["user_name"]
    inv = accepted["invitation"]
    try:
        token = issue_livekit_token(
            room_name,
            f"teammate-{secrets.token_hex(3)}",
            name,
            {
                "role": "teammate",
                "account_role": accepted["user_role"],
                "user_id": user_id,
                "name": name,
                "department": accepted.get("department") or "",
                "specialty": accepted.get("specialty") or "",
                "designation": accepted.get("designation") or "",
            },
            ttl_minutes=10,
            include_agent_dispatch=False,
        )
    except Exception as exc:
        await asyncio.to_thread(
            support_portal.rollback_failed_accept,
            user_id,
            escalation_id,
            str(exc),
            accepted.get("previous_assigned_teammate_id"),
        )
        if inv.get("invitation_kind") == "SPECIALIST_INVITE":
            await sio.emit(
                "specialist:invite_updated",
                {
                    "invitation_id": escalation_id,
                    "session_id": inv.get("session_id", ""),
                    "room_name": room_name,
                    "status": "FAILED",
                    "teammate_id": user_id,
                    "teammate_name": name,
                    "reason": "Could not generate LiveKit token",
                },
                room=room_group(room_name),
            )
        raise support_portal.SupportError(f"Could not generate LiveKit access token: {exc}", 500)

    out = {
        "invitation_id": escalation_id,
        "session_id": inv["session_id"],
        "room_name": room_name,
        "token": token,
        "livekit_url": os.getenv("LIVEKIT_URL", ""),
        "role": "teammate",
        "name": name,
        "status": "ACCEPTED",
        "invitation": inv,
    }
    for sid in list(_user_sids.get(user_id, ())):
        await sio.enter_room(sid, room_group(room_name))
    await sio.emit("call:accepted", out, room=user_room(user_id))
    if inv.get("invitation_kind") == "SPECIALIST_INVITE":
        await sio.emit(
            "specialist:invite_updated",
            {
                "invitation_id": escalation_id,
                "session_id": inv.get("session_id", ""),
                "room_name": room_name,
                "status": "ACCEPTED",
                "teammate_id": user_id,
                "teammate_name": name,
            },
            room=room_group(room_name),
        )
    return out


async def decline_call(user_id: str, escalation_id: str) -> dict:
    declined, room_name = await asyncio.to_thread(support_portal.decline_invitation, user_id, escalation_id)
    _cancel_timer(escalation_id)
    await sio.emit(
        "call:declined",
        {"invitation_id": escalation_id, "room_name": room_name, "status": "DECLINED"},
        room=user_room(user_id),
    )
    if declined.get("invitation_kind") == "SPECIALIST_INVITE":
        if room_name:
            await sio.emit(
                "specialist:invite_updated",
                {
                    "invitation_id": escalation_id,
                    "session_id": declined.get("session_id", ""),
                    "room_name": room_name,
                    "status": "DECLINED",
                    "teammate_id": declined.get("teammate_id", user_id),
                    "teammate_name": declined.get("teammate_name", ""),
                },
                room=room_group(room_name),
            )
        return {"invitation": declined, "next_invitation_id": None}
    next_id = await dispatch_next_for_room(room_name) if room_name else None
    return {"invitation": declined, "next_invitation_id": next_id}


async def invite_specialist_call(
    requester_id: str,
    meeting_id: str,
    target_user_id: str,
    reason: str = "",
) -> dict:
    created = await asyncio.to_thread(
        support_portal.invite_specialist,
        requester_id,
        meeting_id,
        target_user_id,
        reason,
    )
    await dispatch_incoming_call(created["invitation_id"])
    await sio.emit(
        "specialist:invited",
        {
            "invitation_id": created["invitation_id"],
            "session_id": created["session_id"],
            "room_name": created["room_name"],
            "target_user_id": created["target_user_id"],
            "target_name": created["target_name"],
            "invited_by_user_id": created["invited_by_user_id"],
            "invited_by_name": created["invited_by_name"],
            "invitation": created["invitation"],
        },
        room=room_group(created["room_name"]),
    )
    return created


async def cancel_specialist_call(
    requester_id: str,
    meeting_id: str,
    invitation_id: str,
    reason: str = "Invitation cancelled by support specialist",
) -> dict:
    res = await asyncio.to_thread(
        support_portal.cancel_specialist_invitation,
        requester_id,
        meeting_id,
        invitation_id,
        reason,
    )
    _cancel_timer(invitation_id)
    if not res.get("already_cancelled"):
        if res.get("user_id"):
            await sio.emit(
                "call:cancelled",
                {
                    "invitation_id": res["invitation_id"],
                    "user_id": res["user_id"],
                    "room_name": res["room_name"],
                    "reason": res["reason"],
                    "status": "CANCELLED",
                },
                room=user_room(res["user_id"]),
            )
        if res.get("room_name"):
            await sio.emit(
                "specialist:invite_updated",
                {
                    "invitation_id": res["invitation_id"],
                    "room_name": res["room_name"],
                    "status": "CANCELLED",
                    "teammate_id": res.get("user_id", ""),
                    "teammate_name": (res.get("invitation") or {}).get("teammate_name", ""),
                },
                room=room_group(res["room_name"]),
            )
    return res


async def leave_meeting_call(user_id: str, *, meeting_id: str = "", room_name: str = "") -> dict:
    res = await asyncio.to_thread(
        support_portal.leave_meeting,
        user_id,
        meeting_id=meeting_id,
        room_name=room_name,
    )
    rname = res.get("room_name") or room_name
    if rname:
        for sid in list(_user_sids.get(user_id, ())):
            await sio.leave_room(sid, room_group(rname))
        await sio.emit(
            "specialist:left",
            {
                "session_id": res.get("session_id", ""),
                "room_name": rname,
                "user_id": user_id,
                "status": "LEFT",
            },
            room=room_group(rname),
        )
    return res


async def dispatch_next_for_room(room_name: str) -> str | None:
    if not room_name:
        return None
    for _ in range(5):
        next_id = await asyncio.to_thread(support_portal.invite_next, room_name)
        if not next_id:
            return None
        payload = await dispatch_incoming_call(next_id)
        if payload and payload.get("status") == "PENDING" and payload.get("teammate_id"):
            return next_id
        await asyncio.to_thread(support_portal.mark_escalation_failed, next_id, "Next candidate dispatch failed")
    return None


async def cancel_room_calls(room_name: str, reason: str = "Customer ended the meeting") -> list[dict]:
    cancelled = await asyncio.to_thread(support_portal.cancel_pending_invitations, room_name, reason)
    for item in cancelled:
        _cancel_timer(item["invitation_id"])
        if item["user_id"]:
            await sio.emit("call:cancelled", item, room=user_room(item["user_id"]))
    return cancelled


async def cleanup_livekit_room(room_name: str, ended_payload: dict | None = None) -> dict:
    """Best-effort server-side LiveKit notification and room deletion."""
    if not room_name or not os.getenv("LIVEKIT_URL") or not os.getenv("LIVEKIT_API_KEY") or not os.getenv("LIVEKIT_API_SECRET"):
        return {"deleted": False, "skipped": True}
    try:
        async with api.LiveKitAPI() as lk:
            if ended_payload:
                try:
                    raw = json.dumps({"type": "meeting_ended", **ended_payload}).encode("utf-8")
                    await lk.room.send_data(
                        api.SendDataRequest(
                            room=room_name,
                            data=raw,
                            kind=api.DataPacket.Kind.RELIABLE,
                            topic="metamate",
                        )
                    )
                    # Allow connected clients time to receive meeting_ended and abort open data streams cleanly before room deletion.
                    await asyncio.sleep(0.35)
                except Exception as exc:
                    log.debug("could not broadcast meeting_ended data packet to %s: %s", room_name, exc)
            try:
                await lk.room.delete_room(api.DeleteRoomRequest(room=room_name))
                return {"deleted": True}
            except Exception as exc:
                msg = str(exc).lower()
                if "not_found" in msg or "not found" in msg or "404" in msg:
                    return {"deleted": False, "not_found": True}
                log.warning("LiveKit delete_room failed for %s: %s", room_name, exc)
                return {"deleted": False, "error": str(exc)}
    except Exception as exc:
        log.warning("LiveKit client setup failed during cleanup of %s: %s", room_name, exc)
        return {"deleted": False, "error": str(exc)}


async def terminate_meeting(
    *,
    session_id: str | None = None,
    room_name: str | None = None,
    ended_by: str = "CUSTOMER",
    reason: str = "CUSTOMER_ENDED",
    guest_token: str | None = None,
    require_guest_token: bool = False,
) -> dict | None:
    """Authoritatively end a meeting, emit Socket.IO termination events, and clean up LiveKit."""
    result = await asyncio.to_thread(
        store.end_demo_session,
        session_id=session_id,
        room_name=room_name,
        ended_by=ended_by,
        reason=reason,
        guest_token=guest_token,
        require_guest_token=require_guest_token,
    )
    if result is None:
        return None

    for item in result.get("cancelled") or []:
        _cancel_timer(item["invitation_id"])
        if item.get("user_id"):
            await sio.emit("call:cancelled", item, room=user_room(item["user_id"]))

    event_payload = {
        "sessionId": result["session_id"],
        "roomName": result["room_name"],
        "status": result["status"],
        "endedBy": result["ended_by"],
        "reason": result["reason"],
        "endedAt": result["ended_at"],
    }

    notified_users: set[str] = set()
    assigned_uid = result.get("assigned_teammate_id")
    if assigned_uid:
        notified_users.add(assigned_uid)
    for uid in result.get("active_teammate_ids") or []:
        if uid:
            notified_users.add(uid)
    for uid in notified_users:
        await sio.emit("meeting:ended", event_payload, room=user_room(uid))

    await sio.emit("meeting:ended", event_payload, room=room_group(result["room_name"]))

    lk_cleanup = await cleanup_livekit_room(result["room_name"], event_payload)
    try:
        reports.schedule_meeting_report(result["session_id"])
    except Exception as exc:
        log.warning("could not schedule meeting report for %s: %s", result["session_id"], exc)
    return {**result, "livekit": lk_cleanup}


async def notify_participant_event(
    room_name: str,
    event: str,
    identity: str,
    name: str,
    role: str,
) -> None:
    session = await asyncio.to_thread(store.session_for_room, room_name)
    targets: set[str] = set()
    if session and session.assigned_teammate_id:
        targets.add(str(session.assigned_teammate_id))
    event_name = "call:participant:joined" if event == "joined" else "call:participant:left"
    payload = {"room_name": room_name, "identity": identity, "name": name, "role": role}
    for uid in targets:
        await sio.emit(event_name, payload, room=user_room(uid))
    if room_name:
        await sio.emit(event_name, payload, room=room_group(room_name))


async def _fetch_livekit_presence(room_names: list[str]) -> dict[str, set[str] | None] | None:
    if not room_names or not os.getenv("LIVEKIT_URL") or not os.getenv("LIVEKIT_API_KEY") or not os.getenv("LIVEKIT_API_SECRET"):
        return None
    presence: dict[str, set[str] | None] = {}
    try:
        async with api.LiveKitAPI() as lk:
            for rname in room_names:
                try:
                    resp = await lk.room.list_participants(api.ListParticipantsRequest(room=rname))
                    ids: set[str] = set()
                    for p in getattr(resp, "participants", []) or []:
                        raw_meta = getattr(p, "metadata", "") or ""
                        try:
                            parsed = json.loads(raw_meta) if raw_meta else {}
                        except Exception:
                            parsed = {}
                        uid = str(parsed.get("user_id") or "")
                        if uid:
                            ids.add(uid)
                        if getattr(p, "identity", None):
                            ids.add(str(p.identity))
                    presence[rname] = ids
                except Exception as exc:
                    msg = str(exc).lower()
                    if "not_found" in msg or "not found" in msg or "404" in msg:
                        presence[rname] = None
        return presence
    except Exception:
        return None


async def sweep_expired_calls() -> list[dict]:
    expired = await asyncio.to_thread(support_portal.expire_due_invitations)
    for item in expired:
        _cancel_timer(item["invitation_id"])
        if item["user_id"]:
            await sio.emit(
                "call:timeout",
                {
                    "invitation_id": item["invitation_id"],
                    "room_name": item["room_name"],
                    "status": "EXPIRED",
                },
                room=user_room(item["user_id"]),
            )
        if item["room_name"]:
            if item.get("invitation_kind") == "SPECIALIST_INVITE":
                await sio.emit(
                    "specialist:invite_updated",
                    {
                        "invitation_id": item["invitation_id"],
                        "session_id": item.get("session_id", ""),
                        "room_name": item["room_name"],
                        "status": "EXPIRED",
                        "teammate_id": item.get("user_id", ""),
                        "teammate_name": item.get("teammate_name", ""),
                    },
                    room=room_group(item["room_name"]),
                )
            else:
                await dispatch_next_for_room(item["room_name"])
    try:
        open_rooms = await asyncio.to_thread(support_portal.open_accepted_rooms)
        presence = await _fetch_livekit_presence(open_rooms) if open_rooms else None
        await asyncio.to_thread(
            support_portal.reconcile_stale_reservations,
            room_presence=presence,
            heartbeats=dict(_heartbeats),
        )
    except Exception as exc:
        log.debug("stale reservation sweep skipped: %s", exc)
    return expired


def start_sweeper() -> None:
    global _sweeper_task
    if _sweeper_task and not _sweeper_task.done():
        return

    async def _loop():
        tick = 0
        while True:
            try:
                await asyncio.sleep(2)
                await sweep_expired_calls()
                tick += 1
                if tick % 7 == 0:
                    from . import scheduling
                    await asyncio.to_thread(scheduling.process_due_reminders_and_noshows)
            except asyncio.CancelledError:
                return
            except Exception:
                log.exception("incoming call timeout sweeper error")

    try:
        _sweeper_task = asyncio.get_running_loop().create_task(_loop())
    except RuntimeError:
        pass


def stop_sweeper() -> None:
    global _sweeper_task
    if _sweeper_task and not _sweeper_task.done():
        _sweeper_task.cancel()
    _sweeper_task = None
    for task in list(_timeout_tasks.values()):
        if not task.done():
            task.cancel()
    _timeout_tasks.clear()
