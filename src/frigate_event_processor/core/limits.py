"""Safety nets: per-label debounce and the per-group hourly throttle."""

from __future__ import annotations

from collections import deque
from typing import Any

from .config import ThrottleConfig

WINDOW_SECONDS = 3600.0


class Debounce:
    def __init__(self) -> None:
        self.last: dict[str, float] = {}

    @staticmethod
    def _key(key: str, label: str) -> str:
        return f"{key}|{label}"

    def blocked(self, key: str, label: str, seconds: float, now: float) -> bool:
        if seconds <= 0:
            return False
        last = self.last.get(self._key(key, label))
        # A stored time in the future (clock skew) does not block.
        return last is not None and last <= now and now - last < seconds

    def record(self, key: str, label: str, now: float) -> None:
        self.last[self._key(key, label)] = now


class Throttle:
    """Rolling one-hour cap per camera group (or ungrouped camera)."""

    def __init__(self, config: ThrottleConfig) -> None:
        self.config = config
        self.sent: dict[str, deque[float]] = {}
        self.notice_sent: dict[str, bool] = {}

    def _window(self, key: str, now: float) -> deque[float]:
        window = self.sent.setdefault(key, deque())
        while window and now - window[0] >= WINDOW_SECONDS:
            window.popleft()
        if len(window) < self.config.max_per_hour:
            # Window has room again, so a future overflow gets a fresh notice.
            self.notice_sent[key] = False
        return window

    def over_limit(self, key: str, now: float) -> bool:
        if not self.config.enabled:
            return False
        return len(self._window(key, now)) >= self.config.max_per_hour

    def take_notice(self, key: str) -> bool:
        """True exactly once per overflow period: send the "throttled" notice."""
        if not self.config.notice or self.notice_sent.get(key):
            return False
        self.notice_sent[key] = True
        return True

    def record(self, key: str, now: float) -> None:
        self._window(key, now).append(now)

    def unrecord(self, key: str, at: float) -> None:
        """Take back a push recorded at ``at`` (it was retracted)."""
        window = self.sent.get(key)
        if window is not None and at in window:
            window.remove(at)

    def to_dict(self) -> dict[str, Any]:
        return {"sent": {k: list(v) for k, v in self.sent.items()},
                "notice_sent": dict(self.notice_sent)}

    def load(self, data: dict[str, Any]) -> None:
        self.sent = {k: deque(v) for k, v in data.get("sent", {}).items()}
        self.notice_sent = dict(data.get("notice_sent", {}))
