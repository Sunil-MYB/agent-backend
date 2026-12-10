"""Name of this machine's MetaMate agent.

Rooms are dispatched explicitly to this name, so several laptops can share one LiveKit
project without a call landing on someone else's agent. Override with AGENT_NAME in .env.
"""
import os
import re
import socket


def agent_name() -> str:
    name = os.getenv("AGENT_NAME") or f"metamate-{socket.gethostname()}"
    return re.sub(r"[^a-zA-Z0-9_-]", "-", name).lower()
