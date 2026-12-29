"""YAML settings for the Docker service.

Secrets are never written in the file: use ``${ENV_VAR}`` (or
``${ENV_VAR:-default}``) and pass the value in the container environment.
"""

from __future__ import annotations

import os
import re
import ssl
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .core.config import EngineConfig

_ENV = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


def expand_env(value: Any) -> Any:
    if isinstance(value, str):
        def sub(match: re.Match[str]) -> str:
            name, default = match.group(1), match.group(2)
            if name in os.environ:
                return os.environ[name]
            if default is not None:
                return default
            raise ValueError(f"Environment variable {name} is not set")
        return _ENV.sub(sub, value)
    if isinstance(value, dict):
        return {k: expand_env(v) for k, v in value.items()}
    if isinstance(value, list):
        return [expand_env(v) for v in value]
    return value


@dataclass
class MqttSettings:
    host: str = "localhost"
    port: int = 1883
    username: str | None = None
    password: str | None = None
    topic_prefix: str = "frigate"
    client_id: str = "frigate-event-processor"
    # TLS (e.g. port 8883). The broker certificate is checked against the
    # system CAs, or tls_ca_certs, and must match ``host``.
    tls: bool = False
    tls_ca_certs: str | None = None


def mqtt_tls_context(mqtt: MqttSettings) -> ssl.SSLContext | None:
    """SSL context for aiomqtt, or None for plain TCP."""
    if not mqtt.tls:
        return None
    return ssl.create_default_context(cafile=mqtt.tls_ca_certs)


@dataclass
class HomeAssistantSettings:
    url: str = "http://homeassistant:8123"
    token: str = ""
    notify_service: str = "ticker.notify"
    pause_entity: str | None = "input_boolean.camerapushnotifications"
    silence_entity: str | None = "sensor.frigate_silenced_cameras"


@dataclass
class FrigateSettings:
    url: str = "http://frigate:5000"
    snapshot_height: int = 720


@dataclass
class LlmSettings:
    enabled: bool = False
    base_url: str = "https://openrouter.ai/api/v1"
    api_key: str = ""
    model: str = "openai/gpt-5-mini"
    extra_body: dict[str, Any] = field(default_factory=lambda: {"reasoning": {"effort": "minimal"}})
    max_tokens: int | None = None
    max_chars: int = 300


@dataclass
class ShadowSettings:
    enabled: bool = True
    # Optional: deliver shadow pushes here instead of nowhere, e.g.
    # notify.mobile_app_test_phone. Never Ryan's real ticker route.
    test_service: str | None = None
    # Call the LLM in shadow mode even without a test_service, so the
    # decision log shows AI verification (suppress/relabel) and real latency.
    # Costs one call per alert that would have been pushed.
    call_llm: bool = True


@dataclass
class Settings:
    mqtt: MqttSettings = field(default_factory=MqttSettings)
    home_assistant: HomeAssistantSettings = field(default_factory=HomeAssistantSettings)
    frigate: FrigateSettings = field(default_factory=FrigateSettings)
    llm: LlmSettings = field(default_factory=LlmSettings)
    shadow: ShadowSettings = field(default_factory=ShadowSettings)
    engine: EngineConfig = field(default_factory=EngineConfig)
    state_file: str | None = "/data/state.json"
    decision_log: str | None = "/data/decisions.jsonl"
    health_port: int | None = 8080
    log_level: str = "INFO"
    # The log also goes to this rotating file (stdout stays), so it survives
    # the container being replaced: keep it on the /data volume. null: off.
    log_file: str | None = "/data/logs/frigate-event-processor.log"
    log_file_max_bytes: int = 10 * 1024 * 1024
    log_file_backups: int = 5


def _section(cls: type, raw: dict[str, Any] | None) -> Any:
    raw = dict(raw or {})
    known = set(cls.__dataclass_fields__)  # type: ignore[attr-defined]
    unknown = set(raw) - known
    if unknown:
        raise ValueError(f"Unknown setting(s) {sorted(unknown)} in {cls.__name__}")
    return cls(**raw)


def load_settings(path: str | Path) -> Settings:
    with open(path, encoding="utf-8") as handle:
        raw = yaml.safe_load(handle) or {}
    return settings_from_dict(raw)


def settings_from_dict(raw: dict[str, Any]) -> Settings:
    raw = expand_env(raw)
    known = {"mqtt", "home_assistant", "frigate", "llm", "shadow", "engine",
             "state_file", "decision_log", "health_port", "log_level", "log_file",
             "log_file_max_bytes", "log_file_backups"}
    unknown = set(raw) - known
    if unknown:
        raise ValueError(f"Unknown top-level setting(s): {sorted(unknown)}")
    settings = Settings(
        mqtt=_section(MqttSettings, raw.get("mqtt")),
        home_assistant=_section(HomeAssistantSettings, raw.get("home_assistant")),
        frigate=_section(FrigateSettings, raw.get("frigate")),
        llm=_section(LlmSettings, raw.get("llm")),
        shadow=_section(ShadowSettings, raw.get("shadow")),
        engine=EngineConfig.from_dict(raw.get("engine")),
    )
    for name in ("state_file", "decision_log", "health_port", "log_level", "log_file",
                 "log_file_max_bytes", "log_file_backups"):
        if name in raw:
            setattr(settings, name, raw[name])
    settings.log_file_max_bytes = int(settings.log_file_max_bytes)
    settings.log_file_backups = int(settings.log_file_backups)
    return settings
