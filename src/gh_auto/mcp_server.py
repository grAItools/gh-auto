"""The ``harness`` MCP server (stdio, JSON-RPC 2.0).

Usage (started by the harness, inside the sandbox, through ``bin/gh-auto-mcp``)::

    HARNESS_STATE=STATE_DIR gh-auto-mcp

Spawned by the harness, so it runs with the agent's privileges: no GitHub token,
no network (ADR 0004). Write tools append intents (one JSON line
``{"kind", "at", ...}`` each) to ``STATE_DIR/outbox.jsonl``, which Publish reads
as data; read tools serve the files Prepare copied into the state directory
(``thread.md``, ``pr.diff``, ``ci.json``). ``STATE_DIR/mcp.json`` (``isPR``,
``ciStatus``, ``schema``, ``loop``) decides which tools exist.

Ported from harness-action (src/mcp/server.mjs). Standard library only.
"""

from __future__ import annotations

import datetime
import json
import os
import re
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .diffpath import header_path
# JavaScript truthiness, as upstream tests mcp.json fields: ``{}`` and ``[]`` are true.
from .jscompat import js_truthy as _truthy

STATE_ENV = "HARNESS_STATE"
# Cap on one tool result (about 50,000 tokens): a large diff does not fit a context window.
DIFF_LIMIT = 200_000


def _string(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value) if isinstance(value, (dict, list, bool)) else str(value)


class State:
    def __init__(self, directory: str) -> None:
        self.dir = Path(directory)

    def read_text(self, name: str) -> str | None:
        try:
            return (self.dir / name).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None

    def enqueue(self, kind: str, payload: dict[str, Any]) -> None:
        at = datetime.datetime.now(datetime.UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        line = json.dumps({"kind": kind, "at": at, **payload}, separators=(",", ":"))
        with open(self.dir / "outbox.jsonl", "a", encoding="utf-8") as handle:
            handle.write(line + "\n")


def diff_sections(diff: str) -> list[tuple[str, str]]:
    """A unified diff as [(file, text)], one entry per ``diff --git`` section."""
    sections = []
    for text in re.split(r"^(?=diff --git )", diff, flags=re.M):
        if not text.startswith("diff --git "):
            continue
        # (no `---` / `+++` lines for a binary file, a rename or a change of mode)
        renamed = re.search(r"^(?:rename|copy) to (.+)$", text.split("\n@@ ", 1)[0], re.M)
        if renamed and "\n+++ " not in text:
            sections.append((header_path(renamed.group(1)), text))
            continue
        match = (
            re.search(r'^\+\+\+ ("?b/.+)$', text, re.M)
            or re.search(r'^--- ("?a/.+)$', text, re.M)
            or re.match(r'diff --git ("a/(?:[^"\\]|\\.)+"|a/.+?) "?b/', text)
        )
        sections.append((header_path(match.group(1))[2:] if match else "?", text))
    return sections


def pr_diff(diff: str, *, path: Any = None, limit: int = DIFF_LIMIT) -> str:
    """The pull request diff as a tool result: whole when it fits, the diff of one file when
    ``path`` is given, and otherwise the list of changed files to choose from."""

    def clip(text: str) -> str:
        if len(text) <= limit:
            return text
        return f"{text[:limit]}\n… truncated: {len(text) - limit} more characters. Read the file itself for the rest.\n"

    sections = diff_sections(diff)

    def listing() -> str:
        return "\n".join(f"- {name} ({len(text)} characters)" for name, text in sections)

    if _truthy(path):
        wanted = re.sub(r"^\./", "", _string(path))
        hits = [text for name, text in sections if name == wanted]
        return clip("".join(hits)) if hits else f'"{wanted}" is not in the diff. Changed files:\n{listing()}'
    if len(diff) <= limit:
        return diff
    return (
        f"The diff is {len(diff)} characters, too large to return at once. It changes {len(sections)} file(s):\n"
        f"{listing()}\n\nCall get_pr_diff again with `path` set to the file you want."
    )


def _str(description: str) -> dict[str, str]:
    return {"type": "string", "description": description}


def _int(description: str) -> dict[str, str]:
    return {"type": "integer", "description": description}


Tool = dict[str, Any]  # name, description, inputSchema, run


def tool_definitions(cfg: dict[str, Any], state: State | None = None) -> list[Tool]:
    """The tools offered for this run's ``mcp.json``. ``state`` is needed only to run them."""
    st = state or State("")

    def progress(args: dict[str, Any]) -> str:
        st.enqueue("progress", {"markdown": _string(args.get("markdown", ""))})
        return "Progress recorded."

    def finding(args: dict[str, Any]) -> str:
        st.enqueue("finding", {"finding": args})
        return "Finding recorded."

    def inline(args: dict[str, Any]) -> str:
        st.enqueue("inline", {"comment": args})
        return "Inline comment queued."

    def complete(args: dict[str, Any]) -> str:
        summary = args.get("summary")
        st.enqueue("complete", {"summary": "" if summary is None else _string(summary)})
        return "Task marked as complete."

    def get_diff(args: dict[str, Any]) -> str:
        diff = st.read_text("pr.diff")
        return "The diff is not available." if diff is None else pr_diff(diff, path=args.get("path"))

    tools: list[Tool] = [
        {
            "name": "update_progress",
            "description": "Replace the progress section of the tracking comment shown to the user. Pass a short Markdown "
            "checklist (- [x] done / - [ ] todo). Call it when you start, and whenever a step completes.",
            "inputSchema": {"type": "object", "properties": {"markdown": _str("Markdown checklist / status")}, "required": ["markdown"]},
            "run": progress,
        },
        {
            "name": "report_finding",
            "description": "Report one finding (bug, violation, risk) at a file location. Findings become annotations, "
            "SARIF results and can fail the check depending on configuration.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "file": _str("Path relative to the repository root"),
                    "line": _int("1-based line"),
                    "end_line": _int("Optional last line"),
                    "severity": {"type": "string", "enum": ["error", "warning", "notice"]},
                    "title": _str("Short title"),
                    "message": _str("What is wrong and how to fix it"),
                    "rule": _str("Optional rule identifier"),
                },
                "required": ["file", "severity", "message"],
            },
            "run": finding,
        },
        {
            "name": "read_thread",
            "description": "Read the issue / pull request conversation (title, body, comments) that triggered this run.",
            "inputSchema": {"type": "object", "properties": {}},
            "run": lambda _args: _or(st.read_text("thread.md"), "No conversation is attached to this run."),
        },
    ]
    if _truthy(cfg.get("isPR")):
        tools += [
            {
                "name": "get_pr_diff",
                "description": "Return the unified diff of the pull request (base...head). A large diff comes back as the list "
                "of changed files: call again with `path` to get the diff of one file.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"path": _str("Optional: only the diff of this file (path relative to the repository root)")},
                },
                "run": get_diff,
            },
            {
                "name": "add_inline_comment",
                "description": "Queue a review comment on a line of the pull request diff (RIGHT side = new code). Comments are "
                "posted together as one review when the run ends; lines outside the diff are moved to the summary comment.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "path": _str("File path relative to the repository root"),
                        "line": _int("Line number in the new version of the file"),
                        "start_line": _int("Optional first line of a multi-line comment"),
                        "body": _str("Comment body (Markdown). Use a ```suggestion block to propose a change."),
                    },
                    "required": ["path", "line", "body"],
                },
                "run": inline,
            },
        ]
    if _truthy(cfg.get("ciStatus")):
        tools.append(
            {
                "name": "get_ci_status",
                "description": "Return the status of the CI checks/workflow runs for the head commit, as fetched when this run started.",
                "inputSchema": {"type": "object", "properties": {}},
                "run": lambda _args: _or(st.read_text("ci.json"), "CI status is not available."),
            }
        )
    if _truthy(cfg.get("loop")):
        tools.append(
            {
                "name": "task_complete",
                "description": "Declare that the task is fully done (and verified). Call it once, at the very end. Until you "
                "call it, you will be asked to continue.",
                "inputSchema": {"type": "object", "properties": {"summary": _str("What was done")}, "required": ["summary"]},
                "run": complete,
            }
        )
    schema = cfg.get("schema")
    if _truthy(schema):

        def submit(args: dict[str, Any]) -> str:
            # Checked here so the agent can still correct it: after the run, an invalid result fails it.
            from .contract import validate

            errors = validate(schema, args)
            if errors:
                raise ValueError(
                    f"the result does not follow the schema ({'; '.join(errors[:10])}). "
                    "Nothing was recorded: fix it and call this tool again."
                )
            (st.dir / "structured_output.json").write_text(json.dumps(args, indent=2), encoding="utf-8")
            return "Structured output recorded."

        tools.append(
            {
                "name": "submit_structured_output",
                "description": "Submit the final structured result of this task. The arguments must follow the required JSON "
                "schema. Call it exactly once, at the end.",
                "inputSchema": schema,
                "run": submit,
            }
        )
    return tools


def _or(value: str | None, fallback: str) -> str:
    return fallback if value is None else value


class Server:
    """One MCP session over a byte stream. Framing is auto-detected (newline-delimited JSON per
    the spec, or LSP-style ``Content-Length`` headers) and answered in kind."""

    def __init__(self, tools: list[Tool], write: Callable[[bytes], None]) -> None:
        self.tools = tools
        self.write = write
        self.framing: str | None = None
        self.buffer = b""

    def send(self, message: dict[str, Any]) -> None:
        body = json.dumps(message, separators=(",", ":")).encode("utf-8")
        if self.framing == "header":
            self.write(f"Content-Length: {len(body)}\r\n\r\n".encode() + body)
        else:
            self.write(body + b"\n")

    def reply(self, id_: Any, result: dict[str, Any]) -> None:
        self.send({"jsonrpc": "2.0", "id": id_, "result": result})

    def fail(self, id_: Any, code: int, message: str) -> None:
        self.send({"jsonrpc": "2.0", "id": id_, "error": {"code": code, "message": message}})

    def handle(self, message: Any) -> None:
        if not isinstance(message, dict) or "id" not in message:
            return  # notifications (initialized, cancelled…) need no answer
        id_, method = message.get("id"), message.get("method")
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        if method == "initialize":
            self.reply(
                id_,
                {
                    "protocolVersion": params.get("protocolVersion") or "2025-06-18",
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "harness", "version": "0.1.0"},
                },
            )
        elif method == "ping":
            self.reply(id_, {})
        elif method == "tools/list":
            self.reply(id_, {"tools": [{key: tool[key] for key in ("name", "description", "inputSchema")} for tool in self.tools]})
        elif method == "tools/call":
            tool = next((t for t in self.tools if t["name"] == params.get("name")), None)
            if tool is None:
                self.fail(id_, -32602, f"Unknown tool: {params.get('name')}")
                return
            arguments = params.get("arguments")
            try:
                text = tool["run"](arguments if isinstance(arguments, dict) else {})
                self.reply(id_, {"content": [{"type": "text", "text": _string(text)}]})
            except Exception as error:  # noqa: BLE001  # the agent sees the reason and can retry
                self.reply(id_, {"content": [{"type": "text", "text": f"Error: {error}"}], "isError": True})
        elif method == "resources/list":
            self.reply(id_, {"resources": []})
        elif method == "prompts/list":
            self.reply(id_, {"prompts": []})
        else:
            self.fail(id_, -32601, f"Method not found: {method}")

    def dispatch(self, text: str) -> None:
        if not text.strip():
            return
        try:
            message = json.loads(text)
        except ValueError:
            self.send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
            return
        for item in message if isinstance(message, list) else [message]:
            self.handle(item)

    def feed(self, chunk: bytes) -> None:
        self.buffer += chunk
        while True:
            if not self.framing:
                head = self.buffer[:32].decode("utf-8", "replace").lstrip()
                if not head:
                    return
                if re.match(r"content-length:", head, re.I):
                    self.framing = "header"
                elif len(head) >= 15 or head.startswith(("{", "[")):
                    self.framing = "line"
                else:
                    return
            if self.framing == "header":
                separator = self.buffer.find(b"\r\n\r\n")
                if separator < 0:
                    return
                match = re.search(rb"content-length:\s*(\d+)", self.buffer[:separator], re.I)
                if not match:
                    self.buffer = self.buffer[separator + 4 :]
                    continue
                length = int(match.group(1))
                if len(self.buffer) < separator + 4 + length:
                    return
                self.dispatch(self.buffer[separator + 4 : separator + 4 + length].decode("utf-8", "replace"))
                self.buffer = self.buffer[separator + 4 + length :]
            else:
                newline = self.buffer.find(b"\n")
                if newline < 0:
                    return
                self.dispatch(self.buffer[:newline].decode("utf-8", "replace").removesuffix("\r"))
                self.buffer = self.buffer[newline + 1 :]


def read_config(state: State) -> dict[str, Any]:
    try:
        config = json.loads((state.dir / "mcp.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return config if isinstance(config, dict) else {}


def main() -> int:
    directory = os.environ.get(STATE_ENV, "")
    if not directory:
        sys.stderr.write(f"gh-auto mcp: {STATE_ENV} is not set\n")
        return 2
    state = State(directory)
    out = sys.stdout.buffer

    def write(data: bytes) -> None:
        out.write(data)
        out.flush()

    server = Server(tool_definitions(read_config(state), state), write)
    while True:
        chunk = os.read(0, 65536)
        if not chunk:
            return 0
        server.feed(chunk)


if __name__ == "__main__":
    raise SystemExit(main())
