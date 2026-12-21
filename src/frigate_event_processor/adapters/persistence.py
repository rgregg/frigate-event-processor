"""Engine state file and the JSONL decision log."""

from __future__ import annotations

import json
import logging
import os
import tempfile
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


def load_state(path: str | None) -> dict[str, Any]:
    if not path or not os.path.exists(path):
        return {}
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError) as exc:
        logger.warning("Ignoring unreadable state file %s: %s", path, exc)
        return {}


def save_state(path: str | None, state: dict[str, Any]) -> None:
    if not path:
        return
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=".state-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(state, handle)
        os.replace(tmp, target)
    except OSError:
        with_suppress_unlink(tmp)
        raise


def with_suppress_unlink(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


class JsonlDecisionLog:
    """Appends one JSON line per decision (push / update / suppress) so a
    shadow run can be compared with what the HA automation sent."""

    def __init__(self, path: str | None, *, max_bytes: int = 20_000_000,
                 backups: int = 3) -> None:
        self.path = path
        self.max_bytes = max_bytes
        self.backups = backups
        if path:
            Path(path).parent.mkdir(parents=True, exist_ok=True)

    def _rotate(self) -> None:
        """decisions.jsonl -> .1 -> .2 ... once it passes ``max_bytes``."""
        assert self.path
        try:
            if os.path.getsize(self.path) < self.max_bytes:
                return
        except OSError:
            return
        for i in range(self.backups - 1, 0, -1):
            src = f"{self.path}.{i}"
            if os.path.exists(src):
                os.replace(src, f"{self.path}.{i + 1}")
        if self.backups > 0:
            os.replace(self.path, f"{self.path}.1")
        else:
            os.unlink(self.path)

    def record(self, decision: dict[str, Any]) -> None:
        if not self.path:
            return
        try:
            self._rotate()
            with open(self.path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(decision, default=str) + "\n")
        except OSError as exc:
            logger.warning("Could not write decision log: %s", exc)


class PrintDecisionLog:
    def record(self, decision: dict[str, Any]) -> None:
        print(json.dumps(decision, default=str), flush=True)
