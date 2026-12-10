"""Free notification channel: Slack incoming webhook (Discord webhook also supported)."""
import logging
import os

import httpx

log = logging.getLogger("metamate.notify")


async def notify_owner(text: str, link: str | None = None, link_label: str = "Join call") -> bool:
    slack = os.getenv("SLACK_WEBHOOK_URL")
    discord = os.getenv("DISCORD_WEBHOOK_URL")
    log.info("notify: %s %s", text, link or "")
    if not slack and not discord:
        log.warning("No SLACK_WEBHOOK_URL / DISCORD_WEBHOOK_URL set: notification only logged")
        return False
    ok = True
    async with httpx.AsyncClient(timeout=10) as client:
        if slack:
            blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": text}}]
            if link:
                blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": f"Link: {link}"}]})
                blocks.append({
                    "type": "actions",
                    "elements": [{
                        "type": "button", "style": "primary", "url": link,
                        "text": {"type": "plain_text", "text": link_label},
                    }],
                })
            r = await client.post(slack, json={"text": text, "blocks": blocks})
            ok &= r.status_code < 300
        if discord:
            r = await client.post(discord, json={"content": f"{text}\n{link or ''}"})
            ok &= r.status_code < 300
    return ok
