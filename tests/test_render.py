"""Ports of the upstream unit tests that exercise gh_auto.render.

From upstream/test/unit/core.test.mjs ('findings: normalisation, gate, SARIF,
table': the SARIF and table parts, fed the normalised shape directly because
normalisation and the gate live in contract.mjs; 'final comment rendering'),
upstream/test/unit/conversation.test.mjs ('a reply too long for a comment…', 'the job
summary stays under the size the runner accepts', 'a finding title cannot break the
findings table', 'loop and session lines in the reply') and upstream/test/unit/publish.test.mjs
('a truncated execution log does not stop the publish step', at function level: the log
is read with readEvents' rule, one JSON object per line, unparsable lines skipped).
"""

from __future__ import annotations

import json
import re
import unittest

import tests.support  # noqa: F401  # puts src/ on sys.path

from gh_auto.render import (
    COMMENT_LIMIT,
    TRACKING_MARKER,
    final_body,
    findings_table,
    fit_text,
    format_duration,
    loop_line,
    sticky_marker,
    summary_markdown,
    to_sarif,
    transcript_markdown,
    working_body,
)


class FindingsSarifTableTest(unittest.TestCase):
    def test_sarif_and_table(self) -> None:
        # the normalised shape contract.mjs' normalizeFinding produces
        findings = [
            {"file": "a.js", "line": 3, "severity": "error", "message": "boom", "rule": "R1"},
            {"file": "b.js", "severity": "warning", "message": "meh"},
        ]
        sarif = to_sarif(findings, harness="pi", version="1")
        self.assertEqual(sarif["runs"][0]["results"][0]["level"], "error")
        self.assertEqual(sarif["runs"][0]["results"][0]["locations"][0]["physicalLocation"]["region"]["startLine"], 3)
        self.assertRegex(findings_table(findings), r"a\.js:3")

    def test_sarif_locations_are_uris(self) -> None:
        sarif = to_sarif([{"file": "src/a b#é%.js", "severity": "error", "message": "m"}], harness="pi", version="1")
        location = sarif["runs"][0]["results"][0]["locations"][0]["physicalLocation"]["artifactLocation"]
        self.assertEqual(location, {"uri": "src/a%20b%23%C3%A9%25.js"})


class FinalCommentTest(unittest.TestCase):
    def test_final_comment_rendering(self) -> None:
        body = final_body(
            harness="pi", model="a/b", run_url="u",
            run={"duration_ms": 61000, "tools": 2, "cost_known": True, "cost": 0.01},
            status="success", final_text="All good",
            branch={"name": "harness/x", "url": "bu", "created": True, "pr_url": "pu"},
        )
        self.assertRegex(body, "harness-action:tracking")
        self.assertRegex(body, "All good")
        self.assertRegex(body, "Create PR")
        self.assertRegex(body, "1m 1s")

    def test_a_reply_too_long_for_a_comment_is_shortened_without_losing_the_frame(self) -> None:
        long_text = "Intro\n\n```js\n" + "const x = 1;\n" * 8000 + "```\n\nConclusion."  # ~100,000 characters, cut inside the code block
        body = final_body(
            harness="pi", model="m", run_url="u",
            run={"duration_ms": 1000, "tools": 3},
            status="success", final_text=long_text,
            findings=[{"file": "a.js", "line": 1, "severity": "error", "message": "boom"}],
            branch={"name": "b", "url": "bu", "created": True},
        )
        self.assertLessEqual(len(body), COMMENT_LIMIT, str(len(body)))
        self.assertRegex(body, re.compile(r"^<!-- harness-action:tracking -->"))
        self.assertRegex(body, r"truncated \(\d+ more characters\): the full text is in the job summary")
        # the footer is still the last line
        self.assertRegex(body, r"<sub>\*\*pi\*\* · `m` · 1s · 3 tool calls · \[job run\]\(u\)</sub>$")
        self.assertEqual(body.count("<details>"), body.count("</details>"))
        self.assertEqual(len(re.findall(r"^```", body, re.MULTILINE)) % 2, 0)  # the code block the cut fell in is closed
        self.assertRegex(final_body(harness="pi", model="m", run_url="u", status="success", final_text="short"), r"\nshort\n")

    def test_a_progress_text_too_long_for_a_comment_is_shortened_without_losing_the_frame(self) -> None:
        body = final_body(harness="pi", model="m", run_url="u", run={"duration_ms": 1000, "tools": 3}, status="success",
                          final_text="THE REPLY", progress="- [x] step\n" * 10_000)
        self.assertLessEqual(len(body), COMMENT_LIMIT)
        self.assertIn("\nTHE REPLY\n", body)
        self.assertEqual(body.count("<details>"), body.count("</details>"))
        self.assertRegex(body, r"\[job run\]\(u\)</sub>$")

    def test_no_part_of_the_comment_can_push_out_the_frame(self) -> None:
        run = {"duration_ms": 1000, "tools": 3}
        finding = {"file": "a.js", "line": 1, "severity": "error", "message": "boom"}
        comment = {"path": "a.js", "line": 1, "body": "b"}
        paths = [f"dir/{i}.js" for i in range(20_000)]
        parts = {
            "findings": {"findings": [{**finding, "message": "|\U0001f600" * 50_000}, finding] * 20},
            "file of a finding": {"findings": [{**finding, "file": "\u00e9" * 70_000}], "blob_url": "https://x/blob/abc"},
            "long comments": {"outside_diff": [{**comment, "body": "x" * 70_000}] * 3},
            "many comments": {"outside_diff": [comment] * 20_000},
            "branch": {"branch": {"name": "b", "url": "bu", **dict.fromkeys(("skipped", "lfs", "executable", "left_out"), paths)}},
            "check": {"run": {**run, "iterations": [{}], "loop_result": "passed", "loop_until": "x" * 70_000}},
        }
        everything = {key: value for part in parts.values() for key, value in part.items()}
        parts["everything"] = {**everything, "progress": "p" * 70_000, "error_text": "\n" * 70_000}
        for name, part in parts.items():
            for reply in ("THE REPLY", "THE REPLY" + "\U0001f600" * 70_000):
                with self.subTest(part=name, reply=len(reply)):
                    body = final_body(**{"harness": "pi", "model": "m", "run_url": "u", "run": run, "status": "success",
                                         "final_text": reply, **part})
                    self.assertLessEqual(len(body.encode("utf-16-le", "surrogatepass")) // 2, COMMENT_LIMIT)
                    self.assertRegex(body, r"\[job run\]\(u\)</sub>$")
                    self.assertEqual(body.count("<details>"), body.count("</details>"))
                    self.assertIn("\nTHE REPLY", body)
                    self.assertRegex(body, r"more chars\)|\u2026and \d+ more")

    def test_findings_and_comments_that_fit_are_whole(self) -> None:
        message, comment = "m" * 1000, "c" * 1000
        body = final_body(harness="pi", model="m", run_url="u", status="success", final_text="THE REPLY",
                          findings=[{"file": "a.js", "severity": "error", "message": message}] * 30,
                          outside_diff=[{"path": "a.js", "line": 1, "body": comment}] * 20)
        self.assertEqual((body.count(message), body.count(comment)), (30, 20))

    def test_loop_and_session_lines_in_the_reply(self) -> None:
        self.assertEqual(loop_line({"iterations": [{}], "loop_result": "single"}), "")
        self.assertRegex(loop_line({"iterations": [{}, {}], "loop_result": "passed", "loop_until": "npm test"}), r"2 iterations · `npm test` passed")
        self.assertRegex(loop_line({"resumed": True, "iterations": [{}], "loop_result": "single"}), r"continued the conversation")
        body = final_body(
            harness="pi", model="m", run_url="u",
            run={"resumed": True, "iterations": [{}], "loop_result": "single", "duration_ms": 1, "tools": 0},
            status="success", final_text="ok",
            branch={"name": "b", "url": "bu", "created": True, "pull_url": "pu", "pull_number": 21},
        )
        self.assertRegex(body, r"Pull request #21")
        self.assertRegex(body, r"continued the conversation")


class FindingsTableTest(unittest.TestCase):
    def test_a_finding_title_cannot_break_the_table(self) -> None:
        table = findings_table([{"file": "a.js", "line": 1, "severity": "error", "title": "a | b", "message": "c | d\ne"}])
        row = table.split("\n")[2]
        self.assertEqual(len(re.split(r"(?<!\\)\|", row)), 5)  # 3 cells
        self.assertRegex(row, r"\*\*a \\\| b\*\* — c \\\| d e")

    def test_a_file_name_cannot_break_the_table(self) -> None:
        finding = {"file": "a|b (1)\né.js", "line": 1, "severity": "error", "message": "m"}
        for blob_url in (None, "https://example/blob/abc"):
            with self.subTest(blob_url=blob_url):
                lines = findings_table([finding], blob_url=blob_url).split("\n")
                self.assertEqual(len(lines), 3)
                self.assertEqual(len(re.split(r"(?<!\\)\|", lines[2])), 5)  # 3 cells
                self.assertIn(r"`a\|b (1) é.js:1`", lines[2])
        self.assertIn("](https://example/blob/abc/a%7Cb%20%281%29%0A%C3%A9.js#L1)", lines[2])


class SummaryTest(unittest.TestCase):
    def test_the_job_summary_stays_under_the_size_the_runner_accepts(self) -> None:
        run = {"duration_ms": 1000, "tools": 1, "input_tokens": 1, "output_tokens": 1, "cost": 0, "cost_known": False}
        transcript = "é" * 900_000  # 1.8 MB of UTF-8
        summary = summary_markdown(harness="pi", version="1", model="m", mode="automation", status="success",
                                   run=run, final_text="RESULT", findings=[], transcript=transcript)
        self.assertLessEqual(len(summary.encode("utf-8")), 1_000_000, str(len(summary.encode("utf-8"))))
        self.assertRegex(summary, r"### Result\n\nRESULT")
        self.assertRegex(summary, r"truncated: the full log is execution\.jsonl[\s\S]*</details>$")
        huge = summary_markdown(harness="pi", version="1", model="m", mode="automation", status="success",
                                run=run, final_text="x" * 3_000_000, findings=[], transcript=transcript)
        self.assertLessEqual(len(huge.encode("utf-8")), 1_000_000)

    def test_a_truncated_execution_log_does_not_stop_the_publish_step(self) -> None:
        log = (json.dumps({"t": "text", "text": "TRANSCRIPT_LINE"}) + "\n"
               + json.dumps({"t": "tool", "name": "read", "input": {}}) + "\n"
               + '{"t":"text","text":"cut sho')
        events = []  # readEvents: one JSON object per line, unparsable lines skipped
        for line in log.split("\n"):
            if not line:
                continue
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                pass
        self.assertEqual(len(events), 2)
        transcript = transcript_markdown(events)
        self.assertIn("TRANSCRIPT_LINE", transcript)
        self.assertIn("🔧 `read` `{}`", transcript)
        # display_report on: the transcript is in the summary; off: the log is not even read
        shown = summary_markdown(harness="pi", version="1", model="m", mode="automation", status="success", transcript=transcript)
        self.assertIn("TRANSCRIPT_LINE", shown)
        hidden = summary_markdown(harness="pi", version="1", model="m", mode="automation", status="success", transcript="")
        self.assertNotIn("TRANSCRIPT_LINE", hidden)


class MiscTest(unittest.TestCase):
    def test_working_body(self) -> None:
        self.assertEqual(
            working_body("pi", "m", "u"),
            "\n".join([TRACKING_MARKER,
                       '**pi** is working… <img src="https://github.githubassets.com/images/spinners/octocat-spinner-32.gif" width="14" alt="" />',
                       "`m` · [View job run](u)"]),
        )
        sticky = sticky_marker("pi")
        self.assertEqual(sticky, "<!-- harness-action:sticky:pi -->")
        self.assertEqual(working_body("pi", "m", "u", sticky=sticky).split("\n")[1], sticky)

    def test_format_duration_uses_js_rounding(self) -> None:
        self.assertEqual(format_duration(0), "0s")
        self.assertEqual(format_duration(59000), "59s")
        self.assertEqual(format_duration(61000), "1m 1s")
        self.assertEqual(format_duration(500), "1s")    # Math.round(0.5) = 1, Python's round would give 0
        self.assertEqual(format_duration(2500), "3s")   # Math.round(2.5) = 3, Python's round would give 2

    def test_fit_text_closes_the_code_block_the_cut_fell_in(self) -> None:
        text = "```js\n" + "x" * 1000
        self.assertEqual(fit_text(text, 500, "the artifact"),
                         "```js\n" + "x" * 294 + "\n```\n\n_… truncated (706 more characters): the artifact._")
        self.assertEqual(fit_text("short", 500, "the artifact"), "short")


if __name__ == "__main__":
    unittest.main()
