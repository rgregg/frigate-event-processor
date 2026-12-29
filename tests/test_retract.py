"""Retraction: a silent same-tag "withdrawn" replacement, then the clear.

iOS handles clear_notification as a background push, which it may delay or
drop (budget, Low Power Mode, an app swiped away). The replacement is an
ordinary push on the same tag, so the false alert text never stands even
when the clear does not land. This holds through ticker.notify too: Ticker
keeps our explicit data.tag, so ticker.clear_notification (Ticker's own
smart tag) is not used.
"""

from __future__ import annotations

import json

import httpx
import pytest

from frigate_event_processor.adapters.home_assistant import (HomeAssistantClient,
                                                             HomeAssistantNotifier)
from frigate_event_processor.core.config import EngineConfig
from frigate_event_processor.core.notification import build_withdrawal

from .helpers import T0, Harness, event, review_data, run

PERSON_BOX = [100.0, 100.0, 200.0, 400.0]
PARKED = [500.0, 300.0, 900.0, 600.0]


def ai_no(description: str = "Leaves blowing across the walk.") -> str:
    return json.dumps({"description": description, "label_visible": "no",
                       "seen_label": "none", "reason": "only leaves"})


def config(**kw) -> EngineConfig:
    return EngineConfig(frigate_public_url="https://frigate.dibbleapps.com",
                        ha_public_url="https://ha.dibbleapps.com", **kw)


async def person_alert(h: Harness, camera: str = "porch") -> None:
    await h.obj(event("p1", camera, "person", start=h.now, box=PERSON_BOX))
    await h.review("new", review_data("r1", camera, start=h.now, detections=["p1"],
                                      objects=["person"]))


def test_ai_veto_replaces_silently_then_clears():
    async def scenario():
        h = Harness(config(category="Cabin"))
        h.llm.text = ai_no()
        await person_alert(h)
        await h.finish()
        alert, withdraw, clear = h.notifier.sent
        assert (alert.kind, withdraw.kind, clear.kind) == ("alert", "withdraw", "clear")
        # Same tag as the alert, so iOS replaces it in place.
        assert withdraw.tag == clear.tag == alert.tag == "frigate-r1"
        assert withdraw.title == f"{alert.title} (withdrawn)" == "Person on Porch (withdrawn)"
        assert withdraw.message == "Withdrawn: the AI check found nothing to alert on."
        assert withdraw.passive and withdraw.category == "Cabin"
        assert withdraw.data["push"] == {"interruption-level": "passive", "sound": "none"}
        assert withdraw.data["alert_once"] is True
        assert "image" not in withdraw.data and "actions" not in withdraw.data
        assert withdraw.data["url"] == "https://frigate.dibbleapps.com/review?id=r1"
        payload = withdraw.service_payload()
        assert payload["critical"] is False and payload["actions"] == "none"
        assert clear.message == "clear_notification" and clear.title == ""
        # Neither counts as a push or a silent update.
        assert h.engine.stats["retracted"] == 1 and h.engine.stats["updates"] == 0
    run(scenario())


def test_stationary_retraction_says_it_was_parked():
    async def scenario():
        h = Harness()
        await h.obj(event("c1", "carport", "car", start=T0, box=PARKED, kind="new"))
        await h.review("new", review_data("r1", "carport", start=T0, detections=["c1"],
                                          objects=["car"]))
        await h.obj(event("c1", "carport", "car", start=T0, box=[502, 301, 899, 601],
                          stationary=True))
        await h.finish()
        withdraw = [n for n in h.notifier.sent if n.kind == "withdraw"]
        assert len(withdraw) == 1
        assert withdraw[0].title == "Car on Carport (withdrawn)"
        assert withdraw[0].message == "Withdrawn: it was already parked there."
    run(scenario())


def test_clear_still_goes_out_if_the_task_is_cancelled_mid_withdrawal():
    """The retraction has already undone the incident's state, so a
    cancellation (e.g. a higher-priority label escalating) while the
    withdrawal is in flight must not lose the clear."""
    async def scenario():
        h = Harness()
        h.llm.text = ai_no()
        sent = h.notifier.sent
        orig = h.notifier.send

        async def slow_send(note):
            if note.kind == "withdraw":
                await h.clock.sleep(1)
            await orig(note)
        h.notifier.send = slow_send
        await person_alert(h)
        for _ in range(20):  # until the withdrawal is in flight
            await h.clock.advance(0.5)
            if h.engine.tasks and len(sent) == 1 and h.llm.calls:
                break
        for task in list(h.engine.tasks):
            task.cancel()
        await h.finish()
        assert [n.kind for n in sent] == ["alert", "withdraw", "clear"]
    run(scenario())


def test_retract_mode_clear_keeps_the_old_behaviour():
    async def scenario():
        h = Harness(config(retract_mode="clear"))
        h.llm.text = ai_no()
        await person_alert(h)
        await h.finish()
        assert [n.kind for n in h.notifier.sent] == ["alert", "clear"]
        assert h.notifier.clears == ["frigate-r1"]
    run(scenario())


def test_retract_mode_from_yaml_and_validation():
    assert EngineConfig().retract_mode == "replace_then_clear"
    assert EngineConfig.from_dict({"retract_mode": "clear"}).retract_mode == "clear"
    assert EngineConfig.from_dict({}).retract_mode == "replace_then_clear"
    with pytest.raises(ValueError, match="retract_mode"):
        EngineConfig.from_dict({"retract_mode": "dismiss"})


def test_withdrawal_without_a_known_title():
    note = build_withdrawal(EngineConfig(), tag="frigate-r9", title=None, review_id="r9",
                            reason="ai")
    assert note.title == "Alert withdrawn" and note.tag == "frigate-r9"


def _ha(handler) -> HomeAssistantClient:
    transport = httpx.MockTransport(handler)
    return HomeAssistantClient("http://ha", "tok",
                               client=httpx.AsyncClient(base_url="http://ha", transport=transport))


def test_withdrawal_payload_through_ticker_and_plain_notify():
    """Through ticker.notify: category routes it, actions none stops Ticker
    adding its action set, critical false keeps it passive. Through
    notify.mobile_app_*: the Ticker-only keys are dropped."""
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json=[])

    note = build_withdrawal(EngineConfig(category="Cabin"), tag="frigate-r1",
                            title="Person on West", review_id="r1", reason="ai")

    async def scenario():
        await HomeAssistantNotifier(_ha(handler), "ticker.notify").send(note)
        await HomeAssistantNotifier(_ha(handler), "notify.mobile_app_phone").send(note)
    run(scenario())
    (tpath, ticker), (ppath, plain) = seen
    assert tpath == "/api/services/ticker/notify"
    assert ticker["category"] == "Cabin" and ticker["title"] == "Person on West (withdrawn)"
    assert ticker["actions"] == "none" and ticker["critical"] is False
    assert ticker["data"]["tag"] == "frigate-r1"
    assert ticker["data"]["push"] == {"interruption-level": "passive", "sound": "none"}
    assert ppath == "/api/services/notify/mobile_app_phone"
    assert not {"category", "critical", "actions"} & set(plain)
    assert plain["data"] == ticker["data"]


def test_escalation_during_a_retraction_pushes_after_the_clear():
    """A person joining while the parked car's withdrawal is still being sent
    cancels the car's task; the person's alert must wait for the clear so
    the clear (same tag) cannot remove it."""
    async def scenario():
        h = Harness()
        h.home.silenced = {}
        sent = h.notifier.sent
        orig = h.notifier.send
        in_flight = []

        async def slow_send(note):
            if note.kind == "withdraw":
                in_flight.append(note)
                await h.clock.sleep(5)
            await orig(note)
        h.notifier.send = slow_send
        await h.obj(event("c1", "carport", "car", start=T0, box=PARKED, kind="new"))
        car = review_data("r1", "carport", start=T0, detections=["c1"], objects=["car"])
        await h.review("new", car)
        await h.obj(event("c1", "carport", "car", start=T0, box=[502, 301, 899, 601],
                          stationary=True))
        for _ in range(40):
            if in_flight:
                break
            await h.clock.advance(0.25)
        assert in_flight and [n.kind for n in sent] == ["alert"]
        await h.obj(event("p1", "carport", "person", start=h.now, box=PERSON_BOX))
        both = review_data("r1", "carport", start=T0, detections=["c1", "p1"],
                           objects=["car", "person"])
        await h.review("update", both, car)
        await h.finish()
        kinds = [n.kind for n in sent]
        assert kinds[:4] == ["alert", "withdraw", "clear", "alert"], kinds
        assert sent[3].title == "Person on Carport"
    run(scenario())


def test_two_escalations_during_a_retraction_still_buzz_for_the_person():
    """A package escalation waiting on the retraction is itself cancelled by
    a person; it must not have booked the alert, so the person still buzzes."""
    async def scenario():
        h = Harness()
        h.home.silenced = {}
        sent = h.notifier.sent
        orig = h.notifier.send
        in_flight = []

        async def slow_send(note):
            if note.kind == "withdraw":
                in_flight.append(note)
                await h.clock.sleep(5)
            await orig(note)
        h.notifier.send = slow_send
        await h.obj(event("c1", "carport", "car", start=T0, box=PARKED, kind="new"))
        car = review_data("r1", "carport", start=T0, detections=["c1"], objects=["car"])
        await h.review("new", car)
        await h.obj(event("c1", "carport", "car", start=T0, box=[502, 301, 899, 601],
                          stationary=True))
        for _ in range(40):
            if in_flight:
                break
            await h.clock.advance(0.25)
        assert in_flight
        await h.obj(event("k1", "carport", "package", start=h.now, box=[10, 10, 50, 50]))
        pkg = review_data("r1", "carport", start=T0, detections=["c1", "k1"],
                          objects=["car", "package"])
        await h.review("update", pkg, car)
        await h.obj(event("p1", "carport", "person", start=h.now, box=PERSON_BOX))
        both = review_data("r1", "carport", start=T0, detections=["c1", "k1", "p1"],
                           objects=["car", "package", "person"])
        await h.review("update", both, pkg)
        await h.finish()
        kinds = [n.kind for n in sent]
        assert kinds[:3] == ["alert", "withdraw", "clear"], kinds
        assert any(n.kind == "alert" and n.title == "Person on Carport" for n in sent[3:]), \
            [(n.kind, n.title) for n in sent]
    run(scenario())
