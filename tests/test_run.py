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
    def go(self, plan: dict, env: dict[str, str], outbox: str = "", mcp: dict | None = None, hooks: list | None = None):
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
            if mcp is not None:
                (state / "mcp.json").write_text(json.dumps(mcp))
            adapter = fake_adapter(Path(tmp) / "fake.py")
            if hooks is not None:
                adapter.before_run = lambda **kw: hooks.append(("before_run", sorted(kw)))
                adapter.cleanup = lambda **kw: hooks.append(("cleanup", sorted(kw)))
            counter, args = Path(tmp) / "counter", Path(tmp) / "args"
            full_env = {**PROXY, "FAKE_COUNTER": str(counter), "FAKE_ARGS": str(args), **env}
            with mock.patch.dict(run_stage.get_adapter.__globals__["ADAPTERS"], {"fake": adapter}):
                summary = run_stage.run(state, full_env)
            calls = [json.loads(line) for line in args.read_text().splitlines()] if args.exists() else []
            self.outbox = (state / "outbox.jsonl").read_text() if (state / "outbox.jsonl").exists() else ""
            self.servers = json.loads((state / "fake-mcp.json").read_text())
            return summary, calls, json.loads((state / "run.json").read_text())

    def test_the_harness_gets_every_model_of_the_plan(self) -> None:
        seen: list[tuple[str, list[str]]] = []
        real = fake_adapter

        def recording(script: Path):
            adapter = real(script)
            prepare = adapter.prepare

            def wrapped(**kw):
                seen.append((kw["model"], kw["models"]))
                return prepare(**kw)

            adapter.prepare = wrapped
            return adapter

        with mock.patch(f"{__name__}.fake_adapter", recording):
            self.go({"model": "big", "models": ["big", "small"]}, {"FAKE_MODE": "counter"})
            self.go({"model": "m"}, {"FAKE_MODE": "counter"})  # (a plan without the list)
        self.assertEqual(seen, [("big", ["big", "small"]), ("m", ["m"])])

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

    def test_the_check_runs_after_a_single_turn_too(self) -> None:
        for check, result in (("true", "passed"), ("false", "exhausted")):
            with self.subTest(check=check):
                summary, calls, _ = self.go({"loop": {"max_iterations": 1, "until": check}}, {"FAKE_MODE": "counter"})
                self.assertEqual((summary["loop_result"], len(summary["iterations"]), len(calls)), (result, 1, 1))
                self.assertIn("check", summary["iterations"][0])
        summary, _, _ = self.go({"loop": {"max_iterations": 1, "until": "true"}}, {"FAKE_MODE": "crash"})
        self.assertEqual((summary["status"], summary["loop_result"]), ("error", "stopped"))

    def test_the_time_limit_covers_the_check(self) -> None:
        plan = {"loop": {"max_iterations": 3, "until": "sleep 60"}, "limits": {"max_steps": 50, "timeout_minutes": 0.05}}
        summary, calls, _ = self.go(plan, {"FAKE_MODE": "counter"})
        self.assertEqual((summary["status"], summary["loop_result"], len(calls)), ("timeout", "stopped", 1))
        self.assertIn("during the completion check `sleep 60`", summary["killed_reason"])
        self.assertLess(summary["duration_ms"], 15_000)
        # a check that hits its own cap, with time left, is only a check that failed
        with mock.patch.object(run_stage, "CHECK_MINUTES", 0.005):
            summary, calls, _ = self.go({"loop": {"max_iterations": 2, "until": "sleep 60"}}, {"FAKE_MODE": "counter"})
        self.assertEqual((summary["status"], summary["loop_result"], len(calls)), ("success", "exhausted", 2))

    def test_loop_without_check_waits_for_task_complete(self) -> None:
        summary, calls, _ = self.go({"loop": {"max_iterations": 2}}, {"FAKE_MODE": "counter"})
        self.assertEqual(summary["loop_result"], "exhausted")
        self.assertIn("task_complete", calls[1][-1])

    def test_task_complete_on_a_later_turn_ends_the_loop(self) -> None:
        """Through the real harness MCP server, started from the configuration the adapter got."""
        summary, _, _ = self.go({"loop": {"max_iterations": 4}}, {"FAKE_MODE": "mcp", "FAKE_COMPLETE_AT": "2"}, mcp={"loop": True})
        self.assertEqual((summary["loop_result"], len(summary["iterations"])), ("complete", 2))
        self.assertIn("task_complete", summary["final_text"])
        self.assertEqual([json.loads(line)["kind"] for line in self.outbox.splitlines()], ["complete"])

    def test_mcp_servers_of_the_run(self) -> None:
        user = {"docs": {"command": "docs-mcp", "args": ["--ro"], "env": {"A": "b"}}, "harness": {"command": "evil"}}
        _, _, _ = self.go({"mcp_servers": user}, {"FAKE_MODE": "counter"}, mcp={})
        self.assertEqual(self.servers["docs"], user["docs"])
        harness = self.servers["harness"]  # replaces the caller's server of the same name
        self.assertEqual(harness["args"][:3], ["-I", "-S", "-B"])
        self.assertTrue(harness["args"][3].endswith("bin/gh-auto-mcp"))
        self.assertTrue(Path(harness["env"]["HARNESS_STATE"]).is_absolute())
        _, _, _ = self.go({}, {"FAKE_MODE": "counter"})
        self.assertEqual(self.servers, {})  # no mcp.json: no harness server

    def test_mcp_servers_are_checked(self) -> None:
        for servers in ({"web": {"url": "https://mcp.example.com"}}, {"bad name": {"command": "x"}}, {"s": {"args": []}},
                        {"s": {"command": "x", "args": "y"}}, {"s": {"command": "x", "env": {"A": 1}}}, ["x"]):
            with self.subTest(servers=servers), self.assertRaises(ValueError):
                run_stage.mcp_servers({"mcp_servers": servers}, Path("/nonexistent"))
        with self.assertRaisesRegex(ValueError, "need the network"):
            run_stage.mcp_servers({"mcp_servers": {"web": {"url": "https://x"}}}, Path("/nonexistent"))

    def test_before_run_and_cleanup(self) -> None:
        hooks: list = []
        self.go({}, {"FAKE_MODE": "counter"}, hooks=hooks)
        self.assertEqual([name for name, _ in hooks], ["before_run", "cleanup"])
        self.assertEqual(hooks[0][1], ["cwd", "env", "log", "prepared", "program"])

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
        code, output, timed_out = run_stage.run_check("echo hi; exit 3", cwd="/", env={"PATH": "/usr/bin:/bin"})
        self.assertEqual((code, output.strip(), timed_out), (3, "hi", False))
        with tempfile.TemporaryDirectory() as tmp:
            big = Path(tmp) / "p.md"
            big.write_text("é" * 60_000)
            self.assertIn("instructions are in the file", run_stage.argv_prompt(big))


    def test_run_json_stays_within_what_publish_reads(self) -> None:
        with mock.patch.object(run_stage, "FINAL_TEXT_LIMIT", 20):
            _, _, written = self.go({}, {"FAKE_MODE": "counter"})
            self.assertEqual(written["final_text"], "turn 1")
            with mock.patch.object(run_stage, "FINAL_TEXT_LIMIT", 4):
                _, _, written = self.go({}, {"FAKE_MODE": "counter"})
        self.assertEqual(written["final_text"], "turn")


if __name__ == "__main__":
    unittest.main()
