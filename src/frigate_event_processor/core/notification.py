"""Image choice and the notification payload (title, message, Ticker data)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

from .config import EngineConfig
from .models import TrackedObject


def select_object(
    objects: Iterable[TrackedObject],
    label: str,
    priority: Callable[[str], int],
    novel_ids: set[str] | None = None,
) -> TrackedObject | None:
    """Pick the tracked object whose picture represents the alert.

    Frigate's ``detections`` list is not in time order, so taking the last one
    often lands on an old parked car whose best frame never changes. Instead:
    objects matching the trigger label first (else the highest-priority label
    present), then ones our dedupe judged novel, then ones with a snapshot,
    then the most recently started, then the best score.
    """
    pool = [o for o in objects if not o.false_positive]
    if not pool:
        return None
    matching = [o for o in pool if o.matches(label)]
    if not matching:
        best = max(priority(o.label) for o in pool)
        matching = [o for o in pool if priority(o.label) == best]
    novel_ids = novel_ids or set()
    return max(
        matching,
        key=lambda o: (o.id in novel_ids, o.has_snapshot, o.start_time, o.top_score),
    )


def title_case(text: str) -> str:
    return text.replace("_", " ").title()


@dataclass
class Notification:
    title: str
    message: str
    data: dict[str, Any] = field(default_factory=dict)
    category: str = "Frigate"
    passive: bool = False
    kind: str = "alert"  # alert | update | withdraw | throttle | clear

    @property
    def tag(self) -> str:
        return str(self.data.get("tag", ""))

    def service_payload(self) -> dict[str, Any]:
        """Body for ``ticker.notify`` (category/title/message/data).

        Ticker passes ``data`` through to ``notify.mobile_app_*`` unchanged
        (it only fills in keys that are missing), but a category whose
        default is *critical* would overwrite ``push.interruption-level``.
        Silent updates therefore also send ``critical: false``.
        """
        payload: dict[str, Any] = {"category": self.category, "title": self.title,
                                   "message": self.message, "data": self.data}
        if self.passive or self.kind == "clear":
            payload["critical"] = False
        if self.kind in ("clear", "withdraw"):
            # No action buttons: stops Ticker adding its category action set.
            # A clear is the companion-app command that removes the
            # notification with this tag. (ticker.clear_notification would
            # not do: it only clears Ticker's own smart tags.)
            payload["actions"] = "none"
        return payload


@dataclass
class AlertContent:
    review_id: str
    key: str
    camera: str
    # Who/what the push is about, already display-ready: the label that caused
    # this push ("Person", "USPS van") or its own object's sub-label as-is
    # ("Rivian R1S").
    subject: str
    zones: list[str]
    start_time: float
    image_object_id: str | None
    # Review id that keys the notification tag; stays fixed for the incident
    # so every later push replaces the first one.
    tag_review_id: str = ""
    # Where, when it differs from the camera ("Front Door, then Carport").
    place: str | None = None
    # Per-object image file; default config.image (snapshot.jpg).
    image: str | None = None


def build_title(content: AlertContent) -> str:
    return f"{content.subject} on {content.place or title_case(content.camera)}"


def build_message(content: AlertContent) -> str:
    message = f"{content.subject} detected on {title_case(content.camera)}"
    if content.zones:
        message += " in " + ", ".join(title_case(z) for z in content.zones)
    return message + "."


def image_url(config: EngineConfig, content: AlertContent, cache_bust: float) -> str:
    base = config.ha_public_url.rstrip("/") + "/api/frigate/notifications"
    if content.image_object_id:
        return f"{base}/{content.image_object_id}/{content.image or config.image}?cb={int(cache_bust)}"
    # No tracked object known yet: Frigate's animated review preview.
    return f"{base}/{content.review_id}/review_preview.gif?cb={int(cache_bust)}"


def build_alert(
    config: EngineConfig,
    content: AlertContent,
    *,
    now: float,
    description: str | None = None,
    passive: bool = False,
) -> Notification:
    review_url = f"{config.frigate_public_url.rstrip('/')}/review?id={content.review_id}"
    key_title = title_case(content.key)
    data: dict[str, Any] = {
        "image": image_url(config, content, now),
        "tag": f"frigate-{content.tag_review_id or content.review_id}",
        "when": int(content.start_time),
        "url": review_url,
        "clickAction": review_url,
        "actions": [
            {"action": f"SILENCE_{content.key}",
             "title": f"Silence {key_title} ({config.silence_minutes}m)"},
            {"action": "URI", "title": "View in Frigate", "uri": review_url},
        ],
    }
    if passive:
        # Replaces the earlier push without sound or banner on iOS.
        data["push"] = {"interruption-level": "passive", "sound": "none"}
    return Notification(
        title=build_title(content),
        message=description or build_message(content),
        data=data,
        category=config.category,
        passive=passive,
        kind="update" if passive else "alert",
    )


def build_withdrawal(config: EngineConfig, *, tag: str, title: str | None,
                     review_id: str, reason: str) -> Notification:
    """Silent same-tag replacement for an alert that was taken back.

    Replacing by tag is an ordinary push, so it lands even when iOS holds
    back the clear_notification that follows it (a background push).
    """
    review_url = f"{config.frigate_public_url.rstrip('/')}/review?id={review_id}"
    message = {"stationary": "Withdrawn: it was already parked there.",
               "passby": "Withdrawn: it was only passing by."}.get(
                   reason, "Withdrawn: the AI check found nothing to alert on.")
    return Notification(
        title=f"{title} (withdrawn)" if title else "Alert withdrawn",
        message=message,
        # alert_once: Android replaces a shown notification without sound.
        data={"tag": tag, "url": review_url, "clickAction": review_url, "alert_once": True,
              "push": {"interruption-level": "passive", "sound": "none"}},
        category=config.category,
        passive=True,
        kind="withdraw",
    )


def build_throttle_notice(config: EngineConfig, key: str, limit: int) -> Notification:
    key_title = title_case(key)
    return Notification(
        title=f"{key_title} alerts throttled",
        message=(
            f"More than {limit} alerts from {key_title} in the last hour, so its pushes "
            "are suppressed until the hour rolls over. Person alerts and other cameras "
            "still notify; clips are still recorded."
        ),
        data={"tag": f"frigate-throttle-{key}",
              "url": f"{config.frigate_public_url.rstrip('/')}/review"},
        category=config.category,
        kind="throttle",
    )
