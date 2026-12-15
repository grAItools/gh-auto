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
- `spike/awf/`: the keyless spike that checks what AWF isolates (see its README). Throwaway code.
- `.github/workflows/spike-awf.yml`: runs the spike.
