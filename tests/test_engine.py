"""End-to-end engine behaviour on synthetic Frigate 0.18.3 payloads."""

from __future__ import annotations

from frigate_event_processor.core.config import EngineConfig, LabelRule, ThrottleConfig

from .helpers import T0, Harness, event, review_data, run

PERSON_BOX = [100.0, 100.0, 200.0, 400.0]
PARKED = [500.0, 300.0, 900.0, 600.0]


def test_detection_severity_is_silent():
    async def scenario():
        h = Harness()
        await h.obj(event("o1", "yard_wide", "cat", start=T0, box=PERSON_BOX))
        await h.review("new", review_data("r1", "yard_wide", start=T0, detections=["o1"],
                                          objects=["cat"], severity="detection"))
        await h.finish()
        assert h.notifier.sent == []
        assert h.sink.items == []
        assert h.llm.calls == []
    run(scenario())


def test_person_push_carries_ai_text_in_the_first_and_only_push():
    async def scenario():
        h = Harness()
        h.llm.delay = 1.0
        await h.obj(event("p1", "front_door", "person", start=T0, box=PERSON_BOX))
        await h.review("new", review_data("r1", "front_door", start=T0, detections=["p1"],
                                          objects=["person"], zones=["front_walk"]))
        # No settle for person: the LLM is called straight away, nothing is
        # pushed before the text exists.
        assert h.notifier.sent == [] and len(h.llm.calls) == 1
        await h.wait(1.0)
        assert len(h.notifier.sent) == 1
        first = h.notifier.sent[0]
        assert first.passive is False
        assert first.title == "Person on Front Door"
        assert first.message == "A person walks up to the door."
        assert first.data["tag"] == "frigate-r1"
        assert first.data["url"] == "https://frigate.dibbleapps.com/review?id=r1"
        assert first.data["clickAction"] == first.data["url"]
        assert first.data["when"] == int(T0)
        assert first.data["image"].startswith(
            "https://ha.dibbleapps.com/api/frigate/notifications/p1/snapshot.jpg?cb=")
        assert first.data["actions"][0] == {"action": "SILENCE_porch", "title": "Silence Porch (30m)"}
        assert first.data["actions"][1]["uri"] == first.data["url"]
        assert first.category == "Frigate"
        assert "push" not in first.data  # alerting, not passive

        await h.finish()
        assert len(h.notifier.sent) == 1  # no follow-up
        assert len(h.llm.calls) == 1
        assert h.frigate.snapshots == ["p1"]
        prompt = h.llm.calls[0][0]
        assert "main person" in prompt
    run(scenario())


def test_review_updates_do_not_repush():
    async def scenario():
        h = Harness()
        await h.obj(event("p1", "porch", "person", start=T0, box=PERSON_BOX))
        r = review_data("r1", "porch", start=T0, detections=["p1"], objects=["person"])
        await h.review("new", r)
        await h.wait(2)
        r2 = review_data("r1", "porch", start=T0, detections=["p1", "p2"], objects=["person"])
        await h.review("update", r2, r)
        r3 = dict(r2, end_time=T0 + 20)
        await h.review("end", r3, r2)
        await h.finish()
        assert [n.passive for n in h.notifier.sent] == [False]
    run(scenario())


def test_verified_person_uses_sub_label_title():
    async def scenario():
        h = Harness()
        await h.obj(event("p1", "front_steps", "person", start=T0, box=PERSON_BOX,
                          sub_label=["Ryan", 0.93]))
        await h.review("new", review_data("r1", "front_steps", start=T0, detections=["p1"],
                                          objects=["person-verified"], sub_labels=["Ryan"]))
        await h.finish()
        first = h.notifier.sent[0]
        assert first.title == "Ryan on Front Steps"
        assert "Ryan" in h.llm.calls[0][0]
    run(scenario())


def test_car_waits_and_sends_a_single_push_with_newest_car_image():
    async def scenario():
        h = Harness()
        # An old parked car and a newly arrived one; Frigate lists the old one
        # last, which is what the HA automation would have shown.
        await h.obj(event("old", "carport", "car", start=T0 - 7200, box=PARKED, stationary=True))
        await h.obj(event("new", "carport", "car", start=T0, box=[0, 300, 300, 600]))
        await h.review("new", review_data("r1", "carport", start=T0, detections=["new", "old"],
                                          objects=["car"], zones=["driveway"]))
        assert h.notifier.sent == []  # still waiting for a better image / text
        await h.finish()
        assert len(h.notifier.sent) == 1
        push = h.notifier.sent[0]
        assert push.passive is False
        assert "/notifications/new/snapshot.jpg" in push.data["image"]
        assert push.message == "A person walks up to the door."  # fake LLM text
        assert h.frigate.snapshots == ["new"]
        assert len(h.llm.calls) == 1 and "main vehicle" in h.llm.calls[0][0]
    run(scenario())


def test_car_wait_ends_early_when_review_ends():
    async def scenario():
        h = Harness()
        await h.obj(event("c1", "yard_north", "car", start=T0, box=[0, 0, 50, 50]))
        r = review_data("r1", "yard_north", start=T0, detections=["c1"], objects=["car"])
        await h.review("new", r)
        await h.wait(3)
        await h.review("end", dict(r, end_time=T0 + 3), r)
        await h.wait(0.1)
        assert len(h.notifier.sent) == 1
        await h.finish()
    run(scenario())


def test_parked_car_retracked_is_suppressed_until_it_drives_away():
    async def scenario():
        h = Harness()
        # Original car parks (stationary) -> spot remembered.
        await h.obj(event("c1", "carport_side_wide", "car", start=T0 - 3600, box=PARKED, stationary=True))
        await h.wait(600)
        await h.obj(event("c1", "carport_side_wide", "car", start=T0 - 3600, box=PARKED,
                          stationary=True, end=h.now, kind="end"))
        await h.wait(5)
        # Frigate re-tracks it as a new object at the same spot -> new alert review.
        t1 = h.now
        jitter = [505.0, 302.0, 903.0, 598.0]
        await h.obj(event("c2", "carport_side_wide", "car", start=t1, box=jitter, kind="new"))
        r = review_data("r1", "carport_side_wide", start=t1, detections=["c2"], objects=["car"])
        await h.review("new", r)
        await h.wait(30)
        assert h.notifier.sent == []
        assert h.sink.actions() == [("suppress", "stationary")]
        assert h.llm.calls == []
        # Now it actually leaves.
        await h.obj(event("c2", "carport_side_wide", "car", start=t1, box=[0, 300, 300, 560]))
        await h.finish()
        assert len(h.notifier.sent) == 1
        assert h.sink.actions()[-1] == ("push", "alert")
    run(scenario())


def test_car_that_appears_already_parked_is_ignored():
    async def scenario():
        h = Harness()
        await h.obj(event("c1", "carport", "car", start=T0, box=PARKED, kind="new"))
        await h.review("new", review_data("r1", "carport", start=T0, detections=["c1"], objects=["car"]))
        await h.obj(event("c1", "carport", "car", start=T0, box=[502, 301, 899, 601], stationary=True))
        await h.finish()
        assert h.notifier.sent == []
        assert h.sink.actions() == [("suppress", "stationary")]
    run(scenario())


def test_package_placed_still_notifies_even_though_it_never_moves():
    async def scenario():
        h = Harness()
        await h.obj(event("k1", "porch", "package", start=T0, box=[10, 10, 60, 60], stationary=True))
        await h.review("new", review_data("r1", "porch", start=T0, detections=["k1"], objects=["package"]))
        await h.finish()
        assert len(h.notifier.sent) == 1
        assert "package" in h.llm.calls[0][0]
    run(scenario())


def test_person_added_to_suppressed_car_review_escalates():
    async def scenario():
        h = Harness()
        h.home.silenced = {}
        await h.obj(event("c1", "carport", "car", start=T0, box=PARKED, kind="new"))
        car = review_data("r1", "carport", start=T0, detections=["c1"], objects=["car"])
        await h.review("new", car)
        await h.obj(event("c1", "carport", "car", start=T0, box=PARKED, stationary=True))
        await h.wait(15)
        assert h.sink.actions() == [("suppress", "stationary")]
        await h.obj(event("p1", "carport", "person", start=T0 + 15, box=PERSON_BOX))
        both = review_data("r1", "carport", start=T0, detections=["c1", "p1"], objects=["car", "person"])
        await h.review("update", both, car)
        assert len(h.notifier.sent) == 1
        assert h.notifier.sent[0].title == "Person on Carport"
        assert "/notifications/p1/" in h.notifier.sent[0].data["image"]
        await h.finish()
    run(scenario())


def test_person_escalates_a_pending_car_wait_and_replaces_its_tag():
    async def scenario():
        h = Harness()
        await h.obj(event("c1", "carport", "car", start=T0, box=[0, 0, 100, 100]))
        car = review_data("r1", "carport", start=T0, detections=["c1"], objects=["car"])
        await h.review("new", car)
        await h.wait(1)
        await h.obj(event("p1", "carport", "person", start=T0 + 1, box=PERSON_BOX))
        both = review_data("r1", "carport", start=T0, detections=["c1", "p1"], objects=["car", "person"])
        await h.review("update", both, car)
        await h.finish()
        # Car settle was cancelled; only the person flow pushed, once, with text.
        assert [n.passive for n in h.notifier.sent] == [False]
        assert h.notifier.sent[0].message == "A person walks up to the door."
        assert {n.data["tag"] for n in h.notifier.sent} == {"frigate-r1"}
    run(scenario())


def test_person_after_car_push_reuses_tag_and_alerts():
    async def scenario():
        h = Harness()
        await h.obj(event("c1", "yard_wide", "car", start=T0, box=[0, 0, 100, 100]))
        car = review_data("r1", "yard_wide", start=T0, detections=["c1"], objects=["car"])
        await h.review("new", car)
        await h.wait(15)
        assert len(h.notifier.sent) == 1
        await h.obj(event("p1", "yard_wide", "person", start=T0 + 15, box=PERSON_BOX))
        await h.review("update", review_data("r1", "yard_wide", start=T0, detections=["c1", "p1"],
                                             objects=["car", "person"]), car)
        await h.finish()
        assert [n.passive for n in h.notifier.sent] == [False, False]
        assert {n.data["tag"] for n in h.notifier.sent} == {"frigate-r1"}
    run(scenario())


def test_overlapping_reviews_in_a_group_merge_into_one_alert():
    async def scenario():
        h = Harness()
        h.llm.delay = 1.0  # reviews r2/r3 arrive while the first push is being described
        await h.obj(event("p1", "porch", "person", start=T0, box=PERSON_BOX))
        await h.review("new", review_data("r1", "porch", start=T0, detections=["p1"], objects=["person"]))
        await h.obj(event("p2", "front_steps", "person", start=T0 + 1, box=PERSON_BOX))
        await h.review("new", review_data("r2", "front_steps", start=T0 + 1, detections=["p2"],
                                          objects=["person"]))
        await h.obj(event("p3", "front_door", "person", start=T0 + 2, box=PERSON_BOX))
        await h.review("new", review_data("r3", "front_door", start=T0 + 2, detections=["p3"],
                                          objects=["person"]))
        await h.finish()
        # They are part of that one push: no fold, no second alert.
        assert [n.passive for n in h.notifier.sent] == [False]
        assert len(h.engine.incidents) == 1
    run(scenario())


def test_different_groups_do_not_merge():
    async def scenario():
        h = Harness()
        await h.obj(event("p1", "porch", "person", start=T0, box=PERSON_BOX))
        r1 = review_data("r1", "porch", start=T0, detections=["p1"], objects=["person"])
        await h.review("new", r1)
        await h.review("end", dict(r1, end_time=T0 + 5), r1)
        await h.wait(200)  # past the house-wide person thread window
        await h.obj(event("p2", "side_yard", "person", start=h.now, box=PERSON_BOX))
        await h.review("new", review_data("r2", "side_yard", start=h.now, detections=["p2"],
                                          objects=["person"]))
        await h.finish()
        alerts = [n for n in h.notifier.sent if not n.passive]
        assert {n.data["tag"] for n in alerts} == {"frigate-r1", "frigate-r2"}
        assert alerts[1].data["actions"][0]["action"] == "SILENCE_yard"
    run(scenario())


def test_same_tracked_person_in_a_later_review_is_a_duplicate():
    async def scenario():
        h = Harness()
        await h.obj(event("p1", "backyard", "person", start=T0, box=PERSON_BOX))
        r1 = review_data("r1", "backyard", start=T0, detections=["p1"], objects=["person"])
        await h.review("new", r1)
        await h.review("end", dict(r1, end_time=T0 + 5), r1)
        await h.wait(200)  # well past the merge window
        r2 = review_data("r2", "backyard", start=h.now, detections=["p1"], objects=["person"])
        await h.review("new", r2)
        await h.finish()
        alerts = [n for n in h.notifier.sent if not n.passive]
        assert len(alerts) == 1
        assert ("suppress", "duplicate") in h.sink.actions()
    run(scenario())


def test_new_person_after_incident_closes_is_a_new_alert():
    async def scenario():
        h = Harness()
        await h.obj(event("p1", "backyard", "person", start=T0, box=PERSON_BOX))
        r1 = review_data("r1", "backyard", start=T0, detections=["p1"], objects=["person"])
        await h.review("new", r1)
        await h.review("end", dict(r1, end_time=T0 + 5), r1)
        await h.wait(200)
        await h.obj(event("p9", "backyard", "person", start=h.now, box=PERSON_BOX))
        await h.review("new", review_data("r2", "backyard", start=h.now, detections=["p9"],
                                          objects=["person"]))
        await h.finish()
        alerts = [n for n in h.notifier.sent if not n.passive]
        assert [a.data["tag"] for a in alerts] == ["frigate-r1", "frigate-r2"]
        # Ungrouped camera keys by its own name.
        assert alerts[0].data["actions"][0] == {"action": "SILENCE_backyard",
                                                "title": "Silence Backyard (30m)"}
    run(scenario())


def test_paused_sends_nothing_and_never_calls_llm():
    async def scenario():
        h = Harness()
        h.home.enabled = False
        await h.obj(event("p1", "porch", "person", start=T0, box=PERSON_BOX))
        await h.review("new", review_data("r1", "porch", start=T0, detections=["p1"], objects=["person"]))
        await h.obj(event("c1", "carport", "car", start=T0, box=[0, 0, 9, 9]))
        await h.review("new", review_data("r2", "carport", start=T0, detections=["c1"], objects=["car"]))
        await h.finish()
        assert h.notifier.sent == []
        assert h.llm.calls == [] and h.frigate.snapshots == []
        assert sorted(h.sink.actions()) == [("suppress", "paused"), ("suppress", "paused")]
    run(scenario())


def test_silenced_group_is_suppressed_others_still_notify():
    async def scenario():
        h = Harness()
        h.home.silenced = {"porch": T0 + 1800}
        await h.obj(event("p1", "front_door", "person", start=T0, box=PERSON_BOX))
        await h.review("new", review_data("r1", "front_door", start=T0, detections=["p1"], objects=["person"]))
        await h.obj(event("p2", "carport", "person", start=T0, box=PERSON_BOX))
        await h.review("new", review_data("r2", "carport", start=T0, detections=["p2"], objects=["person"]))
        await h.finish()
        assert {n.data["tag"] for n in h.notifier.sent} == {"frigate-r2"}
        assert ("suppress", "silenced") in h.sink.actions()
        assert len(h.llm.calls) == 1
    run(scenario())


def test_expired_silence_does_not_block():
    async def scenario():
        h = Harness()
        h.home.silenced = {"porch": T0 - 1}
        await h.obj(event("p1", "porch", "person", start=T0, box=PERSON_BOX))
        await h.review("new", review_data("r1", "porch", start=T0, detections=["p1"], objects=["person"]))
        await h.finish()
        assert len(h.notifier.sent) == 1
    run(scenario())


def test_pause_during_wait_drops_push_and_skips_llm():
    async def scenario():
        h = Harness()
        await h.obj(event("c1", "carport", "car", start=T0, box=[0, 0, 9, 9]))
        await h.review("new", review_data("r1", "carport", start=T0, detections=["c1"], objects=["car"]))
        await h.wait(1)
        h.home.enabled = False
        await h.finish()
        assert h.notifier.sent == [] and h.llm.calls == []
    run(scenario())


def test_silence_pressed_during_llm_call_drops_the_push():
    async def scenario():
        h = Harness()
        h.llm.delay = 1.0
        await h.obj(event("p1", "porch", "person", start=T0, box=PERSON_BOX))
        await h.review("new", review_data("r1", "porch", start=T0, detections=["p1"], objects=["person"]))
        h.home.silenced = {"porch": T0 + 1800}
        await h.finish()
        assert h.notifier.sent == []
        assert h.sink.actions() == [("suppress", "silenced")]
    run(scenario())


def test_throttle_caps_non_person_and_sends_one_notice():
    async def scenario():
        cfg = EngineConfig(throttle=ThrottleConfig(max_per_hour=3))
        h = Harness(cfg)
        for i in range(5):
            oid, rid = f"c{i}", f"r{i}"
            await h.obj(event(oid, "yard_north", "car", start=h.now, box=[i * 100, 0, i * 100 + 50, 50]))
            r = review_data(rid, "yard_north", start=h.now, detections=[oid], objects=["car"])
            await h.review("new", r)
            await h.review("end", dict(r, end_time=h.now + 1), r)
            await h.wait(400)  # past merge window and incident life
        # A person in the same group is exempt.
        await h.obj(event("p1", "yard_north", "person", start=h.now, box=PERSON_BOX))
        await h.review("new", review_data("rp", "yard_north", start=h.now, detections=["p1"],
                                          objects=["person"]))
        await h.finish()
        notices = [n for n in h.notifier.sent if n.kind == "throttle"]
        assert len(notices) == 1
        assert notices[0].title == "Yard alerts throttled"
        assert notices[0].data["tag"] == "frigate-throttle-yard"
        car_pushes = [n for n in h.notifier.alerts if "Car" in n.title]
        assert len(car_pushes) == 3
        assert h.sink.actions().count(("suppress", "throttled")) == 2
        assert any("Person" in n.title for n in h.notifier.alerts)
        assert len(h.llm.calls) == 4  # 3 cars + 1 person, none for throttled ones
    run(scenario())


def test_throttle_window_rolls():
    async def scenario():
        cfg = EngineConfig(throttle=ThrottleConfig(max_per_hour=1))
        h = Harness(cfg)
        for i in range(3):
            oid, rid = f"c{i}", f"r{i}"
            await h.obj(event(oid, "yard_north", "car", start=h.now, box=[i * 100, 0, i * 100 + 50, 50]))
            r = review_data(rid, "yard_north", start=h.now, detections=[oid], objects=["car"])
            await h.review("new", r)
            await h.review("end", dict(r, end_time=h.now + 1), r)
            await h.wait(1900)
        await h.finish()
        # pushes at ~0s and ~3800s; the one at ~1900s is throttled.
        assert len([n for n in h.notifier.alerts]) == 2
        assert len([n for n in h.notifier.sent if n.kind == "throttle"]) == 1
    run(scenario())


def test_debounce_safety_net_when_configured():
    async def scenario():
        cfg = EngineConfig.from_dict({"labels": {"person": {"debounce_seconds": 600}}})
        h = Harness(cfg)
        for i in range(2):
            await h.obj(event(f"p{i}", "backyard", "person", start=h.now, box=PERSON_BOX))
            r = review_data(f"r{i}", "backyard", start=h.now, detections=[f"p{i}"], objects=["person"])
            await h.review("new", r)
            await h.review("end", dict(r, end_time=h.now + 1), r)
            await h.wait(200)
        await h.finish()
        assert len([n for n in h.notifier.sent if not n.passive]) == 1
        assert ("suppress", "debounce") in h.sink.actions()
    run(scenario())


def test_severity_upgrade_from_detection_to_alert_triggers():
    async def scenario():
        h = Harness()
        await h.obj(event("p1", "porch", "person", start=T0, box=PERSON_BOX))
        det = review_data("r1", "porch", start=T0, detections=["p1"], objects=["person"], severity="detection")
        await h.review("new", det)
        assert h.notifier.sent == []
        await h.review("update", dict(det, severity="alert"), det)
        assert len(h.notifier.sent) == 1
        await h.finish()
    run(scenario())


def test_detection_level_label_can_be_enabled_by_config():
    async def scenario():
        cfg = EngineConfig.from_dict({"labels": {"deer": {"min_severity": "detection", "settle_seconds": 1}}})
        h = Harness(cfg)
        await h.obj(event("d1", "yard_wide", "deer", start=T0, box=[0, 0, 40, 40]))
        await h.review("new", review_data("r1", "yard_wide", start=T0, detections=["d1"],
                                          objects=["deer"], severity="detection"))
        await h.finish()
        assert len(h.notifier.sent) == 1
        assert h.notifier.sent[0].title == "Deer on Yard Wide"
        # Unset labels fall back to the generic Frigate prompt.
        assert "Describe the deer from the Yard Wide security camera" in h.llm.calls[0][0]
    run(scenario())


def test_label_with_notify_false_is_ignored_and_ai_can_be_disabled():
    async def scenario():
        cfg = EngineConfig.from_dict({"labels": {"car": {"notify": False},
                                                 "package": {"ai": False}}})
        h = Harness(cfg)
        await h.obj(event("c1", "carport", "car", start=T0, box=[0, 0, 9, 9]))
        await h.review("new", review_data("r1", "carport", start=T0, detections=["c1"], objects=["car"]))
        await h.obj(event("k1", "porch", "package", start=T0, box=[0, 0, 9, 9]))
        await h.review("new", review_data("r2", "porch", start=T0, detections=["k1"], objects=["package"]))
        await h.finish()
        assert [n.title for n in h.notifier.sent] == ["Package on Porch"]
        assert h.notifier.sent[0].message == "Package detected on Porch."
        assert h.llm.calls == []
    run(scenario())


def test_shadow_log_only_records_decisions_without_llm():
    async def scenario():
        h = Harness(delivers=False)
        await h.obj(event("p1", "porch", "person", start=T0, box=PERSON_BOX))
        await h.review("new", review_data("r1", "porch", start=T0, detections=["p1"], objects=["person"]))
        await h.finish()
        assert h.llm.calls == []
        push = [d for d in h.sink.items if d["action"] == "push"]
        assert push and push[0]["delivered"] is False and push[0]["title"] == "Person on Porch"
    run(scenario())


def test_unknown_objects_are_looked_up_via_frigate_api():
    async def scenario():
        h = Harness()
        h.frigate.events["p1"] = {"id": "p1", "camera": "porch", "label": "person",
                                  "start_time": T0, "end_time": None, "has_snapshot": True,
                                  "data": {"top_score": 0.9}}
        await h.review("new", review_data("r1", "porch", start=T0, detections=["p1"], objects=["person"]))
        await h.finish()
        assert "/notifications/p1/" in h.notifier.sent[0].data["image"]
    run(scenario())


def test_no_known_objects_falls_back_to_review_preview():
    async def scenario():
        h = Harness()
        await h.review("new", review_data("r1", "porch", start=T0, detections=["zz"], objects=["person"]))
        await h.finish()
        assert "/notifications/r1/review_preview.gif" in h.notifier.sent[0].data["image"]
        assert h.llm.calls == []  # nothing to describe
    run(scenario())


def test_llm_failure_still_sends_template_text():
    async def scenario():
        h = Harness()

        async def boom(prompt, images):
            raise RuntimeError("upstream 500")
        h.llm.describe = boom  # type: ignore[assignment]
        await h.obj(event("c1", "carport", "car", start=T0, box=[0, 0, 9, 9]))
        await h.review("new", review_data("r1", "carport", start=T0, detections=["c1"], objects=["car"]))
        await h.finish()
        assert h.notifier.sent[0].message == "Car detected on Carport."
    run(scenario())


def test_state_round_trip_keeps_dedupe_after_restart():
    async def scenario():
        h = Harness()
        await h.obj(event("c1", "carport", "car", start=T0 - 900, box=PARKED, stationary=True))
        state = h.engine.export_state()
        h2 = Harness()
        h2.engine.import_state(state)
        await h2.wait(60)
        await h2.obj(event("c2", "carport", "car", start=h2.now, box=PARKED, kind="new"))
        await h2.review("new", review_data("r1", "carport", start=h2.now, detections=["c2"], objects=["car"]))
        await h2.finish()
        assert h2.notifier.sent == []
        assert h2.sink.actions() == [("suppress", "stationary")]
    run(scenario())


def test_review_already_pushed_before_restart_is_not_repushed():
    async def scenario():
        h = Harness()
        h.engine.registry.mark_review("r1", T0)
        await h.obj(event("p1", "porch", "person", start=T0, box=PERSON_BOX))
        await h.review("update", review_data("r1", "porch", start=T0, detections=["p1"], objects=["person"]))
        await h.finish()
        assert h.notifier.sent == []
    run(scenario())


def test_rule_defaults_cover_todays_alert_labels():
    cfg = EngineConfig()
    for label in ["person", "car", "package", "amazon", "fedex", "ups", "usps", "bicycle"]:
        assert cfg.rule(label).notify and cfg.rule(label).min_severity == "alert"
    assert cfg.rule("person").settle_seconds == 0
    assert cfg.rule("car").settle_seconds > 0 and cfg.rule("car").ai
    assert cfg.rule("person").priority > cfg.rule("package").priority > cfg.rule("car").priority
    assert cfg.rule("deer") == cfg.labels["*"]
    assert isinstance(cfg.rule("person-verified"), LabelRule) and cfg.rule("person-verified").priority == 100


def test_new_car_joining_a_parked_car_incident_still_alerts():
    async def scenario():
        h = Harness()
        await h.obj(event("c1", "carport", "car", start=T0, box=PARKED, kind="new"))
        r1 = review_data("r1", "carport", start=T0, detections=["c1"], objects=["car"])
        await h.review("new", r1)
        await h.obj(event("c1", "carport", "car", start=T0, box=PARKED, stationary=True))
        await h.wait(15)
        assert h.sink.actions() == [("suppress", "stationary")]
        # A real arrival on the same camera while the parked-car review is open.
        await h.obj(event("c2", "carport", "car", start=h.now, box=[0, 0, 100, 100]))
        await h.review("update", review_data("r1", "carport", start=T0, detections=["c1", "c2"],
                                             objects=["car"]), r1)
        await h.finish()
        assert len(h.notifier.sent) == 1
        assert "/notifications/c2/" in h.notifier.sent[0].data["image"]
    run(scenario())


def test_review_after_unpause_in_same_incident_notifies():
    async def scenario():
        h = Harness()
        h.home.enabled = False
        await h.obj(event("p1", "porch", "person", start=T0, box=PERSON_BOX))
        await h.review("new", review_data("r1", "porch", start=T0, detections=["p1"], objects=["person"]))
        await h.wait(5)
        h.home.enabled = True
        await h.obj(event("p2", "front_door", "person", start=h.now, box=PERSON_BOX))
        await h.review("new", review_data("r2", "front_door", start=h.now, detections=["p2"],
                                          objects=["person"]))
        # Same review updating with nothing new does not re-decide.
        await h.review("update", review_data("r2", "front_door", start=h.now, detections=["p2"],
                                             objects=["person"]))
        await h.finish()
        assert [a for a, _ in h.sink.actions()].count("push") == 1
        assert h.sink.actions()[0] == ("suppress", "paused")
    run(scenario())


# --------------------------------------------------------------------------
# Latency-bound defaults, fold-in after the push, timing records

def test_budget_and_settle_defaults():
    from frigate_event_processor.settings import settings_from_dict
    cfg = EngineConfig()
    for label in ["car", "package", "amazon", "ups", "usps", "fedex", "dhl", "bicycle", "deer"]:
        assert cfg.rule(label).settle_seconds == 2.0, label
    assert cfg.rule("person").settle_seconds == 0
    assert cfg.alert_budget_seconds == 5.0
    assert cfg.merge_window_seconds == 30.0
    custom = settings_from_dict({"engine": {"alert_budget_seconds": 4,
                                            "labels": {"car": {"settle_seconds": 1}}}}).engine
    assert custom.alert_budget_seconds == 4.0 and custom.rule("car").settle_seconds == 1.0
    for removed in ({"labels": {"person": {"update_delay_seconds": 3}}},
                    {"labels": {"car": {"wait_seconds": 3}}}):
        try:
            EngineConfig.from_dict(removed)
        except ValueError:
            pass
        else:
            raise AssertionError(f"{removed} should be rejected")


def test_car_settles_two_seconds_then_pushes_with_text_and_timing():
    async def scenario():
        h = Harness()
        h.llm.delay = 1.0
        await h.obj(event("c1", "carport", "car", start=T0, box=[0, 0, 100, 100]))
        await h.wait(0.5)  # engine sees the review 0.5 s after Frigate started it
        await h.review("new", review_data("r1", "carport", start=T0, detections=["c1"], objects=["car"]))
        await h.wait(1.9)
        assert h.llm.calls == []  # still settling
        await h.wait(0.2)
        assert len(h.llm.calls) == 1 and h.notifier.sent == []
        await h.wait(1.0)
        assert len(h.notifier.sent) == 1
        assert h.notifier.sent[0].message == "A person walks up to the door."  # fake LLM text
        await h.finish()
        assert len(h.notifier.sent) == 1
        t = [d for d in h.sink.items if d["action"] == "push"][0]["timing"]
        assert t["budget"] == 5.0 and t["wait"] == 2.0 and t["llm"] == 1.0
        assert t["llm_outcome"] == "ok"
        assert t["since_trigger"] == 3.0 and t["since_review_start"] == 3.5
    run(scenario())


def test_llm_gets_what_is_left_of_the_budget_then_push_goes_without_text():
    async def scenario():
        h = Harness()
        h.llm.delay = 30.0
        await h.obj(event("c1", "carport", "car", start=T0, box=[0, 0, 100, 100]))
        await h.review("new", review_data("r1", "carport", start=T0, detections=["c1"], objects=["car"]))
        await h.wait(4.9)
        assert h.notifier.sent == []
        await h.wait(0.2)  # 2 s settle + 3 s left for the LLM = 5 s
        assert len(h.notifier.sent) == 1
        assert h.notifier.sent[0].message == "Car detected on Carport."
        await h.finish()
        assert len(h.notifier.sent) == 1  # no follow-up once the text was missed
        t = [d for d in h.sink.items if d["action"] == "push"][0]["timing"]
        assert t["llm_outcome"] == "timeout" and t["llm"] == 3.0 and t["since_trigger"] == 5.0
    run(scenario())


def test_person_budget_is_all_for_the_llm():
    async def scenario():
        h = Harness()
        h.llm.delay = 4.5
        await h.obj(event("p1", "porch", "person", start=T0, box=PERSON_BOX))
        await h.review("new", review_data("r1", "porch", start=T0, detections=["p1"], objects=["person"]))
        await h.finish()
        assert [n.message for n in h.notifier.sent] == ["A person walks up to the door."]
        t = [d for d in h.sink.items if d["action"] == "push"][0]["timing"]
        assert t["wait"] == 0.0 and t["llm"] == 4.5 and t["since_trigger"] == 4.5
    run(scenario())


def test_slow_snapshot_falls_back_to_the_thumbnail_after_one_second():
    async def scenario():
        h = Harness()
        h.frigate.snapshot_delay = 4.0  # Frigate out of memory: snapshot API crawls
        h.llm.delay = 2.0
        await h.obj(event("p1", "porch", "person", start=T0, box=PERSON_BOX))
        await h.review("new", review_data("r1", "porch", start=T0, detections=["p1"], objects=["person"]))
        await h.finish()
        assert h.notifier.sent[0].message == "A person walks up to the door."
        assert h.llm.calls[0][1] == [b"\xff\xd8thumb-p1"]
        t = [d for d in h.sink.items if d["action"] == "push"][0]["timing"]
        assert t["image"] == 1.0 and t["image_source"] == "thumbnail"
        assert t["llm_outcome"] == "ok" and t["since_trigger"] == 3.0
        assert h.engine.stats["image_thumbnail"] == 1
    run(scenario())


def test_fast_snapshot_is_preferred_over_the_thumbnail():
    async def scenario():
        h = Harness()
        await h.obj(event("p1", "porch", "person", start=T0, box=PERSON_BOX))
        await h.review("new", review_data("r1", "porch", start=T0, detections=["p1"], objects=["person"]))
        await h.finish()
        assert h.llm.calls[0][1] == [b"\xff\xd8jpeg-p1"]
        t = [d for d in h.sink.items if d["action"] == "push"][0]["timing"]
        assert t["image_source"] == "snapshot" and t["image"] == 0.0
    run(scenario())


def test_failed_snapshot_uses_the_thumbnail_at_once():
    async def scenario():
        h = Harness()
        h.frigate.snapshot_error = RuntimeError("502")
        await h.obj(event("p1", "porch", "person", start=T0, box=PERSON_BOX))
        await h.review("new", review_data("r1", "porch", start=T0, detections=["p1"], objects=["person"]))
        await h.finish()
        t = [d for d in h.sink.items if d["action"] == "push"][0]["timing"]
        assert t["image_source"] == "thumbnail" and t["image"] == 0.0
    run(scenario())


def test_ai_gets_a_floor_when_frigate_is_slow():
    async def scenario():
        h = Harness()
        h.frigate.snapshot_delay = 4.0
        h.frigate.thumbnail_delay = 1.2  # first image at 1.2 s
        h.llm.delay = 2.4
        await h.obj(event("c1", "carport", "car", start=T0, box=[0, 0, 100, 100]))
        await h.review("new", review_data("r1", "carport", start=T0, detections=["c1"], objects=["car"]))
        await h.finish()
        # settle 2 + image 1.2 leaves 1.8 s of the 5 s budget; the AI still
        # gets its 2.5 s floor, so the push lands at 5.6 s with the text.
        assert h.notifier.sent[0].message == "A person walks up to the door."
        t = [d for d in h.sink.items if d["action"] == "push"][0]["timing"]
        assert t["image"] == 1.2 and t["llm"] == 2.4 and t["llm_outcome"] == "ok"
        assert t["since_trigger"] == 5.6
    run(scenario())


def test_no_image_within_the_image_timeout_pushes_without_text():
    async def scenario():
        h = Harness()
        h.frigate.snapshot_delay = 9.0
        h.frigate.thumbnail_delay = 9.0
        await h.obj(event("p1", "porch", "person", start=T0, box=PERSON_BOX))
        await h.review("new", review_data("r1", "porch", start=T0, detections=["p1"], objects=["person"]))
        await h.finish()
        assert h.llm.calls == []
        assert h.notifier.sent[0].message == "Person detected on Porch."
        t = [d for d in h.sink.items if d["action"] == "push"][0]["timing"]
        assert t["image"] == 1.5 and t["llm_outcome"] == "no_image" and t["since_trigger"] == 1.5
    run(scenario())


def test_budget_is_configurable():
    async def scenario():
        cfg = EngineConfig.from_dict({"alert_budget_seconds": 8,
                                      "labels": {"car": {"settle_seconds": 3}}})
        h = Harness(cfg)
        h.llm.delay = 4.5
        await h.obj(event("c1", "carport", "car", start=T0, box=[0, 0, 100, 100]))
        await h.review("new", review_data("r1", "carport", start=T0, detections=["c1"], objects=["car"]))
        await h.finish()
        assert h.notifier.sent[0].message == "A person walks up to the door."
        t = [d for d in h.sink.items if d["action"] == "push"][0]["timing"]
        assert t["budget"] == 8.0 and t["wait"] == 3.0 and t["since_trigger"] == 7.5
    run(scenario())


def test_later_camera_after_car_push_is_folded_silently():
    async def scenario():
        h = Harness()
        await h.obj(event("c1", "carport", "car", start=T0, box=[0, 0, 100, 100]))
        r1 = review_data("r1", "carport", start=T0, detections=["c1"], objects=["car"])
        await h.review("new", r1)
        await h.wait(5)
        assert len(h.notifier.sent) == 1
        # The same car shows up on another carport-group camera afterwards.
        await h.obj(event("c9", "carport_side", "car", start=h.now, box=[0, 0, 80, 80]))
        r2 = review_data("r2", "carport_side", start=h.now, detections=["c9"], objects=["car"],
                         zones=["neighbors_yard"])
        await h.review("new", r2)
        await h.finish()
        assert [n.passive for n in h.notifier.sent] == [False, True]
        fold = h.notifier.sent[1]
        assert fold.data["tag"] == "frigate-r1"
        assert fold.message == h.notifier.sent[0].message  # keeps the AI text
        assert len(h.llm.calls) == 1  # no new LLM call for the fold
        assert ("update", "merged") in h.sink.actions()
        # Further updates of the already-folded review do not fold again.
        before = len(h.notifier.sent)
        await h.review("update", dict(r2), r2)
        await h.finish()
        assert len(h.notifier.sent) == before
    run(scenario())


def test_review_after_end_within_merge_window_folds_and_object_is_then_known():
    async def scenario():
        h = Harness()
        await h.obj(event("p1", "porch", "person", start=T0, box=PERSON_BOX))
        r1 = review_data("r1", "porch", start=T0, detections=["p1"], objects=["person"])
        await h.review("new", r1)
        await h.wait(5)
        await h.review("end", dict(r1, end_time=h.now), r1)
        await h.wait(20)  # inside the 30 s merge window
        await h.obj(event("p2", "front_steps", "person", start=h.now, box=PERSON_BOX))
        r2 = review_data("r2", "front_steps", start=h.now, detections=["p2"], objects=["person"])
        await h.review("new", r2)
        await h.review("end", dict(r2, end_time=h.now + 2), r2)
        await h.finish()
        assert [n.passive for n in h.notifier.sent] == [False, True]
        assert {n.data["tag"] for n in h.notifier.sent} == {"frigate-r1"}
        assert h.sink.actions()[-1] == ("update", "merged")
        # Long after, the same tracked person p2 in a new review is a duplicate.
        await h.wait(300)
        await h.review("new", review_data("r3", "front_steps", start=h.now, detections=["p2"],
                                          objects=["person"]))
        await h.finish()
        assert len([n for n in h.notifier.sent if not n.passive]) == 1
        assert h.sink.actions()[-1] == ("suppress", "duplicate")
    run(scenario())


def test_camera_joining_after_person_push_folds_silently():
    async def scenario():
        h = Harness()
        await h.obj(event("p1", "porch", "person", start=T0, box=PERSON_BOX))
        await h.review("new", review_data("r1", "porch", start=T0, detections=["p1"], objects=["person"]))
        await h.wait(1)
        await h.obj(event("p2", "front_door", "person", start=h.now, box=PERSON_BOX))
        await h.review("new", review_data("r2", "front_door", start=h.now, detections=["p2"],
                                          objects=["person"]))
        await h.finish()
        # One alerting push with text, then a silent refresh for the new camera.
        assert [n.passive for n in h.notifier.sent] == [False, True]
        assert h.notifier.sent[1].message == h.notifier.sent[0].message
        assert h.notifier.sent[1].data["push"] == {"interruption-level": "passive", "sound": "none"}
        assert len(h.llm.calls) == 1
        assert h.sink.actions()[-1] == ("update", "merged")
    run(scenario())


def test_folds_are_capped_and_respect_pause():
    async def scenario():
        h = Harness()
        await h.obj(event("c1", "yard_wide", "car", start=T0, box=[0, 0, 10, 10]))
        await h.review("new", review_data("r1", "yard_wide", start=T0, detections=["c1"], objects=["car"]))
        await h.wait(5)
        cams = ["side_yard", "side_yard_back", "yard_north", "yard_wide", "side_yard"]
        for i, cam in enumerate(cams):
            await h.obj(event(f"x{i}", cam, "car", start=h.now, box=[20 * i, 0, 20 * i + 10, 10]))
            await h.review("new", review_data(f"rx{i}", cam, start=h.now, detections=[f"x{i}"],
                                              objects=["car"]))
            await h.wait(2)
        await h.finish()
        assert [n.passive for n in h.notifier.sent] == [False, True, True, True]
        h.home.enabled = False
        await h.obj(event("y1", "side_yard", "car", start=h.now, box=[0, 50, 10, 60]))
        await h.review("new", review_data("ry", "side_yard", start=h.now, detections=["y1"], objects=["car"]))
        await h.finish()
        assert len(h.notifier.sent) == 4
    run(scenario())


def test_no_fold_while_paused_or_silenced():
    async def scenario():
        h = Harness()
        await h.obj(event("c1", "carport", "car", start=T0, box=[0, 0, 10, 10]))
        await h.review("new", review_data("r1", "carport", start=T0, detections=["c1"], objects=["car"]))
        await h.wait(5)
        h.home.silenced = {"carport": h.now + 1800}
        await h.obj(event("c2", "carport_side", "car", start=h.now, box=[0, 0, 10, 10]))
        await h.review("new", review_data("r2", "carport_side", start=h.now, detections=["c2"],
                                          objects=["car"]))
        await h.finish()
        assert len(h.notifier.sent) == 1
    run(scenario())
