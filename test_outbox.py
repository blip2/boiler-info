"""Run with: python -m unittest test_outbox"""

import json
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import outbox
from outbox import Outbox


class FakeServer(HTTPServer):
    def __init__(self):
        self.reply, self.got = (200, b'{"received": 1}'), []
        super().__init__(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server_port}/"


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        status, reply = self.server.reply
        if status == 200:
            self.server.got.append((self.headers["Authorization"], body["readings"]))
        self.send_response(status)
        self.end_headers()
        self.wfile.write(reply)

    def log_message(self, *args):
        pass


class OutboxTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.server = FakeServer()
        self.box = Outbox(str(Path(self.dir.name) / "q.db"), self.server.url, "tok")

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.box.db.close()
        self.dir.cleanup()

    def fill(self, n, start=None):
        start = start or time.time_ns()
        for i in range(n):
            self.box.add(start + i, {"kw": i})
        self.box.flush()

    def unsent(self):
        return self.box.db.execute("SELECT count(*) FROM reading WHERE sent = 0").fetchone()[0]

    def test_sends_everything_once_newest_first(self):
        self.fill(outbox.BATCH + 20)
        self.assertEqual([self.box.send_batch(self.box.db) for _ in range(3)], [outbox.BATCH, 20, 0])
        auth, first = self.server.got[0]
        self.assertEqual(auth, "Bearer tok")
        self.assertEqual(first[0]["fields"]["kw"], outbox.BATCH + 19)

    def test_keeps_readings_when_not_accepted(self):
        self.fill(3)
        for reply in [(500, b""), (401, b"{}"), (200, b"<html>Wi-Fi login</html>"), (200, b"{}")]:
            self.server.reply = reply
            with self.assertRaises((OSError, ValueError)):
                self.box.send_batch(self.box.db)
            self.assertEqual(self.unsent(), 3)

    def test_survives_restart(self):
        self.fill(3)
        again = Outbox(self.box.path, self.server.url, "tok")
        self.assertEqual(again.send_batch(again.db), 3)
        again.db.close()

    def test_prune_never_deletes_unsent(self):
        old = time.time_ns() - (outbox.KEEP_DAYS + 1) * 86400 * 10**9
        self.fill(2, old)
        self.box.prune(self.box.db)
        self.assertEqual(self.unsent(), 2)
        self.box.send_batch(self.box.db)
        self.box.prune(self.box.db)
        self.assertEqual(self.box.db.execute("SELECT count(*) FROM reading").fetchone()[0], 0)

    def test_commits_every_few_seconds(self):
        self.box.add(1, {})
        self.assertEqual(self.unsent(), 0)
        self.box.last_commit -= outbox.COMMIT_SECONDS
        self.box.add(2, {})
        self.assertEqual(self.unsent(), 2)


if __name__ == "__main__":
    unittest.main()
