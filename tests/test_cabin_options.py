"""Options added for the cabin: MQTT over TLS and per-camera skip_when."""

from __future__ import annotations

import ssl

import httpx
import pytest

from frigate_event_processor.adapters.home_assistant import HomeAssistantClient, HomeAssistantState
from frigate_event_processor.core.config import EngineConfig
from frigate_event_processor.settings import MqttSettings, mqtt_tls_context, settings_from_dict

from .helpers import T0, Harness, event, review_data, run

PERSON_BOX = [100, 100, 200, 400]


def _config(**cameras) -> EngineConfig:
    return EngineConfig.from_dict({
        "frigate_public_url": "https://frigate.example", "ha_public_url": "https://ha.example",
        "cameras": cameras,
    })


# ------------------------------------------------------------------ MQTT TLS
def test_mqtt_tls_is_off_by_default():
    assert mqtt_tls_context(MqttSettings()) is None
    assert settings_from_dict({}).mqtt.tls is False


def test_mqtt_tls_context_checks_certificate_and_hostname():
    settings = settings_from_dict({"mqtt": {"host": "mqtt.local.example", "port": 8883, "tls": True}})
    ctx = mqtt_tls_context(settings.mqtt)
    assert isinstance(ctx, ssl.SSLContext)
    assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname is True


def test_mqtt_tls_ca_file_must_exist():
    with pytest.raises(OSError):
        mqtt_tls_context(MqttSettings(tls=True, tls_ca_certs="/nonexistent/ca.pem"))


# ----------------------------------------------------------------- skip_when
def test_skip_when_must_be_a_mapping():
    with pytest.raises(ValueError):
        _config(kitchen={"skip_when": ["person.ryan"]})
    cfg = _config(kitchen={"skip_when": {"person.ryan": "home"}, "location": "the kitchen"})
    assert cfg.camera("kitchen").skip_when == {"person.ryan": "home"}
    assert cfg.camera("porch").skip_when is None


def test_skip_when_matching_state_suppresses_without_llm():
    async def scenario():
        h = Harness(_config(kitchen={"skip_when": {"person.ryan": "home"}}))
        h.home.states = {"person.ryan": "home"}
        await h.obj(event("p1", "kitchen", "person", start=T0, box=PERSON_BOX))
        await h.review("new", review_data("r1", "kitchen", start=T0, detections=["p1"], objects=["person"]))
        await h.finish()
        assert h.notifier.sent == [] and h.llm.calls == []
        assert ("suppress", "skipped") in h.sink.actions()
    run(scenario())


def test_skip_when_other_state_notifies_and_other_cameras_unaffected():
    async def scenario():
        h = Harness(_config(kitchen={"skip_when": {"person.ryan": "home"}}))
        h.home.states = {"person.ryan": "not_home"}
        await h.obj(event("p1", "kitchen", "person", start=T0, box=PERSON_BOX))
        await h.review("new", review_data("r1", "kitchen", start=T0, detections=["p1"], objects=["person"]))
        h2 = Harness(_config(kitchen={"skip_when": {"person.ryan": "home"}}))
        h2.home.states = {"person.ryan": "home"}
        await h2.obj(event("p2", "west", "person", start=T0, box=PERSON_BOX))
        await h2.review("new", review_data("r2", "west", start=T0, detections=["p2"], objects=["person"]))
        await h.finish()
        await h2.finish()
        assert len(h.notifier.buzzes) == 1
        assert len(h2.notifier.buzzes) == 1
    run(scenario())


def test_skip_when_unknown_entity_fails_open():
    async def scenario():
        h = Harness(_config(kitchen={"skip_when": {"person.ryan": "home"}}))
        await h.obj(event("p1", "kitchen", "person", start=T0, box=PERSON_BOX))
        await h.review("new", review_data("r1", "kitchen", start=T0, detections=["p1"], objects=["person"]))
        await h.finish()
        assert len(h.notifier.buzzes) == 1
    run(scenario())


def test_ha_entity_state_reads_and_fails_soft():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/person.ryan"):
            return httpx.Response(200, json={"state": "home", "attributes": {}})
        if request.url.path.endswith("/broken"):
            return httpx.Response(500)
        return httpx.Response(404)

    async def scenario():
        transport = httpx.MockTransport(handler)
        client = HomeAssistantClient("http://ha", "tok", client=httpx.AsyncClient(
            base_url="http://ha", transport=transport))
        state = HomeAssistantState(client, pause_entity=None, silence_entity=None)
        assert await state.entity_state("person.ryan") == "home"
        assert await state.entity_state("person.nobody") is None
        assert await state.entity_state("broken") is None
    run(scenario())
