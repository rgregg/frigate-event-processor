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
* one alerting push per incident and priority, with the AI text already in
  it, within ``alert_budget_seconds`` (default 5 s) of the trigger: settle
  for the label's ``settle_seconds`` (person 0, others 2 s) for a better
  snapshot, fetch it, call the LLM with whatever budget is left. If the
  budget runs out the push goes without text and no follow-up is sent;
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
from .models import Review, ReviewMessage, TrackedObject
from .notification import (AlertContent, Notification, build_alert,
                           build_throttle_notice, select_object)
from .ports import Clock, DecisionSink, Describer, Frigate, HomeState, Notifier
from .prompts import build_prompt, clean_description

logger = logging.getLogger(__name__)

# Ended incidents are forgotten this long after their merge window closes.
INCIDENT_RETENTION_SECONDS = 120.0
# A notified incident stops absorbing new reviews after this long, so a busy
# camera group cannot hide a genuinely new event forever.
INCIDENT_MAX_SECONDS = 300.0
OBJECT_RETENTION_SECONDS = 3600.0
API_TIMEOUT_SECONDS = 5.0
AI_SUPPRESSIONS = ("suppressed_by_ai", "ai_relabel_silent")
# Silent refreshes of one notification when later reviews/cameras join it.
MAX_FOLD_UPDATES = 3


@dataclass
class Decision:
    push: bool
    reason: str
    novel_ids: set[str] = field(default_factory=set)


@dataclass
class Timing:
    """Where the time went for one push (seconds); logged and recorded so a
    shadow run shows real latency."""

    budget: float = 0.0
    wait: float = 0.0
    image: float = 0.0
    llm: float = 0.0
    # ok|timeout|no_budget|error|empty|no_image|off|shadow|blocked|skipped
    llm_outcome: str = "skipped"

    def as_dict(self, since_review_start: float, since_trigger: float | None) -> dict[str, Any]:
        return {"budget": self.budget, "wait": round(self.wait, 3),
                "image": round(self.image, 3), "llm": round(self.llm, 3),
                "llm_outcome": self.llm_outcome,
                "since_trigger": round(since_trigger, 3) if since_trigger is not None else None,
                "since_review_start": round(since_review_start, 3)}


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
    # (frigate_label, ai_label) when the AI relabelled the pushed alert.
    display_relabel: tuple[str, str] | None = None
    ai_rechecks_left: int | None = None
    ai_checked_scores: dict[str, float] = field(default_factory=dict)
    fold_pending: bool = False
    task: asyncio.Task | None = None
    task_priority: int | None = None
    changed: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def all_ended(self) -> bool:
        return all(r.ended for r in self.reviews.values())

    def is_open(self, now: float, merge_window: float) -> bool:
        if not self.all_ended:
            return True
        return self.last_end is not None and now - self.last_end <= merge_window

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
        self.stats: dict[str, int] = {
            "pushes": 0, "updates": 0, "suppressed": 0, "llm_calls": 0,
            # AI verification: answers judged, and what they led to
            "ai_checked": 0, "ai_suppress": 0, "ai_relabel": 0,
            "ai_would_suppress": 0, "ai_would_relabel": 0,
            "ai_failed_open": 0, "ai_skipped_confirmed": 0, "ai_rechecks": 0,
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
                    best = max(self.config.rule(l).priority for l in labels)
                    incident.notified_priority = incident.decided_priority = best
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
        # of its objects now moves away (departure, new activity).
        for incident in self.incidents:
            if (
                incident.last_suppression in ("duplicate", "stationary")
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
                        data = await asyncio.wait_for(self.frigate.get_event(det), API_TIMEOUT_SECONDS)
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
    async def _allowed(self, key: str) -> str | None:
        """Live pause/silence check; returns the blocking reason or None."""
        if not await self.home.notifications_enabled():
            return "paused"
        if await self.home.silenced_until(key) > self.clock.now():
            return "silenced"
        return None

    async def _gate(self, incident: Incident, label: str, rule: LabelRule,
                    label_objects: list[TrackedObject]) -> Decision:
        now = self.clock.now()
        blocked = await self._allowed(incident.key)
        if blocked:
            return Decision(False, blocked)

        verdicts: dict[str, Verdict] = {o.id: self.registry.verdict(o, rule) for o in label_objects}
        novel = {oid for oid, v in verdicts.items() if v.novel}
        if label_objects and not novel:
            reasons = {v.reason for v in verdicts.values()}
            return Decision(False, "stationary" if "stationary" in reasons else "duplicate")

        if self.debounce.blocked(incident.key, label, rule.debounce_seconds, now):
            return Decision(False, "debounce")

        if rule.throttle and self.throttle.over_limit(incident.key, now):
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
                for t in (waiter, sleeper):
                    if not t.done():
                        t.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await t

    async def _process(self, incident: Incident, label: str) -> None:
        rule = self.config.rule(label)
        start = self.clock.now()  # the engine decided to alert: budget starts
        deadline = start + self.config.alert_budget_seconds
        timing = Timing(budget=self.config.alert_budget_seconds)
        try:
            if rule.settle_seconds > 0:
                await self._wait_settled(incident, min(deadline, start + rule.settle_seconds))
            timing.wait = self.clock.now() - start

            objects = await self._resolve_objects(incident)
            label_objects = [o for o in objects if o.matches(label)]
            decision = await self._gate(incident, label, rule, label_objects)
            incident.decided_priority = max(incident.decided_priority or 0, rule.priority)
            if not decision.push:
                incident.last_suppression = decision.reason
                self.stats["suppressed"] += 1
                self._record(incident, label, "suppress", decision.reason, objects=objects)
                return

            chosen = select_object(objects, label, self._priority, decision.novel_ids)
            verify = self._should_verify(incident, label, rule, chosen)
            answer = await self._describe(incident, label, rule, chosen, deadline=deadline,
                                          timing=timing, verify=verify)
            description = answer.description if answer else None

            # ---- AI verification: suppress / relabel / fail open
            push_label, push_rule = label, rule
            ai = self._judge(incident, label, chosen, verify, answer)
            if ai is not None and ai.get("applied"):
                if ai["action"] == "suppress" or (ai["action"] == "relabel" and ai.get("silent")):
                    self._ai_suppress(incident, label, objects, label_objects, ai)
                    return
                if ai["action"] == "relabel":
                    push_label = ai["ai_label"]
                    push_rule = self.config.rule(push_label)
                    redo = await self._gate(incident, push_label, push_rule, label_objects)
                    if not redo.push:
                        incident.last_suppression = redo.reason
                        self.stats["suppressed"] += 1
                        self._record(incident, push_label, "suppress", redo.reason,
                                     objects=objects, ai=ai)
                        return
                    decision = redo

            late = await self._allowed(incident.key)
            if late:
                incident.last_suppression = late
                self._record(incident, label, "suppress", late, objects=objects, ai=ai)
                return

            # ---- commit: this push happens
            incident.last_suppression = None
            now = self.clock.now()
            self.debounce.record(incident.key, push_label, now)
            if push_rule.throttle:
                self.throttle.record(incident.key, now)
            for obj in label_objects:
                if obj.id in decision.novel_ids:
                    self.registry.mark_notified(obj, now)
            for review_id in incident.reviews:
                self.registry.mark_review(review_id, now)
            incident.notified_priority = push_rule.priority
            incident.notified_label = label  # objects are still matched by Frigate's label
            incident.display_relabel = (label, push_label) if push_label != label else None
            if incident.tag_review_id is None:
                incident.tag_review_id = self._review_for(incident, chosen).id
                incident.first_push_at = now
            await self._push(incident, label, chosen, description, passive=False,
                             reason="alert", timing=timing, started=start, ai=ai)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - one bad event must not kill the engine
            logger.exception("Processing incident %s failed", incident.id)
        finally:
            # Reviews that joined after this flow's send get folded in.
            asyncio.get_running_loop().call_soon(self._maybe_fold, incident)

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
               verify: str, answer: AiAnswer | None) -> dict[str, Any] | None:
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
        verdict = judge(answer, label, self.config.ai_candidates())
        info.update(action=verdict.action, why=verdict.reason, label_visible=answer.visible,
                    ai_label=answer.seen_label, ai_reason=answer.reason)
        if verdict.action == "fail_open":
            self.stats["ai_failed_open"] += 1
            return info
        if verdict.action == "keep":
            return info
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
                     label_objects: list[TrackedObject], ai: dict[str, Any]) -> None:
        """Not pushed, but not used up either: a new object or a better
        snapshot may trigger a bounded re-check."""
        reason = "suppressed_by_ai" if ai["action"] == "suppress" else "ai_relabel_silent"
        incident.last_suppression = reason
        if incident.ai_rechecks_left is None:
            incident.ai_rechecks_left = self.config.ai_verify.rechecks
        incident.ai_checked_scores = {o.id: o.top_score for o in label_objects}
        self.stats["suppressed"] += 1
        self._record(incident, label, "suppress", reason, objects=objects, ai=ai)

    async def _fold(self, incident: Incident) -> None:
        """A review/camera joined an incident that already pushed: refresh the
        same notification silently (same tag, passive), no second alert and
        no new LLM call; the existing description is kept."""
        try:
            label = incident.notified_label
            if label is None or incident.busy():
                return
            if await self._allowed(incident.key):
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
            for t in (work, timer):
                if not t.done():
                    t.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await t
        if work.cancelled() or not work.done():
            raise asyncio.TimeoutError
        return work.result()

    async def _describe(self, incident: Incident, label: str, rule: LabelRule,
                        obj: TrackedObject | None, deadline: float,
                        timing: Timing | None = None, verify: str = "no") -> AiAnswer | None:
        """One LLM call. With ``verify == "yes"`` it asks for JSON with the
        description plus whether the label is really there; returns None when
        no answer was obtained (fail open)."""
        timing = timing or Timing()
        if not (rule.ai and self.describer and self.frigate and obj is not None):
            timing.llm_outcome = "off"
            return None
        if not getattr(self.notifier, "wants_ai", self.notifier.delivers):
            timing.llm_outcome = "shadow"
            return None  # log-only shadow without call_llm: nobody would see the text
        if await self._allowed(incident.key):
            timing.llm_outcome = "blocked"
            return None
        t0 = self.clock.now()
        if deadline - t0 <= 0:
            timing.llm_outcome = "no_budget"
            return None
        try:
            image = await self._timed(self.frigate.get_snapshot(obj.id),
                                      min(API_TIMEOUT_SECONDS, deadline - t0))
        except Exception as exc:  # noqa: BLE001 - network
            timing.image = self.clock.now() - t0
            timing.llm_outcome = "no_image"
            logger.warning("Snapshot for %s failed: %s", obj.id, exc)
            return None
        timing.image = self.clock.now() - t0
        if not image:
            timing.llm_outcome = "no_image"
            return None
        review = self._review_for(incident, obj)
        prompt = build_prompt(rule, label, obj.camera or review.camera, review.sub_labels)
        schema = None
        if verify == "yes":
            candidates = self.config.ai_candidates()
            prompt += verify_instructions(label, subject_for(label, rule.verify_subject), candidates)
            schema = response_schema(candidates)
        self.stats["llm_calls"] += 1
        t1 = self.clock.now()
        timeout = deadline - t1  # the LLM gets whatever budget is left
        if timeout <= 0:
            timing.llm_outcome = "no_budget"
            return None
        try:
            call = (self.describer.describe(prompt, [image], schema=schema) if schema
                    else self.describer.describe(prompt, [image]))
            text = await self._timed(call, timeout)
        except asyncio.TimeoutError:
            timing.llm = self.clock.now() - t1
            timing.llm_outcome = "timeout"
            self.stats["llm_timeouts"] = self.stats.get("llm_timeouts", 0) + 1
            logger.warning("AI description for %s ran out of budget after %.1fs; sending without it",
                           obj.id, timeout)
            return None
        except Exception as exc:  # noqa: BLE001 - LLM/network
            timing.llm = self.clock.now() - t1
            timing.llm_outcome = "error"
            logger.warning("AI description for %s failed: %s", obj.id, exc)
            return None
        timing.llm = self.clock.now() - t1
        answer = parse_answer(text) if schema else AiAnswer(False, text)
        answer.description = clean_description(answer.description, self.llm_max_chars)
        timing.llm_outcome = "ok" if answer.description or answer.parsed else "empty"
        return answer

    def _review_for(self, incident: Incident, obj: TrackedObject | None) -> Review:
        if obj is not None:
            for review in incident.reviews.values():
                if obj.id in review.detections:
                    return review
        return next(iter(incident.reviews.values()))

    def _content(self, incident: Incident, label: str, obj: TrackedObject | None) -> AlertContent:
        review = self._review_for(incident, obj)
        labels = [l for l in incident.labels if self.config.rule(l).notify] or incident.labels
        if incident.display_relabel:
            frigate_label, ai_label = incident.display_relabel
            labels = [ai_label] + [l for l in labels if l not in (frigate_label, ai_label)]
        sub_labels: list[str] = []
        zones: list[str] = []
        for r in incident.reviews.values():
            sub_labels += [s for s in r.sub_labels if s not in sub_labels]
            if r.camera == review.camera:
                zones += [z for z in r.zones if z not in zones]
        return AlertContent(
            review_id=review.id,
            key=incident.key,
            camera=review.camera,
            labels=labels,
            sub_labels=sub_labels,
            zones=zones,
            start_time=min(r.start_time for r in incident.reviews.values()),
            image_object_id=obj.id if obj else None,
            tag_review_id=incident.tag_review_id or review.id,
        )

    async def _push(self, incident: Incident, label: str, obj: TrackedObject | None,
                    description: str | None, *, passive: bool, reason: str,
                    timing: Timing | None = None, started: float | None = None,
                    ai: dict[str, Any] | None = None) -> None:
        note = build_alert(self.config, self._content(incident, label, obj),
                           now=self.clock.now(), description=description, passive=passive)
        incident.image_object_id = obj.id if obj else None
        incident.pushed_reviews.update(incident.reviews)
        if description:
            incident.description = description
        self.stats["updates" if passive else "pushes"] += 1
        timing = timing or Timing()
        review_start = min(r.start_time for r in incident.reviews.values())
        now = self.clock.now()
        timing_dict = timing.as_dict(since_review_start=now - review_start,
                                     since_trigger=now - started if started is not None else None)
        self._record(incident, label, "update" if passive else "push", reason,
                     notification=note, image_object=obj.id if obj else None,
                     described=description is not None, timing=timing_dict,
                     **({"ai": ai} if ai else {}))
        logger.info("TIMING %s %s tag=%s since_trigger=%s since_review_start=%.2fs "
                    "settle=%.2fs image=%.2fs llm=%.2fs (%s) budget=%.1fs",
                    "update" if passive else "push", reason, note.tag,
                    timing_dict["since_trigger"], timing_dict["since_review_start"], timing.wait,
                    timing.image, timing.llm, timing.llm_outcome, timing.budget)
        await self._send(note)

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
