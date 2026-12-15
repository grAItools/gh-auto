# Python, and when third-party packages are allowed

- **Status**: valid
- **Authors**: Enrique González Paredes (@egparedes)
- **Created**: 2026-12-15

Why-statement: In the context of porting harness-action's Node code to Python ([ADR 0001](0001-scope-and-first-target.md)), facing a trade-off between simpler code with libraries and a supply chain that runs next to tokens, we decided to allow lightweight third-party packages under three rules, and to keep the code that runs inside the sandbox on the standard library, to achieve readable code without lowering harness-action's level, whose runtime has no dependencies. We considered the standard library everywhere and unrestricted dependencies, and accept an install step and a lockfile to maintain.

## Context

- harness-action's own code has zero runtime dependencies; only the harnesses are installed, from lockfiles with integrity hashes.
- The sandbox has the runner's Python and no network, so nothing can be installed there at run time.
- The Publish stage holds the write token; whatever it imports runs with that token.
- ci-workflows uses the standard library only, started as `/usr/bin/python3 -I -S -B` (its ADR 0004). That regime fits released workflows; it is stricter than a test-bed needs.

## Decision

1. **Dependencies are locked with hashes** and installed in a step that holds no token and no key.
2. **Code that runs inside the sandbox uses the standard library only.**
3. **A package must remove a noticeable amount of code.** Likely candidates: a JSON Schema validator, a typed-model library for the stage contracts, an HTTP client.

Python that reads files the agent could have written runs with `-I`, so that it imports nothing from the working directory.

## Consequences

- An install step and a lockfile exist once the first package is added; until then nothing is installed.
- The rules can be tightened to ci-workflows' regime if code moves there.

## Alternatives considered

### Standard library everywhere

- Good, because there is no install step and no supply chain.
- Bad, because schema validation and typed contracts would be written by hand.

### Unrestricted dependencies

- Good, because it is the least work.
- Bad, because unpinned third-party code would run with the write token.
