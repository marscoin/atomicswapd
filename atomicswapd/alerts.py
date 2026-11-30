"""Alerts: what the operator must hear about at once.

The maker has no outside channel of its own. Each alert is logged at
CRITICAL (so `fly logs` and any log watcher see it), appears in the
dashboard's activity feed as an event of kind "alert", and the latest stay
in /api/snapshot under maker.alerts.
"""

import collections
import logging
import threading
import time
from typing import List

log = logging.getLogger(__name__)


class Alerts:

    def __init__(self, keep: int = 50):
        self._lock = threading.Lock()
        self._recent = collections.deque(maxlen=keep)
        self._new: List[dict] = []

    def __call__(self, kind: str, text: str, **data):
        """Raise an alert. Safe to call from any thread."""
        item = {'t': time.time(), 'kind': kind, 'text': text, **data}
        log.critical('ALERT %s: %s', kind, text)
        with self._lock:
            self._recent.append(item)
            self._new.append(item)

    def take_new(self) -> List[dict]:
        """Alerts raised since the last call, oldest first."""
        with self._lock:
            new, self._new = self._new, []
        return new

    def recent(self) -> List[dict]:
        with self._lock:
            return list(self._recent)


def log_only(kind: str, text: str, **data):
    log.critical('ALERT %s: %s', kind, text)
