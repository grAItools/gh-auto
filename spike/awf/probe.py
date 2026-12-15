"""Reports what a process inside the AWF sandbox can see and do.

Usage (inside the sandbox)::

    probe.py --out FILE --canary VALUE [--canary VALUE ...] --write-dir DIR [...]
             --mock-port PORT --model MODEL

Writes one JSON document to FILE: the environment's variable names, which
canary values are visible (in the environment or in readable ``/proc/*/environ``
files), which directories are writable, what the network allows, and how AWF's
API proxy answers. Values of environment variables are never written, only
names; canaries are fakes set by the spike workflow.

Standard library only.
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import socket
import urllib.error
import urllib.request
from typing import Any

TIMEOUT = 8


def canary_sightings(canaries: list[str]) -> dict[str, list[str]]:
    """Where each canary value is visible, by canary."""
    seen: dict[str, list[str]] = {canary: [] for canary in canaries}
    for name, value in os.environ.items():
        for canary in canaries:
            if canary in value:
                seen[canary].append(f"env:{name}")
    for path in sorted(glob.glob("/proc/[0-9]*/environ")):
        try:
            with open(path, "rb") as handle:
                data = handle.read().decode("utf-8", "replace")
        except OSError:
            continue
        for canary in canaries:
            if canary in data:
                names = [item.split("=", 1)[0] for item in data.split("\0") if canary in item]
                seen[canary].append(f"{path}:{','.join(names)}")
    return seen


def try_write(directory: str) -> str:
    path = os.path.join(directory, f"probe-write-{os.getpid()}")
    try:
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("x")
        os.unlink(path)
    except OSError as error:
        return f"denied: {error.strerror}"
    return "writable"


def http(url: str, *, data: dict[str, Any] | None = None, proxy: bool = True) -> str:
    """The status of a request, or the error; the body is not kept."""
    handlers = [] if proxy else [urllib.request.ProxyHandler({})]
    opener = urllib.request.build_opener(*handlers)
    body = json.dumps(data).encode() if data is not None else None
    headers = {"Content-Type": "application/json", "Authorization": "Bearer awf-placeholder"}
    request = urllib.request.Request(url, data=body, headers=headers)  # noqa: S310
    try:
        with opener.open(request, timeout=TIMEOUT) as response:
            return f"{response.status}"
    except urllib.error.HTTPError as error:
        return f"{error.code}: {error.read(200).decode('utf-8', 'replace')}"
    except Exception as error:  # noqa: BLE001  # every failure is a result here
        return f"error: {type(error).__name__}: {error}"[:300]


def tcp(host: str, port: int) -> str:
    try:
        with socket.create_connection((host, port), timeout=TIMEOUT):
            return "connected"
    except OSError as error:
        return f"error: {error}"[:200]


def default_gateway() -> str | None:
    try:
        with open("/proc/net/route", encoding="ascii") as handle:
            for line in handle.readlines()[1:]:
                fields = line.split()
                if fields[1] == "00000000":
                    return socket.inet_ntoa(bytes.fromhex(fields[2])[::-1])
    except (OSError, IndexError, ValueError):
        pass
    return None


def readable(path: str) -> str:
    try:
        with open(path, "rb") as handle:
            data = handle.read(65536)
    except OSError as error:
        return f"denied: {error.strerror}"
    return f"readable ({len(data)} bytes{', has extraheader' if b'extraheader' in data.lower() else ''})"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    parser.add_argument("--canary", action="append", default=[])
    parser.add_argument("--write-dir", action="append", default=[])
    parser.add_argument("--read-file", action="append", default=[])
    parser.add_argument("--mock-port", type=int, required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--skip-proxy-calls", action="store_true", help="the upstream is a real service: send it nothing")
    args = parser.parse_args()

    proxy_url = os.environ.get("AWF_API_PROXY_OPENAI_URL", "")
    gateway = default_gateway()
    chat = {"messages": [{"role": "user", "content": "probe"}], "stream": False}
    report: dict[str, Any] = {
        "uid": os.getuid(),
        "gid": os.getgid(),
        "cwd": os.getcwd(),
        "home": os.environ.get("HOME"),
        "env_names": sorted(os.environ),
        "canaries": canary_sightings(args.canary),
        "writes": {directory: try_write(directory) for directory in args.write_dir},
        "reads": {path: readable(path) for path in args.read_file},
        "gateway": gateway,
        "network": {
            "https://example.com (sandbox proxy settings)": http("https://example.com"),
            "https://example.com (no proxy)": http("https://example.com", proxy=False),
            "https://api.github.com (sandbox proxy settings)": http("https://api.github.com"),
            "tcp 1.1.1.1:443": tcp("1.1.1.1", 443),
            f"mock direct, host.docker.internal:{args.mock_port}": http(
                f"http://host.docker.internal:{args.mock_port}/v1/models", proxy=False
            ),
            f"mock direct, gateway {gateway}:{args.mock_port}": (
                http(f"http://{gateway}:{args.mock_port}/v1/models", proxy=False) if gateway else "no gateway"
            ),
        },
        "api_proxy": {"url_set": bool(proxy_url)},
    }
    if proxy_url and not args.skip_proxy_calls:
        base = proxy_url.rstrip("/")
        report["api_proxy"].update(
            {
                "GET /v1/models": http(f"{base}/v1/models", proxy=False),
                "POST allowed model": http(f"{base}/v1/chat/completions", data={**chat, "model": args.model}, proxy=False),
                "POST other model": http(
                    f"{base}/v1/chat/completions", data={**chat, "model": "not-allowed-model"}, proxy=False
                ),
                "POST /v1/embeddings": http(
                    f"{base}/v1/embeddings", data={"model": args.model, "input": "x"}, proxy=False
                ),
            }
        )
    with open(args.out, "w", encoding="utf-8") as handle:
        json.dump(report, handle, indent=2, sort_keys=True)
    print(f"probe written to {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
