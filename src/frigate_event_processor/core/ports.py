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

    async def entity_state(self, entity_id: str) -> str | None:
        """Current state of a Home Assistant entity (None if unknown or
        unreadable). Used by per-camera ``skip_when`` rules."""


class Notifier(Protocol):
    @property
    def delivers(self) -> bool:
        """True if send() reaches a phone (False in log-only shadow mode)."""

    @property
    def wants_ai(self) -> bool:
        """Call the LLM for alerts (description + verification). True when
        delivering; in log-only shadow mode only if shadow.call_llm is set,
        so the decision log can show what the AI would have done."""

    async def send(self, notification: Notification) -> None: ...


class Frigate(Protocol):
    async def get_event(self, event_id: str) -> dict[str, Any] | None: ...
    async def get_snapshot(self, event_id: str, crop: bool = True) -> bytes | None: ...
    async def get_thumbnail(self, event_id: str) -> bytes | None: ...


class Describer(Protocol):
    async def describe(self, prompt: str, images: list[bytes],
                       schema: dict[str, Any] | None = None) -> str | None:
        """Return the model text. ``schema`` (OpenAI ``json_schema`` block)
        asks for structured JSON output."""


class DecisionSink(Protocol):
    def record(self, decision: dict[str, Any]) -> None: ...
