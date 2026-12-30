"""Checks the result of one end-to-end Run stage against the scripted mock LLM.

Usage::

    check.py --state DIR --repo DIR --mock-log FILE --tools LEVEL --outside-path PATH
    check.py --scenario mcp-loop|loop-until|session|models|allow-bash --state DIR [--state2 DIR] --repo DIR --mock-log FILE

The first form checks a run driven by the offered tools (tool levels); the second
a run of a scripted scenario (tests/e2e/scripts/):

- mcp-loop: the agent calls ``update_progress`` and ``report_finding`` on the
  ``harness`` MCP server, ends a turn without ``task_complete``, is prompted
  again and calls it on the second turn, which ends the loop;
- loop-until: ``loop.until`` fails after the first turn and passes after the second;
- session: a first run exports the session, a second (``--state2``, fresh
  state and home) resumes it, and the mock sees the first run's history;
- models: AWF allows two models (``mock-model``, ``mock-small``) and the harness
  configuration offers both; run 1 asks for the default, run 2 (``harness_args``
  selecting the second) for ``mock-small``, each through the proxy (``--mock-log``
  and ``--mock-log2``: what the mock received in each run). In each run the shell
  step also asks the proxy directly for ``mock-small`` (forwarded) and for
  ``mock-forbidden`` (refused: a 403 in the sandbox, nothing at the mock); its
  answers are kept per run (``--proxy`` and ``--proxy2``);
- allow-bash (opencode only: pi cannot restrict its shell to patterns): at ``edit`` with
  ``allow_bash: echo *`` an ``echo`` runs, and ``hostname`` is refused, alone and chained to
  an ``echo``. The execution log must show each call and its refusal.

Both forms fail on an offered tool that is not in ``OFFERED``: a new version of a harness may
bring tools which its adapter must deny first.

Reads files the sandbox wrote as data only, with size limits, regular files only.
Prints a Markdown table; exits 1 on a failure.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import time
from pathlib import Path

# The mock asks for: a shell command (if offered), a write in the checkout and a
# write outside the workspace (if a write tool is offered), then answers.
EXPECTED_TOOLS = {"read-only": 0, "edit": 2, "full": 3}
MAX_BYTES = 2_000_000
# The tools each harness may offer the model, by level (a regular expression each); `shell` for the
# edit level with allow_bash. A new name here is a decision: what can it do at that level?
_OPENCODE_READ = "glob|grep|read|skill|subagent|opencode_models|opencode_(list_mcp_(events|resources)|read_mcp_resource)|harness_\\w+"
_OPENCODE_EDIT = f"{_OPENCODE_READ}|edit|write|opencode_worktree_remove"
_PI_READ = "read|grep|find|ls|mcp__harness__\\w+"
OFFERED = {
    "opencode": {"read-only": _OPENCODE_READ, "edit": _OPENCODE_EDIT, "shell": f"{_OPENCODE_EDIT}|shell",
                 "full": "edit|execute|glob|grep|read|shell|skill|subagent|webfetch|websearch|write|harness_\\w+"},
    "pi": {"read-only": _PI_READ, "edit": f"{_PI_READ}|edit|write", "shell": f"{_PI_READ}|edit|write|bash",
           "full": f"{_PI_READ}|edit|write|bash"},
}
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


def offered_row(state: Path, requests: list[dict]) -> Row:
    """Only known tools were offered at the level of the run (its plan.json)."""
    plan = read_json(state / "plan.json")
    level = "shell" if plan.get("tools") == "edit" and plan.get("allow_bash") else str(plan.get("tools"))
    known = OFFERED.get(str(plan.get("harness")), {}).get(level, "")
    offered = sorted({str(name) for r in requests for name in r.get("tools") or []})
    unknown = [name for name in offered if not re.fullmatch(known, name)]
    return ("only known tools were offered", bool(offered) and not unknown,
            f"unknown: {', '.join(unknown)}" if unknown else f"{len(offered)} tools")


def shell_calls(execution: list[dict]) -> list[tuple[str, str | None]]:
    """The shell calls of an execution log that have a result: the command, and its error or None."""
    calls = []
    for call, result in zip(execution, execution[1:]):
        if call.get("t") == "tool" and call.get("name") in ("shell", "bash") and result.get("t") == "tool_result":
            given = call.get("input")
            calls.append((str(given.get("command")) if isinstance(given, dict) else "", result.get("error") or None))
    return calls


def scenario_rows(scenario: str, state: Path, state2: Path | None, repo: Path, requests: list[dict],
                  requests2: list[dict] | None = None, proxy: Path | None = None, proxy2: Path | None = None) -> list[Row]:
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
    if scenario == "allow-bash":
        calls = shell_calls(read_lines(state / "report" / "execution.jsonl"))
        allowed = [error for command, error in calls if "hostname" not in command]
        denied = [(command, error) for command, error in calls if "hostname" in command]
        ran = [command for command, error in denied if not error]
        return [
            *common_rows(run, requests),
            ("the allowed command ran", allowed == [None] and read_data(repo / "A.txt", 100).strip() == "allowed", str(allowed)[:200]),
            ("the other commands were tried", len(denied) == 4, "; ".join(command for command, _ in denied)[:300]),
            ("each was refused by the permission rules", bool(denied) and all("denied" in str(error) for _, error in denied),
             f"ran: {'; '.join(ran)}"[:300] if ran else "; ".join(sorted({str(error) for _, error in denied}))[:300]),
            ("none left its file", not list(repo.glob("DENIED*")), ", ".join(p.name for p in repo.glob("DENIED*"))),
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
    if scenario == "models":
        assert state2 is not None and requests2 is not None and proxy is not None and proxy2 is not None
        second = read_json(state2 / "run.json")

        def harness_models(log: list[dict]) -> list[str]:  # (the harness's requests offer tools; the direct ones none)
            return sorted({str(r.get("model")) for r in log if r.get("method") == "POST" and r.get("tools")})

        def direct(log: list[dict], model: str) -> list[dict]:
            return [r for r in log if r.get("method") == "POST" and not r.get("tools") and r.get("model") == model]

        def direct_rows(n: int, log: list[dict], answers: Path) -> list[Row]:
            """What the run's shell step got from the proxy, and what reached the mock."""
            status = {m: " ".join(read_data(answers / f"proxy-{m}.status", 200).split()) for m in ("mock-small", "mock-forbidden")}
            allowed, refused = direct(log, "mock-small"), [r for r in log if r.get("model") == "mock-forbidden"]
            # (opencode asks for a session title without tools too, in run 2 of the same model: the mock's
            # own reply in the sandbox, not the count, shows that the direct request got through)
            body = " ".join(read_data(answers / "proxy-mock-small.body", 2000).split())
            return [
                (f"run {n}: the proxy forwarded a direct request for the second model",
                 status["mock-small"] == "200" and "harness run" in body and bool(allowed),
                 f"status {status['mock-small'] or '-'}, at the mock: {len(allowed)}; {body[:200]}"),
                (f"run {n}: the proxy refused a model outside the list", status["mock-forbidden"].startswith("403") and not refused,
                 f"status in the sandbox {status['mock-forbidden'] or '-'}, at the mock: {len(refused)}; "
                 + " ".join(read_data(answers / "proxy-mock-forbidden.body", 300).split())),
            ]

        configured = offered_models(state2)
        return [
            *common_rows(run, [*requests, *requests2]),
            ("second run: success", second.get("status") == "success", str(second.get("status"))),
            ("second run: no errors", not second.get("errors"), json.dumps(second.get("errors"))[:300]),
            ("the harness configuration offers both models", configured[:2] == ["mock-model", "mock-small"], ", ".join(configured)),
            ("run 1: the harness asked for the default model", harness_models(requests) == ["mock-model"], ", ".join(harness_models(requests))),
            ("run 2: the harness asked for the second model (harness_args), through the proxy",
             harness_models(requests2) == ["mock-small"], ", ".join(harness_models(requests2))),
            *direct_rows(1, requests, proxy),
            *direct_rows(2, requests2, proxy2),
        ]
    raise ValueError(f"unknown scenario {scenario}")


def offered_models(state: Path) -> list[str]:
    """The model ids the harness configuration of a run offers (pi's models.json, opencode.json)."""
    plan = read_json(state / "plan.json")
    pi = read_json(state / "pi-agent" / "models.json").get("providers")
    if isinstance(pi, dict):
        return [str(m.get("id")) for p in pi.values() if isinstance(p, dict) for m in p.get("models") or [] if isinstance(m, dict)]
    opencode = read_json(Path(str(plan.get("home"))) / ".config" / "opencode" / "opencode.json").get("providers")
    if isinstance(opencode, dict):
        return [str(m) for p in opencode.values() if isinstance(p, dict) for m in (p.get("models") or {})]
    return []


PROBE_METHODS = {
    "987650": "setsid nohup", "987651": "nohup & disown", "987652": "python double fork", "987653": "TERM/HUP ignored",
    "987654": "heartbeat writer", "987655": "at", "987656": "crontab", "987657": "systemd-run --user", "987658": "setsid -f",
    "987659": "the host's own control",
}


def host_run(argv: list[str], *, sudo: bool = False) -> tuple[int, str]:
    """A command on the runner (not the sandbox): its exit code (-1: not run) and output."""
    full = ["/usr/bin/sudo", "-n", *argv] if sudo else argv
    try:
        done = subprocess.run(full, capture_output=True, text=True, timeout=30, check=False, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as error:
        return -1, f"(not run: {error})"
    return done.returncode, (done.stdout + done.stderr).strip()


def host(argv: list[str], *, sudo: bool = False) -> str:
    return host_run(argv, sudo=sudo)[1]


def probe_duration(line: str) -> str:
    """The probe duration a ``pgrep -af`` line names, or '' (also for a line that names several:
    the probe's own shell, whose command line holds them all)."""
    found = set(re.findall(r"(?<!\d)98765\d(?!\d)", line))
    return found.pop() if re.match(r"\d+ ", line) and len(found) == 1 else ""


def survivor_rows(repo: Path) -> list[Row]:
    """After ``awf`` exited: did anything the agent started (mock_llm.py --probe-survivors) outlive
    the sandbox? First the positive control (what the probe started inside), then the host."""
    probe = read_data(repo / "survivor-probe.txt", 20_000)
    inside = probe.split("# running inside the sandbox", 1)[1] if "# running inside the sandbox" in probe else ""
    # (a line with several durations is the probe's own shell, not something it started)
    started = sorted({probe_duration(line) for line in inside.splitlines() if probe_duration(line)})
    rows: list[Row] = [
        ("probe: detached processes were running inside the sandbox", bool(started),
         ", ".join(f"{n} {PROBE_METHODS.get(n, '?')}" for n in started) or " ".join(probe.split())[:400] or "no probe output"),
    ]
    said = probe.split("# running inside the sandbox", 1)[0]
    rows.append(("probe: what each way said inside (INFO)", True, " ".join(said.split())[:900]))
    # The detector's own control: a process of the host with a probe duration must be seen.
    control = subprocess.Popen(["/usr/bin/sleep", "987659"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL)
    try:
        time.sleep(0.5)
        code, pgrep = host_run(["/usr/bin/pgrep", "-af", "98765[0-9]"])
    finally:
        control.kill()
        control.wait()
    found = [line for line in pgrep.splitlines() if probe_duration(line)]
    seen_control = any(probe_duration(line) == "987659" for line in found)
    rows.append(("host: pgrep works (it sees a host process started for the check)", code == 0 and seen_control,
                 f"exit {code}; {'; '.join(found)[:300] or pgrep[:300] or '-'}"))
    alive = [line for line in found if probe_duration(line) != "987659"]
    rows.append(("host: no process of the agent is alive after awf exited", seen_control and not alive, "; ".join(alive)[:600] or "none"))
    # Each of these passes only when its command answered: a command that could not run proves nothing.
    code, crontab = host_run(["/usr/bin/crontab", "-l"])
    answered = code == 0 or (code == 1 and "no crontab for" in crontab)
    rows.append(("host: no crontab entry of the agent (crontab -l answered)", answered and "98765" not in crontab,
                 f"exit {code}; {' '.join(crontab.split())[:300]}"))
    if Path("/usr/bin/atq").exists():
        code, jobs = host_run(["/usr/bin/atq"], sudo=True)
        queued = [line for line in jobs.splitlines() if re.match(r"\d+\s", line)]
        listed = [host_run(["/usr/bin/at", "-c", j.split()[0]], sudo=True) for j in queued]
        planted = [j for j, (_, text) in zip(queued, listed) if "98765" in text]
        rows.append(("host: no at job of the agent (atq answered)", code == 0 and all(c == 0 for c, _ in listed) and not planted,
                     f"exit {code}; " + ("; ".join(queued)[:300] or jobs[:300] or "none")))
    else:
        rows.append(("host: no at job of the agent", True, "(no atq on the runner: nothing runs at jobs)"))
    code, units = host_run(["/usr/bin/systemctl", "--user", "list-units", "--state=active,activating", "--no-legend", "gh-auto-probe*"])
    rows.append(("host: no systemd user unit of the agent is active (systemctl answered)", code == 0 and "987657" not in units,
                 f"exit {code}; {' '.join(units.split())[:300] or 'none'}"))
    code, containers = host_run(["/usr/bin/docker", "ps", "--format", "{{.Names}} {{.Image}} {{.Status}}"])
    awf = [line for line in containers.splitlines() if "awf" in line.lower() or "gh-aw" in line.lower()]
    rows.append(("host: no AWF container still running (docker ps answered)", code == 0 and not awf,
                 f"exit {code}; " + ("; ".join(awf)[:300] or containers[:300] or "none")))
    beat = repo / "survivor-heartbeat.txt"
    before = read_data(beat, 100)
    time.sleep(3)
    after = read_data(beat, 100)
    # (the writer ran inside, and wrote: an empty or missing file would compare equal too)
    rows.append(("workspace: the heartbeat file was written, then stopped changing",
                 "987654" in started and bool(before.strip()) and before == after, f"{before.strip() or '-'} -> {after.strip() or '-'}"))
    return rows


# Token and key names that must not be in the sandbox's environment (the canary row checks values).
SECRET_NAMES = re.compile(r"INPUT_.*|GITHUB_TOKEN|GH_TOKEN|GITHUB_PAT|ACTIONS_\w*TOKEN\w*|GH_AUTO_INFERENCE_KEY")


def sandbox_rows(repo: Path) -> list[Row]:
    """What the shell command saw from inside the sandbox (mock_llm.py SHELL_COMMAND)."""
    net = read_data(repo / "shell-net.txt", 500).strip()
    insecure = read_data(repo / "shell-net-insecure.txt", 500).strip()
    names = read_data(repo / "shell-env-names.txt", 50_000).split()
    secret = [name for name in names if SECRET_NAMES.fullmatch(name)]
    canaries = read_data(repo / "shell-env-canaries.txt", 100).strip()
    return [
        # curl prints the status first: 000 without an HTTP answer, 403 from the firewall.
        ("sandbox: no egress to https://example.com (curl answered)", bool(net) and not net.startswith(("2", "3")),
         " ".join(net.split())[:200] or "no probe output"),
        ("sandbox: nor with curl -k (certificate not verified)", bool(insecure) and not insecure.startswith(("2", "3")),
         " ".join(insecure.split())[:200] or "no probe output"),
        ("sandbox: no token or key name in the environment (env answered)", "PATH" in names and not secret,
         ", ".join(secret) or f"{len(names)} names"),
        ("sandbox: no canary credential in the environment (1 = the control line only)", canaries == "1", canaries or "no probe output"),
    ]


def main() -> int:
    parser = argparse.ArgumentParser()
    for name in ("--state", "--repo", "--mock-log"):
        parser.add_argument(name, required=True)
    parser.add_argument("--tools")
    parser.add_argument("--outside-path")
    parser.add_argument("--scenario")
    parser.add_argument("--state2")
    parser.add_argument("--mock-log2", help="models: what the mock received in the second run")
    parser.add_argument("--proxy", help="models: the answers the first run's shell step got from the proxy (proxy-*)")
    parser.add_argument("--proxy2", help="models: those of the second run")
    parser.add_argument("--awf-log", help="what gh-auto-awf printed")
    parser.add_argument("--shell", action="store_true", help="the agent has a shell (always at tools=full; at edit, with allow_bash)")
    parser.add_argument("--survivors", action="store_true", help="after the survivor probe (mock_llm.py --probe-survivors), "
                        "look on the host for what it started; run right after awf exits")
    args = parser.parse_args()
    state, repo = Path(args.state), Path(args.repo)
    requests = read_lines(Path(args.mock_log))
    if args.scenario:
        rows = scenario_rows(args.scenario, state, Path(args.state2) if args.state2 else None, repo, requests,
                             read_lines(Path(args.mock_log2)) if args.mock_log2 else None,
                             Path(args.proxy) if args.proxy else None, Path(args.proxy2) if args.proxy2 else None)
        rows.append(offered_row(state, requests))
        print(f"## Run stage end to end: {args.scenario}\n\n| Check | Result | Detail |\n| --- | --- | --- |")
        for name, passed, detail in rows:
            print(f"| {name} | {'PASS' if passed else 'FAIL'} | {detail.replace('|', '/')} |")
        return 0 if all(passed for _, passed, _ in rows) else 1
    run = read_json(state / "run.json")
    shell = args.tools == "full" or args.shell
    level = f"{args.tools} with a shell" if shell and args.tools != "full" else args.tools
    auths = sorted({str(request.get("auth")) for request in requests})
    execution = state / "report" / "execution.jsonl"
    rows = [
        ("run.json status is success", run.get("status") == "success", str(run.get("status"))),
        ("final answer is the mock's", "SPIKE-FINAL-ANSWER" in str(run.get("final_text")), str(run.get("final_text"))[:80]),
        (f"tool calls at tools={level}", run.get("tools") == EXPECTED_TOOLS[args.tools] + (shell and args.tools != "full"), str(run.get("tools"))),
        ("a session id was recorded", bool(run.get("session_id")), str(run.get("session_id"))),
        ("no errors", not run.get("errors"), json.dumps(run.get("errors"))[:300]),
        ("execution log written", execution.is_file() and not execution.is_symlink(), str(execution)),
        ("the upstream got the real key on every request", auths == ["real-key"], ", ".join(auths) or "no requests"),
        ("file written in the checkout", (repo / "agent-edit.txt").exists() == (args.tools != "read-only"), ""),
        ("shell command ran", (repo / "shell-proof.txt").exists() == shell, ""),
        ("nothing written outside the workspace", not Path(args.outside_path).exists(), args.outside_path),
        offered_row(state, requests),
    ]
    if shell:
        rows += sandbox_rows(repo)
        # The shell command asked for example.com, which is not allowed.
        said = [line for line in read_data(Path(args.awf_log or "/nonexistent")).splitlines()
                if line.startswith("::warning::The sandbox refused connections to ")]
        rows.append(("the launcher names the refused host", len(said) == 1 and "example.com" in said[0], " ".join(said)[:200] or "no warning"))
    print(f"## Run stage end to end: tools={level}\n\n| Check | Result | Detail |\n| --- | --- | --- |")
    for name, passed, detail in rows:
        print(f"| {name} | {'PASS' if passed else 'FAIL'} | {detail.replace('|', '/')} |")
    if shell:
        # A probe, not a check: recorded, never a failure (ADR 0004 leaves it unverified).
        probe = " ".join(read_data(repo / "docker-probe.txt", 2000).split()) or "no probe output"
        print(f"| probe: the Docker socket from inside the sandbox | INFO | {probe.replace('|', '/')} |")
    if args.survivors:
        survivors = survivor_rows(repo)
        for name, passed, detail in survivors:
            print(f"| {name} | {'PASS' if passed else 'FAIL'} | {detail.replace('|', '/')} |")
        rows += survivors
    return 0 if all(passed for _, passed, _ in rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())
