"""Incrementally assemble the assistant content sent by chat completions SSE."""

from __future__ import annotations

import json
import time
from typing import Callable

from ..errors import ConfigError


class ChatCompletionStream:
    def __init__(self, on_progress: Callable[[int, int], None] | None = None) -> None:
        self._pending = b""
        self._data: list[bytes] = []
        self._content: list[str] = []
        self._on_progress = on_progress
        self._frames = 0
        self._characters = 0
        self._last_progress = 0.0
        self._reported = (-1, -1)
        self._done = False
        self._error = ""
        self.finish_reason = ""
        self.has_events = False

    def feed(self, chunk: bytes) -> None:
        lines = (self._pending + chunk).split(b"\n")
        self._pending = lines.pop()
        for line in lines:
            self._line(line.rstrip(b"\r"))

    def _line(self, line: bytes) -> None:
        if line.startswith(b"data:"):
            self.has_events = True
            self._data.append(line[5:].removeprefix(b" "))
        elif not line and self._data:
            self._event()

    def _event(self) -> None:
        data = b"\n".join(self._data)
        self._data.clear()
        if self._done or self._error:
            return
        if data.strip() == b"[DONE]":
            self._done = True
            self._notify(force=True)
            return
        try:
            event = json.loads(data)
        except (ValueError, UnicodeError):
            self._error = "LLM stream contains invalid JSON"
            return
        if not isinstance(event, dict) or event.get("error"):
            self._error = "LLM stream returned an error event"
            return
        self._frames += 1
        choices = event.get("choices") or []
        had_content = bool(self._characters)
        for choice in choices if isinstance(choices, list) else ():
            if not isinstance(choice, dict) or choice.get("index", 0) != 0:
                continue
            delta = choice.get("delta") or {}
            content = delta.get("content") if isinstance(delta, dict) else None
            if isinstance(content, str) and content:
                self._content.append(content)
                self._characters += len(content)
            if choice.get("finish_reason"):
                self.finish_reason = str(choice["finish_reason"])
        self._notify(force=self._frames == 1 or (not had_content and self._characters > 0))

    def _notify(self, *, force: bool) -> None:
        now = time.monotonic()
        progress = (self._frames, self._characters)
        if (self._on_progress is not None and progress != self._reported
                and (force or now - self._last_progress >= 0.75)):
            self._reported = progress
            self._last_progress = now
            self._on_progress(*progress)

    def finish(self) -> str:
        if self._pending:
            self._line(self._pending.rstrip(b"\r"))
        if self._data:
            self._event()
        if self._error:
            raise ConfigError(self._error)
        if not self._done and not self.finish_reason:
            raise ConfigError("LLM stream ended before completion")
        self._notify(force=True)
        return "".join(self._content)
