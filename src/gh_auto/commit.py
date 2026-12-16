"""Commit the agent's changes, open the pull request, post the review.

Ported from harness-action (src/stages/publish.mjs: ``branchNameFor``,
``commitChanges``, ``splitWorkflowChanges``, ``openPullRequest``,
``splitInlineComments``, ``postReview``). Runs on the runner with the token, in
the Publish stage. The working tree, ``pr.diff`` read from the state directory
and every inline comment are untrusted data (ADR 0004).

Keys are snake_case. ``context`` is what Prepare recorded in the trusted
directory: ``ctx`` (``owner``, ``repo``, ``number``, ``is_pr``, ``actor``,
``actor_id``, ``run_url``, ``server_url``, ``default_branch``, ``title``, ``sha``),
``commit_mode``, ``pr`` (``number``, ``head_ref``, ``head_sha``), ``repo_root``,
``git_dir``, ``base_head``, ``branch_name``, ``target_branch``, ``harness``,
``model``, ``request``, and optionally ``exclude`` (directories of the root that
are never changes, such as the sandbox state directory). ``inputs``:
``trigger_phrases``, ``branch_prefix``, ``branch_name_template``, ``base_branch``.
"""

from __future__ import annotations

import os
import re
import secrets
import sys
import urllib.parse
from datetime import datetime, timezone
from typing import Any

from .contract import _js_number, _js_string, _js_truthy, read_regular
from .git import commentable_lines, commit_via_api, create_branch, tree_changes, write_report_file
from .render import _truncate

_DIFF_LIMIT = 64 * 1024 * 1024


# -- workflow commands (src/core/action.mjs) ------------------------------------------------------

def _escape_data(text: object) -> str:
    return str(text).replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _command(kind: str, message: object) -> None:
    sys.stdout.write(f"::{kind}::{_escape_data(message)}\n")
    sys.stdout.flush()


def info(message: str) -> None:
    # (one line: nothing in a message can start a workflow command)
    sys.stdout.write(re.sub(r"[\r\n]", " ", str(message)) + "\n")
    sys.stdout.flush()


def notice(message: str) -> None:
    _command("notice", message)


def warning(message: str) -> None:
    _command("warning", message)


# -- helpers --------------------------------------------------------------------------------------

def _js_escape_re(text: str) -> str:
    return re.sub(r"[.*+?^${}()|\[\]\\]", lambda m: "\\" + m.group(0), text)


def strip_triggers(text: object, phrases: Any) -> str:
    """``text`` without any trigger phrase (src/modes.mjs ``stripTriggers``)."""
    flat = phrases if isinstance(phrases, list) else [phrases]
    listed = sorted((p for p in flat if p), key=len, reverse=True)
    text = str(text)
    if not listed:
        return text
    pattern = re.compile(rf"(?<![\w-])(?:{'|'.join(_js_escape_re(p) for p in listed)})(?![\w-])", re.I | re.ASCII)
    return pattern.sub("", text)


def _encode_uri_component(text: str) -> str:
    return urllib.parse.quote(text, safe="-_.!~*'()")


def _js_one_line(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _short(text: str, limit: int) -> str:
    """Upstream's ``truncate(…).replace(/… \\(.*$/, '…')``."""
    return re.sub(r"… \(.*$", "…", _truncate(text, limit), flags=re.S)


def branch_name_for(*, template: str | None, prefix: str, ctx: dict[str, Any], now: datetime | None = None) -> str:
    now = now or datetime.now(timezone.utc)
    stamp = now.astimezone(timezone.utc).strftime("%Y%m%d-%H%M")
    number = ctx.get("number")
    kind = "pr" if ctx.get("is_pr") else "issue" if number else "run"
    title = ctx.get("title") or ""
    variables = {
        "prefix": prefix,
        "entityType": kind,
        "entityNumber": "" if number is None else number,
        "timestamp": stamp,
        "sha": (ctx.get("sha") or "")[:7],
        "description": re.sub(r"^-|-$", "", re.sub(r"[^a-z0-9]+", "-", title.lower()))[:40],
    }
    if template:
        name = re.sub(r"\{\{\s*(\w+)\s*\}\}",
                      lambda m: "" if variables.get(m.group(1)) is None else str(variables[m.group(1)]),
                      template, flags=re.ASCII)
    else:
        name = f"{prefix}{kind}{f'-{number}' if number else ''}-{stamp}"
    name = re.sub(r"[^A-Za-z0-9._/-]+", "-", name)
    name = re.sub(r"/{2,}", "/", name)
    return re.sub(r"^[-/]+|[-/.]+$", "", name)


_WORKFLOW_FILE = re.compile(r"^\.github/workflows/")


def split_workflow_changes(changes: dict[str, Any]) -> dict[str, Any]:
    """Workflow files apart: GitHub refuses them to the job token."""
    workflows = [p for p in [*changes["additions"], *changes["deletions"]] if _WORKFLOW_FILE.search(p)]
    return {
        "workflows": workflows,
        "kept": {
            "additions": [p for p in changes["additions"] if not _WORKFLOW_FILE.search(p)],
            "deletions": [p for p in changes["deletions"] if not _WORKFLOW_FILE.search(p)],
            "any": True,
        },
    }


def commit_changes(*, github: Any, inputs: dict[str, Any], context: dict[str, Any],
                   report_dir: str | os.PathLike[str]) -> dict[str, Any]:
    """Commit what the agent changed, through the API. Returns ``{"branch": …}`` (None when
    nothing was committed) and ``"patch": True`` when only ``changes.patch`` was written.

    The root and the private git directory are the ones Prepare recorded: the checkout's `.git`
    is never asked (the agent could have rewritten it)."""
    ctx = context["ctx"]
    commit_mode = context.get("commit_mode")
    pr = context.get("pr") or {}
    root, git_dir = context.get("repo_root"), context.get("git_dir")
    if not root or not git_dir:
        return {"branch": None}
    # Compared with the commit the run started from: an agent that committed locally (it is told
    # not to) still gets its work published.
    changes = tree_changes(root, context.get("base_head") or "HEAD", git_dir=git_dir,
                           exclude=context.get("exclude") or ())
    if not changes["any"]:
        return {"branch": None}
    write_report_file(report_dir, "changes.patch", changes["patch"])
    info(f"Working tree: {len(changes['additions'])} file(s) added/modified, {len(changes['deletions'])} deleted.")
    if commit_mode == "none":
        count = len(changes["additions"]) + len(changes["deletions"]) + len(changes["skipped"]) + len(changes["lfs"])
        notice(f"The agent changed {count} file(s); commit_mode is none, so they are only saved as changes.patch in the artifact.")
        return {"branch": None, "patch": True}
    skipped, lfs, executable = changes["skipped"], changes["lfs"], changes["executable"]
    if skipped:
        warning(f"Not committed ({len(skipped)}): {', '.join(skipped)}. Symbolic links and nested repositories cannot be committed through the API; they are in changes.patch.")
    if lfs:
        warning(f"Not committed ({len(lfs)}): {', '.join(lfs)}. These files are tracked by Git LFS; the API would commit their content instead of an LFS pointer. They are in changes.patch.")
    if executable:
        warning(f"Committed without the executable bit ({len(executable)}): {', '.join(executable)}. The API creates every new file as 100644; restore it with `git update-index --chmod=+x`.")
    if not changes["additions"] and not changes["deletions"]:
        return {"branch": None, "patch": True}
    request = _js_one_line(strip_triggers(str(context.get("request") or ""), inputs.get("trigger_phrases") or []))
    headline = _short(f"{context.get('harness')}: {request or 'apply changes'}", 72)
    coauthor = (f"\n\nCo-authored-by: {ctx.get('actor')} <{ctx['actor_id']}+{ctx.get('actor')}@users.noreply.github.com>"
                if ctx.get("actor_id") else "")
    number = ctx.get("number")
    body = f"Requested by @{ctx.get('actor')}{f' in #{number}' if number else ''}.\nRun: {ctx.get('run_url')}{coauthor}"
    owner, repo = ctx["owner"], ctx["repo"]
    created = False
    if commit_mode == "pr-branch":
        branch = pr.get("head_ref")
    elif commit_mode == "continue-branch":
        branch = context.get("target_branch")  # the branch an earlier turn of this conversation created
    else:
        branch = branch_name_for(template=inputs.get("branch_name_template"), prefix=inputs.get("branch_prefix") or "harness/", ctx=ctx)
        try:
            create_branch(github=github, owner=owner, repo=repo, branch=branch, sha=context["base_head"])
        except Exception as err:
            # The name is only unique to the minute (or whatever the template says): a second
            # run in the same minute must not lose its commit over it.
            if getattr(err, "status", None) != 422 or not re.search(r"already exists", str(err), re.I):
                raise
            branch = f"{branch}-{secrets.token_hex(2)}"
            create_branch(github=github, owner=owner, repo=repo, branch=branch, sha=context["base_head"])
        created = True
    commit_args = {"github": github, "owner": owner, "repo": repo, "branch": branch,
                   "expected_head_oid": context.get("base_head"), "cwd": root, "headline": headline}
    left_out: list[str] = []
    try:
        try:
            commit = commit_via_api(**commit_args, changes=changes, body=body)
        except Exception as err:
            # The job token can never change workflow files ("Resource not accessible by
            # integration"): commit the rest, keep those in changes.patch.
            split = split_workflow_changes(changes)
            kept, workflows = split["kept"], split["workflows"]
            if not workflows or not re.search(r"not accessible|workflow", str(err), re.I):
                raise
            if not kept["additions"] and not kept["deletions"]:
                raise RuntimeError(f"{err}. The agent only changed workflow files ({', '.join(workflows)}), which the job token cannot commit: they are in changes.patch. Use a GitHub App token with the \"workflows\" permission as github_token to let it change workflows.") from None
            commit = commit_via_api(**commit_args, changes=kept,
                                    body=f"{body}\n\nLeft out (workflow files need a token with the workflows permission): {', '.join(workflows)}")
            left_out = workflows
            warning(f"Left {len(workflows)} workflow file(s) out of the commit: {', '.join(workflows)}. The job token cannot change .github/workflows; they are in changes.patch. Pass a GitHub App token with the \"workflows\" permission as github_token to commit them.")
    except Exception:
        # Never leave behind an empty branch the action just created.
        if created:
            try:
                github.request("DELETE", f"/repos/{owner}/{repo}/git/refs/heads/{branch}")
            except Exception:  # noqa: BLE001
                pass
        raise
    info(f"Committed {commit['oid'][:7]} to {branch} (signed by GitHub).")
    repo_url = f"{ctx.get('server_url')}/{owner}/{repo}"
    continued = commit_mode == "continue-branch"
    # (a detached checkout has no branch: `git rev-parse --abbrev-ref HEAD` answers "HEAD")
    checked_out = "" if context.get("branch_name") == "HEAD" else context.get("branch_name")
    base_branch = inputs.get("base_branch") or (ctx.get("default_branch") if continued else checked_out) or ctx.get("default_branch")
    pr_url = None
    if (created or continued) and not ctx.get("is_pr"):
        title = _truncate(ctx.get("title") or headline, 120)
        description = f"{f'Closes #{number}' + chr(10) + chr(10) if number else ''}Generated by {context.get('harness')} ({context.get('model')}) — {ctx.get('run_url')}"
        pr_url = (f"{repo_url}/compare/{_encode_uri_component(str(base_branch))}...{_encode_uri_component(branch)}"
                  f"?quick_pull=1&title={_encode_uri_component(title)}&body={_encode_uri_component(description)}")
    return {"branch": {
        "name": branch, "created": created, "url": f"{repo_url}/tree/{_encode_uri_component(branch)}",
        "commit_url": commit.get("url"), "pr_url": pr_url, "sha": commit["oid"], "base": base_branch,
        "headline": headline, "left_out": left_out, "skipped": skipped, "lfs": lfs, "executable": executable,
    }}


def open_pull_request(*, github: Any, context: dict[str, Any], branch: dict[str, Any], final_text: str | None,
                      harness: str, model: str) -> dict[str, Any]:
    """open_pr: turn the new branch into a pull request whose description is the agent's reply."""
    ctx = context["ctx"]
    title = _short(ctx.get("title") or re.sub(rf"^{re.escape(harness)}: ", "", branch["headline"]), 120)
    number = ctx.get("number")
    lines = [
        (final_text or "").strip() or "_The agent did not produce a final message._",
        "",
        f"Closes #{number}" if number and not ctx.get("is_pr") else "",
        "",
        f"<sub>Opened by **{harness}** · `{model}` · [job run]({ctx.get('run_url')}). Mention the trigger phrase in this pull request to continue the conversation.</sub>",
    ]
    body = "\n".join(line for i, line in enumerate(lines) if line != "" or (lines[i - 1] if i else None) != "")
    pr = github.post(f"/repos/{ctx['owner']}/{ctx['repo']}/pulls",
                     {"title": title, "head": branch["name"], "base": branch["base"], "body": body, "maintainer_can_modify": True})
    info(f"Opened pull request #{pr['number']}: {pr['html_url']}")
    return {"number": pr["number"], "url": pr["html_url"]}


def split_inline_comments(inline: list[dict[str, Any]], lines: dict[str, set[int]]) -> dict[str, list[dict[str, Any]]]:
    """Review comments GitHub will accept (on a line of the diff) apart from the others."""
    inside: list[dict[str, Any]] = []
    outside: list[dict[str, Any]] = []
    for raw in inline:
        comment = {**raw, "path": re.sub(r"^\./", "", _js_string(raw.get("path")))}  # `./a.js` is `a.js` in the diff
        known = lines.get(comment["path"])
        start = comment.get("start_line")
        ok = known is not None and _js_number(comment.get("line")) in known \
            and (not _js_truthy(start) or _js_number(start) in known)
        (inside if ok else outside).append(comment)
    return {"inside": inside, "outside": outside}


def post_review(*, github: Any, context: dict[str, Any], inline: list[dict[str, Any]],
                state_dir: str | os.PathLike[str]) -> dict[str, Any]:
    """Post the inline comments that fall on the diff as one review; the others come back in
    ``outside`` for the reply."""
    ctx, pr = context["ctx"], context.get("pr")
    if not pr or not inline:
        return {"posted": 0, "outside": []}
    diff = read_regular(os.path.join(state_dir, "pr.diff"), _DIFF_LIMIT) or ""
    split = split_inline_comments(inline, commentable_lines(diff))
    inside, outside = split["inside"], split["outside"]
    if not inside:
        return {"posted": 0, "outside": outside}
    comments = []
    for c in inside:
        comment = {"path": c["path"], "line": _as_int(c.get("line")), "side": "RIGHT", "body": c.get("body")}
        start = c.get("start_line")
        if _js_truthy(start) and _js_number(start) < _js_number(c.get("line")):
            comment.update({"start_line": _as_int(start), "start_side": "RIGHT"})
        comments.append(comment)
    try:
        github.post(f"/repos/{ctx['owner']}/{ctx['repo']}/pulls/{pr['number']}/reviews",
                    {"commit_id": pr.get("head_sha"), "event": "COMMENT", "body": "", "comments": comments})
        return {"posted": len(comments), "outside": outside}
    except Exception as err:  # noqa: BLE001
        warning(f"Could not post the review ({err}); the comments are listed in the reply instead.")
        return {"posted": 0, "outside": [*inside, *outside]}


def _as_int(value: Any) -> Any:
    number = _js_number(value)
    return int(number) if isinstance(number, float) and number.is_integer() else number
