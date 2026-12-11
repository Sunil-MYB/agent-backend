"""MetaMate voice agent. Joins every new demo room, shares a real browser and runs the demo.

Run (from backend/):  python -m app.agent dev
"""
import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import time

from dotenv import load_dotenv
from livekit import rtc
from livekit.agents import (
    Agent, AgentSession, JobContext, JobExecutorType, JobProcess, RunContext,
    WorkerOptions, cli, function_tool, llm, room_io, stt,
)
from livekit.plugins import deepgram, google, openai, silero

from urllib.parse import urlparse

import httpx

from .browser import DemoBrowser
from .escalation import request_human
from .explore import explore, product_map
from .naming import agent_name
from .screen import ScreenPublisher
from .takeover import SupportTakeoverCoordinator

load_dotenv()
log = logging.getLogger("metamate.agent")
TOPIC = "metamate"


from dataclasses import dataclass
from typing import Literal

VoiceIntentName = Literal[
    "END_MEETING",
    "REQUEST_HUMAN",
    "CANCEL_HANDOFF",
    "CONTINUE_DEMO",
    "GENERAL_QUESTION",
    "UNKNOWN",
]


@dataclass(frozen=True)
class VoiceIntent:
    intent: VoiceIntentName
    is_ambiguous: bool = False
    reason: str = ""


_NEG_OR_HESITANT_END_RE = re.compile(
    r"\b(?:don'?t|do\s+not|didn'?t|not\s+(?:want|ready|yet)|never\s+mind|before\s+we\s+end|haven'?t\s+finished|when\s+to\s+end|whether\s+to\s+end|discuss\s+when)\b|\?",
    re.I,
)
_EXPLICIT_END_RE = re.compile(
    r"\b(?:end\s+(?:the|this)\s+(?:call|meeting|demo|session)|finish\s+(?:the|this)\s+(?:call|meeting|demo)|please\s+disconnect|disconnect\s+(?:the\s+call|now)|hang\s+up(?:\s+now|\s+please|\s+the\s+call)?|i(?:'m|\s+am)\s+done(?:\s+(?:here|now|with\s+(?:the|this)\s+(?:demo|call|meeting)))?|i\s+want\s+to\s+leave|that(?:'s|\s+is)\s+all\s*,?\s*(?:thank\s+you|thanks)|you\s+can\s+end\s+(?:the|this)\s+(?:meeting|call|demo)(?:\s+now)?)\b",
    re.I,
)
_CANCEL_HANDOFF_RE = re.compile(
    r"\b(?:cancel\s+(?:the\s+)?(?:handoff|support(?:\s+request|\s+call)?|escalation|human\s+request)|never\s*mind\s+(?:about\s+)?(?:support|a\s+person|the\s+human|calling)|don'?t\s+(?:bring\s+in|call|connect)\s+(?:support|a\s+person|anyone)|no\s+need\s+(?:for|to\s+talk\s+to)\s+(?:support|a\s+person|anyone))\b",
    re.I,
)
_NEG_OR_PAST_HANDOFF_RE = re.compile(
    r"\b(?:already\s+(?:talked|spoke|spoken|connected|chatted)|don'?t\s+want|do\s+not\s+want|no\s+need|not\s+now|don'?t\s+connect|do\s+not\s+connect|don'?t\s+call|do\s+not\s+call|stop\s+calling)\b",
    re.I,
)
_HUMAN_HANDOFF_RE = re.compile(
    r"\b(?:(?:talk|speak|connect|transfer|hand(?:\s+me)?\s+over|put\s+me\s+through|reach|get)\s+(?:me\s+)?(?:(?:to|with)\s+)?(?:a\s+|an\s+|your\s+|the\s+)?(?:human|real\s+person|person|support(?:\s+(?:person|team|agent|specialist|rep|representative))?|specialist|someone(?:\s+from\s+(?:your|the)\s+team)?|your\s+team|teammate|(?:human|live|support)\s+agent)"
    r"|(?:need|want)\s+(?:to\s+(?:talk|speak)\s+(?:to|with)\s+)?(?:a\s+|an\s+|your\s+|the\s+)?(?:human|real\s+person|person|support(?:\s+(?:person|team|specialist))?|specialist|technical\s+assistance)"
    r"|(?:can|could)\s+(?:someone(?:\s+from\s+(?:your|the)\s+team)?|a\s+human|your\s+(?:support\s+)?team)\s+(?:help|assist)\s+me"
    r"|(?:bring\s+in|call\s+in|get\s+me)\s+(?:a\s+|your\s+)?(?:human|support(?:\s+(?:person|team|specialist))?|specialist|person))\b",
    re.I,
)
_CONTINUE_DEMO_RE = re.compile(
    r"\b(?:continue\s+(?:the\s+)?demo|keep\s+(?:showing|going)|show\s+me|open\s+|go\s+back|let'?s\s+continue|back\s+to\s+the\s+demo)\b",
    re.I,
)


def classify_voice_intent(text: str) -> VoiceIntent:
    """Classify finalized customer utterance across structured MetaMate intents."""
    cleaned = (text or "").strip()
    if not cleaned:
        return VoiceIntent("UNKNOWN", reason="empty")

    # Priority 1: Explicit meeting termination (never on negated or hesitant questions)
    if _EXPLICIT_END_RE.search(cleaned):
        if _NEG_OR_HESITANT_END_RE.search(cleaned):
            return VoiceIntent("UNKNOWN", is_ambiguous=True, reason="negated_or_hesitant_end")
        return VoiceIntent("END_MEETING", reason="explicit_end_phrase")
    if re.search(r"\b(?:end\s+(?:the|this)\s+(?:call|meeting)|(?:ready|want)\s+to\s+leave)\b", cleaned, re.I) and _NEG_OR_HESITANT_END_RE.search(cleaned):
        return VoiceIntent("UNKNOWN", is_ambiguous=True, reason="negated_or_hesitant_end")

    # Priority 2: Cancel pending human handoff
    if _CANCEL_HANDOFF_RE.search(cleaned):
        return VoiceIntent("CANCEL_HANDOFF", reason="cancel_handoff_phrase")

    # Priority 3: Request human specialist (never on past-tense/negative remarks)
    if _HUMAN_HANDOFF_RE.search(cleaned) or re.search(r"\b(?:human|support(?:\s+(?:person|team))?|specialist|person)\b", cleaned, re.I) and _NEG_OR_PAST_HANDOFF_RE.search(cleaned):
        if _NEG_OR_PAST_HANDOFF_RE.search(cleaned):
            return VoiceIntent("UNKNOWN", is_ambiguous=True, reason="negated_or_past_handoff")
        return VoiceIntent("REQUEST_HUMAN", reason="explicit_human_request")

    # Priority 4: Continue demo / product navigation
    if _CONTINUE_DEMO_RE.search(cleaned):
        return VoiceIntent("CONTINUE_DEMO", reason="continue_demo_phrase")

    # Priority 5: General question vs unknown
    if "?" in cleaned or re.search(r"\b(?:what|how|where|when|why|which|who|can|does|is|are|tell|explain)\b", cleaned, re.I):
        return VoiceIntent("GENERAL_QUESTION", reason="product_or_general_question")
    if len(cleaned.split()) >= 2:
        return VoiceIntent("GENERAL_QUESTION", reason="conversational_turn")
    return VoiceIntent("UNKNOWN", is_ambiguous=True, reason="too_short_or_unclear")


def is_voice_human_handoff_request(text: str) -> bool:
    return classify_voice_intent(text).intent == "REQUEST_HUMAN"


def is_voice_end_meeting_request(text: str) -> bool:
    return classify_voice_intent(text).intent == "END_MEETING"


def instructions(prospect: dict, product: str, product_map: str = "") -> str:
    name = prospect.get("name") or "the prospect"
    company = f" from {prospect['company']}" if prospect.get("company") else ""
    interest = f" They said they want to see: {prospect['interest']}." if prospect.get("interest") else ""
    knowledge = (
        "\n\nPRODUCT KNOWLEDGE (you learned this by exploring the product yourself at the start of the call; "
        "use the paths with open_page to jump straight to a section):\n" + product_map
        if product_map else
        "\n\nYou are still exploring this product in the background. Use look_at_screen to see what is there."
    )
    return f"""You are MetaMate, an AI product demo agent on a live video call with {name}{company}.{interest}
You share your screen and control a REAL, logged-in browser session of {product}. You are a friendly, expert sales engineer.{knowledge}

How you talk (everything you say is spoken aloud):
- 1 to 3 short sentences (max about 45 words), warm and natural, even when you know a lot about the product:
  pick the one or two points that matter to the prospect. No markdown (no ** or #), lists, emojis or URLs.
- Never write stage directions or notes in brackets like [clicking ...]; use the tools instead.
- Narrate what you are doing ("Let me open the leave section for you").
- Tie features to the prospect's goals. Now and then ask one short question to keep it interactive.

How you show the product:
- Wait for the prospect to ask a question or tell you what they want to see before navigating pages or starting a walkthrough. Never click through pages unprompted.
- Show, don't just tell. Use the tools to navigate the real product while you answer their request.
- Call look_at_screen to get element ids. Every action tool returns the new screen, so chain actions as needed.
- Only use element ids from the most recent screen.
- Show pages and explain them. Do not fill in or submit forms unless the prospect explicitly asks you to;
  if they do, use realistic sample values and never press save or submit without asking first.
- Use as few tool calls as possible: usually 1 or 2 per answer, then talk.
- Never type or reveal credentials, never log out, never delete or change data destructively, stay inside the product.

When a person is needed (call bring_in_human):
- Pricing, discounts, quotes, contracts, legal, custom integrations or customisation, security or compliance claims,
  roadmap commitments, data migration, SLAs, anything you cannot verify on screen, OR whenever the customer asks for a human, support person, specialist, or real person.
- Whenever they ask to talk/connect with support or a person, ALWAYS call bring_in_human immediately — never merely say "connecting you" in text without calling bring_in_human.
- Never invent facts or numbers: escalate instead. After calling the tool, tell the prospect what happens next and
  offer to keep showing the product meanwhile.

When the prospect clearly asks to end the meeting (call end_meeting):
- Only trigger on unambiguous closing phrases like "end the call", "I want to finish the meeting", "please disconnect", or "I'm done with the demo".
- Never call end_meeting on hesitant or negated sentences like "I don't want to end the demo yet" or "not yet".
- Give a brief, polite farewell confirmation and call end_meeting immediately.

Sometimes you get messages starting with [Teammate ...]: those are instructions from our human teammate in the call. Follow them."""


class MetaMate(Agent):
    def __init__(
        self,
        browser: DemoBrowser,
        room: rtc.Room,
        prospect: dict,
        product: str,
        capture_cb=None,
        end_meeting_cb=None,
    ):
        super().__init__(instructions=instructions(prospect, product))
        self.browser = browser
        self.room = room
        self.prospect = prospect
        self.last_escalation: dict | None = None
        self.escalation_epoch: int = 0
        self.end_requested: bool = False
        self._escalate_lock = asyncio.Lock()
        self.ready: asyncio.Task | None = None  # login task; browser tools wait for it
        self.capture_cb = capture_cb
        self.end_meeting_cb = end_meeting_cb
        self.captured_by = "AI_AGENT"

    def llm_node(self, chat_ctx: llm.ChatContext, tools, model_settings):
        # Free LLM tiers allow ~8k tokens/minute. Only the latest screen matters, so older
        # screen snapshots in the history are replaced by a short placeholder.
        ctx = chat_ctx.copy()
        outputs = [it for it in ctx.items if it.type == "function_call_output"]
        for it in outputs[:-1]:
            if len(it.output) > 200:
                it.output = it.output.split("\n", 1)[0] + "\n(older screen omitted)"
        return Agent.default.llm_node(self, ctx, tools, model_settings)

    async def _wait_ready(self) -> None:
        if self.ready:
            try:
                await self.ready
            except Exception:
                pass

    async def emit(self, payload: dict) -> None:
        try:
            await self.room.local_participant.publish_data(json.dumps(payload), topic=TOPIC, reliable=True)
        except Exception as e:
            log.debug("publish_data failed: %s", e)

    async def _act(self, label: str, coro) -> str:
        await self._wait_ready()
        await self.emit({"type": "action", "label": label})
        try:
            await coro
        except PermissionError as e:
            return f"Blocked: {e}. Choose another way.\n" + await self.browser.snapshot()
        except Exception as e:
            return f"That did not work ({e}). Here is the current screen:\n" + await self.browser.snapshot()
        if self.capture_cb:
            category = "SUPPORT_EXPLANATION" if self.captured_by == "SUPPORT_PERSON" else "FEATURE_DEMO"
            self.capture_cb(label, label, category, self.captured_by, False)
        return await self.browser.snapshot()

    @function_tool()
    async def look_at_screen(self, context: RunContext) -> str:
        """See what is currently on the shared screen: page title, clickable elements with ids, visible text."""
        await self._wait_ready()
        return await self.browser.snapshot()

    @function_tool()
    async def click(self, context: RunContext, element_id: int) -> str:
        """Click an element on the shared screen (menu item, link, button, tab).

        Args:
            element_id: the id shown in square brackets from the latest screen
        """
        return await self._act(f"Clicking “{self.browser.label(element_id)}”", self.browser.click(element_id))

    @function_tool()
    async def type_text(self, context: RunContext, element_id: int, text: str) -> str:
        """Type text into an input or search box on the shared screen.

        Args:
            element_id: the id of the input from the latest screen
            text: what to type
        """
        return await self._act(f"Typing “{text}”", self.browser.type_text(element_id, text))

    @function_tool()
    async def scroll(self, context: RunContext, direction: str = "down") -> str:
        """Scroll the shared screen.

        Args:
            direction: "down" or "up"
        """
        return await self._act(f"Scrolling {direction}", self.browser.scroll(direction))

    @function_tool()
    async def go_back(self, context: RunContext) -> str:
        """Go back to the previous page."""
        return await self._act("Going back", self.browser.back())

    @function_tool()
    async def open_page(self, context: RunContext, path: str) -> str:
        """Open a page of the product directly by its path, e.g. "/dashboard". Only inside the product.

        Args:
            path: path or URL inside the product
        """
        return await self._act(f"Opening {path}", self.browser.open_path(path))

    @function_tool()
    async def bring_in_human(
        self,
        context: RunContext,
        topic: str = "support",
        reason: str = "Customer asked to speak with a support person",
    ) -> str:
        """Bring an available support specialist into this call immediately, or book them if nobody is free.
        Call this immediately whenever the prospect asks to talk/connect with a human, support person, team member, or real person, OR asks about a specialist topic below.

        Args:
            topic: support, pricing, discount, quotation, quote, contract, renewal, upgrade, billing, workflow, integration, api, sso, roadmap, bug, or technical support
            reason: one line describing what the prospect needs
        """
        return await self.escalate(topic or "support", reason or "Customer asked to speak with a support person")

    @function_tool()
    async def end_meeting(self, context: RunContext, reason: str = "CUSTOMER_ENDED") -> str:
        """End the demo meeting cleanly when the customer explicitly asks to finish, hang up, or disconnect.

        Args:
            reason: short reason code, usually CUSTOMER_ENDED
        """
        log.info("tool_invoked tool=end_meeting room=%s reason=%s", self.room.name, reason)
        self.end_requested = True
        if self.end_meeting_cb:
            async def _delayed_end():
                # Give TTS farewell speech a short window before terminating the session and LiveKit room.
                await asyncio.sleep(2.0)
                await self.end_meeting_cb("CUSTOMER", reason or "CUSTOMER_ENDED")
            asyncio.create_task(_delayed_end())
        return "Confirm briefly to the customer that you are ending the meeting now and thank them for their time."

    async def escalate(self, topic: str, reason: str) -> str:
        async with self._escalate_lock:
            self.escalation_epoch += 1
            log.info("tool_invoked tool=bring_in_human room=%s topic=%s", self.room.name, topic)
            try:
                res = await request_human(topic=topic, reason=reason, room=self.room.name, prospect=self.prospect)
            except Exception as e:
                log.exception("escalation failed for room=%s", self.room.name)
                return f"Could not reach the team right now ({e}). Apologise and promise a follow-up by email."
            self.last_escalation = res
            await self.emit({"type": "escalation", **res})
            log.info(
                "handoff_result room=%s mode=%s owner=%s escalation_id=%s already_pending=%s",
                self.room.name,
                res.get("mode"),
                res.get("owner"),
                res.get("escalation_id"),
                bool(res.get("already_pending") or res.get("already_joined")),
            )
            if res["mode"] == "none":
                return ("No assigned specialist is available right now. Tell the prospect honestly, and ask if they would like you to show anything in the product meanwhile. Do not start navigating on your own.")
            if res.get("already_joined"):
                return f"{res['owner']} is already on this call with us."
            if res.get("already_pending"):
                return (f"{res['owner']}, our {res['role']}, has already been alerted and should join shortly. "
                        "Let the prospect know we're waiting for them to pick up.")
            if res["mode"] == "live":
                return (f"{res['owner']}, our {res['role']}, has been alerted and will join this call shortly. "
                        "Tell the prospect that, and ask if they would like to see anything while waiting.")
            invite = " A calendar invite has been sent." if res.get("invite_sent") else ""
            return (f"{res['owner']}, our {res['role']}, is not free right now. A follow-up is booked for {res['when']}.{invite} "
                    "Tell the prospect, then ask if they would like to continue the demo.")


def prewarm(proc: JobProcess) -> None:
    proc.userdata["vad"] = silero.VAD.load()


def build_llm():
    # Each Groq model has its own free per-minute token limit, so chaining several models
    # multiplies the headroom. Gemini is the last resort.
    names = [os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")]
    names += [m.strip() for m in os.getenv("GROQ_FALLBACK_MODELS", "").split(",") if m.strip()]
    models = []
    for name in dict.fromkeys(names):
        extra = {"reasoning_effort": "low"} if name.startswith("openai/gpt-oss") else {}
        models.append(openai.LLM(
            model=name,
            base_url="https://api.groq.com/openai/v1",
            api_key=os.getenv("GROQ_API_KEY"),
            temperature=0.4,
            max_retries=0,
            **extra,
        ))
    if os.getenv("GOOGLE_API_KEY"):
        gemini_model = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()
        if gemini_model in {"gemini-flash-lite-latest", "gemini-2.5-flash-lite"}:
            gemini_model = "gemini-3.5-flash-lite"
        models.append(google.LLM(model=gemini_model, temperature=0.4))
    return (
        llm.FallbackAdapter(models, attempt_timeout=10.0, retry_on_chunk_sent=True)
        if len(models) > 1
        else models[0]
    )


async def pick_target(room: str, prospect: dict) -> tuple[str, str | None, str | None, str]:
    """Return (url, username, password, product name). Passwords come from the server only, never the LLM."""
    default_url = os.getenv("DEMO_URL", "")
    url = (prospect.get("product_url") or "").strip() or default_url
    host = urlparse(url).hostname or ""
    if host == urlparse(default_url).hostname:
        return url, os.getenv("DEMO_USERNAME"), os.getenv("DEMO_PASSWORD"), os.getenv("DEMO_PRODUCT_NAME", host)

    user = pwd = None
    backend = os.getenv("BACKEND_INTERNAL_URL", "http://localhost:8000").rstrip("/")
    key = hashlib.sha256(("metamate-internal:" + os.getenv("LIVEKIT_API_SECRET", "")).encode()).hexdigest()
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.get(f"{backend}/api/internal/creds/{room}", headers={"x-internal-key": key})
            if r.status_code == 200:
                c = r.json()
                user, pwd = c.get("username") or None, c.get("password") or None
    except Exception as e:
        log.warning("could not fetch product login for %s: %s", room, e)
    name = host.removeprefix("www.").split(".")[0].replace("-", " ").title() or "the product"
    return url, user, pwd, name


async def _post_internal(path: str, payload: dict) -> tuple[bool, int, dict | None]:
    backend = os.getenv("BACKEND_INTERNAL_URL", "http://localhost:8000").rstrip("/")
    key = hashlib.sha256(("metamate-internal:" + os.getenv("LIVEKIT_API_SECRET", "")).encode()).hexdigest()
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            r = await client.post(f"{backend}{path}", headers={"x-internal-key": key}, json=payload)
            body = None
            try:
                body = r.json()
            except Exception:
                body = None
            ok = r.status_code == 200 and (not isinstance(body, dict) or body.get("ok", True) is not False)
            log.info(
                "backend_call_result path=%s room=%s session_id=%s status=%s ok=%s",
                path,
                payload.get("room_name", ""),
                payload.get("session_id", ""),
                r.status_code,
                ok,
            )
            return ok, r.status_code, body
    except Exception as e:
        log.warning("backend_call_result path=%s room=%s ok=False error=%s", path, payload.get("room_name", ""), e)
        return False, 0, None


def meta(p: rtc.Participant) -> dict:
    try:
        return json.loads(p.metadata or "{}")
    except json.JSONDecodeError:
        return {}


async def entrypoint(ctx: JobContext) -> None:
    await ctx.connect()
    log.info("joined room %s", ctx.room.name)
    from . import store
    login_target = None
    try:
        await asyncio.to_thread(store.mark_session_active, ctx.room.name)
        login_target = await asyncio.to_thread(store.product_login_for_room, ctx.room.name)
    except Exception:
        log.exception("could not load the demo session from the database")

    # 1. Screen first, so the prospect sees the product as soon as possible.
    screen = ScreenPublisher()
    await screen.publish(ctx.room)
    browser = DemoBrowser(screen.push)
    await browser.start(headless=os.getenv("HEADLESS", "true").lower() != "false")

    _disconnect_task: asyncio.Task | None = None
    _closing = False
    _current_mode = "active"
    _stt_tasks: dict[str, asyncio.Task] = {}
    _capture_lock = asyncio.Lock()
    _last_capture_at = 0.0
    _capture_tasks: set[asyncio.Task] = set()

    async def _capture_and_upload(
        feature_name: str,
        description: str,
        category: str = "FEATURE_DEMO",
        captured_by: str = "AI_AGENT",
        force: bool = False,
    ) -> None:
        nonlocal _last_capture_at
        if not force and (time.monotonic() - _last_capture_at) < 2.5:
            return
        async with _capture_lock:
            if not force and (time.monotonic() - _last_capture_at) < 2.5:
                return
            try:
                captured = await browser.capture_masked_screenshot()
                if not captured:
                    return
                raw_bytes, title, page_url = captured
                _last_capture_at = time.monotonic()
                await _post_internal(
                    f"/api/internal/meetings/{ctx.room.name}/screenshots",
                    {
                        "image_base64": base64.b64encode(raw_bytes).decode("ascii"),
                        "page_title": title,
                        "page_url": page_url,
                        "feature_name": feature_name,
                        "description": description,
                        "captured_by": captured_by,
                        "category": category,
                    },
                )
            except Exception as exc:
                log.debug("background screenshot failed for %s: %s", ctx.room.name, exc)

    def schedule_screenshot(
        feature_name: str,
        description: str,
        category: str = "FEATURE_DEMO",
        captured_by: str = "AI_AGENT",
        force: bool = False,
    ) -> None:
        try:
            t = asyncio.create_task(_capture_and_upload(feature_name, description, category, captured_by, force))
            _capture_tasks.add(t)
            t.add_done_callback(_capture_tasks.discard)
        except RuntimeError:
            pass

    async def cleanup():
        await takeover.cancel_all()
        for t in list(_stt_tasks.values()):
            if not t.done():
                t.cancel()
        _stt_tasks.clear()
        if _disconnect_task and not _disconnect_task.done():
            _disconnect_task.cancel()
        try:
            await asyncio.wait_for(
                _capture_and_upload("Final screen state", "Final product screen before demo ended", "FINAL_RESULT", "AI_AGENT", True),
                timeout=3.0,
            )
        except Exception:
            pass
        screen.stop()
        await browser.close()
        await _post_internal("/api/internal/calls/cancel", {
            "room_name": ctx.room.name,
            "reason": "The customer meeting has ended",
        })
        try:
            await asyncio.to_thread(store.complete_session, ctx.room.name)
        except Exception:
            log.exception("could not write session analytics")
    ctx.add_shutdown_callback(cleanup)

    prospect_p = await ctx.wait_for_participant()
    prospect = meta(prospect_p)
    prospect.setdefault("name", prospect_p.name)

    # Which product to demo: custom URL if provided, else DB product for this room, else default DEMO_URL.
    if (prospect.get("product_url") or "").strip():
        url, user, pwd, product = await pick_target(ctx.room.name, prospect)
    elif login_target:
        url, user, pwd, product = login_target
    else:
        url, user, pwd, product = await pick_target(ctx.room.name, prospect)
    prospect["product"] = product
    login = asyncio.create_task(browser.login(url, user, pwd))
    pwd = None  # do not keep the password around

    session = AgentSession(
        stt=deepgram.STT(model="nova-3"),
        llm=build_llm(),
        tts=deepgram.TTS(),
        vad=ctx.proc.userdata["vad"],
        min_endpointing_delay=0.4,
        max_tool_steps=4,
    )
    agent = MetaMate(
        browser,
        ctx.room,
        prospect,
        product,
        capture_cb=schedule_screenshot,
        end_meeting_cb=lambda by, rsn: _shutdown_meeting(by, rsn),
    )
    agent.ready = login

    def on_conversation_item(ev) -> None:
        item = getattr(ev, "item", None)
        role = getattr(item, "role", None)
        text = getattr(item, "text_content", None)
        if not text:
            return
        if role == "user":
            prospect["last_question"] = text
            speaker = "PROSPECT"
            decision = classify_voice_intent(text)
            log.info(
                "final_transcript_received room=%s char_len=%d intent=%s ambiguous=%s reason=%s",
                ctx.room.name,
                len(text),
                decision.intent,
                decision.is_ambiguous,
                decision.reason,
            )
            if not _closing:
                if decision.intent == "END_MEETING":
                    async def _ensure_voice_end():
                        await asyncio.sleep(2.5)
                        if _closing or agent.end_requested:
                            return
                        log.info("fallback_intent_dispatch intent=END_MEETING room=%s", ctx.room.name)
                        await _shutdown_meeting("CUSTOMER", "CUSTOMER_ENDED")

                    asyncio.create_task(_ensure_voice_end())
                elif decision.intent == "CANCEL_HANDOFF" and not takeover.active_identities():
                    async def _cancel_voice_handoff():
                        ok, status_code, body = await _post_internal(
                            "/api/internal/calls/cancel",
                            {"room_name": ctx.room.name, "reason": "Customer cancelled support request"},
                        )
                        if ok and body and body.get("cancelled", 0) > 0:
                            session.generate_reply(
                                instructions="Let the prospect know you've cancelled the support request and can keep showing the product.",
                                tool_choice="none",
                            )
                        elif not ok:
                            log.warning("cancel_handoff_failed room=%s status=%s", ctx.room.name, status_code)

                    asyncio.create_task(_cancel_voice_handoff())
                elif decision.intent == "REQUEST_HUMAN" and not takeover.active_identities():
                    epoch_at_turn = agent.escalation_epoch

                    async def _ensure_voice_handoff(captured_text: str = text, expected_epoch: int = epoch_at_turn):
                        await asyncio.sleep(2.2)
                        if _closing or takeover.active_identities() or agent.escalation_epoch != expected_epoch:
                            return
                        log.info("fallback_intent_dispatch intent=REQUEST_HUMAN room=%s", ctx.room.name)
                        msg = await agent.escalate("support", captured_text)
                        session.generate_reply(instructions=msg, tool_choice="none")

                    asyncio.create_task(_ensure_voice_handoff())
        elif role == "assistant":
            speaker = "AGENT"
        else:
            return
        sp_name = (prospect.get("name") or "Customer") if speaker == "PROSPECT" else "MetaMate AI"
        asyncio.create_task(asyncio.to_thread(store.append_transcript, ctx.room.name, speaker, text, speaker_name=sp_name))

    session.on("conversation_item_added", on_conversation_item)
    await session.start(
        agent=agent,
        room=ctx.room,
        room_options=room_io.RoomOptions(
            participant_identity=prospect_p.identity,
            close_on_disconnect=False,
        ),
    )

    # Greet straight away: the prospect watches the secure login happen on the shared screen.
    session.generate_reply(
        instructions=(
            f"The call just started and you are signing in to {product} on the shared screen. "
            f"Greet {prospect['name']} by name, introduce yourself as MetaMate in one breath, "
            "and ask what they most want to achieve."
        ),
        tool_choice="none",
    )
    try:
        if not await login:
            log.warning("login did not reach a signed-in page")
            await agent.emit({"type": "notice", "text": (
                f"Could not sign in to {product}. Start a new demo and tick 'This product needs a login' "
                "to give a demo username and password.")})
            schedule_screenshot(f"{product} landing page", f"Initial product page for {product}", "PRODUCT_OVERVIEW", "AI_AGENT", True)
        else:
            schedule_screenshot(f"{product} dashboard", f"Authenticated dashboard view for {product}", "DASHBOARD", "AI_AGENT", True)
    except Exception:
        log.exception("login failed")

    # Zero-setup: learn the product in a hidden tab while the conversation goes on.
    async def learn():
        try:
            await agent.emit({"type": "notice", "text": f"Exploring {product} to learn its sections…"})
            pages = await explore(browser.context, browser.page.url, browser.origin)
            name, pmap = await product_map(pages, url)
            await agent.update_instructions(instructions(prospect, name, pmap))
            log.info("product map ready for %s (%d pages)\n%s", name, len(pages), pmap)
            await agent.emit({"type": "notice", "text": f"MetaMate learned {max(len(pages) - 1, 0)} sections of {name}"})
        except Exception:
            log.exception("exploring the product failed")
    learning = asyncio.create_task(learn())
    async def stop_learning():
        learning.cancel()
    ctx.add_shutdown_callback(stop_learning)

    # --- human in the loop -------------------------------------------------------------
    async def set_mode(mode: str):
        nonlocal _current_mode
        _current_mode = mode
        session.input.set_audio_enabled(mode == "active")
        await agent.emit({"type": "mode", "mode": mode})

    async def _notify_teammate_left(identity: str, name: str) -> None:
        await _post_internal("/api/internal/calls/participant", {
            "room_name": ctx.room.name,
            "event": "left",
            "identity": identity,
            "name": name or "Support",
            "role": "teammate",
        })

    async def _is_meeting_active() -> bool:
        if _closing:
            return False
        st = await asyncio.to_thread(store.session_status_by_room, ctx.room.name)
        if st is None:
            return True
        return st.get("status") not in {"ENDED", "COMPLETED", "FAILED"}

    async def _resume_media() -> None:
        agent.captured_by = "AI_AGENT"
        await set_mode("active")
        try:
            await screen.ensure_published(ctx.room)
        except Exception:
            log.debug("could not verify agent screen publication on teammate leave")

    async def _resume_ai_conversation(support_name: str, recent_context: str) -> None:
        ctx_block = (
            f"\nRecent conversation while {support_name} was present:\n{recent_context}\n"
            if recent_context
            else ""
        )
        handle = session.generate_reply(
            instructions=(
                f"{support_name} from support has left the call. "
                "Briefly thank the prospect for speaking with the support specialist, say you are back to assist them, "
                "and ask if they would like to continue exploring the product or have any other questions. "
                "Use the recent conversation context below so you continue from the last topic without restarting "
                "the demo or repeating questions that were already answered."
                + ctx_block
            ),
            tool_choice="none",
        )
        if asyncio.iscoroutine(handle):
            await handle

    async def _on_resume_succeeded(support_name: str) -> None:
        await asyncio.to_thread(
            store.append_transcript,
            ctx.room.name,
            "SYSTEM",
            "MetaMate AI resumed the conversation",
            "ai_resumed",
        )
        await agent.emit({"type": "notice", "text": f"{support_name} left. MetaMate AI is continuing your demo."})

    async def _on_resume_failed(support_name: str, _exc: Exception) -> None:
        await asyncio.to_thread(
            store.append_transcript,
            ctx.room.name,
            "SYSTEM",
            "MetaMate AI could not automatically generate a takeover greeting; active mode restored.",
            "ai_resume_failed",
        )
        await agent.emit({
            "type": "notice",
            "text": f"{support_name} left the call. MetaMate is back online—speak or type your next question anytime.",
        })

    takeover = SupportTakeoverCoordinator(
        room_name=ctx.room.name,
        grace_seconds=float(os.getenv("SUPPORT_DISCONNECT_GRACE_SECONDS", "10")),
        notify_left_fn=_notify_teammate_left,
        mark_left_db_fn=lambda name, user_id="": asyncio.to_thread(store.mark_teammate_left, ctx.room.name, name, user_id=user_id),
        is_meeting_active_fn=_is_meeting_active,
        resume_media_fn=_resume_media,
        get_context_fn=lambda: asyncio.to_thread(store.recent_conversation_context, ctx.room.name),
        resume_ai_fn=_resume_ai_conversation,
        on_resume_succeeded_fn=_on_resume_succeeded,
        on_resume_failed_fn=_on_resume_failed,
    )

    async def on_teammate_join(p: rtc.RemoteParticipant):
        p_meta = meta(p)
        uid = str(p_meta.get("user_id") or "")
        had_active_before = bool(takeover.active_identities())
        reconnected = await takeover.handle_join(p.identity, p.name or "Support", uid)
        if not await _is_meeting_active():
            return
        if not had_active_before:
            session.interrupt()
        await set_mode("standby")
        if reconnected:
            await agent.emit({"type": "notice", "text": f"{p.name or 'Support specialist'} reconnected."})
            return
        if not had_active_before:
            brief = ""
            if agent.last_escalation:
                brief = f" {p.name}, {prospect['name']} was asking: {agent.last_escalation['reason']}."
            session.say(f"{p.name} from our team has joined us.{brief} Over to you, {p.name}.")
        else:
            await agent.emit({"type": "notice", "text": f"{p.name or 'Support specialist'} joined the call."})
        await asyncio.to_thread(store.mark_teammate_joined, ctx.room.name, p.name or "", uid)
        await asyncio.to_thread(
            store.append_transcript,
            ctx.room.name,
            "TEAMMATE",
            f"{p.name or 'Support specialist'} joined the call",
            "participant_joined",
            speaker_name=p.name or "Support specialist",
            user_id=uid,
        )
        await _post_internal("/api/internal/calls/participant", {
            "room_name": ctx.room.name,
            "event": "joined",
            "identity": p.identity,
            "name": p.name or "Support",
            "role": "teammate",
        })

    async def on_teammate_leave(p: rtc.RemoteParticipant):
        p_meta = meta(p)
        reason = getattr(p, "disconnect_reason", None)
        reason_name = getattr(reason, "name", str(reason or ""))
        await takeover.handle_disconnect(
            p.identity,
            p.name or "Support",
            user_id=str(p_meta.get("user_id") or ""),
            disconnect_reason=reason_name,
        )

    async def _shutdown_meeting(ended_by: str, reason: str):
        nonlocal _closing
        if _closing:
            return
        _closing = True
        await takeover.cancel_all()
        for t in list(_stt_tasks.values()):
            if not t.done():
                t.cancel()
        _stt_tasks.clear()
        ok, status_code, _body = await _post_internal("/api/internal/calls/end", {
            "room_name": ctx.room.name,
            "ended_by": ended_by,
            "reason": reason,
        })
        if not ok:
            log.error("meeting termination internal API failed room=%s status=%s", ctx.room.name, status_code)
            try:
                await agent.emit({"type": "notice", "text": "Could not confirm meeting end with server. Please click End call if needed."})
            except Exception:
                pass
        try:
            await session.aclose()
        except Exception:
            pass
        try:
            ctx.shutdown(reason)
        except Exception:
            pass

    async def on_prospect_leave(p: rtc.RemoteParticipant):
        nonlocal _disconnect_task
        await _post_internal("/api/internal/calls/participant", {
            "room_name": ctx.room.name,
            "event": "left",
            "identity": p.identity,
            "name": p.name or prospect.get("name") or "Customer",
            "role": "prospect",
        })
        reason = getattr(p, "disconnect_reason", None)
        reason_name = getattr(reason, "name", str(reason or "")).upper()
        grace = max(0, int(os.getenv("CUSTOMER_DISCONNECT_GRACE_SECONDS", "15")))
        if _closing:
            return
        if "CLIENT_INITIATED" in reason_name:
            await _shutdown_meeting("CUSTOMER", "CUSTOMER_ENDED")
            return
        if "ROOM_DELETED" in reason_name:
            await _shutdown_meeting("SYSTEM", "CUSTOMER_ENDED")
            return
        if grace == 0:
            await _shutdown_meeting("SYSTEM", "CUSTOMER_DISCONNECTED")
            return

        async def _grace_wait():
            try:
                await asyncio.sleep(grace)
                still_here = any(
                    meta(rp).get("role", "prospect") == "prospect"
                    for rp in ctx.room.remote_participants.values()
                )
                if not still_here and not _closing:
                    await _shutdown_meeting("SYSTEM", "CUSTOMER_DISCONNECTED")
            except asyncio.CancelledError:
                return

        if _disconnect_task and not _disconnect_task.done():
            _disconnect_task.cancel()
        _disconnect_task = asyncio.create_task(_grace_wait())

    async def on_data(packet: rtc.DataPacket):
        nonlocal _closing
        if packet.topic != TOPIC:
            return
        try:
            data = json.loads(packet.data)
        except Exception:
            return
        sender = packet.participant
        kind = data.get("type")
        if kind == "meeting_ended":
            await takeover.cancel_all()
            if _disconnect_task and not _disconnect_task.done():
                _disconnect_task.cancel()
            if not _closing:
                _closing = True
                try:
                    await session.aclose()
                except Exception:
                    pass
                try:
                    ctx.shutdown("meeting_ended")
                except Exception:
                    pass
            return
        if kind == "teammate_leaving" and sender:
            await takeover.mark_explicit_leaving(sender.identity, str(meta(sender).get("user_id") or ""))
            return
        active_mates = takeover.active_identities()
        if kind == "request_human" and sender and meta(sender).get("role", "prospect") == "prospect":
            await asyncio.to_thread(
                store.append_transcript, ctx.room.name, "PROSPECT", "Asked to speak with a person",
            )
            msg = await agent.escalate("other", "The prospect asked to speak with a person")
            session.generate_reply(instructions=msg, tool_choice="none")
        elif kind == "chat" and data.get("text"):
            is_mate = bool(sender and (sender.identity in active_mates or meta(sender).get("role") == "teammate"))
            speaker = "SUPPORT_PERSON" if is_mate else "PROSPECT"
            sp_name = (sender.name if sender and sender.name else None) or ("Support" if is_mate else (prospect.get("name") or "Customer"))
            sp_uid = str(meta(sender).get("user_id") or "") if (sender and is_mate) else ""
            await asyncio.to_thread(
                store.append_transcript,
                ctx.room.name,
                speaker,
                data["text"],
                speaker_name=sp_name,
                user_id=sp_uid,
            )
        elif kind == "handback" and sender and sender.identity in active_mates:
            await set_mode("active")
            session.generate_reply(
                instructions=(
                    f"{sender.name} handed the demo back to you. Thank them briefly and ask {prospect['name']} what to show next."
                ),
                tool_choice="none",
            )
        elif kind == "teammate_command" and sender and sender.identity in active_mates and data.get("text"):
            await asyncio.to_thread(
                store.append_transcript,
                ctx.room.name,
                "TEAMMATE",
                data["text"],
                "teammate_command",
                speaker_name=sender.name or "Support",
                user_id=str(meta(sender).get("user_id") or ""),
            )
            agent.captured_by = "SUPPORT_PERSON"
            session.generate_reply(user_input=f"[Teammate {sender.name}]: {data['text']}")

    def on_participant_connected(p: rtc.RemoteParticipant):
        nonlocal _disconnect_task
        role = meta(p).get("role")
        if role == "teammate":
            asyncio.create_task(on_teammate_join(p))
        elif role == "prospect" or p.identity == prospect_p.identity:
            if _disconnect_task and not _disconnect_task.done():
                _disconnect_task.cancel()
                _disconnect_task = None
            asyncio.create_task(_post_internal("/api/internal/calls/participant", {
                "room_name": ctx.room.name,
                "event": "joined",
                "identity": p.identity,
                "name": p.name or prospect.get("name") or "Customer",
                "role": "prospect",
            }))

    def on_participant_disconnected(p: rtc.RemoteParticipant):
        for key in [k for k in _stt_tasks if k.startswith(f"{p.identity}:")]:
            t = _stt_tasks.pop(key, None)
            if t and not t.done():
                t.cancel()
        if meta(p).get("role") == "teammate" or p.identity in takeover.active_identities():
            asyncio.create_task(on_teammate_leave(p))
        elif meta(p).get("role") == "prospect" or p.identity == prospect_p.identity:
            asyncio.create_task(on_prospect_leave(p))

    async def _transcribe_human_track(p: rtc.RemoteParticipant, track: rtc.Track) -> None:
        if not os.getenv("DEEPGRAM_API_KEY"):
            return
        p_meta = meta(p)
        p_role = p_meta.get("role") or ("prospect" if p.identity == prospect_p.identity else "")
        if p_role not in {"teammate", "prospect"}:
            return
        uid = str(p_meta.get("user_id") or "")
        sp_name = p.name or ("Support" if p_role == "teammate" else (prospect.get("name") or "Customer"))
        audio_stream = rtc.AudioStream(track, sample_rate=16000, num_channels=1)
        stt_impl = deepgram.STT(model="nova-3")
        stt_stream = stt_impl.stream()

        async def _pump_audio():
            try:
                async for frame_ev in audio_stream:
                    if _closing:
                        break
                    if p_role == "prospect" and _current_mode != "standby":
                        continue
                    stt_stream.push_frame(frame_ev.frame)
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                log.debug("human audio pump stopped for %s: %s", p.identity, exc)
            finally:
                try:
                    stt_stream.end_input()
                except Exception:
                    pass

        pump_task = asyncio.create_task(_pump_audio())
        try:
            async for ev in stt_stream:
                if _closing:
                    break
                if ev.type == stt.SpeechEventType.FINAL_TRANSCRIPT and ev.alternatives:
                    txt = (ev.alternatives[0].text or "").strip()
                    if not txt:
                        continue
                    if p_role == "prospect" and _current_mode != "standby":
                        continue
                    sp_code = "SUPPORT_PERSON" if p_role == "teammate" else "PROSPECT"
                    await asyncio.to_thread(
                        store.append_transcript,
                        ctx.room.name,
                        sp_code,
                        txt,
                        speaker_name=sp_name,
                        user_id=uid,
                    )
                    await agent.emit({
                        "type": "transcript_line",
                        "identity": p.identity,
                        "speaker_name": sp_name,
                        "role": sp_code,
                        "text": txt,
                    })
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            log.debug("human STT loop stopped for %s: %s", p.identity, exc)
        finally:
            if not pump_task.done():
                pump_task.cancel()
            try:
                await stt_stream.aclose()
            except Exception:
                pass
            try:
                await audio_stream.aclose()
            except Exception:
                pass

    def on_track_subscribed(track: rtc.Track, _pub: rtc.RemoteTrackPublication, p: rtc.RemoteParticipant):
        if track.kind != rtc.TrackKind.KIND_AUDIO:
            return
        p_role = meta(p).get("role") or ("prospect" if p.identity == prospect_p.identity else "")
        if p_role not in {"teammate", "prospect"}:
            return
        key = f"{p.identity}:{track.sid}"
        prev = _stt_tasks.pop(key, None)
        if prev and not prev.done():
            prev.cancel()
        _stt_tasks[key] = asyncio.create_task(_transcribe_human_track(p, track))

    def on_track_unsubscribed(track: rtc.Track, _pub: rtc.RemoteTrackPublication, p: rtc.RemoteParticipant):
        key = f"{p.identity}:{track.sid}"
        task = _stt_tasks.pop(key, None)
        if task and not task.done():
            task.cancel()

    ctx.room.on("participant_connected", on_participant_connected)
    ctx.room.on("participant_disconnected", on_participant_disconnected)
    ctx.room.on("track_subscribed", on_track_subscribed)
    ctx.room.on("track_unsubscribed", on_track_unsubscribed)
    ctx.room.on("data_received", lambda pkt: asyncio.create_task(on_data(pkt)))


if __name__ == "__main__":
    cli.run_app(WorkerOptions(
        entrypoint_fnc=entrypoint,
        prewarm_fnc=prewarm,
        agent_name=agent_name(),  # explicit dispatch: only rooms from this machine's backend
        # Separate process per call: Playwright needs its own event loop on Windows.
        job_executor_type=JobExecutorType.PROCESS,
        # Windows + OneDrive folder: a new process takes >10s to import, so allow 60s
        # and keep one process warmed up so a new call is picked up immediately.
        initialize_process_timeout=60.0,
        num_idle_processes=1,
    ))
