"""Counting things in memory. Fedibooru runs as one process; counts start over when it restarts."""

from __future__ import annotations

import math
import threading
import time
from collections import deque

from .config import settings



class Limiter:
    """Allows `limit` events per key within `window` seconds."""

    def __init__(self, limit: int, window: float):
        self.limit, self.window = limit, window
        self._events: dict[tuple, deque[float]] = {}
        self._lock = threading.Lock()

    def wait(self, key: tuple) -> int:
        """Seconds until another event is allowed; 0 if one is allowed now. A limit of 0 means no limit."""
        if self.limit <= 0:
            return 0
        now = time.monotonic()
        with self._lock:
            q = self._events.get(key)
            while q and q[0] <= now - self.window:
                q.popleft()
            if not q:
                self._events.pop(key, None)
                return 0
            return 0 if len(q) < self.limit else max(1, math.ceil(q[0] + self.window - now))

    def count(self, key: tuple) -> None:
        now = time.monotonic()
        with self._lock:
            if len(self._events) > 50_000:    # don't grow without bound under a flood of keys
                self._events = {k: q for k, q in self._events.items() if q[-1] > now - self.window}
            self._events.setdefault(key, deque()).append(now)

    def allow(self, key: tuple) -> bool:
        """Count an event if it's allowed."""
        if self.wait(key):
            return False
        self.count(key)
        return True

    def clear(self, key: tuple | None = None) -> None:
        with self._lock:
            self._events.clear() if key is None else self._events.pop(key, None)


wrong_passwords_account = Limiter(5, 15 * 60)     # (username, address)
wrong_passwords_address = Limiter(20, 15 * 60)    # (address,)
signups = Limiter(settings.limit_signups, 3600)               # (address,)
fetches_guest = Limiter(30, 3600)                 # opening pages this server hasn't fetched yet
fetches_member = Limiter(300, 3600)
# These can be changed on the admin page: see sitesettings.apply_limits
uploads = Limiter(settings.limit_uploads, 10 * 60)            # (person,)
comments = Limiter(settings.limit_comments, 10 * 60)          # (person,)
tag_changes = Limiter(settings.limit_tag_changes, 10 * 60)    # (person,)
wiki_edits = Limiter(settings.limit_wiki_edits, 3600)         # (person,)
reports = Limiter(settings.limit_reports, 3600)               # (address,)
votes = Limiter(settings.limit_votes, 3600)                   # (person,)
flags = Limiter(settings.limit_flags, 3600)                   # (person,)
new_uploads = Limiter(settings.new_limit_uploads, 10 * 60)    # (person,), for new accounts, besides the above
new_comments = Limiter(settings.new_limit_comments, 10 * 60)  # (person,)
messages = Limiter(settings.limit_messages, 3600)             # (person,)
new_messages = Limiter(settings.new_limit_messages, 3600)     # (person,)


def minutes(seconds: int) -> str:
    n = max(1, math.ceil(seconds / 60))
    return "1 minute" if n == 1 else f"{n} minutes"
