"""The paths in the header lines of a git diff. Shared by git.py and mcp_server.py.
Runs in the sandbox too: standard library only.
"""

from __future__ import annotations

import re

_C_ESCAPE = re.compile(rb'\\([0-3][0-7]{2}|[abtnvfr"\\])')
_C_CHARS = {b"a": b"\a", b"b": b"\b", b"t": b"\t", b"n": b"\n", b"v": b"\v", b"f": b"\f", b"r": b"\r", b'"': b'"', b"\\": b"\\"}


def header_path(text: str) -> str:
    """The path of a ``+++``, ``---`` or ``diff --git`` line, as git writes it: C-quoted when it has
    special or non-ASCII characters, followed by a tab (not in ``diff --git``) when it has a space."""
    text = text.removesuffix("\t")
    if len(text) < 2 or not (text.startswith('"') and text.endswith('"')):
        return text
    raw = _C_ESCAPE.sub(lambda m: _C_CHARS.get(m[1]) or bytes([int(m[1], 8)]), text[1:-1].encode("utf-8", "surrogatepass"))
    return raw.decode("utf-8", "replace")
