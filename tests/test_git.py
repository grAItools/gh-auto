"""Tests for gh_auto.git and commit_changes, on throwaway repositories.

Ported from upstream test/unit/git.test.mjs. The credential strip/restore cases
became detection tests (ADR 0004, item 5); the `.openclaw` case is not ported.
Added: what an agent could leave in the working tree or in `.git` to make host-side
git run a program (configuration, hooks, filters, ssh, submodules, `.gitattributes`),
links on the way to a file, a replaced `.git`.

Every program the tests plant only creates a marker file. No network, fake tokens.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import io
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest import mock

import tests.support  # noqa: F401  # puts src/ on sys.path

import gh_auto.git as gitmod
from gh_auto.commit import commit_changes
from gh_auto.git import (
    GitError,
    commit_via_api,
    persisted_credentials,
    private_git_dir,
    restore_git,
    snapshot_git,
    tree_changes,
)
from gh_auto.github_api import GitHubError
from gh_auto.render import final_body

IDENTITY = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
# The machine's git configuration plays no part, for the tests' git and the module's.
_ENV = mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", **IDENTITY})


def setUpModule() -> None:
    _ENV.start()


def tearDownModule() -> None:
    _ENV.stop()


def g(cwd: str | Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True, timeout=60,
                          stdin=subprocess.DEVNULL, env={**os.environ, **IDENTITY}).stdout.strip()


def commit_all(cwd: Path, message: str) -> str:
    """Commits the whole working tree with plumbing only (no hook and no signing involved)."""
    g(cwd, "add", "-A")
    try:
        parent = g(cwd, "rev-parse", "--verify", "-q", "HEAD")
    except subprocess.CalledProcessError:
        parent = ""
    sha = g(cwd, "commit-tree", g(cwd, "write-tree"), *(["-p", parent] if parent else []), "-m", message)
    g(cwd, "update-ref", "HEAD", sha)
    return sha


def marker_script(tmp: Path, name: str) -> Path:
    """A program that leaves `ran-<name>` in `tmp` and reads nothing."""
    file = tmp / f"{name}.sh"
    file.write_text(f'#!/bin/sh\ntouch "{tmp}/ran-{name}"\nexit 0\n', encoding="utf-8")
    file.chmod(0o755)
    return file


def ran(tmp: Path) -> list[str]:
    return sorted(p.name for p in tmp.iterdir() if p.name.startswith("ran-"))


class FakeGitHub:
    """The client `commit_changes` needs, recording what it is asked to do."""

    def __init__(self, on_ref: Any = None, on_commit: Any = None) -> None:
        self.refs: list[str] = []
        self.commits: list[dict[str, Any]] = []
        self.deleted: list[dict[str, Any]] = []
        self.moved = False  # somebody pushed to the branch: GitHub refuses the conditional update
        self.on_ref, self.on_commit = on_ref, on_commit

    def post(self, path: str, body: Any) -> Any:
        if path.endswith("/git/refs"):
            self.refs.append(body["ref"])
            if self.on_ref:
                self.on_ref(body, self)
        return {}

    def graphql(self, query: str, variables: dict[str, Any]) -> Any:
        if "repository(" in query:
            return {"repository": {"id": "R_1"}}
        if "updateRefs(" in query:
            if self.moved:
                raise GitHubError(200, "GraphQL: the ref is not at beforeOid")
            self.deleted += variables["input"]["refUpdates"]
            return {"updateRefs": {"clientMutationId": None}}
        self.commits.append(variables["input"])
        if self.on_commit:
            self.on_commit(variables["input"])
        return {"createCommitOnBranch": {"commit": {"oid": "c0ffee0000000000000000000000000000000001", "url": "https://example/commit"}}}


def decode(addition: dict[str, str]) -> str:
    return base64.b64decode(addition["contents"]).decode("utf-8")


def paths(github: FakeGitHub, n: int = 0) -> list[str]:
    return sorted(a["path"] for a in github.commits[n]["fileChanges"]["additions"])


class GitTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="gh-auto-git-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def make_repo(self, name: str = "repo") -> tuple[Path, str, str]:
        """A repository with one commit (README.md, packages/app/a.txt), and the private git
        directory Prepare makes before the run. Returns (repo, base, git_dir)."""
        repo = self.tmp / name
        (repo / "packages" / "app").mkdir(parents=True)
        g(repo, "init", "-q", "-b", "main")
        (repo / "README.md").write_text("# demo\n")
        (repo / "packages" / "app" / "a.txt").write_text("a\n")
        base = commit_all(repo, "init")
        return repo, base, private_git_dir(repo, self.tmp / f"{name}-private-git")

    def context(self, repo: Path, base: str, git_dir: str, **over: Any) -> dict[str, Any]:
        return {
            "harness": "pi", "model": "a/b", "commit_mode": "new-branch", "base_head": base, "branch_name": "main",
            "request": "@harness fix it", "repo_root": str(repo), "git_dir": git_dir,
            "ctx": {"owner": "acme", "repo": "demo", "number": 7, "is_pr": False, "actor": "alice", "actor_id": 1,
                    "run_url": "https://example/run", "server_url": "https://github.com", "default_branch": "main",
                    "title": "Fix it", "sha": base},
            **over,
        }

    def commit(self, repo: Path, base: str, git_dir: str, *, github: FakeGitHub | None = None,
               context: dict[str, Any] | None = None, inputs: dict[str, Any] | None = None) -> dict[str, Any]:
        github = github or FakeGitHub()
        report = Path(tempfile.mkdtemp(prefix="report-", dir=self.tmp))
        with contextlib.redirect_stdout(io.StringIO()) as out:
            result = commit_changes(github=github, inputs={"trigger_phrases": ["@harness"], "branch_prefix": "harness/", **(inputs or {})},
                                    context=self.context(repo, base, git_dir, **(context or {})), report_dir=report)
        patch = report / "changes.patch"
        return {**result, "github": github, "log": out.getvalue(), "patch": patch.read_text() if patch.exists() else ""}


class CommitChangesTest(GitTestCase):
    def test_working_directory_in_a_sub_directory_files_are_read_from_the_repository_root(self) -> None:
        repo, base, git_dir = self.make_repo()
        app = repo / "packages" / "app"
        (app / "a.txt").write_text("a\nb\n")
        (app / "new.txt").write_text("new\n")
        (repo / "README.md").write_text("# demo\n\nmore\n")
        (app / ".pi" / "sessions").mkdir(parents=True)
        (app / ".pi" / "sessions" / "s.jsonl").write_text("{}\n")  # harness state, not a change
        result = self.commit(repo, base, git_dir)
        self.assertRegex(result["branch"]["name"], r"^harness/issue-7-")
        github = result["github"]
        self.assertEqual(paths(github), ["README.md", "packages/app/a.txt", "packages/app/new.txt"])
        added = {a["path"]: decode(a) for a in github.commits[0]["fileChanges"]["additions"]}
        self.assertEqual(added["packages/app/a.txt"], "a\nb\n")
        self.assertRegex(result["patch"], r"README\.md")  # the patch covers the whole repository too
        self.assertNotIn(".pi/sessions", result["patch"])

    def test_work_the_agent_committed_locally_is_still_published_on_top_of_the_base(self) -> None:
        repo, base, git_dir = self.make_repo()
        (repo / "committed.txt").write_text("committed by the agent\n")
        (repo / "README.md").unlink()
        commit_all(repo, "agent commit")  # the tree is clean now
        (repo / "later.txt").write_text("left uncommitted\n")
        result = self.commit(repo, base, git_dir)
        sent = result["github"].commits[0]
        self.assertEqual(paths(result["github"]), ["committed.txt", "later.txt"])
        self.assertEqual(sent["fileChanges"]["deletions"], [{"path": "README.md"}])
        self.assertEqual(sent["expectedHeadOid"], base)
        self.assertIn("committed by the agent", result["patch"])

    def test_a_symbolic_link_is_never_followed_its_target_is_not_read_the_link_is_reported(self) -> None:
        repo, base, git_dir = self.make_repo()
        secret = self.tmp / "outside-secret.txt"
        secret.write_text("TOKEN=ghs_not_for_the_branch\n")
        (repo / "leak.txt").symlink_to(secret)
        (repo / "README.md").unlink()
        (repo / "README.md").symlink_to(secret)  # a tracked file turned into a link
        (repo / "real.txt").write_text("real\n")
        result = self.commit(repo, base, git_dir)
        additions = result["github"].commits[0]["fileChanges"]["additions"]
        self.assertEqual([a["path"] for a in additions], ["real.txt"])
        self.assertFalse(any("ghs_not_for_the_branch" in decode(a) for a in additions))
        self.assertEqual(sorted(result["branch"]["skipped"]), ["README.md", "leak.txt"])
        self.assertRegex(final_body(harness="pi", model="m", run_url="u", status="success", final_text="ok", branch=result["branch"]),
                         r"Not committed[^\n]*`leak\.txt`")

        # only links: nothing to commit, no empty branch
        second, second_base, second_git = self.make_repo("second")
        (second / "hosts").symlink_to("/etc/hosts")
        only = self.commit(second, second_base, second_git)
        self.assertIsNone(only["branch"])
        self.assertEqual(only["github"].refs, [])
        self.assertIn("hosts", only["patch"])

    def test_a_directory_replaced_by_a_link_to_the_outside_is_not_read_through(self) -> None:
        repo, base, git_dir = self.make_repo()
        outside = self.tmp / "outside"
        outside.mkdir()
        (outside / "a.txt").write_text("ghs_outside\n")
        shutil.rmtree(repo / "packages" / "app")
        (repo / "packages" / "app").symlink_to(outside)
        result = self.commit(repo, base, git_dir)
        # the tracked file is gone (a deletion), the link is reported, nothing is read through it
        sent = result["github"].commits[0]["fileChanges"]
        self.assertEqual((sent["additions"], sent["deletions"]), ([], [{"path": "packages/app/a.txt"}]))
        self.assertEqual(result["branch"]["skipped"], ["packages/app"])
        self.assertNotIn("ghs_outside", result["patch"])
        changes = tree_changes(repo, base, git_dir=git_dir)
        self.assertEqual(changes["deletions"], ["packages/app/a.txt"])
        self.assertEqual(changes["skipped"], ["packages/app"])

    def test_a_detached_checkout_does_not_make_HEAD_the_base_branch_of_the_pull_request(self) -> None:
        repo, base, git_dir = self.make_repo()
        (repo / "x.txt").write_text("x\n")
        branch = self.commit(repo, base, git_dir, context={"branch_name": "HEAD"})["branch"]
        self.assertEqual(branch["base"], "main")
        self.assertRegex(branch["pr_url"], r"/compare/main\.\.\.harness")
        on_branch = self.commit(repo, base, git_dir, context={"branch_name": "develop"})["branch"]
        self.assertEqual(on_branch["base"], "develop")

    def test_a_branch_name_that_is_already_taken_gets_a_suffix_instead_of_losing_the_commit(self) -> None:
        repo, base, git_dir = self.make_repo()
        (repo / "x.txt").write_text("x\n")

        def taken(_body: Any, github: FakeGitHub) -> None:
            if len(github.refs) == 1:
                raise GitHubError(422, "POST /git/refs → 422: Reference already exists")

        github = FakeGitHub(on_ref=taken)
        branch = self.commit(repo, base, git_dir, github=github)["branch"]
        self.assertEqual(len(github.refs), 2)
        self.assertRegex(branch["name"], r"^harness/issue-7-\d{8}-\d{4}-[0-9a-f]{4}$")
        self.assertEqual(github.commits[0]["branch"]["branchName"], branch["name"])

        # any other refusal is still an error
        def denied(_body: Any, _github: FakeGitHub) -> None:
            raise GitHubError(403, "403: Resource not accessible")

        with self.assertRaisesRegex(GitHubError, "not accessible"):
            self.commit(repo, base, git_dir, github=FakeGitHub(on_ref=denied))

    def test_a_failed_commit_deletes_the_branch_it_created(self) -> None:
        repo, base, git_dir = self.make_repo()
        (repo / "x.txt").write_text("x\n")

        def refuse(_input: Any) -> None:
            raise GitHubError(200, "GraphQL: something else")

        github = FakeGitHub(on_commit=refuse)
        with self.assertRaisesRegex(GitHubError, "something else"):
            self.commit(repo, base, git_dir, github=github)
        self.assertEqual(len(github.deleted), 1)
        self.assertRegex(github.deleted[0]["name"], r"^refs/heads/harness/issue-7-")
        # only while it is where it was created
        self.assertEqual((github.deleted[0]["beforeOid"], github.deleted[0]["afterOid"]), (base, "0" * 40))

    def test_a_branch_somebody_pushed_to_is_not_deleted(self) -> None:
        repo, base, git_dir = self.make_repo()
        (repo / "x.txt").write_text("x\n")

        def refuse(_input: Any) -> None:
            raise GitHubError(200, "GraphQL: something else")

        github = FakeGitHub(on_commit=refuse)
        github.moved = True
        with contextlib.redirect_stdout(io.StringIO()) as out, self.assertRaisesRegex(GitHubError, "something else"):
            commit_changes(github=github, inputs={}, context=self.context(repo, base, git_dir), report_dir=self.tmp)
        self.assertEqual(github.deleted, [])
        self.assertRegex(out.getvalue(), r"::warning::The branch harness/issue-7-\S+, created for this commit, was not deleted")

    def test_a_failed_run_only_writes_the_patch(self) -> None:
        repo, base, git_dir = self.make_repo()
        (repo / "x.txt").write_text("x\n")
        (repo / "README.md").unlink()
        github = FakeGitHub()
        with contextlib.redirect_stdout(io.StringIO()):
            result = commit_changes(github=github, inputs={}, context=self.context(repo, base, git_dir), report_dir=self.tmp, failed=True)
        self.assertEqual(result, {"branch": None, "patch": True, "withheld": 2})
        self.assertEqual((github.refs, github.commits), ([], []))
        self.assertIn("x.txt", (self.tmp / "changes.patch").read_text())

    def test_a_change_of_mode_is_reported_not_committed(self) -> None:
        repo, _, _ = self.make_repo()
        for name in ("only.sh", "gains.sh", "loses.sh", "back.sh"):
            (repo / name).write_text("a\n")
        (repo / "loses.sh").chmod(0o755)
        base = commit_all(repo, "scripts")
        git_dir = private_git_dir(repo, self.tmp / "private-git-2")
        (repo / "only.sh").chmod(0o755)
        alone = self.commit(repo, base, git_dir)
        self.assertEqual((alone["branch"], alone["github"].refs), (None, []))  # no empty commit
        self.assertIn("new mode 100755", alone["patch"])
        self.assertIn("Mode change not committed (1): only.sh", alone["log"])
        (repo / "gains.sh").write_text("b\n")
        (repo / "gains.sh").chmod(0o755)
        (repo / "loses.sh").write_text("b\n")
        (repo / "loses.sh").chmod(0o644)
        result = self.commit(repo, base, git_dir)
        branch = result["branch"]
        self.assertEqual(paths(result["github"]), ["gains.sh", "loses.sh"])
        self.assertEqual((sorted(branch["executable"]), sorted(branch["modes"])), (["gains.sh", "only.sh"], ["loses.sh", "only.sh"]))
        reply = final_body(harness="pi", model="m", run_url="u", status="success", final_text="ok", branch=branch)
        self.assertRegex(reply, r"without the executable bit[^\n]*`gains\.sh`")
        self.assertRegex(reply, r"Mode change not committed[^\n]*`loses\.sh`")

    def test_files_are_committed_as_git_stores_them(self) -> None:
        repo, _, _ = self.make_repo()
        (repo / ".gitattributes").write_text("*.txt text eol=crlf\n*.u16 text working-tree-encoding=UTF-16LE\n")
        base = commit_all(repo, "attributes")
        git_dir = private_git_dir(repo, self.tmp / "private-git-2")
        (repo / "a.txt").write_bytes(b"a\r\nb\r\n")
        (repo / "b.u16").write_bytes("é\n".encode("utf-16-le"))
        (repo / "c.bin").write_bytes(b"\x00\xff\r\n")
        sent = self.commit(repo, base, git_dir)["github"].commits[0]["fileChanges"]["additions"]
        self.assertEqual({a["path"]: base64.b64decode(a["contents"]) for a in sent},
                         {"a.txt": b"a\nb\n", "b.u16": "é\n".encode(), "c.bin": b"\x00\xff\r\n"})

    def test_a_file_an_earlier_step_changed_and_the_agent_put_back_is_no_change(self) -> None:
        repo, base, git_dir = self.make_repo()
        (repo / "README.md").write_text("by a step\n")
        baseline = gitmod.baseline_tree(repo, base, git_dir=git_dir)
        (repo / "README.md").write_text("# demo\n")
        self.assertFalse(tree_changes(repo, base, git_dir=git_dir, baseline=baseline)["any"])

    def test_a_title_cut_at_an_emoji_does_not_lose_the_commit(self) -> None:
        repo, base, git_dir = self.make_repo()
        (repo / "x.txt").write_text("x\n")
        ctx = {**self.context(repo, base, git_dir)["ctx"], "title": "x" * 119 + "😀 and more"}
        result = self.commit(repo, base, git_dir, context={"ctx": ctx, "request": "y" * 67 + "😀 and more"})
        self.assertIn("title=" + "x" * 119 + "%E2%80%A6", result["branch"]["pr_url"])
        self.assertEqual(result["branch"]["headline"], "pi: " + "y" * 67 + "…")

    def test_what_the_api_cannot_commit_faithfully_is_left_out_or_flagged(self) -> None:
        repo, _base, git_dir = self.make_repo()
        (repo / ".gitattributes").write_text("*.bin filter=lfs diff=lfs merge=lfs -text\n")
        (repo / "old.sh").write_text("#!/bin/sh\n")
        (repo / "old.sh").chmod(0o755)
        base = commit_all(repo, "lfs + a script")
        git_dir = private_git_dir(repo, self.tmp / "private-git-2")  # (Prepare makes it once the base is checked out)
        (repo / "model.bin").write_text("not a pointer, the content itself\n")
        (repo / "run.sh").write_text("#!/bin/sh\necho hi\n")
        (repo / "run.sh").chmod(0o755)
        (repo / "old.sh").write_text("#!/bin/sh\necho changed\n")  # an existing file keeps its mode
        (repo / "notes.txt").write_text("n\n")
        result = self.commit(repo, base, git_dir)
        self.assertEqual(paths(result["github"]), ["notes.txt", "old.sh", "run.sh"])
        self.assertEqual(result["branch"]["lfs"], ["model.bin"])
        self.assertEqual(result["branch"]["executable"], ["run.sh"])
        self.assertIn("model.bin", result["patch"])  # not lost: it is in the patch
        reply = final_body(harness="pi", model="m", run_url="u", status="success", final_text="ok", branch=result["branch"])
        self.assertRegex(reply, r"Not committed — tracked by Git LFS[^\n]*`model\.bin`")
        self.assertRegex(reply, r"without the executable bit[^\n]*`run\.sh`")

    def test_harness_state_and_excluded_directories_are_never_changes(self) -> None:
        repo, base, git_dir = self.make_repo()
        (repo / ".pi" / "sessions").mkdir(parents=True)
        (repo / ".pi" / "sessions" / "x.jsonl").write_text("{}\n")
        (repo / ".pi" / "skills").mkdir(parents=True)
        (repo / ".pi" / "skills" / "SKILL.md").write_text("skill\n")  # part of the repository
        (repo / "state" / "sandbox").mkdir(parents=True)
        (repo / "state" / "sandbox" / "outbox.jsonl").write_text("{}\n")
        result = self.commit(repo, base, git_dir, context={"exclude": ["state/sandbox"]})
        self.assertEqual(paths(result["github"]), [".pi/skills/SKILL.md"])
        self.assertNotIn("outbox", result["patch"])

    def test_commit_mode_none_only_writes_the_patch(self) -> None:
        repo, base, git_dir = self.make_repo()
        (repo / "x.txt").write_text("x\n")
        result = self.commit(repo, base, git_dir, context={"commit_mode": "none"})
        self.assertEqual((result["branch"], result.get("patch") != ""), (None, True))
        self.assertEqual(result["github"].refs, [])
        self.assertIn("::notice::The agent changed 1 file(s); commit_mode is none", result["log"])

    def test_without_the_recorded_git_directory_nothing_is_read_from_the_checkout(self) -> None:
        repo, base, _git_dir = self.make_repo()
        (repo / "x.txt").write_text("x\n")
        result = self.commit(repo, base, None)  # type: ignore[arg-type]
        self.assertIsNone(result["branch"])
        self.assertEqual(result["github"].commits, [])

    def test_an_unchanged_tree_commits_nothing(self) -> None:
        repo, base, git_dir = self.make_repo()
        result = self.commit(repo, base, git_dir)
        self.assertIsNone(result["branch"])
        self.assertEqual(result["github"].commits, [])
        self.assertEqual(result["patch"], "")

    def test_paths_the_agent_chose_cannot_start_a_workflow_command(self) -> None:
        repo, base, git_dir = self.make_repo()
        (repo / "a\n::error::pwned").symlink_to("/etc/hosts")
        (repo / "x.txt").write_text("x\n")
        log = self.commit(repo, base, git_dir)["log"]
        self.assertNotRegex(log, r"(?m)^::error::")
        self.assertIn("%0A::error::pwned", log)

    def test_changes_patch_replaces_a_link_the_agent_left_in_the_report_directory(self) -> None:
        repo, base, git_dir = self.make_repo()
        (repo / "x.txt").write_text("x\n")
        victim = self.tmp / "victim.txt"
        victim.write_text("keep\n")
        report = self.tmp / "report"
        report.mkdir()
        (report / "changes.patch").symlink_to(victim)
        with contextlib.redirect_stdout(io.StringIO()):
            commit_changes(github=FakeGitHub(), inputs={}, context=self.context(repo, base, git_dir), report_dir=report)
        self.assertEqual(victim.read_text(), "keep\n")
        self.assertFalse((report / "changes.patch").is_symlink())
        self.assertIn("+x", (report / "changes.patch").read_text())


class CommitViaApiTest(GitTestCase):
    def test_the_commit_is_retried_when_github_does_not_answer_without_creating_it_twice(self) -> None:
        repo, base, _git_dir = self.make_repo()
        (repo / "x.txt").write_text("x\n")
        args = {"owner": "acme", "repo": "demo", "branch": "harness/x", "expected_head_oid": base, "read": lambda path: (repo / path).read_bytes(),
                "changes": {"additions": ["x.txt"], "deletions": []}, "headline": "pi: fix it", "body": "b", "retry_delay": 0.001}
        made = {"createCommitOnBranch": {"commit": {"oid": "new1", "url": "u"}}}

        class Client:
            def __init__(self, failures: list[Exception], head: str = base, headline: str = "pi: fix it") -> None:
                self.failures, self.head, self.headline = failures, head, headline
                self.graphql_calls = 0
                self.gets: list[str] = []

            def graphql(self, *_: Any) -> Any:
                self.graphql_calls += 1
                if self.graphql_calls <= len(self.failures):
                    raise self.failures[self.graphql_calls - 1]
                return made

            def get(self, path: str) -> Any:
                self.gets.append(path)
                if "/git/ref/" in path:
                    return {"object": {"sha": self.head}}
                return {"parents": [{"sha": base}], "message": f"{self.headline}\n\nbody", "html_url": "https://example/landed"}

        bad_gateway = GitHubError(502, "GraphQL: Bad Gateway")
        # a 502, the branch has not moved: sent again
        github = Client([bad_gateway])
        self.assertEqual(commit_via_api(github=github, **args)["oid"], "new1")
        self.assertEqual(github.graphql_calls, 2)
        # a dropped connection, but the commit was made: it is found on the branch, not sent again
        github = Client([GitHubError(None, "GraphQL: Connection reset")], head="landed1")
        self.assertEqual(commit_via_api(github=github, **args), {"oid": "landed1", "url": "https://example/landed"})
        self.assertEqual(github.graphql_calls, 1)
        # the branch moved, but to somebody else's commit: the retry goes out
        github = Client([bad_gateway], head="other1", headline="unrelated push")
        commit_via_api(github=github, **args)
        self.assertEqual(github.graphql_calls, 2)
        # a refusal is final
        github = Client([GitHubError(200, "GraphQL: Resource not accessible by integration")])
        with self.assertRaisesRegex(GitHubError, "not accessible"):
            commit_via_api(github=github, **args)
        self.assertEqual(github.graphql_calls, 1)
        # GitHub stays down: the error comes out after the retries
        github = Client([bad_gateway, bad_gateway, bad_gateway])
        with self.assertRaisesRegex(GitHubError, "Bad Gateway"):
            commit_via_api(github=github, **args)
        self.assertEqual(github.graphql_calls, 3)

    def test_binary_files_are_committed_byte_for_byte(self) -> None:
        repo, base, git_dir = self.make_repo()
        data = bytes(range(256)) * 10
        (repo / "blob.bin").write_bytes(data)
        result = self.commit(repo, base, git_dir)
        added = result["github"].commits[0]["fileChanges"]["additions"]
        self.assertEqual(base64.b64decode(added[0]["contents"]), data)


class LfsTest(GitTestCase):
    def test_a_file_git_lfs_checked_out_is_unchanged_when_its_content_is_the_object_its_pointer_names(self) -> None:
        repo, _base, git_dir = self.make_repo()
        content = "the real binary content\n"
        oid = hashlib.sha256(content.encode()).hexdigest()
        pointer = f"version https://git-lfs.github.com/spec/v1\noid sha256:{oid}\nsize {len(content)}\n"
        (repo / ".gitattributes").write_text("*.bin filter=lfs diff=lfs merge=lfs -text\n")
        # committed as pointers (no filter configured here: git stores the text as it is)
        (repo / "same.bin").write_text(pointer)
        (repo / "edited.bin").write_text(pointer)
        base = commit_all(repo, "lfs pointers")
        git_dir = private_git_dir(repo, self.tmp / "private-git-2")  # (Prepare makes it once the base is checked out)
        # what `git lfs` leaves in the working tree: the content
        (repo / "same.bin").write_text(content)
        (repo / "edited.bin").write_text("changed by the agent\n")
        changes = tree_changes(repo, base, git_dir=git_dir)
        self.assertEqual(changes["lfs"], ["edited.bin"])
        self.assertEqual(changes["additions"], [])
        self.assertNotIn("same.bin", changes["patch"])
        # nothing but checked-out LFS files: nothing changed at all
        (repo / "edited.bin").write_text(content)
        self.assertFalse(tree_changes(repo, base, git_dir=git_dir)["any"])


class HostileCheckoutTest(GitTestCase):
    """What the agent can leave in the checkout must make no program run in Publish."""

    def assert_nothing_ran(self, trace: Path) -> None:
        self.assertEqual(ran(self.tmp), [])
        text = trace.read_text()
        self.assertIn("built-in: git add", text)  # (the trace is there: an empty one would prove nothing)
        commands = [line for line in text.splitlines() if "run_command:" in line]
        self.assertEqual(commands, [], "git started a program")

    def traced_commit(self, repo: Path, base: str, git_dir: str, **kwargs: Any) -> tuple[dict[str, Any], Path]:
        trace = self.tmp / "trace.log"
        trace.write_text("")
        kept = re.compile(gitmod._GIT_ENV_KEPT.pattern + "|GIT_TRACE")
        with mock.patch.dict(os.environ, {"GIT_TRACE": str(trace)}), mock.patch.object(gitmod, "_GIT_ENV_KEPT", kept):
            result = self.commit(repo, base, git_dir, **kwargs)
        return result, trace

    def test_git_configuration_hooks_and_attributes_written_by_the_agent_run_nothing(self) -> None:
        repo, base, git_dir = self.make_repo()
        g(repo, "config", "core.fsmonitor", str(marker_script(self.tmp, "fsmonitor")))
        g(repo, "config", "core.hooksPath", str(self.tmp / "hooks"))
        g(repo, "config", "diff.external", str(marker_script(self.tmp, "extdiff")))
        g(repo, "config", "filter.evil.clean", str(marker_script(self.tmp, "filter")))
        g(repo, "config", "filter.evil.required", "true")
        g(repo, "config", "diff.evil.textconv", str(marker_script(self.tmp, "textconv")))
        g(repo, "config", "core.sshCommand", str(marker_script(self.tmp, "ssh")))
        (self.tmp / "hooks").mkdir()
        for hooks in (self.tmp / "hooks", repo / ".git" / "hooks"):
            for name in ("post-index-change", "pre-commit", "post-checkout", "reference-transaction"):
                shutil.copy(marker_script(self.tmp, f"hook-{name}"), hooks / name)
        (repo / ".gitattributes").write_text("* filter=evil diff=evil\n")
        (repo / "README.md").write_text("# demo\n\nchanged\n")
        result, trace = self.traced_commit(repo, base, git_dir)
        self.assert_nothing_ran(trace)
        self.assertEqual(paths(result["github"]), [".gitattributes", "README.md"])
        self.assertIn("+changed", result["patch"])
        # the control: plain git in the checkout does run them
        subprocess.run(["git", "status"], cwd=repo, capture_output=True, stdin=subprocess.DEVNULL, timeout=60, check=False)
        self.assertIn("ran-fsmonitor", ran(self.tmp))

    def test_a_filter_driver_of_the_runners_own_configuration_is_not_run_on_the_agents_attributes(self) -> None:
        repo, base, git_dir = self.make_repo()
        # as git-lfs installs itself in the system configuration of a runner
        g(repo, "--git-dir", git_dir, "config", "filter.lfs.clean", str(marker_script(self.tmp, "lfs-clean")))
        g(repo, "--git-dir", git_dir, "config", "filter.lfs.process", str(marker_script(self.tmp, "lfs-process")))
        g(repo, "--git-dir", git_dir, "config", "filter.lfs.required", "true")
        (repo / ".gitattributes").write_text("* filter=lfs\n")
        (repo / "README.md").write_text("# demo\n\nchanged\n")
        _result, trace = self.traced_commit(repo, base, git_dir)
        self.assert_nothing_ran(trace)

    def test_publish_reads_the_checkout_through_its_own_git_directory(self) -> None:
        repo, base, git_dir = self.make_repo()
        # the agent's `.git`: a partial-clone remote whose ssh command is a program of its own, and
        # a worktree pointing at the whole filesystem
        ssh = marker_script(self.tmp, "ssh")
        g(repo, "config", "remote.evil.url", "ssh://example.invalid/x")
        g(repo, "config", "remote.evil.promisor", "true")
        g(repo, "config", "extensions.partialClone", "evil")
        g(repo, "config", "core.sshCommand", str(ssh))
        g(repo, "config", "core.fsmonitor", str(ssh))
        g(repo, "config", "core.worktree", "/")
        (repo / "README.md").write_text("# demo\n\nchanged\n")
        result, trace = self.traced_commit(repo, base, git_dir)
        self.assert_nothing_ran(trace)
        self.assertEqual(paths(result["github"]), ["README.md"])

    def test_a_dot_git_replaced_by_a_file_or_a_link_changes_nothing(self) -> None:
        # (the private git directory has its own objects: whatever `.git` became, the comparison
        # works and runs nothing)
        for kind in ("link", "dir"):
            with self.subTest(kind):
                repo, base, git_dir = self.make_repo(f"repo-{kind}")
                evil = self.tmp / f"evil-{kind}"
                shutil.copytree(repo / ".git", evil)
                g(evil, "--git-dir", str(evil), "config", "core.fsmonitor", str(marker_script(self.tmp, f"fsmonitor-{kind}")))
                shutil.rmtree(repo / ".git")
                if kind == "file":
                    (repo / ".git").write_text(f"gitdir: {evil}\n")
                elif kind == "link":
                    (repo / ".git").symlink_to(evil)
                else:
                    shutil.copytree(evil, repo / ".git")
                (repo / "README.md").write_text("# demo\n\nchanged\n")
                result, trace = self.traced_commit(repo, base, git_dir)
                self.assert_nothing_ran(trace)
                self.assertEqual(paths(result["github"]), ["README.md"])
                self.assertNotIn(".git", [p.split("/")[0] for p in result["branch"]["skipped"]])

    def test_the_private_git_directory_has_its_own_objects(self) -> None:
        # ADR 0004: no alternates into the checkout, no file and no inode shared with it; the
        # agent can destroy the checkout's objects and Publish still compares the working tree
        repo, base, git_dir = self.make_repo()
        self.assertFalse(os.path.exists(os.path.join(git_dir, "objects", "info", "alternates")))
        theirs = {os.stat(os.path.join(d, f)).st_ino for d, _, fs in os.walk(repo / ".git" / "objects") for f in fs}
        ours = {os.stat(os.path.join(d, f)).st_ino for d, _, fs in os.walk(os.path.join(git_dir, "objects")) for f in fs}
        self.assertTrue(ours)
        self.assertEqual(theirs & ours, set())
        shutil.rmtree(repo / ".git")
        g(self.tmp, "init", "-q", "evil")
        g(self.tmp / "evil", "config", "core.fsmonitor", str(marker_script(self.tmp, "fsmonitor")))
        (repo / ".git").write_text(f"gitdir: {self.tmp / 'evil' / '.git'}\n")
        (repo / "README.md").write_text("# demo\n\nchanged\n")
        result, trace = self.traced_commit(repo, base, git_dir)
        self.assert_nothing_ran(trace)
        self.assertEqual(ran(self.tmp), [])
        self.assertEqual(paths(result["github"]), ["README.md"])

    def test_objects_the_checkout_borrows_are_copied_too(self) -> None:
        # a checkout made with `--reference`: its objects are partly in another object directory
        upstream_repo, base, _ = self.make_repo("upstream")
        clone = self.tmp / "clone"
        g(self.tmp, "clone", "-q", "--reference", str(upstream_repo), str(upstream_repo), str(clone))
        git_dir = gitmod.private_git_dir(clone, self.tmp / "clone-private-git")
        shutil.rmtree(upstream_repo / ".git" / "objects")
        (clone / "README.md").write_text("# demo\n\nchanged\n")
        self.assertEqual(tree_changes(clone, base, git_dir=git_dir)["additions"], ["README.md"])

    def test_git_is_run_by_absolute_path_never_from_the_workspace(self) -> None:
        workspace = self.tmp / "ws"
        (workspace / "bin").mkdir(parents=True)
        fake = workspace / "bin" / "git"
        fake.write_text(f"#!/bin/sh\ntouch {self.tmp / 'fake-git-ran'}\nexit 0\n")
        fake.chmod(0o755)
        link = self.tmp / "linkbin"
        link.symlink_to(workspace / "bin")
        path = os.pathsep.join([str(workspace / "bin"), str(link), "bin", "", "/usr/bin", "/bin"])
        self.assertEqual(gitmod.safe_path(path, [workspace]), "/usr/bin:/bin")
        saved = gitmod._untrusted
        try:
            with mock.patch.dict(os.environ, {"PATH": path}):
                gitmod.set_untrusted_dirs([workspace])
                self.assertEqual(os.environ["PATH"], "/usr/bin:/bin")
                os.environ["PATH"] = path  # (as if something put it back)
                exe = gitmod.git_executable()
                self.assertTrue(os.path.isabs(exe))
                self.assertFalse(exe.startswith(str(workspace)))
                self.assertEqual(gitmod.git_env({"PATH": path})["PATH"], "/usr/bin:/bin")
                gitmod.git(["--version"], self.tmp)
        finally:
            gitmod._untrusted = saved
        self.assertFalse((self.tmp / "fake-git-ran").exists())

    def submodule_repo(self) -> tuple[Path, str, str, Path]:
        """A repository with a submodule at libs/sub, its git directory in .git/modules."""
        sub = self.tmp / "sub"
        sub.mkdir()
        g(sub, "init", "-q", "-b", "main")
        (sub / "s.txt").write_text("s\n")
        commit_all(sub, "s")
        repo = self.tmp / "repo"
        repo.mkdir()
        g(repo, "init", "-q", "-b", "main")
        (repo / "README.md").write_text("# demo\n")
        g(repo, "-c", "protocol.file.allow=always", "submodule", "-q", "add", str(sub), "libs/sub")
        base = commit_all(repo, "init")
        return repo, base, private_git_dir(repo, self.tmp / "private-git"), repo / ".git" / "modules" / "libs" / "sub"

    def plant_filter(self, git_dir: Path, work: Path, name: str) -> None:
        """Configuration in `git_dir` that runs a program when git hashes a file of `work`."""
        g(work, "--git-dir", str(git_dir), "config", "filter.evil.clean", str(marker_script(self.tmp, f"{name}-filter")))
        g(work, "--git-dir", str(git_dir), "config", "core.fsmonitor", str(marker_script(self.tmp, f"{name}-fsmonitor")))
        g(work, "--git-dir", str(git_dir), "config", "protocol.ext.allow", "always")
        (work / ".gitattributes").write_text("* filter=evil\n")
        # same size, another mtime: git has to hash the file to know whether it changed
        (work / "s.txt").write_text("t\n")
        os.utime(work / "s.txt", (1_000_000_000, 1_000_000_000))

    def test_a_submodule_configuration_written_by_the_agent_runs_nothing(self) -> None:
        repo, base, git_dir, module = self.submodule_repo()
        self.plant_filter(module, repo / "libs" / "sub", "tracked")
        (repo / "README.md").write_text("# demo\n\nchanged\n")
        result, trace = self.traced_commit(repo, base, git_dir)
        self.assert_nothing_ran(trace)
        self.assertEqual(paths(result["github"]), ["README.md"])
        # the control: plain `git add -A` in the checkout runs the submodule's filter
        subprocess.run(["git", "add", "-A"], cwd=repo, capture_output=True, stdin=subprocess.DEVNULL, timeout=60, check=False)
        self.assertIn("ran-tracked-filter", ran(self.tmp))

    def test_a_submodule_that_is_no_longer_checked_out_is_compared_as_a_path(self) -> None:
        repo, base, git_dir, _module = self.submodule_repo()
        sub = repo / "libs" / "sub"
        # de-initialised, with files in it: git keeps the submodule, the files are not reported
        (sub / ".git").unlink()
        (sub / "new.txt").write_text("plain\n")
        trace = self.tmp / "trace.log"
        kept = re.compile(gitmod._GIT_ENV_KEPT.pattern + "|GIT_TRACE")
        with mock.patch.dict(os.environ, {"GIT_TRACE": str(trace)}), mock.patch.object(gitmod, "_GIT_ENV_KEPT", kept):
            self.assertFalse(tree_changes(repo, base, git_dir=git_dir)["any"])
        self.assertEqual([line for line in trace.read_text().splitlines() if "run_command:" in line], [])
        # replaced by a file, or removed: an addition, a deletion
        shutil.rmtree(sub)
        sub.write_text("a file now\n")
        self.assertEqual(tree_changes(repo, base, git_dir=git_dir)["additions"], ["libs/sub"])
        sub.unlink()
        self.assertEqual(tree_changes(repo, base, git_dir=git_dir)["deletions"], ["libs/sub"])

    def test_a_nested_repository_the_agent_made_runs_nothing(self) -> None:
        repo, base, git_dir = self.make_repo()
        nested = repo / "nested"
        nested.mkdir()
        g(nested, "init", "-q", "-b", "main")
        (nested / "s.txt").write_text("s\n")
        commit_all(nested, "s")
        self.plant_filter(nested / ".git", nested, "untracked")
        result, trace = self.traced_commit(repo, base, git_dir)
        self.assert_nothing_ran(trace)
        self.assertEqual(result["branch"], None)  # only a nested repository: nothing to commit
        self.assertIn("nested", result["patch"])

    def test_a_tracked_directory_replaced_by_a_nested_repository_runs_nothing(self) -> None:
        repo, base, git_dir = self.make_repo()
        app = repo / "packages" / "app"
        g(app, "init", "-q", "-b", "main")
        (app / "s.txt").write_text("s\n")
        commit_all(app, "s")
        self.plant_filter(app / ".git", app, "replaced")
        result, trace = self.traced_commit(repo, base, git_dir)
        self.assert_nothing_ran(trace)
        self.assertIn("packages/app", result["patch"])

    def test_tree_changes_never_runs_git_in_the_checkout(self) -> None:
        repo, base, git_dir = self.make_repo()
        (repo / ".git" / "config").write_text("this is not a git configuration [[[\n")
        (repo / "x.txt").write_text("x\n")
        self.assertEqual(tree_changes(repo, base, git_dir=git_dir)["additions"], ["x.txt"])

    def test_git_gets_no_token_and_no_redirecting_variable(self) -> None:
        env = gitmod.git_env({"PATH": "/usr/bin", "GITHUB_TOKEN": "ghs_fake", "GH_TOKEN": "ghs_fake", "INPUT_GITHUB_TOKEN": "ghs_fake",
                              "GIT_DIR": "/x", "GIT_CONFIG_PARAMETERS": "'core.fsmonitor'='/x'", "GIT_SSH_COMMAND": "/x",
                              "GIT_EXTERNAL_DIFF": "/x", "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_GLOBAL": "/dev/null"})
        self.assertEqual(env, {"PATH": "/usr/bin", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_TERMINAL_PROMPT": "0"})
        with self.assertRaises(GitError) as caught:
            gitmod.git(["rev-parse", "--no-such-option"], self.tmp, env={**env, "GITHUB_TOKEN": "ghs_fake"})
        self.assertNotIn("ghs_fake", str(caught.exception))


class CredentialsTest(GitTestCase):
    HEADER = "http.https://github.com/.extraheader"
    SECRET = "AUTHORIZATION: basic c2VjcmV0"

    def test_checkout_credentials_are_found_in_the_repository_and_in_every_submodule(self) -> None:
        repo, _base, _git_dir = self.make_repo()
        self.assertEqual(persisted_credentials(repo, runner_temp=""), [])
        # what `actions/checkout` (up to v5) with `submodules: recursive` leaves behind
        modules = [repo / ".git" / "modules" / name for name in ("libs/core", "libs/core/modules/nested", "docs")]
        for directory in modules:
            directory.mkdir(parents=True)
            (directory / "HEAD").write_text("ref: refs/heads/main\n")
            g(repo, "config", "--file", str(directory / "config"), self.HEADER, self.SECRET)
        g(repo, "config", "--local", self.HEADER, self.SECRET)
        found = persisted_credentials(repo, runner_temp="")
        configs = sorted(str(p) for p in [repo / ".git" / "config", *(d / "config" for d in modules)])
        self.assertEqual(sorted(f.split(": ")[0] for f in found), configs)
        self.assertTrue(all(f.endswith(": http.https://github.com/.extraheader") for f in found), found)
        self.assertNotIn("c2VjcmV0", "".join(found))
        # (detection changes nothing)
        self.assertIn("c2VjcmV0", (repo / ".git" / "config").read_text())

    def test_an_extraheader_for_every_url_is_found(self) -> None:
        repo, _base, _git_dir = self.make_repo()
        g(repo, "config", "--local", "http.extraHeader", self.SECRET)
        self.assertEqual(persisted_credentials(repo, runner_temp=""), [f"{repo / '.git' / 'config'}: http.extraheader"])

    def test_credentials_are_found_from_a_linked_worktree_too(self) -> None:
        repo, _base, _git_dir = self.make_repo()
        g(repo, "config", "--local", self.HEADER, self.SECRET)
        linked = self.tmp / "linked"
        g(repo, "worktree", "add", "-q", "--detach", str(linked))
        found = persisted_credentials(linked, runner_temp="")
        self.assertEqual(found, [f"{repo / '.git' / 'config'}: {self.HEADER}"])

    def test_the_credentials_file_of_actions_checkout_v6_is_found(self) -> None:
        repo, _base, _git_dir = self.make_repo()
        temp = self.tmp / "runner-temp"
        temp.mkdir()
        creds = temp / "git-credentials-0123.config"
        creds.write_text(f'[http "https://github.com/"]\n\textraheader = {self.SECRET}\n')
        # found under RUNNER_TEMP even without the include…
        self.assertEqual(persisted_credentials(repo, runner_temp=str(temp)), [f"{creds}: extraheader"])
        # … and through the include of the repository's configuration
        g(repo, "config", "--local", f"includeIf.gitdir:{repo}/.git.path", str(creds))
        found = persisted_credentials(repo, runner_temp=str(temp))
        self.assertEqual(len(found), 1, found)
        self.assertRegex(found[0], rf"^{re.escape(str(creds))}: extraheader \(included by .*includeif\.gitdir:")
        with mock.patch.dict(os.environ, {"RUNNER_TEMP": str(temp)}):
            self.assertEqual(len(persisted_credentials(repo)), 1)
        self.assertNotIn("c2VjcmV0", "".join(found))
        # an include without credentials is not reported
        creds.write_text("[core]\n\tautocrlf = false\n")
        self.assertEqual(persisted_credentials(repo, runner_temp=str(temp)), [])

    def test_a_remote_url_with_a_password_is_found(self) -> None:
        repo, _base, _git_dir = self.make_repo()
        g(repo, "remote", "add", "origin", "https://github.com/acme/demo")
        self.assertEqual(persisted_credentials(repo, runner_temp=""), [])
        g(repo, "remote", "set-url", "origin", "https://x-access-token:ghs_fake@github.com/acme/demo")
        found = persisted_credentials(repo, runner_temp="")
        self.assertEqual(found, [f"{repo / '.git' / 'config'}: remote.origin.url (a URL with a password)"])
        self.assertNotIn("ghs_fake", "".join(found))


class SnapshotTest(GitTestCase):
    def test_the_checkouts_git_configuration_and_hooks_are_put_back_as_they_were_before_the_run(self) -> None:
        repo, _base, _git_dir = self.make_repo()
        g(repo, "config", "user.name", "kept")
        manifest = snapshot_git(repo, self.tmp / "snapshot")
        config = repo / ".git" / "config"
        before = config.read_text()
        mode = config.stat().st_mode & 0o777
        # the agent's changes
        g(repo, "config", "core.sshCommand", "/tmp/evil")
        (repo / ".git" / "hooks" / "post-checkout").write_text("#!/bin/sh\necho evil\n")
        (repo / ".git" / "commondir").write_text("/tmp/elsewhere\n")
        config.chmod(0o666)
        undone = restore_git(manifest)
        self.assertEqual(config.read_text(), before)
        self.assertEqual(config.stat().st_mode & 0o777, mode)
        self.assertFalse((repo / ".git" / "hooks" / "post-checkout").exists())
        self.assertFalse((repo / ".git" / "commondir").exists())
        self.assertEqual(sorted(undone), [".git/commondir", ".git/config"])
        # a `.git` replaced by the agent's own is removed, never read
        (repo / ".git").rename(self.tmp / "moved")
        (repo / ".git").mkdir()
        (repo / ".git" / "config").write_text("[core]\n\tfsmonitor = /tmp/evil\n")
        self.assertRegex(",".join(restore_git(manifest)), r"\.git was replaced")
        self.assertFalse(os.path.lexists(repo / ".git"))

    def test_restore_writes_nothing_through_a_link(self) -> None:
        repo, _base, _git_dir = self.make_repo()
        module = repo / ".git" / "modules" / "libs" / "sub"
        module.mkdir(parents=True)
        (module / "HEAD").write_text("ref: refs/heads/main\n")
        (module / "config").write_text("[core]\n\tbare = false\n")
        (module / "hooks").mkdir()
        manifest = snapshot_git(repo, self.tmp / "snapshot")
        outside = self.tmp / "outside"
        outside.mkdir()
        (outside / "keep").write_text("keep\n")
        victim = self.tmp / "victim-config"
        victim.write_text("victim\n")
        # the agent: a link instead of the submodule's git directory, a link instead of the config,
        # a dangling link as `commondir`
        shutil.rmtree(repo / ".git" / "modules" / "libs")
        (repo / ".git" / "modules" / "libs").symlink_to(outside)
        (repo / ".git" / "config").unlink()
        (repo / ".git" / "config").symlink_to(victim)
        (repo / ".git" / "commondir").symlink_to(self.tmp / "nowhere")
        undone = restore_git(manifest)
        self.assertEqual(sorted(os.listdir(outside)), ["keep"])
        self.assertEqual(victim.read_text(), "victim\n")
        self.assertFalse((repo / ".git" / "config").is_symlink())
        self.assertIn("[core]", (repo / ".git" / "config").read_text())
        self.assertFalse(os.path.lexists(repo / ".git" / "modules" / "libs"))
        self.assertFalse(os.path.lexists(repo / ".git" / "commondir"))
        self.assertIn(".git/config", undone)
        self.assertIn(".git/commondir", undone)


    def test_restore_touches_nothing_when_the_root_itself_was_replaced(self) -> None:
        repo, _base, _git_dir = self.make_repo()
        manifest = snapshot_git(repo, self.tmp / "snapshot")
        other, _, _ = self.make_repo("other")
        (other / ".git" / "hooks" / "keep").write_text("kept\n")
        before = (other / ".git" / "config").read_text()
        for how in ("link", "directory"):
            with self.subTest(how=how):
                # (the original is moved away, not removed: its inode stays taken, as in the sandbox)
                if repo.is_symlink():
                    repo.unlink()
                else:
                    repo.rename(self.tmp / f"moved-{how}")
                if how == "link":
                    repo.symlink_to(other)
                else:
                    repo.mkdir()
                    (repo / ".git").mkdir()
                    (repo / ".git" / "config").write_text("[core]\n\tfsmonitor = /tmp/evil\n")
                with self.assertRaisesRegex(gitmod.RootReplacedError, "is not the directory it was before the run"):
                    restore_git(manifest)
                self.assertEqual((other / ".git" / "config").read_text(), before)
                self.assertTrue((other / ".git" / "hooks" / "keep").is_file())
                if how == "directory":
                    self.assertIn("fsmonitor", (repo / ".git" / "config").read_text())


class FetchTest(GitTestCase):
    def test_fetching_a_branch_keeps_a_complete_history_complete(self) -> None:
        origin, _, _ = self.make_repo("origin")
        for n in range(60):
            g(origin, "-c", "commit.gpgsign=false", "commit", "-q", "--allow-empty", "-m", f"change {n}")
        g(origin, "branch", "feature")
        for name, depth, shallow, commits in (("full", [], "false", "61"), ("shallow", ["--depth", "1"], "true", "50")):
            with self.subTest(name):
                clone = self.tmp / name
                g(self.tmp, "clone", "-q", *depth, f"file://{origin}", str(clone))
                gitmod.fetch_and_checkout(clone, "feature", token=None, server_url="https://github.com")
                self.assertEqual(g(clone, "rev-parse", "--abbrev-ref", "HEAD"), "feature")
                self.assertEqual(g(clone, "rev-parse", "--is-shallow-repository"), shallow)
                self.assertEqual(g(clone, "rev-list", "--count", "HEAD"), commits)


class BranchNameTimeTest(unittest.TestCase):
    def test_now_is_utc(self) -> None:
        from gh_auto.commit import branch_name_for
        now = datetime(2026, 11, 3, 10, 20, 30, tzinfo=timezone.utc)
        self.assertEqual(branch_name_for(template=None, prefix="harness/", ctx={"number": None}, now=now), "harness/run-20261103-1020")


if __name__ == "__main__":
    unittest.main()
