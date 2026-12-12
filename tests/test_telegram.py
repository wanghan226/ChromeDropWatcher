import io
import json
import traceback
import unittest
import urllib.error
from types import SimpleNamespace
from unittest.mock import Mock, patch

import chrome_drop_watcher as watcher


def utf16_units(text):
    return len(text.encode("utf-16-le")) // 2


def response(body, status=200):
    result = Mock(status=status)
    result.read.return_value = json.dumps(body).encode()
    context = Mock()
    context.__enter__ = Mock(return_value=result)
    context.__exit__ = Mock(return_value=False)
    return context


class TelegramTextTests(unittest.TestCase):
    def test_split_preserves_mixed_unicode_and_line_breaks(self):
        text = "产品清单\n" + "😀" * 2300 + "\nLink: https://shop.example/product"
        chunks = watcher.split_telegram_text(text)
        self.assertEqual("".join(chunks), text)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(0 < utf16_units(chunk) <= 4096 for chunk in chunks))

    def test_exact_boundary_and_empty_text(self):
        text = "😀" * 2048
        self.assertEqual(watcher.split_telegram_text(text), [text])
        self.assertEqual(watcher.split_telegram_text(""), [])

    def test_invalid_budget_rejected(self):
        for budget in (0, -1, True, 1.5):
            with self.subTest(budget=budget), self.assertRaises(ValueError):
                watcher.split_telegram_text("text", budget)
        with self.assertRaises(ValueError):
            watcher.split_telegram_text("😀", 1)

    def test_caption_counts_supplementary_characters(self):
        self.assertEqual(watcher.clamp_telegram_caption("😀" * 512), "😀" * 512)
        caption = watcher.clamp_telegram_caption("😀" * 513)
        self.assertLessEqual(utf16_units(caption), 1024)
        self.assertTrue(caption.endswith("\n..."))


class TelegramNotifierTests(unittest.TestCase):
    def setUp(self):
        self.notifier = watcher.TelegramNotifier("demo:example_token", "123", 5)
        self.product = watcher.Product("product", "Product", image_url="https://shop.example/photo.jpg")

    def test_send_splits_before_posting(self):
        text = "😀" * 2300
        with patch.object(self.notifier, "_post", return_value={"ok": True}) as post:
            self.notifier.send(text)
        parts = [call.args[1]["text"] for call in post.call_args_list]
        self.assertEqual("".join(parts), text)
        self.assertTrue(all(utf16_units(part) <= 4096 for part in parts))

    def test_empty_text_rejected_without_request(self):
        with patch.object(self.notifier, "_post") as post, self.assertRaises(ValueError):
            self.notifier.send("")
        post.assert_not_called()

    def test_dry_run_has_no_network_effects(self):
        self.notifier.dry_run = True
        with patch.object(watcher, "_telegram_open") as urlopen, patch("sys.stdout", new_callable=io.StringIO):
            self.notifier.send("test")
            self.notifier.send_photo(self.product.image_url, "caption")
            self.notifier.set_my_commands()
        urlopen.assert_not_called()

    def test_http_error_preserves_description_and_retry_after_without_token(self):
        endpoint = f"https://api.telegram.org/bot{self.notifier.token}/sendMessage"
        body = {"ok": False, "error_code": 429, "description": "Too Many Requests " + endpoint,
                "parameters": {"retry_after": 9}}
        error = urllib.error.HTTPError(endpoint, 429, "rate limited", {}, io.BytesIO(json.dumps(body).encode()))
        with patch.object(watcher, "_telegram_open", side_effect=error) as urlopen:
            try:
                self.notifier.send("test")
            except watcher.TelegramNotifier.APIError as exc:
                self.assertEqual(exc.error_code, 429)
                self.assertEqual(exc.retry_after, 9)
                self.assertIn("Too Many Requests", str(exc))
                rendered = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
                self.assertNotIn(self.notifier.token, rendered)
            else:
                self.fail("HTTP error was not propagated")
        self.assertEqual(urlopen.call_count, 1)

    def test_transport_error_is_redacted_and_not_immediately_retried(self):
        endpoint = f"https://api.telegram.org/bot{self.notifier.token}/sendPhoto"
        error = urllib.error.URLError("timed out " + endpoint)
        with patch.object(watcher, "_telegram_open", side_effect=error) as urlopen:
            with self.assertRaises(RuntimeError) as result:
                self.notifier.send_product(self.product, "caption")
        self.assertNotIn(self.notifier.token, str(result.exception))
        self.assertIn("timed out", str(result.exception))
        self.assertEqual(urlopen.call_count, 1)

    def test_photo_validation_rejection_falls_back_to_text(self):
        rejected = response({"ok": False, "error_code": 400, "description": "Bad Request: wrong file identifier"})
        with patch.object(watcher, "_telegram_open", side_effect=[rejected, response({"ok": True})]) as urlopen:
            with self.assertLogs(level="WARNING"):
                self.notifier.send_product(self.product, "caption")
        methods = [call.args[0].full_url.rsplit("/", 1)[-1] for call in urlopen.call_args_list]
        self.assertEqual(methods, ["sendPhoto", "sendMessage"])

    def test_photo_server_error_does_not_fall_back(self):
        # A server/proxy status remains authoritative even with a conflicting body.
        with patch.object(watcher, "_telegram_open", return_value=response({"ok": False, "error_code": 400}, 503)) as urlopen:
            with self.assertRaises(watcher.TelegramNotifier.APIError) as result:
                self.notifier.send_product(self.product, "caption")
        self.assertEqual(result.exception.error_code, 503)
        self.assertEqual(urlopen.call_count, 1)

    def test_long_caption_uses_text_to_preserve_product_link(self):
        caption = "😀" * 520 + "\nLink: https://shop.example/product"
        with patch.object(self.notifier, "send") as send, patch.object(self.notifier, "send_photo") as photo:
            self.notifier.send_product(self.product, caption)
        photo.assert_not_called()
        send.assert_called_once_with(caption)

    def test_send_photo_clamps_caption_before_request(self):
        with patch.object(self.notifier, "_post", return_value={"ok": True}) as post:
            self.notifier.send_photo(self.product.image_url, "😀" * 800)
        self.assertLessEqual(utf16_units(post.call_args.args[1]["caption"]), 1024)

    def test_malformed_responses_are_safe_errors(self):
        for body in ([], None, {"ok": "true"}):
            with self.subTest(body=body), patch.object(watcher, "_telegram_open", return_value=response(body)):
                with self.assertRaises(RuntimeError):
                    self.notifier.send("test")
        malformed = response(None)
        malformed.__enter__.return_value.read.return_value = self.notifier.token.encode()
        with patch.object(watcher, "_telegram_open", return_value=malformed), self.assertRaises(RuntimeError) as result:
            self.notifier.send("test")
        self.assertNotIn(self.notifier.token, str(result.exception))


class TelegramCommandTests(unittest.TestCase):
    def setUp(self):
        self.config = SimpleNamespace(telegram_commands_enabled=True, interval=300, jitter=0,
                                      monitor_baseline_products=False)
        self.notifier = Mock(dry_run=False, token="fake", chat_id="123")

    def update(self, update_id, chat_id=123, text="/check"):
        return {"update_id": update_id, "message": {"chat": {"id": chat_id}, "text": text}}

    def process(self, state, checkpoint=None):
        return watcher.process_telegram_commands(config=self.config, state=state,
                                                notifier=self.notifier, checkpoint=checkpoint)

    def test_failed_reply_does_not_advance_offset(self):
        state = {"telegram_update_offset": 42}
        self.notifier.get_updates.return_value = [self.update(42)]
        self.notifier.send.side_effect = RuntimeError("send failed")
        checkpoint = Mock()
        with self.assertRaises(RuntimeError):
            self.process(state, checkpoint)
        self.assertEqual(state["telegram_update_offset"], 42)
        checkpoint.assert_not_called()

    def test_successful_commands_checkpoint_before_later_failure(self):
        state = {}
        self.notifier.get_updates.return_value = [self.update(42), self.update(43)]
        self.notifier.send.side_effect = [None, RuntimeError("send failed")]
        saved_offsets = []
        with self.assertRaises(RuntimeError):
            self.process(state, lambda: saved_offsets.append(state["telegram_update_offset"]))
        self.assertEqual(saved_offsets, [43])
        self.assertEqual(state["telegram_update_offset"], 43)

    def test_ignored_updates_are_acknowledged_without_reply(self):
        self.notifier.get_updates.return_value = [self.update(42, chat_id=456), self.update(43, text="/start"),
                                                  {"update_id": 44}]
        state = {}
        saved_offsets = []
        self.assertTrue(self.process(state, lambda: saved_offsets.append(state["telegram_update_offset"])))
        self.assertEqual(saved_offsets, [43, 44, 45])
        self.notifier.send.assert_not_called()

    def test_offsets_are_monotonic_and_old_updates_not_replied_again(self):
        self.notifier.get_updates.return_value = [self.update(43), self.update(40), self.update(42), self.update(42)]
        state = {"telegram_update_offset": 42}
        saved_offsets = []
        self.process(state, lambda: saved_offsets.append(state["telegram_update_offset"]))
        self.assertEqual(saved_offsets, [43, 44])
        self.assertEqual(self.notifier.send.call_count, 2)

    def test_checkpoint_failure_rolls_back_offset(self):
        for state in ({}, {"telegram_update_offset": 42}):
            with self.subTest(state=state):
                before = dict(state)
                self.notifier.get_updates.return_value = [self.update(42)]
                with self.assertRaises(OSError):
                    self.process(state, Mock(side_effect=OSError("disk full")))
                self.assertEqual(state, before)

    def test_invalid_ids_and_dry_run_do_not_reply(self):
        self.notifier.get_updates.return_value = [self.update(None), self.update(True), self.update(-1), "bad"]
        self.assertFalse(self.process({}))
        self.notifier.send.assert_not_called()
        self.notifier.dry_run = True
        self.notifier.get_updates.reset_mock()
        self.assertFalse(self.process({}))
        self.notifier.get_updates.assert_not_called()


if __name__ == "__main__":
    unittest.main()
