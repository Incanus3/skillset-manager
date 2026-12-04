import os
import shutil

from tests.projection.support import FlatProjectionTestCase


class AugmentProjectionTests(FlatProjectionTestCase):
    def test_augment_global_enable_flattens_skills_and_registers_the_set(self):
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

    def test_augment_local_enable_is_exact_scoped_idempotent_and_reconciles(self):
        self._check_local_enable_reconciliation("augment")

    def test_augment_lists_overlapping_global_and_local_registrations_and_deduplicates_home(
        self,
    ):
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

        self.assertEqual(combined.stdout, "[g] default\n[l] default\n")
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
        disabled = self.run_cli_in_process(
            "augment", "disable", "default", home=physical_home
        )
        after_disable = self.run_cli_in_process("augment", "list", home=physical_home)

        self.assertEqual(enabled.returncode, 0, enabled.stderr)
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertEqual(listed.stdout, "[g] default\n")
        self.assertEqual(disabled.returncode, 0, disabled.stderr)
        self.assertEqual(after_disable.stdout, "")

    def test_augment_enable_validates_scope_roots_before_deduplication(self):
        self.initialize()
        source = self.root / "skillsets" / "default" / "skills"
        self.write_skill(source, "alpha", "name: alpha\ndescription: Alpha")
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
        self._check_projection_scope_collisions("augment")

    def test_augment_list_rejects_cross_scope_masking(self):
        self._check_list_rejects_cross_scope_masking("augment")

    def test_augment_enable_refuses_source_symlinks_and_collisions_before_mutation(
        self,
    ):
        for index, collision_kind in enumerate(
            ("file", "directory", "relative", "absolute")
        ):
            with self.subTest(collision=collision_kind):
                home = self.new_home(f"augment-collision-{index}")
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

                result = self.run_cli_in_process(
                    "augment", "enable", "default", home=home
                )

                self.assert_refused(result)
                self.assertEqual(self.filesystem_snapshot(home), before)
                self.assertFalse(
                    os.path.lexists(home / ".augment" / ".skillsets" / "default")
                )

        self._assert_enable_refuses_source_symlink("augment")

    def test_augment_enable_ignores_compatible_root_collisions_without_mutation(self):
        self.initialize()
        source = self.root / "skillsets" / "default" / "skills"
        alpha = self.write_skill(
            source,
            "alpha",
            """
            name: alpha
            description: managed alpha
        """,
        )
        project = self.sandbox / "augment-compatible-root-project"
        project.mkdir()
        compatible_roots = (
            self.home / ".claude" / "skills",
            project / ".claude" / "skills",
            project / ".agents" / "skills",
        )
        for root in compatible_roots:
            root.mkdir(parents=True)
            self.write_skill(
                root,
                "alpha",
                """
                name: alpha
                description: compatible alpha
            """,
            )
        immutable_roots = compatible_roots + (self.home / ".agents",)
        before = {root: self.filesystem_snapshot(root) for root in immutable_roots}

        for scope, arguments, augment in (
            ("global", (), self.home / ".augment"),
            ("local", ("--local",), project / ".augment"),
        ):
            with self.subTest(scope=scope):
                enabled = self.run_cli_in_process(
                    "augment", "enable", "default", *arguments, cwd=project
                )

                self.assertEqual(enabled.returncode, 0, enabled.stderr)
                self.assertEqual(os.readlink(augment / "skills" / "alpha"), str(alpha))
                for root in immutable_roots:
                    self.assertEqual(self.filesystem_snapshot(root), before[root])

                disabled = self.run_cli_in_process(
                    "augment", "disable", "default", *arguments, cwd=project
                )

                self.assertEqual(disabled.returncode, 0, disabled.stderr)
                for root in immutable_roots:
                    self.assertEqual(self.filesystem_snapshot(root), before[root])

    def test_augment_local_enable_refuses_projection_roots_inside_source(self):
        self._check_projection_roots_inside_source("augment")

    def test_augment_ownership_requires_matching_basename_and_preserves_aliases(self):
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
        alpha = self.write_skill(
            source,
            "alpha",
            """
            name: alpha
            description: Alpha
        """,
        )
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

        conflict = self.write_skill(
            second,
            "alpha",
            """
            name: other-alpha
            description: Conflicting directory name
        """,
        )
        before = self.filesystem_snapshot(self.home / ".augment")
        refused = self.run_cli_in_process("augment", "enable", "second")
        self.assert_refused(refused)
        self.assertEqual(self.filesystem_snapshot(self.home / ".augment"), before)
        self.assertTrue(conflict.is_dir())

    def test_augment_list_reports_recognized_broken_registrations_without_mutation(
        self,
    ):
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

    def test_augment_list_ignores_an_unmanaged_skills_symlink_without_registrations(
        self,
    ):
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
                self.write_skill(external, "", "name: external\ndescription: external")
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
                    self.assertIn("repair the Auggie container first", result.stderr)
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
                    self.assertEqual(self.filesystem_snapshot(self.home), before)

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
            self.assertIn("Auggie registration state cannot be verified", result.stderr)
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
                fault = self._block_augment_registration_access(
                    registrations, registration, inaccessible
                )
                for arguments in (
                    ("rename", "personal", "renamed"),
                    ("remove", "personal", "--yes"),
                ):
                    result = self.run_cli(*arguments, extra_environment=fault)
                    self.assert_refused(result)
                    self.assertIn(f"cannot be verified at {blocker}", result.stderr)
                    self.assertEqual(self.filesystem_snapshot(self.home), before)

    def _block_augment_registration_access(
        self, registrations, registration, inaccessible
    ):
        return self.fault_environment(f"""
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
