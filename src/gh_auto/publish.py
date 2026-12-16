"""The Publish stage: replay the outbox, commit, comment, report, gate.

Usage (on the runner, through ``bin/gh-auto-publish``)::

    GH_AUTO_TRUSTED_DIR=DIR gh-auto-publish

Ported from harness-action (src/stages/publish.mjs). Runs on the runner after
the agent, with the GitHub token. Its instructions come only from the trusted
directory Prepare wrote (``context.json``, ``plan.json``, ``pr.diff``, the
schema it parsed, the private git directory); ADR 0004.

What the sandbox wrote (``outbox.jsonl``, ``run.json``, ``structured_output.json``,
``report/``, the conversation, the harness configuration) is data: it is first
copied into ``trusted/from-sandbox/`` (and ``trusted/report/``,
``trusted/session/``) with size limits, regular files only, never through a
symbolic link at any component, then parsed from there. ``run.json`` is a claim
by the sandbox: it is shown (status, reply, iterations) and decides the run's
conclusion as upstream's does, but nothing security-relevant: not what is
committed, where, nor which files are read or written.

Publish compares the working tree through the private git directory, commits
through the API, restores the checkout's git configuration and hooks as
Prepare saved them, writes its reports (summary, findings, SARIF,
``changes.patch``) under ``trusted/report/`` and the conversation to upload under
``trusted/session/``, and removes the sandbox directory from the workspace.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from . import actions
from .actions import info, warning
from .commit import commit_changes, open_pull_request, post_review
from .contract import collect, fails_gate, read_regular, validate
from .git import restore_git, set_untrusted_dirs
from .github_api import GitHub
from .inputs import read_inputs, session_artifact_name
from .jscompat import js_string, truncate
from .prepare import redact_mcp_secrets
from .render import final_body, summary_markdown, to_sarif, transcript_markdown
from .run import is_session_id
from .safefs import Budget, copy_beneath, read_beneath, remove, write_new

# What is copied out of the sandbox, at most.
SMALL = 1 << 20
MEDIUM = 16 << 20
LOG = 64 << 20
SESSION_FILE = 256 << 20
SESSION_TOTAL = 512 << 20
STATUSES = ("success", "error", "timeout", "max_steps")
LOOP_RESULTS = ("single", "passed", "complete", "exhausted", "stopped")


def _json(text: str | bytes | None) -> Any:
    if text is None:
        return None
    try:
        return json.loads(text, parse_constant=lambda c: None)
    except (ValueError, UnicodeDecodeError):
        return None


def _write(directory: Path, name: str, data: str | bytes) -> Path:
    path = directory / name
    remove(path)
    write_new(path, data.encode("utf-8") if isinstance(data, str) else data, 0o644)
    return path


def _dump(value: Any) -> str:
    return json.dumps(value, indent=2, ensure_ascii=False)


def _count(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value or value in (float("inf"), float("-inf")):
        return 0
    return max(0, int(value))


def normalize_run(raw: Any, *, loop_until: str) -> dict[str, Any] | None:
    """``run.json`` as the renderers need it, field by field: whatever the sandbox wrote there
    (another type, a huge value), the result has the shape and sizes of a real one. ``loop_until``
    is the trusted one, from the plan, not the sandbox's claim."""
    if not isinstance(raw, dict):
        return None
    status = raw.get("status") if raw.get("status") in STATUSES else "error"
    iterations = []
    for item in (raw.get("iterations") if isinstance(raw.get("iterations"), list) else [])[:1000]:
        if isinstance(item, dict):
            iterations.append({"n": _count(item.get("n")), "status": truncate(js_string(item.get("status")), 40),
                               "tools": _count(item.get("tools")), "duration_ms": _count(item.get("duration_ms"))})
    errors = [truncate(js_string(e), 2000) for e in (raw.get("errors") if isinstance(raw.get("errors"), list) else [])][-5:]
    killed = raw.get("killed_reason")
    final_text = raw.get("final_text") if isinstance(raw.get("final_text"), str) else ""
    return {
        "status": status,
        "exit_code": _count(raw.get("exit_code")),
        "duration_ms": _count(raw.get("duration_ms")),
        "killed_reason": truncate(js_string(killed), 2000) if killed else None,
        "session_id": raw.get("session_id") if is_session_id(raw.get("session_id")) else "",
        "resumed": raw.get("resumed") is True,
        "final_text": final_text[:2_000_000],
        "tools": _count(raw.get("tools")),
        "input_tokens": _count(raw.get("input_tokens")),
        "output_tokens": _count(raw.get("output_tokens")),
        "cost": 0,
        "cost_known": False,  # (no price data for a custom endpoint, ADR 0002)
        "errors": errors,
        "iterations": iterations,
        "loop_result": raw.get("loop_result") if raw.get("loop_result") in LOOP_RESULTS else "single",
        "loop_until": loop_until,
    }


def read_events(file: str | os.PathLike[str]) -> list[dict[str, Any]]:
    """The normalised events of the run. A line cut short (a cancelled run) is skipped, not fatal."""
    events = []
    for line in (read_regular(file, LOG) or "").split("\n"):
        value = _json(line) if line else None
        if isinstance(value, dict):
            events.append(value)
    return events


def copy_from_sandbox(context: Mapping[str, Any], trusted: Path) -> list[str]:
    """Copy what Publish needs of the sandbox into the trusted directory. Returns what was left out."""
    workspace, sandbox = context["workspace"], context["sandbox_dir"]
    rel = os.path.relpath(sandbox, workspace)
    if rel.startswith("..") or os.path.isabs(rel):
        raise ValueError("the sandbox directory is not inside the workspace")
    copy = trusted / "from-sandbox"
    report = trusted / "report"
    remove(copy)
    copy.mkdir(mode=0o700)
    report.mkdir(mode=0o700, exist_ok=True)
    left: list[str] = []
    for name, limit in (("outbox.jsonl", MEDIUM), ("run.json", SMALL), ("structured_output.json", MEDIUM)):
        data = read_beneath(workspace, f"{rel}/{name}", limit)
        if data is not None:
            _write(copy, name, data)
    for name in ("execution.jsonl", "raw-output.log"):
        data = read_beneath(workspace, f"{rel}/report/{name}", LOG, partial=True)
        if data is not None:
            _write(report, name, data)
    if (context.get("session") or {}).get("thread"):
        remove(trusted / "session")
        left += copy_beneath(workspace, f"{rel}/session", trusted / "session", file_limit=SESSION_FILE,
                             budget=Budget(SESSION_TOTAL, 20_000))
    # The generated harness configuration, as the report shows it (MCP secrets redacted).
    config = report / "config"
    remove(config)
    config.mkdir(mode=0o700)
    found: dict[str, bytes] = {}
    if context.get("harness") == "pi":
        scratch = trusted / "pi-agent"
        remove(scratch)
        copy_beneath(workspace, f"{rel}/pi-agent", scratch, file_limit=SMALL, budget=Budget(8 * SMALL, 50))
        for entry in sorted(scratch.iterdir()) if scratch.is_dir() else []:
            if entry.is_file() and not entry.is_symlink():
                found[entry.name] = entry.read_bytes()
        remove(scratch)
    else:
        data = read_beneath(workspace, f"{rel}/home/.config/opencode/opencode.json", SMALL)
        if data is not None:
            found["opencode.json"] = data
    for name, data in found.items():
        _write(config, name, redact_mcp_secrets(data.decode("utf-8", "replace"), context.get("mcp_config")))
    return left


def publish(env: Mapping[str, str], *, set_output: Callable[[str, str], None] | None = None) -> int:
    """The Publish stage. Returns the step's exit code."""
    def output(name: str, value: Any) -> None:
        (set_output or actions.set_output)(name, value if isinstance(value, str) else "" if value is None else str(value))

    # Inputs given as a file path are not read again: those files sit in the working tree the
    # agent just had. The schema is the one Prepare parsed.
    inputs = read_inputs(env, files=False)
    for secret in (inputs["github_token"], inputs["skills_token"]):
        actions.mask(secret)
    trusted_env = env.get("GH_AUTO_TRUSTED_DIR", "")
    trusted = Path(trusted_env) if trusted_env else None
    context = _json(read_regular(trusted / "context.json", MEDIUM)) if trusted else None
    if not isinstance(context, dict):
        context = {"run": False, "mode": "skip"}
    output("mode", context.get("mode") or "skip")
    output("harness", inputs["harness"])
    output("model", inputs["model"])
    if not context.get("run") or trusted is None:
        output("conclusion", "skipped")
        return 0
    try:
        return _publish(env=env, inputs=inputs, context=context, trusted=trusted, output=output)
    finally:
        # The sandbox directory goes: a later step of the job never takes it for part of the checkout.
        sandbox = context.get("sandbox_dir")
        if sandbox and os.path.dirname(sandbox) == context.get("workspace"):
            remove(sandbox)


def _publish(*, env: Mapping[str, str], inputs: dict[str, Any], context: dict[str, Any], trusted: Path,
             output: Callable[[str, Any], None]) -> int:
    ctx = context["ctx"]
    workspace = os.path.realpath(context["workspace"])
    if os.path.commonpath([workspace, os.path.realpath(trusted)]) == workspace:
        raise ValueError("the trusted directory is inside the workspace")
    # (no program the agent could have planted in the workspace is looked up through PATH)
    set_untrusted_dirs([context["workspace"]])
    report_dir = trusted / "report"
    left = copy_from_sandbox(context, trusted)
    if left:
        info(f"Left out of what was copied from the sandbox (not a regular file, or over the limits): {', '.join(left[:20])}")
    copy = trusted / "from-sandbox"
    loop = context.get("loop") or {}
    run = normalize_run(_json(read_regular(copy / "run.json", SMALL)), loop_until=loop.get("until") or "")
    github = GitHub(inputs["github_token"], api_url=ctx.get("api_url") or "https://api.github.com", graphql_url=ctx.get("graphql_url"))
    harness, model = inputs["harness"], inputs["model"]
    schema = context.get("json_schema")

    # git first: the private git directory compares the working tree; then the checkout's git
    # configuration and hooks are put back as they were before the run.
    branch = None
    commit_error: Exception | None = None
    try:
        branch = commit_changes(github=github, inputs=inputs, context=context, report_dir=report_dir)["branch"]
    except Exception as err:  # noqa: BLE001
        commit_error = err
    finally:
        if context.get("git_snapshot"):
            try:
                undone = restore_git(context["git_snapshot"])
                if undone:
                    info(f"Put back what the agent changed in the checkout's git directory: {', '.join(undone[:20])}")
            except Exception as err:  # noqa: BLE001
                warning(f"Could not restore the checkout's git configuration: {err}. Do not run git in this checkout in later steps.")

    status = run["status"] if run else "error"
    collected = collect(copy)
    findings, inline, structured = collected["findings"], collected["inline"], collected["structured"]
    progress = collected["progress"] if isinstance(collected["progress"], str) else js_string(collected["progress"])
    errors: list[str] = []
    if not run:
        errors.append("The harness did not run (the run step failed before writing its result).")
    elif status != "success":
        errors.append(run["killed_reason"] or (run["errors"][-1] if run["errors"] else None) or f"{harness} {status}")
    # loop mode: done means the completion check passed or, without one, that the agent declared
    # the task complete. Running out of iterations is not done.
    loop_failed = bool(run and status == "success" and (run["loop_result"] != "passed" if run["loop_until"] else run["loop_result"] == "exhausted"))
    if loop_failed:
        n = len(run["iterations"])
        errors.append(f"The completion check `{run['loop_until']}` still fails after {n} iteration(s) (max_iterations)." if run["loop_until"]
                      else f"The agent did not call task_complete within {n} iteration(s) (max_iterations): the task is not declared done.")

    structured_errors: list[str] = []
    if schema:
        structured_errors = ["the agent did not call submit_structured_output"] if not structured else validate(schema, structured)
        if structured_errors:
            errors.append(f"Structured output invalid: {'; '.join(structured_errors[:5])}")

    if commit_error:
        errors.append(f"Could not commit the changes: {commit_error}")
        warning(f"Could not commit the changes: {commit_error}")

    # open_pr
    pull = None
    if context.get("open_pr") and branch and branch.get("created") and not ctx.get("is_pr"):
        try:
            pull = open_pull_request(github=github, context=context, branch=branch, final_text=run["final_text"] if run else None,
                                     harness=harness, model=model)
            branch["pull_url"], branch["pull_number"] = pull["url"], pull["number"]
        except Exception as err:  # noqa: BLE001
            hint = (' Enable Settings → Actions → General → "Allow GitHub Actions to create and approve pull requests", or pass a GitHub App token as github_token. The changes are on the branch; use the Create-PR link.'
                    if "not permitted to create" in str(err).lower() else "")
            warning(f"Could not open the pull request: {err}.{hint}")

    # conversation: uploaded by the step after this one, from the trusted copy, under the pull
    # request when one was opened
    session_artifact = ""
    session = trusted / "session"
    thread = (context.get("session") or {}).get("thread")
    meta_file = session / "meta.json"
    if thread and meta_file.is_file() and not meta_file.is_symlink():
        # Remember the branch of an issue conversation, so the next turn continues on it.
        if branch and branch.get("name") and not ctx.get("is_pr") and not pull:
            meta = _json(read_regular(meta_file, SMALL))
            _write(session, "meta.json", _dump({**(meta if isinstance(meta, dict) else {}), "branch": branch["name"]}))
        session_artifact = session_artifact_name(context.get("harness") or harness, f"pr-{pull['number']}" if pull else thread)

    # review
    review = post_review(github=github, context=context, inline=inline, diff_dir=trusted)

    # reports on disk (uploaded as the artifact)
    pr = context.get("pr") or {}
    blob_url = f"{ctx.get('server_url')}/{ctx.get('owner')}/{ctx.get('repo')}/blob/{(branch or {}).get('sha') or pr.get('head_sha') or ctx.get('sha')}"
    _write(report_dir, "findings.json", _dump(findings))
    if structured:
        _write(report_dir, "structured_output.json", _dump(structured))
    _write(report_dir, "final.md", run["final_text"] if run else "")
    sarif_file = ""
    if inputs["sarif"]:
        sarif_file = str(_write(report_dir, "results.sarif", _dump(to_sarif(findings, harness=harness, version=context.get("version")))))

    # annotations
    if inputs["annotations"]:
        for f in findings[:50]:
            kind = {"error": actions.error, "warning": actions.warning}.get(f["severity"], actions.notice)
            kind(f["message"], {"file": f["file"] or None, "line": f["line"], "endLine": f["end_line"],
                                "title": f["title"] or f["rule"] or "harness"})

    # comment
    error_text = "\n".join(errors)
    if context.get("tracking_comment_id"):
        body = final_body(sticky=context.get("sticky"), harness=harness, model=model, run_url=ctx.get("run_url"), run=run,
                          status="error" if errors and status == "success" else status,
                          final_text=run["final_text"] if run else None, progress=progress, branch=branch, findings=findings,
                          outside_diff=review["outside"], blob_url=blob_url, error_text=error_text, review=review["posted"])
        try:
            github.patch(f"/repos/{ctx['owner']}/{ctx['repo']}/issues/comments/{context['tracking_comment_id']}", {"body": body})
        except Exception as err:  # noqa: BLE001
            warning(f"Could not update the comment: {err}")

    # job summary (the log is only read for display_report: it can be tens of megabytes)
    summary = summary_markdown(harness=harness, version=context.get("version"), model=model, mode=context.get("mode"),
                               status=status, run=run, final_text=run["final_text"] if run else None, findings=findings,
                               branch=branch, structured=structured,
                               transcript=transcript_markdown(read_events(report_dir / "execution.jsonl")) if inputs["display_report"] else "",
                               error_text=error_text, blob_url=blob_url)
    actions.summary(summary, dict(env))
    _write(report_dir, "summary.md", summary)

    # outputs
    # (changes that could not be committed are a failed run too: they reached nobody)
    agent_failed = status != "success" or bool(structured_errors) or loop_failed or commit_error is not None
    output("conclusion", "failure" if agent_failed else "success")
    output("pr_number", str(pull["number"]) if pull else "")
    output("pr_url", pull["url"] if pull else "")
    output("iterations", str(len(run["iterations"]) if run else 0))
    output("resumed", "true" if run and run["resumed"] else "false")
    output("session_artifact", session_artifact)
    output("session_dir", str(session) if session_artifact else "")
    output("execution_file", str(report_dir / "execution.jsonl"))
    output("report_dir", str(report_dir))
    output("branch_name", (branch or {}).get("name") or "")
    output("session_id", run["session_id"] if run else "")
    output("structured_output", json.dumps(structured, ensure_ascii=False, separators=(",", ":")) if structured and not structured_errors else "")
    output("cost_usd", "")
    output("findings_count", str(len(findings)))
    output("sarif_file", sarif_file)

    # gate
    exit_code = 0
    blocking = fails_gate(findings, inputs["fail_on"])
    if blocking:
        actions.error(f'{len(blocking)} finding(s) at or above "{inputs["fail_on"]}" (fail_on).')
        exit_code = 1
    if agent_failed:
        message = f"The agent run did not succeed: {error_text or status}"
        if inputs["on_agent_error"] == "fail":
            actions.error(message)
            exit_code = 1
        else:
            warning(f"{message} (on_agent_error: warn)")
    return exit_code


def main() -> int:
    try:
        return publish(dict(os.environ))
    except Exception as err:  # noqa: BLE001  # one line, never a traceback with the agent's data
        actions.error(" ".join(str(err).split())[:2000] or type(err).__name__)
        return 1


if __name__ == "__main__":
    sys.exit(main())
