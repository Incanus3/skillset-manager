import os
import shutil

from tests.support import SkillsetTestCase


class FlatProjectionTestCase(SkillsetTestCase):
    def _check_local_enable_reconciliation(self, product):
        self.initialize()
        personal = self.make_set(self.root, "personal")
        skills = personal / "skills"
        alpha = self.write_skill(
            skills,
            "alpha",
            """
            name: alpha
            description: Alpha
        """,
        )
        beta = self.write_skill(
            skills,
            "beta",
            """
            name: beta
            description: Beta
        """,
        )
        project = self.sandbox / f"project-{product}"
        project.mkdir()

        first = self.run_cli_in_process(
            product, "enable", "personal", "-l", cwd=project
        )
        local = project / f".{product}"
        registration = local / ".skillsets" / "personal"
        alpha_link = local / "skills" / "alpha"
        beta_link = local / "skills" / "beta"
        identities = {
            path: path.lstat().st_ino for path in (registration, alpha_link, beta_link)
        }
        second = self.run_cli_in_process(
            product, "enable", "--local", "personal", cwd=project
        )

        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual({path: path.lstat().st_ino for path in identities}, identities)
        self.assertFalse((self.home / f".{product}").exists())

        self._check_local_enable_after_source_changes(
            product, project, skills, alpha, beta
        )

    def _check_local_enable_after_source_changes(
        self, product, project, skills, alpha, beta
    ):
        local = project / f".{product}"
        alpha_link = local / "skills" / "alpha"
        beta_link = local / "skills" / "beta"
        gamma = self.write_skill(
            skills,
            "gamma",
            """
            name: gamma
            description: Gamma
        """,
        )
        shutil.rmtree(beta)
        reconciled = self.run_cli_in_process(
            product, "enable", "personal", "--local", cwd=project
        )
        global_list = self.run_cli_in_process(product, "list", "--global", cwd=project)
        local_list = self.run_cli_in_process(product, "list", "--local", cwd=project)
        combined = self.run_cli_in_process(product, "list", cwd=project)

        self.assertEqual(reconciled.returncode, 0, reconciled.stderr)
        self.assertEqual(os.readlink(alpha_link), str(alpha))
        self.assertFalse(os.path.lexists(beta_link))
        self.assertEqual(os.readlink(local / "skills" / "gamma"), str(gamma))
        self.assertEqual(global_list.stdout, "")
        self.assertEqual(local_list.stdout, "personal\n")
        self.assertEqual(combined.stdout, "[l] personal\n")

    def _check_projection_scope_collisions(self, product):
        for index, first_scope in enumerate(("global", "local")):
            with self.subTest(first_scope=first_scope):
                self._assert_projection_scope_collision(product, index, first_scope)

    def _assert_projection_scope_collision(self, product, index, first_scope):
        home = self.new_home(f"{product}-cross-scope-enable-{index}")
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
        project = self.sandbox / f"{product}-cross-scope-project-{index}"
        project.mkdir()
        global_args = (product, "enable", "default")
        local_args = (product, "enable", "project", "--local")
        if first_scope == "global":
            first_args, second_args = global_args, local_args
            existing_root, blocked_root = home, project
        else:
            first_args, second_args = local_args, global_args
            existing_root, blocked_root = project, home
        first = self.run_cli_in_process(*first_args, home=home, cwd=project)
        before = self.filesystem_snapshot(existing_root)
        refused = self.run_cli_in_process(*second_args, home=home, cwd=project)
        self.assertFalse((blocked_root / f".{product}").exists())
        self.assertEqual(self.filesystem_snapshot(existing_root), before)

        self.assertEqual(first.returncode, 0, first.stderr)
        self.assert_refused(refused)
        self.assertIn(
            "skill name 'shared' conflicts across global and local scopes",
            refused.stderr,
        )

    def _check_list_rejects_cross_scope_masking(self, product):
        home = self.new_home(f"{product}-cross-scope-list")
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
        project = self.sandbox / f"{product}-cross-scope-list-project"
        elsewhere = self.sandbox / f"{product}-cross-scope-list-elsewhere"
        project.mkdir()
        elsewhere.mkdir()
        local_enabled = self.run_cli_in_process(
            product,
            "enable",
            "project",
            "--local",
            home=home,
            cwd=project,
        )
        global_enabled = self.run_cli_in_process(
            product,
            "enable",
            "default",
            home=home,
            cwd=elsewhere,
        )

        self.assertEqual(local_enabled.returncode, 0, local_enabled.stderr)
        self.assertEqual(global_enabled.returncode, 0, global_enabled.stderr)
        self._assert_masked_scope_list_refused(product, home, project)

    def _assert_masked_scope_list_refused(self, product, home, project):
        for arguments in (
            (product, "list"),
            (product, "list", "--global"),
            (product, "list", "--local"),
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

    def _assert_enable_refuses_source_symlink(self, product):
        home = self.new_home(f"{product}-source-symlink")
        root = self.make_managed_layout(home)
        (root / ".skillset.lock").touch()
        source = root / "skillsets" / "default" / "skills"
        (source / "linked").symlink_to(self.sandbox)
        before = self.filesystem_snapshot(home)

        result = self.run_cli_in_process(product, "enable", "default", home=home)

        self.assert_refused(result)
        self.assertIn("must not be a symlink", result.stderr)
        self.assertEqual(self.filesystem_snapshot(home), before)
        self.assertFalse((home / f".{product}").exists())

    def _check_projection_roots_inside_source(self, product):
        for index, nested in enumerate((False, True)):
            with self.subTest(nested=nested):
                home = self.new_home(f"{product}-source-overlap-{index}")
                root = self.make_managed_layout(home)
                (root / ".skillset.lock").touch()
                source = root / "skillsets" / "default" / "skills"
                alpha = self.write_skill(
                    source,
                    "alpha",
                    """
                    name: alpha
                    description: Alpha
                """,
                )
                working_directory = alpha if nested else source
                before = self.filesystem_snapshot(home)

                result = self.run_cli_in_process(
                    product,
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
                self.assertFalse(os.path.lexists(working_directory / f".{product}"))

        self._check_projection_root_through_home_alias(product)

    def _check_projection_root_through_home_alias(self, product):
        physical_parent = self.sandbox / f"{product}-source-physical"
        physical_home = physical_parent / "home"
        physical_home.mkdir(parents=True)
        alias_parent = self.sandbox / f"{product}-source-alias"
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
            product,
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
        self.assertFalse(os.path.lexists(source / f".{product}"))

    def _check_projection_creation_interrupts(self, product):
        for directory_name in (f".{product}", "skills", ".skillsets"):
            for phase in ("before", "after"):
                with self.subTest(directory=directory_name, phase=phase):
                    self._assert_projection_creation_interrupt(
                        product, directory_name, phase
                    )

    def _assert_projection_creation_interrupt(self, product, directory_name, phase):
        suffix = directory_name.replace(".", "dot")
        home = self.new_home(f"{product}-mkdir-{suffix}-{phase}")
        root = self.initialize(home=home)
        source = root / "skillsets" / "default" / "skills"
        self.write_skill(
            source,
            "alpha",
            "name: alpha\ndescription: Alpha",
        )
        projection = home / f".{product}"
        target = (
            projection
            if directory_name == projection.name
            else projection / directory_name
        )
        fault = self._projection_directory_interrupt_fault(
            projection, directory_name, phase
        )

        interrupted = self.run_cli(
            product,
            "enable",
            "default",
            home=home,
            extra_environment=fault,
        )

        self._assert_projection_creation_diagnostic(
            interrupted,
            product,
            projection,
            source,
            directory_name,
            phase,
            target,
        )

        self._assert_projection_enable_recovers(product, home, projection)

    def _assert_projection_creation_diagnostic(
        self, interrupted, product, projection, source, directory_name, phase, target
    ):
        self.assertEqual(interrupted.returncode, 130, interrupted.stderr)
        if directory_name == projection.name and phase == "before":
            self.assertEqual(interrupted.stderr, "skillset: interrupted\n")
            self.assertFalse(os.path.lexists(projection))
        else:
            self.assertIn(
                str(projection / ".skillsets" / "default"),
                interrupted.stderr,
            )
            self.assertIn(str(source), interrupted.stderr)
            self.assertIn(str(projection / "skills"), interrupted.stderr)
            self.assertIn(
                f"skillset {product} enable default",
                interrupted.stderr,
            )
            self.assertTrue(projection.is_dir())
        if phase == "after":
            self.assertTrue(target.is_dir())

    def _assert_projection_enable_recovers(self, product, home, projection):
        recovered = self.run_cli(product, "enable", "default", home=home)
        self.assertEqual(recovered.returncode, 0, recovered.stderr)
        self.assertTrue((projection / "skills" / "alpha").is_symlink())

    def _projection_directory_interrupt_fault(self, projection, directory_name, phase):
        return self.fault_environment(f"""
            import os
            original_mkdir = os.mkdir
            interrupted = False
            def interrupt_directory_creation(path, *args, **kwargs):
                global interrupted
                matches = (
                    os.fspath(path) == {str(projection)!r}
                    if {directory_name == projection.name!r}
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

    def _check_projection_inspection_failures(self, product, display_name):
        self.initialize()
        source = self.root / "skillsets" / "default" / "skills"
        self.write_skill(source, "alpha", "name: alpha\ndescription: Alpha")
        self.assertEqual(self.run_cli(product, "enable", "default").returncode, 0)
        before = self.filesystem_snapshot(self.home)
        faults = self._projection_inspection_failure_scripts()
        for index, source_fault in enumerate(faults):
            with self.subTest(inspection=index):
                fault = self.fault_environment(source_fault)
                result = self.run_cli(
                    product, "disable", "default", extra_environment=fault
                )
                self.assert_refused(result)
                self.assertIn(
                    f"could not inspect {display_name} entry 'alpha'",
                    result.stderr,
                )
                self.assertEqual(self.filesystem_snapshot(self.home), before)

        readlink_fault = self.fault_environment(faults[1])
        for arguments in (
            (product, "enable", "default"),
            (product, "list"),
        ):
            with self.subTest(command=arguments[1]):
                result = self.run_cli(*arguments, extra_environment=readlink_fault)
                self.assert_refused(result)
                self.assertIn(
                    f"could not inspect {display_name} entry 'alpha'",
                    result.stderr,
                )
                self.assertEqual(self.filesystem_snapshot(self.home), before)

    def _projection_inspection_failure_scripts(self):
        return (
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

    def _assert_disable_recovers_after_projection_check_failure(
        self, product, projected, registration
    ):
        self.assertEqual(self.run_cli(product, "enable", "default").returncode, 0)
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
            product,
            "disable",
            "default",
            extra_environment=verification_failure,
        )

        self.assert_refused(failed)
        self.assertIn(f"skillset {product} disable default", failed.stderr)
        self.assertFalse(os.path.lexists(projected))
        self.assertFalse(os.path.lexists(registration))
        recovered = self.run_cli(product, "disable", "default")
        self.assertEqual(recovered.returncode, 0, recovered.stderr)
