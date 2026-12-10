"""Zero-setup: learn an unknown product from its URL.

After login, MetaMate opens the product's main sections in a hidden tab (same logged-in session,
not shown on the shared screen), reads each page's title, headings and buttons, and asks a small
LLM to turn that into a compact "product map": what the product is, its sections with paths,
and a suggested demo flow. The map is added to MetaMate's instructions.
"""
import ipaddress
import logging
import os
import re
import socket
from urllib.parse import urljoin, urlparse

import httpx

from .browser import BLOCKED

log = logging.getLogger("metamate.explore")

MAX_PAGES = 8

_LINKS_JS = """
() => {
  const navSel = 'nav a, aside a, header a, [role=navigation] a, [role=menu] a, [class*=menu] a, [class*=nav] a, [class*=sidebar] a';
  const pick = sel => [...document.querySelectorAll(sel)]
    .filter(a => a.href && (a.innerText || a.getAttribute('aria-label') || '').trim())
    .map(a => ({ text: (a.innerText || a.getAttribute('aria-label')).trim().replace(/\\s+/g, ' ').slice(0, 40), href: a.href }));
  const nav = pick(navSel);
  return nav.length >= 3 ? nav : pick('a');
}
"""

_PAGE_JS = """
() => {
  const txt = el => (el.innerText || '').trim().replace(/\\s+/g, ' ');
  const heads = [...document.querySelectorAll('h1,h2,h3,[class*=title],[class*=header] h6')].map(txt).filter(Boolean);
  const buttons = [...document.querySelectorAll('button,[role=button],input[type=submit]')]
    .map(b => txt(b) || b.value || b.getAttribute('aria-label') || '').filter(Boolean);
  const body = (document.body?.innerText || '').replace(/\\s+/g, ' ').trim();
  return { title: document.title, heads: [...new Set(heads)].slice(0, 6), buttons: [...new Set(buttons)].slice(0, 8), text: body.slice(0, 260) };
}
"""

_SKIP = re.compile(r"\.(pdf|zip|png|jpe?g|gif|svg|css|js|xml|mp4)$|^(mailto|tel|javascript):", re.I)


def is_public_http_url(url: str) -> bool:
    """Only public http(s) sites: the browser must not be pointed at the server's own network."""
    try:
        u = urlparse(url)
        if u.scheme not in ("http", "https") or not u.hostname:
            return False
        for info in socket.getaddrinfo(u.hostname, None):
            ip = ipaddress.ip_address(info[4][0])
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
                return False
        return True
    except Exception:
        return False


async def explore(context, start_url: str, origin: str) -> list[dict]:
    """Visit the product's main sections in a hidden tab and collect what is on each page."""
    page = await context.new_page()
    pages: list[dict] = []
    try:
        await page.goto(start_url, wait_until="domcontentloaded", timeout=20000)
        await page.wait_for_timeout(1500)
        home = await page.evaluate(_PAGE_JS)
        pages.append({"name": "Home", "path": urlparse(page.url).path or "/", **home})

        seen = {urlparse(page.url).path}
        links = []
        for link in await page.evaluate(_LINKS_JS):
            u = urlparse(urljoin(page.url, link["href"]))
            path = u.path or "/"
            if u.netloc != origin or path in seen or _SKIP.search(path) or BLOCKED.search(link["text"]):
                continue
            seen.add(path)
            links.append((link["text"], u._replace(fragment="").geturl(), path))

        for text, url, path in links[:MAX_PAGES]:
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=15000)
                await page.wait_for_timeout(1200)  # let single-page apps render
                if urlparse(page.url).netloc != origin:
                    continue
                info = await page.evaluate(_PAGE_JS)
                pages.append({"name": text, "path": path, **info})
            except Exception as e:
                log.debug("explore %s failed: %s", url, e)
    finally:
        await page.close()
    log.info("explored %d pages on %s", len(pages), origin)
    return pages


def _raw_map(pages: list[dict]) -> str:
    lines = []
    for p in pages:
        bits = [f'- {p["name"]} (path {p["path"]}): title "{p["title"]}"']
        if p["heads"]:
            bits.append("headings: " + "; ".join(p["heads"][:4]))
        if p["buttons"]:
            bits.append("buttons: " + ", ".join(p["buttons"][:6]))
        lines.append(" | ".join(bits))
    return "\n".join(lines)


async def product_map(pages: list[dict], url: str) -> tuple[str, str]:
    """Return (product_name, product_map_text). Uses a small Groq model; falls back to the raw page list."""
    raw = _raw_map(pages)
    home = pages[0] if pages else {}
    fallback_name = (home.get("title") or urlparse(url).hostname or "the product").split("|")[0].split(" - ")[0].strip()
    key = os.getenv("GROQ_API_KEY")
    if not key or not pages:
        return fallback_name, raw

    prompt = f"""You are preparing an AI sales engineer to give a live demo of a web product it has never seen.
These are the pages found by exploring {url} while logged in:

{raw}

Home page text: {home.get("text", "")}

Write a compact briefing, plain text, max 220 words, exactly in this format:
PRODUCT: <product name>
WHAT IT IS: <2 sentences: what it does and who it is for>
SECTIONS:
- <section name> (<path>): <what a user does there, one line>
DEMO FLOW: <4 to 6 short steps, best order to show the product>
Only use what the pages show. Do not invent features, prices or numbers.
The demo flow must only open, view and explain pages: no steps that add, edit, reset, cancel or delete data."""
    try:
        async with httpx.AsyncClient(timeout=25) as client:
            r = await client.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={"Authorization": f"Bearer {key}"},
                json={
                    "model": os.getenv("EXPLORE_MODEL", "openai/gpt-oss-20b"),
                    "messages": [{"role": "user", "content": prompt}],
                    "temperature": 0.2,
                    "max_tokens": 900,
                    "reasoning_effort": "low",
                },
            )
            r.raise_for_status()
            text = r.json()["choices"][0]["message"]["content"].strip()
        m = re.search(r"PRODUCT:\s*(.+)", text)
        return (m.group(1).strip() if m else fallback_name), text
    except Exception as e:
        log.warning("product map summary failed (%s); using raw page list", e)
        return fallback_name, raw
