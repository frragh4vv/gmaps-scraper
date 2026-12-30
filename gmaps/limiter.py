"""Global request pacer shared by every search worker.

Every Google request goes through one schedule so adding workers overlaps
network latency without raising the request rate. The rate starts slow and
ramps up, and a 429/503 pauses everyone.
"""
import random
import threading
import time


class Pacer:
    def __init__(self, base_ms=250, jitter_ms=150, warmup_factor=3.0,
                 warmup_s=480, idle_reset_s=600):
        self.base_ms = base_ms
        self.jitter_ms = jitter_ms
        self.warmup_factor = warmup_factor
        self.warmup_s = warmup_s
        self.idle_reset_s = idle_reset_s
        self._lock = threading.Lock()
        self._next_at = 0.0
        self._session_start = None
        self._last_call = 0.0
        self._blocks = 0

    def _gap(self, now):
        # Restart the warm-up after a long idle period.
        if self._session_start is None or now - self._last_call > self.idle_reset_s:
            self._session_start = now
        self._last_call = now
        progress = min(1.0, (now - self._session_start) / self.warmup_s) if self.warmup_s else 1.0
        factor = self.warmup_factor - (self.warmup_factor - 1.0) * progress
        return (self.base_ms + self.jitter_ms * random.random()) * factor / 1000.0

    def wait(self, stop=None):
        """Reserve the next slot and sleep until it arrives.

        Returns False if `stop` (a threading.Event) was set while waiting.
        """
        with self._lock:
            now = time.monotonic()
            slot = max(now, self._next_at)
            self._next_at = slot + self._gap(slot)
        delay = slot - time.monotonic()
        if delay > 0:
            if stop is not None:
                return not stop.wait(delay)
            time.sleep(delay)
        return not (stop is not None and stop.is_set())

    def ok(self):
        with self._lock:
            self._blocks = 0

    def blocked(self):
        """Pause everyone after a 429/503. First block 10 s, then 61 s doubling, max 600 s.

        Also restarts the warm-up. Returns the pause length in seconds.
        """
        with self._lock:
            self._blocks += 1
            pause = 10.0 if self._blocks == 1 else min(61.0 * 2 ** (self._blocks - 2), 600.0)
            resume = time.monotonic() + pause
            self._next_at = max(self._next_at, resume)
            self._session_start = resume
            return pause
