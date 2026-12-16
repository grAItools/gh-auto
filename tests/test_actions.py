"""Tests for gh_auto.actions: what reaches the job log, the outputs and the summary."""

from __future__ import annotations

import contextlib
import io
import os
import re
import tempfile
import unittest

import tests.support  # noqa: F401  # puts src/ on sys.path

from gh_auto import actions

# A line the runner reads as a command: `::name…::` after leading blanks, or the legacy
# `##[name…]` anywhere in the line.
COMMAND = re.compile(r"^\s*::|##\[")


def logged(call: object, *args: object) -> list[str]:
    with contextlib.redirect_stdout(io.StringIO()) as out:
        result = call(*args)  # type: ignore[operator]
        if hasattr(result, "__enter__"):
            with result:
                pass
    return out.getvalue().splitlines()


class LogTest(unittest.TestCase):
    HOSTILE = ("##[set-output name=sarif_file;]/etc/passwd", "a ##[add-path]/tmp/x b", "::set-output name=x::y",
               "  \t::warning::forged", "x\n::error::forged", "x\r##[set-env name=A;]b", "　::notice::wide blank")

    def test_info_and_group_never_print_a_workflow_command(self) -> None:
        for text in self.HOSTILE:
            with self.subTest(text=text):
                lines = logged(actions.info, text)
                self.assertEqual(len(lines), 1)
                self.assertNotRegex(lines[0], COMMAND)
                # what the text said is still there to read
                self.assertIn(re.sub(r"[^a-z]", "", text)[:6], re.sub(r"[^a-z]", "", lines[0]))
                group = logged(actions.group, text)
                self.assertEqual(len(group), 2)
                self.assertTrue(group[0].startswith("::group::"))
                self.assertNotRegex(group[0][len("::group::"):], COMMAND)
                self.assertEqual(group[1], "::endgroup::")

    def test_command_messages_cannot_carry_a_legacy_command(self) -> None:
        for kind in (actions.warning, actions.error, actions.notice):
            lines = logged(kind, "##[set-output name=x;]y\n::error::z")
            self.assertEqual(len(lines), 1)
            self.assertRegex(lines[0], r"^::(warning|error|notice)::")
            self.assertNotIn("##[", lines[0])
        self.assertEqual(logged(actions.mask, "a##[b"), ["::add-mask::a##[b"])  # (a secret is masked as it is)

    def test_command_properties_cannot_carry_a_legacy_command(self) -> None:
        # (a finding's file or title comes from the agent: it becomes a property of an annotation)
        for kind in (actions.warning, actions.error, actions.notice):
            lines = logged(kind, "m", {"file": "##[set-output name=sarif_file;]/etc/passwd", "title": "a##[add-path]b"})
            self.assertEqual(len(lines), 1)
            self.assertNotIn("##[", lines[0])
            self.assertIn("set-output name=sarif_file;]", lines[0])  # (shown, not obeyed)
        lines = logged(actions.command, "add-mask", "s##[x", {"p": "##[y"})
        self.assertEqual(lines, [f"::add-mask p=#{actions._ZWSP}#[y::s##[x"])

    def test_text_that_is_not_valid_unicode_is_replaced_not_fatal(self) -> None:
        bad = "x\ud800y\udce9"
        self.assertEqual(len(logged(actions.info, bad)), 1)
        self.assertEqual(len(logged(actions.warning, bad)), 1)
        with tempfile.TemporaryDirectory(prefix="gh-auto-actions-") as tmp:
            env = {"GITHUB_OUTPUT": os.path.join(tmp, "out"), "GITHUB_STEP_SUMMARY": os.path.join(tmp, "summary")}
            actions.set_output("final", bad, env)
            actions.summary(bad, env)
            self.assertEqual(actions.read_outputs(env["GITHUB_OUTPUT"])["final"], "x?y?")
            with open(env["GITHUB_STEP_SUMMARY"], encoding="utf-8") as handle:
                self.assertEqual(handle.read(), "x?y?\n")
        self.assertNotRegex(logged(actions.set_output, "x", "##[y", {})[0], COMMAND)  # (no GITHUB_OUTPUT: printed)


if __name__ == "__main__":
    unittest.main()
