import contextlib
import errno
import fcntl
import io
import json
import os
import re
import select
import signal
import shutil
import stat
import struct
import subprocess
import tempfile
import sys
import termios
import textwrap
import time
import unittest
from pathlib import Path
from unittest import mock


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
LIBRARY_ROOT = REPOSITORY_ROOT / "lib"
sys.path.insert(0, str(LIBRARY_ROOT))

from skillset import cli
from skillset.cli import parser
from skillset.errors import OperationalError
from skillset.layout import validate_layout, validate_name

SKILLSET = REPOSITORY_ROOT / "bin" / "skillset"
EMPTY_LOCK = {"version": 3, "skills": {}, "dismissed": {}}


class SkillsetTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary_directory.cleanup)
        self.sandbox = Path(self.temporary_directory.name)
        self.home = self.new_home("home")
        self.root = self.home / ".agents"

    def new_home(self, name):
        home = self.sandbox / name
        home.mkdir()
        return home

    def environment(self, home=None, extra=None):
        environment = os.environ.copy()
        environment["HOME"] = str(home or self.home)
        environment["USERPROFILE"] = str(home or self.home)
        environment["PYTHONDONTWRITEBYTECODE"] = "1"
        environment.pop("XDG_STATE_HOME", None)
        environment.pop("PYTHONHOME", None)
        environment.pop("PYTHONPATH", None)
        if extra:
            environment.update(extra)
        return environment

    def git_environment(self, extra=None):
        env = self.environment(extra={
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "Skillset Test",
            "GIT_AUTHOR_EMAIL": "test@example.invalid",
            "GIT_COMMITTER_NAME": "Skillset Test",
            "GIT_COMMITTER_EMAIL": "test@example.invalid",
            "PATH": str(SKILLSET.parent) + os.pathsep + os.environ.get("PATH", ""),
        })
        if extra:
            env.update(extra)
        return env

    def git(self, cwd, *args, check=True, extra=None):
        if shutil.which("git") is None:
            self.skipTest("Git is unavailable")
        result = subprocess.run(
            ["git", "-C", str(cwd), *args], env=self.git_environment(extra),
            text=True, capture_output=True, check=False, timeout=10,
        )
        if check:
            self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def new_repository(self, name="repo"):
        path = self.sandbox / name
        path.mkdir()
        self.git(path, "init", "-q")
        (path / "seed").write_text("seed\n")
        self.git(path, "add", "seed")
        self.git(path, "commit", "-qm", "seed")
        return path

    def project_operation(self, operation, name, cwd, *options):
        return self.run_cli_in_process(
            "codex", operation, name, "--project", *options, cwd=cwd,
            extra_environment=self.git_environment(),
        )

    def claude_project(self, cwd, *arguments):
        return self.run_cli_in_process(
            "claude", *arguments, "--project", cwd=cwd,
            extra_environment=self.git_environment(),
        )

    def new_claude_project_repo(self):
        self.require_native_hooks()
        self.initialize()
        return self.new_repository()

    def add_detached_worktree(self, repo, name, *, checkout=True):
        worktree = self.sandbox / name
        options = () if checkout else ("--no-checkout",)
        result = self.git(repo, "worktree", "add", "--detach", *options, str(worktree))
        return worktree, result

    def move_skillsets_to(self, destination):
        managed = self.root / "skillsets"
        managed.rename(destination)
        self.write_config(self.home, destination)
        managed.symlink_to(destination, target_is_directory=True)
        return destination

    def assert_cli_ok(self, result):
        self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def assert_claude_project_refused_without_changes(
        self, cwd, *arguments, diagnostic, snapshot_root=None,
    ):
        root = self.sandbox if snapshot_root is None else snapshot_root
        before = self.filesystem_snapshot(root)
        result = self.claude_project(cwd, *arguments)
        self.assert_refused(result)
        self.assertIn(str(diagnostic), result.stderr)
        self.assertEqual(self.filesystem_snapshot(root), before)

    def test_claude_project_projects_existing_and_future_worktrees_from_subdirectory(self):
        repo = self.new_claude_project_repo()
        source = self.make_manual_set(self.root, "personal") / "skills"
        alpha = self.write_skill(source, "alpha-directory", "name: alpha\ndescription: Alpha")
        sibling, _ = self.add_detached_worktree(repo, "sibling worktree")
        subdirectory = sibling / "subdirectory"
        subdirectory.mkdir()
        before_runtime = self.filesystem_snapshot(self.home)

        self.assert_cli_ok(self.claude_project(subdirectory, "enable", "personal"))
        future, checkout = self.add_detached_worktree(repo, "future worktree")
        self.assertNotIn("skillset:", checkout.stderr)
        for worktree in (repo, sibling, future):
            scope = worktree / ".claude"
            self.assertEqual(os.readlink(scope / "skills" / "alpha-directory"), str(alpha))
            self.assertEqual(os.readlink(scope / ".skillsets" / "personal"), str(source))
        self.assertFalse((subdirectory / ".claude").exists())
        self.assertEqual(self.filesystem_snapshot(self.home), before_runtime)

        registration = repo / ".git" / "claude-project-skillsets.json"
        self.assertEqual(json.loads(registration.read_text()), {"version": 1, "names": ["personal"]})
        before = self.filesystem_snapshot(self.sandbox)
        listed = self.assert_cli_ok(self.claude_project(subdirectory, "list", "--verbose"))
        self.assertIn("personal [m]", listed.stdout)
        self.assertIn("alpha", listed.stdout)
        self.assertEqual(self.filesystem_snapshot(self.sandbox), before)
        for cwd in (subdirectory, sibling):
            overview = self.run_cli_in_process("claude", "list", cwd=cwd,
                                               extra_environment=self.git_environment())
            self.assert_cli_ok(overview)
            self.assertEqual(overview.stdout, "[p] personal [m]\n")

    def test_claude_combined_list_checks_project_collisions_from_subdirectories(self):
        repo = self.new_claude_project_repo()
        source = self.root / "skillsets" / "default" / "skills"
        other = self.make_set(self.root, "other") / "skills"
        self.write_skill(source, "alpha", "name: alpha\ndescription: Project")
        self.write_skill(other, "alpha", "name: alpha\ndescription: Global")
        subdirectory = repo / "subdirectory"
        subdirectory.mkdir()
        self.assert_cli_ok(self.claude_project(repo, "enable", "default"))
        self.assert_cli_ok(self.run_cli_in_process("claude", "enable", "other", cwd=self.home))

        before = self.filesystem_snapshot(self.sandbox)
        for cwd in (subdirectory, repo):
            with self.subTest(cwd=cwd):
                listed = self.run_cli_in_process(
                    "claude", "list", cwd=cwd, extra_environment=self.git_environment()
                )
                self.assert_refused(listed)
                self.assertIn("conflicts across global and project scopes", listed.stderr)
                self.assertEqual(listed.stdout, "")
        self.assertEqual(self.filesystem_snapshot(self.sandbox), before)

        self.assert_cli_ok(self.run_cli_in_process("claude", "disable", "other", cwd=self.home))
        self.assert_cli_ok(self.run_cli_in_process("claude", "enable", "default", cwd=self.home))
        for cwd in (repo, subdirectory):
            with self.subTest(cwd=cwd):
                listed = self.run_cli_in_process(
                    "claude", "list", cwd=cwd, extra_environment=self.git_environment()
                )
                self.assert_cli_ok(listed)
                self.assertEqual(listed.stdout, "[g] default\n[p] default\n")

        owner = repo / ".claude" / ".skillsets" / ".project" / "default"
        owner.unlink()
        listed = self.run_cli_in_process(
            "claude", "list", cwd=subdirectory, extra_environment=self.git_environment()
        )
        self.assert_cli_ok(listed)
        self.assertEqual(listed.stdout, "[g] default\n[p-] default\n")
        self.assert_cli_ok(self.run_cli_in_process("claude", "disable", "default", cwd=self.home))
        self.assert_cli_ok(self.run_cli_in_process("claude", "enable", "other", cwd=self.home))
        registration = owner.parent.parent / owner.name
        for missing in (owner, registration):
            with self.subTest(missing=missing):
                for result in (
                    self.run_cli_in_process(
                        "claude", "list", cwd=subdirectory, extra_environment=self.git_environment()
                    ),
                    self.claude_project(subdirectory, "list"),
                ):
                    self.assert_refused(result)
                    self.assertIn("conflicts across global and project scopes", result.stderr)
                if missing == owner:
                    owner.symlink_to(source)
                    registration.unlink()

    def test_claude_project_preflights_worktree_global_and_desired_basename_collisions(self):
        repo = self.new_claude_project_repo()
        default = self.root / "skillsets" / "default" / "skills"
        other = self.make_set(self.root, "other") / "skills"
        self.write_skill(default, "alpha", "name: alpha\ndescription: Alpha")
        self.write_skill(other, "beta", "name: beta\ndescription: Beta")
        sibling, _ = self.add_detached_worktree(repo, "z-sibling")
        collision = sibling / ".claude" / "skills" / "alpha"
        collision.mkdir(parents=True)

        self.assert_claude_project_refused_without_changes(repo, "enable", "default", diagnostic=collision)
        collision.rmdir()

        global_skill = self.home / ".claude" / "skills" / "alpha"
        global_skill.mkdir(parents=True)
        self.assert_claude_project_refused_without_changes(repo, "enable", "default", diagnostic=global_skill)
        global_skill.rmdir()

        self.assert_cli_ok(self.claude_project(repo, "enable", "default"))
        shutil.rmtree(default / "alpha")
        self.write_skill(default, "shared", "name: first\ndescription: First")
        self.write_skill(other, "shared", "name: second\ndescription: Second")
        self.assert_claude_project_refused_without_changes(
            repo, "enable", "other", diagnostic="'shared' conflicts between project skillsets",
        )

    def test_claude_project_enable_keeps_selection_projectable_in_future_worktrees(self):
        repo = self.new_claude_project_repo()
        default = self.root / "skillsets" / "default" / "skills"
        other = self.make_set(self.root, "other") / "skills"
        self.assert_cli_ok(self.claude_project(repo, "enable", "default"))
        for action in ("disable", "enable"):
            result = self.run_cli_in_process("claude", action, "default", "--local", cwd=repo)
            self.assert_cli_ok(result)

        self.write_skill(default, "shared", "name: first\ndescription: First")
        self.write_skill(other, "shared", "name: second\ndescription: Second")
        self.assert_claude_project_refused_without_changes(
            repo, "enable", "other", diagnostic="'shared' conflicts between project skillsets",
        )

    def test_claude_projection_refuses_to_write_inside_skillset_storage(self):
        repo = self.new_claude_project_repo()
        managed = self.root / "skillsets"
        self.write_skill(managed / "default" / "skills", "alpha", "name: alpha\ndescription: Alpha")
        self.assert_cli_ok(self.claude_project(repo, "enable", "default"))
        sibling, _ = self.add_detached_worktree(repo, "sibling", checkout=False)
        external = sibling / ".claude" / "skills"
        external.parent.mkdir()
        self.move_skillsets_to(external)

        before = self.filesystem_snapshot(self.sandbox)
        for result in (
            self.claude_project(repo, "enable", "default"),
            self.run_cli_in_process("claude", "enable", "default", "--local", cwd=sibling),
        ):
            self.assert_refused(result)
            self.assertIn("must not write inside skillset storage", result.stderr)
            self.assertIn(str(external), result.stderr)
        self.assertEqual(self.filesystem_snapshot(self.sandbox), before)

        stored = self.filesystem_snapshot(external)
        checkout = self.git(sibling, "checkout", "--detach", "HEAD")
        self.assertIn("must not write inside skillset storage", checkout.stderr)
        self.assertEqual(self.filesystem_snapshot(external), stored)
        self.assertFalse((sibling / ".claude" / ".skillsets").exists())
        self.assert_cli_ok(self.run_cli_in_process("list", cwd=sibling))

        global_storage = self.home / ".claude" / "skills"
        global_storage.parent.mkdir()
        external.rename(global_storage)
        self.write_config(self.home, global_storage)
        managed.unlink()
        managed.symlink_to(global_storage, target_is_directory=True)
        before = self.filesystem_snapshot(self.sandbox)
        refused = self.run_cli_in_process("claude", "enable", "default", "--global", cwd=repo)
        self.assert_refused(refused)
        self.assertIn("must not write inside skillset storage", refused.stderr)
        self.assertEqual(self.filesystem_snapshot(self.sandbox), before)

    def test_claude_project_preserves_global_scope_in_a_home_worktree(self):
        from skillset import project

        self.require_native_hooks()
        self.initialize()
        source = self.root / "skillsets" / "default" / "skills"
        self.write_skill(source, "alpha", "name: alpha\ndescription: Alpha")
        self.git(self.home, "init", "-q")
        self.git(self.home, "commit", "--allow-empty", "-qm", "seed")
        sibling, _ = self.add_detached_worktree(self.home, "sibling")
        self.assert_cli_ok(self.run_cli_in_process("claude", "enable", "default", cwd=self.home))

        self.assert_claude_project_refused_without_changes(
            sibling, "enable", "default", diagnostic="project scope overlaps global scope",
        )

        # Seed the clone registration and hook that earlier versions allowed.
        common_dir = self.home / ".git"
        project.write_names(common_dir, ("default",), harness=project.CLAUDE)
        for key, value in project.CLAUDE.owned_config.items():
            self.git(self.home, "config", "--local", key, value)
        listed = self.claude_project(self.home, "list")
        self.assert_refused(listed)
        self.assertIn("project scope overlaps global scope", listed.stderr)
        overview = self.run_cli_in_process(
            "claude", "list", cwd=self.home, extra_environment=self.git_environment()
        )
        self.assert_cli_ok(overview)
        self.assertEqual(overview.stdout, "[g] default\n[p-] default\n")

        checkout = self.git(self.home, "checkout", "--detach", "HEAD")
        self.assertIn("project scope overlaps global scope", checkout.stderr)
        checkout = self.git(sibling, "checkout", "--detach", "HEAD")
        self.assertNotIn("skillset:", checkout.stderr)
        sibling_link = sibling / ".claude" / "skills" / "alpha"
        self.assertTrue(sibling_link.is_symlink())

        global_scope = self.home / ".claude"
        before = self.filesystem_snapshot(global_scope)
        self.assert_cli_ok(self.claude_project(sibling, "disable", "default"))
        self.assertEqual(self.filesystem_snapshot(global_scope), before)
        self.assertFalse(sibling_link.is_symlink())
        self.assertIsNone(project.read_names(common_dir, harness=project.CLAUDE))
        hooks = self.git(self.home, "hook", "list", "post-checkout", check=False)
        self.assertNotIn(project.CLAUDE.hook_name, hooks.stdout)

    def test_claude_project_repairs_and_disables_owned_links_after_source_removal(self):
        repo = self.new_claude_project_repo()
        source = self.make_set(self.root, "personal") / "skills"
        alpha = self.write_skill(source, "alpha", "name: alpha\ndescription: Alpha")
        sibling, _ = self.add_detached_worktree(repo, "sibling")
        self.assert_cli_ok(self.claude_project(repo, "enable", "personal"))
        handmade = sibling / ".claude" / "skills" / "handmade"
        handmade.mkdir()
        alias = sibling / ".claude" / "skills" / "alias"
        alias.symlink_to(alpha)
        shutil.rmtree(alpha)
        beta = self.write_skill(source, "beta", "name: beta\ndescription: Beta")

        before = self.filesystem_snapshot(self.sandbox)
        listed = self.claude_project(repo, "list")
        self.assertEqual(listed.returncode, 1)
        self.assertEqual(listed.stdout, "personal\n")
        self.assertIn(str(sibling / ".claude" / "skills" / "beta"), listed.stderr)
        self.assertEqual(self.filesystem_snapshot(self.sandbox), before)
        self.assert_cli_ok(self.claude_project(sibling, "enable", "personal"))
        for worktree in (repo, sibling):
            skills = worktree / ".claude" / "skills"
            self.assertFalse(os.path.lexists(skills / "alpha"))
            self.assertEqual(os.readlink(skills / "beta"), str(beta))

        shutil.rmtree(source.parent)
        self.assert_cli_ok(self.claude_project(sibling, "disable", "personal"))
        for worktree in (repo, sibling):
            self.assertFalse(os.path.lexists(worktree / ".claude" / "skills" / "beta"))
            self.assertFalse(os.path.lexists(worktree / ".claude" / ".skillsets" / "personal"))
        self.assertTrue(handmade.is_dir())
        self.assertEqual(os.readlink(alias), str(alpha))
        self.assertFalse((repo / ".git" / "claude-project-skillsets.json").exists())

    def test_claude_project_disable_preserves_links_without_a_worktree_registration(self):
        repo = self.new_claude_project_repo()
        source = self.root / "skillsets" / "default" / "skills"
        alpha = self.write_skill(source, "alpha", "name: alpha\ndescription: Alpha")
        adopted = repo / ".claude" / "skills" / "alpha"
        adopted.parent.mkdir(parents=True)
        adopted.symlink_to(alpha)
        self.assert_cli_ok(self.run_cli_in_process("claude", "enable", "default", "--local", cwd=repo))
        self.assert_cli_ok(self.claude_project(repo, "enable", "default"))
        registration = repo / ".claude" / ".skillsets" / "default"
        self.assertEqual(os.readlink(registration), str(source))

        unprojected, _ = self.add_detached_worktree(repo, "unprojected", checkout=False)
        handmade = unprojected / ".claude" / "skills" / "alpha"
        handmade.parent.mkdir(parents=True)
        handmade.symlink_to(alpha)

        self.assert_cli_ok(self.claude_project(repo, "disable", "default"))
        self.assertFalse(os.path.lexists(adopted))
        self.assertFalse(os.path.lexists(registration))
        self.assertEqual(os.readlink(handmade), str(alpha))
        self.assertFalse((repo / ".git" / "claude-project-skillsets.json").exists())

    def test_claude_project_disable_preserves_independent_local_registrations(self):
        repo = self.new_claude_project_repo()
        source = self.root / "skillsets" / "default" / "skills"
        self.write_skill(source, "alpha", "name: alpha\ndescription: Alpha")
        projected, _ = self.add_detached_worktree(repo, "projected")
        enabled = self.assert_cli_ok(self.claude_project(repo, "enable", "default"))
        self.assert_cli_ok(self.run_cli_in_process("claude", "disable", "default", "--local", cwd=projected))

        unprojected, _ = self.add_detached_worktree(repo, "unprojected", checkout=False)
        local_states = {}
        for worktree in (projected, unprojected):
            enabled = self.run_cli_in_process("claude", "enable", "default", "--local", cwd=worktree)
            self.assert_cli_ok(enabled)
            local_states[worktree] = self.filesystem_snapshot(worktree / ".claude")
            checkout = self.git(worktree, "checkout", "--detach", "HEAD")
            self.assertNotIn("skillset:", checkout.stderr)
            listed = self.run_cli_in_process(
                "claude", "list", cwd=worktree, extra_environment=self.git_environment()
            )
            self.assert_cli_ok(listed)
            self.assertEqual(listed.stdout, "[p-] default\n[l] default\n")

        other = self.make_set(self.root, "other") / "skills"
        self.write_skill(other, "beta", "name: beta\ndescription: Beta")
        enabled = self.assert_cli_ok(self.claude_project(repo, "enable", "other"))
        for worktree in (repo, projected, unprojected):
            beta = worktree / ".claude" / "skills" / "beta"
            self.assertEqual(os.readlink(beta), str(other / "beta"))
        self.assert_cli_ok(self.claude_project(repo, "disable", "other"))
        after_other = {}
        for worktree, before in local_states.items():
            after = self.filesystem_snapshot(worktree / ".claude")
            for entry in ("skills/alpha", ".skillsets/default"):
                self.assertEqual(after[entry], before[entry])
            self.assertNotIn(".skillsets/.project/default", after)
            after_other[worktree] = after

        self.assert_cli_ok(self.claude_project(repo, "disable", "default"))
        self.assertFalse((repo / ".claude" / "skills" / "alpha").is_symlink())
        for worktree, before in after_other.items():
            self.assertEqual(self.filesystem_snapshot(worktree / ".claude"), before)

        enabled = self.assert_cli_ok(self.claude_project(repo, "enable", "default"))
        self.assert_cli_ok(self.claude_project(repo, "disable", "default"))
        for worktree in (repo, projected, unprojected):
            self.assertFalse(os.path.lexists(worktree / ".claude" / "skills" / "alpha"))

    def test_local_enable_does_not_inherit_orphaned_claude_project_ownership(self):
        from skillset import claude

        repo = self.new_claude_project_repo()
        source = self.root / "skillsets" / "default" / "skills"
        alpha = self.write_skill(source, "alpha", "name: alpha\ndescription: Alpha")
        sibling, _ = self.add_detached_worktree(repo, "sibling")
        registration = repo / ".claude" / ".skillsets" / "default"
        owner = registration.parent / ".project" / registration.name
        original_create_link = claude.create_link

        def fail_worktree_registration(descriptor, name, targets, path, *args, **kwargs):
            if path == registration:
                raise OperationalError(f"could not write registration: {path}")
            return original_create_link(descriptor, name, targets, path, *args, **kwargs)

        with mock.patch.object(claude, "create_link", side_effect=fail_worktree_registration):
            refused = self.claude_project(repo, "enable", "default")
        self.assert_refused(refused)
        self.assertIn("could not write registration", refused.stderr)
        self.assertEqual(os.readlink(owner), str(source))
        self.assertFalse(os.path.lexists(registration))

        for worktree in (repo, sibling):
            enabled = self.run_cli_in_process("claude", "enable", "default", "--local", cwd=worktree)
            self.assert_cli_ok(enabled)

        self.assert_cli_ok(self.claude_project(repo, "disable", "default"))
        self.assertEqual(os.readlink(registration), str(source))
        self.assertEqual(os.readlink(repo / ".claude" / "skills" / "alpha"), str(alpha))
        self.assertFalse(os.path.lexists(owner))
        self.assertFalse(os.path.lexists(sibling / ".claude" / ".skillsets" / "default"))
        self.assertFalse(os.path.lexists(sibling / ".claude" / "skills" / "alpha"))

    def test_claude_project_disable_recovers_after_local_registration_removal_fails(self):
        from skillset import claude

        repo = self.new_claude_project_repo()
        source = self.root / "skillsets" / "default" / "skills"
        self.write_skill(source, "alpha", "name: alpha\ndescription: Alpha")
        self.assert_cli_ok(self.claude_project(repo, "enable", "default"))

        registration = repo / ".claude" / ".skillsets" / "default"
        owner = registration.parent / ".project" / registration.name
        original_unlink = claude.unlink_link

        def fail_registration_unlink(descriptor, name, path, *args, **kwargs):
            if path == registration:
                raise OperationalError(f"unlink denied: {path}")
            return original_unlink(descriptor, name, path, *args, **kwargs)

        with mock.patch.object(claude, "unlink_link", side_effect=fail_registration_unlink):
            refused = self.run_cli_in_process("claude", "disable", "default", "--local", cwd=repo)
        self.assert_refused(refused)
        self.assertIn("unlink denied", refused.stderr)
        self.assertEqual(os.readlink(registration), str(source))
        self.assertEqual(os.readlink(owner), str(source))

        self.assert_cli_ok(self.claude_project(repo, "disable", "default"))
        self.assertFalse(os.path.lexists(registration))
        self.assertFalse(os.path.lexists(owner))

    def test_claude_project_disable_preserves_selection_with_malformed_ownership(self):
        repo = self.new_claude_project_repo()
        source = self.root / "skillsets" / "default" / "skills"
        self.write_skill(source, "alpha", "name: alpha\ndescription: Alpha")
        self.assert_cli_ok(self.claude_project(repo, "enable", "default"))

        claude = repo / ".claude"
        registrations = claude / ".skillsets"
        for container in (registrations / ".project", registrations, claude):
            with self.subTest(container=container):
                backup = container.rename(container.with_name(container.name + "-backup"))
                container.symlink_to(backup, target_is_directory=True)
                self.assert_claude_project_refused_without_changes(
                    repo, "disable", "default", diagnostic=container, snapshot_root=repo,
                )

                container.unlink()
                backup.rename(container)

        self.assert_cli_ok(self.claude_project(repo, "disable", "default"))
        self.assertFalse(os.path.lexists(repo / ".claude" / "skills" / "alpha"))
        self.assertFalse((repo / ".git" / "claude-project-skillsets.json").exists())

    def test_claude_local_commands_preserve_displaced_project_ownership(self):
        repo = self.new_claude_project_repo()
        source = self.root / "skillsets" / "default" / "skills"
        self.write_skill(source, "alpha", "name: alpha\ndescription: Alpha")
        enabled = self.assert_cli_ok(self.claude_project(repo, "enable", "default"))

        registrations = repo / ".claude" / ".skillsets"
        owners = registrations / ".project"
        backup = owners.rename(owners.with_name(".project-backup"))
        owners.symlink_to(backup, target_is_directory=True)
        before = self.filesystem_snapshot(repo)
        disabled = self.run_cli_in_process("claude", "disable", "default", "--local", cwd=repo)
        self.assert_refused(disabled)
        self.assertIn(str(owners), disabled.stderr)
        self.assertEqual(self.filesystem_snapshot(repo), before)

        # A partial project enable can leave only an owner marker behind.
        (registrations / "default").unlink()
        before = self.filesystem_snapshot(repo)
        enabled = self.run_cli_in_process("claude", "enable", "default", "--local", cwd=repo)
        self.assert_refused(enabled)
        self.assertIn(str(owners), enabled.stderr)
        self.assertEqual(self.filesystem_snapshot(repo), before)

    def test_claude_project_disable_retains_owner_when_only_registration_is_missing(self):
        repo = self.new_claude_project_repo()
        source = self.root / "skillsets" / "default" / "skills"
        self.write_skill(source, "alpha", "name: alpha\ndescription: Alpha")
        sibling, _ = self.add_detached_worktree(repo, "sibling")
        self.assert_cli_ok(self.claude_project(repo, "enable", "default"))

        registration = repo / ".claude" / ".skillsets" / "default"
        registration.unlink()
        (sibling / ".claude" / ".skillsets" / "default").unlink()
        (sibling / ".claude" / "skills" / "alpha").unlink()
        before = self.filesystem_snapshot(self.sandbox)
        refused = self.claude_project(repo, "disable", "default")
        self.assert_refused(refused)
        self.assertIn(f"registration is missing at {registration}", refused.stderr)
        self.assertEqual(self.filesystem_snapshot(self.sandbox), before)

        registration.symlink_to(source)
        self.assert_cli_ok(self.claude_project(repo, "disable", "default"))
        for worktree in (repo, sibling):
            self.assertFalse((worktree / ".claude" / "skills" / "alpha").is_symlink())
            self.assertFalse((worktree / ".claude" / ".skillsets" / ".project" / "default").is_symlink())
        self.assertFalse((repo / ".git" / "claude-project-skillsets.json").exists())

    def test_claude_project_disable_skips_unprojectable_worktree_without_ownership(self):
        repo = self.new_claude_project_repo()
        source = self.root / "skillsets" / "default" / "skills"
        self.write_skill(source, "alpha", "name: alpha\ndescription: Alpha")
        self.git(repo, "branch", "ordinary")
        self.git(repo, "switch", "-c", "dotfiles")
        (repo / ".claude").symlink_to(self.sandbox / "dotfiles")
        self.git(repo, "add", ".claude")
        self.git(repo, "commit", "-qm", "link .claude")
        self.git(repo, "switch", "ordinary")
        self.assert_cli_ok(self.claude_project(repo, "enable", "default"))
        sibling = self.sandbox / "dotfiles-worktree"
        checkout = self.git(repo, "worktree", "add", str(sibling), "dotfiles")
        self.assertIn("Claude Code container must be a real directory", checkout.stderr)
        target = os.readlink(sibling / ".claude")

        self.assert_cli_ok(self.claude_project(repo, "disable", "default"))
        self.assertEqual(os.readlink(sibling / ".claude"), target)
        self.assertFalse((repo / ".claude" / "skills" / "alpha").is_symlink())
        self.assertFalse((repo / ".git" / "claude-project-skillsets.json").exists())

    def test_claude_combined_list_reports_missing_lock_and_shows_project_state(self):
        repo = self.new_claude_project_repo()
        self.assert_cli_ok(self.run_cli_in_process("claude", "enable", "default", "--global"))
        self.assert_cli_ok(self.claude_project(repo, "enable", "default"))
        lock = self.root / ".skillset.lock"
        lock.unlink()
        before = self.filesystem_snapshot(self.sandbox)
        overview = self.run_cli_in_process(
            "claude", "list", cwd=repo, extra_environment=self.git_environment()
        )
        self.assert_refused(overview)
        self.assertEqual(overview.stdout, "[p] default\n")
        self.assertIn("advisory lock", overview.stderr)
        self.assertIn(str(lock), overview.stderr)
        self.assertEqual(self.filesystem_snapshot(self.sandbox), before)

    def test_claude_links_keep_the_same_target_after_storage_migration(self):
        repo = self.new_claude_project_repo()
        managed = self.root / "skillsets"
        source = managed / "default" / "skills"
        alpha = self.write_skill(source, "alpha", "name: alpha\ndescription: Alpha")
        local = self.sandbox / "local"
        local.mkdir()

        def commands(*arguments):
            return (
                self.run_cli_in_process("claude", *arguments, "--global", cwd=local),
                self.run_cli_in_process("claude", *arguments, "--local", cwd=local),
                self.claude_project(repo, *arguments),
            )

        for result in commands("enable", "default"):
            self.assert_cli_ok(result)

        self.move_skillsets_to(self.sandbox / "external")

        for result in commands("list"):
            self.assert_cli_ok(result)
            self.assertEqual(result.stdout, "default\n")
        for result in commands("enable", "default"):
            self.assert_cli_ok(result)

        sibling, checkout = self.add_detached_worktree(repo, "future-worktree")
        self.assertNotIn("skillset:", checkout.stderr)
        for directory in (self.home, local, repo, sibling):
            scope = directory / ".claude"
            self.assertEqual(os.readlink(scope / ".skillsets" / "default"), str(source))
            self.assertEqual(os.readlink(scope / "skills" / "alpha"), str(alpha))
            self.assertTrue((scope / "skills" / "alpha" / "SKILL.md").is_file())

        for result in commands("disable", "default"):
            self.assert_cli_ok(result)

    def test_claude_project_accepts_legacy_targets_and_cleans_up_offline_storage(self):
        repo = self.new_claude_project_repo()
        managed = self.root / "skillsets"
        source = managed / "default" / "skills"
        self.write_skill(source, "alpha", "name: alpha\ndescription: Alpha")
        external = self.move_skillsets_to(self.sandbox / "external")
        self.assert_cli_ok(self.claude_project(repo, "enable", "default"))

        scope = repo / ".claude"
        registration = scope / ".skillsets" / "default"
        alpha = scope / "skills" / "alpha"
        legacy_source = external / "default" / "skills"
        for link, target in ((registration, legacy_source), (alpha, legacy_source / "alpha")):
            link.unlink()
            link.symlink_to(target)

        global_enabled = self.run_cli_in_process(
            "claude", "enable", "default", "--global", cwd=repo
        )
        self.assert_cli_ok(global_enabled)
        global_alpha = self.home / ".claude" / "skills" / "alpha"
        self.assertEqual(os.readlink(global_alpha), str(source / "alpha"))
        self.assert_cli_ok(self.claude_project(repo, "list"))
        self.write_skill(source, "beta", "name: beta\ndescription: Beta")
        self.assert_cli_ok(self.claude_project(repo, "enable", "default"))
        beta = scope / "skills" / "beta"
        self.assertEqual(os.readlink(beta), str(source / "beta"))
        handmade = scope / "skills" / "handmade"
        handmade.symlink_to(legacy_source / "alpha")

        external.rename(self.sandbox / "offline")
        self.assert_cli_ok(self.claude_project(repo, "disable", "default"))
        for link in (registration, alpha, beta):
            self.assertFalse(os.path.lexists(link))
        self.assertEqual(os.readlink(handmade), str(legacy_source / "alpha"))
        self.assertFalse((repo / ".git" / "claude-project-skillsets.json").exists())
        hooks = self.git(repo, "hook", "list", "post-checkout", check=False)
        self.assertNotIn("skillset-claude-project", hooks.stdout)

    def test_claude_project_disable_with_unusable_config_checks_for_legacy_links(self):
        repo = self.new_claude_project_repo()
        managed = self.root / "skillsets"
        source = managed / "default" / "skills"
        self.write_skill(source, "alpha", "name: alpha\ndescription: Alpha")
        external = self.move_skillsets_to(self.sandbox / "external")
        self.assert_cli_ok(self.claude_project(repo, "enable", "default"))

        link = repo / ".claude" / "skills" / "alpha"
        link.unlink()
        link.symlink_to(external / "default" / "skills" / "alpha")
        unrelated = link.with_name("unrelated")
        unrelated.symlink_to(external / "default" / "skills" / "alpha")
        wrong_storage = self.sandbox / "wrong-storage"
        wrong_storage.mkdir()
        config = self.write_config(self.home, wrong_storage)
        for contents, diagnostic in (
            ("{", "invalid config"),
            (None, "cannot verify legacy Claude Code targets"),
            (config.read_text(), "disagrees with"),
        ):
            with self.subTest(diagnostic=diagnostic):
                if contents is None:
                    config.unlink()
                else:
                    config.write_text(contents)
                self.assert_claude_project_refused_without_changes(
                    repo, "disable", "default", diagnostic=diagnostic, snapshot_root=repo,
                )

        link.unlink()
        link.symlink_to(source / "alpha")
        config.write_text("{")
        self.assert_cli_ok(self.claude_project(repo, "disable", "default"))
        self.assertFalse(os.path.lexists(link))
        self.assertTrue(unrelated.is_symlink())
        self.assertFalse((repo / ".git" / "claude-project-skillsets.json").exists())

    def test_claude_project_checkout_uses_installed_links_of_independent_local_sets(self):
        repo = self.new_claude_project_repo()
        source = self.root / "skillsets" / "default" / "skills"
        other = self.make_set(self.root, "other") / "skills"
        self.write_skill(source, "alpha", "name: alpha\ndescription: Alpha")
        self.write_skill(other, "beta", "name: beta\ndescription: Project")
        for name in ("default", "other"):
            result = self.claude_project(repo, "enable", name)
            self.assert_cli_ok(result)
        sibling, _ = self.add_detached_worktree(repo, "sibling", checkout=False)
        self.assert_cli_ok(self.run_cli_in_process("claude", "enable", "default", "--local", cwd=sibling))
        self.write_skill(source, "beta", "name: beta\ndescription: Local")

        beta = sibling / ".claude" / "skills" / "beta"
        checkout = self.git(sibling, "checkout", "--detach", "HEAD")
        self.assertNotIn("skillset:", checkout.stderr)
        self.assertEqual(os.readlink(beta), str(other / "beta"))
        self.assertFalse((sibling / ".claude" / ".skillsets" / ".project" / "default").is_symlink())

        beta.unlink()
        self.assert_cli_ok(self.run_cli_in_process("claude", "enable", "default", "--local", cwd=sibling))
        checkout = self.git(sibling, "checkout", "--detach", "HEAD")
        self.assertIn(f"Claude Code skill entry already exists: {beta}", checkout.stderr)
        self.assertEqual(os.readlink(beta), str(source / "beta"))

    def test_claude_project_reconciles_skills_moved_between_enabled_collections(self):
        from skillset import claude

        repo = self.new_claude_project_repo()
        default = self.root / "skillsets" / "default" / "skills"
        other = self.make_set(self.root, "other") / "skills"
        alpha = self.write_skill(default, "alpha", "name: alpha\ndescription: Alpha")
        beta = self.write_skill(other, "beta", "name: beta\ndescription: Beta")
        sibling, _ = self.add_detached_worktree(repo, "sibling")
        for name in ("default", "other"):
            result = self.claude_project(repo, "enable", name)
            self.assert_cli_ok(result)
        registration = repo / ".git" / "claude-project-skillsets.json"
        before_registration = registration.read_bytes()

        moved_alpha = alpha.rename(other / "alpha")
        moved_beta = beta.rename(default / "beta")

        sibling_alpha = sibling / ".claude" / "skills" / "alpha"
        sibling_alpha.unlink()
        sibling_alpha.symlink_to("elsewhere")
        before = self.filesystem_snapshot(self.sandbox)
        refused = self.claude_project(repo, "enable", "default")
        self.assert_refused(refused)
        self.assertIn(str(sibling_alpha), refused.stderr)
        self.assertEqual(self.filesystem_snapshot(self.sandbox), before)
        sibling_alpha.unlink()
        sibling_alpha.symlink_to(alpha)

        checkout = self.git(sibling, "checkout", "--detach", "HEAD")
        self.assertNotIn("skillset:", checkout.stderr)
        self.assertEqual(os.readlink(sibling_alpha), str(moved_alpha))
        self.assertEqual(os.readlink(sibling_alpha.with_name("beta")), str(moved_beta))
        self.assertEqual(os.readlink(repo / ".claude" / "skills" / "alpha"), str(alpha))

        repo_beta = repo / ".claude" / "skills" / "beta"
        create_link = claude.create_link

        def fail_beta_link(descriptor, name, target, path, *args, **kwargs):
            if path == repo_beta:
                raise OperationalError(f"link creation denied: {path}")
            return create_link(descriptor, name, target, path, *args, **kwargs)

        with mock.patch.object(claude, "create_link", side_effect=fail_beta_link):
            interrupted = self.claude_project(repo, "enable", "default")
        self.assert_refused(interrupted)
        self.assertIn("skillset claude enable default --project", interrupted.stderr)
        self.assertFalse(os.path.lexists(repo_beta))
        self.assertEqual(registration.read_bytes(), before_registration)

        self.assert_cli_ok(self.claude_project(repo, "enable", "default"))
        for worktree in (repo, sibling):
            skills = worktree / ".claude" / "skills"
            self.assertEqual(os.readlink(skills / "alpha"), str(moved_alpha))
            self.assertEqual(os.readlink(skills / "beta"), str(moved_beta))
        self.assertEqual(registration.read_bytes(), before_registration)

    def test_claude_project_checkout_skips_unavailable_sources_and_preflights_flat_collisions(self):
        repo = self.new_claude_project_repo()
        default = self.root / "skillsets" / "default" / "skills"
        other = self.make_set(self.root, "other") / "skills"
        alpha = self.write_skill(default, "alpha", "name: alpha\ndescription: Alpha")
        self.write_skill(other, "beta", "name: beta\ndescription: Beta")
        for name in ("default", "other"):
            result = self.claude_project(repo, "enable", name)
            self.assert_cli_ok(result)
        registration = repo / ".git" / "claude-project-skillsets.json"
        before = registration.read_bytes()

        invalid_skill = other / "symlink"
        invalid_skill.symlink_to(alpha)
        with_invalid_source, checkout = self.add_detached_worktree(repo, "invalid-source")
        self.assertIn(f"Claude Code skill source must not be a symlink: {invalid_skill}",
                      checkout.stderr)
        self.assertIn("Claude project hook failed", checkout.stderr)
        self.assertEqual(
            os.readlink(with_invalid_source / ".claude" / "skills" / "alpha"), str(alpha)
        )
        self.assertFalse(os.path.lexists(with_invalid_source / ".claude" / "skills" / "beta"))
        self.assertFalse(os.path.lexists(with_invalid_source / ".claude" / ".skillsets" / "other"))
        self.assertEqual(registration.read_bytes(), before)

        shutil.rmtree(other.parent)
        with_missing_source, checkout = self.add_detached_worktree(repo, "missing-source")
        self.assertIn("Claude project hook failed", checkout.stderr)
        self.assertEqual(
            os.readlink(with_missing_source / ".claude" / "skills" / "alpha"), str(alpha)
        )
        self.assertEqual(registration.read_bytes(), before)

        owner = repo / ".claude" / ".skillsets" / ".project" / "other"
        owner.unlink()
        owner.write_text("invalid owner")
        self.write_skill(default, "gamma", "name: gamma\ndescription: Healthy")
        checkout = self.git(repo, "checkout", "--detach", "HEAD")
        self.assertIn("Claude project hook failed", checkout.stderr)
        self.assertEqual(os.readlink(repo / ".claude" / "skills" / "gamma"), str(default / "gamma"))

        self.make_set(self.root, "other")
        self.write_skill(other, "alpha", "name: other\ndescription: Collision")
        with_collision, checkout = self.add_detached_worktree(repo, "colliding-source")
        self.assertIn("'alpha' conflicts between project skillsets", checkout.stderr)
        self.assertFalse((with_collision / ".claude").exists())
        self.assertEqual(registration.read_bytes(), before)

    def test_claude_project_keeps_registration_on_partial_cleanup_and_recovers(self):
        from skillset import claude

        repo = self.new_claude_project_repo()
        source = self.root / "skillsets" / "default" / "skills"
        self.write_skill(source, "alpha", "name: alpha\ndescription: Alpha")
        sibling, _ = self.add_detached_worktree(repo, "sibling")
        self.assert_cli_ok(self.claude_project(repo, "enable", "default"))
        blocked_link = repo / ".claude" / "skills" / "alpha"
        original_unlink = claude.unlink_link

        def fail_one_unlink(descriptor, name, path, *args, **kwargs):
            if path == blocked_link:
                raise OperationalError(f"unlink denied: {path}")
            return original_unlink(descriptor, name, path, *args, **kwargs)

        registration = repo / ".git" / "claude-project-skillsets.json"
        before = registration.read_bytes()
        with mock.patch.object(claude, "unlink_link", side_effect=fail_one_unlink):
            refused = self.claude_project(repo, "disable", "default")
        self.assert_refused(refused)
        self.assertIn("skillset claude disable default --project", refused.stderr)
        self.assertEqual(registration.read_bytes(), before)
        self.assertTrue(blocked_link.is_symlink())
        self.assertFalse((sibling / ".claude" / "skills" / "alpha").is_symlink())
        self.assert_cli_ok(self.claude_project(repo, "disable", "default"))
        self.assertFalse(registration.exists())
        self.assertFalse(blocked_link.is_symlink())

    def test_claude_and_codex_project_hooks_coexist_with_independent_teardown(self):
        from skillset import project

        repo = self.new_claude_project_repo()
        source = self.make_set(self.root, "personal") / "skills"
        alpha = self.write_skill(source, "alpha", "name: alpha\ndescription: Alpha")
        codex_registration = repo / ".git" / "project-skillsets.json"
        claude_registration = repo / ".git" / "claude-project-skillsets.json"

        def check_hooks(*names):
            hooks = self.git(repo, "hook", "list", "-z", "--show-scope", "post-checkout",
                             check=bool(names))
            self.assertEqual(set(hooks.stdout.split("\0")) - {""},
                             {f"local\t{name}" for name in names})

        def add_worktree(name, *, claude_enabled, codex_enabled):
            worktree, checkout = self.add_detached_worktree(repo, name)
            self.assertNotIn("skillset:", checkout.stderr)
            codex_link = worktree / ".codex" / "skills" / "default"
            claude_link = worktree / ".claude" / "skills" / "alpha"
            self.assertEqual(codex_link.is_symlink(), codex_enabled)
            self.assertEqual(claude_link.is_symlink(), claude_enabled)
            if claude_enabled:
                self.assertEqual(os.readlink(claude_link), str(alpha))

        self.assert_cli_ok(self.project_operation("enable", "default", repo))
        codex_before = codex_registration.read_bytes()
        self.assert_cli_ok(self.run_cli_in_process("claude", "enable", "personal", cwd=repo))
        self.assert_cli_ok(self.claude_project(repo, "enable", "personal"))
        claude_before = claude_registration.read_bytes()
        self.assertEqual(self.git(repo, "config", "--local", "--get",
                                  "hook.skillset-project.command").stdout.rstrip("\n"),
                         project.HOOK_COMMAND)
        check_hooks("skillset-project", "skillset-claude-project")
        add_worktree("both", claude_enabled=True, codex_enabled=True)

        self.assert_cli_ok(self.claude_project(repo, "disable", "personal"))
        self.assertEqual(codex_registration.read_bytes(), codex_before)
        self.assertEqual(os.readlink(self.home / ".claude" / "skills" / "alpha"), str(alpha))
        check_hooks("skillset-project")
        add_worktree("just-codex", claude_enabled=False, codex_enabled=True)
        self.assert_cli_ok(self.claude_project(repo, "enable", "personal"))
        self.assert_cli_ok(self.project_operation("disable", "default", repo))
        self.assertEqual(claude_registration.read_bytes(), claude_before)
        check_hooks("skillset-claude-project")
        add_worktree("just-claude", claude_enabled=True, codex_enabled=False)

    def test_claude_project_scope_flags_are_mutually_exclusive(self):
        before = self.filesystem_snapshot(self.home)
        for arguments in (("enable", "default"), ("disable", "default"), ("list",)):
            for scope in ("--global", "--local", "-g", "-l"):
                result = self.claude_project(self.home, *arguments, scope)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("not allowed with argument", result.stderr)
        self.assertEqual(self.filesystem_snapshot(self.home), before)

    def test_project_compatibility_checkout_and_no_checkout_creation(self):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        repo = self.new_repository()
        enabled = self.run_cli("codex", "enable", "default", "--project", cwd=repo,
                               extra_environment=self.git_environment())
        self.assertEqual(enabled.returncode, 0, enabled.stderr)
        ordinary = self.sandbox / "ordinary"
        self.git(repo, "worktree", "add", "--detach", str(ordinary))
        self.assertTrue((ordinary / ".codex/skills/default").is_symlink())
        prepared = self.sandbox / "prepared"
        self.git(repo, "worktree", "add", "--detach", "--no-checkout", str(prepared))
        self.assertFalse(os.path.lexists(prepared / ".codex/skills/default"))
        self.git(prepared, "checkout", "--detach", "HEAD")
        self.assertTrue((prepared / ".codex/skills/default").is_symlink())
        repair = self.sandbox / "repair"
        self.git(repo, "worktree", "add", "--detach", "--no-checkout", str(repair))
        self.assertFalse(os.path.lexists(repair / ".codex/skills/default"))
        repeated = self.project_operation("enable", "default", repo)
        self.assertEqual(repeated.returncode, 0, repeated.stderr)
        self.assertTrue((repair / ".codex/skills/default").is_symlink())

    def test_project_compatibility_locked_detached_and_bare_linked_worktrees(self):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        source = self.new_repository("source")
        bare = self.sandbox / "bare.git"
        self.git(source, "clone", "--bare", str(source), str(bare))
        linked = self.sandbox / "linked"
        self.git(bare, "worktree", "add", "--detach", str(linked))
        self.git(bare, "worktree", "lock", "--reason", "operator lock", str(linked))
        locked = bare / "worktrees/linked/locked"
        before = locked.read_bytes()
        result = self.project_operation("enable", "default", linked)
        self.assertEqual(result.returncode, 0, result.stderr)
        future = self.sandbox / "future"
        self.git(bare, "worktree", "add", "--detach", str(future))
        for path in (linked, future):
            self.assertTrue((path / ".codex/skills/default").is_symlink())
            self.assertEqual(self.git(path, "symbolic-ref", "-q", "HEAD", check=False).returncode, 1)
        self.assertFalse((bare / ".codex").exists())
        self.assertFalse((source / ".codex").exists())
        cleared = self.project_operation("disable", "default", linked)
        self.assertEqual(cleared.returncode, 0, cleared.stderr)
        self.assertEqual(locked.read_bytes(), before)
        self.assertFalse((bare / "project-skillsets.json").exists())

    def test_project_compatibility_submodule_registration_is_independent(self):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        parent = self.new_repository("parent")
        source = self.new_repository("module-source")
        self.git(parent, "-c", "protocol.file.allow=always", "submodule", "add", str(source), "module")
        self.git(parent, "commit", "-qm", "add module")
        module = parent / "module"
        enabled = self.project_operation("enable", "default", module)
        self.assertEqual(enabled.returncode, 0, enabled.stderr)
        sibling = self.sandbox / "module-linked"
        self.git(module, "worktree", "add", "--detach", str(sibling))
        self.assertTrue((sibling / ".codex/skills/default").is_symlink())
        self.assertTrue((module / ".codex/skills/default").is_symlink())
        for unrelated in (parent, source):
            self.assertFalse((unrelated / ".codex").exists())
            self.assertFalse((unrelated / ".git/project-skillsets.json").exists())
        listed = self.run_cli_in_process("codex", "list", "--project", cwd=sibling,
                                         extra_environment=self.git_environment())
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertEqual(listed.stdout, "default\n")
        disabled = self.project_operation("disable", "default", sibling)
        self.assertEqual(disabled.returncode, 0, disabled.stderr)
        self.assertFalse((parent / ".git/modules/module/project-skillsets.json").exists())

    def test_project_compatibility_worktree_move_remove_and_clone_relocation(self):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        repo = self.new_repository()
        enabled = self.project_operation("enable", "default", repo)
        self.assertEqual(enabled.returncode, 0, enabled.stderr)
        original = self.sandbox / "original"
        moved = self.sandbox / "moved"
        self.git(repo, "worktree", "add", "--detach", str(original))
        self.git(repo, "worktree", "move", str(original), str(moved))
        self.assertFalse(original.exists())
        self.assertTrue((moved / ".codex/skills/default").is_symlink())
        listed = self.run_cli_in_process("codex", "list", "--project", cwd=moved,
                                         extra_environment=self.git_environment())
        self.assertEqual(listed.returncode, 0, listed.stderr)
        # The generated links are untracked fixture content; force is intentional.
        self.git(repo, "worktree", "remove", "--force", str(moved))
        self.assertFalse(moved.exists())
        self.assertNotIn(str(moved), self.git(repo, "worktree", "list", "--porcelain").stdout)
        command = self.git(repo, "config", "--local", "--get", "hook.skillset-project.command").stdout
        registry = (repo / ".git/project-skillsets.json").read_bytes()
        self.assertNotIn(str(self.sandbox), command)
        relocated = self.sandbox / "relocated-clone"
        repo.rename(relocated)
        future = self.sandbox / "after-relocation"
        self.git(relocated, "worktree", "add", "--detach", str(future))
        self.assertTrue((future / ".codex/skills/default").is_symlink())
        self.assertEqual((relocated / ".git/project-skillsets.json").read_bytes(), registry)
        self.assertEqual(self.git(relocated, "config", "--local", "--get", "hook.skillset-project.command").stdout, command)
        disabled = self.project_operation("disable", "default", future)
        self.assertEqual(disabled.returncode, 0, disabled.stderr)
        for root in (relocated, future):
            self.assertFalse(os.path.lexists(root / ".codex/skills/default"))

    def test_project_compatibility_manual_move_and_missing_inventory_require_git_repair(self):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        self.make_set(self.root, "personal")
        for missing in (False, True):
            with self.subTest(missing=missing):
                repo = self.new_repository(f"repo-{missing}")
                sibling = self.sandbox / f"linked-{missing}"
                self.git(repo, "worktree", "add", "--detach", str(sibling))
                self.git(repo, "worktree", "lock", "--reason", "keep inventory", str(sibling))
                self.assertEqual(self.project_operation("enable", "default", repo).returncode, 0)
                relocated = self.sandbox / f"manual-{missing}"
                sibling.rename(relocated)
                if missing:
                    shutil.rmtree(relocated)
                inventory = self.filesystem_snapshot(repo / ".git/worktrees")
                registry = (repo / ".git/project-skillsets.json").read_bytes()
                config = (repo / ".git/config").read_bytes()
                for operation, name in (("enable", "personal"), ("disable", "default")):
                    result = self.project_operation(operation, name, repo)
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertIn("cannot inspect registered worktree", result.stderr)
                    self.assertIn(str(sibling), result.stderr)
                    self.assertEqual(self.filesystem_snapshot(repo / ".git/worktrees"), inventory)
                    self.assertEqual((repo / ".git/project-skillsets.json").read_bytes(), registry)
                    self.assertEqual((repo / ".git/config").read_bytes(), config)
                    self.assertTrue((repo / ".codex/skills/default").is_symlink())
                    self.assertFalse(os.path.lexists(repo / ".codex/skills/personal"))
                if not missing:
                    self.git(repo, "worktree", "repair", str(relocated))
                    repaired = self.project_operation("disable", "default", repo)
                    self.assertEqual(repaired.returncode, 0, repaired.stderr)
                    self.assertTrue((repo / f".git/worktrees/linked-{missing}/locked").exists())

    def test_project_compatibility_traditional_hook_and_hooks_path_keep_arguments_and_files(self):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        for custom in (False, True):
            with self.subTest(custom=custom):
                repo = self.new_repository(f"repo-{custom}")
                hooks = repo / ("custom-hooks" if custom else ".git/hooks")
                hooks.mkdir(exist_ok=True)
                log = self.sandbox / f"hook-{custom}.json"
                hook = hooks / "post-checkout"
                hook.write_text(
                    f"#!{sys.executable}\nimport json,os,sys\nfrom pathlib import Path\n"
                    f"Path({str(log)!r}).write_text(json.dumps([os.getcwd(), sys.argv[1:], "
                    "Path('.codex/skills/default').is_symlink()]))\n")
                hook.chmod(0o755)
                unused = repo / ".git/hooks/post-checkout"
                if custom:
                    unused.write_text("#!/bin/sh\nexit 29\n")
                    self.git(repo, "config", "--local", "core.hooksPath", str(hooks))
                before = {path: path.read_bytes() for path in (hook, unused)}
                enabled = self.project_operation("enable", "default", repo)
                self.assertEqual(enabled.returncode, 0, enabled.stderr)
                sibling = self.sandbox / f"linked-{custom}"
                self.git(repo, "worktree", "add", "--detach", str(sibling))
                head = self.git(repo, "rev-parse", "HEAD").stdout.strip()
                self.assertEqual(json.loads(log.read_text()), [str(sibling), ["0" * 40, head, "1"], True])
                disabled = self.project_operation("disable", "default", repo)
                self.assertEqual(disabled.returncode, 0, disabled.stderr)
                for path, contents in before.items():
                    self.assertEqual(path.read_bytes(), contents)
                configured = self.git(repo, "config", "--local", "--get", "core.hooksPath", check=False)
                self.assertEqual(configured.stdout.strip(), str(hooks) if custom else "")

    def test_project_compatibility_gitbutler_hook_restore_and_remove_lifecycle(self):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        # Reproduce the inspected managed marker, branch detection, user chaining,
        # restoration and self-removal; no GitButler process or live hook is used.
        managed = textwrap.dedent("""\
            #!/bin/sh
            # GITBUTLER_MANAGED_HOOK_V1
            HOOKS_DIR=$(dirname "$0")
            if [ "$3" = 1 ]; then
                NEW_BRANCH=$(git symbolic-ref --short HEAD 2>/dev/null)
                PREV_BRANCH=$(git name-rev --name-only "$1" 2>/dev/null | sed 's|^remotes/||')
                if echo "$PREV_BRANCH" | grep -q 'gitbutler/workspace'; then
                    if [ "$NEW_BRANCH" != 'gitbutler/workspace' ]; then
                        if [ -x "$HOOKS_DIR/post-checkout-user" ]; then
                            "$HOOKS_DIR/post-checkout-user" "$@"
                            mv "$HOOKS_DIR/post-checkout-user" "$HOOKS_DIR/post-checkout"
                        elif grep -q GITBUTLER_MANAGED_HOOK_V1 "$HOOKS_DIR/post-checkout"; then
                            rm "$HOOKS_DIR/post-checkout"
                        fi
                        exit 0
                    fi
                fi
            fi
            if [ -x "$HOOKS_DIR/post-checkout-user" ]; then
                exec "$HOOKS_DIR/post-checkout-user" "$@"
            fi
            exit 0
        """)
        for restore in (False, True):
            with self.subTest(restore=restore):
                repo = self.new_repository(f"repo-{restore}")
                seed = self.git(repo, "rev-parse", "HEAD").stdout.strip()
                self.git(repo, "checkout", "-qb", "gitbutler/workspace")
                self.git(repo, "commit", "--allow-empty", "-qm", "workspace")
                hook = repo / ".git/hooks/post-checkout"
                hook.write_text(managed)
                hook.chmod(0o755)
                log = self.sandbox / f"user-{restore}.json"
                user = hook.with_name("post-checkout-user")
                if restore:
                    user.write_text(f"#!{sys.executable}\nimport json,sys\nfrom pathlib import Path\n"
                                    f"Path({str(log)!r}).write_text(json.dumps(sys.argv[1:]))\n")
                    user.chmod(0o755)
                    user_bytes = user.read_bytes()
                enabled = self.project_operation("enable", "default", repo)
                self.assertEqual(enabled.returncode, 0, enabled.stderr)
                owned = self.git(repo, "config", "--local", "--get-regexp", r"^hook\.skillset-project\.").stdout
                old = self.git(repo, "rev-parse", "HEAD").stdout.strip()
                (repo / ".codex/skills/default").unlink()
                self.git(repo, "checkout", "--detach", seed)
                self.assertTrue((repo / ".codex/skills/default").is_symlink())
                if restore:
                    self.assertEqual(hook.read_bytes(), user_bytes)
                    self.assertFalse(user.exists())
                    self.assertEqual(json.loads(log.read_text()), [old, seed, "1"])
                else:
                    self.assertFalse(hook.exists())
                sibling = self.sandbox / f"after-{restore}"
                self.git(repo, "worktree", "add", "--detach", str(sibling))
                self.assertTrue((sibling / ".codex/skills/default").is_symlink())
                self.assertEqual(self.git(repo, "config", "--local", "--get-regexp", r"^hook\.skillset-project\.").stdout, owned)
                self.git(repo, "config", "--local", "hook.other.command", "other() { return 7; }; other")
                self.git(repo, "config", "--local", "hook.other.event", "post-checkout")
                (sibling / ".codex/skills/default").unlink()
                failed = self.git(sibling, "hook", "run", "post-checkout", "--", old, seed, "1", check=False)
                self.assertEqual(failed.returncode, 7, failed.stderr)
                self.assertTrue((sibling / ".codex/skills/default").is_symlink())

    def test_project_compatibility_real_hook_isolates_invoking_root_and_preserves_runtime(self):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        self.make_set(self.root, "personal")
        (self.root / ".skillset.lock").write_text("existing lock\n")
        (self.root / "operator-metadata").write_text("preserve\n")
        repo = self.new_repository()
        independent = self.sandbox / "independent"
        self.git(repo, "clone", str(repo), str(independent))
        independent_before = self.filesystem_snapshot(independent)
        runtime = self.filesystem_snapshot(self.root)
        ignore = [repo / ".gitignore", repo / ".git/info/exclude", self.home / ".gitignore"]
        ignore[0].write_text("operator-ignore\n")
        ignore[2].write_text("global-ignore\n")
        self.git(repo, "config", "--local", "core.excludesFile", str(ignore[2]))
        ignored_before = {path: path.read_bytes() for path in ignore}
        enabled = self.project_operation("enable", "personal", repo)
        self.assertEqual(enabled.returncode, 0, enabled.stderr)
        sibling = self.sandbox / "linked"
        # Log the real Git hook environment independently of the named hook.
        log = self.sandbox / "git-environment.json"
        traditional = repo / ".git/hooks/post-checkout"
        traditional.write_text(f"#!{sys.executable}\nimport json,os\nfrom pathlib import Path\n"
                               f"Path({str(log)!r}).write_text(json.dumps("
                               "{k:v for k,v in os.environ.items() if k.startswith('GIT_')}))\n")
        traditional.chmod(0o755)
        self.git(repo, "worktree", "add", "--detach", str(sibling))
        (repo / ".codex/skills/personal").unlink()
        (sibling / ".codex/skills/personal").unlink()
        admin = self.git(sibling, "rev-parse", "--absolute-git-dir").stdout.strip()
        self.git(sibling, f"--git-dir={admin}", f"--work-tree={sibling}", "checkout", "--detach", "HEAD")
        exported = json.loads(log.read_text())
        self.assertEqual(exported.get("GIT_DIR"), admin)
        # Git normalizes the explicitly supplied worktree to the hook's cwd.
        self.assertEqual(exported.get("GIT_WORK_TREE"), ".")
        self.assertTrue((sibling / ".codex/skills/personal").is_symlink())
        self.assertFalse(os.path.lexists(repo / ".codex/skills/personal"))
        self.assertEqual(self.filesystem_snapshot(independent), independent_before)
        self.assertEqual(self.filesystem_snapshot(self.root), runtime)
        for path, contents in ignored_before.items():
            self.assertEqual(path.read_bytes(), contents)
        removed = self.run_cli_in_process("remove", "personal", "--yes", cwd=independent)
        self.assertEqual(removed.returncode, 0, removed.stderr)
        registry = (repo / ".git/project-skillsets.json").read_bytes()
        listed = self.run_cli_in_process("codex", "list", "--project", cwd=repo,
                                         extra_environment=self.git_environment())
        self.assertEqual(listed.returncode, 1, listed.stderr)
        self.assertIn("personal [invalid:", listed.stdout)
        self.assertEqual((repo / ".git/project-skillsets.json").read_bytes(), registry)
        disabled = self.project_operation("disable", "personal", repo)
        self.assertEqual(disabled.returncode, 0, disabled.stderr)
        self.assertFalse(os.path.lexists(sibling / ".codex/skills/personal"))
        self.assertFalse((repo / ".git/project-skillsets.json").exists())
        for path, contents in ignored_before.items():
            self.assertEqual(path.read_bytes(), contents)

    def test_project_compatibility_disable_removes_tracked_canonical_local_link(self):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        repo = self.new_repository()
        local = self.run_cli_in_process("codex", "enable", "default", "--local", cwd=repo)
        self.assertEqual(local.returncode, 0, local.stderr)
        link = repo / ".codex/skills/default"
        self.git(repo, "add", ".codex/skills/default")
        self.git(repo, "commit", "-qm", "tracked canonical fixture")
        enabled = self.project_operation("enable", "default", repo)
        self.assertEqual(enabled.returncode, 0, enabled.stderr)
        disabled = self.project_operation("disable", "default", repo)
        self.assertEqual(disabled.returncode, 0, disabled.stderr)
        self.assertFalse(os.path.lexists(link))
        self.assertIn(" D .codex/skills/default", self.git(repo, "status", "--porcelain").stdout)

    def test_codex_project_inspection_combined_listing_orders_global_project_local_and_keeps_registration(self):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        repo = self.new_repository()
        self.assertEqual(self.run_cli_in_process("codex", "enable", "default").returncode, 0)
        self.assertEqual(self.project_operation("enable", "default", repo).returncode, 0)
        listed = self.run_cli_in_process("codex", "list", cwd=repo, extra_environment=self.git_environment())
        self.assertEqual(listed.stdout, "[g] default\n[p] default\n")
        local = self.run_cli_in_process("codex", "list", "--local", cwd=repo)
        self.assertEqual(local.stdout, "default\n")
        self.assertEqual(self.run_cli_in_process("codex", "disable", "default", "--local", cwd=repo, extra_environment=self.git_environment()).returncode, 0)
        overview = self.run_cli_in_process("codex", "list", cwd=repo, extra_environment=self.git_environment())
        self.assertEqual(overview.stdout, "[g] default\n[p-] default\n")
        self.assertEqual(overview.returncode, 0, overview.stderr)
        checked = self.run_cli_in_process("codex", "list", "--project", cwd=repo, extra_environment=self.git_environment())
        self.assertEqual(checked.stdout, "default\n")
        self.assertEqual(checked.returncode, 1)
        self.assertIn("project link is missing", checked.stderr)

    def test_codex_project_overview_reports_worktree_presence_without_duplicate_local_rows(self):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        self.make_set(self.root, "personal")
        repo = self.new_repository()
        sibling = self.sandbox / "linked"
        self.git(repo, "worktree", "add", "--detach", str(sibling))
        self.assertEqual(self.project_operation("enable", "default", repo).returncode, 0)
        self.assertEqual(self.run_cli_in_process("codex", "enable", "personal", "--local", cwd=sibling).returncode, 0)
        self.assertEqual(self.run_cli_in_process("codex", "disable", "default", "--local", cwd=sibling).returncode, 0)
        subdir = sibling / "src"
        subdir.mkdir()
        before = (self.filesystem_snapshot(self.home), self.filesystem_snapshot(repo), self.filesystem_snapshot(sibling))
        for cwd, expected in (
            (repo, "[p] default\n"),
            (sibling, "[p-] default\n[l] personal\n"),
            (subdir, "[p-] default\n"),
        ):
            for verbose in (False, True):
                result = self.run_cli_in_process("codex", "list", *(["-v"] if verbose else []), cwd=cwd, extra_environment=self.git_environment())
                self.assertEqual(result.returncode, 0, result.stderr)
                if verbose:
                    for row in expected.splitlines():
                        self.assertIn(row, result.stdout)
                    self.assertNotIn("[l] default", result.stdout)
                    self.assertEqual(result.stdout.count("default"), 1)
                else:
                    self.assertEqual(result.stdout, expected)
        self.assertEqual((self.filesystem_snapshot(self.home), self.filesystem_snapshot(repo), self.filesystem_snapshot(sibling)), before)
        self.assertEqual(self.project_operation("disable", "default", repo).returncode, 0)
        result = self.run_cli_in_process("codex", "list", cwd=repo, extra_environment=self.git_environment())
        self.assertEqual(result.stdout, "")

    def test_codex_project_inspection_invalid_sources_remain_visible_and_removable(self):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        for name in ("missing-metadata", "missing-source", "missing-skills", "manual"):
            if name == "manual":
                self.make_manual_set(self.root, name)
            else:
                self.make_set(self.root, name)
        repo = self.new_repository()
        for name in ("manual", "missing-source", "missing-skills", "missing-metadata"):
            self.assertEqual(self.project_operation("enable", name, repo).returncode, 0)
        (self.root / "skillsets/missing-metadata/.skill-lock.json").unlink()
        shutil.rmtree(self.root / "skillsets/missing-source")
        shutil.rmtree(self.root / "skillsets/missing-skills/skills")
        before = (self.filesystem_snapshot(self.home), self.filesystem_snapshot(repo))
        for verbose in (False, True):
            with self.subTest(verbose=verbose):
                result = self.run_cli_in_process("codex", "list", "--project", *(["-v"] if verbose else []), cwd=repo, extra_environment=self.git_environment())
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("manual [m]", result.stdout)
                self.assertNotIn("*", result.stdout)
                for name in ("missing-metadata", "missing-source", "missing-skills"):
                    self.assertIn(name, result.stdout)
                    self.assertIn(name, result.stderr)
                self.assertEqual(result.stdout.count("[invalid:"), 3)
                if verbose:
                    self.assertNotIn("|  [invalid:", result.stdout)
                self.assertLess(result.stdout.index("manual"), result.stdout.index("missing-metadata"))
                self.assertNotIn("project link is missing", result.stderr)
        self.assertEqual((self.filesystem_snapshot(self.home), self.filesystem_snapshot(repo)), before)
        for name in ("missing-source", "missing-metadata", "missing-skills", "manual"):
            result = self.project_operation("disable", name, repo)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_codex_project_inspection_checks_every_projection_and_hook_read_only(self):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        repo = self.new_repository()
        siblings = []
        for name in ("missing", "collision", "unavailable"):
            sibling = self.sandbox / name
            self.git(repo, "worktree", "add", "--detach", str(sibling))
            siblings.append(sibling)
        self.assertEqual(self.project_operation("enable", "default", repo).returncode, 0)
        (siblings[0] / ".codex/skills/default").unlink()
        collision = siblings[1] / ".codex/skills/default"
        collision.unlink()
        collision.mkdir()
        shutil.rmtree(siblings[2])
        self.git(repo, "config", "--local", "--unset-all", "hook.skillset-project.event")
        before = (self.filesystem_snapshot(self.home), self.filesystem_snapshot(repo), self.filesystem_snapshot(siblings[0]), self.filesystem_snapshot(siblings[1]))
        result = self.run_cli_in_process("codex", "list", "--project", cwd=repo, extra_environment=self.git_environment())
        self.assertEqual(result.stdout, "default\n")
        self.assertEqual(result.returncode, 1)
        for message in ("project link is missing", "Codex skillset entry already exists", "cannot inspect registered worktree", "project hook is incomplete"):
            self.assertIn(message, result.stderr)
        self.assertEqual((self.filesystem_snapshot(self.home), self.filesystem_snapshot(repo), self.filesystem_snapshot(siblings[0]), self.filesystem_snapshot(siblings[1])), before)

    def test_codex_project_inspection_unregistered_clone_ignores_stale_worktree(self):
        self.require_native_hooks()
        repo = self.new_repository()
        sibling = self.sandbox / "missing"
        self.git(repo, "worktree", "add", "--detach", str(sibling))
        shutil.rmtree(sibling)
        before = self.filesystem_snapshot(repo)
        for options in ((), ("--verbose",)):
            result = self.run_cli_in_process(
                "codex", "list", "--project", *options, cwd=repo,
                extra_environment=self.git_environment(),
            )
            self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
        self.assertEqual(self.filesystem_snapshot(repo), before)
        self.assertFalse(self.root.exists())
        self.git(repo, "config", "--local", "hook.skillset-project.command", "operator command")
        orphan = self.run_cli_in_process(
            "codex", "list", "--project", cwd=repo,
            extra_environment=self.git_environment(),
        )
        self.assertEqual(orphan.returncode, 1)
        self.assertIn("project hook configuration conflicts", orphan.stderr)
        self.assertNotIn("cannot inspect registered worktree", orphan.stderr)

    def test_codex_project_inspection_empty_orphan_and_malformed_state(self):
        self.require_native_hooks()
        repo = self.new_repository()
        before = self.filesystem_snapshot(repo)
        for options in ((), ("--verbose",)):
            empty = self.run_cli_in_process("codex", "list", "--project", *options, cwd=repo, extra_environment=self.git_environment())
            self.assertEqual((empty.returncode, empty.stdout, empty.stderr), (0, "", ""))
        self.assertFalse(self.root.exists())
        self.assertEqual(self.filesystem_snapshot(repo), before)
        self.git(repo, "config", "--local", "hook.skillset-project.command", "operator command")
        orphan = self.run_cli_in_process("codex", "list", "--project", cwd=repo, extra_environment=self.git_environment())
        self.assertEqual(orphan.returncode, 1)
        self.assertIn("project hook configuration conflicts", orphan.stderr)
        self.make_managed_layout(self.home)
        self.assertEqual(self.run_cli_in_process("codex", "enable", "default").returncode, 0)
        registry = repo / ".git/project-skillsets.json"
        registry.write_text("broken json")
        local = self.run_cli_in_process("codex", "enable", "default", "--local", cwd=repo, extra_environment=self.git_environment())
        self.assertEqual(local.returncode, 0)
        before = self.filesystem_snapshot(repo)
        for options in ((), ("--project",)):
            result = self.run_cli_in_process("codex", "list", *options, cwd=repo, extra_environment=self.git_environment())
            self.assertEqual(result.returncode, 1)
            self.assertIn("invalid project registration", result.stderr)
            self.assertEqual(result.stdout, "" if options else "[g] default\n[l] default\n")
        self.assertEqual(self.filesystem_snapshot(repo), before)

    def test_codex_project_inspection_overview_subdirectory_clones_and_no_git_scopes(self):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        self.assertEqual(self.run_cli_in_process("codex", "enable", "default").returncode, 0)
        self.assertEqual(self.run_cli_in_process("codex", "disable", "default").returncode, 0)
        repo = self.new_repository()
        self.assertEqual(self.project_operation("enable", "default", repo).returncode, 0)
        subdir = repo / "src"
        subdir.mkdir()
        self.assertEqual(self.run_cli_in_process("codex", "list", cwd=subdir, extra_environment=self.git_environment()).stdout, "[p] default\n")
        clone = self.sandbox / "independent"
        self.git(repo, "clone", "-q", str(repo), str(clone))
        self.assertEqual(self.run_cli_in_process("codex", "list", cwd=clone, extra_environment=self.git_environment()).stdout, "")
        with mock.patch("skillset.project.discover", side_effect=AssertionError("explicit scope must not discover Git")):
            for scope in ("--global", "--local"):
                result = self.run_cli_in_process("codex", "list", scope, cwd=repo, extra_environment=self.git_environment())
                self.assertEqual(result.returncode, 0, result.stderr)
        for cwd in (self.home, repo, repo / ".git"):
            result = self.run_cli_in_process("codex", "list", cwd=cwd, extra_environment=self.git_environment({"PATH": "/missing-git"}))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("[p]", result.stdout)
        self.assertEqual(self.run_cli_in_process("codex", "list", cwd=repo / ".git", extra_environment=self.git_environment()).returncode, 0)

    def test_codex_project_inspection_hook_disabled_conflicts_and_inventory_annotations(self):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        repo = self.new_repository()
        self.write_skill(self.root / "skillsets/default/skills", "alpha", "name: alpha")
        self.assertEqual(self.project_operation("enable", "default", repo).returncode, 0)
        healthy = self.run_cli_in_process("codex", "list", "--project", "-v", cwd=repo, extra_environment=self.git_environment())
        self.assertEqual(healthy.returncode, 0, healthy.stderr)
        self.assertIn("[invalid: missing description]", healthy.stdout)
        self.git(repo, "config", "--local", "hook.skillset-project.enabled", "false")
        disabled = self.run_cli_in_process("codex", "list", "--project", cwd=repo, extra_environment=self.git_environment())
        self.assertEqual(disabled.returncode, 1)
        self.assertIn("project hook is disabled", disabled.stderr)
        overview = self.run_cli_in_process("codex", "list", cwd=repo, extra_environment=self.git_environment())
        self.assertEqual(overview.returncode, 0, overview.stderr)
        self.assertEqual(overview.stdout, "[p] default\n")
        self.git(repo, "config", "--local", "hook.skillset-project.command", "external command")
        conflict = self.run_cli_in_process("codex", "list", "--project", cwd=repo, extra_environment=self.git_environment())
        self.assertEqual(conflict.returncode, 1)
        self.assertIn("project hook configuration conflicts", conflict.stderr)

    def test_codex_project_inspection_scope_usage_and_tty_rendering(self):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        self.make_set(self.root, "personal")
        repo = self.new_repository()
        self.assertEqual(self.run_cli_in_process("codex", "enable", "default").returncode, 0)
        self.assertEqual(self.project_operation("enable", "default", repo).returncode, 0)
        self.assertEqual(self.run_cli_in_process("codex", "enable", "personal", "--local", cwd=repo).returncode, 0)
        before = (self.filesystem_snapshot(self.home), self.filesystem_snapshot(repo))
        for scope in ("--global", "--local", "-g", "-l"):
            result = self.run_cli_in_process("codex", "list", "--project", scope, cwd=repo, extra_environment=self.git_environment())
            self.assertEqual(result.returncode, 2)
        self.assertEqual((self.filesystem_snapshot(self.home), self.filesystem_snapshot(repo)), before)
        help_result = self.run_cli_in_process("codex", "list", "--help")
        self.assertIn("--project", help_result.stdout)
        tty_environment = self.git_environment()
        tty_environment.pop("NO_COLOR", None)
        tty_environment["TERM"] = "xterm-256color"
        for marker in ("[p]", "[p-]"):
            if marker == "[p-]":
                self.assertEqual(self.run_cli_in_process("codex", "disable", "default", "--local", cwd=repo).returncode, 0)
            for verbose in (False, True):
                result = self.run_cli_tty("codex", "list", *(["-v"] if verbose else []), cwd=repo, terminal_columns=23, extra_environment=tty_environment)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("\x1b[36m[g]\x1b[0m", result.stdout)
                self.assertIn("\x1b[32m[l]\x1b[0m personal", result.stdout)
                self.assertIn(f"\x1b[38;5;208m{marker}\x1b[0m default", result.stdout)
                self.assertNotIn("*", result.stdout)
                if verbose:
                    lines = re.sub(r"\x1b\[[0-9;]*m", "", result.stdout).splitlines()
                    self.assertLessEqual(len(lines[1]), 23)

    def test_codex_project_inspection_overview_keeps_present_invalid_registered_sources(self):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        self.make_set(self.root, "personal")
        repo = self.new_repository()
        self.assertEqual(self.run_cli_in_process("codex", "enable", "default").returncode, 0)
        for name in ("default", "personal"):
            self.assertEqual(self.project_operation("enable", name, repo).returncode, 0)
        source = self.root / "skillsets/personal"
        for invalid in ("missing-lock", "invalid-lock", "missing-skills"):
            with self.subTest(invalid=invalid):
                if invalid == "missing-lock":
                    (source / ".skill-lock.json").unlink()
                elif invalid == "invalid-lock":
                    (source / ".skill-lock.json").write_text("not JSON")
                else:
                    shutil.rmtree(source / "skills")
                before = (self.filesystem_snapshot(self.home), self.filesystem_snapshot(repo))
                for verbose in (False, True):
                    result = self.run_cli_in_process("codex", "list", *(["-v"] if verbose else []),
                                                     cwd=repo, extra_environment=self.git_environment())
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertIn("[p] default", result.stdout)
                    self.assertIn("[p] personal", result.stdout)
                    self.assertEqual(result.stdout.count("[invalid:"), 1)
                    self.assertLess(result.stdout.index("[p] default"), result.stdout.index("[p] personal"))
                    self.assertNotIn("[g]", result.stdout)
                    self.assertNotIn("[l]", result.stdout)
                    self.assertIn(str(source), result.stderr)
                    if verbose:
                        self.assertIn("SKILLS", result.stdout)
                for scope in ("--global", "--local"):
                    refused = self.run_cli_in_process("codex", "list", scope, cwd=repo,
                                                      extra_environment=self.git_environment())
                    self.assertEqual(refused.returncode, 1, refused.stderr)
                    self.assertEqual(refused.stdout, "")
                self.assertEqual((self.filesystem_snapshot(self.home), self.filesystem_snapshot(repo)), before)
                shutil.rmtree(source)
                self.make_set(self.root, "personal")
        for name in ("personal", "default"):
            self.assertEqual(self.project_operation("disable", name, repo).returncode, 0)
        (source / ".skill-lock.json").unlink()
        before = (self.filesystem_snapshot(self.home), self.filesystem_snapshot(repo))
        for verbose in (False, True):
            refused = self.run_cli_in_process("codex", "list", *(["-v"] if verbose else []),
                                              cwd=repo, extra_environment=self.git_environment())
            self.assertEqual(refused.returncode, 1, refused.stderr)
            self.assertEqual(refused.stdout, "")
            self.assertIn(str(source), refused.stderr)
        self.assertEqual((self.filesystem_snapshot(self.home), self.filesystem_snapshot(repo)), before)

    def test_codex_project_inspection_removed_inactive_source_overview_and_unavailable_root(self):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        self.make_set(self.root, "a-removed")
        repo = self.new_repository()
        self.assertEqual(self.project_operation("enable", "default", repo).returncode, 0)
        self.assertEqual(self.project_operation("enable", "a-removed", repo).returncode, 0)
        self.assertFalse((self.root / ".skillset.lock").exists())
        shutil.rmtree(self.root / "skillsets/a-removed")
        before = (self.filesystem_snapshot(self.home), self.filesystem_snapshot(repo))
        for verbose in (False, True):
            result = self.run_cli_in_process("codex", "list", *(["-v"] if verbose else []), cwd=repo, extra_environment=self.git_environment())
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("[p] a-removed", result.stdout)
            self.assertIn("[invalid:", result.stdout)
            self.assertLess(result.stdout.index("[p] a-removed"), result.stdout.index("[p] default"))
        self.assertEqual((self.filesystem_snapshot(self.home), self.filesystem_snapshot(repo)), before)
        shutil.rmtree(self.root)
        before = (self.filesystem_snapshot(self.home), self.filesystem_snapshot(repo))
        result = self.run_cli_in_process("codex", "list", "--project", cwd=repo, extra_environment=self.git_environment())
        self.assertEqual(result.returncode, 1)
        self.assertIn("a-removed [invalid:", result.stdout)
        self.assertIn("default [invalid:", result.stdout)
        self.assertNotIn("project link is missing", result.stderr)
        self.assertEqual((self.filesystem_snapshot(self.home), self.filesystem_snapshot(repo)), before)
        self.assertEqual(self.project_operation("disable", "a-removed", repo).returncode, 0)
        self.assertEqual(self.project_operation("disable", "default", repo).returncode, 0)
        self.assertFalse(self.root.exists())

    def test_codex_project_inspection_unreadable_registration_and_safe_paths(self):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        repo = self.new_repository("repo with\nnewline")
        self.assertEqual(self.project_operation("enable", "default", repo).returncode, 0)
        registry = repo / ".git/project-skillsets.json"
        read_text = Path.read_text
        def refuse_registration(path, *args, **kwargs):
            if path == registry:
                raise PermissionError("registration is unreadable")
            return read_text(path, *args, **kwargs)
        before = (self.filesystem_snapshot(self.home), self.filesystem_snapshot(repo))
        with mock.patch.object(Path, "read_text", refuse_registration):
            for options in ((), ("--project",)):
                result = self.run_cli_in_process("codex", "list", *options, cwd=repo, extra_environment=self.git_environment())
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("invalid project registration", result.stderr)
                self.assertIn("registration is unreadable", result.stderr)
                self.assertIn("repo with\\x0anewline", result.stderr)
                self.assertEqual(result.stdout, "" if options else "[l] default\n")
        self.assertEqual((self.filesystem_snapshot(self.home), self.filesystem_snapshot(repo)), before)
        (repo / ".codex/skills/default").unlink()
        before = (self.filesystem_snapshot(self.home), self.filesystem_snapshot(repo))
        result = self.run_cli_in_process("codex", "list", "--project", cwd=repo, extra_environment=self.git_environment())
        self.assertEqual(result.returncode, 1)
        self.assertIn("repo with\\x0anewline", result.stderr)
        self.assertNotIn("repo with\nnewline", result.stderr)
        self.assertEqual((self.filesystem_snapshot(self.home), self.filesystem_snapshot(repo)), before)

    def test_codex_project_inspection_discovery_preserves_relative_git_environment(self):
        self.require_native_hooks()
        from skillset.project import discover

        repo = self.new_repository()
        sibling = self.sandbox / "linked"
        self.git(repo, "worktree", "add", "--detach", str(sibling))
        subdir = repo / "src"
        subdir.mkdir()
        environment = self.git_environment({"GIT_DIR": "../.git", "GIT_WORK_TREE": ".."})
        with mock.patch.dict(os.environ, environment, clear=True):
            context = discover(subdir)
        self.assertEqual(context.current_root, repo)
        self.assertEqual(context.worktrees, tuple(sorted((repo, sibling))))

    def test_codex_project_inspection_relative_git_environment_reads_healthy_and_disabled_hooks(self):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        repo = self.new_repository()
        sibling = self.sandbox / "linked"
        self.git(repo, "worktree", "add", "--detach", str(sibling))
        self.assertEqual(self.project_operation("enable", "default", repo).returncode, 0)
        subdir = repo / "src"
        subdir.mkdir()
        environment = self.git_environment({"GIT_DIR": "../.git", "GIT_WORK_TREE": ".."})
        before = (self.filesystem_snapshot(self.home), self.filesystem_snapshot(repo), self.filesystem_snapshot(sibling))
        normal = self.run_cli_in_process("codex", "list", "--project", cwd=subdir, extra_environment=self.git_environment())
        self.assertEqual((normal.returncode, normal.stdout, normal.stderr), (0, "default\n", ""))
        healthy = self.run_cli_in_process("codex", "list", "--project", cwd=subdir, extra_environment=environment)
        self.assertEqual((healthy.returncode, healthy.stdout, healthy.stderr), (0, "default\n", ""))
        self.assertEqual((self.filesystem_snapshot(self.home), self.filesystem_snapshot(repo), self.filesystem_snapshot(sibling)), before)
        disabled_environment = dict(environment, GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="hook.skillset-project.enabled", GIT_CONFIG_VALUE_0="false")
        disabled = self.run_cli_in_process("codex", "list", "--project", cwd=subdir, extra_environment=disabled_environment)
        self.assertEqual(disabled.returncode, 1)
        self.assertEqual(disabled.stdout, "default\n")
        self.assertIn("project hook is disabled", disabled.stderr)
        self.assertNotIn(str(sibling), disabled.stderr)
        self.assertEqual((self.filesystem_snapshot(self.home), self.filesystem_snapshot(repo), self.filesystem_snapshot(sibling)), before)

    def test_codex_project_inspection_hook_read_failure_keeps_rows_and_other_diagnostics(self):
        self.require_native_hooks()
        from skillset import project

        self.make_managed_layout(self.home)
        repo = self.new_repository()
        sibling = self.sandbox / "linked"
        self.git(repo, "worktree", "add", "--detach", str(sibling))
        self.assertEqual(self.project_operation("enable", "default", repo).returncode, 0)
        for worktree in (repo, sibling):
            (worktree / ".codex/skills/default").unlink()
        original_git = project._git
        for invalid_source in (False, True):
            if invalid_source:
                (self.root / "skillsets/default/.skill-lock.json").unlink()
            for hook_only in (False, True):
                with self.subTest(invalid_source=invalid_source, hook_only=hook_only):
                    environment_reads = 0
                    def fail_health_read(cwd, *arguments, **kwargs):
                        nonlocal environment_reads
                        if arguments == ("rev-parse", "--local-env-vars"):
                            environment_reads += 1
                            if not hook_only or environment_reads == 2:
                                raise OperationalError("ordinary Git read failed")
                        return original_git(cwd, *arguments, **kwargs)
                    before = (self.filesystem_snapshot(self.home), self.filesystem_snapshot(repo), self.filesystem_snapshot(sibling))
                    with mock.patch.object(project, "_git", fail_health_read):
                        result = self.run_cli_in_process("codex", "list", "--project", cwd=repo, extra_environment=self.git_environment())
                    self.assertEqual(result.returncode, 1)
                    if invalid_source:
                        self.assertIn("default [invalid:", result.stdout)
                        self.assertIn("invalid project source", result.stderr)
                    else:
                        self.assertEqual(result.stdout, "default\n")
                    self.assertIn("ordinary Git read failed", result.stderr)
                    self.assertIn("cannot inspect project hook", result.stderr)
                    self.assertIn("project link is missing", result.stderr)
                    if hook_only:
                        self.assertIn(str(sibling / ".codex/skills/default"), result.stderr)
                    self.assertEqual((self.filesystem_snapshot(self.home), self.filesystem_snapshot(repo), self.filesystem_snapshot(sibling)), before)

    def test_codex_project_operation_relative_git_environment_enable_and_disable_from_subdirectory(self):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        repo = self.new_repository()
        sibling = self.sandbox / "linked"
        self.git(repo, "worktree", "add", "--detach", str(sibling))
        subdir = repo / "src"
        subdir.mkdir()
        environment = self.git_environment({"GIT_DIR": "../.git", "GIT_WORK_TREE": ".."})
        enabled = self.run_cli_in_process("codex", "enable", "default", "--project", cwd=subdir, extra_environment=environment)
        self.assertEqual(enabled.returncode, 0, enabled.stderr)
        self.assertEqual(enabled.stdout, "")
        disabled_environment = dict(environment, GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="hook.skillset-project.enabled", GIT_CONFIG_VALUE_0="false")
        before = (self.filesystem_snapshot(self.home), self.filesystem_snapshot(repo), self.filesystem_snapshot(sibling))
        refused = self.run_cli_in_process("codex", "enable", "default", "--project", cwd=subdir, extra_environment=disabled_environment)
        self.assertEqual(refused.returncode, 1)
        self.assertIn("project hook is disabled", refused.stderr)
        self.assertEqual((self.filesystem_snapshot(self.home), self.filesystem_snapshot(repo), self.filesystem_snapshot(sibling)), before)
        self.assertFalse((subdir / ".codex").exists())
        for worktree in (repo, sibling):
            self.assertTrue((worktree / ".codex/skills/default").is_symlink())
        healthy = self.run_cli_in_process("codex", "list", "--project", cwd=subdir, extra_environment=environment)
        self.assertEqual((healthy.returncode, healthy.stdout, healthy.stderr), (0, "default\n", ""))
        disabled = self.run_cli_in_process("codex", "disable", "default", "--project", cwd=subdir, extra_environment=environment)
        self.assertEqual(disabled.returncode, 0, disabled.stderr)
        self.assertEqual(disabled.stdout, "")
        for worktree in (repo, sibling):
            self.assertFalse(os.path.lexists(worktree / ".codex/skills/default"))
        self.assertFalse((repo / ".git/project-skillsets.json").exists())
        self.assertEqual(self.git(repo, "config", "--get-regexp", "^hook\\.skillset-project\\.", check=False).returncode, 1)

    def test_codex_project_operation_enable_from_subdirectory_and_disable_matching_links(self):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        repo = self.new_repository()
        sibling = self.sandbox / "linked"
        self.git(repo, "worktree", "add", "--detach", str(sibling))
        subdir = repo / "src"
        subdir.mkdir()
        local = self.run_cli_in_process("codex", "enable", "default", "--local", cwd=repo)
        self.assertEqual(local.returncode, 0, local.stderr)
        enabled = self.project_operation("enable", "default", subdir)
        self.assertEqual(enabled.returncode, 0, enabled.stderr)
        self.assertEqual(enabled.stdout, "")
        for checkout in (repo, sibling):
            self.assertTrue((checkout / ".codex/skills/default").is_symlink())
        self.assertFalse((subdir / ".codex").exists())
        disabled = self.project_operation("disable", "default", sibling)
        self.assertEqual(disabled.returncode, 0, disabled.stderr)
        self.assertEqual(disabled.stdout, "")
        for checkout in (repo, sibling):
            self.assertFalse(os.path.lexists(checkout / ".codex/skills/default"))
            self.assertTrue((checkout / ".codex/skills").is_dir())
        common = Path(self.git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip())
        self.assertFalse((common / "project-skillsets.json").exists())

    def test_codex_project_operation_collision_in_last_worktree_prevents_all_mutation(self):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        self.make_set(self.root, "personal")
        for registered in (False, True):
            with self.subTest(registered=registered):
                repo = self.new_repository(f"a-repo-{registered}")
                sibling = self.sandbox / f"z-linked-{registered}"
                self.git(repo, "worktree", "add", "--detach", str(sibling))
                if registered:
                    result = self.project_operation("enable", "default", repo)
                    self.assertEqual(result.returncode, 0, result.stderr)
                (sibling / ".codex/skills").mkdir(parents=True, exist_ok=True)
                collision = sibling / ".codex/skills/personal"
                collision.write_text("operator data")
                config = (repo / ".git/config").read_bytes()
                registry = repo / ".git/project-skillsets.json"
                before = registry.read_bytes() if registered else None
                result = self.project_operation("enable", "personal", repo)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(str(collision), result.stderr)
                self.assertEqual((repo / ".git/config").read_bytes(), config)
                self.assertEqual(collision.read_text(), "operator data")
                self.assertFalse(os.path.lexists(repo / ".codex/skills/personal"))
                if registered:
                    self.assertEqual(registry.read_bytes(), before)
                else:
                    self.assertFalse(registry.exists())
                    self.assertFalse((repo / ".codex").exists())

    def test_codex_project_operation_multiple_names_repair_and_external_conflict(self):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        self.make_set(self.root, "personal")
        repo = self.new_repository()
        sibling = self.sandbox / "linked"
        self.git(repo, "worktree", "add", "--detach", str(sibling))
        for name in ("personal", "default"):
            result = self.project_operation("enable", name, repo)
            self.assertEqual(result.returncode, 0, result.stderr)
        registry = repo / ".git/project-skillsets.json"
        self.assertEqual(json.loads(registry.read_text()), {"version": 1, "names": ["default", "personal"]})
        (sibling / ".codex/skills/personal").unlink()
        self.git(repo, "config", "--local", "--unset-all", "hook.skillset-project.event")
        result = self.project_operation("enable", "default", sibling)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((sibling / ".codex/skills/personal").is_symlink())
        self.assertEqual(self.git(repo, "config", "--local", "--get", "hook.skillset-project.event").stdout, "post-checkout\n")
        self.git(repo, "config", "--local", "hook.skillset-project.command", "operator command")
        before = registry.read_bytes()
        config = (repo / ".git/config").read_bytes()
        for operation in ("enable", "disable"):
            result = self.project_operation(operation, "default", repo)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn("configuration conflicts", result.stderr)
            self.assertEqual(registry.read_bytes(), before)
            self.assertEqual((repo / ".git/config").read_bytes(), config)
            self.assertTrue((repo / ".codex/skills/default").is_symlink())

    def test_codex_project_operation_invalid_git_source_and_config_are_noncreating(self):
        self.require_native_hooks()
        repo = self.new_repository()
        for cwd in (self.home, repo):
            result = self.project_operation("enable", "default", cwd)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertFalse(self.root.exists())
            self.assertFalse((cwd / ".codex").exists())
            self.assertFalse((repo / ".git/project-skillsets.json").exists())
        self.make_managed_layout(self.home)
        result = self.project_operation("enable", "absent", repo)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertFalse((self.root / ".skillset.lock").exists())
        self.git(repo, "config", "--local", "hook.skillset-project.command", "external")
        config = (repo / ".git/config").read_bytes()
        result = self.project_operation("enable", "default", repo)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual((repo / ".git/config").read_bytes(), config)
        self.assertFalse((self.root / ".skillset.lock").exists())
        self.assertFalse((repo / ".codex").exists())

    def test_codex_project_operation_missing_or_foreign_worktree_refuses_enable_and_disable(self):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        self.make_set(self.root, "personal")
        for foreign in (False, True):
            with self.subTest(foreign=foreign):
                repo = self.new_repository(f"repo-{foreign}")
                sibling = self.sandbox / f"linked-{foreign}"
                self.git(repo, "worktree", "add", "--detach", str(sibling))
                self.assertEqual(self.project_operation("enable", "default", repo).returncode, 0)
                shutil.rmtree(sibling)
                if foreign:
                    self.new_repository(sibling.name)
                registry = repo / ".git/project-skillsets.json"
                before = registry.read_bytes()
                config = (repo / ".git/config").read_bytes()
                for operation, name in (("enable", "personal"), ("disable", "default")):
                    result = self.project_operation(operation, name, repo)
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertIn("cannot inspect registered worktree", result.stderr)
                    self.assertIn(str(sibling), result.stderr)
                    self.assertEqual(registry.read_bytes(), before)
                    self.assertEqual((repo / ".git/config").read_bytes(), config)
                self.assertTrue((repo / ".codex/skills/default").is_symlink())
                self.assertFalse(os.path.lexists(repo / ".codex/skills/personal"))

    def test_codex_project_operation_bare_linked_repo_and_independent_clone(self):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        source = self.new_repository()
        bare = self.sandbox / "bare.git"
        self.git(source, "clone", "--bare", str(source), str(bare))
        sibling = self.sandbox / "linked"
        self.git(bare, "worktree", "add", "--detach", str(sibling))
        clone = self.sandbox / "clone"
        self.git(source, "clone", str(source), str(clone))
        refused = self.project_operation("enable", "default", bare)
        self.assertEqual(refused.returncode, 1, refused.stderr)
        result = self.project_operation("enable", "default", sibling)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((sibling / ".codex/skills/default").is_symlink())
        self.assertFalse((bare / ".codex").exists())
        for unrelated in (source, clone):
            self.assertFalse((unrelated / ".codex").exists())
            self.assertFalse((unrelated / ".git/project-skillsets.json").exists())
        result = self.project_operation("disable", "default", sibling)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((bare / "project-skillsets.json").exists())

    def test_codex_project_operation_disable_without_runtime_preserves_unrelated_and_nested_local(self):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        repo = self.new_repository()
        sibling = self.sandbox / "linked"
        self.git(repo, "worktree", "add", "--detach", str(sibling))
        nested = repo / "src"
        nested.mkdir()
        self.assertEqual(self.run_cli_in_process("codex", "enable", "default", "--local", cwd=nested).returncode, 0)
        self.assertEqual(self.project_operation("enable", "default", repo).returncode, 0)
        link = sibling / ".codex/skills/default"
        link.unlink()
        link.symlink_to("relative/operator-owned")
        shutil.rmtree(self.root)
        result = self.project_operation("disable", "default", nested)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.root.exists())
        self.assertFalse(os.path.lexists(repo / ".codex/skills/default"))
        self.assertEqual(os.readlink(link), "relative/operator-owned")
        self.assertTrue((nested / ".codex/skills/default").is_symlink())
        self.assertFalse((repo / ".git/project-skillsets.json").exists())

    def test_codex_project_operation_absent_name_cannot_remove_local_link(self):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        repo = self.new_repository()
        self.assertEqual(self.run_cli_in_process("codex", "enable", "default", "--local", cwd=repo).returncode, 0)
        result = self.project_operation("disable", "default", repo)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("skillset is not project-enabled", result.stderr)
        self.assertTrue((repo / ".codex/skills/default").is_symlink())

    def test_codex_project_operation_scope_conflicts_are_usage_errors_before_mutation(self):
        self.make_managed_layout(self.home)
        repo = self.new_repository()
        config = (repo / ".git/config").read_bytes()
        for operation in ("enable", "disable"):
            for flag in ("-g", "--global", "-l", "--local"):
                with self.subTest(operation=operation, flag=flag):
                    result = self.project_operation(operation, "default", repo, flag)
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertIn("not allowed with argument", result.stderr)
                    self.assertEqual((repo / ".git/config").read_bytes(), config)
                    self.assertFalse((self.root / ".skillset.lock").exists())
                    self.assertFalse((repo / ".codex").exists())
                    self.assertFalse((repo / ".git/project-skillsets.json").exists())

    def test_codex_project_operation_preserves_ignore_hooks_and_runtime_metadata(self):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        repo = self.new_repository()
        paths = (repo / ".git/info/exclude", repo / ".git/hooks/post-checkout",
                 self.root / "skillsets/default/.skill-lock.json")
        paths[1].write_text("#!/bin/sh\nexit 0\n")
        paths[1].chmod(0o755)
        (repo / ".gitignore").write_text("operator-ignore\n")
        hooks = repo / "custom-hooks"
        hooks.mkdir()
        self.git(repo, "config", "--local", "core.hooksPath", str(hooks))
        before = {path: path.read_bytes() for path in (*paths, repo / ".gitignore")}
        for operation in ("enable", "disable"):
            result = self.project_operation(operation, "default", repo)
            self.assertEqual(result.returncode, 0, result.stderr)
            for path, contents in before.items():
                self.assertEqual(path.read_bytes(), contents)
            self.assertEqual(self.git(repo, "config", "--local", "--get", "core.hooksPath").stdout.strip(), str(hooks))

    def test_codex_project_operation_preflights_registered_sources_and_containers(self):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        self.make_set(self.root, "personal")
        repo = self.new_repository()
        sibling = self.sandbox / "z-linked"
        self.git(repo, "worktree", "add", "--detach", str(sibling))
        self.assertEqual(self.project_operation("enable", "personal", repo).returncode, 0)
        registry = repo / ".git/project-skillsets.json"
        before = registry.read_bytes()
        shutil.rmtree(self.root / "skillsets/personal")
        result = self.project_operation("enable", "default", repo)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(registry.read_bytes(), before)
        self.assertFalse(os.path.lexists(repo / ".codex/skills/default"))
        # Removal is independent of sources, but refuses invalid containers
        # across the inventory before removing keys or an earlier link.
        shutil.rmtree(sibling / ".codex")
        (sibling / ".codex").write_text("operator container")
        config = (repo / ".git/config").read_bytes()
        result = self.project_operation("disable", "personal", repo)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("real directory", result.stderr)
        self.assertTrue((repo / ".codex/skills/personal").is_symlink())
        self.assertEqual(registry.read_bytes(), before)
        self.assertEqual((repo / ".git/config").read_bytes(), config)

    def test_codex_project_operation_registration_replace_failure_has_no_config_or_links(self):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        repo = self.new_repository()
        before = (repo / ".git/config").read_bytes()
        with mock.patch("skillset.project.os.replace", side_effect=OSError("replace denied")):
            result = self.project_operation("enable", "default", repo)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("replace denied", result.stderr)
        self.assertFalse((repo / ".git/project-skillsets.json").exists())
        self.assertEqual(list((repo / ".git").glob(".project-skillsets.json.*")), [])
        self.assertEqual((repo / ".git/config").read_bytes(), before)
        self.assertFalse((repo / ".codex").exists())
        retry = self.project_operation("enable", "default", repo)
        self.assertEqual(retry.returncode, 0, retry.stderr)

    def test_codex_project_operation_config_failure_retains_intent_and_repairs_in_order(self):
        self.require_native_hooks()
        from skillset import project

        self.make_managed_layout(self.home)
        original_git = project._git
        for failed_key in ("command", "event"):
            with self.subTest(failed_key=failed_key):
                repo = self.new_repository(failed_key)

                def fail_setting(cwd, *arguments, **kwargs):
                    if arguments[:3] == ("config", "--local", "hook.skillset-project." + failed_key):
                        raise OperationalError("config write denied")
                    return original_git(cwd, *arguments, **kwargs)

                with mock.patch("skillset.project._git", side_effect=fail_setting):
                    result = self.project_operation("enable", "default", repo)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("config write denied", result.stderr)
                self.assertEqual(json.loads((repo / ".git/project-skillsets.json").read_text()), {"version": 1, "names": ["default"]})
                self.assertFalse((repo / ".codex").exists())
                command = self.git(repo, "config", "--local", "--get", "hook.skillset-project.command", check=False)
                self.assertEqual(command.returncode, 1 if failed_key == "command" else 0)
                self.assertEqual(self.git(repo, "config", "--local", "--get", "hook.skillset-project.event", check=False).returncode, 1)
                retry = self.project_operation("enable", "default", repo)
                self.assertEqual(retry.returncode, 0, retry.stderr)
                self.assertTrue((repo / ".codex/skills/default").is_symlink())

    def test_codex_project_operation_link_failures_report_every_path_and_repair_all_names(self):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        self.make_set(self.root, "personal")
        repo = self.new_repository("a-repo")
        sibling = self.sandbox / "z-linked"
        self.git(repo, "worktree", "add", "--detach", str(sibling))
        self.assertEqual(self.project_operation("enable", "personal", repo).returncode, 0)
        original_symlink = os.symlink

        def fail_default(target, link, *args, **kwargs):
            if Path(link).name == "default":
                raise OSError("link denied\n\x1b[31m")
            return original_symlink(target, link, *args, **kwargs)

        with mock.patch("skillset.codex.os.symlink", side_effect=fail_default):
            result = self.project_operation("enable", "default", repo)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertNotIn("\x1b", result.stderr)
        self.assertEqual(len(result.stderr.splitlines()), 2)
        for worktree in (repo, sibling):
            self.assertIn(str(worktree / ".codex/skills/default"), result.stderr)
            self.assertTrue((worktree / ".codex/skills/personal").is_symlink())
            self.assertFalse(os.path.lexists(worktree / ".codex/skills/default"))
        self.assertTrue(all(line.startswith("skillset: ") for line in result.stderr.splitlines()))
        self.assertEqual(json.loads((repo / ".git/project-skillsets.json").read_text()), {"version": 1, "names": ["default", "personal"]})
        retry = self.project_operation("enable", "default", sibling)
        self.assertEqual(retry.returncode, 0, retry.stderr)
        for worktree in (repo, sibling):
            self.assertTrue((worktree / ".codex/skills/default").is_symlink())

    def test_codex_project_operation_readlink_failure_retains_registration_and_retries(self):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        self.make_set(self.root, "personal")
        original_readlink = os.readlink
        for multiple in (False, True):
            with self.subTest(multiple=multiple):
                repo = self.new_repository("a-readlink-" + str(multiple))
                siblings = tuple(self.sandbox / (prefix + "-readlink-" + str(multiple)) for prefix in ("b", "z"))
                for sibling in siblings:
                    self.git(repo, "worktree", "add", "--detach", str(sibling))
                names = ("default", "personal") if multiple else ("default",)
                for name in names:
                    self.assertEqual(self.project_operation("enable", name, repo).returncode, 0)
                registry = repo / ".git/project-skillsets.json"
                registration = registry.read_bytes()
                config = (repo / ".git/config").read_bytes()
                failed = siblings[0] / ".codex/skills/default"
                def refuse_readlink(path, *args, **kwargs):
                    if Path(path) == failed:
                        raise PermissionError("link inspection denied")
                    return original_readlink(path, *args, **kwargs)
                with mock.patch("os.readlink", side_effect=refuse_readlink):
                    result = self.project_operation("disable", "default", repo)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(str(failed), result.stderr)
                self.assertIn("link inspection denied", result.stderr)
                self.assertEqual(registry.read_bytes(), registration)
                self.assertTrue(failed.is_symlink())
                for worktree in (repo, siblings[1]):
                    self.assertFalse(os.path.lexists(worktree / ".codex/skills/default"))
                if multiple:
                    self.assertEqual((repo / ".git/config").read_bytes(), config)
                    for worktree in (repo, *siblings):
                        self.assertTrue((worktree / ".codex/skills/personal").is_symlink())
                else:
                    self.assertEqual(self.git(repo, "config", "--get", "hook.skillset-project.event", check=False).returncode, 1)
                retry = self.project_operation("disable", "default", repo)
                self.assertEqual(retry.returncode, 0, retry.stderr)
                for worktree in (repo, *siblings):
                    self.assertFalse(os.path.lexists(worktree / ".codex/skills/default"))
                if multiple:
                    self.assertEqual(json.loads(registry.read_text())["names"], ["personal"])
                else:
                    self.assertFalse(registry.exists())

    def test_codex_project_operation_container_inspection_failure_is_not_absence(self):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        self.make_set(self.root, "personal")
        original_lstat = Path.lstat
        for multiple in (False, True):
            for container, error in ((".codex", PermissionError("container access denied")),
                                     (".codex/skills", OSError("container read failed"))):
                with self.subTest(multiple=multiple, container=container):
                    repo = self.new_repository("container-" + str(multiple) + "-" + container.replace("/", "-"))
                    for name in (("default", "personal") if multiple else ("default",)):
                        self.assertEqual(self.project_operation("enable", name, repo).returncode, 0)
                    failed = repo / container
                    before = (self.filesystem_snapshot(self.home), self.filesystem_snapshot(repo))
                    def refuse_lstat(path, *args, **kwargs):
                        if Path(path) == failed:
                            raise error
                        return original_lstat(path, *args, **kwargs)
                    with mock.patch.object(Path, "lstat", autospec=True, side_effect=refuse_lstat):
                        result = self.project_operation("disable", "default", repo)
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertIn(str(failed), result.stderr)
                    self.assertIn(str(error), result.stderr)
                    self.assertEqual((self.filesystem_snapshot(self.home), self.filesystem_snapshot(repo)), before)
                    retry = self.project_operation("disable", "default", repo)
                    self.assertEqual(retry.returncode, 0, retry.stderr)
                    self.assertFalse(os.path.lexists(repo / ".codex/skills/default"))

    def test_codex_projection_removal_inspection_error_continues_other_names(self):
        self.require_native_hooks()
        from skillset import codex
        self.make_managed_layout(self.home)
        self.make_set(self.root, "personal")
        repo = self.new_repository()
        for name in ("default", "personal"):
            self.assertEqual(self.project_operation("enable", name, repo).returncode, 0)
        failed = repo / ".codex/skills/default"
        original_readlink = os.readlink
        def refuse_readlink(path, *args, **kwargs):
            if Path(path) == failed:
                raise OSError("link read failed")
            return original_readlink(path, *args, **kwargs)
        with mock.patch("os.readlink", side_effect=refuse_readlink):
            errors = codex.reconcile_at(self.root, ("default", "personal"), repo, removing=True)
        self.assertEqual(len(errors), 1)
        self.assertIn(str(failed), errors[0])
        self.assertIn("link read failed", errors[0])
        self.assertTrue(failed.is_symlink())
        self.assertFalse(os.path.lexists(repo / ".codex/skills/personal"))
        self.assertEqual(codex.reconcile_at(self.root, ("default", "personal"), repo, removing=True), ())
        self.assertFalse(os.path.lexists(failed))

    def test_codex_project_operation_last_name_unlink_failure_retains_registration_with_hook_absent(self):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        repo = self.new_repository("a-repo")
        sibling = self.sandbox / "z-linked"
        self.git(repo, "worktree", "add", "--detach", str(sibling))
        self.assertEqual(self.project_operation("enable", "default", repo).returncode, 0)
        registry = repo / ".git/project-skillsets.json"
        before = registry.read_bytes()
        original_unlink = Path.unlink

        def fail_link(path, *args, **kwargs):
            if path == sibling / ".codex/skills/default":
                raise OSError("unlink denied")
            return original_unlink(path, *args, **kwargs)

        with mock.patch.object(Path, "unlink", fail_link):
            result = self.project_operation("disable", "default", repo)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(str(sibling / ".codex/skills/default"), result.stderr)
        self.assertEqual(registry.read_bytes(), before)
        self.assertFalse(os.path.lexists(repo / ".codex/skills/default"))
        self.assertTrue((sibling / ".codex/skills/default").is_symlink())
        for key in ("event", "command"):
            self.assertEqual(self.git(repo, "config", "--local", "--get", "hook.skillset-project." + key, check=False).returncode, 1)
        # Both supported recovery choices operate on the retained intent.
        repaired = self.project_operation("enable", "default", repo)
        self.assertEqual(repaired.returncode, 0, repaired.stderr)
        self.assertTrue((repo / ".codex/skills/default").is_symlink())
        with mock.patch.object(Path, "unlink", fail_link):
            result = self.project_operation("disable", "default", repo)
        self.assertEqual(result.returncode, 1, result.stderr)
        retry = self.project_operation("disable", "default", sibling)
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertFalse(registry.exists())
        self.assertFalse(os.path.lexists(sibling / ".codex/skills/default"))

    def test_codex_project_operation_unlink_failures_continue_with_another_name_and_checkout_recreates(self):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        self.make_set(self.root, "personal")
        repo = self.new_repository("a-repo")
        second = self.sandbox / "b-linked"
        third = self.sandbox / "z-linked"
        for worktree in (second, third):
            self.git(repo, "worktree", "add", "--detach", str(worktree))
        for name in ("default", "personal"):
            self.assertEqual(self.project_operation("enable", name, repo).returncode, 0)
        registry = repo / ".git/project-skillsets.json"
        before = registry.read_bytes()
        config = (repo / ".git/config").read_bytes()
        original_unlink = Path.unlink

        def fail_link(path, *args, **kwargs):
            if path in (second / ".codex/skills/default", third / ".codex/skills/default"):
                raise OSError("unlink denied")
            return original_unlink(path, *args, **kwargs)

        with mock.patch.object(Path, "unlink", fail_link):
            result = self.project_operation("disable", "default", repo)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(len(result.stderr.splitlines()), 2)
        for worktree in (second, third):
            self.assertIn(str(worktree / ".codex/skills/default"), result.stderr)
        self.assertFalse(os.path.lexists(repo / ".codex/skills/default"))
        self.assertEqual(registry.read_bytes(), before)
        self.assertEqual((repo / ".git/config").read_bytes(), config)
        self.git(repo, "checkout", "--detach", "HEAD")
        self.assertTrue((repo / ".codex/skills/default").is_symlink())
        retry = self.project_operation("disable", "default", repo)
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertEqual(json.loads(registry.read_text()), {"version": 1, "names": ["personal"]})
        for worktree in (repo, second, third):
            self.assertFalse(os.path.lexists(worktree / ".codex/skills/default"))
            self.assertTrue((worktree / ".codex/skills/personal").is_symlink())

    def test_codex_project_operation_final_registration_removal_failure_is_recoverable(self):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        repo = self.new_repository()
        self.assertEqual(self.project_operation("enable", "default", repo).returncode, 0)
        registry = repo / ".git/project-skillsets.json"
        before = registry.read_bytes()
        original_unlink = Path.unlink

        def fail_registry(path, *args, **kwargs):
            if path == registry:
                raise OSError("registration removal denied")
            return original_unlink(path, *args, **kwargs)

        with mock.patch.object(Path, "unlink", fail_registry):
            result = self.project_operation("disable", "default", repo)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("registration removal denied", result.stderr)
        self.assertEqual(registry.read_bytes(), before)
        self.assertFalse(os.path.lexists(repo / ".codex/skills/default"))
        self.assertEqual(self.git(repo, "config", "--local", "--get", "hook.skillset-project.event", check=False).returncode, 1)
        retry = self.project_operation("disable", "default", repo)
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertFalse(registry.exists())

    def test_codex_project_operation_hook_removal_stops_invocation_before_link_cleanup(self):
        self.require_native_hooks()
        from skillset import project

        self.make_managed_layout(self.home)
        original_git = project._git
        for failed_key in ("event", "command"):
            with self.subTest(failed_key=failed_key):
                repo = self.new_repository(failed_key)
                self.assertEqual(self.project_operation("enable", "default", repo).returncode, 0)
                registry = repo / ".git/project-skillsets.json"
                before = registry.read_bytes()

                def fail_removal(cwd, *arguments, **kwargs):
                    if arguments == ("config", "--local", "--unset-all", "hook.skillset-project." + failed_key):
                        raise OperationalError("config removal denied")
                    return original_git(cwd, *arguments, **kwargs)

                with mock.patch("skillset.project._git", side_effect=fail_removal):
                    result = self.project_operation("disable", "default", repo)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("config removal denied", result.stderr)
                self.assertEqual(registry.read_bytes(), before)
                self.assertTrue((repo / ".codex/skills/default").is_symlink())
                event = self.git(repo, "config", "--local", "--get", "hook.skillset-project.event", check=False)
                self.assertEqual(event.returncode, 0 if failed_key == "event" else 1)
                self.assertEqual(self.git(repo, "config", "--local", "--get", "hook.skillset-project.command").returncode, 0)
                retry = self.project_operation("disable", "default", repo)
                self.assertEqual(retry.returncode, 0, retry.stderr)
                self.assertFalse(registry.exists())

    def test_codex_project_operation_remaining_registration_replace_failure_retains_names_and_hook(self):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        self.make_set(self.root, "personal")
        repo = self.new_repository()
        for name in ("default", "personal"):
            self.assertEqual(self.project_operation("enable", name, repo).returncode, 0)
        registry = repo / ".git/project-skillsets.json"
        before = registry.read_bytes()
        config = (repo / ".git/config").read_bytes()
        with mock.patch("skillset.project.os.replace", side_effect=OSError("replacement denied")):
            result = self.project_operation("disable", "default", repo)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("replacement denied", result.stderr)
        self.assertEqual(registry.read_bytes(), before)
        self.assertEqual((repo / ".git/config").read_bytes(), config)
        self.assertFalse(os.path.lexists(repo / ".codex/skills/default"))
        self.assertTrue((repo / ".codex/skills/personal").is_symlink())
        self.assertEqual(list((repo / ".git").glob(".project-skillsets.json.*")), [])
        self.git(repo, "checkout", "--detach", "HEAD")
        self.assertTrue((repo / ".codex/skills/default").is_symlink())
        retry = self.project_operation("disable", "default", repo)
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertEqual(json.loads(registry.read_text()), {"version": 1, "names": ["personal"]})

    def test_codex_project_operation_container_failure_continues_to_later_worktree(self):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        repo = self.new_repository("a-repo")
        sibling = self.sandbox / "z-linked"
        self.git(repo, "worktree", "add", "--detach", str(sibling))
        original_mkdir = Path.mkdir

        def fail_container(path, *args, **kwargs):
            if path == repo / ".codex":
                raise OSError("container denied")
            return original_mkdir(path, *args, **kwargs)

        with mock.patch.object(Path, "mkdir", fail_container):
            result = self.project_operation("enable", "default", repo)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(str(repo / ".codex"), result.stderr)
        self.assertFalse((repo / ".codex").exists())
        self.assertTrue((sibling / ".codex/skills/default").is_symlink())
        self.assertEqual(json.loads((repo / ".git/project-skillsets.json").read_text()), {"version": 1, "names": ["default"]})
        retry = self.project_operation("enable", "default", repo)
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertTrue((repo / ".codex/skills/default").is_symlink())

    def test_codex_project_operation_reuses_existing_lock_without_changing_runtime(self):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        lock = self.root / ".skillset.lock"
        lock.write_text("existing advisory lock\n")
        repo = self.new_repository()
        snapshot = self.filesystem_snapshot(self.root)
        inode = lock.stat().st_ino
        for operation in ("enable", "disable"):
            result = self.project_operation(operation, "default", repo)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(lock.read_text(), "existing advisory lock\n")
            self.assertEqual(lock.stat().st_ino, inode)
        self.assertEqual(self.filesystem_snapshot(self.root), snapshot)

    def test_codex_project_operation_keyboard_interrupt_retains_ordered_recovery_state(self):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        repo = self.new_repository()
        with mock.patch("skillset.project.install_hook", side_effect=KeyboardInterrupt):
            result = self.project_operation("enable", "default", repo)
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertEqual(result.stderr, "skillset: interrupted\n")
        registry = repo / ".git/project-skillsets.json"
        self.assertEqual(json.loads(registry.read_text()), {"version": 1, "names": ["default"]})
        self.assertFalse((repo / ".codex").exists())
        self.assertEqual(self.git(repo, "config", "--local", "--get", "hook.skillset-project.command", check=False).returncode, 1)
        self.assertEqual(self.project_operation("enable", "default", repo).returncode, 0)
        with mock.patch("skillset.codex.reconcile_at", side_effect=KeyboardInterrupt):
            result = self.project_operation("disable", "default", repo)
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertTrue(registry.exists())
        self.assertTrue((repo / ".codex/skills/default").is_symlink())
        for key in ("event", "command"):
            self.assertEqual(self.git(repo, "config", "--local", "--get", "hook.skillset-project." + key, check=False).returncode, 1)
        retry = self.project_operation("disable", "default", repo)
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertFalse(registry.exists())

    def test_codex_project_operation_real_sigint_after_registration_recovers(self):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        repo = self.new_repository()
        marker = self.sandbox / "install-boundary"
        registry = repo / ".git/project-skillsets.json"
        script = textwrap.dedent("""\
            import signal
            import sys
            from pathlib import Path
            sys.path.insert(0, sys.argv[1])
            from skillset import cli, project
            marker = Path(sys.argv[2])
            def wait_before_install(context, *, cwd=None, harness=project.CODEX):
                marker.write_text('ready')
                signal.pause()
            project.install_hook = wait_before_install
            sys.argv = ['skillset', 'codex', 'enable', 'default', '--project']
            sys.exit(cli.main())
        """)
        process = subprocess.Popen(
            [sys.executable, "-c", script, str(LIBRARY_ROOT), str(marker)],
            cwd=repo, env=self.git_environment(), text=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        try:
            deadline = time.monotonic() + 5
            while not (registry.exists() and marker.exists()):
                if process.poll() is not None or time.monotonic() >= deadline:
                    self.fail("child did not reach registration boundary")
                time.sleep(0.01)
            process.send_signal(signal.SIGINT)
            stdout, stderr = process.communicate(timeout=5)
            self.assertEqual(process.returncode, 130, stderr)
            self.assertEqual(stdout, "")
            self.assertEqual(stderr, "skillset: interrupted\n")
            self.assertEqual(json.loads(registry.read_text()), {"version": 1, "names": ["default"]})
            self.assertFalse((repo / ".codex").exists())
        finally:
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=5)
        retry = self.run_cli("codex", "enable", "default", "--project", cwd=repo,
                             extra_environment=self.git_environment())
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertTrue((repo / ".codex/skills/default").is_symlink())
        removed = self.project_operation("disable", "default", repo)
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertFalse(registry.exists())

    @contextlib.contextmanager
    def git_version(self, version, extra=None):
        run = subprocess.run

        def run_with_version(command, *args, **kwargs):
            if command == ["git", "--version"]:
                return subprocess.CompletedProcess(command, 0, version.encode(), b"")
            return run(command, *args, **kwargs)

        with mock.patch.dict(os.environ, self.git_environment(extra), clear=True):
            with mock.patch("subprocess.run", side_effect=run_with_version):
                yield

    def require_native_hooks(self):
        result = self.git(self.home, "--version")
        version = re.search(r"git version (\d+)\.(\d+)", result.stdout)
        if not version or tuple(map(int, version.groups())) < (2, 54):
            self.skipTest("native config hooks require Git 2.54 or newer")

    def register_project_hook(self, repository, names=("default",)):
        from skillset import project
        with mock.patch.dict(os.environ, self.git_environment(), clear=True):
            context = project.discover(repository)
            project.write_names(context.common_dir, names)
            project.install_hook(context)
        return context

    def test_project_hook_invalid_flag_is_noncreating_and_hidden(self):
        before = self.filesystem_snapshot(self.home)
        result = self.run_cli("_project-hook", "old", "new", "invalid",
                              extra_environment=self.git_environment())
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(self.filesystem_snapshot(self.home), before)
        for args in (("--help",), ("codex", "--help"),
                     ("completions", "bash"), ("completions", "zsh"),
                     ("completions", "fish")):
            result = self.run_cli(*args)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("_project-hook", result.stdout)

    def test_project_hook_malformed_arguments_are_noncreating(self):
        before = self.filesystem_snapshot(self.home)
        for args in (("old", "new"), ("old", "new", "1", "extra"),
                     ("old", "new", "1", "--local")):
            result = self.run_cli("_project-hook", *args)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(self.filesystem_snapshot(self.home), before)

    def test_project_hook_file_checkout_is_quiet_non_git_noop(self):
        before = self.filesystem_snapshot(self.home)
        result = self.run_cli("_project-hook", "old", "new", "0",
                              extra_environment={"PATH": str(Path(sys.executable).parent)})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((result.stdout, result.stderr), ("", ""))
        self.assertEqual(self.filesystem_snapshot(self.home), before)

    def test_project_hook_missing_registration_is_quiet_noncreating(self):
        repository = self.new_repository()
        before = self.filesystem_snapshot(self.home)
        with self.git_version("git version 2.54.0"):
            result = self.run_cli_in_process("_project-hook", "old", "new", "1",
                                            cwd=repository,
                                            extra_environment=self.git_environment())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((result.stdout, result.stderr), ("", ""))
        self.assertEqual(self.filesystem_snapshot(self.home), before)
        self.assertFalse((repository / ".codex").exists())

    def test_project_hook_reconciles_valid_sources_despite_missing_or_invalid_source(self):
        from skillset import project
        self.make_managed_layout(self.home)
        self.make_set(self.root, "broken")
        (self.root / "skillsets" / "broken" / ".skill-lock.json").unlink()
        repository = self.new_repository()
        sibling = self.sandbox / "sibling"
        self.git(repository, "worktree", "add", "-qb", "sibling", str(sibling))
        with self.git_version("git version 2.54.0"):
            context = project.discover(repository)
            project.write_names(context.common_dir, ("absent", "broken", "default"))
            state = (context.common_dir / project.REGISTRATION_NAME).read_bytes()
            config = (context.common_dir / "config").read_bytes()
            result = self.run_cli_in_process("_project-hook", "old", "new", "1",
                                            cwd=repository,
                                            extra_environment=self.git_environment())
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertIn("absent", result.stderr)
        self.assertIn("broken", result.stderr)
        self.assertEqual(os.readlink(repository / ".codex/skills/default"),
                         str(self.root / "skillsets/default/skills"))
        self.assertFalse(os.path.lexists(repository / ".codex/skills/absent"))
        self.assertFalse(os.path.lexists(repository / ".codex/skills/broken"))
        self.assertFalse((sibling / ".codex").exists())
        self.assertEqual((context.common_dir / project.REGISTRATION_NAME).read_bytes(), state)
        self.assertEqual((context.common_dir / "config").read_bytes(), config)
        self.assertFalse((self.root / ".skillset.lock").exists())

    def test_project_hook_malformed_registration_preserved(self):
        repository = self.new_repository()
        state = repository / ".git/project-skillsets.json"
        state.write_text('{"version":1,"names":[]}')
        before = self.filesystem_snapshot(self.home)
        with self.git_version("git version 2.54.0"):
            result = self.run_cli_in_process("_project-hook", "old", "new", "1",
                                            cwd=repository,
                                            extra_environment=self.git_environment())
        self.assertEqual(result.returncode, 1)
        self.assertIn(str(state), result.stderr)
        self.assertEqual(state.read_text(), '{"version":1,"names":[]}')
        self.assertEqual(self.filesystem_snapshot(self.home), before)
        self.assertFalse((repository / ".codex").exists())

    def test_project_hook_native_worktree_add_links_before_return(self):
        from skillset import project
        self.require_native_hooks()
        self.home = self.new_home("home ' $dollar; semi")
        self.root = self.home / ".agents"
        self.make_managed_layout(self.home)
        repository = self.new_repository("repo ' $dollar; semi")
        context = self.register_project_hook(repository)
        state = (context.common_dir / project.REGISTRATION_NAME).read_bytes()
        worktree = self.sandbox / "linked ' $dollar; semi"
        self.git(repository, "worktree", "add", "-qb", "linked", str(worktree))
        self.assertEqual(os.readlink(worktree / ".codex/skills/default"),
                         str(self.root / "skillsets/default/skills"))
        self.assertEqual((context.common_dir / project.REGISTRATION_NAME).read_bytes(), state)
        self.assertFalse((repository / ".codex").exists())
        self.assertEqual(sorted(p.name for p in self.sandbox.iterdir()),
                         sorted([self.home.name, "home", repository.name, worktree.name]))

    def test_project_hook_native_forwards_arguments_home_and_path_precedence(self):
        self.require_native_hooks()
        repository = self.new_repository()
        self.register_project_hook(repository)
        record = self.sandbox / "record.json"
        first = self.sandbox / "first ' $dollar; bin"
        second = self.sandbox / "second ' $dollar; bin"
        for directory, label in ((first, "first"), (second, "second")):
            directory.mkdir()
            executable = directory / "skillset"
            executable.write_text(
                f"#!{sys.executable}\nimport json,os,sys\n"
                f"open({str(record)!r}, 'w').write(json.dumps("
                f"[{label!r}, os.environ['HOME'], sys.argv[1:]]))\n")
            executable.chmod(0o755)
        args = ("old ' $value; touch artifact", "new ' $value; other", "1")
        for paths, label in (((first, second), "first"), ((second, first), "second")):
            env = {"PATH": os.pathsep.join(map(str, paths)) + os.pathsep + os.environ["PATH"]}
            self.git(repository, "hook", "run", "post-checkout", "--", *args, extra=env)
            self.assertEqual(json.loads(record.read_text()),
                             [label, str(self.home), ["_project-hook", *args]])
            self.assertFalse((repository / "artifact").exists())

    def test_project_hook_native_missing_executable_warns_without_failing_git(self):
        self.require_native_hooks()
        repository = self.new_repository()
        self.register_project_hook(repository)
        tools = self.sandbox / "only-git"
        tools.mkdir()
        (tools / "git").symlink_to(shutil.which("git"))
        result = self.git(repository, "checkout", "-qb", "next",
                          extra={"PATH": str(tools)})
        self.assertIn("skillset: project hook failed", result.stderr)
        self.assertFalse((repository / ".codex").exists())

    def test_project_hook_native_collision_warns_and_other_hook_status_survives(self):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        repository = self.new_repository()
        self.register_project_hook(repository)
        destination = repository / ".codex/skills/default"
        destination.mkdir(parents=True)
        before = self.filesystem_snapshot(destination)
        result = self.git(repository, "checkout", "-qb", "next")
        self.assertIn("entry already exists", result.stderr)
        self.assertIn("project hook failed", result.stderr)
        self.assertEqual(self.filesystem_snapshot(destination), before)
        self.git(repository, "config", "--local", "hook.other.command",
                 "other_hook() { return 7; }; other_hook")
        self.git(repository, "config", "--local", "hook.other.event", "post-checkout")
        result = self.git(repository, "hook", "run", "post-checkout", "--",
                          "old", "new", "1", check=False)
        self.assertEqual(result.returncode, 7, result.stderr)

    def test_project_hook_native_file_checkout_does_not_project(self):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        repository = self.new_repository()
        self.register_project_hook(repository)
        (repository / "seed").write_text("changed")
        self.git(repository, "checkout", "--", "seed")
        self.assertFalse((repository / ".codex").exists())

    def test_project_hook_native_source_errors_continue_and_registration_stays_unchanged(self):
        from skillset import project
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        repository = self.new_repository()
        context = self.register_project_hook(repository, ("absent", "default"))
        state = (context.common_dir / project.REGISTRATION_NAME).read_bytes()
        result = self.git(repository, "checkout", "-qb", "next")
        self.assertIn("absent", result.stderr)
        self.assertIn("project hook failed", result.stderr)
        self.assertEqual(os.readlink(repository / ".codex/skills/default"),
                         str(self.root / "skillsets/default/skills"))
        self.assertFalse(os.path.lexists(repository / ".codex/skills/absent"))
        self.assertEqual((context.common_dir / project.REGISTRATION_NAME).read_bytes(), state)

    def test_project_hook_native_malformed_registration_warns_without_mutation(self):
        from skillset import project
        self.require_native_hooks()
        repository = self.new_repository()
        context = self.register_project_hook(repository)
        state = context.common_dir / project.REGISTRATION_NAME
        state.write_text("not json")
        before = self.filesystem_snapshot(self.home)
        result = self.git(repository, "checkout", "-qb", "next")
        self.assertIn("invalid project registration", result.stderr)
        self.assertIn("project hook failed", result.stderr)
        self.assertEqual(state.read_text(), "not json")
        self.assertEqual(self.filesystem_snapshot(self.home), before)
        self.assertFalse((repository / ".codex").exists())

    def test_project_hook_lock_dispatch_reads_existing_lock_without_changing_home(self):
        from skillset import project
        self.make_managed_layout(self.home)
        lock = self.root / ".skillset.lock"
        lock.write_text("existing lock metadata")
        repository = self.new_repository()
        before = self.filesystem_snapshot(self.home)
        with self.git_version("git version 2.54.0"):
            context = project.discover(repository)
            project.write_names(context.common_dir, ("default",))
            result = self.run_cli_in_process("_project-hook", "old", "new", "1",
                                            cwd=repository,
                                            extra_environment=self.git_environment())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.filesystem_snapshot(self.home), before)
        self.assertTrue((repository / ".codex/skills/default").is_symlink())

    def test_project_hook_config_owned_recovery_and_remove_preserve_unrelated_settings(self):
        from skillset import project
        self.require_native_hooks()
        repository = self.new_repository()
        self.git(repository, "config", "--local", "core.hooksPath", "custom hooks")
        self.git(repository, "config", "--local", "hook.other.command", "true")
        self.git(repository, "config", "--local", "hook.other.event", "post-checkout")
        with self.git_version("git version 2.54.0"):
            context = project.discover(repository)
            self.assertEqual(project.hook_config_errors(context, registered=False, enabling=True), ())
            self.assertEqual(project.hook_config_errors(context, registered=True, enabling=True), ())
            self.assertFalse(project.hook_is_complete(context))
            for absent in ("command", "event", None):
                project.install_hook(context)
                if absent:
                    self.git(repository, "config", "--local", "--unset-all", "hook.skillset-project." + absent)
                before = (context.common_dir / "config").read_bytes()
                self.assertEqual(project.hook_config_errors(context, registered=True, enabling=True), ())
                self.assertEqual(project.hook_is_complete(context), absent is None)
                self.assertTrue(project.hook_config_errors(context, registered=False, enabling=True))
                self.assertEqual((context.common_dir / "config").read_bytes(), before)
            project.remove_hook(context)
            project.remove_hook(context)
        self.assertEqual(self.git(repository, "config", "--get", "core.hooksPath").stdout, "custom hooks\n")
        self.assertEqual(self.git(repository, "config", "--get", "hook.other.command").stdout, "true\n")
        self.assertEqual(self.git(repository, "config", "--get", "hook.other.event").stdout, "post-checkout\n")

    def test_project_hook_config_conflict_matrix_preserves_exact_bytes(self):
        from skillset import project
        self.require_native_hooks()
        cases = (("duplicate-command", "command", "owned", True),
                 ("duplicate-event", "event", "post-checkout", True),
                 ("extra-key", "unknown", "value", False),
                 ("changed-command", "command", "true", False),
                 ("changed-event", "event", "pre-commit", False))
        for label, key, value, append in cases:
            with self.subTest(label=label), self.git_version("git version 2.54.0"):
                repository = self.new_repository(label)
                context = project.discover(repository)
                project.install_hook(context)
                if value == "owned":
                    value = self.git(repository, "config", "--get", "hook.skillset-project.command").stdout.rstrip("\n")
                args = ("--add",) if append else ()
                self.git(repository, "config", "--local", *args, "hook.skillset-project." + key, value)
                before = (context.common_dir / "config").read_bytes()
                for enabling in (False, True):
                    errors = project.hook_config_errors(context, registered=True, enabling=enabling)
                    self.assertTrue(errors)
                    self.assertIn("hook.skillset-project." + key, "\n".join(errors))
                self.assertEqual((context.common_dir / "config").read_bytes(), before)

    def test_project_hook_config_inherited_and_included_owned_keys_conflict(self):
        from skillset import project
        self.require_native_hooks()
        repository = self.new_repository()
        inherited = self.sandbox / "inherited config"
        self.git(repository, "config", "--file", str(inherited),
                 "hook.skillset-project.command", project.HOOK_COMMAND)
        self.git(repository, "config", "--file", str(inherited),
                 "hook.skillset-project.event", "post-checkout")
        inherited_before = inherited.read_bytes()
        with self.git_version("git version 2.54.0", {"GIT_CONFIG_GLOBAL": str(inherited)}):
            context = project.discover(repository)
            before = (context.common_dir / "config").read_bytes()
            self.assertTrue(project.hook_config_errors(context, registered=True, enabling=True))
            self.assertEqual((context.common_dir / "config").read_bytes(), before)
            self.assertEqual(inherited.read_bytes(), inherited_before)
        self.git(repository, "config", "--local", "include.path", str(inherited))
        with self.git_version("git version 2.54.0"):
            self.assertTrue(project.hook_config_errors(context, registered=True, enabling=False))

    def test_project_hook_config_checks_other_worktree_scope_and_disabled_controls(self):
        from skillset import project
        self.require_native_hooks()
        repository = self.new_repository()
        sibling = self.sandbox / "sibling"
        self.git(repository, "worktree", "add", "-qb", "sibling", str(sibling))
        self.git(repository, "config", "--local", "extensions.worktreeConfig", "true")
        with self.git_version("git version 2.54.0"):
            context = project.discover(repository)
            project.install_hook(context)
            self.git(sibling, "config", "--worktree", "hook.skillset-project.event", "post-checkout")
            config = Path(self.git(sibling, "rev-parse", "--git-path", "config.worktree").stdout.strip())
            before = config.read_bytes()
            self.assertTrue(project.hook_config_errors(context, registered=True, enabling=False))
            self.assertEqual(config.read_bytes(), before)
            self.git(sibling, "config", "--worktree", "--unset-all", "hook.skillset-project.event")
            self.git(sibling, "config", "--worktree", "hook.skillset-project.enabled", "false")
            self.assertTrue(project.hook_config_errors(context, registered=True, enabling=True))
            self.assertEqual(project.hook_config_errors(context, registered=True, enabling=False), ())
            project.remove_hook(context)
        self.assertEqual(self.git(sibling, "config", "--worktree", "--get", "hook.skillset-project.enabled").stdout, "false\n")

    def test_project_hook_config_named_disable_local_global_and_command_scopes(self):
        from skillset import project
        self.require_native_hooks()
        for scope in ("local", "global", "command"):
            with self.subTest(scope=scope):
                repository = self.new_repository(scope)
                inherited = self.sandbox / (scope + "-config")
                inherited.write_text('[hook "skillset-project"]\n enabled = false\n')
                extra = {}
                if scope == "global":
                    extra["GIT_CONFIG_GLOBAL"] = str(inherited)
                elif scope == "command":
                    extra.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="hook.skillset-project.enabled", GIT_CONFIG_VALUE_0="false")
                else:
                    self.git(repository, "config", "--local", "hook.skillset-project.enabled", "false")
                with self.git_version("git version 2.54.0", extra):
                    context = project.discover(repository)
                    project.install_hook(context)
                    before = (context.common_dir / "config").read_bytes()
                    environment_before = os.environ.copy()
                    self.assertTrue(project.hook_config_errors(context, registered=True, enabling=True))
                    self.assertEqual(project.hook_config_errors(context, registered=True, enabling=False), ())
                    self.assertFalse(project.hook_is_complete(context))
                    self.assertEqual((context.common_dir / "config").read_bytes(), before)
                    self.assertEqual(os.environ, environment_before)
                    project.remove_hook(context)
                self.assertEqual(inherited.read_text(), '[hook "skillset-project"]\n enabled = false\n')

    def test_project_hook_config_worktree_only_and_command_scope_owned_values_conflict(self):
        from skillset import project
        self.require_native_hooks()
        repository = self.new_repository()
        self.git(repository, "config", "--local", "extensions.worktreeConfig", "true")
        self.git(repository, "config", "--worktree", "hook.skillset-project.command", project.HOOK_COMMAND)
        self.git(repository, "config", "--worktree", "hook.skillset-project.event", "post-checkout")
        config = repository / ".git/config.worktree"
        before = config.read_bytes()
        with self.git_version("git version 2.54.0"):
            context = project.discover(repository)
            self.assertTrue(project.hook_config_errors(context, registered=True, enabling=False))
        self.assertEqual(config.read_bytes(), before)
        self.git(repository, "config", "--worktree", "--remove-section", "hook.skillset-project")
        extra = {"GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": "hook.skillset-project.command",
                 "GIT_CONFIG_VALUE_0": project.HOOK_COMMAND,
                 "GIT_CONFIG_KEY_1": "hook.skillset-project.event", "GIT_CONFIG_VALUE_1": "post-checkout"}
        with self.git_version("git version 2.54.0", extra):
            environment_before = os.environ.copy()
            self.assertTrue(project.hook_config_errors(context, registered=True, enabling=True))
            self.assertEqual(os.environ, environment_before)

    def test_project_hook_config_orphan_control_conflicts_and_effective_enabled_wins(self):
        from skillset import project
        self.require_native_hooks()
        repository = self.new_repository()
        inherited = self.sandbox / "control config"
        inherited.write_text('[hook "skillset-project"]\n enabled = false\n')
        with self.git_version("git version 2.54.0", {"GIT_CONFIG_GLOBAL": str(inherited)}):
            context = project.discover(repository)
            self.assertTrue(project.hook_config_errors(context, registered=False, enabling=False))
            project.install_hook(context)
            self.git(repository, "config", "--local", "hook.skillset-project.enabled", "true")
            self.assertEqual(project.hook_config_errors(context, registered=True, enabling=True), ())
            self.assertTrue(project.hook_is_complete(context))

    def test_codex_project_operation_first_enable_refuses_effective_event_disable(self):
        result = self.git(self.home, "--version")
        version = re.search(r"git version (\d+)\.(\d+)", result.stdout)
        if not version or tuple(map(int, version.groups())) < (2, 55):
            self.skipTest("event-wide hook controls require Git 2.55 or newer")
        self.make_managed_layout(self.home)
        for scope in ("local", "global", "command", "worktree"):
            with self.subTest(scope=scope):
                repo = self.new_repository("a-" + scope)
                sibling = self.sandbox / ("z-" + scope)
                self.git(repo, "worktree", "add", "--detach", str(sibling))
                inherited = self.sandbox / (scope + "-event-config")
                inherited.write_text('[hook "post-checkout"]\n enabled = false\n')
                extra = {}
                if scope == "global":
                    extra["GIT_CONFIG_GLOBAL"] = str(inherited)
                elif scope == "command":
                    extra.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="hook.post-checkout.enabled", GIT_CONFIG_VALUE_0="false")
                elif scope == "worktree":
                    self.git(repo, "config", "--local", "extensions.worktreeConfig", "true")
                    self.git(sibling, "config", "--worktree", "hook.post-checkout.enabled", "false")
                else:
                    self.git(repo, "config", "--local", "hook.post-checkout.enabled", "false")
                self.assertEqual(self.run_cli_in_process("codex", "enable", "default", "--local", cwd=repo).returncode, 0)
                before = tuple(self.filesystem_snapshot(path) for path in (self.home, repo, sibling, inherited))
                result = self.run_cli_in_process("codex", "enable", "default", "--project", cwd=repo,
                                                 extra_environment=self.git_environment(extra))
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("project hook is disabled: hook.post-checkout.enabled", result.stderr)
                self.assertFalse((repo / ".git/project-skillsets.json").exists())
                self.assertEqual(tuple(self.filesystem_snapshot(path) for path in (self.home, repo, sibling, inherited)), before)

    def test_project_hook_config_first_enable_event_control_version_boundary(self):
        from skillset import project
        repo = self.new_repository()
        self.git(repo, "config", "--local", "hook.post-checkout.enabled", "false")
        before = self.filesystem_snapshot(repo)
        for version, disabled in (("git version 2.54.0", False), ("git version 2.55.0", True)):
            with self.subTest(version=version), self.git_version(version):
                context = project.discover(repo)
                errors = project.hook_config_errors(context, registered=False, enabling=True)
                self.assertEqual(bool(errors), disabled)
                if disabled:
                    self.assertIn("hook.post-checkout.enabled", "\n".join(errors))
                self.assertEqual(self.filesystem_snapshot(repo), before)

    def test_project_hook_config_event_disable_when_supported(self):
        from skillset import project
        self.require_native_hooks()
        repository = self.new_repository()
        context = self.register_project_hook(repository)
        self.git(repository, "config", "--local", "hook.post-checkout.enabled", "false")
        listing = self.git(repository, "hook", "list", "--show-scope", "post-checkout")
        if "event-disabled" not in listing.stdout:
            self.skipTest("installed Git does not support event-wide disabling")
        before = (context.common_dir / "config").read_bytes()
        with mock.patch.dict(os.environ, self.git_environment(), clear=True):
            self.assertTrue(project.hook_config_errors(context, registered=True, enabling=True))
            self.assertEqual(project.hook_config_errors(context, registered=True, enabling=False), ())
            self.assertFalse(project.hook_is_complete(context))
            self.assertEqual((context.common_dir / "config").read_bytes(), before)
            project.remove_hook(context)
        self.assertEqual(self.git(repository, "config", "--get", "hook.post-checkout.enabled").stdout, "false\n")

    def test_project_state_registration_round_trip_and_schema_refusal(self):
        from skillset import project
        common = self.sandbox / "metadata"
        common.mkdir()
        self.assertIsNone(project.read_names(common))
        project.write_names(common, ("default", "personal"))
        state = common / "project-skillsets.json"
        self.assertEqual(json.loads(state.read_text()),
                         {"version": 1, "names": ["default", "personal"]})
        self.assertEqual(project.read_names(common), ("default", "personal"))
        for value in (
            {"version": True, "names": ["default"]},
            {"version": 2, "names": ["default"]},
            {"version": 1, "names": []},
            {"version": 1, "names": ["default", "default"]},
            {"version": 1, "names": ["personal", "default"]},
            {"version": 1, "names": ["../default"]},
            {"version": 1, "names": ["default"], "home": "/tmp"},
        ):
            with self.subTest(value=value):
                state.write_text(json.dumps(value))
                before = state.read_bytes()
                with self.assertRaises(OperationalError):
                    project.read_names(common)
                self.assertEqual(state.read_bytes(), before)

    def test_project_state_registration_invalid_data_and_file_shapes(self):
        from skillset import project
        common = self.sandbox / "metadata"
        common.mkdir()
        state = common / "project-skillsets.json"
        for contents in (
            b"[]", b"null", b"{", b"\xff",
            b'{"version": 1, "names": "default"}',
            b'{"version": 1, "names": [3]}',
            b'{"version": "1", "names": ["default"]}',
            b'{"version": 1, "names": ["UPPER"]}',
        ):
            with self.subTest(contents=contents):
                state.write_bytes(contents)
                with self.assertRaisesRegex(OperationalError, str(state)):
                    project.read_names(common)
                self.assertEqual(state.read_bytes(), contents)
        target = common / "elsewhere"
        target.write_text('{"version": 1, "names": ["default"]}')
        state.unlink()
        state.symlink_to(target)
        with self.assertRaisesRegex(OperationalError, "regular file"):
            project.read_names(common)
        self.assertTrue(state.is_symlink())
        state.unlink()
        state.mkdir()
        with self.assertRaisesRegex(OperationalError, "regular file"):
            project.read_names(common)
        self.assertTrue(state.is_dir())

    def test_project_state_registration_replace_failure_cleans_staging(self):
        from skillset import project
        common = self.sandbox / "metadata"
        common.mkdir()
        project.write_names(common, ("default",))
        state = common / "project-skillsets.json"
        before = state.read_bytes()
        with mock.patch("skillset.project.os.replace", side_effect=OSError("disk error")):
            with self.assertRaisesRegex(OperationalError, "disk error"):
                project.write_names(common, ("default", "personal"))
        self.assertEqual(state.read_bytes(), before)
        self.assertEqual(list(common.iterdir()), [state])
        project.write_names(common, ())
        self.assertIsNone(project.read_names(common))
        self.assertEqual(list(common.iterdir()), [])
        project.write_names(common, ())

    def test_project_state_registration_read_error_is_not_absence(self):
        from skillset import project
        common = self.sandbox / "metadata"
        common.mkdir()
        project.write_names(common, ("default",))
        with mock.patch.object(Path, "read_text", side_effect=PermissionError("unreadable")):
            with self.assertRaisesRegex(OperationalError, "unreadable"):
                project.read_names(common)

    def test_project_state_git_version_floor_and_suffixes(self):
        from skillset import project
        repo = self.new_repository()
        for version in ("git version 2.53.9\n", "git version unknown\n"):
            with self.subTest(version=version), self.git_version(version):
                with self.assertRaisesRegex(OperationalError, "Git 2.54 or newer"):
                    project.discover(repo)
        for version in (
            "git version 2.54.0\n", "git version 2.54.0.rc1\n",
            "git version 2.54.0.windows.1\n", "git version 3.0.0\n",
        ):
            with self.subTest(version=version), self.git_version(version):
                found = project.discover(repo)
                self.assertEqual(found.common_dir, repo / ".git")
                self.assertEqual(found.current_root, repo)
                self.assertEqual(found.worktrees, (repo,))

    def test_project_state_optional_discovery_without_git_or_repository(self):
        from skillset import project
        with self.git_version("git version 2.54.0"):
            self.assertIsNone(project.discover(self.home, required=False))
            with self.assertRaisesRegex(OperationalError, "requires a Git worktree"):
                project.discover(self.home)
        with mock.patch("subprocess.run", side_effect=FileNotFoundError("git")):
            self.assertIsNone(project.discover(self.home, required=False))
            with self.assertRaisesRegex(OperationalError, "Git"):
                project.discover(self.home)
        self.assertFalse(self.root.exists())

    def test_project_state_optional_discovery_skips_inventory_and_version(self):
        from skillset import project
        repo = self.new_repository()
        sibling = self.sandbox / "missing"
        self.git(repo, "worktree", "add", "--detach", str(sibling))
        shutil.rmtree(sibling)
        run = subprocess.run

        def discovery_only(command, *args, **kwargs):
            if "--version" in command or "worktree" in command:
                raise AssertionError("overview must not check version or inventory")
            return run(command, *args, **kwargs)

        with mock.patch.dict(os.environ, self.git_environment(), clear=True):
            with mock.patch("subprocess.run", side_effect=discovery_only):
                found = project.discover(repo, required=False)
        self.assertEqual(found.common_dir, repo / ".git")
        self.assertEqual(found.current_root, repo)
        self.assertEqual(found.worktrees, ())

    def test_project_state_subdirectory_detached_locked_and_linked_worktrees(self):
        self.require_native_hooks()
        from skillset import project
        repo = self.new_repository()
        sibling = self.sandbox / "a-linked"
        self.git(repo, "worktree", "add", "--detach", str(sibling))
        self.git(repo, "worktree", "lock", str(sibling), "--reason", "keep")
        nested = sibling / "nested"
        nested.mkdir()
        self.git(repo, "checkout", "--detach", "-q")
        with mock.patch.dict(os.environ, self.git_environment(), clear=True):
            found = project.discover(nested)
        self.assertEqual(found.common_dir, repo / ".git")
        self.assertEqual(found.current_root, sibling)
        self.assertEqual(found.worktrees, (sibling, repo))
        self.assertIn("locked keep", self.git(repo, "worktree", "list", "--porcelain").stdout)

    def test_project_state_bare_root_refused_and_linked_worktree_supported(self):
        self.require_native_hooks()
        from skillset import project
        repo = self.new_repository()
        bare = self.sandbox / "bare.git"
        self.git(self.sandbox, "clone", "--bare", str(repo), str(bare))
        linked = self.sandbox / "bare-linked"
        self.git(bare, "worktree", "add", "--detach", str(linked))
        with mock.patch.dict(os.environ, self.git_environment(), clear=True):
            self.assertIsNone(project.discover(bare, required=False))
            with self.assertRaisesRegex(OperationalError, "requires a Git worktree"):
                project.discover(bare)
            found = project.discover(linked)
        self.assertEqual(found.common_dir, bare)
        self.assertEqual(found.current_root, linked)
        self.assertEqual(found.worktrees, (linked,))

    def test_project_state_independent_clone_and_submodule_identity(self):
        self.require_native_hooks()
        from skillset import project
        repo = self.new_repository()
        clone = self.sandbox / "clone"
        self.git(self.sandbox, "clone", str(repo), str(clone))
        self.git(repo, "-c", "protocol.file.allow=always", "submodule", "add", str(clone), "module")
        module = repo / "module"
        linked_module = self.sandbox / "submodule-linked"
        self.git(module, "worktree", "add", "--detach", str(linked_module))
        with mock.patch.dict(os.environ, self.git_environment(), clear=True):
            original = project.discover(repo)
            independent = project.discover(clone)
            submodule = project.discover(module)
            linked_submodule = project.discover(linked_module)
        self.assertEqual(original.common_dir, repo / ".git")
        self.assertEqual(independent.common_dir, clone / ".git")
        self.assertEqual(independent.worktrees, (clone,))
        self.assertEqual(submodule.common_dir, repo / ".git" / "modules" / "module")
        self.assertEqual(submodule.current_root, module)
        self.assertEqual(submodule.worktrees, (module, linked_module))
        self.assertEqual(linked_submodule.common_dir, repo / ".git" / "modules" / "module")
        self.assertEqual(linked_submodule.current_root, linked_module)
        self.assertEqual(linked_submodule.worktrees, (module, linked_module))

    def test_project_state_nul_inventory_preserves_spaces_and_newlines(self):
        self.require_native_hooks()
        from skillset import project
        repo = self.new_repository("repo with space\nand newline")
        sibling = self.sandbox / "a linked\nworktree "
        self.git(repo, "worktree", "add", "--detach", str(sibling))
        with mock.patch.dict(os.environ, self.git_environment(), clear=True):
            found = project.discover(sibling)
        self.assertEqual(found.common_dir, repo / ".git")
        self.assertEqual(found.current_root, sibling)
        self.assertEqual(found.worktrees, (sibling, repo))

    def test_project_state_missing_worktree_is_not_pruned(self):
        self.require_native_hooks()
        from skillset import project
        repo = self.new_repository()
        sibling = self.sandbox / "missing"
        self.git(repo, "worktree", "add", "--detach", str(sibling))
        shutil.rmtree(sibling)
        before = self.git(repo, "worktree", "list", "--porcelain", "-z").stdout
        with mock.patch.dict(os.environ, self.git_environment(), clear=True):
            with self.assertRaisesRegex(OperationalError, "cannot inspect registered worktree") as error:
                project.discover(repo)
            self.assertIn(str(sibling), str(error.exception))
            found = project.discover(repo, inventory=False)
        self.assertEqual(found.worktrees, ())
        self.assertEqual(self.git(repo, "worktree", "list", "--porcelain", "-z").stdout, before)

    def test_project_state_mismatched_worktree_identity_is_refused(self):
        self.require_native_hooks()
        from skillset import project
        repo = self.new_repository()
        sibling = self.sandbox / "sibling"
        self.git(repo, "worktree", "add", "--detach", str(sibling))
        shutil.rmtree(sibling)
        self.new_repository("sibling")
        with mock.patch.dict(os.environ, self.git_environment(), clear=True):
            with self.assertRaisesRegex(OperationalError, "cannot inspect registered worktree") as error:
                project.discover(repo)
        self.assertIn(str(sibling), str(error.exception))
        self.assertIn("common directory", str(error.exception))
        self.assertTrue((sibling / ".git").is_dir())

    def test_project_state_sibling_inspection_clears_only_child_git_environment(self):
        self.require_native_hooks()
        from skillset import project
        repo = self.new_repository()
        sibling = self.sandbox / "sibling"
        self.git(repo, "worktree", "add", "--detach", str(sibling))
        extra = {"GIT_DIR": str(repo / ".git"), "GIT_WORK_TREE": str(repo)}
        with mock.patch.dict(os.environ, self.git_environment(extra), clear=True):
            before = os.environ.copy()
            found = project.discover(repo)
            self.assertEqual(os.environ.copy(), before)
        self.assertEqual(found.current_root, repo)
        self.assertEqual(found.common_dir, repo / ".git")
        self.assertEqual(found.worktrees, (repo, sibling))

    def run_cli(
        self,
        *arguments,
        home=None,
        cwd=None,
        extra_environment=None,
        input_text=None,
        timeout=5,
    ):
        return subprocess.run(
            [str(SKILLSET), *arguments],
            cwd=cwd or home or self.home,
            env=self.environment(home, extra_environment),
            text=True,
            input=input_text,
            capture_output=True,
            timeout=timeout,
            check=False,
        )

    def run_cli_in_process(
        self,
        *arguments,
        home=None,
        cwd=None,
        extra_environment=None,
        input_text=None,
    ):
        original_environment = os.environ.copy()
        original_directory = os.getcwd()
        original_argv = sys.argv
        original_stdin = sys.stdin
        original_stdout = sys.stdout
        original_stderr = sys.stderr
        stdout = io.StringIO()
        stderr = io.StringIO()
        command = [str(SKILLSET), *arguments]
        environment = self.environment(home, extra_environment)
        try:
            os.environ.clear()
            os.environ.update(environment)
            os.chdir(cwd or home or self.home)
            sys.argv = ["skillset", *arguments]
            sys.stdin = io.StringIO(input_text if input_text is not None else "")
            sys.stdout = stdout
            sys.stderr = stderr
            try:
                returncode = cli.main()
            except SystemExit as error:
                returncode = error.code
            return subprocess.CompletedProcess(
                command,
                returncode,
                stdout.getvalue(),
                stderr.getvalue(),
            )
        finally:
            os.environ.clear()
            os.environ.update(original_environment)
            os.chdir(original_directory)
            sys.argv = original_argv
            sys.stdin = original_stdin
            sys.stdout = original_stdout
            sys.stderr = original_stderr

    def run_import_probe(self, *arguments, home=None):
        probe = r'''
import contextlib
import io
import json
import os
import sys

before_cli = set(sys.modules)
from skillset import cli

command = json.loads(os.environ["SKILLSET_IMPORT_PROBE_ARGUMENTS"])
before = set(sys.modules)
stdout = io.StringIO()
stderr = io.StringIO()
with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
    try:
        sys.argv = ["skillset", *command]
        returncode = cli.main()
    except SystemExit as error:
        returncode = error.code
print(json.dumps({
    "returncode": returncode,
    "stdout": stdout.getvalue(),
    "stderr": stderr.getvalue(),
    "initial_modules": sorted(
        name
        for name in before - before_cli
        if name.startswith("skillset.")
    ),
    "loaded_modules": sorted(
        name
        for name in set(sys.modules) - before
        if name.startswith("skillset.")
    ),
}))
'''
        environment = self.environment(home)
        environment["PYTHONPATH"] = str(LIBRARY_ROOT)
        environment["SKILLSET_IMPORT_PROBE_ARGUMENTS"] = json.dumps(arguments)
        result = subprocess.run(
            [sys.executable, "-c", probe],
            cwd=home or self.home,
            env=environment,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def run_cli_tty(
        self, *arguments, cwd=None, extra_environment=None, terminal_columns=None
    ):
        environment = self.environment()
        environment.pop("NO_COLOR", None)
        environment["TERM"] = "xterm-256color"
        if extra_environment:
            environment.update(extra_environment)
        master, slave = os.openpty()
        if terminal_columns is not None:
            dimensions = struct.pack("HHHH", 24, terminal_columns, 0, 0)
            fcntl.ioctl(slave, termios.TIOCSWINSZ, dimensions)
        process = subprocess.Popen(
            [str(SKILLSET), *arguments],
            cwd=cwd or self.home,
            env=environment,
            stdout=slave,
            stderr=subprocess.PIPE,
            text=False,
        )
        os.close(slave)
        chunks = []
        try:
            while True:
                try:
                    chunk = os.read(master, 4096)
                except OSError as error:
                    if error.errno == errno.EIO:
                        break
                    raise
                if not chunk:
                    break
                chunks.append(chunk)
            _stdout, stderr = process.communicate(timeout=5)
        finally:
            os.close(master)
            if process.poll() is None:
                process.kill()
                process.wait(timeout=2)
        stdout = b"".join(chunks).decode("utf-8").replace("\r\n", "\n")
        return subprocess.CompletedProcess(
            process.args, process.returncode, stdout, stderr.decode("utf-8")
        )

    def popen_cli(
        self,
        *arguments,
        home=None,
        extra_environment=None,
        start_new_session=False,
        stdin=None,
    ):
        return subprocess.Popen(
            [str(SKILLSET), *arguments],
            cwd=home or self.home,
            env=self.environment(home, extra_environment),
            text=True,
            stdin=stdin,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=start_new_session,
        )

    def write_lock(self, path, value=EMPTY_LOCK, *, raw=None):
        path.parent.mkdir(parents=True, exist_ok=True)
        data = raw if raw is not None else json.dumps(value) + "\n"
        path.write_text(data, encoding="utf-8")

    def write_config(self, home, source, value=None, *, raw=None):
        root = home / ".agents"
        root.mkdir(parents=True, exist_ok=True)
        config = root / "config.json"
        data = (
            raw
            if raw is not None
            else json.dumps(
                value
                if value is not None
                else {"version": 1, "skillsets_directory": str(source)}
            )
            + "\n"
        )
        config.write_text(data, encoding="utf-8")
        return config

    def make_set(self, root, name, lock=EMPTY_LOCK):
        skillset = root / "skillsets" / name
        (skillset / "skills").mkdir(parents=True)
        self.write_lock(skillset / ".skill-lock.json", lock)
        return skillset

    def make_manual_set(self, root, name):
        skillset = root / "skillsets" / name
        (skillset / "skills").mkdir(parents=True)
        (skillset / ".skillset-manual").touch()
        return skillset

    def make_managed_layout(self, home, name="default"):
        root = home / ".agents"
        self.make_set(root, name)
        (root / "active").symlink_to(f"skillsets/{name}")
        (root / "skills").symlink_to("active/skills")
        (root / ".skill-lock.json").symlink_to("active/.skill-lock.json")
        return root

    def initialize(self, name="default", home=None):
        result = self.run_cli("init", name, home=home)
        self.assertEqual(result.returncode, 0, result.stderr)
        return (home or self.home) / ".agents"

    def assert_aliases(self, root, active):
        expected = {
            "active": f"skillsets/{active}",
            "skills": "active/skills",
            ".skill-lock.json": "active/.skill-lock.json",
        }
        for name, target in expected.items():
            path = root / name
            self.assertTrue(path.is_symlink(), path)
            self.assertEqual(os.readlink(path), target)

    def assert_empty_set(self, root, name):
        skillset = root / "skillsets" / name
        self.assertTrue(skillset.is_dir())
        self.assertFalse(skillset.is_symlink())
        self.assertEqual(list((skillset / "skills").iterdir()), [])
        self.assertEqual(
            json.loads((skillset / ".skill-lock.json").read_text(encoding="utf-8")),
            EMPTY_LOCK,
        )

    def write_skill(self, skills, directory, metadata, body=""):
        skill = skills / directory
        skill.mkdir()
        frontmatter = textwrap.dedent(metadata).strip("\n")
        skill.joinpath("SKILL.md").write_text(
            f"---\n{frontmatter}\n---\n{body}", encoding="utf-8"
        )
        return skill

    def filesystem_snapshot(self, root):
        snapshot = {}

        def visit(path, relative):
            metadata = path.lstat()
            kind = stat.S_IFMT(metadata.st_mode)
            payload = None
            if stat.S_ISLNK(metadata.st_mode):
                payload = os.readlink(path)
            elif stat.S_ISREG(metadata.st_mode):
                payload = path.read_bytes()
            snapshot[str(relative)] = (
                kind,
                stat.S_IMODE(metadata.st_mode),
                metadata.st_ino,
                metadata.st_size,
                metadata.st_mtime_ns,
                metadata.st_ctime_ns,
                payload,
            )
            if stat.S_ISDIR(metadata.st_mode):
                with os.scandir(path) as entries:
                    for entry in sorted(entries, key=lambda item: item.name):
                        visit(Path(entry.path), relative / entry.name)

        visit(root, Path("."))
        return snapshot

    def tree_contract_snapshot(self, root):
        return {
            relative: (metadata[0], metadata[1], metadata[3], metadata[6])
            for relative, metadata in self.filesystem_snapshot(root).items()
        }

    def show_rows(self, output):
        lines = output.splitlines()
        self.assertGreaterEqual(len(lines), 2, output)
        self.assertIn("|", lines[0])
        return [tuple(cell.strip() for cell in line.split("|", 1)) for line in lines[2:]]

    def assert_invalid_show_entry(self, output, directory, category):
        matches = [row for row in self.show_rows(output) if row[0] == directory]
        self.assertEqual(len(matches), 1, (directory, output))
        self.assertIn(category.lower(), matches[0][1].lower())

    def fault_environment(self, source):
        directory = self.sandbox / f"fault-{len(list(self.sandbox.glob('fault-*')))}"
        directory.mkdir()
        (directory / "sitecustomize.py").write_text(
            textwrap.dedent(source), encoding="utf-8"
        )
        return {"PYTHONPATH": str(directory)}

    def fake_npx_environment(self, home=None):
        home = home or self.home
        directory = home / "fake-bin"
        directory.mkdir(exist_ok=True)
        executable = directory / "npx"
        executable.write_text(
            textwrap.dedent(
                """\
                #!/usr/bin/env python3
                import json
                import os
                import signal
                import sys
                import time
                from pathlib import Path

                def write_marker(variable, value=""):
                    path = os.environ.get(variable)
                    if path:
                        Path(path).write_text(str(value), encoding="utf-8")

                record = os.environ.get("FAKE_NPX_RECORD")
                if record:
                    Path(record).write_text(json.dumps({
                        "argv": sys.argv[1:],
                        "environment": {
                            "XDG_STATE_HOME_present": "XDG_STATE_HOME" in os.environ,
                            "XDG_STATE_HOME": os.environ.get("XDG_STATE_HOME"),
                        },
                        "pid": os.getpid(),
                    }), encoding="utf-8")

                def handle_signal(number, _frame):
                    write_marker("FAKE_NPX_SIGNAL", number)
                    raise SystemExit(int(os.environ.get("FAKE_NPX_SIGNAL_STATUS", "128")))

                signal.signal(signal.SIGINT, handle_signal)
                signal.signal(signal.SIGTERM, handle_signal)
                write_marker("FAKE_NPX_READY", os.getpid())
                if os.environ.get("FAKE_NPX_ECHO_STDIN"):
                    data = sys.stdin.read()
                    sys.stdout.write(data)
                    sys.stdout.flush()
                    sys.stderr.write(data)
                    sys.stderr.flush()
                wait_path = os.environ.get("FAKE_NPX_WAIT_FOR")
                while wait_path and not Path(wait_path).exists():
                    time.sleep(0.01)
                raise SystemExit(int(os.environ.get("FAKE_NPX_STATUS", "0")))
                """
            ),
            encoding="utf-8",
        )
        executable.chmod(0o755)
        record = home / "fake-npx-record.json"
        return {
            "PATH": str(directory) + os.pathsep + os.environ.get("PATH", ""),
            "FAKE_NPX_RECORD": str(record),
        }, record

    def wait_for_path(self, path, process=None, timeout=5):
        deadline = time.monotonic() + timeout
        while not path.exists() and time.monotonic() < deadline:
            if process is not None and process.poll() is not None:
                self.fail(f"process exited before creating {path}: {process.communicate()}")
            time.sleep(0.01)
        self.assertTrue(path.exists(), f"timed out waiting for {path}")

    def wait_for_pid_exit(self, pid, timeout=5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.01)
        self.fail(f"delegated child {pid} remained alive")

    def assert_fake_argv(self, record, expected):
        self.assertTrue(record.exists(), "fake npx was not invoked")
        payload = json.loads(record.read_text(encoding="utf-8"))
        self.assertEqual(payload["argv"], expected)
        return payload

    def assert_refused(self, result):
        self.assertEqual(result.returncode, 1, (result.stdout, result.stderr))

    def assert_parser_rejects(self, arguments):
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as raised:
                parser().parse_args(list(arguments))
        self.assertEqual(raised.exception.code, 2)

    def assert_invalid_name(self, name):
        with self.assertRaisesRegex(OperationalError, "invalid skillset name"):
            validate_name(name)

    def assert_invalid_layout_read_only(self, home):
        before = self.filesystem_snapshot(home)
        with self.assertRaises(OperationalError):
            validate_layout(home / ".agents")
        self.assertEqual(self.filesystem_snapshot(home), before)

    def doctor_findings(self, result, severity):
        prefix = f"skillset: {severity}:"
        self.assertNotIn(prefix, result.stdout)
        for line in result.stderr.splitlines():
            if line:
                self.assertTrue(
                    line.startswith(("skillset: error:", "skillset: warning:")),
                    line,
                )
        return [
            line for line in result.stderr.splitlines() if line.startswith(prefix)
        ]

    def assert_finding_line(self, lines, *fragments):
        lowered = [line.lower() for line in lines]
        expected = tuple(str(fragment).lower() for fragment in fragments)
        matches = [
            line for line in lowered if all(fragment in line for fragment in expected)
        ]
        self.assertEqual(len(matches), 1, (expected, lines))

    def assert_uninitialized_doctor_findings(self, result, root):
        errors = self.doctor_findings(result, "error")
        expected = (
            (root / ".skillset.lock", "lock", "missing"),
            (root / "skills", "alias", "missing"),
            (root / ".skill-lock.json", "alias", "missing"),
            (root / "active", "active", "missing"),
            (root / "skillsets", "skillsets", "missing"),
        )
        for fragments in expected:
            with self.subTest(finding=fragments):
                self.assert_finding_line(errors, *fragments)
        self.assertGreaterEqual(len(errors), len(expected))
        return errors

    def assert_no_doctor_findings(self, result):
        output = result.stdout + result.stderr
        self.assertNotIn("skillset: error:", output)
        self.assertNotIn("skillset: warning:", output)

    def test_help_includes_exact_supported_commands(self):
        result = self.run_cli("--help")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("create a skillset", result.stdout)
        self.assertNotIn("create an inactive skillset", result.stdout)
        command_group = re.search(r"\{([^}]+)\}", result.stdout)
        self.assertIsNotNone(command_group, result.stdout)
        self.assertEqual(
            set(command_group.group(1).split(",")),
            {
                "init",
                "create",
                "use",
                "rename",
                "remove",
                "codex",
                "claude",
                "augment",
                "skills",
                "list",
                "current",
                "show",
                "doctor",
                "completions",
            },
        )

    def test_in_process_cli_helper_restores_process_globals_after_parser_exit(self):
        original_environment = os.environ.copy()
        original_directory = os.getcwd()
        original_argv = sys.argv
        original_stdin = sys.stdin
        original_stdout = sys.stdout
        original_stderr = sys.stderr

        result = self.run_cli_in_process(
            "unknown-command",
            cwd=self.sandbox,
            extra_environment={"SKILLSET_IN_PROCESS_TEST": "command"},
        )

        self.assertEqual(result.returncode, 2)
        self.assertIn("usage: skillset", result.stderr)
        self.assertEqual(os.environ, original_environment)
        self.assertEqual(os.getcwd(), original_directory)
        self.assertIs(sys.argv, original_argv)
        self.assertIs(sys.stdin, original_stdin)
        self.assertIs(sys.stdout, original_stdout)
        self.assertIs(sys.stderr, original_stderr)

    def test_cli_module_imports_no_command_or_lock_modules(self):
        result = self.run_import_probe("--help")

        self.assertEqual(result["returncode"], 0)
        self.assertFalse(
            {
                "skillset.augment",
                "skillset.augment_discovery",
                "skillset.claude",
                "skillset.codex",
                "skillset.completions",
                "skillset.delegate",
                "skillset.doctor",
                "skillset.layout",
                "skillset.metadata",
                "skillset.operations",
            }
            & set(result["initial_modules"])
        )

    def test_help_and_parse_rejection_import_no_command_modules(self):
        for arguments, expected_returncode in (
            (("--help",), 0),
            (("unknown",), 2),
        ):
            with self.subTest(arguments=arguments):
                result = self.run_import_probe(*arguments)
                self.assertEqual(result["returncode"], expected_returncode)
                self.assertEqual(result["loaded_modules"], [])

    def test_completions_imports_only_completion_emitter(self):
        result = self.run_import_probe("completions", "bash")

        self.assertEqual(result["returncode"], 0)
        self.assertEqual(result["stderr"], "")
        self.assertIn("complete", result["stdout"])
        self.assertEqual(result["loaded_modules"], ["skillset.completions"])

    def test_list_imports_only_list_implementation_and_lock_helpers(self):
        self.initialize()

        result = self.run_import_probe("list")

        self.assertEqual(result["returncode"], 0)
        self.assertEqual(result["stderr"], "")
        self.assertEqual(
            result["loaded_modules"],
            ["skillset.layout", "skillset.metadata"],
        )

    def test_scoped_command_help_describes_each_default(self):
        for integration, directory in (
            ("codex", ".codex"),
            ("claude", ".claude"),
            ("augment", ".augment"),
        ):
            for command in ("enable", "disable"):
                with self.subTest(
                    integration=integration, command=command
                ):
                    result = self.run_cli_in_process(
                        integration, command, "--help"
                    )
                    self.assertEqual(
                        result.returncode, 0, result.stderr
                    )
                    self.assertIn(
                        f"~/{directory} directory (default)",
                        result.stdout,
                    )
            with self.subTest(integration=integration, command="list"):
                result = self.run_cli_in_process(integration, "list", "--help")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f"~/{directory} directory", result.stdout)
                self.assertNotIn(
                    f"~/{directory} directory (default)",
                    result.stdout,
                )

    def test_augment_skills_list_help_describes_available_flags(self):
        result = self.run_cli("augment", "skills", "list", "--help")

        self.assertEqual(result.returncode, 0, result.stderr)
        expected_help = {
            "--global": "filter effective winners from all User roots",
            "--local": "filter effective winners from all Workspace roots",
        }
        for option, description in expected_help.items():
            with self.subTest(option=option):
                self.assertIn(option, result.stdout)
                self.assertIn(description, result.stdout)
        self.assertIn("--verbose", result.stdout)
        self.assertNotIn("manage the global ~/.augment directory", result.stdout)

    def test_augment_skills_list_completion_descriptions_use_discovery_roots(self):
        for shell in ("zsh", "fish"):
            with self.subTest(shell=shell):
                result = self.run_cli("completions", shell)

                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(
                    "Filter effective winners from all User roots", result.stdout
                )
                self.assertIn(
                    "Filter effective winners from all Workspace roots", result.stdout
                )

    def test_completions_emit_deterministic_scripts_without_managed_state(self):
        before = self.filesystem_snapshot(self.home)
        for shell in ("bash", "zsh", "fish"):
            with self.subTest(shell=shell):
                first = self.run_cli_in_process("completions", shell)
                second = self.run_cli_in_process("completions", shell)
                self.assertEqual(first.returncode, 0, first.stderr)
                self.assertEqual(first.stderr, "")
                self.assertEqual(first.stdout, second.stdout)
                self.assertTrue(first.stdout.strip())
                self.assertTrue(first.stdout.endswith("\n"))
                self.assertFalse(first.stdout.endswith("\n\n"))
                self.assertIn("skillset", first.stdout)
        self.assertEqual(self.filesystem_snapshot(self.home), before)

    def test_completions_bypass_malformed_managed_state_without_mutation(self):
        self.root.mkdir()
        (self.root / "active").write_text(
            "not a managed symlink", encoding="utf-8"
        )
        before = self.filesystem_snapshot(self.home)

        result = self.run_cli("completions", "bash")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertIn("complete", result.stdout)
        self.assertEqual(self.filesystem_snapshot(self.home), before)

    def test_completion_scripts_include_the_complete_wrapper_grammar(self):
        commands = (
            "init", "create", "use", "rename", "remove", "list",
            "codex", "claude", "augment", "current", "show", "doctor", "skills",
            "completions",
        )
        for shell in ("bash", "zsh", "fish"):
            with self.subTest(shell=shell):
                script = self.run_cli("completions", shell).stdout
                for command in commands:
                    self.assertIn(command, script)
                options = (
                    ("-l help", "-l from", "-l use", "-l yes", "-l verbose", "-l fix")
                    if shell == "fish"
                    else ("--help", "--from", "--use", "--yes", "--verbose", "--fix")
                )
                for option in options:
                    self.assertIn(option, script)
                self.assertIn("skillset list", script)
                self.assertIn("2>/dev/null", script)

    def test_zsh_completion_uses_stateful_nested_parser_contract(self):
        generated = self.run_cli("completions", "zsh")

        self.assertEqual(generated.returncode, 0, generated.stderr)
        self.assertEqual(generated.stderr, "")
        script = generated.stdout
        self.assertIn('case "${words[1]}" in', script)
        self.assertNotIn('case "${words[2]}" in', script)
        self.assertIn("{-f,--from=}'[clone from an existing skillset]", script)
        self.assertNotIn("{-f,--from}'[clone from an existing skillset]", script)
        outer_parser, nested_parsers = script.split('case "${words[1]}" in', 1)
        self.assertIn("_arguments -S -C \\", outer_parser)
        self.assertEqual(outer_parser.count("_arguments"), 1)
        self.assertIn("'augment:", outer_parser)
        self.assertEqual(nested_parsers.count("_arguments"), 14)
        self.assertEqual(nested_parsers.count("_arguments -S"), 14)
        self.assertEqual(script.count("_arguments"), 15)
        self.assertEqual(script.count("_arguments -S"), 15)
        self.assertEqual(script.count("_arguments -S -C"), 1)
        self.assertIn('-A "-*"', outer_parser)
        self.assertEqual(nested_parsers.count("&& return 0"), 17)
        self.assertIn(
            "_describe -t options 'option' list_options && return 0",
            nested_parsers,
        )
        self.assertIn("skills) return 0 ;;", script)
        self.assertIn(
            'if [[ "${zsh_eval_context[-1]}" == loadautofunc ]]; then',
            script,
        )
        self.assertIn('_skillset "$@"', script)
        self.assertIn("else\n    compdef _skillset skillset\nfi", script)

    def test_bash_completion_is_contextual_and_uses_managed_names(self):
        bash = shutil.which("bash")
        self.assertIsNotNone(bash)
        self.initialize()
        self.make_set(self.root, "demo")
        generated = self.run_cli("completions", "bash")
        script = self.sandbox / "skillset.bash"
        script.write_text(generated.stdout, encoding="utf-8")
        environment = self.environment(
            extra={"PATH": f"{REPOSITORY_ROOT / 'bin'}:{os.environ.get('PATH', '')}"}
        )
        probe = r'''source "$1"
COMP_WORDS=(skillset sh); COMP_CWORD=1; _skillset_completion
printf 'top:%s\n' "${COMPREPLY[*]}"
COMP_WORDS=(skillset use d); COMP_CWORD=2; _skillset_completion
printf 'use:%s\n' "${COMPREPLY[*]}"
COMP_WORDS=(skillset create --from=d); COMP_CWORD=2; _skillset_completion
printf 'from:%s\n' "${COMPREPLY[*]}"
COMP_WORDS=(skillset create --from = d); COMP_CWORD=4; _skillset_completion
printf 'from-split:%s\n' "${COMPREPLY[*]}"
COMP_WORDS=(skillset create --from =); COMP_CWORD=3; _skillset_completion skillset '' --from
printf 'from-empty:%s\n' "${COMPREPLY[*]}"
COMP_WORDS=(skillset create --from d); COMP_CWORD=3; _skillset_completion
printf 'from-separated:%s\n' "${COMPREPLY[*]}"
COMP_WORDS=(skillset rename default n); COMP_CWORD=3; _skillset_completion
printf 'new:%s\n' "${#COMPREPLY[@]}"
COMP_WORDS=(skillset use -- -); COMP_CWORD=3; _skillset_completion
printf 'terminator:%s\n' "${#COMPREPLY[@]}"
COMP_WORDS=(skillset skills l); COMP_CWORD=2; _skillset_completion
printf 'skills:%s\n' "${#COMPREPLY[@]}"
COMP_WORDS=(skillset codex e); COMP_CWORD=2; _skillset_completion
printf 'codex-command:%s\n' "${COMPREPLY[*]}"
COMP_WORDS=(skillset codex enable d); COMP_CWORD=3; _skillset_completion
printf 'codex-enable:%s\n' "${COMPREPLY[*]}"
COMP_WORDS=(skillset codex enable --local d); COMP_CWORD=4; _skillset_completion
printf 'codex-local-enable:%s\n' "${COMPREPLY[*]}"
COMP_WORDS=(skillset codex enable --l); COMP_CWORD=3; _skillset_completion
printf 'codex-flag-before:%s\n' "${COMPREPLY[*]}"
COMP_WORDS=(skillset codex enable default --l); COMP_CWORD=4; _skillset_completion
printf 'codex-flag-after:%s\n' "${COMPREPLY[*]}"
COMP_WORDS=(skillset codex list --v); COMP_CWORD=3; _skillset_completion
printf 'codex-list:%s\n' "${COMPREPLY[*]}"
COMP_WORDS=(skillset claude e); COMP_CWORD=2; _skillset_completion
printf 'claude-command:%s\n' "${COMPREPLY[*]}"
COMP_WORDS=(skillset claude enable --local d); COMP_CWORD=4; _skillset_completion
printf 'claude-local-enable:%s\n' "${COMPREPLY[*]}"
COMP_WORDS=(skillset claude enable --l); COMP_CWORD=3; _skillset_completion
printf 'claude-flag-before:%s\n' "${COMPREPLY[*]}"
COMP_WORDS=(skillset claude enable default --l); COMP_CWORD=4; _skillset_completion
printf 'claude-flag-after:%s\n' "${COMPREPLY[*]}"
COMP_WORDS=(skillset claude enable -- ""); COMP_CWORD=4; _skillset_completion
printf 'claude-terminator:%s\n' "${COMPREPLY[*]}"
COMP_WORDS=(skillset claude list --v); COMP_CWORD=3; _skillset_completion
printf 'claude-list:%s\n' "${COMPREPLY[*]}"
COMP_WORDS=(skillset augment e); COMP_CWORD=2; _skillset_completion
printf 'augment-command:%s\n' "${COMPREPLY[*]}"
COMP_WORDS=(skillset augment enable --local d); COMP_CWORD=4; _skillset_completion
printf 'augment-enable-local:%s\n' "${COMPREPLY[*]}"
COMP_WORDS=(skillset augment disable --global d); COMP_CWORD=4; _skillset_completion
printf 'augment-disable-global:%s\n' "${COMPREPLY[*]}"
COMP_WORDS=(skillset augment enable --l); COMP_CWORD=3; _skillset_completion
printf 'augment-flag:%s\n' "${COMPREPLY[*]}"
COMP_WORDS=(skillset augment list --v); COMP_CWORD=3; _skillset_completion
printf 'augment-list-verbose:%s\n' "${COMPREPLY[*]}"
COMP_WORDS=(skillset augment list --g); COMP_CWORD=3; _skillset_completion
printf 'augment-list-global:%s\n' "${COMPREPLY[*]}"
COMP_WORDS=(skillset augment list --l); COMP_CWORD=3; _skillset_completion
printf 'augment-list-local:%s\n' "${COMPREPLY[*]}"
COMP_WORDS=(skillset augment skills l); COMP_CWORD=3; _skillset_completion
printf 'augment-skills:%s\n' "${COMPREPLY[*]}"
COMP_WORDS=(skillset augment skills list --v); COMP_CWORD=4; _skillset_completion
printf 'augment-skills-list:%s\n' "${COMPREPLY[*]}"
COMP_WORDS=(skillset augment skills list --g); COMP_CWORD=4; _skillset_completion
printf 'augment-skills-list-global:%s\n' "${COMPREPLY[*]}"
COMP_WORDS=(skillset augment skills list --l); COMP_CWORD=4; _skillset_completion
printf 'augment-skills-list-local:%s\n' "${COMPREPLY[*]}"'''
        result = subprocess.run(
            [bash, "-c", probe, "bash", str(script)],
            env=environment,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            result.stdout.splitlines(),
            [
                "top:show", "use:default demo",
                "from:--from=default --from=demo",
                "from-split:default demo", "from-empty:default demo",
                "from-separated:default demo", "new:0",
                "terminator:0", "skills:0", "codex-command:enable",
                "codex-enable:default demo", "codex-local-enable:default demo",
                "codex-flag-before:--local", "codex-flag-after:--local",
                "codex-list:--verbose", "claude-command:enable",
                "claude-local-enable:default demo",
                "claude-flag-before:--local",
                "claude-flag-after:--local",
                "claude-terminator:default demo", "claude-list:--verbose",
                "augment-command:enable", "augment-enable-local:default demo",
                "augment-disable-global:default demo", "augment-flag:--local",
                "augment-list-verbose:--verbose", "augment-list-global:--global",
                "augment-list-local:--local", "augment-skills:list",
                "augment-skills-list:--verbose",
                "augment-skills-list-global:--global",
                "augment-skills-list-local:--local",
            ],
        )

        project_cases = {}
        for command in ("enable", "disable", "list"):
            for words in (("--p",), ("default", "--p")) if command != "list" else (("--p",),):
                project_cases[("codex", command, *words)] = ["--project"]
            for scope in ("--project", "--global", "--local", "-g", "-l"):
                for words in ((scope, "--"), ("default", scope, "--")) if command != "list" else ((scope, "--"),):
                    project_cases[("codex", command, *words)] = ["--help", "--verbose"] if command == "list" else ["--help"]
            if command != "list":
                project_cases[("codex", command, "--project", "d")] = ["default", "demo"]
                project_cases[("codex", command, "--", "--p")] = []
                project_cases[("codex", command, "--project", "--", "d")] = ["default", "demo"]
        for command in ("enable", "disable", "list"):
            project_cases[("claude", command, "--p")] = ["--project"]
            project_cases[("claude", command, "--local", "--p")] = []
            project_cases[("augment", command, "--p")] = []
        project_cases[("claude", "enable", "--project", "d")] = ["default", "demo"]
        project_cases[("_project",)] = []
        commands = ['source "$1"']
        for words in project_cases:
            commands.append('COMP_WORDS=(skillset ' + ' '.join(words) + '); COMP_CWORD=' + str(len(words)) + '; _skillset_completion')
            commands.append('printf "[%s]\\n" "${COMPREPLY[*]}"')
        checked = subprocess.run([bash, "-c", "\n".join(commands), "bash", str(script)], env=environment, text=True, capture_output=True, check=False)
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertEqual(checked.stdout.splitlines(), ["[" + " ".join(expected) + "]" for expected in project_cases.values()])

    def test_fish_completion_is_contextual_and_uses_managed_names(self):
        fish = shutil.which("fish")
        if fish is None:
            self.skipTest("fish is not installed")
        self.initialize()
        self.make_set(self.root, "demo")
        generated = self.run_cli("completions", "fish")
        script = self.sandbox / "skillset.fish"
        script.write_text(generated.stdout, encoding="utf-8")
        completion_option_cases = {
            "skillset ": ("-h", "--help"),
            "skillset init ": ("-h", "--help"),
            "skillset create ": ("-h", "--help", "-f", "--from", "--manual", "--use"),
            "skillset use ": ("-h", "--help"),
            "skillset rename ": ("-h", "--help"),
            "skillset remove ": ("-h", "--help", "--yes"),
            "skillset list ": ("-h", "--help", "-v", "--verbose"),
            "skillset codex ": ("-h", "--help"),
            "skillset codex enable ": ("-h", "--help", "-g", "--global", "-l", "--local", "--project"),
            "skillset codex disable ": ("-h", "--help", "-g", "--global", "-l", "--local", "--project"),
            "skillset codex list ": ("-h", "--help", "-v", "--verbose", "-g", "--global", "-l", "--local", "--project"),
            "skillset claude ": ("-h", "--help"),
            "skillset claude enable ": ("-h", "--help", "-g", "--global", "-l", "--local"),
            "skillset claude disable ": ("-h", "--help", "-g", "--global", "-l", "--local"),
            "skillset claude list ": ("-h", "--help", "-v", "--verbose", "-g", "--global", "-l", "--local"),
            "skillset augment ": ("-h", "--help"),
            "skillset augment enable ": ("-h", "--help", "-g", "--global", "-l", "--local"),
            "skillset augment disable ": ("-h", "--help", "-g", "--global", "-l", "--local"),
            "skillset augment list ": ("-h", "--help", "-v", "--verbose", "-g", "--global", "-l", "--local"),
            "skillset augment skills ": ("-h", "--help"),
            "skillset augment skills list ": ("-h", "--help", "-v", "--verbose", "-g", "--global", "-l", "--local"),
            "skillset current ": ("-h", "--help"),
            "skillset show ": ("-h", "--help"),
            "skillset doctor ": ("-h", "--help", "--fix"),
            "skillset completions ": ("-h", "--help"),
        }
        stub_directory = self.sandbox / "completion-list-bin"
        stub_directory.mkdir()
        stub = stub_directory / "skillset"
        stub.write_text(
            "#!/bin/sh\n"
            "if [ \"$1\" = list ]; then\n"
            "    printf '%s\\n' '* default' 'demo'\n"
            "fi\n",
            encoding="utf-8",
        )
        stub.chmod(0o755)
        stub_environment = self.environment(extra={
            "PATH": f"{stub_directory}:{os.environ.get('PATH', '')}",
        })
        real_environment = self.environment(extra={
            "PATH": f"{REPOSITORY_ROOT / 'bin'}:{os.environ.get('PATH', '')}"
        })

        def batch_candidates(commandlines, environment):
            driver = r'''source $argv[1]
while read --local commandline
    printf '\x1eBEGIN\x1e\n'
    complete -C "$commandline"
    printf '\x1eEND\x1e\n'
end'''
            result = subprocess.run(
                [fish, "-c", driver, str(script)],
                env=environment,
                input="\n".join(commandlines) + "\n",
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stderr, "")
            frame = re.compile(r"\x1eBEGIN\x1e\n(.*?)\x1eEND\x1e\n", re.DOTALL)
            outputs = frame.findall(result.stdout)
            self.assertEqual(frame.sub("", result.stdout), "", result.stdout)
            self.assertEqual(len(outputs), len(commandlines), result.stdout)
            return {
                commandline: [line.split("\t", 1)[0] for line in output.splitlines()]
                for commandline, output in zip(commandlines, outputs, strict=True)
            }

        project_cases = {}
        for command in ("enable", "disable", "list"):
            project_cases[f"skillset codex {command} --p"] = ["--project"]
            if command != "list":
                project_cases[f"skillset codex {command} default --p"] = ["--project"]
                project_cases[f"skillset codex {command} --project d"] = ["default", "demo"]
                project_cases[f"skillset codex {command} -- --p"] = []
                project_cases[f"skillset codex {command} --project -- d"] = ["default", "demo"]
            for scope in ("--project", "--global", "--local", "-g", "-l"):
                project_cases[f"skillset codex {command} {scope} --"] = ["--help", "--verbose"] if command == "list" else ["--help"]
                if command != "list":
                    project_cases[f"skillset codex {command} default {scope} --"] = ["--help"]
        for command in ("enable", "disable", "list"):
            project_cases[f"skillset claude {command} --p"] = ["--project"]
            project_cases[f"skillset claude {command} --local --p"] = ["--help"]
            project_cases[f"skillset augment {command} --p"] = ["--help"]
        project_cases["skillset claude enable --project d"] = ["default", "demo"]
        project_cases["skillset _project"] = []
        static_commandlines = (
            "skillset sh", "skillset use d", "skillset create --from d",
            "skillset rename default n", "skillset skills l", "skillset codex ",
            "skillset codex e", "skillset codex enable d", "skillset codex list --v",
            "skillset claude e", "skillset claude enable d", "skillset claude list --v",
            "skillset augment ", "skillset augment e",
            "skillset augment disable --global d", "skillset augment enable --l",
            "skillset augment list --v", "skillset augment list --g",
            "skillset augment list --l", "skillset augment skills ",
            "skillset augment skills l", "skillset augment skills list --v",
            "skillset augment skills list ",
            *completion_option_cases,
            *project_cases,
        )
        static_candidates = batch_candidates(static_commandlines, stub_environment)
        real_candidates = batch_candidates(
            ("skillset augment enable --local d",), real_environment
        )

        self.assertIn("show", static_candidates["skillset sh"])
        self.assertEqual(static_candidates["skillset use d"], ["default", "demo"])
        self.assertEqual(static_candidates["skillset create --from d"], ["default", "demo"])
        self.assertIn("commandline -xpc", generated.stdout)
        self.assertNotIn("commandline -opc", generated.stdout)
        self.assertEqual(static_candidates["skillset rename default n"], [])
        self.assertEqual(static_candidates["skillset skills l"], [])
        self.assertEqual(
            static_candidates["skillset codex "],
            ["disable", "enable", "list", "-h", "--help"],
        )
        self.assertEqual(static_candidates["skillset codex e"], ["enable"])
        self.assertEqual(static_candidates["skillset codex enable d"], ["default", "demo"])
        self.assertEqual(static_candidates["skillset codex list --v"], ["--verbose"])
        self.assertEqual(static_candidates["skillset claude e"], ["enable"])
        self.assertEqual(static_candidates["skillset claude enable d"], ["default", "demo"])
        self.assertEqual(static_candidates["skillset claude list --v"], ["--verbose"])
        self.assertEqual(
            static_candidates["skillset augment "],
            ["disable", "enable", "list", "skills", "-h", "--help"],
        )
        self.assertEqual(static_candidates["skillset augment e"], ["enable"])
        self.assertEqual(
            real_candidates["skillset augment enable --local d"], ["default", "demo"]
        )
        self.assertEqual(
            static_candidates["skillset augment disable --global d"], ["default", "demo"]
        )
        self.assertEqual(static_candidates["skillset augment enable --l"], ["--local"])
        self.assertEqual(static_candidates["skillset augment list --v"], ["--verbose"])
        self.assertEqual(static_candidates["skillset augment list --g"], ["--global"])
        self.assertEqual(static_candidates["skillset augment list --l"], ["--local"])
        self.assertEqual(
            static_candidates["skillset augment skills "], ["list", "-h", "--help"]
        )
        self.assertEqual(static_candidates["skillset augment skills l"], ["list"])
        self.assertEqual(
            static_candidates["skillset augment skills list --v"], ["--verbose"]
        )
        self.assertEqual(
            set(static_candidates["skillset augment skills list "]),
            {"-h", "--help", "-v", "--verbose", "-g", "--global", "-l", "--local"},
        )

        for commandline, expected in project_cases.items():
            with self.subTest(commandline=commandline):
                self.assertEqual(static_candidates[commandline], expected)

        for commandline, options in completion_option_cases.items():
            with self.subTest(commandline=commandline):
                self.assertTrue(set(options).issubset(static_candidates[commandline]))

    def test_completion_name_lookup_discards_stdout_on_failure(self):
        stub_directory = self.sandbox / "failed-list-bin"
        stub_directory.mkdir()
        stub = stub_directory / "skillset"
        stub.write_text(
            "#!/bin/sh\nprintf '%s\\n' phantom\nexit 1\n", encoding="utf-8"
        )
        stub.chmod(0o755)
        environment = self.environment(extra={
            "PATH": f"{stub_directory}:{os.environ.get('PATH', '')}"
        })

        bash = shutil.which("bash")
        self.assertIsNotNone(bash)
        bash_script = self.sandbox / "failed-list.bash"
        bash_script.write_text(
            self.run_cli("completions", "bash").stdout, encoding="utf-8"
        )
        bash_probe = r'''source "$1"
COMP_WORDS=(skillset use p); COMP_CWORD=2; _skillset_completion
printf '%s\n' "${#COMPREPLY[@]}"'''
        bash_result = subprocess.run(
            [bash, "-c", bash_probe, "bash", str(bash_script)],
            env=environment,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(bash_result.returncode, 0, bash_result.stderr)
        self.assertEqual(bash_result.stdout, "0\n")

        zsh_script = self.run_cli("completions", "zsh").stdout
        self.assertIn(
            'output="$(command skillset list 2>/dev/null)" || return 0',
            zsh_script,
        )

        fish = shutil.which("fish")
        if fish is not None:
            fish_script = self.sandbox / "failed-list.fish"
            fish_script.write_text(
                self.run_cli("completions", "fish").stdout, encoding="utf-8"
            )
            fish_result = subprocess.run(
                [
                    fish, "-c", "source $argv[1]; complete -C 'skillset use p'",
                    str(fish_script),
                ],
                env=environment,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(fish_result.returncode, 0, fish_result.stderr)
            self.assertEqual(fish_result.stdout, "")

    def test_generated_completion_scripts_pass_available_shell_syntax_checks(self):
        checked = []
        for shell in ("bash", "zsh", "fish"):
            executable = shutil.which(shell)
            if executable is None:
                continue
            with self.subTest(shell=shell):
                generated = self.run_cli("completions", shell)
                checked.append(shell)
                self.assertEqual(generated.returncode, 0, generated.stderr)
                parsed = subprocess.run(
                    [executable, "-n"],
                    input=generated.stdout,
                    text=True,
                    capture_output=True,
                    check=False,
                )
                self.assertEqual(parsed.returncode, 0, parsed.stderr)
        self.assertIn("bash", checked)

    def test_generated_zsh_completion_script_passes_syntax_check(self):
        zsh = shutil.which("zsh")
        if zsh is None:
            self.skipTest("zsh is not installed")

        generated = self.run_cli("completions", "zsh")

        self.assertEqual(generated.returncode, 0, generated.stderr)
        self.assertEqual(generated.stderr, "")
        self.assertIn("'augment:", generated.stdout)
        self.assertIn("augment)", generated.stdout)
        augment_branch = generated.stdout.split("augment)", 1)[1].split(";;", 1)[0]
        for candidate in (
            "'enable:",
            "'disable:",
            "'list:",
            "'skills:",
            "'--help:show help'",
            "'--verbose:show skill inventory'",
            "'--global:list global Auggie skills'",
            "'--local:list local Auggie skills'",
        ):
            with self.subTest(candidate=candidate):
                self.assertIn(candidate, augment_branch)
        parsed = subprocess.run(
            [zsh, "-n"],
            input=generated.stdout,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(parsed.returncode, 0, parsed.stderr)

    def test_generated_zsh_completion_runs_on_first_autoload_call(self):
        zsh = shutil.which("zsh")
        if zsh is None:
            self.skipTest("zsh is not installed")
        generated = self.run_cli("completions", "zsh")
        completion_directory = self.sandbox / "zsh-completions"
        completion_directory.mkdir()
        (completion_directory / "_skillset").write_text(
            generated.stdout, encoding="utf-8"
        )
        probe = r'''fpath=("$1" $fpath)
autoload -Uz compinit
compinit -D
_arguments() { print -r -- first-autoload-call; return 0; }
_skillset'''

        result = subprocess.run(
            [zsh, "-f", "-c", probe, "zsh", str(completion_directory)],
            text=True,
            capture_output=True,
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "first-autoload-call\n")

    def test_generated_zsh_completion_behavior(self):
        zsh = shutil.which("zsh")
        if zsh is None:
            self.skipTest("zsh is not installed")
        self.initialize()
        self.make_set(self.root, "demo")
        generated = self.run_cli("completions", "zsh")
        self.assertEqual(generated.returncode, 0, generated.stderr)
        completion_directory = self.sandbox / "zsh-completions"
        completion_directory.mkdir()
        (completion_directory / "_skillset").write_text(
            generated.stdout, encoding="utf-8"
        )

        stub_directory = self.sandbox / "completion-list-bin"
        stub_directory.mkdir()
        stub = stub_directory / "skillset"
        stub.write_text(
            "#!/bin/sh\n"
            "if [ \"$1\" = list ]; then\n"
            "    printf '%s\\n' '* default' 'demo'\n"
            "fi\n",
            encoding="utf-8",
        )
        stub.chmod(0o755)
        stub_environment = self.environment(extra={
            "PATH": f"{stub_directory}:{os.environ.get('PATH', '')}",
        })
        real_environment = self.environment(extra={
            "PATH": f"{REPOSITORY_ROOT / 'bin'}:{os.environ.get('PATH', '')}",
        })

        def batch_outputs(cases, environment):
            master, slave = os.openpty()

            def attach_controlling_terminal():
                os.setsid()
                fcntl.ioctl(slave, termios.TIOCSCTTY, 0)

            process = subprocess.Popen(
                [zsh, "-f", "-i"],
                stdin=slave,
                stdout=slave,
                stderr=slave,
                env=environment,
                preexec_fn=attach_controlling_terminal,
            )
            os.close(slave)

            def read_until(*markers):
                output = b""
                deadline = time.monotonic() + 5
                while not any(marker in output for marker in markers):
                    ready, _write, _errors = select.select(
                        [master], [], [], max(0.0, deadline - time.monotonic())
                    )
                    self.assertTrue(ready, output.decode("utf-8", "replace"))
                    output += os.read(master, 4096)
                return output.decode("utf-8", "replace")

            outputs = {}
            try:
                setup = (
                    "PS1=$'\\x1e'\n"
                    f"fpath=({completion_directory} $fpath)\n"
                    "autoload -Uz compinit\n"
                    "compinit -D\n"
                )
                os.write(master, setup.encode("utf-8"))
                read_until(b"\x1e")
                for commandline, expected_output, _candidate in cases:
                    os.write(master, commandline.encode("utf-8") + b"\t\t")
                    outputs[commandline] = read_until(expected_output.encode("utf-8"))
                    os.write(master, b"\x03")
                    reset_output = read_until(b"\x07", b"\x1e")
                    if "\x1e" not in reset_output:
                        os.write(master, b"\n")
                        read_until(b"\x1e")
                os.write(master, b"exit 0\n")
            finally:
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
                os.close(master)

            self.assertEqual(process.returncode, 0)
            return outputs

        cases = (
            ("skillset augment e", "enable", "enable"),
            ("skillset augment --h", "--help", "--help"),
            ("skillset augment enable --local d", "default", "default"),
            ("skillset augment disable --global d", "default", "default"),
            ("skillset augment enable -- d", "default", "default"),
            ("skillset augment disable -- d", "default", "default"),
            ("skillset augment enable --l", "--local", "--local"),
            ("skillset augment list --v", "--verbose", "--verbose"),
            ("skillset augment list --g", "--global", "--global"),
            ("skillset augment list --l", "--local", "--local"),
            ("skillset augment skills l", "list", "list"),
            ("skillset augment skills --h", "--help", "--help"),
            (
                "skillset augment skills list --v",
                "--verbose",
                "--verbose",
            ),
            (
                "skillset augment skills list --g",
                "--global",
                "--global",
            ),
            (
                "skillset augment skills list --l",
                "--local",
                "--local",
            ),
            (
                "skillset augment skills list --global --l",
                "\x07",
                None,
            ),
            ("skillset augment skills list -- --v", "\x07", None),
        )
        project_cases = []
        for command in ("enable", "disable", "list"):
            project_cases.append((f"skillset codex {command} --p", "--project", "--project"))
            if command != "list":
                project_cases.extend((
                    (f"skillset codex {command} default --p", "--project", "--project"),
                    (f"skillset codex {command} --project d", "default", "default"),
                    (f"skillset codex {command} -- --p", "\x07", None),
                    (f"skillset codex {command} --project -- d", "default", "default"),
                ))
            for scope in ("--project", "--global", "--local", "-g", "-l"):
                for alternative in ("--p", "--g", "--l"):
                    project_cases.append((f"skillset codex {command} {scope} {alternative}", "\x07", None))
                if command != "list":
                    project_cases.append((f"skillset codex {command} default {scope} --p", "\x07", None))
        for command in ("enable", "disable", "list"):
            project_cases.extend((
                (f"skillset claude {command} --p", "--project", "--project"),
                (f"skillset claude {command} --local --p", "\x07", None),
                (f"skillset augment {command} --p", "\x07", None),
            ))
        project_cases.append(("skillset claude enable --project d", "default", "default"))
        project_cases.append(("skillset _project", "\x07", None))
        cases += tuple(project_cases)

        real_cases = (
            ("skillset augment enable --local d", "default", "default"),
        )
        static_cases = tuple(case for case in cases if case not in real_cases)
        static_outputs = batch_outputs(static_cases, stub_environment)
        real_outputs = batch_outputs(real_cases, real_environment)

        for commandline, expected_output, candidate in cases:
            with self.subTest(commandline=commandline):
                outputs = (
                    real_outputs
                    if commandline == "skillset augment enable --local d"
                    else static_outputs
                )
                output = outputs[commandline]
                if candidate is None:
                    self.assertNotIn("--verbose", output)
                    if commandline.startswith("skillset codex "):
                        for option in ("--project", "--global", "--local"):
                            if option not in commandline:
                                self.assertNotIn(option, output)
                else:
                    self.assertIn(candidate, output)
                if commandline in {
                    "skillset augment enable -- d",
                    "skillset augment disable -- d",
                }:
                    self.assertNotIn("--help", output)
                    self.assertNotIn("--global", output)
                    self.assertNotIn("--local", output)
                if commandline == "skillset augment skills list --global --l":
                    self.assertNotIn("--local", output)

    def test_doctor_accepts_healthy_state_without_mutation_or_findings(self):
        self.initialize()
        skills = self.root / "skillsets" / "default" / "skills"
        self.write_skill(skills, "alpha", """
            name: alpha
            description: healthy metadata
        """)
        self.write_lock(
            self.root / "skillsets" / "default" / ".skill-lock.json",
            {"version": 3, "skills": {"alpha": {}}, "dismissed": {}},
        )
        before = self.filesystem_snapshot(self.home)

        result = self.run_cli("doctor")

        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        self.assert_no_doctor_findings(result)
        self.assertEqual(self.filesystem_snapshot(self.home), before)

    def test_doctor_fix_creates_a_missing_empty_skillset_lockfile_after_confirmation(self):
        self.initialize()
        lockfile = self.root / "skillsets" / "default" / ".skill-lock.json"
        lockfile.unlink()

        result = self.run_cli("doctor", "--fix", input_text="yes\n")

        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        self.assertIn("Create these safe replacement files?", result.stderr)
        self.assertIn(str(lockfile), result.stderr)
        self.assertIn(f"skillset: repaired: created {lockfile}", result.stderr)
        self.assertEqual(json.loads(lockfile.read_text(encoding="utf-8")), EMPTY_LOCK)
        diagnosed = self.run_cli("doctor")
        self.assertEqual(diagnosed.returncode, 0, diagnosed.stderr)
        self.assert_no_doctor_findings(diagnosed)

    def test_doctor_fix_does_not_mutate_when_confirmation_is_declined(self):
        self.initialize()
        lockfile = self.root / "skillsets" / "default" / ".skill-lock.json"
        lockfile.unlink()
        before = self.filesystem_snapshot(self.home)

        result = self.run_cli("doctor", "--fix", input_text="no\n")

        self.assert_refused(result)
        self.assertIn("Proceed? [y/N]", result.stderr)
        self.assertIn("lockfile is missing", result.stderr)
        self.assertFalse(lockfile.exists())
        self.assertEqual(self.filesystem_snapshot(self.home), before)

    def test_doctor_fix_never_invents_lock_metadata_for_nonempty_skills(self):
        self.initialize()
        skills = self.root / "skillsets" / "default" / "skills"
        self.write_skill(skills, "existing", """
            name: existing
            description: retained without guessed lock metadata
        """)
        lockfile = self.root / "skillsets" / "default" / ".skill-lock.json"
        lockfile.unlink()

        result = self.run_cli("doctor", "--fix", input_text="yes\n")

        self.assert_refused(result)
        self.assertNotIn("Create these safe replacement files?", result.stderr)
        self.assertIn("lockfile is missing", result.stderr)
        self.assertFalse(lockfile.exists())

    def test_doctor_fix_recreates_a_missing_advisory_lock_after_confirmation(self):
        self.initialize()
        advisory_lock = self.root / ".skillset.lock"
        advisory_lock.unlink()

        result = self.run_cli("doctor", "--fix", input_text="y\n")

        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        self.assertIn(str(advisory_lock), result.stderr)
        self.assertIn(f"skillset: repaired: created {advisory_lock}", result.stderr)
        self.assertTrue(advisory_lock.is_file())

    def test_doctor_fix_restores_missing_configured_aliases_after_active_selection(self):
        external = self.sandbox / "configured-skillsets"
        (external / "default" / "skills").mkdir(parents=True)
        self.write_lock(external / "default" / ".skill-lock.json")
        (external / "personal" / "skills").mkdir(parents=True)
        self.write_lock(external / "personal" / ".skill-lock.json")
        self.write_config(self.home, external)

        result = self.run_cli("doctor", "--fix", input_text="personal\nyes\n")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Select the active skillset to restore:", result.stderr)
        self.assertIn("  personal", result.stderr)
        self.assertIn("Create these safe replacement files?", result.stderr)
        self.assertEqual(os.readlink(self.root / "skillsets"), str(external))
        self.assert_aliases(self.root, "personal")
        self.assertEqual(self.run_cli("doctor").returncode, 0)

    def test_doctor_fix_keeps_missing_configured_aliases_when_active_selection_is_cancelled(self):
        external = self.sandbox / "configured-skillsets"
        (external / "default" / "skills").mkdir(parents=True)
        self.write_lock(external / "default" / ".skill-lock.json")
        self.write_config(self.home, external)
        before = self.filesystem_snapshot(self.home)

        result = self.run_cli("doctor", "--fix", input_text="\n")

        self.assert_refused(result)
        self.assertIn("Select the active skillset to restore:", result.stderr)
        self.assertEqual(self.filesystem_snapshot(self.home), before)

    def test_doctor_aggregates_pristine_home_without_creating_agents_root(self):
        before = self.filesystem_snapshot(self.home)

        result = self.run_cli_in_process("doctor")

        self.assert_refused(result)
        self.assertEqual(result.stdout, "")
        self.assert_uninitialized_doctor_findings(result, self.root)
        self.assertEqual(self.doctor_findings(result, "warning"), [])
        self.assertEqual(self.filesystem_snapshot(self.home), before)

    def test_doctor_aggregates_existing_root_with_missing_advisory_lock(self):
        self.root.mkdir()
        before = self.filesystem_snapshot(self.home)

        result = self.run_cli_in_process("doctor")

        self.assert_refused(result)
        self.assertEqual(result.stdout, "")
        self.assert_uninitialized_doctor_findings(result, self.root)
        self.assertEqual(self.doctor_findings(result, "warning"), [])
        self.assertEqual(self.filesystem_snapshot(self.home), before)

    def test_doctor_refuses_non_directory_managed_roots_without_child_access(self):
        for index, kind in enumerate(("symlink", "regular-file")):
            with self.subTest(kind=kind):
                home = self.new_home(f"doctor-managed-root-{index}")
                root = home / ".agents"
                external_root = None
                if kind == "symlink":
                    external_home = self.new_home("doctor-external-layout")
                    external_root = self.make_managed_layout(external_home)
                    (external_root / ".skillset.lock").write_text("", encoding="utf-8")
                    self.write_skill(
                        external_root / "skillsets" / "default" / "skills",
                        "external-sentinel",
                        "name: external-sentinel\n"
                        "description: metadata beyond the managed-root boundary",
                    )
                    self.write_lock(
                        external_root / "skillsets" / "default" / ".skill-lock.json",
                        {
                            "version": 3,
                            "skills": {"external-sentinel": {}},
                            "dismissed": {},
                        },
                    )
                    root.symlink_to(external_root, target_is_directory=True)
                else:
                    root.write_bytes(b"not a managed directory\n")

                followed = self.sandbox / f"doctor-managed-root-followed-{index}"
                child_prefix = str(root) + os.sep
                fault = self.fault_environment(
                    f"""
                    import os
                    from pathlib import Path
                    marker = Path({str(followed)!r})
                    child_prefix = {child_prefix!r}
                    original_lstat = os.lstat
                    def guarded_lstat(path, *args, **kwargs):
                        candidate = os.fspath(path)
                        if isinstance(candidate, str) and candidate.startswith(child_prefix):
                            marker.write_text(candidate, encoding="utf-8")
                        return original_lstat(path, *args, **kwargs)
                    os.lstat = guarded_lstat
                    """
                )
                home_before = self.filesystem_snapshot(home)
                external_before = (
                    self.filesystem_snapshot(external_root)
                    if external_root is not None
                    else None
                )

                result = self.run_cli(
                    "doctor", home=home, extra_environment=fault
                )

                self.assert_refused(result)
                self.assertEqual(result.stdout, "")
                errors = self.doctor_findings(result, "error")
                self.assertEqual(len(errors), 1, errors)
                finding = errors[0].lower()
                self.assertIn(str(root).lower(), finding)
                self.assertIn("managed root", finding)
                self.assertIn("real directory", finding)
                self.assertEqual(self.doctor_findings(result, "warning"), [])
                self.assertNotIn("healthy", result.stderr.lower())
                self.assertNotIn("external-sentinel", result.stderr)
                self.assertNotIn("metadata beyond", result.stderr)
                self.assertFalse(followed.exists(), "doctor inspected a managed-root child")
                self.assertEqual(self.filesystem_snapshot(home), home_before)
                if external_root is not None:
                    self.assertEqual(
                        self.filesystem_snapshot(external_root), external_before
                    )

    def test_doctor_rejects_symlinked_skillsets_before_descendant_access(self):
        external_skillsets = self.sandbox / "external-skillsets"
        default = external_skillsets / "default"
        (default / "skills").mkdir(parents=True)
        self.write_skill(
            default / "skills",
            "external-sentinel",
            "name: external-sentinel\n"
            "description: metadata beyond the skillsets container boundary",
        )
        self.write_lock(
            default / ".skill-lock.json",
            {
                "version": 3,
                "skills": {"external-sentinel": {}},
                "dismissed": {},
            },
        )

        self.root.mkdir()
        (self.root / ".skillset.lock").write_text("", encoding="utf-8")
        skillsets = self.root / "skillsets"
        skillsets.symlink_to(external_skillsets, target_is_directory=True)
        (self.root / "active").symlink_to("skillsets/default")
        (self.root / "skills").symlink_to("active/skills")
        (self.root / ".skill-lock.json").symlink_to("active/.skill-lock.json")

        descendant_accessed = self.sandbox / "doctor-skillsets-descendant-accessed"
        descendant_prefix = str(skillsets) + os.sep
        fault = self.fault_environment(
            f"""
            import os
            from pathlib import Path
            marker = Path({str(descendant_accessed)!r})
            descendant_prefix = {descendant_prefix!r}
            original_lstat = os.lstat
            original_iterdir = Path.iterdir
            def guarded_lstat(path, *args, **kwargs):
                candidate = os.fsdecode(os.fspath(path))
                if candidate.startswith(descendant_prefix):
                    marker.write_text(candidate, encoding="utf-8")
                return original_lstat(path, *args, **kwargs)
            def guarded_iterdir(path, *args, **kwargs):
                candidate = os.fsdecode(os.fspath(path))
                if candidate == descendant_prefix.rstrip(os.sep):
                    marker.write_text(candidate, encoding="utf-8")
                return original_iterdir(path, *args, **kwargs)
            os.lstat = guarded_lstat
            Path.iterdir = guarded_iterdir
            """
        )
        home_before = self.filesystem_snapshot(self.home)
        external_before = self.filesystem_snapshot(external_skillsets)

        result = self.run_cli("doctor", extra_environment=fault)

        self.assert_refused(result)
        self.assertEqual(result.stdout, "")
        self.assertEqual(
            self.doctor_findings(result, "error"),
            [f"skillset: error: skillsets directory symlink is not allowed: {skillsets}"],
        )
        self.assertEqual(self.doctor_findings(result, "warning"), [])
        self.assertNotIn("external-sentinel", result.stdout + result.stderr)
        self.assertNotIn("metadata beyond", result.stdout + result.stderr)
        self.assertFalse(
            descendant_accessed.exists(),
            "doctor inspected a descendant beneath the symlinked skillsets container",
        )
        self.assertEqual(self.filesystem_snapshot(self.home), home_before)
        self.assertEqual(
            self.filesystem_snapshot(external_skillsets), external_before
        )

    def test_doctor_rejects_mismatched_configured_link_before_descendant_access(self):
        configured = self.sandbox / "configured-doctor-source"
        configured.mkdir()
        mismatched = self.sandbox / "mismatched-doctor-source"
        default = mismatched / "default"
        (default / "skills").mkdir(parents=True)
        self.write_skill(
            default / "skills",
            "external-sentinel",
            "name: external-sentinel\n"
            "description: metadata beyond a mismatched configured link",
        )
        self.write_lock(default / ".skill-lock.json")
        self.write_config(self.home, configured)
        (self.root / ".skillset.lock").write_text("", encoding="utf-8")
        skillsets = self.root / "skillsets"
        skillsets.symlink_to(mismatched, target_is_directory=True)
        (self.root / "active").symlink_to("skillsets/default")
        (self.root / "skills").symlink_to("active/skills")
        (self.root / ".skill-lock.json").symlink_to("active/.skill-lock.json")

        descendant_accessed = self.sandbox / "configured-link-descendant-accessed"
        descendant_prefix = str(skillsets) + os.sep
        fault = self.fault_environment(
            f"""
            import os
            from pathlib import Path
            marker = Path({str(descendant_accessed)!r})
            descendant_prefix = {descendant_prefix!r}
            original_lstat = os.lstat
            original_iterdir = Path.iterdir
            def guarded_lstat(path, *args, **kwargs):
                candidate = os.fsdecode(os.fspath(path))
                if candidate.startswith(descendant_prefix):
                    marker.write_text(candidate, encoding="utf-8")
                return original_lstat(path, *args, **kwargs)
            def guarded_iterdir(path, *args, **kwargs):
                candidate = os.fsdecode(os.fspath(path))
                if candidate == descendant_prefix.rstrip(os.sep):
                    marker.write_text(candidate, encoding="utf-8")
                return original_iterdir(path, *args, **kwargs)
            os.lstat = guarded_lstat
            Path.iterdir = guarded_iterdir
            """
        )
        home_before = self.filesystem_snapshot(self.home)
        configured_before = self.filesystem_snapshot(configured)
        mismatched_before = self.filesystem_snapshot(mismatched)

        result = self.run_cli("doctor", extra_environment=fault)

        self.assert_refused(result)
        self.assertIn(
            "configured skillsets link is noncanonical", result.stdout + result.stderr
        )
        self.assertNotIn("external-sentinel", result.stdout + result.stderr)
        self.assertNotIn("metadata beyond", result.stdout + result.stderr)
        self.assertFalse(descendant_accessed.exists())
        self.assertEqual(self.filesystem_snapshot(self.home), home_before)
        self.assertEqual(self.filesystem_snapshot(configured), configured_before)
        self.assertEqual(self.filesystem_snapshot(mismatched), mismatched_before)

    def test_doctor_rejects_structurally_invalid_configured_links_without_source_access(
        self,
    ):
        external = self.sandbox / "configured-link-structure-source"
        default = external / "default"
        (default / "skills").mkdir(parents=True)
        self.write_lock(default / ".skill-lock.json")
        source_prefix = str(external) + os.sep
        cases = (
            ("missing", None, "configured skillsets link is missing"),
            ("directory", "directory", "configured skillsets link must be a symlink"),
            ("file", "file", "configured skillsets link must be a symlink"),
        )

        for index, (label, entry_kind, expected) in enumerate(cases):
            with self.subTest(label=label):
                home = self.new_home(f"configured-link-structure-{index}")
                root = home / ".agents"
                self.write_config(home, external)
                (root / ".skillset.lock").write_text("", encoding="utf-8")
                skillsets = root / "skillsets"
                if entry_kind == "directory":
                    skillsets.mkdir()
                elif entry_kind == "file":
                    skillsets.write_text("not a link\n", encoding="utf-8")
                (root / "active").symlink_to("skillsets/default")
                (root / "skills").symlink_to("active/skills")
                (root / ".skill-lock.json").symlink_to("active/.skill-lock.json")

                descendant_accessed = (
                    self.sandbox / f"configured-structure-descendant-{index}"
                )
                fault = self.fault_environment(
                    f"""
                    import os
                    from pathlib import Path
                    marker = Path({str(descendant_accessed)!r})
                    source = {str(external)!r}
                    source_prefix = {source_prefix!r}
                    original_lstat = os.lstat
                    original_iterdir = Path.iterdir
                    def guarded_lstat(path, *args, **kwargs):
                        candidate = os.fsdecode(os.fspath(path))
                        if candidate.startswith(source_prefix):
                            marker.write_text(candidate, encoding="utf-8")
                        return original_lstat(path, *args, **kwargs)
                    def guarded_iterdir(path, *args, **kwargs):
                        candidate = os.fsdecode(os.fspath(path))
                        if candidate == source:
                            marker.write_text(candidate, encoding="utf-8")
                        return original_iterdir(path, *args, **kwargs)
                    os.lstat = guarded_lstat
                    Path.iterdir = guarded_iterdir
                    """
                )
                home_before = self.filesystem_snapshot(home)
                external_before = self.filesystem_snapshot(external)

                result = self.run_cli(
                    "doctor", home=home, extra_environment=fault
                )

                self.assert_refused(result)
                errors = self.doctor_findings(result, "error")
                self.assertEqual(len(errors), 1, errors)
                self.assertIn(expected, errors[0])
                self.assertEqual(self.doctor_findings(result, "warning"), [])
                self.assertFalse(
                    descendant_accessed.exists(),
                    "doctor inspected the configured source after link rejection",
                )
                self.assertEqual(self.filesystem_snapshot(home), home_before)
                self.assertEqual(
                    self.filesystem_snapshot(external), external_before
                )

    def test_doctor_reports_configured_link_permission_failures_without_source_access(
        self,
    ):
        external = self.sandbox / "configured-link-permission-source"
        default = external / "default"
        (default / "skills").mkdir(parents=True)
        self.write_lock(default / ".skill-lock.json")
        source_prefix = str(external) + os.sep
        cases = (
            ("lstat", "could not inspect skillsets directory"),
            ("readlink", "could not read configured skillsets link"),
        )

        for index, (failure, expected) in enumerate(cases):
            with self.subTest(failure=failure):
                home = self.new_home(f"configured-link-permission-{index}")
                root = home / ".agents"
                self.write_config(home, external)
                (root / ".skillset.lock").write_text("", encoding="utf-8")
                skillsets = root / "skillsets"
                skillsets.symlink_to(external, target_is_directory=True)
                (root / "active").symlink_to("skillsets/default")
                (root / "skills").symlink_to("active/skills")
                (root / ".skill-lock.json").symlink_to("active/.skill-lock.json")

                descendant_accessed = (
                    self.sandbox / f"configured-permission-descendant-{index}"
                )
                fault = self.fault_environment(
                    f"""
                    import errno
                    import os
                    from pathlib import Path
                    failure = {failure!r}
                    marker = Path({str(descendant_accessed)!r})
                    link = {str(skillsets)!r}
                    source = {str(external)!r}
                    source_prefix = {source_prefix!r}
                    original_lstat = os.lstat
                    original_readlink = os.readlink
                    original_path_lstat = Path.lstat
                    original_iterdir = Path.iterdir
                    def guarded_lstat(path, *args, **kwargs):
                        candidate = os.fsdecode(os.fspath(path))
                        if candidate == link and failure == "lstat":
                            raise PermissionError(
                                errno.EACCES, os.strerror(errno.EACCES), candidate
                            )
                        if candidate.startswith(source_prefix):
                            marker.write_text(candidate, encoding="utf-8")
                        return original_lstat(path, *args, **kwargs)
                    def guarded_path_lstat(path, *args, **kwargs):
                        candidate = os.fsdecode(os.fspath(path))
                        if candidate == link and failure == "lstat":
                            raise PermissionError(
                                errno.EACCES, os.strerror(errno.EACCES), candidate
                            )
                        if candidate.startswith(source_prefix):
                            marker.write_text(candidate, encoding="utf-8")
                        return original_path_lstat(path, *args, **kwargs)
                    def guarded_readlink(path, *args, **kwargs):
                        candidate = os.fsdecode(os.fspath(path))
                        if candidate == link and failure == "readlink":
                            raise PermissionError(
                                errno.EACCES, os.strerror(errno.EACCES), candidate
                            )
                        return original_readlink(path, *args, **kwargs)
                    def guarded_iterdir(path, *args, **kwargs):
                        candidate = os.fsdecode(os.fspath(path))
                        if candidate == source:
                            marker.write_text(candidate, encoding="utf-8")
                        return original_iterdir(path, *args, **kwargs)
                    os.lstat = guarded_lstat
                    os.readlink = guarded_readlink
                    Path.lstat = guarded_path_lstat
                    Path.iterdir = guarded_iterdir
                    """
                )
                home_before = self.filesystem_snapshot(home)
                external_before = self.filesystem_snapshot(external)

                result = self.run_cli(
                    "doctor", home=home, extra_environment=fault
                )

                self.assert_refused(result)
                errors = self.doctor_findings(result, "error")
                self.assertEqual(len(errors), 1, errors)
                self.assertIn(expected, errors[0])
                self.assertIn("Permission denied", errors[0])
                self.assertEqual(self.doctor_findings(result, "warning"), [])
                self.assertFalse(
                    descendant_accessed.exists(),
                    "doctor inspected the configured source after permission failure",
                )
                self.assertEqual(self.filesystem_snapshot(home), home_before)
                self.assertEqual(
                    self.filesystem_snapshot(external), external_before
                )

    def test_doctor_rejects_invalid_config_before_skillsets_descendant_access(self):
        external = self.sandbox / "invalid-config-doctor-source"
        default = external / "default"
        (default / "skills").mkdir(parents=True)
        self.write_skill(
            default / "skills",
            "external-sentinel",
            "name: external-sentinel\n"
            "description: metadata beyond an invalid configuration",
        )
        self.write_lock(default / ".skill-lock.json")
        cases = (
            ("malformed", "{not json\n", "invalid config"),
            (
                "wrong-version",
                json.dumps(
                    {"version": 2, "skillsets_directory": str(external)}
                )
                + "\n",
                "integer version 1",
            ),
        )

        for index, (label, raw_config, expected) in enumerate(cases):
            with self.subTest(label=label):
                home = self.new_home(f"invalid-doctor-config-{index}")
                root = home / ".agents"
                self.write_config(home, external, raw=raw_config)
                (root / ".skillset.lock").write_text("", encoding="utf-8")
                skillsets = root / "skillsets"
                skillsets.symlink_to(external, target_is_directory=True)
                (root / "active").symlink_to("skillsets/default")
                (root / "skills").symlink_to("active/skills")
                (root / ".skill-lock.json").symlink_to("active/.skill-lock.json")

                descendant_accessed = (
                    self.sandbox / f"invalid-config-descendant-accessed-{index}"
                )
                descendant_prefix = str(skillsets) + os.sep
                fault = self.fault_environment(
                    f"""
                    import os
                    from pathlib import Path
                    marker = Path({str(descendant_accessed)!r})
                    descendant_prefix = {descendant_prefix!r}
                    original_lstat = os.lstat
                    original_iterdir = Path.iterdir
                    def guarded_lstat(path, *args, **kwargs):
                        candidate = os.fsdecode(os.fspath(path))
                        if candidate.startswith(descendant_prefix):
                            marker.write_text(candidate, encoding="utf-8")
                        return original_lstat(path, *args, **kwargs)
                    def guarded_iterdir(path, *args, **kwargs):
                        candidate = os.fsdecode(os.fspath(path))
                        if candidate == descendant_prefix.rstrip(os.sep):
                            marker.write_text(candidate, encoding="utf-8")
                        return original_iterdir(path, *args, **kwargs)
                    os.lstat = guarded_lstat
                    Path.iterdir = guarded_iterdir
                    """
                )
                home_before = self.filesystem_snapshot(home)
                external_before = self.filesystem_snapshot(external)

                result = self.run_cli(
                    "doctor", home=home, extra_environment=fault
                )

                self.assert_refused(result)
                errors = self.doctor_findings(result, "error")
                self.assertEqual(len(errors), 1, errors)
                self.assertIn(expected, errors[0])
                self.assertNotIn(
                    "external-sentinel", result.stdout + result.stderr
                )
                self.assertNotIn("metadata beyond", result.stdout + result.stderr)
                self.assertFalse(
                    descendant_accessed.exists(),
                    "doctor inspected a descendant with invalid configuration",
                )
                self.assertEqual(self.filesystem_snapshot(home), home_before)
                self.assertEqual(
                    self.filesystem_snapshot(external), external_before
                )

    def test_doctor_aggregates_uninitialized_state_without_creating_files(self):
        self.root.mkdir()
        (self.root / ".skillset.lock").write_text("", encoding="utf-8")
        before = self.filesystem_snapshot(self.home)

        result = self.run_cli_in_process("doctor")

        self.assert_refused(result)
        errors = "\n".join(self.doctor_findings(result, "error")).lower()
        for component in ("skillsets", "active", "skills", ".skill-lock.json"):
            with self.subTest(component=component):
                self.assertIn(component, errors)
        self.assertGreaterEqual(len(self.doctor_findings(result, "error")), 4)
        self.assertEqual(self.filesystem_snapshot(self.home), before)

    def test_doctor_aggregates_partial_and_structurally_invalid_state(self):
        self.root.mkdir()
        (self.root / ".skillset.lock").write_text("", encoding="utf-8")
        skillsets = self.root / "skillsets"
        skillsets.mkdir()
        (self.root / "active").write_text("not an alias\n", encoding="utf-8")
        (self.root / "skills").symlink_to("skillsets/default/skills")
        (self.root / ".skillset-use.staging").write_text(
            "stale use state\n", encoding="utf-8"
        )
        (skillsets / ".skillset-create-orphan.staging").mkdir()

        default = skillsets / "default"
        default.mkdir()
        self.write_lock(default / ".skill-lock.json", raw="{malformed\n")
        self.make_set(
            self.root,
            "wrongversion",
            {"version": 2, "skills": {}, "dismissed": {}},
        )
        self.make_set(self.root, "Bad Name")
        external = self.home / "external-set"
        (external / "skills").mkdir(parents=True)
        self.write_lock(external / ".skill-lock.json")
        (skillsets / "linked").symlink_to(external, target_is_directory=True)
        before = self.filesystem_snapshot(self.home)

        result = self.run_cli_in_process("doctor")

        self.assert_refused(result)
        error_lines = self.doctor_findings(result, "error")
        expected_findings = (
            (default / "skills", "missing"),
            (default / ".skill-lock.json", "invalid"),
            (skillsets / "wrongversion" / ".skill-lock.json", "version"),
            (skillsets / "Bad Name", "invalid", "name"),
            (skillsets / "linked", "symlink"),
            (self.root / ".skillset-use.staging", "stale"),
            (skillsets / ".skillset-create-orphan.staging", "stale"),
            (self.root / "active", "symlink"),
            (self.root / "skills", "alias", "canonical"),
            (self.root / ".skill-lock.json", "alias", "missing"),
        )
        for fragments in expected_findings:
            with self.subTest(finding=fragments):
                self.assert_finding_line(error_lines, *fragments)
        self.assertGreaterEqual(len(error_lines), len(expected_findings))
        self.assertEqual(self.filesystem_snapshot(self.home), before)

    def test_doctor_reports_nonregular_advisory_locks_and_continues_diagnosis(self):
        cases = (
            ("symlink", "symlink"),
            ("directory", "regular"),
        )
        for index, (kind, reason) in enumerate(cases):
            with self.subTest(kind=kind):
                home = self.new_home(f"doctor-nonregular-lock-{index}")
                root = home / ".agents"
                root.mkdir()
                lock_path = root / ".skillset.lock"
                fault = None
                followed = None
                if kind == "symlink":
                    external = home / "external-lock"
                    external.write_bytes(b"must not be opened through the link")
                    lock_path.symlink_to("../external-lock")
                    followed = self.sandbox / "doctor-followed-lock-symlink"
                    identity = (external.stat().st_dev, external.stat().st_ino)
                    fault = self.fault_environment(
                        f"""
                        import fcntl
                        import os
                        from pathlib import Path
                        marker = Path({str(followed)!r})
                        external_identity = {identity!r}
                        original_flock = fcntl.flock
                        def guarded_flock(file, operation):
                            descriptor = file if isinstance(file, int) else file.fileno()
                            metadata = os.fstat(descriptor)
                            if (metadata.st_dev, metadata.st_ino) == external_identity:
                                marker.write_text("followed", encoding="utf-8")
                            return original_flock(file, operation)
                        fcntl.flock = guarded_flock
                        """
                    )
                else:
                    lock_path.mkdir()
                before = self.filesystem_snapshot(home)

                runner = (
                    self.run_cli_in_process if kind == "directory" else self.run_cli
                )
                result = runner(
                    "doctor", home=home, extra_environment=fault
                )

                self.assert_refused(result)
                errors = self.doctor_findings(result, "error")
                self.assert_finding_line(errors, lock_path, "lock", reason)
                for path, category in (
                    (root / "skills", "alias"),
                    (root / ".skill-lock.json", "alias"),
                    (root / "active", "active"),
                    (root / "skillsets", "skillsets"),
                ):
                    self.assert_finding_line(errors, path, category, "missing")
                if followed is not None:
                    self.assertFalse(followed.exists(), "doctor followed lock symlink")
                self.assertEqual(self.filesystem_snapshot(home), before)

    def test_doctor_diagnoses_noncanonical_aliases_and_active_targets(self):
        def relink(path, target):
            path.unlink()
            path.symlink_to(target)

        cases = (
            (
                "skills-alias",
                ("skills", "alias"),
                lambda root: relink(root / "skills", "skillsets/default/skills"),
            ),
            (
                "lock-alias",
                (".skill-lock.json", "alias"),
                lambda root: relink(
                    root / ".skill-lock.json",
                    "skillsets/default/.skill-lock.json",
                ),
            ),
            (
                "absolute-active",
                ("active", "canonical"),
                lambda root: relink(
                    root / "active", str(root / "skillsets" / "default")
                ),
            ),
            (
                "missing-active-target",
                ("active", "missing"),
                lambda root: relink(root / "active", "skillsets/missing"),
            ),
        )
        for index, (label, keywords, mutate) in enumerate(cases):
            with self.subTest(layout=label):
                home = self.new_home(f"doctor-alias-{index}")
                root = self.make_managed_layout(home)
                (root / ".skillset.lock").write_text("", encoding="utf-8")
                mutate(root)
                before = self.filesystem_snapshot(home)

                result = self.run_cli_in_process("doctor", home=home)

                self.assert_refused(result)
                errors = "\n".join(
                    self.doctor_findings(result, "error")
                ).lower()
                for keyword in keywords:
                    self.assertIn(keyword, errors)
                self.assertEqual(self.filesystem_snapshot(home), before)

    def test_doctor_reports_all_invalid_skill_metadata_as_errors(self):
        self.initialize()
        skills = self.root / "skillsets" / "default" / "skills"
        invalid_utf = skills / "invalid-utf"
        invalid_utf.mkdir()
        invalid_utf.joinpath("SKILL.md").write_bytes(
            b"---\nname: invalid-utf\ndescription: \xff\n---\n"
        )
        malformed = skills / "malformed-frontmatter"
        malformed.mkdir()
        malformed.joinpath("SKILL.md").write_text(
            "---\nname: malformed\ndescription: no closing delimiter\n",
            encoding="utf-8",
        )
        (skills / "missing-skill-file").mkdir()
        self.write_skill(skills, "valid-sibling", """
            name: valid-sibling
            description: valid metadata does not hide sibling errors
        """)
        self.write_lock(
            self.root / "skillsets" / "default" / ".skill-lock.json",
            {
                "version": 3,
                "skills": {
                    "invalid-utf": {},
                    "malformed-frontmatter": {},
                    "missing-skill-file": {},
                    "valid-sibling": {},
                },
                "dismissed": {},
            },
        )
        before = self.filesystem_snapshot(self.home)

        result = self.run_cli_in_process("doctor")

        self.assert_refused(result)
        errors = self.doctor_findings(result, "error")
        expected = {
            "invalid-utf": "utf",
            "malformed-frontmatter": "frontmatter",
            "missing-skill-file": "skill.md",
        }
        for directory, reason in expected.items():
            with self.subTest(directory=directory):
                self.assert_finding_line(errors, directory, reason)
        self.assertEqual(self.doctor_findings(result, "warning"), [])
        self.assertEqual(self.filesystem_snapshot(self.home), before)

    def test_doctor_lock_content_mismatches_are_warning_only_in_both_directions(self):
        self.initialize()
        skillset = self.root / "skillsets" / "default"
        self.write_skill(skillset / "skills", "directory-only", """
            name: directory-only
            description: installed without lock metadata
        """)
        self.write_lock(
            skillset / ".skill-lock.json",
            {"version": 3, "skills": {"lock-only": {}}, "dismissed": {}},
        )
        before = self.filesystem_snapshot(self.home)

        result = self.run_cli_in_process("doctor")

        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        self.assertEqual(self.doctor_findings(result, "error"), [])
        warnings = self.doctor_findings(result, "warning")
        self.assertEqual(len(warnings), 2, warnings)
        self.assert_finding_line(
            warnings, "directory-only", "installed", "missing", "lockfile"
        )
        self.assert_finding_line(
            warnings, "lock-only", "lockfile", "no real", "directory"
        )
        self.assertEqual(self.filesystem_snapshot(self.home), before)

    def test_doctor_escapes_terminal_controls_on_one_physical_line_per_finding(self):
        self.initialize()
        unsafe_name = "bad\x1b\u2028\u2029name"
        self.make_set(self.root, unsafe_name)
        before = self.filesystem_snapshot(self.home)

        result = self.run_cli_in_process("doctor")

        self.assert_refused(result)
        self.assertEqual(result.stdout, "")
        for raw in ("\x1b", "\u2028", "\u2029"):
            self.assertNotIn(raw, result.stderr)
        self.assertIn(r"bad\x1b\u2028\u2029name", result.stderr)
        errors = self.doctor_findings(result, "error")
        self.assertEqual(len(errors), 1, errors)
        self.assertEqual(result.stderr.splitlines(), errors)
        self.assertEqual(self.doctor_findings(result, "warning"), [])
        self.assertEqual(self.filesystem_snapshot(self.home), before)

    def test_doctor_ignores_regular_skill_entries_and_never_follows_skill_symlinks(self):
        self.initialize()
        skillset = self.root / "skillsets" / "default"
        skills = skillset / "skills"
        (skills / "ordinary-file").write_text("not a directory\n", encoding="utf-8")
        external = self.home / "external-skill"
        external.mkdir()
        external.joinpath("SKILL.md").write_text(
            "---\nname: external-secret\ndescription: must not be read\n---\n",
            encoding="utf-8",
        )
        (skills / "linked-directory").symlink_to(
            external, target_is_directory=True
        )
        linked_file = skills / "linked-skill-file"
        linked_file.mkdir()
        linked_file.joinpath("SKILL.md").symlink_to(external / "SKILL.md")
        self.write_lock(
            skillset / ".skill-lock.json",
            {
                "version": 3,
                "skills": {
                    "ordinary-file": {},
                    "linked-directory": {},
                    "linked-skill-file": {},
                },
                "dismissed": {},
            },
        )
        before = self.filesystem_snapshot(self.home)

        result = self.run_cli_in_process("doctor")

        self.assert_refused(result)
        errors = "\n".join(self.doctor_findings(result, "error")).lower()
        self.assertIn("linked-directory", errors)
        self.assertIn("linked-skill-file", errors)
        self.assertIn("symlink", errors)
        warnings = "\n".join(self.doctor_findings(result, "warning")).lower()
        self.assertIn("ordinary-file", warnings)
        self.assertNotIn("external-secret", result.stdout + result.stderr)
        self.assertEqual(self.filesystem_snapshot(self.home), before)

    def test_doctor_waits_for_advisory_lock_without_blind_sleep(self):
        self.initialize()
        attempted = self.sandbox / "doctor-lock-attempted"
        fault = self.fault_environment(
            f"""
            import fcntl
            from pathlib import Path
            marker = Path({str(attempted)!r})
            original_flock = fcntl.flock
            def marked_flock(file, operation):
                if operation & fcntl.LOCK_EX:
                    marker.write_text("attempted", encoding="utf-8")
                return original_flock(file, operation)
            fcntl.flock = marked_flock
            """
        )
        process = None
        with (self.root / ".skillset.lock").open("a+") as lock_file:
            fcntl.flock(lock_file, fcntl.LOCK_EX)
            process = self.popen_cli("doctor", extra_environment=fault)
            try:
                self.wait_for_path(attempted, process)
                self.assertIsNone(process.poll(), "doctor did not block on the lock")
            finally:
                fcntl.flock(lock_file, fcntl.LOCK_UN)
        try:
            stdout, stderr = process.communicate(timeout=5)
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=2)
        self.assertEqual(process.returncode, 0, (stdout, stderr))
        self.assert_no_doctor_findings(
            subprocess.CompletedProcess([], process.returncode, stdout, stderr)
        )

    def test_pristine_home_doctor_locks_home_directory_before_diagnosis(self):
        attempted = self.sandbox / "pristine-doctor-lock-attempted"
        fault = self.fault_environment(
            f"""
            import fcntl
            from pathlib import Path
            marker = Path({str(attempted)!r})
            original_flock = fcntl.flock
            def marked_flock(file, operation):
                if operation & fcntl.LOCK_EX:
                    marker.write_text("attempted", encoding="utf-8")
                return original_flock(file, operation)
            fcntl.flock = marked_flock
            """
        )
        before = self.filesystem_snapshot(self.home)
        home_fd = os.open(self.home, os.O_RDONLY | os.O_DIRECTORY)
        process = None
        try:
            fcntl.flock(home_fd, fcntl.LOCK_EX)
            process = self.popen_cli("doctor", extra_environment=fault)
            self.wait_for_path(attempted, process)
            self.assertIsNone(process.poll(), "doctor did not block on HOME")
            fcntl.flock(home_fd, fcntl.LOCK_UN)
            stdout, stderr = process.communicate(timeout=5)
        finally:
            fcntl.flock(home_fd, fcntl.LOCK_UN)
            os.close(home_fd)
            if process is not None and process.poll() is None:
                process.kill()
                process.communicate(timeout=2)

        result = subprocess.CompletedProcess([], process.returncode, stdout, stderr)
        self.assert_refused(result)
        self.assert_uninitialized_doctor_findings(result, self.root)
        self.assertEqual(self.filesystem_snapshot(self.home), before)

    def test_noninitializing_commands_share_invalid_layout_fail_fast_boundary(self):
        self.initialize()
        self.make_set(self.root, "victim")
        staging = self.root / ".skillset-use.staging"
        staging.write_text("common invalid state\n", encoding="utf-8")
        environment, record = self.fake_npx_environment()
        before = self.filesystem_snapshot(self.home)
        commands = (
            ("create", "new"),
            ("use", "default"),
            ("rename", "victim", "renamed"),
            ("remove", "victim", "--yes"),
            ("list",),
            ("codex", "list"),
            ("current",),
            ("show", "default"),
            ("skills", "list"),
        )

        for arguments in commands:
            with self.subTest(command=arguments[0]):
                result = self.run_cli(
                    *arguments, extra_environment=environment, input_text="yes\n"
                )
                self.assert_refused(result)
                self.assertIn(str(staging), result.stdout + result.stderr)
                self.assertNotIn("Remove skillset", result.stderr)
                self.assertEqual(self.filesystem_snapshot(self.home), before)
                self.assertFalse(record.exists(), f"{arguments[0]} invoked npx")

    def test_complete_command_workflow_and_managed_delegation(self):
        environment, record = self.fake_npx_environment()

        initialized = self.run_cli("init", "baseline")
        created = self.run_cli("create", "experiment")
        activated = self.run_cli("use", "experiment")
        listed = self.run_cli("list")
        current = self.run_cli("current")
        shown = self.run_cli("show", "experiment")
        renamed = self.run_cli("rename", "experiment", "trial")
        removed = self.run_cli("remove", "baseline", "--yes")
        delegated = self.run_cli(
            "skills", "list", "--json", extra_environment=environment
        )
        diagnosed = self.run_cli("doctor")

        for result in (
            initialized,
            created,
            activated,
            listed,
            current,
            shown,
            renamed,
            removed,
            delegated,
            diagnosed,
        ):
            self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        self.assertEqual(listed.stdout, "baseline\n* experiment\n")
        self.assertEqual(current.stdout, "experiment\n")
        self.assertEqual(shown.stdout, "No skills installed.\n")
        self.assert_aliases(self.root, "trial")
        self.assertFalse(os.path.lexists(self.root / "skillsets" / "baseline"))
        self.assert_fake_argv(record, ["skills", "list", "--json", "--global"])
        self.assert_no_doctor_findings(diagnosed)

    def test_list_sorts_set_names_and_marks_only_the_active_set(self):
        self.initialize("middle")
        self.make_set(self.root, "zeta")
        self.make_set(self.root, "alpha")

        result = self.run_cli_in_process("list")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "alpha\n* middle\nzeta\n")
        self.assertEqual(result.stderr, "")

    def test_codex_projection_preserves_then_removes_preexisting_canonical_link(self):
        from skillset import codex
        self.make_managed_layout(self.home)
        worktree = self.sandbox / "checkout"
        (worktree / ".codex" / "skills").mkdir(parents=True)
        link = worktree / ".codex" / "skills" / "default"
        target = str(self.root / "skillsets" / "default" / "skills")
        link.symlink_to(target + "/")
        codex.preflight_at(self.root, ("default",), worktree)
        self.assertEqual(codex.reconcile_at(self.root, ("default",), worktree), ())
        self.assertEqual(os.readlink(link), target + "/")
        self.assertEqual(codex.reconcile_at(
            self.root, ("default",), worktree, removing=True), ())
        self.assertFalse(os.path.lexists(link))
        self.assertTrue(link.parent.is_dir())

    def test_codex_projection_preflight_and_removal_do_not_create_containers(self):
        from skillset import codex
        worktree = self.sandbox / "checkout"
        worktree.mkdir()
        for partial in (False, True):
            with self.subTest(partial=partial):
                if partial:
                    (worktree / ".codex").mkdir()
                before = self.filesystem_snapshot(worktree)
                self.assertIsNone(codex.skills_directory_at(worktree))
                codex.preflight_at(self.root, ("default",), worktree)
                codex.preflight_at(self.root, ("default",), worktree, removing=True)
                self.assertEqual(codex.reconcile_at(
                    self.root, ("default",), worktree, removing=True), ())
                self.assertEqual(self.filesystem_snapshot(worktree), before)
        self.assertEqual(codex.reconcile_at(self.root, ("default",), worktree), ())
        self.assertEqual(os.readlink(worktree / ".codex" / "skills" / "default"),
                         str(self.root / "skillsets" / "default" / "skills"))
        self.assertFalse(self.root.exists())

    def test_codex_projection_preserves_unrelated_entries(self):
        from skillset import codex
        target = str(self.root / "skillsets" / "default" / "skills")
        for kind in ("relative", "different", "directory", "file"):
            with self.subTest(kind=kind):
                worktree = self.sandbox / kind
                skills = worktree / ".codex" / "skills"
                skills.mkdir(parents=True)
                link = skills / "default"
                if kind == "relative":
                    link.symlink_to(os.path.relpath(target, skills))
                elif kind == "different":
                    link.symlink_to(self.sandbox / "other")
                elif kind == "directory":
                    link.mkdir()
                else:
                    link.write_text("unrelated")
                before = self.filesystem_snapshot(worktree)
                self.assertFalse(codex.canonical_link_at(self.root, "default", worktree))
                with self.assertRaisesRegex(OperationalError, "entry already exists"):
                    codex.preflight_at(self.root, ("default",), worktree)
                errors = codex.reconcile_at(self.root, ("default",), worktree)
                self.assertEqual(len(errors), 1)
                self.assertIn(str(link), errors[0])
                codex.preflight_at(self.root, ("default",), worktree, removing=True)
                self.assertEqual(codex.reconcile_at(
                    self.root, ("default",), worktree, removing=True), ())
                self.assertEqual(self.filesystem_snapshot(worktree), before)

    def test_codex_projection_refuses_nonreal_containers(self):
        from skillset import codex
        for level in (".codex", "skills"):
            for kind in ("symlink", "file"):
                with self.subTest(level=level, kind=kind):
                    worktree = self.sandbox / (level + kind)
                    worktree.mkdir()
                    container = worktree / ".codex"
                    if level == "skills":
                        container.mkdir()
                        container /= "skills"
                    if kind == "symlink":
                        target = self.sandbox / (level + "target")
                        target.mkdir(exist_ok=True)
                        container.symlink_to(target)
                    else:
                        container.write_text("unrelated")
                    before = self.filesystem_snapshot(self.sandbox)
                    for removing in (False, True):
                        with self.assertRaisesRegex(OperationalError, "real directory"):
                            codex.preflight_at(self.root, ("default",), worktree,
                                               removing=removing)
                        errors = codex.reconcile_at(self.root, ("default",), worktree,
                                                    removing=removing)
                        self.assertEqual(len(errors), 1)
                        self.assertIn(str(container), errors[0])
                    self.assertEqual(self.filesystem_snapshot(self.sandbox), before)

    def test_codex_projection_removes_normalized_dangling_link_only_at_root(self):
        from skillset import codex
        worktree = self.sandbox / "checkout"
        nested = worktree / "nested"
        target = str(self.root / "skillsets" / "default" / "skills")
        for directory in (worktree, nested):
            skills = directory / ".codex" / "skills"
            skills.mkdir(parents=True)
            (skills / "default").symlink_to(target + "/../skills//")
        self.assertFalse(self.root.exists())
        self.assertTrue(codex.canonical_link_at(self.root, "default", worktree))
        codex.preflight_at(self.root, ("default",), worktree, removing=True)
        self.assertEqual(codex.reconcile_at(
            self.root, ("default",), worktree, removing=True), ())
        self.assertFalse(os.path.lexists(worktree / ".codex" / "skills" / "default"))
        self.assertEqual(os.readlink(nested / ".codex" / "skills" / "default"),
                         target + "/../skills//")
        self.assertTrue((worktree / ".codex" / "skills").is_dir())

    def test_codex_projection_continues_after_ordinary_link_errors(self):
        from skillset import codex
        worktree = self.sandbox / "checkout"
        skills = worktree / ".codex" / "skills"
        skills.mkdir(parents=True)
        failed = skills / "default"
        successful = skills / "personal"
        symlink = os.symlink

        def create(target, link):
            if link == failed:
                raise OSError("disk error")
            return symlink(target, link)

        with mock.patch("skillset.codex.os.symlink", side_effect=create):
            errors = codex.reconcile_at(self.root, ("default", "personal"), worktree)
        self.assertEqual(len(errors), 1)
        self.assertIn(str(failed), errors[0])
        self.assertIn("disk error", errors[0])
        self.assertFalse(os.path.lexists(failed))
        self.assertEqual(os.readlink(successful),
                         str(self.root / "skillsets" / "personal" / "skills"))
        failed.symlink_to(self.root / "skillsets" / "default" / "skills")
        unlink = Path.unlink

        def remove(link, *args, **kwargs):
            if link == failed:
                raise OSError("disk error")
            return unlink(link, *args, **kwargs)

        with mock.patch("pathlib.Path.unlink", new=remove):
            errors = codex.reconcile_at(self.root, ("default", "personal"), worktree,
                                        removing=True)
        self.assertEqual(len(errors), 1)
        self.assertIn(str(failed), errors[0])
        self.assertIn("disk error", errors[0])
        self.assertTrue(failed.is_symlink())
        self.assertFalse(os.path.lexists(successful))

    def test_codex_enable_disable_and_list_manage_only_canonical_links(self):
        self.initialize()
        self.make_set(self.root, "personal")
        codex_skills = self.home / ".codex" / "skills"
        codex_skills.mkdir(parents=True)
        (codex_skills / "unmanaged").mkdir()

        enabled = self.run_cli("codex", "enable", "personal")
        listed = self.run_cli_in_process("codex", "list")
        verbose = self.run_cli_in_process("codex", "list", "--verbose")

        link = codex_skills / "personal"
        self.assertEqual(enabled.returncode, 0, enabled.stderr)
        self.assertTrue(link.is_symlink())
        self.assertEqual(
            os.readlink(link), str(self.root / "skillsets" / "personal" / "skills")
        )
        self.assertEqual(listed.stdout, "[g] personal\n")
        self.assertEqual(
            verbose.stdout,
            "  SKILLSET     | SKILLS\n"
            "  -------------|------------\n"
            "  [g] personal | (no skills)\n",
        )

        enabled_active = self.run_cli_in_process("codex", "enable", "default")
        listed_active = self.run_cli_in_process("codex", "list")
        disabled = self.run_cli_in_process("codex", "disable", "personal")
        after_disable = self.run_cli_in_process("codex", "list")

        self.assertEqual(enabled_active.returncode, 0, enabled_active.stderr)
        self.assertEqual(listed_active.stdout, "[g] default\n[g] personal\n")
        self.assertEqual(disabled.returncode, 0, disabled.stderr)
        self.assertFalse(os.path.lexists(link))
        self.assertTrue((codex_skills / "unmanaged").is_dir())
        self.assertEqual(after_disable.stdout, "[g] default\n")

    def test_codex_operations_refuse_noncanonical_links_without_mutation(self):
        self.initialize()
        codex_skills = self.home / ".codex" / "skills"
        codex_skills.mkdir(parents=True)
        link = codex_skills / "default"
        link.symlink_to("/tmp/unmanaged-skills")
        before = self.filesystem_snapshot(self.home)

        for arguments in (("codex", "enable", "default"), ("codex", "disable", "default")):
            with self.subTest(arguments=arguments):
                result = self.run_cli_in_process(*arguments)
                self.assert_refused(result)
                self.assertEqual(self.filesystem_snapshot(self.home), before)

        listed = self.run_cli_in_process("codex", "list")
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertEqual(listed.stdout, "")

    def test_codex_list_and_disable_accept_an_absolute_link_with_trailing_slash(self):
        self.initialize()
        codex_skills = self.home / ".codex" / "skills"
        codex_skills.mkdir(parents=True)
        link = codex_skills / "default"
        link.symlink_to(str(self.root / "skillsets" / "default" / "skills") + "/")

        listed = self.run_cli_in_process("codex", "list")
        disabled = self.run_cli_in_process("codex", "disable", "default")

        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertEqual(listed.stdout, "[g] default\n")
        self.assertEqual(disabled.returncode, 0, disabled.stderr)
        self.assertFalse(os.path.lexists(link))

    def test_codex_local_scope_is_independent_and_visibly_labeled(self):
        self.initialize()
        self.make_set(self.root, "personal")
        project = self.sandbox / "project"
        project.mkdir()

        global_enabled = self.run_cli_in_process("codex", "enable", "default")
        local_enabled = self.run_cli_in_process(
            "codex", "enable", "-l", "personal", cwd=project
        )
        global_list = self.run_cli_in_process("codex", "list", "-g")
        local_list = self.run_cli_in_process("codex", "list", "-l", cwd=project)
        combined_list = self.run_cli_in_process("codex", "list", cwd=project)
        local_verbose = self.run_cli_in_process(
            "codex", "list", "--local", "--verbose", cwd=project
        )

        self.assertEqual(global_enabled.returncode, 0, global_enabled.stderr)
        self.assertEqual(local_enabled.returncode, 0, local_enabled.stderr)
        self.assertTrue((self.home / ".codex" / "skills" / "default").is_symlink())
        self.assertTrue((project / ".codex" / "skills" / "personal").is_symlink())
        self.assertEqual(global_list.stdout, "default\n")
        self.assertEqual(local_list.stdout, "personal\n")
        self.assertEqual(combined_list.stdout, "[g] default\n[l] personal\n")
        self.assertEqual(
            local_verbose.stdout,
            "  SKILLSET | SKILLS\n"
            "  ---------|------------\n"
            "  personal | (no skills)\n",
        )
        local_disabled = self.run_cli_in_process(
            "codex", "disable", "personal", "-l", cwd=project
        )
        self.assertEqual(local_disabled.returncode, 0, local_disabled.stderr)
        self.assertFalse(os.path.lexists(project / ".codex" / "skills" / "personal"))
        self.assertTrue((self.home / ".codex" / "skills" / "default").is_symlink())

    def test_codex_combined_list_colorizes_scope_labels_only(self):
        self.initialize()
        self.make_set(self.root, "personal")
        project = self.sandbox / "project-colored"
        project.mkdir()
        self.assertEqual(self.run_cli_in_process("codex", "enable", "default").returncode, 0)
        self.assertEqual(
            self.run_cli_in_process("codex", "enable", "personal", "-l", cwd=project).returncode,
            0,
        )

        combined = self.run_cli_tty("codex", "list", cwd=project)
        global_only = self.run_cli_tty("codex", "list", "-g", cwd=project)

        self.assertEqual(combined.returncode, 0, combined.stderr)
        self.assertIn("\x1b[36m[g]\x1b[0m default", combined.stdout)
        self.assertIn("\x1b[32m[l]\x1b[0m personal", combined.stdout)
        self.assertEqual(global_only.returncode, 0, global_only.stderr)
        self.assertNotIn("[g]", global_only.stdout)

    def test_codex_enabled_skillsets_must_be_disabled_before_rename_or_remove(self):
        self.initialize()
        self.make_set(self.root, "personal")
        self.assertEqual(self.run_cli_in_process("codex", "enable", "personal").returncode, 0)
        before = self.filesystem_snapshot(self.home)

        renamed = self.run_cli_in_process("rename", "personal", "renamed")
        removed = self.run_cli_in_process("remove", "personal", "--yes")

        self.assert_refused(renamed)
        self.assert_refused(removed)
        self.assertEqual(self.filesystem_snapshot(self.home), before)

    def test_augment_global_enable_flattens_skills_and_registers_the_set(self):
        self.initialize()
        personal = self.make_manual_set(self.root, "personal")
        skills = personal / "skills"
        alpha = self.write_skill(skills, "alpha-directory", """
            name: alpha
            description: Alpha skill
        """)
        malformed = skills / "malformed"
        malformed.mkdir()
        (skills / "ignored.txt").write_text("not a skill directory\n")

        enabled = self.run_cli("augment", "enable", "personal")
        listed = self.run_cli_in_process("augment", "list")
        verbose = self.run_cli_in_process("augment", "list", "--verbose")

        augment = self.home / ".augment"
        registration = augment / ".skillsets" / "personal"
        alpha_link = augment / "skills" / "alpha-directory"
        malformed_link = augment / "skills" / "malformed"
        self.assertEqual(enabled.returncode, 0, enabled.stderr)
        self.assertEqual(os.readlink(registration), str(skills))
        self.assertEqual(os.readlink(alpha_link), str(alpha))
        self.assertEqual(os.readlink(malformed_link), str(malformed))
        self.assertFalse(os.path.lexists(augment / "skills" / "personal"))
        self.assertFalse(os.path.lexists(augment / "skills" / "ignored.txt"))
        self.assertEqual(listed.stdout, "[g] personal [m]\n")
        self.assertIn("[g] personal [m]", verbose.stdout)
        self.assertIn("alpha", verbose.stdout)
        self.assertIn("malformed [invalid: missing SKILL.md]", verbose.stdout)

    def test_claude_global_enable_flattens_skills_and_registers_the_set(self):
        self.initialize()
        personal = self.make_manual_set(self.root, "personal")
        skills = personal / "skills"
        alpha = self.write_skill(skills, "alpha-directory", """
            name: alpha
            description: Alpha skill
        """)
        malformed = skills / "malformed"
        malformed.mkdir()
        (skills / "ignored.txt").write_text("not a skill directory\n")

        enabled = self.run_cli("claude", "enable", "personal")
        listed = self.run_cli_in_process("claude", "list")
        verbose = self.run_cli_in_process("claude", "list", "--verbose")

        claude = self.home / ".claude"
        registration = claude / ".skillsets" / "personal"
        alpha_link = claude / "skills" / "alpha-directory"
        malformed_link = claude / "skills" / "malformed"
        self.assertEqual(enabled.returncode, 0, enabled.stderr)
        self.assertEqual(os.readlink(registration), str(skills))
        self.assertEqual(os.readlink(alpha_link), str(alpha))
        self.assertEqual(os.readlink(malformed_link), str(malformed))
        self.assertFalse(os.path.lexists(claude / "skills" / "personal"))
        self.assertFalse(os.path.lexists(claude / "skills" / "ignored.txt"))
        self.assertEqual(listed.stdout, "[g] personal [m]\n")
        self.assertIn("[g] personal [m]", verbose.stdout)
        self.assertIn("alpha", verbose.stdout)
        self.assertIn("malformed [invalid: missing SKILL.md]", verbose.stdout)

    def test_claude_local_enable_is_exact_scoped_idempotent_and_reconciles(self):
        self.initialize()
        personal = self.make_set(self.root, "personal")
        skills = personal / "skills"
        alpha = self.write_skill(skills, "alpha", """
            name: alpha
            description: Alpha
        """)
        beta = self.write_skill(skills, "beta", """
            name: beta
            description: Beta
        """)
        project = self.sandbox / "project-claude"
        project.mkdir()

        first = self.run_cli_in_process(
            "claude", "enable", "personal", "-l", cwd=project
        )
        local = project / ".claude"
        registration = local / ".skillsets" / "personal"
        alpha_link = local / "skills" / "alpha"
        beta_link = local / "skills" / "beta"
        identities = {
            path: path.lstat().st_ino
            for path in (registration, alpha_link, beta_link)
        }
        second = self.run_cli_in_process(
            "claude", "enable", "--local", "personal", cwd=project
        )

        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(
            {path: path.lstat().st_ino for path in identities}, identities
        )
        self.assertFalse((self.home / ".claude").exists())

        gamma = self.write_skill(skills, "gamma", """
            name: gamma
            description: Gamma
        """)
        shutil.rmtree(beta)
        reconciled = self.run_cli_in_process(
            "claude", "enable", "personal", "--local", cwd=project
        )
        global_list = self.run_cli_in_process(
            "claude", "list", "--global", cwd=project
        )
        local_list = self.run_cli_in_process(
            "claude", "list", "--local", cwd=project
        )
        combined = self.run_cli_in_process("claude", "list", cwd=project)

        self.assertEqual(reconciled.returncode, 0, reconciled.stderr)
        self.assertEqual(os.readlink(alpha_link), str(alpha))
        self.assertFalse(os.path.lexists(beta_link))
        self.assertEqual(os.readlink(local / "skills" / "gamma"), str(gamma))
        self.assertEqual(global_list.stdout, "")
        self.assertEqual(local_list.stdout, "personal\n")
        self.assertEqual(combined.stdout, "[l] personal\n")

    def test_claude_lists_overlapping_global_and_local_registrations_and_deduplicates_home(self):
        self.initialize()
        source = self.root / "skillsets" / "default" / "skills"
        self.write_skill(source, "alpha", "name: alpha\ndescription: Alpha")
        project = self.sandbox / "claude-overlap"
        project.mkdir()
        self.assertEqual(
            self.run_cli_in_process("claude", "enable", "default").returncode,
            0,
        )
        self.assertEqual(
            self.run_cli_in_process(
                "claude", "enable", "default", "--local", cwd=project
            ).returncode,
            0,
        )

        combined = self.run_cli_in_process("claude", "list", cwd=project)
        from_home = self.run_cli_in_process("claude", "list", cwd=self.home)

        self.assertEqual(
            combined.stdout, "[g] default\n[l] default\n"
        )
        self.assertEqual(from_home.stdout, "[g] default\n")

    def test_claude_combined_list_deduplicates_aliased_home(self):
        physical_parent = self.sandbox / "claude-list-physical"
        physical_home = physical_parent / "home"
        physical_home.mkdir(parents=True)
        alias_parent = self.sandbox / "claude-list-alias"
        alias_parent.symlink_to(physical_parent, target_is_directory=True)
        alias_home = alias_parent / "home"
        root = self.initialize(home=alias_home)
        source = root / "skillsets" / "default" / "skills"
        self.write_skill(source, "alpha", "name: alpha\ndescription: Alpha")
        enabled = self.run_cli_in_process(
            "claude", "enable", "default", home=alias_home
        )

        listed = self.run_cli_in_process(
            "claude", "list", home=alias_home, cwd=physical_home
        )

        self.assertEqual(enabled.returncode, 0, enabled.stderr)
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertEqual(listed.stdout, "[g] default\n")

    def test_claude_enable_validates_scope_roots_before_deduplication(self):
        self.initialize()
        source = self.root / "skillsets" / "default" / "skills"
        self.write_skill(
            source, "alpha", "name: alpha\ndescription: Alpha"
        )
        project = self.sandbox / "claude-dangling-scope"
        project.mkdir()
        global_root = self.home / ".claude"
        local_root = project / ".claude"
        global_root.symlink_to(local_root, target_is_directory=True)
        before = self.filesystem_snapshot(self.sandbox)

        result = self.run_cli_in_process(
            "claude",
            "enable",
            "default",
            "--local",
            cwd=project,
        )

        self.assert_refused(result)
        self.assertIn(
            f"container must be a real directory: {global_root}",
            result.stderr,
        )
        self.assertEqual(self.filesystem_snapshot(self.sandbox), before)
        self.assertFalse(local_root.exists())

    def test_claude_enable_refuses_cross_scope_skill_name_collisions(self):
        for index, first_scope in enumerate(("global", "local")):
            with self.subTest(first_scope=first_scope):
                home = self.new_home(f"claude-cross-scope-enable-{index}")
                root = self.make_managed_layout(home)
                (root / ".skillset.lock").touch()
                global_source = root / "skillsets" / "default" / "skills"
                local_source = self.make_set(root, "project") / "skills"
                self.write_skill(
                    global_source,
                    "shared",
                    "name: shared\ndescription: Global",
                )
                self.write_skill(
                    local_source,
                    "shared",
                    "name: shared\ndescription: Local",
                )
                project = self.sandbox / f"claude-cross-scope-project-{index}"
                project.mkdir()
                if first_scope == "global":
                    first = self.run_cli_in_process(
                        "claude",
                        "enable",
                        "default",
                        home=home,
                        cwd=project,
                    )
                    before = self.filesystem_snapshot(home)
                    refused = self.run_cli_in_process(
                        "claude",
                        "enable",
                        "project",
                        "--local",
                        home=home,
                        cwd=project,
                    )
                    self.assertFalse((project / ".claude").exists())
                    self.assertEqual(
                        self.filesystem_snapshot(home), before
                    )
                else:
                    first = self.run_cli_in_process(
                        "claude",
                        "enable",
                        "project",
                        "--local",
                        home=home,
                        cwd=project,
                    )
                    before = self.filesystem_snapshot(project)
                    refused = self.run_cli_in_process(
                        "claude",
                        "enable",
                        "default",
                        home=home,
                        cwd=project,
                    )
                    self.assertFalse((home / ".claude").exists())
                    self.assertEqual(
                        self.filesystem_snapshot(project), before
                    )

                self.assertEqual(first.returncode, 0, first.stderr)
                self.assert_refused(refused)
                self.assertIn(
                    "skill name 'shared' conflicts across global and local scopes",
                    refused.stderr,
                )

    def test_claude_list_rejects_cross_scope_masking(self):
        home = self.new_home("claude-cross-scope-list")
        root = self.make_managed_layout(home)
        (root / ".skillset.lock").touch()
        global_source = root / "skillsets" / "default" / "skills"
        local_source = self.make_set(root, "project") / "skills"
        self.write_skill(
            global_source,
            "shared",
            "name: shared\ndescription: Global",
        )
        self.write_skill(
            local_source,
            "shared",
            "name: shared\ndescription: Local",
        )
        project = self.sandbox / "claude-cross-scope-list-project"
        elsewhere = self.sandbox / "claude-cross-scope-list-elsewhere"
        project.mkdir()
        elsewhere.mkdir()
        local_enabled = self.run_cli_in_process(
            "claude",
            "enable",
            "project",
            "--local",
            home=home,
            cwd=project,
        )
        global_enabled = self.run_cli_in_process(
            "claude",
            "enable",
            "default",
            home=home,
            cwd=elsewhere,
        )

        self.assertEqual(local_enabled.returncode, 0, local_enabled.stderr)
        self.assertEqual(global_enabled.returncode, 0, global_enabled.stderr)
        for arguments in (
            ("claude", "list"),
            ("claude", "list", "--global"),
            ("claude", "list", "--local"),
        ):
            with self.subTest(arguments=arguments):
                listed = self.run_cli_in_process(
                    *arguments,
                    home=home,
                    cwd=project,
                )
                self.assert_refused(listed)
                self.assertEqual(listed.stdout, "")
                self.assertIn(
                    "skill name 'shared' conflicts across global and local scopes",
                    listed.stderr,
                )

    def test_claude_enable_refuses_source_symlinks_and_collisions_before_mutation(self):
        for index, collision_kind in enumerate(("file", "directory", "relative", "absolute")):
            with self.subTest(collision=collision_kind):
                home = self.new_home(f"claude-collision-{index}")
                root = self.make_managed_layout(home)
                (root / ".skillset.lock").touch()
                source = root / "skillsets" / "default" / "skills"
                self.write_skill(source, "alpha", """
                    name: alpha
                    description: Alpha
                """)
                claude_skills = home / ".claude" / "skills"
                claude_skills.mkdir(parents=True)
                collision = claude_skills / "alpha"
                if collision_kind == "file":
                    collision.write_text("keep\n")
                elif collision_kind == "directory":
                    collision.mkdir()
                elif collision_kind == "relative":
                    collision.symlink_to("../somewhere")
                else:
                    collision.symlink_to("/tmp/unrelated")
                before = self.filesystem_snapshot(home)

                result = self.run_cli_in_process(
                    "claude", "enable", "default", home=home
                )

                self.assert_refused(result)
                self.assertEqual(self.filesystem_snapshot(home), before)
                self.assertFalse(
                    os.path.lexists(home / ".claude" / ".skillsets" / "default")
                )

        home = self.new_home("claude-source-symlink")
        root = self.make_managed_layout(home)
        (root / ".skillset.lock").touch()
        source = root / "skillsets" / "default" / "skills"
        (source / "linked").symlink_to(self.sandbox)
        before = self.filesystem_snapshot(home)

        result = self.run_cli_in_process("claude", "enable", "default", home=home)

        self.assert_refused(result)
        self.assertIn("must not be a symlink", result.stderr)
        self.assertEqual(self.filesystem_snapshot(home), before)
        self.assertFalse((home / ".claude").exists())

    def test_claude_local_enable_refuses_projection_roots_inside_source(self):
        for index, nested in enumerate((False, True)):
            with self.subTest(nested=nested):
                home = self.new_home(f"claude-source-overlap-{index}")
                root = self.make_managed_layout(home)
                (root / ".skillset.lock").touch()
                source = root / "skillsets" / "default" / "skills"
                alpha = self.write_skill(source, "alpha", """
                    name: alpha
                    description: Alpha
                """)
                working_directory = alpha if nested else source
                before = self.filesystem_snapshot(home)

                result = self.run_cli_in_process(
                    "claude",
                    "enable",
                    "default",
                    "--local",
                    home=home,
                    cwd=working_directory,
                )

                self.assert_refused(result)
                self.assertIn(
                    "local projection must not be rooted inside its skill source",
                    result.stderr,
                )
                self.assertEqual(self.filesystem_snapshot(home), before)
                self.assertFalse(
                    os.path.lexists(working_directory / ".claude")
                )

        physical_parent = self.sandbox / "claude-source-physical"
        physical_home = physical_parent / "home"
        physical_home.mkdir(parents=True)
        alias_parent = self.sandbox / "claude-source-alias"
        alias_parent.symlink_to(physical_parent, target_is_directory=True)
        alias_home = alias_parent / "home"
        root = self.make_managed_layout(physical_home)
        (root / ".skillset.lock").touch()
        source = root / "skillsets" / "default" / "skills"
        self.write_skill(
            source,
            "alpha",
            "name: alpha\ndescription: Alpha",
        )
        before = self.filesystem_snapshot(physical_home)

        result = self.run_cli_in_process(
            "claude",
            "enable",
            "default",
            "--local",
            home=alias_home,
            cwd=source,
        )

        self.assert_refused(result)
        self.assertIn(
            "local projection must not be rooted inside its skill source",
            result.stderr,
        )
        self.assertEqual(self.filesystem_snapshot(physical_home), before)
        self.assertFalse(os.path.lexists(source / ".claude"))

    def test_claude_ownership_requires_matching_basename_and_preserves_aliases(self):
        self.initialize()
        source = self.root / "skillsets" / "default" / "skills"
        alpha = self.write_skill(source, "alpha", """
            name: alpha
            description: Alpha
        """)
        enabled = self.run_cli_in_process("claude", "enable", "default")
        self.assertEqual(enabled.returncode, 0, enabled.stderr)
        claude_skills = self.home / ".claude" / "skills"
        alias = claude_skills / "alpha-alias"
        alias.symlink_to(alpha)

        shutil.rmtree(alpha)
        reconciled = self.run_cli_in_process("claude", "enable", "default")
        disabled = self.run_cli_in_process("claude", "disable", "default")

        self.assertEqual(reconciled.returncode, 0, reconciled.stderr)
        self.assertFalse(os.path.lexists(claude_skills / "alpha"))
        self.assertTrue(alias.is_symlink())
        self.assertEqual(disabled.returncode, 0, disabled.stderr)
        self.assertTrue(alias.is_symlink())
        self.assertTrue((self.home / ".claude").is_dir())
        self.assertTrue((self.home / ".claude" / ".skillsets").is_dir())
        self.assertTrue(claude_skills.is_dir())

    def test_claude_enable_adopts_only_exact_canonical_links(self):
        self.initialize()
        source = self.root / "skillsets" / "default" / "skills"
        alpha = self.write_skill(source, "alpha", """
            name: alpha
            description: Alpha
        """)
        claude_skills = self.home / ".claude" / "skills"
        claude_skills.mkdir(parents=True)
        adopted = claude_skills / "alpha"
        adopted.symlink_to(str(alpha) + "///")
        inode = adopted.lstat().st_ino

        enabled = self.run_cli_in_process("claude", "enable", "default")

        self.assertEqual(enabled.returncode, 0, enabled.stderr)
        self.assertEqual(adopted.lstat().st_ino, inode)
        self.assertTrue(
            (self.home / ".claude" / ".skillsets" / "default").is_symlink()
        )

        self.assertEqual(
            self.run_cli_in_process("claude", "disable", "default").returncode,
            0,
        )
        interior = claude_skills / "alpha"
        interior.symlink_to(str(source) + "/./alpha")
        before = self.filesystem_snapshot(self.home)
        refused = self.run_cli_in_process("claude", "enable", "default")
        self.assert_refused(refused)
        self.assertEqual(self.filesystem_snapshot(self.home), before)

    def test_claude_skillsets_coexist_or_collide_by_direct_skill_name(self):
        self.initialize()
        first = self.make_set(self.root, "first") / "skills"
        second = self.make_set(self.root, "second") / "skills"
        self.write_skill(first, "alpha", "name: alpha\ndescription: Alpha")
        self.write_skill(second, "beta", "name: beta\ndescription: Beta")
        self.assertEqual(
            self.run_cli_in_process("claude", "enable", "first").returncode,
            0,
        )
        self.assertEqual(
            self.run_cli_in_process("claude", "enable", "second").returncode,
            0,
        )
        self.assertEqual(
            self.run_cli_in_process("claude", "list").stdout,
            "[g] first\n[g] second\n",
        )

        conflict = self.write_skill(second, "alpha", """
            name: other-alpha
            description: Conflicting directory name
        """)
        before = self.filesystem_snapshot(self.home / ".claude")
        refused = self.run_cli_in_process("claude", "enable", "second")
        self.assert_refused(refused)
        self.assertEqual(
            self.filesystem_snapshot(self.home / ".claude"), before
        )
        self.assertTrue(conflict.is_dir())

    def test_claude_disable_recovers_dangling_links_after_source_removal(self):
        self.initialize()
        personal = self.make_set(self.root, "personal")
        source = personal / "skills"
        self.write_skill(source, "alpha", "name: alpha\ndescription: Alpha")
        self.assertEqual(
            self.run_cli_in_process("claude", "enable", "personal").returncode,
            0,
        )
        shutil.rmtree(personal)

        disabled = self.run_cli_in_process("claude", "disable", "personal")

        self.assertEqual(disabled.returncode, 0, disabled.stderr)
        self.assertFalse(
            os.path.lexists(self.home / ".claude" / "skills" / "alpha")
        )
        self.assertFalse(
            os.path.lexists(
                self.home / ".claude" / ".skillsets" / "personal"
            )
        )

    def test_claude_first_enable_classifies_directory_creation_interrupts(self):
        for directory_name in (".claude", "skills", ".skillsets"):
            for phase in ("before", "after"):
                with self.subTest(
                    directory=directory_name, phase=phase
                ):
                    suffix = directory_name.replace(".", "dot")
                    home = self.new_home(
                        f"claude-mkdir-{suffix}-{phase}"
                    )
                    root = self.initialize(home=home)
                    source = root / "skillsets" / "default" / "skills"
                    self.write_skill(
                        source,
                        "alpha",
                        "name: alpha\ndescription: Alpha",
                    )
                    claude = home / ".claude"
                    target = (
                        claude
                        if directory_name == ".claude"
                        else claude / directory_name
                    )
                    fault = self.fault_environment(f"""
                        import os
                        original_mkdir = os.mkdir
                        interrupted = False
                        def interrupt_directory_creation(path, *args, **kwargs):
                            global interrupted
                            matches = (
                                os.fspath(path) == {str(claude)!r}
                                if {directory_name == ".claude"!r}
                                else (
                                    os.fspath(path) == {directory_name!r}
                                    and kwargs.get("dir_fd") is not None
                                )
                            )
                            if matches and not interrupted:
                                interrupted = True
                                if {phase == "before"!r}:
                                    raise KeyboardInterrupt()
                                original_mkdir(path, *args, **kwargs)
                                raise KeyboardInterrupt()
                            return original_mkdir(path, *args, **kwargs)
                        os.mkdir = interrupt_directory_creation
                    """)

                    interrupted = self.run_cli(
                        "claude",
                        "enable",
                        "default",
                        home=home,
                        extra_environment=fault,
                    )

                    self.assertEqual(
                        interrupted.returncode, 130, interrupted.stderr
                    )
                    if directory_name == ".claude" and phase == "before":
                        self.assertEqual(
                            interrupted.stderr, "skillset: interrupted\n"
                        )
                        self.assertFalse(os.path.lexists(claude))
                    else:
                        self.assertIn(
                            str(claude / ".skillsets" / "default"),
                            interrupted.stderr,
                        )
                        self.assertIn(str(source), interrupted.stderr)
                        self.assertIn(
                            str(claude / "skills"), interrupted.stderr
                        )
                        self.assertIn(
                            "skillset claude enable default",
                            interrupted.stderr,
                        )
                        self.assertTrue(claude.is_dir())
                    if phase == "after":
                        self.assertTrue(target.is_dir())

                    recovered = self.run_cli(
                        "claude", "enable", "default", home=home
                    )
                    self.assertEqual(
                        recovered.returncode, 0, recovered.stderr
                    )
                    self.assertTrue(
                        (claude / "skills" / "alpha").is_symlink()
                    )

    def test_claude_interrupted_registration_creation_reports_and_recovers(self):
        self.initialize()
        source = self.root / "skillsets" / "default" / "skills"
        self.write_skill(source, "alpha", "name: alpha\ndescription: Alpha")
        target = str(source)
        fault = self.fault_environment(f"""
            import os
            original_symlink = os.symlink
            def interrupt_after_registration(target, name, *args, **kwargs):
                result = original_symlink(target, name, *args, **kwargs)
                if target == {target!r} and name == "default":
                    raise KeyboardInterrupt()
                return result
            os.symlink = interrupt_after_registration
        """)

        interrupted = self.run_cli(
            "claude", "enable", "default", extra_environment=fault
        )

        registration = self.home / ".claude" / ".skillsets" / "default"
        projected = self.home / ".claude" / "skills" / "alpha"
        self.assertEqual(interrupted.returncode, 130, interrupted.stderr)
        self.assertIn("link was created", interrupted.stderr)
        self.assertIn("skillset claude enable default", interrupted.stderr)
        self.assertTrue(registration.is_symlink())
        self.assertFalse(os.path.lexists(projected))

        recovered = self.run_cli("claude", "enable", "default")
        self.assertEqual(recovered.returncode, 0, recovered.stderr)
        self.assertTrue(projected.is_symlink())

    def test_claude_interrupted_scope_repair_reports_and_recovers(self):
        self.initialize()
        source = self.root / "skillsets" / "default" / "skills"
        self.write_skill(source, "alpha", "name: alpha\ndescription: Alpha")
        self.assertEqual(
            self.run_cli("claude", "enable", "default").returncode, 0
        )
        claude = self.home / ".claude"
        registration = claude / ".skillsets" / "default"
        projection = claude / "skills"
        shutil.rmtree(projection)
        fault = self.fault_environment("""
            import os
            original_mkdir = os.mkdir
            def interrupt_after_scope_repair(path, *args, **kwargs):
                result = original_mkdir(path, *args, **kwargs)
                if path == "skills" and kwargs.get("dir_fd") is not None:
                    raise KeyboardInterrupt()
                return result
            os.mkdir = interrupt_after_scope_repair
        """)

        interrupted = self.run_cli(
            "claude", "enable", "default", extra_environment=fault
        )

        self.assertEqual(interrupted.returncode, 130, interrupted.stderr)
        self.assertIn(str(registration), interrupted.stderr)
        self.assertIn(str(source), interrupted.stderr)
        self.assertIn(str(projection), interrupted.stderr)
        self.assertIn("skillset claude enable default", interrupted.stderr)
        self.assertTrue(registration.is_symlink())
        self.assertTrue(projection.is_dir())
        self.assertFalse(os.path.lexists(projection / "alpha"))

        recovered = self.run_cli("claude", "enable", "default")
        self.assertEqual(recovered.returncode, 0, recovered.stderr)
        self.assertTrue((projection / "alpha").is_symlink())

    def test_claude_interrupted_after_registration_reports_recovery_paths(self):
        self.initialize()
        source = self.root / "skillsets" / "default" / "skills"
        self.write_skill(source, "alpha", "name: alpha\ndescription: Alpha")
        fault = self.fault_environment("""
            import os
            original_stat = os.stat
            source_checks = 0
            def interrupt_during_source_verification(path, *args, **kwargs):
                global source_checks
                if (
                    path == "alpha"
                    and kwargs.get("dir_fd") is not None
                    and kwargs.get("follow_symlinks") is False
                ):
                    source_checks += 1
                    if source_checks == 2:
                        raise KeyboardInterrupt()
                return original_stat(path, *args, **kwargs)
            os.stat = interrupt_during_source_verification
        """)

        interrupted = self.run_cli(
            "claude", "enable", "default", extra_environment=fault
        )

        registration = self.home / ".claude" / ".skillsets" / "default"
        projection = self.home / ".claude" / "skills"
        self.assertEqual(interrupted.returncode, 130, interrupted.stderr)
        self.assertIn(str(registration), interrupted.stderr)
        self.assertIn(str(source), interrupted.stderr)
        self.assertIn(str(projection), interrupted.stderr)
        self.assertIn("skillset claude enable default", interrupted.stderr)
        self.assertTrue(registration.is_symlink())
        self.assertFalse(os.path.lexists(projection / "alpha"))

        recovered = self.run_cli("claude", "enable", "default")
        self.assertEqual(recovered.returncode, 0, recovered.stderr)
        self.assertTrue((projection / "alpha").is_symlink())

    def test_claude_interrupted_projected_unlink_reports_and_recovers(self):
        self.initialize()
        source = self.root / "skillsets" / "default" / "skills"
        self.write_skill(source, "alpha", "name: alpha\ndescription: Alpha")
        self.assertEqual(
            self.run_cli("claude", "enable", "default").returncode, 0
        )
        fault = self.fault_environment("""
            import os
            original_unlink = os.unlink
            def interrupt_after_projected_unlink(name, *args, **kwargs):
                result = original_unlink(name, *args, **kwargs)
                if name == "alpha" and kwargs.get("dir_fd") is not None:
                    raise KeyboardInterrupt()
                return result
            os.unlink = interrupt_after_projected_unlink
        """)

        interrupted = self.run_cli(
            "claude", "disable", "default", extra_environment=fault
        )

        registration = self.home / ".claude" / ".skillsets" / "default"
        projected = self.home / ".claude" / "skills" / "alpha"
        self.assertEqual(interrupted.returncode, 130, interrupted.stderr)
        self.assertIn("link was removed", interrupted.stderr)
        self.assertIn("skillset claude disable default", interrupted.stderr)
        self.assertFalse(os.path.lexists(projected))
        self.assertTrue(registration.is_symlink())

        recovered = self.run_cli("claude", "disable", "default")
        self.assertEqual(recovered.returncode, 0, recovered.stderr)
        self.assertFalse(os.path.lexists(registration))

    def test_claude_disable_interrupt_between_unlinks_reports_recovery(self):
        self.initialize()
        source = self.root / "skillsets" / "default" / "skills"
        self.write_skill(source, "alpha", "name: alpha\ndescription: Alpha")
        self.write_skill(source, "beta", "name: beta\ndescription: Beta")
        self.assertEqual(
            self.run_cli("claude", "enable", "default").returncode, 0
        )
        fault = self.fault_environment("""
            import os
            original_stat = os.stat
            beta_checks = 0
            def interrupt_before_second_unlink(path, *args, **kwargs):
                global beta_checks
                if (
                    path == "beta"
                    and kwargs.get("dir_fd") is not None
                    and kwargs.get("follow_symlinks") is False
                ):
                    beta_checks += 1
                    if beta_checks == 2:
                        raise KeyboardInterrupt()
                return original_stat(path, *args, **kwargs)
            os.stat = interrupt_before_second_unlink
        """)

        interrupted = self.run_cli(
            "claude", "disable", "default", extra_environment=fault
        )

        registration = self.home / ".claude" / ".skillsets" / "default"
        projected = self.home / ".claude" / "skills"
        self.assertEqual(interrupted.returncode, 130, interrupted.stderr)
        self.assertIn(
            "registration and projection may be incomplete",
            interrupted.stderr,
        )
        self.assertIn("skillset claude disable default", interrupted.stderr)
        self.assertFalse(os.path.lexists(projected / "alpha"))
        self.assertTrue((projected / "beta").is_symlink())
        self.assertTrue(registration.is_symlink())

        recovered = self.run_cli("claude", "disable", "default")
        self.assertEqual(recovered.returncode, 0, recovered.stderr)
        self.assertFalse(os.path.lexists(projected / "beta"))
        self.assertFalse(os.path.lexists(registration))

    def test_claude_projection_inspection_errors_never_hide_owned_links(self):
        self.initialize()
        source = self.root / "skillsets" / "default" / "skills"
        self.write_skill(source, "alpha", "name: alpha\ndescription: Alpha")
        self.assertEqual(
            self.run_cli("claude", "enable", "default").returncode, 0
        )
        before = self.filesystem_snapshot(self.home)
        faults = (
            """
            import os
            original_stat = os.stat
            def refuse_projected_stat(path, *args, **kwargs):
                if (
                    path == "alpha"
                    and kwargs.get("dir_fd") is not None
                    and kwargs.get("follow_symlinks") is False
                ):
                    raise PermissionError(13, "Permission denied", path)
                return original_stat(path, *args, **kwargs)
            os.stat = refuse_projected_stat
            """,
            """
            import os
            original_readlink = os.readlink
            def refuse_projected_readlink(path, *args, **kwargs):
                if path == "alpha" and kwargs.get("dir_fd") is not None:
                    raise PermissionError(13, "Permission denied", path)
                return original_readlink(path, *args, **kwargs)
            os.readlink = refuse_projected_readlink
            """,
        )
        for index, source_fault in enumerate(faults):
            with self.subTest(inspection=index):
                fault = self.fault_environment(source_fault)
                result = self.run_cli(
                    "claude", "disable", "default", extra_environment=fault
                )
                self.assert_refused(result)
                self.assertIn(
                    "could not inspect Claude Code entry 'alpha'",
                    result.stderr,
                )
                self.assertEqual(self.filesystem_snapshot(self.home), before)

        readlink_fault = self.fault_environment(faults[1])
        for arguments in (
            ("claude", "enable", "default"),
            ("claude", "list"),
        ):
            with self.subTest(command=arguments[1]):
                result = self.run_cli(
                    *arguments, extra_environment=readlink_fault
                )
                self.assert_refused(result)
                self.assertIn(
                    "could not inspect Claude Code entry 'alpha'",
                    result.stderr,
                )
                self.assertEqual(self.filesystem_snapshot(self.home), before)

    def test_claude_disable_recovers_after_registration_unlink(self):
        self.initialize()
        source = self.root / "skillsets" / "default" / "skills"
        self.write_skill(source, "alpha", "name: alpha\ndescription: Alpha")
        registration = self.home / ".claude" / ".skillsets" / "default"
        projected = self.home / ".claude" / "skills" / "alpha"

        self.assertEqual(
            self.run_cli("claude", "enable", "default").returncode, 0
        )
        interrupt = self.fault_environment("""
            import os
            original_unlink = os.unlink
            def interrupt_after_registration_unlink(name, *args, **kwargs):
                result = original_unlink(name, *args, **kwargs)
                if name == "default" and kwargs.get("dir_fd") is not None:
                    raise KeyboardInterrupt()
                return result
            os.unlink = interrupt_after_registration_unlink
        """)
        interrupted = self.run_cli(
            "claude", "disable", "default", extra_environment=interrupt
        )

        self.assertEqual(interrupted.returncode, 130, interrupted.stderr)
        self.assertIn("link was removed", interrupted.stderr)
        self.assertIn("skillset claude disable default", interrupted.stderr)
        self.assertFalse(os.path.lexists(projected))
        self.assertFalse(os.path.lexists(registration))
        recovered = self.run_cli("claude", "disable", "default")
        self.assertEqual(recovered.returncode, 0, recovered.stderr)

        self.assertEqual(
            self.run_cli("claude", "enable", "default").returncode, 0
        )
        verification_failure = self.fault_environment("""
            import os
            original_listdir = os.listdir
            projection_checks = 0
            def fail_final_projection_check(path):
                global projection_checks
                if isinstance(path, int):
                    projection_checks += 1
                    if projection_checks == 2:
                        raise OSError(5, "Input/output error")
                return original_listdir(path)
            os.listdir = fail_final_projection_check
        """)
        failed = self.run_cli(
            "claude",
            "disable",
            "default",
            extra_environment=verification_failure,
        )

        self.assert_refused(failed)
        self.assertIn("skillset claude disable default", failed.stderr)
        self.assertFalse(os.path.lexists(projected))
        self.assertFalse(os.path.lexists(registration))
        recovered = self.run_cli("claude", "disable", "default")
        self.assertEqual(recovered.returncode, 0, recovered.stderr)

    def test_claude_list_reports_recognized_broken_registrations_without_mutation(self):
        self.initialize()
        registrations = self.home / ".claude" / ".skillsets"
        registrations.mkdir(parents=True)
        (registrations / "default").symlink_to("/tmp/noncanonical")
        (registrations / "Not-Ours").write_text("ignored\n")
        before = self.filesystem_snapshot(self.home)

        result = self.run_cli_in_process("claude", "list")

        self.assert_refused(result)
        self.assertIn("noncanonical Claude Code registration", result.stderr)
        self.assertIn(str(registrations / "default"), result.stderr)
        self.assertEqual(self.filesystem_snapshot(self.home), before)

    def test_claude_global_registration_and_malformed_containers_block_lifecycle(self):
        self.initialize()
        self.make_set(self.root, "personal")
        self.assertEqual(
            self.run_cli_in_process("claude", "enable", "personal").returncode,
            0,
        )
        before = self.filesystem_snapshot(self.home)
        for arguments in (
            ("rename", "personal", "renamed"),
            ("remove", "personal", "--yes"),
        ):
            result = self.run_cli_in_process(*arguments)
            self.assert_refused(result)
            self.assertIn("Claude Code-enabled", result.stderr)
            self.assertEqual(self.filesystem_snapshot(self.home), before)

        self.assertEqual(
            self.run_cli_in_process("claude", "disable", "personal").returncode,
            0,
        )
        shutil.rmtree(self.home / ".claude")
        (self.home / ".claude").symlink_to(self.sandbox)
        before = self.filesystem_snapshot(self.home)
        blocked = self.run_cli_in_process("rename", "personal", "renamed")
        self.assert_refused(blocked)
        self.assertIn("cannot be verified", blocked.stderr)
        self.assertEqual(self.filesystem_snapshot(self.home), before)

    def test_malformed_exact_name_claude_registrations_require_repair(self):
        self.initialize()
        registrations = self.home / ".claude" / ".skillsets"
        registrations.mkdir(parents=True)
        cases = {
            "regular-file": lambda path: path.write_text("not a link\n"),
            "directory": lambda path: path.mkdir(),
            "wrong-target-link": lambda path: path.symlink_to("/tmp/noncanonical"),
        }

        for name, create_registration in cases.items():
            with self.subTest(kind=name):
                self.make_set(self.root, name)
                registration = registrations / name
                create_registration(registration)
                before = self.filesystem_snapshot(self.home)

                for arguments in (
                    ("rename", name, f"{name}-renamed"),
                    ("remove", name, "--yes"),
                ):
                    result = self.run_cli_in_process(*arguments)
                    self.assert_refused(result)
                    self.assertIn(
                        f"cannot be verified at {registration}",
                        result.stderr,
                    )
                    self.assertIn(
                        "repair the Claude Code registration first",
                        result.stderr,
                    )
                    self.assertNotIn("disable it first", result.stderr)
                    self.assertEqual(
                        self.filesystem_snapshot(self.home), before
                    )

    def test_malformed_claude_registration_reports_codex_blocker(self):
        self.initialize()
        self.make_set(self.root, "personal")
        self.assertEqual(
            self.run_cli_in_process("codex", "enable", "personal").returncode,
            0,
        )
        registration = (
            self.home / ".claude" / ".skillsets" / "personal"
        )
        registration.parent.mkdir(parents=True)
        registration.write_text("not a link\n")
        before = self.filesystem_snapshot(self.home)

        for arguments in (
            ("rename", "personal", "renamed"),
            ("remove", "personal", "--yes"),
        ):
            result = self.run_cli_in_process(*arguments)
            self.assert_refused(result)
            self.assertIn("Codex is enabled", result.stderr)
            self.assertIn(
                "Claude Code registration state cannot be verified",
                result.stderr,
            )
            self.assertIn(
                "Disable Codex and repair the Claude Code registration first",
                result.stderr,
            )
            self.assertNotIn("if needed", result.stderr)
            self.assertEqual(self.filesystem_snapshot(self.home), before)

    def test_inaccessible_claude_registration_containers_block_lifecycle(self):
        self.initialize()
        self.make_set(self.root, "personal")
        self.assertEqual(
            self.run_cli_in_process("claude", "enable", "personal").returncode,
            0,
        )
        claude = self.home / ".claude"
        registrations = claude / ".skillsets"
        registration = registrations / "personal"
        before = self.filesystem_snapshot(self.home)

        for inaccessible, blocker in (
            (registrations, claude),
            (registration, registrations),
        ):
            with self.subTest(inaccessible=inaccessible):
                fault = self.fault_environment(f"""
                    import os
                    original_lstat = os.lstat
                    original_stat = os.stat
                    def refuse_registration_inspection(path):
                        if os.fspath(path) == {str(inaccessible)!r}:
                            raise PermissionError(
                                13, "Permission denied", os.fspath(path)
                            )
                    def refuse_lstat(path, *args, **kwargs):
                        refuse_registration_inspection(path)
                        return original_lstat(path, *args, **kwargs)
                    def refuse_stat(path, *args, **kwargs):
                        refuse_registration_inspection(path)
                        return original_stat(path, *args, **kwargs)
                    os.lstat = refuse_lstat
                    os.stat = refuse_stat
                """)
                for arguments in (
                    ("rename", "personal", "renamed"),
                    ("remove", "personal", "--yes"),
                ):
                    result = self.run_cli(
                        *arguments, extra_environment=fault
                    )
                    self.assert_refused(result)
                    self.assertIn(
                        f"cannot be verified at {blocker}", result.stderr
                    )
                    self.assertEqual(
                        self.filesystem_snapshot(self.home), before
                    )

    def test_verbose_list_prints_aligned_complete_inventory_for_both_flags(self):
        self.initialize()
        empty = self.make_set(self.root, "empty")
        skills = self.root / "skillsets" / "default" / "skills"
        self.write_skill(skills, "second-directory", """
            name: zeta
            description: Last declared skill
        """)
        self.write_skill(skills, "first-directory", """
            name: alpha
            description: First declared skill
        """)
        self.write_skill(skills, "malformed", """
            name: hidden
        """)
        (skills / "ordinary-file.txt").write_text("ignored\n", encoding="utf-8")
        self.assertEqual(list((empty / "skills").iterdir()), [])

        skills_cell = "alpha, malformed [invalid: missing description], zeta"
        expected = (
            "  SKILLSET | SKILLS\n"
            "  ---------|" + "-" * (len(skills_cell) + 1) + "\n"
            f"* default  | {skills_cell}\n"
            "  empty    | (no skills)\n"
        )
        for flag in ("-v", "--verbose"):
            with self.subTest(flag=flag):
                result = self.run_cli_in_process("list", flag)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, expected)
                self.assertEqual(result.stderr, "")
                self.assertNotIn("\x1b", result.stdout)

    def test_verbose_list_colorizes_independent_segments_only_for_eligible_tty(self):
        self.initialize()
        self.make_set(self.root, "empty")
        skills = self.root / "skillsets/default/skills"
        self.write_skill(skills, "valid", "name: alpha\ndescription: valid")
        self.write_skill(skills, "warning", "name: warning")
        (skills / "error").mkdir()

        colored = self.run_cli_tty("list", "-v")

        self.assertEqual(colored.returncode, 0, colored.stderr)
        self.assertIn("\x1b[1mSKILLSET\x1b[0m", colored.stdout)
        self.assertIn("\x1b[2m|\x1b[0m", colored.stdout)
        self.assertRegex(colored.stdout, r"\x1b\[2m  -+\|-+\x1b\[0m")
        self.assertIn("\x1b[1m\x1b[36m*\x1b[0m ", colored.stdout)
        self.assertIn("\x1b[1m\x1b[36mdefault\x1b[0m", colored.stdout)
        self.assertIn("\x1b[36malpha\x1b[0m, error ", colored.stdout)
        self.assertIn("\x1b[31m[invalid: missing SKILL.md]\x1b[0m", colored.stdout)
        self.assertIn("\x1b[33m[invalid: missing description]\x1b[0m", colored.stdout)
        self.assertIn("\x1b[2m(no skills)\x1b[0m", colored.stdout)

        plain = self.run_cli_in_process("list", "-v")
        self.assertNotIn("\x1b", plain.stdout)

    def test_verbose_list_tty_escapes_controls_without_unapproved_sgr(self):
        self.initialize()
        skills = self.root / "skillsets/default/skills"
        controls = "\x1b\x7f\x9b\u202e\u2066"
        declared = f"valid{controls}name"
        directory = f"broken{controls}name"
        self.write_skill(skills, "valid", f"name: {declared}\ndescription: valid")
        (skills / directory).mkdir()

        result = self.run_cli_tty("list", "-v")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        escaped_declared = r"valid\x1b\x7f\x9b\u202e\u2066name"
        escaped_directory = r"broken\x1b\x7f\x9b\u202e\u2066name"
        self.assertIn(escaped_declared, result.stdout)
        self.assertIn(escaped_directory, result.stdout)
        self.assertIn(f"\x1b[36m{escaped_declared}\x1b[0m", result.stdout)
        self.assertIn(
            f"{escaped_directory} \x1b[31m[invalid: missing SKILL.md]\x1b[0m",
            result.stdout,
        )
        for raw in ("\x7f", "\x9b", "\u202e", "\u2066"):
            self.assertNotIn(raw, result.stdout)
        without_allowed_sgr = result.stdout
        for sgr in (
            "\x1b[0m",
            "\x1b[1m",
            "\x1b[2m",
            "\x1b[31m",
            "\x1b[33m",
            "\x1b[36m",
        ):
            without_allowed_sgr = without_allowed_sgr.replace(sgr, "")
        self.assertNotIn("\x1b", without_allowed_sgr)

    def test_verbose_list_tty_color_honors_environment_opt_outs(self):
        self.initialize()
        self.write_skill(
            self.root / "skillsets/default/skills",
            "valid",
            "name: alpha\ndescription: valid",
        )
        plain = self.run_cli_in_process("list", "-v").stdout
        for extra_environment in ({"NO_COLOR": "1"}, {"TERM": "dumb"}):
            with self.subTest(environment=extra_environment):
                result = self.run_cli_tty(
                    "list", "-v", extra_environment=extra_environment
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, plain)
                self.assertNotIn("\x1b", result.stdout)

    def test_verbose_list_caps_only_tty_separator_and_keeps_one_complete_data_line(self):
        self.initialize()
        declared = "a-very-long-skill-name-that-remains-complete"
        self.write_skill(
            self.root / "skillsets/default/skills",
            "valid",
            f"name: {declared}\ndescription: valid",
        )

        colored = self.run_cli_tty("list", "-v", terminal_columns=20)

        self.assertEqual(colored.returncode, 0, colored.stderr)
        self.assertEqual(
            colored.stdout.splitlines()[1],
            "\x1b[2m  ---------|--------\x1b[0m",
        )
        self.assertEqual(len(colored.stdout.splitlines()), 3)
        self.assertIn(declared, colored.stdout.splitlines()[2])

        captured = self.run_cli_in_process("list", "-v")
        self.assertEqual(captured.returncode, 0, captured.stderr)
        self.assertEqual(
            captured.stdout.splitlines()[1],
            "  ---------|" + "-" * (len(declared) + 1),
        )

    def test_verbose_list_does_not_call_an_invalid_only_set_empty(self):
        self.initialize()
        broken = self.make_set(self.root, "broken-only")
        self.write_skill(broken / "skills", "malformed", "name: hidden")

        result = self.run_cli_in_process("list", "-v")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(
            "  broken-only | malformed [invalid: missing description]\n",
            result.stdout,
        )
        self.assertNotIn("  broken-only | (no skills)\n", result.stdout)

    def test_verbose_list_measures_wide_and_combining_skill_names_by_display_cell(self):
        self.initialize()
        skills = self.root / "skillsets/default/skills"
        combining = "e\u0301" * 6
        self.write_skill(skills, "combining", f"name: {combining}\ndescription: valid")
        self.write_skill(skills, "wide", "name: 界界界\ndescription: valid")

        result = self.run_cli_in_process("list", "-v")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines()[1], "  ---------|" + "-" * 15)
        self.assertEqual(result.stdout.splitlines()[2], f"* default  | {combining}, 界界界")

    def test_verbose_list_visibly_escapes_declared_name_terminal_controls(self):
        self.initialize()
        skills = self.root / "skillsets" / "default" / "skills"
        declared = "jalapeño\x1b\x7f\u202eoutil"
        description = "résumé\x1b\x9b\u2066 text"
        self.write_skill(
            skills,
            "control-display",
            f"name: {declared}\ndescription: {description}",
        )
        before = self.filesystem_snapshot(self.home)

        result = self.run_cli_in_process("list", "--verbose")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        for raw in ("\x1b", "\x7f", "\x9b", "\u202e", "\u2066"):
            self.assertNotIn(raw, result.stdout)
        displayed = r"jalapeño\x1b\x7f\u202eoutil"
        self.assertEqual(
            result.stdout,
            "  SKILLSET | SKILLS\n"
            "  ---------|" + "-" * (len(displayed) + 1) + "\n"
            f"* default  | {displayed}\n",
        )
        self.assertIn("jalapeño", result.stdout)
        self.assertNotIn("\t", result.stdout)
        self.assertEqual(self.filesystem_snapshot(self.home), before)

    def test_verbose_list_visibly_escapes_invalid_directory_terminal_controls(self):
        self.initialize()
        skills = self.root / "skillsets/default/skills"
        directory = "broken\x1b\x7f\u202ename"
        (skills / directory).mkdir()

        result = self.run_cli_in_process("list", "--verbose")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        for raw in ("\x1b", "\x7f", "\u202e"):
            self.assertNotIn(raw, result.stdout)
        self.assertIn(
            r"broken\x1b\x7f\u202ename [invalid: missing SKILL.md]",
            result.stdout,
        )

    def test_current_prints_exact_active_name_before_and_after_use(self):
        initialized = self.run_cli_in_process("init", "default")
        self.assertEqual(initialized.returncode, 0, initialized.stderr)
        self.make_set(self.root, "experiment")

        before = self.run_cli_in_process("current")
        switched = self.run_cli_in_process("use", "experiment")
        after = self.run_cli_in_process("current")

        self.assertEqual(before.returncode, 0, before.stderr)
        self.assertEqual(before.stdout, "default\n")
        self.assertEqual(before.stderr, "")
        self.assertEqual(switched.returncode, 0, switched.stderr)
        self.assertEqual(after.returncode, 0, after.stderr)
        self.assertEqual(after.stdout, "experiment\n")
        self.assertEqual(after.stderr, "")

    def test_current_escapes_unsafe_operational_errors_at_the_final_boundary(self):
        self.initialize()
        unsafe_target = "outside\x1b\u202e\u2028managed-root"
        (self.root / "active").unlink()
        (self.root / "active").symlink_to(unsafe_target)
        before = self.filesystem_snapshot(self.home)

        result = self.run_cli_in_process("current")

        self.assert_refused(result)
        self.assertEqual(result.stdout, "")
        lines = result.stderr.splitlines()
        self.assertEqual(len(lines), 1, result.stderr)
        self.assertTrue(result.stderr.endswith("\n"), result.stderr)
        self.assertTrue(lines[0].startswith("skillset: "), lines[0])
        for raw in ("\x1b", "\u202e", "\u2028"):
            self.assertNotIn(raw, result.stderr)
        for escaped in (r"\x1b", r"\u202e", r"\u2028"):
            self.assertIn(escaped, result.stderr)
        self.assertEqual(self.filesystem_snapshot(self.home), before)

    def test_show_empty_set_prints_explanatory_message(self):
        self.initialize()

        result = self.run_cli_in_process("show")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "No skills installed.\n")
        self.assertEqual(result.stderr, "")

    def test_show_defaults_to_active_set_and_explicit_name_overrides_it(self):
        self.initialize("default")
        alternate = self.make_set(self.root, "alternate")
        self.write_skill(
            self.root / "skillsets/default/skills",
            "alpha",
            "name: alpha\ndescription: active",
        )
        self.write_skill(
            alternate / "skills", "beta", "name: beta\ndescription: explicit"
        )

        active = self.run_cli_in_process("show")
        explicit = self.run_cli_in_process("show", "alternate")
        switched = self.run_cli_in_process("use", "alternate")
        new_active = self.run_cli_in_process("show")

        self.assertIn("alpha", active.stdout)
        self.assertNotIn("beta", active.stdout)
        self.assertIn("beta", explicit.stdout)
        self.assertNotIn("alpha", explicit.stdout)
        self.assertEqual(switched.returncode, 0, switched.stderr)
        self.assertIn("beta", new_active.stdout)
        self.assertNotIn("alpha", new_active.stdout)

    def test_show_help_marks_name_as_optional(self):
        result = self.run_cli_in_process("show", "--help")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertRegex(result.stdout, r"usage: skillset show \[-h\] \[name\]")

    def test_show_prints_borderless_table_with_aligned_inner_delimiter(self):
        self.initialize()
        skills = self.root / "skillsets/default/skills"
        self.write_skill(skills, "short", "name: alpha\ndescription: Short")
        self.write_skill(
            skills, "long", "name: longer-name\ndescription: Longer description"
        )

        result = self.run_cli_in_process("show")

        self.assertEqual(
            result.stdout,
            "SKILL       | DESCRIPTION\n"
            "------------|-------------------\n"
            "alpha       | Short\n"
            "longer-name | Longer description\n",
        )
        self.assertNotIn("\x1b", result.stdout)

    def test_show_caps_only_tty_separator_to_terminal_width(self):
        self.initialize()
        skills = self.root / "skillsets/default/skills"
        description = "This complete description remains unchanged past the terminal width."
        self.write_skill(skills, "valid", f"name: alpha\ndescription: {description}")

        colored = self.run_cli_tty("show", terminal_columns=20)

        self.assertEqual(colored.returncode, 0, colored.stderr)
        colored_separator = colored.stdout.splitlines()[1]
        self.assertEqual(colored_separator, "\x1b[2m------|-------------\x1b[0m")
        self.assertIn(description, colored.stdout)

        for extra_environment in ({"NO_COLOR": "1"}, {"TERM": "dumb"}):
            with self.subTest(environment=extra_environment):
                plain_tty = self.run_cli_tty(
                    "show",
                    extra_environment=extra_environment,
                    terminal_columns=20,
                )

                self.assertEqual(plain_tty.returncode, 0, plain_tty.stderr)
                self.assertEqual(plain_tty.stdout.splitlines()[1], "------|-------------")
                self.assertNotIn("\x1b", plain_tty.stdout)
                self.assertIn(description, plain_tty.stdout)

        captured = self.run_cli_in_process("show")

        self.assertEqual(captured.returncode, 0, captured.stderr)
        self.assertEqual(
            captured.stdout.splitlines()[1], "------|" + "-" * (len(description) + 1)
        )
        self.assertIn(description, captured.stdout)

    def test_show_colorizes_only_eligible_tty_output(self):
        self.initialize()
        skills = self.root / "skillsets/default/skills"
        self.write_skill(skills, "valid", "name: alpha\ndescription: valid")
        self.write_skill(skills, "warning", "name: warning")
        (skills / "error").mkdir()

        colored = self.run_cli_tty("show")

        self.assertEqual(colored.returncode, 0, colored.stderr)
        self.assertIn("\x1b[1mSKILL\x1b[0m", colored.stdout)
        self.assertIn("\x1b[2m|\x1b[0m", colored.stdout)
        self.assertRegex(colored.stdout, r"\x1b\[2m-+\|-+\x1b\[0m")
        self.assertIn("\x1b[36malpha\x1b[0m", colored.stdout)
        self.assertIn(
            "\x1b[33m[invalid: missing description]\x1b[0m", colored.stdout
        )
        self.assertIn(
            "\x1b[31m[invalid: missing SKILL.md]\x1b[0m", colored.stdout
        )

        plain = self.run_cli_in_process("show")

        self.assertNotIn("\x1b", plain.stdout)

    def test_show_tty_color_honors_environment_opt_outs(self):
        self.initialize()
        skills = self.root / "skillsets/default/skills"
        self.write_skill(skills, "valid", "name: alpha\ndescription: valid")
        colored = self.run_cli_tty("show")
        plain = self.run_cli_in_process("show").stdout

        self.assertEqual(colored.returncode, 0, colored.stderr)
        self.assertIn("\x1b[36malpha\x1b[0m", colored.stdout)

        for extra_environment in ({"NO_COLOR": "1"}, {"TERM": "dumb"}):
            with self.subTest(environment=extra_environment):
                result = self.run_cli_tty(
                    "show", extra_environment=extra_environment
                )

                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, plain)
                self.assertNotIn("\x1b", result.stdout)

    def test_show_dims_empty_tty_message(self):
        self.initialize()

        result = self.run_cli_tty("show")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "\x1b[2mNo skills installed.\x1b[0m\n")

    def test_show_sanitizes_terminal_controls_before_tty_styling(self):
        self.initialize()
        skills = self.root / "skillsets/default/skills"
        declared = "unsafe\x1b]8;;https://example.invalid\x07name"
        self.write_skill(
            skills, "unsafe", f"name: {declared}\ndescription: controlled"
        )

        result = self.run_cli_tty("show")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("\x1b]8;;", result.stdout)
        self.assertIn(
            "\x1b[36m"
            r"unsafe\x1b]8;;https://example.invalid\x07name"
            "\x1b[0m",
            result.stdout,
        )

    def test_show_aligns_common_wide_and_combining_skill_names(self):
        self.initialize()
        skills = self.root / "skillsets/default/skills"
        self.write_skill(skills, "wide", "name: 界界界\ndescription: wide")
        combining = "e\u0301" * 6
        self.write_skill(
            skills,
            "combining",
            f"name: {combining}\ndescription: combining",
        )

        result = self.run_cli_in_process("show")

        self.assertEqual(
            result.stdout,
            "SKILL  | DESCRIPTION\n"
            "-------|------------\n"
            f"{combining} | combining\n"
            "界界界 | wide\n",
        )

    def test_show_parses_supported_frontmatter_scalars_and_normalizes_descriptions(self):
        self.initialize()
        skills = self.root / "skillsets" / "default" / "skills"
        self.write_skill(skills, "plain-directory", """
            name: alpha
            description: plain description
            extra-key: [ignored, collection]
        """, body="Body content is ignored, even with name: misleading.\n")
        self.write_skill(skills, "single-directory", """
            name: 'o''brien'
            description: 'single ''quoted'' description'
        """)
        self.write_skill(skills, "double-directory", r'''
            name: "double"
            description: "first\nsecond\t\"quoted\" and \\ slash"
        ''')
        self.write_skill(skills, "literal-directory", """
            name: |
              literal
            description: |
              first line
              second   line
        """)
        self.write_skill(skills, "folded-directory", """
            name: >
              folded
            description: >-
              folded line
              next   line
        """)
        self.write_skill(skills, "multiline-plain-directory", """
            name: multi-plain
            description: first plain line
              second plain line
        """)
        self.write_skill(skills, "multiline-single-directory", """
            name: 'multi-single'
            description: 'first single line
              second single line'
        """)
        self.write_skill(skills, "multiline-double-directory", r'''
            name: "multi-double"
            description: "first double line
              second\nline"
        ''')
        self.write_skill(skills, "comments-directory", """
            name: comments # ignored name comment
            description: plain value # ignored description comment
        """)
        self.write_skill(skills, "quoted-comment-directory", """
            name: "quoted-comment" # ignored trailing comment
            description: "kept # hash" # ignored trailing comment
        """)

        result = self.run_cli_in_process("show", "default")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self.show_rows(result.stdout),
            [
                ("alpha", "plain description"),
                ("comments", "plain value"),
                ("double", 'first second "quoted" and \\ slash'),
                ("folded", "folded line next line"),
                ("literal", "first line second line"),
                ("multi-double", "first double line second line"),
                ("multi-plain", "first plain line second plain line"),
                ("multi-single", "first single line second single line"),
                ("o'brien", "single 'quoted' description"),
                ("quoted-comment", "kept # hash"),
            ],
        )
        self.assertEqual(result.stderr, "")

    def test_doctor_accepts_chomped_block_scalar_metadata(self):
        self.initialize()
        skills = self.root / "skillsets" / "default" / "skills"
        self.write_skill(skills, "chomped", """
            name: chomped
            description: >-
              a folded description
              with trailing-newline chomping
        """)
        self.write_lock(
            self.root / "skillsets" / "default" / ".skill-lock.json",
            {"version": 3, "skills": {"chomped": {}}, "dismissed": {}},
        )

        result = self.run_cli("doctor")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_no_doctor_findings(result)

    def test_show_visibly_escapes_metadata_terminal_controls(self):
        self.initialize()
        skills = self.root / "skillsets" / "default" / "skills"
        declared = "café\x1b\x7f\u202eoutil"
        description = "naïve\x1b\x9b\u2066 texte"
        self.write_skill(
            skills,
            "control-display",
            f"name: {declared}\ndescription: {description}",
        )
        before = self.filesystem_snapshot(self.home)

        result = self.run_cli_in_process("show", "default")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        for raw in ("\x1b", "\x7f", "\x9b", "\u202e", "\u2066"):
            self.assertNotIn(raw, result.stdout)
        self.assertEqual(
            self.show_rows(result.stdout),
            [(r"café\x1b\x7f\u202eoutil", r"naïve\x1b\x9b\u2066 texte")],
        )
        self.assertIn("café", result.stdout)
        self.assertIn("naïve", result.stdout)
        self.assertEqual(self.filesystem_snapshot(self.home), before)

    def test_show_visibly_escapes_invalid_directory_terminal_controls(self):
        self.initialize()
        skills = self.root / "skillsets" / "default" / "skills"
        unsafe_directory = "café\x1b\u2028outil"
        (skills / unsafe_directory).mkdir()
        before = self.filesystem_snapshot(self.home)

        result = self.run_cli_in_process("show", "default")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        for raw in ("\x1b", "\u2028"):
            self.assertNotIn(raw, result.stdout)
        self.assertEqual(
            self.show_rows(result.stdout),
            [(r"café\x1b\u2028outil", "[invalid: missing SKILL.md]")],
        )
        self.assertIn("café", result.stdout)
        self.assertEqual(self.filesystem_snapshot(self.home), before)

    def test_show_reports_malformed_frontmatter_without_hiding_valid_siblings(self):
        self.initialize()
        skills = self.root / "skillsets" / "default" / "skills"
        invalid = {
            "alias-value": ("name: alias\ndescription: *shared\n", "unsupported"),
            "anchor-value": ("name: anchor\ndescription: &mark value\n", "unsupported"),
            "collection-value": ("name: collection\ndescription: [one, two]\n", "unsupported"),
            "duplicate-description": (
                "name: duplicate-description\ndescription: first\ndescription: second\n",
                "duplicate",
            ),
            "duplicate-name": (
                "name: first\nname: second\ndescription: duplicate name\n",
                "duplicate",
            ),
            "empty-description": ("name: empty-description\ndescription: ''\n", "empty"),
            "empty-name": ("name:\ndescription: empty name\n", "empty"),
            "escaped-surrogate": (
                'name: escaped-surrogate\ndescription: "\\uD800"\n',
                "unicode",
            ),
            "missing-description": ("name: missing-description\n", "missing"),
            "missing-name": ("description: missing name\n", "missing"),
            "nested-targets": (
                "metadata:\n  name: nested\n  description: not top level\n",
                "missing",
            ),
            "tag-value": ("name: tag\ndescription: !text tagged\n", "unsupported"),
            "unterminated-double": (
                'name: unterminated-double\ndescription: "not closed\n',
                "unterminated",
            ),
            "unterminated-single": (
                "name: unterminated-single\ndescription: 'not closed\n",
                "unterminated",
            ),
        }
        for directory, (metadata, _category) in invalid.items():
            self.write_skill(skills, directory, metadata)

        for directory, contents in {
            "malformed-delimiter": "----\nname: bad\ndescription: bad\n---\n",
            "missing-closing": "---\nname: bad\ndescription: bad\n",
            "no-delimiters": "name: bad\ndescription: bad\n",
        }.items():
            skill = skills / directory
            skill.mkdir()
            (skill / "SKILL.md").write_text(contents, encoding="utf-8")
            invalid[directory] = (contents, "frontmatter")

        invalid_utf = skills / "invalid-utf"
        invalid_utf.mkdir()
        invalid_utf.joinpath("SKILL.md").write_bytes(
            b"---\nname: invalid-utf\ndescription: \xff\n---\n"
        )
        invalid["invalid-utf"] = ("", "utf")
        (skills / "missing-skill-file").mkdir()
        invalid["missing-skill-file"] = ("", "missing")
        self.write_skill(skills, "valid-sibling-directory", """
            name: valid-sibling
            description: remains visible
        """)

        result = self.run_cli_in_process("show", "default")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(
            ("valid-sibling", "remains visible"), self.show_rows(result.stdout)
        )
        for directory, (_contents, category) in invalid.items():
            with self.subTest(directory=directory):
                self.assert_invalid_show_entry(result.stdout, directory, category)
        displayed = [row[0] for row in self.show_rows(result.stdout)]
        self.assertEqual(displayed, sorted(displayed))

    def test_show_ignores_regular_files_and_never_follows_direct_skill_symlinks(self):
        self.initialize()
        skills = self.root / "skillsets" / "default" / "skills"
        (skills / "ordinary-file").write_text("not a skill\n", encoding="utf-8")
        (skills / "missing-skill-file").mkdir()
        self.write_skill(skills, "valid-directory", """
            name: valid
            description: direct real directory
        """)
        external = self.home / "external-skill"
        external.mkdir()
        external.joinpath("SKILL.md").write_text(
            "---\nname: external-secret\ndescription: must not be read\n---\n",
            encoding="utf-8",
        )
        (skills / "linked-directory").symlink_to(external, target_is_directory=True)
        linked_file = skills / "linked-skill-file"
        linked_file.mkdir()
        linked_file.joinpath("SKILL.md").symlink_to(external / "SKILL.md")

        result = self.run_cli_in_process("show", "default")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(
            ("valid", "direct real directory"), self.show_rows(result.stdout)
        )
        self.assertNotIn("ordinary-file", result.stdout)
        self.assertNotIn("external-secret", result.stdout)
        self.assert_invalid_show_entry(result.stdout, "missing-skill-file", "missing")
        self.assert_invalid_show_entry(result.stdout, "linked-directory", "unsupported")
        self.assert_invalid_show_entry(result.stdout, "linked-skill-file", "unsupported")

    def test_show_rejects_missing_and_invalid_set_names(self):
        self.initialize()
        before = self.filesystem_snapshot(self.home)

        missing = self.run_cli_in_process("show", "missing")
        self.assert_refused(missing)
        for name in ("../escape", "Upper", ".hidden", "two words"):
            with self.subTest(name=name):
                result = self.run_cli_in_process("show", name)
                self.assert_refused(result)

        self.assertEqual(self.filesystem_snapshot(self.home), before)

    def test_inspection_commands_reject_uninitialized_and_invalid_layouts_read_only(self):
        commands = (
            ("list",),
            ("codex", "list"),
            ("claude", "list"),
            ("augment", "list"),
            ("current",),
            ("show", "default"),
        )
        def replace_link(path, target):
            path.unlink()
            path.symlink_to(target)

        mutations = {
            "skills-alias": lambda root: replace_link(
                root / "skills", "skillsets/default/skills"
            ),
            "lock-alias": lambda root: replace_link(
                root / ".skill-lock.json", "skillsets/default/.skill-lock.json"
            ),
            "active-target": lambda root: replace_link(
                root / "active", "skillsets/missing"
            ),
            "set-shape": lambda root: shutil.rmtree(
                root / "skillsets" / "default" / "skills"
            ),
            "lockfile": lambda root: (
                root / "skillsets" / "default" / ".skill-lock.json"
            ).write_text("not json\n", encoding="utf-8"),
        }
        uninitialized = self.new_home("inspection-uninitialized-direct")
        uninitialized_root = uninitialized / ".agents"
        uninitialized_root.mkdir()
        (uninitialized_root / ".skillset.lock").write_text("", encoding="utf-8")
        self.assert_invalid_layout_read_only(uninitialized)

        for index, (label, mutate) in enumerate(mutations.items()):
            with self.subTest(direct_layout=label):
                home = self.new_home(f"inspection-invalid-direct-{index}")
                root = self.make_managed_layout(home)
                (root / ".skillset.lock").write_text("", encoding="utf-8")
                mutate(root)
                self.assert_invalid_layout_read_only(home)

        for label, home in (
            ("uninitialized", self.new_home("inspection-uninitialized-executable")),
            ("active-target", self.new_home("inspection-invalid-executable")),
        ):
            root = home / ".agents"
            if label == "uninitialized":
                root.mkdir()
            else:
                root = self.make_managed_layout(home)
                mutations["active-target"](root)
            (root / ".skillset.lock").write_text("", encoding="utf-8")
            for arguments in commands:
                with self.subTest(executable_layout=label, command=arguments[0]):
                    before = self.filesystem_snapshot(home)
                    result = self.run_cli(*arguments, home=home)
                    self.assert_refused(result)
                    self.assertEqual(self.filesystem_snapshot(home), before)

    def test_successful_inspection_commands_are_strictly_read_only(self):
        self.initialize()
        self.make_set(self.root, "empty")
        skills = self.root / "skillsets" / "default" / "skills"
        self.write_skill(skills, "valid", """
            name: valid
            description: snapshot payload
        """)
        before = self.filesystem_snapshot(self.home)

        for arguments in (
            ("list",),
            ("list", "-v"),
            ("list", "--verbose"),
            ("codex", "list"),
            ("codex", "list", "-v"),
            ("codex", "list", "--verbose"),
            ("claude", "list"),
            ("claude", "list", "-v"),
            ("claude", "list", "--verbose"),
            ("augment", "list"),
            ("augment", "list", "-v"),
            ("augment", "list", "--verbose"),
            ("augment", "skills", "list"),
            ("current",),
            ("show", "default"),
        ):
            with self.subTest(arguments=arguments):
                result = (
                    self.run_cli_in_process(*arguments)
                    if arguments in (
                        ("list",),
                        ("list", "-v"),
                        ("list", "--verbose"),
                        ("current",),
                        ("show", "default"),
                    )
                    else self.run_cli(*arguments)
                )
                self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
                self.assertEqual(self.filesystem_snapshot(self.home), before)

    def test_each_inspection_command_waits_for_the_advisory_lock_without_blind_sleep(self):
        self.initialize()
        expected = {
            ("list",): "* default\n",
            ("codex", "list"): "",
            ("claude", "list"): "",
            ("augment", "list"): "",
            ("augment", "skills", "list"): "",
            ("current",): "default\n",
            ("show", "default"): "No skills installed.\n",
        }
        lock_path = self.root / ".skillset.lock"
        for index, (arguments, stdout_expected) in enumerate(expected.items()):
            with self.subTest(command=arguments[0]):
                attempted = self.sandbox / f"inspection-lock-attempted-{index}"
                fault = self.fault_environment(
                    f"""
                    import fcntl
                    from pathlib import Path
                    marker = Path({str(attempted)!r})
                    advisory_lock = Path({str(lock_path)!r}).resolve()
                    original_flock = fcntl.flock
                    def marked_flock(file, operation):
                        if operation & fcntl.LOCK_EX:
                            descriptor = file if isinstance(file, int) else file.fileno()
                            flock_path = Path(f"/proc/self/fd/{{descriptor}}").resolve()
                            if flock_path == advisory_lock:
                                marker.write_text("attempted", encoding="utf-8")
                        return original_flock(file, operation)
                    fcntl.flock = marked_flock
                    """
                )
                process = None
                with lock_path.open("a+") as lock_file:
                    fcntl.flock(lock_file, fcntl.LOCK_EX)
                    process = self.popen_cli(*arguments, extra_environment=fault)
                    try:
                        self.wait_for_path(attempted, process)
                        self.assertIsNone(
                            process.poll(), f"{arguments} did not block on the lock"
                        )
                    finally:
                        fcntl.flock(lock_file, fcntl.LOCK_UN)
                try:
                    stdout, stderr = process.communicate(timeout=5)
                finally:
                    if process.poll() is None:
                        process.kill()
                        process.communicate(timeout=2)
                self.assertEqual(process.returncode, 0, (stdout, stderr))
                self.assertEqual(stdout, stdout_expected)
                self.assertEqual(stderr, "")

    def test_skills_appends_global_to_scoped_upstream_commands(self):
        self.initialize()
        environment, record = self.fake_npx_environment()
        cases = (
            (("add", "owner/repository", "--skill", "alpha"),
             ["skills", "add", "owner/repository", "--skill", "alpha", "--global"]),
            (("list", "--json"), ["skills", "list", "--json", "--global"]),
            (("ls",), ["skills", "ls", "--global"]),
            (("remove", "alpha", "beta"),
             ["skills", "remove", "alpha", "beta", "--global"]),
            (("rm", "alpha"), ["skills", "rm", "alpha", "--global"]),
            (("update", "alpha"), ["skills", "update", "alpha", "--global"]),
        )
        for arguments, expected in cases:
            with self.subTest(arguments=arguments):
                record.unlink(missing_ok=True)
                result = self.run_cli("skills", *arguments, extra_environment=environment)
                self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
                self.assert_fake_argv(record, expected)

    def test_skills_preserves_existing_global_flags_without_adding_duplicates(self):
        self.initialize()
        environment, record = self.fake_npx_environment()
        cases = (
            (("add", "source", "-g", "--agent", "cursor"),
             ["skills", "add", "source", "-g", "--agent", "cursor"]),
            (("remove", "alpha", "--global"),
             ["skills", "remove", "alpha", "--global"]),
        )
        for arguments, expected in cases:
            with self.subTest(arguments=arguments):
                record.unlink(missing_ok=True)
                result = self.run_cli("skills", *arguments, extra_environment=environment)
                self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
                payload = self.assert_fake_argv(record, expected)
                self.assertEqual(
                    sum(flag in ("-g", "--global") for flag in payload["argv"]), 1
                )

    def test_skills_rejects_project_scope_for_scoped_commands_without_child(self):
        self.initialize()
        environment, record = self.fake_npx_environment()
        for command in ("add", "list", "ls", "remove", "rm", "update"):
            for project_flag in ("-p", "--project"):
                with self.subTest(command=command, project_flag=project_flag):
                    record.unlink(missing_ok=True)
                    result = self.run_cli(
                        "skills", command, "alpha", project_flag,
                        extra_environment=environment,
                    )
                    self.assertEqual(result.returncode, 2, (result.stdout, result.stderr))
                    self.assertIn("project", (result.stdout + result.stderr).lower())
                    self.assertFalse(record.exists(), "project scope invoked npx")

    def test_skills_passes_scope_free_and_empty_arguments_unchanged(self):
        self.initialize()
        environment, record = self.fake_npx_environment()
        cases = (
            ((), ["skills"]),
            (("-h",), ["skills", "-h"]),
            (("--help",), ["skills", "--help"]),
            (("find", "formatters", "--limit", "2"),
             ["skills", "find", "formatters", "--limit", "2"]),
            (("use", "alpha", "--agent", "cursor"),
             ["skills", "use", "alpha", "--agent", "cursor"]),
            (("init", "--yes"), ["skills", "init", "--yes"]),
        )
        for arguments, expected in cases:
            with self.subTest(arguments=arguments):
                record.unlink(missing_ok=True)
                result = self.run_cli("skills", *arguments, extra_environment=environment)
                self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
                self.assert_fake_argv(record, expected)

    def test_skills_passes_unknown_command_unchanged_with_scope_warning(self):
        self.initialize()
        environment, record = self.fake_npx_environment()

        result = self.run_cli(
            "skills", "future-command", "two words", "--option=value",
            extra_environment=environment,
        )

        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        self.assert_fake_argv(
            record, ["skills", "future-command", "two words", "--option=value"]
        )
        warning = result.stderr.lower()
        self.assertIn("warning", warning)
        self.assertIn("global", warning)
        self.assertIn("inject", warning)
        self.assertRegex(warning, r"\b(no|not|without)\b")

    def test_skills_preserves_arbitrary_argument_boundaries_and_order(self):
        self.initialize()
        environment, record = self.fake_npx_environment()
        arguments = ("add", "source with spaces", "", "--tag=a b", "--", "-literal")

        result = self.run_cli("skills", *arguments, extra_environment=environment)

        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        self.assert_fake_argv(
            record,
            ["skills", "add", "source with spaces", "", "--tag=a b", "--global", "--", "-literal"],
        )

    def test_skills_treats_scope_flags_after_option_terminator_as_literals(self):
        self.initialize()
        environment, record = self.fake_npx_environment()
        cases = (
            (
                ("add", "source", "--", "--global"),
                ["skills", "add", "source", "--global", "--", "--global"],
            ),
            (
                ("remove", "alpha", "--", "--project"),
                ["skills", "remove", "alpha", "--global", "--", "--project"],
            ),
        )
        for arguments, expected in cases:
            with self.subTest(arguments=arguments):
                record.unlink(missing_ok=True)
                result = self.run_cli("skills", *arguments, extra_environment=environment)
                self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
                self.assert_fake_argv(record, expected)

    def test_skills_removes_xdg_state_home_only_from_child_environment(self):
        self.initialize()
        environment, record = self.fake_npx_environment()
        sentinel = str(self.sandbox / "caller-xdg-state")
        environment["XDG_STATE_HOME"] = sentinel
        existed = "XDG_STATE_HOME" in os.environ
        original = os.environ.get("XDG_STATE_HOME")
        os.environ["XDG_STATE_HOME"] = sentinel
        try:
            result = self.run_cli("skills", "list", extra_environment=environment)
            self.assertEqual(os.environ.get("XDG_STATE_HOME"), sentinel)
        finally:
            if existed:
                os.environ["XDG_STATE_HOME"] = original
            else:
                os.environ.pop("XDG_STATE_HOME", None)

        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        payload = self.assert_fake_argv(record, ["skills", "list", "--global"])
        self.assertFalse(payload["environment"]["XDG_STATE_HOME_present"])
        self.assertIsNone(payload["environment"]["XDG_STATE_HOME"])

    def test_skills_child_behaviorally_inherits_stdin_stdout_and_stderr(self):
        self.initialize()
        environment, _record = self.fake_npx_environment()
        environment["FAKE_NPX_ECHO_STDIN"] = "1"
        payload = "first line\nsecond line with spaces\n"

        result = self.run_cli(
            "skills", "find", "alpha",
            extra_environment=environment,
            input_text=payload,
        )

        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        self.assertEqual(result.stdout, payload)
        self.assertEqual(result.stderr, payload)

    def test_skills_returns_exact_nonzero_upstream_status(self):
        self.initialize()
        environment, _record = self.fake_npx_environment()
        environment["FAKE_NPX_STATUS"] = "37"

        result = self.run_cli("skills", "find", "alpha", extra_environment=environment)

        self.assertEqual(result.returncode, 37, (result.stdout, result.stderr))

    def test_skills_signal_reaches_child_without_leaving_it_orphaned(self):
        self.initialize()
        environment, record = self.fake_npx_environment()
        ready = self.sandbox / "signal-child-ready"
        release = self.sandbox / "signal-child-release"
        received = self.sandbox / "signal-child-received"
        environment.update({
            "FAKE_NPX_READY": str(ready),
            "FAKE_NPX_WAIT_FOR": str(release),
            "FAKE_NPX_SIGNAL": str(received),
            "FAKE_NPX_SIGNAL_STATUS": "73",
        })
        process = self.popen_cli(
            "skills", "find", "alpha",
            extra_environment=environment,
            start_new_session=True,
        )
        try:
            self.wait_for_path(ready, process)
            child_pid = self.assert_fake_argv(
                record, ["skills", "find", "alpha"]
            )["pid"]
            os.killpg(os.getpgid(process.pid), signal.SIGINT)
            stdout, stderr = process.communicate(timeout=5)
            self.wait_for_path(received)
            self.assertEqual(int(received.read_text(encoding="utf-8")), signal.SIGINT)
            self.wait_for_pid_exit(child_pid)
        finally:
            if process.poll() is None:
                os.killpg(os.getpgid(process.pid), signal.SIGKILL)
                process.communicate(timeout=2)
        self.assertEqual(process.returncode, 73, (stdout, stderr))

    def test_skills_holds_advisory_lock_for_child_lifetime_and_blocks_management(self):
        self.initialize()
        environment, _record = self.fake_npx_environment()
        child_ready = self.sandbox / "locking-child-ready"
        child_release = self.sandbox / "locking-child-release"
        lock_attempted = self.sandbox / "management-lock-attempted"
        environment.update({
            "FAKE_NPX_READY": str(child_ready),
            "FAKE_NPX_WAIT_FOR": str(child_release),
        })
        delegated = self.popen_cli("skills", "list", extra_environment=environment)
        management = None
        try:
            self.wait_for_path(child_ready, delegated)
            with (self.root / ".skillset.lock").open("a+") as probe:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)

            fault = self.fault_environment(
                f"""
                import fcntl
                from pathlib import Path
                marker = Path({str(lock_attempted)!r})
                original_flock = fcntl.flock
                def marked_flock(file, operation):
                    if operation & fcntl.LOCK_EX:
                        marker.write_text("attempted", encoding="utf-8")
                    return original_flock(file, operation)
                fcntl.flock = marked_flock
                """
            )
            management = self.popen_cli(
                "create", "blocked", extra_environment=fault
            )
            self.wait_for_path(lock_attempted, management)
            self.assertIsNone(management.poll(), "management did not block on delegation")
            self.assertFalse((self.root / "skillsets" / "blocked").exists())

            child_release.write_text("release", encoding="utf-8")
            delegated_output = delegated.communicate(timeout=5)
            management_output = management.communicate(timeout=5)
            self.assertEqual(delegated.returncode, 0, delegated_output)
            self.assertEqual(management.returncode, 0, management_output)
            self.assertTrue((self.root / "skillsets" / "blocked").is_dir())
        finally:
            child_release.touch()
            for process in (delegated, management):
                if process is not None and process.poll() is None:
                    process.kill()
                    process.communicate(timeout=2)

    def test_skills_refuses_uninitialized_and_invalid_layouts_without_child(self):
        uninitialized = self.new_home("delegation-uninitialized")
        environment, record = self.fake_npx_environment(uninitialized)
        result = self.run_cli(
            "skills", "list", home=uninitialized, extra_environment=environment
        )
        self.assert_refused(result)
        self.assertFalse(record.exists(), "uninitialized delegation invoked npx")

        def replace_link(path, target):
            path.unlink()
            path.symlink_to(target)

        mutations = {
            "skills-alias": lambda root: replace_link(
                root / "skills", "skillsets/default/skills"
            ),
            "lock-alias": lambda root: replace_link(
                root / ".skill-lock.json", "skillsets/default/.skill-lock.json"
            ),
            "active-target": lambda root: replace_link(
                root / "active", "skillsets/missing"
            ),
            "set-shape": lambda root: shutil.rmtree(
                root / "skillsets" / "default" / "skills"
            ),
            "lockfile": lambda root: (
                root / "skillsets" / "default" / ".skill-lock.json"
            ).write_text("not json\n", encoding="utf-8"),
        }
        for index, (label, mutate) in enumerate(mutations.items()):
            with self.subTest(layout=label):
                home = self.new_home(f"delegation-invalid-{index}")
                root = self.make_managed_layout(home)
                mutate(root)
                environment, record = self.fake_npx_environment(home)
                result = self.run_cli(
                    "skills", "list", home=home, extra_environment=environment
                )
                self.assert_refused(result)
                self.assertFalse(record.exists(), f"{label} invoked npx")

    def test_argparse_usage_errors_exit_two(self):
        cases = [
            (),
            ("init",),
            ("init", "default", "extra"),
            ("create",),
            ("create", "copy", "--from"),
            ("create", "new", "--unknown"),
            ("use",),
            ("rename",),
            ("rename", "old"),
            ("rename", "old", "new", "extra"),
            ("remove",),
            ("remove", "default", "extra"),
            ("remove", "default", "--unknown"),
            ("list", "extra"),
            ("list", "--unknown"),
            ("codex",),
            ("codex", "unknown"),
            ("codex", "enable"),
            ("codex", "disable"),
            ("codex", "list", "extra"),
            ("codex", "list", "--unknown"),
            ("codex", "enable", "default", "--global", "--local"),
            ("codex", "list", "--global", "--local"),
            ("claude",),
            ("claude", "unknown"),
            ("claude", "enable"),
            ("claude", "disable"),
            ("claude", "list", "extra"),
            ("claude", "list", "--unknown"),
            ("claude", "enable", "default", "--global", "--local"),
            ("claude", "list", "--global", "--local"),
            ("augment",),
            ("augment", "unknown"),
            ("augment", "enable"),
            ("augment", "disable"),
            ("augment", "list", "extra"),
            ("augment", "list", "--unknown"),
            ("augment", "enable", "default", "--global", "--local"),
            ("augment", "list", "--global", "--local"),
            ("augment", "skills"),
            ("augment", "skills", "unknown"),
            ("augment", "skills", "list", "extra"),
            ("augment", "skills", "list", "--unknown"),
            ("augment", "skills", "list", "--global", "--local"),
            ("current", "extra"),
            ("current", "--verbose"),
            ("show", "default", "extra"),
            ("doctor", "extra"),
            ("completions",),
            ("completions", "powershell"),
            ("completions", "--powershell"),
            ("completions", "bash", "extra"),
            ("unknown-command",),
        ]
        for arguments in cases:
            with self.subTest(arguments=arguments):
                self.assert_parser_rejects(arguments)

        for arguments in (
            (),
            ("init", "default", "extra"),
            ("create", "new", "--unknown"),
            ("codex", "enable", "default", "--global", "--local"),
        ):
            with self.subTest(executable_arguments=arguments):
                result = self.run_cli(*arguments)
                self.assertEqual(result.returncode, 2, (result.stdout, result.stderr))
                self.assertIn("usage: skillset", result.stderr)
                self.assertIn("error:", result.stderr)

    def test_invalid_names_are_operational_errors_and_cannot_escape_skillsets(self):
        invalid_names = ["../escape", "a/b", ".hidden", "Upper", "two words", "-lead", "_lead"]
        for name in invalid_names:
            with self.subTest(validator_name=name):
                self.assert_invalid_name(name)

        init_home = self.new_home("invalid-init")
        init_result = self.run_cli_in_process("init", "../escape", home=init_home)
        self.assert_refused(init_result)
        self.assertFalse((init_home / ".agents" / "skillsets").exists())
        self.assertFalse((init_home / ".agents" / "escape").exists())

        self.initialize()
        for arguments, missing_path in (
            (("create", "Upper"), self.root / "skillsets" / "Upper"),
            (("use", "a/b"), None),
            (("rename", "default", ".hidden"), self.root / "skillsets" / ".hidden"),
            (("create", "copy", "--from", "../default"), self.root / "skillsets" / "copy"),
        ):
            with self.subTest(command=arguments[0], arguments=arguments):
                before = self.filesystem_snapshot(self.home)
                result = (
                    self.run_cli_in_process(*arguments)
                    if arguments in (
                        ("create", "Upper"),
                        ("use", "a/b"),
                        ("rename", "default", ".hidden"),
                    )
                    else self.run_cli(*arguments)
                )
                self.assert_refused(result)
                self.assertEqual(self.filesystem_snapshot(self.home), before)
                if missing_path is not None:
                    self.assertFalse(os.path.lexists(missing_path))

    def test_hidden_skillset_metadata_is_ignored(self):
        self.initialize()
        self.make_set(self.root, "extra")
        (self.root / "skillsets" / ".git").mkdir()

        for arguments in (("doctor",), ("list",), ("list", "--verbose")):
            with self.subTest(arguments=arguments):
                result = (
                    self.run_cli_in_process(*arguments)
                    if arguments in (("list",), ("list", "--verbose"))
                    else self.run_cli(*arguments)
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn(".git", result.stdout)

    def test_init_from_empty_state_creates_exact_layout(self):
        result = self.run_cli("init", "default")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_aliases(self.root, "default")
        self.assert_empty_set(self.root, "default")
        self.assertTrue((self.root / ".skillset.lock").is_file())

    def test_configured_external_directory_supports_complete_lifecycle(self):
        external = self.sandbox / "repository-skillsets"
        external.mkdir()
        self.write_config(self.home, external)

        initialized = self.run_cli_in_process("init", "default")
        created = self.run_cli_in_process("create", "experiment")
        activated = self.run_cli_in_process("use", "experiment")
        renamed = self.run_cli_in_process("rename", "default", "baseline")
        removed = self.run_cli_in_process("remove", "baseline", "--yes")
        codex_enabled = self.run_cli("codex", "enable", "experiment")
        codex_listed = self.run_cli("codex", "list")
        codex_disabled = self.run_cli("codex", "disable", "experiment")
        inspected = self.run_cli("doctor")

        self.assertEqual(initialized.returncode, 0, initialized.stderr)
        self.assertEqual(created.returncode, 0, created.stderr)
        self.assertEqual(activated.returncode, 0, activated.stderr)
        self.assertEqual(renamed.returncode, 0, renamed.stderr)
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertEqual(codex_enabled.returncode, 0, codex_enabled.stderr)
        self.assertEqual(codex_listed.stdout, "[g] experiment\n")
        self.assertEqual(codex_disabled.returncode, 0, codex_disabled.stderr)
        self.assertEqual(inspected.returncode, 0, inspected.stderr)
        self.assertTrue((self.root / "skillsets").is_symlink())
        self.assertEqual(os.readlink(self.root / "skillsets"), str(external))
        self.assert_empty_set(self.root, "experiment")
        self.assert_aliases(self.root, "experiment")
        self.assertEqual(self.run_cli_in_process("current").stdout, "experiment\n")
        self.assertEqual(self.run_cli_in_process("list").stdout, "* experiment\n")
        self.assertFalse(os.path.lexists(external / "default"))
        self.assertFalse(os.path.lexists(external / "baseline"))
        self.assertTrue((external / "experiment").is_dir())
        self.assertFalse(
            os.path.lexists(self.home / ".codex" / "skills" / "experiment")
        )

    def test_configured_init_accepts_other_valid_sets_and_refuses_name_collision(self):
        external = self.sandbox / "shared-skillsets"
        external.mkdir()
        external_root = self.sandbox / "external-root-view"
        external_root.mkdir()
        (external_root / "skillsets").symlink_to(external, target_is_directory=True)
        existing = self.make_set(external_root, "existing")
        marker = existing / "skills" / "keep"
        marker.write_bytes(b"unrelated")
        self.write_config(self.home, external)

        initialized = self.run_cli_in_process("init", "default")

        self.assertEqual(initialized.returncode, 0, initialized.stderr)
        self.assertEqual(marker.read_bytes(), b"unrelated")
        self.assertTrue((external / "default").is_dir())

        other_home = self.new_home("configured-collision")
        self.write_config(other_home, external)
        before = self.tree_contract_snapshot(external)
        collision = self.run_cli_in_process("init", "existing", home=other_home)

        self.assert_refused(collision)
        self.assertEqual(self.tree_contract_snapshot(external), before)
        self.assertFalse(os.path.lexists(other_home / ".agents" / "skillsets"))

    def test_configured_init_rejects_stale_create_staging_without_mutation(self):
        external = self.sandbox / "stale-staging-skillsets"
        staging = external / ".skillset-create-foo.staging"
        staging.mkdir(parents=True)
        marker = staging / "keep"
        marker.write_bytes(b"partially created data")
        self.write_config(self.home, external)
        (self.root / ".skillset.lock").write_text("", encoding="utf-8")
        home_before = self.filesystem_snapshot(self.home)
        external_before = self.filesystem_snapshot(external)

        result = self.run_cli_in_process("init", "default")

        self.assert_refused(result)
        self.assertIn(
            f"stale create staging path must be recovered: {staging}",
            result.stdout + result.stderr,
        )
        self.assertEqual(self.filesystem_snapshot(self.home), home_before)
        self.assertEqual(self.filesystem_snapshot(external), external_before)
        self.assertFalse(os.path.lexists(self.root / "skillsets"))

    def test_config_validation_rejects_noncanonical_or_untrusted_sources(self):
        real_source = self.sandbox / "real-config-source"
        real_source.mkdir()
        source_link = self.sandbox / "linked-config-source"
        source_link.symlink_to(real_source, target_is_directory=True)
        cases = (
            ("malformed", None, "{not json\n", "invalid config"),
            (
                "extra-key",
                {
                    "version": 1,
                    "skillsets_directory": str(real_source),
                    "extra": True,
                },
                None,
                "exactly",
            ),
            (
                "wrong-version",
                {"version": 2, "skillsets_directory": str(real_source)},
                None,
                "integer version 1",
            ),
            (
                "relative",
                {"version": 1, "skillsets_directory": "relative/skillsets"},
                None,
                "normalized absolute path",
            ),
            (
                "nonnormalized",
                {
                    "version": 1,
                    "skillsets_directory": str(real_source / ".." / real_source.name),
                },
                None,
                "normalized absolute path",
            ),
            (
                "missing",
                {
                    "version": 1,
                    "skillsets_directory": str(self.sandbox / "missing-source"),
                },
                None,
                "existing real directory",
            ),
            (
                "symlink-source",
                {"version": 1, "skillsets_directory": str(source_link)},
                None,
                "existing real directory",
            ),
        )
        for index, (label, value, raw, expected) in enumerate(cases):
            with self.subTest(label=label):
                home = self.new_home(f"invalid-config-{index}")
                self.write_config(home, real_source, value, raw=raw)
                before = self.tree_contract_snapshot(real_source)

                result = self.run_cli_in_process("init", "default", home=home)

                self.assert_refused(result)
                self.assertIn(expected, result.stdout + result.stderr)
                self.assertFalse(os.path.lexists(home / ".agents" / "skillsets"))
                self.assertEqual(self.tree_contract_snapshot(real_source), before)

        symlink_home = self.new_home("symlink-config")
        symlink_root = symlink_home / ".agents"
        symlink_root.mkdir()
        external_config = self.sandbox / "external-config.json"
        external_config.write_text(
            json.dumps(
                {"version": 1, "skillsets_directory": str(real_source)}
            )
            + "\n",
            encoding="utf-8",
        )
        (symlink_root / "config.json").symlink_to(external_config)

        result = self.run_cli_in_process("init", "default", home=symlink_home)

        self.assert_refused(result)
        self.assertIn("config must be a real regular file", result.stdout + result.stderr)
        self.assertFalse(os.path.lexists(symlink_root / "skillsets"))

        nested_home = self.new_home("nested-config-source")
        nested_source = nested_home / ".agents" / "external"
        nested_source.mkdir(parents=True)
        self.write_config(nested_home, nested_source)

        result = self.run_cli_in_process("init", "default", home=nested_home)

        self.assert_refused(result)
        self.assertIn(
            "configured skillsets directory must be outside the managed root",
            result.stdout + result.stderr,
        )
        self.assertFalse(os.path.lexists(nested_home / ".agents" / "skillsets"))

        linked_parent_home = self.new_home("linked-parent-config-source")
        linked_parent_root = linked_parent_home / ".agents"
        nested_source = linked_parent_root / "external"
        nested_source.mkdir(parents=True)
        root_alias = self.sandbox / "managed-root-alias"
        root_alias.symlink_to(linked_parent_root, target_is_directory=True)
        linked_source = root_alias / "external"
        self.write_config(linked_parent_home, linked_source)

        result = self.run_cli_in_process("init", "default", home=linked_parent_home)

        self.assert_refused(result)
        self.assertIn(
            "configured skillsets directory must resolve outside the managed root",
            result.stdout + result.stderr,
        )
        self.assertFalse(os.path.lexists(linked_parent_root / "skillsets"))
        self.assertFalse(os.path.lexists(nested_source / "default"))

    def test_configured_init_rolls_back_owned_link_and_set_after_interruptions(self):
        for index, failure_point in enumerate(("skillsets-link", "initial-set")):
            with self.subTest(failure_point=failure_point):
                home = self.new_home(f"configured-rollback-{index}")
                root = home / ".agents"
                external = self.sandbox / f"rollback-source-{index}"
                external.mkdir()
                unrelated = external / "unrelated"
                (unrelated / "skills").mkdir(parents=True)
                self.write_lock(unrelated / ".skill-lock.json")
                marker = unrelated / "skills" / "keep"
                marker.write_bytes(b"preserve")
                self.write_config(home, external)
                (root / "skills" / "alpha").mkdir(parents=True)
                payload = b"original skill\n"
                (root / "skills" / "alpha" / "SKILL.md").write_bytes(payload)
                lock_bytes = b'{"version": 3, "skills": {}, "dismissed": {}}\n'
                (root / ".skill-lock.json").write_bytes(lock_bytes)
                if failure_point == "skillsets-link":
                    fault = self.fault_environment(
                        f"""
                        import os
                        destination = {str(root / 'skillsets')!r}
                        original_symlink = os.symlink
                        def interrupt_after_link(source, target, *args, **kwargs):
                            result = original_symlink(source, target, *args, **kwargs)
                            if os.path.abspath(os.fspath(target)) == destination:
                                raise KeyboardInterrupt
                            return result
                        os.symlink = interrupt_after_link
                        """
                    )
                else:
                    fault = self.fault_environment(
                        f"""
                        import os
                        from pathlib import Path
                        destination = {str(external / 'default')!r}
                        original_mkdir = Path.mkdir
                        def interrupt_after_set(path, *args, **kwargs):
                            result = original_mkdir(path, *args, **kwargs)
                            if os.path.abspath(os.fspath(path)) == destination:
                                raise KeyboardInterrupt
                            return result
                        Path.mkdir = interrupt_after_set
                        """
                    )

                result = self.run_cli(
                    "init", "default", home=home, extra_environment=fault
                )

                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(os.path.lexists(root / "skillsets"))
                self.assertFalse(os.path.lexists(root / "active"))
                self.assertFalse((root / "skills").is_symlink())
                self.assertEqual(
                    (root / "skills" / "alpha" / "SKILL.md").read_bytes(), payload
                )
                self.assertFalse((root / ".skill-lock.json").is_symlink())
                self.assertEqual((root / ".skill-lock.json").read_bytes(), lock_bytes)
                self.assertFalse(os.path.lexists(external / "default"))
                self.assertEqual(marker.read_bytes(), b"preserve")
                self.assertTrue(external.is_dir())

    def test_init_adopts_existing_skills_and_version_three_lock_without_rewriting(self):
        source_skills = self.root / "skills"
        (source_skills / "alpha" / "nested").mkdir(parents=True)
        (source_skills / "alpha" / "SKILL.md").write_bytes(b"skill contents\n")
        (source_skills / "alpha" / "nested" / "data.bin").write_bytes(b"\x00\x01")
        lock_text = '{\n  "version": 3,\n  "skills": {},\n  "dismissed": {}\n}\n'
        self.write_lock(self.root / ".skill-lock.json", raw=lock_text)

        result = self.run_cli_in_process("init", "baseline")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_aliases(self.root, "baseline")
        adopted = self.root / "skillsets" / "baseline"
        self.assertEqual((adopted / "skills" / "alpha" / "SKILL.md").read_bytes(), b"skill contents\n")
        self.assertEqual((adopted / "skills" / "alpha" / "nested" / "data.bin").read_bytes(), b"\x00\x01")
        self.assertEqual((adopted / ".skill-lock.json").read_text(encoding="utf-8"), lock_text)

    def test_init_with_only_existing_skills_creates_empty_lock(self):
        (self.root / "skills" / "alpha").mkdir(parents=True)
        (self.root / "skills" / "alpha" / "SKILL.md").write_text("alpha\n", encoding="utf-8")

        result = self.run_cli_in_process("init", "mixed")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.root / "skills" / "alpha" / "SKILL.md").read_text(), "alpha\n")
        self.assertEqual(json.loads((self.root / ".skill-lock.json").read_text()), EMPTY_LOCK)

    def test_init_with_only_existing_lock_creates_empty_skills(self):
        self.write_lock(self.root / ".skill-lock.json")

        result = self.run_cli_in_process("init", "mixed")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(list((self.root / "skills").iterdir()), [])
        self.assertEqual(json.loads((self.root / ".skill-lock.json").read_text()), EMPTY_LOCK)

    def test_init_rejects_invalid_existing_lock_without_moving_state(self):
        (self.root / "skills" / "alpha").mkdir(parents=True)
        lock = self.root / ".skill-lock.json"
        self.write_lock(lock, {"version": 2, "skills": {}, "dismissed": {}})

        result = self.run_cli_in_process("init", "default")

        self.assert_refused(result)
        self.assertTrue((self.root / "skills" / "alpha").is_dir())
        self.assertFalse((self.root / "skills").is_symlink())
        self.assertEqual(json.loads(lock.read_text()), {"version": 2, "skills": {}, "dismissed": {}})
        self.assertFalse((self.root / "skillsets" / "default").exists())

    def test_init_rejects_unmanaged_root_symlinks(self):
        for index, entry in enumerate(("skills", ".skill-lock.json")):
            home = self.new_home(f"unmanaged-link-{index}")
            root = home / ".agents"
            root.mkdir()
            external = home / "external"
            if entry == "skills":
                external.mkdir()
            else:
                self.write_lock(external)
            (root / entry).symlink_to(external)

            result = self.run_cli_in_process("init", "default", home=home)

            with self.subTest(entry=entry):
                self.assert_refused(result)
                self.assertTrue((root / entry).is_symlink())
                self.assertEqual(Path(os.readlink(root / entry)), external)
                self.assertFalse((root / "skillsets" / "default").exists())

    def test_init_rejects_partial_managed_layouts(self):
        for index, entry in enumerate(("skillsets", "active")):
            home = self.new_home(f"partial-{index}")
            root = home / ".agents"
            root.mkdir()
            if entry == "skillsets":
                (root / entry).mkdir()
            else:
                (root / entry).symlink_to("skillsets/default")

            result = self.run_cli_in_process("init", "default", home=home)

            with self.subTest(entry=entry):
                self.assert_refused(result)
                self.assertTrue(os.path.lexists(root / entry))

    def test_init_rejects_stale_active_staging_without_mutation(self):
        self.root.mkdir()
        (self.root / ".skillset.lock").write_text("", encoding="utf-8")
        staging = self.root / ".skillset-use.staging"
        staging.write_text("foreign staging data", encoding="utf-8")
        before = self.tree_contract_snapshot(self.root)

        result = self.run_cli_in_process("init", "default")

        self.assert_refused(result)
        self.assertIn(str(staging), result.stdout + result.stderr)
        self.assertEqual(self.tree_contract_snapshot(self.root), before)
        self.assertFalse(os.path.lexists(self.root / "skillsets"))
        self.assertFalse(os.path.lexists(self.root / "active"))

    def test_init_refuses_target_collision_and_reinitialization(self):
        (self.root / "skillsets" / "default").mkdir(parents=True)
        marker = self.root / "skillsets" / "default" / "keep"
        marker.write_text("untouched", encoding="utf-8")
        result = self.run_cli_in_process("init", "default")
        self.assert_refused(result)
        self.assertEqual(marker.read_text(), "untouched")

        other_home = self.new_home("already-managed")
        self.initialize(home=other_home)
        result = self.run_cli_in_process("init", "again", home=other_home)
        self.assert_refused(result)
        self.assertFalse((other_home / ".agents" / "skillsets" / "again").exists())

    def test_create_empty_set_without_changing_active_set(self):
        initialized = self.run_cli_in_process("init", "default")
        self.assertEqual(initialized.returncode, 0, initialized.stderr)
        active_before = os.readlink(self.root / "active")

        result = self.run_cli_in_process("create", "experiment")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_empty_set(self.root, "experiment")
        self.assertEqual(os.readlink(self.root / "active"), active_before)

    def test_manual_skillset_creation_activation_and_display(self):
        self.initialize()

        created = self.run_cli_in_process("create", "--manual", "personal")
        self.assertEqual(created.returncode, 0, created.stderr)
        personal = self.root / "skillsets" / "personal"
        self.assertTrue((personal / "skills").is_dir())
        self.assertTrue((personal / ".skillset-manual").is_file())
        self.assertEqual((personal / ".skillset-manual").stat().st_size, 0)
        self.assertFalse(os.path.lexists(personal / ".skill-lock.json"))
        self.assertEqual(self.run_cli_in_process("list").stdout, "* default\npersonal [m]\n")
        verbose = self.run_cli_in_process("list", "--verbose")
        self.assertEqual(verbose.returncode, 0, verbose.stderr)
        verbose_lines = verbose.stdout.splitlines()
        self.assertIn("personal [m]", verbose.stdout)
        self.assertEqual(
            {line.index("|") for line in verbose_lines if "|" in line},
            {verbose_lines[0].index("|")},
        )
        self.assertEqual(
            self.run_cli_in_process("show", "personal").stdout,
            "Manual skillset [m]: no upstream lock metadata.\nNo skills installed.\n",
        )

        activated = self.run_cli_in_process("use", "personal")
        self.assertEqual(activated.returncode, 0, activated.stderr)
        self.assertEqual(os.readlink(self.root / "active"), "skillsets/personal")
        self.assertEqual(os.readlink(self.root / ".skill-lock.json"), "../.skillset-manual-empty-lock.json")
        sentinel = self.home / ".skillset-manual-empty-lock.json"
        self.assertEqual(json.loads(sentinel.read_text(encoding="utf-8")), EMPTY_LOCK)
        self.assertEqual(stat.S_IMODE(sentinel.stat().st_mode), 0o444)
        self.assertEqual(self.run_cli_in_process("list").stdout, "default\n* personal [m]\n")
        tty = self.run_cli_tty("list")
        self.assertEqual(tty.returncode, 0, tty.stderr)
        self.assertIn("\x1b[33m[m]\x1b[0m", tty.stdout)

        sentinel.chmod(0o644)
        sentinel.unlink()
        recreated = self.run_cli_in_process("use", "personal")
        self.assertEqual(recreated.returncode, 0, recreated.stderr)
        self.assertEqual(stat.S_IMODE(sentinel.stat().st_mode), 0o444)

        sentinel.chmod(0o644)
        sentinel.unlink()
        repaired = self.run_cli("doctor", "--fix", input_text="yes\n")
        self.assertEqual(repaired.returncode, 0, repaired.stderr)
        self.assertEqual(stat.S_IMODE(sentinel.stat().st_mode), 0o444)
        mutually_exclusive = self.run_cli_in_process(
            "create", "--manual", "--from", "default", "invalid"
        )
        self.assertEqual(mutually_exclusive.returncode, 2)

    def test_manual_sentinel_accepts_nonwritable_modes_and_refuses_writable_mode(self):
        self.initialize()
        self.assertEqual(self.run_cli_in_process("create", "--manual", "personal").returncode, 0)
        self.assertEqual(self.run_cli_in_process("use", "personal").returncode, 0)
        sentinel = self.home / ".skillset-manual-empty-lock.json"
        sentinel.chmod(0o400)
        accepted = self.run_cli_in_process("list")
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        self.assertEqual(accepted.stdout, "default\n* personal [m]\n")
        sentinel.chmod(0o644)
        rejected = self.run_cli_in_process("list")
        self.assert_refused(rejected)
        self.assertIn("manual empty-lock sentinel must be read-only", rejected.stderr)

    def test_manual_classification_rejects_marker_and_lock_misconfigurations(self):
        cases = ("unmarked", "both", "nonempty-marker", "symlink-marker")
        for index, case in enumerate(cases):
            with self.subTest(case=case):
                home = self.new_home(f"manual-classification-{index}")
                root = self.make_managed_layout(home)
                target = root / "skillsets" / "broken"
                (target / "skills").mkdir(parents=True)
                if case == "both":
                    (target / ".skillset-manual").touch()
                    self.write_lock(target / ".skill-lock.json")
                elif case == "nonempty-marker":
                    (target / ".skillset-manual").write_text("not empty", encoding="utf-8")
                elif case == "symlink-marker":
                    external = home / "marker"
                    external.touch()
                    (target / ".skillset-manual").symlink_to(external)

                result = self.run_cli_in_process("use", "broken", home=home)
                self.assert_refused(result)
                self.assertEqual(os.readlink(root / "active"), "skillsets/default")

    def test_manual_clone_preserves_mode_and_lock_aware_delegation_refuses_before_npx(self):
        self.initialize()
        self.assertEqual(self.run_cli("create", "--manual", "personal").returncode, 0)
        source = self.root / "skillsets" / "personal"
        (source / "skills" / "handwritten").mkdir()
        cloned = self.run_cli("create", "copy", "--from", "personal")
        self.assertEqual(cloned.returncode, 0, cloned.stderr)
        copy = self.root / "skillsets" / "copy"
        self.assertTrue((copy / ".skillset-manual").is_file())
        self.assertFalse(os.path.lexists(copy / ".skill-lock.json"))
        self.assertTrue((copy / "skills" / "handwritten").is_dir())

        self.assertEqual(self.run_cli("use", "personal").returncode, 0)
        environment, record = self.fake_npx_environment()
        refused = self.run_cli("skills", "update", extra_environment=environment)
        self.assert_refused(refused)
        self.assertIn("manually managed", refused.stderr)
        self.assertFalse(record.exists())
        passed = self.run_cli("skills", "find", "handwritten", extra_environment=environment)
        self.assertEqual(passed.returncode, 0, passed.stderr)
        self.assert_fake_argv(record, ["skills", "find", "handwritten"])

    def test_doctor_fix_completes_verified_interrupted_manual_activation(self):
        self.initialize()
        self.assertEqual(self.run_cli("create", "--manual", "personal").returncode, 0)
        fault = self.fault_environment(f"""
            import os
            target = {str(self.root / 'active')!r}
            original_replace = os.replace
            def fail_after_active(source, destination, *args, **kwargs):
                result = original_replace(source, destination, *args, **kwargs)
                if os.path.abspath(os.fspath(destination)) == target:
                    raise OSError("injected interruption after active replacement")
                return result
            os.replace = fail_after_active
        """)
        interrupted = self.run_cli("use", "personal", extra_environment=fault)
        self.assert_refused(interrupted)
        self.assertTrue(os.path.lexists(self.root / ".skillset-use.staging"))
        self.assertEqual(os.readlink(self.root / "active"), "skillsets/personal")
        self.assertEqual(os.readlink(self.root / ".skill-lock.json"), "active/.skill-lock.json")

        repaired = self.run_cli("doctor", "--fix", input_text="yes\n")
        self.assertEqual(repaired.returncode, 0, repaired.stderr)
        self.assertEqual(os.readlink(self.root / ".skill-lock.json"), "../.skillset-manual-empty-lock.json")
        self.assertFalse(os.path.lexists(self.root / ".skillset-use.staging"))

    def test_create_from_clones_complete_state_exactly(self):
        self.initialize()
        source = self.root / "skillsets" / "default"
        skill = source / "skills" / "alpha"
        skill.mkdir()
        executable = skill / "tool"
        executable.write_bytes(b"#!/bin/sh\nexit 0\n")
        executable.chmod(0o751)
        (skill / "tool-link").symlink_to("tool")
        lock_bytes = b'{"version":3,"skills":{},"dismissed":{}}\n'
        (source / ".skill-lock.json").write_bytes(lock_bytes)

        result = self.run_cli_in_process("create", "clone", "--from", "default")

        self.assertEqual(result.returncode, 0, result.stderr)
        clone = self.root / "skillsets" / "clone"
        self.assertEqual((clone / "skills" / "alpha" / "tool").read_bytes(), executable.read_bytes())
        self.assertEqual(stat.S_IMODE((clone / "skills" / "alpha" / "tool").stat().st_mode), 0o751)
        self.assertTrue((clone / "skills" / "alpha" / "tool-link").is_symlink())
        self.assertEqual(os.readlink(clone / "skills" / "alpha" / "tool-link"), "tool")
        self.assertEqual((clone / ".skill-lock.json").read_bytes(), lock_bytes)
        self.assertEqual(os.readlink(self.root / "active"), "skillsets/default")

    def test_create_use_activates_with_options_before_and_after_name(self):
        cases = (
            ("empty-after", ("create", "empty-after", "--use"), False),
            ("empty-before", ("create", "--use", "empty-before"), False),
            ("clone-after", ("create", "clone-after", "--from", "default", "--use"), True),
            ("clone-before", ("create", "--use", "--from", "default", "clone-before"), True),
            ("clone-short", ("create", "clone-short", "-f", "default", "--use"), True),
        )
        for index, (name, arguments, cloned) in enumerate(cases):
            home = self.new_home(f"create-use-{index}")
            root = self.make_managed_layout(home)
            source = root / "skillsets" / "default"
            (source / "skills" / "source-marker").write_bytes(b"source payload")
            lock_bytes = b'{"version":3,"skills":{},"dismissed":{}}\n'
            (source / ".skill-lock.json").write_bytes(lock_bytes)
            result = self.run_cli_in_process(*arguments, home=home)
            with self.subTest(arguments=arguments):
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assert_aliases(root, name)
                target = root / "skillsets" / name
                if cloned:
                    self.assertEqual(
                        (target / "skills" / "source-marker").read_bytes(),
                        b"source payload",
                    )
                    self.assertEqual((target / ".skill-lock.json").read_bytes(), lock_bytes)
                else:
                    self.assert_empty_set(root, name)

    def test_create_use_creation_failure_does_not_change_active_set(self):
        self.initialize()
        occupied = self.make_set(self.root, "occupied")
        marker = occupied / "skills" / "keep"
        marker.write_bytes(b"untouched")
        result = self.run_cli_in_process("create", "occupied", "--use")
        self.assert_refused(result)
        self.assertEqual(marker.read_bytes(), b"untouched")
        self.assert_aliases(self.root, "default")

    def test_create_use_activation_failure_keeps_new_set_and_previous_active(self):
        self.initialize()
        fault = self.fault_environment(f"""
            import os
            active = {str(self.root / 'active')!r}
            original_replace = os.replace
            def fail_active(source, destination, *args, **kwargs):
                if os.path.abspath(os.fspath(destination)) == active:
                    raise OSError("injected activation failure")
                return original_replace(source, destination, *args, **kwargs)
            os.replace = fail_active
        """)
        stable = {name: os.readlink(self.root / name)
                  for name in ("active", "skills", ".skill-lock.json")}
        result = self.run_cli("create", "experiment", "--use", extra_environment=fault)
        self.assert_refused(result)
        self.assert_empty_set(self.root, "experiment")
        self.assertEqual({name: os.readlink(self.root / name) for name in stable}, stable)
        self.assertTrue(os.path.lexists(self.root / ".skillset-use.staging"))

    def test_create_use_post_replace_failure_preserves_committed_activation(self):
        self.initialize()
        fault = self.fault_environment(f"""
            import os
            active = {str(self.root / 'active')!r}
            original_replace = os.replace
            def fail_after_active(source, destination, *args, **kwargs):
                result = original_replace(source, destination, *args, **kwargs)
                if os.path.abspath(os.fspath(destination)) == active:
                    raise OSError("injected post-replacement failure")
                return result
            os.replace = fail_after_active
        """)
        result = self.run_cli("create", "experiment", "--use", extra_environment=fault)
        self.assert_refused(result)
        self.assert_empty_set(self.root, "experiment")
        self.assert_aliases(self.root, "experiment")
        self.assertTrue(os.path.lexists(self.root / ".skillset-use.staging"))

    def test_create_help_documents_create_options(self):
        result = self.run_cli_in_process("create", "--help")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("-f SOURCE", result.stdout)
        self.assertIn("--from SOURCE", result.stdout)
        self.assertIn("clone from an existing skillset", result.stdout)
        self.assertIn("--use", result.stdout)

    def test_create_refuses_regular_and_symlink_target_collisions(self):
        regular_home = self.new_home("regular-collision")
        regular_root = self.make_managed_layout(regular_home)
        regular = self.make_set(regular_root, "occupied")
        marker = regular / "skills" / "keep"
        marker.write_text("keep", encoding="utf-8")
        result = self.run_cli_in_process("create", "occupied", home=regular_home)
        self.assert_refused(result)
        self.assertEqual(marker.read_text(), "keep")

        linked_home = self.new_home("symlink-collision")
        linked_root = self.make_managed_layout(linked_home)
        external = linked_home / "external-set"
        (external / "skills").mkdir(parents=True)
        self.write_lock(external / ".skill-lock.json")
        marker = external / "skills" / "keep"
        marker.write_text("untouched", encoding="utf-8")
        (linked_root / "skillsets" / "linked").symlink_to(external)
        result = self.run_cli_in_process("create", "linked", home=linked_home)
        self.assert_refused(result)
        self.assertEqual(marker.read_text(encoding="utf-8"), "untouched")

    def test_create_from_refuses_missing_incomplete_and_symlink_sources(self):
        for index, source in enumerate(("missing", "incomplete", "linked")):
            home = self.new_home(f"invalid-source-{index}")
            root = self.make_managed_layout(home)
            if source == "incomplete":
                (root / "skillsets" / source / "skills").mkdir(parents=True)
            elif source == "linked":
                external = home / "external-source"
                (external / "skills").mkdir(parents=True)
                self.write_lock(external / ".skill-lock.json")
                (root / "skillsets" / source).symlink_to(external)
            target = f"copy-{index}"
            with self.subTest(source=source):
                result = self.run_cli_in_process("create", target, "--from", source, home=home)
                self.assert_refused(result)
                self.assertFalse((root / "skillsets" / target).exists())

    def test_create_and_use_refuse_before_initialization(self):
        for command, name in (("create", "new"), ("use", "new")):
            home = self.new_home(f"pre-init-{command}")
            result = self.run_cli_in_process(command, name, home=home)
            with self.subTest(command=command):
                self.assert_refused(result)
                self.assertFalse((home / ".agents" / "skillsets" / "new").exists())

    def test_create_and_use_refuse_invalid_managed_layouts(self):
        def replace_link(path, target):
            path.unlink()
            path.symlink_to(target)

        mutations = {
            "noncanonical-skills-alias": lambda root: replace_link(
                root / "skills", "skillsets/default/skills"
            ),
            "noncanonical-lock-alias": lambda root: replace_link(
                root / ".skill-lock.json", "skillsets/default/.skill-lock.json"
            ),
            "absolute-active-alias": lambda root: replace_link(
                root / "active", str(root / "skillsets" / "default")
            ),
            "missing-active-target": lambda root: replace_link(
                root / "active", "skillsets/missing"
            ),
            "missing-set-skills": lambda root: shutil.rmtree(
                root / "skillsets" / "default" / "skills"
            ),
            "malformed-set-lock": lambda root: (
                root / "skillsets" / "default" / ".skill-lock.json"
            ).write_text("not json\n", encoding="utf-8"),
        }
        for index, (label, mutate) in enumerate(mutations.items()):
            home = self.new_home(f"invalid-layout-{index}")
            root = self.make_managed_layout(home)
            mutate(root)
            for command, name in (("create", "new"), ("use", "default")):
                with self.subTest(layout=label, command=command):
                    result = self.run_cli_in_process(command, name, home=home)
                    self.assert_refused(result)
            self.assertFalse((root / "skillsets" / "new").exists())

    def test_use_refuses_missing_broken_and_symlink_targets_without_switching(self):
        names = (
            "missing",
            "linked",
            "no-skills",
            "no-lock",
            "bad-lock",
            "linked-skills",
            "linked-lock",
        )
        for index, name in enumerate(names):
            home = self.new_home(f"invalid-use-target-{index}")
            root = self.make_managed_layout(home)
            target = root / "skillsets" / name
            if name == "linked":
                external = home / "external-target"
                (external / "skills").mkdir(parents=True)
                self.write_lock(external / ".skill-lock.json")
                target.symlink_to(external)
            elif name == "no-skills":
                target.mkdir()
                self.write_lock(target / ".skill-lock.json")
            elif name == "no-lock":
                (target / "skills").mkdir(parents=True)
            elif name == "bad-lock":
                (target / "skills").mkdir(parents=True)
                self.write_lock(target / ".skill-lock.json", raw="{broken\n")
            elif name == "linked-skills":
                target.mkdir()
                (target / "skills").symlink_to(home)
                self.write_lock(target / ".skill-lock.json")
            elif name == "linked-lock":
                (target / "skills").mkdir(parents=True)
                (target / ".skill-lock.json").symlink_to(
                    root / "skillsets" / "default" / ".skill-lock.json"
                )
            with self.subTest(name=name):
                result = self.run_cli_in_process("use", name, home=home)
                self.assert_refused(result)
                self.assertEqual(os.readlink(root / "active"), "skillsets/default")

    def test_use_atomically_changes_only_active_alias(self):
        self.initialize()
        self.run_cli_in_process("create", "experiment")
        stable = {
            name: ((self.root / name).lstat().st_ino, os.readlink(self.root / name))
            for name in ("skills", ".skill-lock.json")
        }

        first = self.run_cli_in_process("use", "experiment")
        second = self.run_cli_in_process("use", "default")

        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(os.readlink(self.root / "active"), "skillsets/default")
        for name, identity in stable.items():
            self.assertEqual(((self.root / name).lstat().st_ino, os.readlink(self.root / name)), identity)

    def test_failed_atomic_use_keeps_previous_active_set_and_aliases(self):
        self.initialize()
        self.run_cli_in_process("create", "experiment")
        root = str(self.root)
        fault = self.fault_environment(
            f"""
            import os
            target = {str(self.root / 'active')!r}
            original_replace = os.replace
            original_rename = os.rename
            def fail_at_active(source, destination, *args, **kwargs):
                if os.path.abspath(os.fspath(destination)) == target:
                    raise OSError("injected active replacement failure")
                return original_replace(source, destination, *args, **kwargs)
            def fail_rename_at_active(source, destination, *args, **kwargs):
                if os.path.abspath(os.fspath(destination)) == target:
                    raise OSError("injected active replacement failure")
                return original_rename(source, destination, *args, **kwargs)
            os.replace = fail_at_active
            os.rename = fail_rename_at_active
            """
        )
        aliases_before = {name: os.readlink(self.root / name) for name in ("active", "skills", ".skill-lock.json")}

        result = self.run_cli("use", "experiment", extra_environment=fault)

        self.assert_refused(result)
        self.assertEqual(
            {name: os.readlink(self.root / name) for name in aliases_before}, aliases_before
        )
        root_symlinks = {path.name for path in self.root.iterdir() if path.is_symlink()}
        self.assertEqual(root_symlinks, {"active", "skills", ".skill-lock.json"})
        self.assertTrue((Path(root) / "skillsets" / "experiment").is_dir())

    def test_rename_inactive_set_preserves_complete_tree_and_active_alias(self):
        self.initialize()
        source = self.make_set(self.root, "old")
        source.chmod(0o750)
        nested = source / "skills" / "alpha" / "nested"
        nested.mkdir(parents=True)
        nested.chmod(0o711)
        executable = nested / "tool"
        executable.write_bytes(b"#!/bin/sh\nprintf preserved\\n\n")
        executable.chmod(0o751)
        (nested / "tool-link").symlink_to("tool")
        lock_bytes = b'{"version":3,"skills":{"alpha":{}},"dismissed":{}}\n'
        (source / ".skill-lock.json").write_bytes(lock_bytes)
        expected_tree = self.tree_contract_snapshot(source)
        source_inode = source.stat().st_ino
        aliases_before = {
            name: ((self.root / name).lstat().st_ino, os.readlink(self.root / name))
            for name in ("active", "skills", ".skill-lock.json")
        }

        result = self.run_cli_in_process("rename", "old", "new")

        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        self.assertFalse(os.path.lexists(source))
        destination = self.root / "skillsets" / "new"
        self.assertEqual(destination.stat().st_ino, source_inode)
        self.assertEqual(self.tree_contract_snapshot(destination), expected_tree)
        self.assertEqual(
            {
                name: ((self.root / name).lstat().st_ino, os.readlink(self.root / name))
                for name in aliases_before
            },
            aliases_before,
        )

    def test_rename_active_set_retargets_only_active_and_updates_inspection(self):
        self.initialize("old")
        payload = self.root / "skillsets" / "old" / "skills" / "payload.bin"
        payload.write_bytes(b"active rename payload\x00\xff")
        stable_aliases = {
            name: ((self.root / name).lstat().st_ino, os.readlink(self.root / name))
            for name in ("skills", ".skill-lock.json")
        }

        result = self.run_cli_in_process("rename", "old", "new")
        current = self.run_cli_in_process("current")
        listed = self.run_cli_in_process("list")

        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        self.assertFalse(os.path.lexists(self.root / "skillsets" / "old"))
        self.assertEqual(
            (self.root / "skillsets" / "new" / "skills" / "payload.bin").read_bytes(),
            b"active rename payload\x00\xff",
        )
        self.assertEqual(os.readlink(self.root / "active"), "skillsets/new")
        for name, identity in stable_aliases.items():
            self.assertEqual(
                ((self.root / name).lstat().st_ino, os.readlink(self.root / name)),
                identity,
            )
        self.assertEqual((current.returncode, current.stdout, current.stderr), (0, "new\n", ""))
        self.assertEqual((listed.returncode, listed.stdout, listed.stderr), (0, "* new\n", ""))

    def test_rename_rejects_missing_source_and_invalid_names_without_mutation(self):
        self.initialize()
        self.make_set(self.root, "old")
        before = self.tree_contract_snapshot(self.root / "skillsets")

        missing = self.run_cli_in_process("rename", "missing", "new")
        self.assert_refused(missing)
        invalid_cases = (
            ("../escape", "new"),
            ("Upper", "new"),
            ("old", "../escape"),
            ("old", ".hidden"),
            ("old", "two words"),
        )
        for old, new in invalid_cases:
            with self.subTest(old=old, new=new):
                result = self.run_cli_in_process("rename", old, new)
                self.assert_refused(result)
        self.assertEqual(
            self.tree_contract_snapshot(self.root / "skillsets"), before
        )
        self.assertEqual(os.readlink(self.root / "active"), "skillsets/default")

    def test_rename_refuses_directory_file_and_symlink_collisions_without_overwrite(self):
        for index, kind in enumerate(("directory", "file", "symlink")):
            home = self.new_home(f"rename-collision-{index}")
            root = self.make_managed_layout(home)
            source = self.make_set(root, "old")
            (source / "skills" / "source-marker").write_bytes(b"source")
            destination = root / "skillsets" / "new"
            external = home / "external-target"
            if kind == "directory":
                target = self.make_set(root, "new")
                (target / "skills" / "keep").write_bytes(b"directory target")
            elif kind == "file":
                destination.write_bytes(b"file target")
            else:
                external.mkdir()
                (external / "keep").write_bytes(b"symlink target")
                destination.symlink_to(external, target_is_directory=True)
            source_before = self.tree_contract_snapshot(source)
            target_before = self.tree_contract_snapshot(destination)
            external_before = (
                self.tree_contract_snapshot(external) if external.exists() else None
            )

            with self.subTest(kind=kind):
                result = self.run_cli_in_process("rename", "old", "new", home=home)
                self.assert_refused(result)
                self.assertEqual(self.tree_contract_snapshot(source), source_before)
                self.assertEqual(
                    self.tree_contract_snapshot(destination), target_before
                )
                if external_before is not None:
                    self.assertEqual(
                        self.tree_contract_snapshot(external), external_before
                    )

    def test_rename_and_remove_refuse_uninitialized_and_invalid_layouts(self):
        for index, arguments in enumerate(
            (("rename", "old", "new"), ("remove", "old", "--yes"))
        ):
            home = self.new_home(f"lifecycle-uninitialized-{index}")
            result = self.run_cli_in_process(*arguments, home=home)
            with self.subTest(layout="uninitialized", command=arguments[0]):
                self.assert_refused(result)

        root = self.make_managed_layout(self.new_home("lifecycle-invalid"))
        (root / ".skillset.lock").write_text("", encoding="utf-8")
        self.make_set(root, "old")
        (root / "skills").unlink()
        (root / "skills").symlink_to("skillsets/default/skills")
        before = self.tree_contract_snapshot(root)
        for arguments in (("rename", "old", "new"), ("remove", "old", "--yes")):
            with self.subTest(layout="invalid", command=arguments[0]):
                result = self.run_cli_in_process(*arguments, home=root.parent)
                self.assert_refused(result)
                self.assertNotIn("Remove skillset", result.stderr)
                self.assertEqual(self.tree_contract_snapshot(root), before)

    def test_lifecycle_paths_refuse_source_symlinks_and_cannot_escape_skillsets(self):
        home = self.new_home("lifecycle-containment")
        root = self.make_managed_layout(home)
        external_set = home / "external-set"
        (external_set / "skills").mkdir(parents=True)
        self.write_lock(external_set / ".skill-lock.json")
        external_marker = external_set / "skills" / "keep"
        external_marker.write_bytes(b"external set untouched")
        (root / "skillsets" / "linked").symlink_to(
            external_set, target_is_directory=True
        )
        outside = root / "escape"
        outside.mkdir()
        outside_marker = outside / "keep"
        outside_marker.write_bytes(b"outside untouched")
        external_before = self.tree_contract_snapshot(external_set)
        outside_before = self.tree_contract_snapshot(outside)

        symlink_cases = (
            ("rename", "linked", "new"),
            ("remove", "linked", "--yes"),
        )
        for arguments in symlink_cases:
            with self.subTest(arguments=arguments):
                result = self.run_cli_in_process(*arguments, home=home)
                self.assert_refused(result)
                self.assertNotIn("Remove skillset", result.stderr)
                self.assertEqual(
                    self.tree_contract_snapshot(external_set), external_before
                )
        self.assertTrue((root / "skillsets" / "linked").is_symlink())
        (root / "skillsets" / "linked").unlink()

        traversal_cases = (
            ("rename", "../escape", "new"),
            ("rename", "default", "../escape"),
            ("remove", "../escape", "--yes"),
        )
        for arguments in traversal_cases:
            with self.subTest(arguments=arguments):
                result = self.run_cli_in_process(*arguments, home=home)
                self.assert_refused(result)
                self.assertNotIn("Remove skillset", result.stderr)
                self.assertEqual(
                    self.tree_contract_snapshot(external_set), external_before
                )
                self.assertEqual(self.tree_contract_snapshot(outside), outside_before)

    def test_lifecycle_operations_refuse_stale_active_staging_without_mutation(self):
        cases = (
            ("inactive-rename", ("rename", "old", "new")),
            ("active-rename", ("rename", "default", "renamed")),
            ("remove", ("remove", "victim", "--yes")),
        )
        for index, (label, arguments) in enumerate(cases):
            home = self.new_home(f"lifecycle-stale-{index}")
            root = self.make_managed_layout(home)
            (root / ".skillset.lock").write_text("", encoding="utf-8")
            self.make_set(root, "old")
            self.make_set(root, "victim")
            staging = root / ".skillset-use.staging"
            staging.write_text("foreign staging data", encoding="utf-8")
            before = self.tree_contract_snapshot(root)

            with self.subTest(label=label):
                result = self.run_cli_in_process(*arguments, home=home)
                self.assert_refused(result)
                self.assertIn(str(staging), result.stdout + result.stderr)
                self.assertNotIn("Remove skillset", result.stderr)
                self.assertEqual(self.tree_contract_snapshot(root), before)

    def test_active_rename_retarget_failure_rolls_directory_back_and_cleans_staging(self):
        self.initialize("old")
        payload = self.root / "skillsets" / "old" / "skills" / "keep"
        payload.write_bytes(b"recoverable payload")
        old = str(self.root / "skillsets" / "old")
        new = str(self.root / "skillsets" / "new")
        active = str(self.root / "active")
        staging = self.root / ".skillset-use.staging"
        reached = self.sandbox / "rename-retarget-reached"
        fault = self.fault_environment(
            f"""
            import os
            from pathlib import Path
            old = {old!r}
            new = {new!r}
            active = {active!r}
            reached = Path({str(reached)!r})
            original_replace = os.replace
            def fail_active(source, destination, *args, **kwargs):
                if os.path.abspath(os.fspath(destination)) == active:
                    if os.path.lexists(old) or not os.path.isdir(new):
                        raise AssertionError("active retarget preceded directory rename")
                    reached.write_text(os.fspath(source), encoding="utf-8")
                    raise OSError("injected active retarget failure")
                return original_replace(source, destination, *args, **kwargs)
            os.replace = fail_active
            """
        )

        result = self.run_cli("rename", "old", "new", extra_environment=fault)

        self.assert_refused(result)
        self.assertTrue(reached.exists(), "active retarget was not attempted")
        self.assertEqual(Path(reached.read_text(encoding="utf-8")), staging)
        self.assertEqual(payload.read_bytes(), b"recoverable payload")
        self.assertFalse(os.path.lexists(self.root / "skillsets" / "new"))
        self.assertEqual(os.readlink(self.root / "active"), "skillsets/old")
        self.assertFalse(os.path.lexists(staging))

    def test_active_rename_keyboard_interrupt_before_replacement_rolls_back(self):
        self.initialize("old")
        payload = self.root / "skillsets" / "old" / "skills" / "keep"
        payload.write_bytes(b"interrupt payload")
        old = str(self.root / "skillsets" / "old")
        new = str(self.root / "skillsets" / "new")
        active = str(self.root / "active")
        staging = self.root / ".skillset-use.staging"
        reached = self.sandbox / "rename-interrupt-reached"
        fault = self.fault_environment(
            f"""
            import os
            from pathlib import Path
            old = {old!r}
            new = {new!r}
            active = {active!r}
            reached = Path({str(reached)!r})
            original_replace = os.replace
            def interrupt_active(source, destination, *args, **kwargs):
                if os.path.abspath(os.fspath(destination)) == active:
                    if os.path.lexists(old) or not os.path.isdir(new):
                        raise AssertionError("active retarget preceded directory rename")
                    reached.write_text(os.fspath(source), encoding="utf-8")
                    raise KeyboardInterrupt
                return original_replace(source, destination, *args, **kwargs)
            os.replace = interrupt_active
            """
        )

        result = self.run_cli("rename", "old", "new", extra_environment=fault)

        self.assertEqual(result.returncode, 130, (result.stdout, result.stderr))
        self.assertTrue(reached.exists(), "active retarget was not attempted")
        self.assertEqual(Path(reached.read_text(encoding="utf-8")), staging)
        self.assertEqual(payload.read_bytes(), b"interrupt payload")
        self.assertFalse(os.path.lexists(self.root / "skillsets" / "new"))
        self.assertEqual(os.readlink(self.root / "active"), "skillsets/old")
        self.assertFalse(os.path.lexists(staging))

    def test_active_rename_keyboard_interrupt_after_directory_move_rolls_back(self):
        self.initialize("old")
        payload = self.root / "skillsets" / "old" / "skills" / "keep"
        payload.write_bytes(b"post-move interrupt payload")
        old = str(self.root / "skillsets" / "old")
        new = str(self.root / "skillsets" / "new")
        moved = self.sandbox / "rename-directory-moved"
        fault = self.fault_environment(
            f"""
            import os
            from pathlib import Path
            old = {old!r}
            new = {new!r}
            moved = Path({str(moved)!r})
            original_rename = os.rename
            interrupted = False
            def interrupt_after_move(source, destination, *args, **kwargs):
                global interrupted
                pair = (os.path.abspath(os.fspath(source)),
                        os.path.abspath(os.fspath(destination)))
                result = original_rename(source, destination, *args, **kwargs)
                if pair == (old, new) and not interrupted:
                    interrupted = True
                    moved.write_text("moved", encoding="utf-8")
                    raise KeyboardInterrupt
                return result
            os.rename = interrupt_after_move
            """
        )

        result = self.run_cli("rename", "old", "new", extra_environment=fault)

        self.assertEqual(result.returncode, 130, (result.stdout, result.stderr))
        self.assertTrue(moved.exists(), "directory rename was not reached")
        self.assertTrue(payload.is_file(), "active directory rename was not rolled back")
        self.assertEqual(payload.read_bytes(), b"post-move interrupt payload")
        self.assertFalse(os.path.lexists(self.root / "skillsets" / "new"))
        self.assertEqual(os.readlink(self.root / "active"), "skillsets/old")
        self.assertFalse(os.path.lexists(self.root / ".skillset-use.staging"))

    def test_active_rename_rollback_failure_reports_paths_and_preserves_staged_data(self):
        self.initialize("old")
        old = self.root / "skillsets" / "old"
        new = self.root / "skillsets" / "new"
        active = self.root / "active"
        (old / "skills" / "only-copy").write_bytes(b"only staged copy")
        expected_tree = self.tree_contract_snapshot(old)
        fault = self.fault_environment(
            f"""
            import os
            old = {str(old)!r}
            new = {str(new)!r}
            active = {str(active)!r}
            renamed = False
            original_rename = os.rename
            original_replace = os.replace
            def paths(source, destination):
                return (os.path.abspath(os.fspath(source)),
                        os.path.abspath(os.fspath(destination)))
            def injected_rename(source, destination, *args, **kwargs):
                global renamed
                pair = paths(source, destination)
                if renamed and pair == (new, old):
                    raise OSError("injected rollback failure")
                result = original_rename(source, destination, *args, **kwargs)
                if pair == (old, new):
                    renamed = True
                return result
            def injected_replace(source, destination, *args, **kwargs):
                global renamed
                pair = paths(source, destination)
                if pair[1] == active:
                    raise OSError("injected active retarget failure")
                if renamed and pair == (new, old):
                    raise OSError("injected rollback failure")
                result = original_replace(source, destination, *args, **kwargs)
                if pair == (old, new):
                    renamed = True
                return result
            os.rename = injected_rename
            os.replace = injected_replace
            """
        )

        result = self.run_cli("rename", "old", "new", extra_environment=fault)

        self.assert_refused(result)
        report = result.stdout + result.stderr
        for path in (old, new, active):
            self.assertIn(str(path), report)
        self.assertIn("doctor", report.lower())
        self.assertFalse(os.path.lexists(old))
        self.assertEqual(self.tree_contract_snapshot(new), expected_tree)
        self.assertEqual(os.readlink(active), "skillsets/old")
        self.assertFalse(os.path.lexists(self.root / ".skillset-use.staging"))

    def test_active_rename_failure_after_replace_leaves_valid_committed_layout(self):
        self.initialize("old")
        payload = self.root / "skillsets" / "old" / "skills" / "only-copy"
        payload.write_bytes(b"committed payload")
        active = str(self.root / "active")
        staging = self.root / ".skillset-use.staging"
        replaced = self.sandbox / "rename-active-replaced"
        fault = self.fault_environment(
            f"""
            import os
            from pathlib import Path
            active = {active!r}
            replaced = Path({str(replaced)!r})
            original_replace = os.replace
            def fail_after_active_replace(source, destination, *args, **kwargs):
                result = original_replace(source, destination, *args, **kwargs)
                if os.path.abspath(os.fspath(destination)) == active:
                    replaced.write_text(os.fspath(source), encoding="utf-8")
                    raise OSError("injected post-replace failure")
                return result
            os.replace = fail_after_active_replace
            """
        )

        result = self.run_cli("rename", "old", "new", extra_environment=fault)

        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        self.assertTrue(replaced.exists(), "active replacement was not reached")
        self.assertEqual(Path(replaced.read_text(encoding="utf-8")), staging)
        self.assertFalse(os.path.lexists(self.root / "skillsets" / "old"))
        self.assertEqual(
            (self.root / "skillsets" / "new" / "skills" / "only-copy").read_bytes(),
            b"committed payload",
        )
        self.assertEqual(os.readlink(self.root / "active"), "skillsets/new")
        self.assertFalse(os.path.lexists(staging))
        current = self.run_cli("current")
        listed = self.run_cli("list")
        self.assertEqual((current.returncode, current.stdout), (0, "new\n"))
        self.assertEqual((listed.returncode, listed.stdout), (0, "* new\n"))

    def test_active_rename_keyboard_interrupt_after_replace_keeps_committed_layout(self):
        self.initialize("old")
        payload = self.root / "skillsets" / "old" / "skills" / "only-copy"
        payload.write_bytes(b"interrupt committed payload")
        active = str(self.root / "active")
        replaced = self.sandbox / "rename-active-interrupted-after-replace"
        fault = self.fault_environment(
            f"""
            import os
            from pathlib import Path
            active = {active!r}
            replaced = Path({str(replaced)!r})
            original_replace = os.replace
            def interrupt_after_active_replace(source, destination, *args, **kwargs):
                result = original_replace(source, destination, *args, **kwargs)
                if os.path.abspath(os.fspath(destination)) == active:
                    replaced.write_text("replaced", encoding="utf-8")
                    raise KeyboardInterrupt
                return result
            os.replace = interrupt_after_active_replace
            """
        )

        result = self.run_cli("rename", "old", "new", extra_environment=fault)

        self.assertEqual(result.returncode, 130, (result.stdout, result.stderr))
        self.assertTrue(replaced.exists(), "active replacement was not reached")
        self.assertFalse(os.path.lexists(self.root / "skillsets" / "old"))
        self.assertEqual(
            (self.root / "skillsets" / "new" / "skills" / "only-copy").read_bytes(),
            b"interrupt committed payload",
        )
        self.assertEqual(os.readlink(self.root / "active"), "skillsets/new")
        self.assertFalse(os.path.lexists(self.root / ".skillset-use.staging"))
        current = self.run_cli("current")
        self.assertEqual((current.returncode, current.stdout), (0, "new\n"))

    def test_remove_prompt_is_exact_and_accepts_case_insensitive_y_or_yes(self):
        prompt = "Remove skillset 'victim'? [y/N] "
        for index, response in enumerate(("y\n", "Y\n", "yes\n", "YeS\n")):
            home = self.new_home(f"remove-confirm-{index}")
            root = self.make_managed_layout(home)
            victim = self.make_set(root, "victim")
            (victim / "skills" / "keep").write_bytes(b"removed")

            with self.subTest(response=response.strip()):
                result = self.run_cli(
                    "remove", "victim", home=home, input_text=response
                )
                self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
                self.assertEqual(result.stderr, prompt)
                self.assertFalse(os.path.lexists(victim))

    def test_remove_yes_skips_prompt(self):
        self.initialize()
        victim = self.make_set(self.root, "victim")

        result = self.run_cli_in_process("remove", "victim", "--yes")

        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        self.assertNotIn("Remove skillset", result.stderr)
        self.assertFalse(os.path.lexists(victim))

    def test_remove_decline_empty_invalid_and_eof_cancel_without_mutation(self):
        cases = (("decline", "n\n"), ("empty", "\n"), ("invalid", "maybe\n"), ("eof", ""))
        prompt = "Remove skillset 'victim'? [y/N] "
        for index, (label, response) in enumerate(cases):
            home = self.new_home(f"remove-cancel-{index}")
            root = self.make_managed_layout(home)
            victim = self.make_set(root, "victim")
            nested = victim / "skills" / "nested"
            nested.mkdir()
            (nested / "keep").write_bytes(b"preserved")
            before = self.tree_contract_snapshot(victim)

            with self.subTest(label=label):
                result = self.run_cli(
                    "remove", "victim", home=home, input_text=response
                )
                self.assert_refused(result)
                self.assertTrue(result.stderr.startswith(prompt), result.stderr)
                self.assertIn("cancelled", (result.stdout + result.stderr).lower())
                self.assertEqual(self.tree_contract_snapshot(victim), before)

    def test_remove_rejects_active_set_before_prompt_even_with_yes(self):
        self.initialize("active-set")
        active = self.root / "skillsets" / "active-set"
        before = self.tree_contract_snapshot(active)
        cases = (("remove", "active-set"), ("remove", "active-set", "--yes"))

        for arguments in cases:
            with self.subTest(arguments=arguments):
                result = self.run_cli(*arguments, input_text="yes\n")
                self.assert_refused(result)
                self.assertNotIn("Remove skillset", result.stderr)
                self.assertEqual(self.tree_contract_snapshot(active), before)

    def test_remove_refuses_missing_invalid_symlink_and_invalid_layout_before_prompt(self):
        prompt = "Remove skillset"
        self.initialize()
        victim = self.make_set(self.root, "victim")
        before = self.tree_contract_snapshot(victim)
        for name in ("missing", "../escape", "Upper", ".hidden", "two words"):
            with self.subTest(case="name", name=name):
                result = self.run_cli("remove", name, input_text="yes\n")
                self.assert_refused(result)
                self.assertNotIn(prompt, result.stderr)
                self.assertEqual(self.tree_contract_snapshot(victim), before)

        symlink_home = self.new_home("remove-symlink")
        symlink_root = self.make_managed_layout(symlink_home)
        external = symlink_home / "external"
        (external / "skills").mkdir(parents=True)
        self.write_lock(external / ".skill-lock.json")
        marker = external / "skills" / "keep"
        marker.write_bytes(b"external")
        (symlink_root / "skillsets" / "linked").symlink_to(
            external, target_is_directory=True
        )
        external_before = self.tree_contract_snapshot(external)
        result = self.run_cli(
            "remove", "linked", home=symlink_home, input_text="yes\n"
        )
        self.assert_refused(result)
        self.assertNotIn(prompt, result.stderr)
        self.assertEqual(self.tree_contract_snapshot(external), external_before)
        self.assertTrue((symlink_root / "skillsets" / "linked").is_symlink())

        invalid_home = self.new_home("remove-invalid-layout")
        invalid_root = self.make_managed_layout(invalid_home)
        invalid_victim = self.make_set(invalid_root, "victim")
        (invalid_root / ".skill-lock.json").unlink()
        (invalid_root / ".skill-lock.json").symlink_to(
            "skillsets/default/.skill-lock.json"
        )
        invalid_before = self.tree_contract_snapshot(invalid_victim)
        result = self.run_cli(
            "remove", "victim", home=invalid_home, input_text="yes\n"
        )
        self.assert_refused(result)
        self.assertNotIn(prompt, result.stderr)
        self.assertEqual(self.tree_contract_snapshot(invalid_victim), invalid_before)

    def test_remove_nested_tree_succeeds_without_following_external_links(self):
        self.initialize()
        victim = self.make_set(self.root, "victim")
        nested = victim / "skills" / "alpha" / "one" / "two"
        nested.mkdir(parents=True)
        (nested / "payload").write_bytes(b"nested payload")
        external = self.home / "external-tree"
        external.mkdir()
        marker = external / "keep"
        marker.write_bytes(b"must survive")
        (victim / "skills" / "external-link").symlink_to(
            external, target_is_directory=True
        )
        external_before = self.tree_contract_snapshot(external)

        result = self.run_cli_in_process("remove", "victim", "--yes")

        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        self.assertFalse(os.path.lexists(victim))
        self.assertEqual(self.tree_contract_snapshot(external), external_before)

    def test_rename_and_remove_wait_for_advisory_lock_with_markers(self):
        self.initialize()
        self.make_set(self.root, "old")
        self.make_set(self.root, "victim")
        cases = (("rename", "old", "new"), ("remove", "victim", "--yes"))
        lock_path = self.root / ".skillset.lock"

        for index, arguments in enumerate(cases):
            attempted = self.sandbox / f"lifecycle-lock-attempted-{index}"
            fault = self.fault_environment(
                f"""
                import fcntl
                from pathlib import Path
                marker = Path({str(attempted)!r})
                original_flock = fcntl.flock
                def marked_flock(file, operation):
                    if operation & fcntl.LOCK_EX:
                        marker.write_text("attempted", encoding="utf-8")
                    return original_flock(file, operation)
                fcntl.flock = marked_flock
                """
            )
            process = None
            with self.subTest(command=arguments[0]):
                with lock_path.open("a+") as lock_file:
                    fcntl.flock(lock_file, fcntl.LOCK_EX)
                    process = self.popen_cli(
                        *arguments, extra_environment=fault
                    )
                    try:
                        self.wait_for_path(attempted, process)
                        self.assertIsNone(
                            process.poll(), f"{arguments} did not wait for lock"
                        )
                    finally:
                        fcntl.flock(lock_file, fcntl.LOCK_UN)
                try:
                    stdout, stderr = process.communicate(timeout=5)
                finally:
                    if process.poll() is None:
                        process.kill()
                        process.communicate(timeout=2)
                self.assertEqual(process.returncode, 0, (stdout, stderr))

    def test_remove_confirmation_waits_while_holding_advisory_lock(self):
        self.initialize()
        victim = self.make_set(self.root, "victim")
        lock_acquired = self.sandbox / "remove-confirm-lock-acquired"
        input_started = self.sandbox / "remove-confirm-input-started"
        fault = self.fault_environment(
            f"""
            import fcntl
            import sys
            from pathlib import Path
            acquired = Path({str(lock_acquired)!r})
            reading = Path({str(input_started)!r})
            original_flock = fcntl.flock
            def marked_flock(file, operation):
                result = original_flock(file, operation)
                if operation & fcntl.LOCK_EX:
                    acquired.write_text("acquired", encoding="utf-8")
                return result
            class MarkedInput:
                def __init__(self, wrapped):
                    self.wrapped = wrapped
                def __getattr__(self, name):
                    return getattr(self.wrapped, name)
                def read(self, *args, **kwargs):
                    reading.write_text("read", encoding="utf-8")
                    return self.wrapped.read(*args, **kwargs)
                def readline(self, *args, **kwargs):
                    reading.write_text("readline", encoding="utf-8")
                    return self.wrapped.readline(*args, **kwargs)
            fcntl.flock = marked_flock
            sys.stdin = MarkedInput(sys.stdin)
            """
        )
        process = self.popen_cli(
            "remove",
            "victim",
            extra_environment=fault,
            stdin=subprocess.PIPE,
        )
        try:
            self.wait_for_path(input_started, process)
            self.assertTrue(lock_acquired.exists(), "confirmation began before locking")
            self.assertIsNone(process.poll(), "confirmation did not wait for input")
            with (self.root / ".skillset.lock").open("a+") as probe:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            stdout, stderr = process.communicate("yes\n", timeout=5)
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=2)

        self.assertEqual(process.returncode, 0, (stdout, stderr))
        self.assertEqual(stderr, "Remove skillset 'victim'? [y/N] ")
        self.assertFalse(os.path.lexists(victim))

    def test_every_management_operation_waits_for_advisory_lock(self):
        self.root.mkdir()

        def run_while_locked(*arguments):
            lock_path = self.root / ".skillset.lock"
            with lock_path.open("a+") as lock_file:
                fcntl.flock(lock_file, fcntl.LOCK_EX)
                process = self.popen_cli(*arguments)
                try:
                    time.sleep(0.2)
                    self.assertIsNone(process.poll(), f"{arguments} did not wait for the lock")
                finally:
                    fcntl.flock(lock_file, fcntl.LOCK_UN)
                stdout, stderr = process.communicate(timeout=5)
            self.assertEqual(process.returncode, 0, (stdout, stderr))

        run_while_locked("init", "default")
        run_while_locked("create", "experiment")
        run_while_locked("use", "experiment")

    def test_interrupted_create_staging_is_refused_on_retry(self):
        self.initialize()
        marker = self.sandbox / "staging-path"
        destination = str(self.root / "skillsets" / "clone")
        fault = self.fault_environment(
            f"""
            import os
            import time
            from pathlib import Path
            destination = {destination!r}
            marker = Path({str(marker)!r})
            original_replace = os.replace
            original_rename = os.rename
            def stall_replace(source, target, *args, **kwargs):
                if os.path.abspath(os.fspath(target)) == destination:
                    marker.write_text(os.fspath(source), encoding="utf-8")
                    time.sleep(60)
                return original_replace(source, target, *args, **kwargs)
            def stall_rename(source, target, *args, **kwargs):
                if os.path.abspath(os.fspath(target)) == destination:
                    marker.write_text(os.fspath(source), encoding="utf-8")
                    time.sleep(60)
                return original_rename(source, target, *args, **kwargs)
            os.replace = stall_replace
            os.rename = stall_rename
            """
        )
        process = self.popen_cli("create", "clone", "--from", "default", extra_environment=fault)
        try:
            deadline = time.monotonic() + 5
            while not marker.exists() and process.poll() is None and time.monotonic() < deadline:
                time.sleep(0.02)
            if not marker.exists():
                if process.poll() is None:
                    self.fail("create did not reach atomic staging placement")
                self.fail(f"create exited before staging placement: {process.communicate()}")
            staging = Path(marker.read_text(encoding="utf-8"))
            if not staging.is_absolute():
                staging = self.home / staging
            process.kill()
            process.communicate(timeout=2)
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=2)

        self.assertTrue(os.path.lexists(staging))
        result = self.run_cli("create", "clone", "--from", "default")
        self.assert_refused(result)
        self.assertTrue(os.path.lexists(staging))
        self.assertFalse((self.root / "skillsets" / "clone").exists())
        self.assertIn(str(staging), result.stdout + result.stderr)

    def test_init_rolls_back_after_keyboard_interrupt(self):
        (self.root / "skills" / "alpha").mkdir(parents=True)
        payload = b"original skill\n"
        (self.root / "skills" / "alpha" / "SKILL.md").write_bytes(payload)
        lock_bytes = b'{"version": 3, "skills": {}, "dismissed": {}}\n'
        (self.root / ".skill-lock.json").write_bytes(lock_bytes)
        fault = self.fault_environment(
            f"""
            import os
            destination = {str(self.root / 'active')!r}
            original_symlink = os.symlink
            def interrupt_alias(source, target, *args, **kwargs):
                if os.path.abspath(os.fspath(target)) == destination:
                    original_symlink(source, target, *args, **kwargs)
                    raise KeyboardInterrupt
                return original_symlink(source, target, *args, **kwargs)
            os.symlink = interrupt_alias
            """
        )

        result = self.run_cli("init", "default", extra_environment=fault)

        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.root / "skills").is_symlink())
        self.assertEqual((self.root / "skills" / "alpha" / "SKILL.md").read_bytes(), payload)
        self.assertFalse((self.root / ".skill-lock.json").is_symlink())
        self.assertEqual((self.root / ".skill-lock.json").read_bytes(), lock_bytes)
        self.assertFalse(os.path.lexists(self.root / "active"))
        self.assertFalse((self.root / "skillsets" / "default").exists())

    def test_init_rolls_back_after_recoverable_alias_failure(self):
        (self.root / "skills" / "alpha").mkdir(parents=True)
        payload = b"original skill\n"
        (self.root / "skills" / "alpha" / "SKILL.md").write_bytes(payload)
        lock_bytes = b'{"version": 3, "skills": {}, "dismissed": {}}\n'
        (self.root / ".skill-lock.json").write_bytes(lock_bytes)
        fault = self.fault_environment(
            f"""
            import os
            destination = {str(self.root / '.skill-lock.json')!r}
            original_symlink = os.symlink
            def fail_lock_alias(source, target, *args, **kwargs):
                if os.path.abspath(os.fspath(target)) == destination:
                    raise OSError("injected alias failure")
                return original_symlink(source, target, *args, **kwargs)
            os.symlink = fail_lock_alias
            """
        )

        result = self.run_cli("init", "default", extra_environment=fault)

        self.assert_refused(result)
        self.assertFalse((self.root / "skills").is_symlink())
        self.assertEqual((self.root / "skills" / "alpha" / "SKILL.md").read_bytes(), payload)
        self.assertFalse((self.root / ".skill-lock.json").is_symlink())
        self.assertEqual((self.root / ".skill-lock.json").read_bytes(), lock_bytes)
        self.assertFalse(os.path.lexists(self.root / "active"))
        self.assertFalse((self.root / "skillsets" / "default").exists())

    def test_init_rollback_failure_reports_concrete_recovery_paths(self):
        (self.root / "skills" / "alpha").mkdir(parents=True)
        self.write_lock(self.root / ".skill-lock.json")
        original_skills = str(self.root / "skills")
        original_lock = str(self.root / ".skill-lock.json")
        staged_set = str(self.root / "skillsets" / "default")
        fault = self.fault_environment(
            f"""
            import os
            import shutil
            alias = {original_lock!r}
            rollback_targets = {{{original_skills!r}, {original_lock!r}}}
            failed = False
            original_symlink = os.symlink
            original_rename = os.rename
            original_replace = os.replace
            original_move = shutil.move
            def fail_alias(source, target, *args, **kwargs):
                global failed
                if os.path.abspath(os.fspath(target)) == alias:
                    failed = True
                    raise OSError("injected alias failure")
                return original_symlink(source, target, *args, **kwargs)
            def refuse_rollback(function, source, target, *args, **kwargs):
                if failed and os.path.abspath(os.fspath(target)) in rollback_targets:
                    raise OSError("injected rollback failure")
                return function(source, target, *args, **kwargs)
            os.symlink = fail_alias
            os.rename = lambda source, target, *args, **kwargs: refuse_rollback(
                original_rename, source, target, *args, **kwargs
            )
            os.replace = lambda source, target, *args, **kwargs: refuse_rollback(
                original_replace, source, target, *args, **kwargs
            )
            shutil.move = lambda source, target, *args, **kwargs: refuse_rollback(
                original_move, source, target, *args, **kwargs
            )
            """
        )

        result = self.run_cli("init", "default", extra_environment=fault)

        self.assert_refused(result)
        report = result.stdout + result.stderr
        self.assertIn(original_skills, report)
        self.assertIn(original_lock, report)
        self.assertIn(staged_set, report)
        self.assertIn("doctor", report.lower())



    def test_augment_local_enable_is_exact_scoped_idempotent_and_reconciles(self):
        self.initialize()
        personal = self.make_set(self.root, "personal")
        skills = personal / "skills"
        alpha = self.write_skill(skills, "alpha", """
            name: alpha
            description: Alpha
        """)
        beta = self.write_skill(skills, "beta", """
            name: beta
            description: Beta
        """)
        project = self.sandbox / "project-augment"
        project.mkdir()

        first = self.run_cli_in_process("augment", "enable", "personal", "-l", cwd=project)
        local = project / ".augment"
        registration = local / ".skillsets" / "personal"
        alpha_link = local / "skills" / "alpha"
        beta_link = local / "skills" / "beta"
        identities = {
            path: path.lstat().st_ino
            for path in (registration, alpha_link, beta_link)
        }
        second = self.run_cli_in_process(
            "augment", "enable", "--local", "personal", cwd=project
        )

        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(
            {path: path.lstat().st_ino for path in identities}, identities
        )
        self.assertFalse((self.home / ".augment").exists())

        gamma = self.write_skill(skills, "gamma", """
            name: gamma
            description: Gamma
        """)
        shutil.rmtree(beta)
        reconciled = self.run_cli_in_process(
            "augment", "enable", "personal", "--local", cwd=project
        )
        global_list = self.run_cli_in_process("augment", "list", "--global", cwd=project)
        local_list = self.run_cli_in_process("augment", "list", "--local", cwd=project)
        combined = self.run_cli_in_process("augment", "list", cwd=project)

        self.assertEqual(reconciled.returncode, 0, reconciled.stderr)
        self.assertEqual(os.readlink(alpha_link), str(alpha))
        self.assertFalse(os.path.lexists(beta_link))
        self.assertEqual(os.readlink(local / "skills" / "gamma"), str(gamma))
        self.assertEqual(global_list.stdout, "")
        self.assertEqual(local_list.stdout, "personal\n")
        self.assertEqual(combined.stdout, "[l] personal\n")

    def test_augment_lists_overlapping_global_and_local_registrations_and_deduplicates_home(self):
        self.initialize()
        source = self.root / "skillsets" / "default" / "skills"
        self.write_skill(source, "alpha", "name: alpha\ndescription: Alpha")
        project = self.sandbox / "augment-overlap"
        project.mkdir()
        self.assertEqual(
            self.run_cli_in_process("augment", "enable", "default").returncode, 0
        )
        self.assertEqual(
            self.run_cli_in_process(
                "augment", "enable", "default", "--local", cwd=project
            ).returncode,
            0,
        )

        combined = self.run_cli_in_process("augment", "list", cwd=project)
        from_home = self.run_cli_in_process("augment", "list", cwd=self.home)

        self.assertEqual(
            combined.stdout, "[g] default\n[l] default\n"
        )
        self.assertEqual(from_home.stdout, "[g] default\n")

    def test_augment_combined_list_deduplicates_aliased_home(self):
        physical_parent = self.sandbox / "augment-list-physical"
        physical_home = physical_parent / "home"
        physical_home.mkdir(parents=True)
        alias_parent = self.sandbox / "augment-list-alias"
        alias_parent.symlink_to(physical_parent, target_is_directory=True)
        alias_home = alias_parent / "home"
        root = self.initialize(home=alias_home)
        source = root / "skillsets" / "default" / "skills"
        self.write_skill(source, "alpha", "name: alpha\ndescription: Alpha")
        enabled = self.run_cli_in_process(
            "augment", "enable", "default", home=alias_home
        )

        listed = self.run_cli_in_process(
            "augment", "list", home=physical_home, cwd=physical_home
        )
        disabled = self.run_cli_in_process("augment", "disable", "default", home=physical_home)
        after_disable = self.run_cli_in_process("augment", "list", home=physical_home)

        self.assertEqual(enabled.returncode, 0, enabled.stderr)
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertEqual(listed.stdout, "[g] default\n")
        self.assertEqual(disabled.returncode, 0, disabled.stderr)
        self.assertEqual(after_disable.stdout, "")

    def test_augment_enable_validates_scope_roots_before_deduplication(self):
        self.initialize()
        source = self.root / "skillsets" / "default" / "skills"
        self.write_skill(
            source, "alpha", "name: alpha\ndescription: Alpha"
        )
        project = self.sandbox / "augment-dangling-scope"
        project.mkdir()
        global_root = self.home / ".augment"
        local_root = project / ".augment"
        global_root.symlink_to(local_root, target_is_directory=True)
        before = self.filesystem_snapshot(self.sandbox)

        result = self.run_cli_in_process(
            "augment",
            "enable",
            "default",
            "--local",
            cwd=project,
        )

        self.assert_refused(result)
        self.assertIn(
            f"container must be a real directory: {global_root}",
            result.stderr,
        )
        self.assertEqual(self.filesystem_snapshot(self.sandbox), before)
        self.assertFalse(local_root.exists())

    def test_augment_enable_refuses_cross_scope_skill_name_collisions(self):
        for index, first_scope in enumerate(("global", "local")):
            with self.subTest(first_scope=first_scope):
                home = self.new_home(f"augment-cross-scope-enable-{index}")
                root = self.make_managed_layout(home)
                (root / ".skillset.lock").touch()
                global_source = root / "skillsets" / "default" / "skills"
                local_source = self.make_set(root, "project") / "skills"
                self.write_skill(
                    global_source,
                    "shared",
                    "name: shared\ndescription: Global",
                )
                self.write_skill(
                    local_source,
                    "shared",
                    "name: shared\ndescription: Local",
                )
                project = self.sandbox / f"augment-cross-scope-project-{index}"
                project.mkdir()
                if first_scope == "global":
                    first = self.run_cli_in_process(
                        "augment",
                        "enable",
                        "default",
                        home=home,
                        cwd=project,
                    )
                    before = self.filesystem_snapshot(home)
                    refused = self.run_cli_in_process(
                        "augment",
                        "enable",
                        "project",
                        "--local",
                        home=home,
                        cwd=project,
                    )
                    self.assertFalse((project / ".augment").exists())
                    self.assertEqual(
                        self.filesystem_snapshot(home), before
                    )
                else:
                    first = self.run_cli_in_process(
                        "augment",
                        "enable",
                        "project",
                        "--local",
                        home=home,
                        cwd=project,
                    )
                    before = self.filesystem_snapshot(project)
                    refused = self.run_cli_in_process(
                        "augment",
                        "enable",
                        "default",
                        home=home,
                        cwd=project,
                    )
                    self.assertFalse((home / ".augment").exists())
                    self.assertEqual(
                        self.filesystem_snapshot(project), before
                    )

                self.assertEqual(first.returncode, 0, first.stderr)
                self.assert_refused(refused)
                self.assertIn(
                    "skill name 'shared' conflicts across global and local scopes",
                    refused.stderr,
                )

    def test_augment_list_rejects_cross_scope_masking(self):
        home = self.new_home("augment-cross-scope-list")
        root = self.make_managed_layout(home)
        (root / ".skillset.lock").touch()
        global_source = root / "skillsets" / "default" / "skills"
        local_source = self.make_set(root, "project") / "skills"
        self.write_skill(
            global_source,
            "shared",
            "name: shared\ndescription: Global",
        )
        self.write_skill(
            local_source,
            "shared",
            "name: shared\ndescription: Local",
        )
        project = self.sandbox / "augment-cross-scope-list-project"
        elsewhere = self.sandbox / "augment-cross-scope-list-elsewhere"
        project.mkdir()
        elsewhere.mkdir()
        local_enabled = self.run_cli_in_process(
            "augment",
            "enable",
            "project",
            "--local",
            home=home,
            cwd=project,
        )
        global_enabled = self.run_cli_in_process(
            "augment",
            "enable",
            "default",
            home=home,
            cwd=elsewhere,
        )

        self.assertEqual(local_enabled.returncode, 0, local_enabled.stderr)
        self.assertEqual(global_enabled.returncode, 0, global_enabled.stderr)
        for arguments in (
            ("augment", "list"),
            ("augment", "list", "--global"),
            ("augment", "list", "--local"),
        ):
            with self.subTest(arguments=arguments):
                listed = self.run_cli_in_process(
                    *arguments,
                    home=home,
                    cwd=project,
                )
                self.assert_refused(listed)
                self.assertEqual(listed.stdout, "")
                self.assertIn(
                    "skill name 'shared' conflicts across global and local scopes",
                    listed.stderr,
                )

    def test_augment_enable_refuses_source_symlinks_and_collisions_before_mutation(self):
        for index, collision_kind in enumerate(("file", "directory", "relative", "absolute")):
            with self.subTest(collision=collision_kind):
                home = self.new_home(f"augment-collision-{index}")
                root = self.make_managed_layout(home)
                (root / ".skillset.lock").touch()
                source = root / "skillsets" / "default" / "skills"
                self.write_skill(source, "alpha", """
                    name: alpha
                    description: Alpha
                """)
                augment_skills = home / ".augment" / "skills"
                augment_skills.mkdir(parents=True)
                collision = augment_skills / "alpha"
                if collision_kind == "file":
                    collision.write_text("keep\n")
                elif collision_kind == "directory":
                    collision.mkdir()
                elif collision_kind == "relative":
                    collision.symlink_to("../somewhere")
                else:
                    collision.symlink_to("/tmp/unrelated")
                before = self.filesystem_snapshot(home)

                result = self.run_cli_in_process("augment", "enable", "default", home=home)

                self.assert_refused(result)
                self.assertEqual(self.filesystem_snapshot(home), before)
                self.assertFalse(
                    os.path.lexists(home / ".augment" / ".skillsets" / "default")
                )

        home = self.new_home("augment-source-symlink")
        root = self.make_managed_layout(home)
        (root / ".skillset.lock").touch()
        source = root / "skillsets" / "default" / "skills"
        (source / "linked").symlink_to(self.sandbox)
        before = self.filesystem_snapshot(home)

        result = self.run_cli_in_process("augment", "enable", "default", home=home)

        self.assert_refused(result)
        self.assertIn("must not be a symlink", result.stderr)
        self.assertEqual(self.filesystem_snapshot(home), before)
        self.assertFalse((home / ".augment").exists())

    def test_augment_enable_ignores_compatible_root_collisions_without_mutation(self):
        self.initialize()
        source = self.root / "skillsets" / "default" / "skills"
        alpha = self.write_skill(source, "alpha", """
            name: alpha
            description: managed alpha
        """)
        project = self.sandbox / "augment-compatible-root-project"
        project.mkdir()
        compatible_roots = (
            self.home / ".claude" / "skills",
            project / ".claude" / "skills",
            project / ".agents" / "skills",
        )
        for root in compatible_roots:
            root.mkdir(parents=True)
            self.write_skill(root, "alpha", """
                name: alpha
                description: compatible alpha
            """)
        immutable_roots = compatible_roots + (self.home / ".agents",)
        before = {
            root: self.filesystem_snapshot(root) for root in immutable_roots
        }

        for scope, arguments, augment in (
            ("global", (), self.home / ".augment"),
            ("local", ("--local",), project / ".augment"),
        ):
            with self.subTest(scope=scope):
                enabled = self.run_cli_in_process(
                    "augment", "enable", "default", *arguments, cwd=project
                )

                self.assertEqual(enabled.returncode, 0, enabled.stderr)
                self.assertEqual(
                    os.readlink(augment / "skills" / "alpha"), str(alpha)
                )
                for root in immutable_roots:
                    self.assertEqual(self.filesystem_snapshot(root), before[root])

                disabled = self.run_cli_in_process(
                    "augment", "disable", "default", *arguments, cwd=project
                )

                self.assertEqual(disabled.returncode, 0, disabled.stderr)
                for root in immutable_roots:
                    self.assertEqual(self.filesystem_snapshot(root), before[root])

    def test_augment_local_enable_refuses_projection_roots_inside_source(self):
        for index, nested in enumerate((False, True)):
            with self.subTest(nested=nested):
                home = self.new_home(f"augment-source-overlap-{index}")
                root = self.make_managed_layout(home)
                (root / ".skillset.lock").touch()
                source = root / "skillsets" / "default" / "skills"
                alpha = self.write_skill(source, "alpha", """
                    name: alpha
                    description: Alpha
                """)
                working_directory = alpha if nested else source
                before = self.filesystem_snapshot(home)

                result = self.run_cli_in_process(
                    "augment",
                    "enable",
                    "default",
                    "--local",
                    home=home,
                    cwd=working_directory,
                )

                self.assert_refused(result)
                self.assertIn(
                    "local projection must not be rooted inside its skill source",
                    result.stderr,
                )
                self.assertEqual(self.filesystem_snapshot(home), before)
                self.assertFalse(
                    os.path.lexists(working_directory / ".augment")
                )

        physical_parent = self.sandbox / "augment-source-physical"
        physical_home = physical_parent / "home"
        physical_home.mkdir(parents=True)
        alias_parent = self.sandbox / "augment-source-alias"
        alias_parent.symlink_to(physical_parent, target_is_directory=True)
        alias_home = alias_parent / "home"
        root = self.make_managed_layout(physical_home)
        (root / ".skillset.lock").touch()
        source = root / "skillsets" / "default" / "skills"
        self.write_skill(
            source,
            "alpha",
            "name: alpha\ndescription: Alpha",
        )
        before = self.filesystem_snapshot(physical_home)

        result = self.run_cli_in_process(
            "augment",
            "enable",
            "default",
            "--local",
            home=alias_home,
            cwd=source,
        )

        self.assert_refused(result)
        self.assertIn(
            "local projection must not be rooted inside its skill source",
            result.stderr,
        )
        self.assertEqual(self.filesystem_snapshot(physical_home), before)
        self.assertFalse(os.path.lexists(source / ".augment"))

    def test_augment_ownership_requires_matching_basename_and_preserves_aliases(self):
        self.initialize()
        source = self.root / "skillsets" / "default" / "skills"
        alpha = self.write_skill(source, "alpha", """
            name: alpha
            description: Alpha
        """)
        enabled = self.run_cli_in_process("augment", "enable", "default")
        self.assertEqual(enabled.returncode, 0, enabled.stderr)
        augment_skills = self.home / ".augment" / "skills"
        alias = augment_skills / "alpha-alias"
        alias.symlink_to(alpha)

        shutil.rmtree(alpha)
        reconciled = self.run_cli_in_process("augment", "enable", "default")
        disabled = self.run_cli_in_process("augment", "disable", "default")

        self.assertEqual(reconciled.returncode, 0, reconciled.stderr)
        self.assertFalse(os.path.lexists(augment_skills / "alpha"))
        self.assertTrue(alias.is_symlink())
        self.assertEqual(disabled.returncode, 0, disabled.stderr)
        self.assertTrue(alias.is_symlink())
        self.assertTrue((self.home / ".augment").is_dir())
        self.assertTrue((self.home / ".augment" / ".skillsets").is_dir())
        self.assertTrue(augment_skills.is_dir())

    def test_augment_enable_adopts_only_exact_canonical_links(self):
        self.initialize()
        source = self.root / "skillsets" / "default" / "skills"
        alpha = self.write_skill(source, "alpha", """
            name: alpha
            description: Alpha
        """)
        augment_skills = self.home / ".augment" / "skills"
        augment_skills.mkdir(parents=True)
        adopted = augment_skills / "alpha"
        adopted.symlink_to(str(alpha) + "///")
        inode = adopted.lstat().st_ino

        enabled = self.run_cli_in_process("augment", "enable", "default")

        self.assertEqual(enabled.returncode, 0, enabled.stderr)
        self.assertEqual(adopted.lstat().st_ino, inode)
        self.assertTrue(
            (self.home / ".augment" / ".skillsets" / "default").is_symlink()
        )

        self.assertEqual(
            self.run_cli_in_process("augment", "disable", "default").returncode, 0
        )
        interior = augment_skills / "alpha"
        interior.symlink_to(str(source) + "/./alpha")
        before = self.filesystem_snapshot(self.home)
        refused = self.run_cli_in_process("augment", "enable", "default")
        self.assert_refused(refused)
        self.assertEqual(self.filesystem_snapshot(self.home), before)

    def test_augment_skillsets_coexist_or_collide_by_direct_skill_name(self):
        self.initialize()
        first = self.make_set(self.root, "first") / "skills"
        second = self.make_set(self.root, "second") / "skills"
        self.write_skill(first, "alpha", "name: alpha\ndescription: Alpha")
        self.write_skill(second, "beta", "name: beta\ndescription: Beta")
        self.assertEqual(
            self.run_cli_in_process("augment", "enable", "first").returncode, 0
        )
        self.assertEqual(
            self.run_cli_in_process("augment", "enable", "second").returncode, 0
        )
        self.assertEqual(
            self.run_cli_in_process("augment", "list").stdout,
            "[g] first\n[g] second\n",
        )

        conflict = self.write_skill(second, "alpha", """
            name: other-alpha
            description: Conflicting directory name
        """)
        before = self.filesystem_snapshot(self.home / ".augment")
        refused = self.run_cli_in_process("augment", "enable", "second")
        self.assert_refused(refused)
        self.assertEqual(
            self.filesystem_snapshot(self.home / ".augment"), before
        )
        self.assertTrue(conflict.is_dir())

    def test_augment_disable_recovers_dangling_links_after_source_removal(self):
        self.initialize()
        personal = self.make_set(self.root, "personal")
        source = personal / "skills"
        self.write_skill(source, "alpha", "name: alpha\ndescription: Alpha")
        self.assertEqual(
            self.run_cli_in_process("augment", "enable", "personal").returncode, 0
        )
        shutil.rmtree(personal)

        disabled = self.run_cli_in_process("augment", "disable", "personal")

        self.assertEqual(disabled.returncode, 0, disabled.stderr)
        self.assertFalse(
            os.path.lexists(self.home / ".augment" / "skills" / "alpha")
        )
        self.assertFalse(
            os.path.lexists(
                self.home / ".augment" / ".skillsets" / "personal"
            )
        )

    def test_augment_first_enable_classifies_directory_creation_interrupts(self):
        for directory_name in (".augment", "skills", ".skillsets"):
            for phase in ("before", "after"):
                with self.subTest(
                    directory=directory_name, phase=phase
                ):
                    suffix = directory_name.replace(".", "dot")
                    home = self.new_home(
                        f"augment-mkdir-{suffix}-{phase}"
                    )
                    root = self.initialize(home=home)
                    source = root / "skillsets" / "default" / "skills"
                    self.write_skill(
                        source,
                        "alpha",
                        "name: alpha\ndescription: Alpha",
                    )
                    augment = home / ".augment"
                    target = (
                        augment
                        if directory_name == ".augment"
                        else augment / directory_name
                    )
                    fault = self.fault_environment(f"""
                        import os
                        original_mkdir = os.mkdir
                        interrupted = False
                        def interrupt_directory_creation(path, *args, **kwargs):
                            global interrupted
                            matches = (
                                os.fspath(path) == {str(augment)!r}
                                if {directory_name == ".augment"!r}
                                else (
                                    os.fspath(path) == {directory_name!r}
                                    and kwargs.get("dir_fd") is not None
                                )
                            )
                            if matches and not interrupted:
                                interrupted = True
                                if {phase == "before"!r}:
                                    raise KeyboardInterrupt()
                                original_mkdir(path, *args, **kwargs)
                                raise KeyboardInterrupt()
                            return original_mkdir(path, *args, **kwargs)
                        os.mkdir = interrupt_directory_creation
                    """)

                    interrupted = self.run_cli(
                        "augment",
                        "enable",
                        "default",
                        home=home,
                        extra_environment=fault,
                    )

                    self.assertEqual(
                        interrupted.returncode, 130, interrupted.stderr
                    )
                    if directory_name == ".augment" and phase == "before":
                        self.assertEqual(
                            interrupted.stderr, "skillset: interrupted\n"
                        )
                        self.assertFalse(os.path.lexists(augment))
                    else:
                        self.assertIn(
                            str(augment / ".skillsets" / "default"),
                            interrupted.stderr,
                        )
                        self.assertIn(str(source), interrupted.stderr)
                        self.assertIn(
                            str(augment / "skills"), interrupted.stderr
                        )
                        self.assertIn(
                            "skillset augment enable default",
                            interrupted.stderr,
                        )
                        self.assertTrue(augment.is_dir())
                    if phase == "after":
                        self.assertTrue(target.is_dir())

                    recovered = self.run_cli(
                        "augment", "enable", "default", home=home
                    )
                    self.assertEqual(
                        recovered.returncode, 0, recovered.stderr
                    )
                    self.assertTrue(
                        (augment / "skills" / "alpha").is_symlink()
                    )

    def test_augment_interrupted_registration_creation_reports_and_recovers(self):
        self.initialize()
        source = self.root / "skillsets" / "default" / "skills"
        self.write_skill(source, "alpha", "name: alpha\ndescription: Alpha")
        target = str(source)
        fault = self.fault_environment(f"""
            import os
            original_symlink = os.symlink
            def interrupt_after_registration(target, name, *args, **kwargs):
                result = original_symlink(target, name, *args, **kwargs)
                if target == {target!r} and name == "default":
                    raise KeyboardInterrupt()
                return result
            os.symlink = interrupt_after_registration
        """)

        interrupted = self.run_cli(
            "augment", "enable", "default", extra_environment=fault
        )

        registration = self.home / ".augment" / ".skillsets" / "default"
        projected = self.home / ".augment" / "skills" / "alpha"
        self.assertEqual(interrupted.returncode, 130, interrupted.stderr)
        self.assertIn("link was created", interrupted.stderr)
        self.assertIn("skillset augment enable default", interrupted.stderr)
        self.assertTrue(registration.is_symlink())
        self.assertFalse(os.path.lexists(projected))

        recovered = self.run_cli("augment", "enable", "default")
        self.assertEqual(recovered.returncode, 0, recovered.stderr)
        self.assertTrue(projected.is_symlink())

    def test_augment_interrupted_scope_repair_reports_and_recovers(self):
        self.initialize()
        source = self.root / "skillsets" / "default" / "skills"
        self.write_skill(source, "alpha", "name: alpha\ndescription: Alpha")
        self.assertEqual(
            self.run_cli("augment", "enable", "default").returncode, 0
        )
        augment = self.home / ".augment"
        registration = augment / ".skillsets" / "default"
        projection = augment / "skills"
        shutil.rmtree(projection)
        fault = self.fault_environment("""
            import os
            original_mkdir = os.mkdir
            def interrupt_after_scope_repair(path, *args, **kwargs):
                result = original_mkdir(path, *args, **kwargs)
                if path == "skills" and kwargs.get("dir_fd") is not None:
                    raise KeyboardInterrupt()
                return result
            os.mkdir = interrupt_after_scope_repair
        """)

        interrupted = self.run_cli(
            "augment", "enable", "default", extra_environment=fault
        )

        self.assertEqual(interrupted.returncode, 130, interrupted.stderr)
        self.assertIn(str(registration), interrupted.stderr)
        self.assertIn(str(source), interrupted.stderr)
        self.assertIn(str(projection), interrupted.stderr)
        self.assertIn("skillset augment enable default", interrupted.stderr)
        self.assertTrue(registration.is_symlink())
        self.assertTrue(projection.is_dir())
        self.assertFalse(os.path.lexists(projection / "alpha"))

        recovered = self.run_cli("augment", "enable", "default")
        self.assertEqual(recovered.returncode, 0, recovered.stderr)
        self.assertTrue((projection / "alpha").is_symlink())

    def test_augment_interrupted_after_registration_reports_recovery_paths(self):
        self.initialize()
        source = self.root / "skillsets" / "default" / "skills"
        self.write_skill(source, "alpha", "name: alpha\ndescription: Alpha")
        fault = self.fault_environment("""
            import os
            original_symlink = os.symlink
            def interrupt_after_projection_creation(target, name, *args, **kwargs):
                result = original_symlink(target, name, *args, **kwargs)
                if name == "alpha" and kwargs.get("dir_fd") is not None:
                    raise KeyboardInterrupt()
                return result
            os.symlink = interrupt_after_projection_creation
        """)

        interrupted = self.run_cli(
            "augment", "enable", "default", extra_environment=fault
        )

        registration = self.home / ".augment" / ".skillsets" / "default"
        projection = self.home / ".augment" / "skills"
        self.assertEqual(interrupted.returncode, 130, interrupted.stderr)
        self.assertIn(str(registration), interrupted.stderr)
        self.assertIn(str(source), interrupted.stderr)
        self.assertIn(str(projection), interrupted.stderr)
        self.assertIn("skillset augment enable default", interrupted.stderr)
        self.assertTrue(registration.is_symlink())
        self.assertTrue((projection / "alpha").is_symlink())

        recovered = self.run_cli("augment", "enable", "default")
        self.assertEqual(recovered.returncode, 0, recovered.stderr)
        self.assertTrue((projection / "alpha").is_symlink())

    def test_augment_interrupted_projected_unlink_reports_and_recovers(self):
        self.initialize()
        source = self.root / "skillsets" / "default" / "skills"
        self.write_skill(source, "alpha", "name: alpha\ndescription: Alpha")
        self.assertEqual(
            self.run_cli("augment", "enable", "default").returncode, 0
        )
        fault = self.fault_environment("""
            import os
            original_unlink = os.unlink
            def interrupt_after_projected_unlink(name, *args, **kwargs):
                result = original_unlink(name, *args, **kwargs)
                if name == "alpha" and kwargs.get("dir_fd") is not None:
                    raise KeyboardInterrupt()
                return result
            os.unlink = interrupt_after_projected_unlink
        """)

        interrupted = self.run_cli(
            "augment", "disable", "default", extra_environment=fault
        )

        registration = self.home / ".augment" / ".skillsets" / "default"
        projected = self.home / ".augment" / "skills" / "alpha"
        self.assertEqual(interrupted.returncode, 130, interrupted.stderr)
        self.assertIn("link was removed", interrupted.stderr)
        self.assertIn("skillset augment disable default", interrupted.stderr)
        self.assertFalse(os.path.lexists(projected))
        self.assertTrue(registration.is_symlink())

        recovered = self.run_cli("augment", "disable", "default")
        self.assertEqual(recovered.returncode, 0, recovered.stderr)
        self.assertFalse(os.path.lexists(registration))

    def test_augment_disable_preserves_state_when_projected_unlink_fails(self):
        self.initialize()
        source = self.root / "skillsets" / "default" / "skills"
        self.write_skill(source, "alpha", "name: alpha\ndescription: Alpha")
        self.assertEqual(
            self.run_cli("augment", "enable", "default").returncode, 0
        )
        registration = self.home / ".augment" / ".skillsets" / "default"
        projected = self.home / ".augment" / "skills" / "alpha"
        before = self.filesystem_snapshot(self.home)
        fault = self.fault_environment("""
            import os
            original_unlink = os.unlink
            def refuse_projected_unlink(name, *args, **kwargs):
                if name == "alpha" and kwargs.get("dir_fd") is not None:
                    raise PermissionError(13, "Permission denied", name)
                return original_unlink(name, *args, **kwargs)
            os.unlink = refuse_projected_unlink
        """)

        failed = self.run_cli(
            "augment", "disable", "default", extra_environment=fault
        )

        self.assert_refused(failed)
        self.assertIn("could not remove Auggie link", failed.stderr)
        self.assertEqual(self.filesystem_snapshot(self.home), before)

        recovered = self.run_cli("augment", "disable", "default")
        self.assertEqual(recovered.returncode, 0, recovered.stderr)
        self.assertFalse(os.path.lexists(projected))
        self.assertFalse(os.path.lexists(registration))

    def test_augment_disable_interrupt_between_unlinks_reports_recovery(self):
        self.initialize()
        source = self.root / "skillsets" / "default" / "skills"
        self.write_skill(source, "alpha", "name: alpha\ndescription: Alpha")
        self.write_skill(source, "beta", "name: beta\ndescription: Beta")
        self.assertEqual(
            self.run_cli("augment", "enable", "default").returncode, 0
        )
        projected = self.home / ".augment" / "skills"
        fault = self.fault_environment(f"""
            import os
            original_stat = os.stat
            interrupted = False
            def interrupt_before_second_unlink(path, *args, **kwargs):
                global interrupted
                if (
                    path == "beta"
                    and kwargs.get("dir_fd") is not None
                    and kwargs.get("follow_symlinks") is False
                    and not interrupted
                    and not os.path.lexists({str(projected / "alpha")!r})
                ):
                    interrupted = True
                    raise KeyboardInterrupt()
                return original_stat(path, *args, **kwargs)
            os.stat = interrupt_before_second_unlink
        """)

        interrupted = self.run_cli(
            "augment", "disable", "default", extra_environment=fault
        )

        registration = self.home / ".augment" / ".skillsets" / "default"
        self.assertEqual(interrupted.returncode, 130, interrupted.stderr)
        self.assertIn(
            "registration and projection may be incomplete",
            interrupted.stderr,
        )
        self.assertIn("skillset augment disable default", interrupted.stderr)
        self.assertFalse(os.path.lexists(projected / "alpha"))
        self.assertTrue((projected / "beta").is_symlink())
        self.assertTrue(registration.is_symlink())

        recovered = self.run_cli("augment", "disable", "default")
        self.assertEqual(recovered.returncode, 0, recovered.stderr)
        self.assertFalse(os.path.lexists(projected / "beta"))
        self.assertFalse(os.path.lexists(registration))

    def test_augment_projection_inspection_errors_never_hide_owned_links(self):
        self.initialize()
        source = self.root / "skillsets" / "default" / "skills"
        self.write_skill(source, "alpha", "name: alpha\ndescription: Alpha")
        self.assertEqual(
            self.run_cli("augment", "enable", "default").returncode, 0
        )
        before = self.filesystem_snapshot(self.home)
        faults = (
            """
            import os
            original_stat = os.stat
            def refuse_projected_stat(path, *args, **kwargs):
                if (
                    path == "alpha"
                    and kwargs.get("dir_fd") is not None
                    and kwargs.get("follow_symlinks") is False
                ):
                    raise PermissionError(13, "Permission denied", path)
                return original_stat(path, *args, **kwargs)
            os.stat = refuse_projected_stat
            """,
            """
            import os
            original_readlink = os.readlink
            def refuse_projected_readlink(path, *args, **kwargs):
                if path == "alpha" and kwargs.get("dir_fd") is not None:
                    raise PermissionError(13, "Permission denied", path)
                return original_readlink(path, *args, **kwargs)
            os.readlink = refuse_projected_readlink
            """,
        )
        for index, source_fault in enumerate(faults):
            with self.subTest(inspection=index):
                fault = self.fault_environment(source_fault)
                result = self.run_cli(
                    "augment", "disable", "default", extra_environment=fault
                )
                self.assert_refused(result)
                self.assertIn(
                    "could not inspect Auggie entry 'alpha'",
                    result.stderr,
                )
                self.assertEqual(self.filesystem_snapshot(self.home), before)

        readlink_fault = self.fault_environment(faults[1])
        for arguments in (
            ("augment", "enable", "default"),
            ("augment", "list"),
        ):
            with self.subTest(command=arguments[1]):
                result = self.run_cli(
                    *arguments, extra_environment=readlink_fault
                )
                self.assert_refused(result)
                self.assertIn(
                    "could not inspect Auggie entry 'alpha'",
                    result.stderr,
                )
                self.assertEqual(self.filesystem_snapshot(self.home), before)

    def test_augment_disable_recovers_after_registration_unlink(self):
        self.initialize()
        source = self.root / "skillsets" / "default" / "skills"
        self.write_skill(source, "alpha", "name: alpha\ndescription: Alpha")
        registration = self.home / ".augment" / ".skillsets" / "default"
        projected = self.home / ".augment" / "skills" / "alpha"

        self.assertEqual(
            self.run_cli("augment", "enable", "default").returncode, 0
        )
        interrupt = self.fault_environment("""
            import os
            original_unlink = os.unlink
            unlinks = 0
            def interrupt_after_registration_unlink(name, *args, **kwargs):
                global unlinks
                result = original_unlink(name, *args, **kwargs)
                if name in ("alpha", "default") and kwargs.get("dir_fd") is not None:
                    unlinks += 1
                    if unlinks == 2:
                        raise KeyboardInterrupt()
                return result
            os.unlink = interrupt_after_registration_unlink
        """)
        interrupted = self.run_cli(
            "augment", "disable", "default", extra_environment=interrupt
        )

        self.assertEqual(interrupted.returncode, 130, interrupted.stderr)
        self.assertIn("link was removed", interrupted.stderr)
        self.assertIn("skillset augment disable default", interrupted.stderr)
        self.assertFalse(os.path.lexists(projected))
        self.assertFalse(os.path.lexists(registration))
        recovered = self.run_cli("augment", "disable", "default")
        self.assertEqual(recovered.returncode, 0, recovered.stderr)

        self.assertEqual(
            self.run_cli("augment", "enable", "default").returncode, 0
        )
        verification_failure = self.fault_environment("""
            import os
            original_listdir = os.listdir
            projection_checks = 0
            def fail_final_projection_check(path):
                global projection_checks
                if isinstance(path, int):
                    projection_checks += 1
                    if projection_checks == 2:
                        raise OSError(5, "Input/output error")
                return original_listdir(path)
            os.listdir = fail_final_projection_check
        """)
        failed = self.run_cli(
            "augment",
            "disable",
            "default",
            extra_environment=verification_failure,
        )

        self.assert_refused(failed)
        self.assertIn("skillset augment disable default", failed.stderr)
        self.assertFalse(os.path.lexists(projected))
        self.assertFalse(os.path.lexists(registration))
        recovered = self.run_cli("augment", "disable", "default")
        self.assertEqual(recovered.returncode, 0, recovered.stderr)

    def test_augment_list_reports_recognized_broken_registrations_without_mutation(self):
        self.initialize()
        registrations = self.home / ".augment" / ".skillsets"
        registrations.mkdir(parents=True)
        (registrations / "default").symlink_to("/tmp/noncanonical")
        (registrations / "Not-Ours").write_text("ignored\n")
        before = self.filesystem_snapshot(self.home)

        result = self.run_cli_in_process("augment", "list")

        self.assert_refused(result)
        self.assertIn("noncanonical Auggie registration", result.stderr)
        self.assertIn(str(registrations / "default"), result.stderr)
        self.assertEqual(self.filesystem_snapshot(self.home), before)

    def test_augment_list_ignores_an_unmanaged_skills_symlink_without_registrations(self):
        self.initialize()
        augment = self.home / ".augment"
        augment.mkdir()
        skills = augment / "skills"
        skills.symlink_to(self.root / "skills", target_is_directory=True)
        before = self.filesystem_snapshot(self.home)

        result = self.run_cli_in_process("augment", "list")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(self.filesystem_snapshot(self.home), before)

    def test_augment_global_registration_and_malformed_containers_block_lifecycle(self):
        self.initialize()
        self.make_set(self.root, "personal")
        self.assertEqual(
            self.run_cli_in_process("augment", "enable", "personal").returncode, 0
        )
        before = self.filesystem_snapshot(self.home)
        for arguments in (
            ("rename", "personal", "renamed"),
            ("remove", "personal", "--yes"),
        ):
            result = self.run_cli_in_process(*arguments)
            self.assert_refused(result)
            self.assertIn("Auggie-enabled", result.stderr)
            self.assertEqual(self.filesystem_snapshot(self.home), before)

        self.assertEqual(
            self.run_cli_in_process("augment", "disable", "personal").returncode, 0
        )
        shutil.rmtree(self.home / ".augment")
        (self.home / ".augment").symlink_to(self.sandbox)
        before = self.filesystem_snapshot(self.home)
        blocked = self.run_cli_in_process("rename", "personal", "renamed")
        self.assert_refused(blocked)
        self.assertIn("cannot be verified", blocked.stderr)
        self.assertEqual(self.filesystem_snapshot(self.home), before)

    def test_orphaned_augment_projections_block_lifecycle(self):
        for index, (arguments, missing_container) in enumerate(
            (
                (("rename", "personal", "renamed"), False),
                (("remove", "personal", "--yes"), False),
                (("rename", "personal", "renamed"), True),
                (("remove", "personal", "--yes"), True),
            )
        ):
            with self.subTest(
                command=arguments[0], missing_container=missing_container
            ):
                home = self.new_home(f"orphaned-augment-projection-{index}")
                root = self.initialize(home=home)
                source = self.make_set(root, "personal")
                self.write_skill(
                    source / "skills",
                    "alpha",
                    "name: alpha\ndescription: alpha",
                )
                enabled = self.run_cli_in_process(
                    "augment", "enable", "personal", home=home
                )
                self.assertEqual(enabled.returncode, 0, enabled.stderr)
                registration = home / ".augment" / ".skillsets" / "personal"
                projection = home / ".augment" / "skills" / "alpha"
                registration.unlink()
                if missing_container:
                    registration.parent.rmdir()
                before = self.filesystem_snapshot(home)

                result = self.run_cli_in_process(*arguments, home=home)

                self.assert_refused(result)
                self.assertIn("incomplete Auggie projection", result.stderr)
                self.assertEqual(self.filesystem_snapshot(home), before)
                self.assertTrue(projection.is_symlink())
                self.assertTrue((source / "skills").is_dir())

    def test_unowned_augment_entries_do_not_block_lifecycle(self):
        for index, arguments in enumerate(
            (
                ("rename", "personal", "renamed"),
                ("remove", "personal", "--yes"),
            )
        ):
            with self.subTest(command=arguments[0]):
                home = self.new_home(f"unowned-augment-entry-{index}")
                root = self.initialize(home=home)
                self.make_set(root, "personal")
                external = home / "external-skill"
                self.write_skill(
                    external, "", "name: external\ndescription: external"
                )
                skills = home / ".augment" / "skills"
                skills.mkdir(parents=True)
                unrelated = skills / "unrelated"
                unrelated.symlink_to(external, target_is_directory=True)
                before_external = self.filesystem_snapshot(external)

                result = self.run_cli_in_process(*arguments, home=home)

                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(unrelated.is_symlink())
                self.assertEqual(os.readlink(unrelated), str(external))
                self.assertEqual(self.filesystem_snapshot(external), before_external)
                if arguments[0] == "rename":
                    self.assertFalse((root / "skillsets" / "personal").exists())
                    self.assertTrue((root / "skillsets" / "renamed").is_dir())
                else:
                    self.assertFalse((root / "skillsets" / "personal").exists())

    def test_malformed_augment_registration_containers_block_lifecycle(self):
        for index, kind in enumerate(("regular-file", "symlink")):
            with self.subTest(kind=kind):
                home = self.new_home(f"augment-malformed-container-{index}")
                root = self.make_managed_layout(home)
                (root / ".skillset.lock").touch()
                self.make_set(root, "personal")
                augment = home / ".augment"
                augment.mkdir()
                registrations = augment / ".skillsets"
                if kind == "regular-file":
                    registrations.write_text("not a directory\n")
                else:
                    registrations.symlink_to(self.sandbox)
                before = self.filesystem_snapshot(home)

                for arguments in (
                    ("rename", "personal", "renamed"),
                    ("remove", "personal", "--yes"),
                ):
                    result = self.run_cli_in_process(*arguments, home=home)

                    self.assert_refused(result)
                    self.assertIn(
                        f"cannot be verified at {registrations}", result.stderr
                    )
                    self.assertIn(
                        "repair the Auggie container first", result.stderr
                    )
                    self.assertEqual(self.filesystem_snapshot(home), before)

    def test_malformed_exact_name_augment_registrations_require_repair(self):
        self.initialize()
        registrations = self.home / ".augment" / ".skillsets"
        registrations.mkdir(parents=True)
        cases = {
            "regular-file": lambda path: path.write_text("not a link\n"),
            "directory": lambda path: path.mkdir(),
            "wrong-target-link": lambda path: path.symlink_to("/tmp/noncanonical"),
        }

        for name, create_registration in cases.items():
            with self.subTest(kind=name):
                self.make_set(self.root, name)
                registration = registrations / name
                create_registration(registration)
                before = self.filesystem_snapshot(self.home)

                for arguments in (
                    ("rename", name, f"{name}-renamed"),
                    ("remove", name, "--yes"),
                ):
                    result = self.run_cli_in_process(*arguments)
                    self.assert_refused(result)
                    self.assertIn(
                        f"cannot be verified at {registration}",
                        result.stderr,
                    )
                    self.assertIn(
                        "repair the Auggie registration first",
                        result.stderr,
                    )
                    self.assertNotIn("disable it first", result.stderr)
                    self.assertEqual(
                        self.filesystem_snapshot(self.home), before
                    )

    def test_malformed_augment_registration_reports_codex_blocker(self):
        self.initialize()
        self.make_set(self.root, "personal")
        self.assertEqual(
            self.run_cli_in_process("codex", "enable", "personal").returncode, 0
        )
        registration = self.home / ".augment" / ".skillsets" / "personal"
        registration.parent.mkdir(parents=True)
        registration.write_text("not a link\n")
        before = self.filesystem_snapshot(self.home)

        for arguments in (
            ("rename", "personal", "renamed"),
            ("remove", "personal", "--yes"),
        ):
            result = self.run_cli_in_process(*arguments)
            self.assert_refused(result)
            self.assertIn("Codex is enabled", result.stderr)
            self.assertIn(
                "Auggie registration state cannot be verified", result.stderr
            )
            self.assertIn(
                "Disable Codex and repair the Auggie registration first",
                result.stderr,
            )
            self.assertNotIn("if needed", result.stderr)
            self.assertEqual(self.filesystem_snapshot(self.home), before)

    def test_inaccessible_augment_registration_containers_block_lifecycle(self):
        self.initialize()
        self.make_set(self.root, "personal")
        self.assertEqual(
            self.run_cli_in_process("augment", "enable", "personal").returncode, 0
        )
        augment = self.home / ".augment"
        registrations = augment / ".skillsets"
        registration = registrations / "personal"
        before = self.filesystem_snapshot(self.home)

        for inaccessible, blocker in (
            (registrations, augment),
            (registration, registrations),
        ):
            with self.subTest(inaccessible=inaccessible):
                fault = self.fault_environment(f"""
                    import errno
                    import os
                    original_open = os.open
                    original_stat = os.stat
                    registrations = {str(registrations)!r}
                    registration = {str(registration)!r}
                    def refuse_open(path, *args, **kwargs):
                        if (
                            os.fspath(path) == ".skillsets"
                            and kwargs.get("dir_fd") is not None
                            and registrations == {str(inaccessible)!r}
                        ):
                            raise PermissionError(
                                errno.EACCES, os.strerror(errno.EACCES), path
                            )
                        return original_open(path, *args, **kwargs)
                    def refuse_stat(path, *args, **kwargs):
                        if (
                            os.fspath(path) == "personal"
                            and kwargs.get("dir_fd") is not None
                            and registration == {str(inaccessible)!r}
                        ):
                            raise PermissionError(
                                errno.EACCES, os.strerror(errno.EACCES), path
                            )
                        return original_stat(path, *args, **kwargs)
                    os.open = refuse_open
                    os.stat = refuse_stat
                """)
                for arguments in (
                    ("rename", "personal", "renamed"),
                    ("remove", "personal", "--yes"),
                ):
                    result = self.run_cli(
                        *arguments, extra_environment=fault
                    )
                    self.assert_refused(result)
                    self.assertIn(
                        f"cannot be verified at {blocker}", result.stderr
                    )
                    self.assertEqual(
                        self.filesystem_snapshot(self.home), before
                    )

    def test_augment_skills_list_renders_plain_table_with_concise_sources_without_mutation(
        self,
    ):
        project = self.sandbox / "workspace-table-project"
        project.mkdir()
        global_skills = self.home / ".augment" / "skills"
        local_skills = project / ".agents" / "skills"
        global_skills.mkdir(parents=True)
        local_skills.mkdir(parents=True)
        self.write_skill(
            global_skills, "global", "name: global\ndescription: global"
        )
        self.write_skill(
            local_skills, "local", "name: local\ndescription: local"
        )
        global_directory = "~/.augment/skills/global"
        local_directory = str(local_skills / "local")
        rows = (
            ("local", "./.agents", local_directory),
            ("global", "~/.augment", global_directory),
        )
        widths = tuple(
            max(len(header), *(len(row[index]) for row in rows))
            for index, header in enumerate(("SKILL", "SOURCE", "DIRECTORY"))
        )
        header_line = " | ".join(
            header.ljust(width)
            for header, width in zip(("SKILL", "SOURCE", "DIRECTORY"), widths)
        )
        separator_line = "".join(
            "|" if character == "|" else "-" for character in header_line
        )
        expected = "".join(
            (
                header_line + "\n",
                separator_line + "\n",
                *(
                    " | ".join(
                        value.ljust(width)
                        for value, width in zip(row[:2], widths[:2])
                    )
                    + " | "
                    + row[2]
                    + "\n"
                    for row in rows
                ),
            )
        )
        before_home = self.filesystem_snapshot(self.home)
        before_project = self.filesystem_snapshot(project)

        result = self.run_cli("augment", "skills", "list", cwd=project)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual(result.stdout, expected)
        header, separator, *_rows = result.stdout.splitlines()
        self.assertEqual(
            [index for index, character in enumerate(header) if character == "|"],
            [index for index, character in enumerate(separator) if character == "|"],
        )
        self.assertNotIn("\x1b", result.stdout)
        self.assertEqual(self.filesystem_snapshot(self.home), before_home)
        self.assertEqual(self.filesystem_snapshot(project), before_project)

    def test_augment_skills_list_tty_styles_table_and_honors_color_opt_outs(self):
        project = self.sandbox / "workspace-tty-table-project"
        project.mkdir()
        global_skills = self.home / ".augment" / "skills"
        local_skills = project / ".agents" / "skills"
        global_skills.mkdir(parents=True)
        local_skills.mkdir(parents=True)
        self.write_skill(
            global_skills, "global", "name: global\ndescription: global"
        )
        self.write_skill(
            local_skills, "local", "name: local\ndescription: local"
        )
        plain = self.run_cli_in_process("augment", "skills", "list", cwd=project)
        colored = self.run_cli_tty("augment", "skills", "list", cwd=project)

        self.assertEqual(plain.returncode, 0, plain.stderr)
        self.assertEqual(colored.returncode, 0, colored.stderr)
        self.assertIn("\x1b[1mSKILL\x1b[0m", colored.stdout)
        self.assertIn("\x1b[1mSOURCE\x1b[0m", colored.stdout)
        self.assertIn("\x1b[1mDIRECTORY\x1b[0m", colored.stdout)
        self.assertIn("\x1b[2m|\x1b[0m", colored.stdout)
        self.assertRegex(colored.stdout, r"\x1b\[2m-+\|-+\|-+\x1b\[0m")
        self.assertIn("\x1b[36mglobal\x1b[0m", colored.stdout)
        self.assertIn("\x1b[36m~/.augment\x1b[0m", colored.stdout)
        self.assertIn("\x1b[36mlocal\x1b[0m", colored.stdout)
        self.assertIn("\x1b[32m./.agents\x1b[0m", colored.stdout)

        for extra_environment in ({"NO_COLOR": "1"}, {"TERM": "dumb"}):
            with self.subTest(environment=extra_environment):
                opted_out = self.run_cli_tty(
                    "augment",
                    "skills",
                    "list",
                    cwd=project,
                    extra_environment=extra_environment,
                )

                self.assertEqual(opted_out.returncode, 0, opted_out.stderr)
                self.assertEqual(opted_out.stdout, plain.stdout)
                self.assertNotIn("\x1b", opted_out.stdout)

    def test_augment_skills_list_verbose_keeps_blocks_and_styles_first_lines(self):
        project = self.sandbox / "workspace-verbose-project"
        project.mkdir()
        global_skills = self.home / ".augment" / "skills"
        local_skills = project / ".agents" / "skills"
        global_skills.mkdir(parents=True)
        local_skills.mkdir(parents=True)
        self.write_skill(
            global_skills, "global", "name: global\ndescription: global"
        )
        self.write_skill(
            local_skills, "local", "name: local\ndescription: local"
        )
        local_directory = local_skills / "local"
        expected = "\n".join(
            (
                f"local [./.agents] {local_directory}",
                f"  resolved directory: {local_directory}",
                f"  resolved SKILL.md: {local_directory / 'SKILL.md'}",
                "global [~/.augment] ~/.augment/skills/global",
                f"  resolved directory: {global_skills / 'global'}",
                f"  resolved SKILL.md: {global_skills / 'global' / 'SKILL.md'}",
                "",
            )
        )
        before_home = self.filesystem_snapshot(self.home)
        before_project = self.filesystem_snapshot(project)

        plain = self.run_cli_in_process("augment", "skills", "list", "--verbose", cwd=project)
        colored = self.run_cli_tty(
            "augment", "skills", "list", "--verbose", cwd=project
        )

        self.assertEqual(plain.returncode, 0, plain.stderr)
        self.assertEqual(plain.stdout, expected)
        self.assertNotIn("SKILL | SOURCE | DIRECTORY", plain.stdout)
        self.assertNotIn("|", plain.stdout)
        self.assertNotIn("\x1b", plain.stdout)
        self.assertEqual(colored.returncode, 0, colored.stderr)
        self.assertNotIn("SKILL | SOURCE | DIRECTORY", colored.stdout)
        self.assertIn(
            "\x1b[36mglobal\x1b[0m \x1b[36m[~/.augment]\x1b[0m",
            colored.stdout,
        )
        self.assertIn(
            "\x1b[36mlocal\x1b[0m \x1b[32m[./.agents]\x1b[0m",
            colored.stdout,
        )
        self.assertIn(
            f"  resolved directory: {global_skills / 'global'}", colored.stdout
        )
        self.assertIn(
            f"  resolved SKILL.md: {global_skills / 'global' / 'SKILL.md'}",
            colored.stdout,
        )
        self.assertIn(f"  resolved directory: {local_directory}", colored.stdout)
        self.assertIn(f"  resolved SKILL.md: {local_directory / 'SKILL.md'}", colored.stdout)

        for extra_environment in ({"NO_COLOR": "1"}, {"TERM": "dumb"}):
            with self.subTest(environment=extra_environment):
                opted_out = self.run_cli_tty(
                    "augment",
                    "skills",
                    "list",
                    "--verbose",
                    cwd=project,
                    extra_environment=extra_environment,
                )

                self.assertEqual(opted_out.returncode, 0, opted_out.stderr)
                self.assertEqual(opted_out.stdout, plain.stdout)
                self.assertNotIn("\x1b", opted_out.stdout)

        self.assertEqual(self.filesystem_snapshot(self.home), before_home)
        self.assertEqual(self.filesystem_snapshot(project), before_project)

    def test_augment_skills_list_tty_caps_only_separator_at_terminal_width(self):
        project = self.sandbox / "workspace-narrow-tty-table-project"
        project.mkdir()
        global_skills = self.home / ".augment" / "skills"
        local_skills = project / ".agents" / "skills"
        global_skills.mkdir(parents=True)
        local_skills.mkdir(parents=True)
        global_name = "global-complete"
        local_name = "local-complete"
        self.write_skill(
            global_skills, global_name, "name: global\ndescription: global"
        )
        self.write_skill(local_skills, local_name, "name: local\ndescription: local")
        global_directory = f"~/.augment/skills/{global_name}"
        local_directory = str(local_skills / local_name)
        divider = "\x1b[2m|\x1b[0m"
        before_home = self.filesystem_snapshot(self.home)
        before_project = self.filesystem_snapshot(project)

        colored = self.run_cli_tty(
            "augment", "skills", "list", cwd=project, terminal_columns=20
        )

        self.assertEqual(colored.returncode, 0, colored.stderr)
        lines = colored.stdout.splitlines()
        self.assertIn("\x1b[1mSKILL\x1b[0m", lines[0])
        self.assertIn("\x1b[1mSOURCE\x1b[0m", lines[0])
        self.assertIn("\x1b[1mDIRECTORY\x1b[0m", lines[0])
        self.assertEqual(lines[0].count(divider), 2)
        self.assertEqual(lines[1], "\x1b[2m----------------|---\x1b[0m")
        self.assertEqual(
            lines[2:],
            [
                f"\x1b[36m{local_name}\x1b[0m  {divider} "
                f"\x1b[32m./.agents\x1b[0m  {divider} {local_directory}",
                f"\x1b[36m{global_name}\x1b[0m {divider} "
                f"\x1b[36m~/.augment\x1b[0m {divider} {global_directory}",
            ],
        )
        self.assertEqual(self.filesystem_snapshot(self.home), before_home)
        self.assertEqual(self.filesystem_snapshot(project), before_project)

    def test_augment_skills_list_gives_each_higher_root_precedence_over_every_lower_root(
        self,
    ):
        for winner_index in range(6):
            with self.subTest(winner_index=winner_index):
                home = self.new_home(f"augment-precedence-home-{winner_index}")
                managed_root = self.make_managed_layout(home)
                (managed_root / ".skillset.lock").touch()
                project = self.sandbox / f"augment-precedence-project-{winner_index}"
                project.mkdir()
                roots = (
                    ("User/.augment", home / ".augment" / "skills"),
                    ("Workspace/.augment", project / ".augment" / "skills"),
                    ("User/.claude", home / ".claude" / "skills"),
                    ("Workspace/.claude", project / ".claude" / "skills"),
                    ("User/.agents", home / ".agents" / "skills"),
                    ("Workspace/.agents", project / ".agents" / "skills"),
                )
                for _label, root in roots[winner_index:]:
                    root.mkdir(parents=True, exist_ok=True)
                    self.write_skill(
                        root,
                        "shared",
                        "name: shared\ndescription: precedence candidate",
                    )
                before_home = self.filesystem_snapshot(home)
                before_project = self.filesystem_snapshot(project)

                result = self.run_cli_in_process(
                    "augment", "skills", "list", home=home, cwd=project
                )

                winner_label, winner_root = roots[winner_index]
                winner_directory = (winner_root / "shared").resolve()
                if winner_label.startswith("User/"):
                    winner_directory = Path("~") / winner_directory.relative_to(home)
                source = (
                    f"~/{winner_label.removeprefix('User/')}"
                    if winner_label.startswith("User/")
                    else f"./{winner_label.removeprefix('Workspace/')}"
                )
                source_width = max(len("SOURCE"), len(source))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(result.stdout.startswith("SKILL"))
                self.assertIn("SOURCE", result.stdout.splitlines()[0])
                self.assertIn("DIRECTORY", result.stdout.splitlines()[0])
                rows = result.stdout.splitlines()[2:]
                self.assertEqual(
                    rows,
                    [f"shared | {source.ljust(source_width)} | {winner_directory}"],
                )
                for lower_label, lower_root in roots[winner_index + 1 :]:
                    lower_directory = (lower_root / "shared").resolve()
                    if lower_label.startswith("User/"):
                        lower_directory = Path("~") / lower_directory.relative_to(home)
                    self.assertNotIn(str(lower_directory), result.stdout)
                self.assertEqual(self.filesystem_snapshot(home), before_home)
                self.assertEqual(
                    self.filesystem_snapshot(project), before_project
                )

    def test_augment_skills_list_displays_resolved_directories_and_abbreviates_home(
        self,
    ):
        self.initialize("personal")
        project = self.sandbox / "augment-discovery-resolved-paths-project"
        project.mkdir()
        global_skills = self.home / ".augment" / "skills"
        global_skills.mkdir(parents=True)
        managed = self.write_skill(
            self.root / "skillsets" / "personal" / "skills",
            "managed",
            "name: managed\ndescription: managed",
        )
        (global_skills / "managed").symlink_to(managed, target_is_directory=True)
        self.write_skill(
            global_skills, "direct", "name: direct\ndescription: direct"
        )
        external = self.sandbox / "augment-discovery-external-skill"
        self.write_skill(external, "", "name: external\ndescription: external")
        (global_skills / "external").symlink_to(external, target_is_directory=True)
        before_home = self.filesystem_snapshot(self.home)
        before_project = self.filesystem_snapshot(project)
        before_external = self.filesystem_snapshot(external)

        result = self.run_cli_in_process("augment", "skills", "list", cwd=project)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(result.stdout.startswith("SKILL"))
        self.assertIn("SOURCE", result.stdout.splitlines()[0])
        self.assertIn("DIRECTORY", result.stdout.splitlines()[0])
        self.assertIn("external", result.stdout)
        self.assertIn(str(external), result.stdout)
        self.assertIn("managed", result.stdout)
        self.assertIn("~/.agents/skillsets/personal/skills/managed", result.stdout)
        self.assertIn("direct", result.stdout)
        self.assertIn("~/.augment/skills/direct", result.stdout)
        self.assertEqual(result.stdout.count("~/.augment"), 4)
        self.assertEqual(self.filesystem_snapshot(self.home), before_home)
        self.assertEqual(self.filesystem_snapshot(project), before_project)
        self.assertEqual(self.filesystem_snapshot(external), before_external)

    def test_augment_skills_list_orders_effective_skills_by_resolved_directory(self):
        self.initialize()
        project = self.sandbox / "augment-discovery-ordered-project"
        project.mkdir()
        skills = self.home / ".augment" / "skills"
        skills.mkdir(parents=True)
        targets = self.sandbox / "augment-discovery-ordered-targets"
        targets.mkdir()
        alpha_directory = self.write_skill(
            targets, "alpha-directory", "name: zulu\ndescription: zulu"
        )
        zulu_directory = self.write_skill(
            targets, "zulu-directory", "name: alpha\ndescription: alpha"
        )
        (skills / "zulu").symlink_to(alpha_directory, target_is_directory=True)
        (skills / "alpha").symlink_to(zulu_directory, target_is_directory=True)
        before_home = self.filesystem_snapshot(self.home)
        before_project = self.filesystem_snapshot(project)
        before_targets = self.filesystem_snapshot(targets)

        first = self.run_cli_in_process("augment", "skills", "list", cwd=project)
        second = self.run_cli_in_process("augment", "skills", "list", cwd=project)

        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(first.stdout, second.stdout)
        self.assertLess(
            first.stdout.index(str(targets / "alpha-directory")),
            first.stdout.index(str(targets / "zulu-directory")),
        )
        self.assertIn("zulu", first.stdout)
        self.assertIn("alpha", first.stdout)
        self.assertIn("~/.augment", first.stdout)
        self.assertEqual(self.filesystem_snapshot(self.home), before_home)
        self.assertEqual(self.filesystem_snapshot(project), before_project)
        self.assertEqual(self.filesystem_snapshot(targets), before_targets)

    def test_augment_skills_list_orders_effective_skills_by_source_then_resolved_directory(
        self,
    ):
        self.initialize()
        project = self.sandbox / "z-source-ordered-project"
        project.mkdir()
        user_skills = self.home / ".claude" / "skills"
        workspace_skills = project / ".augment" / "skills"
        user_skills.mkdir(parents=True)
        workspace_skills.mkdir(parents=True)
        user_directory = self.write_skill(
            user_skills, "user", "name: user\ndescription: user"
        )
        workspace_directory = self.write_skill(
            workspace_skills, "workspace", "name: workspace\ndescription: workspace"
        )
        before_home = self.filesystem_snapshot(self.home)
        before_project = self.filesystem_snapshot(project)

        result = self.run_cli_in_process("augment", "skills", "list", cwd=project)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertLess(str(user_directory), str(workspace_directory))
        self.assertEqual(
            result.stdout.splitlines()[2:],
            [
                f"workspace | ./.augment | {workspace_directory}",
                f"user      | ~/.claude  | ~/.claude/skills/user",
            ],
        )
        self.assertEqual(self.filesystem_snapshot(self.home), before_home)
        self.assertEqual(self.filesystem_snapshot(project), before_project)

    def test_augment_skills_list_escapes_control_characters_without_mutation(self):
        self.initialize()
        project = self.sandbox / "augment-discovery-control-character-project"
        project.mkdir()
        skills = self.home / ".augment" / "skills"
        skills.mkdir(parents=True)
        directory = "line\n\x1b[31mred"
        self.write_skill(
            skills, directory, "name: control\ndescription: control"
        )
        displayed = "line\\x0a\\x1b[31mred"
        before_home = self.filesystem_snapshot(self.home)
        before_project = self.filesystem_snapshot(project)

        normal = self.run_cli_in_process("augment", "skills", "list", cwd=project)
        verbose = self.run_cli_in_process("augment", "skills", "list", "--verbose", cwd=project)

        self.assertEqual(normal.returncode, 0, normal.stderr)
        normal_directory = f"~/.augment/skills/{displayed}"
        widths = (
            max(len("SKILL"), len(displayed)),
            max(len("SOURCE"), len("~/.augment")),
            max(len("DIRECTORY"), len(normal_directory)),
        )
        self.assertEqual(
            normal.stdout,
            "".join(
                (
                    " | ".join(
                        header.ljust(width)
                        for header, width in zip(
                            ("SKILL", "SOURCE", "DIRECTORY"), widths
                        )
                    )
                    + "\n",
                    "-" * (widths[0] + 1)
                    + "|"
                    + "-" * (widths[1] + 2)
                    + "|"
                    + "-" * (widths[2] + 1)
                    + "\n",
                    " | ".join(
                        value.ljust(width)
                        for value, width in zip(
                            (displayed, "~/.augment", normal_directory), widths
                        )
                    )
                    + "\n",
                )
            ),
        )
        self.assertEqual(normal.stdout.count("\n"), 3)
        self.assertEqual(verbose.returncode, 0, verbose.stderr)
        self.assertEqual(
            verbose.stdout,
            "\n".join(
                (
                    f"{displayed} [~/.augment] {normal_directory}",
                    f"  resolved directory: {skills / displayed}",
                    f"  resolved SKILL.md: {skills / displayed / 'SKILL.md'}",
                    "",
                )
            ),
        )
        self.assertEqual(self.filesystem_snapshot(self.home), before_home)
        self.assertEqual(self.filesystem_snapshot(project), before_project)

    def test_augment_skills_list_aligns_wide_and_combining_names_by_display_cell(self):
        self.initialize()
        project = self.sandbox / "augment-discovery-display-width-project"
        project.mkdir()
        skills = self.home / ".augment" / "skills"
        skills.mkdir(parents=True)
        combining = "e\u0301" * 6
        self.write_skill(skills, combining, "name: combining\ndescription: combining")
        self.write_skill(skills, "界界界", "name: wide\ndescription: wide")

        result = self.run_cli_in_process("augment", "skills", "list", cwd=project)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            result.stdout,
            "SKILL  | SOURCE     | DIRECTORY               \n"
            "-------|------------|-------------------------\n"
            f"{combining} | ~/.augment | ~/.augment/skills/{combining}\n"
            "界界界 | ~/.augment | ~/.augment/skills/界界界\n",
        )

    def test_augment_skills_list_ignores_direct_files_and_incomplete_directories(self):
        self.initialize()
        project = self.sandbox / "augment-discovery-ignored-project"
        project.mkdir()
        skills = self.home / ".augment" / "skills"
        skills.mkdir(parents=True)
        (skills / "ordinary-file").write_text("not a skill\n", encoding="utf-8")
        (skills / "missing-skill-file").mkdir()
        self.write_skill(skills, "valid", "name: valid\ndescription: valid")
        before_home = self.filesystem_snapshot(self.home)
        before_project = self.filesystem_snapshot(project)

        result = self.run_cli_in_process("augment", "skills", "list", cwd=project)

        self.assertEqual(result.returncode, 0, result.stderr)
        directory = "~/.augment/skills/valid"
        self.assertEqual(
            result.stdout,
            "".join(
                (
                    "SKILL | SOURCE     | "
                    + "DIRECTORY".ljust(len(directory))
                    + "\n",
                    "------|------------|" + "-" * (len(directory) + 1) + "\n",
                    f"valid | ~/.augment | {directory}\n",
                )
            ),
        )
        self.assertNotIn("ordinary-file", result.stdout)
        self.assertNotIn("missing-skill-file", result.stdout)
        self.assertEqual(self.filesystem_snapshot(self.home), before_home)
        self.assertEqual(self.filesystem_snapshot(project), before_project)

    def test_augment_skills_list_reports_dangling_candidate_symlinks(self):
        self.initialize()
        project = self.sandbox / "augment-discovery-dangling-candidate-project"
        project.mkdir()
        skills = self.home / ".claude" / "skills"
        skills.mkdir(parents=True)
        (skills / "missing").symlink_to(self.sandbox / "missing-skill")
        before_home = self.filesystem_snapshot(self.home)
        before_project = self.filesystem_snapshot(project)

        result = self.run_cli_in_process("augment", "skills", "list", cwd=project)
        tty = self.run_cli_tty("augment", "skills", "list", cwd=project)

        self.assertEqual(result.returncode, 0, result.stderr)
        directory = "[broken: missing target] ~/.claude/skills/missing"
        self.assertEqual(
            result.stdout,
            "".join(
                (
                    "SKILL".ljust(len("missing"))
                    + " | SOURCE".ljust(len(" | ~/.claude"))
                    + " | "
                    + "DIRECTORY".ljust(len(directory))
                    + "\n",
                    "-" * (len("missing") + 1)
                    + "|"
                    + "-" * (len("~/.claude") + 2)
                    + "|"
                    + "-" * (len(directory) + 1)
                    + "\n",
                    f"missing | ~/.claude | {directory}\n",
                )
            ),
        )
        self.assertEqual(tty.returncode, 0, tty.stderr)
        self.assertIn("\x1b[31mmissing\x1b[0m", tty.stdout)
        self.assertIn(f"\x1b[31m{directory}\x1b[0m", tty.stdout)
        self.assertEqual(self.filesystem_snapshot(self.home), before_home)
        self.assertEqual(self.filesystem_snapshot(project), before_project)

    def test_augment_skills_list_reports_candidate_inspection_failures_without_mutation(self):
        self.initialize()
        project = self.sandbox / "augment-discovery-candidate-failure-project"
        project.mkdir()
        skills = self.home / ".augment" / "skills"
        skills.mkdir(parents=True)
        candidate = self.write_skill(
            skills, "candidate", "name: candidate\ndescription: candidate"
        )
        before_home = self.filesystem_snapshot(self.home)
        before_project = self.filesystem_snapshot(project)
        targets = (candidate, candidate / "SKILL.md")

        for target in targets:
            with self.subTest(target=target):
                fault = self.fault_environment(
                    f"""
                    import errno
                    import os
                    from pathlib import Path
                    target = {str(target)!r}
                    original_stat = Path.stat
                    def refuse_candidate_stat(path, *args, **kwargs):
                        if os.fsdecode(os.fspath(path)) == target:
                            raise PermissionError(
                                errno.EACCES, os.strerror(errno.EACCES), target
                            )
                        return original_stat(path, *args, **kwargs)
                    Path.stat = refuse_candidate_stat
                    """
                )

                result = self.run_cli(
                    "augment",
                    "skills",
                    "list",
                    cwd=project,
                    extra_environment=fault,
                )

                self.assert_refused(result)
                self.assertIn("could not inspect Auggie skill candidate", result.stderr)
                self.assertIn(str(target), result.stderr)
                self.assertEqual(self.filesystem_snapshot(self.home), before_home)
                self.assertEqual(
                    self.filesystem_snapshot(project), before_project
                )

    def test_augment_skills_list_reports_root_enumeration_failures_without_mutation(self):
        self.initialize()
        project = self.sandbox / "augment-discovery-root-failure-project"
        project.mkdir()
        skills = self.home / ".augment" / "skills"
        skills.mkdir(parents=True)
        self.write_skill(skills, "candidate", "name: candidate\ndescription: candidate")
        before_home = self.filesystem_snapshot(self.home)
        before_project = self.filesystem_snapshot(project)
        fault = self.fault_environment(
            f"""
            import errno
            import os
            from pathlib import Path
            root = {str(skills)!r}
            original_iterdir = Path.iterdir
            def refuse_root_enumeration(path, *args, **kwargs):
                if os.fsdecode(os.fspath(path)) == root:
                    raise PermissionError(
                        errno.EACCES, os.strerror(errno.EACCES), root
                    )
                return original_iterdir(path, *args, **kwargs)
            Path.iterdir = refuse_root_enumeration
            """
        )

        result = self.run_cli(
            "augment",
            "skills",
            "list",
            cwd=project,
            extra_environment=fault,
        )

        self.assert_refused(result)
        self.assertIn("could not inspect Auggie skill root", result.stderr)
        self.assertIn(str(skills), result.stderr)
        self.assertEqual(self.filesystem_snapshot(self.home), before_home)
        self.assertEqual(self.filesystem_snapshot(project), before_project)

    def test_augment_skills_list_discovers_skills_without_a_managed_layout(self):
        project = self.sandbox / "augment-discovery-pristine-managed-layout-project"
        project.mkdir()
        skills = self.home / ".augment" / "skills"
        skills.mkdir(parents=True)
        self.write_skill(skills, "external", "name: external\ndescription: external")
        before_home = self.filesystem_snapshot(self.home)
        before_project = self.filesystem_snapshot(project)

        result = self.run_cli_in_process("augment", "skills", "list", cwd=project)

        self.assertEqual(result.returncode, 0, result.stderr)
        directory = "~/.augment/skills/external"
        self.assertEqual(
            result.stdout,
            "".join(
                (
                    "SKILL    | SOURCE     | "
                    + "DIRECTORY".ljust(len(directory))
                    + "\n",
                    "---------|------------|" + "-" * (len(directory) + 1) + "\n",
                    f"external | ~/.augment | {directory}\n",
                )
            ),
        )
        self.assertFalse(self.root.exists())
        self.assertFalse((self.root / ".skillset.lock").exists())
        self.assertEqual(self.filesystem_snapshot(self.home), before_home)
        self.assertEqual(self.filesystem_snapshot(project), before_project)

    def test_augment_skills_list_falls_back_from_unavailable_managed_locks_without_mutation(self):
        cases = (
            "missing-lock",
            "root-symlink",
            "lock-symlink",
            "lock-directory",
            "managed-root-open-error",
            "lock-open-error",
            "lock-fstat-error",
            "lock-flock-error",
        )
        for index, case in enumerate(cases):
            with self.subTest(case=case):
                home = self.new_home(f"augment-discovery-lock-fallback-{index}")
                project = self.sandbox / f"augment-discovery-lock-fallback-project-{index}"
                project.mkdir()
                root = home / ".agents"
                external_root = None
                if case == "root-symlink":
                    external_root = self.sandbox / f"augment-discovery-external-root-{index}"
                    external_root.mkdir()
                    root.symlink_to(external_root, target_is_directory=True)
                else:
                    root.mkdir()
                    lock_path = root / ".skillset.lock"
                    if case == "lock-symlink":
                        lock_path.symlink_to("missing-advisory-lock")
                    elif case == "lock-directory":
                        lock_path.mkdir()
                    elif case in {
                        "lock-open-error",
                        "lock-fstat-error",
                        "lock-flock-error",
                    }:
                        lock_path.touch()

                skills = home / ".augment" / "skills"
                skills.mkdir(parents=True)
                self.write_skill(skills, "external", "name: external\ndescription: external")
                fault = None
                if case == "managed-root-open-error":
                    fault = self.fault_environment(
                        f"""
                        import errno
                        import os
                        managed_root = {str(root)!r}
                        original_open = os.open
                        def fail_managed_root_open(path, *args, **kwargs):
                            if os.fsdecode(os.fspath(path)) == managed_root:
                                raise OSError(
                                    errno.EIO, os.strerror(errno.EIO), managed_root
                                )
                            return original_open(path, *args, **kwargs)
                        os.open = fail_managed_root_open
                        """
                    )
                elif case == "lock-open-error":
                    fault = self.fault_environment(
                        """
                        import errno
                        import os
                        original_open = os.open
                        def fail_advisory_lock_open(name, *args, **kwargs):
                            if (
                                name == ".skillset.lock"
                                and kwargs.get("dir_fd") is not None
                            ):
                                raise OSError(
                                    errno.EIO, os.strerror(errno.EIO), name
                                )
                            return original_open(name, *args, **kwargs)
                        os.open = fail_advisory_lock_open
                        """
                    )
                elif case == "lock-fstat-error":
                    fault = self.fault_environment(
                        """
                        import errno
                        import os
                        lock_descriptor = None
                        fstat_failed = False
                        original_open = os.open
                        original_fstat = os.fstat
                        def track_advisory_lock_open(name, *args, **kwargs):
                            global lock_descriptor
                            descriptor = original_open(name, *args, **kwargs)
                            if (
                                name == ".skillset.lock"
                                and kwargs.get("dir_fd") is not None
                            ):
                                lock_descriptor = descriptor
                            return descriptor
                        def fail_advisory_lock_fstat(descriptor, *args, **kwargs):
                            global fstat_failed
                            if descriptor == lock_descriptor and not fstat_failed:
                                fstat_failed = True
                                raise OSError(
                                    errno.EIO, os.strerror(errno.EIO), ".skillset.lock"
                                )
                            return original_fstat(descriptor, *args, **kwargs)
                        os.open = track_advisory_lock_open
                        os.fstat = fail_advisory_lock_fstat
                        """
                    )
                elif case == "lock-flock-error":
                    fault = self.fault_environment(
                        """
                        import errno
                        import fcntl
                        import os
                        lock_descriptor = None
                        original_open = os.open
                        original_flock = fcntl.flock
                        def track_advisory_lock_open(name, *args, **kwargs):
                            global lock_descriptor
                            descriptor = original_open(name, *args, **kwargs)
                            if (
                                name == ".skillset.lock"
                                and kwargs.get("dir_fd") is not None
                            ):
                                lock_descriptor = descriptor
                            return descriptor
                        def fail_advisory_lock_flock(descriptor, operation):
                            if descriptor == lock_descriptor and operation & fcntl.LOCK_EX:
                                raise OSError(errno.ENOLCK, os.strerror(errno.ENOLCK))
                            return original_flock(descriptor, operation)
                        os.open = track_advisory_lock_open
                        fcntl.flock = fail_advisory_lock_flock
                        """
                    )
                before_home = self.filesystem_snapshot(home)
                before_project = self.filesystem_snapshot(project)
                before_external = (
                    self.filesystem_snapshot(external_root)
                    if external_root is not None
                    else None
                )

                result = self.run_cli(
                    "augment",
                    "skills",
                    "list",
                    home=home,
                    cwd=project,
                    extra_environment=fault,
                )

                directory = "~/.augment/skills/external"
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stderr, "")
                self.assertEqual(
                    result.stdout,
                    "".join(
                        (
                            "SKILL    | SOURCE     | "
                            + "DIRECTORY".ljust(len(directory))
                            + "\n",
                            "---------|------------|" + "-" * (len(directory) + 1) + "\n",
                            f"external | ~/.augment | {directory}\n",
                        )
                    ),
                )
                if case in {
                    "missing-lock",
                    "root-symlink",
                    "managed-root-open-error",
                }:
                    self.assertFalse(os.path.lexists(root / ".skillset.lock"))
                elif case == "lock-symlink":
                    self.assertTrue((root / ".skillset.lock").is_symlink())
                elif case == "lock-directory":
                    self.assertTrue((root / ".skillset.lock").is_dir())
                else:
                    self.assertTrue((root / ".skillset.lock").is_file())
                self.assertEqual(self.filesystem_snapshot(home), before_home)
                self.assertEqual(self.filesystem_snapshot(project), before_project)
                if external_root is not None:
                    self.assertEqual(
                        self.filesystem_snapshot(external_root), before_external
                    )

    def test_augment_skills_list_falls_back_from_fifo_lock_without_mutation(self):
        home = self.new_home("augment-discovery-fifo-lock")
        project = self.sandbox / "augment-discovery-fifo-lock-project"
        project.mkdir()
        root = home / ".agents"
        root.mkdir()
        lock_path = root / ".skillset.lock"
        os.mkfifo(lock_path)
        skills = home / ".augment" / "skills"
        skills.mkdir(parents=True)
        self.write_skill(skills, "external", "name: external\ndescription: external")
        before_home = self.filesystem_snapshot(home)
        before_project = self.filesystem_snapshot(project)

        try:
            result = self.run_cli(
                "augment", "skills", "list", home=home, cwd=project, timeout=1
            )
        except subprocess.TimeoutExpired:
            self.fail("Auggie discovery blocked while opening a FIFO advisory lock")

        directory = "~/.augment/skills/external"
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual(
            result.stdout,
            "".join(
                (
                    "SKILL    | SOURCE     | "
                    + "DIRECTORY".ljust(len(directory))
                    + "\n",
                    "---------|------------|" + "-" * (len(directory) + 1) + "\n",
                    f"external | ~/.augment | {directory}\n",
                )
            ),
        )
        self.assertTrue(stat.S_ISFIFO(lock_path.stat().st_mode))
        self.assertEqual(self.filesystem_snapshot(home), before_home)
        self.assertEqual(self.filesystem_snapshot(project), before_project)

    def test_augment_skills_list_filters_resolved_winners_without_mutation(self):
        self.initialize()
        project = self.sandbox / "augment-discovery-scope-project"
        project.mkdir()
        global_skills = self.home / ".augment" / "skills"
        local_skills = project / ".augment" / "skills"
        global_skills.mkdir(parents=True)
        local_skills.mkdir(parents=True)
        global_claude_skills = self.home / ".claude" / "skills"
        local_claude_skills = project / ".claude" / "skills"
        global_agents_skills = self.home / ".agents" / "skills"
        local_agents_skills = project / ".agents" / "skills"
        for root in (
            global_claude_skills,
            local_claude_skills,
            global_agents_skills,
            local_agents_skills,
        ):
            root.mkdir(parents=True, exist_ok=True)
        self.write_skill(
            global_skills, "shared", "name: shared\ndescription: global winner"
        )
        self.write_skill(
            global_skills, "global-only", "name: global\ndescription: global"
        )
        self.write_skill(
            local_skills, "shared", "name: shared\ndescription: local loser"
        )
        self.write_skill(
            local_skills, "local-only", "name: local\ndescription: local"
        )
        self.write_skill(
            global_claude_skills,
            "global-claude",
            "name: global claude\ndescription: global claude",
        )
        self.write_skill(
            local_claude_skills,
            "local-claude",
            "name: local claude\ndescription: local claude",
        )
        self.write_skill(
            global_agents_skills,
            "global-agents",
            "name: global agents\ndescription: global agents",
        )
        self.write_skill(
            local_agents_skills,
            "local-agents",
            "name: local agents\ndescription: local agents",
        )
        external = self.sandbox / "managed-skill"
        self.write_skill(external, "", "name: managed\ndescription: managed")
        (global_skills / "managed").symlink_to(external, target_is_directory=True)
        (global_skills / "not-a-skill").mkdir()
        before_home = self.filesystem_snapshot(self.home)
        before_project = self.filesystem_snapshot(project)

        global_result = self.run_cli_in_process("augment", "skills", "list", "--global", cwd=project)
        local_result = self.run_cli_in_process("augment", "skills", "list", "--local", cwd=project)
        verbose = self.run_cli_in_process("augment", "skills", "list", "--verbose", cwd=project)

        self.assertEqual(global_result.returncode, 0, global_result.stderr)
        self.assertTrue(global_result.stdout.startswith("SKILL"))
        self.assertIn("SOURCE", global_result.stdout.splitlines()[0])
        self.assertIn("DIRECTORY", global_result.stdout.splitlines()[0])
        self.assertIn("shared", global_result.stdout)
        self.assertIn("global-only", global_result.stdout)
        self.assertIn("managed", global_result.stdout)
        self.assertIn("~/.augment", global_result.stdout)
        self.assertIn("global-claude", global_result.stdout)
        self.assertIn("~/.claude", global_result.stdout)
        self.assertIn("global-agents", global_result.stdout)
        self.assertIn("~/.agents", global_result.stdout)
        self.assertNotIn("local-only", global_result.stdout)
        self.assertEqual(local_result.returncode, 0, local_result.stderr)
        self.assertTrue(local_result.stdout.startswith("SKILL"))
        self.assertIn("SOURCE", local_result.stdout.splitlines()[0])
        self.assertIn("DIRECTORY", local_result.stdout.splitlines()[0])
        self.assertIn("local-only", local_result.stdout)
        self.assertIn("./.augment", local_result.stdout)
        self.assertIn("local-claude", local_result.stdout)
        self.assertIn("./.claude", local_result.stdout)
        self.assertIn("local-agents", local_result.stdout)
        self.assertIn("./.agents", local_result.stdout)
        self.assertNotIn("shared", local_result.stdout)
        self.assertIn("resolved directory", verbose.stdout)
        self.assertIn("resolved SKILL.md", verbose.stdout)
        self.assertIn(
            "\n".join(
                (
                    f"managed [~/.augment] {external}",
                    f"  resolved directory: {external}",
                    f"  resolved SKILL.md: {external / 'SKILL.md'}",
                )
            ),
            verbose.stdout,
        )
        self.assertNotIn("not-a-skill", verbose.stdout)
        self.assertEqual(self.filesystem_snapshot(self.home), before_home)
        self.assertEqual(self.filesystem_snapshot(project), before_project)

    def test_augment_skills_list_treats_missing_roots_as_empty_without_mutation(self):
        self.initialize()
        project = self.sandbox / "augment-discovery-empty-project"
        project.mkdir()
        before_home = self.filesystem_snapshot(self.home)
        before_project = self.filesystem_snapshot(project)

        result = self.run_cli_in_process("augment", "skills", "list", cwd=project)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(self.filesystem_snapshot(self.home), before_home)
        self.assertEqual(self.filesystem_snapshot(project), before_project)

    def test_augment_skills_list_refuses_uninspectable_roots_without_mutation(self):
        self.initialize()
        project = self.sandbox / "augment-discovery-error-project"
        project.mkdir()
        root = self.home / ".augment" / "skills"
        root.parent.mkdir()
        root.write_text("not a directory\n")
        before_home = self.filesystem_snapshot(self.home)
        before_project = self.filesystem_snapshot(project)

        result = self.run_cli_in_process("augment", "skills", "list", cwd=project)

        self.assert_refused(result)
        self.assertIn("could not inspect Auggie skill root", result.stderr)
        self.assertIn(str(root), result.stderr)
        self.assertEqual(self.filesystem_snapshot(self.home), before_home)
        self.assertEqual(self.filesystem_snapshot(project), before_project)

if __name__ == "__main__":
    unittest.main()
