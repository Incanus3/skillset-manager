import json
import os
import shutil
from pathlib import Path

from tests.support import SkillsetTestCase


class CodexProjectLifecycleTests(SkillsetTestCase):
    def test_codex_project_operation_relative_git_environment_enable_and_disable_from_subdirectory(
        self,
    ):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        repo = self.new_repository()
        sibling = self.sandbox / "linked"
        self.git(repo, "worktree", "add", "--detach", str(sibling))
        subdir = repo / "src"
        subdir.mkdir()
        environment = self.git_environment(
            {"GIT_DIR": "../.git", "GIT_WORK_TREE": ".."}
        )
        enabled = self.run_cli_in_process(
            "codex",
            "enable",
            "default",
            "--project",
            cwd=subdir,
            extra_environment=environment,
        )
        self.assertEqual(enabled.returncode, 0, enabled.stderr)
        self.assertEqual(enabled.stdout, "")
        disabled_environment = dict(
            environment,
            GIT_CONFIG_COUNT="1",
            GIT_CONFIG_KEY_0="hook.skillset-project.enabled",
            GIT_CONFIG_VALUE_0="false",
        )
        before = (
            self.filesystem_snapshot(self.home),
            self.filesystem_snapshot(repo),
            self.filesystem_snapshot(sibling),
        )
        refused = self.run_cli_in_process(
            "codex",
            "enable",
            "default",
            "--project",
            cwd=subdir,
            extra_environment=disabled_environment,
        )
        self.assertEqual(refused.returncode, 1)
        self.assertIn("project hook is disabled", refused.stderr)
        self.assertEqual(
            (
                self.filesystem_snapshot(self.home),
                self.filesystem_snapshot(repo),
                self.filesystem_snapshot(sibling),
            ),
            before,
        )
        self.assertFalse((subdir / ".codex").exists())
        for worktree in (repo, sibling):
            self.assertTrue((worktree / ".codex/skills/default").is_symlink())
        healthy = self.run_cli_in_process(
            "codex", "list", "--project", cwd=subdir, extra_environment=environment
        )
        self.assertEqual(
            (healthy.returncode, healthy.stdout, healthy.stderr), (0, "default\n", "")
        )
        disabled = self.run_cli_in_process(
            "codex",
            "disable",
            "default",
            "--project",
            cwd=subdir,
            extra_environment=environment,
        )
        self.assertEqual(disabled.returncode, 0, disabled.stderr)
        self.assertEqual(disabled.stdout, "")
        for worktree in (repo, sibling):
            self.assertFalse(os.path.lexists(worktree / ".codex/skills/default"))
        self.assertFalse((repo / ".git/project-skillsets.json").exists())
        self.assertEqual(
            self.git(
                repo,
                "config",
                "--get-regexp",
                "^hook\\.skillset-project\\.",
                check=False,
            ).returncode,
            1,
        )

    def test_codex_project_operation_enable_from_subdirectory_and_disable_matching_links(
        self,
    ):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        repo = self.new_repository()
        sibling = self.sandbox / "linked"
        self.git(repo, "worktree", "add", "--detach", str(sibling))
        subdir = repo / "src"
        subdir.mkdir()
        local = self.run_cli_in_process(
            "codex", "enable", "default", "--local", cwd=repo
        )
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
        common = Path(
            self.git(
                repo, "rev-parse", "--path-format=absolute", "--git-common-dir"
            ).stdout.strip()
        )
        self.assertFalse((common / "project-skillsets.json").exists())

    def test_codex_project_operation_collision_in_last_worktree_prevents_all_mutation(
        self,
    ):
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
        self.assertEqual(
            json.loads(registry.read_text()),
            {"version": 1, "names": ["default", "personal"]},
        )
        (sibling / ".codex/skills/personal").unlink()
        self.git(
            repo, "config", "--local", "--unset-all", "hook.skillset-project.event"
        )
        result = self.project_operation("enable", "default", sibling)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((sibling / ".codex/skills/personal").is_symlink())
        self.assertEqual(
            self.git(
                repo, "config", "--local", "--get", "hook.skillset-project.event"
            ).stdout,
            "post-checkout\n",
        )
        self.git(
            repo,
            "config",
            "--local",
            "hook.skillset-project.command",
            "operator command",
        )
        before = registry.read_bytes()
        config = (repo / ".git/config").read_bytes()
        for operation in ("enable", "disable"):
            result = self.project_operation(operation, "default", repo)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn("configuration conflicts", result.stderr)
            self.assertEqual(registry.read_bytes(), before)
            self.assertEqual((repo / ".git/config").read_bytes(), config)
            self.assertTrue((repo / ".codex/skills/default").is_symlink())

    def test_codex_project_operation_invalid_git_source_and_config_are_noncreating(
        self,
    ):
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

    def test_codex_project_operation_missing_or_foreign_worktree_refuses_enable_and_disable(
        self,
    ):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        self.make_set(self.root, "personal")
        for foreign in (False, True):
            with self.subTest(foreign=foreign):
                repo = self.new_repository(f"repo-{foreign}")
                sibling = self.sandbox / f"linked-{foreign}"
                self.git(repo, "worktree", "add", "--detach", str(sibling))
                self.assertEqual(
                    self.project_operation("enable", "default", repo).returncode, 0
                )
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

    def test_codex_project_operation_disable_without_runtime_preserves_unrelated_and_nested_local(
        self,
    ):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        repo = self.new_repository()
        sibling = self.sandbox / "linked"
        self.git(repo, "worktree", "add", "--detach", str(sibling))
        nested = repo / "src"
        nested.mkdir()
        self.assertEqual(
            self.run_cli_in_process(
                "codex", "enable", "default", "--local", cwd=nested
            ).returncode,
            0,
        )
        self.assertEqual(
            self.project_operation("enable", "default", repo).returncode, 0
        )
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
        self.assertEqual(
            self.run_cli_in_process(
                "codex", "enable", "default", "--local", cwd=repo
            ).returncode,
            0,
        )
        result = self.project_operation("disable", "default", repo)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("skillset is not project-enabled", result.stderr)
        self.assertTrue((repo / ".codex/skills/default").is_symlink())

    def test_codex_project_operation_scope_conflicts_are_usage_errors_before_mutation(
        self,
    ):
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
        paths = (
            repo / ".git/info/exclude",
            repo / ".git/hooks/post-checkout",
            self.root / "skillsets/default/.skill-lock.json",
        )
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
            self.assertEqual(
                self.git(
                    repo, "config", "--local", "--get", "core.hooksPath"
                ).stdout.strip(),
                str(hooks),
            )

    def test_codex_project_operation_preflights_registered_sources_and_containers(self):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        self.make_set(self.root, "personal")
        repo = self.new_repository()
        sibling = self.sandbox / "z-linked"
        self.git(repo, "worktree", "add", "--detach", str(sibling))
        self.assertEqual(
            self.project_operation("enable", "personal", repo).returncode, 0
        )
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

    def test_codex_project_operation_reuses_existing_lock_without_changing_runtime(
        self,
    ):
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
