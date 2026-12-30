"""Tests for gh_auto.commit (and commentable_lines from gh_auto.git).

Ported from upstream test/unit/core.test.mjs ('diff → commentable lines', 'diff
parsing: content that looks like a header, several files, deleted files',
'workflow files are split from the rest of a commit', 'branch names'). Added:
the pull request, the review and the workflow-file fallback of commit_changes,
against the mock GitHub.
"""

from __future__ import annotations

import contextlib
import io
import os
import shutil
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest import mock

import tests.support  # noqa: F401  # puts src/ on sys.path

from gh_auto.commit import (
    branch_name_for,
    commit_changes,
    open_pull_request,
    post_review,
    split_inline_comments,
    split_workflow_changes,
    strip_triggers,
)
from gh_auto.git import commentable_lines, private_git_dir
from gh_auto.github_api import GitHub
from tests.mock_github import MockGitHub

IDENTITY = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
TOKEN = "ghs_fake_token_for_tests"


def quiet() -> contextlib.redirect_stdout[io.StringIO]:
    return contextlib.redirect_stdout(io.StringIO())


class DiffTest(unittest.TestCase):
    def test_diff_to_commentable_lines(self) -> None:
        lines = commentable_lines("diff --git a/f b/f\n--- a/f\n+++ b/f\n@@ -1,3 +1,4 @@\n a\n-b\n+c\n+d\n e\n")
        self.assertEqual(sorted(lines["f"]), [1, 2, 3, 4])

    def test_diff_parsing_content_that_looks_like_a_header_several_files_deleted_files(self) -> None:
        diff = "\n".join([
            "diff --git a/notes.md b/notes.md", "--- a/notes.md", "+++ b/notes.md",
            "@@ -1,2 +1,4 @@", " intro", "++ counter;", "+-- a comment", " outro",  # added lines `+ counter;` and `-- a comment`
            "@@ -10 +12,2 @@", " ten", "+eleven", "\\ No newline at end of file",
            "diff --git a/gone.txt b/gone.txt", "--- a/gone.txt", "+++ /dev/null", "@@ -1,2 +0,0 @@", "-a", "--- b",
            "diff --git a/new.txt b/new.txt", "--- /dev/null", "+++ b/new.txt", "@@ -0,0 +1 @@", "+only",
        ])
        lines = commentable_lines(diff)
        self.assertEqual(list(lines), ["notes.md", "new.txt"])
        self.assertEqual(sorted(lines["notes.md"]), [1, 2, 3, 4, 12, 13])
        self.assertEqual(sorted(lines["new.txt"]), [1])

        split = split_inline_comments([
            {"path": "./notes.md", "line": 3, "body": "a"},  # `./` is how some agents write paths
            {"path": "notes.md", "line": 13, "start_line": 12, "body": "b"},
            {"path": "notes.md", "line": 7, "body": "between the hunks"},
            {"path": "gone.txt", "line": 1, "body": "deleted file"},
        ], lines)
        self.assertEqual([[c["path"], c["line"]] for c in split["inside"]], [["notes.md", 3], ["notes.md", 13]])
        self.assertEqual([c["body"] for c in split["outside"]], ["between the hunks", "deleted file"])

    def test_paths_git_quotes_or_ends_with_a_tab_in_the_diff(self) -> None:
        names = ["a b.txt", "caf\u00e9.txt", "\u00e9 \u00e0.txt", 'q"u\\o.txt', "t\tb.txt", "plain.txt"]
        with tempfile.TemporaryDirectory() as tmp:
            def run(*args: str) -> str:
                return subprocess.run(["git", "-c", "core.quotePath=true", *args], cwd=tmp, check=True, capture_output=True).stdout.decode()
            run("init", "-q")
            for name in names:
                (Path(tmp) / name).write_text("one\n")
            run("add", "-A")
            diff = run("diff", "--cached")
        self.assertIn('+++ "b/caf\\303\\251.txt"', diff)
        self.assertIn("+++ b/a b.txt\t\n", diff)
        self.assertEqual(commentable_lines(diff), {name: {1} for name in names})

    def test_inline_comments_from_the_agent_are_data(self) -> None:
        lines = commentable_lines("+++ b/a.py\n@@ -1 +1,2 @@\n x\n+y\n")
        split = split_inline_comments([
            {"path": "a.py", "line": "2", "body": "a string line, as JSON may give it"},
            {"path": "a.py", "line": 2, "start_line": 9, "body": "a start outside the diff"},
            {"path": None, "line": 1, "body": "no path"},
            {"path": "a.py", "line": "two", "body": "not a number"},
            {"path": "a.py", "line": [1], "body": "an array of one"},
        ], lines)
        self.assertEqual([c["body"] for c in split["inside"]], ["a string line, as JSON may give it", "an array of one"])


class WorkflowAndBranchTest(unittest.TestCase):
    def test_workflow_files_are_split_from_the_rest_of_a_commit(self) -> None:
        split = split_workflow_changes({"additions": ["a.js", ".github/workflows/ci.yml", ".github/dependabot.yml"],
                                        "deletions": [".github/workflows/old.yml", "b.js"], "any": True})
        self.assertEqual(split["workflows"], [".github/workflows/ci.yml", ".github/workflows/old.yml"])
        self.assertEqual(split["kept"]["additions"], ["a.js", ".github/dependabot.yml"])
        self.assertEqual(split["kept"]["deletions"], ["b.js"])

    def test_branch_names(self) -> None:
        now = datetime(2026, 11, 3, 10, 20, 30, tzinfo=timezone.utc)
        self.assertEqual(branch_name_for(template=None, prefix="harness/", ctx={"number": 7, "is_pr": False}, now=now),
                         "harness/issue-7-20261103-1020")
        self.assertEqual(branch_name_for(template="{{prefix}}{{entityNumber}}-{{description}}", prefix="bot/",
                                         ctx={"number": 3, "is_pr": True, "title": "Fix: the Thing!"}, now=now),
                         "bot/3-fix-the-thing")
        # whatever a template or a title holds, the name stays a plain ref name
        self.assertEqual(branch_name_for(template="{{prefix}}//{{ unknown }}{{description}}..", prefix="-/x",
                                         ctx={"number": None, "title": "$(rm -rf /) ~^:?*[\\"}, now=now), "x/rm-rf")

    def test_trigger_phrases_are_whole_tokens(self) -> None:
        self.assertEqual(strip_triggers("hey @harness fix me@harness.dev and @harness-bot", ["@harness"]),
                         "hey  fix me@harness.dev and @harness-bot")
        self.assertEqual(strip_triggers("@Harness go", ["@harness", "@harness go"]), "")
        self.assertEqual(strip_triggers("x", []), "x")


class WithMockGitHub(unittest.TestCase):
    def setUp(self) -> None:
        self.mock = MockGitHub(pr={"number": 5, "head": {"sha": "abc"}}).start()
        self.addCleanup(self.mock.stop)
        self.github = GitHub(TOKEN, api_url=self.mock.url, retry_delay=0.001)
        self.tmp = Path(tempfile.mkdtemp(prefix="gh-auto-commit-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def ctx(self, **over: Any) -> dict[str, Any]:
        return {"owner": "acme", "repo": "demo", "number": 7, "is_pr": False, "actor": "alice", "actor_id": 1,
                "run_url": "https://example/run", "server_url": "https://github.com", "default_branch": "main", "title": "", **over}


class PullRequestAndReviewTest(WithMockGitHub):
    def test_open_pull_request(self) -> None:
        branch = {"name": "harness/issue-7-x", "base": "main", "headline": "pi: fix the thing"}
        with quiet():
            pr = open_pull_request(github=self.github, context={"ctx": self.ctx()}, branch=branch,
                                   final_text="  Done.\n", harness="pi", model="cscs/m")
        self.assertEqual(pr, {"number": 21, "url": "https://github.com/acme/demo/pull/21"})
        body = self.mock.calls[-1]["body"]
        self.assertEqual({k: body[k] for k in ("title", "head", "base", "maintainer_can_modify")},
                         {"title": "fix the thing", "head": "harness/issue-7-x", "base": "main", "maintainer_can_modify": True})
        self.assertEqual(body["body"], "Done.\n\nCloses #7\n\n<sub>Opened by **pi** · `cscs/m` · [job run](https://example/run). "
                                       "Mention the trigger phrase in this pull request to continue the conversation.</sub>")
        with quiet():
            open_pull_request(github=self.github, context={"ctx": self.ctx(number=None, title="x" * 200)}, branch=branch,
                              final_text=None, harness="pi", model="m")
        body = self.mock.calls[-1]["body"]
        self.assertEqual(body["title"], "x" * 120 + "…")
        self.assertTrue(body["body"].startswith("_The agent did not produce a final message._\n\n<sub>"))

    def test_post_review(self) -> None:
        state = self.tmp / "state"
        state.mkdir()
        (state / "pr.diff").write_text("+++ b/a.py\n@@ -1 +1,3 @@\n x\n+y\n+z\n")
        context = {"ctx": self.ctx(is_pr=True), "pr": {"number": 5, "head_sha": "abc"}}
        inline = [{"path": "a.py", "line": 3, "start_line": 2, "body": "range"}, {"path": "./a.py", "line": 1, "body": "one"},
                  {"path": "b.py", "line": 1, "body": "elsewhere"}]
        with quiet():
            result = post_review(github=self.github, context=context, inline=inline, diff_dir=state)
        self.assertEqual(result["posted"], 2)
        self.assertEqual([c["body"] for c in result["outside"]], ["elsewhere"])
        review = self.mock.calls[-1]
        self.assertEqual(review["path"], "/repos/acme/demo/pulls/5/reviews")
        self.assertEqual(review["body"], {"commit_id": "abc", "event": "COMMENT", "body": "", "comments": [
            {"path": "a.py", "line": 3, "side": "RIGHT", "body": "range", "start_line": 2, "start_side": "RIGHT"},
            {"path": "a.py", "line": 1, "side": "RIGHT", "body": "one"}]})
        # no pull request, or nothing to say: no call
        calls = len(self.mock.calls)
        self.assertEqual(post_review(github=self.github, context={"ctx": self.ctx()}, inline=inline, diff_dir=state), {"posted": 0, "outside": []})
        self.assertEqual(len(self.mock.calls), calls)
        # a refused review: the comments come back for the reply
        with quiet() as out:
            refused = post_review(github=self.github, context={**context, "pr": {"number": 6, "head_sha": "abc"}}, inline=inline, diff_dir=state)
        self.assertEqual((refused["posted"], len(refused["outside"])), (0, 3))
        self.assertIn("::warning::Could not post the review (POST /repos/acme/demo/pulls/6/reviews → 404", out.getvalue())

    def test_a_linked_pr_diff_is_not_read(self) -> None:
        state = self.tmp / "state"
        state.mkdir()
        (self.tmp / "elsewhere.diff").write_text("+++ b/a.py\n@@ -1 +1 @@\n+y\n")
        (state / "pr.diff").symlink_to(self.tmp / "elsewhere.diff")
        with quiet():
            result = post_review(github=self.github, context={"ctx": self.ctx(), "pr": {"number": 5, "head_sha": "abc"}},
                                 inline=[{"path": "a.py", "line": 1, "body": "x"}], diff_dir=state)
        self.assertEqual(result["posted"], 0)


class CommitThroughTheMockTest(WithMockGitHub):
    def setUp(self) -> None:
        super().setUp()
        env = mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", **IDENTITY})
        env.start()
        self.addCleanup(env.stop)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        run = lambda *a: subprocess.run(["git", *a], cwd=self.repo, check=True, capture_output=True, stdin=subprocess.DEVNULL, timeout=60)  # noqa: E731
        run("init", "-q", "-b", "main")
        (self.repo / "README.md").write_text("# demo\n")
        (self.repo / ".github" / "workflows").mkdir(parents=True)
        (self.repo / ".github" / "workflows" / "ci.yml").write_text("on: push\n")
        run("add", "-A")
        run("-c", "commit.gpgsign=false", "commit", "-q", "--no-verify", "-m", "init")
        self.base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.repo, check=True, capture_output=True, text=True).stdout.strip()
        self.git_dir = private_git_dir(self.repo, self.tmp / "private-git")
        self.report = self.tmp / "report"
        self.report.mkdir()

    def commit(self) -> tuple[dict[str, Any], str]:
        context = {"harness": "pi", "model": "a/b", "commit_mode": "new-branch", "base_head": self.base, "branch_name": "main",
                   "request": "@harness   fix\n it", "repo_root": str(self.repo), "git_dir": self.git_dir, "ctx": self.ctx()}
        with quiet() as out:
            result = commit_changes(github=self.github, inputs={"trigger_phrases": ["@harness"]}, context=context, report_dir=self.report)
        return result, out.getvalue()

    def test_workflow_files_are_left_out_of_the_commit_the_job_token_cannot_make(self) -> None:
        (self.repo / ".github" / "workflows" / "ci.yml").write_text("on: pull_request\n")
        (self.repo / "README.md").write_text("# demo\n\nchanged\n")
        result, log = self.commit()
        branch = result["branch"]
        self.assertEqual(branch["left_out"], [".github/workflows/ci.yml"])
        self.assertEqual(branch["headline"], "pi: fix it")
        commits = [c for c in self.mock.calls if c["path"] == "/graphql"]
        self.assertEqual(len(commits), 2)
        sent = commits[-1]["body"]["variables"]["input"]
        self.assertEqual([a["path"] for a in sent["fileChanges"]["additions"]], ["README.md"])
        self.assertIn("Left out (workflow files need a token with the workflows permission): .github/workflows/ci.yml", sent["message"]["body"])
        self.assertIn("Co-authored-by: alice <1+alice@users.noreply.github.com>", sent["message"]["body"])
        self.assertIn("::warning::Left 1 workflow file(s) out of the commit", log)
        self.assertIn("Committed c0ffee0 to harness/issue-7-", log)

    def test_only_workflow_files_is_an_error_and_the_new_branch_is_deleted(self) -> None:
        (self.repo / ".github" / "workflows" / "ci.yml").write_text("on: pull_request\n")
        with self.assertRaisesRegex(RuntimeError, r"The agent only changed workflow files \(\.github/workflows/ci\.yml\)"):
            self.commit()
        update = self.mock.calls[-1]["body"]["variables"]["input"]
        self.assertEqual(update["repositoryId"], "R_1")
        self.assertRegex(update["refUpdates"][0]["name"], r"^refs/heads/harness/issue-7-")
        self.assertEqual((update["refUpdates"][0]["beforeOid"], update["refUpdates"][0]["afterOid"]), (self.base, "0" * 40))
        self.assertIn("ci.yml", (self.report / "changes.patch").read_text())


if __name__ == "__main__":
    unittest.main()
