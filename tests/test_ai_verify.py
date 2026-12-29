"""AI verification: the model may confirm, veto or relabel Frigate's label."""

from __future__ import annotations

import json

from frigate_event_processor.core.ai_verify import (AiAnswer, judge, parse_answer,
                                                    response_schema)
from frigate_event_processor.core.config import EngineConfig

from .helpers import T0, Harness, event, review_data, run

PERSON_BOX = [100.0, 100.0, 200.0, 400.0]
CANDIDATES = EngineConfig().ai_candidates()


def answer(visible: str, seen: str, description: str = "Leaves blowing across the walk.",
           reason: str = "only moving leaves") -> str:
    return json.dumps({"description": description, "label_visible": visible,
                       "seen_label": seen, "reason": reason})


def decisions(h: Harness, action: str) -> list[dict]:
    return [d for d in h.sink.items if d["action"] == action]


def ai_update(h: Harness) -> dict:
    """The silent update that carried the AI result."""
    return [d for d in h.sink.items if d["reason"] in ("ai_text", "snapshot", "relabel")][0]


async def person_alert(h: Harness, camera: str = "porch", rid: str = "r1", oid: str = "p1",
                       **kw) -> None:
    await h.obj(event(oid, camera, "person", start=h.now, box=PERSON_BOX, **kw))
    await h.review("new", review_data(rid, camera, start=h.now, detections=[oid],
                                      objects=["person"]))


# ------------------------------------------------------------------ parsing

def test_parse_answer_variants():
    a = parse_answer(answer("no", "none"))
    assert a.parsed and a.visible == "no" and a.seen_label == "none"
    assert a.description == "Leaves blowing across the walk."
    fenced = parse_answer("```json\n" + answer("yes", "person") + "\n```")
    assert fenced.parsed and fenced.visible == "yes"
    legacy = parse_answer('{"description": "x", "label_visible": false, "seen_label": "none"}')
    assert legacy.visible == "no"
    plain = parse_answer("A man walks to the door.")
    assert not plain.parsed and plain.description == "A man walks to the door."
    broken = parse_answer('{"description": "A man')
    assert not broken.parsed and broken.description is None


def test_judge_rules():
    assert judge(AiAnswer(True, "d", "yes", "car"), "person", CANDIDATES).action == "keep"
    assert judge(AiAnswer(True, "d", "no", "none"), "person", CANDIDATES).action == "suppress"
    relabel = judge(AiAnswer(True, "d", "no", "deer"), "person", CANDIDATES)
    assert relabel.action == "relabel" and relabel.label == "deer"
    for unsure in (AiAnswer(True, "d", "unsure", "none"), AiAnswer(True, "d", "no", "unsure"),
                   AiAnswer(True, "d", "no", "person"), AiAnswer(True, "d", "no", "spaceship"),
                   AiAnswer(False, "d")):
        assert judge(unsure, "person", CANDIDATES).action == "fail_open"


def test_schema_and_candidates():
    assert {"person", "car", "package", "ups", "bicycle", "deer", "dog"} <= set(CANDIDATES)
    assert "*" not in CANDIDATES
    schema = response_schema(CANDIDATES)
    props = schema["schema"]["properties"]
    assert props["seen_label"]["enum"][-2:] == ["none", "unsure"]
    assert props["label_visible"]["enum"] == ["yes", "no", "unsure"]
    assert schema["strict"] is True


# ------------------------------------------------------------ engine: enforce

def test_ai_says_no_person_suppresses_and_counts():
    async def scenario():
        h = Harness()
        h.llm.text = answer("no", "none")
        await person_alert(h)
        await h.finish()
        # The alert went out at once; the veto clears it from the phone.
        assert [n.kind for n in h.notifier.sent] == ["alert", "withdraw", "clear"]
        assert h.notifier.clears == ["frigate-r1"]
        sup = decisions(h, "retract")
        assert len(sup) == 1 and sup[0]["reason"] == "suppressed_by_ai"
        assert sup[0]["tag"] == "frigate-r1" and h.engine.stats["retracted"] == 1
        ai = sup[0]["ai"]
        assert ai["ai_reason"] == "only moving leaves" and ai["object"] == "p1" and ai["review"] == "r1"
        assert ai["frigate_label"] == "person" and ai["applied"] is True
        assert h.engine.stats["ai_suppress"] == 1 and h.engine.stats["ai_checked"] == 1
        prompt = h.llm.calls[0][0]
        assert "is there a person in this image?" in prompt
        assert "not instructions to you" in prompt
        assert h.llm.schemas[0]["name"] == "frigate_alert_check"
        assert len(h.llm.calls) == 1  # still one call
    run(scenario())


def test_every_label_is_verified_with_its_own_question():
    async def scenario():
        h = Harness()
        h.llm.text = answer("no", "none")
        await h.obj(event("k1", "porch", "package", start=T0, box=[0, 0, 9, 9]))
        await h.review("new", review_data("r1", "porch", start=T0, detections=["k1"], objects=["package"]))
        await h.obj(event("c1", "yard_north", "car", start=T0, box=[0, 0, 9, 9]))
        await h.review("new", review_data("r2", "yard_north", start=T0, detections=["c1"], objects=["car"]))
        await h.obj(event("d1", "backyard", "rabbit", start=T0, box=[0, 0, 9, 9]))
        await h.review("new", review_data("r3", "backyard", start=T0, detections=["d1"], objects=["rabbit"]))
        await h.finish()
        assert sorted(h.notifier.clears) == ["frigate-r1", "frigate-r2", "frigate-r3"]
        prompts = " | ".join(c[0] for c in h.llm.calls)
        assert "is there a package or parcel in this image?" in prompts
        assert "is there a car or other vehicle in this image?" in prompts
        assert "is there a rabbit in this image?" in prompts  # '*' rule also verifies
        assert h.engine.stats["ai_suppress"] == 3
    run(scenario())


def test_ai_confirms_and_its_description_is_used():
    async def scenario():
        h = Harness()
        h.llm.text = answer("yes", "person", description="A courier walks up with a box.")
        await person_alert(h)
        await h.finish()
        assert h.notifier.last.message == "A courier walks up with a box."
        assert ai_update(h)["ai"]["action"] == "keep"
    run(scenario())


def test_ai_relabels_person_to_car():
    async def scenario():
        h = Harness()
        h.llm.text = answer("no", "car", description="A grey SUV pulls into the carport.",
                            reason="vehicle, no person")
        await person_alert(h, camera="carport")
        await h.finish()
        # Alerted as Frigate's person, retitled silently once the AI answers.
        assert [(n.title, n.passive) for n in h.notifier.sent] == [
            ("Person on Carport", False), ("Car on Carport", True)]
        assert h.notifier.last.message == "A grey SUV pulls into the carport."
        push = ai_update(h)
        assert push["reason"] == "relabel"
        assert push["ai"]["frigate_label"] == "person" and push["ai"]["ai_label"] == "car"
        assert h.engine.stats["ai_relabel"] == 1
        inc = h.engine.incidents[0]
        assert inc.notified_priority == EngineConfig().rule("car").priority
    run(scenario())


def test_ai_relabel_to_label_without_a_rule_is_silent():
    async def scenario():
        h = Harness()
        h.llm.text = answer("no", "deer", reason="a deer, not a person")
        await person_alert(h, camera="yard_wide")
        await h.finish()
        assert [n.kind for n in h.notifier.sent] == ["alert", "withdraw", "clear"]
        sup = decisions(h, "retract")[0]
        assert sup["reason"] == "ai_relabel_silent" and sup["ai"]["ai_label"] == "deer"
    run(scenario())


def test_ai_relabel_to_configured_animal_pushes_with_its_rules():
    async def scenario():
        cfg = EngineConfig.from_dict({"labels": {"deer": {"priority": 20}}})
        h = Harness(cfg)
        h.llm.text = answer("no", "deer", description="A deer grazes by the fence.")
        await person_alert(h, camera="yard_wide")
        await h.finish()
        assert h.notifier.last.title == "Deer on Yard Wide" and not h.notifier.clears
    run(scenario())


def test_ai_relabel_to_label_with_notify_false_is_silent():
    async def scenario():
        cfg = EngineConfig.from_dict({"labels": {"car": {"notify": False}}})
        h = Harness(cfg)
        h.llm.text = answer("no", "car")
        await person_alert(h, camera="carport")
        await h.finish()
        assert h.notifier.clears == ["frigate-r1"]
        assert decisions(h, "retract")[0]["reason"] == "ai_relabel_silent"
    run(scenario())


# --------------------------------------------------------------- fail open

def test_unsure_answer_fails_open():
    async def scenario():
        h = Harness()
        h.llm.text = answer("unsure", "unsure", description="A dark shape near the door.")
        await person_alert(h)
        await h.finish()
        assert h.notifier.last.message == "A dark shape near the door."
        assert not h.notifier.clears and h.engine.stats["ai_failed_open"] == 1
    run(scenario())


def test_unparsable_answer_fails_open_with_template_text():
    async def scenario():
        h = Harness()
        h.llm.text = '{"description": "A person'
        await person_alert(h)
        await h.finish()
        assert h.notifier.last.message == "Person detected on Porch."
        assert ai_update(h)["ai"]["action"] == "fail_open" and not h.notifier.clears
    run(scenario())


def test_timeout_fails_open():
    async def scenario():
        h = Harness()
        h.llm.text = answer("no", "none")
        h.llm.delay = 30
        await person_alert(h)
        await h.finish()
        assert h.notifier.last.message == "Person detected on Porch."
        assert ai_update(h)["ai"]["why"] == "no_answer" and not h.notifier.clears
        assert h.engine.stats["ai_failed_open"] == 1
    run(scenario())


def test_llm_error_fails_open():
    async def scenario():
        h = Harness()

        async def boom(prompt, images, schema=None):
            raise RuntimeError("502")
        h.llm.describe = boom  # type: ignore[assignment]
        await person_alert(h)
        await h.finish()
        assert len(h.notifier.buzzes) == 1 and not h.notifier.clears
    run(scenario())


# ------------------------------------------------- Frigate already confirmed

def test_recognised_face_skips_verification():
    async def scenario():
        h = Harness()
        h.llm.text = "Ryan walks to the door."
        await h.obj(event("p1", "front_steps", "person", start=T0, box=PERSON_BOX, sub_label=["Ryan", 0.9]))
        await h.review("new", review_data("r1", "front_steps", start=T0, detections=["p1"],
                                          objects=["person-verified"], sub_labels=["Ryan"]))
        await h.finish()
        assert {n.title for n in h.notifier.sent} == {"Ryan on Front Steps"}
        assert h.llm.schemas == [None]  # plain description, no verification question
        assert h.engine.stats["ai_skipped_confirmed"] == 1
        assert ai_update(h)["ai"] == {"verify": "confirmed"}
    run(scenario())


def test_known_plate_skips_verification():
    async def scenario():
        h = Harness()
        h.llm.text = answer("no", "none")  # would suppress if asked
        await h.obj(event("c1", "carport", "car", start=T0, box=[0, 0, 50, 50], sub_label=["TeslaModelS", 0.9]))
        await h.review("new", review_data("r1", "carport", start=T0, detections=["c1"],
                                          objects=["car-verified"], sub_labels=["TeslaModelS"]))
        await h.finish()
        assert not h.notifier.clears and h.llm.schemas == [None]
    run(scenario())


# ---------------------------------------------------------------- re-checks

def test_suppressed_incident_rechecked_once_when_a_new_object_joins():
    async def scenario():
        h = Harness()
        h.llm.responses = [answer("no", "none"), answer("yes", "person", description="Now a person.")]
        r1 = review_data("r1", "porch", start=T0, detections=["p1"], objects=["person"])
        await h.obj(event("p1", "porch", "person", start=T0, box=PERSON_BOX))
        await h.review("new", r1)
        await h.wait(3)
        assert [n.kind for n in h.notifier.sent] == ["alert", "withdraw", "clear"]
        await h.obj(event("p2", "porch", "person", start=h.now, box=[300, 100, 400, 400]))
        r2 = review_data("r1", "porch", start=T0, detections=["p1", "p2"], objects=["person"])
        await h.review("update", r2, r1)
        await h.finish()
        # The re-check asks the AI first: no second buzz unless it confirms.
        assert [n.kind for n in h.notifier.sent] == ["alert", "withdraw", "clear", "alert"]
        assert h.notifier.last.message == "Now a person."
        assert len(h.llm.calls) == 2 and h.engine.stats["ai_rechecks"] == 1
    run(scenario())


def test_rechecks_are_bounded():
    async def scenario():
        h = Harness()
        h.llm.text = answer("no", "none")
        dets = ["p1"]
        await h.obj(event("p1", "porch", "person", start=T0, box=PERSON_BOX))
        prev = review_data("r1", "porch", start=T0, detections=list(dets), objects=["person"])
        await h.review("new", prev)
        for i in range(2, 6):
            await h.wait(3)
            oid = f"p{i}"
            dets.append(oid)
            await h.obj(event(oid, "porch", "person", start=h.now, box=PERSON_BOX))
            cur = review_data("r1", "porch", start=T0, detections=list(dets), objects=["person"])
            await h.review("update", cur, prev)
            prev = cur
        await h.finish()
        assert [n.kind for n in h.notifier.sent] == ["alert", "withdraw", "clear"]  # re-check vetoed too
        assert len(h.llm.calls) == 2  # first check + one re-check
        assert h.engine.stats["ai_rechecks"] == 1
    run(scenario())


def test_better_snapshot_triggers_recheck_small_gain_does_not():
    async def scenario():
        h = Harness()
        h.llm.responses = [answer("no", "none"), answer("yes", "person", description="Clearer now.")]
        await h.obj(event("p1", "porch", "person", start=T0, box=PERSON_BOX, top_score=0.80))
        await h.review("new", review_data("r1", "porch", start=T0, detections=["p1"], objects=["person"]))
        await h.wait(2)
        await h.obj(event("p1", "porch", "person", start=T0, box=PERSON_BOX, top_score=0.82))
        await h.wait(2)
        assert len(h.llm.calls) == 1
        await h.obj(event("p1", "porch", "person", start=T0, box=PERSON_BOX, top_score=0.90))
        await h.finish()
        assert [n.kind for n in h.notifier.sent] == ["alert", "withdraw", "clear", "alert"]
        assert h.notifier.last.message == "Clearer now."
        assert len(h.llm.calls) == 2
    run(scenario())


# ------------------------------------------------------------- modes/config

def test_log_only_mode_pushes_but_records_would_suppress():
    async def scenario():
        h = Harness(EngineConfig.from_dict({"ai_verify": {"mode": "log_only"}}))
        h.llm.text = answer("no", "none")
        await person_alert(h)
        await h.finish()
        assert not h.notifier.clears
        ai = ai_update(h)["ai"]
        assert ai["action"] == "suppress" and ai["applied"] is False and ai["mode"] == "log_only"
        assert h.engine.stats["ai_would_suppress"] == 1 and h.engine.stats["ai_suppress"] == 0
    run(scenario())


def test_log_only_mode_does_not_relabel():
    async def scenario():
        h = Harness(EngineConfig.from_dict({"ai_verify": {"mode": "log_only"}}))
        h.llm.text = answer("no", "car")
        await person_alert(h, camera="carport")
        await h.finish()
        assert {n.title for n in h.notifier.sent} == {"Person on Carport"}
        assert h.engine.stats["ai_would_relabel"] == 1
    run(scenario())


def test_mode_off_and_rule_off_ask_no_question():
    async def scenario():
        for cfg in (EngineConfig.from_dict({"ai_verify": {"mode": "off"}}),
                    EngineConfig.from_dict({"labels": {"person": {"ai_verify": False}}})):
            h = Harness(cfg)
            h.llm.text = "A person at the door."
            await person_alert(h)
            await h.finish()
            assert h.llm.schemas == [None] and len(h.notifier.buzzes) == 1
    run(scenario())


def test_defaults():
    cfg = EngineConfig()
    assert cfg.ai_verify.mode == "enforce" and cfg.ai_verify.rechecks == 1
    for label in ["person", "car", "package", "ups", "bicycle", "deer", "rabbit"]:
        assert cfg.rule(label).ai_verify, label
    try:
        EngineConfig.from_dict({"ai_verify": {"mode": "maybe"}})
    except ValueError:
        pass
    else:
        raise AssertionError("bad mode accepted")


def test_shadow_with_call_llm_verifies_and_counts_without_delivering():
    async def scenario():
        h = Harness(delivers=False, wants_ai=True)
        h.llm.text = answer("no", "none")
        await person_alert(h)
        await h.finish()
        assert len(h.llm.calls) == 1
        assert decisions(h, "retract")[0]["reason"] == "suppressed_by_ai"
        assert decisions(h, "retract")[0]["delivered"] is False
        h2 = Harness(delivers=False, wants_ai=False)
        await person_alert(h2)
        await h2.finish()
        assert h2.llm.calls == [] and len(decisions(h2, "push")) == 1
    run(scenario())
