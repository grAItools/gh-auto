# The harness reaches the provider only through AWF

- **Status**: valid
- **Authors**: Enrique González Paredes (@egparedes)
- **Created**: 2026-12-15

Why-statement: In the context of the harness-action port ([ADR 0001](0001-scope-and-first-target.md)), facing an agent that holds the provider key and has unrestricted network access, we decided to run it inside [AWF](https://github.com/github/gh-aw-firewall) with no allowed domain by default, the key held by AWF's API proxy, and providers from a reviewed table of OpenAI-compatible endpoints, to achieve an agent that can neither read the key nor send data anywhere but the provider. We considered keeping the key in the agent's environment and a proxy of our own, and accept a narrower provider interface than harness-action's, Linux runners with Docker and sudo only, and a dependency on AWF's isolation.

## Context

- In harness-action the key is set in `env:` on the action step, which a composite action passes to all its steps: it reaches the agent and the Publish step, which holds the write token.
- AWF provides a sandbox (a chroot into the runner's filesystem, in containers), a domain allowlist, and an API-proxy sidecar that holds the real key and gives the agent a placeholder. The icon4py workflow and ci-workflows' agent review use it so.
- AWF's API proxy forwards to one upstream per provider protocol. ci-workflows uses only the OpenAI listener: with AWF v0.29.12 the Anthropic listener's calls were not counted by the turn cap.
- AWF's documentation (v0.29.30, `docs/environment.md`) says that under `sudo -E` the host's `GITHUB_TOKEN` and `GH_TOKEN` reach the agent. The icon4py workflow calls `awf` with both the key and `GITHUB_TOKEN` in the environment.
- harness-action's tool levels above `read-only`, web tools, extra MCP servers and `loop_until` commands can need the network.

## Decision

- **The agent runs inside AWF.** The Run stage starts `awf`; the harness runs only there. This replaces harness-action's per-run Unix user (not verified, see the spike results).
- **No egress by default.** `network.allowDomains` is empty; `allow_domains` widens it. Features that need the network fail without it. A URL MCP server is refused before the run; for the rest, the Run step warns after the run with the hosts AWF's proxy refused (from its audit log). Connections that do not go through the proxy fail without a warning.
- **The key is an input, mapped only into the step that starts `awf`**, never `env:` on the action. `awf` starts with a reset environment that carries only the key and the endpoint, no GitHub token.
- **Providers are a reviewed table** of name → OpenAI-compatible base URL (CSCS first); a new provider is a reviewed change. `model` stays `provider/model`. There is no free-form `base_url` and no `api_key_env`.
- **One wire**: the OpenAI chat-completions API on AWF's OpenAI listener. Native Anthropic and Gemini APIs, and OpenCode's built-in catalogue and free models, are not supported.
- **The models of a run are an explicit list**, set as AWF's `allowedModels`: `model` is the default and `extra_models` adds others of the same provider, all on the run's one endpoint. The harness is configured with them; the proxy refuses any other.
- **No `budget_usd`.** A custom endpoint has no price data. Bounds are AWF's turn cap and rate limits, `max_steps`, the timeout, and the key's own budget. The turn cap is `max_steps` plus 10 per iteration plus 10; the rate limits are 30 requests per minute and, per hour, the turn cap or 200 if that is more, so the hourly limit never ends a run before the turn cap.
- **Publish treats the working tree as untrusted**, as harness-action does: the sandbox can write the checkout at `edit` and `full`.
- **Linux x64 runners with Docker and sudo only.** The action checks this before it installs anything.

## Spike results

[`spike/awf/`](../../spike/awf/), on `ubuntu-24.04` with AWF v0.29.30, pi 1.5.2 and opencode 2.2.7, against a mock LLM and fake credentials (run 2026-12-15, commit `421e689`):

1. **Environment.** No canary value (`GITHUB_TOKEN`, `GH_TOKEN`, another secret) was visible in the sandbox under `sudo -E`, without sudo, or with a reset environment, unlike AWF's documentation; the reset environment stays the rule. `OPENAI_API_KEY` and `CODEX_API_KEY` exist with placeholder values.
2. **Key.** Visible nowhere in the sandbox (environment, readable `/proc/*/environ`); the upstream received it on every request. The proxy refused a model outside `allowedModels` (403) but forwarded `GET /v1/models` and `POST /v1/embeddings` with the key: paths are unrestricted.
3. **Filesystem.** Writable: the workspace (`filesystem.allowWrite`) and a private `/tmp`. Read-only: the rest of the checkout, the home directory and `/opt`; `$RUNNER_TEMP` was invisible. `.git/config` was readable. The agent is the runner's user (uid 1001, in the `docker` group).
4. **Network.** No egress: direct connections failed; the proxy answered HTTPS with a self-signed certificate. A service on the runner was unreachable without `--enable-host-access`, which the spike enables only for the API proxy to reach the mock.
5. **Tools.** pi offered exactly the listed tools at each level. opencode's levels held in effect (no write at `read-only`, no shell at `edit`), but it also offered `skill` at every level and `opencode_worktree_remove` at `edit`, despite a deny rule for `opencode_*`. A write outside the workspace failed at every level.

Also found: opencode takes its project directory from `PWD`, not from the process's working directory.

Not verified: that AWF separates the agent from other steps' processes as harness-action's per-run user does (the agent is the runner's user; the steps before and after it do not run at the same time), and the real provider.

## Consequences

- A sandbox escape exposes the key on the host: use a dedicated, low-budget key, as in ci-workflows.
- Callers of harness-action must pass the key differently and have fewer providers.
- A hard-linked file in the workspace stops AWF from starting (v0.29.30; the code is the same in v0.30.3), wherever its other link is. AWF then compares it with the host's executables, among them its own packaged files, whose directories all report inode 0, and takes them for a recursive mount. The Run step explains the failure; it does not break the links, which would change the caller's files.
- AWF and its images are a pinned dependency, upgraded by reviewed changes that repeat the spike's checks.

## Alternatives considered

### Keep the key in the agent's environment

- Good, because every provider and harness feature keeps working.
- Bad, because one prompt injection can publish or send the key.

### A proxy of our own (as in cscs-oc-review)

- Good, because one path and one method can be enforced, with a per-run client token.
- Bad, because it does not restrict egress and is one more component to maintain.

### Free-form `base_url`

- Good, because any endpoint works without a release.
- Bad, because whoever sets the input decides where the key is sent.
