from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.support import fake_adapter

from gh_auto import run as run_stage
from gh_auto.runner import Limits

PROXY = {"AWF_API_PROXY_OPENAI_URL": "http://172.30.0.30:10000", "PATH": "/usr/bin:/bin", "GITHUB_TOKEN": "t", "INPUT_X": "y"}


class RunStageTest(unittest.TestCase):
    def go(self, plan: dict, env: dict[str, str], outbox: str = ""):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            (Path(tmp) / "work").mkdir()
            state.mkdir()
            base = {"harness": "fake", "prefix": "", "model": "m", "work_dir": str(Path(tmp) / "work"),
                    "home": str(Path(tmp) / "home"), "limits": {"max_steps": 50, "timeout_minutes": 1}}
            (state / "plan.json").write_text(json.dumps({**base, **plan}))
            (state / "prompt.md").write_text("do the task")
            if outbox:
                (state / "outbox.jsonl").write_text(outbox)
            counter, args = Path(tmp) / "counter", Path(tmp) / "args"
            full_env = {**PROXY, "FAKE_COUNTER": str(counter), "FAKE_ARGS": str(args), **env}
            with mock.patch.dict(run_stage.get_adapter.__globals__["ADAPTERS"], {"fake": fake_adapter(Path(tmp) / "fake.py")}):
                summary = run_stage.run(state, full_env)
            calls = [json.loads(line) for line in args.read_text().splitlines()] if args.exists() else []
            return summary, calls, json.loads((state / "run.json").read_text())

    def test_single_turn(self) -> None:
        summary, calls, saved = self.go({}, {"FAKE_MODE": "counter"})
        self.assertEqual(summary, saved)
        self.assertEqual((summary["status"], summary["final_text"], summary["loop_result"]), ("success", "turn 1", "single"))
        self.assertTrue(calls[0][-1].startswith(run_stage.TURN_MARKER + "\ndo the task"))

    def test_loop_until_the_check_passes(self) -> None:
        check = 'test "$(cat "$FAKE_COUNTER")" -ge 3'
        summary, calls, _ = self.go({"loop": {"max_iterations": 5, "until": check}}, {"FAKE_MODE": "counter"})
        self.assertEqual((summary["loop_result"], len(summary["iterations"]), summary["final_text"]), ("passed", 3, "turn 3"))
        self.assertIn("completion check", calls[1][-1])
        self.assertIn("(iteration 2 of 5)", calls[1][-1])
        self.assertEqual(calls[1][:2], ["--session", "ses_fake"])  # the same session is resumed

    def test_loop_exhausted(self) -> None:
        summary, _, _ = self.go({"loop": {"max_iterations": 2, "until": "false"}}, {"FAKE_MODE": "counter"})
        self.assertEqual((summary["loop_result"], len(summary["iterations"])), ("exhausted", 2))

    def test_loop_without_check_waits_for_task_complete(self) -> None:
        summary, calls, _ = self.go({"loop": {"max_iterations": 2}}, {"FAKE_MODE": "counter"})
        self.assertEqual(summary["loop_result"], "exhausted")
        self.assertIn("task_complete", calls[1][-1])

    def test_failed_turn_stops_the_loop(self) -> None:
        summary, _, _ = self.go({"loop": {"max_iterations": 3, "until": "true"}}, {"FAKE_MODE": "crash"})
        self.assertEqual((summary["status"], summary["loop_result"], len(summary["iterations"])), ("error", "stopped", 1))

    def test_needs_the_proxy(self) -> None:
        with self.assertRaises(RuntimeError):
            self.go({}, {"AWF_API_PROXY_OPENAI_URL": ""})

    def test_helpers(self) -> None:
        self.assertNotIn("GITHUB_TOKEN", run_stage.sanitized_env(PROXY, {}))
        self.assertNotIn("INPUT_X", run_stage.sanitized_env(PROXY, {}))
        self.assertTrue(run_stage.is_session_id("ses_d840b7800ffe0UK3"))
        self.assertFalse(run_stage.is_session_id("--help"))
        self.assertFalse(run_stage.is_session_id("a\n"))
        self.assertEqual(run_stage.spent_limit(Limits(5, 10), elapsed_min=1, tools=5)[0], "max_steps")
        self.assertEqual(run_stage.spent_limit(Limits(5, 10), elapsed_min=10, tools=0)[0], "timeout")
        self.assertIsNone(run_stage.spent_limit(Limits(5, 10), elapsed_min=1, tools=1))
        code, output = run_stage.run_check("echo hi; exit 3", cwd="/", env={"PATH": "/usr/bin:/bin"})
        self.assertEqual((code, output.strip()), (3, "hi"))
        with tempfile.TemporaryDirectory() as tmp:
            big = Path(tmp) / "p.md"
            big.write_text("é" * 60_000)
            self.assertIn("instructions are in the file", run_stage.argv_prompt(big))


if __name__ == "__main__":
    unittest.main()
