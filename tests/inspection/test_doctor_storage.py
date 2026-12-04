import json
import os

from tests.support import SkillsetTestCase


class DoctorStorageTests(SkillsetTestCase):
    def test_doctor_rejects_symlinked_skillsets_before_descendant_access(self):
        skillsets, external_skillsets = self._make_symlinked_doctor_skillsets()

        descendant_accessed = self.sandbox / "doctor-skillsets-descendant-accessed"
        descendant_prefix = str(skillsets) + os.sep
        fault = self.fault_environment(
            f"""
            import os
            from pathlib import Path
            marker = Path({str(descendant_accessed)!r})
            descendant_prefix = {descendant_prefix!r}
            original_lstat = os.lstat
            original_iterdir = Path.iterdir
            def guarded_lstat(path, *args, **kwargs):
                candidate = os.fsdecode(os.fspath(path))
                if candidate.startswith(descendant_prefix):
                    marker.write_text(candidate, encoding="utf-8")
                return original_lstat(path, *args, **kwargs)
            def guarded_iterdir(path, *args, **kwargs):
                candidate = os.fsdecode(os.fspath(path))
                if candidate == descendant_prefix.rstrip(os.sep):
                    marker.write_text(candidate, encoding="utf-8")
                return original_iterdir(path, *args, **kwargs)
            os.lstat = guarded_lstat
            Path.iterdir = guarded_iterdir
            """
        )
        home_before = self.filesystem_snapshot(self.home)
        external_before = self.filesystem_snapshot(external_skillsets)

        result = self.run_cli("doctor", extra_environment=fault)

        self.assert_refused(result)
        self.assertEqual(result.stdout, "")
        self.assertEqual(
            self.doctor_findings(result, "error"),
            [
                f"skillset: error: skillsets directory symlink is not allowed: {skillsets}"
            ],
        )
        self.assertEqual(self.doctor_findings(result, "warning"), [])
        self.assertNotIn("external-sentinel", result.stdout + result.stderr)
        self.assertNotIn("metadata beyond", result.stdout + result.stderr)
        self.assertFalse(
            descendant_accessed.exists(),
            "doctor inspected a descendant beneath the symlinked skillsets container",
        )
        self.assertEqual(self.filesystem_snapshot(self.home), home_before)
        self.assertEqual(self.filesystem_snapshot(external_skillsets), external_before)

    def _make_symlinked_doctor_skillsets(self):
        external_skillsets = self.sandbox / "external-skillsets"
        default = external_skillsets / "default"
        (default / "skills").mkdir(parents=True)
        self.write_skill(
            default / "skills",
            "external-sentinel",
            "name: external-sentinel\n"
            "description: metadata beyond the skillsets container boundary",
        )
        self.write_lock(
            default / ".skill-lock.json",
            {
                "version": 3,
                "skills": {"external-sentinel": {}},
                "dismissed": {},
            },
        )

        self.root.mkdir()
        (self.root / ".skillset.lock").write_text("", encoding="utf-8")
        skillsets = self.root / "skillsets"
        skillsets.symlink_to(external_skillsets, target_is_directory=True)
        (self.root / "active").symlink_to("skillsets/default")
        (self.root / "skills").symlink_to("active/skills")
        (self.root / ".skill-lock.json").symlink_to("active/.skill-lock.json")
        return skillsets, external_skillsets

    def test_doctor_rejects_mismatched_configured_link_before_descendant_access(self):
        configured = self.sandbox / "configured-doctor-source"
        configured.mkdir()
        mismatched = self.sandbox / "mismatched-doctor-source"
        default = mismatched / "default"
        (default / "skills").mkdir(parents=True)
        self.write_skill(
            default / "skills",
            "external-sentinel",
            "name: external-sentinel\n"
            "description: metadata beyond a mismatched configured link",
        )
        self.write_lock(default / ".skill-lock.json")
        self.write_config(self.home, configured)
        (self.root / ".skillset.lock").write_text("", encoding="utf-8")
        skillsets = self.root / "skillsets"
        skillsets.symlink_to(mismatched, target_is_directory=True)
        (self.root / "active").symlink_to("skillsets/default")
        (self.root / "skills").symlink_to("active/skills")
        (self.root / ".skill-lock.json").symlink_to("active/.skill-lock.json")

        descendant_accessed = self.sandbox / "configured-link-descendant-accessed"
        descendant_prefix = str(skillsets) + os.sep
        fault = self._record_doctor_skillsets_descendant_access(
            descendant_accessed, descendant_prefix
        )
        home_before = self.filesystem_snapshot(self.home)
        configured_before = self.filesystem_snapshot(configured)
        mismatched_before = self.filesystem_snapshot(mismatched)

        result = self.run_cli("doctor", extra_environment=fault)

        self.assert_refused(result)
        self.assertIn(
            "configured skillsets link is noncanonical", result.stdout + result.stderr
        )
        self.assertNotIn("external-sentinel", result.stdout + result.stderr)
        self.assertNotIn("metadata beyond", result.stdout + result.stderr)
        self.assertFalse(descendant_accessed.exists())
        self.assertEqual(self.filesystem_snapshot(self.home), home_before)
        self.assertEqual(self.filesystem_snapshot(configured), configured_before)
        self.assertEqual(self.filesystem_snapshot(mismatched), mismatched_before)

    def test_doctor_rejects_structurally_invalid_configured_links_without_source_access(
        self,
    ):
        external = self.sandbox / "configured-link-structure-source"
        default = external / "default"
        (default / "skills").mkdir(parents=True)
        self.write_lock(default / ".skill-lock.json")
        source_prefix = str(external) + os.sep
        cases = (
            ("missing", None, "configured skillsets link is missing"),
            ("directory", "directory", "configured skillsets link must be a symlink"),
            ("file", "file", "configured skillsets link must be a symlink"),
        )

        self._check_configured_link_structure_cases(external, source_prefix, cases)

    def _check_configured_link_structure_cases(self, external, source_prefix, cases):
        for index, (label, entry_kind, expected) in enumerate(cases):
            with self.subTest(label=label):
                home = self.new_home(f"configured-link-structure-{index}")
                root = home / ".agents"
                self.write_config(home, external)
                (root / ".skillset.lock").write_text("", encoding="utf-8")
                skillsets = root / "skillsets"
                if entry_kind == "directory":
                    skillsets.mkdir()
                elif entry_kind == "file":
                    skillsets.write_text("not a link\n", encoding="utf-8")
                (root / "active").symlink_to("skillsets/default")
                (root / "skills").symlink_to("active/skills")
                (root / ".skill-lock.json").symlink_to("active/.skill-lock.json")

                descendant_accessed = (
                    self.sandbox / f"configured-structure-descendant-{index}"
                )
                fault = self._record_doctor_configured_source_access(
                    descendant_accessed, external, source_prefix
                )
                home_before = self.filesystem_snapshot(home)
                external_before = self.filesystem_snapshot(external)

                result = self.run_cli("doctor", home=home, extra_environment=fault)

                self.assert_refused(result)
                errors = self.doctor_findings(result, "error")
                self.assertEqual(len(errors), 1, errors)
                self.assertIn(expected, errors[0])
                self.assertEqual(self.doctor_findings(result, "warning"), [])
                self.assertFalse(
                    descendant_accessed.exists(),
                    "doctor inspected the configured source after link rejection",
                )
                self.assertEqual(self.filesystem_snapshot(home), home_before)
                self.assertEqual(self.filesystem_snapshot(external), external_before)

    def _record_doctor_configured_source_access(
        self, descendant_accessed, external, source_prefix
    ):
        return self.fault_environment(
            f"""
            import os
            from pathlib import Path
            marker = Path({str(descendant_accessed)!r})
            source = {str(external)!r}
            source_prefix = {source_prefix!r}
            original_lstat = os.lstat
            original_iterdir = Path.iterdir
            def guarded_lstat(path, *args, **kwargs):
                candidate = os.fsdecode(os.fspath(path))
                if candidate.startswith(source_prefix):
                    marker.write_text(candidate, encoding="utf-8")
                return original_lstat(path, *args, **kwargs)
            def guarded_iterdir(path, *args, **kwargs):
                candidate = os.fsdecode(os.fspath(path))
                if candidate == source:
                    marker.write_text(candidate, encoding="utf-8")
                return original_iterdir(path, *args, **kwargs)
            os.lstat = guarded_lstat
            Path.iterdir = guarded_iterdir
            """
        )

    def test_doctor_reports_configured_link_permission_failures_without_source_access(
        self,
    ):
        external = self.sandbox / "configured-link-permission-source"
        default = external / "default"
        (default / "skills").mkdir(parents=True)
        self.write_lock(default / ".skill-lock.json")
        source_prefix = str(external) + os.sep
        cases = (
            ("lstat", "could not inspect skillsets directory"),
            ("readlink", "could not read configured skillsets link"),
        )

        for index, (failure, expected) in enumerate(cases):
            with self.subTest(failure=failure):
                home = self.new_home(f"configured-link-permission-{index}")
                root = home / ".agents"
                self.write_config(home, external)
                (root / ".skillset.lock").write_text("", encoding="utf-8")
                skillsets = root / "skillsets"
                skillsets.symlink_to(external, target_is_directory=True)
                (root / "active").symlink_to("skillsets/default")
                (root / "skills").symlink_to("active/skills")
                (root / ".skill-lock.json").symlink_to("active/.skill-lock.json")

                descendant_accessed = (
                    self.sandbox / f"configured-permission-descendant-{index}"
                )
                fault = self._fail_doctor_configured_link_access(
                    failure, descendant_accessed, skillsets, external, source_prefix
                )
                home_before = self.filesystem_snapshot(home)
                external_before = self.filesystem_snapshot(external)

                result = self.run_cli("doctor", home=home, extra_environment=fault)

                self.assert_refused(result)
                errors = self.doctor_findings(result, "error")
                self.assertEqual(len(errors), 1, errors)
                self.assertIn(expected, errors[0])
                self.assertIn("Permission denied", errors[0])
                self.assertEqual(self.doctor_findings(result, "warning"), [])
                self.assertFalse(
                    descendant_accessed.exists(),
                    "doctor inspected the configured source after permission failure",
                )
                self.assertEqual(self.filesystem_snapshot(home), home_before)
                self.assertEqual(self.filesystem_snapshot(external), external_before)

    def _fail_doctor_configured_link_access(
        self, failure, descendant_accessed, skillsets, external, source_prefix
    ):
        return self.fault_environment(f"""
            import errno
            import os
            from pathlib import Path
            failure = {failure!r}
            marker = Path({str(descendant_accessed)!r})
            link = {str(skillsets)!r}
            source = {str(external)!r}
            source_prefix = {source_prefix!r}
            original_lstat = os.lstat
            original_readlink = os.readlink
            original_path_lstat = Path.lstat
            original_iterdir = Path.iterdir
            def guard_lstat(original):
                def guarded(path, *args, **kwargs):
                    candidate = os.fsdecode(os.fspath(path))
                    if candidate == link and failure == "lstat":
                        raise PermissionError(
                            errno.EACCES, os.strerror(errno.EACCES), candidate
                        )
                    if candidate.startswith(source_prefix):
                        marker.write_text(candidate, encoding="utf-8")
                    return original(path, *args, **kwargs)
                return guarded
            def guarded_readlink(path, *args, **kwargs):
                candidate = os.fsdecode(os.fspath(path))
                if candidate == link and failure == "readlink":
                    raise PermissionError(
                        errno.EACCES, os.strerror(errno.EACCES), candidate
                    )
                return original_readlink(path, *args, **kwargs)
            def guarded_iterdir(path, *args, **kwargs):
                candidate = os.fsdecode(os.fspath(path))
                if candidate == source:
                    marker.write_text(candidate, encoding="utf-8")
                return original_iterdir(path, *args, **kwargs)
            os.lstat = guard_lstat(original_lstat)
            os.readlink = guarded_readlink
            Path.lstat = guard_lstat(original_path_lstat)
            Path.iterdir = guarded_iterdir
            """)

    def test_doctor_rejects_invalid_config_before_skillsets_descendant_access(self):
        external = self._make_invalid_doctor_config_source()
        cases = (
            ("malformed", "{not json\n", "invalid config"),
            (
                "wrong-version",
                json.dumps({"version": 2, "skillsets_directory": str(external)}) + "\n",
                "integer version 1",
            ),
        )

        self._check_invalid_doctor_config_cases(external, cases)

    def _check_invalid_doctor_config_cases(self, external, cases):
        for index, (label, raw_config, expected) in enumerate(cases):
            with self.subTest(label=label):
                home = self.new_home(f"invalid-doctor-config-{index}")
                root = home / ".agents"
                self.write_config(home, external, raw=raw_config)
                (root / ".skillset.lock").write_text("", encoding="utf-8")
                skillsets = root / "skillsets"
                skillsets.symlink_to(external, target_is_directory=True)
                (root / "active").symlink_to("skillsets/default")
                (root / "skills").symlink_to("active/skills")
                (root / ".skill-lock.json").symlink_to("active/.skill-lock.json")

                descendant_accessed = (
                    self.sandbox / f"invalid-config-descendant-accessed-{index}"
                )
                descendant_prefix = str(skillsets) + os.sep
                fault = self._record_doctor_skillsets_descendant_access(
                    descendant_accessed, descendant_prefix
                )
                home_before = self.filesystem_snapshot(home)
                external_before = self.filesystem_snapshot(external)

                result = self.run_cli("doctor", home=home, extra_environment=fault)

                self.assert_refused(result)
                errors = self.doctor_findings(result, "error")
                self.assertEqual(len(errors), 1, errors)
                self.assertIn(expected, errors[0])
                self.assertNotIn("external-sentinel", result.stdout + result.stderr)
                self.assertNotIn("metadata beyond", result.stdout + result.stderr)
                self.assertFalse(
                    descendant_accessed.exists(),
                    "doctor inspected a descendant with invalid configuration",
                )
                self.assertEqual(self.filesystem_snapshot(home), home_before)
                self.assertEqual(self.filesystem_snapshot(external), external_before)

    def _make_invalid_doctor_config_source(self):
        external = self.sandbox / "invalid-config-doctor-source"
        default = external / "default"
        (default / "skills").mkdir(parents=True)
        self.write_skill(
            default / "skills",
            "external-sentinel",
            "name: external-sentinel\n"
            "description: metadata beyond an invalid configuration",
        )
        self.write_lock(default / ".skill-lock.json")
        return external

    def _record_doctor_skillsets_descendant_access(
        self, descendant_accessed, descendant_prefix
    ):
        return self.fault_environment(
            f"""
            import os
            from pathlib import Path
            marker = Path({str(descendant_accessed)!r})
            descendant_prefix = {descendant_prefix!r}
            original_lstat = os.lstat
            original_iterdir = Path.iterdir
            def guarded_lstat(path, *args, **kwargs):
                candidate = os.fsdecode(os.fspath(path))
                if candidate.startswith(descendant_prefix):
                    marker.write_text(candidate, encoding="utf-8")
                return original_lstat(path, *args, **kwargs)
            def guarded_iterdir(path, *args, **kwargs):
                candidate = os.fsdecode(os.fspath(path))
                if candidate == descendant_prefix.rstrip(os.sep):
                    marker.write_text(candidate, encoding="utf-8")
                return original_iterdir(path, *args, **kwargs)
            os.lstat = guarded_lstat
            Path.iterdir = guarded_iterdir
            """
        )
