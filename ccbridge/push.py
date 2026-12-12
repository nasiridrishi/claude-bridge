"""Phone push so you hear about events at once (the connector itself is pull only).

A push carries only the session name and what happened. Results stay on the hub.
"""

from __future__ import annotations

import logging

import httpx

log = logging.getLogger("ccbridge.push")


class Pusher:
    def __init__(self, provider: str = "none", *, ntfy_url: str = "https://ntfy.sh", secrets: dict[str, str] | None = None):
        self.provider = provider
        self.ntfy_url = ntfy_url
        self.secrets = secrets or {}
        self.sent: list[tuple[str, str]] = []  # kept for tests and the audit trail

    async def send(self, title: str, message: str) -> None:
        self.sent.append((title, message))
        try:
            if self.provider == "ntfy":
                topic = self.secrets.get("CCB_NTFY_TOPIC")
                if not topic:
                    log.warning("ntfy push skipped: CCB_NTFY_TOPIC not set")
                    return
                headers = {"Title": title, "Priority": "high", "Tags": "robot"}
                token = self.secrets.get("CCB_NTFY_TOKEN")
                if token:
                    headers["Authorization"] = f"Bearer {token}"
                async with httpx.AsyncClient(timeout=10) as client:
                    await client.post(f"{self.ntfy_url}/{topic}", content=message.encode(), headers=headers)
            elif self.provider == "pushover":
                token = self.secrets.get("CCB_PUSHOVER_TOKEN")
                user = self.secrets.get("CCB_PUSHOVER_USER")
                if not (token and user):
                    log.warning("pushover push skipped: token or user not set")
                    return
                async with httpx.AsyncClient(timeout=10) as client:
                    await client.post(
                        "https://api.pushover.net/1/messages.json",
                        data={"token": token, "user": user, "title": title, "message": message},
                    )
        except httpx.HTTPError as e:  # a failed push must never break the hub
            log.warning("push failed: %s", e)
