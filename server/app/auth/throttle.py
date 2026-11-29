"""Global login throttling (not per IP: behind Caddy and the VPN everyone shares one address).

After MAX_FAILURES failures within WINDOW seconds, logins are locked for
1 min, then 2, 4… up to MAX_LOCK. Open sessions are not affected.
In memory: it resets on restart, which is fine for a single process.
"""

import threading
from collections import deque

MAX_FAILURES = 5
WINDOW = 15 * 60
FIRST_LOCK = 60
MAX_LOCK = 15 * 60


class LoginThrottle:
    def __init__(self):
        self._lock = threading.Lock()
        self._failures: deque[int] = deque()
        self._locked_until = 0
        self._lockouts = 0
        self._last_failure: int | None = None

    def retry_after(self, now: int) -> int:
        """Seconds to wait before a login may be attempted (0 = allowed)."""
        with self._lock:
            return max(0, self._locked_until - now)

    def failure(self, now: int) -> None:
        with self._lock:
            if self._last_failure is not None and now - max(self._last_failure, self._locked_until) > WINDOW:
                self._lockouts = 0  # quiet for a whole window: start over
            self._last_failure = now
            self._failures.append(now)
            while self._failures and now - self._failures[0] > WINDOW:
                self._failures.popleft()
            if len(self._failures) >= MAX_FAILURES:
                self._locked_until = now + min(MAX_LOCK, FIRST_LOCK * 2**self._lockouts)
                self._lockouts += 1
                self._failures.clear()

    def success(self) -> None:
        with self._lock:
            self._failures.clear()
            self._locked_until = 0
            self._lockouts = 0
            self._last_failure = None
