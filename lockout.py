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
BURNER_WINDOW = 5  # the burner counts as running if it was on this recently
LONDON = ZoneInfo("Europe/London")


class LockoutAlert:
    """Alerts on each change from off to on, at most one every MIN_GAP seconds.

    The alert is high priority if the burner was running, because the lockout has stopped the boiler. Otherwise it
    is low priority, as lockouts are normal when starting, testing and shutting down.

    A lockout inside the gap is sent when the gap ends. If there are several, only the newest is sent, but a low
    priority one never replaces a high priority one. A high priority alert does not wait if the last one was low.
    """

    def __init__(self, url, token=None):
        self.url, self.token = url, token
        self.locked = None  # unknown, so a lockout already on at startup sends nothing
        self.burner_on = None  # monotonic time the burner was last seen on
        self.waiting = None  # (monotonic time of the lockout, message, high)
        self.last_sent = None  # (monotonic time, high)
        self.changed = threading.Condition()

    def update(self, locked, burner, pressure):
        """Call with every reading. Never waits for the network."""
        now = time.monotonic()
        if burner:
            self.burner_on = now
        if locked and self.locked is False:
            high = self.burner_on is not None and now - self.burner_on <= BURNER_WINDOW
            message = f"Lockout at {datetime.now(LONDON):%H:%M:%S}, burner {'was running' if high else 'off'}."
            message += f" Pressure {pressure:.1f} bar."
            with self.changed:
                if high or not (self.waiting and self.waiting[2]):
                    self.waiting = (now, message, high)
                    self.changed.notify()
        self.locked = locked

    def send(self, message, high=False):
        headers = {
            "Title": "Boiler stopped by lockout" if high else "Boiler lockout",
            "Priority": "high" if high else "low",
            "Tags": "rotating_light" if high else "warning",
        }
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
                if self.last_sent and (self.last_sent[1] or not self.waiting[2]):
                    delay = self.last_sent[0] + MIN_GAP - time.monotonic()
                    if delay > 0:
                        self.changed.wait(delay)
                        continue
                alert = self.waiting
                if time.monotonic() - alert[0] > EXPIRES:
                    print(f"Gave up sending an alert: {alert[1]}")
                    self.waiting = None
                    continue
            try:
                self.send(alert[1], alert[2])
            except (OSError, ValueError, http.client.HTTPException) as e:
                print(f"Can't send the lockout alert: {e}")
                time.sleep(RETRY)
                continue
            with self.changed:
                self.last_sent = (time.monotonic(), alert[2])
                if self.waiting is alert:
                    self.waiting = None

    def start(self):
        threading.Thread(target=self.run, daemon=True).start()
