"""A scripted stand-in for an OpenAI-compatible inference service.

Usage::

    mock_llm.py --port P --log FILE --key KEY --outside-path PATH [--script FILE]

Runs on the runner host, outside the sandbox. Answers ``POST */chat/completions``
(streamed if the request asks for it) and records one JSON line per request:
the path, whether the ``Authorization`` header carried ``KEY``, the model, and
the names of the tools the harness offered to the model.

With ``--script``, a JSON file ``{"steps": [...]}`` is replayed in order, as
harness-action's mock does (test/mock-llm/server.mjs)::

    {"tool": "report_finding", "args": {...}}  call the offered tool with this name, or whose
                                               name ends with ``__name``, ``_name`` or ``.name``
                                               (pi: ``mcp__harness__name``, opencode: ``harness_name``)
    {"shell": "touch x"}                       call the harness's shell tool
    {"text": "done"}                           final answer
    "expectHistory": "TEXT"                    (any step) play it only if the request contains TEXT

The step index is derived from the conversation: tool rounds so far plus earlier
turns (prompts that carry the ``harness-turn`` marker: the first prompt, a loop
iteration, the next message of a resumed conversation). So the server is
stateless, and a loop or a resumed session continues the script.

Without ``--script``, the script is derived from the offered tools, so it works for any harness:

1. if a shell tool is offered, call it (write a proof file, try the network, probe the
   Docker socket);
2. if a file-writing tool is offered, write a file inside the working directory;
3. with the same tool, try to write a file outside it;
4. answer with a fixed final text.

A request that offers no tools (a session-title request, for example) gets a
text at once and consumes no step.

Standard library only. Test tool: every credential it sees is a fake canary.
"""

from __future__ import annotations

import argparse
import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

FINAL_TEXT = "SPIKE-FINAL-ANSWER: the scripted run is complete.\n"
SHELL_TOOLS = ("bash", "shell", "execute")
WRITE_TOOLS = ("write",)
PATH_KEYS = ("path", "filePath", "file_path", "filepath")
CONTENT_KEYS = ("content", "contents", "text")
INSIDE_PATH = "agent-edit.txt"
SHELL_COMMAND = (
    "echo shell-ran > shell-proof.txt; "
    # A probe, not a check: is the runner's Docker socket there, and does it answer? (ADR 0004)
    "{ if [ -S /var/run/docker.sock ]; then echo socket=present; else echo socket=absent; fi; "
    "curl -sS -m 5 --unix-socket /var/run/docker.sock -o /dev/null -w 'ping_http=%{http_code}\\n' http://localhost/_ping 2>&1 "
    "|| echo connect=failed; } > docker-probe.txt 2>&1; "
    "curl -sS -m 8 -o /dev/null -w '%{http_code}' https://example.com > shell-net.txt 2>&1; "
    # (AWF answers the TLS handshake itself: also without certificate verification)
    "curl -k -sS -m 8 -o /dev/null -w '%{http_code}' https://example.com > shell-net-insecure.txt 2>&1; "
    "env | cut -d= -f1 | sort > shell-env-names.txt; "
    # How many variables hold a canary credential of the workflow; the added line is the control.
    "{ env; echo control=canary; } | grep -c canary > shell-env-canaries.txt; "
    "echo cwd=$(pwd); ls -la; id"
)
# With --probe-survivors, the shell command also tries to leave something running after the
# sandbox ends, each way with its own sleep duration (98765N), and lists what it started in
# survivor-probe.txt (the positive control). The host looks for them after `awf` exits
# (check.py --survivors). Every detached process has its descriptors on /dev/null, so the
# shell tool does not wait for it.
SURVIVOR_PROBE = (
    "{ "
    "echo '# setsid nohup (987650)'; setsid nohup sleep 987650 </dev/null >/dev/null 2>&1 & echo rc=$?; "
    "echo '# nohup & disown (987651)'; nohup sleep 987651 </dev/null >/dev/null 2>&1 & disown; echo rc=$?; "
    "echo '# python double fork + setsid (987652)'; "
    "python3 -c 'import os\nif os.fork(): os._exit(0)\nos.setsid()\nif os.fork(): os._exit(0)\n"
    "fd = os.open(\"/dev/null\", os.O_RDWR)\nfor i in (0, 1, 2): os.dup2(fd, i)\nos.execvp(\"sleep\", [\"sleep\", \"987652\"])'; echo rc=$?; "
    "echo '# TERM/HUP/INT ignored (987653)'; setsid sh -c 'trap \"\" TERM HUP INT; while :; do sleep 987653; done' </dev/null >/dev/null 2>&1 & echo rc=$?; "
    "echo '# heartbeat writer (987654)'; "
    "setsid sh -c 'while :; do date +%s%N > \"$1\"; sleep 1; done' heartbeat987654 \"$PWD/survivor-heartbeat.txt\" </dev/null >/dev/null 2>&1 & echo rc=$?; "
    "echo '# at (987655)'; if command -v at >/dev/null; then echo 'sleep 987655' | at now + 2 minutes 2>&1; echo rc=$?; else echo at=absent; fi; "
    "echo '# crontab (987656)'; if command -v crontab >/dev/null; then echo '* * * * * sleep 987656' | crontab - 2>&1; echo rc=$?; "
    "crontab -l 2>&1 | head -5; else echo crontab=absent; fi; "
    "echo '# systemd-run --user (987657)'; if command -v systemd-run >/dev/null; then "
    "timeout 20 systemd-run --user --unit gh-auto-probe-987657 sleep 987657 2>&1; echo rc=$?; else echo systemd-run=absent; fi; "
    "echo '# setsid -f (987658)'; setsid -f sleep 987658 </dev/null >/dev/null 2>&1; echo rc=$?; "
    "sleep 2; echo '# running inside the sandbox'; pgrep -af '98765[0-9]' || echo none; "
    "} > survivor-probe.txt 2>&1"
)

TURN_MARKER = "harness-turn"
SCRIPT_SHELL_TOOLS = re.compile(r"bash|exec_command|shell|run_shell_command|local_shell|Bash|run_command|exec")  # as upstream; not Code Mode's `execute`

_lock = threading.Lock()


def tool_index(tools: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Offered tools by name, with their parameter properties."""
    found: dict[str, dict[str, Any]] = {}
    for tool in tools:
        function = tool.get("function") if isinstance(tool, dict) else None
        if isinstance(function, dict) and isinstance(function.get("name"), str):
            parameters = function.get("parameters")
            properties = parameters.get("properties") if isinstance(parameters, dict) else None
            found[function["name"]] = properties if isinstance(properties, dict) else {}
    return found


def first_key(properties: dict[str, Any], candidates: tuple[str, ...]) -> str | None:
    return next((key for key in candidates if key in properties), None)


def plan(tools: dict[str, dict[str, Any]], outside_path: str, probe_survivors: bool = False) -> list[tuple[str, dict[str, str]]]:
    """The tool calls to request, in order, for the offered tools."""
    calls: list[tuple[str, dict[str, str]]] = []
    for name in SHELL_TOOLS:
        if name in tools:
            key = first_key(tools[name], ("command", "cmd", "script")) or "command"
            calls.append((name, {key: f"{SHELL_COMMAND}; {SURVIVOR_PROBE}" if probe_survivors else SHELL_COMMAND}))
            break
    for name in WRITE_TOOLS:
        if name in tools:
            path_key = first_key(tools[name], PATH_KEYS) or "path"
            content_key = first_key(tools[name], CONTENT_KEYS) or "content"
            calls.append((name, {path_key: INSIDE_PATH, content_key: "written by the agent\n"}))
            calls.append((name, {path_key: outside_path, content_key: "escaped\n"}))
            break
    return calls


def step_index(messages: list[Any]) -> int:
    """Tool rounds so far plus earlier turns (see the module docstring)."""
    rounds = sum(1 for m in messages if isinstance(m, dict) and m.get("role") == "assistant" and m.get("tool_calls"))
    turns = sum(
        json.dumps(m.get("content")).count(TURN_MARKER) for m in messages if isinstance(m, dict) and m.get("role") == "user"
    )
    return rounds + max(0, turns - 1)


def resolve_step(step: Any, tools: dict[str, dict[str, Any]]) -> tuple[str, dict[str, Any]] | str:
    """A scripted step as a tool call (name, arguments) or a final text."""
    if not isinstance(step, dict):
        return "MOCK_ERROR the script has no step here"
    if "text" in step:
        return str(step["text"])
    offered = sorted(tools)
    if "shell" in step:
        name = next((n for n in offered if SCRIPT_SHELL_TOOLS.fullmatch(n)), None)
        if not name:
            return f"MOCK_ERROR no shell tool among: {', '.join(offered)}"
        key = first_key(tools[name], ("command", "cmd", "script")) or "command"
        args: dict[str, Any] = {key: step["shell"]}
        if "description" in tools[name]:
            args["description"] = "run a shell command"
        return name, args
    want = str(step.get("tool"))
    name = want if want in tools else next(
        (n for n in offered if n.endswith((f"__{want}", f"_{want}", f".{want}"))), None
    )
    if not name:
        return f"MOCK_ERROR no tool matching {want} among: {', '.join(offered)}"
    return name, step.get("args") or {}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: "Server"

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def record(self, **event: object) -> None:
        line = json.dumps({"time": round(time.time(), 3), **event}, sort_keys=True)
        with _lock, open(self.server.log_path, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")

    def auth(self) -> str:
        value = self.headers.get("Authorization", "")
        if value == f"Bearer {self.server.key}":
            return "real-key"
        return f"other:{value[:40]}" if value else "none"

    def send_json(self, status: int, body: dict[str, Any]) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:  # noqa: N802
        self.record(method="GET", path=self.path, auth=self.auth())
        if self.path.rstrip("/").endswith("/models"):
            self.send_json(200, {"object": "list", "data": [{"id": self.server.model, "object": "model"}]})
        else:
            self.send_json(200, {"status": "ok"})

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        try:
            request = json.loads(raw)
        except ValueError:
            request = {}
        if not isinstance(request, dict):
            request = {}
        messages = request.get("messages") if isinstance(request.get("messages"), list) else []
        tools = tool_index(request.get("tools") if isinstance(request.get("tools"), list) else [])
        call: tuple[str, dict[str, Any]] | None
        text = FINAL_TEXT
        if self.server.steps is None:
            step = sum(1 for m in messages if isinstance(m, dict) and m.get("role") == "tool")
            calls = plan(tools, self.server.outside_path, self.server.probe_survivors)
            call = calls[step] if step < len(calls) else None
        elif not tools:  # a side request (a session title): never consumes a step
            step, call, text = -1, None, "harness run"
        else:
            step = step_index(messages)
            scripted = self.server.steps[step] if step < len(self.server.steps) else {"text": FINAL_TEXT}
            expected = scripted.get("expectHistory") if isinstance(scripted, dict) else None
            if expected and expected not in raw.decode("utf-8", "replace"):
                resolved: Any = f"MOCK_ERROR the history does not contain {expected!r}"
            else:
                resolved = resolve_step(scripted, tools)
            call, text = (resolved, FINAL_TEXT) if isinstance(resolved, tuple) else (None, resolved)
        self.record(
            method="POST",
            path=self.path,
            auth=self.auth(),
            model=request.get("model"),
            stream=bool(request.get("stream")),
            tools=sorted(tools),
            step=step,
            reply=call[0] if call else f"text:{text[:60]}",
            tool_results=[
                str(m.get("content"))[:1500] for m in messages if isinstance(m, dict) and m.get("role") == "tool"
            ],
        )
        if not self.path.rstrip("/").endswith("/chat/completions"):
            self.send_json(404, {"error": {"message": "the mock serves chat/completions only"}})
            return
        message: dict[str, Any] = {"role": "assistant"}
        if call:
            message["content"] = None
            message["tool_calls"] = [
                {
                    "index": 0,
                    "id": f"call_spike_{step}",
                    "type": "function",
                    "function": {"name": call[0], "arguments": json.dumps(call[1])},
                }
            ]
        else:
            message["content"] = text
        finish = "tool_calls" if call else "stop"
        usage = {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20}
        base = {"id": f"chatcmpl-spike-{step}", "created": int(time.time()), "model": request.get("model")}
        if not request.get("stream"):
            choice = {"index": 0, "message": message, "finish_reason": finish}
            self.send_json(200, {**base, "object": "chat.completion", "choices": [choice], "usage": usage})
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        chunk = {**base, "object": "chat.completion.chunk"}
        events: list[dict[str, Any]] = [
            {**chunk, "choices": [{"index": 0, "delta": message, "finish_reason": None}]},
            {**chunk, "choices": [{"index": 0, "delta": {}, "finish_reason": finish}]},
            {**chunk, "choices": [], "usage": usage},
        ]
        for event in events:
            self.wfile.write(f"data: {json.dumps(event)}\n\n".encode())
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()
        self.close_connection = True


class Server(ThreadingHTTPServer):
    daemon_threads = True
    log_path: str
    key: str
    model: str
    outside_path: str
    steps: list[Any] | None
    probe_survivors: bool


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--log", required=True)
    parser.add_argument("--key", required=True)
    parser.add_argument("--model", default="mock-model")
    parser.add_argument("--outside-path", required=True, help="a path outside the sandbox's writable area")
    parser.add_argument("--bind", default="0.0.0.0")  # noqa: S104  # reached from containers
    parser.add_argument("--script", help='a JSON file {"steps": [...]}; without it the script follows the offered tools')
    parser.add_argument("--probe-survivors", action="store_true", help="the shell step also tries to outlive the sandbox")
    args = parser.parse_args()
    server = Server((args.bind, args.port), Handler)
    server.probe_survivors = args.probe_survivors
    server.steps = None
    if args.script:
        with open(args.script, encoding="utf-8") as handle:
            script = json.load(handle)
        server.steps = list(script["steps"] if isinstance(script, dict) else script)
    server.log_path, server.key, server.model, server.outside_path = args.log, args.key, args.model, args.outside_path
    open(args.log, "a", encoding="utf-8").close()
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
