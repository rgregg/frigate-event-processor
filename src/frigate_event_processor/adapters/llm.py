"""OpenAI-compatible chat-completions client (OpenRouter by default)."""

from __future__ import annotations

import base64
import logging
from typing import Any

import httpx

logger = logging.getLogger(__name__)


class OpenAICompatibleDescriber:
    def __init__(self, *, base_url: str, api_key: str, model: str,
                 extra_body: dict[str, Any] | None = None, max_tokens: int | None = None,
                 timeout: float = 30.0, client: httpx.AsyncClient | None = None) -> None:
        self.model = model
        self.extra_body = dict(extra_body or {})
        self.max_tokens = max_tokens
        self._client = client or httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            headers={"Authorization": f"Bearer {api_key}",
                     "X-Title": "frigate-event-processor"},
            timeout=timeout,
        )

    def build_request(self, prompt: str, images: list[bytes],
                      schema: dict[str, Any] | None = None) -> dict[str, Any]:
        content: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
        for image in images:
            encoded = base64.b64encode(image).decode("ascii")
            content.append({"type": "image_url",
                            "image_url": {"url": f"data:image/jpeg;base64,{encoded}"}})
        body: dict[str, Any] = {"model": self.model,
                                "messages": [{"role": "user", "content": content}]}
        if self.max_tokens:
            body["max_tokens"] = self.max_tokens
        if schema:
            body["response_format"] = {"type": "json_schema", "json_schema": schema}
        body.update(self.extra_body)
        return body

    async def describe(self, prompt: str, images: list[bytes],
                       schema: dict[str, Any] | None = None) -> str | None:
        resp = await self._client.post("/chat/completions",
                                       json=self.build_request(prompt, images, schema))
        resp.raise_for_status()
        data = resp.json()
        choices = data.get("choices") or []
        if not choices:
            logger.warning("LLM returned no choices: %s", str(data)[:300])
            return None
        message = choices[0].get("message") or {}
        content = message.get("content")
        if isinstance(content, list):  # some providers return content parts
            content = " ".join(p.get("text", "") for p in content if isinstance(p, dict))
        return content or None

    async def aclose(self) -> None:
        await self._client.aclose()
