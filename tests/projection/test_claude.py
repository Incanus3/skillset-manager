import os
import shutil

from tests.projection.support import FlatProjectionTestCase


class ClaudeProjectionTests(FlatProjectionTestCase):
    def test_claude_global_enable_flattens_skills_and_registers_the_set(self):
        self.initialize()
        personal = self.make_manual_set(self.root, "personal")
        skills = personal / "skills"
        alpha = self.write_skill(
            skills,
            "alpha-directory",
            """
            name: alpha
            description: Alpha skill
        """,
        )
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
        self._check_local_enable_reconciliation("claude")

    def test_claude_lists_overlapping_global_and_local_registrations_and_deduplicates_home(
        self,
    ):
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

        self.assertEqual(combined.stdout, "[g] default\n[l] default\n")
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
        self.write_skill(source, "alpha", "name: alpha\ndescription: Alpha")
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
        self._check_projection_scope_collisions("claude")

    def test_claude_list_rejects_cross_scope_masking(self):
        self._check_list_rejects_cross_scope_masking("claude")

    def test_claude_enable_refuses_source_symlinks_and_collisions_before_mutation(self):
        for index, collision_kind in enumerate(
            ("file", "directory", "relative", "absolute")
        ):
            with self.subTest(collision=collision_kind):
                home = self.new_home(f"claude-collision-{index}")
                root = self.make_managed_layout(home)
                (root / ".skillset.lock").touch()
                source = root / "skillsets" / "default" / "skills"
                self.write_skill(
                    source,
                    "alpha",
                    """
                    name: alpha
                    description: Alpha
                """,
                )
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

        self._assert_enable_refuses_source_symlink("claude")

    def test_claude_local_enable_refuses_projection_roots_inside_source(self):
        self._check_projection_roots_inside_source("claude")

    def test_claude_ownership_requires_matching_basename_and_preserves_aliases(self):
        self.initialize()
        source = self.root / "skillsets" / "default" / "skills"
        alpha = self.write_skill(
            source,
            "alpha",
            """
            name: alpha
            description: Alpha
        """,
        )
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
        alpha = self.write_skill(
            source,
            "alpha",
            """
            name: alpha
            description: Alpha
        """,
        )
        claude_skills = self.home / ".claude" / "skills"
        claude_skills.mkdir(parents=True)
        adopted = claude_skills / "alpha"
        adopted.symlink_to(str(alpha) + "///")
        inode = adopted.lstat().st_ino

        enabled = self.run_cli_in_process("claude", "enable", "default")

        self.assertEqual(enabled.returncode, 0, enabled.stderr)
        self.assertEqual(adopted.lstat().st_ino, inode)
        self.assertTrue((self.home / ".claude" / ".skillsets" / "default").is_symlink())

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

        conflict = self.write_skill(
            second,
            "alpha",
            """
            name: other-alpha
            description: Conflicting directory name
        """,
        )
        before = self.filesystem_snapshot(self.home / ".claude")
        refused = self.run_cli_in_process("claude", "enable", "second")
        self.assert_refused(refused)
        self.assertEqual(self.filesystem_snapshot(self.home / ".claude"), before)
        self.assertTrue(conflict.is_dir())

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
                    self.assertEqual(self.filesystem_snapshot(self.home), before)

    def test_malformed_claude_registration_reports_codex_blocker(self):
        self.initialize()
        self.make_set(self.root, "personal")
        self.assertEqual(
            self.run_cli_in_process("codex", "enable", "personal").returncode,
            0,
        )
        registration = self.home / ".claude" / ".skillsets" / "personal"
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
                    result = self.run_cli(*arguments, extra_environment=fault)
                    self.assert_refused(result)
                    self.assertIn(f"cannot be verified at {blocker}", result.stderr)
                    self.assertEqual(self.filesystem_snapshot(self.home), before)
