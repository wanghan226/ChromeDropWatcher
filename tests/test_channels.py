"""Offline integration tests for destination selection and durable delivery."""

import contextlib
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

import chrome_drop_watcher as watcher


WEBHOOK = {"DISCORD_WEBHOOK_URL": "https://discord.com/api/webhooks/42/fake-hook"}
BOT = {"DISCORD_BOT_TOKEN": "offline.bot.token", "DISCORD_CHANNEL_ID": "23"}


class ChannelTests(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.state = self.root / "state.json"
        self.log = self.root / "watcher.log"
        self.env = self.root / ".env"
        self.output = stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        stack.enter_context(contextlib.redirect_stderr(self.output))
        stack.enter_context(patch.object(watcher, "configure_logging"))
        self.site = stack.enter_context(patch.object(watcher, "HttpClient")).return_value
        self.telegram = stack.enter_context(patch.object(watcher, "TelegramNotifier"))
        self.conn = stack.enter_context(patch("discord_notifier.http.client.HTTPSConnection")).return_value
        response = self.conn.getresponse.return_value.__enter__.return_value
        response.status = 200
        response.getheader.return_value = None
        response.read.return_value = b'{"id":"1"}'

    def cli(self, settings, *options):
        with patch.dict(os.environ, settings, clear=True):
            return watcher.main(["--env-file", str(self.env), "--state-file", str(self.state),
                                 "--log-file", str(self.log), *options])

    def test_test_command_routes_to_webhook_and_bot(self):
        for settings, endpoint in ((WEBHOOK, "/api/webhooks/42/fake-hook?wait=true"),
                                   (BOT, "/api/v10/channels/23/messages")):
            with self.subTest(endpoint=endpoint):
                self.conn.reset_mock()
                self.assertEqual(self.cli(settings, "--test"), 0)
                self.conn.request.assert_called_once()
                request = self.conn.request.call_args
                self.assertEqual(request.args, ("POST", endpoint))
                self.assertIn("test OK", json.loads(request.kwargs["body"])["content"])
                self.assertIn("Discord", self.output.getvalue())
        self.telegram.assert_not_called()
        self.site.get_text.assert_not_called()
        self.assertFalse(self.state.exists())

    def test_mixed_destinations_or_telegram_only_actions_do_not_send(self):
        for settings, action in (({**BOT, **WEBHOOK}, "--test"),
                                 ({**BOT, "TELEGRAM_CHAT_ID": "12"}, "--test"),
                                 ({**WEBHOOK, "TELEGRAM_BOT_TOKEN": "dummy"}, "--test"),
                                 (BOT, "--test-telegram"), (WEBHOOK, "--sync-telegram-command-menu")):
            with self.subTest(action=action):
                self.assertEqual(self.cli(settings, action), 1)
        self.conn.request.assert_not_called()
        self.telegram.assert_not_called()

    def test_continuous_discord_monitor_skips_telegram_menu_and_polling(self):
        self.site.get_text.return_value = '<a class="b-dropdown-menu_item" href="/socks">Socks</a>'
        with patch.object(watcher, "process_telegram_commands") as poll, \
                patch.object(watcher, "sync_telegram_command_menu_safely") as menu, \
                patch.object(watcher.signal, "signal"), \
                patch.object(watcher.time, "sleep", side_effect=KeyboardInterrupt):
            self.assertEqual(self.cli(BOT, "--telegram-commands-enabled", "--telegram-sync-command-menu"), 130)
        self.assertIn("last_checked_at", watcher.load_state(self.state))
        menu.assert_not_called()
        poll.assert_not_called()
        self.telegram.assert_not_called()

    def test_partial_discord_send_restarts_at_unacknowledged_chunk(self):
        for kind in ("text", "product"):
            with self.subTest(kind=kind):
                text = "😀" * 1100 + "late drop"
                state = {}
                if kind == "text":
                    watcher.queue_text(state, text)
                else:
                    product = watcher.Product("A", text)
                    settings = SimpleNamespace(max_alert_products=1, send_product_photos=False, fetch_product_details=False)
                    watcher.queue_product_cards(state, [product], "", settings)
                    text = watcher.format_product_caption(heading="Chrome Hearts new item", product=product)
                bot = watcher.DiscordNotifier(webhook_url=WEBHOOK["DISCORD_WEBHOOK_URL"], timeout=5)

                def flush():
                    watcher.flush_pending_notifications(
                        state, self.site, bot, lambda: watcher.save_state(self.state, state))

                with patch.object(bot, "_post", side_effect=[200, OSError("offline")]) as post:
                    with self.assertRaisesRegex(watcher.NotificationDeliveryError, "Discord"):
                        flush()
                first, failed = [attempt.args[0]["content"] for attempt in post.call_args_list]
                state = watcher.load_state(self.state)
                with patch.object(bot, "_post", return_value=200) as retry:
                    flush()
                remaining = [attempt.args[0]["content"] for attempt in retry.call_args_list]
                self.assertEqual(remaining[0], failed)
                self.assertEqual(first + "".join(remaining), text)
                self.assertTrue(all(len(part.encode("utf-16-le")) <= 4000 for part in [first, *remaining]))
                self.assertEqual(watcher.load_state(self.state)["pending_notifications"], [])

    def test_env_must_be_distinct_from_log_state_and_lock_including_symlinks(self):
        for path in (self.log, self.state, self.root / "state.json.lock"):
            for alias in (False, True):
                with self.subTest(filename=path.name, alias=alias):
                    path.write_text("KEEP=unchanged\n")
                    if alias:
                        self.env.symlink_to(path)
                    with patch.object(self, "env", self.env if alias else path):
                        self.assertEqual(self.cli(WEBHOOK, "--test"), 2)
                    self.assertEqual(path.read_text(), "KEEP=unchanged\n")
                    if alias:
                        self.env.unlink()
        self.conn.request.assert_not_called()


if __name__ == "__main__":
    unittest.main()
