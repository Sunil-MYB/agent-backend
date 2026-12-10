"""Human-in-the-loop: pick the right owner, check their calendar, alert them or book a slot."""
import asyncio
import hashlib
import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx

from . import gcal
from .notify import notify_owner

log = logging.getLogger("metamate.escalation")
TEAM_FILE = Path(__file__).resolve().parent.parent / "team.json"


@dataclass
class Member:
    id: str
    name: str
    role: str
    email: str
    topics: list[str]
    timezone: str = "Asia/Kolkata"
    working_hours: tuple[int, int] = (9, 18)
    calendar_id: str = ""
    user_id: str = ""
    ignore_hours: bool = False

    @property
    def calendar(self) -> str:
        return self.calendar_id or self.email


def _file_team() -> list[Member]:
    rows = json.loads(TEAM_FILE.read_text(encoding="utf-8"))
    return [Member(**{k: v for k, v in row.items() if k in Member.__dataclass_fields__}) for row in rows]


def load_team() -> list[Member]:
    """Prefer AVAILABLE teammates in Postgres. Fall back to team.json only if the database is off."""
    try:
        from .store import team_members
        members = team_members()
    except Exception:
        log.exception("database team lookup failed")
        members = None
    if members is None:
        return _file_team()
    return [Member(**row) for row in members]


def pick_owner(topic: str, reason: str = "") -> Member | None:
    team = load_team()
    if not team:
        return None
    text = f"{topic} {reason}".lower()
    scored = sorted(team, key=lambda m: -sum(t in text for t in m.topics))
    best = scored[0]
    if not any(t in text for t in best.topics):
        return None
    return best


def _in_hours(m: Member, start: datetime, end: datetime) -> bool:
    tz = ZoneInfo(m.timezone)
    s, e = start.astimezone(tz), end.astimezone(tz)
    lo, hi = m.working_hours
    return s.weekday() < 5 and s.date() == e.date() and lo <= s.hour and (e.hour < hi or (e.hour == hi and e.minute == 0))


def _overlaps(start, end, blocks) -> bool:
    return any(s < end and start < e for s, e in blocks)


async def _free_now_and_next_slot(m: Member) -> tuple[bool, datetime | None]:
    now = datetime.now(timezone.utc)
    horizon = now + timedelta(days=4)
    blocks = []
    if gcal.connected():
        try:
            blocks = await gcal.busy_blocks(m.calendar, now, horizon)
        except Exception as e:  # calendar trouble must never break the call
            log.warning("calendar check failed for %s: %s", m.name, e)
    window = (now, now + timedelta(minutes=30))
    if m.ignore_hours or os.getenv("TEAM_ALWAYS_AVAILABLE", "").lower() == "true":
        free_now = not _overlaps(window[0], window[1], blocks)
    else:
        free_now = _in_hours(m, window[0], window[1]) and not _overlaps(window[0], window[1], blocks)
    # next free 30-min slot on a half-hour boundary
    slot = (now + timedelta(minutes=60)).replace(second=0, microsecond=0)
    slot = slot.replace(minute=0 if slot.minute < 30 else 30)
    while slot < horizon:
        end = slot + timedelta(minutes=30)
        if _in_hours(m, slot, end) and not _overlaps(slot, end, blocks):
            return free_now, slot
        slot += timedelta(minutes=30)
    return free_now, None


def _record(room: str, owner: Member, reason: str, question: str = "") -> str | None:
    try:
        from .store import record_escalation
        return record_escalation(room, owner.user_id, reason, question or reason)
    except Exception:
        log.exception("could not store escalation")
        return None


async def _notify_incoming_call(invitation_id: str) -> None:
    if not invitation_id:
        return
    backend = os.getenv("BACKEND_INTERNAL_URL", "http://localhost:8000").rstrip("/")
    key = hashlib.sha256(("metamate-internal:" + os.getenv("LIVEKIT_API_SECRET", "")).encode()).hexdigest()
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            await client.post(
                f"{backend}/api/internal/calls/incoming",
                headers={"x-internal-key": key},
                json={"invitation_id": invitation_id},
            )
    except Exception as exc:
        log.debug("could not notify socket server for incoming call %s: %s", invitation_id, exc)


async def request_human(*, topic: str, reason: str, room: str, prospect: dict) -> dict:
    from .support_portal import handoff_owner

    kind, person = await asyncio.to_thread(handoff_owner, room)
    if kind == "none":
        return {"mode": "none", "owner": "", "role": "", "topic": topic, "reason": reason}
    if kind == "owner" and person is not None:
        owner = Member(
            id=str(person.id),
            name=person.full_name,
            role=person.department or "Support",
            email=person.email,
            topics=[],
            user_id=str(person.id),
            ignore_hours=True,
        )
    else:
        owner = await asyncio.to_thread(pick_owner, topic, reason)
    if owner is None:
        return {"mode": "none", "owner": "", "role": "", "topic": topic, "reason": reason}
    free_now, next_slot = await _free_now_and_next_slot(owner)
    who = prospect.get("name") or "A prospect"
    company = f" ({prospect['company']})" if prospect.get("company") else ""
    frontend = os.getenv("FRONTEND_URL", "http://localhost:3000").rstrip("/")

    if free_now:
        link = f"{frontend}/call/{room}?role=teammate&name={quote(owner.name)}"
        await notify_owner(
            f"*MetaMate needs you on a live demo* :wave:\n*{who}{company}* asked about *{topic}*.\n"
            f"> {reason}\nAssigned owner: *{owner.name}* ({owner.role}). Please join now.",
            link,
        )
        escalation_id = await asyncio.to_thread(_record, room, owner, reason, prospect.get("last_question") or reason)
        if escalation_id:
            await _notify_incoming_call(escalation_id)
        return {"mode": "live", "owner": owner.name, "role": owner.role, "topic": topic, "reason": reason,
                "escalation_id": escalation_id}

    event_link = ""
    when_text = "a time that suits you"
    if next_slot:
        when_text = next_slot.astimezone(ZoneInfo(owner.timezone)).strftime("%A %d %b, %I:%M %p")
        if gcal.connected():
            try:
                event_link = await gcal.create_event(
                    summary=f"Follow-up demo: {who}{company} x {owner.name}",
                    description=f"Booked by MetaMate during a live demo.\nTopic: {topic}\nQuestion: {reason}",
                    start=next_slot, minutes=30,
                    attendees=[owner.email, prospect.get("email", "")],
                )
            except Exception as e:
                log.warning("could not create calendar event: %s", e)
    await notify_owner(
        f"*MetaMate booked a follow-up* :calendar:\n*{who}{company}* asked about *{topic}*.\n"
        f"> {reason}\nOwner: *{owner.name}* ({owner.role}) - {when_text}.",
        event_link or None, "Open event",
    )
    return {"mode": "scheduled", "owner": owner.name, "role": owner.role, "topic": topic,
            "reason": reason, "when": when_text, "event_link": event_link,
            "invite_sent": bool(event_link)}
