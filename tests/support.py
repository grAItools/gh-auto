"""Test helpers: the import path, and a fake harness that prints pi-format events."""

from __future__ import annotations

import json
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from gh_auto.adapters import pi  # noqa: E402

FIXTURES = ROOT / "tests" / "fixtures" / "events"

FAKE_HARNESS = r'''
import json, os, sys, time
mode = os.environ.get("FAKE_MODE", "ok")
def emit(**event): print(json.dumps(event), flush=True)
def say(text): emit(type="message_end", message={"role": "assistant", "content": [{"type": "text", "text": text}], "usage": {"input": 5, "output": 7}})
def tool(name): emit(type="tool_execution_start", toolName=name, args={}); emit(type="tool_execution_end", toolName=name, result={"content": []})
emit(type="session", id="ses_fake")
if mode == "ok":
    tool("read"); say("REPORT DONE")
elif mode == "exit-after-answer":
    say("REPORT DONE"); sys.exit(1)
elif mode == "crash":
    sys.stderr.write("boom\n"); sys.exit(2)
elif mode == "tools":
    for _ in range(50): tool("read"); time.sleep(0.02)
    say("never")
elif mode == "silent":
    pass
elif mode == "tool-only":
    tool("write")
elif mode == "held-output":
    # Exits, but leaves a process that holds its output open.
    import subprocess
    say("REPORT DONE"); subprocess.Popen(["sleep", "60"])
elif mode == "sleep":
    time.sleep(60)
elif mode == "provider-error":
    emit(type="message_end", message={"role": "assistant", "content": [], "stopReason": "error", "errorMessage": "401 Unauthorized"})
elif mode == "nan-usage":
    print('{"type":"message_end","message":{"role":"assistant","content":[{"type":"text","text":"REPORT DONE"}],"usage":{"input":NaN,"output":Infinity}}}', flush=True)
elif mode == "long-line":
    sys.stdout.write('{"type":"x","pad":"' + "a" * int(os.environ["FAKE_LINE"]) + '"}\n'); sys.stdout.flush()
    say("REPORT DONE")
elif mode == "mcp":
    # Starts the MCP servers it was configured with, as a harness does; calls
    # task_complete on the harness server from turn FAKE_COMPLETE_AT on.
    import subprocess
    path = os.environ["FAKE_COUNTER"]
    n = int(open(path).read()) + 1 if os.path.exists(path) else 1
    open(path, "w").write(str(n))
    servers = json.load(open(os.environ["FAKE_MCP"]))
    harness = servers["harness"]
    messages = [{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}]
    if n >= int(os.environ.get("FAKE_COMPLETE_AT", "1")):
        messages.append({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "task_complete", "arguments": {"summary": f"turn {n}"}}})
    data = "".join(json.dumps(m) + "\n" for m in messages).encode()
    out = subprocess.run([harness["command"], *harness["args"]], input=data, capture_output=True, env={**os.environ, **harness["env"]}, check=True).stdout
    names = [t["name"] for t in json.loads(out.splitlines()[0])["result"]["tools"]]
    tool("mcp__harness__task_complete") if len(messages) > 1 else None
    say(f"turn {n}: " + ",".join(names))
elif mode == "counter":
    path = os.environ["FAKE_COUNTER"]
    n = int(open(path).read()) + 1 if os.path.exists(path) else 1
    open(path, "w").write(str(n))
    open(os.environ["FAKE_ARGS"], "a").write(json.dumps(sys.argv[1:]) + "\n")
    say(f"turn {n}")
'''


def fake_adapter(script: Path) -> types.SimpleNamespace:
    """An adapter that runs FAKE_HARNESS with this interpreter and parses pi events.
    Its configuration is the MCP servers, in ``fake-mcp.json`` (``FAKE_MCP``)."""
    script.write_text(FAKE_HARNESS, encoding="utf-8")

    def prepare(*, state_dir: str, mcp_servers: dict, **_: object) -> dict:
        config = Path(state_dir) / "fake-mcp.json"
        config.write_text(json.dumps(mcp_servers), encoding="utf-8")
        return {"env": {"FAKE_MCP": str(config)}}

    return types.SimpleNamespace(
        ID="fake",
        parse=pi.parse,
        program=lambda prefix: [sys.executable, str(script)],
        prepare=prepare,
        command=lambda *, prepared, prompt, extra_args, session_id: [*(["--session", session_id] if session_id else []), prompt],
        import_session=lambda **_: None,
        export_session=lambda **_: False,
    )
