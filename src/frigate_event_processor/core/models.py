"""Plain data models for Frigate review segments and tracked objects.

Everything in ``core`` is pure Python (stdlib only) so it can be lifted into a
Home Assistant integration later without dragging MQTT/HTTP code along.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

SEVERITY_RANK = {"detection": 1, "alert": 2}

Box = tuple[float, float, float, float]


def normalize_label(label: str) -> str:
    """Frigate marks recognised objects as ``<label>-verified`` (e.g. a face
    match turns ``person`` into ``person-verified``). Rules key on the base
    label, so strip the suffix."""
    label = (label or "").strip().lower()
    if label.endswith("-verified"):
        label = label[: -len("-verified")]
    return label


def severity_rank(severity: str | None) -> int:
    return SEVERITY_RANK.get((severity or "").lower(), 0)


def _as_box(value: Any) -> Box | None:
    if isinstance(value, (list, tuple)) and len(value) == 4:
        try:
            return (float(value[0]), float(value[1]), float(value[2]), float(value[3]))
        except (TypeError, ValueError):
            return None
    return None


@dataclass
class Review:
    """One Frigate review segment (the ``after`` block of frigate/reviews)."""

    id: str
    camera: str
    severity: str
    start_time: float
    end_time: float | None
    detections: list[str] = field(default_factory=list)
    objects: list[str] = field(default_factory=list)  # normalised, de-duplicated
    sub_labels: list[str] = field(default_factory=list)
    zones: list[str] = field(default_factory=list)
    # Labels Frigate confirmed (recognised face, known plate): "<label>-verified".
    verified: list[str] = field(default_factory=list)

    @property
    def ended(self) -> bool:
        return self.end_time is not None

    @classmethod
    def from_payload(cls, data: dict[str, Any] | None) -> "Review | None":
        if not data or not data.get("id"):
            return None
        inner = data.get("data") or {}
        objects: list[str] = []
        verified: list[str] = []
        for raw in inner.get("objects") or []:
            label = normalize_label(str(raw))
            if label and label not in objects:
                objects.append(label)
            if str(raw).lower().endswith("-verified") and label not in verified:
                verified.append(label)
        sub_labels: list[str] = []
        for raw in inner.get("sub_labels") or []:
            # Older payloads used [name, score] pairs.
            name = raw[0] if isinstance(raw, (list, tuple)) and raw else raw
            if name and str(name) not in sub_labels:
                sub_labels.append(str(name))
        return cls(
            id=str(data["id"]),
            camera=str(data.get("camera") or ""),
            severity=str(data.get("severity") or "").lower(),
            start_time=float(data.get("start_time") or 0.0),
            end_time=float(data["end_time"]) if data.get("end_time") is not None else None,
            detections=[str(d) for d in inner.get("detections") or []],
            objects=objects,
            sub_labels=sub_labels,
            zones=[str(z) for z in inner.get("zones") or []],
            verified=verified,
        )


@dataclass
class ReviewMessage:
    type: str  # new | update | end
    before: Review | None
    after: Review

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> "ReviewMessage | None":
        after = Review.from_payload(payload.get("after"))
        if after is None:
            return None
        return cls(
            type=str(payload.get("type") or "").lower(),
            before=Review.from_payload(payload.get("before")),
            after=after,
        )


@dataclass
class TrackedObject:
    """Live state of one Frigate tracked object (frigate/events ``after``, or
    the /api/events/<id> record as a fallback)."""

    id: str
    camera: str
    label: str
    sub_label: str | None = None
    start_time: float = 0.0
    end_time: float | None = None
    top_score: float = 0.0
    box: Box | None = None
    first_box: Box | None = None
    stationary: bool = False
    position_changes: int = 0
    current_zones: list[str] = field(default_factory=list)
    entered_zones: list[str] = field(default_factory=list)
    has_snapshot: bool = False
    false_positive: bool = False
    last_update: float = 0.0
    from_mqtt: bool = True

    def matches(self, label: str) -> bool:
        """A review can list ``amazon`` for a car whose attribute sub-label is
        amazon, so match on either the object label or its sub-label."""
        label = normalize_label(label)
        return label in {self.label, normalize_label(self.sub_label or "")}

    @staticmethod
    def _sub_label(value: Any) -> str | None:
        if isinstance(value, (list, tuple)):
            value = value[0] if value else None
        return str(value) if value else None

    @classmethod
    def from_event_payload(cls, data: dict[str, Any], now: float) -> "TrackedObject | None":
        """Build from a frigate/events ``after`` block."""
        if not data or not data.get("id"):
            return None
        box = _as_box(data.get("box"))
        return cls(
            id=str(data["id"]),
            camera=str(data.get("camera") or ""),
            label=normalize_label(str(data.get("label") or "")),
            sub_label=cls._sub_label(data.get("sub_label")),
            start_time=float(data.get("start_time") or 0.0),
            end_time=float(data["end_time"]) if data.get("end_time") is not None else None,
            top_score=float(data.get("top_score") or data.get("score") or 0.0),
            box=box,
            first_box=box,
            stationary=bool(data.get("stationary", not data.get("active", True))),
            position_changes=int(data.get("position_changes") or 0),
            current_zones=list(data.get("current_zones") or []),
            entered_zones=list(data.get("entered_zones") or []),
            has_snapshot=bool(data.get("has_snapshot")),
            false_positive=bool(data.get("false_positive")),
            last_update=now,
            from_mqtt=True,
        )

    @classmethod
    def from_api(cls, data: dict[str, Any], now: float) -> "TrackedObject | None":
        """Build from a Frigate /api/events/<id> record (no live stationary
        state; boxes are relative there, so we leave them unset)."""
        if not data or not data.get("id"):
            return None
        inner = data.get("data") or {}
        return cls(
            id=str(data["id"]),
            camera=str(data.get("camera") or ""),
            label=normalize_label(str(data.get("label") or "")),
            sub_label=cls._sub_label(data.get("sub_label")),
            start_time=float(data.get("start_time") or 0.0),
            end_time=float(data["end_time"]) if data.get("end_time") is not None else None,
            top_score=float(inner.get("top_score") or data.get("top_score") or 0.0),
            box=None,
            first_box=None,
            stationary=False,
            position_changes=1,
            current_zones=list(data.get("zones") or []),
            entered_zones=list(data.get("zones") or []),
            has_snapshot=bool(data.get("has_snapshot")),
            false_positive=bool(data.get("false_positive")),
            last_update=now,
            from_mqtt=False,
        )

    def merge_update(self, newer: "TrackedObject") -> None:
        """Apply a later frigate/events message, keeping the first box seen."""
        first_box = self.first_box or newer.first_box
        for name in (
            "camera", "label", "sub_label", "start_time", "end_time", "top_score",
            "box", "stationary", "position_changes", "current_zones",
            "entered_zones", "has_snapshot", "false_positive", "last_update",
        ):
            setattr(self, name, getattr(newer, name))
        self.first_box = first_box
        self.from_mqtt = self.from_mqtt or newer.from_mqtt
