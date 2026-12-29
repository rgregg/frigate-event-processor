"""Fixes from the 2026-12-08 shadow evaluation: one alerting push per incident,
titles, slow-Frigate image fallback (see test_engine), street pass-bys and
camera location words."""

from __future__ import annotations

import json

from frigate_event_processor.core.ai_verify import AiAnswer, judge, response_schema
from frigate_event_processor.core.config import EngineConfig, LabelRule

from .helpers import T0, Harness, event, review_data, run

PERSON_BOX = [100.0, 100.0, 200.0, 400.0]
CAR_BOX = [0.0, 0.0, 100.0, 100.0]
CANDIDATES = EngineConfig().ai_candidates()


def answer(visible: str = "yes", seen: str = "car", path: str | None = None,
           description: str = "A van pulls into the driveway.") -> str:
    data = {"description": description, "label_visible": visible, "seen_label": seen,
            "reason": "clear view"}
    if path is not None:
        data["vehicle_path"] = path
    return json.dumps(data)


ENRICH = ("ai_text", "snapshot", "relabel")


def pushes(h: Harness) -> list[tuple[str, bool]]:
    """(title, passive) per push as the phone ends up showing it: the silent
    update that carries the AI text/snapshot retitles the push it follows."""
    out: list[tuple[str, bool]] = []
    for d in h.sink.items:
        if d["action"] not in ("push", "update"):
            continue
        if d["reason"] in ENRICH and out:
            out[-1] = (d["title"], out[-1][1])
        else:
            out.append((d["title"], d["passive"]))
    return out


def titles(h: Harness) -> list[str]:
    return [t for t, _ in pushes(h)]


# ============================================== 1. one alert per incident

def test_usps_delivery_buzzes_for_the_van_and_the_driver_only():
    """1:51 pm: car alert, USPS logo and van movement update silently, the
    driver (first person after a vehicle alert) alerts."""
    async def scenario():
        h = Harness()
        await h.obj(event("c1", "carport", "car", start=T0, box=CAR_BOX))
        car = review_data("r1", "carport", start=T0, detections=["c1"], objects=["car"])
        await h.review("new", car)
        await h.wait(10)
        # Frigate attaches the USPS logo to the van.
        await h.obj(event("c1", "carport", "car", start=T0, box=CAR_BOX, sub_label=["usps", 0.9]))
        usps = review_data("r1", "carport", start=T0, detections=["c1"], objects=["car", "usps"])
        await h.review("update", usps, car)
        await h.wait(10)
        # The van moves (re-parks): no re-alert inside the open incident.
        await h.obj(event("c1", "carport", "car", start=T0, box=[400, 300, 600, 500],
                          sub_label=["usps", 0.9]))
        await h.wait(50)
        await h.obj(event("p1", "carport_side", "person", start=h.now, box=PERSON_BOX))
        await h.review("new", review_data("r2", "carport_side", start=h.now, detections=["p1"],
                                          objects=["person"]))
        await h.finish()
        alerts = [n for n in h.notifier.alerts if not n.passive]
        assert [n.title for n in alerts] == ["Car on Carport", "Person on Carport Side"]
        assert {n.data["tag"] for n in h.notifier.alerts} == {"frigate-r1"}
        # The logo is on the van that already alerted: same object, no new push,
        # and its movement does not wake the suppressed escalation up.
        assert ("suppress", "duplicate") in h.sink.actions()
        assert h.sink.actions().count(("push", "alert")) == 2
    run(scenario())


def test_higher_label_on_a_new_object_updates_silently_with_its_own_text():
    async def scenario():
        h = Harness()
        await h.obj(event("c1", "carport", "car", start=T0, box=CAR_BOX))
        await h.review("new", review_data("r1", "carport", start=T0, detections=["c1"], objects=["car"]))
        await h.wait(10)
        h.llm.text = "A USPS parcel is left by the door."
        await h.obj(event("k1", "carport", "package", start=h.now, box=PERSON_BOX, sub_label=["usps", 0.8]))
        await h.review("new", review_data("r2", "carport", start=h.now, detections=["k1"],
                                          objects=["package", "usps"]))
        await h.finish()
        assert pushes(h) == [("Car on Carport", False), ("USPS on Carport", True)]
        last = h.notifier.alerts[-1]
        assert last.message == "A USPS parcel is left by the door." and last.data["tag"] == "frigate-r1"
        assert [d["reason"] for d in h.sink.items if d["action"] == "update"] == ["ai_text", "escalated"]
    run(scenario())


def test_second_person_after_the_driver_updates_silently():
    async def scenario():
        h = Harness()
        await h.obj(event("c1", "carport", "car", start=T0, box=CAR_BOX))
        await h.review("new", review_data("r1", "carport", start=T0, detections=["c1"], objects=["car"]))
        await h.wait(10)
        await h.obj(event("p1", "carport", "person", start=h.now, box=PERSON_BOX))
        await h.review("new", review_data("r2", "carport", start=h.now, detections=["p1"],
                                          objects=["person"]))
        await h.wait(10)
        await h.obj(event("p2", "carport_side", "person", start=h.now, box=PERSON_BOX))
        await h.review("new", review_data("r3", "carport_side", start=h.now, detections=["p2"],
                                          objects=["person"]))
        await h.finish()
        assert [p for p in pushes(h) if not p[1]] == [("Car on Carport", False),
                                                     ("Person on Carport", False)]
    run(scenario())


def test_person_after_a_package_alert_updates_silently():
    async def scenario():
        h = Harness()
        await h.obj(event("k1", "porch", "package", start=T0, box=CAR_BOX))
        await h.review("new", review_data("r1", "porch", start=T0, detections=["k1"], objects=["package"]))
        await h.wait(10)
        await h.obj(event("p1", "porch", "person", start=h.now, box=PERSON_BOX))
        await h.review("new", review_data("r2", "porch", start=h.now, detections=["p1"],
                                          objects=["person"]))
        await h.finish()
        assert pushes(h) == [("Package on Porch", False), ("Person on Porch", True)]
    run(scenario())


def test_person_alert_after_vehicle_can_be_turned_off():
    async def scenario():
        h = Harness(EngineConfig.from_dict({"person_alerts_after_vehicle": False}))
        await h.obj(event("c1", "carport", "car", start=T0, box=CAR_BOX))
        await h.review("new", review_data("r1", "carport", start=T0, detections=["c1"], objects=["car"]))
        await h.wait(10)
        await h.obj(event("p1", "carport", "person", start=h.now, box=PERSON_BOX))
        await h.review("new", review_data("r2", "carport", start=h.now, detections=["p1"],
                                          objects=["person"]))
        await h.finish()
        assert pushes(h) == [("Car on Carport", False), ("Person on Carport", True)]
    run(scenario())


def test_silent_escalations_do_not_count_toward_the_throttle():
    async def scenario():
        h = Harness()
        await h.obj(event("c1", "carport", "car", start=T0, box=CAR_BOX))
        await h.review("new", review_data("r1", "carport", start=T0, detections=["c1"], objects=["car"]))
        await h.wait(5)
        await h.obj(event("k1", "carport", "package", start=h.now, box=PERSON_BOX))
        await h.review("new", review_data("r2", "carport", start=h.now, detections=["k1"],
                                          objects=["package"]))
        await h.finish()
        assert pushes(h) == [("Car on Carport", False), ("Package on Carport", True)]
        assert len(h.engine.throttle.to_dict()["sent"]["carport"]) == 1
    run(scenario())


def test_parked_object_moving_inside_a_notified_incident_does_not_realert():
    async def scenario():
        cfg = EngineConfig.from_dict({"labels": {"truck": {"priority": 60, "require_movement": True}}})
        h = Harness(cfg)
        await h.obj(event("c1", "carport", "car", start=T0, box=CAR_BOX))
        await h.review("new", review_data("r1", "carport", start=T0, detections=["c1"], objects=["car"]))
        await h.wait(5)
        assert len(pushes(h)) == 1
        # A truck that was already parked shows up in the same incident...
        await h.obj(event("t1", "carport", "truck", start=h.now, box=[500, 300, 900, 600], kind="new"))
        both = review_data("r1", "carport", start=T0, detections=["c1", "t1"], objects=["car", "truck"])
        await h.review("update", both)
        await h.obj(event("t1", "carport", "truck", start=h.now, box=[502, 301, 899, 601], stationary=True))
        await h.wait(5)
        # ...and then moves while the incident is still open: no new alert.
        await h.obj(event("t1", "carport", "truck", start=h.now, box=[0, 300, 300, 560]))
        await h.finish()
        assert pushes(h) == [("Car on Carport", False)]
    run(scenario())


# ================================================================ 2. titles

def test_vehicle_sub_label_is_used_as_is_and_only_for_its_own_object():
    """3:21 pm: "Rivianr1S" on both pushes."""
    async def scenario():
        h = Harness()
        await h.obj(event("c1", "carport", "car", start=T0, box=CAR_BOX, sub_label=["Rivian R1S", 0.92]))
        car = review_data("r1", "carport", start=T0, detections=["c1"], objects=["car"],
                          sub_labels=["Rivian R1S"])
        await h.review("new", car)
        await h.wait(10)
        await h.obj(event("p1", "carport", "person", start=h.now, box=PERSON_BOX))
        both = review_data("r1", "carport", start=T0, detections=["c1", "p1"], objects=["car", "person"],
                           sub_labels=["Rivian R1S"])
        await h.review("update", both, car)
        await h.finish()
        assert titles(h) == ["Rivian R1S on Carport", "Person on Carport"]
        person_prompt = h.llm.calls[-1][0]
        assert "Rivian" not in person_prompt
    run(scenario())


def test_no_lumped_titles():
    async def scenario():
        h = Harness()
        await h.obj(event("c1", "carport_side", "car", start=T0, box=CAR_BOX, sub_label=["usps", 0.8]))
        await h.review("new", review_data("r1", "carport_side", start=T0, detections=["c1"],
                                          objects=["car", "usps"]))
        await h.finish()
        # usps (priority 80) is the trigger; the logo is on a car: "USPS van".
        assert titles(h) == ["USPS van on Carport Side"]
        assert h.notifier.last.message == "A person walks up to the door."
    run(scenario())


def test_ai_names_a_more_specific_label_for_the_title():
    async def scenario():
        h = Harness()
        h.llm.text = answer("yes", "usps", path="entering", description="A USPS van pulls in.")
        await h.obj(event("c1", "carport_side", "car", start=T0, box=CAR_BOX))
        await h.review("new", review_data("r1", "carport_side", start=T0, detections=["c1"],
                                          objects=["car"]))
        await h.finish()
        note = h.notifier.last
        assert note.title == "USPS van on Carport Side" and note.message == "A USPS van pulls in."
        push = [d for d in h.sink.items if d["reason"] == "ai_text"][0]
        assert push["label"] == "car" and push["ai"]["refined"] == "usps"
        assert push["ai"]["applied"] is False  # car's rules still decided
    run(scenario())


def test_more_specific_label_must_refine_the_frigate_label():
    async def scenario():
        h = Harness()
        h.llm.text = answer("yes", "dog", description="A person walks a dog.")
        await h.obj(event("p1", "porch", "person", start=T0, box=PERSON_BOX))
        await h.review("new", review_data("r1", "porch", start=T0, detections=["p1"], objects=["person"]))
        await h.finish()
        assert titles(h) == ["Person on Porch"]
    run(scenario())


def test_label_titles_and_carrier_names():
    cfg = EngineConfig()
    assert cfg.label_title("usps") == "USPS" and cfg.label_title("fedex") == "FedEx"
    assert cfg.label_title("person") == "Person" and cfg.label_title("deer") == "Deer"
    assert cfg.refines("usps", "car") and not cfg.refines("car", "usps")
    custom = EngineConfig.from_dict({"labels": {"ups": {"vehicle_title": "UPS truck"}}})
    assert custom.rule("ups").vehicle_title == "UPS truck"


# ======================================================= 4. street pass-bys

def test_car_passing_on_the_street_is_suppressed_on_carport_side():
    async def scenario():
        h = Harness()
        h.llm.text = answer("yes", "car", path="passing", description="An SUV drives past.")
        await h.obj(event("c1", "carport_side", "car", start=T0, box=CAR_BOX))
        await h.review("new", review_data("r1", "carport_side", start=T0, detections=["c1"],
                                          objects=["car"]))
        await h.finish()
        # Buzzed at once, then cleared when the AI saw it drive past.
        assert [n.kind for n in h.notifier.sent] == ["alert", "withdraw", "clear"]
        assert h.notifier.clears == ["frigate-r1"]
        assert h.notifier.sent[1].message == "Withdrawn: it was only passing by."
        sup = [d for d in h.sink.items if d["action"] == "retract"][0]
        assert sup["reason"] == "suppressed_passby"
        assert sup["ai"]["vehicle_path"] == "passing" and sup["ai"]["object"] == "c1"
        assert h.engine.stats["ai_passby"] == 1
        # The whole frame is sent so the model can see street vs driveway.
        assert h.frigate.crops == [False]
        assert "vehicle_path" in h.llm.schemas[0]["schema"]["properties"]
        assert "passing by on the public street" in h.llm.calls[0][0]
    run(scenario())


def test_car_entering_or_unsure_still_pushes():
    async def scenario():
        for path in ("entering", "leaving", "unsure"):
            h = Harness()
            h.llm.text = answer("yes", "car", path=path)
            await h.obj(event("c1", "carport_side_wide", "car", start=T0, box=CAR_BOX))
            await h.review("new", review_data("r1", "carport_side_wide", start=T0, detections=["c1"],
                                              objects=["car"]))
            await h.finish()
            assert len(pushes(h)) == 1 and not h.notifier.clears, path
    run(scenario())


def test_passby_fails_open_on_unparsable_answer_and_timeout():
    async def scenario():
        h = Harness()
        h.llm.text = '{"vehicle_path": "passing", oops'
        await h.obj(event("c1", "carport_side", "car", start=T0, box=CAR_BOX))
        await h.review("new", review_data("r1", "carport_side", start=T0, detections=["c1"],
                                          objects=["car"]))
        await h.finish()
        assert len(pushes(h)) == 1 and not h.notifier.clears

        h = Harness()
        h.llm.delay = 30
        await h.obj(event("c1", "carport_side", "car", start=T0, box=CAR_BOX))
        await h.review("new", review_data("r1", "carport_side", start=T0, detections=["c1"],
                                          objects=["car"]))
        await h.finish()
        assert len(pushes(h)) == 1 and not h.notifier.clears
    run(scenario())


def test_passby_only_on_configured_cameras_and_vehicles():
    async def scenario():
        h = Harness()  # carport has no street view: no question, cropped image
        h.llm.text = answer("yes", "car", path="passing")
        await h.obj(event("c1", "carport", "car", start=T0, box=CAR_BOX))
        await h.review("new", review_data("r1", "carport", start=T0, detections=["c1"], objects=["car"]))
        await h.finish()
        assert len(pushes(h)) == 1 and not h.notifier.clears
        assert "vehicle_path" not in h.llm.schemas[0]["schema"]["properties"]
        assert h.frigate.crops == [True]

        h = Harness()  # a person on carport_side is not asked about the street
        h.llm.text = json.dumps({"description": "A person walks by.", "label_visible": "yes",
                                 "seen_label": "person", "reason": "", "vehicle_path": "passing"})
        await h.obj(event("p1", "carport_side", "person", start=T0, box=PERSON_BOX))
        await h.review("new", review_data("r1", "carport_side", start=T0, detections=["p1"],
                                          objects=["person"]))
        await h.finish()
        assert len(pushes(h)) == 1 and not h.notifier.clears
        assert "vehicle_path" not in h.llm.schemas[0]["schema"]["properties"]
    run(scenario())


def test_passby_never_suppresses_a_relabel_to_person():
    async def scenario():
        h = Harness()
        h.llm.text = json.dumps({"description": "A person walks along the street.",
                                 "label_visible": "no", "seen_label": "person", "reason": "",
                                 "vehicle_path": "passing"})
        await h.obj(event("c1", "carport_side", "car", start=T0, box=CAR_BOX))
        await h.review("new", review_data("r1", "carport_side", start=T0, detections=["c1"],
                                          objects=["car"]))
        await h.finish()
        assert titles(h) == ["Person on Carport Side"] and not h.notifier.clears
        assert h.engine.stats["ai_passby"] == 0 and h.engine.stats["ai_relabel"] == 1
    run(scenario())


def test_passby_applies_to_a_relabel_between_vehicles_and_carriers_on_a_car():
    async def scenario():
        h = Harness()
        h.llm.text = json.dumps({"description": "A UPS truck drives past.", "label_visible": "no",
                                 "seen_label": "ups", "reason": "", "vehicle_path": "passing"})
        await h.obj(event("c1", "carport_side", "car", start=T0, box=CAR_BOX))
        await h.review("new", review_data("r1", "carport_side", start=T0, detections=["c1"],
                                          objects=["car"]))
        await h.finish()
        assert h.notifier.clears == ["frigate-r1"] and h.engine.stats["ai_passby"] == 1
    run(scenario())


def test_passby_log_only_records_and_pushes():
    async def scenario():
        h = Harness(EngineConfig.from_dict({"ai_verify": {"mode": "log_only"}}))
        h.llm.text = answer("yes", "car", path="passing")
        await h.obj(event("c1", "carport_side", "car", start=T0, box=CAR_BOX))
        await h.review("new", review_data("r1", "carport_side", start=T0, detections=["c1"],
                                          objects=["car"]))
        await h.finish()
        assert len(pushes(h)) == 1 and not h.notifier.clears
        assert h.engine.stats["ai_would_passby"] == 1 and h.engine.stats["ai_passby"] == 0
    run(scenario())


def test_passby_can_be_configured_per_camera():
    cfg = EngineConfig.from_dict({"cameras": {"carport_side": {"passby_check": False},
                                              "street_cam": {"passby_check": True,
                                                             "location": "the street out front"}}})
    assert cfg.camera("carport_side").passby_check is False
    assert cfg.camera("carport_side").location  # default location kept
    assert cfg.camera("carport_side_wide").passby_check is True
    assert cfg.camera("street_cam").location == "the street out front"
    assert cfg.camera("unknown").passby_check is False


def test_judge_passby_rules():
    def a(path: str, visible: str = "yes", seen: str = "car") -> AiAnswer:
        return AiAnswer(True, "x", visible, seen, "", path)
    assert judge(a("passing"), "car", CANDIDATES, True).action == "passby"
    assert judge(a("passing"), "car", CANDIDATES, False).action == "keep"
    assert judge(a("entering"), "car", CANDIDATES, True).action == "keep"
    assert judge(a("passing", "unsure", "unsure"), "car", CANDIDATES, True).action == "fail_open"
    assert judge(a("passing", "no", "none"), "car", CANDIDATES, True).action == "suppress"
    schema = response_schema(CANDIDATES, ask_path=True)["schema"]
    assert schema["required"] == ["description", "label_visible", "seen_label",
                                  "vehicle_path", "reason"]


# ===================================================== 5. location words

def test_camera_location_goes_into_the_prompt():
    async def scenario():
        h = Harness()
        await h.obj(event("p1", "carport", "person", start=T0, box=PERSON_BOX))
        await h.review("new", review_data("r1", "carport", start=T0, detections=["p1"], objects=["person"]))
        await h.finish()
        prompt = h.llm.calls[0][0]
        assert "This camera shows the carport, the covered parking area beside the house." in prompt
        assert "porch, deck or garage" in prompt
    run(scenario())


def test_location_is_configurable_and_optional():
    async def scenario():
        cfg = EngineConfig.from_dict({"cameras": {"carport": {"location": "the open carport by the shed"}},
                                      "labels": {"*": {"prompt": "Describe it at {location}."}}})
        h = Harness(cfg)
        await h.obj(event("d1", "carport", "deer", start=T0, box=PERSON_BOX))
        await h.review("new", review_data("r1", "carport", start=T0, detections=["d1"], objects=["deer"]))
        await h.finish()
        assert h.llm.calls[0][0].startswith("Describe it at the open carport by the shed.")

        h = Harness()
        await h.obj(event("p1", "backyard", "person", start=T0, box=PERSON_BOX))
        await h.review("new", review_data("r1", "backyard", start=T0, detections=["p1"], objects=["person"]))
        await h.finish()
        assert "This camera shows" not in h.llm.calls[0][0]
    run(scenario())


def test_label_rule_defaults_unchanged_for_person():
    assert EngineConfig().rule("person") == LabelRule(
        priority=100, settle_seconds=0.0, throttle=False, stationary_dedupe=False,
        realert_on_move=False, prompt=EngineConfig().rule("person").prompt)
