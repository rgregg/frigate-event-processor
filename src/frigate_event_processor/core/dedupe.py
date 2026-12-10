"""Duplicate detection by event identity rather than blanket timers.

Two memories, both per camera:

* notified objects: tracked-object ids we already pushed about, with the box
  they were at (updated to the parked spot once they go stationary).
* parked spots: where stationary objects sit. Frigate regularly drops and
  re-tracks a parked car or bike (IR glare, sun moving across it); the new
  tracked object starts inside an existing spot and never leaves it, so it is
  the same real-world thing.

An object is "novel" (worth a push) unless it is one of those two cases. An
object that leaves its parked/notified spot is novel again: that is a real
departure or new activity.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .config import DedupeConfig, LabelRule
from .models import Box, TrackedObject


def iou(a: Box | None, b: Box | None) -> float:
    if a is None or b is None:
        return 0.0
    ax1, ay1, ax2, ay2 = a
    bx1, by1, bx2, by2 = b
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
    if inter <= 0:
        return 0.0
    union = (ax2 - ax1) * (ay2 - ay1) + (bx2 - bx1) * (by2 - by1) - inter
    return inter / union if union > 0 else 0.0


@dataclass
class Spot:
    camera: str
    label: str
    box: Box
    object_id: str
    last_seen: float
    since: float  # when this spot was first seen occupied


@dataclass
class Notified:
    camera: str
    label: str
    box: Box | None
    at: float


@dataclass
class Verdict:
    novel: bool
    reason: str  # new | moved | duplicate | stationary


class DedupeRegistry:
    def __init__(self, config: DedupeConfig):
        self.config = config
        self.spots: list[Spot] = []
        self.notified: dict[str, Notified] = {}
        self.notified_reviews: dict[str, float] = {}

    # ----------------------------------------------------------- observation
    def observe(self, obj: TrackedObject, now: float) -> None:
        """Feed every frigate/events update through here."""
        if obj.box is None or obj.false_positive:
            return
        if not obj.stationary:
            return
        # Stationary: remember (or refresh) the parked spot for this object.
        for spot in self.spots:
            if spot.object_id == obj.id or (
                spot.camera == obj.camera
                and spot.label == obj.label
                and iou(spot.box, obj.box) >= self.config.match_iou
            ):
                spot.box = obj.box
                spot.object_id = obj.id
                spot.last_seen = now
                break
        else:
            self.spots.append(Spot(obj.camera, obj.label, obj.box, obj.id, now, now))
        # Re-anchor a notified object to where it parked, so jitter around the
        # parking spot later is not mistaken for a departure.
        notified = self.notified.get(obj.id)
        if notified is not None:
            notified.box = obj.box

    def mark_notified(self, obj: TrackedObject, now: float) -> None:
        self.notified[obj.id] = Notified(obj.camera, obj.label, obj.box, now)

    def mark_review(self, review_id: str, now: float) -> None:
        self.notified_reviews[review_id] = now

    def review_notified(self, review_id: str) -> bool:
        return review_id in self.notified_reviews

    # -------------------------------------------------------------- verdicts
    def _moved(self, anchor: Box | None, obj: TrackedObject) -> bool:
        if anchor is None or obj.box is None:
            return False
        return iou(anchor, obj.box) < self.config.move_iou

    def verdict(self, obj: TrackedObject, rule: LabelRule,
                ignore_notified: bool = False) -> Verdict:
        notified = None if ignore_notified else self.notified.get(obj.id)
        if notified is not None:
            if rule.realert_on_move and self._moved(notified.box, obj):
                return Verdict(True, "moved")
            return Verdict(False, "duplicate")
        if rule.stationary_dedupe and obj.first_box is not None:
            for spot in self.spots:
                # Only spots that were already occupied before this object
                # started can make it a re-detection.
                if (
                    spot.camera == obj.camera
                    and spot.label == obj.label
                    and spot.since < obj.start_time
                    and iou(spot.box, obj.first_box) >= self.config.match_iou
                ):
                    if self._moved(spot.box, obj):
                        return Verdict(True, "moved")
                    return Verdict(False, "stationary")
        if (
            rule.require_movement
            and obj.stationary
            and obj.first_box is not None
            and not self._moved(obj.first_box, obj)
            and iou(obj.first_box, obj.box) >= self.config.match_iou
        ):
            # First seen where it now sits and never left: it was already
            # parked (e.g. re-tracked before we had a spot for it).
            return Verdict(False, "stationary")
        return Verdict(True, "new")

    # ---------------------------------------------------------- housekeeping
    def prune(self, now: float) -> None:
        parked_cut = now - self.config.parked_memory_hours * 3600
        notified_cut = now - self.config.notified_memory_hours * 3600
        self.spots = [s for s in self.spots if s.last_seen >= parked_cut]
        self.notified = {k: v for k, v in self.notified.items() if v.at >= notified_cut}
        self.notified_reviews = {
            k: v for k, v in self.notified_reviews.items() if v >= notified_cut
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "spots": [s.__dict__ for s in self.spots],
            "notified": {k: v.__dict__ for k, v in self.notified.items()},
            "notified_reviews": dict(self.notified_reviews),
        }

    def load(self, data: dict[str, Any]) -> None:
        def box(v: Any) -> Box | None:
            return tuple(v) if v else None  # type: ignore[return-value]

        self.spots = [
            Spot(s["camera"], s["label"], box(s["box"]), s["object_id"], s["last_seen"],  # type: ignore[arg-type]
                 s.get("since", s["last_seen"]))
            for s in data.get("spots", [])
        ]
        self.notified = {
            k: Notified(v["camera"], v["label"], box(v.get("box")), v["at"])
            for k, v in data.get("notified", {}).items()
        }
        self.notified_reviews = dict(data.get("notified_reviews", {}))
