import json
import os
import shutil
import sys
from pathlib import Path

from tests.support import SkillsetTestCase


class ProjectHooksTests(SkillsetTestCase):
    def test_project_hook_invalid_flag_is_noncreating_and_hidden(self):
        before = self.filesystem_snapshot(self.home)
        result = self.run_cli(
            "_project-hook",
            "old",
            "new",
            "invalid",
            extra_environment=self.git_environment(),
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(self.filesystem_snapshot(self.home), before)
        for args in (
            ("--help",),
            ("codex", "--help"),
            ("completions", "bash"),
            ("completions", "zsh"),
            ("completions", "fish"),
        ):
            result = self.run_cli(*args)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("_project-hook", result.stdout)

    def test_project_hook_malformed_arguments_are_noncreating(self):
        before = self.filesystem_snapshot(self.home)
        for args in (
            ("old", "new"),
            ("old", "new", "1", "extra"),
            ("old", "new", "1", "--local"),
        ):
            result = self.run_cli("_project-hook", *args)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(self.filesystem_snapshot(self.home), before)

    def test_project_hook_file_checkout_is_quiet_non_git_noop(self):
        before = self.filesystem_snapshot(self.home)
        result = self.run_cli(
            "_project-hook",
            "old",
            "new",
            "0",
            extra_environment={"PATH": str(Path(sys.executable).parent)},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((result.stdout, result.stderr), ("", ""))
        self.assertEqual(self.filesystem_snapshot(self.home), before)

    def test_project_hook_missing_registration_is_quiet_noncreating(self):
        repository = self.new_repository()
        before = self.filesystem_snapshot(self.home)
        with self.git_version("git version 2.54.0"):
            result = self.run_cli_in_process(
                "_project-hook",
                "old",
                "new",
                "1",
                cwd=repository,
                extra_environment=self.git_environment(),
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((result.stdout, result.stderr), ("", ""))
        self.assertEqual(self.filesystem_snapshot(self.home), before)
        self.assertFalse((repository / ".codex").exists())

    def test_project_hook_reconciles_valid_sources_despite_missing_or_invalid_source(
        self,
    ):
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
            result = self.run_cli_in_process(
                "_project-hook",
                "old",
                "new",
                "1",
                cwd=repository,
                extra_environment=self.git_environment(),
            )
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertIn("absent", result.stderr)
        self.assertIn("broken", result.stderr)
        self.assertEqual(
            os.readlink(repository / ".codex/skills/default"),
            str(self.root / "skillsets/default/skills"),
        )
        self.assertFalse(os.path.lexists(repository / ".codex/skills/absent"))
        self.assertFalse(os.path.lexists(repository / ".codex/skills/broken"))
        self.assertFalse((sibling / ".codex").exists())
        self.assertEqual(
            (context.common_dir / project.REGISTRATION_NAME).read_bytes(), state
        )
        self.assertEqual((context.common_dir / "config").read_bytes(), config)
        self.assertFalse((self.root / ".skillset.lock").exists())

    def test_project_hook_malformed_registration_preserved(self):
        repository = self.new_repository()
        state = repository / ".git/project-skillsets.json"
        state.write_text('{"version":1,"names":[]}')
        before = self.filesystem_snapshot(self.home)
        with self.git_version("git version 2.54.0"):
            result = self.run_cli_in_process(
                "_project-hook",
                "old",
                "new",
                "1",
                cwd=repository,
                extra_environment=self.git_environment(),
            )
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
        self.assertEqual(
            os.readlink(worktree / ".codex/skills/default"),
            str(self.root / "skillsets/default/skills"),
        )
        self.assertEqual(
            (context.common_dir / project.REGISTRATION_NAME).read_bytes(), state
        )
        self.assertFalse((repository / ".codex").exists())
        self.assertEqual(
            sorted(p.name for p in self.sandbox.iterdir()),
            sorted([self.home.name, "home", repository.name, worktree.name]),
        )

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
                f"[{label!r}, os.environ['HOME'], sys.argv[1:]]))\n"
            )
            executable.chmod(0o755)
        args = ("old ' $value; touch artifact", "new ' $value; other", "1")
        for paths, label in (((first, second), "first"), ((second, first), "second")):
            env = {
                "PATH": os.pathsep.join(map(str, paths))
                + os.pathsep
                + os.environ["PATH"]
            }
            self.git(repository, "hook", "run", "post-checkout", "--", *args, extra=env)
            self.assertEqual(
                json.loads(record.read_text()),
                [label, str(self.home), ["_project-hook", *args]],
            )
            self.assertFalse((repository / "artifact").exists())

    def test_project_hook_native_missing_executable_warns_without_failing_git(self):
        self.require_native_hooks()
        repository = self.new_repository()
        self.register_project_hook(repository)
        tools = self.sandbox / "only-git"
        tools.mkdir()
        (tools / "git").symlink_to(shutil.which("git"))
        result = self.git(
            repository, "checkout", "-qb", "next", extra={"PATH": str(tools)}
        )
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
        self.git(
            repository,
            "config",
            "--local",
            "hook.other.command",
            "other_hook() { return 7; }; other_hook",
        )
        self.git(repository, "config", "--local", "hook.other.event", "post-checkout")
        result = self.git(
            repository,
            "hook",
            "run",
            "post-checkout",
            "--",
            "old",
            "new",
            "1",
            check=False,
        )
        self.assertEqual(result.returncode, 7, result.stderr)

    def test_project_hook_native_file_checkout_does_not_project(self):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        repository = self.new_repository()
        self.register_project_hook(repository)
        (repository / "seed").write_text("changed")
        self.git(repository, "checkout", "--", "seed")
        self.assertFalse((repository / ".codex").exists())

    def test_project_hook_native_source_errors_continue_and_registration_stays_unchanged(
        self,
    ):
        from skillset import project

        self.require_native_hooks()
        self.make_managed_layout(self.home)
        repository = self.new_repository()
        context = self.register_project_hook(repository, ("absent", "default"))
        state = (context.common_dir / project.REGISTRATION_NAME).read_bytes()
        result = self.git(repository, "checkout", "-qb", "next")
        self.assertIn("absent", result.stderr)
        self.assertIn("project hook failed", result.stderr)
        self.assertEqual(
            os.readlink(repository / ".codex/skills/default"),
            str(self.root / "skillsets/default/skills"),
        )
        self.assertFalse(os.path.lexists(repository / ".codex/skills/absent"))
        self.assertEqual(
            (context.common_dir / project.REGISTRATION_NAME).read_bytes(), state
        )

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
            result = self.run_cli_in_process(
                "_project-hook",
                "old",
                "new",
                "1",
                cwd=repository,
                extra_environment=self.git_environment(),
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.filesystem_snapshot(self.home), before)
        self.assertTrue((repository / ".codex/skills/default").is_symlink())
