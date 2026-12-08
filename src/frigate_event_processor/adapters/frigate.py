"""Frigate HTTP API adapter (tracked-object lookup and snapshots)."""

from __future__ import annotations

from typing import Any

import httpx


class FrigateClient:
    def __init__(self, url: str, *, timeout: float = 10.0, snapshot_height: int = 720,
                 headers: dict[str, str] | None = None,
                 client: httpx.AsyncClient | None = None) -> None:
        self.snapshot_height = snapshot_height
        self._client = client or httpx.AsyncClient(
            base_url=url.rstrip("/"), timeout=timeout, headers=headers or {})

    async def get_event(self, event_id: str) -> dict[str, Any] | None:
        resp = await self._client.get(f"/api/events/{event_id}")
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return resp.json()

    async def get_snapshot(self, event_id: str) -> bytes | None:
        """Best snapshot so far (cropped to the object, no bounding box)."""
        resp = await self._client.get(
            f"/api/events/{event_id}/snapshot.jpg",
            params={"crop": 1, "bbox": 0, "timestamp": 0,
                    "height": self.snapshot_height, "quality": 80},
        )
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return resp.content

    async def aclose(self) -> None:
        await self._client.aclose()
