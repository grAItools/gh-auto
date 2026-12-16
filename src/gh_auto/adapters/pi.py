"""Pi adapter: ``pi --mode json --session-dir <dir>`` with a private agent directory.

Ported from harness-action (src/harness/pi.mjs). The provider is always the
run's endpoint (AWF's listener); Pi works offline.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from . import Endpoint, Permissions

ID = "pi"
PACKAGE = "node_modules/@earendil-works/pi-coding-agent/dist/bundle/cli.js"


# Files of pi's agent directory that hold providers, their endpoints and keys, or MCP servers.
FORBIDDEN_FILES = ("models.json", "auth.json", "mcp.json")


def harness_config_errors(config: dict[str, Any]) -> list[str]:
    """``harness_config`` maps file names of the agent directory to their content."""
    errors = []
    for name in config:
        if not isinstance(name, str) or name in ("", ".", "..") or "/" in name or "\\" in name or "\0" in name:
            errors.append(f"{name!s} (not a file name of the agent directory)")
        elif name.lower() in FORBIDDEN_FILES:
            errors.append(name)
    return errors


def program(prefix: str) -> list[str]:
    """Pi runs on the Node.js installed with it, not on the runner's."""
    return [str(Path(prefix) / "node/bin/node"), str(Path(prefix) / PACKAGE)]


def tool_list(perms: Permissions, *, mcp: bool = False) -> list[str]:
    tools = ["read", "grep", "find", "ls"]
    if perms.edit:
        tools += ["edit", "write"]
    if perms.bash != "none":
        tools.append("bash")  # pi cannot restrict bash to patterns
    if mcp:
        tools.append("mcp__*")  # an explicit list drops MCP tools otherwise
    return tools


def prepare(
    *,
    state_dir: str,
    home: str,  # noqa: ARG001  # same signature for every adapter
    model: str,
    endpoint: Endpoint,
    models: list[str] | None = None,
    perms: Permissions,
    mcp_servers: dict[str, Any],
    harness_config: dict[str, Any] | None,
    warn: Any = None,
) -> dict[str, Any]:
    from . import deep_merge

    agent_dir = Path(state_dir) / "pi-agent"
    agent_dir.mkdir(parents=True, exist_ok=True)
    servers: dict[str, Any] = {}
    for name, server in mcp_servers.items():
        if server.get("url"):
            raise ValueError(f'MCP server "{name}": remote servers are not supported (the sandbox has no network)')
        servers[name] = {"command": server["command"], "args": server.get("args", []), "env": server.get("env", {}), "exposure": "direct"}
    provider = {
        "baseUrl": endpoint.base_url,
        "api": "openai-completions",
        "apiKey": endpoint.api_key,
        # (the run's models: ``--model`` picks the default, the agent may select the others)
        "models": [{"id": m, "name": m} for m in dict.fromkeys([model, *(models or [])])],
    }
    files: dict[str, Any] = {"mcp.json": {"mcpServers": servers}, "models.json": {"providers": {endpoint.provider: provider}}}
    for name, content in (harness_config or {}).items():
        both = isinstance(files.get(name), dict) and isinstance(content, dict)
        files[name] = deep_merge(files[name], content) if both else content
    for name, content in files.items():
        text = content if isinstance(content, str) else json.dumps(content, indent=2)
        (agent_dir / Path(name).name).write_text(text, encoding="utf-8")  # (check_harness_config refuses such names first)
    if perms.bash == "allowlist" and warn:
        warn("pi cannot restrict bash to allow_bash patterns: the bash tool is enabled as a whole.")
    session_dir = Path(state_dir) / "pi-sessions"
    session_dir.mkdir(parents=True, exist_ok=True)
    return {
        "env": {"PI_CODING_AGENT_DIR": str(agent_dir), "PI_SKIP_VERSION_CHECK": "1", "PI_OFFLINE": "1", "PI_TELEMETRY": "0"},
        "args": ["--provider", endpoint.provider, "--model", model, "--tools", ",".join(tool_list(perms, mcp=bool(servers)))],
        "session_dir": str(session_dir),
    }


def command(*, prepared: dict[str, Any], prompt: str, extra_args: list[str], session_id: str | None) -> list[str]:
    session = ["--session", session_id] if session_id else []
    return ["--mode", "json", "--session-dir", prepared["session_dir"], *session, *prepared["args"], *extra_args, prompt]


def import_session(*, directory: str, prepared: dict[str, Any], **_: Any) -> str | None:
    saved, meta = Path(directory) / "pi-sessions", Path(directory) / "meta.json"
    if not saved.is_dir() or not meta.is_file():
        return None
    shutil.copytree(saved, prepared["session_dir"], dirs_exist_ok=True, symlinks=True)
    return json.loads(meta.read_text(encoding="utf-8")).get("sessionId")


def export_session(*, directory: str, prepared: dict[str, Any], **_: Any) -> bool:
    source = Path(prepared["session_dir"])
    if not source.is_dir():
        return False
    target = Path(directory) / "pi-sessions"
    shutil.rmtree(target, ignore_errors=True)
    shutil.copytree(source, target, symlinks=True)
    return True


def _text(content: Any, separator: str) -> str:
    items = content if isinstance(content, list) else []
    return separator.join(str(c.get("text", "")) for c in items if isinstance(c, dict) and c.get("type") == "text")


def parse(obj: dict[str, Any]) -> list[dict[str, Any]]:
    kind = obj.get("type")
    if kind == "session":
        return [{"t": "session", "id": obj.get("id")}]
    if kind == "tool_execution_start":
        return [{"t": "tool", "name": obj.get("toolName"), "input": obj.get("args")}]
    if kind == "tool_execution_end":
        result = obj.get("result") if isinstance(obj.get("result"), dict) else {}
        text = _text(result.get("content"), "\n")
        error = (text or "error") if obj.get("isError") else None
        return [{"t": "tool_result", "name": obj.get("toolName"), "output": text, "error": error}]
    if kind == "message_end":
        message = obj.get("message") if isinstance(obj.get("message"), dict) else {}
        if message.get("role") != "assistant":
            return []
        events: list[dict[str, Any]] = []
        text = _text(message.get("content"), "")
        if text:
            events.append({"t": "text", "text": text})
        usage = message.get("usage")
        if isinstance(usage, dict):
            events.append(
                {"t": "usage", "input": (usage.get("input") or 0) + (usage.get("cacheRead") or 0), "output": usage.get("output") or 0}
            )
        if message.get("stopReason") == "error" or message.get("errorMessage"):
            events.append({"t": "error", "message": message.get("errorMessage") or "pi: model call failed"})
        return events
    return []
