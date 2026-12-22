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

import math
from dataclasses import dataclass, field
from typing import Any

from .jscompat import one_line, truncate  # noqa: F401  # re-exported for run.py and runner.py

Event = dict[str, Any]


def _count(value: Any) -> int:
    """A token count as the harness printed it; anything but a finite number >= 0 is 0."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        return 0
    return int(value)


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
            self.input_tokens += _count(event.get("input"))
            self.output_tokens += _count(event.get("output"))
        elif kind == "error":
            self.errors.append(str(event.get("message")))

    @property
    def final_text(self) -> str:
        return self.texts[-1] if self.texts else ""
