"""Checks one end-to-end run of the whole action (action.yml) against the mock GitHub and LLM.

Usage::

    check_action.py --scenario issue-tag|pr-automation|open-pr|pr-tag|open-pr-auto|bot-refused --calls FILE --outputs FILE
                    --outcome success|failure --mock-log FILE --harness NAME --token TOKEN
                    [--fixture FILE]

``--calls`` is the mock GitHub's log (tests/mock_github.py), ``--outputs`` the action's
outputs as JSON (``toJSON(steps.<id>.outputs)``), ``--outcome`` the action step's outcome,
``--mock-log`` the mock LLM's log, ``--fixture`` the mock GitHub's fixture. Checks: those of upstream test/e2e/run.mjs for its two
scenarios, this port's own for ``open-pr``, ``pr-tag`` and ``open-pr-auto``, plus that the GitHub token went to
the API only and the key to the model only. ``bot-refused``: only that nothing ran and nothing was posted.

Reads files as data, with size limits. Prints a Markdown table; exits 1 on a failure.
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any

MAX_BYTES = 20_000_000
Row = tuple[str, bool, str]


def read_lines(file: Path) -> list[dict[str, Any]]:
    if file.is_symlink() or not file.is_file():
        return []
    with open(file, "rb") as handle:
        text = handle.read(MAX_BYTES).decode("utf-8", "replace")
    out = []
    for line in text.splitlines():
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            out.append(value)
    return out


def additions(call: dict[str, Any]) -> list[str]:
    try:
        return [a["path"] for a in call["body"]["variables"]["input"]["fileChanges"]["additions"]]
    except (KeyError, TypeError):
        return []


def check(scenario: str, calls: list[dict[str, Any]], outputs: dict[str, Any], outcome: str,
          llm: list[dict[str, Any]], token: str, fixture: dict[str, Any] | None = None) -> list[Row]:
    comments = [str((c.get("body") or {}).get("body") or "") for c in calls
                if c.get("method") in ("POST", "PATCH") and re.search(r"/issues/(\d+/)?comments(/\d+)?$", str(c.get("path")))]
    graphql = [c for c in calls if c.get("path") == "/graphql"]
    final = comments[-1] if comments else ""
    rows: list[Row] = [
        ("the mock LLM was called", bool(llm), f"{len(llm)} request(s)"),
        ("every model request carried the key (through AWF's proxy)", bool(llm) and all(r.get("auth") == "real-key" for r in llm),
         ", ".join(sorted({str(r.get("auth")) for r in llm}))),
        ("final answer in the comment", "ECHO_DONE" in final, final[:120].replace("\n", " ")),
        ("progress in the comment", any(re.search("reviewed the diff|read the request", b) for b in comments), ""),
        ("every API call carried the token", bool(calls) and all(c.get("auth") == f"Bearer {token}" for c in calls),
         f"{len(calls)} call(s)"),
        ("findings_count 1", outputs.get("findings_count") == "1", str(outputs.get("findings_count"))),
    ]
    if scenario == "issue-tag":
        commits = [additions(c) for c in graphql]
        last = commits[-1] if commits else []
        rows += [
            ("eyes reaction", any(str(c.get("path")).endswith("/reactions") for c in calls), ""),
            ("branch created", any(str(c.get("path")).endswith("/git/refs")
                                   and str((c.get("body") or {}).get("ref", "")).startswith("refs/heads/harness/issue-7-") for c in calls), ""),
            ("two commits: the first with the workflow file", len(commits) == 2 and ".github/workflows/agent.yml" in commits[0], json.dumps(commits)),
            ("only the files the agent changed are committed", last == ["ECHO.md"], json.dumps(last)),
            ("workflow file reported as not committed", any(re.search(r"Not committed[\s\S]*agent\.yml", b) for b in comments), ""),
            ("create-PR link", any("quick_pull=1" in b for b in comments), ""),
            ("conclusion success", outputs.get("conclusion") == "success", str(outputs.get("conclusion"))),
            ("action step green", outcome == "success", outcome),
        ]
    elif scenario in ("open-pr", "pr-tag", "open-pr-auto"):
        commits = [additions(c) for c in graphql]
        targets = [str((((c.get("body") or {}).get("variables") or {}).get("input") or {}).get("branch", {}).get("branchName")) for c in graphql]
        refs = [str((c.get("body") or {}).get("ref", "")) for c in calls if str(c.get("path")).endswith("/git/refs")]
        pulls = [c.get("body") or {} for c in calls if c.get("method") == "POST" and str(c.get("path")).endswith("/pulls")]
        rows += [
            ("one commit with the file the agent wrote", commits == [["ECHO.md"]], json.dumps(commits)),
            ("conclusion success", outputs.get("conclusion") == "success", str(outputs.get("conclusion"))),
            ("action step green", outcome == "success", outcome),
        ]
        if scenario != "pr-tag":
            issue = 9 if scenario == "open-pr" else 10
            new = refs[0].removeprefix("refs/heads/") if refs else ""
            pull = pulls[0] if pulls else {}
            results = [str(t) for r in llm for t in r.get("tool_results") or []]
            rows += [
                ("branch created", len(refs) == 1 and new.startswith(f"harness/issue-{issue}-"), ", ".join(refs)),
                ("the commit is on the new branch", bool(new) and targets == [new], ", ".join(targets)),
                ("one pull request from the new branch to main", len(pulls) == 1 and bool(new) and pull.get("head") == new and pull.get("base") == "main",
                 json.dumps({k: pull.get(k) for k in ("head", "base")})),
                ("the pull request is described by the agent's answer and closes the issue",
                 "ECHO_DONE" in str(pull.get("body")) and f"Closes #{issue}" in str(pull.get("body")), str(pull.get("body"))[:120].replace("\n", " ")),
                ("outputs pr_number and pr_url", outputs.get("pr_number") == "21" and str(outputs.get("pr_url")).endswith("/pull/21"),
                 f"{outputs.get('pr_number')} {outputs.get('pr_url')}"),
            ]
            if scenario == "open-pr":
                rows.append(("the caller's MCP server answered the agent (mcp_config)", any("CALLER-ECHO: hello" in t for t in results), ""))
        else:
            parents = [str((((c.get("body") or {}).get("variables") or {}).get("input") or {}).get("expectedHeadOid")) for c in graphql]
            pr = (fixture or {}).get("pr") or {}
            head, base = str((pr.get("head") or {}).get("sha")), str((pr.get("base") or {}).get("sha"))
            rows += [
                ("the pull request's branch was fetched: the commit's parent is its head, ahead of the base",
                 len(head) == 40 and head != base and parents == [head], f"head {head[:7]}, base {base[:7]}, parent {', '.join(p[:7] for p in parents)}"),
                ("no branch created", not refs, ", ".join(refs)),
                ("the commit is on the pull request's branch", targets == ["feature"], ", ".join(targets)),
                ("no pull request opened", not pulls, f"{len(pulls)} request(s)"),
                ("output branch_name", outputs.get("branch_name") == "feature", str(outputs.get("branch_name"))),
            ]
    else:
        review = next((c for c in calls if str(c.get("path")).endswith("/reviews") and c.get("method") == "POST"), None)
        inline = ((review or {}).get("body") or {}).get("comments") or []
        structured = outputs.get("structured_output") or ""
        try:
            verdict = json.loads(structured).get("verdict") if structured else None
        except (ValueError, AttributeError):
            verdict = None
        rows += [
            ("no commit in read-only", not graphql, f"{len(graphql)} commit(s)"),
            ("review with 1 inline comment on line 3", len(inline) == 1 and inline[0].get("line") == 3, json.dumps(inline)[:200]),
            ("outside-diff comment listed", any("outside the diff" in b for b in comments), ""),
            ("fail_on gate failed the step", outcome == "failure", outcome),
            ("conclusion success (the agent did not fail)", outputs.get("conclusion") == "success", str(outputs.get("conclusion"))),
            ("structured output validated", verdict == "fail", structured[:200]),
        ]
    return rows


def check_refused(calls: list[dict[str, Any]], outputs: dict[str, Any], outcome: str, llm: list[dict[str, Any]]) -> list[Row]:
    """A mention by a bot that is not allowed: the action ends green and does nothing."""
    return [
        ("no model request", not llm, f"{len(llm)} request(s)"),
        ("no GitHub API call", not calls, f"{len(calls)} call(s)"),
        ("conclusion skipped", outputs.get("conclusion") == "skipped", str(outputs.get("conclusion"))),
        ("mode skip", outputs.get("mode") == "skip", str(outputs.get("mode"))),
        ("action step green", outcome == "success", outcome),
    ]


def report(title: str, rows: list[Row]) -> int:
    print(f"### {title}\n")
    print("| check | result | detail |\n|---|---|---|")
    for label, ok, detail in rows:
        print(f"| {label} | {'pass' if ok else 'FAIL'} | {detail.replace('|', '/')} |")
    return 0 if all(ok for _, ok, _ in rows) else 1


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--scenario", required=True, choices=("issue-tag", "pr-automation", "open-pr", "pr-tag", "open-pr-auto", "bot-refused"))
    parser.add_argument("--calls", required=True, type=Path)
    parser.add_argument("--outputs", required=True, type=Path)
    parser.add_argument("--outcome", required=True)
    parser.add_argument("--mock-log", required=True, type=Path)
    parser.add_argument("--harness", required=True)
    parser.add_argument("--fixture", type=Path, help="the mock GitHub's fixture (the pull request's head and base)")
    parser.add_argument("--token", required=True, help="the fake canary token given to the action")
    args = parser.parse_args()
    try:
        outputs = json.loads(args.outputs.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        outputs = {}
    try:
        fixture = json.loads(args.fixture.read_text(encoding="utf-8")) if args.fixture else {}
    except (OSError, ValueError):
        fixture = {}
    if args.scenario == "bot-refused":
        return report(f"{args.harness} / {args.scenario}",
                      check_refused(read_lines(args.calls), outputs if isinstance(outputs, dict) else {}, args.outcome, read_lines(args.mock_log)))
    rows = check(args.scenario, read_lines(args.calls), outputs if isinstance(outputs, dict) else {}, args.outcome,
                 read_lines(args.mock_log), args.token, fixture if isinstance(fixture, dict) else {})
    report_dir = str(outputs.get("report_dir") or "") if isinstance(outputs, dict) else ""
    sarif = Path(report_dir, "results.sarif") if report_dir else None
    rows.append(("sarif written", bool(sarif) and sarif.is_file() and not sarif.is_symlink(), str(sarif or "")))
    # extra_models: the harness configuration (as Publish kept it in the report) offers both
    # models, and the default stays model's
    offered: list[str] = []
    for name in ("models.json", "opencode.json"):
        file = Path(report_dir, "config", name) if report_dir else None
        try:
            config = json.loads(file.read_text(encoding="utf-8")) if file and file.is_file() and not file.is_symlink() else {}
        except (OSError, ValueError):
            config = {}
        for provider in (config.get("providers") or {}).values() if isinstance(config, dict) else []:
            models = provider.get("models") if isinstance(provider, dict) else None
            offered += [str(m.get("id")) for m in models if isinstance(m, dict)] if isinstance(models, list) else list(models or {})
    # Which harness ran: the output says so, and Publish kept that harness's configuration file only.
    kept = sorted(h for h, name in (("pi", "models.json"), ("opencode", "opencode.json")) if report_dir and Path(report_dir, "config", name).is_file())
    said = str(outputs.get("harness") or "") if isinstance(outputs, dict) else ""
    rows.append(("the harness asked for ran", said == args.harness and kept == [args.harness], f"output {said or 'none'}; config of {', '.join(kept) or 'none'}"))
    rows.append(("extra_models: the harness configuration offers both models", offered[:2] == ["mock-model", "mock-small"],
                 ", ".join(offered)))
    asked = sorted({str(r.get("model")) for r in read_lines(args.mock_log) if r.get("method") == "POST" and r.get("tools")})
    rows.append(("the harness asked for the default model (model)", asked == ["mock-model"], ", ".join(asked)))
    return report(f"{args.harness} / {args.scenario}", rows)


if __name__ == "__main__":
    raise SystemExit(main())
