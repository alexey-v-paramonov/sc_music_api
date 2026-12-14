"""Wall-clock budget for one lookup.

The budget bounds when a new outbound operation may START, not the total
duration of the handler: a socket call already in flight cannot be interrupted
from here, so every outbound call also gets an explicit timeout. Between-stage
checks plus socket timeouts give a best-effort bound; a hard cutoff would need
cancellable I/O under an outer deadline.
"""
import time


class Deadline:
    def __init__(self, seconds):
        self.seconds = max(0.0, float(seconds))
        self.started = time.monotonic()
        self.expires = self.started + self.seconds

    def elapsed(self):
        return time.monotonic() - self.started

    def elapsed_ms(self):
        return int(self.elapsed() * 1000)

    def remaining(self):
        return max(0.0, self.expires - time.monotonic())

    def expired(self):
        return self.remaining() <= 0.0

    def cap(self, timeout, reserve=0.0):
        """The longest timeout a new operation may use, or 0 when out of budget.

        `reserve` keeps a little time for parsing the answer and writing the
        response, so the last operation does not consume the whole budget.
        """
        left = self.remaining() - max(0.0, reserve)
        if left <= 0.0:
            return 0.0
        return min(float(timeout), left)
