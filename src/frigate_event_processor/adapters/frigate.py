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

    async def get_snapshot(self, event_id: str, crop: bool = True) -> bytes | None:
        """Best snapshot so far, no bounding box; cropped to the object unless
        ``crop`` is False (the whole frame, e.g. to see the street)."""
        resp = await self._client.get(
            f"/api/events/{event_id}/snapshot.jpg",
            params={"crop": int(crop), "bbox": 0, "timestamp": 0,
                    "height": self.snapshot_height, "quality": 80},
        )
        return self._image(resp)

    async def get_thumbnail(self, event_id: str) -> bytes | None:
        """Small thumbnail Frigate keeps for the object (fallback when the
        snapshot is slow)."""
        return self._image(await self._client.get(f"/api/events/{event_id}/thumbnail.jpg"))

    @staticmethod
    def _image(resp: httpx.Response) -> bytes | None:
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return resp.content or None

    async def aclose(self) -> None:
        await self._client.aclose()
