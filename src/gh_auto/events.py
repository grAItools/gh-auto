"""The normalised events every harness adapter emits, and their accumulator.

One JSON object per line in the execution file::

    {"t": "session", "id": ...}
    {"t": "text", "text": ...}                      assistant text (a whole message, not deltas)
    {"t": "tool", "name": ..., "input": ...}        tool call started
    {"t": "tool_result", "name", "output", "error"} tool call finished
    {"t": "usage", "input": ..., "output": ...}     incremental token usage
    {"t": "error", "message": ...}                  harness or provider error
    {"t": "warning", "message": ...}

Ported from harness-action (src/harness/index.mjs). Runs inside the sandbox:
standard library only.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

Event = dict[str, Any]


@dataclass
class Accumulator:
    """Sums normalised events into what the run summary needs."""

    session_id: str = ""
    texts: list[str] = field(default_factory=list)
    tools: int = 0
    tool_calls: list[str] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    errors: list[str] = field(default_factory=list)

    def push(self, event: Event) -> None:
        kind = event.get("t")
        if kind == "session":
            if event.get("id"):
                self.session_id = str(event["id"])
        elif kind == "text":
            text = event.get("text")
            if isinstance(text, str) and text.strip():
                self.texts.append(text)
        elif kind == "tool":
            self.tools += 1
            self.tool_calls.append(str(event.get("name")))
        elif kind == "usage":
            self.input_tokens += int(event.get("input") or 0)
            self.output_tokens += int(event.get("output") or 0)
        elif kind == "error":
            self.errors.append(str(event.get("message")))

    @property
    def final_text(self) -> str:
        return self.texts[-1] if self.texts else ""


def truncate(text: object, limit: int) -> str:
    value = "" if text is None else str(text)
    return f"{value[:limit]}… ({len(value) - limit} more chars)" if len(value) > limit else value


def one_line(text: object) -> str:
    return re.sub(r"\s+", " ", "" if text is None else str(text)).strip()
