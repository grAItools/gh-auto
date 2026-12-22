"""Git on the runner: working-tree changes, credential detection, commits through the API.

Ported from harness-action (src/git.mjs). Runs on the runner, next to a GitHub
token, after the agent had the working tree (``.git/`` included). So
(ADR 0004):

- git never gets the token, nor a variable that redirects it (``GIT_DIR``,
  ``GIT_CONFIG_PARAMETERS``, ``GIT_SSH_COMMAND``…), through its environment;
- after the run, git compares the working tree only through a private git
  directory Prepare made (``private_git_dir``, with its own copy of the objects),
  with hooks, the fsmonitor, every filter driver, external diff and textconv
  switched off;
- git is run by absolute path, found in a ``PATH`` without any directory inside
  the workspace (``safe_path``, ``set_untrusted_dirs``);
- nothing in the working tree is read through a symbolic link, and only regular
  files are committed.

``is_repo``, ``head_sha``, ``repo_root``, ``private_git_dir``, ``snapshot_git`` and
``persisted_credentials`` read the checkout's own ``.git``: Prepare only, before
the agent runs.

Upstream's ``stripCredentials`` / ``restoreCredentials`` are not ported: Prepare
refuses to run when ``persisted_credentials`` finds any (ADR 0004, item 5).
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import time
from collections.abc import Callable, Sequence
from typing import Any

from .safefs import fd_path, identity, open_beneath, open_dir

# Never passed to git: the token, and the workflow-command files.
SECRET_ENV = re.compile(
    r"INPUT_.*|GITHUB_TOKEN|GH_TOKEN|GITHUB_PAT|ACTIONS_RUNTIME_TOKEN|ACTIONS_ID_TOKEN_REQUEST_TOKEN"
    r"|ACTIONS_ID_TOKEN_REQUEST_URL|ACTIONS_RESULTS_URL|ACTIONS_CACHE_URL|ACTIONS_RUNTIME_URL"
    r"|GITHUB_OUTPUT|GITHUB_ENV|GITHUB_PATH|GITHUB_STATE|GITHUB_STEP_SUMMARY|HARNESS_INPUTS"
)
# Of the GIT_* variables, only those that choose the global configuration and the identity are
# kept: the others can point git at another repository, add configuration, or name programs.
_GIT_ENV_KEPT = re.compile(r"GIT_CONFIG_GLOBAL|GIT_CONFIG_SYSTEM|GIT_CONFIG_NOSYSTEM|GIT_(AUTHOR|COMMITTER)_(NAME|EMAIL|DATE)")

_MAX_OUTPUT = 256 * 1024 * 1024
_FILE_LIMIT = 100 * 1024 * 1024  # GitHub refuses a file over 100 MiB
_TIMEOUT = 600


class GitError(Exception):
    """A git command failed. Its message holds git's stderr, never the environment."""

    def __init__(self, args: Sequence[str], returncode: int, stderr: str) -> None:
        super().__init__(f"git {_subcommand(args)} failed ({returncode}): {stderr.strip()[:2000]}")
        self.returncode = returncode
        self.stderr = stderr


def _subcommand(args: Sequence[str]) -> str:
    """The git command among ``args``, after the global options."""
    i = 0
    while i < len(args) and args[i].startswith("-"):
        i += 2 if args[i] in ("-c", "-C", "--git-dir", "--work-tree") else 1
    return " ".join(args[i:i + 1])


# ---------------------------------------------------------------------------------------------
# Which git. The agent can write the workspace: a program it planted in a directory of `PATH`
# inside it must never be what host code runs (upstream `safePath`). git is run by absolute
# path, found in a `PATH` without those directories, and its children get that `PATH` too.
# ---------------------------------------------------------------------------------------------
_untrusted: list[str] | None = None


def _inside(path: str, directory: str) -> bool:
    rel = os.path.relpath(path, directory)
    return rel == "." or not (rel == ".." or rel.startswith("../") or os.path.isabs(rel))


def untrusted_dirs() -> list[str]:
    """The directories the agent can write: those given to ``set_untrusted_dirs``, else
    ``$GITHUB_WORKSPACE``."""
    if _untrusted is not None:
        return list(_untrusted)
    workspace = os.environ.get("GITHUB_WORKSPACE", "")
    return [workspace] if workspace else []


def set_untrusted_dirs(directories: Sequence[str | os.PathLike[str]]) -> None:
    """Declare the directories the agent can write (the workspace), for every later call; and
    take them out of this process's own `PATH`, which every child inherits."""
    global _untrusted
    _untrusted = [os.fspath(d) for d in directories if os.fspath(d)]
    os.environ["PATH"] = safe_path(os.environ.get("PATH", ""), _untrusted)


def safe_path(path_value: str | None, untrusted: Sequence[str | os.PathLike[str]] | None = None) -> str:
    """``path_value`` without relative entries (they resolve against the working directory)
    and without any directory inside ``untrusted`` (default ``untrusted_dirs()``), links
    resolved on both sides."""
    roots = [os.path.realpath(os.fspath(d)) for d in (untrusted_dirs() if untrusted is None else untrusted) if os.fspath(d)]
    kept = []
    for entry in (path_value or "").split(os.pathsep):
        if not entry or not os.path.isabs(entry):
            continue
        real = os.path.realpath(entry)
        if not any(_inside(real, root) or _inside(os.path.abspath(entry), root) for root in roots):
            kept.append(entry)
    return os.pathsep.join(kept)


def git_executable() -> str:
    """The absolute path of git, looked up in ``safe_path($PATH)``."""
    found = shutil.which("git", path=safe_path(os.environ.get("PATH", "")) or os.defpath)
    if not found:
        raise GitError(["git"], 127, "git not found in PATH (directories inside the workspace are not searched)")
    return os.path.abspath(found)


def git_env(base: dict[str, str] | None = None, extra: dict[str, str] | None = None) -> dict[str, str]:
    """The environment git runs with: no secret, no GIT_* override, no prompt, a safe PATH."""
    env = {
        name: value
        for name, value in (os.environ if base is None else base).items()
        if not SECRET_ENV.fullmatch(name) and (not name.startswith("GIT_") or _GIT_ENV_KEPT.fullmatch(name))
    }
    if "PATH" in env:
        env["PATH"] = safe_path(env["PATH"])
    env["GIT_TERMINAL_PROMPT"] = "0"
    return {**env, **(extra or {})}


def git(args: Sequence[str], cwd: str | os.PathLike[str], *, env: dict[str, str] | None = None,
        input: str | None = None, pass_fds: Sequence[int] = ()) -> str:
    """Run git and return its stdout. stdin is closed unless ``input`` is given. ``pass_fds``:
    directory fds git gets, for a ``cwd`` or work tree given as ``fd_path``."""
    try:
        done = subprocess.run(
            [git_executable(), *args], cwd=cwd, env=git_env() if env is None else env,
            input=None if input is None else input.encode("utf-8", "surrogateescape"),
            stdin=subprocess.DEVNULL if input is None else None,
            capture_output=True, timeout=_TIMEOUT, check=False, pass_fds=tuple(pass_fds),
        )
    except (OSError, subprocess.SubprocessError) as err:
        raise GitError(list(args), -1, type(err).__name__) from None
    if done.returncode != 0:
        raise GitError(list(args), done.returncode, done.stderr.decode("utf-8", "replace"))
    if len(done.stdout) > _MAX_OUTPUT:
        raise GitError(list(args), 0, "output too large")
    return done.stdout.decode("utf-8", "surrogateescape")


def _try_git(args: Sequence[str], cwd: str | os.PathLike[str]) -> str | None:
    try:
        return git(args, cwd)
    except GitError:
        return None


def is_repo(cwd: str | os.PathLike[str]) -> bool:
    return (_try_git(["rev-parse", "--is-inside-work-tree"], cwd) or "").strip() == "true"


def head_sha(cwd: str | os.PathLike[str]) -> str:
    return (_try_git(["rev-parse", "HEAD"], cwd) or "").strip()


def repo_root(cwd: str | os.PathLike[str]) -> str:
    """Top of the working tree: ``git status`` paths are relative to it, not to ``cwd``."""
    return (_try_git(["rev-parse", "--show-toplevel"], cwd) or "").strip() or str(cwd)


# Files harnesses write into their working directory for themselves: never part of the agent's
# changes. That directory can be anywhere in the repository (`working_directory`). opencode keeps
# its state outside the working tree.
_ARTIFACT_DIRS = (".pi/sessions",)
HARNESS_ARTIFACTS = (re.compile(r"(?:^|/)\.pi/sessions/"),)


def _is_artifact(file: str) -> bool:
    return any(pattern.search(file) for pattern in HARNESS_ARTIFACTS)


# ---------------------------------------------------------------------------------------------
# git in a checkout the agent had its hands on. Configuration can make plain `git add` /
# `git diff` run programs: `core.fsmonitor`, a `post-index-change` hook, clean / smudge filters,
# `diff.external`, textconv. They are all switched off for these calls.
# ---------------------------------------------------------------------------------------------
_NO_HOOKS = ("-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "-c", "protocol.allow=never")
_NO_DIFF_PROGRAMS = ("--no-ext-diff", "--no-textconv")


def _inert_config(cwd: str, git_args: Sequence[str], env: dict[str, str], pass_fds: Sequence[int] = ()) -> list[str]:
    """`-c` overrides that turn hooks, the fsmonitor and every configured filter driver into no-ops."""
    drivers: dict[str, None] = {}
    try:
        keys = git([*git_args, *_NO_HOOKS, "config", "--name-only", "--get-regexp", r"^filter\."], cwd, env=env,
                   pass_fds=pass_fds)
    except GitError:
        keys = ""
    for key in keys.split("\n"):
        match = re.fullmatch(r"filter\.(.+)\.[^.]+", key)
        if match:
            drivers[match.group(1)] = None
    # (an empty command is a pass-through; `required` would turn that into an error)
    off = [arg for driver in drivers for kv in ("clean=", "smudge=", "process=", "required=false")
           for arg in ("-c", f"filter.{driver}.{kv}")]
    return [*_NO_HOOKS, *off]


# ---------------------------------------------------------------------------------------------
# Files of the working tree, opened without following any symbolic link on the way.
# ---------------------------------------------------------------------------------------------
_O_PATH_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)


def _regular_stat(root: str | int, rel: str) -> os.stat_result | None:
    with open_beneath(root, rel) as fd:
        return None if fd is None else os.fstat(fd)


def read_file_bytes(root: str | os.PathLike[str] | int, rel: str, limit: int = _FILE_LIMIT) -> bytes:
    """The bytes of the regular file ``root/rel`` (``root``: a path or a directory fd), never
    through a symbolic link.

    Raises ``ValueError`` (with the path only) when it is not one or is over ``limit``."""
    with open_beneath(root, rel) as fd:
        if fd is None:
            raise ValueError(f"{rel}: not a regular file")
        chunks = []
        size = 0
        while chunk := os.read(fd, 1 << 20):
            size += len(chunk)
            if size > limit:
                raise ValueError(f"{rel}: larger than {limit} bytes")
            chunks.append(chunk)
        return b"".join(chunks)


def _lexists_beneath(root: str | int, rel: str) -> bool:
    """Whether ``root/rel`` exists, every directory on the way a plain one (no link followed)."""
    parent, _, name = rel.rpartition("/")
    if not parent:
        try:
            if isinstance(root, int):
                os.stat(name, dir_fd=root, follow_symlinks=False)
            else:
                os.lstat(os.path.join(root, name))
            return True
        except OSError:
            return False
    with open_beneath(root, parent, directory=True) as fd:
        if fd is None:
            return False
        try:
            os.stat(name, dir_fd=fd, follow_symlinks=False)
            return True
        except OSError:
            return False


def _sha256(root: str | int, rel: str) -> str | None:
    """The sha256 of the regular file ``root/rel``, read in chunks."""
    with open_beneath(root, rel) as fd:
        if fd is None:
            return None
        digest = hashlib.sha256()
        while chunk := os.read(fd, 1 << 20):
            digest.update(chunk)
        return digest.hexdigest()


def _lfs_tracked(run: Callable[..., str], files: list[str]) -> list[str]:
    """The paths among ``files`` that `.gitattributes` hands to Git LFS (`filter=lfs`)."""
    # `-z`: path NUL attribute NUL value NUL …
    out = run(["check-attr", "-z", "--stdin", "filter"], input="\0".join(files)).split("\0")
    return [out[i] for i in range(0, len(out) - 2, 3) if out[i + 2] == "lfs"]


def _copy_objects(source: str, dest: str, *, depth: int = 0) -> None:
    """Copy an object directory byte by byte (regular files only), and the object directories it
    borrows from (`info/alternates`), so that nothing is shared with a directory the agent can
    write: not a file, not an inode (a hard link would be)."""
    for current, dirs, files in os.walk(source, followlinks=False):
        rel = os.path.relpath(current, source)
        target = dest if rel == "." else os.path.join(dest, rel)
        os.makedirs(target, exist_ok=True)
        dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(current, d))]
        for name in files:
            if rel == "info" and name in ("alternates", "http-alternates"):
                continue
            path, out = os.path.join(current, name), os.path.join(target, name)
            st = _lstat(path)
            if st is None or not stat.S_ISREG(st.st_mode) or os.path.lexists(out):
                continue  # (an object is named by its content: one already copied is the same)
            shutil.copyfile(path, out, follow_symlinks=False)
    alternates = os.path.join(source, "info", "alternates")
    if depth < 5 and os.path.isfile(alternates) and not os.path.islink(alternates):
        with open(alternates, encoding="utf-8", errors="replace") as file:
            for line in file.read().splitlines():
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                other = line if os.path.isabs(line) else os.path.normpath(os.path.join(source, line))
                if os.path.isdir(other):
                    _copy_objects(other, dest, depth=depth + 1)


def private_git_dir(root: str | os.PathLike[str], directory: str | os.PathLike[str]) -> str:
    """A git directory of the runner's own, for Publish to compare the working tree with.

    Made by Prepare, before the run. It holds its own copy of the checkout's objects (ADR 0004:
    upstream borrows them through alternates, from a directory the agent can write), and copies
    its shallow boundary and local excludes. Hooks, the fsmonitor and transports are off in its
    configuration too."""
    root, directory = os.fspath(root), os.path.abspath(directory)
    common = os.path.join(root, git(["rev-parse", "--git-common-dir"], root).strip())
    object_format = (_try_git(["rev-parse", "--show-object-format"], root) or "sha1").strip() or "sha1"
    shutil.rmtree(directory, ignore_errors=True)
    os.makedirs(os.path.dirname(directory), exist_ok=True)
    git(["init", "-q", "--bare", f"--object-format={object_format}", directory], os.path.dirname(directory))
    for key, value in (("core.bare", "false"), ("core.fsmonitor", "false"), ("core.hooksPath", "/dev/null"),
                       ("protocol.allow", "never")):
        git(["--git-dir", directory, "config", key, value], os.path.dirname(directory))
    shutil.rmtree(os.path.join(directory, "hooks"), ignore_errors=True)
    _copy_objects(os.path.join(os.path.realpath(common), "objects"), os.path.join(directory, "objects"))
    for name in ("shallow", os.path.join("info", "exclude")):
        source = os.path.join(common, name)
        if os.path.isfile(source) and not os.path.islink(source):
            shutil.copyfile(source, os.path.join(directory, name))
    return directory


def _is_utf8(path: str) -> bool:
    try:
        path.encode("utf-8")
        return True
    except UnicodeEncodeError:
        return False


def _scratch_git(cwd: str | os.PathLike[str] | int, git_dir: str, index: str) -> Callable[..., str]:
    """git on the working tree ``cwd`` (a path, or a directory fd: then git gets the fd and works
    on that very directory, through ``fd_path``) through the private git directory, with the
    scratch index ``index`` and everything that could run a program switched off."""
    if isinstance(cwd, int):
        where, fds = fd_path(cwd), (cwd,)
    else:
        where, fds = os.fspath(cwd), ()
    git_args = ["--git-dir", git_dir, "--work-tree", where]
    # (no lazy fetch from a partial-clone remote: a missing object is an error, not a download)
    env = git_env(extra={"GIT_INDEX_FILE": index, "GIT_NO_LAZY_FETCH": "1"})
    inert = _inert_config(where, git_args, env, fds)

    def run(args: Sequence[str], input: str | None = None, index: str | None = None) -> str:
        return git([*git_args, *inert, *args], where, env=env if index is None else {**env, "GIT_INDEX_FILE": index},
                   input=input, pass_fds=fds)

    return run


def _pathspecs(exclude: Sequence[str]) -> list[str]:
    pathspecs = [f":(exclude,glob)**/{d}/**" for d in _ARTIFACT_DIRS]
    return pathspecs + [f":(exclude,literal){d.strip('/')}" for d in exclude if d.strip("/")]


def _stage_worktree(run: Callable[..., str], cwd: str | os.PathLike[str] | int, base: str, exclude: Sequence[str]) -> None:
    """The scratch index: ``base``, then every change of the working tree (untracked files
    included, ignored ones not), checked-out submodules left as they are in ``base``."""
    root: str | int = cwd if isinstance(cwd, int) else os.fspath(cwd)
    run(["read-tree", base])
    # A submodule checked out in the working tree (it has a `.git`) is never looked into; one
    # that is gone, de-initialised or replaced by a file is compared as any other path.
    gitlinks = [path for entry in run(["ls-files", "-s", "-z"]).split("\0") if entry.startswith("160000 ")
                for path in [entry.split("\t", 1)[1]] if _lexists_beneath(root, f"{path}/.git")]
    for chunk in range(0, len(gitlinks), 1000):
        run(["update-index", "--skip-worktree", "-z", "--stdin"], input="\0".join(gitlinks[chunk:chunk + 1000]))
    run(["add", "-A", "--", ".", *_pathspecs(exclude)])


_BASELINE_IGNORED = "baseline-ignored"


def baseline_tree(cwd: str | os.PathLike[str], base: str, *, git_dir: str | os.PathLike[str],
                  exclude: Sequence[str] = ()) -> str:
    """The working tree as it is before the run, as a tree object in the private git directory
    (Prepare). Publish compares with it instead of ``base``: a file that was already there,
    untracked or modified (written by an earlier step, such as a credentials file of an auth
    action), and that the agent did not touch, is not the agent's change.

    Made as ``tree_changes`` stages the working tree (same scratch index, same switches, same
    skips). The ignored files present now are listed in ``git_dir`` too (a directory that is
    ignored as a whole, once): an agent that edits `.gitignore` does not turn them into changes."""
    git_dir = os.path.abspath(git_dir)
    index = os.path.join(git_dir, "baseline-index")
    try:
        run = _scratch_git(cwd, git_dir, index)
        _stage_worktree(run, cwd, base, exclude)
        tree = run(["write-tree"]).strip()
        ignored = run(["ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory", "--",
                       ".", *_pathspecs(exclude)])
        _write_new(os.path.join(git_dir, _BASELINE_IGNORED), ignored.encode("utf-8", "surrogateescape"), 0o600)
        return tree
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(index)


def _ignored_at_baseline(git_dir: str) -> Callable[[str], bool]:
    data = _read_bytes_nofollow(os.path.join(git_dir, _BASELINE_IGNORED), _MAX_OUTPUT)
    entries = [e for e in (data or b"").decode("utf-8", "surrogateescape").split("\0") if e]
    files = {e for e in entries if not e.endswith("/")}
    dirs = tuple(e for e in entries if e.endswith("/"))
    return lambda path: path in files or path.startswith(dirs)


def tree_changes(cwd: str | os.PathLike[str] | int, base: str = "HEAD", *, git_dir: str | os.PathLike[str],
                 exclude: Sequence[str] = (), baseline: str | None = None) -> dict[str, Any]:
    """What the working tree changes compared with the commit ``base`` (untracked files included).

    Returns ``{additions, deletions, skipped, lfs, executable, any, patch}`` (lists of paths):
      skipped    — cannot be committed through the API (symbolic links, nested repositories,
                   names that are not UTF-8);
      lfs        — tracked by Git LFS: not committed either;
      executable — new files committed without their executable bit.
    Everything is in the patch, a diff from ``base``.

    ``base`` is the commit the run started from: an agent that ran `git commit` leaves a clean
    tree. The comparison goes through a scratch index in ``git_dir`` (``private_git_dir``): the
    checkout's `.git` is never read. Paths are relative to the repository root ``cwd``: a path,
    or an fd on that directory (``safefs.open_dir``), which git and every read then go through.
    ``exclude``: more directories (relative to ``cwd``) that are never changes, e.g. the state
    directory of the run.

    ``baseline`` (``baseline_tree``, made before the run): only what differs from it is a
    change, so that what was in the working tree before the run is never taken for the agent's
    work; a path changed since is published whole (as a diff from ``base``), a deletion only
    of what ``base`` has. Files ignored at baseline time are never changes.

    A submodule of ``base`` that is checked out is not compared: `git add` would run
    `git status` inside it, with the submodule's own configuration, which the agent could write
    (filter drivers). A change of its commit is therefore not reported.
    """
    git_dir = os.path.abspath(git_dir)
    root: str | int = cwd if isinstance(cwd, int) else os.fspath(cwd)
    index = os.path.join(git_dir, "harness-index")
    published = os.path.join(git_dir, "harness-published-index")
    try:
        run = _scratch_git(cwd, git_dir, index)
        _stage_worktree(run, cwd, base, exclude)
        in_base: set[str] | None = None
        ignored: Callable[[str], bool] = lambda path: False  # noqa: E731
        if baseline:
            in_base = {p for p in run(["ls-tree", "-r", "-z", "--name-only", "--full-tree", base]).split("\0") if p}
            ignored = _ignored_at_baseline(git_dir)
        additions: list[str] = []
        deletions: list[str] = []
        skipped: list[str] = []
        executable: list[str] = []
        # `-z --name-status`: status NUL path NUL …
        fields = run(["diff", "--cached", "--name-status", "-z", "--no-renames", *_NO_DIFF_PROGRAMS, baseline or base]).split("\0")
        for i in range(0, len(fields) - 1, 2):
            status, file = fields[i], fields[i + 1]
            if _is_artifact(file):
                continue
            if status == "D":
                # (a file the baseline had and ``base`` has not: nothing to delete in a commit)
                if in_base is None or file in in_base:
                    deletions.append(file)
                continue
            if ignored(file):
                continue
            st = _regular_stat(root, file)
            # (a name that is not UTF-8 cannot be sent to the API either)
            if st is None or not _is_utf8(file):
                skipped.append(file)
                continue
            additions.append(file)
            # (the API creates every new file as 100644)
            new = status == "A" if in_base is None else file not in in_base
            if new and st.st_mode & 0o111:
                executable.append(file)
        # A file tracked by Git LFS must be committed as a pointer, with its content uploaded to
        # the LFS store. The API would commit the content itself: left out instead. Filters are
        # off, so a file Git LFS checked out reads as its content: it is unchanged when that
        # content is the object its pointer names.
        lfs_all = _lfs_tracked(run, additions) if additions else []
        unchanged = []
        for file in lfs_all:
            try:
                pointer = run(["cat-file", "blob", f"{base}:{file}"])
            except GitError:
                continue
            oid = re.search(r"^oid sha256:([0-9a-f]{64})$", pointer, re.M)
            if oid and _sha256(root, file) == oid.group(1):
                unchanged.append(file)
        lfs = [f for f in lfs_all if f not in unchanged]
        kept = [f for f in additions if f not in lfs_all]
        any_change = bool(kept or deletions or skipped or lfs)
        patch = ""
        if any_change:
            # The patch: ``base`` with exactly these paths as the working tree has them.
            staged = {}
            for entry in run(["ls-files", "-s", "-z"]).split("\0"):
                if "\t" in entry:
                    meta, path = entry.split("\t", 1)
                    staged[path] = meta.split(" ")
            zero = "0" * len(run(["rev-parse", f"{base}^{{tree}}"]).strip())
            lines = [f"{staged[f][0]} {staged[f][1]}\t{f}" for f in [*kept, *skipped, *lfs] if f in staged]
            lines += [f"0 {zero}\t{f}" for f in deletions]
            run(["read-tree", base], index=published)
            run(["update-index", "-z", "--index-info"], input="".join(f"{line}\0" for line in lines), index=published)
            patch = run(["diff", "--cached", "--binary", *_NO_DIFF_PROGRAMS, base], index=published)
        return {
            "additions": kept,
            "deletions": deletions,
            "skipped": skipped,
            "lfs": lfs,
            "executable": [f for f in executable if f not in lfs_all],
            "any": any_change,
            "patch": patch,
        }
    finally:
        for file in (index, published):
            with contextlib.suppress(FileNotFoundError):
                os.unlink(file)


# ---------------------------------------------------------------------------------------------
# Credentials. actions/checkout persists the job token in the local git config (or, from v6,
# in a file under $RUNNER_TEMP pulled in with includeIf). The agent must not be able to read
# it: Prepare refuses to run instead of removing it (ADR 0004, item 5).
# ---------------------------------------------------------------------------------------------
_HEADER_KEY = re.compile(r"http\.(.+\.)?extraheader", re.I | re.S)
_INCLUDE_KEY = re.compile(r"include(if\..*)?\.path", re.I | re.S)
_URL_KEY = re.compile(r"(remote\..*\.(push)?url|url\..*\.(insteadof|pushinsteadof))", re.I | re.S)
_USERINFO = re.compile(r"^[a-z][a-z0-9+.-]*://[^/@]*:[^/@]*@", re.I)


def config_files(cwd: str | os.PathLike[str]) -> list[str]:
    """The configuration file of the repository and of every submodule under its git directory
    (`.git/modules/…`, nested ones included): `actions/checkout` up to v5 writes the token into
    each of them when it checks submodules out."""
    git_dir = (_try_git(["rev-parse", "--absolute-git-dir"], cwd) or "").strip()
    if not git_dir:
        return []
    # (a linked worktree's own git directory has no config: it is in the common one)
    common = os.path.normpath(os.path.join(os.fspath(cwd), (_try_git(["rev-parse", "--git-common-dir"], cwd) or "").strip() or git_dir))
    files: list[str] = []

    def walk(directory: str, depth: int) -> None:
        try:
            with os.scandir(directory) as it:
                entries = list(it)
        except OSError:
            return
        is_git_dir = any(e.name == "HEAD" and e.is_file(follow_symlinks=False) for e in entries)
        if is_git_dir and any(e.name == "config" and e.is_file(follow_symlinks=False) for e in entries):
            files.append(os.path.join(directory, "config"))
        if depth >= 8:
            return
        # inside a git directory only `modules` holds more of them; above one (a submodule named
        # `libs/foo` lives in modules/libs/foo), any directory may
        for e in sorted(entries, key=lambda e: e.name):
            if e.is_dir(follow_symlinks=False) and (not is_git_dir or e.name == "modules"):
                walk(os.path.join(directory, e.name), depth + 1)

    walk(git_dir, 0)
    if common != git_dir:
        walk(common, 0)
    return list(dict.fromkeys(files))


def _config_names(config: str, cwd: str | os.PathLike[str]) -> list[str]:
    out = _try_git(["config", "--file", config, "--no-includes", "--null", "--name-only", "--list"], cwd) or ""
    return list(dict.fromkeys(name for name in out.split("\0") if name))


def _config_values(config: str, key: str, cwd: str | os.PathLike[str]) -> list[str]:
    out = _try_git(["config", "--file", config, "--no-includes", "--null", "--get-all", key], cwd) or ""
    return [value for value in out.split("\0") if value]


def _has_extraheader(file: str) -> bool:
    try:
        with open(file, "rb") as handle:
            return re.search(rb"extraheader", handle.read(16 * 1024 * 1024), re.I) is not None
    except OSError:
        return False


def persisted_credentials(cwd: str | os.PathLike[str], runner_temp: str | None = None) -> list[str]:
    """Where credentials persisted by actions/checkout are, as ``"<file>: <key>"`` lines.

    Looks at `http.<url>.extraheader` in the repository's and every submodule's configuration,
    at files those include (`includeIf.<cond>.path`, actions/checkout v6+), at
    `git-credentials-*.config` files directly under ``runner_temp`` (default ``$RUNNER_TEMP``),
    and at remote URLs that carry a password. Only names are returned, never a value."""
    found: list[str] = []
    for config in config_files(cwd):
        for key in _config_names(config, cwd):
            if _HEADER_KEY.fullmatch(key):
                found.append(f"{config}: {key}")
            elif _INCLUDE_KEY.fullmatch(key):
                for value in _config_values(config, key, cwd):
                    include = value if os.path.isabs(value) else os.path.join(os.path.dirname(config), value)
                    if _has_extraheader(include):
                        found.append(f"{include}: extraheader (included by {config}: {key})")
            elif _URL_KEY.fullmatch(key):
                if any(_USERINFO.match(value) for value in _config_values(config, key, cwd)):
                    found.append(f"{config}: {key} (a URL with a password)")
    temp = os.environ.get("RUNNER_TEMP", "") if runner_temp is None else runner_temp
    if temp:
        try:
            with os.scandir(temp) as it:
                names = sorted(e.name for e in it if e.is_file(follow_symlinks=False))
        except OSError:
            names = []
        for name in names:
            path = os.path.join(temp, name)
            if re.fullmatch(r"git-credentials-.*\.config", name) and _has_extraheader(path):
                entry = f"{path}: extraheader"
                if not any(f.startswith(entry) for f in found):
                    found.append(entry)
    return list(dict.fromkeys(found))


# ---------------------------------------------------------------------------------------------
# Signed commits: createCommitOnBranch commits as the token's identity and GitHub signs it.
# ---------------------------------------------------------------------------------------------
CREATE_COMMIT = """mutation($input: CreateCommitOnBranchInput!) {
  createCommitOnBranch(input: $input) { commit { oid url } }
}"""


def commit_via_api(*, github: Any, owner: str, repo: str, branch: str, expected_head_oid: str,
                   cwd: str | os.PathLike[str], changes: dict[str, Any], headline: str, body: str,
                   retries: int = 2, retry_delay: float = 2.0) -> dict[str, Any]:
    """Commit ``changes`` (regular files of ``cwd``, read without following links) on ``branch``."""
    additions = [{"path": p, "contents": base64.b64encode(read_file_bytes(cwd, p)).decode("ascii")}
                 for p in changes["additions"]]
    deletions = [{"path": p} for p in changes["deletions"]]
    input_ = {
        "branch": {"repositoryNameWithOwner": f"{owner}/{repo}", "branchName": branch},
        "message": {"headline": headline, "body": body},
        "fileChanges": {"additions": additions, "deletions": deletions},
        "expectedHeadOid": expected_head_oid,
    }
    attempt = 0
    while True:
        try:
            return github.graphql(CREATE_COMMIT, {"input": input_})["createCommitOnBranch"]["commit"]
        except Exception as err:  # noqa: BLE001 - classified below, re-raised when final
            # No answer at all, or a server-side failure: the only cases worth another try. A
            # refusal (an error GitHub answered with) is final.
            status = getattr(err, "status", None)
            transient = not status or status >= 500 or status == 429
            if not transient or attempt >= retries:
                raise
            # The commit may have been made all the same. Sending it again would then fail on
            # `expectedHeadOid` and report a commit that exists as lost: look at the branch first.
            try:
                landed = _landed_commit(github, owner, repo, branch, expected_head_oid, headline)
            except Exception:  # noqa: BLE001
                landed = None
            if landed:
                return landed
            time.sleep(retry_delay * 2 ** attempt)
            attempt += 1


def _landed_commit(github: Any, owner: str, repo: str, branch: str, expected_head_oid: str,
                   headline: str) -> dict[str, Any] | None:
    """The commit this run was creating, if the branch already carries it: our headline, on top
    of the expected head."""
    ref = github.get(f"/repos/{owner}/{repo}/git/ref/heads/{branch}") or {}
    head = (ref.get("object") or {}).get("sha")
    if not head or head == expected_head_oid:
        return None
    commit = github.get(f"/repos/{owner}/{repo}/git/commits/{head}") or {}
    parents = commit.get("parents") or []
    message = commit.get("message")
    ours = (bool(parents) and (parents[0] or {}).get("sha") == expected_head_oid
            and str("" if message is None else message).split("\n")[0] == headline)
    return {"oid": head, "url": commit.get("html_url")} if ours else None


def create_branch(*, github: Any, owner: str, repo: str, branch: str, sha: str) -> None:
    github.post(f"/repos/{owner}/{repo}/git/refs", {"ref": f"refs/heads/{branch}", "sha": sha})


# ---------------------------------------------------------------------------------------------
# Unified diff → commentable lines (RIGHT side) per file.
# ---------------------------------------------------------------------------------------------
_HUNK = re.compile(r"^@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", re.ASCII)


def commentable_lines(diff: str) -> dict[str, set[int]]:
    files: dict[str, set[int]] = {}
    current: str | None = None
    line = 0
    # Lines the current hunk still has to give, from its header. Inside a hunk every line is
    # content, whatever it looks like: an added line `++ x` reads `+++ x`, like a file header.
    old_left = 0
    new_left = 0
    for raw in diff.split("\n"):
        if old_left > 0 or new_left > 0:
            if raw.startswith("\\"):
                continue  # "\ No newline at end of file"
            if raw.startswith("-"):
                old_left -= 1
                continue
            if not raw.startswith("+"):
                old_left -= 1  # context
            new_left -= 1
            if current:
                files[current].add(line)
            line += 1
            continue
        if raw.startswith("+++ "):
            path = re.sub(r"^b/", "", raw[4:])
            current = None if path == "/dev/null" else path
            if current:
                files.setdefault(current, set())
            continue
        hunk = _HUNK.match(raw)
        if hunk:
            old_left = 1 if hunk.group(1) is None else int(hunk.group(1))
            line = int(hunk.group(2))
            new_left = 1 if hunk.group(3) is None else int(hunk.group(3))
    return files


# ---------------------------------------------------------------------------------------------
# The checkout's git configuration and hooks, as they were before the agent ran. Whatever the
# agent put in `.git` (configuration that runs programs, hooks, a `commondir` pointing
# elsewhere) is undone before any later step of the job runs git there.
# ---------------------------------------------------------------------------------------------
_REDIRECTS = ("commondir", "gitdir", "config.worktree")


def _lstat(path: str) -> os.stat_result | None:
    try:
        return os.lstat(path)
    except OSError:
        return None


def snapshot_git(root: str | os.PathLike[str], directory: str | os.PathLike[str]) -> str:
    """Save the configuration and hooks of the checkout and its submodules (Prepare, before the
    run). Returns the manifest's path, for ``restore_git``."""
    root, directory = os.path.abspath(root), os.path.abspath(directory)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    dot_git = os.path.join(root, ".git")
    st = _lstat(dot_git)
    content = None
    if st and stat.S_ISREG(st.st_mode):
        with open(dot_git, encoding="utf-8") as file:
            content = file.read()
    manifest: dict[str, Any] = {
        "root": root,
        "root_id": identity(os.stat(root)),
        "dot_git": {"ino": st.st_ino, "dir": stat.S_ISDIR(st.st_mode), "content": content} if st else None,
        "configs": [],
        "git_dirs": [],
    }
    for i, file in enumerate(config_files(root)):
        copy = os.path.join(directory, f"config-{i}")
        shutil.copyfile(file, copy)
        manifest["configs"].append({"file": file, "copy": copy, "mode": stat.S_IMODE(os.stat(file).st_mode)})
        git_dir = os.path.dirname(file)
        hooks = os.path.join(git_dir, "hooks")
        hooks_copy = os.path.join(directory, f"hooks-{i}")
        hooks_st = _lstat(hooks)
        has_hooks = bool(hooks_st and stat.S_ISDIR(hooks_st.st_mode))
        if has_hooks:
            shutil.rmtree(hooks_copy, ignore_errors=True)
            shutil.copytree(hooks, hooks_copy, symlinks=True)
        manifest["git_dirs"].append({
            "git_dir": git_dir,
            "hooks": hooks_copy if has_hooks else None,
            "present": [f for f in _REDIRECTS if os.path.lexists(os.path.join(git_dir, f))],
        })
    path = os.path.join(directory, "manifest.json")
    with open(path, "w", encoding="utf-8") as file:
        json.dump(manifest, file)
    return path


def _remove(path: str) -> None:
    """Remove a file, a link or a whole directory, never following a link."""
    st = _lstat(path)
    if st is None:
        return
    if stat.S_ISDIR(st.st_mode):
        shutil.rmtree(path, ignore_errors=True)
    else:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(path)


def _plain_dir_under(root: str, path: str) -> bool:
    """Whether every component from ``root`` down to ``path`` is a directory, not a link. Not a
    plain directory: the first offending component is removed (the agent made it)."""
    rel = os.path.relpath(path, root)
    if rel == ".":
        return True
    if rel.startswith(".."):
        return False
    current = root
    for part in rel.split(os.sep):
        current = os.path.join(current, part)
        st = _lstat(current)
        if st is None:
            return False
        if not stat.S_ISDIR(st.st_mode):
            _remove(current)
            return False
    return True


def _read_bytes_nofollow(path: str, limit: int = 16 * 1024 * 1024) -> bytes | None:
    try:
        fd = os.open(path, _O_PATH_FLAGS | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        data = os.read(fd, limit + 1)
        return None if len(data) > limit else data
    finally:
        os.close(fd)


def _write_new(path: str, data: bytes, mode: int) -> None:
    """Replace ``path`` with a new regular file, never writing through a link or a hard link."""
    _remove(path)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0), mode)
    try:
        os.write(fd, data)
        os.fchmod(fd, mode)
    finally:
        os.close(fd)


def write_report_file(directory: str | os.PathLike[str], name: str, data: str | bytes) -> str:
    """Write ``directory/name`` as a new file: a link or file the agent left there is replaced,
    never written through. ``directory`` itself must not be a link."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    dir_fd = os.open(directory, flags)
    try:
        st = _lstat_at(dir_fd, name)
        if st is not None:
            if stat.S_ISDIR(st.st_mode):
                raise IsADirectoryError(name)
            os.unlink(name, dir_fd=dir_fd)
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
                     0o644, dir_fd=dir_fd)
        with os.fdopen(fd, "wb") as file:
            file.write(data.encode("utf-8", "surrogateescape") if isinstance(data, str) else data)
    finally:
        os.close(dir_fd)
    return os.path.join(os.fspath(directory), name)


def _lstat_at(dir_fd: int, name: str) -> os.stat_result | None:
    try:
        return os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None


class RootReplacedError(Exception):
    """The repository root is no longer the directory Prepare recorded."""


def restore_git(manifest_file: str | os.PathLike[str]) -> list[str]:
    """Put back what ``snapshot_git`` saved. Returns what had to be undone, for the log.

    The root is the directory ``snapshot_git`` saw, opened without following a link at any
    component and checked by device and inode (``RootReplacedError`` otherwise, and nothing is
    touched); every path below is then taken through that open directory, not through its name.
    Nothing is written through a symbolic link: a link the agent put on the way to a git
    directory is removed, and that git directory is then left out (as one that went with a
    replaced `.git`)."""
    with open(manifest_file, encoding="utf-8") as file:
        m = json.load(file)
    fd = open_dir(m["root"], m.get("root_id"))
    if fd is None or not m.get("root_id"):
        if fd is not None:
            os.close(fd)
        raise RootReplacedError(f"{m['root']} is not the directory it was before the run (replaced, or a link): its git directory is left as it is")
    try:
        return _restore_git(m, fd)
    finally:
        os.close(fd)


def _restore_git(m: dict[str, Any], root_fd: int) -> list[str]:
    recorded = m["root"]
    root = fd_path(root_fd)

    def under(path: str) -> str:
        """``path`` (below the recorded root) below the open root instead."""
        rel = os.path.relpath(path, recorded)
        return root if rel == "." else os.path.join(root, rel)

    undone: list[str] = []
    dot_git = os.path.join(root, ".git")
    st = _lstat(dot_git)
    saved = m.get("dot_git")
    if saved and st and (st.st_ino != saved["ino"] or stat.S_ISDIR(st.st_mode) != saved["dir"]):
        # not the `.git` that was there: the agent's, which git must never read
        _remove(dot_git)
        undone.append(".git was replaced: removed")
        if saved["content"] is not None:
            _write_new(dot_git, saved["content"].encode("utf-8"), 0o644)
    elif saved and saved["content"] is not None and st and stat.S_ISREG(st.st_mode) \
            and _read_bytes_nofollow(dot_git) != saved["content"].encode("utf-8"):
        _write_new(dot_git, saved["content"].encode("utf-8"), 0o644)
        undone.append(".git (gitdir link) rewritten")
    for entry in m["configs"]:
        file, copy, mode = under(entry["file"]), entry["copy"], entry["mode"]
        if not _plain_dir_under(root, os.path.dirname(file)):
            continue  # (its git directory went with a replaced .git, or was a link: removed)
        now = _lstat(file)
        with open(copy, "rb") as handle:
            wanted = handle.read()
        if now and (not stat.S_ISREG(now.st_mode) or _read_bytes_nofollow(file) != wanted):
            undone.append(os.path.relpath(file, root))
        _write_new(file, wanted, mode)
    for entry in m["git_dirs"]:
        git_dir, hooks, present = under(entry["git_dir"]), entry["hooks"], entry["present"]
        if not _plain_dir_under(root, git_dir):
            continue
        dest = os.path.join(git_dir, "hooks")
        _remove(dest)
        if hooks:
            shutil.copytree(hooks, dest, symlinks=True)
        for name in _REDIRECTS:
            path = os.path.join(git_dir, name)
            if name not in present and os.path.lexists(path):
                _remove(path)
                undone.append(os.path.relpath(path, root))
    return undone


# ---------------------------------------------------------------------------------------------
# Prepare, before the run: check out another branch. The checkout holds no credential
# (ADR 0004, item 5), so the token goes to this one git process, in its environment, as an
# HTTP header for the server's own URL; never in an argument or on disk.
# ---------------------------------------------------------------------------------------------
_BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]*")


def fetch_and_checkout(cwd: str | os.PathLike[str], branch: str, *, token: str | None, server_url: str) -> None:
    """``git fetch origin <branch>`` and ``git checkout -B <branch> origin/<branch>``. A shallow
    checkout gets 50 commits of the branch; a complete one stays complete."""
    if not _BRANCH.fullmatch(branch) or ".." in branch:
        raise GitError(["fetch"], 1, f"not a branch name: {branch[:100]!r}")
    url = (_try_git(["remote", "get-url", "origin"], cwd) or "").strip()
    server = server_url.rstrip("/") + "/"
    extra = {}
    if token and url.startswith(server):
        header = base64.b64encode(f"x-access-token:{token}".encode()).decode("ascii")
        extra = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": f"http.{server}.extraheader",
                 "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {header}"}
    depth = ["--depth", "50"] if (_try_git(["rev-parse", "--is-shallow-repository"], cwd) or "").strip() == "true" else []
    try:
        git(["fetch", "--no-tags", *depth, "origin", f"+refs/heads/{branch}:refs/remotes/origin/{branch}"],
            cwd, env=git_env(extra=extra))
    except GitError as err:
        stderr = err.stderr
        for secret in filter(None, (extra.get("GIT_CONFIG_VALUE_0"), token)):
            stderr = stderr.replace(secret, "[redacted]")
        raise GitError(["fetch"], err.returncode, stderr) from None
    git(["checkout", "-q", "-B", branch, f"origin/{branch}"], cwd)
