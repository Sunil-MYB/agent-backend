"""Idempotent Support Person departure coordinator, grace timer, and automatic AI takeover."""
from __future__ import annotations

import asyncio
import inspect
import logging
from typing import Awaitable, Callable

log = logging.getLogger("metamate.takeover")


class SupportTakeoverCoordinator:
    """Coordinates Support Person departure grace periods, idempotency, and AI resume."""

    def __init__(
        self,
        *,
        room_name: str,
        grace_seconds: float = 10.0,
        notify_left_fn: Callable[[str, str], Awaitable[None]],
        mark_left_db_fn: Callable[..., Awaitable[bool]],
        is_meeting_active_fn: Callable[[], Awaitable[bool]],
        resume_media_fn: Callable[[], Awaitable[None]],
        get_context_fn: Callable[[], Awaitable[str]],
        resume_ai_fn: Callable[[str, str], Awaitable[None]],
        on_resume_succeeded_fn: Callable[[str], Awaitable[None]],
        on_resume_failed_fn: Callable[[str, Exception], Awaitable[None]],
    ) -> None:
        self.room_name = room_name
        self.grace_seconds = max(0.0, float(grace_seconds))
        self._notify_left = notify_left_fn
        self._mark_left_db = mark_left_db_fn
        self._is_meeting_active = is_meeting_active_fn
        self._resume_media = resume_media_fn
        self._get_context = get_context_fn
        self._resume_ai = resume_ai_fn
        self._on_resume_succeeded = on_resume_succeeded_fn
        self._on_resume_failed = on_resume_failed_fn

        self.active_teammates: dict[str, dict[str, str]] = {}
        self.explicit_leaving: set[str] = set()
        self.pending_tasks: dict[str, asyncio.Task] = {}
        self.processed_departures: set[str] = set()
        self.cancelled = False
        self._lock = asyncio.Lock()

    def active_identities(self) -> set[str]:
        return set(self.active_teammates.keys())

    async def cancel_all(self) -> None:
        async with self._lock:
            self.cancelled = True
            for task in list(self.pending_tasks.values()):
                if not task.done():
                    task.cancel()
            self.pending_tasks.clear()

    async def mark_explicit_leaving(self, identity: str, user_id: str = "") -> None:
        async with self._lock:
            if identity:
                self.explicit_leaving.add(identity)
            if user_id:
                self.explicit_leaving.add(user_id)

    async def handle_join(self, identity: str, name: str, user_id: str = "") -> bool:
        """Register connected teammate; cancel any grace timer for the reconnecting teammate."""
        reconnected = False
        key = user_id or identity
        async with self._lock:
            self.active_teammates[identity] = {"name": name or "Support", "user_id": user_id}
            self.processed_departures.discard(identity)
            self.explicit_leaving.discard(identity)
            if user_id:
                self.explicit_leaving.discard(user_id)
            task = self.pending_tasks.pop(key, None)
            if not task and key != identity:
                task = self.pending_tasks.pop(identity, None)
            if task and not task.done():
                task.cancel()
                reconnected = True
        return reconnected

    async def handle_disconnect(
        self,
        identity: str,
        name: str,
        *,
        user_id: str = "",
        disconnect_reason: str = "",
    ) -> None:
        reason_up = (disconnect_reason or "").upper()
        key = user_id or identity
        should_finalize_now = False

        async with self._lock:
            if self.cancelled or identity in self.processed_departures:
                return
            was_tracked = identity in self.active_teammates
            self.active_teammates.pop(identity, None)
            if not was_tracked and key not in self.explicit_leaving and identity not in self.explicit_leaving:
                return

            intentional = (
                identity in self.explicit_leaving
                or (bool(user_id) and user_id in self.explicit_leaving)
                or "CLIENT_INITIATED" in reason_up
                or self.grace_seconds == 0.0
            )
            if intentional:
                self.processed_departures.add(identity)
                existing = self.pending_tasks.pop(key, None)
                if existing and not existing.done():
                    existing.cancel()
                should_finalize_now = True

        if should_finalize_now:
            await self._finalize(identity, name or "Support", user_id=user_id)
            return

        async def _grace_wait() -> None:
            try:
                await asyncio.sleep(self.grace_seconds)
                async with self._lock:
                    self.pending_tasks.pop(key, None)
                    if self.cancelled or identity in self.processed_departures:
                        return
                    # Do not finalize if this support person reconnected (same identity or user_id).
                    still_present = identity in self.active_teammates or (
                        bool(user_id)
                        and any(info.get("user_id") == user_id for info in self.active_teammates.values())
                    )
                    if still_present:
                        return
                    self.processed_departures.add(identity)
                await self._finalize(identity, name or "Support", user_id=user_id)
            except asyncio.CancelledError:
                return

        async with self._lock:
            if self.cancelled or identity in self.processed_departures:
                return
            prev = self.pending_tasks.pop(key, None)
            if prev and not prev.done():
                prev.cancel()
            self.pending_tasks[key] = asyncio.create_task(_grace_wait())

    async def _finalize(self, identity: str, name: str, *, user_id: str = "") -> None:
        if self.cancelled:
            return
        try:
            await self._notify_left(identity, name)
        except Exception as exc:
            log.debug("participant left webhook failed for %s: %s", identity, exc)

        try:
            sig = inspect.signature(self._mark_left_db)
            positional = [
                p for p in sig.parameters.values()
                if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
            ]
            has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values())
            if has_varargs or len(positional) >= 2:
                active_ok = await self._mark_left_db(name, user_id)
            else:
                active_ok = await self._mark_left_db(name)
        except (TypeError, ValueError):
            active_ok = await self._mark_left_db(name)
        if not active_ok or self.cancelled:
            log.info("skipping AI takeover in %s because meeting already ended", self.room_name)
            return

        async with self._lock:
            if self.cancelled or self.active_teammates or self.pending_tasks:
                return

        try:
            await self._resume_media()
        except Exception as exc:
            log.warning("resume media failed for %s: %s", self.room_name, exc)

        if self.cancelled or not await self._is_meeting_active():
            return

        context_text = ""
        try:
            context_text = await self._get_context()
        except Exception as exc:
            log.debug("could not read transcript context for %s: %s", self.room_name, exc)

        if self.cancelled or not await self._is_meeting_active():
            return

        try:
            await self._resume_ai(name, context_text)
            await self._on_resume_succeeded(name)
        except Exception as exc:
            log.warning("AI takeover reply failed for %s: %s", self.room_name, exc)
            await self._on_resume_failed(name, exc)
