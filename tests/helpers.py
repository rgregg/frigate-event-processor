"""Payload builders matching Frigate 0.18.3 MQTT output, plus fake ports.

review(): shape of ReviewSegment.get_data() in frigate/review/maintainer.py.
event():  shape of TrackedObject.to_dict() published on frigate/events.
"""

from __future__ import annotations

import asyncio
from typing import Any

from frigate_event_processor.core.clock import VirtualClock
from frigate_event_processor.core.config import EngineConfig
from frigate_event_processor.core.engine import NotificationEngine

T0 = 1_765_000_000.0


def review_data(rid: str, camera: str, *, start: float, detections: list[str],
                objects: list[str], severity: str = "alert", end: float | None = None,
                sub_labels: list[str] | None = None, zones: list[str] | None = None) -> dict[str, Any]:
    return {
        "id": rid,
        "camera": camera,
        "start_time": start,
        "end_time": end,
        "severity": severity,
        "thumb_path": f"/media/frigate/clips/review/thumb-{camera}-{rid}.webp",
        "data": {
            "detections": detections,
            "objects": objects,
            "verified_objects": [o for o in objects if "-verified" in o],
            "sub_labels": sub_labels or [],
            "zones": zones or [],
            "audio": [],
            "thumb_time": start + 0.4,
            "metadata": None,
        },
    }


def review_msg(kind: str, after: dict[str, Any], before: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"type": kind, "before": before or after, "after": after}


def event(oid: str, camera: str, label: str, *, start: float, box: list[float],
          stationary: bool = False, end: float | None = None, sub_label: Any = None,
          position_changes: int = 1, has_snapshot: bool = True, top_score: float = 0.85,
          kind: str = "update") -> dict[str, Any]:
    after = {
        "id": oid, "camera": camera, "frame_time": start, "snapshot": None,
        "snapshot_clean": True, "label": label, "sub_label": sub_label,
        "top_score": top_score, "false_positive": False, "start_time": start,
        "end_time": end, "score": top_score, "computed_score": top_score, "box": box,
        "area": 1000, "ratio": 1.0, "region": box, "active": not stationary,
        "stationary": stationary, "motionless_count": 50 if stationary else 0,
        "position_changes": position_changes, "current_zones": [], "entered_zones": [],
        "has_clip": True, "has_snapshot": has_snapshot, "attributes": {},
        "current_attributes": [], "pending_loitering": False, "max_severity": "alert",
        "current_estimated_speed": 0, "average_estimated_speed": 0, "velocity_angle": 0,
        "path_data": [], "recognized_license_plate": None,
    }
    return {"type": kind, "before": after, "after": after}


class FakeHome:
    def __init__(self) -> None:
        self.enabled = True
        self.silenced: dict[str, float] = {}
        self.states: dict[str, str] = {}

    async def notifications_enabled(self) -> bool:
        return self.enabled

    async def silenced_until(self, key: str) -> float:
        return self.silenced.get(key, 0.0)

    async def entity_state(self, entity_id: str) -> str | None:
        return self.states.get(entity_id)


class FakeNotifier:
    def __init__(self, delivers: bool = True, wants_ai: bool | None = None) -> None:
        self.delivers = delivers
        self.wants_ai = delivers if wants_ai is None else wants_ai
        self.sent: list[Any] = []

    async def send(self, notification: Any) -> None:
        self.sent.append(notification)

    @property
    def alerts(self) -> list[Any]:
        """Alert and update pushes (no throttle notices or clears)."""
        return [n for n in self.sent if n.kind in ("alert", "update")]

    @property
    def buzzes(self) -> list[Any]:
        """Alerting pushes only (what makes the phone buzz)."""
        return [n for n in self.sent if n.kind == "alert"]

    @property
    def clears(self) -> list[str]:
        return [n.data["tag"] for n in self.sent if n.kind == "clear"]

    @property
    def last(self) -> Any:
        """Latest alert/update: what the phone shows now."""
        return self.alerts[-1]


class FakeFrigate:
    def __init__(self) -> None:
        self.events: dict[str, dict[str, Any]] = {}
        self.snapshots: list[str] = []
        self.thumbnails: list[str] = []
        self.crops: list[bool] = []
        # Simulated Frigate API time on the virtual clock (slow Frigate).
        self.snapshot_delay = 0.0
        self.thumbnail_delay = 0.0
        self.snapshot_error: Exception | None = None
        self.clock: VirtualClock | None = None

    async def get_event(self, event_id: str) -> dict[str, Any] | None:
        return self.events.get(event_id)

    async def get_snapshot(self, event_id: str, crop: bool = True) -> bytes | None:
        self.snapshots.append(event_id)
        self.crops.append(crop)
        if self.snapshot_delay and self.clock is not None:
            await self.clock.sleep(self.snapshot_delay)
        if self.snapshot_error is not None:
            raise self.snapshot_error
        return b"\xff\xd8jpeg-" + event_id.encode()

    async def get_thumbnail(self, event_id: str) -> bytes | None:
        self.thumbnails.append(event_id)
        if self.thumbnail_delay and self.clock is not None:
            await self.clock.sleep(self.thumbnail_delay)
        return b"\xff\xd8thumb-" + event_id.encode()


class FakeDescriber:
    def __init__(self, text: str = "A person walks up to the door.") -> None:
        self.text = text
        self.calls: list[tuple[str, list[bytes]]] = []
        self.schemas: list[dict[str, Any] | None] = []
        self.responses: list[str] = []  # consumed first, then ``text``
        self.delay = 0.0  # simulated model time on the virtual clock
        self.clock: VirtualClock | None = None

    async def describe(self, prompt: str, images: list[bytes],
                       schema: dict[str, Any] | None = None) -> str | None:
        self.calls.append((prompt, images))
        self.schemas.append(schema)
        if self.delay and self.clock is not None:
            await self.clock.sleep(self.delay)
        if self.responses:
            return self.responses.pop(0)
        return self.text


class Sink:
    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []

    def record(self, decision: dict[str, Any]) -> None:
        self.items.append(decision)

    def actions(self) -> list[tuple[str, str]]:
        return [(d["action"], d["reason"]) for d in self.items]


class Harness:
    def __init__(self, config: EngineConfig | None = None, *, delivers: bool = True,
                 wants_ai: bool | None = None, hold: float | None = 0) -> None:
        self.clock = VirtualClock(T0)
        self.home = FakeHome()
        self.notifier = FakeNotifier(delivers, wants_ai)
        self.frigate = FakeFrigate()
        self.frigate.clock = self.clock
        self.llm = FakeDescriber()
        self.llm.clock = self.clock
        self.sink = Sink()
        # Most tests pin the push-first flow (alert_budget_seconds: 0); the
        # hold for the AI is covered in test_alert_hold.py.
        # hold=None keeps the config's alert_budget_seconds.
        self.config = config or EngineConfig(frigate_public_url="https://frigate.dibbleapps.com",
                                             ha_public_url="https://ha.dibbleapps.com")
        if hold is not None:
            self.config.alert_budget_seconds = hold
        self.engine = NotificationEngine(self.config, clock=self.clock, home=self.home,
                                         notifier=self.notifier, frigate=self.frigate,
                                         describer=self.llm, decisions=self.sink)

    @property
    def now(self) -> float:
        return self.clock.now()

    async def review(self, kind: str, after: dict[str, Any], before: dict[str, Any] | None = None) -> None:
        await self.engine.handle_review_payload(review_msg(kind, after, before))
        await self.clock.advance(0)

    async def obj(self, payload: dict[str, Any]) -> None:
        await self.engine.handle_event_payload(payload)
        await self.clock.advance(0)

    async def wait(self, seconds: float) -> None:
        await self.clock.advance(seconds)

    async def finish(self) -> None:
        await self.clock.advance(120)
        await self.engine.drain()


def run(coro: Any) -> Any:
    return asyncio.run(coro)
