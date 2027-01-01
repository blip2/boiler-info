"""Send an ntfy alert when the boiler goes into lockout."""

import http.client
import threading
import time
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo

MIN_GAP = 180  # seconds between alerts
EXPIRES = 300  # give up on an alert this long after the lockout
RETRY = 15
LONDON = ZoneInfo("Europe/London")


class LockoutAlert:
    """Alerts on each change from off to on, at most one every MIN_GAP seconds.

    A lockout inside that gap is sent when the gap ends. If there are several, only the newest is sent.
    """

    def __init__(self, url, token=None):
        self.url, self.token = url, token
        self.locked = None  # unknown, so a lockout already on at startup sends nothing
        self.waiting = None  # (monotonic time of the lockout, message)
        self.last_sent = None
        self.changed = threading.Condition()

    def update(self, locked, pressure):
        """Call with every reading. Never waits for the network."""
        if locked and self.locked is False:
            message = f"Lockout at {datetime.now(LONDON):%H:%M:%S}. Pressure {pressure:.1f} bar."
            with self.changed:
                self.waiting = (time.monotonic(), message)
                self.changed.notify()
        self.locked = locked

    def send(self, message):
        headers = {"Title": "Boiler lockout", "Priority": "high", "Tags": "warning"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        request = urllib.request.Request(self.url, data=message.encode(), headers=headers)
        with urllib.request.urlopen(request, timeout=10):
            pass

    def run(self):
        while True:
            with self.changed:
                while not self.waiting:
                    self.changed.wait()
                if self.last_sent is not None:
                    delay = self.last_sent + MIN_GAP - time.monotonic()
                    if delay > 0:
                        self.changed.wait(delay)
                        continue
                alert = self.waiting
                if time.monotonic() - alert[0] > EXPIRES:
                    print(f"Gave up sending an alert: {alert[1]}")
                    self.waiting = None
                    continue
            try:
                self.send(alert[1])
            except (OSError, ValueError, http.client.HTTPException) as e:
                print(f"Can't send the lockout alert: {e}")
                time.sleep(RETRY)
                continue
            with self.changed:
                self.last_sent = time.monotonic()
                if self.waiting is alert:
                    self.waiting = None

    def start(self):
        threading.Thread(target=self.run, daemon=True).start()
