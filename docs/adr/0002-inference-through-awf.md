# The harness reaches the provider only through AWF

- **Status**: valid
- **Authors**: Enrique González Paredes (@egparedes)
- **Created**: 2026-12-15

Why-statement: In the context of the harness-action port ([ADR 0001](0001-scope-and-first-target.md)), facing an agent that holds the provider key in its environment and has unrestricted network access, we decided to run the agent inside [AWF](https://github.com/github/gh-aw-firewall) with no allowed domain by default, the key held by AWF's API proxy, and providers chosen from a reviewed table of OpenAI-compatible endpoints, to achieve an agent that can neither read the key nor send data anywhere but the provider. We considered keeping the key in the agent's environment and a proxy of our own, and accept a narrower provider interface than harness-action's, Linux runners with Docker and sudo only, and a dependency on AWF's isolation.

## Context

- In harness-action the caller sets the provider key in `env:` on the action step. A composite action passes that environment to all its steps, so the key reaches the agent and also the Publish step, which holds the write token.
- AWF provides a sandbox (a chroot into the runner's filesystem, in containers), a domain allowlist, and an API-proxy sidecar that holds the real key and gives the agent a placeholder. The icon4py workflow and ci-workflows' agent review use it this way.
- AWF's API proxy forwards to one upstream per provider protocol. ci-workflows uses only the OpenAI listener: with AWF v0.29.12 the Anthropic listener's calls were not counted by the turn cap.
- AWF's documentation (v0.29.30, `docs/environment.md`) says that under `sudo -E` the host's `GITHUB_TOKEN` and `GH_TOKEN` are passed to the agent. The icon4py workflow calls `awf` with both the key and `GITHUB_TOKEN` in the environment.
- harness-action's tool levels above `read-only`, its web tools, extra MCP servers and `loop_until` commands can need the network.

## Decision

- **The agent runs inside AWF.** The Run stage starts `awf`, and the harness runs only there. This replaces harness-action's per-run Unix user (not verified yet, see the spike results).
- **No egress by default.** `network.allowDomains` is empty; an `allow_domains` input lets a caller widen it. Features that need the network fail without it and say so.
- **The key is an input, mapped only into the step that starts `awf`.** It is never set with `env:` on the action. `awf` is started with a reset environment that carries only the key and the endpoint; no GitHub token is in it.
- **Providers are a reviewed table** of name → OpenAI-compatible base URL (CSCS first). `model` stays `provider/model`. A new provider is a reviewed change. There is no free-form `base_url` and no `api_key_env`.
- **One wire**: the OpenAI chat-completions API on AWF's OpenAI listener. Native Anthropic and Gemini APIs, and OpenCode's built-in catalogue and free models, are not supported.
- **The models of a run are an explicit list**, set as AWF's `allowedModels`. `model` is the default one and `extra_models` adds others of the same provider, all on the run's one endpoint: the proxy allows them and the harness is configured with them. A request for any other model is refused by the proxy.
- **No `budget_usd`.** A custom endpoint has no price data. Bounds are AWF's turn cap and rate limits, `max_steps`, the timeout, and the key's own budget.
- **Publish treats the working tree as untrusted**, as harness-action does: the sandbox can write the checkout at the `edit` and `full` levels.
- **Linux x64 runners with Docker and sudo only.**

## Spike results

Measured by [`spike/awf/`](../../spike/awf/) on `ubuntu-24.04` with AWF v0.29.30, pi 1.5.2 and opencode 2.2.7, against a mock LLM and fake credentials (workflow run 2026-12-15, commit `421e689`).

1. **Environment.** No canary value (`GITHUB_TOKEN`, `GH_TOKEN`, another secret) was visible in the sandbox, whether `awf` was started with `sudo -E`, without sudo, or with a reset environment. This differs from AWF's documentation, which says the two GitHub tokens are passed under `sudo -E`; the reset environment stays the rule. The names `OPENAI_API_KEY` and `CODEX_API_KEY` exist in the sandbox with placeholder values.
2. **Key.** The key was visible nowhere in the sandbox (environment and readable `/proc/*/environ`), and the upstream received it on every request. The proxy refused a model outside `allowedModels` (403), but forwarded `GET /v1/models` and `POST /v1/embeddings` with the key: paths are not restricted.
3. **Filesystem.** Only the workspace given in `filesystem.allowWrite` and a private `/tmp` were writable; the rest of the checkout, the home directory and `/opt` were read-only, and `$RUNNER_TEMP` was not visible. The checkout's `.git/config` was readable. The agent runs as the runner's user (uid 1001, in the `docker` group).
4. **Network.** No egress: direct connections failed, and the proxy answered HTTPS with a self-signed certificate. Without `--enable-host-access` a service on the runner was unreachable; the spike enables it only so that the API proxy reaches the mock.
5. **Tools.** pi offered the model exactly the listed tools at each level. opencode's levels held in effect (no write at `read-only`, no shell at `edit`), but it also offered `skill` at every level and `opencode_worktree_remove` at `edit`, despite a deny rule for `opencode_*`. At every level a write outside the workspace failed.

Also found: opencode takes its project directory from `PWD`, not from the process's working directory.

Not verified: that AWF separates the agent from the other steps' processes as harness-action's per-run user does (the agent is the runner's user; the steps before and after it do not run at the same time), and the real provider.

## Consequences

- A sandbox escape exposes the key on the host; the key should be dedicated and low-budget, as in ci-workflows.
- Callers of harness-action must change how they pass the key, and can use fewer providers.
- AWF and its images are a pinned dependency, upgraded by reviewed changes; an upgrade repeats the spike's checks.

## Alternatives considered

### Keep the key in the agent's environment

- Good, because every provider and harness feature keeps working.
- Bad, because one prompt injection can publish or send the key.

### A proxy of our own (as in cscs-oc-review)

- Good, because one path and one method can be enforced, with a per-run client token.
- Bad, because it does not restrict egress, and it is one more component to maintain.

### Free-form `base_url`

- Good, because any endpoint works without a release.
- Bad, because whoever sets the input decides where the key is sent.
