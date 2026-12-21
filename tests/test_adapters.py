"""I/O shell: HA REST, Frigate API, LLM client, settings and replay."""

from __future__ import annotations

import base64
import json
from pathlib import Path

import httpx
import pytest

from frigate_event_processor.__main__ import main, replay
from frigate_event_processor.adapters.frigate import FrigateClient
from frigate_event_processor.adapters.home_assistant import (HomeAssistantClient,
                                                             HomeAssistantNotifier,
                                                             HomeAssistantState,
                                                             ShadowNotifier)
from frigate_event_processor.adapters.llm import OpenAICompatibleDescriber
from frigate_event_processor.core.config import EngineConfig
from frigate_event_processor.core.notification import AlertContent, build_alert
from frigate_event_processor.settings import expand_env, settings_from_dict

from .helpers import T0, event, review_data, review_msg, run

ROOT = Path(__file__).resolve().parents[1]


def _ha(handler) -> HomeAssistantClient:
    transport = httpx.MockTransport(handler)
    return HomeAssistantClient("http://ha", "tok",
                               client=httpx.AsyncClient(base_url="http://ha", transport=transport,
                                                        headers={"Authorization": "Bearer tok"}))


def test_ha_state_reads_pause_and_silence():
    states = {
        "input_boolean.camerapushnotifications": {"state": "on", "attributes": {}},
        "sensor.frigate_silenced_cameras": {"state": "1", "attributes": {"until": {"porch": 1234.5}}},
    }

    def handler(request: httpx.Request) -> httpx.Response:
        entity = request.url.path.rsplit("/", 1)[-1]
        if entity in states:
            return httpx.Response(200, json=states[entity])
        return httpx.Response(404)

    async def scenario():
        state = HomeAssistantState(_ha(handler), pause_entity="input_boolean.camerapushnotifications",
                                   silence_entity="sensor.frigate_silenced_cameras")
        assert await state.notifications_enabled() is True
        assert await state.silenced_until("porch") == 1234.5
        assert await state.silenced_until("yard") == 0.0
        states["input_boolean.camerapushnotifications"]["state"] = "off"
        state._cache.clear()
        assert await state.notifications_enabled() is False
    run(scenario())


def test_ha_state_unavailable_entity_counts_as_paused_and_errors_fail_soft():
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if "silenced" in request.url.path:
            return httpx.Response(500)
        return httpx.Response(200, json={"state": "unavailable", "attributes": {}})

    async def scenario():
        state = HomeAssistantState(_ha(handler), pause_entity="input_boolean.x",
                                   silence_entity="sensor.frigate_silenced_cameras")
        assert await state.notifications_enabled() is False
        assert await state.silenced_until("porch") == 0.0
    run(scenario())


def test_silence_until_attribute_as_json_text():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"state": "1", "attributes": {"until": '{"carport": 99}'}})

    async def scenario():
        state = HomeAssistantState(_ha(handler), pause_entity=None, silence_entity="sensor.s")
        assert await state.silenced_until("carport") == 99.0
        assert await state.notifications_enabled() is True
    run(scenario())


def _note():
    cfg = EngineConfig(frigate_public_url="https://frigate.dibbleapps.com",
                       ha_public_url="https://ha.dibbleapps.com")
    content = AlertContent(review_id="r1", key="porch", camera="porch", subject="Person",
                           zones=[], start_time=T0, image_object_id="p1")
    return build_alert(cfg, content, now=T0)


def test_notifier_posts_ticker_payload():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, json.loads(request.content), request.headers["authorization"]))
        return httpx.Response(200, json=[])

    async def scenario():
        await HomeAssistantNotifier(_ha(handler), "ticker.notify").send(_note())
        await HomeAssistantNotifier(_ha(handler), "notify.mobile_app_test").send(_note())
    run(scenario())
    path, body, auth = seen[0]
    assert path == "/api/services/ticker/notify" and auth == "Bearer tok"
    assert body["category"] == "Frigate" and body["title"] == "Person on Porch"
    assert body["data"]["tag"] == "frigate-r1"
    assert seen[1][0] == "/api/services/notify/mobile_app_test"
    assert "category" not in seen[1][1]


def test_silent_update_payload_survives_ticker_and_plain_notify():
    """A same-tag resend with push.interruption-level passive and sound none
    replaces the notification silently on iOS. Ticker copies data through
    to notify.mobile_app_* unchanged, but a critical category default would
    overwrite interruption-level, so passive updates also send critical: false."""
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json=[])

    cfg = EngineConfig()
    content = AlertContent(review_id="r2", key="porch", camera="porch", subject="Person",
                           zones=[], start_time=T0, image_object_id="p2", tag_review_id="r1")
    update = build_alert(cfg, content, now=T0, passive=True)

    async def scenario():
        await HomeAssistantNotifier(_ha(handler), "ticker.notify").send(update)
        await HomeAssistantNotifier(_ha(handler), "notify.mobile_app_test").send(update)
        await HomeAssistantNotifier(_ha(handler), "ticker.notify").send(_note())
    run(scenario())
    ticker, plain, alert = seen
    assert ticker["data"]["tag"] == "frigate-r1"
    assert ticker["data"]["push"] == {"interruption-level": "passive", "sound": "none"}
    assert ticker["critical"] is False
    assert plain["data"]["push"] == ticker["data"]["push"] and "critical" not in plain
    assert "push" not in alert["data"] and "critical" not in alert  # alerts keep category default


def test_shadow_notifier_only_delivers_to_test_target():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        return httpx.Response(200, json=[])

    async def scenario():
        log_only = ShadowNotifier()
        assert log_only.delivers is False
        await log_only.send(_note())
        test = ShadowNotifier(HomeAssistantNotifier(_ha(handler), "notify.mobile_app_test"))
        assert test.delivers is True
        await test.send(_note())
    run(scenario())
    assert seen == ["/api/services/notify/mobile_app_test"]


def test_frigate_client_paths():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.path.endswith("snapshot.jpg"):
            return httpx.Response(200, content=b"jpg")
        if request.url.path.endswith("thumbnail.jpg"):
            return httpx.Response(200, content=b"thumb")
        if "/missing" in request.url.path:
            return httpx.Response(404)
        return httpx.Response(200, json={"id": "e1", "label": "car"})

    async def scenario():
        client = FrigateClient("http://frigate:5000", client=httpx.AsyncClient(
            base_url="http://frigate:5000", transport=httpx.MockTransport(handler)))
        assert (await client.get_event("e1"))["label"] == "car"
        assert await client.get_event("missing") is None
        assert await client.get_snapshot("e1") == b"jpg"
        assert await client.get_snapshot("e1", crop=False) == b"jpg"
        assert await client.get_thumbnail("e1") == b"thumb"
    run(scenario())
    assert seen[0] == "http://frigate:5000/api/events/e1"
    assert seen[2].startswith("http://frigate:5000/api/events/e1/snapshot.jpg?crop=1&bbox=0")
    assert seen[3].startswith("http://frigate:5000/api/events/e1/snapshot.jpg?crop=0&bbox=0")
    assert seen[4] == "http://frigate:5000/api/events/e1/thumbnail.jpg"


def test_llm_request_shape_and_response():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        captured["body"] = json.loads(request.content)
        captured["auth"] = request.headers["authorization"]
        return httpx.Response(200, json={"choices": [{"message": {"content": "A blue car parks."}}]})

    async def scenario():
        llm = OpenAICompatibleDescriber(
            base_url="https://openrouter.ai/api/v1", api_key="k", model="openai/gpt-5-mini",
            extra_body={"reasoning": {"effort": "minimal"}},
            client=httpx.AsyncClient(base_url="https://openrouter.ai/api/v1",
                                     headers={"Authorization": "Bearer k"},
                                     transport=httpx.MockTransport(handler)))
        return await llm.describe("Describe it", [b"img"])
    assert run(scenario()) == "A blue car parks."
    body = captured["body"]
    assert captured["path"] == "/api/v1/chat/completions"
    assert body["model"] == "openai/gpt-5-mini"
    assert body["reasoning"] == {"effort": "minimal"}
    parts = body["messages"][0]["content"]
    assert parts[0] == {"type": "text", "text": "Describe it"}
    assert parts[1]["image_url"]["url"] == "data:image/jpeg;base64," + base64.b64encode(b"img").decode()


def test_settings_env_expansion_and_validation(monkeypatch):
    monkeypatch.setenv("HA_TOKEN", "secret")
    assert expand_env({"a": "${HA_TOKEN}", "b": ["${MISSING:-x}"]}) == {"a": "secret", "b": ["x"]}
    with pytest.raises(ValueError):
        expand_env("${DEFINITELY_NOT_SET_123}")
    settings = settings_from_dict({
        "home_assistant": {"token": "${HA_TOKEN}"},
        "engine": {"labels": {"car": {"settle_seconds": 1.5}}, "throttle": {"max_per_hour": 8}},
    })
    assert settings.home_assistant.token == "secret"
    assert settings.engine.rule("car").settle_seconds == 1.5
    assert settings.engine.rule("car").priority == 50  # untouched fields keep defaults
    assert settings.engine.throttle.max_per_hour == 8
    with pytest.raises(ValueError):
        settings_from_dict({"engine": {"labels": {"car": {"wait_seconds": 1}}}})
    with pytest.raises(ValueError):
        settings_from_dict({"mqtt": {"hots": "x"}})


def test_example_config_is_valid(monkeypatch):
    for var in ("MQTT_PASSWORD", "HA_TOKEN", "OPENROUTER_KEY"):
        monkeypatch.setenv(var, "x")
    assert main(["--config", str(ROOT / "config.example.yaml"), "--check"]) == 0


def test_replay_of_capture(tmp_path, capsys):
    lines = []

    def add(ts, topic, payload):
        lines.append(f"{ts} {topic} {json.dumps(payload)}")

    add(T0, "frigate/events", event("p1", "porch", "person", start=T0, box=[1, 1, 50, 90], kind="new"))
    r = review_data("r1", "porch", start=T0, detections=["p1"], objects=["person"])
    add(T0 + 0.5, "frigate/reviews", review_msg("new", r))
    add(T0 + 9, "frigate/reviews", review_msg("end", dict(r, end_time=T0 + 9), r))
    add(T0 + 10, "frigate/events", event("c1", "carport", "car", start=T0 + 10, box=[1, 1, 50, 90]))
    r2 = review_data("r2", "carport", start=T0 + 10, detections=["c1"], objects=["car"])
    add(T0 + 10.2, "frigate/reviews", review_msg("new", r2))
    capture = tmp_path / "capture.log"
    capture.write_text("\n".join(lines) + "\n")

    settings = settings_from_dict({})
    engine = run(replay(settings, str(capture)))
    out = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [(d["action"], d["label"]) for d in out if d["action"] == "push"] == [("push", "person"), ("push", "car")]
    # Each alert is followed by its snapshot update (no LLM in shadow replay).
    assert all(d["reason"] in ("alert", "snapshot") for d in out)
    assert engine.stats["llm_calls"] == 0


def test_llm_schema_becomes_response_format():
    from frigate_event_processor.core.ai_verify import response_schema
    llm = OpenAICompatibleDescriber(base_url="https://openrouter.ai/api/v1", api_key="k",
                                    model="openai/gpt-5-mini",
                                    extra_body={"reasoning": {"effort": "minimal"}})
    schema = response_schema(["person", "car"])
    body = llm.build_request("p", [b"i"], schema)
    assert body["response_format"] == {"type": "json_schema", "json_schema": schema}
    assert "response_format" not in llm.build_request("p", [b"i"])


def test_shadow_notifier_wants_ai_switch():
    assert ShadowNotifier().wants_ai is False
    assert ShadowNotifier(call_llm=True).wants_ai is True
    assert settings_from_dict({}).shadow.call_llm is True


def test_decision_log_rotates(tmp_path):
    from frigate_event_processor.adapters.persistence import JsonlDecisionLog

    path = tmp_path / "decisions.jsonl"
    log = JsonlDecisionLog(str(path), max_bytes=200, backups=2)
    for i in range(40):
        log.record({"i": i, "pad": "x" * 20})
    assert path.exists() and path.stat().st_size < 200 + 64
    assert (tmp_path / "decisions.jsonl.1").exists() and (tmp_path / "decisions.jsonl.2").exists()
    assert not (tmp_path / "decisions.jsonl.3").exists()
    last = path.read_text().strip().splitlines()[-1]
    assert '"i": 39' in last
