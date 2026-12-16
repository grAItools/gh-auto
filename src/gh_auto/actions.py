"""Workflow commands, step outputs and the job summary (the runner side of a step).

Ported from harness-action (src/core/action.mjs), a dependency-free stand-in for
``@actions/core``. Host code only (Prepare and Publish).

Text the agent chose (paths, messages, findings) reaches the log through these
functions only: ``info`` prints one line (a newline could start a line with
``::``, which the runner reads as a command), and the message and properties of
a command are escaped as the runner expects.
"""

from __future__ import annotations

import contextlib
import os
import re
import secrets
import sys
from collections.abc import Iterator
from typing import Any


def _escape_data(text: object) -> str:
    return str(text).replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _escape_property(text: object) -> str:
    return _escape_data(text).replace(":", "%3A").replace(",", "%2C")


def _write(line: str) -> None:
    sys.stdout.write(line + "\n")
    sys.stdout.flush()


def command(kind: str, message: object, properties: dict[str, Any] | None = None) -> None:
    props = ",".join(
        f"{key}={_escape_property(value)}"
        for key, value in (properties or {}).items()
        if value is not None and value != ""
    )
    _write(f"::{kind}{' ' + props if props else ''}::{_escape_data(message)}")


def info(message: object) -> None:
    _write(re.sub(r"[\r\n]", " ", str(message)))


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
    _write(f"::group::{re.sub(r'[\r\n]', ' ', name)}")
    try:
        yield
    finally:
        _write("::endgroup::")


def set_output(name: str, value: object, env: dict[str, str] | None = None) -> None:
    """One step output, in the ``GITHUB_OUTPUT`` file with a random delimiter."""
    text = value if isinstance(value, str) else "" if value is None else str(value)
    file = (os.environ if env is None else env).get("GITHUB_OUTPUT")
    if not file:
        _write(f"[output] {name}={text[:200] + '…' if len(text) > 200 else text}")
        return
    delimiter = f"ghadelim_{secrets.token_hex(16)}"
    with open(file, "a", encoding="utf-8") as handle:
        handle.write(f"{name}<<{delimiter}\n{text}\n{delimiter}\n")


def summary(markdown: str, env: dict[str, str] | None = None) -> None:
    file = (os.environ if env is None else env).get("GITHUB_STEP_SUMMARY")
    if file:
        with open(file, "a", encoding="utf-8") as handle:
            handle.write(markdown + "\n")


def read_outputs(file: str | os.PathLike[str]) -> dict[str, str]:
    """The outputs a step wrote (tests and the end-to-end check)."""
    with open(file, encoding="utf-8") as handle:
        text = handle.read()
    return {m.group(1): m.group(3) for m in re.finditer(r"^([\w-]+)<<(ghadelim_[\w-]+)\n([\s\S]*?)\n\2$", text, re.M)}
