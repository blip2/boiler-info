"""Run with: python -m unittest test_lockout"""

import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

import lockout


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"])).decode()
        if self.server.status == 200:
            self.server.got.append((time.monotonic(), self.headers["Priority"], body))
            self.server.auth = self.headers["Authorization"]
        self.send_response(self.server.status)
        self.end_headers()

    def log_message(self, *args):
        pass


class LockoutTests(unittest.TestCase):
    def setUp(self):
        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.server.status, self.server.got = 200, []
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        for name, value in [("MIN_GAP", 1), ("EXPIRES", 2), ("RETRY", 0.1), ("BURNER_WINDOW", 0.2)]:
            patch = mock.patch.object(lockout, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        patch = mock.patch("builtins.print")
        patch.start()
        self.addCleanup(patch.stop)
        self.alert = lockout.LockoutAlert(f"http://127.0.0.1:{self.server.server_port}/lmws")
        self.alert.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def feed(self, *states, burner=False, pressure=5):
        for state in states:
            self.alert.update(state, burner, pressure)

    def test_alerts_once_per_lockout(self):
        self.feed(False, True, True, True, pressure=6.93)
        time.sleep(1.5)
        self.assertEqual(len(self.server.got), 1)
        self.assertEqual(self.server.got[0][1], "low")
        self.assertIn("6.9 bar", self.server.got[0][2])

    def test_high_if_burner_was_just_on(self):
        self.feed(False, burner=True)
        self.feed(True)
        time.sleep(0.2)
        self.assertEqual(self.server.got[0][1], "high")

    def test_high_if_burner_still_shows_on(self):
        self.feed(False)
        self.feed(True, burner=True)
        time.sleep(0.2)
        self.assertEqual(self.server.got[0][1], "high")

    def test_low_if_burner_stopped_earlier(self):
        self.feed(False, burner=True)
        time.sleep(0.3)
        self.feed(False, True)
        time.sleep(0.2)
        self.assertEqual(self.server.got[0][1], "low")

    def lockout(self, burner):
        """A lockout, after any earlier one has cleared and the burner's last run is long enough ago."""
        time.sleep(0.25)
        self.feed(False, burner=burner)
        self.feed(True)

    def test_low_never_replaces_a_waiting_high(self):
        for burner in (True, True, False):
            self.lockout(burner)
        time.sleep(1)
        self.assertEqual([got[1] for got in self.server.got], ["high", "high"])
        self.assertGreaterEqual(self.server.got[1][0] - self.server.got[0][0], 0.95)

    def test_high_does_not_wait_after_a_low(self):
        for burner in (False, False, True):  # the second low is waiting when the high arrives
            self.lockout(burner)
        time.sleep(0.2)
        self.assertEqual([got[1] for got in self.server.got], ["low", "high"])

    def test_low_waits_after_a_high(self):
        for burner in (True, False):
            self.lockout(burner)
        time.sleep(0.3)
        self.assertEqual([got[1] for got in self.server.got], ["high"])
        time.sleep(0.8)
        self.assertEqual([got[1] for got in self.server.got], ["high", "low"])

    def test_token_is_sent_only_if_set(self):
        self.alert.send("x")
        self.assertIsNone(self.server.auth)
        lockout.LockoutAlert(self.alert.url, "tk_test").send("x")
        self.assertEqual(self.server.auth, "Bearer tk_test")

    def test_nothing_if_already_locked_at_startup(self):
        self.feed(True, True, False)
        time.sleep(0.3)
        self.assertEqual(self.server.got, [])

    def test_burst_is_limited_and_newest_kept(self):
        self.feed(False, True)
        time.sleep(0.3)
        for pressure in (1, 2, 3):
            self.feed(False, True, pressure=pressure)
        time.sleep(2.2)
        self.assertEqual(len(self.server.got), 2)
        self.assertGreaterEqual(self.server.got[1][0] - self.server.got[0][0], 0.95)
        self.assertIn("3.0 bar", self.server.got[1][2])

    def test_retries_until_it_gets_through(self):
        self.server.status = 500
        self.feed(False, True)
        time.sleep(0.4)
        self.server.status = 200
        time.sleep(0.4)
        self.assertEqual(len(self.server.got), 1)

    def test_old_alerts_are_dropped(self):
        self.server.status = 500
        self.feed(False, True)
        time.sleep(2.5)
        self.server.status = 200
        time.sleep(0.4)
        self.assertEqual(self.server.got, [])


if __name__ == "__main__":
    unittest.main()
