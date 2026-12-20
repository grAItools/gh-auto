# gh-auto

A test-bed for GitHub Actions and reusable workflows that run coding agents in a sandbox.

**Status: experimental.** Nothing here is released or meant to be called from other repositories yet.

The first target is a Python port of [harness-action](https://github.com/maxgfr/harness-action) for the opencode and pi harnesses, with the agent inside the [AWF](https://github.com/github/gh-aw-firewall) sandbox so that it never holds the provider key. Decisions are in [`docs/adr/`](docs/adr/):

- [0001](docs/adr/0001-scope-and-first-target.md): scope and first target.
- [0002](docs/adr/0002-inference-through-awf.md): the harness reaches the provider only through AWF.
- [0003](docs/adr/0003-python-and-dependencies.md): Python and dependencies.
- [0004](docs/adr/0004-trust-boundary-between-stages.md): the trust boundary between Prepare, Run and Publish.

The port runs as an action ([`action.yml`](action.yml)); [`AGENTS.md`](AGENTS.md) lists what is not ported. It has only run against a mock LLM and a mock GitHub API, never against a real provider or real issues. [`spike/awf/`](spike/awf/) holds the experiment that checked what AWF isolates.

## Using it

```yaml
permissions:
  contents: write
  pull-requests: write
  issues: write
  actions: read # to resume a saved conversation
  checks: read # CI status for the agent
  security-events: write # only with `sarif: true`
steps:
  - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
    with:
      persist-credentials: false # required: the action refuses a checkout that holds credentials
  - uses: grAItools/gh-auto@<commit SHA>
    with:
      model: cscs/<model>
      inference_api_key: ${{ secrets.CSCS_INFERENCE_KEY }}
      prompt: Review this pull request.
```

- Use from another repository is untried: every test uses the action from its own checkout (`uses: ./`).
- Run it before any step that writes credentials to the runner. Used from the workspace (`uses: ./`), it runs only once per job.
- `extra_models` allows more models of the same provider; anything else is refused by the proxy.
- Local `skills` sources must be inside the workspace.
- The agent has no network: `loop_until` and `allow_bash` commands cannot download anything unless `allow_domains` names the hosts.
- Do not run git in the checkout in later steps of the same job.

## License

BSD 3-Clause, see [LICENSE](LICENSE). Code ported or copied from other projects is listed in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
