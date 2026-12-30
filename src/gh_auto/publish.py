"""The Publish stage: replay the outbox, commit, comment, report, gate.

Usage (on the runner, through ``bin/gh-auto-publish``)::

    GH_AUTO_TRUSTED_DIR=DIR gh-auto-publish

Ported from harness-action (src/stages/publish.mjs). Runs on the runner after the
agent, with the GitHub token. Its instructions come only from the trusted directory
Prepare wrote (``context.json``, ``plan.json``, ``pr.diff``, the schema it parsed,
the private git directory); ADR 0004.

What the sandbox wrote (``outbox.jsonl``, ``run.json``, ``structured_output.json``,
``report/``, the conversation, the harness configuration) is data: it is copied into
``trusted/from-sandbox/`` (and ``trusted/report/``, ``trusted/session/``) with size
limits, regular files only, never through a symbolic link, then parsed from there.
``run.json`` is a claim: it is shown and decides the run's conclusion as upstream's
does. A failed run commits nothing (unless ``commit_on_agent_error``), but a claimed
success earns nothing else: never what is committed, where, nor which files are read
or written.

Publish compares the working tree through the private git directory, commits through
the API, restores the checkout's git configuration and hooks as Prepare saved them,
writes its reports (summary, findings, SARIF, ``changes.patch``) under
``trusted/report/`` and the conversation under ``trusted/session/``, and removes the
sandbox directory from the workspace.

The repository root is the directory Prepare recorded (device and inode), opened
without following a link; git and every read of the working tree go through that
open directory. If the agent replaced it or the workspace, nothing is compared,
committed or restored there and the step fails whatever ``on_agent_error`` says: a
``.git`` planted at that path stays armed for later steps.

Whatever the sandbox left, every step output is written (through ``GITHUB_OUTPUT``,
so that no value set another way stands), the tracking comment is updated and
``conclusion`` is set, from a ``finally``; each of these, and the removal of the
sandbox directory, on its own, so that one failing does not skip the others.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import actions
from .actions import info, safe_text, warning
from .commit import commit_changes, open_pull_request, post_review
from .contract import collect, fails_gate, read_regular, validate
from .git import restore_git, set_untrusted_dirs
from .github_api import GitHub
from .inputs import read_inputs, session_artifact_name
from .jscompat import js_string, no_surrogates, truncate
from .prepare import redact_mcp_secrets
from .render import TRACKING_MARKER, final_body, summary_markdown, to_sarif, transcript_markdown
from .run import is_session_id
from .safefs import Budget, copy_beneath, open_dir, read_beneath, remove, write_new

# What is copied out of the sandbox, at most.
SMALL = 1 << 20
MEDIUM = 16 << 20
LOG = 64 << 20
RUN_JSON = 32 << 20  # 2,000,000 characters of final text, each at most 12 bytes as JSON, and the rest
SESSION_FILE = 256 << 20
SESSION_TOTAL = 512 << 20
STATUSES = ("success", "error", "timeout", "max_steps")
LOOP_RESULTS = ("single", "passed", "complete", "exhausted", "stopped")
# Every output of the step, with its value when Publish does not set it.
OUTPUTS = {
    "mode": "skip", "harness": "", "model": "", "conclusion": "failure", "pr_number": "", "pr_url": "", "iterations": "0",
    "resumed": "false", "session_artifact": "", "session_dir": "", "execution_file": "", "report_dir": "", "branch_name": "",
    "session_id": "", "structured_output": "", "cost_usd": "", "findings_count": "0", "sarif_file": "",
}


def _json(text: str | bytes | None) -> Any:
    """The JSON value, lone surrogates replaced; None when it is not JSON."""
    if text is None:
        return None
    try:
        return no_surrogates(json.loads(text, parse_constant=lambda c: None))
    except (ValueError, UnicodeDecodeError, RecursionError):
        return None


def _write(directory: Path, name: str, data: str | bytes) -> Path:
    path = directory / name
    remove(path)
    write_new(path, data.encode("utf-8", "replace") if isinstance(data, str) else data, 0o644)
    return path


def _dump(value: Any) -> str:
    return json.dumps(value, indent=2, ensure_ascii=False)


def _count(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value or value in (float("inf"), float("-inf")):
        return 0
    return max(0, int(value))


def normalize_run(raw: Any, *, loop_until: str) -> dict[str, Any] | None:
    """``run.json`` rebuilt field by field: whatever the sandbox wrote, the result has the shape
    and sizes of a real one. ``loop_until`` is the trusted one, from the plan."""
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
    """The normalised events of the run; a line cut short (a cancelled run) is skipped."""
    events = []
    for line in (read_regular(file, LOG) or "").split("\n"):
        value = _json(line) if line else None
        if isinstance(value, dict):
            events.append(value)
    return events


def copy_from_sandbox(context: Mapping[str, Any], trusted: Path) -> list[str]:
    """Copy what Publish needs of the sandbox into the trusted directory; returns what was left out."""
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
    for name, limit in (("outbox.jsonl", MEDIUM), ("run.json", RUN_JSON), ("structured_output.json", MEDIUM)):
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
    # The generated harness configuration for the report, MCP secrets redacted.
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


def open_repo_root(context: Mapping[str, Any]) -> int | None:
    """An fd on the repository root Prepare recorded, or None when it is not that directory any
    more. Workspace and root are opened without following a link; each must have the device and
    inode Prepare recorded."""
    workspace, root = context.get("workspace"), context.get("repo_root")
    workspace_id, root_id = context.get("workspace_id"), context.get("repo_root_id")
    if not (isinstance(workspace, str) and isinstance(root, str) and workspace_id and root_id):
        return None
    ws_fd = open_dir(workspace, workspace_id)
    if ws_fd is None:
        return None
    try:
        rel = os.path.relpath(root, workspace)
        if rel == ".." or rel.startswith("../") or os.path.isabs(rel):
            return open_dir(root, root_id)  # (above the workspace: the agent cannot write there)
        return open_dir(rel, root_id, beneath=ws_fd)
    finally:
        os.close(ws_fd)


def workspace_replaced(context: Mapping[str, Any]) -> bool:
    """Is the workspace no longer the directory Prepare recorded (device and inode), or reached through a link?"""
    workspace, workspace_id = context.get("workspace"), context.get("workspace_id")
    if not (isinstance(workspace, str) and workspace_id):
        return False
    fd = open_dir(workspace, workspace_id)
    if fd is None:
        return True
    os.close(fd)
    return False


def judge_run(*, run: Mapping[str, Any] | None, structured: Any, schema: Any, harness: str) -> dict[str, Any]:
    """Did the run do what was asked? ``errors`` says why not, for the reader; ``failed`` is what
    the ``conclusion`` output reports."""
    status = run["status"] if run else "error"
    errors: list[str] = []
    if not run:
        errors.append("The harness did not run (the run step failed before writing its result).")
    elif status != "success":
        errors.append(run["killed_reason"] or (run["errors"][-1] if run["errors"] else None) or f"{harness} {status}")
    # loop mode: done = the completion check passed or, without one, the agent declared the task complete.
    loop_failed = bool(run and status == "success" and (run["loop_result"] != "passed" if run["loop_until"] else run["loop_result"] == "exhausted"))
    if run and loop_failed:
        n = len(run["iterations"])
        errors.append(f"The completion check `{run['loop_until']}` still fails after {n} iteration(s) (max_iterations)." if run["loop_until"]
                      else f"The agent did not call task_complete within {n} iteration(s) (max_iterations): the task is not declared done.")
    structured_errors: list[str] = []
    if schema:
        structured_errors = ["the agent did not call submit_structured_output"] if structured is None else validate(schema, structured)
        if structured_errors:
            errors.append(f"Structured output invalid: {'; '.join(structured_errors[:5])}")
    return {"status": status, "errors": errors, "structured_errors": structured_errors,
            "failed": status != "success" or loop_failed or bool(structured_errors)}


def session_meta(*, context: Mapping[str, Any], sandbox_meta: Any, run: Mapping[str, Any] | None, branch: str) -> dict[str, Any]:
    """``meta.json`` of the conversation: every field comes from the trusted context, except
    the harness's session id from the sandbox's file, when it is one."""
    session = context.get("session") or {}
    claimed = sandbox_meta.get("sessionId") if isinstance(sandbox_meta, dict) else None
    session_id = claimed if is_session_id(claimed) else (run or {}).get("session_id") or ""
    turns = session.get("turns") if isinstance(session.get("turns"), int) and not isinstance(session.get("turns"), bool) else 0
    meta = {"harness": context.get("harness") or "", "thread": session.get("thread") or "", "sessionId": session_id,
            "turns": max(0, min(turns, 1_000_000)) + 1,
            "updatedAt": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    if branch:
        meta["branch"] = branch
    return meta


def publish(env: Mapping[str, str], *, set_output: Callable[[str, str], None] | None = None) -> int:
    """The Publish stage. Returns the step's exit code."""
    outputs = dict(OUTPUTS)

    def write_outputs() -> None:
        # Each on its own: one failing does not keep the others from being written.
        for name, value in outputs.items():
            try:
                (set_output or actions.set_output)(name, safe_text(value if isinstance(value, str) else "" if value is None else str(value)))
            except Exception as err:  # noqa: BLE001
                with contextlib.suppress(Exception):
                    warning(f"Could not write the output {name}: {err}")

    # Inputs given as a file path are not read again: those files sit in the agent's working tree.
    try:
        inputs = read_inputs(env, files=False)
    except BaseException:
        write_outputs()
        raise
    for secret in (inputs["github_token"], inputs["skills_token"]):
        actions.mask(secret)
    trusted_env = env.get("GH_AUTO_TRUSTED_DIR", "")
    trusted = Path(trusted_env) if trusted_env else None
    context = _json(read_regular(trusted / "context.json", MEDIUM)) if trusted else None
    # Prepare writes the context of every event it handles, skipped ones too: none means it failed.
    prepared = isinstance(context, dict)
    if not prepared:
        context = {"run": False, "mode": "skip"}
        warning("Prepare did not finish (no context): nothing to publish.")
    outputs.update(mode=context.get("mode") or "skip", harness=inputs["harness"], model=inputs["model"])
    if not context.get("run") or trusted is None:
        outputs["conclusion"] = "skipped" if prepared else "failure"
        write_outputs()
        return 0
    state: dict[str, Any] = {"commented": False, "workspace_replaced": False}
    failed: BaseException | None = None
    try:
        return _publish(env=env, inputs=inputs, context=context, trusted=trusted, outputs=outputs, state=state)
    except BaseException as err:
        outputs["conclusion"] = "failure"
        failed = err
        raise
    finally:
        # Three independent steps: one failing does not skip the others.
        write_outputs()
        try:
            ctx = context.get("ctx") or {}
            if failed is not None and context.get("tracking_comment_id") and not state["commented"]:
                GitHub(inputs["github_token"], api_url=ctx.get("api_url") or "https://api.github.com").patch(
                    f"/repos/{ctx['owner']}/{ctx['repo']}/issues/comments/{context['tracking_comment_id']}",
                    {"body": safe_text(f"{TRACKING_MARKER}\n{context.get('sticky') or ''}\n❌ **{inputs['harness']}** could not publish its result · "
                                       f"[View job run]({ctx.get('run_url')})\n\n> {truncate(' '.join(str(failed).split()), 1000)}")})
        except Exception:  # noqa: BLE001
            pass
        try:
            # Removed so a later step never takes it for part of the checkout; not when the
            # workspace itself was replaced (its path leads elsewhere).
            sandbox = context.get("sandbox_dir")
            if sandbox and os.path.dirname(sandbox) == context.get("workspace") and not state["workspace_replaced"] \
                    and not workspace_replaced(context):
                remove(sandbox)
        except Exception as err:  # noqa: BLE001
            with contextlib.suppress(Exception):
                warning(f"Could not remove the sandbox directory: {err}")


def _publish(*, env: Mapping[str, str], inputs: dict[str, Any], context: dict[str, Any], trusted: Path,
             outputs: dict[str, str], state: dict[str, Any]) -> int:
    def output(name: str, value: Any) -> None:
        outputs[name] = value if isinstance(value, str) else "" if value is None else str(value)

    ctx = context["ctx"]
    workspace = os.path.realpath(context["workspace"])
    if os.path.commonpath([workspace, os.path.realpath(trusted)]) == workspace:
        raise ValueError("the trusted directory is inside the workspace")
    # (no program planted in the workspace is looked up through PATH)
    set_untrusted_dirs([context["workspace"]])
    report_dir = trusted / "report"
    left = copy_from_sandbox(context, trusted)
    if left:
        info(f"Left out of what was copied from the sandbox (not a regular file, or over the limits): {', '.join(left[:20])}")
    copy = trusted / "from-sandbox"
    loop = context.get("loop") or {}
    run = normalize_run(_json(read_regular(copy / "run.json", RUN_JSON)), loop_until=loop.get("until") or "")
    github = GitHub(inputs["github_token"], api_url=ctx.get("api_url") or "https://api.github.com", graphql_url=ctx.get("graphql_url"))
    harness, model = inputs["harness"], inputs["model"]
    schema = context.get("json_schema")

    # git first: compare the working tree (private git directory, root Prepare recorded), then
    # restore the checkout's git configuration and hooks. A replaced root is neither.
    branch = None
    withheld = 0
    commit_error: Exception | None = None
    state["workspace_replaced"] = workspace_replaced(context)
    root_fd = open_repo_root(context) if context.get("repo_root") and context.get("git_dir") and not state["workspace_replaced"] else None
    replaced = state["workspace_replaced"] or (bool(context.get("repo_root") and context.get("git_dir")) and root_fd is None)
    replaced_error = ""
    if replaced:
        what = (f"the workspace {context.get('workspace')}" if state["workspace_replaced"]
                else f"the repository root {context.get('repo_root')}")
        commit_error = RuntimeError(
            f"{what} is not the directory it was before the run (the agent replaced it, "
            "or a link): nothing was compared, committed or put in changes.patch, and its git directory was not restored")
        # (whatever on_agent_error says: a planted .git there, hooks or core.fsmonitor, stays armed)
        replaced_error = (f"{commit_error}. Later steps of this job must not use this checkout: do not run git, "
                          "build or run anything in it.")
        warning(f"Not publishing the changes: {replaced_error}")
    try:
        # (inside the try: whatever the sandbox wrote, the git configuration is restored)
        collected = collect(copy)
        structured = collected["structured"]
        judged = judge_run(run=run, structured=structured, schema=schema, harness=harness)
        if root_fd is not None:
            try:
                done = commit_changes(github=github, inputs=inputs, context=context, report_dir=report_dir, root=root_fd,
                                      failed=judged["failed"] and not inputs["commit_on_agent_error"])
                branch, withheld = done["branch"], done.get("withheld", 0)
            except Exception as err:  # noqa: BLE001
                commit_error = err
    finally:
        if root_fd is not None:
            os.close(root_fd)
        if context.get("git_snapshot") and not replaced:
            try:
                undone = restore_git(context["git_snapshot"])
                if undone:
                    info(f"Put back what the agent changed in the checkout's git directory: {', '.join(undone[:20])}")
            except Exception as err:  # noqa: BLE001
                warning(f"Could not restore the checkout's git configuration: {err}. Do not run git in this checkout in later steps.")

    status, errors, structured_errors = judged["status"], judged["errors"], judged["structured_errors"]
    findings, inline = collected["findings"], collected["inline"]
    progress = collected["progress"] if isinstance(collected["progress"], str) else js_string(collected["progress"])
    if withheld:
        errors.append(f"{withheld} changed file(s) not committed, because the run failed: they are in changes.patch (report artifact). "
                      "`commit_on_agent_error: true` commits them anyway.")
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

    # conversation: uploaded by a later step, from the trusted copy
    session_artifact = ""
    session = trusted / "session"
    thread = (context.get("session") or {}).get("thread")
    meta_file = session / "meta.json"
    if thread and meta_file.is_file() and not meta_file.is_symlink():
        # From the trusted context: the branch this turn committed to, else the one Prepare accepted.
        if pull or ctx.get("is_pr"):
            kept_branch = ""
        elif branch and branch.get("name"):
            kept_branch = branch["name"]
        else:
            kept_branch = (context.get("session") or {}).get("branch") or ""
        _write(session, "meta.json", _dump(session_meta(context=context, sandbox_meta=_json(read_regular(meta_file, SMALL)),
                                                        run=run, branch=kept_branch)))
        session_artifact = session_artifact_name(context.get("harness") or harness, f"pr-{pull['number']}" if pull else thread)

    # review
    review = post_review(github=github, context=context, inline=inline, diff_dir=trusted)

    # reports on disk (uploaded as the artifact)
    pr = context.get("pr") or {}
    blob_url = f"{ctx.get('server_url')}/{ctx.get('owner')}/{ctx.get('repo')}/blob/{(branch or {}).get('sha') or pr.get('head_sha') or ctx.get('sha')}"
    _write(report_dir, "findings.json", _dump(findings))
    if structured is not None:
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
            github.patch(f"/repos/{ctx['owner']}/{ctx['repo']}/issues/comments/{context['tracking_comment_id']}", {"body": safe_text(body)})
        except Exception as err:  # noqa: BLE001
            warning(f"Could not update the comment: {err}")
        state["commented"] = True

    # job summary (the log is read only for display_report: it can be tens of MB)
    summary = summary_markdown(harness=harness, version=context.get("version"), model=model, mode=context.get("mode"),
                               status=status, run=run, final_text=run["final_text"] if run else None, findings=findings,
                               branch=branch, structured=structured,
                               transcript=transcript_markdown(read_events(report_dir / "execution.jsonl")) if inputs["display_report"] else "",
                               error_text=error_text, blob_url=blob_url)
    actions.summary(summary, dict(env))
    _write(report_dir, "summary.md", summary)

    # outputs
    # (changes that could not be committed fail the run: they reached nobody)
    agent_failed = judged["failed"] or commit_error is not None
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
    output("structured_output", json.dumps(structured, ensure_ascii=False, separators=(",", ":")) if structured is not None and not structured_errors else "")
    output("cost_usd", "")
    output("findings_count", str(len(findings)))
    output("sarif_file", sarif_file)

    # gate
    exit_code = 0
    if replaced_error:
        actions.error(replaced_error)
        exit_code = 1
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
