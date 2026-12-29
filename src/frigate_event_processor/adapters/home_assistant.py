"""Home Assistant REST adapter: pause/silence state and notify service calls."""

from __future__ import annotations

import json
import logging
import time
from typing import Any

import httpx

from ..core.notification import Notification

logger = logging.getLogger(__name__)

STATE_CACHE_SECONDS = 2.0


class HomeAssistantClient:
    def __init__(self, url: str, token: str, *, timeout: float = 10.0,
                 client: httpx.AsyncClient | None = None) -> None:
        self._client = client or httpx.AsyncClient(
            base_url=url.rstrip("/"),
            headers={"Authorization": f"Bearer {token}"},
            timeout=timeout,
        )

    async def get_state(self, entity_id: str) -> dict[str, Any] | None:
        resp = await self._client.get(f"/api/states/{entity_id}")
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return resp.json()

    async def call_service(self, service: str, data: dict[str, Any]) -> None:
        domain, _, name = service.partition(".")
        if not domain or not name:
            raise ValueError(f"Service must look like domain.service, got {service!r}")
        resp = await self._client.post(f"/api/services/{domain}/{name}", json=data)
        resp.raise_for_status()

    async def aclose(self) -> None:
        await self._client.aclose()


class HomeAssistantState:
    """Reads the global pause switch and the per-group silence sensor.

    Silence stays owned by Home Assistant: the existing "Handle Silence
    Notification Action" automation turns the SILENCE_<key> button into
    sensor.frigate_silenced_cameras (attribute ``until`` = {key: epoch}); we
    read it at decision time. Pause is input_boolean.camerapushnotifications,
    auto-resumed by the HA snooze automation.
    """

    def __init__(self, client: HomeAssistantClient, *, pause_entity: str | None,
                 silence_entity: str | None) -> None:
        self.client = client
        self.pause_entity = pause_entity
        self.silence_entity = silence_entity
        self._cache: dict[str, tuple[float, dict[str, Any] | None]] = {}
        self._last_enabled = True

    async def _state(self, entity_id: str) -> dict[str, Any] | None:
        hit = self._cache.get(entity_id)
        if hit and time.monotonic() - hit[0] < STATE_CACHE_SECONDS:
            return hit[1]
        state = await self.client.get_state(entity_id)
        self._cache[entity_id] = (time.monotonic(), state)
        return state

    async def notifications_enabled(self) -> bool:
        if not self.pause_entity:
            return True
        try:
            state = await self._state(self.pause_entity)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Reading %s failed (%s); using last value %s",
                           self.pause_entity, exc, self._last_enabled)
            return self._last_enabled
        # Same rule as the HA automation: only an explicit "on" notifies.
        self._last_enabled = bool(state) and state.get("state") == "on"
        return self._last_enabled

    async def entity_state(self, entity_id: str) -> str | None:
        """State of any entity (for per-camera skip_when); None on error."""
        try:
            state = await self._state(entity_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Reading %s failed (%s); not skipping", entity_id, exc)
            return None
        return state.get("state") if state else None

    async def silenced_until(self, key: str) -> float:
        if not self.silence_entity:
            return 0.0
        try:
            state = await self._state(self.silence_entity)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Reading %s failed (%s); treating %s as not silenced",
                           self.silence_entity, exc, key)
            return 0.0
        until = ((state or {}).get("attributes") or {}).get("until") or {}
        if isinstance(until, str):  # attribute serialised as JSON text
            try:
                until = json.loads(until)
            except ValueError:
                until = {}
        try:
            return float(until.get(key, 0) or 0)
        except (TypeError, ValueError, AttributeError):
            return 0.0


class HomeAssistantNotifier:
    """Delivers through ``ticker.notify`` (or any HA service)."""

    delivers = True
    wants_ai = True

    def __init__(self, client: HomeAssistantClient, service: str = "ticker.notify") -> None:
        self.client = client
        self.service = service

    async def send(self, notification: Notification) -> None:
        payload = notification.service_payload()
        if not self.service.startswith("ticker."):
            for key in ("category", "critical", "actions"):
                payload.pop(key, None)  # plain notify.* services reject these
        await self.client.call_service(self.service, payload)
        logger.info("Sent %s via %s: %s | %s", notification.kind, self.service,
                    notification.title, notification.message)


class ShadowNotifier:
    """Shadow mode: never reaches Ryan's real targets.

    Logs every notification; if ``test_service`` is set (e.g.
    ``notify.mobile_app_test_phone``) it is also delivered there so the
    images and AI text can be compared with the live HA automation.
    """

    def __init__(self, test: HomeAssistantNotifier | None = None, *, call_llm: bool = False) -> None:
        self.test = test
        self.call_llm = call_llm

    @property
    def delivers(self) -> bool:
        return self.test is not None

    @property
    def wants_ai(self) -> bool:
        return self.test is not None or self.call_llm

    async def send(self, notification: Notification) -> None:
        logger.info("SHADOW %s tag=%s passive=%s title=%r message=%r image=%s",
                    notification.kind, notification.tag, notification.passive,
                    notification.title, notification.message, notification.data.get("image"))
        if self.test is not None:
            await self.test.send(notification)
