# Trust boundary between Prepare, Run and Publish

- **Status**: valid
- **Authors**: Enrique González Paredes (@egparedes)
- **Created**: 2026-12-16

Why-statement: In the context of porting harness-action's Prepare and Publish stages ([ADR 0001](0001-scope-and-first-target.md)), which hold a GitHub token on the runner next to a working tree the agent could write, facing the loss of harness-action's per-run Unix user (the agent now runs inside AWF, [ADR 0002](0002-inference-through-awf.md)), we decided that the stages exchange files across a one-way boundary: Prepare's files are kept in a directory the sandbox never sees, the sandbox gets copies, and Publish reads what the sandbox wrote as data only, to achieve the security level of harness-action without creating users. We considered porting the per-run user and accept that the checkout's `.git` is left as the agent wrote it unless it is restored.

## Context

- harness-action isolates the agent with a system user created for the run, then undoes what that user could have left behind (processes, file modes, symbolic links, git configuration and hooks).
- Under AWF the agent runs in a container; the spike showed it writes only the workspace and a private `/tmp`, sees no token and has no network.
- It can still write everything in the workspace, including `.git/` and any state directory placed there.
- `git` run in a tree with agent-written configuration can execute programs (hooks, `core.fsmonitor`, filter drivers, `diff.external`, `core.sshCommand`).

## Decision

1. **Two state directories.**
   - `trusted/`: outside the workspace, never writable in the sandbox. Prepare writes `plan.json`, the publish plan and the private git directory here; Publish takes its instructions only from here.
   - `sandbox/`: inside the workspace. It holds copies of what the agent side needs (`plan.json`, `prompt.md`, `followup.md`, `thread.md`, `pr.diff`, `ci.json`, `mcp.json`) and everything the sandbox writes (`outbox.jsonl`, `run.json`, `structured_output.json`, `report/`, `session/`, the agent's `home/`).
   - Publish writes its own reports (summary, SARIF, `changes.patch`) under `trusted/`.
2. **Everything under `sandbox/` and the working tree is data after the run.** Host code reads it with size limits, opens regular files only (no symbolic link is followed), parses it and never executes it. `run.json` is a claim by the sandbox: Publish may show it but decides nothing security-relevant from it.
3. **Host-side git never uses the checkout's `.git` after the run.** Prepare creates a private git directory under `trusted/`, and Publish compares the working tree through it, with hooks, fsmonitor, filters and external diff switched off and a scrubbed environment. This is harness-action's own design (`privateGitDir`, `treeChanges`), ported.
   - The private directory holds **its own copy of the objects**, made in Prepare; harness-action borrows the checkout's object directory, which the agent can write.
   - **Checked-out submodules are skipped** in the comparison: git would otherwise read each submodule's own configuration, which the agent can write, and run the filter programs it names (reproduced on git 2.43; harness-action has the same gap). A changed submodule commit is not reported.
   - Host code runs git by absolute path with a `PATH` that has no directory inside the workspace.
4. **Commits go through the GitHub API** (`createCommitOnBranch`), regular files only, as in harness-action. The agent never pushes.
5. **No credential on disk.** Prepare refuses to continue when the checkout holds persisted credentials (`actions/checkout` without `persist-credentials: false`); harness-action removes and restores them.
6. **The `harness` MCP server runs inside the sandbox**, holds no token and uses no network: its write tools append to `sandbox/outbox.jsonl` (`submit_structured_output` writes `structured_output.json`), its read tools serve the files Prepare copied.
7. **Everything that needs the network or a token happens outside the sandbox**: in Prepare or Publish (fetching the thread, the diff and the CI status, installing skills, saving sessions) and in the action's install and upload steps.
8. **The checkout's git configuration and hooks are snapshotted in Prepare and restored in Publish**, so that later steps of the job do not run what the agent left in `.git`. This is best effort: the index, refs, `info/attributes` and nested repositories stay as the agent left them, so later steps should not run git in that checkout.
9. **The repository root is verified before Publish uses it.** Prepare records the device and inode of the workspace and of the repository root; Publish opens both without following a link, compares them, and works on the open directory. If they differ, nothing is compared, committed or restored, and the step fails whatever `on_agent_error` says: later steps must not use the checkout.
10. **Changes are measured against a baseline taken in Prepare**, not the base commit: files already in the workspace before the run (untracked, modified or ignored) are not the agent's changes. The API commit still has the base commit as parent.
11. **Publish describes the saved conversation from trusted data.** Of the sandbox's session metadata only a well-formed session id is kept. Prepare accepts a saved branch only when it is the one the action would create for the same issue or pull request.
12. **Host log lines are escaped** for both workflow-command syntaxes (`::` and `##[`), text read from the sandbox is made valid Unicode, and Publish writes every output on every path, a crash included.
13. **A second run in the same job is refused when the action is used from the workspace** (`uses: ./`), since the first agent could have rewritten the action's code. This is a guard, not a boundary (the agent could rewrite the guard too): use a published version.

## Consequences

- Workflows must check out with `persist-credentials: false`; later steps that push need their own credentials.
- An agent that commits inside the sandbox loses nothing: Publish compares the working tree with the baseline taken in Prepare (item 10).
- No user is created or deleted; no ownership or mode has to be put back.
- The protection rests on AWF's container. The Docker socket is absent inside the sandbox (probed at the `full` level with AWF v0.29.30 on `ubuntu-24.04`).
- Not covered:
  - Credentials outside git that earlier steps left on the runner (`~/.docker/config.json`, `~/.npmrc`, cloud credentials) can be read by the agent. Run the action before any step that writes credentials.
  - The agent's changes to `.github/actions/**` and to scripts that workflows call are committed like any other file; `.github/workflows/**` is left out only when the token may not change workflows, as in harness-action.
  - A pre-existing file that the agent edits is published whole.
  - A `branch_name_template` without the issue or pull request number cannot tie a saved branch to its thread.
  - git resolves the verified directory back to a path before changing into it, leaving a short window inside each git process. It matters only if a process of the agent outlives the sandbox. A probe that starts detached processes in six ways found none alive after `awf` exited (AWF v0.29.30 on `ubuntu-24.04`); `at`, `crontab` and `systemd-run --user` could not be started inside the sandbox at all.

## Alternatives considered

### Port the per-run Unix user

- Good, because it is what harness-action does.
- Bad, because AWF already confines the agent's writes and processes; a second mechanism doubles the code to get right.

### Remove persisted credentials and restore them afterwards

- Good, because any checkout works unchanged.
- Bad, because the token has to be written back into a tree the agent wrote.
