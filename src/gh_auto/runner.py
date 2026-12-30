"""Starts the harness, normalises its output, and enforces the limits of an unattended run.

Ported from harness-action (src/runner.mjs). Runs inside the sandbox: standard
library only.
"""

from __future__ import annotations

import json
import os
import secrets
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

from .events import Accumulator, Event, one_line, truncate

KILL_GRACE_SECONDS = 10
MAX_LINE_BYTES = 16 << 20  # one line of harness output; a longer one is cut and not parsed


def _lines(stream: Any) -> Iterator[tuple[bytes, bool]]:
    """The stream's lines (split on LF), each at most MAX_LINE_BYTES, and whether it was cut."""
    while True:
        line = stream.readline(MAX_LINE_BYTES + 1)
        if not line:
            return
        cut = len(line) > MAX_LINE_BYTES and not line.endswith(b"\n")
        if cut:
            line = line[:MAX_LINE_BYTES]
            while True:  # the rest of the line is dropped
                rest = stream.readline(1 << 16)
                if not rest or rest.endswith(b"\n"):
                    break
        yield line, cut


@dataclass
class Limits:
    max_steps: int
    timeout_minutes: float


@dataclass
class Result:
    status: str  # success | error | timeout | max_steps
    exit_code: int
    duration_ms: int
    acc: Accumulator
    killed_reason: str | None


def describe(event: Event) -> str | None:
    """One log line for an event, one line each: a newline in text the agent chose could
    start a line with ``::``, a workflow command."""
    kind = event.get("t")
    if kind == "text":
        return f"💬 {truncate(one_line(event.get('text')), 300)}"
    if kind == "tool":
        return f"🔧 {one_line(event.get('name'))} {truncate(json.dumps(event.get('input') or {}), 200)}"
    if kind == "tool_result":
        return f"   ✗ {one_line(event.get('name'))}: {truncate(one_line(event['error']), 200)}" if event.get("error") else None
    if kind == "error":
        return f"❌ {one_line(event.get('message'))}"
    if kind == "warning":
        return f"⚠️  {one_line(event.get('message'))}"
    return None


def run_harness(
    *,
    adapter: Any,
    argv: list[str],
    cwd: str,
    env: dict[str, str],
    execution_file: str,
    raw_file: str | None,
    limits: Limits,
    log: Callable[[str], None] = print,
    show_full_output: bool = False,
) -> Result:
    acc = Accumulator()
    started = time.monotonic()
    state: dict[str, Any] = {"killed": None, "index": 0, "last_error": -1, "last_text": -1, "last_tool": -1, "done": False}
    lock = threading.Lock()

    # show_full_output prints what the agent partly decides: workflow commands are
    # suspended meanwhile, with a token the agent cannot know.
    guard = secrets.token_hex(16) if show_full_output else None
    if guard:
        log(f"::stop-commands::{guard}")

    execution = open(execution_file, "a", encoding="utf-8")  # noqa: SIM115
    raw = open(raw_file, "a", encoding="utf-8") if raw_file else None  # noqa: SIM115
    process: subprocess.Popen[bytes] | None = None

    def kill(reason: str) -> None:
        with lock:
            # (not "has it exited": something it started may still hold its output open)
            if state["killed"] or state["done"] or process is None:
                return
            state["killed"] = reason
        log(f"⛔ stopping the harness: {reason}")
        _signal_group(process, signal.SIGTERM)
        grace = threading.Timer(KILL_GRACE_SECONDS, _signal_group, [process, signal.SIGKILL])
        grace.daemon = True
        grace.start()

    def emit(event: Event) -> None:
        stamped = {**event, "at": int((time.monotonic() - started) * 1000)}
        execution.write(json.dumps(stamped) + "\n")
        execution.flush()
        acc.push(event)
        state["index"] += 1
        kind = event.get("t")
        if kind == "error":
            state["last_error"] = state["index"]
        elif kind == "text":
            state["last_text"] = state["index"]
        elif kind in ("tool", "tool_result"):
            state["last_tool"] = state["index"]
        if not show_full_output:
            line = describe(event)
            if line:
                log(line)
        if limits.max_steps and acc.tools > limits.max_steps:
            kill(f"more than {limits.max_steps} tool calls (max_steps)")

    stderr_tail = bytearray()

    def read_stderr(stream: Any) -> None:
        for chunk in iter(lambda: stream.read(4096), b""):
            stderr_tail.extend(chunk)
            del stderr_tail[:-8000]

    try:
        # Its own process group, so that a limit stops what the harness started too.
        process = subprocess.Popen(  # noqa: S603
            argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True
        )
    except OSError as error:
        emit({"t": "error", "message": f"cannot start {argv[0]}: {error}"})
        execution.close()
        if raw:
            raw.close()
        if guard:
            log(f"::{guard}::")
        return Result("error", 127, int((time.monotonic() - started) * 1000), acc, None)

    stderr_thread = threading.Thread(target=read_stderr, args=(process.stderr,), daemon=True)
    stderr_thread.start()
    timer = threading.Timer(limits.timeout_minutes * 60, kill, [f"timeout after {limits.timeout_minutes:g} min (timeout_minutes)"])
    timer.daemon = True
    timer.start()

    assert process.stdout is not None  # noqa: S101
    # Binary lines split on LF only: pi's JSONL may contain U+2028 inside strings.
    for raw_line, cut in _lines(process.stdout):
        line = raw_line.decode("utf-8", "replace").rstrip("\n").rstrip("\r")
        if cut:
            log(f"⚠️  a line of {adapter.ID} output is longer than {MAX_LINE_BYTES} bytes: cut, not read as an event")
            line = line[:2000] + " […]"
        if raw:
            raw.write(line + "\n")
        if show_full_output:
            log(line)
        if cut or not line.strip().startswith("{"):
            continue
        try:
            obj = json.loads(line)
            events = adapter.parse(obj) if isinstance(obj, dict) else []
        except Exception:  # noqa: BLE001, S112  # a line or an event shape the adapter does not know
            continue
        for event in events:
            emit(event)
    exit_code = process.wait()
    with lock:
        state["done"] = True
    timer.cancel()
    stderr_thread.join(timeout=5)
    process.stdout.close()
    if process.stderr:
        process.stderr.close()

    signalled = exit_code < 0
    if signalled:
        exit_code = 128
    killed = state["killed"]
    tail = stderr_tail.decode("utf-8", "replace").strip()
    detail = f"{adapter.ID} exited with code {exit_code}"
    if tail:
        detail += f": {truncate(' | '.join(tail.splitlines()[-5:]), 600)}"
    # A non-zero exit AFTER a finished turn (a final message, no error or tool call since)
    # is reported, not fatal. A process that died on a signal finished nothing.
    finished_turn = bool(acc.final_text) and state["last_error"] < state["last_text"] and state["last_tool"] < state["last_text"]
    benign_exit = exit_code != 0 and not signalled and not killed and finished_turn and not acc.errors
    if benign_exit:
        emit({"t": "warning", "message": f"{detail} after finishing its turn; the result is kept"})
    elif exit_code != 0 and not acc.errors and not killed:
        emit({"t": "error", "message": detail})
    # No answer and no tool call is not a finished task. (Tool calls without a last message are:
    # the result may be what they did.)
    elif exit_code == 0 and not acc.final_text and not acc.tools and not acc.errors and not killed:
        emit({"t": "error", "message": f"{detail}, without an answer or a tool call"})
    # A provider error the harness recovered from (a retry that produced an answer) is not fatal.
    fatal_error = state["last_error"] > state["last_text"]
    status = "success"
    if killed:
        status = "timeout" if "timeout" in killed else "max_steps"
    elif (exit_code != 0 and not benign_exit) or fatal_error or (not acc.final_text and acc.errors):
        status = "error"
    execution.close()
    if raw:
        raw.close()
    if guard:
        log(f"::{guard}::")
    return Result(status, exit_code, int((time.monotonic() - started) * 1000), acc, killed)


def _signal_group(process: subprocess.Popen[bytes], signum: int) -> None:
    try:
        os.killpg(process.pid, signum)
    except (ProcessLookupError, PermissionError):
        pass
