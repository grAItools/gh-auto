"""Test helpers: the import path, and a fake harness that prints pi-format events."""

from __future__ import annotations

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
elif mode == "sleep":
    time.sleep(60)
elif mode == "provider-error":
    emit(type="message_end", message={"role": "assistant", "content": [], "stopReason": "error", "errorMessage": "401 Unauthorized"})
elif mode == "counter":
    path = os.environ["FAKE_COUNTER"]
    n = int(open(path).read()) + 1 if os.path.exists(path) else 1
    open(path, "w").write(str(n))
    open(os.environ["FAKE_ARGS"], "a").write(json.dumps(sys.argv[1:]) + "\n")
    say(f"turn {n}")
'''


def fake_adapter(script: Path) -> types.SimpleNamespace:
    """An adapter that runs FAKE_HARNESS with this interpreter and parses pi events."""
    script.write_text(FAKE_HARNESS, encoding="utf-8")
    return types.SimpleNamespace(
        ID="fake",
        parse=pi.parse,
        program=lambda prefix: [sys.executable, str(script)],
        prepare=lambda **_: {"env": {}},
        command=lambda *, prepared, prompt, extra_args, session_id: [*(["--session", session_id] if session_id else []), prompt],
        import_session=lambda **_: None,
        export_session=lambda **_: False,
    )
