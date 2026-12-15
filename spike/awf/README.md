# AWF spike

A keyless experiment for [ADR 0002](../../docs/adr/0002-inference-through-awf.md): it runs pi and opencode inside the [AWF](https://github.com/github/gh-aw-firewall) sandbox against a scripted mock LLM, at each tool level (`read-only`, `edit`, `full`), and reports what reaches the agent. It is throwaway code; the port will not import it.

[`spike-awf.yml`](../../.github/workflows/spike-awf.yml) runs it for each harness and tool level. Each job writes a table to its summary and uploads the raw files.

| File | Runs | Does |
| --- | --- | --- |
| `mock_llm.py` | on the runner | An OpenAI-compatible endpoint. Records each request (tools offered, whether the real key arrived) and asks for tool calls chosen from the offered tools: a shell command, a write inside the checkout, a write outside the workspace. |
| `probe.py` | in the sandbox | Reports environment names, visible canary values, writable directories, reachable hosts and the API proxy's answers. |
| `probe.sh` | on the runner | Starts `probe.py` under AWF four ways: `sudo -E`, no sudo, a reset environment, and a reset environment without host access. |
| `run_harness.py` | in the sandbox | Configures and starts the harness for one tool level. |
| `host.py` | on the runner | Renders the AWF configuration; turns the results into the report. |
| `harnesses/` | on the runner | Pinned installs of both harnesses. |

Every credential in the workflow is a fake canary value.

## Provenance

`harnesses/` (the install scripts, `package.json`, lockfiles and `node.pin`) is copied unchanged, with its licence ([`harnesses/LICENSE`](harnesses/LICENSE)), from [GridTools/ci-workflows](https://github.com/GridTools/ci-workflows) at `fce7201` (`agent-review/harnesses/`, BSD 3-Clause, © 2026 ETH Zurich). The harness configuration in `run_harness.py` is adapted from the `run.sh` adapters of the same directory.
