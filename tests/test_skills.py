"""Tests for skill source parsing, secure cloning and installation."""

from __future__ import annotations

import base64
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import traceback
import unittest
from unittest import mock

from gh_auto.skills import (
    REPO_SKILL_DIRS,
    auth_env,
    check_skill_available,
    clone_source,
    discover_skills,
    install_skills,
    parse_frontmatter,
    parse_source,
    repository_skill_names,
)

FIXTURES = Path(__file__).parent / "fixtures" / "skills"
TOKEN = "ghp_skillsTokenThatMustNotLeak"


def _identity(home: Path) -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": str(home),
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }


def _git(cwd: Path, *args: str, env: dict[str, str] | None = None) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def _commit_all(repo: Path, message: str, env: dict[str, str]) -> str:
    """Commit the index through plumbing, without hooks or signing."""
    _git(repo, "add", "-A", env=env)
    try:
        parent = _git(repo, "rev-parse", "--verify", "-q", "HEAD", env=env)
    except subprocess.CalledProcessError:
        parent = ""
    tree = _git(repo, "write-tree", env=env)
    parents = ["-p", parent] if parent else []
    commit = _git(repo, "commit-tree", tree, *parents, "-m", message, env=env)
    _git(repo, "update-ref", "HEAD", commit, env=env)
    return commit


def _make_repo(parent: Path) -> tuple[Path, dict[str, str]]:
    repo = parent / "repo"
    home = parent / "git-home"
    repo.mkdir()
    home.mkdir()
    env = _identity(home)
    _git(repo, "init", "-q", "-b", "main", env=env)
    (repo / "README.md").write_text("# demo\n", encoding="utf-8")
    return repo, env


class SkillSourcesTest(unittest.TestCase):
    def test_skill_sources_and_frontmatter(self) -> None:
        self.assertEqual(
            parse_source("acme/skills@v2#lint"),
            {
                "type": "git",
                "url": "https://github.com/acme/skills.git",
                "ref": "v2",
                "skill": "lint",
                "raw": "acme/skills@v2#lint",
            },
        )
        self.assertEqual(parse_source("https://github.com/a/b")["url"], "https://github.com/a/b.git")
        self.assertEqual(parse_source("./skills")["type"], "local")
        self.assertEqual(
            parse_frontmatter("---\nname: x\ndescription: >\n  long\n  text\n---\nbody"),
            {"name": "x", "description": "long text"},
        )
        self.assertEqual(discover_skills(FIXTURES)[0]["name"], "echo-check")

    def test_skills_are_installed_into_the_isolated_home_repository_skills_included(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ha-skills-") as directory:
            tmp = Path(directory)
            work = tmp / "work"
            local = work / ".claude" / "skills" / "local-one"
            local.mkdir(parents=True)
            (local / "SKILL.md").write_text("---\nname: local-one\ndescription: d\n---\n", encoding="utf-8")
            shutil.copytree(FIXTURES, tmp / "fixtures")
            installed = install_skills(sources=[str(tmp / "fixtures")], home=tmp / "home", work_dir=work, workspace=tmp)
            self.assertEqual(sorted(skill["name"] for skill in installed), ["echo-check", "local-one"])
            self.assertTrue((tmp / "home" / ".agents" / "skills" / "echo-check" / "SKILL.md").is_file())
            self.assertTrue((tmp / "home" / ".agents" / "skills" / "local-one" / "SKILL.md").is_file())
            for skill in installed:
                self.assertEqual(set(skill), {"name", "description", "dir", "source"})
                self.assertEqual(Path(skill["dir"]), tmp / "home" / ".agents" / "skills" / skill["name"])

    def test_repository_skills_are_never_found_or_copied_through_a_symbolic_link(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ha-skills-links-") as directory:
            tmp = Path(directory)
            outside = tmp / "outside"
            (outside / "skills" / "stolen").mkdir(parents=True)
            (outside / "skills" / "stolen" / "SKILL.md").write_text("---\nname: stolen\n---\nOUTSIDE_SECRET\n", encoding="utf-8")
            work = tmp / "work"
            (work / ".claude").mkdir(parents=True)
            (work / ".claude" / "skills").symlink_to(outside / "skills")  # the skill directory itself
            (work / ".agents").symlink_to(outside)                           # a component above it
            (work / ".pi" / "skills").mkdir(parents=True)
            (work / ".pi" / "skills" / "stolen").symlink_to(outside / "skills" / "stolen")  # a skill
            (work / ".opencode" / "skills" / "real").mkdir(parents=True)
            (work / ".opencode" / "skills" / "real" / "SKILL.md").write_text("---\nname: real\n---\n", encoding="utf-8")
            installed = install_skills(home=tmp / "home", work_dir=work, workspace=tmp)
            self.assertEqual([skill["name"] for skill in installed], ["real"])
            self.assertEqual(repository_skill_names(work), ["real"])
            self.assertFalse((tmp / "home" / ".agents" / "skills" / "stolen").exists())
            with self.assertRaisesRegex(ValueError, "not installed"):
                check_skill_available(inputs={"skill": "stolen", "skills": []}, work_dir=work)
            # a local source in the checkout, through a link
            (work / "linked").symlink_to(outside)
            with self.assertRaisesRegex(ValueError, "symbolic link"):
                install_skills(sources=["./linked/skills"], home=tmp / "home2", work_dir=work, workspace=tmp)

    def test_a_local_source_is_checked_for_links_from_the_workspace_and_must_be_inside_it(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ha-skills-ws-") as directory:
            tmp = Path(directory)
            outside = tmp / "outside"
            (outside / "stolen").mkdir(parents=True)
            (outside / "stolen" / "SKILL.md").write_text("---\nname: stolen\n---\nOUTSIDE_SECRET\n", encoding="utf-8")
            workspace = tmp / "ws"
            work = workspace / "repo"
            work.mkdir(parents=True)
            # beside work_dir in the workspace (a pull request can add it), a link to the outside
            (workspace / "shared").symlink_to(outside)
            for source in ("../shared", str(workspace / "shared"), str(workspace / "shared" / "stolen")):
                with self.subTest(source=source), self.assertRaisesRegex(ValueError, "symbolic link"):
                    install_skills(sources=[source], home=tmp / "home", work_dir=work, workspace=workspace)
            # outside the workspace: refused, link or not
            for source in (str(outside), "../../outside"):
                with self.subTest(source=source), self.assertRaisesRegex(ValueError, "outside the workspace"):
                    install_skills(sources=[source], home=tmp / "home", work_dir=work, workspace=workspace)
            self.assertFalse((tmp / "home" / ".agents" / "skills" / "stolen").exists())
            # a plain directory of the workspace beside work_dir is a source
            (workspace / "plain" / "ok").mkdir(parents=True)
            (workspace / "plain" / "ok" / "SKILL.md").write_text("---\nname: ok\n---\n", encoding="utf-8")
            installed = install_skills(sources=["../plain"], home=tmp / "home", work_dir=work, workspace=workspace)
            self.assertEqual([skill["name"] for skill in installed], ["ok"])

    def test_a_failed_skills_clone_does_not_put_the_token_in_its_error(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ha-skill-clone-") as directory:
            tmp = Path(directory)
            gitconfig = tmp / "gitconfig"
            gitconfig.write_text(
                f'[url "{tmp / "nowhere"}/"]\n\tinsteadOf = https://github.com/\n',
                encoding="utf-8",
            )
            encoded = base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode("ascii")
            authenticated = auth_env({"url": "https://github.com/acme/private-skills.git"}, TOKEN)
            self.assertEqual(
                _git(
                    tmp,
                    "config",
                    "--get",
                    "http.https://github.com/.extraheader",
                    env={**_identity(tmp), "GIT_CONFIG_GLOBAL": str(gitconfig), **authenticated},
                ),
                f"AUTHORIZATION: basic {encoded}",
            )
            self.assertEqual(auth_env({"url": "https://gitlab.com/acme/skills.git"}, TOKEN), {})
            with mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(gitconfig)}):
                for ref in (None, "v1", "abcdef1234"):
                    with self.subTest(ref=ref):
                        try:
                            clone_source(
                                {"url": "https://github.com/acme/private-skills.git", "ref": ref},
                                tmp / f"dest-{ref}",
                                TOKEN,
                            )
                        except RuntimeError as error:
                            message = "".join(traceback.format_exception(error))
                        else:
                            self.fail("the clone should fail")
                        self.assertRegex(message, r"Cannot fetch skills from https://github\.com/acme/private-skills\.git")
                        self.assertNotIn(TOKEN, message)
                        self.assertNotIn(encoded, message)
                        self.assertNotRegex(message, r"(?i)AUTHORIZATION")

    def test_an_abbreviated_commit_id_and_a_local_directory_that_reads_like_owner_repo(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ha-skill-git-") as directory:
            tmp = Path(directory)
            repo, env = _make_repo(tmp)
            review = repo / "review"
            review.mkdir()
            (review / "SKILL.md").write_text("---\nname: review\ndescription: first version\n---\n", encoding="utf-8")
            first = _commit_all(repo, "add the skill", env)
            (review / "SKILL.md").write_text("---\nname: review\ndescription: second version\n---\n", encoding="utf-8")
            second = _commit_all(repo, "change it", env)

            clone_source({"url": str(repo), "ref": first[:9]}, tmp / "short")
            self.assertEqual(discover_skills(tmp / "short")[0]["description"], "first version")
            clone_source({"url": str(repo), "ref": second}, tmp / "full")
            self.assertEqual(discover_skills(tmp / "full")[0]["description"], "second version")
            clone_source({"url": str(repo), "ref": "main"}, tmp / "branch")
            self.assertEqual(discover_skills(tmp / "branch")[0]["description"], "second version")
            with self.assertRaisesRegex(RuntimeError, "Cannot fetch skills from"):
                clone_source({"url": str(repo), "ref": "abcdef123"}, tmp / "missing")

            # A directory of the checkout named like a repository is a source only as a path: the
            # remote `skills/review` is never shadowed by a directory a pull request can add.
            (repo / "skills" / "review").mkdir(parents=True)
            self.assertEqual(
                parse_source("./skills/review", cwd=repo),
                {"type": "local", "path": str(repo / "skills" / "review"), "raw": "./skills/review"},
            )
            for shaped in ("skills/review", "skills/review@v1", "skills/review#lint"):
                self.assertEqual(parse_source(shaped, cwd=repo)["url"], "https://github.com/skills/review.git", shaped)
            self.assertEqual(parse_source("acme/review", cwd=repo)["url"], "https://github.com/acme/review.git")

    def test_a_successful_authenticated_clone_does_not_persist_the_token(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ha-skill-auth-") as directory:
            tmp = Path(directory)
            repo, env = _make_repo(tmp)
            skill = repo / "skill"
            skill.mkdir()
            (skill / "SKILL.md").write_text("---\nname: skill\n---\n", encoding="utf-8")
            _commit_all(repo, "add skill", env)
            gitconfig = tmp / "gitconfig"
            gitconfig.write_text(
                f'[url "{repo}"]\n\tinsteadOf = https://github.com/acme/private-skills.git\n',
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(gitconfig)}):
                clone_source(
                    {"url": "https://github.com/acme/private-skills.git", "ref": "main"},
                    tmp / "dest",
                    TOKEN,
                )
            config = (tmp / "dest" / ".git" / "config").read_text(encoding="utf-8")
            self.assertNotIn(TOKEN, config)
            self.assertNotIn(base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode("ascii"), config)
            self.assertNotIn("extraheader", config.lower())

    def test_a_skill_name_cannot_escape_the_skills_directory(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ha-skill-name-") as directory:
            tmp = Path(directory)
            victim = tmp / "victim"
            victim.mkdir()
            (victim / "keep.txt").write_text("keep", encoding="utf-8")
            source = tmp / "src" / "evil-skill"
            source.mkdir(parents=True)
            (source / "SKILL.md").write_text("---\nname: ../../../victim\ndescription: d\n---\n", encoding="utf-8")
            (source / "payload.txt").write_text("payload\n", encoding="utf-8")
            work = tmp / "work"
            work.mkdir()
            installed = install_skills(sources=[str(tmp / "src")], home=tmp / "home", work_dir=work, workspace=tmp)
            self.assertEqual([skill["name"] for skill in installed], ["evil-skill"])
            self.assertEqual(list(victim.iterdir()), [victim / "keep.txt"])
            self.assertTrue((tmp / "home" / ".agents" / "skills" / "evil-skill" / "payload.txt").is_file())
            for name in ("..", ".", "a/b", "a\\b", "/abs"):
                with self.subTest(name=name):
                    (source / "SKILL.md").write_text(f"---\nname: {name}\n---\n", encoding="utf-8")
                    self.assertEqual(discover_skills(tmp / "src")[0]["name"], "evil-skill")

    def test_a_symbolic_link_pointing_outside_a_skill_is_not_installed(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ha-skill-link-") as directory:
            tmp = Path(directory)
            source = tmp / "source" / "safe"
            source.mkdir(parents=True)
            (source / "SKILL.md").write_text("---\nname: safe\n---\n", encoding="utf-8")
            secret = tmp / "outside-secret.txt"
            secret.write_text("do not copy", encoding="utf-8")
            (source / "leak.txt").symlink_to(secret)
            work = tmp / "work"
            work.mkdir()
            installed = install_skills(sources=[str(tmp / "source")], home=tmp / "home", work_dir=work, workspace=tmp)
            destination = Path(installed[0]["dir"])
            self.assertTrue((destination / "SKILL.md").is_file())
            self.assertFalse((destination / "leak.txt").exists())
            self.assertFalse((destination / "leak.txt").is_symlink())
            self.assertEqual(secret.read_text(encoding="utf-8"), "do not copy")


class CheckSkillAvailableTest(unittest.TestCase):
    def test_check_skill_available_cases(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ha-skill-check-") as directory:
            work = Path(directory)
            check_skill_available(inputs={"skill": "", "skills": []}, work_dir=work)
            with self.assertRaisesRegex(ValueError, r'skill "lint" is not installed'):
                check_skill_available(inputs={"skill": "lint", "skills": []}, work_dir=work)

            lint = work / ".claude" / "skills" / "lint"
            lint.mkdir(parents=True)
            (lint / "SKILL.md").write_text("---\nname: lint\n---\n", encoding="utf-8")
            check_skill_available(inputs={"skill": "lint", "skills": []}, work_dir=work)
            check_skill_available(inputs={"skill": "remote-one", "skills": ["acme/skills"]}, work_dir=work)
            self.assertIn("lint", repository_skill_names(work))

    def test_only_supported_repository_skill_directories_are_consulted(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ha-skill-dirs-") as directory:
            work = Path(directory)
            for index, relative in enumerate(REPO_SKILL_DIRS):
                skill = work / relative / f"skill-{index}"
                skill.mkdir(parents=True)
                (skill / "SKILL.md").write_text(f"---\nname: skill-{index}\n---\n", encoding="utf-8")
            for harness in ("codex", "openclaw"):
                skill = work / f".{harness}" / "skills" / harness
                skill.mkdir(parents=True)
                (skill / "SKILL.md").write_text(f"---\nname: {harness}\n---\n", encoding="utf-8")
            self.assertEqual(repository_skill_names(work), [f"skill-{index}" for index in range(len(REPO_SKILL_DIRS))])
            for harness in ("codex", "openclaw"):
                with self.subTest(harness=harness), self.assertRaisesRegex(ValueError, "not installed"):
                    check_skill_available(inputs={"skill": harness, "skills": []}, work_dir=work)
            expected = (
                'Input skill "codex" is not installed: no `skills` source is given and '
                "the repository has no skill of that name "
                "(in .agents/skills, .claude/skills, .opencode/skills, .pi/skills)"
            )
            with self.assertRaises(ValueError) as caught:
                check_skill_available(inputs={"skill": "codex", "skills": []}, work_dir=work)
            self.assertEqual(str(caught.exception), expected)


if __name__ == "__main__":
    unittest.main()
