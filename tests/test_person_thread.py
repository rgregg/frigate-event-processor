"""House-wide person thread: one person walking across camera groups gives
one alert. Sequences replay the 2026-12-09 shadow log (review ids carry the
review start time; times below are UTC)."""

from __future__ import annotations

from frigate_event_processor.core.config import EngineConfig

from .helpers import Harness, event, review_data, run

PERSON_BOX = [100.0, 100.0, 200.0, 400.0]
REVIEW_SECONDS = 30.0  # assumed review length (ends are not in the log)


def alerts(h: Harness) -> list[str]:
    return [n.title for n in h.notifier.alerts if not n.passive]


async def replay(h: Harness, steps: list[tuple], base: float) -> None:
    """steps: (start_epoch, camera, label, review_id) for a new review, or
    (epoch, camera, "+person", review_id) for a person joining that review.
    Epochs are shifted so the first step lands on the harness clock."""
    shift = h.now - base
    actions: list[tuple[float, int, tuple]] = []
    last: dict[str, float] = {}
    for step in steps:  # a review ends REVIEW_SECONDS after its last change
        last[step[3]] = max(last.get(step[3], 0.0), step[0] + shift)
        actions.append((step[0] + shift, 0, step))
    for step in steps:
        if step[2] != "+person":
            actions.append((last[step[3]] + REVIEW_SECONDS, 1, step))
    actions.sort(key=lambda a: (a[0], a[1]))
    reviews: dict[str, dict] = {}
    for at, kind, (t, camera, label, rid) in actions:
        if at > h.now:
            await h.wait(at - h.now)
        if kind == 1:  # review end
            current = reviews[rid]
            ended = dict(current, end_time=h.now)
            reviews[rid] = ended
            await h.review("end", ended, current)
            continue
        if label == "+person":
            current = reviews[rid]
            oid = f"{rid}-p"
            await h.obj(event(oid, current["camera"], "person", start=h.now, box=PERSON_BOX))
            data = dict(current, data=dict(current["data"],
                                           detections=current["data"]["detections"] + [oid],
                                           objects=current["data"]["objects"] + ["person"]))
            reviews[rid] = data
            await h.review("update", data, current)
            continue
        oid = f"{rid}-o"
        box = [10.0 * (len(reviews) % 20), 0.0, 10.0 * (len(reviews) % 20) + 120, 120.0]
        await h.obj(event(oid, camera, label, start=h.now, box=box if label == "car" else PERSON_BOX))
        data = review_data(rid, camera, start=h.now, detections=[oid], objects=[label])
        reviews[rid] = data
        await h.review("new", data)
    await h.finish()


# ----------------------------------------------------- 2026-12-09 moments
WALK_1620 = [  # Person on Front Door, then Person on Carport (two alerts before)
    (1796833248.30, "front_door", "person", "a1"),
    (1796833253.72, "porch", "person", "a2"),
    (1796833269.76, "carport", "person", "a3"),
    (1796833300.34, "carport_side", "person", "a4"),
]
CAR_THEN_PORCH_1638 = [  # Car on Carport Side, Person on Porch, Person on Carport
    (1796834275.15, "carport_side", "car", "b1"),
    (1796834278.32, "carport", "car", "b2"),
    (1796834303.69, "porch", "person", "b3"),
    (1796834309.90, "front_door", "person", "b4"),
    (1796834341.00, "carport_side", "+person", "b1"),
]
WALK_1645 = [
    (1796834745.69, "front_door", "person", "c1"),
    (1796834749.64, "porch", "person", "c2"),
    (1796834756.61, "carport", "person", "c3"),
    (1796834767.53, "carport_side", "person", "c4"),
]
CAR_DRIVER_1711 = [  # Car on Carport, Person on Carport, Person on Porch
    (1796836272.67, "carport_side", "car", "d1"),
    (1796836274.78, "carport", "car", "d2"),
    (1796836288.00, "carport", "+person", "d2"),
    (1796836292.14, "porch", "person", "d3"),
    (1796836295.53, "front_door", "person", "d4"),
]
USPS_2152 = [  # USPS van, Person on Carport Side, Person on Front Steps
    (1796853129.40, "carport_side", "car", "e1"),
    (1796853141.00, "carport_side_wide", "person", "e2"),
    (1796853146.74, "carport", "person", "e3"),
    (1796853161.93, "front_steps", "person", "e4"),
    (1796853173.42, "porch", "person", "e5"),
    (1796853212.32, "carport_side", "person", "e6"),
]
WALK_2249 = [  # Front Door, Carport, then Porch again 76 s later
    (1796856562.60, "front_door", "person", "f1"),
    (1796856565.67, "porch", "person", "f2"),
    (1796856571.32, "carport", "person", "f3"),
    (1796856647.41, "porch", "person", "f4"),
    (1796856653.18, "front_door", "person", "f5"),
]
WALK_2256 = [
    (1796856971.74, "porch", "person", "g1"),
    (1796857010.20, "carport", "person", "g2"),
    (1796857019.20, "carport_side", "person", "g3"),
    (1796857020.67, "carport_side_wide", "person", "g4"),
]
OTHERS = [  # single alerts that day
    (1796830531.81, "carport_side", "car", "x1"),
    (1796841921.21, "carport_side", "car", "x2"),
    (1796849498.13, "carport_side", "car", "x3"),
    (1796853666.92, "porch", "person", "x4"),
    (1796854387.62, "carport_side", "person", "x5"),
    (1796859907.16, "front_steps", "person", "x6"),
    (1796859917.08, "porch", "person", "x7"),
    (1796859921.59, "front_door", "person", "x8"),
]


def _run(steps: list[tuple], config: EngineConfig | None = None) -> Harness:
    async def scenario() -> Harness:
        h = Harness(config)
        await replay(h, steps, steps[0][0])
        return h
    return run(scenario())


def test_walk_front_door_to_carport_is_one_alert_with_a_trail():
    h = _run(WALK_1620)
    assert alerts(h) == ["Person on Front Door"]
    thread = [n for n in h.notifier.alerts if n.passive and "then" in n.title]
    assert thread and thread[0].title == "Person on Front Door, then Carport"
    assert {n.data["tag"] for n in h.notifier.alerts} == {"frigate-a1"}
    assert ("update", "person_thread") in h.sink.actions()


def test_car_then_person_on_porch_then_carport():
    h = _run(CAR_THEN_PORCH_1638)
    assert alerts(h) == ["Car on Carport Side", "Person on Porch"]


def test_driver_joining_a_car_alert_alerts_once_then_merges_house_wide():
    h = _run(CAR_DRIVER_1711)
    assert alerts(h) == ["Car on Carport Side", "Person on Carport"]


def test_usps_delivery_walk_to_front_steps():
    h = _run(USPS_2152)
    assert alerts(h) == ["Car on Carport Side", "Person on Carport Side Wide"]


def test_walk_back_to_the_porch_76_s_later_still_merges():
    h = _run(WALK_2249)
    assert alerts(h) == ["Person on Front Door"]


def test_other_walks():
    assert alerts(_run(WALK_1645)) == ["Person on Front Door"]
    assert alerts(_run(WALK_2256)) == ["Person on Porch"]


def test_whole_day_gives_sixteen_alerts_instead_of_twenty_four():
    day = sorted(WALK_1620 + CAR_THEN_PORCH_1638 + WALK_1645 + CAR_DRIVER_1711 + USPS_2152
                 + WALK_2249 + WALK_2256 + OTHERS)
    h = _run(day)
    assert len(alerts(h)) == 16
    # The 22:56 walk starts ~5 min after the 22:50 one ended: separate alert.
    assert alerts(h).count("Person on Porch") >= 2


def test_new_arrival_after_the_window_alerts_again():
    steps = [
        (1000.0, "porch", "person", "r1"),
        (1000.0 + REVIEW_SECONDS + 121, "carport", "person", "r2"),
    ]
    assert alerts(_run(steps)) == ["Person on Porch", "Person on Carport"]
    steps[1] = (1000.0 + REVIEW_SECONDS + 100, "carport", "person", "r2")
    assert alerts(_run(steps)) == ["Person on Porch"]


def test_ongoing_person_review_keeps_the_thread_open():
    async def scenario():
        h = Harness()
        await h.obj(event("p1", "porch", "person", start=h.now, box=PERSON_BOX))
        await h.review("new", review_data("r1", "porch", start=h.now, detections=["p1"],
                                          objects=["person"]))
        await h.wait(250)  # still on the porch: review not ended
        await h.obj(event("p2", "carport", "person", start=h.now, box=PERSON_BOX))
        await h.review("new", review_data("r2", "carport", start=h.now, detections=["p2"],
                                          objects=["person"]))
        await h.finish()
        assert alerts(h) == ["Person on Porch"]
    run(scenario())


def test_thread_can_be_turned_off():
    h = _run(WALK_1620, EngineConfig.from_dict({"person_thread_seconds": 0}))
    assert alerts(h) == ["Person on Front Door", "Person on Carport"]


def test_thread_update_respects_the_other_groups_silence():
    async def scenario():
        h = Harness()
        h.home.silenced = {"carport": h.now + 3600}
        await replay(h, WALK_1620, WALK_1620[0][0])
        assert alerts(h) == ["Person on Front Door"]
        assert all("Carport" not in n.title for n in h.notifier.alerts)
    run(scenario())
