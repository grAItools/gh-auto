# gh-auto

A test-bed for GitHub Actions and reusable workflows that run coding agents in a sandbox.

**Status: experimental.** Nothing here is released or meant to be called from other repositories yet.

The first target is a Python port of [harness-action](https://github.com/maxgfr/harness-action) for the opencode and pi harnesses, with the agent inside the [AWF](https://github.com/github/gh-aw-firewall) sandbox so that it never holds the provider key. The decisions are in [`docs/adr/`](docs/adr/):

- [0001](docs/adr/0001-scope-and-first-target.md): scope and first target.
- [0002](docs/adr/0002-inference-through-awf.md): the harness reaches the provider only through AWF.
- [0003](docs/adr/0003-python-and-dependencies.md): Python and dependencies.

[`spike/awf/`](spike/awf/) checks what AWF isolates before the port starts.
