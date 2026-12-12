"""Interactive notification setup. Only Telegram pairing makes network requests."""

from __future__ import annotations

import getpass
import os
from pathlib import Path
import re
import secrets
import time
import warnings


def _read_secret(prompt: str) -> str:
    # getpass normally falls back to echoing input if it cannot control the TTY.
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            value = getpass.getpass(prompt)
        except getpass.GetPassWarning:
            raise RuntimeError("Run setup in an interactive terminal with hidden input.") from None
    if not re.fullmatch(r"[!-~]+", value):
        raise ValueError("Enter a nonempty value with no spaces or line breaks.")
    return value


def _private_sender(message: object, command: str) -> int | None:
    if not isinstance(message, dict) or message.get("text") != command:
        return None
    chat, sender = message.get("chat"), message.get("from")
    if not isinstance(chat, dict) or chat.get("type") != "private":
        return None
    if not isinstance(sender, dict) or sender.get("is_bot") is not False:
        return None
    user_id = sender.get("id")
    if type(user_id) is int and user_id > 0 and type(chat.get("id")) is int and chat["id"] == user_id:
        return user_id
    return None


def _pair_telegram(bot) -> str:
    command = "/start " + secrets.token_urlsafe(18)
    print("Within two minutes, send this exact command to your bot in a private chat:")
    print(command, flush=True)
    deadline = time.monotonic() + 120
    offset = None
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            if remaining < 10:
                bot.timeout = remaining
            updates = bot.get_updates(offset=offset, limit=100)
        except Exception:
            raise RuntimeError("Telegram pairing failed. Check your token and bot connection.") from None
        if time.monotonic() >= deadline:
            break
        for update in updates:
            if not isinstance(update, dict):
                continue
            update_id = update.get("update_id")
            if type(update_id) is not int or update_id < 0:
                continue
            offset = max(offset or 0, update_id + 1)
            sender = _private_sender(update.get("message"), command)
            if sender is not None:
                return str(sender)
        time.sleep(min(2, max(0, deadline - time.monotonic())))
    raise TimeoutError("Telegram pairing expired. Run setup again for a new code.")


def _save_new_file(path: Path, values: dict[str, str]) -> None:
    payload = "".join(f"{key}={value}\n" for key, value in values.items())
    payload += "MONITOR_BASELINE_PRODUCTS=true\n"
    # O_EXCL also rejects a file or symlink created while pairing was in progress.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    identity = os.fstat(fd)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        if os.path.lexists(path) and os.path.samestat(identity, path.lstat()):
            path.unlink()
        raise


def setup(env_path: Path, telegram_factory, discord_factory) -> None:
    """Create a new private configuration file, without sending test alerts."""
    if os.path.lexists(env_path):
        raise FileExistsError("Configuration already exists. Edit it directly to change settings.")
    print("1. Telegram bot\n2. Discord webhook\n3. Discord bot")
    choice = input("Choose 1, 2 or 3: ").strip()
    if choice == "1":
        token = _read_secret("Telegram bot token (hidden): ")
        if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
            raise ValueError("Invalid Telegram bot token format.")
        try:
            bot = telegram_factory(token=token, chat_id="", timeout=10)
        except Exception:
            raise ValueError("Invalid Telegram bot configuration.") from None
        values = {"TELEGRAM_BOT_TOKEN": token, "TELEGRAM_CHAT_ID": _pair_telegram(bot)}
    elif choice in {"2", "3"}:
        webhook = token = channel = ""
        if choice == "2":
            webhook = _read_secret("Discord webhook URL (hidden): ")
            values = {"DISCORD_WEBHOOK_URL": webhook}
        else:
            token = _read_secret("Discord bot token (hidden): ")
            channel = _read_secret("Discord channel ID (hidden): ")
            values = {"DISCORD_BOT_TOKEN": token, "DISCORD_CHANNEL_ID": channel}
        try:
            discord_factory(webhook_url=webhook, bot_token=token, channel_id=channel, timeout=10)
        except Exception:
            raise ValueError("Invalid Discord settings. Check your webhook or bot and channel ID.") from None
    else:
        raise ValueError("Choose 1, 2 or 3.")
    _save_new_file(env_path, values)
    print("Configuration saved. No test message was sent.")
