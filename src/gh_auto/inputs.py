"""Read and validate action inputs, loop settings and conversation names.

Ported from harness-action (src/inputs.mjs and src/core/action.mjs). Standard
library only; input text and JSON configuration are always handled as data.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
import math
import os
import re
import time
from typing import Any

HARNESS_IDS = ("pi", "opencode")
TOOLS = ("auto", "read-only", "edit", "full")
SEVERITIES = ("error", "warning", "notice")


def get_input(
    name: str,
    env: Mapping[str, str] | None = None,
    *,
    required: bool = False,
    trim: bool = True,
) -> str:
    """Read ``INPUT_<NAME>`` using GitHub's input-name convention."""
    source = os.environ if env is None else env
    key = f"INPUT_{name.replace(' ', '_').upper()}"
    value = source.get(key, "")
    value = "" if value is None else str(value)
    if trim:
        value = value.strip()
    if required and not value:
        raise ValueError(f"Input required and not supplied: {name}")
    return value


def get_bool(name: str, default: bool = False, env: Mapping[str, str] | None = None) -> bool:
    """Read an Actions-style boolean input."""
    value = get_input(name, env).lower()
    if not value:
        return default
    if value in ("true", "yes", "1", "on"):
        return True
    if value in ("false", "no", "0", "off"):
        return False
    raise ValueError(f'Input {name} must be a boolean, got "{value}"')


def get_list(name: str, env: Mapping[str, str] | None = None) -> list[str]:
    """Read newline/comma-separated items; ``\\,`` escapes a comma."""
    return [
        item.replace(r"\,", ",").strip()
        for item in re.split(r"\n|(?<!\\),", get_input(name, env))
        if item.replace(r"\,", ",").strip()
    ]


def _is_inline_json(raw: str) -> bool:
    return raw.startswith("{") or raw.startswith("[")


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"unexpected JSON constant {value}")


def _parse_json_input(name: str, raw: str, files: bool = True) -> Any:
    """Parse inline JSON, or a JSON file when file reads are enabled."""
    if not raw or (not _is_inline_json(raw) and not files):
        return None
    if _is_inline_json(raw):
        text = raw
    else:
        with open(raw, encoding="utf-8") as file:
            text = file.read()
    try:
        return json.loads(text, parse_constant=_reject_json_constant)
    except (ValueError, json.JSONDecodeError) as error:
        raise ValueError(f"Input {name} is not valid JSON: {error}") from None


def _validate_mcp_config(config: Any) -> Any:
    """Allow local MCP servers only; the sandbox cannot reach URL servers."""
    if config is None:
        return None
    if not isinstance(config, dict):
        raise ValueError("Input mcp_config must be an object of MCP server configurations")
    for name, server in config.items():
        if not isinstance(server, dict):
            raise ValueError(f'Input mcp_config entry "{name}" must be an object')
        if "url" in server:
            raise ValueError(
                f'Input mcp_config entry "{name}" uses url, but the sandbox has no network; '
                "use a local command/args/env server"
            )
        unsupported = [key for key in server if key not in ("command", "args", "env")]
        if unsupported:
            raise ValueError(
                f'Input mcp_config entry "{name}" must contain only command, args, env; '
                f"unsupported keys: {', '.join(unsupported)}"
            )
        if not isinstance(server.get("command"), str) or not server["command"]:
            raise ValueError(f'Input mcp_config entry "{name}" needs a command (a non-empty string)')
    return config


def _positive_number(name: str, raw: str, default: float) -> float:
    if not raw:
        return default
    number = math.nan
    try:
        if re.fullmatch(r"0[xX][0-9a-fA-F]+", raw):
            number = int(raw, 16)
        elif re.fullmatch(r"0[bB][01]+", raw):
            number = int(raw[2:], 2)
        elif re.fullmatch(r"0[oO][0-7]+", raw):
            number = int(raw[2:], 8)
        elif re.fullmatch(
            r"[+-]?(?:Infinity|(?:(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?))", raw
        ):
            number = float(raw)
    except ValueError:
        pass
    if not math.isfinite(number) or number <= 0:
        raise ValueError(f'Input {name} must be a positive number, got "{raw}"')
    return number


def _one_of(name: str, value: str, allowed: Sequence[str]) -> str:
    if value not in allowed:
        raise ValueError(f'Input {name} must be one of {", ".join(allowed)}; got "{value}"')
    return value


def _read_model(env: Mapping[str, str]) -> str:
    model = get_input("model", env)
    if not model:
        raise ValueError("Input required and not supplied: model (provider/model, e.g. cscs/<model>)")
    provider, separator, model_id = model.partition("/")
    if not separator or not provider or not model_id:
        raise ValueError(f'Input model must be provider/model; got "{model}"')
    return model


def _read_extra_models(env: Mapping[str, str], model: str) -> list[str]:
    """``extra_models``: more models of ``model``'s provider the agent may select, each
    ``provider/model`` or a bare id; returned as ``provider/model``. An entry with a slash is
    always ``provider/model``, so an id with a slash is written with its provider (``cscs/org/name``)."""
    provider = model.partition("/")[0]
    models = []
    for entry in get_list("extra_models", env):
        if "/" in entry:
            other, _, model_id = entry.partition("/")
            if other != provider or not model_id:
                raise ValueError(
                    f'Input extra_models: "{entry}" is not a model of the provider "{provider}" of `model`. The models of a run '
                    f"are all of one provider (one endpoint, one key): write {provider}/<model> or a bare model id "
                    f"(a model id with a slash with its provider: {provider}/org/name)")
            models.append(entry)
        else:
            models.append(f"{provider}/{entry}")
    return [m for m in dict.fromkeys(models) if m != model]


def read_inputs(env: Mapping[str, str] | None = None, *, files: bool = True) -> dict[str, Any]:
    """Parse every supported input; file reads can be disabled after prepare."""
    source = os.environ if env is None else env
    harness = _one_of("harness", get_input("harness", source) or "opencode", HARNESS_IDS)
    fail_on = get_input("fail_on", source)
    trigger_phrases = get_list("trigger_phrase", source)
    return {
        # What to run.
        "prompt": get_input("prompt", source, trim=False).strip(),
        "harness": harness,
        "model": _read_model(source),
        "extra_models": _read_extra_models(source, _read_model(source)),
        "harness_args": get_input("harness_args", source),
        "harness_config": _parse_json_input("harness_config", get_input("harness_config", source), files),
        "mcp_config": _validate_mcp_config(
            _parse_json_input("mcp_config", get_input("mcp_config", source), files)
        ),
        "skills": get_list("skills", source),
        "skills_token": get_input("skills_token", source),
        "skill": get_input("skill", source),
        "tools": _one_of("tools", get_input("tools", source) or "auto", TOOLS),
        "allow_bash": get_list("allow_bash", source),
        "allow_domains": get_list("allow_domains", source),
        "max_steps": _positive_number("max_steps", get_input("max_steps", source), 200),
        "timeout_minutes": _positive_number("timeout_minutes", get_input("timeout_minutes", source), 30),
        "json_schema": _parse_json_input("json_schema", get_input("json_schema", source), files),
        # Conversation and loop.
        "session": _one_of("session", get_input("session", source) or "auto", ("auto", "on", "off")),
        "session_key": re.sub(
            r"[^\w.-]+", "-", get_input("session_key", source), flags=re.ASCII
        )[:100],
        "ask_mode": _one_of("ask_mode", get_input("ask_mode", source) or "auto", ("auto", "always", "off")),
        "session_store": _one_of(
            "session_store", get_input("session_store", source) or "artifact", ("artifact", "cache")
        ),
        "max_iterations": math.floor(
            _positive_number("max_iterations", get_input("max_iterations", source), 0)
        )
        or 0,
        "loop_until": get_input("loop_until", source, trim=False).strip(),
        "open_pr": get_bool("open_pr", False, source),
        # Triggers (tag mode).
        "trigger_phrases": trigger_phrases or ["@harness"],
        "label_trigger": get_input("label_trigger", source) or "harness",
        "assignee_trigger": re.sub(r"^@", "", get_input("assignee_trigger", source), count=1),
        "track_progress": get_bool("track_progress", False, source),
        "use_sticky_comment": get_bool("use_sticky_comment", False, source),
        "post_comment": get_bool("post_comment", False, source),
        # Access control.
        "allowed_bots": get_list("allowed_bots", source),
        "allowed_non_write_users": get_list("allowed_non_write_users", source),
        "include_comments_by_actor": get_list("include_comments_by_actor", source),
        "exclude_comments_by_actor": get_list("exclude_comments_by_actor", source),
        # Git.
        "github_token": get_input("github_token", source),
        "base_branch": get_input("base_branch", source),
        "branch_prefix": get_input("branch_prefix", source) or "harness/",
        "branch_name_template": get_input("branch_name_template", source),
        "commit_mode": _one_of(
            "commit_mode",
            get_input("commit_mode", source) or "auto",
            ("auto", "pr-branch", "new-branch", "none"),
        ),
        # Reporting.
        "fail_on": _one_of("fail_on", fail_on, SEVERITIES) if fail_on else "",
        "on_agent_error": _one_of(
            "on_agent_error", get_input("on_agent_error", source) or "warn", ("warn", "fail")
        ),
        "commit_on_agent_error": get_bool("commit_on_agent_error", False, source),
        "annotations": get_bool("annotations", True, source),
        "sarif": get_bool("sarif", False, source),
        "artifact": get_bool("artifact", True, source),
        "display_report": get_bool("display_report", False, source),
        "show_full_output": get_bool("show_full_output", False, source),
        "working_directory": get_input("working_directory", source) or ".",
    }


def effective_tools(tools: str, mode: str) -> str:
    """Resolve ``auto`` to edit in tag mode and read-only in automation."""
    if tools != "auto":
        return tools
    return "edit" if mode == "tag" else "read-only"


def loop_settings(inputs: Mapping[str, Any]) -> dict[str, Any]:
    """Use five iterations for ``loop_until`` alone, otherwise one."""
    max_iterations = inputs["max_iterations"] or (5 if inputs["loop_until"] else 1)
    return {"max_iterations": max_iterations, "until": inputs["loop_until"] or ""}


def session_thread(inputs: Mapping[str, Any], ctx: Mapping[str, Any], mode: str) -> str | None:
    """Return the conversation key selected by session mode and context."""
    if inputs["session"] == "off" or mode == "skip":
        return None
    if inputs["session_key"]:
        return inputs["session_key"]
    if not ctx.get("number") and mode == "automation" and inputs["open_pr"]:
        return f"run-{ctx.get('run_id') or int(time.time() * 1000)}"
    if not ctx.get("number"):
        return None
    if mode == "tag" or inputs["session"] == "on":
        return f"{'pr' if ctx.get('is_pr') else 'issue'}-{ctx['number']}"
    return None


def session_cache_prefix(adapter_id: str, thread: str) -> str:
    """Return the cache-key prefix of one harness conversation."""
    return f"harness-session-v1-{adapter_id}-{thread}-"


def session_artifact_name(adapter_id: str, thread: str) -> str:
    """Return the stable artifact name of one harness conversation."""
    return f"harness-session-v1-{adapter_id}-{thread}"


def split_model(model: str) -> dict[str, str]:
    """Split at the first slash, retaining slashes in the model id."""
    if not model:
        return {"provider": "", "id": ""}
    provider, separator, model_id = model.partition("/")
    return {"provider": provider, "id": model_id} if separator else {"provider": "", "id": model}
