"""Interfaces the engine needs from the outside world.

The Docker service implements these with MQTT/httpx (see ``adapters``); a
future Home Assistant integration would implement them with HA's own state
machine, service calls and aiohttp session.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Protocol

from .notification import Notification


class Clock(Protocol):
    def now(self) -> float: ...
    async def sleep(self, seconds: float) -> None: ...


class RealClock:
    def now(self) -> float:
        return time.time()

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(max(0.0, seconds))


class HomeState(Protocol):
    async def notifications_enabled(self) -> bool:
        """False while the global pause (snooze) switch is off."""

    async def silenced_until(self, key: str) -> float:
        """Epoch seconds until which ``key`` is silenced (0 if not)."""


class Notifier(Protocol):
    @property
    def delivers(self) -> bool:
        """True if send() reaches a phone (False in log-only shadow mode).
        The engine skips the LLM when nothing would be delivered."""

    async def send(self, notification: Notification) -> None: ...


class Frigate(Protocol):
    async def get_event(self, event_id: str) -> dict[str, Any] | None: ...
    async def get_snapshot(self, event_id: str) -> bytes | None: ...


class Describer(Protocol):
    async def describe(self, prompt: str, images: list[bytes]) -> str | None: ...


class DecisionSink(Protocol):
    def record(self, decision: dict[str, Any]) -> None: ...
