"""OpenCode adapter (@opencode/cli 2.x): ``opencode run --format json --auto``.

Ported from harness-action (src/harness/opencode.mjs), with these differences:

- the only provider is the run's endpoint (AWF's listener), and a policy
  denies every other one;
- MCP servers are not ported yet. harness-action offers their tools through
  OpenCode's background service; without servers the run is ``--standalone``.

What matters, as upstream found: ordered ``permissions`` rules (the last match
wins), and OpenCode takes its project from ``$PWD``, not from the process's
working directory.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from . import Endpoint, Permissions

ID = "opencode"
BINARY = "node_modules/@opencode/cli-linux-x64-baseline/bin/opencode"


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
    return rules


def build_config(
    *, model: str, endpoint: Endpoint, perms: Permissions, mcp_servers: dict[str, Any], harness_config: dict[str, Any] | None
) -> dict[str, Any]:
    from . import deep_merge

    if mcp_servers:
        raise NotImplementedError("MCP servers are not ported for opencode yet")
    config: dict[str, Any] = {
        "$schema": "https://opencode.ai/config.json",
        "update": "disable",
        "share": "disabled",
        "permissions": permission_rules(perms),
        "experimental": {
            "policies": [_rule("provider.use", "*", "deny"), _rule("provider.use", endpoint.provider, "allow")]
        },
        "providers": {
            endpoint.provider: {
                "name": endpoint.provider,
                "package": "@opencode/ai/providers/openai-compatible",
                "settings": {"baseURL": endpoint.base_url, "apiKey": endpoint.api_key},
                "models": {model: {"name": model}},
            }
        },
    }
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
    warn: Any = None,  # noqa: ARG001
) -> dict[str, Any]:
    config = build_config(model=model, endpoint=endpoint, perms=perms, mcp_servers=mcp_servers, harness_config=harness_config)
    directory = Path(home) / ".config" / "opencode"  # XDG_CONFIG_HOME of the run
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "opencode.json").write_text(json.dumps(config, indent=2), encoding="utf-8")
    tmp = Path(home) / ".tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    env = {"TMPDIR": str(tmp), "OPENCODE_DISABLE_MODELS_FETCH": "1", "OPENCODE_DISABLE_AUTOUPDATE": "1"}
    return {"env": env, "model_arg": f"{endpoint.provider}/{model}"}


def command(*, prepared: dict[str, Any], prompt: str, extra_args: list[str], session_id: str | None) -> list[str]:
    session = ["-s", session_id] if session_id else []
    return ["run", "--standalone", "--format", "json", "--auto", "-m", prepared["model_arg"], *session, *extra_args, prompt]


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
