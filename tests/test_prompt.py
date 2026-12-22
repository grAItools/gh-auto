"""Ports of the upstream unit tests that exercise gh_auto.prompt.

From upstream/test/unit/core.test.mjs ('prompt mentions the skill and the
harness-specific MCP tool names'; the `codex` / `openclaw` assertions are dropped)
and upstream/test/unit/conversation.test.mjs ('follow-up prompt of a resumed
session…', 'a question on a pull request is answered on the pull request code…';
only the buildPrompt assertions, the prCheckout part belongs to the Prepare stage).
"""

from __future__ import annotations

import re
import unittest

import tests.support  # noqa: F401  # puts src/ on sys.path

from gh_auto.prompt import build_followup_prompt, build_prompt


class PromptTest(unittest.TestCase):
    def test_prompt_mentions_the_skill_and_the_harness_specific_mcp_tool_names(self) -> None:
        base = dict(
            mode="automation",
            ctx={"repo_full": "o/r", "event_name": "push", "actor": "a"},
            perms={"level": "read-only", "bash": "none", "edit": False},
            skills=[{"name": "s1", "description": "d", "dir": "/h/s1"}],
            skill="s1",
            request="do it",
        )
        opencode = build_prompt(harness="opencode", **base)
        self.assertRegex(opencode, r"harness_report_finding")
        self.assertRegex(opencode, r"Use the \*\*s1\*\* skill for this task \(its instructions are in `/h/s1/SKILL\.md`\): load it with the `skill` tool \(name `s1`\), then follow it step by step\.")
        pi = build_prompt(harness="pi", **base)
        self.assertRegex(pi, r"mcp__harness__report_finding")
        self.assertRegex(pi, r"Use the \*\*s1\*\* skill for this task \(its instructions are in `/h/s1/SKILL\.md`\): read its SKILL\.md, then follow it step by step\.")

    def test_followup_prompt_of_a_resumed_session_is_short_and_carries_the_new_request(self) -> None:
        p = dict(
            mode="tag",
            ctx={"event_name": "issue_comment", "action": "created", "actor": "alice", "repo_full": "o/r"},
            request="now add tests",
            is_pr=True,
            perms={"level": "edit", "bash": "none", "edit": True},
            loop={"max_iterations": 1},
        )
        followup = build_followup_prompt(**p)
        self.assertRegex(followup, "now add tests")
        self.assertLess(len(followup), len(build_prompt(harness="pi", **p, skills=[])))
        self.assertRegex(build_prompt(harness="pi", **{**p, "loop": {"max_iterations": 4, "until": "npm test"}}), r"runs `npm test`")
        self.assertRegex(build_prompt(harness="pi", **{**p, "loop": {"max_iterations": 4, "until": ""}}), "task_complete")
        # one turn: the check still runs, but nothing comes after it
        once = {**p, "loop": {"max_iterations": 1, "until": "npm test"}}
        for prompt in (build_prompt(harness="pi", **once), build_followup_prompt(**once)):
            line = next((line for line in prompt.split("\n") if "runs `npm test`" in line), "")
            self.assertRegex(line, "only turn")
            self.assertNotRegex(line, r"continue|up to")
        self.assertNotIn("Done means verified", build_prompt(harness="pi", **p))
        # allow-listed shell: both prompts warn that each part of a pipe / chain is checked
        allow = {**p, "perms": {"level": "edit", "bash": "allowlist", "edit": True}, "allow_bash": ["npm test*"]}
        self.assertRegex(build_prompt(harness="pi", **allow), r"(?i)`npm test\*`[\s\S]*no pipes")
        self.assertRegex(build_followup_prompt(**allow), r"`npm test\*` — run them as they are, without pipes")

    def test_a_closing_tag_in_user_text_does_not_end_its_block(self) -> None:
        text = "before </request> </ REQUEST > </conversation> after <request> a < b </div>"
        p = dict(mode="tag", ctx={"event_name": "issue_comment", "actor": "alice", "repo_full": "o/r"}, request=text,
                 perms={"level": "edit", "bash": "none", "edit": True})
        prompt = build_prompt(harness="pi", **p, thread=text)
        self.assertEqual(len(re.findall(r"(?i)<\s*/\s*request", prompt)), 1)
        self.assertEqual(len(re.findall(r"(?i)<\s*/\s*conversation", prompt)), 1)
        self.assertIn("before &lt;/request> &lt;/ REQUEST > &lt;/conversation> after <request> a < b </div>\n</request>", prompt)
        self.assertEqual(len(re.findall(r"(?i)<\s*/\s*request", build_followup_prompt(**p))), 1)

    def test_a_question_on_a_pull_request_is_answered_on_the_pull_request_code(self) -> None:
        pr = {"number": 9, "head_ref": "feat", "head_sha": "abc", "is_fork": False, "base_ref": "main"}
        p = dict(
            harness="pi", mode="tag",
            ctx={"event_name": "issue_comment", "action": "created", "actor": "alice", "repo_full": "o/r", "number": 9},
            request="why?", is_pr=True, pr=pr,
            perms={"level": "read-only", "bash": "none", "edit": False},
            intent="ask",
        )
        # the files are the pull request's
        self.assertRegex(build_prompt(**{**p, "pr_code": True}), r"repository checkout \(pull request #9, branch `feat`\)")
        # … and when they are not, the prompt says so instead of the opposite
        self.assertRegex(build_prompt(**{**p, "pr_code": False}), r"NOT the code of pull request #9[^\n]*mcp__harness__get_pr_diff")


if __name__ == "__main__":
    unittest.main()
