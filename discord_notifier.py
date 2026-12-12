"""Outgoing Discord alerts via one incoming webhook or one bot channel."""

from __future__ import annotations

import http.client
import json
import math
import re
import time
from contextlib import closing
from urllib.parse import urlsplit


# Extract the request path without accepting userinfo, ports, query parameters
# or escaped path separators. The connection always targets the literal host.
_WEBHOOK = re.compile(
    r"https://discord\.com(/api/(?:v[1-9][0-9]?/)?webhooks/([1-9][0-9]{0,19})/([A-Za-z0-9_-]{1,256}))"
)
_MAX_RESPONSE = 65536


def _snowflake(value: object) -> bool:
    return (isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,19}", value) is not None
            and int(value) < 2**64)


def _image_url(value: str) -> bool:
    if not value or len(value) > 2048 or re.search(r"[\s\x00-\x1f\\]", value):
        return False
    try:
        url = urlsplit(value)
        return bool(url.scheme == "https" and url.hostname and url.username is None
                    and url.port in (None, 443))
    except ValueError:
        return False


def _seconds(value: object) -> float:
    try:
        delay = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    return delay if math.isfinite(delay) and delay > 0 else 0


class DiscordNotifier:
    provider = "discord"

    def __init__(
        self, *, webhook_url: str = "", bot_token: str = "", channel_id: str = "",
        timeout: int, dry_run: bool = False,
    ) -> None:
        self.dry_run = dry_run
        self.timeout = timeout
        self._retry_at = 0.0
        self._bot_token = bot_token
        self._secret = bot_token
        self._path = ""
        if webhook_url:
            if bot_token or channel_id:
                raise ValueError("Choose either a Discord webhook or a bot and channel, not both")
            match = _WEBHOOK.fullmatch(webhook_url)
            if not match or not _snowflake(match[2]):
                raise ValueError("Invalid Discord webhook URL. Use the HTTPS discord.com webhook URL.")
            # Without wait=true Discord may acknowledge an unsaved message.
            self._path = match[1] + "?wait=true"
            self._secret = match[3]
        elif bot_token or channel_id:
            if not re.fullmatch(r"[A-Za-z0-9_.-]{1,512}", bot_token) or not _snowflake(channel_id):
                raise ValueError("Provide a raw Discord bot token and a numeric channel ID")
            self._path = f"/api/v10/channels/{channel_id}/messages"
        elif not dry_run:
            raise ValueError("Configure a Discord webhook or a bot token and channel ID")

    def send(self, text: str) -> None:
        self._send(text)

    def send_product(self, product, caption: str, send_photo: bool = True) -> None:
        image = product.image_url if send_photo else ""
        self._send(caption, image if _image_url(image) else "")

    def _send(self, text: str, image: str = "") -> None:
        if not text.strip() or len(text.encode("utf-16-le")) > 4000:
            raise ValueError("Discord content must contain 1 to 2000 UTF-16 units")
        if self._secret and (self._secret in text or self._secret in image):
            raise ValueError("Refusing to include Discord credentials in a notification")
        if self.dry_run:
            print("\n--- DRY RUN DISCORD MESSAGE ---")
            print(text)
            print("--- END MESSAGE ---\n")
            return
        if not self._path:
            raise ValueError("Discord configuration is incomplete")
        if time.monotonic() < self._retry_at:
            raise RuntimeError("Discord rate limit active. Delivery deferred.")

        payload = {"content": text, "allowed_mentions": {"parse": []}}
        if image:
            payload["embeds"] = [{"image": {"url": image}}]
            # Only an explicit rejection permits an immediate plain-text retry.
            if self._post(payload) != 400:
                return
            del payload["embeds"]
        payload["flags"] = 4  # SUPPRESS_EMBEDS also disables automatic link previews.
        if self._post(payload) == 400:
            raise RuntimeError("Discord rejected the message (HTTP 400)")

    def _post(self, payload: dict) -> int:
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "ChromeDropWatcher/1.0",
        }
        if self._bot_token:
            headers["Authorization"] = "Bot " + self._bot_token
        try:
            # http.client does not follow redirects or forward our credentials.
            with closing(http.client.HTTPSConnection("discord.com", timeout=self.timeout)) as conn:
                conn.request("POST", self._path, body=json.dumps(payload).encode(), headers=headers)
                with conn.getresponse() as response:
                    status = response.status
                    retry = _seconds(response.getheader("Retry-After"))
                    body = response.read(_MAX_RESPONSE + 1) if status in (200, 429) else b""
        except Exception:
            # Request errors can include the full webhook path or headers.
            # Raise outside the handler so the original exception is not chained.
            status = None

        if status is None:
            raise RuntimeError("Discord request failed. Delivery unconfirmed.")
        if status == 400:
            return status
        if status not in (200, 429):
            raise RuntimeError(f"Discord delivery unconfirmed (HTTP {status})")

        try:
            data = json.loads(body) if len(body) <= _MAX_RESPONSE else None
        except (ValueError, RecursionError):
            data = None
        if status == 429:
            if isinstance(data, dict):
                retry = max(retry, _seconds(data.get("retry_after")))
            self._retry_at = time.monotonic() + (retry or 30)
            raise RuntimeError("Discord rate limited the request (HTTP 429). Delivery deferred.")
        if not isinstance(data, dict) or not _snowflake(data.get("id")):
            raise RuntimeError("Discord response did not confirm a message ID")
        return status
