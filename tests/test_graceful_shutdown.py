import os
import signal
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from nucosen import clock, nucosen


class GracefulShutdownTests(unittest.TestCase):
    def tearDown(self):
        clock.reset_shutdown()

    def test_wait_until_exits_immediately_when_shutdown_already_requested(self):
        clock.request_shutdown()
        start = time.monotonic()
        with self.assertRaises(SystemExit) as ctx:
            clock.waitUntil(datetime.now(timezone.utc) + timedelta(seconds=30))
        elapsed = time.monotonic() - start
        self.assertEqual(ctx.exception.code, 0)
        self.assertLess(elapsed, 0.5)

    def test_wait_until_wakes_promptly_on_request_shutdown(self):
        clock.reset_shutdown()
        timer = threading.Timer(0.1, clock.request_shutdown)
        timer.start()
        try:
            start = time.monotonic()
            with self.assertRaises(SystemExit) as ctx:
                clock.waitUntil(datetime.now(timezone.utc) + timedelta(seconds=30))
            elapsed = time.monotonic() - start
        finally:
            timer.cancel()
        self.assertEqual(ctx.exception.code, 0)
        self.assertLess(elapsed, 2.0)

    def test_run_registers_sigterm_and_restores_handlers(self):
        prev_term = signal.getsignal(signal.SIGTERM)
        prev_int = signal.getsignal(signal.SIGINT)
        fake_db = mock.Mock()
        fake_db.get_settings.side_effect = lambda: signal.raise_signal(signal.SIGTERM)

        with mock.patch.object(nucosen.db, "RestDbIo", return_value=fake_db):
            with self.assertRaises(SystemExit) as ctx:
                nucosen.run()

        self.assertEqual(ctx.exception.code, 0)
        self.assertTrue(clock.is_shutdown_requested())
        self.assertIs(signal.getsignal(signal.SIGTERM), prev_term)
        self.assertIs(signal.getsignal(signal.SIGINT), prev_int)

    def test_run_in_worker_thread_does_not_fail_signal_registration(self):
        result: dict[str, object] = {}

        def target():
            fake_db = mock.Mock()
            fake_db.get_settings.side_effect = SystemExit(0)
            with mock.patch.object(nucosen.db, "RestDbIo", return_value=fake_db):
                try:
                    nucosen.run()
                except SystemExit as exc:
                    result["code"] = exc.code
                except Exception as exc:  # pragma: no cover
                    result["err"] = exc

        t = threading.Thread(target=target)
        t.start()
        t.join(timeout=5)
        self.assertFalse(t.is_alive())
        self.assertNotIn("err", result)
        self.assertEqual(result.get("code"), 0)

    def test_wait_until_past_deadline_still_raises_if_shutdown_requested(self):
        clock.request_shutdown()
        with self.assertRaises(SystemExit) as ctx:
            clock.waitUntil(datetime.now(timezone.utc) - timedelta(seconds=5))
        self.assertEqual(ctx.exception.code, 0)


if __name__ == "__main__":
    unittest.main()
