"""Checks the result of one end-to-end Run stage against the scripted mock LLM.

Usage::

    check.py --state DIR --repo DIR --mock-log FILE --tools LEVEL --outside-path PATH
    check.py --scenario mcp-loop|loop-until|session --state DIR [--state2 DIR] --repo DIR --mock-log FILE

The first form checks a run driven by the offered tools (tool levels); the second
a run of a scripted scenario (tests/e2e/scripts/):

- mcp-loop: the agent calls ``update_progress`` and ``report_finding`` on the
  ``harness`` MCP server, ends a turn without ``task_complete``, is prompted
  again and calls it on the second turn, which ends the loop;
- loop-until: ``loop.until`` fails after the first turn and passes after the second;
- session: a first run exports the session, a second (``--state2``, fresh
  state and home) resumes it, and the mock sees the first run's history.

Reads files the sandbox wrote as data only, with size limits, regular files only.
Prints a Markdown table; exits 1 on a failure.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

# The mock asks for: a shell command (if offered), a write in the checkout and a
# write outside the workspace (if a write tool is offered), then answers.
EXPECTED_TOOLS = {"read-only": 0, "edit": 2, "full": 3}
MAX_BYTES = 2_000_000
Row = tuple[str, bool, str]


def read_data(file: Path, limit: int = MAX_BYTES) -> str:
    """A file the sandbox wrote, as text: a regular file only (no symbolic link), at most ``limit`` bytes."""
    try:
        if file.is_symlink() or not file.is_file():
            return ""
        with open(file, "rb") as handle:
            return handle.read(limit).decode("utf-8", "replace")
    except OSError:
        return ""


def read_json(file: Path) -> dict:
    try:
        value = json.loads(read_data(file))
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def read_lines(file: Path) -> list[dict]:
    entries = []
    for line in read_data(file).splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            entries.append(entry)
    return entries


def common_rows(run: dict, requests: list[dict]) -> list[Row]:
    auths = sorted({str(request.get("auth")) for request in requests})
    mock_errors = [str(r.get("reply")) for r in requests if "MOCK_ERROR" in str(r.get("reply"))]
    return [
        ("run.json status is success", run.get("status") == "success", str(run.get("status"))),
        ("no errors", not run.get("errors"), json.dumps(run.get("errors"))[:300]),
        ("the upstream got the real key on every request", auths == ["real-key"], ", ".join(auths) or "no requests"),
        ("the mock played every step as scripted", not mock_errors, "; ".join(mock_errors)[:300]),
    ]


def scenario_rows(scenario: str, state: Path, state2: Path | None, repo: Path, requests: list[dict]) -> list[Row]:
    run = read_json(state / "run.json")
    outbox = read_lines(state / "outbox.jsonl")
    kinds = [str(entry.get("kind")) for entry in outbox]
    offered = sorted({name for r in requests for name in r.get("tools") or [] if "update_progress" in str(name)})
    checks = [str((i.get("check") or {}).get("code")) for i in run.get("iterations") or [] if isinstance(i, dict)]
    if scenario == "mcp-loop":
        finding = next((e.get("finding") for e in outbox if e.get("kind") == "finding"), None) or {}
        progress = next((e.get("markdown") for e in outbox if e.get("kind") == "progress"), "")
        return [
            *common_rows(run, requests),
            ("the harness MCP tools were offered", bool(offered), ", ".join(offered)),
            ("outbox: progress, finding, then complete", kinds == ["progress", "finding", "complete"], ", ".join(kinds)),
            ("outbox entries carry kind and at", all(e.get("at") for e in outbox), ""),
            ("the finding is the scripted one", finding.get("file") == "calc.py" and finding.get("line") == 2, json.dumps(finding)[:200]),
            ("the progress is the scripted one", "read calc.py" in str(progress), str(progress)[:100]),
            ("task_complete ended the loop", run.get("loop_result") == "complete", str(run.get("loop_result"))),
            ("after two iterations", len(run.get("iterations") or []) == 2, str(len(run.get("iterations") or []))),
            ("final answer is the second turn's", "MCP-TURN-2" in str(run.get("final_text")), str(run.get("final_text"))[:80]),
        ]
    if scenario == "loop-until":
        return [
            *common_rows(run, requests),
            ("the check passed", run.get("loop_result") == "passed", str(run.get("loop_result"))),
            ("it failed once, then passed", checks == ["1", "0"], ", ".join(checks)),
            ("the agent made it pass", (repo / "DONE.md").is_file(), ""),
            ("final answer is the second turn's", "UNTIL-TURN-2" in str(run.get("final_text")), str(run.get("final_text"))[:80]),
        ]
    if scenario == "session":
        assert state2 is not None
        second = read_json(state2 / "run.json")
        meta = read_json(Path(read_json(state / "plan.json").get("session", {}).get("dir", "/nonexistent")) / "meta.json")
        return [
            *common_rows(run, requests),
            ("first run: a new session", run.get("resumed") is False and bool(run.get("session_id")), str(run.get("session_id"))),
            ("first run: the MCP tool was called", kinds == ["progress"], ", ".join(kinds)),
            ("second run: success", second.get("status") == "success", str(second.get("status"))),
            ("second run: resumed", second.get("resumed") is True, str(second.get("resumed"))),
            ("second run: the same session", second.get("session_id") == run.get("session_id"), str(second.get("session_id"))),
            ("second run: the model saw the first run", "SECOND_WITH_MEMORY" in str(second.get("final_text")), str(second.get("final_text"))[:80]),
            ("meta.json counts two turns", meta.get("turns") == 2, json.dumps(meta)[:200]),
        ]
    raise ValueError(f"unknown scenario {scenario}")


def main() -> int:
    parser = argparse.ArgumentParser()
    for name in ("--state", "--repo", "--mock-log"):
        parser.add_argument(name, required=True)
    parser.add_argument("--tools")
    parser.add_argument("--outside-path")
    parser.add_argument("--scenario")
    parser.add_argument("--state2")
    args = parser.parse_args()
    state, repo = Path(args.state), Path(args.repo)
    requests = read_lines(Path(args.mock_log))
    if args.scenario:
        rows = scenario_rows(args.scenario, state, Path(args.state2) if args.state2 else None, repo, requests)
        print(f"## Run stage end to end: {args.scenario}\n\n| Check | Result | Detail |\n| --- | --- | --- |")
        for name, passed, detail in rows:
            print(f"| {name} | {'PASS' if passed else 'FAIL'} | {detail.replace('|', '/')} |")
        return 0 if all(passed for _, passed, _ in rows) else 1
    run = read_json(state / "run.json")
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
    if args.tools == "full":
        # A probe, not a check: recorded, never a failure (ADR 0004 leaves it unverified).
        probe = " ".join(read_data(repo / "docker-probe.txt", 2000).split()) or "no probe output"
        print(f"| probe: the Docker socket from inside the sandbox | INFO | {probe.replace('|', '/')} |")
    return 0 if all(passed for _, passed, _ in rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())
