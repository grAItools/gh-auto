"""JavaScript semantics where the port must behave as harness-action did.

Truthiness, ``String(x)``, ``Number(x)`` and string lengths in UTF-16 code
units (``str.length``: an emoji is 2), so that truncation and validation cut
and compare at the same points as upstream. One place for what contract.py,
render.py, commit.py and github_api.py used to carry each in private.

Runs inside the sandbox too: standard library only.
"""

from __future__ import annotations

import math
import re
from typing import Any

MISSING: Any = object()


_SURROGATE = re.compile("[\ud800-\udfff]")


def no_surrogates(value: Any) -> Any:
    """A parsed JSON value with every lone surrogate (``"\\ud800"`` is valid JSON, but cannot be
    written as UTF-8) replaced by U+FFFD, in keys and strings at any depth. A JavaScript string
    may hold one; Python then fails on the first write."""
    if isinstance(value, str):
        return _SURROGATE.sub("\ufffd", value) if _SURROGATE.search(value) else value
    if isinstance(value, list):
        return [no_surrogates(v) for v in value]
    if isinstance(value, dict):
        return {no_surrogates(k): no_surrogates(v) for k, v in value.items()}
    return value


def js_truthy(value: Any) -> bool:
    """``Boolean(value)``: arrays and objects, empty ones included, are true."""
    if value is None or value is False:
        return False
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value != 0 and not (isinstance(value, float) and math.isnan(value))
    if isinstance(value, str):
        return bool(value)
    return True


def js_string(value: Any) -> str:
    """``String(value)`` for JSON values."""
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, str):
        return value
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if math.isnan(value):
            return "NaN"
        if math.isinf(value):
            return "Infinity" if value > 0 else "-Infinity"
        if value == 0:
            return "0"
        return str(int(value)) if value.is_integer() else str(value)
    if isinstance(value, list):
        return ",".join("" if item is None else js_string(item) for item in value)
    if isinstance(value, dict):
        return "[object Object]"
    return str(value)


def js_number(value: Any = MISSING) -> float | int:
    """``Number(value)`` for JSON values (``Number()`` of nothing is NaN)."""
    if value is MISSING:
        return math.nan
    if value is None:
        return 0
    if value is True:
        return 1
    if value is False:
        return 0
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, list):
        if len(value) != 1:
            return 0 if not value else math.nan
        value = js_string(value[0])
    if not isinstance(value, str):
        return math.nan
    text = value.strip()
    if not text:
        return 0
    try:
        if re.fullmatch(r"[+-]?0[xX][0-9a-fA-F]+", text):
            return int(text, 16)
        if re.fullmatch(r"[+-]?0[bB][01]+", text):
            sign = -1 if text.startswith("-") else 1
            return sign * int(text.lstrip("+-")[2:], 2)
        if re.fullmatch(r"[+-]?0[oO][0-7]+", text):
            sign = -1 if text.startswith("-") else 1
            return sign * int(text.lstrip("+-")[2:], 8)
        if not re.fullmatch(r"[+-]?(?:Infinity|(?:(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?))", text):
            return math.nan
        return math.inf if text in ("+Infinity", "Infinity") else -math.inf if text == "-Infinity" else float(text)
    except ValueError:
        return math.nan


def _u16(text: str) -> bytes:
    return text.encode("utf-16-le", "surrogatepass")


def u16len(text: str) -> int:
    """``text.length``: UTF-16 code units."""
    return len(_u16(text)) // 2


def u16_slice(text: str, limit: int) -> str:
    """``text.slice(0, limit)``; a surrogate pair cut in two keeps its first half, as in JS."""
    return _u16(text)[: limit * 2].decode("utf-16-le", "surrogatepass")


def truncate(text: object, limit: int) -> str:
    """``text`` cut to ``limit`` UTF-16 code units, with a note (upstream ``util.truncate``)."""
    value = "" if text is None else str(text)
    units = u16len(value)
    if units <= limit:
        return value
    return f"{u16_slice(value, limit)}… ({units - limit} more chars)"


def short(text: object, limit: int) -> str:
    """Upstream's ``truncate(…).replace(/… \\(.*$/, '…')``: cut, with an ellipsis only."""
    return re.sub(r"… \(.*$", "…", truncate(text, limit), flags=re.S)


def one_line(text: object) -> str:
    """``String(text).replace(/\\s+/g, ' ').trim()``."""
    return re.sub(r"\s+", " ", "" if text is None else str(text)).strip()


# The JS whitespace set for String.prototype.trim (no \x1c-\x1f, no \x85, plus U+FEFF).
_JS_TRIM_RE = re.compile(
    "^[\t\n\v\f\r \u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]+|"
    "[\t\n\v\f\r \u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]+$"
)


def js_trim(text: str) -> str:
    return _JS_TRIM_RE.sub("", text)
