import json
import os
from pathlib import Path

from tests.support import EMPTY_LOCK, SkillsetTestCase


class InitializationTests(SkillsetTestCase):
    def test_init_from_empty_state_creates_exact_layout(self):
        result = self.run_cli("init", "default")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_aliases(self.root, "default")
        self.assert_empty_set(self.root, "default")
        self.assertTrue((self.root / ".skillset.lock").is_file())

    def test_configured_external_directory_supports_complete_lifecycle(self):
        external = self.sandbox / "repository-skillsets"
        external.mkdir()
        self.write_config(self.home, external)

        initialized = self.run_cli_in_process("init", "default")
        created = self.run_cli_in_process("create", "experiment")
        activated = self.run_cli_in_process("use", "experiment")
        renamed = self.run_cli_in_process("rename", "default", "baseline")
        removed = self.run_cli_in_process("remove", "baseline", "--yes")
        codex_enabled = self.run_cli("codex", "enable", "experiment")
        codex_listed = self.run_cli("codex", "list")
        codex_disabled = self.run_cli("codex", "disable", "experiment")
        inspected = self.run_cli("doctor")

        self.assertEqual(initialized.returncode, 0, initialized.stderr)
        self.assertEqual(created.returncode, 0, created.stderr)
        self.assertEqual(activated.returncode, 0, activated.stderr)
        self.assertEqual(renamed.returncode, 0, renamed.stderr)
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertEqual(codex_enabled.returncode, 0, codex_enabled.stderr)
        self.assertEqual(codex_listed.stdout, "[g] experiment\n")
        self.assertEqual(codex_disabled.returncode, 0, codex_disabled.stderr)
        self.assertEqual(inspected.returncode, 0, inspected.stderr)
        self._assert_external_layout_after_lifecycle(external)

    def _assert_external_layout_after_lifecycle(self, external):
        self.assertTrue((self.root / "skillsets").is_symlink())
        self.assertEqual(os.readlink(self.root / "skillsets"), str(external))
        self.assert_empty_set(self.root, "experiment")
        self.assert_aliases(self.root, "experiment")
        self.assertEqual(self.run_cli_in_process("current").stdout, "experiment\n")
        self.assertEqual(self.run_cli_in_process("list").stdout, "* experiment\n")
        self.assertFalse(os.path.lexists(external / "default"))
        self.assertFalse(os.path.lexists(external / "baseline"))
        self.assertTrue((external / "experiment").is_dir())
        self.assertFalse(
            os.path.lexists(self.home / ".codex" / "skills" / "experiment")
        )

    def test_configured_init_accepts_other_valid_sets_and_refuses_name_collision(self):
        external = self.sandbox / "shared-skillsets"
        external.mkdir()
        external_root = self.sandbox / "external-root-view"
        external_root.mkdir()
        (external_root / "skillsets").symlink_to(external, target_is_directory=True)
        existing = self.make_set(external_root, "existing")
        marker = existing / "skills" / "keep"
        marker.write_bytes(b"unrelated")
        self.write_config(self.home, external)

        initialized = self.run_cli_in_process("init", "default")

        self.assertEqual(initialized.returncode, 0, initialized.stderr)
        self.assertEqual(marker.read_bytes(), b"unrelated")
        self.assertTrue((external / "default").is_dir())

        other_home = self.new_home("configured-collision")
        self.write_config(other_home, external)
        before = self.tree_contract_snapshot(external)
        collision = self.run_cli_in_process("init", "existing", home=other_home)

        self.assert_refused(collision)
        self.assertEqual(self.tree_contract_snapshot(external), before)
        self.assertFalse(os.path.lexists(other_home / ".agents" / "skillsets"))

    def test_configured_init_rejects_stale_create_staging_without_mutation(self):
        external = self.sandbox / "stale-staging-skillsets"
        staging = external / ".skillset-create-foo.staging"
        staging.mkdir(parents=True)
        marker = staging / "keep"
        marker.write_bytes(b"partially created data")
        self.write_config(self.home, external)
        (self.root / ".skillset.lock").write_text("", encoding="utf-8")
        home_before = self.filesystem_snapshot(self.home)
        external_before = self.filesystem_snapshot(external)

        result = self.run_cli_in_process("init", "default")

        self.assert_refused(result)
        self.assertIn(
            f"stale create staging path must be recovered: {staging}",
            result.stdout + result.stderr,
        )
        self.assertEqual(self.filesystem_snapshot(self.home), home_before)
        self.assertEqual(self.filesystem_snapshot(external), external_before)
        self.assertFalse(os.path.lexists(self.root / "skillsets"))

    def test_config_validation_rejects_noncanonical_or_untrusted_sources(self):
        real_source = self.sandbox / "real-config-source"
        real_source.mkdir()
        source_link = self.sandbox / "linked-config-source"
        source_link.symlink_to(real_source, target_is_directory=True)
        cases = self._invalid_skillsets_config_cases(real_source, source_link)
        for index, (label, value, raw, expected) in enumerate(cases):
            with self.subTest(label=label):
                home = self.new_home(f"invalid-config-{index}")
                self.write_config(home, real_source, value, raw=raw)
                before = self.tree_contract_snapshot(real_source)

                result = self.run_cli_in_process("init", "default", home=home)

                self.assert_refused(result)
                self.assertIn(expected, result.stdout + result.stderr)
                self.assertFalse(os.path.lexists(home / ".agents" / "skillsets"))
                self.assertEqual(self.tree_contract_snapshot(real_source), before)

        self._check_config_symlinks_and_nested_sources(real_source)

    def _invalid_skillsets_config_cases(self, real_source, source_link):
        cases = (
            ("malformed", None, "{not json\n", "invalid config"),
            (
                "extra-key",
                {
                    "version": 1,
                    "skillsets_directory": str(real_source),
                    "extra": True,
                },
                None,
                "exactly",
            ),
            (
                "wrong-version",
                {"version": 2, "skillsets_directory": str(real_source)},
                None,
                "integer version 1",
            ),
            (
                "relative",
                {"version": 1, "skillsets_directory": "relative/skillsets"},
                None,
                "normalized absolute path",
            ),
            (
                "nonnormalized",
                {
                    "version": 1,
                    "skillsets_directory": str(real_source / ".." / real_source.name),
                },
                None,
                "normalized absolute path",
            ),
            *self._unavailable_skillsets_config_cases(source_link),
        )
        return cases

    def _unavailable_skillsets_config_cases(self, source_link):
        return (
            (
                "missing",
                {
                    "version": 1,
                    "skillsets_directory": str(self.sandbox / "missing-source"),
                },
                None,
                "existing real directory",
            ),
            (
                "symlink-source",
                {"version": 1, "skillsets_directory": str(source_link)},
                None,
                "existing real directory",
            ),
        )

    def _check_config_symlinks_and_nested_sources(self, real_source):
        self._check_symlinked_config_is_rejected(real_source)

        nested_home = self.new_home("nested-config-source")
        nested_source = nested_home / ".agents" / "external"
        nested_source.mkdir(parents=True)
        self.write_config(nested_home, nested_source)

        result = self.run_cli_in_process("init", "default", home=nested_home)

        self.assert_refused(result)
        self.assertIn(
            "configured skillsets directory must be outside the managed root",
            result.stdout + result.stderr,
        )
        self.assertFalse(os.path.lexists(nested_home / ".agents" / "skillsets"))

        linked_parent_home = self.new_home("linked-parent-config-source")
        linked_parent_root = linked_parent_home / ".agents"
        nested_source = linked_parent_root / "external"
        nested_source.mkdir(parents=True)
        root_alias = self.sandbox / "managed-root-alias"
        root_alias.symlink_to(linked_parent_root, target_is_directory=True)
        linked_source = root_alias / "external"
        self.write_config(linked_parent_home, linked_source)

        result = self.run_cli_in_process("init", "default", home=linked_parent_home)

        self.assert_refused(result)
        self.assertIn(
            "configured skillsets directory must resolve outside the managed root",
            result.stdout + result.stderr,
        )
        self.assertFalse(os.path.lexists(linked_parent_root / "skillsets"))
        self.assertFalse(os.path.lexists(nested_source / "default"))

    def _check_symlinked_config_is_rejected(self, real_source):
        symlink_home = self.new_home("symlink-config")
        symlink_root = symlink_home / ".agents"
        symlink_root.mkdir()
        external_config = self.sandbox / "external-config.json"
        external_config.write_text(
            json.dumps({"version": 1, "skillsets_directory": str(real_source)}) + "\n",
            encoding="utf-8",
        )
        (symlink_root / "config.json").symlink_to(external_config)

        result = self.run_cli_in_process("init", "default", home=symlink_home)

        self.assert_refused(result)
        self.assertIn(
            "config must be a real regular file", result.stdout + result.stderr
        )
        self.assertFalse(os.path.lexists(symlink_root / "skillsets"))

    def test_configured_init_rolls_back_owned_link_and_set_after_interruptions(self):
        for index, failure_point in enumerate(("skillsets-link", "initial-set")):
            with self.subTest(failure_point=failure_point):
                home = self.new_home(f"configured-rollback-{index}")
                root = home / ".agents"
                external = self.sandbox / f"rollback-source-{index}"
                external.mkdir()
                unrelated = external / "unrelated"
                (unrelated / "skills").mkdir(parents=True)
                self.write_lock(unrelated / ".skill-lock.json")
                marker = unrelated / "skills" / "keep"
                marker.write_bytes(b"preserve")
                self.write_config(home, external)
                (root / "skills" / "alpha").mkdir(parents=True)
                payload = b"original skill\n"
                (root / "skills" / "alpha" / "SKILL.md").write_bytes(payload)
                lock_bytes = b'{"version": 3, "skills": {}, "dismissed": {}}\n'
                (root / ".skill-lock.json").write_bytes(lock_bytes)
                fault = self._configured_init_interrupt_fault(
                    failure_point, root, external
                )

                result = self.run_cli(
                    "init", "default", home=home, extra_environment=fault
                )

                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(os.path.lexists(root / "skillsets"))
                self.assertFalse(os.path.lexists(root / "active"))
                self.assertFalse((root / "skills").is_symlink())
                self.assertEqual(
                    (root / "skills" / "alpha" / "SKILL.md").read_bytes(), payload
                )
                self.assertFalse((root / ".skill-lock.json").is_symlink())
                self.assertEqual((root / ".skill-lock.json").read_bytes(), lock_bytes)
                self.assertFalse(os.path.lexists(external / "default"))
                self.assertEqual(marker.read_bytes(), b"preserve")
                self.assertTrue(external.is_dir())

    def _configured_init_interrupt_fault(self, failure_point, root, external):
        if failure_point == "skillsets-link":
            return self.fault_environment(
                f"""
                        import os
                        destination = {str(root / "skillsets")!r}
                        original_symlink = os.symlink
                        def interrupt_after_link(source, target, *args, **kwargs):
                            result = original_symlink(source, target, *args, **kwargs)
                            if os.path.abspath(os.fspath(target)) == destination:
                                raise KeyboardInterrupt
                            return result
                        os.symlink = interrupt_after_link
                        """
            )
        else:
            return self.fault_environment(
                f"""
                        import os
                        from pathlib import Path
                        destination = {str(external / "default")!r}
                        original_mkdir = Path.mkdir
                        def interrupt_after_set(path, *args, **kwargs):
                            result = original_mkdir(path, *args, **kwargs)
                            if os.path.abspath(os.fspath(path)) == destination:
                                raise KeyboardInterrupt
                            return result
                        Path.mkdir = interrupt_after_set
                        """
            )

    def test_init_adopts_existing_skills_and_version_three_lock_without_rewriting(self):
        source_skills = self.root / "skills"
        (source_skills / "alpha" / "nested").mkdir(parents=True)
        (source_skills / "alpha" / "SKILL.md").write_bytes(b"skill contents\n")
        (source_skills / "alpha" / "nested" / "data.bin").write_bytes(b"\x00\x01")
        lock_text = '{\n  "version": 3,\n  "skills": {},\n  "dismissed": {}\n}\n'
        self.write_lock(self.root / ".skill-lock.json", raw=lock_text)

        result = self.run_cli_in_process("init", "baseline")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_aliases(self.root, "baseline")
        adopted = self.root / "skillsets" / "baseline"
        self.assertEqual(
            (adopted / "skills" / "alpha" / "SKILL.md").read_bytes(),
            b"skill contents\n",
        )
        self.assertEqual(
            (adopted / "skills" / "alpha" / "nested" / "data.bin").read_bytes(),
            b"\x00\x01",
        )
        self.assertEqual(
            (adopted / ".skill-lock.json").read_text(encoding="utf-8"), lock_text
        )

    def test_init_with_only_existing_skills_creates_empty_lock(self):
        (self.root / "skills" / "alpha").mkdir(parents=True)
        (self.root / "skills" / "alpha" / "SKILL.md").write_text(
            "alpha\n", encoding="utf-8"
        )

        result = self.run_cli_in_process("init", "mixed")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            (self.root / "skills" / "alpha" / "SKILL.md").read_text(), "alpha\n"
        )
        self.assertEqual(
            json.loads((self.root / ".skill-lock.json").read_text()), EMPTY_LOCK
        )

    def test_init_with_only_existing_lock_creates_empty_skills(self):
        self.write_lock(self.root / ".skill-lock.json")

        result = self.run_cli_in_process("init", "mixed")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(list((self.root / "skills").iterdir()), [])
        self.assertEqual(
            json.loads((self.root / ".skill-lock.json").read_text()), EMPTY_LOCK
        )

    def test_init_rejects_invalid_existing_lock_without_moving_state(self):
        (self.root / "skills" / "alpha").mkdir(parents=True)
        lock = self.root / ".skill-lock.json"
        self.write_lock(lock, {"version": 2, "skills": {}, "dismissed": {}})

        result = self.run_cli_in_process("init", "default")

        self.assert_refused(result)
        self.assertTrue((self.root / "skills" / "alpha").is_dir())
        self.assertFalse((self.root / "skills").is_symlink())
        self.assertEqual(
            json.loads(lock.read_text()), {"version": 2, "skills": {}, "dismissed": {}}
        )
        self.assertFalse((self.root / "skillsets" / "default").exists())

    def test_init_rejects_unmanaged_root_symlinks(self):
        for index, entry in enumerate(("skills", ".skill-lock.json")):
            home = self.new_home(f"unmanaged-link-{index}")
            root = home / ".agents"
            root.mkdir()
            external = home / "external"
            if entry == "skills":
                external.mkdir()
            else:
                self.write_lock(external)
            (root / entry).symlink_to(external)

            result = self.run_cli_in_process("init", "default", home=home)

            with self.subTest(entry=entry):
                self.assert_refused(result)
                self.assertTrue((root / entry).is_symlink())
                self.assertEqual(Path(os.readlink(root / entry)), external)
                self.assertFalse((root / "skillsets" / "default").exists())

    def test_init_rejects_partial_managed_layouts(self):
        for index, entry in enumerate(("skillsets", "active")):
            home = self.new_home(f"partial-{index}")
            root = home / ".agents"
            root.mkdir()
            if entry == "skillsets":
                (root / entry).mkdir()
            else:
                (root / entry).symlink_to("skillsets/default")

            result = self.run_cli_in_process("init", "default", home=home)

            with self.subTest(entry=entry):
                self.assert_refused(result)
                self.assertTrue(os.path.lexists(root / entry))

    def test_init_rejects_stale_active_staging_without_mutation(self):
        self.root.mkdir()
        (self.root / ".skillset.lock").write_text("", encoding="utf-8")
        staging = self.root / ".skillset-use.staging"
        staging.write_text("foreign staging data", encoding="utf-8")
        before = self.tree_contract_snapshot(self.root)

        result = self.run_cli_in_process("init", "default")

        self.assert_refused(result)
        self.assertIn(str(staging), result.stdout + result.stderr)
        self.assertEqual(self.tree_contract_snapshot(self.root), before)
        self.assertFalse(os.path.lexists(self.root / "skillsets"))
        self.assertFalse(os.path.lexists(self.root / "active"))

    def test_init_refuses_target_collision_and_reinitialization(self):
        (self.root / "skillsets" / "default").mkdir(parents=True)
        marker = self.root / "skillsets" / "default" / "keep"
        marker.write_text("untouched", encoding="utf-8")
        result = self.run_cli_in_process("init", "default")
        self.assert_refused(result)
        self.assertEqual(marker.read_text(), "untouched")

        other_home = self.new_home("already-managed")
        self.initialize(home=other_home)
        result = self.run_cli_in_process("init", "again", home=other_home)
        self.assert_refused(result)
        self.assertFalse((other_home / ".agents" / "skillsets" / "again").exists())

    def test_init_rolls_back_after_keyboard_interrupt(self):
        (self.root / "skills" / "alpha").mkdir(parents=True)
        payload = b"original skill\n"
        (self.root / "skills" / "alpha" / "SKILL.md").write_bytes(payload)
        lock_bytes = b'{"version": 3, "skills": {}, "dismissed": {}}\n'
        (self.root / ".skill-lock.json").write_bytes(lock_bytes)
        fault = self.fault_environment(
            f"""
            import os
            destination = {str(self.root / "active")!r}
            original_symlink = os.symlink
            def interrupt_alias(source, target, *args, **kwargs):
                if os.path.abspath(os.fspath(target)) == destination:
                    original_symlink(source, target, *args, **kwargs)
                    raise KeyboardInterrupt
                return original_symlink(source, target, *args, **kwargs)
            os.symlink = interrupt_alias
            """
        )

        result = self.run_cli("init", "default", extra_environment=fault)

        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.root / "skills").is_symlink())
        self.assertEqual(
            (self.root / "skills" / "alpha" / "SKILL.md").read_bytes(), payload
        )
        self.assertFalse((self.root / ".skill-lock.json").is_symlink())
        self.assertEqual((self.root / ".skill-lock.json").read_bytes(), lock_bytes)
        self.assertFalse(os.path.lexists(self.root / "active"))
        self.assertFalse((self.root / "skillsets" / "default").exists())

    def test_init_rolls_back_after_recoverable_alias_failure(self):
        (self.root / "skills" / "alpha").mkdir(parents=True)
        payload = b"original skill\n"
        (self.root / "skills" / "alpha" / "SKILL.md").write_bytes(payload)
        lock_bytes = b'{"version": 3, "skills": {}, "dismissed": {}}\n'
        (self.root / ".skill-lock.json").write_bytes(lock_bytes)
        fault = self.fault_environment(
            f"""
            import os
            destination = {str(self.root / ".skill-lock.json")!r}
            original_symlink = os.symlink
            def fail_lock_alias(source, target, *args, **kwargs):
                if os.path.abspath(os.fspath(target)) == destination:
                    raise OSError("injected alias failure")
                return original_symlink(source, target, *args, **kwargs)
            os.symlink = fail_lock_alias
            """
        )

        result = self.run_cli("init", "default", extra_environment=fault)

        self.assert_refused(result)
        self.assertFalse((self.root / "skills").is_symlink())
        self.assertEqual(
            (self.root / "skills" / "alpha" / "SKILL.md").read_bytes(), payload
        )
        self.assertFalse((self.root / ".skill-lock.json").is_symlink())
        self.assertEqual((self.root / ".skill-lock.json").read_bytes(), lock_bytes)
        self.assertFalse(os.path.lexists(self.root / "active"))
        self.assertFalse((self.root / "skillsets" / "default").exists())

    def test_init_rollback_failure_reports_concrete_recovery_paths(self):
        (self.root / "skills" / "alpha").mkdir(parents=True)
        self.write_lock(self.root / ".skill-lock.json")
        original_skills = str(self.root / "skills")
        original_lock = str(self.root / ".skill-lock.json")
        staged_set = str(self.root / "skillsets" / "default")
        fault = self.fault_environment(
            f"""
            import os
            import shutil
            alias = {original_lock!r}
            rollback_targets = {{{original_skills!r}, {original_lock!r}}}
            failed = False
            original_symlink = os.symlink
            original_rename = os.rename
            original_replace = os.replace
            original_move = shutil.move
            def fail_alias(source, target, *args, **kwargs):
                global failed
                if os.path.abspath(os.fspath(target)) == alias:
                    failed = True
                    raise OSError("injected alias failure")
                return original_symlink(source, target, *args, **kwargs)
            def refuse_rollback(function, source, target, *args, **kwargs):
                if failed and os.path.abspath(os.fspath(target)) in rollback_targets:
                    raise OSError("injected rollback failure")
                return function(source, target, *args, **kwargs)
            os.symlink = fail_alias
            os.rename = lambda source, target, *args, **kwargs: refuse_rollback(
                original_rename, source, target, *args, **kwargs
            )
            os.replace = lambda source, target, *args, **kwargs: refuse_rollback(
                original_replace, source, target, *args, **kwargs
            )
            shutil.move = lambda source, target, *args, **kwargs: refuse_rollback(
                original_move, source, target, *args, **kwargs
            )
            """
        )

        result = self.run_cli("init", "default", extra_environment=fault)

        self.assert_refused(result)
        report = result.stdout + result.stderr
        self.assertIn(original_skills, report)
        self.assertIn(original_lock, report)
        self.assertIn(staged_set, report)
        self.assertIn("doctor", report.lower())
