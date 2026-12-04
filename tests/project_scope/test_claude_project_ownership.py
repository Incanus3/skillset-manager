import os
import shutil
from unittest import mock

from tests.support import SkillsetTestCase

from skillset.errors import OperationalError


class ClaudeProjectOwnershipTests(SkillsetTestCase):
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
            self.assertFalse(
                os.path.lexists(worktree / ".claude" / ".skillsets" / "personal")
            )
        self.assertTrue(handmade.is_dir())
        self.assertEqual(os.readlink(alias), str(alpha))
        self.assertFalse((repo / ".git" / "claude-project-skillsets.json").exists())

    def test_claude_project_disable_preserves_links_without_a_worktree_registration(
        self,
    ):
        repo = self.new_claude_project_repo()
        source = self.root / "skillsets" / "default" / "skills"
        alpha = self.write_skill(source, "alpha", "name: alpha\ndescription: Alpha")
        adopted = repo / ".claude" / "skills" / "alpha"
        adopted.parent.mkdir(parents=True)
        adopted.symlink_to(alpha)
        self.assert_cli_ok(
            self.run_cli_in_process("claude", "enable", "default", "--local", cwd=repo)
        )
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
        self.assert_cli_ok(
            self.run_cli_in_process(
                "claude", "disable", "default", "--local", cwd=projected
            )
        )

        unprojected, _ = self.add_detached_worktree(repo, "unprojected", checkout=False)
        local_states = {}
        for worktree in (projected, unprojected):
            enabled = self.run_cli_in_process(
                "claude", "enable", "default", "--local", cwd=worktree
            )
            self.assert_cli_ok(enabled)
            local_states[worktree] = self.filesystem_snapshot(worktree / ".claude")
            checkout = self.git(worktree, "checkout", "--detach", "HEAD")
            self.assertNotIn("skillset:", checkout.stderr)
            listed = self.run_cli_in_process(
                "claude", "list", cwd=worktree, extra_environment=self.git_environment()
            )
            self.assert_cli_ok(listed)
            self.assertEqual(listed.stdout, "[p-] default\n[l] default\n")

        after_other = self._check_other_claude_collection_preserves_local_state(
            repo, projected, unprojected, local_states
        )

        self.assert_cli_ok(self.claude_project(repo, "disable", "default"))
        self.assertFalse((repo / ".claude" / "skills" / "alpha").is_symlink())
        for worktree, before in after_other.items():
            self.assertEqual(self.filesystem_snapshot(worktree / ".claude"), before)

        enabled = self.assert_cli_ok(self.claude_project(repo, "enable", "default"))
        self.assert_cli_ok(self.claude_project(repo, "disable", "default"))
        for worktree in (repo, projected, unprojected):
            self.assertFalse(os.path.lexists(worktree / ".claude" / "skills" / "alpha"))

    def _check_other_claude_collection_preserves_local_state(
        self, repo, projected, unprojected, local_states
    ):
        other = self.make_set(self.root, "other") / "skills"
        self.write_skill(other, "beta", "name: beta\ndescription: Beta")
        self.assert_cli_ok(self.claude_project(repo, "enable", "other"))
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
        return after_other

    def test_local_enable_does_not_inherit_orphaned_claude_project_ownership(self):
        from skillset import claude

        repo = self.new_claude_project_repo()
        source = self.root / "skillsets" / "default" / "skills"
        alpha = self.write_skill(source, "alpha", "name: alpha\ndescription: Alpha")
        sibling, _ = self.add_detached_worktree(repo, "sibling")
        registration = repo / ".claude" / ".skillsets" / "default"
        owner = registration.parent / ".project" / registration.name
        original_create_link = claude.create_link

        def fail_worktree_registration(
            descriptor, name, targets, path, *args, **kwargs
        ):
            if path == registration:
                raise OperationalError(f"could not write registration: {path}")
            return original_create_link(
                descriptor, name, targets, path, *args, **kwargs
            )

        with mock.patch.object(
            claude, "create_link", side_effect=fail_worktree_registration
        ):
            refused = self.claude_project(repo, "enable", "default")
        self.assert_refused(refused)
        self.assertIn("could not write registration", refused.stderr)
        self.assertEqual(os.readlink(owner), str(source))
        self.assertFalse(os.path.lexists(registration))

        for worktree in (repo, sibling):
            enabled = self.run_cli_in_process(
                "claude", "enable", "default", "--local", cwd=worktree
            )
            self.assert_cli_ok(enabled)

        self.assert_cli_ok(self.claude_project(repo, "disable", "default"))
        self.assertEqual(os.readlink(registration), str(source))
        self.assertEqual(os.readlink(repo / ".claude" / "skills" / "alpha"), str(alpha))
        self.assertFalse(os.path.lexists(owner))
        self.assertFalse(
            os.path.lexists(sibling / ".claude" / ".skillsets" / "default")
        )
        self.assertFalse(os.path.lexists(sibling / ".claude" / "skills" / "alpha"))

    def test_claude_project_disable_recovers_after_local_registration_removal_fails(
        self,
    ):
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

        with mock.patch.object(
            claude, "unlink_link", side_effect=fail_registration_unlink
        ):
            refused = self.run_cli_in_process(
                "claude", "disable", "default", "--local", cwd=repo
            )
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
                backup = container.rename(
                    container.with_name(container.name + "-backup")
                )
                container.symlink_to(backup, target_is_directory=True)
                self.assert_claude_project_refused_without_changes(
                    repo,
                    "disable",
                    "default",
                    diagnostic=container,
                    snapshot_root=repo,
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
        disabled = self.run_cli_in_process(
            "claude", "disable", "default", "--local", cwd=repo
        )
        self.assert_refused(disabled)
        self.assertIn(str(owners), disabled.stderr)
        self.assertEqual(self.filesystem_snapshot(repo), before)

        # A partial project enable can leave only an owner marker behind.
        (registrations / "default").unlink()
        before = self.filesystem_snapshot(repo)
        enabled = self.run_cli_in_process(
            "claude", "enable", "default", "--local", cwd=repo
        )
        self.assert_refused(enabled)
        self.assertIn(str(owners), enabled.stderr)
        self.assertEqual(self.filesystem_snapshot(repo), before)

    def test_claude_project_disable_retains_owner_when_only_registration_is_missing(
        self,
    ):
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
            self.assertFalse(
                (
                    worktree / ".claude" / ".skillsets" / ".project" / "default"
                ).is_symlink()
            )
        self.assertFalse((repo / ".git" / "claude-project-skillsets.json").exists())

    def test_claude_project_disable_skips_unprojectable_worktree_without_ownership(
        self,
    ):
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
