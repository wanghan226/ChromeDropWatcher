import copy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import chrome_drop_watcher as watcher


BASE = "https://www.chromehearts.com/"


def home(*keys):
    return "".join(
        f'<a class="b-dropdown-menu_item" id="{key}" href="/{key}">{key}</a>'
        for key in keys
    )


def catalog(*keys):
    items = [{"url": f"{BASE}socks/item-{key}/{key}.html"} for key in keys]
    return '<script type="application/ld+json">' + json.dumps({
        "@type": "ItemList", "itemListElement": items,
    }) + '</script>' + "".join(
        f'<span class="product-metadata" data-pid="{key}" data-name="Item {key}"></span>'
        for key in keys
    )


def config(**overrides):
    values = dict(base_url=BASE, known_shop_ids={"socks", "scents"},
                  monitor_baseline_products=False, product_scan_unexpected_categories=True,
                  fetch_product_details=False, send_product_photos=False, max_alert_products=12)
    values.update(overrides)
    return SimpleNamespace(**values)


class FakeHTTP:
    def __init__(self, pages):
        self.pages = pages
        self.calls = []

    def get_text(self, url):
        self.calls.append(url)
        value = self.pages[url]
        if isinstance(value, Exception):
            raise value
        return value


class FakeNotifier:
    def __init__(self, fail_at=None):
        self.sent = []
        self.fail_at = fail_at
        self.attempts = 0

    def _record(self, item):
        self.attempts += 1
        if self.attempts == self.fail_at:
            raise RuntimeError("simulated delivery failure")
        self.sent.append(item)

    def send(self, text):
        self._record(("text", text))

    def send_product(self, product, caption, send_photo=True):
        self._record(("product", product.key))


class DeliveryTests(unittest.TestCase):
    def test_restart_only_retries_unacknowledged_notifications(self):
        pages = {BASE: home("socks", "scarf"), BASE + "scarf": catalog("P1", "P2")}
        with TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            state = watcher.load_state(path)
            failed = FakeNotifier(fail_at=3)
            with self.assertRaises(watcher.NotificationDeliveryError):
                watcher.check_once(config=config(), state=state, http=FakeHTTP(pages),
                                   notifier=failed, checkpoint=lambda: watcher.save_state(path, state))
            self.assertEqual(failed.sent[-1], ("product", "P1"))
            restarted = watcher.load_state(path)
            recovered = FakeNotifier()
            watcher.check_once(config=config(), state=restarted, http=FakeHTTP(pages),
                               notifier=recovered, checkpoint=lambda: watcher.save_state(path, restarted))
            self.assertEqual(recovered.sent, [("product", "P2")])
            self.assertEqual(watcher.load_state(path)["pending_notifications"], [])

    def test_detection_and_queue_are_committed_before_any_send(self):
        state = {}
        snapshots = []
        notifier = FakeNotifier()
        original = notifier.send

        def verified_send(text):
            self.assertEqual(snapshots[-1]["notified_shop_ids"], ["scarf"])
            self.assertTrue(snapshots[-1]["pending_notifications"])
            original(text)

        notifier.send = verified_send
        watcher.check_once(config=config(), state=state, notifier=notifier,
                           http=FakeHTTP({BASE: home("scarf"), BASE + "scarf": catalog("P1")}),
                           checkpoint=lambda: snapshots.append(copy.deepcopy(state)))
        self.assertEqual(len(notifier.sent), 2)

    def test_persistence_failure_prevents_delivery(self):
        state = {}
        watcher.queue_text(state, "pending")
        notifier = FakeNotifier()
        with self.assertRaises(watcher.StateError):
            watcher.check_once(config=config(), state=state, http=FakeHTTP({}), notifier=notifier,
                               checkpoint=lambda: self.fail_save())
        self.assertEqual(notifier.sent, [])

    @staticmethod
    def fail_save():
        raise watcher.StateError("disk full")

    def test_pending_delivery_recovers_even_when_homepage_is_down(self):
        state = {}
        watcher.queue_text(state, "old release")
        notifier = FakeNotifier()
        with self.assertRaisesRegex(RuntimeError, "homepage offline"):
            watcher.check_once(config=config(), state=state,
                               http=FakeHTTP({BASE: RuntimeError("homepage offline")}), notifier=notifier)
        self.assertEqual(notifier.sent, [("text", "old release")])
        self.assertEqual(state["pending_notifications"], [])

    def test_telegram_outage_does_not_stop_new_release_detection(self):
        state = {}
        watcher.queue_text(state, "old release")
        with self.assertRaises(watcher.NotificationDeliveryError):
            watcher.check_once(config=config(), state=state, notifier=FakeNotifier(fail_at=1),
                               http=FakeHTTP({BASE: home("scarf"), BASE + "scarf": catalog("P1")}))
        self.assertEqual(state["notified_shop_ids"], ["scarf"])
        self.assertEqual(len(state["pending_notifications"]), 3)

    def test_new_category_products_not_duplicated_by_optional_monitor(self):
        state = {"product_baseline_initialized": True, "seen_products_by_category": {"socks": ["S1"]}}
        notifier = FakeNotifier()
        http = FakeHTTP({BASE: home("socks", "scarf"), BASE + "socks": catalog("S1"),
                         BASE + "scarf": catalog("P1")})
        watcher.check_once(config=config(monitor_baseline_products=True), state=state,
                           http=http, notifier=notifier)
        self.assertEqual([v for v in notifier.sent if v[0] == "product"], [("product", "P1")])
        self.assertEqual(http.calls.count(BASE + "scarf"), 1)
        self.assertEqual(state["seen_products_by_category"]["scarf"], ["P1"])

    def test_catalog_is_parsed_once_per_check_and_refreshed_on_the_next(self):
        cfg = config(monitor_baseline_products=True)
        for first_page in (catalog("P1"), '<div class="search-results"></div>' + catalog()):
            with self.subTest(initially_empty="search-results" in first_page):
                url = BASE + "scarf"
                pages = {BASE: home("scarf"), url: first_page}
                http = FakeHTTP(pages)
                notifier = FakeNotifier()
                state = {}
                with patch.object(watcher, "parse_category_products", wraps=watcher.parse_category_products) as parse:
                    watcher.check_once(config=cfg, state=state, http=http, notifier=notifier)
                    self.assertEqual(parse.call_count, 1)
                    notifier.sent.clear()
                    pages[url] = catalog("P2")
                    watcher.check_once(config=cfg, state=state, http=http, notifier=notifier)
                    self.assertEqual(parse.call_count, 2)
                self.assertEqual(http.calls.count(url), 2)
                self.assertEqual(notifier.sent, [("product", "P2")])

    def test_return_after_two_complete_absences_survives_restart_and_only_sends_new_products(self):
        present = home("socks", "scents", "scarf")
        absent = home("socks", "scents")
        for monitoring in (False, True):
            with self.subTest(monitoring=monitoring), TemporaryDirectory() as directory:
                path = Path(directory) / "state.json"
                settings = config(monitor_baseline_products=monitoring)
                pages = {BASE + "socks": catalog("S1"), BASE + "scents": catalog("C1"),
                         BASE + "scarf": catalog("P1")}
                notifier = FakeNotifier()

                def check_after_restart(menu):
                    pages[BASE] = menu
                    state = watcher.load_state(path)
                    watcher.check_once(config=settings, state=state, http=FakeHTTP(pages),
                                       notifier=notifier, checkpoint=lambda: watcher.save_state(path, state))
                    watcher.save_state(path, state)

                check_after_restart(present)
                self.assertIn("New shop entry: scarf", notifier.sent[0][1])
                self.assertEqual(notifier.sent[1:], [("product", "P1")])
                notifier.sent.clear()
                check_after_restart(absent)
                check_after_restart(absent)
                self.assertEqual(notifier.sent, [])
                pages[BASE + "scarf"] = catalog("P1", "P2")
                check_after_restart(present)
                self.assertIn("Shop entry back: scarf", notifier.sent[0][1])
                self.assertEqual(notifier.sent[1:], [("product", "P2")])
                notifier.sent.clear()
                check_after_restart(present)
                self.assertEqual(notifier.sent, [])

    def test_multiple_return_alerts_survive_failed_delivery_without_replaying_old_cards(self):
        state = {"schema_version": 1, "notified_shop_ids": ["scarf", "hat"],
                 "seen_products_by_category": {"scarf": ["S1"], "hat": ["H1"]}}
        pages = {BASE: home("socks", "scents"), BASE + "scarf": catalog("S1", "S2"),
                 BASE + "hat": catalog("H1")}
        http = FakeHTTP(pages)
        notifier = FakeNotifier(fail_at=2)
        for _ in range(2):
            watcher.check_once(config=config(), state=state, http=http, notifier=notifier)
        pages[BASE] = home("socks", "scents", "scarf", "hat")
        snapshots = []
        with self.assertRaises(watcher.NotificationDeliveryError):
            watcher.check_once(config=config(), state=state, http=http, notifier=notifier,
                               checkpoint=lambda: snapshots.append(copy.deepcopy(state)))
        self.assertEqual(len(snapshots[0]["pending_notifications"]), 2)
        self.assertIn("Shop entry back: scarf", notifier.sent[0][1])
        self.assertEqual(len(notifier.sent), 1)
        restarted = watcher.validate_state(json.loads(json.dumps(snapshots[-1])))
        watcher.check_once(config=config(), state=restarted, http=http, notifier=notifier)
        self.assertIn("Shop entry back: hat", notifier.sent[1][1])
        self.assertEqual(notifier.sent[2:], [("product", "S2")])
        self.assertEqual(restarted["pending_notifications"], [])

    def test_fresh_category_card_precedes_old_retries_and_baseline_scans(self):
        state = {"pending_category_details": {"hat": {"key": "hat", "label": "Hat", "href": "/hat"}}}
        http = FakeHTTP({BASE: home("socks", "scarf"), BASE + "scarf": catalog("P1"),
                         BASE + "socks": catalog("S1"), BASE + "hat": RuntimeError("offline")})
        notifier = FakeNotifier()
        sends = []
        notifier._record = lambda item: sends.append((item[0], list(http.calls)))
        with self.assertRaises(watcher.ProductScanError):
            watcher.check_once(config=config(monitor_baseline_products=True), state=state,
                               http=http, notifier=notifier)
        self.assertEqual(sends, [("text", [BASE]), ("product", [BASE, BASE + "scarf"])])
        self.assertEqual(http.calls, [BASE, BASE + "scarf", BASE + "hat", BASE + "socks"])
        self.assertIn("hat", state["pending_category_details"])

    def test_failed_early_product_send_does_not_block_baseline_scan(self):
        state = {"seen_products_by_category": {"socks": ["S1"]}}
        http = FakeHTTP({BASE: home("socks", "scarf"), BASE + "scarf": catalog("P1"),
                         BASE + "socks": catalog("S1", "S2")})
        notifier = FakeNotifier(fail_at=2)
        cfg = config(monitor_baseline_products=True)
        with self.assertRaises(watcher.NotificationDeliveryError):
            watcher.check_once(config=cfg, state=state, http=http, notifier=notifier)
        self.assertEqual(notifier.attempts, 2)
        self.assertEqual([i["product"]["key"] for i in state["pending_notifications"]], ["P1", "S2"])
        watcher.check_once(config=cfg, state=state, http=http, notifier=notifier)
        self.assertEqual(notifier.sent[1:], [("product", "P1"), ("product", "S2")])

    def test_single_absence_failed_fetch_and_incomplete_menu_do_not_trigger_return(self):
        present = home("socks", "scents", "scarf")
        absent = home("socks", "scents")
        for gap in ((absent,), (absent, RuntimeError("offline")), (absent, home("socks")),
                    (absent, present, absent)):
            with self.subTest(gap=gap):
                state = {}
                notifier = FakeNotifier()
                pages = {BASE: present, BASE + "scarf": catalog("P1")}
                http = FakeHTTP(pages)
                watcher.check_once(config=config(), state=state, http=http, notifier=notifier)
                notifier.sent.clear()
                for menu in (*gap, present):
                    pages[BASE] = menu
                    if isinstance(menu, Exception):
                        with self.assertRaisesRegex(RuntimeError, "offline"):
                            watcher.check_once(config=config(), state=state, http=http, notifier=notifier)
                    else:
                        watcher.check_once(config=config(), state=state, http=http, notifier=notifier)
                self.assertEqual(notifier.sent, [])

    def test_empty_category_finds_product_on_last_followup_despite_fetch_failure(self):
        empty = '<div class="search-results"></div>' + catalog()
        url = BASE + "scarf"
        pages = {BASE: home("socks", "scents", "scarf"), url: empty}
        http = FakeHTTP(pages)
        notifier = FakeNotifier()
        state = {}

        def check():
            watcher.check_once(config=config(monitor_baseline_products=False), state=state,
                               http=http, notifier=notifier)

        check()
        self.assertEqual(len(notifier.sent), 1)
        self.assertIn("New shop entry: scarf", notifier.sent[0][1])
        check()
        pages[url] = RuntimeError("category offline")
        with self.assertRaises(watcher.ProductScanError):
            check()
        pages[url] = empty
        check()
        self.assertEqual(len(notifier.sent), 1)
        pages[url] = catalog("P1")
        check()
        self.assertEqual(notifier.sent[1:], [("product", "P1")])
        check()
        self.assertEqual(http.calls.count(url), 5)
        self.assertEqual(len(notifier.sent), 2)

    def test_empty_category_stops_after_three_followups_without_baseline_monitor(self):
        url = BASE + "scarf"
        pages = {BASE: home("socks", "scents", "scarf"),
                 url: '<div class="search-results"></div>' + catalog()}
        http = FakeHTTP(pages)
        notifier = FakeNotifier()
        state = {}
        for expected_fetches in (1, 2, 3, 4, 4, 4):
            watcher.check_once(config=config(monitor_baseline_products=False), state=state,
                               http=http, notifier=notifier)
            self.assertEqual(http.calls.count(url), expected_fetches)
        self.assertEqual(len(notifier.sent), 1)
        self.assertIn("New shop entry: scarf", notifier.sent[0][1])

    def _assert_new_category_details_recover_after_restart(self, monitoring, disappears):
        settings = config(monitor_baseline_products=monitoring)
        pages = {BASE: home("socks", "scarf"), BASE + "socks": catalog("S1"),
                 BASE + "scarf": RuntimeError("temporary new category failure")}
        with TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            state = watcher.load_state(path)
            initial_notifier = FakeNotifier()
            with self.assertRaises(watcher.ProductScanError):
                watcher.check_once(
                    config=settings, state=state, http=FakeHTTP(pages), notifier=initial_notifier,
                    checkpoint=lambda: watcher.save_state(path, state),
                )

            # The category header is useful immediately, but its products are
            # still owed even though the category ID has been acknowledged.
            self.assertEqual(len(initial_notifier.sent), 1)
            self.assertEqual(initial_notifier.sent[0][0], "text")
            self.assertIn("New shop entry: scarf", initial_notifier.sent[0][1])
            restarted = watcher.load_state(path)
            self.assertEqual(restarted["notified_shop_ids"], ["scarf"])
            self.assertEqual(restarted["pending_notifications"], [])
            self.assertEqual(restarted["pending_category_details"]["scarf"]["href"], "/scarf")
            self.assertNotIn("scarf", restarted.get("seen_products_by_category", {}))

            pages[BASE] = home("socks") if disappears else home("socks", "scarf")
            pages[BASE + "scarf"] = catalog("P1", "P2")
            recovered_http = FakeHTTP(pages)
            recovered_notifier = FakeNotifier()
            watcher.check_once(
                config=settings, state=restarted, http=recovered_http, notifier=recovered_notifier,
                checkpoint=lambda: watcher.save_state(path, restarted),
            )
            self.assertIn(BASE + "scarf", recovered_http.calls)
            self.assertEqual(recovered_notifier.sent, [("product", "P1"), ("product", "P2")])
            recovered_state = watcher.load_state(path)
            self.assertEqual(recovered_state["pending_category_details"], {})
            self.assertEqual(recovered_state["pending_notifications"], [])
            self.assertEqual(recovered_state["seen_products_by_category"]["scarf"], ["P1", "P2"])

            # A further restart must not replay the recovered category cards.
            final_notifier = FakeNotifier()
            watcher.check_once(
                config=settings, state=recovered_state, http=FakeHTTP(pages), notifier=final_notifier,
                checkpoint=lambda: watcher.save_state(path, recovered_state),
            )
            self.assertEqual(final_notifier.sent, [])

    def test_new_category_details_recover_after_restart_with_monitor_on_or_off(self):
        for monitoring in (False, True):
            with self.subTest(monitoring=monitoring):
                self._assert_new_category_details_recover_after_restart(monitoring, disappears=False)

    def test_new_category_details_recover_after_category_disappears_from_homepage(self):
        for monitoring in (False, True):
            with self.subTest(monitoring=monitoring):
                self._assert_new_category_details_recover_after_restart(monitoring, disappears=True)

    def test_category_failure_preserves_other_baselines_and_alerts(self):
        state = {}
        settings = config(monitor_baseline_products=True)
        pages = {BASE: home("socks", "scents"), BASE + "socks": catalog("S1"),
                 BASE + "scents": RuntimeError("category offline")}
        notifier = FakeNotifier()
        with self.assertRaises(watcher.ProductScanError):
            watcher.check_once(config=settings, state=state, http=FakeHTTP(pages), notifier=notifier)
        self.assertEqual(state["seen_products_by_category"], {"socks": ["S1"]})
        self.assertFalse(state["product_baseline_initialized"])
        pages[BASE + "socks"] = catalog("S1", "S2")
        with self.assertRaises(watcher.ProductScanError):
            watcher.check_once(config=settings, state=state, http=FakeHTTP(pages), notifier=notifier)
        self.assertEqual(notifier.sent, [("product", "S2")])
        pages[BASE + "scents"] = catalog("C1")
        watcher.check_once(config=settings, state=state, http=FakeHTTP(pages), notifier=notifier)
        self.assertTrue(state["product_baseline_initialized"])
        self.assertEqual(notifier.sent, [("product", "S2")])

    def test_first_seen_baseline_category_is_quiet_with_legacy_global_flag(self):
        state = {"schema_version": 1, "product_baseline_initialized": True,
                 "seen_products_by_category": {"socks": ["S1"]}}
        notifier = FakeNotifier()
        watcher.check_once(config=config(monitor_baseline_products=True), state=state, notifier=notifier,
                           http=FakeHTTP({BASE: home("scents"), BASE + "scents": catalog("C1")}))
        self.assertEqual(notifier.sent, [])
        self.assertEqual(state["seen_products_by_category"]["scents"], ["C1"])

    def test_challenge_page_does_not_establish_empty_baseline(self):
        state = {}
        with self.assertRaises(watcher.ProductScanError):
            watcher.check_once(config=config(monitor_baseline_products=True), state=state,
                               notifier=FakeNotifier(), http=FakeHTTP({
                                   BASE: home("socks"), BASE + "socks": "<html>Verify you are human</html>",
                               }))
        self.assertNotIn("socks", state["seen_products_by_category"])

    def test_card_limit_keeps_remaining_product_links_in_summary(self):
        state = {}
        watcher.queue_product_cards(state, [watcher.Product(str(i), f"Item {i}", f"{BASE}{i}.html")
                                          for i in range(4)], BASE + "scarf", config(max_alert_products=1))
        notifier = FakeNotifier()
        watcher.flush_pending_notifications(state, FakeHTTP({}), notifier, lambda: None)
        self.assertEqual(notifier.sent[0], ("product", "0"))
        summary = "".join(value for kind, value in notifier.sent if kind == "text")
        self.assertIn(BASE + "scarf", summary)
        for i in range(1, 4):
            self.assertIn(f"{BASE}{i}.html", summary)

    def test_oversized_product_caption_is_acknowledged_in_chunks(self):
        state = {}
        watcher.queue_product_cards(state, [watcher.Product("P1", "🐍" * 5000, BASE + "P1.html")],
                                    BASE, config())
        notifier = FakeNotifier(fail_at=2)
        with self.assertRaises(watcher.NotificationDeliveryError):
            watcher.flush_pending_notifications(state, FakeHTTP({}), notifier, lambda: None)
        self.assertEqual(len(notifier.sent), 1)
        self.assertLessEqual(len(notifier.sent[0][1].encode("utf-16-le")) // 2, 4096)
        self.assertTrue(state["pending_notifications"])
        self.assertNotEqual(state["pending_notifications"][0]["text"], notifier.sent[0][1])


class StateTests(unittest.TestCase):
    def test_legacy_state_history_survives_atomic_roundtrip(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            state = {"schema_version": 1, "notified_shop_ids": ["scarf"],
                     "seen_products_by_category": {"socks": ["P1"]}, "telegram_update_offset": 123}
            watcher.save_state(path, state)
            self.assertEqual(watcher.load_state(path), state)
            self.assertEqual(list(Path(directory).glob("*.tmp")), [])

    def test_invalid_state_fails_without_resetting_or_overwriting(self):
        invalid = ['{"broken":', '[]', '{"schema_version":99}',
                   '{"shop_absences":{"scarf":true}}', '{"shop_absences":{"hat":3}}',
                   '{"pending_category_details":{"hat":{"key":"hat","label":"Hat","href":"/hat","empty_checks":-1}}}',
                   '{"notified_shop_ids":"scarf"}', '{"seen_products_by_category":{"socks":"P1"}}',
                   '{"pending_notifications":[{"kind":"other"}]}',
                   '{"pending_notifications":[{"kind":"product","product":{"key":"P1"}}]}']
        with TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            for source in invalid:
                with self.subTest(source=source):
                    path.write_text(source)
                    with self.assertRaises(watcher.StateError):
                        watcher.load_state(path)
                    self.assertEqual(path.read_text(), source)

    def test_failed_replace_keeps_previous_valid_state_and_cleans_temp(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            watcher.save_state(path, {"schema_version": 1})
            with patch.object(watcher.os, "replace", side_effect=OSError("disk unavailable")):
                with self.assertRaises(watcher.StateError):
                    watcher.save_state(path, {"schema_version": 2})
            self.assertEqual(watcher.load_state(path), {"schema_version": 1})
            self.assertEqual(len(list(Path(directory).iterdir())), 1)

    def test_category_url_must_be_http_and_on_configured_origin(self):
        for href in ("javascript:void(0)", "mailto:test@example.org", "https://example.org/scarf", "#menu"):
            with self.subTest(href=href):
                self.assertEqual(watcher.valid_category_url(watcher.ShopEntry("x", "X", href), BASE), "")
        self.assertEqual(watcher.valid_category_url(watcher.ShopEntry("x", "X", "/scarf#top"), BASE), BASE + "scarf")


if __name__ == "__main__":
    unittest.main()
