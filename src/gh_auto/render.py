"""Everything that turns a run into Markdown / SARIF.

Ported from harness-action (src/publish/render.mjs). Standard library only.

Dict keys are snake_case: a finding is
``{"file", "line", "end_line", "severity", "title", "message", "rule"}``, the run
summary is the one ``run.py`` writes to ``run.json`` (``duration_ms``,
``loop_result``, …), a branch carries ``name``/``url``/``created``/``commit_url``/
``pull_url``/``pull_number``/``pr_url``/``skipped``/``lfs``/``executable``/``modes``/``left_out``.

Lengths follow JavaScript (UTF-16 code units, an emoji is 2), so truncation cuts
where upstream does; job summary limits are UTF-8 bytes, as on the runner.
Inputs can come from an untrusted agent: only interpolated into text, never executed.
"""

from __future__ import annotations

import builtins
import json
import math
import re
from decimal import Decimal, ROUND_HALF_UP
from typing import Any
from urllib.parse import quote

from .jscompat import js_trim as _js_trim
from .jscompat import truncate as _truncate
from .jscompat import u16_slice as _u16_slice
from .jscompat import u16len as _u16len

TRACKING_MARKER = "<!-- harness-action:tracking -->"
COMMENT_LIMIT = 64_000  # a comment holds 65,536 characters
PROGRESS_LIMIT = 16_000  # its share of a comment
REPLY_SHARE = 8_000  # kept for the reply when findings and review comments are long
PATHS_LIMIT = 2_000  # of one list of paths
SUMMARY_LIMIT = 1_000_000  # bytes; the runner's limit is 1 MiB per step

SEV_ICON = {"error": "🔴", "warning": "🟠", "notice": "🔵"}
STATUS = {"success": "✅", "error": "❌", "timeout": "⏱️", "budget": "💸", "max_steps": "🛑"}


def sticky_marker(id: str) -> str:
    """The HTML comment marker that pins a sticky comment to its run."""
    return f"<!-- harness-action:sticky:{id} -->"


def _to_fixed(value: float, digits: int) -> str:
    """JS `Number.prototype.toFixed`: round-half-up on the exact binary value."""
    return str(Decimal(value).quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP))


def _js_number(value: Any) -> Any:
    # JS has one number type: JSON.parse('1.0') stringifies back as '1'.
    if isinstance(value, bool) or value is None or isinstance(value, str):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() and abs(value) < 1e21 else value
    if isinstance(value, list):
        return [_js_number(v) for v in value]
    if isinstance(value, dict):
        return {k: _js_number(v) for k, v in value.items()}
    return value


def _js_json(value: Any, indent: int | None = None) -> str:
    """`JSON.stringify`: non-ASCII kept as-is, compact or with `indent` spaces."""
    if indent is None:
        return json.dumps(_js_number(value), ensure_ascii=False, separators=(",", ":"))
    return json.dumps(_js_number(value), ensure_ascii=False, indent=indent)


def _fit_bytes(text: str, max_bytes: int, where: str) -> str:
    """`text` cut to `max_bytes` of UTF-8 (limits of the job summary are in bytes)."""
    data = text.encode("utf-8", "surrogatepass")
    if len(data) <= max_bytes:
        return text
    kept = data[: max(0, max_bytes - 300)].decode("utf-8", "replace")
    kept = re.sub("\ufffd+$", "", kept)
    return f"{kept}\n\n…truncated: {where}."


def working_body(harness: str, model: str, run_url: str, marker: str = TRACKING_MARKER, sticky: str | None = None) -> str:
    """The body of the tracking comment while the run is in progress."""
    lines = [
        marker,
        sticky if sticky is not None else "",
        f'**{harness}** is working… <img src="https://github.githubassets.com/images/spinners/octocat-spinner-32.gif" width="14" alt="" />',
        "",
        f"`{model}` · [View job run]({run_url})",
    ]
    return "\n".join(line for line in lines if line != "")


def format_duration(ms: float) -> str:
    """`61000` → ``1m 1s``; JS `Math.round` semantics (half up, not banker's)."""
    if not ms:
        return "0s"
    s = math.floor(ms / 1000 + 0.5)
    return f"{s // 60}m {s % 60}s" if s >= 60 else f"{s}s"


def footer(*, harness: str, model: str, run: dict[str, Any] | None, run_url: str) -> str:
    """The `<sub>` line at the end of every comment: harness, model, run stats, job link."""
    bits = [f"**{harness}**", f"`{model}`"]
    if run:
        bits.append(format_duration(run.get("duration_ms")))
        if run.get("cost_known"):
            bits.append(f"${_to_fixed(run.get('cost') or 0, 4)}")
        tools = run.get("tools")
        bits.append(f"{tools} tool call{'s' if tools != 1 else ''}")
    bits.append(f"[job run]({run_url})")
    return f"<sub>{' · '.join(bits)}</sub>"


def _fit_lines(lines: list[str], max: int) -> list[str]:
    """`lines` when they fit in `max` UTF-16 code units (one more per line), otherwise the first
    ones that do, each cut to an equal share (300 at least) with a note."""
    if sum(_u16len(line) + 1 for line in lines) <= max:
        return lines
    share = builtins.max(300, max // len(lines)) - 30  # (the note and the newline)
    kept: list[str] = []
    for line in lines:
        line = _truncate(line, share)
        max -= _u16len(line) + 1
        if max < 0:
            break
        kept.append(line)
    return kept


def findings_table(findings: list[dict[str, Any]], max: int = 30, blob_url: str | None = None, limit: int | None = None) -> str:
    """A Markdown table of findings; pipes and newlines in the text cannot break it. `limit`: its
    length at most, in UTF-16 code units."""
    if not findings:
        return ""
    rows = []
    for f in findings[:max]:
        file, line = f.get("file"), f.get("line")
        if file:
            loc = f"{file}:{line}" if line else str(file)
        else:
            loc = "—"
        loc = loc.replace("|", "\\|").replace("\n", " ")
        if blob_url and file:
            frag = (f"#L{line}" + (f"-L{f.get('end_line')}" if f.get("end_line") else "")) if line else ""
            link = f"[`{loc}`]({blob_url}/{quote(str(file))}{frag})"
        else:
            link = f"`{loc}`"
        text = (f"**{f['title']}** — " if f.get("title") else "") + str(f.get("message") or "")
        text = text.replace("|", "\\|").replace("\n", " ")
        rows.append(f"| {SEV_ICON.get(f.get('severity'), 'undefined')} {f.get('severity')} | {link} | {text} |")
    if limit is not None:
        rows = _fit_lines(rows, limit - 150)  # (the table's header and the note)
    more = f"\n\n…and {len(findings) - len(rows)} more (see the job summary / artifact)." if len(findings) > len(rows) else ""
    return f"| Severity | Location | Finding |\n|---|---|---|\n" + "\n".join(rows) + more


def _list(paths: list[str]) -> str:
    kept = _fit_lines(paths, PATHS_LIMIT)
    return ", ".join(f"`{p}`" for p in kept) + (f" …and {len(paths) - len(kept)} more" if len(paths) > len(kept) else "")


def final_body(*, harness: str, model: str, run_url: str, status: str,
               run: dict[str, Any] | None = None, final_text: str | None = None,
               progress: str | None = None, branch: dict[str, Any] | None = None,
               findings: list[dict[str, Any]] | None = None, outside_diff: list[dict[str, Any]] | None = None,
               blob_url: str | None = None, error_text: str | None = None, review: int | None = None,
               marker: str = TRACKING_MARKER, sticky: str | None = None) -> str:
    """The final tracking comment: marker, headline, error, progress, branch, findings, footer."""
    findings = findings if findings is not None else []
    outside_diff = outside_diff if outside_diff is not None else []
    L = [marker]
    if sticky:
        L.append(sticky)
    icon = STATUS.get(status, "❔")
    if status == "success":
        head = f"{icon} **{harness}** finished"
    elif status == "error":
        head = f"{icon} **{harness}** failed"
    else:
        head = f"{icon} **{harness}** stopped ({status.replace('_', ' ', 1)})"
    L.append(f"{head} · [View job run]({run_url})")
    if error_text:
        L.append("")
        L.append("> " + _truncate(error_text, 1500).replace("\n", "\n> "))
    if progress:
        L.extend(["", "<details><summary>Progress</summary>", "",
                  fit_text(progress, PROGRESS_LIMIT, "too long for a comment"), "", "</details>"])
    if branch:
        if branch.get("pull_url"):
            pr = f" · [**Pull request #{branch.get('pull_number')} ➔**]({branch.get('pull_url')})"
        elif branch.get("pr_url"):
            pr = f" · [**Create PR ➔**]({branch.get('pr_url')})"
        else:
            pr = ""
        commit = f" · [commit]({branch['commit_url']})" if branch.get("commit_url") else ""
        L.append("")
        L.append(f"🌿 {'New branch' if branch.get('created') else 'Pushed to'} [`{branch.get('name')}`]({branch.get('url')}){commit}{pr}")
        if branch.get("skipped"):
            L.append("")
            L.append(f"> ⚠️ Not committed — symbolic links and nested repositories cannot be committed through the API: {_list(branch['skipped'])}. They are in `changes.patch` (report artifact).")
        if branch.get("lfs"):
            L.append("")
            L.append(f"> ⚠️ Not committed — tracked by Git LFS, which the API cannot write to: {_list(branch['lfs'])}. They are in `changes.patch` (report artifact).")
        if branch.get("executable"):
            L.append("")
            L.append(f"> ⚠️ Committed without the executable bit (the API sets no file mode): {_list(branch['executable'])}. Restore it with `git update-index --chmod=+x`.")
        lost_modes = [f for f in branch.get("modes") or [] if f not in (branch.get("executable") or [])]
        if lost_modes:
            L.append("")
            L.append(f"> ⚠️ Mode change not committed (the API sets no file mode): {_list(lost_modes)}. It is in `changes.patch` (report artifact).")
        if branch.get("left_out"):
            L.append("")
            L.append(f"> ⚠️ Not committed — the job token cannot change workflow files: {_list(branch['left_out'])}. They are in `changes.patch` (report artifact); a GitHub App token with the *workflows* permission as `github_token` can commit them.")
    if review:
        L.append("")
        L.append(f"💬 Posted a review with {review} inline comment{'s' if review != 1 else ''}.")
    loop_text = loop_line(run)
    if loop_text:
        L.append("")
        L.append(loop_text)
    L.extend(["", "---", ""])
    head2 = "\n".join(L)
    raw = final_text if isinstance(final_text, str) else ""
    reply = _js_trim(raw) or "_The agent did not produce a final message._"
    foot = footer(harness=harness, model=model, run=run, run_url=run_url)
    comments = [f"- `{c.get('path')}:{c.get('line')}` — {str(c.get('body') or '').replace(chr(10), ' ')}" for c in outside_diff]
    # What the findings and the comments may take together (400: the lines around them).
    room = COMMENT_LIMIT - _u16len(head2) - _u16len(foot) - min(_u16len(reply), REPLY_SHARE) - 400
    T = []
    if findings:
        table = findings_table(findings, blob_url=blob_url,
                               limit=room - min(sum(_u16len(line) + 1 for line in comments), room // 2))
        room -= _u16len(table)
        T.extend(["", f"<details><summary>{len(findings)} finding{'s' if len(findings) != 1 else ''}</summary>", "", table, "", "</details>"])
    if outside_diff:
        T.extend(["", "<details><summary>Review comments outside the diff</summary>", ""])
        shown = _fit_lines(comments, room)
        T.extend(shown)
        if len(comments) > len(shown):
            T.extend(["", f"…and {len(comments) - len(shown)} more (too long for a comment)."])
        T.extend(["", "</details>"])
    T.extend(["", foot])
    tail = "\n".join(T)
    # Too long: shorten the reply, not the body, which would lose the footer and leave a <details> open.
    text = fit_text(reply, COMMENT_LIMIT - _u16len(head2) - _u16len(tail) - 2, "the full text is in the job summary")
    return _truncate(f"{head2}\n{text}\n{tail}", COMMENT_LIMIT)


def fit_text(text: str, max: int, where: str) -> str:
    """`text` cut to `max` UTF-16 code units, with a note, and a code block left open by the cut closed."""
    units = _u16len(text)
    if units <= max:
        return text
    keep = builtins.max(0, max - 200)
    kept = _u16_slice(text, keep)
    open_fence = len(re.findall(r"^```", kept, re.MULTILINE)) % 2 == 1
    return f"{kept}{'\n```' if open_fence else ''}\n\n_… truncated ({units - keep} more characters): {where}._"


def loop_line(run: dict[str, Any] | None) -> str:
    """``🔁 3 iterations · `npm test` passed`` / ``↺ continued the conversation``."""
    if not run:
        return ""
    bits = []
    if run.get("resumed"):
        bits.append("↺ continued the conversation")
    n = len(run.get("iterations") or [])
    result = run.get("loop_result")
    if result and result != "single":
        until = _truncate(run.get("loop_until"), 300)
        outcome = {
            "passed": f"`{until}` passed",
            "complete": "task_complete called",
            "exhausted": f"`{until}` still failing" if until else "not declared complete",
            "stopped": "stopped",
        }.get(result, result)
        bits.append(f"🔁 {n} iteration{'s' if n != 1 else ''} · {outcome}")
    return " · ".join(bits)


def summary_markdown(*, harness: str, version: Any, model: str, mode: str, status: str,
                     run: dict[str, Any] | None = None, final_text: str | None = None,
                     findings: list[dict[str, Any]] | None = None, branch: dict[str, Any] | None = None,
                     structured: Any = None, transcript: str | None = None,
                     error_text: str | None = None, blob_url: str | None = None) -> str:
    """The job summary (step summary): header table, result, findings, structured output, transcript."""
    L: list[str] = []
    L.append(f"## {STATUS.get(status, '❔')} harness-action — {harness}")
    L.append("")
    L.append("| | |")
    L.append("|---|---|")
    L.append(f"| Harness | `{harness}@{_u16_slice(str(version), 12)}` |")
    L.append(f"| Model | `{model}` |")
    L.append(f"| Mode | {mode} |")
    L.append(f"| Status | {status} |")
    if run:
        L.append(f"| Duration | {format_duration(run.get('duration_ms'))} |")
        L.append(f"| Tool calls | {run.get('tools')} |")
        L.append(f"| Tokens | {run.get('input_tokens')} in / {run.get('output_tokens')} out |")
        L.append(f"| Cost | {'$' + _to_fixed(run.get('cost') or 0, 4) if run.get('cost_known') else 'not reported by this harness'} |")
    if run and (len(run.get("iterations") or []) > 1 or run.get("resumed")):
        L.append(f"| Loop / session | {loop_line(run)} |")
    if branch:
        L.append(f"| Branch | [`{branch.get('name')}`]({branch.get('url')}) |")
    if branch and branch.get("pull_url"):
        L.append(f"| Pull request | [#{branch.get('pull_number')}]({branch.get('pull_url')}) |")
    elif branch and branch.get("pr_url"):
        L.append(f"| Pull request | [Create PR ➔]({branch.get('pr_url')}) |")
    L.append("")
    if error_text:
        L.append("> [!WARNING]\n> " + _truncate(error_text, 2000).replace("\n", "\n> "))
        L.append("")
    # The runner refuses a step summary over 1 MiB whole: each part has a share of SUMMARY_LIMIT,
    # and the transcript, which grows without bound, takes what is left.
    if final_text:
        L.extend(["### Result", "", _fit_bytes(_js_trim(final_text), int(SUMMARY_LIMIT * 0.4), "the full text is in final.md (report artifact)"), ""])
    if findings:
        L.extend([f"### Findings ({len(findings)})", "", findings_table(findings, max=200, blob_url=blob_url), ""])
    if structured is not None:
        L.extend(["### Structured output", "", "```json", _fit_bytes(_js_json(structured, 2), int(SUMMARY_LIMIT * 0.2), "the full value is in structured_output.json (report artifact)"), "```", ""])
    body = "\n".join(L)
    if not transcript:
        return _fit_bytes(body, SUMMARY_LIMIT, "see the report artifact")
    room = SUMMARY_LIMIT - len(body.encode("utf-8", "surrogatepass")) - 200
    if room < 2000:
        return f"{_fit_bytes(body, SUMMARY_LIMIT - 200, 'see the report artifact')}\n\n_Transcript left out (no room): see execution.jsonl in the report artifact._"
    return f"{body}\n<details><summary>Transcript</summary>\n\n{_fit_bytes(transcript, room, 'the full log is execution.jsonl (report artifact)')}\n\n</details>"


def transcript_markdown(events: list[dict[str, Any]], max: int = 400) -> str:
    """The execution file as Markdown, for the job summary."""
    L: list[str] = []
    for ev in events[:max]:
        kind = ev.get("t")
        if kind == "text":
            L.extend([f"**assistant:** {_truncate(ev.get('text'), 4000)}", ""])
        elif kind == "tool":
            L.append(f"🔧 `{ev.get('name')}` `{_truncate(_js_json(ev.get('input') if ev.get('input') is not None else {}), 300)}`")
        elif kind == "tool_result" and ev.get("error"):
            L.append(f"   ✗ {_truncate(ev.get('error'), 300)}")
        elif kind == "error":
            L.append(f"❌ {ev.get('message')}")
    if len(events) > max:
        L.append(f"…{len(events) - max} more events in the execution file.")
    return "\n".join(L)


def to_sarif(findings: list[dict[str, Any]], *, harness: str, version: Any) -> dict[str, Any]:
    """SARIF 2.1.0 for the findings, as uploaded for the code scanning UI."""
    rules: dict[str, dict[str, Any]] = {}
    for f in findings:
        rid = f.get("rule") or "harness-finding"
        if rid not in rules:
            rules[rid] = {"id": rid, "shortDescription": {"text": f.get("title") or rid}}
    results = []
    for f in findings:
        locations = []
        if f.get("file"):
            physical: dict[str, Any] = {"artifactLocation": {"uri": quote(str(f.get("file")))}}
            if f.get("line"):
                region: dict[str, Any] = {"startLine": f.get("line")}
                if f.get("end_line"):
                    region["endLine"] = f.get("end_line")
                physical["region"] = region
            locations = [{"physicalLocation": physical}]
        results.append({
            "ruleId": f.get("rule") or "harness-finding",
            "level": "note" if f.get("severity") == "notice" else f.get("severity"),
            "message": {"text": f"{f['title']}: {f.get('message')}" if f.get("title") else f.get("message")},
            "locations": locations,
        })
    return {
        "$schema": "https://json.schemastore.org/sarif-2.1.0.json",
        "version": "2.1.0",
        "runs": [{
            "tool": {"driver": {
                "name": f"harness-action/{harness}",
                "version": str(version),
                "informationUri": "https://github.com/maxgfr/harness-action",
                "rules": list(rules.values()),
            }},
            "results": results,
        }],
    }
