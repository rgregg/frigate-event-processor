"""Service entrypoint.

    python -m frigate_event_processor --config /config/config.yaml
    python -m frigate_event_processor --config config.yaml --check
    python -m frigate_event_processor --config config.yaml --replay capture.log

``--replay`` feeds a recorded ``mosquitto_sub -F "%U %t %p"`` capture of
frigate/reviews + frigate/events through the engine on a virtual clock and
prints every decision as JSON. Nothing is sent, the LLM is not called.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import logging.handlers
import os
import signal
import sys
import time
from typing import Any

from .adapters.frigate import FrigateClient
from .adapters.home_assistant import (HomeAssistantClient, HomeAssistantNotifier,
                                      HomeAssistantState, ShadowNotifier)
from .adapters.llm import OpenAICompatibleDescriber
from .adapters.persistence import JsonlDecisionLog, PrintDecisionLog, load_state, save_state
from .core.clock import VirtualClock
from .core.engine import NotificationEngine
from .core.ports import RealClock
from .settings import Settings, load_settings, mqtt_tls_context

logger = logging.getLogger("frigate_event_processor")
LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"

STATE_SAVE_SECONDS = 30.0


class Health:
    def __init__(self) -> None:
        self.connected = False
        self.started = time.time()
        self.last_message = 0.0

    def snapshot(self, engine: NotificationEngine) -> dict[str, Any]:
        return {"mqtt_connected": self.connected,
                "uptime": round(time.time() - self.started),
                "last_message_age": round(time.time() - self.last_message) if self.last_message else None,
                "stats": engine.stats}


async def serve_health(port: int, health: Health, engine: NotificationEngine) -> asyncio.AbstractServer:
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await asyncio.wait_for(reader.readline(), 5)
            ok = health.connected
            body = json.dumps(health.snapshot(engine)).encode()
            status = "200 OK" if ok else "503 Service Unavailable"
            writer.write(f"HTTP/1.1 {status}\r\nContent-Type: application/json\r\n"
                         f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body)
            await writer.drain()
        except Exception:  # noqa: BLE001
            pass
        finally:
            writer.close()

    return await asyncio.start_server(handle, "0.0.0.0", port)


async def dispatch(engine: NotificationEngine, prefix: str, topic: str, payload: bytes | str) -> None:
    try:
        data = json.loads(payload)
    except ValueError:
        logger.warning("Ignoring non-JSON payload on %s", topic)
        return
    if topic == f"{prefix}/reviews":
        await engine.handle_review_payload(data)
    elif topic == f"{prefix}/events":
        await engine.handle_event_payload(data)


def build_engine(settings: Settings) -> tuple[NotificationEngine, list[Any]]:
    ha = settings.home_assistant
    client = HomeAssistantClient(ha.url, ha.token)
    closers: list[Any] = [client]
    home = HomeAssistantState(client, pause_entity=ha.pause_entity, silence_entity=ha.silence_entity)
    if settings.shadow.enabled:
        test = (HomeAssistantNotifier(client, settings.shadow.test_service)
                if settings.shadow.test_service else None)
        notifier: Any = ShadowNotifier(test, call_llm=settings.shadow.call_llm)
        logger.warning("SHADOW MODE: notifications are logged%s, not sent to %s",
                       f" and sent to {settings.shadow.test_service}" if test else "", ha.notify_service)
    else:
        notifier = HomeAssistantNotifier(client, ha.notify_service)
    frigate = FrigateClient(settings.frigate.url, snapshot_height=settings.frigate.snapshot_height)
    closers.append(frigate)
    describer = None
    if settings.llm.enabled:
        describer = OpenAICompatibleDescriber(
            base_url=settings.llm.base_url, api_key=settings.llm.api_key,
            model=settings.llm.model, extra_body=settings.llm.extra_body,
            max_tokens=settings.llm.max_tokens,
            # The engine enforces the real limit (ai_timeout_seconds).
            timeout=settings.engine.ai_timeout_seconds + 5)
        closers.append(describer)
    engine = NotificationEngine(
        settings.engine, clock=RealClock(), home=home, notifier=notifier,
        frigate=frigate, describer=describer,
        decisions=JsonlDecisionLog(settings.decision_log),
        llm_max_chars=settings.llm.max_chars)
    return engine, closers


async def run(settings: Settings) -> None:
    import aiomqtt  # imported here so --replay/--check work without it

    engine, closers = build_engine(settings)
    engine.import_state(load_state(settings.state_file))
    health = Health()
    server = await serve_health(settings.health_port, health, engine) if settings.health_port else None
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop.set)

    async def saver() -> None:
        while not stop.is_set():
            await asyncio.sleep(STATE_SAVE_SECONDS)
            try:
                save_state(settings.state_file, engine.export_state())
            except OSError as exc:
                logger.warning("Saving state failed: %s", exc)

    async def consume() -> None:
        m = settings.mqtt
        while not stop.is_set():
            try:
                async with aiomqtt.Client(m.host, m.port, username=m.username, password=m.password,
                                          identifier=m.client_id,
                                          tls_context=mqtt_tls_context(m)) as client:
                    await client.subscribe(f"{m.topic_prefix}/reviews")
                    await client.subscribe(f"{m.topic_prefix}/events")
                    health.connected = True
                    logger.info("Connected to MQTT %s:%s%s", m.host, m.port, " (TLS)" if m.tls else "")
                    async for message in client.messages:
                        health.last_message = time.time()
                        await dispatch(engine, m.topic_prefix, str(message.topic), message.payload)
            except aiomqtt.MqttError as exc:
                health.connected = False
                logger.warning("MQTT connection lost (%s); reconnecting in 5s", exc)
                await asyncio.sleep(5)

    tasks = [asyncio.create_task(consume()), asyncio.create_task(saver())]
    await stop.wait()
    logger.info("Shutting down")
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    await engine.close()
    save_state(settings.state_file, engine.export_state())
    if server:
        server.close()
    for closer in closers:
        await closer.aclose()


class _AlwaysOn:
    async def notifications_enabled(self) -> bool:
        return True

    async def silenced_until(self, key: str) -> float:
        return 0.0


class _LogOnly:
    delivers = False

    async def send(self, notification: Any) -> None:
        return None


async def replay(settings: Settings, path: str) -> NotificationEngine:
    clock = VirtualClock(0)
    engine = NotificationEngine(settings.engine, clock=clock, home=_AlwaysOn(),
                                notifier=_LogOnly(), decisions=PrintDecisionLog())
    prefix = settings.mqtt.topic_prefix
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            parts = line.rstrip("\n").split(" ", 2)
            if len(parts) < 3:
                continue
            ts, topic, payload = float(parts[0]), parts[1], parts[2]
            if clock.now() == 0:
                clock._now = ts  # noqa: SLF001 - start the virtual clock at the capture
            await clock.advance_to(ts)
            await dispatch(engine, prefix, topic, payload)
    await clock.advance(settings.engine.ai_timeout_seconds + 60)
    await engine.drain()
    return engine


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="frigate_event_processor")
    parser.add_argument("--config", default=os.environ.get("FEP_CONFIG", "/config/config.yaml"))
    parser.add_argument("--check", action="store_true", help="validate the config and exit")
    parser.add_argument("--replay", metavar="CAPTURE", help="replay a mosquitto_sub capture")
    args = parser.parse_args(argv)

    settings = load_settings(args.config)
    logging.basicConfig(level=getattr(logging, str(settings.log_level).upper(), logging.INFO),
                        format=LOG_FORMAT, stream=sys.stderr)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if args.check:
        print(f"Config OK: {len(settings.engine.groups)} groups, "
              f"{len(settings.engine.labels)} label rules, shadow={settings.shadow.enabled}")
        return 0
    if args.replay:
        engine = asyncio.run(replay(settings, args.replay))
        print(json.dumps({"stats": engine.stats}), file=sys.stderr)
        return 0
    add_log_file(settings)
    asyncio.run(run(settings))
    return 0


def add_log_file(settings: Settings) -> logging.Handler | None:
    """Also log to a rotating file (same format as stdout) so the log
    survives a redeploy that replaces the container. A file that cannot be
    opened only costs a warning: stdout logging carries on."""
    if not settings.log_file:
        return None
    path = settings.log_file
    try:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        handler = logging.handlers.RotatingFileHandler(
            path, maxBytes=settings.log_file_max_bytes,
            backupCount=settings.log_file_backups, encoding="utf-8")
    except OSError as exc:
        logger.warning("Not logging to %s: %s", path, exc)
        return None
    handler.setFormatter(logging.Formatter(LOG_FORMAT))
    logging.getLogger().addHandler(handler)
    logger.info("Logging to %s (rotates at %d bytes, %d kept)", path,
                settings.log_file_max_bytes, settings.log_file_backups)
    return handler


if __name__ == "__main__":
    sys.exit(main())
