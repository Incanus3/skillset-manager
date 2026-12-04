import fcntl
import os
import subprocess

from tests.support import SkillsetTestCase


class RemoveTests(SkillsetTestCase):
    def test_remove_prompt_is_exact_and_accepts_case_insensitive_y_or_yes(self):
        prompt = "Remove skillset 'victim'? [y/N] "
        for index, response in enumerate(("y\n", "Y\n", "yes\n", "YeS\n")):
            home = self.new_home(f"remove-confirm-{index}")
            root = self.make_managed_layout(home)
            victim = self.make_set(root, "victim")
            (victim / "skills" / "keep").write_bytes(b"removed")

            with self.subTest(response=response.strip()):
                result = self.run_cli(
                    "remove", "victim", home=home, input_text=response
                )
                self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
                self.assertEqual(result.stderr, prompt)
                self.assertFalse(os.path.lexists(victim))

    def test_remove_yes_skips_prompt(self):
        self.initialize()
        victim = self.make_set(self.root, "victim")

        result = self.run_cli_in_process("remove", "victim", "--yes")

        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        self.assertNotIn("Remove skillset", result.stderr)
        self.assertFalse(os.path.lexists(victim))

    def test_remove_decline_empty_invalid_and_eof_cancel_without_mutation(self):
        cases = (
            ("decline", "n\n"),
            ("empty", "\n"),
            ("invalid", "maybe\n"),
            ("eof", ""),
        )
        prompt = "Remove skillset 'victim'? [y/N] "
        for index, (label, response) in enumerate(cases):
            home = self.new_home(f"remove-cancel-{index}")
            root = self.make_managed_layout(home)
            victim = self.make_set(root, "victim")
            nested = victim / "skills" / "nested"
            nested.mkdir()
            (nested / "keep").write_bytes(b"preserved")
            before = self.tree_contract_snapshot(victim)

            with self.subTest(label=label):
                result = self.run_cli(
                    "remove", "victim", home=home, input_text=response
                )
                self.assert_refused(result)
                self.assertTrue(result.stderr.startswith(prompt), result.stderr)
                self.assertIn("cancelled", (result.stdout + result.stderr).lower())
                self.assertEqual(self.tree_contract_snapshot(victim), before)

    def test_remove_rejects_active_set_before_prompt_even_with_yes(self):
        self.initialize("active-set")
        active = self.root / "skillsets" / "active-set"
        before = self.tree_contract_snapshot(active)
        cases = (("remove", "active-set"), ("remove", "active-set", "--yes"))

        for arguments in cases:
            with self.subTest(arguments=arguments):
                result = self.run_cli(*arguments, input_text="yes\n")
                self.assert_refused(result)
                self.assertNotIn("Remove skillset", result.stderr)
                self.assertEqual(self.tree_contract_snapshot(active), before)

    def test_remove_refuses_missing_invalid_symlink_and_invalid_layout_before_prompt(
        self,
    ):
        prompt = "Remove skillset"
        self.initialize()
        victim = self.make_set(self.root, "victim")
        before = self.tree_contract_snapshot(victim)
        for name in ("missing", "../escape", "Upper", ".hidden", "two words"):
            with self.subTest(case="name", name=name):
                result = self.run_cli("remove", name, input_text="yes\n")
                self.assert_refused(result)
                self.assertNotIn(prompt, result.stderr)
                self.assertEqual(self.tree_contract_snapshot(victim), before)

        symlink_home = self.new_home("remove-symlink")
        symlink_root = self.make_managed_layout(symlink_home)
        external = symlink_home / "external"
        (external / "skills").mkdir(parents=True)
        self.write_lock(external / ".skill-lock.json")
        marker = external / "skills" / "keep"
        marker.write_bytes(b"external")
        (symlink_root / "skillsets" / "linked").symlink_to(
            external, target_is_directory=True
        )
        external_before = self.tree_contract_snapshot(external)
        result = self.run_cli("remove", "linked", home=symlink_home, input_text="yes\n")
        self.assert_refused(result)
        self.assertNotIn(prompt, result.stderr)
        self.assertEqual(self.tree_contract_snapshot(external), external_before)
        self.assertTrue((symlink_root / "skillsets" / "linked").is_symlink())

        self._assert_remove_invalid_layout_refused_before_prompt(prompt)

    def _assert_remove_invalid_layout_refused_before_prompt(self, prompt):
        invalid_home = self.new_home("remove-invalid-layout")
        invalid_root = self.make_managed_layout(invalid_home)
        invalid_victim = self.make_set(invalid_root, "victim")
        (invalid_root / ".skill-lock.json").unlink()
        (invalid_root / ".skill-lock.json").symlink_to(
            "skillsets/default/.skill-lock.json"
        )
        invalid_before = self.tree_contract_snapshot(invalid_victim)
        result = self.run_cli("remove", "victim", home=invalid_home, input_text="yes\n")
        self.assert_refused(result)
        self.assertNotIn(prompt, result.stderr)
        self.assertEqual(self.tree_contract_snapshot(invalid_victim), invalid_before)

    def test_remove_nested_tree_succeeds_without_following_external_links(self):
        self.initialize()
        victim = self.make_set(self.root, "victim")
        nested = victim / "skills" / "alpha" / "one" / "two"
        nested.mkdir(parents=True)
        (nested / "payload").write_bytes(b"nested payload")
        external = self.home / "external-tree"
        external.mkdir()
        marker = external / "keep"
        marker.write_bytes(b"must survive")
        (victim / "skills" / "external-link").symlink_to(
            external, target_is_directory=True
        )
        external_before = self.tree_contract_snapshot(external)

        result = self.run_cli_in_process("remove", "victim", "--yes")

        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        self.assertFalse(os.path.lexists(victim))
        self.assertEqual(self.tree_contract_snapshot(external), external_before)

    def test_remove_confirmation_waits_while_holding_advisory_lock(self):
        self.initialize()
        victim = self.make_set(self.root, "victim")
        lock_acquired = self.sandbox / "remove-confirm-lock-acquired"
        input_started = self.sandbox / "remove-confirm-input-started"
        fault = self._record_remove_confirmation_lock(lock_acquired, input_started)
        process = self.popen_cli(
            "remove",
            "victim",
            extra_environment=fault,
            stdin=subprocess.PIPE,
        )
        try:
            self.wait_for_path(input_started, process)
            self.assertTrue(lock_acquired.exists(), "confirmation began before locking")
            self.assertIsNone(process.poll(), "confirmation did not wait for input")
            with (
                (self.root / ".skillset.lock").open("a+") as probe,
                self.assertRaises(BlockingIOError),
            ):
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            stdout, stderr = process.communicate("yes\n", timeout=5)
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=2)

        self.assertEqual(process.returncode, 0, (stdout, stderr))
        self.assertEqual(stderr, "Remove skillset 'victim'? [y/N] ")
        self.assertFalse(os.path.lexists(victim))

    def _record_remove_confirmation_lock(self, lock_acquired, input_started):
        return self.fault_environment(
            f"""
            import fcntl
            import sys
            from pathlib import Path
            acquired = Path({str(lock_acquired)!r})
            reading = Path({str(input_started)!r})
            original_flock = fcntl.flock
            def marked_flock(file, operation):
                result = original_flock(file, operation)
                if operation & fcntl.LOCK_EX:
                    acquired.write_text("acquired", encoding="utf-8")
                return result
            class MarkedInput:
                def __init__(self, wrapped):
                    self.wrapped = wrapped
                def __getattr__(self, name):
                    return getattr(self.wrapped, name)
                def read(self, *args, **kwargs):
                    reading.write_text("read", encoding="utf-8")
                    return self.wrapped.read(*args, **kwargs)
                def readline(self, *args, **kwargs):
                    reading.write_text("readline", encoding="utf-8")
                    return self.wrapped.readline(*args, **kwargs)
            fcntl.flock = marked_flock
            sys.stdin = MarkedInput(sys.stdin)
            """
        )
