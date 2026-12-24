"""Host side of the Run stage: starts the sandboxed run under AWF.

Usage (on the runner, through ``bin/gh-auto-awf``)::

    GH_AUTO_INFERENCE_KEY=... gh-auto-awf --model PROVIDER/MODEL [--model ...] --workspace DIR
        --state-dir DIR --root DIR --awf-bin PATH --image-tag TAG --diag-dir DIR [--allow-domain D ...]

The models of a run (ADR 0002) are AWF's ``allowedModels``: all of one provider,
so one endpoint. The action passes ``model`` and ``extra_models``; the proxy
refuses a request for any other model.

This is the only process that holds the provider key. It hands the key to AWF,
whose API proxy keeps it; the agent gets a placeholder (ADR 0002). ``awf`` is
started with an environment built here from nothing: no variable of the step, so no
GitHub token, reaches it.

Standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

KEY_ENV = "GH_AUTO_INFERENCE_KEY"
BASE_URL_ENV = "GH_AUTO_OPENAI_BASE_URL"
PROVIDERS_FILE = Path(__file__).with_name("providers.json")
MODEL = re.compile(r"([a-z][a-z0-9-]{0,31})/([A-Za-z0-9][A-Za-z0-9._:/-]{0,127})", re.ASCII)
DOMAIN = re.compile(r"(\*\.)?([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,}", re.ASCII)
HOST = re.compile(r"[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?", re.ASCII)
AUDIT_LIMIT = 8 << 20
BLOCKED_SHOWN = 20
# AWF needs these mount points with 'filesystem.allowWrite'.
MOUNT_POINTS = ("/tmp/gh-aw/sandbox/firewall/audit", "/tmp/gh-aw/sandbox/firewall/logs", "/tmp/gh-aw/mcp-logs")  # noqa: S108

# AWF's false alarm on a hard-linked file: it then scans its own packaged files, whose directories
# all have inode 0, and takes them for a loop (ADR 0002).
HARD_LINK_FAILURE = "Cannot safely protect host executables through recursive mount: /snapshot/"
HARD_LINK_ERROR = (
    "::error::AWF did not start, most likely because a file in the workspace has a hard link, which AWF cannot handle. "
    "List them with 'find . -type f -links +1' before this action, and make copies instead: "
    "'git clone --no-hardlinks', or 'package-import-method=copy' for pnpm."
)


def resolve_model(model: str, providers: dict[str, str]) -> tuple[str, str]:
    """``provider/model`` to (base URL, model id). The provider must be in the table."""
    match = MODEL.fullmatch(model)
    if not match:
        raise ValueError("model must be provider/model, e.g. cscs/<model id>")
    provider, model_id = match.group(1), match.group(2)
    if provider not in providers:
        raise ValueError(f'unknown provider "{provider}" (known: {", ".join(sorted(providers))})')
    return providers[provider], model_id


def resolve_models(models: list[str], providers: dict[str, str]) -> tuple[str, list[str]]:
    """The run's ``provider/model`` list to (base URL, model ids): one provider, so one endpoint."""
    if not models:
        raise ValueError("no model given")
    resolved = [resolve_model(model, providers) for model in models]
    if len({base_url for base_url, _ in resolved}) != 1 or len({m.split("/", 1)[0] for m in models}) != 1:
        raise ValueError("the models of a run must all be of one provider (one endpoint)")
    return resolved[0][0], list(dict.fromkeys(model_id for _, model_id in resolved))


def awf_config(
    *, workspace: str, models: list[str], allow_domains: list[str], max_turns: int, timeout_minutes: int
) -> dict[str, Any]:
    for domain in allow_domains:
        if not DOMAIN.fullmatch(domain):
            raise ValueError(f'invalid domain "{domain}" in allow_domains')
    return {
        # Empty by default: the agent reaches only AWF's API proxy.
        "network": {"allowDomains": allow_domains},
        "apiProxy": {
            "targets": {"openai": {"baseUrlEnv": BASE_URL_ENV}},
            "allowedModels": [f"openai/{model}" for model in models],
            "modelCatalogue": {"enabled": False},
            "maxTurns": max_turns,
            "maxPermissionDenied": 5,
        },
        # The turn cap is the bound of a run: the hourly limit never ends one before it.
        "rateLimiting": {"requestsPerMinute": 30, "requestsPerHour": max(200, max_turns)},
        "container": {"agentTimeout": timeout_minutes, "memoryLimit": "6g"},
        "filesystem": {"allowWrite": [workspace]},
        "logging": {"logLevel": "info"},
    }


def awf_command(args: argparse.Namespace, config_file: str) -> list[str]:
    command = [
        "/usr/bin/sudo",
        f"--preserve-env=OPENAI_API_KEY,{BASE_URL_ENV}",
        args.awf_bin,
        "--config",
        config_file,
        "--audit-dir",
        str(Path(args.diag_dir) / "audit"),
        "--proxy-logs-dir",
        str(Path(args.diag_dir) / "logs"),
        "--image-tag",
        args.image_tag,
        "--container-workdir",
        args.workspace,
    ]
    if args.host_access:
        command.append("--enable-host-access")
    entry = str(Path(args.root) / "bin" / "gh-auto-run")
    return [*command, "--", "/usr/bin/python3", "-I", "-S", "-B", entry, args.state_dir]


def safe_line(raw: bytes) -> str:
    """A line of the sandbox's output that the runner cannot read as a workflow command."""
    text = raw.decode("utf-8", "replace").rstrip("\n").replace("\r", "").replace("\x00", "")
    return "awf| " + text.replace("##[", "#​#[")


def _audit_log(path: Path) -> bytes:
    """AWF's audit log, at most AUDIT_LIMIT bytes; with sudo when only root may read it."""
    try:
        with path.open("rb") as file:
            return file.read(AUDIT_LIMIT)
    except PermissionError:
        done = subprocess.run(["/usr/bin/sudo", "-n", "/usr/bin/head", "-c", str(AUDIT_LIMIT), "--", str(path)],  # noqa: S603
                              stdin=subprocess.DEVNULL, capture_output=True, timeout=60, check=False)
        return done.stdout
    except OSError:
        return b""


def blocked_hosts(audit: bytes) -> list[str]:
    """The hosts AWF's proxy refused, in order of first request. The agent chose the names: only host-shaped ones are kept."""
    hosts: dict[str, None] = {}
    for line in audit.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict) or "DENIED" not in str(event.get("decision")):
            continue
        host = event.get("host")
        host = host.lower().rsplit(":", 1)[0] if isinstance(host, str) else ""
        if HOST.fullmatch(host):
            hosts[host] = None
    return list(hosts)


def blocked_warning(hosts: list[str]) -> str:
    more = f" and {len(hosts) - BLOCKED_SHOWN} more" if len(hosts) > BLOCKED_SHOWN else ""
    return (f"::warning::The sandbox refused connections to {', '.join(hosts[:BLOCKED_SHOWN])}{more}. "
            "If the run needs them, add them to allow_domains.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="gh-auto-awf")
    parser.add_argument("--model", required=True, action="append", help="provider/model; repeated for several models of one provider")
    parser.add_argument("--workspace", required=True, help="the only directory the sandbox may write to")
    parser.add_argument("--state-dir", required=True, help="inside the workspace; holds plan.json")
    parser.add_argument("--root", required=True, help="a root-owned copy of this repository, read-only in the sandbox")
    parser.add_argument("--awf-bin", required=True)
    parser.add_argument("--image-tag", required=True)
    parser.add_argument("--diag-dir", required=True)
    parser.add_argument("--allow-domain", action="append", default=[])
    parser.add_argument("--max-turns", type=int, default=80)
    parser.add_argument("--timeout-minutes", type=int, default=30)
    parser.add_argument("--providers", default=str(PROVIDERS_FILE), help="tests only: another provider table")
    parser.add_argument("--host-access", action="store_true", help="tests only: lets AWF's proxy reach a mock on the runner")
    args = parser.parse_args(argv)

    key = os.environ.get(KEY_ENV, "")
    if not key:
        print(f"::error::{KEY_ENV} is not set", flush=True)
        return 2
    workspace, state_dir = Path(args.workspace).resolve(), Path(args.state_dir).resolve()
    if workspace not in state_dir.parents:
        print("::error::the state directory must be inside the workspace", flush=True)
        return 2
    try:
        providers = json.loads(Path(args.providers).read_text(encoding="utf-8"))
        base_url, model_ids = resolve_models(args.model, providers)
        config = awf_config(
            workspace=str(workspace),
            models=model_ids,
            allow_domains=args.allow_domain,
            max_turns=args.max_turns,
            timeout_minutes=args.timeout_minutes,
        )
    except (OSError, ValueError) as error:
        print(f"::error::{' '.join(str(error).split())}", flush=True)
        return 2

    diag = Path(args.diag_dir)
    diag.mkdir(parents=True, exist_ok=True)
    config_file = diag / "awf.json"
    config_file.write_text(json.dumps(config, indent=2), encoding="utf-8")
    for directory in MOUNT_POINTS:
        os.makedirs(directory, exist_ok=True)
    # Built from nothing: no variable of this step reaches awf, so no GitHub token can.
    env = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "HOME": os.environ.get("HOME", "/"), "OPENAI_API_KEY": key, BASE_URL_ENV: base_url}
    process = subprocess.Popen(  # noqa: S603
        awf_command(args, str(config_file)), env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
    )
    assert process.stdout is not None  # noqa: S101
    hard_link = False
    for raw in process.stdout:
        line = safe_line(raw)
        hard_link = hard_link or HARD_LINK_FAILURE in line
        print(line, flush=True)
    code = process.wait()
    if code and hard_link:
        print(HARD_LINK_ERROR, flush=True)
    try:
        hosts = blocked_hosts(_audit_log(diag / "logs" / "audit.jsonl"))
    except (OSError, subprocess.SubprocessError):
        hosts = []
    if hosts:
        print(blocked_warning(hosts), flush=True)
    return code


if __name__ == "__main__":
    sys.exit(main())
