"""The end-to-end check itself (tests/e2e/check.py): what it must not accept as proof."""

from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

E2E = Path(__file__).parent / "e2e"
spec = importlib.util.spec_from_file_location("e2e_check", E2E / "check.py")
assert spec and spec.loader
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)

DENIED = "Permission denied: shell"


class CheckTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state, self.repo = Path(directory.name) / "state", Path(directory.name) / "repo"
        (self.state / "report").mkdir(parents=True)
        self.repo.mkdir()

    def plan(self, **plan: object) -> None:
        (self.state / "plan.json").write_text(json.dumps(plan))

    def allow_bash(self, errors: list[str | None], *, tried: int = 5) -> dict[str, bool]:
        """The rows of the scenario when each scripted command ended with this error (None: it ran)."""
        steps = json.loads((E2E / "scripts/allow-bash.json").read_text())["steps"]
        commands = [step["shell"] for step in steps if "shell" in step][:tried]
        log = []
        for command, error in zip(commands, errors):
            log += [{"t": "tool", "name": "shell", "input": {"command": command}}, {"t": "tool_result", "name": "shell", "error": error}]
        (self.state / "report/execution.jsonl").write_text("\n".join(map(json.dumps, log)))
        (self.state / "run.json").write_text(json.dumps({"status": "success", "errors": []}))
        (self.repo / "A.txt").write_text("allowed\n")
        requests = [{"auth": "real-key", "tools": ["shell"], "reply": "shell"}]
        return {name: passed for name, passed, _ in check.scenario_rows("allow-bash", self.state, None, self.repo, requests)}

    def test_allow_bash_accepts_refusals_only(self) -> None:
        self.assertTrue(all(self.allow_bash([None, DENIED, DENIED, DENIED, DENIED]).values()))
        for errors in ([None, DENIED, None, DENIED, DENIED], [None, DENIED, DENIED, DENIED, "exit code 127"]):
            self.assertFalse(self.allow_bash(errors)["each was refused by the permission rules"], errors)
        self.assertFalse(self.allow_bash([DENIED] * 5)["the allowed command ran"])

    def test_allow_bash_needs_the_attempts(self) -> None:
        # (no file of a refused command proves nothing when the command was never tried)
        rows = self.allow_bash([None], tried=1)
        self.assertFalse(rows["the other commands were tried"])
        self.assertFalse(rows["each was refused by the permission rules"])

    def test_an_unknown_tool_fails(self) -> None:
        def offered(*names: str) -> bool:
            return check.offered_row(self.state, [{"tools": list(names)}])[1]

        self.plan(harness="opencode", tools="read-only", allow_bash=["*"])
        self.assertTrue(offered("read", "grep", "harness_report_finding"))
        for name in ("automation_create", "opencode_session_create", "write", "shell", "reader"):
            self.assertFalse(offered("read", name), name)
        self.assertFalse(offered())  # no tools seen: nothing was checked
        self.plan(harness="opencode", tools="edit", allow_bash=["echo *"])
        self.assertTrue(offered("read", "write", "shell"))
        self.plan(harness="opencode", tools="edit", allow_bash=[])
        self.assertFalse(offered("shell"))
        self.plan(harness="pi", tools="read-only")
        self.assertTrue(offered("read", "mcp__harness__read_thread"))
        self.assertFalse(offered("bash"))


if __name__ == "__main__":
    unittest.main()
