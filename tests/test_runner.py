from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.support import fake_adapter

from gh_auto import runner
from gh_auto.runner import Limits, run_harness


class RunnerTest(unittest.TestCase):
    def go(self, mode: str, limits: Limits = Limits(max_steps=200, timeout_minutes=1), full: bool = False):
        with tempfile.TemporaryDirectory() as tmp:
            adapter = fake_adapter(Path(tmp) / "fake.py")
            lines: list[str] = []
            result = run_harness(
                adapter=adapter, argv=adapter.program(""), cwd=tmp, env={**os.environ, "FAKE_MODE": mode, "FAKE_LINE": "300000"},
                execution_file=str(Path(tmp) / "execution.jsonl"), raw_file=str(Path(tmp) / "raw.log"),
                limits=limits, log=lines.append, show_full_output=full,
            )
            self.raw = (Path(tmp) / "raw.log").read_bytes()
            return result, lines, (Path(tmp) / "execution.jsonl").read_text()

    def test_success(self) -> None:
        result, lines, execution = self.go("ok")
        self.assertEqual((result.status, result.exit_code), ("success", 0))
        self.assertEqual((result.acc.final_text, result.acc.tools, result.acc.session_id), ("REPORT DONE", 1, "ses_fake"))
        self.assertIn('"t": "tool"', execution)
        self.assertTrue(any("REPORT DONE" in line for line in lines))

    def test_exit_after_a_finished_turn_is_kept(self) -> None:
        result, lines, _ = self.go("exit-after-answer")
        self.assertEqual((result.status, result.exit_code), ("success", 1))
        self.assertTrue(any("result is kept" in line for line in lines))

    def test_crash(self) -> None:
        result, _, _ = self.go("crash")
        self.assertEqual(result.status, "error")
        self.assertRegex(result.acc.errors[-1], r"exited with code 2: boom")

    def test_provider_error(self) -> None:
        result, _, _ = self.go("provider-error")
        self.assertEqual(result.status, "error")
        self.assertIn("401", result.acc.errors[-1])

    def test_max_steps(self) -> None:
        result, _, _ = self.go("tools", Limits(max_steps=3, timeout_minutes=1))
        self.assertEqual(result.status, "max_steps")
        self.assertIn("max_steps", result.killed_reason or "")

    def test_timeout(self) -> None:
        result, _, _ = self.go("sleep", Limits(max_steps=10, timeout_minutes=0.02))
        self.assertEqual(result.status, "timeout")
        self.assertLess(result.duration_ms, 15_000)

    def test_a_limit_stops_what_the_harness_left_behind(self) -> None:
        result, _, _ = self.go("held-output", Limits(max_steps=10, timeout_minutes=0.05))
        self.assertEqual((result.status, result.acc.final_text), ("timeout", "REPORT DONE"))
        self.assertLess(result.duration_ms, 15_000)

    def test_a_run_without_an_answer_or_a_tool_call_is_an_error(self) -> None:
        result, _, _ = self.go("silent")
        self.assertEqual((result.status, result.exit_code), ("error", 0))
        self.assertIn("without an answer or a tool call", result.acc.errors[-1])
        self.assertEqual(self.go("tool-only")[0].status, "success")  # (the result may be what the tool did)

    def test_a_token_count_that_is_not_a_number_does_not_stop_the_stage(self) -> None:
        result, _, _ = self.go("nan-usage")
        self.assertEqual((result.status, result.acc.final_text), ("success", "REPORT DONE"))
        self.assertEqual((result.acc.input_tokens, result.acc.output_tokens), (0, 0))

    def test_a_line_over_the_limit_is_cut_and_the_run_goes_on(self) -> None:
        with mock.patch.object(runner, "MAX_LINE_BYTES", 10_000):
            result, lines, _ = self.go("long-line")
        self.assertEqual((result.status, result.acc.final_text), ("success", "REPORT DONE"))
        self.assertLess(len(self.raw), 20_000)
        self.assertTrue(any("longer than" in line for line in lines), lines)

    def test_cannot_start(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            adapter = fake_adapter(Path(tmp) / "fake.py")
            result = run_harness(adapter=adapter, argv=["/nonexistent/harness"], cwd=tmp, env={}, raw_file=None,
                                 execution_file=str(Path(tmp) / "e.jsonl"), limits=Limits(1, 1), log=lambda _: None)
            self.assertEqual((result.status, result.exit_code), ("error", 127))

    def test_full_output_suspends_workflow_commands(self) -> None:
        _, lines, _ = self.go("ok", full=True)
        self.assertTrue(lines[0].startswith("::stop-commands::"))
        self.assertEqual(lines[-1], f"::{lines[0].removeprefix('::stop-commands::')}::")

    def test_log_lines_are_single_lines(self) -> None:
        line = runner.describe({"t": "text", "text": "a\n::error::x"})
        self.assertNotIn("\n", line or "")


if __name__ == "__main__":
    unittest.main()
