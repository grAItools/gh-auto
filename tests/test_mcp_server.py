"""The harness MCP server: ported from harness-action's test/unit/core.test.mjs ("MCP server", "get_pr_diff")."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.support import ROOT

from gh_auto import mcp_server

HAS_CONTRACT = importlib.util.find_spec("gh_auto.contract") is not None
ENTRY = ROOT / "bin" / "gh-auto-mcp"


def mcp_session(state_dir: str, framing: str, messages: list[dict]) -> str:
    """Runs the real entry point, as a harness starts it, and returns everything it wrote."""
    data = b""
    for message in messages:
        body = json.dumps(message).encode()
        data += f"Content-Length: {len(body)}\r\n\r\n".encode() + body if framing == "header" else body + b"\n"
    done = subprocess.run(  # noqa: S603
        [sys.executable, "-I", "-S", "-B", str(ENTRY)],
        input=data,
        capture_output=True,
        env={"HARNESS_STATE": state_dir, "PATH": "/usr/bin:/bin"},
        timeout=30,
        check=True,
    )
    return done.stdout.decode()


def replies(output: str) -> list[dict]:
    return [json.loads(line) for line in output.strip().splitlines()]


def outbox(state_dir: str) -> list[dict]:
    file = Path(state_dir) / "outbox.jsonl"
    return [json.loads(line) for line in file.read_text().splitlines()] if file.exists() else []


def call(id_: int, name: str, arguments: dict) -> dict:
    return {"jsonrpc": "2.0", "id": id_, "method": "tools/call", "params": {"name": name, "arguments": arguments}}


class ServerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def config(self, config: dict) -> None:
        (Path(self.dir) / "mcp.json").write_text(json.dumps(config))

    def test_framing_outbox_and_tools(self) -> None:
        self.config({"isPR": True, "schema": {"type": "object", "properties": {"ok": {"type": "boolean"}}}})
        messages = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            call(3, "report_finding", {"file": "a", "severity": "error", "message": "m"}),
            call(4, "update_progress", {"markdown": "- [x] é\u2028"}),
        ]
        line = replies(mcp_session(self.dir, "line", messages))
        self.assertEqual(len(line), 4)  # the notification gets no answer
        self.assertEqual(line[0]["result"]["serverInfo"]["name"], "harness")
        self.assertEqual(line[0]["result"]["protocolVersion"], "2025-06-18")
        names = [tool["name"] for tool in line[1]["result"]["tools"]]
        self.assertEqual(
            names, ["update_progress", "report_finding", "read_thread", "get_pr_diff", "add_inline_comment", "submit_structured_output"]
        )
        self.assertEqual(line[2]["result"]["content"][0]["text"], "Finding recorded.")
        header = mcp_session(self.dir, "header", messages[:1])
        self.assertRegex(header, r"^Content-Length: \d+\r\n\r\n\{")
        entries = outbox(self.dir)
        self.assertEqual([e["kind"] for e in entries], ["finding", "progress"])
        self.assertEqual(entries[0]["finding"], {"file": "a", "severity": "error", "message": "m"})
        self.assertRegex(entries[0]["at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")
        # One entry per line, even with a line separator in the agent's text.
        self.assertEqual(len((Path(self.dir) / "outbox.jsonl").read_text(encoding="utf-8").splitlines()), 2)
        self.assertEqual(entries[1]["markdown"], "- [x] é\u2028")

    def test_tools_follow_the_config(self) -> None:
        def names(config: dict) -> list[str]:
            return [tool["name"] for tool in mcp_server.tool_definitions(config)]

        self.assertEqual(names({}), ["update_progress", "report_finding", "read_thread"])
        self.assertIn("get_ci_status", names({"ciStatus": True}))
        self.assertIn("task_complete", names({"loop": True}))
        self.assertNotIn("task_complete", names({"loop": False}))
        self.assertIn("submit_structured_output", names({"schema": {}}))  # an empty schema is one, as in JavaScript

    def test_task_complete_and_read_tools(self) -> None:
        self.config({"loop": True, "isPR": True, "ciStatus": True})
        (Path(self.dir) / "thread.md").write_text("# the thread")
        out = replies(
            mcp_session(
                self.dir,
                "line",
                [
                    call(1, "task_complete", {"summary": "done"}),
                    call(2, "read_thread", {}),
                    call(3, "get_ci_status", {}),
                    call(4, "get_pr_diff", {}),
                ],
            )
        )
        texts = [reply["result"]["content"][0]["text"] for reply in out]
        self.assertEqual(texts, ["Task marked as complete.", "# the thread", "CI status is not available.", "The diff is not available."])
        self.assertEqual([(e["kind"], e["summary"]) for e in outbox(self.dir)], [("complete", "done")])

    def test_errors(self) -> None:
        out = replies(
            mcp_session(
                self.dir,
                "line",
                [
                    call(1, "no_such_tool", {}),
                    {"jsonrpc": "2.0", "id": 2, "method": "sampling/createMessage"},
                    {"jsonrpc": "2.0", "method": "notifications/cancelled"},
                    [{"jsonrpc": "2.0", "id": 3, "method": "ping"}, {"jsonrpc": "2.0", "id": 4, "method": "resources/list"}],
                ],
            )
        )
        self.assertEqual(out[0]["error"]["code"], -32602)
        self.assertEqual(out[1]["error"]["code"], -32601)
        self.assertEqual([out[2]["result"], out[3]["result"]], [{}, {"resources": []}])
        done = subprocess.run(  # noqa: S603
            [sys.executable, "-I", "-S", "-B", str(ENTRY)], input=b"{not json\n", capture_output=True,
            env={"HARNESS_STATE": self.dir}, timeout=30, check=True,
        )
        self.assertEqual(json.loads(done.stdout)["error"]["code"], -32700)

    def test_needs_state_and_isolated_mode(self) -> None:
        done = subprocess.run([sys.executable, "-I", "-S", "-B", str(ENTRY)], input=b"", capture_output=True, env={}, timeout=30)  # noqa: S603
        self.assertEqual(done.returncode, 2)
        done = subprocess.run([sys.executable, str(ENTRY)], input=b"", capture_output=True, env={"HARNESS_STATE": self.dir}, timeout=30)  # noqa: S603
        self.assertEqual(done.returncode, 2)

    def test_split_chunks(self) -> None:
        """A message may arrive in pieces, in either framing."""
        sent: list[bytes] = []
        server = mcp_server.Server(mcp_server.tool_definitions({}), sent.append)
        body = json.dumps({"jsonrpc": "2.0", "id": 7, "method": "ping"}).encode()
        data = f"Content-Length: {len(body)}\r\n\r\n".encode() + body
        for i in range(len(data)):
            server.feed(data[i : i + 1])
        self.assertEqual(sent, [b'Content-Length: 36\r\n\r\n{"jsonrpc":"2.0","id":7,"result":{}}'])
        sent.clear()
        server = mcp_server.Server([], sent.append)
        server.feed(b'{"jsonrpc":"2.0",')
        server.feed(b'"id":1,"method":"ping"}\r\n')
        self.assertEqual(sent, [b'{"jsonrpc":"2.0","id":1,"result":{}}\n'])

    def test_a_message_without_an_id_gets_no_answer(self) -> None:
        sent: list[bytes] = []
        server = mcp_server.Server(mcp_server.tool_definitions({}, mcp_server.State(self.dir)), sent.append)
        for method in ("initialize", "ping", "tools/list", "tools/call", "resources/list", "prompts/list", "unknown"):
            server.handle({"jsonrpc": "2.0", "method": method, "params": {"name": "update_progress", "arguments": {"markdown": "x"}}})
        server.handle({"jsonrpc": "2.0", "method": "tools/call", "params": {"name": "no_such_tool"}})
        self.assertEqual(sent, [])
        self.assertEqual(outbox(self.dir), [])  # (a tool call is a request: without an id it is not run)
        server.handle({"jsonrpc": "2.0", "id": 0, "method": "ping"})
        self.assertEqual(len(sent), 1)

    @unittest.skipUnless(HAS_CONTRACT, "gh_auto.contract is not ported yet")
    def test_structured_output(self) -> None:
        self.config({"schema": {"type": "object", "properties": {"ok": {"type": "boolean"}}}})
        out = replies(mcp_session(self.dir, "line", [call(1, "submit_structured_output", {"ok": True})]))
        self.assertNotIn("isError", out[0]["result"])
        self.assertEqual(json.loads((Path(self.dir) / "structured_output.json").read_text()), {"ok": True})

    @unittest.skipUnless(HAS_CONTRACT, "gh_auto.contract is not ported yet")
    def test_invalid_structured_output_is_refused(self) -> None:
        """An invalid structured output is refused with the reason, so the agent can correct it."""
        self.config({"schema": {"type": "object", "required": ["verdict"], "properties": {"verdict": {"type": "string", "enum": ["pass", "fail"]}}}})
        wrong, missing = (r["result"] for r in replies(mcp_session(self.dir, "line", [call(1, "submit_structured_output", {"verdict": "maybe"}), call(2, "submit_structured_output", {})])))
        self.assertIs(wrong["isError"], True)
        self.assertIn("does not follow the schema", wrong["content"][0]["text"])
        self.assertIn("verdict", missing["content"][0]["text"])
        self.assertFalse((Path(self.dir) / "structured_output.json").exists())
        ok = replies(mcp_session(self.dir, "line", [call(3, "submit_structured_output", {"verdict": "pass"})]))[0]["result"]
        self.assertNotIn("isError", ok)
        self.assertEqual(json.loads((Path(self.dir) / "structured_output.json").read_text()), {"verdict": "pass"})


class PrDiffTest(unittest.TestCase):
    def test_pr_diff(self) -> None:
        """Whole when it fits, one file on request, a file list when it is too large."""

        def section(file: str, body: str) -> str:
            return f"diff --git a/{file} b/{file}\n--- a/{file}\n+++ b/{file}\n@@ -1 +1,2 @@\n a\n+{body}\n"

        diff = section("src/a.js", "x") + section("docs/b.md", "y" * 500) + "diff --git a/gone.txt b/gone.txt\n--- a/gone.txt\n+++ /dev/null\n@@ -1 +0,0 @@\n-z\n"
        self.assertEqual(mcp_server.pr_diff(diff), diff)
        self.assertEqual(mcp_server.pr_diff(diff, path="./src/a.js"), section("src/a.js", "x"))
        self.assertRegex(mcp_server.pr_diff(diff, path="gone.txt"), r"^diff --git a/gone\.txt")
        self.assertRegex(mcp_server.pr_diff(diff, path="nope.js"), r'"nope\.js" is not in the diff[\s\S]*- src/a\.js \(\d+ characters\)[\s\S]*- gone\.txt')
        listing = mcp_server.pr_diff(diff, limit=300)
        self.assertRegex(listing, r"too large to return at once\. It changes 3 file\(s\):\n- src/a\.js")
        self.assertLess(len(listing), 400)
        self.assertRegex(mcp_server.pr_diff(diff, path="docs/b.md", limit=300), r"truncated: \d+ more characters")

    def test_a_renamed_file_has_its_new_name(self) -> None:
        for name, shown in (("new b.txt", "new b.txt"), ("caf\u00e9.txt", '"caf\\303\\251.txt"')):
            diff = f"diff --git a/old.txt b/x\nsimilarity index 100%\nrename from old.txt\nrename to {shown}\n"
            self.assertEqual([file for file, _ in mcp_server.diff_sections(diff)], [name])

    def test_paths_git_quotes_or_ends_with_a_tab_in_the_diff(self) -> None:
        names = ["a b.txt", "caf\u00e9.txt", "\u00e9 \u00e0.txt", 'q"u\\o.txt', "t\tb.txt", "plain.txt"]
        with tempfile.TemporaryDirectory() as tmp:
            def run(*args: str) -> str:
                return subprocess.run(["git", "-c", "core.quotePath=true", *args], cwd=tmp, check=True, capture_output=True).stdout.decode()  # noqa: S603, S607
            run("init", "-q")
            # An empty file has only the `diff --git` line.
            for content in ("one\n", ""):
                for name in names:
                    (Path(tmp) / name).write_text(content)
                run("add", "-A")
                added = run("diff", "--cached")
                deleted = run("diff", "--cached", "-R", "--src-prefix=b/", "--dst-prefix=a/")  # (-R swaps them)
                for diff in (added, deleted):
                    with self.subTest(content=content, deleted=diff is deleted):
                        self.assertIn('diff --git "a/caf\\303\\251.txt" "b/caf\\303\\251.txt"\n', diff)
                        self.assertCountEqual([name for name, _ in mcp_server.diff_sections(diff)], names)
                        self.assertRegex(mcp_server.pr_diff(diff, path="caf\u00e9.txt"), r'^diff --git "a/caf')


if __name__ == "__main__":
    unittest.main()
