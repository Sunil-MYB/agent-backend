"""MetaMate voice agent. Joins every new demo room, shares a real browser and runs the demo.

Run (from backend/):  python -m app.agent dev
"""
import asyncio
import hashlib
import json
import logging
import os

from dotenv import load_dotenv
from livekit import rtc
from livekit.agents import (
    Agent, AgentSession, JobContext, JobExecutorType, JobProcess, RunContext,
    WorkerOptions, cli, function_tool, llm, room_io,
)
from livekit.plugins import deepgram, google, openai, silero

from urllib.parse import urlparse

import httpx

from .browser import DemoBrowser
from .escalation import request_human
from .explore import explore, product_map
from .naming import agent_name
from .screen import ScreenPublisher

load_dotenv()
log = logging.getLogger("metamate.agent")
TOPIC = "metamate"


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
  roadmap commitments, data migration, SLAs, anything you cannot verify on screen, or when they ask for a person.
- Never invent facts or numbers: escalate instead. After calling the tool, tell the prospect what happens next and
  offer to keep showing the product meanwhile.

Sometimes you get messages starting with [Teammate ...]: those are instructions from our human teammate in the call. Follow them."""


class MetaMate(Agent):
    def __init__(self, browser: DemoBrowser, room: rtc.Room, prospect: dict, product: str):
        super().__init__(instructions=instructions(prospect, product))
        self.browser = browser
        self.room = room
        self.prospect = prospect
        self.last_escalation: dict | None = None
        self.ready: asyncio.Task | None = None  # login task; browser tools wait for it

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
    async def bring_in_human(self, context: RunContext, topic: str, reason: str) -> str:
        """Bring one matching specialist into this call, or book them if they are not free.
        Call this only when the prospect's question matches one specialist below. Do not call it for a general demo question.

        Args:
            topic: pricing, discount, quotation, quote, or contract for sales; renewal, upgrade, or billing for an existing customer; workflow, gap analysis, or business process for a BA; integration, api, sso, erp, hrms, or architecture for pre-sales; roadmap, feature request, or missing feature for product; bug, login problem, or error message for technical support
            reason: one line describing what the prospect needs, using the same words as the topic
        """
        return await self.escalate(topic, reason)

    async def escalate(self, topic: str, reason: str) -> str:
        try:
            res = await request_human(topic=topic, reason=reason, room=self.room.name, prospect=self.prospect)
        except Exception as e:
            log.exception("escalation failed")
            return f"Could not reach the team right now ({e}). Apologise and promise a follow-up by email."
        self.last_escalation = res
        await self.emit({"type": "escalation", **res})
        if res["mode"] == "none":
            return ("No assigned specialist is available right now. Tell the prospect honestly, and ask if they would like you to show anything in the product meanwhile. Do not start navigating on your own.")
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
        models.append(google.LLM(model=os.getenv("GEMINI_MODEL", "gemini-flash-lite-latest"), temperature=0.4))
    return llm.FallbackAdapter(models, attempt_timeout=10.0) if len(models) > 1 else models[0]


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


async def _post_internal(path: str, payload: dict) -> None:
    backend = os.getenv("BACKEND_INTERNAL_URL", "http://localhost:8000").rstrip("/")
    key = hashlib.sha256(("metamate-internal:" + os.getenv("LIVEKIT_API_SECRET", "")).encode()).hexdigest()
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            await client.post(f"{backend}{path}", headers={"x-internal-key": key}, json=payload)
    except Exception as e:
        log.debug("internal call %s failed: %s", path, e)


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

    async def cleanup():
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
    agent = MetaMate(browser, ctx.room, prospect, product)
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
        elif role == "assistant":
            speaker = "AGENT"
        else:
            return
        asyncio.create_task(asyncio.to_thread(store.append_transcript, ctx.room.name, speaker, text))

    session.on("conversation_item_added", on_conversation_item)
    await session.start(
        agent=agent,
        room=ctx.room,
        room_options=room_io.RoomOptions(participant_identity=prospect_p.identity),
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
    teammates: dict[str, str] = {}

    async def set_mode(mode: str):
        session.input.set_audio_enabled(mode == "active")
        await agent.emit({"type": "mode", "mode": mode})

    async def on_teammate_join(p: rtc.RemoteParticipant):
        teammates[p.identity] = p.name or "our teammate"
        session.interrupt()
        await set_mode("standby")
        brief = ""
        if agent.last_escalation:
            brief = f" {p.name}, {prospect['name']} was asking: {agent.last_escalation['reason']}."
        session.say(f"{p.name} from our team has joined us.{brief} Over to you, {p.name}.")
        await asyncio.to_thread(store.mark_teammate_joined, ctx.room.name, p.name or "")
        await asyncio.to_thread(store.append_transcript, ctx.room.name, "TEAMMATE", f"{p.name} joined the call")
        await _post_internal("/api/internal/calls/participant", {
            "room_name": ctx.room.name,
            "event": "joined",
            "identity": p.identity,
            "name": p.name or "Support",
            "role": "teammate",
        })

    async def on_teammate_leave(p: rtc.RemoteParticipant):
        teammates.pop(p.identity, None)
        await _post_internal("/api/internal/calls/participant", {
            "room_name": ctx.room.name,
            "event": "left",
            "identity": p.identity,
            "name": p.name or "Support",
            "role": "teammate",
        })
        if not teammates:
            await set_mode("active")
            session.generate_reply(
                instructions="The teammate has left. Briefly thank them and ask the prospect what they would like to see next.",
                tool_choice="none",
            )

    async def on_prospect_leave(p: rtc.RemoteParticipant):
        await _post_internal("/api/internal/calls/cancel", {
            "room_name": ctx.room.name,
            "reason": "The customer left the meeting",
        })
        await _post_internal("/api/internal/calls/participant", {
            "room_name": ctx.room.name,
            "event": "left",
            "identity": p.identity,
            "name": p.name or prospect.get("name") or "Customer",
            "role": "prospect",
        })

    async def on_data(packet: rtc.DataPacket):
        if packet.topic != TOPIC:
            return
        try:
            data = json.loads(packet.data)
        except Exception:
            return
        sender = packet.participant
        kind = data.get("type")
        if kind == "request_human" and sender and sender.identity == prospect_p.identity:
            await asyncio.to_thread(
                store.append_transcript, ctx.room.name, "PROSPECT", "Asked to speak with a person",
            )
            msg = await agent.escalate("other", "The prospect asked to speak with a person")
            session.generate_reply(instructions=msg, tool_choice="none")
        elif kind == "chat" and data.get("text"):
            speaker = "TEAMMATE" if sender and sender.identity in teammates else "PROSPECT"
            await asyncio.to_thread(store.append_transcript, ctx.room.name, speaker, data["text"])
        elif kind == "handback" and sender and sender.identity in teammates:
            await set_mode("active")
            session.generate_reply(
                instructions=(
                    f"{sender.name} handed the demo back to you. Thank them briefly and ask {prospect['name']} what to show next."
                ),
                tool_choice="none",
            )
        elif kind == "teammate_command" and sender and sender.identity in teammates and data.get("text"):
            await asyncio.to_thread(store.append_transcript, ctx.room.name, "TEAMMATE", data["text"])
            session.generate_reply(user_input=f"[Teammate {sender.name}]: {data['text']}")

    def on_participant_disconnected(p: rtc.RemoteParticipant):
        if p.identity in teammates:
            asyncio.create_task(on_teammate_leave(p))
        elif p.identity == prospect_p.identity:
            asyncio.create_task(on_prospect_leave(p))

    ctx.room.on("participant_connected",
                lambda p: meta(p).get("role") == "teammate" and asyncio.create_task(on_teammate_join(p)))
    ctx.room.on("participant_disconnected", on_participant_disconnected)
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
