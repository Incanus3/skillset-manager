import fcntl
import shutil

from tests.support import SkillsetTestCase

from skillset.errors import OperationalError
from skillset.layout import validate_layout


class InspectionContractTests(SkillsetTestCase):
    def assert_invalid_layout_read_only(self, home):
        before = self.filesystem_snapshot(home)
        with self.assertRaises(OperationalError):
            validate_layout(home / ".agents")
        self.assertEqual(self.filesystem_snapshot(home), before)

    def test_inspection_commands_reject_uninitialized_and_invalid_layouts_read_only(
        self,
    ):
        commands = (
            ("list",),
            ("codex", "list"),
            ("claude", "list"),
            ("augment", "list"),
            ("current",),
            ("show", "default"),
        )

        def replace_link(path, target):
            path.unlink()
            path.symlink_to(target)

        mutations = {
            "skills-alias": lambda root: replace_link(
                root / "skills", "skillsets/default/skills"
            ),
            "lock-alias": lambda root: replace_link(
                root / ".skill-lock.json", "skillsets/default/.skill-lock.json"
            ),
            "active-target": lambda root: replace_link(
                root / "active", "skillsets/missing"
            ),
            "set-shape": lambda root: shutil.rmtree(
                root / "skillsets" / "default" / "skills"
            ),
            "lockfile": lambda root: (
                root / "skillsets" / "default" / ".skill-lock.json"
            ).write_text("not json\n", encoding="utf-8"),
        }
        uninitialized = self.new_home("inspection-uninitialized-direct")
        uninitialized_root = uninitialized / ".agents"
        uninitialized_root.mkdir()
        (uninitialized_root / ".skillset.lock").write_text("", encoding="utf-8")
        self.assert_invalid_layout_read_only(uninitialized)

        for index, (label, mutate) in enumerate(mutations.items()):
            with self.subTest(direct_layout=label):
                home = self.new_home(f"inspection-invalid-direct-{index}")
                root = self.make_managed_layout(home)
                (root / ".skillset.lock").write_text("", encoding="utf-8")
                mutate(root)
                self.assert_invalid_layout_read_only(home)

        self._check_executable_inspection_layouts(commands, mutations["active-target"])

    def _check_executable_inspection_layouts(self, commands, invalidate_active):
        for label, home in (
            ("uninitialized", self.new_home("inspection-uninitialized-executable")),
            ("active-target", self.new_home("inspection-invalid-executable")),
        ):
            root = home / ".agents"
            if label == "uninitialized":
                root.mkdir()
            else:
                root = self.make_managed_layout(home)
                invalidate_active(root)
            (root / ".skillset.lock").write_text("", encoding="utf-8")
            for arguments in commands:
                with self.subTest(executable_layout=label, command=arguments[0]):
                    before = self.filesystem_snapshot(home)
                    result = self.run_cli(*arguments, home=home)
                    self.assert_refused(result)
                    self.assertEqual(self.filesystem_snapshot(home), before)

    def test_successful_inspection_commands_are_strictly_read_only(self):
        self.initialize()
        self.make_set(self.root, "empty")
        skills = self.root / "skillsets" / "default" / "skills"
        self.write_skill(
            skills,
            "valid",
            """
            name: valid
            description: snapshot payload
        """,
        )
        before = self.filesystem_snapshot(self.home)

        for arguments in (
            ("list",),
            ("list", "-v"),
            ("list", "--verbose"),
            ("codex", "list"),
            ("codex", "list", "-v"),
            ("codex", "list", "--verbose"),
            ("claude", "list"),
            ("claude", "list", "-v"),
            ("claude", "list", "--verbose"),
            ("augment", "list"),
            ("augment", "list", "-v"),
            ("augment", "list", "--verbose"),
            ("augment", "skills", "list"),
            ("current",),
            ("show", "default"),
        ):
            with self.subTest(arguments=arguments):
                result = (
                    self.run_cli_in_process(*arguments)
                    if arguments
                    in (
                        ("list",),
                        ("list", "-v"),
                        ("list", "--verbose"),
                        ("current",),
                        ("show", "default"),
                    )
                    else self.run_cli(*arguments)
                )
                self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
                self.assertEqual(self.filesystem_snapshot(self.home), before)

    def test_each_inspection_command_waits_for_the_advisory_lock_without_blind_sleep(
        self,
    ):
        self.initialize()
        expected = {
            ("list",): "* default\n",
            ("codex", "list"): "",
            ("claude", "list"): "",
            ("augment", "list"): "",
            ("augment", "skills", "list"): "",
            ("current",): "default\n",
            ("show", "default"): "No skills installed.\n",
        }
        lock_path = self.root / ".skillset.lock"
        self._check_inspection_waits_for_advisory_lock(expected, lock_path)

    def _check_inspection_waits_for_advisory_lock(self, expected, lock_path):
        for index, (arguments, stdout_expected) in enumerate(expected.items()):
            with self.subTest(command=arguments[0]):
                attempted = self.sandbox / f"inspection-lock-attempted-{index}"
                fault = self.fault_environment(
                    f"""
                    import fcntl
                    from pathlib import Path
                    marker = Path({str(attempted)!r})
                    advisory_lock = Path({str(lock_path)!r}).resolve()
                    original_flock = fcntl.flock
                    def marked_flock(file, operation):
                        if operation & fcntl.LOCK_EX:
                            descriptor = file if isinstance(file, int) else file.fileno()
                            flock_path = Path(f"/proc/self/fd/{{descriptor}}").resolve()
                            if flock_path == advisory_lock:
                                marker.write_text("attempted", encoding="utf-8")
                        return original_flock(file, operation)
                    fcntl.flock = marked_flock
                    """
                )
                process = None
                with lock_path.open("a+") as lock_file:
                    fcntl.flock(lock_file, fcntl.LOCK_EX)
                    process = self.popen_cli(*arguments, extra_environment=fault)
                    try:
                        self.wait_for_path(attempted, process)
                        self.assertIsNone(
                            process.poll(), f"{arguments} did not block on the lock"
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
                self.assertEqual(stdout, stdout_expected)
                self.assertEqual(stderr, "")
