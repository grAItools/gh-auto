from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import tests.support  # noqa: F401

from gh_auto.adapters import Endpoint, deep_merge, get_adapter, opencode, permission_profile, pi

ENDPOINT = Endpoint(provider="awf-proxy", base_url="http://172.30.0.30:10000/v1")


class PermissionsTest(unittest.TestCase):
    def test_profile(self) -> None:
        self.assertEqual(permission_profile("read-only").bash, "none")
        self.assertFalse(permission_profile("read-only").edit)
        self.assertEqual(permission_profile("edit", ["npm test*"]).bash, "allowlist")
        full = permission_profile("full")
        self.assertEqual((full.edit, full.bash, full.web), (True, "all", True))
        with self.assertRaises(ValueError):
            permission_profile("root")
        with self.assertRaises(ValueError):
            get_adapter("codex")

    def test_pi_tools(self) -> None:
        self.assertEqual(pi.tool_list(permission_profile("read-only")), ["read", "grep", "find", "ls"])
        self.assertEqual(pi.tool_list(permission_profile("edit")), ["read", "grep", "find", "ls", "edit", "write"])
        self.assertIn("bash", pi.tool_list(permission_profile("full")))
        self.assertIn("bash", pi.tool_list(permission_profile("edit", ["make*"])))
        self.assertIn("mcp__*", pi.tool_list(permission_profile("read-only"), mcp=True))

    def test_opencode_rules(self) -> None:
        def effect(rules: list[dict[str, str]], action: str, resource: str = "x") -> str:
            import fnmatch

            hits = [r["effect"] for r in rules if r["action"] in ("*", action) and fnmatch.fnmatch(resource, r["resource"])]
            return hits[-1]  # the last matching rule wins

        read_only = opencode.permission_rules(permission_profile("read-only"))
        self.assertEqual([effect(read_only, a) for a in ("read", "edit", "shell", "execute", "webfetch", "question")],
                         ["allow", "deny", "deny", "deny", "deny", "deny"])
        self.assertEqual(effect(read_only, "read", "prod.env"), "deny")
        self.assertEqual(effect(read_only, "read", "x.env.example"), "allow")
        edit = opencode.permission_rules(permission_profile("edit", ["npm test*"]))
        self.assertEqual(effect(edit, "edit"), "allow")
        self.assertEqual(effect(edit, "shell", "rm -rf /"), "deny")
        self.assertEqual(effect(edit, "shell", "npm test -- x"), "allow")
        full = opencode.permission_rules(permission_profile("full"))
        self.assertEqual([effect(full, a) for a in ("shell", "webfetch", "question")], ["allow", "allow", "deny"])


class PrepareTest(unittest.TestCase):
    def test_pi(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            prepared = pi.prepare(state_dir=tmp, home=tmp, model="m/x", endpoint=ENDPOINT, perms=permission_profile("edit"),
                                  mcp_servers={}, harness_config={"settings.json": {"a": 1}, "../evil.json": "x"})
            models = json.loads((Path(tmp) / "pi-agent/models.json").read_text())
            provider = models["providers"]["awf-proxy"]
            self.assertEqual((provider["baseUrl"], provider["apiKey"]), (ENDPOINT.base_url, "awf-placeholder"))
            self.assertTrue((Path(tmp) / "pi-agent/evil.json").exists())  # kept inside the agent directory
            self.assertFalse((Path(tmp) / "evil.json").exists())
            args = pi.command(prepared=prepared, prompt="P", extra_args=["--x"], session_id="ses_1")
            self.assertEqual(args[-2:], ["--x", "P"])
            self.assertIn("read,grep,find,ls,edit,write", args)
            self.assertEqual(args[args.index("--session") + 1], "ses_1")
            self.assertEqual(prepared["env"]["PI_OFFLINE"], "1")

    def test_opencode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            prepared = opencode.prepare(state_dir=tmp, home=tmp, model="m/x", endpoint=ENDPOINT,
                                        perms=permission_profile("read-only"), mcp_servers={}, harness_config={"share": "x"})
            config = json.loads((Path(tmp) / ".config/opencode/opencode.json").read_text())
            self.assertEqual(config["share"], "x")
            self.assertEqual(config["providers"]["awf-proxy"]["settings"]["baseURL"], ENDPOINT.base_url)
            self.assertEqual(config["experimental"]["policies"][0]["effect"], "deny")
            args = opencode.command(prepared=prepared, prompt="P", extra_args=[], session_id=None)
            self.assertEqual(args[:2] + args[-3:], ["run", "--standalone", "-m", "awf-proxy/m/x", "P"])
            with self.assertRaises(NotImplementedError):
                opencode.build_config(model="m", endpoint=ENDPOINT, perms=permission_profile("edit"),
                                      mcp_servers={"s": {"command": "x"}}, harness_config=None)

    def test_deep_merge(self) -> None:
        self.assertEqual(deep_merge({"a": {"b": 1, "c": [1]}, "d": 1}, {"a": {"c": [2]}, "e": 2}), {"a": {"b": 1, "c": [2]}, "d": 1, "e": 2})


if __name__ == "__main__":
    unittest.main()
