"""Structural checks of action.yml (no YAML parser: standard library only)."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ACTION = (ROOT / "action.yml").read_text(encoding="utf-8")
E2E_ACTION = (ROOT / ".github" / "workflows" / "e2e-action.yml").read_text(encoding="utf-8")
INPUTS = re.findall(r"(?m)^  ([a-z_]+):$", ACTION[ACTION.index("\ninputs:"):ACTION.index("\noutputs:")])
STEPS = {m.group(1): m.group(0) for m in re.finditer(r"(?ms)^    - name: ([^\n]+)\n.*?(?=^    - name: |\Z)", ACTION)}
RUN = "Run the agent under AWF"
GUARD = "Refuse a second run from the workspace"
CHECK = "Check the runner"
INSTALL = "Install the harness and gh-auto under /opt"


def script(step: str) -> str:
    """The ``run: |`` block of a step, as bash gets it."""
    return textwrap.dedent(STEPS[step].split("      run: |\n", 1)[1])


class ActionYmlTest(unittest.TestCase):
    def test_the_readme_names_every_input_and_output(self) -> None:
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        section = readme[readme.index("### Inputs and outputs"):readme.index("## License")]
        outputs = re.findall(r"(?m)^  ([a-z_]+):$", ACTION[ACTION.index("\noutputs:"):ACTION.index("\nruns:")])
        expected = {name for name in INPUTS if not name.startswith("test_")} | set(outputs)
        self.assertEqual(set(re.findall(r"`([a-z_]+)`", section)), expected)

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

    def test_a_second_run_from_the_workspace_is_refused_before_any_of_its_code_runs(self) -> None:
        self.assertEqual(next(iter(STEPS)), GUARD)
        self.assertNotIn("python3", script(GUARD))
        run = script(RUN)
        self.assertLess(run.index('"${RUNNER_TEMP}/gh-auto-agent-ran"'), run.index("gh-auto-awf"))
        bash = shutil.which("bash")
        if not bash:
            self.skipTest("no bash")
        with tempfile.TemporaryDirectory(prefix="gh-auto-guard-") as tmp:
            workspace, temp, published = Path(tmp, "ws"), Path(tmp, "temp"), Path(tmp, "actions", "gh-auto")
            for d in (workspace / "action-src", temp, published):
                d.mkdir(parents=True)

            def guard(action: Path) -> subprocess.CompletedProcess[str]:
                env = {"PATH": os.environ.get("PATH", os.defpath), "GITHUB_WORKSPACE": str(workspace),
                       "GITHUB_ACTION_PATH": str(action), "RUNNER_TEMP": str(temp)}
                return subprocess.run([bash, "-e", "-c", script(GUARD)], env=env, capture_output=True, text=True, timeout=30, check=False)

            self.assertEqual(guard(workspace / "action-src").returncode, 0)  # the first use
            (temp / "gh-auto-agent-ran").write_text("")                    # (what the Run step leaves)
            refused = guard(workspace / "action-src")
            self.assertEqual(refused.returncode, 1)
            self.assertIn("::error::gh-auto already ran an agent in this job", refused.stdout)
            self.assertEqual(guard(workspace).returncode, 1)                 # uses: ./
            self.assertEqual(guard(published).returncode, 0)                 # a published action may run again

    def test_the_end_to_end_check_runs_from_a_copy_made_before_the_agent(self) -> None:
        steps = re.split(r"(?m)^      - name: ", E2E_ACTION)
        names = [step.split("\n", 1)[0] for step in steps]
        copy, run, check = (names.index(n) for n in ("Keep a copy of the checker outside the workspace", "Run the action", "Check the result"))
        self.assertLess(copy, run)
        self.assertIn("action-src/tests/e2e/check_action.py", steps[copy])
        self.assertIn('python3 -I "${RUNNER_TEMP}/checker/check_action.py"', steps[check])
        for step in steps[run + 1:]:
            self.assertNotRegex(step, r"python3[^\n]*action-src/", "nothing in the workspace is run after the agent")
        imports = re.findall(r"(?m)^(?:from|import) (\w+)", (ROOT / "tests" / "e2e" / "check_action.py").read_text(encoding="utf-8"))
        self.assertTrue(set(imports) <= {"__future__", "argparse", "json", "re", "pathlib", "typing"}, imports)

    def test_the_install_script_gets_a_reset_environment(self) -> None:
        for step in ("Resolve", INSTALL):
            for name in ("GITHUB_TOKEN", "GH_TOKEN"):
                self.assertIn(f"        {name}: ''\n", STEPS[step], step)
            expressions = " ".join(re.findall(r"\$\{\{(.*?)\}\}", STEPS[step]))
            self.assertNotRegex(expressions, r"inputs\.(github_token|skills_token|inference_api_key)|github\.token|secrets\.", step)
        bash = shutil.which("bash")
        if not bash:
            self.skipTest("no bash")
        with tempfile.TemporaryDirectory(prefix="gh-auto-install-") as tmp:
            action, temp, stubs = Path(tmp, "action"), Path(tmp, "temp"), Path(tmp, "stubs")
            for d in (action / "harnesses" / "pi", temp, stubs):
                d.mkdir(parents=True)
            # A stand-in for install.sh that records the environment it gets; sudo does nothing.
            (action / "harnesses" / "pi" / "install.sh").write_text(f'mkdir -p "$1" && env > "{tmp}/seen"\n')
            (stubs / "sudo").write_text("#!/bin/sh\nexit 0\n")
            (stubs / "sudo").chmod(0o755)
            env = {"PATH": f"{stubs}{os.pathsep}{os.environ.get('PATH', os.defpath)}", "HOME": tmp, "HARNESS": "pi",
                   "GITHUB_ACTION_PATH": str(action), "RUNNER_TEMP": str(temp), "GITHUB_TOKEN": "canary-token",
                   "GH_TOKEN": "canary-token", "SOME_PROVIDER_KEY": "canary-key", "ACTIONS_RUNTIME_TOKEN": "canary-runtime"}
            done = subprocess.run([bash, "-c", script(INSTALL)], env=env, capture_output=True, text=True, timeout=30, check=False)
            self.assertEqual(done.returncode, 0, done.stderr)
            seen = Path(tmp, "seen").read_text()
            self.assertIn(f"HOME={tmp}\n", seen)  # (control: the record is the script's environment)
            self.assertNotIn("canary", seen)
            names = {line.split("=", 1)[0] for line in seen.splitlines()}
            self.assertTrue(names <= {"PATH", "HOME", "PWD", "SHLVL", "_", "OLDPWD"}, names)

    def test_another_platform_is_refused_before_anything_is_installed(self) -> None:
        names = list(STEPS)
        self.assertEqual(names.index(CHECK), 1)
        bash = shutil.which("bash")
        if not bash:
            self.skipTest("no bash")
        with tempfile.TemporaryDirectory(prefix="gh-auto-platform-") as tmp:
            for tool in ("docker", "sudo"):
                Path(tmp, tool).write_text("#!/bin/sh\nexit 0\n")
                Path(tmp, tool).chmod(0o755)
            for name in ("bash", "sh"):
                os.symlink(shutil.which(name) or bash, Path(tmp, name))

            def check(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
                return subprocess.run([bash, "-e", "-c", script(CHECK)], env={"PATH": tmp, **env}, capture_output=True, text=True,
                                      timeout=30, check=False)

            self.assertEqual(check({"RUNNER_OS": "Linux", "RUNNER_ARCH": "X64"}).returncode, 0)
            for env in ({"RUNNER_OS": "Linux", "RUNNER_ARCH": "ARM64"}, {"RUNNER_OS": "macOS", "RUNNER_ARCH": "X64"},
                        {"RUNNER_OS": "Windows", "RUNNER_ARCH": "X64"}, {}):
                with self.subTest(env):
                    refused = check(env)
                    self.assertEqual(refused.returncode, 1)
                    self.assertIn("::error::gh-auto needs a Linux x64 runner", refused.stdout)
            Path(tmp, "docker").unlink()
            refused = check({"RUNNER_OS": "Linux", "RUNNER_ARCH": "X64"})
            self.assertEqual((refused.returncode, refused.stdout), (1, "::error::gh-auto needs docker on the runner.\n"))

    def test_the_conclusion_is_skipped_only_when_resolve_said_so(self) -> None:
        self.assertIn("value: ${{ steps.publish.outputs.conclusion || (steps.resolve.outputs.skip == 'true' && 'skipped') || 'failure' }}", ACTION)
        self.assertIn("if: steps.resolve.outputs.skip != 'true'", STEPS["Prepare"])

    def test_the_sarif_upload_follows_what_publish_wrote(self) -> None:
        # (Publish reads the boolean: `yes` and `1` count as true)
        self.assertIn("      if: always() && steps.publish.outputs.sarif_file != ''\n", STEPS["Upload SARIF"])

    def test_a_token_of_the_job_does_not_reach_the_awf_setup(self) -> None:
        self.assertIn("      env:\n        GH_TOKEN: ''\n", STEPS["Set up AWF"])
        # The end-to-end job has one (the canary is not spelled here: that workflow searches the workspace for it).
        self.assertRegex(E2E_ACTION, r"(?m)^      GH_TOKEN: ghs_e2e_canary_\w+$")

    def test_the_report_upload_follows_the_boolean_resolve_read(self) -> None:
        self.assertIn("      if: always() && steps.resolve.outputs.upload_report == 'true' && steps.prepare.outputs.run == 'true'\n",
                      STEPS["Upload the report"])

    def test_dropped_inputs_are_gone(self) -> None:
        for name in ("harness_version", "base_url", "api_key_env", "budget_usd", "sandbox", "additional_permissions", "setup_node"):
            self.assertNotIn(name, INPUTS)
        self.assertIn("allow_domains", INPUTS)


if __name__ == "__main__":
    unittest.main()
