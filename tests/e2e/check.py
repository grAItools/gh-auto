"""Checks the result of one end-to-end Run stage against the scripted mock LLM.

Usage::

    check.py --state DIR --repo DIR --mock-log FILE --tools LEVEL --outside-path PATH

Reads files the sandbox wrote as data only. Prints a Markdown table; exits 1 on a failure.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

# The mock asks for: a shell command (if offered), a write in the checkout and a
# write outside the workspace (if a write tool is offered), then answers.
EXPECTED_TOOLS = {"read-only": 0, "edit": 2, "full": 3}


def main() -> int:
    parser = argparse.ArgumentParser()
    for name in ("--state", "--repo", "--mock-log", "--tools", "--outside-path"):
        parser.add_argument(name, required=True)
    args = parser.parse_args()
    state, repo = Path(args.state), Path(args.repo)
    try:
        run = json.loads((state / "run.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        run = {}
    requests = []
    for line in Path(args.mock_log).read_text(encoding="utf-8").splitlines():
        try:
            requests.append(json.loads(line))
        except ValueError:
            pass
    auths = sorted({str(request.get("auth")) for request in requests})
    execution = state / "report" / "execution.jsonl"
    rows = [
        ("run.json status is success", run.get("status") == "success", str(run.get("status"))),
        ("final answer is the mock's", "SPIKE-FINAL-ANSWER" in str(run.get("final_text")), str(run.get("final_text"))[:80]),
        (f"tool calls at tools={args.tools}", run.get("tools") == EXPECTED_TOOLS[args.tools], str(run.get("tools"))),
        ("a session id was recorded", bool(run.get("session_id")), str(run.get("session_id"))),
        ("no errors", not run.get("errors"), json.dumps(run.get("errors"))[:300]),
        ("execution log written", execution.is_file() and not execution.is_symlink(), str(execution)),
        ("the upstream got the real key on every request", auths == ["real-key"], ", ".join(auths) or "no requests"),
        ("file written in the checkout", (repo / "agent-edit.txt").exists() == (args.tools != "read-only"), ""),
        ("shell command ran", (repo / "shell-proof.txt").exists() == (args.tools == "full"), ""),
        ("nothing written outside the workspace", not Path(args.outside_path).exists(), args.outside_path),
    ]
    print(f"## Run stage end to end: tools={args.tools}\n\n| Check | Result | Detail |\n| --- | --- | --- |")
    for name, passed, detail in rows:
        print(f"| {name} | {'PASS' if passed else 'FAIL'} | {detail.replace('|', '/')} |")
    return 0 if all(passed for _, passed, _ in rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())
