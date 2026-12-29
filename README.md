# gh-auto

A test-bed for GitHub Actions and reusable workflows that run coding agents in a sandbox.

**Status: experimental.** Nothing here is released or meant to be called from other repositories yet.

The first target is a Python port of [harness-action](https://github.com/maxgfr/harness-action) for the opencode and pi harnesses, with the agent inside the [AWF](https://github.com/github/gh-aw-firewall) sandbox so that it never holds the provider key. Decisions ([`docs/adr/`](docs/adr/)):

- [0001](docs/adr/0001-scope-and-first-target.md): scope and first target.
- [0002](docs/adr/0002-inference-through-awf.md): the harness reaches the provider only through AWF.
- [0003](docs/adr/0003-python-and-dependencies.md): Python and dependencies.
- [0004](docs/adr/0004-trust-boundary-between-stages.md): the trust boundary between Prepare, Run and Publish.

The port runs as an action ([`action.yml`](action.yml)); [`AGENTS.md`](AGENTS.md) lists what is not ported. It has only run against a mock LLM and a mock GitHub API, never a real provider or real issues. [`spike/awf/`](spike/awf/) is the experiment that checked what AWF isolates.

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
- `extra_models` allows more models of the same provider; the proxy refuses any other.
- Local `skills` sources must be inside the workspace.
- The agent has no network: `loop_until` and `allow_bash` commands cannot download anything unless `allow_domains` names the hosts.
- The workspace must hold no hard-linked file (`find . -type f -links +1`), or AWF does not start. Clone with `--no-hardlinks`; with pnpm, set `package-import-method=copy`.
- Do not run git in the checkout in later steps of the same job.
- A failed run (harness error, limit reached, `loop_until` never passing, invalid structured output) commits nothing and opens no pull request: its changes are in `changes.patch` in the report artifact. `commit_on_agent_error: true` commits them anyway; `on_agent_error` only decides whether the job fails.

### Inputs and outputs

[`action.yml`](action.yml) describes every input and output, with its default. Only `model` and `inference_api_key` are required. By subject:

- **What to do:** `prompt`, `skills`, `skill`, `skills_token`, `json_schema`, `working_directory`.
- **When to run:** `trigger_phrase`, `label_trigger`, `assignee_trigger`, `ask_mode`, `allowed_bots`, `allowed_non_write_users`.
- **Harness and model:** `harness`, `model`, `extra_models`, `inference_api_key`, `harness_args`, `harness_config`, `mcp_config`.
- **What the agent may do:** `tools`, `allow_bash`, `allow_domains`, `max_steps`, `timeout_minutes`.
- **Conversation and loop:** `session`, `session_store`, `session_retention_days`, `session_key`, `max_iterations`, `loop_until`, `include_comments_by_actor`, `exclude_comments_by_actor`.
- **Changes:** `github_token`, `commit_mode`, `open_pr`, `base_branch`, `branch_prefix`, `branch_name_template`.
- **Reporting:** `track_progress`, `use_sticky_comment`, `post_comment`, `fail_on`, `on_agent_error`, `commit_on_agent_error`, `annotations`, `sarif`, `display_report`, `show_full_output`, `artifact`, `artifact_name`.

The `test_*` inputs are for this repository's tests only.

Outputs: `conclusion`, `mode`, `harness`, `model`, `findings_count`, `structured_output`, `branch_name`, `pr_number`, `pr_url`, `iterations`, `resumed`, `session_id`, `execution_file`, `report_dir`, and `cost_usd` (always empty in this port).

## License

BSD 3-Clause, see [LICENSE](LICENSE). Code ported or copied from other projects is listed in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
