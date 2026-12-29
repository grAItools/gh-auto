"""Harness adapters: one module per harness, with the same functions.

An adapter module provides::

    ID                                     the harness name
    program(prefix) -> list[str]           the command that starts the harness
    prepare(...) -> dict                   writes the harness configuration, returns "prepared"
    command(prepared, prompt, ...) -> list[str]
    parse(obj) -> list[Event]              one line of harness output to normalised events
    import_session(...) / export_session(...)
    harness_config_errors(config) -> list[str]   what ``harness_config`` may not set

Ported from harness-action (src/harness/). Runs inside the sandbox: standard
library only.
"""

from __future__ import annotations

import subprocess
import tempfile
from dataclasses import dataclass
from types import ModuleType
from typing import Any

from . import opencode, pi

ADAPTERS: dict[str, ModuleType] = {"pi": pi, "opencode": opencode}
TOOL_LEVELS = ("read-only", "edit", "full")


def get_adapter(name: str) -> Any:
    try:
        return ADAPTERS[name]
    except KeyError:
        raise ValueError(f'Unknown harness "{name}" (expected one of {", ".join(ADAPTERS)})') from None


@dataclass(frozen=True)
class Permissions:
    """The portable tool level, as every adapter needs it.

    read-only: read and search only; no shell, whatever ``allow_bash`` says (``npm test*`` runs
      code that can write anywhere in the workspace).
    edit: also edit and write files in the workspace; shell limited to ``allow_bash``.
    full: also any shell command and web tools.
    """

    level: str
    edit: bool
    bash: str  # "none" | "allowlist" | "all"
    allow_bash: tuple[str, ...]
    web: bool


def permission_profile(tools: str, allow_bash: list[str] | tuple[str, ...] = ()) -> Permissions:
    if tools not in TOOL_LEVELS:
        raise ValueError(f'Unknown tools level "{tools}" (expected one of {", ".join(TOOL_LEVELS)})')
    if tools == "read-only":
        allow_bash = ()
    bash = "all" if tools == "full" else ("allowlist" if allow_bash else "none")
    return Permissions(level=tools, edit=tools != "read-only", bash=bash, allow_bash=tuple(allow_bash), web=tools == "full")


@dataclass(frozen=True)
class Endpoint:
    """Where the harness sends its requests: AWF's listener, with a placeholder key."""

    provider: str
    base_url: str
    api_key: str = "awf-placeholder"


def capture(argv: list[str], *, env: dict[str, str], cwd: str, timeout: float = 120, detach: bool = False) -> tuple[int, str, str]:
    """Runs a short helper command of a harness. Never raises.

    ``detach``: the command leaves a daemon behind; output goes to files, not pipes, since
    the daemon would keep a pipe open and the read would wait for it."""
    if not detach:
        try:
            done = subprocess.run(  # noqa: S603
                argv, env=env, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout, check=False
            )
        except subprocess.TimeoutExpired:
            return 124, "", "timeout"
        except OSError as error:
            return 127, "", str(error)
        return done.returncode, done.stdout.decode("utf-8", "replace"), done.stderr.decode("utf-8", "replace")
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        try:
            code = subprocess.run(  # noqa: S603
                argv, env=env, cwd=cwd, stdin=subprocess.DEVNULL, stdout=out, stderr=err, timeout=timeout, check=False
            ).returncode
        except subprocess.TimeoutExpired:
            code = 124
        except OSError as error:
            return 127, "", str(error)
        out.seek(0)
        err.seek(0)
        return code, out.read(64_000).decode("utf-8", "replace"), err.read(64_000).decode("utf-8", "replace")


def deep_merge(base: Any, extra: Any) -> Any:
    """Objects merge recursively; everything else, lists included, is replaced."""
    if not isinstance(base, dict) or not isinstance(extra, dict):
        return base if extra is None else extra
    merged = dict(base)
    for key, value in extra.items():
        merged[key] = deep_merge(merged[key], value) if isinstance(value, dict) and isinstance(merged.get(key), dict) else value
    return merged


# In `harness_config` these keys would point the harness at another endpoint or give it its own
# key; both are AWF's (ADR 0002).
_ENDPOINT_KEYS = {"baseurl", "base_url", "apikey", "api_key", "apikeyenv", "api_key_env"}


def _endpoint_keys(value: Any, at: str) -> list[str]:
    found: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            where = f"{at}.{key}" if at else str(key)
            if str(key).lower() in _ENDPOINT_KEYS:
                found.append(where)
            found += _endpoint_keys(item, where)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            found += _endpoint_keys(item, f"{at}[{index}]")
    return found


def check_harness_config(harness: str, config: Any) -> None:
    """Refuses a ``harness_config`` that redefines the provider, its endpoint or key, or adds MCP
    servers (remote ones need the network; local ones go through ``mcp_config``). Raises
    ``ValueError`` naming every refused key."""
    if config is None:
        return
    if not isinstance(config, dict):
        raise ValueError("Input harness_config must be a JSON object")
    errors = list(get_adapter(harness).harness_config_errors(config))
    errors += [f"{key} (an endpoint or a key)" for key in _endpoint_keys(config, "")]
    if errors:
        raise ValueError(
            f"Input harness_config cannot set: {', '.join(dict.fromkeys(errors))}. The provider, its endpoint and "
            "its key are fixed by the action (the `model` input, AWF's API proxy); MCP servers go in `mcp_config` "
            "(local servers only: the sandbox has no network)."
        )
