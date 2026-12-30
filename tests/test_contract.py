"""Tests for outbox collection, findings and the small JSON-schema validator."""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest

from gh_auto.contract import collect, fails_gate, normalize_finding, read_regular, unchecked_keywords, validate


class JsonSchemaTest(unittest.TestCase):
    def assertValid(self, schema: object, value: object) -> None:
        self.assertEqual(validate(schema, value), [], json.dumps(value))

    def assertInvalid(self, schema: object, value: object, pattern: str) -> None:
        self.assertRegex(" | ".join(validate(schema, value)), pattern)

    def test_json_schema_validation(self) -> None:
        schema = {
            "type": "object", "required": ["ok", "items"], "additionalProperties": False,
            "properties": {"ok": {"type": "boolean"}, "items": {"type": "array", "items": {"type": "string", "enum": ["a", "b"]}}},
        }
        self.assertValid(schema, {"ok": True, "items": ["a"]})
        self.assertEqual(len(validate(schema, {"ok": 1, "items": ["c"], "x": 1})), 3)
        self.assertRegex("".join(validate(schema, {})), r'missing required property "ok"')
        self.assertValid({"type": "string", "pattern": "^[a-z]+$"}, "abc")
        self.assertRegex("".join(validate({"type": "string", "pattern": "(unclosed"}, "abc")), "not a valid regular expression")

    def test_references_exclusive_bounds_formats_and_other_keywords(self) -> None:
        tree = {
            "$defs": {"node": {"type": "object", "required": ["name"], "properties": {"name": {"type": "string"}, "children": {"type": "array", "items": {"$ref": "#/$defs/node"}}}}},
            "$ref": "#/$defs/node",
        }
        self.assertValid(tree, {"name": "a", "children": [{"name": "b", "children": []}]})
        self.assertInvalid(tree, {"name": "a", "children": [{"children": []}]}, r'\$\.children\[0\]: missing required property "name"')
        self.assertValid({"$ref": "#"}, 1)
        self.assertInvalid({"$ref": "https://example.com/other.json"}, 1, "cannot be resolved")

        self.assertInvalid({"exclusiveMinimum": 0}, 0, "greater than 0")
        self.assertValid({"exclusiveMinimum": 0, "exclusiveMaximum": 1}, 0.5)
        self.assertInvalid({"exclusiveMaximum": 1}, 1, "less than 1")
        self.assertValid({"multipleOf": 0.1}, 0.3)
        self.assertInvalid({"multipleOf": 5}, 12, "multiple of 5")

        self.assertValid({"format": "date-time"}, "2026-11-10T21:41:24Z")
        self.assertValid({"format": "date-time"}, "2016-12-31T23:59:60Z")
        self.assertInvalid({"format": "date-time"}, "2026-02-30T10:00:00Z", "valid date-time")
        self.assertInvalid({"format": "date-time"}, "yesterday", "valid date-time")
        self.assertInvalid({"format": "date"}, "2026-13-40", "valid date")
        for time in ("23:59:59Z", "00:00:00", "12:30:00.5+02:00", "23:59:60Z", "01:59:60+02:00"):  # (RFC 3339 has leap seconds)
            self.assertValid({"format": "time"}, time)
        for time in ("25:99:99Z", "24:00:00Z", "12:60:00Z", "12:00:61Z", "12:00:60Z", "23:59:60+02:00", "12:00:00+24:00", "12:00:00+01:60"):
            self.assertInvalid({"format": "time"}, time, "valid time")
        self.assertValid({"format": "email"}, "a@b.co")
        self.assertInvalid({"format": "uuid"}, "not-a-uuid", "valid uuid")
        self.assertValid({"format": "hostname"}, "anything")

        self.assertInvalid({"uniqueItems": True}, [1, 2, 1], "unique")
        self.assertInvalid({"prefixItems": [{"type": "string"}, {"type": "integer"}], "items": False}, ["a", 1, "extra"], r"\$\[2\]: nothing is allowed")
        self.assertValid({"prefixItems": [{"type": "string"}, {"type": "integer"}], "items": False}, ["a", 1])

        self.assertInvalid({"minProperties": 1}, {}, "fewer than 1 properties")
        self.assertInvalid({"patternProperties": {"^x-": {"type": "integer"}}, "additionalProperties": False}, {"x-a": "no", "other": 1}, r'\$\.x-a: expected integer[\s\S]*unexpected property "other"')
        self.assertInvalid({"not": {"type": "string"}}, "a", "must not match")
        conditional = {"if": {"properties": {"kind": {"const": "file"}}}, "then": {"required": ["path"]}, "else": {"required": ["url"]}}
        self.assertValid(conditional, {"kind": "file", "path": "a"})
        self.assertInvalid(conditional, {"kind": "file"}, 'missing required property "path"')
        self.assertInvalid(conditional, {"kind": "link"}, 'missing required property "url"')

        self.assertEqual(unchecked_keywords(tree), [])
        unchecked = unchecked_keywords({
            "type": "object",
            "properties": {"a": {"format": "hostname", "contains": {}}, "format": {"type": "string"}},
            "dependentRequired": {"a": ["b"]},
            "items": {"$ref": "other.json#/x", "unevaluatedProperties": False},
            "enum": [{"contains": 1}],
        })
        self.assertEqual(sorted(unchecked), ["$ref: other.json#/x", "contains", "dependentRequired", "format: hostname", "unevaluatedProperties"])

    def test_equality_ignores_the_order_of_keys(self) -> None:
        ab, ba = {"a": 1, "b": {"c": 2, "d": 3}}, {"b": {"d": 3, "c": 2}, "a": 1}
        self.assertValid({"const": ab}, ba)
        self.assertValid({"enum": [ab]}, ba)
        self.assertInvalid({"uniqueItems": True}, [ab, ba], "unique")
        self.assertInvalid({"const": [1, 2]}, [2, 1], "must be")

    def test_javascript_number_and_equality_semantics(self) -> None:
        self.assertValid({"type": "integer"}, 1.0)
        self.assertInvalid({"type": "integer"}, True, "expected integer, got boolean")
        self.assertValid({"const": 1}, 1.0)
        self.assertInvalid({"const": 1}, True, "must be 1")
        self.assertValid({"uniqueItems": True}, [1, True])
        self.assertValid({"uniqueItems": True}, [1.0, 2])
        self.assertInvalid({"uniqueItems": True}, [1.0, 1], "unique")


class FindingsTest(unittest.TestCase):
    def test_an_end_line_needs_a_start_line(self) -> None:
        self.assertIsNone(normalize_finding({"file": "a", "message": "m", "end_line": None})["end_line"])
        self.assertIsNone(normalize_finding({"file": "a", "message": "m", "end_line": 9})["end_line"])
        self.assertIsNone(normalize_finding({"file": "a", "message": "m", "line": 4, "end_line": 2})["end_line"])
        finding = normalize_finding({"file": "a", "message": "m", "line": 4, "end_line": "9"})
        self.assertEqual([finding["line"], finding["end_line"]], [4, 9])

    def test_normalisation_and_gate(self) -> None:
        findings = [
            normalize_finding({"file": "./a.js", "line": "3", "severity": "error", "message": "boom", "rule": "R1"}),
            normalize_finding({"path": "b.js", "severity": "weird", "message": "meh"}),
        ]
        self.assertEqual(findings[0]["file"], "a.js")
        self.assertEqual(findings[0]["line"], 3)
        self.assertEqual(findings[1]["severity"], "warning")
        self.assertEqual(findings[1]["end_line"], None)
        self.assertEqual(set(findings[0]), {"file", "line", "end_line", "severity", "title", "message", "rule"})
        self.assertEqual(len(fails_gate(findings, "error")), 1)
        self.assertEqual(len(fails_gate(findings, "warning")), 2)
        self.assertEqual(len(fails_gate(findings, "")), 0)

    def test_outbox_collection(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ha-") as directory:
            entries = [
                {"kind": "progress", "markdown": "one"}, {"kind": "progress", "markdown": "two"},
                {"kind": "finding", "finding": {"file": "x", "severity": "notice", "message": "n"}},
                {"kind": "inline", "comment": {"path": "x", "line": 2, "body": "b"}},
            ]
            lines = [json.dumps(entry) for entry in entries] + ["not json", "42", "null", "[]"]
            Path(directory, "outbox.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
            Path(directory, "structured_output.json").write_text('{"ok":true}', encoding="utf-8")
            collected = collect(directory)
            self.assertEqual(collected["progress"], "two")
            self.assertEqual(len(collected["findings"]), 1)
            self.assertEqual(len(collected["inline"]), 1)
            self.assertEqual(collected["structured"], {"ok": True})


class ReadRegularTest(unittest.TestCase):
    def test_symlink_refusal(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory, "target")
            link = Path(directory, "link")
            target.write_text("secret", encoding="utf-8")
            link.symlink_to(target)
            self.assertEqual(read_regular(target), "secret")
            self.assertIsNone(read_regular(link))
            with self.assertRaises((FileExistsError, OSError)):
                os.open(link, os.O_RDONLY | os.O_NOFOLLOW)

    def test_size_limit_and_non_regular_files(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            file = Path(directory, "data")
            file.write_bytes(b"12345")
            self.assertEqual(read_regular(file, 5), "12345")
            self.assertIsNone(read_regular(file, 4))
            self.assertIsNone(read_regular(Path(directory)))
            self.assertIsNone(read_regular(Path(directory, "missing")))


if __name__ == "__main__":
    unittest.main()
