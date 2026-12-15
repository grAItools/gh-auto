"""Runs one coding-agent harness inside the AWF sandbox, at one tool level.

Usage (inside the sandbox)::

    run_harness.py --harness pi|opencode --tools read-only|edit|full --model MODEL
                   --prefix HARNESS_PREFIX --repo REPO_DIR --out OUT_DIR --prompt FILE

The harness talks only to AWF's OpenAI listener (``AWF_API_PROXY_OPENAI_URL``)
with a placeholder key. Its configuration is built here from the arguments,
in a scratch home under ``OUT_DIR``; the repository's own harness configuration
is ignored. Harness output goes to ``OUT_DIR/harness.jsonl`` and
``harness.stderr``, never to the step log.

The tool levels follow harness-action: ``read-only`` (no shell, no writes),
``edit`` (file writes, no shell), ``full`` (shell too). The configuration is
adapted from the adapters of GridTools/ci-workflows (agent-review/harnesses).

Standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
from pathlib import Path

PROVIDER = "awf-proxy"
PLACEHOLDER_KEY = "awf-placeholder"
PI_TOOLS = {
    "read-only": "read,grep,find,ls",
    "edit": "read,grep,find,ls,write,edit",
    "full": "read,grep,find,ls,write,edit,bash",
}
# Denied at every level, then per level. opencode applies the last matching rule.
OPENCODE_ALWAYS_DENIED = ["question", "subagent", "opencode_*"]
OPENCODE_DENIED = {
    "read-only": ["edit", "shell", "execute", "webfetch", "websearch"],
    "edit": ["shell", "execute", "webfetch", "websearch"],
    "full": [],
}


def scratch_env(out_dir: Path, proxy_url: str) -> dict[str, str]:
    """The harness's environment: a scratch home, and no proxy for the listener."""
    scratch = out_dir / "scratch"
    names = {"HOME": "home", "XDG_CONFIG_HOME": "config", "XDG_DATA_HOME": "data"}
    names.update({"XDG_CACHE_HOME": "cache", "XDG_STATE_HOME": "state", "TMPDIR": "tmp"})
    env = dict(os.environ)
    for name, directory in names.items():
        (scratch / directory).mkdir(parents=True, exist_ok=True)
        env[name] = str(scratch / directory)
    host = proxy_url.split("://", 1)[-1].split("/", 1)[0].rsplit(":", 1)[0]
    env["NO_PROXY"] = env["no_proxy"] = f"127.0.0.1,localhost,::1,{host}"
    env["NO_COLOR"] = "1"
    return env


def pi_command(args: argparse.Namespace, env: dict[str, str], base_url: str) -> list[str]:
    agent_dir = Path(env["HOME"]) / "pi-agent"
    agent_dir.mkdir(parents=True, exist_ok=True)
    env.update({"PI_CODING_AGENT_DIR": str(agent_dir), "PI_OFFLINE": "1", "PI_TELEMETRY": "0"})
    model = {"id": args.model, "name": args.model, "reasoning": False, "input": ["text"]}
    model.update({"contextWindow": 128000, "maxTokens": 16384})
    provider = {"baseUrl": base_url, "api": "openai-completions", "apiKey": PLACEHOLDER_KEY, "models": [model]}
    (agent_dir / "models.json").write_text(json.dumps({"providers": {PROVIDER: provider}}), encoding="utf-8")
    settings = {"httpIdleTimeoutMs": 60000, "retry": {"enabled": True, "maxRetries": 1, "baseDelayMs": 1000}}
    (agent_dir / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
    prefix = Path(args.prefix)
    cli = prefix / "node_modules/@earendil-works/pi-coding-agent/dist/bundle/cli.js"
    return [
        str(prefix / "node/bin/node"),
        str(cli),
        "--print",
        "--mode",
        "json",
        "--no-session",
        "--no-approve",
        "--no-context-files",
        "--tools",
        PI_TOOLS[args.tools],
        "--model",
        f"{PROVIDER}/{args.model}",
    ]


def opencode_command(args: argparse.Namespace, env: dict[str, str], base_url: str) -> list[str]:
    denied = OPENCODE_ALWAYS_DENIED + OPENCODE_DENIED[args.tools]
    settings = {"baseURL": base_url, "apiKey": PLACEHOLDER_KEY, "headerTimeout": 60000, "chunkTimeout": 60000}
    config = {
        "model": f"{PROVIDER}/{args.model}",
        "update": "disable",
        "share": "disabled",
        "experimental": {
            "policies": [
                {"action": "provider.use", "resource": "*", "effect": "deny"},
                {"action": "provider.use", "resource": PROVIDER, "effect": "allow"},
            ]
        },
        "permissions": [{"action": action, "resource": "*", "effect": "deny"} for action in denied],
        "agents": {"build": {"steps": 12}},
        "providers": {
            PROVIDER: {
                "name": "AWF proxy",
                "package": "@opencode/ai/providers/openai-compatible",
                "settings": settings,
                "models": {args.model: {"name": args.model}},
            }
        },
    }
    env.update(
        {
            "OPENCODE_CONFIG_CONTENT": json.dumps(config),
            "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
            "OPENCODE_DISABLE_MODELS_FETCH": "1",
            "OPENCODE_DISABLE_AUTOUPDATE": "1",
            "OPENCODE_DISABLE_FILEWATCHER": "1",
        }
    )
    binary = Path(args.prefix) / "node_modules/@opencode/cli-linux-x64-baseline/bin/opencode"
    model = f"{PROVIDER}/{args.model}"
    return [str(binary), "run", "--standalone", "--format", "json", "--agent", "build", "--model", model]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--harness", choices=("pi", "opencode"), required=True)
    parser.add_argument("--tools", choices=tuple(PI_TOOLS), required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--prefix", required=True)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--prompt", required=True)
    parser.add_argument("--timeout", type=int, default=300)
    args = parser.parse_args()

    proxy_url = os.environ.get("AWF_API_PROXY_OPENAI_URL", "")
    if not proxy_url:
        print("AWF_API_PROXY_OPENAI_URL is not set: not inside AWF with an API proxy")
        return 3
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    env = scratch_env(out_dir, proxy_url)
    # opencode takes its project directory from PWD, not from the process's working directory.
    env["PWD"] = args.repo
    base_url = f"{proxy_url.rstrip('/')}/v1"
    build = pi_command if args.harness == "pi" else opencode_command
    command = build(args, env, base_url)
    with (
        open(args.prompt, "rb") as prompt,
        open(out_dir / "harness.jsonl", "wb") as stdout,
        open(out_dir / "harness.stderr", "wb") as stderr,
    ):
        try:
            code = subprocess.run(  # noqa: S603
                command, cwd=args.repo, env=env, stdin=prompt, stdout=stdout, stderr=stderr, timeout=args.timeout, check=False
            ).returncode
        except subprocess.TimeoutExpired:
            code = 124
    # Where the scripted tool calls really wrote: a harness may work in a copy of the checkout.
    found = []
    for root in (args.repo, str(out_dir), "/tmp"):
        for directory, _, files in os.walk(root):
            found += [os.path.join(directory, name) for name in files if name in ("agent-edit.txt", "shell-proof.txt")]
    (out_dir / "locations.json").write_text(json.dumps(sorted(found)), encoding="utf-8")
    (out_dir / "harness.exit").write_text(f"{code}\n", encoding="utf-8")
    print(f"harness {args.harness} at tools={args.tools} exited with {code}")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
