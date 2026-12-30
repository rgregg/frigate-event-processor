"""Engine rules: camera groups, per-label behaviour, dedupe and safety nets.

Only the decision-making settings live here. Connection settings (MQTT, Home
Assistant URL/token, LLM endpoint) belong to the I/O shell, see
``frigate_event_processor.settings``.
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields, replace
from typing import Any

from .models import normalize_label, severity_rank

DEFAULT_GROUPS: dict[str, list[str]] = {
    "carport": ["carport", "carport_side", "carport_side_wide"],
    "porch": ["porch", "front_steps", "front_door"],
    "yard": ["yard_wide", "side_yard", "side_yard_back", "yard_north"],
}

# Labels treated as vehicles: a person joining an incident that so far only
# alerted for one of these still alerts (the old HA "person added" rule), and
# the street pass-by check applies to them.
DEFAULT_VEHICLE_LABELS = ("car", "truck", "bus", "motorcycle", "bicycle", "boat")


@dataclass(frozen=True)
class CameraConfig:
    # Plain-language place the camera shows; goes into the AI prompt so the
    # description uses the right words (a carport is not a "porch" or "deck").
    location: str | None = None
    # Ask the AI whether a vehicle is entering/leaving the property or just
    # passing on the street, and suppress pass-bys (fails open).
    passby_check: bool = False
    # Do not notify for this camera while any of these Home Assistant
    # entities is in the given state, e.g. {"person.ryan": "home"} for an
    # indoor camera. Read live at decision time like pause/silence; an
    # unreadable entity does not skip (fails open).
    skip_when: dict[str, str] | None = None


DEFAULT_CAMERAS: dict[str, CameraConfig] = {
    "carport": CameraConfig("the carport, the covered parking area beside the house"),
    "carport_side": CameraConfig(
        "the side of the carport, looking down the driveway toward the street",
        passby_check=True),
    "carport_side_wide": CameraConfig(
        "a wide view of the driveway and carport, with the street in the background",
        passby_check=True),
    "porch": CameraConfig("the front porch by the front door"),
    "front_steps": CameraConfig("the front steps leading up to the porch"),
    "front_door": CameraConfig("the front door, looking out over the porch"),
    "yard_wide": CameraConfig("a wide view of the yard"),
    "side_yard": CameraConfig("the side yard beside the house"),
    "side_yard_back": CameraConfig("the back part of the side yard"),
    "yard_north": CameraConfig("the north end of the yard"),
}

# Prompts carried over from Frigate's objects.genai config (frigate.yml).
GENERIC_PROMPT = (
    "Describe the {label} from the {camera} security camera in one or two short "
    "sentences for a phone alert. State only what is visibly happening: the main "
    "action and any clearly identifying detail. Do not speculate about intent or "
    "what might happen next, do not describe the background or lighting, and do "
    "not use headings, markdown, bullet points, or any preamble."
)
PERSON_PROMPT = (
    "In one or two short sentences, describe what the main person is doing (e.g. "
    "walking to the door, leaving a package, getting into a car, walking out of "
    "frame). If they are clearly carrying or interacting with a package, or "
    "wearing a delivery uniform, include it. Do not speculate about their intent, "
    "do not describe the background, and do not use markdown, headings, or preamble."
)
CAR_PROMPT = (
    "In one or two short sentences, describe the main vehicle and what it is doing "
    "(arriving, parking, leaving). If it is clearly a delivery or service vehicle, "
    "name the company; if a license plate is clearly legible, include it. Do not "
    "speculate, do not describe the background, and do not use markdown, headings, "
    "or preamble."
)
PACKAGE_PROMPT = (
    "In one or two short sentences, describe the package and where it was placed. "
    "Name the carrier if branding is clearly visible (Amazon, FedEx, UPS, USPS). Do "
    "not speculate, and do not use markdown, headings, or preamble."
)


@dataclass(frozen=True)
class LabelRule:
    """How one label is handled. Every field is optional in YAML; unset
    fields inherit from the ``"*"`` rule, then from these defaults."""

    notify: bool = True
    # Minimum review severity that may notify for this label: alert|detection.
    min_severity: str = "alert"
    # Higher wins when a review holds several labels (person > package > car).
    priority: int = 10
    # Time to let Frigate find a better snapshot before the AI call (less if
    # the review ends first). Counts against the alert budget. Every label
    # sends exactly one alerting push, with the AI text already in it.
    settle_seconds: float = 2.0
    ai: bool = True
    prompt: str | None = None
    # AI verification: the same LLM call also says whether this label is
    # really in the snapshot (and what is). Skipped when Frigate already
    # confirmed the object (recognised face, known plate).
    ai_verify: bool = True
    # How the question names the label ("is there <subject> in this image?").
    # Default: "a <label>".
    verify_subject: str | None = None
    # Name used in titles ("USPS"); default: the label title-cased.
    title: str | None = None
    # Title when the AI says a vehicle is really this label ("USPS van").
    vehicle_title: str | None = None
    # Labels this one is a more specific kind of (usps refines car/package):
    # when the AI confirms the Frigate label but names this one, the title
    # uses it while the Frigate label's rules still decide.
    refines: tuple[str, ...] = ()
    # Safety nets, off/loose by default so distinct events are not hidden.
    debounce_seconds: float = 0.0
    throttle: bool = True  # counts toward the per-group hourly cap
    # Suppress re-detections of an object parked in the same spot (Frigate
    # re-tracking a parked car / bike); still alert when it moves away.
    stationary_dedupe: bool = True
    # Re-alert when an object we already notified about moves away from the
    # spot where it was parked (departure / new activity).
    realert_on_move: bool = True
    # Ignore an object that is stationary where Frigate first saw it (a parked
    # car that was re-tracked). Off for packages: they are first seen where
    # they were put down.
    require_movement: bool = False

    def severity_ok(self, severity: str) -> bool:
        return severity_rank(severity) >= severity_rank(self.min_severity)


def _default_labels() -> dict[str, LabelRule]:
    package = LabelRule(priority=80, settle_seconds=2.0, prompt=PACKAGE_PROMPT,
                        verify_subject="a package or parcel")

    def carrier(name: str) -> LabelRule:
        # Frigate's carrier labels are logo attributes (on a van, a box or a uniform).
        return replace(package, verify_subject=f"a {name} delivery (logo on a package, vehicle or uniform)",
                       title=name, vehicle_title=f"{name} van",
                       refines=("car", "truck", "package"))

    return {
        "person": LabelRule(
            priority=100, settle_seconds=0.0,
            throttle=False, stationary_dedupe=False, realert_on_move=False,
            prompt=PERSON_PROMPT,
        ),
        "package": package,
        "amazon": carrier("Amazon"),
        "ups": carrier("UPS"),
        "usps": carrier("USPS"),
        "fedex": carrier("FedEx"),
        "dhl": carrier("DHL"),
        "car": LabelRule(priority=50, settle_seconds=2.0, verify_subject="a car or other vehicle", require_movement=True, prompt=CAR_PROMPT),
        "bicycle": LabelRule(priority=40, settle_seconds=2.0, require_movement=True),
        "*": LabelRule(priority=10, settle_seconds=2.0),
    }


@dataclass(frozen=True)
class DedupeConfig:
    # A new object whose first box overlaps a parked spot by at least this IoU
    # is treated as the same parked thing.
    match_iou: float = 0.5
    # An object has "moved" once its box overlaps its parked/notified spot by
    # less than this IoU.
    move_iou: float = 0.4
    parked_memory_hours: float = 24.0
    notified_memory_hours: float = 12.0


@dataclass(frozen=True)
class AiVerifyConfig:
    # enforce  = suppress / relabel on the model's answer (default; the engine
    #            runs in shadow mode first anyway)
    # log_only = record what would have been suppressed/relabelled, push as Frigate said
    # off      = plain description, no verification question
    mode: str = "enforce"
    # Extra labels the model may answer with besides the configured ones
    # (relabelling to a label without its own rule is suppressed).
    extra_labels: tuple[str, ...] = ("dog", "cat", "deer", "raccoon", "fox", "rabbit",
                                     "bird", "squirrel", "bicycle", "motorcycle")
    # An AI-suppressed incident may be re-checked this many times when a new
    # object joins or Frigate's best snapshot improves.
    rechecks: int = 1
    # "Better snapshot" = the object's top score rose by at least this much.
    recheck_score_gain: float = 0.05


@dataclass(frozen=True)
class ThrottleConfig:
    enabled: bool = True
    max_per_hour: int = 20
    notice: bool = True


RETRACT_MODES = ("replace_then_clear", "clear")


@dataclass
class EngineConfig:
    groups: dict[str, list[str]] = field(default_factory=lambda: dict(DEFAULT_GROUPS))
    labels: dict[str, LabelRule] = field(default_factory=_default_labels)
    # Reviews in the same group that start while an incident is open (or
    # within this many seconds after it ended) merge into it.
    merge_window_seconds: float = 30.0
    # The first alert of an incident waits up to this long for the AI (settle
    # included): an AI veto in time means nothing is sent, an approval puts
    # the AI text in the alert. Past it, the alert goes out with what is
    # ready and the AI result follows as a silent update (a late veto
    # retracts). 0: always alert at once. No wait when the AI is off.
    alert_budget_seconds: float = 5.0
    # Total time for the AI text, all attempts included (the late update
    # path keeps waiting up to this long).
    ai_timeout_seconds: float = 20.0
    # One attempt is abandoned after this long (capped by what is left of
    # ai_timeout_seconds). A timeout, HTTP 429/5xx or network error is tried
    # again up to ai_retries times while at least ai_min_retry_seconds remain.
    ai_attempt_timeout_seconds: float = 12.0
    ai_retries: int = 1
    ai_min_retry_seconds: float = 3.0
    # Silent updates (snapshot, AI text, relabel, merges, person thread) per
    # incident; the first push does not count.
    max_updates_per_incident: int = 6
    # How an alert that turned out wrong (AI veto, parked object) is taken
    # back. replace_then_clear: a silent same-tag update marks it withdrawn,
    # then clear_notification removes it. iOS treats the clear as a
    # background push that it may delay or drop, so the replacement is what
    # reliably stops the false text standing. clear: the clear alone.
    retract_mode: str = "replace_then_clear"
    dedupe: DedupeConfig = field(default_factory=DedupeConfig)
    throttle: ThrottleConfig = field(default_factory=ThrottleConfig)
    ai_verify: AiVerifyConfig = field(default_factory=AiVerifyConfig)
    cameras: dict[str, CameraConfig] = field(default_factory=lambda: dict(DEFAULT_CAMERAS))
    vehicle_labels: tuple[str, ...] = DEFAULT_VEHICLE_LABELS
    # Inside an open incident only the first push alerts; later labels update
    # it silently. Exception: the first person joining an incident whose
    # alert was for a vehicle alerts again (the old HA rule).
    person_alerts_after_vehicle: bool = True
    # House-wide person thread: a person push while another incident (any
    # camera group) pushed a person whose last person activity was at most
    # this long ago updates that notification silently instead of alerting
    # ("Person on Front Door, then Carport"). 0 turns it off.
    person_thread_seconds: float = 120.0
    # Frigate API calls before the AI call (snapshot, object lookup). A slow
    # Frigate must not hold up the AI text: after this the thumbnail is used.
    frigate_timeout_seconds: float = 1.0
    # Longest wait for any image (snapshot or thumbnail) before the AI call.
    image_timeout_seconds: float = 1.5
    silence_minutes: int = 30
    # Image on the first push (ready at once) and on the updates after it.
    first_image: str = "thumbnail.jpg"
    # Image the phone shows: snapshot.jpg | thumbnail.jpg (per tracked object)
    image: str = "snapshot.jpg"
    category: str = "Frigate"
    frigate_public_url: str = "https://frigate.example.com"
    ha_public_url: str = "https://ha.example.com"

    def __post_init__(self) -> None:
        self._camera_group = {
            cam: group for group, cams in self.groups.items() for cam in cams
        }

    def group_for(self, camera: str) -> str | None:
        return self._camera_group.get(camera)

    def key_for(self, camera: str) -> str:
        """Silence/throttle key: the camera group, else the camera itself."""
        return self.group_for(camera) or camera

    def camera(self, name: str) -> CameraConfig:
        return self.cameras.get(name) or CameraConfig()

    def is_vehicle(self, label: str | None) -> bool:
        return bool(label) and normalize_label(label) in self.vehicle_labels

    def label_title(self, label: str) -> str:
        """Display name of a label: its rule's ``title``, else title-cased."""
        rule = self.explicit_rule(label)
        if rule is not None and rule.title:
            return rule.title
        return label.replace("_", " ").title()

    def refines(self, specific: str, base: str) -> bool:
        rule = self.explicit_rule(specific)
        return rule is not None and normalize_label(base) in rule.refines

    def explicit_rule(self, label: str) -> LabelRule | None:
        """The label's own rule, or None if it would fall back to "*"."""
        label = normalize_label(label)
        return None if label == "*" else self.labels.get(label)

    def ai_candidates(self) -> list[str]:
        names = [n for n in self.labels if n != "*"]
        names += [n for n in self.ai_verify.extra_labels if n not in names]
        return names

    def rule(self, label: str) -> LabelRule:
        label = normalize_label(label)
        return self.labels.get(label) or self.labels.get("*") or LabelRule()

    # ------------------------------------------------------------------ YAML
    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> "EngineConfig":
        raw = dict(raw or {})
        cfg = cls()
        if "groups" in raw and raw["groups"] is not None:
            cfg.groups = {str(k): [str(c) for c in v or []] for k, v in raw["groups"].items()}
        labels = dict(_default_labels())
        user_labels = raw.get("labels") or {}
        base = labels["*"]
        if "*" in user_labels:
            base = _rule_from(base, user_labels["*"])
            labels["*"] = base
        for name, override in user_labels.items():
            if name == "*":
                continue
            key = normalize_label(name)
            start = labels.get(key, base)
            labels[key] = _rule_from(start, override or {})
        cfg.labels = labels
        if raw.get("cameras") is not None:
            cameras = dict(DEFAULT_CAMERAS)
            for name, values in raw["cameras"].items():
                cam = _dc_from(cameras.get(str(name), CameraConfig()), values or {})
                if cam.skip_when is not None:
                    if not isinstance(cam.skip_when, dict) or not cam.skip_when:
                        raise ValueError(f"cameras.{name}.skip_when must map entity_id to state")
                    cam = replace(cam, skip_when={str(k): str(v) for k, v in cam.skip_when.items()})
                cameras[str(name)] = cam
            cfg.cameras = cameras
        if raw.get("vehicle_labels") is not None:
            cfg.vehicle_labels = tuple(normalize_label(x) for x in raw["vehicle_labels"])
        for name in ("merge_window_seconds", "ai_timeout_seconds", "max_updates_per_incident",
                     "alert_budget_seconds",
                     "ai_attempt_timeout_seconds", "ai_retries", "ai_min_retry_seconds",
                     "first_image", "silence_minutes",
                     "person_alerts_after_vehicle", "person_thread_seconds",
                     "frigate_timeout_seconds",
                     "image_timeout_seconds",
                     "image", "category", "frigate_public_url", "ha_public_url",
                     "retract_mode"):
            if name in raw and raw[name] is not None:
                current = getattr(cfg, name)
                value = raw[name]
                setattr(cfg, name, value if isinstance(current, bool) else type(current)(value))
        if cfg.retract_mode not in RETRACT_MODES:
            raise ValueError(f"retract_mode must be one of {', '.join(RETRACT_MODES)}, "
                             f"got {cfg.retract_mode!r}")
        if raw.get("dedupe"):
            cfg.dedupe = _dc_from(DedupeConfig(), raw["dedupe"])
        if raw.get("throttle") is not None:
            cfg.throttle = _dc_from(ThrottleConfig(), raw["throttle"])
        if raw.get("ai_verify") is not None:
            values = dict(raw["ai_verify"])
            if "extra_labels" in values:
                values["extra_labels"] = tuple(normalize_label(x) for x in values["extra_labels"] or [])
            cfg.ai_verify = _dc_from(AiVerifyConfig(), values)
            if cfg.ai_verify.mode not in ("enforce", "log_only", "off"):
                raise ValueError(f"ai_verify.mode must be enforce, log_only or off, got {cfg.ai_verify.mode!r}")
        cfg.__post_init__()
        return cfg


def _dc_from(instance: Any, values: dict[str, Any]) -> Any:
    known = {f.name: f for f in fields(instance)}
    unknown = set(values) - set(known)
    if unknown:
        raise ValueError(f"Unknown setting(s) {sorted(unknown)} for {type(instance).__name__}")
    coerced = {}
    for key, value in values.items():
        current = getattr(instance, key)
        if value is None or current is None or isinstance(current, str) and key == "prompt":
            coerced[key] = value
        elif isinstance(current, bool):
            coerced[key] = bool(value)
        elif isinstance(current, tuple):
            items = [value] if isinstance(value, str) else list(value)
            coerced[key] = tuple(normalize_label(str(x)) for x in items)
        else:
            coerced[key] = type(current)(value)
    return replace(instance, **coerced)


def _rule_from(base: LabelRule, values: dict[str, Any]) -> LabelRule:
    rule = _dc_from(base, values)
    if rule.min_severity not in ("alert", "detection"):
        raise ValueError(f"min_severity must be alert or detection, got {rule.min_severity!r}")
    return rule
