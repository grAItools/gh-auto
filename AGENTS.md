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
- `src/gh_auto/`: the port of harness-action. `run.py`, `runner.py`, `events.py`, `mcp_server.py`, `contract.py` and `adapters/` run **inside the sandbox** (standard library only); `awf.py` runs on the runner and is the only code that holds the provider key.
- `bin/`: entry points. `gh-auto-awf` (runner) starts AWF, which starts `gh-auto-run` (sandbox); the harness starts `gh-auto-mcp` (sandbox).
- `harnesses/`: pinned installs of pi and opencode.
- `tests/`: unit tests (`python3 -B -m unittest discover -s tests -t .`), and `tests/e2e/` for the workflow that runs the Run stage under AWF against a mock LLM.
- `spike/awf/`: the spike behind ADR 0002. Throwaway code.

## Status of the port

Ported: the Run stage (harness under AWF, tool levels, limits, loop, sessions); the `harness` MCP server (`mcp_server.py`, registered when `mcp.json` is in the state directory); the outbox contract and schema validator (`contract.py`); the prompt builder and the publish renderers (`prompt.py`, `render.py`); mode detection, access control and inputs (`modes.py`, `inputs.py`); skills (`skills.py`); host-side git, the GitHub client and the commit helpers (`git.py`, `github_api.py`, `commit.py`). Not ported yet: the Prepare and Publish stage functions that tie these together, and `action.yml`.
