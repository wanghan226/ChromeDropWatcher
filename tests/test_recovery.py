"""Offline integration tests for outages, reconnects, and process restarts."""

import contextlib
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import chrome_drop_watcher as watcher


BASE = "https://www.chromehearts.com/"


def run_scenario(state_path, *, site_offline=(), telegram_offline=(), once=False):
    """Run real main/check/queue code; replace only external effects and time."""
    phase = 0
    now = 0.0
    sent = []
    fetches = []
    command_polls = []
    snapshots = []
    original_handlers = {signum: object() for signum in (signal.SIGINT, signal.SIGTERM)}
    handlers = dict(original_handlers)

    def set_signal(signum, handler):
        previous = handlers[signum]
        handlers[signum] = handler
        return previous

    def sleep(seconds):
        nonlocal phase, now
        now += seconds
        snapshots.append(watcher.load_state(state_path))
        phase += 1
        if phase == 4:
            handlers[signal.SIGTERM](signal.SIGTERM, None)
        elif phase > 4:
            raise AssertionError("Watcher ignored its stop signal")

    def get_text(url):
        fetches.append((phase, url))
        if phase in site_offline:
            raise OSError("simulated website connection unavailable")
        if url == BASE:
            return '<a class="b-dropdown-menu_item" id="scarf" href="/scarf">Scarf</a>'
        if url != BASE + "scarf":
            raise AssertionError(f"Unexpected HTTP request: {url}")
        keys = ["P1"] if phase == 0 else ["P1", "P2"]
        return '<script type="application/ld+json">' + json.dumps({
            "@type": "ItemList",
            "itemListElement": [{"url": f"{BASE}scarf/item-{key}/{key}.html"} for key in keys],
        }) + '</script>'

    def record(kind, payload):
        if phase in telegram_offline:
            raise OSError("simulated Telegram connection unavailable")
        sent.append((kind, payload))

    def get_updates(**_kwargs):
        command_polls.append(phase)
        if phase in telegram_offline:
            raise OSError("simulated Telegram command connection unavailable")
        return []

    http = mock.Mock()
    http.get_text.side_effect = get_text
    notifier = mock.Mock()
    notifier.dry_run = False
    notifier.token = "offline-test-token"
    notifier.chat_id = "offline-test-chat"
    notifier.send.side_effect = lambda text: record("text", text)
    notifier.send_product.side_effect = lambda product, *_args, **_kwargs: record("product", product.key)
    notifier.get_updates.side_effect = get_updates
    if 0 in telegram_offline:
        notifier.set_my_commands.side_effect = OSError("simulated Telegram menu connection unavailable")
    environment = {
        "TELEGRAM_BOT_TOKEN": "offline-test-token",
        "TELEGRAM_CHAT_ID": "offline-test-chat",
        "STATE_FILE": str(state_path),
        "LOG_FILE": str(state_path.parent / "test.log"),
    }
    arguments = [
        "--env-file", str(state_path.parent / "absent.env"),
        "--interval", "1", "--jitter", "0", "--known-shop-ids", "socks,scents",
        "--monitor-baseline-products", "--no-fetch-product-details", "--no-send-product-photos",
    ]
    if once:
        arguments.append("--once")
    with contextlib.ExitStack() as stack:
        stack.enter_context(mock.patch.dict(os.environ, environment, clear=True))
        stack.enter_context(mock.patch.object(watcher, "configure_logging"))
        stack.enter_context(mock.patch.object(watcher.logging, "exception"))
        stack.enter_context(mock.patch.object(watcher.logging, "warning"))
        http_constructor = stack.enter_context(mock.patch.object(watcher, "HttpClient", return_value=http))
        notifier_constructor = stack.enter_context(mock.patch.object(watcher, "TelegramNotifier", return_value=notifier))
        stack.enter_context(mock.patch.object(watcher.signal, "signal", side_effect=set_signal))
        stack.enter_context(mock.patch.object(watcher.time, "monotonic", side_effect=lambda: now))
        stack.enter_context(mock.patch.object(watcher.time, "sleep", side_effect=sleep))
        stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
        result = watcher.main(arguments)
    return {
        "result": result, "sent": sent, "fetches": fetches,
        "command_polls": command_polls, "snapshots": snapshots,
        "constructors": [http_constructor.call_count, notifier_constructor.call_count],
        "signals_restored": handlers == original_handlers,
    }


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state_path = Path(directory.name) / "state.json"

    def seed_pending(self):
        state = watcher.load_state(self.state_path)
        watcher.queue_text(state, "previously queued release")
        watcher.save_state(self.state_path, state)

    def test_continuous_website_outage_recovers_without_restarting(self):
        self.seed_pending()
        report = run_scenario(self.state_path, site_offline=(0, 1))
        self.assertEqual(report["result"], 0)
        self.assertEqual(report["constructors"], [1, 1])
        self.assertTrue(report["signals_restored"])
        self.assertEqual([phase for phase, url in report["fetches"] if url == BASE], [0, 1, 2, 3])
        for failed_state in report["snapshots"][:2]:
            self.assertIn("website connection unavailable", failed_state["last_error"]["message"])
            self.assertEqual(failed_state["pending_notifications"], [])
        self.assertEqual(report["sent"][0], ("text", "previously queued release"))
        self.assertEqual([item for item in report["sent"] if item[0] == "product"],
                         [("product", "P1"), ("product", "P2")])
        self.assertEqual(len(report["sent"]), 4)
        recovered = watcher.load_state(self.state_path)
        self.assertNotIn("last_error", recovered)
        self.assertIn("last_checked_at", recovered)
        self.assertEqual(recovered["pending_notifications"], [])

    def test_continuous_telegram_outage_keeps_detecting_and_flushes_after_reconnect(self):
        self.seed_pending()
        report = run_scenario(self.state_path, telegram_offline=(0, 1))
        self.assertEqual(report["result"], 0)
        self.assertEqual(report["constructors"], [1, 1])
        self.assertTrue(report["signals_restored"])
        self.assertEqual(report["command_polls"], [0, 1, 2, 3])
        self.assertEqual([len(snapshot["pending_notifications"]) for snapshot in report["snapshots"]],
                         [3, 4, 0, 0])
        self.assertEqual(report["snapshots"][1]["seen_products_by_category"]["scarf"], ["P1", "P2"])
        self.assertIn("Telegram delivery failed", report["snapshots"][1]["last_error"]["message"])
        self.assertEqual(report["sent"][0], ("text", "previously queued release"))
        self.assertEqual(report["sent"][2:], [("product", "P1"), ("product", "P2")])
        self.assertNotIn("last_error", watcher.load_state(self.state_path))

    def test_fresh_process_reloads_pending_queue_and_does_not_replay_acknowledged_alerts(self):
        self.seed_pending()
        repository = Path(watcher.__file__).parent
        script = (
            "import json, sys\n"
            "from pathlib import Path\n"
            "sys.path.insert(0, str(Path.cwd() / 'tests'))\n"
            "from test_recovery import run_scenario\n"
            "report = run_scenario(Path(sys.argv[1]), once=True, "
            "telegram_offline=(0,) if sys.argv[2] == 'offline' else ())\n"
            "print(json.dumps(report))\n"
        )

        def child(mode):
            completed = subprocess.run(
                [sys.executable, "-c", script, str(self.state_path), mode],
                cwd=repository, env={}, capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            return json.loads(completed.stdout)

        failed = child("offline")
        self.assertEqual(failed["result"], 1)
        self.assertEqual(failed["sent"], [])
        self.assertEqual(len(watcher.load_state(self.state_path)["pending_notifications"]), 3)
        recovered = child("online")
        self.assertEqual(recovered["result"], 0)
        self.assertEqual(len(recovered["sent"]), 3)
        self.assertEqual(recovered["sent"][-1], ["product", "P1"])
        self.assertEqual(watcher.load_state(self.state_path)["pending_notifications"], [])
        restarted_again = child("online")
        self.assertEqual(restarted_again["result"], 0)
        self.assertEqual(restarted_again["sent"], [])


if __name__ == "__main__":
    unittest.main()
