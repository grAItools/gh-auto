"""Structural checks of action.yml (no YAML parser: standard library only)."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

ACTION = (Path(__file__).resolve().parent.parent / "action.yml").read_text(encoding="utf-8")
INPUTS = re.findall(r"(?m)^  ([a-z_]+):$", ACTION[ACTION.index("\ninputs:"):ACTION.index("\noutputs:")])
STEPS = {m.group(1): m.group(0) for m in re.finditer(r"(?ms)^    - name: ([^\n]+)\n.*?(?=^    - name: |\Z)", ACTION)}
RUN = "Run the agent under AWF"


class ActionYmlTest(unittest.TestCase):
    def test_the_provider_key_reaches_only_the_step_that_starts_awf_and_no_token_does(self) -> None:
        holders = [name for name, text in STEPS.items() if "inputs.inference_api_key" in text]
        self.assertEqual(holders, [RUN])
        run = STEPS[RUN]
        self.assertNotRegex(run, r"inputs\.(github_token|skills_token)|github\.token|secrets\.")
        for name in ("GITHUB_TOKEN", "GH_TOKEN", "INPUT_GITHUB_TOKEN", "INPUT_SKILLS_TOKEN"):
            self.assertIn(f"        {name}: ''\n", run)
        self.assertFalse(re.search(r"\$\{\{\s*toJSON\(inputs", ACTION))
        self.assertFalse("sudo -E" in ACTION)

    def test_prepare_and_publish_get_every_input_but_the_key(self) -> None:
        for step in ("Prepare", "Publish"):
            mapped = set(re.findall(r"INPUT_([A-Z_]+): \$\{\{ inputs\.([a-z_]+) \}\}", STEPS[step]))
            self.assertEqual({b for a, b in mapped if a.lower() == b}, set(INPUTS) - {"inference_api_key"}, step)

    def test_scripts_never_interpolate_expressions_and_run_python_isolated(self) -> None:
        for name, text in STEPS.items():
            script = text.split("      run:", 1)[1] if "      run:" in text else ""
            self.assertNotIn("${{", script, name)
            for call in re.findall(r"python3[^\n]*", script):
                self.assertIn("python3 -I", call, name)

    def test_third_party_actions_are_pinned_by_commit(self) -> None:
        for use in re.findall(r"(?m)^\s+uses: (\S+)( # \S+)?$", ACTION):
            self.assertRegex(use[0], r"^[\w.-]+/[\w./-]+@[0-9a-f]{40}$")
            self.assertTrue(use[1], use[0])

    def test_dropped_inputs_are_gone(self) -> None:
        for name in ("harness_version", "base_url", "api_key_env", "budget_usd", "sandbox", "additional_permissions", "setup_node"):
            self.assertNotIn(name, INPUTS)
        self.assertIn("allow_domains", INPUTS)


if __name__ == "__main__":
    unittest.main()
