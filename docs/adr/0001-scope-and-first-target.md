# Scope of gh-auto and its first target

- **Status**: valid
- **Authors**: Enrique González Paredes (@egparedes)
- **Created**: 2026-12-15

Why-statement: In the context of several coding-agent automations for GitHub with different architectures ([GridTools/ci-workflows](https://github.com/GridTools/ci-workflows), [maxgfr/harness-action](https://github.com/maxgfr/harness-action), [C2SM/icon4py#1577](https://github.com/C2SM/icon4py/pull/1577), [eth-cscs/cscs-oc-review](https://github.com/eth-cscs/cscs-oc-review)), facing the wish to try a more coherent design without the release process of a repository others depend on, we decided to make gh-auto a public test-bed whose first target is a Python port of harness-action for the opencode and pi harnesses, with the harness connected to the provider through AWF, to achieve a working base on which isolation designs can be compared. We considered starting from the ci-workflows workflows and deciding the isolation architecture first, and accept that the first version keeps harness-action's composite-action shape, whose isolation is by step and not by job.

## Context

- ci-workflows holds two released reusable workflows (PR Agent, agent review). Its agent review already combines AWF, job isolation and pluggable harnesses; its implementation is tied to one use case.
- harness-action is a composite action with three stages (Prepare, Run, Publish) that exchange files only, five harnesses and about 45 inputs. It keeps the GitHub token away from the agent, but gives the agent the provider key.
- The icon4py workflow runs a harness under AWF with no allowed domain, so the agent reaches only AWF's API proxy and never holds the key.
- Whether trust boundaries should be steps or jobs is not decided.

## Decision

- gh-auto is public and experimental. Designs proven here can move to ci-workflows later; nothing here replaces it.
- First target: a port of harness-action to Python, for **opencode** and **pi** only.
  - It is faithful in behaviour (inputs, outputs, scenarios), not in internal structure.
  - Its security level is at least harness-action's on every point, and higher on the provider key ([ADR 0002](0002-inference-through-awf.md)).
  - The three stages keep files as their only contract, so they can later run as separate jobs with artifacts in between.
  - harness-action's mock LLM and mock GitHub scenarios are the specification of the port.
- The idea of ci-workflows' agent review (a review by a sandboxed agent that explores the repository) is in scope as a configuration of the ported action; its implementation is not carried over.
- Deferred: the scheduled whole-repository review of icon4py#1577, and the choice between step and job isolation.
- Out of scope for now: PR Agent, which stays in ci-workflows.
- Tests are keyless at first (mock LLM, stub data); the repository holds no inference key.

## Consequences

- Deviations from harness-action's interface are recorded in ADR 0002 (providers, the key, the network).
- The port is a derivative work of harness-action (MIT): its copyright notice must be kept in the ported code's licence information.
- The release rules of ci-workflows (SHA-only pins for callers, release checklist, structure tests) are not applied here until something is meant for other repositories; third-party actions used here are still pinned by commit SHA.

## Alternatives considered

### Start from the ci-workflows workflows

- Good, because they are reviewed and already use AWF and job isolation.
- Bad, because their code is built around one use case each, and PR Agent is not a harness.

### Decide steps versus jobs first

- Good, because the unit (action or reusable workflow) follows from it.
- Bad, because the answer depends on what AWF isolates in practice, which the port and its spike will show.
