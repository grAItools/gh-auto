"""The Run stage: runs the harness from the plan, inside the sandbox.

Usage (inside AWF, through ``bin/gh-auto-run``)::

    gh-auto-run STATE_DIR

Reads ``STATE_DIR/plan.json`` and ``prompt.md``, writes ``run.json`` and
``report/``. One run is one or more iterations in the same harness session:

- loop mode (``loop.max_iterations`` > 1, or ``loop.until`` set): after each
  turn ``loop.until`` is run (or, without it, whether the agent recorded
  ``complete`` in the outbox is checked); if not done, the agent is prompted again in the same session with
  the check's output;
- conversation mode (``session``): the session is imported from, and exported
  to, a directory kept per issue or pull request.

MCP servers: the ``harness`` server (``bin/gh-auto-mcp``) is registered when
Prepare wrote ``STATE_DIR/mcp.json``, its configuration; ``plan.mcp_servers``
adds stdio servers of the caller (``command``, ``args``, ``env``). Servers with
a ``url`` need the network, which the sandbox does not have: they are refused.

No GitHub token and no provider key exist in this process: AWF holds the key.
Ported from harness-action (src/stages/run.mjs); unlike there, the harness
configuration is written here, since the endpoint is only known in the sandbox.
Standard library only.
"""

from __future__ import annotations

import datetime
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from .adapters import Endpoint, check_harness_config, get_adapter, permission_profile
from .events import truncate
from .runner import Limits, Result, run_harness

FINAL_TEXT_LIMIT = 2_000_000  # characters, as Publish keeps; run.json stays under what it reads (publish.RUN_JSON)
CHECK_MINUTES = 15  # one run of the completion check, at most
MAX_ARGV_PROMPT = 100_000  # bytes: Linux caps one argv string at 128 KiB
TURN_MARKER = "<!-- harness-turn -->"
PROVIDER = "awf-proxy"
PROXY_URL_ENV = "AWF_API_PROXY_OPENAI_URL"
SESSION_ID = re.compile(r"[A-Za-z0-9][\w.-]{0,127}", re.ASCII)
MCP_ENTRY = Path(__file__).resolve().parents[2] / "bin" / "gh-auto-mcp"
MCP_SERVER_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}", re.ASCII)
HARNESS_SERVER = "harness"
# Never passed to the agent, even if they reach this process.
SECRET_ENV = re.compile(
    r"INPUT_.*|GITHUB_TOKEN|GH_TOKEN|GITHUB_PAT|ACTIONS_RUNTIME_TOKEN|ACTIONS_ID_TOKEN_REQUEST_TOKEN"
    r"|ACTIONS_ID_TOKEN_REQUEST_URL|ACTIONS_RESULTS_URL|ACTIONS_CACHE_URL|ACTIONS_RUNTIME_URL"
    r"|GITHUB_OUTPUT|GITHUB_ENV|GITHUB_PATH|GITHUB_STATE|GITHUB_STEP_SUMMARY"
)


def info(message: str) -> None:
    print(message, flush=True)


def sanitized_env(base: dict[str, str], extra: dict[str, str]) -> dict[str, str]:
    return {**{name: value for name, value in base.items() if not SECRET_ENV.fullmatch(name)}, **extra}


def argv_prompt(file: Path) -> str:
    """The prompt of a turn as one command-line argument; too large for one, it
    becomes a pointer to the file that holds it."""
    prompt = f"{TURN_MARKER}\n{file.read_text(encoding='utf-8')}"
    if len(prompt.encode()) <= MAX_ARGV_PROMPT:
        return prompt
    return f"{TURN_MARKER}\nYour complete instructions are in the file {file}. Read the whole file first, then follow it."


def spent_limit(limits: Limits, *, elapsed_min: float, tools: int) -> tuple[str, str] | None:
    """``max_steps`` and ``timeout_minutes`` cover the whole loop. Which one is
    used up, as (status, reason), or None when another turn may start."""
    if elapsed_min >= limits.timeout_minutes:
        return "timeout", f"timeout after {limits.timeout_minutes:g} min (timeout_minutes)"
    if tools >= limits.max_steps:
        return "max_steps", f"{tools} tool calls used (max_steps {limits.max_steps})"
    return None


def is_session_id(value: object) -> bool:
    """A harness session id: an id, never something a CLI would read as an option."""
    return isinstance(value, str) and SESSION_ID.fullmatch(value) is not None


def run_check(command: str, *, cwd: str, env: dict[str, str], timeout_minutes: float = CHECK_MINUTES) -> tuple[int, str, bool]:
    """Runs the completion check: its exit code, its output, and whether it was stopped at
    ``timeout_minutes``. Never raises."""
    timed_out = False
    try:
        # Own process group: the timeout must stop what the command started, not only the shell.
        process = subprocess.Popen(  # noqa: S603
            ["/bin/bash", "-lc", command],
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    except OSError as error:
        return 127, str(error), False
    try:
        output, _ = process.communicate(timeout=timeout_minutes * 60)
        code = process.returncode if process.returncode >= 0 else 124
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        output, _ = process.communicate()
        code = 124
    return code, output.decode("utf-8", "replace")[-64_000:], timed_out


def feedback_prompt(*, check: tuple[str, int, str] | None, iteration: int, maximum: int) -> str:
    """The message of the next loop turn. The session is resumed, so it only says what is missing."""
    lines = [TURN_MARKER]
    if check:
        command, code, output = check
        lines += [
            f"The completion check `{command}` failed (exit code {code}) after your last turn. "
            "Its output (last 8000 characters):",
            "",
            "```",
            truncate(output[-8000:], 8000),
            "```",
            "",
            "Find the cause, fix it, and verify before you finish.",
        ]
    else:
        lines.append(
            "You have not called the `task_complete` tool yet. Continue the task. When it is completely "
            "done and verified, call `task_complete` with a short summary."
        )
    lines += ["", f"(iteration {iteration} of {maximum})"]
    return "\n".join(lines)


def completions(state_dir: Path) -> int:
    """How many times the agent recorded ``complete`` in the outbox."""
    file = state_dir / "outbox.jsonl"
    if file.is_symlink() or not file.is_file():
        return 0
    count = 0
    for line in file.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        count += isinstance(entry, dict) and entry.get("kind") == "complete"
    return count


def mcp_servers(plan: dict[str, Any], state_dir: Path) -> dict[str, dict[str, Any]]:
    """The MCP servers of the run: the caller's stdio servers, and the ``harness`` server when
    ``mcp.json`` exists. The ``harness`` entry replaces a caller's server of the same name."""
    configured = plan.get("mcp_servers") or {}
    if not isinstance(configured, dict):
        raise ValueError("mcp_servers must map server names to {command, args, env}")
    servers: dict[str, dict[str, Any]] = {}
    for name, server in configured.items():
        if not MCP_SERVER_NAME.fullmatch(name):
            raise ValueError(f'invalid MCP server name "{name[:64]}" (use letters, digits, "_" and "-")')
        if not isinstance(server, dict):
            raise ValueError(f'MCP server "{name}" must be an object')
        if "url" in server:
            raise ValueError(
                f'MCP server "{name}" has a url: remote MCP servers need the network, which the sandbox does not have. '
                "Only stdio servers (command, args, env) are supported."
            )
        command, args, env = server.get("command"), server.get("args", []), server.get("env", {})
        if not isinstance(command, str) or not command:
            raise ValueError(f'MCP server "{name}" needs a command')
        if not (isinstance(args, list) and all(isinstance(arg, str) for arg in args)):
            raise ValueError(f'MCP server "{name}": args must be a list of strings')
        if not (isinstance(env, dict) and all(isinstance(value, str) for value in env.values())):
            raise ValueError(f'MCP server "{name}": env must map names to strings')
        servers[name] = {"command": command, "args": list(args), "env": dict(env)}
    if (state_dir / "mcp.json").is_file():
        servers[HARNESS_SERVER] = {
            "command": sys.executable or "/usr/bin/python3",
            "args": ["-I", "-S", "-B", str(MCP_ENTRY)],
            "env": {"HARNESS_STATE": str(state_dir)},
        }
    return servers


def read_json(file: Path) -> Any:
    try:
        return json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def run(state_dir: Path, base_env: dict[str, str]) -> dict[str, Any]:
    state_dir = state_dir.absolute()
    plan = json.loads((state_dir / "plan.json").read_text(encoding="utf-8"))
    adapter = get_adapter(plan["harness"])
    proxy_url = base_env.get(PROXY_URL_ENV, "")
    if not proxy_url:
        raise RuntimeError(f"{PROXY_URL_ENV} is not set: the Run stage must run inside AWF with an API proxy")
    work_dir, home = plan["work_dir"], plan["home"]
    report_dir = state_dir / "report"
    report_dir.mkdir(parents=True, exist_ok=True)
    execution_file = report_dir / "execution.jsonl"

    endpoint = Endpoint(provider=PROVIDER, base_url=f"{proxy_url.rstrip('/')}/v1")
    perms = permission_profile(plan.get("tools", "read-only"), plan.get("allow_bash") or [])
    # (Prepare checked it; checked again where applied)
    check_harness_config(adapter.ID, plan.get("harness_config"))
    prepared = adapter.prepare(
        state_dir=str(state_dir),
        home=home,
        model=plan["model"],
        # (all models AWF allows; the first is the default)
        models=[m for m in plan.get("models") or [] if isinstance(m, str)] or [plan["model"]],
        endpoint=endpoint,
        perms=perms,
        mcp_servers=mcp_servers(plan, state_dir),
        harness_config=plan.get("harness_config"),
        warn=lambda message: info(f"⚠️  {message}"),
    )
    # A temp directory in the writable workspace; a harness that sets its own keeps it.
    tmp = Path(home) / "tmp"
    for directory in (tmp, Path(home) / ".config", Path(home) / ".local/share", Path(home) / ".cache", Path(home) / ".local/state"):
        directory.mkdir(parents=True, exist_ok=True)
    tmp_env = {"TMPDIR": str(tmp), "TEMP": str(tmp), "TMP": str(tmp)}
    proxy_host = proxy_url.split("://", 1)[-1].split("/", 1)[0].rsplit(":", 1)[0]
    child_env = sanitized_env(
        base_env,
        {
            **tmp_env,
            **prepared.get("env", {}),
            "HOME": home,
            "PWD": work_dir,  # opencode before 2.4.3 resolves its project from $PWD, not from the process cwd
            "XDG_CONFIG_HOME": str(Path(home) / ".config"),
            "XDG_DATA_HOME": str(Path(home) / ".local/share"),
            "XDG_CACHE_HOME": str(Path(home) / ".cache"),
            "XDG_STATE_HOME": str(Path(home) / ".local/state"),
            "NO_PROXY": f"127.0.0.1,localhost,::1,{proxy_host}",
            "no_proxy": f"127.0.0.1,localhost,::1,{proxy_host}",
            "CI": "true",
            "NO_COLOR": "1",
        },
    )
    program = adapter.program(plan["prefix"])
    helper = {"program": program, "env": child_env, "cwd": work_dir, "prepared": prepared}

    limits = Limits(max_steps=int(plan["limits"]["max_steps"]), timeout_minutes=float(plan["limits"]["timeout_minutes"]))
    loop = plan.get("loop") or {}
    max_iterations = int(loop.get("max_iterations") or 1)
    until = loop.get("until") or ""
    looping = max_iterations > 1 or bool(until)  # (one turn with a check: the check still decides)
    session = plan.get("session") or {}
    session_dir = session.get("dir") if session.get("enabled") else None
    session_id: str | None = None
    resumed = False

    started = time.monotonic()
    total = {"tools": 0, "input_tokens": 0, "output_tokens": 0, "errors": []}
    iterations: list[dict[str, Any]] = []
    last: Result | None = None
    stopped: tuple[str, str] | None = None
    loop_result = "exhausted" if looping else "single"

    try:
        # A harness that serves MCP tools from a background service starts it first.
        before_run = getattr(adapter, "before_run", None)
        if before_run:
            try:
                before_run(**helper, log=info)
            except Exception as error:  # noqa: BLE001  # as upstream: the turn then shows what is missing
                info(f"⚠️  {adapter.ID} before_run failed: {type(error).__name__}: {' '.join(str(error).split())[:300]}")
        if session_dir:
            saved = read_json(Path(session_dir) / "meta.json")
            if isinstance(saved, dict) and saved.get("harness") == adapter.ID:
                try:
                    candidate = adapter.import_session(directory=session_dir, **helper)
                except Exception:  # noqa: BLE001  # a saved session that cannot be read starts a new one
                    candidate = None
                session_id = candidate if is_session_id(candidate) else None
                resumed = bool(session_id)
                info(
                    f"↺ Resuming the conversation (session {session_id}, {saved.get('turns', '?')} earlier turn(s))."
                    if resumed
                    else "A saved conversation was found but could not be restored: starting a new session."
                )
            elif isinstance(saved, dict):
                info(f"The saved conversation belongs to another harness: starting a new {adapter.ID} session.")
        followup = state_dir / "followup.md"
        prompt = argv_prompt(followup if resumed and followup.is_file() else state_dir / "prompt.md")

        started = time.monotonic()  # as upstream: the limits start with the first turn, not with before_run
        for number in range(1, max_iterations + 1):
            elapsed_min = (time.monotonic() - started) / 60
            # The limits cover the whole loop: once one is spent, no further turn starts.
            stopped = spent_limit(limits, elapsed_min=elapsed_min, tools=total["tools"]) if number > 1 else None
            if stopped:
                info(f"⛔ not starting iteration {number}: {stopped[1]}")
                loop_result = "stopped"
                break
            turn_limits = Limits(
                max_steps=max(1, limits.max_steps - total["tools"]),
                timeout_minutes=max(0.5, limits.timeout_minutes - elapsed_min),
            )
            done_before = completions(state_dir)
            args = adapter.command(
                prepared=prepared, prompt=prompt, extra_args=list(plan.get("extra_args") or []), session_id=session_id
            )
            if max_iterations > 1:
                info(f"\n━━ iteration {number}/{max_iterations} ━━")
            shown = " ".join(arg for arg in args if arg != prompt)[:300]
            info(f"▶ {adapter.ID} {shown} …")
            with open(execution_file, "a", encoding="utf-8") as handle:
                handle.write(json.dumps({"t": "iteration", "n": number, "resumed": bool(session_id)}) + "\n")
            last = run_harness(
                adapter=adapter,
                argv=[*program, *args],
                cwd=work_dir,
                env=child_env,
                execution_file=str(execution_file),
                raw_file=str(report_dir / "raw-output.log"),
                limits=turn_limits,
                log=info,
                show_full_output=bool(plan.get("show_full_output")),
            )
            acc = last.acc
            if is_session_id(acc.session_id):
                session_id = acc.session_id
            total["tools"] += acc.tools
            total["input_tokens"] += acc.input_tokens
            total["output_tokens"] += acc.output_tokens
            total["errors"] += acc.errors
            iteration: dict[str, Any] = {"n": number, "status": last.status, "tools": acc.tools, "duration_ms": last.duration_ms}
            iterations.append(iteration)
            if last.status != "success":
                loop_result = "stopped" if looping else "single"
                break
            if not looping:
                break
            check = None
            if until:
                info(f"✓? completion check: {until}")
                # The limit covers the check too: it gets what is left of the time.
                left_min = max(0.0, limits.timeout_minutes - (time.monotonic() - started) / 60)
                code, output, timed_out = run_check(until, cwd=work_dir, env=sanitized_env(base_env, tmp_env),
                                                    timeout_minutes=min(CHECK_MINUTES, left_min))
                iteration["check"] = {"code": code}
                info("   passed" if code == 0 else f"   failed (exit {code})")
                if code == 0:
                    loop_result = "passed"
                    break
                if timed_out and left_min <= CHECK_MINUTES:
                    stopped = "timeout", f"timeout after {limits.timeout_minutes:g} min (timeout_minutes), during the completion check `{until}`"
                    info(f"⛔ {stopped[1]}")
                    loop_result = "stopped"
                    break
                check = (until, code, output)
            elif completions(state_dir) > done_before:
                loop_result = "complete"
                break
            if number == max_iterations:
                break
            prompt = feedback_prompt(check=check, iteration=number + 1, maximum=max_iterations)
    finally:
        if session_dir and session_id and last is not None:
            Path(session_dir).mkdir(parents=True, exist_ok=True)
            try:
                exported = adapter.export_session(directory=session_dir, session_id=session_id, **helper)
            except Exception:  # noqa: BLE001  # a failed export loses the conversation, not the run
                exported = False
            if exported:
                previous = read_json(Path(session_dir) / "meta.json")
                previous = previous if isinstance(previous, dict) else {}
                meta = {
                    # 'branch' belongs to the conversation, not the harness session: kept.
                    **({"branch": previous["branch"]} if previous.get("branch") else {}),
                    "harness": adapter.ID,
                    "sessionId": session_id,
                    "turns": (int(previous.get("turns") or 0) if resumed else 0) + 1,
                    "updatedAt": datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds"),
                }
                (Path(session_dir) / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
                info(f"Conversation saved (session {session_id}).")
        cleanup = getattr(adapter, "cleanup", None)
        if cleanup:
            try:
                cleanup(**helper)
            except Exception as error:  # noqa: BLE001  # a service left running ends with the sandbox
                info(f"⚠️  {adapter.ID} cleanup failed: {type(error).__name__}")

    status = stopped[0] if stopped else (last.status if last else "error")
    summary = {
        "status": status,
        "exit_code": last.exit_code if last else 1,
        "duration_ms": int((time.monotonic() - started) * 1000),
        "killed_reason": stopped[1] if stopped else (last.killed_reason if last else None),
        "session_id": session_id or "",
        "resumed": resumed,
        "final_text": last.acc.final_text[:FINAL_TEXT_LIMIT] if last else "",
        "tools": total["tools"],
        "input_tokens": total["input_tokens"],
        "output_tokens": total["output_tokens"],
        "errors": [error[:2000] for error in total["errors"][-5:]],
        "iterations": iterations,
        "loop_result": loop_result,
        "loop_until": until,
    }
    (state_dir / "run.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    turns = f" after {len(iterations)} iterations ({loop_result})" if len(iterations) > 1 else ""
    info(f"■ {adapter.ID}: {status}{turns} in {round(summary['duration_ms'] / 1000)}s, {total['tools']} tool calls")
    return summary


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print("usage: gh-auto-run STATE_DIR", file=sys.stderr)
        return 2
    try:
        run(Path(args[0]), dict(os.environ))
    except Exception as error:  # noqa: BLE001  # one line, never a traceback with the agent's data
        info(f"❌ the Run stage failed: {type(error).__name__}: {' '.join(str(error).split())[:500]}")
        return 1
    # The harness's outcome is in run.json: the stage itself worked.
    return 0
