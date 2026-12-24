from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

import tests.support  # noqa: F401

from gh_auto import awf

PROVIDERS = {"cscs": "https://api.inference.cscs.ch/v1"}


class AwfTest(unittest.TestCase):
    def test_resolve_model(self) -> None:
        self.assertEqual(awf.resolve_model("cscs/zai-org/GLM-5.3", PROVIDERS), (PROVIDERS["cscs"], "zai-org/GLM-5.3"))
        for bad in ("GLM", "openai/gpt", "cscs/", "cscs/@format x", "cscs/a b", "CSCS/x", "cscs/x\n"):
            with self.subTest(bad), self.assertRaises(ValueError):
                awf.resolve_model(bad, PROVIDERS)

    def test_the_models_of_a_run_share_one_provider(self) -> None:
        providers = {**PROVIDERS, "other": "https://other.example/v1"}
        self.assertEqual(awf.resolve_models(["cscs/a", "cscs/b", "cscs/a"], providers), (PROVIDERS["cscs"], ["a", "b"]))
        for bad in ([], ["cscs/a", "other/b"]):
            with self.subTest(bad), self.assertRaises(ValueError):
                awf.resolve_models(bad, providers)

    def test_several_models_are_all_allowed_at_the_proxy(self) -> None:
        base_url, ids = awf.resolve_models(["cscs/big", "cscs/small", "cscs/org/name"], {"cscs": PROVIDERS["cscs"]})
        config = awf.awf_config(workspace="/w", models=ids, allow_domains=[], max_turns=1, timeout_minutes=1)
        self.assertEqual(config["apiProxy"]["allowedModels"], ["openai/big", "openai/small", "openai/org/name"])
        self.assertEqual(config["apiProxy"]["targets"], {"openai": {"baseUrlEnv": awf.BASE_URL_ENV}})

    def test_config(self) -> None:
        config = awf.awf_config(workspace="/w", models=["a/b"], allow_domains=[], max_turns=80, timeout_minutes=30)
        self.assertEqual(config["network"]["allowDomains"], [])
        self.assertEqual(config["apiProxy"]["allowedModels"], ["openai/a/b"])
        self.assertEqual(config["filesystem"]["allowWrite"], ["/w"])
        # the hourly limit is never below the turn cap (220 with the default inputs)
        self.assertEqual(config["rateLimiting"]["requestsPerHour"], 200)
        big = awf.awf_config(workspace="/w", models=["m"], allow_domains=[], max_turns=220, timeout_minutes=30)
        self.assertEqual(big["rateLimiting"], {"requestsPerMinute": 30, "requestsPerHour": 220})
        ok = awf.awf_config(workspace="/w", models=["m"], allow_domains=["pypi.org", "*.npmjs.org"], max_turns=1, timeout_minutes=1)
        self.assertEqual(len(ok["network"]["allowDomains"]), 2)
        for bad in ("*", "localhost", "host.docker.internal:80", "a.com/x", "http://a.com", "a.com,b.com", "-x.com"):
            with self.subTest(bad), self.assertRaises(ValueError):
                awf.awf_config(workspace="/w", models=["m"], allow_domains=[bad], max_turns=1, timeout_minutes=1)

    def test_command_and_output(self) -> None:
        args = argparse.Namespace(awf_bin="/usr/local/bin/awf", diag_dir="/d", image_tag="t", workspace="/w",
                                  host_access=False, root="/opt/gh-auto", state_dir="/w/state")
        command = awf.awf_command(args, "/d/awf.json")
        self.assertEqual(command[:2], ["/usr/bin/sudo", "--preserve-env=OPENAI_API_KEY,GH_AUTO_OPENAI_BASE_URL"])
        self.assertNotIn("-E", command)
        self.assertNotIn("--enable-host-access", command)
        self.assertEqual(command[command.index("--") + 1:], ["/usr/bin/python3", "-I", "-S", "-B", "/opt/gh-auto/bin/gh-auto-run", "/w/state"])
        self.assertEqual(awf.safe_line(b"::error::x\r\n"), "awf| ::error::x")
        self.assertNotIn("##[", awf.safe_line(b"a ##[error]x"))

    def test_a_hard_link_failure_is_explained(self) -> None:
        # AWF v0.29.30's own line, from a run whose workspace held hard-linked files
        fatal = ("[ERROR] Fatal error: Error: Cannot safely protect host executables through recursive mount: "
                 "/snapshot/gh-aw-firewall/dist/agent-runtime")
        for text, code, explained in ((fatal, 1, True), (fatal, 0, False), ("[ERROR] Fatal error: other", 1, False)):
            with self.subTest(text=text, code=code), tempfile.TemporaryDirectory() as tmp:
                script = f"import sys; print({text!r}); sys.exit({code})"
                out = io.StringIO()
                with (
                    mock.patch.object(awf, "awf_command", return_value=[sys.executable, "-c", script]),
                    mock.patch.object(awf, "MOUNT_POINTS", ()),
                    mock.patch.dict(os.environ, {awf.KEY_ENV: "fake-key"}),
                    mock.patch.object(sys, "argv", ["gh-auto-awf", "--model", "cscs/m", "--workspace", tmp, "--state-dir", tmp + "/state",
                                                    "--root", tmp, "--awf-bin", "awf", "--image-tag", "t", "--diag-dir", tmp + "/d"]),
                    contextlib.redirect_stdout(out),
                ):
                    self.assertEqual(awf.main(), code)
                self.assertIn("awf| " + text, out.getvalue())
                self.assertEqual(awf.HARD_LINK_ERROR in out.getvalue(), explained)

    def test_refused_hosts_are_reported_and_only_host_shaped_names(self) -> None:
        def event(host: object, decision: str = "TCP_DENIED") -> bytes:
            return json.dumps({"event": "http_access", "host": host, "decision": decision}).encode()

        audit = b"\n".join([event("example.com:443"), event("Example.com"), event("ok.test:443", "TCP_TUNNEL"), b"not json", b"[1]",
                            event("x::error::y"), event("a b"), event(None), event("a" * 300 + ".com"), event("pypi.org:443")])
        self.assertEqual(awf.blocked_hosts(audit), ["example.com", "pypi.org"])
        self.assertEqual(awf.blocked_hosts(b""), [])
        line = awf.blocked_warning(["example.com", "pypi.org"])
        self.assertEqual(line, "::warning::The sandbox refused connections to example.com, pypi.org. "
                               "If the run needs them, add them to allow_domains.")
        many = awf.blocked_warning([f"h{n}.test" for n in range(25)])
        self.assertIn("h19.test and 5 more.", many)
        self.assertNotIn("h20.test", many)


if __name__ == "__main__":
    unittest.main()
