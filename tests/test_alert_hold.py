"""The first alert waits up to alert_budget_seconds (5 s) for the AI.

In time: a veto sends nothing at all, an approval sends one alert with the
AI text. Too late: the alert goes out at 5 s with what is ready, the AI text
follows as a silent update, and a late veto retracts. No wait without AI.
"""

from __future__ import annotations

import dataclasses
import json

from frigate_event_processor.core.config import EngineConfig
from frigate_event_processor.core.ports import DescriberError

from .helpers import T0, Harness, event, review_data, run

PERSON_BOX = [100.0, 100.0, 200.0, 400.0]
CAR_BOX = [0.0, 0.0, 100.0, 100.0]
PARKED = [500.0, 300.0, 900.0, 600.0]


def verdict(visible: str, seen: str, description: str) -> str:
    return json.dumps({"description": description, "label_visible": visible,
                       "seen_label": seen, "reason": "r"})


def held(**kw) -> Harness:
    return Harness(EngineConfig(frigate_public_url="https://frigate.dibbleapps.com",
                                ha_public_url="https://ha.dibbleapps.com", **kw), hold=None)


async def person(h: Harness) -> None:
    await h.obj(event("p1", "porch", "person", start=T0, box=PERSON_BOX))
    await h.review("new", review_data("r1", "porch", start=T0, detections=["p1"],
                                      objects=["person"]))


async def car(h: Harness, box=CAR_BOX, **kw) -> None:
    await h.obj(event("c1", "carport", "car", start=T0, box=box, **kw))
    await h.review("new", review_data("r1", "carport", start=T0, detections=["c1"],
                                      objects=["car"]))


def pushes(h: Harness) -> list[dict]:
    return [d for d in h.sink.items if d["action"] in ("push", "update")]


def test_default_budget_is_five_seconds():
    assert EngineConfig().alert_budget_seconds == 5.0
    assert EngineConfig.from_dict({"alert_budget_seconds": 0}).alert_budget_seconds == 0.0


def test_ai_approval_in_time_sends_one_alert_with_the_ai_text():
    async def scenario():
        h = held()
        h.llm.delay = 1.0
        h.llm.text = verdict("yes", "person", "A courier walks up to the door.")
        await person(h)
        assert h.notifier.sent == []  # held for the AI
        await h.wait(1.0)
        assert [n.kind for n in h.notifier.sent] == ["alert"]
        note = h.notifier.sent[0]
        assert not note.passive and note.message == "A courier walks up to the door."
        await h.finish()
        assert [n.kind for n in h.notifier.sent] == ["alert"]  # no follow-up update
        rec = pushes(h)[0]
        assert rec["reason"] == "alert" and rec["timing"]["since_trigger"] == 1.0
        assert rec["timing"]["llm_outcome"] == "ok"
        assert h.engine.stats["alerts_held"] == 1
    run(scenario())


def test_car_alert_carries_the_settled_snapshot_and_text():
    async def scenario():
        h = held()
        h.llm.delay = 1.0
        h.llm.text = verdict("yes", "car", "A red car pulls in.")
        await car(h)
        await h.finish()
        [note] = h.notifier.sent
        assert note.kind == "alert" and note.message == "A red car pulls in."
        assert "/snapshot.jpg" in note.data["image"]
        assert pushes(h)[0]["timing"]["since_trigger"] == 3.0  # 2 s settle + 1 s AI
    run(scenario())


def test_ai_veto_in_time_sends_nothing():
    async def scenario():
        h = held()
        h.llm.delay = 1.0
        h.llm.text = verdict("no", "none", "Leaves blowing.")
        await person(h)
        await h.finish()
        assert h.notifier.sent == []  # no alert, no withdraw, no clear
        assert h.engine.stats["retracted"] == 0
        assert ("suppress", "suppressed_by_ai") in h.sink.actions()
    run(scenario())


def test_parked_car_found_during_the_hold_sends_nothing():
    async def scenario():
        h = held()
        await h.obj(event("c1", "carport", "car", start=T0, box=PARKED, kind="new"))
        await h.review("new", review_data("r1", "carport", start=T0, detections=["c1"],
                                          objects=["car"]))
        await h.obj(event("c1", "carport", "car", start=T0, box=[502, 301, 899, 601],
                          stationary=True))
        await h.finish()
        assert h.notifier.sent == []
        assert h.sink.actions() == [("suppress", "stationary")]
        assert h.llm.calls == []
    run(scenario())


def test_slow_ai_alerts_at_the_budget_then_updates_silently():
    async def scenario():
        h = held()
        h.llm.delay = 10.0
        h.llm.text = verdict("yes", "person", "A person waits at the door.")
        await person(h)
        await h.wait(4.9)
        assert h.notifier.sent == []
        await h.wait(0.1)
        assert [n.kind for n in h.notifier.sent] == ["alert"]
        assert h.notifier.sent[0].message == "Person detected on Porch."
        await h.finish()
        assert [n.kind for n in h.notifier.sent] == ["alert", "update"]
        update = h.notifier.sent[1]
        assert update.passive and update.message == "A person waits at the door."
        assert update.tag == h.notifier.sent[0].tag
        assert [d["timing"]["since_trigger"] for d in pushes(h)] == [5.0, 10.0]
        assert h.engine.stats["alerts_hold_expired"] == 1
    run(scenario())


def test_late_veto_still_retracts():
    async def scenario():
        h = held()
        h.llm.delay = 8.0
        h.llm.text = verdict("no", "none", "Leaves blowing.")
        await person(h)
        await h.finish()
        assert [n.kind for n in h.notifier.sent] == ["alert", "withdraw", "clear"]
    run(scenario())


def test_late_path_keeps_the_retry_and_20s_total():
    async def scenario():
        h = held()
        h.llm.model = "m"
        calls = []
        orig = h.llm.describe

        async def describe(prompt, images, schema=None):
            calls.append(h.now)
            if len(calls) == 1:
                await h.clock.sleep(30)  # first attempt times out at 12 s
            return await orig(prompt, images, schema)
        h.llm.describe = describe
        h.llm.text = verdict("yes", "person", "A person at the door.")
        await person(h)
        await h.finish()
        assert [n.kind for n in h.notifier.sent] == ["alert", "update"]
        assert calls == [T0, T0 + 12.0]
        assert [d["timing"]["since_trigger"] for d in pushes(h)] == [5.0, 12.0]
        assert h.notifier.sent[1].message == "A person at the door."
    run(scenario())


def test_failing_ai_does_not_hold_the_alert():
    async def scenario():
        h = held()
        orig_calls = h.llm.calls

        async def describe(prompt, images, schema=None):
            orig_calls.append((prompt, images))
            raise DescriberError("http_401", retryable=False)
        h.llm.describe = describe
        await person(h)
        assert [n.kind for n in h.notifier.sent] == ["alert"]  # at once
        assert h.notifier.sent[0].message == "Person detected on Porch."
        await h.finish()
        assert [n.kind for n in h.notifier.sent] == ["alert"]
    run(scenario())


def test_no_hold_when_the_ai_is_off_for_the_label():
    async def scenario():
        h = Harness(EngineConfig.from_dict({"labels": {"person": {"ai": False}}}), hold=None)
        await person(h)
        assert h.notifier.sent[0].kind == "alert" and pushes(h)[0]["timing"]["since_trigger"] == 0
        assert h.llm.calls == []
    run(scenario())


def test_no_hold_without_a_describer():
    async def scenario():
        h = held()
        h.engine.describer = None
        await person(h)
        assert h.notifier.sent[0].kind == "alert" and pushes(h)[0]["timing"]["since_trigger"] == 0
    run(scenario())


def test_zero_budget_alerts_at_once_as_before():
    async def scenario():
        h = held(alert_budget_seconds=0)
        h.llm.delay = 1.0
        h.llm.text = verdict("no", "none", "Leaves blowing.")
        await person(h)
        assert [n.kind for n in h.notifier.sent] == ["alert"]
        await h.finish()
        assert [n.kind for n in h.notifier.sent] == ["alert", "withdraw", "clear"]
    run(scenario())


def test_person_escalating_a_held_car_sends_only_the_person_alert():
    async def scenario():
        h = held()
        h.llm.delay = 1.0
        h.llm.responses = [verdict("yes", "person", "A person walks in.")]
        h.llm.text = verdict("yes", "car", "A car.")
        await h.obj(event("c1", "carport", "car", start=T0, box=CAR_BOX))
        r1 = review_data("r1", "carport", start=T0, detections=["c1"], objects=["car"])
        await h.review("new", r1)
        await h.wait(1.0)  # car still settling, nothing sent
        assert h.notifier.sent == []
        await h.obj(event("p1", "carport", "person", start=h.now, box=PERSON_BOX))
        r2 = review_data("r1", "carport", start=T0, detections=["c1", "p1"],
                         objects=["car", "person"])
        await h.review("update", r2, r1)
        await h.finish()
        buzzes = h.notifier.buzzes
        assert len(buzzes) == 1 and buzzes[0].title.startswith("Person")
        # The cancelled car flow stopped: it never reached its own AI call.
        assert len(h.llm.calls) == 1 and "reported: person" in h.llm.calls[0][0]
    run(scenario())


def test_paused_during_the_hold_sends_nothing():
    async def scenario():
        h = held()
        h.llm.delay = 1.0
        h.llm.text = verdict("yes", "person", "A person.")
        await person(h)
        h.home.enabled = False
        await h.finish()
        assert h.notifier.sent == []
    run(scenario())


def test_alerts_stop_waiting_while_the_ai_keeps_failing():
    async def scenario():
        h = held()
        state = {"fail": True}
        orig = h.llm.describe

        async def describe(prompt, images, schema=None):
            if state["fail"]:
                h.llm.calls.append((prompt, images))
                await h.clock.sleep(30)  # hangs: every attempt times out
            return await orig(prompt, images, schema)
        h.llm.describe = describe
        h.llm.text = verdict("yes", "person", "A person.")
        for i in range(4):
            if i == 3:
                state["fail"] = False
            start = h.now
            await h.obj(event(f"p{i}", "porch", "person", start=start,
                              box=[100.0 + 300 * i, 100.0, 200.0 + 300 * i, 400.0]))
            await h.review("new", review_data(f"r{i}", "porch", start=start,
                                              detections=[f"p{i}"], objects=["person"]))
            await h.review("end", review_data(f"r{i}", "porch", start=start, end=start + 1,
                                              detections=[f"p{i}"], objects=["person"]))
            await h.wait(400)
        alerts = [d["timing"]["since_trigger"] for d in h.sink.items
                  if d["action"] == "push" and d["reason"] == "alert"]
        # The first held alert runs out at 5 s (expired hold + the call's
        # final timeout = 2 failures); then alerts go out at once, and a
        # successful call resets the count.
        assert alerts == [5.0, 0.0, 0.0, 0.0]
        assert h.engine.ai_failures_in_a_row == 0
    run(scenario())


def test_unparsable_answers_trip_the_breaker_too():
    async def scenario():
        h = held()
        h.llm.text = "not json at all"
        for i in range(3):
            start = h.now
            await h.obj(event(f"p{i}", "porch", "person", start=start,
                              box=[100.0 + 300 * i, 100.0, 200.0 + 300 * i, 400.0]))
            await h.review("new", review_data(f"r{i}", "porch", start=start,
                                              detections=[f"p{i}"], objects=["person"]))
            await h.review("end", review_data(f"r{i}", "porch", start=start, end=start + 1,
                                              detections=[f"p{i}"], objects=["person"]))
            await h.wait(400)
        assert h.engine.ai_failures_in_a_row == 3
        assert h.engine.stats["alerts_held"] == 2  # the third alert no longer waits
    run(scenario())


def test_pause_during_an_expired_hold_sends_nothing():
    async def scenario():
        h = held()
        h.llm.delay = 10.0
        h.llm.text = verdict("yes", "person", "A person.")
        await person(h)
        await h.wait(2.0)
        h.home.enabled = False
        await h.finish()
        assert h.notifier.sent == []
    run(scenario())


def test_held_car_alerts_after_all_when_the_person_that_cancelled_it_is_vetoed():
    async def scenario():
        h = held()
        h.llm.delay = 1.0
        # 1st call: the person check (car's own call was cancelled before it
        # started: the car was still settling); 2nd: the car, approved.
        h.llm.responses = [verdict("no", "none", "Only a shadow."),
                           verdict("yes", "car", "A red car pulls in.")]
        await h.obj(event("c1", "carport", "car", start=T0, box=CAR_BOX))
        r1 = review_data("r1", "carport", start=T0, detections=["c1"], objects=["car"])
        await h.review("new", r1)
        await h.wait(1.0)
        await h.obj(event("p1", "carport", "person", start=h.now, box=PERSON_BOX))
        r2 = review_data("r1", "carport", start=T0, detections=["c1", "p1"],
                         objects=["car", "person"])
        await h.review("update", r2, r1)
        await h.finish()
        buzzes = h.notifier.buzzes
        assert len(buzzes) == 1 and buzzes[0].title == "Car on Carport"
        assert buzzes[0].message == "A red car pulls in."
        assert ("suppress", "suppressed_by_ai") in h.sink.actions()
        assert len(h.llm.calls) == 2  # the person check, then the car's own
    run(scenario())


async def car_then_person(h: Harness, **person_kw) -> None:
    await h.obj(event("c1", "carport", "car", start=T0, box=CAR_BOX))
    r1 = review_data("r1", "carport", start=T0, detections=["c1"], objects=["car"])
    await h.review("new", r1)
    await h.wait(1.0)  # the car is held, still settling
    await h.obj(event("p1", "carport", "person", start=h.now, box=PERSON_BOX, **person_kw))
    r2 = review_data("r1", "carport", start=T0, detections=["c1", "p1"],
                     objects=["car", "person"])
    await h.review("update", r2, r1)


def test_resumed_car_is_held_as_a_fresh_alert_not_a_recheck():
    async def scenario():
        h = held()
        answers = [(1.0, verdict("no", "none", "Only a shadow.")),
                   (10.0, verdict("yes", "car", "A red car pulls in."))]

        async def describe(prompt, images, schema=None):
            h.llm.calls.append((prompt, images))
            delay, text = answers.pop(0)
            await h.clock.sleep(delay)
            return text
        h.llm.describe = describe
        await car_then_person(h)
        await h.finish()
        alerts = [d for d in h.sink.items if d["action"] == "push" and d["reason"] == "alert"]
        # The person veto must not turn the car into a re-check that waits
        # out the whole AI timeout: it alerts at its own 5 s budget...
        assert len(alerts) == 1 and alerts[0]["timing"]["since_trigger"] == 5.0
        assert len(h.notifier.buzzes) == 1 and h.notifier.buzzes[0].title == "Car on Carport"
        # ...and the late AI text follows silently.
        assert h.notifier.sent[-1].message == "A red car pulls in."
    run(scenario())


def test_held_car_alerts_when_the_person_that_cancelled_it_is_gated():
    async def scenario():
        h = held()
        h.llm.delay = 1.0
        h.llm.text = verdict("yes", "car", "A red car pulls in.")
        h.config.labels["person"] = dataclasses.replace(h.config.labels["person"],
                                                        debounce_seconds=60)
        h.engine.debounce.record("carport", "person", T0)  # a person pushed here just now
        await car_then_person(h)
        await h.finish()
        assert ("suppress", "debounce") in h.sink.actions()
        buzzes = h.notifier.buzzes
        assert len(buzzes) == 1 and buzzes[0].title == "Car on Carport", h.sink.actions()
        assert buzzes[0].message == "A red car pulls in."
    run(scenario())


def test_escalation_between_hold_expiry_and_the_alert_keeps_the_car():
    async def scenario():
        h = held()
        # The car's first call is slow (its hold runs out at 5 s), the
        # person check vetoes in 1 s, the resumed car is approved in 1 s.
        answers = [(10.0, verdict("yes", "car", "A red car pulls in.")),
                   (1.0, verdict("no", "none", "Only a shadow.")),
                   (1.0, verdict("yes", "car", "A red car pulls in."))]

        async def describe(prompt, images, schema=None):
            h.llm.calls.append((prompt, images))
            delay, text = answers.pop(0)
            await h.clock.sleep(delay)
            return text
        h.llm.describe = describe
        orig = h.engine._retraction_sent
        gaps = []

        async def slow_retraction_sent(incident):
            if not gaps:  # the first alert stalls just before it is committed
                gaps.append(h.now)
                await h.clock.sleep(1.0)
            await orig(incident)
        h.engine._retraction_sent = slow_retraction_sent
        await h.obj(event("c1", "carport", "car", start=T0, box=CAR_BOX))
        r1 = review_data("r1", "carport", start=T0, detections=["c1"], objects=["car"])
        await h.review("new", r1)
        await h.wait(5.5)  # expired, the car's alert is not committed yet
        assert gaps and h.notifier.sent == []
        await h.obj(event("p1", "carport", "person", start=h.now, box=PERSON_BOX))
        r2 = review_data("r1", "carport", start=T0, detections=["c1", "p1"],
                         objects=["car", "person"])
        await h.review("update", r2, r1)
        await h.finish()
        buzzes = h.notifier.buzzes
        assert ("suppress", "suppressed_by_ai") in h.sink.actions()
        assert len(buzzes) == 1 and buzzes[0].title == "Car on Carport", h.sink.actions()
        assert buzzes[0].message == "A red car pulls in."
    run(scenario())


def test_resumed_car_cancelled_again_before_its_hold_still_alerts():
    async def scenario():
        h = held()
        h.llm.delay = 1.0
        h.llm.text = verdict("yes", "car", "A red car pulls in.")
        h.config.labels["person"] = dataclasses.replace(h.config.labels["person"],
                                                        debounce_seconds=60)
        h.engine.debounce.record("carport", "person", T0)
        await car_then_person(h)
        # Straight after the car resumes, a new person id re-triggers the
        # (still debounced) person, which cancels the car once more.
        await h.obj(event("p2", "carport", "person", start=h.now, box=PARKED))
        r2 = review_data("r1", "carport", start=T0, detections=["c1", "p1"],
                         objects=["car", "person"])
        r3 = review_data("r1", "carport", start=T0, detections=["c1", "p1", "p2"],
                         objects=["car", "person"])
        await h.review("update", r3, r2)
        await h.finish()
        assert h.sink.actions().count(("suppress", "debounce")) >= 2, h.sink.actions()
        buzzes = h.notifier.buzzes
        assert len(buzzes) == 1 and buzzes[0].title == "Car on Carport", h.sink.actions()
    run(scenario())
