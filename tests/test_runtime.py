import contextlib
import io
import json
import logging
import os
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import chrome_drop_watcher as watcher


class ConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.environment = mock.patch.dict(os.environ, {}, clear=True)
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def test_default_monitoring_and_log_settings(self):
        args = watcher.parse_args([])
        self.assertEqual(args.interval, 60)
        self.assertEqual(args.jitter, 3)
        self.assertEqual(args.failure_retry_seconds, 30)
        self.assertEqual(args.log_backup_count, 0)

    def test_zero_backups_keeps_one_bounded_current_log(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "current.log"
            with contextlib.closing(watcher.WatcherLogHandler(
                path, maxBytes=80, backupCount=0, encoding="utf-8",
            )) as handler:
                for i in range(50):
                    handler.handle(logging.makeLogRecord({"msg": f"check number {i}"}))
            self.assertEqual(list(path.parent.iterdir()), [path])
            self.assertLessEqual(path.stat().st_size, 80)
            self.assertTrue(path.read_text().endswith("check number 49\n"))

    def test_numeric_environment_is_validated_after_cli_overrides(self):
        with mock.patch.dict(os.environ, {"CHECK_INTERVAL_SECONDS": "invalid"}):
            self.assertEqual(watcher.parse_args(["--interval", "42"]).interval, 42)
            with contextlib.redirect_stderr(io.StringIO()) as output:
                with self.assertRaises(SystemExit) as error:
                    watcher.parse_args([])
            self.assertEqual(error.exception.code, 2)
            self.assertIn("--interval", output.getvalue())
            self.assertIn("positive integer", output.getvalue())

    def test_failure_retry_environment_and_cli_override(self):
        self.assertEqual(watcher.parse_args([]).failure_retry_seconds, 30)
        with mock.patch.dict(os.environ, {"FAILURE_RETRY_SECONDS": "12"}):
            self.assertEqual(watcher.parse_args([]).failure_retry_seconds, 12)
            self.assertEqual(watcher.parse_args(["--failure-retry-seconds", "8"]).failure_retry_seconds, 8)
        with mock.patch.dict(os.environ, {"FAILURE_RETRY_SECONDS": "invalid"}):
            self.assertEqual(watcher.parse_args(["--failure-retry-seconds", "8"]).failure_retry_seconds, 8)
            with contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    watcher.parse_args([])

    def test_positive_and_nonnegative_limits(self):
        positive_options = [
            "--interval", "--failure-retry-seconds", "--timeout", "--max-alert-products",
            "--telegram-command-poll-seconds", "--log-max-bytes",
        ]
        for option in positive_options:
            for value in ("0", "-1", "1.5", "nan"):
                with self.subTest(option=option, value=value):
                    with contextlib.redirect_stderr(io.StringIO()):
                        with self.assertRaises(SystemExit):
                            watcher.parse_args([option, value])
        for option in ("--jitter", "--log-backup-count"):
            with self.subTest(option=option):
                self.assertEqual(getattr(watcher.parse_args([option, "0"]), option[2:].replace("-", "_")), 0)
                with contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit):
                        watcher.parse_args([option, "-1"])

    def test_invalid_boolean_has_name_and_cli_can_override(self):
        with mock.patch.dict(os.environ, {"FETCH_PRODUCT_DETAILS": "tru"}):
            self.assertFalse(watcher.parse_args(["--no-fetch-product-details"]).fetch_product_details)
            with contextlib.redirect_stderr(io.StringIO()) as output:
                with self.assertRaises(SystemExit):
                    watcher.parse_args([])
            self.assertIn("FETCH_PRODUCT_DETAILS", output.getvalue())
        for value, expected in (("YES", True), (" 0 ", False), ("off", False), ("on", True)):
            with mock.patch.dict(os.environ, {"FLAG": value}):
                self.assertIs(watcher.parse_bool_env("FLAG", False), expected)

    def test_one_off_modes_are_mutually_exclusive(self):
        modes = ["--once", "--health-check", "--test-telegram", "--sync-telegram-command-menu"]
        for index, first in enumerate(modes):
            for second in modes[index + 1:]:
                with self.subTest(first=first, second=second):
                    with contextlib.redirect_stderr(io.StringIO()):
                        with self.assertRaises(SystemExit):
                            watcher.parse_args([first, second])

    def test_invalid_url_log_level_and_conflicting_file_paths(self):
        invalid_arguments = [
            ["--base-url", "file:///tmp/test"],
            ["--state-file", ""],
            ["--state-file", "/tmp/watcher-test.json", "--log-file", "/tmp/watcher-test.json"],
            ["--state-file", "/tmp/watcher-test.json", "--log-file", "/tmp/watcher-test.json.lock"],
        ]
        for arguments in invalid_arguments:
            with self.subTest(arguments=arguments), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    watcher.parse_args(arguments)
        with mock.patch.dict(os.environ, {"LOG_LEVEL": "verbose"}):
            with contextlib.redirect_stderr(io.StringIO()) as output:
                with self.assertRaises(SystemExit):
                    watcher.parse_args([])
            self.assertIn("LOG_LEVEL", output.getvalue())


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.state_path = self.root / "state.json"
        self.env_path = self.root / "test.env"
        self.env_path.write_text("", encoding="utf-8")
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(mock.patch.dict(os.environ, {
            "STATE_FILE": str(self.state_path),
            "LOG_FILE": str(self.root / "watcher.log"),
            "TELEGRAM_BOT_TOKEN": "test-token",
            "TELEGRAM_CHAT_ID": "test-chat",
        }, clear=True))
        self.stack.enter_context(mock.patch.object(watcher, "configure_logging"))
        self.stack.enter_context(mock.patch.object(watcher.logging, "exception"))
        self.stack.enter_context(mock.patch.object(watcher.logging, "error"))
        self.http = self.stack.enter_context(mock.patch.object(watcher, "HttpClient"))
        self.notifier = self.stack.enter_context(mock.patch.object(watcher, "TelegramNotifier"))
        self.commands = self.stack.enter_context(mock.patch.object(watcher, "process_telegram_commands", return_value=False))
        self.sync = self.stack.enter_context(mock.patch.object(watcher, "sync_telegram_command_menu_safely"))

    def run_main(self, *arguments):
        with contextlib.redirect_stderr(io.StringIO()) as output:
            result = watcher.main(["--env-file", str(self.env_path), *arguments])
        return result, output.getvalue()

    def write_existing_state(self):
        self.state_path.write_text(json.dumps({
            "schema_version": 1,
            "notified_shop_ids": ["already-alerted"],
        }), encoding="utf-8")
        return self.state_path.read_bytes()

    def test_env_file_loaded_before_full_validation(self):
        self.env_path.write_text("CHECK_INTERVAL_SECONDS=invalid\n", encoding="utf-8")
        with mock.patch.object(watcher, "check_once") as check:
            result, output = self.run_main("--once", "--interval", "42")
        self.assertEqual((result, output), (0, ""))
        self.assertEqual(check.call_args.kwargs["config"].interval, 42)

    def test_bad_env_value_returns_usage_error_without_traceback(self):
        self.env_path.write_text("HTTP_TIMEOUT_SECONDS=broken\n", encoding="utf-8")
        result, output = self.run_main("--once")
        self.assertEqual(result, 2)
        self.assertIn("--timeout", output)
        self.assertNotIn("Traceback", output)
        self.http.assert_not_called()

    def test_empty_argv_does_not_use_process_arguments(self):
        with mock.patch.object(sys, "argv", ["watcher", "--not-an-option"]):
            with mock.patch.object(watcher, "load_env_file"):
                with mock.patch.object(watcher, "_run_monitoring", return_value=0) as run:
                    self.assertEqual(watcher.main([]), 0)
        run.assert_called_once()

    def test_once_saves_success_without_menu_sync_or_command_poll(self):
        def check(**kwargs):
            kwargs["state"]["last_checked_at"] = "2026-01-01T00:00:00+00:00"
            kwargs["checkpoint"]()

        with mock.patch.object(watcher, "check_once", side_effect=check):
            self.assertEqual(self.run_main("--once"), (0, ""))
        self.assertIn("last_checked_at", json.loads(self.state_path.read_text()))
        self.sync.assert_not_called()
        self.commands.assert_not_called()

    def test_once_failure_returns_nonzero_and_records_error(self):
        with mock.patch.object(watcher, "check_once", side_effect=RuntimeError("homepage unavailable")):
            result, output = self.run_main("--once")
        self.assertEqual(result, 1)
        self.assertIn("homepage unavailable", output)
        self.assertEqual(json.loads(self.state_path.read_text())["last_error"]["message"], "homepage unavailable")
        self.sync.assert_not_called()
        self.commands.assert_not_called()

    def test_dry_run_success_and_failure_preserve_state_bytes(self):
        before = self.write_existing_state()
        for fail in (False, True):
            with self.subTest(fail=fail):
                def check(**kwargs):
                    kwargs["state"]["notified_shop_ids"].append("preview-only")
                    kwargs["checkpoint"]()
                    if fail:
                        raise RuntimeError("simulated failure")

                with mock.patch.object(watcher, "save_state") as save:
                    with mock.patch.object(watcher, "check_once", side_effect=check):
                        result, _ = self.run_main("--once", "--dry-run")
                self.assertEqual(result, int(fail))
                save.assert_not_called()
                self.assertEqual(self.state_path.read_bytes(), before)
        self.assertFalse(self.state_path.with_suffix(".json.lock").exists())
        self.sync.assert_not_called()
        self.commands.assert_not_called()

    def test_continuous_dry_run_skips_command_poll_and_restores_signals(self):
        before = self.write_existing_state()
        original_handlers = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
        with mock.patch.object(watcher, "check_once"):
            with mock.patch.object(watcher.time, "sleep", side_effect=KeyboardInterrupt):
                result, _ = self.run_main("--dry-run")
        self.assertEqual(result, 130)
        self.assertEqual(self.state_path.read_bytes(), before)
        self.assertEqual({sig: signal.getsignal(sig) for sig in original_handlers}, original_handlers)
        self.sync.assert_not_called()
        self.commands.assert_not_called()

    def run_clocked_checks(self, *, interval, retry, jitter=0, poll_delay=0, failed_cycles=(),
                           check_durations=()):
        now = 0.0
        starts = []
        handlers = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
        previous = dict(handlers)

        def set_signal(signum, handler):
            old = handlers[signum]
            handlers[signum] = handler
            return old

        def sleep(seconds):
            nonlocal now
            now += seconds

        def poll(**_kwargs):
            nonlocal now
            now += poll_delay
            if poll_delay:
                raise OSError("simulated Telegram timeout")

        def check(**_kwargs):
            nonlocal now
            starts.append(now)
            cycle = len(starts)
            if cycle <= len(check_durations):
                now += check_durations[cycle - 1]
            if cycle == 4:
                handlers[signal.SIGTERM](signal.SIGTERM, None)
            elif cycle > 4:
                raise AssertionError("Watcher ignored its stop signal")
            if cycle in failed_cycles:
                raise OSError("simulated website outage")

        self.commands.side_effect = poll
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(watcher.signal, "signal", side_effect=set_signal))
            stack.enter_context(mock.patch.object(watcher.time, "monotonic", side_effect=lambda: now))
            sleep_mock = stack.enter_context(mock.patch.object(watcher.time, "sleep", side_effect=sleep))
            random_mock = stack.enter_context(mock.patch.object(watcher.random, "randint", return_value=jitter))
            stack.enter_context(mock.patch.object(watcher.logging, "warning"))
            stack.enter_context(mock.patch.object(watcher, "check_once", side_effect=check))
            self.assertEqual(self.run_main(
                "--interval", str(interval), "--failure-retry-seconds", str(retry), "--jitter", str(jitter),
            ), (0, ""))
        self.assertEqual(handlers, previous)
        return starts, sleep_mock.call_count, random_mock.call_count

    def test_success_interval_runs_from_scan_start_including_jitter(self):
        starts, _, _ = self.run_clocked_checks(
            interval=60, retry=30, jitter=3, check_durations=(8, 17, 42),
        )
        self.assertEqual(starts, [0, 63, 126, 189])

    def test_overrun_does_not_trigger_a_burst_of_missed_scans(self):
        starts, _, _ = self.run_clocked_checks(
            interval=60, retry=30, check_durations=(155, 2, 4),
        )
        # After a long scan, each subsequent interval uses the new start time.
        self.assertGreaterEqual(starts[1], 155)
        self.assertEqual(starts[2:], [starts[1] + 60, starts[1] + 120])

    def test_failure_retry_waits_from_scan_end_and_resumes_normal_cadence(self):
        starts, _, jitter_calls = self.run_clocked_checks(
            interval=60, retry=30, jitter=3, failed_cycles=(1, 2), check_durations=(12, 75, 4),
        )
        self.assertEqual(starts, [0, 42, 147, 210])
        self.assertEqual(jitter_calls, 1)

    def test_failed_checks_retry_early_but_success_keeps_interval_and_jitter(self):
        for interval, expected in ((300, [0, 307, 337, 367]), (10, [0, 17, 27, 37])):
            with self.subTest(interval=interval):
                starts, _, jitter_calls = self.run_clocked_checks(
                    interval=interval, retry=30, jitter=7, failed_cycles=(2, 3),
                )
                self.assertEqual(starts, expected)
                self.assertEqual(jitter_calls, 1)

    def test_slow_command_timeouts_count_toward_failed_check_retry_deadline(self):
        starts, sleeps, jitter_calls = self.run_clocked_checks(
            interval=300, retry=30, poll_delay=40, failed_cycles=(1, 2, 3),
        )
        self.assertEqual(starts, [0, 40, 80, 120])
        self.assertEqual(sleeps, 0)
        self.assertEqual(jitter_calls, 0)

    def test_missing_telegram_credentials_does_not_load_or_save_state(self):
        with mock.patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": ""}):
            with mock.patch.object(watcher, "load_state") as load:
                result, output = self.run_main("--once")
        self.assertEqual(result, 1)
        self.assertIn("TELEGRAM_BOT_TOKEN", output)
        load.assert_not_called()
        self.assertFalse(self.state_path.exists())

    def test_state_save_failure_stops_without_retrying_cycle(self):
        with mock.patch.object(watcher, "save_state", side_effect=OSError("disk full")) as save:
            with mock.patch.object(watcher, "check_once") as check:
                result, output = self.run_main("--once")
        self.assertEqual(result, 1)
        self.assertIn("Cannot save state", output)
        self.assertIn("disk full", output)
        check.assert_called_once()
        save.assert_called_once()

    def test_command_checkpoint_failure_stops_continuous_monitoring(self):
        self.commands.side_effect = lambda **kwargs: kwargs["checkpoint"]()
        with mock.patch.object(watcher, "save_state", side_effect=[None, OSError("disk full")]) as save:
            with mock.patch.object(watcher, "check_once") as check:
                with mock.patch.object(watcher.time, "sleep") as sleep:
                    result, output = self.run_main()
        self.assertEqual(result, 1)
        self.assertIn("Cannot save state", output)
        check.assert_called_once()
        self.assertEqual(save.call_count, 2)
        sleep.assert_not_called()

    def test_dry_run_without_prior_state_creates_no_state_or_lock(self):
        def check(**kwargs):
            kwargs["state"]["notified_shop_ids"] = ["preview-only"]
            kwargs["checkpoint"]()

        with mock.patch.object(watcher, "check_once", side_effect=check):
            self.assertEqual(self.run_main("--once", "--dry-run"), (0, ""))
        self.assertFalse(self.state_path.exists())
        self.assertFalse(self.state_path.with_suffix(".json.lock").exists())

    def test_state_load_error_is_readable_and_leaves_file_unchanged(self):
        self.state_path.write_text("{invalid json", encoding="utf-8")
        with mock.patch.object(watcher, "check_once") as check:
            result, output = self.run_main("--once")
        self.assertEqual(result, 1)
        self.assertNotIn("Traceback", output)
        self.assertTrue(output.strip())
        self.assertEqual(self.state_path.read_text(), "{invalid json")
        check.assert_not_called()

    def test_explicit_telegram_action_does_not_load_state(self):
        self.state_path.write_text("{broken", encoding="utf-8")
        with mock.patch.object(watcher, "load_state") as load:
            self.assertEqual(self.run_main("--test-telegram"), (0, ""))
        load.assert_not_called()
        self.notifier.return_value.send.assert_called_once()

    def test_health_check_rejects_corrupt_state_without_fetching_or_writing(self):
        self.state_path.write_text("{broken", encoding="utf-8")
        with mock.patch.object(watcher, "save_state") as save:
            with contextlib.redirect_stdout(io.StringIO()):
                result, output = self.run_main("--health-check")
        self.assertEqual(result, 1)
        self.assertIn("Invalid state file", output)
        self.assertNotIn("Traceback", output)
        self.assertEqual(self.state_path.read_text(), "{broken")
        self.http.return_value.get_text.assert_not_called()
        self.notifier.return_value.send.assert_not_called()
        save.assert_not_called()
        self.assertFalse(self.state_path.with_suffix(".json.lock").exists())

    def test_health_check_validates_state_and_reports_pending_without_mutation(self):
        self.state_path.write_text(json.dumps({
            "schema_version": 2,
            "pending_notifications": [{"kind": "text", "text": "pending release"}],
        }), encoding="utf-8")
        before = self.state_path.read_bytes()
        alias = self.root / "state-alias.json"
        alias.symlink_to(self.state_path)
        self.http.return_value.get_text.return_value = (
            '<a class="b-dropdown-menu_item" href="/socks" id="socks">Socks</a>'
        )
        with mock.patch.object(watcher, "save_state") as save:
            with contextlib.redirect_stdout(io.StringIO()) as output:
                result, error = self.run_main("--health-check", "--state-file", str(alias))
        self.assertEqual((result, error), (0, ""))
        self.assertIn(f"State file: {self.state_path.name}", output.getvalue())
        self.assertIn("State validation: OK", output.getvalue())
        self.assertIn("Pending notifications: 1", output.getvalue())
        self.assertIn("credentials not authenticated", output.getvalue())
        self.assertEqual(self.state_path.read_bytes(), before)
        self.notifier.return_value.send.assert_not_called()
        save.assert_not_called()
        self.assertFalse(self.state_path.with_suffix(".json.lock").exists())

    def test_health_check_accepts_missing_state_without_creating_file(self):
        self.http.return_value.get_text.return_value = (
            '<a class="b-dropdown-menu_item" href="/socks" id="socks">Socks</a>'
        )
        with contextlib.redirect_stdout(io.StringIO()) as output:
            result, error = self.run_main("--health-check")
        self.assertEqual((result, error), (0, ""))
        self.assertIn("new state; file does not exist", output.getvalue())
        self.assertFalse(self.state_path.exists())
        self.assertFalse(self.state_path.with_suffix(".json.lock").exists())

    def test_env_file_read_error_is_readable(self):
        with mock.patch.object(watcher, "load_env_file", side_effect=OSError("cannot read env file")):
            result, output = self.run_main("--once")
        self.assertEqual(result, 1)
        self.assertIn("cannot read env file", output)
        self.assertNotIn("Traceback", output)

    def test_second_once_instance_is_rejected_before_state_load(self):
        with watcher.single_instance_lock(self.state_path):
            with mock.patch.object(watcher, "load_state") as load:
                result, output = self.run_main("--once")
        self.assertEqual(result, 1)
        self.assertIn("Another watcher", output)
        load.assert_not_called()
        # The lock is reusable after a run exits, including failed runs.
        with watcher.single_instance_lock(self.state_path):
            pass


class InstanceLockTests(unittest.TestCase):
    def test_canonical_path_aliases_share_the_same_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "alias").symlink_to(root, target_is_directory=True)
            state = root / "state.json"
            with watcher.single_instance_lock(state):
                with self.assertRaisesRegex(RuntimeError, "Another watcher"):
                    with watcher.single_instance_lock(root / "alias" / "state.json"):
                        self.fail("alias bypassed the lock")

    def test_another_process_cannot_acquire_held_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "state.json"
            script = (
                "import sys\n"
                "from pathlib import Path\n"
                "from chrome_drop_watcher import single_instance_lock\n"
                "try:\n"
                "    with single_instance_lock(Path(sys.argv[1])):\n"
                "        pass\n"
                "except RuntimeError as exc:\n"
                "    print(exc)\n"
                "    sys.exit(7)\n"
            )
            with watcher.single_instance_lock(state):
                child = subprocess.run(
                    [sys.executable, "-c", script, str(state)],
                    cwd=str(Path(watcher.__file__).parent),
                    text=True, capture_output=True, timeout=10,
                )
            self.assertEqual(child.returncode, 7, child.stderr)
            self.assertIn("Another watcher", child.stdout)


if __name__ == "__main__":
    unittest.main()
