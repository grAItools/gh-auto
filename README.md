# gh-auto

A test-bed for GitHub Actions and reusable workflows that run coding agents in a sandbox.

**Status: experimental.** Nothing here is released or meant to be called from other repositories yet.

The first target is a Python port of [harness-action](https://github.com/maxgfr/harness-action) for the opencode and pi harnesses, with the agent inside the [AWF](https://github.com/github/gh-aw-firewall) sandbox so that it never holds the provider key. The decisions are in [`docs/adr/`](docs/adr/):

- [0001](docs/adr/0001-scope-and-first-target.md): scope and first target.
- [0002](docs/adr/0002-inference-through-awf.md): the harness reaches the provider only through AWF.
- [0003](docs/adr/0003-python-and-dependencies.md): Python and dependencies.

The Run stage is ported (`src/gh_auto/`); [`AGENTS.md`](AGENTS.md) lists what is not. [`spike/awf/`](spike/awf/) holds the experiment that checked what AWF isolates.

## License

BSD 3-Clause, see [LICENSE](LICENSE). Code ported or copied from other projects is listed in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
