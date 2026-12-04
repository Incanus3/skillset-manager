import json
import os

from tests.support import EMPTY_LOCK, SkillsetTestCase


class DoctorRepairTests(SkillsetTestCase):
    def test_doctor_fix_creates_a_missing_empty_skillset_lockfile_after_confirmation(
        self,
    ):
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
        self.write_skill(
            skills,
            "existing",
            """
            name: existing
            description: retained without guessed lock metadata
        """,
        )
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

    def test_doctor_fix_restores_missing_configured_aliases_after_active_selection(
        self,
    ):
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

    def test_doctor_fix_keeps_missing_configured_aliases_when_active_selection_is_cancelled(
        self,
    ):
        external = self.sandbox / "configured-skillsets"
        (external / "default" / "skills").mkdir(parents=True)
        self.write_lock(external / "default" / ".skill-lock.json")
        self.write_config(self.home, external)
        before = self.filesystem_snapshot(self.home)

        result = self.run_cli("doctor", "--fix", input_text="\n")

        self.assert_refused(result)
        self.assertIn("Select the active skillset to restore:", result.stderr)
        self.assertEqual(self.filesystem_snapshot(self.home), before)

    def test_doctor_fix_completes_verified_interrupted_manual_activation(self):
        self.initialize()
        self.assertEqual(self.run_cli("create", "--manual", "personal").returncode, 0)
        fault = self.fault_environment(f"""
            import os
            target = {str(self.root / "active")!r}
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
        self.assertEqual(
            os.readlink(self.root / ".skill-lock.json"), "active/.skill-lock.json"
        )

        repaired = self.run_cli("doctor", "--fix", input_text="yes\n")
        self.assertEqual(repaired.returncode, 0, repaired.stderr)
        self.assertEqual(
            os.readlink(self.root / ".skill-lock.json"),
            "../.skillset-manual-empty-lock.json",
        )
        self.assertFalse(os.path.lexists(self.root / ".skillset-use.staging"))
