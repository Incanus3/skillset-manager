import fcntl
import time

from tests.support import SkillsetTestCase


class MutationContractTests(SkillsetTestCase):
    def test_rename_and_remove_refuse_uninitialized_and_invalid_layouts(self):
        for index, arguments in enumerate(
            (("rename", "old", "new"), ("remove", "old", "--yes"))
        ):
            home = self.new_home(f"lifecycle-uninitialized-{index}")
            result = self.run_cli_in_process(*arguments, home=home)
            with self.subTest(layout="uninitialized", command=arguments[0]):
                self.assert_refused(result)

        root = self.make_managed_layout(self.new_home("lifecycle-invalid"))
        (root / ".skillset.lock").write_text("", encoding="utf-8")
        self.make_set(root, "old")
        (root / "skills").unlink()
        (root / "skills").symlink_to("skillsets/default/skills")
        before = self.tree_contract_snapshot(root)
        for arguments in (("rename", "old", "new"), ("remove", "old", "--yes")):
            with self.subTest(layout="invalid", command=arguments[0]):
                result = self.run_cli_in_process(*arguments, home=root.parent)
                self.assert_refused(result)
                self.assertNotIn("Remove skillset", result.stderr)
                self.assertEqual(self.tree_contract_snapshot(root), before)

    def test_lifecycle_paths_refuse_source_symlinks_and_cannot_escape_skillsets(self):
        home = self.new_home("lifecycle-containment")
        root = self.make_managed_layout(home)
        external_set = home / "external-set"
        (external_set / "skills").mkdir(parents=True)
        self.write_lock(external_set / ".skill-lock.json")
        external_marker = external_set / "skills" / "keep"
        external_marker.write_bytes(b"external set untouched")
        (root / "skillsets" / "linked").symlink_to(
            external_set, target_is_directory=True
        )
        outside = root / "escape"
        outside.mkdir()
        outside_marker = outside / "keep"
        outside_marker.write_bytes(b"outside untouched")
        external_before = self.tree_contract_snapshot(external_set)
        outside_before = self.tree_contract_snapshot(outside)

        symlink_cases = (
            ("rename", "linked", "new"),
            ("remove", "linked", "--yes"),
        )
        for arguments in symlink_cases:
            with self.subTest(arguments=arguments):
                result = self.run_cli_in_process(*arguments, home=home)
                self.assert_refused(result)
                self.assertNotIn("Remove skillset", result.stderr)
                self.assertEqual(
                    self.tree_contract_snapshot(external_set), external_before
                )
        self.assertTrue((root / "skillsets" / "linked").is_symlink())
        (root / "skillsets" / "linked").unlink()

        traversal_cases = (
            ("rename", "../escape", "new"),
            ("rename", "default", "../escape"),
            ("remove", "../escape", "--yes"),
        )
        for arguments in traversal_cases:
            with self.subTest(arguments=arguments):
                result = self.run_cli_in_process(*arguments, home=home)
                self.assert_refused(result)
                self.assertNotIn("Remove skillset", result.stderr)
                self.assertEqual(
                    self.tree_contract_snapshot(external_set), external_before
                )
                self.assertEqual(self.tree_contract_snapshot(outside), outside_before)

    def test_lifecycle_operations_refuse_stale_active_staging_without_mutation(self):
        cases = (
            ("inactive-rename", ("rename", "old", "new")),
            ("active-rename", ("rename", "default", "renamed")),
            ("remove", ("remove", "victim", "--yes")),
        )
        for index, (label, arguments) in enumerate(cases):
            home = self.new_home(f"lifecycle-stale-{index}")
            root = self.make_managed_layout(home)
            (root / ".skillset.lock").write_text("", encoding="utf-8")
            self.make_set(root, "old")
            self.make_set(root, "victim")
            staging = root / ".skillset-use.staging"
            staging.write_text("foreign staging data", encoding="utf-8")
            before = self.tree_contract_snapshot(root)

            with self.subTest(label=label):
                result = self.run_cli_in_process(*arguments, home=home)
                self.assert_refused(result)
                self.assertIn(str(staging), result.stdout + result.stderr)
                self.assertNotIn("Remove skillset", result.stderr)
                self.assertEqual(self.tree_contract_snapshot(root), before)

    def test_rename_and_remove_wait_for_advisory_lock_with_markers(self):
        self.initialize()
        self.make_set(self.root, "old")
        self.make_set(self.root, "victim")
        cases = (("rename", "old", "new"), ("remove", "victim", "--yes"))
        lock_path = self.root / ".skillset.lock"

        for index, arguments in enumerate(cases):
            attempted = self.sandbox / f"lifecycle-lock-attempted-{index}"
            fault = self.fault_environment(
                f"""
                import fcntl
                from pathlib import Path
                marker = Path({str(attempted)!r})
                original_flock = fcntl.flock
                def marked_flock(file, operation):
                    if operation & fcntl.LOCK_EX:
                        marker.write_text("attempted", encoding="utf-8")
                    return original_flock(file, operation)
                fcntl.flock = marked_flock
                """
            )
            process = None
            with self.subTest(command=arguments[0]):
                with lock_path.open("a+") as lock_file:
                    fcntl.flock(lock_file, fcntl.LOCK_EX)
                    process = self.popen_cli(*arguments, extra_environment=fault)
                    try:
                        self.wait_for_path(attempted, process)
                        self.assertIsNone(
                            process.poll(), f"{arguments} did not wait for lock"
                        )
                    finally:
                        fcntl.flock(lock_file, fcntl.LOCK_UN)
                try:
                    stdout, stderr = process.communicate(timeout=5)
                finally:
                    if process.poll() is None:
                        process.kill()
                        process.communicate(timeout=2)
                self.assertEqual(process.returncode, 0, (stdout, stderr))

    def test_every_management_operation_waits_for_advisory_lock(self):
        self.root.mkdir()

        def run_while_locked(*arguments):
            lock_path = self.root / ".skillset.lock"
            with lock_path.open("a+") as lock_file:
                fcntl.flock(lock_file, fcntl.LOCK_EX)
                process = self.popen_cli(*arguments)
                try:
                    time.sleep(0.2)
                    self.assertIsNone(
                        process.poll(), f"{arguments} did not wait for the lock"
                    )
                finally:
                    fcntl.flock(lock_file, fcntl.LOCK_UN)
                stdout, stderr = process.communicate(timeout=5)
            self.assertEqual(process.returncode, 0, (stdout, stderr))

        run_while_locked("init", "default")
        run_while_locked("create", "experiment")
        run_while_locked("use", "experiment")
