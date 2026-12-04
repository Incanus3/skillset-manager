import json
import os
import shutil
from unittest import mock

from tests.support import SkillsetTestCase

from skillset.errors import OperationalError


class ClaudeProjectTests(SkillsetTestCase):
    def test_claude_project_projects_existing_and_future_worktrees_from_subdirectory(
        self,
    ):
        repo = self.new_claude_project_repo()
        source = self.make_manual_set(self.root, "personal") / "skills"
        alpha = self.write_skill(
            source, "alpha-directory", "name: alpha\ndescription: Alpha"
        )
        sibling, _ = self.add_detached_worktree(repo, "sibling worktree")
        subdirectory = sibling / "subdirectory"
        subdirectory.mkdir()
        before_runtime = self.filesystem_snapshot(self.home)

        self.assert_cli_ok(self.claude_project(subdirectory, "enable", "personal"))
        future, checkout = self.add_detached_worktree(repo, "future worktree")
        self.assertNotIn("skillset:", checkout.stderr)
        for worktree in (repo, sibling, future):
            scope = worktree / ".claude"
            self.assertEqual(
                os.readlink(scope / "skills" / "alpha-directory"), str(alpha)
            )
            self.assertEqual(
                os.readlink(scope / ".skillsets" / "personal"), str(source)
            )
        self.assertFalse((subdirectory / ".claude").exists())
        self.assertEqual(self.filesystem_snapshot(self.home), before_runtime)

        registration = repo / ".git" / "claude-project-skillsets.json"
        self.assertEqual(
            json.loads(registration.read_text()), {"version": 1, "names": ["personal"]}
        )
        before = self.filesystem_snapshot(self.sandbox)
        listed = self.assert_cli_ok(
            self.claude_project(subdirectory, "list", "--verbose")
        )
        self.assertIn("personal [m]", listed.stdout)
        self.assertIn("alpha", listed.stdout)
        self.assertEqual(self.filesystem_snapshot(self.sandbox), before)
        for cwd in (subdirectory, sibling):
            overview = self.run_cli_in_process(
                "claude", "list", cwd=cwd, extra_environment=self.git_environment()
            )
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
        self.assert_cli_ok(
            self.run_cli_in_process("claude", "enable", "other", cwd=self.home)
        )

        before = self.filesystem_snapshot(self.sandbox)
        for cwd in (subdirectory, repo):
            with self.subTest(cwd=cwd):
                listed = self.run_cli_in_process(
                    "claude", "list", cwd=cwd, extra_environment=self.git_environment()
                )
                self.assert_refused(listed)
                self.assertIn(
                    "conflicts across global and project scopes", listed.stderr
                )
                self.assertEqual(listed.stdout, "")
        self.assertEqual(self.filesystem_snapshot(self.sandbox), before)

        self.assert_cli_ok(
            self.run_cli_in_process("claude", "disable", "other", cwd=self.home)
        )
        self.assert_cli_ok(
            self.run_cli_in_process("claude", "enable", "default", cwd=self.home)
        )
        for cwd in (repo, subdirectory):
            with self.subTest(cwd=cwd):
                listed = self.run_cli_in_process(
                    "claude", "list", cwd=cwd, extra_environment=self.git_environment()
                )
                self.assert_cli_ok(listed)
                self.assertEqual(listed.stdout, "[g] default\n[p] default\n")

        self._assert_partial_claude_registration_collisions(repo, subdirectory, source)

    def _assert_partial_claude_registration_collisions(
        self, repo, subdirectory, source
    ):
        owner = repo / ".claude" / ".skillsets" / ".project" / "default"
        owner.unlink()
        listed = self.run_cli_in_process(
            "claude", "list", cwd=subdirectory, extra_environment=self.git_environment()
        )
        self.assert_cli_ok(listed)
        self.assertEqual(listed.stdout, "[g] default\n[p-] default\n")
        self.assert_cli_ok(
            self.run_cli_in_process("claude", "disable", "default", cwd=self.home)
        )
        self.assert_cli_ok(
            self.run_cli_in_process("claude", "enable", "other", cwd=self.home)
        )
        registration = owner.parent.parent / owner.name
        for missing in (owner, registration):
            with self.subTest(missing=missing):
                for result in (
                    self.run_cli_in_process(
                        "claude",
                        "list",
                        cwd=subdirectory,
                        extra_environment=self.git_environment(),
                    ),
                    self.claude_project(subdirectory, "list"),
                ):
                    self.assert_refused(result)
                    self.assertIn(
                        "conflicts across global and project scopes", result.stderr
                    )
                if missing == owner:
                    owner.symlink_to(source)
                    registration.unlink()

    def test_claude_project_preflights_worktree_global_and_desired_basename_collisions(
        self,
    ):
        repo = self.new_claude_project_repo()
        default = self.root / "skillsets" / "default" / "skills"
        other = self.make_set(self.root, "other") / "skills"
        self.write_skill(default, "alpha", "name: alpha\ndescription: Alpha")
        self.write_skill(other, "beta", "name: beta\ndescription: Beta")
        sibling, _ = self.add_detached_worktree(repo, "z-sibling")
        collision = sibling / ".claude" / "skills" / "alpha"
        collision.mkdir(parents=True)

        self.assert_claude_project_refused_without_changes(
            repo, "enable", "default", diagnostic=collision
        )
        collision.rmdir()

        global_skill = self.home / ".claude" / "skills" / "alpha"
        global_skill.mkdir(parents=True)
        self.assert_claude_project_refused_without_changes(
            repo, "enable", "default", diagnostic=global_skill
        )
        global_skill.rmdir()

        self.assert_cli_ok(self.claude_project(repo, "enable", "default"))
        shutil.rmtree(default / "alpha")
        self.write_skill(default, "shared", "name: first\ndescription: First")
        self.write_skill(other, "shared", "name: second\ndescription: Second")
        self.assert_claude_project_refused_without_changes(
            repo,
            "enable",
            "other",
            diagnostic="'shared' conflicts between project skillsets",
        )

    def test_claude_project_enable_keeps_selection_projectable_in_future_worktrees(
        self,
    ):
        repo = self.new_claude_project_repo()
        default = self.root / "skillsets" / "default" / "skills"
        other = self.make_set(self.root, "other") / "skills"
        self.assert_cli_ok(self.claude_project(repo, "enable", "default"))
        for action in ("disable", "enable"):
            result = self.run_cli_in_process(
                "claude", action, "default", "--local", cwd=repo
            )
            self.assert_cli_ok(result)

        self.write_skill(default, "shared", "name: first\ndescription: First")
        self.write_skill(other, "shared", "name: second\ndescription: Second")
        self.assert_claude_project_refused_without_changes(
            repo,
            "enable",
            "other",
            diagnostic="'shared' conflicts between project skillsets",
        )

    def test_claude_projection_refuses_to_write_inside_skillset_storage(self):
        repo = self.new_claude_project_repo()
        managed = self.root / "skillsets"
        self.write_skill(
            managed / "default" / "skills", "alpha", "name: alpha\ndescription: Alpha"
        )
        self.assert_cli_ok(self.claude_project(repo, "enable", "default"))
        sibling, _ = self.add_detached_worktree(repo, "sibling", checkout=False)
        external = sibling / ".claude" / "skills"
        external.parent.mkdir()
        self.move_skillsets_to(external)

        before = self.filesystem_snapshot(self.sandbox)
        for result in (
            self.claude_project(repo, "enable", "default"),
            self.run_cli_in_process(
                "claude", "enable", "default", "--local", cwd=sibling
            ),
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
        refused = self.run_cli_in_process(
            "claude", "enable", "default", "--global", cwd=repo
        )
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
        self.assert_cli_ok(
            self.run_cli_in_process("claude", "enable", "default", cwd=self.home)
        )

        self.assert_claude_project_refused_without_changes(
            sibling,
            "enable",
            "default",
            diagnostic="project scope overlaps global scope",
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

        self._assert_home_worktree_project_teardown(
            project, sibling, sibling_link, common_dir
        )

    def _assert_home_worktree_project_teardown(
        self, project, sibling, sibling_link, common_dir
    ):
        global_scope = self.home / ".claude"
        before = self.filesystem_snapshot(global_scope)
        self.assert_cli_ok(self.claude_project(sibling, "disable", "default"))
        self.assertEqual(self.filesystem_snapshot(global_scope), before)
        self.assertFalse(sibling_link.is_symlink())
        self.assertIsNone(project.read_names(common_dir, harness=project.CLAUDE))
        hooks = self.git(self.home, "hook", "list", "post-checkout", check=False)
        self.assertNotIn(project.CLAUDE.hook_name, hooks.stdout)

    def test_claude_combined_list_reports_missing_lock_and_shows_project_state(self):
        repo = self.new_claude_project_repo()
        self.assert_cli_ok(
            self.run_cli_in_process("claude", "enable", "default", "--global")
        )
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

    def test_claude_project_checkout_uses_installed_links_of_independent_local_sets(
        self,
    ):
        repo = self.new_claude_project_repo()
        source = self.root / "skillsets" / "default" / "skills"
        other = self.make_set(self.root, "other") / "skills"
        self.write_skill(source, "alpha", "name: alpha\ndescription: Alpha")
        self.write_skill(other, "beta", "name: beta\ndescription: Project")
        for name in ("default", "other"):
            result = self.claude_project(repo, "enable", name)
            self.assert_cli_ok(result)
        sibling, _ = self.add_detached_worktree(repo, "sibling", checkout=False)
        self.assert_cli_ok(
            self.run_cli_in_process(
                "claude", "enable", "default", "--local", cwd=sibling
            )
        )
        self.write_skill(source, "beta", "name: beta\ndescription: Local")

        beta = sibling / ".claude" / "skills" / "beta"
        checkout = self.git(sibling, "checkout", "--detach", "HEAD")
        self.assertNotIn("skillset:", checkout.stderr)
        self.assertEqual(os.readlink(beta), str(other / "beta"))
        self.assertFalse(
            (sibling / ".claude" / ".skillsets" / ".project" / "default").is_symlink()
        )

        beta.unlink()
        self.assert_cli_ok(
            self.run_cli_in_process(
                "claude", "enable", "default", "--local", cwd=sibling
            )
        )
        checkout = self.git(sibling, "checkout", "--detach", "HEAD")
        self.assertIn(
            f"Claude Code skill entry already exists: {beta}", checkout.stderr
        )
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
        self._check_moved_claude_skill_collision(repo, sibling_alpha, alpha)

        checkout = self.git(sibling, "checkout", "--detach", "HEAD")
        self.assertNotIn("skillset:", checkout.stderr)
        self.assertEqual(os.readlink(sibling_alpha), str(moved_alpha))
        self.assertEqual(os.readlink(sibling_alpha.with_name("beta")), str(moved_beta))
        self.assertEqual(os.readlink(repo / ".claude" / "skills" / "alpha"), str(alpha))

        self._interrupt_moved_claude_skill_projection(
            claude, repo, registration, before_registration
        )

        self.assert_cli_ok(self.claude_project(repo, "enable", "default"))
        for worktree in (repo, sibling):
            skills = worktree / ".claude" / "skills"
            self.assertEqual(os.readlink(skills / "alpha"), str(moved_alpha))
            self.assertEqual(os.readlink(skills / "beta"), str(moved_beta))
        self.assertEqual(registration.read_bytes(), before_registration)

    def _check_moved_claude_skill_collision(self, repo, sibling_alpha, alpha):
        sibling_alpha.unlink()
        sibling_alpha.symlink_to("elsewhere")
        before = self.filesystem_snapshot(self.sandbox)
        refused = self.claude_project(repo, "enable", "default")
        self.assert_refused(refused)
        self.assertIn(str(sibling_alpha), refused.stderr)
        self.assertEqual(self.filesystem_snapshot(self.sandbox), before)
        sibling_alpha.unlink()
        sibling_alpha.symlink_to(alpha)

    def _interrupt_moved_claude_skill_projection(
        self, claude, repo, registration, before_registration
    ):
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

    def test_claude_project_checkout_skips_unavailable_sources_and_preflights_flat_collisions(
        self,
    ):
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

        self._check_claude_checkout_with_unavailable_sources(
            repo, other, alpha, registration, before
        )

        owner = repo / ".claude" / ".skillsets" / ".project" / "other"
        owner.unlink()
        owner.write_text("invalid owner")
        self.write_skill(default, "gamma", "name: gamma\ndescription: Healthy")
        checkout = self.git(repo, "checkout", "--detach", "HEAD")
        self.assertIn("Claude project hook failed", checkout.stderr)
        self.assertEqual(
            os.readlink(repo / ".claude" / "skills" / "gamma"), str(default / "gamma")
        )

        self.make_set(self.root, "other")
        self.write_skill(other, "alpha", "name: other\ndescription: Collision")
        with_collision, checkout = self.add_detached_worktree(repo, "colliding-source")
        self.assertIn("'alpha' conflicts between project skillsets", checkout.stderr)
        self.assertFalse((with_collision / ".claude").exists())
        self.assertEqual(registration.read_bytes(), before)

    def _check_claude_checkout_with_unavailable_sources(
        self, repo, other, alpha, registration, before
    ):
        invalid_skill = other / "symlink"
        invalid_skill.symlink_to(alpha)
        with_invalid_source, checkout = self.add_detached_worktree(
            repo, "invalid-source"
        )
        self.assertIn(
            f"Claude Code skill source must not be a symlink: {invalid_skill}",
            checkout.stderr,
        )
        self.assertIn("Claude project hook failed", checkout.stderr)
        self.assertEqual(
            os.readlink(with_invalid_source / ".claude" / "skills" / "alpha"),
            str(alpha),
        )
        self.assertFalse(
            os.path.lexists(with_invalid_source / ".claude" / "skills" / "beta")
        )
        self.assertFalse(
            os.path.lexists(with_invalid_source / ".claude" / ".skillsets" / "other")
        )
        self.assertEqual(registration.read_bytes(), before)

        shutil.rmtree(other.parent)
        with_missing_source, checkout = self.add_detached_worktree(
            repo, "missing-source"
        )
        self.assertIn("Claude project hook failed", checkout.stderr)
        self.assertEqual(
            os.readlink(with_missing_source / ".claude" / "skills" / "alpha"),
            str(alpha),
        )
        self.assertEqual(registration.read_bytes(), before)

    def test_claude_and_codex_project_hooks_coexist_with_independent_teardown(self):
        from skillset import project

        repo = self.new_claude_project_repo()
        source = self.make_set(self.root, "personal") / "skills"
        alpha = self.write_skill(source, "alpha", "name: alpha\ndescription: Alpha")
        codex_registration = repo / ".git" / "project-skillsets.json"
        claude_registration = repo / ".git" / "claude-project-skillsets.json"

        self.assert_cli_ok(self.project_operation("enable", "default", repo))
        codex_before = codex_registration.read_bytes()
        self.assert_cli_ok(
            self.run_cli_in_process("claude", "enable", "personal", cwd=repo)
        )
        self.assert_cli_ok(self.claude_project(repo, "enable", "personal"))
        claude_before = claude_registration.read_bytes()
        self.assertEqual(
            self.git(
                repo, "config", "--local", "--get", "hook.skillset-project.command"
            ).stdout.rstrip("\n"),
            project.HOOK_COMMAND,
        )
        self._assert_named_checkout_hooks(
            repo, "skillset-project", "skillset-claude-project"
        )
        self._check_project_hooks_on_new_worktree(
            repo, "both", alpha, claude_enabled=True, codex_enabled=True
        )

        self.assert_cli_ok(self.claude_project(repo, "disable", "personal"))
        self.assertEqual(codex_registration.read_bytes(), codex_before)
        self.assertEqual(
            os.readlink(self.home / ".claude" / "skills" / "alpha"), str(alpha)
        )
        self._assert_named_checkout_hooks(repo, "skillset-project")
        self._check_project_hooks_on_new_worktree(
            repo, "just-codex", alpha, claude_enabled=False, codex_enabled=True
        )
        self.assert_cli_ok(self.claude_project(repo, "enable", "personal"))
        self.assert_cli_ok(self.project_operation("disable", "default", repo))
        self.assertEqual(claude_registration.read_bytes(), claude_before)
        self._assert_named_checkout_hooks(repo, "skillset-claude-project")
        self._check_project_hooks_on_new_worktree(
            repo, "just-claude", alpha, claude_enabled=True, codex_enabled=False
        )

    def _assert_named_checkout_hooks(self, repo, *names):
        hooks = self.git(
            repo,
            "hook",
            "list",
            "-z",
            "--show-scope",
            "post-checkout",
            check=bool(names),
        )
        self.assertEqual(
            set(hooks.stdout.split("\0")) - {""}, {f"local\t{name}" for name in names}
        )

    def _check_project_hooks_on_new_worktree(
        self, repo, name, alpha, *, claude_enabled, codex_enabled
    ):
        worktree, checkout = self.add_detached_worktree(repo, name)
        self.assertNotIn("skillset:", checkout.stderr)
        codex_link = worktree / ".codex" / "skills" / "default"
        claude_link = worktree / ".claude" / "skills" / "alpha"
        self.assertEqual(codex_link.is_symlink(), codex_enabled)
        self.assertEqual(claude_link.is_symlink(), claude_enabled)
        if claude_enabled:
            self.assertEqual(os.readlink(claude_link), str(alpha))

    def test_claude_project_scope_flags_are_mutually_exclusive(self):
        before = self.filesystem_snapshot(self.home)
        for arguments in (("enable", "default"), ("disable", "default"), ("list",)):
            for scope in ("--global", "--local", "-g", "-l"):
                result = self.claude_project(self.home, *arguments, scope)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("not allowed with argument", result.stderr)
        self.assertEqual(self.filesystem_snapshot(self.home), before)
