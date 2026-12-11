"""MetaMate's shared screen: a real Chromium session driven by Playwright.

Frames come from the Chrome DevTools screencast and are handed to `on_frame`
(the ScreenPublisher pushes them into the LiveKit room as a video track).
"""
import asyncio
import base64
import logging
import re
from typing import Callable
from urllib.parse import urljoin, urlparse

from playwright.async_api import async_playwright

from . import screenshots

log = logging.getLogger("metamate.browser")

# Guardrail: never click anything destructive or anything that ends the session.
BLOCKED = re.compile(
    r"\b(log ?out|sign ?out|delete|remove|deactivate|terminate|reset password|purge|drop)\b", re.I
)

# "Username : Admin", "Login: demo", "Password : admin123", "Password for all users: secret_sauce"
_DEMO_USER = re.compile(r"(?:user ?names?(?: are)?|login|e-?mail)\s*[:=]\s*\n?\s*([^\s|,;]{2,60})", re.I)
_DEMO_PASS = re.compile(r"password(?: for all users)?\s*[:=]\s*\n?\s*([^\s|,;]{3,60})", re.I)

_SNAPSHOT_JS = """
() => {
  document.querySelectorAll('[data-mm-id]').forEach(e => e.removeAttribute('data-mm-id'));
  const sel = 'a,button,input,select,textarea,[role=button],[role=link],[role=menuitem],[role=tab],[onclick]';
  const items = [];
  let i = 0;
  for (const el of document.querySelectorAll(sel)) {
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) continue;
    const st = getComputedStyle(el);
    if (st.visibility === 'hidden' || st.display === 'none') continue;
    const isPwd = el.type === 'password';
    let label = isPwd ? 'password field' :
      (el.innerText || el.getAttribute('aria-label') || el.getAttribute('placeholder') ||
       el.title || el.name || '');
    label = String(label).trim().replace(/\\s+/g, ' ').slice(0, 40);
    if (!label && !['INPUT','SELECT','TEXTAREA'].includes(el.tagName)) continue;
    const id = ++i;
    el.setAttribute('data-mm-id', id);
    items.push({id, tag: el.tagName.toLowerCase(),
      type: ['INPUT','BUTTON'].includes(el.tagName) ? el.type : '',
      label, below: r.top > innerHeight});
    if (i >= 45) break;
  }
  const text = (document.body?.innerText || '').replace(/\\n{2,}/g, '\\n').slice(0, 900);
  return {url: location.href, title: document.title, items, text};
}
"""

_HIGHLIGHT_JS = """
(e) => {
  const r = e.getBoundingClientRect();
  const d = document.createElement('div');
  d.style.cssText = `position:fixed;left:${r.left-5}px;top:${r.top-5}px;width:${r.width+10}px;height:${r.height+10}px;` +
    'border:3px solid #7c5cff;border-radius:10px;box-shadow:0 0 0 8px rgba(124,92,255,.25);' +
    'z-index:2147483647;pointer-events:none;transition:opacity .4s';
  document.body.appendChild(d);
  setTimeout(() => { d.style.opacity = 0; setTimeout(() => d.remove(), 400); }, 1100);
}
"""

_SINGLE_TAB_JS = """
document.addEventListener('click', e => {
  const a = e.target.closest && e.target.closest('a[target]');
  if (a) a.removeAttribute('target');
}, true);
"""


class DemoBrowser:
    def __init__(self, on_frame: Callable[[bytes], None]):
        self.on_frame = on_frame
        self.labels: dict[int, str] = {}
        self.origin = ""
        self._pw = None
        self.browser = None

    async def start(self, headless: bool = True) -> None:
        self._pw = await async_playwright().start()
        self.browser = await self._pw.chromium.launch(headless=headless)
        self.context = await self.browser.new_context(viewport={"width": 1280, "height": 720})
        await self.context.add_init_script(_SINGLE_TAB_JS)  # keep everything in the shared tab
        self.page = await self.context.new_page()
        self.cdp = await self.context.new_cdp_session(self.page)
        self.cdp.on("Page.screencastFrame", self._on_screencast)
        await self.cdp.send(
            "Page.startScreencast",
            {"format": "jpeg", "quality": 70, "maxWidth": 1280, "maxHeight": 720},
        )

    def _on_screencast(self, params: dict) -> None:
        try:
            self.on_frame(base64.b64decode(params["data"]))
        finally:
            asyncio.ensure_future(
                self.cdp.send("Page.screencastFrameAck", {"sessionId": params["sessionId"]})
            )

    async def close(self) -> None:
        try:
            if self.browser:
                await self.browser.close()
            if self._pw:
                await self._pw.stop()
        except Exception:
            pass

    async def settle(self, ms: int = 400) -> None:
        try:
            await self.page.wait_for_load_state("domcontentloaded", timeout=5000)
        except Exception:
            pass
        await self.page.wait_for_timeout(ms)

    async def goto(self, url: str) -> None:
        await self.page.goto(url, wait_until="domcontentloaded", timeout=30000)
        await self.settle(800)

    async def login(self, url: str, username: str | None, password: str | None) -> bool:
        """Deterministic login. Credentials go from server env straight into the page:
        never to the LLM, the transcript or the logs."""
        await self.goto(url)
        self.origin = urlparse(self.page.url).netloc
        if not await self._has_login_form():
            log.info("no login form on %s: treating it as a public page", self.origin)
            return True  # public page or already signed in
        for attempt in range(2):
            ok = await self._submit_login(username, password)
            if ok:
                return True
            log.info("login attempt %d did not reach a signed-in page", attempt + 1)
            await self.page.wait_for_timeout(1500)
        return False

    async def _has_login_form(self) -> bool:
        """True as soon as a password field shows up. False once the page has fully loaded
        (network idle + a short grace) without one. Handles slow demo servers (up to 25s)."""
        pwd = self.page.locator('input[type="password"]:visible').first

        async def field():
            await pwd.wait_for(state="visible", timeout=25000)
            return True

        async def loaded():
            try:
                await self.page.wait_for_load_state("networkidle", timeout=25000)
            except Exception:
                pass
            await self.page.wait_for_timeout(2500)  # single-page apps render the form after load
            return await pwd.count() > 0

        tasks = [asyncio.create_task(field()), asyncio.create_task(loaded())]
        try:
            for t in asyncio.as_completed(tasks):
                try:
                    return await t
                except Exception:
                    continue
            return False
        finally:
            for t in tasks:
                t.cancel()

    async def _submit_login(self, username: str | None, password: str | None) -> bool:
        pwd = self.page.locator('input[type="password"]:visible').first
        if not await pwd.count():
            return True
        if not password:
            # Public demo sites often print their demo login on the sign-in page
            # (e.g. "Username : Admin  Password : admin123"). Use it if it is there.
            username, password = await self.demo_login_on_page()
            if not password:
                log.info("login form found but no credentials given or shown on the page")
                return False
            log.info("using the demo login shown on the sign-in page")
        user = self.page.locator(
            "input:visible:not([type=password]):not([type=hidden]):not([type=checkbox])"
            ":not([type=radio]):not([type=submit]):not([type=button])"
        ).first
        if username and await user.count():
            await user.click()
            await user.fill("")
            await user.press_sequentially(username, delay=35)
        await pwd.click()
        await pwd.fill(password)
        await pwd.press("Enter")
        try:  # wait until the password field is gone (signed in), up to 20s on slow servers
            await self.page.locator('input[type="password"]:visible').first.wait_for(state="detached", timeout=20000)
        except Exception:
            pass
        await self.settle(800)
        self.origin = urlparse(self.page.url).netloc
        return await self.page.locator('input[type="password"]:visible').count() == 0

    async def demo_login_on_page(self) -> tuple[str | None, str | None]:
        """Find demo credentials printed on a public demo's login page."""
        try:
            text = await self.page.evaluate("() => document.body.innerText || ''")
        except Exception:
            return None, None
        u = _DEMO_USER.search(text)
        p = _DEMO_PASS.search(text)
        return (u.group(1) if u else None), (p.group(1) if p else None)

    async def snapshot(self) -> str:
        """Compact, LLM-friendly view of the current screen (element ids + visible text)."""
        snap = await self.page.evaluate(_SNAPSHOT_JS)
        self.labels = {x["id"]: x["label"] for x in snap["items"]}
        lines = [
            f'[{x["id"]}] {x["tag"]}{"(" + x["type"] + ")" if x["type"] else ""} "{x["label"]}"'
            + (" (below fold)" if x["below"] else "")
            for x in snap["items"]
        ]
        return (
            f'SCREEN: {snap["title"]} | {urlparse(snap["url"]).path}\n'
            f"ELEMENTS:\n" + "\n".join(lines) + f'\nVISIBLE TEXT:\n{snap["text"]}'
        )

    def label(self, element_id: int) -> str:
        return self.labels.get(element_id, "element")

    async def _element(self, element_id: int):
        el = self.page.locator(f'[data-mm-id="{element_id}"]').first
        if not await el.count():
            raise ValueError(f"element {element_id} is not on the current screen; look at the screen again")
        if BLOCKED.search(self.labels.get(element_id, "")):
            raise PermissionError(f'guardrail: MetaMate does not click "{self.labels[element_id]}"')
        try:
            await el.scroll_into_view_if_needed(timeout=3000)
            await el.evaluate(_HIGHLIGHT_JS)
            await self.page.wait_for_timeout(500)
        except Exception:
            pass
        return el

    async def click(self, element_id: int) -> None:
        el = await self._element(element_id)
        await el.click(timeout=5000)
        await self.settle()

    async def type_text(self, element_id: int, text: str) -> None:
        el = await self._element(element_id)
        if (await el.get_attribute("type")) == "password":
            raise PermissionError("guardrail: MetaMate never types into password fields")
        await el.fill("")
        await el.press_sequentially(text, delay=30)
        await self.settle(200)

    async def scroll(self, direction: str) -> None:
        await self.page.mouse.move(640, 400)
        await self.page.mouse.wheel(0, -500 if direction == "up" else 500)
        await self.page.wait_for_timeout(400)

    async def back(self) -> None:
        await self.page.go_back()
        await self.settle()

    async def open_path(self, path: str) -> None:
        target = urljoin(self.page.url, path)
        if urlparse(target).netloc != self.origin:
            raise PermissionError("guardrail: MetaMate stays inside the product")
        await self.goto(target)

    async def capture_masked_screenshot(self) -> tuple[bytes, str, str] | None:
        """Capture viewport screenshot of existing Playwright session with sensitive inputs masked."""
        if not getattr(self, "page", None):
            return None
        try:
            await self.page.evaluate(screenshots.MASK_SENSITIVE_JS)
        except Exception:
            pass
        try:
            raw = await self.page.screenshot(type="jpeg", quality=82, full_page=False)
            title = ""
            try:
                title = (await self.page.title()) or ""
            except Exception:
                pass
            url = self.page.url or ""
            return raw, title, url
        except Exception as exc:
            log.debug("playwright screenshot capture failed: %s", exc)
            return None
        finally:
            try:
                await self.page.evaluate(screenshots.UNMASK_SENSITIVE_JS)
            except Exception:
                pass
