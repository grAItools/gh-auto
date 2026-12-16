# gh-auto

A test-bed for GitHub Actions and reusable workflows that run coding agents in a sandbox. Decisions are recorded in [`docs/adr/`](docs/adr/); read them before changing the design.

## Rules

- **The agent never holds a credential.** The provider key goes only to the step that starts `awf`; no GitHub token is in that step's environment (ADR 0002).
- **Start `awf` with a reset environment** (`sudo --preserve-env=<names>`, never `sudo -E`).
- **Everything the sandbox could write is untrusted**: read it as data, with size limits, and never execute it.
- **Pin third-party actions by full commit SHA** with the tag as a comment; pin harnesses by lockfile.
- **Python**: standard library only inside the sandbox; other packages only under the rules of ADR 0003. Run Python that touches sandbox output with `-I`.
- **No real secret in tests.** Tests use a mock LLM and fake canary values.
- A new design decision gets an ADR in the format of the existing ones.

## Layout

- `docs/adr/`: decisions.
- `action.yml`: the composite action: Resolve, install under `/opt/gh-auto`, Prepare (GitHub token), Run under AWF (provider key only), Publish (GitHub token), uploads.
- `src/gh_auto/`: the port of harness-action. `run.py`, `runner.py`, `events.py`, `mcp_server.py`, `contract.py` and `adapters/` run **inside the sandbox** (standard library only); `awf.py` runs on the runner and is the only code that holds the provider key; `prepare.py` and `publish.py` are the stages that hold the GitHub token (trusted directory outside the workspace, sandbox output read as data through `safefs.py`).
- `bin/`: entry points, started with `python3 -I`. `gh-auto-prepare` and `gh-auto-publish` (runner); `gh-auto-awf` (runner) starts AWF, which starts `gh-auto-run` (sandbox); the harness starts `gh-auto-mcp` (sandbox).
- `harnesses/`: pinned installs of pi and opencode.
- `tests/`: unit tests (`python3 -B -m unittest discover -s tests -t .`), `tests/mock_github.py` (also a server for the end-to-end workflow), and `tests/e2e/` for the workflows that run the Run stage under AWF (`e2e-run.yml`) and the whole action (`e2e-action.yml`) against a mock LLM.
- `spike/awf/`: the spike behind ADR 0002. Throwaway code.

## Status of the port

Ported: the Run stage (harness under AWF, tool levels, limits, loop, sessions); the `harness` MCP server; the outbox contract and schema validator; the prompt builder and the publish renderers; mode detection, access control and inputs; skills; host-side git, the GitHub client and the commit helpers; the Prepare and Publish stages (`prepare.py`, `publish.py`, ADR 0004); `action.yml`. Not ported: the `cache` session store (only `artifact`), the harnesses codex and openclaw, `budget_usd` and `cost_usd` (always empty), `base_url`/`api_key_env` (providers come from `src/gh_auto/providers.json`), and the `sandbox` input (AWF always). `model` takes one model, the default; `extra_models` adds others of the same provider, which AWF's proxy allows and the harness configuration offers.
