"""Everything that turns a run into Markdown / SARIF.

Ported from harness-action (src/publish/render.mjs). Standard library only.

Dict keys are snake_case, as everywhere in this port: a finding is
``{"file", "line", "end_line", "severity", "title", "message", "rule"}``, the run
summary is the one ``run.py`` writes to ``run.json`` (``duration_ms``,
``loop_result``, …), a branch carries ``name``/``url``/``created``/``commit_url``/
``pull_url``/``pull_number``/``pr_url``/``skipped``/``lfs``/``executable``/``left_out``.

Lengths follow JavaScript, not Python: ``str.length`` counts UTF-16 code units
(an emoji is 2), so truncation cuts at the same point as upstream, and the job
summary limits are UTF-8 bytes, as on the runner. All inputs can come from an
untrusted agent: they are only ever interpolated into text, never executed.
"""

from __future__ import annotations

import builtins
import json
import math
import re
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

TRACKING_MARKER = "<!-- harness-action:tracking -->"
COMMENT_LIMIT = 64_000  # a comment holds 65,536 characters
SUMMARY_LIMIT = 1_000_000  # bytes; the runner's limit is 1 MiB per step

SEV_ICON = {"error": "🔴", "warning": "🟠", "notice": "🔵"}
STATUS = {"success": "✅", "error": "❌", "timeout": "⏱️", "budget": "💸", "max_steps": "🛑"}


def sticky_marker(id: str) -> str:
    """The HTML comment marker that pins a sticky comment to its run."""
    return f"<!-- harness-action:sticky:{id} -->"


def _u16(text: str) -> bytes:
    return text.encode("utf-16-le", "surrogatepass")


def _u16len(text: str) -> int:
    return len(_u16(text)) // 2


def _u16_slice(text: str, limit: int) -> str:
    return _u16(text)[: limit * 2].decode("utf-16-le", "surrogatepass")


def _truncate(text: object, limit: int) -> str:
    """`text` cut to `limit` UTF-16 code units (JS `String.length`/`slice`), with a note."""
    value = "" if text is None else str(text)
    units = _u16len(value)
    if units <= limit:
        return value
    kept = _u16_slice(value, limit)
    return f"{kept}… ({units - limit} more chars)"


# The JS whitespace set for String.prototype.trim (no \x1c-\x1f, no \x85, plus U+FEFF).
_JS_TRIM_RE = re.compile(
    "^[\t\n\v\f\r \u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]+|"
    "[\t\n\v\f\r \u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]+$"
)


def _js_trim(text: str) -> str:
    return _JS_TRIM_RE.sub("", text)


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


def findings_table(findings: list[dict[str, Any]], max: int = 30, blob_url: str | None = None) -> str:
    """A Markdown table of findings; pipes and newlines in the text cannot break it."""
    if not findings:
        return ""
    rows = []
    for f in findings[:max]:
        file, line = f.get("file"), f.get("line")
        if file:
            loc = f"{file}:{line}" if line else str(file)
        else:
            loc = "—"
        if blob_url and file:
            frag = (f"#L{line}" + (f"-L{f.get('end_line')}" if f.get("end_line") else "")) if line else ""
            link = f"[`{loc}`]({blob_url}/{file}{frag})"
        else:
            link = f"`{loc}`"
        text = (f"**{f['title']}** — " if f.get("title") else "") + str(f.get("message") or "")
        text = text.replace("|", "\\|").replace("\n", " ")
        rows.append(f"| {SEV_ICON.get(f.get('severity'), 'undefined')} {f.get('severity')} | {link} | {text} |")
    more = f"\n\n…and {len(findings) - max} more (see the job summary / artifact)." if len(findings) > max else ""
    return f"| Severity | Location | Finding |\n|---|---|---|\n" + "\n".join(rows) + more


def _list(paths: list[str]) -> str:
    return ", ".join(f"`{p}`" for p in paths)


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
        L.extend(["", "<details><summary>Progress</summary>", "", progress, "", "</details>"])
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
            L.append(f"> ⚠️ Not committed — symbolic links and nested repositories cannot be committed through the API: {', '.join(f'`{p}`' for p in branch['skipped'])}. They are in `changes.patch` (report artifact).")
        if branch.get("lfs"):
            L.append("")
            L.append(f"> ⚠️ Not committed — tracked by Git LFS, which the API cannot write to: {_list(branch['lfs'])}. They are in `changes.patch` (report artifact).")
        if branch.get("executable"):
            L.append("")
            L.append(f"> ⚠️ Committed without the executable bit (the API creates new files as 100644): {_list(branch['executable'])}. Restore it with `git update-index --chmod=+x`.")
        if branch.get("left_out"):
            L.append("")
            L.append(f"> ⚠️ Not committed — the job token cannot change workflow files: {', '.join(f'`{p}`' for p in branch['left_out'])}. They are in `changes.patch` (report artifact); a GitHub App token with the *workflows* permission as `github_token` can commit them.")
    if review:
        L.append("")
        L.append(f"💬 Posted a review with {review} inline comment{'s' if review != 1 else ''}.")
    loop_text = loop_line(run)
    if loop_text:
        L.append("")
        L.append(loop_text)
    L.extend(["", "---", ""])
    head2 = "\n".join(L)
    T = []
    if findings:
        T.extend(["", f"<details><summary>{len(findings)} finding{'s' if len(findings) != 1 else ''}</summary>", "", findings_table(findings, blob_url=blob_url), "", "</details>"])
    if outside_diff:
        T.extend(["", "<details><summary>Review comments outside the diff</summary>", ""])
        for c in outside_diff:
            body = str(c.get("body") or "")
            T.append(f"- `{c.get('path')}:{c.get('line')}` — {body.replace(chr(10), ' ')}")
        T.extend(["", "</details>"])
    T.extend(["", footer(harness=harness, model=model, run=run, run_url=run_url)])
    tail = "\n".join(T)
    # A comment holds 65,536 characters. When the reply is too long, it is the reply that is
    # shortened: cutting the whole body would lose the footer and leave a <details> open.
    raw = final_text if isinstance(final_text, str) else ""
    text = fit_text(_js_trim(raw) or "_The agent did not produce a final message._",
                    COMMENT_LIMIT - _u16len(head2) - _u16len(tail) - 2, "the full text is in the job summary")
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
        outcome = {
            "passed": f"`{run.get('loop_until')}` passed",
            "complete": "task_complete called",
            "exhausted": f"`{run.get('loop_until')}` still failing" if run.get("loop_until") else "not declared complete",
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
    # A step summary larger than 1 MiB is refused whole by the runner: every part has a share of
    # SUMMARY_LIMIT, and the transcript, the one that grows without bound, takes what is left.
    if final_text:
        L.extend(["### Result", "", _fit_bytes(_js_trim(final_text), int(SUMMARY_LIMIT * 0.4), "the full text is in final.md (report artifact)"), ""])
    if findings:
        L.extend([f"### Findings ({len(findings)})", "", findings_table(findings, max=200, blob_url=blob_url), ""])
    if structured:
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
            physical: dict[str, Any] = {"artifactLocation": {"uri": f.get("file")}}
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
