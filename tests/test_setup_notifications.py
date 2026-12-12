"""All network and interactive calls are simulated."""

import contextlib
import getpass
import os
import io
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import Mock, call, patch

import setup_notifications as wizard


TELEGRAM_TOKEN = "1:fake-setup-test"
WEBHOOK = "https://discord.example/webhooks/test/fake-secret"
BOT_TOKEN = "fake.bot.secret"
CHANNEL = "98765"


def message(sender, *, text="/start test_pairing_code", kind="private", bot=False, chat_id=None):
    return {
        "text": text,
        "chat": {"type": kind, "id": sender if chat_id is None else chat_id},
        "from": {"id": sender, "is_bot": bot},
    }


class SetupTests(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.path = Path(stack.enter_context(tempfile.TemporaryDirectory())) / ".env"
        self.output = stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.choice = stack.enter_context(patch("builtins.input"))
        self.secret = stack.enter_context(patch.object(wizard.getpass, "getpass"))
        self.code = stack.enter_context(patch.object(wizard.secrets, "token_urlsafe",
                                                   return_value="test_pairing_code"))
        self.now = 0
        stack.enter_context(patch.object(wizard.time, "monotonic", side_effect=lambda: self.now))
        stack.enter_context(patch.object(wizard.time, "sleep", side_effect=self.advance))
        self.telegram = Mock()
        self.discord = Mock()

    def advance(self, seconds):
        self.now += seconds
        if self.now > 120:
            self.fail("setup exceeded the pairing window")

    def run_setup(self, choice, *secrets):
        self.choice.return_value = choice
        self.secret.side_effect = secrets
        wizard.setup(self.path, self.telegram, self.discord)

    def assert_config(self, expected):
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertEqual(self.path.read_text(), expected + "MONITOR_BASELINE_PRODUCTS=true\n")
        for value in (TELEGRAM_TOKEN, WEBHOOK, BOT_TOKEN, CHANNEL):
            self.assertNotIn(value, self.output.getvalue())

    def test_only_exact_private_telegram_pairing_from_chat_owner_is_accepted(self):
        bot = self.telegram.return_value
        bot.get_updates.side_effect = [
            [
                {"update_id": 1, "message": message(11, text="/start")},
                {"update_id": 2, "message": message(12, text="/start test_pairing_code extra")},
                {"update_id": 3, "message": message(13, kind="group")},
                {"update_id": 4, "message": message(14, chat_id=15)},
                {"update_id": 5, "message": message(16, bot=True)},
                {"update_id": 6, "edited_message": message(17)},
                {"update_id": 7, "message": message(True)},
                {"update_id": 8, "message": message(-1)},
                {"update_id": 9, "message": message("18")},
            ],
            [{"update_id": 10, "message": message(54321)}],
        ]
        self.run_setup("1", TELEGRAM_TOKEN)
        self.telegram.assert_called_once_with(token=TELEGRAM_TOKEN, chat_id="", timeout=10)
        self.code.assert_called_once()
        self.assertIn("/start test_pairing_code", self.output.getvalue())
        self.assertNotIn("54321", self.output.getvalue())
        self.assertEqual(bot.method_calls, [call.get_updates(offset=None, limit=100),
                                            call.get_updates(offset=10, limit=100)])
        self.discord.assert_not_called()
        self.assert_config(f"TELEGRAM_BOT_TOKEN={TELEGRAM_TOKEN}\nTELEGRAM_CHAT_ID=54321\n")

    def test_pairing_timeout_leaves_no_file(self):
        self.telegram.return_value.get_updates.return_value = []
        with self.assertRaises(TimeoutError):
            self.run_setup("1", TELEGRAM_TOKEN)
        self.assertEqual(self.now, 120)
        self.assertFalse(self.path.exists())

    def test_telegram_error_does_not_leak_credentials(self):
        self.telegram.return_value.get_updates.side_effect = RuntimeError(TELEGRAM_TOKEN)
        with self.assertRaises(RuntimeError) as caught:
            self.run_setup("1", TELEGRAM_TOKEN)
        self.assertNotIn(TELEGRAM_TOKEN, str(caught.exception) + self.output.getvalue())
        self.assertFalse(self.path.exists())

    def test_webhook_uses_only_local_validation(self):
        self.run_setup("2", WEBHOOK)
        self.discord.assert_called_once_with(webhook_url=WEBHOOK, bot_token="", channel_id="", timeout=10)
        self.assertEqual(self.discord.return_value.method_calls, [])
        self.telegram.assert_not_called()
        self.assert_config(f"DISCORD_WEBHOOK_URL={WEBHOOK}\n")

    def test_discord_bot_uses_only_local_validation(self):
        self.run_setup("3", BOT_TOKEN, CHANNEL)
        self.discord.assert_called_once_with(webhook_url="", bot_token=BOT_TOKEN, channel_id=CHANNEL, timeout=10)
        self.assertEqual(self.discord.return_value.method_calls, [])
        self.telegram.assert_not_called()
        self.assert_config(f"DISCORD_BOT_TOKEN={BOT_TOKEN}\nDISCORD_CHANNEL_ID={CHANNEL}\n")

    def test_rejected_webhook_is_not_saved_or_displayed(self):
        self.discord.side_effect = ValueError(WEBHOOK)
        with self.assertRaises(ValueError) as caught:
            self.run_setup("2", WEBHOOK)
        self.assertNotIn(WEBHOOK, str(caught.exception) + self.output.getvalue())
        self.assertFalse(self.path.exists())

    def test_invalid_choice_token_or_multiline_input_is_rejected(self):
        for args in (("4",), ("1", "invalid"), ("1", TELEGRAM_TOKEN + "\n"),
                     ("2", WEBHOOK + "\r\nOTHER=1"), ("3", BOT_TOKEN, ""), ("3", BOT_TOKEN, "1\r2")):
            with self.subTest(choice=args[0]), self.assertRaises(ValueError):
                self.run_setup(*args)
        self.telegram.assert_not_called()
        self.discord.assert_not_called()
        self.assertFalse(self.path.exists())

    def test_no_fallback_to_visible_input(self):
        self.choice.return_value = "2"
        self.secret.side_effect = getpass.GetPassWarning()
        with self.assertRaises(RuntimeError):
            wizard.setup(self.path, self.telegram, self.discord)
        self.assertFalse(self.path.exists())

    def test_existing_file_or_dangling_symlink_rejected_before_prompting(self):
        self.path.write_text("original")
        with self.assertRaises(FileExistsError):
            wizard.setup(self.path, self.telegram, self.discord)
        self.assertEqual(self.path.read_text(), "original")
        self.path.unlink()
        self.path.symlink_to(self.path.parent / "missing")
        with self.assertRaises(FileExistsError):
            wizard.setup(self.path, self.telegram, self.discord)
        self.choice.assert_not_called()
        self.secret.assert_not_called()

    def test_concurrent_creation_does_not_overwrite(self):
        self.discord.side_effect = lambda **kwargs: self.path.write_text("original")
        with self.assertRaises(FileExistsError):
            self.run_setup("2", WEBHOOK)
        self.assertEqual(self.path.read_text(), "original")

    def test_write_failure_cleans_up_new_file(self):
        with patch.object(wizard.os, "fsync", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.run_setup("2", WEBHOOK)
        self.assertEqual(list(self.path.parent.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
