"""Retracting an alert (AI veto, pass-by, parked after all) must take back
only that push: a still-valid notification on the same tag is put back, the
throttle does not count it, and a thread joiner is not wiped or silenced."""

from __future__ import annotations

import json

from frigate_event_processor.core.config import EngineConfig

from .helpers import T0, Harness, event, review_data, run

PERSON_BOX = [100.0, 100.0, 200.0, 400.0]
CAR_BOX = [0.0, 0.0, 100.0, 100.0]


def answer(visible: str, seen: str, description: str, path: str | None = None) -> str:
    data = {"description": description, "label_visible": visible, "seen_label": seen,
            "reason": "test"}
    if path is not None:
        data["vehicle_path"] = path
    return json.dumps(data)


CAR_OK = answer("yes", "car", "A grey SUV pulls into the carport.")
NO_PERSON = answer("no", "none", "Only the parked SUV.")
PERSON_OK = answer("yes", "person", "A person walks to the front door.")


def delays(h: Harness, seconds: list[float]) -> None:
    """Per-call model time, in call order; each call gets its answer from
    ``h.llm.responses`` in the order the calls start."""
    llm = h.llm

    async def describe(prompt, images, schema=None):  # type: ignore[no-untyped-def]
        llm.calls.append((prompt, images))
        llm.schemas.append(schema)
        reply = llm.responses.pop(0) if llm.responses else llm.text
        wait = seconds.pop(0) if seconds else 0.0
        if wait:
            await h.clock.sleep(wait)
        return reply
    llm.describe = describe  # type: ignore[assignment]


async def car_then_person(h: Harness, gap: float) -> None:
    await h.obj(event("c1", "carport", "car", start=T0, box=CAR_BOX))
    car = review_data("r1", "carport", start=T0, detections=["c1"], objects=["car"])
    await h.review("new", car)
    await h.wait(gap)
    await h.obj(event("p1", "carport", "person", start=h.now, box=PERSON_BOX))
    both = review_data("r1", "carport", start=T0, detections=["c1", "p1"], objects=["car", "person"])
    await h.review("update", both, car)
    await h.finish()


def test_vetoed_person_puts_the_car_alert_back_instead_of_clearing_it():
    async def scenario():
        h = Harness()
        h.llm.responses = [CAR_OK, NO_PERSON]
        await car_then_person(h, gap=10)
        kinds = [(n.kind, n.title) for n in h.notifier.sent]
        assert kinds == [("alert", "Car on Carport"), ("update", "Car on Carport"),
                         ("alert", "Person on Carport"), ("update", "Car on Carport")]
        assert h.notifier.clears == []
        restored = h.notifier.last
        assert restored.passive and restored.message == "A grey SUV pulls into the carport."
        assert restored.data["push"] == {"interruption-level": "passive", "sound": "none"}
        inc = h.engine.incidents[0]
        assert inc.notified_priority == EngineConfig().rule("car").priority
        assert inc.notified_label == "car" and not inc.person_alerted
        assert [d["action"] for d in h.sink.items].count("retract") == 1
    run(scenario())


def test_vetoed_person_restores_a_car_alert_whose_ai_was_still_running():
    async def scenario():
        h = Harness()
        h.llm.responses = [NO_PERSON]  # the car's check is cancelled by the escalation
        await car_then_person(h, gap=1)
        assert h.notifier.clears == []
        assert [n.title for n in h.notifier.buzzes] == ["Car on Carport", "Person on Carport"]
        assert h.notifier.last.title == "Car on Carport" and h.notifier.last.passive
        assert h.notifier.last.message == "Car detected on Carport."
    run(scenario())


async def walk(h: Harness, gap: float) -> None:
    """Person on the carport, then on the front door ``gap`` s later."""
    await h.obj(event("p1", "carport", "person", start=T0, box=PERSON_BOX))
    await h.review("new", review_data("r1", "carport", start=T0, detections=["p1"],
                                      objects=["person"]))
    await h.wait(gap)
    await h.obj(event("p2", "front_door", "person", start=h.now, box=PERSON_BOX))
    await h.review("new", review_data("r2", "front_door", start=h.now, detections=["p2"],
                                      objects=["person"]))
    await h.finish()


def test_late_veto_does_not_wipe_a_thread_joiners_update():
    """The 17:11 walk: the second camera's person joins the first alert's tag
    while the first person's AI (slow) is still running, then that AI vetoes."""
    async def scenario():
        h = Harness()
        h.llm.responses = [NO_PERSON, PERSON_OK]
        delays(h, [8, 2])  # first check ends at +8, the joiner's at +6
        await walk(h, gap=4)
        assert h.notifier.clears == []
        assert [n.kind for n in h.notifier.sent] == ["alert", "update"]
        assert h.notifier.last.message == "A person walks to the front door."
        assert h.notifier.last.data["tag"] == "frigate-r1"
        assert ("retract", "suppressed_by_ai") in h.sink.actions()
    run(scenario())


def test_joiner_alerts_on_its_own_when_the_thread_alert_was_retracted_meanwhile():
    async def scenario():
        h = Harness()
        h.llm.responses = [NO_PERSON, PERSON_OK]
        delays(h, [3, 6])  # first check vetoes at +3, the joiner's ends at +7
        await walk(h, gap=1)
        assert h.notifier.clears == ["frigate-r1"]
        last = h.notifier.sent[-1]
        assert last.kind == "alert" and not last.passive  # a real person: buzz
        assert last.message == "A person walks to the front door."
        assert last.data["tag"] == "frigate-r2"
    run(scenario())


def test_retracted_pushes_do_not_fill_the_throttle():
    async def scenario():
        h = Harness(EngineConfig.from_dict({"throttle": {"max_per_hour": 2}}))
        passby = answer("yes", "car", "An SUV drives past.", path="passing")
        h.llm.responses = [passby, passby, passby]
        for i in range(3):
            await h.obj(event(f"s{i}", "carport_side", "car", start=h.now,
                              box=[200.0 * i, 0, 200.0 * i + 100, 100]))
            await h.review("new", review_data(f"rs{i}", "carport_side", start=h.now,
                                              detections=[f"s{i}"], objects=["car"]))
            await h.wait(20)
            await h.review("end", review_data(f"rs{i}", "carport_side", start=h.now - 20,
                                              detections=[f"s{i}"], objects=["car"],
                                              end=h.now))
            await h.wait(60)
        assert len(h.notifier.clears) == 3
        assert len(h.engine.throttle.sent.get("carport", [])) == 0
        # A real arrival still alerts.
        h.llm.responses = [CAR_OK]
        await h.obj(event("c9", "carport", "car", start=h.now, box=[600, 300, 800, 500]))
        await h.review("new", review_data("r9", "carport", start=h.now, detections=["c9"],
                                          objects=["car"]))
        await h.finish()
        assert h.notifier.buzzes[-1].data["tag"] == "frigate-r9"
        assert ("suppress", "throttled") not in h.sink.actions()
    run(scenario())


def test_retract_forgets_the_review_and_restores_throttle_and_state():
    async def scenario():
        h = Harness()
        h.llm.responses = [NO_PERSON]
        await h.obj(event("p1", "porch", "person", start=T0, box=PERSON_BOX))
        await h.review("new", review_data("r1", "porch", start=T0, detections=["p1"],
                                          objects=["person"]))
        await h.finish()
        assert h.notifier.clears == ["frigate-r1"]
        assert not h.engine.registry.review_notified("r1")
        assert "p1" not in h.engine.registry.notified
        inc = h.engine.incidents[0]
        assert inc.notified_priority is None and inc.subject is None
    run(scenario())


def test_carrier_logo_sub_label_does_not_skip_the_ai_check():
    async def scenario():
        h = Harness()
        h.llm.responses = [answer("yes", "car", "A USPS van pulls in.")]
        await h.obj(event("c1", "carport", "car", start=T0, box=CAR_BOX, sub_label=["usps", 0.9]))
        await h.review("new", review_data("r1", "carport", start=T0, detections=["c1"],
                                          objects=["car", "usps"], sub_labels=["usps"]))
        await h.finish()
        assert h.engine.stats["ai_skipped_confirmed"] == 0
        assert h.llm.schemas and h.llm.schemas[0] is not None
    run(scenario())


def test_failed_send_is_recorded_and_not_counted_as_shown():
    async def scenario():
        h = Harness()

        async def boom(note):  # type: ignore[no-untyped-def]
            raise RuntimeError("HA down")
        h.notifier.send = boom  # type: ignore[assignment]
        h.llm.responses = [NO_PERSON]
        await h.obj(event("p1", "porch", "person", start=T0, box=PERSON_BOX))
        await h.review("new", review_data("r1", "porch", start=T0, detections=["p1"],
                                          objects=["person"]))
        await h.finish()
        assert h.engine.stats["send_failed"] >= 1
        assert ("send_failed", "alert") in h.sink.actions()
        # Nothing reached the phone, so the veto has nothing to clear.
        assert h.engine.tag_history.get("frigate-r1", []) == []
    run(scenario())


def drifting(h: Harness) -> None:
    """Like a real clock: every now() call returns a slightly later time."""
    import itertools

    ticks = itertools.count()
    virtual = h.clock.now
    h.clock.now = lambda: virtual() + next(ticks) * 1e-6  # type: ignore[method-assign]


def test_throttle_undo_holds_when_the_clock_moves_between_calls():
    async def scenario():
        h = Harness(EngineConfig.from_dict({"throttle": {"max_per_hour": 2}}))
        drifting(h)
        passby = answer("yes", "car", "An SUV drives past.", path="passing")
        h.llm.responses = [passby, passby, passby]
        for i in range(3):
            await h.obj(event(f"s{i}", "carport_side", "car", start=h.now,
                              box=[200.0 * i, 0, 200.0 * i + 100, 100]))
            await h.review("new", review_data(f"rs{i}", "carport_side", start=h.now,
                                              detections=[f"s{i}"], objects=["car"]))
            await h.wait(20)
            await h.review("end", review_data(f"rs{i}", "carport_side", start=h.now - 20,
                                              detections=[f"s{i}"], objects=["car"],
                                              end=h.now))
            await h.wait(60)
        assert len(h.notifier.clears) == 3
        assert len(h.engine.throttle.sent.get("carport", [])) == 0
        h.llm.responses = [CAR_OK]
        await h.obj(event("c9", "carport", "car", start=h.now, box=[600, 300, 800, 500]))
        await h.review("new", review_data("r9", "carport", start=h.now, detections=["c9"],
                                          objects=["car"]))
        await h.finish()
        assert h.notifier.buzzes[-1].data["tag"] == "frigate-r9"
        assert len(h.engine.throttle.sent["carport"]) == 1
    run(scenario())


def test_restore_holds_when_the_clock_moves_between_calls():
    async def scenario():
        h = Harness()
        drifting(h)
        h.llm.responses = [CAR_OK, NO_PERSON]
        await car_then_person(h, gap=10)
        assert h.notifier.clears == []
        assert h.notifier.last.title == "Car on Carport" and h.notifier.last.passive
        assert len(h.engine.throttle.sent["carport"]) == 1  # the car only
    run(scenario())
