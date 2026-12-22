"""Replays harness-action's recorded harness output through the adapters."""

from __future__ import annotations

import json
import re
import unittest

from tests.support import FIXTURES

from gh_auto.adapters import get_adapter
from gh_auto.events import Accumulator


def replay(harness: str, name: str) -> Accumulator:
    adapter, acc = get_adapter(harness), Accumulator()
    for line in (FIXTURES / name).read_text(encoding="utf-8").split("\n"):
        if line.strip().startswith("{"):
            for event in adapter.parse(json.loads(line)):
                acc.push(event)
    return acc


class FixtureTest(unittest.TestCase):
    def test_tool_runs(self) -> None:
        for harness in ("pi", "opencode"):
            with self.subTest(harness):
                acc = replay(harness, f"{harness}-tools.jsonl")
                self.assertIn("ECHO_DONE", acc.final_text)
                self.assertEqual(acc.tools, 2, acc.tool_calls)
                self.assertTrue(any("report_finding" in name for name in acc.tool_calls))
                self.assertGreater(acc.input_tokens, 0)
                self.assertEqual(acc.errors, [])
                self.assertTrue(acc.session_id)

    def test_provider_errors(self) -> None:
        for harness in ("pi", "opencode"):
            with self.subTest(harness):
                acc = replay(harness, f"{harness}-error.jsonl")
                self.assertGreaterEqual(len(acc.errors), 1)
                self.assertRegex(acc.errors[-1], re.compile("401|auth|Unauthorized|sign in", re.I))

    def test_unknown_shapes_are_ignored(self) -> None:
        for harness in ("pi", "opencode"):
            adapter = get_adapter(harness)
            for obj in ({}, {"type": "tool_use"}, {"type": "message_end"}, {"type": "error"}, {"type": "text", "part": 3}):
                self.assertIsInstance(adapter.parse(obj), list)


class UsageTest(unittest.TestCase):
    def test_token_counts_that_are_not_numbers_count_as_zero(self) -> None:
        acc = Accumulator()
        for value in (float("nan"), float("inf"), -3, "12", None, [1], True, 1e400):
            acc.push({"t": "usage", "input": value, "output": value})
        acc.push({"t": "usage", "input": 5, "output": 7.9})
        self.assertEqual((acc.input_tokens, acc.output_tokens), (5, 7))


if __name__ == "__main__":
    unittest.main()
