import os
import shutil

from tests.projection.support import FlatProjectionTestCase


class AugmentRecoveryTests(FlatProjectionTestCase):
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
        self.assertFalse(os.path.lexists(self.home / ".augment" / "skills" / "alpha"))
        self.assertFalse(
            os.path.lexists(self.home / ".augment" / ".skillsets" / "personal")
        )

    def test_augment_first_enable_classifies_directory_creation_interrupts(self):
        self._check_projection_creation_interrupts("augment")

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
        self.assertEqual(self.run_cli("augment", "enable", "default").returncode, 0)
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
        self.assertEqual(self.run_cli("augment", "enable", "default").returncode, 0)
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
        self.assertEqual(self.run_cli("augment", "enable", "default").returncode, 0)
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

        failed = self.run_cli("augment", "disable", "default", extra_environment=fault)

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
        self.assertEqual(self.run_cli("augment", "enable", "default").returncode, 0)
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
        self._check_projection_inspection_failures("augment", "Auggie")

    def test_augment_disable_recovers_after_registration_unlink(self):
        self.initialize()
        source = self.root / "skillsets" / "default" / "skills"
        self.write_skill(source, "alpha", "name: alpha\ndescription: Alpha")
        registration = self.home / ".augment" / ".skillsets" / "default"
        projected = self.home / ".augment" / "skills" / "alpha"

        self.assertEqual(self.run_cli("augment", "enable", "default").returncode, 0)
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

        self._assert_disable_recovers_after_projection_check_failure(
            "augment", projected, registration
        )
