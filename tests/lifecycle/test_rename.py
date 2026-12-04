import os
from pathlib import Path

from tests.support import SkillsetTestCase


class RenameTests(SkillsetTestCase):
    def test_rename_inactive_set_preserves_complete_tree_and_active_alias(self):
        self.initialize()
        source = self.make_set(self.root, "old")
        source.chmod(0o750)
        nested = source / "skills" / "alpha" / "nested"
        nested.mkdir(parents=True)
        nested.chmod(0o711)
        executable = nested / "tool"
        executable.write_bytes(b"#!/bin/sh\nprintf preserved\\n\n")
        executable.chmod(0o751)
        (nested / "tool-link").symlink_to("tool")
        lock_bytes = b'{"version":3,"skills":{"alpha":{}},"dismissed":{}}\n'
        (source / ".skill-lock.json").write_bytes(lock_bytes)
        expected_tree = self.tree_contract_snapshot(source)
        source_inode = source.stat().st_ino
        aliases_before = {
            name: ((self.root / name).lstat().st_ino, os.readlink(self.root / name))
            for name in ("active", "skills", ".skill-lock.json")
        }

        result = self.run_cli_in_process("rename", "old", "new")

        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        self.assertFalse(os.path.lexists(source))
        destination = self.root / "skillsets" / "new"
        self.assertEqual(destination.stat().st_ino, source_inode)
        self.assertEqual(self.tree_contract_snapshot(destination), expected_tree)
        self.assertEqual(
            {
                name: ((self.root / name).lstat().st_ino, os.readlink(self.root / name))
                for name in aliases_before
            },
            aliases_before,
        )

    def test_rename_active_set_retargets_only_active_and_updates_inspection(self):
        self.initialize("old")
        payload = self.root / "skillsets" / "old" / "skills" / "payload.bin"
        payload.write_bytes(b"active rename payload\x00\xff")
        stable_aliases = {
            name: ((self.root / name).lstat().st_ino, os.readlink(self.root / name))
            for name in ("skills", ".skill-lock.json")
        }

        result = self.run_cli_in_process("rename", "old", "new")
        current = self.run_cli_in_process("current")
        listed = self.run_cli_in_process("list")

        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        self.assertFalse(os.path.lexists(self.root / "skillsets" / "old"))
        self.assertEqual(
            (self.root / "skillsets" / "new" / "skills" / "payload.bin").read_bytes(),
            b"active rename payload\x00\xff",
        )
        self.assertEqual(os.readlink(self.root / "active"), "skillsets/new")
        for name, identity in stable_aliases.items():
            self.assertEqual(
                ((self.root / name).lstat().st_ino, os.readlink(self.root / name)),
                identity,
            )
        self.assertEqual(
            (current.returncode, current.stdout, current.stderr), (0, "new\n", "")
        )
        self.assertEqual(
            (listed.returncode, listed.stdout, listed.stderr), (0, "* new\n", "")
        )

    def test_rename_rejects_missing_source_and_invalid_names_without_mutation(self):
        self.initialize()
        self.make_set(self.root, "old")
        before = self.tree_contract_snapshot(self.root / "skillsets")

        missing = self.run_cli_in_process("rename", "missing", "new")
        self.assert_refused(missing)
        invalid_cases = (
            ("../escape", "new"),
            ("Upper", "new"),
            ("old", "../escape"),
            ("old", ".hidden"),
            ("old", "two words"),
        )
        for old, new in invalid_cases:
            with self.subTest(old=old, new=new):
                result = self.run_cli_in_process("rename", old, new)
                self.assert_refused(result)
        self.assertEqual(self.tree_contract_snapshot(self.root / "skillsets"), before)
        self.assertEqual(os.readlink(self.root / "active"), "skillsets/default")

    def test_rename_refuses_directory_file_and_symlink_collisions_without_overwrite(
        self,
    ):
        for index, kind in enumerate(("directory", "file", "symlink")):
            home = self.new_home(f"rename-collision-{index}")
            root = self.make_managed_layout(home)
            source = self.make_set(root, "old")
            (source / "skills" / "source-marker").write_bytes(b"source")
            destination = root / "skillsets" / "new"
            external = home / "external-target"
            if kind == "directory":
                target = self.make_set(root, "new")
                (target / "skills" / "keep").write_bytes(b"directory target")
            elif kind == "file":
                destination.write_bytes(b"file target")
            else:
                external.mkdir()
                (external / "keep").write_bytes(b"symlink target")
                destination.symlink_to(external, target_is_directory=True)
            source_before = self.tree_contract_snapshot(source)
            target_before = self.tree_contract_snapshot(destination)
            external_before = (
                self.tree_contract_snapshot(external) if external.exists() else None
            )

            with self.subTest(kind=kind):
                result = self.run_cli_in_process("rename", "old", "new", home=home)
                self.assert_refused(result)
                self.assertEqual(self.tree_contract_snapshot(source), source_before)
                self.assertEqual(
                    self.tree_contract_snapshot(destination), target_before
                )
                if external_before is not None:
                    self.assertEqual(
                        self.tree_contract_snapshot(external), external_before
                    )

    def test_active_rename_retarget_failure_rolls_directory_back_and_cleans_staging(
        self,
    ):
        self.initialize("old")
        payload = self.root / "skillsets" / "old" / "skills" / "keep"
        payload.write_bytes(b"recoverable payload")
        old = str(self.root / "skillsets" / "old")
        new = str(self.root / "skillsets" / "new")
        active = str(self.root / "active")
        staging = self.root / ".skillset-use.staging"
        reached = self.sandbox / "rename-retarget-reached"
        fault = self.fault_environment(
            f"""
            import os
            from pathlib import Path
            old = {old!r}
            new = {new!r}
            active = {active!r}
            reached = Path({str(reached)!r})
            original_replace = os.replace
            def fail_active(source, destination, *args, **kwargs):
                if os.path.abspath(os.fspath(destination)) == active:
                    if os.path.lexists(old) or not os.path.isdir(new):
                        raise AssertionError("active retarget preceded directory rename")
                    reached.write_text(os.fspath(source), encoding="utf-8")
                    raise OSError("injected active retarget failure")
                return original_replace(source, destination, *args, **kwargs)
            os.replace = fail_active
            """
        )

        result = self.run_cli("rename", "old", "new", extra_environment=fault)

        self.assert_refused(result)
        self.assertTrue(reached.exists(), "active retarget was not attempted")
        self.assertEqual(Path(reached.read_text(encoding="utf-8")), staging)
        self.assertEqual(payload.read_bytes(), b"recoverable payload")
        self.assertFalse(os.path.lexists(self.root / "skillsets" / "new"))
        self.assertEqual(os.readlink(self.root / "active"), "skillsets/old")
        self.assertFalse(os.path.lexists(staging))

    def test_active_rename_keyboard_interrupt_before_replacement_rolls_back(self):
        self.initialize("old")
        payload = self.root / "skillsets" / "old" / "skills" / "keep"
        payload.write_bytes(b"interrupt payload")
        old = str(self.root / "skillsets" / "old")
        new = str(self.root / "skillsets" / "new")
        active = str(self.root / "active")
        staging = self.root / ".skillset-use.staging"
        reached = self.sandbox / "rename-interrupt-reached"
        fault = self.fault_environment(
            f"""
            import os
            from pathlib import Path
            old = {old!r}
            new = {new!r}
            active = {active!r}
            reached = Path({str(reached)!r})
            original_replace = os.replace
            def interrupt_active(source, destination, *args, **kwargs):
                if os.path.abspath(os.fspath(destination)) == active:
                    if os.path.lexists(old) or not os.path.isdir(new):
                        raise AssertionError("active retarget preceded directory rename")
                    reached.write_text(os.fspath(source), encoding="utf-8")
                    raise KeyboardInterrupt
                return original_replace(source, destination, *args, **kwargs)
            os.replace = interrupt_active
            """
        )

        result = self.run_cli("rename", "old", "new", extra_environment=fault)

        self.assertEqual(result.returncode, 130, (result.stdout, result.stderr))
        self.assertTrue(reached.exists(), "active retarget was not attempted")
        self.assertEqual(Path(reached.read_text(encoding="utf-8")), staging)
        self.assertEqual(payload.read_bytes(), b"interrupt payload")
        self.assertFalse(os.path.lexists(self.root / "skillsets" / "new"))
        self.assertEqual(os.readlink(self.root / "active"), "skillsets/old")
        self.assertFalse(os.path.lexists(staging))

    def test_active_rename_keyboard_interrupt_after_directory_move_rolls_back(self):
        self.initialize("old")
        payload = self.root / "skillsets" / "old" / "skills" / "keep"
        payload.write_bytes(b"post-move interrupt payload")
        old = str(self.root / "skillsets" / "old")
        new = str(self.root / "skillsets" / "new")
        moved = self.sandbox / "rename-directory-moved"
        fault = self.fault_environment(
            f"""
            import os
            from pathlib import Path
            old = {old!r}
            new = {new!r}
            moved = Path({str(moved)!r})
            original_rename = os.rename
            interrupted = False
            def interrupt_after_move(source, destination, *args, **kwargs):
                global interrupted
                pair = (os.path.abspath(os.fspath(source)),
                        os.path.abspath(os.fspath(destination)))
                result = original_rename(source, destination, *args, **kwargs)
                if pair == (old, new) and not interrupted:
                    interrupted = True
                    moved.write_text("moved", encoding="utf-8")
                    raise KeyboardInterrupt
                return result
            os.rename = interrupt_after_move
            """
        )

        result = self.run_cli("rename", "old", "new", extra_environment=fault)

        self.assertEqual(result.returncode, 130, (result.stdout, result.stderr))
        self.assertTrue(moved.exists(), "directory rename was not reached")
        self.assertTrue(
            payload.is_file(), "active directory rename was not rolled back"
        )
        self.assertEqual(payload.read_bytes(), b"post-move interrupt payload")
        self.assertFalse(os.path.lexists(self.root / "skillsets" / "new"))
        self.assertEqual(os.readlink(self.root / "active"), "skillsets/old")
        self.assertFalse(os.path.lexists(self.root / ".skillset-use.staging"))

    def test_active_rename_rollback_failure_reports_paths_and_preserves_staged_data(
        self,
    ):
        self.initialize("old")
        old = self.root / "skillsets" / "old"
        new = self.root / "skillsets" / "new"
        active = self.root / "active"
        (old / "skills" / "only-copy").write_bytes(b"only staged copy")
        expected_tree = self.tree_contract_snapshot(old)
        fault = self._active_rename_rollback_fault(old, new, active)

        result = self.run_cli("rename", "old", "new", extra_environment=fault)

        self.assert_refused(result)
        report = result.stdout + result.stderr
        for path in (old, new, active):
            self.assertIn(str(path), report)
        self.assertIn("doctor", report.lower())
        self.assertFalse(os.path.lexists(old))
        self.assertEqual(self.tree_contract_snapshot(new), expected_tree)
        self.assertEqual(os.readlink(active), "skillsets/old")
        self.assertFalse(os.path.lexists(self.root / ".skillset-use.staging"))

    def _active_rename_rollback_fault(self, old, new, active):
        return self.fault_environment(
            f"""
            import os
            old = {str(old)!r}
            new = {str(new)!r}
            active = {str(active)!r}
            renamed = False
            original_rename = os.rename
            original_replace = os.replace
            def paths(source, destination):
                return (os.path.abspath(os.fspath(source)),
                        os.path.abspath(os.fspath(destination)))
            def injected_rename(source, destination, *args, **kwargs):
                global renamed
                pair = paths(source, destination)
                if renamed and pair == (new, old):
                    raise OSError("injected rollback failure")
                result = original_rename(source, destination, *args, **kwargs)
                if pair == (old, new):
                    renamed = True
                return result
            def injected_replace(source, destination, *args, **kwargs):
                global renamed
                pair = paths(source, destination)
                if pair[1] == active:
                    raise OSError("injected active retarget failure")
                if renamed and pair == (new, old):
                    raise OSError("injected rollback failure")
                result = original_replace(source, destination, *args, **kwargs)
                if pair == (old, new):
                    renamed = True
                return result
            os.rename = injected_rename
            os.replace = injected_replace
            """
        )

    def test_active_rename_failure_after_replace_leaves_valid_committed_layout(self):
        self.initialize("old")
        payload = self.root / "skillsets" / "old" / "skills" / "only-copy"
        payload.write_bytes(b"committed payload")
        active = str(self.root / "active")
        staging = self.root / ".skillset-use.staging"
        replaced = self.sandbox / "rename-active-replaced"
        fault = self.fault_environment(
            f"""
            import os
            from pathlib import Path
            active = {active!r}
            replaced = Path({str(replaced)!r})
            original_replace = os.replace
            def fail_after_active_replace(source, destination, *args, **kwargs):
                result = original_replace(source, destination, *args, **kwargs)
                if os.path.abspath(os.fspath(destination)) == active:
                    replaced.write_text(os.fspath(source), encoding="utf-8")
                    raise OSError("injected post-replace failure")
                return result
            os.replace = fail_after_active_replace
            """
        )

        result = self.run_cli("rename", "old", "new", extra_environment=fault)

        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        self.assertTrue(replaced.exists(), "active replacement was not reached")
        self.assertEqual(Path(replaced.read_text(encoding="utf-8")), staging)
        self.assertFalse(os.path.lexists(self.root / "skillsets" / "old"))
        self.assertEqual(
            (self.root / "skillsets" / "new" / "skills" / "only-copy").read_bytes(),
            b"committed payload",
        )
        self.assertEqual(os.readlink(self.root / "active"), "skillsets/new")
        self.assertFalse(os.path.lexists(staging))
        current = self.run_cli("current")
        listed = self.run_cli("list")
        self.assertEqual((current.returncode, current.stdout), (0, "new\n"))
        self.assertEqual((listed.returncode, listed.stdout), (0, "* new\n"))

    def test_active_rename_keyboard_interrupt_after_replace_keeps_committed_layout(
        self,
    ):
        self.initialize("old")
        payload = self.root / "skillsets" / "old" / "skills" / "only-copy"
        payload.write_bytes(b"interrupt committed payload")
        active = str(self.root / "active")
        replaced = self.sandbox / "rename-active-interrupted-after-replace"
        fault = self.fault_environment(
            f"""
            import os
            from pathlib import Path
            active = {active!r}
            replaced = Path({str(replaced)!r})
            original_replace = os.replace
            def interrupt_after_active_replace(source, destination, *args, **kwargs):
                result = original_replace(source, destination, *args, **kwargs)
                if os.path.abspath(os.fspath(destination)) == active:
                    replaced.write_text("replaced", encoding="utf-8")
                    raise KeyboardInterrupt
                return result
            os.replace = interrupt_after_active_replace
            """
        )

        result = self.run_cli("rename", "old", "new", extra_environment=fault)

        self.assertEqual(result.returncode, 130, (result.stdout, result.stderr))
        self.assertTrue(replaced.exists(), "active replacement was not reached")
        self.assertFalse(os.path.lexists(self.root / "skillsets" / "old"))
        self.assertEqual(
            (self.root / "skillsets" / "new" / "skills" / "only-copy").read_bytes(),
            b"interrupt committed payload",
        )
        self.assertEqual(os.readlink(self.root / "active"), "skillsets/new")
        self.assertFalse(os.path.lexists(self.root / ".skillset-use.staging"))
        current = self.run_cli("current")
        self.assertEqual((current.returncode, current.stdout), (0, "new\n"))
