"""OpenCode adapter (@opencode/cli 2.x): ``opencode run --format json --auto``.

Ported from harness-action (src/harness/opencode.mjs), with these differences:

- the only provider is the run's endpoint (AWF's listener), and a policy
  denies every other one;
- only stdio MCP servers (the sandbox has no network);
- without MCP servers the run is ``--standalone`` (a private server).

Ordered ``permissions`` rules (the last match wins). A new version may bring new
tools, allowed until a rule here denies them: the end-to-end check knows the
tools of each level and fails on another. OpenCode took its project from
``$PWD`` before 2.4.3, from the working directory since: a run sets both. With MCP servers the run uses the
background service, as upstream does:

- servers connect asynchronously and a session only gets the tools of servers
  connected when it is created. ``run --standalone`` never offers MCP tools in
  2.5; in 2.2.7 it offers those of servers that connected in time, and none of
  a server that takes a few seconds (both measured then, not in 2.6.7). So the run starts the service
  inside the run's HOME/XDG tree, waits for ``mcp list`` to show every server in
  a final state, and stops it afterwards;
- the service is found through ``$TMPDIR`` and binds a fixed port unless told
  otherwise: the run gets its own TMPDIR and port;
- ``codemode: false`` puts the MCP tools in the model's tool list
  (``harness_<tool>``) instead of behind the Code Mode ``execute`` tool.
"""

from __future__ import annotations

import json
import re
import socket
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from . import Endpoint, Permissions

ID = "opencode"
BINARY = "node_modules/@opencode/cli-linux-x64-baseline/bin/opencode"


# Keys of opencode.json that choose providers, their endpoints and keys, or MCP servers.
FORBIDDEN_CONFIG = ("provider", "providers", "enabled_providers", "disabled_providers", "mcp")


def harness_config_errors(config: dict[str, Any]) -> list[str]:
    errors = [key for key in FORBIDDEN_CONFIG if key in config]
    experimental = config.get("experimental")
    if isinstance(experimental, dict) and "policies" in experimental:
        errors.append("experimental.policies")  # (the policy that denies every other provider)
    return errors


def program(prefix: str) -> list[str]:
    return [str(Path(prefix) / BINARY)]


def _rule(action: str, resource: str, effect: str) -> dict[str, str]:
    return {"action": action, "resource": resource, "effect": effect}


def permission_rules(perms: Permissions) -> list[dict[str, str]]:
    rules = [
        _rule("*", "*", "allow"),
        _rule("question", "*", "deny"),  # nobody is there to answer
        _rule("read", "*.env", "deny"),
        _rule("read", "*.env.*", "deny"),
        _rule("read", "*.env.example", "allow"),
    ]
    if not perms.edit:
        rules.append(_rule("edit", "*", "deny"))
    if perms.bash == "none":
        rules += [_rule("shell", "*", "deny"), _rule("execute", "*", "deny")]
    if perms.bash == "allowlist":
        rules += [_rule("shell", "*", "deny"), _rule("execute", "*", "deny")]
        rules += [_rule("shell", pattern, "allow") for pattern in perms.allow_bash]
    if not perms.web:
        rules += [_rule("webfetch", "*", "deny"), _rule("websearch", "*", "deny")]
        # The run is one session in one checkout: no other sessions, no other directory, no new worktrees.
        rules += [_rule("opencode_session_*", "*", "deny"), _rule("opencode_worktree_*", "*", "deny")]
    return rules


def build_config(
    *, model: str, endpoint: Endpoint, perms: Permissions, mcp_servers: dict[str, Any], harness_config: dict[str, Any] | None,
    models: list[str] | None = None,
) -> dict[str, Any]:
    from . import deep_merge

    servers: dict[str, Any] = {}
    for name, server in mcp_servers.items():
        if server.get("url"):
            raise ValueError(f'MCP server "{name}": remote servers are not supported (the sandbox has no network)')
        servers[name] = {
            "type": "local",
            "command": [server["command"], *server.get("args", [])],
            "environment": server.get("env", {}),
            "codemode": False,
        }
    config: dict[str, Any] = {
        "$schema": "https://opencode.ai/config.json",
        "update": "disable",
        "share": "disabled",
        "automations": False,  # (prompts and commands on a timer: nothing outlives the run)
        "permissions": permission_rules(perms),
        "experimental": {
            "policies": [_rule("provider.use", "*", "deny"), _rule("provider.use", endpoint.provider, "allow")]
        },
        "providers": {
            endpoint.provider: {
                "name": endpoint.provider,
                "package": "@opencode/ai/providers/openai-compatible",
                "settings": {"baseURL": endpoint.base_url, "apiKey": endpoint.api_key},
                # (the run's models: ``-m`` picks the default, the agent may select the others)
                "models": {m: {"name": m} for m in dict.fromkeys([model, *(models or [])])},
            }
        },
    }
    if servers:
        config["mcp"] = {"servers": servers}
    return deep_merge(config, harness_config) if isinstance(harness_config, dict) else config


def prepare(
    *,
    state_dir: str,  # noqa: ARG001  # same signature for every adapter
    home: str,
    model: str,
    endpoint: Endpoint,
    perms: Permissions,
    mcp_servers: dict[str, Any],
    harness_config: dict[str, Any] | None,
    models: list[str] | None = None,
    warn: Any = None,  # noqa: ARG001
) -> dict[str, Any]:
    config = build_config(model=model, endpoint=endpoint, perms=perms, mcp_servers=mcp_servers, harness_config=harness_config,
                          models=models)
    directory = Path(home) / ".config" / "opencode"  # XDG_CONFIG_HOME of the run
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "opencode.json").write_text(json.dumps(config, indent=2), encoding="utf-8")
    tmp = Path(home) / ".tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    env = {"TMPDIR": str(tmp), "OPENCODE_DISABLE_MODELS_FETCH": "1", "OPENCODE_DISABLE_AUTOUPDATE": "1"}
    servers = (config.get("mcp") or {}).get("servers") or {}
    return {"env": env, "model_arg": f"{endpoint.provider}/{model}", "mcp_names": list(servers)}


def command(*, prepared: dict[str, Any], prompt: str, extra_args: list[str], session_id: str | None) -> list[str]:
    session = ["-s", session_id] if session_id else []
    # MCP tools are offered only through the background service (see the module docstring).
    standalone = [] if prepared.get("mcp_names") else ["--standalone"]
    # opencode takes one --model: one in harness_args (another of the run's models) replaces the default
    chosen = any(a in ("-m", "--model") or a.startswith(("-m=", "--model=")) for a in extra_args)
    model = [] if chosen else ["-m", prepared["model_arg"]]
    return ["run", *standalone, "--format", "json", "--auto", *model, *session, *extra_args, prompt]


def free_port() -> int:
    """A port of 127.0.0.1 that is free right now (the system picks it; ``service set port 0`` is refused)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def mcp_ready(output: str, names: list[str]) -> bool:
    """``opencode mcp list`` shows every server in a final state (``✓ name  connected``, failed…)."""
    return all(
        re.search(rf"^\s*\S*\s*{re.escape(name)}\s+(connected|failed|error|disabled|needs[_ ]auth)", output, re.M | re.I)
        for name in names
    )


SERVICE_WAIT_SECONDS = 60


def before_run(
    *, program: list[str], env: dict[str, str], cwd: str, prepared: dict[str, Any], log: Callable[[str], None] = print, **_: Any
) -> bool:
    """With MCP servers: starts the service on a port of its own and waits until every server
    has connected (or failed). Without, the run is ``--standalone`` and needs nothing."""
    from . import capture

    names = prepared.get("mcp_names") or []
    if not names:
        return True
    # The port is free when picked, not reserved: if something takes it first, once more on another.
    for _attempt in range(2):
        capture([*program, "service", "set", "port", str(free_port())], env=env, cwd=cwd, timeout=30)
        code, stdout, stderr = capture([*program, "service", "start"], env=env, cwd=cwd, timeout=60, detach=True)
        if code == 0 or not re.search(r"in use", stdout + stderr, re.I):
            break
    deadline = time.monotonic() + SERVICE_WAIT_SECONDS
    last = ""
    while time.monotonic() < deadline:
        last = capture([*program, "mcp", "list"], env=env, cwd=cwd, timeout=30)[1]
        if mcp_ready(last, names):
            log(f"OpenCode: MCP servers ready: {' '.join(last.split())[:300]}")
            return True
        time.sleep(0.5)
    log(f"OpenCode: MCP servers not all connected after {SERVICE_WAIT_SECONDS}s: {' '.join(last.split())[:600]}")
    return False


def cleanup(*, program: list[str], env: dict[str, str], cwd: str, prepared: dict[str, Any], **_: Any) -> None:
    from . import capture

    if prepared.get("mcp_names"):
        capture([*program, "service", "stop"], env=env, cwd=cwd, timeout=30)


def import_session(*, program: list[str], env: dict[str, str], cwd: str, directory: str, **_: Any) -> str | None:
    from . import capture

    saved, meta = Path(directory) / "opencode-session.json", Path(directory) / "meta.json"
    if not saved.is_file() or not meta.is_file():
        return None
    session_id = json.loads(meta.read_text(encoding="utf-8")).get("sessionId")
    code, _, _ = capture([*program, "session", "import", str(saved)], env=env, cwd=cwd)
    return session_id if code == 0 else None


def export_session(*, program: list[str], env: dict[str, str], cwd: str, directory: str, session_id: str, **_: Any) -> bool:
    from . import capture

    code, stdout, _ = capture([*program, "session", "export", session_id], env=env, cwd=cwd)
    start = stdout.find("{")
    if code != 0 or start < 0:
        return False
    (Path(directory) / "opencode-session.json").write_text(stdout[start:], encoding="utf-8")
    return True


def parse(obj: dict[str, Any]) -> list[dict[str, Any]]:
    part = obj.get("part") if isinstance(obj.get("part"), dict) else {}
    kind = obj.get("type")
    if kind == "step_start":
        return [{"t": "session", "id": obj["sessionID"]}] if obj.get("sessionID") else []
    if kind == "text":
        return [{"t": "text", "text": part["text"]}] if part.get("text") else []
    if kind == "tool_use":
        state = part.get("state") if isinstance(part.get("state"), dict) else {}
        events: list[dict[str, Any]] = [{"t": "tool", "name": part.get("tool"), "input": state.get("input")}]
        if state.get("status") in ("completed", "error"):
            error = (state.get("error") or "error") if state["status"] == "error" else None
            events.append({"t": "tool_result", "name": part.get("tool"), "output": state.get("output") or "", "error": error})
        return events
    if kind == "step_finish":
        tokens = part.get("tokens") if isinstance(part.get("tokens"), dict) else {}
        cache = tokens.get("cache") if isinstance(tokens.get("cache"), dict) else {}
        return [
            {
                "t": "usage",
                "input": (tokens.get("input") or 0) + (cache.get("read") or 0),
                "output": (tokens.get("output") or 0) + (tokens.get("reasoning") or 0),
            }
        ]
    if kind == "error":
        error = obj.get("error") if isinstance(obj.get("error"), dict) else {}
        data = error.get("data") if isinstance(error.get("data"), dict) else {}
        return [{"t": "error", "message": data.get("message") or error.get("message") or error.get("name") or "opencode error"}]
    return []
