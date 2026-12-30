"""Queue readings on disk and send them to the server.

Readings are kept in SQLite until the server confirms them, so nothing is lost if the
internet or the power goes off. Sent readings are kept for KEEP_DAYS as a local copy.
"""

import ctypes
import http.client
import json
import sqlite3
import threading
import time
import urllib.error
import urllib.request

BATCH = 500
KEEP_DAYS = 90
COMMIT_SECONDS = 5
MAX_BACKOFF = 300


def clock_synchronised():
    """Whether the kernel says the clock is synchronised, or None if it can't tell."""
    try:
        state = ctypes.CDLL(None, use_errno=True).adjtimex(ctypes.create_string_buffer(512))
    except (AttributeError, OSError):
        return None
    if state == -1:
        return None
    return state != 5  # TIME_ERROR


class Outbox:
    def __init__(self, path, url, token):
        self.path, self.url, self.token = path, url, token
        self.db = self._connect()
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS reading ("
            "id INTEGER PRIMARY KEY, ts INTEGER NOT NULL, clock_ok INTEGER, "
            "fields TEXT NOT NULL, sent INTEGER NOT NULL DEFAULT 0)"
        )
        self.db.execute("CREATE INDEX IF NOT EXISTS unsent ON reading (id) WHERE sent = 0")
        self.db.commit()
        self.pending = []
        self.last_commit = time.monotonic()

    def _connect(self):
        db = sqlite3.connect(self.path, timeout=30)
        db.execute("PRAGMA synchronous=FULL")  # survive the power being switched off
        return db

    def add(self, ts, fields):
        """Queue a reading. Written to disk every few seconds, to spare the SD card."""
        ok = clock_synchronised()
        self.pending.append((ts, None if ok is None else int(ok), json.dumps(fields)))
        if time.monotonic() - self.last_commit >= COMMIT_SECONDS:
            self.flush()

    def flush(self):
        with self.db:
            self.db.executemany(
                "INSERT INTO reading (ts, clock_ok, fields) VALUES (?, ?, ?)", self.pending
            )
        self.pending = []
        self.last_commit = time.monotonic()

    def send_batch(self, db):
        """Send the newest unsent readings. Returns how many were sent."""
        rows = db.execute(
            "SELECT id, ts, clock_ok, fields FROM reading WHERE sent = 0 ORDER BY id DESC LIMIT ?",
            (BATCH,),
        ).fetchall()
        if not rows:
            return 0
        body = {
            "readings": [
                {"ts": ts, "clock_ok": None if ok is None else bool(ok), "fields": json.loads(f)}
                for _, ts, ok, f in rows
            ]
        }
        request = urllib.request.Request(
            self.url,
            data=json.dumps(body).encode(),
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            # Check the reply is the server's own, not a Wi-Fi login page answering 200.
            if "received" not in json.load(response):
                raise ValueError("unexpected reply")
        with db:
            db.executemany("UPDATE reading SET sent = 1 WHERE id = ?", [(r[0],) for r in rows])
        return len(rows)

    def prune(self, db):
        with db:
            db.execute(
                "DELETE FROM reading WHERE sent = 1 AND ts < ?",
                (time.time_ns() - KEEP_DAYS * 86400 * 10**9,),
            )

    def run_sender(self, interval=10):
        db = self._connect()
        failures, last_prune = 0, None
        while True:
            try:
                sent = self.send_batch(db)
                if failures:
                    print("Server reachable again")
                failures = 0
                if last_prune is None or time.monotonic() - last_prune > 3600:
                    self.prune(db)
                    last_prune = time.monotonic()
                if sent == BATCH:
                    continue  # catching up
                time.sleep(interval)
            except (OSError, ValueError, TypeError, sqlite3.Error, http.client.HTTPException) as e:
                failures += 1
                if failures == 1:
                    print(f"Can't send readings, will keep trying: {e}")
                time.sleep(min(interval * 2 ** min(failures, 10), MAX_BACKOFF))

    def start(self):
        threading.Thread(target=self.run_sender, daemon=True).start()
