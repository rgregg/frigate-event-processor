"""The notification engine: turns Frigate reviews into at most one push per
real-world event.

Flow
----
frigate/reviews messages are grouped into *incidents*: one per camera group
(ungrouped cameras key by camera name). A review joins an open incident in its
group, so overlapping reviews across grouped cameras and successive updates of
one review produce one notification thread with one tag.

For each incident the engine picks the trigger label (highest ``priority``
among labels allowed to notify at the review's severity). It runs the label's
flow once per priority level, so a person appearing in a car incident escalates
it, while more cars do not:

* gates, in order: global pause -> silenced key -> dedupe by identity (same
  tracked object, parked re-detection) -> debounce -> hourly throttle;
* one alerting push per incident. It waits up to ``alert_budget_seconds``
  for the settle (person 0, others 2 s), snapshot and AI: a veto in time
  sends nothing, an approval sends the alert with the AI text. Past the
  budget it goes out with what is ready (Frigate's label, the thumbnail)
  and the AI result follows as a silent update on the same tag; a late veto
  retracts it (a silent "withdrawn" update, then ``clear_notification``);
* a higher-priority label later in the incident updates the same
  notification silently (passive, same tag, new AI text). Only the first
  person joining an incident that alerted for a vehicle alerts again;
* people are tracked house-wide: a person push while another incident (any
  group) pushed a person within ``person_thread_seconds`` of its last person
  activity updates that notification silently ("Person on Front Door, then
  Carport") instead of alerting;
* reviews/cameras that join after the push refresh it silently (passive,
  same tag, no new LLM call).

The LLM is only called after the gates pass and only if the notifier will
deliver (not in log-only shadow mode), and the pause/silence state is
re-checked before the call and before each send.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import dataclass, field
from typing import Any, Coroutine

from .ai_verify import (AiAnswer, judge, parse_answer, response_schema, subject_for,
                        verify_instructions)
from .config import EngineConfig, LabelRule
from .dedupe import DedupeRegistry, Verdict
from .limits import Debounce, Throttle
from .models import Review, ReviewMessage, TrackedObject, normalize_label
from .notification import (AlertContent, Notification, build_alert,
                           build_throttle_notice, build_withdrawal, select_object,
                           title_case)
from .ports import (Clock, DecisionSink, Describer, DescriberError, Frigate, HomeState,
                    Notifier)
from .prompts import build_prompt, clean_description

logger = logging.getLogger(__name__)

# After this many AI calls in a row without an answer (timeouts, errors),
# alerts stop waiting for the AI until a call succeeds again.
AI_FAILURES_BEFORE_NO_HOLD = 2

_NO_TEXT = object()  # sentinel: the LLM call produced no answer


async def _cancel_and_wait(*tasks: asyncio.Future) -> None:
    """Cancel helper tasks and wait for them to finish.

    Their CancelledError is expected and swallowed, but a cancel aimed at
    the *calling* task that lands during this wait must not be: otherwise a
    cancelled flow (an escalation) keeps running, e.g. settles and then
    calls the AI anyway."""
    for task in tasks:
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
    current = asyncio.current_task()
    if current is not None and current.cancelling():
        raise asyncio.CancelledError

# Ended incidents are forgotten this long after their merge window closes.
INCIDENT_RETENTION_SECONDS = 120.0
# A notified incident stops absorbing new reviews after this long, so a busy
# camera group cannot hide a genuinely new event forever.
INCIDENT_MAX_SECONDS = 300.0
OBJECT_RETENTION_SECONDS = 3600.0
AI_SUPPRESSIONS = ("suppressed_by_ai", "ai_relabel_silent", "suppressed_passby")
AI_SUPPRESSION_REASON = {"suppress": "suppressed_by_ai", "passby": "suppressed_passby",
                         "relabel": "ai_relabel_silent"}
# Silent refreshes of one notification when later reviews/cameras join it.
MAX_FOLD_UPDATES = 3
# An un-ended person review keeps the house-wide person thread open at most
# this long after it started.
PERSON_ONGOING_MAX_SECONDS = 600.0


@dataclass
class Decision:
    push: bool
    reason: str
    novel_ids: set[str] = field(default_factory=set)


@dataclass
class Timing:
    """Where the time went for one push (seconds); logged and recorded so a
    shadow run shows real latency."""

    wait: float = 0.0
    image: float = 0.0
    llm: float = 0.0
    # ok|timeout|error|empty|no_image|off|shadow|blocked|skipped|pending
    llm_outcome: str = "skipped"
    image_source: str | None = None  # snapshot | thumbnail
    llm_attempts: int = 0

    def as_dict(self, since_review_start: float, since_trigger: float | None) -> dict[str, Any]:
        return {"wait": round(self.wait, 3),
                "image": round(self.image, 3), "image_source": self.image_source,
                "llm": round(self.llm, 3),
                "llm_outcome": self.llm_outcome,
                "llm_attempts": self.llm_attempts,
                "since_trigger": round(since_trigger, 3) if since_trigger is not None else None,
                "since_review_start": round(since_review_start, 3)}


@dataclass
class _Enriched:
    """What the settle + AI step found."""
    timing: Timing
    objects: list[TrackedObject]
    label_objects: list[TrackedObject]
    chosen: TrackedObject | None
    answer: AiAnswer | None
    stationary: bool = False


@dataclass
class Incident:
    id: str
    key: str
    created: float
    reviews: dict[str, Review] = field(default_factory=dict)
    last_end: float | None = None
    notified_priority: int | None = None
    decided_priority: int | None = None
    notified_label: str | None = None
    tag_review_id: str | None = None
    last_suppression: str | None = None
    first_push_at: float | None = None
    image_object_id: str | None = None
    description: str | None = None
    pushed_reviews: set[str] = field(default_factory=set)
    folds: int = 0
    # Title subject of the latest push ("Person", "USPS van", "Rivian R1S").
    subject: str | None = None
    # Title of the latest push: what the phone shows until it is replaced.
    pushed_title: str | None = None
    # Withdrawal + clear still being sent; later pushes on the tag wait for it.
    retracting: asyncio.Future | None = field(default=None, repr=False, compare=False)
    # Frigate label of the incident's alerting push, and whether a person
    # has alerted (only the first person after a vehicle alert alerts again).
    first_alert_label: str | None = None
    person_alerted: bool = False
    # House-wide person thread: a person was pushed here (alerting or not);
    # where the person was first pushed; title place when they moved on.
    person_pushed: bool = False
    person_origin: str | None = None
    place: str | None = None
    ai_rechecks_left: int | None = None
    ai_checked_scores: dict[str, float] = field(default_factory=dict)
    fold_pending: bool = False
    updates: int = 0  # silent updates sent (capped)
    marked_ids: set[str] = field(default_factory=set)  # dedupe marks of the last push
    task: asyncio.Task | None = None
    task_priority: int | None = None
    # Label whose first alert is being held for the AI (nothing sent yet),
    # and a held label that a higher one cancelled: it alerts after all if
    # the higher label is vetoed before anything was sent.
    holding: str | None = None
    fallback_label: str | None = None
    changed: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def all_ended(self) -> bool:
        return all(r.ended for r in self.reviews.values())

    def is_open(self, now: float, merge_window: float) -> bool:
        if not self.all_ended:
            return True
        return self.last_end is not None and now - self.last_end <= merge_window

    def person_activity(self, now: float) -> float | None:
        """Last moment a person was seen in this incident: now while a review
        is ongoing, but at most PERSON_ONGOING_MAX_SECONDS after it started
        (a lost "end" message must not keep the thread open forever)."""
        times = [min(now, r.start_time + PERSON_ONGOING_MAX_SECONDS) if r.end_time is None
                 else r.end_time
                 for r in self.reviews.values() if "person" in r.objects]
        return max(times) if times else None

    def busy(self) -> bool:
        return self.task is not None and not self.task.done()

    @property
    def detections(self) -> list[str]:
        seen: dict[str, None] = {}
        for review in self.reviews.values():
            for det in review.detections:
                seen.setdefault(det, None)
        return list(seen)

    @property
    def labels(self) -> list[str]:
        seen: dict[str, None] = {}
        for review in self.reviews.values():
            for label in review.objects:
                seen.setdefault(label, None)
        return list(seen)

    @property
    def cameras(self) -> list[str]:
        return list(dict.fromkeys(r.camera for r in self.reviews.values()))


class NotificationEngine:
    def __init__(
        self,
        config: EngineConfig,
        *,
        clock: Clock,
        home: HomeState,
        notifier: Notifier,
        frigate: Frigate | None = None,
        describer: Describer | None = None,
        decisions: DecisionSink | None = None,
        llm_max_chars: int = 300,
    ) -> None:
        self.config = config
        self.clock = clock
        self.home = home
        self.notifier = notifier
        self.frigate = frigate
        self.describer = describer
        self.decisions = decisions
        self.llm_max_chars = llm_max_chars

        self.objects: dict[str, TrackedObject] = {}
        self.reviews: dict[str, Review] = {}
        self.incidents: list[Incident] = []
        self.by_review: dict[str, Incident] = {}
        self.registry = DedupeRegistry(config.dedupe)
        self.debounce = Debounce()
        self.throttle = Throttle(config.throttle)
        self.tasks: set[asyncio.Task] = set()
        self._api_misses: dict[str, float] = {}
        self.ai_failures_in_a_row = 0  # see AI_FAILURES_BEFORE_NO_HOLD
        self.stats: dict[str, int] = {
            "pushes": 0, "updates": 0, "suppressed": 0, "llm_calls": 0,
            # AI verification: answers judged, and what they led to
            "ai_checked": 0, "ai_suppress": 0, "ai_relabel": 0,
            "ai_would_suppress": 0, "ai_would_relabel": 0,
            "ai_failed_open": 0, "ai_skipped_confirmed": 0, "ai_rechecks": 0,
            "ai_passby": 0, "ai_would_passby": 0, "image_thumbnail": 0, "retracted": 0,
        }

    # ================================================================ inputs
    async def handle_review_payload(self, payload: dict[str, Any]) -> None:
        msg = ReviewMessage.from_payload(payload)
        if msg is None:
            return
        now = self.clock.now()
        review = msg.after
        self.reviews[review.id] = review
        incident = self.by_review.get(review.id)

        if incident is None:
            labels = self._notify_labels(review)
            if not labels:
                return  # detection severity / labels that never notify
            if msg.type == "end" and not self.registry.review_notified(review.id):
                # First sight of a review that is already over (we were down).
                return
            key = self.config.key_for(review.camera)
            incident = self._find_open(key, now)
            if incident is None:
                incident = Incident(id=review.id, key=key, created=now)
                self.incidents.append(incident)
                if self.registry.review_notified(review.id):
                    # Pushed before a restart; only escalations may push again.
                    top = max(labels, key=lambda l: self.config.rule(l).priority)
                    best = self.config.rule(top).priority
                    incident.notified_priority = incident.decided_priority = best
                    incident.first_alert_label = top
                    incident.person_alerted = top == "person"
                    incident.tag_review_id = review.id
            else:
                logger.info("Review %s (%s) merged into incident %s", review.id, review.camera, incident.id)
            self.by_review[review.id] = incident

        previous = incident.reviews.get(review.id)
        new_objects = previous is None or bool(set(review.detections) - set(previous.detections))
        incident.reviews[review.id] = review
        if review.ended:
            incident.last_end = max(incident.last_end or 0.0, review.end_time or now)
        incident.changed.set()
        # A suppressed incident (paused, parked car, throttled...) gets a fresh
        # decision when a new review or new tracked object joins it, the same
        # way a new review would have been judged on its own.
        self._evaluate(incident, force=new_objects and incident.last_suppression is not None)
        self._maybe_fold(incident)
        self._prune(now)

    async def handle_event_payload(self, payload: dict[str, Any]) -> None:
        now = self.clock.now()
        update = TrackedObject.from_event_payload(payload.get("after") or {}, now)
        if update is None:
            return
        obj = self.objects.get(update.id)
        if obj is None:
            obj = self.objects[update.id] = update
        else:
            obj.merge_update(update)
        self.registry.observe(obj, now)

        # An AI-suppressed incident may be re-checked once Frigate's best
        # snapshot of one of its objects clearly improves (bounded in _evaluate).
        for incident in self.incidents:
            if (
                incident.last_suppression in AI_SUPPRESSIONS
                and not incident.busy()
                and incident.ai_rechecks_left
                and obj.id in incident.detections
            ):
                label = self._best_label(incident)
                checked = incident.ai_checked_scores.get(obj.id)
                gain = self.config.ai_verify.recheck_score_gain
                if label and obj.matches(label) and obj.has_snapshot and (
                        checked is None or obj.top_score >= checked + gain):
                    self._evaluate(incident, force=True)

        # An incident suppressed as a duplicate/parked object wakes up if one
        # of its objects now moves away (departure). Only while it has not
        # pushed: movement inside an incident that already notified never
        # re-alerts; a parked object leaving later starts a new incident.
        for incident in self.incidents:
            if (
                incident.last_suppression in ("duplicate", "stationary")
                and incident.notified_priority is None
                and not incident.busy()
                and obj.id in incident.detections
            ):
                label = self._best_label(incident)
                if label and obj.matches(label):
                    if self.registry.verdict(obj, self.config.rule(label)).novel:
                        logger.info("Object %s (%s) moved: re-evaluating incident %s", obj.id, obj.label, incident.id)
                        self._evaluate(incident, force=True)

    async def drain(self) -> None:
        """Wait for all in-flight incident work (tests and shutdown)."""
        while self.tasks:
            await asyncio.gather(*list(self.tasks), return_exceptions=True)

    async def close(self) -> None:
        for task in list(self.tasks):
            task.cancel()
        await self.drain()

    # ============================================================ selection
    def _notify_labels(self, review: Review) -> list[str]:
        return [
            label for label in review.objects
            if (rule := self.config.rule(label)).notify and rule.severity_ok(review.severity)
        ]

    def _best_label(self, incident: Incident) -> str | None:
        best: tuple[int, str] | None = None
        for review in incident.reviews.values():
            for label in self._notify_labels(review):
                pri = self.config.rule(label).priority
                if best is None or pri > best[0]:
                    best = (pri, label)
        return best[1] if best else None

    def _find_open(self, key: str, now: float) -> Incident | None:
        for incident in reversed(self.incidents):
            if incident.key != key or not incident.is_open(now, self.config.merge_window_seconds):
                continue
            if incident.first_push_at is not None and now - incident.first_push_at > INCIDENT_MAX_SECONDS:
                continue
            return incident
        return None

    def _evaluate(self, incident: Incident, force: bool = False) -> None:
        label = self._best_label(incident)
        if label is None:
            return
        priority = self.config.rule(label).priority
        if incident.notified_priority is not None and priority <= incident.notified_priority:
            return
        if not force and incident.decided_priority is not None and priority <= incident.decided_priority:
            return
        if incident.busy() and (incident.task_priority or 0) >= priority:
            return
        if force and incident.last_suppression in AI_SUPPRESSIONS:
            # A suppressed-by-AI incident is not used up, but re-checks are bounded.
            if not incident.ai_rechecks_left:
                return
            incident.ai_rechecks_left -= 1
            self.stats["ai_rechecks"] += 1
            logger.info("Re-checking AI-suppressed incident %s (%s)", incident.id, label)
        if incident.busy():
            if (incident.task_priority or 0) >= priority:
                return
            logger.info("Incident %s escalates to %s", incident.id, label)
            if incident.holding is not None and incident.notified_priority is None:
                incident.fallback_label = incident.holding
            incident.task.cancel()  # type: ignore[union-attr]
        incident.task_priority = priority
        incident.task = self._spawn(self._process(incident, label))

    def _spawn(self, coro: Coroutine[Any, Any, Any]) -> asyncio.Task:
        task = asyncio.ensure_future(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

    # ============================================================== objects
    async def _resolve_objects(self, incident: Incident) -> list[TrackedObject]:
        now = self.clock.now()
        result: list[TrackedObject] = []
        for det in incident.detections:
            obj = self.objects.get(det)
            if obj is None and self.frigate is not None:
                missed = self._api_misses.get(det)
                if missed is None or now - missed > 30:
                    try:
                        data = await asyncio.wait_for(self.frigate.get_event(det),
                                                      self.config.frigate_timeout_seconds)
                    except Exception as exc:  # noqa: BLE001 - network
                        logger.warning("Frigate lookup for %s failed: %s", det, exc)
                        data = None
                    fetched = TrackedObject.from_api(data, now) if data else None
                    if fetched is not None:
                        obj = self.objects[det] = fetched
                    else:
                        self._api_misses[det] = now
            if obj is not None:
                result.append(obj)
        return result

    def _priority(self, label: str) -> int:
        return self.config.rule(label).priority

    # ================================================================ gates
    async def _allowed(self, incident: Incident) -> str | None:
        """Live pause/silence/skip_when check; returns the blocking reason or None."""
        if not await self.home.notifications_enabled():
            return "paused"
        if await self.home.silenced_until(incident.key) > self.clock.now():
            return "silenced"
        if await self._skipped(incident):
            return "skipped"
        return None

    async def _skipped(self, incident: Incident) -> bool:
        """True when every camera in the incident has a ``skip_when`` rule
        that matches right now (e.g. an indoor camera while someone is home).
        A camera without a rule, or an unreadable entity, does not skip."""
        cameras = {r.camera for r in incident.reviews.values()}
        if not cameras:
            return False
        getter = getattr(self.home, "entity_state", None)
        for camera in cameras:
            rules = self.config.camera(camera).skip_when
            if not rules or getter is None:
                return False
            matched = False
            for entity, wanted in rules.items():
                try:
                    state = await getter(entity)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Reading %s for skip_when failed: %s", entity, exc)
                    state = None
                if state is not None and str(state) == str(wanted):
                    matched = True
                    break
            if not matched:
                return False
        return True

    def _person_thread(self, incident: Incident) -> Incident | None:
        """Another incident (any camera group) that pushed a person who was
        last seen at most ``person_thread_seconds`` ago: the same person
        walking on, so this push joins that notification."""
        window = self.config.person_thread_seconds
        if window <= 0:
            return None
        now = self.clock.now()
        best: tuple[float, Incident] | None = None
        for other in self.incidents:
            if other is incident or not other.person_pushed or other.tag_review_id is None:
                continue
            seen = other.person_activity(now)
            if seen is not None and now - seen <= window and (best is None or seen > best[0]):
                best = (seen, other)
        return best[1] if best else None

    def _alerting(self, incident: Incident, label: str) -> bool:
        """Only the incident's first push alerts; later ones update it
        silently, except the first person after a vehicle alert. A person
        already pushed elsewhere in the house moments ago never alerts again."""
        if normalize_label(label) == "person" and self._person_thread(incident) is not None:
            return False
        if incident.notified_priority is None:
            return True
        return (self.config.person_alerts_after_vehicle
                and normalize_label(label) == "person"
                and not incident.person_alerted
                and self.config.is_vehicle(incident.first_alert_label))

    async def _gate(self, incident: Incident, label: str, rule: LabelRule,
                    label_objects: list[TrackedObject], alerting: bool = True) -> Decision:
        now = self.clock.now()
        blocked = await self._allowed(incident)
        if blocked:
            return Decision(False, blocked)

        verdicts: dict[str, Verdict] = {o.id: self.registry.verdict(o, rule) for o in label_objects}
        novel = {oid for oid, v in verdicts.items() if v.novel}
        if label_objects and not novel:
            reasons = {v.reason for v in verdicts.values()}
            return Decision(False, "stationary" if "stationary" in reasons else "duplicate")

        if self.debounce.blocked(incident.key, label, rule.debounce_seconds, now):
            return Decision(False, "debounce")

        if alerting and rule.throttle and self.throttle.over_limit(incident.key, now):
            if self.throttle.take_notice(incident.key):
                await self._send(build_throttle_notice(
                    self.config, incident.key, self.config.throttle.max_per_hour))
            return Decision(False, "throttled")
        return Decision(True, "ok", novel)

    # ============================================================== process
    async def _wait_settled(self, incident: Incident, until: float) -> None:
        """Sleep until ``until`` or until every review in the incident ended."""
        while not incident.all_ended:
            remaining = until - self.clock.now()
            if remaining <= 0:
                return
            incident.changed.clear()
            waiter = asyncio.ensure_future(incident.changed.wait())
            sleeper = asyncio.ensure_future(self.clock.sleep(remaining))
            try:
                await asyncio.wait({waiter, sleeper}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                await _cancel_and_wait(waiter, sleeper)

    async def _process(self, incident: Incident, label: str, fresh: bool = False) -> None:
        """Alerting push first, enrichment after; silent updates verify first.

        * An alerting push waits up to ``alert_budget_seconds`` for the AI
          (see _push_then_enrich); without an answer by then it goes out
          with what is ready, the AI follows as a passive update on the same
          tag, and a late veto retracts it.
        * A push that would only update an existing notification silently
          (escalation, person thread, re-check after a retraction) runs the
          AI first and is skipped if the AI vetoes it: no buzz is at stake.

        ``fresh``: a held label resumed after the escalation that cancelled
        it sent nothing; the other label's veto does not make it a re-check.
        """
        rule = self.config.rule(label)
        start = self.clock.now()  # the trigger: the engine decided to notify
        recheck = not fresh and incident.last_suppression in AI_SUPPRESSIONS
        settled: float | None = None
        cancelled = False
        try:
            if not (self._alerting(incident, label) and not recheck) and rule.settle_seconds > 0:
                # No buzz at stake: settle before gating, as before push-first,
                # so a parked object has time to be marked stationary.
                await self._wait_settled(incident, start + rule.settle_seconds)
                settled = self.clock.now() - start
            objects = await self._resolve_objects(incident)
            label_objects = [o for o in objects if o.matches(label)]
            alerting = self._alerting(incident, label)
            decision = await self._gate(incident, label, rule, label_objects, alerting)
            incident.decided_priority = max(incident.decided_priority or 0, rule.priority)
            if not decision.push:
                incident.last_suppression = decision.reason
                self.stats["suppressed"] += 1
                self._record(incident, label, "suppress", decision.reason, objects=objects)
                return

            chosen = select_object(objects, label, self._priority, decision.novel_ids)
            verify = self._should_verify(incident, label, rule, chosen)
            check_path = verify == "yes" and self._check_path(incident, label, chosen)
            if alerting and not recheck:
                await self._push_then_enrich(incident, label, rule, objects, label_objects,
                                             decision, chosen, verify, check_path, start)
            else:
                await self._verify_then_push(incident, label, rule, objects, label_objects,
                                             decision, chosen, verify, check_path, start, alerting,
                                             settled)
        except asyncio.CancelledError:
            cancelled = True
            raise
        except Exception:  # noqa: BLE001 - one bad event must not kill the engine
            logger.exception("Processing incident %s failed", incident.id)
        finally:
            if incident.task is asyncio.current_task():
                # Ended without sending (a superseded task must not clear the
                # mark of the flow that replaced it).
                incident.holding = None
            if not cancelled:
                self._resume_fallback(incident)
            # Reviews that joined after this flow's send get folded in.
            asyncio.get_running_loop().call_soon(self._maybe_fold, incident)

    def _commit(self, incident: Incident, label: str, push_label: str, push_rule: LabelRule,
                alerting: bool, decision: Decision, label_objects: list[TrackedObject],
                chosen: TrackedObject | None, ai: dict[str, Any] | None) -> Incident | None:
        """Bookkeeping for a push that is about to go out; returns the person
        thread it joins, if any."""
        incident.last_suppression = None
        incident.holding = incident.fallback_label = None  # an alert is going out
        now = self.clock.now()
        self.debounce.record(incident.key, push_label, now)
        if alerting and push_rule.throttle:
            self.throttle.record(incident.key, now)
        incident.marked_ids = set()
        for obj in label_objects:
            if obj.id in decision.novel_ids:
                self.registry.mark_notified(obj, now)
                incident.marked_ids.add(obj.id)
        for review_id in incident.reviews:
            self.registry.mark_review(review_id, now)
        incident.notified_priority = max(incident.notified_priority or 0, push_rule.priority)
        incident.notified_label = label  # objects are still matched by Frigate's label
        incident.subject = self._subject(label, push_label, chosen, ai)
        is_person = normalize_label(push_label) == "person"
        thread = self._person_thread(incident) if is_person and not alerting else None
        here = title_case(self._review_for(incident, chosen).camera)
        if alerting:
            incident.first_alert_label = incident.first_alert_label or label
            incident.person_alerted |= is_person
        if thread is not None and incident.tag_review_id is None:
            # Same person walking on: join that notification (its tag).
            incident.tag_review_id = thread.tag_review_id
            incident.first_push_at = now
            logger.info("Person on %s joins the person thread of incident %s", here, thread.id)
        if incident.tag_review_id is None:
            incident.tag_review_id = self._review_for(incident, chosen).id
            incident.first_push_at = now
        if is_person and incident.person_origin is None:
            incident.person_origin = (thread.person_origin if thread is not None else None) or here
        if thread is not None:
            origin = incident.person_origin
            incident.place = f"{origin}, then {here}" if origin != here else None
        incident.person_pushed |= is_person
        return thread

    def _ai_possible(self, rule: LabelRule, obj: TrackedObject | None) -> bool:
        """Whether _describe would call the model at all."""
        return bool(rule.ai and self.describer and self.frigate and obj is not None
                    and getattr(self.notifier, "wants_ai", self.notifier.delivers))

    async def _settle_and_describe(self, incident: Incident, label: str, rule: LabelRule,
                                   objects: list[TrackedObject],
                                   label_objects: list[TrackedObject], decision: Decision,
                                   chosen: TrackedObject | None, verify: str,
                                   check_path: bool, start: float) -> _Enriched:
        """Settle for a better snapshot, then the AI text/verdict. Stops
        early if Frigate meanwhile marks the object as parked where it was
        first seen (a re-tracked parked car)."""
        timing = Timing()
        if rule.settle_seconds > 0:
            await self._wait_settled(incident, start + rule.settle_seconds)
            timing.wait = self.clock.now() - start
            objects = await self._resolve_objects(incident)
            label_objects = [o for o in objects if o.matches(label)]
            chosen = select_object(objects, label, self._priority, decision.novel_ids) or chosen
            pushed = [o for o in label_objects if o.id in decision.novel_ids]
            if pushed and all(self.registry.verdict(o, rule, ignore_notified=True).reason
                              == "stationary" for o in pushed):
                return _Enriched(timing, objects, label_objects, chosen, None, stationary=True)
        answer = await self._describe(incident, label, rule, chosen, timing=timing,
                                      verify=verify, check_path=check_path)
        return _Enriched(timing, objects, label_objects, chosen, answer)

    def _resume_fallback(self, incident: Incident) -> None:
        """A flow ended (not cancelled). If a lower label's held alert was
        cancelled for it and still nothing was sent (gated, vetoed, paused,
        failed), that label gets its turn as a fresh first alert."""
        fallback, incident.fallback_label = incident.fallback_label, None
        if (fallback is None or incident.notified_priority is not None
                or incident.task is not asyncio.current_task()):
            return
        logger.info("Incident %s: nothing sent for the escalation; trying %s", incident.id,
                    fallback)
        incident.task_priority = self.config.rule(fallback).priority
        # Held from the start: cancelled again before its own hold begins,
        # it still leaves a fallback.
        incident.holding = fallback
        incident.task = self._spawn(self._process(incident, fallback, fresh=True))

    async def _push_then_enrich(self, incident: Incident, label: str, rule: LabelRule,
                                objects: list[TrackedObject], label_objects: list[TrackedObject],
                                decision: Decision, chosen: TrackedObject | None,
                                verify: str, check_path: bool, start: float) -> None:
        """The first, alerting push of an incident.

        With the AI on, the alert is held up to ``alert_budget_seconds`` for
        the AI's answer: a veto then sends nothing at all, an approval sends
        the alert with the AI text in it. Past the budget (or with no AI, or
        ``alert_budget_seconds: 0``) the alert goes out with what is ready,
        and the AI result follows as a silent update on the same tag; a late
        veto retracts it.
        """
        held = (self.config.alert_budget_seconds > 0 and self._ai_possible(rule, chosen)
                and self.ai_failures_in_a_row < AI_FAILURES_BEFORE_NO_HOLD)
        enrich = asyncio.ensure_future(self._settle_and_describe(
            incident, label, rule, objects, label_objects, decision, chosen, verify,
            check_path, start))
        try:
            if held:
                # Stays set until the alert is committed (or this flow ends):
                # an escalation cancelling it until then leaves a fallback.
                incident.holding = label
                await self._wait_any([enrich], start + self.config.alert_budget_seconds
                                     - self.clock.now())
            if held and enrich.done():
                # ---- the AI answered within the budget: one push, or none
                result = enrich.result()
                self.stats["alerts_held"] = self.stats.get("alerts_held", 0) + 1
                if result.stationary:
                    incident.last_suppression = "stationary"
                    self.stats["suppressed"] += 1
                    self._record(incident, label, "suppress", "stationary",
                                 objects=result.objects,
                                 timing=result.timing.as_dict(self._since_review_start(incident),
                                                              self.clock.now() - start))
                else:
                    await self._push_verified(
                        incident, label, rule, result.objects, result.label_objects, decision,
                        result.chosen, verify, check_path, start, True, result.timing,
                        result.answer)
                return
            if held:
                self.stats["alerts_hold_expired"] = self.stats.get("alerts_hold_expired", 0) + 1
                # A hold that runs out counts as an AI failure for the
                # circuit breaker, so a hung model stops holding alerts even
                # while its calls are still running.
                self.ai_failures_in_a_row += 1
                logger.info("AI not back within %.1fs for incident %s; alerting without it",
                            self.config.alert_budget_seconds, incident.id)
                late = await self._allowed(incident)
                if late:  # paused/silenced during the hold
                    incident.last_suppression = late
                    self._record(incident, label, "suppress", late, objects=objects)
                    return
            # ---- 1. alert now, with what is ready
            await self._retraction_sent(incident)
            self._commit(incident, label, label, rule, True, decision, label_objects, chosen,
                         None)
            incident.description = None
            await self._push(incident, label, chosen, None, passive=False, reason="alert",
                             timing=Timing(llm_outcome="pending"), started=start,
                             image=self.config.first_image)
            result = await enrich
        finally:
            if incident.task is asyncio.current_task():
                incident.holding = None
            await _cancel_and_wait(enrich)

        # ---- 2. the settled snapshot and the AI text/verdict arrive late:
        # one silent update carries both (snapshot only if there is no AI).
        timing, objects, label_objects, chosen = (result.timing, result.objects,
                                                  result.label_objects, result.chosen)
        if result.stationary:
            await self._retract(incident, label, objects, label_objects, timing, start,
                                reason="stationary")
            return
        answer = result.answer
        ai = self._judge(incident, label, chosen, verify, answer, check_path)
        if await self._allowed(incident):
            return  # paused/silenced meanwhile: leave the notification alone
        if ai is not None and ai.get("applied") and (
                ai["action"] in ("suppress", "passby")
                or (ai["action"] == "relabel" and ai.get("silent"))):
            await self._retract(incident, label, objects, label_objects, timing, start, ai=ai)
            return
        push_label = label
        if ai is not None and ai.get("applied") and ai["action"] == "relabel":
            push_label = ai["ai_label"]
            # The alert was really for the AI's label: rank and thread it as that,
            # so a real person arriving later still alerts.
            incident.notified_priority = self.config.rule(push_label).priority
            if incident.first_alert_label == label:
                incident.first_alert_label = push_label
            if normalize_label(label) == "person" and normalize_label(push_label) != "person":
                incident.person_alerted = incident.person_pushed = False
                incident.person_origin = incident.place = None
        incident.subject = self._subject(label, push_label, chosen, ai)
        description = answer.description if answer else None
        if chosen is None or not (description or chosen.has_snapshot or push_label != label):
            self._record(incident, label, "enrich", "nothing_new", ai=ai,
                         timing=timing.as_dict(self._since_review_start(incident),
                                               self.clock.now() - start))
            return
        reason = "relabel" if push_label != label else ("ai_text" if description else "snapshot")
        await self._push(incident, label, chosen, description, passive=True, reason=reason,
                         timing=timing, started=start, ai=ai)

    async def _verify_then_push(self, incident: Incident, label: str, rule: LabelRule,
                                objects: list[TrackedObject], label_objects: list[TrackedObject],
                                decision: Decision, chosen: TrackedObject | None,
                                verify: str, check_path: bool, start: float,
                                alerting: bool, settled: float | None = None) -> None:
        timing = Timing()
        if settled is not None:
            timing.wait = settled
        elif rule.settle_seconds > 0:
            await self._wait_settled(incident, start + rule.settle_seconds)
            timing.wait = self.clock.now() - start
        answer = await self._describe(incident, label, rule, chosen, timing=timing,
                                      verify=verify, check_path=check_path)
        await self._push_verified(incident, label, rule, objects, label_objects, decision,
                                  chosen, verify, check_path, start, alerting, timing, answer)

    async def _push_verified(self, incident: Incident, label: str, rule: LabelRule,
                             objects: list[TrackedObject], label_objects: list[TrackedObject],
                             decision: Decision, chosen: TrackedObject | None, verify: str,
                             check_path: bool, start: float, alerting: bool, timing: Timing,
                             answer: AiAnswer | None) -> None:
        """Act on an AI answer that came before the push: a veto sends
        nothing, otherwise one push carries the AI text."""
        description = answer.description if answer else None
        push_label, push_rule = label, rule
        ai = self._judge(incident, label, chosen, verify, answer, check_path)
        if ai is not None and ai.get("applied"):
            if ai["action"] in ("suppress", "passby") or (
                    ai["action"] == "relabel" and ai.get("silent")):
                self._ai_suppress(incident, label, objects, label_objects, ai)
                return
            if ai["action"] == "relabel":
                push_label = ai["ai_label"]
                push_rule = self.config.rule(push_label)
                alerting = self._alerting(incident, push_label)
                redo = await self._gate(incident, push_label, push_rule, label_objects, alerting)
                if not redo.push:
                    incident.last_suppression = redo.reason
                    self.stats["suppressed"] += 1
                    self._record(incident, push_label, "suppress", redo.reason,
                                 objects=objects, ai=ai)
                    return
                decision = redo

        if not alerting and not self._can_update(incident):
            incident.last_suppression = "update_cap"
            self.stats["suppressed"] += 1
            self._record(incident, label, "suppress", "update_cap", objects=objects, ai=ai)
            return
        late = await self._allowed(incident)
        if late:
            incident.last_suppression = late
            self._record(incident, label, "suppress", late, objects=objects, ai=ai)
            return
        await self._retraction_sent(incident)
        thread = self._commit(incident, label, push_label, push_rule, alerting, decision,
                              label_objects, chosen, ai)
        reason = "alert" if alerting else ("person_thread" if thread is not None else "escalated")
        await self._push(incident, label, chosen, description, passive=not alerting,
                         reason=reason, timing=timing, started=start, ai=ai,
                         **({"thread": thread.id} if thread is not None else {}))

    async def _retract(self, incident: Incident, label: str, objects: list[TrackedObject],
                       label_objects: list[TrackedObject], timing: Timing, start: float, *,
                       ai: dict[str, Any] | None = None, reason: str | None = None) -> None:
        """An alert already on the phone turned out wrong (AI veto, or a
        parked object after all): clear it, and undo what the push used up so
        the event can be re-checked or alert when it really moves."""
        tag = f"frigate-{incident.tag_review_id}"
        extra = {"timing": timing.as_dict(self._since_review_start(incident),
                                          self.clock.now() - start), "tag": tag}
        if ai is not None:
            self._ai_suppress(incident, label, objects, label_objects, ai, action="retract", **extra)
        else:
            incident.last_suppression = reason
            self.stats["suppressed"] += 1
            self._record(incident, label, "retract", reason or "retract", objects=objects, **extra)
        self.stats["retracted"] += 1
        for oid in incident.marked_ids:
            self.registry.notified.pop(oid, None)
        incident.marked_ids = set()
        incident.notified_priority = None
        incident.first_alert_label = None
        incident.person_alerted = False
        incident.person_pushed = False
        incident.person_origin = None
        incident.subject = incident.description = None
        title, incident.pushed_title = incident.pushed_title, None
        notes: list[Notification] = []
        if self.config.retract_mode == "replace_then_clear":
            why = ("passby" if ai is not None and ai.get("action") == "passby"
                   else "ai" if ai is not None else (reason or "retract"))
            notes.append(build_withdrawal(self.config, tag=tag, title=title,
                                          review_id=incident.tag_review_id or "", reason=why))
        notes.append(Notification(title="", message="clear_notification",
                                  data={"tag": tag}, category=self.config.category,
                                  kind="clear"))
        # The state above is already undone, so both sends must finish even
        # if a higher-priority label cancels this task meanwhile; that
        # label's push waits for them (see _push), so the clear cannot
        # remove it.
        incident.retracting = asyncio.ensure_future(self._send_all(notes))
        await asyncio.shield(incident.retracting)

    async def _send_all(self, notes: list[Notification]) -> None:
        for note in notes:
            await self._send(note)

    def _can_update(self, incident: Incident) -> bool:
        return incident.updates < self.config.max_updates_per_incident

    def _since_review_start(self, incident: Incident) -> float:
        return self.clock.now() - min(r.start_time for r in incident.reviews.values())

    # ---------------------------------------------------------------- titles
    def _kind_title(self, label: str, base: str | None) -> str:
        """"USPS van" when a vehicle turns out to be a USPS one, else the
        label's display name."""
        rule = self.config.explicit_rule(label)
        if rule is not None and rule.vehicle_title and self.config.is_vehicle(base):
            return rule.vehicle_title
        return self.config.label_title(label)

    def _name_of(self, obj: TrackedObject | None) -> str | None:
        """A sub-label that names this object (face, known plate), as-is;
        None for attribute sub-labels such as a carrier logo."""
        if obj is None or not obj.sub_label:
            return None
        if self.config.explicit_rule(obj.sub_label) is not None:
            return None
        return obj.sub_label.strip() or None

    def _subject(self, frigate_label: str, push_label: str, obj: TrackedObject | None,
                 ai: dict[str, Any] | None) -> str:
        """Title subject from the label that caused this push. A sub-label is
        used only for its own object, never for another label's push."""
        own = obj if obj is not None and obj.matches(frigate_label) else None
        base = own.label if own is not None else frigate_label
        if normalize_label(push_label) != normalize_label(frigate_label):  # AI relabel
            return self._kind_title(push_label, base)
        refined = (ai or {}).get("refined")
        if refined:
            return self._kind_title(refined, base)
        name = self._name_of(own)
        if name:
            return name
        if own is not None and own.sub_label:  # attribute, e.g. usps on a car
            return self._kind_title(normalize_label(own.sub_label), own.label)
        return self._kind_title(push_label, base)

    def _still_vehicle(self, final: str, frigate_label: str, obj: TrackedObject | None) -> bool:
        """The (possibly relabelled) subject is a vehicle: a vehicle label, or
        Frigate's own label / a carrier refining it on a vehicle object."""
        cfg = self.config
        if cfg.is_vehicle(final):
            return True
        on_vehicle = obj is not None and cfg.is_vehicle(obj.label)
        return on_vehicle and (final == frigate_label or cfg.refines(final, obj.label))

    def _check_path(self, incident: Incident, label: str, obj: TrackedObject | None) -> bool:
        camera = (obj.camera if obj else None) or self._review_for(incident, obj).camera
        if not self.config.camera(camera).passby_check:
            return False
        return self.config.is_vehicle(label) or (obj is not None and self.config.is_vehicle(obj.label))

    # ------------------------------------------------------- AI verification
    def _frigate_confirmed(self, incident: Incident, label: str,
                           obj: TrackedObject | None) -> bool:
        """Frigate already confirmed it: recognised face / known plate."""
        if any(label in r.verified for r in incident.reviews.values()):
            return True
        sub_labels = {s for r in incident.reviews.values() for s in r.sub_labels}
        return bool(obj is not None and obj.matches(label) and obj.sub_label
                    and obj.sub_label in sub_labels)

    def _should_verify(self, incident: Incident, label: str, rule: LabelRule,
                       obj: TrackedObject | None) -> str:
        """'yes', or why not: off | rule_off | confirmed."""
        if self.config.ai_verify.mode == "off":
            return "off"
        if not rule.ai_verify:
            return "rule_off"
        if self._frigate_confirmed(incident, label, obj):
            self.stats["ai_skipped_confirmed"] += 1
            return "confirmed"
        return "yes"

    def _judge(self, incident: Incident, label: str, obj: TrackedObject | None,
               verify: str, answer: AiAnswer | None,
               check_path: bool = False) -> dict[str, Any] | None:
        if verify != "yes":
            return {"verify": verify} if verify == "confirmed" else None
        mode = self.config.ai_verify.mode
        info: dict[str, Any] = {"verify": "yes", "mode": mode, "frigate_label": label,
                                "object": obj.id if obj else None,
                                "review": self._review_for(incident, obj).id,
                                "applied": False}
        if answer is None:  # no call made / timeout / error: fail open
            self.stats["ai_failed_open"] += 1
            info.update(action="fail_open", why="no_answer")
            return info
        self.stats["ai_checked"] += 1
        candidates = self.config.ai_candidates()
        verdict = judge(answer, label, candidates, check_path)
        if verdict.action == "passby" and not self._still_vehicle(verdict.label, label, obj):
            # Pass-by suppression is only for vehicles: never drop a push the
            # AI relabelled to a person (or anything else) as "passing".
            verdict = judge(answer, label, candidates, False)
        info.update(action=verdict.action, why=verdict.reason, label_visible=answer.visible,
                    ai_label=answer.seen_label, ai_reason=answer.reason)
        if check_path:
            info["vehicle_path"] = answer.vehicle_path
        if verdict.action == "fail_open":
            self.stats["ai_failed_open"] += 1
            return info
        if verdict.action == "keep":
            seen = answer.seen_label
            if seen != label and seen in candidates and (
                    self.config.refines(seen, label)
                    or (obj is not None and self.config.refines(seen, obj.label))):
                info["refined"] = seen  # car confirmed, and it is a USPS one
            return info
        if verdict.action == "passby" and verdict.label != label:
            info["ai_label"] = verdict.label
        if verdict.action == "relabel":
            info["ai_label"] = verdict.label
            new_rule = self.config.explicit_rule(verdict.label)
            review = self._review_for(incident, obj)
            info["silent"] = (new_rule is None or not new_rule.notify
                              or not new_rule.severity_ok(review.severity))
        enforce = mode == "enforce"
        info["applied"] = enforce
        key = verdict.action if enforce else f"would_{verdict.action}"
        self.stats[f"ai_{key}"] = self.stats.get(f"ai_{key}", 0) + 1
        return info

    def _ai_suppress(self, incident: Incident, label: str, objects: list[TrackedObject],
                     label_objects: list[TrackedObject], ai: dict[str, Any],
                     action: str = "suppress", **extra: Any) -> None:
        """Not pushed, but not used up either: a new object or a better
        snapshot may trigger a bounded re-check."""
        reason = AI_SUPPRESSION_REASON[ai["action"]]
        incident.last_suppression = reason
        if incident.ai_rechecks_left is None:
            incident.ai_rechecks_left = self.config.ai_verify.rechecks
        incident.ai_checked_scores = {o.id: o.top_score for o in label_objects}
        self.stats["suppressed"] += 1
        self._record(incident, label, action, reason, objects=objects, ai=ai, **extra)

    async def _fold(self, incident: Incident) -> None:
        """A review/camera joined an incident that already pushed: refresh the
        same notification silently (same tag, passive), no second alert and
        no new LLM call; the existing description is kept."""
        try:
            label = incident.notified_label
            if label is None or incident.busy():
                return
            if await self._allowed(incident):
                return
            objects = await self._resolve_objects(incident)
            now = self.clock.now()
            rule = self.config.rule(label)
            for obj in objects:
                if obj.matches(label) and obj.id not in self.registry.notified \
                        and self.registry.verdict(obj, rule).novel:
                    self.registry.mark_notified(obj, now)
            for review_id in incident.reviews:
                self.registry.mark_review(review_id, now)
            current = self.objects.get(incident.image_object_id or "")
            chosen = current or select_object(objects, label, self._priority)
            incident.folds += 1
            await self._push(incident, label, chosen, incident.description, passive=True,
                             reason="merged", timing=Timing())
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.exception("Folding review into incident %s failed", incident.id)
        finally:
            incident.fold_pending = False

    def _maybe_fold(self, incident: Incident) -> None:
        if (
            incident.notified_priority is None
            or incident.busy()
            or incident.fold_pending
            or incident.folds >= MAX_FOLD_UPDATES
            or not self._can_update(incident)
            or not set(incident.reviews) - incident.pushed_reviews
        ):
            return
        incident.fold_pending = True
        self._spawn(self._fold(incident))

    async def _timed(self, coro: Coroutine[Any, Any, Any], timeout: float) -> Any:
        """Like asyncio.wait_for but on the engine clock (testable)."""
        work = asyncio.ensure_future(coro)
        timer = asyncio.ensure_future(self.clock.sleep(timeout))
        try:
            await asyncio.wait({work, timer}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            await _cancel_and_wait(work, timer)
        if work.cancelled() or not work.done():
            raise asyncio.TimeoutError
        return work.result()

    async def _wait_any(self, tasks: list[asyncio.Future], timeout: float) -> None:
        """Wait until one of ``tasks`` is done or ``timeout`` passes (engine clock)."""
        pending = {t for t in tasks if not t.done()}
        if not pending or timeout <= 0:
            return
        timer = asyncio.ensure_future(self.clock.sleep(timeout))
        try:
            await asyncio.wait(pending | {timer}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            await _cancel_and_wait(timer)

    @staticmethod
    def _image_of(task: asyncio.Future | None) -> bytes | None:
        if task is None or not task.done() or task.cancelled():
            return None
        exc = task.exception()
        if exc is not None:
            return None
        return task.result() or None

    async def _fetch_image(self, obj: TrackedObject, crop: bool, timing: Timing) -> bytes | None:
        """The snapshot if Frigate returns it within ``frigate_timeout_seconds``,
        else the first image available (thumbnail, fetched in parallel, or the
        late snapshot) within ``image_timeout_seconds``."""
        assert self.frigate is not None
        t0 = self.clock.now()
        snap = asyncio.ensure_future(self.frigate.get_snapshot(obj.id, crop=crop))
        get_thumb = getattr(self.frigate, "get_thumbnail", None)
        thumb = asyncio.ensure_future(get_thumb(obj.id)) if get_thumb else None
        tasks = [t for t in (snap, thumb) if t is not None]
        try:
            await self._wait_any([snap], self.config.frigate_timeout_seconds)
            limit = t0 + max(self.config.image_timeout_seconds, self.config.frigate_timeout_seconds)
            while True:
                for task, source in ((snap, "snapshot"), (thumb, "thumbnail")):
                    image = self._image_of(task)
                    if image:
                        timing.image_source = source
                        if source == "thumbnail":
                            self.stats["image_thumbnail"] += 1
                            logger.info("Snapshot for %s slow or missing; using the thumbnail", obj.id)
                        return image
                pending = [t for t in tasks if not t.done()]
                remaining = limit - self.clock.now()
                if not pending or remaining <= 0:
                    for task in tasks:
                        if task.done() and not task.cancelled() and task.exception():
                            logger.warning("Image for %s failed: %s", obj.id, task.exception())
                    return None
                await self._wait_any(pending, remaining)
        finally:
            timing.image = self.clock.now() - t0
            leftovers = [t for t in tasks if not t.done()]
            for task in leftovers:
                task.cancel()
            if leftovers:
                await asyncio.gather(*leftovers, return_exceptions=True)

    async def _describe(self, incident: Incident, label: str, rule: LabelRule,
                        obj: TrackedObject | None,
                        timing: Timing | None = None, verify: str = "no",
                        check_path: bool = False) -> AiAnswer | None:
        """One LLM call. With ``verify == "yes"`` it asks for JSON with the
        description plus whether the label is really there (and, with
        ``check_path``, whether a vehicle is just passing on the street);
        returns None when no answer was obtained (fail open)."""
        timing = timing or Timing()
        if not (rule.ai and self.describer and self.frigate and obj is not None):
            timing.llm_outcome = "off"
            return None
        if not getattr(self.notifier, "wants_ai", self.notifier.delivers):
            timing.llm_outcome = "shadow"
            return None  # log-only shadow without call_llm: nobody would see the text
        if await self._allowed(incident):
            timing.llm_outcome = "blocked"
            return None
        # The pass-by question needs the whole frame (street vs driveway).
        image = await self._fetch_image(obj, crop=not check_path, timing=timing)
        if not image:
            timing.llm_outcome = "no_image"
            self._log_no_text(obj.id, "no_image", 0, timing.image)
            return None
        review = self._review_for(incident, obj)
        camera = obj.camera or review.camera
        name = self._name_of(obj if obj.matches(label) else None)
        prompt = build_prompt(rule, label, camera, [name] if name else [],
                              location=self.config.camera(camera).location)
        schema = None
        if verify == "yes":
            candidates = self.config.ai_candidates()
            prompt += verify_instructions(label, subject_for(label, rule.verify_subject),
                                          candidates, ask_path=check_path)
            schema = response_schema(candidates, ask_path=check_path)
        t1 = self.clock.now()
        text = await self._call_llm(obj.id, prompt, image, schema, timing)
        if text is _NO_TEXT:
            return None
        timing.llm = self.clock.now() - t1
        answer = parse_answer(text) if schema else AiAnswer(False, text)
        answer.description = clean_description(answer.description, self.llm_max_chars)
        timing.llm_outcome = "ok" if answer.description or answer.parsed else "empty"
        # Circuit breaker for the alert hold: an answer resets it, an
        # unusable one counts as a failure.
        usable = answer.parsed if schema else bool(answer.description)
        self.ai_failures_in_a_row = 0 if usable else self.ai_failures_in_a_row + 1
        if not answer.description:
            kind = ("empty" if not text else "parse_error" if schema and not answer.parsed
                    else "no_description")
            self._log_no_text(obj.id, kind, timing.llm_attempts, timing.llm)
        return answer

    def _log_no_text(self, object_id: str, kind: str, attempt: int, elapsed: float,
                     detail: str = "") -> None:
        """One WARNING per missing AI description: why, which attempt, how
        long, which model. Never the prompt, image or key."""
        model = getattr(self.describer, "model", None) or type(self.describer).__name__
        logger.warning("AI description for %s missing: kind=%s attempt=%d elapsed=%.1fs "
                       "model=%s%s", object_id, kind, attempt, elapsed, model,
                       f" detail={detail}" if detail else "")

    async def _call_llm(self, object_id: str, prompt: str, image: bytes,
                        schema: dict[str, Any] | None, timing: Timing) -> Any:
        """The model text, or ``_NO_TEXT``. A timeout or a transient error
        (HTTP 429/5xx, network) is retried while time is left; the whole call
        stays within ``ai_timeout_seconds``. A clean answer, even "no", is
        never retried."""
        cfg = self.config
        t0 = self.clock.now()
        deadline = t0 + cfg.ai_timeout_seconds
        attempt = 0
        while True:
            attempt += 1
            timing.llm_attempts = attempt
            self.stats["llm_calls"] += 1
            limit = min(cfg.ai_attempt_timeout_seconds, deadline - self.clock.now())
            try:
                call = (self.describer.describe(prompt, [image], schema=schema) if schema
                        else self.describer.describe(prompt, [image]))
                return await self._timed(call, limit)
            except asyncio.TimeoutError:
                kind, retryable, detail = "timeout", True, f"attempt_limit={limit:.1f}s"
                backoff = 0.0
            except DescriberError as exc:
                kind, retryable, detail = exc.kind, exc.retryable, str(exc)[:200]
                # A rate limit needs a pause; honour Retry-After when given.
                backoff = (exc.retry_after if exc.retry_after is not None
                           else 1.0 if kind == "http_429" else 0.0)
            except Exception as exc:  # noqa: BLE001 - LLM/network
                kind, retryable, detail, backoff = type(exc).__name__, False, str(exc)[:200], 0.0
            elapsed = self.clock.now() - t0
            left = deadline - self.clock.now()
            if (retryable and attempt <= cfg.ai_retries
                    and left - backoff >= cfg.ai_min_retry_seconds):
                self.stats["llm_retries"] = self.stats.get("llm_retries", 0) + 1
                logger.info("AI call for %s failed (kind=%s attempt=%d elapsed=%.1fs); "
                            "retrying in %.1fs with %.1fs left", object_id, kind, attempt,
                            elapsed, backoff, left - backoff)
                if backoff > 0:
                    await self.clock.sleep(backoff)
                continue
            timing.llm = elapsed
            timing.llm_outcome = "timeout" if kind == "timeout" else "error"
            # Counted once per call that produced no text, not per attempt.
            stat = "llm_timeouts" if kind == "timeout" else "llm_errors"
            self.stats[stat] = self.stats.get(stat, 0) + 1
            self.ai_failures_in_a_row += 1
            self._log_no_text(object_id, kind, attempt, elapsed, detail)
            return _NO_TEXT

    def _review_for(self, incident: Incident, obj: TrackedObject | None) -> Review:
        if obj is not None:
            for review in incident.reviews.values():
                if obj.id in review.detections:
                    return review
        return next(iter(incident.reviews.values()))

    def _content(self, incident: Incident, label: str, obj: TrackedObject | None,
                 image: str | None = None) -> AlertContent:
        review = self._review_for(incident, obj)
        zones: list[str] = []
        for r in incident.reviews.values():
            if r.camera == review.camera:
                zones += [z for z in r.zones if z not in zones]
        return AlertContent(
            review_id=review.id,
            key=incident.key,
            camera=review.camera,
            subject=incident.subject or self.config.label_title(label),
            zones=zones,
            start_time=min(r.start_time for r in incident.reviews.values()),
            image_object_id=obj.id if obj else None,
            tag_review_id=incident.tag_review_id or review.id,
            place=incident.place,
            image=image,
        )

    async def _push(self, incident: Incident, label: str, obj: TrackedObject | None,
                    description: str | None, *, passive: bool, reason: str,
                    timing: Timing | None = None, started: float | None = None,
                    ai: dict[str, Any] | None = None, image: str | None = None,
                    **extra: Any) -> None:
        if description:
            incident.description = description
        description = incident.description  # an update keeps the AI text it has
        note = build_alert(self.config, self._content(incident, label, obj, image),
                           now=self.clock.now(), description=description, passive=passive)
        incident.image_object_id = obj.id if obj else None
        incident.pushed_title = note.title
        incident.pushed_reviews.update(incident.reviews)
        self.stats["updates" if passive else "pushes"] += 1
        if passive:
            incident.updates += 1
        timing = timing or Timing()
        review_start = min(r.start_time for r in incident.reviews.values())
        now = self.clock.now()
        timing_dict = timing.as_dict(since_review_start=now - review_start,
                                     since_trigger=now - started if started is not None else None)
        self._record(incident, label, "update" if passive else "push", reason,
                     notification=note, image_object=obj.id if obj else None,
                     described=description is not None, timing=timing_dict,
                     **({"ai": ai} if ai else {}), **extra)
        logger.info("TIMING %s %s tag=%s since_trigger=%s since_review_start=%.2fs "
                    "settle=%.2fs image=%.2fs (%s) llm=%.2fs (%s)",
                    "update" if passive else "push", reason, note.tag,
                    timing_dict["since_trigger"], timing_dict["since_review_start"], timing.wait,
                    timing.image, timing.image_source, timing.llm, timing.llm_outcome)
        await self._retraction_sent(incident)
        await self._send(note)

    @staticmethod
    async def _retraction_sent(incident: Incident) -> None:
        """Wait for a retraction still being sent on this incident's tag, so
        its clear cannot remove the push that follows. Called before a push
        books anything, so a cancellation while waiting leaves no trace."""
        if incident.retracting is not None and not incident.retracting.done():
            await asyncio.shield(incident.retracting)

    async def _send(self, note: Notification) -> None:
        try:
            await self.notifier.send(note)
        except Exception as exc:  # noqa: BLE001
            logger.error("Sending notification %s failed: %s", note.tag, exc)

    # ============================================================ reporting
    def _record(self, incident: Incident, label: str, action: str, reason: str, *,
                objects: list[TrackedObject] | None = None,
                notification: Notification | None = None, **extra: Any) -> None:
        decision: dict[str, Any] = {
            "ts": round(self.clock.now(), 3),
            "incident": incident.id,
            "reviews": list(incident.reviews),
            "key": incident.key,
            "cameras": incident.cameras,
            "label": label,
            "labels": incident.labels,
            "action": action,
            "reason": reason,
            "delivered": bool(self.notifier.delivers),
        }
        if objects is not None:
            decision["objects"] = [f"{o.id}:{o.label}" for o in objects]
        if notification is not None:
            decision.update(title=notification.title, message=notification.message,
                            tag=notification.tag, image=notification.data.get("image"),
                            passive=notification.passive)
        decision.update(extra)
        logger.info("DECISION %s %s key=%s label=%s reason=%s incident=%s",
                    action.upper(), ",".join(incident.cameras), incident.key, label, reason, incident.id)
        ai = extra.get("ai") or {}
        if ai.get("verify") == "yes":
            logger.info("AI %s frigate=%s ai=%s visible=%s mode=%s reason=%r object=%s review=%s",
                        ai.get("action"), ai.get("frigate_label"), ai.get("ai_label"),
                        ai.get("label_visible"), ai.get("mode"), ai.get("ai_reason"),
                        ai.get("object"), ai.get("review"))
        if self.decisions is not None:
            self.decisions.record(decision)

    # ========================================================= housekeeping
    def _prune(self, now: float) -> None:
        keep: list[Incident] = []
        horizon = self.config.merge_window_seconds + INCIDENT_RETENTION_SECONDS
        for incident in self.incidents:
            stale = (
                incident.all_ended
                and not incident.busy()
                and incident.last_end is not None
                and now - incident.last_end > horizon
            )
            if stale:
                for review_id in incident.reviews:
                    self.by_review.pop(review_id, None)
                    self.reviews.pop(review_id, None)
            else:
                keep.append(incident)
        self.incidents = keep
        self.objects = {
            k: o for k, o in self.objects.items()
            if o.end_time is None or now - o.end_time < OBJECT_RETENTION_SECONDS
        }
        self._api_misses = {k: t for k, t in self._api_misses.items() if now - t < 300}
        self.registry.prune(now)

    def export_state(self) -> dict[str, Any]:
        return {
            "version": 1,
            "registry": self.registry.to_dict(),
            "debounce": dict(self.debounce.last),
            "throttle": self.throttle.to_dict(),
        }

    def import_state(self, data: dict[str, Any]) -> None:
        if not data or data.get("version") != 1:
            return
        self.registry.load(data.get("registry", {}))
        self.debounce.last = dict(data.get("debounce", {}))
        self.throttle.load(data.get("throttle", {}))
