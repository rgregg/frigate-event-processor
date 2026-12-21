"""Prompt assembly and output clean-up for the AI description."""

from __future__ import annotations

import re

from .config import GENERIC_PROMPT, LabelRule
from .notification import title_case


def build_prompt(rule: LabelRule, label: str, camera: str, sub_labels: list[str],
                 location: str | None = None) -> str:
    template = rule.prompt or GENERIC_PROMPT
    place = location or title_case(camera)
    prompt = (template.replace("{label}", label).replace("{camera}", title_case(camera))
              .replace("{location}", place))
    if location:
        prompt += (
            f" This camera shows {location}. Use these words for where things are, "
            "and do not name places that are not part of this view (such as a porch, "
            "deck or garage if the view has none)."
        )
    if sub_labels:
        prompt += (
            " Frigate has identified: " + ", ".join(sub_labels)
            + ". Use the name if it fits; do not guess other identities."
        )
    return prompt


def clean_description(text: str | None, max_chars: int = 300) -> str | None:
    if not text:
        return None
    text = re.sub(r"[*_#`>]+", "", text)  # stray markdown
    text = re.sub(r"\s+", " ", text).strip().strip('"').strip()
    if not text:
        return None
    if len(text) > max_chars:
        cut = text[:max_chars]
        # Prefer ending on a sentence boundary.
        stop = cut.rfind(". ")
        text = cut[: stop + 1] if stop > max_chars // 2 else cut.rstrip() + "…"
    return text
