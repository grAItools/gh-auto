# AWF spike

A keyless experiment for [ADR 0002](../../docs/adr/0002-inference-through-awf.md): it runs pi and opencode inside the [AWF](https://github.com/github/gh-aw-firewall) sandbox against a scripted mock LLM, at each tool level (`read-only`, `edit`, `full`), and reports what reaches the agent. It is throwaway code; the port will not import it.

[`spike-awf.yml`](../../.github/workflows/spike-awf.yml) runs it for each harness and tool level. Each job writes a table to its summary and uploads the raw files.

| File | Runs | Does |
| --- | --- | --- |
| `tests/e2e/mock_llm.py` | on the runner | An OpenAI-compatible endpoint. Records each request (tools offered, whether the real key arrived) and asks for tool calls chosen from the offered tools: a shell command, a write inside the checkout, a write outside the workspace. |
| `probe.py` | in the sandbox | Reports environment names, visible canary values, writable directories, reachable hosts and the API proxy's answers. |
| `probe.sh` | on the runner | Starts `probe.py` under AWF four ways: `sudo -E`, no sudo, a reset environment, and a reset environment without host access. |
| `run_harness.py` | in the sandbox | Configures and starts the harness for one tool level. |
| `host.py` | on the runner | Renders the AWF configuration; turns the results into the report. |

Every credential in the workflow is a fake canary value.

## Shared files

The pinned harness installs are in [`harnesses/`](../../harnesses/) and the mock LLM is [`tests/e2e/mock_llm.py`](../../tests/e2e/mock_llm.py); the end-to-end test of the Run stage uses both. The workflow now runs on demand only.
