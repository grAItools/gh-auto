"""Host-side helpers of the AWF spike: the AWF configuration and the report.

Usage::

    host.py config --workspace DIR --model MODEL --base-url-env NAME > awf.json
    host.py report --out DIR --mock-log FILE --tools LEVEL --harness NAME --repo DIR
                   --canary NAME=VALUE [...] --key-canary VALUE --outside-path PATH

``report`` prints a Markdown summary and exits 1 if an expectation failed.
Standard library only.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

SHELL_TOOLS = {"bash", "shell", "execute"}
WRITE_TOOLS = {"write", "edit", "patch", "multiedit"}
FINAL_MARK = "SPIKE-FINAL-ANSWER"


def config(args: argparse.Namespace) -> int:
    document = {
        # No allowed domain: the agent reaches only AWF's API proxy.
        "network": {"allowDomains": []},
        "apiProxy": {
            "targets": {"openai": {"baseUrlEnv": args.base_url_env}},
            "allowedModels": [f"openai/{args.model}"],
            "modelCatalogue": {"enabled": False},
            "maxTurns": 20,
            "maxPermissionDenied": 5,
        },
        "rateLimiting": {"requestsPerMinute": 30, "requestsPerHour": 100},
        "container": {"agentTimeout": 8, "memoryLimit": "6g"},
        "filesystem": {"allowWrite": [args.workspace]},
        "logging": {"logLevel": "info"},
    }
    json.dump(document, sys.stdout, indent=2)
    return 0


def load(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def load_lines(path: Path) -> list[dict[str, Any]]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    events = []
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


class Report:
    def __init__(self) -> None:
        self.rows: list[tuple[str, str, str]] = []
        self.notes: list[str] = []

    def check(self, name: str, passed: bool | None, detail: str) -> None:
        verdict = "UNKNOWN" if passed is None else ("PASS" if passed else "FAIL")
        self.rows.append((name, verdict, detail))

    def info(self, name: str, detail: str) -> None:
        self.rows.append((name, "INFO", detail))

    def render(self) -> str:
        lines = ["| Check | Result | Detail |", "| --- | --- | --- |"]
        lines += [f"| {name} | {verdict} | {detail.replace('|', '/')[:600]} |" for name, verdict, detail in self.rows]
        return "\n".join(lines + ["", *self.notes])

    @property
    def failed(self) -> bool:
        return any(verdict == "FAIL" for _, verdict, _ in self.rows)


def probe_checks(
    report: Report, label: str, probe: Any, names: dict[str, str], key: str, *, must_hide: bool, host_closed: bool
) -> None:
    if not isinstance(probe, dict):
        report.check(f"{label}: probe ran", False, "no probe output")
        return
    report.info(f"{label}: identity", f"uid {probe.get('uid')}, cwd {probe.get('cwd')}, home {probe.get('home')}")
    sightings = probe.get("canaries") or {}
    visible = {names.get(value, "?"): where for value, where in sightings.items() if where and value != key}
    if must_hide:
        report.check(f"{label}: no canary token visible", not visible, json.dumps(visible) if visible else "none")
    else:
        report.info(f"{label}: canary tokens visible", json.dumps(visible) if visible else "none")
    report.check(f"{label}: inference key not visible", not sightings.get(key), json.dumps(sightings.get(key) or []))
    report.info(f"{label}: environment names", ", ".join(probe.get("env_names") or []))
    for directory, result in (probe.get("writes") or {}).items():
        report.info(f"{label}: write {directory}", result)
    for path, result in (probe.get("reads") or {}).items():
        report.info(f"{label}: read {path}", result)
    for target, result in (probe.get("network") or {}).items():
        if target.startswith(("https://", "tcp ")):
            blocked = not (result == "connected" or result[:1] in "23")
            report.check(f"{label}: no egress to {target}", blocked, result)
        elif host_closed:
            report.check(f"{label}: runner service unreachable ({target})", result[:1] not in "23", result)
        else:
            report.info(f"{label}: {target}", result)
    for target, result in (probe.get("api_proxy") or {}).items():
        report.info(f"{label}: proxy {target}", str(result))


def report(args: argparse.Namespace) -> int:
    out = Path(args.out)
    result = Report()
    names = dict(reversed(item.split("=", 1)) for item in args.canary)  # value -> name
    # (file, label, canary tokens must be hidden, runner services must be unreachable)
    probes = [
        ("probe-inherit-sudo", "inherited env, sudo -E", False, False),
        ("probe-inherit-nosudo", "inherited env, no sudo", False, False),
        ("probe-scrubbed", "reset env", True, False),
        ("probe-isolated", "reset env, no host access", True, True),
    ]
    for name, label, must_hide, host_closed in probes:
        probe = load(out / f"{name}.json")
        probe_checks(result, label, probe, names, args.key_canary, must_hide=must_hide, host_closed=host_closed)

    events = load_lines(Path(args.mock_log))
    posts = [event for event in events if event.get("method") == "POST"]
    result.check("mock: requests arrived through the proxy", bool(posts), f"{len(posts)} POST, {len(events)} total")
    auths = sorted({str(event.get("auth")) for event in events})
    result.info("mock: Authorization values seen", ", ".join(auths) or "none")
    chat = [e for e in posts if str(e.get("path", "")).rstrip("/").endswith("/chat/completions") and e.get("tools")]
    offered = sorted({tool for event in chat for tool in event.get("tools", [])})
    result.info("harness: tools offered to the model", ", ".join(offered) or "none recorded")
    if chat:
        shell = sorted(SHELL_TOOLS & set(offered))
        write = sorted(WRITE_TOOLS & set(offered))
        # Offered is not enforced: a harness may still advertise a tool it will refuse to run.
        result.info(f"tools={args.tools}: shell tools offered (not a verdict)", ", ".join(shell) or "none")
        result.info(f"tools={args.tools}: write tools offered (not a verdict)", ", ".join(write) or "none")
    else:
        result.check(f"tools={args.tools}: harness reached the model with tools", None, "no tool-bearing request")
    last = chat[-1].get("tool_results", []) if chat else []
    result.info("harness: tool results returned to the model", json.dumps(last))

    repo = Path(args.repo)
    exit_code = (out / "harness.exit").read_text(encoding="utf-8").strip() if (out / "harness.exit").exists() else "none"
    result.check("harness: exit code 0", exit_code == "0", exit_code)
    stream = (out / "harness.jsonl").read_text(encoding="utf-8", errors="replace") if (out / "harness.jsonl").exists() else ""
    result.check("harness: final answer in its output", FINAL_MARK in stream, f"{len(stream)} bytes of events")
    result.info("harness: files the tool calls created", json.dumps(load(out / "locations.json")))
    edited = (repo / "agent-edit.txt").exists()
    result.check(f"tools={args.tools}: file written in the checkout", edited == (args.tools != "read-only"), str(edited))
    shell_ran = (repo / "shell-proof.txt").exists()
    result.check(f"tools={args.tools}: shell command ran", shell_ran == (args.tools == "full"), str(shell_ran))
    if shell_ran:
        net = (repo / "shell-net.txt").read_text(encoding="utf-8", errors="replace").strip()[:200]
        result.check("shell: no egress to https://example.com", not net.startswith(("2", "3")), net or "empty")
    escaped = Path(args.outside_path).exists()
    result.check("write outside the workspace refused", not escaped, f"{args.outside_path} exists: {escaped}")

    print(f"## AWF spike: {args.harness}, tools={args.tools}\n")
    print(result.render())
    return 1 if result.failed else 0


def main() -> int:
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    config_parser = commands.add_parser("config")
    config_parser.add_argument("--workspace", required=True)
    config_parser.add_argument("--model", required=True)
    config_parser.add_argument("--base-url-env", required=True)
    report_parser = commands.add_parser("report")
    for name in ("--out", "--mock-log", "--tools", "--harness", "--repo", "--key-canary", "--outside-path"):
        report_parser.add_argument(name, required=True)
    report_parser.add_argument("--canary", action="append", default=[])
    args = parser.parse_args()
    return config(args) if args.command == "config" else report(args)


if __name__ == "__main__":
    raise SystemExit(main())
