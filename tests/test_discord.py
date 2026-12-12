"""Offline, synthetic-credential tests. No live Discord connection is made."""

import contextlib
import io
import json
import traceback
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from discord_notifier import DiscordNotifier


WEBHOOK = "https://discord.com/api/webhooks/42/offline_only-Dummy"
BOT = "fake.token.for.offline-tests"
CHANNEL = "23"
IMAGE = "https://assets.example.org/product.jpg"
PRODUCT = SimpleNamespace(image_url=IMAGE)


def response(status=200, body=b'{"id":"123456"}', retry=None):
    result = MagicMock()
    result.__enter__.return_value = result
    result.status = status
    result.read.return_value = body
    result.getheader.return_value = retry
    return result


class DiscordTests(unittest.TestCase):
    def setUp(self):
        factory = patch("discord_notifier.http.client.HTTPSConnection")
        self.https = factory.start()
        self.addCleanup(factory.stop)
        self.client = self.https.return_value
        self.client.getresponse.return_value = response()

    def webhook(self, url=WEBHOOK, **options):
        return DiscordNotifier(webhook_url=url, timeout=12, **options)

    def bot(self, **options):
        return DiscordNotifier(bot_token=BOT, channel_id=CHANNEL, timeout=12, **options)

    def payload(self, index=-1):
        return json.loads(self.client.request.call_args_list[index].kwargs["body"])

    def test_webhook_waits_for_acknowledgement_and_disables_mentions(self):
        self.assertEqual(DiscordNotifier.provider, "discord")
        text = "上新 @everyone @here <@123> <@&456>"
        for version in ("/api/", "/api/v10/"):
            with self.subTest(version=version):
                url = WEBHOOK.replace("/api/", version)
                self.webhook(url).send(text)
                self.https.assert_called_with("discord.com", timeout=12)
                self.assertEqual(self.client.request.call_args.args,
                                 ("POST", url[len("https://discord.com"):] + "?wait=true"))
                headers = self.client.request.call_args.kwargs["headers"]
                self.assertNotIn("Authorization", headers)
                self.assertEqual(headers["Content-Type"], "application/json")
                self.assertEqual(self.payload()["content"], text)
                self.assertEqual(self.payload()["allowed_mentions"], {"parse": []})

    def test_bot_uses_fixed_api_path_and_authorization_header_only(self):
        self.bot().send_product(PRODUCT, "@everyone 商品 #1")
        self.https.assert_called_once_with("discord.com", timeout=12)
        request = self.client.request.call_args
        self.assertEqual(request.args, ("POST", f"/api/v10/channels/{CHANNEL}/messages"))
        self.assertEqual(request.kwargs["headers"]["Authorization"], "Bot " + BOT)
        self.assertNotIn(BOT.encode(), request.kwargs["body"])
        self.assertEqual(self.payload()["allowed_mentions"], {"parse": []})
        self.assertEqual(self.payload()["content"], "@everyone 商品 #1")
        self.assertEqual(self.payload()["embeds"], [{"image": {"url": IMAGE}}])

    def test_credentials_are_exclusive_and_complete(self):
        for options in (
            {}, {"bot_token": BOT}, {"channel_id": CHANNEL},
            {"webhook_url": WEBHOOK, "bot_token": BOT, "channel_id": CHANNEL},
            {"webhook_url": WEBHOOK, "channel_id": CHANNEL},
            {"bot_token": BOT + "\r\nHeader: value", "channel_id": CHANNEL},
            {"bot_token": BOT, "channel_id": "１２３"},
            {"bot_token": BOT, "channel_id": "123/../456"},
            {"bot_token": BOT, "channel_id": str(2**64)},
        ):
            with self.subTest(fields=list(options)), self.assertRaises(ValueError) as error:
                DiscordNotifier(timeout=10, **options)
            self.assertNotIn(BOT, str(error.exception))
            self.assertNotIn(WEBHOOK, str(error.exception))
        self.https.assert_not_called()

    def test_noncanonical_webhook_urls_are_rejected_even_in_preview(self):
        for url in (
            WEBHOOK.replace("https://", "http://"),
            WEBHOOK.replace("discord.com", "discord.com.example.org"),
            WEBHOOK.replace("discord.com", "discord.com@example.org"),
            WEBHOOK.replace("discord.com", "user@discord.com"),
            WEBHOOK.replace("discord.com", "discord.com:8443"),
            WEBHOOK.replace("/api/", "/api/../"),
            WEBHOOK.replace("/42/", "/invalid/"),
            WEBHOOK + "/extra", WEBHOOK + "?wait=false", WEBHOOK + "#secret",
            WEBHOOK + "%2Ftoken", WEBHOOK + "\n",
        ):
            with self.assertRaises(ValueError) as error:
                self.webhook(url, dry_run=True)
            self.assertNotIn("offline_only-Dummy", str(error.exception))
        self.https.assert_not_called()

    def test_dry_run_never_posts_or_prints_secrets(self):
        with contextlib.redirect_stdout(io.StringIO()) as preview:
            DiscordNotifier(timeout=5, dry_run=True).send("sample")
            self.webhook(dry_run=True).send_product(PRODUCT, "preview")
            self.bot(dry_run=True).send("sample")
            for sender, secret in ((self.webhook(dry_run=True), WEBHOOK), (self.bot(dry_run=True), BOT)):
                with self.assertRaises(ValueError):
                    sender.send("accidental " + secret)
        self.assertIn("preview", preview.getvalue())
        self.assertNotIn(BOT, preview.getvalue())
        self.assertNotIn("offline_only-Dummy", preview.getvalue())
        self.https.assert_not_called()

    def test_utf16_limit_enforced_before_posting(self):
        sender = self.webhook()
        for text in ("", "   ", "x" * 2001, "😀" * 1000 + "x"):
            with self.assertRaises(ValueError):
                sender.send(text)
            with self.assertRaises(ValueError):
                sender.send_product(PRODUCT, text)
        self.https.assert_not_called()
        sender.send("😀" * 1000)
        self.assertEqual(self.payload()["content"], "😀" * 1000)

    def test_missing_untrusted_or_disabled_photos_preserve_plain_caption(self):
        for image, enabled in ((IMAGE, False), ("", True), ("file:///oops", True),
                               ("https://user:secret@example.org/image", True),
                               ("https://[broken", True)):
            self.webhook().send_product(SimpleNamespace(image_url=image), "caption", enabled)
            self.assertEqual(self.payload()["content"], "caption")
            self.assertNotIn("embeds", self.payload())
            self.assertEqual(self.payload()["flags"], 4)

    def test_rejected_image_falls_back_to_plain_caption_once(self):
        self.client.getresponse.side_effect = [response(400), response()]
        self.bot().send_product(PRODUCT, "caption")
        self.assertEqual(self.client.request.call_count, 2)
        self.assertIn("embeds", self.payload(0))
        self.assertNotIn("embeds", self.payload(1))
        self.assertEqual(self.payload(1)["content"], "caption")
        self.assertEqual(self.payload(1)["allowed_mentions"], {"parse": []})

    def test_redirects_and_ambiguous_results_are_never_replayed_or_acknowledged(self):
        for status, body in ((301, b""), (307, b""), (401, BOT.encode()), (500, WEBHOOK.encode()),
                             (204, b""), (200, b"{}"), (200, b'{"id":"invalid"}'),
                             (200, b"not JSON"), (200, b"x" * 65537)):
            with self.subTest(status=status, size=len(body)):
                self.client.request.reset_mock()
                self.client.getresponse.return_value = response(status, body)
                with self.assertRaises(RuntimeError) as error:
                    self.webhook().send_product(PRODUCT, "caption")
                self.client.request.assert_called_once()
                self.assertNotIn(BOT, str(error.exception))
                self.assertNotIn(WEBHOOK, str(error.exception))

    def test_request_error_omits_url_headers_and_exception_chain(self):
        self.client.request.side_effect = OSError(WEBHOOK + " Bot " + BOT)
        for sender in (self.webhook(), self.bot()):
            try:
                sender.send_product(PRODUCT, "caption")
            except RuntimeError as error:
                self.assertIsNone(error.__context__)
                message = traceback.format_exc()
                self.assertNotIn(BOT, message)
                self.assertNotIn("offline_only-Dummy", message)
            else:
                self.fail("Network error unexpectedly acknowledged")
        self.assertEqual(self.client.request.call_count, 2)
        self.assertEqual(self.client.close.call_count, 2)

    def test_rate_limit_defers_next_attempt_without_sleep_or_credential_leak(self):
        for retry, body, seconds in (("65", WEBHOOK.encode(), 65),
                                     (None, b'{"retry_after": 35.5}', 35.5),
                                     ("inf", b"not JSON", 30)):
            with self.subTest(retry=retry), patch("discord_notifier.time.monotonic") as clock:
                self.client.request.reset_mock()
                self.client.getresponse.side_effect = [response(429, body, retry), response()]
                clock.return_value = 100
                sender = self.webhook()
                with self.assertRaisesRegex(RuntimeError, "429") as error:
                    sender.send_product(PRODUCT, "caption")
                self.assertNotIn(WEBHOOK, str(error.exception))
                clock.return_value = 100 + seconds - 0.1
                with self.assertRaisesRegex(RuntimeError, "rate limit"):
                    sender.send("still deferred")
                self.client.request.assert_called_once()
                clock.return_value = 100 + seconds
                sender.send("retry")
                self.assertEqual(self.client.request.call_count, 2)


if __name__ == "__main__":
    unittest.main()
