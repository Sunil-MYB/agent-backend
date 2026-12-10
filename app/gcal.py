"""Google Calendar: free/busy check + real event with invites.

One-time setup: put an OAuth "Desktop app" client file at backend/google_credentials.json,
then run `python -m app.google_auth` to create backend/google_token.json.
"""
import asyncio
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

log = logging.getLogger("metamate.gcal")

BASE = Path(__file__).resolve().parent.parent
TOKEN = BASE / "google_token.json"
SCOPES = ["https://www.googleapis.com/auth/calendar"]

_service = None


def connected() -> bool:
    return TOKEN.exists()


def _svc():
    global _service
    if _service is None:
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
        from googleapiclient.discovery import build

        creds = Credentials.from_authorized_user_file(str(TOKEN), SCOPES)
        if not creds.valid and creds.refresh_token:
            creds.refresh(Request())
            TOKEN.write_text(creds.to_json())
        _service = build("calendar", "v3", credentials=creds, cache_discovery=False)
    return _service


def _iso(d: datetime) -> str:
    return d.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


async def busy_blocks(calendar_id: str, start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
    def run():
        res = _svc().freebusy().query(body={
            "timeMin": _iso(start), "timeMax": _iso(end), "items": [{"id": calendar_id}],
        }).execute()
        cal = res["calendars"].get(calendar_id, {})
        if cal.get("errors"):
            log.warning("free/busy not visible for %s: %s", calendar_id, cal["errors"])
        return [
            (datetime.fromisoformat(b["start"].replace("Z", "+00:00")),
             datetime.fromisoformat(b["end"].replace("Z", "+00:00")))
            for b in cal.get("busy", [])
        ]
    return await asyncio.to_thread(run)


async def create_event(summary: str, description: str, start: datetime, minutes: int,
                       attendees: list[str]) -> str:
    """Creates the event on the connected account's calendar and emails invites. Returns its link."""
    def run():
        ev = _svc().events().insert(
            calendarId="primary",
            sendUpdates="all",
            body={
                "summary": summary,
                "description": description,
                "start": {"dateTime": _iso(start)},
                "end": {"dateTime": _iso(start + timedelta(minutes=minutes))},
                "attendees": [{"email": a} for a in attendees if a],
            },
        ).execute()
        return ev.get("htmlLink", "")
    return await asyncio.to_thread(run)
