# Python, and when third-party packages are allowed

- **Status**: valid
- **Authors**: Enrique González Paredes (@egparedes)
- **Created**: 2026-12-15

Why-statement: In the context of porting harness-action's Node code to Python ([ADR 0001](0001-scope-and-first-target.md)), weighing simpler code with libraries against a supply chain that runs next to tokens, we decided to allow lightweight third-party packages under three rules and to keep the code that runs inside the sandbox on the standard library, to achieve readable code without lowering harness-action's level (its runtime has no dependencies). We considered the standard library everywhere and unrestricted dependencies, and accept an install step and a lockfile to maintain.

## Context

- harness-action has no runtime dependencies; only the harnesses are installed, from lockfiles with integrity hashes.
- The sandbox has the runner's Python and no network: nothing can be installed there at run time.
- The Publish stage holds the write token; whatever it imports runs with that token.
- ci-workflows uses the standard library only, started as `/usr/bin/python3 -I -S -B` (its ADR 0004): right for released workflows, stricter than a test-bed needs.

## Decision

1. **Dependencies are locked with hashes** and installed in a step that is given no token and no key. The step blanks `GITHUB_TOKEN` and `GH_TOKEN`, and the harness install script gets a reset environment (`PATH` and `HOME` only), so a secret the job's `env` holds under any name does not reach it. Not covered: the step's own shell keeps such a secret, and a process of the same user could read it from `/proc`; the step that sets up AWF takes `github.token` to verify the release's attestation (a `GH_TOKEN` of the job is blanked there, since `gh` would use it instead).
2. **Code that runs inside the sandbox uses the standard library only.**
3. **A package must remove a noticeable amount of code.** Likely candidates: a JSON Schema validator, a typed-model library for the stage contracts, an HTTP client.

Python that reads files the agent could have written runs with `-I`, so that it imports nothing from the working directory.

## Consequences

- The install step and lockfile appear with the first package; until then nothing is installed.
- The rules can be tightened to ci-workflows' regime if code moves there.

## Alternatives considered

### Standard library everywhere

- Good, because there is no install step and no supply chain.
- Bad, because schema validation and typed contracts would be written by hand.

### Unrestricted dependencies

- Good, because it is the least work.
- Bad, because unpinned third-party code would run with the write token.
