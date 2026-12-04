import os

from tests.support import SkillsetTestCase


class ClaudeProjectStorageTests(SkillsetTestCase):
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
        for link, target in (
            (registration, legacy_source),
            (alpha, legacy_source / "alpha"),
        ):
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
                    repo,
                    "disable",
                    "default",
                    diagnostic=diagnostic,
                    snapshot_root=repo,
                )

        link.unlink()
        link.symlink_to(source / "alpha")
        config.write_text("{")
        self.assert_cli_ok(self.claude_project(repo, "disable", "default"))
        self.assertFalse(os.path.lexists(link))
        self.assertTrue(unrelated.is_symlink())
        self.assertFalse((repo / ".git" / "claude-project-skillsets.json").exists())
