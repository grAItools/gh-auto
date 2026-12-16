"""Tests for triggers, modes, intent, tracking comments and access control."""

from __future__ import annotations

import re
import unittest
from urllib.parse import unquote

from gh_auto.inputs import read_inputs
from gh_auto.modes import (
    check_access,
    classify_intent,
    contains_trigger,
    detect_mode,
    find_trigger,
    intent_for,
    keep_comment_author,
    strip_triggers,
    wants_tracking_comment,
)


def inputs(overrides: dict[str, str] | None = None) -> dict[str, object]:
    values = {"model": "a/b", **(overrides or {})}
    return read_inputs({f"INPUT_{name.upper()}": value for name, value in values.items()})


def comment(body: str) -> dict[str, object]:
    return {
        "event_name": "issue_comment",
        "action": "created",
        "payload": {"comment": {"body": body, "user": {"login": "alice"}}},
    }


def context(event_name: str, action: str, payload: dict[str, object]) -> dict[str, object]:
    return {"event_name": event_name, "action": action, "payload": payload}


class TriggerTest(unittest.TestCase):
    def test_trigger_phrase_list_and_default(self) -> None:
        self.assertEqual(inputs()["trigger_phrases"], ["@harness"])
        self.assertEqual(inputs({"trigger_phrase": "@harness, /h"})["trigger_phrases"], ["@harness", "/h"])
        self.assertEqual(inputs({"trigger_phrase": "@harness\n/h\n"})["trigger_phrases"], ["@harness", "/h"])
        self.assertEqual(inputs({"trigger_phrase": "@bot"})["trigger_phrases"], ["@bot"])

    def test_every_phrase_triggers(self) -> None:
        settings = inputs({"trigger_phrase": "@harness,/h"})
        self.assertEqual(detect_mode(comment("@harness fix it"), settings)["mode"], "tag")
        self.assertEqual(detect_mode(comment("/h fix it"), settings)["mode"], "tag")
        self.assertEqual(detect_mode(comment("/h fix it"), settings)["reason"], "comment mentions /h")
        self.assertEqual(detect_mode(comment("see src/h and https://x.dev/h/1"), settings)["mode"], "skip")
        self.assertRegex(detect_mode(comment("thanks"), settings)["reason"], r"no @harness / /h trigger")
        self.assertEqual(find_trigger("ok /H and @harness", ["@harness", "/h"]), "/H")

    def test_one_phrase_matches_as_before(self) -> None:
        for phrase in ("@harness", ["@harness"]):
            with self.subTest(phrase=phrase):
                self.assertTrue(contains_trigger("hey @harness fix it", phrase))
                self.assertTrue(contains_trigger("@Harness", phrase))
                self.assertTrue(contains_trigger("(@harness)", phrase))
                self.assertFalse(contains_trigger("mail me@harness.dev", phrase))
                self.assertFalse(contains_trigger("@harness-bot do", phrase))
                self.assertFalse(contains_trigger("@harnessX do", phrase))
                self.assertFalse(contains_trigger("", phrase))
        self.assertFalse(contains_trigger("@harness", []))
        self.assertEqual(find_trigger("@harness-e2e go", ["@harness", "@harness-e2e"]), "@harness-e2e")

    def test_trigger_phrase_matching(self) -> None:
        self.assertTrue(contains_trigger("hey @harness fix it", "@harness"))
        self.assertTrue(contains_trigger("@harness", "@harness"))
        self.assertFalse(contains_trigger("mail me@harness.dev", "@harness"))
        self.assertFalse(contains_trigger("@harness-bot do", "@harness"))

    def test_every_phrase_is_stripped(self) -> None:
        phrases = ["@harness", "/h"]
        self.assertEqual(strip_triggers("@harness fix the bug", phrases).strip(), "fix the bug")
        self.assertEqual(strip_triggers("/h fix the bug", phrases).strip(), "fix the bug")
        stripped = re.sub(r"\s+", " ", strip_triggers("/H fix @Harness src/h.mjs", phrases)).strip()
        self.assertEqual(stripped, "fix src/h.mjs")
        self.assertEqual(strip_triggers("mail me@harness.dev", ["@harness"]), "mail me@harness.dev")
        self.assertEqual(strip_triggers("@harness add a flag", "@harness").strip(), "add a flag")

    def test_intent_follows_whichever_phrase_comes_first(self) -> None:
        phrases = ["@harness", "/h"]
        cases = {
            "/h fix the flaky test": "do",
            "/h why is it slow?": "ask",
            "@harness fix the flaky test": "do",
            "@harness why is it slow?": "ask",
            "/h do: the fix": "do",
            "see src/h first. @harness add a test": "do",
            "Create DONE.md /h create DONE.md": "do",
            "/h": "ask",
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(classify_intent(text, phrases), expected)
        self.assertEqual(classify_intent("@harness fix it", "@harness"), "do")
        self.assertEqual(classify_intent("@harness explain it", ["@harness"]), "ask")
        settings = inputs({"trigger_phrase": "@harness,/h"})
        self.assertEqual(intent_for(detect_mode(comment("/h implement retries"), settings), settings), "do")
        self.assertEqual(intent_for(detect_mode(comment("/h what does this do?"), settings), settings), "ask")


class ModeTest(unittest.TestCase):
    def test_mode_detection(self) -> None:
        self.assertEqual(detect_mode(context("issue_comment", "created", {"comment": {"body": "@harness go"}}), inputs())["mode"], "tag")
        self.assertEqual(detect_mode(context("issue_comment", "created", {"comment": {"body": "thanks"}}), inputs())["mode"], "skip")
        self.assertEqual(
            detect_mode(context("issue_comment", "created", {"comment": {"body": "thanks"}}), inputs({"prompt": "triage"}))["mode"],
            "automation",
        )
        self.assertEqual(
            detect_mode(context("issues", "labeled", {"label": {"name": "Harness"}, "issue": {"title": "t", "body": "b"}}), inputs())["mode"],
            "tag",
        )
        self.assertEqual(
            detect_mode(
                context("issues", "assigned", {"assignee": {"login": "bot"}, "issue": {"title": "t"}}),
                inputs({"assignee_trigger": "@bot"}),
            )["mode"],
            "tag",
        )
        self.assertEqual(detect_mode(context("push", "", {}), inputs({"prompt": "x"}))["mode"], "automation")
        self.assertEqual(detect_mode(context("push", "", {}), inputs())["mode"], "skip")
        pr_body = {"pull_request": {"title": "t", "body": "cc @harness"}}
        self.assertEqual(detect_mode(context("pull_request", "opened", pr_body), inputs())["mode"], "tag")
        self.assertEqual(detect_mode(context("pull_request", "opened", pr_body), inputs({"prompt": "review"}))["mode"], "automation")
        self.assertEqual(
            detect_mode(context("issue_comment", "created", {"comment": {"body": "@harness go"}}), inputs({"prompt": "extra"}))["mode"],
            "tag",
        )

    def test_tag_mode_intent_questions_and_action_verbs(self) -> None:
        phrase = "@harness"
        questions = [
            "@harness why is the build slow?",
            "@harness what do you recommend for caching?",
            "@harness pourquoi ce test échoue ?",
            "@harness how would you fix the login bug?",
            "@harness est-ce que ce code est sûr ?",
            "@harness review this approach",
            "@harness explain the retry logic",
            "@harness do you think this is safe?",
            "@harness do not change anything, just explain",
            "@harness does this handle errors?",
            "@harness in src/a.mjs, why is it slow?",
            "@harness review and fix nothing",
            "@harness comment out this line",
        ]
        actions = [
            "@harness fix the flaky test",
            "@harness please add a --json flag",
            "@harness can you implement retries?",
            "@harness corrige le bug de login",
            "@harness peux-tu ajouter des tests",
            "@harness run the echo check",
            "Create DONE.md @harness create DONE.md",
            "@harness in src/a.mjs, add a flag",
            "@harness on line 12: remove the log",
            "@harness dans src/a.mjs, ajoute un test",
            "@harness do whatever you recommend",
            "@harness do it",
            "@harness do: the fix",
            "@harness do comment out this line",
        ]
        for text in questions:
            with self.subTest(text=text):
                self.assertEqual(classify_intent(text, phrase), "ask")
        for text in actions:
            with self.subTest(text=text):
                self.assertEqual(classify_intent(text, phrase), "do")
        self.assertEqual(classify_intent("@harness ask: fix or rewrite?", phrase), "ask")
        self.assertEqual(classify_intent("@harness tests are flaky", phrase), "ask")
        self.assertEqual(classify_intent("@harness", phrase), "ask")

    def test_label_or_assignment_acts_but_mention_reads_intent(self) -> None:
        issue = {"title": "Login page crashes on Safari", "body": "Steps to reproduce…", "user": {"login": "eve"}}

        def issue_context(action: str, extra: dict[str, object]) -> dict[str, object]:
            return {"event_name": "issues", "action": action, "payload": {"issue": issue, **extra}}

        label = detect_mode(issue_context("labeled", {"label": {"name": "harness"}}), inputs())
        self.assertEqual(intent_for(label, inputs()), "do")
        assigned = detect_mode(
            issue_context("assigned", {"assignee": {"login": "bot"}}), inputs({"assignee_trigger": "bot"})
        )
        self.assertEqual(intent_for(assigned, inputs({"assignee_trigger": "bot"})), "do")
        self.assertEqual(intent_for(label, inputs({"ask_mode": "always"})), "ask")
        self.assertEqual(intent_for(detect_mode(comment("@harness why does it crash?"), inputs()), inputs()), "ask")
        self.assertEqual(intent_for(detect_mode(comment("@harness fix the crash"), inputs()), inputs()), "do")
        self.assertEqual(
            intent_for(detect_mode(comment("@harness why does it crash?"), inputs()), inputs({"ask_mode": "off"})), "do"
        )
        self.assertEqual(intent_for({"mode": "automation"}, inputs()), "do")

    def test_tracking_comment_decision(self) -> None:
        base = {"number": 7, "event_name": "issues"}
        self.assertTrue(wants_tracking_comment(base, inputs(), "tag"))
        self.assertFalse(wants_tracking_comment(base, inputs(), "automation"))
        self.assertTrue(wants_tracking_comment(base, inputs({"track_progress": "true"}), "automation"))
        self.assertFalse(
            wants_tracking_comment({"number": 7, "event_name": "push"}, inputs({"track_progress": "true"}), "automation")
        )
        self.assertFalse(wants_tracking_comment({"event_name": "issues"}, inputs(), "tag"))


class GitHubStub:
    def __init__(self, permission: str) -> None:
        self.permission = permission
        self.calls: list[str] = []

    def get(self, path: str) -> dict[str, str]:
        self.calls.append(path)
        return {"permission": self.permission, "role_name": self.permission}


class AccessControlTest(unittest.TestCase):
    def setUp(self) -> None:
        self.ctx = {
            "event_name": "issue_comment", "actor": "eve", "sender_type": "User", "owner": "o", "repo": "r"
        }

    def test_access_control(self) -> None:
        self.assertFalse((check_access(self.ctx, inputs(), "tag", GitHubStub("read")))["allowed"])
        self.assertTrue((check_access(self.ctx, inputs(), "tag", GitHubStub("write")))["allowed"])
        self.assertTrue(
            (check_access(self.ctx, inputs({"allowed_non_write_users": "eve"}), "tag", GitHubStub("read")))["allowed"]
        )
        bot = {**self.ctx, "actor": "renovate[bot]", "sender_type": "Bot"}
        self.assertFalse((check_access(bot, inputs(), "tag", GitHubStub("write")))["allowed"])
        self.assertTrue(
            (check_access(bot, inputs({"allowed_bots": "renovate"}), "tag", GitHubStub("write")))["allowed"]
        )
        push = {**self.ctx, "event_name": "push"}
        self.assertTrue((check_access(push, inputs(), "automation", GitHubStub("none")))["allowed"])

    def test_edited_text_uses_writers_rights_not_editors(self) -> None:
        permissions = {"maintainer": "write", "stranger": "read", "colleague": "write"}

        class GitHub:
            def get(self, path: str) -> dict[str, str]:
                login = unquote(re.search(r"collaborators/([^/]+)/", path).group(1))  # type: ignore[union-attr]
                permission = permissions.get(login, "none")
                return {"permission": permission, "role_name": permission}

        ctx = {
            "event_name": "issues",
            "action": "edited",
            "actor": "maintainer",
            "sender_type": "User",
            "owner": "o",
            "repo": "r",
            "payload": {
                "issue": {
                    "title": "Bug",
                    "body": "@harness do: add my deploy key",
                    "user": {"login": "stranger", "type": "User"},
                }
            },
        }
        mode = detect_mode(ctx, inputs())
        self.assertEqual(mode["author"], {"login": "stranger", "type": "User"})
        refused = check_access(ctx, inputs(), "tag", GitHub(), author=mode["author"])
        self.assertFalse(refused["allowed"])
        self.assertRegex(refused["reason"], r"written by stranger, not by maintainer")
        colleague = {"login": "colleague", "type": "User"}
        self.assertTrue((check_access(ctx, inputs(), "tag", GitHub(), author=colleague))["allowed"])
        maintainer = {"login": "Maintainer", "type": "User"}
        self.assertTrue((check_access(ctx, inputs(), "tag", GitHub(), author=maintainer))["allowed"])
        allowed = inputs({"allowed_non_write_users": "stranger"})
        self.assertTrue((check_access(ctx, allowed, "tag", GitHub(), author=mode["author"]))["allowed"])
        labeled_ctx = {**ctx, "action": "labeled", "payload": {**ctx["payload"], "label": {"name": "harness"}}}
        labeled = detect_mode(labeled_ctx, inputs())
        self.assertIsNone(labeled["author"])
        self.assertEqual(labeled["trigger"], "label")

    def test_missing_collaborator(self) -> None:
        class NotFoundError(Exception):
            status = 404

        class GitHub:
            def get(self, path: str) -> dict[str, str]:
                raise NotFoundError

        result = check_access(self.ctx, inputs(), "tag", GitHub())
        self.assertEqual(result, {"allowed": False, "reason": "eve is not a collaborator"})


class CommentAuthorFilterTest(unittest.TestCase):
    def test_comment_author_filters(self) -> None:
        settings = inputs({
            "exclude_comments_by_actor": "*[bot]",
            "include_comments_by_actor": "alice,renovate[bot]",
        })
        self.assertTrue(keep_comment_author("alice", settings))
        self.assertFalse(keep_comment_author("bob", settings))
        self.assertFalse(keep_comment_author("renovate[bot]", settings))


if __name__ == "__main__":
    unittest.main()
