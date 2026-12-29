"""The Prepare stage (and ``resolve``): decide whether to run, gather the context, write the plan.

Usage (on the runner, through ``bin/gh-auto-prepare``)::

    gh-auto-prepare resolve     whether the event is skipped, from the event alone (no API call)
    gh-auto-prepare             the stage itself; holds the GitHub token

Ported from harness-action (src/stages/prepare.mjs, and ``resolve`` from
src/cli.mjs). Runs on the runner, before the agent, with the GitHub token. It
detects the mode, checks access, posts the tracking comment, fetches the thread,
the pull request diff and the CI status to files, installs skills, builds the
prompts, restores the conversation, and writes the plan.

Two state directories (ADR 0004):

``trusted/``
    ``$RUNNER_TEMP/gh-auto/<run>-<attempt>-<random>``, mode 0700, outside the
    workspace and never visible in the sandbox. Holds the authoritative
    ``plan.json``, ``context.json`` (what Publish acts on: among others the device
    and inode of the workspace and of the repository root, and the baseline tree,
    the working tree as it was before the run), the private git directory ``git/``,
    the git snapshot ``git-snapshot/``, the originals of every file given to the
    sandbox, and ``report/`` (Publish's reports).
``sandbox/``
    ``<workspace>/.gh-auto-<random>``, made with an exclusive ``mkdir`` (a
    pull request cannot plant a link at a name it cannot guess). Gets copies of
    ``plan.json``, ``prompt.md``, ``followup.md``, ``thread.md``, ``pr.diff``,
    ``ci.json`` and ``mcp.json``, the agent's ``home/`` (skills installed) and
    ``session/`` (the restored conversation). Excluded from the committed changes.

Prepare refuses to run when the checkout holds persisted credentials (ADR 0004,
item 5), and when ``harness_config`` would redefine the provider, its endpoint or
key, or add MCP servers (ADR 0002).

``plan.json`` (read by run.py inside the sandbox; the trusted copy is the
authority)::

    harness           "pi" | "opencode"
    prefix            where the harness is installed (root-owned, read-only in the sandbox)
    model             the model id the harness asks for (the provider part is AWF's)
    models            every model id of the run (AWF's allowedModels): model, then extra_models
    tools             "read-only" | "edit" | "full"
    allow_bash        shell command patterns allowed at the edit level
    work_dir          the directory the agent works in (inside the workspace)
    home              the agent's HOME (inside the sandbox directory)
    limits            {"max_steps": number, "timeout_minutes": number}
    loop              {"max_iterations": int, "until": shell command or ""}
    session           {"enabled": bool, "dir": directory of the conversation, "thread": key or null}
    extra_args        harness_args, split as a shell would (quotes honoured), never run by a shell
    show_full_output  bool
    mcp_servers       the caller's stdio MCP servers (mcp_config): {name: {command, args, env}}
    harness_config    the harness-native configuration merged on top of the generated one

The run's limits outside the sandbox (AWF's turn cap and container timeout), its
models and allowed domains are step outputs, not read from the sandbox's copy.

Test-only inputs (``test_*``: another provider table, AWF's host access, another
GitHub API, another event) are accepted only when the action is used from the
workspace (``uses: ./``), i.e. by this repository's own end-to-end workflow.
"""

from __future__ import annotations

import concurrent.futures
import datetime
import json
import math
import os
import re
import secrets
import sys
import threading
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import quote

from . import actions, awf
from .actions import info, notice, warning
from .adapters import check_harness_config, permission_profile
from .commit import branch_name_for
from .contract import read_regular, unchecked_keywords
from .git import (
    baseline_tree,
    fetch_and_checkout,
    git,
    head_sha,
    is_repo,
    persisted_credentials,
    private_git_dir,
    repo_root,
    set_untrusted_dirs,
    snapshot_git,
)
from .github_api import GitHub, GitHubError, read_context
from .inputs import (
    effective_tools,
    get_bool,
    get_input,
    loop_settings,
    read_inputs,
    session_artifact_name,
    session_thread,
    split_model,
)
from .jscompat import js_string, no_surrogates, truncate, u16len
from .mcp_server import tool_definitions
from .modes import check_access, detect_mode, intent_for, keep_comment_author, wants_tracking_comment
from .prompt import build_followup_prompt, build_prompt
from .render import TRACKING_MARKER, sticky_marker, working_body
from .safefs import extract_zip, identity, remove, write_new
from .skills import check_skill_available, install_skills

ROOT = Path(__file__).resolve().parents[2]
MAX_DIFF = 2 * 1024 * 1024
SANDBOX_PREFIX = ".gh-auto-"
TEST_INPUTS = ("test_providers_file", "test_host_access", "test_github_api_url", "test_event_name", "test_event_path")


# ---------------------------------------------------------------------------------------------
# Small helpers (exported for the tests, as upstream's are).
# ---------------------------------------------------------------------------------------------

def previous_reply(body: object) -> str:
    """A previous reply of the agent, reduced to what it said (markers, spinner and footer removed)."""
    text = re.sub(r"<!-- harness-action:[^>]*-->\n?", "", str(body))
    text = re.sub(r"\n<sub>[^\n]*</sub>\s*$", "", text)  # the footer: the last line, and only that one
    return text.strip()


def redact_mcp_secrets(text: object, mcp_config: Any) -> str:
    """A generated harness configuration as it may be shown in the report artifact: the
    ``headers`` and ``env`` values of the user's MCP servers are replaced. Every harness config
    writes them as quoted JSON strings."""
    out = str(text)
    for server in (mcp_config or {}).values() if isinstance(mcp_config, dict) else []:
        if not isinstance(server, dict):
            continue
        for group in (server.get("headers"), server.get("env")):
            for value in (group or {}).values() if isinstance(group, dict) else []:
                if isinstance(value, str) and value:
                    out = out.replace(json.dumps(value, ensure_ascii=False), '"***"')
                    out = out.replace(json.dumps(value), '"***"')
    return out


def pr_checkout(*, pr: Mapping[str, Any] | None, commit_mode: str, event_name: str, at_head: bool) -> str | None:
    """Must the working tree be moved to the head of the pull request before the agent runs?
    ``required`` (the changes are pushed to that branch), ``best-effort`` (a run that commits
    nothing, started from a comment, would otherwise answer about the default branch), or None
    (already there, no pull request, or a fork, whose code is not checked out on a comment)."""
    if not pr or at_head:
        return None
    if commit_mode == "pr-branch":
        return "required"
    if commit_mode == "none" and event_name == "issue_comment" and not pr.get("is_fork"):
        return "best-effort"
    return None


# Sentinels for the parts of a branch name that differ from one turn to the next (letters only:
# ``branch_name_for`` keeps them as they are), and what each may have been.
_BRANCH_PARTS = {"Zqtimestampqz": r"\d{8}-\d{4}", "Zqshaqz": r"[0-9a-f]{0,7}", "Zqdescriptionqz": r"[a-z0-9-]{0,40}"}
_NUMBER = "Zqnumberqz"
_SENTINELS = (*_BRANCH_PARTS, *(p.lower() for p in _BRANCH_PARTS), _NUMBER)


def _branch_template(ctx: Mapping[str, Any], *, prefix: str, template: str) -> str:
    """The name ``branch_name_for`` gives the branch of ``ctx``'s entity, with a sentinel for
    each part that varies, the entity number included."""
    class Sentinel(datetime.datetime):
        def astimezone(self, tz: Any = None) -> Any:  # noqa: ANN401
            return self

        def strftime(self, fmt: str) -> str:
            return "Zqtimestampqz"

    now = Sentinel(2000, 1, 1, tzinfo=datetime.timezone.utc)
    number = ctx.get("number")
    return branch_name_for(template=template or None, prefix=prefix, now=now,
                           ctx={**ctx, "sha": "Zqshaqz", "title": "Zqdescriptionqz", **({"number": _NUMBER} if number else {})})


def _number_delimited(name: str) -> bool:
    """Is every entity number of the rendered name between characters that are neither digits
    nor a varying part? (the end of the name is next to the ``-hhhh`` suffix a collision adds)"""
    start = name.find(_NUMBER)
    while start >= 0:
        before, after = name[:start], name[start + len(_NUMBER):]
        if before and (before[-1].isdigit() or before.endswith(_SENTINELS)):
            return False
        if not after or after[0].isdigit() or after.startswith(_SENTINELS):
            return False
        start = name.find(_NUMBER, start + 1)
    return True


def _branch_pattern(name: str, number: str) -> re.Pattern[str]:
    pattern = re.escape(name)
    for sentinel, part in _BRANCH_PARTS.items():
        pattern = pattern.replace(sentinel.lower(), part).replace(sentinel, part)
    return re.compile(rf"(?:{pattern.replace(_NUMBER, number)})(?:-[0-9a-f]{{4}})?")


def expected_branch(ctx: Mapping[str, Any], *, prefix: str = "", template: str = "") -> re.Pattern[str] | None:
    """The names ``branch_name_for`` gives the branch of this issue (``ctx``'s entity), at any
    time, with any title (a title can be edited), and with the suffix a name collision adds.
    None when the template puts the issue number next to a digit or a varying part (a title,
    a commit id, the time, the end of the name): there, another issue's branch can read as
    this one's (issue 2: ``harness/21``, ``harness/fix12``, ``abc-2-1234``)."""
    name = _branch_template(ctx, prefix=prefix, template=template)
    if not _number_delimited(name):
        return None
    return _branch_pattern(name, re.escape(str(ctx.get("number") or "")))


def conversation_branch(branch: Any, *, ctx: Mapping[str, Any] | None = None, default_branch: str = "", base_branch: str = "",
                        prefix: str = "", template: str = "") -> str:
    """The branch a restored conversation asks to continue on, or '' when it is not the branch
    this action would have created for this conversation's issue (``ctx``): its name is derived
    again (``expected_branch``) and compared, and it must not also read as the branch of
    another issue. The value comes from a saved artifact: it is never allowed to point the next
    commit at the default branch, at ``base_branch``, or at a branch of another issue. A
    ``branch_name_template`` without ``entityNumber`` cannot tell one issue's branch from
    another's: a branch it produces is accepted for any issue."""
    if not isinstance(branch, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", branch) or ".." in branch:
        return ""
    if branch in (default_branch, base_branch):
        return ""
    pattern = expected_branch(ctx, prefix=prefix, template=template) if ctx is not None else None
    if pattern is None or not pattern.fullmatch(branch):
        return ""
    number = ctx.get("number") if ctx is not None else None
    name = _branch_template(ctx, prefix=prefix, template=template) if ctx is not None else ""
    if number and _NUMBER in name:
        # (what the parts that vary could absorb: the same name with any other number)
        other = _branch_pattern(name, rf"(?!{re.escape(str(number))}(?!\d))[1-9]\d*")
        if other.fullmatch(branch):
            return ""
    return branch


def _has_marker(comment: Mapping[str, Any]) -> bool:
    body = js_string(comment.get("body")) if comment.get("body") is not None else ""
    return TRACKING_MARKER in body or "<!-- harness-action:sticky:" in body


def is_own_comment(comment: Mapping[str, Any], self_login: str | None) -> bool:
    """Was this comment written by the action's token? ``self_login`` is the login behind a
    personal token; a job or app token has none and always writes as a bot."""
    user = comment.get("user") or {}
    login = user.get("login") or ""
    return login == self_login if self_login else user.get("type") == "Bot" or re.search(r"\[bot\]$", login, re.I) is not None


def own_comments(github: Any) -> Callable[[list[dict[str, Any]]], set[Any]]:
    """The comments of a thread that are the action's own, as a set of ids. The hidden markers
    only count when the author is the token's identity."""
    asked: list[str | None] = []

    def own(comments: list[dict[str, Any]]) -> set[Any]:
        marked = [c for c in comments if _has_marker(c)]
        if not marked:
            return set()
        if not asked:
            # (`GET /user` answers for a personal token only; it is refused to job and app tokens)
            try:
                user = github.get("/user")
                asked.append((user or {}).get("login") if isinstance(user, dict) else None)
            except Exception:  # noqa: BLE001
                asked.append(None)
        return {c.get("id") for c in marked if is_own_comment(c, asked[0])}

    return own


def comment_lister(github: Any, ctx: Mapping[str, Any]) -> Callable[[], list[dict[str, Any]]]:
    """The comments of the issue / pull request, listed once per run however many callers ask."""
    lock = threading.Lock()
    cache: list[list[dict[str, Any]]] = []

    def list_comments() -> list[dict[str, Any]]:
        with lock:
            if not cache:
                # (in a thread longer than that, the newest comments: the event says how many there are)
                total = (ctx.get("entity") or {}).get("comments") or 0
                cache.append(github.paginate(f"/repos/{ctx['owner']}/{ctx['repo']}/issues/{ctx['number']}/comments",
                                             max=500, total=total if isinstance(total, int) else 0))
            return cache[0]

    return list_comments


def _text(value: Any) -> str:
    """JavaScript's template literal of a value (``undefined`` for a missing one)."""
    return "undefined" if value is None else js_string(value)


def build_thread(*, github: Any, ctx: Mapping[str, Any], inputs: Mapping[str, Any], is_pr: bool,
                 current_comment_id: Any = None, own: Callable[[list[dict[str, Any]]], set[Any]] | None = None,
                 list_comments: Callable[[], list[dict[str, Any]]] | None = None) -> dict[str, Any]:
    """The conversation as Markdown, and the issue / pull request it belongs to."""
    owner, repo, number = ctx["owner"], ctx["repo"], ctx["number"]
    own = own or own_comments(github)
    list_comments = list_comments or comment_lister(github, ctx)
    review_total = ((ctx.get("payload") or {}).get("pull_request") or {}).get("review_comments") or 0

    def entity() -> Any:
        if is_pr:
            return github.get(f"/repos/{owner}/{repo}/pulls/{number}")
        return ctx.get("entity") or github.get(f"/repos/{owner}/{repo}/issues/{number}")

    def reviews() -> list[dict[str, Any]]:
        if not is_pr:
            return []
        return github.paginate(f"/repos/{owner}/{repo}/pulls/{number}/comments", max=300,
                               total=review_total if isinstance(review_total, int) else 0)

    # independent requests: one round trip instead of three
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        futures = [pool.submit(entity), pool.submit(list_comments), pool.submit(reviews)]
        item, comments, review_comments = (f.result() for f in futures)
    item = item if isinstance(item, dict) else {}
    lines = [f"# {'Pull request' if is_pr else 'Issue'} #{number}: {_text(item.get('title'))}", "",
             f"_opened by @{_text((item.get('user') or {}).get('login'))} · state {_text(item.get('state'))}_", "",
             item.get("body") or "_(no description)_"]
    mine = own(comments)

    def ours(c: Mapping[str, Any]) -> bool:
        return c.get("id") in mine

    def keep(c: Mapping[str, Any]) -> bool:
        user = c.get("user")
        return bool(user) and keep_comment_author(user.get("login") or "", inputs) and not ours(c)

    for c in comments:
        if current_comment_id is not None and c.get("id") == current_comment_id:
            continue
        # The agent's own earlier replies are part of the conversation.
        if ours(c):
            if not re.search("is working…", c.get("body") or ""):
                lines += ["", f"## you (harness, earlier reply) · {_text(c.get('created_at'))}", "", previous_reply(c.get("body"))]
        elif keep(c):
            lines += ["", f"## @{c['user'].get('login')} · {_text(c.get('created_at'))}", "", c.get("body") or ""]
    if is_pr:
        kept = [c for c in review_comments if keep(c)]
        if kept:
            lines += ["", "# Review comments"]
            for c in kept:
                line = next((v for v in (c.get("line"), c.get("original_line")) if v is not None), "?")
                lines += ["", f"## @{c['user'].get('login')} on `{_text(c.get('path'))}:{_text(line)}`", "", c.get("body") or ""]
    return {"markdown": "\n".join(lines), "entity": item}


def ci_status(github: Any, ctx: Mapping[str, Any], sha: str) -> list[dict[str, Any]] | None:
    try:
        runs = github.paginate(f"/repos/{ctx['owner']}/{ctx['repo']}/commits/{sha}/check-runs", max=100)
    except Exception as err:  # noqa: BLE001
        info(f"CI status unavailable ({getattr(err, 'status', None) or err}); grant `checks: read` / `actions: read` to enable get_ci_status.")
        return None
    out = []
    for r in runs:
        entry = {"name": r.get("name"), "status": r.get("status"), "conclusion": r.get("conclusion"), "url": r.get("html_url")}
        summary = (r.get("output") or {}).get("summary")
        if summary:
            entry["summary"] = truncate(summary, 500)
        out.append(entry)
    return out


def run_models(model: str, extra_models: Sequence[str] = ()) -> list[str]:
    """The models of the run, ``provider/model`` each: ``model`` (the harness's default) first,
    then ``extra_models``, which the agent may select too. The list is what AWF allows (ADR 0002)
    and what the harness configuration offers."""
    return list(dict.fromkeys([model, *extra_models]))


def load_providers(file: str | None = None) -> dict[str, str]:
    with open(file or awf.PROVIDERS_FILE, encoding="utf-8") as handle:
        table = json.load(handle)
    if not isinstance(table, dict) or not all(isinstance(v, str) for v in table.values()):
        raise ValueError("the provider table must map names to base URLs")
    return table


def validate_run(*, inputs: Mapping[str, Any], providers: Mapping[str, str]) -> None:
    """Throws on what the inputs alone show cannot work, before anything is posted or installed."""
    awf.resolve_models(run_models(inputs["model"], inputs.get("extra_models") or ()), dict(providers))
    check_harness_config(inputs["harness"], inputs.get("harness_config"))
    awf.awf_config(workspace="/", models=[], allow_domains=list(inputs.get("allow_domains") or []), max_turns=1, timeout_minutes=1)
    if inputs.get("session_store") == "cache":
        raise ValueError("session_store: cache is not supported by this port yet: use artifact (the default).")


def credentials_error(found: list[str]) -> str:
    return (
        "The checkout holds persisted git credentials, which the agent could read: "
        f"{'; '.join(found[:10])}. Check out with `persist-credentials: false` (actions/checkout); "
        "later steps that push need their own credentials."
    )


# ---------------------------------------------------------------------------------------------
# Test-only inputs and the context.
# ---------------------------------------------------------------------------------------------

def _inside(path: str, directory: str) -> bool:
    rel = os.path.relpath(path, directory)
    return rel == "." or not (rel == ".." or rel.startswith("../") or os.path.isabs(rel))


def test_overrides(env: Mapping[str, str]) -> dict[str, Any]:
    """The ``test_*`` inputs, when given. Only this repository's own end-to-end workflow uses
    them, with ``uses: ./``: a caller of a published version cannot."""
    values: dict[str, Any] = {name: get_input(name, env) for name in TEST_INPUTS}
    if not any(values.values()):
        return {}
    action, workspace = env.get("GITHUB_ACTION_PATH", ""), env.get("GITHUB_WORKSPACE", "")
    if not (action and workspace and _inside(os.path.realpath(action), os.path.realpath(workspace))):
        raise ValueError("The test_* inputs are for the tests of gh-auto itself: they are accepted only when "
                         "the action is used from the workspace (uses: ./).")
    values["test_host_access"] = get_bool("test_host_access", False, env)
    return values


def context_env(env: Mapping[str, str], overrides: Mapping[str, Any]) -> dict[str, str]:
    """The environment ``read_context`` reads, with the test-only event and API."""
    out = dict(env)
    if overrides.get("test_event_name"):
        out["GITHUB_EVENT_NAME"] = overrides["test_event_name"]
    if overrides.get("test_event_path"):
        out["GITHUB_EVENT_PATH"] = overrides["test_event_path"]
    if overrides.get("test_github_api_url"):
        out["GITHUB_API_URL"] = overrides["test_github_api_url"].rstrip("/")
        out["GITHUB_GRAPHQL_URL"] = f"{out['GITHUB_API_URL']}/graphql"
    return out


def _save(directory: Path, name: str, data: Any) -> Path:
    path = directory / name
    text = data if isinstance(data, str) else json.dumps(data, indent=2, ensure_ascii=False)
    remove(path)
    write_new(path, text.encode("utf-8"), 0o600)
    return path


# ---------------------------------------------------------------------------------------------
# Conversations stored as workflow artifacts (src/github/session-store.mjs).
# ---------------------------------------------------------------------------------------------

def _from_this_repository(artifact: Mapping[str, Any]) -> bool:
    """A conversation is only taken from a run whose code came from this repository: anyone who
    can open a pull request can upload an artifact with any name from a fork's run."""
    run = artifact.get("workflow_run") or {}
    return bool(run.get("repository_id")) and run.get("head_repository_id") == run.get("repository_id")


def restore_session_artifact(*, github: Any, owner: str, repo: str, name: str, directory: str | os.PathLike[str]) -> dict[str, Any]:
    """Restores the newest artifact called ``name``, saved by a run of this repository, into
    ``directory``. Its content is the agent's data: unpacked as regular files only, within limits."""
    try:
        listing = github.get(f"/repos/{owner}/{repo}/actions/artifacts?name={quote(name, safe='')}&per_page=30")
    except GitHubError as err:
        if err.status in (403, 404):
            return {"restored": False, "reason": f"cannot list artifacts ({err.status}): grant `actions: read` to the job to resume conversations"}
        raise
    named = [a for a in ((listing or {}).get("artifacts") or []) if isinstance(a, dict) and a.get("name") == name and not a.get("expired")]
    candidates = sorted((a for a in named if _from_this_repository(a)), key=lambda a: str(a.get("created_at")), reverse=True)
    if not candidates:
        if named:
            return {"restored": False, "reason": f"ignored {len(named)} artifact(s) named {name}: uploaded by a workflow run of another repository (a fork)"}
        return {"restored": False, "reason": "no saved conversation yet"}
    artifact = candidates[0]
    data = github.request("GET", artifact["archive_download_url"], binary=True)
    left = extract_zip(data, directory)
    if left:
        warning(f"Saved conversation: {len(left)} entr{'y' if len(left) == 1 else 'ies'} left out (not a regular file, or over the limits).")
    run_id = (artifact.get("workflow_run") or {}).get("id")
    return {"restored": True, "reason": f"restored from run {run_id if run_id is not None else '?'} ({artifact.get('created_at')})", "artifact": artifact}


# ---------------------------------------------------------------------------------------------
# resolve
# ---------------------------------------------------------------------------------------------

def resolve(env: Mapping[str, str]) -> dict[str, str]:
    """Whether there is anything to do, from the event alone (no API call): said before the
    harness is installed, so a run that is going to be skipped installs nothing."""
    inputs = read_inputs(env)
    for secret in (inputs["github_token"], inputs["skills_token"]):
        actions.mask(secret)
    ctx = read_context(context_env(env, test_overrides(env)))
    mode = detect_mode(ctx, inputs)
    if mode["mode"] == "skip":
        notice(f"harness-action: nothing to do — {mode['reason']}.")
    job = re.sub(r"[^\w-]", "-", env.get("GITHUB_JOB") or "job", flags=re.ASCII)
    return {"skip": str(mode["mode"] == "skip").lower(), "mode": mode["mode"], "harness": inputs["harness"],
            "artifact_name": f"harness-{job}-{inputs['harness']}-{secrets.token_hex(3)}",
            "upload_report": str(inputs["artifact"]).lower()}


# ---------------------------------------------------------------------------------------------
# prepare
# ---------------------------------------------------------------------------------------------

def _trusted_dir(env: Mapping[str, str], workspace: str) -> Path:
    base = os.path.realpath(env.get("RUNNER_TEMP") or os.environ.get("TMPDIR") or "/tmp")  # noqa: S108
    if _inside(base, workspace):
        raise ValueError("RUNNER_TEMP is inside the workspace: the trusted state directory would be the agent's to write")
    parent = Path(base) / "gh-auto"
    parent.mkdir(mode=0o700, exist_ok=True)
    name = f"{env.get('GITHUB_RUN_ID') or 'local'}-{env.get('GITHUB_RUN_ATTEMPT') or '1'}-{secrets.token_hex(4)}"
    trusted = parent / name
    trusted.mkdir(mode=0o700)  # (exclusive)
    os.chmod(trusted, 0o700)
    return trusted


def prepare(env: Mapping[str, str], *, set_output: Callable[[str, str], None] | None = None) -> dict[str, str]:
    """The Prepare stage. Returns its step outputs (also set through ``set_output``)."""
    out: dict[str, str] = {}

    def output(name: str, value: Any) -> None:
        out[name] = value if isinstance(value, str) else str(value)
        (set_output or actions.set_output)(name, out[name])

    inputs = read_inputs(env)
    for secret in (inputs["github_token"], inputs["skills_token"]):
        actions.mask(secret)
    overrides = test_overrides(env)
    ctx = read_context(context_env(env, overrides))
    workspace = os.path.realpath(env.get("GITHUB_WORKSPACE") or os.getcwd())
    # From here on no program in the workspace is what host code runs (git by absolute path).
    set_untrusted_dirs([workspace])
    # Real path: no link in any path a harness sees (OpenCode keys MCP tools by directory).
    work_dir = os.path.realpath(os.path.join(workspace, inputs["working_directory"]))
    if not _inside(work_dir, workspace):
        raise ValueError(f"working_directory must be inside the workspace ({workspace}): the agent can only write there")
    trusted = _trusted_dir(env, workspace)
    output("trusted_dir", str(trusted))
    (trusted / "report").mkdir(mode=0o700)

    mode_info = detect_mode(ctx, inputs)
    base = {"mode": mode_info["mode"], "reason": mode_info["reason"], "harness": inputs["harness"], "model": inputs["model"], "work_dir": work_dir}
    if mode_info["mode"] == "skip":
        notice(f"harness-action: nothing to do — {mode_info['reason']}.")
        _save(trusted, "context.json", {**base, "run": False})
        output("run", "false")
        output("mode", "skip")
        return out

    github = GitHub(inputs["github_token"], api_url=ctx["api_url"], graphql_url=ctx["graphql_url"])
    access = check_access(ctx, inputs, mode_info["mode"], github, author=mode_info.get("author"))
    if not access["allowed"]:
        notice(f"harness-action: not running — {access['reason']}.")
        _save(trusted, "context.json", {**base, "run": False, "mode": "skip", "reason": access["reason"]})
        output("run", "false")
        output("mode", "skip")
        return out
    info(f"Mode: {mode_info['mode']} ({mode_info['reason']}); {access['reason']}.")
    unchecked = unchecked_keywords(inputs["json_schema"]) if inputs["json_schema"] else []
    if unchecked:
        warning(f"json_schema uses keywords this action does not validate: {', '.join(unchecked)}. The structured output is checked against the rest of the schema only.")

    thread0 = session_thread(inputs, ctx, mode_info["mode"])
    # Tag mode answers questions (read-only, with recommendations) and changes code only when
    # asked to. An explicit `tools` input always wins.
    intent = intent_for(mode_info, inputs)
    tools = "read-only" if intent == "ask" and inputs["tools"] == "auto" else effective_tools(inputs["tools"], mode_info["mode"])
    loop = {"max_iterations": 1, "until": ""} if intent == "ask" and tools == "read-only" else loop_settings(inputs)
    info(f"Intent: {'answer (read-only, recommendations)' if intent == 'ask' else 'act'} · tools: {tools}.")
    perms = permission_profile(tools, inputs["allow_bash"])
    if inputs["allow_bash"] and perms.bash == "none":
        info("allow_bash is ignored: this run is read-only.")
    is_pr = bool(ctx["is_pr"])
    # Mistakes in the inputs are reported now, before a tracking comment is posted.
    providers = load_providers(overrides.get("test_providers_file") or None)
    validate_run(inputs=inputs, providers=providers)
    repo_ok = is_repo(work_dir)
    # ADR 0004, item 5: no credential on disk for the agent to read, and none put back later.
    found = persisted_credentials(work_dir, env.get("RUNNER_TEMP", "")) if repo_ok else []
    if found:
        raise RuntimeError(credentials_error(found))

    own = own_comments(github)
    list_comments = comment_lister(github, ctx)

    # --- tracking comment ----------------------------------------------------------------------
    tracking_comment_id = None
    tracking = wants_tracking_comment(ctx, inputs, mode_info["mode"]) or (mode_info["mode"] == "automation" and inputs["post_comment"] and ctx.get("number"))
    sticky = sticky_marker(inputs["harness"]) if inputs["use_sticky_comment"] or (mode_info["mode"] == "automation" and inputs["post_comment"]) else None
    owner, repo = ctx["owner"], ctx["repo"]
    if tracking:
        comment = ctx.get("comment") or {}
        if comment.get("id"):
            kind = "pulls" if ctx["event_name"] == "pull_request_review_comment" else "issues"
            try:
                github.post(f"/repos/{owner}/{repo}/{kind}/comments/{comment['id']}/reactions", {"content": "eyes"})
            except Exception:  # noqa: BLE001  # a reaction is a nicety
                pass
        body = working_body(inputs["harness"], inputs["model"], ctx["run_url"], sticky=sticky)
        try:
            if sticky:
                comments = list_comments()
                mine = own(comments)
                existing = next((c for c in comments if sticky in (c.get("body") or "") and c.get("id") in mine), None)
                if existing:
                    github.patch(f"/repos/{owner}/{repo}/issues/comments/{existing['id']}", {"body": body})
                    tracking_comment_id = existing["id"]
            if not tracking_comment_id:
                tracking_comment_id = github.post(f"/repos/{owner}/{repo}/issues/{ctx['number']}/comments", {"body": body})["id"]
            info(f"Tracking comment: {tracking_comment_id}")
        except GitHubError as err:
            if err.status not in (403, 404):
                raise
            # A comment is a nicety: without `issues: write` / `pull-requests: write`, report in the job summary.
            warning(f"Cannot comment on #{ctx['number']} ({err.status}): grant `issues: write` and `pull-requests: write` for the tracking comment. The result goes to the job summary.")

    try:
        result = _prepare_run(env=env, inputs=inputs, ctx=ctx, github=github, trusted=trusted, workspace=workspace,
                              work_dir=work_dir, mode_info=mode_info, base=base, thread0=thread0, intent=intent,
                              tools=tools, loop=loop, perms=perms, is_pr=is_pr, repo_ok=repo_ok, own=own,
                              list_comments=list_comments, tracking_comment_id=tracking_comment_id, sticky=sticky,
                              overrides=overrides)
    except BaseException as err:
        # The tracking comment must not stay "working…" forever.
        if tracking_comment_id:
            try:
                github.patch(f"/repos/{owner}/{repo}/issues/comments/{tracking_comment_id}", {
                    "body": f"{TRACKING_MARKER}\n{sticky or ''}\n❌ **{inputs['harness']}** could not start · [View job run]({ctx['run_url']})\n\n> {truncate(str(err), 1000)}",
                })
            except Exception:  # noqa: BLE001
                pass
        raise
    for name, value in result.items():
        output(name, value)
    return out


def _prepare_run(*, env: Mapping[str, str], inputs: dict[str, Any], ctx: dict[str, Any], github: GitHub, trusted: Path,
                 workspace: str, work_dir: str, mode_info: dict[str, Any], base: dict[str, Any], thread0: str | None,
                 intent: str, tools: str, loop: dict[str, Any], perms: Any, is_pr: bool, repo_ok: bool,
                 own: Callable[..., set[Any]], list_comments: Callable[[], list[dict[str, Any]]],
                 tracking_comment_id: Any, sticky: str | None, overrides: Mapping[str, Any]) -> dict[str, str]:
    sandbox = Path(workspace) / f"{SANDBOX_PREFIX}{secrets.token_hex(6)}"
    sandbox.mkdir(mode=0o700)  # (exclusive: nothing planted is written through)
    try:
        return _prepare_sandbox(sandbox=sandbox, env=env, inputs=inputs, ctx=ctx, github=github, trusted=trusted,
                                workspace=workspace, work_dir=work_dir, mode_info=mode_info, base=base, thread0=thread0,
                                intent=intent, tools=tools, loop=loop, perms=perms, is_pr=is_pr, repo_ok=repo_ok, own=own,
                                list_comments=list_comments, tracking_comment_id=tracking_comment_id, sticky=sticky,
                                overrides=overrides)
    except BaseException:
        # No agent will run: nothing of the sandbox directory stays in the checkout.
        try:
            remove(sandbox)
        except Exception as err:  # noqa: BLE001
            warning(f"Could not remove the sandbox directory {sandbox}: {err}")
        raise


def _prepare_sandbox(*, sandbox: Path, env: Mapping[str, str], inputs: dict[str, Any], ctx: dict[str, Any], github: GitHub,
                     trusted: Path, workspace: str, work_dir: str, mode_info: dict[str, Any], base: dict[str, Any],
                     thread0: str | None, intent: str, tools: str, loop: dict[str, Any], perms: Any, is_pr: bool,
                     repo_ok: bool, own: Callable[..., set[Any]], list_comments: Callable[[], list[dict[str, Any]]],
                     tracking_comment_id: Any, sticky: str | None, overrides: Mapping[str, Any]) -> dict[str, str]:
    owner, repo, number = ctx["owner"], ctx["repo"], ctx.get("number")
    shared: list[str] = []

    def save(name: str, data: Any, *, share: bool = True) -> None:
        _save(trusted, name, data)
        if share:
            _save(sandbox, name, data)
            shared.append(name)

    # --- pull request data ---------------------------------------------------------------------
    pr = None
    changed_files: list[dict[str, Any]] = []
    thread = None
    if number and (mode_info["mode"] == "tag" or is_pr):
        t = build_thread(github=github, ctx=ctx, inputs=inputs, is_pr=is_pr, current_comment_id=tracking_comment_id,
                         own=own, list_comments=list_comments)
        thread = t["markdown"]
        save("thread.md", thread)
        if is_pr:
            p = t["entity"]
            head, base_ref = p.get("head") or {}, p.get("base") or {}
            pr = {"number": p.get("number"), "head_ref": head.get("ref"), "head_sha": head.get("sha"),
                  "base_ref": base_ref.get("ref"), "base_sha": base_ref.get("sha"),
                  "is_fork": (head.get("repo") or {}).get("full_name") != (base_ref.get("repo") or {}).get("full_name"),
                  "head_repo": (head.get("repo") or {}).get("full_name")}
            try:
                diff = github.get(f"/repos/{owner}/{repo}/pulls/{number}", accept="application/vnd.github.v3.diff", raw=True)
            except Exception as err:  # noqa: BLE001
                # (GitHub refuses the diff of a very large pull request with a 406)
                warning(f"Cannot fetch the diff of #{number} ({err}): get_pr_diff will be empty and review comments will be listed in the reply instead of on the lines.")
                diff = ""
            files = github.paginate(f"/repos/{owner}/{repo}/pulls/{number}/files", max=300)
            save("pr.diff", diff[:MAX_DIFF] + "\n…diff truncated…\n" if len(diff) > MAX_DIFF else diff)
            changed_files = [{"filename": f.get("filename"), "status": f.get("status"), "additions": f.get("additions"),
                              "deletions": f.get("deletions")} for f in files]

    # --- conversation: restored from an artifact into the sandbox ------------------------------
    session_dir = sandbox / "session"
    saved_branch = ""
    saved_turns = 0
    if thread0:
        session_dir.mkdir(mode=0o700)
        info(f"Conversation: {thread0}.")
        try:
            restored = restore_session_artifact(github=github, owner=owner, repo=repo,
                                                name=session_artifact_name(inputs["harness"], thread0), directory=session_dir)
        except Exception as err:  # noqa: BLE001
            restored = {"restored": False, "reason": f"could not restore it: {err}"}
        if restored["restored"] or re.search("no saved", restored["reason"]):
            info(f"Saved conversation: {restored['reason']}.")
        else:
            warning(f"Saved conversation: {restored['reason']}.")
        try:
            meta = no_surrogates(json.loads(read_regular(session_dir / "meta.json", 1 << 20) or "null"))
        except (ValueError, RecursionError):
            meta = None
        meta = meta if isinstance(meta, dict) else {}
        saved_branch = meta.get("branch") or ""
        turns = meta.get("turns")
        saved_turns = turns if isinstance(turns, int) and not isinstance(turns, bool) and 0 <= turns <= 1_000_000 else 0
        trusted_branch = conversation_branch(saved_branch, ctx=ctx, default_branch=ctx.get("default_branch") or "",
                                             base_branch=inputs["base_branch"], prefix=inputs["branch_prefix"],
                                             template=inputs["branch_name_template"])
        if saved_branch and not trusted_branch:
            warning(f'The saved conversation names the branch "{truncate(js_string(saved_branch), 100)}", which is not a branch this action creates '
                    'for this issue alone (or branch_name_template puts {{entityNumber}} next to a digit, another variable or the end of '
                    'the name): starting a new one.')
        saved_branch = trusted_branch

    # --- commit target, and the branch the agent works on ---------------------------------------
    commit_mode = inputs["commit_mode"]
    if commit_mode == "auto":
        commit_mode = ("pr-branch" if is_pr else "new-branch") if mode_info["mode"] == "tag" else "new-branch" if inputs["open_pr"] else "none"
    if not perms.edit:
        commit_mode = "none"
    token, server_url = inputs["github_token"], ctx["server_url"]
    target_branch = ""
    # An issue conversation keeps working on the branch it created in an earlier turn. A question
    # is answered there too: on the default branch the agent would not find its own changes.
    if (commit_mode == "new-branch" or (commit_mode == "none" and intent == "ask")) and saved_branch and not is_pr and repo_ok:
        try:
            fetch_and_checkout(work_dir, saved_branch, token=token, server_url=server_url)
            if commit_mode == "new-branch":
                commit_mode = "continue-branch"
                target_branch = saved_branch
            info(f"Continuing on {saved_branch}, the branch of this conversation.")
        except Exception:  # noqa: BLE001
            info(f"The conversation's branch {saved_branch} is gone: {'answering from the checkout as it is' if commit_mode == 'none' else 'starting a new one'}.")
    if commit_mode == "pr-branch" and (not pr or pr["is_fork"]):
        warning("The pull request comes from a fork: changes cannot be pushed to it; they are saved as a patch." if pr and pr["is_fork"]
                else "commit_mode pr-branch needs a pull request; changes are saved as a patch.")
        commit_mode = "none"
    # The action never commits to the default branch, even when it is the head of a pull request.
    if commit_mode == "pr-branch" and ctx.get("default_branch") and pr["head_ref"] == ctx["default_branch"]:
        warning(f"The head of this pull request is the default branch ({pr['head_ref']}): the action does not commit to it; changes are saved as a patch.")
        commit_mode = "none"
    if not repo_ok and commit_mode != "none":
        warning(f"{work_dir} is not a git checkout: changes cannot be committed.")
        commit_mode = "none"
    checkout = pr_checkout(pr=pr, commit_mode=commit_mode, event_name=ctx["event_name"],
                           at_head=bool(pr) and head_sha(work_dir) == pr["head_sha"]) if repo_ok else None
    if checkout:
        info(f"Checking out {pr['head_ref']} ({(pr['head_sha'] or '')[:7]})")
        try:
            fetch_and_checkout(work_dir, pr["head_ref"] or "", token=token, server_url=server_url)
        except Exception as err:  # noqa: BLE001
            if checkout == "required":
                raise
            warning(f"Cannot check out {pr['head_ref']}: the agent reads the pull request through its diff only. ({truncate(str(err).strip(), 300)})")
    # Does the working tree hold the pull request's code? (a `pull_request*` event is checked out
    # on its merge commit, except `pull_request_target`, which gets the base branch)
    pr_code = bool(pr) and (head_sha(work_dir) == pr["head_sha"] or (ctx["event_name"].startswith("pull_request") and ctx["event_name"] != "pull_request_target"))
    if repo_ok and commit_mode == "new-branch" and inputs["base_branch"]:
        fetch_and_checkout(work_dir, inputs["base_branch"], token=token, server_url=server_url)

    check_skill_available(inputs=inputs, work_dir=work_dir)
    ci = ci_status(github, ctx, (pr or {}).get("head_sha") or ctx["sha"])
    if ci is not None:
        save("ci.json", ci)

    # --- the agent's home, skills, MCP ----------------------------------------------------------
    home = sandbox / "home"
    home.mkdir(mode=0o700)
    write_new(home / ".gitconfig", b"[safe]\n\tdirectory = *\n[init]\n\tdefaultBranch = main\n", 0o600)
    with actions.group("Install skills"):
        skills = install_skills(sources=inputs["skills"], home=home, work_dir=work_dir, workspace=workspace,
                                token=inputs["skills_token"] or inputs["github_token"], tmp_dir=trusted, log=info)
        for s in skills:
            info(f"• {s['name']} ({s['source']})")
        if not skills:
            info("No skills.")
    if inputs["skill"] and not any(s["name"] == inputs["skill"] for s in skills):
        raise ValueError(f'Input skill "{inputs["skill"]}" is not installed (installed: {", ".join(s["name"] for s in skills) or "none"})')

    # (a list, even an empty one, is a status: upstream's `Boolean(ci)`)
    mcp_state = {"isPR": bool(pr), "ciStatus": ci is not None, "schema": inputs["json_schema"],
                 "loop": loop["max_iterations"] > 1 and not loop["until"]}
    save("mcp.json", mcp_state)
    tool_definitions(mcp_state)  # (fails now, not in the sandbox, on a schema it cannot offer)

    # --- prompt ---------------------------------------------------------------------------------
    comment = ctx.get("comment") or {}
    trigger_comment = ({"path": comment.get("path"), "line": comment.get("line"), "diff_hunk": comment.get("diff_hunk")}
                       if ctx["event_name"] == "pull_request_review_comment" else None)
    perms_dict = {"level": perms.level, "bash": perms.bash, "edit": perms.edit}
    request = mode_info["trigger_text"] if mode_info["mode"] == "tag" else inputs["prompt"]
    extra = inputs["prompt"] if mode_info["mode"] == "tag" else ""
    shown_thread = (thread if u16len(thread) < 30_000 else "(long conversation: read it with the read_thread tool)") if thread else None
    prompt = build_prompt(harness=inputs["harness"], mode=mode_info["mode"], ctx=ctx, perms=perms_dict, request=request,
                          skills=skills, skill=inputs["skill"] or None, extra_instructions=extra, pr=pr,
                          changed_files=changed_files, thread=shown_thread, trigger_comment=trigger_comment, is_pr=bool(pr),
                          ci_status=ci is not None, schema=inputs["json_schema"], allow_bash=list(perms.allow_bash),
                          commit_mode=commit_mode, pr_code=pr_code, loop=loop, intent=intent, target_branch=target_branch,
                          open_pr=inputs["open_pr"])
    save("prompt.md", prompt)
    # A resumed session already knows the setup: it only gets the new message.
    save("followup.md", build_followup_prompt(mode=mode_info["mode"], ctx=ctx, request=request, extra_instructions=extra,
                                              is_pr=bool(pr), trigger_comment=trigger_comment, perms=perms_dict,
                                              allow_bash=list(perms.allow_bash), target_branch=target_branch, loop=loop,
                                              intent=intent))
    _save(trusted / "report", "prompt.md", prompt)

    # --- git: the root, a private git directory, a snapshot of the configuration ------------------
    # Decided now, while the checkout's `.git` is the one the job started with: Publish uses these,
    # never what the agent's `.git` would say then.
    root = repo_root(work_dir) if repo_ok else work_dir
    root = os.path.realpath(root)
    base_head = head_sha(work_dir) if repo_ok else ""
    git_dir = private_git_dir(root, trusted / "git") if repo_ok else None
    snapshot = snapshot_git(root, trusted / "git-snapshot") if repo_ok else None
    exclude = [os.path.relpath(sandbox, root)] if _inside(str(sandbox), root) else []
    # The working tree as it is now (after every checkout above): what an earlier step left in
    # it is not the agent's to publish.
    baseline = baseline_tree(root, base_head, git_dir=git_dir, exclude=exclude) if git_dir and base_head else None

    # --- the plan ---------------------------------------------------------------------------------
    models = run_models(inputs["model"], inputs["extra_models"])
    model_ids = [split_model(m)["id"] for m in models]
    version_file = ROOT / "harness" / inputs["harness"] / "VERSION"
    version = (read_regular(version_file, 4096) or "").strip() or "unknown"
    plan = {
        "harness": inputs["harness"],
        "prefix": str(ROOT / "harness" / inputs["harness"]),
        "model": model_ids[0],
        "models": model_ids,
        "tools": tools,
        "allow_bash": list(perms.allow_bash),
        "work_dir": work_dir,
        "home": str(home),
        "limits": {"max_steps": inputs["max_steps"], "timeout_minutes": inputs["timeout_minutes"]},
        "loop": loop,
        "session": {"enabled": bool(thread0), "dir": str(session_dir) if thread0 else "", "thread": thread0},
        "extra_args": split_args(inputs["harness_args"]),
        "show_full_output": inputs["show_full_output"],
        "mcp_servers": inputs["mcp_config"] or {},
        "harness_config": inputs["harness_config"],
    }
    save("plan.json", plan)
    payload_sender = (ctx.get("payload") or {}).get("sender") or {}
    context = {
        **base,
        "run": True,
        "version": version,
        "tools": tools,
        "commit_mode": commit_mode,
        "tracking_comment_id": tracking_comment_id,
        "sticky": sticky,
        "pr": pr,
        "ctx": {"event_name": ctx["event_name"], "action": ctx["action"], "owner": owner, "repo": repo, "number": number,
                "is_pr": bool(pr), "actor": ctx["actor"], "actor_id": payload_sender.get("id"), "run_url": ctx["run_url"],
                "server_url": ctx["server_url"], "sha": ctx["sha"], "default_branch": ctx.get("default_branch") or "",
                "title": (ctx.get("entity") or {}).get("title") or "", "api_url": ctx["api_url"], "graphql_url": ctx["graphql_url"]},
        "request": request,
        "base_head": base_head,
        "branch_name": git(["rev-parse", "--abbrev-ref", "HEAD"], work_dir).strip() if repo_ok else "",
        "repo_root": root,
        "repo_root_id": identity(os.stat(root)),
        "workspace_id": identity(os.stat(workspace)),
        "baseline_tree": baseline,
        "git_dir": git_dir,
        "git_snapshot": snapshot,
        "exclude": exclude,
        "workspace": workspace,
        "sandbox_dir": str(sandbox),
        "skills": [{"name": s["name"], "source": s["source"]} for s in skills],
        "loop": loop,
        "session": {"thread": thread0, "store": inputs["session_store"], "branch": saved_branch, "turns": saved_turns},
        "intent": intent,
        "target_branch": target_branch,
        "open_pr": inputs["open_pr"],
        "json_schema": inputs["json_schema"],
        "mcp_config": inputs["mcp_config"],
        "shared": shared,
    }
    _save(trusted, "context.json", context)
    max_iterations = int(loop["max_iterations"] or 1)
    return {
        "run": "true",
        "mode": mode_info["mode"],
        "sandbox_dir": str(sandbox),
        "workspace": workspace,
        "models": " ".join(models),
        "allow_domains": " ".join(inputs["allow_domains"]),
        # AWF's own caps, above the stage's: every tool call is a model turn, plus the replies.
        "awf_max_turns": str(int(math.ceil(inputs["max_steps"])) + 10 * max_iterations + 10),
        "awf_timeout_minutes": str(int(math.ceil(inputs["timeout_minutes"])) + 10),
        "test_providers_file": overrides.get("test_providers_file") or "",
        "test_host_access": str(bool(overrides.get("test_host_access"))).lower(),
    }


def split_args(text: str) -> list[str]:
    """``harness_args`` as a shell would split it, quotes honoured (upstream ``splitArgs``)."""
    out: list[str] = []
    current, quote_char, has = "", None, False
    for ch in text or "":
        if quote_char:
            if ch == quote_char:
                quote_char = None
            else:
                current += ch
        elif ch in ('"', "'"):
            quote_char, has = ch, True
        elif ch.isspace():
            if current or has:
                out.append(current)
                current, has = "", False
        else:
            current += ch
    if current or has:
        out.append(current)
    return out


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    env = dict(os.environ)
    try:
        if args == ["resolve"]:
            for name, value in resolve(env).items():
                actions.set_output(name, value)
            return 0
        if args:
            print("usage: gh-auto-prepare [resolve]", file=sys.stderr)
            return 2
        prepare(env)
        return 0
    except Exception as err:  # noqa: BLE001  # one line, never a traceback with the event's data
        actions.error(f"{' '.join(str(err).split())[:2000]}" or type(err).__name__)
        return 1
