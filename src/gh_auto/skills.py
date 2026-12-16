"""Agent Skills source parsing, discovery and installation.

Ported from harness-action (src/skills.mjs), with ``check_skill_available``
from src/stages/prepare.mjs. Only the pi and opencode repository skill
directories are supported, alongside the generic agents and Claude ones.

This module runs in Prepare, where a private-repository token may be present.
Git gets that token only through a per-process configuration environment, and
is run by absolute path, found outside the workspace (``git.safe_path``). Its
arguments never contain the token, its environment is allowlisted, hooks and
submodules are disabled, and errors are reduced to redacted git output.
Installed files are data for an untrusted agent: symbolic links are skipped.

The repository's skill directories come from the checkout, which a pull request
from a fork can fill: no symbolic link is followed there, at any component
(``.claude`` itself included). A source shaped like ``owner/repo`` is always that
GitHub repository; a directory of the checkout is a source only when written as
a path (``./owner/repo`` or an absolute path).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import base64
import os
import re
import shutil
import stat
import subprocess
import tempfile
from typing import Any

from .git import GitError, git_executable, safe_path

REPO_SKILL_DIRS = (".agents/skills", ".claude/skills", ".opencode/skills", ".pi/skills")
_SKIP_DIRS = {"node_modules", ".git", "dist", "build", "vendor", ".venv", "target"}
_NO_HOOKS = ("-c", "core.hooksPath=/dev/null")
_GIT_ENV_ALLOWLIST = {
    "PATH", "HOME", "TMPDIR", "TMP", "TEMP", "XDG_CACHE_HOME",
    "LANG", "LC_ALL", "LC_CTYPE",
    "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT",
    "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM",
    "SSH_AUTH_SOCK",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    "http_proxy", "https_proxy", "all_proxy", "no_proxy",
    "SSL_CERT_FILE", "SSL_CERT_DIR",
}


def parse_source(raw: str, *, cwd: str | os.PathLike[str] | None = None) -> dict[str, Any]:
    """Parse owner/repo, an HTTP git URL, or a local source directory.

    ``owner/repo`` (with ``@ref`` and ``#skill``) always names the GitHub repository, even when
    the checkout has a directory of that name: a directory is written as a path (``./…``)."""
    directory = os.getcwd() if cwd is None else os.fspath(cwd)
    source = raw.strip()
    if source.startswith((".", "/", "~")):
        expanded = re.sub(r"^~(?=/)", os.path.expanduser("~"), source, count=1)
        return {"type": "local", "path": os.path.abspath(os.path.join(directory, expanded)), "raw": source}

    resolved = os.path.abspath(os.path.join(directory, source))
    skill = None
    rest = source
    hash_at = rest.find("#")
    if hash_at >= 0:
        skill = rest[hash_at + 1:] or None
        rest = rest[:hash_at]
    ref = None
    match = re.fullmatch(r"([\w.-]+)/([\w.-]+?)(?:\.git)?(?:@([^@\s]+))?", rest, re.ASCII)
    if match:
        url = f"https://github.com/{match[1]}/{match[2]}.git"
        ref = match[3]
    elif re.match(r"^https?://", rest):
        at = rest.rfind("@")
        slash = rest.rfind("/")
        if at > slash:
            ref = rest[at + 1:]
            rest = rest[:at]
        url = rest if rest.endswith(".git") else f"{rest}.git"
    elif os.path.exists(resolved):
        return {"type": "local", "path": resolved, "raw": source}
    else:
        raise ValueError(
            f'Cannot parse skill source "{raw}" '
            "(expected owner/repo[@ref][#skill], a git URL or a local path)"
        )
    return {"type": "git", "url": url, "ref": ref, "skill": skill, "raw": source}


def parse_frontmatter(text: str) -> dict[str, str]:
    """Read the small YAML-frontmatter subset used by ``SKILL.md``."""
    match = re.match(r"^---\r?\n([\s\S]*?)\r?\n---", text)
    if not match:
        return {}
    result: dict[str, str] = {}
    lines = re.split(r"\r?\n", match[1])
    index = 0
    while index < len(lines):
        item = re.match(r"^([A-Za-z0-9_-]+):\s*(.*)$", lines[index])
        if not item:
            index += 1
            continue
        value = item[2].strip()
        if value in (">", "|", ">-", "|-"):
            block = []
            while index + 1 < len(lines) and re.match(r"^\s+", lines[index + 1]):
                index += 1
                block.append(lines[index].strip())
            value = (" " if value.startswith(">") else "\n").join(block)
        else:
            value = re.sub(r"^(['\"])(.*)\1$", r"\2", value)
        result[item[1]] = value
        index += 1
    return result


def _basename(path: str | os.PathLike[str]) -> str:
    return os.path.basename(os.path.normpath(os.fspath(path)))


def _is_path_segment(name: Any) -> bool:
    return isinstance(name, str) and name not in ("", ".", "..") and re.search(r"[\\/\0]", name) is None


def discover_skills(root: str | os.PathLike[str], *, max_depth: int = 6) -> list[dict[str, str]]:
    """Find skills recursively; a skill's own subdirectories are resources."""
    found: list[dict[str, str]] = []

    def walk(directory: str, depth: int) -> None:
        try:
            with os.scandir(directory) as iterator:
                entries = list(iterator)
        except OSError:
            return
        skill_file = next(
            (entry for entry in entries if entry.name == "SKILL.md" and entry.is_file(follow_symlinks=False)),
            None,
        )
        if skill_file is not None:
            with open(skill_file.path, encoding="utf-8") as file:
                metadata = parse_frontmatter(file.read())
            name = metadata.get("name")
            found.append({
                "name": name if _is_path_segment(name) else _basename(directory),
                "description": metadata.get("description") or "",
                "dir": directory,
            })
            return
        if depth >= max_depth:
            return
        for entry in entries:
            if entry.is_dir(follow_symlinks=False) and entry.name not in _SKIP_DIRS:
                walk(entry.path, depth + 1)

    walk(os.fspath(root), 0)
    return found


def _plain_dir(root: str | os.PathLike[str], relative: str) -> str | None:
    """``root/relative`` when every component below ``root`` is a directory, not a symbolic
    link; else None."""
    current = os.fspath(root)
    for part in relative.split("/"):
        if part in ("", "."):
            continue
        current = os.path.join(current, part)
        try:
            if not stat.S_ISDIR(os.lstat(current).st_mode):
                return None
        except OSError:
            return None
    return current


def _repository_skill_dirs(work_dir: str | os.PathLike[str]) -> list[tuple[str, str]]:
    """The repository's skill directories that exist, reached without following a link."""
    found = []
    for relative in REPO_SKILL_DIRS:
        directory = _plain_dir(work_dir, relative)
        if directory is not None:
            found.append((relative, directory))
    return found


def repository_skill_names(work_dir: str | os.PathLike[str]) -> list[str]:
    """Return names of skills committed in supported repository directories."""
    names = []
    for _, directory in _repository_skill_dirs(work_dir):
        names.extend(skill["name"] for skill in discover_skills(directory, max_depth=2))
    return names


def auth_env(src: Mapping[str, Any], token: str | None) -> dict[str, str]:
    """Pass a GitHub token to git as an in-memory HTTP extra header."""
    if not token or not re.match(r"^https://github\.com/", str(src.get("url", ""))):
        return {}
    credentials = base64.b64encode(f"x-access-token:{token}".encode()).decode("ascii")
    return {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
        "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {credentials}",
    }


class _GitError(Exception):
    def __init__(self, code: int | None, stderr: str = "") -> None:
        super().__init__(stderr)
        self.code = code
        self.stderr = stderr


def _git_environment(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    env = {name: value for name, value in os.environ.items() if name in _GIT_ENV_ALLOWLIST}
    if "PATH" in env:
        env["PATH"] = safe_path(env["PATH"])
    env["GIT_TERMINAL_PROMPT"] = "0"
    if extra:
        env.update(extra)
    return env


def _git(args: Sequence[str], *, env: Mapping[str, str] | None = None) -> str:
    try:
        result = subprocess.run(  # noqa: S603 - fixed executable and explicit argument list.
            [git_executable(), *_NO_HOOKS, *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=_git_environment(env),
            check=False,
        )
    except (OSError, GitError) as error:
        raise _GitError(None) from error
    if result.returncode:
        code = result.returncode if result.returncode >= 0 else None
        raise _GitError(code, result.stderr)
    return result.stdout


def _secret_values(token: str | None) -> list[str]:
    if not token:
        return []
    encoded = base64.b64encode(f"x-access-token:{token}".encode()).decode("ascii")
    encoded_token = base64.b64encode(token.encode()).decode("ascii")
    return sorted({token, encoded, encoded_token}, key=len, reverse=True)


def _redact(text: str, token: str | None) -> str:
    for secret in _secret_values(token):
        text = text.replace(secret, "[redacted]")
    if token:
        text = re.sub(r"(?i)AUTHORIZATION:\s*(?:basic|bearer)\s+\S+", "[redacted]", text)
    return text


def clone_source(src: Mapping[str, Any], dest: str | os.PathLike[str], token: str | None = None) -> None:
    """Clone a source at a branch, tag, full commit, or abbreviated commit."""
    url = str(src.get("url", ""))
    ref_value = src.get("ref")
    ref = "" if ref_value is None else str(ref_value)
    destination = os.fspath(dest)
    display_url = _redact(url, token)
    display_ref = _redact(ref, token)
    authenticated = auth_env(src, token)

    try:
        if token and any(token in argument for argument in (url, ref, destination)):
            raise ValueError("a credential cannot be passed in a git argument")

        def shallow() -> None:
            branch = ["--branch", ref] if ref else []
            _git(
                ["clone", "-q", "--depth", "1", "--single-branch", "--no-recurse-submodules", *branch, url, destination],
                env=authenticated,
            )

        if re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", ref, re.IGNORECASE):
            _git(["init", "-q", destination])
            _git(
                ["-C", destination, "fetch", "-q", "--depth", "1", "--no-recurse-submodules", url, ref],
                env=authenticated,
            )
            _git(["-C", destination, "checkout", "-q", "FETCH_HEAD"])
        elif re.fullmatch(r"[0-9a-f]{7,39}", ref, re.IGNORECASE):
            try:
                shallow()
            except (_GitError, OSError):
                shutil.rmtree(destination, ignore_errors=True)
                _git(
                    ["clone", "-q", "--filter=blob:none", "--no-checkout", "--no-recurse-submodules", url, destination],
                    env=authenticated,
                )
                _git(["-C", destination, "checkout", "-q", ref], env=authenticated)
        else:
            shallow()
    except (_GitError, OSError, ValueError) as error:
        if isinstance(error, _GitError):
            output = error.stderr.strip()
            why = " ".join(output.split("\n")[-3:]) if output else f"git exited with code {error.code if error.code is not None else '?'}"
        elif isinstance(error, ValueError):
            why = str(error)
        else:
            why = "git exited with code ?"
        suffix = f"@{display_ref}" if ref else ""
        raise RuntimeError(_redact(f"Cannot fetch skills from {display_url}{suffix}: {why}", token)) from None


def _remove_path(path: str) -> None:
    try:
        mode = os.lstat(path).st_mode
    except FileNotFoundError:
        return
    if stat.S_ISDIR(mode):
        shutil.rmtree(path)
    else:
        os.unlink(path)


def _copy_tree(source: str, destination: str) -> None:
    os.mkdir(destination)
    with os.scandir(source) as iterator:
        entries = list(iterator)
    for entry in entries:
        if entry.name == ".git" or entry.is_symlink():
            continue
        target = os.path.join(destination, entry.name)
        if entry.is_dir(follow_symlinks=False):
            _copy_tree(entry.path, target)
        elif entry.is_file(follow_symlinks=False):
            shutil.copy2(entry.path, target, follow_symlinks=False)


def _copy_skill(skill: Mapping[str, str], targets: Sequence[str]) -> str:
    for base in targets:
        destination = os.path.join(base, skill["name"])
        _remove_path(destination)
        os.makedirs(base, exist_ok=True)
        _copy_tree(skill["dir"], destination)
    return os.path.join(targets[0], skill["name"])


def install_skills(
    *,
    home: str | os.PathLike[str],
    work_dir: str | os.PathLike[str],
    workspace: str | os.PathLike[str],
    sources: Sequence[str] | None = None,
    token: str | None = None,
    tmp_dir: str | os.PathLike[str] | None = None,
    log: Callable[[str], None] | None = None,
) -> list[dict[str, str]]:
    """Install repository and explicit skills, returning prompt-ready entries.

    A local source must be a directory of the workspace (``workspace``, which holds ``work_dir``),
    reached without a symbolic link at any component below the workspace: a pull request can
    fill the workspace, and a source elsewhere on the runner is not this action's to hand over."""
    targets = [os.path.join(os.fspath(home), ".agents", "skills")]
    installed: dict[str, dict[str, str]] = {}
    emit = log or (lambda message: None)
    temporary = tempfile.gettempdir() if tmp_dir is None else os.fspath(tmp_dir)

    for relative, directory in _repository_skill_dirs(work_dir):
        for skill in discover_skills(directory, max_depth=2):
            if skill["name"] in installed:
                continue
            installed[skill["name"]] = {**skill, "dir": _copy_skill(skill, targets), "source": relative}

    for raw in sources or []:
        try:
            src = parse_source(raw, cwd=work_dir)
        except ValueError as error:
            raise ValueError(_redact(str(error), token)) from None
        if src["type"] == "local":
            root = src["path"]
            if not os.path.exists(root):
                raise ValueError(_redact(f"Skill source {raw}: {root} does not exist", token))
            # (a directory of the workspace: no link followed on the way, as for the repository's
            # own, whether the path is relative to work_dir, goes above it, or is absolute)
            rel = os.path.relpath(root, os.fspath(workspace))
            if rel == ".." or rel.startswith("../") or os.path.isabs(rel):
                raise ValueError(_redact(f"Skill source {raw}: {root} is outside the workspace ({os.fspath(workspace)})", token))
            if _plain_dir(workspace, rel) is None:
                raise ValueError(_redact(f"Skill source {raw}: {root} is reached through a symbolic link", token))
        else:
            root = tempfile.mkdtemp(prefix="skill-src-", dir=temporary)
            suffix = f"@{src['ref']}" if src["ref"] else ""
            emit(_redact(f"Fetching skills from {src['url']}{suffix}", token))
            clone_source(src, root, token)
        skills = discover_skills(root)
        if src.get("skill"):
            skills = [skill for skill in skills if skill["name"] == src["skill"] or _basename(skill["dir"]) == src["skill"]]
        if not skills:
            selected = f' for "{src.get("skill")}"' if src.get("skill") else ""
            raise ValueError(_redact(f"Skill source {raw}: no SKILL.md found{selected}", token))
        for skill in skills:
            if skill["name"] in installed:
                emit(_redact(f"Skill {skill['name']} from {raw} overrides {installed[skill['name']]['source']}", token))
            installed[skill["name"]] = {
                **skill,
                "dir": _copy_skill(skill, targets),
                "source": _redact(raw, token),
            }
    return list(installed.values())


def check_skill_available(*, inputs: Mapping[str, Any], work_dir: str | os.PathLike[str]) -> None:
    """Reject a selected skill that neither repository nor sources can provide."""
    skill = inputs.get("skill")
    if skill and not inputs.get("skills") and skill not in repository_skill_names(work_dir):
        directories = ", ".join(REPO_SKILL_DIRS)
        raise ValueError(
            f'Input skill "{skill}" is not installed: no `skills` source is given and '
            f"the repository has no skill of that name (in {directories})"
        )
