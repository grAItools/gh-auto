"""Workflow commands, step outputs and the job summary (the runner side of a step).

Ported from harness-action (src/core/action.mjs), a dependency-free stand-in for
``@actions/core``. Host code only (Prepare and Publish).

Text the agent chose (paths, messages, findings) reaches the log through these
functions only: ``info`` and ``group`` print one line (a newline could start a
line with ``::``, which the runner reads as a command), with ``##[`` (the
runner's legacy command syntax, read anywhere in a line) and a leading ``::``
(read after leading blanks) broken by a zero-width space, and the message and
properties of a command are escaped as the runner expects, with ``##[`` broken
in the whole line (properties included) but the value of ``add-mask``. Nothing written here
raises on text that is not valid Unicode (a lone surrogate from JSON, a file
name that is not UTF-8): it is replaced.
"""

from __future__ import annotations

import contextlib
import os
import re
import secrets
import sys
from collections.abc import Iterator
from typing import Any


_ZWSP = "\u200b"


def safe_text(text: object) -> str:
    """``text`` without what cannot be encoded as UTF-8 (lone surrogates are replaced)."""
    return str(text).encode("utf-8", "replace").decode("utf-8")


def plain_line(text: object) -> str:
    """One line of the log that the runner cannot read as a workflow command."""
    line = re.sub(r"[\r\n]", " ", safe_text(text)).replace("##[", f"#{_ZWSP}#[")
    blanks = len(line) - len(line.lstrip())
    if line[blanks:].startswith("::"):
        line = f"{line[:blanks]}:{_ZWSP}{line[blanks + 1:]}"
    return line


def _escape_data(text: object) -> str:
    return safe_text(text).replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _escape_property(text: object) -> str:
    return _escape_data(text).replace(":", "%3A").replace(",", "%2C")


def _write(line: str) -> None:
    sys.stdout.write(safe_text(line) + "\n")
    sys.stdout.flush()


def command(kind: str, message: object, properties: dict[str, Any] | None = None) -> None:
    props = ",".join(
        f"{key}={_escape_property(value)}"
        for key, value in (properties or {}).items()
        if value is not None and value != ""
    )
    head = f"::{kind}{' ' + props if props else ''}::".replace("##[", f"#{_ZWSP}#[")
    data = _escape_data(message)
    if kind != "add-mask":  # (a secret is masked as it is)
        data = data.replace("##[", f"#{_ZWSP}#[")
    # (the head ends with "::", so no "##[" spans the head and the value)
    _write(f"{head}{data}")


def info(message: object) -> None:
    _write(plain_line(message))


def notice(message: object, properties: dict[str, Any] | None = None) -> None:
    command("notice", message, properties)


def warning(message: object, properties: dict[str, Any] | None = None) -> None:
    command("warning", message, properties)


def error(message: object, properties: dict[str, Any] | None = None) -> None:
    command("error", message, properties)


def mask(secret: str | None) -> None:
    if secret:
        command("add-mask", secret)


@contextlib.contextmanager
def group(name: str) -> Iterator[None]:
    _write(f"::group::{plain_line(name)}")
    try:
        yield
    finally:
        _write("::endgroup::")


def set_output(name: str, value: object, env: dict[str, str] | None = None) -> None:
    """One step output, in the ``GITHUB_OUTPUT`` file with a random delimiter."""
    text = safe_text(value if isinstance(value, str) else "" if value is None else str(value))
    file = (os.environ if env is None else env).get("GITHUB_OUTPUT")
    if not file:
        _write(plain_line(f"[output] {name}={text[:200] + '…' if len(text) > 200 else text}"))
        return
    delimiter = f"ghadelim_{secrets.token_hex(16)}"
    with open(file, "a", encoding="utf-8") as handle:
        handle.write(f"{name}<<{delimiter}\n{text}\n{delimiter}\n")


def summary(markdown: str, env: dict[str, str] | None = None) -> None:
    file = (os.environ if env is None else env).get("GITHUB_STEP_SUMMARY")
    if file:
        with open(file, "a", encoding="utf-8") as handle:
            handle.write(safe_text(markdown) + "\n")


def read_outputs(file: str | os.PathLike[str]) -> dict[str, str]:
    """The outputs a step wrote (tests and the end-to-end check)."""
    with open(file, encoding="utf-8") as handle:
        text = handle.read()
    return {m.group(1): m.group(3) for m in re.finditer(r"^([\w-]+)<<(ghadelim_[\w-]+)\n([\s\S]*?)\n\2$", text, re.M)}
