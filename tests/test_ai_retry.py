"""AI call: one retry on a timeout or transient error, bounded in total, and a
WARNING with the reason for every missing description."""

from __future__ import annotations

import json
import logging

import httpx
import pytest

from frigate_event_processor.adapters.llm import OpenAICompatibleDescriber
from frigate_event_processor.core.config import EngineConfig
from frigate_event_processor.core.ports import DescriberError

from .helpers import T0, Harness, event, review_data, run

MODEL = "openai/gpt-5-mini"
KEY = "sk-or-secret-key"


def scripted(h: Harness, steps: list) -> None:
    """Replace the fake model with a script: per call ("delay", s) then the
    default text, ("raise", exc), or ("text", t)."""
    h.llm.model = MODEL
    orig = h.llm.describe

    async def describe(prompt, images, schema=None):
        step = steps.pop(0) if steps else ("text", None)
        kind, value = step
        if kind == "delay":
            await h.clock.sleep(value)
            return await orig(prompt, images, schema)
        h.llm.calls.append((prompt, images))
        if kind == "raise":
            raise value
        return value if value is not None else h.llm.text
    h.llm.describe = describe


async def car(h: Harness) -> None:
    await h.obj(event("c1", "carport", "car", start=T0, box=[0, 0, 100, 100]))
    await h.review("new", review_data("r1", "carport", start=T0, detections=["c1"],
                                      objects=["car"]))


def ai_timing(h: Harness) -> dict:
    return next(d for d in h.sink.items if d["reason"] in ("ai_text", "snapshot"))["timing"]


def missing_logs(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records
            if r.levelno == logging.WARNING and "missing:" in r.getMessage()]


def test_slow_first_attempt_is_retried_and_the_text_arrives(caplog):
    caplog.set_level(logging.INFO)

    async def scenario():
        h = Harness()
        scripted(h, [("delay", 30.0), ("delay", 1.0)])
        await car(h)
        # The alert does not wait for the AI.
        assert [n.kind for n in h.notifier.sent] == ["alert"]
        await h.finish()
        assert [n.kind for n in h.notifier.sent] == ["alert", "update"]
        assert h.notifier.last.message == "A person walks up to the door."
        t = ai_timing(h)
        assert t["llm_outcome"] == "ok" and t["llm_attempts"] == 2
        assert t["llm"] == 13.0  # 12 s attempt + 1 s retry
        assert h.engine.stats["llm_retries"] == 1 and h.engine.stats["llm_calls"] == 2
    run(scenario())
    assert missing_logs(caplog) == []
    assert any("retrying" in r.getMessage() and "kind=timeout" in r.getMessage()
               for r in caplog.records)


@pytest.mark.parametrize("kind", ["http_503", "http_429", "connection"])
def test_transient_error_is_retried(kind):
    async def scenario():
        h = Harness()
        scripted(h, [("raise", DescriberError(kind, retryable=True))])
        await car(h)
        await h.finish()
        assert h.notifier.last.message == "A person walks up to the door."
        assert ai_timing(h)["llm_attempts"] == 2
    run(scenario())


def test_non_transient_error_is_not_retried_and_is_logged(caplog):
    async def scenario():
        h = Harness()
        scripted(h, [("raise", DescriberError("http_400", retryable=False,
                                              detail="bad request"))])
        await car(h)
        await h.finish()
        assert h.notifier.last.message == "Car detected on Carport."
        t = ai_timing(h)
        assert t["llm_outcome"] == "error" and t["llm_attempts"] == 1
        assert len(h.llm.calls) == 1
    run(scenario())
    [msg] = missing_logs(caplog)
    assert "kind=http_400" in msg and "attempt=1" in msg and f"model={MODEL}" in msg
    assert "elapsed=0.0s" in msg


def test_retries_are_bounded(caplog):
    async def scenario():
        h = Harness()
        scripted(h, [("raise", DescriberError("http_502", retryable=True))] * 5)
        await car(h)
        await h.finish()
        assert len(h.llm.calls) == 2  # first try + one retry
        assert h.notifier.last.message == "Car detected on Carport."
    run(scenario())
    [msg] = missing_logs(caplog)
    assert "kind=http_502" in msg and "attempt=2" in msg


def test_no_retry_when_too_little_time_is_left(caplog):
    async def scenario():
        h = Harness(EngineConfig.from_dict({"ai_timeout_seconds": 14}))
        scripted(h, [("delay", 30.0)])
        await car(h)
        await h.finish()
        # 12 s attempt leaves 2 s < ai_min_retry_seconds (3): no retry.
        t = ai_timing(h)
        assert t["llm_outcome"] == "timeout" and t["llm_attempts"] == 1 and t["llm"] == 12.0
    run(scenario())
    [msg] = missing_logs(caplog)
    assert "kind=timeout" in msg and "attempt=1" in msg and "elapsed=12.0s" in msg


def test_clean_no_answer_is_not_retried():
    async def scenario():
        h = Harness()
        no = json.dumps({"description": "Leaves blowing.", "label_visible": "no",
                         "seen_label": "none", "reason": "leaves"})
        scripted(h, [("text", no)])
        await h.obj(event("p1", "porch", "person", start=T0, box=[100, 100, 200, 400]))
        await h.review("new", review_data("r1", "porch", start=T0, detections=["p1"],
                                          objects=["person"]))
        await h.finish()
        assert len(h.llm.calls) == 1
        assert "withdraw" in [n.kind for n in h.notifier.sent]
    run(scenario())


def test_unparsable_verify_answer_logs_parse_error(caplog):
    async def scenario():
        h = Harness()
        scripted(h, [("text", '{"description": "A man')])
        await h.obj(event("p1", "porch", "person", start=T0, box=[100, 100, 200, 400]))
        await h.review("new", review_data("r1", "porch", start=T0, detections=["p1"],
                                          objects=["person"]))
        await h.finish()
        assert len(h.llm.calls) == 1
    run(scenario())
    [msg] = missing_logs(caplog)
    assert "kind=parse_error" in msg and "attempt=1" in msg


# ------------------------------------------------------------------ adapter

def _describer(handler) -> OpenAICompatibleDescriber:
    client = httpx.AsyncClient(base_url="https://llm", transport=httpx.MockTransport(handler),
                               headers={"Authorization": f"Bearer {KEY}"})
    return OpenAICompatibleDescriber(base_url="https://llm", api_key=KEY, model=MODEL,
                                     client=client)


@pytest.mark.parametrize("status,kind,retryable", [
    (503, "http_503", True), (500, "http_500", True), (429, "http_429", True),
    (400, "http_400", False), (401, "http_401", False),
])
def test_adapter_classifies_http_errors(status, kind, retryable):
    def handler(request):
        return httpx.Response(status, json={"error": {"message": "provider said no"}})

    async def scenario():
        with pytest.raises(DescriberError) as info:
            await _describer(handler).describe("p", [b"\xff\xd8image"])
        assert info.value.kind == kind and info.value.retryable is retryable
        assert "provider said no" in str(info.value)
        assert KEY not in str(info.value) and "base64" not in str(info.value)
    run(scenario())


def test_adapter_network_error_is_retryable():
    def handler(request):
        raise httpx.ConnectError("boom", request=request)

    async def scenario():
        with pytest.raises(DescriberError) as info:
            await _describer(handler).describe("p", [b"\xff\xd8image"])
        assert info.value.kind == "connection" and info.value.retryable
    run(scenario())


def test_rate_limit_waits_for_retry_after_before_the_retry():
    async def scenario():
        h = Harness()
        scripted(h, [("raise", DescriberError("http_429", retryable=True, retry_after=4.0))])
        await car(h)
        await h.finish()
        t = ai_timing(h)
        assert t["llm_attempts"] == 2 and t["llm"] == 4.0
        assert h.notifier.last.message == "A person walks up to the door."
    run(scenario())


def test_retry_after_longer_than_the_budget_skips_the_retry():
    async def scenario():
        h = Harness()
        scripted(h, [("raise", DescriberError("http_429", retryable=True, retry_after=30.0))])
        await car(h)
        await h.finish()
        assert len(h.llm.calls) == 1 and h.engine.stats["llm_errors"] == 1
    run(scenario())


def test_a_recovered_timeout_is_not_counted_as_a_timeout():
    async def scenario():
        h = Harness()
        scripted(h, [("delay", 30.0), ("delay", 1.0)])
        await car(h)
        await h.finish()
        assert h.engine.stats.get("llm_timeouts", 0) == 0
        assert h.engine.stats["llm_retries"] == 1
    run(scenario())


def test_adapter_reads_retry_after():
    def handler(request):
        return httpx.Response(429, headers={"Retry-After": "2"}, json={"error": "slow down"})

    async def scenario():
        with pytest.raises(DescriberError) as info:
            await _describer(handler).describe("p", [b"\xff\xd8image"])
        assert info.value.retry_after == 2.0 and info.value.retryable
    run(scenario())
