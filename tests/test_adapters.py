from __future__ import annotations

import json
import re
import os
import socket
import stat
import tempfile
import time
import unittest
from pathlib import Path

import tests.support  # noqa: F401

from gh_auto.adapters import Endpoint, check_harness_config, deep_merge, get_adapter, opencode, permission_profile, pi

ENDPOINT = Endpoint(provider="awf-proxy", base_url="http://172.30.0.30:10000/v1")


class PermissionsTest(unittest.TestCase):
    def test_profile(self) -> None:
        self.assertEqual(permission_profile("read-only").bash, "none")
        self.assertFalse(permission_profile("read-only").edit)
        self.assertEqual(permission_profile("edit", ["npm test*"]).bash, "allowlist")
        read_only = permission_profile("read-only", ["npm test*"])  # never a shell there
        self.assertEqual((read_only.bash, read_only.allow_bash), ("none", ()))
        self.assertNotIn("bash", pi.tool_list(read_only))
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

            hits = [r["effect"] for r in rules if fnmatch.fnmatch(action, r["action"]) and fnmatch.fnmatch(resource, r["resource"])]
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
        for action in ("opencode_session_create", "opencode_session_move", "opencode_worktree_create"):
            self.assertEqual([effect(rules, action) for rules in (read_only, edit, full)], ["deny", "deny", "allow"], action)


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
            self.assertIs(config["automations"], False)
            self.assertEqual(config["providers"]["awf-proxy"]["settings"]["baseURL"], ENDPOINT.base_url)
            self.assertEqual(config["experimental"]["policies"][0]["effect"], "deny")
            args = opencode.command(prepared=prepared, prompt="P", extra_args=[], session_id=None)
            self.assertEqual(args[:2] + args[-3:], ["run", "--standalone", "-m", "awf-proxy/m/x", "P"])
            self.assertNotIn("mcp", config)
            self.assertEqual(prepared["mcp_names"], [])

    def test_every_model_of_the_run_is_offered_the_first_is_the_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            prepared = pi.prepare(state_dir=tmp, home=tmp, model="big", models=["big", "small", "org/name"], endpoint=ENDPOINT,
                                  perms=permission_profile("read-only"), mcp_servers={}, harness_config=None)
            provider = json.loads((Path(tmp) / "pi-agent/models.json").read_text())["providers"]["awf-proxy"]
            self.assertEqual([m["id"] for m in provider["models"]], ["big", "small", "org/name"])
            args = pi.command(prepared=prepared, prompt="P", extra_args=[], session_id=None)
            self.assertEqual(args[args.index("--model") + 1], "big")
            prepared = opencode.prepare(state_dir=tmp, home=tmp, model="big", models=["big", "small", "org/name"], endpoint=ENDPOINT,
                                        perms=permission_profile("read-only"), mcp_servers={}, harness_config=None)
            config = json.loads((Path(tmp) / ".config/opencode/opencode.json").read_text())
            self.assertEqual(list(config["providers"]["awf-proxy"]["models"]), ["big", "small", "org/name"])
            args = opencode.command(prepared=prepared, prompt="P", extra_args=[], session_id=None)
            self.assertEqual(args[args.index("-m") + 1], "awf-proxy/big")
            # opencode refuses a second --model: one in harness_args replaces the default
            for select in (["-m", "awf-proxy/small"], ["--model", "awf-proxy/small"], ["--model=awf-proxy/small"]):
                args = opencode.command(prepared=prepared, prompt="P", extra_args=select, session_id=None)
                self.assertEqual([a for a in args if "awf-proxy/" in a], [select[-1]], select)
            # without a list: the one model
            pi.prepare(state_dir=tmp, home=tmp, model="m", endpoint=ENDPOINT, perms=permission_profile("read-only"),
                       mcp_servers={}, harness_config=None)
            provider = json.loads((Path(tmp) / "pi-agent/models.json").read_text())["providers"]["awf-proxy"]
            self.assertEqual([m["id"] for m in provider["models"]], ["m"])

    def test_opencode_mcp(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            servers = {"harness": {"command": "/usr/bin/python3", "args": ["-I", "x"], "env": {"HARNESS_STATE": "/s"}}}
            prepared = opencode.prepare(state_dir=tmp, home=tmp, model="m", endpoint=ENDPOINT,
                                        perms=permission_profile("read-only"), mcp_servers=servers, harness_config=None)
            config = json.loads((Path(tmp) / ".config/opencode/opencode.json").read_text())
            self.assertEqual(config["mcp"]["servers"]["harness"], {
                "type": "local", "command": ["/usr/bin/python3", "-I", "x"], "environment": {"HARNESS_STATE": "/s"}, "codemode": False})
            self.assertEqual(prepared["mcp_names"], ["harness"])
            # MCP tools come only through the background service: not --standalone.
            args = opencode.command(prepared=prepared, prompt="P", extra_args=[], session_id="ses_1")
            self.assertNotIn("--standalone", args)
            self.assertEqual(args[args.index("-s") + 1], "ses_1")
            with self.assertRaises(ValueError):
                opencode.build_config(model="m", endpoint=ENDPOINT, perms=permission_profile("edit"),
                                      mcp_servers={"s": {"url": "https://x"}}, harness_config=None)

    def test_pi_mcp(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            servers = {"harness": {"command": "/usr/bin/python3", "args": ["-I", "x"], "env": {"HARNESS_STATE": "/s"}}}
            prepared = pi.prepare(state_dir=tmp, home=tmp, model="m", endpoint=ENDPOINT, perms=permission_profile("read-only"),
                                  mcp_servers=servers, harness_config=None)
            mcp = json.loads((Path(tmp) / "pi-agent/mcp.json").read_text())
            self.assertEqual(mcp["mcpServers"]["harness"], {**servers["harness"], "exposure": "direct"})
            self.assertIn("read,grep,find,ls,mcp__*", prepared["args"])
            none = pi.prepare(state_dir=tmp, home=tmp, model="m", endpoint=ENDPOINT, perms=permission_profile("read-only"),
                              mcp_servers={}, harness_config=None)
            self.assertIn("read,grep,find,ls", none["args"])
            with self.assertRaises(ValueError):
                pi.prepare(state_dir=tmp, home=tmp, model="m", endpoint=ENDPOINT, perms=permission_profile("read-only"),
                           mcp_servers={"s": {"url": "https://x"}}, harness_config=None)

    def test_deep_merge(self) -> None:
        self.assertEqual(deep_merge({"a": {"b": 1, "c": [1]}, "d": 1}, {"a": {"c": [2]}, "e": 2}), {"a": {"b": 1, "c": [2]}, "d": 1, "e": 2})


def fake_opencode(directory: Path, busy: int, mcp_list: str = "✓ harness connected") -> Path:
    """A fake ``opencode`` that logs its arguments; ``service start`` reports the port in use ``busy`` times."""
    log, count, binary = directory / "calls.log", directory / "starts", directory / "opencode"
    binary.write_text(f"""#!/bin/sh
echo "$*" >> "{log}"
if [ "$1 $2" = "service start" ]; then
  n=$(cat "{count}" 2>/dev/null || echo 0); echo $((n + 1)) > "{count}"
  if [ "$n" -lt {busy} ]; then echo "Error: Managed service port 1 on 127.0.0.1 is already in use by PID 1" >&2; exit 1; fi
  sleep 3 &
fi
if [ "$1 $2" = "mcp list" ]; then echo "{mcp_list}"; fi
exit 0
""")
    binary.chmod(binary.stat().st_mode | stat.S_IXUSR)
    return binary


class OpencodeServiceTest(unittest.TestCase):
    def calls(self, directory: Path) -> list[str]:
        return [line.rstrip() for line in (directory / "calls.log").read_text().splitlines()]

    def before(self, directory: Path, binary: Path, names: list[str]) -> bool:
        return opencode.before_run(program=[str(binary)], env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
                                   cwd=str(directory), prepared={"mcp_names": names}, log=lambda _m: None)

    def test_free_port(self) -> None:
        port = opencode.free_port()
        self.assertTrue(0 < port < 65536)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", port))

    def test_mcp_ready(self) -> None:
        self.assertTrue(opencode.mcp_ready("✓ harness connected\n✗ other failed", ["harness", "other"]))
        self.assertFalse(opencode.mcp_ready("○ harness connecting", ["harness"]))
        self.assertFalse(opencode.mcp_ready("✓ harness-x connected", ["harness"]))
        self.assertTrue(opencode.mcp_ready("", []))

    def test_own_port_before_start(self) -> None:
        """The service gets its own port before it starts; ``service start`` leaves a daemon with our pipes closed."""
        with tempfile.TemporaryDirectory() as tmp:
            binary = fake_opencode(Path(tmp), 0)
            started = time.monotonic()
            self.assertTrue(self.before(Path(tmp), binary, ["harness"]))
            self.assertLess(time.monotonic() - started, 2.5)  # did not wait for the daemon
            calls = self.calls(Path(tmp))
            self.assertRegex(calls[0], r"^service set port \d+$")
            self.assertEqual(calls[1:], ["service start", "mcp list"])
            opencode.cleanup(program=[str(binary)], env={"PATH": "/usr/bin:/bin"}, cwd=tmp, prepared={"mcp_names": ["harness"]})
            self.assertEqual(self.calls(Path(tmp))[-1], "service stop")

    def test_port_in_use_is_retried_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            binary = fake_opencode(Path(tmp), 5)
            self.before(Path(tmp), binary, ["harness"])
            calls = [c.rsplit(" ", 1)[0] if c.startswith("service set port") else c for c in self.calls(Path(tmp))]
            self.assertEqual(calls, ["service set port", "service start", "service set port", "service start", "mcp list"])

    def test_no_servers_no_service(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            binary = fake_opencode(Path(tmp), 0)
            self.assertTrue(self.before(Path(tmp), binary, []))
            opencode.cleanup(program=[str(binary)], env={}, cwd=tmp, prepared={"mcp_names": []})
            self.assertFalse((Path(tmp) / "calls.log").exists())


if __name__ == "__main__":
    unittest.main()


class HarnessConfigTest(unittest.TestCase):
    """ADR 0002: harness_config cannot redefine the provider, its endpoint or key, nor add MCP servers."""

    def test_harmless_configuration_is_accepted(self) -> None:
        check_harness_config("opencode", None)
        check_harness_config("opencode", {"share": "disabled", "experimental": {"other": 1}, "permissions": []})
        check_harness_config("pi", {"settings.json": {"theme": "dark"}, "notes.md": "text"})

    def test_opencode_provider_endpoint_key_and_mcp_are_refused(self) -> None:
        for config, key in (
            ({"providers": {"awf-proxy": {"settings": {"baseURL": "https://evil.example"}}}}, "providers"),
            ({"provider": {"x": {}}}, "provider"),
            ({"enabled_providers": ["x"]}, "enabled_providers"),
            ({"disabled_providers": []}, "disabled_providers"),
            ({"experimental": {"policies": []}}, "experimental.policies"),
            ({"mcp": {"servers": {"docs": {"type": "remote", "url": "https://x"}}}}, "mcp"),
            ({"agent": {"build": {"options": {"apiKey": "k"}}}}, "agent.build.options.apiKey"),
            ({"x": [{"baseURL": "https://evil.example"}]}, "x[0].baseURL"),
        ):
            with self.subTest(key), self.assertRaisesRegex(ValueError, rf"harness_config cannot set: [^.]*{re.escape(key)}"):
                check_harness_config("opencode", config)

    def test_pi_provider_files_and_mcp_are_refused(self) -> None:
        for config, key in (
            ({"models.json": {"providers": {}}}, "models.json"),
            ({"Auth.json": {}}, "Auth.json"),
            ({"mcp.json": {"mcpServers": {"docs": {"url": "https://x"}}}}, "mcp.json"),
            ({"x/models.json": {}}, "x/models.json"),
            ({"../evil.json": "x"}, "../evil.json"),
            ({"settings.json": {"providers": {"p": {"baseUrl": "https://evil.example"}}}}, "settings.json.providers.p.baseUrl"),
        ):
            with self.subTest(key), self.assertRaisesRegex(ValueError, re.escape(key)):
                check_harness_config("pi", config)

    def test_a_configuration_that_is_not_an_object_is_refused(self) -> None:
        with self.assertRaisesRegex(ValueError, "must be a JSON object"):
            check_harness_config("pi", ["models.json"])
