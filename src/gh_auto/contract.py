"""Outbox replay, finding normalisation and the tool-schema subset of JSON Schema.

Ported from harness-action (src/contract.mjs). Runs inside the sandbox: standard
library only. Everything read from the state directory is untrusted data.
"""

from __future__ import annotations

from datetime import datetime
import json
import math
import os
import re
import stat
from typing import Any

from .jscompat import MISSING as _MISSING
from .jscompat import js_number, js_string, js_truthy, no_surrogates

_READ_LIMIT = 16 * 1024 * 1024
_SEV_RANK = {"notice": 1, "warning": 2, "error": 3}


def read_regular(path: str | os.PathLike[str], limit: int = _READ_LIMIT) -> str | None:
    """Read at most ``limit`` bytes of a regular file, never through a symlink."""
    fd: int | None = None
    try:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        if hasattr(os, "O_CLOEXEC"):
            flags |= os.O_CLOEXEC
        fd = os.open(path, flags)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        with os.fdopen(fd, "rb") as file:
            fd = None
            data = file.read(limit + 1)
        if len(data) > limit:
            return None
        return data.decode("utf-8")
    except (OSError, UnicodeError, ValueError):
        return None
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def _json_loads(text: str) -> Any:
    def invalid_constant(value: str) -> None:
        raise ValueError(f"invalid JSON constant: {value}")

    try:
        return no_surrogates(json.loads(text, parse_constant=invalid_constant))
    except RecursionError:
        raise ValueError("JSON nested too deeply") from None


def read_outbox(state_dir: str | os.PathLike[str]) -> list[dict[str, Any]]:
    text = read_regular(os.path.join(state_dir, "outbox.jsonl"))
    if text is None:
        return []
    entries = []
    for line in text.split("\n"):
        if not line:
            continue
        try:
            entry = _json_loads(line)
        except (ValueError, json.JSONDecodeError):
            continue
        if isinstance(entry, dict):
            entries.append(entry)
    return entries


def _integer(value: Any = _MISSING) -> int | None:
    number = js_number(value)
    if isinstance(number, int) and not isinstance(number, bool):
        return number
    if isinstance(number, float) and math.isfinite(number) and number.is_integer():
        return int(number)
    return None


def normalize_finding(f: dict[str, Any]) -> dict[str, Any]:
    get = f.get if isinstance(f, dict) else {}.get
    severity = get("severity")
    if severity not in ("error", "warning", "notice"):
        severity = "warning"
    line = _integer(get("line", _MISSING))
    if line is not None and line <= 0:
        line = None
    end_line = _integer(get("end_line", _MISSING)) if line else None
    if end_line is not None and end_line < line:
        end_line = None
    file = get("file")
    if file is None:
        file = get("path")
    title = get("title")
    rule = get("rule")
    message = get("message")
    return {
        "file": re.sub(r"^\./", "", js_string("" if file is None else file)),
        "line": line,
        "end_line": end_line,
        "severity": severity,
        "title": js_string(title) if js_truthy(title) else None,
        "message": js_string("" if message is None else message),
        "rule": js_string(rule) if js_truthy(rule) else None,
    }


def collect(state_dir: str | os.PathLike[str]) -> dict[str, Any]:
    outbox = read_outbox(state_dir)
    findings = []
    inline = []
    progress: Any = ""
    for entry in outbox:
        kind = entry.get("kind")
        if kind == "finding":
            finding = normalize_finding(entry.get("finding") or {})
            if finding["message"]:
                findings.append(finding)
        elif kind == "inline":
            comment = entry.get("comment")
            if isinstance(comment, dict) and all(js_truthy(comment.get(key)) for key in ("path", "body", "line")):
                inline.append(comment)
        elif kind == "progress":
            progress = entry.get("markdown") if entry.get("markdown") is not None else ""
    structured = None
    text = read_regular(os.path.join(state_dir, "structured_output.json"))
    if text is not None:
        try:
            structured = _json_loads(text)
        except (ValueError, json.JSONDecodeError):
            pass
    return {"findings": findings, "inline": inline, "progress": progress, "structured": structured}


def fails_gate(findings: list[dict[str, Any]], fail_on: str) -> list[dict[str, Any]]:
    if not js_truthy(fail_on) or fail_on not in _SEV_RANK:
        return []
    threshold = _SEV_RANK[fail_on]
    return [finding for finding in findings if _SEV_RANK.get(finding.get("severity"), 0) >= threshold]


def _type_of(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, list):
        return "array"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int) or (isinstance(value, float) and value.is_integer()):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    return "object"


def _json_ready(value: Any) -> Any:
    """JSON.stringify-shaped data: integral floats become integers, order is kept."""
    if isinstance(value, dict):
        return {key: _json_ready(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_json_ready(item) for item in value]
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        if value.is_integer():
            return int(value)
    return value


def _json_stringify(value: Any) -> str:
    return json.dumps(_json_ready(value), ensure_ascii=False, separators=(",", ":"))


def _canonical(value: Any) -> str:
    """The same text for equal JSON values: keys sorted, 1.0 as 1, but True is not 1."""
    return json.dumps(_json_ready(value), sort_keys=True)


def _same(a: Any, b: Any) -> bool:
    return _canonical(a) == _canonical(b)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _date_time_valid(value: str) -> bool:
    if not re.match(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt ][0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]+)?([Zz]|[+-][0-9]{2}:[0-9]{2})$", value):
        return False
    return _date_valid(value[:10]) and _time_valid(value[11:])


def _date_valid(value: str) -> bool:
    if not re.match(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$", value):
        return False
    try:
        datetime.strptime(value, "%Y-%m-%d")
        return True
    except ValueError:
        return False


def _time_valid(value: str) -> bool:
    match = re.fullmatch(r"([01][0-9]|2[0-3]):([0-5][0-9]):([0-5][0-9]|60)(?:\.[0-9]+)?"
                         r"(?:[Zz]|([+-])([01][0-9]|2[0-3]):([0-5][0-9]))?", value)
    if not match or match[3] != "60":
        return match is not None
    # a leap second: only at the end of a day, in UTC
    offset = (int(match[5]) * 60 + int(match[6])) * (-1 if match[4] == "-" else 1) if match[4] else 0
    return (int(match[1]) * 60 + int(match[2]) - offset) % 1440 == 1439


_FORMATS = {
    "date-time": _date_time_valid,
    "date": _date_valid,
    "time": _time_valid,
    "email": lambda value: re.match(r"^[^\s@]+@[^\s@]+\.[^\s@]+$", value) is not None,
    "uri": lambda value: re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:\S+$", value) is not None,
    "uuid": lambda value: re.match(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", value, re.I) is not None,
}

_ANNOTATIONS = {
    "$schema", "$id", "$comment", "$defs", "definitions", "title", "description",
    "default", "examples", "deprecated", "readOnly", "writeOnly",
}
_CHECKED = {
    "$ref", "type", "enum", "const",
    "minLength", "maxLength", "pattern", "format",
    "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf",
    "minItems", "maxItems", "uniqueItems", "items", "prefixItems",
    "required", "properties", "additionalProperties", "patternProperties", "minProperties", "maxProperties",
    "allOf", "anyOf", "oneOf", "not", "if", "then", "else",
}


def _resolve_ref(root: Any, ref: Any) -> Any:
    if not isinstance(ref, str) or not ref.startswith("#"):
        return _MISSING
    node = root
    for part in (piece for piece in ref[1:].split("/") if piece):
        key = part.replace("~1", "/").replace("~0", "~")
        if isinstance(node, dict) and key in node:
            node = node[key]
        elif isinstance(node, list) and key.isdigit() and int(key) < len(node):
            node = node[int(key)]
        else:
            return _MISSING
    return node


def validate(schema: Any, value: Any, at: str = "$") -> list[str]:
    return _validate(schema, value, at, schema, set())


def _validate(schema: Any, value: Any, at: str, root: Any, refs: set[str]) -> list[str]:
    errors = []
    if schema is False:
        return [f"{at}: nothing is allowed here"]
    if not isinstance(schema, dict):
        return errors

    def sub(subschema: Any, item: Any, where: str = at) -> list[str]:
        return _validate(subschema, item, where, root, refs)

    def valid(subschema: Any) -> bool:
        return not sub(subschema, value)

    if "$ref" in schema:
        ref = schema["$ref"]
        key = f"{js_string(ref)}@{at}"
        target = _resolve_ref(root, ref)
        if target is _MISSING:
            errors.append(f"{at}: the schema's $ref {js_string(ref)} cannot be resolved (only references inside the schema are supported)")
        elif key not in refs:
            errors.extend(_validate(target, value, at, root, refs | {key}))
    if js_truthy(schema.get("type")):
        declared = schema["type"]
        types = declared if isinstance(declared, list) else [declared]
        actual = _type_of(value)
        if not any(item == actual or (item == "number" and actual == "integer") for item in types):
            errors.append(f"{at}: expected {'|'.join(js_string(item) for item in types)}, got {actual}")
            return errors
    if js_truthy(schema.get("enum")) and not any(_same(item, value) for item in schema["enum"]):
        errors.append(f"{at}: must be one of {_json_stringify(schema['enum'])}")
    if "const" in schema and not _same(schema["const"], value):
        errors.append(f"{at}: must be {_json_stringify(schema['const'])}")
    if isinstance(value, str):
        # JavaScript counts UTF-16 code units; Python len counts Unicode code points.
        if "minLength" in schema and len(value) < schema["minLength"]:
            errors.append(f"{at}: shorter than {js_string(schema['minLength'])}")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            errors.append(f"{at}: longer than {js_string(schema['maxLength'])}")
        if js_truthy(schema.get("pattern")):
            pattern = js_string(schema["pattern"])
            try:
                compiled = re.compile(pattern)
            except (re.error, TypeError):
                errors.append(f"{at}: the schema's pattern {pattern} is not a valid regular expression")
            else:
                if compiled.search(value) is None:
                    errors.append(f"{at}: does not match {pattern}")
        format_check = _FORMATS.get(schema.get("format"))
        if format_check is not None and not format_check(value):
            errors.append(f"{at}: is not a valid {schema['format']}")
    if _is_number(value):
        if "minimum" in schema and value < schema["minimum"]:
            errors.append(f"{at}: below {js_string(schema['minimum'])}")
        if "maximum" in schema and value > schema["maximum"]:
            errors.append(f"{at}: above {js_string(schema['maximum'])}")
        if _is_number(schema.get("exclusiveMinimum")) and value <= schema["exclusiveMinimum"]:
            errors.append(f"{at}: must be greater than {js_string(schema['exclusiveMinimum'])}")
        if _is_number(schema.get("exclusiveMaximum")) and value >= schema["exclusiveMaximum"]:
            errors.append(f"{at}: must be less than {js_string(schema['exclusiveMaximum'])}")
        multiple = schema.get("multipleOf")
        if _is_number(multiple) and multiple > 0:
            quotient = value / multiple
            if abs(math.floor(quotient + 0.5) - quotient) > 1e-9:
                errors.append(f"{at}: not a multiple of {js_string(multiple)}")
    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            errors.append(f"{at}: fewer than {js_string(schema['minItems'])} items")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            errors.append(f"{at}: more than {js_string(schema['maxItems'])} items")
        if js_truthy(schema.get("uniqueItems")) and len({_canonical(item) for item in value}) != len(value):
            errors.append(f"{at}: items must be unique")
        prefix = schema.get("prefixItems") if isinstance(schema.get("prefixItems"), list) else []
        for index, item in enumerate(value):
            if index < len(prefix):
                errors.extend(sub(prefix[index], item, f"{at}[{index}]"))
            elif "items" in schema:
                errors.extend(sub(schema["items"], item, f"{at}[{index}]"))
    if _type_of(value) == "object":
        keys = list(value)
        for required in schema.get("required") or []:
            if required not in value:
                errors.append(f'{at}: missing required property "{required}"')
        if "minProperties" in schema and len(keys) < schema["minProperties"]:
            errors.append(f"{at}: fewer than {js_string(schema['minProperties'])} properties")
        if "maxProperties" in schema and len(keys) > schema["maxProperties"]:
            errors.append(f"{at}: more than {js_string(schema['maxProperties'])} properties")
        properties = schema.get("properties") or {}
        patterns = []
        for pattern, subschema in (schema.get("patternProperties") or {}).items():
            try:
                patterns.append((re.compile(pattern), subschema))
            except (re.error, TypeError):
                pass
        for key, item in value.items():
            matched = [(pattern, subschema) for pattern, subschema in patterns if pattern.search(key) is not None]
            if key in properties:
                errors.extend(sub(properties[key], item, f"{at}.{key}"))
            for _, subschema in matched:
                errors.extend(sub(subschema, item, f"{at}.{key}"))
            if key in properties or matched:
                continue
            if schema.get("additionalProperties") is False:
                errors.append(f'{at}: unexpected property "{key}"')
            elif isinstance(schema.get("additionalProperties"), (dict, list)) or schema.get("additionalProperties") is None and "additionalProperties" in schema:
                errors.extend(sub(schema["additionalProperties"], item, f"{at}.{key}"))
    for subschema in schema.get("allOf") or []:
        errors.extend(sub(subschema, value))
    if js_truthy(schema.get("anyOf")) and not any(valid(subschema) for subschema in schema["anyOf"]):
        errors.append(f"{at}: matches none of anyOf")
    if js_truthy(schema.get("oneOf")) and sum(1 for subschema in schema["oneOf"] if valid(subschema)) != 1:
        errors.append(f"{at}: must match exactly one of oneOf")
    if "not" in schema and valid(schema["not"]):
        errors.append(f'{at}: must not match the schema under "not"')
    if "if" in schema:
        branch_key = "then" if valid(schema["if"]) else "else"
        if branch_key in schema:
            errors.extend(sub(schema[branch_key], value))
    return errors


def unchecked_keywords(schema: Any) -> list[str]:
    found: dict[str, None] = {}
    seen: set[int] = set()

    def walk(node: Any) -> None:
        if not isinstance(node, (dict, list)) or id(node) in seen:
            return
        seen.add(id(node))
        if isinstance(node, list):
            for item in node:
                walk(item)
            return
        for key, value in node.items():
            if key == "format":
                if isinstance(value, str) and value not in _FORMATS:
                    found.setdefault(f"format: {value}")
                continue
            if key == "$ref":
                if not isinstance(value, str) or not value.startswith("#"):
                    found.setdefault(f"$ref: {js_string(value)}")
                continue
            if key in ("enum", "const", "default", "examples", "required"):
                continue
            if key in ("properties", "patternProperties", "$defs", "definitions"):
                values = value.values() if isinstance(value, dict) else value if isinstance(value, list) else []
                for subschema in values:
                    walk(subschema)
                continue
            if key not in _CHECKED and key not in _ANNOTATIONS:
                found.setdefault(key)
                continue
            walk(value)

    walk(schema)
    return list(found)
